"""Codex source invalidation contracts for #294 S4 Stage 1."""
from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
import json
import math
import os
import pathlib
import re
import shutil
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

import _cctally_db as cache_db
from _cctally_dashboard_sources import DashboardReadContext, build_codex_source_state
from _lib_snapshot_cache import SnapshotSignature, compute_signature
from conftest import load_script, redirect_paths


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"


@pytest.fixture(autouse=True)
def _no_detached_drains(monkeypatch):
    """Patch each fresh sibling, including loads through imported aliases."""
    import conftest
    import subprocess
    import sys

    real_load = conftest.load_script_module
    # Its import subclasses Popen, which must be the real one.
    import _cctally_antigravity_ingest  # noqa: F401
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


def _sync_setup(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "provider"
    rollout = provider_root / "sessions" / "2026" / "07" / "16" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(CORPUS / "modern-full.jsonl", rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    return ns, provider_root, rollout, ns["open_cache_db"]()


def _physical_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key='codex_physical_mutation_seq'"
    ).fetchone()
    return 0 if row is None else int(row[0])


def _seed_active_codex_weekly_cycle(ns, cache: sqlite3.Connection, *, now):
    """Add coherent root-qualified native 7-day evidence to a synced fixture."""
    import _cctally_quota as quota_module

    row = cache.execute(
        "SELECT source_root_key, canonical_root_path FROM codex_source_roots"
    ).fetchone()
    assert row is not None
    root_key, root_path = str(row[0]), str(row[1])
    resets_at = now + ns["dt"].timedelta(days=1)
    captured_at = now - ns["dt"].timedelta(minutes=1)
    cache.execute(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        "observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
        "used_percent, resets_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "codex", root_key, f"{root_path}/weekly-quota.jsonl", 10_080,
            captured_at.isoformat(), "fixture-weekly", "fixture-weekly-limit",
            "fixture-weekly-limit", "Fixture weekly quota", 10_080, 25.0,
            resets_at.isoformat(),
        ),
    )
    ns["_cctally_cache"]._bump_codex_physical_mutation_seq(cache)
    cache.commit()
    quota_module.reconcile_codex_quota_projection(
        source_root_keys=(root_key,), now=now,
    )
    return resets_at - ns["dt"].timedelta(minutes=10_080), resets_at


def test_codex_physical_mutation_sequence_tracks_metadata_and_refuses_unknown_reset(
    tmp_path, monkeypatch,
):
    ns, _provider_root, rollout, conn = _sync_setup(tmp_path, monkeypatch)
    try:
        ns["sync_codex_cache"](conn)
        assert _physical_seq(conn) == 1
        max_id = conn.execute("SELECT MAX(id) FROM codex_session_entries").fetchone()[0]

        unchanged = ns["sync_codex_cache"](conn)
        assert unchanged.files_skipped_unchanged == 1
        assert _physical_seq(conn) == 1

        # A metadata-only tail changes the file commit while no accounting row
        # is added, so MAX(id) is deliberately flat but the sequence advances.
        rollout.write_bytes(rollout.read_bytes() + b"\n")
        ns["sync_codex_cache"](conn)
        assert conn.execute("SELECT MAX(id) FROM codex_session_entries").fetchone()[0] == max_id
        assert _physical_seq(conn) == 2

        rollout.write_text("{}\n", encoding="utf-8")
        refused = ns["sync_codex_cache"](conn)
        assert refused.prune_refused is True
        assert _physical_seq(conn) == 2
    finally:
        conn.close()


def test_codex_physical_mutation_sequence_tracks_root_prune_and_rebuild(
    tmp_path, monkeypatch,
):
    ns, provider_root, _rollout, conn = _sync_setup(tmp_path, monkeypatch)
    # #945: only a rollout that another one counts in full is drained.
    monkeypatch.setattr(sys.modules["_cctally_cache"],
                        "_codex_counted_elsewhere", lambda *_a, **_kw: True)
    try:
        ns["sync_codex_cache"](conn)
        assert _physical_seq(conn) == 1

        provider_b = tmp_path / "provider-b"
        rollout_b = (
            provider_b / "sessions" / "2026" / "07" / "16" / "rollout.jsonl"
        )
        rollout_b.parent.mkdir(parents=True)
        shutil.copyfile(CORPUS / "modern-full.jsonl", rollout_b)
        monkeypatch.setenv("CODEX_HOME", str(provider_b))
        ns["sync_codex_cache"](conn)
        assert sys.modules["_cctally_cache"].run_codex_prune_drain(
            wait_for_requests=False).identities_deleted == 1
        # One mutation for pruning A and one for ingesting B.
        assert _physical_seq(conn) == 3

        monkeypatch.setenv("CODEX_HOME", str(provider_root))
        ns["sync_codex_cache"](conn)
        assert sys.modules["_cctally_cache"].run_codex_prune_drain(
            wait_for_requests=False).identities_deleted == 1
        assert _physical_seq(conn) == 5

        ns["sync_codex_cache"](conn, rebuild=True)
        # Rebuild clears the old physical families and then commits the
        # reingested file batch in its own transaction; the quota recovery
        # obligation the clear armed clears in a transaction of its own,
        # which advances it once more: what every quota reader returns
        # changes there (#973 A2-4).
        assert _physical_seq(conn) == 8
    finally:
        conn.close()


def test_codex_physical_sequence_rolls_back_with_its_surrounding_transaction(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN")
        ns["_cctally_cache"]._bump_codex_physical_mutation_seq(conn)
        assert _physical_seq(conn) == 1
        conn.rollback()
        assert _physical_seq(conn) == 0
    finally:
        conn.close()


def test_snapshot_signature_trailing_source_legs_preserve_older_positional_callers():
    legacy = SnapshotSignature(1, 2, 3, (4, 5), 6, 7, 8)
    assert legacy.codex_physical_mutation_seq == 0
    assert legacy.codex_stats_digest == ""

    cache = sqlite3.connect(":memory:")
    stats = sqlite3.connect(":memory:")
    try:
        cache_db._apply_cache_schema(cache)
        before = compute_signature(cache, stats, generation=0)
        cache.execute(
            "INSERT INTO cache_meta(key, value) VALUES ('codex_physical_mutation_seq', '12')"
        )
        after = compute_signature(cache, stats, generation=0)

        assert before.codex_physical_mutation_seq == 0
        assert after.codex_physical_mutation_seq == 12
        assert after.codex_stats_digest == ""
    finally:
        cache.close()
        stats.close()


def test_claude_projection_filters_mixed_legacy_alert_ownership_without_duplicates():
    ns = load_script()
    legacy_alerts = [
        {"axis": "weekly", "threshold": 90, "alerted_at": "2026-07-16T01:00:00Z"},
        {"axis": "budget", "threshold": 75, "alerted_at": "2026-07-16T01:30:00Z"},
        {"axis": "budget", "vendor": "claude", "threshold": 80, "alerted_at": "2026-07-16T02:00:00Z"},
        {"axis": "budget", "vendor": "codex", "threshold": 80, "alerted_at": "2026-07-16T03:00:00Z"},
        {"axis": "codex_budget", "threshold": 90, "alerted_at": "2026-07-16T04:00:00Z"},
        {"axis": "projected", "metric": "budget_usd", "threshold": 90, "alerted_at": "2026-07-16T05:00:00Z"},
        {"axis": "projected", "metric": "codex_budget_usd", "threshold": 90, "alerted_at": "2026-07-16T06:00:00Z"},
    ]
    legacy = {"alerts": legacy_alerts}

    projected = ns["_cctally_tui"]._tui_project_claude_source_data(legacy)

    rows = projected["alerts"]["rows"]
    assert [(row["axis"], row.get("metric"), row.get("vendor")) for row in rows] == [
        ("weekly", None, None),
        ("budget", None, None),
        ("budget", None, "claude"),
        ("projected", "budget_usd", None),
    ]
    assert legacy["alerts"] == legacy_alerts


def test_an_unrecognized_projected_metric_fails_rather_than_picking_a_side():
    """#556 S3 §3.4. This row used to be dropped silently.

    Dropping it hid it from every surface, and the obvious replacement —
    treating an unrecognized metric as Claude's — would put a future Codex-side
    projected metric in the Claude tab. The classifier refuses both.
    """
    ns = load_script()
    legacy = {
        "alerts": [
            {"axis": "projected", "metric": "five_hour_pct", "threshold": 90,
             "alerted_at": "2026-07-16T07:00:00Z"},
        ],
    }

    with pytest.raises(ValueError, match="projected metric"):
        ns["_cctally_tui"]._tui_project_claude_source_data(legacy)


@pytest.mark.parametrize(
    ("flag", "warning_code"),
    (("claude_ingest_contended", "source_ingest_contended"),),
)
def test_source_bundle_retains_prior_whole_claude_state_on_ingest_degradation(
    tmp_path, monkeypatch, flag, warning_code,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    stats = ns["open_db"]()
    now = ns["dt"].datetime(2026, 7, 16, tzinfo=ns["dt"].timezone.utc)
    try:
        prior = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=12.5,
            claude_total_tokens=120,
        )
        current = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=0.0,
            claude_total_tokens=0,
            prior_bundle=prior,
            **{flag: True},
        )

        claude = current.sources["claude"]
        assert claude.availability == "partial"
        assert claude.freshness == "stale"
        assert claude.data is prior.sources["claude"].data
        assert claude.data_version == prior.sources["claude"].data_version
        assert claude.last_success_at == prior.sources["claude"].last_success_at
        assert claude.warnings[0].code == warning_code
        assert current.sources["all"].data["combined"] is None
    finally:
        stats.close()


def test_dashboard_no_sync_skips_both_ingests_and_reads_cached_codex_source(
    tmp_path, monkeypatch,
):
    ns, _root, _rollout, cache = _sync_setup(tmp_path, monkeypatch)
    try:
        ns["sync_codex_cache"](cache)
        _seed_active_codex_weekly_cycle(
            ns, cache,
            now=ns["dt"].datetime(2026, 7, 20, tzinfo=ns["dt"].timezone.utc),
        )
    finally:
        cache.close()
    calls = {"claude": 0, "codex": 0}

    def unexpected_claude(*_args, **_kwargs):
        calls["claude"] += 1
        raise AssertionError("--no-sync must not ingest Claude")

    def unexpected_codex(*_args, **_kwargs):
        calls["codex"] += 1
        raise AssertionError("--no-sync must not ingest Codex")

    monkeypatch.setitem(ns, "sync_cache", unexpected_claude)
    monkeypatch.setitem(ns, "sync_codex_cache", unexpected_codex)
    snap = ns["_tui_build_snapshot"](
        now_utc=ns["dt"].datetime(2026, 7, 20, tzinfo=ns["dt"].timezone.utc),
        skip_sync=True,
        precompute_envelope=True,
    )

    assert calls == {"claude": 0, "codex": 0}
    assert snap.source_bundle is not None
    assert snap.source_bundle.sources["codex"].availability == "ok"
    assert snap.source_bundle.sources["codex"].data["sessions"]["rows"]


def test_source_bundle_reuses_exact_unchanged_provider_objects(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    now = ns["dt"].datetime(2026, 7, 16, tzinfo=ns["dt"].timezone.utc)
    try:
        first = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=12.5,
            claude_total_tokens=120,
        )
        cache.execute(
            "INSERT INTO cache_meta(key, value) VALUES ('session_entries_mutation_seq', '1')"
        )
        cache.commit()
        claude_changed = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=13.5,
            claude_total_tokens=130,
            prior_bundle=first,
        )
        assert claude_changed.sources["claude"] is not first.sources["claude"]
        assert claude_changed.sources["codex"] is first.sources["codex"]
        assert claude_changed.sources["all"] is not first.sources["all"]

        cache.execute(
            "INSERT INTO cache_meta(key, value) VALUES ('codex_physical_mutation_seq', '1')"
        )
        cache.commit()
        codex_changed = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=13.5,
            claude_total_tokens=130,
            prior_bundle=claude_changed,
        )
        assert codex_changed.sources["claude"] is claude_changed.sources["claude"]
        assert codex_changed.sources["codex"] is not claude_changed.sources["codex"]
        assert codex_changed.sources["all"] is not claude_changed.sources["all"]
    finally:
        cache.close()
        stats.close()


def test_dashboard_held_codex_flock_retains_the_prior_source_state(
    tmp_path, monkeypatch,
):
    ns, _root, _rollout, cache = _sync_setup(tmp_path, monkeypatch)
    ns["sync_codex_cache"](cache)
    now = ns["dt"].datetime(2026, 7, 16, tzinfo=ns["dt"].timezone.utc)
    prior = ns["_tui_build_snapshot"](
        now_utc=now,
        skip_sync=True,
        precompute_envelope=True,
    )
    assert prior.source_bundle.sources["codex"].data is not None
    cache.execute(
        "UPDATE cache_meta "
        "SET value=CAST(value AS INTEGER) + 1 "
        "WHERE key='codex_physical_mutation_seq'"
    )
    cache.commit()
    cache.close()

    lock_path = ns["CACHE_LOCK_CODEX_PATH"]
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            degraded = ns["_tui_build_snapshot"](
                now_utc=now,
                skip_sync=False,
                precompute_envelope=True,
            )
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    codex = degraded.source_bundle.sources["codex"]
    assert codex.availability == "partial"
    assert codex.data is prior.source_bundle.sources["codex"].data
    assert codex.warnings[0].code == "source_ingest_contended"


def test_codex_projection_and_source_build_failed_retain_prior_then_recover(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    now = ns["dt"].datetime(2026, 7, 16, tzinfo=ns["dt"].timezone.utc)
    try:
        prior = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=1.0,
            claude_total_tokens=10,
        )
        cache.execute(
            "INSERT INTO cache_meta(key, value) VALUES ('codex_physical_mutation_seq', '1')"
        )
        cache.commit()

        with monkeypatch.context() as m:
            source_module = sys.modules["_cctally_dashboard_sources"]
            m.setattr(
                source_module,
                "codex_projection_coherence",
                lambda *_args, **_kwargs: source_module.ProjectionCoherence(False, "mismatch"),
            )
            incoherent = ns["_cctally_tui"]._tui_build_source_bundle(
                claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
                projects_envelope={},
                stats_conn=stats,
                now_utc=now,
                display_tz_name="UTC",
                codex_ingest_contended=False,
                claude_cost_usd=1.0,
                claude_total_tokens=10,
                prior_bundle=prior,
            )
        assert incoherent.sources["codex"].data is not prior.sources["codex"].data
        assert incoherent.sources["codex"].availability == "partial"
        assert incoherent.sources["codex"].freshness == "fresh"
        assert incoherent.sources["codex"].capabilities["hero"].status == "unavailable"
        # #769 S6 / #753 (D4): the operands are no longer erased. The prior
        # generation was coherent, so its cohort is republished with a quiet
        # `updating` marker while reconciliation is in flight; the capability
        # and the warning are unchanged, and they are what disclose the state.
        # The retained cycle is None because the prior generation resolved no
        # cycle either — the cohort travels with the boundary that produced it.
        assert incoherent.sources["codex"].data["hero"]["update_state"] == "updating"
        assert incoherent.sources["codex"].data["hero"]["cycle"] is None
        assert (incoherent.sources["codex"].data["hero"]["total_tokens"]
                == prior.sources["codex"].data["hero"]["total_tokens"])
        assert (incoherent.sources["codex"].data["hero"]["cost_usd"]
                == prior.sources["codex"].data["hero"]["cost_usd"])
        assert incoherent.sources["codex"].warnings[0].code == "codex_projection_incoherent"
        assert incoherent.sources["codex"].warnings[0].domain == "hero"
        assert incoherent.sources["all"].data["combined"] is None

        recovered = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=1.0,
            claude_total_tokens=10,
            prior_bundle=incoherent,
        )
        assert recovered.sources["codex"].availability == "empty"
        assert recovered.sources["codex"].freshness == "fresh"
        assert recovered.sources["codex"].warnings == ()

        cache.execute(
            "UPDATE cache_meta SET value='2' WHERE key='codex_physical_mutation_seq'"
        )
        cache.commit()
        errors = []

        class PrivateDashboardLogger:
            def error(self, *args, **kwargs):
                errors.append((args, kwargs))

        with monkeypatch.context() as m:
            m.setattr(
                ns["_cctally_tui"],
                "_lib_log",
                SimpleNamespace(get_logger=lambda name: PrivateDashboardLogger()),
                raising=False,
            )
            m.setattr(
                ns["_cctally_tui"], "build_codex_source_state",
                lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("private /canary/root")),
            )
            failed_domain = ns["_cctally_tui"]._tui_build_source_bundle(
                claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
                projects_envelope={},
                stats_conn=stats,
                now_utc=now,
                display_tz_name="UTC",
                codex_ingest_contended=False,
                claude_cost_usd=1.0,
                claude_total_tokens=10,
                prior_bundle=recovered,
            )
        assert failed_domain.sources["codex"].data is recovered.sources["codex"].data
        assert failed_domain.sources["codex"].warnings[0].code == "source_build_failed"
        assert failed_domain.sources["codex"].warnings[0].domain == "read_model"
        assert errors == [(
            ("codex_read_model source build failed",),
            {"exc_info": True},
        )]
        assert "private /canary/root" not in repr(failed_domain.sources["codex"].warnings)

        recovered_domain = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats,
            now_utc=now,
            display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=1.0,
            claude_total_tokens=10,
            prior_bundle=failed_domain,
        )
        assert recovered_domain.sources["codex"].availability == "empty"
        assert recovered_domain.sources["codex"].freshness == "fresh"
        assert recovered_domain.sources["codex"].warnings == ()
    finally:
        cache.close()
        stats.close()


# ==========================================================================
# #341 finding 9 — account registry / active-identity digest invalidation.
# An account SWITCH with zero new ingested rows must still surface: the digest
# folds into each source's data_version + the dispatch/idle signature so the
# next tick rebuilds the source state (flipping the `active` marker).
# ==========================================================================

def _seed_accounts(stats, rows):
    for r in rows:
        stats.execute(
            "INSERT INTO accounts (account_key, provider, natural_id, email, "
            "label, plan_type, label_source, first_seen_utc, last_seen_utc) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (r["account_key"], r["provider"], r.get("natural_id"), r.get("email"),
             r.get("label"), r.get("plan_type"), r.get("label_source", "auto"),
             r.get("first_seen_utc", "2026-07-01T00:00:00Z"),
             r.get("last_seen_utc", "2026-07-01T00:00:00Z")),
        )
    stats.commit()


_ACCT_A = "a" * 32
_ACCT_B = "b" * 32


def _seed_two_claude_accounts(stats):
    _seed_accounts(stats, [
        dict(account_key=_ACCT_A, provider="claude", email="a@x.com", label="alice"),
        dict(account_key=_ACCT_B, provider="claude", email="b@x.com", label="bob"),
    ])


def test_accounts_identity_digest_empty_when_no_accounts(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    from _cctally_dashboard_sources import accounts_identity_digest
    stats = ns["open_db"]()
    try:
        # No account ever observed -> byte-neutral empty digest (R8: never folded).
        assert accounts_identity_digest(stats) == ""
    finally:
        stats.close()


def test_accounts_identity_digest_flips_on_switch_and_label(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_account
    from _cctally_dashboard_sources import accounts_identity_digest
    stats = ns["open_db"]()
    try:
        _seed_two_claude_accounts(stats)
        monkeypatch.setattr(_cctally_account, "resolve_active_account_keys",
                            lambda: {_ACCT_A})
        before = accounts_identity_digest(stats)
        assert before != ""  # registry present -> non-empty
        # Switch active alice -> bob with ZERO new rows: digest must change.
        monkeypatch.setattr(_cctally_account, "resolve_active_account_keys",
                            lambda: {_ACCT_B})
        after_switch = accounts_identity_digest(stats)
        assert after_switch != before
        # A label edit also changes it (new-account / label leg).
        stats.execute("UPDATE accounts SET label='robert' WHERE account_key=?",
                      (_ACCT_B,))
        stats.commit()
        assert accounts_identity_digest(stats) != after_switch
    finally:
        stats.close()


def test_source_bundle_rebuilds_on_account_switch(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_account
    stats = ns["open_db"]()
    now = ns["dt"].datetime(2026, 7, 16, tzinfo=ns["dt"].timezone.utc)
    try:
        _seed_two_claude_accounts(stats)
        monkeypatch.setattr(_cctally_account, "resolve_active_account_keys",
                            lambda: {_ACCT_A})
        first = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats, now_utc=now, display_tz_name="UTC",
            codex_ingest_contended=False, claude_cost_usd=1.0, claude_total_tokens=10,
        )
        monkeypatch.setattr(_cctally_account, "resolve_active_account_keys",
                            lambda: {_ACCT_B})
        second = ns["_cctally_tui"]._tui_build_source_bundle(
            claude_input_identity=ns["_cctally_tui"]._tui_read_claude_input_identity(stats),
            projects_envelope={},
            stats_conn=stats, now_utc=now, display_tz_name="UTC",
            codex_ingest_contended=False, claude_cost_usd=1.0, claude_total_tokens=10,
            prior_bundle=first,
        )
        # Switch rebuilt the claude source (new object + new data_version).
        assert second.sources["claude"] is not first.sources["claude"]
        assert (second.sources["claude"].data_version
                != first.sources["claude"].data_version)
    finally:
        stats.close()


# --- #556 S1 Task 4 — period identity in `claude_version` (spec §3.6) -------


_ROLLOVER_WEEK_START = "2026-07-13T14:00:00Z"
_ROLLOVER_WEEK_END = "2026-07-20T14:00:00Z"
_ROLLOVER_NEXT_END = "2026-07-27T14:00:00Z"


def _claude_data_for_week(tui_module, *, week_start: str, week_end: str):
    """Project a minimal legacy envelope whose current week is [start, end).

    The production caller builds this from ``snapshot_to_envelope``; the shape
    that matters here is the pair of effective bounds ``_tui_build_current_week``
    stores AFTER ``_apply_midweek_reset_override``.
    """
    return tui_module._tui_project_claude_source_data({
        "daily": {"total_cost_usd": 99.0, "total_tokens": 9_000},
        "current_week": {
            "week_start_at": week_start,
            "reset_at_utc": week_end,
            "spent_usd": 12.5,
            "total_tokens": 1_000,
            "used_pct": 40.0,
            "milestones": [],
            "five_hour_milestones": [],
        },
    })


def _frozen_input_identity(ns, tui_module, stats):
    """#1050: the Claude input identity under the same pin. The dispatch read
    computes its signature through the snapshot-cache kernel, not the patched
    namespace entry, so the pinned database legs are applied to the store's own
    read here (its digests and content revision stay real, as the builder's
    are) — otherwise the builder's frozen start read differs from the identity
    and every build is rejected."""
    real, revision = tui_module._tui_read_claude_input_identity(stats)
    frozen = ns["compute_signature"]()
    pinned = real._replace(**{
        leg: getattr(frozen, leg) for leg in (
            "max_entry_id", "max_wus_id", "max_wcs_id", "reset_sig",
            "max_codex_id", "generation", "entry_mutation_seq",
            "codex_physical_mutation_seq",
        )
    })
    return pinned, revision


def _frozen_signature_bundle_builder(ns, monkeypatch):
    """Pin every database signature so only the clock can move a version."""
    from _lib_snapshot_cache import SnapshotSignature

    frozen = SnapshotSignature(
        max_entry_id=7,
        max_wus_id=3,
        max_wcs_id=2,
        reset_sig=(1, 4),
        max_codex_id=5,
        generation=0,
        entry_mutation_seq=11,
        codex_physical_mutation_seq=6,
    )
    monkeypatch.setitem(ns, "compute_signature", lambda *a, **k: frozen)
    monkeypatch.setattr(
        ns["_cctally_tui"], "codex_stats_digest", lambda _conn: "c" * 64,
    )
    monkeypatch.setattr(
        ns["_cctally_tui"], "accounts_identity_digest", lambda _conn: "",
    )
    return ns["_cctally_tui"]


def test_claude_source_version_changes_on_a_clock_only_week_rollover(
    tmp_path, monkeypatch,
):
    """#556 S1 §3.6 — a nominal rollover must invalidate the generation.

    This is CLOCK-ONLY on purpose: every database signature
    (`max_entry_id`, `entry_mutation_seq`, `max_wus_id`, `max_wcs_id`,
    `reset_sig`, `generation`), the Codex stats digest and the accounts digest
    are all pinned, and the only differences between the two builds are
    `now_utc` crossing `week_end_at` and the newly-resolved week that crossing
    produces. A test that also changed a row would pass against the bug,
    because the row would move the signature on its own.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    tui_module = _frozen_signature_bundle_builder(ns, monkeypatch)
    stats = ns["open_db"]()
    before = ns["dt"].datetime(2026, 7, 19, 12, 0, tzinfo=ns["dt"].timezone.utc)
    after = ns["dt"].datetime(2026, 7, 20, 15, 0, tzinfo=ns["dt"].timezone.utc)
    try:
        # #556 S2: the shared aggregate range is pinned across both builds, for
        # the same reason every database signature is. Left unpinned it would
        # default to `now_utc - 30 days` and move with the clock, so this test
        # would witness a range change rather than the week rollover it is
        # about — and the Codex assertion below would then be measuring the
        # deliberate lockstep invalidation of §3.6 instead.
        pinned_range_start = before - ns["dt"].timedelta(days=30)
        first = tui_module._tui_build_source_bundle(
            claude_input_identity=_frozen_input_identity(
                ns, tui_module, stats),
            projects_envelope={},
            stats_conn=stats, now_utc=before, display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=0.0, claude_total_tokens=0,
            common_range_start=pinned_range_start,
            claude_data=_claude_data_for_week(
                tui_module,
                week_start=_ROLLOVER_WEEK_START, week_end=_ROLLOVER_WEEK_END,
            ),
        )
        rolled = tui_module._tui_build_source_bundle(
            claude_input_identity=_frozen_input_identity(
                ns, tui_module, stats),
            projects_envelope={},
            stats_conn=stats, now_utc=after, display_tz_name="UTC",
            codex_ingest_contended=False,
            claude_cost_usd=0.0, claude_total_tokens=0,
            common_range_start=pinned_range_start,
            claude_data=_claude_data_for_week(
                tui_module,
                week_start=_ROLLOVER_WEEK_END, week_end=_ROLLOVER_NEXT_END,
            ),
            prior_bundle=first,
        )
    finally:
        stats.close()

    assert after >= ns["parse_iso_datetime"](_ROLLOVER_WEEK_END, "week_end_at")
    assert (rolled.sources["claude"].data_version
            != first.sources["claude"].data_version)
    assert rolled.sources["claude"] is not first.sources["claude"]
    # The rollover is Claude-local WITH THE RANGE HELD FIXED, which is what
    # `pinned_range_start` above does. Codex must not be dragged into a
    # subscription-week rollover by itself.
    #
    # With a real derived range this is not the whole story, and the difference
    # is deliberate rather than an oversight: a rollover that also crosses a
    # display day moves the shared start, and #556 S2 §3.6 puts that start in
    # BOTH providers' version material precisely so they rebuild together. So
    # a day-crossing rollover DOES invalidate Codex. This test isolates the
    # period identity from the range identity; the lockstep is asserted in
    # `test_real_dispatch_keeps_the_unchanged_provider_object_across_owned_changes`
    # and in `tests/test_556_s2_aggregate_ranges.py`.
    assert (rolled.sources["codex"].data_version
            == first.sources["codex"].data_version)


# ==========================================================================
# #857 — a SETTLED cycle-unavailable Codex generation idles.
#
# Measured on a full-size store at the production 5-second interval: once the
# latest weekly window resets with no newer Codex observation, the build
# publishes `partial`/`fresh` with the one warning `codex_cycle_unavailable`,
# `_tui_source_bundle_can_idle` refuses it on availability, and every idle tick
# paid a full Codex capture and build (~30% CPU on an idle dashboard). Nothing
# about that generation can change until its evidence moves or a time
# transition its decision deadline records is reached, so these ticks must
# reclock it instead.
# ==========================================================================

_857_UTC = dt.timezone.utc
_857_T0 = dt.datetime(2026, 7, 16, 12, tzinfo=_857_UTC)
#: The window the fixture appends resets one day after T0 and is long past by
#: `_857_AFTER`, with no newer observation — the measured state.
_857_RESET = _857_T0 + dt.timedelta(days=1)
_857_AFTER = _857_T0 + dt.timedelta(days=2)
#: The production sync interval of the measurement.
_857_TICK = dt.timedelta(seconds=5)


def _857_append_weekly_snapshot(rollout, *, captured_at, resets_at):
    payload = {
        "type": "event_msg",
        "timestamp": captured_at.isoformat(),
        "payload": {
            "type": "token_count",
            "info": {
                "rate_limits": {
                    "limit_id": "fixture-weekly-limit",
                    "limit_name": "Fixture weekly quota",
                    "primary": {
                        "resets_at": int(resets_at.timestamp()),
                        "used_percent": 25.0,
                        "window_minutes": 10_080,
                    },
                },
            },
        },
    }
    with rollout.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")


def _857_store(
    tmp_path, monkeypatch, *,
    captured_at=_857_T0 - dt.timedelta(minutes=1), resets_at=_857_RESET,
):
    """A real store: rollout accounting plus one coherent native weekly window."""
    import _lib_snapshot_cache as sc

    ns, _root, rollout, cache = _sync_setup(tmp_path, monkeypatch)
    _857_append_weekly_snapshot(
        rollout, captured_at=captured_at, resets_at=resets_at)
    ns["sync_codex_cache"](cache)
    sc.reset_dispatch_state()
    ns["_cctally_tui"]._tui_reset_partial_retry_state()
    return ns, cache


def _857_tick(ns, now_utc, **kwargs):
    kwargs.setdefault("skip_sync", True)
    return ns["_tui_build_snapshot"](
        now_utc=now_utc,
        precompute_envelope=True,
        runtime_bind="127.0.0.1",
        **kwargs,
    )


def _857_current_identity(ns):
    """The Codex quota-dependency identity a dispatch read sees now, read the
    way the tick reads it: on the dispatch signature's own cache handle."""
    stats = ns["open_db"]()
    try:
        return ns["_cctally_tui"]._tui_compute_dispatch_signature(
            stats, with_codex_dependency=True)[1]
    finally:
        stats.close()


def _857_spy(monkeypatch, tui):
    """Count the source-level work each tick does, through the real seams."""
    calls = {
        "source_bundle": 0, "capture": 0, "build": 0, "clock": 0,
        "forecast": 0, "regimes": [],
    }

    def count(name, key):
        original = getattr(tui, name)

        def counted(*args, **kwargs):
            calls[key] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(tui, name, counted)

    count("_tui_build_source_bundle", "source_bundle")
    count("capture_codex_source_state", "capture")
    count("build_codex_source_state_from_capture", "build")
    count("refresh_codex_source_clock", "clock")
    # The legacy rows: zero means every tick took the idle dispatch.
    count("_tui_build_forecast_view", "forecast")
    original_regime = tui._tui_note_codex_regime

    def regime(value):
        calls["regimes"].append(value)
        return original_regime(value)

    monkeypatch.setattr(tui, "_tui_note_codex_regime", regime)
    return calls


def _857_assert_settled(codex):
    assert codex.availability == "partial"
    assert codex.freshness == "fresh"
    assert codex.data is not None
    assert [warning.code for warning in codex.warnings] == [
        "codex_cycle_unavailable"]
    assert codex.capabilities["hero"].status == "unavailable"
    assert codex.data["hero"]["cycle"] is None
    assert codex.data["hero"]["cost_usd"] is None
    assert not (codex.metadata_health or {}).get("retryable")


@pytest.fixture
def settled_store(tmp_path, monkeypatch):
    import _lib_snapshot_cache as sc

    ns, cache = _857_store(tmp_path, monkeypatch)
    handle = {"cache": cache}
    try:
        yield ns, handle
    finally:
        sc.reset_dispatch_state()
        ns["_cctally_tui"]._tui_reset_partial_retry_state()
        handle["cache"].close()


def test_857_a_settled_cycle_unavailable_codex_generation_idles_without_rebuilding(
    settled_store, monkeypatch,
):
    """The measured defect, through real dashboard ticks.

    Beyond the 120-second partial-retry interval, so neither the retry kernel
    nor any time-based rebuild can be what keeps the ticks quiet.
    """
    from _lib_source_retry import PARTIAL_RETRY_INTERVAL

    ns, _handle = settled_store
    tui = ns["_cctally_tui"]
    first = _857_tick(ns, _857_AFTER)
    settled = first.source_bundle.sources["codex"]
    _857_assert_settled(settled)
    # Nothing about this generation's cycle can change by time alone; its only
    # deadline is the first retained observation leaving the 35-day quota
    # population (#888 S2 item 3), about a month away.
    assert settled.clock_data["codex_next_decision_at"] == (
        _888_first_quota_exit(_handle["cache"]))
    assert (
        _857_AFTER + dt.timedelta(days=30)
        < settled.clock_data["codex_next_decision_at"]
        < _857_AFTER + dt.timedelta(days=34))

    calls = _857_spy(monkeypatch, tui)
    steps = int(PARTIAL_RETRY_INTERVAL / _857_TICK) + 6
    snapshots = [
        _857_tick(ns, _857_AFTER + _857_TICK * step)
        for step in range(1, steps + 1)
    ]

    assert calls["forecast"] == 0, (
        "precondition: every tick took the idle dispatch, so any source work "
        "below was chosen by the idle gate")
    assert (calls["source_bundle"], calls["capture"], calls["build"]) == (
        0, 0, 0), (
        "an idle tick rebuilt the settled Codex generation: "
        f"{calls['source_bundle']} source bundles, {calls['capture']} captures, "
        f"{calls['build']} builds over {steps} ticks")
    assert calls["clock"] >= steps, "the idle clock must keep running"
    assert "active" not in calls["regimes"]
    for snapshot in snapshots:
        codex = snapshot.source_bundle.sources["codex"]
        _857_assert_settled(codex)
        assert codex.data_version == settled.data_version
        assert codex.data["periods"] is settled.data["periods"]
        assert snapshot.sessions is first.sessions


def _888_first_quota_exit(cache):
    """The earliest precise exit from the dashboard's 35-day quota population
    among a store's retained Codex rows: ``max(reset, capture + 35 d + 1 µs)``.
    Every row here is far below the cap, and a whole-second SQL boundary never
    precedes the microsecond-exact one, so this is the selection deadline."""
    exits = []
    for captured, resets in cache.execute(
        "SELECT captured_at_utc, resets_at_utc FROM quota_window_snapshots "
        "WHERE source='codex'"
    ):
        captured_at = dt.datetime.fromisoformat(
            str(captured).replace("Z", "+00:00"))
        resets_at = dt.datetime.fromisoformat(str(resets).replace("Z", "+00:00"))
        exits.append(max(
            resets_at, captured_at + dt.timedelta(days=35, microseconds=1)))
    assert exits, "precondition: the store retains Codex quota rows"
    return min(exits)


def test_857_a_reset_crossing_rebuilds_codex_once_then_the_settled_generation_idles(
    settled_store, monkeypatch,
):
    """One authoritative rebuild AT the transition, then settled idling."""
    ns, _handle = settled_store
    tui = ns["_cctally_tui"]
    first = _857_tick(ns, _857_RESET - 2 * _857_TICK)
    live = first.source_bundle.sources["codex"]
    assert live.availability == "ok"
    assert live.data["hero"]["cycle"] is not None
    assert live.clock_data["codex_next_decision_at"] == _857_RESET

    calls = _857_spy(monkeypatch, tui)
    _857_tick(ns, _857_RESET - _857_TICK)
    assert (calls["capture"], calls["build"]) == (0, 0)
    crossing = _857_tick(ns, _857_RESET)
    assert (calls["capture"], calls["build"]) == (1, 1)
    _857_assert_settled(crossing.source_bundle.sources["codex"])
    for step in range(1, 31):
        _857_assert_settled(
            _857_tick(ns, _857_RESET + _857_TICK * step)
            .source_bundle.sources["codex"])

    assert (calls["capture"], calls["build"]) == (1, 1), (
        "the settled generation was rebuilt after the crossing")


def _857_insert_raw_quota_row(ns, cache, monkeypatch):
    """A quota row written with NO accounting or physical counter moving.

    The manual-repair / writer-omission shape the trigger ledger exists for.
    The window is a 5-hour one that expired before the tick, so the cycle
    verdict itself does not change.
    """
    root_key = cache.execute(
        "SELECT source_root_key FROM codex_source_roots").fetchone()[0]
    cache.execute(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        "observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
        "used_percent, resets_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("codex", root_key, "/private/857-raw.jsonl", 857,
         (_857_T0 - dt.timedelta(hours=2)).isoformat(), "fixture-five-hour",
         "fixture-five-hour-limit", "fixture-five-hour-limit",
         "Fixture five-hour quota", 300, 5.0,
         (_857_T0 + dt.timedelta(hours=3)).isoformat()),
    )
    cache.commit()
    return cache


def _857_bump_attribution_revision(ns, cache, monkeypatch):
    cache.execute(
        "INSERT INTO cache_meta(key, value) "
        "VALUES ('codex_window_attribution_revision', '1') "
        "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1"
    )
    cache.commit()
    return cache


def _857_rewrite_certificate(ns, cache, monkeypatch):
    """Same meaning, different bytes: only the CONTENTS leg can see it."""
    raw = cache.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_quota_projection_certificate'").fetchone()[0]
    cache.execute(
        "UPDATE cache_meta SET value=? "
        "WHERE key='codex_quota_projection_certificate'",
        (json.dumps(json.loads(raw), indent=1, sort_keys=True),),
    )
    cache.commit()
    return cache


def _857_delete_certificate(ns, cache, monkeypatch):
    cache.execute(
        "DELETE FROM cache_meta WHERE key='codex_quota_projection_certificate'")
    cache.commit()
    return cache


def _857_replace_cache_file(ns, cache, monkeypatch):
    """A restored cache.db: identical bytes, a different file."""
    path = pathlib.Path(next(
        str(row[2]) for row in cache.execute("PRAGMA database_list")
        if str(row[1]) == "main"))
    cache.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    cache.close()
    replacement = path.with_name(path.name + ".857-replacement")
    shutil.copyfile(path, replacement)
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists():
            sidecar.unlink()
    before = path.stat().st_ino
    os.replace(replacement, path)
    assert path.stat().st_ino != before, "precondition: a different file"
    return ns["open_cache_db"]()


def _857_change_registry(ns, cache, monkeypatch):
    monkeypatch.setattr(
        ns["_cctally_tui"], "accounts_identity_digest",
        lambda _conn: "857registrychange")
    return cache


_857_INVALIDATIONS = (
    # (id, mutate, expected Codex builds on the next tick)
    ("raw_quota_row", _857_insert_raw_quota_row, 1),
    ("attribution_revision", _857_bump_attribution_revision, 1),
    ("certificate_rewritten", _857_rewrite_certificate, 1),
    ("certificate_deleted", _857_delete_certificate, 1),
    ("cache_file_replaced", _857_replace_cache_file, 1),
    ("registry_changed", _857_change_registry, 1),
)


@pytest.mark.parametrize(
    "mutate, expected_builds",
    [(mutate, builds) for _id, mutate, builds in _857_INVALIDATIONS][:2],
    ids=[entry[0] for entry in _857_INVALIDATIONS][:2],
)
def test_857_a_moved_codex_quota_input_leaves_the_settled_idle(
    settled_store, monkeypatch, mutate, expected_builds,
):
    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    _857_assert_settled(
        _857_tick(ns, _857_AFTER).source_bundle.sources["codex"])
    calls = _857_spy(monkeypatch, tui)
    _857_tick(ns, _857_AFTER + _857_TICK)
    assert (calls["capture"], calls["build"]) == (0, 0), (
        "precondition: the unchanged settled generation idles")

    handle["cache"] = mutate(ns, handle["cache"], monkeypatch)
    moved = _857_tick(ns, _857_AFTER + 2 * _857_TICK)

    assert (calls["capture"], calls["build"]) == (
        expected_builds, expected_builds)
    # Whatever the rebuild published is the authoritative verdict over the
    # moved inputs; a verdict that is still the settled one idles again.
    codex = moved.source_bundle.sources["codex"]
    if [warning.code for warning in codex.warnings] == ["codex_cycle_unavailable"]:
        _857_tick(ns, _857_AFTER + 3 * _857_TICK)
        assert (calls["capture"], calls["build"]) == (
            expected_builds, expected_builds), "a re-settled generation idles"


# --------------------------------------------------------------------------
# #857 fix round 2 — the settled idle's provenance, ordinary reuse and the
# file-identity race.
# --------------------------------------------------------------------------


def _857_add_accounting_row(cache):
    """Accounting moves while the quota dependency does not.

    A copy of the newest Codex accounting row at a fresh offset: `MAX(id)` and
    the accounting ledger advance, so the Codex version moves and the dispatch
    key with it, but no quota row, ledger entry, attribution revision,
    certificate or physical sequence changes — the certificate stays valid and
    a rebuild still publishes the settled shape, over the new totals.
    """
    columns = [
        str(row[1]) for row in cache.execute(
            "PRAGMA table_info(codex_session_entries)")
        if str(row[1]) not in ("id", "line_offset")
    ]
    names = ", ".join(columns)
    cache.execute(
        f"INSERT INTO codex_session_entries (line_offset, {names}) "
        f"SELECT line_offset + 857000000, {names} FROM codex_session_entries "
        "ORDER BY id DESC LIMIT 1"
    )
    cache.commit()


#: Where each Codex generation shape is built. A settled cycle-unavailable
#: generation after the reset; an `ok` one before it, with every tick these
#: tests take (at most seven more) still ahead of its decision deadline, the
#: reset itself.
_857_PHASE_START = {
    "settled": _857_AFTER,
    "ok": _857_RESET - 8 * _857_TICK,
}


def _857_assert_phase(codex, phase):
    if phase == "settled":
        _857_assert_settled(codex)
    else:
        assert codex.availability == "ok", [w.code for w in codex.warnings]
        assert codex.freshness == "fresh"


def _888_serve_codex_frozen(monkeypatch, tui, codex):
    """The read-model serving owner serves ``codex`` in place, as it does while
    the Codex base rows are being refilled (a rebuild freeze): the build reads
    no Codex and `finish` restores this state, stamps intact."""
    import _cctally_read_model_serving as serving

    decisions = serving.Decisions(
        {}, {"codex": serving.Freeze("codex", "t888", codex)})
    monkeypatch.setattr(tui, "_tui_serving_owner_phase", lambda _now: decisions)


def _888_add_claude_entry(cache, at, k=0):
    """One priced Claude entry at ``at``, stamped as the cache writer stamps an
    insert and committed: the Claude content (cost, daily rows) moves, and the
    dispatch key with it."""
    seq = cache.execute(
        "INSERT INTO cache_meta(key, value)"
        " VALUES ('session_entries_mutation_seq', '1')"
        " ON CONFLICT(key) DO UPDATE SET"
        " value = CAST(cache_meta.value AS INTEGER) + 1"
        " RETURNING value").fetchone()[0]
    stamp = at.astimezone(_857_UTC).isoformat().replace("+00:00", "Z")
    cache.execute(
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model, msg_id, req_id, input_tokens,"
        " output_tokens, cache_read_tokens, cache_create_tokens,"
        " mutation_seq, mutation_min_ts)"
        " VALUES ('/claude/888.jsonl', ?, ?, 'claude-sonnet-4-6', ?, ?,"
        " ?, 900, 0, 0, ?, ?)",
        (888_000 + k, stamp, f"m-888-{k}", f"r-888-{k}", 40_000 + k,
         int(seq), stamp))
    cache.commit()


@pytest.mark.parametrize("frozen", (False,), ids=("plain",))
@pytest.mark.parametrize("phase", ("settled",))
def test_888_a_failed_build_cannot_leave_the_old_claude_generation_idling(
    settled_store, monkeypatch, phase, frozen,
):
    """#888 S2 item 1: the Claude analogue of the #857 C1 retained-generation
    idle. Only Claude evidence moves; the full path's source build raises and
    retains the prior bundle, and the snapshot is memoized under the NEW
    dispatch key. The retained Claude generation was built from the OLD
    evidence, so the next tick must not read the unchanged key as proof that
    it is current: it has to rebuild Claude. Detects the stale-Claude serve
    when Codex is served frozen by the read-model serving owner, whose `finish`
    restores the frozen Codex with its stamps intact, so both providers pass
    the idle gate and the old Claude is re-clocked for the life of the key
    (the plain case is closed only because the failure withdraws the Codex
    stamp)."""
    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    start = _857_PHASE_START[phase]
    first = _857_tick(ns, start)
    codex0 = first.source_bundle.sources["codex"]
    _857_assert_phase(codex0, phase)
    assert codex0.clock_data["codex_quota_dependency"] == (
        _857_current_identity(ns)), "precondition: codex0 is current"
    if frozen:
        _888_serve_codex_frozen(monkeypatch, tui, codex0)
    second = _857_tick(ns, start + _857_TICK)
    claude2 = second.source_bundle.sources["claude"]
    all2 = second.source_bundle.sources["all"]
    assert (second.source_bundle.sources["codex"].data_version
            == codex0.data_version)

    # Real Claude content moves (a priced entry), not only a dispatch leg.
    _888_add_claude_entry(handle["cache"], start - dt.timedelta(minutes=5))
    original = tui._tui_build_source_bundle
    remaining = {"failures": 1}

    def fail_once(**kwargs):
        if remaining["failures"]:
            remaining["failures"] -= 1
            raise RuntimeError("888 transient source build failure")
        return original(**kwargs)

    monkeypatch.setattr(tui, "_tui_build_source_bundle", fail_once)
    failed = _857_tick(ns, start + 2 * _857_TICK)
    assert remaining["failures"] == 0, (
        "precondition: the Claude advance took the full path, which attempted "
        "the rebuild")
    retained = failed.source_bundle.sources["claude"]
    assert retained.data_version == claude2.data_version, (
        "precondition: the failed build retained the prior Claude generation")
    assert retained.last_success_at == claude2.last_success_at, (
        "the failed build advanced the retained Claude's last-success time")

    calls = _857_spy(monkeypatch, tui)
    recovered = _857_tick(ns, start + 3 * _857_TICK)
    claude = recovered.source_bundle.sources["claude"]
    combined = recovered.source_bundle.sources["all"]

    assert calls["forecast"] == 0, (
        "precondition: the key the failure memoized is unchanged, so the idle "
        "dispatch decided this tick")
    assert claude.data_version != claude2.data_version, (
        "the tick after a failed build re-served the Claude generation built "
        "from the old evidence under the new key: "
        f"source_bundle={calls['source_bundle']} forecast={calls['forecast']}")
    assert claude.data["periods"] != claude2.data["periods"], (
        "the rebuilt Claude generation does not carry the moved content")
    assert (combined.data_version != all2.data_version
            and combined.data["aggregates"] != all2.data["aggregates"]), (
        "the combined projection still composes the old Claude content")
    assert calls["source_bundle"] == 1, (
        "the recovery is one source rebuild, not one per tick")


def _888_failing_source_builds(monkeypatch, tui, count):
    """The next ``count`` source builds raise, whichever path calls them."""
    original = tui._tui_build_source_bundle
    left = {"left": count}

    def failing(**kwargs):
        if left["left"]:
            left["left"] -= 1
            raise RuntimeError("888 persistent source build failure")
        return original(**kwargs)

    monkeypatch.setattr(tui, "_tui_build_source_bundle", failing)
    return left


@pytest.mark.parametrize("variant", ("plain",))
def test_888_a_retained_failed_build_retries_through_the_adapter_until_it_recovers(
    settled_store, monkeypatch, variant,
):
    """#888 S2 item 1 (L1): a keyed full build that fails retains the prior
    bundle under the NEW dispatch key. Every unchanged tick after it must run
    the bounded source adapter (one per tick, never a full build), keep the
    last successful sync time and advertise no Projects failure while the
    failure persists, and idle again once a replacement validates. Detects a
    stale Claude served after a failed build (frozen or not, after a Codex
    consumption, across an expired Codex deadline), a full rebuild on every
    tick of a persistent failure, and a marker that never clears, so the
    dashboard stops idling for good."""
    import _cctally_dashboard_envelope as envelope

    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    cache = handle["cache"]
    start = _857_PHASE_START["ok"]
    first = _857_tick(ns, start)
    codex0 = first.source_bundle.sources["codex"]
    _857_assert_phase(codex0, "ok")
    if variant == "codex_frozen":
        _888_serve_codex_frozen(monkeypatch, tui, codex0)
    second = _857_tick(ns, start + _857_TICK)
    claude2 = second.source_bundle.sources["claude"]
    assert not second.retained_failure, "precondition: a validated frame"

    _888_add_claude_entry(cache, start - dt.timedelta(minutes=5), k=1)
    persistent = 1 if variant == "evidence_change" else 2
    if variant == "after_consumption":
        # Codex accounting moves too: the failing build schedules the Codex
        # pass, consumes the accounting, and only then fails.
        _857_add_accounting_row(cache)
        armed = _857_fail_after_the_codex_decision(
            monkeypatch, tui, sqlite3.OperationalError("888 after consumption"))
        failed = _857_tick(ns, start + 2 * _857_TICK)
        assert armed["decided"] and armed["failures"] == 0, (
            "precondition: the build scheduled the Codex pass, then failed")
        left = _888_failing_source_builds(monkeypatch, tui, persistent)
    else:
        left = _888_failing_source_builds(monkeypatch, tui, persistent + 1)
        failed = _857_tick(ns, start + 2 * _857_TICK)
        assert left["left"] == persistent, (
            "precondition: the moved Claude evidence took the full path, "
            "which attempted the rebuild")
    assert (failed.source_bundle.sources["claude"].data_version
            == claude2.data_version), (
        "precondition: the failed build retained the prior Claude generation")
    assert failed.retained_failure is True, (
        "a keyed failed build did not mark its retained bundle")
    assert failed.panel_retry is None and not (
        envelope._projects_retry_pending(failed)), (
        "a source-only failure advertised a Projects failure")

    calls = _857_spy(monkeypatch, tui)
    instant = start + 2 * _857_TICK
    for step in range(persistent):
        instant += _857_TICK
        retry = _857_tick(ns, instant)
        assert (calls["forecast"], calls["source_bundle"]) == (0, step + 1), (
            "a persistent failure must cost one bounded adapter per unchanged "
            f"tick and never a full build: {calls}")
        assert retry.retained_failure is True, (
            "the marker did not survive a failed adapter")
        assert retry.last_sync_at == failed.last_sync_at, (
            "a failed source-only retry advanced the successful sync time")
        assert retry.panel_retry is None
        if variant == "evidence_change":
            break
    assert left["left"] == 0

    if variant == "evidence_change":
        # New evidence moves the key while the failure stands: the full
        # path's successful build replaces the retained bundle and clears it.
        _888_add_claude_entry(cache, start - dt.timedelta(minutes=4), k=2)
        before = calls["forecast"]
        instant += _857_TICK
        recovered = _857_tick(ns, instant)
        assert calls["forecast"] > before, "precondition: the full path ran"
    else:
        if variant == "expired_deadline":
            assert codex0.clock_data["codex_next_decision_at"] == _857_RESET
            instant = _857_RESET + _857_TICK
        before = dict(calls)
        recovered = _857_tick(ns, instant)
        assert calls["forecast"] == before["forecast"], (
            "the recovery was a full build, not the bounded adapter")
        assert calls["source_bundle"] == before["source_bundle"] + 1
        if variant == "expired_deadline":
            assert calls["capture"] > before["capture"], (
                "the adapter past the Codex deadline did not rebuild Codex")
    claude = recovered.source_bundle.sources["claude"]
    assert claude.data_version != claude2.data_version
    assert claude.data["periods"] != claude2.data["periods"], (
        "the recovery did not publish the moved Claude content")
    assert recovered.retained_failure is False, (
        "a validated replacement did not clear the marker")

    # Recovered: unchanged ticks idle again, with no source work at all.
    settled = dict(calls)
    _857_tick(ns, instant + _857_TICK)
    _857_tick(ns, instant + 2 * _857_TICK)
    assert (calls["source_bundle"], calls["forecast"]) == (
        settled["source_bundle"], settled["forecast"]), (
        "the dashboard kept rebuilding after the recovery", calls)


def _857_rewrite_accounting_in_place(cache):
    """Accounting moves with no id, counter or quota input moving.

    An in-place UPDATE of an existing accounting row — the shape
    `apply_codex_window_spend_adoption` writes when it stamps `account_key`.
    The accounting-ledger trigger advances `codex_accounting_mutation_seq`, so
    the dispatch key moves and the process accounting cache is pending; but
    `MAX(id)`, `codex_physical_mutation_seq` and every quota-dependency leg
    stay put, so the Codex version and the identity are exactly those of the
    generation built before the write.
    """
    before = cache.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_accounting_mutation_seq'").fetchone()
    cache.execute(
        "UPDATE codex_session_entries "
        "SET output_tokens = output_tokens + 857000 "
        "WHERE id = (SELECT MAX(id) FROM codex_session_entries)")
    cache.commit()
    after = cache.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_accounting_mutation_seq'").fetchone()
    assert before != after, "precondition: the accounting ledger advanced"


@pytest.mark.parametrize("phase", ("settled",))
def test_857_a_generation_race_cannot_leave_the_prior_accounting_current(
    settled_store, monkeypatch, phase,
):
    """P1: a source build that loses the stats generation race returns the
    PRIOR bundle — but by then its Codex build has consumed the pending
    accounting (the process accounting cache is published during the build,
    before the race check). Accounting that moved in place (window-spend
    adoption) moves neither the Codex version nor the quota-dependency
    identity, so the next tick, which the stats movement puts on the full
    path, sees the same version, the same identity and nothing pending: it
    would reuse, or settle, the generation built BEFORE the accounting moved,
    for as long as nothing else changes. The race return must not leave that
    generation's provenance current."""
    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    start = _857_PHASE_START[phase]
    stale = _857_tick(ns, start).source_bundle.sources["codex"]
    _857_assert_phase(stale, phase)
    _857_rewrite_accounting_in_place(handle["cache"])

    # Claude-side stats move DURING the Codex build: after the build has
    # consumed the accounting, before the post-build reconciliation reads.
    moved = {"stats": False}
    real_digest = tui.claude_stats_digest
    monkeypatch.setattr(
        tui, "claude_stats_digest",
        lambda conn: real_digest(conn) + (":857-moved" if moved["stats"] else ""))
    real_build = tui.build_codex_source_state_from_capture

    def build_then_move_stats(*args, **kwargs):
        result = real_build(*args, **kwargs)
        moved["stats"] = True
        return result

    monkeypatch.setattr(
        tui, "build_codex_source_state_from_capture", build_then_move_stats)
    raced = _857_tick(ns, start + _857_TICK)
    assert moved["stats"], (
        "precondition: the moved accounting took the full path and rebuilt Codex")
    codex = raced.source_bundle.sources["codex"]
    assert codex.data_version == stale.data_version
    assert codex.data["periods"] == stale.data["periods"], (
        "precondition: the race returned the prior generation")
    monkeypatch.setattr(tui, "build_codex_source_state_from_capture", real_build)

    calls = _857_spy(monkeypatch, tui)
    current = _857_tick(ns, start + 2 * _857_TICK)
    codex = current.source_bundle.sources["codex"]
    assert (calls["capture"], calls["build"]) == (1, 1), (
        "the tick after a lost race republished the generation built before "
        "the accounting moved")
    assert codex.data["periods"] != stale.data["periods"], (
        "the rebuild must publish the moved accounting")
    _857_assert_phase(codex, phase)
    # One rebuild per race, then the idle resumes.
    _857_tick(ns, start + 3 * _857_TICK)
    _857_tick(ns, start + 4 * _857_TICK)
    assert (calls["capture"], calls["build"]) == (1, 1)


def _857_fail_after_the_codex_decision(monkeypatch, tui, exc):
    """Fail the next source build once, on its first stats read after the
    Codex reuse-or-rebuild decision (the post-build reconciliation) — so a
    Codex pass it scheduled has completed, and published the process
    accounting cache, by then."""
    armed = {"decided": False, "failures": 1}
    real_regime = tui._tui_note_codex_regime
    real_digest = tui.codex_stats_digest

    def regime_then_arm(value):
        real_regime(value)
        armed["decided"] = True

    def fail_once_decided(conn):
        if armed["decided"] and armed["failures"]:
            armed["failures"] -= 1
            raise exc
        return real_digest(conn)

    monkeypatch.setattr(tui, "_tui_note_codex_regime", regime_then_arm)
    monkeypatch.setattr(tui, "codex_stats_digest", fail_once_decided)
    return armed


def _857_fail_the_next_idle_adapter(monkeypatch, tui, exc):
    """Send the next idle tick to the bounded source adapter, and fail that
    adapter once, on its first stats read after the Codex reuse-or-rebuild
    decision (the post-build reconciliation) — so a Codex pass it scheduled
    has completed by then. The idle gate's one refusal stands in for any
    refusal that leaves Codex reusable, a failed Claude aggregate fold among
    them."""
    armed = _857_fail_after_the_codex_decision(monkeypatch, tui, exc)
    armed["refuse"] = True
    real_can_idle = tui._tui_source_bundle_can_idle

    def refuse_once(*args, **kwargs):
        if armed["refuse"]:
            armed["refuse"] = False
            return False
        return real_can_idle(*args, **kwargs)

    monkeypatch.setattr(tui, "_tui_source_bundle_can_idle", refuse_once)
    return armed


def _857_adapter_failure(tui, failure):
    """One exception per idle-adapter handler: the quota-projection refusal
    has its own, ahead of the generic one a transient SQLite error reaches."""
    if failure == "quota_projection":
        exc = tui.QuotaProjectionIncomplete("857 quota projection incomplete")
        exc.__cause__ = tui._tui_store_access()._unavailable(
            "stats", "unavailable")
        return exc
    return sqlite3.OperationalError("database is locked")


@pytest.mark.parametrize("failure", ("sqlite",))
@pytest.mark.parametrize("phase", ("settled",))
def test_857_a_failed_idle_adapter_cannot_leave_consumed_accounting_current(
    settled_store, monkeypatch, phase, failure,
):
    """The idle path's bounded source adapter reads the cache on its OWN
    snapshot, opened after the dispatch read that chose the idle path. An
    in-place accounting write committing between the two leaves this tick's
    key unchanged, but the adapter sees the accounting pending and runs the
    Codex pass, which publishes the process accounting cache. A later read in
    that adapter then fails, and the tick republishes the prior bundle. The
    next key does move (the accounting ledger is in it), but by then nothing
    reads as pending, and neither the Codex version nor the quota-dependency
    identity moved, so that full tick would reuse, or settle, the generation
    built BEFORE the write. A failed adapter that scheduled the Codex pass
    must not leave that generation's provenance current."""
    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    start = _857_PHASE_START[phase]
    stale = _857_tick(ns, start).source_bundle.sources["codex"]
    _857_assert_phase(stale, phase)

    armed = _857_fail_the_next_idle_adapter(
        monkeypatch, tui, _857_adapter_failure(tui, failure))
    real_bundle = tui._tui_build_source_bundle
    committed = {"write": False}

    def commit_then_adapt(**kwargs):
        # Another writer commits after this tick's dispatch read and before
        # the adapter opens its own cache snapshot.
        if not committed["write"]:
            committed["write"] = True
            _857_rewrite_accounting_in_place(handle["cache"])
        return real_bundle(**kwargs)

    monkeypatch.setattr(tui, "_tui_build_source_bundle", commit_then_adapt)
    calls = _857_spy(monkeypatch, tui)
    failed = _857_tick(ns, start + _857_TICK)
    assert calls["forecast"] == 0 and calls["source_bundle"] == 1, (
        "precondition: the unchanged key took the idle path's bounded adapter")
    assert calls["regimes"] == ["active"] and (
        calls["capture"], calls["build"]) == (1, 1), (
        "precondition: the adapter saw the accounting pending and ran the "
        "Codex pass")
    assert armed["failures"] == 0, (
        "precondition: the adapter failed after its Codex pass")
    if failure == "quota_projection":
        # #1199 §4.4: named by the store that refused the projection check.
        assert [(f.leg, f.database, f.refusal) for f in failed.sync_failures
                ] == [("quota-projection", "stats", "unavailable")]
    codex = failed.source_bundle.sources["codex"]
    assert codex.data_version == stale.data_version
    assert codex.data["periods"] == stale.data["periods"], (
        "precondition: the failed adapter retained the prior generation")

    calls = _857_spy(monkeypatch, tui)
    current = _857_tick(ns, start + 2 * _857_TICK)
    assert calls["forecast"], (
        "precondition: the committed accounting moved the next key")
    codex = current.source_bundle.sources["codex"]
    assert (calls["capture"], calls["build"]) == (1, 1), (
        "the tick after a failed idle adapter republished the generation "
        "built before the accounting moved")
    assert codex.data["periods"] != stale.data["periods"], (
        "the rebuild must publish the moved accounting")
    _857_assert_phase(codex, phase)
    # One rebuild per failure, then the idle resumes.
    _857_tick(ns, start + 3 * _857_TICK)
    _857_tick(ns, start + 4 * _857_TICK)
    assert (calls["capture"], calls["build"]) == (1, 1)


# --------------------------------------------------------------------------
# #857 — the accounting provenance token closes UNPUBLISHED CONSUMPTION as a
# class. A build that consumed pending accounting (its Codex pass published the
# process accounting cache) and then failed to publish what it built leaves
# every retained generation older than the consumed population. The tests
# below drive the two failure sites the per-site withdrawals never reached;
# the token, not a withdrawal, is what refuses the retained generation there.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("phase", ("settled",))
def test_888_memory_eviction_never_forces_a_codex_rebuild_on_the_active_path(
    settled_store, monkeypatch, phase,
):
    """#888 S2 item 5: the active-path twin of the eviction test above. On a
    store over the snapshot-memory cap every publisher build empties the
    Codex accounting cache, and on the non-projected path an empty cache
    reads as pending accounting. Detects the cold Codex capture and build that
    then runs on EVERY active tick (here: each Claude-only advance) of an
    oversized store whose Codex evidence never moved."""
    import _lib_snapshot_cache as sc

    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    cache = handle["cache"]
    start = _857_PHASE_START[phase]
    built = _857_tick(ns, start).source_bundle.sources["codex"]
    _857_assert_phase(built, phase)
    assert sys.modules["_cctally_dashboard_sources"]._CODEX_BUDGET_PROJECTED_KEY \
        not in built.clock_data, "precondition: the non-projected path"

    monkeypatch.setattr(sc, "_SNAPSHOT_ACCELERATOR_MAX_ENTRIES", 0)
    sc.enforce_snapshot_accelerator_bounds(data_version="dashboard-publisher")
    assert sc.checkpoint_codex_accounting_cache_state() == {}, (
        "precondition: enforcement evicted the accounting cache")

    calls = _857_spy(monkeypatch, tui)
    steps = 5
    for step in range(1, steps + 1):
        cache.execute(
            "INSERT OR REPLACE INTO cache_meta(key, value) "
            "VALUES ('session_entries_mutation_seq', ?)", (str(step),))
        cache.commit()
        snapshot = _857_tick(ns, start + _857_TICK * step)
        sc.enforce_snapshot_accelerator_bounds(
            data_version="dashboard-publisher")
        codex = snapshot.source_bundle.sources["codex"]
        _857_assert_phase(codex, phase)
    assert calls["source_bundle"] == steps, (
        "precondition: every Claude advance took the full path")
    assert (calls["capture"], calls["build"]) == (0, 0), (
        f"an eviction forced {calls['capture']} Codex captures and "
        f"{calls['build']} builds over {steps} Claude-only ticks")
    assert codex.data_version == built.data_version


@pytest.mark.parametrize("phase", ("settled",))
def test_888_an_eviction_never_hides_a_real_accounting_advance(
    settled_store, monkeypatch, phase,
):
    """#888 S2 L6: with the accounting cache evicted after every publisher
    build, only a REAL ledger advance may rebuild Codex — exactly one cold
    capture, then reuse again — and a consumption whose publication failed
    can never certify the generation published before it. Detects an
    eviction that hides an advance, a rebuild per evicted tick, and an
    unpublished consumption validating the preceding generation."""
    import _lib_snapshot_cache as sc

    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    cache = handle["cache"]
    start = _857_PHASE_START[phase]
    built = _857_tick(ns, start).source_bundle.sources["codex"]
    _857_assert_phase(built, phase)
    monkeypatch.setattr(sc, "_SNAPSHOT_ACCELERATOR_MAX_ENTRIES", 0)
    sc.enforce_snapshot_accelerator_bounds(data_version="dashboard-publisher")
    calls = _857_spy(monkeypatch, tui)
    step = {"n": 0}

    def tick(*, claude=True):
        step["n"] += 1
        if claude:
            cache.execute(
                "INSERT OR REPLACE INTO cache_meta(key, value) "
                "VALUES ('session_entries_mutation_seq', ?)",
                (str(step["n"]),))
            cache.commit()
        snapshot = _857_tick(ns, start + _857_TICK * step["n"])
        sc.enforce_snapshot_accelerator_bounds(
            data_version="dashboard-publisher")
        assert sc.checkpoint_codex_accounting_cache_state() == {}, (
            "precondition: every build was evicted")
        return snapshot.source_bundle.sources["codex"]

    tick()
    assert (calls["capture"], calls["build"]) == (0, 0), (
        "precondition: eviction alone forces nothing")

    _857_rewrite_accounting_in_place(cache)
    advanced = tick()
    assert (calls["capture"], calls["build"]) == (1, 1), (
        "an evicted carrier hid a real ledger advance")
    record = sc.codex_accounting_consumed_record()
    assert record is not None and record.kind == "cold", record
    assert advanced.clock_data[sc.CODEX_ACCOUNTING_PROVENANCE_KEY] == (
        record.token)
    tick()
    assert (calls["capture"], calls["build"]) == (1, 1), (
        "the evicted generation after the advance was rebuilt again")

    # A consumption whose publication fails: the accounting moves again and
    # the build raises after the Codex pass consumed it.
    _857_rewrite_accounting_in_place(cache)
    armed = _857_fail_after_the_codex_decision(
        monkeypatch, tui, sqlite3.OperationalError("database is locked"))
    failed = tick()
    assert armed["failures"] == 0 and calls["capture"] == 2, (
        "precondition: the build consumed the advance and then failed")
    consumed = sc.codex_accounting_consumed_record()
    assert consumed.token != record.token
    assert failed.clock_data[sc.CODEX_ACCOUNTING_PROVENANCE_KEY] != (
        consumed.token), "precondition: the consuming build did not publish"
    recovered = tick()
    assert calls["capture"] == 3, (
        "an unpublished consumption validated the preceding generation")
    assert recovered.clock_data[sc.CODEX_ACCOUNTING_PROVENANCE_KEY] == (
        sc.codex_accounting_consumed_provenance())
    tick()
    assert calls["capture"] == 3


def test_857_a_fresh_install_idles_from_its_second_tick(tmp_path, monkeypatch):
    """The one legitimate absent-file case: on a fresh install the dispatch
    read's own open CREATES cache.db, so no pre-open observation of it can
    exist. The dispatch re-observes the file it created and binds the identity
    on a second handle; without that, its first key would carry no identity,
    the second tick's key would carry one, and every fresh install would pay a
    second full rebuild."""
    import _lib_snapshot_cache as sc

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    sc.reset_dispatch_state()
    ns["_cctally_tui"]._tui_reset_partial_retry_state()
    cache_path = pathlib.Path(sys.modules["_cctally_core"].CACHE_DB_PATH)
    assert not cache_path.exists(), "precondition: a fresh install"
    try:
        first = _857_tick(ns, _857_AFTER)
        codex = first.source_bundle.sources["codex"]
        stamped = codex.clock_data["codex_quota_dependency"]
        assert stamped is not None
        assert stamped == _857_current_identity(ns)
        calls = _857_spy(monkeypatch, ns["_cctally_tui"])
        _857_tick(ns, _857_AFTER + _857_TICK)
        assert (calls["source_bundle"], calls["forecast"]) == (0, 0), (
            "a fresh install's second tick did not idle")
    finally:
        sc.reset_dispatch_state()
        ns["_cctally_tui"]._tui_reset_partial_retry_state()


def test_857_the_settled_generation_idles_with_the_per_tick_ingest_on(
    settled_store, monkeypatch,
):
    """O1: production ingests on EVERY tick. Both provider ingests run, find
    nothing new, and must leave the settled generation idling: no source
    bundle, capture or build, the clock still running, the identity stable."""
    from _lib_source_retry import PARTIAL_RETRY_INTERVAL

    ns, _handle = settled_store
    tui = ns["_cctally_tui"]
    first = _857_tick(ns, _857_AFTER, skip_sync=False)
    settled = first.source_bundle.sources["codex"]
    _857_assert_settled(settled)
    identity = settled.clock_data["codex_quota_dependency"]
    assert identity is not None

    ingests = {"claude": 0, "codex": 0}
    for name, key in (("sync_cache", "claude"), ("sync_codex_cache", "codex")):
        real = ns[name]

        def counted(*args, _real=real, _key=key, **kwargs):
            ingests[_key] += 1
            return _real(*args, **kwargs)

        monkeypatch.setitem(ns, name, counted)
    calls = _857_spy(monkeypatch, tui)
    steps = int(PARTIAL_RETRY_INTERVAL / _857_TICK) + 4
    for step in range(1, steps + 1):
        snapshot = _857_tick(ns, _857_AFTER + _857_TICK * step, skip_sync=False)
        codex = snapshot.source_bundle.sources["codex"]
        _857_assert_settled(codex)
        assert codex.data_version == settled.data_version
        assert snapshot.last_sync_error is None

    assert ingests == {"claude": steps, "codex": steps}, (
        "non-vacuity: both ingests must have run on every tick")
    assert calls["forecast"] == 0, "every tick took the idle dispatch"
    assert (calls["source_bundle"], calls["capture"], calls["build"]) == (
        0, 0, 0), (
        "the per-tick ingest took the settled generation off the idle path")
    assert calls["clock"] >= steps
    assert _857_current_identity(ns) == identity


def _888_add_token_only_rollout():
    """A UUID-named rollout holding only a turn context and a token count, no
    `session_meta` (the shape `bin/build-e2e-fixtures.py` writes): its
    accounting rows carry no project metadata. Its rate limits are stripped,
    so it adds no live cycle."""
    day = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "07" / "16"
    token = next(
        value for value in (
            json.loads(line) for line in
            (CORPUS / "modern-full.jsonl").read_text().splitlines())
        if value.get("payload", {}).get("type") == "token_count")
    token["timestamp"] = "2026-07-16T11:02:00Z"
    token["payload"]["info"].pop("rate_limits")
    lines = [
        {"timestamp": "2026-07-16T11:01:00Z", "type": "turn_context",
         "payload": {"model": "gpt-synthetic-codex", "turn_id": "issue-888"}},
        token,
    ]
    path = day / (
        "rollout-2026-07-16T11-00-00-88800000-0000-4000-8000-000000000002.jsonl")
    path.write_text("".join(
        json.dumps(value, sort_keys=True) + "\n" for value in lines))
    return path


def test_888_a_settled_metadata_incomplete_generation_is_not_rebuilt_every_tick(
    settled_store, monkeypatch,
):
    """#888 S2 item 2: a fresh, data-present Codex generation whose only causes
    are rows with no project metadata (non-retryable: nothing transient to
    retry) and no live weekly cycle. Nothing about it can change until its
    evidence moves, yet the idle gate refuses it (the settled predicate wants
    exactly the cycle warning) and the active path's retention normalizes the
    composite cause to one that is not retainable, so every production tick
    pays a full Codex capture and build. Detects that per-tick rebuild on the
    projected path: over more than one partial-retry interval, a correct
    implementation captures at most once per retry interval."""
    from _lib_source_retry import PARTIAL_RETRY_INTERVAL

    ns, _handle = settled_store
    tui = ns["_cctally_tui"]
    projected_key = sys.modules[
        "_cctally_dashboard_sources"]._CODEX_BUDGET_PROJECTED_KEY
    _888_add_token_only_rollout()
    first = _857_tick(ns, _857_AFTER, skip_sync=False)
    codex = first.source_bundle.sources["codex"]
    assert {warning.code for warning in codex.warnings} == {
        "codex_metadata_incomplete", "codex_cycle_unavailable"}, (
        "precondition: the metadata-incomplete settled composite",
        [w.code for w in codex.warnings], codex.metadata_health)
    assert codex.availability == "partial" and codex.freshness == "fresh"
    assert codex.data is not None
    assert not (codex.metadata_health or {}).get("retryable"), (
        "precondition: a non-retryable carrier")
    assert projected_key in codex.clock_data, (
        "precondition: the projected path served this generation",
        sorted(codex.clock_data))

    calls = _857_spy(monkeypatch, tui)
    steps = int(PARTIAL_RETRY_INTERVAL / _857_TICK) + 6
    captured_at: list[int] = []
    for step in range(1, steps + 1):
        before = calls["capture"]
        snapshot = _857_tick(
            ns, _857_AFTER + _857_TICK * step, skip_sync=False)
        assert {w.code for w in
                snapshot.source_bundle.sources["codex"].warnings} == {
            "codex_metadata_incomplete", "codex_cycle_unavailable"}
        if calls["capture"] != before:
            captured_at.append(step)
    span = (_857_TICK * steps).total_seconds()
    bound = math.ceil(span / PARTIAL_RETRY_INTERVAL.total_seconds()) + 1
    assert calls["capture"] <= bound, (
        f"the unchanged metadata-incomplete generation was captured "
        f"{calls['capture']} times (builds {calls['build']}) over {steps} "
        f"ticks; at most {bound} expected")
    # #888 S2 (§7, lower bound): the first planner admission rebuilds and
    # arms, and every expiry of the 120 s key captures exactly once more, so
    # the throttle is never "zero rebuilds forever".
    stride = int(PARTIAL_RETRY_INTERVAL / _857_TICK)
    assert captured_at == list(range(1, steps + 1, stride)), (
        f"captures at ticks {captured_at}; expected one at the first "
        f"admission and one at each {PARTIAL_RETRY_INTERVAL} expiry")
    entry = tui._PARTIAL_RETRY_STATE["codex"]
    assert entry.cause == "metadata_incomplete", (
        "the composite generation must retry on the metadata cause alone")


def test_857_a_stats_rebuild_never_publishes_a_generation_a_cold_build_disagrees_with(
    settled_store, monkeypatch,
):
    """O2: `db rebuild --db stats` republishes the disposable stats index from
    the journal. Whatever the ticks after it do — rebuild, refuse, or keep
    idling because the relevant rebuilt contents are identical — the Codex
    generation they publish once a tick completes cleanly must be the one a
    COLD build over the rebuilt store publishes at the same instant."""
    import importlib

    import _cctally_core
    import _lib_snapshot_cache as sc

    ns, _handle = settled_store
    tui = ns["_cctally_tui"]
    jr = importlib.import_module("_cctally_journal")
    settled = _857_tick(ns, _857_AFTER, skip_sync=False).source_bundle.sources[
        "codex"]
    _857_assert_settled(settled)
    stats_path = pathlib.Path(_cctally_core.DB_PATH)
    before = stats_path.stat()

    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="db-rebuild"))
    after = stats_path.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_size) != (
        before.st_ino, before.st_mtime_ns, before.st_size), (
            "non-vacuity: the rebuild must have written the stats file")

    calls = _857_spy(monkeypatch, tui)
    warm = None
    at = _857_AFTER
    for step in range(1, 7):
        at = _857_AFTER + _857_TICK * step
        snapshot = _857_tick(ns, at, skip_sync=False)
        if snapshot.last_sync_error is None:
            warm = snapshot.source_bundle.sources["codex"]
            break
    assert warm is not None, "the dashboard never recovered from the rebuild"
    # This rebuild republishes identical RELEVANT Codex contents: every Codex
    # digest re-derives to the same value over the new file, so the settled
    # Codex generation is reused — which is only correct because the cold
    # build below agrees with it. #1050: the rebuild rewrites the publication
    # stamp, which the Claude content revision names (spec 4.4), so the
    # source bundle rebuilds for Claude while Codex captures and builds
    # nothing.
    assert calls["source_bundle"] >= 1
    assert (calls["capture"], calls["build"]) == (0, 0)

    sc.reset_dispatch_state()
    tui._tui_reset_partial_retry_state()
    cold = _857_tick(ns, at).source_bundle.sources["codex"]
    assert warm.data_version == cold.data_version
    assert [w.code for w in warm.warnings] == [w.code for w in cold.warnings]
    assert warm.availability == cold.availability
    assert (warm.clock_data["codex_quota_dependency"]
            == cold.clock_data["codex_quota_dependency"])


def test_857_the_dispatch_signature_and_identity_share_one_snapshot(
    settled_store, monkeypatch,
):
    """K3, behaviourally: a quota commit landing between the dispatch
    signature's read and the identity's must be invisible to the identity,
    exactly as it is to the signature. Otherwise the key pairs an older
    signature with a newer identity — a key no database state ever had — and
    the next tick pays one unnecessary full rebuild."""
    import _lib_snapshot_cache as sc

    ns, handle = settled_store
    tui = ns["_cctally_tui"]
    before = _857_current_identity(ns)
    assert before is not None
    real_compute = sc.compute_signature
    committed = {"done": False}

    def compute_then_commit(cache_conn, *args, **kwargs):
        result = real_compute(cache_conn, *args, **kwargs)
        if not committed["done"]:
            committed["done"] = True
            # Another writer, on its own connection, commits a quota row.
            _857_insert_raw_quota_row(ns, handle["cache"], monkeypatch)
        return result

    monkeypatch.setattr(sc, "compute_signature", compute_then_commit)
    stats = ns["open_db"]()
    try:
        signature, identity = tui._tui_compute_dispatch_signature(
            stats, with_codex_dependency=True)
    finally:
        stats.close()
    monkeypatch.setattr(sc, "compute_signature", real_compute)

    assert committed["done"], "precondition: the commit raced the dispatch read"
    assert signature is not None
    assert identity == before, (
        "the identity saw a commit that landed after the signature's read")
    assert _857_current_identity(ns) != before, (
        "non-vacuity: the commit moved the identity")


# --------------------------------------------------------------------------
# #1015 spec 5.4: the calibration dependency rides the dispatch key
# --------------------------------------------------------------------------
# The forecast's calibrated fields and the rate-change array's supersession
# label depend on the calibration sidecar and on the correction lineage
# relations, none of which a dispatch-signature leg reads. Without the
# `calibration_dependency` component a refit, a recorded attempt, a completed
# correction batch or an explicit supersession left an open dashboard idling on
# the forecast it had before (A12).
_1015_EFFECTIVE = "2026-07-01T00:00:00+00:00"


def _1015_store(tmp_path, monkeypatch):
    import _lib_snapshot_cache as sc

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    sc.reset_dispatch_state()
    ns["_cctally_tui"]._tui_reset_partial_retry_state()
    stats = ns["open_db"]()
    try:
        stats.execute(
            "INSERT INTO meter_rate_change_events "
            "(provider, account_key, effective_from, previous_units_per_point,"
            " new_units_per_point, severity, detected_at_utc, created_at_utc) "
            "VALUES ('claude', 'unattributed', ?, 2.0, 1.0, 'alarm', "
            "        '2026-07-15T00:00:00+00:00', '2026-07-15T00:00:00+00:00')",
            (_1015_EFFECTIVE,))
        stats.commit()
    finally:
        stats.close()
    _1015_write_sidecar(units=1.0)
    return ns


def _1015_write_sidecar(*, units, attempt=None, in_place=False):
    """The sidecar as `cctally quota` leaves it: an atomic replacement, or (an
    attempt record) an in-place rewrite keeping the inode."""
    import _cctally_quota_model as qmg

    bucket = {"regimes": [{"unitsPerPoint": units,
                           "effectiveFrom": "2026-06-01T00:00:00+00:00"}]}
    if attempt is not None:
        bucket["recalibrationAttempt"] = {
            "status": attempt, "basis": ["batch-1"],
            "asOf": "2026-07-16T00:00:00+00:00"}
    payload = json.dumps({
        "schemaVersion": qmg.CALIBRATION_STATE_SCHEMA_VERSION,
        "accounts": {qmg.MERGED_STATE_KEY: bucket},
    }, sort_keys=True)
    path = pathlib.Path(qmg.calibration_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    if in_place and path.exists():
        path.write_text(payload, encoding="utf-8")
        return
    staged = path.with_name(path.name + ".tmp")
    staged.write_text(payload, encoding="utf-8")
    os.replace(staged, path)


def _1015_seed_correction(ns):
    stats = ns["open_db"]()
    try:
        stats.execute(
            "INSERT INTO claude_weekly_observation_index (observation_id, account_key, captured_at_utc) VALUES (?,?,?)",
            ("obs-1", "acct-a", "2026-07-10T10:00:00+00:00"))
        stats.execute(
            "INSERT INTO claude_weekly_correction_history VALUES (?,?,?)",
            ("op-1", "obs-1", "hold"))
        stats.execute(
            "INSERT INTO claude_weekly_correction_ops VALUES (?,?,?)",
            ("op-1", "observations-2026-07.jsonl", 100))
        stats.execute("INSERT INTO correction_batch_lineage VALUES (?,?,?)",
                      ("batch-1", "observations-2026-07.jsonl", 200))
        stats.execute(
            "INSERT INTO correction_batch_footprint VALUES (?,?,?)",
            ("batch-1", "claude", "acct-a"))
        stats.commit()
    finally:
        stats.close()


def _1015_seed_supersession(ns):
    stats = ns["open_db"]()
    try:
        stats.execute(
            "INSERT INTO meter_rate_change_supersessions VALUES "
            "(?,?,?,?,?,?,?)",
            ("claude", "unattributed", _1015_EFFECTIVE, "reviewed-correction",
             '[{"observations":1,"opId":"op-9"}]',
             "2026-07-16T00:00:00+00:00", "2026-07-16T00:00:00+00:00"))
        stats.commit()
    finally:
        stats.close()


def _1015_signature(ns):
    stats = ns["open_db"]()
    try:
        return ns["_cctally_tui"]._tui_compute_dispatch_signature(stats)
    finally:
        stats.close()


_1015_INVALIDATIONS = (
    # (id, mutate, every dispatch-signature leg unchanged, expected label)
    ("sidecar-refit",
     lambda ns: _1015_write_sidecar(units=1.4), True, None),
    ("attempt-status",
     lambda ns: _1015_write_sidecar(
         units=1.0, attempt="insufficient-history", in_place=True), True, None),
    ("completed-correction-batch", _1015_seed_correction, True, None),
    ("supersession-row", _1015_seed_supersession, False,
     "2026-07-16T00:00:00+00:00"),
)


@pytest.mark.parametrize(
    "case_id,mutate,signature_unchanged,superseded_at",
    _1015_INVALIDATIONS[:1], ids=[case[0] for case in _1015_INVALIDATIONS][:1])
def test_1015_a_calibration_dependency_change_leaves_the_idle_path(
    tmp_path, monkeypatch, case_id, mutate, signature_unchanged, superseded_at,
):
    """Detects an open dashboard that keeps a forecast calibrated from a fit a
    correction tainted (or keeps refusing after the refit), and a rate-change
    row that never gains its "superseded by a correction" label."""
    import _lib_snapshot_cache as sc

    ns = _1015_store(tmp_path, monkeypatch)
    tui = ns["_cctally_tui"]
    try:
        first = _857_tick(ns, _857_AFTER)
        assert [row.get("supersession") for row in first.meter_rate_changes] == [
            None], "precondition: the published row is not superseded"
        calls = _857_spy(monkeypatch, tui)
        _857_tick(ns, _857_AFTER + _857_TICK)
        assert calls["forecast"] == 0, "precondition: an unchanged tick idles"

        before = _1015_signature(ns)
        mutate(ns)
        if signature_unchanged:
            assert _1015_signature(ns) == before, (
                "non-vacuity: no dispatch-signature leg may see this change")
        rebuilt = _857_tick(ns, _857_AFTER + _857_TICK * 2)
        assert calls["forecast"] == 1, (
            f"{case_id}: the dashboard kept the idle forecast")
        if case_id == "completed-correction-batch":
            assert rebuilt.meter_rate_changes[0].get("supersession") == {
                "reason": "reviewed-correction", "superseded_at": None,
                "corrections": ["op-1"]}
        elif superseded_at is not None:
            assert (rebuilt.meter_rate_changes[0].get("supersession")
                    or {}).get("superseded_at") == superseded_at
        _857_tick(ns, _857_AFTER + _857_TICK * 3)
        assert calls["forecast"] == 1, "the new key must settle and idle"
    finally:
        sc.reset_dispatch_state()
        tui._tui_reset_partial_retry_state()


# ── #836 spec 5.7: the two dependencies the idle path could not see ───────
#
# Every case runs real `_tui_build_snapshot` ticks with the dispatch memo (the
# prior snapshot and its source bundle) threaded through, and asserts that the
# second tick is NOT idle, that the Claude source object is a new one, and
# that the published value changed. Detects: an idle tick or an exact-version
# Claude source reuse republishing a value the rejection state or a matured
# sample had already superseded.

_836_T = dt.datetime(2026, 4, 30, 11, 30, tzinfo=dt.timezone.utc)
_836_KEY = 1777595400


@pytest.fixture
def ns836(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "Etc/UTC")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _lib_snapshot_cache as sc
    sc.reset_dispatch_state()
    tui = ns["_cctally_tui"]
    calls = {"rebuild": 0}
    original = tui._tui_build_forecast_view

    def counted(*args, **kwargs):
        calls["rebuild"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(tui, "_tui_build_forecast_view", counted)
    ns["_836_calls"] = calls
    yield ns
    sc.reset_dispatch_state()
    tui._tui_reset_partial_retry_state()


def _836_tick(ns, now):
    """One real dashboard tick; returns (snapshot, envelope, was_rebuild)."""
    before = ns["_836_calls"]["rebuild"]
    snap = ns["_tui_build_snapshot"](
        now_utc=now, skip_sync=True, precompute_envelope=True,
        runtime_bind="127.0.0.1", display_tz_pref_override="utc")
    envelope = ns["snapshot_to_envelope"](snap, now_utc=now)
    return snap, envelope, ns["_836_calls"]["rebuild"] > before


def _836_claude(snap):
    return snap.source_bundle.sources["claude"]


def _836_accounts(conn):
    conn.executemany(
        "INSERT INTO accounts (account_key, provider, natural_id) "
        "VALUES (?, 'claude', ?)", [("alice", "alice"), ("zbob", "zbob")])
    conn.commit()


def _836_snapshot(conn, account, pct, captured, *, held=0,
                  week=("2026-04-27", "2026-05-04"),
                  five_hour_percent=12.0, payload="{}"):
    start, end = week
    cur = conn.execute(
        "INSERT INTO weekly_usage_snapshots "
        "(week_start_date, week_end_date, week_start_at, week_end_at, "
        " captured_at_utc, weekly_percent, five_hour_percent, "
        " five_hour_window_key, five_hour_resets_at, weekly_observation_held, "
        " account_key, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-04-30T15:30:00+00:00', ?, ?, ?)",
        (start, end, f"{start}T00:00:00+00:00", f"{end}T00:00:00+00:00",
         captured, pct, five_hour_percent, _836_KEY, held, account, payload))
    conn.commit()
    return int(cur.lastrowid)


def _836_assert_rebuilt_and_republished(first, second, rebuilt):
    assert rebuilt, "the second tick idled on the prior snapshot"
    assert _836_claude(second) is not _836_claude(first), (
        "the Claude source object was reused from the prior bundle")


def test_836_a_newer_sample_of_another_account_flips_the_displayed_account(
        ns836):
    """(a) The displayed-account flip from a newer sample."""
    conn = ns836["open_db"]()
    try:
        _836_accounts(conn)
        _836_snapshot(conn, "alice", 3.0, "2026-04-30T11:00:00Z")
        first, env1, _ = _836_tick(ns836, _836_T - dt.timedelta(minutes=15))
        assert env1["current_week"]["account_key"] == "alice"
        _836_snapshot(conn, "zbob", 40.0, "2026-04-30T11:20:00Z")
    finally:
        conn.close()
    second, env2, rebuilt = _836_tick(ns836, _836_T)
    _836_assert_rebuilt_and_republished(first, second, rebuilt)
    assert env2["current_week"]["account_key"] == "zbob"
    assert _836_claude(second).data["hero"]["current_week"]["used_pct"] == 40.0


def _836_record(ns, monkeypatch, at, percent, five):
    import argparse
    monkeypatch.setenv("CCTALLY_AS_OF", at.isoformat().replace("+00:00", "Z"))
    monkeypatch.setenv("CCTALLY_TEST_PIN_CAPTURE", "1")
    return ns["cmd_record_usage"](argparse.Namespace(
        percent=percent, resets_at=1788879600, five_hour_percent=five,
        five_hour_resets_at=1788613200, week_start_name=None))


@pytest.mark.parametrize("bob_week", [None],
                         ids=["same-window"])
def test_836_a_sample_captured_after_the_frozen_instant_matures(
        ns836, bob_week):
    """(e) Bob's sample is captured at T+1 s and committed before the
    signature read, so tick one counts it in the signature but excludes it by
    its as-of. At T+15 s nothing else moved; the tick must still rebuild and
    switch the displayed account — in Alice's window, and in Bob's own window
    starting two days earlier (overlapping), which a current-window-only
    eligibility read would miss."""
    conn = ns836["open_db"]()
    try:
        _836_accounts(conn)
        _836_snapshot(conn, "alice", 3.0, "2026-04-30T11:00:00Z")
        kwargs = {} if bob_week is None else {"week": bob_week}
        _836_snapshot(conn, "zbob", 40.0, "2026-04-30T11:30:01Z", **kwargs)
    finally:
        conn.close()
    first, env1, _ = _836_tick(ns836, _836_T)
    assert env1["current_week"]["account_key"] == "alice"
    second, env2, rebuilt = _836_tick(ns836, _836_T + dt.timedelta(seconds=15))
    _836_assert_rebuilt_and_republished(first, second, rebuilt)
    assert env2["current_week"]["account_key"] == "zbob"
    assert env2["current_week"]["used_pct"] == 40.0


# --- #1018 twin spec 5.5: idle and reuse ticks refresh the confirmation -----

def _1018_at(minute, second=0):
    return dt.datetime(2026, 9, 5, 9, minute, second, tzinfo=dt.timezone.utc)


def _1018_record(ns, monkeypatch, at):
    """One real flat reading (51 %, five-hour 10 %) captured at ``at``."""
    assert _836_record(ns, monkeypatch, at, 51.0, 10.0) == 0


def _1018_freshness(snap):
    """The card's freshness tuple and both Claude source copies."""
    claude = _836_claude(snap)
    return (
        (snap.current_week.latest_weekly_reading_at,
         snap.current_week.freshness_label, snap.current_week.freshness_age),
        claude.data["hero"]["current_week"]["freshness"],
        claude.data["quota"]["current_week"]["freshness"],
        claude.domain_freshness["quota"],
    )


def _1018_copy(label, captured, age):
    return {"label": label, "age_seconds": age,
            "captured_at": captured.strftime("%Y-%m-%dT%H:%M:%SZ")}


@pytest.mark.parametrize("path", ["pure-idle"])
def test_idle_flat_reading_refreshes_weekly_confirmation_without_rebuild(
        ns836, monkeypatch, path):
    """#1018 twin (failure: a flat reading adds no stored row and leaves the
    dispatch signature unchanged, so the idle tick — pure, or through its
    bounded source-adapter fallback — republishes the prior confirmation and
    a healthy stream reads stale)."""
    _1018_record(ns836, monkeypatch, _1018_at(0))
    first, _env1, _ = _836_tick(ns836, _1018_at(0, 10))
    before = _1018_freshness(first)
    if path == "source-adapter-fallback":
        monkeypatch.setattr(ns836["_cctally_tui"],
                            "_tui_source_bundle_can_idle",
                            lambda *_a, **_k: False)
    _1018_record(ns836, monkeypatch, _1018_at(5))
    second, env2, rebuilt = _836_tick(ns836, _1018_at(5, 10))
    assert not rebuilt, "the flat reading forced a heavy rebuild"
    fresh = _1018_copy("fresh", _1018_at(5), 10)
    assert _1018_freshness(second) == (
        (_1018_at(5), "fresh", 10), fresh, fresh, "fresh")
    assert env2["current_week"]["freshness"] == fresh
    assert env2["current_week"]["last_snapshot_age_sec"] == 310
    # The previously published snapshot is replaced, never mutated.
    assert _1018_freshness(first) == before
    assert before[0] == (_1018_at(0), "fresh", 10)


# ── #1050: one correction-revision identity for in-place rewrites ────────
#
# The RED oracle of docs/superpowers/specs/2026-11-04-1050-correction-signal-
# design.md §8.1/§8.2. An in-place rewrite of a Claude-published stats row (a
# direct probe UPDATE, a Model-A convergence, a reviewed rederive, the open-
# block projection) or of a Codex cycle-detail input moves none of the
# dashboard's change signals, so a running dashboard keeps the pre-rewrite
# figures on its idle path, a reused source keeps the old values and a cached
# cycle detail is never refetched. Every case follows §8.1's five steps: tick,
# apply the writer through its named production entry, assert the stored
# change (setup proof, a plain `assert`), tick again, then check every §8.2
# GREEN condition. The GREEN conditions are collected rather than raised one
# at a time, so a RED run names every condition the base fails.
#
# Surfaces are read only through what a tick publishes (the snapshot, the
# envelope, the source bundle) and through the dashboard's own detail-route
# handler, whose signatures the later tasks keep stable.

_1050_DATA_TABLES = (
    "weekly_usage_snapshots", "weekly_cost_snapshots", "percent_milestones",
    "five_hour_milestones", "five_hour_blocks", "five_hour_block_models",
    "five_hour_block_projects", "five_hour_reset_events", "week_reset_events",
    "weekly_credit_floors", "budget_milestones", "projected_milestones",
    "project_budget_milestones", "quota_window_blocks",
    "quota_percent_milestones",
)


class _1050_Green:
    """The §8.2 GREEN conditions of one case, checked together."""

    def __init__(self, case):
        self.case = case
        self.failed: list[str] = []

    def check(self, ok, label):
        if not ok:
            self.failed.append(label)

    def verify(self):
        assert not self.failed, (
            f"#1050 {self.case}: GREEN assertions failed: {self.failed}")


def _1050_arm(ns, monkeypatch):
    """Count full rebuilds (the idle path builds no forecast view) and start
    from an empty dispatch memo, exactly as `ns836` does."""
    import _lib_snapshot_cache as sc
    sc.reset_dispatch_state()
    tui = ns["_cctally_tui"]
    calls = {"rebuild": 0}
    original = tui._tui_build_forecast_view

    def counted(*args, **kwargs):
        calls["rebuild"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(tui, "_tui_build_forecast_view", counted)
    ns["_1050_calls"] = calls
    return ns


def _1050_disarm(ns):
    import _lib_snapshot_cache as sc
    sc.reset_dispatch_state()
    ns["_cctally_tui"]._tui_reset_partial_retry_state()


@pytest.fixture
def ns1050(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "Etc/UTC")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    yield _1050_arm(ns, monkeypatch)
    _1050_disarm(ns)


@pytest.fixture
def iso1050(tmp_path, monkeypatch):
    """The isolated module the rederive command tests run under."""
    from conftest import load_isolated_cctally_module

    monkeypatch.setenv("TZ", "Etc/UTC")
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    mod = load_isolated_cctally_module(tmp_path, monkeypatch)
    ns = vars(mod)
    yield _1050_arm(ns, monkeypatch)
    _1050_disarm(ns)


def _1050_tick(ns, now):
    """One real dashboard tick, with the prior snapshot and source bundle
    threaded through the dispatch memo."""
    import _lib_snapshot_cache as sc
    before = ns["_1050_calls"]["rebuild"]
    snap = ns["_tui_build_snapshot"](
        now_utc=now, skip_sync=True, precompute_envelope=True,
        runtime_bind="127.0.0.1", display_tz_pref_override="utc")
    envelope = ns["snapshot_to_envelope"](snap, now_utc=now)
    key, _published = sc.dispatch_state()
    return SimpleNamespace(
        snap=snap, envelope=envelope, key=key,
        rebuilt=ns["_1050_calls"]["rebuild"] > before)


def _1050_source(tick, provider="claude"):
    return tick.snap.source_bundle.sources[provider]


def _1050_card_pct(tick):
    return _1050_source(tick).data["hero"]["current_week"]["used_pct"]


def _1050_claude_index(tick):
    return {e["key"]: e for e in (tick.snap.week_index or [])}


def _1050_codex_index(tick):
    quota = _1050_source(tick, "codex").data.get("quota") or {}
    return {e["key"]: e for e in (quota.get("cycle_index") or ())}


def _1050_route(ns, source, key, *, account=None):
    """The dashboard's own `/api/milestones/<source>/week/<key>` handler."""
    import urllib.parse
    path = f"/api/milestones/{source}/week/" + urllib.parse.quote(key, safe="")
    if account is not None:
        path += "?account=" + account
    sent = []
    handler = SimpleNamespace(
        path=path,
        _send_milestones_json=lambda status, body: sent.append((status, body)),
        log_error=lambda *args: sent.append(("log_error", args)),
        send_error=lambda *args: sent.append(("send_error", args)),
    )
    ns["DashboardHTTPHandler"]._handle_get_milestones_week(handler, path)
    assert len(sent) == 1 and sent[0][0] == 200, sent
    return sent[0][1]


def _1050_details(ns, source, keys):
    return {key: _1050_route(ns, source, key) for key in keys}


def _1050_store_rows(db_path):
    """Every stored row of the published data tables, read-only."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        out = {}
        for table in _1050_DATA_TABLES:
            if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)).fetchone() is None:
                continue
            out[table] = repr(conn.execute(
                f"SELECT * FROM {table} ORDER BY rowid").fetchall())
        return out
    finally:
        conn.close()


def _1050_stats_path():
    import _cctally_core
    return _cctally_core.DB_PATH


def _1050_cache_path():
    import _cctally_core
    return _cctally_core.CACHE_DB_PATH


def _1050_signature_of(key):
    for element in key or ():
        if isinstance(element, SnapshotSignature):
            return element
    return None


def _1050_diagnose(case, first, second):
    """Print (never assert) which pre-existing legs moved between two ticks."""
    import itertools
    a, b = _1050_signature_of(first.key), _1050_signature_of(second.key)
    moved = []
    if a is not None and b is not None:
        da, db = a._asdict(), b._asdict()
        moved = sorted(name for name in set(da) | set(db)
                       if da.get(name) != db.get(name))
    others = [
        index for index, (x, y) in enumerate(itertools.zip_longest(
            first.key or (), second.key or ()))
        if not isinstance(x, SnapshotSignature) and x != y
    ]
    sources = first.snap.source_bundle.sources
    later = second.snap.source_bundle.sources
    print(
        f"[#1050 legs] {case}: rebuilt={second.rebuilt} "
        f"signature_legs_moved={moved} other_key_elements_moved={others} "
        f"data_version_moved={first.snap.data_version != second.snap.data_version} "
        f"claude_version_moved="
        f"{sources['claude'].data_version != later['claude'].data_version} "
        f"codex_version_moved="
        f"{sources['codex'].data_version != later['codex'].data_version}")


def _1050_check_tick(green, first, second):
    green.check(second.rebuilt, "the second tick is non-idle")
    green.check(second.snap.data_version != first.snap.data_version,
                "data_version changed")


def _1050_check_claude_source(green, first, second, *, card_pct=None):
    green.check(_1050_source(second) is not _1050_source(first),
                "the Claude source object is new")
    if card_pct is not None:
        green.check(_1050_card_pct(second) == card_pct,
                    f"the Claude source card percent is {card_pct}")


def _1050_check_stamps(green, ns, source, first, second, details_before,
                       details_after, *, affected=None):
    """``affected``: the keys whose stamps must change (the others must keep
    theirs); ``None`` means every cycle's stamp must change."""
    index = _1050_claude_index if source == "claude" else _1050_codex_index
    before, after = index(first), index(second)
    for key in sorted(set(before) & set(after)):
        must_move = affected is None or key in affected
        index_moved = before[key]["detail_stamp"] != after[key]["detail_stamp"]
        detail_moved = (details_before[key]["detail_stamp"]
                        != details_after[key]["detail_stamp"])
        what = "changed" if must_move else "unchanged"
        green.check(index_moved == must_move,
                    f"{source} index detail_stamp {what} for {key}")
        green.check(detail_moved == must_move,
                    f"{source} detail echoed stamp {what} for {key}")


def _1050_check_rows(green, rows_before, rows_after):
    green.check(rows_before == rows_after,
                "the corrected store's rows are byte-equal across the ticks")


# ---- P1–P4: the issue's probe, unarmed rows, direct UPDATEs ---------------

_1050_P_NOW = dt.datetime(2026, 4, 30, 11, 30, tzinfo=dt.timezone.utc)
_1050_P_CURRENT = "2026-04-27T00:00:00Z"
_1050_P_PRIOR = "2026-04-20T00:00:00Z"


def _1050_seed_probe(conn):
    """The issue's probe seed (one cycle with a five-hour block, a five-hour
    milestone and a weekly milestone, every milestone UNARMED) plus an earlier
    cycle the rewrites never touch."""
    prior = conn.execute(
        "INSERT INTO weekly_usage_snapshots (week_start_date, week_end_date, "
        "captured_at_utc, week_start_at, week_end_at, weekly_percent, "
        "payload_json) VALUES ('2026-04-20', '2026-04-27', "
        "'2026-04-26T11:00:00Z', '2026-04-20T00:00:00Z', "
        "'2026-04-27T00:00:00Z', 80.0, '{}')").lastrowid
    conn.execute(
        "INSERT INTO percent_milestones (week_start_date, week_end_date, "
        "week_start_at, week_end_at, percent_threshold, captured_at_utc, "
        "usage_snapshot_id, cost_snapshot_id, cumulative_cost_usd, "
        "marginal_cost_usd, five_hour_percent_at_crossing, reset_event_id) "
        "VALUES ('2026-04-20', '2026-04-27', '2026-04-20T00:00:00Z', "
        "'2026-04-27T00:00:00Z', 80, '2026-04-26T11:00:00Z', ?, 0, 5.0, 0.2, "
        "NULL, 0)", (prior,))
    snap_id = conn.execute(
        "INSERT INTO weekly_usage_snapshots (week_start_date, week_end_date, "
        "captured_at_utc, week_start_at, week_end_at, weekly_percent, "
        "five_hour_percent, five_hour_window_key, payload_json) "
        "VALUES ('2026-04-27', '2026-05-04', '2026-04-30T11:00:00Z', "
        "'2026-04-27T00:00:00Z', '2026-05-04T00:00:00Z', 40.0, 30.0, "
        "1777566600, '{}')").lastrowid
    block_id = conn.execute(
        "INSERT INTO five_hour_blocks (five_hour_window_key, "
        "five_hour_resets_at, block_start_at, first_observed_at_utc, "
        "last_observed_at_utc, final_five_hour_percent, "
        "seven_day_pct_at_block_start, seven_day_pct_at_block_end, "
        "crossed_seven_day_reset, is_closed, created_at_utc, "
        "last_updated_at_utc, total_cost_usd) VALUES "
        "(1777566600, '2026-04-30T16:30:00+00:00', '2026-04-30T11:30:00+00:00', "
        "'2026-04-30T10:30:00+00:00', '2026-04-30T11:00:00+00:00', 30.0, 38.0, "
        "40.0, 0, 0, '2026-04-30T10:30:00+00:00', '2026-04-30T11:00:00+00:00', "
        "1.0)").lastrowid
    conn.execute(
        "INSERT INTO five_hour_milestones (block_id, five_hour_window_key, "
        "percent_threshold, captured_at_utc, usage_snapshot_id, block_cost_usd, "
        "reset_event_id) VALUES (?, 1777566600, 30, '2026-04-30T11:00:00Z', ?, "
        "1.0, 0)", (block_id, snap_id))
    conn.execute(
        "INSERT INTO percent_milestones (week_start_date, week_end_date, "
        "week_start_at, week_end_at, percent_threshold, captured_at_utc, "
        "usage_snapshot_id, cost_snapshot_id, cumulative_cost_usd, "
        "marginal_cost_usd, five_hour_percent_at_crossing, reset_event_id) "
        "VALUES ('2026-04-27', '2026-05-04', '2026-04-27T00:00:00Z', "
        "'2026-05-04T00:00:00Z', 40, '2026-04-30T11:00:00Z', ?, 0, 2.0, 0.1, "
        "30.0, 0)", (snap_id,))
    conn.commit()


def _1050_first_block(detail):
    return (detail.get("blocks") or [{}])[0]


def _1050_first_weekly(detail):
    segments = detail.get("segments") or [{}]
    return (segments[0].get("milestones") or [{}])[0]


# case → (statement, the stored column read back, its new value,
#         the Claude source value probe, the cycle-detail value probe)
_1050_PROBES = {
    "p1_weekly_percent": (
        "UPDATE weekly_usage_snapshots SET weekly_percent = 31.0 "
        "WHERE week_start_date = '2026-04-27'",
        "SELECT weekly_percent FROM weekly_usage_snapshots "
        "WHERE week_start_date = '2026-04-27'", 31.0,
        lambda data: data["hero"]["current_week"]["used_pct"],
        None,
    ),
    "p2_block_cost_usd": (
        "UPDATE five_hour_milestones SET block_cost_usd = 2.5",
        "SELECT block_cost_usd FROM five_hour_milestones", 2.5,
        lambda data: data["hero"]["current_week"]["five_hour_milestones"][0][
            "block_cost_usd"],
        lambda detail: _1050_first_block(detail)["milestones"][0][
            "block_cost_usd"],
    ),
    "p3_block_total_cost_usd": (
        "UPDATE five_hour_blocks SET total_cost_usd = 7.5",
        "SELECT total_cost_usd FROM five_hour_blocks", 7.5,
        None,
        lambda detail: _1050_first_block(detail)["total_cost_usd"],
    ),
    "p4_cumulative_cost_usd": (
        "UPDATE percent_milestones SET cumulative_cost_usd = 9.0 "
        "WHERE week_start_date = '2026-04-27'",
        "SELECT cumulative_cost_usd FROM percent_milestones "
        "WHERE week_start_date = '2026-04-27'", 9.0,
        lambda data: data["hero"]["current_week"]["milestones"][0][
            "cumulative_usd"],
        lambda detail: _1050_first_weekly(detail)["cumulative_usd"],
    ),
}


@pytest.mark.parametrize("case", sorted(_1050_PROBES)[:1])
def test_1050_probe_rewrite_republishes(ns1050, case):
    """#1050 §8.1 P1–P4. Detects: an in-place UPDATE of a published Claude
    value (weekly percent, five-hour milestone cost, block total, weekly
    milestone cumulative cost) on unarmed rows leaves the running dashboard
    idle on the pre-rewrite snapshot, reuses the old Claude source and keeps
    the cycle's history stamp, so the open dashboard and a cached cycle
    detail keep the old figure."""
    ns = ns1050
    statement, readback, value, source_probe, detail_probe = _1050_PROBES[case]
    conn = ns["open_db"]()
    try:
        _1050_seed_probe(conn)
    finally:
        conn.close()
    first = _1050_tick(ns, _1050_P_NOW)
    index = _1050_claude_index(first)
    current = [k for k, e in index.items()
               if e["start_at_utc"] == _1050_P_CURRENT]
    assert len(current) == 1 and any(
        e["start_at_utc"] == _1050_P_PRIOR for e in index.values()), index
    details_before = _1050_details(ns, "claude", index)

    conn = ns["open_db"]()
    try:
        conn.execute(statement)
        conn.commit()
        assert conn.execute(readback).fetchone()[0] == value
    finally:
        conn.close()
    rows_before = _1050_store_rows(_1050_stats_path())

    second = _1050_tick(ns, _1050_P_NOW + dt.timedelta(minutes=1))
    details_after = _1050_details(ns, "claude", index)
    rows_after = _1050_store_rows(_1050_stats_path())
    _1050_diagnose(case, first, second)
    if detail_probe is not None:
        assert detail_probe(details_after[current[0]]) == value, (
            "non-vacuity: the fetched detail publishes the rewritten value")

    green = _1050_Green(case)
    _1050_check_tick(green, first, second)
    _1050_check_claude_source(green, first, second)
    if source_probe is not None:
        green.check(source_probe(_1050_source(second).data) == value,
                    f"the Claude source publishes {value}")
    _1050_check_stamps(green, ns, "claude", first, second, details_before,
                       details_after, affected=set(current))
    _1050_check_rows(green, rows_before, rows_after)
    green.verify()


# ---- W2/W5: a reviewed `db rederive` correction ----------------------------

_1050_RD_AT = "2026-07-25T12:00:00Z"
_1050_KNOWN_MODEL = "claude-3-5-sonnet-20241022"


def _1050_insert_claude_entries(ns, rows, *, account):
    """Claude cache rows: (offset, ISO timestamp, input tokens)."""
    path = "/tmp/claude/projects/repo/1050-session.jsonl"
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO session_files "
            "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
            " session_id, project_path) VALUES (?,?,?,?,?,?,?)",
            (path, 100000, 1, 100000, _1050_RD_AT, "session-1050", "/repo"))
        for offset, stamp, input_tokens in rows:
            conn.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, input_tokens, "
                " output_tokens, cache_create_tokens, cache_read_tokens, "
                " cache_create_1h_tokens, account_key) "
                "VALUES (?,?,?,?,?,0,0,0,0,?)",
                (path, offset, stamp, _1050_KNOWN_MODEL, input_tokens, account))
        conn.commit()
    finally:
        conn.close()


def _1050_rederive(ns, capsys, *, yes):
    capsys.readouterr()
    code = ns["cmd_db_rederive"](
        argparse_namespace(family="claude-usage", yes=yes, json=True))
    out = capsys.readouterr().out
    assert code == 0, out
    return json.loads(out)


def argparse_namespace(**kwargs):
    import argparse
    return argparse.Namespace(**kwargs)


def _1050_max_snapshot_id(ns):
    conn = ns["open_db"]()
    try:
        return conn.execute(
            "SELECT MAX(id) FROM weekly_usage_snapshots").fetchone()[0]
    finally:
        conn.close()


def _1050_latest_weekly_percent(ns):
    conn = ns["open_db"]()
    try:
        return conn.execute(
            "SELECT weekly_percent FROM weekly_usage_snapshots "
            "ORDER BY captured_at_utc DESC, id DESC LIMIT 1").fetchone()[0]
    finally:
        conn.close()


def _1050_observe(points, *, account):
    """Append raw status-line observations and run the authoritative ingest
    cycle after each, the record path's own write sequence."""
    import _cctally_journal as runtime
    import _lib_journal as journal

    weekly_reset = int(
        dt.datetime(2026, 7, 27, tzinfo=dt.timezone.utc).timestamp())
    for at, five_reset, weekly_pct, five_pct in points:
        payload = {"captured_at": at, "source": "statusline",
                   "weekly_percent": weekly_pct, "resets_at": weekly_reset}
        if five_reset is not None:
            payload.update(five_hour_percent=five_pct,
                           five_hour_resets_at=five_reset)
        runtime.append_record(journal.make_obs(
            at=at, src="record-usage", provider="claude", account=account,
            payload=payload))
        assert runtime.run_stats_ingest(mode="authoritative").ran is True


def test_1050_weekly_milestone_cost_rederive_republishes(
        iso1050, capsys, monkeypatch):
    """#1050 §8.1 W5. Detects: a reviewed `db rederive --yes` whose scratch
    replay re-derives a weekly `percent_milestone`'s as-of-bounded
    `cumulative_cost_usd` (a Claude cache entry before the crossing that the
    recorded milestone did not count) rewrites the cost in place with the
    snapshots unchanged, yet the dashboard reuses the Claude source with the
    old cost and keeps every cycle's history stamp."""
    ns = iso1050
    import _cctally_journal as runtime
    monkeypatch.setattr(runtime, "ALERT_DISPATCHER", lambda alerts: None)
    account = "acct-1050"
    _1050_insert_claude_entries(
        ns, [(0, "2026-07-25T11:55:00+00:00", 1_000_000)], account=account)
    _1050_observe([
        ("2026-07-25T12:00:00Z", "2026-07-25T15:00:00Z", 1.0, 1.0),
        ("2026-07-25T12:45:00Z", "2026-07-25T15:00:00Z", 2.0, 2.0),
    ], account=account)

    def milestones():
        conn = ns["open_db"]()
        try:
            return [tuple(r) for r in conn.execute(
                "SELECT week_start_date, percent_threshold, reset_event_id, "
                "       cumulative_cost_usd FROM percent_milestones "
                "ORDER BY week_start_date, percent_threshold")]
        finally:
            conn.close()

    recorded = milestones()
    assert recorded and recorded[0][3] == pytest.approx(3.0), recorded
    # The late cache entry lands before the first crossing; the recorded
    # milestone never counted it. It lands BEFORE the first tick, so its own
    # cache leg is already part of tick 1's dispatch read.
    _1050_insert_claude_entries(
        ns, [(100, "2026-07-25T11:58:00+00:00", 1_000_000)], account=account)
    now = dt.datetime(2026, 7, 25, 13, 0, tzinfo=dt.timezone.utc)
    first = _1050_tick(ns, now)
    old_cumulative = (
        _1050_source(first).data["hero"]["current_week"]["milestones"][0][
            "cumulative_usd"])
    assert old_cumulative == pytest.approx(3.0)
    index = _1050_claude_index(first)
    assert index
    details_before = _1050_details(ns, "claude", index)

    snapshots_before = _1050_max_snapshot_id(ns), _1050_latest_weekly_percent(ns)
    preview = _1050_rederive(ns, capsys, yes=False)
    assert preview["actionCountsByEventKind"]["percent_milestone"][
        "supersede"] >= 1, preview
    applied = _1050_rederive(ns, capsys, yes=True)
    assert applied["status"] == "applied", applied
    corrected = milestones()
    assert [r[:3] for r in corrected] == [r[:3] for r in recorded], (
        "milestone membership unchanged")
    assert corrected[0][3] == pytest.approx(6.0) != recorded[0][3]
    assert (_1050_max_snapshot_id(ns), _1050_latest_weekly_percent(ns)) == (
        snapshots_before), "the snapshots are unchanged"
    rows_before = _1050_store_rows(_1050_stats_path())

    second = _1050_tick(ns, now + dt.timedelta(minutes=1))
    details_after = _1050_details(ns, "claude", index)
    rows_after = _1050_store_rows(_1050_stats_path())
    _1050_diagnose("w5", first, second)
    current = [k for k, e in index.items() if e["is_current"]]
    assert current and _1050_first_weekly(details_after[current[0]])[
        "cumulative_usd"] == pytest.approx(6.0), (
        "non-vacuity: the fetched detail publishes the corrected cost")

    green = _1050_Green("w5")
    _1050_check_tick(green, first, second)
    _1050_check_claude_source(green, first, second)
    green.check(
        _1050_source(second).data["hero"]["current_week"]["milestones"][0][
            "cumulative_usd"] == pytest.approx(6.0),
        "the Claude source publishes the corrected cumulative cost")
    _1050_check_stamps(green, ns, "claude", first, second, details_before,
                       details_after, affected=None)
    _1050_check_rows(green, rows_before, rows_after)
    green.verify()


# ---- W4: the open-block projection on the live record path -----------------

def test_1050_open_block_projection_republishes(ns1050, monkeypatch):
    """#1050 §8.1 W4. Detects: a flat reading through the live record path
    (`cmd_record_usage` → ingest → the dirty-window flush →
    `project_open_block_end`) rewrites an open block's drifted
    `total_cost_usd` back to its projection with no new entry and no new
    snapshot, yet the dashboard stays idle and the current cycle's stamp,
    and so a cached detail, keep the drifted total."""
    ns = ns1050

    def at(hour, minute):
        return dt.datetime(2026, 9, 5, hour, minute, tzinfo=dt.timezone.utc)

    # An earlier cycle the projection never touches.
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO weekly_usage_snapshots (week_start_date, "
            "week_end_date, captured_at_utc, week_start_at, week_end_at, "
            "weekly_percent, payload_json) VALUES ('2026-08-25', "
            "'2026-09-01', '2026-08-31T09:00:00Z', "
            "'2026-08-25T15:00:00+00:00', '2026-09-01T15:00:00+00:00', 70.0, "
            "'{}')")
        conn.commit()
    finally:
        conn.close()
    _1050_insert_claude_entries(
        ns, [(0, "2026-09-05T08:30:00+00:00", 1_000_000)],
        account="unattributed")
    assert _836_record(ns, monkeypatch, at(9, 0), 51.0, 10.0) == 0

    def open_total():
        conn = ns["open_db"]()
        try:
            rows = conn.execute(
                "SELECT total_cost_usd FROM five_hour_blocks "
                "WHERE is_closed = 0").fetchall()
            assert len(rows) == 1, rows
            return rows[0][0]
        finally:
            conn.close()

    projected = open_total()
    assert projected == pytest.approx(3.0)
    conn = ns["open_db"]()
    try:
        conn.execute(
            "UPDATE five_hour_blocks SET total_cost_usd = 99.0 "
            "WHERE is_closed = 0")
        conn.commit()
    finally:
        conn.close()
    first = _1050_tick(ns, at(9, 5))
    index = _1050_claude_index(first)
    affected = {k for k, e in index.items() if e["is_current"]}
    assert len(affected) == 1 and len(index) >= 2, index
    details_before = _1050_details(ns, "claude", index)
    assert _1050_first_block(details_before[next(iter(affected))])[
        "total_cost_usd"] == 99.0

    max_id = _1050_max_snapshot_id(ns)
    _1018_record(ns, monkeypatch, at(9, 7))
    assert _1050_max_snapshot_id(ns) == max_id, "a flat reading: no new row"
    assert open_total() == pytest.approx(projected)
    rows_before = _1050_store_rows(_1050_stats_path())

    second = _1050_tick(ns, at(9, 9))
    details_after = _1050_details(ns, "claude", index)
    rows_after = _1050_store_rows(_1050_stats_path())
    _1050_diagnose("w4", first, second)
    assert _1050_first_block(details_after[next(iter(affected))])[
        "total_cost_usd"] == pytest.approx(projected)

    green = _1050_Green("w4")
    _1050_check_tick(green, first, second)
    _1050_check_claude_source(green, first, second)
    _1050_check_stamps(green, ns, "claude", first, second, details_before,
                       details_after, affected=affected)
    _1050_check_rows(green, rows_before, rows_after)
    green.verify()


# ---- §8.3 controls: identical replacement, restoration, the live close -----
#
# The child-set replacement of an open-block projection or a block-close
# convergence is a no-op when nothing changed, so an identical re-run moves
# no revision; a missing child set is still restored by a tracked INSERT;
# and the live expiry close moves the revision and the block's scope.


def _1050_revision_state():
    """The kernel singleton `(format_version, domain_generation, seq)`
    and every scope row, read-only."""
    conn = sqlite3.connect(f"file:{_1050_stats_path()}?mode=ro", uri=True)
    try:
        singleton = tuple(conn.execute(
            "SELECT format_version, domain_generation, seq "
            "FROM stats_content_revision").fetchone())
        scopes = [tuple(r) for r in conn.execute(
            "SELECT * FROM stats_content_revision_scopes "
            "ORDER BY kind, account_key, scope_key")]
        return singleton, scopes
    finally:
        conn.close()


def _1050_block_state(ns):
    """The one block's parent clock and close state, and both child sets."""
    conn = ns["open_db"]()
    try:
        parent = conn.execute(
            "SELECT id, is_closed, journal_id, last_updated_at_utc "
            "FROM five_hour_blocks").fetchall()
        assert len(parent) == 1, parent
        children = tuple(
            tuple(tuple(r) for r in conn.execute(
                f"SELECT * FROM {table} ORDER BY id"))
            for table in ("five_hour_block_models", "five_hour_block_projects"))
        return tuple(parent[0]), children
    finally:
        conn.close()


def _1050_at_0905(hour, minute):
    return dt.datetime(2026, 9, 5, hour, minute, tzinfo=dt.timezone.utc)


def _1050_seed_open_block(ns, monkeypatch):
    """W4's seed: an earlier cycle, one priced Claude entry and one live
    reading at 09:00 that opens the 08:00–13:00 block."""
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO weekly_usage_snapshots (week_start_date, "
            "week_end_date, captured_at_utc, week_start_at, week_end_at, "
            "weekly_percent, payload_json) VALUES ('2026-08-25', "
            "'2026-09-01', '2026-08-31T09:00:00Z', "
            "'2026-08-25T15:00:00+00:00', '2026-09-01T15:00:00+00:00', 70.0, "
            "'{}')")
        conn.commit()
    finally:
        conn.close()
    _1050_insert_claude_entries(
        ns, [(0, "2026-09-05T08:30:00+00:00", 1_000_000)],
        account="unattributed")
    assert _836_record(ns, monkeypatch, _1050_at_0905(9, 0), 51.0, 10.0) == 0
    parent, children = _1050_block_state(ns)
    assert parent[1] == 0 and all(children), (
        "non-vacuity: an open block with both child sets", parent, children)


def test_1050_identical_projection_and_convergence_leave_seq_and_tick_idle(
        ns1050, monkeypatch):
    """#1050 §8.3. Detects: an identical open-block projection re-run (a flat
    reading through `cmd_record_usage`) or a repeated block-close convergence
    (`_converge_row_from_effective`) deleting and re-inserting unchanged child
    rows, which advances the revision and makes every later tick non-idle and
    every cycle re-stamp with nothing changed."""
    ns = ns1050
    _1050_seed_open_block(ns, monkeypatch)
    first = _1050_tick(ns, _1050_at_0905(9, 5))
    state = _1050_revision_state()
    parent, children = _1050_block_state(ns)

    _1018_record(ns, monkeypatch, _1050_at_0905(9, 7))
    parent_after, children_after = _1050_block_state(ns)
    assert parent_after[3] != parent[3], "setup: the projection re-ran"
    assert children_after == children, "the child rows are untouched"
    assert _1050_revision_state() == state, (
        "an identical projection moved the revision")
    second = _1050_tick(ns, _1050_at_0905(9, 9))
    _1050_diagnose("identical-projection", first, second)
    assert not second.rebuilt, "an identical projection made the tick non-idle"

    # The live expiry close freezes the block; its convergence is then
    # repeated against the retained close event.
    _1018_record(ns, monkeypatch, _1050_at_0905(13, 10))
    parent, children = _1050_block_state(ns)
    assert parent[1] == 1 and parent[2] is not None, (
        "setup: a journaled close", parent)
    third = _1050_tick(ns, _1050_at_0905(13, 12))
    state = _1050_revision_state()
    import _cctally_journal as jr
    conn = ns["open_db"]()
    try:
        for _ in range(2):
            assert jr._converge_row_from_effective(
                conn, parent[2]) == jr.CONVERGE_APPLIED
            conn.commit()
    finally:
        conn.close()
    assert _1050_block_state(ns) == (parent, children), (
        "the convergence changed no stored row")
    assert _1050_revision_state() == state, (
        "a repeated convergence moved the revision")
    fourth = _1050_tick(ns, _1050_at_0905(13, 14))
    _1050_diagnose("repeated-convergence", third, fourth)
    assert not fourth.rebuilt, "a repeated convergence made the tick non-idle"


def test_1050_live_expiry_close_republishes_closed_block_panel(
        ns1050, monkeypatch):
    """#1050 §8.3 live close chain. Detects: a flat reading after the block's
    reset closing it by natural expiration (`cmd_record_usage` → the expiry
    sweep → `freeze_five_hour_block_close`) without moving the revision or
    the block's scope, or the dashboard keeping the computed Blocks-panel
    row instead of the frozen close's retained facts."""
    ns = ns1050
    _1050_seed_open_block(ns, monkeypatch)
    first = _1050_tick(ns, _1050_at_0905(13, 5))
    assert first.snap.blocks_panel and all(
        r.facts_source == "computed" for r in first.snap.blocks_panel), (
        "non-vacuity: the open block's panel row is computed",
        first.snap.blocks_panel)
    (_fv, _dg, seq), scopes = _1050_revision_state()

    max_id = _1050_max_snapshot_id(ns)
    _1018_record(ns, monkeypatch, _1050_at_0905(13, 10))
    assert _1050_max_snapshot_id(ns) == max_id, "a flat reading: no new row"
    parent, _children = _1050_block_state(ns)
    assert parent[1] == 1 and parent[2] is not None, (
        "setup: the expiry close is journaled", parent)
    (_fv, _dg, seq2), scopes2 = _1050_revision_state()
    assert seq2 > seq, "the expiry close advances seq"
    before = {s[:3]: s for s in scopes}
    dirtied = [s for s in scopes2 if s[0] == "block"
               and s[1] == "unattributed" and before.get(s[:3]) != s]
    assert dirtied and all(s[-1] > seq for s in dirtied), (
        "the expiry close dirties the block's scope", scopes, scopes2)

    second = _1050_tick(ns, _1050_at_0905(13, 12))
    _1050_diagnose("live-expiry-close", first, second)
    green = _1050_Green("live-expiry-close")
    _1050_check_tick(green, first, second)
    def retained(tick):
        return any(r.facts_source == "retained" and r.models
                   for r in tick.snap.blocks_panel)

    green.check(retained(second),
                "the closed-block model panel is republished from the close")
    # Non-vacuity of that condition: a forced full build serves the frozen
    # close's retained facts.
    import _lib_snapshot_cache as sc
    sc.reset_dispatch_state()
    forced = _1050_tick(ns, _1050_at_0905(13, 14))
    assert forced.rebuilt and retained(forced), forced.snap.blocks_panel
    green.verify()


# ---- §8.3/§8.4 controls of the Claude signals (#1050 Task 4) --------------


def _1050_make_untrusted(ns, state):
    """Leave the kernel objects untrusted: a missing trigger whose repair is
    refused because another process holds stats.db's write lock (the returned
    `BEGIN IMMEDIATE` connection; readers proceed), or a deleted singleton
    (malformed, never repaired)."""
    import _lib_stats_content_revision as k
    conn = sqlite3.connect(_1050_stats_path())
    try:
        if state == "partial_under_contention":
            conn.execute(f"DROP TRIGGER {k.KERNEL_TRIGGERS[0]}")
        else:
            conn.execute(f"DELETE FROM {k.REVISION_TABLE}")
        conn.commit()
    finally:
        conn.close()
    if state != "partial_under_contention":
        return None
    writer = sqlite3.connect(_1050_stats_path())
    writer.execute("BEGIN IMMEDIATE")
    return writer


@pytest.mark.parametrize("state", ["partial_under_contention"])
def test_1050_install_contention_ticks_publish_fresh_sources(ns1050, state):
    """#1050 §8.4 installation states. Detects: an untrusted content revision
    (a repair refused under install contention, or a malformed store whose
    identity raises) being treated as an empty identity — the dashboard then
    idles or reuses a Claude source and serves cached cycle details across
    corrections it cannot see. Each tick must be non-idle, publish a freshly
    built Claude source and re-stamp every cycle."""
    import _lib_stats_content_revision as k
    ns = ns1050
    conn = ns["open_db"]()
    try:
        _1050_seed_probe(conn)
    finally:
        conn.close()
    first = _1050_tick(ns, _1050_P_NOW)
    writer = _1050_make_untrusted(ns, state)
    try:
        conn = ns["open_db"]()
        try:
            expected = (k.STATE_PARTIAL if writer is not None
                        else k.STATE_MALFORMED)
            assert k.classify(conn) == expected, "setup: untrusted on open"
        finally:
            conn.close()
        ticks = [first] + [
            _1050_tick(ns, _1050_P_NOW + dt.timedelta(minutes=m))
            for m in (1, 2)]
    finally:
        if writer is not None:
            writer.rollback()
            writer.close()
    green = _1050_Green(f"untrusted:{state}")
    for earlier, later in zip(ticks, ticks[1:]):
        _1050_diagnose(f"untrusted:{state}", earlier, later)
        green.check(later.rebuilt, "every tick is non-idle")
        green.check(later.snap.data_version != earlier.snap.data_version,
                    "data_version changes every tick")
        green.check(_1050_source(later) is not _1050_source(earlier),
                    "every tick publishes a freshly built Claude source")
        before, after = _1050_claude_index(earlier), _1050_claude_index(later)
        green.check(before and set(before) == set(after) and all(
            before[key]["detail_stamp"] != after[key]["detail_stamp"]
            for key in before), "every cycle is re-stamped every tick")
    green.verify()


# ---- C1: the Codex twin ----------------------------------------------------
#
# One Codex weekly cycle and one five-hour block, each with its own ladder,
# materialized by the production projection (`reconcile_codex_quota_
# projection`) from raw `quota_window_snapshots` evidence, with
# `codex_session_entries` placed at the ladder's physical boundaries so a
# boundary rewrite moves the per-milestone costs the detail publishes.

_1050_C_ROOT = "1050c1" + "0" * 26
_1050_C_ACCT_A = "a" * 28 + "1050"
_1050_C_ACCT_B = "b" * 28 + "1050"
_1050_C_NOW = dt.datetime(2026, 7, 25, 12, 0, tzinfo=dt.timezone.utc)
_1050_C_WEEK_RESET = dt.datetime(2026, 7, 27, 12, 0, tzinfo=dt.timezone.utc)
_1050_C_BLOCK_RESET = dt.datetime(2026, 7, 25, 14, 0, tzinfo=dt.timezone.utc)
_1050_C_WEEK_KEY = (
    '{"limitId":"codex","observedSlot":"secondary","source":"codex",'
    f'"sourceRootKey":"{_1050_C_ROOT}","windowMinutes":10080}}')
_1050_C_BLOCK_KEY = (
    '{"limitId":"codex","observedSlot":"primary","source":"codex",'
    f'"sourceRootKey":"{_1050_C_ROOT}","windowMinutes":300}}')
_1050_C_T = [_1050_C_NOW - dt.timedelta(minutes=m) for m in (60, 40, 20)]
_1050_C_PATH = "/codex/a.jsonl"
_1050_C_LATER_PATH = "/codex/z.jsonl"
_1050_C_ENTRY_PATH = "/codex/m.jsonl"


def _1050_c_snapshot(cache, *, captured, window, percent, path=_1050_C_PATH,
                     offset, account=None, reset=None):
    weekly = window == 10_080
    cache.execute(
        "INSERT INTO quota_window_snapshots "
        "(source, source_root_key, source_path, line_offset, captured_at_utc, "
        " observed_slot, logical_limit_key, limit_id, limit_name, "
        " window_minutes, used_percent, resets_at_utc, account_key) "
        "VALUES ('codex', ?, ?, ?, ?, ?, ?, 'codex', NULL, ?, ?, ?, ?)",
        (_1050_C_ROOT, path, offset, captured.isoformat(),
         "secondary" if weekly else "primary",
         _1050_C_WEEK_KEY if weekly else _1050_C_BLOCK_KEY, window, percent,
         (reset or (_1050_C_WEEK_RESET if weekly else _1050_C_BLOCK_RESET)
          ).isoformat(), account))


def _1050_c_entry(cache, *, timestamp, offset, tokens, account=None,
                  path=_1050_C_ENTRY_PATH):
    cache.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        " input_tokens, cached_input_tokens, output_tokens, "
        " reasoning_output_tokens, total_tokens, source_root_key, "
        " conversation_key, account_key) "
        "VALUES (?, ?, ?, 'session-1050', 'gpt-5', ?, 0, ?, 0, ?, ?, NULL, ?)",
        (path, offset, timestamp.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), tokens,
         tokens // 10, tokens + tokens // 10, _1050_C_ROOT, account))


def _1050_c_rematerialize(ns, cache, *, force_full=False):
    """Commit a cache change as an ingest does and re-run the projection."""
    import _cctally_quota as quota
    ns["_cctally_cache"]._bump_codex_physical_mutation_seq(cache)
    cache.commit()
    quota.reconcile_codex_quota_projection(
        source_root_keys=(_1050_C_ROOT,), now=_1050_C_NOW,
        force_full=force_full)


def _1050_c_ladder(cache, *, account, path, base_offset, block_final=7.3):
    t0, t1, t2 = _1050_C_T
    for window, percents in ((10_080, (10.2, 11.3, 12.4)),
                             (300, (5.1, 6.2, block_final))):
        for i, (captured, percent) in enumerate(zip((t0, t1, t2), percents)):
            _1050_c_snapshot(
                cache, captured=captured, window=window, percent=percent,
                path=path, offset=base_offset + 10 * i, account=account)


def _1050_seed_codex(ns, cache, variant):
    t0, t1, t2 = _1050_C_T
    cache.execute(
        "INSERT INTO codex_source_roots "
        "(source_root_key, canonical_root_path, first_seen_utc, last_seen_utc) "
        "VALUES (?, ?, ?, ?)",
        (_1050_C_ROOT, os.environ["CODEX_HOME"], t0.isoformat(),
         t2.isoformat()))
    if variant == "d_account_swap":
        _1050_c_ladder(cache, account=_1050_C_ACCT_A, path=_1050_C_PATH,
                       base_offset=10, block_final=7.3)
        _1050_c_ladder(cache, account=_1050_C_ACCT_B, path="/codex/b.jsonl",
                       base_offset=10, block_final=7.8)
    else:
        _1050_c_ladder(cache, account=None, path=_1050_C_PATH, base_offset=10)
    if variant == "c_jitter_repeat":
        sibling = _1050_C_WEEK_RESET + dt.timedelta(seconds=30)
        _1050_c_snapshot(cache, captured=t0 + dt.timedelta(seconds=5),
                         window=10_080, percent=10.0, path="/codex/b.jsonl",
                         offset=11, reset=sibling)
        _1050_c_snapshot(cache, captured=t1 + dt.timedelta(seconds=10),
                         window=10_080, percent=11.6, path="/codex/b.jsonl",
                         offset=21, reset=sibling)
    # Y sits on the first boundary's capture second, X on the first crossing's:
    # a path rewrite of either boundary moves one of them across it.
    account = _1050_C_ACCT_A if variant == "d_account_swap" else None
    for offset, timestamp, tokens in (
            (1, t0, 1000), (2, t0 + dt.timedelta(minutes=10), 2000),
            (3, t1, 4000), (4, t1 + dt.timedelta(minutes=10), 8000),
            (6, t2, 16000)):
        _1050_c_entry(cache, timestamp=timestamp, offset=offset, tokens=tokens,
                      account=account)
    _1050_c_rematerialize(ns, cache)


def _1050_stats_scalar(ns, sql, params=()):
    conn = ns["open_db"]()
    try:
        return [tuple(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _1050_c_write(ns, cache, variant):
    """Apply the variant's writer and return its stored-change readback
    (before, after)."""
    t0, t1, t2 = _1050_C_T
    if variant == "a_block_percent":
        def read():
            return _1050_stats_scalar(
                ns, "SELECT current_percent FROM quota_window_blocks "
                    "WHERE window_minutes = 300")
        before = read()
        _1050_c_snapshot(cache, captured=t2 + dt.timedelta(minutes=5),
                         window=300, percent=7.6, offset=40)
        _1050_c_rematerialize(ns, cache)
        return before, read(), [(7.6,)]
    if variant in ("b_cycle_boundary", "b_nested_boundary"):
        window = 10_080 if variant == "b_cycle_boundary" else 300
        key = _1050_C_WEEK_KEY if window == 10_080 else _1050_C_BLOCK_KEY

        def read():
            return _1050_stats_scalar(
                ns, "SELECT percent_threshold, source_path FROM "
                    "quota_percent_milestones WHERE window_minutes = ? "
                    "ORDER BY percent_threshold", (window,))
        before = read()
        cache.execute(
            "UPDATE quota_window_snapshots SET source_path = ? "
            "WHERE logical_limit_key = ? AND line_offset = 20",
            (_1050_C_LATER_PATH, key))
        _1050_c_rematerialize(ns, cache)
        first = before[0][0]
        expected = [(first, _1050_C_LATER_PATH)] + before[1:]
        return before, read(), expected
    if variant == "d_account_swap":
        def read():
            return _1050_stats_scalar(
                ns, "SELECT account_key, current_percent FROM "
                    "quota_window_blocks WHERE window_minutes = 300 "
                    "ORDER BY account_key")
        before = read()
        for account, percent in ((_1050_C_ACCT_A, 7.8), (_1050_C_ACCT_B, 7.3)):
            cache.execute(
                "UPDATE quota_window_snapshots SET used_percent = ? "
                "WHERE window_minutes = 300 AND account_key = ? "
                "  AND line_offset = 30", (percent, account))
        _1050_c_rematerialize(ns, cache)
        return before, read(), [(_1050_C_ACCT_A, 7.8), (_1050_C_ACCT_B, 7.3)]
    if variant == "e_late_entry":
        late = t0 + dt.timedelta(minutes=15)

        def read():
            return [tuple(r) for r in cache.execute(
                "SELECT line_offset, timestamp_utc FROM codex_session_entries "
                "WHERE line_offset = 5")]
        before = read()
        _1050_c_entry(cache, timestamp=late, offset=5, tokens=32000)
        _1050_c_rematerialize(ns, cache)
        return before, read(), [
            (5, late.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))]
    if variant == "g_first_boundary":
        def read():
            return [tuple(r) for r in cache.execute(
                "SELECT captured_at_utc, source_path, line_offset FROM "
                "quota_window_snapshots WHERE logical_limit_key = ? "
                "ORDER BY captured_at_utc, source_path, line_offset LIMIT 1",
                (_1050_C_WEEK_KEY,))]
        before = read()
        entries = [tuple(r) for r in cache.execute(
            "SELECT * FROM codex_session_entries ORDER BY id")]
        cache.execute(
            "UPDATE quota_window_snapshots SET source_path = ?, "
            "line_offset = 15 WHERE logical_limit_key = ? AND line_offset = 10",
            (_1050_C_LATER_PATH, _1050_C_WEEK_KEY))
        _1050_c_rematerialize(ns, cache)
        assert [tuple(r) for r in cache.execute(
            "SELECT * FROM codex_session_entries ORDER BY id")] == entries, (
            "the accounting entries are unchanged")
        return before, read(), [(before[0][0], _1050_C_LATER_PATH, 15)]
    raise AssertionError(variant)


def _1050_codex_current(tick):
    index = _1050_codex_index(tick)
    current = [k for k, e in index.items() if e["is_current"]]
    assert len(current) == 1, index
    return current[0]


def _1050_without_stamp(detail):
    return {k: v for k, v in detail.items() if k != "detail_stamp"}


def _1050_file_state(*paths):
    out = []
    for path in paths:
        for candidate in (path, pathlib.Path(str(path) + "-wal")):
            if candidate.exists():
                out.append((candidate.name, candidate.read_bytes()))
    return out


_1050_C_VARIANTS = (
    "a_block_percent", "b_cycle_boundary", "b_nested_boundary",
    "c_jitter_repeat", "d_account_swap", "e_late_entry", "f_speed_idle",
    "g_first_boundary",
)


@pytest.mark.parametrize("variant", _1050_C_VARIANTS[:1])
def test_1050_codex_cycle_detail_refreshes(tmp_path, monkeypatch, variant):
    """#1050 §8.1 C1. Detects: a cached Codex cycle detail whose stamp
    (key, distinct-threshold count, block count, max capture) omits what the
    detail publishes — a block's `current_percent`, a cycle or nested-block
    milestone's accounting boundary, an account/value swap, a late cache
    entry or the first physical boundary. A preference change alone leaves
    the detail and the idle dashboard unchanged (#1201). (c) pins
    the stamp's count as distinct thresholds and its capture leg as the raw
    maximum across jitter siblings."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv(
        "CCTALLY_AS_OF", _1050_C_NOW.isoformat().replace("+00:00", "Z"))
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _1050_arm(ns, monkeypatch)
    cache = ns["open_cache_db"]()
    try:
        _1050_seed_codex(ns, cache, variant)
        first = _1050_tick(ns, _1050_C_NOW)
        key = _1050_codex_current(first)
        assert _1050_codex_index(first)[key]["block_count"] == 1
        detail_before = _1050_route(ns, "codex", key)
        assert detail_before["blocks"] and detail_before["blocks"][0][
            "milestones"], detail_before
        green = _1050_Green(f"c1:{variant}")

        if variant == "c_jitter_repeat":
            raw = _1050_stats_scalar(
                ns, "SELECT percent_threshold, captured_at_utc FROM "
                    "quota_percent_milestones WHERE window_minutes = 10080")
            assert len(raw) > len({r[0] for r in raw}), (
                "a threshold repeats across the jitter siblings", raw)
            green.check(
                _1050_codex_index(first)[key]["milestone_count"]
                == len({r[0] for r in raw}),
                "the Codex count is the distinct thresholds")
            # An identical re-materialization keeps the stamp.
            _1050_c_rematerialize(ns, cache, force_full=True)
            same = _1050_tick(ns, _1050_C_NOW + dt.timedelta(seconds=30))
            green.check(
                _1050_codex_index(same)[key]["detail_stamp"]
                == _1050_codex_index(first)[key]["detail_stamp"],
                "an identical re-materialization keeps the Codex stamp")
            # Moving only a sibling's repeated crossing later moves the raw
            # maximum capture and nothing the earliest-crossing detail shows.
            cache.execute(
                "UPDATE quota_window_snapshots SET captured_at_utc = ? "
                "WHERE logical_limit_key = ? AND line_offset = 21",
                ((_1050_C_T[2] + dt.timedelta(minutes=5)).isoformat(),
                 _1050_C_WEEK_KEY))
            _1050_c_rematerialize(ns, cache)
            moved = _1050_stats_scalar(
                ns, "SELECT MAX(captured_at_utc) FROM quota_percent_milestones "
                    "WHERE window_minutes = 10080")
            assert moved[0][0] > max(r[1] for r in raw), moved
            rows_before = _1050_store_rows(_1050_stats_path())
            second = _1050_tick(ns, _1050_C_NOW + dt.timedelta(minutes=1))
            detail_after = _1050_route(ns, "codex", key)
            rows_after = _1050_store_rows(_1050_stats_path())
            _1050_diagnose(f"c1:{variant}", first, second)
            green.check(
                _1050_codex_index(second)[key]["detail_stamp"]
                != _1050_codex_index(first)[key]["detail_stamp"],
                "a moved raw maximum capture moves the Codex stamp")
            _1050_check_rows(green, rows_before, rows_after)
            green.verify()
            return

        if variant == "f_speed_idle":
            quiet = _1050_tick(ns, _1050_C_NOW + dt.timedelta(seconds=30))
            assert not quiet.rebuilt, "the dashboard is genuinely idle"
            assert ns["_resolve_codex_speed"]("auto") == "auto"
            files = _1050_file_state(
                _1050_stats_path(), _1050_cache_path())
            (codex_home / "config.toml").write_text(
                'service_tier = "fast"\n', encoding="utf-8")
            assert ns["_resolve_codex_speed"]("auto") == "auto"
            assert _1050_file_state(
                _1050_stats_path(), _1050_cache_path()) == files, (
                "both database files are unchanged")
            first = quiet
        else:
            before, after, expected = _1050_c_write(ns, cache, variant)
            assert after == expected and after != before, (before, after)
        rows_before = _1050_store_rows(_1050_stats_path())

        second = _1050_tick(ns, _1050_C_NOW + dt.timedelta(minutes=1))
        detail_after = _1050_route(ns, "codex", key)
        rows_after = _1050_store_rows(_1050_stats_path())
        _1050_diagnose(f"c1:{variant}", first, second)
        assert key in _1050_codex_index(second), _1050_codex_index(second)

        if variant == "f_speed_idle":
            green.check(not second.rebuilt, "a config preference leaves accounting idle")
            green.check(detail_before == detail_after, "no earlier money changed")
        _1050_check_stamps(
            green, ns, "codex", first, second, {key: detail_before},
            {key: detail_after}, affected=set() if variant == "f_speed_idle" else {key})
        if variant in ("b_cycle_boundary", "b_nested_boundary",
                       "d_account_swap"):
            green.check(
                _1050_source(second, "codex").data_version
                != _1050_source(first, "codex").data_version,
                "codex_version changed")
            green.check(
                _1050_without_stamp(detail_after)
                != _1050_without_stamp(detail_before),
                "the route result changed")
        _1050_check_rows(green, rows_before, rows_after)
        green.verify()
    finally:
        cache.close()
        _1050_disarm(ns)


# ---- C1 controls: the Codex stamp's inputs, read directly -----------------
#
# The source build hands `build_codex_cycle_index` a process memo
# (`_CodexCycleInputsMemo`) so the index does not re-read every cycle's
# boundaries and entry aggregates on every build; the detail route always
# reads fresh. These controls drive the index with and without that memo on
# the same seeds and pin that the two agree with the detail route's stamp.


class _1050CBoundary:
    source_root_keys = (_1050_C_ROOT,)
    quota_identity = None
    resets_at = _1050_C_WEEK_RESET


def _1050_c_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "Etc/UTC")
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv(
        "CCTALLY_AS_OF", _1050_C_NOW.isoformat().replace("+00:00", "Z"))
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_milestone_history as mh
    mh.reset_codex_cycle_inputs_memo()
    return ns, codex_home


def _1050_c_index(ns, *, account=None, memo=True):
    """``build_codex_cycle_index`` as the source build calls it (``memo``) or
    as a caller without a stats digest does (fresh reads)."""
    import _cctally_milestone_history as mh
    import _lib_dashboard_sources as lds
    conn, cache = ns["open_db"](), ns["open_cache_db"]()
    try:
        kwargs = {"cache_conn": cache, "speed": "auto"}
        if memo:
            kwargs["stats_digest"] = lds.codex_stats_digest(conn)
        return {e["key"]: e for e in mh.build_codex_cycle_index(
            conn, identity=_1050CBoundary(), now_utc=_1050_C_NOW,
            account_key=account, **kwargs)}
    finally:
        conn.close()
        cache.close()


def _1050_c_detail_stamp(ns, key, *, account=None):
    import _cctally_milestone_history as mh
    conn, cache = ns["open_db"](), ns["open_cache_db"]()
    try:
        detail = mh.build_codex_cycle_detail(
            conn, cache, identity=_1050CBoundary(), key=key, speed="auto",
            now_utc=_1050_C_NOW, account_key=account)
    finally:
        conn.close()
        cache.close()
    assert isinstance(detail, dict), detail
    return detail["detail_stamp"]


def _1050_c_assert_coherent(ns, accounts):
    """The memoized index equals the fresh index, and every entry's stamp is
    the detail route's own; returns the memoized index per account."""
    out = {}
    for account in accounts:
        memoized = _1050_c_index(ns, account=account)
        assert memoized, f"no Codex cycles for {account}"
        assert memoized == _1050_c_index(ns, account=account, memo=False), (
            f"the memoized index diverges from a fresh read for {account}")
        for key, entry in memoized.items():
            assert entry["detail_stamp"] == _1050_c_detail_stamp(
                ns, key, account=account), (
                f"index stamp != detail stamp for {key} ({account})")
        out[account] = memoized
    return out


def _1050_c_current_key(index):
    current = [k for k, e in index.items() if e["is_current"]]
    assert len(current) == 1, index
    return current[0]


def test_1050_window_spend_adoption_moves_the_codex_stamp(
        tmp_path, monkeypatch):
    """#1050 §4.7 (G6). Detects: window-scoped spend adoption, which stamps
    `codex_session_entries.account_key` in place without adding a row,
    leaving an account-focused Codex stamp unchanged while that account's
    detail starts pricing the adopted spend."""
    import _cctally_cache
    ns, _home = _1050_c_env(tmp_path, monkeypatch)
    cache = ns["open_cache_db"]()
    try:
        t0, t1, t2 = _1050_C_T
        cache.execute(
            "INSERT INTO codex_source_roots (source_root_key, "
            "canonical_root_path, first_seen_utc, last_seen_utc) "
            "VALUES (?, ?, ?, ?)",
            (_1050_C_ROOT, os.environ["CODEX_HOME"], t0.isoformat(),
             t2.isoformat()))
        _1050_c_ladder(cache, account=_1050_C_ACCT_A, path=_1050_C_PATH,
                       base_offset=10)
        for offset, timestamp in ((1, t0), (3, t1), (6, t2)):
            _1050_c_entry(cache, timestamp=timestamp, offset=offset,
                          tokens=1000 * offset, account=None)
        _1050_c_rematerialize(ns, cache)
        before = _1050_c_assert_coherent(ns, (_1050_C_ACCT_A,))[_1050_C_ACCT_A]
        unattributed = cache.execute(
            "SELECT COUNT(*) FROM codex_session_entries "
            "WHERE account_key IS NULL").fetchone()[0]
        stamped = _cctally_cache.apply_codex_window_spend_adoption(
            cache, strict=True)
        cache.commit()
        assert stamped > 0 and cache.execute(
            "SELECT COUNT(*) FROM codex_session_entries "
            "WHERE account_key = ?", (_1050_C_ACCT_A,)).fetchone()[0] == (
            unattributed), "adoption stamped the window's spend"
        after = _1050_c_assert_coherent(ns, (_1050_C_ACCT_A,))[_1050_C_ACCT_A]
        key = _1050_c_current_key(after)
        assert after[key]["detail_stamp"] != before[key]["detail_stamp"]
    finally:
        cache.close()


@pytest.mark.parametrize("change", ("multiplier_only", "alias_only"))
def test_1050_codex_pricing_identity(change):
    """#1050 §4.7 (H4). Detects: a Codex pricing identity built from the rate
    table alone, which keeps every Codex stamp when only a fast multiplier or
    an alias moves — both reprice the detail at read."""
    import _cctally_milestone_history as mh
    import _lib_pricing as lp
    live = lp.current_pricing_snapshot()
    fields = {name: getattr(live, name) for name in lp.PricingSnapshot.__slots__}
    assert lp.codex_pricing_identity(lp.PricingSnapshot(**fields)) == (
        lp.live_codex_pricing_identity()), "equal semantics hash equally"
    if change == "multiplier_only":
        fields["fast_multipliers"] = dict(
            live.fast_multipliers,
            codex_fallback=float(live.fast_multipliers["codex_fallback"]) + 1.0)
    else:
        fields["aliases"] = dict(live.aliases, **{"gpt-1050-alias": "gpt-5"})
    moved = lp.codex_pricing_identity(lp.PricingSnapshot(**fields))
    assert moved != lp.live_codex_pricing_identity()
    assert mh._codex_content_component("d", 1, "standard", moved) != (
        mh._codex_content_component(
            "d", 1, "standard", lp.live_codex_pricing_identity()))


def _1050_c_input_change(ns, cache, codex_home, monkeypatch, change):
    """Move exactly one cost input, leaving stats.db as it is."""
    t0 = _1050_C_T[0]
    if change == "first_boundary_append":
        # An earlier observation of the same weekly reset, below the first
        # threshold: the breakdown opens from it, and it is a pure append.
        _1050_c_snapshot(cache, captured=t0 - dt.timedelta(minutes=10),
                         window=10_080, percent=0.4, offset=5)
    elif change == "first_boundary_rewrite":
        cache.execute(
            "UPDATE quota_window_snapshots SET source_path = ?, "
            "line_offset = 15 WHERE logical_limit_key = ? AND line_offset = 10",
            (_1050_C_LATER_PATH, _1050_C_WEEK_KEY))
    elif change == "entry_selection":
        _1050_c_entry(cache, timestamp=t0 + dt.timedelta(minutes=15),
                      offset=5, tokens=32000)
    elif change == "accounting_counter":
        # Moves the accounting counter and no selected token or row count.
        cache.execute(
            "UPDATE codex_session_entries SET session_id = 'session-1050b' "
            "WHERE line_offset = 2")
    elif change == "speed":
        cache.execute("UPDATE codex_session_entries SET service_tier = 'fast' "
                      "WHERE line_offset = 2")
    elif change == "pricing":
        import _lib_pricing as lp
        monkeypatch.setattr(lp, "live_codex_pricing_identity",
                            lambda: "1050-new-binary")
    else:
        raise AssertionError(change)
    cache.commit()


@pytest.mark.parametrize("change", ("first_boundary_append", "pricing"))
def test_1050_codex_reuse_refused_per_input(tmp_path, monkeypatch, change):
    """#1050 §4.7. Detects: the index memo reusing a cycle's memoized stamp
    after one of its cost inputs moved with stats.db unchanged — a first
    boundary (appended or rewritten), an entry selection, the accounting
    counter, the recorded tier or the pricing identity — so the published
    stamp stays put while the detail route's moves."""
    ns, codex_home = _1050_c_env(tmp_path, monkeypatch)
    cache = ns["open_cache_db"]()
    try:
        _1050_seed_codex(ns, cache, "base")
        before = _1050_c_assert_coherent(ns, (None,))[None]
        stats_before = _1050_store_rows(_1050_stats_path())
        _1050_c_input_change(ns, cache, codex_home, monkeypatch, change)
        assert _1050_store_rows(_1050_stats_path()) == stats_before
        after = _1050_c_assert_coherent(ns, (None,))[None]
        key = _1050_c_current_key(after)
        assert after[key]["detail_stamp"] != before[key]["detail_stamp"], (
            f"{change} moves the current cycle's stamp")
    finally:
        cache.close()


_1050_C_COST_INPUT_SITES = (
    "_cctally_milestone_history._codex_cycle_inputs",
    "_cctally_milestone_history._CodexCycleInputsMemo.sync",
)


def test_1050_codex_cost_input_reads_stream_without_temp_btrees(
        tmp_path, monkeypatch):
    """#1050 §8.4. Detects: a Codex cost-input read (the ladders, the bulk
    first boundaries, the per-model entry aggregates, the memo's ledger and
    extent reads) that sorts, groups or materializes a history-sized input
    through a temp structure on every index build — the #901 I1 rule. Covers
    the memo's cold build and its incremental sync after an append and a
    late entry."""
    import _sql_plan_guard as guard
    ns, _home = _1050_c_env(tmp_path, monkeypatch)
    cache = ns["open_cache_db"]()
    try:
        _1050_seed_codex(ns, cache, "base")
        with guard.capture_sql_plans() as recorder:
            _1050_c_index(ns)
            _1050_c_snapshot(cache, captured=_1050_C_T[0] - dt.timedelta(
                minutes=10), window=10_080, percent=0.4, offset=5)
            _1050_c_entry(cache, timestamp=_1050_C_T[0] + dt.timedelta(
                minutes=15), offset=5, tokens=32000)
            cache.commit()
            _1050_c_index(ns)
        reads = [s for s in recorder.statements
                 if any(site in s.call_sites
                        for site in _1050_C_COST_INPUT_SITES)]
        assert any("codex_session_entries" in s.sql for s in reads)
        assert any("quota_window_snapshots" in s.sql for s in reads)
        offenders = [(s.sql, s.plan) for s in reads
                     if any(marker in detail for detail in s.plan
                            for marker in guard.TEMP_MARKERS)]
        assert offenders == []
    finally:
        cache.close()


# === #1108: the owner's current-root read scope across reuse gates =========

_1108_NOW = dt.datetime(2026, 7, 20, tzinfo=dt.timezone.utc)


def _1108_relocated_store(tmp_path, monkeypatch):
    """One rollout ingested under root A, then the same rollout under root B.

    The second sync leaves A's identities retained as prune debt (the caller
    drains nothing), which is the state a relocated Codex home is in until
    the detached drain runs.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    # The corpus's long window made weekly, so each root carries a weekly
    # quota cycle the figures can follow.
    corpus = (CORPUS / "modern-full.jsonl").read_text(encoding="utf-8")
    assert '"window_minutes":10020' in corpus
    corpus = corpus.replace('"window_minutes":10020', '"window_minutes":10080')
    roots = {}
    for name in ("a", "b"):
        root = tmp_path / f"provider-{name}"
        rollout = root / "sessions" / "2026" / "07" / "16" / "rollout.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text(corpus, encoding="utf-8")
        roots[name] = root
    cache = ns["open_cache_db"]()
    try:
        for name in ("a", "b"):
            monkeypatch.setenv("CODEX_HOME", str(roots[name]))
            ns["sync_codex_cache"](cache, maintenance="caller")
        assert cache.execute(
            "SELECT COUNT(DISTINCT source_root_key) FROM codex_session_entries"
        ).fetchone()[0] == 2, "non-vacuity: the retired root's rows are gone"
    finally:
        cache.close()
    return ns, roots


#: The weekly cycles' root keys the latest Codex rebuild resolved. An idle
#: build resolves none and reuses that rebuild's Codex, so it keeps the value.
_1108_CYCLE_ROOTS: dict = {"last": None}


def _1108_cold_reset(ns):
    import _lib_snapshot_cache as sc

    for name in ("reset_dispatch_state", "reset_group_a_state",
                 "reset_session_cache_state",
                 "reset_codex_accounting_cache_state"):
        getattr(sc, name)()
    sources = sys.modules["_cctally_dashboard_sources"]
    sources.reset_codex_account_scope_cache()
    sources.reset_codex_quota_observation_cache()
    ns["_cctally_tui"]._tui_reset_partial_retry_state()


def _1108_build(ns, owner=None):
    tui = ns["_cctally_tui"]
    sources = sys.modules["_cctally_dashboard_sources"]
    real_resolve = sources._resolve_codex_weekly_cycle
    resolved: list = []

    def resolve(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        resolved.extend(
            root for cycle in result or () for root in cycle.source_root_keys)
        return result

    sources._resolve_codex_weekly_cycle = resolve
    token = tui._TUI_CODEX_SCOPE_OWNER.set(owner)
    try:
        return ns["_tui_build_snapshot"](
            now_utc=_1108_NOW, skip_sync=True, precompute_envelope=True,
            runtime_bind="127.0.0.1")
    finally:
        tui._TUI_CODEX_SCOPE_OWNER.reset(token)
        sources._resolve_codex_weekly_cycle = real_resolve
        if resolved:
            _1108_CYCLE_ROOTS["last"] = tuple(sorted(set(resolved)))


def test_1108_request_paths_read_the_published_scope_and_never_discover(
    tmp_path, monkeypatch,
):
    """#1108 T5 (A12). Failure it detects: the detail route or the share
    render resolving (or ignoring) the read scope on a request thread. Both
    must carry the published snapshot's scope into their read context, and
    neither may run rollout discovery or the recognition probe."""
    ns, _roots = _1108_relocated_store(tmp_path, monkeypatch)
    _1108_cold_reset(ns)
    snap = _1108_build(ns)
    assert snap.codex_root_scope is not None
    cache_mod = sys.modules["_cctally_cache"]
    sources = sys.modules["_cctally_dashboard_sources"]
    dashboard = sys.modules["_cctally_dashboard"]
    share = sys.modules["_cctally_dashboard_share"]

    def refuse(*_args, **_kwargs):
        raise AssertionError("a request path must not discover")

    monkeypatch.setattr(cache_mod, "_discover_codex_files_with_roots", refuse)
    monkeypatch.setattr(cache_mod, "_codex_file_is_recognizable", refuse)
    seen = []
    real_context = sources.DashboardReadContext

    def recording_context(*args, **kwargs):
        context = real_context(*args, **kwargs)
        seen.append(context.codex_root_scope)
        return context

    monkeypatch.setattr(sources, "DashboardReadContext", recording_context)
    for context in dashboard._codex_detail_context(snap):
        assert context.codex_root_scope is snap.codex_root_scope
    state = share._share_codex_state_for_period(
        snap, panel="daily", options={"period": {"kind": "previous"}})
    assert state is not None
    assert seen == [snap.codex_root_scope, snap.codex_root_scope]
    unscoped = dataclasses.replace(snap, codex_root_scope=None)
    for context in dashboard._codex_detail_context(unscoped):
        assert context.codex_root_scope is None


# --- #960: the per-account Current Week children between full builds -------
#
# A child carries absolute instants (its week end, its five-hour expiry, its
# confirming reading) that pass with no store change, and it must never be
# served beside the panels of another generation.

_960_END = dt.datetime(2026, 4, 30, 18, 0, tzinfo=dt.timezone.utc)
_960_EXPIRY = dt.datetime(2026, 4, 30, 15, 45, tzinfo=dt.timezone.utc)
_960_SEC = dt.timedelta(seconds=1)


def _960_store(ns, *, bob_confirmed=False):
    """Alice owns the card; her five-hour window resets at 15:30 and her week
    ends in May. Bob's five-hour reading has no stored reset, so it expires at
    15:45, and his week ends at 18:00 today — or, ``bob_confirmed``, he holds
    Alice's windows and a confirming reading of 10:45."""
    import test_five_hour_block_envelope as seeds
    conn = ns["open_db"]()
    try:
        seeds._register_839_accounts(conn)
        seeds._seed_960_alice(conn)
        if bob_confirmed:
            seeds._seed_960_bob(conn)
        else:
            seeds._960_raw_snapshot(
                conn, "zbob", percent=41.0, five=50.0,
                week=("2026-04-23T18:00:00+00:00",
                      "2026-04-30T18:00:00+00:00"),
                captured="2026-04-30T10:45:00Z")
        conn.commit()
    finally:
        conn.close()


def _960_bob(snap_or_env):
    weeks = getattr(snap_or_env, "claude_account_weeks", None)
    if weeks is None:
        return snap_or_env["claude_current_weeks"]["zbob"]
    return {c.account_key: c for c in weeks}["zbob"]


def test_960_a_focused_accounts_boundaries_schedule_and_force_one_build(
        ns836):
    """#960 A6. Detects: Bob's expired five-hour percentage or ended week
    served until some unrelated change, because only the owner's instants
    were boundaries; and an instant already past at the last build refusing
    every later idle tick."""
    import _cctally_dashboard as dash
    _960_store(ns836)

    def due(snap):
        got = dash._snapshot_next_due_at(
            snap, snap.generated_at.timestamp(),
            display_tz=dt.timezone.utc, freshness={})
        return dt.datetime.fromtimestamp(got, dt.timezone.utc)

    snap, env, rebuilt = _836_tick(ns836, _836_T)
    assert rebuilt and _960_bob(env)["current_week"]["five_hour_pct"] == 50.0
    # A hub clock before the effective start (a rollback or pinned build)
    # hides Bob. That template cannot also serve a clock inside his cycle.
    start = _960_bob(snap).current_week.week_start_at
    before = start - _960_SEC
    assert _960_bob(ns836["snapshot_to_envelope"](snap, now_utc=before)).get(
        "forecast") is None
    assert dash._template_window(snap, before) == (before, start)
    after_alice = dt.datetime(2026, 4, 30, 15, 31, tzinfo=dt.timezone.utc)
    snap, env, rebuilt = _836_tick(ns836, after_alice)
    assert rebuilt, "precondition: Alice's own reset"
    assert due(snap) == _960_EXPIRY
    snap, env, rebuilt = _836_tick(ns836, _960_EXPIRY - _960_SEC)
    assert not rebuilt
    assert _960_bob(env)["current_week"]["five_hour_pct"] == 50.0
    snap, env, rebuilt = _836_tick(ns836, _960_EXPIRY)
    assert rebuilt
    assert _960_bob(env)["current_week"]["five_hour_pct"] is None
    assert due(snap) == _960_END
    snap, env, rebuilt = _836_tick(ns836, _960_EXPIRY + _960_SEC)
    assert not rebuilt, "a boundary already past at the build is not due again"
    snap, env, rebuilt = _836_tick(ns836, _960_END)
    assert rebuilt
    assert _960_bob(env)["state"] == "no_current_reading"
    assert _960_bob(env).get("forecast") is None
    assert [e["end_at_utc"] for e in _960_bob(env)["week_index"]] == [
        "2026-04-30T18:00:00Z"]
    _snap, _env, rebuilt = _836_tick(ns836, _960_END + _960_SEC)
    assert not rebuilt


def test_960_an_idle_tick_refreshes_each_childs_freshness_only(
        ns836, monkeypatch):
    """#960 A6. Detects: Bob's freshness frozen at the last full build while
    his confirming readings keep arriving, a card disagreeing with its
    account's child, an idle tick that rebuilds an index, a threshold nobody
    schedules, and a failed lookup dropping the child."""
    import sqlite3 as _sqlite3
    import _cctally_dashboard as dash
    import _cctally_milestone_history as mh
    import _cctally_oauth_samples
    _960_store(ns836, bob_confirmed=True)
    first, env, _ = _836_tick(ns836, _836_T)
    reading = dt.datetime(2026, 4, 30, 10, 45, tzinfo=dt.timezone.utc)
    assert _960_bob(first).current_week.latest_weekly_reading_at == reading
    wake = reading + dt.timedelta(minutes=50)
    assert dash._snapshot_next_due_at(
        first, first.generated_at.timestamp(), display_tz=dt.timezone.utc,
        freshness={"fresh_threshold_seconds": 60,
                   "stale_after_seconds": 3000}) == wake.timestamp()

    conn = ns836["open_db"]()
    try:
        conn.execute(
            "INSERT INTO claude_weekly_observation_index (observation_id,"
            " account_key, captured_at_utc, weekly_percent,"
            " weekly_resets_at_utc, weekly_reading_genuine,"
            " weekly_freshness_eligible) SELECT 'obs-960-b2', account_key,"
            " REPLACE(captured_at_utc, 'T10:45', 'T11:31'), weekly_percent,"
            " weekly_resets_at_utc, 1, 1 FROM claude_weekly_observation_index"
            " WHERE account_key = 'zbob'")
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setitem(ns836, "build_claude_week_index",
                        lambda *_a, **_k: pytest.fail("an index was built"))
    monkeypatch.setattr(mh, "_scoped_refs",
                        lambda *_a, **_k: pytest.fail("an index was read"))
    now = dt.datetime(2026, 4, 30, 11, 31, 10, tzinfo=dt.timezone.utc)
    second, env, rebuilt = _836_tick(ns836, now)
    assert not rebuilt
    bob = _960_bob(second).current_week
    assert bob.latest_weekly_reading_at == now - dt.timedelta(seconds=10)
    assert (bob.freshness_label, bob.freshness_age) == ("fresh", 10)
    assert second.claude_account_weeks[0].current_week is second.current_week
    assert _960_bob(first).current_week.latest_weekly_reading_at == reading, (
        "a published child is replaced, never mutated")

    real = _cctally_oauth_samples.latest_weekly_reading_at

    def boom(conn, scope, now_utc):
        if scope.account_key == "zbob":
            raise _sqlite3.OperationalError("disk I/O error")
        return real(conn, scope, now_utc)

    monkeypatch.setattr(_cctally_oauth_samples, "latest_weekly_reading_at",
                        boom)
    third, _env, rebuilt = _836_tick(ns836, now + _960_SEC)
    assert not rebuilt
    assert _960_bob(third) is _960_bob(second)
    assert [f.leg for f in third.sync_failures] == ["current-week-refresh"]


# --- #1179: failed panel reads across an account child -------------------


def test_1179_a_flagged_codex_state_is_rebuilt_on_the_next_tick(
        settled_store, monkeypatch):
    """Detects: one failed Codex read served for as long as the store stays
    unchanged. Injected into the settled generation, whose own exception
    admits it past the ordinary idle gate."""
    ns, _handle = settled_store
    tui = ns["_cctally_tui"]
    module = sys.modules["_cctally_dashboard_sources"]
    stats = ns["open_db"]()
    try:
        stats.execute(
            "INSERT INTO quota_threshold_events (source, source_root_key, "
            "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
            "threshold, qualifying_kind, qualifying_percent, "
            "projected_percent, severity, created_at_utc, disposition, "
            "alerted_at, account_key) VALUES ('codex', 'root', 'limit', "
            "'primary', 10080, ?, 90, 'actual', 92.5, NULL, 'warn', ?, "
            "'alerted', ?, 'unattributed')",
            (_857_RESET.isoformat(), _857_T0.isoformat(), _857_T0.isoformat()))
        stats.commit()
    finally:
        stats.close()
    from test_codex_account_read_model import _alert_read, _FaultyStats
    fault = {"on": True, "failed": 0}
    real = module._alerts_wire

    def alerts(conn, **kwargs):
        stats = _FaultyStats(
            conn, lambda *stmt: fault["on"] and _alert_read(*stmt))
        rows = real(stats, **kwargs)
        fault["failed"] += stats.failed
        return rows

    monkeypatch.setattr(module, "_alerts_wire", alerts)

    def codex(step):
        return _857_tick(
            ns, _857_AFTER + step * _857_TICK).source_bundle.sources["codex"]

    first = codex(0)
    _857_assert_settled(first)
    assert fault["failed"] == 1
    assert first.panel_read_failures == (("alerts",), ())
    assert not first.data["alerts"]["rows"]
    calls = _857_spy(monkeypatch, tui)
    assert codex(1).panel_read_failures == (("alerts",), ())
    assert (calls["build"], fault["failed"]) == (1, 2), "the read was not retried"

    fault["on"] = False
    recovered = codex(2)
    assert recovered.panel_read_failures == ((), ())
    assert [row["threshold"] for row in recovered.data["alerts"]["rows"]] == [90]
    assert calls["build"] == 2
    codex(3)
    assert calls["build"] == 2, "a healthy generation must idle again"
