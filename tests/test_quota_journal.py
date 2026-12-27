"""Task 7 — Codex quota journaling.

Covers the Codex-side reroute onto the 6a ingest machinery:

  * Item 1 — ``sync_codex_cache`` appends a Codex quota ``obs`` per newly-read
    observation (the durable truth for the evaporating rollout JSONL), keeping
    the direct cache.db write byte-identical.
  * Item 2 — the ``QUOTA_APPLIER`` cache leg materializes those obs into cache.db
    ``quota_window_snapshots`` under the NON-BLOCKING global cache writer lock
    followed by ``cache.db.codex.lock``, and PREFIX-STOPS on either busy flock
    so the scalar cursor never advances past an unmaterialized obs.
  * Item 3 — ``reconcile_codex_quota_projection`` runs its stats writes through
    the single-flight ingest cycle (covered end-to-end by the existing
    ``test_codex_quota_projection`` suite; this file adds the journaling seam).
  * Item 4 — the on-demand codex budget firing routes through the cycle's
    ``codex_apply`` seam, so its ``budget_milestones`` crossing is journaled as a
    ``budget`` evt and its alert dispatches post-commit.
  * Item 5 — a genuine arming activation journals a ``quota_alert_arming`` evt
    whose ``activated_at_utc`` survives replay; a reconcile over the replayed
    arming honors it (no historical re-fire).

#977 / #981 Part C (bounded quota-index recovery) adds the section at the end
of this file. Writer census, verified for spec C2 against the tree at
`f61413cc6`: exactly two production code paths write a Codex quota
observation (`t=obs`, `provider=codex`, `payload.kind=quota_window_snapshot`)
into the journal.

  * ``_cctally_cache._append_codex_quota_obs`` — the ingest path, through
    ``append_codex_quota_batch``: journal first, keys second, under one
    leaf-lock hold.
  * ``_cctally_journal._export_quota_obs`` — the one-time stats cutover, which
    publishes a bootstrap segment by rename (``_write_bootstrap_segment``)
    without appending keys. That publication now deletes the index sidecar
    under the leaf lock, so the next load sees an invalid index and rebuilds,
    as C2 requires of any writer that does not append its keys.

No other producer constructs that payload kind (``bin/build-journal-benchmark-
fixture.py`` writes one only into a fixture). The stats-side projection reads
quota rows from cache.db, whose UNIQUE ``(source, source_path, line_offset,
logical_limit_key)`` absorbs a duplicate journal record (``INSERT OR IGNORE``,
or for a decision-covered row a deterministic, convergent ``DO UPDATE`` of the
account key), so the duplicate allowances C2 names stay harmless.

Isolation mirrors tests/test_quota_alerts.py + tests/test_journal_ingest.py:
``load_script()`` drops cached ``_cctally_*`` siblings and reloads fresh, so the
journal/quota siblings are imported AFTER it; ``redirect_paths`` sets the tmp
JOURNAL_DIR / data dir and ``sys.modules["cctally"]``.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import fcntl
import importlib
import json
import os
import shutil
import sqlite3
import sys
import types
import uuid
from pathlib import Path

import pytest

from conftest import load_script, redirect_paths

@pytest.fixture(autouse=True)
def _without_account_bound_cutover_chokepoint(monkeypatch):
    """This suite pins the exact bytes, offsets, line counts or prefix
    traversals of its own journal records, so the #825/#832 append-path
    cutover establishment (covered by tests/test_statusline_cutover_f1.py)
    is switched off through its test-harness opt-out."""
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")


UTC = dt.timezone.utc
RESET = "2026-07-15T15:00:00+00:00"
FIXED = dt.datetime(2026, 7, 15, 12, 0, 0, tzinfo=UTC)
CODEX_S1_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures" / "codex-parity" / "v1" / "rollouts" / "modern-full.jsonl"
)


def _load(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    quota = importlib.import_module("_cctally_quota")
    jr = importlib.import_module("_cctally_journal")
    jl = importlib.import_module("_lib_journal")
    return ns, quota, jr, jl


def _iso(hour: int, minute: int = 0) -> str:
    return dt.datetime(2026, 7, 15, hour, minute, tzinfo=UTC).isoformat()


def _journal_lines(jr, jl):
    core = importlib.import_module("_cctally_core")
    out = []
    for seg in jr.list_segments():
        for raw in (core.JOURNAL_DIR / seg).read_bytes().splitlines():
            rec = jl.decode_line(raw)
            if rec is not None:
                out.append(rec)
    return out


def _codex_quota_obs(jl, *, source_root_key, source_path, line_offset,
                     captured_at_utc, used_percent=10.0,
                     logical_limit_key="limit-primary", observed_slot="primary",
                     window_minutes=300, at="2026-07-15T12:00:00Z",
                     resets_at_utc=RESET):
    return jl.make_obs(at=at, src="codex-quota", provider="codex", payload={
        "kind": "quota_window_snapshot",
        "source": "codex", "source_root_key": source_root_key,
        "source_path": source_path, "line_offset": line_offset,
        "captured_at_utc": captured_at_utc, "observed_slot": observed_slot,
        "logical_limit_key": logical_limit_key, "limit_id": "native-primary",
        "limit_name": "Primary", "window_minutes": window_minutes,
        "used_percent": used_percent, "resets_at_utc": resets_at_utc,
        "plan_type": "pro", "individual_limit_json": None, "reached_type": None,
        "observed_model": "gpt-5.3-codex",
    })


def _seed_quota(ns, *, root, observations, limit="limit-primary"):
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            """INSERT INTO codex_source_roots
               (source_root_key, canonical_root_path, first_seen_utc, last_seen_utc)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(source_root_key) DO UPDATE SET
                 last_seen_utc=excluded.last_seen_utc""",
            (root, f"/codex/{root}", _iso(10), _iso(10)),
        )
        conn.executemany(
            """INSERT INTO quota_window_snapshots
               (source, source_root_key, source_path, line_offset,
                captured_at_utc, observed_slot, logical_limit_key, limit_id,
                limit_name, window_minutes, used_percent, resets_at_utc,
                plan_type, individual_limit_json, reached_type)
               VALUES ('codex', ?, ?, ?, ?, 'primary', ?, 'native-primary',
                       'Primary', 300, ?, ?, 'pro', NULL, NULL)""",
            [(root, f"/codex/{root}/rollout.jsonl", off, captured, limit,
              pct, RESET) for captured, off, pct in observations],
        )
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES "
            "('codex_physical_mutation_seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1"
        )
        conn.commit()
    finally:
        conn.close()


def _write_quota_config(
    ns, *, actual=(90,), global_enabled=True, quota_enabled=True,
):
    core = importlib.import_module("_cctally_core")
    core.CONFIG_PATH.write_text(json.dumps({"alerts": {
        "enabled": global_enabled,
        "quota": {
            "enabled": quota_enabled,
            "actual_thresholds": list(actual),
            "projected_thresholds": [],
            "rules": [],
        },
    }}) + "\n")


# ==========================================================================
# Item 2 — QUOTA_APPLIER cache leg
# ==========================================================================

def test_quota_applier_materializes_obs_into_cache(tmp_path, monkeypatch):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()  # create the cache.db schema

    obs = _codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10), used_percent=42.0)
    jr.append_record(obs, now_utc=FIXED)

    res = jr.run_stats_ingest(mode="authoritative")
    assert res.ran and res.consumed == 1

    conn = ns["open_cache_db"]()
    try:
        rows = conn.execute(
            "SELECT source_root_key, line_offset, used_percent, observed_model "
            "FROM quota_window_snapshots WHERE source='codex'").fetchall()
    finally:
        conn.close()
    assert rows == [("root-a", 10, 42.0, "gpt-5.3-codex")]

    # cursor advanced past the fully-consumed obs
    assert jr.run_stats_ingest(mode="authoritative").consumed == 0


def test_quota_applier_advances_physical_sequence_only_on_row_change(
    tmp_path, monkeypatch,
):
    """The journal cache leg participates in the shared invalidation token.

    A durable observation can be replayed after a cursor recovery, so the
    sequence must advance with the first materialization but stay flat when
    ``INSERT OR IGNORE`` proves the quota row was already current.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    obs = _codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10), used_percent=42.0)
    decoded = [(obs, "seg", 100)]

    assert jr._quota_applier(decoded) is None
    conn = ns["open_cache_db"]()
    try:
        first = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_physical_mutation_seq'"
        ).fetchone()
    finally:
        conn.close()

    assert first == ("1",)
    assert jr._quota_applier(decoded) is None
    conn = ns["open_cache_db"]()
    try:
        second = conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_physical_mutation_seq'"
        ).fetchone()
    finally:
        conn.close()
    assert second == first, "an idempotent replay must not invalidate readers"


# --------------------------------------------------------------------------
# #496 S5b §4.3 — the cache leg advances the coverage certificate
# --------------------------------------------------------------------------

def _coverage(ns):
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        return cache.load_codex_journal_coverage_certificate(conn)
    finally:
        conn.close()


def _prime_coverage(ns, jr, covered, applied_through=None):
    """Store a certificate covering exactly ``covered``, as recovery would."""
    cache = importlib.import_module("_cctally_cache")
    kernel = importlib.import_module("_lib_cache_coverage")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache._store_codex_journal_coverage_certificate(
            conn,
            kernel.advance(
                None, covered=covered,
                applied_through=covered if applied_through is None
                else applied_through,
                pinned_vector=jr.coverage_pinned_vector(), physical_seq=0),
        )
        conn.commit()
    finally:
        conn.close()


def _settled_at(ns, jr, jl):
    """A store whose ingest cursor and coverage certificate both sit at the
    journal high water — the state a rebuild's recovery pass leaves behind.

    One obs is appended and consumed first, because a cycle's contiguity check
    compares the stored certificate against the cursor it STARTS from, and a
    fresh index starts from nothing.
    """
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10)), now_utc=FIXED)
    jr.run_stats_ingest(mode="authoritative")
    settled = jr.journal_high_water()
    _prime_coverage(ns, jr, settled)
    return settled


def test_the_cache_leg_advances_coverage_over_a_contiguous_batch(
    tmp_path, monkeypatch,
):
    """Spec §4.3: the leg owns a contiguous batch, so a predecessor covering
    exactly this cycle's starting cursor extends to its high water.

    This is the writer that keeps the F11 fast path alive between rebuilds. The
    rollout walk appends quota obs but cannot prove contiguity per file, so
    without this every rebuild after any Codex activity replays the whole
    journal into an intact cache.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    settled = _settled_at(ns, jr, jl)

    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=20, captured_at_utc=_iso(11)), now_utc=FIXED)
    grown = jr.journal_high_water()
    assert grown != settled, "the delta must move the high water"

    assert jr.run_stats_ingest(mode="authoritative").ran
    assert _coverage(ns)["coveredHighWater"] == [grown[0], grown[1]]


def test_the_cache_leg_refuses_to_advance_over_a_gap(tmp_path, monkeypatch):
    """"No writer mints a certificate forward over a gapped predecessor."

    A predecessor covering less than this cycle's starting cursor leaves records
    between the two that nobody proved applied. Extending it would assert
    coverage over them.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    settled = _settled_at(ns, jr, jl)
    _prime_coverage(ns, jr, (settled[0], 0))

    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=20, captured_at_utc=_iso(11)), now_utc=FIXED)
    assert jr.run_stats_ingest(mode="authoritative").ran
    assert _coverage(ns)["coveredHighWater"] == [settled[0], 0]


def test_the_cache_leg_mints_nothing_over_an_absent_certificate(
    tmp_path, monkeypatch,
):
    """Establishing coverage requires reading the journal, and only the
    rebuild's recovery pass does that. A writer that minted one here would be
    asserting coverage for every record before its own batch."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10)), now_utc=FIXED)
    assert _coverage(ns) is None, "the fixture must start with no certificate"
    assert jr.run_stats_ingest(mode="authoritative").ran
    assert _coverage(ns) is None


def test_a_direct_applier_call_advances_nothing(tmp_path, monkeypatch):
    """`cursor`/`covered_to` default to None, so a caller that does not know the
    cycle's range cannot mint coverage it cannot justify."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    _settled_at(ns, jr, jl)
    obs = _codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=20, captured_at_utc=_iso(11))
    jr.append_record(obs, now_utc=FIXED)
    before = _coverage(ns)
    assert jr._quota_applier([(obs, "seg", 100)]) is None
    assert _coverage(ns) == before


def _append_raw(jr, payload: bytes) -> int:
    """Append raw bytes to the newest segment; return its new size."""
    core = importlib.import_module("_cctally_core")
    path = core.JOURNAL_DIR / jr.list_segments()[-1]
    with open(path, "ab") as handle:
        handle.write(payload)
    return path.stat().st_size


def test_a_short_decode_does_not_freeze_the_certificate_forever(
    tmp_path, monkeypatch,
):
    """The covered boundary and the ingest cursor are DIFFERENT coordinates.

    A newline-terminated line that does not decode moves the cycle's cursor
    without moving the boundary the pass can honestly claim, so the certificate
    stores a `coveredHighWater` deliberately short of `appliedThrough`. Storing
    only the short one made the next cycle read the difference as a gap and
    discard the predecessor, and every later cycle did the same — the mechanism
    froze silently until a rebuild minted a fresh certificate.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    _settled_at(ns, jr, jl)

    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=20, captured_at_utc=_iso(11)), now_utc=FIXED)
    decoded_end = jr.journal_high_water()
    torn = _append_raw(jr, b"this line is not a journal record\n")
    assert torn > decoded_end[1], "the undecodable line must move the cursor"

    assert jr.run_stats_ingest(mode="authoritative").ran
    first = _coverage(ns)
    assert first["coveredHighWater"] == [decoded_end[0], decoded_end[1]], (
        "the claim stops at the last record the pass actually decoded"
    )
    assert first["appliedThrough"] == [decoded_end[0], torn], (
        "the cursor coordinate is carried separately, or the next cycle sees "
        "a gap that is not there"
    )

    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=30, captured_at_utc=_iso(12)), now_utc=FIXED)
    grown = jr.journal_high_water()
    assert jr.run_stats_ingest(mode="authoritative").ran
    assert _coverage(ns)["coveredHighWater"] == [grown[0], grown[1]], (
        "the next cycle must still be able to extend it"
    )


def test_an_outdated_interpretation_version_is_never_laundered_forward(
    tmp_path, monkeypatch,
):
    """`advance` re-stamps the CURRENT module constants and discards `prior`.

    Extending a certificate written under an older `interpretationVersion`
    therefore turns it into a current-version one, and the next rebuild skips
    exactly the replay the version bump exists to force. The constant's own
    docstring says such a certificate "is rejected rather than compared".
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    settled = _settled_at(ns, jr, jl)
    kernel = importlib.import_module("_lib_cache_coverage")
    cache = importlib.import_module("_cctally_cache")
    stale = dict(_coverage(ns))
    stale["interpretationVersion"] = kernel.INTERPRETATION_VERSION - 1
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache._store_codex_journal_coverage_certificate(conn, stale)
        conn.commit()
    finally:
        conn.close()

    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=20, captured_at_utc=_iso(11)), now_utc=FIXED)
    assert jr.run_stats_ingest(mode="authoritative").ran

    after = _coverage(ns)
    assert after["interpretationVersion"] == (
        kernel.INTERPRETATION_VERSION - 1), "it must not be re-stamped"
    assert after["coveredHighWater"] == [settled[0], settled[1]], (
        "and it must not have moved"
    )


def test_the_advanced_certificate_carries_the_post_bump_sequence(
    tmp_path, monkeypatch,
):
    """The sequence is read after the bump, inside the same transaction.

    Storing the pre-bump value would produce a certificate `certificate_is_valid`
    rejects on its very first use, which is indistinguishable from never having
    advanced at all.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    _settled_at(ns, jr, jl)
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=20, captured_at_utc=_iso(11)), now_utc=FIXED)
    assert jr.run_stats_ingest(mode="authoritative").ran

    kernel = importlib.import_module("_lib_cache_coverage")
    quota_mod = importlib.import_module("_cctally_quota")
    conn = ns["open_cache_db"]()
    try:
        seq = quota_mod.codex_physical_mutation_seq(conn)
    finally:
        conn.close()
    assert seq > 0, "the batch must have changed rows, or the bump never ran"
    ok, why = kernel.certificate_is_valid(
        _coverage(ns), pinned_vector=jr.coverage_pinned_vector(),
        physical_seq=seq)
    assert (ok, why) == (True, kernel.REASON_OK)


# --------------------------------------------------------------------------
# #496 S5b F11 — a rebuild over an intact cache takes no writer flock
# --------------------------------------------------------------------------

def _count_flock_acquisitions(monkeypatch):
    """Every cache-writer flock acquisition, by the paths it locked.

    A STRUCTURAL observable. An elapsed-time ceiling at fixture scale cannot
    fail and would certify nothing; zero acquisitions cannot pass vacuously
    either, which is why the paired recovery case asserts a non-empty list over
    the same fixture.
    """
    import _lib_cache_writer_lock as lock

    real = lock.acquire_cache_writer_flocks
    seen: list = []

    def record(global_path, provider_path, **kwargs):
        seen.append((str(global_path), str(provider_path)))
        return real(global_path, provider_path, **kwargs)

    monkeypatch.setattr(lock, "acquire_cache_writer_flocks", record)
    return seen


def _quota_rows(ns):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT source_root_key, line_offset, used_percent "
            "FROM quota_window_snapshots WHERE source='codex' "
            "ORDER BY line_offset").fetchall()
    finally:
        conn.close()


def _rebuild(jr):
    return jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))


def test_a_rebuild_over_an_intact_cache_acquires_zero_writer_flocks(
    tmp_path, monkeypatch,
):
    """The F11 property. Today every rebuild replays every retained observation
    into `cache.db` under both writer flocks whether or not the cache already
    holds them — 1.81 million observations and a 23.0 s hold on the maintainer's
    store, of the lock issue #297 blames for `database is locked`."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    for offset in (10, 20, 30):
        jr.append_record(_codex_quota_obs(
            jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
            line_offset=offset, captured_at_utc=_iso(10, offset // 10)), now_utc=FIXED)

    first = _rebuild(jr)
    assert first.quota_cache_coverage["status"] == "recovered", (
        "the first rebuild must replay, or the second proves nothing"
    )
    assert first.quota_cache_coverage["replayedObservations"] == 3
    expected = _quota_rows(ns)
    assert len(expected) == 3

    acquisitions = _count_flock_acquisitions(monkeypatch)
    second = _rebuild(jr)
    assert acquisitions == []
    assert second.quota_cache_coverage["status"] == "covered"
    assert second.quota_cache_coverage["replayedObservations"] == 0
    assert second.quota_lock_hold_seconds == 0.0
    assert _quota_rows(ns) == expected


def test_a_recovering_rebuild_does_acquire_them(tmp_path, monkeypatch):
    """Non-vacuity for the zero above: the same instrumentation over a rebuild
    that has no certificate must record acquisitions."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10)), now_utc=FIXED)
    acquisitions = _count_flock_acquisitions(monkeypatch)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    assert acquisitions != []


def _quota_flock_phases(monkeypatch, *, contend: bool):
    """The progress phases a rebuild writes, with the cache writer flocks
    either free or held by another descriptor at the recovery's first
    acquisition (released 0.3 s later)."""
    import threading

    import _lib_cache_writer_lock as lock
    import _lib_rebuild_progress as progress

    real = lock.acquire_cache_writer_flocks
    names: list = []
    acquisitions: list = []
    timers: list = []

    def acquire(global_path, provider_path, **kwargs):
        acquisitions.append(kwargs.get("timeout"))
        phases = [n for n in names if not n.startswith("waiting:")]
        if contend and not timers and phases[-1:] == ["rebuild:quota-leg"]:
            blocker = real(global_path, provider_path, timeout=None)
            assert blocker is not None
            timer = threading.Timer(
                0.3, lock.release_cache_writer_flocks, args=(blocker,))
            timers.append(timer)
            timer.start()
        return real(global_path, provider_path, **kwargs)

    monkeypatch.setattr(lock, "acquire_cache_writer_flocks", acquire)
    progress.install(lambda name, counters, forced: names.append(name))
    return names, acquisitions, timers


@pytest.mark.parametrize("contend", [False, True])
def test_997_quota_flock_wait_is_reported_only_when_contended(
    tmp_path, monkeypatch, contend,
):
    """#997 D9: free flocks are taken on a first non-blocking try and write
    no `waiting:quota-flocks` phase (two forced progress writes per chunk
    otherwise); held flocks are a wait, and it is reported."""
    import _lib_rebuild_progress as progress

    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10)), now_utc=FIXED)
    names, acquisitions, timers = _quota_flock_phases(
        monkeypatch, contend=contend)
    try:
        result = _rebuild(jr)
    finally:
        progress.uninstall()
        for timer in timers:
            timer.join()
    assert result.quota_cache_coverage["status"] == "recovered"
    assert acquisitions, "the recovery took no flock; the test proves nothing"
    assert "rebuild:quota-leg" in names
    if contend:
        assert timers, "the recovery's acquisition was never contended"
        assert "waiting:quota-flocks" in names
    else:
        assert "waiting:quota-flocks" not in names


def test_a_late_append_invalidates_coverage_and_replays(tmp_path, monkeypatch):
    """Spec §7 case 4, and the case that establishes the certificate's own
    correctness. An append after certificate creation but before the rebuild
    changes an extent without changing a name, so a name-bound root would stay
    valid while the cache lacked that observation."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10)), now_utc=FIXED)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"

    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=20, captured_at_utc=_iso(11)), now_utc=FIXED)
    acquisitions = _count_flock_acquisitions(monkeypatch)
    result = _rebuild(jr)
    assert acquisitions != [], "the late append must force a recovery pass"
    assert result.quota_cache_coverage["status"] == "recovered"
    assert result.quota_cache_coverage["reason"] == "identityRoot"
    assert [row[1] for row in _quota_rows(ns)] == [10, 20]


def test_a_destructive_clear_forces_the_next_rebuild_to_replay(
    tmp_path, monkeypatch,
):
    """`_clear_codex_derived_rows` deletes the physical quota state the
    certificate describes. Leaving it would make it stale-valid, and the fast
    path would then skip a replay the cache genuinely needs."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10)), now_utc=FIXED)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    assert _rebuild(jr).quota_cache_coverage["status"] == "covered"

    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache._clear_codex_derived_rows(conn)
        conn.commit()
    finally:
        conn.close()
    assert _quota_rows(ns) == []

    result = _rebuild(jr)
    assert result.quota_cache_coverage["status"] == "recovered"
    assert result.quota_cache_coverage["reason"] == "absent"
    assert [row[1] for row in _quota_rows(ns)] == [10]


def test_the_projection_is_identical_on_the_covered_and_replayed_paths(
    tmp_path, monkeypatch,
):
    """The intact path must still produce the correct quota projection. Skipping
    the replay changes what the leg WRITES to `cache.db`, never what the stats
    projection reads out of it."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    # A registered source root, because `_cache_root_keys` is what makes the
    # projection non-empty and the journal obs alone never write one.
    _seed_quota(ns, root="root-a", observations=[(_iso(9), 1, 5.0)])
    for offset in (10, 20):
        jr.append_record(_codex_quota_obs(
            jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
            line_offset=offset, captured_at_utc=_iso(10, offset // 10)), now_utc=FIXED)

    def _projection():
        # Named columns rather than `*`: the row carries a per-rebuild
        # `generation`, which differs between any two rebuilds for reasons that
        # have nothing to do with which coverage path ran.
        conn = __import__("sqlite3").connect(
            str(importlib.import_module("_cctally_core").DB_PATH))
        try:
            return conn.execute(
                "SELECT source, source_root_key, logical_limit_key, "
                "observed_slot, window_minutes, resets_at_utc, "
                "nominal_start_at_utc, first_observed_at_utc, "
                "last_observed_at_utc, first_percent, current_percent, "
                "last_source_path, last_line_offset, account_key, "
                "physical_group_key, physical_group_digest "
                "FROM quota_window_blocks ORDER BY source_root_key, "
                "logical_limit_key, resets_at_utc").fetchall()
        finally:
            conn.close()

    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    replayed = _projection()
    assert replayed, "the projection must be non-empty, or this compares nothing"
    assert _rebuild(jr).quota_cache_coverage["status"] == "covered"
    assert _projection() == replayed


def test_quota_applier_converges_cross_batch_records_by_physical_order(
        tmp_path, monkeypatch):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        records = (
            _codex_quota_obs(
                jl, source_root_key="root-a",
                source_path="/codex/root-a/z.jsonl", line_offset=20,
                captured_at_utc=_iso(10), resets_at_utc=_iso(19, 20)),
            _codex_quota_obs(
                jl, source_root_key="root-a",
                source_path="/codex/root-a/a.jsonl", line_offset=10,
                captured_at_utc=_iso(10, 1), resets_at_utc=_iso(19, 0)),
            _codex_quota_obs(
                jl, source_root_key="root-a",
                source_path="/codex/root-a/m.jsonl", line_offset=30,
                captured_at_utc=_iso(10, 2), resets_at_utc=_iso(19, 10)),
        )
        for record in records:
            conn.execute("BEGIN IMMEDIATE")
            jr._apply_quota_records(conn, [record])
            conn.commit()

        anchors = {
            row[0] for row in conn.execute(
                "SELECT canonical_resets_at_utc "
                "FROM quota_window_snapshots WHERE source='codex'")
        }
        assert anchors == {"2026-07-15T19:00:00Z"}
    finally:
        conn.close()


def test_quota_applier_prefix_stops_on_busy_codex_flock(tmp_path, monkeypatch):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    core = importlib.import_module("_cctally_core")

    # A non-quota obs at index 0, a codex quota obs at index 1.
    non_quota = jl.make_obs(
        at="2026-07-15T12:00:00Z", src="statusline", provider="claude",
        payload={"week_start_date": "2026-07-15", "weekly_percent": 1.0})
    quota_obs = _codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10))
    decoded = [(non_quota, "seg", 0), (quota_obs, "seg", 100)]

    # Hold the codex flock (a second open() fd competes even in-process — BSD
    # flock is per-open-file-description) so the applier sees it busy.
    held = os.open(str(core.CACHE_LOCK_CODEX_PATH), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        stop = jr._quota_applier(decoded)
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
    assert stop == 1, "prefix-stop at the FIRST codex quota obs index"

    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source='codex'").fetchone()[0] == 0, "nothing materialized"
    finally:
        conn.close()

    # Flock free now -> the remainder materializes, full consumption (None).
    assert jr._quota_applier(decoded) is None
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source='codex'").fetchone()[0] == 1
    finally:
        conn.close()


def test_quota_applier_prefix_stops_on_busy_global_writer_flock(
    tmp_path, monkeypatch
):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    core = importlib.import_module("_cctally_core")

    quota_obs = _codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=10, captured_at_utc=_iso(10))
    decoded = [(quota_obs, "seg", 100)]

    held = os.open(str(core.CACHE_LOCK_PATH), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        assert jr._quota_applier(decoded) == 0
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)

    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source='codex'").fetchone()[0] == 0
    finally:
        conn.close()


# ==========================================================================
# Item 1 — sync_codex_cache appends a Codex quota obs per observation
# ==========================================================================

def test_sync_codex_cache_appends_quota_obs(tmp_path, monkeypatch):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    provider_root = tmp_path / "fake-codex-home"
    rollout = provider_root / "sessions" / "2026" / "07" / "15" / "rollout-s1.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(CODEX_S1_FIXTURE, rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))

    # Cut over the (empty) stats.db FIRST — matching production ordering, where
    # the one-time §8 cutover runs before any Codex sync writes cache quota rows,
    # so the bootstrap carries no quota obs. Otherwise the reconcile's own
    # ``open_db`` (invoked at the tail of ``sync_codex_cache``) would cut over a
    # legacy stats.db and re-export the just-written cache quota rows as bootstrap
    # obs, double-counting them here (DB journal redesign §8).
    ns["open_db"]().close()

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    conn = ns["open_cache_db"]()
    try:
        cache_rows = conn.execute(
            "SELECT line_offset, used_percent FROM quota_window_snapshots "
            "WHERE source='codex'").fetchall()
    finally:
        conn.close()
    assert cache_rows, "the S1 fixture must carry quota events"

    obs = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "obs" and line.get("provider") == "codex"
        and (line.get("payload") or {}).get("kind") == "quota_window_snapshot"
    ]
    assert len(obs) == len(cache_rows), "one journal obs per materialized row"
    obs_keys = {(o["payload"]["line_offset"], o["payload"]["used_percent"]) for o in obs}
    assert obs_keys == {(r[0], r[1]) for r in cache_rows}


def test_quota_obs_replay_has_stable_identity(tmp_path, monkeypatch):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    row = (
        "codex", "root-a", "/codex/root-a/r.jsonl", 10, _iso(10),
        "primary", "limit-primary", "native-primary", "Primary", 300,
        42.0, RESET, "pro", None, None, "gpt-5.3-codex",
        None,  # #341 trailing account_key (unattributed -> obs omits `account`)
        # #416 §4.2 trailing canonical_resets_at_utc. Deliberately NOT journaled:
        # the anchor is a property of the observation's POPULATION, not of the
        # observation, so freezing it into the append-only record would both
        # prevent a later ingest from correcting it and change the payload's
        # content id, breaking the natural-key dedup that keeps replay idempotent.
        None,
    )

    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T12:00:00Z")
    cache_mod._append_codex_quota_obs([row])
    core = importlib.import_module("_cctally_core")
    dedupe_index = core.JOURNAL_DIR / ".quota-observation-keys"
    assert dedupe_index.exists()

    # Simulate the next short-lived hook process: it must reload the compact
    # durable index, not rescan the potentially multi-gigabyte journal.
    jr._QUOTA_DEDUP_DIR = None
    jr._QUOTA_DEDUP_KEYS.clear()
    jr._QUOTA_DEDUP_LOADED = False
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T13:00:00Z")
    cache_mod._append_codex_quota_obs([row])

    obs = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "obs"
        and (line.get("payload") or {}).get("kind") == "quota_window_snapshot"
    ]
    assert len(obs) == 1, (
        "re-reading the same rollout bytes must not grow the durable journal"
    )
    assert obs[0]["at"] == _iso(10)


def test_quota_obs_upgrade_dedupes_legacy_command_time_identity(
    tmp_path, monkeypatch,
):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    row = (
        "codex", "root-a", "/codex/root-a/r.jsonl", 10, _iso(10),
        "primary", "limit-primary", "native-primary", "Primary", 300,
        42.0, RESET, "pro", None, None, "gpt-5.3-codex",
        None,  # #341 trailing account_key (unattributed -> obs omits `account`)
        # #416 §4.2 trailing canonical_resets_at_utc. Deliberately NOT journaled:
        # the anchor is a property of the observation's POPULATION, not of the
        # observation, so freezing it into the append-only record would both
        # prevent a later ingest from correcting it and change the payload's
        # content id, breaking the natural-key dedup that keeps replay idempotent.
        None,
    )

    # v1.80.1 used the later sync command clock as `at`, so the same retained
    # source row had a different content id from the stable-clock form.
    legacy = _codex_quota_obs(
        jl,
        source_root_key="root-a",
        source_path="/codex/root-a/r.jsonl",
        line_offset=10,
        captured_at_utc=_iso(10),
        used_percent=42.0,
        at="2026-07-15T12:00:00Z",
    )
    jr.append_record(legacy, now_utc=FIXED)

    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T13:00:00Z")
    cache_mod._append_codex_quota_obs([row])

    obs = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "obs"
        and (line.get("payload") or {}).get("kind") == "quota_window_snapshot"
    ]
    assert len(obs) == 1, (
        "the upgrade must recognize an existing quota row by its table natural "
        "key even though v1.80.1 gave it a command-time content id"
    )


# ==========================================================================
# Item 5 — quota_alert_arming journaled state + replay honored
# ==========================================================================

def test_arming_journaled_and_replay_honored(tmp_path, monkeypatch):
    ns, quota, jr, jl = _load(tmp_path, monkeypatch)
    _seed_quota(ns, root="root-a", observations=[(_iso(10), 10, 95.0)])
    _write_quota_config(ns, actual=(90,))
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)

    # Reconcile #1 (eligible): a fresh fingerprint activates -> the arming state
    # is journaled as a `quota_alert_arming` evt (Item 5).
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, alert_eligible_root_keys={"root-a"}, now=now)

    arming_evts = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "evt"
        and (line.get("payload") or {}).get("kind") == "quota_alert_arming"
    ]
    assert len(arming_evts) == 1
    evt = arming_evts[0]
    assert evt["id"].startswith("qaa:codex:root-a:")
    assert evt["payload"]["activated_at_utc"] == quota._utc_iso(now)
    assert evt["payload"]["rule_fingerprint"]

    conn = ns["open_db"]()
    try:
        arm = conn.execute(
            "SELECT source_root_key, rule_fingerprint, activated_at_utc "
            "FROM quota_alert_arming").fetchall()
    finally:
        conn.close()
    assert len(arm) == 1 and arm[0][2] == quota._utc_iso(now)

    # (b) Fold-applier round-trip: clear the arming table, replay the evt, and
    # the boundary (activated_at) is reproduced verbatim.
    conn = ns["open_db"]()
    try:
        conn.execute("DELETE FROM quota_alert_arming")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        jr._apply_evt(conn, evt)
        conn.commit()
        replayed = conn.execute(
            "SELECT source, source_root_key, rule_fingerprint, activated_at_utc "
            "FROM quota_alert_arming").fetchone()
    finally:
        conn.close()
    assert replayed is not None
    assert replayed[0] == "codex" and replayed[1] == "root-a"
    assert replayed[2] == evt["payload"]["rule_fingerprint"]
    assert replayed[3] == quota._utc_iso(now)

    # (c) A reconcile over the replayed arming HONORS it: no second arming evt,
    # no historical re-fire.
    result = quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, alert_eligible_root_keys={"root-a"}, now=now)
    arming_evts2 = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "evt"
        and (line.get("payload") or {}).get("kind") == "quota_alert_arming"
    ]
    assert len(arming_evts2) == 1, "replayed boundary honored -> no re-arm evt"
    assert result.alerts_dispatched == 0, "no historical re-fire"


@pytest.mark.parametrize("disabled_gate", ("global", "quota"))
def test_disabled_arming_tombstone_survives_rebuild_without_historical_fire(
    tmp_path, monkeypatch, disabled_gate,
):
    """A rebuild must not resurrect the boundary deleted while alerts were off."""
    ns, quota, jr, jl = _load(tmp_path, monkeypatch)
    _seed_quota(ns, root="root-a", observations=[(_iso(10), 10, 80.0)])
    _seed_quota(ns, root="root-b", observations=[(_iso(10), 10, 80.0)])
    _write_quota_config(ns, actual=(90,))
    dispatched = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)

    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a", "root-b"},
        alert_eligible_root_keys={"root-a", "root-b"},
        now=dt.datetime(2026, 7, 15, 11, tzinfo=UTC),
    )
    cache = ns["open_cache_db"]()
    try:
        certificate = quota.load_codex_quota_projection_certificate(cache)
        physical_sequence = quota.codex_physical_mutation_seq(cache)
    finally:
        cache.close()
    assert certificate is not None
    assert certificate[0] == physical_sequence

    if disabled_gate == "global":
        disable_args = argparse.Namespace(
            action="set", key="alerts.enabled", value="false", emit_json=False,
        )
    else:
        disable_args = argparse.Namespace(
            action="set",
            key="alerts.quota",
            value=json.dumps({
                "enabled": False,
                "actual_thresholds": [90],
                "projected_thresholds": [],
                "rules": [],
            }),
            emit_json=False,
        )
    assert ns["cmd_config"](disable_args) == 0
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a", "root-b"},
        # Read-only report paths deliberately carry no lifecycle eligibility.
        # No cache data changed after the certificate assertion above, so this
        # also proves the valid-certificate fast path cannot bypass disarming.
        alert_eligible_root_keys=set(),
        now=dt.datetime(2026, 7, 15, 11, 20, tzinfo=UTC),
    )

    disarms = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "evt"
        and (line.get("payload") or {}).get("kind") == "quota_alert_arming"
        and (line.get("payload") or {}).get("state") == "disarmed"
    ]
    assert len(disarms) == 2, "every disabled delete must be retained in the journal"
    for disarm in disarms:
        payload = disarm["payload"]
        assert set(payload) == {
            "kind", "source", "source_root_key", "account_key",
            "logical_limit_key", "observed_slot", "window_minutes", "state",
            "disarmed_at_utc", "journal_identity_version",
        }
        assert disarm["id"] == jl.evt_id(
            "qaa", payload["source"], payload["source_root_key"],
            payload["account_key"], payload["logical_limit_key"],
            payload["observed_slot"], payload["window_minutes"],
            payload["state"], payload["disarmed_at_utc"],
        )
        assert disarm["at"] == payload["disarmed_at_utc"]

    _seed_quota(ns, root="root-a", observations=[(_iso(11, 10), 20, 95.0)])
    _seed_quota(ns, root="root-b", observations=[(_iso(11, 10), 20, 95.0)])
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    conn = ns["open_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_alert_arming"
        ).fetchone()[0] == 0, "replay must leave the identity disarmed"
    finally:
        conn.close()

    assert ns["cmd_config"](argparse.Namespace(
        action="set", key="alerts.enabled", value="true", emit_json=False,
    )) == 0
    assert ns["cmd_config"](argparse.Namespace(
        action="set",
        key="alerts.quota",
        value=json.dumps({
            "enabled": True,
            "actual_thresholds": [90],
            "projected_thresholds": [],
            "rules": [],
        }),
        emit_json=False,
    )) == 0
    result = quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a", "root-b"},
        alert_eligible_root_keys={"root-a", "root-b"},
        now=dt.datetime(2026, 7, 15, 11, 30, tzinfo=UTC),
    )
    conn = ns["open_db"]()
    try:
        terminal = [
            tuple(row) for row in conn.execute(
                "SELECT threshold, disposition FROM quota_threshold_events "
                "ORDER BY threshold"
            ).fetchall()
        ]
    finally:
        conn.close()
    assert terminal == [
        (90, "suppressed_backfill"),
        (90, "suppressed_backfill"),
    ]
    assert result.alerts_dispatched == 0
    assert dispatched == []


#: Every `qaa` payload field that is ALSO an id component, in the exact order
#: `_cctally_quota._emit_arming` passes them to `evt_id`. `kind` and
#: `journal_identity_version` are family constants, not identity.
_QAA_ID_COMPONENT_KEYS = (
    "source", "source_root_key", "account_key", "logical_limit_key",
    "observed_slot", "window_minutes", "rule_fingerprint", "activated_at_utc",
)
_QAA_CONSTANT_KEYS = frozenset({"kind", "journal_identity_version"})


def test_arming_payload_carries_no_field_outside_its_id(tmp_path, monkeypatch):
    """#374 acceptance 10: the direct quota-arming writer
    (`_cctally_quota.py` `_emit_arming`) appends straight to the journal,
    bypassing BOTH emit paths — so nothing classifies it and nothing can
    quarantine a same-revision divergence it produces. That is only safe while
    divergence is structurally impossible, i.e. while every payload field except
    the family constants is also an id component (and `at` is one of them). This
    test pins that: adding a tenth payload field without extending `evt_id`
    fails HERE rather than silently reopening the #374 defect on a family the
    write boundary deliberately exempts."""
    ns, quota, jr, jl = _load(tmp_path, monkeypatch)
    _seed_quota(ns, root="root-a", observations=[(_iso(10), 10, 95.0)])
    _write_quota_config(ns, actual=(90,))
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)

    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, alert_eligible_root_keys={"root-a"}, now=now)

    evts = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "evt"
        and (line.get("payload") or {}).get("kind") == "quota_alert_arming"
    ]
    assert len(evts) == 1
    evt = evts[0]
    payload = evt["payload"]

    assert set(payload) - _QAA_CONSTANT_KEYS == set(_QAA_ID_COMPONENT_KEYS), (
        "every qaa payload field must be an id component or a family constant — "
        "a field outside the id lets two divergent payloads share one id, which "
        "this writer has no classifier to catch"
    )
    assert payload["journal_identity_version"] == 2
    assert evt["id"] == jl.evt_id(
        "qaa", *(payload[key] for key in _QAA_ID_COMPONENT_KEYS)
    ), "the id must be exactly those fields, in that order"
    assert evt["at"] == payload["activated_at_utc"], (
        "the record's `at` is an id component too, so it cannot drift either")
    assert evt["rev"] == 0


# ==========================================================================
# Item 4 — on-demand codex budget firing routes through the cycle + journals
# ==========================================================================

def test_on_demand_codex_budget_routes_through_cycle_and_journals(
    tmp_path, monkeypatch
):
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_db"]().close()
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-06-15T12:00:00Z")
    core = importlib.import_module("_cctally_core")
    core.CONFIG_PATH.write_text(json.dumps({
        "display": {"tz": "utc"},
        "budget": {"codex": {
            "amount_usd": 200.0, "period": "calendar-month",
            "alerts_enabled": True, "alert_thresholds": [90, 100],
        }},
    }) + "\n")
    # Inject deterministic Codex spend crossing BOTH thresholds.
    monkeypatch.setitem(
        ns, "_sum_codex_cost_for_range",
        lambda start, end, *, speed="auto": 200.0)
    captured = []
    monkeypatch.setitem(
        ns, "_dispatch_alert_notification",
        lambda payload, *, mode="real", **k: captured.append((payload, mode)))

    # The production reroute (hook-tick / `cctally budget`) runs the helper on the
    # cycle's conn via the codex_apply seam.
    def _leg(ctx):
        ns["maybe_record_codex_budget_milestone"](
            {}, conn=ctx.conn, alert_sink=ctx.pending_alerts)

    jr.run_stats_ingest(mode="authoritative", codex_apply=_leg)

    budget_evts = [
        line for line in _journal_lines(jr, jl)
        if line.get("t") == "evt"
        and (line.get("payload") or {}).get("kind") == "budget"
        and (line.get("payload") or {}).get("vendor") == "codex"
    ]
    assert {e["payload"]["threshold"] for e in budget_evts} == {90, 100}

    conn = ns["open_db"]()
    try:
        rows = conn.execute(
            "SELECT threshold, journal_id FROM budget_milestones "
            "WHERE vendor='codex' ORDER BY threshold").fetchall()
    finally:
        conn.close()
    assert [r[0] for r in rows] == [90, 100]
    assert all(r[1] is not None for r in rows), "harvested rows stamped journal_id"
    assert {p["threshold"] for p, _ in captured} == {90, 100}
    assert all(p["axis"] == "codex_budget" for p, _ in captured)


# --------------------------------------------------------------------------
# #496 S5b Task 15 — bounded, resumable, revalidating recovery (spec §4.5/§4.6)
# --------------------------------------------------------------------------

def _tiny_caps(jr, monkeypatch, *, records=2):
    """Force chunking at fixture scale.

    A cap a fixture cannot reach is a threshold that cannot fail, so every test
    below shrinks the record cap rather than growing the fixture to 8 MiB.
    """
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", records)
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_BYTES", 1 << 30)


def _seed_observations(jr, jl, count, *, root="root-a", percent_ramp=False):
    """Seed `count` quota observations.

    ``percent_ramp`` makes each observation cross a new integer percent, which
    is what `percent_milestones` needs to emit anything: it walks a
    non-decreasing high-water mark, so a run at one fixed percent materializes
    zero milestones and any comparison over that table would be vacuous.
    """
    for index in range(count):
        jr.append_record(_codex_quota_obs(
            jl, source_root_key=root, source_path=f"/codex/{root}/r.jsonl",
            line_offset=10 + index,
            # #973: distinct instants, so each is its own reading rather
            # than a drift duplicate placement would alias.
            captured_at_utc=_iso(10, index),
            used_percent=(10.0 + index if percent_ramp else 10.0),
        ), now_utc=FIXED)


class _LockTracker:
    """Every acquire/release of the cache writer flocks, in order.

    Structural: it counts ACQUISITIONS and records what was applied inside each
    one. An elapsed-time bound at fixture scale could not fail.
    """

    def __init__(self):
        self.holds: list = []
        self.held = False
        self.pending_bytes = 0

    def install(self, monkeypatch):
        import _lib_cache_writer_lock as lock

        real_acquire = lock.acquire_cache_writer_flocks
        real_release = lock.release_cache_writer_flocks

        def acquire(global_path, provider_path, **kwargs):
            handle = real_acquire(global_path, provider_path, **kwargs)
            if handle is not None:
                self.held = True
                # The chunk decoded immediately before this acquisition is the
                # one this hold is about to apply, so its encoded size is what
                # the byte cap has to bound. `_track_chunk_bytes` fills
                # `pending_bytes`; without it the field stayed 0 and the byte
                # axis of spec §8 criterion 2 was never observed.
                self.holds.append(
                    {"records": 0, "bytes": self.pending_bytes})
                self.pending_bytes = 0
            return handle

        def release(handle):
            self.held = False
            return real_release(handle)

        monkeypatch.setattr(lock, "acquire_cache_writer_flocks", acquire)
        monkeypatch.setattr(lock, "release_cache_writer_flocks", release)
        return self


class _JournalIOWatch:
    """Journal opens, and which of them happened while a cache flock was held.

    `os.open` is intercepted alongside `builtins.open` because the journal
    readers in `bin/_cctally_journal.py` use it directly — segment append at
    `:446` and `:546`, segment read at `:9868` — and a `builtins.open` patch
    cannot see any of them. `journal_opens` is the count that makes an empty
    `violations` list mean something.
    """

    _SUFFIX = ".jsonl"

    def __init__(self, tracker):
        self.tracker = tracker
        self.journal_opens = 0
        self.violations: list = []
        # A journal segment, and nothing else. Any `.jsonl`, `.ndjson` or `.log`
        # counted as one, so the `journal_opens > 0` reading that makes an empty
        # `violations` list mean something could have been satisfied by a log
        # file the replay never read from the journal at all.
        self.prefix = importlib.import_module("_lib_journal").SEGMENT_PREFIX

    def _note(self, path) -> None:
        try:
            text = os.fsdecode(path)
        except TypeError:
            return  # An open relative to a directory fd, not a path.
        name = os.path.basename(text)
        if not (name.startswith(self.prefix) and name.endswith(self._SUFFIX)):
            return
        self.journal_opens += 1
        if self.tracker.held:
            self.violations.append("opened %s under the flocks" % text)

    def install(self, monkeypatch):
        real_open, real_os_open = open, os.open

        def guarded_open(file, *args, **kwargs):
            self._note(file)
            return real_open(file, *args, **kwargs)

        def guarded_os_open(path, *args, **kwargs):
            self._note(path)
            return real_os_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)
        return self


def test_the_journal_io_guard_reports_an_open_taken_under_a_hold(
    tmp_path, monkeypatch,
):
    """The mutation the silence above is only meaningful against.

    Moving a journal open under the flocks is the regression the deleted
    wall-clock ceiling existed to catch, so the guard has to be shown reporting
    it. Both interception arms are exercised, because the readers this is
    guarding use `os.open` and a `builtins.open` patch alone reports nothing at
    all — which is indistinguishable from the property holding.
    """
    tracker = _LockTracker()
    watch = _JournalIOWatch(tracker).install(monkeypatch)
    segment = tmp_path / "observations-000001.jsonl"
    segment.write_bytes(b"{}\n")

    tracker.held = False
    with open(segment, "rb"):
        pass
    os.close(os.open(str(segment), os.O_RDONLY))
    assert watch.journal_opens == 2, watch.journal_opens
    assert watch.violations == []

    tracker.held = True
    with open(segment, "rb"):
        pass
    os.close(os.open(str(segment), os.O_RDONLY))
    assert watch.journal_opens == 4, watch.journal_opens
    assert len(watch.violations) == 2, watch.violations
    assert all("observations-000001.jsonl" in line for line in watch.violations)


def _count_applies(jr, monkeypatch, tracker):
    """Attribute each applied observation to the hold it landed in."""
    real = jr._apply_quota_records

    def wrapper(cache, records, **kwargs):
        records = list(records)
        if tracker.holds:
            tracker.holds[-1]["records"] += len(records)
        return real(cache, records, **kwargs)

    monkeypatch.setattr(jr, "_apply_quota_records", wrapper)


def _track_chunk_bytes(jr, monkeypatch, tracker):
    """Attribute each chunk's ENCODED size to the hold that applies it.

    The decode runs immediately before the acquisition, so the bytes counted
    here are exactly the bytes that hold carries.
    """
    real = jr._decoded_quota_stream

    def stream(raw, cutover, counters=None):
        raw = list(raw)
        tracker.pending_bytes += sum(len(line) + 1 for line in raw)
        return real(raw, cutover, counters)

    monkeypatch.setattr(jr, "_decoded_quota_stream", stream)


def _observation_line_sizes(core):
    """Encoded sizes of the seeded observation lines, measured not guessed."""
    sizes: list = []
    for path in sorted(core.JOURNAL_DIR.glob("observations-*.jsonl")):
        for line in path.read_bytes().split(b"\n"):
            if line:
                sizes.append(len(line) + 1)
    return sizes


def test_recovery_chunks_and_every_hold_respects_the_record_cap(
    tmp_path, monkeypatch,
):
    """Spec §4.5: each chunk is capped by BOTH encoded bytes and record count.

    The paired assertion that it actually chunked is what stops this passing
    vacuously — one unbounded hold trivially satisfies "every hold is under the
    cap" only if the cap is larger than the fixture.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    tracker = _LockTracker().install(monkeypatch)
    _count_applies(jr, monkeypatch, tracker)
    result = _rebuild(jr)

    assert result.quota_cache_coverage["status"] == "recovered"
    assert result.quota_cache_coverage["replayedObservations"] == 7
    assert len(tracker.holds) > 1, "it must actually have chunked"
    assert all(hold["records"] <= 2 for hold in tracker.holds), tracker.holds
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))


def test_recovery_chunks_and_every_hold_respects_the_byte_cap(
    tmp_path, monkeypatch,
):
    """The OTHER axis of spec §8 criterion 2, which nothing observed.

    `_tiny_caps` pins `_RECOVERY_CHUNK_BYTES` at 1 GiB, so no leg-level test
    could reach the byte cap and the shipped assertion covered records only.
    `chunk_spans` is unit-tested on both axes, so what is unobserved is that the
    LEG passes the byte cap through and that a hold respects it. The record cap
    is left at its production value here, so it cannot be the reason this chunks.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 7)

    sizes = _observation_line_sizes(core)
    assert len(sizes) == 7, sizes
    cap = 2 * max(sizes)
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_BYTES", cap)
    assert max(sizes) <= cap, (
        "no single record may exceed the cap, or the oversized-record carve-out "
        "would be what this test observed")

    tracker = _LockTracker().install(monkeypatch)
    _track_chunk_bytes(jr, monkeypatch, tracker)
    _count_applies(jr, monkeypatch, tracker)
    result = _rebuild(jr)

    assert result.quota_cache_coverage["status"] == "recovered"
    assert len(tracker.holds) > 1, "it must actually have chunked on bytes"
    assert all(hold["bytes"] <= cap for hold in tracker.holds), tracker.holds
    assert sum(hold["bytes"] for hold in tracker.holds) == sum(sizes)
    assert all(
        hold["records"] <= jr._RECOVERY_CHUNK_RECORDS
        for hold in tracker.holds), tracker.holds
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))


def test_no_journal_input_or_record_decoding_happens_under_the_flocks(
    tmp_path, monkeypatch,
):
    """The structural replacement for the deleted wall-clock ceiling.

    `tests/test_rebuild_benchmark.py` used to bound the flock hold in seconds.
    That measured the machine: at fixture scale the hold is one to two seconds
    against a production budget of ten microseconds per line, so a bound loose
    enough to survive a loaded runner could not fail a real regression. What the
    ceiling existed to catch is a structural change — file input or a second
    traversal moving inside the flocks — and that is a property, not a duration.

    Two things must never happen while either cache writer flock is held: a
    journal segment must not be opened, and a quota record must not be decoded.
    Both are asserted by observing the calls, not by timing them.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch)
    _seed_observations(jr, jl, 7)

    tracker = _LockTracker().install(monkeypatch)
    watch = _JournalIOWatch(tracker).install(monkeypatch)

    lib = importlib.import_module("_lib_journal")
    real_decode = lib.decode_line
    decodes = {"total": 0, "under_lock": 0}

    def guarded_decode(raw, *args, **kwargs):
        decodes["total"] += 1
        if tracker.held:
            decodes["under_lock"] += 1
        return real_decode(raw, *args, **kwargs)

    monkeypatch.setattr(lib, "decode_line", guarded_decode)

    result = _rebuild(jr)
    assert result.quota_cache_coverage["status"] == "recovered"
    assert len(tracker.holds) > 1, "the fixture must span more than one chunk"
    assert not watch.violations, watch.violations
    assert decodes["under_lock"] == 0
    # Both guards must have had something to observe, or the two readings above
    # are absences of observation rather than absences of the thing. The open
    # count is the half that was missing: the recovery function receives
    # `quota_raw` already in memory, so a guard that saw zero journal opens
    # anywhere would report exactly the same silence whether the property held
    # or the interception was simply on the wrong function.
    assert decodes["total"] > 0
    assert watch.journal_opens > 0, (
        "no journal file was opened by either `open` or `os.open` during the "
        "replay, so the open guard observed nothing"
    )


def _replay_against_a_competitor(jr, monkeypatch):
    """Replay while an outside party takes both flocks in every released window.

    Returns the tracker, one entry per successful outside acquisition recording
    how many leg holds had happened by then, and the rebuild result.

    The competitor uses the primitives captured BEFORE any tracking is
    installed. Routing it through the tracker instead is what made the earlier
    form unfailable: its acquisition appended a hold of its own, so a replay
    that took the locks exactly once still reported more than one hold.
    """
    import _lib_cache_writer_lock as lock

    raw_acquire = lock.acquire_cache_writer_flocks
    raw_release = lock.release_cache_writer_flocks

    tracker = _LockTracker().install(monkeypatch)
    tracked_acquire = lock.acquire_cache_writer_flocks
    tracked_release = lock.release_cache_writer_flocks

    paths: dict = {}
    contended: list = []

    def remember(global_path, provider_path, **kwargs):
        paths["global"], paths["provider"] = global_path, provider_path
        return tracked_acquire(global_path, provider_path, **kwargs)

    def release_then_contend(handle):
        outcome = tracked_release(handle)
        if paths:
            other = raw_acquire(paths["global"], paths["provider"], timeout=0.5)
            if other is not None:
                contended.append(len(tracker.holds))
                raw_release(other)
        return outcome

    monkeypatch.setattr(lock, "acquire_cache_writer_flocks", remember)
    monkeypatch.setattr(lock, "release_cache_writer_flocks", release_then_contend)
    return tracker, contended, _rebuild(jr)


def test_a_competitor_can_take_both_flocks_between_two_chunks(
    tmp_path, monkeypatch,
):
    """Chunking is only useful if the gap between chunks is a real one.

    A leg that released and immediately re-acquired without ever yielding would
    satisfy every cap while still holding the locks for the whole replay. The
    competitor here takes both flocks itself in the released window, which no
    duration bound could distinguish from a leg that never let go.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch)
    _seed_observations(jr, jl, 7)

    tracker, contended, result = _replay_against_a_competitor(jr, monkeypatch)

    assert result.quota_cache_coverage["status"] == "recovered"
    assert len(tracker.holds) > 1, "the fixture must span more than one chunk"
    between = [taken for taken in contended if taken < len(tracker.holds)]
    assert between, (
        "no competitor took the flocks in a gap that still had a chunk after "
        "it, so the chunking yields nothing: %r holds, contended after %r"
        % (len(tracker.holds), contended)
    )


def test_the_between_chunks_guard_fails_when_the_replay_never_chunks(
    tmp_path, monkeypatch,
):
    """The single-chunk scaffold the guard above has to be able to fail on.

    Two separate defects made the old form unfailable. The tracker was
    installed twice and the competitor's own acquisition went through it, so
    `len(tracker.holds)` read three on a replay that took the locks once. And
    "a competitor acquired at all" is satisfied by the release at the END of a
    single chunk, which is not a gap between chunks. This pins both: one chunk,
    one hold, and the outside acquisition that follows it is not counted as
    happening between anything.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", 1000)
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_BYTES", 1 << 30)
    _seed_observations(jr, jl, 7)

    tracker, contended, result = _replay_against_a_competitor(jr, monkeypatch)

    assert result.quota_cache_coverage["status"] == "recovered"
    assert len(tracker.holds) == 1, tracker.holds
    assert [taken for taken in contended if taken < len(tracker.holds)] == []


def _leave_the_cache_covered(ns, jr):
    """Leave the cache covered, so the next rebuild takes the intact path."""
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    assert _coverage(ns) is not None


def _force_a_full_replay(ns, jr):
    """A reference rebuild whose CACHE leg actually replays.

    Spec §7 case 7 asks for a forced full replay of both halves. A bare
    `_rebuild(jr)` is not that: the certificate the pass under test minted makes
    the reference take the certified fast path, so the cache half is compared
    against a certificate the pass under test produced rather than against an
    independent replay. Dropping the certificate first is what forces the
    recovery path, and the returned `recovered` status is the proof it took it.

    **Forcing the path is necessary and not sufficient.** The replay then runs
    into an already-complete cache, and spec §2.2 states quota replay is
    `INSERT OR IGNORE` — "a wrong pre-existing row survives a replay from byte
    zero". So a reference replaying into the populated cache cannot DISAGREE
    with the pass under test even if that pass wrote wrong rows, which leaves
    the cache half of the comparison near-convergent. The Codex observation
    rows are therefore deleted too, so the reference replays into an empty
    cache and the comparison can actually fail. This is the technique
    `test_the_reconciliation_path_emits_no_conflict_line` already uses.
    """
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache._invalidate_codex_journal_coverage_certificate(conn)
        conn.execute("DELETE FROM quota_window_snapshots WHERE source='codex'")
        conn.commit()
    finally:
        conn.close()
    assert _coverage(ns) is None
    reference = _rebuild(jr)
    assert reference.quota_cache_coverage["status"] == "recovered", (
        "the reference rebuild took the certified fast path, so it replayed "
        "nothing and the cache half of the comparison is not a full replay")
    return reference


def test_the_retained_snapshot_closes_before_the_open_block_projection(
    tmp_path, monkeypatch,
):
    """The pin's DURATION, asserted as CLOSURE and not only as ordering.

    An open WAL read transaction holds a read mark, so a
    `wal_checkpoint(TRUNCATE)` from any other process returns busy for as long
    as the retained snapshot lives — which disables both of issue #297's
    persistent defences. Measured on a 1.6 GB journal, the structural fold is
    0.56 s and the open-block projection is 27.7 s, so reading the bundle
    between them is what bounds the window. Never elapsed time: at fixture
    scale a wall-clock bound could not fail.

    Ordering alone is not the property. The earlier form asserted only that the
    bundle is read before the backfill, which deleting the `finally:
    _close_coverage_snapshot(snapshot)` in `_read_quota_projection_bundle`
    would leave green — the read would still happen first and the connection
    would still be open through the whole projection. So the snapshot connection
    is captured and its closure is observed at the point the backfill runs,
    which is the state the WAL claim actually depends on.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 3)
    _leave_the_cache_covered(ns, jr)

    events: list = []
    real_leg = jr._rebuild_quota_cache_leg_raw
    real_bundle = jr._read_quota_projection_bundle
    real_backfill = ns["_backfill_five_hour_blocks"]

    def leg(*args, **kwargs):
        events.append("leg")
        return real_leg(*args, **kwargs)

    retained: list = []
    closed_at_backfill: list = []

    def bundle(snapshot_out):
        events.append("bundle")
        # Captured BEFORE the call, because the call is what closes it.
        if snapshot_out and snapshot_out[0] is not None:
            retained.append(snapshot_out[0].conn)
        return real_bundle(snapshot_out)

    def backfill(conn, **kwargs):
        events.append("backfill")
        for snap_conn in retained:
            try:
                snap_conn.execute("SELECT 1")
            except sqlite3.ProgrammingError:
                closed_at_backfill.append(True)
            else:
                closed_at_backfill.append(False)
        return real_backfill(conn, **kwargs)

    monkeypatch.setattr(jr, "_rebuild_quota_cache_leg_raw", leg)
    monkeypatch.setattr(jr, "_read_quota_projection_bundle", bundle)
    monkeypatch.setitem(ns, "_backfill_five_hour_blocks", backfill)

    assert _rebuild(jr).quota_cache_coverage["status"] == "covered"

    tail = events[events.index("leg"):]
    assert tail[:2] == ["leg", "bundle"], tail
    assert "backfill" in tail[2:], (
        "the open-block projection must run AFTER the snapshot is released")
    # Non-vacuity: a retained snapshot really existed on this path, so the
    # closure assertion below is about a real connection rather than an empty
    # list.
    assert retained, "the intact path must have retained a coverage snapshot"
    assert closed_at_backfill == [True] * len(retained), (
        "the retained cache snapshot was still open during the open-block "
        "projection, so it pinned the cache.db WAL across it")


def test_the_intact_path_reads_the_projection_bundle_from_one_snapshot(
    tmp_path, monkeypatch,
):
    """Spec §4.4 and acceptance criterion 1: the certificate, the sequence, the
    source roots, the observations and the ledger state come from ONE read-only
    WAL snapshot.

    The leg used to capture the first two and `rematerialize_quota_projection_
    for_rebuild` opened its own connection later, so a destructive clear landing
    between them published a generation whose quota projection was materialized
    from a cleared cache while the coverage verdict already read `covered`. The
    clear here runs in exactly that window.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    cache_mod = importlib.import_module("_cctally_cache")
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 7)
    # The projection materializes nothing for a root it does not consider
    # active, and `codex_source_roots` is populated by the rollout walk rather
    # than by a journal replay, so the fixture supplies it. Without this the
    # `quota_window_blocks` assertion below would read 0 whatever the snapshot
    # said, which is a threshold that cannot fail.
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO codex_source_roots"
            "(source_root_key, canonical_root_path, first_seen_utc, "
            " last_seen_utc) VALUES (?,?,?,?)",
            ("root-a", "/codex/root-a", _iso(9), _iso(10)))
        conn.commit()
    finally:
        conn.close()
    _leave_the_cache_covered(ns, jr)

    # Every observation the projection is entitled to see, taken before the
    # clear so the comparison names a real population rather than a convergent
    # empty one.
    conn = ns["open_cache_db"]()
    try:
        expected = len(quota_mod.load_quota_projection_bundle(conn).observations)
    finally:
        conn.close()
    assert expected == 7, expected

    seen: list = []
    real_bundle = quota_mod.load_quota_projection_bundle

    def counting_bundle(cache_conn):
        bundle = real_bundle(cache_conn)
        seen.append(len(bundle.observations))
        return bundle

    monkeypatch.setattr(
        quota_mod, "load_quota_projection_bundle", counting_bundle)

    # Fire the clear the moment the coverage verdict has been decided — which is
    # after the leg's snapshot opened and before the projection reads it.
    real_resolve = jr._resolve_quota_cache_coverage

    def resolve_then_clear(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        clear_conn = ns["open_cache_db"]()
        try:
            clear_conn.execute("BEGIN IMMEDIATE")
            cache_mod._clear_codex_derived_rows(clear_conn)
            clear_conn.commit()
        finally:
            clear_conn.close()
        return result

    monkeypatch.setattr(
        jr, "_resolve_quota_cache_coverage", resolve_then_clear)
    result = _rebuild(jr)

    assert result.quota_cache_coverage["status"] == "covered"
    assert result.quota_cache_coverage["replayedObservations"] == 0
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source='codex'").fetchone()[0] == 0, (
                "the clear must really have emptied the cache, or this test "
                "observes nothing")
    finally:
        conn.close()
    assert seen == [expected], (
        "the projection must have read the pre-clear snapshot the coverage "
        f"verdict was decided against, not a second connection; saw {seen}")
    # The observable consequence, which is what the criterion is actually
    # about: the published generation's quota projection describes the seven
    # observations. Reading a second connection would have materialized it from
    # the cleared cache and published an empty one under a `covered` verdict.
    stats = ns["open_db"]()
    try:
        blocks = stats.execute(
            "SELECT COUNT(*) FROM quota_window_blocks "
            "WHERE source='codex'").fetchone()[0]
    finally:
        stats.close()
    assert blocks > 0, (
        "a generation published under a `covered` verdict must carry the "
        "projection that verdict was decided against")


def test_without_the_retained_snapshot_the_same_clear_publishes_an_empty_projection(
    tmp_path, monkeypatch,
):
    """Non-vacuity for the criterion above, and a statement of the defect.

    Same fixture, same clear, same window — only the retained snapshot is
    withheld, so the projection opens its own connection the way the pre-change
    leg did. The published generation then carries an EMPTY quota projection
    under a `covered` verdict, which is exactly the outcome §4.4 exists to
    prevent.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 7)
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO codex_source_roots"
            "(source_root_key, canonical_root_path, first_seen_utc, "
            " last_seen_utc) VALUES (?,?,?,?)",
            ("root-a", "/codex/root-a", _iso(9), _iso(10)))
        conn.commit()
    finally:
        conn.close()
    _leave_the_cache_covered(ns, jr)

    real_resolve = jr._resolve_quota_cache_coverage

    def resolve_then_clear(*args, **kwargs):
        result = real_resolve(*args, **kwargs)
        clear_conn = ns["open_cache_db"]()
        try:
            clear_conn.execute("BEGIN IMMEDIATE")
            cache_mod._clear_codex_derived_rows(clear_conn)
            clear_conn.commit()
        finally:
            clear_conn.close()
        return result

    monkeypatch.setattr(
        jr, "_resolve_quota_cache_coverage", resolve_then_clear)
    monkeypatch.setattr(
        jr, "_read_quota_projection_bundle", lambda _retained: None)
    result = _rebuild(jr)

    assert result.quota_cache_coverage["status"] == "covered"
    stats = ns["open_db"]()
    try:
        blocks = stats.execute(
            "SELECT COUNT(*) FROM quota_window_blocks "
            "WHERE source='codex'").fetchone()[0]
    finally:
        stats.close()
    assert blocks == 0


def test_the_recovery_path_reads_its_own_snapshot_after_writing(
    tmp_path, monkeypatch,
):
    """Non-vacuity, and the reason the retained snapshot is intact-path only.

    A snapshot taken before recovery's writes would miss exactly the rows
    recovery restored, so the leg closes it and the projection opens its own.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 7)

    seen: list = []
    real_bundle = quota_mod.load_quota_projection_bundle

    def counting_bundle(cache_conn):
        bundle = real_bundle(cache_conn)
        seen.append(len(bundle.observations))
        return bundle

    monkeypatch.setattr(
        quota_mod, "load_quota_projection_bundle", counting_bundle)
    result = _rebuild(jr)

    assert result.quota_cache_coverage["status"] == "recovered"
    assert seen == [7], (
        "the projection must see the rows recovery just wrote; a retained "
        f"pre-write snapshot would have seen 0. saw {seen}")


def test_a_retained_snapshot_is_closed_when_the_rebuild_raises(
    tmp_path, monkeypatch,
):
    """A retained snapshot holds an open read transaction on `cache.db`, which
    pins the WAL against checkpointing for as long as it lives. The ordinary
    path closes it; this covers the paths that raise before reaching that."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 7)
    _leave_the_cache_covered(ns, jr)

    closed: list = []
    real_close = jr._close_coverage_snapshot

    def counted(snapshot):
        if snapshot is not None and snapshot.conn is not None:
            closed.append(id(snapshot.conn))
        return real_close(snapshot)

    monkeypatch.setattr(jr, "_close_coverage_snapshot", counted)

    def boom(*_a, **_k):
        raise RuntimeError("fold exploded")

    monkeypatch.setattr(jr, "_read_quota_projection_bundle", boom)
    with pytest.raises(RuntimeError):
        _rebuild(jr)
    assert closed, "the retained snapshot must have been closed by the finally"


def test_no_journal_segment_is_opened_while_the_flocks_are_held(
    tmp_path, monkeypatch,
):
    """The first half of spec §8 criterion 2, which only the decode half tested.

    Counts PHYSICAL opens through `_open_segment_for_read`, the one chokepoint
    every segment read goes through — not lines, not bytes.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    tracker = _LockTracker().install(monkeypatch)
    opened_while_held: list = []
    all_opens: list = []
    real_open = jr._open_segment_for_read

    def counted(seg_path, *args, **kwargs):
        all_opens.append(str(seg_path))
        if tracker.held:
            opened_while_held.append(str(seg_path))
        return real_open(seg_path, *args, **kwargs)

    monkeypatch.setattr(jr, "_open_segment_for_read", counted)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"

    assert opened_while_held == []
    assert all_opens, "the instrumentation must have seen the reads it counts"
    assert len(tracker.holds) > 1, "it must have chunked, or this proves little"


def test_an_unchunked_cap_takes_exactly_one_hold(tmp_path, monkeypatch):
    """Non-vacuity for the count above: with a cap the fixture cannot reach,
    the same instrumentation must record ONE hold."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 7)
    tracker = _LockTracker().install(monkeypatch)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    assert len(tracker.holds) == 1


def test_nothing_is_decoded_while_the_flocks_are_held(tmp_path, monkeypatch):
    """The decode is per chunk and OUTSIDE the hold.

    S4 moved the JSON decode inside the flocks and that is what lengthened the
    hold; chunking is only a win if each chunk's decode happens before its lock
    is requested.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    tracker = _LockTracker().install(monkeypatch)
    decoded_while_held: list = []
    real_stream = jr._decoded_quota_stream

    def stream(raw, cutover, counters=None):
        for record in real_stream(raw, cutover, counters):
            if tracker.held:
                decoded_while_held.append(record)
            yield record

    monkeypatch.setattr(jr, "_decoded_quota_stream", stream)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    assert decoded_while_held == []
    assert len(tracker.holds) > 1, "it must have chunked, or this proves little"


def test_peak_decoded_records_stay_at_one_chunk(tmp_path, monkeypatch):
    """Decoding everything before chunking the applies would re-materialize
    roughly six gigabytes of observation dictionaries — exactly what S4
    removed."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    peak: list = [0]
    real = jr._apply_quota_records

    def wrapper(cache, records, **kwargs):
        records = list(records)
        peak[0] = max(peak[0], len(records))
        return real(cache, records, **kwargs)

    monkeypatch.setattr(jr, "_apply_quota_records", wrapper)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    assert 0 < peak[0] <= 2


def test_a_competitor_acquires_between_chunks(tmp_path, monkeypatch):
    """This is the assertion that proves the hold was RELEASED, not merely
    shortened. It runs in the seam the loop exposes AFTER releasing both flocks
    and BEFORE requesting them again, and it takes the real locks."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    import _lib_cache_writer_lock as lock
    import _cctally_core as core

    acquired: list = []

    def competitor(_chunks):
        handle = lock.acquire_cache_writer_flocks(
            core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH)
        acquired.append(handle is not None)
        if handle is not None:
            lock.release_cache_writer_flocks(handle)

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", competitor)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"
    assert acquired and all(acquired), acquired


def _reference_rows(ns, jr, jl, count):
    """The cache state an UNCHUNKED recovery leaves, for comparison."""
    return list(range(10, 10 + count))


def test_interleaving_1_a_destructive_clear_restarts_from_zero(
    tmp_path, monkeypatch,
):
    """`cache-sync --rebuild` can take the locks between chunks and clear both
    the materialized state and the certificate. Continuing from an in-memory
    cursor would mint a certificate claiming coverage the cache lacks."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    cache_mod = importlib.import_module("_cctally_cache")
    fired: list = []

    def clear_once(chunks):
        if fired:
            return
        fired.append(chunks)
        conn = ns["open_cache_db"]()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cache_mod._clear_codex_derived_rows(conn)
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", clear_once)
    result = _rebuild(jr)

    assert fired, "the destructive clear must have run between two chunks"
    # The convergence assertion comes FIRST, because it is the one that decides
    # whether the chunking may ship: the final cache state must match the
    # unchunked form. The clear removed the rows the first attempt wrote, and
    # the restart re-materialized every one. Without the restart the pass
    # resumes past the hole and leaves the cache SHORT.
    assert [row[1] for row in _quota_rows(ns)] == _reference_rows(ns, jr, jl, 7)
    assert result.quota_cache_coverage["restarts"] == 1
    assert result.quota_cache_coverage["status"] == "recovered"
    assert result.quota_cache_coverage["complete"] is True
    assert _coverage(ns) is not None


def test_interleaving_2_a_file_reset_over_retained_bytes_restarts(
    tmp_path, monkeypatch,
):
    """`_delete_codex_file_derived_rows` deletes `quota_window_snapshots` rows
    for one path while the journal still retains every observation for those
    bytes, and it deletes the progress record with the certificate, so the pass
    restarts rather than resuming over the hole it just made.

    This constructs that function DIRECTLY rather than through
    `_write_codex_file_batch(reset_file=True)`. The batch branch is pinned by
    `test_a_path_labelled_invalidate_actually_invalidates` in
    `tests/test_cache_coverage_496_s5b.py`; what is under test here is the
    interleaving, so the shortest construction of the delete is the honest one
    to name.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    cache_mod = importlib.import_module("_cctally_cache")
    fired: list = []

    def reset_once(chunks):
        if fired:
            return
        fired.append(chunks)
        conn = ns["open_cache_db"]()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cache_mod._delete_codex_file_derived_rows(
                conn, "/codex/root-a/r.jsonl")
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", reset_once)
    result = _rebuild(jr)

    assert fired
    # Convergence first, for the reason interleaving 1 states.
    assert [row[1] for row in _quota_rows(ns)] == _reference_rows(ns, jr, jl, 7)
    assert result.quota_cache_coverage["restarts"] == 1
    assert result.quota_cache_coverage["status"] == "recovered"


def test_interleaving_3_a_newer_pass_is_not_overwritten(
    tmp_path, monkeypatch,
):
    """Monotonic compare-and-swap: an older worker cannot overwrite a newer
    pass's progress, and it stops rather than restarting — two passes that each
    restarted on seeing the other would make no progress at all."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    cache_mod = importlib.import_module("_cctally_cache")
    kernel = importlib.import_module("_lib_cache_coverage")
    newer: dict = {}
    fired: list = []

    def newer_pass(chunks):
        if fired:
            return
        fired.append(chunks)
        conn = ns["open_cache_db"]()
        try:
            stored = cache_mod.load_codex_recovery_progress(conn)
            assert stored is not None, "the pass must have persisted progress"
            newer.update({
                **stored,
                "passId": "someone-else",
                "startedAt": int(stored["startedAt"]) + 1_000_000,
                "chunks": int(stored["chunks"]) + 5,
            })
            conn.execute("BEGIN IMMEDIATE")
            assert cache_mod._store_codex_recovery_progress(conn, newer)
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", newer_pass)
    result = _rebuild(jr)

    assert fired
    assert result.quota_cache_coverage["status"] == "incomplete"
    assert result.quota_cache_coverage["complete"] is False
    assert result.quota_cache_coverage["remainder"]["reason"] == "newerPass"
    conn = ns["open_cache_db"]()
    try:
        assert cache_mod.load_codex_recovery_progress(conn) == newer
    finally:
        conn.close()
    assert _coverage(ns) is None, (
        "a pass that yielded must not have minted a certificate"
    )
    assert kernel.YIELD == "yield"


def _clear_after_first_chunk(ns, jr, monkeypatch, fired):
    """Arm one destructive clear in the between-chunks seam."""
    cache_mod = importlib.import_module("_cctally_cache")

    def clear_once(chunks):
        if fired:
            return
        fired.append(chunks)
        conn = ns["open_cache_db"]()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cache_mod._clear_codex_derived_rows(conn)
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", clear_once)


def test_a_restart_does_not_double_count_the_replay_counters(
    tmp_path, monkeypatch,
):
    """Spec §4.6: one recovery reports at most what a single unchunked call
    reports today.

    `_decoded_quota_stream` increments on every pass, so a restart re-decodes
    the prefix and inflates `traversal["quota_replay"]` against the journal it
    actually consumed. The expected numbers are the seeded population exactly,
    which is a value a double count cannot produce.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    fired: list = []
    _clear_after_first_chunk(ns, jr, monkeypatch, fired)
    result = _rebuild(jr)

    assert fired, "the clear must have run between two chunks"
    assert result.quota_cache_coverage["restarts"] == 1
    counts = result.traversal["quota_replay"]
    assert counts["lines"] == 7, counts
    assert counts["decodes"] == 7, counts
    assert counts["bytes"] == sum(
        _observation_line_sizes(importlib.import_module("_cctally_core"))
    ), counts


def test_a_restart_does_not_re_emit_the_conflict_line(
    tmp_path, monkeypatch, capsys,
):
    """`reported_conflicts` was cleared on every restart, so a destructive
    writer between two chunks made one recovery report the same conflicting run
    twice — against §4.6's "at most what a single unchunked call reports"."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=1)

    import _cctally_cache as cache_mod
    from _lib_source_identity import codex_file_key

    source_path = "/codex/root-a/r.jsonl"
    identity = codex_file_key(
        "root-a", str(cache_mod._canonical_codex_path(Path(source_path))))
    for index in range(4):
        obs = _codex_quota_obs(
            jl, source_root_key="root-a", source_path=source_path,
            line_offset=10 + index, captured_at_utc=_iso(10, index))
        obs["account"] = "acct-observed"
        jr.append_record(obs, now_utc=FIXED)

    # The decision is seeded straight into the map, and the clear below does NOT
    # remove `codex_file_accounts` — it is the one family a clear deliberately
    # preserves — so the oracle still finds it after the restart.
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO codex_file_accounts "
            "(file_identity, incarnation, from_offset, root_scope, "
            " account_key, decided_at_utc) VALUES (?,?,?,?,?,?)",
            (identity, 1, 0, "root-a", "acct-decided", _iso(9)))
        conn.commit()
    finally:
        conn.close()

    fired: list = []
    _clear_after_first_chunk(ns, jr, monkeypatch, fired)
    capsys.readouterr()
    result = _rebuild(jr)

    assert fired
    assert result.quota_cache_coverage["restarts"] == 1
    err = capsys.readouterr().err
    assert err.count("codex attribution conflict") == 1, err


def test_a_pass_that_can_name_no_boundary_reports_incomplete(
    tmp_path, monkeypatch,
):
    """`covered is None` (verdict `noBoundary`) reported `complete: True` with
    `coveredHighWater: None` and left an orphan progress record behind.

    Nothing false was certified, but "cache recovery complete" was reported for
    a pass that established no coverage at all.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    kernel = importlib.import_module("_lib_cache_coverage")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    real_vector = jr.coverage_pinned_vector

    def without_the_high_water_segment():
        return [entry for entry in real_vector()
                if not entry[0].startswith("observations-")]

    monkeypatch.setattr(
        jr, "coverage_pinned_vector", without_the_high_water_segment)
    result = _rebuild(jr)

    coverage = result.quota_cache_coverage
    assert coverage["reason"] == kernel.REASON_NO_BOUNDARY
    assert coverage["status"] == "incomplete"
    assert coverage["complete"] is False
    assert coverage["coveredHighWater"] is None
    assert coverage["remainder"]["reason"] == "noCoverageEstablished"
    # The rows still landed — the duty was performed, only the claim was not.
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))
    conn = ns["open_cache_db"]()
    try:
        assert cache_mod.load_codex_journal_coverage_certificate(conn) is None
        assert cache_mod.load_codex_recovery_progress(conn) is None, (
            "a pass that established nothing must not leave an orphan record")
    finally:
        conn.close()


def test_a_refused_mint_reports_incomplete_and_leaves_the_stored_certificate(
    tmp_path, monkeypatch,
):
    """The mint stored with `prior=None, allow_mint=True` and overwrote whatever
    was present. It now refuses a certificate whose `appliedThrough` is behind
    the stored one, and a refusal is an incomplete pass rather than a
    `complete: True` over a certificate this pass did not write."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    kernel = importlib.import_module("_lib_cache_coverage")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    hw = jr.journal_high_water()
    vector = jr.coverage_pinned_vector()
    ahead = kernel.advance(
        None, covered=(hw[0], int(hw[1])),
        applied_through=(hw[0], int(hw[1]) + 1_000),
        pinned_vector=vector, physical_seq=0)
    # Deliberately unusable as a coverage claim, so the fast path still refuses
    # it and recovery runs — this test is about the MINT, not the fast path.
    ahead["identityRoot"] = "0" * 64
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache_mod._store_codex_journal_coverage_certificate(conn, ahead)
        conn.commit()
    finally:
        conn.close()

    result = _rebuild(jr)
    coverage = result.quota_cache_coverage
    assert coverage["status"] == "incomplete"
    assert coverage["complete"] is False
    assert coverage["remainder"]["reason"] == "mintRefused"
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))
    conn = ns["open_cache_db"]()
    try:
        assert cache_mod.load_codex_journal_coverage_certificate(conn) == ahead
        assert cache_mod.load_codex_recovery_progress(conn) is None
    finally:
        conn.close()


def test_the_decision_governs_every_observation_under_chunking(
    tmp_path, monkeypatch,
):
    """Spec §8 criterion 3 under chunking, which nothing observed.

    Chunk 0 carries EVERY file-account decision precisely so §3.5's precedence
    rule survives chunking: the decision must already govern the observations it
    covers, and it is also what makes an interleaved additive
    `_write_codex_file_batch` harmless — so it is load-bearing for the Task 15
    deviation's safety argument. Existing coverage exercised the unchunked leg.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)

    import _cctally_cache as cache_mod
    from _lib_source_identity import codex_file_key

    source_path = "/codex/root-a/r.jsonl"
    identity = codex_file_key(
        "root-a", str(cache_mod._canonical_codex_path(Path(source_path))))
    # The decision is JOURNALED, not seeded into the cache, so chunk 0's
    # `_apply_file_account_records` is what has to restore it.
    jr.append_record(jl.make_codex_file_account(
        at=_iso(9), root_scope="root-a", file_identity=identity,
        incarnation=1, from_offset=0, account_key="d" * 32), now_utc=FIXED)
    for index in range(5):
        obs = _codex_quota_obs(
            jl, source_root_key="root-a", source_path=source_path,
            line_offset=10 + index, captured_at_utc=_iso(10, index))
        obs["account"] = "o" * 32
        jr.append_record(obs, now_utc=FIXED)

    order: list = []
    real_files = jr._apply_file_account_records
    real_quota = jr._apply_quota_records

    def files(cache, records):
        records = list(records)
        order.append(("decisions", len(records)))
        return real_files(cache, records)

    def quota(cache, records, **kwargs):
        records = list(records)
        order.append(("observations", len(records)))
        return real_quota(cache, records, **kwargs)

    monkeypatch.setattr(jr, "_apply_file_account_records", files)
    monkeypatch.setattr(jr, "_apply_quota_records", quota)
    tracker = _LockTracker().install(monkeypatch)
    result = _rebuild(jr)

    assert result.quota_cache_coverage["status"] == "recovered"
    assert len(tracker.holds) >= 3, tracker.holds
    # Every decision applied in the FIRST transaction, before any observation.
    assert order[0] == ("decisions", 1), order
    assert all(kind == "observations" for kind, _n in order[1:]), order

    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT account_key FROM codex_file_accounts "
            "WHERE file_identity = ?", (identity,)).fetchall() == [("d" * 32,)]
        accounts = conn.execute(
            "SELECT DISTINCT account_key FROM quota_window_snapshots "
            "WHERE source='codex' AND source_path = ?",
            (source_path,)).fetchall()
    finally:
        conn.close()
    assert accounts == [("d" * 32,)], (
        "the journal's decision must govern the observation stamp, not the "
        "other way round")


# --------------------------------------------------------------------------
# #496 S5b Task 16 — the incomplete-recovery contract (spec §4.7)
# --------------------------------------------------------------------------

def _projection_state(ns):
    """The stored flag, read RAW.

    Deliberately not through `open_db`: that opener now runs the reconciliation
    itself, so reading the flag through it would observe the state after
    reconciliation and could never see the flag this asserts about.
    """
    core = importlib.import_module("_cctally_core")
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        return conn.execute(
            "SELECT incomplete, target_version, recovery_target_json "
            "FROM stats_quota_projection_state WHERE id = 1").fetchone()
    finally:
        conn.close()


def _yield_to_a_newer_pass(ns, jr, monkeypatch, fired):
    """Stop a recovery mid-pass, leaving an uncovered remainder."""
    cache_mod = importlib.import_module("_cctally_cache")

    def newer_pass(_chunks):
        if fired:
            return
        fired.append(True)
        conn = ns["open_cache_db"]()
        try:
            stored = cache_mod.load_codex_recovery_progress(conn)
            assert stored is not None
            conn.execute("BEGIN IMMEDIATE")
            assert cache_mod._store_codex_recovery_progress(conn, {
                **stored,
                "passId": "someone-else",
                "startedAt": int(stored["startedAt"]) + 1_000,
                "chunks": int(stored["chunks"]) + 5,
            })
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", newer_pass)


def test_an_uncovered_remainder_marks_the_projection_incomplete_durably(
    tmp_path, monkeypatch,
):
    """Spec §4.7: "the next open reconciles it" is not enforceable on its own.

    `RebuildResult` is process-local, and in-place publication deliberately
    keeps already-open readers alive, so a connection can observe the incomplete
    generation without ever calling `open_db` again. The flag has to be durable
    and it has to ride into the published index.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    fired: list = []
    _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
    result = _rebuild(jr)

    assert fired
    assert result.quota_cache_coverage["complete"] is False
    assert result.stats_quota_projection_incomplete is True
    row = _projection_state(ns)
    assert row is not None and int(row[0]) == 1
    assert int(row[1]) == jr.PROJECTION_RECOVERY_TARGET_VERSION
    target = json.loads(row[2])
    assert target["remainder"]["reason"] == "newerPass"
    assert target["highWater"] is not None


def test_doctor_reports_the_incomplete_projection_it_can_actually_observe(
    tmp_path, monkeypatch,
):
    """The doctor leg has to read the REAL flag, not a constructed state.

    The kernel arms of `journal.quota_projection` are unit-tested in
    `tests/test_doctor_journal_legs.py`; those pass whether or not the gather
    layer ever populates the field. This runs the real gather against a real
    published generation whose recovery stopped short, so the leg is proven to
    fire on the state a user would actually be in.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    doctor = importlib.import_module("_cctally_doctor")
    lib_doctor = importlib.import_module("_lib_doctor")

    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)

    gathered = doctor.doctor_gather_state()
    assert gathered.stats_quota_projection_incomplete is True
    result = lib_doctor._check_journal_quota_projection(gathered)
    assert (result.id, result.severity) == ("journal.quota_projection", "warn")
    assert "cctally cache-sync" in (result.remediation or "")

    # Non-vacuity: a generation whose recovery completed must report the OK arm
    # through the SAME gather, so an always-warn leg cannot satisfy this.
    assert _rebuild(jr).stats_quota_projection_incomplete is False
    clean = doctor.doctor_gather_state()
    assert clean.stats_quota_projection_incomplete is False
    ok = lib_doctor._check_journal_quota_projection(clean)
    assert (ok.id, ok.severity) == ("journal.quota_projection", "ok")


def test_a_complete_recovery_leaves_the_projection_ungated(
    tmp_path, monkeypatch,
):
    """Non-vacuity: the flag has to be a statement about THIS rebuild, not a
    value that is always 1."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)
    result = _rebuild(jr)

    assert result.quota_cache_coverage["complete"] is True
    assert result.stats_quota_projection_incomplete is False
    row = _projection_state(ns)
    assert row is not None and int(row[0]) == 0
    assert row[2] is None


def test_the_gate_refuses_a_connection_opened_before_the_publication(
    tmp_path, monkeypatch,
):
    """The case that motivated all of this. In-place publication keeps
    already-open readers alive, so this connection never calls `open_db` again
    and only a per-transaction gate can cover it."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    before = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(before)   # readable to start with
        fired: list = []
        _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
        assert _rebuild(jr).stats_quota_projection_incomplete is True
        with pytest.raises(quota_mod.QuotaProjectionIncomplete) as excinfo:
            quota_mod.assert_projection_readable(before)
        assert excinfo.value.target_version == (
            jr.PROJECTION_RECOVERY_TARGET_VERSION)
        assert excinfo.value.recovery_target is not None
    finally:
        before.close()


def test_rollback_publication_uses_no_wal_sidecars_and_open_handle_updates(
    tmp_path, monkeypatch,
):
    """#538 removes the WAL/SHM generation from current stats operation."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    core = importlib.import_module("_cctally_core")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    before = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(before)   # readable to start with
        fired: list = []
        _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
        assert _rebuild(jr).stats_quota_projection_incomplete is True

        db = Path(str(core.DB_PATH))
        assert before.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert not Path(f"{db}-wal").exists()
        assert not Path(f"{db}-shm").exists()
        assert not Path(f"{db}-journal").exists()

        # An open autocommit handle remains usable and observes the generation
        # published after its prior statement completed.
        row = before.execute(
            "SELECT incomplete FROM stats_quota_projection_state "
            "WHERE id = 1").fetchone()
        assert row is not None and int(row[0]) == 1
        with pytest.raises(quota_mod.QuotaProjectionIncomplete):
            quota_mod.assert_projection_readable(before)
    finally:
        before.close()


def test_a_fresh_open_reconciles_the_projection_before_serving(
    tmp_path, monkeypatch,
):
    """Acceptance criterion 16's second half. The gate has to LIFT, or one
    interrupted rebuild would refuse every quota read until the next rebuild."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    fired: list = []
    _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
    assert _rebuild(jr).stats_quota_projection_incomplete is True
    assert int(_projection_state(ns)[0]) == 1
    # The interference is gone, and the leftover foreign progress record is what
    # a resumed pass has to overwrite rather than yield to a second time.
    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", None)

    # The open-time reconciliation is opt-in per process: a status-line render
    # must never pay a whole-journal read, so it is armed only by
    # `cmd_cache_sync` and `cmd_dashboard`, and by nothing else. `db rebuild`
    # does not arm it (it holds the ingest lock and republishes the flag
    # itself), `doctor` deliberately does not (its report contract is
    # read-only), and the dashboard has no maintenance thread — arming is a
    # process global, so whichever dashboard thread reaches `open_db` first
    # runs the attempt.
    _arm_reconciliation(monkeypatch)
    conn = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(conn)
        assert int(conn.execute(
            "SELECT incomplete FROM stats_quota_projection_state "
            "WHERE id = 1").fetchone()[0]) == 0
    finally:
        conn.close()
    # The cache really did catch up, which is what the cleared flag asserts.
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))


def test_the_open_time_gate_leaves_the_flag_set_when_recovery_cannot_finish(
    tmp_path, monkeypatch,
):
    """Fail-closed. A reconciliation that cannot complete must not clear the
    flag, because clearing it would serve the partial projection it exists to
    refuse."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    fired: list = []
    _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
    assert _rebuild(jr).stats_quota_projection_incomplete is True

    monkeypatch.setattr(
        jr, "recover_quota_cache_from_journal",
        lambda *a, **k: {"status": "incomplete", "complete": False,
                         "remainder": {"reason": "locksBusy"}})
    _arm_reconciliation(monkeypatch)
    conn = ns["open_db"]()
    try:
        with pytest.raises(quota_mod.QuotaProjectionIncomplete):
            quota_mod.assert_projection_readable(conn)
    finally:
        conn.close()


def test_the_open_time_gate_is_skipped_inside_the_serialized_writer(
    tmp_path, monkeypatch,
):
    """A context holding the ingest lock is the serialized writer — a rebuild or
    an ingest cycle — and it sets or clears the flag itself. Reconciling
    underneath it would run a second recovery inside its transaction."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_cctally_store")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    fired: list = []
    _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
    assert _rebuild(jr).stats_quota_projection_incomplete is True

    attempts: list = []
    monkeypatch.setattr(
        jr, "recover_quota_cache_from_journal",
        lambda *a, **k: attempts.append(True) or {"complete": True})
    # Connected RAW rather than through `open_db`, because that opener would run
    # a reconciliation of its own and clear the flag before this test made
    # either of its two calls.
    core = importlib.import_module("_cctally_core")
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        with store.stats_write_scope("test", ingest_lock=True):
            assert jr.reconcile_incomplete_quota_projection(conn) is False
        assert attempts == []
        # Non-vacuity: outside that scope the same call does attempt recovery.
        jr.reconcile_incomplete_quota_projection(conn)
        assert attempts == [True]
    finally:
        conn.close()


def _seed_source_root(ns, root="root-a"):
    """Make the root ACTIVE so the projection materializes rows for it.

    `codex_source_roots` is populated by the rollout walk, never by a journal
    replay, and the projection materializes nothing for a root it does not
    consider active — so without this every projection comparison below would
    compare two empty sets and could not fail.
    """
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO codex_source_roots"
            "(source_root_key, canonical_root_path, first_seen_utc, "
            " last_seen_utc) VALUES (?,?,?,?)",
            (root, f"/codex/{root}", _iso(9), _iso(10)))
        conn.commit()
    finally:
        conn.close()


#: Every projection column except the per-pass `generation` token, which is a
#: fresh `secrets.token_hex(16)` on every materialization and so can never be
#: equal across two passes.
_BLOCK_COLUMNS = (
    "source, source_root_key, account_key, logical_limit_key, observed_slot, "
    "window_minutes, limit_id, limit_name, resets_at_utc, nominal_start_at_utc, "
    "first_observed_at_utc, last_observed_at_utc, first_percent, "
    "current_percent, last_source_path, last_line_offset, orphaned_at"
)
_MILESTONE_COLUMNS = (
    "source, source_root_key, account_key, logical_limit_key, observed_slot, "
    "window_minutes, resets_at_utc, percent_threshold, captured_at_utc, "
    "source_path, line_offset, high_water_percent, orphaned_at"
)


def _projection_rows(conn):
    """The materialized stats quota projection, generation token excluded."""
    # `tuple(row)` because `open_db` sets `row_factory = sqlite3.Row` and a raw
    # connection does not, so two equal projections would compare unequal.
    return (
        [tuple(row) for row in conn.execute(
            f"SELECT {_BLOCK_COLUMNS} FROM quota_window_blocks "
            "ORDER BY source_root_key, resets_at_utc, logical_limit_key")],
        [tuple(row) for row in conn.execute(
            f"SELECT {_MILESTONE_COLUMNS} FROM quota_percent_milestones "
            "ORDER BY source_root_key, resets_at_utc, percent_threshold")],
    )


def _projection_rows_raw(ns):
    core = importlib.import_module("_cctally_core")
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        return _projection_rows(conn)
    finally:
        conn.close()


def _gate_an_incomplete_projection(
    ns, jr, jl, monkeypatch, *, count=7, percent_ramp=False,
):
    """Publish a generation whose cache recovery stopped short.

    Leaves the durable incomplete flag set and removes the interference, so the
    caller is testing the RECONCILIATION rather than the interference.
    """
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, count, percent_ramp=percent_ramp)
    _seed_source_root(ns)
    fired: list = []
    _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
    assert _rebuild(jr).stats_quota_projection_incomplete is True
    assert fired
    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", None)
    assert int(_projection_state(ns)[0]) == 1


def _arm_reconciliation(monkeypatch):
    """Arm the open-time reconciliation for this test only.

    `monkeypatch` rather than `enable_quota_projection_reconciliation()`
    because `conftest.load_script()` deliberately KEEPS `_cctally_core` across
    reloads, so a permanent set would leak into every later test in the
    process.

    That reasoning covered only the TEST-side setter and missed the production
    one: `cmd_cache_sync` calls `enable_quota_projection_reconciliation()`
    itself, so any test running `cctally cache-sync` armed the whole worker
    process and left `test_an_ordinary_open_never_reads_the_journal_to_
    reconcile` asserting an unarmed open against an armed one. `pytest -n`'s
    default `--dist load` put both on worker gw2 and it failed. The autouse
    `_reset_quota_projection_reconcile_flag` fixture in `tests/conftest.py`
    closes that, and this helper stays as the explicit per-test arming.
    """
    core = importlib.import_module("_cctally_core")
    monkeypatch.setattr(core, "QUOTA_PROJECTION_RECONCILE_ENABLED", True)


def _count_segment_opens(jr, monkeypatch) -> list:
    """Physical opens through `_open_segment_for_read`, the one chokepoint.

    Structural: opens are counted, never lines, bytes or elapsed time.
    """
    opens: list = []
    real_open = jr._open_segment_for_read

    def counted(seg_path, *args, **kwargs):
        opens.append(str(seg_path))
        return real_open(seg_path, *args, **kwargs)

    monkeypatch.setattr(jr, "_open_segment_for_read", counted)
    return opens


def test_a_missing_cache_never_clears_the_projection_gate(
    tmp_path, monkeypatch,
):
    """The gate may only be cleared over a projection that was REWRITTEN.

    `rm cache.db` is documented-safe in this repository and the corruption
    auto-heal recreates the family, so a gated generation meeting an absent
    cache is reachable. The recovery leg then has nothing to write, the
    re-materialization opens no cache connection and applies no row, and
    clearing the flag would serve the partial projection the flag exists to
    refuse.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    quota_mod = importlib.import_module("_cctally_quota")
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)

    core.CACHE_DB_PATH.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(core.CACHE_DB_PATH) + suffix)
        if sidecar.exists():
            sidecar.unlink()

    _arm_reconciliation(monkeypatch)
    conn = ns["open_db"]()
    try:
        with pytest.raises(quota_mod.QuotaProjectionIncomplete):
            quota_mod.assert_projection_readable(conn)
    finally:
        conn.close()
    assert int(_projection_state(ns)[0]) == 1


def test_recovery_over_a_missing_cache_reports_incomplete(
    tmp_path, monkeypatch,
):
    """Step one of the same chain, observed on its own.

    `recover_quota_cache_from_journal` is the reconciliation's entry point, and
    reporting `complete` for a cache it could not write to is what let the
    caller past its own gate.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    ns["open_cache_db"]().close()
    _seed_observations(jr, jl, 3)
    core.CACHE_DB_PATH.unlink()

    coverage = jr.recover_quota_cache_from_journal()
    assert coverage["complete"] is False
    assert coverage["remainder"]["reason"] == "cacheAbsent"


def test_a_missing_cache_still_reports_complete_with_nothing_to_recover(
    tmp_path, monkeypatch,
):
    """Non-vacuity for the pair above: `complete` is not a constant `False`.

    A leg with no records to replay has no shortfall, which is the distinction
    §4.7 draws between an absent duty and an uncovered remainder.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    ns["open_cache_db"]().close()
    jr.append_record(jl.make_obs(
        at=_iso(10), src="test", provider="claude",
        payload={"kind": "cost_snapshot"}), now_utc=FIXED)
    core.CACHE_DB_PATH.unlink()

    coverage = jr.recover_quota_cache_from_journal()
    assert coverage["complete"] is True
    assert coverage["remainder"] is None


def test_an_ordinary_open_never_reads_the_journal_to_reconcile(
    tmp_path, monkeypatch,
):
    """The status-line path.

    `open_db` runs on every `cctally statusline` render and every hook tick.
    While the flag is set, an unconditional reconciliation reads the journal
    from zero to the current high water on each of them — the 1.64 GB working
    set the S4 measurements describe, on the interactive path. Only a context
    that opted in may pay it.

    The segment-open count alone cannot observe the OTHER half of the claim.
    `_reconcile_incomplete_quota_projection` documents that an unarmed process
    returns "before the `_cctally_journal` import", and in a test process that
    module is already imported, so a broken arming gate that imported it and
    then failed would still open no segment. The `import_module` call is counted
    separately, which is a physical observation of the reach itself.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    # `_cctally_core` intentionally survives `load_script()` and the arming
    # flag intentionally lives for the process. Pin the premise so a prior
    # cache-sync test on the same xdist worker cannot turn this unarmed-open
    # assertion into a maintenance-capable-open assertion.
    monkeypatch.setattr(core, "QUOTA_PROJECTION_RECONCILE_ENABLED", False)
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)

    reached: list = []
    real_import = importlib.import_module

    def counting_import(name, *args, **kwargs):
        if name == "_cctally_journal":
            reached.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", counting_import)

    opens = _count_segment_opens(jr, monkeypatch)
    conn = ns["open_db"]()
    conn.close()
    assert opens == []
    assert reached == [], "an unarmed open must not even reach the journal module"
    assert int(_projection_state(ns)[0]) == 1


def test_a_maintenance_capable_open_does_reconcile(tmp_path, monkeypatch):
    """Non-vacuity for the count above, and acceptance criterion 16's second
    half: the gate still has to LIFT somewhere."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)

    reached: list = []
    real_import = importlib.import_module

    def counting_import(name, *args, **kwargs):
        if name == "_cctally_journal":
            reached.append(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", counting_import)

    opens = _count_segment_opens(jr, monkeypatch)
    _arm_reconciliation(monkeypatch)
    conn = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(conn)
    finally:
        conn.close()
    assert opens, "the enabled context must have read the journal"
    # Non-vacuity for the unarmed test's import count: the reach really is
    # observable through this counter when arming lets it through.
    assert reached, "the enabled context must have reached the journal module"
    assert int(_projection_state(ns)[0]) == 0
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))


def test_an_armed_reconciliation_prints_nothing_at_all(
    tmp_path, monkeypatch, capsys,
):
    """Acceptance criterion 10 — "ordinary stderr produces no new line" — as a
    BLANKET assertion over the whole armed reconciliation.

    The sibling that pins the conflict line asserts one known string is absent,
    which a print added anywhere else in the recovery, the re-materialization
    or the flag clear would walk straight past. This asserts the stream is
    EMPTY, so a later print fails here whatever it says. The setup's own
    rebuild output is drained first, because a rebuild is allowed to speak and
    this is about what an ordinary open does.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)
    capsys.readouterr()          # discard the setup rebuild's own output

    _arm_reconciliation(monkeypatch)
    conn = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(conn)
    finally:
        conn.close()

    captured = capsys.readouterr()
    assert captured.err == "", captured.err
    assert captured.out == "", captured.out
    # Non-vacuity: the reconciliation really ran, so the silence is a property
    # of a path that did work rather than of one that returned early.
    assert int(_projection_state(ns)[0]) == 0
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))


def test_cache_sync_is_the_remedy_it_is_documented_as(tmp_path, monkeypatch):
    """`cctally cache-sync` is named as the remedy by `doctor`, by every refusal
    message and by `docs/commands/db.md`, and nothing proved it works.

    `cmd_cache_sync` arms the reconciliation, but arming does nothing unless the
    command then reaches `open_db()`. That reach was established by reading the
    source, and this repository's own guidance says a statically inferred cause
    is a hypothesis. This runs the real command and asserts the flag clears.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)
    # Arming is a process global and `_arm_reconciliation` is not called here on
    # purpose: the command has to arm itself, which is half of what this proves.
    monkeypatch.setattr(core, "QUOTA_PROJECTION_RECONCILE_ENABLED", False)

    # Through the REAL parser rather than a hand-built Namespace. A hand-built
    # one freezes today's attribute set, so a new `cache-sync` flag that
    # `cmd_cache_sync` reads would make this test raise `AttributeError`
    # instead of exercising the command — it would break rather than cover.
    args = ns["build_parser"]().parse_args(["cache-sync"])
    assert ns["cmd_cache_sync"](args) == 0

    assert int(_projection_state(ns)[0]) == 0, (
        "the documented remedy did not reconcile the projection")
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 17))


def test_a_successful_reconciliation_leaves_no_throttle_behind(
    tmp_path, monkeypatch,
):
    """The marker bounds the cost of a FAILING attempt.

    A success leaves nothing to bound, and keeping the marker made the throttle
    punish the next genuine incompleteness: a flag set again within the interval
    — a second interrupted rebuild, which is exactly what an upgrade under lock
    contention produces — would have waited the interval out for no reason.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)
    _arm_reconciliation(monkeypatch)

    ns["open_db"]().close()
    assert int(_projection_state(ns)[0]) == 0, "the reconciliation must succeed"
    assert not jr._projection_reconcile_marker_path().exists()
    assert jr._projection_reconcile_throttled() is False

    # Non-vacuity: a FAILING attempt still leaves the marker, so the removal
    # above is a property of success rather than of the marker never appearing.
    monkeypatch.setattr(
        jr, "recover_quota_cache_from_journal",
        lambda *a, **k: {"status": "incomplete", "complete": False,
                         "remainder": {"reason": "locksBusy"}})
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch, count=9)
    ns["open_db"]().close()
    assert int(_projection_state(ns)[0]) == 1
    assert jr._projection_reconcile_marker_path().exists()
    assert jr._projection_reconcile_throttled() is True


def test_a_failed_reconciliation_is_not_retried_on_every_open(
    tmp_path, monkeypatch,
):
    """Nothing bounded the repetition.

    The states that leave the flag set are ordinary — `locksBusy`,
    `restartLimit`, `noCoverageEstablished`, `mintRefused` — and in any of them
    every subsequent invocation re-read the whole journal and failed again.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)
    _arm_reconciliation(monkeypatch)

    monkeypatch.setattr(
        jr, "_rematerialize_and_clear_projection_gate", lambda *a, **k: False)
    first = _count_segment_opens(jr, monkeypatch)
    ns["open_db"]().close()
    assert first, "the first attempt must have read the journal"

    second = _count_segment_opens(jr, monkeypatch)
    ns["open_db"]().close()
    assert second == [], "a second attempt inside the interval must not re-read"
    assert int(_projection_state(ns)[0]) == 1

    # Non-vacuity: the throttle is an interval, not a one-shot latch.
    monkeypatch.setattr(jr, "_PROJECTION_RECONCILE_RETRY_SECONDS", 0.0)
    third = _count_segment_opens(jr, monkeypatch)
    ns["open_db"]().close()
    assert third, "an elapsed interval must let the next attempt through"


def test_busy_cache_flocks_skip_the_journal_read_entirely(
    tmp_path, monkeypatch,
):
    """The journal read is the expensive half and was paid FIRST.

    A recovery that cannot take the cache writer flocks cannot apply a single
    row, so the pre-check has to run ahead of the read rather than after it.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    from _lib_cache_writer_lock import (
        acquire_cache_writer_flocks, release_cache_writer_flocks,
    )
    _gate_an_incomplete_projection(ns, jr, jl, monkeypatch)
    _arm_reconciliation(monkeypatch)

    held = acquire_cache_writer_flocks(
        core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH, timeout=None)
    assert held is not None
    try:
        opens = _count_segment_opens(jr, monkeypatch)
        ns["open_db"]().close()
        assert opens == []
    finally:
        release_cache_writer_flocks(held)
    assert int(_projection_state(ns)[0]) == 1


def test_the_reconciled_projection_matches_a_full_replay(tmp_path, monkeypatch):
    """Criterion 13e's missing half.

    `tests/test_quota_journal.py::test_the_gate_refuses_a_connection_opened_
    before_the_publication` asserts only that the refusal fires; a gate that
    never lifted would satisfy it, and nothing observed the projection ever
    being SERVED correctly. This reconciles and then compares both materialized
    populations against a forced full replay, which is the reference the plan's
    own sketch named.

    **The comparison is read on a connection opened after the reconciliation.**
    Publication used to unlink the live `-wal` and `-shm` (issue #516), which
    put a connection opened BEFORE it on unlinked inodes; that unlink is gone,
    so the choice is now conservatism rather than a limitation. The gate's own
    response to an unreadable flag is asserted separately and deterministically
    by `tests/test_selector_state_496_s5b.py::
    test_the_gate_fails_closed_when_the_flag_cannot_be_read`, and
    `test_a_publication_never_unlinks_the_sidecars_of_an_open_reader` pins the
    publisher side.

    Two earlier versions of this docstring were wrong about the hazard. The
    first claimed it "does not reproduce in THIS process, because the unix VFS
    keys its shared-memory node by inode WITHIN a process"; that reasoning is
    backwards, since sharing one node within a process is what PROPAGATES the
    fault. The second, written after thirteen arrangements produced no error,
    concluded the unlink was harmless. It is not: the fault needs a WRITE after
    the unlink AND a reader that had READ before it, and the thirteen
    arrangements never combined the two. Re-measured on both LAN runners
    (macOS, Python 3.13.14, SQLite 3.53.4, byte-identical on each): a
    same-process later writer breaks such a reader with `OperationalError: disk
    I/O error`, and a child-process later writer leaves it — and a freshly
    opened connection in the parent — silently reading a STALE generation. Do
    not restore either argument, and do not read a green single-process test as
    evidence either way.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    _gate_an_incomplete_projection(
        ns, jr, jl, monkeypatch, percent_ramp=True)

    _arm_reconciliation(monkeypatch)
    conn = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(conn)
        served = _projection_rows(conn)
    finally:
        conn.close()

    assert served[0], "no blocks materialized — the comparison would be vacuous"
    assert served[1], "no milestones materialized — same"

    # The reference: a FORCED full replay of both halves. The certificate the
    # reconciliation just minted is dropped first, so the reference's cache leg
    # takes the recovery path rather than being handed the pass under test's own
    # conclusion.
    reference = _force_a_full_replay(ns, jr)
    assert reference.stats_quota_projection_incomplete is False
    assert served == _projection_rows_raw(ns)


def test_a_pre_publication_connection_reads_the_reconciled_projection(
    tmp_path, monkeypatch,
):
    """Criterion 13e's SECOND clause, which nothing asserted.

    13e requires the projection to be reconciled from a complete cache snapshot
    before it is served, "including for a connection opened BEFORE that
    publication". What shipped asserts only that such a connection sees the flag
    and is refused; every test that reads the reconciled projection reads it on a
    connection opened afterwards, so a mechanism that served the reconciled rows
    only to later openers would have satisfied the whole set.

    The reconciliation is armed at `open_db`, so a pre-publication connection is
    never itself the reconciler. What it must do is OBSERVE the cleared flag and
    the rewritten rows once another opener reconciles, which is what this
    asserts on the original connection.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")

    before = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(before)   # readable to start with
        _gate_an_incomplete_projection(
            ns, jr, jl, monkeypatch, percent_ramp=True)
        # The refusal reaches the pre-publication connection — the half that
        # already shipped, kept here so the lift below is not vacuous.
        with pytest.raises(quota_mod.QuotaProjectionIncomplete):
            quota_mod.assert_projection_readable(before)

        _arm_reconciliation(monkeypatch)
        reconciler = ns["open_db"]()
        try:
            quota_mod.assert_projection_readable(reconciler)
        finally:
            reconciler.close()

        # The ORIGINAL connection now reads the reconciled projection.
        quota_mod.assert_projection_readable(before)
        assert int(before.execute(
            "SELECT incomplete FROM stats_quota_projection_state "
            "WHERE id = 1").fetchone()[0]) == 0
        served = _projection_rows(before)
        assert served[0], "no blocks materialized — the comparison is vacuous"
        assert served[1], "no milestones materialized — same"
        assert served == _projection_rows_raw(ns)
    finally:
        before.close()


def test_a_resumed_recovery_converges_the_projection_with_a_full_replay(
    tmp_path, monkeypatch,
):
    """Spec §7 case 7: cache AND stats-projection convergence after an
    incomplete recovery resumes, compared against a forced full replay of both.

    The shipped test compared only the cache rows. The stats projection is
    materialized FROM those rows, so a converged cache does not by itself mean a
    converged projection — that gap is the whole reason §4.7 exists.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    quota_mod = importlib.import_module("_cctally_quota")
    _gate_an_incomplete_projection(
        ns, jr, jl, monkeypatch, percent_ramp=True)

    _arm_reconciliation(monkeypatch)
    conn = ns["open_db"]()
    try:
        quota_mod.assert_projection_readable(conn)
        assert int(conn.execute(
            "SELECT incomplete FROM stats_quota_projection_state "
            "WHERE id = 1").fetchone()[0]) == 0
    finally:
        conn.close()

    resumed_cache = [row[1] for row in _quota_rows(ns)]
    resumed = _projection_rows_raw(ns)
    assert resumed[0] and resumed[1], "the comparison must name real rows"

    # A FORCED full replay of both halves, per spec §7 case 7. The cache half is
    # compared against what that replay produced rather than against a
    # hardcoded range plus a certificate the resumed pass minted itself.
    _force_a_full_replay(ns, jr)
    assert resumed_cache == [row[1] for row in _quota_rows(ns)]
    assert resumed_cache == list(range(10, 17)), (
        "belt and braces: the replay and the resumed pass agree, and they agree "
        "on the full seeded range rather than on a shared shortfall")
    assert resumed == _projection_rows_raw(ns)


def test_the_cache_recovery_payload_never_reports_a_null_complete(
    tmp_path, monkeypatch,
):
    """The JSON and the durable flag must not disagree about one state.

    A rebuild with `update_quota_cache=False` leaves a coverage record with no
    `complete` key. `_write_quota_projection_state` reads that absence as
    COMPLETE; the payload emitted `null` for it, so
    `if not payload["cacheRecovery"]["complete"]` got the wrong answer.
    """
    ns, _quota, jr, _jl = _load(tmp_path, monkeypatch)
    db = importlib.import_module("_cctally_db")
    core = importlib.import_module("_cctally_core")
    # The schema has to exist first. Without this the writer hits `no such
    # table`, reports the failure on stderr and returns None for EVERY
    # coverage record — which is how the shipped form of this test came to
    # assert its one agreement against a writer that never ran.
    ns["open_db"]().close()
    never_ran = {"status": "skipped", "reason": None, "replayedObservations": 0}
    fell_short = {"status": "incomplete", "complete": False,
                  "remainder": {"reason": "locksBusy"}}
    covered = {"status": "covered", "complete": True}

    def flag_writer_says_incomplete(coverage) -> bool:
        conn = sqlite3.connect(str(core.DB_PATH))
        try:
            # Non-vacuity: a writer that cannot see the table returns None
            # for every record, and `None is not True` / `None is not False`
            # are BOTH true — so without this guard the comparison below would
            # pass for a writer that never ran.
            assert conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND "
                "name='stats_quota_projection_state'").fetchone() is not None
            conn.execute("BEGIN IMMEDIATE")
            written = jr._write_quota_projection_state(
                conn, coverage=coverage, high_water=None)
            conn.rollback()
        finally:
            conn.close()
        return written

    # The agreement is asserted against `_write_quota_projection_state` for ALL
    # THREE states rather than restated as literals for two of them. Restating
    # is what let the original disagreement stand: the payload said `null` for
    # the never-ran record while the flag writer read the same record as
    # complete, and only a comparison between the two could have caught it.
    for coverage, expected_complete, expected_phase in (
        (never_ran, True, "notRun"),
        (fell_short, False, "incomplete"),
        (covered, True, "covered"),
    ):
        payload = db._cache_recovery_payload(coverage)
        assert payload["complete"] is expected_complete, coverage
        assert payload["phase"] == expected_phase, coverage
        assert flag_writer_says_incomplete(coverage) is not payload["complete"], (
            "the JSON and the durable flag disagree about "
            f"{expected_phase}: {coverage}"
        )

    assert db._cache_recovery_payload(None)["phase"] == "notRun"


def test_db_rebuild_reports_publication_and_cache_recovery_distinctly(
    tmp_path, monkeypatch, capsys,
):
    """Spec §4.7 and acceptance criteria 10 and 16.

    Publication success and cache-recovery completeness are two different
    questions, so `db rebuild --json` states them as two fields a consumer
    cannot read as one another. Exit code 0, and no new stderr line.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    fired: list = []
    _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
    capsys.readouterr()
    assert ns["cmd_db_rebuild"](
        argparse.Namespace(db="stats", json=True)) == 0
    captured = capsys.readouterr()
    assert fired

    payload = json.loads(captured.out)
    assert payload["publication"]["ok"] is True
    assert payload["publication"]["statsQuotaProjectionIncomplete"] is True
    assert payload["cacheRecovery"]["complete"] is False
    assert payload["cacheRecovery"]["remainder"] is not None
    assert payload["cacheRecovery"]["remainder"]["reason"] == "newerPass"
    assert payload["cacheRecovery"]["phase"] == "incomplete"
    assert "cacheRecovery" not in payload["publication"]


def test_a_complete_rebuild_reports_both_outcomes_as_satisfied(
    tmp_path, monkeypatch, capsys,
):
    """Non-vacuity for the pair above: neither field is a constant."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    capsys.readouterr()
    assert ns["cmd_db_rebuild"](
        argparse.Namespace(db="stats", json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["publication"]["ok"] is True
    assert payload["publication"]["statsQuotaProjectionIncomplete"] is False
    assert payload["cacheRecovery"]["complete"] is True
    assert payload["cacheRecovery"]["remainder"] is None


def test_an_uncovered_remainder_prints_the_existing_success_line_and_no_more(
    tmp_path, monkeypatch, capsys,
):
    """Acceptance criterion 16: exit 0, the existing success line, and NO new
    stderr line. Ordinary stderr stays quiet (§6.3)."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    fired: list = []
    _yield_to_a_newer_pass(ns, jr, monkeypatch, fired)
    capsys.readouterr()
    assert ns["cmd_db_rebuild"](
        argparse.Namespace(db="stats", json=False)) == 0
    captured = capsys.readouterr()
    assert fired
    assert "rebuilt stats.db" in captured.out
    for word in ("remainder", "incomplete", "uncovered", "coverage"):
        assert word not in captured.out.lower(), captured.out
        assert word not in captured.err.lower(), captured.err


def test_recovery_from_the_journal_matches_a_rebuild_leg(
    tmp_path, monkeypatch,
):
    """`recover_quota_cache_from_journal` is the cache half of a rebuild
    reachable on its own, and it must classify the journal the same way the
    rebuild's streaming pass does — the same observations, the same file-account
    decisions, the same cutover."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)

    from _lib_source_identity import codex_file_key
    source_path = "/codex/root-a/r.jsonl"
    identity = codex_file_key(
        "root-a", str(cache_mod._canonical_codex_path(Path(source_path))))
    jr.append_record(jl.make_codex_file_account(
        at=_iso(9), root_scope="root-a", file_identity=identity,
        incarnation=1, from_offset=0, account_key="d" * 32), now_utc=FIXED)
    _seed_observations(jr, jl, 5)

    coverage = jr.recover_quota_cache_from_journal()
    assert coverage["status"] == "recovered"
    assert coverage["complete"] is True
    assert coverage["replayedObservations"] == 5
    assert [row[1] for row in _quota_rows(ns)] == list(range(10, 15))
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT account_key FROM codex_file_accounts "
            "WHERE file_identity = ?", (identity,)).fetchall() == [("d" * 32,)]
        assert cache_mod.load_codex_journal_coverage_certificate(
            conn) is not None
    finally:
        conn.close()


def test_the_anchor_resolver_is_reconstructed_per_chunk(
    tmp_path, monkeypatch,
):
    """Releasing the flock between chunks lets another writer mutate under a
    resolver that caches group state bound to its connection, so each chunk's
    anchor decisions must be made against the state committed at that moment."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=2)
    _seed_observations(jr, jl, 7)

    cache_mod = importlib.import_module("_cctally_cache")
    constructions: list = []
    real = cache_mod.CodexResetAnchorResolver.__init__

    def counted(self, conn):
        constructions.append(conn)
        return real(self, conn)

    monkeypatch.setattr(
        cache_mod.CodexResetAnchorResolver, "__init__", counted)
    tracker = _LockTracker().install(monkeypatch)
    assert _rebuild(jr).quota_cache_coverage["status"] == "recovered"

    # Chunk 0 applies the decisions AND the first observation span in one
    # transaction, so every hold builds exactly one resolver.
    assert len(tracker.holds) > 1, "it must have chunked"
    assert len(constructions) == len(tracker.holds)


def test_conflict_reports_are_threaded_across_chunks(
    tmp_path, monkeypatch, capsys,
):
    """`reported_conflicts` is deliberately local so a conflicting run spanning
    several ingest batches reports once per batch. Naive chunking would emit one
    line per chunk for what a single unchunked call reports once."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=1)

    # A durable decision naming one account, seeded straight into the map so
    # the oracle finds it, then observations stamped with a DIFFERENT one —
    # the exact shape `_apply_quota_records` reports on.
    import _cctally_cache as cache_mod
    from _lib_source_identity import codex_file_key

    source_path = "/codex/root-a/r.jsonl"
    identity = codex_file_key(
        "root-a",
        str(cache_mod._canonical_codex_path(Path(source_path))))
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO codex_file_accounts "
            "(file_identity, incarnation, from_offset, root_scope, "
            " account_key, decided_at_utc) VALUES (?,?,?,?,?,?)",
            (identity, 1, 0, "root-a", "acct-decided", _iso(9)))
        conn.commit()
    finally:
        conn.close()

    for index in range(4):
        obs = _codex_quota_obs(
            jl, source_root_key="root-a", source_path=source_path,
            line_offset=10 + index, captured_at_utc=_iso(10, index))
        obs["account"] = "acct-observed"
        jr.append_record(obs, now_utc=FIXED)

    capsys.readouterr()
    result = _rebuild(jr)
    assert result.quota_cache_coverage["status"] == "recovered"
    assert result.quota_cache_coverage["chunks"] > 2, "it must have chunked"
    err = capsys.readouterr().err
    assert err.count("codex attribution conflict") == 1, err


def test_the_reconciliation_path_emits_no_conflict_line(
    tmp_path, monkeypatch, capsys,
):
    """Acceptance criterion 10: no new stderr on an ordinary command.

    Routing `recover_quota_cache_from_journal` through the shared leg made this
    line reachable from the open-time reconciliation, so `cache-sync` and the
    dashboard would emit a line they never emitted before. Its sibling,
    `_report_file_account_conflicts`, was given `quiet` and this one was not.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    _tiny_caps(jr, monkeypatch, records=1)

    import _cctally_cache as cache_mod
    from _lib_source_identity import codex_file_key

    source_path = "/codex/root-a/r.jsonl"
    identity = codex_file_key(
        "root-a",
        str(cache_mod._canonical_codex_path(Path(source_path))))
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO codex_file_accounts "
            "(file_identity, incarnation, from_offset, root_scope, "
            " account_key, decided_at_utc) VALUES (?,?,?,?,?,?)",
            (identity, 1, 0, "root-a", "acct-decided", _iso(9)))
        conn.commit()
    finally:
        conn.close()

    for index in range(4):
        obs = _codex_quota_obs(
            jl, source_root_key="root-a", source_path=source_path,
            line_offset=10 + index, captured_at_utc=_iso(10, index))
        obs["account"] = "acct-observed"
        jr.append_record(obs, now_utc=FIXED)

    capsys.readouterr()
    quiet_result = jr.recover_quota_cache_from_journal(quiet=True)
    assert quiet_result["status"] == "recovered", quiet_result
    assert "codex attribution conflict" not in capsys.readouterr().err

    # Non-vacuity: the SAME records still produce the line on the loud path, so
    # the silence above is the guard rather than an absent condition. The
    # certificate is dropped first, or the second pass replays nothing.
    cache_conn = ns["open_cache_db"]()
    try:
        cache_conn.execute("BEGIN IMMEDIATE")
        cache_mod._invalidate_codex_journal_coverage_certificate(cache_conn)
        cache_conn.execute(
            "DELETE FROM quota_window_snapshots WHERE source='codex'")
        cache_conn.commit()
    finally:
        cache_conn.close()
    capsys.readouterr()
    loud_result = jr.recover_quota_cache_from_journal(quiet=False)
    assert loud_result["status"] == "recovered", loud_result
    assert "codex attribution conflict" in capsys.readouterr().err


# ==========================================================================
# #977 / #981 Part C — bounded quota-index recovery (spec §4.3 C0–C7)
# ==========================================================================

QUOTA_KEYS_NAME = ".quota-observation-keys"
QUOTA_META_NAME = ".quota-observation-keys.meta"
AUGUST = dt.datetime(2026, 8, 1, 0, 0, 1, tzinfo=UTC)


def _quota_index_paths():
    core = importlib.import_module("_cctally_core")
    return core.JOURNAL_DIR / QUOTA_KEYS_NAME, core.JOURNAL_DIR / QUOTA_META_NAME


def _forget_quota_index(jr):
    """Model the next short-lived process: drop the process-local key set."""
    jr._QUOTA_DEDUP_DIR = None
    jr._QUOTA_DEDUP_KEYS.clear()
    jr._QUOTA_DEDUP_LOADED = False


def _quota_row(line_offset):
    return (
        "codex", "root-a", "/codex/root-a/r.jsonl", line_offset, _iso(10),
        "primary", "limit-primary", "native-primary", "Primary", 300,
        42.0, RESET, "pro", None, None, "gpt-5.3-codex", None, None,
    )


def _quota_obs_at(jl, line_offset):
    # #973: one capture instant per offset, so offsets stay distinct readings
    # (the same reading at two offsets of one rollout is a drift duplicate).
    captured = (dt.datetime(2026, 7, 15, 10, tzinfo=UTC)
                + dt.timedelta(seconds=line_offset % 3600)).isoformat()
    return _codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
        line_offset=line_offset, captured_at_utc=captured)


def _journal_quota_multiplicity(jr, jl):
    """Natural key -> number of journal records carrying it (spec T-C2)."""
    return collections.Counter(
        jr._codex_quota_natural_key(record)
        for record in _journal_lines(jr, jl)
        if jr._is_codex_quota_obs(record))


def _segment_sizes():
    core = importlib.import_module("_cctally_core")
    return {
        path.name: path.stat().st_size
        for path in sorted(core.JOURNAL_DIR.glob("*.jsonl"))
    }


def _remove_index(path):
    path.unlink()


def _malform_index(path):
    with open(path, "ab") as handle:
        handle.write(b"not-a-key\n")


def _tear_index(path):
    with open(path, "ab") as handle:
        handle.write(b"o:0123")


#: #1080: an arbitrary device renumbering (a remount through a spacer) and a
#: volume UUID no real device of the test machine maps to.
REMOUNT_OFFSET = 7919
OTHER_VOLUME = str(uuid.UUID(int=(0xBEEF << 96) | 1))
#: Transitions applied through `_QuotaIdentitySeams.arm` (spec §7.1).
IDENTITY_TRANSITIONS = {
    "remount": {"dev_offset": REMOUNT_OFFSET},
    "device-reused-other-volume": {"volume": OTHER_VOLUME},
    "birth-differs": {"birth_delta": 1.5},
    "cross-volume-same-birth": {"dev_offset": REMOUNT_OFFSET, "volume": OTHER_VOLUME},
}


class _QuotaIdentitySeams:
    """#1080: wrap the quota index's identity seams on every platform.

    Over the real ``_quota_stat``/``_quota_fstat``/``_quota_volume_of`` the
    wrappers supply a stable birth per real file (its real ``st_birthtime``
    where the platform has one, else a value assigned at first sight) and a
    stable volume UUID per real device, so a published sidecar carries both
    fields wherever the suite runs. ``arm`` then applies one transition to one
    inode (or to every file) for path calls, descriptor calls or both:
    a device offset (a remount), a birth change, or another volume. With
    ``report_birth``/``report_volume`` off the code sees the genuine fallback.
    """

    def __init__(self, jr, monkeypatch):
        self.real_stat = jr._quota_stat
        self.real_fstat = jr._quota_fstat
        self.births: dict = {}
        self.report_birth = True
        self.report_volume = True
        self.disarm()
        monkeypatch.setattr(jr, "_quota_stat", self.stat)
        monkeypatch.setattr(jr, "_quota_fstat", self.fstat)
        monkeypatch.setattr(jr, "_quota_volume_of", self.volume_of)

    def arm(self, ino=None, *, paths=True, fds=True, dev_offset=0,
            volume=None, birth_delta=0.0):
        """Apply a transition from now on to ``ino`` (``None``: every file)."""
        self.target = ino
        self.kinds = {kind for kind, on in (("path", paths), ("fd", fds)) if on}
        self.dev_offset, self.volume, self.birth_delta = (
            dev_offset, volume, birth_delta)

    def disarm(self):
        self.arm(paths=False, fds=False)

    def _applies(self, kind, real):
        return kind in self.kinds and self.target in (None, real.st_ino)

    def _base_birth(self, real):
        birth = getattr(real, "st_birthtime", None)
        if birth is None:
            birth = self.births.setdefault(
                (real.st_dev, real.st_ino), 1_700_000_000.25 + len(self.births))
        return birth

    @staticmethod
    def _base_volume(real_dev):
        return str(uuid.UUID(int=(0x1080 << 96) | (real_dev & (2**64 - 1))))

    def _project(self, kind, real):
        applies = self._applies(kind, real)
        out = types.SimpleNamespace(
            st_dev=real.st_dev + (self.dev_offset if applies else 0),
            st_ino=real.st_ino, st_size=real.st_size, st_mode=real.st_mode,
            st_mtime=real.st_mtime)
        if self.report_birth:
            out.st_birthtime = self._base_birth(real) + (
                self.birth_delta if applies else 0.0)
        return out

    def stat(self, path):
        return self._project("path", self.real_stat(path))

    def fstat(self, fd):
        return self._project("fd", self.real_fstat(fd))

    def volume_of(self, target):
        if not self.report_volume:
            return None
        kind = "fd" if isinstance(target, int) else "path"
        try:
            real = (self.real_fstat(target) if kind == "fd"
                    else self.real_stat(target))
        except OSError:
            return None
        if self._applies(kind, real) and self.volume is not None:
            return self.volume
        return self._base_volume(real.st_dev)

    def identity_of(self, path):
        """``(dev, ino, birth, volume)`` the wrappers report for ``path`` now."""
        st = self.stat(path)
        return (st.st_dev, st.st_ino, getattr(st, "st_birthtime", None),
                self.volume_of(path))


def _coverage_identity(meta, segment):
    entry = next(e for e in meta["coverage"] if e["segment"] == segment)
    return (entry["dev"], entry["ino"], entry.get("birth"), entry.get("volume"))


def _assert_budgeted_sync_defers_without_scan(tmp_path, monkeypatch, damage):
    """Shared body of the three T-C1 budgeted cases.

    The RED evidence is the first assertion: on the base tree a budgeted
    (hook) sync that meets a damaged index rebuilds it by scanning every
    journal segment inside the append's leaf lock, which cost 16-21 s on the
    measured store against the hook's 5 s budget (#977).
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    update = importlib.import_module("_cctally_update")
    spawned: list[str] = []
    monkeypatch.setattr(
        update, "_spawn_detached",
        lambda command: spawned.append(command) or True)
    provider_root = tmp_path / "fake-codex-home"
    rollout = provider_root / "sessions" / "2026" / "07" / "15" / "rollout-s1.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(CODEX_S1_FIXTURE, rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    ns["open_db"]().close()
    # The earlier sync had a cache.db: creating it only after journal quota
    # exists is a re-creation that owes recovery (#973 C9) and holds quota.
    ns["open_cache_db"]().close()

    # A retained observation from an earlier (unbudgeted) sync, with its index.
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T12:00:00Z")
    cache_mod._append_codex_quota_obs([_quota_row(10)])
    monkeypatch.delenv("CCTALLY_AS_OF")
    keys_path, _meta_path = _quota_index_paths()
    assert keys_path.exists()
    damage(keys_path)
    _forget_quota_index(jr)
    before = _journal_quota_multiplicity(jr, jl)

    reads_inside_append: list[str] = []
    inside = {"append": False}
    real_open = jr._open_segment_for_read
    real_append = jr.append_codex_quota_batch

    def counting_open(path):
        if inside["append"]:
            reads_inside_append.append(Path(path).name)
        return real_open(path)

    def tracking_append(*args, **kwargs):
        inside["append"] = True
        try:
            return real_append(*args, **kwargs)
        finally:
            inside["append"] = False

    monkeypatch.setattr(jr, "_open_segment_for_read", counting_open)
    monkeypatch.setattr(jr, "append_codex_quota_batch", tracking_append)
    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](
            cache, budget_seconds=60.0, quota_reconcile="defer")
    finally:
        cache.close()

    assert reads_inside_append == [], (
        "a budgeted quota append scanned the journal to rebuild its index")
    assert stats.deferred_reason == "quota_index_pending"
    conn = ns["open_cache_db"]()
    try:
        offset = conn.execute(
            "SELECT last_byte_offset FROM codex_session_files WHERE path=?",
            (str(rollout),)).fetchone()
        materialized = conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots "
            "WHERE source='codex'").fetchone()[0]
    finally:
        conn.close()
    assert offset is None or offset[0] == 0, "the deferred file's offset advanced"
    assert materialized == 0
    assert _journal_quota_multiplicity(jr, jl) == before
    assert "_quota-index-rebuild" in spawned, "nobody was asked to rebuild"

    # The append itself refuses before writing a byte.
    sizes = _segment_sizes()
    with pytest.raises(jr.QuotaIndexUnavailable):
        real_append([jl.prepare_record(_quota_obs_at(jl, 99))],
                    quota_index_policy="budgeted")
    assert _segment_sizes() == sizes


def test_budgeted_append_missing_index_raises_without_scan(tmp_path, monkeypatch):
    _assert_budgeted_sync_defers_without_scan(tmp_path, monkeypatch, _remove_index)


def test_budgeted_append_malformed_index_raises_without_scan(
    tmp_path, monkeypatch,
):
    _assert_budgeted_sync_defers_without_scan(tmp_path, monkeypatch, _malform_index)


def test_budgeted_append_torn_index_raises_without_scan(tmp_path, monkeypatch):
    _assert_budgeted_sync_defers_without_scan(tmp_path, monkeypatch, _tear_index)


#: #1080 identity cases (spec §7.1 item 1), each applied separately to the
#: keys file and to a covered segment: ``case -> index valid afterwards``.
#: ``remount`` detects the #1080 rebuild after a device-only remount;
#: ``device-reused-other-volume`` the device-reuse false acceptance (§4.3);
#: ``birth-differs`` an inode number reused on one volume;
#: ``cross-volume-same-birth`` review P1's same-birth cross-volume acceptance;
#: the ``no-volume-*`` pair the fallback losing its device rule.
_IDENTITY_VERDICTS = {
    "remount": True,
    "device-reused-other-volume": False,
    "birth-differs": False,
    "cross-volume-same-birth": False,
    "no-volume-remount": False,
    "no-volume-same-device": True,
}
#: Present but unusable sidecar values: each must invalidate without raising.
_MALFORMED_BIRTHS = (None, "1700000000.5", 0, -1, True, 10**400, "NaN-token")
_MALFORMED_VOLUMES = (
    True, 7, "not-a-uuid", str(uuid.UUID(int=(0xBEEF << 96) | 0xABC)).upper(),
    "00000000-0000-0000-0000-000000000000")


def _identity_damage_cases():
    cases = []
    for target in ("keys", "segment"):
        cases += [f"{target}:{name}" for name in _IDENTITY_VERDICTS]
        cases += [f"{target}:legacy-sidecar", f"{target}:malformed"]
    return cases


def _write_meta_with(meta_path, original, where, field, value):
    """Rewrite the sidecar with one field replaced (a non-finite float is
    written as the raw JSON token ``NaN``, as a hand-edited file would)."""
    meta = json.loads(original)
    holder = meta if where == "keys" else meta["coverage"][0]
    holder[field] = "__TOKEN__" if value == "NaN-token" else value
    meta_path.write_text(json.dumps(meta).replace('"__TOKEN__"', "NaN"))


@pytest.mark.parametrize("damage", [
    "legacy", "replaced", "shrunk",
    "segment-replaced", "segment-shrunk", "uncovered-before-covered",
    *_identity_damage_cases(),
])
def test_index_validity_rejects_legacy_replaced_shrunk(
    tmp_path, monkeypatch, damage,
):
    """C1: an index a fresh process cannot prove complete must fail closed.

    Trusting any of these would let a dedupe check skip an observation whose
    natural key the keys file holds but whose journal record is gone, or miss
    one it never covered: a legacy index has no coverage proof, a replaced or
    shrunk keys file and a replaced or shrunk segment no longer match their
    publication, and an uncovered segment that sorts before a covered one was
    written outside the appender protocol (the cutover bootstrap).

    #1080: the ``keys:``/``segment:`` cases apply an identity transition to
    that one file through `_QuotaIdentitySeams` (see `_IDENTITY_VERDICTS`).
    A sidecar written before #1080 (no birth or volume) keeps the device rule;
    a present malformed birth or volume invalidates the index, never raises.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    target, _, case = damage.partition(":")
    seams = _QuotaIdentitySeams(jr, monkeypatch) if case else None
    if case.startswith("no-volume"):
        seams.report_volume = False
    for offset in (10, 11):
        jr.append_record(_quota_obs_at(jl, offset), now_utc=FIXED)
    assert jr.rebuild_quota_index() == "published"
    keys_path, meta_path = _quota_index_paths()
    assert jr.quota_index_valid()
    meta = json.loads(meta_path.read_text())
    assert meta["v"] == 1 and meta["key_count"] == 2
    assert meta["index_bytes"] == 2 * 19

    # Growth by the appender protocol and a later segment keep it valid.
    jr.append_record(_quota_obs_at(jl, 12), now_utc=FIXED, dedupe_codex_quota=True)
    jr.append_record(_quota_obs_at(jl, 13), now_utc=AUGUST, dedupe_codex_quota=True)
    assert jr.quota_index_valid()

    july = core.JOURNAL_DIR / "observations-2026-07.jsonl"
    if case:
        meta = json.loads(meta_path.read_text())
        assert meta["coverage"][0]["segment"] == july.name
        published = {"keys": keys_path, "segment": july}[target]
        recorded = ((meta["index_dev"], meta["index_ino"],
                     meta.get("index_birth"), meta.get("index_volume"))
                    if target == "keys" else _coverage_identity(meta, july.name))
        reported = seams.identity_of(published)
        ino = published.stat().st_ino
        if case in IDENTITY_TRANSITIONS:
            seams.arm(ino, **IDENTITY_TRANSITIONS[case])
        elif case == "no-volume-remount":
            seams.arm(ino, dev_offset=REMOUNT_OFFSET)
        elif case == "legacy-sidecar":
            meta.pop("index_birth", None)
            meta.pop("index_volume", None)
            for entry in meta["coverage"]:
                entry.pop("birth", None)
                entry.pop("volume", None)
            meta_path.write_text(json.dumps(meta))
            assert jr.quota_index_valid(), (
                "a valid pre-#1080 sidecar was rejected on the same device")
            seams.arm(ino, dev_offset=REMOUNT_OFFSET)
        elif case == "malformed":
            original = meta_path.read_text()
            for field, values in ((("index_birth" if target == "keys"
                                    else "birth"), _MALFORMED_BIRTHS),
                                  (("index_volume" if target == "keys"
                                    else "volume"), _MALFORMED_VOLUMES)):
                for value in values:
                    _write_meta_with(meta_path, original, target, field, value)
                    assert jr._read_quota_index_meta(core.JOURNAL_DIR) is None, (
                        f"{field}={value!r} was accepted")
                    assert not jr.quota_index_valid()
            meta_path.write_text(original)
            assert jr.quota_index_valid()
            # Leave one malformed value for the rebuild below to replace.
            _write_meta_with(meta_path, original, target,
                             "index_birth" if target == "keys" else "birth",
                             "NaN-token")
        verdict = _IDENTITY_VERDICTS.get(case, False)
        assert jr.quota_index_valid() is verdict, (
            f"{damage}: expected the index {'valid' if verdict else 'invalid'}")
        # The publication recorded exactly what the wrappers reported.
        assert recorded == reported
        if verdict:
            # The consumers take the verdict: no rebuild is requested or run.
            _forget_quota_index(jr)
            jr.ensure_quota_index(budgeted=True)
            assert jr.rebuild_quota_index() == "already_valid"
            return
    elif damage == "legacy":
        meta_path.unlink()
    elif damage == "replaced":
        copy = keys_path.with_name("replacement")
        shutil.copyfile(keys_path, copy)
        os.replace(copy, keys_path)
    elif damage == "shrunk":
        os.truncate(keys_path, meta["index_bytes"] - 19)
    elif damage == "segment-replaced":
        copy = july.with_name("replacement")
        shutil.copyfile(july, copy)
        os.replace(copy, july)
    elif damage == "segment-shrunk":
        first_line = july.read_bytes().index(b"\n") + 1
        os.truncate(july, first_line)
    else:
        (core.JOURNAL_DIR / "bootstrap-20260101T000000_000000.jsonl").write_bytes(
            b"{}\n")
    assert not jr.quota_index_valid()

    _forget_quota_index(jr)
    with pytest.raises(jr.QuotaIndexUnavailable):
        jr.ensure_quota_index(budgeted=True)
    assert jr.rebuild_quota_index() == "published"
    assert jr.quota_index_valid()


_VOL_A = str(uuid.UUID(int=(0xA << 96) | 1))
_VOL_B = str(uuid.UUID(int=(0xB << 96) | 1))


def _stat_standin(dev, ino, birth=None):
    st = types.SimpleNamespace(st_dev=dev, st_ino=ino, st_size=0)
    if birth is not None:
        st.st_birthtime = birth
    return st


@pytest.mark.parametrize("recorded,current,volume,same", [
    # Inode equality is mandatory, whatever else matches.
    ((1, 5, 10.5, _VOL_A), (1, 6, 10.5), _VOL_A, False),
    # Known births that differ: another file.
    ((1, 5, 10.5, _VOL_A), (1, 5, 11.5), _VOL_A, False),
    # Both volumes known: the volume decides, the device is ignored.
    ((1, 5, 10.5, _VOL_A), (2, 5, 10.5), _VOL_A, True),
    ((1, 5, 10.5, _VOL_A), (1, 5, 10.5), _VOL_B, False),
    # One or both volumes unknown: the device decides.
    ((1, 5, 10.5, None), (1, 5, 10.5), _VOL_A, True),
    ((1, 5, 10.5, None), (2, 5, 10.5), _VOL_A, False),
    ((1, 5, 10.5, _VOL_A), (2, 5, 10.5), None, False),
    ((1, 5, 10.5, None), (1, 5, 10.5), None, True),
    # Births unknown on either side: no birth rule.
    ((1, 5, None, _VOL_A), (2, 5, 99.5), _VOL_A, True),
    ((1, 5, 10.5, _VOL_A), (2, 5, None), _VOL_A, True),
    # An int and a float birth of one value are the same birth.
    ((1, 5, 10, _VOL_A), (1, 5, 10.0), _VOL_A, True),
])
def test_quota_same_file_rule(tmp_path, monkeypatch, recorded, current,
                              volume, same):
    """#1080 §3.2 as a table on stat stand-ins, so the rule cannot depend on
    the platform the suite happens to run on."""
    _ns, _quota, jr, _jl = _load(tmp_path, monkeypatch)
    assert jr._quota_same_file(recorded, _stat_standin(*current), volume) is same


@pytest.mark.parametrize("value,usable", [
    (1, True), (2**53, True), (1.5, True), (1e-300, True),
    (0, False), (-1, False), (2**53 + 1, False), (10**400, False),
    (0.0, False), (-0.5, False), (float("nan"), False), (float("inf"), False),
    (True, False), (None, False), ("1.5", False),
])
def test_usable_quota_birth(tmp_path, monkeypatch, value, usable):
    """#1080: a birth is a positive finite number; ``10**400`` must not reach
    ``math.isfinite`` (it raises OverflowError) and a bool is not a number."""
    _ns, _quota, jr, _jl = _load(tmp_path, monkeypatch)
    assert jr._usable_quota_birth(value) is usable


def test_load_race_check_follows_the_volume_rule(tmp_path, monkeypatch):
    """#1080: the load compares its descriptor with what validation observed.

    After a remount the keys file must load (otherwise every remount costs a
    rebuild); a descriptor on another volume than the validated path is a
    replaced file and must not be loaded.
    """
    _ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    seams = _QuotaIdentitySeams(jr, monkeypatch)
    assert jr.append_record(_quota_obs_at(jl, 10), now_utc=FIXED,
                            dedupe_codex_quota=True)
    keys_path, _meta_path = _quota_index_paths()
    keys_ino = keys_path.stat().st_ino

    seams.arm(keys_ino, dev_offset=REMOUNT_OFFSET)
    _forget_quota_index(jr)
    jr._load_quota_dedup_keys()
    assert jr._QUOTA_DEDUP_LOADED

    seams.arm(keys_ino, paths=False, volume=OTHER_VOLUME)
    _forget_quota_index(jr)
    with pytest.raises(jr.QuotaIndexUnavailable, match="was replaced"):
        jr._load_quota_dedup_keys()


@pytest.mark.parametrize("form", ["path", "fd"])
def test_quota_identity_takes_one_observation_of_one_target(
    tmp_path, monkeypatch, form,
):
    """#1080: an identity is one stat and one volume lookup of the SAME target.

    A second stat could pair the size of one file with the inode of its
    replacement; a volume read from another target than the stat would
    validate a file by someone else's volume.
    """
    _ns, _quota, jr, _jl = _load(tmp_path, monkeypatch)
    calls: list = []
    serial = {"n": 0}

    def scripted(kind):
        def call(target):
            serial["n"] += 1
            calls.append((kind, target))
            if kind == "volume":
                return str(uuid.UUID(int=(0xC << 96) | serial["n"]))
            return _stat_standin(100 + serial["n"], 200 + serial["n"],
                                 300.5 + serial["n"])
        return call

    monkeypatch.setattr(jr, "_quota_stat", scripted("stat"))
    monkeypatch.setattr(jr, "_quota_fstat", scripted("fstat"))
    monkeypatch.setattr(jr, "_quota_volume_of", scripted("volume"))
    target = tmp_path / "keys" if form == "path" else 11
    st, identity = (jr._quota_identity(path=target) if form == "path"
                    else jr._quota_identity(fd=target))
    stat_kind = "stat" if form == "path" else "fstat"
    assert calls == [(stat_kind, target), ("volume", target)]
    assert identity == (101, 201, 301.5, str(uuid.UUID(int=(0xC << 96) | 2)))
    assert (st.st_dev, st.st_ino) == identity[:2]


@pytest.mark.skipif(sys.platform != "darwin", reason="getattrlist is Darwin-only")
def test_quota_volume_of_real_binding(tmp_path, monkeypatch):
    """#1080: the real ``getattrlist``/``fgetattrlist`` binding, which every
    seam-driven case hides: path, descriptor and symlink name one volume, and
    a missing path or a closed descriptor gives no volume, never an error."""
    _ns, _quota, jr, _jl = _load(tmp_path, monkeypatch)
    target = tmp_path / "file"
    target.write_bytes(b"x")
    link = tmp_path / "link"
    link.symlink_to(target)
    volume = jr._quota_volume_of(str(target))
    assert volume is not None and str(uuid.UUID(volume)) == volume
    assert volume != "00000000-0000-0000-0000-000000000000"
    fd = os.open(target, os.O_RDONLY)
    try:
        assert jr._quota_volume_of(fd) == volume
    finally:
        os.close(fd)
    assert jr._quota_volume_of(link) == volume
    assert jr._quota_volume_of(tmp_path / "missing") is None
    # Not a just-closed descriptor, which another thread could reuse: 2**30 is
    # above every per-process descriptor limit macOS and Linux allow (EBADF).
    assert jr._quota_volume_of(2**30) is None


def test_quota_volume_of_rejects_bad_replies_and_caches_binding_failure(
    tmp_path, monkeypatch,
):
    """#1080: on every platform, through stand-ins for the libc binding.

    A non-zero return, a reply length outside 20..64 (a short buffer returns
    0 with a truncated length) or the all-zero UUID is no volume; a binding
    that cannot be made is tried once per process; off Darwin the binding is
    never touched. A wrong answer here would validate an index by garbage.
    """
    import ctypes

    _ns, _quota, jr, _jl = _load(tmp_path, monkeypatch)
    real_libc = jr._quota_libc
    monkeypatch.setattr(jr, "_QUOTA_PLATFORM", "darwin")
    good = uuid.UUID(int=(0xD << 96) | 42)
    received: list = []

    def binding(rc, length, raw):
        reply = length.to_bytes(4, sys.byteorder) + raw

        def call(target, _attrs, buf, size, options):
            received.append((target, size, options))
            ctypes.memmove(buf, reply, len(reply))
            return rc
        return types.SimpleNamespace(attrlist=None, getattrlist=call,
                                     fgetattrlist=call)

    def lookup(rc, length, raw, target):
        monkeypatch.setattr(jr, "_quota_libc", lambda: binding(rc, length, raw))
        return jr._quota_volume_of(target)

    assert lookup(0, 20, good.bytes, str(tmp_path)) == str(good)
    assert received[-1] == (os.fsencode(str(tmp_path)), 64, 0)
    assert lookup(0, 20, good.bytes, 5) == str(good)
    assert received[-1] == (5, 64, 0)
    assert lookup(-1, 20, good.bytes, 5) is None
    assert lookup(0, 19, good.bytes, 5) is None
    assert lookup(0, 65, good.bytes, 5) is None
    assert lookup(0, 20, bytes(16), 5) is None

    # A binding that cannot be made: one attempt, then cached unavailability.
    for broken in (OSError("no libc"), None):
        attempts = {"n": 0}

        def cdll(*_args, broken=broken, **_kwargs):
            attempts["n"] += 1
            if broken is not None:
                raise broken
            return object()  # no getattrlist symbol: AttributeError

        # A fresh process: the real binding, nothing bound yet.
        monkeypatch.setattr(jr, "_quota_libc", real_libc)
        monkeypatch.setattr(jr, "_QUOTA_LIBC_BINDING", jr._QUOTA_LIBC_UNBOUND)
        monkeypatch.setattr(ctypes, "CDLL", cdll)
        assert jr._quota_volume_of(str(tmp_path)) is None
        assert jr._quota_volume_of(str(tmp_path)) is None
        assert attempts["n"] == 1

    monkeypatch.setattr(jr, "_QUOTA_PLATFORM", "linux")
    touched: list = []
    monkeypatch.setattr(jr, "_quota_libc", lambda: touched.append(1))
    assert jr._quota_volume_of(str(tmp_path)) is None
    assert touched == []


@pytest.mark.parametrize("transition", [
    "remount", "birth-differs", "device-reused-other-volume",
])
def test_process_local_set_detects_shrink_and_foreign_growth(
    tmp_path, monkeypatch, transition,
):
    """C3: a long-lived process must follow the keys file, not a stale copy.

    Missing foreign growth re-journals an observation another process already
    retained; reading growth from a stale offset after a shrink parses keys
    from the middle of the file.

    #1080: the same file seen after a device-only remount must be followed
    incrementally (a reload would be a rebuild-sized cost for nothing), while
    a file with another birth or on another volume is another file whose set
    must be dropped. The append path compares on its own, so its transition
    is armed only after catch-up has run, at its own descriptor stat.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    seams = _QuotaIdentitySeams(jr, monkeypatch)
    first, foreign, later = (_quota_obs_at(jl, n) for n in (10, 11, 12))
    assert jr.append_record(first, now_utc=FIXED, dedupe_codex_quota=True)
    keys_path, _meta_path = _quota_index_paths()

    # Another process appends `foreign` by the appender protocol.
    jr.append_record(foreign, now_utc=FIXED)
    foreign_key = jr._codex_quota_natural_key(foreign)
    with open(keys_path, "ab") as handle:
        handle.write(f"{foreign_key}\n".encode("ascii"))
    assert jr.append_record(
        foreign, now_utc=FIXED, dedupe_codex_quota=True) is None, (
        "the loaded set missed a key another process appended")
    assert _journal_quota_multiplicity(jr, jl)[foreign_key] == 1

    # An external shrink below what this process consumed.
    os.truncate(keys_path, keys_path.stat().st_size - 19)
    assert jr.append_record(later, now_utc=FIXED, dedupe_codex_quota=True)
    assert foreign_key not in jr._QUOTA_DEDUP_KEYS, (
        "the shrink was not detected; the stale set survived")
    assert {jr._codex_quota_natural_key(first),
            jr._codex_quota_natural_key(later)} <= jr._QUOTA_DEDUP_KEYS

    # Catch-up: a fresh load, then the transition and a foreign key.
    _forget_quota_index(jr)
    jr._load_quota_dedup_keys()
    loaded = jr._QUOTA_DEDUP_IDENTITY
    consumed = loaded[-1]
    keys_ino = keys_path.stat().st_ino
    seams.arm(keys_ino, **IDENTITY_TRANSITIONS[transition])
    grown_key = jr._codex_quota_natural_key(_quota_obs_at(jl, 13))
    with open(keys_path, "ab") as handle:
        handle.write(f"{grown_key}\n".encode("ascii"))
    preads: list = []
    validations = {"n": 0}
    real_pread, real_validation = os.pread, jr._quota_index_validation

    def pread(fd, length, offset):
        preads.append((length, offset))
        return real_pread(fd, length, offset)

    def validation(journal_dir):
        validations["n"] += 1
        return real_validation(journal_dir)

    with monkeypatch.context() as patched:
        patched.setattr(jr.os, "pread", pread)
        patched.setattr(jr, "_quota_index_validation", validation)
        if transition == "remount":
            jr._load_quota_dedup_keys()
        else:
            with pytest.raises(jr.QuotaIndexUnavailable):
                jr._load_quota_dedup_keys()
    if transition == "remount":
        assert validations["n"] == 0 and preads == [(19, consumed)], (
            "the remounted keys file was reloaded instead of followed")
        assert grown_key in jr._QUOTA_DEDUP_KEYS
        assert jr._QUOTA_DEDUP_IDENTITY == (
            *seams.identity_of(keys_path), consumed + 19)
    else:
        assert validations["n"] == 1, "the set was not re-validated"
        assert not jr._QUOTA_DEDUP_LOADED and grown_key not in jr._QUOTA_DEDUP_KEYS, (
            "a set loaded from another file survived")

    # Append, independently of catch-up: load and catch up untransitioned,
    # then arm the transition at the append's own descriptor stat only.
    seams.disarm()
    _forget_quota_index(jr)
    jr._load_quota_dedup_keys()
    jr._load_quota_dedup_keys()
    before = jr._QUOTA_DEDUP_IDENTITY
    seams.arm(keys_ino, paths=False, **IDENTITY_TRANSITIONS[transition])
    jr._append_quota_dedup_key(jr._codex_quota_natural_key(_quota_obs_at(jl, 14)))
    size = keys_path.stat().st_size
    if transition == "remount":
        assert jr._QUOTA_DEDUP_IDENTITY == (
            before[0] + REMOUNT_OFFSET, *before[1:4], size), (
            "the append did not adopt the remounted keys file")
        assert jr._catch_up_loaded_quota_keys(keys_path)
    else:
        assert jr._QUOTA_DEDUP_IDENTITY == before, (
            "the append adopted another file's identity")
        assert not jr._catch_up_loaded_quota_keys(keys_path)


class _InjectedCrash(Exception):
    """A process death at an injected point."""


def _full_scan_oracle(jr, jl):
    return set(_journal_quota_multiplicity(jr, jl))


def test_rebuild_publishes_the_identity_of_a_segment_it_discovers(
    tmp_path, monkeypatch,
):
    """#1080: a segment created after the capture (a month rollover during a
    single rebuild attempt) enters through the discovery branch of
    `_quota_uncovered`, and its published coverage entry must carry that
    segment's birth and volume. A dropped field would leave the segment on
    the device rule, so the next remount would rebuild the index again."""
    _ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    seams = _QuotaIdentitySeams(jr, monkeypatch)
    core = importlib.import_module("_cctally_core")
    update = importlib.import_module("_cctally_update")
    monkeypatch.setattr(update, "_spawn_detached", lambda command: True)
    observations = [_quota_obs_at(jl, n) for n in range(3)]
    for obs in observations[:2]:
        jr.append_record(obs, now_utc=FIXED)
    july = core.JOURNAL_DIR / "observations-2026-07.jsonl"
    august = core.JOURNAL_DIR / "observations-2026-08.jsonl"
    assert july.exists() and not august.exists()

    def rollover_after_capture(name):
        if name == "captured" and not august.exists():
            jr.append_record(observations[2], now_utc=AUGUST)

    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK",
                        rollover_after_capture)
    # One attempt, so the publication is the one that discovered August.
    assert jr.rebuild_quota_index(max_attempts=1) == "published"
    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", None)
    assert august.exists()
    _keys_path, meta_path = _quota_index_paths()
    meta = json.loads(meta_path.read_text())
    assert [e["segment"] for e in meta["coverage"]] == [july.name, august.name]
    for segment in (july, august):
        assert _coverage_identity(meta, segment.name) == seams.identity_of(segment)
    assert jr.quota_index_valid()


def test_rebuild_concurrent_appends_rollover_torn_tail_crash_between_renames(
    tmp_path, monkeypatch,
):
    """T-C2: the rebuild's key set equals a full scan under every schedule.

    An extra key (from a torn line) would make a later retry skip an
    observation whose record is not durable; a missing key (appended during
    the lock-free scan, at rollover, or in the publication race) re-journals an
    observation. Journal multiplicity is counted in the journal itself, and
    only C2's two named allowances may exceed one.

    #1080: every file has a stable birth and volume through the seams, so the
    publication must record them for the keys file, the initially captured
    segments and the segment the rollover creates (a dropped field would make
    the index fall back to the device rule). A device-only remount during a
    single attempt must still publish, and a volume change must still fail:
    the rebuild's descriptor and coverage checks use the identity rule.
    """
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    seams = _QuotaIdentitySeams(jr, monkeypatch)
    core = importlib.import_module("_cctally_core")
    update = importlib.import_module("_cctally_update")
    spawned: list[str] = []
    monkeypatch.setattr(
        update, "_spawn_detached",
        lambda command: spawned.append(command) or True)
    observations = [_quota_obs_at(jl, n) for n in range(12)]
    key = [jr._codex_quota_natural_key(obs) for obs in observations]
    july = core.JOURNAL_DIR / "observations-2026-07.jsonl"

    # A legacy journal that predates the index; then a published index that a
    # torn keys file has invalidated, so the sidecar of the crashed publication
    # below is an OLD one.
    for obs in observations[:5]:
        jr.append_record(obs, now_utc=FIXED)
    assert jr.rebuild_quota_index() == "published"
    keys_path, meta_path = _quota_index_paths()
    _tear_index(keys_path)
    _forget_quota_index(jr)
    assert not jr.quota_index_valid()

    # One attempt with a transition of every file right after the capture.
    def armed_at_captured(**transition):
        def hook(name):
            if name == "captured":
                seams.arm(None, **transition)
        return hook

    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK",
                        armed_at_captured(volume=OTHER_VOLUME))
    assert jr.rebuild_quota_index(max_attempts=1) == "failed", (
        "a rebuild accepted a segment that moved to another volume")
    assert not jr.quota_index_valid()
    seams.disarm()
    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK",
                        armed_at_captured(dev_offset=REMOUNT_OFFSET))
    assert jr.rebuild_quota_index(max_attempts=1) == "published", (
        "a device-only remount during the rebuild failed it")
    assert jr.quota_index_valid()
    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", None)
    seams.disarm()
    _tear_index(keys_path)
    _forget_quota_index(jr)
    assert not jr.quota_index_valid()

    fired: dict[str, int] = collections.Counter()

    def phase(name):
        fired[name] += 1
        if name == "captured" and fired[name] == 1:
            # Concurrent growth during the lock-free scan, then a writer that
            # crashed mid-line.
            jr.append_record(observations[5], now_utc=FIXED)
            with open(july, "ab") as handle:
                handle.write(b'{"t":"obs","torn":')
        elif name == "scanned" and fired[name] == 1:
            # The next append repairs the torn tail; then a month rollover.
            jr.append_record(observations[6], now_utc=FIXED)
            jr.append_record(observations[7], now_utc=AUGUST)
        elif name == "before_lock" and fired[name] == 1:
            # The publication race: growth after the last catch-up round.
            jr.append_record(observations[8], now_utc=AUGUST)
        elif name == "between_renames" and fired[name] == 1:
            raise _InjectedCrash

    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", phase)
    with pytest.raises(_InjectedCrash):
        jr.rebuild_quota_index()
    assert meta_path.exists()
    assert not jr.quota_index_valid(), (
        "a keys file renamed under an old sidecar was accepted")

    assert jr.rebuild_quota_index() == "published"
    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", None)
    assert jr.quota_index_valid()
    meta = json.loads(meta_path.read_text())
    assert (meta["index_dev"], meta["index_ino"], meta.get("index_birth"),
            meta.get("index_volume")) == seams.identity_of(keys_path)
    august = core.JOURNAL_DIR / "observations-2026-08.jsonl"
    assert [e["segment"] for e in meta["coverage"]] == [july.name, august.name]
    for segment in (july, august):
        assert _coverage_identity(meta, segment.name) == seams.identity_of(segment)
    lines = keys_path.read_text(encoding="ascii").splitlines()
    assert set(lines) == _full_scan_oracle(jr, jl) == set(key[:9])
    assert len(lines) == len(set(lines))
    assert json.loads(meta_path.read_text())["key_count"] == len(lines)

    # A second contender finds it valid; every retry of a retained
    # observation, in a fresh process, is skipped.
    assert jr.rebuild_quota_index() == "already_valid"
    _forget_quota_index(jr)
    for obs in observations[:9]:
        assert jr.append_record(obs, now_utc=AUGUST, dedupe_codex_quota=True) is None

    # Allowance 1: a crash between the journal fsync and the key fsync.
    real_key_append = jr._append_quota_dedup_key
    crashes = {"left": 1}

    def crashing_key_append(natural_key):
        if crashes["left"]:
            crashes["left"] -= 1
            raise _InjectedCrash
        return real_key_append(natural_key)

    monkeypatch.setattr(jr, "_append_quota_dedup_key", crashing_key_append)
    with pytest.raises(_InjectedCrash):
        jr.append_record(observations[9], now_utc=AUGUST, dedupe_codex_quota=True)
    assert jr.append_record(
        observations[9], now_utc=AUGUST, dedupe_codex_quota=True) is not None

    # Allowance 2: an older binary's stale loaded set re-appends a key that
    # another process added after its load (it never re-reads the file).
    jr.append_record(observations[10], now_utc=AUGUST, dedupe_codex_quota=True)
    jr.append_record(observations[10], now_utc=AUGUST)
    with open(keys_path, "ab") as handle:
        handle.write(f"{key[10]}\n".encode("ascii"))
    # This binary re-reads the file, so it does not.
    assert jr.append_record(
        observations[10], now_utc=AUGUST, dedupe_codex_quota=True) is None

    multiplicity = _journal_quota_multiplicity(jr, jl)
    assert {k for k, n in multiplicity.items() if n > 1} == {key[9], key[10]}
    assert max(multiplicity.values()) == 2

    # Repeated loss: a segment replaced on every attempt ends in a recorded
    # failure, the index stays invalid, and a later request retries.
    _tear_index(keys_path)
    _forget_quota_index(jr)

    def replace_segment(name):
        if name == "captured":
            copy = july.with_name("replacement")
            shutil.copyfile(july, copy)
            os.replace(copy, july)

    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", replace_segment)
    assert jr.rebuild_quota_index(max_attempts=3) == "failed"
    assert not jr.quota_index_valid()
    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", None)

    # Duplicate contenders: while a worker holds the rebuild lock a request
    # spawns nothing; once it is free one request spawns, and an immediate
    # second one is throttled.
    holder = os.open(str(jr._quota_index_rebuild_lock_path()),
                     os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert jr.request_quota_index_rebuild() is True
        assert spawned == []
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        os.close(holder)
    jr._quota_index_rebuild_marker_path().unlink(missing_ok=True)
    assert jr.request_quota_index_rebuild() is True
    assert jr.request_quota_index_rebuild() is True
    assert spawned == ["_quota-index-rebuild"]

    # With no birth and no volume reported, none is written (the fallback).
    seams.report_birth = seams.report_volume = False
    assert jr.rebuild_quota_index() == "published"
    lines = keys_path.read_text(encoding="ascii").splitlines()
    assert set(lines) == _full_scan_oracle(jr, jl)
    meta = json.loads(meta_path.read_text())
    assert not {"index_birth", "index_volume"} & set(meta)
    assert all(not {"birth", "volume"} & set(e) for e in meta["coverage"])
    assert jr.quota_index_valid()


@pytest.mark.parametrize("population,catchup", [
    (20, 5), (200, 5), (20, 50), (200, 50),
])
def test_rebuild_locked_work_independent_of_population_and_catchup(
    tmp_path, monkeypatch, population, catchup,
):
    """C7: appenders wait on the leaf lock, so the rebuild's locked section
    must read and fsync only the uncovered suffix. A locked section that grew
    with the index or with catch-up volume would stall every hook's journal
    append for a history-sized interval (#977)."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    july = core.JOURNAL_DIR / "observations-2026-07.jsonl"
    for n in range(population):
        jr.append_record(_quota_obs_at(jl, n), now_utc=FIXED)

    suffix = {"bytes": 0}
    fired: dict[str, int] = collections.Counter()

    def phase(name):
        fired[name] += 1
        if name == "scanned" and fired[name] == 1:
            for n in range(catchup):
                jr.append_record(_quota_obs_at(jl, 10_000 + n), now_utc=FIXED)
        elif name == "before_lock" and fired[name] == 1:
            start = july.stat().st_size
            for n in range(3):
                jr.append_record(_quota_obs_at(jl, 20_000 + n), now_utc=FIXED)
            suffix["bytes"] = july.stat().st_size - start

    held = {"on": False}
    measured = collections.Counter()
    unsynced_keys: dict[int, int] = collections.defaultdict(int)
    real_acquire, real_release = jr._acquire_leaf_lock, jr._release_leaf_lock
    real_write_all, real_fsync = jr._write_all, os.fsync
    real_scan = jr._scan_quota_keys_range

    def acquire():
        fd = real_acquire()
        held["on"] = True
        return fd

    def release(fd):
        held["on"] = False
        real_release(fd)

    def write_all(fd, data):
        if bytes(data[:2]) == b"o:":
            unsynced_keys[fd] += len(data)
            if held["on"]:
                measured["locked_key_bytes_written"] += len(data)
        real_write_all(fd, data)

    def fsync(fd):
        if held["on"]:
            measured["locked_key_bytes_fsynced"] += unsynced_keys.get(fd, 0)
        unsynced_keys[fd] = 0
        return real_fsync(fd)

    def scan(segment, start, end, *args, **kwargs):
        if held["on"]:
            measured["locked_bytes_read"] += end - start
        return real_scan(segment, start, end, *args, **kwargs)

    monkeypatch.setattr(jr, "_acquire_leaf_lock", acquire)
    monkeypatch.setattr(jr, "_release_leaf_lock", release)
    monkeypatch.setattr(jr, "_write_all", write_all)
    monkeypatch.setattr(jr.os, "fsync", fsync)
    monkeypatch.setattr(jr, "_scan_quota_keys_range", scan)
    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", phase)

    assert jr.rebuild_quota_index() == "published"
    assert fired["catchup"] >= 1
    assert suffix["bytes"] > 0
    assert measured["locked_bytes_read"] == suffix["bytes"]
    assert measured["locked_key_bytes_written"] == 3 * 19
    assert measured["locked_key_bytes_fsynced"] == 3 * 19

    monkeypatch.setattr(jr, "_QUOTA_INDEX_REBUILD_PHASE_HOOK", None)
    keys_path, _meta_path = _quota_index_paths()
    assert set(keys_path.read_text(encoding="ascii").splitlines()) == (
        _full_scan_oracle(jr, jl))


def _codex_home_with_rollouts(tmp_path, monkeypatch, *names):
    provider_root = tmp_path / "fake-codex-home"
    paths = []
    for name in names:
        rollout = provider_root / "sessions" / "2026" / "07" / "15" / name
        rollout.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(CODEX_S1_FIXTURE, rollout)
        paths.append(rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    return paths


def _file_offsets(ns, paths):
    conn = ns["open_cache_db"]()
    try:
        return {
            path.name: (conn.execute(
                "SELECT last_byte_offset FROM codex_session_files WHERE path=?",
                (str(path),)).fetchone() or (0,))[0]
            for path in paths
        }
    finally:
        conn.close()


def test_unbudgeted_sync_rebuilds_the_index_before_taking_producer_locks(
    tmp_path, monkeypatch,
):
    """C6: an explicit sync repairs a damaged index BEFORE it takes the cache
    writer flocks. Scanning the journal inside a quota append instead holds
    both flocks for the whole scan, so every concurrent hook loses its sync."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    (rollout,) = _codex_home_with_rollouts(tmp_path, monkeypatch, "rollout-s1.jsonl")
    ns["open_db"]().close()
    # As above: the earlier sync's cache.db exists (#973 C9).
    ns["open_cache_db"]().close()
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T12:00:00Z")
    cache_mod._append_codex_quota_obs([_quota_row(10)])
    monkeypatch.delenv("CCTALLY_AS_OF")
    keys_path, _meta_path = _quota_index_paths()
    _remove_index(keys_path)
    _forget_quota_index(jr)

    original_sizes = _segment_sizes()
    reads_inside_append = []
    real_scan = jr._scan_quota_keys_range
    real_append = jr.append_codex_quota_batch

    def tracking_scan(path, start, end, identity):
        reads_inside_append.append((path.name, start, end))
        return real_scan(path, start, end, identity)

    def tracking_append(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(jr, "_scan_quota_keys_range", tracking_scan)
            return real_append(*args, **kwargs)

    monkeypatch.setattr(jr, "append_codex_quota_batch", tracking_append)
    core = importlib.import_module("_cctally_core")
    flock_free_during_rebuild: list[bool] = []
    real_rebuild = getattr(jr, "rebuild_quota_index", None)

    def probing_rebuild(*args, **kwargs):
        fd = os.open(str(core.CACHE_LOCK_PATH), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            flock_free_during_rebuild.append(True)
        except BlockingIOError:
            flock_free_during_rebuild.append(False)
        finally:
            os.close(fd)
        return real_rebuild(*args, **kwargs)

    if real_rebuild is not None:
        monkeypatch.setattr(jr, "rebuild_quota_index", probing_rebuild)
    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache, quota_reconcile="defer")
    finally:
        cache.close()

    # #1228 may reconcile new file decisions written since the rebuild.
    # None of the history present before locking can be read a second time.
    assert original_sizes and all(
        start >= original_sizes.get(name, 0)
        for name, start, end in reads_inside_append), reads_inside_append
    assert sum(end - start for _, start, end in reads_inside_append) <= 4 * 1024 * 1024
    assert flock_free_during_rebuild == [True]
    assert stats.deferred_reason is None
    assert jr.quota_index_valid()
    assert _file_offsets(ns, [rollout])[rollout.name] > 0
    assert len(_journal_quota_multiplicity(jr, jl)) > 1


def test_mid_sync_index_loss_defers_and_keeps_committed_predecessors(
    tmp_path, monkeypatch,
):
    """C5/C6: an index that becomes invalid mid-walk stops ingest at the next
    quota-bearing file with its offset unadvanced, keeps the files already
    prepared and journaled, and requests the worker after the flocks are
    released. Advancing past the refused file would drop its observations
    from the journal for good once the rollout evaporates."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    update = importlib.import_module("_cctally_update")
    core = importlib.import_module("_cctally_core")
    paths = _codex_home_with_rollouts(
        tmp_path, monkeypatch, "rollout-a.jsonl", "rollout-b.jsonl")
    ns["open_db"]().close()
    assert jr.rebuild_quota_index() == "published"
    spawned: list[tuple[str, bool]] = []

    def spawn(command):
        fd = os.open(str(core.CACHE_LOCK_PATH), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            free = True
        except BlockingIOError:
            free = False
        finally:
            os.close(fd)
        spawned.append((command, free))
        return True

    monkeypatch.setattr(update, "_spawn_detached", spawn)
    keys_path, _meta_path = _quota_index_paths()
    prepared: list[str] = []

    def lose_index(path_str):
        prepared.append(path_str)
        if len(prepared) == 1:
            copy = keys_path.with_name("replacement")
            shutil.copyfile(keys_path, copy)
            os.replace(copy, keys_path)

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](
            cache, quota_reconcile="defer", _on_file_prepared=lose_index)
    finally:
        cache.close()

    assert stats.deferred_reason == "quota_index_pending"
    offsets = _file_offsets(ns, paths)
    advanced = sorted(name for name, offset in offsets.items() if offset > 0)
    assert advanced == [Path(prepared[0]).name], offsets
    assert ("_quota-index-rebuild", True) in spawned


def test_a_mid_walk_index_loss_during_the_first_build_spawns_nothing(
    tmp_path, monkeypatch,
):
    """#862 §1 F2.4(d), final recheck P2. Failure it detects: the quota
    index becoming invalid between the pre-lock check and a quota append
    during a dashboard's first full build, whose post-lock path then stamps
    the rebuild marker and spawns `_quota-index-rebuild` beside the first
    build's 1.25-1.32 GB peak, bypassing the startup deferral every other
    Codex maintenance requester honours. Nothing is stamped or spawned
    during the first build, and the request is re-derived from the index's
    own state after the release: exactly one rebuild runs."""
    ns, _quota, jr, _jl = _load(tmp_path, monkeypatch)
    update = importlib.import_module("_cctally_update")
    dash = ns["_load_sibling"]("_cctally_dashboard")
    _codex_home_with_rollouts(
        tmp_path, monkeypatch, "rollout-a.jsonl", "rollout-b.jsonl")
    ns["open_db"]().close()
    assert jr.rebuild_quota_index() == "published"
    spawned: list[str] = []
    monkeypatch.setattr(update, "_spawn_detached",
                        lambda command: spawned.append(command) or True)
    rebuilds: list[int] = []
    real_rebuild = jr.rebuild_quota_index

    def counting_rebuild(*args, **kwargs):
        rebuilds.append(1)
        return real_rebuild(*args, **kwargs)

    monkeypatch.setattr(jr, "rebuild_quota_index", counting_rebuild)
    keys_path, _meta_path = _quota_index_paths()
    lost: list[str] = []

    def lose_index(path_str):
        if not lost:
            lost.append(path_str)
            copy = keys_path.with_name("replacement")
            shutil.copyfile(keys_path, copy)
            os.replace(copy, keys_path)

    results: list = []

    def tick(**_kwargs):
        cache = ns["open_cache_db"]()
        try:
            results.append(ns["sync_codex_cache"](
                cache, quota_reconcile="defer",
                **({} if lost else {"_on_file_prepared": lose_index})))
        finally:
            cache.close()
        return {"warnings": []}

    release = dash._StartupMaintenanceRelease()
    run = dash._startup_maintenance_iteration(tick, release)
    try:
        run()
        assert lost and results[0].deferred_reason == "quota_index_pending", (
            "non-vacuity: the first build lost the index mid-walk")
        assert spawned == [], (
            "the first build spawned a quota-index rebuild", spawned)
        assert not jr._quota_index_rebuild_marker_path().exists(), (
            "the first build stamped the rebuild marker")
        rebuilds.clear()
        run()
        run()
    finally:
        release.close()
    assert len(rebuilds) + spawned.count("_quota-index-rebuild") == 1, (
        "the dropped rebuild request was not re-derived exactly once from "
        "the index's state after the release", rebuilds, spawned)
    assert jr.quota_index_valid()


@pytest.mark.parametrize("hazard", ["history_sized", "rebuild_in_progress"])
def test_a_segment_appearing_after_the_pre_lock_check_never_rebuilds_under_flocks(
    tmp_path, monkeypatch, hazard,
):
    """C6 (#977, review R6): an explicit sync skips the pre-lock index repair
    when the journal has no segment, but another process can append the
    first segment before the sync's first quota append. That append then ran
    the process's first-use rebuild inline, under both cache writer flocks:
    a scan of whatever history is there (``history_sized``, the bound
    lowered below the raced segment), or a wait on the rebuild lock the
    worker holds (``rebuild_in_progress``) -- and every hook's sync waits
    behind both flocks meanwhile. It must defer (``quota_index_pending``)
    and request the worker after the flocks are released instead. A fresh
    store's own small first rebuild stays inline (covered by the sync tests
    above)."""
    import threading
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    update = importlib.import_module("_cctally_update")
    core = importlib.import_module("_cctally_core")
    cache_mod = importlib.import_module("_cctally_cache")
    (rollout,) = _codex_home_with_rollouts(
        tmp_path, monkeypatch, "rollout-s1.jsonl")
    ns["open_cache_db"]().close()
    _forget_quota_index(jr)
    assert jr.list_segments() == [], "non-vacuity: the pre-lock check skips"

    def flocks_free() -> bool:
        fd = os.open(str(core.CACHE_LOCK_PATH), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    # (under the writer flocks, willing to wait on the rebuild lock)
    rebuilds: list[tuple[bool, bool]] = []
    real_rebuild = jr.rebuild_quota_index

    def probing_rebuild(*args, **kwargs):
        rebuilds.append((not flocks_free(), kwargs.get("wait", True)))
        return real_rebuild(*args, **kwargs)

    monkeypatch.setattr(jr, "rebuild_quota_index", probing_rebuild)
    if hazard == "history_sized":
        monkeypatch.setattr(jr, "_QUOTA_PRODUCER_LOCKED_REBUILD_BYTES", 0,
                            raising=False)
    real_append = cache_mod._append_codex_quota_obs
    raced = []

    def racing_append(quota_rows, **kwargs):
        if quota_rows and not raced:
            # Another process's first journal line lands now.
            raced.append(jr.append_record(_codex_quota_obs(
                jl, source_root_key="root-other",
                source_path="/codex/root-other/r.jsonl", line_offset=1,
                captured_at_utc=_iso(9))))
        return real_append(quota_rows, **kwargs)

    monkeypatch.setattr(cache_mod, "_append_codex_quota_obs", racing_append)
    spawned: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        update, "_spawn_detached",
        lambda command: spawned.append((command, flocks_free())) or True)
    requests: list[bool] = []
    real_request = jr.request_quota_index_rebuild

    def requesting():
        requests.append(flocks_free())
        return real_request()

    monkeypatch.setattr(jr, "request_quota_index_rebuild", requesting)
    holder = None
    release = None
    if hazard == "rebuild_in_progress":
        core.APP_DIR.mkdir(parents=True, exist_ok=True)
        holder = os.open(str(jr._quota_index_rebuild_lock_path()),
                         os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX)
        # Bounded: a sync that waits is released (and fails the assertions)
        # rather than hanging the run.
        release = threading.Timer(3.0, fcntl.flock, (holder, fcntl.LOCK_UN))
        release.start()
    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache, quota_reconcile="defer")
    finally:
        cache.close()
        if release is not None:
            release.cancel()
            release.join()
            os.close(holder)

    assert raced, "non-vacuity: a segment appeared before the quota append"
    assert (True, True) not in rebuilds, (
        "the first quota append rebuilt the index under the writer flocks, "
        "willing to wait on the rebuild lock")
    if hazard == "history_sized":
        assert rebuilds == [], "a history-sized rebuild ran under the flocks"
    assert stats.deferred_reason == "quota_index_pending"
    assert _file_offsets(ns, [rollout])[rollout.name] == 0
    # Requested once both flocks are released. A rebuild already running
    # (``rebuild_in_progress``) is not duplicated: that worker finishes it.
    assert requests and all(requests), requests
    if hazard == "history_sized":
        assert ("_quota-index-rebuild", True) in spawned


# --------------------------------------------------------------------------
# #1145 S2 T2 — Antigravity provenance through admission, export, fold and
# rebuild (spec §6.5, §6.6, §8 F16 and its revision-3 strengthening)
# --------------------------------------------------------------------------

AG_NATURAL = "same@example.invalid"
AG_PROFILE_ROOT = "/home/agq/.gemini/antigravity-cli"
AG_RESET_OFFSETS = {"gemini-5h": 3600, "gemini-weekly": 3 * 86400,
                    "3p-5h": 7200, "3p-weekly": 4 * 86400}
AG_TABLES = ("antigravity_quota_frames", "antigravity_quota_readings",
             "antigravity_quota_fold_diagnostics", "antigravity_quota_pairs",
             "antigravity_quota_intervals")
FIXED_AUG = dt.datetime(2026, 8, 3, 12, 0, 0, tzinfo=UTC)


def _ag_receipt_obs(jl, *, captured, email=AG_NATURAL, nonce=1,
                    used=(10.0, 20.0, 30.0, 40.0), account=None):
    """One receipt from B1's kernels, journaled as §6.5 defines it. ``account``
    overrides the top-level stamp (a contradictory record)."""
    import _lib_accounts as A
    import _lib_antigravity_quota as Q
    quota = {}
    for (bucket, offset), value in zip(AG_RESET_OFFSETS.items(), used):
        quota[bucket] = {
            "remaining_fraction": round(1.0 - value / 100.0, 6),
            "reset_in_seconds": offset,
            "reset_time": (captured + dt.timedelta(seconds=offset)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
    payload = {"plan_tier": "Pro", "version": "1.20.3", "quota": quota}
    if email is not None:
        payload["email"] = email
    frame = Q.normalize_frame(json.dumps(payload).encode("utf-8"), captured)
    key = (A.account_key("antigravity", frame.email)
           if frame.email else Q.UNATTRIBUTED)
    receipt = Q.build_receipt(
        frame, registration_id="reg-b2",
        profile_key=Q.profile_key(AG_PROFILE_ROOT), account_key=key,
        alert_gates="off", alert_rules=None, captured_at=captured,
        nonce="%032x" % nonce)
    return jl.make_obs(at=receipt["captured_at"], src="antigravity-statusline",
                       provider="antigravity",
                       account=key if account is None else account,
                       payload={"kind": "antigravity_quota_receipt", **receipt})


def _ag_keys():
    import _lib_accounts as A
    return {p: A.account_key(p, AG_NATURAL)
            for p in ("claude", "codex", "antigravity")}


def _ag_quota_evt(jl, kind, *, source, account_key, evt_id, at,
                  disposition="alerted", extra=None, drop_account=False):
    payload = {"source": source, "source_root_key": "profile-1",
               "logical_limit_key": "gemini-weekly", "observed_slot": "gemini",
               "window_minutes": 10080}
    if not drop_account:
        payload["account_key"] = account_key
    if kind == "quota_threshold_event":
        payload.update({
            "resets_at_utc": "2026-08-06T00:00:00.000Z", "threshold": 90,
            "qualifying_kind": "actual", "qualifying_percent": 91.0,
            "projected_percent": None, "severity": "warn",
            "created_at_utc": at, "disposition": disposition,
            "alerted_at": at if disposition == "alerted" else None,
            "suppressed_at": at if disposition != "alerted" else None,
            "journal_identity_version": 2})
    else:
        payload.update({"rule_fingerprint": "fp-1", "activated_at_utc": at,
                        "journal_identity_version": 2})
    if extra:
        payload.update(extra)
    return jl.make_evt(kind=kind, id=evt_id, at=at, payload=payload)


def _ag_budget_evt(jl, *, vendor, account_key, evt_id, at, period=None,
                   drop_account=False):
    payload = {"vendor": vendor, "period_start_at": "2026-08-01T00:00:00Z",
               "period": period, "threshold": 90, "budget_usd": 50.0,
               "spent_usd": 46.0, "consumption_pct": 92.0,
               "crossed_at_utc": at, "alerted_at": at}
    if not drop_account:
        payload["account_key"] = account_key
    return jl.make_evt(kind="budget", id=evt_id, at=at, payload=payload)


def _ag_ingest(jr):
    for _ in range(5):
        if jr.run_stats_ingest(mode="authoritative").consumed == 0:
            return
    raise AssertionError("ingest did not drain")


def _ag_state(ns):
    """Everything F16 follows for each provider, id columns dropped."""
    conn = ns["open_db"]()
    try:
        out = {t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}"))
               for t in AG_TABLES}
        out["accounts"] = sorted(tuple(r) for r in conn.execute(
            "SELECT account_key, provider, label, label_source, "
            "first_seen_utc, last_seen_utc FROM accounts"))
        out["quota_threshold_events"] = sorted(tuple(r) for r in conn.execute(
            "SELECT source, account_key, disposition, alerted_at, "
            "suppressed_at FROM quota_threshold_events"))
        out["quota_alert_arming"] = sorted(tuple(r) for r in conn.execute(
            "SELECT source, account_key, rule_fingerprint, activated_at_utc "
            "FROM quota_alert_arming"))
        out["budget_milestones"] = sorted(tuple(r) for r in conn.execute(
            "SELECT vendor, account_key, period, threshold, alerted_at "
            "FROM budget_milestones"))
        return out
    finally:
        conn.close()


def _ag_diag(ns, kind):
    conn = ns["open_db"]()
    try:
        row = conn.execute(
            "SELECT count FROM antigravity_quota_fold_diagnostics "
            "WHERE kind = ?", (kind,)).fetchone()
        return 0 if row is None else row[0]
    finally:
        conn.close()


def _ag_next_sequence(ns):
    conn = ns["open_db"]()
    try:
        row = conn.execute(
            "SELECT next_sequence FROM journal_selector_state").fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def _ag_contradictions(jl, keys, *, captured, tag):
    """The five §6.5 exclusions, each a distinct physical record."""
    at = captured.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    stamp_mismatch = _ag_receipt_obs(jl, captured=captured, nonce=900 + tag,
                                     account="unattributed")
    no_account = _ag_quota_evt(
        jl, "quota_threshold_event", source="antigravity",
        account_key=keys["antigravity"], evt_id=f"qte-noacct-{tag}", at=at,
        drop_account=True)
    receipt = _ag_receipt_obs(jl, captured=captured, nonce=950 + tag)
    named_elsewhere = jl.make_obs(
        at=receipt["at"], src="antigravity-statusline", provider="codex",
        account=receipt["account"], payload=receipt["payload"])
    stamped_antigravity = _ag_quota_evt(
        jl, "quota_threshold_event", source="codex",
        account_key=keys["codex"], evt_id=f"qte-stamped-{tag}", at=at)
    stamped_antigravity["provider"] = "antigravity"
    disagreeing = _ag_quota_evt(
        jl, "quota_alert_arming", source="codex", account_key=keys["codex"],
        evt_id=f"qaa-disagree-{tag}", at=at, extra={"provider": "antigravity"})
    no_budget_account = _ag_budget_evt(
        jl, vendor="antigravity", account_key="*", evt_id=f"bm-noacct-{tag}",
        at=at, drop_account=True)
    return [stamp_mismatch, no_account, named_elsewhere, stamped_antigravity,
            disagreeing, no_budget_account]


def _conflicting_codex_measurement(tmp_path, monkeypatch, *, antigravity):
    """#973's held shape: a raw Codex reading (13 %) in the cache and a
    retained journal fact at the same natural key with a different
    measurement (14 %), reconciled, then a real `db rebuild` and the journal's
    quota recovery; optionally beside a journaled Antigravity population.
    Returns every Codex quota row the two stores hold afterwards."""
    ns, quota, jr, jl = _load(tmp_path, monkeypatch)
    _seed_quota(ns, root="root-a", observations=[(_iso(10), 7, 13.0)])
    _write_quota_config(ns, actual=(90,))
    jr.append_record(_codex_quota_obs(
        jl, source_root_key="root-a", source_path="/codex/root-a/rollout.jsonl",
        line_offset=7, captured_at_utc=_iso(10), used_percent=14.0))
    if antigravity:
        import test_antigravity_accounting as acc
        assert acc.plant_antigravity_population() > 0
    now = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, alert_eligible_root_keys={"root-a"}, now=now)
    _ag_ingest(jr)
    _rebuild(jr)
    jr.recover_quota_cache_from_journal(quiet=True)
    quota.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, alert_eligible_root_keys={"root-a"}, now=now)
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        held = {"snapshots": sorted(tuple(r) for r in cache.execute(
            "SELECT source, source_root_key, source_path, line_offset, "
            "captured_at_utc, logical_limit_key, used_percent, resets_at_utc "
            "FROM quota_window_snapshots"))}
        for table in ("quota_window_blocks", "quota_percent_milestones",
                      "quota_threshold_events", "quota_alert_arming"):
            # Row ids (an Antigravity row may take one first) and the
            # per-run projection generation token are incidental.
            columns = [c[1] for c in stats.execute(f"PRAGMA table_info({table})")
                       if c[1] not in ("id", "generation")]
            held[table] = sorted(tuple(r) for r in stats.execute(
                f"SELECT {', '.join(columns)} FROM {table} WHERE source = 'codex'"))
        planted = stats.execute(
            "SELECT COUNT(*) FROM antigravity_quota_frames").fetchone()[0]
    finally:
        cache.close()
        stats.close()
    return held, planted


def test_1145_conflicting_codex_measurement_is_unchanged_beside_antigravity(
    tmp_path, monkeypatch,
):
    """#1145 S2 §8 (#973 control). Detects an Antigravity population that
    changes which of two conflicting Codex measurements at one natural key
    survives a live fold, a real `db rebuild` and the journal's quota
    recovery, or that adds or drops any Codex quota row on either store.
    #973's held precedence itself is compared, not pinned."""
    alone, none_planted = _conflicting_codex_measurement(
        tmp_path / "alone", monkeypatch, antigravity=False)
    beside, planted = _conflicting_codex_measurement(
        tmp_path / "beside", monkeypatch, antigravity=True)
    # Positive preconditions: the conflict and the population both exist.
    assert none_planted == 0 and planted == 2
    assert alone["snapshots"] and alone["quota_window_blocks"]
    assert beside == alone


def test_antigravity_provider_survives_admission_bootstrap_and_rebuild(
    tmp_path, monkeypatch,
):
    """#1145 S2 §8 F16. Detects: an Antigravity receipt, account op, budget
    latch, arming row or terminal event that is dropped, relabelled or
    re-exported; a later same-key terminal event that replaces the first
    committed decision; through admission, both bootstrap export surfaces, live fold,
    a cold rebuild and a second rebuild, beside colliding Claude and Codex
    identities; a stamp disagreement that is admitted (under the no-cutover,
    historical and stamped admission modes); a cold rebuild from the first
    receipt alone that loses the registry row; a closed mixed segment that is
    certified Codex-only (and elided); and a Codex watermark that Antigravity
    input moves."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    import _cctally_core as core
    import _lib_account_protocol as P
    import _lib_segment_summary as S
    ns["open_cache_db"]().close()
    keys = _ag_keys()
    assert len(set(keys.values())) == 3, "one natural id, three providers"
    july_at = "2026-07-15T10:00:00.000Z"
    aug_at = "2026-08-03T10:00:00.000Z"

    # ── July (later closed): a mixed Codex quota / Antigravity segment ─────
    # Observations only: without the Antigravity receipt this segment would
    # be quota-only (no retained record) and so elidable.
    july = [
        _codex_quota_obs(jl, source_root_key="root-a",
                         source_path="/codex/root-a/r.jsonl", line_offset=10,
                         captured_at_utc=_iso(10)),
        _ag_receipt_obs(jl, captured=dt.datetime(2026, 7, 15, 10, tzinfo=UTC)),
    ]
    for rec in july:
        jr.append_record(rec, now_utc=FIXED)
    # ── August: events and ops of all three providers ─────────────────────
    ag_qte = _ag_quota_evt(jl, "quota_threshold_event", source="antigravity",
                           account_key=keys["antigravity"], evt_id="qte-ag-1",
                           at=aug_at, extra={"provider": "antigravity"})
    codex_qte = _ag_quota_evt(jl, "quota_threshold_event", source="codex",
                              account_key=keys["codex"], evt_id="qte-cx-1",
                              at=aug_at)
    # A later event under the same natural key (a lost race's or a replayed
    # claim): the first committed decision stands, live and after rebuilds.
    ag_qte_late = _ag_quota_evt(jl, "quota_threshold_event", source="antigravity",
                                account_key=keys["antigravity"], evt_id="qte-ag-2",
                                at=aug_at, disposition="suppressed_backfill",
                                extra={"provider": "antigravity"})
    ag_arm = _ag_quota_evt(jl, "quota_alert_arming", source="antigravity",
                           account_key=keys["antigravity"], evt_id="qaa-ag-1",
                           at=aug_at, extra={"provider": "antigravity"})
    codex_arm = _ag_quota_evt(jl, "quota_alert_arming", source="codex",
                              account_key=keys["codex"], evt_id="qaa-cx-1",
                              at=aug_at)
    budgets = [
        _ag_budget_evt(jl, vendor=v, account_key="*", evt_id=f"bm-{v}",
                       at=aug_at, period="calendar-month")
        for v in ("claude", "codex", "antigravity")]
    ag_label = jl.make_account_label(aug_at, keys["antigravity"], "AG",
                                     provider="antigravity")
    unattributed = _ag_receipt_obs(
        jl, captured=dt.datetime(2026, 8, 3, 10, tzinfo=UTC), email=None,
        nonce=2)
    august = [jl.make_account_observe(july_at, keys["claude"], "claude"),
              jl.make_account_observe(july_at, keys["codex"], "codex"),
              ag_qte, ag_qte_late, codex_qte, ag_arm, codex_arm, *budgets,
              ag_label, unattributed]
    for rec in august:
        jr.append_record(rec, now_utc=FIXED_AUG)

    # ── admission: the antigravity family, admitted by its current stamps ──
    for rec in (july[1], ag_qte, ag_qte_late, ag_arm, budgets[2], ag_label,
                unattributed):
        assert P.record_family(rec) == "antigravity", rec
    for rec in (july[0], codex_qte, codex_arm, budgets[1]):
        assert P.record_family(rec) == "codex", rec
    assert P.record_family(budgets[0]) == "claude-event"
    for rec in july + august:
        assert jr.antigravity_semantic_ok(rec), rec
        assert P.classify_admission(
            jl.prepare_record(rec), P.Coordinate("s", 0), None).admitted
    # Lineage: a quota event's provider is its payload source; the legacy
    # default (no source) stays Codex; the budget allow-list knows the vendor.
    assert jr.lineage_owner(ag_qte["payload"]) == (
        "antigravity", keys["antigravity"])
    assert jr.lineage_owner(codex_qte["payload"]) == ("codex", keys["codex"])
    legacy = {k: v for k, v in codex_qte["payload"].items()
              if k not in ("source", "account_key")}
    assert jr.lineage_owner(legacy) == ("codex", "unattributed")
    assert jr.lineage_owner(budgets[2]["payload"]) == ("antigravity", "*")

    # ── live fold ─────────────────────────────────────────────────────────
    _ag_ingest(jr)
    live = _ag_state(ns)
    assert len(live["antigravity_quota_frames"]) == 2
    assert len(live["antigravity_quota_readings"]) == 8
    registry = {r[0]: r[1:4] for r in live["accounts"]}
    assert registry[keys["claude"]][0] == "claude"
    assert registry[keys["codex"]][0] == "codex"
    assert registry[keys["antigravity"]] == ("antigravity", "AG", "user")
    assert "unattributed" not in registry
    assert live["quota_threshold_events"] == sorted([
        ("antigravity", keys["antigravity"], "alerted", aug_at, None),
        ("codex", keys["codex"], "alerted", aug_at, None)])
    assert [r[:2] for r in live["quota_alert_arming"]] == sorted([
        ("antigravity", keys["antigravity"]), ("codex", keys["codex"])])
    assert [r[:2] for r in live["budget_milestones"]] == sorted(
        (v, "*") for v in ("claude", "codex", "antigravity"))

    # ── Codex watermark beside Antigravity's applied coordinate ────────────
    def _codex_watermark():
        cache = ns["open_cache_db"]()
        try:
            seq = cache.execute(
                "SELECT value FROM cache_meta "
                "WHERE key='codex_physical_mutation_seq'").fetchone()
            rows = [tuple(r) for r in cache.execute(
                "SELECT * FROM quota_window_snapshots ORDER BY id")]
            return (None if seq is None else tuple(seq)), rows
        finally:
            cache.close()

    watermark = _codex_watermark()
    assert watermark[1], "positive Codex population"
    late = _ag_receipt_obs(jl, captured=dt.datetime(2026, 8, 3, 11, tzinfo=UTC),
                           nonce=3)
    before = jr.journal_safe_high_water()
    seg, end = jr.append_record(late, now_utc=FIXED_AUG)
    start = before[1] if before and before[0] == seg else 0
    _ag_ingest(jr)
    assert _codex_watermark() == watermark, "Antigravity moved Codex state"
    conn = ns["open_db"]()
    try:
        assert [tuple(r) for r in conn.execute(
            "SELECT journal_segment, journal_offset FROM antigravity_quota_frames "
            "WHERE receipt_id = ?", (late["payload"]["receipt_id"],)
        )] == [(seg, start)]
        assert end > start
    finally:
        conn.close()
    live = _ag_state(ns)

    # ── a cold rebuild, then a second rebuild ──────────────────────────────
    _rebuild(jr)
    assert _ag_state(ns) == live
    sidecar = S.read_sidecar(jr.segment_summary_sidecar_path())
    july_name = jl.segment_name(FIXED)
    assert sidecar is not None and july_name in sidecar
    assert not sidecar[july_name].quota_only, "a receipt segment is elidable"
    assert not sidecar[july_name].codex_quota_only, (
        "a mixed segment got the Codex-only certificate")
    _rebuild(jr)
    assert _ag_state(ns) == live

    # ── both bootstrap export surfaces select only their owned population ──
    stats = sqlite3.connect(str(core.DB_PATH))
    stats.row_factory = sqlite3.Row
    try:
        stats.execute(
            "INSERT INTO budget_milestones (vendor, period_start_at, period, "
            "threshold, budget_usd, spent_usd, consumption_pct, crossed_at_utc,"
            " alerted_at) VALUES ('claude','2026-07-01T00:00:00Z',NULL,90,1,1,"
            "100,'2026-07-02T00:00:00Z','2026-07-02T00:00:00Z')")
        stats.commit()
        exported = {}
        for spec in jr._CUTOVER_SPECS:
            if spec.table in ("budget_milestones", "quota_alert_arming",
                              "quota_threshold_events"):
                exported[spec.table] = [
                    rec for rec, _rowid in jr._export_stats_table(stats, spec)]
        planted = {
            t: stats.execute(
                f"SELECT COUNT(*) FROM {t} WHERE {c} = 'antigravity'"
            ).fetchone()[0]
            for t, c in (("budget_milestones", "vendor"),
                         ("quota_alert_arming", "source"),
                         ("quota_threshold_events", "source"))}
    finally:
        stats.close()
    assert all(planted.values()), planted
    assert sorted((r["payload"]["vendor"], str(r["payload"]["period"]))
                  for r in exported["budget_milestones"]) == sorted([
        ("claude", "calendar-month"), ("claude", "None"),
        ("codex", "calendar-month")])
    for table in ("quota_alert_arming", "quota_threshold_events"):
        assert [r["payload"]["source"] for r in exported[table]] == ["codex"]
    for records in exported.values():
        for rec in records:
            assert "account_key" not in rec["payload"], "owned rows stay stripped"
    cache = ns["open_cache_db"]()
    try:
        cache.execute("PRAGMA ignore_check_constraints = ON")
        cache.execute(
            "INSERT INTO quota_window_snapshots (source, source_root_key, "
            "source_path, line_offset, captured_at_utc, logical_limit_key, "
            "window_minutes, used_percent, resets_at_utc) VALUES "
            "('antigravity','profile-1','/agy',1,'2026-08-03T10:00:00Z',"
            "'gemini-weekly',10080,5,'2026-08-06T00:00:00Z')")
        cache.commit()
    finally:
        cache.close()
    quota_export = jr._export_quota_obs()
    assert quota_export, "positive Codex export"
    assert {(r["provider"], r["payload"]["source"]) for r in quota_export} == {
        ("codex", "codex")}
    assert len(quota_export) == len(watermark[1]), (
        "every owned Codex row is still exported")

    # ── a cold rebuild whose only Antigravity input is the first receipt ───
    cold = tmp_path / "cold"
    cold.mkdir()
    ns, _quota, jr, jl = _load(cold, monkeypatch)
    first = _ag_receipt_obs(jl, captured=dt.datetime(2026, 7, 15, 10, tzinfo=UTC))
    jr.append_record(first, now_utc=FIXED)
    _rebuild(jr)
    state = _ag_state(ns)
    assert len(state["antigravity_quota_frames"]) == 1
    assert [r[:2] for r in state["accounts"]] == [
        (keys["antigravity"], "antigravity")]

    # ── contradictory stamps under every admission mode ────────────────────
    modes = tmp_path / "modes"
    modes.mkdir()
    ns, _quota, jr, jl = _load(modes, monkeypatch)
    import _cctally_core as core
    import _lib_account_protocol as P
    keys = _ag_keys()
    valid = _ag_receipt_obs(jl, captured=dt.datetime(2026, 8, 3, 9, tzinfo=UTC),
                            nonce=7)
    phase_a = _ag_contradictions(
        jl, keys, captured=dt.datetime(2026, 8, 3, 9, 30, tzinfo=UTC), tag=1)
    for rec in [valid, *phase_a]:
        assert P.classify_admission(
            jl.prepare_record(rec), P.Coordinate("s", 0), None).admitted
        jr.append_record(rec, now_utc=FIXED_AUG)
    for rec in phase_a:
        assert not jr.antigravity_semantic_ok(rec), rec
    _ag_ingest(jr)
    assert _ag_diag(ns, "excluded_contradictory") == len(phase_a)
    state = _ag_state(ns)
    assert len(state["antigravity_quota_frames"]) == 1
    assert state["quota_threshold_events"] == []
    assert state["quota_alert_arming"] == []
    assert state["budget_milestones"] == []
    boundary = jr.ensure_account_bound_cutover(now_utc=FIXED_AUG)
    assert boundary is not None
    phase_b = _ag_contradictions(
        jl, keys, captured=dt.datetime(2026, 8, 3, 10, 30, tzinfo=UTC), tag=2)
    coords = [jr.append_record(rec, now_utc=FIXED_AUG) for rec in phase_b]
    _ag_ingest(jr)
    total = len(phase_a) + len(phase_b)
    assert _ag_diag(ns, "excluded_contradictory") == total
    reasons = set()
    for segment, offset in [(jl.segment_name(FIXED_AUG), 0),
                            (coords[-1][0], coords[-1][1] - 1)]:
        reasons.add(P.classify_admission(
            jl.prepare_record(phase_b[-1]), P.Coordinate(segment, offset),
            boundary).reason)
    assert reasons == {"historical", "stamped"}, reasons
    # The Codex-only exemption: an UNSTAMPED post-boundary record of a
    # Codex family, written raw (append_record would stamp it), is admitted
    # by its family alone and must still be excluded as contradictory.
    unstamped = _ag_quota_evt(
        jl, "quota_alert_arming", source="codex", account_key=keys["codex"],
        evt_id="qaa-unstamped-3", at="2026-08-03T11:00:00.000Z",
        extra={"provider": "antigravity"})
    for stamp in ("wpg", "wpr", "wpx"):
        unstamped.pop(stamp, None)
    tail_segment = coords[-1][0]
    tail_path = core.JOURNAL_DIR / tail_segment
    tail_offset = tail_path.stat().st_size
    assert P.classify_admission(
        unstamped, P.Coordinate(tail_segment, tail_offset), boundary).reason == (
        "codex-only")
    with open(tail_path, "ab") as handle:
        handle.write(jl.encode_line(unstamped))
    _ag_ingest(jr)
    total = len(phase_a) + len(phase_b) + 1
    assert _ag_diag(ns, "excluded_contradictory") == total
    live = _ag_state(ns)
    _rebuild(jr)
    assert _ag_diag(ns, "excluded_contradictory") == total, (
        "a rebuild must recount every occurrence from scratch")
    assert _ag_state(ns) == live
    decoded = sum(1 for _ in _journal_lines(jr, jl))
    assert _ag_next_sequence(ns) == decoded, (
        "an excluded record must keep its selector slot")

    # ── the real receiver and worker, killed after the first receipt ──────
    # The receiver publishes into the spool and wakes the worker, which
    # appends the receipt and is killed before it moves or folds it. A cold
    # rebuild from that journal alone must yield the frame and the registry
    # row; the next publication's worker re-appends the stranded receipt (an
    # exact duplicate the fold ignores) and folds both.
    _ag_real_receiver_and_worker(tmp_path / "real", monkeypatch)



AG_REAL_REG = "reg-f16"


def _ag_live_payload(fraction: float) -> bytes:
    """A status-line payload whose resets lie ahead of now."""
    now = dt.datetime.now(UTC)
    quota = {}
    for bucket, offset in AG_RESET_OFFSETS.items():
        quota[bucket] = {
            "remaining_fraction": fraction, "reset_in_seconds": offset,
            "reset_time": (now + dt.timedelta(seconds=offset)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")}
    return json.dumps({"email": AG_NATURAL, "plan_tier": "Pro", "version": "1.20.3",
                       "quota": quota}).encode("utf-8")


def _ag_real_receiver_and_worker(base, monkeypatch):
    import signal
    import subprocess
    import time
    base.mkdir()
    ns, _quota, jr, jl = _load(base, monkeypatch)
    import _cctally_core as core
    import _lib_accounts as A
    import _lib_antigravity_paths as AP
    bin_dir = Path(__file__).resolve().parents[1] / "bin"
    data = Path(core.APP_DIR)
    home = Path(os.environ["HOME"])
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    setup = data / "antigravity-setup"
    setup.mkdir(parents=True)
    (setup / "manifest.json").write_text(json.dumps({
        "state": "committed", "registration_id": AG_REAL_REG,
        "cli_root": AP.cli_root(home)}))
    barrier = base / "barrier"
    barrier.mkdir()
    monkeypatch.setenv("CCTALLY_TEST_AGQ_BARRIER", str(barrier))
    monkeypatch.delenv("ANTIGRAVITY_DATA_DIR", raising=False)

    def events():
        path = barrier / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line]

    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def receive(fraction):
        proc = subprocess.run(
            [sys.executable, str(bin_dir / "_lib_antigravity_statusline.py"),
             "--registration", AG_REAL_REG, "--data-dir", str(data)],
            input=_ag_live_payload(fraction), capture_output=True, timeout=30,
            env=dict(os.environ))
        assert proc.returncode == 0 and proc.stderr == b"", proc

    def receipt_lines():
        out = []
        for seg in sorted(Path(core.JOURNAL_DIR).glob("observations-*.jsonl")):
            for raw in seg.read_bytes().splitlines():
                if b"antigravity_quota_receipt" in raw:
                    out.append(json.loads(raw)["payload"]["receipt_id"])
        return out

    workers = set()
    try:
        (barrier / "hold.before_rename").write_text("")
        receive(0.9)
        deadline = time.monotonic() + 60
        while not list(barrier.glob("held.before_rename.*")):
            assert time.monotonic() < deadline, events()
            time.sleep(0.02)
        (held,) = barrier.glob("held.before_rename.*")
        first_worker = int(held.name.rsplit(".", 1)[1])
        workers.add(first_worker)
        os.kill(first_worker, signal.SIGKILL)
        while alive(first_worker):
            time.sleep(0.02)
        (first,) = receipt_lines()
        assert len(list((AP.state_dir(data) / "spool").glob("*.json"))) == 1

        # The cold rebuild from the journal the killed worker left.
        _rebuild(jr)
        state = _ag_state(ns)
        assert len(state["antigravity_quota_frames"]) == 1, "the first receipt folded"
        key = A.account_key("antigravity", AG_NATURAL)
        assert [r[:2] for r in state["accounts"]] == [(key, "antigravity")]

        # The next publication's worker finishes both receipts.
        receive(0.8)
        deadline = time.monotonic() + 90
        while True:
            workers |= {e["pid"] for e in events() if e["kind"] == "start"}
            done = {e["pid"] for e in events() if e["kind"] == "exit"}
            if len(workers) >= 2 and workers - {first_worker} <= done:
                break
            assert time.monotonic() < deadline, events()
            time.sleep(0.05)
        lines = receipt_lines()
        assert lines.count(first) == 2 and len(set(lines)) == 2, lines
        live = _ag_state(ns)
        assert len(live["antigravity_quota_frames"]) == 2
        assert AP.read_state(data).get("settled_through") is not None
        _rebuild(jr)
        assert _ag_state(ns) == live
    finally:
        for pid in workers | {e["pid"] for e in events() if e["kind"] == "start"}:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)
        for proc in list(AP._SPAWNED):
            proc.poll()

AG_PREVIOUS_EPOCH = 1024
AG_INDEXES = ("idx_antigravity_quota_frames_identity",
              "idx_antigravity_quota_frames_coordinate",
              "idx_antigravity_quota_readings_reset",
              "idx_antigravity_quota_readings_latest",
              "idx_antigravity_quota_intervals_end")


def test_antigravity_epoch_1025_upgrade_objects(tmp_path, monkeypatch):
    """#1145 S2 §6.6, §11.3. Detects: an installed 1024 index that the new
    binary keeps serving (no rebuild, so the three Antigravity tables are
    missing and every receipt already journaled stays unfolded), an upgrade
    rebuild that omits a table or index or loses journaled receipts, a cursor
    that does not reach the journal's end, and Antigravity rows that advance
    Claude's content revision on the upgraded store. Fails while both the
    constant and its pin stay at 1024. Amendment A1: the derived pair and
    interval tables, the frame coordinate index and the partial reading
    indexes are rebuilt with the epoch and their rows match the journal."""
    ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    import _cctally_core as core
    import _cctally_store as store
    import _lib_stats_content_revision as k
    assert core.STATS_INDEX_EPOCH > AG_PREVIOUS_EPOCH
    keys = _ag_keys()
    receipts = [
        _ag_receipt_obs(jl, captured=dt.datetime(2026, 8, 3, 9 + i, tzinfo=UTC),
                        nonce=40 + i)
        for i in range(2)]
    for rec in [jl.make_account_observe("2026-08-03T08:00:00.000Z",
                                        keys["claude"], "claude"),
                *receipts,
                _ag_budget_evt(jl, vendor="antigravity", account_key="*",
                               evt_id="bm-up", at="2026-08-03T10:00:00.000Z",
                               period="calendar-month")]:
        jr.append_record(rec, now_utc=FIXED_AUG)
    _ag_ingest(jr)
    expected = _ag_state(ns)
    assert len(expected["antigravity_quota_frames"]) == 2
    assert len(expected["antigravity_quota_readings"]) == 8
    assert len(expected["antigravity_quota_pairs"]) == 1
    assert expected["antigravity_quota_intervals"]
    # The 1024 store: the same index without the epoch's objects.
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        for table in AG_TABLES:
            conn.execute(f"DROP TABLE {table}")
        conn.execute(f"PRAGMA user_version = {AG_PREVIOUS_EPOCH}")
        conn.commit()
    finally:
        conn.close()
    conn = store.resolve_stats_epoch_mismatch()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == (
            core.STATS_INDEX_EPOCH)
        names = {r[0]: r[1] for r in conn.execute(
            "SELECT name, type FROM sqlite_master")}
        cursor = jr._read_cursor(conn)
    finally:
        conn.close()
    for table in AG_TABLES:
        assert names.get(table) == "table", table
    for index in AG_INDEXES:
        assert names.get(index) == "index", index
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        partial = {r[0]: r[1] for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE name IN (?, ?)",
            ("idx_antigravity_quota_readings_reset",
             "idx_antigravity_quota_readings_latest"))}
    finally:
        conn.close()
    assert all("WHERE state = 'usable'" in sql for sql in partial.values()), partial
    assert set(AG_TABLES) <= jr._REBUILD_REQUIRED_TABLES
    assert set(AG_INDEXES) <= jr._REBUILD_REQUIRED_INDEXES
    assert not set(AG_TABLES) & set(k.TRACKED_TABLES)
    assert _ag_state(ns) == expected
    assert cursor == tuple(jr.journal_safe_high_water())
    # Trigger semantics on the upgraded store: an Antigravity fold row does
    # not move Claude's content revision.
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        before = conn.execute(
            "SELECT seq FROM stats_content_revision").fetchone()
        conn.execute("DELETE FROM antigravity_quota_readings")
        conn.execute("UPDATE antigravity_quota_frames SET plan = 'ultra'")
        conn.execute("DELETE FROM antigravity_quota_intervals")
        conn.execute("UPDATE antigravity_quota_pairs SET last_captured_at_utc = "
                     "'2026-08-04T00:00:00.000Z'")
        conn.commit()
        assert conn.execute(
            "SELECT seq FROM stats_content_revision").fetchone() == before
    finally:
        conn.close()


# ==========================================================================
# #973 C7: the `codex_quota_occurrence` record
# ==========================================================================

def _quota_occurrence(jl, *, occurrence="evidence", predecessor=None,
                      used_percent=13.0, fingerprint="fp-1"):
    quota = dict(_quota_obs_at(jl, 180)["payload"], used_percent=used_percent)
    return jl.make_codex_quota_occurrence(
        occurrence=occurrence, domain='["root-a","/codex/root-a/r.jsonl"]',
        quota=quota, account=None, predecessor=predecessor,
        certificate={"complete": True, "unique": True, "reason": None,
                     "fingerprint": fingerprint})


def test_973_quota_occurrence_record_dedupes_on_content_across_index_rebuild(
        tmp_path, monkeypatch):
    """Detects (stored data): an occurrence record that every re-read of the
    same rollout bytes appends again, so the journal grows without bound and
    replay places duplicate evidence; and an index rebuild that forgets the
    occurrence keys, so the next process re-appends them all.

    Content identity excludes ingestion detail (the certificate fingerprint),
    so a re-read emits nothing; a genuinely different correction (another
    predecessor) is a new record. The decoded record is the occurrence it
    was built from, and an unknown version is refused by name (C7)."""
    _ns, _quota, jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    first = _quota_occurrence(jl)
    assert jr.append_record(first, now_utc=FIXED, dedupe_codex_quota=True)
    assert jr.append_record(
        _quota_occurrence(jl, fingerprint="fp-2"), now_utc=FIXED,
        dedupe_codex_quota=True) is None, "a re-read must append nothing"

    keys_path, _meta = _quota_index_paths()
    _remove_index(keys_path)
    _forget_quota_index(jr)
    assert jr.append_record(
        _quota_occurrence(jl), now_utc=FIXED, dedupe_codex_quota=True) is None, (
        "the rebuilt index must carry the occurrence's content key")

    transition = _quota_occurrence(
        jl, occurrence="transition",
        predecessor={"class_digest": "c" * 64, "record_id": first["id"]})
    assert jr.append_record(transition, now_utc=FIXED, dedupe_codex_quota=True)

    lines = [rec for rec in _journal_lines(jr, jl)
             if store.is_occurrence_record(rec)]
    assert [rec["payload"]["occurrence"] for rec in lines] == [
        "evidence", "transition"]
    occ, reason = store.occurrence_from_record(lines[1], ("seg", 0))
    assert reason is None
    assert (occ.kind, occ.key, occ.predecessor.record_id) == (
        "transition", (180, "limit-primary"), first["id"])
    assert occ.cls.used_percent == 13.0

    future = json.loads(json.dumps(lines[0]))
    future["payload"]["version"] = 99
    assert store.occurrence_from_record(future, None) == (
        None, store.UNSUPPORTED_QUOTA_RECORD)
    rederive = importlib.import_module("_lib_rederive")
    assert rederive._OP_CLASSIFICATIONS[jl.QUOTA_OCCURRENCE_KIND].mode == (
        "retained"), "the rederive planner must leave the record retained"


def test_1228_syncs_one_pair_for_new_readings_and_nothing_for_retries(
    tmp_path, monkeypatch,
):
    """An ordinary walk unit must not pay two durable writes per reading."""
    _, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
    jr.ensure_quota_index(budgeted=False)
    keys, _ = _quota_index_paths()
    segment = keys.parent / jl.segment_name(FIXED)
    events = []
    write, sync = os.write, os.fsync

    def track(op, fd):
        for path in (segment, keys):
            if path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
                events.append((op, path.name))

    def writing(fd, data):
        track("write", fd)
        return write(fd, data)

    def syncing(fd):
        track("sync", fd)
        return sync(fd)

    monkeypatch.setattr(os, "write", writing)
    monkeypatch.setattr(os, "fsync", syncing)
    own = {}
    rows = [_quota_row(i) for i in (20, 10, 10, 30)]
    first = cache._append_codex_quota_obs(rows, own=own)
    assert first == cache._append_codex_quota_obs(rows, own=own)
    _forget_quota_index(jr)
    assert [item[0] for item in cache._append_codex_quota_obs(rows)] == [
        "dedupe"] * len(rows)
    assert events == [("write", segment.name), ("sync", segment.name),
                      ("write", keys.name), ("sync", keys.name)], events
    assert [r["payload"]["line_offset"] for r in _journal_lines(jr, jl)] == [
        20, 10, 30]


@pytest.mark.parametrize("interrupt", [
    "segment-write", "segment-sync", "keys-write", "keys-sync",
    "precommit", "committed",
])
def test_1228_walk_restarts_at_each_durable_boundary(
    tmp_path, monkeypatch, interrupt,
):
    """No cursor or cache row can outrun a sync failure or a lost commit."""
    ns, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    (rollout,) = _codex_home_with_rollouts(tmp_path, monkeypatch, "rollout-s1.jsonl")
    ns["open_db"]().close()
    conn = ns["open_cache_db"]()
    jr.ensure_quota_index(budgeted=False)
    keys, _ = _quota_index_paths()
    seen = []

    def point(event):
        seen.append(event)
        if event == interrupt:
            raise OSError("interrupted " + event)

    # A file-account decision can precede the quota unit in the same segment.
    write, sync = os.write, os.fsync

    def is_keys(fd):
        return os.path.samestat(os.fstat(fd), keys.stat())

    def writing(fd, data):
        if is_keys(fd):
            point("keys-write")
        elif b"quota_window_snapshot" in bytes(data):
            point("segment-write")
        return write(fd, data)

    def syncing(fd):
        sync(fd)
        if is_keys(fd):
            point("keys-sync")
        elif seen == ["segment-write"]:
            point("segment-sync")

    if interrupt == "precommit":
        # A Python exception runs W8 finalization, which commits completed
        # steps. A real process exit must lose the still-open transaction.
        import subprocess
        from test_901_sync_transactions import _CACHE_CRASH_CHILD, TESTS_DIR, BIN_DIR
        conn.close()
        child = subprocess.run(
            [sys.executable, "-c", _CACHE_CRASH_CHILD, str(TESTS_DIR),
             str(BIN_DIR), str(tmp_path), os.environ["CODEX_HOME"]],
            capture_output=True, text=True, timeout=60)
        assert child.returncode == 19, child.stderr[-2000:]
        assert len(_journal_quota_multiplicity(jr, jl)) > 1
    else:
        try:
            with monkeypatch.context() as patch:
                patch.setattr(os, "write", writing)
                patch.setattr(os, "fsync", syncing)
                patch.setattr(cache, "_CODEX_BATCH_PRECOMMIT_HOOK",
                              lambda: point("precommit"))
                with pytest.raises(OSError, match="interrupted " + interrupt):
                    ns["sync_codex_cache"](
                        conn, quota_reconcile="defer",
                        _on_file_committed=lambda _path: point("committed"))
        finally:
            conn.close()
        order = ["segment-write", "segment-sync", "keys-write", "keys-sync",
                 "precommit", "committed"]
        assert seen == order[:order.index(interrupt) + 1]
    committed = interrupt == "committed"
    assert (_file_offsets(ns, [rollout])[rollout.name] > 0) == committed
    assert bool(_quota_rows(ns)) == committed
    ns, _, jr, jl = _load(tmp_path, monkeypatch)
    for _ in range(2):
        conn = ns["open_cache_db"]()
        try:
            ns["sync_codex_cache"](conn)
            counted = conn.execute(
                "SELECT line_offset, logical_limit_key, captured_at_utc, used_percent "
                "FROM quota_window_snapshots WHERE source_path=?", (str(rollout),)
            ).fetchall()
        finally:
            conn.close()
        assert _file_offsets(ns, [rollout])[rollout.name] == rollout.stat().st_size
        retained = [r["payload"] for r in _journal_lines(jr, jl)
                    if jr._is_codex_quota_obs(r)]
        assert len(counted) > 1
        assert sorted(counted) == sorted(
            (r["line_offset"], r["logical_limit_key"], r["captured_at_utc"],
             r["used_percent"]) for r in retained)
        assert set(_journal_quota_multiplicity(jr, jl).values()) == {1}


@pytest.mark.parametrize("interruption", [
    "segment", "whole-key", "torn-key", "torn-segment",
])
def test_1228_loaded_peer_recovers_a_prefix_across_rollover(
    tmp_path, monkeypatch, interruption,
):
    """An already loaded view must check both files, including torn growth."""
    _, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
    cache._append_codex_quota_obs([_quota_row(1)])
    keys, _ = _quota_index_paths()
    # Simulate another process dying after retaining two complete new lines.
    obs = [_quota_obs_at(jl, i) for i in (2, 3)]
    for record in obs:
        jr.append_record(record, now_utc=FIXED)
    if interruption == "torn-segment":
        with (keys.parent / jl.segment_name(AUGUST)).open("ab") as stream:
            stream.write(b'{"t":"obs"')
    if interruption in ("whole-key", "torn-key"):
        with keys.open("ab") as stream:
            stream.write((jr._codex_quota_natural_key(obs[0]) + "\n").encode())
            if interruption == "torn-key":
                stream.write(b"o:1")
    monkeypatch.setattr(jr, "_utc_now", lambda: AUGUST)
    rows = [_quota_row(i) for i in (2, 3, 4)]
    if interruption == "torn-key":
        with pytest.raises(jr.QuotaIndexUnavailable):
            cache._append_codex_quota_obs(rows, quota_index_policy="budgeted")
        assert jr.rebuild_quota_index() == "published"
    result = cache._append_codex_quota_obs(rows)
    assert [r[0] for r in result] == ["dedupe", "dedupe", "obs"]
    assert result[-1][2] == (jl.segment_name(AUGUST), 0)
    _forget_quota_index(jr)
    cache._append_codex_quota_obs(rows)
    assert list(_journal_quota_multiplicity(jr, jl).values()) == [1] * 4


def test_1228_large_suffix_defers_then_rebuilds(tmp_path, monkeypatch):
    """The worker must repair an apparently valid index beyond the scan cap."""
    _, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
    cache._append_codex_quota_obs([_quota_row(1)])
    jr.append_record(_quota_obs_at(jl, 2), now_utc=FIXED)
    monkeypatch.setattr(jr, "_QUOTA_BATCH_BYTES", 100)
    with pytest.raises(jr.QuotaIndexUnavailable):
        cache._append_codex_quota_obs([_quota_row(2)], quota_index_policy="producer_locked")
    assert jr.rebuild_quota_index() == "published"
    assert cache._append_codex_quota_obs([_quota_row(2)])[0][0] == "dedupe"
    assert list(_journal_quota_multiplicity(jr, jl).values()) == [1, 1]


def test_1228_matches_per_reading_bytes_coordinates_and_replay(tmp_path, monkeypatch):
    """Batching preserves stamps, order and exact offsets across buffer flushes."""
    def capture(directory, batch):
        ns, _, jr, jl = _load(directory, monkeypatch)
        cache = importlib.import_module("_cctally_cache")
        ns["open_cache_db"]().close()
        monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
        rows = [_quota_row(i) for i in (3, 1, 2)]
        rows = [row[:4] + (_iso(10, row[3]),) + row[5:16] +
                ("acct-1", None) for row in rows]
        if batch:
            monkeypatch.setattr(jr, "_QUOTA_BATCH_BYTES", 850)
        else:
            def single(records, *, quota_index_policy):
                return [jr.append_record(r, now_utc=FIXED, dedupe_codex_quota=True)
                        for r in records]
            monkeypatch.setattr(jr, "append_codex_quota_batch", single)
        outcomes = cache._append_codex_quota_obs(rows)
        keys, _ = _quota_index_paths()
        data = (keys.parent / jl.segment_name(FIXED)).read_bytes()
        assert jr.recover_quota_cache_from_journal()["status"] == "recovered"
        conn = ns["open_cache_db"]()
        try:
            replay = conn.execute(
                "SELECT * FROM quota_window_snapshots ORDER BY id").fetchall()
        finally:
            conn.close()
        assert len(replay) == len(rows)
        return data, outcomes, replay

    assert capture(tmp_path / "single", False) == capture(tmp_path / "batch", True)


@pytest.mark.parametrize("damage", ["footer", "key", "segment"])
def test_1228_uncertain_coverage_never_suppresses_a_new_reading(
    tmp_path, monkeypatch, damage,
):
    """A false progress claim must defer and the worker must actually repair it."""
    _, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
    cache._append_codex_quota_obs([_quota_row(1)])
    keys, _ = _quota_index_paths()
    if damage == "footer":
        with keys.open("r+b") as stream:
            stream.seek(-2, os.SEEK_END)
            stream.write(b"x")
    elif damage == "key":
        with keys.open("ab") as stream:
            stream.write(b"broken-01234567890\n")
    else:
        segment = keys.parent / jl.segment_name(FIXED)
        copy = segment.with_name("other")
        shutil.copyfile(segment, copy)
        os.replace(copy, segment)
    with pytest.raises(jr.QuotaIndexUnavailable):
        cache._append_codex_quota_obs([_quota_row(2)], quota_index_policy="budgeted")
    assert jr.rebuild_quota_index() == "published"
    cache._append_codex_quota_obs([_quota_row(1), _quota_row(2)])
    assert list(_journal_quota_multiplicity(jr, jl).values()) == [1, 1]


@pytest.mark.parametrize("damage", ["orphan", "nonhex"])
def test_1228_review_unproven_index_growth_cannot_suppress_a_reading(
    tmp_path, monkeypatch, damage,
):
    """A complete key alone proves neither presence nor durable coverage."""
    _, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
    cache._append_codex_quota_obs([_quota_row(1)])
    keys, _ = _quota_index_paths()
    key = jr._codex_quota_natural_key(_quota_obs_at(jl, 2))
    with keys.open("ab") as stream:
        stream.write(((key if damage == "orphan" else "o:" + "g" * 16)
                      + "\n").encode())
    with pytest.raises(jr.QuotaIndexUnavailable):
        cache._append_codex_quota_obs([_quota_row(2)], quota_index_policy="budgeted")
    assert jr.rebuild_quota_index() == "published"
    assert cache._append_codex_quota_obs([_quota_row(2)])[0][0] == "obs"
    assert list(_journal_quota_multiplicity(jr, jl).values()) == [1, 1]


@pytest.mark.parametrize("reader", ["ingest", "planned", "recovery", "history"])
def test_1228_review_replay_must_sync_an_unproven_segment(
    tmp_path, monkeypatch, reader,
):
    """Readable lines after an unsuccessful sync cannot be published."""
    ns, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    ns["open_cache_db"]().close()
    monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
    jr.ensure_quota_index(budgeted=False)
    keys, _ = _quota_index_paths()
    seg = keys.parent / jl.segment_name(FIXED)
    sync = os.fsync
    denied = []

    def fail(fd):
        if seg.exists() and os.path.samestat(os.fstat(fd), seg.stat()):
            denied.append(1)
            raise OSError("sync denied")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail)
    row = _quota_row(1)
    with pytest.raises(OSError, match="sync denied"):
        cache._append_codex_quota_obs([row])
    if reader == "recovery":
        assert not jr.recover_quota_cache_from_journal()["complete"]
    elif reader == "history":
        with pytest.raises(OSError, match="sync denied"):
            jr._codex_journal_history_evidence([row[2]], capture=True)
    else:
        token = jr.CODEX_APPLIER_PLANNED.set(reader == "planned")
        try:
            decoded = [(jl.decode_line(raw), name, off)
                       for name, off, raw in jr._read_range(None, jr.journal_high_water())]
            assert jr._cache_applier(decoded) == 0
        finally:
            jr.CODEX_APPLIER_PLANNED.reset(token)
    assert len(denied) == 2 and not _quota_rows(ns)
    monkeypatch.setattr(os, "fsync", sync)
    assert cache._append_codex_quota_obs([row])[0][0] == "dedupe"
    monkeypatch.setattr(os, "fsync", fail)
    assert jr.recover_quota_cache_from_journal()["complete"]
    assert len(denied) == 2 and len(_quota_rows(ns)) == 1


@pytest.mark.parametrize("reader", ["loaded", "fresh"])
def test_1244_quota_retry_checks_bytes_behind_the_old_keys(
        tmp_path, monkeypatch, reader):
    """A same-inode, same-length replacement must not elide a lost reading.
    A budgeted writer cannot scan the full history to repair its key set."""
    _, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(jr, "_utc_now", lambda: FIXED)
    a = _quota_row(110)
    cache._append_codex_quota_obs([a])
    keys, meta = _quota_index_paths()
    saved = (keys.read_bytes(), meta.read_bytes())
    segment = keys.parent / jl.segment_name(FIXED)
    old = segment.stat()
    record, = _journal_lines(jr, jl)
    replacement = jl.make_obs(
        at=record["at"], src=record["src"], provider="codex",
        payload=dict(record["payload"], line_offset=220))
    os.truncate(segment, 0)
    jr.append_record(replacement)
    assert os.path.samestat(old, segment.stat()) and old.st_size == segment.stat().st_size
    assert (keys.read_bytes(), meta.read_bytes()) == saved
    if reader == "fresh":
        _forget_quota_index(jr)
    with pytest.raises(jr.QuotaIndexUnavailable):
        cache._append_codex_quota_obs([a], quota_index_policy="budgeted")
    assert _journal_lines(jr, jl) == [replacement]
    assert jr.rebuild_quota_index() == "published"
    assert cache._append_codex_quota_obs([a])[0][0] == "obs"
    assert cache._append_codex_quota_obs([a])[0][0] == "dedupe"
    assert _journal_lines(jr, jl) == [replacement, record]


def _request_quota_tail_worker(monkeypatch):
    """Capture the real dispatch after ingest has released both stats locks."""
    import _cctally_core as core
    import _cctally_db as db
    import _cctally_journal as jr
    import _cctally_store as store

    launches = []

    def capture(command, launch_id):
        for path in (core.STATS_LOCK_MAINTENANCE_PATH, core.JOURNAL_INGEST_LOCK_PATH):
            with open(path, "ab") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        launches.append((command, launch_id))
        return os.getpid()

    monkeypatch.setattr(store, "_spawn_rebuild_worker", capture)
    with pytest.raises(db.StatsRebuildDeferred) as deferred:
        jr.run_stats_ingest(mode="authoritative")
    assert deferred.value.outcome == "spawned"
    assert not isinstance(deferred.value, (db.StatsHealDeferred,
                                           db.StatsEpochRebuildDeferred))
    assert store.journal_tail_recovery_pending()
    (launch,) = launches
    return launch


def _run_quota_tail_worker(app, monkeypatch, launch):
    """Run the captured CLI entry and require durable settlement as well as exit 0."""
    import _cctally_store as store

    command, launch_id = launch
    assert command == store.STATS_EPOCH_REBUILD_COMMAND
    monkeypatch.setenv(store.REBUILD_LAUNCH_ENV, launch_id)
    args = app.build_parser().parse_args([command])
    assert args.func(args) == 0
    assert not store.journal_tail_recovery_pending()


@pytest.mark.parametrize("evidence", [
    "none", "cached", "unfinished", "unsupported", "upgrade", "regenerated",
    "upgrade-with-progress"])
def test_1244_inactive_quota_placement_requires_an_empty_population(
        tmp_path, monkeypatch, evidence):
    """A downgrade can trim migration 062 before stats replay. Only an
    empty quota population can retire stale coverage without placement."""
    ns, quota, jr, jl = _load(tmp_path, monkeypatch)
    import _cctally_cache as cache
    import _cctally_core as core
    import _cctally_db as db

    if evidence == "upgrade":
        ns["open_db"]().close()
    ns["open_cache_db"]().close()
    jr.append_record(_ag_receipt_obs(jl, captured=FIXED_AUG))
    raw = jr.QuotaLineSource()
    if evidence == "cached":
        _seed_quota(ns, root="root-a", observations=[(_iso(9), 110, 17.0)])
    elif evidence == "unsupported":
        future = _quota_occurrence(jl)
        future["payload"]["version"] = 99
        name, offset = jr.journal_safe_high_water()
        end = _append_raw(jr, jl.encode_line(future))
        raw.append(name, offset, end - offset - 1)
    hw = jr.journal_safe_high_water()
    _prime_coverage(ns, jr, hw)
    conn = sqlite3.connect(core.CACHE_DB_PATH)
    try:
        if evidence in ("upgrade", "upgrade-with-progress"):
            # The first re-upgrade opened the cache during 5h backfill,
            # after the quota leg. A second downgrade trimmed its stamp.
            db._062_codex_quota_occurrences(conn)
            marker, = conn.execute(
                "SELECT value FROM cache_meta WHERE key = ?",
                (cache.CODEX_QUOTA_OBLIGATION_KEY,)).fetchone()
            assert json.loads(marker)["reason"] == "upgrade"
        conn.execute("DELETE FROM schema_migrations WHERE name = ?",
                     (db.CODEX_QUOTA_OCCURRENCES_MIGRATION,))
        conn.execute("PRAGMA user_version=61")
        if evidence == "unfinished":
            cache.arm_codex_quota_obligation(conn, "journalTailRecovery")
        elif evidence == "regenerated":
            cache.arm_codex_quota_obligation(conn, "upgrade", regenerate=True)
        elif evidence == "upgrade-with-progress":
            conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, '{}')",
                         (jr._INDEXING_PROGRESS_KEY,))
        conn.commit()
        assert not cache.codex_quota_placement_active(conn)
        prior = cache.load_codex_journal_coverage_certificate(conn)
        assert prior is not None
        token = jr._TAIL_RECOVERY.set((hw, jr._tail_witness(hw, None)))
        try:
            if evidence in ("none", "upgrade"):
                jr._reconcile_tail_quota(raw, None, hw, None, {}, {})
                assert cache.load_codex_journal_coverage_certificate(conn) is None
                if evidence == "upgrade":
                    coverage = {}
                    jr._rebuild_quota_cache_leg_raw(
                        raw, [], None, high_water=hw, coverage=coverage)
                    assert coverage["status"] == "skipped"
                    assert cache.load_codex_journal_coverage_certificate(conn) is None
                    assert conn.execute(
                        "SELECT value FROM cache_meta WHERE key = ?",
                        (cache.CODEX_QUOTA_OBLIGATION_KEY,)).fetchone() == (marker,)
                    stats = sqlite3.connect(core.DB_PATH)
                    try:
                        assert jr._write_quota_projection_state(
                            stats, coverage=coverage, high_water=hw,
                            obligation_held=jr._cache_owes_quota_recovery())
                        with pytest.raises(quota.QuotaProjectionIncomplete):
                            quota.assert_projection_readable(stats)
                    finally:
                        stats.close()
            else:
                with pytest.raises(jr.JournalError):
                    jr._reconcile_tail_quota(raw, None, hw, None, {}, {})
                assert cache.load_codex_journal_coverage_certificate(conn) == prior
        finally:
            jr._TAIL_RECOVERY.reset(token)
        assert not cache.codex_quota_placement_active(conn)
        assert conn.execute(
            "SELECT line_offset, used_percent FROM quota_window_snapshots "
            "WHERE source = 'codex'").fetchall() == (
                [(110, 17.0)] if evidence == "cached" else [])
    finally:
        conn.close()


def test_1244_tail_recovery_reconciles_only_lost_quota_evidence(
        tmp_path, monkeypatch):
    """Recovery must remove A, materialize B and keep independent C. A
    retained occurrence moved before B must acquire its new coordinate,
    even when the old key file, cache certificate and fold cursor survive."""

    monkeypatch.delenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER")
    ns, _, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    store = importlib.import_module("_lib_codex_quota_store")
    app = sys.modules["cctally"]
    app.open_db().close()
    jr.ensure_account_bound_cutover()
    jr.run_stats_ingest(mode="authoritative")
    conn = app.open_cache_db()
    try:
        domains = store.DomainResolver(conn)
        c = store.occurrence_from_row(_quota_row(330), kind="cacheOnly", domains=domains)
        conn.execute("BEGIN IMMEDIATE")
        store.apply_occurrences(conn, [c], decisions=None)
        conn.commit()
    finally:
        conn.close()
    # Unexplained cache history also survives, even without an occurrence.
    _seed_quota(ns, root="root-other", observations=[(_iso(9), 440, 17.0)])
    a, b = (_quota_obs_at(jl, n) for n in (110, 220))
    retained = _quota_occurrence(jl)
    assert jr.append_record(a, dedupe_codex_quota=True)
    assert jr.append_record(retained, dedupe_codex_quota=True)
    end = jr.journal_high_water()
    path = _quota_index_paths()[0].parent / end[0]
    kept = end[1] - len(jl.encode_line(a)) - len(jl.encode_line(retained))
    assert path.read_bytes()[kept:] == jl.encode_line(a) + jl.encode_line(retained)
    jr.run_stats_ingest(mode="authoritative")
    assert jr.recover_quota_cache_from_journal()["complete"]
    certificate = _coverage(ns)
    assert certificate["coveredHighWater"] == list(end)
    assert _quota_rows(ns) == [
        ("root-a", 110, 10.0), ("root-a", 180, 13.0),
        ("root-a", 330, 42.0), ("root-other", 440, 17.0)]
    keys = [p.read_bytes() for p in _quota_index_paths()]
    os.truncate(path, kept)
    jr.append_records([retained, b])
    assert jr.journal_high_water() == end
    assert [p.read_bytes() for p in _quota_index_paths()] == keys
    assert _coverage(ns) == certificate

    launch = _request_quota_tail_worker(monkeypatch)
    assert _quota_rows(ns)[0] == ("root-a", 110, 10.0)  # no partial cache apply
    _run_quota_tail_worker(app, monkeypatch, launch)
    expected = [
        ("root-a", 180, 13.0), ("root-a", 220, 10.0),
        ("root-a", 330, 42.0), ("root-other", 440, 17.0)]
    assert _quota_rows(ns) == expected
    conn = app.open_cache_db()
    try:
        held = [row["occurrence"] for row in store.read_occurrences(conn)]
        assert sorted((o.kind, o.key[0], o.coordinate) for o in held
                      if o.identity[0] == "root-a") == [
            ("cacheOnly", 330, None), ("evidence", 180, (end[0], kept)),
            ("obs", 220, (end[0], kept + len(jl.encode_line(retained))))]
        assert cache.load_codex_quota_fold_frontier(conn) == end
        assert not cache.load_codex_recovery_progress(conn)
    finally:
        conn.close()
    assert _coverage(ns)["coveredHighWater"] == list(end)
    jr.run_stats_ingest(mode="authoritative")
    assert _quota_rows(ns) == expected
    # Only a real new append can return A to the fold.
    _forget_quota_index(jr)
    assert jr.append_record(a, dedupe_codex_quota=True)
    jr.run_stats_ingest(mode="authoritative")
    assert _quota_rows(ns) == [("root-a", 110, 10.0), *expected]


def _walk_quota_1244(offset):
    """Use the two sides of a walk, including its unstamped live payload."""
    import _cctally_cache as cache
    import _cctally_core as core
    import _cctally_journal as jr
    import _lib_cache_writer_lock as locks
    import _lib_codex_quota_store as store

    row = _quota_row(offset)
    jr.ensure_quota_index(budgeted=False)
    held = locks.acquire_cache_writer_flocks(
        core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH, timeout=0)
    assert held is not None
    try:
        conn = sqlite3.connect(core.CACHE_DB_PATH)
        try:
            outcomes = cache._append_codex_quota_obs(
                [row], quota_index_policy="producer_locked")
            assert outcomes[0][0] == "obs"
            conn.execute("BEGIN IMMEDIATE")
            assert cache._place_walk_quota_rows(conn, [row], outcomes, None)
            cache._bump_codex_physical_mutation_seq(conn)
            conn.commit()
            live, = (item["occurrence"] for item in store.read_occurrences(conn)
                     if item["occurrence"].key[0] == offset)
            assert live.coordinate == outcomes[0][2] and "account" not in live.payload
            return live
        finally:
            conn.close()
    finally:
        locks.release_cache_writer_flocks(held)


def _replaced_quota_1244(tmp_path, monkeypatch, *, count=1, walk=False,
                         alias_collision=False):
    monkeypatch.delenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER")
    ns, _, jr, jl = _load(tmp_path, monkeypatch)
    app = sys.modules["cctally"]
    app.open_db().close()
    app.open_cache_db().close()
    jr.ensure_account_bound_cutover()
    jr.run_stats_ingest(mode="authoritative")
    live = _walk_quota_1244(80) if walk else None
    name, kept = jr.journal_safe_high_water()
    if alias_collision:
        # A and B are the same reading at two keys. C is distinct evidence
        # at B's key, so A and C own the two physical rows before any loss.
        a, b = (_codex_quota_obs(
            jl, source_root_key="root-a", source_path="/codex/root-a/r.jsonl",
            line_offset=offset, captured_at_utc=_iso(10)) for offset in (100, 180))
        jr.append_records([a, b, _quota_occurrence(jl)])
        offsets = [100, 180]
    else:
        offsets = list(range(100, 100 + count))
        jr.append_records([_quota_obs_at(jl, offset) for offset in offsets])
    jr.run_stats_ingest(mode="authoritative")
    assert jr.recover_quota_cache_from_journal()["complete"]
    assert [r[1] for r in _quota_rows(ns)] == ([80] if walk else []) + offsets
    path = _quota_index_paths()[0].parent / name
    os.truncate(path, kept)
    jr.append_record(_quota_obs_at(jl, 220))
    return ns, app, jr, path, live, _request_quota_tail_worker(monkeypatch)


@pytest.mark.parametrize("case", ["unstamped", "post-pin", "unrelated"])
def test_1244_quota_repair_preserves_surviving_walk_evidence(
        tmp_path, monkeypatch, case):
    """Neither a legacy account stamp nor a concurrent commit can erase a
    surviving live reading or strand automatic recovery behind busy writers."""

    ns, app, jr, _, live, launch = _replaced_quota_1244(
        tmp_path, monkeypatch, walk=case == "unstamped")
    import _cctally_core as core
    import _lib_codex_quota_store as store

    pin = jr.journal_safe_high_water()
    compare = store.journal_tail_changes
    raced = []

    def compare_with_writer(*args, **kwargs):
        nonlocal live
        if not raced and case == "post-pin":
            live = _walk_quota_1244(80)
            assert live.coordinate == pin
            raced.append(case)
        result = compare(*args, **kwargs)
        if not raced and case == "unrelated":
            conn = sqlite3.connect(core.CACHE_DB_PATH)
            try:
                conn.execute("INSERT INTO cache_meta VALUES ('unrelated-1244','1')")
                conn.commit()
            finally:
                conn.close()
            raced.append(case)
        return result

    monkeypatch.setattr(store, "journal_tail_changes", compare_with_writer)
    _run_quota_tail_worker(app, monkeypatch, launch)
    if case != "unstamped":
        assert raced == [case]
    expected = [("root-a", 220, 10.0)]
    if live is not None:
        expected.insert(0, ("root-a", 80, 42.0))
        conn = app.open_cache_db()
        try:
            held = [r["occurrence"] for r in store.read_occurrences(conn)]
            assert [o for o in held if o.key == live.key] == [live]
        finally:
            conn.close()
    assert _quota_rows(ns) == expected
    jr.run_stats_ingest(mode="authoritative")
    assert _quota_rows(ns) == expected
    assert _coverage(ns)["coveredHighWater"] == list(jr.journal_safe_high_water())


def test_1244_quota_repair_resumes_one_domain_with_bounded_transactions(
        tmp_path, monkeypatch):
    """A lost suffix larger than a transaction must make durable progress
    within the row limit, even if interrupted before the next unit."""
    from test_quota_recovery_973 import _A3TxnChanges

    limit = 32
    ns, app, jr, _, _, launch = _replaced_quota_1244(
        tmp_path, monkeypatch, count=limit + 1)
    import _cctally_cache as cache
    import _cctally_core as core
    import _cctally_store as store
    import _lib_cache_writer_lock as locks
    import _lib_codex_quota_recovery as kernel

    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", limit)
    transactions = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    release = locks.release_cache_writer_flocks

    class Interrupted(BaseException):
        pass

    def after_unit(held):
        release(held)
        conn = sqlite3.connect(core.CACHE_DB_PATH)
        try:
            left = conn.execute(
                "SELECT COUNT(*) FROM codex_quota_occurrences "
                "WHERE line_offset BETWEEN 100 AND 132").fetchone()[0]
            if 0 < left < limit + 1:
                assert cache.load_codex_journal_coverage_certificate(conn) is None
                assert cache.load_codex_quota_fold_frontier(conn) is None
                raise Interrupted()
        finally:
            conn.close()

    with monkeypatch.context() as scoped:
        scoped.setattr(locks, "release_cache_writer_flocks", after_unit)
        with pytest.raises(Interrupted):
            _run_quota_tail_worker(app, monkeypatch, launch)
    assert store.journal_tail_recovery_pending()
    _run_quota_tail_worker(app, monkeypatch, launch)
    assert max(transactions.deltas) <= limit
    assert _quota_rows(ns) == [("root-a", 220, 10.0)]
    assert _coverage(ns)["coveredHighWater"] == list(jr.journal_safe_high_water())


def test_1244_quota_repair_resumes_after_losing_alias_winner(tmp_path, monkeypatch):
    """After retiring A, promoting B in memory cannot explain C's physical
    row. A restart between those units must still retire all three safely."""

    ns, app, jr, _, _, launch = _replaced_quota_1244(
        tmp_path, monkeypatch, alias_collision=True)
    import _cctally_core as core
    import _cctally_store as store
    import _lib_codex_quota_store as qs

    def occurrences():
        conn = sqlite3.connect(core.CACHE_DB_PATH)
        try:
            return qs.read_occurrences(conn)
        finally:
            conn.close()

    initial = occurrences()
    assert sorted((r["occurrence"].key[0], r["occurrence"].kind, r["placement"])
                  for r in initial) == [
        (100, "obs", "counted"), (180, "evidence", "counted"), (180, "obs", "alias")]
    assert _quota_rows(ns) == [("root-a", 100, 10.0), ("root-a", 180, 13.0)]
    ids = {qs.encode_occurrence_id(o.occurrence_id): (o.key[0], o.kind)
           for o in (r["occurrence"] for r in initial)}
    order = [(100, "obs"), (180, "obs"), (180, "evidence")]
    units = qs.journal_tail_units

    class Interrupted(BaseException):
        pass

    def split(scratch):
        # Control only the unit boundaries and order. The real writer
        # commits and releases both locks before asking for another unit.
        rows = [row for batch, _ in units(scratch) for row in batch]
        rows.sort(key=lambda row: order.index(ids[row[1]]))
        for index, row in enumerate(rows):
            yield [row], index == len(rows) - 1
            if ids[row[1]] == order[0]:
                raise Interrupted()

    monkeypatch.setattr(qs, "journal_tail_units", split)
    with pytest.raises(Interrupted):
        _run_quota_tail_worker(app, monkeypatch, launch)
    assert store.journal_tail_recovery_pending()
    assert [r["occurrence"].key[0] for r in occurrences()] == [180, 180]
    _run_quota_tail_worker(app, monkeypatch, launch)
    for repeat in (False, True):
        if repeat:
            jr.run_stats_ingest(mode="authoritative")
        assert _quota_rows(ns) == [("root-a", 220, 10.0)]
        assert [(r["occurrence"].key[0], r["placement"]) for r in occurrences()] == [
            (220, "counted")]
        assert _coverage(ns)["coveredHighWater"] == list(jr.journal_safe_high_water())


def test_1244_quota_repair_retires_transition_at_established_owner(
        tmp_path, monkeypatch):
    """A lost archive transition supplied the measured percent. Its row
    belongs to the dated observation and must be retired there before the
    surviving observation restores its own percent under the same owner."""
    import test_quota_recovery_973 as recovery

    monkeypatch.delenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER")
    ns, _, jr, jl = _load(tmp_path, monkeypatch)
    import _cctally_core as core
    import _lib_codex_quota_recovery as kernel
    import _lib_codex_quota_store as qs

    app = sys.modules["cctally"]
    app.open_db().close()
    app.open_cache_db().close()
    jr.ensure_account_bound_cutover()
    owner = recovery._account_key_for("acct-beta", "beta@example.com")
    other = recovery._account_key_for("acct-alpha", "alpha@example.com")
    dated = f"/codex/root-a/sessions/2026/07/20/{recovery.ROLLOUT_NAME}"
    archive = f"/codex/root-a/archived_sessions/{recovery.ROLLOUT_NAME}"
    domains = qs.DomainResolver(None)
    domain = domains("root-a", dated)
    assert domains("root-a", archive) == domain
    obs = jl.prepare_record(recovery._codex_quota_obs(
        jl, source_path=dated, line_offset=50, used_percent=14.0, account=owner))
    original = kernel.reading_class(obs["payload"])
    corrected = dict(obs["payload"], source_path=archive, used_percent=13.0)
    transition = jl.make_codex_quota_occurrence(
        occurrence="transition", domain=domain, quota=corrected, account=other,
        certificate={"complete": True, "unique": True, "reason": None,
                     "fingerprint": "fp"},
        predecessor={"class_digest": original.digest(), "record_id": obs["id"]})
    jr.append_record(obs)
    jr.run_stats_ingest(mode="authoritative")
    name, kept = jr.journal_safe_high_water()
    jr.append_record(transition)
    jr.run_stats_ingest(mode="authoritative")

    def snapshot():
        conn = sqlite3.connect(core.CACHE_DB_PATH)
        try:
            placements = sorted(
                (r["occurrence"].identity[1], r["placement"])
                for r in qs.read_occurrences(conn))
            conn.row_factory = sqlite3.Row
            rows = [(r["source_path"], r["line_offset"], r["account_key"],
                     kernel.reading_class(dict(r))) for r in conn.execute(
                         "SELECT * FROM quota_window_snapshots WHERE source='codex'")]
            return placements, rows
        finally:
            conn.close()

    assert snapshot() == (sorted([(dated, "superseded"), (archive, "counted")]),
                          [(dated, 50, owner, kernel.reading_class(corrected))])
    os.truncate(core.JOURNAL_DIR / name, kept)
    launch = _request_quota_tail_worker(monkeypatch)
    units = qs.journal_tail_units
    retired = []

    def before_replay(scratch):
        yield from units(scratch)
        # The transaction committed. A later refresh alone could otherwise
        # hide a lookup at the wrong path that never deleted the stale row.
        retired.append(snapshot())

    monkeypatch.setattr(qs, "journal_tail_units", before_replay)
    _run_quota_tail_worker(app, monkeypatch, launch)
    assert retired == [([(dated, "superseded")], [])]
    expected = ([(dated, "counted")], [(dated, 50, owner, original)])
    assert snapshot() == expected
    jr.run_stats_ingest(mode="authoritative")
    assert snapshot() == expected
    assert _coverage(ns)["coveredHighWater"] == list(jr.journal_safe_high_water())


def test_1244_quota_repair_syncs_before_changing_evidence(tmp_path, monkeypatch):
    """A failed segment sync must leave previously counted quota untouched."""

    ns, app, _, path, _, launch = _replaced_quota_1244(tmp_path, monkeypatch)
    import _cctally_store as store

    sync = os.fsync
    denied = []

    def fail(fd):
        if os.path.samestat(os.fstat(fd), path.stat()):
            denied.append(True)
            raise OSError("segment sync denied")
        sync(fd)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", fail)
        scoped.setenv(store.REBUILD_LAUNCH_ENV, launch[1])
        assert store.cmd_stats_epoch_rebuild_internal(None) == 0
    assert denied and store.journal_tail_recovery_pending()
    assert _quota_rows(ns) == [("root-a", 100, 10.0)]
    _run_quota_tail_worker(app, monkeypatch, launch)
    assert _quota_rows(ns) == [("root-a", 220, 10.0)]


def test_1244_quota_repair_accounts_for_reconciliation_hold(tmp_path, monkeypatch):
    """Reconciliation holds count toward both lock metrics, even when
    subsequent replay has almost nothing to write. No real wait is needed."""

    _, app, jr, _, _, launch = _replaced_quota_1244(tmp_path, monkeypatch)
    import _lib_codex_quota_store as store

    clock = jr.time
    delay = 0
    records = []
    delete = store._Writer.delete_row
    publish = jr._publish_rebuilt_stats_index

    class Clock:
        def monotonic(self):
            return clock.monotonic() + delay

        def __getattr__(self, name):
            return getattr(clock, name)

    def measured(writer, row):
        nonlocal delay
        delay += 1
        return delete(writer, row)

    def capture(**kwargs):
        if kwargs["record"]["targetPath"] is None:
            records.append(kwargs["record"])
        return publish(**kwargs)

    monkeypatch.setattr(jr, "time", Clock())
    monkeypatch.setattr(store._Writer, "delete_row", measured)
    monkeypatch.setattr(jr, "_publish_rebuilt_stats_index", capture)
    _run_quota_tail_worker(app, monkeypatch, launch)
    record, = records
    assert delay and record["quotaLockMaxHoldSeconds"] >= 1
    assert record["quotaLockHoldSeconds"] >= delay
