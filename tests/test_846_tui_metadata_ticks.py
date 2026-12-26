"""#846 §4.6 — the retention legs, driven through real TUI ticks.

Specification `docs/superpowers/specs/2026-09-15-845-846-codex-metadata-decode-tolerance.md`,
acceptance rows A9 and A13. Both rows are explicit that a builder-only test
does not satisfy them: the defect they pin is not in the builder at all. The
builder publishes a `transient_read_failure` generation correctly. Current
production clears the provider key at `_tui_retain_refused_partial`, clears the
idle-reuse key at `_tui_source_bundle_can_idle` before its availability refusal,
and clears obsolete `metadata_incomplete` state after a forced fresh build
reports healthy metadata. Real follow-up ticks plus armed-key boundary checks
distinguish those paths. The legacy synthetic `availability="ok"` carrier in
`test_830_partial_reuse_retry.py` is defensive compatibility coverage only.

Every generation here is produced by forcing a real `sqlite3.Error` in one
metadata leg of the real builder, never by editing a carrier onto a state: a
carrier assembled with `dataclasses.replace` proves nothing about which
availability, freshness and warnings the production path actually publishes
beside it, and those are the other legs the two gates consult.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import sys

import pytest

from conftest import load_script, redirect_paths  # noqa: F401
from test_dashboard_source_read_model import (
    NOW,
    START,
    _a9_force_leg_failure,
    _cache_root_key,
    _install_active_native_cycle,
    _seeded_context,
)
from test_dashboard_accounts_wire import _seed_codex_accounts

from _lib_source_retry import EMPTY_RETRY_STATE  # noqa: E402


ACCOUNT_X = "e" * 32
ACCOUNT_Y = "f" * 32


class _TickHarness:
    """Drives real `_tui_build_source_bundle` ticks over one seeded store."""

    def __init__(self, ns, cache, stats):
        self.ns = ns
        self.cache = cache
        self.stats = stats
        self.tui = sys.modules["_cctally_tui"]
        self.bundle = None

    def tick(
        self, *, prior=..., codex_ingest_failed=False,
        claude_ingest_failed=False, now_utc=NOW,
    ):
        # The accounting memo is deliberately NOT reset between ticks: resetting
        # it marks the accounting cache pending, and a pending ledger forces a
        # rebuild through `_codex_forced_rebuild` before the retention leg is
        # ever consulted — which would make every assertion below pass for a
        # reason that has nothing to do with the carrier.
        self.bundle = self.tui._tui_build_source_bundle(
            claude_input_identity=self.tui._tui_read_claude_input_identity(self.stats),
            stats_conn=self.stats,
            now_utc=now_utc,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            codex_ingest_failed=codex_ingest_failed,
            claude_ingest_failed=claude_ingest_failed,
            claude_cost_usd=1.0,
            claude_total_tokens=100,
            common_range_start=START,
            projects_envelope={},
            prior_bundle=self.bundle if prior is ... else prior,
            raw_config={},
        )
        return self.bundle

    @property
    def codex(self):
        return self.bundle.sources["codex"]

    def bump_signature(self):
        """Move the store so exact-version provider reuse cannot answer.

        `codex_physical_mutation_seq` is the shared physical-state
        invalidation token every cache writer advances, and it is part of the
        Codex reuse version. Advancing it is exactly what an ordinary ingest
        does, and without it a second tick over an unchanged store is answered
        by exact-version reuse and the build under test never runs.
        """
        self.cache.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('codex_physical_mutation_seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1")
        self.cache.commit()


def _harness(tmp_path, monkeypatch, *, accounts=False):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    root = _cache_root_key(cache)
    if accounts:
        # Two REAL accounts, because the account children are decoration that
        # appears only above one real account (the R8 gate).
        cache.execute(
            "UPDATE codex_session_entries SET account_key = ? "
            "WHERE id IN (SELECT id FROM codex_session_entries "
            "ORDER BY id LIMIT 1)", (ACCOUNT_Y,))
        cache.execute(
            "UPDATE codex_session_entries SET account_key = ? "
            "WHERE account_key IS NULL", (ACCOUNT_X,))
        cache.commit()
        _seed_codex_accounts(stats, [
            {"account_key": ACCOUNT_X, "natural_id": "x",
             "email": "x@example", "label": "X", "plan_type": "pro"},
            {"account_key": ACCOUNT_Y, "natural_id": "y",
             "email": "y@example", "label": "Y", "plan_type": "pro"},
        ])
    _install_active_native_cycle(
        monkeypatch, source_module, reset=NOW + dt.timedelta(days=2), root=root)
    sys.modules["_cctally_tui"]._tui_reset_partial_retry_state()
    return _TickHarness(ns, cache, stats)


@pytest.fixture
def ticks(tmp_path, monkeypatch):
    harness = _harness(tmp_path, monkeypatch)
    try:
        yield harness
    finally:
        harness.cache.close()
        harness.stats.close()
        sys.modules["_cctally_tui"]._tui_reset_partial_retry_state()


@pytest.fixture
def account_ticks(tmp_path, monkeypatch):
    harness = _harness(tmp_path, monkeypatch, accounts=True)
    try:
        yield harness
    finally:
        harness.cache.close()
        harness.stats.close()
        sys.modules["_cctally_tui"]._tui_reset_partial_retry_state()


def test_846_a9_a_second_tick_rebuilds_the_transient_generation(
    ticks, monkeypatch,
):
    """A9's retention half, through `_tui_build_source_bundle`.

    A failed metadata leg publishes the production `partial`/`fresh` carrier
    with warning `codex_metadata_incomplete`. The skipped qualified read keeps
    the accounting ledger pending, so `_codex_forced_rebuild` drives these
    repeated real ticks before provider retention is consulted. This case pins
    the published outcome and empty retry state; the next case directly pins
    `_tui_retain_refused_partial`'s provider-scoped clear.
    """
    source_module = sys.modules["_cctally_dashboard_sources"]
    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "detail_probe")
        first = ticks.tick(prior=None)
        first_codex = first.sources["codex"]
        assert first_codex.metadata_health["state"] == "transient_read_failure"
        assert first_codex.availability == "partial"
        assert first_codex.data["projects"]["rows"] == ()

        # The SAME fault on every later tick, over an unchanged store, so the
        # cause and the version repeat exactly as they do in production. The
        # pending accounting ledger forces each build; no tick may reuse a
        # transient generation or arm a retry key for it.
        seen = [first_codex]
        for _ in range(2):
            later = ticks.tick().sources["codex"]
            assert all(later is not earlier for earlier in seen), (
                "a tick retained the transient generation instead of "
                "rebuilding it"
            )
            assert later.metadata_health["state"] == "transient_read_failure"
            assert later.data["projects"]["rows"] == ()
            assert ticks.tui._PARTIAL_RETRY_STATE == EMPTY_RETRY_STATE, (
                "the retention leg armed a key for a retryable carrier"
            )
            seen.append(later)

    recovered = ticks.tick().sources["codex"]
    assert recovered.metadata_health["state"] == "healthy"
    assert recovered.data["projects"]["rows"]


def test_846_a9_the_retention_leg_refuses_and_clears_the_armed_key(ticks,
                                                                   monkeypatch):
    """The provider-reuse boundary clears only the retryable provider.

    The retry kernel arms both provider keys before the boundary is called.
    The leg must refuse the retryable Codex carrier and drop only Codex, so the
    tick after a recovery is not met by a stale provider deadline.
    """
    import _lib_source_retry as retry

    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ticks.tui
    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "detail_probe")
        first = ticks.tick(prior=None)
    codex = first.sources["codex"]
    assert codex.availability == "partial"
    assert "codex_metadata_incomplete" in [w.code for w in codex.warnings]

    _decision, armed_codex = retry.plan_partial_retry(
        retry.EMPTY_RETRY_STATE,
        provider="codex",
        cause=("codex_metadata_incomplete",),
        data_version=codex.data_version,
        now=NOW,
    )
    _decision, armed_both = retry.plan_partial_retry(
        armed_codex,
        provider="claude",
        cause=("codex_metadata_incomplete",),
        data_version=first.sources["claude"].data_version,
        now=NOW,
    )
    assert set(armed_both) == {"claude", "codex"}
    tui._PARTIAL_RETRY_STATE = armed_both

    assert tui._tui_retain_refused_partial(
        codex, provider="codex", now_utc=NOW,
        data_version=codex.data_version,
    ) is False
    assert set(tui._PARTIAL_RETRY_STATE) == {"claude"}, (
        "the provider boundary must clear Codex without disturbing Claude"
    )
    assert tui._tui_retain_refused_partial(
        codex, provider="codex", now_utc=NOW,
        data_version=codex.data_version,
    ) is False, "a repeated call must not arm the key either"
    assert set(tui._PARTIAL_RETRY_STATE) == {"claude"}


def test_846_a9_an_ingest_failure_republishes_the_transient_carrier(
    ticks, monkeypatch,
):
    """A9's third sequence. The ingest-failure branch republishes the prior
    generation under its OWN warning — that is the documented degradation for
    every generation — and the carrier travels with it, so the transient state
    stays disclosed. The tick after the ingest recovers rebuilds.
    """
    source_module = sys.modules["_cctally_dashboard_sources"]
    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "detail_probe")
        first = ticks.tick(prior=None)
        first_codex = first.sources["codex"]
        assert first_codex.metadata_health["state"] == "transient_read_failure"

        second = ticks.tick(codex_ingest_failed=True)
        second_codex = second.sources["codex"]
        assert "source_ingest_failed" in [w.code for w in second_codex.warnings]
        assert second_codex.metadata_health == first_codex.metadata_health

    # The ingest recovers and the metadata leg recovers with it, so the next
    # tick rebuilds rather than republishing the retained transient generation.
    third = ticks.tick()
    third_codex = third.sources["codex"]
    assert third_codex is not second_codex
    assert third_codex.metadata_health["state"] == "healthy"
    assert third_codex.data["projects"]["rows"]


def test_846_a9_no_account_child_publishes_a_project_row(
    account_ticks, monkeypatch,
):
    """A9's "empty on the parent and on every account child".

    `_codex_account_scopes_wire`'s `metadata_transient` arm is what publishes
    the empty child, and nothing executed it: every partial test either had one
    account or asserted the parent alone.
    """
    source_module = sys.modules["_cctally_dashboard_sources"]
    healthy = account_ticks.tick(prior=None)
    children = healthy.sources["codex"].data["account_scopes"]
    assert len(children) >= 2, sorted(children)
    assert any(
        child["projects"]["rows"] for child in children.values()
    ), "the healthy generation must publish a child project row to compare with"

    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "detail_probe")
        transient = account_ticks.tick(prior=None)
    codex = transient.sources["codex"]
    assert codex.metadata_health["state"] == "transient_read_failure"
    assert codex.data["projects"]["rows"] == ()
    transient_children = codex.data["account_scopes"]
    assert len(transient_children) >= 2, sorted(transient_children)
    for key, child in transient_children.items():
        assert child["projects"]["rows"] == (), (key, child["projects"])


def test_846_a13_healthy_transient_healthy_through_the_tick(ticks, monkeypatch):
    """A13, the transient sequence, driven through ticks rather than the
    builder. The published bundle after recovery must be the REBUILT
    generation, not the retained prior, and the armed retry key must be gone.
    """
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ticks.tui
    # The baseline is taken AFTER one signature bump so that it and the
    # recovery tick observe the same projection state; otherwise the bump below
    # would be the only difference between the two and `recovered.warnings`
    # would carry `codex_projection_incoherent` that the baseline never saw.
    ticks.bump_signature()
    healthy = ticks.tick(prior=None)
    healthy_codex = healthy.sources["codex"]
    assert healthy_codex.metadata_health["state"] == "healthy"
    assert healthy_codex.availability == "partial"
    assert "codex_projection_incoherent" in [
        warning.code for warning in healthy_codex.warnings]
    healthy_labels = [
        row["label"] for row in healthy_codex.data["projects"]["rows"]]
    assert healthy_labels

    # Exact-version provider reuse would otherwise hand the healthy generation
    # straight back and the failing leg would never run, so the store moves
    # once — and only here, so the degraded and the recovery tick share one
    # version and retention is decided by the carrier rather than by a version
    # mismatch.
    ticks.bump_signature()
    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "detail_probe")
        degraded = ticks.tick()
    degraded_codex = degraded.sources["codex"]
    assert degraded_codex.metadata_health["state"] == "transient_read_failure"
    assert degraded_codex.data["projects"]["rows"] == ()
    # Arm a real retry-kernel key so the forced fresh build's healthy-metadata
    # result has obsolete `metadata_incomplete` state to clear even though the
    # rebuild bypasses `_tui_retain_refused_partial`.
    import _lib_source_retry as retry
    _decision, armed = retry.plan_partial_retry(
        retry.EMPTY_RETRY_STATE,
        provider="codex",
        cause=("codex_metadata_incomplete",),
        data_version=degraded_codex.data_version,
        now=NOW,
    )
    assert set(armed) == {"codex"}
    tui._PARTIAL_RETRY_STATE = armed

    recovered = ticks.tick()
    recovered_codex = recovered.sources["codex"]
    assert tui._PARTIAL_RETRY_STATE == EMPTY_RETRY_STATE, (
        "the recovery tick left a key armed, so the next partial of the same "
        "cause would be retained rather than rebuilt: "
        f"availability={recovered_codex.availability!r} "
        f"health={recovered_codex.metadata_health!r} "
        f"same_object={recovered_codex is degraded_codex}"
    )
    assert recovered_codex is not degraded_codex
    assert recovered_codex.metadata_health == healthy_codex.metadata_health
    assert recovered_codex.availability == "partial", (
        "healthy metadata must clear its obsolete retry key even when an "
        "independent projection condition keeps the provider partial")
    assert [
        row["label"] for row in recovered_codex.data["projects"]["rows"]
    ] == healthy_labels
    assert [w.code for w in recovered_codex.warnings] == [
        w.code for w in healthy_codex.warnings]


def test_846_a13_healthy_malformed_healthy_through_the_tick(ticks, monkeypatch):
    """A13's other sequence, which no test covered at all.

    A malformed generation is the REPRODUCIBLE degraded state, so it is the one
    a reader actually meets, and its recovery is what the rebuild remedy
    promises. The middle tick corrupts one thread's `cwd` in the store rather
    than patching a reader, so the carrier, the rows and the warnings are the
    production ones.
    """
    tui = ticks.tui
    cache = ticks.cache
    healthy = ticks.tick(prior=None)
    healthy_codex = healthy.sources["codex"]
    assert healthy_codex.metadata_health["state"] == "healthy"
    healthy_labels = [
        row["label"] for row in healthy_codex.data["projects"]["rows"]]
    assert healthy_labels

    original = cache.execute(
        "SELECT conversation_key, CAST(cwd AS BLOB) "
        "FROM codex_conversation_threads WHERE cwd IS NOT NULL AND cwd != '' "
        "ORDER BY conversation_key LIMIT 1").fetchone()
    assert original is not None
    key, good_cwd = original
    cache.execute(
        "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
        "WHERE conversation_key = ?", (b"/synthetic/\xffproject", key))
    cache.commit()

    degraded = ticks.tick()
    degraded_codex = degraded.sources["codex"]
    assert degraded_codex.metadata_health["state"] == "malformed_row_partial"
    assert degraded_codex.metadata_health["retryable"] is False
    tui._tui_retain_refused_partial(
        degraded_codex, provider="codex", now_utc=NOW,
        data_version=degraded_codex.data_version,
    )

    cache.execute(
        "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
        "WHERE conversation_key = ?", (good_cwd, key))
    cache.commit()

    recovered = ticks.tick()
    recovered_codex = recovered.sources["codex"]
    assert recovered_codex is not degraded_codex
    assert recovered_codex.metadata_health == healthy_codex.metadata_health
    assert [
        row["label"] for row in recovered_codex.data["projects"]["rows"]
    ] == healthy_labels
    assert [w.code for w in recovered_codex.warnings] == [
        w.code for w in healthy_codex.warnings]


def test_888_an_unchanged_malformed_generation_is_not_captured_every_tick(
    ticks, monkeypatch,
):
    """#888 S2 item 2, cold (non-projected) path: a malformed-metadata
    generation (non-retryable, live cycle, no cycle warning) over a store
    that does not change. Every tick's source build is what the idle gate's
    refusal routes a partial generation to in production. Detects the full
    Codex capture each such tick pays because the capture leaves the
    accounting cache reading as pending, which forces the rebuild before the
    partial-retry kernel can throttle it: a correct implementation captures
    at most once per retry interval."""
    import math
    from _lib_source_retry import PARTIAL_RETRY_INTERVAL

    tui = ticks.tui
    cache = ticks.cache
    healthy = ticks.tick(prior=None)
    assert healthy.sources["codex"].metadata_health["state"] == "healthy"
    key = cache.execute(
        "SELECT conversation_key FROM codex_conversation_threads "
        "WHERE cwd IS NOT NULL AND cwd != '' "
        "ORDER BY conversation_key LIMIT 1").fetchone()[0]
    cache.execute(
        "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
        "WHERE conversation_key = ?", (b"/synthetic/\xffproject", key))
    cache.commit()
    degraded = ticks.tick().sources["codex"]
    assert degraded.metadata_health["state"] == "malformed_row_partial"
    assert degraded.metadata_health["retryable"] is False
    assert degraded.availability == "partial" and degraded.freshness == "fresh"
    codes = {w.code for w in degraded.warnings}
    assert "codex_metadata_incomplete" in codes, codes
    assert "codex_cycle_unavailable" not in codes, (
        "precondition: a live cycle, so only the metadata cause remains")

    captures = {"n": 0, "last": None}
    real = tui.capture_codex_source_state

    def counted(*args, **kwargs):
        captures["n"] += 1
        captures["last"] = real(*args, **kwargs)
        return captures["last"]

    monkeypatch.setattr(tui, "capture_codex_source_state", counted)
    tick = dt.timedelta(seconds=5)
    steps = int(PARTIAL_RETRY_INTERVAL / tick) + 6
    captured_at: list[int] = []
    for step in range(1, steps + 1):
        before = captures["n"]
        bundle = ticks.tick(now_utc=NOW + tick * step)
        assert bundle.sources["codex"].metadata_health["state"] == (
            "malformed_row_partial")
        if captures["n"] != before:
            captured_at.append(step)
    bound = math.ceil(
        (tick * steps).total_seconds()
        / PARTIAL_RETRY_INTERVAL.total_seconds()) + 1
    assert captures["n"] <= bound, (
        f"the unchanged malformed generation was captured {captures['n']} "
        f"times over {steps} ticks; at most {bound} expected")
    # #888 S2 (§7): the lower bound — one capture at the first planner
    # admission and one at each 120 s expiry, never zero rebuilds forever.
    stride = int(PARTIAL_RETRY_INTERVAL / tick)
    assert captured_at == list(range(1, steps + 1, stride)), captured_at
    # V8: the retained generation names a CURRENT fallback consumption, and
    # its capture named no qualified population and no delta base.
    import _lib_snapshot_cache as sc
    codex = ticks.codex
    record = sc.codex_accounting_consumed_record()
    assert record is not None and record.kind == "fallback", record
    assert codex.clock_data[sc.CODEX_ACCOUNTING_PROVENANCE_KEY] == (
        record.token) == sc.codex_accounting_consumed_provenance()
    accounting = captures["last"].accounting
    assert accounting.provenance_token == record.token
    assert accounting.population_signature is None
    assert accounting.base_population_signature is None
    assert accounting.base_provenance_token is None


def _888_corrupt_one_thread(cache):
    """Make one thread's `cwd` undecodable (the malformed-row partial);
    returns ``(conversation_key, good_cwd)`` to restore it with."""
    key, good = cache.execute(
        "SELECT conversation_key, CAST(cwd AS BLOB) "
        "FROM codex_conversation_threads WHERE cwd IS NOT NULL AND cwd != '' "
        "ORDER BY conversation_key LIMIT 1").fetchone()
    cache.execute(
        "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
        "WHERE conversation_key = ?", (b"/synthetic/\xffproject", key))
    cache.commit()
    return key, good


def _888_move_ledger_in_place(cache):
    """Advance the accounting ledger with an in-place row rewrite, moving no
    id, counter or quota input (so no part of the Codex version)."""
    before = cache.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_accounting_mutation_seq'").fetchone()
    cache.execute(
        "UPDATE codex_session_entries SET output_tokens = output_tokens + 1 "
        "WHERE id = (SELECT MAX(id) FROM codex_session_entries)")
    cache.commit()
    after = cache.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_accounting_mutation_seq'").fetchone()
    assert before != after, "precondition: the accounting ledger advanced"


class _888Clock:
    """Real ticks five seconds apart, counting Codex captures per tick."""

    def __init__(self, ticks, monkeypatch):
        self.ticks = ticks
        self.step = 0
        self.captures = 0
        real = ticks.tui.capture_codex_source_state

        def counted(*args, **kwargs):
            self.captures += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(ticks.tui, "capture_codex_source_state", counted)

    def tick(self):
        self.step += 1
        before = self.captures
        self.ticks.tick(now_utc=NOW + dt.timedelta(seconds=5) * self.step)
        return self.ticks.codex, self.captures - before


def test_888_a_retained_malformed_partial_still_rebuilds_on_evidence_or_failure(
    ticks, monkeypatch,
):
    """#888 S2 L3, cold path: retaining the malformed fallback generation
    must not hide what still invalidates it. Detects a same-version ledger
    move served from the retained generation, a transient metadata failure
    retained instead of retried, a recovery that keeps the failed generation,
    and a retention that moves the Claude key."""
    import _lib_snapshot_cache as sc

    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ticks.tui
    ticks.tick(prior=None)
    _888_corrupt_one_thread(ticks.cache)
    assert ticks.tick().sources["codex"].metadata_health["state"] == (
        "malformed_row_partial")
    clock = _888Clock(ticks, monkeypatch)
    _codex, captured = clock.tick()
    assert captured == 1, "the first planner admission rebuilds and arms"
    claude_key = tui._PARTIAL_RETRY_STATE.get("claude")
    retained, captured = clock.tick()
    assert captured == 0, "a repeat inside the interval is retained"
    assert tui._PARTIAL_RETRY_STATE["codex"].cause == "metadata_incomplete"
    assert tui._PARTIAL_RETRY_STATE.get("claude") == claude_key

    _888_move_ledger_in_place(ticks.cache)
    rebuilt, captured = clock.tick()
    assert captured == 1, (
        "a same-version ledger move was served from the retained generation")
    assert rebuilt.data_version == retained.data_version, (
        "precondition: the version did not move")
    _codex, captured = clock.tick()
    assert captured == 0, "the rebuilt generation is retained again"

    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "detail_probe")
        _888_move_ledger_in_place(ticks.cache)
        for _ in range(2):
            transient, captured = clock.tick()
            assert transient.metadata_health["retryable"] is True
            assert captured == 1, "a transient metadata failure was retained"
            assert transient.clock_data[
                sc.CODEX_ACCOUNTING_PROVENANCE_KEY] is None, (
                "a failed leg published an eligible fallback token")
        assert "codex" not in tui._PARTIAL_RETRY_STATE
        assert tui._PARTIAL_RETRY_STATE.get("claude") == claude_key
    recovered, captured = clock.tick()
    assert captured == 1
    assert recovered.metadata_health["state"] == "malformed_row_partial"
    _codex, captured = clock.tick()
    assert captured == 1, "the recurrence's first admission re-arms"
    _codex, captured = clock.tick()
    assert captured == 0, "the recurrence is throttled again"


def test_888_a_failed_or_raced_fallback_never_discharges_its_obligation(
    ticks, monkeypatch,
):
    """#888 S2 §5.3 steps 2–3: a late conversation-metadata failure must not
    finalize the fallback — no eligible token, no record, the requalification
    still owed — and an obligation set while the fallback read must survive
    its finalization. Detects regroup or failure debt cleared by a fallback
    that could not have covered it."""
    import _lib_snapshot_cache as sc

    source_module = sys.modules["_cctally_dashboard_sources"]
    ticks.tick(prior=None)
    _888_corrupt_one_thread(ticks.cache)
    clock = _888Clock(ticks, monkeypatch)
    sc._set_codex_requalify_all()
    before = sc.codex_accounting_consumed_record()
    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "conversation_metadata")
        late, captured = clock.tick()
    assert captured == 1 and late.metadata_health["retryable"] is True
    assert late.clock_data[sc.CODEX_ACCOUNTING_PROVENANCE_KEY] is None
    assert sc.codex_accounting_consumed_record() == before, (
        "a failed metadata leg recorded a consumption")
    assert sc.codex_requalify_all_mark()[0] is True, (
        "a failed metadata leg discharged the requalification")

    # The obligation is set again WHILE the fallback population is read.
    real_load = source_module.load_cached_rooted_codex_accounting_entries
    raced = {"left": 1}

    def load_then_flip(*args, **kwargs):
        rows = real_load(*args, **kwargs)
        if raced["left"]:
            raced["left"] -= 1
            sc._set_codex_requalify_all()
        return rows

    monkeypatch.setattr(source_module,
                        "load_cached_rooted_codex_accounting_entries",
                        load_then_flip)
    finalized, captured = clock.tick()
    assert captured == 1 and raced["left"] == 0
    record = sc.codex_accounting_consumed_record()
    assert record.kind == "fallback"
    assert finalized.clock_data[sc.CODEX_ACCOUNTING_PROVENANCE_KEY] == (
        record.token) == sc.codex_accounting_consumed_provenance()
    assert sc.codex_requalify_all_mark()[0] is True, (
        "the newer obligation was discharged by a capture that read before it")
    _codex, captured = clock.tick()
    assert captured == 1, "the surviving obligation forces the next capture"
    assert sc.codex_requalify_all_mark()[0] is False
    _codex, captured = clock.tick()
    assert captured == 1, "the first planner admission rebuilds and arms"
    _codex, captured = clock.tick()
    assert captured == 0, "the discharged fallback is throttled"


def test_888_a_regrouped_population_turning_malformed_is_throttled_then_recovers(
    ticks, monkeypatch,
):
    """#888 S2 (F3, W1), cold path: healthy → a #1059 regroup forces the
    retained paths → the store turns malformed → the fallback discharges the
    collapsed requalification and services the pending regroup → throttled
    reuse, though Claude never acknowledges the global marker here → a
    qualified recovery. Detects a malformed fallback forced on every tick
    after a regroup, and one forced while only Claude's acknowledgment is
    outstanding."""
    import _lib_snapshot_cache as sc

    healthy = ticks.tick(prior=None).sources["codex"]
    assert healthy.metadata_health["state"] == "healthy"
    assert sc.checkpoint_codex_accounting_cache_state(), (
        "precondition: a populated carrier")
    assert sc.force_codex_accounting_paths(lambda _entry: True) > 0
    sc.bump_generation()
    sc.mark_project_regroup_pending(sc.current_generation())
    regroup = sc.project_regroup_pending()
    key, good = _888_corrupt_one_thread(ticks.cache)
    clock = _888Clock(ticks, monkeypatch)
    fallback, captured = clock.tick()
    assert captured == 1
    assert fallback.metadata_health["state"] == "malformed_row_partial"
    record = sc.codex_accounting_consumed_record()
    assert record.kind == "fallback" and record.regroup_generation == regroup
    assert not sc.codex_accounting_work_outstanding(), (
        "the fallback did not discharge the collapsed requalification")
    assert sc.project_regroup_pending() == regroup, (
        "precondition: the global marker waits on Claude")
    assert not sc.codex_regroup_pending()
    _codex, captured = clock.tick()
    assert captured == 1, "the first planner admission rebuilds and arms"
    for _ in range(3):
        _codex, captured = clock.tick()
        assert captured == 0, (
            "the regrouped malformed fallback was captured again")

    ticks.cache.execute(
        "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
        "WHERE conversation_key = ?", (good, key))
    ticks.cache.commit()
    recovered, captured = clock.tick()
    assert captured == 1
    assert recovered.metadata_health["state"] == "healthy"
    assert sc.codex_accounting_consumed_record().kind == "cold"


def test_846_the_idle_gate_clears_the_armed_key_it_refuses_on(
    ticks, monkeypatch,
):
    """`_tui_source_bundle_can_idle` clears a real carrier's provider key.

    The metadata failure publishes the exact partial/fresh carrier consumed by
    production. The idle predicate must check both providers and clear Codex
    before its broader partial refusal returns; the idle snapshot must then
    rebuild that generation and publish the first healthy result without one
    stale retry interval. No synthetic `availability="ok"` carrier is evidence
    for this production path.
    """
    import _lib_source_retry as retry

    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = ticks.tui
    with monkeypatch.context() as broken:
        _a9_force_leg_failure(broken, source_module, "detail_probe")
        bundle = ticks.tick(prior=None, claude_ingest_failed=True)
    codex = bundle.sources["codex"]
    assert bundle.sources["claude"].availability == "unavailable"
    assert codex.metadata_health["state"] == "transient_read_failure"
    assert codex.metadata_health["retryable"] is True
    assert codex.availability == "partial"

    _decision, armed_codex = retry.plan_partial_retry(
        retry.EMPTY_RETRY_STATE,
        provider="codex",
        cause=("codex_metadata_incomplete",),
        data_version=codex.data_version,
        now=NOW,
    )
    _decision, armed_both = retry.plan_partial_retry(
        armed_codex,
        provider="claude",
        cause=("codex_metadata_incomplete",),
        data_version=bundle.sources["claude"].data_version,
        now=NOW,
    )
    assert set(armed_both) == {"claude", "codex"}, (
        "the fixture must arm both provider keys before testing isolation"
    )
    tui._PARTIAL_RETRY_STATE = armed_both

    # #857: the stamped identity, so the refusal is the carrier's and never
    # missing provenance.
    identity = codex.clock_data["codex_quota_dependency"]
    assert identity is not None, "precondition: a stamped identity"
    assert tui._tui_source_bundle_can_idle(
        bundle, codex_dependency=identity) is False
    assert set(tui._PARTIAL_RETRY_STATE) == {"claude"}, (
        "the idle refusal must clear Codex without disturbing Claude"
    )

    tui._PARTIAL_RETRY_STATE = armed_codex
    prior = dataclasses.replace(
        tui._tui_empty_snapshot(NOW), source_bundle=bundle)
    idle = tui._tui_build_idle_snapshot(
        prior,
        claude_input_identity=tui._tui_read_claude_input_identity(ticks.stats),
        now_utc=NOW,
        precompute_envelope=False,
        runtime_bind=None,
        raw_config={},
        errors=[],
        display_tz_pref_override="utc",
        source_stats_conn=ticks.stats,
        source_display_tz_name="UTC",
        source_display_tz=dt.timezone.utc,
        codex_dependency=identity,
    )
    assert idle.source_bundle is not bundle
    recovered = idle.source_bundle.sources["codex"]
    assert recovered.metadata_health["state"] == "healthy"
    assert recovered.data["projects"]["rows"]
    assert tui._PARTIAL_RETRY_STATE == retry.EMPTY_RETRY_STATE, (
        "the first healthy idle rebuild must not leave stale retry state"
    )


def test_846_a9_the_idle_snapshot_rebuilds_the_transient_generation(
    tmp_path, monkeypatch,
):
    """A9's idle half, over a REAL transient generation.

    The idle tick never calls `reuse_coherent_source_state`: it consults
    `_tui_source_bundle_can_idle` and then republishes through the two clock
    refreshes, so refusing reuse in `_reusable_provider` does not reach it.
    """
    from zoneinfo import ZoneInfo

    harness = _harness(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = harness.tui
    try:
        with monkeypatch.context() as broken:
            _a9_force_leg_failure(broken, source_module, "detail_probe")
            bundle = harness.tick(prior=None)
        codex = bundle.sources["codex"]
        assert codex.metadata_health["state"] == "transient_read_failure"

        prior = dataclasses.replace(
            tui._tui_empty_snapshot(NOW), source_bundle=bundle)
        # #857: the stamped identity, so the refusal is the carrier's and
        # never missing provenance.
        identity = codex.clock_data["codex_quota_dependency"]
        assert identity is not None, "precondition: a stamped identity"
        assert tui._tui_source_bundle_can_idle(
            bundle, codex_dependency=identity) is False, (
            "the idle gate must refuse, or the rebuild branch never runs"
        )
        idle = tui._tui_build_idle_snapshot(
            prior,
            claude_input_identity=tui._tui_read_claude_input_identity(harness.stats),
            now_utc=NOW,
            precompute_envelope=False,
            runtime_bind=None,
            raw_config={},
            errors=[],
            display_tz_pref_override="utc",
            source_stats_conn=harness.stats,
            source_display_tz_name="UTC",
            source_display_tz=ZoneInfo("UTC"),
            codex_dependency=identity,
        )
        assert idle.source_bundle is not bundle, (
            "the rebuild branch must have run: a clock refresh would have "
            "returned the same transient bundle, which is the defect"
        )
        rebuilt = idle.source_bundle.sources["codex"]
        assert rebuilt.metadata_health["state"] == "healthy"
    finally:
        harness.cache.close()
        harness.stats.close()
        tui._tui_reset_partial_retry_state()


def test_857_entering_the_settled_cycle_exception_clears_only_the_codex_key(
    tmp_path, monkeypatch,
):
    """#857: a settled cycle-only generation is admitted to reuse by its OWN
    narrow exception, which bypasses `_tui_retain_refused_partial` — so it must
    clear the Codex key itself. A metadata key armed before the cycle-only
    generation would otherwise still be inside its deadline when a metadata
    partial of the same version recurred, and the recurrence would be RETAINED
    instead of rebuilt. Claude's independent key must survive both legs.
    """
    import _lib_source_retry as retry
    from _lib_dashboard_sources import SourceDashboardWarning

    harness = _harness(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    tui = harness.tui
    try:
        # The only weekly window reset an hour ago: accounting exists, so the
        # build publishes the settled cycle-only generation.
        _install_active_native_cycle(
            monkeypatch, source_module, reset=NOW - dt.timedelta(hours=1),
            root=_cache_root_key(harness.cache))
        bundle = harness.tick(prior=None)
        codex = bundle.sources["codex"]
        assert codex.availability == "partial"
        assert codex.freshness == "fresh"
        assert [w.code for w in codex.warnings] == ["codex_cycle_unavailable"]
        identity = codex.clock_data["codex_quota_dependency"]
        assert identity is not None
        sc = sys.modules["_lib_snapshot_cache"]
        assert identity == sc.codex_quota_dependency_identity(
            harness.cache,
            opened_file=sc.codex_cache_file_identity(
                sc.codex_main_database_path(harness.cache)),
        )
        recurrence = dataclasses.replace(codex, warnings=(SourceDashboardWarning(
            "codex_metadata_incomplete",
            "1 Codex accounting row(s) lack project metadata.", "projects"),))

        def arm_both():
            _decision, armed = retry.plan_partial_retry(
                retry.EMPTY_RETRY_STATE, provider="codex",
                cause=("codex_metadata_incomplete",),
                data_version=codex.data_version, now=NOW)
            _decision, armed = retry.plan_partial_retry(
                armed, provider="claude",
                cause=("codex_metadata_incomplete",),
                data_version=bundle.sources["claude"].data_version, now=NOW)
            assert set(armed) == {"claude", "codex"}
            tui._PARTIAL_RETRY_STATE = armed

        def recurrence_is_retained(at):
            return tui._tui_retain_refused_partial(
                recurrence, provider="codex", now_utc=at,
                data_version=codex.data_version)

        # Non-vacuity: with the old Codex key still armed, the recurrence would
        # be retained inside the deadline rather than rebuilt.
        arm_both()
        assert recurrence_is_retained(NOW + dt.timedelta(seconds=5)) is True

        # The idle leg.
        arm_both()
        assert tui._tui_source_bundle_can_idle(
            bundle, codex_dependency=identity,
            now_utc=NOW + dt.timedelta(seconds=5)) is True
        assert set(tui._PARTIAL_RETRY_STATE) == {"claude"}, (
            "entering the settled exception must clear Codex, and only Codex")
        assert recurrence_is_retained(NOW + dt.timedelta(seconds=10)) is False, (
            "the recurrence must rebuild immediately")

        # The active leg: an exact-version tick keeps the settled generation.
        arm_both()
        monkeypatch.setattr(
            tui, "capture_codex_source_state",
            lambda *_a, **_k: pytest.fail("the settled generation was rebuilt"))
        again = harness.tick(now_utc=NOW + dt.timedelta(seconds=5))
        assert again.sources["codex"].data_version == codex.data_version
        assert set(tui._PARTIAL_RETRY_STATE) == {"claude"}
        assert recurrence_is_retained(NOW + dt.timedelta(seconds=10)) is False
    finally:
        harness.cache.close()
        harness.stats.close()
        tui._tui_reset_partial_retry_state()


def test_tui_refresh_heal_outside_query_scope(tmp_path, monkeypatch):
    """#787 / #861 spec 5.12: the TUI sync thread runs its snapshot build
    narrowed to `query` and the post-query stats heal outside that scope, at
    the thread's own `process` authority. Detects a heal reached under the
    query scope (the replacement engine needs MAINTENANCE, so it would raise
    and the corrupt index would never be healed) and a build or retry that
    reads at the owner's authority instead of `query`."""
    import os
    import pathlib
    import sqlite3
    import threading

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = sys.modules["_cctally_core"]
    cache = sys.modules["_cctally_cache"]
    app = pathlib.Path(core.APP_DIR)
    app.mkdir(parents=True, exist_ok=True)
    os.chmod(app, 0o700)
    with core.establish_authority("process"):
        core.open_db().close()
        cache.open_cache_db().close()
    tui = sys.modules["_cctally_tui"]
    cctally = sys.modules["cctally"]

    def kind():
        a = core.current_authority()
        return a.kind if a is not None else None

    seen: list = []
    real_alerts = cctally._build_alerts_envelope_array

    def alerts(conn, *a, **k):
        seen.append(("build", kind()))
        if len([s for s in seen if s[0] == "build"]) == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_alerts(conn, *a, **k)

    def heal(exc):
        seen.append(("heal", kind()))
        return True

    monkeypatch.setattr(cctally, "_build_alerts_envelope_array", alerts)
    monkeypatch.setattr(tui, "_tui_heal_post_query_stats", heal)
    outcomes: list = []
    built = threading.Event()
    real_build = cctally._tui_build_snapshot

    def build(**kwargs):
        try:
            outcomes.append(real_build(**kwargs))
        except BaseException as exc:  # noqa: BLE001 — recorded, re-raised
            outcomes.append(exc)
            raise
        finally:
            built.set()

    monkeypatch.setattr(cctally, "_tui_build_snapshot", build)
    ref = ns["_SnapshotRef"](tui._tui_empty_snapshot(NOW))
    thread = tui._TuiSyncThread(ref, 60.0, skip_sync=True, now_utc=NOW)
    thread.start()
    try:
        assert built.wait(60), "the TUI sync thread never built"
    finally:
        thread.stop()
    assert len(outcomes) == 1 and not isinstance(outcomes[0], BaseException), (
        outcomes)
    assert seen == [("build", "query"), ("heal", "process"),
                    ("build", "query")], seen
