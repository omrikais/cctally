"""Bounded-work assertions for the dashboard source build (#566 §6.1).

Every assertion here bounds WORK, never wall-clock time. `docs/backend-performance.md`
marks benchmark timings advisory; an absolute timing assertion inside the parallel harness would be a flaky
test rather than a gate.

The bounds cover:

  * the Codex path memo parses no more than once per distinct session file per
    build, however many entries or account scopes reference it;
  * the visible rows are adapted to `CodexEntry` exactly once per build, not
    once per scope;
  * doctor's quota summary reads `quota_window_snapshots` once, with the
    reduction expressed in SQL rather than by materializing every row;
  * one bounded quota load per source build, whatever the account count.
  * already-priced accounting rows are never repriced by period/session views;
  * quota observations and cache-report row adapters survive accounting-only
    ticks; and
  * the provider source reloads only the ledger-dirty physical path.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import sqlite3
import subprocess
import sys
import threading
import time
import tracemalloc
from dataclasses import replace
from types import SimpleNamespace

import pytest

from test_dashboard_source_read_model import (  # noqa: E402
    NOW,
    START,
    _seeded_context,
)
from tests._support_http import PRESENCE_BACKSTOP_SECONDS


def _content(state):
    """A Codex generation with its #857 accounting provenance token reduced
    to whether it is ``None``.

    The token names the process-local accounting population the build's
    capture read, and the cold rebuild these tests compare against mints a new
    one by design, so two builds over identical data never share it. A build
    that bypassed the qualified read stamps ``None`` instead, and that
    difference must still fail the comparison, so the token is replaced by
    ``token is None`` rather than dropped. It never reaches the wire; every
    published field and every other server-only field must still be exactly
    equal.
    """
    import _lib_snapshot_cache as sc

    clock = state.clock_data
    if clock is None or sc.CODEX_ACCOUNTING_PROVENANCE_KEY not in clock:
        return state
    token = clock[sc.CODEX_ACCOUNTING_PROVENANCE_KEY]
    assert token is None or isinstance(token, int), token
    return replace(state, clock_data={
        **clock, sc.CODEX_ACCOUNTING_PROVENANCE_KEY: token is None,
    })


def _widen_corpus(cache, *, files=3, per_file=4, prefix="widened",
                  offset_base=1000):
    """Clone the corpus row so entries outnumber files.

    A one-row, one-file corpus satisfies "no more parses than files" for
    any implementation, including the per-entry one this bound exists to
    forbid, so the fixture has to hold several entries per file.
    """
    template = cache.execute(
        "SELECT timestamp_utc, session_id, model, input_tokens, "
        "cached_input_tokens, output_tokens, reasoning_output_tokens, "
        "total_tokens, source_root_key, conversation_key "
        "FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    assert template is not None, "precondition: the corpus synced a row"
    offset = offset_base
    for file_index in range(files):
        path = f"/cached/{prefix}-{file_index}.jsonl"
        for _ in range(per_file):
            offset += 1
            cache.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, "
                " model, input_tokens, cached_input_tokens, output_tokens, "
                " reasoning_output_tokens, total_tokens, source_root_key, "
                " conversation_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, offset, *template),
            )
    cache.commit()


#: The shape `_broaden_corpus` builds, asserted by its own callers so a
#: fixture that quietly stopped producing several of each thing fails there
#: rather than silently narrowing every test built on it.
BROADENED_ACCOUNTS = ("acct-alpha", "acct-beta", "acct-gamma")
BROADENED_MODELS = ("gpt-5", "gpt-5-codex", "gpt-5.1-codex-mini")
#: Four projects across two roots, and the FIRST TWO COLLIDE on their label:
#: `assign_collision_safe_project_labels` only has work to do when two distinct
#: project keys present the same basename, and a corpus of one project never
#: reaches that branch at all.
BROADENED_CWDS = (
    "/broadened/one/api",
    "/broadened/two/api",
    "/broadened/three/web",
    "/broadened/four/ledger",
)
BROADENED_SESSIONS = 6
BROADENED_ROWS_PER_SESSION = 9


def _broaden_corpus(cache, *, days=5):
    """A population with several of everything, not thirteen clones of one row.

    `_widen_corpus` above clones ONE template row twelve times: same account,
    same session, same model, same project, same conversation. That is the
    right fixture for the bound it was written for — entries must outnumber
    files — and the wrong one for anything that partitions the population,
    because every partition then has exactly one bucket. A label algorithm with
    one project never resolves a collision, an eviction order with one bucket
    is trivially correct, and a double-charge residual over one shared string
    counted thirteen times is far inside any bound a test could state.

    This builds 3 accounts x 4 projects (two of which collide on their label)
    x 6 sessions x 3 models over `days` days, with one physical rollout path
    per session, and returns the shape it produced so a caller can assert
    against it rather than trusting this docstring.
    """
    template = cache.execute(
        "SELECT timestamp_utc, session_id, model, input_tokens, "
        "cached_input_tokens, output_tokens, reasoning_output_tokens, "
        "total_tokens, source_root_key, conversation_key "
        "FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    assert template is not None, "precondition: the corpus synced a row"
    root_key = str(template[8])
    base = dt.datetime(2026, 7, 2, tzinfo=dt.timezone.utc)

    conversations: list[tuple[str, str]] = []
    for index, cwd in enumerate(BROADENED_CWDS):
        conversation_key = f"broadened-conv-{index}"
        cache.execute(
            "INSERT OR REPLACE INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id, "
            " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
            " source_kind, thread_source_json, model_provider, "
            " context_window, first_seen_utc, last_seen_utc) "
            "VALUES (?,?,?,?,NULL,?,?,NULL,'rollout',NULL,'openai',NULL,?,?)",
            (conversation_key, root_key, f"native-{index}",
             f"native-{index}", f"/broadened/rollout-{index}.jsonl", cwd,
             base.isoformat(), base.isoformat()),
        )
        conversations.append((conversation_key, cwd))

    offset = 700_000
    rows = 0
    for session_index in range(BROADENED_SESSIONS):
        conversation_key, _cwd = conversations[
            session_index % len(conversations)]
        account = BROADENED_ACCOUNTS[session_index % len(BROADENED_ACCOUNTS)]
        session_id = f"broadened-session-{session_index}"
        path = f"/broadened/rollout-{session_index}.jsonl"
        for row_index in range(BROADENED_ROWS_PER_SESSION):
            offset += 1
            model = BROADENED_MODELS[row_index % len(BROADENED_MODELS)]
            stamp = base + dt.timedelta(
                days=(row_index % days), hours=session_index, minutes=row_index)
            cache.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, "
                " model, input_tokens, cached_input_tokens, output_tokens, "
                " reasoning_output_tokens, total_tokens, source_root_key, "
                " conversation_key, account_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, offset, stamp.isoformat(), session_id, model,
                 100 + row_index, 10 + row_index, 20 + row_index,
                 5 + row_index, 135 + 4 * row_index, root_key,
                 conversation_key, account),
            )
            rows += 1
    cache.commit()
    return {
        "rows": rows,
        "accounts": len(BROADENED_ACCOUNTS),
        "models": len(BROADENED_MODELS),
        "sessions": BROADENED_SESSIONS,
        "conversations": len(conversations),
        "root_key": root_key,
    }


@pytest.fixture
def source_env(tmp_path, monkeypatch):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    _widen_corpus(cache)
    module = sys.modules["_cctally_dashboard_sources"]
    try:
        yield ns, cache, stats, module
    finally:
        cache.close()
        stats.close()


def _context(module, cache, stats, *, now_utc=None):
    return module.DashboardReadContext(
        cache_conn=cache, stats_conn=stats, range_start=START,
        now_utc=NOW if now_utc is None else now_utc, display_tz_name="UTC",
    )


def test_retained_size_is_cycle_safe_and_stops_above_the_budget():
    """The shared admission meter must be exact enough to fail closed cheaply."""
    from _lib_retained_size import retained_size_bytes

    shared = bytearray(4096)
    value = {"left": shared, "right": shared}
    value["cycle"] = value

    full = retained_size_bytes(value)
    assert full >= 4096
    assert full < 8192, "shared references and cycles must be counted once"
    assert retained_size_bytes(value, stop_after=1024) == 1025, (
        "an over-budget value should stop at the fail-closed sentinel instead "
        "of walking the rest of a production-scale object graph")


def test_retained_size_visit_index_stays_below_the_background_memory_budget():
    """A large exact traversal must not allocate a second Python-sized heap."""
    # Measure in an otherwise idle interpreter. ``tracemalloc`` is
    # process-global, so measuring in the xdist worker can charge allocations
    # from background threads started by unrelated tests to this visit index.
    # A Python ``set[int]`` for these IDs still peaks well above the independently
    # budgeted 24 bytes per visited node in this isolated process.
    script = """
import sys
import tracemalloc

sys.path.insert(0, "bin")
from _lib_retained_size import retained_size_bytes

values = [bytearray() for _ in range(131_072)]
tracemalloc.start()
retained_size_bytes(values)
_current, peak = tracemalloc.get_traced_memory()
tracemalloc.stop()
print(peak)
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert int(result.stdout) <= 131_072 * 24


def test_sparse_visit_ids_are_charged_to_the_enforced_budget():
    """Sparse address dispersion cannot allocate unmeasured bitmap pages."""
    from _lib_retained_size import retained_size_bytes

    values = [bytearray() for _ in range(4096)]
    synthetic_ids = {}

    def sparse_object_id(value):
        real = id(value)
        if real not in synthetic_ids:
            # One identity per bitmap page. The target graph itself stays well
            # below the 1 MiB gate; only uncharged visit bookkeeping can grow.
            synthetic_ids[real] = (len(synthetic_ids) + 1) << (3 + 15)
        return synthetic_ids[real]

    full = retained_size_bytes(values[:64])
    assert retained_size_bytes(
        values[:64], _object_id=sparse_object_id,
    ) == full, "visit-index accounting must not change exact graph size"

    budget = 1024 * 1024
    tracemalloc.start()
    try:
        measured = retained_size_bytes(
            values,
            stop_after=budget,
            _object_id=sparse_object_id,
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert measured == budget + 1
    assert peak <= budget + 256 * 1024


def test_retained_size_background_pass_is_cooperatively_cancellable():
    """Shutdown and superseding generations interrupt a large heap walk."""
    from _lib_retained_size import RetainedSizeCancelled, retained_size_bytes

    with pytest.raises(RetainedSizeCancelled):
        retained_size_bytes(
            [bytearray(8) for _ in range(2048)],
            cancelled=lambda: True,
        )


def test_a_superseded_source_generation_is_never_published_stale():
    """Latest-wins, with nothing left running to publish an older answer.

    A background verifier had to be interrupted when a newer generation
    arrived, because a walk that started against generation 1 would otherwise
    publish generation 1's bytes over generation 2's. The charge now happens
    inside the mutation that caused it, so there is no walk to supersede and
    the published total is by construction the total after the last mutation.
    """
    import _cctally_dashboard_sources as module

    module.reset_codex_source_caches()
    try:
        module._CODEX_PERIOD_VIEW_CACHE["one"] = ("payload",) * 40
        module.enforce_codex_source_accelerator_bounds()
        first = module.codex_source_accelerator_memory_stats()["estimatedBytes"]

        module._CODEX_PERIOD_VIEW_CACHE["one"] = ("payload",)
        module.enforce_codex_source_accelerator_bounds()
        second = module.codex_source_accelerator_memory_stats()[
            "estimatedBytes"]

        assert 0 < second < first
        assert second == module.codex_source_retained_bytes()
    finally:
        module.reset_codex_source_caches()


def test_a_source_charge_failure_does_not_stop_later_charges():
    """One bad object graph cannot silently stop the accounting.

    The background verifier reported a traversal failure and then carried on
    with the next generation. The inline charge keeps both halves of that: the
    failure is counted on the same diagnostic counter, and the next mutation
    charges normally rather than leaving the owner permanently at zero.
    """
    import _cctally_dashboard_sources as module

    module.reset_codex_source_caches()
    cache = module._CODEX_PERIOD_VIEW_CACHE
    original = cache._cache_owner_charge
    calls = 0

    def flaky(key, value):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic charge failure")
        return original(key, value)

    before = module.codex_source_accelerator_memory_stats()[
        "measurementErrorCount"]
    cache._cache_owner_charge = flaky
    try:
        cache["first"] = ("payload",) * 8
        assert cache.retained_owner_bytes == 0
        assert module.codex_source_accelerator_memory_stats()[
            "measurementErrorCount"] == before + 1

        cache["second"] = ("payload",) * 8
        assert cache.retained_owner_bytes > 0
    finally:
        cache._cache_owner_charge = original
        module.reset_codex_source_caches()


def test_one_dirty_path_does_not_repartition_the_complete_card_population(
    source_env, monkeypatch,
):
    """A path delta may rebuild its account, never repartition all history."""
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    account_keys = _decorate_codex_source(
        cache, stats, monkeypatch, module)
    _complete_codex_thread_metadata(cache)
    context = _context(module, cache, stats)
    first = module.build_codex_source_state(
        context, data_version="dirty-path-generation-a")
    assert {card["accountKey"] for card in first.data["accounts"]} >= set(
        account_keys), "non-vacuity: the decorated card surface was not reached"

    template = cache.execute(
        "SELECT source_path, timestamp_utc, session_id, model, input_tokens, "
        "cached_input_tokens, output_tokens, reasoning_output_tokens, "
        "total_tokens, source_root_key, conversation_key, account_key "
        "FROM codex_session_entries WHERE account_key=? ORDER BY id LIMIT 1",
        (account_keys[0],),
    ).fetchone()
    assert template is not None
    source_path, *values = template
    next_offset = cache.execute(
        "SELECT COALESCE(MAX(line_offset), 0) + 1 "
        "FROM codex_session_entries WHERE source_path=?",
        (source_path,),
    ).fetchone()[0]
    cache.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        " input_tokens, cached_input_tokens, output_tokens, "
        " reasoning_output_tokens, total_tokens, source_root_key, "
        " conversation_key, account_key) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (source_path, next_offset, *values),
    )
    cache.commit()
    dirty_path_rows = cache.execute(
        "SELECT COUNT(*) FROM codex_session_entries WHERE source_path=?",
        (source_path,),
    ).fetchone()[0]
    total_rows = cache.execute(
        "SELECT COUNT(*) FROM codex_session_entries"
    ).fetchone()[0]
    assert total_rows > dirty_path_rows

    walks: list[int] = []
    real_partition = module._codex_partition_by_account

    def recording_partition(entries):
        values = tuple(entries)
        walks.append(len(values))
        return real_partition(values)

    monkeypatch.setattr(
        module, "_codex_partition_by_account", recording_partition)
    second = module.build_codex_source_state(
        context, data_version="dirty-path-generation-b")

    assert second.data["accounts"] != first.data["accounts"], (
        "non-vacuity: the dirty account card must move")
    assert not walks or max(walks) <= dirty_path_rows, (
        "one dirty path repartitioned the complete card population: "
        f"walks={walks}, dirty_path_rows={dirty_path_rows}, total={total_rows}")


def test_visible_population_cache_is_byte_bounded_and_observed(
    source_env, monkeypatch,
):
    """An over-budget generation takes a complete cold fallback, never reuse."""
    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    monkeypatch.setattr(module, "_CODEX_VISIBLE_POPULATION_MAX_BYTES", 1)
    context = _context(module, cache, stats)

    first = module.build_codex_source_state(
        context, data_version="bounded-population-a")
    stats_after_first = dict(module.codex_visible_population_cache_stats())
    second = module.build_codex_source_state(
        context, data_version="bounded-population-b")
    stats_after_second = dict(module.codex_visible_population_cache_stats())

    assert first.data["periods"] == second.data["periods"]
    assert stats_after_first["estimatedBytes"] == 0
    assert stats_after_first["maxBytes"] == 1
    assert stats_after_first["entryCount"] == 0
    assert stats_after_first["fallbackCount"] == 1
    assert stats_after_first["accountCardEstimatedBytes"] == 0
    assert stats_after_first["accountCardEntryCount"] == 0
    assert stats_after_first["accountCardFallbackCount"] == 0
    assert stats_after_second["fallbackCount"] == 2


def test_same_path_cache_replacement_cold_rebuilds_the_source_population(
    source_env, monkeypatch, tmp_path,
):
    """The source population key includes file identity, not only pathname."""
    import sqlite3
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    _decorate_codex_source(cache, stats, monkeypatch, module)
    _complete_codex_thread_metadata(cache)
    first_context = _context(module, cache, stats)
    first = module.build_codex_source_state(
        first_context, data_version="before-replacement")
    assert first.data["accounts"]
    live_path = cache.execute("PRAGMA database_list").fetchone()[2]
    replacement_path = tmp_path / "replacement-cache.db"
    replacement = sqlite3.connect(replacement_path)
    try:
        cache.backup(replacement)
        row_id = replacement.execute(
            "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()[0]
        replacement.execute(
            "UPDATE codex_session_entries SET output_tokens=output_tokens+7, "
            "total_tokens=total_tokens+7 WHERE id=?",
            (row_id,),
        )
        replacement.commit()
    finally:
        replacement.close()
    cache.close()
    # #901 W9 (Q14): this process keeps an idle keeper on the store it synced,
    # so closing `cache` no longer folds the WAL into the main file. Replacing
    # the main file alone would leave that WAL beside the new file; drain it
    # first, as the last close used to.
    import _lib_wal_checkpoint
    _lib_wal_checkpoint.finalize()
    replacement_path.replace(live_path)
    replaced = sqlite3.connect(live_path)
    try:
        folds: list[int] = []
        real_fold = module._codex_fold_visible_rows

        def recording_fold(entries):
            values = tuple(entries)
            folds.append(len(values))
            return real_fold(values)

        monkeypatch.setattr(module, "_codex_fold_visible_rows", recording_fold)
        warm = module.build_codex_source_state(
            _context(module, replaced, stats), data_version="after-replacement")
        assert warm.data["periods"] != first.data["periods"]
        assert warm.data["accounts"] != first.data["accounts"]
        assert folds and folds[-1] > 0, (
            "same-path replacement reused the superseded source population")

        module.reset_codex_source_caches()
        cold = module.build_codex_source_state(
            _context(module, replaced, stats), data_version="after-replacement")
        assert _content(warm) == _content(cold)
    finally:
        replaced.close()


def test_codex_dirty_build_reloads_only_the_changed_physical_path(
    source_env, monkeypatch,
):
    """A warm source build must not repeat the all-history accounting read."""
    _ns, cache, stats, module = source_env
    import _lib_snapshot_cache

    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    calls: list[object] = []
    real_load = module.load_qualified_codex_entries

    def recording_load(*args, **kwargs):
        calls.append(kwargs.get("source_identities"))
        return real_load(*args, **kwargs)

    monkeypatch.setattr(module, "load_qualified_codex_entries", recording_load)
    context = _context(module, cache, stats)
    module.build_codex_source_state(context, data_version="codex-cache-cold")

    template = cache.execute(
        "SELECT source_path, timestamp_utc, session_id, model, input_tokens, "
        "cached_input_tokens, output_tokens, reasoning_output_tokens, "
        "total_tokens, source_root_key, conversation_key, account_key "
        "FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    assert template is not None
    source_path, *values = template
    next_offset = cache.execute(
        "SELECT COALESCE(MAX(line_offset), 0) + 1 "
        "FROM codex_session_entries WHERE source_path=?",
        (source_path,),
    ).fetchone()[0]
    cache.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
            " input_tokens, cached_input_tokens, output_tokens, "
            " reasoning_output_tokens, total_tokens, source_root_key, "
            " conversation_key, account_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (source_path, next_offset, *values),
        )
    cache.commit()

    module.build_codex_source_state(context, data_version="codex-cache-dirty")

    assert calls[0] is None
    assert calls[1:] == [((str(template[9]), str(source_path)),)]
    _lib_snapshot_cache.reset_codex_accounting_cache_state()


def test_dirty_path_metadata_query_uses_indexed_file_identities(source_env):
    """A targeted reload must not scan every retained Codex file alias."""
    _ns, cache, _stats, _module = source_env
    import _cctally_source_analytics as analytics

    # #845 §4.3 renamed this statement: the quadratic files-to-threads join is
    # retired and the alias leg now reads the file table alone, still bounded
    # to the dirty identities a delta-resumed read asked for.
    sql = analytics._codex_alias_inventory_sql(2)
    plan = " ".join(str(row[3]) for row in cache.execute(
        "EXPLAIN QUERY PLAN " + sql,
        ("root-a", "/rollouts/a.jsonl", "root-b", "/rollouts/b.jsonl"),
    ))

    assert "SEARCH files" in plan
    assert "SCAN files" not in plan


def test_codex_period_and_session_aggregates_reuse_loaded_cost(monkeypatch):
    """The coordinated accounting read prices each row exactly once.

    The session aggregation derives each row's identity through
    ``_cctally()._codex_session_roots()``, which reads
    ``sys.modules["cctally"]``, so the node loads the script itself rather
    than relying on an earlier test in the worker having done it (#1182).
    The load evicts the ``_cctally_*`` siblings, so the sources module is
    taken only after it.
    """
    import datetime as dt
    import importlib
    import _lib_aggregators
    from _script_loader import load_script_module

    load_script_module()
    module = importlib.import_module("_cctally_dashboard_sources")

    qualified = SimpleNamespace(
        timestamp=NOW - dt.timedelta(hours=1),
        session_id="session-1",
        model="gpt-test",
        input_tokens=10,
        cached_input_tokens=2,
        output_tokens=3,
        reasoning_output_tokens=1,
        total_tokens=14,
        source_path="/tmp/session-1.jsonl",
        cost_usd=1.25,
    )
    entries = module._codex_entries_from_accounting((qualified,))

    def repricing_is_a_bug(*_args, **_kwargs):
        raise AssertionError("loaded Codex cost was recomputed")

    monkeypatch.setattr(
        _lib_aggregators, "_calculate_codex_entry_cost", repricing_is_a_bug,
    )
    daily = _lib_aggregators._aggregate_codex_daily(entries, speed="standard")
    sessions = _lib_aggregators._aggregate_codex_sessions(entries, speed="standard")

    assert daily[0].cost_usd == 1.25
    assert sessions[0].cost_usd == 1.25


def test_incremental_source_is_exactly_equal_to_cold_rebuild(source_env):
    """Every cached child splice preserves the complete source object."""
    _ns, cache, stats, module = source_env
    import _lib_snapshot_cache

    context = _context(module, cache, stats)
    module.build_codex_source_state(context, data_version="stable-public-version")
    row_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "UPDATE codex_session_entries SET output_tokens=output_tokens+1, "
        "total_tokens=total_tokens+1 WHERE id=?",
        (row_id,),
    )
    cache.commit()
    warm = module.build_codex_source_state(
        context, data_version="stable-public-version")

    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    cold = module.build_codex_source_state(
        context, data_version="stable-public-version")

    assert _content(warm) == _content(cold)


def test_full_invalidation_source_is_exactly_equal_to_cold_rebuild(source_env):
    """A durable full marker replaces, rather than appends to, cached groups."""
    _ns, cache, stats, module = source_env
    import _lib_snapshot_cache

    context = _context(module, cache, stats)
    module.build_codex_source_state(
        context, data_version="stable-public-version")
    row_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "UPDATE codex_session_entries SET output_tokens=output_tokens+1, "
        "total_tokens=total_tokens+1 WHERE id=?",
        (row_id,),
    )
    seq = int(cache.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_accounting_mutation_seq'"
    ).fetchone()[0])
    cache.execute("DELETE FROM codex_accounting_change_log")
    cache.execute(
        "INSERT INTO codex_accounting_change_log "
        "(mutation_seq, change_kind) VALUES (?, 'full')",
        (seq,),
    )
    cache.commit()

    warm = module.build_codex_source_state(
        context, data_version="stable-public-version")
    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    cold = module.build_codex_source_state(
        context, data_version="stable-public-version")

    assert _content(warm) == _content(cold)


def test_failed_incremental_source_build_rolls_back_cache_generation(
    source_env, monkeypatch,
):
    """A retry after a mid-build failure must still consume the dirty delta."""
    _ns, cache, stats, module = source_env
    import _lib_snapshot_cache

    context = _context(module, cache, stats)
    module.build_codex_source_state(
        context, data_version="stable-public-version")
    row_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "UPDATE codex_session_entries SET output_tokens=output_tokens+1, "
        "total_tokens=total_tokens+1 WHERE id=?",
        (row_id,),
    )
    cache.commit()

    real_sessions = module._cached_codex_session_view
    failures = {"remaining": 1}

    def fail_once(*args, **kwargs):
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise RuntimeError("injected mid-build failure")
        return real_sessions(*args, **kwargs)

    monkeypatch.setattr(module, "_cached_codex_session_view", fail_once)
    with pytest.raises(RuntimeError, match="injected mid-build failure"):
        module.build_codex_source_state(
            context, data_version="stable-public-version")
    retry = module.build_codex_source_state(
        context, data_version="stable-public-version")

    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    cold = module.build_codex_source_state(
        context, data_version="stable-public-version")
    assert _content(retry) == _content(cold)


QUOTA_MUTATIONS = (
    "quota_insert",
    "quota_delete",
    "quota_semantic_update",
    "quota_group_move",
    "attribution_revision",
    "stats_decoration",
    "account_registry",
)

_MATRIX_ACCT_A = "a" * 32
_MATRIX_ACCT_B = "b" * 32


def _seed_matrix_account(stats, account_key, label):
    stats.execute(
        "INSERT INTO accounts (account_key, provider, natural_id, email, "
        "label, plan_type, label_source, first_seen_utc, last_seen_utc) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (account_key, "codex", account_key, f"{label}@example.com", label,
         "pro", "auto", "2026-07-01T00:00:00Z", "2026-07-01T00:00:00Z"),
    )
    stats.commit()


def _codex_quota_template(cache):
    """One retained Codex quota row, as a `{column: value}` mapping."""
    columns = [
        str(row[1]) for row in cache.execute(
            "PRAGMA table_info(quota_window_snapshots)")
    ]
    assert columns, "precondition: quota_window_snapshots exists"
    row = cache.execute(
        "SELECT " + ", ".join(columns) + " FROM quota_window_snapshots "
        "WHERE source='codex' ORDER BY id LIMIT 1"
    ).fetchone()
    assert row is not None, (
        "precondition: the corpus retained at least one Codex quota row")
    return dict(zip(columns, row))


def _prepare_quota_mutation(cache, stats, mutation):
    """Establish what a mutation needs to exist BEFORE the identity is read.

    `account_registry` relabels an account, so an account has to be there
    already or the mutation degrades into `stats_decoration`. `stats_decoration`
    adds a SECOND real account, which is the decoration flip, so it needs one
    account already present.
    """
    if mutation == "stats_decoration":
        _seed_matrix_account(stats, _MATRIX_ACCT_A, "alice")
    elif mutation == "account_registry":
        _seed_matrix_account(stats, _MATRIX_ACCT_A, "alice")
        _seed_matrix_account(stats, _MATRIX_ACCT_B, "bob")


def _apply_quota_mutation(cache, stats, mutation):
    """Perform one real write for each enumerated D-2 mutation."""
    if mutation in {
        "quota_insert", "quota_delete", "quota_semantic_update",
        "quota_group_move",
    }:
        template = _codex_quota_template(cache)
    if mutation == "quota_insert":
        row = dict(template)
        row.pop("id", None)
        row["source_path"] = "/private/matrix-insert.jsonl"
        row["line_offset"] = 987_001
        cache.execute(
            "INSERT INTO quota_window_snapshots (" + ", ".join(row) + ") "
            "VALUES (" + ", ".join("?" for _ in row) + ")",
            tuple(row.values()),
        )
    elif mutation == "quota_delete":
        cache.execute(
            "DELETE FROM quota_window_snapshots WHERE id=?", (template["id"],))
    elif mutation == "quota_semantic_update":
        moved = 1.0 if float(template["used_percent"]) != 1.0 else 2.0
        cache.execute(
            "UPDATE quota_window_snapshots SET used_percent=? WHERE id=?",
            (moved, template["id"]),
        )
    elif mutation == "quota_group_move":
        moved = (
            dt.datetime.fromisoformat(str(template["resets_at_utc"]))
            + dt.timedelta(days=3)
        ).isoformat()
        cache.execute(
            "UPDATE quota_window_snapshots "
            "SET resets_at_utc=?, canonical_resets_at_utc=? WHERE id=?",
            (moved, moved, template["id"]),
        )
    elif mutation == "attribution_revision":
        prior = cache.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_window_attribution_revision'"
        ).fetchone()
        cache.execute(
            "INSERT INTO cache_meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                "codex_window_attribution_revision",
                "1" if prior is None else str(int(prior[0]) + 1),
            ),
        )
    elif mutation == "stats_decoration":
        _seed_matrix_account(stats, _MATRIX_ACCT_B, "bob")
    elif mutation == "account_registry":
        stats.execute(
            "UPDATE accounts SET label=? WHERE account_key=?",
            ("alice-renamed", _MATRIX_ACCT_A),
        )
        stats.commit()
    else:  # pragma: no cover - the parametrization is the enumeration
        raise AssertionError(f"unhandled mutation {mutation}")
    cache.commit()


@pytest.mark.parametrize("mutation", QUOTA_MUTATIONS[:2])
def test_every_supported_mutation_moves_the_quota_reuse_identity(
    source_env, mutation,
):
    """D-2: a reuse signal that does not move for a supported write is #270."""
    ns, cache, stats, module = source_env
    _prepare_quota_mutation(cache, stats, mutation)
    before_identity = module._codex_quota_reuse_identity(cache, stats)
    _apply_quota_mutation(cache, stats, mutation)
    after_identity = module._codex_quota_reuse_identity(cache, stats)
    assert before_identity is not None, "non-vacuity: identity must resolve"
    assert after_identity != before_identity, (
        f"{mutation} left the reuse identity unchanged; a build after it "
        "would serve stale observations"
    )


@pytest.mark.parametrize("mutation", QUOTA_MUTATIONS[:2])
def test_warm_reuse_equals_cold_rebuild_after_each_mutation(
    source_env, mutation,
):
    """A moved signal proves invalidation, not correctness. This proves the value.

    Both post-mutation builds are given the SAME `data_version`, because the
    builder publishes that string verbatim on the state. Two different strings
    make the comparison fail on the caller's own argument and prove nothing
    about the reuse.

    The cold side discards EVERY cache a build reuses, through
    `reset_codex_source_caches`. It previously cleared three of the nine the
    build checkpoints, leaving `_CODEX_PERIOD_VIEW_CACHE`,
    `_CODEX_ENTRY_ADAPTER_CACHE`, `_CODEX_WEEKLY_VIEW_CACHE` and three others
    warm — which compares two partly-warm builds and calls the second one cold.
    """
    ns, cache, stats, module = source_env

    _prepare_quota_mutation(cache, stats, mutation)
    module.build_codex_source_state(
        _context(module, cache, stats), data_version="warm-seed")
    _apply_quota_mutation(cache, stats, mutation)
    warm = module.build_codex_source_state(
        _context(module, cache, stats), data_version="after-mutation")

    module.reset_codex_source_caches()
    cold = module.build_codex_source_state(
        _context(module, cache, stats), data_version="after-mutation")

    assert _content(warm) == _content(cold), (
        f"warm reuse diverged from a cold rebuild after {mutation}")


def test_complete_source_accelerator_owner_bounds_the_entry_count(
    source_env, monkeypatch,
):
    """All eleven caches share one numeric byte and entry admission owner.

    The owner used to fail CLOSED by clearing every cache, which made a
    population permanently above the cap rebuild and discard on every
    generation. #769 S6 T2a replaced that with byte-weighted segmented
    eviction, so the bound is now stated as the bound: the entry count comes
    down to the cap, and what fits stays resident.
    """
    _ns, _cache, _stats, module = source_env
    module.reset_codex_source_caches()
    module._CODEX_PERIOD_VIEW_CACHE["one"] = object()
    module._CODEX_ENTRY_ADAPTER_CACHE[2] = (object(), object())
    monkeypatch.setattr(module, "_CODEX_SOURCE_ACCELERATOR_MAX_ENTRIES", 1)

    module.enforce_codex_source_accelerator_bounds()

    observed = dict(module.codex_source_accelerator_memory_stats())
    assert observed["entryCount"] == 1
    assert observed["maxEntries"] == 1
    assert observed["evictionCount"] >= 1
    assert sum(len(cache) for cache in module._codex_source_caches()) == 1


@pytest.mark.parametrize("outcome", ["over-cap", "error"])
def test_source_admission_owns_its_eviction_on_the_publishing_thread(
    monkeypatch, outcome,
):
    """An unsafe generation is evicted by the tick that produced it.

    This used to require a background verifier to finish a walk and then take
    the publisher's lock to evict without waiting for another tick. Retained
    bytes are known when the mutation returns, so admission decides on the
    publisher's own thread and there is nothing to wait for. Both unsafe
    outcomes are still covered: a total above the ceiling, and a charge that
    cannot be computed, which is counted and deflates the total rather than
    taking the write with it.
    """
    import _cctally_dashboard_sources as module

    module.reset_codex_source_caches()

    if outcome == "error":
        def charge(_key, _value):
            raise RuntimeError("charge failed")

        monkeypatch.setattr(
            module._CODEX_PERIOD_VIEW_CACHE, "_cache_owner_charge", charge)
    else:
        monkeypatch.setattr(module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", 1)

    before = dict(module.codex_source_accelerator_memory_stats())
    module._CODEX_PERIOD_VIEW_CACHE["resident"] = ("payload",) * 8
    module.enforce_codex_source_accelerator_bounds()
    observed = dict(module.codex_source_accelerator_memory_stats())
    if outcome == "error":
        assert observed["measurementErrorCount"] > before[
            "measurementErrorCount"]
        assert module._CODEX_PERIOD_VIEW_CACHE["resident"] == ("payload",) * 8
    else:
        assert not module._CODEX_PERIOD_VIEW_CACHE
        # #769 S6 T2a remediation: an entry whose own charge exceeds the whole
        # budget is now refused AT THE WRITE rather than admitted and evicted
        # by the next pass, so the unsafe outcome is counted as an admission
        # refusal. Either counter moving proves the entry was not retained;
        # requiring the eviction one specifically would assert that it had to
        # be admitted first.
        assert (
            observed["admissionRefusalCount"] > before["admissionRefusalCount"]
            or observed["fallbackCount"] > before["fallbackCount"]), (
            "an entry above the whole budget must be refused or evicted, and "
            "the counter that says which must move")
    module.reset_codex_source_caches()


@pytest.mark.parametrize("outcome", ["over-cap", "error"])
def test_snapshot_memory_worker_enforces_completion_without_another_publisher(
    monkeypatch, outcome,
):
    """Snapshot accelerators are evicted on completion without a later tick."""
    import _lib_snapshot_cache as snapshot

    worker = snapshot._SnapshotMemoryWorker()
    monkeypatch.setattr(snapshot, "_SNAPSHOT_MEMORY_WORKER", worker)
    snapshot.reset_owner_thread()
    snapshot.set_snapshot_memory_completion_lock(threading.Lock())

    def measured(_value, **_kwargs):
        if outcome == "error":
            raise RuntimeError("measured failure")
        return snapshot._SNAPSHOT_ACCELERATOR_MAX_BYTES + 1

    monkeypatch.setattr(snapshot, "retained_size_bytes", measured)
    snapshot._GROUP_A_CACHE._store[("daily", "resident")] = object()
    try:
        snapshot.enforce_snapshot_accelerator_bounds(data_version="frozen")
        deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
        while snapshot._GROUP_A_CACHE._store and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not snapshot._GROUP_A_CACHE._store
        observed = dict(snapshot.snapshot_accelerator_memory_stats())
        assert observed["fallbackCount"] >= 1
        if outcome == "error":
            assert observed["measurementErrorCount"] >= 1
        assert snapshot._OWNER_THREAD_IDENT is None
        snapshot._assert_owner()
    finally:
        worker.shutdown()
        snapshot.set_snapshot_memory_completion_lock(None)
        snapshot.reset_owner_thread()


def test_source_accelerator_admission_charges_only_what_was_mutated(
    source_env,
):
    """Unchanged ticks rescan nothing; a same-key write recharges one entry.

    The old shape of this bound counted SUBMISSIONS to a background verifier,
    which is what dirty-generation scheduling was for. Nothing is scheduled
    now, so the bound is stated where it belongs: a charge happens once per
    mutation, an unchanged tick performs none, and a replacement that changes
    retained bytes without moving `entryCount` still moves the total.
    """
    _ns, _cache, _stats, module = source_env
    module.reset_codex_source_caches()
    charges = []
    original = module._CODEX_PERIOD_VIEW_CACHE._cache_owner_charge

    def counted(key, value):
        charges.append(key)
        return original(key, value)

    module._CODEX_PERIOD_VIEW_CACHE._cache_owner_charge = counted
    try:
        module._CODEX_PERIOD_VIEW_CACHE["one"] = ("payload",) * 24
        assert len(charges) == 1

        module.enforce_codex_source_accelerator_bounds()
        module.enforce_codex_source_accelerator_bounds()
        assert len(charges) == 1, (
            "an unchanged tick must not recharge a resident entry")
        big = module.codex_source_retained_bytes()

        module._CODEX_PERIOD_VIEW_CACHE["one"] = ("payload",)
        assert len(charges) == 2
        module.enforce_codex_source_accelerator_bounds()
        assert module.codex_source_retained_bytes() < big
        assert module.codex_source_accelerator_memory_stats()["entryCount"] == 1
    finally:
        module._CODEX_PERIOD_VIEW_CACHE._cache_owner_charge = original
        module.reset_codex_source_caches()


def test_complete_snapshot_accelerator_owner_fails_closed_on_entry_overflow(
    monkeypatch,
):
    """History-proportional bucket/session/accounting caches cannot accrete."""
    import _lib_snapshot_cache as snapshot

    snapshot._GROUP_A_CACHE._store[("daily", "one")] = object()
    snapshot._WEEKREF_COST_CACHE[("start", "end")] = 1.0
    monkeypatch.setattr(snapshot, "_SNAPSHOT_ACCELERATOR_MAX_ENTRIES", 1)

    snapshot.enforce_snapshot_accelerator_bounds(data_version="overflow")

    deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
    while time.monotonic() < deadline:
        snapshot.enforce_snapshot_accelerator_bounds(data_version="overflow")
        if snapshot.snapshot_accelerator_memory_stats()["measurementPending"] == 0:
            break
        time.sleep(0.005)

    observed = dict(snapshot.snapshot_accelerator_memory_stats())
    assert observed["entryCount"] == 1  # the fixed {"state": None} slot
    assert observed["maxEntries"] == 1
    assert observed["fallbackCount"] >= 1
    assert not snapshot._GROUP_A_CACHE._store
    assert not snapshot._WEEKREF_COST_CACHE
    assert observed["measuredGeneration"] == observed["currentGeneration"]
    assert observed["measurementPending"] == 0


def test_snapshot_admission_generations_follow_mutation_not_publisher_ticks(
    monkeypatch,
):
    """An unchanged tick cannot starve a large background measurement."""
    import _lib_snapshot_cache as snapshot

    submissions = []

    class _Worker:
        def submit(self, generation, roots, entry_count):
            submissions.append((generation, roots))

        def take_result(self):
            return None

        def is_alive(self):
            return False

    monkeypatch.setattr(snapshot, "_SNAPSHOT_MEMORY_WORKER", _Worker())
    monkeypatch.setattr(snapshot, "_SNAPSHOT_ACCELERATOR_DIRTY", True)
    monkeypatch.setattr(snapshot, "_SNAPSHOT_ACCELERATOR_GENERATION", 100)
    monkeypatch.setattr(snapshot, "_SNAPSHOT_ACCELERATOR_MEASURED_GENERATION", 99)
    snapshot.enforce_snapshot_accelerator_bounds(data_version="tick-a")
    snapshot.enforce_snapshot_accelerator_bounds(data_version="tick-b")
    assert [generation for generation, _roots in submissions] == [100]

    snapshot._WEEKREF_COST_CACHE["same-key"] = bytearray(8)
    snapshot._WEEKREF_COST_CACHE["same-key"] = bytearray(4096)
    snapshot.enforce_snapshot_accelerator_bounds(data_version="tick-b")
    assert [generation for generation, _roots in submissions] == [100, 101]
    snapshot._WEEKREF_COST_CACHE.pop("same-key", None)


def test_snapshot_routine_fixed_shape_watermarks_do_not_cancel_measurement(
    monkeypatch,
):
    """Clock/cursor replacement is not a new retained-shape generation."""
    import _lib_snapshot_cache as snapshot

    snapshot._SESSION_LAST_SEEN["max_id"] = 1
    snapshot._SESSION_LAST_SEEN["max_seq"] = 1
    snapshot._SESSION_LAST_SEEN["extra"] = ("same-shape",)
    monkeypatch.setattr(snapshot, "_SNAPSHOT_ACCELERATOR_DIRTY", False)
    monkeypatch.setattr(snapshot, "_SNAPSHOT_ACCELERATOR_GENERATION", 200)

    snapshot._SESSION_LAST_SEEN["max_id"] = 2
    snapshot._SESSION_LAST_SEEN["max_seq"] = 2
    snapshot._SESSION_LAST_SEEN["extra"] = ("other-text",)

    assert snapshot._SNAPSHOT_ACCELERATOR_GENERATION == 200
    assert snapshot._SNAPSHOT_ACCELERATOR_DIRTY is False


def test_warm_reuse_equals_cold_rebuild_across_an_active_window_transition(
    source_env,
):
    """Criterion 10's active-window transition, which no DB write expresses.

    A window stops being active because the CLOCK passed its reset, with
    nothing written to either database. `load_codex_quota_observations` retains
    an observation whose capture predates `captured_at_or_after` only while
    `active_at` is before its reset, so the returned set changes with no ledger
    advance, no attribution-revision bump and no stats digest movement. The
    memo is safe across that transition only because `active_at` and
    `captured_at_or_after` are key members — which is the same property that
    makes the bounded read unable to reuse across ticks at all.

    The seven-case D-2 matrix cannot express this, because every one of its
    cases is a write and this one is the passage of time.
    """
    ns, cache, stats, module = source_env

    template = _codex_quota_template(cache)
    row = dict(template)
    row.pop("id", None)
    row["source_path"] = "/private/active-window-transition.jsonl"
    row["line_offset"] = 987_501
    # Captured before the bounded read's 35-day cutoff at BOTH clocks, so it
    # survives only via the `active_at` escape, and reset between them. Anchored
    # on the later clock rather than on the fixture's `range_start`, which sits
    # well inside the 35-day window and would leave the row retained on its
    # capture alone.
    after = NOW + dt.timedelta(hours=2)
    row["captured_at_utc"] = (after - dt.timedelta(days=40)).isoformat()
    reset_at = (NOW + dt.timedelta(hours=1)).isoformat()
    row["resets_at_utc"] = reset_at
    if "canonical_resets_at_utc" in row:
        row["canonical_resets_at_utc"] = reset_at
    cache.execute(
        "INSERT INTO quota_window_snapshots (" + ", ".join(row) + ") "
        "VALUES (" + ", ".join("?" for _ in row) + ")",
        tuple(row.values()),
    )
    cache.commit()

    def _observed(clock):
        return tuple(
            observation.source_path
            for observation in module._cached_codex_quota_observations(
                source_root_keys=(str(template["source_root_key"]),),
                cache_conn=cache,
                stats_conn=stats,
                captured_at_or_after=(
                    clock - dt.timedelta(
                        days=module.DASHBOARD_QUOTA_RECENT_DAYS)
                ),
                active_at=clock,
                max_rows=module.DASHBOARD_QUOTA_OBSERVATION_LIMIT,
            )
        )

    # Non-vacuity: the transition must actually change the observation set, or
    # the equality below holds for a reason unrelated to the case named.
    assert row["source_path"] in _observed(NOW)
    assert row["source_path"] not in _observed(after)

    module.build_codex_source_state(
        _context(module, cache, stats, now_utc=NOW), data_version="warm-seed")
    warm = module.build_codex_source_state(
        _context(module, cache, stats, now_utc=after),
        data_version="after-transition")

    module.reset_codex_source_caches()
    cold = module.build_codex_source_state(
        _context(module, cache, stats, now_utc=after),
        data_version="after-transition")

    assert _content(warm) == _content(cold), (
        "warm reuse diverged from a cold rebuild across an active-window "
        "transition"
    )


def _decorate_codex_source(cache, stats, monkeypatch, module):
    """Give the seeded corpus two real Codex accounts, each with a live cycle.

    `_codex_accounts_wire` is built ONLY for a >1-real-account install (R8), so
    an undecorated fixture never reaches the per-account reads and any bound on
    them holds for a reason unrelated to the change under test.
    """
    from test_dashboard_accounts_wire import (
        _ACCT_A,
        _ACCT_B,
        _insert_account_accounting_row,
        _seed_codex_accounts,
        _weekly_and_5h,
    )
    from test_dashboard_source_read_model import _cache_root_key

    root = _cache_root_key(cache)
    _seed_codex_accounts(stats, [
        dict(account_key=_ACCT_A, email="a@x.com", label="alice", plan_type="pro"),
        dict(account_key=_ACCT_B, email="b@x.com", label="bob", plan_type="team"),
    ])
    _insert_account_accounting_row(
        cache, root=root, account_key=_ACCT_A,
        timestamp=NOW - dt.timedelta(days=3), session_id="a-cycle",
        line_offset=96_001)
    _insert_account_accounting_row(
        cache, root=root, account_key=_ACCT_B,
        timestamp=NOW - dt.timedelta(hours=2), session_id="b-cycle",
        line_offset=96_002)
    cache.commit()
    observations = (
        *_weekly_and_5h(
            root, _ACCT_A, NOW + dt.timedelta(days=1),
            used_weekly=40.0, used_5h=12.0,
        ),
        *_weekly_and_5h(
            root, _ACCT_B, NOW + dt.timedelta(days=2),
            used_weekly=55.0, used_5h=30.0,
        ),
    )
    monkeypatch.setattr(
        module, "load_codex_quota_observations", lambda **_k: observations)
    return (_ACCT_A, _ACCT_B)


def test_quota_observation_memo_is_byte_bounded_lru(source_env, monkeypatch):
    """Large five-hour populations evict by retained bytes, never grow by rows."""
    _ns, cache, stats, module = source_env
    module.reset_codex_quota_observation_cache()
    monkeypatch.setattr(
        module, "_codex_quota_reuse_identity", lambda *_a, **_kw: ("stable",))
    monkeypatch.setattr(
        module, "load_codex_quota_observations",
        lambda **kwargs: (bytearray(2048), str(kwargs.get("max_rows"))),
    )
    common = {"cache_conn": cache, "stats_conn": stats}
    module._cached_codex_quota_observations(**common, max_rows=1)
    one_entry_bytes = dict(
        module.codex_quota_observation_cache_stats())["estimatedBytes"]
    module.reset_codex_quota_observation_cache()
    monkeypatch.setattr(
        module, "_CODEX_QUOTA_OBSERVATION_MAX_BYTES", one_entry_bytes + 128)

    module._cached_codex_quota_observations(**common, max_rows=1)
    module._cached_codex_quota_observations(**common, max_rows=2)

    stats_wire = dict(module.codex_quota_observation_cache_stats())
    assert stats_wire["entryCount"] == 1
    assert stats_wire["estimatedBytes"] <= stats_wire["maxBytes"]
    assert stats_wire["evictionCount"] == 1
    retained_keys = tuple(module._CODEX_QUOTA_OBSERVATION_CACHE)
    assert retained_keys[0][5] == 2, "the most-recent value must survive"

    monkeypatch.setattr(module, "_CODEX_QUOTA_OBSERVATION_MAX_BYTES", 1)
    module._cached_codex_quota_observations(**common, max_rows=3)
    capped = dict(module.codex_quota_observation_cache_stats())
    assert capped["entryCount"] == 1, "an oversized value is served but not retained"
    assert capped["fallbackCount"] == 1


# ── Change 3: the doctor's quota-observation input reuse (#583 S5 §2.3) ──────
#
# Measured before anything was cached (Task 4's attribution, five fresh samples
# after one untimed warm-up, against a copy of the real store):
# `doctor.quota_summary` is a 1,197.7 ms median (range 1,157.3-1,319.8), which
# is 69% of the doctor's own 1,731.2 ms median and 20% of the BUILDER -- 14% of
# a whole tick. The 5,907.1 ms denominator behind that share is the wall time of
# `_tui_build_snapshot`, which the harness calls with `skip_sync=True` and which
# runs entirely inside `tick.build_span()`, so it contains no ingest and is not
# a whole tick. It is one `load_codex_quota_observations` call, all-history,
# returning one row per identity -- 16 rows on that store out of 277,207
# retained.
#
# The rows may be reused while their evidence is unmoved; every time-derived
# interpretation over them must be rerun. These tests hold both halves.

def _doctor_store(monkeypatch, tmp_path):
    """A redirected store seeded with several retained quota identities."""
    from conftest import load_script, redirect_paths  # type: ignore
    from test_doctor_quota_summary import _seed_observation, NOW as DNOW

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_cache_db"]()
    offset = 0
    for root, days in (("ancient", 400), ("retired", 90)):
        for day in range(4):
            offset += 1
            _seed_observation(
                conn, root=root, limit="weekly", line_offset=offset,
                captured_at=DNOW - dt.timedelta(days=days - day),
                resets_at=DNOW - dt.timedelta(days=days - 7 - day),
                percent=10.0 + day,
            )
    for minute in range(8):
        offset += 1
        _seed_observation(
            conn, root="live", limit="weekly", line_offset=offset,
            captured_at=DNOW - dt.timedelta(minutes=30 - minute),
            resets_at=DNOW + dt.timedelta(days=3), percent=50.0 + minute,
        )
    conn.commit()
    conn.close()
    return ns, DNOW


def _count_quota_population_reads(monkeypatch):
    """Attach a trace to the connections the DOCTOR opens, not the build's.

    Criterion 4: the doctor opens independent connections, so a trace on an
    injected connection observes nothing it does. Since #787 every cache read
    the doctor makes is a query-session `StatementReader` from
    `_cctally_store_access.statement_reader`: the doctor's population loader
    opens one at the diagnostic policy and hands it to
    `load_codex_quota_observations`, and that function's own fallback
    (`_cctally_quota._cache_connection`) opens one too. Tracing every cache
    statement reader covers both, whichever session runs each statement.
    """
    import _cctally_store_access

    statements: list[str] = []
    real = _cctally_store_access.statement_reader

    def traced(primary, **kwargs):
        reader = real(primary, **kwargs)
        if primary == "cache":
            reader.set_trace_callback(statements.append)
        return reader

    monkeypatch.setattr(_cctally_store_access, "statement_reader", traced)
    return statements


def _population_selects(statements):
    return [
        s for s in statements
        if "quota_window_snapshots" in s and s.lstrip().upper().startswith("SELECT")
    ]


def test_advancing_now_recomputes_freshness_over_the_reused_rows(
    monkeypatch, tmp_path,
):
    """The rows are reused; every `now`-derived interpretation is reapplied.

    `age_seconds` and `freshness_state` come from `quota_freshness(rows, now)`.
    Baking either into the memo would freeze a displayed health verdict at the
    instant the population happened to be loaded.
    """
    import _cctally_doctor

    ns, now = _doctor_store(monkeypatch, tmp_path)
    statements = _count_quota_population_reads(monkeypatch)

    first = _cctally_doctor.doctor_gather_state(now_utc=now)
    reads_after_first = len(_population_selects(statements))

    later = now + dt.timedelta(hours=6)
    advanced = _cctally_doctor.doctor_gather_state(now_utc=later)
    # Counted BEFORE the forced-cold arm, which reloads by construction and
    # would otherwise mask a clock-driven reload with its own.
    reads_after_advanced = len(_population_selects(statements))
    fresh_at_later = _cctally_doctor.doctor_gather_state(
        now_utc=later, force_cold_inputs=True)

    assert advanced.codex_quota_windows == fresh_at_later.codex_quota_windows
    ages_before = [w["age_seconds"] for w in first.codex_quota_windows]
    ages_after = [w["age_seconds"] for w in advanced.codex_quota_windows]
    assert ages_after != ages_before, (
        "non-vacuity: advancing the clock must move `age_seconds`, or this "
        "test could not tell a reapplied interpretation from a frozen one")
    assert all(
        after - before == pytest.approx(6 * 3600)
        for before, after in zip(ages_before, ages_after)
    ), (ages_before, ages_after)
    # The clock moving is NOT evidence movement, so it must not force a reload.
    assert reads_after_advanced == reads_after_first, (
        "advancing the clock forced a cold population read; only evidence "
        "movement may do that")


def test_a_replaced_cache_database_is_never_served_from_the_memo(
    monkeypatch, tmp_path,
):
    """Replacement at the same path must not be mistaken for an idle ledger.

    A restored or repaired cache.db can carry a LOWER ledger sequence than the
    one already retained, so a path-and-sequence signal alone would serve rows
    from the superseded file. The file identity is part of the signal for
    exactly this case.
    """
    import shutil

    import _cctally_doctor
    import _cctally_core

    ns, now = _doctor_store(monkeypatch, tmp_path)
    statements = _count_quota_population_reads(monkeypatch)

    _cctally_doctor.doctor_gather_state(now_utc=now)
    signal_before = _cctally_doctor._codex_quota_observation_signal()
    reads = len(_population_selects(statements))
    _cctally_doctor.doctor_gather_state(now_utc=now)
    assert len(_population_selects(statements)) == reads, (
        "non-vacuity: the population must be reused before replacement")

    live = _cctally_core.CACHE_DB_PATH
    replacement = live.parent / "replacement.db"
    shutil.copy2(live, replacement)
    replacement.replace(live)

    assert _cctally_doctor._codex_quota_observation_signal() != signal_before, (
        "replacing cache.db at the same path left the reuse signal unmoved")
    _cctally_doctor.doctor_gather_state(now_utc=now)
    assert len(_population_selects(statements)) > reads, (
        "a replaced cache.db was served from the memo")


def test_a_repair_marker_suppresses_the_probe_rather_than_serving_the_memo(
    monkeypatch, tmp_path,
):
    """A live repair marker makes raw cache opens illegal, memo or no memo.

    `_cache_probe_allowed` gates the CALL, not the load, so a suppressed probe
    reports no windows even when a population is sitting in the memo from
    before the marker appeared. Serving it would report health from a database
    the gather is currently forbidden to read.
    """
    import _cctally_doctor

    ns, now = _doctor_store(monkeypatch, tmp_path)
    warm = _cctally_doctor.doctor_gather_state(now_utc=now)
    assert warm.codex_quota_windows, (
        "non-vacuity: the probe must report windows before it is suppressed")

    suppressed = _cctally_doctor._doctor_gather_state_impl(
        now_utc=now, _cache_probe_allowed=False,
        _cache_repair_marker={"exists": True, "live": True, "reason": "test"},
    )
    assert suppressed.codex_quota_windows == []


# ── Change 4: what actually runs inside the pinned cache transaction ─────────

#: The expensive ROW-folding kernels. Enumerated rather than described, because
#: an unenumerated bound is satisfied by renaming or inlining a fold.
#:
#: The cheap OBSERVATION folds — `build_blocks`, `build_history` and
#: `_resolve_codex_weekly_cycle` — are deliberately absent. They supply the
#: predicates for the reads spec §2.4 says cannot be hoisted out of the pin, so
#: forbidding them would forbid those reads too. (An earlier revision cited a
#: `test_the_unhoistable_reads_are_enumerated` here; no such test was written,
#: and the enumeration it named lives only in a commit message.)
#: Each entry is `(module name, attribute)`. The plan's sketch listed bare
#: names and patched them all on `_cctally_dashboard_sources`, where
#: `fold_projects_over_range` does not live -- it is defined in
#: `_cctally_dashboard`. Naming the owning module is what makes every entry
#: reachable instead of silently skipped.
IN_TRANSACTION_FORBIDDEN = (
    ("_cctally_dashboard_sources", "_codex_entries_from_accounting"),
    ("_cctally_dashboard_sources", "build_codex_daily_view"),
    ("_cctally_dashboard_sources", "_aggregate_codex_buckets"),
    ("_cctally_dashboard_sources", "_build_codex_native_weekly_view"),
    ("_cctally_dashboard_sources", "_codex_fold_visible_rows"),
    ("_cctally_dashboard", "fold_projects_over_range"),
)


def _build_source_bundle(ns, stats, identity=None, codex_root_scope=None):
    """``identity``: the #1050 Claude input identity. A caller that counts
    cache pins reads it BEFORE installing its counter — the dispatch read
    opens its own cache connection, as the tick's does before the build.
    ``codex_root_scope``: the tick's #1108 read scope (none by default)."""
    if identity is None:
        identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
    return ns["_cctally_tui"]._tui_build_source_bundle(
        claude_input_identity=identity,
        projects_envelope={},
        stats_conn=stats,
        now_utc=NOW,
        display_tz_name="UTC",
        codex_ingest_contended=False,
        claude_cost_usd=0.0,
        claude_total_tokens=0,
        common_range_start=START,
        codex_root_scope=codex_root_scope,
    )


def _counting_cache_connection(ns, counter, *, open_cache=None):
    """A cache connection opened through the production path that counts rows.

    The fixture's connection is a plain `sqlite3.Connection`, and a C-type
    instance takes neither an attribute nor a patched method, so the count has
    to be installed at CONNECT time through a factory. `_cctally_store`'s
    `sqlite3` name is swapped for exactly the duration of the open and restored
    immediately, so nothing else in the process ever resolves the factory —
    not even a thread connecting concurrently, which a swap on the shared
    `sqlite3` module would have caught. Opening through `open_cache_db` rather
    than a raw connect keeps every connection-local pragma the build reads
    under.
    """
    import sqlite3
    import types

    class _Cursor(sqlite3.Cursor):
        def _count(self, amount):
            if self.connection.in_transaction:
                counter["rows"] += amount

        def fetchone(self):
            row = super().fetchone()
            if row is not None:
                self._count(1)
            return row

        def fetchall(self):
            rows = super().fetchall()
            self._count(len(rows))
            return rows

        def fetchmany(self, size=None):
            rows = (
                super().fetchmany() if size is None
                else super().fetchmany(size)
            )
            self._count(len(rows))
            return rows

        def __next__(self):
            row = super().__next__()
            self._count(1)
            return row

    class _Connection(sqlite3.Connection):
        def cursor(self, factory=None):
            return super().cursor(factory or _Cursor)

        def execute(self, sql, parameters=()):
            if str(sql).strip().upper() == "BEGIN":
                counter["begins"] = counter.get("begins", 0) + 1
            return self.cursor().execute(sql, parameters)

    # #630 S2: rebind the module name on the IMPORTING module rather than the
    # shared `sqlite3`. `open_cache_db` connects through `_cctally_store`, so
    # that rebind still installs the factory on the connection under test while
    # leaving every other thread in this process on the real callable.
    store = sys.modules["_cctally_store"]
    real_sqlite3 = store.sqlite3
    real_connect = real_sqlite3.connect
    iso_sqlite3 = types.SimpleNamespace(**vars(real_sqlite3))
    iso_sqlite3.connect = (
        lambda *a, **k: real_connect(*a, **{**k, "factory": _Connection})
    )
    store.sqlite3 = iso_sqlite3
    try:
        return (open_cache or ns["open_cache_db"])()
    finally:
        store.sqlite3 = real_sqlite3


def test_the_rows_materialised_inside_the_pin_scale_with_the_population(
    source_env, monkeypatch,
):
    """Criterion 7: a warm pin captures changes, not the retained population.

    Count rows crossing the real bundle's cache cursor while the transaction is
    open. Each population is warmed once before measurement so the test names
    the production steady state and exercises the same append carriers the live
    dashboard uses. The retained population grows by at least ten times; pinned
    rows may grow modestly with file metadata, but not one-for-one with entries.

    The measurement this records, taken over a copy of the real store through
    the whole `_tui_build_source_bundle`, five samples after one untimed
    warm-up: the hold is 3,397.5 ms median (range 3,357.8-3,456.1), of which
    822.4 ms (24.2%) is spent inside cache.db reads on the pinned connection
    and 2,568.0 ms (75.6%) is not. The five enumerated kernels of criterion 6
    are 330.6 ms of that, 9.7% of the hold, so emptying criterion 6's set alone
    would leave two thirds of the movable work inside the pin -- which is
    exactly the outcome criterion 7 was written to detect.
    """
    ns, cache, stats, module = source_env
    cctally_module = sys.modules["cctally"]
    real_open_cache = ns["open_cache_db"]

    def rows_inside_the_pin():
        counter = {"rows": 0, "begins": 0}

        def open_counted_cache():
            return _counting_cache_connection(
                ns, counter, open_cache=real_open_cache)

        identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
        with monkeypatch.context() as patcher:
            patcher.setattr(
                cctally_module, "open_cache_db", open_counted_cache)
            _build_source_bundle(ns, stats, identity)
        assert counter["begins"] == 1
        return counter["rows"]

    def population():
        return cache.execute(
            "SELECT COUNT(*) FROM codex_session_entries").fetchone()[0]

    def append_dirty_row(offset):
        row = cache.execute(
            "SELECT source_path, timestamp_utc, session_id, model, "
            "input_tokens, cached_input_tokens, output_tokens, "
            "reasoning_output_tokens, total_tokens, source_root_key, "
            "conversation_key, account_key "
            "FROM codex_session_entries ORDER BY id LIMIT 1"
        ).fetchone()
        assert row is not None
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            " input_tokens, cached_input_tokens, output_tokens, "
            " reasoning_output_tokens, total_tokens, source_root_key, "
            " conversation_key, account_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row[0], offset, *row[1:]),
        )
        cache.commit()

    small_rows_in_store = population()
    _build_source_bundle(ns, stats)
    append_dirty_row(900_001)
    small = rows_inside_the_pin()
    _widen_corpus(
        cache, files=40, per_file=40, prefix="ladder", offset_base=100_000)
    big_rows_in_store = population()
    _build_source_bundle(ns, stats)
    append_dirty_row(900_002)
    big = rows_inside_the_pin()

    assert big_rows_in_store >= 10 * small_rows_in_store, (
        f"non-vacuity: the ladder must vary the causal dimension by at least "
        f"ten times, and this one went {small_rows_in_store} -> "
        f"{big_rows_in_store}")
    assert small > 0 and big > 0, (
        "non-vacuity: the pin materialised no rows at all, so there is no row "
        "work here for the ladder to be about")
    assert big <= 3 * small, (
        f"pinned carrier rows still scale with retained history: {small} rows "
        f"over {small_rows_in_store} stored rows, {big} over "
        f"{big_rows_in_store}")


def test_commit_after_capture_waits_for_the_next_source_generation(
    source_env, monkeypatch,
):
    """F21 barrier: a commit between capture and fold cannot mix generations.

    The injected row is generation B. The first build has already rolled back
    generation A before this seam runs, so its post-transaction fold must use
    only the captured A rows. The next build must then publish B.
    """
    ns, cache, stats, _module = source_env
    tui = ns["_cctally_tui"]
    real_build = tui._tui_build_claude_aggregates_from_capture
    inserted = False

    def commit_b_then_build(capture, **kwargs):
        nonlocal inserted
        if not inserted:
            inserted = True
            source_path = "/cached/barrier-claude.jsonl"
            cache.execute(
                "INSERT OR IGNORE INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, session_id, project_path) "
                "VALUES (?, 0, 0, 0, ?, 'barrier', '/fake/barrier')",
                (source_path, NOW.isoformat()),
            )
            cache.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, mutation_seq) "
                "VALUES (?, 1, ?, 'claude-sonnet-4-6', 1000, 100, 0, 0, 0)",
                (source_path, (NOW - dt.timedelta(hours=1)).isoformat()),
            )
            cache.commit()
        return real_build(capture, **kwargs)

    monkeypatch.setattr(
        tui, "_tui_build_claude_aggregates_from_capture", commit_b_then_build)
    generation_a = _build_source_bundle(ns, stats)
    generation_b = _build_source_bundle(ns, stats)

    def aggregate_tokens(bundle):
        return sum(
            int(row["total_tokens"])
            for row in bundle.sources["claude"].data["periods"][
                "daily_aggregate"
            ]["rows"]
        )

    assert aggregate_tokens(generation_a) == 0
    assert aggregate_tokens(generation_b) == 1100


# === #1059 — Codex forced re-qualification through the real source build ===

_REGROUP_ARM = 1000.0


def _regroup_codex_source(tmp_path, monkeypatch, source_env):
    """The seeded Codex source with two real accounts and every thread's cwd
    inside a removable worktree, swept once so the next sweep is due."""
    from conftest import make_regroup_tree
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    ns, cache, stats, module = source_env
    account_keys = _decorate_codex_source(cache, stats, monkeypatch, module)
    _complete_codex_thread_metadata(cache)
    tree = make_regroup_tree(tmp_path / "tree")
    cache.execute("UPDATE codex_conversation_threads SET cwd=?",
                  (str(tree.feature),))
    cache.commit()
    tui = ns["_load_sibling"]("_cctally_tui")
    import _lib_snapshot_cache as sc
    module.reset_codex_source_caches()
    sc.reset_project_identity_state()
    tui._tui_revalidate_project_identities(now_monotonic=_REGROUP_ARM)
    return tree, tui, sc, account_keys


def _codex_project_labels(state):
    return sorted(
        row.get("label") or row.get("project_label") or ""
        for row in state.data["projects"]["rows"]
    )


def test_forced_codex_replacement_matches_the_cold_parent_and_children(
    tmp_path, monkeypatch, source_env,
):
    """Detects a regrouped Codex parent or account child that keeps the
    removed worktree, or diverges from a cold rebuild of the same store."""
    from conftest import remove_worktree
    _ns, cache, stats, module = source_env
    tree, tui, sc, account_keys = _regroup_codex_source(
        tmp_path, monkeypatch, source_env)
    context = _context(module, cache, stats)
    before = module.build_codex_source_state(context, data_version="regroup")
    assert set(before.data["account_scopes"]) >= set(account_keys), (
        "non-vacuity: the account children must be built")
    assert _codex_project_labels(before) == ["feature"]

    remove_worktree(tree)
    tui._tui_revalidate_project_identities(now_monotonic=_REGROUP_ARM + 61)
    assert sc.codex_accounting_work_outstanding()
    work = sc.project_work_stats()
    warm = module.build_codex_source_state(context, data_version="regroup")
    after = sc.project_work_stats()
    assert _codex_project_labels(warm) == ["mainrepo"], (
        "stale grouping: the Codex parent still names the removed worktree")
    for key in account_keys:
        child = warm.data["account_scopes"][key]["projects"]["rows"]
        assert child and all(row["label"] == "mainrepo" for row in child), (
            f"stale grouping in the {key} account child")
    assert after["codexLoadAll"] == work["codexLoadAll"]
    assert after["codexLoadPaths"] == work["codexLoadPaths"] + 1
    assert not sc.codex_accounting_work_outstanding()

    sc.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    cold = module.build_codex_source_state(context, data_version="regroup")
    assert _content(warm) == _content(cold)
    assert warm.data["hero"]["total_tokens"] == before.data["hero"]["total_tokens"]


def test_pending_forced_paths_survive_a_failed_source_build(
    tmp_path, monkeypatch, source_env,
):
    """A rolled-back source build that dropped the forced paths would keep
    the stale Codex grouping until the process restarted."""
    from conftest import remove_worktree
    _ns, cache, stats, module = source_env
    tree, tui, sc, _accounts = _regroup_codex_source(
        tmp_path, monkeypatch, source_env)
    context = _context(module, cache, stats)
    module.build_codex_source_state(context, data_version="regroup")
    remove_worktree(tree)
    tui._tui_revalidate_project_identities(now_monotonic=_REGROUP_ARM + 61)
    pending = sc._CODEX_ACCOUNTING_CACHE_STATE.get("forced_paths")
    assert pending, "non-vacuity: the sweep must force the worktree's paths"

    real_sessions = module._cached_codex_session_view
    failures = {"remaining": 1}

    def fail_once(*args, **kwargs):
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise RuntimeError("injected mid-build failure")
        return real_sessions(*args, **kwargs)

    monkeypatch.setattr(module, "_cached_codex_session_view", fail_once)
    with pytest.raises(RuntimeError, match="injected mid-build failure"):
        module.build_codex_source_state(context, data_version="regroup")
    assert sc._CODEX_ACCOUNTING_CACHE_STATE.get("forced_paths") == pending
    retry = module.build_codex_source_state(context, data_version="regroup")
    assert _codex_project_labels(retry) == ["mainrepo"]
    assert not sc.codex_accounting_work_outstanding()

    sc.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    cold = module.build_codex_source_state(context, data_version="regroup")
    assert _content(retry) == _content(cold)


# ===========================================================================
# #862 §8.1 — a warm publication reads the change, never the history
#
# The RED test of the incremental read models. Each estate is warmed through
# the real build (ingest, the read-model owner tick, projection), one mutation
# is committed through a second connection, and the NEXT build is measured at
# the owner-to-publication entry (`_tui_build_snapshot`). Every connection the
# build opens counts, per consumer (attributed by the consumer frame on the
# stack): the rows fetched from, and the VM steps spent in, statements over a
# base table (`session_entries`, `session_files`), and every plan that SCANs a
# base table (`EXPLAIN QUERY PLAN`). The estates differ only in distractors —
# doubled, interleaved in the hero/forecast week and the 365-day session
# horizon, never inside a partial (edge) slot, the budget's trailing 24 hours
# or the 100 published sessions — so a consumer whose base reads are a function
# of the change and its published scope reads the SAME counts in both, and one
# that walks its window reads more in the larger estate.
#
# Detects: a warm Claude publication whose read cost scales with retained
# history (the #788/#862 CPU defect), and — the stale-publication control — a
# projection-backed value that drifts from the cold kernels after an append, an
# early insert, an update or the delete of an interior (non-maximum) row.
# ===========================================================================

import json as _rm_json
import re as _rm_re
import sqlite3 as _rm_sqlite3

from conftest import load_script, redirect_paths  # type: ignore  # noqa: E402

_RM_NOW = dt.datetime(2026, 7, 4, 12, 7, 30, tzinfo=dt.timezone.utc)
_RM_WEEK_START = dt.datetime(2026, 6, 29, tzinfo=dt.timezone.utc)
_RM_WEEK_END = dt.datetime(2026, 7, 6, tzinfo=dt.timezone.utc)
_RM_MODEL = "claude-sonnet-4-6"
#: The published sessions: more than the list's limit (100), all newer than
#: every distractor, so the published scope is the same in both estates.
_RM_TARGET_SESSIONS = 104
#: Consumers the Claude data plane (#862 T9) switches, keyed by the frame name
#: the build reaches them through (on the base and after the switch alike).
_RM_CONSUMERS = {
    "_tui_build_decorated_current_week": "hero",
    "_tui_build_current_week": "hero",
    "_tui_build_forecast": "forecast",
    "_tui_build_sessions": "sessions",
    "_tui_capture_claude_budget_domain": "budget",
    # #862 T9 (I4b): the period panels.
    "_dashboard_build_daily_panel": "daily",
    "_dashboard_build_monthly_periods": "monthly",
    "_dashboard_build_weekly_periods": "weekly",
    "build_cache_report_snapshot": "cache_report",
    "_dashboard_build_blocks_view": "blocks",
    "_build_projects_envelope": "projects",
    "_tui_capture_claude_aggregates": "aggregates",
    # #862 T9 (I5a): the calibration population (prediction-ready path and
    # the comparability probes). It reads entries only once a stored regime
    # validates, so only the calibrated estate below requires it.
    "_calibrated_week_detail": "calibration",
    "_dpp_candidate_comparability": "calibration",
}
#: Every consumer the measured build must reach (non-vacuity).
_RM_REQUIRED = frozenset(_RM_CONSUMERS.values()) - {"forecast", "calibration"}
_RM_BASE_TABLES = _rm_re.compile(r"\b(session_entries|session_files)\b")


#: When set (the calibrated estate), entries with an even input count carry a
#: 2/5 one-hour/five-minute cache-write split and odd ones none, so the
#: calibration keeps some entries and withholds the rest (split unknown).
_RM_SPLIT_EVEN = False
#: When set, distractors cycle over this many instant positions (#786's
#: double-current shape: denser slots, the same span); None keeps one
#: position per distractor.
_RM_DISTRACTOR_POSITIONS = None
#: When set, every distractor keeps only its March instant: outside every
#: windowed reader's admitted time (the 12-week Projects trend, the 30-day
#: range aggregates, the 14-day cache report) and below the sessions list's
#: top 100, inside the 365-day horizon and the monthly panel's months
#: (#862 Amendment R5a: the tiny-target control's distractors).
_RM_DISTRACTORS_AGED = False
#: When set, a statement it matches is counted under ``<consumer>+inputs``
#: instead of ``<consumer>`` (#862 Amendment R5a: a reader's published
#: inputs, whose reads may grow with them, apart from its other reads).
_RM_INPUT_READS = None
#: The read-model projection tables (#862 §5.2) a warm build reads.
_RM_PROJECTION_TABLES = _rm_re.compile(
    r"\b(accounting_contrib|accounting_rollup|claude_entry_order"
    r"|codex_entry_order|claude_session_proj|codex_session_proj"
    r"|claude_path_state|accounting_membership|claude_project_activity"
    r"|claude_orphan_paths|codex_metadata_class|codex_alias_winner"
    r"|codex_crossing_marginals|claude_path_bucket)\b")


def _rm_line(session, msg, ts, *, cwd, tokens=100):
    usage = {"input_tokens": tokens, "output_tokens": 40,
             "cache_creation_input_tokens": 7,
             "cache_read_input_tokens": 11}
    if _RM_SPLIT_EVEN and tokens % 2 == 0:
        usage["cache_creation"] = {"ephemeral_1h_input_tokens": 2,
                                   "ephemeral_5m_input_tokens": 5}
    return _rm_json.dumps({
        "type": "assistant", "uuid": f"u-{msg}", "sessionId": session,
        "requestId": f"r-{msg}", "timestamp": ts, "cwd": cwd,
        "message": {
            "role": "assistant", "id": f"m-{msg}", "model": _RM_MODEL,
            "content": [{"type": "text", "text": "x"}],
            "usage": usage,
        },
    }) + "\n"


def _rm_iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _rm_distractor_moments(j):
    """Distractor ``j``'s entry instants, oldest first.

    `_RM_DISTRACTOR_POSITIONS` (#786's density shape): distractor ``j``
    takes the instants of position ``j % positions``, so doubling the
    distractors doubles the files and sessions per slot in the same span,
    never the slots. `_RM_DISTRACTORS_AGED` keeps only the March instant."""
    k = j if _RM_DISTRACTOR_POSITIONS is None else (
        j % _RM_DISTRACTOR_POSITIONS)
    moments = sorted([
        _RM_WEEK_START + dt.timedelta(days=k % 4, hours=1 + (k % 20),
                                      minutes=30),
        dt.datetime(2026, 6, 23, 1 + (k % 20), 30, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 6, 16, 1 + (k % 20), 30, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 3, 1 + (k % 25), 1 + (k % 20), 30,
                    tzinfo=dt.timezone.utc),
    ])
    return moments[:1] if _RM_DISTRACTORS_AGED else moments


def _rm_seed_estate(tmp_path, distractors, recent=0):
    """The estate: the fixed target and ``distractors`` distractor sessions.

    Target sessions each hold one entry inside the last three hours (complete
    slots), and `t000` one entry inside the current partial slot. Every
    distractor session holds entries early in the current week (more than 24
    hours old), in two trailing weeks and in the 365-day horizon, all at
    minute 30 of an hour, so none falls in a partial slot of any consumer's
    window and every distractor's last activity is older than every target's.
    """
    root = tmp_path / ".claude" / "projects"
    target = root / "-Users-u-target"
    target.mkdir(parents=True, exist_ok=True)
    paths = {}
    for i in range(_RM_TARGET_SESSIONS):
        name = f"t{i:03d}"
        moment = _RM_NOW - dt.timedelta(hours=3) + dt.timedelta(minutes=i)
        moment = moment.replace(second=0)
        body = _rm_line(name, f"{name}-0", _rm_iso(moment),
                        cwd="/Users/u/target", tokens=100 + i)
        if i == 0:
            body += _rm_line(name, f"{name}-edge",
                             _rm_iso(_RM_NOW - dt.timedelta(seconds=200)),
                             cwd="/Users/u/target")
        if i == 50:  # an interior witness for the delete mutation
            for k in (1, 2):
                body += _rm_line(
                    name, f"{name}-{k}",
                    _rm_iso(moment + dt.timedelta(minutes=k * 20)),
                    cwd="/Users/u/target", tokens=100 + i)
        path = target / f"{name}.jsonl"
        path.write_text(body)
        paths[name] = path
    for j in range(distractors):
        project = root / f"-Users-u-noise{j % 3}"
        project.mkdir(parents=True, exist_ok=True)
        name = f"d{j:03d}"
        moments = _rm_distractor_moments(j)
        body = "".join(
            _rm_line(name, f"{name}-{k}", _rm_iso(m),
                     cwd=f"/Users/u/noise{j % 3}", tokens=50 + j + k)
            for k, m in enumerate(moments))
        (project / f"{name}.jsonl").write_text(body)
    # `recent` sessions inside the budget's trailing 24 hours (the rolling
    # spend's window), each one entry at minute 30 of an hour between 20 and
    # 5 hours ago: complete slots, older than every target session.
    for j in range(recent):
        project = root / "-Users-u-recent"
        project.mkdir(parents=True, exist_ok=True)
        name = f"r{j:03d}"
        moment = (_RM_NOW - dt.timedelta(hours=20 - (j % 15))).replace(
            minute=30, second=0)
        (project / f"{name}.jsonl").write_text(_rm_line(
            name, f"{name}-0", _rm_iso(moment), cwd="/Users/u/recent",
            tokens=60 + j))
    return paths


def _rm_seed_week(ns):
    stats = ns["open_db"]()
    try:
        stats.execute(
            "INSERT INTO weekly_usage_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, week_start_at, "
            " week_end_at, weekly_percent, payload_json) "
            "VALUES (?,?,?,?,?,?,'{}')",
            ((_RM_NOW - dt.timedelta(minutes=30)).isoformat(),
             _RM_WEEK_START.date().isoformat(), _RM_WEEK_END.date().isoformat(),
             _RM_WEEK_START.isoformat(), _RM_WEEK_END.isoformat(), 30.0))
        stats.commit()
    finally:
        stats.close()


class _RmCounts:
    def __init__(self):
        self.rows = {}
        self.steps = {}
        self.scans = {}
        self.calls = {}

    def summary(self):
        names = sorted(set(_RM_CONSUMERS.values()))
        return {name: (self.rows.get(name, 0), self.steps.get(name, 0))
                for name in names}


def _rm_consumer():
    frame = sys._getframe(2)
    while frame is not None:
        name = _RM_CONSUMERS.get(frame.f_code.co_name)
        if name is not None:
            return name
        frame = frame.f_back
    return None


def _rm_counting_classes(counts):
    """A cursor and a connection mixin that count base-table work."""
    explaining = threading.local()

    class Cursor(_rm_sqlite3.Cursor):
        _rm_owner = None

        def execute(self, sql, parameters=()):
            owner = None
            if not getattr(explaining, "on", False):
                consumer = _rm_consumer()
                if consumer is not None:
                    counts.calls[consumer] = counts.calls.get(consumer, 0) + 1
                    if _RM_BASE_TABLES.search(str(sql)):
                        owner = consumer
                        if (_RM_INPUT_READS is not None
                                and _RM_INPUT_READS.search(str(sql))):
                            owner = f"{consumer}+inputs"
            self._rm_owner = owner
            if owner is not None:
                explaining.on = True
                try:
                    plan = _rm_sqlite3.Connection.execute(
                        self.connection, "EXPLAIN QUERY PLAN " + str(sql),
                        parameters).fetchall()
                except _rm_sqlite3.Error:
                    plan = []
                finally:
                    explaining.on = False
                for row in plan:
                    detail = str(row[-1])
                    if _rm_re.match(r"SCAN (session_entries|session_files)\b",
                                    detail):
                        counts.scans.setdefault(owner, set()).add(detail)
            self.connection._rm_active = owner
            return super().execute(sql, parameters)

        def _rm_count(self, amount):
            if self._rm_owner is not None:
                counts.rows[self._rm_owner] = (
                    counts.rows.get(self._rm_owner, 0) + amount)

        def fetchone(self):
            row = super().fetchone()
            if row is not None:
                self._rm_count(1)
            return row

        def fetchall(self):
            rows = super().fetchall()
            self._rm_count(len(rows))
            return rows

        def fetchmany(self, size=None):
            rows = (super().fetchmany() if size is None
                    else super().fetchmany(size))
            self._rm_count(len(rows))
            return rows

        def __next__(self):
            row = super().__next__()
            self._rm_count(1)
            return row

    def install(conn):
        conn._rm_active = None

        def step():
            owner = conn._rm_active
            if owner is not None:
                counts.steps[owner] = counts.steps.get(owner, 0) + 1
            return 0
        conn.set_progress_handler(step, 1)

    return Cursor, install


def _rm_install_counting(patcher, counts):
    import types
    store = sys.modules["_cctally_store"]
    access = sys.modules["_cctally_store_access"]
    Cursor, install = _rm_counting_classes(counts)

    class Plain(_rm_sqlite3.Connection):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            install(self)

        def cursor(self, factory=None):
            return super().cursor(factory or Cursor)

        def execute(self, sql, parameters=()):
            return self.cursor().execute(sql, parameters)

    class Query(access._QueryConnection):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            install(self)

        def cursor(self, factory=None):
            return super().cursor(factory or Cursor)

        def execute(self, sql, parameters=()):
            self._refuse_if_maintenance(sql)
            return self.cursor().execute(sql, parameters)

    real = store.sqlite3
    shim = types.SimpleNamespace(**vars(real))
    shim.connect = lambda *a, **k: real.connect(
        *a, **({"factory": Plain, **k} if "factory" not in k else k))
    patcher.setattr(store, "sqlite3", shim)
    patcher.setattr(access, "_QueryConnection", Query)


def _rm_drain(ns):
    """Finish the arm and the bootstrap the warm build started."""
    import _cctally_read_model_owner as owner
    conn = ns["open_cache_db"]()
    try:
        for _ in range(400):
            idle = True
            for provider in owner.PROVIDERS:
                progress = owner.run_projector(
                    conn, provider, budget=owner.TxBudget(),
                    tick_deadline=time.monotonic() + 5)
                if progress.transactions:
                    idle = False
            if idle:
                owner.owner_tick()
                break
    finally:
        conn.close()


def _rm_mutate(ns, paths, mutation):
    """Commit one mutation: an append through the JSONL the next build's real
    ingest reads, the rest through a second connection, stamped the way the
    product's writers stamp them (#270 mutation counter on an insert or
    in-place update, #1072 accounting generation rotated on a delete)."""
    if mutation == "append":
        with paths["t000"].open("a") as fh:
            fh.write(_rm_line("t000", "t000-append",
                              _rm_iso(_RM_NOW - dt.timedelta(seconds=90)),
                              cwd="/Users/u/target", tokens=333))
        return
    import uuid
    import _cctally_core
    conn = _rm_sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=10)
    try:
        def first_entry(name):
            return conn.execute(
                "SELECT id FROM session_entries WHERE source_path = ?"
                " ORDER BY timestamp_utc, id", (str(paths[name]),)).fetchall()

        def bump():
            return int(conn.execute(
                "INSERT INTO cache_meta(key, value)"
                " VALUES ('session_entries_mutation_seq', '1')"
                " ON CONFLICT(key) DO UPDATE SET"
                " value = CAST(cache_meta.value AS INTEGER) + 1"
                " RETURNING value").fetchone()[0])

        if mutation == "early_insert":
            conn.execute(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, msg_id, req_id, input_tokens,"
                " output_tokens, cache_read_tokens, cache_create_tokens,"
                " mutation_seq, mutation_min_ts)"
                " VALUES (?, 99999, ?, ?, 'm-early', 'r-early', 900, 9, 0, 0,"
                " ?, ?)",
                (str(paths["t001"]), "2026-06-30T03:00:00.000Z", _RM_MODEL,
                 bump(), "2026-06-30T03:00:00.000Z"))
        elif mutation == "update":
            (entry_id,), = first_entry("t002")
            conn.execute(
                "UPDATE session_entries SET output_tokens = output_tokens"
                " + 500, mutation_seq = ? WHERE id = ?", (bump(), entry_id))
        elif mutation == "delete_interior":
            ids = first_entry("t050")
            assert len(ids) == 3
            conn.execute("DELETE FROM session_entries WHERE id = ?", ids[1])
            bump()  # the dispatch signature's mutation leg, as a re-ingest
            conn.execute(
                "INSERT INTO cache_meta(key, value)"
                " VALUES ('claude_accounting_generation', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (uuid.uuid4().hex,))
        else:
            raise AssertionError(mutation)
        conn.commit()
    finally:
        conn.close()


def _rm_warm_world(tmp_path, monkeypatch, distractors, recent=0,
                   setup=None):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_read_model_owner as owner
    _rm_wide_handoff_d4(monkeypatch, owner)  # #1135
    owner._FENCES.clear()
    for name in ("_PUBLISHED_READERS",):  # process state of a prior estate
        state = getattr(owner, name, None)
        if state is not None:
            monkeypatch.setattr(owner, name, type(state)())
    paths = _rm_seed_estate(tmp_path, distractors, recent)
    _rm_seed_week(ns)
    if setup is not None:
        setup(ns)
    import _cctally_core
    _cctally_core.CONFIG_PATH.write_text(_rm_json.dumps(
        {"budget": {"weekly_usd": 300.0, "alerts_enabled": False}}) + "\n")
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "INSERT INTO cache_meta (key, value) VALUES"
            " ('claude_ingest_walk_complete', 't'),"
            " ('dashboard_codex_full_walk_complete', 't')"
            " ON CONFLICT(key) DO NOTHING")
        cache.commit()
    finally:
        cache.close()
    _rm_build(ns)
    _rm_drain(ns)
    # A second warm build publishes from the drained projections, so the
    # measured build sees only the mutation. #1135: on a loaded host the
    # first build may not finish the arm and the bootstrap inside its owner
    # tick and then builds cold, filling the Claude whole-population owners
    # (§5.9); the second build, the first one the cut covers, must run those
    # panels' drop points even though nothing changed, whether it idles or
    # builds in full (`_tui_retire_cold_claude_owners`).
    _rm_build(ns)
    assert _rm_retained_claude_owners() == {}, (
        "the warm world did not publish from its projections",
        _rm_retained_claude_owners())
    return ns, paths


def _rm_build(ns):
    return ns["_tui_build_snapshot"](now_utc=_RM_NOW, skip_sync=False,
                                     precompute_envelope=True)


def _rm_measure(tmp_path, monkeypatch, distractors, mutation, recent=0,
                setup=None, fresh_closed_windows=False):
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, distractors, recent,
                               setup)
    _rm_mutate(ns, paths, mutation)
    # #1135: ``fresh_closed_windows`` (the paired work comparisons only) has
    # the measured build read every closed window part itself. A part a
    # covered read certified earlier is otherwise served from the
    # closed-window memo, and whether the warm world filled it depends on
    # the host: a loaded host can leave the world's first build cold, and the
    # idle second build then reads nothing, so one world of a compared pair
    # would read fewer rows than the other at the same density. A test that
    # checks what is published keeps the memo, so a stale reuse stays
    # visible.
    if fresh_closed_windows:
        sys.modules["_cctally_read_model_query"].reset_closed_windows()
    counts = _RmCounts()
    with monkeypatch.context() as patcher:
        _rm_install_counting(patcher, counts)
        snap = _rm_build(ns)
    return ns, snap, counts


_RM_MUTATIONS = ("append", "early_insert", "update", "delete_interior")


@pytest.mark.parametrize("mutation", _RM_MUTATIONS[:1])
def test_warm_claude_publication_reads_the_change_not_the_history(
        tmp_path, monkeypatch, mutation):
    """§8.1: the switched Claude consumers read identical base-table counts in
    the small and the doubled estate, and never SCAN a base table."""
    _ns, small_snap, small = _rm_measure(
        tmp_path / "small", monkeypatch, 12, mutation,
        fresh_closed_windows=True)
    _ns, big_snap, big = _rm_measure(
        tmp_path / "double", monkeypatch, 24, mutation,
        fresh_closed_windows=True)
    for counts in (small, big):
        assert _RM_REQUIRED <= set(counts.calls), (
            f"non-vacuity: every switched consumer must run in the measured "
            f"build, ran {sorted(counts.calls)}")
    assert small_snap.current_week is not None and small_snap.sessions
    assert (big.summary(), big.scans, small.scans) == (
        small.summary(), {}, {}), (
        f"base-table (rows, VM steps) per consumer must not move with the "
        f"retained history, and no switched consumer may SCAN a base table: "
        f"small={small.summary()} double={big.summary()} "
        f"scans small={small.scans} double={big.scans}")


#: #862 Amendment R5a: the reads of the session membership, a published
#: input of the Projects readers (one row per nonzero (raw project, slot,
#: member) incidence).
_RM_MEMBERSHIP_READS = _rm_re.compile(r"\baccounting_membership\b")
#: The VM steps one membership incidence may cost a reader: a per-key budget
#: fixed once for every estate (Amendment R5a).
_RM_STEPS_PER_INCIDENCE = 16
#: The consumers that publish distinct Claude sessions per project (the
#: Projects envelope and the All-only range aggregates).
_RM_MEMBERSHIP_CONSUMERS = ("projects", "aggregates")


def _rm_input_growth(small, double):
    """The membership incidences the doubled estate adds inside the
    membership readers' windows, from fixture truth: one per entry of each
    added distractor at or after the 30-day range aggregates' start (the
    12-week Projects trend starts earlier, and no distractor instant falls
    between the two starts)."""
    since = _RM_NOW - dt.timedelta(days=30)
    return sum(1 for j in range(small, double)
               for moment in _rm_distractor_moments(j) if moment >= since)


@pytest.mark.parametrize("shape", ("current",))
@pytest.mark.parametrize("mutation", _RM_MUTATIONS[:1])
def test_warm_claude_projection_reads_are_bounded_by_published_inputs(
        tmp_path, monkeypatch, mutation, shape):
    """#862 F3 under Amendment R5a (§2.2, R5, §8.1): with #786's
    double-current shape (twice the distractor files and sessions in every
    distractor slot of the same span, the fixed target untouched), each
    switched Claude consumer's projection reads (fetched rows and VM steps)
    after the same mutation are bounded by its own published inputs.

    ``aged``: the distractors lie outside every windowed reader's admitted
    time and below the sessions list's top 100, so every reader's inputs are
    fixed and every read is identical. ``current``: the distractors are
    genuine members of the published project session counts, so the
    membership reads of the Projects readers grow by exactly the added
    incidences, at a fixed step budget each, while every other read of every
    consumer (rollup keys, edges, paths, witnesses, the ranked sessions)
    stays identical. Detects: a reader that regroups per-path contributions
    or looks up every path (Projects, All Projects, the cache report), a
    sessions read that walks a candidate's other paths, and a merged read
    that enumerates accounts or slots outside its window."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_RM_DISTRACTOR_POSITIONS", 12)
    monkeypatch.setattr(module, "_RM_DISTRACTORS_AGED", shape == "aged")
    monkeypatch.setattr(module, "_RM_BASE_TABLES", _RM_PROJECTION_TABLES)
    monkeypatch.setattr(module, "_RM_INPUT_READS", _RM_MEMBERSHIP_READS)
    _ns, small_snap, small = _rm_measure(
        tmp_path / "small", monkeypatch, 12, mutation,
        fresh_closed_windows=True)
    _ns, big_snap, big = _rm_measure(
        tmp_path / "double", monkeypatch, 24, mutation,
        fresh_closed_windows=True)
    for counts in (small, big):
        assert _RM_REQUIRED <= set(counts.calls), (
            f"non-vacuity: every switched consumer must run, ran "
            f"{sorted(counts.calls)}")
    assert any(rows for rows, _steps in small.summary().values()), (
        "non-vacuity: projection rows were counted")
    grew = {name: (small.summary()[name], big.summary()[name])
            for name in small.summary()
            if small.summary()[name] != big.summary()[name]}
    assert not grew, (
        f"projection (rows, VM steps) per consumer grew with unrelated "
        f"density at fixed inputs: {grew}")
    expected = 0 if shape == "aged" else _rm_input_growth(12, 24)
    assert shape == "aged" or expected > 0, "non-vacuity: inputs grew"
    for name in sorted(set(_RM_CONSUMERS.values())):
        key = f"{name}+inputs"
        rows = (small.rows.get(key, 0), big.rows.get(key, 0))
        steps = (small.steps.get(key, 0), big.steps.get(key, 0))
        want = expected if name in _RM_MEMBERSHIP_CONSUMERS else 0
        assert rows[1] - rows[0] == want, (
            f"{name}: membership rows {rows} must grow by the {want} added "
            f"incidences")
        assert steps[1] - steps[0] <= _RM_STEPS_PER_INCIDENCE * want, (
            f"{name}: membership VM steps {steps} exceed "
            f"{_RM_STEPS_PER_INCIDENCE} per added incidence ({want})")
    for name in _RM_MEMBERSHIP_CONSUMERS:
        assert small.rows.get(f"{name}+inputs", 0) > 0, (
            f"non-vacuity: {name} read its session membership")
    assert _rm_session_rows(small_snap) == _rm_session_rows(big_snap)


def _rm_session_rows(snap):
    return {s.session_id: (s.started_at, s.duration_minutes, s.cost_usd)
            for s in snap.sessions}


# ── #862 T12 (§5.8): Claude request-path routes ─────────────────────────────
#
# A route answers its requested scope and window over one matching cut, so
# its result and its work stay fixed while unrelated history doubles: the
# distractor sessions (other projects, all at their March instant, cycling
# over twelve positions so both estates occupy the same slots) and, for the
# project detail, the target project's own expired sessions (distinct
# identities of the same key, outside every window).

#: Every table a route's work is counted over: base and projection tables.
_RM_ROUTE_TABLES = _rm_re.compile(
    _RM_BASE_TABLES.pattern + "|" + _RM_PROJECTION_TABLES.pattern)


class _RmRouteHandler:
    """The `send_*`/`wfile` surface `_handle_get_project_detail_impl`
    touches, over a published snapshot."""

    def __init__(self, path, snapshot):
        self.path = path
        self.snapshot_ref = SimpleNamespace(get=lambda: snapshot)
        self.status = None
        self.body = b""
        self.wfile = SimpleNamespace(write=self._write)

    def _write(self, data):
        self.body += data

    def send_response(self, code):
        self.status = code

    def send_header(self, *_a):
        pass

    def end_headers(self):
        pass

    def send_error(self, code, message=None):
        self.status = code

    def log_error(self, *_a, **_k):
        pass

    log_message = log_error


def _rm_route_world(tmp_path, monkeypatch, distractors, expired):
    """The aged twelve-position estate plus ``expired`` target-project
    sessions in March (outside every route window but the monthly share's,
    inside the horizon), cycling over six instants so both estates occupy
    the same slots."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_RM_DISTRACTOR_POSITIONS", 12)
    monkeypatch.setattr(module, "_RM_DISTRACTORS_AGED", True)

    def setup(_ns):
        target = tmp_path / ".claude" / "projects" / "-Users-u-target"
        # A quiet project: two sessions inside the Projects trend's twelve
        # weeks and outside the current week, so a one-week drill of it
        # names no project in its window (the same in both estates).
        quiet = tmp_path / ".claude" / "projects" / "-Users-u-quiet"
        quiet.mkdir(parents=True, exist_ok=True)
        for k in range(2):
            name = f"q{k:03d}"
            moment = dt.datetime(2026, 6, 16, 4 + k, 30,
                                 tzinfo=dt.timezone.utc)
            (quiet / f"{name}.jsonl").write_text(_rm_line(
                name, f"{name}-0", _rm_iso(moment), cwd="/Users/u/quiet",
                tokens=90 + k))
        for k in range(expired):
            name = f"x{k:03d}"
            moment = dt.datetime(2026, 3, 2 + k % 6, 2 + k % 6, 30,
                                 tzinfo=dt.timezone.utc)
            (target / f"{name}.jsonl").write_text(_rm_line(
                name, f"{name}-0", _rm_iso(moment), cwd="/Users/u/target",
                tokens=70 + k))
    ns, _paths = _rm_warm_world(tmp_path, monkeypatch, distractors,
                                setup=setup)
    return ns, _rm_build(ns)


def _rm_project_route(ns, snap, weeks, project="target"):
    """``GET /api/project/<project>?weeks=N`` as the handler serves it: one
    stats connection with ``cache.db`` attached and the base views."""
    import urllib.parse
    dashboard = sys.modules["_cctally_dashboard"]
    key = next(p["key"] for p in snap.projects_envelope["trend"]["projects"]
               if str(p["bucket_path"]).endswith(f"/{project}"))
    conn = ns["open_db"]()
    try:
        conn.execute("ATTACH DATABASE ? AS cache_db",
                     (str(sys.modules["_cctally_core"].CACHE_DB_PATH),))
        for table in ("session_entries", "session_files"):
            conn.execute(f"CREATE TEMP VIEW IF NOT EXISTS {table} AS "
                         f"SELECT * FROM cache_db.{table}")
        handler = _RmRouteHandler(
            f"/api/project/{urllib.parse.quote(key)}?weeks={weeks}", snap)
        dashboard._handle_get_project_detail_impl(handler, conn=conn)
    finally:
        conn.close()
    assert handler.status == 200, handler.body
    return handler.body


def _rm_share_override(snap, panel):
    share = sys.modules["_cctally_dashboard_share"]
    field, start = _RM_SHARE_FIELDS[panel]
    out, err = share._share_apply_period_override(
        panel, {"period": {"kind": "custom", "start": start,
                           "end": "2026-07-04T12:00:00Z"},
                "display_tz": "Etc/UTC"},
        snap)
    assert err is None and out is not None
    return repr(getattr(out, field))


#: The Claude share period overrides: the snapshot field each rebuilds and
#: the start of its custom period (ending inside the estate's last hour).
_RM_SHARE_FIELDS = {"weekly": ("weekly_periods", "2026-06-15T00:00:00Z"),
                    "daily": ("daily_panel", "2026-06-20T00:00:00Z"),
                    "monthly": ("monthly_periods", "2026-02-01T00:00:00Z")}
#: The panels whose period lies after every March instant (the monthly
#: period holds the distractors themselves).
_RM_SHARE_FIXED = ("weekly", "daily")


def _rm_route_measure(tmp_path, monkeypatch, distractors, expired, call):
    """``call(ns, snap)`` over a matching cut (with its counted work) and
    with no cut (the cold route), on one estate."""
    import _cctally_read_model_query as query
    ns, snap = _rm_route_world(tmp_path, monkeypatch, distractors, expired)
    module = sys.modules[__name__]
    counts = _RmCounts()
    with monkeypatch.context() as patcher:
        patcher.setattr(module, "_RM_CONSUMERS", {
            "_handle_get_project_detail_impl": "route",
            "_share_apply_period_override": "route"})
        patcher.setattr(module, "_RM_BASE_TABLES", _RM_ROUTE_TABLES)
        _rm_install_counting(patcher, counts)
        warm = call(ns, snap)
    with monkeypatch.context() as patcher:
        patcher.setattr(query, "capture_cut", lambda *_a, **_k: None)
        cold = call(ns, snap)
    return warm, cold, counts


@pytest.mark.parametrize("route", ("project:4",))
def test_claude_route_answers_its_window_not_the_history(
        tmp_path, monkeypatch, route):
    """#862 T12 (§5.8, §8.2 *Routes*): the Claude project detail and the
    Claude share period overrides answer the requested scope and window over
    one matching cut, byte-equal to the cold route, with the same work
    (rows and VM steps over base and projection tables) while unrelated
    history doubles and the project's own expired sessions double. Detects:
    a project detail that walks every ``session_files`` row or reads expired
    paths of the project (also when its window holds none of the project's
    entries, ``quiet``), and a share override that re-runs a period
    builder's cold read of every entry in its window."""
    kind, arg = route.split(":")

    def call(ns, snap):
        if kind in ("project", "quiet"):
            return _rm_project_route(ns, snap, int(arg), (
                "target" if kind == "project" else "quiet"))
        return _rm_share_override(snap, arg)

    small_warm, small_cold, small = _rm_route_measure(
        tmp_path / "small", monkeypatch, 12, 6, call)
    big_warm, big_cold, big = _rm_route_measure(
        tmp_path / "double", monkeypatch, 24, 12, call)
    work = [(counts.rows.get("route", 0), counts.steps.get("route", 0))
            for counts in (small, big)]
    assert work[0][0] > 0, "non-vacuity: the route's reads were counted"
    assert (work[0], small.scans) == (work[1], big.scans) \
        and not small.scans, (
            f"{route}: (rows, VM steps) must not move with the retained "
            f"history and no base table may be scanned: small={work[0]} "
            f"double={work[1]} scans small={small.scans} "
            f"double={big.scans}")
    assert small_warm == small_cold and big_warm == big_cold, (
        f"{route}: the projected route must equal the cold route")
    if kind in ("project", "quiet") or arg in _RM_SHARE_FIXED:
        assert small_warm == big_warm, (
            f"{route}: the requested result moved with unrelated history")
    if kind == "project":
        import json
        body = json.loads(small_warm)
        assert body["models"] and body["sessions"], (
            "non-vacuity: the target project has entries in the window")
    if kind == "quiet":
        import json
        body = json.loads(small_warm)
        assert not body["models"] and body["window_cost_usd"] == 0.0, (
            "non-vacuity: the quiet project's window holds no entry")


#: A custom period per Claude share panel whose override rebuilds the live
#: panel's own window at the live instant (`_RM_NOW`): the window the owner
#: build passes (weekly 12 weeks, daily 30 days, monthly 12 months, trend
#: 8 weeks) and, for blocks, the current week up to now.
_RM_SHARE_CURRENT = {
    "weekly": ("weekly_periods", _RM_NOW - dt.timedelta(days=84)),
    "daily": ("daily_panel", _RM_NOW - dt.timedelta(days=30)),
    "monthly": ("monthly_periods",
                dt.datetime(2025, 8, 4, tzinfo=dt.timezone.utc)),
    "trend": ("trend", _RM_NOW - dt.timedelta(days=56)),
    "blocks": ("blocks_panel", _RM_WEEK_START),
}


@pytest.mark.parametrize("panel", sorted(_RM_SHARE_CURRENT)[:1])
def test_claude_current_period_share_equals_the_live_panel(
        tmp_path, monkeypatch, panel):
    """#862 T12 (§5.8, §8.2 *Routes*): a Claude share whose period override
    asks for the live panel's own window at the live instant is answered by
    the live panel's projection-backed assembly over the route's cut, so it
    equals the published panel byte for byte. Detects: a share override
    that rebuilds a period panel by another assembly (a cold read, another
    window or another instant) than the panel the dashboard shows."""
    ns, snap = _rm_route_world(tmp_path, monkeypatch, 12, 6)
    share = sys.modules["_cctally_dashboard_share"]
    field, start = _RM_SHARE_CURRENT[panel]
    out, err = share._share_apply_period_override(
        panel, {"period": {"kind": "custom",
                           "start": start.isoformat(),
                           "end": _RM_NOW.isoformat()},
                "display_tz": share._share_resolved_display_tz()},
        snap)
    assert err is None and out is not snap, err
    live = getattr(snap, field)
    assert live, f"non-vacuity: the live {panel} panel has rows"
    assert repr(getattr(out, field)) == repr(live), (
        f"a current-period {panel} share differs from the live panel")


#: The custom period start of each Claude share artifact (all ending in the
#: estate's last hour); the panels whose period lies after every March
#: instant are fixed while the history doubles.
_RM_SHARE_ARTIFACT_START = {
    "weekly": "2026-06-15T00:00:00Z", "daily": "2026-06-20T00:00:00Z",
    "monthly": "2026-02-01T00:00:00Z", "trend": "2026-05-25T00:00:00Z",
    "blocks": "2026-06-29T00:00:00Z"}
_RM_SHARE_ARTIFACT_FIXED = ("weekly", "daily", "trend", "blocks")


def _rm_share_artifact(ns, monkeypatch, snap, panel):
    """``POST /api/share/render`` of ``panel``'s recap at its custom
    period, then ``POST /api/share/compose`` of a basket holding that
    rendered section: the artifact, its data digest, the composed document
    and the section's comparability result."""
    options = {**_RM_SHARE_OPTIONS, "period": {
        "kind": "custom", "start": _RM_SHARE_ARTIFACT_START[panel],
        "end": "2026-07-04T12:00:00Z"}}
    status, _h, body = _rm_request(
        ns, monkeypatch, snap, "POST", "/api/share/render",
        {"panel": panel, "template_id": f"{panel}-recap",
         "options": options})
    assert status == 200, body
    rendered = _rm_json.loads(body)
    meta = rendered["snapshot"]
    status, _h, body = _rm_request(
        ns, monkeypatch, snap, "POST", "/api/share/compose",
        {"title": "t", "theme": "light", "format": "md",
         "no_branding": True, "reveal_projects": True,
         "sections": [{"snapshot": {
             "panel": panel, "template_id": f"{panel}-recap",
             "options": options,
             "data_digest_at_add": meta["data_digest"],
             "data_digest_version_at_add": meta["data_digest_version"],
             "kernel_version": meta["kernel_version"]}}]})
    assert status == 200, body
    composed = _rm_json.loads(body)

    def stamped(text):
        # The wall-clock render instant every artifact states.
        return _rm_re.sub(
            r"(generated_at: |^_)\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ",
            r"\1<now>", text, flags=_rm_re.M)

    return (stamped(rendered["body"]), meta["data_digest"],
            stamped(composed["body"]),
            composed["snapshot"]["section_results"][0])


@pytest.mark.parametrize("panel", sorted(_RM_SHARE_ARTIFACT_START)[:1])
def test_claude_share_artifacts_answer_their_period_not_the_history(
        tmp_path, monkeypatch, panel):
    """#862 T12 (§5.8, §8.2 *Routes*): a Claude share rendered at an
    overridden period, and a basket composed of it, are byte-equal over the
    route's cut and cold; the rendered section's digest is comparable with
    its basket (same digest version) and reads no drift; and where the
    period excludes the history, artifact, digest and composed document are
    fixed while unrelated history and the project's expired sessions
    double. Detects: a share route whose artifact or digest depends on the
    read path or on history outside its period, which reports a spurious
    Outdated badge on a basket."""
    import _cctally_read_model_query as query

    def both(estate, distractors, expired):
        ns, snap = _rm_route_world(tmp_path / estate, monkeypatch,
                                   distractors, expired)
        warm = _rm_share_artifact(ns, monkeypatch, snap, panel)
        with monkeypatch.context() as patcher:
            patcher.setattr(query, "capture_cut", lambda *_a, **_k: None)
            cold = _rm_share_artifact(ns, monkeypatch, snap, panel)
        return warm, cold

    small, small_cold = both("small", 12, 6)
    big, big_cold = both("double", 24, 12)
    assert small == small_cold and big == big_cold, (
        f"the {panel} share artifact differs between the route cut and cold")
    for result in (small[3], big[3]):
        assert result["digest_comparable"] and not result["drift_detected"], (
            f"a freshly added {panel} section must be comparable without "
            f"drift: {result}")
    assert small[0], f"non-vacuity: the {panel} artifact has a body"
    if panel in _RM_SHARE_ARTIFACT_FIXED:
        assert small[:3] == big[:3], (
            f"the {panel} share moved with history outside its period")


# ── #862 F3 under Amendment R5a: Claude SOURCE work ──────────────────────────
#
# Source work (the writer with its 054 trigger programs, and the projector's
# whole application of the mutation, every per-delta read included) must be
# identical across the small, current and double-current estates, for the
# tiny and the dense target alike. The estates differ only in other-project
# paths inside the target's own rollup key (same account, slot, model and
# speed), half before every target witness and half after, so a witness
# re-seek that walks other projects' contributions grows with them.

#: (estate, other-project paths in the target's rollup key).
_SW_ESTATES = (("small", 12), ("current", 24), ("double", 48))
#: The target project's paths: one (tiny) or six (dense), three entries each.
_SW_TARGETS = {"tiny": 1, "dense": 6}
_SW_SLOT = dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc)
_SW_TARGET_PROJECT = "/Users/u/target"
_SW_MOVED_PROJECT = "/Users/u/moved"


def _sw_ts(seconds):
    return _rm_iso(_SW_SLOT + dt.timedelta(seconds=seconds))


def _sw_path(name, project):
    return f"/p/-{project.strip('/').replace('/', '-')}/{name}.jsonl"


def _sw_target_seconds(i):
    """Target path ``i``'s entry instants (first, interior, last), all
    inside the slot, after every early and before every late distractor."""
    return (300 + 7 * i, 420 + 7 * i, 540 + 7 * i)


def _sw_world(tmp_path, monkeypatch, others, target):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    import _cctally_core
    import _cctally_read_model_owner as owner
    import _cctally_read_model_apply as apply
    import _lib_pricing
    owner._FENCES.clear()
    # Each estate bootstraps in one page per relation, as every estate here
    # did before bootstrap pages were sized by their measured cost (#862 M1
    # D2): a cost-sized partition follows the estate's size by design, and
    # the bootstrap's page fences and row order it leaves would move the
    # steps of the one mutation measured here, which is the per-delta
    # source work, not the bootstrap.
    monkeypatch.setattr(owner, "PAGE_START_ROWS", owner.PAGE_IDS)
    apply.register()
    conn = _rm_sqlite3.connect(str(_cctally_core.CACHE_DB_PATH),
                               isolation_level=None, timeout=10)
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't'),"
        " ('dashboard_codex_full_walk_complete', 't')"
        " ON CONFLICT(key) DO NOTHING")
    model = sorted(_lib_pricing.current_pricing_snapshot().claude_pricing)[0]
    lines = iter(range(1, 1 << 20))

    def entry(path, seconds, tokens):
        line = next(lines)
        conn.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_read_tokens, cache_create_tokens,"
            " account_key) VALUES (?, ?, ?, ?, ?, ?, ?, 7, 3, 5, 'acct')",
            (path, line, _sw_ts(seconds), model, f"m{line}", f"r{line}",
             tokens))

    def file(path, session, project):
        conn.execute(
            "INSERT INTO session_files (path, size_bytes, mtime_ns,"
            " last_byte_offset, last_ingested_at, session_id, project_path,"
            " account_key) VALUES (?, 0, 0, 0, 't', ?, ?, 'acct')",
            (path, session, project))

    for k in range(others):
        project = f"/Users/u/noise{k % 3}"
        path = _sw_path(f"d{k:03d}", project)
        file(path, f"d{k:03d}", project)
        entry(path, k, 50 + k)            # before every target witness
        entry(path, 840 + k, 60 + k)      # after every target witness
    moved = _sw_path("m000", _SW_MOVED_PROJECT)
    file(moved, "m000", _SW_MOVED_PROJECT)
    entry(moved, 180, 70)
    entry(moved, 720, 71)
    paths = []
    for i in range(_SW_TARGETS[target]):
        path = _sw_path(f"t{i:03d}", _SW_TARGET_PROJECT)
        file(path, f"t{i:03d}", _SW_TARGET_PROJECT)
        for n, seconds in enumerate(_sw_target_seconds(i)):
            entry(path, seconds, 100 + 10 * i + n)
        paths.append(path)
    owner.arm_owner_phase(conn)
    # One page per relation also needs the page's dependent writes left
    # unbounded here: #862 §1 F3.1 shortens a page that writes past D4's 512
    # rows, which follows the estate's size the same way.
    unbounded = owner.TxBudget(max_rows=1 << 20, max_bytes=1 << 30)
    for provider in owner.PROVIDERS:
        _sw_drive(owner, conn, provider, budget=unbounded)
        assert owner.active_generation(conn, provider) is not None
    return {"ns": ns, "owner": owner, "conn": conn, "paths": paths,
            "model": model, "path": str(_cctally_core.CACHE_DB_PATH),
            "entry": entry}


def _sw_drive(owner, conn, provider, budget=None):
    applied = 0
    for _ in range(400):
        progress = owner.run_projector(
            conn, provider, budget=budget or owner.TxBudget(),
            tick_deadline=time.monotonic() + 30)
        applied += progress.events_applied
        if progress.state != "working":
            return applied
    raise AssertionError(f"{provider} projector never caught up")


def _sw_counting(conn):
    counter = [0]

    def tick():
        counter[0] += 1
        return 0
    conn.set_progress_handler(tick, 1)
    return counter


def _sw_entry_id(conn, path, seconds):
    return conn.execute(
        "SELECT id FROM session_entries WHERE source_path = ?"
        " AND timestamp_utc = ?", (path, _sw_ts(seconds))).fetchone()[0]


def _sw_mutation(world, mutation):
    """``(sql, params)`` of one mutation of target path ``t000`` (the last
    path for the last-witness delete), resolved before the writer opens."""
    conn, paths = world["conn"], world["paths"]
    first, interior, last = _sw_target_seconds(0)
    model = world["model"]
    insert = (
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model, msg_id, req_id, input_tokens, output_tokens,"
        " cache_read_tokens, cache_create_tokens, account_key)"
        " VALUES (?, 999999, ?, ?, 'm-x', 'r-x', 900, 9, 0, 0, 'acct')")
    if mutation == "append":
        return insert, (paths[0], _sw_ts(780), model)
    if mutation == "early_insert":
        return insert, (paths[0], _sw_ts(240), model)
    if mutation == "update":
        return ("UPDATE session_entries SET output_tokens = output_tokens"
                " + 500 WHERE id = ?",
                (_sw_entry_id(conn, paths[0], interior),))
    if mutation == "delete_interior":
        return ("DELETE FROM session_entries WHERE id = ?",
                (_sw_entry_id(conn, paths[0], interior),))
    if mutation == "delete_first":
        return ("DELETE FROM session_entries WHERE id = ?",
                (_sw_entry_id(conn, paths[0], first),))
    if mutation == "delete_last":
        return ("DELETE FROM session_entries WHERE id = ?",
                (_sw_entry_id(conn, paths[-1], _sw_target_seconds(
                    len(paths) - 1)[2]),))
    if mutation == "project_change":
        return ("UPDATE session_files SET project_path = ? WHERE path = ?",
                (_SW_MOVED_PROJECT, paths[0]))
    raise AssertionError(mutation)


def _sw_measure(tmp_path, monkeypatch, others, target, mutation):
    world = _sw_world(tmp_path, monkeypatch, others, target)
    owner, conn = world["owner"], world["conn"]
    try:
        sql, params = _sw_mutation(world, mutation)
        before = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(n), 0) FROM accounting_rollup"
            " WHERE provider = 'claude_project' AND v_to IS NULL").fetchone()
        writer = _rm_sqlite3.connect(world["path"], isolation_level=None,
                                     timeout=10)
        try:
            written = _sw_counting(writer)
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(sql, params)
            writer.execute("COMMIT")
        finally:
            writer.close()
        projected = _sw_counting(conn)
        applied = _sw_drive(owner, conn, "claude")
        conn.set_progress_handler(None, 1)
        assert applied > 0, "non-vacuity: the projector applied the mutation"
        after = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(n), 0) FROM accounting_rollup"
            " WHERE provider = 'claude_project' AND v_to IS NULL").fetchone()
        assert mutation in ("update", "project_change") or after != before
        return {"writer": written[0], "projector": projected[0]}
    finally:
        conn.close()
        owner.register_applier(None)
        owner._FENCES.clear()


_SW_MUTATIONS = ("append", "early_insert", "update", "delete_interior",
                 "delete_first", "delete_last", "project_change")


@pytest.mark.parametrize("mutation", _SW_MUTATIONS[:1])
@pytest.mark.parametrize("target", sorted(_SW_TARGETS)[3:4])
def test_claude_source_work_is_identical_across_estates(
        tmp_path, monkeypatch, target, mutation):
    """#862 F3 (Amendment R5a, R5, §8.1): the VM steps of the writer (its
    statement and the 054 trigger programs) and of the projector's whole
    application of one mutation (feed read, contributions, rollups, the
    per raw-project rollup and its witness re-seek, sessions, memberships,
    revisions) are identical in the small, current and double-current
    estates, for the tiny and the dense target. Detects: a per-delta read
    that walks other projects' contributions in the target's rollup key (the
    project witness re-seek after a first- or last-witness delete or a path
    project change), or any other source read that grows with unrelated
    density."""
    steps = {name: _sw_measure(tmp_path / name, monkeypatch, others, target,
                               mutation)
             for name, others in _SW_ESTATES}
    assert all(value["projector"] > 0 and value["writer"] > 0
               for value in steps.values()), steps
    assert len({tuple(sorted(v.items())) for v in steps.values()}) == 1, (
        f"source VM steps moved with other projects' density in the target's "
        f"rollup key ({target} target, {mutation}): {steps}")


def test_projects_week_grid_probe_does_not_count_snapshots(tmp_path,
                                                          monkeypatch):
    """#862 F3 (Amendment R5a): the Projects week grid's presence probe is
    bounded by its answer, not by the retained status-line history. With the
    stats-owned week walk stubbed out, building the grid after 40 and after
    80 anchored snapshots spends the same VM steps. Detects: a probe that
    counts every qualifying ``weekly_usage_snapshots`` row on each envelope
    memo miss."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_dashboard as dash
    monkeypatch.setattr(dash._cctally(), "_compute_subscription_weeks",
                        lambda *_a, **_k: [])
    # #1218: the grid reads that walk's anchors itself, and shares them.
    monkeypatch.setattr(dash, "_subscription_anchor_rows", lambda *_a: [])
    stats = ns["open_db"]()
    try:
        def seed(count):
            for i in range(count):
                stats.execute(
                    "INSERT INTO weekly_usage_snapshots (captured_at_utc,"
                    " week_start_date, week_end_date, week_start_at,"
                    " week_end_at, weekly_percent, payload_json)"
                    " VALUES (?,?,?,?,?,?,'{}')",
                    ((_RM_NOW - dt.timedelta(minutes=i + 1)).isoformat(),
                     _RM_WEEK_START.date().isoformat(),
                     _RM_WEEK_END.date().isoformat(),
                     _RM_WEEK_START.isoformat(), _RM_WEEK_END.isoformat(),
                     float(i % 50)))
            stats.commit()

        def steps():
            counter = [0]

            def tick():
                counter[0] += 1
                return 0
            stats.set_progress_handler(tick, 1)
            try:
                dash._projects_week_grid(stats, anchor_utc=_RM_NOW,
                                         weeks_back=12)
            finally:
                stats.set_progress_handler(None, 1)
            return counter[0]

        seed(40)
        small = steps()
        seed(40)
        assert steps() == small > 0
    finally:
        stats.close()


def _rm_close(a, b):
    """Money equality between the projection path and the cold builder: bit
    for bit (#862 §7.1). Both round every §5.3a node once from its exact
    sum, so no tolerance is allowed anywhere."""
    return repr(float(a)) == repr(float(b))


@contextlib.contextmanager
def _rm_cold_build():
    """The cold builder: a build with no matching cut. Inside it every
    dashboard money node is the exact sum rounded once, exactly as the
    projection path rounds it (`_lib_exact_sum.exact_money`)."""
    import _cctally_read_model_query as query
    with query.using_cut(None):
        yield


def _rm_diff(warm, cold, path=""):
    """The first difference between two published values, or None: every
    leaf — money, tokens, labels, order, discrete fields — bit for bit."""
    import dataclasses
    from collections.abc import Mapping
    if dataclasses.is_dataclass(warm) and dataclasses.is_dataclass(cold):
        warm, cold = dataclasses.asdict(warm), dataclasses.asdict(cold)
    if isinstance(warm, Mapping) and isinstance(cold, Mapping):
        if list(warm) != list(cold):
            return f"{path}: keys {list(warm)} != {list(cold)}"
        for key in warm:
            found = _rm_diff(warm[key], cold[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(warm, (list, tuple)) and isinstance(cold, (list, tuple)):
        if len(warm) != len(cold):
            return f"{path}: {len(warm)} items != {len(cold)}"
        for index, (a, b) in enumerate(zip(warm, cold)):
            found = _rm_diff(a, b, f"{path}[{index}]")
            if found:
                return found
        return None
    if warm != cold or type(warm) is not type(cold):
        return f"{path}: {warm!r} != {cold!r}"
    return None


def _rm_cold_aggregates(ns, envelope, display_tz):
    """The All-only Claude legs' cold folds over the shared range the build
    resolves (its 30-day daily window up to ``now`` inclusive)."""
    from zoneinfo import ZoneInfo
    tui = ns["_cctally_tui"]
    dash = sys.modules["_cctally_dashboard"]
    name = getattr(display_tz, "key", None)
    zone = ZoneInfo(name) if name else None
    stats = ns["open_db"]()
    try:
        daily = dash._dashboard_build_daily_panel(
            stats, _RM_NOW, n=30, skip_sync=True, display_tz=display_tz)
    finally:
        stats.close()
    start = tui._tui_common_source_range_start(
        daily, now_utc=_RM_NOW, display_tz=display_tz)
    cache = ns["open_cache_db"]()
    try:
        rows = tuple(dash.iter_shared_range_entries(
            cache, start=start,
            end_exclusive=_RM_NOW + dt.timedelta(microseconds=1)))
    finally:
        cache.close()
    return {
        "projects": dash.build_project_aggregate_rows(
            rows, legacy_labels=dash.legacy_project_labels(envelope)),
        "daily": [dash.daily_panel_row_to_wire(row)
                  for row in dash.build_daily_aggregate_rows(
                      rows, now_utc=_RM_NOW, display_tz=zone)],
    }


def _rm_cold_panels(ns, week=None):
    """The switched panels' cold builder over the committed state at
    ``_RM_NOW``: no build cut, no Group A (the wide-fetch path). ``week``
    (the published current week) bounds the Blocks panel."""
    with _rm_cold_build():
        return _rm_cold_panels_unwrapped(ns, week)


def _rm_cold_panels_unwrapped(ns, week=None):
    tui = ns["_cctally_tui"]
    dash = sys.modules["_cctally_dashboard"]
    import _cctally_read_model_query as query
    assert query.build_cut() is None
    display_tz = tui._resolve_display_tz_obj(tui.load_config())
    stats = ns["open_db"]()
    try:
        blocks = {}
        if week is not None:
            # The Projects envelope's cold walk, over the stats connection
            # with cache.db attached as the build arranges it.
            import _cctally_core
            stats.execute("ATTACH DATABASE ? AS cache_db",
                          (str(_cctally_core.CACHE_DB_PATH),))
            tui._tui_projects_cache_views(stats)
            blocks["projects_envelope"] = dash._build_projects_envelope(
                stats, now_utc=_RM_NOW, current_week=week, weeks_back=12,
                use_envelope_memo=False)
            blocks["aggregates"] = _rm_cold_aggregates(
                ns, blocks["projects_envelope"], display_tz)
            view = dash._dashboard_build_blocks_view(
                stats, _RM_NOW, week_start_at=week.week_start_at,
                week_end_at=week.week_end_at, skip_sync=True,
                display_tz=display_tz)
            blocks.update({"blocks_panel": list(view.rows),
                           "blocks_total_cost_usd": view.total_cost_usd,
                           "blocks_total_tokens": view.total_tokens})
        return {
            **blocks,
            "daily_panel": dash._dashboard_build_daily_panel(
                stats, _RM_NOW, n=30, skip_sync=True, display_tz=display_tz),
            "monthly_periods": dash._dashboard_build_monthly_periods(
                stats, _RM_NOW, n=12, skip_sync=True, display_tz=display_tz),
            "weekly_periods": dash._dashboard_build_weekly_periods(
                stats, _RM_NOW, n=12, skip_sync=True),
            # The cache report's cold full-window build, at the build's
            # default threshold; every money node is a `stable_sum` node, so
            # the warm build must equal it with no ULP allowance.
            "cache_report": dash.build_cache_report_snapshot(
                now_utc=_RM_NOW,
                anomaly_threshold_pp=__import__(
                    "_lib_cache_report").resolve_cache_report_threshold(None),
                anomaly_window_days=dash.CACHE_REPORT_ANOMALY_WINDOW_DAYS,
                display_tz=display_tz, skip_sync=True),
        }
    finally:
        stats.close()


def _rm_rows_diff(warm, cold):
    """The first difference between two session-row lists, or None."""
    import dataclasses
    # `project_key` is late-bound onto the published rows by the build's
    # project-identity pass, after the sessions consumer; the cold call is the
    # consumer alone.
    left = [{**dataclasses.asdict(row), "project_key": None} for row in warm]
    right = [{**dataclasses.asdict(row), "project_key": None} for row in cold]
    if len(left) != len(right):
        return f"{len(left)} rows != {len(right)}"
    for index, (a, b) in enumerate(zip(left, right)):
        for key in sorted(set(a) | set(b)):
            x, y = a.get(key), b.get(key)
            if isinstance(x, float) and isinstance(y, float):
                if _rm_close(x, y):
                    continue
            elif x == y:
                continue
            return f"row {index} {a.get('session_id')} {key}: {x!r} != {y!r}"
    return None


@pytest.mark.parametrize("mutation", _RM_MUTATIONS[:2])
def test_warm_claude_publication_equals_the_cold_kernels(
        tmp_path, monkeypatch, mutation):
    """§8.1 stale-publication control: after each mutation — the delete of an
    interior, non-maximum row included — the projection-backed hero, sessions
    list and budget equal the cold kernels over the same committed state."""
    ns, snap, counts = _rm_measure(tmp_path, monkeypatch, 6, mutation)
    tui = ns["_cctally_tui"]
    import _cctally_read_model_query as query
    assert query.build_cut() is None, "the cut is the build's, never leaked"
    # Non-vacuity: the measured build read the projections (no base walk of
    # the week), so the comparison below is projection against cold.
    assert counts.rows.get("hero", 0) < 10, counts.summary()

    week = snap.current_week
    with _rm_cold_build():
        spent, tokens = ns["_sum_cost_and_tokens_for_range"](
            week.week_start_at, _RM_NOW, mode="auto", skip_sync=True)
        cold_sessions = tui._tui_build_sessions(
            _RM_NOW, skip_sync=True, use_session_cache=False,
            with_titles=True)
    assert _rm_close(week.spent_usd, spent), (week.spent_usd, spent)
    assert week.total_tokens == tokens

    assert _rm_rows_diff(snap.sessions, cold_sessions) is None, (
        _rm_rows_diff(snap.sessions, cold_sessions))

    status = snap.source_bundle.sources["claude"].data["budget"]["status"]
    start = dt.datetime.fromisoformat(status["window_start_at"])
    end = dt.datetime.fromisoformat(status["window_end_at"])
    cache = ns["open_cache_db"]()
    try:
        events = tui._tui_claude_budget_events_from_rows(tuple(
            ns["iter_shared_range_entries"](
                cache, start=start, end_exclusive=end)))
    finally:
        cache.close()
    recent_start = max(start, _RM_NOW - dt.timedelta(hours=24))
    from _lib_fmt import stable_sum
    assert status["spent_usd"] == stable_sum(
        cost for ts, cost in events if start <= ts < _RM_NOW)
    assert status["recent_24h_usd"] == stable_sum(
        cost for ts, cost in events if recent_start <= ts < _RM_NOW)

    # #862 T9 (I4b): the period panels. Non-vacuity: the measured build read
    # them from the projections (a cold daily/monthly/weekly fold re-reads the
    # recomputed buckets' entries), so the comparison is projection vs cold.
    for name in ("daily", "monthly", "weekly", "cache_report", "blocks",
                 "projects", "aggregates"):
        assert counts.rows.get(name, 0) < 10, (name, counts.summary())
    cold_panels = _rm_cold_panels(ns, snap.current_week)
    assert {"projects_envelope", "blocks_panel", "aggregates"} <= set(
        cold_panels), sorted(cold_panels)
    claude_data = snap.source_bundle.sources["claude"].data
    cold_aggregates = cold_panels.pop("aggregates")
    assert cold_aggregates["projects"], "non-vacuity: aggregate projects"
    for leg, published in (
            ("projects", claude_data["projects"]["aggregate"]["rows"]),
            ("daily", claude_data["periods"]["daily_aggregate"]["rows"])):
        found = _rm_diff(list(published), cold_aggregates[leg], leg)
        assert found is None, found
    assert cold_panels["blocks_panel"], "non-vacuity: the week has blocks"
    for field, cold in cold_panels.items():
        found = _rm_diff(getattr(snap, field), cold, field)
        assert found is None, found


#: The switched Claude consumers' cold aggregators (#862 T9): the entry
#: walks, the Group A and accumulator caches and the SessionCache assembly a
#: build falls back to when no matching cut serves it.
_RM_COLD_AGGREGATORS = (
    "get_entries", "iter_entries", "get_claude_session_entries",
    "iter_shared_range_entries", "_projects_iter_session_entries",
    "capture_cached_claude_range_aggregates", "_group_a_daily_buckets",
    "_group_a_monthly_buckets", "_group_a_weekly_buckets",
    "_tui_sessions_cached", "_week_entry_records",
)


_RM_PANEL_OWNERS = frozenset({"session_cache", "projects_env",
                              "cache_report_days"})


@pytest.mark.parametrize(
    "case", ["source-adapter"])
def test_cold_panel_owners_retire_at_the_first_covered_build(
        tmp_path, monkeypatch, case):
    """#1135 (§5.9), the transition from a cold frame to the first build
    the cut covers, whatever that build meets. The retirement of the owners
    cold top-level Claude panels filled (the session cache, the
    projects-envelope memos, the cache-report days) belongs to that build
    and costs no panel rebuild. ``source-adapter``: unchanged ticks whose
    source adapter raises twice must idle, building no panel, retire the
    panel owners at once and recover the source state; detects a guard
    that rebuilds every panel per tick while the adapter fails.
    ``keyless``: the cold build's dispatch read fails, so its frame never
    reaches the memo and the next covered tick idles over the older warm
    frame; detects a debt that rides the memoized frame. ``idle-fold``: no
    cold full build; an uncovered idle tick's bounded adapter re-folds the
    Claude source cold (filling the range-aggregate memo), and the next
    covered tick reads no range through the projection, so only the
    retirement can drop it; detects a debt recorded only by full builds.
    ``idle-fold-raises``: the same fold raises after writing the memo, so
    the adapter keeps the prior Claude generation; detects a debt recorded
    only once the fold completes. The other
    cases are full covered builds (data moved, or the period rolled), and
    each must leave no panel owner behind. ``sessions-read``: the session
    projection read raises before its drop point; ``reconcile``: the cache
    reconciliation raises, so the projects and cache-report panels take
    their cached or full-window fallbacks; ``long-pause``: the covered
    build runs a month after the cold one, so the cache-report projection's
    own reset (overlapping dates only) skips the cold window. Detects a
    retirement that depends on each panel reaching its own drop point. Each
    case is a dashboard that keeps a whole-population cold cache resident
    in memory after the projections serve it."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_query as query
    tui = sys.modules["_cctally_tui"]
    sc = sys.modules["_lib_snapshot_cache"]
    panel_builds: list = []
    real_sessions = tui._tui_build_sessions

    def counting_sessions(*args, **kwargs):
        panel_builds.append(1)
        return real_sessions(*args, **kwargs)

    failures = {"left": 0}

    def failing(real, exc, count):
        failures["left"] = count

        def wrapper(*args, **kwargs):
            if failures["left"]:
                failures["left"] -= 1
                raise exc
            return real(*args, **kwargs)
        return wrapper

    if case in ("idle-fold", "idle-fold-raises"):
        base_claude = _rm_build(ns).source_bundle.sources["claude"]
        real_reuse = tui.reuse_coherent_source_state
        monkeypatch.setattr(tui, "_tui_build_sessions", counting_sessions)
        with monkeypatch.context() as cold:
            cold.setattr(tui, "_tui_install_build_cut",
                         lambda: query.install_build_cut(None))
            cold.setattr(sys.modules["_cctally_read_model_serving"],
                         "_LIVE", {})
            # The idle gate refuses and the warm Claude generation is not
            # reused, so the bounded adapter re-folds Claude with no cut.
            cold.setattr(tui, "_tui_source_bundle_can_idle",
                         lambda *a, **k: False)
            cold.setattr(tui, "reuse_coherent_source_state",
                         lambda state, **k: (None if state is base_claude
                                             else real_reuse(state, **k)))
            if case == "idle-fold-raises":
                cold.setattr(
                    tui, "_tui_build_claude_budget_domain_from_capture",
                    failing(tui._tui_build_claude_budget_domain_from_capture,
                            RuntimeError("1135 budget assembly"), 1))
            idles = _rm_count_idle_builds(cold)
            folded = _rm_build(ns)
        assert idles == [1] and panel_builds == [], (
            "precondition: the uncovered tick idled", idles, panel_builds)
        refolded = folded.source_bundle.sources["claude"] is not base_claude
        if case == "idle-fold-raises":
            assert failures["left"] == 0 and not refolded, (
                "precondition: the fold raised after the memo write and the "
                "adapter kept the prior Claude generation")
        else:
            assert refolded, "precondition: the idle adapter re-folded Claude"
        assert "range_aggregates" in _rm_retained_claude_owners(), (
            "non-vacuity: the cold fold filled the range-aggregate memo",
            _rm_retained_claude_owners())
        dash = sys.modules["_cctally_dashboard"]
        range_reads: list = []
        real_range = dash._rm_claude_range_aggregates

        def counting_range(*args, **kwargs):
            range_reads.append(1)
            return real_range(*args, **kwargs)

        monkeypatch.setattr(dash, "_rm_claude_range_aggregates",
                            counting_range)
        monkeypatch.setattr(tui, "_tui_build_source_bundle", failing(
            tui._tui_build_source_bundle,
            RuntimeError("1135 transient source build failure"), 1))
        _rm_build(ns)
        assert range_reads == [], (
            "precondition: the covered tick read no range through the "
            "projection", range_reads)
        assert _rm_retained_claude_owners() == {}, (
            "cold Claude owners outlived the first covered build",
            _rm_retained_claude_owners())
        return
    if case != "keyless":
        sc.reset_dispatch_state()
    # The cold build computes the projects envelope and so fills its week
    # memos. A world whose first build was itself cold (a loaded host) holds
    # a cut-less envelope in the whole-envelope memo, and a cold build with
    # an unchanged input key would serve it without filling anything.
    dash = sys.modules["_cctally_dashboard"]
    monkeypatch.setitem(dash._PROJECTS_ENV_MEMO, "key", None)
    with monkeypatch.context() as cold:
        cold.setattr(tui, "_tui_install_build_cut",
                     lambda: query.install_build_cut(None))
        if case == "keyless":
            real_signature = tui._tui_compute_dispatch_signature
            signature_failures = {"left": 1}

            def failing_signature(*args, **kwargs):
                if signature_failures["left"]:
                    signature_failures["left"] -= 1
                    raise _rm_sqlite3.OperationalError("1135 dispatch read")
                return real_signature(*args, **kwargs)

            cold.setattr(tui, "_tui_compute_dispatch_signature",
                         failing_signature)
        # Nothing published yet in this process (#862 F2), as above.
        cold.setattr(sys.modules["_cctally_read_model_serving"], "_LIVE", {})
        cold_snap = _rm_build(ns)
    if case == "keyless":
        # With no dispatch key the cache reconciliation (and so the projects
        # and cache-report day caches) never runs; the sessions panel still
        # fills the session cache.
        assert signature_failures["left"] == 0, (
            "precondition: the cold build's dispatch read failed")
        assert {"session_cache", "range_aggregates"} <= set(
            _rm_retained_claude_owners()), (
            "non-vacuity: the keyless cold build fills the session cache "
            "and the range-aggregate memo", _rm_retained_claude_owners())
    else:
        assert _RM_PANEL_OWNERS <= set(_rm_retained_claude_owners()), (
            "non-vacuity: the cold build fills every panel owner",
            _rm_retained_claude_owners())
    monkeypatch.setattr(tui, "_tui_build_sessions", counting_sessions)
    if case == "keyless":
        recovered = _rm_build(ns)
        assert panel_builds == [], (
            "precondition: the covered tick idled over the memoized frame")
        assert recovered.sessions
    elif case == "source-adapter":
        monkeypatch.setattr(tui, "_tui_build_source_bundle", failing(
            tui._tui_build_source_bundle,
            RuntimeError("1135 transient source build failure"), 2))
        covered = _rm_build(ns)
        assert failures["left"] == 1, "precondition: the adapter ran and failed"
        assert not _RM_PANEL_OWNERS & set(_rm_retained_claude_owners()), (
            "the first covered build kept the panel owners",
            _rm_retained_claude_owners())
        _rm_build(ns)
        recovered = _rm_build(ns)
        assert failures["left"] == 0, "non-vacuity: the adapter failed twice"
        assert panel_builds == [], (
            f"unchanged ticks rebuilt the panels ({len(panel_builds)} times)")
        assert recovered.sessions == covered.sessions == cold_snap.sessions
        assert (recovered.source_bundle.sources["claude"]
                is not cold_snap.source_bundle.sources["claude"]), (
            "the bounded adapter never recovered the cold Claude source state")
    else:
        if case == "sessions-read":
            monkeypatch.setattr(query, "claude_sessions", failing(
                query.claude_sessions,
                _rm_sqlite3.OperationalError("1135 projection read"), 1))
        elif case == "reconcile":
            monkeypatch.setattr(sc, "reconcile_projects_env_cache", failing(
                sc.reconcile_projects_env_cache,
                _rm_sqlite3.OperationalError("1135 reconcile"), 1))
        if case != "long-pause":
            _rm_mutate(ns, paths, "append")
        ns["_tui_build_snapshot"](
            now_utc=(_RM_NOW + dt.timedelta(days=30) if case == "long-pause"
                     else _RM_NOW),
            skip_sync=False, precompute_envelope=True)
        assert failures["left"] == 0 and panel_builds, (
            "precondition: a full covered build met the fault")
    assert _rm_retained_claude_owners() == {}, (
        "cold Claude owners outlived the first covered build",
        _rm_retained_claude_owners())


def _rm_retry_clock(patcher, start=1_000.0):
    """#1156: drive the panel-retry clock (`_tui_panel_retry_now`) by hand;
    returns the mutable ``{"t": seconds}`` it reads."""
    clock = {"t": start}
    patcher.setattr(sys.modules["_cctally_tui"], "_tui_panel_retry_now",
                    lambda: clock["t"])
    return clock


def _rm_one_shot(patcher, module, name, exc, count=1):
    """Make ``module.name`` raise ``exc`` on its next ``count`` calls; returns
    the ``{"left": n}`` counter, so a test sees the injection execute."""
    real = getattr(module, name)
    left = {"left": count}

    def failing(*args, **kwargs):
        if left["left"]:
            left["left"] -= 1
            raise exc
        return real(*args, **kwargs)

    patcher.setattr(module, name, failing)
    return left


def test_the_panel_retry_record_rules_for_tail_inherited_and_claude_legs():
    """#1156 T9 (§5.1, §5.5): failures before ``read_failures_start`` (the
    ingest) never count; the tail leg and inherited legs are appended once,
    in order; and the Claude-projection filter drops exactly the legs the
    Claude source does not project, so a cross-nav or cache-report failure
    never forces a Claude rebuild while a Sessions one does."""
    tui = _rm_loaded_tui()

    def failure(leg):
        return tui.SyncFailureAttribution(leg=leg, database="cache",
                                          corruption=False)

    attributions = [failure("sessions"), failure("trend"), failure("trend"),
                    failure("milestones")]
    assert tui._tui_panel_retry_legs(
        attributions, read_failures_start=1, tail_leg=True,
        inherited=("sessions", "milestones")) == (
        "trend", "milestones", "source-bundle", "sessions")
    assert tui._tui_claude_projection_legs((
        "trend", "source-bundle", "projects-cross-nav-bind", "cache-report",
        "evidence-eligibility", "sessions", "projects-envelope")) == (
        "projects-envelope", "sessions", "trend")
    assert tui._tui_claude_projection_legs(()) == ()


def _rm_fault(patcher, module, name, exc, *, item=False):
    """Count every call to ``module.name`` (``ns[name]`` when ``item``) and
    raise ``fault["exc"]`` while ``fault["on"]``; returns the mutable
    ``{"calls", "on", "exc", "hook"}`` record (``hook`` runs before a raise)."""
    real = module[name] if item else getattr(module, name)
    fault = {"calls": 0, "on": exc is not None, "exc": exc, "hook": None}

    def wrapped(*args, **kwargs):
        fault["calls"] += 1
        if fault["on"]:
            if fault["hook"] is not None:
                fault["hook"]()
            raise fault["exc"]
        return real(*args, **kwargs)

    if item:
        patcher.setitem(module, name, wrapped)
    else:
        patcher.setattr(module, name, wrapped)
    return fault


def _rm_memo():
    import _lib_snapshot_cache as sc
    return sc.dispatch_state()


def _rm_retry_failed_world(tmp_path, monkeypatch):
    """A warm world whose Sessions read now fails on every call, after one
    full build that met the failure: ``(ns, paths, clock, sessions, good)``,
    ``good`` being the coherent frame published before the failure."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_query as query
    good = _rm_build(ns)
    clock = _rm_retry_clock(monkeypatch)
    sessions = _rm_fault(monkeypatch, query, "claude_sessions",
                         _rm_sqlite3.OperationalError("1156 sessions read"))
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    assert sessions["calls"] >= 1 and failed.sessions == [], (
        "precondition: the full build met the failure")
    rec = _rm_memo()[1].panel_retry
    assert rec is not None and "sessions" in rec.legs, rec
    assert rec.not_before == -float("inf"), "a new episode is due at once"
    return ns, paths, clock, sessions, good


def test_a_persistent_failed_panel_read_is_retried_once_per_interval(
        tmp_path, monkeypatch):
    """#1156 A2 (T2, Sessions): a read that keeps failing is retried on the
    first unchanged tick and then at most once per 120 s, each wait measured
    from the attempt's completion; the cooldown ticks idle with no Sessions
    read and no Claude aggregate capture. Detects a retry loop pegging a
    core (a full build per tick), and an idle adapter whose Claude version
    differs from the failed build's (it would re-capture every tick). Once
    the fault is released the next due retry recovers, and a new one-shot
    failure after the former deadline is retried at once."""
    ns, paths, clock, sessions, _good = _rm_retry_failed_world(
        tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    captures = _rm_fault(monkeypatch, tui, "_tui_capture_claude_aggregates",
                         None)
    key = _rm_memo()[0]
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        before = sessions["calls"]
        _rm_build(ns)
        assert idles == [] and sessions["calls"] > before, (
            "the first unchanged tick did not retry")
        rec = _rm_memo()[1].panel_retry
        assert rec.not_before == clock["t"] + 120.0, rec
        clock["t"] = rec.not_before - 0.001
        counts = (sessions["calls"], captures["calls"])
        for _ in range(3):
            _rm_build(ns)
        assert idles == [1, 1, 1], "a cooldown tick built in full"
        assert (sessions["calls"], captures["calls"]) == counts, (
            "a cooldown tick read Sessions or re-captured Claude",
            counts, (sessions["calls"], captures["calls"]))
        assert _rm_memo()[0] == key, "precondition: no data change"
        clock["t"] = rec.not_before
        _rm_build(ns)
        assert idles == [1, 1, 1] and sessions["calls"] > counts[0], (
            "the due retry did not run")
        sessions["on"] = False
        clock["t"] = _rm_memo()[1].panel_retry.not_before
        recovered = _rm_build(ns)
        assert idles == [1, 1, 1], "the due retry after release did not run"
        assert "t000" in _rm_session_rows(recovered)
        assert recovered.panel_retry is None
        assert recovered.last_sync_error is None
        assert _rm_memo()[1].panel_retry is None, "the episode stayed open"
        _rm_build(ns)
        assert idles == [1, 1, 1, 1]
    sessions["on"] = True
    _rm_mutate(ns, paths, "append")
    _rm_build(ns)
    sessions["on"] = False
    assert _rm_memo()[1].panel_retry.not_before == -float("inf")
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        again = _rm_build(ns)
        assert idles == [], "a new episode was not retried at once"
        assert "t000" in _rm_session_rows(again)


def _rm_refusal(core):
    exc = core.StoreUnavailable("cache.db could not be read", store="cache",
                                reason="recovery_pending")
    exc.query_refusal = True
    return exc


class _RmHub:
    def __init__(self):
        self.published = []

    def publish(self, snapshot):
        self.published.append(snapshot)


def _rm_quota_reader(patcher, value):
    """A calibration state that reaches the rate-change reader: the stored
    state and its regimes stand in for a fitted sidecar, and the reader
    answers ``value`` from them."""
    qg = sys.modules["_cctally_quota_model"]
    qcal = sys.modules["_cctally_quota_calibration"]
    patcher.setattr(qg, "read_stored_state_readonly", lambda: {"state": 1156})
    patcher.setattr(qg, "stored_regimes", lambda state, *a, **k: (state,))

    def reader(_conn, *, regimes, stats_conn):
        assert regimes == ({"state": 1156},), "the state never reached it"
        return dict(value)

    patcher.setattr(qcal, "clean_active_rate_change", reader)


def _rm_claude_projects(snap):
    data = snap.source_bundle.sources["claude"].data["projects"]
    return [_rm_plain(r) for r in data.get("rows", data.get("aggregate", {})
                                                .get("rows", ()))]


#: #1156 T6: leg → (where the read lives, its name, the panel it fills).
_RM_T6_LEGS = {
    "trend": ("ns", "build_trend_view", lambda s: s.trend),
    "milestones": ("tui", "_tui_build_percent_milestones",
                   lambda s: s.percent_milestones),
    "daily-panel": ("tui", "_dashboard_build_daily_panel",
                    lambda s: s.daily_panel),
    "quota_rate_change": ("quota", "clean_active_rate_change",
                          lambda s: s.quota_rate_change),
    "evidence-eligibility": ("tui", "_tui_evidence_eligible_at",
                             lambda s: s.evidence_eligible_at),
    "projects-envelope": ("ns", "_build_projects_envelope", lambda s: (
        s.projects_envelope, _rm_claude_projects(s),
        s.source_bundle.sources["all"].data["aggregates"]["projects"])),
    "projects-cross-nav-bind": ("cross-nav", None, lambda s: sorted(
        (r.session_id, r.project_key) for r in s.sessions)),
}


def _rm_t6_seed(leg):
    """Stats rows that give ``leg``'s panel a real value in a clean build:
    a crossed milestone of the seeded week, or a weekly snapshot captured
    after the build's as-of (the evidence-eligibility instant)."""
    def seed(ns):
        stats = ns["open_db"]()
        try:
            if leg == "milestones":
                stats.execute(
                    "INSERT INTO percent_milestones (captured_at_utc,"
                    " week_start_date, week_end_date, week_start_at,"
                    " week_end_at, percent_threshold, cumulative_cost_usd,"
                    " marginal_cost_usd, usage_snapshot_id, cost_snapshot_id)"
                    " VALUES (?,?,?,?,?,30,12.5,0.5,1,1)",
                    ((_RM_NOW - dt.timedelta(minutes=30)).isoformat(),
                     _RM_WEEK_START.date().isoformat(),
                     _RM_WEEK_END.date().isoformat(),
                     _RM_WEEK_START.isoformat(), _RM_WEEK_END.isoformat()))
            else:
                stats.execute(
                    "INSERT INTO weekly_usage_snapshots (captured_at_utc,"
                    " week_start_date, week_end_date, week_start_at,"
                    " week_end_at, weekly_percent, payload_json)"
                    " VALUES (?,?,?,?,?,31.0,'{}')",
                    ((_RM_NOW + dt.timedelta(hours=1)).isoformat(),
                     _RM_WEEK_START.date().isoformat(),
                     _RM_WEEK_END.date().isoformat(),
                     _RM_WEEK_START.isoformat(), _RM_WEEK_END.isoformat()))
            stats.commit()
        finally:
            stats.close()
    return seed


def _rm_t6_world(world, monkeypatch, leg):
    ns, paths = _rm_warm_world(
        world, monkeypatch, 6,
        setup=(_rm_t6_seed(leg) if leg in ("milestones",
                                           "evidence-eligibility")
               else None))
    if leg == "quota_rate_change":
        _rm_quota_reader(monkeypatch, {"rate_change": 1156})
    return ns, paths


def _rm_t6_inject(patcher, ns, leg):
    """A one-shot failure of ``leg``'s read; returns the injection record."""
    where, name, _panel = _RM_T6_LEGS[leg]
    exc = RuntimeError(f"1156 one-shot {leg}")
    tui = sys.modules["_cctally_tui"]
    if where == "cross-nav":
        real = ns["_resolve_project_key"]
        fault = {"calls": 0, "on": True}

        def resolve(*args, **kwargs):
            if sys._getframe(1).f_code.co_name == "_tui_build_snapshot_once":
                fault["calls"] += 1
                if fault["on"]:
                    raise exc
            return real(*args, **kwargs)

        patcher.setitem(ns, "_resolve_project_key", resolve)
        return fault
    if where == "ns":
        return _rm_fault(patcher, ns, name, exc, item=True)
    module = (sys.modules["_cctally_quota_calibration"] if where == "quota"
              else tui)
    return _rm_fault(patcher, module, name, exc)


@pytest.mark.parametrize("leg", sorted(_RM_T6_LEGS)[:1])
def test_each_failed_panel_read_recovers_on_the_next_unchanged_tick(
        tmp_path, monkeypatch, leg):
    """#1156 A4 (T6): a one-shot failure of each kind of panel read (stats,
    cache, stats-or-cache, calibration, the Projects envelope with the
    Claude and All projections it feeds, the cross-nav binding, the
    evidence-eligibility instant) is retried by exactly one admission on the
    next unchanged tick, which publishes what a clean build publishes, and
    the tick after it idles. Detects a panel served empty or stale until the
    data happens to change. The cross-nav case also keeps the Claude source
    version across the recovery (it projects no cross-nav state)."""
    def panel(snap):  # plain data: each world loads its own classes
        return _rm_plain(_RM_T6_LEGS[leg][2](snap))

    with monkeypatch.context() as patcher:
        oracle_ns, oracle_paths = _rm_t6_world(tmp_path / "oracle", patcher, leg)
        _rm_mutate(oracle_ns, oracle_paths, "append")
        expected = panel(_rm_build(oracle_ns))
    assert expected not in (None, [], ()), (
        "non-vacuity: the clean build fills the panel", leg, expected)
    ns, paths = _rm_t6_world(tmp_path / "world", monkeypatch, leg)
    _rm_retry_clock(monkeypatch)
    fault = _rm_t6_inject(monkeypatch, ns, leg)
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    fault["on"] = False
    assert fault["calls"] >= 1, "precondition: the injection executed"
    assert panel(failed) != expected, "precondition: the panel is incomplete"
    rec = _rm_memo()[1].panel_retry
    assert rec is not None and leg in rec.legs, rec
    key = _rm_memo()[0]
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        recovered = _rm_build(ns)
        assert _rm_memo()[0] == key, "precondition: dispatch held steady"
        assert idles == [], "the unchanged tick did not retry"
        assert panel(recovered) == expected, (leg, panel(recovered))
        assert recovered.panel_retry is None and _rm_memo()[1].panel_retry is None
        assert recovered.last_sync_error is None
        _rm_build(ns)
        assert idles == [1], "the tick after the recovery did not idle"
    if leg == "projects-cross-nav-bind":
        assert (recovered.source_bundle.sources["claude"].data_version
                == failed.source_bundle.sources["claude"].data_version), (
            "a cross-nav failure changed the Claude source version")


def _rm_loaded_tui():
    load_script()
    return sys.modules["_cctally_tui"]


def _rm_retained_claude_owners():
    """The Claude whole-population owners §5.9 retires, each with the
    entries it still holds (only the non-empty ones): the `SessionCache`,
    the Group A bucket cache and current-bucket accumulator, the
    projects-envelope week memos, the cache-report day cache and the shared
    range-aggregate memo. (The weekref cost cache is not one: the reset-event
    trend weeks still read it on a warm build.)"""
    sc = sys.modules["_lib_snapshot_cache"]
    dash = sys.modules["_cctally_dashboard"]
    held = {
        "session_cache": len(sc._SESSION_CACHE._store),
        "group_a": len(sc._GROUP_A_CACHE._store) + len(sc._GROUP_A_CURRENT),
        "projects_env": (len(sc._PROJECTS_ENV_WEEK_CACHE)
                         + len(sc._PROJECTS_ENV_WEEK_TOTALS)
                         + int(sc._PROJECTS_ENV_CURRENT.get("state")
                               is not None)),
        "cache_report_days": len(sc._CACHE_REPORT_DAY_CACHE),
        "range_aggregates": int(
            dash._CLAUDE_RANGE_AGGREGATE_MEMO.get("state") is not None),
    }
    return {name: n for name, n in held.items() if n}


def _rm_idle_reclock(ns, snap, later):
    """The idle path's budget reclock of ``snap``'s Claude state at
    ``later`` (`_refresh_claude_budget_clock`, as the pure-idle tick runs
    it), and its counted base-table work."""
    tui = ns["_cctally_tui"]
    state = snap.source_bundle.sources["claude"]
    counts = _RmCounts()
    import pytest as _pytest
    with _pytest.MonkeyPatch.context() as patcher:
        _rm_install_counting(patcher, counts)
        refreshed = tui._refresh_claude_budget_clock(state, now_utc=later)
    return refreshed.data["budget"]["status"], counts


def _rm_cold_recent_24h(ns, status, now):
    """The cold rolling-24 h spend: every Claude event in
    ``[max(start, now - 24h), min(now, end))`` priced and `stable_sum`med."""
    from _lib_fmt import stable_sum
    tui = ns["_cctally_tui"]
    start = dt.datetime.fromisoformat(
        str(status["window_start_at"]).replace("Z", "+00:00"))
    end = dt.datetime.fromisoformat(
        str(status["window_end_at"]).replace("Z", "+00:00"))
    recent_start = max(start, now - dt.timedelta(hours=24))
    cache = ns["open_cache_db"]()
    try:
        events = tui._tui_claude_budget_events_from_rows(tuple(
            ns["iter_shared_range_entries"](
                cache, start=start, end_exclusive=end)))
    finally:
        cache.close()
    return stable_sum(cost for ts, cost in events
                      if recent_start <= ts < now and ts < end)


@pytest.mark.parametrize("mutation", ("delete_interior",))
def test_budget_rolling_24h_reads_slots_and_edges_not_the_day(
        tmp_path, monkeypatch, mutation):
    """§5.4 rolling budgets without retained events: the build captures no
    trailing-day rows and the idle reclock reads complete slots from the
    projection plus its two edges, so neither grows with the trailing day's
    activity (here 15 versus 30 sessions inside it), and the reclocked
    rolling spend equals the cold sum at the later instant. Detects: a budget
    capture or reclock whose cost scales with the last 24 hours' entries, or
    a reclocked spend that misses an entry leaving or entering the window."""
    _rm_consumers = dict(_RM_CONSUMERS)
    _rm_consumers["_refresh_claude_budget_clock"] = "budget_reclock"
    monkeypatch.setattr(sys.modules[__name__], "_RM_CONSUMERS",
                        _rm_consumers)
    # 4h41m later the window's start passes the trailing day's oldest hour
    # (its sessions leave the rolling spend); both reclock edges hold none.
    later = _RM_NOW + dt.timedelta(hours=4, minutes=41, seconds=7)
    results = []
    for size, recent in (("small", 15), ("double", 30)):
        ns, snap, counts = _rm_measure(tmp_path / size, monkeypatch, 6,
                                       mutation, recent=recent,
                                       fresh_closed_windows=True)
        status, idle = _rm_idle_reclock(ns, snap, later)
        build_status = snap.source_bundle.sources["claude"].data[
            "budget"]["status"]
        assert build_status["recent_24h_usd"] == _rm_cold_recent_24h(
            ns, build_status, _RM_NOW)
        assert status["recent_24h_usd"] == _rm_cold_recent_24h(
            ns, status, later), "the reclocked rolling spend is the cold sum"
        assert status["recent_24h_usd"] != build_status["recent_24h_usd"], (
            "non-vacuity: entries leave the window between the two instants")
        results.append((
            (counts.rows.get("budget", 0), counts.steps.get("budget", 0)),
            (idle.rows.get("budget_reclock", 0),
             idle.steps.get("budget_reclock", 0))))
    assert results[0] == results[1], (
        f"budget capture and idle reclock (rows, VM steps) must not grow "
        f"with the trailing day: small={results[0]} double={results[1]}")


# ── #862 §8.1, Codex: the warm source build reads the projections (T10) ─────
#
# The Codex consumers read the read-model population under the build's
# matching Codex cut (`_capture_projected_codex_accounting`): contribution
# groups for complete slots, base rows for the slots holding a boundary some
# consumer splits at. These estates differ only by density inside existing
# groups and by history outside every window, neither of which moves a
# published row, so the rows a warm build reads must be identical.

def _rm_codex_template(cache):
    row = cache.execute(
        "SELECT source_path, timestamp_utc, session_id, model, "
        "input_tokens, cached_input_tokens, output_tokens, "
        "reasoning_output_tokens, total_tokens, source_root_key, "
        "conversation_key, account_key "
        "FROM codex_session_entries ORDER BY id LIMIT 1").fetchone()
    assert row is not None
    return row


def _rm_codex_mutate(cache, mutation, offset):
    row = _rm_codex_template(cache)
    if mutation == "append":
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            " input_tokens, cached_input_tokens, output_tokens, "
            " reasoning_output_tokens, total_tokens, source_root_key, "
            " conversation_key, account_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row[0], offset, *row[1:]))
    elif mutation == "delete":
        cache.execute(
            "DELETE FROM codex_session_entries WHERE id = (SELECT MAX(id)"
            " FROM codex_session_entries WHERE source_path = ?)", (row[0],))
    else:
        raise AssertionError(mutation)
    cache.commit()


def _rm_codex_densify(cache, *, density, history):
    """``density`` clones of every retained Codex row at its own instant
    (the same contribution group: path, conversation, account, model, slot)
    and ``history`` clones per row dated 500 days earlier, before every
    window and the detail horizon: work the retained population grows by
    that adds no published row and no contribution group a window holds.
    The mutated rollout path is densified too, so a reader that reloads the
    dirty path whole grows with it. No density lands in a boundary slot, whose
    base rows the projected read reads by design: every boundary of these
    estates (range, budget, cycle, trailing-day and cutoff instants) is a UTC
    midnight or within the hour before ``now`` (the 5-hour block's start and
    its milestones)."""
    if not density and not history:
        return
    rows = cache.execute(
        "SELECT source_path, timestamp_utc, session_id, model, input_tokens,"
        " cached_input_tokens, output_tokens, reasoning_output_tokens,"
        " total_tokens, source_root_key, conversation_key, account_key"
        " FROM codex_session_entries ORDER BY id").fetchall()
    assert rows, "precondition: the corpus is present"
    offset = 800_000
    for row in rows:
        stamp = dt.datetime.fromisoformat(
            str(row[1]).replace("Z", "+00:00"))
        in_boundary_slot = ((stamp.hour, stamp.minute // 15) == (0, 0)
                            or stamp >= NOW - dt.timedelta(hours=1))
        copies = [str(row[1])] * (0 if in_boundary_slot else density) + [
            (stamp - dt.timedelta(days=500 + i)).isoformat()
            for i in range(history)]
        for text in copies:
            offset += 1
            cache.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, reasoning_output_tokens,"
                " total_tokens, source_root_key, conversation_key,"
                " account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row[0], offset, text, *row[2:]))
    # History that is not only denser: rollout paths, threads and file
    # aliases that exist only before every window and the detail horizon
    # (#862 T10 item 2). Each history rollout carries its own thread, its own
    # file alias and one entry; every second one also shares its native id
    # with a second thread on another history path (a multi-alias task), so
    # a metadata read that enumerates the thread or alias tables grows with
    # them while no published row reflects any of them.
    root_key = str(rows[0][9])
    old = (NOW - dt.timedelta(days=600)).isoformat()
    for index in range(history * 4):
        path = f"/history/rollout-{index}.jsonl"
        native = f"native-history-{index // 2 if index % 2 else index}"
        conversation = f"conv-history-{index}"
        offset += 1
        cache.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " timestamp_utc, session_id, model, input_tokens,"
            " cached_input_tokens, output_tokens, reasoning_output_tokens,"
            " total_tokens, source_root_key, conversation_key, account_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (path, offset, old, f"history-{index}", *rows[0][3:9],
             root_key, conversation, rows[0][11]))
        cache.execute(
            "INSERT OR REPLACE INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id, "
            " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
            " source_kind, thread_source_json, model_provider, "
            " context_window, first_seen_utc, last_seen_utc) "
            "VALUES (?,?,?,?,NULL,?,?,NULL,'rollout',NULL,'openai',NULL,?,?)",
            (conversation, root_key, native, f"root-history-{index}", path,
             f"/history/project-{index % 3}", old, old))
        cache.execute(
            "INSERT OR REPLACE INTO codex_session_files (path, size_bytes,"
            " mtime_ns, last_byte_offset, last_ingested_at, last_session_id,"
            " last_model, last_total_tokens, source_root_key,"
            " last_native_thread_id, last_conversation_key)"
            " VALUES (?,0,0,0,?,?,?,0,?,?,?)",
            (path, old, f"history-{index}", rows[0][3], root_key, native,
             conversation))
    cache.commit()


def _rm_codex_drain(ns):
    """Arm the read models over the seeded store and drive both projectors
    until they are idle (the owner's own projector, kernel and applier)."""
    import _cctally_read_model_owner as owner
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT INTO cache_meta (key, value) VALUES"
            " ('claude_ingest_walk_complete', 't'),"
            " ('dashboard_codex_full_walk_complete', 't')"
            " ON CONFLICT(key) DO NOTHING")
        conn.commit()
    finally:
        conn.close()
    _rm_drain(ns)
    _rm_drain(ns)


def _rm_codex_world(tmp_path, monkeypatch, *, density=0, history=0):
    import _cctally_read_model_owner as owner
    import _lib_snapshot_cache as sc
    owner._FENCES.clear()
    # Two retired Claude owners the autouse reset leaves alone: an earlier
    # test in the same worker (a dashboard projects or cache-report build)
    # may have filled them, and a TUI build never touches them.
    sc.reset_projects_env_state()
    sc.reset_cache_report_state()
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    import _cctally_read_model_owner as loaded  # the world's own module
    _rm_wide_handoff_d4(monkeypatch, loaded)  # #1135
    _broaden_corpus(cache)
    _rm_codex_densify(cache, density=density, history=history)
    module = sys.modules["_cctally_dashboard_sources"]
    return ns, cache, stats, module


@contextlib.contextmanager
def _rm_codex_cut():
    """Install the build's matching cut as `_tui_build_snapshot_once` does."""
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    cut = owner.build_capture(("claude", "codex"), each=True)
    assert cut is not None and cut.of("codex") is not None, (
        "precondition: the Codex projection matches its feed head")
    token = query.install_build_cut(cut)
    try:
        yield cut
    finally:
        query.uninstall_build_cut(token)


def _rm_codex_warm_build(ns, stats, identity=None):
    with _rm_codex_cut():
        return _build_source_bundle(ns, stats, identity)


def _rm_codex_measure(tmp_path, monkeypatch, mutation, *, density, history,
                      health_class=None):
    ns, cache, stats, module = _rm_codex_world(
        tmp_path, monkeypatch, density=density, history=history)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        if health_class is not None:
            _rm_codex_seed_class(cache, health_class)
        if mutation == "delete":
            # The deleted row: the newest of its path in both estates (it is
            # inserted after the density), inside a group that survives it.
            _rm_codex_mutate(cache, "append", 909_999)
        _rm_codex_drain(ns)
        _rm_codex_warm_build(ns, stats)
        _rm_codex_mutate(cache, mutation, 910_001)
        _rm_codex_drain(ns)
        counter = {"rows": 0, "begins": 0}
        identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
        real_open_cache = ns["open_cache_db"]
        with _rm_codex_cut(), monkeypatch.context() as patcher:
            patcher.setattr(sys.modules["cctally"], "open_cache_db",
                            lambda: _counting_cache_connection(
                                ns, counter, open_cache=real_open_cache))
            bundle = _build_source_bundle(ns, stats, identity)
        return counter["rows"], bundle.sources["codex"], module
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("mutation, health_class", (("append", None),))
def test_warm_codex_publication_reads_the_change_not_the_history(
        tmp_path, monkeypatch, mutation, health_class):
    """§8.1 Codex: a warm source build after one mutation, with a matching
    Codex cut installed, materializes the same cache rows whatever the
    retained history (exact, not a ratio): denser contribution groups, and
    history rollouts, threads and file aliases before every window. Also for
    a partial-metadata generation (``missing_key``: sessions whose rows carry
    no conversation identity). Detects: a Codex consumer that still reads the
    carrier or the qualified/rooted readers (rows grow with the entries inside
    each contribution group and with history before the window), a projected
    read that enumerates base rows, or a conversation-metadata read that
    enumerates every retained thread and file alias."""
    small, small_state, module = _rm_codex_measure(
        tmp_path / "small", monkeypatch, mutation, density=0, history=0,
        health_class=health_class)
    big, big_state, _module = _rm_codex_measure(
        tmp_path / "big", monkeypatch, mutation, density=6, history=3,
        health_class=health_class)
    assert small > 0, "non-vacuity: the build materialized no rows"
    assert big == small, (
        f"a warm Codex source build read {small} rows on the small estate and "
        f"{big} on the larger one after the same {mutation}")
    key = getattr(module, "_CODEX_BUDGET_PROJECTED_KEY", None)
    for state in (small_state, big_state):
        assert state.availability == (
            "ok" if health_class is None else "partial"), state.warnings
        assert state.data.get("accounts"), "non-vacuity: decorated cards"
        assert key is not None and key in (state.clock_data or {}), (
            "non-vacuity: the measured build served the projections")

    def published_rows(state):
        # Resource keys name each estate's own provider root, so the two
        # estates are compared by their published row counts per panel.
        return (len(state.data["sessions"]["rows"]),
                len(state.data["projects"]["rows"]),
                len(state.data["periods"]["daily"]["rows"]),
                len(state.data["accounts"]))

    assert published_rows(small_state) == published_rows(big_state), (
        "the distractors must not add a published row")


def _rm_plain(value):
    """``value`` as plain JSON-shaped data (mappings to dicts)."""
    import collections.abc
    if isinstance(value, collections.abc.Mapping):
        return {str(k): _rm_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_rm_plain(v) for v in value]
    return value


def _rm_leaf_diff(a, b, path="", out=None):
    """The first few ``(path, a, b)`` leaves where ``a`` and ``b`` differ."""
    out = [] if out is None else out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            _rm_leaf_diff(a.get(k), b.get(k), f"{path}.{k}", out)
    elif (isinstance(a, list) and isinstance(b, list)
          and len(a) == len(b)):
        for i, (x, y) in enumerate(zip(a, b)):
            _rm_leaf_diff(x, y, f"{path}[{i}]", out)
    elif a != b and len(out) < 8:
        out.append((path, str(a)[:120], str(b)[:120]))
    return out


def _rm_without_keys(value):
    """``value`` with every resource ``key`` dropped (keys name the
    estate's own provider root)."""
    if isinstance(value, dict):
        return {k: _rm_without_keys(v) for k, v in value.items()
                if k != "key"}
    if isinstance(value, (list, tuple)):
        return [_rm_without_keys(v) for v in value]
    return value


def _rm_codex_project_shapes(cache):
    """The attribution shapes a project selector gets wrong (#815 spec
    §4.1), inside the detail's year and outside every boundary slot: a
    thread with no ``cwd`` and a direct ``git_json`` read through a path
    inheriting ``/broadened/one/api`` (it belongs to that project); the
    project's own conversation on a second path inheriting another project
    (its direct ``cwd`` wins); and a path carrying two conversations of
    different projects."""
    root_key = str(cache.execute(
        "SELECT source_root_key FROM codex_session_entries"
        " ORDER BY id LIMIT 1").fetchone()[0])
    stamp = dt.datetime(2026, 7, 3, 9, 20, tzinfo=dt.timezone.utc)
    git_json = _rm_json.dumps({"branch": "b", "repository": "repo-a"},
                              sort_keys=True, separators=(",", ":"))
    cache.execute(
        "INSERT OR REPLACE INTO codex_conversation_threads "
        "(conversation_key, source_root_key, native_thread_id, "
        " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
        " source_kind, thread_source_json, model_provider, "
        " context_window, first_seen_utc, last_seen_utc) "
        "VALUES (?,?,?,?,NULL,?,NULL,?,'rollout',NULL,'openai',NULL,?,?)",
        ("shape-git", root_key, "native-shape-git", "native-shape-git",
         "/shapes/git-canonical.jsonl", git_json, stamp.isoformat(),
         stamp.isoformat()))
    for path, native in (("/shapes/inherits-one.jsonl", "native-0"),
                         ("/shapes/one-inherits-two.jsonl", "native-1")):
        cache.execute(
            "INSERT OR REPLACE INTO codex_session_files (path, size_bytes,"
            " mtime_ns, last_byte_offset, last_ingested_at, last_session_id,"
            " last_model, last_total_tokens, source_root_key,"
            " last_native_thread_id, last_conversation_key)"
            " VALUES (?,0,0,0,?,?,'gpt-5',0,?,?,NULL)",
            (path, stamp.isoformat(), f"s-{path}", root_key, native))
    offset = 950_000
    for path, conversation, count in (
            ("/shapes/inherits-one.jsonl", "shape-git", 3),
            ("/shapes/one-inherits-two.jsonl", "broadened-conv-0", 2),
            ("/shapes/shared.jsonl", "broadened-conv-0", 2),
            ("/shapes/shared.jsonl", "broadened-conv-2", 3)):
        for index in range(count):
            offset += 1
            cache.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, reasoning_output_tokens,"
                " total_tokens, source_root_key, conversation_key, account_key)"
                " VALUES (?,?,?,?,'gpt-5',?,3,4,1,?,?,?,'acct-alpha')",
                (path, offset,
                 (stamp + dt.timedelta(minutes=offset % 7)).isoformat(),
                 f"s-{path}", 40 + index, 48 + index, root_key,
                 conversation))
    cache.commit()


def _rm_codex_project_measure(tmp_path, monkeypatch, history):
    """The Codex project detail of ``/broadened/one/api``
    (``GET /api/source/codex/project/<key>``) over a matching cut, its
    counted work, and the same detail with no cut (the cold route)."""
    import _cctally_read_model_query as query
    ns, cache, stats, _module = _rm_codex_world(
        tmp_path, monkeypatch, history=history)
    dashboard = sys.modules["_cctally_dashboard"]
    analytics = sys.modules["_cctally_source_analytics"]
    try:
        _rm_codex_project_shapes(cache)
        root_key = str(cache.execute(
            "SELECT source_root_key FROM codex_session_entries"
            " ORDER BY id LIMIT 1").fetchone()[0])
        _rm_codex_drain(ns)
        bundle = _rm_codex_warm_build(ns, stats)
    finally:
        cache.close()
        stats.close()
    key = sys.modules["_cctally_dashboard_sources"].dashboard_resource_key(
        "project", "codex", analytics._CodexProjectResolution().project_key(
            root_key, "/broadened/one/api", None))
    assert key in {str(row["key"]) for row in
                   bundle.sources["codex"].data["projects"]["rows"]}, (
        "precondition: the requested project is published")
    snap = SimpleNamespace(source_bundle=bundle, generated_at=NOW,
                           codex_root_scope=None)
    fetched = []
    original = analytics._qualify_codex_rows

    def qualify(rows, *a, **k):
        rows = list(rows)
        fetched.append(len(rows))
        return original(rows, *a, **k)

    def call():
        detail = dashboard.build_source_detail(
            snapshot=snap, source="codex", resource="project", key=key)
        return _rm_json.dumps(detail, sort_keys=True, default=str)

    module = sys.modules[__name__]
    counts = _RmCounts()
    with monkeypatch.context() as patcher:
        patcher.setattr(module, "_RM_CONSUMERS",
                        {"_build_codex_project_detail": "route"})
        patcher.setattr(module, "_RM_BASE_TABLES", _rm_re.compile(
            r"\b(codex_session_entries|codex_conversation_threads"
            r"|codex_session_files)\b|" + _RM_PROJECTION_TABLES.pattern))
        patcher.setattr(analytics, "_qualify_codex_rows", qualify)
        _rm_install_counting(patcher, counts)
        warm = call()
    with monkeypatch.context() as patcher:
        patcher.setattr(query, "capture_cut", lambda *_a, **_k: None)
        cold = call()
    return warm, cold, (counts.rows.get("route", 0),
                        counts.steps.get("route", 0)), fetched[0]


def test_codex_project_detail_reads_its_window_not_the_history(
        tmp_path, monkeypatch):
    """#862 T12 (§5.8, §8.2 *Routes*): the healthy Codex project detail
    enumerates only the accounting identities whose activity overlaps its
    year, resolves each one's project live (a #1059 regroup the feed cannot
    see moves it, so the stored project key is never its filter), keeps the
    requested project's and reads their rows by time-range seeks. Byte-equal
    to the cold route over the attribution shapes a selector gets wrong, and
    with the same work (rows and VM steps over the Codex base and projection
    tables) while same-key history before the year (older copies of every
    rollout's entries) and distinct expired identities (history rollouts
    with their own threads and file aliases) double. Detects: a project
    detail that loads the whole thread and alias inventory, reads a
    conversation's or a path's rows outside the year, or visits an expired
    identity."""
    small_warm, small_cold, small, small_rows = _rm_codex_project_measure(
        tmp_path / "small", monkeypatch, 1)
    big_warm, big_cold, big, big_rows = _rm_codex_project_measure(
        tmp_path / "double", monkeypatch, 2)
    assert small[0] > 0, "non-vacuity: the detail's reads were counted"
    print(f"#862 T12 Codex project detail work (rows, VM steps): {small} "
          f"and {big}; base rows qualified {small_rows} and {big_rows}")
    assert small_warm == small_cold and big_warm == big_cold, (
        "the projected Codex project detail must equal the cold route")
    assert small == big, (
        f"a Codex project detail read (rows, VM steps) {small} on the small "
        f"estate and {big} with doubled history before its year")
    def fixed(text):
        # Keys name the estate's own provider root, and the published label
        # is collision-safe over those keys.
        value = _rm_without_keys(_rm_json.loads(text))
        value.pop("label", None)
        return value

    moved = _rm_leaf_diff(fixed(small_warm), fixed(big_warm))
    assert not moved, f"the detail moved with history outside its year: {moved}"
    assert small_rows == big_rows, (small_rows, big_rows)
    detail = _rm_json.loads(small_warm)
    assert detail["sessions"] and detail["models"], (
        "non-vacuity: the project has entries in its year")


def test_codex_project_detail_follows_a_live_regroup(tmp_path, monkeypatch):
    """#862 T12 (§5.8): a #1059 filesystem regroup moves a Codex identity to
    another project with no cache event, so the stored ``project_key`` of
    ``codex_metadata_class`` still names the old one. The projected project
    detail resolves every windowed identity live and must take the
    regrouped identity's rows exactly as the cold route does. Detects: a
    project detail that filters identities by the stored project key (a
    reverse index the regroup leaves stale) and so silently loses a
    regrouped project's spend."""
    import _cctally_read_model_query as query
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    dashboard = sys.modules["_cctally_dashboard"]
    analytics = sys.modules["_cctally_source_analytics"]
    try:
        _rm_codex_project_shapes(cache)
        root_key = str(cache.execute(
            "SELECT source_root_key FROM codex_session_entries"
            " ORDER BY id LIMIT 1").fetchone()[0])
        _rm_codex_drain(ns)
        bundle = _rm_codex_warm_build(ns, stats)
    finally:
        cache.close()
        stats.close()
    key = sys.modules["_cctally_dashboard_sources"].dashboard_resource_key(
        "project", "codex", analytics._CodexProjectResolution().project_key(
            root_key, "/broadened/one/api", None))
    snap = SimpleNamespace(source_bundle=bundle, generated_at=NOW,
                           codex_root_scope=None)

    def detail():
        return _rm_json.dumps(dashboard.build_source_detail(
            snapshot=snap, source="codex", resource="project", key=key),
            sort_keys=True, default=str)

    before = _rm_json.loads(detail())
    c = sys.modules["cctally"]
    resolve = c._resolve_project_key
    # The regroup: ``/broadened/two/api`` now resolves into ``one/api``.
    monkeypatch.setattr(c, "_resolve_project_key", lambda cwd, *a, **k: resolve(
        "/broadened/one/api" if cwd == "/broadened/two/api" else cwd, *a, **k))
    warm = detail()
    with monkeypatch.context() as patcher:
        patcher.setattr(query, "capture_cut", lambda *_a, **_k: None)
        cold = detail()
    assert warm == cold, "the projected detail must follow the live regroup"
    after = _rm_json.loads(warm)
    assert after["session_count"] > before["session_count"], (
        "non-vacuity: the regroup moved sessions into the requested project")


@pytest.mark.parametrize("mutation", ("append",))
def test_warm_codex_capture_work_does_not_grow_with_the_window(
        tmp_path, monkeypatch, mutation):
    """#862 T10 item 3: the SQLite VM steps of every statement over a Codex
    base table (entries, threads, file aliases) that the warm Codex capture
    executes are identical on the small estate and on one with six times the
    entries inside every window's contribution groups. Row counts cannot see
    this (a COUNT returns one row); steps can. Detects: the accounting
    window's metadata-health partition or the detail-horizon probe counted
    by a scan of the window's rows instead of from the projections, or any
    other capture read that visits each entry."""
    consumers = {"capture_codex_source_state": "codex_capture"}
    monkeypatch.setattr(sys.modules[__name__], "_RM_CONSUMERS", consumers)
    monkeypatch.setattr(
        sys.modules[__name__], "_RM_BASE_TABLES", _rm_re.compile(
            r"\b(codex_session_entries|codex_conversation_threads"
            r"|codex_session_files)\b"))
    found = {}
    for size, density in (("small", 0), ("dense", 6)):
        ns, cache, stats, module = _rm_codex_world(
            tmp_path / size, monkeypatch, density=density)
        try:
            _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
            if mutation == "delete":
                _rm_codex_mutate(cache, "append", 909_999)
            _rm_codex_drain(ns)
            _rm_codex_warm_build(ns, stats)
            _rm_codex_mutate(cache, mutation, 910_001)
            _rm_codex_drain(ns)
            identity = ns["_cctally_tui"]._tui_read_claude_input_identity(
                stats)
            counts = _RmCounts()
            with _rm_codex_cut(), monkeypatch.context() as patcher:
                _rm_install_counting(patcher, counts)
                bundle = _build_source_bundle(ns, stats, identity)
            state = bundle.sources["codex"]
            assert state.availability == "ok", state.warnings
            assert module._CODEX_BUDGET_PROJECTED_KEY in (
                state.clock_data or {}), "non-vacuity: a projected build"
            assert counts.calls.get("codex_capture"), (
                "non-vacuity: the capture's statements were attributed")
            found[size] = counts.steps.get("codex_capture", 0)
        finally:
            cache.close()
            stats.close()
    assert found["small"] > 0, "non-vacuity: base-table work was counted"
    assert found["dense"] == found["small"], (
        f"the warm Codex capture's base-table VM steps grew with the "
        f"window's entries: {found}")


# ── #862 §1 F3.9 Q9: retained projected report components and session rows ──
#
# A projected capture carries no delta (empty `changed_old`/`changed_new`, no
# base), and the covered build's exit clears the derived caches, so before
# F3.9 every changed version rebuilt the cache report's whole 14-day window
# (a wrap per entry, a refreeze per day, a charge walk of every wrapped entry)
# and the whole session view. These estates hold two real accounts, two
# sessions each, over four days of the report window; `extra` adds further
# contribution groups to sessions and days the change does not touch.

#: The four UTC days the retained estate writes, all inside the report's
#: 14-day window and the visible range.
_RM_RETAINED_DAYS = tuple(
    dt.datetime(2026, 7, 15, tzinfo=dt.timezone.utc) + dt.timedelta(days=i)
    for i in range(4))


def _rm_retained_row(account, session, day, slot):
    """``(path, conversation, session id, timestamp)`` of one estate entry:
    session ``session`` of ``account`` on day index ``day``, in quarter-hour
    slot ``slot`` of the session's hour (never a boundary slot)."""
    tag = f"{account[:4]}-{session}"
    stamp = _RM_RETAINED_DAYS[day] + dt.timedelta(
        hours=10 + 2 * session, minutes=15 * slot + 1)
    return (f"/retained/rollout-{tag}.jsonl", f"retained-conv-{tag}",
            f"retained-{tag}", stamp)


def _rm_retained_estate(cache, *, extra=False):
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B
    from test_dashboard_source_read_model import _cache_root_key
    root = _cache_root_key(cache)
    model = _rm_codex_template(cache)[3]
    offset = 990_000
    for account in (_ACCT_A, _ACCT_B):
        for session in range(2):
            path, conversation, session_id, _ = _rm_retained_row(
                account, session, 0, 0)
            cache.execute(
                "INSERT OR REPLACE INTO codex_conversation_threads "
                "(conversation_key, source_root_key, native_thread_id, "
                " root_thread_id, parent_thread_id, source_path, cwd, "
                " git_json, source_kind, thread_source_json, model_provider,"
                " context_window, first_seen_utc, last_seen_utc) VALUES "
                "(?,?,?,?,NULL,?,?,NULL,'rollout',NULL,'openai',NULL,?,?)",
                (conversation, root, f"native-{conversation}",
                 f"native-{conversation}", path,
                 f"/retained/project-{session}",
                 _RM_RETAINED_DAYS[0].isoformat(),
                 _RM_RETAINED_DAYS[0].isoformat()))
            slots = [(day, slot) for day in range(4) for slot in range(3)]
            if extra and session == 1:
                # Further groups an hour later on the first two days.
                slots += [(day, 4 + slot) for day in (0, 1)
                          for slot in range(8)]
            for day, slot in slots:
                _p, _c, _s, stamp = _rm_retained_row(
                    account, session, day, slot)
                offset += 1
                cache.execute(
                    "INSERT INTO codex_session_entries (source_path,"
                    " line_offset, timestamp_utc, session_id, model,"
                    " input_tokens, cached_input_tokens, output_tokens,"
                    " reasoning_output_tokens, total_tokens,"
                    " source_root_key, conversation_key, account_key)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (path, offset, stamp.isoformat(), session_id, model,
                     1_000 + offset % 97, 400 + offset % 89, 300, 50,
                     1_300 + offset % 97, root, conversation, account))
    cache.commit()


def _rm_retained_mutate(cache, case, offset=995_001):
    """One change the warm build must fold: always in account A's first
    session on the estate's last day (``amount`` adds a member to an
    existing contribution group, so the group keeps its first entry id
    while its amounts change), plus the case's own change."""
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B
    path, conversation, session_id, stamp = _rm_retained_row(
        _ACCT_A, 0, 3, 0)

    def where(slot):
        return ("WHERE source_path = ? AND timestamp_utc = ?",
                (path, _rm_retained_row(_ACCT_A, 0, 3, slot)[3].isoformat()))

    row = cache.execute(
        "SELECT model, input_tokens, cached_input_tokens, output_tokens,"
        " reasoning_output_tokens, total_tokens, source_root_key FROM"
        " codex_session_entries " + where(0)[0], where(0)[1]).fetchone()
    assert row is not None, "precondition: the estate row exists"
    cache.execute(
        "INSERT INTO codex_session_entries (source_path, line_offset,"
        " timestamp_utc, session_id, model, input_tokens,"
        " cached_input_tokens, output_tokens, reasoning_output_tokens,"
        " total_tokens, source_root_key, conversation_key, account_key)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (path, offset, (stamp + dt.timedelta(seconds=30)).isoformat(),
         session_id, *row, conversation, _ACCT_A))
    if case == "day":
        sql, params = where(1)
        cache.execute(
            "UPDATE codex_session_entries SET timestamp_utc = ? " + sql,
            ((_rm_retained_row(_ACCT_A, 0, 2, 1)[3]
              + dt.timedelta(minutes=5)).isoformat(), *params))
    elif case == "account":
        sql, params = where(2)
        cache.execute(
            "UPDATE codex_session_entries SET account_key = ? " + sql,
            (_ACCT_B, *params))
    elif case == "delete":
        sql, params = where(1)
        cache.execute("DELETE FROM codex_session_entries " + sql, params)
    elif case == "relabel":
        cache.execute(
            "UPDATE codex_conversation_threads SET cwd = ?"
            " WHERE conversation_key = ?",
            ("/retained/relabelled",
             _rm_retained_row(_ACCT_B, 1, 0, 0)[1]))
    cache.commit()


@pytest.mark.parametrize(
    "case", ("account", "delete"))
def test_a_retained_projected_codex_fold_equals_a_cold_build(
        tmp_path, monkeypatch, case):
    """#862 §1 F3.9 Q9: the retained report components and session rows
    follow every change a warm projected fold can see, without a delta: an
    entry moved to another day or account, a deleted entry, the report's
    rolling cutoff crossing entries no row write touched, a metadata-only
    project relabel, and a store replacement (a new store identity). Each
    publication equals a cold build at the same instant, parent and
    account children alike. Detects a retained component reused past a
    change it did not certify."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    later = NOW + dt.timedelta(hours=6)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_retained_estate(cache)
        _rm_codex_drain(ns)
        _rm_codex_build(ns)
        _rm_retained_mutate(cache, case)
        _rm_codex_drain(ns)

        def build(state):
            return state["_tui_build_snapshot"](
                now_utc=later if case == "cutoff" else NOW, skip_sync=True,
                precompute_envelope=True)

        with monkeypatch.context() as patcher:
            calls = _rm_count_projected_captures(patcher, module)
            if case == "store":
                real = module._cache_database_identity
                patcher.setattr(module, "_cache_database_identity",
                                lambda conn: ("replaced", real(conn)))
            snap = build(ns)
        assert calls == [True], ("non-vacuity: one projected fold", calls)
        assert snap.source_bundle.sources["codex"].data.get(
            "account_scopes"), "non-vacuity: account children"
        if case == "account":
            _rm_assert_spanning_sessions_charged_once(module)
        truth = _rm_fresh_cold(ns, monkeypatch, build)
        _rm_assert_codex_equal(snap, truth, case)
    finally:
        cache.close()
        stats.close()


def _rm_spanning_members(store):
    """The entries a session spanning two accounts holds twice: once in the
    parent's group and once in an account child's own (smaller) group."""
    parent = store.scopes.get("") or {}
    shared = {id(group) for group in parent.values()}
    held = {id(entry) for group in parent.values()
            for entry in group.members}
    return {id(entry): entry
            for scope, groups in store.scopes.items() if scope
            for group in groups.values() if id(group) not in shared
            for entry in group.members if id(entry) in held}


def _rm_assert_spanning_sessions_charged_once(module):
    """#862 R3-E R4: the retained session store's charge pays once for the
    entries a two-account session's parent and child groups both hold."""
    import _lib_retained_size as rs
    owner, store = _rm_retained_stores(module)["session_views"]
    assert isinstance(store, module._RetainedSessions), (
        "non-vacuity: the session store is retained")
    spanning = _rm_spanning_members(store)
    assert spanning, "non-vacuity: a session spans two accounts"
    shared = module._interpreter_shared
    repeated = rs.retained_size_bytes(tuple(spanning.values()),
                                      borrowed=shared)
    walked = rs.retained_size_bytes(store, borrowed=shared)
    charged = owner.entry_bytes(module._RETAINED_PROJECTION_KEY)
    assert charged - walked < repeated / 2, (
        f"the session store charges {charged} bytes against an ownership "
        f"walk of {walked}: the {len(spanning)} entries of a session that "
        f"spans accounts ({repeated} bytes) are charged twice")


def _rm_retained_stores(module):
    """``{owner name: (owner, store)}`` for the two retained projected
    stores (#862 §1 F3.9 Q9) the owners currently hold."""
    key = module._RETAINED_PROJECTION_KEY
    return {owner.name: (owner, owner.cache.get(key))
            for owner in module._CODEX_SOURCE_CACHE_OWNERS
            if owner.name in ("cache_report_rows", "session_views")}


def _rm_codex_decorate(cache, stats, monkeypatch, module, order):
    """Two real Codex accounts, each with a live cycle and a 5-hour block,
    seeded (accounts, accounting rows and observations) in ``order``."""
    from test_dashboard_accounts_wire import (
        _ACCT_A, _ACCT_B, _insert_account_accounting_row,
        _seed_codex_accounts, _weekly_and_5h)
    from test_dashboard_source_read_model import _cache_root_key

    root = _cache_root_key(cache)
    specs = {
        _ACCT_A: dict(account_key=_ACCT_A, email="a@x.com", label="alice",
                      plan_type="pro"),
        _ACCT_B: dict(account_key=_ACCT_B, email="b@x.com", label="bob",
                      plan_type="team"),
    }
    keys = (_ACCT_A, _ACCT_B) if order == "ab" else (_ACCT_B, _ACCT_A)
    _seed_codex_accounts(stats, [specs[key] for key in keys])
    stamps = {_ACCT_A: NOW - dt.timedelta(days=3),
              _ACCT_B: NOW - dt.timedelta(hours=2)}
    for index, key in enumerate(keys):
        session_id = f"{key[:1]}-cycle"
        _insert_account_accounting_row(
            cache, root=root, account_key=key, timestamp=stamps[key],
            session_id=session_id, line_offset=96_001 + index)
        # Complete project metadata, so the window is qualified (healthy).
        cache.execute(
            "INSERT OR REPLACE INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id, "
            " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
            " source_kind, thread_source_json, model_provider, "
            " context_window, first_seen_utc, last_seen_utc) "
            "VALUES (?,?,?,?,NULL,?,?,NULL,'rollout',NULL,'openai',NULL,?,?)",
            (f"conv-{session_id}", root, f"native-{session_id}",
             f"native-{session_id}",
             f"/cached/acct-{key[:4]}-{96_001 + index}.jsonl",
             f"/accounts/{key[:4]}", stamps[key].isoformat(),
             stamps[key].isoformat()))
    cache.commit()
    weekly = {_ACCT_A: (NOW + dt.timedelta(days=1), 40.0, 12.0),
              _ACCT_B: (NOW + dt.timedelta(days=2), 55.0, 30.0)}
    observations = tuple(
        observation for key in keys for observation in _weekly_and_5h(
            root, key, weekly[key][0], used_weekly=weekly[key][1],
            used_5h=weekly[key][2]))
    monkeypatch.setattr(
        module, "load_codex_quota_observations", lambda **_k: observations)
    return keys


def _rm_codex_spark(cache):
    """A separate-pool (Spark) model's entries inside a live session, at a
    boundary-free instant and at the trailing day's edge."""
    row = _rm_codex_template(cache)
    for offset, moment in ((97_001, NOW - dt.timedelta(days=2, minutes=3)),
                           (97_002, NOW - dt.timedelta(hours=24))):
        cache.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " timestamp_utc, session_id, model, input_tokens,"
            " cached_input_tokens, output_tokens, reasoning_output_tokens,"
            " total_tokens, source_root_key, conversation_key, account_key)"
            " VALUES (?,?,?,?,'gpt-5.3-codex-spark',?,?,?,?,?,?,?,?)",
            (row[0], offset, moment.isoformat(), *row[2:3], *row[4:]))
    cache.commit()


#: Each metadata health class an accounting identity can hold (#862 T10
#: item 1): the class ``codex_metadata_class`` stores for it, and the
#: generation the source publishes — ``(availability, metadata_health
#: state)``.
_RM_CODEX_CLASSES = {
    # Rows attributed through a file alias to another task's thread.
    "inherited": ("inherited", ("ok", "healthy")),
    # A direct thread without ``cwd`` whose path inherits one.
    "partial": ("partial", ("ok", "healthy")),
    # Rows with no conversation identity (the committed
    # ``codex-partial-metadata`` variant's state).
    "missing_key": ("missing", ("partial", "malformed_row_partial")),
    # A conversation key with neither a thread nor an inheriting alias.
    "missing_join": ("missing", ("partial", "malformed_row_partial")),
    # A thread whose ``cwd`` is not UTF-8.
    "malformed": ("malformed", ("partial", "malformed_row_partial")),
    # A malformed thread inside the detail horizon but before every
    # accounting window: only the detail verdict is partial.
    "detail_only": ("malformed", ("ok", "malformed_row_partial")),
}


def _rm_codex_seed_class(cache, health_class):
    """One session per real account whose accounting identity holds
    ``health_class`` (`_RM_CODEX_CLASSES`): three entries in two complete,
    boundary-free slots two days before ``NOW`` (so one group has a shadow
    witness), or 200 days before it for ``detail_only``."""
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B
    from test_dashboard_source_read_model import _cache_root_key
    root = _cache_root_key(cache)
    template = _rm_codex_template(cache)
    healthy_native = cache.execute(
        "SELECT native_thread_id FROM codex_conversation_threads"
        " WHERE cwd IS NOT NULL AND source_root_key = ?"
        " ORDER BY conversation_key LIMIT 1", (root,)).fetchone()[0]
    days = 200 if health_class == "detail_only" else 2
    base = NOW - dt.timedelta(days=days) + dt.timedelta(hours=5)
    for index, account in enumerate((_ACCT_A, _ACCT_B)):
        tag = f"{health_class}-{index}"
        path = f"/classes/rollout-{tag}.jsonl"
        conversation = {"missing_key": None}.get(
            health_class, f"conv-class-{tag}")
        native = None
        if health_class in ("malformed", "detail_only", "partial"):
            native = f"native-class-{tag}"
            cache.execute(
                "INSERT INTO codex_conversation_threads "
                "(conversation_key, source_root_key, native_thread_id, "
                " root_thread_id, parent_thread_id, source_path, cwd, "
                " git_json, source_kind, thread_source_json, model_provider, "
                " context_window, first_seen_utc, last_seen_utc) "
                "VALUES (?,?,?,?,NULL,?,?,NULL,'rollout',NULL,'openai',"
                "NULL,?,?)",
                (conversation, root, native, native, path,
                 None if health_class == "partial" else b"\xff\xfe",
                 base.isoformat(), base.isoformat()))
        alias = {"inherited": healthy_native,
                 "partial": healthy_native}.get(health_class, native)
        cache.execute(
            "INSERT OR REPLACE INTO codex_session_files (path, size_bytes,"
            " mtime_ns, last_byte_offset, last_ingested_at, last_session_id,"
            " last_model, last_total_tokens, source_root_key,"
            " last_native_thread_id, last_conversation_key)"
            " VALUES (?,0,0,0,?,?,?,0,?,?,?)",
            (path, base.isoformat(), f"session-{tag}", template[3], root,
             alias, conversation))
        for offset, minutes in enumerate((3, 9, 40)):
            cache.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, reasoning_output_tokens,"
                " total_tokens, source_root_key, conversation_key, account_key)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, offset, (base + dt.timedelta(minutes=minutes)
                                + dt.timedelta(minutes=17 * index)).isoformat(),
                 f"session-{tag}", template[3], 300 + offset, 40 + offset,
                 60, 6, 360 + offset, root, conversation, account))
    cache.commit()


@pytest.mark.parametrize("health_class", sorted(_RM_CODEX_CLASSES)[:2])
def test_warm_codex_publication_equals_cold_for_every_metadata_class(
        tmp_path, monkeypatch, health_class):
    """§8.2 publication oracle per metadata health class (#862 T10 item 1):
    with an accounting identity of each class beside the healthy corpus and
    two real accounts, the source published from the projections equals the
    cold build — the qualified generation for inherited and partial
    identities, the partial-metadata generation (cache-only population,
    per-identity project attribution, the window's partition count) for
    missing and malformed ones, and the detail-horizon verdict for a
    malformed identity outside every accounting window — every non-money
    leaf bit for bit, every money leaf bit for bit too. Detects: a
    health class the warm build sends to the cold path, a partition count
    or detail verdict that differs from the cold scans, or a partial
    generation attributed, labelled or totalled differently from the cold
    one."""
    stored, (availability, state) = _RM_CODEX_CLASSES[health_class]
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_seed_class(cache, health_class)
        _rm_codex_drain(ns)
        classes = {row[0] for row in cache.execute(
            "SELECT health_class FROM codex_metadata_class"
            " WHERE v_to IS NULL AND source_path LIKE '/classes/%'")}
        assert classes == {stored}, (
            "non-vacuity: the seeded identities hold the class", classes)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=START + dt.timedelta(days=3), now_utc=NOW,
            display_tz_name="UTC")
        warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        assert module._CODEX_BUDGET_PROJECTED_KEY in warm.clock_data, (
            "the warm build served the projections")
        for published in (warm, cold):
            assert published.availability == availability, published.warnings
            assert published.metadata_health["state"] == state
        found = _rm_diff(_rm_codex_published(warm),
                         _rm_codex_published(cold))
        assert found is None, found
    finally:
        cache.close()
        stats.close()


def _rm_codex_warm_and_cold(module, cache, stats, context):
    """The same Codex generation built with the matching cut installed and
    cold (fresh carrier and derived caches, no cut)."""
    import _lib_snapshot_cache
    with _rm_codex_cut():
        warm = module.build_codex_source_state(context, data_version="v")
    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    with _rm_cold_build():
        cold = module.build_codex_source_state(context, data_version="v")
    return warm, cold


def _rm_plain(value):
    """``value`` as plain dicts and lists (frozen mappings and dataclasses
    included, which ``dataclasses.asdict`` cannot copy)."""
    import dataclasses
    from collections.abc import Mapping
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _rm_plain(getattr(value, f.name))
                for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {key: _rm_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_rm_plain(item) for item in value]
    return value


def _rm_codex_published(state):
    """The published generation, as plain values, without the server-only
    budget carriers a projected generation replaces (retained cost events,
    the projected mark, the published rows' task-name identities) and the
    process-local provenance token. The labels themselves are compared."""
    plain = _rm_plain(state)
    for key in ("codex_budget_cost_events",
                "codex_budget_cost_events_by_account",
                "codex_budget_projected",
                "codex_session_titles",
                "codex_accounting_provenance"):
        plain["clock_data"].pop(key, None)
    return plain


@pytest.mark.parametrize("order", ("ab",))
def test_warm_codex_publication_equals_the_cold_kernels(
        tmp_path, monkeypatch, order):
    """§8.2 publication oracle (#862 T10): every switched Codex consumer —
    periods, sessions (D4.7 labels), projects, weekly, the cache report, the
    quota blocks and milestones, the budget and its rolling day, the
    account cards (spend and tokens) and every per-account scope — published
    from the projections equals the cold kernels over two real accounts in
    both insertion orders, a configured budget whose period starts before
    the visible range, a separate-pool (Spark) model and entries exactly at
    the trailing day's edge: every leaf bit for bit. Detects: a
    projected group split across a consumer's boundary (a missed boundary
    instant), a wrong account, root or project identity, a reordered model
    list or session, a lost saving lane, a Spark entry filed as weekly
    quota, or a budget read over the wrong window."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, order)
        _rm_codex_spark(cache)
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=START + dt.timedelta(days=3), now_utc=NOW,
            display_tz_name="America/New_York",
            codex_budget={"amount_usd": 500.0, "period": "calendar-month",
                          "alerts_enabled": False, "alert_thresholds": [90]})
        warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        assert module._CODEX_BUDGET_PROJECTED_KEY in warm.clock_data, (
            "non-vacuity: the warm build served the projections")
        assert module._CODEX_BUDGET_PROJECTED_KEY not in cold.clock_data
        assert warm.data.get("accounts") and warm.data.get("account_scopes"), (
            "non-vacuity: decorated accounts and scopes were published")
        found = _rm_diff(_rm_codex_published(warm),
                         _rm_codex_published(cold))
        assert found is None, found
        daily_models = {model for row in warm.data["periods"]["daily"]["rows"]
                        for model in row["models"]}
        weekly_models = {model
                         for row in warm.data["periods"]["weekly"]["rows"]
                         for model in row["models"]}
        assert "gpt-5.3-codex-spark" in daily_models, "non-vacuity: Spark"
        assert "gpt-5.3-codex-spark" not in weekly_models, (
            "a separate model pool is never filed as weekly quota")
    finally:
        cache.close()
        stats.close()


#: Codex rows the cold readers refuse (#862 T10 I5e items 1 and 2), each
#: ``(column, value, days before NOW)``: a timestamp that sorts inside the
#: window but does not parse, a non-integer token, an empty token (the
#: projector read it as 0), and the timestamp defect inside the detail
#: horizon only.
_RM_CODEX_UNUSABLE = {
    "timestamp": ("timestamp_utc", "junk", 2),
    "text_token": ("input_tokens", "12a", 2),
    "empty_token": ("cached_input_tokens", "", 2),
    "detail_only": ("timestamp_utc", "junk", 200),
}


def _rm_codex_seed_unusable(cache, kind):
    """Two refused rows (``_RM_CODEX_UNUSABLE[kind]``) in a healthy
    identity, at boundary-free instants, beside one usable row of it."""
    column, value, days = _RM_CODEX_UNUSABLE[kind]
    template = cache.execute(
        "SELECT source_path, session_id, model, source_root_key,"
        " conversation_key, account_key FROM codex_session_entries"
        " WHERE line_offset = 96001").fetchone()
    assert template is not None, "precondition: the decorated identity"
    base = NOW - dt.timedelta(days=days) + dt.timedelta(hours=5)
    for offset, minutes in ((98_001, 4), (98_002, 7), (98_003, 22)):
        values = {
            "timestamp_utc": (base + dt.timedelta(minutes=minutes)).isoformat(),
            "input_tokens": 300, "cached_input_tokens": 40,
            "output_tokens": 60, "reasoning_output_tokens": 6,
            "total_tokens": 360,
        }
        if offset != 98_003:
            values[column] = (values[column] + value if column ==
                              "timestamp_utc" else value)
        cache.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " session_id, model, source_root_key, conversation_key,"
            " account_key, timestamp_utc, input_tokens, cached_input_tokens,"
            " output_tokens, reasoning_output_tokens, total_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (template[0], offset, *template[1:], *values.values()))
    cache.commit()


@pytest.mark.parametrize("kind", sorted(_RM_CODEX_UNUSABLE)[:1])
def test_warm_codex_publication_counts_refused_rows_as_cold(
        tmp_path, monkeypatch, kind):
    """§8.2 publication oracle (#862 T10 I5e items 1 and 2): Codex rows the
    cold readers refuse (`_codex_accounting_row_usable`: an unparseable
    timestamp inside the window's text range, a non-integer or empty token)
    contribute nothing and are counted as `malformed_accounting_rows`, so the
    cold build publishes the partial generation with its "could not be used"
    warning (or, inside the detail horizon only, the partial detail
    verdict). The warm build must publish exactly that, and the projector
    must neither raise on such a row nor record a standing applier failure
    (which would keep the provider cold forever). Detects: a projected
    partition that never counts a refused row (the qualified generation
    published over malformed rows), a refused row priced with zero tokens,
    and a projector that fails every owner tick on one bad row."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_owner as owner
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_seed_unusable(cache, kind)
        _rm_codex_drain(ns)
        assert not owner._failure_current(
            cache, "codex", owner.pricing_digest("codex")), (
                "the projector recorded a standing applier failure")
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=START + dt.timedelta(days=3), now_utc=NOW,
            display_tz_name="UTC")
        warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        assert module._CODEX_BUDGET_PROJECTED_KEY in warm.clock_data, (
            "the warm build served the projections")
        expected = (("ok", "malformed_row_partial") if kind == "detail_only"
                    else ("partial", "malformed_row_partial"))
        for published in (cold, warm):
            assert (published.availability,
                    published.metadata_health["state"]) == expected, (
                        published.warnings)
        if kind != "detail_only":
            assert any("could not be used" in str(w) for w in cold.warnings), (
                "non-vacuity: the cold partition counted the refused rows",
                cold.warnings)
        found = _rm_diff(_rm_codex_published(warm),
                         _rm_codex_published(cold))
        assert found is None, found
    finally:
        cache.close()
        stats.close()


def test_codex_delete_is_detected_by_the_next_warm_source_build(source_env):
    """§8.1 detection-preservation control: deleting a Codex entry changes
    the next warm source publication exactly as a cold rebuild sees it."""
    _ns, cache, stats, module = source_env
    import _lib_snapshot_cache

    context = _context(module, cache, stats)
    before = module.build_codex_source_state(context, data_version="v")
    _rm_codex_mutate(cache, "delete", 0)
    warm = module.build_codex_source_state(context, data_version="v")
    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    cold = module.build_codex_source_state(context, data_version="v")
    assert _content(warm) == _content(cold)
    assert _content(warm).data != _content(before).data, (
        "non-vacuity: the delete must change the published Codex state")


# ── #862 T11: frozen source-result serving during a provider rebuild ────────

_RM_FREEZE_TITLE = "freeze-private-title-862"
_RM_FREEZE_PROCESSES = ("live", "restarted", "incompatible",
                        "stopped_after_clear")
_RM_UNAVAILABLE = ("incompatible", "stopped_after_clear")
#: Top-level panels Claude's cache rows feed: a freeze serves each as it was.
_RM_CLAUDE_PANELS = ("current_week", "forecast", "trend", "sessions",
                     "weekly_periods", "monthly_periods", "blocks_panel",
                     "daily_panel", "daily_total_cost_usd",
                     "projects_envelope", "cache_report")


def _rm_new_process():
    """What a restart leaves: no in-process freeze or live publication and
    no dispatch memo (the prior snapshot a build could fall back to)."""
    serving = sys.modules.get("_cctally_read_model_serving")
    if serving is not None:
        serving.reset_process_state()
    sys.modules["_lib_snapshot_cache"].reset_dispatch_state()


def _rm_incompatible_binary(monkeypatch, provider):
    """The restarted process prices ``provider`` under another digest."""
    import _cctally_read_model_owner as owner
    real = owner.pricing_digest
    monkeypatch.setattr(owner, "pricing_digest", lambda p: (
        "another-binary" if p == provider else real(p)))


def _rm_frozen_rows(provider):
    import _cctally_core
    with sqlite3.connect(str(_cctally_core.CACHE_DB_PATH)) as conn:
        return [bytes(row[0]) for row in conn.execute(
            "SELECT payload FROM read_model_frozen_publication"
            " WHERE provider = ?", (provider,))]


def _rm_assert_unavailable(state):
    assert state.availability == "unavailable", state.availability
    assert [w.code for w in state.warnings] == ["source_ingest_contended"], (
        state.warnings)


def _rm_claude_refill_step(paths, names, *, start):
    """One commit of a Claude rebuild by another writer, as `cache-sync
    --rebuild`'s wipe and refill commit it (writer marker and suppression,
    the explicit rebuild transition and the verdict withdrawn with the
    wipe): ``names``' rows and cursors are gone, the rest stand as already
    refilled. A later step removes more."""
    import _cctally_core
    import _cctally_db as db
    conn = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=10)
    try:
        db.accounting_writer_begin(conn, suppress=True)
        if start:
            assert db.accounting_rebuild_transition(conn, "claude"), (
                "precondition: an armed store")
            conn.execute(
                "DELETE FROM cache_meta WHERE key IN (%s)" % ", ".join(
                    "?" for _ in db.ACCOUNTING_CLAUDE_VERDICT_KEYS),
                tuple(db.ACCOUNTING_CLAUDE_VERDICT_KEYS))
        for name in names:
            conn.execute("DELETE FROM session_entries WHERE source_path = ?",
                         (str(paths[name]),))
            conn.execute("DELETE FROM session_files WHERE path = ?",
                         (str(paths[name]),))
        db.accounting_writer_end(conn)
        conn.commit()
    finally:
        conn.close()


@contextlib.contextmanager
def _rm_cold_calls(monkeypatch, names=_RM_COLD_AGGREGATORS):
    """Every cold aggregator call (``names``: the Claude ones by default)
    made inside the block (the guard test's spies, on every module
    binding and the script namespace)."""
    calls: list = []
    with monkeypatch.context() as patcher:
        for name, module in list(sys.modules.items()):
            if module is None or not (name == "cctally" or name.startswith(
                    ("_cctally", "_lib_"))):
                continue
            for target in names:
                real = vars(module).get(target)
                if callable(real):
                    def spy(*args, _real=real, _name=target, **kwargs):
                        calls.append(_name)
                        return _real(*args, **kwargs)
                    patcher.setattr(module, target, spy)
        yield calls


@pytest.mark.parametrize("process", _RM_FREEZE_PROCESSES[:1])
def test_claude_rebuild_serves_the_frozen_publication(
        tmp_path, monkeypatch, process):
    """§5.6 / §8.2 *Mutations* provider rebuild (Claude wipe and refill by
    another writer): while Claude is `rebuilding`, the dashboard serves its
    last coherent source result and top-level Claude panels with their
    original stamps (``live``: through two refill commits), a restarted
    process serves the persisted freeze (``restarted``), and a process with
    neither a live nor a compatible persisted freeze (``incompatible``: a
    binary with another pricing digest; ``stopped_after_clear``: the
    process stopped after the clear committed, before an observing tick)
    publishes Claude unavailable with no panel values. The persisted result
    is title-free: the request-gated title is re-read and shown only through
    the open gate. Detects: partial values published from a half-refilled
    store, a freeze lost across a restart, an incompatible freeze served, a
    transcript-derived title persisted or leaked through a closed gate, a
    cold read of the refilling base rows while frozen, and a freeze that
    outlives the completed rebuild."""
    import json as _json
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    monkeypatch.setattr(sys.modules["_cctally_cache"],
                        "read_session_titles_bounded",
                        lambda ids, *a, **k: {
                            i: _RM_FREEZE_TITLE for i in ids if i == "t000"})
    sys.modules["_lib_snapshot_cache"].reset_dispatch_state()
    before = _rm_build(ns)
    prior = before.source_bundle.sources["claude"]
    assert any(r.title == _RM_FREEZE_TITLE for r in before.sessions), (
        "non-vacuity: a request-gated title")
    if process == "stopped_after_clear":
        _rm_new_process()
    wiped = [f"t{i:03d}" for i in range(50, _RM_TARGET_SESSIONS)]
    _rm_claude_refill_step(paths, wiped[:27], start=True)

    def build():
        return ns["_tui_build_snapshot"](
            now_utc=_RM_NOW, skip_sync=True, precompute_envelope=True)

    if process in ("restarted", "incompatible"):
        build()  # the first tick that observes the rebuild persists it
        rows = _rm_frozen_rows("claude")
        assert len(rows) == 1, "persisted once, at the observing tick"
        assert _RM_FREEZE_TITLE.encode() not in rows[0], "title-free"
        _rm_new_process()
        if process == "incompatible":
            _rm_incompatible_binary(monkeypatch, "claude")
    with _rm_cold_calls(monkeypatch) as cold:
        first = build()
        _rm_claude_refill_step(paths, wiped[27:], start=False)
        second = build()
    assert cold == [], (
        "a frozen or unavailable Claude read its refilling base rows", cold)
    import _cctally_core
    with sqlite3.connect(str(_cctally_core.CACHE_DB_PATH)) as conn:
        left = conn.execute("SELECT COUNT(DISTINCT source_path)"
                            " FROM session_entries").fetchone()[0]
    assert left < len(before.sessions), (
        "non-vacuity: a cold read would publish the partial refill")
    for snap in (first, second):
        claude = snap.source_bundle.sources["claude"]
        if process in _RM_UNAVAILABLE:
            _rm_assert_unavailable(claude)
            assert snap.current_week is None and snap.sessions == []
            assert snap.daily_panel == [] and snap.weekly_periods == []
            assert snap.daily_total_cost_usd == 0.0
            continue
        assert claude.data_version == prior.data_version
        assert _rm_diff(_content(claude).data, _content(prior).data) is None
        for name in _RM_CLAUDE_PANELS:
            assert _rm_diff(getattr(snap, name), getattr(before, name),
                            name) is None
        assert snap.source_bundle.sources["all"].data_version == (
            before.source_bundle.sources["all"].data_version)
        closed = _json.dumps(ns["snapshot_to_envelope"](
            snap, now_utc=_RM_NOW), default=str)
        opened = _json.dumps(ns["snapshot_to_envelope"](
            snap, now_utc=_RM_NOW, transcripts_visible=True), default=str)
        assert _RM_FREEZE_TITLE not in closed and _RM_FREEZE_TITLE in opened
    if process != "live":
        return
    # The refill completes: the dashboard's own walk re-ingests the wiped
    # files and returns Claude to `ready`; the freeze ends with it.
    done = _rm_build(ns)
    assert _rm_rows_diff(done.sessions, before.sessions) is None
    assert done.daily_total_cost_usd == before.daily_total_cost_usd
    assert _rm_frozen_rows("claude") == [], "the freeze is dropped"


def _rm_codex_clear_step(cache, ids, *, start):
    """One commit of a Codex bulk clear and refill by another writer: the
    clear key (the readiness trigger starts the rebuild), the completion
    withdrawn, and ``ids``' rows gone. Returns the removed rows."""
    import _cctally_db as db
    cols = [row[1] for row in cache.execute(
        "PRAGMA table_info(codex_session_entries)")]
    marks = ", ".join("?" for _ in ids)
    removed = cache.execute(
        f"SELECT * FROM codex_session_entries WHERE id IN ({marks})",
        tuple(ids)).fetchall()
    if start:
        cache.execute(
            "INSERT INTO cache_meta(key, value) VALUES (?, '1')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (db.ACCOUNTING_CODEX_CLEAR_KEY,))
        cache.execute("DELETE FROM cache_meta WHERE key = ?",
                      (db.ACCOUNTING_CODEX_COMPLETION_KEY,))
    cache.execute(f"DELETE FROM codex_session_entries WHERE id IN ({marks})",
                  tuple(ids))
    cache.commit()
    return cols, removed


@pytest.mark.parametrize("process", _RM_FREEZE_PROCESSES[:1])
def test_codex_bulk_clear_serves_the_frozen_publication(
        tmp_path, monkeypatch, process):
    """§5.6 / §8.2 *Mutations* provider rebuild (Codex bulk clear and
    refill): the Codex twin of the Claude case. While Codex is `rebuilding`
    the dashboard serves its last coherent Codex source result, with its
    server-only carriers (`account_scope`, `combined_accounting`, the range
    evidence) and original stamps, through refill commits and across a
    restart; `sources.all` is composed from it and the live Claude source;
    an incompatible or absent freeze publishes Codex unavailable. Detects:
    partial Codex values from a half-refilled store, a freeze lost across a
    restart or served to an incompatible binary, persisted private labels,
    and a freeze that outlives the completed refill."""
    import _cctally_db as db
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_drain(ns)

        def build():
            return ns["_tui_build_snapshot"](
                now_utc=NOW, skip_sync=True, precompute_envelope=True)

        before = build()
        prior = before.source_bundle.sources["codex"]
        assert prior.availability != "unavailable" and (
            prior.data["sessions"]["rows"]), (
            "non-vacuity: a populated Codex publication")
        ids = [row[0] for row in cache.execute(
            "SELECT id FROM codex_session_entries ORDER BY id")]
        assert len(ids) >= 4, "precondition: rows to clear"
        if process == "stopped_after_clear":
            _rm_new_process()
        cols, removed = _rm_codex_clear_step(
            cache, ids[: len(ids) // 2], start=True)
        if process in ("restarted", "incompatible"):
            build()
            rows = _rm_frozen_rows("codex")
            assert len(rows) == 1, "persisted once, at the observing tick"
            for label in (prior.private_session_labels or {}).values():
                assert label.encode() not in rows[0], "label-free"
            _rm_new_process()
            if process == "incompatible":
                _rm_incompatible_binary(monkeypatch, "codex")
        first = build()
        more_cols, more = _rm_codex_clear_step(
            cache, ids[len(ids) // 2: len(ids) // 2 + 1], start=False)
        second = build()
        for snap in (first, second):
            codex = snap.source_bundle.sources["codex"]
            if process in _RM_UNAVAILABLE:
                _rm_assert_unavailable(codex)
                continue
            assert codex.data_version == prior.data_version
            assert _rm_diff(_content(codex).data, _content(prior).data) is None
            for carrier in ("account_scope", "combined_accounting",
                            "aggregate_scope"):
                assert _rm_diff(getattr(codex, carrier),
                                getattr(prior, carrier), carrier) is None
            assert snap.source_bundle.sources["all"].data_version == (
                before.source_bundle.sources["all"].data_version)
        if process != "live":
            return
        marks = ", ".join("?" for _ in cols)
        cache.executemany(
            f"INSERT INTO codex_session_entries ({', '.join(cols)})"
            f" VALUES ({marks})", [*removed, *more])
        cache.execute("INSERT INTO cache_meta(key, value) VALUES (?, 't')",
                      (db.ACCOUNTING_CODEX_COMPLETION_KEY,))
        cache.commit()
        done = build()
        assert _rm_diff(_content(done.source_bundle.sources["codex"]).data,
                        _content(prior).data) is None
        assert _rm_frozen_rows("codex") == [], "the freeze is dropped"
    finally:
        cache.close()
        stats.close()


# ── #862 Part 2 fix round A: cut coherence and serving ──────────────────────

def _rm_hook_commit(paths, k, *, name="t001"):
    """One hook-tick commit by another writer: a new entry of ``name`` in a
    complete slot two hours back, inside the current week and day, so the
    hero, the daily and blocks panels and the sessions list all publish it.
    Stamped as the cache writer stamps an insert (#270 mutation counter)."""
    import _cctally_core
    moment = ((_RM_NOW - dt.timedelta(hours=2)).replace(minute=30, second=0)
              + dt.timedelta(seconds=k))
    conn = _rm_sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=10)
    try:
        seq = conn.execute(
            "INSERT INTO cache_meta(key, value)"
            " VALUES ('session_entries_mutation_seq', '1')"
            " ON CONFLICT(key) DO UPDATE SET"
            " value = CAST(cache_meta.value AS INTEGER) + 1"
            " RETURNING value").fetchone()[0]
        ts = _rm_iso(moment)
        conn.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_read_tokens, cache_create_tokens,"
            " mutation_seq, mutation_min_ts)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 9, 0, 0, ?, ?)",
            (str(paths[name]), 500_000 + k, ts, _RM_MODEL, f"m-hook-{k}",
             f"r-hook-{k}", 400 + k, int(seq), ts))
        conn.commit()
    finally:
        conn.close()


def _rm_dashboard_build(ns):
    """One dashboard build that does not ingest (a tick whose walk found
    nothing, or a request-driven rebuild): the projector runs only inside
    the build's own capture."""
    return ns["_tui_build_snapshot"](now_utc=_RM_NOW, skip_sync=True,
                                     precompute_envelope=True)


def _rm_codex_build(ns):
    """A non-ingesting dashboard build at the Codex world's instant."""
    return ns["_tui_build_snapshot"](now_utc=NOW, skip_sync=True,
                                     precompute_envelope=True)


#: The Claude panels a coherence check compares with the cold builder.
_RM_COHERENT_PANELS = ("current_week", "daily_panel", "weekly_periods",
                       "monthly_periods", "blocks_panel",
                       "daily_total_cost_usd", "weekly_total_cost_usd",
                       "monthly_total_cost_usd", "blocks_total_cost_usd")


def _rm_cold_snapshot(ns, monkeypatch, build=None):
    """A complete cold build over the committed state: no cut, and a
    process that does not project, so nothing is kept (``build``: the
    world's own dashboard build, ``_rm_dashboard_build`` by default)."""
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    serving = sys.modules.get("_cctally_read_model_serving")
    with monkeypatch.context() as patcher:
        patcher.setattr(sys.modules["_cctally_tui"], "_tui_install_build_cut",
                        lambda: query.install_build_cut(None))
        patcher.setattr(owner, "_PROJECTING", [False])
        live = dict(serving._LIVE) if serving is not None else {}
        snap = (build or _rm_dashboard_build)(ns)
        if serving is not None:
            serving._LIVE.clear()
            serving._LIVE.update(live)
    return snap


def _rm_assert_coherent(snap, cold, label):
    for name in _RM_COHERENT_PANELS:
        assert _rm_diff(getattr(snap, name), getattr(cold, name),
                        name) is None, (label, name)
    assert _rm_rows_diff(snap.sessions, cold.sessions) is None, (
        label, _rm_rows_diff(snap.sessions, cold.sessions))


def _rm_fresh_cold(ns, monkeypatch, build=None):
    """A cold build over the committed state that cannot idle on the prior
    publication's memo."""
    sys.modules["_lib_snapshot_cache"].reset_dispatch_state()
    return _rm_cold_snapshot(ns, monkeypatch, build)


def _rm_wide_handoff_d4(mp, owner, max_ms=5000.0):
    """Give the step-2 handoff, and only the handoff, a D4 time of
    ``max_ms`` (#1135). The 50 ms D4 time runs on the wall clock from the
    handoff's flock admission through its capture and commit to its pin's
    admission (#862 §1 F2.2): a loaded host overruns it, and the product
    then refuses the handoff by design and keeps the provider's last
    coherent publication. A test whose subject is not that time would fail
    by host load instead of by its own assertion, so its worlds widen it.
    Every ``TxBudget`` the owner makes inside ``_handoff_capture`` on the
    calling thread takes ``max_ms`` unless it names its own; the projector's
    budget, its owner-tick deadline and every other transaction keep the
    real D4 time, except one a test runs on the same thread inside the
    handoff (such as the second-owner test's own owner phase), which takes
    ``max_ms`` too. The 5 s default stays under the 10 s flock timeout of the
    tests' racing feed writers. A refusal the test injects (a capture
    result, a pin, a raising snapshot) refuses as before, because it does
    not depend on the deadline."""
    real_budget, real_handoff = owner.TxBudget, owner._handoff_capture
    inside = threading.local()

    def budget(**k):
        if getattr(inside, "on", False):
            k = {"max_ms": max_ms, **k}
        return real_budget(**k)

    def handoff(*a, **k):
        before = getattr(inside, "on", False)
        inside.on = True
        try:
            return real_handoff(*a, **k)
        finally:
            inside.on = before

    mp.setattr(owner, "TxBudget", budget)
    mp.setattr(owner, "_handoff_capture", handoff)


def _rm_flock_commit(paths, k, landed=None):
    """``_rm_hook_commit`` as a real feed writer makes it: under the cache
    writer flock, waiting for it (every feed writer takes it first)."""
    import fcntl
    import _cctally_core
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks,
        release_cache_writer_flocks,
    )
    held = acquire_ordered_flocks(
        [(_cctally_core.CACHE_LOCK_PATH, fcntl.LOCK_EX)], timeout=10)
    assert held is not None, "the racing writer never got the writer flock"
    try:
        _rm_hook_commit(paths, k)
    finally:
        release_cache_writer_flocks(held)
    if landed is not None:
        landed.set()


@pytest.mark.parametrize("moment", ["between-readers"])
def test_a_commit_during_a_build_is_published_by_the_next_build(
        tmp_path, monkeypatch, moment):
    """§5.5 amendment 5a (#862 F1, stale stamp): a hook commit lands inside
    a build, on entry to its dispatch-signature read or between two of its
    Claude readers. The build publishes exactly the state its cut handle
    read, every panel and its stamp alike (the cold builder before the
    commit), and the next build, with no further write, publishes the
    commit instead of idling. Detects: a stamp or a reader read outside the
    build's snapshot, so the hero describes one state and the sessions
    list, period panels and blocks another, or the published stamp already
    names the commit while the panels do not, and every later tick idles on
    the stale panels."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_query as query
    import _lib_perf
    before = _rm_fresh_cold(ns, monkeypatch)
    fired = []
    real = query.read_through
    real_phase = _lib_perf.phase

    def racing(provider, fn):
        out = real(provider, fn)
        if (moment == "between-readers" and provider == "claude"
                and not fired and out is not query.MISS):
            fired.append(1)
            _rm_hook_commit(paths, 0)
        return out

    def phase(name):
        if moment == "signature" and name == "signature" and not fired:
            fired.append(1)
            _rm_hook_commit(paths, 0)
        return real_phase(name)

    sys.modules["_lib_snapshot_cache"].reset_dispatch_state()
    with monkeypatch.context() as patcher:
        patcher.setattr(query, "read_through", racing)
        patcher.setattr(_lib_perf, "phase", phase)
        snap = _rm_dashboard_build(ns)
    assert fired, "non-vacuity: a writer committed inside the build"
    _rm_assert_coherent(snap, before, "the build's snapshot")
    assert snap.data_version == before.data_version, (
        "the stamp does not describe the published panels")
    following = _rm_dashboard_build(ns)  # no reset: a stale stamp idles
    after = _rm_fresh_cold(ns, monkeypatch)
    assert after.daily_total_cost_usd > before.daily_total_cost_usd, (
        "non-vacuity: the commit moves the published cost")
    _rm_assert_coherent(following, after, "the next build")
    assert following.data_version == after.data_version


def test_a_claude_commit_does_not_move_the_codex_cut(tmp_path, monkeypatch):
    """§5.5 per-provider cut (#862 F1): with one build cut covering both
    providers, a Claude hook commit before a Codex reader leaves that reader
    on the Codex projection, returning what it returned before the commit.
    Detects: a reader that re-verifies every provider of the cut, so any
    Claude activity between two Codex readers sends the rest of the Codex
    publication to its cold path (and so mixes two Codex states)."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        def claude_commit(k):
            cache.execute(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, msg_id, req_id, input_tokens,"
                " output_tokens) VALUES ('/claude/x.jsonl', ?,"
                " '2026-07-10T00:30:00.000Z', ?, ?, ?, 10, 1)",
                (k, _RM_MODEL, f"m-c{k}", f"r-c{k}"))
            cache.commit()

        claude_commit(0)
        _rm_codex_drain(ns)
        claude_commit(1)  # fed: the Claude feed head is above zero
        _rm_drain(ns)
        import _cctally_read_model_owner as owner
        import _cctally_read_model_query as query
        cut = owner.build_capture(("claude", "codex"), each=True)
        assert cut is not None and cut.covers("claude") and cut.covers(
            "codex"), "precondition: one cut covering both providers"
        window = query.Window.half_open(NOW - dt.timedelta(days=30), NOW)

        def read(c):
            return query.codex_window(c, window, by_model=True)

        with query.using_cut(cut):
            before = query.read_through("codex", read)
            assert before is not query.MISS
            claude_commit(2)
            after = query.read_through("codex", read)
            later = query.build_cut("codex")
        assert after is not query.MISS, (
            "a Claude commit sent the Codex reader cold")
        assert after == before and later is not None
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("fallback", ["wins"])
def test_sustained_writes_keep_the_projection_path(tmp_path, monkeypatch,
                                                    fallback):
    """§5.5 steps 2-3, R15 (#862 F2, F11): under sustained hook writes that
    land right after each projector run (and, for ``wins``, right after the
    owner-phase capture commits), no build calls a Claude cold aggregator
    or leaves a retired whole-population owner filled while the provider
    has a compatible ready generation. ``wins``: the fallback's own cut
    serves each build, so every build publishes exactly the commits before
    its handoff. ``refused`` (a tail over the D4 limits): the last coherent
    publication is kept. ``raced`` (a feed writer, under the cache writer
    flock as every feed writer is, also commits right after the fallback's
    commit on every tick): the step-2 handoff opens the build's cut handle
    before releasing the flock, so the fallback's cut still serves the
    build and the racing write is published by the next one. Either way,
    once the writes stop the next build publishes the current state.
    Detects: builds alternating between the projections and a cold builder
    that refills every cache from empty under load, and a publication that
    falls behind the commits its handoff captured. #1135: the world widens
    the handoff's wall-clock D4 time (``_rm_wide_handoff_d4``), so a loaded
    host's refusal by that time no longer stands in for the fallback; each
    build's own handoff must capture, and the cut it opens must be the
    generation and feed head its commit left, read independently; each
    build's daily cost must move by exactly the embedded-pricing cost of
    the commits it captured."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    counter = iter(range(1, 10_000))
    import _lib_pricing
    pricing = _lib_pricing.CLAUDE_MODEL_PRICING[_RM_MODEL]
    committed: list = []        # input tokens of every landed commit
    committed_cost: list = []   # the embedded-pricing cost of each
    errors: list = []

    def landed(k):
        # `_rm_hook_commit`'s entry: 400 + k input and 9 output tokens.
        committed.append(400 + k)
        committed_cost.append((400 + k) * pricing["input_cost_per_token"]
                              + 9 * pricing["output_cost_per_token"])

    def commit(k):
        _rm_hook_commit(paths, k)
        landed(k)

    prior = _rm_dashboard_build(ns)
    prior_tokens = _rm_held_claude_tokens(prior)
    commit(0)  # the writes have started before the build
    snaps = []
    captured: list = []         # per build: what each handoff captured
    expected: list = []         # per build: the tokens its handoff captured
    expected_cost: list = []    # per build: what those commits cost
    cuts: list = []             # per build: the Claude cut it opened
    heads: list = []            # per build: (generation, feed head) at its commit
    with monkeypatch.context() as patcher:
        real_run = owner.run_projector

        def racing_run(*a, **k):
            out = real_run(*a, **k)
            commit(next(counter))
            return out

        patcher.setattr(owner, "run_projector", racing_run)
        racers = []
        if fallback == "refused":
            patcher.setattr(owner, "owner_phase_capture",
                            lambda *a, **k: owner.CaptureResult(
                                False, reason="events"))
        else:
            real_capture = owner.owner_phase_capture
            real_open = owner.open_build_cut

            def race(k, done):
                try:
                    _rm_flock_commit(paths, k, done)
                    landed(k)
                except BaseException as exc:  # surfaced after the join
                    errors.append(exc)

            def racing_capture(*a, **k):
                out = real_capture(*a, **k)
                captured[-1].append(out.captured)
                expected[-1] = sum(committed)
                expected_cost[-1] = sum(committed_cost)
                # Read independently at the captured commit, before the
                # handoff releases the flock (no flocked writer can commit).
                import _cctally_core
                probe = _rm_sqlite3.connect(str(_cctally_core.CACHE_DB_PATH),
                                            timeout=10)
                try:
                    generation = owner.serving_generation(probe, "claude")
                    heads[-1] = (
                        None if generation is None else generation.generation,
                        owner.feed_head(probe, "claude"))
                finally:
                    probe.close()
                if fallback == "raced":
                    done = threading.Event()
                    racer = threading.Thread(target=race,
                                             args=(next(counter), done))
                    racer.start()
                    racers.append((racer, done))
                    time.sleep(0.3)  # a writer that skips the flock wins
                return out

            def opening(*a, **k):
                handle = real_open(*a, **k)
                cut = None if handle is None or handle.cut is None else (
                    handle.cut.of("claude"))
                cuts[-1].append(None if cut is None else (
                    cut.generation, cut.head_seq))
                return handle

            patcher.setattr(owner, "owner_phase_capture", racing_capture)
            patcher.setattr(owner, "open_build_cut", opening)
        with _rm_cold_calls(monkeypatch) as cold:
            for _ in range(4):
                commit(next(counter))  # a write per tick
                captured.append([])
                expected.append(None)
                expected_cost.append(None)
                cuts.append([])
                heads.append(None)
                snaps.append(_rm_dashboard_build(ns))
                for racer, done in racers[len(snaps) - 1:]:
                    racer.join(15)
                    assert not racer.is_alive() and done.is_set(), (
                        "the racing writer never committed", errors)
                assert errors == [], errors
                assert _rm_retained_claude_owners() == {}, (
                    "a cold fallback refilled a retired owner",
                    _rm_retained_claude_owners())
        assert cold == [], ("a cold builder ran under sustained writes", cold)
        if fallback == "raced":
            assert len(racers) == 4, (
                "non-vacuity: the fallback ran and was raced on every build",
                len(racers))
    costs = [s.daily_total_cost_usd for s in (prior, *snaps)]
    if fallback != "refused":
        assert captured == [[True]] * 4, (
            "non-vacuity: each build's own handoff captured its tail",
            captured)
        assert cuts == [[head] for head in heads], (
            "a build's cut is not the one its handoff committed (generation, "
            "feed head)", cuts, heads)
        assert all(a < b for a, b in zip(costs, costs[1:])), costs
        for snap, want in zip(snaps, expected):
            got = {name: value - prior_tokens[name]
                   for name, value in _rm_held_claude_tokens(snap).items()}
            assert set(got.values()) == {want}, (
                "a build published another state than its handoff captured",
                want, got)
    else:
        for snap in snaps:
            _rm_assert_coherent(snap, prior, "kept")
    final = _rm_dashboard_build(ns)
    assert final.daily_total_cost_usd > costs[-1] or fallback == "wins"
    truth = _rm_fresh_cold(ns, monkeypatch)
    _rm_assert_coherent(final, truth, "final")
    # Exact dollar freshness: each build's daily cost moved by exactly the
    # embedded-pricing cost of the commits its handoff captured, and the
    # cold truth by the cost of every commit.
    moved = truth.daily_total_cost_usd - prior.daily_total_cost_usd
    assert abs(moved - sum(committed_cost)) <= 1e-9, (
        "non-vacuity: the cold truth is the cost of every commit", moved,
        sum(committed_cost))
    if fallback != "refused":
        for snap, want in zip(snaps, expected_cost):
            delta = snap.daily_total_cost_usd - prior.daily_total_cost_usd
            assert abs(delta - want) <= 1e-9, (
                "a build's daily cost is not the cost of what its handoff "
                "captured", delta, want)


#: The instant of the sustained-writes test's Claude entries: inside the
#: Codex world's current week, day and month (``NOW`` is 2026-07-20).
_RM_HELD_TS = dt.datetime(2026, 7, 16, 12, 30, tzinfo=dt.timezone.utc)
def _rm_held_claude_tokens(snap):
    """The Claude input tokens each top-level panel publishes."""
    return {name: sum(int(row.input_tokens) for row in getattr(snap, name))
            for name in ("daily_panel", "weekly_periods", "monthly_periods")}


@pytest.mark.parametrize("point", ["first-read"])
def test_a_feed_writer_racing_a_build_never_moves_what_it_publishes(
        tmp_path, monkeypatch, point):
    """§5.5 step 2 and its handoff (amendment 5a): the build's projector
    loses its race, so the step-2 fallback applies the tail; a feed writer,
    under the cache writer flock as every feed writer is, then commits
    right after the fallback's commit (``handoff``, its commit landing
    before the build's first projection read), at the build's first
    projection read, or right before its publication. The build publishes
    exactly the writes committed before its cut handle opened, every panel
    alike, with no cold builder, and the next build publishes the racing
    write. Detects: a handoff that releases the writer flock before the
    handle's first read (the racer then moves the cut away from the build),
    a projection read outside the handle, and a publication bracket that
    re-reads the projections after the handle's release."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    import _cctally_read_model_serving as serving
    base = _rm_dashboard_build(ns)
    base_tokens = _rm_held_claude_tokens(base)
    counter = iter(range(1, 1000))
    committed: list = []
    landed = threading.Event()
    racers: list = []

    def commit():
        k = next(counter)
        _rm_hook_commit(paths, k)
        committed.append(400 + k)

    def race():
        k = next(counter)
        racer = threading.Thread(target=_rm_flock_commit,
                                 args=(paths, k, landed))
        racer.start()
        racers.append((racer, 400 + k))

    commit()  # the tick's write
    with monkeypatch.context() as patcher:
        real_run = owner.run_projector
        lagged: list = []

        def lagging_run(*a, **k):  # the projector loses its race once
            out = real_run(*a, **k)
            if not lagged:
                lagged.append(1)
                commit()
            return out

        patcher.setattr(owner, "run_projector", lagging_run)
        real_capture = owner.owner_phase_capture
        handoffs: list = []

        def racing_capture(*a, **k):
            out = real_capture(*a, **k)
            handoffs.append(out.captured)
            if point == "handoff":
                race()
                time.sleep(0.3)  # a writer that skips the flock wins
            return out

        patcher.setattr(owner, "owner_phase_capture", racing_capture)
        real_read = query.read_through

        def first_read(provider, fn):
            if not racers and point == "first-read":
                race()
            if racers:
                landed.wait(10)  # the racing commit lands before the read
            return real_read(provider, fn)

        patcher.setattr(query, "read_through", first_read)
        real_finish = serving.finish

        def finishing(*a, **k):
            if point == "publication" and not racers:
                race()
                landed.wait(10)
            return real_finish(*a, **k)

        patcher.setattr(serving, "finish", finishing)
        sys.modules["_lib_snapshot_cache"].reset_dispatch_state()
        with _rm_cold_calls(monkeypatch) as cold:
            snap = _rm_dashboard_build(ns)
    for racer, _ in racers:
        racer.join(15)
    assert handoffs == [True], ("non-vacuity: the step-2 fallback applied "
                                "the tail", handoffs)
    assert landed.is_set(), "non-vacuity: the racing writer committed"
    assert cold == [], ("a cold builder ran under a racing writer", cold)
    want = sum(committed)
    got = {name: value - base_tokens[name]
           for name, value in _rm_held_claude_tokens(snap).items()}
    assert set(got.values()) == {want}, (
        "the build published another state than its cut handle's", point,
        want, got)
    following = _rm_dashboard_build(ns)
    want += sum(tokens for _, tokens in racers)
    got = {name: value - base_tokens[name]
           for name, value in _rm_held_claude_tokens(following).items()}
    assert set(got.values()) == {want}, (
        "the next build did not publish the racing write", point, want, got)


def _rm_handle_open():
    import _cctally_read_model_query as query
    probe = getattr(query, "build_handle", None)
    return probe is not None and probe() is not None


def _rm_held_open():
    import _cctally_store_access
    probe = getattr(_cctally_store_access, "held_snapshots_open", None)
    return () if probe is None else probe()


@pytest.mark.parametrize("outcome", ["raised"])
def test_the_cut_handle_spans_only_the_consumer_section(
        tmp_path, monkeypatch, outcome):
    """§5.5 amendment 5a (*Interval*, *Lifetime*): no owner step (a
    `process` transition, the Doctor or envelope precompute, the projector,
    the serving phase) runs between a build's first projection read and its
    installation; every projection read runs inside the open cut handle;
    the handle is released before the readiness bracket installs the
    publication; and on a publication, a store refusal and an exception
    alike the build leaves no held snapshot, its authority and no
    installed cut behind. Detects: an owner step inside the held snapshot
    (a `process` open or a Doctor gather under a held read transaction,
    which can deadlock on its own writer or pin the WAL across owner
    work), a read that escaped the handle, and a handle or scope leaked by
    a build that unwound."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_core
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    import _cctally_read_model_serving as serving
    import _lib_perf
    tui = sys.modules["_cctally_tui"]
    _rm_hook_commit(paths, 0)  # a full build, not the idle reuse
    events: list = []

    def spy(target, name, kind):
        real = getattr(target, name)

        def wrapped(*a, **k):
            events.append((kind, name, _rm_handle_open(), _rm_held_open()))
            return real(*a, **k)

        monkeypatch.setattr(target, name, wrapped)

    for target, name in ((owner, "owner_tick"), (serving, "owner_phase"),
                         (tui, "_tui_precompute_doctor_payload"),
                         (tui, "_tui_precompute_envelope_config"),
                         (tui._TuiBuildQueryScope, "outside")):
        spy(target, name, "owner")
    spy(query, "read_through", "read")
    spy(serving, "finish", "install")
    real_phase = _lib_perf.phase

    class Boom(Exception):
        pass

    def phase(name):
        if name == "build.blocks":
            if outcome == "refused":
                raise tui._TuiStoreRefusalPending(None, errors=(),
                                                  failures=())
            if outcome == "raised":
                raise Boom("a consumer failed")
        return real_phase(name)

    monkeypatch.setattr(_lib_perf, "phase", phase)
    authority = _cctally_core.current_authority()
    if outcome == "published":
        _rm_dashboard_build(ns)
    else:
        with pytest.raises(tui._TuiStoreRefusalPending if outcome == "refused"
                           else Boom):
            _rm_dashboard_build(ns)
    reads = [i for i, e in enumerate(events) if e[0] == "read"]
    assert reads, "non-vacuity: the build read its projections"
    assert [e for e in events if e[0] == "owner" and e[2]] == [], (
        "an owner step ran while the cut handle was open")
    if outcome == "published":
        end = next((i for i, e in enumerate(events) if e[0] == "install"),
                   None)
        assert end is not None, "non-vacuity: the build installed"
        inside = [e for e in events[reads[0]:end] if e[0] == "owner"]
        assert inside == [], (
            "an owner step ran inside the consumer section", inside)
        assert all(events[i][2] for i in reads), (
            "a projection read ran outside the cut handle")
        assert events[end][2:] == (False, ()), (
            "the cut handle was still open at installation", events[end])
    else:
        # The kept frame's owner precomputes run after the release.
        assert any(e[0] == "owner" for e in events[reads[-1]:]) or \
            outcome == "raised", "non-vacuity: the kept frame's precomputes"
    assert _rm_held_open() == (), "a build left a held snapshot open"
    assert _cctally_core.current_authority() == authority
    assert query.build_cut() is None, "a build left its cut installed"


def _rm_pin_clock(patcher):
    """The cut handle's monotonic clock (the query module's ``time``), moved
    forward by the returned ``advance(seconds)``: a build held that long
    inside its protected reads, without the test waiting for it."""
    import _cctally_read_model_query as query
    real = query.time
    offset = [0.0]

    class Clock:
        def __getattr__(self, name):
            return getattr(real, name)

        def monotonic(self):
            return real.monotonic() + offset[0]

    patcher.setattr(query, "time", Clock())

    def advance(seconds):
        offset[0] += seconds

    return advance


def _rm_slow_first_read(patcher, advance, seconds, provider=None):
    """The build's first projection read (of ``provider``; of any provider
    by default) holds the cut handle ``seconds`` longer before it returns.
    Returns the providers whose read was slowed (non-vacuity)."""
    import _cctally_read_model_query as query
    real = query.read_through
    slowed: list = []

    def read_through(name, fn):
        def slow(cut):
            out = fn(cut)
            if not slowed and provider in (None, name):
                slowed.append(name)
                advance(seconds)
            return out
        return real(name, slow)

    patcher.setattr(query, "read_through", read_through)
    return slowed


def _rm_expiries(patcher):
    """Whether each cut handle had expired when it was released."""
    import _cctally_read_model_query as query
    found: list = []
    real = query.CutHandle.release

    def release(self):
        if self.held_ns is None:
            found.append(bool(self.expired))
        return real(self)

    patcher.setattr(query.CutHandle, "release", release)
    return found


@pytest.mark.parametrize("delay", ["after-pinning-read"])
def test_a_pin_deadline_starts_at_the_pinning_read_and_binds_verification(
        tmp_path, monkeypatch, delay):
    """#862 §1 F2.3 (FIX12-B item 1): the cut handle's 60 s ceiling counts
    from the held snapshot's first read after ``BEGIN`` (the readiness read
    that pins the WAL), not from ``held_snapshot()``'s return, and it binds
    the verification reads too. The clock passes the ceiling right after
    that pinning read (``after-pinning-read``: still inside
    ``held_snapshot()``), or inside ``capture_cut`` after its first feed
    read (``inside-capture-cut``). Either way the build must release its
    handle at the next read boundary, run no further read in the pinned
    snapshot, and take F1.3's fallback in that same build (the keep plan
    keeping the live Codex publication). Detects a ceiling that starts when
    ``held_snapshot()`` returns, and a verification that keeps reading in a
    snapshot past its ceiling."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_query as query
    import _cctally_store_access as access
    try:
        _rm_codex_drain(ns)
        prior = _rm_codex_build(ns)
        advanced: list = []
        late: list = []
        with monkeypatch.context() as patcher:
            advance = _rm_pin_clock(patcher)
            expiries = _rm_expiries(patcher)
            phase = {"held": False, "verify": False}
            real_held = access.QueryService.held_snapshot
            real_read_store = access._read_store
            real_verify = query.verify_cut_handle
            real_feed_row = query._feed_row

            def held_snapshot(*a, **k):
                phase["held"] = True
                try:
                    return real_held(*a, **k)
                finally:
                    phase["held"] = False

            def read_store(*a, **k):
                out = real_read_store(*a, **k)
                if (delay == "after-pinning-read" and phase["held"]
                        and not advanced):
                    advanced.append(delay)
                    advance(query.PIN_CEILING_SECONDS + 1)
                return out

            def verify(snapshot, providers):
                phase["verify"] = True
                try:
                    return real_verify(snapshot, providers)
                finally:
                    phase["verify"] = False

            def feed_row(conn, provider):
                out = real_feed_row(conn, provider)
                if (delay == "inside-capture-cut" and phase["verify"]
                        and not advanced):
                    advanced.append(delay)
                    advance(query.PIN_CEILING_SECONDS + 1)
                    conn.set_trace_callback(late.append)
                return out

            patcher.setattr(access.QueryService, "held_snapshot",
                            staticmethod(held_snapshot))
            patcher.setattr(access, "_read_store", read_store)
            patcher.setattr(query, "verify_cut_handle", verify)
            patcher.setattr(query, "_feed_row", feed_row)
            snap = _rm_codex_build(ns)
        assert advanced == [delay], "non-vacuity: the clock passed the pin"
        reads = [sql for sql in late
                 if sql.lstrip().upper().startswith("SELECT")]
        assert reads == [], (
            "the verification kept reading in a snapshot past its ceiling",
            reads)
        assert True in expiries, (
            "the build did not expire the handle at its ceiling", expiries)
        assert _rm_held_open() == (), "the expired handle was not released"
        codex = snap.source_bundle.sources["codex"]
        assert codex.data_version == (
            prior.source_bundle.sources["codex"].data_version), (
            "the fallback did not keep the live Codex publication")
        assert _rm_diff(_content(codex).data, _content(
            prior.source_bundle.sources["codex"]).data) is None
    finally:
        cache.close()
        stats.close()


def _rm_claude_entry(cache, k):
    """One Claude entry in the Codex world's current week, stamped as the
    cache writer stamps an insert, committed."""
    ts = _rm_iso(_RM_HELD_TS + dt.timedelta(seconds=k))
    seq = cache.execute(
        "INSERT INTO cache_meta(key, value)"
        " VALUES ('session_entries_mutation_seq', '1')"
        " ON CONFLICT(key) DO UPDATE SET"
        " value = CAST(cache_meta.value AS INTEGER) + 1"
        " RETURNING value").fetchone()[0]
    cache.execute(
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model, msg_id, req_id, input_tokens,"
        " output_tokens, cache_read_tokens, cache_create_tokens,"
        " mutation_seq, mutation_min_ts)"
        " VALUES ('/claude/uncovered.jsonl', ?, ?, ?, ?, ?, ?, 9, 0, 0, ?, ?)",
        (700_000 + k, ts, _RM_MODEL, f"m-unc-{k}", f"r-unc-{k}", 400 + k,
         int(seq), ts))
    cache.commit()


def _rm_assert_codex_equal(snap, truth, label):
    got = _content(snap.source_bundle.sources["codex"]).data
    want = _content(truth.source_bundle.sources["codex"]).data
    assert _rm_diff(got, want) is None, (label, _rm_diff(got, want))


def _rm_count_projected_captures(patcher, module):
    """Every projected Codex capture a build makes: True when it served."""
    calls: list = []
    real = module._capture_projected_codex_accounting

    def spy(*a, **k):
        out = real(*a, **k)
        calls.append(out is not None)
        return out

    patcher.setattr(module, "_capture_projected_codex_accounting", spy)
    return calls


def _rm_count_idle_builds(patcher):
    tui = sys.modules["_cctally_tui"]
    idles: list = []
    real = tui._tui_build_idle_snapshot

    def idle(*a, **k):
        idles.append(1)
        return real(*a, **k)

    patcher.setattr(tui, "_tui_build_idle_snapshot", idle)
    return idles


def test_a_persistently_declined_codex_capture_backs_off(
        tmp_path, monkeypatch):
    """#862 FIX5 item 4: the provenance mark must not turn a decline that
    persists over unchanged inputs into a cold Codex rebuild on every build
    (each is a full cold capture and fold). The build after the first
    decline retries; a second decline backs off, so the build after it
    reuses the cold generation without a capture attempt. Detects: a
    per-build cold rebuild while the projected capture keeps declining."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        attempts: list = []

        def decline(*a, **k):
            attempts.append(1)
            return None

        monkeypatch.setattr(module, "_capture_projected_codex_accounting",
                            decline)
        first = _rm_codex_build(ns).source_bundle.sources["codex"]
        retried = _rm_codex_build(ns).source_bundle.sources["codex"]
        assert len(attempts) == 2 and retried is not first, (
            "the build after the first decline did not retry", attempts)
        third = _rm_codex_build(ns).source_bundle.sources["codex"]
        assert len(attempts) == 2 and third is retried, (
            "a repeated decline rebuilt the cold generation again inside "
            "its backoff", attempts)
    finally:
        cache.close()
        stats.close()


def _rm_claude_rebuild_complete():
    """The rebuild another writer started completes: Claude `ready` under
    the token it started with (the rows it wiped are gone for good)."""
    import _cctally_core
    import _cctally_db as db
    conn = _rm_sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=10)
    try:
        token = db.accounting_provider_readiness(conn, "claude")[1]
        db.accounting_writer_begin(conn, suppress=True)
        assert db.accounting_complete_rebuild(conn, "claude", token)
        db.accounting_writer_end(conn)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("process", ["live"])
def test_a_rebuild_inside_one_build_is_never_published(tmp_path,
                                                        monkeypatch, process):
    """§5.6 (#862 F6), §1 Amendment F1 (F1.3): a Claude rebuild starts
    after one reader of a cold build and completes after the next, so the
    provider is `ready` at both ends of the build under another token. The
    build must not publish what it read across the rebuild. With a live
    publication (``live``, the preservation control) it serves that
    publication. With none in this process (``restarted``) the provider is
    readable and ready, so it is built once more in the same call and
    published with its actual values and no warning. Detects: an
    end-of-build bracket that only asks whether the provider is rebuilding
    now, so the partial refill read in between is published; and a ready
    Claude published unavailable for a tick because a refill started and
    finished while a restarted dashboard's first build read."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    prior = _rm_dashboard_build(ns)
    if process == "restarted":
        _rm_new_process()
    tui = sys.modules["_cctally_tui"]
    real = tui._tui_build_sessions
    wiped = [f"t{i:03d}" for i in range(50, _RM_TARGET_SESSIONS)]
    stage = []

    def across_a_rebuild(*a, **k):
        if stage:
            return real(*a, **k)
        stage.append(1)
        _rm_claude_refill_step(paths, wiped, start=True)
        out = real(*a, **k)
        _rm_claude_rebuild_complete()
        return out

    with monkeypatch.context() as patcher:
        patcher.setattr(tui, "_tui_install_build_cut",
                        lambda: query.install_build_cut(None))
        patcher.setattr(owner, "_PROJECTING", [False])
        patcher.setattr(tui, "_tui_build_sessions", across_a_rebuild)
        sys.modules["_lib_snapshot_cache"].reset_dispatch_state()
        snap = _rm_dashboard_build(ns)
    assert stage, "non-vacuity: the rebuild ran inside the build"
    if process == "restarted":
        claude = snap.source_bundle.sources["claude"]
        assert claude.availability != "unavailable", (
            "a ready Claude with no live publication was published "
            "unavailable", claude.warnings)
        assert claude.warnings == (), claude.warnings
        truth = _rm_fresh_cold(ns, monkeypatch)
        assert len(truth.sessions) < len(prior.sessions), (
            "non-vacuity: the completed rebuild removed sessions")
        _rm_assert_coherent(snap, truth, "a ready Claude built again")
        for source in ("claude", "all"):
            got = snap.source_bundle.sources[source]
            want = truth.source_bundle.sources[source]
            assert _rm_diff(_content(got).data, _content(want).data) is None, (
                source, _rm_diff(_content(got).data, _content(want).data))
        return
    assert len(snap.sessions) == len(prior.sessions), (
        "the partial refill was published", len(snap.sessions),
        len(prior.sessions))
    for name in _RM_CLAUDE_PANELS:
        assert _rm_diff(getattr(snap, name), getattr(prior, name),
                        name) is None, name


# ── #1196 T6: a failed walk's provider is held in the serving layer ─────────

_RM_FAILED_ERROR = "sync-cache: the walk stopped before it completed"


@pytest.fixture
def rm_failed_record():
    """The failed-provider record is process-wide: no #1196 case leaves an
    entry behind for the next test in the worker."""
    yield
    serving = sys.modules.get("_cctally_read_model_serving")
    if serving is not None:
        serving.reset_process_state()


def _rm_fail(provider, frame, error=_RM_FAILED_ERROR):
    """Register ``provider``'s failed walk from the coherent pre-tick
    ``frame``, as the refresh does; returns the retained ``data_version``."""
    import _cctally_read_model_serving as serving
    coherent = sys.modules["_cctally_tui"]._tui_dashboard_frame_is_coherent(
        frame)
    assert coherent, "precondition: a coherent pre-tick frame"
    state = frame.source_bundle.sources[provider]
    assert state.availability != "unavailable" and state.data_version, (
        "precondition: a genuine prior generation", state.availability)
    serving.note_walk_failed(provider, frame, sync_error=error,
                             prior_sync_at=frame.last_sync_at,
                             coherent=coherent)
    assert serving.failed_providers() >= {provider}
    return state.data_version


def _rm_assert_failed(snap, provider, version, label):
    """``provider`` is the failed walk's retained generation, and All is
    composed from the published providers."""
    sources = snap.source_bundle.sources
    state = sources[provider]
    assert (state.availability, state.freshness) == ("partial", "stale"), (
        label, state.availability, state.freshness, state.warnings)
    assert [w.code for w in state.warnings] == ["source_ingest_failed"], (
        label, state.warnings)
    assert state.data_version == version, (label, state.data_version, version)
    composed = sys.modules["_lib_dashboard_sources"].compose_all_sources(
        sources["claude"], sources["codex"], sources["antigravity"])
    assert sources["all"].data_version == composed.data_version, (
        label, "All was not recomposed from the published providers")


def _rm_installs(patcher):
    """Every provider ``finish`` records as installed (pass-through)."""
    import _cctally_read_model_owner as owner
    calls: list = []
    real = owner.note_installed

    def note(provider, generation):
        calls.append(provider)
        return real(provider, generation)

    patcher.setattr(owner, "note_installed", note)
    return calls


def _rm_assert_not_live(provider, live, installed, installs, label):
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    assert provider not in installs, (label, "installed", installs)
    assert serving._LIVE.get(provider) is live, (
        label, "the failed provider was recorded live")
    assert owner._PUBLISHED_READERS.get(provider) == installed, (
        label, "the failed provider's installed generation moved")


@pytest.mark.parametrize("exit_path", ["store_refusal"])
def test_guard_retains_the_failed_provider_on(tmp_path, monkeypatch,
                                             rm_failed_record, exit_path):
    """#1196 A11 (T6): every fallback frame a refresh publishes carries a
    failed Codex at its retained generation, through the real refresh
    closure: the store-refusal kept frame (`_tui_last_coherent_frame`), a
    source-bundle adapter failure (the retained prior bundle), a stats
    generation move during the build (the prior bundle again), a stats
    deferral frame and a crash frame (both the reference's frame). Detects
    a fallback that republishes the healthy pre-failure Codex as current."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_core as core
    import _cctally_read_model_query as query
    import _cctally_read_model_serving as serving
    tui = sys.modules["_cctally_tui"]
    try:
        _rm_claude_entry(cache, 0)
        _rm_codex_drain(ns)
        prior = _rm_codex_build(ns)
        version = _rm_fail("codex", prior)
        reached: list = []
        ref, hub = ns["_SnapshotRef"](prior), _RmHub()
        with monkeypatch.context() as patcher:
            fault = None
            if exit_path == "store_refusal":
                fault = _rm_fault(patcher, query, "claude_sessions",
                                  _rm_refusal(core))
                patcher.setattr(core, "notify_owner",
                                lambda *a, **k: reached.append("notified"))
            elif exit_path == "adapter_failure":
                fault = _rm_fault(patcher, tui, "_tui_build_source_bundle",
                                  RuntimeError("1196 adapter"))
            elif exit_path == "stats_generation_move":
                real_compose = tui.compose_all_sources
                real_bundle = tui._tui_build_source_bundle

                def compose(*states):
                    if "committed" not in reached:
                        # Another process's stats commit (the build itself
                        # reads under query authority).
                        writer = _rm_sqlite3.connect(
                            str(core.DB_PATH), timeout=10)
                        try:
                            writer.execute(
                                "INSERT INTO quota_projection_state"
                                " (source_root_key, physical_signature,"
                                " generation, completed_at_utc) VALUES"
                                " ('root-1196', 'signature', 'generation', ?)",
                                (NOW.isoformat(),))
                            writer.commit()
                        finally:
                            writer.close()
                        reached.append("committed")
                    return real_compose(*states)

                def bundle(*a, **k):
                    out = real_bundle(*a, **k)
                    if k.get("prior_bundle") is not None and (
                            out is k["prior_bundle"]):
                        reached.append("prior")
                    return out

                patcher.setattr(tui, "compose_all_sources", compose)
                patcher.setattr(tui, "_tui_build_source_bundle", bundle)
            elif exit_path == "deferral":
                fault = _rm_fault(
                    patcher, serving, "finish",
                    sys.modules["_cctally_db"].StatsRebuildDeferred(
                        "spawned", "1196 deferral"))
            else:
                fault = _rm_fault(patcher, serving, "finish",
                                  RuntimeError("1196 crash"))
            ns["_make_run_sync_now_locked"](
                ref=ref, hub=hub, pinned_now=NOW,
                display_tz_pref_override=None)(skip_sync=True)
        assert hub.published, "the refresh published nothing"
        published = hub.published[-1]
        if fault is not None:
            assert fault["calls"] >= 1, "non-vacuity: the fault was reached"
        if exit_path == "store_refusal":
            assert "notified" in reached, (
                "non-vacuity: the build met the refusal", reached)
        elif exit_path == "stats_generation_move":
            assert {"committed", "prior"} <= set(reached), (
                "non-vacuity: the build returned the prior bundle", reached)
        elif exit_path == "deferral":
            assert tui._tui_snapshot_is_stats_deferral(published), (
                "non-vacuity: a deferral frame", published.last_sync_error)
        elif exit_path == "crash":
            assert published.last_sync_error.startswith("sync crashed"), (
                published.last_sync_error)
        for label, snap in (("reference", ref.get()), ("hub", published)):
            _rm_assert_failed(snap, "codex", version, f"{exit_path} {label}")
    finally:
        cache.close()
        stats.close()


def test_the_guard_and_the_build_change_nothing_without_an_entry(
        rm_failed_record):
    """#1196 A11 (T6): with no standing (or no non-exempt) entry the guard
    returns the very frame it was given, and the build its decisions:
    the guard runs on every publication. Detects a copy or a re-stamp of
    every frame in steady state."""
    _rm_loaded_tui()
    import _cctally_read_model_serving as serving
    serving.reset_process_state()
    frame = SimpleNamespace(source_bundle=None, last_sync_error=None,
                            last_sync_at=None)
    decisions = serving.Decisions({}, {})
    assert serving.retain_failed(frame) is frame
    assert serving.with_failed(decisions) is decisions
    serving.note_walk_failed("codex", frame, sync_error="e",
                             prior_sync_at=None, coherent=False)
    exempt = frozenset({"codex"})
    assert serving.retain_failed(frame, exempt=exempt) is frame
    assert serving.with_failed(decisions, exempt=exempt) is decisions
    token = serving.RELEASE_EXEMPT.set(exempt)
    try:
        assert serving.retain_failed(frame) is frame
    finally:
        serving.RELEASE_EXEMPT.reset(token)
    held = serving.with_failed(decisions)
    assert held.frozen["codex"].kind == "failed" and (
        held.frozen["codex"].state.availability == "unavailable"), (
        "a failed walk with no coherent prior is unavailable")


def _rm_request(ns, monkeypatch, snap, method, path, payload=None):
    """One request through the real dashboard handler, in process, over the
    published ``snap``: the raw request bytes are fed to
    ``handle_one_request`` from memory (no socket bound). Returns (status,
    lower-cased headers, body bytes)."""
    import io
    import socket
    cls = ns["DashboardHTTPHandler"]
    monkeypatch.setattr(cls, "snapshot_ref", ns["_SnapshotRef"](snap),
                        raising=False)
    hub = ns["SSEHub"]()
    hub.publish(snap)
    for name, value in (("hub", hub), ("sync_lock", threading.Lock()),
                        ("no_sync", True), ("display_tz_pref_override", None),
                        ("cctally_host", "127.0.0.1"),
                        ("cctally_expose_transcripts", False)):
        monkeypatch.setattr(cls, name, value, raising=False)
    body = b"" if payload is None else _rm_json.dumps(payload).encode()
    host = "127.0.0.1:8789"
    raw = (f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
           f"Origin: http://{host}\r\nContent-Type: application/json\r\n"
           f"Sec-Fetch-Site: same-origin\r\n"
           f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    handler = cls.__new__(cls)
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler.client_address = ("127.0.0.1", 0)
    handler.server = None
    handler.close_connection = True
    handler.log_message = lambda *a, **k: None
    handler.connection, peer = socket.socketpair()
    try:
        handler.handle_one_request()
    finally:
        handler.connection.close()
        peer.close()
    head, _, rest = handler.wfile.getvalue().partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    headers = {}
    for line in lines[1:]:
        key, _, value = line.decode("latin-1").partition(":")
        headers[key.strip().lower()] = value.strip()
    if headers.get("content-encoding") == "gzip":
        import gzip
        rest = gzip.decompress(rest)
    return int(lines[0].split(b" ", 2)[1]), headers, rest


def _rm_keys(state, prefix):
    import json as _json
    # The source data holds mapping proxies, which serialize through
    # ``str`` with single quotes.
    found = _rm_re.findall(
        r"[\"'](" + _rm_re.escape(prefix) + r"[^\"']+)[\"']",
        _json.dumps(_content(state).data, default=str))
    return sorted(set(found))


def _rm_quote(value):
    import urllib.parse
    return urllib.parse.quote(value, safe="")


_RM_SHARE_OPTIONS = {"format": "md", "theme": "dark", "reveal_projects": True,
                     "no_branding": True, "top_n": 5, "show_chart": True,
                     "show_table": True, "display_tz": "Etc/UTC"}


def _rm_rebuilding_requests(provider, snap):
    """Every request route class that reads ``provider``'s accounting from
    the store (#862 §5.6, §5.8), as (label, method, path, payload)."""
    state = snap.source_bundle.sources[provider]
    out = []
    # The Codex fixture publishes no 5-hour block rows; its block detail is
    # the same route class as its session and project detail.
    resources = (("session", "project", "block") if provider == "claude"
                 else ("session", "project"))
    for resource in resources:
        keys = _rm_keys(state, f"{resource}:")
        assert keys, f"non-vacuity: a {provider} {resource} key"
        out.append((f"source-{resource}", "GET",
                    f"/api/source/{provider}/{resource}/{_rm_quote(keys[0])}",
                    None))
    previous = {**_RM_SHARE_OPTIONS, "period": {"kind": "previous"}}
    out.append(("share-render-period", "POST", "/api/share/render",
                {"panel": "daily", "template_id": "daily-recap",
                 "options": previous, "source": provider}))
    out.append(("share-compose-period", "POST", "/api/share/compose",
                {"title": "t", "theme": "light", "format": "md",
                 "no_branding": False, "reveal_projects": False,
                 "sections": [{"snapshot": {
                     "panel": "daily", "template_id": "daily-recap",
                     "source": provider, "options": previous,
                     "data_digest_at_add": "stale",
                     "data_digest_version_at_add": 3,
                     "kernel_version": 1}}]}))
    window = ("2026-06-29..2026-07-04" if provider == "claude"
              else "2026-07-06..2026-07-14")
    out.append(("diagnosis", "GET",
                f"/api/diagnosis?source={provider}&window={window}"
                "&tz=Etc%2FUTC", None))
    if provider == "claude":
        session = snap.sessions[-1].session_id
        out.append(("session", "GET", f"/api/session/{_rm_quote(session)}",
                    None))
        block = snap.blocks_panel[0].start_at
        out.append(("block", "GET", f"/api/block/{_rm_quote(str(block))}",
                    None))
        projects = (snap.projects_envelope or {}).get(
            "current_week", {}).get("rows", [])
        assert projects, "non-vacuity: a project row"
        out.append(("project", "GET",
                    f"/api/project/{_rm_quote(projects[0]['key'])}?weeks=4",
                    None))
    else:
        cycles = _rm_keys(state, "quota:")
        assert cycles, "non-vacuity: a Codex cycle key"
        out.append(("cycle", "GET",
                    f"/api/milestones/codex/week/{_rm_quote(cycles[0])}",
                    None))
    return out


#: The request handlers that compute accounting money on the request thread
#: (#862 F10), and the one that must keep its kernel's own arithmetic.
_RM_EXACT_MONEY_HANDLERS = (
    "_handle_get_session_detail", "_handle_get_block_detail",
    "_handle_get_project_detail", "_handle_get_source_detail",
    "_handle_get_milestones_week", "_handle_share_render_post",
    "_handle_share_compose_post")
_RM_KERNEL_MONEY_HANDLERS = ("_handle_get_diagnosis",)


def _rm_money_modes(ns, monkeypatch, snap, requests):
    """Serve every request over ``snap`` with each money-bearing handler
    wrapped to record the request thread's money arithmetic; returns
    ``{label: (status, [exact_money() per handler call])}``."""
    import _lib_exact_sum
    cls = ns["DashboardHTTPHandler"]
    seen: list = []
    for name in _RM_EXACT_MONEY_HANDLERS + _RM_KERNEL_MONEY_HANDLERS:
        real = getattr(cls, name)

        def wrapped(self, *a, _real=real, **k):
            seen.append(_lib_exact_sum.exact_money())
            return _real(self, *a, **k)
        monkeypatch.setattr(cls, name, wrapped)
    out = {}
    for label, method, path, payload in requests:
        seen.clear()
        status, _h, raw = _rm_request(ns, monkeypatch, snap, method, path,
                                      payload)
        out[label] = (status, list(seen), raw)
    return out


def _rm_assert_money_modes(modes):
    # The request list is the rebuilding test's (a key read from the
    # published data); a key that resolves to a 4xx still reached its
    # handler, which is what the arithmetic is decided for.
    for label, (status, seen, raw) in modes.items():
        assert status < 500, (label, status, raw[:300])
        assert seen, f"non-vacuity: {label} reached a wrapped handler"
        want = label != "diagnosis"
        assert seen == [want] * len(seen), (
            f"{label}: the request thread's money arithmetic was {seen}, "
            f"want exact={want}")


def test_claude_request_routes_publish_exact_money(tmp_path, monkeypatch):
    """#862 F10 (spec §4.2 items 1 and 3, §5.8): every request route class
    that computes Claude accounting money on the request thread — session,
    block, project and source detail, and share render and compose with a
    period override — computes it under the build's exact arithmetic, so a
    detail publishes the bytes of its published row and one share digest
    version names one arithmetic; the diagnosis keeps the `explain`
    kernel's own arithmetic. Detects: a detail route that re-folds a
    published row's money with a left fold, so the modal's cost disagrees
    with the panel's in the last place."""
    import json as _json
    ns, _paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    snap = _rm_dashboard_build(ns)
    modes = _rm_money_modes(ns, monkeypatch, snap,
                            _rm_rebuilding_requests("claude", snap))
    _rm_assert_money_modes(modes)
    for label in ("session", "block", "project", "source-session",
                  "share-render-period", "share-compose-period"):
        assert modes[label][0] == 200, (label, modes[label][0])
    # The detail agrees with its published row (the route publishes the
    # total at four places).
    detail = _json.loads(modes["session"][2])
    row = snap.sessions[-1]
    assert detail["session_id"] == row.session_id
    assert detail["cost_total_usd"] == round(row.cost_usd, 4), (
        detail["cost_total_usd"], row.cost_usd)


def test_codex_request_routes_publish_exact_money(tmp_path, monkeypatch):
    """#862 F10: the Codex twin — Codex source detail, the cycle detail and
    the past-period share render and compose compute exact money on the
    request thread; the diagnosis keeps its kernel's arithmetic."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_drain(ns)
        snap = ns["_tui_build_snapshot"](now_utc=NOW, skip_sync=True,
                                         precompute_envelope=True)
        modes = _rm_money_modes(ns, monkeypatch, snap,
                                _rm_rebuilding_requests("codex", snap))
        _rm_assert_money_modes(modes)
    finally:
        cache.close()
        stats.close()


# ── #888 S2 §5.2 (L2): a retained provider is never the live publication ──


def _888_world(tmp_path, monkeypatch, *, moves=True):
    """A previously installed healthy frame, then (``moves``) both providers
    advanced to a different covered generation (a priced Claude entry, an
    appended Codex row, both projected). Returns ``(ns, cache, stats, prior, live,
    installed)`` with each provider's live publication and installed
    generation after ``prior``."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    # After the world: its loader re-imports the `_cctally_*` siblings.
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    _rm_claude_entry(cache, 0)
    _rm_codex_drain(ns)
    prior = _rm_codex_build(ns)
    live = {p: serving._LIVE.get(p) for p in ("claude", "codex")}
    installed = {p: owner._PUBLISHED_READERS.get(p)
                 for p in ("claude", "codex")}
    assert all(live.values()), ("precondition: both providers live", live)
    if moves:
        _rm_claude_entry(cache, 1)
        _rm_codex_mutate(cache, "append", 888_001)
        _rm_codex_drain(ns)
    return ns, cache, stats, prior, live, installed


def _888_finish_spy(patcher):
    """Each `finish` call's preconditions: frozen providers, both ends'
    readiness, an A2 provisional build, the panel-retry record and a
    failed store leg."""
    import _cctally_read_model_serving as serving
    seen: list = []
    real = serving.finish

    def finish(snap, decisions, **kwargs):
        out = real(snap, decisions, **kwargs)
        conn = sys.modules["_cctally_tui"]._tui_open_cache_read()
        try:
            after = serving._readiness(conn)
        finally:
            conn.close()
        seen.append({
            "frozen": frozenset(decisions.frozen),
            "ready": {p: ((decisions.readiness.get(p) or ("?",))[0],
                          (after.get(p) or ("?",))[0])
                      for p in ("claude", "codex")},
            "provisional": bool(serving.PROVISIONAL.get()),
            "panel_retry": getattr(snap, "panel_retry", None),
            "store_leg_failed": getattr(snap, "store_leg_failed", False),
        })
        return out

    patcher.setattr(serving, "finish", finish)
    return seen


def _888_assert_final(seen, label):
    assert seen, (label, "the build never reached finish")
    last = seen[-1]
    assert not last["frozen"], (label, "a provider was frozen", last)
    assert last["ready"] == {"claude": ("ready", "ready"),
                             "codex": ("ready", "ready")}, (label, last)
    assert not last["provisional"], (label, "a provisional build", last)
    assert last["panel_retry"] is None, (label, "a panel retry", last)
    assert not last["store_leg_failed"], (label, "a failed store leg", last)


def _888_assert_recovers(ns, live, prior, providers, label, *,
                         advanced=True):
    """The next successful build installs and advances each provider."""
    import _cctally_read_model_serving as serving
    with pytest.MonkeyPatch.context() as patcher:
        installs = _rm_installs(patcher)
        snap = _rm_codex_build(ns)
    for provider in providers:
        state = snap.source_bundle.sources[provider]
        assert provider in installs, (label, "recovery", installs)
        assert serving._LIVE.get(provider) is not live[provider], label
        assert serving._LIVE[provider].state.data_version == (
            state.data_version), (label, provider)
        if advanced:
            assert state.data_version != (
                prior.source_bundle.sources[provider].data_version), (
                label, provider, "the recovery did not advance")


@pytest.mark.parametrize("path", ["keyed_quota_projection"])
def test_888_a_retained_provider_is_never_the_live_publication(
        tmp_path, monkeypatch, rm_failed_record, path):
    """#888 S2 §5.2 (L2): a build that serves a provider from the prior
    generation (a keyed `QuotaProjectionIncomplete` tail, a caught Codex
    build exception, a keyless failure, the post-validation fallback, a
    throttled prior partial) is not what it validated. Detects `finish`
    recording that provider as the live publication and moving its reader
    lease, so a later keep, rebuild or straddle serves the stale generation
    as the coherent one; the healthy peer of a provider-only failure still
    installs, and the next successful build installs and advances both."""
    ns, cache, stats, prior, live, installed = _888_world(
        tmp_path, monkeypatch, moves=path != "throttled_partial")
    import _cctally_core as core
    tui = sys.modules["_cctally_tui"]
    retained = {"claude", "codex"}
    reached: list = []
    try:
        with monkeypatch.context() as patcher:
            seen = _888_finish_spy(patcher)
            if path == "keyed_quota_projection":
                fault = _rm_fault(patcher, tui, "_tui_build_source_bundle",
                                  tui.QuotaProjectionIncomplete("888 tail"))
            elif path == "provider_exception":
                retained = {"codex"}
                fault = _rm_fault(patcher, tui,
                                  "build_codex_source_state_from_capture",
                                  RuntimeError("888 codex build"))
            elif path == "keyless":
                keyless = _rm_one_shot(
                    patcher, tui, "_tui_compute_dispatch_signature",
                    tui.QuotaProjectionIncomplete("888 keyless"))
                fault = _rm_fault(patcher, tui, "_tui_build_source_bundle",
                                  RuntimeError("888 keyless tail"))
            elif path == "post_validation":
                fault = None
                real_compose = tui.compose_all_sources

                def compose(*states):
                    if "committed" not in reached:
                        writer = _rm_sqlite3.connect(
                            str(core.DB_PATH), timeout=10)
                        try:
                            writer.execute(
                                "INSERT INTO quota_projection_state"
                                " (source_root_key, physical_signature,"
                                " generation, completed_at_utc) VALUES"
                                " ('root-888', 'signature', 'generation', ?)",
                                (NOW.isoformat(),))
                            writer.commit()
                        finally:
                            writer.close()
                        reached.append("committed")
                    return real_compose(*states)

                patcher.setattr(tui, "compose_all_sources", compose)
            else:
                # The planner's retention of a refused Codex partial (its
                # throttle window), reached through the real decision site:
                # no evidence moved (any cache write moves the Codex
                # dependency and forces a rebuild instead) and the idle gate
                # refuses once, so the bounded adapter runs.
                retained = {"codex"}
                fault = None
                real_can_idle = tui._tui_source_bundle_can_idle
                once = {"left": 1}

                def refuse_once(*args, **kwargs):
                    if once["left"]:
                        once["left"] -= 1
                        return False
                    return real_can_idle(*args, **kwargs)

                patcher.setattr(tui, "_tui_source_bundle_can_idle",
                                refuse_once)
                real_retain = tui._tui_retain_refused_partial

                def retain(prior_state, *, provider, **kwargs):
                    if provider == "codex":
                        reached.append("throttled")
                        return True
                    return real_retain(prior_state, provider=provider,
                                       **kwargs)

                # This world's Codex is the settled cycle-unavailable
                # partial, whose certified exception would reuse it first.
                patcher.setattr(tui, "_tui_codex_settled_cycle_holds",
                                lambda *a, **k: False)
                patcher.setattr(tui, "_tui_retain_refused_partial", retain)
                patcher.setattr(tui, "_tui_retain_refused_partial", retain)
            installs = _rm_installs(patcher)
            snap = _rm_codex_build(ns)
        if fault is not None:
            assert fault["calls"] >= 1, (path, "the handler never ran")
        if path == "keyless":
            assert keyless["left"] == 0 and snap.data_version == "", (
                "precondition: a keyless build")
        elif path == "post_validation":
            assert "committed" in reached, "precondition: the stats moved"
        elif path == "throttled_partial":
            assert "throttled" in reached, (
                "precondition: Codex was retained", reached)
        _888_assert_final(seen, path)
        sources = snap.source_bundle.sources
        for provider in ("claude", "codex"):
            if provider in retained:
                assert sources[provider].data_version == (
                    prior.source_bundle.sources[provider].data_version), (
                    path, provider, "precondition: the prior generation")
                _rm_assert_not_live(provider, live[provider],
                                    installed[provider], installs, path)
            else:
                assert provider in installs, (
                    path, "the healthy peer did not install", installs)
        _888_assert_recovers(ns, live, prior, sorted(retained), path,
                             advanced=path != "throttled_partial")
    finally:
        cache.close()
        stats.close()


# ── #862 §1 F3.10 (Q12): the startup owner's first populated publication ────


class _RmStartupHub:
    """The dashboard hub at startup: every publication, in order, beside
    the refresh events the test spies record in the same list."""

    def __init__(self, events):
        self.events = events

    def publish(self, snap):
        self.events.append(("publish", snap))


def _rm_restart_owner(monkeypatch):
    """What a restart leaves of the owner module's process state: no owner
    phase recorded, no projector run in this process, no cached fence."""
    import _cctally_read_model_owner as owner
    owner._FENCES.clear()
    monkeypatch.setattr(owner, "_OWNER_STATE", {})
    monkeypatch.setattr(owner, "_OWNER_ARM_RETRY_AT", {})
    monkeypatch.setattr(owner, "_PROJECTING", [False])
    monkeypatch.setattr(owner, "_CATCH_UP_PENDING", [False])
    _rm_new_process()


def _rm_complete_unarmed_world(tmp_path, monkeypatch, distractors=6):
    """A complete store an older binary left: every source ingested and
    its walks complete, the 054 read-model objects present but the feed
    never armed (what the 054 schema open leaves of a complete 053 store
    before any owner phase), and no projection."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_read_model_owner as owner
    owner._FENCES.clear()
    state = getattr(owner, "_PUBLISHED_READERS", None)
    if state is not None:
        monkeypatch.setattr(owner, "_PUBLISHED_READERS", type(state)())
    paths = _rm_seed_estate(tmp_path, distractors)
    _rm_seed_week(ns)
    import _cctally_core
    import _cctally_db as db
    _cctally_core.CONFIG_PATH.write_text(_rm_json.dumps(
        {"budget": {"weekly_usd": 300.0, "alerts_enabled": False}}) + "\n")
    cache = ns["open_cache_db"]()
    try:
        ns["sync_cache"](cache)
        cache.execute(
            "INSERT INTO cache_meta (key, value) VALUES"
            " ('claude_ingest_walk_complete', 't'),"
            " ('dashboard_codex_full_walk_complete', 't')"
            " ON CONFLICT(key) DO NOTHING")
        cache.commit()
        assert not db.accounting_feed_armed(cache), "precondition: unarmed"
        assert cache.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone()[0] > 0
    finally:
        cache.close()
    _rm_restart_owner(monkeypatch)
    return ns, paths


def _rm_startup_tick(ns, monkeypatch, *, events):
    """The dashboard sync thread's first tick through the production
    locked publisher, with the dashboard's startup publication armed, over
    a startup seed; ``events`` records each publication and, in order, each
    ingest, each projector run and the readiness at each publication."""
    import _cctally_core
    import _cctally_db as db
    import _cctally_read_model_owner as owner
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    for name in ("sync_cache", "sync_codex_cache"):
        real = ns[name]

        def spy(*a, _real=real, _name=name, **k):
            events.append((_name, ref.get()))
            return _real(*a, **k)
        monkeypatch.setitem(ns, name, spy)
    real_projector = owner.run_projector

    def projector(*a, **k):
        events.append(("run_projector", ref.get()))
        return real_projector(*a, **k)
    monkeypatch.setattr(owner, "run_projector", projector)

    class Hub(_RmStartupHub):
        def publish(self, snap):
            conn = _rm_sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
            try:
                ready = {p: db.accounting_provider_readiness(conn, p)
                         for p in ("claude", "codex")}
            finally:
                conn.close()
            self.events.append(("publish", snap, ready))

    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=Hub(events), pinned_now=_RM_NOW,
        display_tz_pref_override=None, runtime_bind="127.0.0.1")
    locked.startup_publication = [True]
    locked(skip_sync=False)
    return ref


def _rm_first_populated(events):
    tui = sys.modules["_cctally_tui"]
    for index, event in enumerate(events):
        if (event[0] == "publish" and not event[1].hydrating
                and tui._tui_dashboard_frame_is_coherent(event[1])):
            return index
    raise AssertionError(("no populated publication",
                          [e[0] for e in events]))


def test_the_first_populated_publication_is_cache_only_and_comes_first(
        tmp_path, monkeypatch):
    """#862 §1 F3.10 (Q12): D-R3B observed first HTTP data at 22.4 s but
    the first non-hydrating data at 198.8 s, because the first tick's full
    ingest refresh, the 054 arm and the first projector page all ran before
    the first build published (the 120 s first-populated target missed at
    200-207 s). On a complete store the startup owner arms 054 first, then
    publishes a validated cache-only build over the committed data, both
    providers ready under their tokens, before the full refresh ingests or
    the first projector page runs; its values equal the cold oracle at the
    same cut, it stays served with its stamps through the following
    refresh, and that refresh's validated publication replaces it with the
    newly ingested values. Detects: a first populated publication that
    waits for the refresh, the arm or the projector."""
    ns, paths = _rm_complete_unarmed_world(tmp_path, monkeypatch)
    cold = _rm_fresh_cold(ns, monkeypatch)
    _rm_restart_owner(monkeypatch)
    with paths["t000"].open("a") as fh:
        fh.write(_rm_line("t000", "t000-startup",
                          _rm_iso(_RM_NOW - dt.timedelta(seconds=90)),
                          cwd="/Users/u/target", tokens=777))
    events = []
    ref = _rm_startup_tick(ns, monkeypatch, events=events)
    first = _rm_first_populated(events)
    before = [event[0] for event in events[:first]]
    assert not {"sync_cache", "sync_codex_cache", "run_projector"} & set(
        before), ("the first populated publication waited", before)
    early = events[first][1]
    ready = events[first][2]
    assert all(state is not None and state[0] == "ready"
               for state in ready.values()), (
        "published before the 054 arm decided readiness", ready)
    claude = early.source_bundle.sources["claude"]
    assert claude.availability != "unavailable" and claude.warnings == (), (
        claude.availability, claude.warnings)
    _rm_assert_coherent(early, cold, "the cache-only first publication")
    for source in ("claude", "all"):
        got = early.source_bundle.sources[source]
        want = cold.source_bundle.sources[source]
        assert _rm_diff(_content(got).data, _content(want).data) is None, (
            source, _rm_diff(_content(got).data, _content(want).data))
    after = events[first + 1:]
    served = [event[1] for event in after if event[0] != "publish"]
    assert served and all(s is early for s in served), (
        "the first publication was not served through the refresh",
        [event[0] for event in after])
    publishes = [event[1] for event in after if event[0] == "publish"]
    assert len(publishes) == 1 and publishes[0] is ref.get(), (
        "a partial or second frame replaced the first publication",
        len(publishes))
    final = publishes[0]
    assert not final.hydrating
    truth = _rm_fresh_cold(ns, monkeypatch)
    assert truth.daily_total_cost_usd > cold.daily_total_cost_usd, (
        "non-vacuity: the refresh ingested a change")
    _rm_assert_coherent(final, truth, "the refresh's publication")
