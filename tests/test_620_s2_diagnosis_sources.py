"""#620 S2 — the diagnosis source adapter.

Read-only opens, the generation version vector and its retry predicate, the
per-class fact loaders, the Codex pool-compatible join, and the pricing and
account-scoping rules the whole diagnosis rests on.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import os
import sqlite3
import sys

import pytest

import _cctally_core
import _lib_diagnosis as kernel
from conftest import load_script, redirect_paths


UTC = dt.timezone.utc
WINDOW_START = dt.datetime(2026, 8, 10, tzinfo=UTC)
WINDOW_END = dt.datetime(2026, 8, 17, tzinfo=UTC)

SPARK_MODEL = "gpt-5.3-codex-spark"
STANDARD_MODEL = "gpt-5.3-codex"

def _sources():
    """Load the adapter against the freshly-built `cctally` namespace.

    `load_script()` drops every cached `_cctally_*` sibling, so the adapter
    must be re-imported after it or its `sys.modules["cctally"]` accessor
    resolves to a stale module.
    """
    module = sys.modules.get("_cctally_diagnosis_sources")
    if module is None:
        module = importlib.import_module("_cctally_diagnosis_sources")
    return module


def _scope(source="claude", account_key=None, speed=None,
           start=WINDOW_START, end=WINDOW_END):
    return _sources().DiagnosisScope(
        source=source, account_key=account_key,
        window_start=start, window_end=end,
        effective_speed=speed, display_tz="UTC",
    )


def _file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- store seeding ------------------------------------------------------

def _seed_claude(ns, *, models=(("claude-opus-4-20250514", 30),
                                ("claude-haiku-4-20250514", 30)),
                 projects=("/repo/alpha", "/repo/beta"),
                 sessions=("sess-a", "sess-b"),
                 account_key="unattributed", interval_minutes=1):
    """Seed cache.db with priced Claude accounting rows.

    Rows are written through the real opener so the column set is the
    production one; the diagnosis then reads them through its own read-only
    connection.
    """
    conn = ns["open_cache_db"]()
    try:
        moment = WINDOW_START + dt.timedelta(hours=1)
        index = 0
        for model, count in models:
            for _ in range(count):
                project = projects[index % len(projects)]
                session = sessions[index % len(sessions)]
                path = f"/tmp/projects/{session}.jsonl"
                conn.execute(
                    "INSERT OR IGNORE INTO session_files "
                    "(path, size_bytes, mtime_ns, last_byte_offset, "
                    " last_ingested_at, session_id, project_path) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (path, 0, 0, 0, "2026-08-10T00:00:00Z", session, project),
                )
                conn.execute(
                    "INSERT INTO session_entries "
                    "(source_path, line_offset, timestamp_utc, model, "
                    " input_tokens, output_tokens, cache_create_tokens, "
                    " cache_read_tokens, cache_create_1h_tokens, account_key) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (path, index,
                     (moment + dt.timedelta(minutes=interval_minutes * index)
                      ).isoformat(),
                     model, 1000, 500, 200, 100, 100, account_key),
                )
                index += 1
        conn.commit()
    finally:
        conn.close()


def _seed_claude_blocks(ns, *, account_key="unattributed"):
    conn = ns["open_db"]()
    try:
        start = WINDOW_START
        for offset in range(4):
            block_start = start + dt.timedelta(hours=5 * offset)
            conn.execute(
                "INSERT OR IGNORE INTO five_hour_blocks "
                "(five_hour_window_key, five_hour_resets_at, block_start_at, "
                " first_observed_at_utc, last_observed_at_utc, "
                " final_five_hour_percent, created_at_utc, last_updated_at_utc, "
                " account_key) VALUES (?,?,?,?,?,?,?,?,?)",
                (int(block_start.timestamp()),
                 (block_start + dt.timedelta(hours=5)).isoformat(),
                 block_start.isoformat(), block_start.isoformat(),
                 block_start.isoformat(), 10.0,
                 block_start.isoformat(), block_start.isoformat(),
                 account_key),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_codex(ns, *, rows, account_key="unattributed"):
    """`rows` is a sequence of `(model, minutes_from_start, root_key)`."""
    conn = ns["open_cache_db"]()
    try:
        for index, (model, minutes, root_key) in enumerate(rows):
            path = f"/tmp/codex/{root_key}-{index // 10}.jsonl"
            conversation = f"v1.{root_key}.{index // 10}"
            conn.execute(
                "INSERT OR IGNORE INTO codex_session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, source_root_key) VALUES (?,?,?,?,?,?)",
                (path, 0, 0, 0, "2026-08-10T00:00:00Z", root_key),
            )
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, model, session_id, "
                " input_tokens, cached_input_tokens, output_tokens, "
                " reasoning_output_tokens, total_tokens, source_root_key, "
                " conversation_key, account_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, index,
                 (WINDOW_START + dt.timedelta(minutes=minutes)).isoformat(),
                 model, f"sess-{index // 10}", 1000, 100, 500, 100, 1500,
                 root_key, conversation, account_key),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_codex_windows(ns, *, windows, account_key="unattributed"):
    """`windows` is `(root_key, limit_name, start_minutes, end_minutes)`."""
    conn = ns["open_db"]()
    try:
        for index, (root_key, limit_name, start_m, end_m) in enumerate(windows):
            start_at = WINDOW_START + dt.timedelta(minutes=start_m)
            end_at = WINDOW_START + dt.timedelta(minutes=end_m)
            conn.execute(
                "INSERT INTO quota_window_blocks "
                "(source, source_root_key, logical_limit_key, observed_slot, "
                " window_minutes, limit_name, resets_at_utc, "
                " nominal_start_at_utc, first_observed_at_utc, "
                " last_observed_at_utc, first_percent, current_percent, "
                " last_source_path, last_line_offset, generation, account_key) "
                "VALUES ('codex',?,?,?,300,?,?,?,?,?,0.0,1.0,'',0,'g',?)",
                (root_key, f'{{"limitId":"w{index}"}}', str(index),
                 limit_name, end_at.isoformat(), start_at.isoformat(),
                 start_at.isoformat(), end_at.isoformat(), account_key),
            )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def claude_store(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns)
    _seed_claude_blocks(ns)
    return ns


@pytest.fixture
def codex_store(tmp_path, monkeypatch):
    """Two overlapping windows on one root: one Spark, one standard.

    The entries interleave in time, so a join that matched on account and
    time alone would let each window claim the other's spend.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    rows = []
    for index in range(30):
        rows.append((STANDARD_MODEL, 10 + index, "root-a"))
    for index in range(30):
        rows.append((SPARK_MODEL, 10 + index, "root-a"))
    # One standard entry outside every window: a coverage gap, in no pool.
    rows.append((STANDARD_MODEL, 5000, "root-a"))
    _seed_codex(ns, rows=rows)
    _seed_codex_windows(ns, windows=[
        ("root-a", "codex_standard", 0, 300),
        ("root-a", SPARK_MODEL, 0, 300),
    ])
    return ns


def _plan(scope):
    """The policy plan the CLI always resolves: transcripts are visible.

    #620 S3 makes the plan part of the generation identity, so a caller that
    hashes a vector states which plan produced it.
    """
    return kernel.resolve_policy_plan(scope.source, transcripts_visible=True)


def _bundle(ns, scope):
    bundle = _sources().StoreBundle(scope, _plan(scope))
    _sources()._establish(scope, bundle)
    return bundle


# --- the read-only open path -------------------------------------------

def test_read_only_open_performs_no_schema_work(claude_store, tmp_path):
    """The ordinary opener migrates, imports, repairs and replays. None of
    that may happen on a read path, or component-local consistency is a lie."""
    path = _cctally_core.CACHE_DB_PATH
    before = _file_digest(path)
    conn = _sources().open_read_only("cache")
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    assert _file_digest(path) == before


def test_a_read_only_connection_cannot_write(claude_store):
    conn = _sources().open_read_only("cache")
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE diagnosis_probe (x INTEGER)")
    finally:
        conn.close()


def _corrupt_store_file(path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            os.unlink(f"{path}{suffix}")
        except FileNotFoundError:
            pass
    with open(path, "wb") as handle:
        handle.write(b"not a database " * 512)


@pytest.mark.parametrize("kind", ["cache"])
def test_a_corrupt_store_is_refused_and_its_readers_see_what_base_raised(
        claude_store, monkeypatch, kind):
    """Accuracy (#787 / #861, spec 5.8: where today's path raised on
    `corrupt`, the caller keeps its exception path). Base opened the store
    lazily, so a corrupt file raised `sqlite3.DatabaseError` at each reader's
    first statement and only that reader's facts were withheld. The query
    session still refuses the store at admission and no connection to it
    stays open, but the bundle must not turn that refusal into a whole-
    provider establishment failure: each statement raises base's exception,
    SQLite's own type and text."""
    sources = _sources()
    path = sources._store_path(kind)
    _corrupt_store_file(path)
    connects = []
    real_connect = sqlite3.connect

    def counting_connect(database, *args, **kwargs):
        connects.append(str(database))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    scope = _scope()
    bundle = sources.StoreBundle(scope, _plan(scope))
    try:
        conn = bundle.connection(kind)
        assert not isinstance(conn, sqlite3.Connection)
        for _ in range(2):
            with pytest.raises(sqlite3.DatabaseError) as raised:
                conn.execute("SELECT 1")
            assert type(raised.value) is sqlite3.DatabaseError
            assert str(raised.value) == "file is not a database"
    finally:
        bundle.close()
    if kind == "stats":
        # The header check refuses before any connection exists.
        assert not [c for c in connects if str(path) in c], connects


# --- generation ---------------------------------------------------------

def test_generation_id_changes_when_the_scope_changes(claude_store):
    scope = _scope()
    plan = _plan(scope)
    vector = _sources().establish_generation(scope, plan)
    other = _scope(account_key="acct-1")
    assert vector.generation_id(scope, plan) != vector.generation_id(other, plan)


# --- Claude facts -------------------------------------------------------

def test_claude_cost_fold_includes_cache_create_1h_tokens(claude_store):
    """A fold missing this silently under-prices and no golden moves."""
    ns = claude_store
    scope = _scope()
    bundle = _bundle(ns, scope)
    try:
        facts = _sources().load_class_facts(
            bundle, scope, kernel.CONTRIBUTOR_REGISTRY[0]
        )
    finally:
        bundle.close()

    expected = 0.0
    for model, count in (("claude-opus-4-20250514", 30),
                         ("claude-haiku-4-20250514", 30)):
        usage = ns["claude_usage_dict"](
            input_tokens=1000, output_tokens=500,
            cache_creation_tokens=200, cache_read_tokens=100,
            cache_1h_tokens=100, speed=None,
        )
        expected += count * ns["_calculate_entry_cost"](
            model, usage, mode="auto", cost_usd=None,
            request_at=None,
        )
    assert facts.total_priced_usd == pytest.approx(expected)
    assert expected > 0.0


def test_session_cost_is_repriced_and_never_read_from_a_stored_column(
        claude_store):
    """`conversation_sessions.cost_usd` is a filter column that may be stale
    and is not display authority.

    Poison it, then assert the session class reports the LIVE price. A grep
    for the table name would pass over an adapter that read a stale cost
    column under any other name, and would keep passing if the column were
    reached through a view or a join alias.
    """
    ns = claude_store
    conn = ns["open_cache_db"]()
    try:
        rows = conn.execute(
            "SELECT DISTINCT session_id, project_path FROM session_files "
            "WHERE session_id IS NOT NULL"
        ).fetchall()
        assert rows
        for session_id, project_path in rows:
            conn.execute(
                "INSERT OR REPLACE INTO conversation_sessions "
                "(session_id, project_label, cost_usd) VALUES (?,?,?)",
                (session_id, project_path, 999999.0),
            )
        conn.commit()
        # The poison must actually be there to be misread, or an adapter that
        # read the column would still pass this over an empty table.
        poisoned = conn.execute(
            "SELECT MAX(cost_usd) FROM conversation_sessions"
        ).fetchone()[0]
    finally:
        conn.close()
    assert poisoned == 999999.0

    scope = _scope()
    bundle = _bundle(ns, scope)
    try:
        facts = _sources().load_class_facts(
            bundle, scope, kernel.CONTRIBUTOR_REGISTRY[2]
        )
    finally:
        bundle.close()
    assert facts.subjects
    for subject in facts.subjects:
        assert 0.0 < subject.observed_usd < 1000.0, (
            "the session cost came from the poisoned stored column"
        )


def test_accounting_cost_ignores_the_stored_cost_column(tmp_path, monkeypatch):
    """`session_entries.cost_usd_raw` is not display authority either.

    `_calculate_entry_cost(..., mode="auto", cost_usd=<not None>)` returns the
    stored value verbatim and never consults `CLAUDE_MODEL_PRICING`, so an
    adapter that passes the column through publishes a figure a pricing edit
    cannot correct — and reports `pricingResolved` / `isFallbackPricing`
    computed from the embedded table beside dollars that did not come from it.
    A cost written before the #195 cache-write-TTL fix silently under-prices,
    and the diagnosis would inherit that. So the column is poisoned here with
    a value the embedded table cannot produce, and the class must report the
    computed figure.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns, models=(("claude-opus-4-20250514", 30),))
    _seed_claude_blocks(ns)

    conn = ns["open_cache_db"]()
    try:
        conn.execute("UPDATE session_entries SET cost_usd_raw = 999.0")
        conn.commit()
        poisoned = conn.execute(
            "SELECT COUNT(*) FROM session_entries WHERE cost_usd_raw = 999.0"
        ).fetchone()[0]
    finally:
        conn.close()
    assert poisoned == 30, "the poison must be present to be misread"

    usage = ns["claude_usage_dict"](
        input_tokens=1000, output_tokens=500, cache_creation_tokens=200,
        cache_read_tokens=100, cache_1h_tokens=100, speed=None,
    )
    computed = 30 * ns["_calculate_entry_cost"](
        "claude-opus-4-20250514", usage, mode="calculate", cost_usd=None,
        request_at=None,
    )
    assert 0.0 < computed < 999.0

    scope = _scope()
    bundle = _bundle(ns, scope)
    try:
        facts = _sources().load_class_facts(
            bundle, scope, kernel.CONTRIBUTOR_REGISTRY[0]
        )
    finally:
        bundle.close()
    assert facts.total_priced_usd == pytest.approx(computed)


def test_a_provider_prefixed_model_is_not_reported_as_fallback_priced(
        tmp_path, monkeypatch):
    """Detects `explain` stating "priced without fallback 0%" for requests that
    were priced by their model's own card, because a proxy wrote `anthropic/`
    or `anthropic.` before the name. An unknown model stays unpriced (#1231)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    known = ("claude-sonnet-4-6", "anthropic/claude-sonnet-4-6",
             "anthropic.claude-sonnet-4-6")
    _seed_claude(ns, models=tuple((m, 1) for m in (*known, "claude-nope-9")))
    _seed_claude_blocks(ns)
    bundle = _bundle(ns, _scope())
    try:
        got = {e.model: (e.is_fallback_pricing, e.pricing_resolved,
                         e.cost_usd > 0) for e in bundle.facts.entries}
    finally:
        bundle.close()
    assert got == {**{m: (False, True, True) for m in known},
                   "claude-nope-9": (True, False, False)}


# --- account scoping ----------------------------------------------------

def test_an_account_scoped_read_excludes_another_accounts_spend(tmp_path,
                                                                monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns, account_key="acct-1")
    _seed_claude_blocks(ns, account_key="acct-1")
    scope_all = _scope()
    scope_other = _scope(account_key="acct-2")
    bundle_all = _bundle(ns, scope_all)
    total_all = bundle_all.facts.total_usd
    bundle_all.close()
    bundle_other = _bundle(ns, scope_other)
    total_other = bundle_other.facts.total_usd
    bundle_other.close()
    assert total_all > 0.0
    assert total_other == 0.0


# --- the Codex pool-compatible join ------------------------------------

def test_codex_entries_join_only_to_a_compatible_pool(codex_store):
    """Existing block assembly matches on account and time alone, so an
    overlapping Spark window would otherwise claim standard spend."""
    scope = _scope(source="codex")
    bundle = _bundle(codex_store, scope)
    try:
        facts = _sources().load_class_facts(
            bundle, scope, kernel.CONTRIBUTOR_REGISTRY[3]
        )
        assigned, unmatched = _sources()._assign_entries_to_blocks(
            bundle.facts.entries, bundle.facts.blocks
        )
        pools_by_block = {b.key: b.pool for b in bundle.facts.blocks}
    finally:
        bundle.close()
    assert assigned
    for key, rows in assigned.items():
        assert {row.pool for row in rows} == {pools_by_block[key]}


def test_an_entry_matching_no_compatible_window_is_a_coverage_gap(codex_store):
    scope = _scope(source="codex")
    bundle = _bundle(codex_store, scope)
    try:
        facts = _sources().load_class_facts(
            bundle, scope, kernel.CONTRIBUTOR_REGISTRY[3]
        )
    finally:
        bundle.close()
    assert "unmatched_pool_window" in facts.population.gap_codes
    assert facts.population.usd_coverage < 1.0


def test_no_entry_is_counted_in_two_pools(codex_store):
    """Each block's total is EXACTLY its own pool's in-window spend.

    The previous form asserted only that the subject totals did not exceed
    the population total, which `_assign_entries_to_blocks` satisfies by
    breaking on its first match whether or not the pool restriction exists.
    Comparing each block against the spend of its own pool fails the moment
    the restriction is removed, because the standard window would then also
    claim the Spark entries that overlap it.
    """
    import math

    scope = _scope(source="codex")
    bundle = _bundle(codex_store, scope)
    try:
        entries = bundle.facts.entries
        blocks = bundle.facts.blocks
        assigned, unmatched = _sources()._assign_entries_to_blocks(
            entries, blocks
        )
        blocks_by_key = {b.key: b for b in blocks}
    finally:
        bundle.close()

    # The fixture must actually overlap two pools, or the check is vacuous.
    crossing = [
        e for e in entries
        for b in blocks
        if b.root_key == e.root_key and b.pool != e.pool
        and b.start_at <= e.timestamp < b.end_at
    ]
    assert crossing, "the fixture must overlap two pools or this proves nothing"

    assert len(blocks_by_key) >= 2
    # Compared by ENTRY, not by dollars. `gpt-5.3-codex-spark` is priced at
    # zero in the embedded table, so every Spark entry contributes $0.00 and a
    # dollar-based assertion stays true while all sixty entries pile into the
    # standard block — which is exactly what happens with the pool restriction
    # removed, and exactly what this test has to catch.
    for key, rows in assigned.items():
        block = blocks_by_key[key]
        expected = [
            e for e in entries
            if e.root_key == block.root_key and e.pool == block.pool
            and block.start_at <= e.timestamp < block.end_at
        ]
        assert [id(e) for e in rows] == [id(e) for e in expected], key
        assert math.fsum(r.cost_usd for r in rows) == pytest.approx(
            math.fsum(e.cost_usd for e in expected))
    assert set(blocks_by_key) == set(assigned), (
        "every seeded pool must claim its own entries"
    )

    # No entry appears under two block keys.
    seen = [id(r) for rows in assigned.values() for r in rows]
    assert len(seen) == len(set(seen))
    assert unmatched


def test_the_window_pool_classifier_reads_both_axes():
    pool = _sources()._window_pool('{"modelPool":"gpt-5.3-codex-spark"}', None)
    assert pool == "gpt-5.3-codex-spark"
    assert _sources()._window_pool("{}", SPARK_MODEL) == SPARK_MODEL
    assert _sources()._window_pool("{}", "codex_standard") is None


def test_pool_classification_goes_through_the_one_home():
    import pathlib

    src = pathlib.Path(_sources().__file__).read_text()
    assert "_lib_codex_pools" in src
    assert "-codex-spark" not in src, (
        "pool spelling must live in _lib_codex_pools alone"
    )


# --- pricing qualification ---------------------------------------------

@pytest.mark.parametrize("model", (
    STANDARD_MODEL,
    "a-model-from-the-future",
))
@pytest.mark.parametrize("speed", ("fast",))
@pytest.mark.parametrize("tokens", (
    (1000, 100, 500, 20),
    (400_000, 300_000, 400_000, 2000),
))
def test_the_compiled_codex_pricer_is_exactly_the_canonical_cost(
        model, speed, tokens):
    """The hot reader may resolve rates once, but it may not reprice."""
    ns = load_script()
    pricer, is_fallback = _sources()._compiled_codex_pricer(model, speed)

    assert pricer(*tokens) == ns["_calculate_codex_entry_cost"](
        model, *tokens, speed=speed)
    assert is_fallback is ns["_is_codex_fallback"](model)


def test_diagnosis_uses_each_request_tier_for_one_model(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_codex(ns, rows=[("gpt-5", minute, "root-a") for minute in (1, 2, 3)])
    cache = ns["open_cache_db"]()
    try:
        cache.execute("UPDATE codex_session_entries SET service_tier='fast' WHERE line_offset=1")
        cache.commit()
    finally:
        cache.close()
    _seed_codex_windows(ns, windows=[("root-a", "codex_standard", 0, 300)])
    for speed, units in ((None, 4), ("standard", 3), ("fast", 6)):
        bundle = _bundle(ns, _scope(source="codex", speed=speed))
        try:
            assert bundle.facts.total_usd == pytest.approx(units * 0.0061375)
        finally:
            bundle.close()


@pytest.mark.parametrize(("condition", "remedy"), [
    ("pending", "cache-sync"),
])
def test_pending_tier_enrichment_withholds_only_codex_diagnosis(
        tmp_path, monkeypatch, condition, remedy):
    """Existing entries with uncertified pricing must retain the repair advice."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns)
    _seed_codex(ns, rows=[("gpt-5", 60, "root-a")])
    _seed_codex_windows(ns, windows=[("root-a", "codex_standard", 0, 300)])
    cache = ns["open_cache_db"]()
    try:
        if condition == "pending":
            cache.execute("INSERT INTO cache_meta VALUES ('codex_service_tier_pending','1')")
        else:
            cache.execute("DELETE FROM schema_migrations WHERE name='060_codex_service_tier'")
            cache.execute("INSERT INTO schema_migrations_skipped(name, skipped_at_utc) "
                          "VALUES ('060_codex_service_tier', '2026-08-17T00:00:00Z')")
        cache.commit()
    finally:
        cache.close()
    sources = _sources()
    with sources.command_query_phase():
        report = sources.build_diagnosis(_scope(source="codex"), transcripts_visible=True)
        assert kernel.unreadable_store_is_terminal(report)
        assert remedy in " ".join(report.results[0].denominator.usd.qualifications)
        report = sources.build_diagnosis(_scope(source="claude"), transcripts_visible=True)
        assert not kernel.unreadable_store_is_terminal(report)


# --- windows ------------------------------------------------------------

def test_the_diagnosis_window_is_half_open(claude_store):
    """`_compute_block_totals`'s closed interval is the one exception, and it
    is not this read."""
    ns = claude_store
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO session_files "
            "(path, size_bytes, mtime_ns, last_byte_offset, "
            " last_ingested_at, session_id, project_path) "
            "VALUES (?,?,?,?,?,?,?)",
            ("/tmp/projects/edge.jsonl", 0, 0, 0, "2026-08-10T00:00:00Z",
             "sess-edge", "/repo/edge"),
        )
        for offset, moment in ((9001, WINDOW_START), (9002, WINDOW_END)):
            conn.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, cache_create_1h_tokens, account_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("/tmp/projects/edge.jsonl", offset, moment.isoformat(),
                 "claude-opus-4-20250514", 1000, 500, 200, 100, 100,
                 "unattributed"),
            )
        conn.commit()
    finally:
        conn.close()
    scope = _scope()
    bundle = _bundle(ns, scope)
    try:
        stamps = {s.timestamp for s in bundle.facts.entries}
    finally:
        bundle.close()
    assert WINDOW_START in stamps        # the start bound is included
    assert WINDOW_END not in stamps      # the end bound is excluded


def test_a_reversed_window_is_range_unresolved():
    with pytest.raises(_sources().EstablishmentFailure) as exc:
        _sources().DiagnosisScope(
            source="claude", account_key=None,
            window_start=WINDOW_END, window_end=WINDOW_START,
        )
    assert exc.value.code == "range_unresolved"


def test_a_naive_window_is_range_unresolved():
    with pytest.raises(_sources().EstablishmentFailure) as exc:
        _sources().DiagnosisScope(
            source="claude", account_key=None,
            window_start=dt.datetime(2026, 8, 10),
            window_end=dt.datetime(2026, 8, 17),
        )
    assert exc.value.code == "range_unresolved"


def test_the_baseline_is_the_preceding_equal_duration_window():
    scope = _scope()
    baseline = scope.preceding()
    assert baseline.window_end == scope.window_start
    assert (baseline.window_end - baseline.window_start) == (
        scope.window_end - scope.window_start
    )
    assert baseline.source == scope.source
    assert baseline.account_key == scope.account_key
    assert baseline.effective_speed == scope.effective_speed


# --- the assembled report ----------------------------------------------

def test_build_diagnosis_retries_a_generation_failure_as_a_fresh_build(
        monkeypatch):
    """A transient incoherence must restart the whole provider read."""
    sources = _sources()
    calls = []

    def _provider(scope, *, transcripts_visible):
        assert transcripts_visible is True
        calls.append(scope.source)
        if len(calls) == 1:
            raise sources.EstablishmentFailure(
                "generation_incoherent", "the store moved")
        return f"{scope.source}:ok"

    monkeypatch.setattr(sources, "build_provider_diagnosis", _provider)
    monkeypatch.setattr(
        sources.kernel, "build_report",
        lambda measured_at, window, results: list(results),
    )

    assert sources.build_diagnosis(
        _scope(), transcripts_visible=True
    ) == ["claude:ok"]
    assert calls == ["claude", "claude"]


def test_generation_retry_is_bounded_by_the_monotonic_admission_deadline(
        monkeypatch):
    """Persistent movement cannot turn one request into an unbounded loop."""
    sources = _sources()
    calls = []

    class _Clock:
        def __init__(self):
            self.calls = 0
            self.sleeps = []

        def monotonic(self):
            self.calls += 1
            # Admit one retry after a short wait, then expire the budget
            # before a third attempt can begin.
            return (0.0 if self.calls == 1 else
                    0.25 if self.calls == 2 else
                    0.35 if self.calls == 3 else 2.0)

        def sleep(self, seconds):
            self.sleeps.append(seconds)

    clock = _Clock()
    monkeypatch.setattr(sources, "time", clock, raising=False)

    def _provider(scope, *, transcripts_visible):
        calls.append(scope.source)
        raise sources.EstablishmentFailure(
            "generation_incoherent", "the store keeps moving")

    monkeypatch.setattr(sources, "build_provider_diagnosis", _provider)
    with pytest.raises(sources.EstablishmentFailure) as exc:
        sources.build_diagnosis(_scope(), transcripts_visible=True)

    assert exc.value.code == "generation_incoherent"
    assert calls == ["claude", "claude"]
    assert clock.sleeps == [0.1]


def test_generation_retry_does_not_retry_other_establishment_failures(
        monkeypatch):
    sources = _sources()
    calls = []

    def _provider(scope, *, transcripts_visible):
        calls.append(scope.source)
        raise sources.EstablishmentFailure("account_unresolved", "unknown")

    monkeypatch.setattr(sources, "build_provider_diagnosis", _provider)
    with pytest.raises(sources.EstablishmentFailure) as exc:
        sources.build_diagnosis(_scope(), transcripts_visible=True)

    assert exc.value.code == "account_unresolved"
    assert calls == ["claude"]


def test_the_codex_worker_retries_a_generation_failure(
        monkeypatch):
    """The isolated source=all worker uses the same retry boundary."""
    sources = _sources()
    calls = []

    def _provider(scope, *, transcripts_visible):
        assert scope.source == "codex"
        calls.append(scope.source)
        if len(calls) == 1:
            raise sources.EstablishmentFailure(
                "generation_incoherent", "the store moved")
        return "codex:ok"

    monkeypatch.setattr(sources, "build_provider_diagnosis", _provider)
    assert sources._build_provider_task((_scope(source="codex"), True)) == (
        "codex:ok")
    assert calls == ["codex", "codex"]


def test_all_builds_independent_providers_concurrently_in_stable_order(
        monkeypatch):
    """The combined latency budget is not the sum of two read-only folds."""
    sources = _sources()
    events = []

    def _provider(scope, *, transcripts_visible):
        assert transcripts_visible is True
        events.append(f"build:{scope.source}")
        return scope.source

    def _start(args):
        scope, visible = args
        assert scope.source == "codex"
        assert visible is True
        events.append("start:codex")
        return "worker"

    def _finish(worker):
        assert worker == "worker"
        events.append("finish:codex")
        return "codex"

    monkeypatch.setattr(sources, "build_provider_diagnosis", _provider)
    monkeypatch.setattr(sources, "_start_forked_provider", _start)
    monkeypatch.setattr(sources, "_finish_forked_provider", _finish)
    monkeypatch.setattr(
        sources.kernel, "build_report",
        lambda measured_at, window, results: list(results),
    )
    assert sources.build_diagnosis(
        _scope(source="all"), transcripts_visible=True
    ) == ["claude", "codex"]
    assert events == ["start:codex", "build:claude", "finish:codex"]


def test_all_reaps_the_codex_worker_when_the_parent_provider_fails(
        monkeypatch):
    sources = _sources()
    events = []

    monkeypatch.setattr(
        sources, "_start_forked_provider",
        lambda _args: events.append("start") or "worker",
    )

    def _finish(worker):
        assert worker == "worker"
        events.append("finish")
        return "codex"

    def _provider(scope, *, transcripts_visible):
        assert transcripts_visible is True
        if scope.source == "claude":
            raise ValueError("parent failed")
        return scope.source

    monkeypatch.setattr(sources, "_finish_forked_provider", _finish)
    monkeypatch.setattr(sources, "build_provider_diagnosis", _provider)
    with pytest.raises(ValueError, match="parent failed"):
        sources.build_diagnosis(
            _scope(source="all"), transcripts_visible=True)
    assert events == ["start", "finish"]


def test_forked_provider_preserves_a_typed_establishment_failure(monkeypatch):
    sources = _sources()

    def _fail(_args):
        raise sources.EstablishmentFailure(
            "generation_incoherent", "store changed")

    monkeypatch.setattr(sources, "_build_provider_task", _fail)
    worker = sources._start_forked_provider((None, True))
    with pytest.raises(sources.EstablishmentFailure) as exc:
        sources._finish_forked_provider(worker)
    assert exc.value.code == "generation_incoherent"
    assert exc.value.message == "store changed"


def test_all_uses_the_portable_isolated_worker_when_fork_is_unavailable(
        monkeypatch):
    sources = _sources()
    events = []
    handoffs = []

    # #787 / #861 (d1e45a8dc): the worker is handed the authority of the
    # thread it builds for, as its second argument.
    def _isolated(args, handoff):
        scope, visible = args
        assert scope.source == "codex"
        assert visible is True
        handoffs.append(handoff)
        events.append("isolated:codex")
        return "codex"

    def _provider(scope, *, transcripts_visible):
        assert transcripts_visible is True
        events.append(f"build:{scope.source}")
        return scope.source

    monkeypatch.delattr(sources.os, "fork", raising=False)
    monkeypatch.setattr(sources, "_build_isolated_provider", _isolated)
    monkeypatch.setattr(sources, "build_provider_diagnosis", _provider)
    monkeypatch.setattr(
        sources.kernel, "build_report",
        lambda measured_at, window, results: list(results),
    )
    core = sources._cctally_core
    with core.establish_authority("query"):
        expected = core.authority_handoff()
        assert sources.build_diagnosis(
            _scope(source="all"), transcripts_visible=True
        ) == ["claude", "codex"]
    assert sorted(events) == ["build:claude", "isolated:codex"]
    # The caller's own authority, never a wider one or none.
    assert expected is not None and handoffs == [expected]


def test_the_isolated_worker_is_launched_under_the_handed_over_authority(
        monkeypatch):
    """#787 / #861 AD32 (revision 31, R30-1). `build_diagnosis` off a main
    thread hands the Codex half to `_build_isolated_provider` on a launcher
    thread, which starts with no authority (spec 5.1). The launcher works on
    the building thread's behalf, so it establishes the handed-over
    authority before it starts the pool: the worker's start is then a
    process creation in the route's query scope, held to AD32's lifecycle
    exception. Detects a launch from a thread with no authority, which no
    query-scope rule judges, and a launcher that keeps the authority after
    it returns."""
    import concurrent.futures
    import threading

    sources = _sources()
    core = sources._cctally_core
    seen = {}

    class _Pool:
        def __init__(self, *args, **kwargs):
            a = core.current_authority()
            seen["start"] = (a.kind, a.policy) if a is not None else None

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            a = core.current_authority()
            seen["retire"] = (a.kind, a.policy) if a is not None else None
            return False

        def submit(self, fn, *args):
            future = concurrent.futures.Future()
            future.set_result(("codex", ()))
            return future

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", _Pool)
    monkeypatch.setattr(sources, "_worker_initargs", lambda: ())

    def _launch():
        seen["result"] = sources._build_isolated_provider(
            (None, True), ("query", "interactive", None))
        seen["after"] = core.current_authority()

    t = threading.Thread(target=_launch)
    t.start()
    t.join(30)
    assert seen["result"] == "codex"
    assert seen["start"] == ("query", "interactive")
    assert seen["retire"] == ("query", "interactive")
    assert seen["after"] is None


# --- summation ----------------------------------------------------------

def _seed_claude_priced(ns, monkeypatch, costs_by_project,
                        *, account_key="unattributed"):
    """Seed entries whose repriced cost is an EXACT chosen float.

    The diagnosis reprices every entry from `CLAUDE_MODEL_PRICING` and never
    reads `session_entries.cost_usd_raw`, so a test can no longer choose the
    float list the folds will see by writing that column. It chooses it
    through the PRICE instead: one synthetic model per entry, whose input rate
    IS the wanted cost, seeded with exactly one input token and nothing else.
    `_calculate_entry_cost` then returns `1 * rate`, which is the rate itself
    with no rounding anywhere.

    Grouping is therefore by PROJECT rather than by model — each entry needs
    its own model to carry its own price, so the model axis can no longer
    express two groups.
    """
    # The LIVE `_lib_pricing`, not the one this file imported at module scope.
    # `_resolve_model_pricing` reads its own module global, and another test in
    # the same xdist worker can have replaced the module in `sys.modules`
    # since; patching the stale object left every entry unpriced at $0.00 and
    # the fold assertions then compared two zeroes.
    live_pricing = sys.modules["_lib_pricing"]
    conn = ns["open_cache_db"]()
    try:
        moment = WINDOW_START + dt.timedelta(hours=1)
        index = 0
        for project, costs in costs_by_project:
            for cost in costs:
                model = f"synthetic-{index}"
                monkeypatch.setitem(
                    live_pricing.CLAUDE_MODEL_PRICING, model,
                    {"input_cost_per_token": cost,
                     "output_cost_per_token": 0.0,
                     "cache_creation_input_token_cost": 0.0,
                     "cache_read_input_token_cost": 0.0},
                )
                # Assert the precondition where it is established. Without
                # this the seeding silently produces $0.00 entries and the
                # failure surfaces three assertions later as `0.0 != 0.0`,
                # which names neither the price nor the module.
                priced = ns["_calculate_entry_cost"](
                    model,
                    ns["claude_usage_dict"](
                        input_tokens=1, output_tokens=0,
                        cache_creation_tokens=0, cache_read_tokens=0,
                        cache_1h_tokens=0, speed=None),
                    mode="calculate",
                    request_at=None,
                )
                assert priced == cost, (
                    f"{model} repriced to {priced!r}, not the seeded {cost!r}"
                )
                session = f"sess-{project}"
                path = f"/tmp/projects/{session}.jsonl"
                conn.execute(
                    "INSERT OR IGNORE INTO session_files "
                    "(path, size_bytes, mtime_ns, last_byte_offset, "
                    " last_ingested_at, session_id, project_path) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (path, 0, 0, 0, "2026-08-10T00:00:00Z", session,
                     f"/repo/{project}"),
                )
                conn.execute(
                    "INSERT INTO session_entries "
                    "(source_path, line_offset, timestamp_utc, model, "
                    " input_tokens, output_tokens, cache_create_tokens, "
                    " cache_read_tokens, cache_create_1h_tokens, "
                    " account_key) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (path, index,
                     (moment + dt.timedelta(minutes=index)).isoformat(),
                     model, 1, 0, 0, 0, 0, account_key),
                )
                index += 1
        conn.commit()
    finally:
        conn.close()


# The two folds genuinely disagree on these, in this order and grouped this
# way. `sum` gained Neumaier compensation for floats in 3.12, so an ordinary
# corpus no longer separates it from `math.fsum`; these values defeat the
# compensation, which is what makes the assertions below a check rather than
# an identity. `_seed_claude_priced` reaches them through the PRICE of one
# input token per entry, so the adversarial list IS the repriced corpus rather
# than a literal beside it.
_ADVERSARIAL_COSTS = (
    ("grp-a", [1e20, 1.0, 1e-20, -1e20, -1.0]),
    ("grp-b", [1e20, 2.0, 1e-20, -1e20, -2.0]),
)


def test_every_float_fold_is_exactly_rounded(tmp_path, monkeypatch):
    """`golden-json.txt` prints full float repr values, so a summation
    difference is a golden difference. The built-in `sum()` switched to
    Neumaier compensation for floats in 3.12 and is not interpreter-stable;
    `stable_sum` (math.fsum) is exactly rounded.

    The SEEDED costs are chosen so the two folds disagree — on the whole
    population and inside each group — which is what makes this a check
    rather than an arithmetic identity. Each `!=` guard below states that
    non-vacuity for the exact list the assertion beside it folds.
    """
    import math

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude_priced(ns, monkeypatch, _ADVERSARIAL_COSTS)
    _seed_claude_blocks(ns)
    scope = _scope()
    bundle = _bundle(ns, scope)
    try:
        costs = [e.cost_usd for e in bundle.facts.entries]
        total = bundle.facts.total_usd
        facts = _sources().load_class_facts(
            bundle, scope, kernel.CONTRIBUTOR_REGISTRY[1]
        )
        grouped, _labels = _sources()._group_entries(
            bundle.facts.entries, "project"
        )
    finally:
        bundle.close()

    assert costs
    assert sum(costs) != math.fsum(costs), (
        "the whole-population assertion below is vacuous unless the two folds "
        "disagree on THIS list"
    )
    assert total == math.fsum(costs)

    assert facts.subjects
    for subject in facts.subjects:
        group = [e.cost_usd for e in grouped[subject.subject_key]]
        assert sum(group) != math.fsum(group), (
            f"the per-subject assertion is vacuous for {subject.subject_key}"
        )
        assert subject.observed_usd == math.fsum(group)

    assert facts.population.usd_coverage == (
        math.fsum(e.cost_usd for e in bundle.facts.entries) / total
    )


# --- provider availability ----------------------------------------------

def _drop_codex_entries(ns):
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DROP TABLE IF EXISTS codex_session_entries")
        conn.commit()
    finally:
        conn.close()


def test_one_unreadable_provider_does_not_end_a_two_provider_report(
        tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_claude(ns)
    _seed_claude_blocks(ns)
    _drop_codex_entries(ns)
    report = _sources().build_diagnosis(_scope(source="all"),
                                        transcripts_visible=True)
    by_source = {r.source: r for r in report.results}
    assert by_source["claude"].denominator.usd.state == "available"
    assert by_source["claude"].denominator.usd.value > 0.0
    assert by_source["codex"].denominator.usd.state == "withheld"
    assert by_source["codex"].denominator.usd.code == "provider_unavailable"


def test_a_single_provider_store_failure_is_reported_and_still_terminal(
        tmp_path, monkeypatch):
    """One provider requested and its store unopenable produces BOTH halves:
    a report naming the typed cause, and a terminal verdict the CLI turns into
    exit 3. Ending the request instead gave a single-provider user an exit
    code and no report, while a two-provider user got a report and exit 0 —
    one condition, two answers."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    report = _sources().build_diagnosis(_scope(), transcripts_visible=True)
    assert [r.source for r in report.results] == ["claude"]
    result = report.results[0]
    assert result.denominator.usd.state == "withheld"
    assert result.denominator.usd.code == "provider_unavailable"
    assert {c.code for c in result.classes} == {"provider_unavailable"}
    assert kernel.unreadable_store_is_terminal(report) is True


# --- retention ----------------------------------------------------------

def _seed_horizon_block(ns, at, *, account_key="unattributed"):
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO five_hour_blocks "
            "(five_hour_window_key, five_hour_resets_at, block_start_at, "
            " first_observed_at_utc, last_observed_at_utc, "
            " final_five_hour_percent, created_at_utc, last_updated_at_utc, "
            " account_key) VALUES (?,?,?,?,?,?,?,?,?)",
            (int(at.timestamp()), (at + dt.timedelta(hours=5)).isoformat(),
             at.isoformat(), at.isoformat(), at.isoformat(), 10.0,
             at.isoformat(), at.isoformat(), account_key),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_claude_at(ns, *, count, origin, account_key="unattributed",
                    minutes=15, offset=0):
    conn = ns["open_cache_db"]()
    try:
        for index in range(count):
            session = f"sess-{index % 2}"
            path = f"/tmp/projects/{account_key}-{session}.jsonl"
            conn.execute(
                "INSERT OR IGNORE INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, session_id, project_path) "
                "VALUES (?,?,?,?,?,?,?)",
                (path, 0, 0, 0, "2026-08-10T00:00:00Z", session,
                 f"/repo/p{index % 2}"),
            )
            conn.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, cache_create_1h_tokens, account_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (path, offset + index,
                 (origin + dt.timedelta(minutes=minutes * index)).isoformat(),
                 "claude-opus-4-20250514" if index % 2 else "claude-haiku-4-5",
                 1000, 500, 200, 100, 100, account_key),
            )
        conn.commit()
    finally:
        conn.close()


def test_a_pruned_store_is_still_reported_as_stale(tmp_path, monkeypatch):
    """The pair with the test above. The single difference is one observation
    from before the window, which is the evidence that the store WAS covering
    the earlier part and no longer holds it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    origin = WINDOW_END - dt.timedelta(days=2)
    _seed_claude_at(ns, count=40, origin=origin, minutes=60)
    _seed_horizon_block(ns, WINDOW_START - dt.timedelta(days=30))
    _seed_horizon_block(ns, origin)
    scope = _scope()
    bundle = _bundle(ns, scope)
    try:
        coverage = _sources()._retention_coverage(scope, bundle.facts)
        cause = _sources()._provider_withheld_cause(scope, bundle.facts)
    finally:
        bundle.close()
    assert coverage < kernel.WITHHOLD_MIN_COVERAGE
    assert cause == "stale_evidence"


# --- #1000 T8: the conversations reader inside the exclusion ---------------

import fcntl  # noqa: E402
import json  # noqa: E402
import pathlib  # noqa: E402

import _conversation_hold_harness as H  # noqa: E402


@pytest.fixture
def held(tmp_path):
    harness = H.Harness(tmp_path, H.child_env(tmp_path))
    yield harness
    harness.close()


_UNAVAILABLE = "conversations store could not be opened read-only: "


def test_the_explain_reader_declines_during_the_held_probe_read(
        tmp_path, held):
    """Stored-data safety (#1000 T8): the `explain` reader opened
    conversations.db `mode=ro` with no admission, which creates `-wal` and
    `-shm` beside a store the probe is reading in place. While the read is
    held it must decline with STORE_UNAVAILABLE and leave the family
    byte-identical; once released it opens."""
    store = pathlib.Path(held.run("create", "create")["path"])
    hold = held.workdir / "probe-hold"
    holder = held.start(
        "holder", "cli", "cache-sync", "--source", "all", "--rebuild",
        env=dict(held.env,
                 CCTALLY_TEST_CONVERSATION_PROBE_CLONE_ERRNO="ENOTSUP",
                 CCTALLY_TEST_CONVERSATION_PROBE_HOLD=str(hold)),
    )

    outcome = H.held_stage(
        held, store=store,
        reached=lambda: pathlib.Path(f"{hold}.reached").exists(),
        release=lambda: pathlib.Path(f"{hold}.release").write_text("1"),
        holder=holder, blocking=[], declining=["explain"],
        start_children=lambda: held.start("explain", "explain"),
    )

    assert outcome["done"]["explain"] == {
        "opened": False, "code": "store_unavailable",
        "message": _UNAVAILABLE + "conversations.db maintenance is in progress",
    }
    holder.wait(timeout=H.HOLDER_EXIT_SECONDS)
    assert held.done("holder")["returncode"] == 0, held.done("holder")
    assert held.run("explain-2", "explain") == {"opened": True}


def _maintenance_free(core) -> bool:
    with open(core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, "a+") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(probe, fcntl.LOCK_UN)
        return True


def test_the_bundle_holds_the_conversations_admission_until_close(
        tmp_path, monkeypatch):
    """Machine safety (#1000 T8): the bundle's maintenance-shared admission
    lives exactly as long as its conversations connection, so a probe or
    recovery cannot start under an open reader, and `close()` releases it
    even after a failed query, so a crashed diagnosis cannot wedge every
    later rebuild."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_conversations_db"](attach_cache=False)
    conn.close()
    core = ns["_cctally_core"]
    scope = _scope()
    bundle = _sources().StoreBundle(scope, _plan(scope))
    reader = bundle.connection("conversations")
    assert reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
    with pytest.raises(sqlite3.OperationalError):
        reader.execute("SELECT * FROM no_such_table_1000")
    assert not _maintenance_free(core), "the reader holds no admission"
    bundle.close()
    assert _maintenance_free(core), "close() left the admission held"


def test_an_absent_conversations_store_is_reported_as_not_present(
        tmp_path, monkeypatch):
    """Accuracy (#1000 spec 5.10): with no conversations store the reader
    reports the existing "not present" cause and creates no store."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = ns["_cctally_core"]
    scope = _scope()
    bundle = _sources().StoreBundle(scope, _plan(scope))
    try:
        with pytest.raises(_sources().EstablishmentFailure) as raised:
            bundle.connection("conversations")
    finally:
        bundle.close()
    assert raised.value.code == "store_unavailable"
    assert raised.value.message == "conversations store is not present"
    assert not pathlib.Path(core.CONVERSATIONS_DB_PATH).exists()
