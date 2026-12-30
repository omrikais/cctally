"""The projection contract and the lock/ingest handoff (#500 Task 2).

Spec: ``docs/superpowers/specs/2026-08-14-500-codex-window-attribution-design.md``
§8, §8.1, §8.3, §8.4.

This design writes nothing to ``quota_window_snapshots``, so an operator
attribution fires no trigger and appears in no change-ledger entry. Left alone,
the projection certificate returns a confident no-op and the attribution never
reaches ``quota_window_blocks``. These tests pin the four points that close that
hole, and the lock/ingest handoff §8.1 says has to be BUILT rather than assumed.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import importlib
import json
import os
import sqlite3

import pytest

from conftest import load_script, redirect_paths
from tests._support_http import PRESENCE_BACKSTOP_SECONDS

UTC = dt.timezone.utc

ROOT = "rk"
ACCT_A = "a" * 32
ACCT_B = "b" * 32
WEEK = 10_080

WEEK_KEY = json.dumps({
    "limitId": "codex", "observedSlot": "primary", "source": "codex",
    "sourceRootKey": ROOT, "windowMinutes": WEEK,
}, sort_keys=True, separators=(",", ":"))

RESET = dt.datetime(2026, 8, 5, 4, 35, 6, tzinfo=UTC)
RAWS = (RESET, RESET + dt.timedelta(seconds=9))
NOW = RESET - dt.timedelta(days=1)


def _z(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    quota = importlib.import_module("_cctally_quota")
    cache_mod = importlib.import_module("_cctally_cache")
    jr = importlib.import_module("_cctally_journal")
    jl = importlib.import_module("_lib_journal")
    return ns, quota, cache_mod, jr, jl


def _write_alert_config(*, actual=(90, 95)):
    """Enable quota alert delivery with real thresholds.

    Both gates default OFF (`alerts.quota.enabled` is `False`), so a test that
    does not write this observes an `_evaluate_quota_alerts` that disarms and
    returns before examining a single threshold — which proves nothing about
    §8.4."""
    import _cctally_core

    _cctally_core.CONFIG_PATH.write_text(json.dumps({"alerts": {
        "enabled": True,
        "quota": {
            "enabled": True,
            "actual_thresholds": list(actual),
            "projected_thresholds": [],
            "rules": [],
        },
    }}) + "\n")


def _threshold_events(ns, account_key):
    conn = ns["open_db"]()
    try:
        return [
            (int(row[0]), str(row[1])) for row in conn.execute(
                "SELECT threshold, disposition FROM quota_threshold_events "
                " WHERE source='codex' AND account_key = ? "
                "   AND orphaned_at IS NULL "
                " ORDER BY threshold", (account_key,))
        ]
    finally:
        conn.close()


def _seed_window(ns, *, reset=RESET, raws=RAWS, account_key=None,
                 key=WEEK_KEY, root=ROOT, offset_base=100, used_percents=None,
                 observed_model="gpt-5"):
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT INTO codex_source_roots "
            "(source_root_key, canonical_root_path, first_seen_utc, "
            " last_seen_utc) VALUES (?,?,?,?) "
            "ON CONFLICT(source_root_key) DO UPDATE SET "
            "  last_seen_utc=excluded.last_seen_utc",
            (root, f"/codex/{root}", _z(NOW), _z(NOW)),
        )
        for index, raw in enumerate(raws):
            conn.execute(
                "INSERT INTO quota_window_snapshots "
                "(source, source_root_key, source_path, line_offset,"
                " captured_at_utc, observed_slot, logical_limit_key, limit_id,"
                " limit_name, window_minutes, used_percent, resets_at_utc,"
                " observed_model, account_key, canonical_resets_at_utc) "
                "VALUES ('codex',?,?,?,?,'primary',?,'codex',NULL,?,?,?,"
                "        ?,?,?)",
                (root, f"/codex/{root}/rollout.jsonl", offset_base + index,
                 _z(reset - dt.timedelta(days=6, hours=index)), key, WEEK,
                 (float(index + 1) * 5.0 if used_percents is None
                  else float(used_percents[index])),
                 _z(raw), observed_model, account_key, _z(reset)),
            )
        conn.commit()
    finally:
        conn.close()


def _record_attribution(ns, jr, jl, *, account_key=ACCT_A, witnesses=RAWS,
                        canonical=RESET, key=WEEK_KEY, root=ROOT,
                        at="2026-08-14T00:00:00Z"):
    """Append the real op and replay it, the way Task 3's apply sequence will."""
    op = jl.make_codex_window_attribution(
        at=at, account_key=account_key, source_root_key=root,
        logical_limit_key=key, observed_slot="primary", window_minutes=WEEK,
        raw_resets_at_utc=[_z(w) for w in witnesses],
        canonical_resets_at_utc=_z(canonical),
    )
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        jr._apply_window_attribution_records(conn, [op])
        conn.commit()
    finally:
        conn.close()
    return op


def _blocks(ns):
    conn = ns["open_db"]()
    try:
        conn.row_factory = sqlite3.Row
        # `orphaned_at IS NULL` is the read model's own predicate: the sweep
        # MARKS an obsolete block rather than deleting it, so a query without it
        # would report a swept row as live and this file would assert nothing.
        return [
            dict(row) for row in conn.execute(
                "SELECT source_root_key, account_key, resets_at_utc, "
                "       current_percent FROM quota_window_blocks "
                " WHERE source='codex' AND orphaned_at IS NULL "
                " ORDER BY resets_at_utc, account_key")
        ]
    finally:
        conn.close()


def _all_blocks(ns):
    conn = ns["open_db"]()
    try:
        return [
            (row[0], row[1] is not None) for row in conn.execute(
                "SELECT account_key, orphaned_at FROM quota_window_blocks "
                " WHERE source='codex' ORDER BY account_key")
        ]
    finally:
        conn.close()


def _revision(ns):
    import _cctally_cache as cache_mod

    conn = ns["open_cache_db"]()
    try:
        return cache_mod.codex_window_attribution_revision(conn)
    finally:
        conn.close()


# ── the attribution revision ─────────────────────────────────────────────────

def test_replaying_an_attribution_advances_the_revision(env):
    ns, _quota, _cache_mod, jr, jl = env
    assert _revision(ns) == 0
    _record_attribution(ns, jr, jl)
    assert _revision(ns) == 1


def test_the_replay_cursor_and_the_revision_are_separate(env):
    """§8.3 point four. The journal replay cursor advances on ALL traffic;
    keying the certificate on it would invalidate the quota projection
    continuously and degrade the targeted path into full re-projection."""
    ns, _quota, cache_mod, jr, jl = env
    _record_attribution(ns, jr, jl)
    before = _revision(ns)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache_mod.store_codex_window_attribution_cursor(
            conn, ("observations-2026-08.jsonl", 4096))
        conn.commit()
        cursor = cache_mod.load_codex_window_attribution_cursor(conn)
    finally:
        conn.close()
    assert cursor == ("observations-2026-08.jsonl", 4096)
    assert _revision(ns) == before


# ── the certificate binds the revision ───────────────────────────────────────

def test_the_certificate_is_declined_once_the_revision_moves(env):
    ns, quota, _cache_mod, jr, jl = env
    _seed_window(ns)
    quota.reconcile_codex_quota_projection(now=NOW)
    conn = ns["open_cache_db"]()
    try:
        assert quota.load_codex_quota_projection_certificate(conn) is not None
    finally:
        conn.close()

    _record_attribution(ns, jr, jl)
    conn = ns["open_cache_db"]()
    try:
        assert quota.load_codex_quota_projection_certificate(conn) is None, (
            "a certificate computed against an older attribution revision "
            "must not read as current")
        payload = quota._codex_quota_projection_certificate_payload(conn)
        assert quota._certificate_attribution_revision(payload) == 0
    finally:
        conn.close()


# ── the dirty-unit scope ─────────────────────────────────────────────────────

def test_the_scope_includes_a_retracted_record(env):
    ns, quota, _cache_mod, jr, jl = env
    _seed_window(ns)
    _record_attribution(ns, jr, jl)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("UPDATE codex_window_attributions "
                     "SET retracted_by_op_id = 'o:gone'")
        conn.commit()
        scope = quota.codex_attribution_projection_scope(conn)
    finally:
        conn.close()
    assert scope is not None and scope["units"], (
        "a tombstoned record names precisely the unit whose materialized rows "
        "have to be swept")


# ── end to end: the attribution reaches quota_window_blocks ──────────────────

def test_an_attribution_reaches_quota_window_blocks(env):
    """The whole point of §8.3. Without the certificate revision and the
    attribution scope this reconcile is a confident no-op and the block keeps
    the `unattributed` account forever."""
    ns, quota, _cache_mod, jr, jl = env
    _seed_window(ns)
    quota.reconcile_codex_quota_projection(now=NOW)
    assert [row["account_key"] for row in _blocks(ns)] == ["unattributed"]

    _record_attribution(ns, jr, jl)
    quota.reconcile_codex_quota_projection(now=NOW)
    blocks = _blocks(ns)
    assert [row["account_key"] for row in blocks] == [ACCT_A], (
        "one block, owned by the asserted account — not two")
    assert (ACCT_A, False) in _all_blocks(ns)
    assert ("unattributed", True) in _all_blocks(ns), (
        "the obsolete block is swept, which is what stops one window rendering "
        "twice at the same reset instant")


SPARK_MODEL = "gpt-5.3-codex-spark"
SPARK_KEY = json.dumps({
    "limitId": "codex", "modelPool": SPARK_MODEL, "observedSlot": "primary",
    "source": "codex", "sourceRootKey": ROOT, "windowMinutes": WEEK,
}, sort_keys=True, separators=(",", ":"))


def test_an_attribution_over_a_two_pool_window_loads_the_complete_unit(env):
    """Detects #1071's attribution twin: an attribution over the standard
    window of a two-pool weekly unit re-projected the unit from the standard
    spelling's rows alone, so the sweep orphaned the Spark sibling block the
    assertion never owned. Ownership sentinels: the rows the assertion owns
    change owner; the rows in the same unit it does not own keep theirs."""
    ns, quota, _cache_mod, jr, jl = env
    from helpers.quota_projection_dump import (
        canonical_projection_dump, raw_load_recorder)

    _seed_window(ns)  # the standard pool, offsets 100-101
    _seed_window(ns, key=SPARK_KEY, offset_base=200,
                 observed_model=SPARK_MODEL)  # the Spark pool, same unit
    quota.reconcile_codex_quota_projection(now=NOW)
    primed = _all_blocks(ns)
    assert primed == [("unattributed", False), ("unattributed", False)], primed

    _record_attribution(ns, jr, jl)
    with raw_load_recorder(quota) as loaded:
        quota.reconcile_codex_quota_projection(now=NOW)
    assert loaded.unbounded_calls == 0, "premise: the pass was scoped"
    assert {offset for _path, offset in loaded.row_identities} == {
        100, 101, 200, 201}, (
        f"the attribution pass loaded {sorted(loaded.row_identities)}, not the "
        f"unit's complete two-pool population")

    conn = ns["open_db"]()
    try:
        live = sorted(
            ("spark" if "modelPool" in str(row[0]) else "standard", str(row[1]))
            for row in conn.execute(
                "SELECT logical_limit_key, account_key FROM quota_window_blocks"
                " WHERE source='codex' AND orphaned_at IS NULL"))
        scoped = canonical_projection_dump(conn)
    finally:
        conn.close()
    assert live == [("spark", "unattributed"), ("standard", ACCT_A)], live

    quota.reconcile_codex_quota_projection(now=NOW, force_full=True)
    conn = ns["open_db"]()
    try:
        oracle = canonical_projection_dump(conn)
    finally:
        conn.close()
    assert scoped == oracle


def test_a_retraction_reaches_quota_window_blocks_too(env):
    ns, quota, _cache_mod, jr, jl = env
    _seed_window(ns)
    op = _record_attribution(ns, jr, jl)
    quota.reconcile_codex_quota_projection(now=NOW)
    assert [row["account_key"] for row in _blocks(ns)] == [ACCT_A]

    tombstone = jl.make_codex_window_attribution_retract(
        at="2026-08-15T00:00:00Z", account_key=ACCT_A, source_root_key=ROOT,
        logical_limit_key=WEEK_KEY, observed_slot="primary",
        window_minutes=WEEK, raw_resets_at_utc=[_z(w) for w in RAWS],
        canonical_resets_at_utc=_z(RESET), retracted_assertion_ids=[op["id"]],
    )
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        jr._apply_window_attribution_records(conn, [tombstone])
        conn.commit()
    finally:
        conn.close()

    quota.reconcile_codex_quota_projection(now=NOW)
    blocks = _blocks(ns)
    assert [row["account_key"] for row in blocks] == ["unattributed"], (
        "the obsolete block must be SWEPT, not left beside a new one")


# ── §8.4: no historical alert dispatch ───────────────────────────────────────

def test_re_projecting_history_dispatches_no_historical_alert(env):
    """Re-projecting months of windows under a newly named account must not
    dispatch the crossings those windows satisfied last winter.

    The mechanism is NOT the empty ``alert_eligible_root_keys`` default. The
    caller that matters is the Codex hook, which passes a NON-empty eligible-root
    set, and Task 2's attribution scope is unioned into ``dirty_units`` inside
    the same ``reconcile_codex_quota_projection`` the hook calls — so
    ``_evaluate_quota_alerts`` really does run over re-projected history there.
    What suppresses dispatch is that an attributed group produces a NEW
    ``QuotaWindowIdentity`` (the account key is part of it), so
    ``_activate_quota_rule`` reports ``changed=True`` and every already-satisfied
    crossing is written ``disposition='suppressed_backfill'`` and skipped
    without queueing; on a later tick with ``changed=False`` only observations
    captured after the activation boundary qualify.

    So this test runs the hook's own shape, with delivery enabled and thresholds
    the seeded window has already crossed."""
    ns, quota, _cache_mod, jr, jl = env
    _write_alert_config(actual=(90, 95))
    _seed_window(ns, used_percents=(92.0, 96.0))

    armed = quota.reconcile_codex_quota_projection(
        now=NOW, alert_eligible_root_keys=[ROOT])
    assert armed.alerts_dispatched == 0
    assert _threshold_events(ns, "unattributed") == [
        (90, "suppressed_backfill"), (95, "suppressed_backfill")], (
        "the fixture must actually cross the configured thresholds, or the "
        "assertion below is about an empty table")

    _record_attribution(ns, jr, jl)
    result = quota.reconcile_codex_quota_projection(
        now=NOW, alert_eligible_root_keys=[ROOT])

    assert [row["account_key"] for row in _blocks(ns)] == [ACCT_A], (
        "the re-projection really did run under the newly named account")
    assert _threshold_events(ns, ACCT_A) == [
        (90, "suppressed_backfill"), (95, "suppressed_backfill")], (
        "history re-projected under a new account must be suppressed, never "
        "dispatched")
    assert result.alerts_dispatched == 0, "no historical alert was queued"


# ── §8.1: the lock and ingest handoff ────────────────────────────────────────

def _busy(path) -> bool:
    """Whether an EXCLUSIVE flock on ``path`` is unavailable to a new fd.

    A separate ``os.open`` is a separate open file description, so ``flock``
    contends with this process's own hold exactly as another process would.
    """
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def test_the_apply_lock_owner_releases_the_cache_flocks_only(env):
    ns, _quota, _cache_mod, _jr, _jl = env
    import _cctally_core as core
    import _cctally_rederive as rederive

    with rederive.codex_attribution_apply_locks(timeout=PRESENCE_BACKSTOP_SECONDS) as owner:
        assert _busy(core.CACHE_LOCK_PATH)
        assert _busy(core.CACHE_LOCK_CODEX_PATH)
        assert _busy(core.JOURNAL_INGEST_LOCK_PATH)
        assert _busy(core.STATS_LOCK_MAINTENANCE_PATH)

        owner.release_cache_flocks()

        assert not _busy(core.CACHE_LOCK_PATH)
        assert not _busy(core.CACHE_LOCK_CODEX_PATH)
        assert _busy(core.JOURNAL_INGEST_LOCK_PATH), (
            "the stats transaction still has to run under the ingest lock")
        assert _busy(core.STATS_LOCK_MAINTENANCE_PATH)

    assert not _busy(core.JOURNAL_INGEST_LOCK_PATH)
    assert not _busy(core.STATS_LOCK_MAINTENANCE_PATH)


def test_releasing_the_cache_flocks_twice_is_a_no_op(env):
    ns, _quota, _cache_mod, _jr, _jl = env
    import _cctally_core as core
    import _cctally_rederive as rederive

    with rederive.codex_attribution_apply_locks(timeout=PRESENCE_BACKSTOP_SECONDS) as owner:
        owner.release_cache_flocks()
        owner.release_cache_flocks()
        assert _busy(core.JOURNAL_INGEST_LOCK_PATH)


def test_the_ordinary_ingest_cannot_run_under_the_apply_lock_set(env):
    """The deadlock §8.1 exists to avoid, stated as an executable fact:
    `run_stats_ingest` unconditionally reacquires maintenance and ingest, so
    calling it while already holding them is a timeout, not a reentrant no-op."""
    ns, _quota, _cache_mod, jr, _jl = env
    import _cctally_rederive as rederive

    with rederive.codex_attribution_apply_locks(timeout=PRESENCE_BACKSTOP_SECONDS) as owner:
        owner.release_cache_flocks()
        result = jr.run_stats_ingest(mode="opportunistic", timeout_s=0.2)
    assert result.ran is False


def test_locks_held_declines_automatic_correction_recovery(env, monkeypatch):
    """The decline BRANCH, exercised rather than asserted from a signature.

    Recovery works by unwinding every lock and re-seeking maintenance EXCLUSIVE
    in total order, which it cannot do while the caller owns the set, so the
    signal is re-raised with its own guidance and `_recover_completed_correction`
    is never reached."""
    _ns, _quota, _cache_mod, jr, _jl = env
    calls = []
    signal = jr.CorrectionRebuildRequired(
        "correction", batch_id="batch:locked", event_id="sa:locked",
        high_water=("observations-2026-08.jsonl", 1),
        expected_metadata=(1, "active", "sha256:x", "batch:locked"),
        recovery_eligible=True,
    )

    def _always_signal(**_kwargs):
        calls.append("attempt")
        raise signal

    monkeypatch.setattr(jr, "_run_stats_ingest_once", _always_signal)
    monkeypatch.setattr(
        jr, "_recover_completed_correction",
        lambda *_args, **_kwargs: calls.append("recovery"))

    with pytest.raises(jr.CorrectionRebuildRequired) as raised:
        jr.run_stats_ingest(mode="authoritative", locks_held=True)
    assert "holds the stats maintenance and ingest locks" in str(raised.value)
    assert raised.value.batch_id == "batch:locked"
    assert calls == ["attempt"], "recovery must never be attempted"

    # Without the flag the very same signal DOES reach recovery, so the
    # assertion above is about `locks_held` and not about the signal.
    calls.clear()
    with pytest.raises(jr.CorrectionRecoveryError):
        jr.run_stats_ingest(mode="authoritative")
    assert calls == ["attempt", "recovery", "attempt"]


def test_a_malformed_cursor_restarts_the_range_from_zero(env):
    """`_journal_cursor_order_key`'s docstring says both functions treat an
    unplaceable cursor the same way — sort it first, restart from the beginning
    — and until now `_iter_range_with_segments` unpacked it outside any guard
    and would have raised instead. Unreachable today because both loaders
    validate, and a from-zero pass is always sound because every apply is
    idempotent on its natural key."""
    import _cctally_journal as journal_mod

    ns, _quota, _cache_mod, jr, jl = env
    jr.append_record(jl.make_codex_window_attribution(
        at="2026-08-14T00:00:00Z", account_key=ACCT_A, source_root_key=ROOT,
        logical_limit_key=WEEK_KEY, observed_slot="primary",
        window_minutes=WEEK, raw_resets_at_utc=[_z(RAWS[0])],
        canonical_resets_at_utc=_z(RESET),
    ))
    segments = journal_mod.list_segments()
    high_water = journal_mod.journal_high_water()
    for malformed in ("not-a-pair", 17, ("seg-that-does-not-exist", 0)):
        seen = list(journal_mod._iter_range_with_segments(
            malformed, high_water, segments))
        assert seen, malformed


def test_the_lock_accepting_ingest_is_the_same_path(env):
    """A second, subtly different ingest path is a worse outcome than the
    deadlock it avoids, so the parameter must reach the SAME cycle."""
    import _cctally_journal as journal_mod
    import inspect

    source = inspect.getsource(journal_mod._run_stats_ingest_once)
    assert source.count("_run_cycle(") == 1
    assert "locks_held" in inspect.signature(
        journal_mod.run_stats_ingest).parameters
    assert "locks_held" in inspect.signature(
        journal_mod._run_stats_ingest_once).parameters
