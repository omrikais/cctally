"""Bounded-work assertions for the dashboard source build (#566 §6.1).

Every assertion here bounds WORK, never wall-clock time. `docs/backend-performance.md`
marks benchmark timings advisory and `tests/test_bench.py` deliberately makes
none; an absolute timing assertion inside the parallel harness would be a flaky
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
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import tracemalloc
from dataclasses import FrozenInstanceError, replace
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


def test_the_broadened_corpus_really_collides_two_project_labels(
    tmp_path, monkeypatch,
):
    """`BROADENED_CWDS` exists to create a collision; nothing checked that it does.

    The tuple's own comment says its first two entries collide on their label,
    because `assign_collision_safe_project_labels` has work to do only when two
    DISTINCT project keys present the same basename. No assertion held it
    there, so an edit to that tuple could remove the collision and every test
    built on the fixture would stay green while quietly losing the branch the
    fixture exists to reach.

    This module defines `_broaden_corpus` and was the one of its five modules
    that never called it. It calls it here, which is the answer to that as
    well.
    """
    _ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    module = sys.modules["_cctally_dashboard_sources"]
    try:
        _widen_corpus(cache)
        shape = _broaden_corpus(cache)
        assert shape["conversations"] == len(BROADENED_CWDS), shape
        module.reset_codex_source_caches()
        module.build_codex_source_state(
            _context(module, cache, stats), data_version="label-collision")

        states = [
            state for state in module._CODEX_PROJECT_LABEL_CACHE.values()
            if isinstance(state, dict) and state.get("label_counts")
        ]
        assert states, (
            "non-vacuity: the build must have labelled a population")
        keys_by_label: dict[str, set[str]] = {}
        labels: dict[str, str] = {}
        for state in states:
            labels.update(state["labels"])
            for project_key, project_label in state["label_counts"]:
                keys_by_label.setdefault(project_label, set()).add(project_key)

        collided = {
            label: keys for label, keys in keys_by_label.items()
            if len(keys) > 1
        }
        assert collided, (
            "two of BROADENED_CWDS must present DISTINCT project keys under "
            "ONE label, or the collision branch is never reached; the corpus "
            f"produced {sorted(keys_by_label)}")
        for label, keys in collided.items():
            display = {labels[key] for key in keys}
            assert len(display) == len(keys), (
                f"{len(keys)} project keys collided on {label!r} and "
                f"disambiguated to {sorted(display)}, so two projects share "
                "one display label")
            for shown in display:
                assert shown.startswith(label), (
                    f"{shown!r} does not disambiguate {label!r}")
    finally:
        module.reset_codex_source_caches()
        cache.close()
        stats.close()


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


def test_the_path_memo_parses_once_per_distinct_session_file(
    source_env, monkeypatch,
):
    ns, cache, stats, module = source_env
    import _lib_aggregators

    scopes: list = []
    real_scope = _lib_aggregators.codex_path_scope

    import contextlib

    @contextlib.contextmanager
    def recording(roots=None):
        with real_scope(roots) as scope:
            scopes.append(scope)
            yield scope

    monkeypatch.setattr(_lib_aggregators, "codex_path_scope", recording)
    monkeypatch.setattr(module, "codex_path_scope", recording)

    module.build_codex_source_state(
        _context(module, cache, stats), data_version="bounded-work")

    assert len(scopes) == 1, "the source build opens exactly one path scope"
    distinct_files = cache.execute(
        "SELECT COUNT(DISTINCT source_path) FROM codex_session_entries"
    ).fetchone()[0]
    total_rows = cache.execute(
        "SELECT COUNT(*) FROM codex_session_entries"
    ).fetchone()[0]
    assert scopes[0].misses <= distinct_files
    # Non-vacuity: the corpus must hold more entries than files, or a per-entry
    # implementation would satisfy the bound by accident.
    assert total_rows > distinct_files
    assert scopes[0].misses > 0


def test_no_account_child_re_adapts_the_visible_rows(source_env, monkeypatch):
    """The fold is what the children consume, so they adapt nothing."""
    ns, cache, stats, module = source_env
    inside = {"flag": False}
    adapted_inside = {"n": 0}
    real_adapt = module._codex_entries_from_accounting
    real_wire = module._codex_account_scopes_wire
    folds = {"n": 0}
    real_fold = module._codex_fold_visible_rows

    def counting_adapt(entries):
        rows = list(entries)
        if inside["flag"]:
            adapted_inside["n"] += len(rows)
        return real_adapt(rows)

    def counting_wire(*args, **kwargs):
        inside["flag"] = True
        try:
            return real_wire(*args, **kwargs)
        finally:
            inside["flag"] = False

    def counting_fold(entries):
        folds["n"] += 1
        return real_fold(entries)

    monkeypatch.setattr(module, "_codex_entries_from_accounting", counting_adapt)
    monkeypatch.setattr(module, "_codex_account_scopes_wire", counting_wire)
    monkeypatch.setattr(module, "_codex_fold_visible_rows", counting_fold)

    module.build_codex_source_state(
        _context(module, cache, stats), data_version="adapt-once")

    assert folds["n"] == 1, "the visible rows are folded exactly once"
    assert adapted_inside["n"] == 0


def test_quota_only_rebuild_reuses_the_visible_accounting_population(
    source_env, monkeypatch,
):
    """A stats/quota generation must not re-fold unchanged accounting rows.

    ``data_version`` is the public generation carrier. Moving it while the
    accounting ledger is unchanged models the source rebuild a quota/stat
    mutation requests. The cold build must establish a non-empty population;
    the second build must reuse that immutable accounting partition instead of
    walking every retained entry before rebuilding the quota domains.
    """
    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    context = _context(module, cache, stats)
    first = module.build_codex_source_state(
        context, data_version="quota-generation-a")
    assert first.data["periods"]["daily"]["rows"], (
        "non-vacuity: the cold accounting population must publish rows")

    folds: list[int] = []
    real_fold = module._codex_fold_visible_rows

    def recording_fold(entries):
        values = tuple(entries)
        folds.append(len(values))
        return real_fold(values)

    monkeypatch.setattr(module, "_codex_fold_visible_rows", recording_fold)
    second = module.build_codex_source_state(
        context, data_version="quota-generation-b")

    assert second.data["periods"] == first.data["periods"]
    assert folds == [], (
        f"quota-only rebuild re-folded unchanged accounting populations: {folds}")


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


def test_quota_only_rebuild_reuses_clean_account_card_totals(
    source_env, monkeypatch,
):
    """Quota publication may move card bars without refolding card spend."""
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    account_keys = _decorate_codex_source(
        cache, stats, monkeypatch, module)
    _complete_codex_thread_metadata(cache)
    context = _context(module, cache, stats)
    first = module.build_codex_source_state(
        context, data_version="quota-card-generation-a")
    assert len(first.data["accounts"]) >= 2

    calls: list[int] = []
    real = module.build_codex_daily_view
    real_accounts = module._codex_accounts_wire
    inside_accounts = {"value": False}

    def account_call(*args, **kwargs):
        inside_accounts["value"] = True
        try:
            return real_accounts(*args, **kwargs)
        finally:
            inside_accounts["value"] = False

    def counting(entries, **kwargs):
        values = tuple(entries)
        if inside_accounts["value"]:
            calls.append(len(values))
        return real(values, **kwargs)

    monkeypatch.setattr(module, "_codex_accounts_wire", account_call)
    monkeypatch.setattr(module, "build_codex_daily_view", counting)
    second = module.build_codex_source_state(
        _context(module, cache, stats, now_utc=NOW + dt.timedelta(seconds=2)),
        data_version="quota-card-generation-b")

    total_fields = (
        "spendUsd", "inputTokens", "cachedInputTokens", "outputTokens",
        "reasoningOutputTokens", "totalTokens",
    )
    first_cards = {
        card["accountKey"]: tuple(card[field] for field in total_fields)
        for card in first.data["accounts"]
        if card["accountKey"] in account_keys
    }
    second_cards = {
        card["accountKey"]: tuple(card[field] for field in total_fields)
        for card in second.data["accounts"]
        if card["accountKey"] in account_keys
    }
    assert second_cards == first_cards
    assert calls == [], f"clean account card totals were refolded: {calls}"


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


def test_metadata_incomplete_fallback_never_reuses_an_id_stable_update(
    source_env,
):
    """An empty durable delta cannot certify the cache-only fallback."""
    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    seed_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "UPDATE codex_session_entries SET conversation_key=NULL WHERE id=?",
        (seed_id,),
    )
    cache.commit()
    context = _context(module, cache, stats)
    first = module.build_codex_source_state(
        context, data_version="metadata-fallback-a")
    assert any(
        warning.code == "codex_metadata_incomplete"
        for warning in first.warnings
    ), "non-vacuity: fixture must exercise the cache-only fallback"

    cache.execute(
        "UPDATE codex_session_entries SET output_tokens=output_tokens+11, "
        "total_tokens=total_tokens+11 WHERE id=?",
        (seed_id,),
    )
    cache.commit()
    warm = module.build_codex_source_state(
        context, data_version="metadata-fallback-b")
    assert warm.data["periods"] != first.data["periods"]

    module.reset_codex_source_caches()
    cold = module.build_codex_source_state(
        context, data_version="metadata-fallback-b")
    assert _content(warm) == _content(cold)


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


def test_account_card_cache_is_byte_bounded_and_observed(
    source_env, monkeypatch,
):
    """Card totals fall back cold when their independent hard cap is full."""
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    _decorate_codex_source(cache, stats, monkeypatch, module)
    _complete_codex_thread_metadata(cache)
    monkeypatch.setattr(module, "_CODEX_ACCOUNT_CARD_TOTALS_MAX_BYTES", 1)

    first = module.build_codex_source_state(
        _context(module, cache, stats), data_version="bounded-card-a")
    observed = dict(module.codex_visible_population_cache_stats())
    second = module.build_codex_source_state(
        _context(module, cache, stats), data_version="bounded-card-b")

    assert first.data["accounts"] == second.data["accounts"]
    assert observed["accountCardEstimatedBytes"] == 0
    assert observed["accountCardMaxBytes"] == 1
    assert observed["accountCardEntryCount"] == 0
    assert observed["accountCardFallbackCount"] >= 2


def test_folded_codex_entries_are_safe_to_alias_between_parent_and_child(
    source_env,
):
    """The fold shares one entry object, so that object must be immutable."""
    _ns, _cache, _stats, module = source_env
    row = SimpleNamespace(
        account_key="acct-a",
        timestamp=NOW,
        session_id="session-a",
        model="gpt-5",
        input_tokens=10,
        cached_input_tokens=2,
        output_tokens=3,
        reasoning_output_tokens=1,
        total_tokens=13,
        source_path="/cached/session-a.jsonl",
    )

    parent, _rows, children = module._codex_fold_visible_rows((row,))

    assert parent[0] is children["acct-a"][0]
    with pytest.raises(FrozenInstanceError):
        parent[0].model = "mutated"


def test_the_doctor_quota_summary_reads_the_table_once(source_env):
    """#901 W1: the latest read is one seek join against the maintained summary.

    Exactly one statement reads ``quota_window_snapshots``. It scans
    ``codex_quota_partition_latest`` (one row per raw partition) and seeks
    ``idx_qws_partition_capture`` once per partition for the rows tied at its
    maximum second, with no sorter and no window over history. Matched on the
    plan VERBS, because the index name also contains the table name.
    """
    import re
    import sqlite3

    import _cctally_quota
    import _sql_plan_guard as guard

    ns, cache, stats, module = source_env
    path = cache.execute("PRAGMA database_list").fetchone()[2]
    with guard.capture_sql_plans() as recorder:
        conn = sqlite3.connect(path)
        try:
            _cctally_quota.load_codex_quota_observations(
                cache_conn=conn, latest_per_identity=True)
        finally:
            conn.close()
    reads = [s for s in recorder.statements if "quota_window_snapshots" in s.sql]
    assert len(reads) == 1, [s.sql for s in reads]
    (read,) = reads
    assert "FROM codex_quota_partition_latest AS s" in read.sql
    assert "_group_latest_capture" not in read.sql
    visits = [d for d in read.plan if re.match(r"(?:SCAN|SEARCH) q\b", d)]
    assert len(visits) == 1 and "idx_qws_partition_capture" in visits[0], (
        read.plan)
    assert not any(marker in detail for detail in read.plan
                   for marker in guard.TEMP_MARKERS), read.plan


def test_one_bounded_quota_load_per_source_build(source_env, monkeypatch):
    ns, cache, stats, module = source_env
    calls: list[dict] = []
    real = module.load_codex_quota_observations

    def counting(**kwargs):
        calls.append(dict(kwargs))
        return real(**kwargs)

    monkeypatch.setattr(module, "load_codex_quota_observations", counting)
    module.build_codex_source_state(
        _context(module, cache, stats), data_version="one-load")
    bounded = [
        call for call in calls
        if call.get("max_rows") == module.DASHBOARD_QUOTA_OBSERVATION_LIMIT
    ]
    assert len(bounded) == 1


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


def test_quota_generation_change_does_not_invalidate_accounting_aggregates(
    source_env, monkeypatch,
):
    """Global quota/stat movement stays outside accounting cache semantics."""
    _ns, cache, stats, module = source_env
    import _lib_snapshot_cache

    _lib_snapshot_cache.reset_codex_accounting_cache_state()
    module.reset_codex_account_scope_cache()
    context = _context(module, cache, stats)
    signatures: list[object] = []
    real_period = module._cached_codex_period_view

    def recording_period(*args, **kwargs):
        if kwargs.get("cache_key") == ("parent",) and kwargs.get("kind") == "daily":
            signatures.append(kwargs.get("semantic_signature"))
        return real_period(*args, **kwargs)

    monkeypatch.setattr(module, "_cached_codex_period_view", recording_period)
    module.build_codex_source_state(
        context, data_version="codex:10:10:stats-a:semantic-stable",
    )

    template = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    assert template is not None
    row_id = template[0]
    cache.execute(
        "UPDATE codex_session_entries SET output_tokens=output_tokens+1, "
        "total_tokens=total_tokens+1 WHERE id=?",
        (row_id,),
    )
    cache.commit()
    module.build_codex_source_state(
        context, data_version="codex:11:11:stats-b:semantic-stable",
    )

    assert len(signatures) == 2
    assert signatures[0] == signatures[1]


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


def test_codex_quota_reads_are_reused_when_only_accounting_changes(
    source_env, monkeypatch,
):
    _ns, cache, stats, module = source_env
    module.reset_codex_quota_observation_cache()
    calls = {"n": 0}

    def fake_load(**_kwargs):
        calls["n"] += 1
        return ()

    monkeypatch.setattr(module, "load_codex_quota_observations", fake_load)
    # #583 S5: the memo key now carries the stats-side reuse identity, and a
    # caller that supplies no stats connection cannot establish one, so it
    # takes the cold path by contract.
    kwargs = {
        "source_root_keys": ("root-a",),
        "cache_conn": cache,
        "stats_conn": stats,
        "captured_at_or_after": START,
        "active_at": NOW,
        "max_rows": module.DASHBOARD_QUOTA_OBSERVATION_LIMIT,
    }
    assert module._cached_codex_quota_observations(**kwargs) == ()

    template = cache.execute(
        "SELECT source_path, timestamp_utc, session_id, model, input_tokens, "
        "cached_input_tokens, output_tokens, reasoning_output_tokens, "
        "total_tokens, source_root_key, conversation_key "
        "FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    cache.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        " input_tokens, cached_input_tokens, output_tokens, "
        " reasoning_output_tokens, total_tokens, source_root_key, "
        " conversation_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (template[0], 999_999, *template[1:]),
    )
    cache.commit()

    assert module._cached_codex_quota_observations(**kwargs) == ()
    assert calls == {"n": 1}


def test_codex_cache_report_rebuilds_only_the_changed_day(
    source_env, monkeypatch,
):
    """A one-day delta must not re-fold the complete cache-report window."""
    ns, _cache, _stats, _module = source_env
    module = sys.modules["_cctally_dashboard_sources"]
    crk = ns["_load_sibling"]("_lib_cache_report")
    module.reset_codex_account_scope_cache()

    def entry(cache_id: int, days_ago: int):
        return SimpleNamespace(
            timestamp=NOW - dt.timedelta(days=days_ago, minutes=cache_id),
            model="gpt-5", input_tokens=100, cached_input_tokens=80,
            output_tokens=10, reasoning_output_tokens=2, total_tokens=110,
            source_root_key="root", source_path=f"/r/{cache_id // 10}.jsonl",
            project_key="project", project_label="project",
            account_key="account", conversation_key="conversation",
            cost_usd=0.01, cache_entry_id=cache_id,
        )

    values = tuple(
        entry(index, 1 if index <= 50 else 2) for index in range(1, 101)
    )
    kwargs = dict(
        metadata={}, now_utc=NOW, display_tz_name="UTC", speed="standard",
        cache_key=("bounded-day",), semantic_signature=("stable",),
    )
    module._codex_cache_report_wire(values, **kwargs)

    folded_sizes: list[int] = []
    real_aggregate = crk._aggregate_cache_by_day

    def recording_aggregate(entries, **aggregate_kwargs):
        rows = tuple(entries)
        folded_sizes.append(len(rows))
        return real_aggregate(rows, **aggregate_kwargs)

    monkeypatch.setattr(crk, "_aggregate_cache_by_day", recording_aggregate)
    dirty_old = values[0]
    dirty_new = SimpleNamespace(
        **{
            **vars(dirty_old),
            "output_tokens": 11, "total_tokens": 111, "cost_usd": 0.02,
        }
    )
    updated = (dirty_new, *values[1:])
    module._codex_cache_report_wire(
        updated, changed_old=(dirty_old,), changed_new=(dirty_new,), **kwargs,
    )

    assert folded_sizes
    assert max(folded_sizes) < len(values)


def test_id_stable_accounting_change_invalidates_dispatch_not_public_version(
    source_env,
):
    """The ledger leaves idle reuse without changing envelope version bytes."""
    _ns, cache, stats, _module = source_env
    import _cctally_tui
    import _lib_snapshot_cache

    before = _lib_snapshot_cache.compute_signature(
        cache, stats, generation=7, codex_stats_digest="stats",
    )
    row_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "UPDATE codex_session_entries SET output_tokens=output_tokens+1, "
        "total_tokens=total_tokens+1 WHERE id=?",
        (row_id,),
    )
    cache.commit()
    after = _lib_snapshot_cache.compute_signature(
        cache, stats, generation=7, codex_stats_digest="stats",
    )

    assert after.max_codex_id == before.max_codex_id
    assert (
        after.codex_accounting_mutation_seq
        == before.codex_accounting_mutation_seq + 1
    )
    assert after != before
    assert _cctally_tui._snapshot_data_version(after) == (
        _cctally_tui._snapshot_data_version(before)
    )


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


def test_incremental_session_splice_preserves_equal_timestamp_order(
    source_env,
):
    # The fixture loads the script: alone, or first on an xdist worker,
    # `_lib_aggregators` raised `KeyError: 'cctally'` without it.
    _ns, _cache, _stats, module = source_env
    from _lib_jsonl import CodexEntry

    module.reset_codex_account_scope_cache()

    def entry(path: str, cache_id: int, output: int) -> CodexEntry:
        return CodexEntry(
            timestamp=NOW - dt.timedelta(hours=1),
            session_id=f"session-{cache_id}", model="gpt-5",
            input_tokens=10, cached_input_tokens=2,
            output_tokens=output, reasoning_output_tokens=1,
            total_tokens=13 + output, source_path=path,
            cost_usd=float(cache_id), cache_entry_id=cache_id,
            source_root_key="root-a",
        )

    dirty_old = entry("/rollouts/a.jsonl", 1, 1)
    clean = entry("/rollouts/b.jsonl", 2, 1)
    module._cached_codex_session_view(
        (dirty_old, clean), changed_old=(), changed_new=(),
        cache_key=("tie",), semantic_signature=("stable",),
        now_utc=NOW, tz_name="UTC", speed="standard",
    )
    dirty_new = replace(
        dirty_old, output_tokens=2, total_tokens=15, cost_usd=1.5,
    )
    warm = module._cached_codex_session_view(
        (dirty_new, clean), changed_old=(dirty_old,),
        changed_new=(dirty_new,), cache_key=("tie",),
        semantic_signature=("stable",), now_utc=NOW,
        tz_name="UTC", speed="standard",
    )
    cold = module.build_codex_session_view(
        (dirty_new, clean), now_utc=NOW, tz_name="UTC", speed="standard",
    )

    assert warm == cold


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


def test_failed_source_build_rolls_back_account_card_fallback_counter(
    source_env, monkeypatch,
):
    """An aborted capped-card build cannot publish an observation from itself."""
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    _ns, cache, stats, module = source_env
    module.reset_codex_source_caches()
    _decorate_codex_source(cache, stats, monkeypatch, module)
    _complete_codex_thread_metadata(cache)
    monkeypatch.setattr(module, "_CODEX_ACCOUNT_CARD_TOTALS_MAX_BYTES", 1)

    def fail_after_cards(*_args, **_kwargs):
        assert module._CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS >= 2, (
            "non-vacuity: capped account cards must fall back before failure")
        raise RuntimeError("injected post-card failure")

    monkeypatch.setattr(
        module, "_codex_account_scopes_wire", fail_after_cards)
    with pytest.raises(RuntimeError, match="injected post-card failure"):
        module.build_codex_source_state(
            _context(module, cache, stats), data_version="aborted-card-build")

    observed = dict(module.codex_visible_population_cache_stats())
    assert observed["accountCardFallbackCount"] == 0
    assert observed["accountCardEntryCount"] == 0


def test_the_bounded_quota_read_is_reissued_on_every_tick(
    source_env, monkeypatch,
):
    """Which quota call sites the cross-build memo actually helps, and which not.

    #583 S5 change 1 let `_CODEX_QUOTA_OBSERVATION_CACHE` survive a source
    build. Reuse follows the key, and the key carries the caller's own
    parameters, so the two dashboard call sites behave oppositely:

    * `_build_codex_source_state` passes `captured_at_or_after=now - 35d` and
      `active_at=now`. In production `now` is the tick's wall clock
      (`bin/_cctally_tui.py`: `now_utc or dt.datetime.now(dt.timezone.utc)`),
      so both legs advance every tick, the key never matches a prior entry, and
      the bounded read is re-issued on every tick.
    * the five-hour correlation read in `_quota_read_model` passes a
      block-derived `captured_at_or_after` and no `active_at`, so its key does
      not move with the clock and it does reuse across builds.

    Both builds below therefore advance the clock, because a pinned `now_utc`
    would make the bounded read reuse for a reason production never supplies.

    Measured on a copy of the real store (276,391 retained Codex quota rows),
    warm, five samples after one untimed warm-up: the bounded read costs 222.5
    ms median (range 210.7-231.3) and is paid on every tick; the five-hour read
    costs 209.6 ms median (range 205.5-216.1) for the newest live weekly block
    and is paid once. Making the bounded read reusable would need a memoizable
    superset, which `load_codex_quota_observations` cannot supply — see the
    constraint recorded at its call site in
    `bin/_cctally_dashboard_sources.py`.
    """
    from test_dashboard_source_read_model import _cache_root_key

    ns, cache, stats, module = source_env
    calls: list[dict] = []
    real = module.load_codex_quota_observations

    def counting(**kwargs):
        calls.append(dict(kwargs))
        return real(**kwargs)

    monkeypatch.setattr(module, "load_codex_quota_observations", counting)

    first_clock = NOW
    second_clock = NOW + dt.timedelta(seconds=1)
    module.build_codex_source_state(
        _context(module, cache, stats, now_utc=first_clock),
        data_version="tick-one")
    module.build_codex_source_state(
        _context(module, cache, stats, now_utc=second_clock),
        data_version="tick-two")

    bounded = [
        call for call in calls
        if call.get("max_rows") == module.DASHBOARD_QUOTA_OBSERVATION_LIMIT
    ]
    assert len(bounded) == 2, (
        "the bounded read is a function of the tick instant, so each build "
        f"must issue exactly one; saw {len(bounded)} across two builds"
    )
    assert {call["active_at"] for call in bounded} == {
        first_clock, second_clock,
    }, "each build's bounded read must carry its own tick instant"


def test_the_clock_free_quota_key_survives_a_source_build(
    source_env, monkeypatch,
):
    """The half of #583 S5 change 1 that does deliver: a key with no wall clock.

    The five-hour correlation read in `_quota_read_model` passes a
    block-derived `captured_at_or_after`, no `active_at` and no row cap, so its
    key does not move between ticks and the memo carries its result across
    source builds. That is the reuse the removal of
    `reset_codex_quota_observation_cache()` from `_build_codex_source_state`
    bought; restoring that clear fails this test. Its twin above states the
    other half, which is that the bounded read cannot benefit.
    """
    from test_dashboard_source_read_model import _cache_root_key

    ns, cache, stats, module = source_env
    calls: list[dict] = []
    real = module.load_codex_quota_observations

    def counting(**kwargs):
        calls.append(dict(kwargs))
        return real(**kwargs)

    monkeypatch.setattr(module, "load_codex_quota_observations", counting)
    correlation = dict(
        source_root_keys={_cache_root_key(cache)},
        cache_conn=cache,
        stats_conn=stats,
        captured_at_or_after=START,
    )
    module._cached_codex_quota_observations(**correlation)
    assert len(calls) == 1, (
        "non-vacuity: the first clock-free read must reach the loader")

    module.build_codex_source_state(
        _context(module, cache, stats, now_utc=NOW + dt.timedelta(seconds=2)),
        data_version="intervening-tick")
    resumed = len(calls)
    module._cached_codex_quota_observations(**correlation)
    assert len(calls) == resumed, (
        "the clock-free key must survive an intervening source build; "
        f"{len(calls) - resumed} extra load(s) were issued"
    )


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


@pytest.mark.parametrize("mutation", QUOTA_MUTATIONS)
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


def _derived_stats_identity(module, stats):
    return (
        module.codex_stats_digest(stats),
        module.accounts_identity_digest(stats),
        module.claude_stats_digest(stats),
    )


def test_a_supplied_stats_identity_equals_the_derived_one(source_env):
    """The two ways of obtaining the identity must produce the SAME tuple.

    If they did not, a build that supplies the digests and one that derives
    them would compute different memo keys for the same evidence and would
    never share an entry — the reuse would silently stop working rather than
    fail. This is the assertion that makes threading them through safe.
    """
    ns, cache, stats, module = source_env
    derived = module._codex_quota_reuse_identity(cache, stats)
    supplied = module._codex_quota_reuse_identity(
        cache, stats, stats_identity=_derived_stats_identity(module, stats))
    assert derived is not None, "non-vacuity: the identity must resolve"
    assert supplied == derived


def test_a_supplied_stats_identity_derives_no_digest(source_env, monkeypatch):
    """Spec §2.1 item 1: the digests are REUSED, not recomputed per memo call.

    The three helpers issue twelve stats.db statements per derivation, several
    of them whole-relation scans with an ORDER BY, plus one filesystem read per
    configured provider root, and a decorated build reaches the memo once per
    account scope.
    """
    ns, cache, stats, module = source_env
    derived: list[str] = []

    for name in (
        "codex_stats_digest", "accounts_identity_digest", "claude_stats_digest",
    ):
        real = getattr(module, name)

        def counting(conn, _name=name, _real=real):
            derived.append(_name)
            return _real(conn)

        monkeypatch.setattr(module, name, counting)

    module._codex_quota_reuse_identity(cache, stats)
    assert derived, "non-vacuity: the derived path must compute the digests"

    derived.clear()
    module._codex_quota_reuse_identity(
        cache, stats,
        stats_identity=("codex-digest", "accounts-digest", "claude-digest"),
    )
    assert derived == [], (
        f"a supplied identity still derived {derived}")


def test_the_derived_stats_identity_runs_the_projection_gate(
    source_env, monkeypatch,
):
    """P2-1: `codex_stats_digest` reads two projection relations.

    Its read site is classified `gate_at_caller`, so every caller that derives
    it must run `assert_projection_readable` first. An incomplete projection
    yields no identity — the fail-safe for a cache key is a cold read, not a
    stale hit and not a raise.
    """
    ns, cache, stats, module = source_env
    import _cctally_quota

    assert "_cctally_dashboard_sources.py::_codex_quota_reuse_identity" in (
        _cctally_quota.PROJECTION_GATE_CALLERS[
            "_lib_dashboard_sources.py::<module>::quota_projection_state"]
    ), "the new caller must be named in the classification"

    derived: list[str] = []
    real_digest = module.codex_stats_digest

    def counting_digest(conn):
        derived.append("codex_stats_digest")
        return real_digest(conn)

    def incomplete(_conn):
        raise _cctally_quota.QuotaProjectionIncomplete("incomplete")

    monkeypatch.setattr(module, "codex_stats_digest", counting_digest)
    monkeypatch.setattr(module, "assert_projection_readable", incomplete)

    assert module._codex_quota_reuse_identity(cache, stats) is None
    assert derived == [], (
        "the digest was derived over an unreadable projection")
    # A caller that supplies the identity has already gated for itself, so it
    # is not gated a second time here.
    assert module._codex_quota_reuse_identity(
        cache, stats, stats_identity=("a", "b", "c"),
    ) is not None


@pytest.mark.parametrize("mutation", QUOTA_MUTATIONS)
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


def test_the_cold_reset_covers_every_cache_the_build_checkpoints(source_env):
    """The cold reference and the build's checkpoint are ONE set.

    A cold reset that misses a cache is not detectable from a passing
    warm-versus-cold comparison — the comparison simply becomes weaker. This
    asserts they are the same objects, so the two lists cannot drift.
    """
    ns, cache, stats, module = source_env
    caches = module._codex_source_caches()
    assert len(caches) == 12, caches
    assert module._CODEX_VISIBLE_POPULATION_CACHE in caches
    assert module._CODEX_ACCOUNT_CARD_TOTALS_CACHE in caches
    # #872: the derived-layer coherence record is checkpointed with the
    # caches it describes, and the quota memo stays first for the reset's
    # `[1:]` slice.
    assert module._CODEX_DERIVED_COHERENCE in caches
    assert caches[0] is module._CODEX_QUOTA_OBSERVATION_CACHE
    module.build_codex_source_state(
        _context(module, cache, stats), data_version="warm")
    assert any(caches), "non-vacuity: a build must populate at least one cache"
    module.reset_codex_source_caches()
    assert not any(caches), (
        "reset_codex_source_caches left a checkpointed cache populated")
    assert module._CODEX_DERIVED_COHERENCE.get("state") is None, (
        "the coherence record survived the cold reset")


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


def test_legacy_account_scope_reset_clears_the_new_source_caches(source_env):
    """Existing cold-parity callers must not retain either #681 generation."""
    _ns, _cache, _stats, module = source_env
    module._CODEX_VISIBLE_POPULATION_CACHE["sentinel"] = object()
    module._CODEX_ACCOUNT_CARD_TOTALS_CACHE["sentinel"] = (object(), {})
    module._CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS = 3

    module.reset_codex_account_scope_cache()

    assert module._CODEX_VISIBLE_POPULATION_CACHE == {}
    assert module._CODEX_ACCOUNT_CARD_TOTALS_CACHE == {}
    assert module._CODEX_ACCOUNT_CARD_TOTALS_FALLBACKS == 0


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


LEDGER_MUTATIONS = ("ledger_prune", "ledger_sequence_reset")


@pytest.mark.parametrize("mutation", LEDGER_MUTATIONS)
def test_warm_reuse_equals_cold_rebuild_after_a_ledger_mutation(
    source_env, mutation,
):
    """Criterion 10's ledger prune and cursor gap.

    `prune_ledger_through` deletes consumed `quota_window_change_log` rows in
    the transaction that commits the projection, so a prune is ORDINARY and the
    reuse identity must not be disturbed by it — the evidence did not change.
    A cursor gap is the harder case: `sqlite_sequence` is what retains the
    high-water value the identity reads, and clearing it sends that leg
    BACKWARDS, which is the one way a later state could collide with an earlier
    key. Both are asserted against a cold rebuild rather than against a moved
    signal, because the question here is whether the served value is right.
    """
    ns, cache, stats, module = source_env

    module.build_codex_source_state(
        _context(module, cache, stats), data_version="warm-seed")
    cache.execute("DELETE FROM quota_window_change_log")
    if mutation == "ledger_sequence_reset":
        cache.execute(
            "DELETE FROM sqlite_sequence WHERE name='quota_window_change_log'")
    cache.commit()
    warm = module.build_codex_source_state(
        _context(module, cache, stats), data_version="after-ledger")

    module.reset_codex_source_caches()
    cold = module.build_codex_source_state(
        _context(module, cache, stats), data_version="after-ledger")

    assert _content(warm) == _content(cold), (
        f"warm reuse diverged from a cold rebuild after {mutation}")


#: Two distinguishable values per `load_codex_quota_observations` parameter,
#: used to prove the memo key reads that parameter. A parameter absent from
#: this table fails the test below rather than being skipped, so adding a
#: loader parameter forces a decision about whether the key must carry it.
QUOTA_LOADER_VALUE_PAIRS = {
    "source_root_keys": (("root-a",), ("root-b",)),
    "captured_at_or_after": (START, START + dt.timedelta(hours=1)),
    "active_at": (NOW, NOW + dt.timedelta(hours=1)),
    "max_rows": (10, 20),
    "physical_signatures": ({"sig": "one"}, {"sig": "two"}),
    "canonical_resets_between": ((START, NOW), (START, NOW + dt.timedelta(hours=1))),
    "physical_groups": (
        [("root-a", "primary", "limit", 300, "2026-08-01T00:00:00+00:00")],
        [("root-a", "primary", "limit", 300, "2026-08-02T00:00:00+00:00")],
    ),
    "latest_per_identity": (False, True),
    "withhold_during_recovery": (False, True),
    # #888 S2 item 3: an accumulator is filled by the read itself, so a call
    # carrying one bypasses the memo instead of keying on it.
    "selection_deadline": (None, SimpleNamespace(consider=lambda _at: None)),
}


def test_the_quota_memo_key_covers_every_loader_parameter(
    source_env, monkeypatch,
):
    """Criterion 10's root-set and semantic-parameter axis, by mutation.

    Every parameter of `load_codex_quota_observations` changes what it returns,
    so a parameter the memo key does not read is a stale-hit waiting for the
    next caller to use it. Asserted against the KEY CONSTRUCTION in
    `_cached_codex_quota_observations` rather than against a literal set of
    names, because a name-set comparison passes unchanged when a term is
    deleted from the key: it never reads the key. Two calls differing only in
    one parameter must reach the loader twice.

    The parameter list comes from the loader's own signature, so a new
    parameter fails this test until it is both keyed and given a value pair
    above.
    """
    import inspect
    import _cctally_quota

    _ns, cache, stats, module = source_env
    parameters = set(inspect.signature(
        _cctally_quota.load_codex_quota_observations).parameters)
    # `cache_conn` is the memo's own connection input rather than a query
    # parameter: the key carries the connection's `main` database path.
    parameters.discard("cache_conn")
    # `withheld_reason_out` (#973 A3-3) is an output channel, not a query
    # parameter: it changes nothing the loader returns, and the memo never
    # serves a withheld read (it returns before the key is built), so a hit
    # has no reason to report.
    parameters.discard("withheld_reason_out")
    assert parameters == set(QUOTA_LOADER_VALUE_PAIRS), (
        "the loader's parameters and this test's value table disagree; add a "
        "value pair for a new parameter (and key on it) or drop a removed one: "
        f"{sorted(parameters ^ set(QUOTA_LOADER_VALUE_PAIRS))}"
    )

    calls: list[dict] = []

    def counting(**kwargs):
        calls.append(dict(kwargs))
        return ()

    monkeypatch.setattr(module, "load_codex_quota_observations", counting)
    base = {
        "cache_conn": cache,
        "stats_conn": stats,
        **{name: pair[0] for name, pair in QUOTA_LOADER_VALUE_PAIRS.items()},
    }

    # Non-vacuity: the memo must actually be reusing under this fixture, or
    # every per-parameter assertion below would hold for the unrelated reason
    # that nothing is ever memoized.
    module.reset_codex_quota_observation_cache()
    calls.clear()
    module._cached_codex_quota_observations(**base)
    module._cached_codex_quota_observations(**base)
    assert len(calls) == 1, (
        "non-vacuity: two identical calls must reuse one load, otherwise a "
        f"key term could be deleted undetected; saw {len(calls)} loads")

    for name, (_first, second) in sorted(QUOTA_LOADER_VALUE_PAIRS.items()):
        module.reset_codex_quota_observation_cache()
        calls.clear()
        module._cached_codex_quota_observations(**base)
        module._cached_codex_quota_observations(**{**base, name: second})
        assert len(calls) == 2, (
            f"`{name}` is absent from the memo key in "
            "`_cached_codex_quota_observations`, so two calls differing only "
            f"in it shared an entry; saw {len(calls)} load(s)"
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


def test_account_cards_add_no_accounting_reads_to_a_source_build(
    source_env, monkeypatch,
):
    """Exactly ONE merged accounting population load over the WHOLE build.

    Counted over the build rather than inside `_codex_accounts_wire`, because
    counting inside would pass if the per-account reads were merely hoisted
    into its caller. Counted as an ABSOLUTE number rather than as "no read
    carries an `account_key`", because that weaker form passes at any number of
    merged reads: it cannot see a second full-range population load standing
    beside the one the build already holds, which is exactly what the card
    population added (#583 S5 criterion 3).

    A merged population load is a full-range read carrying neither an account
    nor a root predicate, from either reader — `load_qualified_codex_entries`
    on the normal path, `load_cached_rooted_codex_accounting_entries` on the
    `metadata_incomplete` fallback. The hero cycle read is scoped by
    `source_root_keys` and is deliberately not one of them.
    """
    ns, cache, stats, module = source_env
    account_keys = _decorate_codex_source(cache, stats, monkeypatch, module)
    state, rooted, qualified = _build_counting_accounting_reads(
        module, monkeypatch, cache, stats)
    _assert_one_merged_accounting_load(state, rooted, qualified, account_keys)
    # This fixture reaches the `metadata_incomplete` fallback, so both readers
    # above resolve to the ROOTED one. Its qualified twin below covers the path
    # a healthy dashboard takes.
    assert not [
        call for call in qualified if call["source_identities"] is None
    ], "this case is the rooted fallback; see the qualified twin below"


def _build_counting_accounting_reads(module, monkeypatch, cache, stats):
    """Run one source build with both accounting readers counted."""
    rooted: list[dict] = []
    qualified: list[dict] = []
    real_rooted = module.load_cached_rooted_codex_accounting_entries
    real_qualified = module.load_qualified_codex_entries

    def counting_rooted(*args, **kwargs):
        rooted.append({
            "reader": "rooted",
            "account_key": kwargs.get("account_key"),
            "source_root_keys": kwargs.get("source_root_keys"),
            "start": args[0] if args else kwargs.get("start"),
        })
        return real_rooted(*args, **kwargs)

    def counting_qualified(*args, **kwargs):
        qualified.append({
            "reader": "qualified",
            "source_identities": kwargs.get("source_identities"),
            "start": args[0] if args else kwargs.get("start"),
        })
        return real_qualified(*args, **kwargs)

    monkeypatch.setattr(
        module, "load_cached_rooted_codex_accounting_entries", counting_rooted)
    monkeypatch.setattr(
        module, "load_qualified_codex_entries", counting_qualified)
    state = module.build_codex_source_state(
        _context(module, cache, stats), data_version="cards")
    return state, rooted, qualified


def _assert_one_merged_accounting_load(state, rooted, qualified, account_keys):
    per_account = [
        call["account_key"] for call in rooted
        if call["account_key"] is not None
    ]
    # Non-vacuity, two ways: the build must have reached the decorated card
    # surface at all, and it must have read accounting at least once.
    assert {card["accountKey"] for card in state.data["accounts"]} >= set(
        account_keys), state.data["accounts"]
    assert rooted or qualified, (
        "non-vacuity: the build must load accounting at least once")
    assert per_account == [], (
        f"{len(per_account)} per-account accounting read(s) survived: {per_account}"
    )
    merged = [
        call for call in rooted
        if call["account_key"] is None and call["source_root_keys"] is None
    ] + [
        call for call in qualified if call["source_identities"] is None
    ]
    assert len(merged) == 1, (
        f"the build performed {len(merged)} merged accounting population "
        f"load(s) where criterion 3 allows exactly one: {merged}"
    )


def test_account_cards_add_no_accounting_reads_on_the_qualified_path(
    source_env, monkeypatch,
):
    """The same bound on the path a healthy dashboard actually takes.

    Its twin above reaches the `metadata_incomplete` fallback, where the card
    population and the build's own population come from ONE reader and are
    literally the same query. On this path they come from two different readers
    — `load_qualified_codex_entries` for the build and, before this change,
    `load_cached_rooted_codex_accounting_entries` for the cards — so reusing
    one for the other is a claim about reader equivalence that the fallback
    case cannot test.
    """
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    ns, cache, stats, module = source_env
    account_keys = _decorate_codex_source(cache, stats, monkeypatch, module)
    seeded = _complete_codex_thread_metadata(cache)
    assert seeded, (
        "non-vacuity: the fixture must have lacked thread metadata to seed")
    state, rooted, qualified = _build_counting_accounting_reads(
        module, monkeypatch, cache, stats)
    assert [
        call for call in qualified if call["source_identities"] is None
    ], "non-vacuity: this case must reach the QUALIFIED reader"
    _assert_one_merged_accounting_load(state, rooted, qualified, account_keys)


class _CountingPopulation:
    """An accounting population that records how often it is walked.

    `_codex_accounts_wire` receives a sequence and never indexes it, so a
    wrapper that counts `__iter__` measures exactly the number of end-to-end
    passes over the population.
    """

    def __init__(self, rows):
        self._rows = tuple(rows)
        self.walks = 0

    def __iter__(self):
        self.walks += 1
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)


def _population_walks_for_account_count(cache, stats, module, count):
    """Build the account cards for `count` accounts; return (walks, cards)."""
    from test_dashboard_accounts_wire import (
        _insert_account_accounting_row,
        _seed_codex_accounts,
    )
    from test_dashboard_source_read_model import _cache_root_key

    root = _cache_root_key(cache)
    stats.execute("DELETE FROM accounts WHERE provider='codex'")
    # Only this helper's own rows, so the corpus row it clones its template from
    # survives a second call at a different account count.
    cache.execute(
        "DELETE FROM codex_session_entries WHERE source_path LIKE '/cached/acct-%'")
    keys = [f"{index:032x}" for index in range(1, count + 1)]
    _seed_codex_accounts(stats, [
        dict(account_key=key, email=f"a{index}@x.com", label=f"acct{index}",
             plan_type="pro")
        for index, key in enumerate(keys)
    ])
    for index, key in enumerate(keys):
        _insert_account_accounting_row(
            cache, root=root, account_key=key,
            timestamp=NOW - dt.timedelta(hours=index + 1),
            session_id=f"s-{index}", line_offset=98_000 + index)
    # The sentinel bucket too, so the branch that decides its existence over the
    # whole population is exercised at both account counts.
    _insert_account_accounting_row(
        cache, root=root, account_key="unattributed",
        timestamp=NOW - dt.timedelta(hours=1), session_id="s-sentinel",
        line_offset=98_900)
    cache.commit()

    population = _CountingPopulation(
        module.load_cached_rooted_codex_accounting_entries(
            START, NOW + dt.timedelta(microseconds=1),
            speed="standard", cache_conn=cache,
        )
    )
    cards, _cycles, _certificate = module._codex_accounts_wire(
        _context(module, cache, stats),
        quota_observations=(),
        cycles=[],
        accounting_start=START,
        accounting_end=NOW + dt.timedelta(microseconds=1),
        population=population,
    )
    return population.walks, cards


def test_the_card_population_is_walked_independently_of_account_count(
    source_env, monkeypatch,
):
    """#583 S5 spec §2.2: ONE population pass, then per-card filtering.

    The spec states that the population is partitioned "once in encounter
    order" and that the function's work is "one population pass plus per-card
    filtering, independent of account count". Filtering the whole population
    once per card satisfies the read bound in criterion 3 — the reads are gone
    either way — while leaving the in-memory work proportional to account count
    times population size.

    Asserted as an absolute count rather than as "the two counts are equal",
    because equality alone is satisfied by any implementation whose per-card
    work happens to be constant in the account count for this fixture, and a
    growing count is the shape the spec forbids.
    """
    _ns, cache, stats, module = source_env
    small_walks, small_cards = _population_walks_for_account_count(
        cache, stats, module, 2)
    large_walks, large_cards = _population_walks_for_account_count(
        cache, stats, module, 20)
    # Non-vacuity: the account count really did grow by an order of magnitude,
    # and every account really did get a card.
    assert len(small_cards) == 3, small_cards
    assert len(large_cards) == 21, len(large_cards)
    assert small_walks == 1, (
        f"the 2-account build walked the population {small_walks} times")
    assert large_walks == 1, (
        f"the 20-account build walked the population {large_walks} times; the "
        "work must not grow with the account count"
    )


def test_undecorated_narrow_build_does_not_read_unused_card_population(
    source_env, monkeypatch,
):
    """An undecorated provider has no account cards, so it needs no wide read."""
    from test_dashboard_accounts_wire import _complete_codex_thread_metadata

    _ns, cache, stats, module = source_env
    _complete_codex_thread_metadata(cache)
    narrow_start = NOW - dt.timedelta(days=1)
    real_load = module.load_cached_rooted_codex_accounting_entries

    def reject_unused_wide_read(start, *args, **kwargs):
        if start < narrow_start:
            raise AssertionError("unused account-card population was loaded")
        return real_load(start, *args, **kwargs)

    monkeypatch.setattr(
        module, "load_cached_rooted_codex_accounting_entries",
        reject_unused_wide_read,
    )
    state = module.build_codex_source_state(
        module.DashboardReadContext(
            cache_conn=cache,
            stats_conn=stats,
            range_start=narrow_start,
            now_utc=NOW,
            display_tz_name="UTC",
        ),
        data_version="undecorated-narrow",
    )

    assert state.availability != "unavailable"
    assert "accounts" not in state.data


def test_healthy_codex_cycle_does_not_depend_on_accounting_existence_probe(
    source_env, monkeypatch,
):
    """The existence probe is relevant only when no native cycle resolves."""
    _ns, cache, stats, module = source_env
    root = str(cache.execute(
        "SELECT source_root_key FROM codex_source_roots ORDER BY 1 LIMIT 1"
    ).fetchone()[0])
    cycle = module.CodexCycleBoundary(
        window_minutes=10_080,
        start_at=NOW - dt.timedelta(days=7),
        resets_at=NOW + dt.timedelta(days=1),
        source_root_keys=(root,),
    )
    monkeypatch.setattr(
        module, "_resolve_codex_weekly_cycle", lambda *_args: [cycle])
    rooted_starts: list[dt.datetime] = []
    real_rooted = module.load_cached_rooted_codex_accounting_entries

    def recording_rooted(start, *args, **kwargs):
        rooted_starts.append(start)
        return real_rooted(start, *args, **kwargs)

    monkeypatch.setattr(
        module, "load_cached_rooted_codex_accounting_entries",
        recording_rooted,
    )
    narrow_context = module.DashboardReadContext(
        cache_conn=cache,
        stats_conn=stats,
        range_start=NOW - dt.timedelta(days=1),
        now_utc=NOW,
        display_tz_name="UTC",
    )
    baseline = module.build_codex_source_state(
        narrow_context, data_version="healthy-cycle-baseline")
    assert baseline.data["hero"]["cycle"] is not None, (
        "non-vacuity: the fixture must resolve a healthy native cycle")
    assert cycle.start_at in rooted_starts, (
        "non-vacuity: a healthy cycle earlier than the requested range must "
        "capture its exact accounting prefix")

    def fail_unused_probe(**_kwargs):
        raise AssertionError("healthy cycle consulted accounting existence")

    monkeypatch.setattr(
        module, "has_cached_codex_accounting_entries", fail_unused_probe)
    state = module.build_codex_source_state(
        narrow_context, data_version="healthy-cycle-probe")

    assert state.data["hero"]["cycle"] is not None


def test_unresolved_codex_cycle_still_surfaces_accounting_probe_failure(
    source_env, monkeypatch,
):
    """Deferral must not swallow the probe fault on its live branch."""
    _ns, cache, stats, module = source_env
    monkeypatch.setattr(
        module, "_resolve_codex_weekly_cycle", lambda *_args: [])

    def fail_live_probe(**_kwargs):
        raise AssertionError("live unresolved-cycle accounting probe failed")

    monkeypatch.setattr(
        module, "has_cached_codex_accounting_entries", fail_live_probe)
    with pytest.raises(AssertionError, match="live unresolved-cycle"):
        module.build_codex_source_state(
            _context(module, cache, stats), data_version="unresolved-probe")


def test_optimized_claude_project_failure_keeps_daily_leg_available(
    source_env, monkeypatch,
):
    """Captured rows remain sufficient for daily when only projects fail."""
    ns, cache, _stats, _module = source_env
    dashboard = sys.modules["_cctally_dashboard"]
    tui = ns["_cctally_tui"]
    dashboard.reset_claude_range_aggregate_memo()
    max_id, mutation_seq = dashboard._shared_range_entry_signature(cache)
    capture = dashboard.capture_cached_claude_range_aggregates(
        cache,
        shared_start=START,
        shared_end_exclusive=NOW + dt.timedelta(microseconds=1),
        display_tz=dt.timezone.utc,
        max_entry_id=max_id,
        entry_mutation_seq=mutation_seq,
    )

    def fail_projects(*_args, **_kwargs):
        raise RuntimeError("project-only fold fault")

    monkeypatch.setattr(dashboard, "fold_projects_over_range", fail_projects)
    payload, outcomes = tui._tui_build_claude_aggregates_from_capture(
        tui._ClaudeAggregateCapture(optimized=capture),
        now_utc=NOW,
        display_tz_name="UTC",
        legacy_labels={},
    )

    assert outcomes["projects"] == {
        "state": "failed", "code": "claude_fold_failed"}
    assert outcomes["daily"] == {"state": "ok"}
    assert payload["daily"]
    assert "projects" not in payload
    assert dashboard._CLAUDE_RANGE_AGGREGATE_MEMO["state"] is None, (
        "a partial fold must not publish a half-valid incremental memo")


def test_a_clock_bearing_quota_read_establishes_no_identity(
    source_env, monkeypatch,
):
    """A key that cannot match must not be paid for (#583 S5 P3-1).

    `resolve_codex_cycle_detail_identity` and the source build's bounded read
    both carry `active_at=<this request's instant>` and a `now`-derived
    `captured_at_or_after`, so neither can ever read a retained entry. Both go
    through `memoize=False` instead of asking the memo, because establishing an
    identity costs twelve stats.db statements plus one filesystem read per
    configured provider root whenever the caller supplies no `stats_identity` —
    which is exactly the share path and this per-request route — and retaining
    a result nobody can hit also evicts the clock-free entries that do reuse.
    """
    from test_dashboard_source_read_model import _cache_root_key

    _ns, cache, stats, module = source_env
    root = _cache_root_key(cache)
    identities: list = []
    real_identity = module._codex_quota_reuse_identity

    def counting(*args, **kwargs):
        identities.append(kwargs.get("stats_identity"))
        return real_identity(*args, **kwargs)

    monkeypatch.setattr(module, "_codex_quota_reuse_identity", counting)
    module.reset_codex_quota_observation_cache()

    module.resolve_codex_cycle_detail_identity(
        cache, source_root_keys=(root,), now_utc=NOW, stats_conn=stats)
    assert identities == [], (
        "the cycle-detail route established a reuse identity for a key that "
        "carries its own request instant and so can never match")
    assert not module._CODEX_QUOTA_OBSERVATION_CACHE, (
        "the cycle-detail route retained an entry nobody can hit")

    # Non-vacuity: the same memo DOES establish an identity, and does retain,
    # for a key with no clock in it.
    module._cached_codex_quota_observations(
        source_root_keys={root}, cache_conn=cache, stats_conn=stats,
        captured_at_or_after=START,
    )
    assert identities, (
        "non-vacuity: a clock-free key must still be keyed and retained")
    assert module._CODEX_QUOTA_OBSERVATION_CACHE

    module.build_codex_source_state(
        _context(module, cache, stats), data_version="clock-bearing")
    retained_bounded = [
        key for key in module._CODEX_QUOTA_OBSERVATION_CACHE
        if module.DASHBOARD_QUOTA_OBSERVATION_LIMIT in key
    ]
    assert retained_bounded == [], (
        "the build retained its bounded read, whose key carries the tick "
        "instant and cannot be hit by the next build")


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


def test_a_second_doctor_gather_reuses_the_quota_observation_population(
    monkeypatch, tmp_path,
):
    """Two gathers over unmoved quota evidence load the population once.

    This is the whole of change 3's work bound. It counts population SELECTs on
    the doctor's OWN connections across two complete gathers, because a single
    gather cannot distinguish "loaded once" from "loaded once per gather", and
    the cost being removed is paid once per doctor TTL expiry rather than once
    per process.
    """
    import _cctally_doctor

    ns, now = _doctor_store(monkeypatch, tmp_path)
    statements = _count_quota_population_reads(monkeypatch)

    first = _cctally_doctor.doctor_gather_state(now_utc=now)
    after_first = len(_population_selects(statements))
    assert after_first > 0, (
        "non-vacuity: the first gather must load the quota population")
    assert first.codex_quota_windows, (
        "non-vacuity: the fixture must produce quota windows to summarise")

    second = _cctally_doctor.doctor_gather_state(now_utc=now)
    assert len(_population_selects(statements)) == after_first, (
        f"the second gather issued "
        f"{len(_population_selects(statements)) - after_first} extra quota "
        "population read(s) while the evidence was unmoved"
    )
    assert second.codex_quota_windows == first.codex_quota_windows


def test_reused_doctor_quota_inputs_equal_a_forced_fresh_gather_at_the_same_now(
    monkeypatch, tmp_path,
):
    """Reuse versus a completely fresh gather at an identical instant.

    Comparing two gathers taken at different instants would differ in the
    time-derived fields alone and prove nothing, so `now_utc` is pinned and the
    fresh arm is forced cold through `force_cold_inputs`.
    """
    import _cctally_doctor

    ns, now = _doctor_store(monkeypatch, tmp_path)

    _cctally_doctor.doctor_gather_state(now_utc=now)          # populate
    warm = _cctally_doctor.doctor_gather_state(now_utc=now)    # served reused
    fresh = _cctally_doctor.doctor_gather_state(
        now_utc=now, force_cold_inputs=True)

    assert warm.codex_quota_windows == fresh.codex_quota_windows
    assert warm.codex_quota_windows, "non-vacuity: the comparison is not empty"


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


def _quota_mutations():
    """Every write path that can change the doctor's quota probe rows.

    Direction D-2 / Preserve 2 (#270): a reuse signal owes an enumerated,
    EXECUTABLE matrix. A signal that silently fails to move is the #270 failure
    class with its detector removed, and prose cannot catch it.

    Each entry is `(name, mutate(conn), changes_rows)`. `changes_rows` records
    whether the mutation must also change the rendered windows, which separates
    "the signal moved" from "the signal moved for a reason" -- a signal that
    moves on everything is as useless as one that moves on nothing.
    """
    def insert_row(conn):
        from test_doctor_quota_summary import _seed_observation, NOW as DNOW
        _seed_observation(
            conn, root="brand-new", limit="weekly", line_offset=90001,
            captured_at=DNOW - dt.timedelta(minutes=5),
            resets_at=DNOW + dt.timedelta(days=4), percent=77.0,
        )

    def delete_rows(conn):
        conn.execute(
            "DELETE FROM quota_window_snapshots WHERE source_root_key='retired'")

    def update_semantic_column(conn):
        conn.execute(
            "UPDATE quota_window_snapshots SET captured_at_utc=? "
            "WHERE source_root_key='live'",
            ("2026-07-20T11:59:00+00:00",),
        )

    def bump_attribution_revision(conn):
        conn.execute(
            "INSERT INTO cache_meta (key, value) VALUES "
            "('codex_window_attribution_revision', '99') "
            "ON CONFLICT(key) DO UPDATE SET value='99'")

    return (
        ("insert", insert_row, True),
        ("delete", delete_rows, True),
        ("semantic_update", update_semantic_column, True),
        ("attribution_revision", bump_attribution_revision, False),
    )


@pytest.mark.parametrize(
    "name,mutate,changes_rows",
    _quota_mutations(),
    ids=[entry[0] for entry in _quota_mutations()],
)
def test_every_quota_mutation_moves_the_doctor_reuse_signal(
    monkeypatch, tmp_path, name, mutate, changes_rows,
):
    import _cctally_doctor

    ns, now = _doctor_store(monkeypatch, tmp_path)
    statements = _count_quota_population_reads(monkeypatch)

    before_state = _cctally_doctor.doctor_gather_state(now_utc=now)
    signal_before = _cctally_doctor._codex_quota_observation_signal()
    assert signal_before is not None, (
        "non-vacuity: the fixture must establish a reuse signal at all, or "
        "every arm of this matrix would pass by taking the cold path anyway")

    baseline_reads = len(_population_selects(statements))
    _cctally_doctor.doctor_gather_state(now_utc=now)
    assert len(_population_selects(statements)) == baseline_reads, (
        "non-vacuity: without a mutation the population must be reused, or "
        "this test cannot tell a moved signal from an absent memo")

    conn = ns["open_cache_db"]()
    try:
        mutate(conn)
        conn.commit()
    finally:
        conn.close()

    signal_after = _cctally_doctor._codex_quota_observation_signal()
    assert signal_after != signal_before, (
        f"the {name} write path did not move the doctor's quota reuse signal")

    after_state = _cctally_doctor.doctor_gather_state(now_utc=now)
    assert len(_population_selects(statements)) > baseline_reads, (
        f"the {name} write path did not force a cold population read")

    fresh = _cctally_doctor.doctor_gather_state(
        now_utc=now, force_cold_inputs=True)
    assert after_state.codex_quota_windows == fresh.codex_quota_windows
    if changes_rows:
        assert after_state.codex_quota_windows != \
            before_state.codex_quota_windows, (
                f"the {name} arm claims to change the rendered windows and "
                "did not, so it does not discriminate")


def test_an_absent_change_ledger_establishes_no_signal(monkeypatch, tmp_path):
    """No ledger is not an idle ledger.

    An absent `quota_window_change_log` means the evidence stream this memo
    keys on does not exist, so nothing can attest that the rows are unmoved.
    The honest answer is "cannot establish identity", and the fail-safe for
    that is a cold read on every gather.
    """
    import _cctally_doctor

    ns, now = _doctor_store(monkeypatch, tmp_path)
    statements = _count_quota_population_reads(monkeypatch)
    assert _cctally_doctor._codex_quota_observation_signal() is not None, (
        "non-vacuity: the signal must exist before it is taken away")

    conn = ns["open_cache_db"]()
    try:
        conn.execute("DROP TABLE IF EXISTS quota_window_change_log")
        conn.commit()
    finally:
        conn.close()

    assert _cctally_doctor._codex_quota_observation_signal() is None

    _cctally_doctor.doctor_gather_state(now_utc=now)
    reads = len(_population_selects(statements))
    _cctally_doctor.doctor_gather_state(now_utc=now)
    assert len(_population_selects(statements)) > reads, (
        "an unestablished signal must take the cold path on every gather")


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


def test_stats_side_decoration_does_not_change_the_doctor_quota_probe(
    monkeypatch, tmp_path,
):
    """The executable form of the "no stats.db leg" decision.

    `_codex_quota_observation_signal` deliberately omits the three stats
    digests the source build's `_codex_quota_reuse_identity` carries, on the
    grounds that this probe publishes nothing decorated by the account
    registry. That is a claim about the code, and a comment asserting it would
    go quietly out of date the first time the probe grew such a dependency.
    So: move the account registry, confirm the digest that guards decoration
    really moved, and require the probe's rows to be unchanged AND still
    reused. If the probe ever starts rendering decoration, this fails.
    """
    import _cctally_doctor
    import _cctally_dashboard_sources as sources

    ns, now = _doctor_store(monkeypatch, tmp_path)
    statements = _count_quota_population_reads(monkeypatch)

    stats = ns["open_db"]()
    try:
        digest_before = sources.accounts_identity_digest(stats)
    finally:
        stats.close()

    before = _cctally_doctor.doctor_gather_state(now_utc=now)
    reads = len(_population_selects(statements))
    _cctally_doctor.doctor_gather_state(now_utc=now)
    assert len(_population_selects(statements)) == reads, (
        "non-vacuity: the population must be reused before the mutation")

    stats = ns["open_db"]()
    try:
        stats.execute(
            "INSERT INTO accounts (account_key, provider, label, label_source) "
            "VALUES ('acct-decoration', 'codex', 'Renamed', 'user')")
        stats.commit()
        digest_after = sources.accounts_identity_digest(stats)
    finally:
        stats.close()

    assert digest_after != digest_before, (
        "non-vacuity: the account mutation must move the decoration digest, "
        "or this test asserts nothing about omitting it from the signal")

    after = _cctally_doctor.doctor_gather_state(now_utc=now)
    assert after.codex_quota_windows == before.codex_quota_windows, (
        "the doctor's quota probe rendered stats-side decoration, so omitting "
        "the stats digests from its reuse signal is unsound")
    assert len(_population_selects(statements)) == reads, (
        "a stats-side decoration change forced a cold quota read, which is the "
        "over-conservative behaviour the omitted stats legs exist to avoid")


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


def test_the_enumerated_folds_are_all_reachable_as_patch_targets(source_env):
    """Every name in the bound must resolve, or the bound silently shrinks.

    The plan's sketch skipped a missing name with `if real is None: continue`,
    which turns a typo or a moved helper into a quietly weaker gate rather
    than a failure. `fold_projects_over_range` is the live example: it is not
    an attribute of `_cctally_dashboard_sources`, where the sketch patched
    every name, so that loop passed over it and asserted nothing about it.

    Takes `source_env` because these siblings resolve only once `load_script`
    has built the `cctally` namespace; a bare `import_module` raises.
    """
    missing = [
        f"{mod}.{name}" for mod, name in IN_TRANSACTION_FORBIDDEN
        if getattr(sys.modules.get(mod), name, None) is None
    ]
    assert not missing, (
        f"enumerated folds that cannot be observed where the bound says they "
        f"live: {missing}. Patch them where they DO live, or remove them from "
        "the bound deliberately -- do not let the gate skip them silently."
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


def test_which_enumerated_folds_run_inside_the_pinned_transaction(
    source_env, monkeypatch,
):
    """Criterion 6: every enumerated row fold runs after the one cache pin.

    Drive the whole source-bundle boundary so the Claude fold is reachable too.
    The connection factory records the real `BEGIN`; without that non-vacuity
    fact an implementation that silently removed the transaction would satisfy
    the fold-location assertion.
    """
    ns, cache, stats, module = source_env
    violations: list[str] = []
    observed: list[str] = []
    opened = []
    counter = {"rows": 0, "begins": 0}
    cctally_module = sys.modules["cctally"]
    real_open_cache = ns["open_cache_db"]

    def open_counted_cache():
        conn = _counting_cache_connection(
            ns, counter, open_cache=real_open_cache)
        opened.append(conn)
        return conn

    identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
    monkeypatch.setattr(cctally_module, "open_cache_db", open_counted_cache)

    for mod_name, name in IN_TRANSACTION_FORBIDDEN:
        owner = sys.modules.get(mod_name)
        assert owner is not None, f"module not loaded: {mod_name}"
        real = getattr(owner, name, None)
        assert real is not None, f"unreachable fold in the bound: {name}"

        def guard(*a, _name=name, _real=real, **k):
            observed.append(_name)
            if any(conn.in_transaction for conn in opened):
                violations.append(_name)
            return _real(*a, **k)

        monkeypatch.setattr(owner, name, guard)

    _build_source_bundle(ns, stats, identity)

    assert counter["begins"] == 1, (
        "non-vacuity: the whole source build must open exactly one cache pin")
    expected = {name for _module, name in IN_TRANSACTION_FORBIDDEN}
    assert set(observed) == expected, (
        "non-vacuity: the whole build did not invoke every enumerated fold; "
        f"missing={sorted(expected - set(observed))}, observed={observed}"
    )
    assert violations == [], (
        f"row folds still ran inside the pinned cache transaction: "
        f"{sorted(set(violations))}"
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


def test_metadata_skip_with_forced_paths_requalifies_everything(
    tmp_path, monkeypatch, source_env,
):
    """A metadata-skip reset that discarded pending forced paths silently
    would leave the regroup unconsumed; the marker must force one cold
    capture, and the cadence retry must wake the build once per due sweep
    until it lands (P1)."""
    import sqlite3
    from conftest import remove_worktree
    _ns, cache, stats, module = source_env
    tree, tui, sc, _accounts = _regroup_codex_source(
        tmp_path, monkeypatch, source_env)
    context = _context(module, cache, stats)
    module.build_codex_source_state(context, data_version="regroup")
    remove_worktree(tree)
    tui._tui_revalidate_project_identities(now_monotonic=_REGROUP_ARM + 61)
    sc.acknowledge_project_regroup()  # isolate the Codex half of the retry

    real_probe = module.probe_codex_detail_metadata_health
    broken = {"on": True}

    def probe(*args, **kwargs):
        if broken["on"]:
            raise sqlite3.Error("injected metadata failure")
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(module, "probe_codex_detail_metadata_health", probe)
    module.build_codex_source_state(context, data_version="regroup")
    assert sc.project_identity_stats()["codexRequalifyAll"] is True
    assert sc.codex_accounting_work_outstanding()

    stats_before = sc.project_identity_stats()["retryBumps"]
    generation = sc.current_generation()
    tui._tui_revalidate_project_identities(now_monotonic=_REGROUP_ARM + 122)
    assert sc.current_generation() == generation + 1
    tui._tui_revalidate_project_identities(now_monotonic=_REGROUP_ARM + 130)
    assert sc.current_generation() == generation + 1, "one bump per due sweep"
    assert sc.project_identity_stats()["retryBumps"] == stats_before + 1

    broken["on"] = False
    work = sc.project_work_stats()
    healed = module.build_codex_source_state(context, data_version="regroup")
    assert sc.project_work_stats()["codexLoadAll"] == work["codexLoadAll"] + 1
    assert sc.project_identity_stats()["codexRequalifyAll"] is False
    assert _codex_project_labels(healed) == ["mainrepo"]
    sc.acknowledge_project_regroup()
    generation = sc.current_generation()
    tui._tui_revalidate_project_identities(now_monotonic=_REGROUP_ARM + 183)
    assert sc.current_generation() == generation, "nothing left to retry"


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


@pytest.mark.parametrize("mutation", _RM_MUTATIONS)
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


@pytest.mark.parametrize("shape", ("current", "aged"))
@pytest.mark.parametrize("mutation", _RM_MUTATIONS)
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


@pytest.mark.parametrize("route", (
    "project:1", "project:4", "quiet:1",
    *(f"share:{p}" for p in _RM_SHARE_FIELDS)))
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


@pytest.mark.parametrize("panel", sorted(_RM_SHARE_CURRENT))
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


@pytest.mark.parametrize("panel", sorted(_RM_SHARE_ARTIFACT_START))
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


@pytest.mark.parametrize("mutation", _SW_MUTATIONS)
@pytest.mark.parametrize("target", sorted(_SW_TARGETS))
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


def _rm_expired_resumes(tmp_path, count):
    """``count`` resumed files of the published session ``t101`` in its own
    project, each one entry older than the sessions list's 365-day horizon
    (expired resumes)."""
    def setup(_ns):
        project = tmp_path / ".claude" / "projects" / "-Users-u-target"
        for k in range(count):
            moment = dt.datetime(2025, 5, 1 + k % 28, 1 + k % 20, 30,
                                 tzinfo=dt.timezone.utc)
            (project / f"t101-resume{k:03d}.jsonl").write_text(_rm_line(
                "t101", f"t101-resume{k}", _rm_iso(moment),
                cwd="/Users/u/target"))
    return setup


def test_warm_claude_sessions_read_only_in_window_paths(tmp_path,
                                                        monkeypatch):
    """#862 F3 (Amendment R5a): a published session's relevant paths are the
    ones with an entry inside the 365-day horizon. With 12 vs 24 expired
    resumes of a winning session in the same known project (its in-window
    paths, witnesses and values fixed), the sessions read fetches the same
    rows and spends the same VM steps. Detects: a sessions read that
    enumerates every lifetime path of a candidate, or plans that lookup as a
    walk of the generation's paths."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_RM_BASE_TABLES", _RM_PROJECTION_TABLES)
    _ns, small_snap, small = _rm_measure(
        tmp_path / "small", monkeypatch, 12, "append",
        setup=_rm_expired_resumes(tmp_path / "small", 12),
        fresh_closed_windows=True)
    _ns, big_snap, big = _rm_measure(
        tmp_path / "double", monkeypatch, 12, "append",
        setup=_rm_expired_resumes(tmp_path / "double", 24),
        fresh_closed_windows=True)
    rows = _rm_session_rows(small_snap)
    assert "t101" in rows and rows["t101"][1] == 0, (
        f"non-vacuity: t101 is published from its one in-window entry, "
        f"{rows.get('t101')}")
    assert rows == _rm_session_rows(big_snap)
    assert small.summary()["sessions"] == big.summary()["sessions"], (
        f"the sessions read grew with expired resumes: "
        f"{small.summary()['sessions']} -> {big.summary()['sessions']}")


def _rm_seed_closed_reset_week(ns):
    """Three closed weeks before the estate's current one, the middle one
    (2026-06-15) bounded by a reset event (``effective`` 06:00), so the trend
    costs it live over its reset-adjusted range (``_compute_cost_for_weekref``)
    and the dashboard's weekref cost cache keeps it once closed. Every
    distractor's 2026-06-16 entry falls inside it."""
    stats = ns["open_db"]()
    try:
        for ws_d, we_d, pct in (("2026-06-08", "2026-06-15", 10.0),
                                ("2026-06-15", "2026-06-22", 20.0),
                                ("2026-06-22", "2026-06-29", 25.0)):
            stats.execute(
                "INSERT INTO weekly_usage_snapshots "
                "(captured_at_utc, week_start_date, week_end_date, "
                " week_start_at, week_end_at, weekly_percent, payload_json) "
                "VALUES (?,?,?,?,?,?,'{}')",
                (ws_d + "T12:00:00Z", ws_d, we_d, ws_d + "T00:00:00+00:00",
                 we_d + "T00:00:00+00:00", pct))
        stats.commit()
        target = next(
            r for r in ns["get_recent_weeks"](stats, 12)
            if r.week_start_at and r.week_end_at
            and r.week_start.isoformat() == "2026-06-15")
        effective = target.week_start_at[:11] + "06:00:00+00:00"
        stats.execute(
            "INSERT INTO week_reset_events (detected_at_utc, old_week_end_at,"
            " new_week_end_at, effective_reset_at_utc) VALUES (?,?,?,?)",
            (effective, "2020-01-01T00:00:00+00:00", target.week_end_at,
             effective))
        stats.commit()
    finally:
        stats.close()


def test_a_delete_inside_a_closed_reset_week_reaches_the_trend(
        tmp_path, monkeypatch):
    """#862 F9: deleting an interior (non-maximum) entry of a closed,
    reset-bounded week by another process moves that week's trend cost at
    the next warm publication, equal to a build with every cache dropped.
    Detects: the dashboard trend serving a closed reset week from the weekref
    cost cache, whose reconcile has no deletion leg (a delete moves no
    new-entry watermark), so the week keeps its pre-delete cost forever."""
    import _cctally_core
    import _lib_snapshot_cache as sc
    ns, _paths = _rm_warm_world(tmp_path, monkeypatch, 12,
                                setup=_rm_seed_closed_reset_week)
    before = _rm_build(ns)
    conn = _rm_sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=10)
    try:
        ids = [int(r[0]) for r in conn.execute(
            "SELECT id FROM session_entries WHERE timestamp_utc >= ?"
            " AND timestamp_utc < ? ORDER BY id",
            ("2026-06-16", "2026-06-17"))]
        assert len(ids) >= 2, "precondition: distractors in the reset week"
        conn.execute("DELETE FROM session_entries WHERE id = ?", (ids[0],))
        conn.execute(
            "INSERT INTO cache_meta(key, value)"
            " VALUES ('session_entries_mutation_seq', '1')"
            " ON CONFLICT(key) DO UPDATE SET"
            " value = CAST(cache_meta.value AS INTEGER) + 1")
        conn.execute(
            "INSERT INTO cache_meta(key, value)"
            " VALUES ('claude_accounting_generation', 'f9-delete')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value")
        conn.commit()
    finally:
        conn.close()
    warm = _rm_build(ns)
    sc.reset_weekref_cost_state()
    sc.reset_dispatch_state()
    fresh = _rm_build(ns)
    assert fresh.trend != before.trend, (
        "non-vacuity: the delete moves the reset week's cost")
    assert warm.trend == fresh.trend, (
        "the warm trend kept the closed reset week's pre-delete cost")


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


@pytest.mark.parametrize("mutation", _RM_MUTATIONS)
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


@pytest.mark.parametrize("mutation", ["append", "delete_interior"])
def test_session_cache_fallback_after_projection_serving_equals_cold(
        tmp_path, monkeypatch, mutation):
    """#862 T9 SessionCache catch-up: the module ``SessionCache`` is warmed
    by a cold build (no matching cut), then the projections serve the
    sessions list across a mutation the cache never saw, and a later build
    with no matching cut falls back to the cache. Its rows must equal a
    from-scratch cold build. Detects: a fallback that catches up from the
    watermark of its last cold tick and so keeps a session whose row was
    deleted (a delete moves no ``mutation_seq`` row the warm path can find)
    or misses the entries projected meanwhile."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    tui = ns["_cctally_tui"]
    import _cctally_read_model_query as query
    assert query.build_cut() is None

    def sessions(cached):
        return tui._tui_build_sessions(
            _RM_NOW, skip_sync=True, use_session_cache=cached,
            with_titles=True)

    sessions(True)  # warm the SessionCache on the cold path
    import _lib_snapshot_cache as sc
    assert sc.session_cache().get_all(), "non-vacuity: the cache is warm"
    _rm_mutate(ns, paths, mutation)
    counts = _RmCounts()
    with monkeypatch.context() as patcher:
        _rm_install_counting(patcher, counts)
        snap = _rm_build(ns)
    assert counts.rows.get("sessions", 0) < 10, counts.summary()
    fallback = sessions(True)
    cold = sessions(False)
    assert _rm_rows_diff(snap.sessions, cold) is None, (
        "non-vacuity: the projection-served build is current")
    assert _rm_rows_diff(fallback, cold) is None, _rm_rows_diff(
        fallback, cold)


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


@pytest.mark.parametrize("mutation", ["append", "delete_interior",
                                      "unchanged"])
def test_warm_build_reads_every_switched_consumer_through_the_cut(
        tmp_path, monkeypatch, mutation):
    """#862 T9 build-thread guard: in a warm build whose matching Claude cut
    is installed, no switched consumer calls its cold aggregator. Every
    module-level binding of each aggregator is wrapped (module globals are
    how the consumers resolve them), and the measured build must call none.
    Detects: a consumer that silently drops back to its cold walk inside a
    build with a matching cut (a MISS it should not take, an unswitched
    call site, or a reader that raises into the fallback). §5.9 extension:
    a build with no matching cut (bootstrap, a lost race) fills the retired
    whole-population owners, and the next projection-served build must
    leave none of them retained; detects a retired owner reappearing.
    ``unchanged`` (#1135): no data moves between the cold build and the
    covered one, so the covered build's dispatch key matches and it idles;
    it must still run the cold panels' drop points (§5.9: they run even
    when no data moved). Detects the idle path that rebuilt only the Claude
    source state and carried the cold panels with the owners they filled
    until the next data change."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_query as query
    sys.modules["_lib_snapshot_cache"].reset_dispatch_state()
    with monkeypatch.context() as cold:
        cold.setattr(sys.modules["_cctally_tui"], "_tui_install_build_cut",
                     lambda: query.install_build_cut(None))
        # Nothing published yet in this process: a projecting one would
        # otherwise keep its last coherent publication (#862 F2).
        cold.setattr(sys.modules["_cctally_read_model_serving"], "_LIVE", {})
        _rm_build(ns)
    assert _rm_retained_claude_owners(), (
        "non-vacuity: a build with no matching cut fills the owners")
    if mutation != "unchanged":
        _rm_mutate(ns, paths, mutation)
    calls: list = []
    wrapped = 0
    with monkeypatch.context() as patcher:
        modules = [m for name, m in list(sys.modules.items())
                   if m is not None and (name == "cctally"
                                         or name.startswith(("_cctally",
                                                             "_lib_")))]
        for module in modules:
            for name in _RM_COLD_AGGREGATORS:
                real = vars(module).get(name)
                if not callable(real):
                    continue

                def spy(*args, _real=real, _name=name, **kwargs):
                    calls.append((_name, _rm_consumer()))
                    return _real(*args, **kwargs)

                spy.__wrapped_rm__ = True
                patcher.setattr(module, name, spy)
                wrapped += 1
        for name in _RM_COLD_AGGREGATORS:
            real = ns.get(name)
            if callable(real) and not getattr(real, "__wrapped_rm__", False):
                def ns_spy(*args, _real=real, _name=name, **kwargs):
                    calls.append((_name, _rm_consumer()))
                    return _real(*args, **kwargs)
                ns_spy.__wrapped_rm__ = True
                patcher.setitem(ns, name, ns_spy)
        snap = _rm_build(ns)
    assert wrapped >= len(_RM_COLD_AGGREGATORS), "non-vacuity: all wrapped"
    assert snap.sessions and snap.daily_panel, "non-vacuity: panels published"
    assert calls == [], f"cold aggregators called in a warm build: {calls}"
    # §5.9: no retired whole-population owner outlives a build the cut served.
    assert _rm_retained_claude_owners() == {}, (
        "retired Claude owners still retained after a projection-served "
        f"build: {_rm_retained_claude_owners()}")


_RM_PANEL_OWNERS = frozenset({"session_cache", "projects_env",
                              "cache_report_days"})


@pytest.mark.parametrize(
    "case", ["source-adapter", "keyless", "idle-fold", "idle-fold-raises",
             "sessions-read", "reconcile", "long-pause"])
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


def _rm_session_key(session):
    return sys.modules["_cctally_dashboard_sources"].dashboard_resource_key(
        "session", "claude", session)


def _rm_session_witness(snap, session="t000"):
    """The Claude source's published rows naming ``session``: the wire path
    the Claude view and the All view (which composes its Sessions list from
    the provider rows on the client) both read."""
    key = _rm_session_key(session)
    rows = snap.source_bundle.sources["claude"].data.get("sessions") or {}
    return [_rm_plain(row) for row in rows.get("rows", ())
            if row.get("key") == key]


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


def test_a_one_shot_failed_panel_read_recovers_on_unchanged_ticks(
        tmp_path, monkeypatch):
    """#1156 A1 (T1): a warm full build whose Sessions read fails once
    published an empty Sessions panel, and every unchanged tick then idled
    over it until the data changed (RED `8ff818edf738fa49`: ``PROBE [(0,
    True, None), (0, True, None)]``). Detects a failed panel served
    indefinitely: the first unchanged tick must retry, return the missing
    session row in the top-level panel and in the Claude source the All view
    reads (equal to a clean build's), and the ticks after it idle again."""
    import _lib_snapshot_cache as sc
    oracle_ns, oracle_paths = _rm_warm_world(tmp_path / "oracle", monkeypatch, 6)
    _rm_mutate(oracle_ns, oracle_paths, "append")
    oracle = _rm_build(oracle_ns)
    expected_rows = _rm_session_rows(oracle)
    expected = _rm_session_witness(oracle)
    assert "t000" in expected_rows and expected, (
        "non-vacuity: the clean build publishes the witness row", expected)
    ns, paths = _rm_warm_world(tmp_path / "world", monkeypatch, 6)
    clock = _rm_retry_clock(monkeypatch)
    import _cctally_read_model_query as query
    left = _rm_one_shot(monkeypatch, query, "claude_sessions",
                        _rm_sqlite3.OperationalError("1156 transient sessions read"))
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    assert left["left"] == 0 and failed.sessions == [], (
        "precondition: the full build met the one-shot failure")
    assert failed.store_leg_failed and "sessions" in failed.last_sync_error
    assert _rm_session_witness(failed) == [], (
        "precondition: the failed frame lacks the row in both wire paths",
        _rm_session_witness(failed))
    failed_key = sc.dispatch_state()[0]
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        recovered = _rm_build(ns)
        assert sc.dispatch_state()[0] == failed_key, (
            "precondition: the recovering tick saw no data change")
        assert idles == [], "the first unchanged tick idled over the failure"
        assert _rm_session_rows(recovered).get("t000") == expected_rows["t000"], (
            "the failed Sessions panel never recovered")
        assert _rm_session_witness(recovered) == expected, (
            "the Claude source (and the All view) kept the failed projection")
        assert recovered.last_sync_error is None
        _rm_build(ns)
        assert idles == [1], "the tick after the recovery did not idle"
        clock["t"] += 121.0
        later = _rm_build(ns)
        assert idles == [1, 1], "a tick past the old deadline did not idle"
        assert _rm_session_witness(later) == expected


@pytest.mark.parametrize("leg", sorted((
    "current-week", "forecast", "trend", "sessions", "milestones",
    "weekly-history", "weekly-periods", "monthly-periods", "blocks-panel",
    "daily-panel", "alerts", "meter_rate_changes", "quota_rate_change",
    "five-hour-milestones", "week-index", "projects-envelope",
    "projects-cross-nav-bind", "cache-report", "evidence-eligibility")))
def test_a_qualifying_failed_leg_opens_a_panel_retry_record(leg):
    """#1156 T9 (§5.1): every read leg whose failure leaves the memoized
    panels incomplete is named in the record, so the idle path retries it;
    a missing name would leave that panel empty until the data changes."""
    tui = _rm_loaded_tui()
    failure = tui.SyncFailureAttribution(leg=leg, database="stats",
                                         corruption=False)
    assert tui._tui_panel_retry_legs(
        [failure], read_failures_start=0, tail_leg=False, inherited=()) == (
        leg,)


@pytest.mark.parametrize("leg", (
    "sync-cache", "sync-codex-cache", "sync-cache-open", "project-identity",
    "prior-source-bundle", "codex-read-scope", "dispatch-signature",
    "quota-projection", "snapshot-cache-reconcile", "current-week-reading",
    "doctor-precompute", "envelope-precompute", "source-bundle",
    "source-clock-refresh", "current-week-refresh", "panel-retry"))
def test_an_excluded_failed_leg_opens_no_panel_retry_record(leg):
    """#1156 T9 (§5.1): a failed refresh, dispatch, precompute or
    bookkeeping leg leaves no panel incomplete, so it must not open a retry
    episode (each would cost a full build per 120 s for nothing)."""
    tui = _rm_loaded_tui()
    failure = tui.SyncFailureAttribution(leg=leg, database="cache",
                                         corruption=False)
    assert tui._tui_panel_retry_legs(
        [failure], read_failures_start=0, tail_leg=False, inherited=()) == ()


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


def _rm_projects_envelope_cooldown(world, monkeypatch, *, retry):
    """Per-tick Claude aggregate captures over three cooldown ticks after a
    persistent Projects envelope failure, with the panel retry on (``retry``)
    or with no record ever opened (the pre-#1156 behavior)."""
    ns, paths = _rm_warm_world(world, monkeypatch, 6)
    tui = sys.modules["_cctally_tui"]
    clock = _rm_retry_clock(monkeypatch)
    if not retry:
        monkeypatch.setattr(tui, "_tui_panel_retry_legs",
                            lambda *a, **k: ())
    envelope = _rm_fault(monkeypatch, ns, "_build_projects_envelope",
                         RuntimeError("1156 envelope"), item=True)
    captures = _rm_fault(monkeypatch, tui, "_tui_capture_claude_aggregates",
                         None)
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    assert envelope["calls"] >= 1 and failed.projects_envelope is None
    _rm_build(ns)  # the immediate retry (retry) or an idle tick (not)
    rec = _rm_memo()[1].panel_retry
    if retry:
        assert rec is not None and "projects-envelope" in rec.legs
        clock["t"] = rec.not_before - 1.0
    else:
        assert rec is None
    per_tick = []
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        for _ in range(3):
            before = captures["calls"]
            _rm_build(ns)
            per_tick.append(captures["calls"] - before)
        assert idles == [1, 1, 1]
    return per_tick


def test_a_persistent_projects_failure_captures_claude_as_before(
        tmp_path, monkeypatch):
    """#1156 A2 (T2, Projects envelope): under a persistent envelope failure
    the cooldown ticks capture Claude at most once per tick, exactly as
    often as the same scenario with no retry at all (#556 §3.6's per-tick
    re-fold of the failed aggregate). Detects the retry adding Claude
    captures to that re-fold (a full build, or a second rebuild, per
    cooldown tick). It does not pin `:f` symmetry: the failed fold makes
    #556 refuse Claude reuse on every idle tick whatever the suffix, so
    the counts match either way; the Sessions-leg test
    `test_a_cooldown_idle_adapter_reuses_the_failed_input_claude_state`
    pins that."""
    with monkeypatch.context() as patcher:
        with_retry = _rm_projects_envelope_cooldown(
            tmp_path / "retry", patcher, retry=True)
    with monkeypatch.context() as patcher:
        without = _rm_projects_envelope_cooldown(
            tmp_path / "plain", patcher, retry=False)
    assert all(n <= 1 for n in with_retry), with_retry
    assert with_retry == without, (with_retry, without)


def test_a_cross_nav_failure_still_refolds_a_failed_claude_aggregate(
        tmp_path, monkeypatch):
    """#1156 A2 (T2, #556): a persistent cross-nav failure is not a Claude
    projection leg, so it adds no ``:f`` suffix; a one-shot failure of the
    Claude aggregate fold in the same build must still be re-folded on the
    next tick (provider reuse refuses a failed carrier), and stay recovered
    through the cooldown. Detects a retry that reuses the failed Claude
    state by exact version and withholds the All ranking for good."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    clock = _rm_retry_clock(monkeypatch)
    real_resolve = ns["_resolve_project_key"]

    def resolve(*args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_tui_build_snapshot_once":
            raise RuntimeError("1156 cross-nav bind")
        return real_resolve(*args, **kwargs)

    monkeypatch.setitem(ns, "_resolve_project_key", resolve)
    fold = _rm_fault(monkeypatch, ns, "build_project_aggregate_rows",
                     RuntimeError("1156 fold"), item=True)
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    fold["on"] = False
    assert fold["calls"] >= 1, "precondition: the fold ran and failed"
    projects = failed.source_bundle.sources["all"].data["aggregates"]
    assert projects["projects"]["state"] == "withheld", projects
    rec = _rm_memo()[1].panel_retry
    assert rec.legs == ("projects-cross-nav-bind",), rec
    recovered = _rm_build(ns)
    assert recovered.source_bundle.sources["all"].data["aggregates"][
        "projects"] == {"state": "available"}
    assert _rm_memo()[1].panel_retry is not None, (
        "precondition: the cross-nav failure persists")
    clock["t"] += 60.0
    idle = _rm_build(ns)
    assert idle.source_bundle.sources["all"].data["aggregates"][
        "projects"] == {"state": "available"}


def test_a_changed_key_during_the_cooldown_settles_from_its_completion(
        tmp_path, monkeypatch):
    """#1156 A2 (T3): a data change during the cooldown builds in full (it
    is not an admission), and with the fault still on its frame continues
    the episode: its wait runs 120 s from the owning call's completion,
    read after the build's last step. Detects a deadline taken at the
    reservation or the dispatch read (a slow build would then retry early)."""
    ns, paths, clock, sessions, _good = _rm_retry_failed_world(
        tmp_path, monkeypatch)
    import _cctally_read_model_serving as serving
    _rm_build(ns)
    clock["t"] += 10.0
    old_key = _rm_memo()[0]
    real_finish = serving.finish
    finished = []

    def slow_finish(*args, **kwargs):
        finished.append(1)
        clock["t"] += 7.0
        return real_finish(*args, **kwargs)

    monkeypatch.setattr(serving, "finish", slow_finish)
    _rm_mutate(ns, paths, "append")
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        before = sessions["calls"]
        _rm_build(ns)
        assert idles == [] and sessions["calls"] > before, (
            "precondition: a full build ran")
    assert finished, "precondition: the clock advanced inside finish"
    key, memo = _rm_memo()
    assert key != old_key, "precondition: the key changed"
    assert memo.panel_retry.not_before == clock["t"] + 120.0, (
        memo.panel_retry, clock)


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


# Each position once, each abort kind at least once: both kinds leave the
# outermost call as an exception through the same settlement (the
# `_tui_build_snapshot_impl` finally, with the reserved copy in the memo),
# so their cross-product would repeat one behavior.
@pytest.mark.parametrize("position, abort", [
    ("first", "refusal"), ("cooldown", "crash"), ("reverted", "refusal"),
])
def test_an_aborted_panel_retry_is_still_charged(
        tmp_path, monkeypatch, position, abort):
    """#1156 A2/A3 (T4): an attempt that installs nothing (an owner-resolved
    refusal through the real publisher, or a crash before the memo store)
    still waits 120 s from its completion: at the first retry, at a due
    cooldown retry, and as a forced build whose changed key reverts to the
    memo's on the next tick. The memo keeps the pre-attempt key and panels.
    Detects an abort that leaves the record due (a retry per tick) or the
    reservation's +inf (no retry ever again)."""
    ns, paths, clock, sessions, good = _rm_retry_failed_world(
        tmp_path, monkeypatch)
    import _cctally_core as core
    import _cctally_read_model_serving as serving
    override = None
    if position != "first":
        _rm_build(ns)
        rec = _rm_memo()[1].panel_retry
        if position == "cooldown":
            clock["t"] = rec.not_before
        else:
            clock["t"] = rec.not_before - 60.0
            override = "Etc/UTC"
    key, memo = _rm_memo()
    memo_rows, memo_legs = list(memo.sessions), memo.panel_retry.legs
    notified = []
    monkeypatch.setattr(core, "notify_owner",
                        lambda *a, **k: notified.append(a))

    def advance():
        clock["t"] += 5.0

    if abort == "refusal":
        sessions["exc"] = _rm_refusal(core)
        sessions["hook"] = advance
        before = sessions["calls"]
        hub = _RmHub()
        ns["_make_run_sync_now_locked"](
            ref=ns["_SnapshotRef"](good), hub=hub, pinned_now=_RM_NOW,
            display_tz_pref_override=override)(skip_sync=True)
        assert sessions["calls"] > before and notified, (
            "precondition: the attempt met the refusal")
        assert hub.published and hub.published[-1].sessions == good.sessions, (
            "the publisher did not keep its coherent frame")
    else:
        crash = _rm_fault(monkeypatch, serving, "finish",
                          RuntimeError("1156 crash"))
        crash["hook"] = advance
        with pytest.raises(RuntimeError, match="1156 crash"):
            ns["_tui_build_snapshot"](
                now_utc=_RM_NOW, skip_sync=False, precompute_envelope=True,
                display_tz_pref_override=override)
        assert crash["calls"] == 1, "precondition: the attempt crashed"
        crash["on"] = False
    after_key, after = _rm_memo()
    assert after_key == key, "the memo moved to an aborted attempt's key"
    assert list(after.sessions) == memo_rows, "the memo's panels changed"
    assert after.panel_retry.legs == memo_legs
    assert after.panel_retry.not_before == clock["t"] + 120.0, (
        after.panel_retry, clock)
    sessions["exc"] = _rm_sqlite3.OperationalError("1156 sessions read")
    sessions["hook"] = None
    clock["t"] = after.panel_retry.not_before - 0.001
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        before = sessions["calls"]
        _rm_build(ns)
        assert idles == [1] and sessions["calls"] == before, (
            "a same-key tick before the deadline was admitted")


@pytest.mark.parametrize("nested", ["stats-heal", "cut", "stats-heal-keyless"])
def test_a_nested_attempt_of_an_admitted_retry_is_not_charged_again(
        tmp_path, monkeypatch, nested):
    """#1156 A2 (T4, nested): the stats-heal retry and the cut retry inside
    an admitted call are attempts of that call: they bypass idle (the
    reserved memo would otherwise idle them over the failure) and reserve
    nothing more, and the call is charged once, at its completion, even
    when the nested attempt ends keyless and stores no memo. Detects a
    nested attempt that idles, re-reserves, or leaves +inf behind."""
    ns, paths, clock, sessions, _good = _rm_retry_failed_world(
        tmp_path, monkeypatch)
    import _cctally_read_model_query as query
    import _cctally_read_model_serving as serving
    tui = sys.modules["_cctally_tui"]
    key = _rm_memo()[0]
    signal = (query.CutHandleExpired(61.0) if nested == "cut"
              else tui._StatsSnapshotCorruption(
                  _rm_sqlite3.DatabaseError("database disk image is malformed")))
    monkeypatch.setattr(tui, "_tui_heal_post_query_stats", lambda cause: None)
    interrupt = _rm_fault(monkeypatch, serving, "finish", signal)
    keyless = {"armed": False, "calls": 0}
    real_signature = ns["compute_signature"]

    def signature(*args, **kwargs):
        if keyless["armed"]:
            keyless["calls"] += 1
            raise _rm_sqlite3.OperationalError("1156 signature")
        return real_signature(*args, **kwargs)

    def first_attempt_ends():
        interrupt["on"] = False
        keyless["armed"] = nested == "stats-heal-keyless"

    interrupt["hook"] = first_attempt_ends
    monkeypatch.setitem(ns, "compute_signature", signature)
    once = _rm_fault(monkeypatch, tui, "_tui_build_snapshot_once", None)
    reserves = _rm_fault(monkeypatch, tui, "_tui_panel_retry_reserve", None)
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        _rm_build(ns)
        assert idles == [], "a nested attempt idled over the failure"
    assert interrupt["calls"] >= 1 and once["calls"] == 2, (
        "precondition: one interrupted attempt and one nested attempt",
        interrupt, once)
    if nested == "stats-heal-keyless":
        assert keyless["calls"] >= 1, "precondition: the nested attempt was keyless"
    assert reserves["calls"] == 1, "the nested attempt reserved again"
    memo_key, memo = _rm_memo()
    assert memo_key == key
    assert memo.panel_retry.not_before == clock["t"] + 120.0, memo.panel_retry


def test_a_crash_after_the_memo_store_keeps_the_new_frame_settled_once(
        tmp_path, monkeypatch):
    """#1156 A2 (T4): a retry whose frame was stored before the call raised
    keeps that frame installed with its own continuing record, settled to
    120 s after the call's end exactly once. Detects a crash that leaves
    the installed frame at +inf (never retried again)."""
    ns, paths, clock, sessions, _good = _rm_retry_failed_world(
        tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    crash = _rm_fault(monkeypatch, tui, "_tui_acknowledge_project_regroup",
                      RuntimeError("1156 late crash"))
    crash["hook"] = lambda: clock.__setitem__("t", clock["t"] + 3.0)
    settles = _rm_fault(monkeypatch, tui, "_tui_panel_retry_settle", None)
    before = sessions["calls"]
    with pytest.raises(RuntimeError, match="1156 late crash"):
        _rm_build(ns)
    assert crash["calls"] == 1 and sessions["calls"] > before
    assert settles["calls"] == 1
    memo = _rm_memo()[1]
    assert memo.sessions == [] and "sessions" in memo.panel_retry.legs, (
        "the new frame was not installed")
    assert memo.panel_retry.not_before == clock["t"] + 120.0, memo.panel_retry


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


@pytest.mark.parametrize("leg", sorted(_RM_T6_LEGS))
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


def test_a_failed_current_week_flags_exactly_the_panels_it_empties(
        tmp_path, monkeypatch):
    """#1179: the 5h blocks, both milestone lists and the week index are read
    from the current week, so its failure empties them without a leg of their
    own. Detects one of them left reading as "none recorded", a panel read on
    its own flagged with them, and a store that simply has no current week
    reported as a failed read."""
    ns, paths = _rm_warm_world(tmp_path / "world", monkeypatch, 6,
                               setup=_rm_t6_seed("milestones"))
    good = _rm_build(ns)
    assert good.current_week is not None and good.percent_milestones
    assert good.week_index and good.panel_read_failures == ()
    _rm_retry_clock(monkeypatch)
    fault = _rm_fault(monkeypatch, sys.modules["_cctally_tui"],
                      "_tui_build_current_week",
                      _rm_sqlite3.OperationalError("1179 week read"))
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    assert fault["calls"] >= 1 and failed.current_week is None
    assert failed.percent_milestones == []
    assert set(failed.panel_read_failures) == {
        "current-week", "blocks", "milestones", "five-hour-milestones",
        "week-index"}
    fault["on"] = False
    recovered = _rm_build(ns)
    assert recovered.panel_read_failures == ()
    assert len(recovered.percent_milestones) == len(good.percent_milestones)
    assert recovered.week_index

    empty_ns = _rm_cold_world(tmp_path / "empty", monkeypatch)
    stats = empty_ns["open_db"]()
    try:
        stats.execute("DELETE FROM weekly_usage_snapshots")
        stats.commit()
    finally:
        stats.close()
    empty = _rm_build(empty_ns)
    assert empty.current_week is None and empty.last_sync_error is None
    assert empty.panel_read_failures == ()


def test_a_recovered_read_leaves_only_the_reads_still_failing(
        tmp_path, monkeypatch):
    """#1179: two reads fail and one recovers. Detects a recovered panel that
    still says it failed, a failing one that stopped saying so, and the
    twelve-week history withheld because only the compact trend failed."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    good = _rm_build(ns)
    assert good.trend and good.weekly_history and good.sessions
    clock = _rm_retry_clock(monkeypatch)
    import _cctally_read_model_query as query
    sessions = _rm_fault(monkeypatch, query, "claude_sessions",
                         _rm_sqlite3.OperationalError("1179 sessions"))
    real = ns["build_trend_view"]
    compact = {"on": True, "calls": 0}

    def trend(conn, **kwargs):
        if kwargs.get("n") == 8 and compact["on"]:
            compact["calls"] += 1
            raise _rm_sqlite3.OperationalError("1179 trend")
        return real(conn, **kwargs)

    monkeypatch.setitem(ns, "build_trend_view", trend)
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    assert sessions["calls"] and compact["calls"] and failed.trend == []
    assert failed.panel_read_failures == ("sessions", "trend")
    wire = ns["snapshot_to_envelope"](failed, now_utc=_RM_NOW)["trend"]
    assert wire["weeks"] == [] and len(wire["history"]) == len(
        failed.weekly_history) > 0
    compact["on"] = False
    partly = _rm_build(ns)
    assert partly.trend and partly.panel_read_failures == ("sessions",)
    idle = _rm_build(ns)
    assert idle.panel_read_failures == ("sessions",), "an idle copy"
    sessions["on"] = False
    clock["t"] += 121.0
    recovered = _rm_build(ns)
    assert recovered.sessions and recovered.panel_read_failures == ()


def _rm_cold_world(tmp_path, monkeypatch):
    """The warm world's estate before any build (no prior bundle, no memo)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_read_model_owner as owner
    _rm_wide_handoff_d4(monkeypatch, owner)
    owner._FENCES.clear()
    state = getattr(owner, "_PUBLISHED_READERS", None)
    if state is not None:
        monkeypatch.setattr(owner, "_PUBLISHED_READERS", type(state)())
    import _lib_snapshot_cache as sc
    sc.reset_dispatch_state()
    _rm_seed_estate(tmp_path, 6)
    _rm_seed_week(ns)
    import _cctally_core
    _cctally_core.CONFIG_PATH.write_text(_rm_json.dumps(
        {"budget": {"weekly_usd": 300.0, "alerts_enabled": False}}) + "\n")
    return ns


@pytest.mark.parametrize("tail", ["generic", "quota-projection"])
def test_a_failed_cold_source_bundle_is_retried_on_the_next_tick(
        tmp_path, monkeypatch, tail):
    """#1156 A4 (T7): a keyed cold build with no prior bundle whose source
    tail fails (generically, or with `QuotaProjectionIncomplete`) installs a
    `None` bundle; with nothing to retain, the next unchanged tick must
    rebuild it and publish usable source content, and the tick after idles.
    Detects a blank provider view served until the data changes."""
    ns = _rm_cold_world(tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    quota = sys.modules["_cctally_quota"]
    exc = (quota.QuotaProjectionIncomplete(
        "the published quota projection is incomplete; "
        + quota.QUOTA_PROJECTION_REMEDY) if tail == "quota-projection"
        else RuntimeError("1156 cold tail"))
    real = tui._tui_build_source_bundle
    fault = {"left": 1}

    def failing(*args, **kwargs):
        if fault["left"]:
            fault["left"] -= 1
            raise exc
        return real(*args, **kwargs)

    monkeypatch.setattr(tui, "_tui_build_source_bundle", failing)
    _rm_retry_clock(monkeypatch)
    failed = _rm_build(ns)
    key, memo = _rm_memo()
    legs = [f.leg for f in failed.sync_failures if f.leg != "panel-retry"]
    assert fault["left"] == 0 and key is not None, "precondition: a keyed build"
    assert failed.source_bundle is None and memo.source_bundle is None
    assert legs == [("quota-projection" if tail == "quota-projection"
                     else "source-bundle")], (
        "precondition: a tail-only failure, no dispatch-time quota failure",
        legs)
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        recovered = _rm_build(ns)
        assert _rm_memo()[0] == key, "precondition: the key held"
        assert idles == [], "the unchanged tick idled over a blank bundle"
        assert recovered.source_bundle is not None
        assert _rm_session_witness(recovered), "no usable source content"
        _rm_build(ns)
        assert idles == [1], "the tick after the recovery did not idle"


def _rm_failed_sessions_frame(tmp_path, monkeypatch, failures=1):
    """A warm world after one full build whose Sessions read failed, the
    read failing ``failures`` times in all: ``(ns, clock)``."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    clock = _rm_retry_clock(monkeypatch)
    tui = sys.modules["_cctally_tui"]
    left = _rm_one_shot(monkeypatch, tui, "_tui_build_sessions",
                        RuntimeError("1156 sessions"), count=failures)
    _rm_mutate(ns, paths, "append")
    failed = _rm_build(ns)
    assert left["left"] == failures - 1 and _rm_session_witness(failed) == []
    assert _rm_memo()[1].panel_retry.legs == ("sessions",)
    return ns, clock


def test_a_retry_whose_source_generation_is_rejected_stays_outstanding(
        tmp_path, monkeypatch):
    """#1156 A1/A3 (retained-return witness): a retry whose Sessions read
    recovers while the builder's post-build read rejects its source
    generation returns the prior (failed) bundle normally. The legacy row is
    back but the Claude source (and the All view) still lacks it, so the
    frame keeps the record (inherited legs), carries one entry and is not
    registered as the live publication; the next due retry recovers it.
    Detects an episode closed over a still-missing All row."""
    import _lib_snapshot_cache as sc
    ns, clock = _rm_failed_sessions_frame(tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    serving = sys.modules["_cctally_read_model_serving"]
    real = ns["compute_signature"]
    real_legs = tui._tui_stats_signature_legs
    armed = {"on": True, "hits": 0}

    def moved_after_build(*args, **kwargs):
        signature = real(*args, **kwargs)
        if armed["on"] and "claude_weekly_retired_digest" not in kwargs:
            armed["hits"] += 1
            return signature._replace(max_wus_id=signature.max_wus_id + 1)
        return signature

    def legs_moved_after_build(stats_conn):
        legs = real_legs(stats_conn)
        if armed["on"]:
            armed["hits"] += 1
            return legs._replace(max_wus_id=legs.max_wus_id + 1)
        return legs

    monkeypatch.setitem(ns, "compute_signature", moved_after_build)
    monkeypatch.setattr(tui, "_tui_stats_signature_legs",
                        legs_moved_after_build)
    live_before = serving._LIVE.get("claude")
    assert live_before is not None, "precondition: a live Claude publication"
    retried = _rm_build(ns)
    armed["on"] = False
    assert armed["hits"] == 1, "non-vacuity: the post-build read moved"
    assert "t000" in _rm_session_rows(retried), "the legacy row recovered"
    assert _rm_session_witness(retried) == [], (
        "non-vacuity: the prior bundle was retained")
    assert retried.panel_retry is not None and \
        retried.panel_retry.legs == ("sessions",), retried.panel_retry
    assert [f.leg for f in retried.sync_failures].count("panel-retry") == 1
    assert serving._LIVE.get("claude") is live_before, (
        "a frame with an outstanding record became the live publication")
    clock["t"] = sc.dispatch_state()[1].panel_retry.not_before
    recovered = _rm_build(ns)
    assert _rm_session_witness(recovered), "the next due retry did not recover"
    assert recovered.panel_retry is None


def test_an_idle_built_claude_source_keeps_the_failed_input_suffix(
        tmp_path, monkeypatch):
    """#1156 A1 (provenance witness): a cooldown tick whose source adapter
    must build the Claude source (here: no reusable prior provider, as when
    the tick gains cut coverage) builds it from the held, failed panels, so
    its version carries the record's ``:f`` suffix; the next due clean
    retry then rebuilds Claude rather than reusing that state by exact
    version, and returns the session row. Detects the idle adapter and the
    full build disagreeing on the suffix."""
    import _lib_snapshot_cache as sc
    ns, clock = _rm_failed_sessions_frame(tmp_path, monkeypatch, failures=2)
    tui = sys.modules["_cctally_tui"]
    _rm_build(ns)  # the immediate retry fails too, so the episode stays open
    rec = sc.dispatch_state()[1].panel_retry
    assert rec is not None and rec.not_before == clock["t"] + 120.0, rec
    clock["t"] = rec.not_before - 60.0
    real_bundle = tui._tui_build_source_bundle
    built = []

    def without_prior(*args, **kwargs):
        kwargs["prior_bundle"] = None
        state = real_bundle(*args, **kwargs)
        built.append(state.sources["claude"].data_version)
        return state

    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        patcher.setattr(tui, "_tui_source_bundle_can_idle",
                        lambda *a, **k: False)
        patcher.setattr(tui, "_tui_build_source_bundle", without_prior)
        idle = _rm_build(ns)
        assert idles == [1] and built, (
            "precondition: an idle tick that built the Claude source")
    assert _rm_session_witness(idle) == []
    clock["t"] = sc.dispatch_state()[1].panel_retry.not_before
    recovered = _rm_build(ns)
    assert _rm_session_witness(recovered), (
        "the clean retry reused the failed-input Claude state")
    assert recovered.panel_retry is None


def test_a_cooldown_idle_adapter_reuses_the_failed_input_claude_state(
        tmp_path, monkeypatch):
    """#1156 A1/A2 (Review Focus 2, provenance symmetry): in a Sessions-leg
    cooldown (the Claude fold itself did not fail, so #556 does not refuse
    reuse), a tick whose bundle cannot idle runs the source adapter over
    the held panels with the REAL prior bundle. The adapter's `:f` (from
    the prior record's legs) must equal the full build's (from its own
    failed legs), so the prior Claude state is reused by exact version and
    no Claude aggregate is captured. Detects an asymmetric suffix: every
    such idle tick would rebuild the Claude source from scratch."""
    import _lib_snapshot_cache as sc
    ns, clock = _rm_failed_sessions_frame(tmp_path, monkeypatch, failures=2)
    tui = sys.modules["_cctally_tui"]
    _rm_build(ns)  # the immediate retry fails too, so the episode stays open
    memo = sc.dispatch_state()[1]
    rec = memo.panel_retry
    assert rec is not None and rec.legs == ("sessions",), rec
    assert rec.not_before == clock["t"] + 120.0, rec
    prior_version = memo.source_bundle.sources["claude"].data_version
    assert ":f" in prior_version, (
        "precondition: the held Claude state carries the failed-input suffix",
        prior_version)
    clock["t"] = rec.not_before - 60.0
    captures = _rm_fault(monkeypatch, tui, "_tui_capture_claude_aggregates",
                         None)
    real_bundle = tui._tui_build_source_bundle
    built = []

    def recording(*args, **kwargs):
        built.append(kwargs["prior_bundle"])
        return real_bundle(*args, **kwargs)

    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        patcher.setattr(tui, "_tui_source_bundle_can_idle",
                        lambda *a, **k: False)
        patcher.setattr(tui, "_tui_build_source_bundle", recording)
        idle = _rm_build(ns)
        assert idles == [1] and len(built) == 1, (
            "precondition: an idle tick that ran the source adapter")
    assert built[0] is not None, "precondition: the real prior bundle"
    assert captures["calls"] == 0, (
        "the idle adapter rebuilt the Claude source: its `:f` differs from "
        "the full build's", captures)
    assert idle.source_bundle.sources["claude"].data_version == prior_version


def test_a_claude_state_whose_tail_failed_after_construction_is_inherited(
        tmp_path, monkeypatch):
    """#1156 A1 (provenance witness): when the source tail constructs the
    Claude state and then fails (a cleanup after construction), the build
    retains the prior bundle, so `claude_constructed` is not trusted and
    the record inherits the memo's Claude legs; the next due retry
    recovers. Detects an episode closed over the retained failed state."""
    import _lib_snapshot_cache as sc
    ns, clock = _rm_failed_sessions_frame(tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    real_bundle = tui._tui_build_source_bundle
    constructed = []

    def fails_after(*args, **kwargs):
        state = real_bundle(*args, **kwargs)
        constructed.append(kwargs["attempt"].get("claude_constructed"))
        raise RuntimeError("1156 cleanup after construction")

    with monkeypatch.context() as patcher:
        patcher.setattr(tui, "_tui_build_source_bundle", fails_after)
        retried = _rm_build(ns)
    assert constructed == [True], "precondition: Claude was constructed"
    assert "t000" in _rm_session_rows(retried)
    assert _rm_session_witness(retried) == [], "the prior bundle was retained"
    assert retried.panel_retry is not None and \
        "sessions" in retried.panel_retry.legs, retried.panel_retry
    clock["t"] = sc.dispatch_state()[1].panel_retry.not_before
    recovered = _rm_build(ns)
    assert _rm_session_witness(recovered)
    assert recovered.panel_retry is None


def test_a_busy_ingest_on_a_cooldown_idle_tick_still_reads_cache_busy(
        tmp_path, monkeypatch):
    """#1156 A5 (T5, real producer): an ingesting idle tick of a frame
    awaiting a retry carries the episode's one entry beside a fresh busy
    `sync-cache` failure; the chip still names the busy cache and its
    remedy, not a generic sync error. Detects the carried entry masking a
    fresh, actionable failure."""
    ns, paths, clock, sessions, _good = _rm_retry_failed_world(
        tmp_path, monkeypatch)
    _rm_build(ns)  # the retry fails too: the episode is in its cooldown
    clock["t"] += 10.0
    cache_mod = sys.modules["_cctally_cache"]
    env = sys.modules["_cctally_dashboard_envelope"]
    real = cache_mod._run_cache_plan_with_recovery

    def busy_ingest(*args, **kwargs):
        results, conn = real(*args, **kwargs)
        exc = _rm_sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = 5
        return ((None, exc), *results[1:]), conn

    monkeypatch.setattr(cache_mod, "_run_cache_plan_with_recovery",
                        busy_ingest)
    with monkeypatch.context() as patcher:
        idles = _rm_count_idle_builds(patcher)
        idle = _rm_build(ns)
        assert idles == [1], "precondition: a cooldown idle tick"
    legs = [f.leg for f in idle.sync_failures]
    assert legs.count("panel-retry") == 1 and "sync-cache" in legs, legs
    chip = env._sync_failure_envelope(idle.last_sync_error, idle.sync_failures)
    assert chip["kind"] == "cache_busy", chip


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


def _rm_retained_codex_owners(module):
    """The Codex whole-population owners §5.9 retires, each with the entries
    it still holds (only the non-empty ones): the accounting carrier and
    every derived view cache. The quota observation memo is not one (§5.10
    keeps it), nor is the coherence record naming the derived caches, nor
    the retained projected report and session stores (#862 §1 F3.9 Q9),
    which hold bounded projected components rather than a cold population."""
    sc = sys.modules["_lib_snapshot_cache"]
    held = {"accounting_carrier": len(
        sc._CODEX_ACCOUNTING_CACHE_STATE.get("entries", ()) or ())}
    retained = module._RETAINED_PROJECTION_KEY
    for item in module._CODEX_SOURCE_CACHE_OWNERS:
        if item.name in ("quota_observations", "derived_coherence"):
            continue
        held[item.name] = (len(item.cache.get("entries") or ())
                           if item.name == "visible_population"
                           else sum(1 for key in item.cache
                                    if key != retained))
    return {name: n for name, n in held.items() if n}


#: An estate week inside the `opus-5` coefficient era (2026-07-25 to
#: 2026-09-22), where a stored regime applies (#978).
_RM_CAL_NOW = dt.datetime(2026, 8, 8, 12, 7, 30, tzinfo=dt.timezone.utc)
_RM_CAL_WEEK_START = dt.datetime(2026, 8, 3, tzinfo=dt.timezone.utc)


def _rm_calibrated(monkeypatch):
    """Move the estate into the era and return the hook that stores one
    prediction-ready merged regime centred on the estate's own composition
    (radii of 1, so the population is supported and a projection is
    published)."""
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_RM_NOW", _RM_CAL_NOW)
    monkeypatch.setattr(module, "_RM_WEEK_START", _RM_CAL_WEEK_START)
    monkeypatch.setattr(module, "_RM_WEEK_END",
                        _RM_CAL_WEEK_START + dt.timedelta(days=7))
    monkeypatch.setattr(module, "_RM_SPLIT_EVEN", True)

    def write_regime(_ns):
        import _cctally_quota_model as qmg
        import _lib_quota_model as qm
        era = qm.era_by_id("opus-5")
        probe = [qm.EntryRecord(
            at=_RM_CAL_WEEK_START, model=_RM_MODEL, fresh=100, output=40,
            cache_create_total=7, cache_1h=2, cache_read=11)]
        family_shares, class_shares = qm.aggregate_composition(probe, era=era)
        per_point = qm.weighted_units(probe[0], era) * 20.0
        regime = {
            "effectiveFrom": (_RM_CAL_WEEK_START
                              - dt.timedelta(days=30)).isoformat(),
            "effectiveUntil": None,
            "fingerprint": qm.QUOTA_MODEL_CONSTANTS_FINGERPRINT,
            "algorithmRevision": qm.QUOTA_MODEL_ALGORITHM_REVISION,
            "coefficientEra": "opus-5", "unitsPerPoint": per_point,
            "interval": {"lo": per_point * 0.95, "hi": per_point * 1.05},
            "support": {"days": 26, "segments": 4}, "status": "ok",
            "asOf": _RM_CAL_WEEK_START.isoformat(), "qualifications": [],
            "familyShares": dict(family_shares),
            "classShares": dict(class_shares),
            "familyRadius": 1.0, "classRadius": 1.0,
        }
        path = qmg.calibration_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_rm_json.dumps({
            "schemaVersion": qmg.CALIBRATION_STATE_SCHEMA_VERSION,
            "accounts": {qmg.MERGED_STATE_KEY: {"regimes": [regime]}},
        }) + "\n", encoding="utf-8")

    return write_regime


@pytest.mark.parametrize("mutation", ["append", "delete_interior"])
def test_warm_calibration_reads_slots_and_edges_not_the_week(
        tmp_path, monkeypatch, mutation):
    """#862 T9 (I5a): with a stored regime that validates, the dashboard's
    calibrated projection reads the kernel-2 calibration lanes (complete
    slots from the rollup, the partial end slot from base rows), so its
    base-table work is the same in the small and the doubled estate, never
    a SCAN, and never the per-entry week read; and the published projection
    equals the cold `_calibrated_week_detail` over the same committed state
    (bit for bit: both round the units' exact sum once, §4.2 item 1).
    Detects: a calibration that walks the whole week of entries on
    every warm build (history-sized work) or publishes from lanes stale
    against a mutation."""
    sizes = {}
    for label, distractors in (("small", 12), ("double", 24)):
        setup = _rm_calibrated(monkeypatch)
        calls: list = []
        ns, snap, counts = _rm_measure(
            tmp_path / label, monkeypatch, distractors, mutation,
            setup=setup, fresh_closed_windows=True)
        forecast = sys.modules["_cctally_forecast"]
        assert "calibration" in counts.calls, (
            "non-vacuity: the regime validated and the population was read",
            sorted(counts.calls))
        inputs = snap.forecast.inputs
        assert inputs.calibrated_withheld_code is None, (
            inputs.calibrated_withheld_code)
        assert inputs.calibrated_projection_pct is not None
        real = forecast._week_entry_records
        with monkeypatch.context() as patcher:
            patcher.setattr(forecast, "_week_entry_records",
                            lambda *a, **k: calls.append(a) or real(*a, **k))
            with _rm_cold_build():
                cold = forecast._calibrated_week_detail(
                    _RM_CAL_NOW, inputs.week_start_at, inputs.week_end_at,
                    account_key=None)
        assert calls, "non-vacuity: the comparison is against the cold read"
        assert cold.code is None
        for field in ("projection_pct", "consumption_pct",
                      "consumption_lo", "consumption_hi", "headroom_pct"):
            warm = getattr(inputs, {
                "projection_pct": "calibrated_projection_pct",
                "consumption_pct": "calibrated_consumption_pct",
                "headroom_pct": "calibrated_headroom_pct",
            }.get(field, "calibrated_consumption_interval"))
            if field == "consumption_lo":
                warm = warm[0]
            elif field == "consumption_hi":
                warm = warm[1]
            assert _rm_close(warm, getattr(cold, field)), (field, warm, cold)
        sizes[label] = (counts.rows.get("calibration", 0),
                        counts.steps.get("calibration", 0),
                        counts.scans.get("calibration"))
    assert sizes["small"] == sizes["double"] and sizes["small"][2] is None, (
        f"calibration base-table (rows, steps, scans) must not move with the "
        f"retained history: {sizes}")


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


@pytest.mark.parametrize("mutation", ("append", "delete_interior"))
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

#: The Codex cold population readers the projections replace (§5.9). A warm
#: build with a matching Codex cut calls none of them.
_RM_CODEX_COLD_AGGREGATORS = (
    "build_cached_codex_accounting", "load_qualified_codex_entries",
    "_load_qualified_codex_rows", "query_qualified_codex_entries",
    "load_cached_rooted_codex_accounting_entries", "codex_quota_breakdown",
)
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


@pytest.mark.parametrize("mutation, health_class", (
    ("append", None), ("delete", None), ("append", "missing_key")))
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


def _rm_codex_share_measure(tmp_path, monkeypatch, history):
    """A custom-period Codex share (``_share_codex_state_for_period``) over
    a matching cut, its counted work, and the same share with no cut."""
    import json
    import _cctally_read_model_query as query
    ns, cache, stats, _module = _rm_codex_world(
        tmp_path, monkeypatch, history=history)
    try:
        _rm_codex_drain(ns)
    finally:
        cache.close()
        stats.close()
    share = sys.modules["_cctally_dashboard_share"]
    options = {"period": {"kind": "custom", "start": "2026-07-01T00:00:00Z",
                          "end": "2026-07-19T00:00:00Z"}}

    def call():
        state = share._share_codex_state_for_period(
            SimpleNamespace(codex_root_scope=None), panel="daily",
            options=options)
        # The estate's quota rows end before the period, so the hero card
        # withholds its cycle (``partial``); every accounting panel serves.
        assert state.availability != "unavailable", state.warnings
        return json.dumps({"availability": state.availability,
                           "warnings": [w.code for w in state.warnings],
                           "data": _rm_plain(state.data)},
                          sort_keys=True, default=str)

    module = sys.modules[__name__]
    counts = _RmCounts()
    with monkeypatch.context() as patcher:
        patcher.setattr(module, "_RM_CONSUMERS",
                        {"_share_codex_state_for_period": "route"})
        patcher.setattr(module, "_RM_BASE_TABLES", _rm_re.compile(
            r"\b(codex_session_entries|codex_conversation_threads"
            r"|codex_session_files)\b|" + _RM_PROJECTION_TABLES.pattern))
        _rm_install_counting(patcher, counts)
        warm = call()
    with monkeypatch.context() as patcher:
        patcher.setattr(query, "capture_cut", lambda *_a, **_k: None)
        cold = call()
    return warm, cold, (counts.rows.get("route", 0),
                        counts.steps.get("route", 0))


def test_codex_share_period_reads_its_range_not_the_history(
        tmp_path, monkeypatch):
    """#862 T12 (§5.8, §8.2 *Routes*): a past/custom Codex share reads its
    requested range and the independent seven-day card population from the
    projections over one matching cut captured in the route's own query
    session: byte-equal to the cold share, and with the same work (rows
    fetched over the Codex base and projection tables) while same-key
    history before the range (older copies of every rollout's entries) and
    distinct expired identities (history rollouts with their own threads
    and file aliases) are added. Detects: a share override that re-runs the
    cold capture (the whole metadata inventory and every thread and alias)
    on the request path."""
    small_warm, small_cold, small = _rm_codex_share_measure(
        tmp_path / "small", monkeypatch, 0)
    big_warm, big_cold, big = _rm_codex_share_measure(
        tmp_path / "history", monkeypatch, 3)
    assert small[0] > 0, "non-vacuity: the share's reads were counted"
    # Rows, exact, as the warm Codex publication test counts them (one
    # alias lookup's VM steps vary by a step with the threads table's size).
    assert small[0] == big[0], (
        f"a Codex share read (rows, VM steps) {small} on the small estate "
        f"and {big} with retained history before its range")
    assert small_warm == small_cold and big_warm == big_cold, (
        "the projected Codex share must equal the cold share")
    import json
    def fixed(text):
        # A session row states its whole lifetime, which the same-key
        # history copies (older entries of the same rollouts) extend in the
        # cold share as well; project keys name the estate's own root.
        value = _rm_without_keys(json.loads(text))
        for row in value["data"]["sessions"]["rows"]:
            for name in ("started_at", "duration_min", "project_key"):
                row.pop(name, None)
        # Rows tied on cost are ordered by their (root-specific) key.
        rows = value["data"]["projects"]["rows"]
        # Colliding labels get their `label (N)` ordinals in the order of
        # their opaque keys (`collision_safe_project_label_map`), which hash
        # the estate's own root path: which project is `api (1)` follows the
        # tmp directory, never the history (#862 I8f: basetemp A failed 6/6,
        # B and C passed 6/6, under any hash seed). The rows are compared
        # with the ordinal stripped; the label set is compared whole below.
        for row in rows:
            row["label"] = _rm_re.sub(r" \(\d+\)$", "", str(row["label"]))
        rows.sort(key=lambda row: json.dumps(row, sort_keys=True))
        return value

    def labels(text):
        return sorted(str(row["label"]) for row in
                      json.loads(text)["data"]["projects"]["rows"])

    assert labels(small_warm) == labels(big_warm), (
        "history outside the range changed the project labels")
    moved = _rm_leaf_diff(fixed(small_warm), fixed(big_warm))
    assert not moved, f"the share moved with history outside it: {moved}"
    assert json.loads(small_warm)["data"]["periods"]["daily"]["rows"], (
        "non-vacuity: the range holds Codex activity")


def test_a_codex_share_leaves_the_owner_caches_as_its_builds_left_them(
        tmp_path, monkeypatch):
    """#862 §5.8 (FIX3b item 2): a custom-period Codex share between two
    owner builds serves only its request. The owner's Codex source caches
    keep their charges and contents, the publish epoch does not move (so no
    owner publication is refused into a cold rebuild), and the owner's next
    build still reuses its Codex generation with no capture. Detects the
    share fold that reset the owner's caches and refilled them with its own
    request-local population on a request thread. #888 S2 L9: nor may
    it, projected or cold, move the owner's consumed-accounting record."""
    import json
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        snap = _rm_codex_build(ns)
        codex = snap.source_bundle.sources["codex"]
        assert module._CODEX_BUDGET_PROJECTED_KEY in codex.clock_data, (
            "non-vacuity: the owner serves Codex from its projection")

        def charges():
            return tuple((owner.name, owner.retained_bytes(), len(owner.cache))
                         for owner in module._CODEX_SOURCE_CACHE_OWNERS)

        before = charges()
        epoch = module._CODEX_SOURCE_PUBLISH_EPOCH
        share = sys.modules["_cctally_dashboard_share"]
        options = {"period": {"kind": "custom",
                              "start": "2026-07-01T00:00:00Z",
                              "end": "2026-07-19T00:00:00Z"}}

        def call():
            state = share._share_codex_state_for_period(
                snap, panel="daily", options=options)
            return json.dumps({"availability": state.availability,
                               "data": _rm_plain(state.data)},
                              sort_keys=True, default=str)

        sc = sys.modules["_lib_snapshot_cache"]
        record = sc.codex_accounting_consumed_record()
        consumed = sc.codex_accounting_consumed_provenance()
        assert record is not None and record.token == consumed
        served = call()
        assert json.loads(served)["data"]["sessions"]["rows"], (
            "non-vacuity: the share folded a Codex population")
        # #888 S2 L9: the route-private fold, projected or cold, never
        # moves the owner's consumed record or token.
        with monkeypatch.context() as patcher:
            patcher.setattr(sys.modules["_cctally_read_model_query"],
                            "capture_cut", lambda *_a, **_k: None)
            call()
        assert sc.codex_accounting_consumed_record() == record, (
            "a custom-period share moved the owner's consumed record")
        assert sc.codex_accounting_consumed_provenance() == consumed
        assert charges() == before, (
            "the share changed the owner's Codex cache charges",
            before, charges())
        assert module._CODEX_SOURCE_PUBLISH_EPOCH == epoch, (
            "the share published into the owner's cache generation")
        assert call() == served, "the share is not repeatable"
        with monkeypatch.context() as patcher:
            calls = _rm_count_projected_captures(patcher, module)
            after = _rm_codex_build(ns)
        assert calls == [] and after.source_bundle.sources[
            "codex"] is codex, ("the owner's next build did not reuse its "
                                "Codex generation", calls)
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("first", ["owner", "share"])
def test_a_codex_share_overlapping_an_owner_capture_leaves_it_alone(
        tmp_path, monkeypatch, first):
    """#862 §5.8, FIX5 item 5 (recheck P2): FIX3b's route discard fell back
    to publishing whenever another build's journal was open or the epoch
    had moved, and its test placed the share only between owner builds. A
    custom-period Codex share whose fold overlaps an owner build's capture,
    in either completion order (``first``: the one whose capture is open
    when the other starts), must neither publish into nor clear the owner's
    state: the share's bytes are the isolated share's, and the owner's
    cache contents, publish epoch and next reuse are an owner-only
    control's. Detects: a share that publishes its request-local
    generation into the owner's caches, or makes the owner's publication
    fail into a cold drop, when the two folds overlap."""
    import json
    import _lib_snapshot_cache as sc
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    share = sys.modules["_cctally_dashboard_share"]
    options = {"period": {"kind": "custom",
                          "start": "2026-07-01T00:00:00Z",
                          "end": "2026-07-19T00:00:00Z"}}

    def charges():
        # The retained keys of every owner. Byte charges are estimates whose
        # value depends on a build's object sharing, so they are not stable
        # between two equal owner-only builds; the keys are.
        return tuple((owner.name, tuple(sorted(repr(key)
                                               for key in owner.cache)))
                     for owner in module._CODEX_SOURCE_CACHE_OWNERS)

    def render(snap):
        state = share._share_codex_state_for_period(
            snap, panel="daily", options=options)
        return json.dumps({"availability": state.availability,
                           "data": _rm_plain(state.data)},
                          sort_keys=True, default=str)

    def cold():
        # No reuse at all: the next owner build captures and folds.
        module.reset_codex_source_caches()
        sc.reset_codex_accounting_cache_state()
        sc.reset_dispatch_state()

    try:
        # No projection: the owner folds through its retained source caches,
        # which is the state an overlapping share can publish into or clear.
        # (Under a covering cut those caches are released and hold nothing.)
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        # The owner-only control and the isolated share.
        cold()
        epoch0 = module._CODEX_SOURCE_PUBLISH_EPOCH
        control_snap = _rm_codex_build(ns)
        control = (charges(), module._CODEX_SOURCE_PUBLISH_EPOCH - epoch0)
        assert any(keys for _name, keys in control[0]), (
            "non-vacuity: the owner retains Codex source caches", control)
        isolated = render(control_snap)
        assert json.loads(isolated)["data"]["sessions"]["rows"], (
            "non-vacuity: the share folds a Codex population")
        cold()
        epoch0 = module._CODEX_SOURCE_PUBLISH_EPOCH
        _rm_codex_build(ns)
        assert (charges(), module._CODEX_SOURCE_PUBLISH_EPOCH - epoch0) == (
            control), "precondition: two owner-only builds retain alike"
        cold()

        real_open = module._open_codex_source_overlay
        owner_ident = threading.get_ident()
        second = "share" if first == "owner" else "owner"
        paused = threading.Event()
        arrived = {"owner": threading.Event(), "share": threading.Event()}
        opened = {"owner": threading.Event(), "share": threading.Event()}

        def who():
            return ("owner" if threading.get_ident() == owner_ident
                    else "share")

        def opening():
            # ``first`` holds its journal open until ``second`` has arrived
            # to open its own, and then until ``second`` has opened it (a
            # bounded grace: a ``second`` that waits for ``first`` to close
            # never opens here). Without an exclusion both folds then run
            # with both journals open, completing in either order.
            me = who()
            arrived[me].set()
            overlay = real_open()
            opened[me].set()
            if me == first and not paused.is_set():
                paused.set()
                assert arrived[second].wait(PRESENCE_BACKSTOP_SECONDS)
                opened[second].wait(1.0)
            return overlay

        monkeypatch.setattr(module, "_open_codex_source_overlay", opening)
        out: dict = {}

        def share_main():
            import _cctally_core
            try:
                # A request thread, at the share route's `query` ceiling.
                with _cctally_core.establish_authority("query"):
                    out["share"] = render(control_snap)
            except BaseException as exc:  # noqa: BLE001 - reported below
                out["share_error"] = exc

        epoch1 = module._CODEX_SOURCE_PUBLISH_EPOCH
        sharer = threading.Thread(target=share_main, daemon=True)
        if first == "share":
            sharer.start()
            assert paused.wait(PRESENCE_BACKSTOP_SECONDS), out
            snap = _rm_codex_build(ns)
        else:
            def start_share():
                if paused.wait(PRESENCE_BACKSTOP_SECONDS):
                    sharer.start()
            starter = threading.Thread(target=start_share, daemon=True)
            starter.start()
            snap = _rm_codex_build(ns)
            starter.join(PRESENCE_BACKSTOP_SECONDS)
        sharer.join(PRESENCE_BACKSTOP_SECONDS)
        assert paused.is_set() and arrived[second].is_set(), (
            "non-vacuity: the second fold arrived while the first's capture "
            "was open")
        assert "share_error" not in out, out.get("share_error")
        assert out.get("share") == isolated, (
            "the overlapping share's bytes are not the isolated share's")
        overlapped = (charges(), module._CODEX_SOURCE_PUBLISH_EPOCH - epoch1)
        assert overlapped == control, (
            "the overlapping share changed the owner's Codex caches or "
            "publish epoch", overlapped, control)
        codex = snap.source_bundle.sources["codex"]
        with monkeypatch.context() as patcher:
            calls = _rm_count_projected_captures(patcher, module)
            after = _rm_codex_build(ns)
        assert calls == [] and after.source_bundle.sources[
            "codex"] is codex, ("the owner's next build did not reuse its "
                                "Codex generation", calls)
    finally:
        cache.close()
        stats.close()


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


@pytest.mark.parametrize("mutation", ("append", "delete"))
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


def _rm_codex_fold_work(tmp_path, monkeypatch, *, density, history):
    """The warm Codex fold after one append, counted: every retained-graph
    walk step (``_lib_retained_size``'s visit test), in all and by the
    declared cache owner whose charge took it, and every whole-map
    iteration of the build's conversation-metadata path map. Returns
    ``(walks, walks by owner, scans, published row counts)``."""
    import threading
    import _lib_retained_size as rs
    ns, cache, stats, module = _rm_codex_world(
        tmp_path, monkeypatch, density=density, history=history)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        _rm_codex_warm_build(ns, stats)
        _rm_codex_mutate(cache, "append", 910_001)
        _rm_codex_drain(ns)
        identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
        counts = {"walks": 0, "scans": 0}
        by_owner: dict[str, int] = {}
        charging = threading.local()
        real_contains = rs._CompactObjectIdSet.__contains__
        real_iter = module._TitledCodexMetadata.__iter__
        real_charge = module._ObservedCacheMixin._charge

        def contains(self, object_id):
            counts["walks"] += 1
            name = getattr(charging, "owner", None)
            if name is not None:
                by_owner[name] = by_owner.get(name, 0) + 1
            return real_contains(self, object_id)

        def titled_iter(self):
            counts["scans"] += 1
            return real_iter(self)

        def charge(self, key, value):
            charging.owner = self._cache_owner_name
            try:
                return real_charge(self, key, value)
            finally:
                charging.owner = None

        with _rm_codex_cut(), monkeypatch.context() as patcher:
            patcher.setattr(rs._CompactObjectIdSet, "__contains__", contains)
            patcher.setattr(module._TitledCodexMetadata, "__iter__",
                            titled_iter)
            patcher.setattr(module._ObservedCacheMixin, "_charge", charge)
            bundle = _build_source_bundle(ns, stats, identity)
        state = bundle.sources["codex"]
        assert module._CODEX_BUDGET_PROJECTED_KEY in (
            state.clock_data or {}), "non-vacuity: a projected build"
        shape = (len(state.data["sessions"]["rows"]),
                 len(state.data["projects"]["rows"]),
                 len(state.data["periods"]["daily"]["rows"]),
                 len(state.data["accounts"]))
        return counts["walks"], by_owner, counts["scans"], shape
    finally:
        cache.close()
        stats.close()


def test_warm_codex_fold_walks_and_scans_do_not_grow_with_history(
        tmp_path, monkeypatch):
    """#862 §1 F3.3 (D-TC3 Q3/Q6): under Codex activity every capture is
    projected, and the fold that follows it cost 9.5 s at current size and
    about 40 s at double, on every changed version: a linear search of the
    conversation-metadata path map for every session row its own rollout
    missed, and F1.5's accelerator charge re-walking every retained entry a
    delta-advanced cache rewrote (3.9 M walk steps per fold). With the
    published result and the delta fixed, three times the history before
    every window (the acceptance's unrelated history) adds no retained-graph
    walk step and no whole-map scan, and the path map is scanned at most
    once. Counts, not times. Detects: a per-row metadata search, or a fold
    walk that grows with history outside the published windows."""
    small = _rm_codex_fold_work(tmp_path / "small", monkeypatch, density=0,
                                history=0)
    big = _rm_codex_fold_work(tmp_path / "big", monkeypatch, density=0,
                              history=3)
    assert small[3] == big[3], "precondition: the same published rows"
    assert small[0] > 0, "non-vacuity: the fold charged its caches"
    assert big[0] == small[0], (
        f"the warm Codex fold walked {small[0]} retained-graph steps on the "
        f"small estate and {big[0]} with unrelated history")
    assert big[2] == small[2] and small[2] <= 1, (
        f"the fold scanned the path map {small[2]} times on the small "
        f"estate and {big[2]} with unrelated history")


def test_warm_codex_fold_charge_does_not_walk_unchanged_group_entries(
        tmp_path, monkeypatch):
    """#862 §1 F3.3: the session, period and weekly view caches keep, beside
    each view, groups that hold every entry of the history, and carry the
    unchanged groups forward by identity at every changed version. Their
    accelerator charge walked every entry of every group again at each
    replacement (D-TC3 Q6: 3.9 M walk steps a fold). With the published
    result fixed and six times denser contribution groups, one append's
    charge of those three caches takes the same walk steps. Detects: an
    accelerator charge that re-walks the unchanged components of the
    entries it replaces."""
    small = _rm_codex_fold_work(tmp_path / "small", monkeypatch, density=0,
                                history=0)
    dense = _rm_codex_fold_work(tmp_path / "dense", monkeypatch, density=6,
                                history=0)
    assert small[3] == dense[3], "precondition: the same published rows"
    views = ("session_views", "period_views", "weekly_views")
    found = {name: (small[1].get(name, 0), dense[1].get(name, 0))
             for name in views}
    assert all(walks for walks, _dense in found.values()), (
        "non-vacuity: each view cache was charged", found)
    assert all(a == b for a, b in found.values()), (
        f"the view caches' charge walked more steps with denser groups "
        f"(small, dense): {found}")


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


def _rm_retained_work(tmp_path, monkeypatch, *, extra):
    """The second of two dashboard publications over the retained estate,
    after one same-id amount change, counted: every retained-graph walk
    step, the entries every cache-report day freeze and every session fold
    took, and the entries the report was handed. Returns the counts and
    whether the published Codex equals a cold build."""
    import _lib_retained_size as rs
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_retained_estate(cache, extra=extra)
        _rm_codex_drain(ns)
        _rm_codex_build(ns)
        _rm_retained_mutate(cache, "amount")
        _rm_codex_drain(ns)
        crk = sys.modules["_lib_cache_report"]
        agg = sys.modules["_lib_aggregators"]
        counts = {"walks": 0, "freeze": 0, "sessions": 0, "report": 0}
        real_contains = rs._CompactObjectIdSet.__contains__
        real_freeze = crk._aggregate_cache_by_day
        real_sessions = agg._aggregate_codex_sessions_keyed
        real_report = module._codex_cache_report_wire

        def contains(self, object_id):
            counts["walks"] += 1
            return real_contains(self, object_id)

        def freeze(entries, *a, **k):
            entries = list(entries)
            counts["freeze"] += len(entries)
            return real_freeze(entries, *a, **k)

        def sessions(entries, *a, **k):
            entries = list(entries)
            counts["sessions"] += len(entries)
            return real_sessions(entries, *a, **k)

        def report(entries, *a, **k):
            entries = tuple(entries)
            counts["report"] += len(entries)
            return real_report(entries, *a, **k)

        with monkeypatch.context() as patcher:
            calls = _rm_count_projected_captures(patcher, module)
            patcher.setattr(rs._CompactObjectIdSet, "__contains__", contains)
            patcher.setattr(crk, "_aggregate_cache_by_day", freeze)
            patcher.setattr(agg, "_aggregate_codex_sessions_keyed", sessions)
            patcher.setattr(module, "_codex_cache_report_wire", report)
            snap = _rm_codex_build(ns)
        assert calls == [True], ("non-vacuity: one projected fold", calls)
        codex = snap.source_bundle.sources["codex"]
        assert codex.data.get("account_scopes"), (
            "non-vacuity: the publication has account children")
        truth = _rm_codex_truth(ns, monkeypatch)
        _rm_assert_codex_equal(snap, truth, "the retained Codex")
        return counts
    finally:
        cache.close()
        stats.close()


def test_a_projected_codex_fold_retains_unaffected_report_and_session_work(
        tmp_path, monkeypatch):
    """#862 §1 F3.9 Q9 (F3.3): a warm projected dashboard publication with
    two accounts over several days, advanced by a same-id amount change in
    one session on one day, publishes cold-identical parent and child wires
    while folding only what the change touched: with further contribution
    groups on days and in sessions the change does not touch, the report's
    day freezes, the session folds and the retained-graph walk steps are
    unchanged, though the report is handed more entries. Detects the
    projected fold that rebuilt and recharged the whole 14-day report window
    and the whole session view on every changed version (2.26 s and 3.24 M
    walk steps, plus 0.54 s and 0.32 M, per fold at current size)."""
    small = _rm_retained_work(tmp_path / "small", monkeypatch, extra=False)
    big = _rm_retained_work(tmp_path / "big", monkeypatch, extra=True)
    assert big["report"] > small["report"], (
        "non-vacuity: the extra groups reach the report", small, big)
    assert small["freeze"] > 0 and small["sessions"] > 0, (
        "non-vacuity: the change was folded", small)
    unchanged = {name: (small[name], big[name])
                 for name in ("freeze", "sessions", "walks")}
    assert all(a == b for a, b in unchanged.values()), (
        "the warm projected fold revisited unaffected report days, session "
        f"groups or retained components (small, extra): {unchanged}")


@pytest.mark.parametrize(
    "case", ("day", "account", "delete", "cutoff", "relabel", "store"))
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


def test_an_account_whose_every_session_spans_accounts_keeps_its_rows(
        tmp_path, monkeypatch):
    """#862 R3-E R4: an account child's retained session scope was pruned
    whenever none of its groups was one of the parent's, so an account
    whose every session spans accounts (each child group a strict subset of
    the parent's) lost its scope at every parent change and re-aggregated
    all its groups on every build. After an unrelated change in the other
    account, that child's groups are kept as the same objects, and the
    publication equals a cold build. Detects: child scopes pruned by group
    identity rather than by the accounts the parent population holds."""
    from test_dashboard_accounts_wire import _ACCT_A, _ACCT_B
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_retained_estate(cache)
        _rm_codex_drain(ns)
        _rm_codex_build(ns)
        # Every account-A session spans accounts: one entry of each of its
        # two estate sessions moves to B, and its other rows move to B.
        for session in (0, 1):
            path, _c, _s, stamp = _rm_retained_row(_ACCT_A, session, 1, 1)
            cache.execute(
                "UPDATE codex_session_entries SET account_key = ?"
                " WHERE source_path = ? AND timestamp_utc = ?",
                (_ACCT_B, path, stamp.isoformat()))
        cache.execute(
            "UPDATE codex_session_entries SET account_key = ?"
            " WHERE account_key = ? AND source_path NOT LIKE '/retained/%'",
            (_ACCT_B, _ACCT_A))
        cache.commit()
        _rm_codex_drain(ns)
        _rm_codex_build(ns)
        _owner, store = _rm_retained_stores(module)["session_views"]
        parent = {id(group) for group in store.scopes[""].values()}
        child = dict(store.scopes.get(_ACCT_A) or {})
        assert len(child) == 2 and not any(
            id(group) in parent for group in child.values()), (
            "non-vacuity: every account-A session spans accounts",
            sorted(child), len(store.scopes[""]))
        # An unrelated change in account B's first session.
        path, conversation, session_id, stamp = _rm_retained_row(
            _ACCT_B, 0, 2, 0)
        row = cache.execute(
            "SELECT model, input_tokens, cached_input_tokens, output_tokens,"
            " reasoning_output_tokens, total_tokens, source_root_key FROM"
            " codex_session_entries WHERE source_path = ?"
            " AND timestamp_utc = ?", (path, stamp.isoformat())).fetchone()
        cache.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " timestamp_utc, session_id, model, input_tokens,"
            " cached_input_tokens, output_tokens, reasoning_output_tokens,"
            " total_tokens, source_root_key, conversation_key, account_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (path, 995_101, (stamp + dt.timedelta(seconds=30)).isoformat(),
             session_id, *row, conversation, _ACCT_B))
        cache.commit()
        _rm_codex_drain(ns)
        with monkeypatch.context() as patcher:
            calls = _rm_count_projected_captures(patcher, module)
            snap = _rm_codex_build(ns)
        assert calls == [True], ("non-vacuity: one projected fold", calls)
        _owner, after = _rm_retained_stores(module)["session_views"]
        assert after is not store, "non-vacuity: the change was folded"
        kept = after.scopes.get(_ACCT_A) or {}
        assert kept.keys() == child.keys() and all(
            kept[key] is group for key, group in child.items()), (
            "the spanning account's session groups were re-aggregated")
        _rm_assert_codex_equal(snap, _rm_codex_truth(ns, monkeypatch),
                               "spanning account")
    finally:
        cache.close()
        stats.close()


def _rm_retained_stores(module):
    """``{owner name: (owner, store)}`` for the two retained projected
    stores (#862 §1 F3.9 Q9) the owners currently hold."""
    key = module._RETAINED_PROJECTION_KEY
    return {owner.name: (owner, owner.cache.get(key))
            for owner in module._CODEX_SOURCE_CACHE_OWNERS
            if owner.name in ("cache_report_rows", "session_views")}


def _rm_assert_retained_charges(module, label):
    """Each retained store's charge agrees with an independent ownership
    walk of it, and the two walked together count no object twice."""
    import _lib_retained_size as rs
    stores = _rm_retained_stores(module)
    key = module._RETAINED_PROJECTION_KEY
    held = [store for _owner, store in stores.values() if store is not None]
    for name, (owner, store) in stores.items():
        if store is None:
            assert owner.entry_bytes(key) == 0, (label, name)
            continue
        walked = rs.retained_size_bytes(
            store, borrowed=module._interpreter_shared)
        charged = owner.entry_bytes(key)
        assert 0.9 * walked <= charged <= 1.1 * walked, (
            f"{label}: the {name} store charges {charged} bytes against an "
            f"ownership walk of {walked}")
    if len(held) == 2:
        together = rs.retained_size_bytes(
            tuple(held), borrowed=module._interpreter_shared)
        alone = sum(rs.retained_size_bytes(
            store, borrowed=module._interpreter_shared) for store in held)
        assert together >= 0.98 * alone, (
            f"{label}: the two stores share objects ({together} < {alone})")


def test_the_retained_projection_stores_reuse_and_charge_their_components(
        tmp_path, monkeypatch):
    """#862 §1 F3.9 Q9: a warm projected fold after a same-id amount change
    in one session on one day keeps every other account-day shard, frozen
    report day and session group as the same object, and each retained
    store's charge agrees with an independent ownership walk through a
    replacement, a discarded build (which leaves the installed stores as
    they were), an oversized refusal, an eviction and a clear. Detects a
    retained component rebuilt though unchanged, a store charged twice or
    not at all, and a rejected build that advances the stores."""
    from test_dashboard_accounts_wire import _ACCT_A
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    key = module._RETAINED_PROJECTION_KEY
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_retained_estate(cache)
        _rm_codex_drain(ns)
        _rm_codex_build(ns)
        _rm_assert_retained_charges(module, "first")
        before = {name: store
                  for name, (_o, store) in _rm_retained_stores(module).items()}
        assert all(isinstance(store, (module._RetainedReport,
                                      module._RetainedSessions))
                   for store in before.values()), (
            "non-vacuity: a projected build retains both stores", before)
        report, sessions = (before["cache_report_rows"],
                            before["session_views"])
        changed_day = _RM_RETAINED_DAYS[3].strftime("%Y-%m-%d")
        _rm_retained_mutate(cache, "amount")
        _rm_codex_drain(ns)
        _rm_codex_build(ns)
        _rm_assert_retained_charges(module, "replacement")
        after = {name: store
                 for name, (_o, store) in _rm_retained_stores(module).items()}
        new_report, new_sessions = (after["cache_report_rows"],
                                    after["session_views"])
        assert new_report is not report, "non-vacuity: the change was folded"
        rebuilt = sorted(
            shard_key for shard_key, shard in new_report.shards.items()
            if report.shards.get(shard_key) is not shard)
        assert rebuilt == [(changed_day, _ACCT_A)], (
            "only the changed account-day shard is rebuilt", rebuilt)
        redays = sorted(
            day_key for day_key, day in new_report.days.items()
            if report.days.get(day_key) is not day)
        assert redays and all(day_key[1] == changed_day
                              and day_key[0] in ("", _ACCT_A)
                              for day_key in redays), (
            "only the changed day of the parent and its account refreezes",
            redays)
        regrouped = {
            scope: sorted(group_key for group_key, group in groups.items()
                          if sessions.scopes.get(scope, {}).get(group_key)
                          is not group)
            for scope, groups in new_sessions.scopes.items()}
        assert all(len(found) <= 1 for found in regrouped.values()) and any(
            regrouped.values()), (
            "only the changed session group is folded", regrouped)
        assert new_sessions.scopes[""] and all(
            group is new_sessions.scopes[""].get(group_key)
            for scope, groups in new_sessions.scopes.items() if scope
            for group_key, group in groups.items()), (
            "the account children share the parent's session groups")

        # A discarded build leaves the installed stores as they were.
        _rm_retained_mutate(cache, "delete", 995_002)
        _rm_codex_drain(ns)
        real = module._build_codex_source_state

        def fail(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError("synthetic build failure")

        installed = {name: (store, owner.entry_bytes(key))
                     for name, (owner, store)
                     in _rm_retained_stores(module).items()}
        with monkeypatch.context() as patcher:
            patcher.setattr(module, "_build_codex_source_state", fail)
            try:
                _rm_codex_build(ns)
            except RuntimeError:
                pass
        assert {name: (store, owner.entry_bytes(key))
                for name, (owner, store)
                in _rm_retained_stores(module).items()} == installed, (
            "a discarded build advanced the retained stores")
        _rm_assert_retained_charges(module, "discard")

        # An oversized store is computed, used and not retained.
        with monkeypatch.context() as patcher:
            patcher.setattr(module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", 64)
            _rm_codex_build(ns)
        assert all(store is None
                   for _o, store in _rm_retained_stores(module).values()), (
            "an oversized retained store was admitted")
        _rm_assert_retained_charges(module, "oversized refusal")

        _rm_retained_mutate(cache, "day", 995_003)
        _rm_codex_drain(ns)
        snap = _rm_codex_build(ns)
        _rm_assert_codex_equal(snap, _rm_codex_truth(ns, monkeypatch),
                               "after refusal")
        _rm_assert_retained_charges(module, "rebuilt")
        for name, (owner, store) in _rm_retained_stores(module).items():
            assert store is not None, ("non-vacuity: retained again", name)
            owner.evict(key)
            assert owner.entry_bytes(key) == 0 and key not in owner.cache, (
                "an evicted store is still charged", name)
        session_charge = next(
            owner.charge for owner in module._CODEX_SOURCE_CACHE_OWNERS
            if owner.name == "session_views")
        assert key not in session_charge._held, (
            "the session owner still holds the evicted store's components")
        _rm_codex_build(ns)
        _rm_assert_retained_charges(module, "after eviction")
        module.reset_codex_account_scope_cache()
        assert all(store is None and owner.retained_bytes() == 0
                   for owner, store in _rm_retained_stores(module).values()), (
            "a clear left a retained store charged")
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("mutation", ("append", "delete"))
def test_warm_codex_build_calls_no_cold_population_reader(
        tmp_path, monkeypatch, mutation):
    """#862 T10 build-thread guard (§5.9): a warm source build whose
    matching Codex cut is installed calls neither the accounting carrier nor
    any Codex cold population reader, through any module binding. Detects: a
    Codex consumer that silently drops back to the carrier inside a build
    with a matching cut (a MISS it should not take, an unswitched call site,
    or a reader that raises into the fallback)."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        # A live cycle per account, so the build has an accounting window.
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        _rm_codex_warm_build(ns, stats)
        _rm_codex_mutate(cache, mutation, 910_001)
        _rm_codex_drain(ns)
        identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
        calls: list = []
        wrapped = 0
        with _rm_codex_cut(), monkeypatch.context() as patcher:
            modules = [m for name, m in list(sys.modules.items())
                       if m is not None and (name == "cctally"
                                             or name.startswith(("_cctally",
                                                                 "_lib_")))]
            for module in modules:
                for name in _RM_CODEX_COLD_AGGREGATORS:
                    real = vars(module).get(name)
                    if not callable(real):
                        continue

                    def spy(*args, _real=real, _name=name, **kwargs):
                        calls.append(_name)
                        return _real(*args, **kwargs)

                    patcher.setattr(module, name, spy)
                    wrapped += 1
            bundle = _build_source_bundle(ns, stats, identity)
        assert wrapped >= len(_RM_CODEX_COLD_AGGREGATORS), (
            "non-vacuity: every reader is bound somewhere")
        assert bundle.sources["codex"].data["sessions"]["rows"], (
            "non-vacuity: a full Codex build")
        assert getattr(sys.modules["_cctally_dashboard_sources"],
                       "_CODEX_BUDGET_PROJECTED_KEY", None) in (
            bundle.sources["codex"].clock_data or {}), (
            "non-vacuity: the build read an accounting population")
        assert calls == [], f"cold Codex readers called in a warm build: {calls}"
        # §5.9: no retired whole-population owner outlives the build.
        sources = sys.modules["_cctally_dashboard_sources"]
        assert _rm_retained_codex_owners(sources) == {}, (
            "retired Codex owners still retained after a projection-served "
            f"build: {_rm_retained_codex_owners(sources)}")
    finally:
        cache.close()
        stats.close()


#: A recognized Codex root outside the configured set (#1108): under the
#: build's read scope its absolute paths are withheld from every view.
_RM_EXCLUDED_ROOT = "rm-excluded-root"

#: The chained Codex views (Amendment R5a): each fold's population argument,
#: as ``label: (function, positional index, keyword)``. Their input visits are
#: the elements each fold is handed, summed over the parent and every child.
_RM_CODEX_VIEWS = {
    "periods": ("_cached_codex_period_view", 0, "entries"),
    "weekly": ("_cached_codex_native_weekly_view", 1, "entries"),
    "budget_events": ("_codex_budget_cost_events", 1, "entries"),
    "budget_status": ("_codex_budget_status_domain", 1, "entries"),
    "cards": ("_codex_accounts_wire", None, "population"),
    "quota_blocks": ("_quota_wire", None, "accounting_entries"),
    "quota": ("_quota_read_model", None, "accounting_entries"),
    "hero": ("_build_codex_cycle_accounting", 0, "rows"),
    "sessions": ("_cached_codex_session_view", 0, "entries"),
    "sessions_rooted": ("build_rooted_codex_session_view", 0, "entries"),
    "projects": ("_cached_projects_wire", 2, "entries"),
    "projects_partial": ("_partial_projects_wire", 0, "entries"),
    "cache_report": ("_codex_cache_report_wire", 0, "entries"),
}
#: The views whose published inputs are compact rollup keys (admitted
#: account, slot, model and root): sessions added behind existing keys add
#: none of their inputs.
_RM_CODEX_AGGREGATE_VIEWS = ("periods", "weekly", "budget_events",
                             "budget_status", "cards", "quota_blocks",
                             "quota", "hero")
#: The views charged per rooted session or conversation membership.
_RM_CODEX_MEMBER_VIEWS = ("sessions", "sessions_rooted", "projects",
                          "projects_partial", "cache_report")


def _rm_codex_interleave(cache, count, *, root_key, tag):
    """``count`` extra rollouts under ``root_key``, each its own absolute
    path, conversation, session and healthy thread, holding one entry at each
    instant of the template's ``(account, model)`` rows inside the visible
    window and outside every boundary slot (the `_rm_codex_densify` rule):
    #786's density shape, more sessions and files inside occupied complete
    slots with the same account and model, so every compact rollup key an
    in-scope distractor lands in already exists."""
    template = _rm_codex_template(cache)
    model, account = template[3], template[11]
    chosen = []
    for (text,) in cache.execute(
            "SELECT DISTINCT timestamp_utc FROM codex_session_entries"
            " WHERE model IS ? AND account_key IS ? AND timestamp_utc >= ?"
            " ORDER BY timestamp_utc", (model, account, START.isoformat())):
        stamp = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        if ((stamp.hour, stamp.minute // 15) == (0, 0)
                or stamp >= NOW - dt.timedelta(hours=1)):
            continue
        chosen.append(str(text))
    assert chosen, "precondition: occupied complete slots to interleave in"
    offset = 860_000 + (0 if tag == "excluded" else 100_000)
    for index in range(count):
        path = f"/rm-{tag}/rollout-{index}.jsonl"
        conversation = f"conv-rm-{tag}-{index}"
        cache.execute(
            "INSERT OR REPLACE INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id, "
            " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
            " source_kind, thread_source_json, model_provider, "
            " context_window, first_seen_utc, last_seen_utc) "
            "VALUES (?,?,?,?,NULL,?,?,NULL,'rollout',NULL,'openai',NULL,?,?)",
            (conversation, root_key, f"native-rm-{tag}-{index}",
             f"native-rm-{tag}-{index}", path, f"/rm-{tag}/project",
             chosen[0], chosen[-1]))
        for text in chosen:
            offset += 1
            cache.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, reasoning_output_tokens,"
                " total_tokens, source_root_key, conversation_key,"
                " account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, offset, text, f"session-rm-{tag}-{index}", model,
                 70 + index, 9, 21, 4, 91 + index, root_key, conversation,
                 account))
    cache.commit()


def _rm_codex_spy_views(patcher, module, visits):
    """Count each chained view's input visits (`_RM_CODEX_VIEWS`)."""
    for label, (name, position, keyword) in _RM_CODEX_VIEWS.items():
        real = getattr(module, name)

        def spy(*args, _real=real, _label=label, _position=position,
                _keyword=keyword, **kwargs):
            if _keyword in kwargs:
                kwargs[_keyword] = tuple(kwargs[_keyword])
                n = len(kwargs[_keyword])
            elif _position is not None and len(args) > _position:
                args = (*args[:_position], tuple(args[_position]),
                        *args[_position + 1:])
                n = len(args[_position])
            else:
                n = 0
            visits[_label] = visits.get(_label, 0) + n
            return _real(*args, **kwargs)

        patcher.setattr(module, name, spy)


def _rm_codex_excluded_unqualified(cache, count):
    """``count`` unqualified identities of `_RM_EXCLUDED_ROOT` (#862 FR-D2
    F6), each its own absolute rollout: a ``missing`` one (no thread) or,
    every third, a ``malformed`` one (an undecodable thread ``cwd``), with
    two usable entries and two refused rows (a non-integer token) inside
    whole hours of the accounting and detail windows, two days before
    ``NOW``: genuine unqualified and refused members of an excluded root,
    which no reader under the scope publishes or counts."""
    template = _rm_codex_template(cache)
    base = NOW - dt.timedelta(days=2) + dt.timedelta(hours=5)
    for index in range(count):
        path = f"/rm-xq/rollout-{index}.jsonl"
        conversation = f"conv-rm-xq-{index}"
        if index % 3 == 2:
            cache.execute(
                "INSERT INTO codex_conversation_threads "
                "(conversation_key, source_root_key, native_thread_id, "
                " root_thread_id, parent_thread_id, source_path, cwd, "
                " git_json, source_kind, thread_source_json, model_provider, "
                " context_window, first_seen_utc, last_seen_utc) "
                "VALUES (?,?,?,?,NULL,?,?,NULL,'rollout',NULL,'openai',"
                "NULL,?,?)",
                (conversation, _RM_EXCLUDED_ROOT, f"native-rm-xq-{index}",
                 f"native-rm-xq-{index}", path, b"\xff\xfe",
                 base.isoformat(), base.isoformat()))
        for offset, minutes in enumerate((3, 9, 21, 27)):
            stamp = base + dt.timedelta(minutes=minutes + index % 20)
            cache.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, reasoning_output_tokens,"
                " total_tokens, source_root_key, conversation_key, account_key)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, offset, stamp.isoformat(), f"session-rm-xq-{index}",
                 template[3], "12a" if offset >= 2 else 300 + offset, 40, 60,
                 6, 360, _RM_EXCLUDED_ROOT, conversation, template[11]))
    cache.commit()


def _rm_codex_scoped_measure(tmp_path, monkeypatch, *, excluded, inscope,
                             metadata, unqualified=0):
    """One warm Codex source build after the same visible append to the
    configured root, under a recognized read scope that excludes
    `_RM_EXCLUDED_ROOT`, with ``excluded`` and ``inscope`` interleaved
    rollouts (`_rm_codex_interleave`) and ``unqualified`` unqualified and
    refused identities of the excluded root
    (`_rm_codex_excluded_unqualified`). ``metadata="mixed"`` adds a
    missing-key session per account (the partial-metadata generation).
    Returns the capture's projection and base-table (rows, VM steps), each
    chained view's input visits, how many contribution groups of an
    excluded root the capture fetched, the published Codex state and the
    same generation built cold."""
    from test_dashboard_source_read_model import _cache_root_key
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    # After the world loads the script, which replaces the sibling modules.
    import _cctally_cache
    import _cctally_read_model_query as query
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        if metadata == "mixed":
            _rm_codex_seed_class(cache, "missing_key")
        root = _cache_root_key(cache)
        _rm_codex_interleave(cache, excluded, root_key=_RM_EXCLUDED_ROOT,
                             tag="excluded")
        _rm_codex_interleave(cache, inscope, root_key=root, tag="inscope")
        _rm_codex_excluded_unqualified(cache, unqualified)
        scope = _cctally_cache._CodexPruneScope(
            configured_root_keys=frozenset({root}),
            recognized_root_keys=frozenset({root, _RM_EXCLUDED_ROOT}))
        _rm_codex_drain(ns)
        with _rm_codex_cut():
            _build_source_bundle(ns, stats, codex_root_scope=scope)
        _rm_codex_mutate(cache, "append", 910_001)
        _rm_codex_drain(ns)
        identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
        monkeypatch.setattr(sys.modules[__name__], "_RM_CONSUMERS",
                            {"capture_codex_source_state": "codex_capture"})
        monkeypatch.setattr(
            sys.modules[__name__], "_RM_BASE_TABLES", _rm_re.compile(
                _RM_PROJECTION_TABLES.pattern + r"|\b(codex_session_entries"
                r"|codex_conversation_threads|codex_session_files)\b"))
        counts = _RmCounts()
        visits: dict = {}
        fetched = {"excluded": 0}
        real_admitted = query.codex_admitted

        def admitted(root_scope, root_key, path_absolute):
            verdict = real_admitted(root_scope, root_key, path_absolute)
            if root_key == _RM_EXCLUDED_ROOT:
                fetched["excluded"] += 1
            return verdict

        with _rm_codex_cut(), monkeypatch.context() as patcher:
            _rm_install_counting(patcher, counts)
            _rm_codex_spy_views(patcher, module, visits)
            patcher.setattr(query, "codex_admitted", admitted)
            bundle = _build_source_bundle(ns, stats, identity,
                                          codex_root_scope=scope)
        state = bundle.sources["codex"]
        assert module._CODEX_BUDGET_PROJECTED_KEY in (
            state.clock_data or {}), "non-vacuity: a projected build"
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC", codex_root_scope=scope)
        warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        return SimpleNamespace(
            capture=(counts.rows.get("codex_capture", 0),
                     counts.steps.get("codex_capture", 0)),
            visits=visits, fetched_excluded=fetched["excluded"],
            state=state, warm=warm, cold=cold)
    finally:
        cache.close()
        stats.close()


def _rm_codex_published_counts(state):
    data = state.data
    return {
        "sessions": len(data["sessions"]["rows"]),
        "project_sessions": sum(int(row["session_count"])
                                for row in data["projects"]["rows"]),
        "daily": len(data["periods"]["daily"]["rows"]),
        "accounts": len(data.get("accounts") or ()),
    }


@pytest.mark.parametrize("metadata", ("healthy", "mixed"))
def test_warm_codex_capture_fetches_no_excluded_root_group(
        tmp_path, monkeypatch, metadata):
    """#862 F3 finding 1 (Amendment R5a, §5.4 root admission): under a
    recognized read scope, 12 and 24 absolute rollouts of an excluded root
    interleaved in the target's complete slots (the same account and model)
    are unrelated to every Codex view. After the same visible append to the
    configured root the warm capture fetches none of their contribution
    groups, and its projection and base-table rows and VM steps, each
    chained view's input visits and the published rows are identical in
    both estates; warm equals cold. Detects: a capture that fetches every
    contribution group of the window and applies root admission in Python
    (its reads grow with an excluded root's rollouts), healthy and in the
    partial-metadata generation."""
    small = _rm_codex_scoped_measure(
        tmp_path / "small", monkeypatch, excluded=12, inscope=0,
        metadata=metadata)
    big = _rm_codex_scoped_measure(
        tmp_path / "big", monkeypatch, excluded=24, inscope=0,
        metadata=metadata)
    for found in (small, big):
        assert found.state.availability == (
            "ok" if metadata == "healthy" else "partial"), found.state.warnings
        assert found.capture[1] > 0, "non-vacuity: capture work was counted"
        assert found.fetched_excluded == 0, (
            f"the warm capture fetched {found.fetched_excluded} contribution "
            "group(s) of an excluded root")
        diff = _rm_diff(_rm_codex_published(found.warm),
                        _rm_codex_published(found.cold))
        assert diff is None, diff
    assert big.capture == small.capture, (
        f"the warm capture's (rows, VM steps) grew with an excluded root's "
        f"rollouts: small={small.capture} big={big.capture}")
    assert big.visits == small.visits, (
        f"chained view input visits moved: small={small.visits} "
        f"big={big.visits}")
    assert (_rm_codex_published_counts(big.state)
            == _rm_codex_published_counts(small.state))


@pytest.mark.parametrize("metadata", ("healthy", "mixed"))
def test_warm_codex_chained_views_read_their_own_inputs(
        tmp_path, monkeypatch, metadata):
    """#862 F3 finding 4 (Amendment R5a): each chained Codex view is bounded
    by its own published inputs. Configured-root sessions interleaved in
    occupied complete slots with the same account and model (12, 13 and 24
    of them) add no compact rollup key, so the periods, weekly, budget,
    account-card, quota and hero folds see identical inputs in all three
    estates; they are genuine members of the sessions, projects and cache
    report, whose inputs grow linearly: the 13th session (the positive
    control) publishes one more session row and adds a fixed number of input
    visits, and twelve more add twelve times that. Warm equals cold.
    Detects: one population of contribution groups refolded by every
    chained view (an aggregate view's reads grow with sessions it never
    publishes), or a membership view reading more than its members."""
    found = {n: _rm_codex_scoped_measure(
        tmp_path / f"n{n}", monkeypatch, excluded=0, inscope=n,
        metadata=metadata) for n in (12, 13, 24)}
    for n, item in found.items():
        assert item.state.availability == (
            "ok" if metadata == "healthy" else "partial"), item.state.warnings
        diff = _rm_diff(_rm_codex_published(item.warm),
                        _rm_codex_published(item.cold))
        assert diff is None, (n, diff)
    published = {n: _rm_codex_published_counts(item.state)
                 for n, item in found.items()}
    assert published[13]["sessions"] == published[12]["sessions"] + 1, (
        "positive control: the 13th session publishes its row", published)
    assert published[24]["sessions"] == published[12]["sessions"] + 12
    assert published[24]["daily"] == published[12]["daily"]
    grew = {label: (found[12].visits.get(label), found[24].visits.get(label))
            for label in _RM_CODEX_AGGREGATE_VIEWS
            if found[12].visits.get(label) != found[24].visits.get(label)
            or found[12].visits.get(label) != found[13].visits.get(label)}
    assert not grew, (
        f"aggregate Codex views read inputs they do not publish: {grew}")
    assert found[12].visits.get("periods"), "non-vacuity: periods counted"
    linear = {}
    for label in _RM_CODEX_MEMBER_VIEWS:
        v12, v13, v24 = (found[n].visits.get(label, 0) for n in (12, 13, 24))
        if v24 - v12 != 12 * (v13 - v12):
            linear[label] = (v12, v13, v24)
    assert not linear, (
        f"membership views did not grow linearly with their members: {linear}")
    member = found[13].visits.get("sessions", 0) + found[13].visits.get(
        "sessions_rooted", 0) - found[12].visits.get("sessions", 0) - found[
        12].visits.get("sessions_rooted", 0)
    assert member > 0, "positive control: the new session's inputs were read"


@pytest.mark.parametrize("metadata", ("healthy", "mixed"))
def test_warm_codex_capture_fetches_no_excluded_unqualified_identity(
        tmp_path, monkeypatch, metadata):
    """#862 FR-D2 F6 (Amendment R5a, §5.4 root admission): 12 and 24
    unqualified identities of an excluded root (``missing`` and
    ``malformed`` classes, each with refused rows in whole hours of the
    accounting and detail windows) are unrelated to every Codex reader
    under the scope. The warm capture's detail-horizon count and refused
    partitions admit roots in their SQL, so it fetches none of their
    identities or rows: its projection and base-table rows are identical
    in both estates, and warm equals cold, healthy and in the
    partial-metadata generation. Detects: a reader that fetches every
    unqualified identity or refused-row bucket of the window and applies
    root admission in Python."""
    small = _rm_codex_scoped_measure(
        tmp_path / "small", monkeypatch, excluded=0, inscope=0,
        metadata=metadata, unqualified=12)
    big = _rm_codex_scoped_measure(
        tmp_path / "big", monkeypatch, excluded=0, inscope=0,
        metadata=metadata, unqualified=24)
    for found in (small, big):
        assert found.state.availability == (
            "ok" if metadata == "healthy" else "partial"), found.state.warnings
        diff = _rm_diff(_rm_codex_published(found.warm),
                        _rm_codex_published(found.cold))
        assert diff is None, diff
    assert big.capture[0] == small.capture[0], (
        f"the warm capture fetched rows of an excluded root's unqualified "
        f"identities: (rows, VM steps) small={small.capture} "
        f"big={big.capture}")
    print(f"\nFR-D2 F6 capture (rows, VM steps): small={small.capture} "
          f"big={big.capture}")


def _rm_codex_find(value, predicate):
    """Every mapping inside ``value`` (plain values) ``predicate`` admits."""
    found = []
    if isinstance(value, dict):
        if predicate(value):
            found.append(value)
        for item in value.values():
            found.extend(_rm_codex_find(item, predicate))
    elif isinstance(value, list):
        for item in value:
            found.extend(_rm_codex_find(item, predicate))
    return found


@pytest.mark.parametrize("metadata", ("healthy", "mixed"))
@pytest.mark.parametrize("witness", ("first", "last"))
def test_warm_codex_quota_milestone_on_a_unit_witness_equals_cold(
        tmp_path, monkeypatch, witness, metadata):
    """#862 FR-D2 F1: a 5-hour quota milestone captured exactly at the
    first (or last) entry of a rollout's two entries in one complete slot.
    The milestone's cumulative dollars count ``entry.timestamp <=
    captured_at``, so the cold build counts the entry on the milestone and
    not the slot's later one. Warm equals cold on every leaf. Detects: a
    projected unit kept whole because a boundary on its first witness does
    not satisfy ``first < b <= last``, which counts the later entry at the
    milestone (the 5-hour block, and every non-active weekly block)."""
    from test_dashboard_accounts_wire import _ACCT_B
    from _lib_quota import QuotaObservation, QuotaWindowIdentity
    from test_dashboard_source_read_model import _cache_root_key
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        if metadata == "mixed":
            _rm_codex_seed_class(cache, "missing_key")
        root = _cache_root_key(cache)
        observations = tuple(module.load_codex_quota_observations())
        milestone = NOW - dt.timedelta(minutes=35)
        row = cache.execute(
            "SELECT source_path, session_id, model, conversation_key"
            " FROM codex_session_entries WHERE account_key = ?"
            " AND line_offset = 96002", (_ACCT_B,)).fetchone()
        assert row is not None, "precondition: account B's rollout"
        shifts = (0, 3) if witness == "first" else (-3, 0)
        for index, minutes in enumerate(shifts):
            cache.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, reasoning_output_tokens,"
                " total_tokens, source_root_key, conversation_key,"
                " account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row[0], 96_101 + index,
                 (milestone + dt.timedelta(minutes=minutes)).isoformat(),
                 row[1], row[2], 1000 + index * 700, 30, 80, 8,
                 1080 + index * 700, root, row[3], _ACCT_B))
        cache.commit()
        five_hour = QuotaWindowIdentity(
            source="codex", source_root_key=root, logical_limit_key="limit",
            observed_slot="primary", window_minutes=300, account_key=_ACCT_B)
        extra = tuple(QuotaObservation(
            identity=five_hour, captured_at=at, used_percent=used,
            resets_at=NOW + dt.timedelta(hours=4),
            source_path="/private/bbbb-milestone.jsonl", line_offset=offset)
            for offset, (at, used) in enumerate((
                (milestone - dt.timedelta(minutes=15), 20.0),
                (milestone, 25.0)), start=11))
        monkeypatch.setattr(module, "load_codex_quota_observations",
                            lambda **_k: observations + extra)
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=START + dt.timedelta(days=3), now_utc=NOW,
            display_tz_name="UTC")
        warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        assert module._CODEX_BUDGET_PROJECTED_KEY in warm.clock_data, (
            "the warm build served the projections")
        at_milestone = _rm_codex_find(
            _rm_codex_published(cold), lambda item: "cumulative_usd" in item
            and item.get("captured_at") == milestone.isoformat())
        assert at_milestone, "non-vacuity: a milestone at the witness"
        found = _rm_diff(_rm_codex_published(warm),
                         _rm_codex_published(cold))
        assert found is None, found
    finally:
        cache.close()
        stats.close()


class _RmCountedPopulation(tuple):
    """A card population that counts the rows the hero examines: each row
    iterated directly by `_build_codex_source_state` and each index probe
    (a bisection step)."""

    visits = [0]

    def __iter__(self):
        # Decided at the call, in the caller's frame (a generator body would
        # run first inside the consuming comprehension).
        direct = sys._getframe(1).f_code.co_name == "_build_codex_source_state"

        def rows():
            for item in tuple.__iter__(self):
                if direct:
                    type(self).visits[0] += 1
                yield item
        return rows()

    def __getitem__(self, index):
        if isinstance(index, int):
            type(self).visits[0] += 1
        return tuple.__getitem__(self, index)


def test_warm_codex_hero_reads_only_its_cycle(tmp_path, monkeypatch):
    """#862 FR-D2 F7 (Amendment R5a): the hero cycle is an aggregate view
    over the card population's rollup units inside its own cycle, so 12 and
    24 more rollup units before every live cycle (genuine card inputs, July
    8, distinct slots) leave the rows the hero examines unchanged but for
    the bisection that finds its cycle. Warm equals cold. Detects: a hero
    that scans the whole card population for its cycle's rows."""
    from test_dashboard_accounts_wire import _ACCT_A
    from test_dashboard_source_read_model import _cache_root_key
    visits = {}
    for count in (12, 24):
        ns, cache, stats, module = _rm_codex_world(
            tmp_path / f"n{count}", monkeypatch)
        import _cctally_read_model_query as query
        try:
            _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
            root = _cache_root_key(cache)
            template = _rm_codex_template(cache)
            for index in range(count):
                stamp = dt.datetime(2026, 7, 8, index % 24, 35,
                                    tzinfo=dt.timezone.utc)
                cache.execute(
                    "INSERT INTO codex_session_entries (source_path,"
                    " line_offset, timestamp_utc, session_id, model,"
                    " input_tokens, cached_input_tokens, output_tokens,"
                    " reasoning_output_tokens, total_tokens, source_root_key,"
                    " conversation_key, account_key)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (template[0], 870_000 + index, stamp.isoformat(),
                     template[2], template[3], 50 + index, 5, 10, 1,
                     60 + index, root, template[10], _ACCT_A))
            cache.commit()
            _rm_codex_drain(ns)
            context = module.DashboardReadContext(
                cache_conn=cache, stats_conn=stats, range_start=START,
                now_utc=NOW, display_tz_name="UTC")
            real = module.CodexSourceCapture

            def counted(**kwargs):
                # The warm build only (a cut installed): the cold one is the
                # reference, not the reader under test.
                if query.build_cut("codex") is not None:
                    kwargs["card_population"] = _RmCountedPopulation(
                        kwargs["card_population"])
                return real(**kwargs)

            _RmCountedPopulation.visits[0] = 0
            with monkeypatch.context() as patcher:
                patcher.setattr(module, "CodexSourceCapture", counted)
                warm, cold = _rm_codex_warm_and_cold(
                    module, cache, stats, context)
            assert module._CODEX_BUDGET_PROJECTED_KEY in warm.clock_data
            found = _rm_diff(_rm_codex_published(warm),
                             _rm_codex_published(cold))
            assert found is None, found
            assert warm.data["hero"]["cycle"] is not None, (
                "non-vacuity: the hero published its cycle")
            visits[count] = _RmCountedPopulation.visits[0]
        finally:
            cache.close()
            stats.close()
    assert visits[24] - visits[12] <= 4, (
        f"the hero examined the card population's rows outside its cycle: "
        f"{visits}")


@pytest.mark.parametrize("session", ("varying", "empty"))
def test_warm_codex_session_identity_follows_the_cold_rule(
        tmp_path, monkeypatch, session):
    """#862 FR-D2 F8: a visible rollout whose later entry carries another
    native session id (``varying``) or none (``empty``). The cold build
    names a session row by its file's first entry and refuses an accounting
    row without a session identity; the warm build publishes exactly what
    the cold build publishes in both cases. Detects: a projected session
    attributed by its segment's first id that publishes a population the
    cold build refuses (an empty id behind a non-empty first one)."""
    from test_dashboard_accounts_wire import _ACCT_B
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        row = cache.execute(
            "SELECT source_path, timestamp_utc, model, source_root_key,"
            " conversation_key FROM codex_session_entries"
            " WHERE account_key = ? AND line_offset = 96002",
            (_ACCT_B,)).fetchone()
        assert row is not None, "precondition: account B's rollout"
        stamp = dt.datetime.fromisoformat(row[1].replace("Z", "+00:00"))
        cache.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " timestamp_utc, session_id, model, input_tokens,"
            " cached_input_tokens, output_tokens, reasoning_output_tokens,"
            " total_tokens, source_root_key, conversation_key, account_key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (row[0], 96_201, (stamp + dt.timedelta(minutes=7)).isoformat(),
             "" if session == "empty" else "b-other-session", row[2], 500,
             50, 70, 7, 570, row[3], row[4], _ACCT_B))
        cache.commit()
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=START + dt.timedelta(days=3), now_utc=NOW,
            display_tz_name="UTC")
        import _lib_snapshot_cache

        def outcome(build):
            try:
                state = build()
            except module.SourceCapabilityUnavailable as error:
                return ("raised", str(error)), None
            return ("published", _rm_codex_published(state)), state

        with _rm_codex_cut():
            warm, warm_state = outcome(
                lambda: module.build_codex_source_state(
                    context, data_version="v"))
        _lib_snapshot_cache.reset_codex_accounting_cache_state()
        module.reset_codex_account_scope_cache()
        with _rm_cold_build():
            cold, _cold_state = outcome(
                lambda: module.build_codex_source_state(
                    context, data_version="v"))
        if session == "varying":
            assert warm_state is not None and (
                module._CODEX_BUDGET_PROJECTED_KEY in warm_state.clock_data)
            assert cold[1]["data"]["sessions"]["total_sessions"] > 0, (
                "non-vacuity: the session rows are published")
        else:
            assert cold[0] == "raised", (
                "non-vacuity: the cold build refuses the empty identity")
        assert warm[0] == cold[0], (warm[0], cold[0])
        found = _rm_diff(warm[1], cold[1])
        assert found is None, found
    finally:
        cache.close()
        stats.close()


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


@pytest.mark.parametrize("health_class", sorted(_RM_CODEX_CLASSES))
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


@pytest.mark.parametrize("order", ("ab", "ba"))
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


def _rm_codex_titles(cache, *, distractors):
    """A provider ``state_5.sqlite`` naming every retained thread, plus
    ``distractors`` threads whose only entries predate every window (so no
    published row reflects them), each with its own task name. Returns the
    state file."""
    root_path = cache.execute(
        "SELECT canonical_root_path FROM codex_source_roots"
        " ORDER BY source_root_key LIMIT 1").fetchone()[0]
    row = _rm_codex_template(cache)
    old = (NOW - dt.timedelta(days=500)).isoformat()
    for index in range(distractors):
        path = f"/history/rollout-{index}.jsonl"
        cache.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset,"
            " timestamp_utc, session_id, model, input_tokens,"
            " cached_input_tokens, output_tokens, reasoning_output_tokens,"
            " total_tokens, source_root_key, conversation_key, account_key)"
            " VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?)",
            (path, old, f"history-{index}", *row[3:9], row[9],
             f"conv-history-{index}", row[11]))
        cache.execute(
            "INSERT OR REPLACE INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id, "
            " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
            " source_kind, thread_source_json, model_provider, "
            " context_window, first_seen_utc, last_seen_utc) "
            "VALUES (?,?,?,?,NULL,?,'/history',NULL,'rollout',NULL,'openai',"
            "NULL,?,?)",
            (f"conv-history-{index}", row[9], f"native-history-{index}",
             f"native-history-{index}", path, old, old))
    cache.commit()
    state = pathlib.Path(root_path) / "state_5.sqlite"
    conn = sqlite3.connect(state)
    try:
        conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT)")
        conn.executemany("INSERT INTO threads VALUES (?, ?)", [
            (str(native), f"Task {native}") for (native,) in cache.execute(
                "SELECT DISTINCT native_thread_id FROM codex_conversation_threads"
                " WHERE native_thread_id IS NOT NULL")])
        conn.commit()
    finally:
        conn.close()
    return state


@contextlib.contextmanager
def _rm_count_title_reads(module, counter):
    """Count the task-name rows the build fetches from ``state_5.sqlite``."""
    import types
    real = module.sqlite3

    class _Cursor(real.Cursor):
        def __next__(self):
            item = super().__next__()
            counter["rows"] += 1
            return item

    class _Connection(real.Connection):
        def cursor(self, factory=None):
            return super().cursor(factory or _Cursor)

        def execute(self, sql, parameters=()):
            return self.cursor().execute(sql, parameters)

    shim = types.SimpleNamespace(**vars(real))
    shim.connect = lambda target, *a, **k: real.connect(
        target, *a, **({**k, "factory": _Connection}
                       if "state_5.sqlite" in str(target) else k))
    module.sqlite3 = shim
    try:
        yield counter
    finally:
        module.sqlite3 = real


def test_warm_codex_titles_read_published_rows_and_follow_a_rename(
        tmp_path, monkeypatch):
    """#862 §7.3 / D4.7: a warm Codex build reads task names only for the
    session rows it publishes, keyed ``(root_key, native_id)``, publishes the
    cold path's labels, and re-reads them before installation, so a task
    renamed in ``state_5.sqlite`` after the build (no feed change) is the
    label the next installed bundle carries. Detects: a warm build that
    reads every retained thread's name (reads grow with history), a label
    that differs from the cold one, and a stale name republished from a
    reused generation."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_titles(cache, distractors=40)
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC")
        counter = {"rows": 0}
        with _rm_codex_cut(), _rm_count_title_reads(module, counter):
            warm = module.build_codex_source_state(context, data_version="v")
        import _lib_snapshot_cache
        _lib_snapshot_cache.reset_codex_accounting_cache_state()
        module.reset_codex_account_scope_cache()
        cold = module.build_codex_source_state(context, data_version="v")
        published = warm.data["sessions"]["rows"]
        assert published and warm.private_session_labels, (
            "non-vacuity: published rows carry task names")
        assert dict(warm.private_session_labels) == dict(
            cold.private_session_labels)
        assert 0 < counter["rows"] <= len(published), (
            f"{counter['rows']} task names read for {len(published)} rows")
        # D4.7 leaf: `sessions.rows[].label` as a transcript-visible request
        # overlays it onto its envelope copy, parent and account scopes.
        envelope_module = sys.modules["_cctally_dashboard_envelope"]

        def overlaid(state):
            envelope = {"sources": {"codex": {"data": _rm_plain(state.data)}}}
            envelope_module._overlay_codex_source_session_labels(
                envelope, SimpleNamespace(source_bundle=SimpleNamespace(
                    sources={"codex": state})), True)
            return [[row.get("label") for row in rows] for rows in
                    envelope_module._codex_source_session_rows(envelope)]

        assert overlaid(warm) == overlaid(cold)
        assert any(label for rows in overlaid(warm) for label in rows), (
            "non-vacuity: a label was overlaid")

        key, title = next(iter(warm.private_session_labels.items()))
        native = title.removeprefix("Task ")
        conn = sqlite3.connect(_rm_codex_titles_path(cache))
        try:
            conn.execute("UPDATE threads SET title = 'Renamed task' WHERE id = ?",
                         (native,))
            conn.commit()
        finally:
            conn.close()
        identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
        _rm_codex_warm_build(ns, stats, identity)
        bundle = _rm_codex_warm_build(ns, stats, identity)
        labels = dict(bundle.sources["codex"].private_session_labels or {})
        assert labels.get(key) == "Renamed task", (
            "the installed bundle must carry the renamed task")
    finally:
        cache.close()
        stats.close()


def _rm_codex_titles_path(cache):
    root_path = cache.execute(
        "SELECT canonical_root_path FROM codex_source_roots"
        " ORDER BY source_root_key LIMIT 1").fetchone()[0]
    return pathlib.Path(root_path) / "state_5.sqlite"


def test_codex_budget_status_unavailable_warm_equals_cold(
        tmp_path, monkeypatch):
    """D2.17 leaf: a Codex budget whose status computation raises publishes
    the same ``status_unavailable`` (code, message, provider) warm and cold,
    parent and per account; and a projected generation whose idle reclock
    cannot read the trailing day publishes ``status_unavailable`` rather than
    the build instant's rolling spend. Detects: a warm build that publishes a
    status (or nothing) where the cold one withholds it, and a reclock that
    silently freezes a stale trailing day."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        budget = {"amount_usd": 500.0, "period": "calendar-month",
                  "alerts_enabled": False, "alert_thresholds": [90]}
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC", codex_budget=budget)

        def budgets(state):
            plain = _rm_plain(state.data)
            return [plain["budget"], *(
                scope["budget"]
                for _key, scope in sorted(plain["account_scopes"].items()))]

        with monkeypatch.context() as patcher:
            def fail(*_a, **_k):
                raise RuntimeError("injected budget failure")

            patcher.setattr(module, "_configured_codex_budget_status", fail)
            warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        assert budgets(warm) == budgets(cold)
        unavailable = budgets(warm)[0]
        assert unavailable["status"] is None
        assert unavailable["status_unavailable"]["code"] == (
            "budget_compute_failed")
        assert unavailable["status_unavailable"]["provider"] == "codex"

        warm, _cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        configured = [index for index, item in enumerate(budgets(warm))
                      if item["status"]]
        assert 0 in configured, "non-vacuity: a configured parent status"
        import _cctally_read_model_query as query
        with monkeypatch.context() as patcher:
            def unreadable(*_a, **_k):
                raise sqlite3.OperationalError("injected projection fault")

            patcher.setattr(query, "codex_budget_spend", unreadable)
            later = module.refresh_codex_source_clock(
                warm, now_utc=NOW + dt.timedelta(hours=20))
        for item in (budgets(later)[index] for index in configured):
            assert item["status"] is None, item
            assert item["status_unavailable"]["code"] == (
                "budget_compute_failed")
            assert item["status_unavailable"]["provider"] == "codex"
    finally:
        cache.close()
        stats.close()


def test_codex_withheld_aggregates_warm_equals_cold(tmp_path, monkeypatch):
    """D6.8 leaf: when the Codex population read fails, the All source's
    aggregates withhold with the same ``code``/``provider`` whether the
    failing read was the projected population (a matching cut installed) or
    the cold carrier. Detects: a failed projected read that publishes a
    partial or zero Codex contribution into the combined figures, or that
    falls back silently to the carrier."""
    def unreadable(*_a, **_k):
        raise sqlite3.OperationalError("injected population fault")

    def aggregates(bundle):
        return _rm_plain(bundle.sources["all"].data)["aggregates"]

    found = {}
    for leg in ("warm", "cold"):
        ns, cache, stats, module = _rm_codex_world(
            tmp_path / leg, monkeypatch)
        try:
            _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
            _rm_codex_drain(ns)
            # Imported after the world loads: loading the script replaces
            # these modules.
            import _cctally_read_model_query as query
            import _lib_snapshot_cache
            identity = ns["_cctally_tui"]._tui_read_claude_input_identity(stats)
            with monkeypatch.context() as patcher:
                if leg == "warm":
                    patcher.setattr(query, "codex_population", unreadable)
                    bundle = _rm_codex_warm_build(ns, stats, identity)
                else:
                    patcher.setattr(_lib_snapshot_cache,
                                    "build_cached_codex_accounting",
                                    unreadable)
                    bundle = _build_source_bundle(ns, stats, identity)
            assert bundle.sources["codex"].availability != "ok"
            found[leg] = aggregates(bundle)
        finally:
            cache.close()
            stats.close()
    assert found["warm"] == found["cold"]
    withheld = [leg for leg in found["warm"].values()
                if isinstance(leg, dict) and leg.get("state") == "withheld"]
    assert withheld and all(leg.get("provider") == "codex" and leg.get("code")
                            for leg in withheld), found["warm"]


def test_projected_codex_budget_reclocks_from_the_projections(
        tmp_path, monkeypatch):
    """§5.4 *Rolling budgets without retained events* (D2.17): a projected
    generation retains no cost events, and its idle reclock at a later
    instant reads the trailing day from the projections, equal (bit for
    bit) to the cold reclock over the cold generation's retained
    events, parent and per account. Detects: a reclock that reads the empty
    retained tuple ($0 trailing day) or reads the wrong window or account."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC",
            codex_budget={"amount_usd": 500.0, "period": "calendar-month",
                          "alerts_enabled": False, "alert_thresholds": [90]})
        warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        assert warm.clock_data["codex_budget_cost_events"] == ()
        later = NOW + dt.timedelta(hours=20)
        warm_later = module.refresh_codex_source_clock(warm, now_utc=later)
        cold_later = module.refresh_codex_source_clock(cold, now_utc=later)
        statuses = [(warm_later.data["budget"]["status"],
                     cold_later.data["budget"]["status"])]
        for key, scope in cold_later.data["account_scopes"].items():
            statuses.append((warm_later.data["account_scopes"][key]["budget"][
                "status"], scope["budget"]["status"]))
        assert any(cold_status["recent_24h_usd"]
                   for _w, cold_status in statuses), "non-vacuity: spend"
        for warm_status, cold_status in statuses:
            found = _rm_diff(warm_status, cold_status)
            assert found is None, found
    finally:
        cache.close()
        stats.close()


def test_projected_codex_budget_reclock_reads_inside_its_cut_snapshot(
        tmp_path, monkeypatch):
    """#862 T10 item 4: the projected budget reclock reads the trailing day
    inside the snapshot whose ``applied_seq == head`` it verified. A writer
    commits a trailing-day entry, and the projector applies it (rewriting
    the projection rows in place), right after the reclock captured its cut
    and before it reads: the reclocked spend is still the verified cut's,
    and a reclock in a fresh snapshot afterwards sees the entry. Detects: a
    reclock whose cut verification and projection reads run in different
    snapshots (rows newer than the cut it verified, or a moved cut read as
    matching)."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC",
            codex_budget={"amount_usd": 500.0, "period": "calendar-month",
                          "alerts_enabled": False, "alert_thresholds": [90]})
        with _rm_codex_cut():
            warm = module.build_codex_source_state(context, data_version="v")
        assert module._CODEX_BUDGET_PROJECTED_KEY in warm.clock_data
        later = NOW + dt.timedelta(hours=20)

        def recent():
            return module.refresh_codex_source_clock(
                warm, now_utc=later).data["budget"]["status"]["recent_24h_usd"]

        before = recent()
        import _cctally_core
        import _cctally_read_model_query as query
        real_capture = query.capture_cut
        captured = []

        def capture_then_commit(session, providers, **kwargs):
            cut = real_capture(session, providers, **kwargs)
            if not captured:
                captured.append(cut)
                row = _rm_codex_template(cache)
                failure = []

                def commit_and_apply():
                    # Another process's writer and projector: a thread of
                    # its own, outside this query session's authority.
                    try:
                        with _cctally_core.establish_authority("process"):
                            commit()
                    except BaseException as exc:  # surfaced below
                        failure.append(exc)

                def commit():
                    writer = ns["open_cache_db"]()
                    try:
                        writer.execute(
                            "INSERT INTO codex_session_entries"
                            " (source_path, line_offset, timestamp_utc,"
                            " session_id, model, input_tokens,"
                            " cached_input_tokens, output_tokens,"
                            " reasoning_output_tokens, total_tokens,"
                            " source_root_key, conversation_key,"
                            " account_key)"
                            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (row[0], 950_001,
                             (later - dt.timedelta(hours=2)).isoformat(),
                             *row[2:]))
                        writer.commit()
                    finally:
                        writer.close()
                    _rm_drain(ns)

                worker = threading.Thread(target=commit_and_apply)
                worker.start()
                worker.join()
                if failure:
                    raise failure[0]
            return cut

        with monkeypatch.context() as patcher:
            patcher.setattr(query, "capture_cut", capture_then_commit)
            during = recent()
        assert captured and captured[0] is not None, (
            "non-vacuity: the reclock captured a matching cut")
        import _cctally_read_model_owner as owner
        fresh = owner.build_capture(("codex",), each=True)
        assert fresh is not None and fresh.of("codex").applied_seq > (
            captured[0].of("codex").applied_seq), (
            "non-vacuity: the projector applied the commit after the "
            "reclock's verification")
        after = recent()
        assert after != before, (
            "non-vacuity: the committed entry is inside the trailing day")
        assert during == before, (
            f"the reclock read rows newer than its verified cut: "
            f"before={before} during={during} after={after}")
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("mutation", ["append", "delete"])
def test_projected_codex_generation_is_pending_only_after_a_ledger_move(
        tmp_path, monkeypatch, mutation):
    """#862 T10: a projected build drops the accounting carrier, so the
    carrier's pending test would hold every projected generation pending and
    rebuild Codex whenever another source rebuilds the bundle (the #857 O2
    stats-rebuild case). The projected population's own ledger cursor, read
    in its cut's snapshot, answers instead: not pending right after the
    build, pending once a Codex accounting write moves the ledger, and not
    pending again after the next projected build. Detects: a projected
    generation that is always pending (rebuild churn) or never pending (an
    id-stable Codex write reused by exact version)."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC")

        def build():
            with _rm_codex_cut():
                state = module.build_codex_source_state(
                    context, data_version="v")
            assert state.clock_data.get("codex_accounting_provenance") == (
                module._CODEX_PROJECTED_PROVENANCE["token"]), (
                    "precondition: the projections served the build")

        build()
        assert not module.codex_accounting_pending(cache)
        _rm_codex_mutate(cache, mutation, 950_003)
        assert module.codex_accounting_pending(cache)
        _rm_drain(ns)
        build()
        assert not module.codex_accounting_pending(cache)
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("when", ["before", "during"])
def test_projected_codex_capture_discharges_the_requalify_marker(
        tmp_path, monkeypatch, when):
    """#862 T10 (I5e item 3): `codex_requalify_all` records that a
    discarded population's pending #1059 forced paths must be re-qualified,
    so the next capture re-resolves every identity. A projected capture
    resolves every identity live, so it discharges a marker set before it
    began: the generation it builds is not pending, where it stayed pending
    until a cold capture before. A marker set while the capture reads (an
    obligation the capture's own resolution may have missed) survives it and
    keeps the generation pending until the next capture. Detects: a marker
    only a cold capture clears (rebuild churn while projections serve) and a
    marker cleared over an obligation the capture did not discharge."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_query as rmq
    import _lib_snapshot_cache as sc
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats, range_start=START,
            now_utc=NOW, display_tz_name="UTC")

        def build():
            with _rm_codex_cut():
                state = module.build_codex_source_state(
                    context, data_version="v")
            assert state.clock_data.get("codex_accounting_provenance") == (
                module._CODEX_PROJECTED_PROVENANCE["token"]), (
                    "precondition: the projections served the build")

        build()
        assert not module.codex_accounting_pending(cache)
        if when == "before":
            sc._PROJECT_IDENTITY_STATE["codex_requalify_all"] = True
            assert module.codex_accounting_pending(cache)
            build()
            assert not sc._PROJECT_IDENTITY_STATE["codex_requalify_all"]
            assert not module.codex_accounting_pending(cache)
            return
        real = rmq.codex_identity_classes

        def classes_then_mark(*args, **kwargs):
            found = real(*args, **kwargs)
            sc._PROJECT_IDENTITY_STATE["codex_requalify_all"] = True
            return found

        with monkeypatch.context() as patcher:
            patcher.setattr(rmq, "codex_identity_classes", classes_then_mark)
            build()
        assert sc._PROJECT_IDENTITY_STATE["codex_requalify_all"], (
            "a marker set during the capture survives it")
        assert module.codex_accounting_pending(cache)
        build()
        assert not module.codex_accounting_pending(cache)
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


@pytest.mark.parametrize("kind", sorted(_RM_CODEX_UNUSABLE))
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


@pytest.mark.parametrize("match", ["thread", "file"])
def test_warm_codex_session_metadata_falls_back_by_accounting_session(
        tmp_path, monkeypatch, match):
    """§8.2 publication oracle (#862 T10 I5e item 4): a published session
    row whose own rollout has neither a thread nor a file alias takes its
    metadata from the first retained thread or alias naming its session as
    a native id, an accounting session (the session of the thread path's
    earliest entry, or a file alias's last session) or its path spelling
    (`_session_row_metadata`). The cold build searches every retained row;
    here the only match is outside every window and names the session only
    as its accounting session: a history thread whose earliest entry carries
    it (``thread``), or a file alias with no entries whose last session it
    is and whose native id is a history thread's (``file``, which inherits
    that thread's presentation). The warm build must publish the same row
    metadata. Detects: a projected metadata scope that omits
    accounting-session matches, so the row loses its title, project and
    start instant."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        template = _rm_codex_template(cache)
        root = template[9]
        old = (NOW - dt.timedelta(days=600)).isoformat()
        recent = NOW - dt.timedelta(days=2) + dt.timedelta(hours=5, minutes=4)
        parent_session = "session-fb" if match == "thread" else "session-old"
        rows = (("/fallback/parent.jsonl", 1, old, "conv-fb-parent",
                 parent_session),
                ("/fallback/child.jsonl", 1, recent.isoformat(),
                 "conv-fb-child", "session-fb"),
                ("/fallback/child.jsonl", 2,
                 (recent + dt.timedelta(minutes=3)).isoformat(),
                 "conv-fb-child", "session-fb"))
        for path, line, stamp, conversation, session in rows:
            cache.execute(
                "INSERT INTO codex_session_entries (source_path, line_offset,"
                " timestamp_utc, session_id, model, input_tokens,"
                " cached_input_tokens, output_tokens, reasoning_output_tokens,"
                " total_tokens, source_root_key, conversation_key,"
                " account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, line, stamp, session, *template[3:9], root,
                 conversation, template[11]))
        cache.execute(
            "INSERT OR REPLACE INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id, "
            " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
            " source_kind, thread_source_json, model_provider, "
            " context_window, first_seen_utc, last_seen_utc) "
            "VALUES ('conv-fb-parent',?,'native-fb-parent','native-fb-parent',"
            "NULL,'/fallback/parent.jsonl','/w/fallback',NULL,'rollout',NULL,"
            "'openai',NULL,?,?)", (root, old, old))
        if match == "file":
            cache.execute(
                "INSERT OR REPLACE INTO codex_session_files (path, size_bytes,"
                " mtime_ns, last_byte_offset, last_ingested_at,"
                " last_session_id, last_model, last_total_tokens,"
                " source_root_key, last_native_thread_id,"
                " last_conversation_key)"
                " VALUES ('/fallback/alias.jsonl',0,0,0,?,'session-fb',?,0,?,"
                "'native-fb-parent',NULL)", (old, template[3], root))
        cache.commit()
        _rm_codex_titles(cache, distractors=0)
        _rm_codex_drain(ns)
        context = module.DashboardReadContext(
            cache_conn=cache, stats_conn=stats,
            range_start=START + dt.timedelta(days=3), now_utc=NOW,
            display_tz_name="UTC")
        warm, cold = _rm_codex_warm_and_cold(module, cache, stats, context)
        assert module._CODEX_BUDGET_PROJECTED_KEY in warm.clock_data, (
            "the warm build served the projections")
        assert "Task native-fb-parent" in dict(
            cold.private_session_labels or {}).values(), (
            "non-vacuity: the cold row took the parent thread's metadata")
        found = _rm_diff(_rm_codex_published(warm),
                         _rm_codex_published(cold))
        assert found is None, found
        assert dict(warm.private_session_labels or {}) == dict(
            cold.private_session_labels or {})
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


# ── #862 §5.4 H9: the Codex quota crossings ─────────────────────────────────

def _rm_widen_crossing_interval(ns, count, base):
    """``count`` more entries inside the second crossing's complete slots
    (11:15-11:44), priced by ``ROUNDING_COSTS[1]``: history the cold
    breakdown re-reads and the warm ladder must not."""
    import test_codex_quota_projection as qp
    cache = ns["open_cache_db"]()
    try:
        cache.executemany(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key)
               VALUES ('/codex/root-a/rollout.jsonl', ?, ?, 'session',
                       'gpt-5', 1, 0, 0, 0, 1, 'root-a')""",
            [(base + i, qp._iso(11, 15 + i % 29)) for i in range(count)])
        cache.commit()
    finally:
        cache.close()


@pytest.mark.parametrize("consumer", ("card", "detail"))
def test_warm_codex_crossings_read_the_ladder_not_the_history(
        tmp_path, monkeypatch, consumer):
    """§8.1 / §5.4 H9: under a matching cut the canonical crossings of the
    dashboard card (``_capture_quota_breakdown_evidence``) and of the cycle
    detail route (``_codex_breakdown_rows``) read the maintained crossing
    ladder, so doubling the entries inside a crossing interval leaves the
    rows they read unchanged (exact, not a ratio), while the cold breakdown
    reads the doubled history, and the warm answer still equals the exact
    cold one. Detects a warm crossing read that rescans its block."""
    import test_codex_quota_projection as qp
    ns, quota = qp._load(tmp_path, monkeypatch)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    identity = qp._seed_rounding_sensitive_crossings(
        ns, quota, monkeypatch, window_minutes=10_080)
    _rm_widen_crossing_interval(ns, 40, 500_000)
    arm = qp._arm_read_models(ns, monkeypatch, costs=qp.ROUNDING_COSTS)
    sources = sys.modules["_cctally_dashboard_sources"]
    history = sys.modules["_cctally_milestone_history"]
    now = dt.datetime(2026, 7, 15, 14, 30, tzinfo=dt.timezone.utc)
    reset = dt.datetime.fromisoformat(qp.RESET)

    def measure(path):
        plain = ns["open_cache_db"]()
        try:
            observations = quota.load_codex_quota_observations(
                source_root_keys={"root-a"}, cache_conn=plain)
        finally:
            plain.close()
        block = next(b.identity for b in quota.build_blocks(observations)
                     if b.identity.window_minutes == 10_080)
        counter = {"rows": 0}
        cache = _counting_cache_connection(ns, counter)
        stats = ns["open_db"]()
        try:
            cache.execute("BEGIN")
            if path == "cold":
                rows = quota.codex_quota_breakdown(
                    identity, qp.RESET, speed="standard", cache_conn=cache,
                    stats_conn=stats, arithmetic="exact")
            elif consumer == "card":
                context = sources.DashboardReadContext(
                    cache_conn=cache, stats_conn=stats,
                    range_start=now - dt.timedelta(days=30), now_utc=now,
                    display_tz_name="UTC", speed="standard")
                with query.using_cut(query.capture_cut(cache, ("codex",))):
                    captured = sources._capture_quota_breakdown_evidence(
                        context, observations)
                rows = next(r for key, (r, _f) in captured.items()
                            if key[0] is None)
            else:
                rows = history._codex_breakdown_rows(
                    block, reset, "standard", cache, stats)
            cache.execute("ROLLBACK")
            return counter["rows"], tuple(rows)
        finally:
            cache.close()
            stats.close()

    measure("warm")
    qp.drain_codex_projector(owner, arm)
    assert arm.execute("SELECT COUNT(*) FROM codex_crossing_marginals"
                       ).fetchone()[0], "the demanded ladder is stored"
    small, small_rows = measure("warm")
    cold_small, cold_small_rows = measure("cold")
    _rm_widen_crossing_interval(ns, 40, 600_000)
    qp.drain_codex_projector(owner, arm)
    big, big_rows = measure("warm")
    cold_big, cold_big_rows = measure("cold")
    arm.close()
    assert cold_big > cold_small, "non-vacuity: the cold path reads history"
    assert small > 0 and big == small, (
        f"a warm {consumer} read {small} rows before and {big} after doubling"
        " the entries inside a crossing interval")
    assert big_rows != small_rows, "non-vacuity: the widening moved a crossing"
    assert small_rows == cold_small_rows and big_rows == cold_big_rows, (
        "the warm crossings equal the exact cold breakdown")


# ── #862 §5.10: the source-deletion stamp (`.k<n>`) ──────────────────────────

def _rm_delete_in_another_process(sql, params):
    """Apply one delete from a separate interpreter, as a `cache-sync` re-ingest
    or a second dashboard would: the count must move in THAT writer's
    transaction, through the triggers, not in anything this process does."""
    import _cctally_core
    script = (
        "import sqlite3, sys, json\n"
        "c = sqlite3.connect(sys.argv[1], timeout=10)\n"
        "n = c.execute(sys.argv[2], json.loads(sys.argv[3])).rowcount\n"
        "c.commit()\n"
        "print(n)\n")
    import json as _json
    done = subprocess.run(
        [sys.executable, "-c", script, str(_cctally_core.CACHE_DB_PATH),
         sql, _json.dumps(list(params))],
        capture_output=True, text=True, timeout=60, check=True)
    assert done.stdout.strip() == "1", (done.stdout, done.stderr)


def _rm_without_k(version):
    import re
    return re.sub(r"\.k[0-9]+(?=\.|$)", "", version)


def test_claude_non_maximum_delete_by_another_process_stamps_k(
        tmp_path, monkeypatch):
    """§5.10 / §8.2 *Stamps*: a Claude delete of a non-maximum row by another
    process moves no `data_version` leg on its own (no `MAX(id)`, no mutation
    counter, no in-process generation), so before `.k<n>` the next dispatch
    idled on the snapshot taken before the deletion and the browser never
    refetched its open detail views. Detects: an idle reuse of that
    snapshot, a stamp that does not move, a `.k` placed anywhere but after
    the numeric legs (and the optional digest), a provider version that
    changes bytes, and a reused Claude provider state still carrying the
    deleted entry."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 12)
    before = _rm_build(ns)
    assert ".k" not in before.data_version, before.data_version
    import _cctally_core
    with sqlite3.connect(str(_cctally_core.CACHE_DB_PATH)) as conn:
        ids = [row[0] for row in conn.execute(
            "SELECT id FROM session_entries WHERE source_path = ?"
            " ORDER BY timestamp_utc, id", (str(paths["t050"]),))]
        top = conn.execute("SELECT MAX(id) FROM session_entries").fetchone()[0]
    assert len(ids) == 3 and ids[1] != top, "non-vacuity: a non-maximum row"
    _rm_delete_in_another_process(
        "DELETE FROM session_entries WHERE id = ?", (ids[1],))
    after = _rm_build(ns)
    assert after is not before, "an idle dispatch reused the pre-delete snapshot"
    assert ".k1" in after.data_version, after.data_version
    assert _rm_without_k(after.data_version) == before.data_version, (
        "only the stamp moves", before.data_version, after.data_version)
    head = after.data_version.split(".")
    assert head.index("k1") >= 9, (
        "`.k` follows the nine numeric legs and the optional digest", head)
    prior, current = (snap.source_bundle.sources["claude"]
                      for snap in (before, after))
    assert current.data_version == prior.data_version, (
        "provider versions keep their bytes")
    assert current is not prior, "the provider reuse leg refused the prior"
    assert _content(current).data != _content(prior).data, (
        "non-vacuity: the delete changes the published Claude state")
    again = _rm_build(ns)
    assert again.data_version == after.data_version, (
        "a stamp is stable while nothing else is deleted")


@pytest.mark.parametrize("drained", [False, True],
                         ids=["before_the_drain", "after_the_drain"])
def test_codex_non_maximum_delete_by_another_process_stamps_k(
        tmp_path, monkeypatch, drained):
    """§5.10 / §8.2 *Stamps*: the Codex twin, with the delete read before the
    owner applies it (the build reads Codex cold and the signature's count)
    and after a drain (a `cache-sync` or second dashboard that projected it:
    the count captured at the published cut). Detects: a stamp missing in
    either regime, a provider version that changes bytes, and the prior Codex
    state reused across the deletion by exact version."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_stamp_case(ns, cache, stats, drained)
    finally:
        cache.close()
        stats.close()


def _rm_codex_stamp_case(ns, cache, stats, drained):
    tui = ns["_cctally_tui"]
    _rm_codex_drain(ns)
    sig_before = tui._tui_compute_dispatch_signature(stats)
    with _rm_codex_cut():
        first = _build_source_bundle(ns, stats)
    victim, top = cache.execute(
        "SELECT MIN(id), MAX(id) FROM codex_session_entries").fetchone()
    assert victim != top, "non-vacuity: a non-maximum row"
    _rm_delete_in_another_process(
        "DELETE FROM codex_session_entries WHERE id = ?", (victim,))
    if drained:
        _rm_drain(ns)
    sig_after = tui._tui_compute_dispatch_signature(stats)
    version_before = tui._snapshot_data_version(sig_before)
    identity = tui._tui_read_claude_input_identity(stats)
    cut = (_rm_codex_cut() if drained else contextlib.nullcontext())
    with cut:
        captured = tui._tui_captured_retractions(sig_after)
        version_after = tui._snapshot_data_version(
            sig_after, retractions=captured)
        second = tui._tui_build_source_bundle(
            claude_input_identity=identity, projects_envelope={},
            stats_conn=stats, now_utc=NOW, display_tz_name="UTC",
            codex_ingest_contended=False, claude_cost_usd=0.0,
            claude_total_tokens=0, common_range_start=START,
            prior_bundle=first)
    assert captured[1] == first.retractions[1] + 1, (captured, first.retractions)
    assert sig_after != sig_before, "the dispatch signature must move"
    assert ".k" not in version_before and ".k1" in version_after, (
        version_before, version_after)
    assert _rm_without_k(version_after) == version_before, (
        "only the stamp moves", version_before, version_after)
    prior, current = (bundle.sources["codex"] for bundle in (first, second))
    assert current.data_version == prior.data_version, (
        "provider versions keep their bytes")
    assert current is not prior, "the provider reuse leg refused the prior"
    assert _content(current).data != _content(prior).data, (
        "non-vacuity: the delete changes the published Codex state")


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


@pytest.mark.parametrize("process", _RM_FREEZE_PROCESSES)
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


def test_1179_a_flagged_codex_state_never_becomes_live(tmp_path, monkeypatch):
    """Detects: a rebuild that freezes the last coherent publication serving
    an empty alert list a failed read left behind."""
    from test_codex_account_read_model import _alert_read, _FaultyStats
    ns, cache, stats, prior, live, _installed = _888_world(
        tmp_path, monkeypatch)
    serving = sys.modules["_cctally_read_model_serving"]
    module = sys.modules["_cctally_dashboard_sources"]
    try:
        real = module._alerts_wire
        failed = []

        def alerts(conn, **kwargs):
            faulty = _FaultyStats(conn, _alert_read)
            rows = real(faulty, **kwargs)
            failed.append(faulty.failed)
            return rows

        with pytest.MonkeyPatch.context() as patcher:
            patcher.setattr(module, "_alerts_wire", alerts)
            snap = _rm_codex_build(ns)
        assert failed == [1]
        assert snap.source_bundle.sources["codex"].panel_read_failures == (
            ("alerts",), ())
        assert serving._LIVE.get("codex") is live["codex"]
        assert serving._LIVE.get("claude") is not live["claude"], (
            "the healthy provider still publishes")
        _888_assert_recovers(ns, live, prior, ("codex",), "1179")
    finally:
        cache.close()
        stats.close()



@pytest.mark.parametrize("process", _RM_FREEZE_PROCESSES)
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


def test_888_a_restarted_codex_freeze_inherits_no_accounting_consumption(
        tmp_path, monkeypatch):
    """#888 S2 L9 (§5.8): the frozen Codex publication persisted across a
    restart carries no accounting provenance token (its decision deadline
    still persists), a token an older payload offers is ignored on load,
    the restarted process serves the freeze without inheriting any
    consumption, and the thaw consumes afresh. Detects a persisted token
    that a later process's allocator could mint again for a different
    population, which would admit the frozen generation as current."""
    import _cctally_db as db
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_serving as serving
    sc = sys.modules["_lib_snapshot_cache"]
    key = sc.CODEX_ACCOUNTING_PROVENANCE_KEY
    try:
        _rm_codex_drain(ns)

        def build():
            return ns["_tui_build_snapshot"](
                now_utc=NOW, skip_sync=True, precompute_envelope=True)

        prior = build().source_bundle.sources["codex"]
        token = prior.clock_data[key]
        assert token is not None and token == (
            sc.codex_accounting_consumed_provenance()), (
            "precondition: a consumed, stamped generation")
        ids = [row[0] for row in cache.execute(
            "SELECT id FROM codex_session_entries ORDER BY id")]
        cols, removed = _rm_codex_clear_step(
            cache, ids[: len(ids) // 2], start=True)
        build()
        rows = _rm_frozen_rows("codex")
        assert len(rows) == 1, "precondition: the freeze persisted"
        assert key.encode() not in rows[0], (
            "the persisted Codex state carries the provenance token")
        if "codex_next_decision_at" in prior.clock_data:
            assert b"codex_next_decision_at" in rows[0], (
                "the decision deadline must still persist")

        _rm_new_process()
        sc.reset_codex_accounting_consumption_for_tests()
        module.reset_codex_projected_provenance_for_tests()
        real_decode = serving.decode_payload

        def older_payload(provider, payload):
            state, panels, legs = real_decode(provider, payload)
            if provider == "codex" and state is not None:
                state = replace(state, clock_data={
                    **dict(state.clock_data or {}), key: token})
            return state, panels, legs

        monkeypatch.setattr(serving, "decode_payload", older_payload)
        frozen = build().source_bundle.sources["codex"]
        assert frozen.data_version == prior.data_version, (
            "precondition: the restart served the freeze")
        assert key not in frozen.clock_data, (
            "a loaded payload's token survived the restart")
        assert sc.codex_accounting_consumed_provenance() is None, (
            "the frozen load inherited an accounting consumption")

        marks = ", ".join("?" for _ in cols)
        cache.executemany(
            f"INSERT INTO codex_session_entries ({', '.join(cols)})"
            f" VALUES ({marks})", removed)
        cache.execute("INSERT INTO cache_meta(key, value) VALUES (?, 't')",
                      (db.ACCOUNTING_CODEX_COMPLETION_KEY,))
        cache.commit()
        thawed = build().source_bundle.sources["codex"]
        consumed = sc.codex_accounting_consumed_provenance()
        assert consumed is not None and thawed.clock_data[key] == consumed, (
            "the thaw must consume afresh before Codex is current")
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


def _rm_tui_build(ns):
    return ns["_tui_build_snapshot"](now_utc=_RM_NOW, skip_sync=True,
                                     precompute_envelope=False)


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


@pytest.mark.parametrize("moment", ["signature", "between-readers"])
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


@pytest.mark.parametrize("fallback", ["wins", "refused", "raced"])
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
_RM_HELD_BUILDS = 6


def _rm_held_claude_tokens(snap):
    """The Claude input tokens each top-level panel publishes."""
    return {name: sum(int(row.input_tokens) for row in getattr(snap, name))
            for name in ("daily_panel", "weekly_periods", "monthly_periods")}


def _rm_held_codex_tokens(snap):
    """The Codex total tokens each published Codex period panel carries."""
    periods = snap.source_bundle.sources["codex"].data["periods"]
    return {name: int(periods[name]["total_tokens"])
            for name in ("daily", "weekly", "monthly") if name in periods}


@pytest.mark.parametrize("surface", ["dashboard", "tui"])
def test_sustained_writes_during_builds_publish_every_write_next_tick(
        tmp_path, monkeypatch, surface):
    """§5.5 amendment 5a: another writer commits one Claude and one Codex
    entry on entry to every consumer phase of every build (several agents'
    hook ticks during a build), over several builds. Every publication must
    describe one committed state, every panel alike: exactly the writes
    committed before the build started (the build reads its cut inputs in
    one held snapshot opened after its owner phase, so a write during the
    build is published by the next build, after that build's projector
    applies it). No build calls a cold aggregator, refills a retired
    whole-population owner or keeps its last publication. Detects: per-
    reader cut re-verification that loses the cut to every commit landing
    mid-build, so the build retries and then serves its last publication
    (or a cold build) while the writes continue, and the dashboard lags the
    store under sustained use."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_serving as serving
    import _lib_perf
    written = [0]

    def write():
        k = written[0]
        written[0] += 1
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
            " VALUES ('/claude/held.jsonl', ?, ?, ?, ?, ?, ?, 9, 0, 0, ?, ?)",
            (600_000 + k, ts, _RM_MODEL, f"m-held-{k}", f"r-held-{k}",
             400 + k, int(seq), ts))
        _rm_codex_mutate(cache, "append", 900_000 + k)  # commits both

    def claude_expected(m):
        return sum(400 + k for k in range(m))

    try:
        write()  # a Claude generation with a fed head, as in production
        _rm_codex_drain(ns)

        def build():
            return ns["_tui_build_snapshot"](
                now_utc=NOW, skip_sync=True,
                precompute_envelope=surface == "dashboard")

        base = build()
        base_writes = written[0]
        assert any(_rm_held_claude_tokens(base).values()), (
            "non-vacuity: the Claude panels publish the entries")
        real_phase = _lib_perf.phase
        armed = [False]

        def phase(name):
            if armed[0] and str(name).startswith("build."):
                write()
            return real_phase(name)

        keeps: list = []
        real_kept = serving.kept_freeze

        def kept(provider):
            keeps.append(provider)
            return real_kept(provider)

        snaps: list = []
        write()  # the writes have started before the first build
        watched = (*_RM_COLD_AGGREGATORS, *_RM_CODEX_COLD_AGGREGATORS)
        if surface == "tui":
            # The TUI build's projects envelope and Claude cache report have
            # no projection and no cross-tick cache: every TUI build folds
            # them from base rows, whatever the cut.
            watched = tuple(name for name in watched if name not in (
                "_projects_iter_session_entries",
                "get_claude_session_entries"))
        with monkeypatch.context() as patcher:
            patcher.setattr(_lib_perf, "phase", phase)
            patcher.setattr(serving, "kept_freeze", kept)
            with _rm_cold_calls(monkeypatch, watched) as cold:
                for _ in range(_RM_HELD_BUILDS):
                    before = written[0]
                    armed[0] = True
                    try:
                        snap = build()
                    finally:
                        armed[0] = False
                    assert written[0] > before, (
                        "non-vacuity: writes landed during the build")
                    snaps.append((before - base_writes, snap))
                    assert _rm_retained_claude_owners() == {}, (
                        "a cold fallback refilled a retired owner",
                        _rm_retained_claude_owners())
            assert cold == [], ("a cold builder ran under sustained writes",
                                cold)
        assert keeps == [], ("a build kept its last publication under "
                             "sustained writes", keeps)
        settled = build()  # the writes stop: everything is published
        snaps.append((written[0] - base_writes, settled))
        base_claude = _rm_held_claude_tokens(base)
        delta_codex = None
        if surface == "dashboard":
            base_codex = _rm_held_codex_tokens(base)
            assert base_codex, "non-vacuity: Codex period panels"
            total = written[0] - base_writes
            delta_codex = {
                name: (value - base_codex[name]) // total
                for name, value in _rm_held_codex_tokens(settled).items()}
            assert any(delta_codex.values()), (
                "non-vacuity: the Codex panels publish the writes",
                delta_codex)
        for index, (m, snap) in enumerate(snaps):
            want = claude_expected(base_writes + m) - claude_expected(
                base_writes)
            got = {name: value - base_claude[name]
                   for name, value in _rm_held_claude_tokens(snap).items()}
            assert set(got.values()) == {want}, (
                "a Claude publication that is not the writes committed "
                "before its build", index, m, want, got)
            if delta_codex is None:
                continue
            got = {name: value - base_codex[name]
                   for name, value in _rm_held_codex_tokens(snap).items()}
            assert got == {name: m * per for name, per in
                           delta_codex.items()}, (
                "a Codex publication that is not the writes committed "
                "before its build", index, m, got, delta_codex)
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("point", ["handoff", "first-read", "publication"])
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


@pytest.mark.parametrize("outcome", ["published", "refused", "raised"])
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


def test_a_held_read_outside_the_cut_handle_fails_loudly(tmp_path,
                                                        monkeypatch):
    """§5.5 amendment 5a (*Coverage*): inside a held build a projection
    reader and a dispatch-signature read run only in the open cut handle;
    once the handle is released (before installation) either raises
    `HeldSnapshotViolation`, a `BaseException` no broad handler swallows,
    instead of reading a later state. Detects: a consumer added after the
    release point, or a stamp read through its own fresh session, that
    silently publishes a value from another snapshot than the rest of the
    build."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_query as query
    tui = sys.modules["_cctally_tui"]
    window = query.Window.half_open(_RM_NOW - dt.timedelta(days=7), _RM_NOW)
    with query.holding_cut() as handle:
        assert handle is not None and handle.cut is not None \
            and handle.cut.covers("claude"), "precondition: a covering cut"
        assert len(_rm_held_open()) == 1
        inside = query.read_through(
            "claude", lambda cut: query.claude_window(cut, window))
        assert inside is not query.MISS
        query.release_build_handle()
        assert _rm_held_open() == (), "the release ended the snapshot"
        with pytest.raises(query.HeldSnapshotViolation):
            query.read_through(
                "claude", lambda cut: query.claude_window(cut, window))
        with pytest.raises(query.HeldSnapshotViolation):
            tui._tui_compute_dispatch_signature(None)
    assert query.build_cut() is None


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


#: One statement long enough to cross several progress-callback intervals.
_RM_LONG_SQL = ("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1"
                " FROM n WHERE i < 2000000) SELECT i FROM n")


@pytest.mark.parametrize("boundary", ["statement", "iteration"])
def test_a_long_read_past_the_pin_ceiling_expires_inside_the_read(
        tmp_path, monkeypatch, boundary):
    """§1 Amendment F1 (F1.2): the 60 s ceiling is checked at bounded read
    boundaries inside long reads, not only before each statement. One long
    statement in the cut handle whose progress callback (the CPU pacer's
    checkpoint) sees the fake clock pass the ceiling (``statement``), and an
    iteration of a cursor that crosses it between fetch batches
    (``iteration``), each raise ``CutHandleExpired`` with the handle
    released, never ``sqlite3.OperationalError``. Detects a single long
    covered statement or row walk that pins the WAL past the ceiling
    because the ceiling was only checked when the statement started."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_query as query
    import _lib_cpu_pacer
    with monkeypatch.context() as patcher:
        advance = _rm_pin_clock(patcher)
        calls: list = []
        real = _lib_cpu_pacer.progress_handler

        def handler():
            if boundary == "statement" and not calls:
                advance(61)  # the ceiling passes inside the statement
            calls.append(1)
            return real()

        patcher.setattr(_lib_cpu_pacer, "progress_handler", handler)
        with query.holding_cut() as handle:
            assert handle is not None and handle.cut is not None, (
                "precondition: a covering cut")
            with pytest.raises(query.CutHandleExpired):
                if boundary == "statement":
                    handle.view.execute(
                        "SELECT count(*) FROM (" + _RM_LONG_SQL + ")"
                    ).fetchone()
                else:
                    rows = iter(handle.view.execute(_RM_LONG_SQL))
                    next(rows)
                    advance(61)  # the ceiling passes between two batches
                    for _row in rows:
                        pass
            if boundary == "statement":
                assert calls, "non-vacuity: the progress callback ran"
            assert handle.released and handle.expired
    assert _rm_held_open() == (), "the expired handle was not released"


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


@pytest.mark.parametrize("process", ["live", "restarted"])
def test_a_pin_past_its_ceiling_keeps_or_builds_a_ready_provider_cold(
        tmp_path, monkeypatch, process):
    """§1 Amendment F1 (F1.2, F1.3): a covered read that holds the cut
    handle past its 60 s ceiling releases the handle at that read and the
    build unwinds; then each covered provider is decided on its own. With a
    live publication (``live``) it is kept under its original stamps and no
    cold builder runs. A readable, ``ready`` provider with no live
    publication in this process (``restarted``) is built cold once and
    published with its actual values, panels and ``sources.all`` alike,
    with no warning. Detects: a held snapshot that pins the WAL past its
    ceiling, and a ready Claude published unavailable
    (``source_ingest_contended``) for as long as its builds keep expiring,
    which is what a restarted dashboard showed while a Codex successor
    generation built."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    prior = _rm_dashboard_build(ns)
    _rm_hook_commit(paths, 0)
    if process == "restarted":
        _rm_new_process()
    with monkeypatch.context() as patcher:
        advance = _rm_pin_clock(patcher)
        slowed = _rm_slow_first_read(patcher, advance, 61)
        expiries = _rm_expiries(patcher)
        with _rm_cold_calls(monkeypatch) as cold:
            snap = _rm_dashboard_build(ns)
    assert slowed and True in expiries, (
        "non-vacuity: a covered read held the handle past its ceiling",
        slowed, expiries)
    assert _rm_held_open() == (), "the expired handle was not released"
    claude = snap.source_bundle.sources["claude"]
    assert claude.availability != "unavailable", (
        "a ready Claude was published unavailable", claude.warnings)
    if process == "live":
        assert cold == [], ("a live provider past the ceiling was built "
                            "cold", cold)
        assert _rm_retained_claude_owners() == {}
        _rm_assert_coherent(snap, prior, "kept past the ceiling")
    # #1135: the next build runs before the cold oracle, whose in-process
    # cold build would otherwise leave panels for it to reuse.
    final = _rm_dashboard_build(ns)
    truth = _rm_fresh_cold(ns, monkeypatch)
    assert truth.daily_total_cost_usd > prior.daily_total_cost_usd, (
        "non-vacuity: the commit moves the published cost")
    if process == "restarted":
        assert claude.warnings == (), claude.warnings
        _rm_assert_coherent(snap, truth, "a ready Claude built cold")
        for source in ("claude", "all"):
            got = snap.source_bundle.sources[source]
            want = truth.source_bundle.sources[source]
            assert _rm_diff(_content(got).data, _content(want).data) is None, (
                source, _rm_diff(_content(got).data, _content(want).data))
    _rm_assert_coherent(final, truth, "the next build")


def test_an_owner_waiting_on_a_share_fold_releases_its_pin_at_the_ceiling(
        tmp_path, monkeypatch):
    """§1 Amendment F2 (F2.3), FIX7 item 3 (recheck P2): the fold gate
    bounded only the route's wait. An owner entering its covered Codex
    capture (`_open_codex_source_overlay`) while a share's fold is active
    already holds its cut handle's WAL pin, and it waited for the share
    without bound. A share holds its fold while the owner's pin is 59 s
    old; the owner must wait only for the remaining second and then take
    F1.3's fallback: release the pin by the 60 s ceiling, while the share
    is still folding, and unwind with ``CutHandleExpired`` (the signal the
    coherent build turns into its keep-plan retry), leaving the gate free,
    so a coherent build follows. Detects an owner pin held past its ceiling
    for as long as a share folds."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_query as query
    _rm_dashboard_build(ns)
    module = sys.modules["_cctally_dashboard_sources"]
    holding, released = threading.Event(), threading.Event()
    finished = threading.Event()
    out: dict = {}

    def share_main():
        # A share's route fold, holding the gate open until the owner's pin
        # is released (a 5 s backstop stands for a share that keeps folding
        # past the ceiling).
        module._enter_route_fold_section()
        try:
            holding.set()
            out["released_while_folding"] = released.wait(5.0)
        finally:
            module._exit_route_fold_section()
            finished.set()

    share = threading.Thread(target=share_main, daemon=True)
    with monkeypatch.context() as patcher:
        advance = _rm_pin_clock(patcher)
        real_release = query.CutHandle.release

        def release(self):
            if self.held_ns is None:
                out.setdefault("released_at", time.monotonic())
                released.set()
            return real_release(self)

        patcher.setattr(query.CutHandle, "release", release)
        with query.holding_cut() as handle:
            assert handle is not None and handle.cut is not None, (
                "precondition: a covering cut handle")
            share.start()
            assert holding.wait(PRESENCE_BACKSTOP_SECONDS)
            advance(59)  # the owner's pin is 59 s old
            entered = time.monotonic()
            try:
                module._open_codex_source_overlay()
            except query.CutHandleExpired:
                out["expired"] = True
            else:
                out["expired"] = False
                module._CODEX_SOURCE_OVERLAY_STATE.overlay.discard()
            assert finished.wait(PRESENCE_BACKSTOP_SECONDS)
            assert out.get("released_while_folding") and (
                out["released_at"] - entered < 3.0), (
                "the owner held its pin past its ceiling while a share "
                "folded", out)
            assert out["expired"] and handle.released and handle.expired, (
                "the owner did not take the fallback at its ceiling", out)
    assert _rm_held_open() == (), "the expired handle was not released"
    assert module._CODEX_SOURCE_OWNER_SECTIONS == 0, "the gate was left held"
    _rm_hook_commit(paths, 0)
    _rm_assert_coherent(_rm_dashboard_build(ns), _rm_fresh_cold(
        ns, monkeypatch), "the build that follows")


def test_a_pin_refused_after_the_handoff_commit_keeps_the_prior_publication(
        tmp_path, monkeypatch):
    """#862 §1 F2.2 (revision 5): the step-2 handoff commits the projector's
    tail and its pin admission is then refused. The commit stands, so the
    projector's progress is visible, but the attempt opens no second cut:
    it publishes through the provider keep plan, so the publication carries
    the prior values and stamps, and the next build publishes the commit.
    #1135: a loaded host can refuse build after build while the writes go
    on (the D4 time is wall-clock), so three consecutive builds are refused
    here, each after another commit. Every one keeps the same prior
    publication, keeps the committed progress, calls no cold aggregator and
    leaves no retired owner filled; the first unrefused build after the
    writes stop publishes the current state. Detects a refusal that opened
    a second cut at the new head and published values the refused handoff
    never verified, a keep that drifts from its publication's values or
    stamps, and a keep that falls back to a cold builder."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    prior = _rm_dashboard_build(ns)
    refused: list = []
    opened: list = []
    snaps: list = []
    with monkeypatch.context() as patcher:
        # The projector holds back, so the build's owner phase hands off.
        patcher.setattr(owner, "run_projector", lambda *a, **k: None)
        real_pin, real_open = query.pin_cut_snapshot, query.open_cut_handle
        builds = [0]

        def pin(*a, **k):
            if k.get("admit_by") is not None and len(refused) < builds[0]:
                refused.append(1)       # the handoff's pin, after its commit
                return None
            return real_pin(*a, **k)

        def open_cut(providers):
            opened.append(tuple(providers))
            return real_open(providers)

        patcher.setattr(query, "pin_cut_snapshot", pin)
        patcher.setattr(query, "open_cut_handle", open_cut)
        with _rm_cold_calls(monkeypatch) as cold:
            for k in range(3):
                _rm_hook_commit(paths, k)
                builds[0] += 1
                snaps.append(_rm_dashboard_build(ns))
                assert len(refused) == builds[0], (
                    "non-vacuity: the handoff committed and its pin was "
                    "refused", refused)
                cache = ns["open_cache_db"]()
                try:
                    generation = owner.serving_generation(cache, "claude")
                    assert generation is not None and (
                        generation.applied_seq
                        == owner.feed_head(cache, "claude")), (
                        "the refused handoff's committed progress was lost")
                finally:
                    cache.close()
                assert _rm_retained_claude_owners() == {}, (
                    "a refused handoff refilled a retired owner",
                    _rm_retained_claude_owners())
        assert cold == [], ("a refused handoff ran a cold builder", cold)
    assert opened == [], ("a refused handoff opened a second cut", opened)
    for snap in snaps:
        _rm_assert_coherent(snap, prior, "kept after a refused pin")
        assert snap.source_bundle.sources["claude"].data_version == (
            prior.source_bundle.sources["claude"].data_version), (
            "the kept publication's stamps moved")
    # The recovery build runs before the cold oracle, whose in-process cold
    # build would otherwise leave panels for it to reuse.
    recovered = _rm_dashboard_build(ns)
    truth = _rm_fresh_cold(ns, monkeypatch)
    assert truth.daily_total_cost_usd > prior.daily_total_cost_usd, (
        "non-vacuity: the commits move the published cost")
    _rm_assert_coherent(recovered, truth, "the next build")


def test_a_refused_handoff_in_the_no_sync_single_build_builds_cold(
        tmp_path, monkeypatch):
    """#862 §1 F2.2 with §5.5 amendment 5a, open residual 12 (review P3); a
    preservation control: it passes before and after FIX14. Failure it
    detects: ``dashboard --no-sync`` has a single build and no next tick, so
    a ``HandoffRefused`` that escaped its coherent build would leave the
    frozen dashboard with no snapshot at all, and a retry that opened a
    second cut would publish values the refused handoff never verified.
    ``HandoffRefused`` is a ``CutHandleExpired``: under
    ``_tui_single_build`` the build takes the cache-only cold fallback,
    which opens no cut and publishes the committed state."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    tui = sys.modules["_cctally_tui"]
    prior = _rm_dashboard_build(ns)
    _rm_hook_commit(paths, 0)
    refused: list = []
    opened: list = []
    with monkeypatch.context() as patcher:
        patcher.setattr(owner, "run_projector", lambda *a, **k: None)
        real_pin, real_open = query.pin_cut_snapshot, query.open_cut_handle

        def pin(*a, **k):
            if k.get("admit_by") is not None and not refused:
                refused.append(1)       # the handoff's pin, after its commit
                return None
            return real_pin(*a, **k)

        def open_cut(providers):
            opened.append(tuple(providers))
            return real_open(providers)

        patcher.setattr(query, "pin_cut_snapshot", pin)
        patcher.setattr(query, "open_cut_handle", open_cut)
        with tui._tui_single_build():
            snap = _rm_dashboard_build(ns)
    assert refused, "non-vacuity: the handoff committed and its pin refused"
    assert opened == [], ("the single build's fallback opened a cut", opened)
    truth = _rm_fresh_cold(ns, monkeypatch)
    assert truth.daily_total_cost_usd > prior.daily_total_cost_usd, (
        "non-vacuity: the commit moves the published cost")
    _rm_assert_coherent(snap, truth, "the single build's cold fallback")


def test_an_owner_pin_deadline_counts_from_the_pin_and_expires_on_the_wake(
        tmp_path, monkeypatch):
    """#862 §1 F2.3 (revision 5): an owner entering its covered Codex
    capture while a share's fold is active waits only for the rest of its
    pin's lifetime, and that lifetime is anchored at the pin's acquisition,
    not at the verification that follows it. Expiry is checked before the
    owner section is claimed, on every wake, so a share that ends exactly at
    the deadline cannot admit an expired pin. The verification is delayed
    30 s and the share ends at the pin's 60 s deadline: the build must
    release its handle there and take F1.3's fallback in that same build
    (its keep plan keeping the prior publication). Detects a ceiling that
    starts at the verification (30 s late) and a wake that claims the
    section before checking the expiry."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_query as query
    try:
        _rm_codex_drain(ns)
        prior = _rm_codex_build(ns)
        pins: list = []
        delayed: list = []
        out: dict = {}
        holding, waiting = threading.Event(), threading.Event()
        with monkeypatch.context() as patcher:
            advance = _rm_pin_clock(patcher)
            expiries = _rm_expiries(patcher)
            real_pin, real_verify = (query.pin_cut_snapshot,
                                     query.verify_cut_handle)
            real_remaining = module._owner_pin_remaining

            def pin(*a, **k):
                snapshot = real_pin(*a, **k)
                if snapshot is not None:
                    pins.append(query.time.monotonic())
                return snapshot

            def verify(snapshot, providers):
                if snapshot is not None and not delayed:
                    delayed.append(1)
                    advance(30)          # the verification takes 30 s
                return real_verify(snapshot, providers)

            def remaining(handle):
                waiting.set()           # the owner waits on the share
                return real_remaining(handle)

            patcher.setattr(query, "pin_cut_snapshot", pin)
            patcher.setattr(query, "verify_cut_handle", verify)
            patcher.setattr(module, "_owner_pin_remaining", remaining)

            def share_main():
                module._enter_route_fold_section()
                try:
                    holding.set()
                    out["owner_waited"] = waiting.wait(
                        PRESENCE_BACKSTOP_SECONDS)
                    if pins:
                        # The share ends exactly at the pin's deadline.
                        advance(pins[0] + query.PIN_CEILING_SECONDS
                                - query.time.monotonic())
                finally:
                    module._exit_route_fold_section()

            share = threading.Thread(target=share_main, daemon=True)
            share.start()
            assert holding.wait(PRESENCE_BACKSTOP_SECONDS)
            snap = _rm_codex_build(ns)
            share.join(PRESENCE_BACKSTOP_SECONDS)
        assert pins and delayed and out.get("owner_waited"), (
            "non-vacuity: a pinned, delayed handle waited on the share",
            pins, delayed, out)
        assert True in expiries, (
            "the owner claimed its section with a pin past its deadline",
            expiries)
        assert _rm_held_open() == (), "the expired handle was not released"
        assert module._CODEX_SOURCE_OWNER_SECTIONS == 0
        codex = snap.source_bundle.sources["codex"]
        assert codex.data_version == (
            prior.source_bundle.sources["codex"].data_version), (
            "the fallback did not keep the live Codex publication")
        assert _rm_diff(_content(codex).data, _content(
            prior.source_bundle.sources["codex"]).data) is None
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("delay", ["after-pinning-read", "inside-capture-cut"])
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


def _rm_uncovered_world(tmp_path, monkeypatch, provider):
    """One provider projected at its feed head and the other (``provider``)
    with no serving generation: Codex while a successor Codex generation
    bootstraps after a Codex re-ingest, Claude while its own bootstraps
    during an upgrade. A dashboard build reads the covered provider through
    its cut handle and builds ``provider`` cold. Returns ``(ns, cache,
    stats, prior)``, ``prior`` the first publication (both populated)."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_owner as owner
    _rm_claude_entry(cache, 0)
    _rm_codex_drain(ns)
    real = owner.serving_generation
    #: Clearing it gives ``provider`` its serving generation back.
    uncovered = ns[f"_rm_{provider}_uncovered"] = [True]
    monkeypatch.setattr(owner, "serving_generation", lambda conn, name,
                        *a, **k: None if name == provider and uncovered
                        else real(conn, name, *a, **k))
    prior = _rm_codex_build(ns)
    assert prior.source_bundle.sources["claude"].availability == "ok"
    assert prior.source_bundle.sources["codex"].data["sessions"]["rows"], (
        "non-vacuity: a populated Codex")
    return ns, cache, stats, prior


def _rm_uncovered_codex_world(tmp_path, monkeypatch):
    """``_rm_uncovered_world`` with Codex uncovered (Claude live)."""
    return _rm_uncovered_world(tmp_path, monkeypatch, "codex")


def _rm_codex_truth(ns, monkeypatch):
    return _rm_fresh_cold(ns, monkeypatch, _rm_codex_build)


def _rm_assert_codex_equal(snap, truth, label):
    got = _content(snap.source_bundle.sources["codex"]).data
    want = _content(truth.source_bundle.sources["codex"]).data
    assert _rm_diff(got, want) is None, (label, _rm_diff(got, want))


def _rm_count_folds(patcher, after_first=None):
    """Every cold Codex fold (``build_codex_source_state_from_capture``),
    discarded attempts included; ``after_first`` runs once, inside the
    first fold, after it returns its state."""
    tui = sys.modules["_cctally_tui"]
    real = tui.build_codex_source_state_from_capture
    folds: list = []

    def fold(*a, **k):
        folds.append(1)
        out = real(*a, **k)
        if len(folds) == 1 and after_first is not None:
            after_first()
        return out

    patcher.setattr(tui, "build_codex_source_state_from_capture", fold)
    return folds


#: The source-bundle captures that read each provider's base rows when the
#: build's cut does not cover it.
_RM_UNCOVERED_CAPTURES = {
    "codex": ("capture_codex_source_state",),
    "claude": ("_tui_capture_claude_aggregates",
               "_tui_capture_claude_budget_domain"),
}


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_an_uncovered_provider_is_captured_after_the_cut_handle_ends(
        tmp_path, monkeypatch, provider):
    """§1 Amendment F1 (F1.2): the cut handle covers the covered providers'
    reads only. A provider the cut does not cover (``codex``: no serving
    generation while its successor bootstraps; ``claude``: the same during
    an upgrade, with Codex covered) is captured after the handle is
    released, before any of its source-bundle SQL, and the covered provider
    still installs coherently. Detects: a handle held across the legacy cold
    build of the uncovered provider (97 to 172 s at double size for Codex),
    which pins the WAL for that long and expires the covered build, so the
    covered provider is never published from that build."""
    ns, cache, stats, prior = _rm_uncovered_world(tmp_path, monkeypatch,
                                                  provider)
    tui = sys.modules["_cctally_tui"]
    try:
        _rm_claude_entry(cache, 1)
        _rm_codex_mutate(cache, "append", 910_000)
        if provider == "claude":
            _rm_codex_drain(ns)  # Codex covered at its new head
        seen: list = []

        def spy(name):
            real = getattr(tui, name)

            def capture(*a, **k):
                seen.append((name, _rm_handle_open(), _rm_held_open()))
                return real(*a, **k)
            return capture

        with monkeypatch.context() as patcher:
            for name in _RM_UNCOVERED_CAPTURES[provider]:
                patcher.setattr(tui, name, spy(name))
            snap = _rm_codex_build(ns)
        assert {name for name, *_ in seen} == set(
            _RM_UNCOVERED_CAPTURES[provider]), (
            "non-vacuity: the build captured the uncovered provider", seen)
        assert [opened for _n, *opened in seen] == [[False, ()]] * len(seen), (
            "the uncovered capture ran inside the cut handle", seen)
        truth = _rm_codex_truth(ns, monkeypatch)
        _rm_assert_coherent(snap, truth, "the Claude panels")
        assert snap.daily_total_cost_usd > prior.daily_total_cost_usd, (
            "non-vacuity: the Claude write is published")
        _rm_assert_codex_equal(snap, truth, "the Codex source")
        got = _content(snap.source_bundle.sources["claude"]).data
        want = _content(truth.source_bundle.sources["claude"]).data
        assert _rm_diff(got, want) is None, ("the Claude source",
                                             _rm_diff(got, want))
    finally:
        cache.close()
        stats.close()


def test_a_codex_write_during_the_cut_never_discards_an_uncovered_claude(
        tmp_path, monkeypatch):
    """§1 Amendment F1 (F1.2), preservation control (passes before and
    after the uncovered Claude read moves past the release): with Claude
    uncovered and Codex covered, a Codex commit by a second writer between
    the cut's open and the Claude read binds nothing Claude's read depends
    on, so the build installs Claude's new values in one attempt. Detects a
    Claude binding that names Codex's legs, which would discard Claude on
    every Codex hook write while a Claude generation bootstraps."""
    ns, cache, stats, prior = _rm_uncovered_world(tmp_path, monkeypatch,
                                                  "claude")
    tui = sys.modules["_cctally_tui"]
    try:
        _rm_claude_entry(cache, 1)
        with monkeypatch.context() as patcher:
            armed, fired = _rm_inside_the_cut(
                patcher, lambda: _rm_codex_mutate(cache, "append", 920_000))
            attempts: list = []
            real = tui._tui_build_snapshot_once

            def attempt(**k):
                attempts.append(1)
                return real(**k)

            patcher.setattr(tui, "_tui_build_snapshot_once", attempt)
            armed.append(1)
            snap = _rm_codex_build(ns)
        assert fired == [True], ("non-vacuity: a Codex commit landed inside "
                                 "the cut handle", fired)
        assert attempts == [1], ("a Codex write between the cut and the "
                                 "Claude read discarded the build", attempts)
        assert _rm_held_open() == ()
        truth = _rm_codex_truth(ns, monkeypatch)
        assert snap.daily_total_cost_usd > prior.daily_total_cost_usd, (
            "non-vacuity: the Claude write is published")
        _rm_assert_coherent(snap, truth, "the uncovered Claude panels")
        got = _content(snap.source_bundle.sources["claude"]).data
        want = _content(truth.source_bundle.sources["claude"]).data
        assert _rm_diff(got, want) is None, ("the uncovered Claude source",
                                             _rm_diff(got, want))
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("path", ["full", "idle"])
def test_work_after_the_last_covered_read_cannot_expire_the_build(
        tmp_path, monkeypatch, path):
    """§1 Amendment F1 (F1.2): with both providers covered, the cut handle
    ends at the build's last covered read (the Codex capture), on the full
    path and on the idle adapter (an unchanged dispatch key whose Codex
    cycle decision deadline passed). The Codex fold, the assembly, the
    legacy-graph charge and the post-build validation run after it, so a
    fold that runs past the 60 s ceiling (the fake clock moved inside it)
    installs the completed capture: no expiry, no retry, and the published
    Codex and Claude equal the cold truth. Detects a handle held through
    the fold and assembly (12 to 14 s at current size), which expires a
    capture that already completed and discards the whole build."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    try:
        _rm_claude_entry(cache, 0)
        _rm_codex_drain(ns)
        _rm_codex_build(ns)
        if path == "full":
            _rm_claude_entry(cache, 1)
            _rm_codex_mutate(cache, "append", 910_000)
            _rm_codex_drain(ns)
        with monkeypatch.context() as patcher:
            idle_builds: list = []
            if path == "idle":
                patcher.setattr(tui, "codex_decision_deadline_passed",
                                lambda *a, **k: True)
                real_idle = tui._tui_build_idle_snapshot

                def idle(*a, **k):
                    idle_builds.append(1)
                    return real_idle(*a, **k)

                patcher.setattr(tui, "_tui_build_idle_snapshot", idle)
            advance = _rm_pin_clock(patcher)
            expiries = _rm_expiries(patcher)
            real_fold = tui.build_codex_source_state_from_capture
            seen: list = []

            def fold(*a, **k):
                seen.append((_rm_handle_open(), _rm_held_open()))
                advance(61)  # the fold runs past the ceiling
                return real_fold(*a, **k)

            patcher.setattr(tui, "build_codex_source_state_from_capture",
                            fold)
            attempts: list = []
            real_once = tui._tui_build_snapshot_once

            def attempt(**k):
                attempts.append(1)
                return real_once(**k)

            patcher.setattr(tui, "_tui_build_snapshot_once", attempt)
            snap = _rm_codex_build(ns)
        assert seen, "non-vacuity: the build folded a covered Codex capture"
        assert idle_builds == ([1] if path == "idle" else []), (
            "non-vacuity: the build took the intended path", idle_builds)
        assert seen[0] == (False, ()), (
            "the cut handle was still open when the Codex fold started",
            seen)
        assert True not in expiries and attempts == [1], (
            "work after the last covered read expired the build",
            expiries, attempts)
        assert _rm_held_open() == ()
        truth = _rm_codex_truth(ns, monkeypatch)
        _rm_assert_codex_equal(snap, truth, "the covered Codex")
        _rm_assert_coherent(snap, truth, "the covered Claude")
    finally:
        cache.close()
        stats.close()


def test_a_legacy_codex_publication_is_charged_until_it_retires(
        tmp_path, monkeypatch):
    """§1 Amendment F1 (F1.5), §5.9, §5.11: the graph a published cold
    Codex state retains while Codex has no serving generation is charged to
    the retained legacy source graph owner, and the charge is released when
    Codex is served from its projection again and the last snapshot holding
    the legacy state is gone. Detects the blind R6 owner gate (the legacy
    graph invisible to owner accounting) and a charge that outlives the
    graph it describes."""
    import gc

    ns, cache, stats, prior = _rm_uncovered_codex_world(tmp_path, monkeypatch)
    # The world loads its own modules, so the owner starts empty with it.
    sources = sys.modules["_cctally_dashboard_sources"]
    base = (0, 0)

    def held():
        stats = sources.legacy_source_graph_memory_stats()
        return int(stats["estimatedBytes"]), int(stats["holderCount"])

    try:
        charged, holders = held()
        codex = prior.source_bundle.sources["codex"]
        assert codex.data["sessions"]["rows"], "non-vacuity: a legacy Codex"
        assert holders >= 1 and charged > sys.getsizeof(codex), (
            "the published legacy Codex graph is not charged",
            charged, holders)
        ns["_rm_codex_uncovered"].clear()
        _rm_codex_mutate(cache, "append", 930_000)
        _rm_codex_drain(ns)
        for _ in range(2):
            snap = _rm_codex_build(ns)
        assert _rm_held_open() == ()
        served = snap.source_bundle.sources["codex"]
        assert served is not codex and served.data["sessions"]["rows"], (
            "non-vacuity: Codex is published from its projection")
        prior = codex = None
        gc.collect()
        # The projected publication is alive and charges nothing here.
        assert held() == base, ("the retired legacy graph is still charged",
                                held(), base)
        snap = served = None
    finally:
        cache.close()
        stats.close()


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


def _rm_codex_owner_bytes(module, name):
    return next(owner.retained_bytes()
                for owner in module._CODEX_SOURCE_CACHE_OWNERS
                if owner.name == name)


def _rm_retained_projection_bytes(module):
    """The charges of the retained projected report and session stores
    (#862 §1 F3.9 Q9), which a projection-served build keeps."""
    key = module._RETAINED_PROJECTION_KEY
    return sum(owner.entry_bytes(key)
               for owner in module._CODEX_SOURCE_CACHE_OWNERS
               if owner.reader is None and key in owner.cache)


def _rm_prior_publication(ns, monkeypatch, prior_leg):
    """The Codex world's first publication. ``cold-full``: a process that
    does not project builds it, so the next build takes the full path.
    ``cold-idle``: a projecting process whose cut covered nothing yet (a
    generation not active at the first build), so the next build's
    dispatch key is unchanged and it takes the idle path. ``covered``: an
    ordinary build under a cut covering both providers."""
    if prior_leg == "cold-full":
        return _rm_cold_snapshot(ns, monkeypatch, _rm_codex_build)
    if prior_leg == "cold-idle":
        import _cctally_read_model_query as query
        with monkeypatch.context() as patcher:
            patcher.setattr(sys.modules["_cctally_tui"],
                            "_tui_install_build_cut",
                            lambda: query.install_build_cut(None))
            return _rm_codex_build(ns)
    return _rm_codex_build(ns)


def _rm_count_idle_builds(patcher):
    tui = sys.modules["_cctally_tui"]
    idles: list = []
    real = tui._tui_build_idle_snapshot

    def idle(*a, **k):
        idles.append(1)
        return real(*a, **k)

    patcher.setattr(tui, "_tui_build_idle_snapshot", idle)
    return idles


@pytest.mark.parametrize("prior_leg", ["cold-full", "cold-idle", "covered"])
def test_a_cold_codex_generation_is_not_reused_once_a_cut_covers_codex(
        tmp_path, monkeypatch, prior_leg):
    """§5.9, §1 F1.5 (#862 FIX3b): a Codex generation folded by the legacy
    cold leg (no Codex cut) is neither reused at an unchanged version nor
    idled once the owner's build has a cut that covers Codex. That build
    runs exactly one projected Codex capture, whose reset retires the cold
    accelerator children and whose drop point releases the carrier, so the
    accelerators fall to the ``quota_observations`` remainder both readers
    share, and it publishes a projected generation; ordinary version reuse
    then holds it with no further capture. ``covered`` (preservation
    control): a covered-to-covered build at an unchanged version still
    reuses, with no capture. Detects the reuse that kept 540 MB of cold
    Codex accelerators resident at double size after the successor
    generation activated."""
    import _lib_snapshot_cache as sc
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        prior = _rm_prior_publication(ns, monkeypatch, prior_leg)
        prior_codex = prior.source_bundle.sources["codex"]
        key = module._CODEX_BUDGET_PROJECTED_KEY
        assert (key in prior_codex.clock_data) == (prior_leg == "covered"), (
            "non-vacuity: the prior generation's leg")
        if prior_leg != "covered":
            assert module.codex_source_retained_bytes() > (
                _rm_codex_owner_bytes(module, "quota_observations")), (
                "non-vacuity: the cold fold filled the accelerators")
        with monkeypatch.context() as patcher:
            calls = _rm_count_projected_captures(patcher, module)
            idles = _rm_count_idle_builds(patcher)
            snap = _rm_codex_build(ns)
            first = list(calls)
            if prior_leg == "cold-idle":
                assert idles == [1], (
                    "non-vacuity: the build took the idle path", idles)
            again = _rm_codex_build(ns)
        codex = snap.source_bundle.sources["codex"]
        if prior_leg == "covered":
            assert first == [] and calls == [], (
                "a covered generation at an unchanged version was rebuilt",
                calls)
            assert codex is prior_codex
            return
        assert first == [True], (
            "the cold generation was reused under a covering Codex cut",
            first)
        assert module.codex_source_retained_bytes() == (
            _rm_codex_owner_bytes(module, "quota_observations")
            + _rm_retained_projection_bytes(module)), (
            "the cold Codex accelerators are still held",
            module.codex_source_retained_bytes())
        assert _rm_retained_codex_owners(module) == {}, (
            "the cold Codex accelerators are still held",
            _rm_retained_codex_owners(module))
        assert key in codex.clock_data, (
            "the published Codex generation is not projected")
        assert codex.clock_data.get(sc.CODEX_ACCOUNTING_PROVENANCE_KEY) == (
            module._CODEX_PROJECTED_PROVENANCE["token"]), (
            "the published Codex generation names the cold population")
        assert calls == [True], (
            "the projected generation was not reused at its version", calls)
        assert again.source_bundle.sources["codex"].clock_data.get(
            sc.CODEX_ACCOUNTING_PROVENANCE_KEY) == codex.clock_data.get(
            sc.CODEX_ACCOUNTING_PROVENANCE_KEY)
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("prior_leg", ["cold-full", "cold-idle"])
def test_a_cold_claude_generation_is_not_reused_once_a_cut_covers_claude(
        tmp_path, monkeypatch, prior_leg):
    """§5.9, §1 F1.5 (#862 FIX3b): Claude follows the Codex rule. Its
    cold-leg generation is rebuilt once under a covering cut and then
    reused at its version, and with both cold generations retired the
    charged legacy source graph is released once its last holder is gone.
    Detects the reused cold Claude state that kept the legacy graph
    charged (and resident) after the successor generation activated."""
    import gc
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        prior = _rm_prior_publication(ns, monkeypatch, prior_leg)
        assert module.legacy_source_graph_memory_stats()["holderCount"] >= 2, (
            "non-vacuity: both cold generations hold the legacy graph")
        snap = _rm_codex_build(ns)
        again = _rm_codex_build(ns)
        claude = snap.source_bundle.sources["claude"]
        assert claude is not prior.source_bundle.sources["claude"], (
            "the cold Claude generation was reused under a covering cut")
        assert again.source_bundle.sources["claude"] is claude, (
            "the covered Claude generation was not reused at its version")
        prior = None
        gc.collect()
        assert module.legacy_source_graph_memory_stats()["holderCount"] == 0, (
            "a retired cold generation still holds the legacy graph",
            dict(module.legacy_source_graph_memory_stats()))
    finally:
        cache.close()
        stats.close()


def test_a_declined_covered_codex_capture_is_replaced_once_it_projects(
        tmp_path, monkeypatch):
    """§5.9, §1 F2.3 (#862 FIX5 item 4, recheck P2): a covering cut can
    decline the projected Codex capture (a session identity missing from
    the population window, an identity without a class row), and the build
    then folds the cold capture. FIX3b marked a generation cold only when
    the cut did not cover Codex, so that cold state was reused at its
    unchanged version and its cold accelerators stayed charged for as long
    as the version held. The mark follows the installed result's
    provenance: the next build at the unchanged version, whose capture
    projects, replaces it exactly once, the cold-only charges are released
    once the cold generation's last holder is gone, and the build after
    reuses the projected generation. Detects: a cold Codex generation
    reused under a covering cut because its capture declined."""
    import gc
    import weakref
    import _lib_snapshot_cache as sc
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_decorate(cache, stats, monkeypatch, module, "ab")
        _rm_codex_drain(ns)
        real = module._capture_projected_codex_accounting
        declined: list = []

        def decline_once(*a, **k):
            if not declined:
                declined.append(1)
                return None
            return real(*a, **k)

        key = module._CODEX_BUDGET_PROJECTED_KEY
        with monkeypatch.context() as patcher:
            patcher.setattr(module, "_capture_projected_codex_accounting",
                            decline_once)
            prior = _rm_codex_build(ns)
        prior_codex = prior.source_bundle.sources["codex"]
        assert declined and key not in prior_codex.clock_data, (
            "non-vacuity: the covered capture declined to the cold fold")
        # Under a covering cut the build's drop point already released the
        # cold accelerator children, so what the reused cold generation
        # kept charged is itself: it is released once its last holder (the
        # published bundle) is gone.
        cold_ref = weakref.ref(prior_codex)
        with monkeypatch.context() as patcher:
            calls = _rm_count_projected_captures(patcher, module)
            snap = _rm_codex_build(ns)
            first = list(calls)
            again = _rm_codex_build(ns)
        codex = snap.source_bundle.sources["codex"]
        assert codex.data_version == prior_codex.data_version, (
            "non-vacuity: the Codex version is unchanged")
        assert first == [True], (
            "the declined cold generation was reused under a covering cut",
            first)
        assert key in codex.clock_data, (
            "the replacement Codex generation is not projected")
        assert calls == [True], (
            "the projected replacement was not reused on the following "
            "build", calls)
        assert again.source_bundle.sources["codex"] is codex
        prior = prior_codex = None
        gc.collect()
        assert cold_ref() is None, (
            "the replaced cold Codex generation is still held")
        assert module.codex_source_retained_bytes() == (
            _rm_codex_owner_bytes(module, "quota_observations")
            + _rm_retained_projection_bytes(module)), (
            "the cold Codex accelerators are still held",
            module.codex_source_retained_bytes())
        assert _rm_retained_codex_owners(module) == {}, (
            "the cold Codex accelerators are still held",
            _rm_retained_codex_owners(module))
        assert module.legacy_source_graph_memory_stats()["holderCount"] == 0
        assert codex.clock_data.get(sc.CODEX_ACCOUNTING_PROVENANCE_KEY) == (
            module._CODEX_PROJECTED_PROVENANCE["token"])
    finally:
        cache.close()
        stats.close()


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


@pytest.mark.parametrize("case", ["held-14s", "held-40s", "lease-lost"])
def test_a_coherent_build_folds_the_cold_codex_leg_once(
        tmp_path, monkeypatch, case):
    """§1 Amendment F1 (F1.2, F1.5; §5.11): one coherent build runs at most
    one cold Codex fold. A slow cold leg that crosses the old 10 s pin
    (``held-*``) with stable provenance runs once and publishes; a build
    whose reader lease is lost after its cold leg completed
    (``lease-lost``) keeps the covered Claude and reuses that completed
    leg, whose provenance still matches, instead of folding again. Counted
    across the whole call, discarded attempts included. Detects the retry
    that ran the legacy cold Codex build twice per tick, doubling its CPU
    and ratcheting the process RSS to 5.2 GB at double size."""
    ns, cache, stats, prior = _rm_uncovered_codex_world(tmp_path, monkeypatch)
    import _cctally_core
    import _cctally_read_model_owner as owner
    try:
        _rm_claude_entry(cache, 1)
        _rm_codex_mutate(cache, "append", 910_000)
        with monkeypatch.context() as patcher:
            advance = _rm_pin_clock(patcher)

            def inside_the_fold():
                if case != "lease-lost":
                    advance(14 if case == "held-14s" else 40)
                    return
                c = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH),
                                    timeout=10)
                try:
                    c.execute("DELETE FROM read_model_generation_leases"
                              " WHERE holder = ?", (owner.process_holder(),))
                    c.commit()
                finally:
                    c.close()

            folds = _rm_count_folds(patcher, inside_the_fold)
            snap = _rm_codex_build(ns)
        assert len(folds) == 1, ("cold Codex folds in one coherent build",
                                 len(folds))
        assert _rm_held_open() == ()
        truth = _rm_codex_truth(ns, monkeypatch)
        _rm_assert_codex_equal(snap, truth, "the cold Codex leg")
        if case == "lease-lost":
            _rm_assert_coherent(snap, prior, "a build whose lease was lost")
        else:
            _rm_assert_coherent(snap, truth, "the covered Claude")
    finally:
        cache.close()
        stats.close()


def _rm_inside_the_cut(patcher, action):
    """Run ``action()`` once per arming inside the build's first covered
    read, after its cut handle opened and before its release, as a second
    writer committing mid-build. Arm the next build by appending to the
    returned list; each entry records whether the handle was open."""
    import _cctally_read_model_query as query
    real = query.read_through
    armed: list = []
    fired: list = []

    def read_through(name, fn):
        if armed:
            armed.clear()
            fired.append(_rm_handle_open())
            action()
        return real(name, fn)

    patcher.setattr(query, "read_through", read_through)
    return armed, fired


def _rm_uncovered_releases(patcher):
    """Every uncovered-Codex release: ``None`` when it returned, the moved
    provider when it raised ``UncoveredReadMoved``."""
    import _cctally_read_model_query as query
    tui = sys.modules["_cctally_tui"]
    real = tui._tui_release_for_uncovered_codex
    seen: list = []

    def release(*a, **k):
        try:
            out = real(*a, **k)
        except query.UncoveredReadMoved as exc:
            seen.append(exc.provider)
            raise
        seen.append(None)
        return out

    patcher.setattr(tui, "_tui_release_for_uncovered_codex", release)
    return seen


def _rm_assert_codex_stamped_as_cold(snap, truth, label):
    """Codex's published values and every stamp derived from its data legs
    (its ``data_version``, its #857 quota-dependency stamp, the snapshot's
    ``data_version``) equal a cold build's over the same committed state."""
    tui = sys.modules["_cctally_tui"]
    _rm_assert_codex_equal(snap, truth, label)
    got = snap.source_bundle.sources["codex"]
    want = truth.source_bundle.sources["codex"]
    assert got.data_version == want.data_version, (
        label, got.data_version, want.data_version)
    key = tui._CODEX_QUOTA_DEPENDENCY_KEY
    assert got.clock_data.get(key) == want.clock_data.get(key), label
    assert snap.data_version == truth.data_version, (
        label, snap.data_version, truth.data_version)


def test_an_uncovered_codex_write_during_the_cut_never_discards_claude(
        tmp_path, monkeypatch):
    """§1 Amendment F1 (F1.2): the uncovered Codex read after the cut
    handle's release is bound to the store file, Codex's readiness and
    generation state and its external dependency file binding, not to
    Codex's own data counters, which may advance. A Codex commit by a
    second writer between the cut's open and the release therefore installs
    the covered Claude's new values in the same call, and Codex is published
    from, and stamped with, the post-release snapshot it was read in (its
    ``data_version``, quota-dependency stamp, the snapshot's
    ``data_version`` and the dispatch key equal a cold build's there).
    Detects the over-strict binding that discarded Claude's coherent result
    on every Codex hook write while a Codex successor generation built (over
    an hour at double size), and Codex values installed under the cut's
    older stamps."""
    ns, cache, stats, prior = _rm_uncovered_codex_world(tmp_path, monkeypatch)
    sc = sys.modules["_lib_snapshot_cache"]
    try:
        _rm_claude_entry(cache, 1)
        _rm_codex_mutate(cache, "append", 910_000)  # Codex is built cold
        with monkeypatch.context() as patcher:
            armed, fired = _rm_inside_the_cut(
                patcher, lambda: _rm_codex_mutate(cache, "append", 920_000))
            releases = _rm_uncovered_releases(patcher)
            armed.append(1)
            snap = _rm_codex_build(ns)
        assert fired == [True], ("non-vacuity: a Codex commit landed inside "
                                 "the cut handle", fired)
        assert releases and releases[0] is None, (
            "a Codex write between the cut and the release discarded the "
            "covered build", releases)
        assert _rm_held_open() == ()
        key = sc.dispatch_state()[0]
        truth = _rm_codex_truth(ns, monkeypatch)
        assert snap.daily_total_cost_usd > prior.daily_total_cost_usd, (
            "non-vacuity: the Claude write is published")
        _rm_assert_coherent(snap, truth, "the covered Claude")
        _rm_assert_codex_stamped_as_cold(snap, truth, "the uncovered Codex")
        truth_key = sc.dispatch_state()[0]
        assert key[0] == truth_key[0], ("the dispatch signature",
                                        key[0], truth_key[0])
        assert key[2] == truth_key[2], "the dispatch key's Codex dependency"
    finally:
        cache.close()
        stats.close()


def test_claude_advances_on_every_build_under_steady_codex_writes(
        tmp_path, monkeypatch):
    """§1 Amendment F1 (F1.2): under steady Codex use (a Codex hook write
    inside every build's cut handle) while Codex is uncovered, three
    consecutive builds each publish Claude's newer values, and the last
    equals the cold truth. Detects Claude held at its previous publication
    for as long as the Codex successor builds (the F3 outage returning as
    staleness)."""
    ns, cache, stats, prior = _rm_uncovered_codex_world(tmp_path, monkeypatch)
    try:
        published = [prior.daily_total_cost_usd]
        offsets = iter(range(940_000, 940_020))
        with monkeypatch.context() as patcher:
            armed, fired = _rm_inside_the_cut(
                patcher,
                lambda: _rm_codex_mutate(cache, "append", next(offsets)))
            releases = _rm_uncovered_releases(patcher)
            for k in range(3):
                _rm_claude_entry(cache, 10 + k)
                # Codex moved since the last publication, so the build
                # reads it uncovered, and moves again inside the cut.
                _rm_codex_mutate(cache, "append", next(offsets))
                armed.append(1)
                snap = _rm_codex_build(ns)
                published.append(snap.daily_total_cost_usd)
        assert fired == [True] * 3, ("non-vacuity: a Codex write inside "
                                     "each build's cut", fired)
        assert len(releases) == 3, ("non-vacuity: every build read Codex "
                                    "uncovered", releases)
        assert all(b > a for a, b in zip(published, published[1:])), (
            "Claude did not advance on every build", published, releases)
        truth = _rm_codex_truth(ns, monkeypatch)
        _rm_assert_coherent(snap, truth, "the third build's Claude")
        _rm_assert_codex_stamped_as_cold(snap, truth, "the third build's Codex")
    finally:
        cache.close()
        stats.close()


def test_an_uncovered_codex_is_reused_only_under_its_own_snapshot_key(
        tmp_path, monkeypatch):
    """§1 Amendment F1 (F1.2): a Codex state read after the release over
    data newer than the cut carries that snapshot's key, so a later build
    with unchanged inputs reuses it (no cold fold) and a build after another
    Codex commit does not. Detects newer data served under the cut's older
    key: a stamp that no later read can ever match (a cold Codex fold on
    every build, at double size 97 to 172 s each), or one a later state
    would match while its values are older."""
    ns, cache, stats, prior = _rm_uncovered_codex_world(tmp_path, monkeypatch)
    try:
        _rm_claude_entry(cache, 1)
        _rm_codex_mutate(cache, "append", 910_000)
        with monkeypatch.context() as patcher:
            armed, fired = _rm_inside_the_cut(
                patcher, lambda: _rm_codex_mutate(cache, "append", 920_000))
            armed.append(1)
            first = _rm_codex_build(ns)
            assert fired == [True], "non-vacuity: a write inside the cut"
            folds = _rm_count_folds(patcher)
            unchanged = _rm_codex_build(ns)
            assert folds == [], ("a build with unchanged inputs folded "
                                 "Codex again", len(folds))
            assert (unchanged.source_bundle.sources["codex"].data_version
                    == first.source_bundle.sources["codex"].data_version)
            _rm_codex_mutate(cache, "append", 930_000)
            changed = _rm_codex_build(ns)
            assert len(folds) == 1, ("a build after a Codex commit reused "
                                     "the older state", len(folds))
        _rm_assert_codex_stamped_as_cold(
            changed, _rm_codex_truth(ns, monkeypatch), "after the commit")
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("change", ["file-replaced", "readiness-flipped"])
def test_an_uncovered_read_whose_bound_identity_moved_is_never_installed(
        tmp_path, monkeypatch, change):
    """§1 Amendment F1 (F1.2), preservation control (passes before and
    after the binding is narrowed): between the cut's open and the
    uncovered Codex read, the store file is replaced (``file-replaced``)
    or Codex's readiness flips (``readiness-flipped``: a refill began and
    completed under another rebuild token). The release raises
    ``UncoveredReadMoved`` and the build installs nothing it read: the
    covered Claude keeps its prior publication. Detects a Codex state read
    from another file, or across a refill, installed beside the covered
    providers' cut."""
    ns, cache, stats, prior = _rm_uncovered_codex_world(tmp_path, monkeypatch)
    sc = sys.modules["_lib_snapshot_cache"]
    try:
        _rm_claude_entry(cache, 1)
        _rm_codex_mutate(cache, "append", 910_000)
        with monkeypatch.context() as patcher:
            replaced: list = []
            real_identity = sc.codex_cache_file_identity

            def file_identity(path):
                found = real_identity(path)
                if replaced and found is not None:
                    return (found[0], found[1] + 1_000_000)
                return found

            patcher.setattr(sc, "codex_cache_file_identity", file_identity)

            def change_it():
                if change == "file-replaced":
                    replaced.append(1)
                    return
                cache.execute(
                    "UPDATE accounting_provider_state SET rebuild_token ="
                    " 'flipped-' || COALESCE(rebuild_token, '')"
                    " WHERE provider = 'codex'")
                cache.commit()

            armed, fired = _rm_inside_the_cut(patcher, change_it)
            releases = _rm_uncovered_releases(patcher)
            armed.append(1)
            snap = _rm_codex_build(ns)
        assert fired == [True], "non-vacuity: the change landed in the cut"
        assert releases and releases[0] == "codex", (
            "the moved uncovered read was not rejected", releases)
        assert _rm_held_open() == ()
        _rm_assert_coherent(snap, prior, "a build whose bound identity moved")
    finally:
        cache.close()
        stats.close()


@pytest.mark.parametrize("process", ["restarted", "stopped_after_clear"])
def test_a_refilling_provider_keeps_its_freeze_or_reason_past_the_ceiling(
        tmp_path, monkeypatch, process):
    """§5.6, §1 Amendment F1 (F1.3), preservation control (passes before
    and after F1): while Codex is genuinely refilled (``rebuilding``) a
    covered Claude read past the ceiling changes nothing for Codex: with a
    compatible persisted freeze (``restarted``) the exact freeze is served,
    and with neither a live nor a persisted one (``stopped_after_clear``)
    the exact existing unavailable state and reason. Detects F1.3's cold
    build reaching a provider whose base rows are being refilled."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_claude_entry(cache, 0)
        _rm_codex_drain(ns)
        before = _rm_codex_build(ns)
        prior = before.source_bundle.sources["codex"]
        ids = [row[0] for row in cache.execute(
            "SELECT id FROM codex_session_entries ORDER BY id")]
        if process == "stopped_after_clear":
            _rm_new_process()
        _rm_codex_clear_step(cache, ids[: len(ids) // 2], start=True)
        if process == "restarted":
            _rm_codex_build(ns)  # the observing tick persists the freeze
            assert len(_rm_frozen_rows("codex")) == 1
            _rm_new_process()
        with monkeypatch.context() as patcher:
            advance = _rm_pin_clock(patcher)
            slowed = _rm_slow_first_read(patcher, advance, 61,
                                         provider="claude")
            expiries = _rm_expiries(patcher)
            snap = _rm_codex_build(ns)
        assert slowed and True in expiries, (
            "non-vacuity: the covered read held past the ceiling", expiries)
        codex = snap.source_bundle.sources["codex"]
        if process == "stopped_after_clear":
            _rm_assert_unavailable(codex)
            return
        assert codex.data_version == prior.data_version
        assert _rm_diff(_content(codex).data, _content(prior).data) is None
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


@pytest.mark.parametrize("process", ["live", "restarted"])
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


@pytest.mark.parametrize("process", ["live", "restarted"])
def test_a_failed_owner_phase_never_reads_a_refilling_provider(
        tmp_path, monkeypatch, process):
    """§5.6 (#862 F7): the owner phase fails on its own store work while
    Claude refills (the refilling writer holds the write lock, so persisting
    or loading the freeze raises). The build must still serve the in-memory
    freeze (``live``) or publish Claude unavailable (``restarted``: the
    persisted freeze cannot be loaded), and never read the refilling base
    rows. Detects: one exception in the owner phase dropping every serving
    decision, so the build runs the cold Claude paths over a half-refilled
    store."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    before = _rm_dashboard_build(ns)
    prior = before.source_bundle.sources["claude"]
    wiped = [f"t{i:03d}" for i in range(50, _RM_TARGET_SESSIONS)]
    _rm_claude_refill_step(paths, wiped[:27], start=True)
    if process == "restarted":
        _rm_dashboard_build(ns)  # persists the freeze
        _rm_new_process()

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patcher:
        patcher.setattr(owner, "persist_frozen", locked)
        patcher.setattr(owner, "load_frozen", locked)
        with _rm_cold_calls(monkeypatch) as cold:
            snap = _rm_dashboard_build(ns)
    assert cold == [], ("the refilling store was read", cold)
    claude = snap.source_bundle.sources["claude"]
    if process == "restarted":
        _rm_assert_unavailable(claude)
        assert snap.sessions == [] and snap.current_week is None
        again = _rm_dashboard_build(ns)  # the store answers again
        assert _rm_diff(_content(again.source_bundle.sources["claude"]).data,
                        _content(prior).data) is None
        return
    assert claude.data_version == prior.data_version
    for name in _RM_CLAUDE_PANELS:
        assert _rm_diff(getattr(snap, name), getattr(before, name),
                        name) is None, name


def test_tui_build_serves_the_freeze_during_a_refill(tmp_path, monkeypatch):
    """§5.6 never partial (#862 F5): plain `cctally tui` (a build with no
    envelope precompute) during a Claude wipe and refill serves its last
    coherent Claude panels and reads no refilling base row. Detects: the
    serving decision taken only for the dashboard, so the TUI renders the
    half-refilled store."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    before = _rm_tui_build(ns)
    assert before.sessions, "non-vacuity: a populated TUI publication"
    wiped = [f"t{i:03d}" for i in range(50, _RM_TARGET_SESSIONS)]
    _rm_claude_refill_step(paths, wiped[:27], start=True)
    with _rm_cold_calls(monkeypatch) as cold:
        first = _rm_tui_build(ns)
        _rm_claude_refill_step(paths, wiped[27:], start=False)
        second = _rm_tui_build(ns)
    assert cold == [], ("the TUI read the refilling store", cold)
    for snap in (first, second):
        for name in _RM_CLAUDE_PANELS:
            assert _rm_diff(getattr(snap, name), getattr(before, name),
                            name) is None, name


def test_tui_build_during_a_codex_clear_keeps_its_claude_panels(
        tmp_path, monkeypatch):
    """§5.6 (#862 F5), the Codex twin: the TUI publishes no Codex source,
    so a Codex bulk clear and refill must leave its Claude panels exactly
    as a build before the clear published them, and the TUI build reads no
    Codex base row of the refilling provider. Detects: a TUI build that
    starts reading the Codex accounting while it is being refilled."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_drain(ns)
        before = ns["_tui_build_snapshot"](now_utc=NOW, skip_sync=True,
                                           precompute_envelope=False)
        ids = [row[0] for row in cache.execute(
            "SELECT id FROM codex_session_entries ORDER BY id")]
        _rm_codex_clear_step(cache, ids[: len(ids) // 2], start=True)
        calls = []
        with monkeypatch.context() as patcher:
            for name, module in list(sys.modules.items()):
                if module is None or not (name == "cctally" or name.startswith(
                        ("_cctally", "_lib_"))):
                    continue
                for target in _RM_CODEX_COLD_AGGREGATORS:
                    found = vars(module).get(target)
                    if callable(found):
                        def spy(*a, _real=found, _name=target, **k):
                            calls.append(_name)
                            return _real(*a, **k)
                        patcher.setattr(module, target, spy)
            snap = ns["_tui_build_snapshot"](now_utc=NOW, skip_sync=True,
                                             precompute_envelope=False)
        assert calls == [], calls
        for name in _RM_CLAUDE_PANELS:
            assert _rm_diff(getattr(snap, name), getattr(before, name),
                            name) is None, name
    finally:
        cache.close()
        stats.close()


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
    composed = sys.modules["_lib_dashboard_sources"].compose_all_state(
        sources["claude"], sources["codex"])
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


def _rm_spy_keep(patcher):
    """Each ``keep_uncovered`` call's cut coverage and keep plan."""
    import _cctally_read_model_serving as serving
    seen: list = []
    real = serving.keep_uncovered

    def keep(decisions, handle, **kwargs):
        cut = getattr(handle, "cut", None)
        seen.append({"claude_covered": cut is not None
                     and cut.covers("claude"),
                     "keep": frozenset(kwargs.get("keep") or ())})
        return real(decisions, handle, **kwargs)

    patcher.setattr(serving, "keep_uncovered", keep)
    return seen


def test_failed_entry_is_never_recorded_live_on_an_uncovered_cut(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A11 (T6): a failed Claude whose build cut does not cover it
    (a successor generation bootstrapping) would be built cold and recorded
    as the live publication. Detects a failed walk's provider recorded live
    or installed, which would make the store's partial prefix the next
    keep, rebuild or straddle source."""
    ns, cache, stats, prior = _rm_uncovered_world(tmp_path, monkeypatch,
                                                  "claude")
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    try:
        live = serving._LIVE.get("claude")
        assert live is not None, "precondition: Claude was recorded live"
        installed = owner._PUBLISHED_READERS.get("claude")
        version = _rm_fail("claude", prior)
        _rm_claude_entry(cache, 1)
        with monkeypatch.context() as patcher:
            seen = _rm_spy_keep(patcher)
            installs = _rm_installs(patcher)
            snap = _rm_codex_build(ns)
        assert seen and not any(s["claude_covered"] for s in seen), (
            "non-vacuity: the build's cut did not cover Claude", seen)
        _rm_assert_not_live("claude", live, installed, installs, "uncovered")
        _rm_assert_failed(snap, "claude", version, "uncovered")
    finally:
        cache.close()
        stats.close()


def test_failed_entry_is_never_recorded_live_on_a_keep_plan_retry(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A11 (T6): a covered Claude read past the pin ceiling unwinds
    the build and its keep-plan retry keeps Codex's live publication. With
    Codex failed, neither attempt records it live or installed and the
    retry publishes it failed. Detects the retry serving (and so
    re-recording) a Codex the failed walk must not publish as current."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    try:
        _rm_claude_entry(cache, 0)
        _rm_codex_drain(ns)
        prior = _rm_codex_build(ns)
        live = serving._LIVE.get("codex")
        assert live is not None, "precondition: Codex was recorded live"
        installed = owner._PUBLISHED_READERS.get("codex")
        version = _rm_fail("codex", prior)
        with monkeypatch.context() as patcher:
            advance = _rm_pin_clock(patcher)
            slowed = _rm_slow_first_read(patcher, advance, 61,
                                         provider="claude")
            expiries = _rm_expiries(patcher)
            seen = _rm_spy_keep(patcher)
            installs = _rm_installs(patcher)
            snap = _rm_codex_build(ns)
        assert slowed and True in expiries, (
            "non-vacuity: the covered read held past the ceiling", expiries)
        assert any("codex" in s["keep"] for s in seen), (
            "non-vacuity: a keep-plan retry kept Codex", seen)
        _rm_assert_not_live("codex", live, installed, installs, "keep plan")
        _rm_assert_failed(snap, "codex", version, "keep plan")
    finally:
        cache.close()
        stats.close()


def test_failed_entry_is_never_recorded_live_on_a_rebuild_straddle(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A11 (T6): a Claude rebuild starts and completes inside one
    build, so Claude is `ready` at both ends under another token, the
    straddle a bracket serves its live publication for. A failed Claude is
    neither recorded live nor installed, and is published failed. Detects
    the straddle bracket re-deciding a provider the failed entry holds."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    import _lib_perf
    import _cctally_read_model_serving as serving
    prior = _rm_dashboard_build(ns)
    live = serving._LIVE.get("claude")
    assert live is not None, "precondition: Claude was recorded live"
    installed = owner._PUBLISHED_READERS.get("claude")
    version = _rm_fail("claude", prior)
    wiped = [f"t{i:03d}" for i in range(50, _RM_TARGET_SESSIONS)]
    tokens: list = []
    stage: list = []
    real_readiness = serving._readiness
    real_phase = _lib_perf.phase

    def readiness(conn):
        out = real_readiness(conn)
        tokens.append(out.get("claude"))
        return out

    def phase(name):
        if name == "signature" and not stage:
            stage.append(1)
            _rm_claude_refill_step(paths, wiped, start=True)
            _rm_claude_rebuild_complete()
        return real_phase(name)

    with monkeypatch.context() as patcher:
        patcher.setattr(serving, "_readiness", readiness)
        patcher.setattr(_lib_perf, "phase", phase)
        installs = _rm_installs(patcher)
        snap = _rm_dashboard_build(ns)
    assert stage and len(tokens) >= 2, ("non-vacuity", stage, tokens)
    assert tokens[0][0] == "ready" == tokens[-1][0] and (
        tokens[0][1] != tokens[-1][1]), (
        "non-vacuity: ready at both ends under another token", tokens)
    _rm_assert_not_live("claude", live, installed, installs, "straddle")
    _rm_assert_failed(snap, "claude", version, "straddle")


def _rm_failed_over_a_rebuild_freeze(tmp_path, monkeypatch, *, unavailable):
    """A Claude walk failed, then another writer starts a Claude rebuild:
    the owner phase freezes Claude for it (its live publication, or
    unavailable with none), and the failed entry must still win in the
    build, the memo and the reference guard alike."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _lib_snapshot_cache as sc
    import _cctally_read_model_serving as serving
    prior = _rm_dashboard_build(ns)
    if unavailable:
        _rm_new_process()  # no live publication, no persisted freeze
    version = _rm_fail("claude", prior)
    wiped = [f"t{i:03d}" for i in range(50, _RM_TARGET_SESSIONS)]
    _rm_claude_refill_step(paths, wiped[:27], start=True)
    seen: list = []
    real = serving.owner_phase

    def owner_phase(*a, **k):
        out = real(*a, **k)
        seen.append(out.frozen.get("claude"))
        return out

    ref, hub = ns["_SnapshotRef"](prior), _RmHub()
    with monkeypatch.context() as patcher:
        patcher.setattr(serving, "owner_phase", owner_phase)
        ns["_make_run_sync_now_locked"](
            ref=ref, hub=hub, pinned_now=_RM_NOW,
            display_tz_pref_override=None)(skip_sync=True)
    found = seen[0] if seen else None
    assert found is not None and found.kind == "rebuild", (
        "non-vacuity: the owner phase froze Claude for the rebuild", seen)
    if unavailable:
        assert found.unavailable, found
    else:
        assert not found.unavailable and "source_ingest_failed" not in [
            w.code for w in found.state.warnings], (
            "non-vacuity: the rebuild freeze diverges from the failed state")
    assert hub.published, "the refresh published nothing"
    for label, snap in (("reference", ref.get()), ("hub", hub.published[-1]),
                        ("memo", sc.dispatch_state()[1])):
        _rm_assert_failed(snap, "claude", version, label)


def test_failed_entry_wins_over_a_divergent_rebuild_freeze(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A11 (T6): the rebuild freeze would serve Claude's last live
    publication as current (`ok`). Detects the build, the memo and the
    reference guard disagreeing on which freeze serves a provider."""
    _rm_failed_over_a_rebuild_freeze(tmp_path, monkeypatch, unavailable=False)


def test_failed_entry_wins_over_an_unavailable_rebuild_freeze(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A11 (T6): with no live or persisted publication the rebuild
    freeze is unavailable (`source_ingest_contended`). Detects the retained
    failed generation lost to the rebuild's unavailable state."""
    _rm_failed_over_a_rebuild_freeze(tmp_path, monkeypatch, unavailable=True)


@pytest.mark.parametrize("exit_path", [
    "store_refusal", "adapter_failure", "stats_generation_move", "deferral",
    "crash"])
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
                real_compose = tui.compose_all_state
                real_bundle = tui._tui_build_source_bundle

                def compose(claude, codex):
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
                    return real_compose(claude, codex)

                def bundle(*a, **k):
                    out = real_bundle(*a, **k)
                    if k.get("prior_bundle") is not None and (
                            out is k["prior_bundle"]):
                        reached.append("prior")
                    return out

                patcher.setattr(tui, "compose_all_state", compose)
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


def test_guard_leaves_a_hydrating_seed_recognizably_hydrating(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A11 (T6): a frame whose provider states are the bootstrap
    placeholders (the sync-mode seed, a startup deferral) keeps them, so
    the client still renders hydration. Detects the guard turning a seed
    into a half-populated frame no longer recognized as hydrating."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    try:
        _rm_codex_drain(ns)
        prior = _rm_codex_build(ns)
        _rm_fail("codex", prior)
        seed = replace(prior, source_bundle=tui._tui_hydrating_source_bundle(),
                       hydrating=True)
        out = ns["_SnapshotRef"](prior).set(seed)
        assert tui._tui_is_hydrating_source_bundle(out.source_bundle)
        assert out.source_bundle.sources["codex"] is (
            seed.source_bundle.sources["codex"])
    finally:
        cache.close()
        stats.close()


def test_guard_keeps_a_build_s_refreshed_titles(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A11 (T6): a build serving the failed Claude re-reads its
    request-gated session titles; the reference guard must leave that
    already-retained state alone. Detects a guard that swaps the entry's
    panels back on every publication, so a renamed session shows its old
    title for as long as the failure stands."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _lib_snapshot_cache as sc
    cache_module = sys.modules["_cctally_cache"]
    titles = {"title": "title-before-1196"}
    monkeypatch.setattr(cache_module, "read_session_titles_bounded",
                        lambda ids, *a, **k: {
                            i: titles["title"] for i in ids if i == "t000"})
    sc.reset_dispatch_state()
    prior = _rm_dashboard_build(ns)
    assert any(r.title == "title-before-1196" for r in prior.sessions), (
        "non-vacuity: a request-gated title")
    version = _rm_fail("claude", prior)
    titles["title"] = "title-after-1196"
    ref, hub = ns["_SnapshotRef"](prior), _RmHub()
    ns["_make_run_sync_now_locked"](
        ref=ref, hub=hub, pinned_now=_RM_NOW,
        display_tz_pref_override=None)(skip_sync=True)
    built = sc.dispatch_state()[1]
    assert any(r.title == "title-after-1196" for r in built.sessions), (
        "non-vacuity: the build re-read the title")
    for label, snap in (("reference", ref.get()), ("hub", hub.published[-1])):
        _rm_assert_failed(snap, "claude", version, label)
        assert [r.title for r in snap.sessions] == [
            r.title for r in built.sessions], (label, "the title was lost")


def test_guard_carries_the_standing_sync_error(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A13 (T6): while a failure stands, every frame carries its sync
    error and the last successful `last_sync_at`, unless the frame records
    an error of its own. Detects a later clean-looking frame (a contended
    or deferred tick) answered and shown as a success."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_drain(ns)
        prior = _rm_codex_build(ns)
        assert prior.last_sync_at is not None, "precondition: a sync stamp"
        _rm_fail("codex", prior, error="sync-codex-cache: 1196")
        later = prior.last_sync_at + 300.0
        ref = ns["_SnapshotRef"](prior)
        clean = ref.set(replace(prior, last_sync_error=None,
                                last_sync_at=later))
        assert clean.last_sync_error == "sync-codex-cache: 1196"
        assert clean.last_sync_at == prior.last_sync_at
        own = ref.set_final(replace(prior, last_sync_error="stats-open: x",
                                    last_sync_at=later))
        assert own.last_sync_error == "stats-open: x"
        assert own.last_sync_at == prior.last_sync_at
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


def test_a_provisional_build_records_no_live_publication(
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 A10 (T6): an A2 progress build (provisional) publishes the
    walk's partial store but must never become the live publication a later
    keep, rebuild or straddle serves. Detects a progress frame recorded
    live or installed; the next ordinary build records it (control)."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    prior = _rm_dashboard_build(ns)
    live = serving._LIVE.get("claude")
    installed = owner._PUBLISHED_READERS.get("claude")
    assert live is not None, "precondition: Claude was recorded live"
    _rm_hook_commit(paths, 0)
    with monkeypatch.context() as patcher:
        installs = _rm_installs(patcher)
        token = serving.PROVISIONAL.set(True)
        try:
            provisional = _rm_dashboard_build(ns)
        finally:
            serving.PROVISIONAL.reset(token)
        assert provisional.daily_total_cost_usd > prior.daily_total_cost_usd, (
            "non-vacuity: the provisional build published the commit")
        _rm_assert_not_live("claude", live, installed, installs,
                            "provisional")
        _rm_dashboard_build(ns)
        assert "claude" in installs and serving._LIVE.get("claude") is not (
            live), "control: an ordinary build records its publication"


@pytest.mark.parametrize("freeze", ["failed", "rebuild"])
def test_the_idle_branch_does_not_clock_a_frozen_provider(
        tmp_path, monkeypatch, rm_failed_record, freeze):
    """#1196 A6 (T6): a Codex served in place (``failed``: a failed walk's
    retained generation; ``rebuild``: a bulk clear's freeze) is never
    re-clocked, on full and idle builds alike, so its projected budget
    never reads the rolling spend of a store its publication does not
    describe. The control: a healthy idle tick clocks Codex and reads that
    spend. Detects the idle fast branch reclocking a frozen provider (its
    result is discarded by `finish`, but the rolling read still runs)."""
    ns, cache, stats, module = _rm_codex_world(tmp_path, monkeypatch)
    import _cctally_core
    tui = sys.modules["_cctally_tui"]
    try:
        _cctally_core.CONFIG_PATH.write_text(_rm_json.dumps({"budget": {
            "codex": {"amount_usd": 10.0, "period": "calendar-month",
                      "alert_thresholds": [80, 100]}}}) + "\n")
        _rm_claude_entry(cache, 0)
        _rm_codex_drain(ns)

        def build(minutes):
            return ns["_tui_build_snapshot"](
                now_utc=NOW + dt.timedelta(minutes=minutes), skip_sync=True,
                precompute_envelope=True)

        base = build(0)
        with monkeypatch.context() as patcher:
            idles = _rm_count_idle_builds(patcher)
            recent = _rm_fault(patcher, module, "_codex_recent_24h_usd", None)
            codex_clocks = _rm_fault(patcher, tui,
                                     "refresh_codex_source_clock", None)
            claude_clocks = _rm_fault(patcher, tui,
                                      "_refresh_claude_source_clock", None)
            build(2)
            assert idles == [1] and codex_clocks["calls"] >= 1 and (
                recent["calls"] >= 1), (
                "control: a healthy idle tick reclocks Codex",
                idles, codex_clocks, recent)
            if freeze == "failed":
                version = _rm_fail("codex", base)
            else:
                ids = [row[0] for row in cache.execute(
                    "SELECT id FROM codex_session_entries ORDER BY id")]
                _rm_codex_clear_step(cache, ids[: len(ids) // 2], start=True)
            before = (codex_clocks["calls"], recent["calls"],
                      claude_clocks["calls"])
            first = build(4)    # the decisions' identity moved: a full build
            again = build(6)    # unchanged key: idle
            assert idles == [1, 1], ("non-vacuity: the tick idled", idles)
            assert (codex_clocks["calls"], recent["calls"]) == before[:2], (
                "a frozen Codex was reclocked", codex_clocks, recent)
            if freeze == "rebuild":
                assert claude_clocks["calls"] > before[2], (
                    "non-vacuity: the idle fast branch ran (it clocked the "
                    "unfrozen Claude)")
        for snap in (first, again):
            if freeze == "failed":
                _rm_assert_failed(snap, "codex", version, "frozen idle")
            else:
                assert snap.source_bundle.sources["codex"].data_version == (
                    base.source_bundle.sources["codex"].data_version)
    finally:
        cache.close()
        stats.close()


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


def _rm_assert_rebuilding_answer(label, status, headers, raw):
    import json as _json
    assert status == 503, (label, status, raw[:300])
    assert headers.get("retry-after") == "1", (label, headers)
    body = _json.loads(raw)
    assert body.get("code") == "source_ingest_contended", (label, body)


def test_claude_request_routes_answer_unavailable_while_claude_refills(
        tmp_path, monkeypatch):
    """§5.6, R4 (#862 review Q1 (a), F14): while Claude is `rebuilding`,
    every request route that reads Claude accounting from the store
    (session, block and project detail, the source-detail family, share
    render and compose with a period override, the diagnosis) answers the
    existing source-availability reason with a retryable 503 instead of
    reading the partial refill, and the published `data_version` keeps the
    frozen Claude legs, so an open detail modal neither refetches into the
    refill nor is driven to not-found. Detects: a detail 404 or a partial
    detail body during a refill, and a top-level stamp that moves with the
    refill's deletions."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    before = _rm_dashboard_build(ns)
    victim = before.sessions[-1].session_id
    wiped = [f"t{i:03d}" for i in range(0, _RM_TARGET_SESSIONS)]
    _rm_claude_refill_step(paths, wiped, start=True)
    during = _rm_dashboard_build(ns)
    assert during.data_version == before.data_version, (
        before.data_version, during.data_version)
    assert any(r.session_id == victim for r in during.sessions)
    for label, method, path, payload in _rm_rebuilding_requests(
            "claude", before):
        status, headers, raw = _rm_request(ns, monkeypatch, during, method,
                                           path, payload)
        _rm_assert_rebuilding_answer(label, status, headers, raw)
    # The live provider still answers: a Codex route is not refused.
    status, _h, _raw = _rm_request(
        ns, monkeypatch, during, "GET",
        "/api/source/codex/session/unknown-key")
    assert status == 404, status


def test_codex_request_routes_answer_unavailable_while_codex_refills(
        tmp_path, monkeypatch):
    """§5.6, R4 (#862 review Q1 (a)): the Codex twin — while Codex is
    `rebuilding`, its source-detail routes, its cycle detail, its past-period
    share render and compose and its diagnosis answer the existing
    source-availability reason with a retryable 503. Detects: a Codex
    detail or historical share read from a half-cleared store."""
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)
    try:
        _rm_codex_drain(ns)
        before = ns["_tui_build_snapshot"](now_utc=NOW, skip_sync=True,
                                           precompute_envelope=True)
        requests = _rm_rebuilding_requests("codex", before)
        ids = [row[0] for row in cache.execute(
            "SELECT id FROM codex_session_entries ORDER BY id")]
        _rm_codex_clear_step(cache, ids[: len(ids) // 2], start=True)
        during = ns["_tui_build_snapshot"](now_utc=NOW, skip_sync=True,
                                           precompute_envelope=True)
        for label, method, path, payload in requests:
            status, headers, raw = _rm_request(ns, monkeypatch, during,
                                               method, path, payload)
            _rm_assert_rebuilding_answer(label, status, headers, raw)
    finally:
        cache.close()
        stats.close()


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


def _rm_published_world(provider, tmp_path, monkeypatch):
    """``provider``'s warm world and its published frame, with the closer
    of whatever it opened."""
    if provider == "claude":
        ns, _paths = _rm_warm_world(tmp_path, monkeypatch, 6)
        return ns, _rm_dashboard_build(ns), lambda: None
    ns, cache, stats, _module = _rm_codex_world(tmp_path, monkeypatch)

    def close():
        cache.close()
        stats.close()
    try:
        _rm_codex_drain(ns)
        snap = ns["_tui_build_snapshot"](now_utc=NOW, skip_sync=True,
                                         precompute_envelope=True)
    except BaseException:
        close()
        raise
    return ns, snap, close


def _rm_record_store_reads(ns, monkeypatch, handler_name):
    """Record a request's store reads: every query session it opens, the
    rebuilding read and its route handler's call."""
    import _cctally_read_model_serving as serving
    import _cctally_store_access
    reads = []
    real_session = _cctally_store_access.QueryService.session

    def session(*args, **kwargs):
        reads.append(("session", args[:1]))
        return real_session(*args, **kwargs)
    monkeypatch.setattr(_cctally_store_access.QueryService, "session",
                        staticmethod(session))
    real_rebuilding = serving.rebuilding_providers

    def rebuilding(*args, **kwargs):
        reads.append(("rebuilding", ()))
        return real_rebuilding(*args, **kwargs)
    monkeypatch.setattr(serving, "rebuilding_providers", rebuilding)
    cls = ns["DashboardHTTPHandler"]
    real_handler = getattr(cls, handler_name)

    def handler(self, *args, **kwargs):
        reads.append(("handler", (handler_name,)))
        return real_handler(self, *args, **kwargs)
    monkeypatch.setattr(cls, handler_name, handler)
    return reads


def _rm_assert_failed_refusal(label, status, headers, raw):
    import json as _json
    assert status == 503, (label, status, raw[:300])
    assert headers.get("retry-after") == "1", (label, headers)
    assert _json.loads(raw) == {"code": "source_ingest_failed",
                                "error": "Source ingest failed."}, (
        label, raw[:300])


@pytest.mark.parametrize("provider, label, handler_name", (
    ("claude", "session", "_handle_get_session_detail"),
    ("codex", "source-session", "_handle_get_source_detail")),
    ids=("claude-session-detail", "codex-source-detail"))
def test_a_failed_provider_s_detail_route_answers_the_failed_refusal(
        tmp_path, monkeypatch, rm_failed_record, provider, label,
        handler_name):
    """#1196 §6.8 (A12). Detects a failed provider's live accounting served
    through a detail route: while a refresh walk's failure holds the
    provider at its prior generation, a detail of it read the store the
    failed walk left (its committed prefix), so the modal disagreed with
    the retained panel. The route answers the retryable 503 with the failed
    reason and reads nothing — no query session, no rebuilding read, no
    handler — and reads normally once the walk validates."""
    ns, snap, close = _rm_published_world(provider, tmp_path, monkeypatch)
    try:
        [(_label, method, path, payload)] = [
            r for r in _rm_rebuilding_requests(provider, snap)
            if r[0] == label]
        _rm_fail(provider, snap)
        reads = _rm_record_store_reads(ns, monkeypatch, handler_name)
        status, headers, raw = _rm_request(ns, monkeypatch, snap, method,
                                           path, payload)
        _rm_assert_failed_refusal(label, status, headers, raw)
        assert reads == [], f"{label}: a refused request read {reads}"

        import _cctally_read_model_serving as serving
        serving.note_walk_validated(provider)
        status, _headers, raw = _rm_request(ns, monkeypatch, snap, method,
                                            path, payload)
        assert status == 200, (label, status, raw[:300])
        assert ("handler", (handler_name,)) in reads, (
            "non-vacuity: the recorder sees the route's reads", reads)
    finally:
        close()


def test_a_failed_provider_s_share_period_override_answers_the_failed_refusal(  # noqa: E501
        tmp_path, monkeypatch, rm_failed_record):
    """#1196 §6.8 (A12). Detects a failed provider's live accounting served
    through a share: a share render or compose with a period override
    re-reads the provider's accounting from the store the failed walk left.
    Both answer the retryable 503 with the failed reason while the failure
    stands and render once the walk validates; a current-period share,
    which renders the published (retained) snapshot, still renders."""
    ns, snap, close = _rm_published_world("claude", tmp_path, monkeypatch)
    try:
        overrides = [r for r in _rm_rebuilding_requests("claude", snap)
                     if r[0].startswith("share-")]
        assert {r[0] for r in overrides} == {"share-render-period",
                                             "share-compose-period"}
        current = ("share-render-current", "POST", "/api/share/render",
                   {"panel": "daily", "template_id": "daily-recap",
                    "options": dict(_RM_SHARE_OPTIONS), "source": "claude"})
        _rm_fail("claude", snap)
        for label, method, path, payload in overrides:
            status, headers, raw = _rm_request(ns, monkeypatch, snap, method,
                                               path, payload)
            _rm_assert_failed_refusal(label, status, headers, raw)
        status, _h, raw = _rm_request(ns, monkeypatch, snap, *current[1:])
        assert status == 200, (current[0], status, raw[:300])

        import _cctally_read_model_serving as serving
        serving.note_walk_validated("claude")
        for label, method, path, payload in overrides:
            status, _h, raw = _rm_request(ns, monkeypatch, snap, method,
                                          path, payload)
            assert status == 200, (label, status, raw[:300])
    finally:
        close()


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


@pytest.mark.parametrize("path", [
    "keyed_quota_projection", "provider_exception", "keyless",
    "post_validation", "throttled_partial"])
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
                real_compose = tui.compose_all_state

                def compose(claude, codex):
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
                    return real_compose(claude, codex)

                patcher.setattr(tui, "compose_all_state", compose)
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


def test_888_a_naturally_throttled_metadata_partial_is_never_the_live_publication(
        tmp_path, monkeypatch, rm_failed_record):
    """#888 S2 §5.2 (L2, natural variant): the real planner, with no
    retention stub, throttles a settled metadata-incomplete Codex partial
    (an undecodable thread cwd beside the settled cycle-unavailable hero);
    the build that serves it from the prior generation must neither install
    nor release its reader lease, while Claude still installs, and a ledger
    move rebuilds and installs Codex again. Detects a naturally retained
    partial recorded as the live publication."""
    ns, cache, stats, _prior, _live, _installed = _888_world(
        tmp_path, monkeypatch, moves=False)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    tui = sys.modules["_cctally_tui"]
    try:
        key = cache.execute(
            "SELECT conversation_key FROM codex_conversation_threads"
            " WHERE cwd IS NOT NULL AND cwd != ''"
            " ORDER BY conversation_key LIMIT 1").fetchone()[0]
        cache.execute(
            "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT)"
            " WHERE conversation_key = ?", (b"/synthetic/\xffproject", key))
        cache.commit()
        _rm_codex_build(ns)  # the ledger moved: a forced rebuild
        armed = _rm_codex_build(ns)  # the planner's first admission arms
        codex = armed.source_bundle.sources["codex"]
        assert {w.code for w in codex.warnings} == {
            "codex_metadata_incomplete", "codex_cycle_unavailable"}, (
            "precondition: the settled metadata-incomplete partial",
            codex.warnings)
        entry = tui._PARTIAL_RETRY_STATE.get("codex")
        assert entry is not None and entry.cause == "metadata_incomplete", (
            "precondition: the real planner armed the partial", entry)
        live = {p: serving._LIVE.get(p) for p in ("claude", "codex")}
        installed = {p: owner._PUBLISHED_READERS.get(p)
                     for p in ("claude", "codex")}
        assert all(live.values()), live
        captures = {"n": 0}
        with monkeypatch.context() as patcher:
            seen = _888_finish_spy(patcher)
            real_can_idle = tui._tui_source_bundle_can_idle
            once = {"left": 1}

            def refuse_once(*args, **kwargs):
                if once["left"]:
                    once["left"] -= 1
                    return False
                return real_can_idle(*args, **kwargs)

            real_capture = tui.capture_codex_source_state

            def counted(*args, **kwargs):
                captures["n"] += 1
                return real_capture(*args, **kwargs)

            patcher.setattr(tui, "_tui_source_bundle_can_idle", refuse_once)
            patcher.setattr(tui, "capture_codex_source_state", counted)
            installs = _rm_installs(patcher)
            snap = _rm_codex_build(ns)
        assert once["left"] == 0, "precondition: the bounded adapter ran"
        assert captures["n"] == 0, (
            "precondition: the planner retained Codex", captures)
        _888_assert_final(seen, "natural")
        assert snap.source_bundle.sources["codex"].data_version == (
            codex.data_version)
        _rm_assert_not_live("codex", live["codex"], installed["codex"],
                            installs, "natural")
        assert "claude" in installs, (
            "the healthy peer did not install", installs)
        cache.execute(
            "UPDATE codex_session_entries SET output_tokens = output_tokens + 1"
            " WHERE id = (SELECT MAX(id) FROM codex_session_entries)")
        cache.commit()
        _888_assert_recovers(ns, live, armed, ["codex"], "natural",
                             advanced=False)
    finally:
        cache.close()
        stats.close()


def test_888_a_failed_idle_adapter_never_records_the_kept_bundle_live(
        tmp_path, monkeypatch, rm_failed_record):
    """#888 S2 §5.2 (L2, idle retention): an unchanged tick whose idle gate
    refuses runs the bounded adapter, and the adapter fails, so the tick
    keeps the prior bundle. Detects `finish` recording the kept generation
    as a new live publication (moving its reader lease) although the tick
    validated nothing."""
    ns, cache, stats, prior, _live, _installed = _888_world(
        tmp_path, monkeypatch)
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    tui = sys.modules["_cctally_tui"]
    try:
        advanced = _rm_codex_build(ns)
        live = {p: serving._LIVE.get(p) for p in ("claude", "codex")}
        installed = {p: owner._PUBLISHED_READERS.get(p)
                     for p in ("claude", "codex")}
        assert live["claude"].state.data_version == (
            advanced.source_bundle.sources["claude"].data_version), (
            "precondition: the advanced build installed")
        with monkeypatch.context() as patcher:
            seen = _888_finish_spy(patcher)
            idles = _rm_count_idle_builds(patcher)
            real_can_idle = tui._tui_source_bundle_can_idle
            once = {"left": 1}

            def refuse_once(*args, **kwargs):
                if once["left"]:
                    once["left"] -= 1
                    return False
                return real_can_idle(*args, **kwargs)

            patcher.setattr(tui, "_tui_source_bundle_can_idle", refuse_once)
            fault = _rm_fault(patcher, tui, "_tui_build_source_bundle",
                              RuntimeError("888 idle adapter"))
            installs = _rm_installs(patcher)
            snap = _rm_codex_build(ns)
        assert idles == [1] and once["left"] == 0, (
            "precondition: the idle gate refused once", idles)
        assert fault["calls"] == 1, "precondition: the adapter ran and failed"
        _888_assert_final(seen, "idle")
        for provider in ("claude", "codex"):
            assert snap.source_bundle.sources[provider].data_version == (
                advanced.source_bundle.sources[provider].data_version)
            _rm_assert_not_live(provider, live[provider], installed[provider],
                                installs, "idle")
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


def test_a_failed_startup_publication_keeps_the_first_refresh_on_time(
        tmp_path, monkeypatch):
    """#862 R3-E R8 (§1 F3.10, Q12): an error from the startup
    publication's own publishing step escaped ``_startup_publication``
    and the locked publisher before the first refresh, with the one-shot
    flag already spent, so the first refresh slipped by one sync interval.
    With the startup publication's ``_tui_publish_final`` failing, the
    locked publisher returns normally, nothing of the failed publication is
    held or published, and the first refresh ingests and publishes its
    frame in the same call. Detects: a startup publication error that
    escapes, delays the refresh or leaves its frame served."""
    ns, _paths = _rm_complete_unarmed_world(tmp_path, monkeypatch)
    tui = sys.modules["_cctally_tui"]
    real = tui._tui_publish_final
    failed: list = []
    events: list = []

    def publish_final(tick, hub, snap, *args, **kwargs):
        if not failed and not any(e[0] == "sync_cache" for e in events):
            failed.append(snap)
            raise RuntimeError("synthetic startup publication failure")
        return real(tick, hub, snap, *args, **kwargs)

    monkeypatch.setattr(tui, "_tui_publish_final", publish_final)
    ref = _rm_startup_tick(ns, monkeypatch, events=events)
    assert failed, "non-vacuity: the startup publication failed"
    names = [event[0] for event in events]
    assert "sync_cache" in names, (
        "the first refresh did not run in the same tick", names)
    first_sync = names.index("sync_cache")
    assert "publish" not in names[:first_sync], (
        "the failed startup publication published", names)
    held = events[first_sync][1]
    assert held is not failed[0], (
        "the failed startup publication's frame stayed held")
    publishes = [event[1] for event in events[first_sync:]
                 if event[0] == "publish"]
    assert publishes and publishes[-1] is ref.get(), names
    assert not publishes[-1].hydrating, "the refresh published its frame"


@pytest.mark.parametrize("process", ["restarted", "stopped_after_clear"])
def test_a_restart_during_a_refill_publishes_its_freeze_or_reason_first(
        tmp_path, monkeypatch, process):
    """#862 §1 F3.10 (Q12), §5.6: a dashboard restarted while Claude's base
    rows are being refilled publishes first, before its refresh ingests or
    projects: the token-compatible persisted freeze when the earlier
    process observed the refill (``restarted``), and Claude unavailable
    with the existing reason ``source_ingest_contended`` when it stopped
    after the clear without observing it (``stopped_after_clear``), never
    the partial refill. Detects: a restart whose first publication waits
    for the refresh, or one that publishes the refilling rows."""
    ns, paths = _rm_warm_world(tmp_path, monkeypatch, 6)
    before = _rm_dashboard_build(ns)
    wiped = [f"t{i:03d}" for i in range(50, _RM_TARGET_SESSIONS)]
    if process == "stopped_after_clear":
        _rm_restart_owner(monkeypatch)
    _rm_claude_refill_step(paths, wiped[:27], start=True)
    if process == "restarted":
        _rm_dashboard_build(ns)  # the observing tick persists the freeze
        assert len(_rm_frozen_rows("claude")) == 1
        _rm_restart_owner(monkeypatch)
    events = []
    _rm_startup_tick(ns, monkeypatch, events=events)
    first = _rm_first_populated(events)
    before_events = [event[0] for event in events[:first]]
    assert not {"sync_cache", "sync_codex_cache", "run_projector"} & set(
        before_events), ("the first publication waited", before_events)
    snap = events[first][1]
    claude = snap.source_bundle.sources["claude"]
    if process == "stopped_after_clear":
        _rm_assert_unavailable(claude)
        assert snap.sessions == [] and snap.current_week is None
        return
    assert claude.data_version == before.source_bundle.sources[
        "claude"].data_version
    for name in _RM_CLAUDE_PANELS:
        assert _rm_diff(getattr(snap, name), getattr(before, name),
                        name) is None, name


