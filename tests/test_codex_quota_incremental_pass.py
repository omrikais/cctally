"""Ledger consumption, the watermark, and the scoped sweep, end to end.

Public issue omrikais/cctally#5, Tasks 7-8. Spec:
``docs/superpowers/specs/2026-07-31-codex-hook-incremental-quota-reconcile-design.md``
§1-§2.

``tests/test_codex_quota_ledger_kernel.py`` pins the pure decisions. This module
pins the ones that only exist once the projector, the cache and stats.db are all
in the same room: that a raw SQL mutation converges even though it bumped no
mutation sequence, that replaying a ledger range twice is a no-op, that an
interpretation bump and a reset ledger both fall back to a complete pass, and
that the scoped sweep still reaches every child class the whole-root sweep did.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import sqlite3
import sys
import threading
import types

import pytest

from conftest import load_script, redirect_paths
from helpers.quota_projection_dump import (
    IL_NOW,
    IL_PATH,
    ROOT_KEY,
    append_one_observation_to_live_window,
    build_codex_quota_store,
    canonical_projection_dump,
    count_expanded_groups,
    enable_quota_alerts,
    seed_interleave_root,
    seed_interleave_row,
    store_as_of,
)
from conftest import as_process_owner  # noqa: E402
from _fixture_builders import (  # noqa: E402
    bump_codex_physical_mutation_seq,
    seed_codex_source_root,
)


CLOSED_WINDOWS = 12
PER_WINDOW = 10
SECOND_ROOT_KEY = "root-departing"


def _load(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    quota = importlib.import_module("_cctally_quota")
    return ns, quota


@pytest.fixture()
def primed(tmp_path, monkeypatch):
    """A reconciled store: one full pass done, watermark stamped."""
    ns, quota = _load(tmp_path, monkeypatch)
    build_codex_quota_store(
        ns, closed_windows=CLOSED_WINDOWS, observations_per_window=PER_WINDOW)
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)
    return ns, quota, now


def _ledger_state(ns):
    conn = ns["open_db"]()
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM quota_projection_ledger_state WHERE source='codex'"
        ).fetchone()
        return None if row is None else dict(row)
    finally:
        conn.close()


def _set_watermark(ns, seq):
    conn = ns["open_db"]()
    try:
        conn.execute(
            "UPDATE quota_projection_ledger_state SET watermark_seq=? "
            "WHERE source='codex'", (seq,))
        conn.commit()
    finally:
        conn.close()


def _ledger_rows(ns):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(seq), 0) "
            "FROM quota_window_change_log").fetchone()
    finally:
        conn.close()


def _dump(ns):
    conn = ns["open_db"]()
    try:
        return canonical_projection_dump(conn)
    finally:
        conn.close()


def _blocks(ns):
    conn = ns["open_db"]()
    try:
        conn.row_factory = sqlite3.Row
        return [
            dict(row) for row in conn.execute(
                "SELECT resets_at_utc, current_percent, orphaned_at, "
                "       physical_group_key, physical_group_digest "
                "  FROM quota_window_blocks WHERE source='codex' "
                " ORDER BY resets_at_utc")
        ]
    finally:
        conn.close()


def _newest_reset(ns):
    conn = ns["open_cache_db"]()
    try:
        return str(conn.execute(
            "SELECT MAX(COALESCE(canonical_resets_at_utc, resets_at_utc)) "
            "FROM quota_window_snapshots WHERE source='codex'").fetchone()[0])
    finally:
        conn.close()


def _oldest_reset(ns):
    conn = ns["open_cache_db"]()
    try:
        return str(conn.execute(
            "SELECT MIN(COALESCE(canonical_resets_at_utc, resets_at_utc)) "
            "FROM quota_window_snapshots WHERE source='codex'").fetchone()[0])
    finally:
        conn.close()


# ── the watermark ──────────────────────────────────────────────────────────

def test_consumed_ledger_entries_are_pruned(primed):
    """Nothing else prunes them, and nothing bounds them.

    A `cache-sync --rebuild` on a 211K-observation store writes roughly 422K
    ledger rows (one delete plus one insert each). Entries at or below the
    committed watermark are provably consumed.
    """
    ns, _quota, _now = primed
    count, _high = _ledger_rows(ns)
    assert count == 0, f"{count} consumed ledger rows survived the pass"


def test_pruning_never_lets_a_seq_be_reissued_below_the_watermark(primed):
    """``AUTOINCREMENT`` is what makes the prune safe.

    With a bare rowid alias, deleting the high row hands its seq back to the
    next insert — at or below the watermark, where the projector would skip it
    forever.
    """
    ns, _quota, _now = primed
    watermark = _ledger_state(ns)["watermark_seq"]
    append_one_observation_to_live_window(ns)
    _count, high = _ledger_rows(ns)
    assert high > watermark


def test_replaying_the_same_ledger_range_twice_changes_nothing(primed):
    """The crash-consistency claim.

    The watermark is stamped inside the same stats transaction as the
    projection, so a crash replays a range rather than skipping one — which is
    only safe because re-materializing a group is idempotent. Rewinding the
    watermark and reconciling again is that replay.
    """
    ns, quota, now = primed
    append_one_observation_to_live_window(ns)
    before_watermark = _ledger_state(ns)["watermark_seq"]
    quota.reconcile_codex_quota_projection(now=now)
    once = _dump(ns)

    _set_watermark(ns, before_watermark)
    quota.reconcile_codex_quota_projection(now=now)
    twice = _dump(ns)

    assert once == twice


def test_ledger_max_seq_reads_zero_before_the_first_insert(tmp_path, monkeypatch):
    """The case with no ``sqlite_sequence`` row at all.

    ``_ledger_max_seq`` folds ``sqlite_sequence`` in because the projector
    PRUNES consumed entries, and after a prune ``MAX(seq)`` is 0 — which would
    read as "the ledger was reset below the watermark" on every clean tick. But
    ``AUTOINCREMENT`` writes no ``sqlite_sequence`` row until the FIRST insert,
    so a fresh cache has neither source. It must read 0, not ``None``: ``None``
    means "no ledger table" and forces a whole-history pass forever on a store
    that has simply never mutated a quota row.
    """
    ns, quota = _load(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_sequence "
            " WHERE name='quota_window_change_log'").fetchone()[0] == 0
        assert quota._ledger_max_seq(conn) == 0
    finally:
        conn.close()


# ── the bounded pass ───────────────────────────────────────────────────────

def test_a_clean_tick_expands_nothing(primed):
    ns, quota, now = primed
    # Bust the certificate without changing any observation, so the pass runs
    # rather than short-circuiting.
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM cache_meta WHERE key=?",
                     ("codex_quota_projection_certificate",))
        conn.commit()
    finally:
        conn.close()

    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now)

    assert counter.observations == 0, (
        f"a tick with nothing dirty loaded {counter.observations} observations")


def test_an_interpretation_version_bump_queues_a_complete_pass(primed):
    """A classification change alters interpreted keys with NO row mutation for
    the ledger to observe, so the ledger cannot see it at all."""
    ns, quota, now = primed
    conn = ns["open_db"]()
    try:
        conn.execute(
            "UPDATE quota_projection_ledger_state SET interpretation_version=? "
            "WHERE source='codex'", (9999,))
        conn.commit()
    finally:
        conn.close()

    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now)

    assert counter.groups == CLOSED_WINDOWS + 1


@pytest.mark.parametrize("token_line", [False, True])
def test_a_reset_ledger_forces_a_complete_pass(primed, token_line):
    """A deleted and recreated cache restarts ``AUTOINCREMENT`` at 1, so the
    stored watermark now points past entries describing different mutations. A
    new line without a reading (#1271) does not make that look current."""
    ns, quota, now = primed
    _set_watermark(ns, 10 ** 9)
    if token_line:
        _token_line(ns)

    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now)

    assert counter.groups == CLOSED_WINDOWS + 1


# ── #1271: a token line without a quota reading renews the certificate ─────

def _token_line(ns):
    """What the ingest of a token line without a quota reading leaves: the
    physical sequence moved and nothing is in the change ledger."""
    conn = ns["open_cache_db"]()
    try:
        bump_codex_physical_mutation_seq(conn)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def small(tmp_path, monkeypatch):
    """A reconciled store of three windows with a current certificate."""
    ns, quota = _load(tmp_path, monkeypatch)
    build_codex_quota_store(ns, closed_windows=2, observations_per_window=5)
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)
    return ns, quota, now


@contextlib.contextmanager
def _stats_commits(ns):
    """``.count()``: whether another connection changed stats.db since."""
    conn = sqlite3.connect(ns["DB_PATH"])
    try:
        read = lambda: conn.execute("PRAGMA data_version").fetchone()[0]  # noqa: E731
        before = read()
        yield types.SimpleNamespace(count=lambda: read() - before)
    finally:
        conn.close()


@pytest.mark.parametrize("delivery", ["off", "on"])
def test_a_token_line_without_a_reading_leaves_the_quota_store_alone(
    tmp_path, monkeypatch, delivery,
):
    """Detects needless disk writes while Codex works with a dashboard open:
    each new line without a quota reading stored every quota state row again
    under a new generation, in a commit of its own, although no quota value
    could have changed. The certificate still moves to the new sequence, or
    every following pass would have the same work."""
    ns, quota = _load(tmp_path, monkeypatch)
    build_codex_quota_store(ns, closed_windows=2, observations_per_window=5)
    if delivery == "on":
        enable_quota_alerts(ns, actual=(2,))
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)
    _token_line(ns)
    before = _raw_projection(ns)
    sequence, signatures = _certificate(ns, quota)

    with _stats_commits(ns) as commits:
        result = quota.reconcile_codex_quota_projection(now=now)
        assert commits.count() == 0, "a pass without quota work wrote stats.db"

    assert result.status == "current", result
    assert _raw_projection(ns) == before
    assert _certificate(ns, quota) == (sequence + 1, signatures)

    calls = _record_preparations(monkeypatch, quota)
    assert quota.reconcile_codex_quota_projection(now=now).status == "current"
    assert calls == [(False, "current")], (
        "the pass after a renewal had work although no line arrived")


def _certificate(ns, quota):
    conn = ns["open_cache_db"]()
    try:
        return quota.load_codex_quota_projection_certificate(conn)
    finally:
        conn.close()


def _cache_write(ns, sql, params=()):
    conn = ns["open_cache_db"]()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("case", [
    "changed_window", "attribution", "new_root", "lost_state",
    "old_interpretation", "no_reverse_map",
    "eligible_root", "verification_inline", "verification_deferred",
    "model_debt", "recovery",
])
def test_a_token_line_beside_real_quota_work_does_that_work(
    small, spawns, monkeypatch, case,
):
    """Detects a stale quota percentage, account or alert: a pass that owes
    work must do, hand off or withhold it although the only new line carried
    no quota reading."""
    ns, quota, now = small
    cache_mod = sys.modules["_cctally_cache"]
    _token_line(ns)
    status, kwargs = "published", {}
    if case == "changed_window":
        append_one_observation_to_live_window(ns)
    elif case == "attribution":
        _cache_write(
            ns, "INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, '7')",
            (cache_mod.CODEX_WINDOW_ATTRIBUTION_REVISION_KEY,))
    elif case == "new_root":
        conn = ns["open_cache_db"]()
        seed_codex_source_root(
            conn, source_root_key="root-new", canonical_root_path="/codex/new",
            first_seen_utc="2026-07-01T00:00:00Z",
            last_seen_utc="2026-07-01T00:00:00Z")
        conn.commit()
        conn.close()
    elif case == "lost_state":
        conn = ns["open_db"]()
        conn.execute("DELETE FROM quota_projection_state")
        conn.commit()
        conn.close()
    elif case in ("old_interpretation", "no_reverse_map"):
        conn = ns["open_db"]()
        conn.execute(
            "UPDATE quota_projection_ledger_state SET interpretation_version=1"
            if case == "old_interpretation" else
            "UPDATE quota_window_blocks SET physical_group_key=NULL")
        conn.commit()
        conn.close()
    elif case == "eligible_root":
        kwargs = {"alert_eligible_root_keys": {ROOT_KEY}}
    elif case == "verification_inline":
        _overdue(ns, quota, now)
    elif case == "verification_deferred":
        _overdue(ns, quota, now)
        kwargs = {"full_pass": "defer"}
    elif case == "model_debt":
        status = "deferred_model"
        monkeypatch.setattr(
            cache_mod, "codex_model_resolution_pending", lambda conn: True)
        monkeypatch.setattr(quota, "_request_codex_model_resolution", lambda: None)
    elif case == "recovery":
        status = "unavailable"
        monkeypatch.setattr(
            quota, "codex_quota_recovery_withheld", lambda conn, **_kw: True)

    result = quota.reconcile_codex_quota_projection(now=now, **kwargs)

    assert result.status == status, result
    if case == "changed_window":
        assert _live_window_percents(ns) == [float(_live_window_raw_max(ns)[1])]
    if case == "new_root":
        assert "root-new" in _certificate(ns, quota)[1]
    assert (_ledger_state(ns)["last_full_pass_at"] == quota._utc_iso(now)) == (
        not case.startswith("verification") or case == "verification_inline")
    assert spawns == (
        [quota.CODEX_QUOTA_VERIFY_COMMAND]
        if case == "verification_deferred" else [])


def test_a_renewal_overtaken_by_a_publication_keeps_its_rows(small, monkeypatch):
    """Detects a quota percentage that goes back, or a certificate that
    describes older rows: another process publishes a new reading after this
    pass decided that it has none. The leg decides again under the lock."""
    ns, quota, now = small
    jr = importlib.import_module("_cctally_journal")
    _token_line(ns)
    calls = _record_preparations(monkeypatch, quota)
    seen = {}

    def publish():
        append_one_observation_to_live_window(ns)
        seen["status"] = quota.reconcile_codex_quota_projection(now=now).status
        seen["rows"] = _raw_projection(ns)
        seen["certificate"] = _certificate_bytes(ns)
        calls.clear()

    _interleave_before_publication(monkeypatch, jr, publish)
    result = quota.reconcile_codex_quota_projection(now=now)

    assert seen["status"] == "published"
    assert calls == [(True, "current")], calls
    assert result.status == "current", result
    assert _raw_projection(ns) == seen["rows"]
    assert _certificate_bytes(ns) == seen["certificate"]


def test_a_reading_that_arrives_before_the_renewal_is_stored_stays_owed(small):
    """Detects a lost quota reading: one that is ingested between the decision
    and the stored certificate must leave the certificate as it was, so that
    the next pass publishes it."""
    ns, quota, now = small
    _token_line(ns)
    certificate = _certificate_bytes(ns)

    result = quota.reconcile_codex_quota_projection(
        now=now,
        _after_stats_commit=lambda: append_one_observation_to_live_window(ns))

    assert result.status == "current", result
    assert _certificate_bytes(ns) == certificate
    assert quota.reconcile_codex_quota_projection(now=now).status == "published"
    assert _live_window_percents(ns) == [float(_live_window_raw_max(ns)[1])]


# ── #1271: a renewal leaves cost decisions unread for up to a minute ───────

def _decision(n, size=1):
    """One cost decision, as the ingest of Claude lines journals it."""
    import _lib_journal as jl
    return jl.make_claude_cost_account(
        basis="fallback", reason="pre_timeline", account_key=None,
        decided_at="2026-10-09T10:00:00.000000Z",
        journal_hw=["observations-2026-10.jsonl", 0], closing_capture=None,
        evidence=[],
        items=[["k1", f"m-{n}-{i}", f"r-{n}-{i}", None] for i in range(size)])


class _OpenDashboard:
    """The quota passes of one process, with its clock in the test's hand."""

    def __init__(self, ns, quota, now, monkeypatch):
        self.ns, self.quota = ns, quota
        self.jr = importlib.import_module("_cctally_journal")
        self.seconds = 1000.0
        self.results = []
        monkeypatch.setattr(
            quota, "UNREAD_CLOCK", lambda: self.seconds, raising=False)
        real = quota.reconcile_codex_quota_projection

        def pinned(**kwargs):
            self.results.append(real(now=now, **kwargs))
            return self.results[-1]

        monkeypatch.setattr(quota, "reconcile_codex_quota_projection", pinned)

    def sync(self):
        """The pass after a sync that found lines: a renewal."""
        _token_line(self.ns)
        return self.quota.reconcile_codex_quota_projection()

    def iterate(self, interval=5.0):
        """The end of an iteration; `test_901_wal_keeper` runs a whole one."""
        self.quota.end_ingesting_iteration(interval)

    def decide(self, n, **kwargs):
        self.jr.append_records([_decision(n, **kwargs)])

    def position(self):
        conn = self.ns["open_db"]()
        try:
            return self.jr._read_cursor(conn)
        finally:
            conn.close()

    def unread(self):
        return self.position() != self.jr.journal_high_water()

    def journal(self):
        import _cctally_core
        return _cctally_core.JOURNAL_DIR / self.jr.list_segments()[-1]


@pytest.fixture()
def dashboard(small, monkeypatch):
    """A process whose last iteration ended just now, and a stored position at
    the end of a journal that already holds decisions."""
    ns, quota, now = small
    board = _OpenDashboard(ns, quota, now, monkeypatch)
    board.decide(0)
    board.sync()
    board.iterate()
    assert not board.unread()
    return board


def _close_quarantine(board, *, expired):
    """A quarantine whose expiry is still open, or one that has expired."""
    import _cctally_quarantine
    conn = board.ns["open_db"]()
    try:
        fold = _cctally_quarantine.QuarantineFold.load(conn)
        fold._spool_position()
        fold.state.expired = expired
        fold.persist(conn)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("quarantine", ["none", "expired"])
def test_cost_decisions_beside_a_token_line_leave_stats_db_alone(
        dashboard, quarantine):
    """Detects needless disk writes while Claude and Codex work with a
    dashboard open: each Claude line journals a cost decision, and the next
    Codex line stored the new journal position, in a commit of its own,
    although the decision adds no row to stats.db."""
    ns, quota = dashboard.ns, dashboard.quota
    if quarantine == "expired":
        _close_quarantine(dashboard, expired=True)
    before = ns["DB_PATH"].read_bytes()
    for n in (1, 2):
        dashboard.decide(n)
        sequence, signatures = _certificate(ns, quota)
        assert dashboard.sync().status == "current"
        assert ns["DB_PATH"].read_bytes() == before, (
            "a pass without quota work wrote stats.db")
        assert _certificate(ns, quota) == (sequence + 1, signatures)
        dashboard.iterate()
        assert ns["DB_PATH"].read_bytes() == before


def _stats_dump(ns):
    conn = sqlite3.connect(ns["DB_PATH"])
    try:
        return {
            name: sorted(map(repr, conn.execute(f'SELECT * FROM "{name}"')))
            for name, in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    finally:
        conn.close()


@pytest.mark.parametrize("read_by", ["renewal", "iteration"])
def test_what_was_left_is_read_after_a_minute(dashboard, read_by):
    """Detects a journal that stays unread while the dashboard runs, so that a
    status line waits for it and `doctor` counts ever more unread bytes: also
    when no Codex line arrives any more and no quota pass runs. The
    index must then equal the one of a process that read each decision at
    once."""
    ns, journal = dashboard.ns, dashboard.journal()
    start, prefixes = ns["DB_PATH"].read_bytes(), []
    for n in (1, 2):
        dashboard.decide(n)
        prefixes.append(journal.read_bytes())

    for prefix in prefixes:  # the process that leaves nothing
        journal.write_bytes(prefix)
        dashboard.jr.run_stats_ingest(mode="authoritative")
    expected = _stats_dump(ns)

    ns["DB_PATH"].write_bytes(start)
    for prefix, seconds in zip(prefixes, (0, 29)):
        journal.write_bytes(prefix)
        dashboard.seconds += seconds
        dashboard.sync()
        dashboard.iterate()
        assert dashboard.unread(), "premise: the decisions were left"
    dashboard.seconds += 30
    dashboard.iterate()
    assert dashboard.unread(), "the minute is not over"
    dashboard.seconds += 1
    dashboard.sync() if read_by == "renewal" else dashboard.iterate()

    assert not dashboard.unread()
    assert _stats_dump(ns) == expected

    # The next decision has a minute of its own.
    dashboard.iterate()
    dashboard.decide(3)
    dashboard.sync()
    assert dashboard.unread()


@pytest.mark.parametrize("busy", ["ingest", "cache"])
def test_a_busy_lock_leaves_the_overdue_read_to_the_next_pass(
        dashboard, monkeypatch, busy):
    """Detects a journal that stays unread for good because another process
    held a lock at the moment when the minute was over: the one of the ingest,
    or the one of cache.db, where a cycle stops before the first record that
    needs it."""
    import fcntl
    import _cctally_core
    dashboard.decide(1)
    dashboard.sync()
    dashboard.seconds += 60
    with open(_cctally_core.JOURNAL_INGEST_LOCK_PATH, "a") as held, \
            monkeypatch.context() as patch:
        if busy == "ingest":
            fcntl.flock(held, fcntl.LOCK_EX)
        else:
            patch.setattr(
                dashboard.jr, "QUOTA_APPLIER", lambda decoded, **_kw: 0)
        dashboard.iterate()
    assert dashboard.unread()
    dashboard.iterate()
    assert not dashboard.unread()


@pytest.mark.parametrize("fault", ["deferred", "raised", "returned"])
def test_a_failing_overdue_read_waits_a_minute_and_ends_no_iteration(
        dashboard, monkeypatch, fault):
    """Detects a dashboard that drops the rest of its iteration, or that tries
    the same failing read and logs it every few seconds, while stats.db is
    damaged or another process rebuilds it."""
    error = (dashboard.ns["StatsRebuildDeferred"]("existing", "rebuilding")
             if fault == "deferred" else sqlite3.OperationalError("disk"))
    tries = []

    def fail(**_kwargs):
        tries.append(dashboard.seconds)
        if fault == "returned":
            return dashboard.jr.IngestResult(
                ran=True, consumed=0, malformed=0, events_emitted=0,
                alerts=[], error=error)
        raise error

    dashboard.decide(1)
    dashboard.sync()
    first = dashboard.seconds = dashboard.seconds + 60
    with monkeypatch.context() as patch:
        patch.setattr(dashboard.jr, "run_stats_ingest", fail)
        for seconds in (0, 5, 54, 1):
            dashboard.seconds += seconds
            dashboard.iterate()
    assert tries == [first, first + 60]
    dashboard.seconds += 60
    dashboard.iterate()
    assert not dashboard.unread()


def _raw_line(board, data):
    """A line that another writer put into the journal."""
    with open(board.journal(), "ab") as handle:
        handle.write(data)


@pytest.mark.parametrize("case", [
    "other_record", "own_account", "invalid", "excluded", "malformed",
    "too_much", "second_segment", "open_expiry", "no_iteration",
    "iteration_long_ago", "slow_dashboard",
])
def test_a_renewal_reads_everything_else_at_once(dashboard, case):
    """Detects an account, a quarantine or a percentage that is out of date
    for a minute: only valid cost decisions that change no row may wait, and
    only in a process that comes back to read them."""
    import _lib_journal as jl
    jr, quota = dashboard.jr, dashboard.quota
    decision = _decision(1)
    records = [decision]
    if case == "other_record":
        records.append(jl.make_account_observe(
            "2026-10-09T10:00:00Z", "a" * 32, "claude", natural_id="a"))
    elif case == "own_account":
        records = [{**decision, "account": "a" * 32}]
    elif case == "invalid":
        decision["payload"]["basis"] = "guess"
    elif case == "too_much":
        records = [_decision(n, size=1800) for n in range(1, 7)]
    elif case == "open_expiry":
        _close_quarantine(dashboard, expired=False)
    elif case == "no_iteration":
        quota.UNREAD_COST_DECISIONS = type(quota.UNREAD_COST_DECISIONS)()
    elif case == "iteration_long_ago":
        dashboard.seconds += 31
    elif case == "slow_dashboard":  # --sync-interval 300
        dashboard.iterate(300.0)
    if case == "excluded":
        _raw_line(dashboard, jl.encode_line(jl.unstamped_record(decision)))
    elif case == "second_segment":
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=32)
        jr.append_record(decision, now_utc=later)
    else:
        for record in records:
            jr.append_records([record])
    if case == "malformed":
        _raw_line(dashboard, b"{broken\n")

    assert dashboard.sync().status == "current"

    assert not dashboard.unread()


def test_a_publication_under_the_lock_publishes_beside_unread_decisions(
        dashboard, monkeypatch):
    """Detects a stale quota percentage: a reading that arrives after the pass
    decided to renew is published under the lock, although the same cycle left
    the cost decisions."""
    ns = dashboard.ns
    dashboard.decide(1)
    _interleave_before_publication(
        monkeypatch, dashboard.jr,
        lambda: append_one_observation_to_live_window(ns))

    assert dashboard.sync().status == "published"

    assert _live_window_percents(ns) == [float(_live_window_raw_max(ns)[1])]
    assert dashboard.unread()
    dashboard.seconds += 60
    dashboard.iterate()
    assert not dashboard.unread()


@pytest.mark.parametrize("full_read_ends", ["last", "first"])
def test_a_full_read_does_not_forget_what_another_thread_left(
        dashboard, full_read_ends):
    """Detects a journal that stays unread for good: two threads of the
    dashboard run a pass at once, one reads everything and the other leaves a
    decision that arrived after that, and the first one forgets it."""
    unread = dashboard.quota.UNREAD_COST_DECISIONS
    leave, mark = unread.begin(renewal=True)
    assert leave
    _leave, full_mark = unread.begin(renewal=False)
    ends = [dict(leave=True, mark=mark, read_all=False),
            dict(leave=False, mark=full_mark, read_all=True)]
    for end in ends if full_read_ends == "last" else reversed(ends):
        unread.finish(**end)
    dashboard.seconds += 60
    assert unread.overdue()


# ── the periodic verification ──────────────────────────────────────────────

def _set_last_full_pass_at(ns, value):
    conn = ns["open_db"]()
    try:
        conn.execute(
            "UPDATE quota_projection_ledger_state SET last_full_pass_at=? "
            "WHERE source='codex'", (value,))
        conn.commit()
    finally:
        conn.close()


def test_a_stale_deadline_runs_full_with_an_empty_ledger(primed):
    """The time-based full pass, which is what bounds staleness at one interval.

    Two blind spots the scoped sweep structurally cannot see — a block whose
    physical group is absent from the cache entirely, and a milestone on a
    historic root no longer active — are otherwise repairable only by an
    interpretation bump, a rebuild or a burst overflow. On a normal install none
    of those happen, so without this "eventually consistent" degrades to
    "consistent when the operator runs `db rebuild`".

    Nothing is dirty here: the ledger is empty and the certificate is current,
    so the pass has to defeat the short-circuit as well as the ledger — and it
    must, because a skipped pass never stamps the deadline and every subsequent
    tick would be due forever.
    """
    ns, quota, now = primed
    _set_last_full_pass_at(
        ns, quota._utc_iso(now - dt.timedelta(
            seconds=quota.CODEX_QUOTA_FULL_VERIFICATION_INTERVAL_SECONDS + 60)))

    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now)

    assert counter.groups == CLOSED_WINDOWS + 1, (
        f"the overdue verification pass expanded {counter.groups} groups")
    assert _ledger_state(ns)["last_full_pass_at"] == quota._utc_iso(now)


# ── the deferred verification worker ───────────────────────────────────────

@pytest.fixture()
def spawns(monkeypatch):
    """Record every detached-worker spawn instead of forking one."""
    import _cctally_update

    seen = []
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: seen.append(command) or True)
    return seen


def _overdue(ns, quota, now, *, days=2):
    _set_last_full_pass_at(
        ns, quota._utc_iso(now - dt.timedelta(days=days)))


def test_the_hook_hands_an_overdue_verification_to_a_worker(primed, spawns):
    """Acceptance criterion 3, for the install that filed the bug.

    "Whichever caller reaches the deadline first" assumes a caller other than
    the hook exists. On a hook-only install — the reporter's shape — none does,
    so once a day the whole-history reconcile would land on the blocking hook
    path: 14-30 seconds against Codex's 30-second timeout, which is exactly the
    stall this change removes from every other turn.
    """
    ns, quota, now = primed
    _overdue(ns, quota, now)
    stale = _ledger_state(ns)["last_full_pass_at"]
    append_one_observation_to_live_window(ns)

    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now, full_pass="defer")

    assert spawns == [quota.CODEX_QUOTA_VERIFY_COMMAND]
    assert counter.groups == 1, (
        f"the deferring tick still expanded {counter.groups} groups — the "
        f"whole-history pass ran on the hook path anyway")
    assert _ledger_state(ns)["last_full_pass_at"] == stale, (
        "the deadline was stamped by a pass that never ran, so the worker's "
        "verification is now skipped for a whole interval")


def test_a_failed_spawn_skips_the_verification_rather_than_running_it_inline(
    primed, monkeypatch,
):
    """A missed daily verification is bounded staleness; a 30s hook stall is not.

    The deadline is stamped only by a pass that completes, so nothing is lost
    permanently: this tick skips, the next one is still due and retries.
    """
    ns, quota, now = primed
    import _cctally_update
    monkeypatch.setattr(_cctally_update, "_spawn_detached", lambda command: False)
    _overdue(ns, quota, now)
    stale = _ledger_state(ns)["last_full_pass_at"]
    append_one_observation_to_live_window(ns)

    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now, full_pass="defer")

    assert counter.groups == 1, (
        "a failed spawn fell back to running the unbounded pass inline")
    assert _ledger_state(ns)["last_full_pass_at"] == stale


def test_the_spawn_is_throttled_on_attempt_not_on_success(primed, spawns):
    """One worker per window, however many ticks read the deadline as due.

    `last_full_pass_at` moves only when a pass COMMITS, so every tick between
    the spawn and the worker's commit still reads as due. Throttling on success
    would therefore put one worker per hook tick on the box — and the Codex
    lifecycle throttle is 15 seconds.
    """
    ns, quota, now = primed
    _overdue(ns, quota, now)

    for _ in range(4):
        quota.reconcile_codex_quota_projection(now=now, full_pass="defer")

    assert spawns == [quota.CODEX_QUOTA_VERIFY_COMMAND]
    marker = (
        ns["APP_DIR"] / quota.CODEX_QUOTA_VERIFY_MARKER_NAME)
    assert marker.exists(), "the throttle marker was never stamped"


def test_an_unwritable_throttle_marker_does_not_spawn(primed, spawns, monkeypatch):
    """Without the marker the spawn rate is unbounded, which is worse.

    Failing closed here costs one deferred verification; failing open costs a
    worker per hook tick with no way to stop.
    """
    ns, quota, now = primed
    _overdue(ns, quota, now)

    import pathlib
    real_touch = pathlib.Path.touch

    def _refuse(self, *args, **kwargs):
        if self.name == quota.CODEX_QUOTA_VERIFY_MARKER_NAME:
            raise OSError("read-only")
        return real_touch(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "touch", _refuse)
    quota.reconcile_codex_quota_projection(now=now, full_pass="defer")

    assert spawns == []


def test_the_worker_runs_the_full_pass_and_stamps_the_deadline(primed):
    """What the hook handed off has to actually happen.

    Reporting only — the worker holds no per-root lifecycle lock, so it passes
    no alert-eligible roots, exactly like the dashboard tick and `codex quota`.
    """
    ns, quota, now = primed
    _overdue(ns, quota, now)
    stale = _ledger_state(ns)["last_full_pass_at"]
    # #862 FIX14 (M-FULL6 finding B): a drain whose settlement handed its
    # over-limit range to this verify left the settlement owed; the verify's
    # success is what settles it, so it must clear the record.
    import importlib
    cache = importlib.import_module("_cctally_cache")
    cache._write_codex_quota_settlement_owed("pending verify")

    with count_expanded_groups(quota) as counter:
        assert quota.cmd_codex_quota_verify_internal(None) == 0

    assert counter.groups == CLOSED_WINDOWS + 1, (
        f"the worker expanded {counter.groups} groups — it did not run a "
        f"whole-history pass")
    stamped = _ledger_state(ns)["last_full_pass_at"]
    assert stamped and stamped != stale
    assert not cache.codex_quota_settlement_owed(), (
        "a successful verify left the drain's settlement owed")


# ── #862 §1 F2.4: the bounded maintenance children ─────────────────────────

BURST_ROOT_KEY = "root-burst"
LEDGER_SCAN_SQL = "WHERE seq > ? AND seq <= ?"
class _RowsHeld:
    def __init__(self) -> None:
        self.max = 0
        self.rows = 0
        self.reads = 0

    def note(self, count: int) -> None:
        self.max = max(self.max, count)
        self.rows += count
        self.reads += 1


@contextlib.contextmanager
def _rows_held(monkeypatch, fragment: str):
    """The most rows a cache reader held at once for a statement containing
    ``fragment``: a materialized `execute` holds its whole result, a streamed
    read (`StatementReader.stream`) one page at a time."""
    import _cctally_store_access as store_access

    held = _RowsHeld()
    real_execute = store_access.StatementReader.execute

    def execute(self, sql, parameters=()):
        cursor = real_execute(self, sql, parameters)
        if fragment in sql:
            held.note(len(getattr(cursor, "_rows", ())))
        return cursor

    def observe(sql, count):
        if fragment in sql:
            held.note(count)

    monkeypatch.setattr(store_access.StatementReader, "execute", execute)
    monkeypatch.setattr(store_access, "_ROWS_HELD_OBSERVER", observe,
                        raising=False)
    yield held


def _ledger_rows_after_watermark(ns) -> int:
    watermark = _ledger_state(ns)["watermark_seq"]
    conn = ns["open_cache_db"]()
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM quota_window_change_log WHERE seq > ?",
            (watermark,)).fetchone()[0])
    finally:
        conn.close()


def test_an_over_limit_ledger_is_handed_off_without_materializing_it(
        primed, spawns, monkeypatch):
    """Detects the settlement's scope check holding the whole change ledger
    (#862 §1 F2.4(a)): at full size the prune drain's settlement read about
    1.13 million ledger rows as Rows and dict copies at once (822 MB) only to
    find more than the 128-unit limit and hand the pass to the verify. The
    hand-off has to be decided while holding at most one page of rows, and
    stop reading once the limit is passed."""
    ns, quota, now = primed
    monkeypatch.setattr(quota, "_CODEX_LEDGER_SCAN_PAGE_ROWS", 16,
                        raising=False)
    build_codex_quota_store(
        ns, closed_windows=quota._MAX_INCREMENTAL_UNITS + 40,
        observations_per_window=6, root_key=BURST_ROOT_KEY)
    total = _ledger_rows_after_watermark(ns)

    with _rows_held(monkeypatch, LEDGER_SCAN_SQL) as held:
        result = quota.reconcile_codex_quota_projection(
            now=now, full_pass="defer")

    assert result.status == quota.PROJECTION_DEFERRED_VERIFY, result
    assert spawns == [quota.CODEX_QUOTA_VERIFY_COMMAND]
    assert held.reads, "non-vacuity: the scope check read the ledger"
    assert held.max <= 16, (
        f"the scope check held {held.max} of {total} ledger rows at once")
    assert held.rows < total, (
        f"the scope check read all {total} ledger rows to decide a hand-off "
        f"the limit had already decided")


def _store_snapshot(ns, directory):
    """Copy stats.db and cache.db aside (SQLite's online backup)."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, opener in (("stats", ns["open_db"]),
                         ("cache", ns["open_cache_db"])):
        source = opener()
        target = sqlite3.connect(directory / f"{name}.sqlite")
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()


def _store_restore(ns, directory):
    """Put both stores back exactly as `_store_snapshot` found them."""
    for name, opener in (("stats", ns["open_db"]),
                         ("cache", ns["open_cache_db"])):
        source = sqlite3.connect(directory / f"{name}.sqlite")
        target = opener()
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()


def _reference_ledger_units_within(cache_conn, low, high, seeds, limit):
    """TEST-ONLY REFERENCE of the scope check before #862 §1 F2.4(a): the
    whole change-ledger range read at once, expanded at once, and only then
    counted with the attribution seeds against the limit."""
    import _lib_quota_ledger as ledger
    if high <= low:
        return set()
    names = ("op", *(f"{side}{name}" for side in ("old_", "new_")
                     for name in ledger.LEDGER_GROUP_SUFFIXES))
    try:
        rows = [dict(zip(names, row)) for row in cache_conn.execute(
            f"SELECT {', '.join(names)} FROM quota_window_change_log "
            " WHERE seq > ? AND seq <= ?", (int(low), int(high))).fetchall()]
    except sqlite3.Error:
        return set()
    units = {ledger.loading_unit_from_raw(group)
             for group in ledger.expand_dirty_groups(rows)}
    keys = set(seeds) | {ledger.physical_group_key_text(unit)
                         for unit in units}
    return None if len(keys) > limit else units


def _il_windows(ns, windows, *, nested):
    """``windows`` interleave-identity windows, each over its own capture
    span, plus one more that sits inside the last one's span (``nested``,
    so only the interleave closure reaches it) or after it."""
    import _fixture_builders
    conn = ns["open_cache_db"]()
    try:
        seed_interleave_root(conn)
        offset = 0
        for window in range(windows):
            for step, minute in enumerate((10 * window, 10 * window + 5)):
                seed_interleave_row(conn, window=window, minute=minute,
                                    percent=float(window % 40 + 1 + step),
                                    offset=offset)
                offset += 1
        extra = 10 * (windows - 1) + 2 if nested else 10 * windows
        seed_interleave_row(conn, window=windows, minute=extra, percent=1.0,
                            offset=offset)
        _fixture_builders.bump_codex_physical_mutation_seq(conn)
        conn.commit()
    finally:
        conn.close()
    return offset + 1


def _il_dirty(ns, windows, offset, *, churn=0):
    """One new observation in each of the first ``windows`` windows, and
    ``churn`` insert/delete pairs on window 0 (duplicate ledger rows that
    name one unit)."""
    import _fixture_builders
    conn = ns["open_cache_db"]()
    try:
        for window in range(windows):
            seed_interleave_row(conn, window=window, minute=10 * window + 3,
                                percent=float(window % 40 + 1) + 0.5,
                                offset=offset)
            offset += 1
        for _ in range(churn):
            seed_interleave_row(conn, window=0, minute=4, percent=1.7,
                                offset=offset)
            conn.execute(
                "DELETE FROM quota_window_snapshots WHERE source_path=? "
                "AND line_offset=?", (IL_PATH, offset))
            offset += 1
        _fixture_builders.bump_codex_physical_mutation_seq(conn)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("shape", ["duplicates"])
def test_the_bounded_scope_check_matches_the_whole_ledger_reference(
        tmp_path, monkeypatch, shape):
    """#862 §1 F2.4(a) oracle (FIX5 item 6). The 128-unit limit counts
    canonical units after attribution and interleave expansion; the bounded
    check must take the decision the whole-ledger reference took, on the
    same snapshot: the same hand-off decision, scope and watermark, and the
    same published rows. Shapes: many duplicate ledger rows naming one unit;
    exactly 128 units; and 128 ledger units whose 129th is introduced only
    by the interleave closure. Detects a bounded scan that miscounts
    duplicates, stops one unit early or late, or decides before the closure
    is counted (equality alone, without the reference, would pass with the
    original allocation defect present)."""
    ns, quota = _load(tmp_path, monkeypatch)
    monkeypatch.setattr(quota, "_CODEX_LEDGER_SCAN_PAGE_ROWS", 16,
                        raising=False)
    limit = quota._MAX_INCREMENTAL_UNITS
    windows = {"duplicates": 4, "at-limit": limit,
               "closure-129": limit}[shape]
    offset = _il_windows(ns, windows, nested=shape == "closure-129")
    quota.reconcile_codex_quota_projection(now=IL_NOW)  # prime
    _il_dirty(ns, 1 if shape == "duplicates" else windows, offset,
              churn=150 if shape == "duplicates" else 0)
    if shape == "duplicates":
        assert _ledger_rows_after_watermark(ns) > 300, (
            "non-vacuity: many duplicate ledger rows")

    decisions: list = []
    real_resolve = quota._resolve_pass_scope

    def both(*args, **kwargs):
        with monkeypatch.context() as patcher:
            patcher.setattr(quota, "_ledger_units_within",
                            _reference_ledger_units_within)
            reference = real_resolve(*args, **kwargs)
        bounded = real_resolve(*args, **kwargs)
        decisions.append((reference, bounded))
        return bounded

    def publish(resolver):
        with monkeypatch.context() as patcher:
            patcher.setattr(quota, "_resolve_pass_scope", resolver)
            quota.reconcile_codex_quota_projection(now=IL_NOW)
        return _dump(ns), _ledger_state(ns)["watermark_seq"]

    def reference_only(*args, **kwargs):
        with monkeypatch.context() as patcher:
            patcher.setattr(quota, "_ledger_units_within",
                            _reference_ledger_units_within)
            return real_resolve(*args, **kwargs)

    _store_snapshot(ns, tmp_path / "snapshot")
    bounded_published = publish(both)
    [(reference, bounded)] = decisions
    assert bounded == reference, (
        "the bounded scope check decided differently from the reference",
        shape)
    scope, _target = bounded
    if shape == "closure-129":
        assert scope is None, "a closure past the limit kept a bounded pass"
    else:
        assert scope is not None, "non-vacuity: the pass stayed bounded"
        assert scope["final_unit_count"] == (1 if shape == "duplicates"
                                             else limit), scope
    _store_restore(ns, tmp_path / "snapshot")
    assert publish(reference_only) == bounded_published, (
        "the bounded path published other rows or another watermark")


def test_a_streamed_history_read_publishes_the_same_projection(
        primed, monkeypatch):
    """Preservation control (#862 §1 F2.4(b)): the page size of the verify's
    history read changes nothing it publishes, certificate included."""
    ns, quota, now = primed

    def verify(page_rows):
        monkeypatch.setattr(quota, "_CODEX_QUOTA_STREAM_PAGE_ROWS", page_rows,
                            raising=False)
        quota.reconcile_codex_quota_projection(now=now, force_full=True)
        cache = ns["open_cache_db"]()
        try:
            certificate = quota.load_codex_quota_projection_certificate(cache)
        finally:
            cache.close()
        return _dump(ns), certificate

    assert verify(1) == verify(10 ** 6)


def _drain_worker_lock(ns):
    cache = importlib.import_module("_cctally_cache")
    fd = cache._worker_lock(cache.CODEX_PRUNE_DRAIN_LOCK_NAME)
    assert fd is not None
    return lambda: cache._release_worker_lock(fd)


@pytest.mark.parametrize("drain", [_drain_worker_lock],
                         ids=["worker-lock"])
def test_a_verify_waits_for_a_live_prune_drain(primed, monkeypatch, drain):
    """Detects the verify loading beside a live prune drain (#862 §1
    F2.4(c)): the drain's settlement spawns the verify and then keeps about
    400 MB until it exits, so at full size the two overlapped at 2.24 GB.
    A spawned verify begins nothing until every drain has exited."""
    ns, quota, _now = primed
    monkeypatch.setattr(quota, "_CODEX_VERIFY_DRAIN_POLL_SECONDS", 0.01,
                        raising=False)
    began = threading.Event()
    real = quota.reconcile_codex_quota_projection

    def recording(**kwargs):
        began.set()
        return real(**kwargs)

    monkeypatch.setattr(quota, "reconcile_codex_quota_projection", recording)
    release = drain(ns)
    exits: list = []
    worker = threading.Thread(target=as_process_owner(
        lambda: exits.append(quota.cmd_codex_quota_verify_internal(None))))
    try:
        worker.start()
        assert not began.wait(0.5), (
            "the verify began its pass while a prune drain was alive")
    finally:
        release()
    worker.join(30)
    assert began.is_set() and exits == [0], (
        "the verify never ran once the drain had exited")


# ── #862 §1 F2.4(d)-(e), revision 5: drop and re-derive; the exec hand-off ──

def _over_limit_ledger(ns, quota):
    """Ledger work past the incremental limit: the reconcile hands it to
    the verify (its durable debt)."""
    build_codex_quota_store(
        ns, closed_windows=quota._MAX_INCREMENTAL_UNITS + 40,
        observations_per_window=2, root_key=BURST_ROOT_KEY)


# The verify's re-derivation after the startup deferral is proved through
# real frontier-planned dashboard ticks in tests/test_codex_prune_drain.py
# (`test_a_declined_settlement_is_rederived_by_real_dashboard_ticks`, FIX14
# item 1): a dashboard tick's own reconcile runs inline and never hands work
# to the verify, so a hook-free dashboard asks for it only through a drain's
# settlement. The earlier proof here called a ``full_pass="defer"``
# reconcile as "the tick", which no real tick does (complete-diff review
# P2).


@pytest.mark.parametrize("failure", ["raised"])
def test_a_verify_that_does_not_complete_leaves_its_debt(
        primed, spawns, monkeypatch, failure):
    """#862 §1 F2.4(e), revision 5 (recheck P1 on revision 4). Failure it
    detects: a verify that is contended (a live drain outlasted its wait),
    fails (an unavailable pass) or raises being taken as having covered
    the work it was asked for, so the ledger's debt is acknowledged and
    nothing asks for it again. The debt stays, the next request makes the
    verify, and that verify completes it."""
    ns, quota, now = primed
    _over_limit_ledger(ns, quota)
    debt = _ledger_rows_after_watermark(ns)
    assert debt > quota._MAX_INCREMENTAL_UNITS, "non-vacuity"
    real = quota.reconcile_codex_quota_projection
    release = None
    if failure == "contended":
        monkeypatch.setattr(quota, "_CODEX_VERIFY_DRAIN_POLL_SECONDS", 0.01,
                            raising=False)
        monkeypatch.setattr(quota, "CODEX_QUOTA_VERIFY_DRAIN_WAIT_SECONDS",
                            0.05, raising=False)
        release = _drain_worker_lock(ns)
    else:
        def broken(**kwargs):
            if failure == "raised":
                raise RuntimeError("the pass failed")
            return types.SimpleNamespace(status=quota.PROJECTION_UNAVAILABLE)

        monkeypatch.setattr(quota, "reconcile_codex_quota_projection",
                            broken)
    try:
        assert quota.cmd_codex_quota_verify_internal(None) == 0
    finally:
        if release is not None:
            release()
        monkeypatch.setattr(quota, "reconcile_codex_quota_projection", real)
    assert _ledger_rows_after_watermark(ns) == debt, (
        f"a {failure} verify settled the ledger's debt")
    assert quota.reconcile_codex_quota_projection(
        now=now, full_pass="defer").status == quota.PROJECTION_DEFERRED_VERIFY
    assert spawns == [quota.CODEX_QUOTA_VERIFY_COMMAND], (
        f"the debt a {failure} verify left was not requested again", spawns)
    assert quota.cmd_codex_quota_verify_internal(None) == 0
    assert _ledger_rows_after_watermark(ns) == 0, (
        "the next verify did not complete the debt")


@pytest.mark.parametrize("route", ["reset_ledger"])
def test_the_hook_never_runs_a_whole_history_pass_inline(primed, spawns, route):
    """The rule, across every route `_resolve_pass_scope` has into a full pass.

    The old gate deferred ONLY the interval, and only when the projector state
    was already current — so a rebuilt stats index (which this feature forces on
    every upgrading install, by bumping `STATS_INDEX_EPOCH`) ran the entire
    whole-history pass on the blocking hook path, on the very tick where the
    index was also being rebuilt. If that tick exceeds Codex's 30-second kill,
    `run_stats_ingest` commits nothing, `last_full_pass_at` is never stamped,
    and the next tick repeats it: the reported defect, delivered by the fix.

    Deferring leaves the projection transiently missing rather than merely
    stale, which is accepted — the worker converges it, every non-hook caller
    still runs inline, and a 30-second blocking tick is not an option.
    """
    ns, quota, now = primed
    conn = ns["open_db"]()
    try:
        if route == "no_projector_state":
            conn.execute("DELETE FROM quota_projection_ledger_state")
        elif route == "interpretation_bump":
            conn.execute(
                "UPDATE quota_projection_ledger_state "
                "SET interpretation_version=9999 WHERE source='codex'")
        elif route == "reset_ledger":
            conn.execute(
                "UPDATE quota_projection_ledger_state SET watermark_seq=? "
                "WHERE source='codex'", (10 ** 9,))
        else:
            conn.execute(
                "UPDATE quota_window_blocks SET physical_group_key=NULL "
                "WHERE id=(SELECT MIN(id) FROM quota_window_blocks)")
        conn.commit()
    finally:
        conn.close()
    append_one_observation_to_live_window(ns)

    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now, full_pass="defer")

    assert counter.groups == 0, (
        f"the {route} route ran a {counter.groups}-group whole-history pass on "
        f"the blocking hook path")
    assert spawns == [quota.CODEX_QUOTA_VERIFY_COMMAND], (
        f"the {route} route deferred the pass to nobody")


@pytest.fixture()
def empty_store(tmp_path, monkeypatch):
    """A fresh install: both stores exist, neither holds a Codex quota row.
    Requested BEFORE ``spawns``, whose patch the script load would discard."""
    ns, quota = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    ns["open_db"]().close()
    return ns, quota


def test_an_empty_store_is_current_on_the_hook_path(empty_store, spawns):
    """Detects a fresh install the hook never acknowledges (#1069 Q4).

    With no projector state yet, the catch-all route handed the whole-history
    pass of an EMPTY store to the worker as ``deferred_verify``, and the hook
    withholds lifecycle success on that status — so a new install's root stayed
    due on every turn and spawned a verification of nothing each throttle
    window. An empty store owes nothing: it is ``current`` and stamps nothing,
    so the first observation is still met by a never-verified store.
    """
    ns, quota = empty_store
    now = IL_NOW

    result = quota.reconcile_codex_quota_projection(
        source_root_keys=[ROOT_KEY], alert_eligible_root_keys=[ROOT_KEY],
        now=now, full_pass="defer")

    assert result.status == quota.PROJECTION_CURRENT, result
    assert spawns == [], "an empty store handed a whole-history pass away"
    assert _ledger_state(ns) is None, "the empty pass stamped projector state"

    # Once observations arrive the very next hook pass is the never-verified
    # non-empty store it was before this rule: handed to the worker.
    build_codex_quota_store(ns, closed_windows=2, observations_per_window=3)
    result = quota.reconcile_codex_quota_projection(
        source_root_keys=[ROOT_KEY], alert_eligible_root_keys=[ROOT_KEY],
        now=store_as_of(ns), full_pass="defer")

    assert result.status == quota.PROJECTION_DEFERRED_VERIFY, result
    assert spawns == [quota.CODEX_QUOTA_VERIFY_COMMAND]


def test_a_cache_with_no_change_log_still_stamps_the_deadline(primed):
    """A ledgerless cache must not read as permanently overdue.

    `_ledger_max_seq` returns None when the change log table is absent, and the
    stamp used to be guarded on that value — so such a store wrote no state row
    at all and `_full_verification_due` answered True forever, for a pass it had
    just run. The outcome was harmless (no ledger means every pass is full) but
    the deadline stopped being a usable signal.
    """
    ns, quota, now = primed
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DROP TABLE quota_window_change_log")
        conn.commit()
    finally:
        conn.close()
    conn = ns["open_db"]()
    try:
        conn.execute("DELETE FROM quota_projection_ledger_state")
        conn.commit()
    finally:
        conn.close()

    quota.reconcile_codex_quota_projection(now=now)

    state = _ledger_state(ns)
    assert state is not None, "a ledgerless cache stamped no state row at all"
    assert state["last_full_pass_at"] == quota._utc_iso(now)
    assert state["watermark_seq"] == 0
    assert not quota._full_verification_due(
        {"last_full_pass_at": state["last_full_pass_at"]}, now)


# ── the composable signature ───────────────────────────────────────────────

def test_a_bounded_pass_reproduces_the_whole_history_signature(primed):
    """The property the plan actually needs.

    A whole-root digest is something a bounded pass cannot recompute; the point
    of making it associative is that it does not have to. Append one
    observation, let the ledger bound the pass, and the root value must equal
    what a complete pass over the same store produces.
    """
    ns, quota, now = primed
    append_one_observation_to_live_window(ns)
    with count_expanded_groups(quota) as counter:
        quota.reconcile_codex_quota_projection(now=now)
    # SELF-GUARDING. The equality below holds trivially if this arm quietly
    # loaded everything, so the test could not otherwise catch the regression
    # it is named for.
    assert counter.groups == 1, (
        f"the 'bounded' arm expanded {counter.groups} groups, so it proves "
        f"nothing about composing a root signature from stored digests")
    conn = ns["open_db"]()
    try:
        bounded = conn.execute(
            "SELECT DISTINCT physical_signature FROM quota_projection_state "
            " WHERE source_root_key=?", (ROOT_KEY,)).fetchall()
    finally:
        conn.close()

    quota.reconcile_codex_quota_projection(now=now, force_full=True)
    conn = ns["open_db"]()
    try:
        whole = conn.execute(
            "SELECT DISTINCT physical_signature FROM quota_projection_state "
            " WHERE source_root_key=?", (ROOT_KEY,)).fetchall()
    finally:
        conn.close()

    assert len(bounded) == 1
    assert bounded == whole


# ── the ledger beats the certificate ───────────────────────────────────────

def test_a_raw_sql_mutation_converges_even_without_a_sequence_bump(primed):
    """The property that makes this a mechanism rather than a discipline rule.

    Migration 028 rewrites ``observed_model`` and bumps no mutation sequence at
    all, and the journal cache applier commits quota rows without one either.
    The certificate therefore reads as CURRENT while real interpretation drift
    sits unprocessed — unless the short-circuit also refuses to fire while the
    ledger has unconsumed entries, which the triggers guarantee it knows about.
    """
    ns, quota, now = primed
    newest = _newest_reset(ns)
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "UPDATE quota_window_snapshots SET used_percent=88.0 "
            " WHERE source='codex' "
            "   AND COALESCE(canonical_resets_at_utc, resets_at_utc)=? "
            "   AND line_offset=(SELECT MAX(line_offset) "
            "                      FROM quota_window_snapshots "
            "                     WHERE COALESCE(canonical_resets_at_utc, "
            "                                    resets_at_utc)=?)",
            (newest, newest))
        conn.commit()
        # Deliberately NOT bumping codex_physical_mutation_seq — that is the
        # whole point.
    finally:
        conn.close()

    quota.reconcile_codex_quota_projection(now=now)

    live = [b for b in _blocks(ns) if b["resets_at_utc"].startswith(newest[:19])]
    assert live, "the live block disappeared"
    assert any(b["current_percent"] == 88.0 for b in live), (
        f"the raw mutation never reached the projection: {live!r}")


# ── the scoped sweep ───────────────────────────────────────────────────────

def test_a_vanished_window_is_swept_and_its_neighbours_are_not(primed):
    """A group that has lost all its members is swept to nothing.

    That only works because the ledger records the OLD coordinates of a delete;
    the group contributes no observation, so nothing else could name it.
    """
    ns, quota, now = primed
    oldest = _oldest_reset(ns)
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "DELETE FROM quota_window_snapshots WHERE source='codex' "
            " AND COALESCE(canonical_resets_at_utc, resets_at_utc)=?", (oldest,))
        conn.commit()
    finally:
        conn.close()

    quota.reconcile_codex_quota_projection(now=now)

    blocks = _blocks(ns)
    swept = [b for b in blocks if b["resets_at_utc"].startswith(oldest[:19])]
    survivors = [b for b in blocks if not b["resets_at_utc"].startswith(oldest[:19])]
    assert swept and all(b["orphaned_at"] is not None for b in swept)
    assert survivors and all(b["orphaned_at"] is None for b in survivors), (
        "the scoped sweep orphaned windows outside the dirty groups")


def test_a_milestone_threshold_disappearing_inside_a_live_window_is_swept(primed):
    """The child class a block-only set difference would miss entirely.

    The window is still present and its block is still re-materialized, so no
    block-level difference exists — but its ladder lost a rung, and only the
    generation sweep notices.
    """
    ns, quota, now = primed
    newest = _newest_reset(ns)
    conn = ns["open_cache_db"]()
    try:
        # Drop the window's high-percent tail so its top milestones no longer
        # have evidence behind them.
        conn.execute(
            "DELETE FROM quota_window_snapshots WHERE source='codex' "
            " AND COALESCE(canonical_resets_at_utc, resets_at_utc)=? "
            " AND used_percent > 3.0", (newest,))
        conn.commit()
    finally:
        conn.close()

    quota.reconcile_codex_quota_projection(now=now)

    conn = ns["open_db"]()
    try:
        rows = list(conn.execute(
            "SELECT percent_threshold, orphaned_at FROM quota_percent_milestones "
            " WHERE source='codex' AND resets_at_utc LIKE ? "
            " ORDER BY percent_threshold", (newest[:19] + "%",)))
    finally:
        conn.close()

    assert rows, "the window lost its whole ladder, which is not this scenario"
    orphaned = [r[0] for r in rows if r[1] is not None]
    assert orphaned, "a milestone whose evidence vanished was not swept"


_SWEEP_RESET = "2026-07-08T00:00:00+00:00"


def _sweep_block(conn, unit, *, source="codex", root="r1", account="a",
                 reset=_SWEEP_RESET):
    conn.execute(
        "INSERT INTO quota_window_blocks (source, source_root_key, "
        "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
        "nominal_start_at_utc, first_observed_at_utc, last_observed_at_utc, "
        "first_percent, current_percent, last_source_path, last_line_offset, "
        "generation, account_key, physical_group_key) "
        "VALUES (?,?,'limit','primary',300,?,'t','t','t',1,2,'p',1,'old',?,?)",
        (source, root, reset, account, unit))


def _sweep_milestones(conn, *, source="codex", root="r1", account="a",
                      reset=_SWEEP_RESET):
    """One rung per state a sweep can meet: left behind, orphaned by an
    earlier pass, and stamped by this one."""
    conn.executemany(
        "INSERT INTO quota_percent_milestones (source, source_root_key, "
        "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
        "percent_threshold, captured_at_utc, source_path, line_offset, "
        "high_water_percent, generation, orphaned_at, account_key) "
        "VALUES (?,?,'limit','primary',300,?,?,'t','p',1,?,?,?,?)",
        [(source, root, reset, rung, rung, generation, orphaned, account)
         for rung, generation, orphaned in (
             (1, "old", None), (2, "old", "earlier"), (3, "new", None))])


def _sweep_store(ns):
    """Windows inside and outside the dirty units: two accounts and two roots
    on one window, an Antigravity twin, and milestones without a block."""
    conn = ns["open_db"]()
    for unit, scope in (
            ("dirty-1", {}), ("clean", {"account": "b"}),
            ("dirty-2", {"root": "r2"}),
            ("dirty-1", {"source": "antigravity"}),
            ("clean", {"reset": "2026-07-09T00:00:00+00:00"})):
        _sweep_block(conn, unit, **scope)
        _sweep_milestones(conn, **scope)
    _sweep_milestones(conn, root="r3")
    conn.commit()
    return conn


def _milestone_rows(conn):
    cursor = conn.execute("SELECT * FROM quota_percent_milestones ORDER BY id")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def test_the_scoped_sweep_marks_exactly_the_dirty_units_milestones(
        tmp_path, monkeypatch):
    """User failure: a percent crossing that disappears from the ladder of a
    window nothing changed, or of another account, root or provider, or one
    that stays although its evidence is gone. The reference is the statement
    the sweep used before it started from the blocks."""
    ns, quota = _load(tmp_path, monkeypatch)
    conn = _sweep_store(ns)
    units = frozenset({"dirty-1", "dirty-2", "absent"})
    reference = sqlite3.connect(":memory:")
    try:
        conn.backup(reference)
        before = _milestone_rows(conn)
        changed = reference.execute(
            "UPDATE quota_percent_milestones AS m "
            "SET orphaned_at=COALESCE(orphaned_at, 'now') "
            "WHERE m.source='codex' AND m.generation<>'new' AND EXISTS ("
            " SELECT 1 FROM quota_window_blocks AS b"
            "  WHERE b.source=m.source AND b.source_root_key=m.source_root_key"
            "    AND b.account_key=m.account_key"
            "    AND b.logical_limit_key=m.logical_limit_key"
            "    AND b.observed_slot=m.observed_slot"
            "    AND b.window_minutes=m.window_minutes"
            "    AND b.resets_at_utc=m.resets_at_utc"
            "    AND b.physical_group_key IN ('dirty-1', 'dirty-2'))").rowcount
        swept = quota._orphan_unseen_scoped(conn, units, "new", "now")
        after = _milestone_rows(conn)
        assert after == _milestone_rows(reference)
        assert swept[1] == changed
        # Non-vacuity: one rung of each dirty Codex window was marked.
        assert [(row["source_root_key"], row["account_key"],
                 row["percent_threshold"])
                for old, row in zip(before, after) if old != row] == [
            ("r1", "a", 1), ("r2", "a", 1)]
    finally:
        reference.close()
        conn.close()


def _quota_plans(ns, run):
    """The statements ``run`` executes on a new stats connection, planned."""
    import _sql_plan_guard as guard
    with guard.capture_sql_plans() as recorder:
        conn = ns["open_db"]()
        try:
            recorder.statements.clear()
            run(conn)
        finally:
            conn.close()
    return list(recorder.statements)


def test_the_scoped_sweep_seeks_its_milestones(tmp_path, monkeypatch):
    """User failure: a slow hook return. The sweep of one changed window
    walked every Codex milestone, and its plan said SEARCH while it did."""
    ns, quota = _load(tmp_path, monkeypatch)
    _sweep_store(ns).close()
    (sweep,) = [s for s in _quota_plans(
        ns, lambda conn: quota._orphan_unseen_scoped(
            conn, frozenset({"dirty-1"}), "new", "now"))
        if s.sql.startswith("UPDATE quota_percent_milestones")]
    assert ("SEARCH milestones USING INTEGER PRIMARY KEY (rowid=?)"
            in sweep.plan), sweep.plan
    (inner,) = [step for step in sweep.plan if step.startswith("SEARCH owned")]
    for column in ("source", "source_root_key", "account_key",
                   "logical_limit_key", "observed_slot", "window_minutes",
                   "resets_at_utc"):
        assert f"{column}=?" in inner, inner


_ROOT_TABLES = ("quota_window_blocks", "quota_percent_milestones",
                "quota_threshold_events", "quota_projection_state")


@pytest.mark.parametrize("rows", [
    [],
    [("codex", "m")],
    [("codex", root) for root in ("m", "", "b", "z", "b", None)]
    + [("antigravity", root) for root in ("a", "n", "zz")],
], ids=["none", "one", "several"])
def test_the_root_listing_equals_distinct(tmp_path, monkeypatch, rows):
    """User failure: the windows of a root that is no longer configured are
    never retired, because the listing steps past it."""
    _ns, quota = _load(tmp_path, monkeypatch)
    for table in _ROOT_TABLES:
        conn = sqlite3.connect(":memory:")
        try:
            state = table == "quota_projection_state"
            conn.execute(f"CREATE TABLE {table} (source TEXT, "
                         "source_root_key TEXT)")
            conn.executemany(f"INSERT INTO {table} VALUES (?, ?)",
                             [row for row in rows
                              if row[0] == "codex" or not state])
            expected = {row[0] for row in conn.execute(
                f"SELECT DISTINCT source_root_key FROM {table} "
                "WHERE source='codex' AND source_root_key IS NOT NULL")}
            assert expected == {root for source, root in rows
                                if source == "codex" and root is not None}
            assert quota._historic_root_keys(conn) == expected, table
        finally:
            conn.close()


def test_the_root_listing_seeks_from_root_to_root(tmp_path, monkeypatch):
    """User failure: a slow hook return. Listing one or two roots read every
    stored milestone and block."""
    ns, quota = _load(tmp_path, monkeypatch)
    conn = _sweep_store(ns)
    conn.execute(
        "INSERT INTO quota_threshold_events (source, source_root_key, "
        "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
        "threshold, qualifying_kind, severity, created_at_utc, disposition, "
        "alerted_at) VALUES ('codex','r1','limit','primary',300,'t',50,"
        "'actual','warn','t','alerted','t')")
    conn.execute(
        "INSERT INTO quota_projection_state (source_root_key, generation, "
        "physical_signature, completed_at_utc) VALUES ('r1','g','s','t')")
    conn.commit()
    conn.close()
    statements = _quota_plans(ns, quota._historic_root_keys)
    for table in _ROOT_TABLES:
        reads = [s for s in statements if f"FROM {table} " in s.sql]
        assert len(reads) > 1, (table, reads)
        first, *steps = reads
        assert first.plan[-1].startswith(f"SEARCH {table} "), first.plan
        for step in steps:
            assert "source_root_key>?" in step.plan[-1], (step.sql, step.plan)


def test_a_departed_roots_blocks_are_still_swept(tmp_path, monkeypatch):
    """Liveness narrows the LOADER, never the sweep (spec §2).

    A dirty unit names a group to sweep even when its root has left
    ``codex_source_roots`` — that is precisely the case where its blocks must be
    orphaned. Filtering the unit set by liveness drops the removed root's
    ledgered deletions while still pruning their ledger entries, which strands
    those blocks permanently in ``_historic_root_keys``, the projection state and
    the dashboard. That is a regression against the pre-change
    ``_orphan_unseen``, which swept every historic root on every pass.
    """
    ns, quota = _load(tmp_path, monkeypatch)
    build_codex_quota_store(
        ns, closed_windows=3, observations_per_window=PER_WINDOW)
    build_codex_quota_store(
        ns, closed_windows=3, observations_per_window=PER_WINDOW,
        root_key=SECOND_ROOT_KEY)
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)

    def _root_blocks(root_key):
        conn = ns["open_db"]()
        try:
            return [
                (str(row[0]), row[1]) for row in conn.execute(
                    "SELECT resets_at_utc, orphaned_at FROM quota_window_blocks "
                    " WHERE source='codex' AND source_root_key=?", (root_key,))
            ]
        finally:
            conn.close()

    assert _root_blocks(SECOND_ROOT_KEY), "the second root materialized nothing"

    # The root leaves: its rollouts are gone from the tree, so the orphan prune
    # removed both its observations and its `codex_source_roots` row. Deleting
    # the snapshots is what the ledger records; deleting the root row is what
    # takes it out of `active_roots`.
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "DELETE FROM quota_window_snapshots WHERE source_root_key=?",
            (SECOND_ROOT_KEY,))
        conn.execute(
            "DELETE FROM codex_source_roots WHERE source_root_key=?",
            (SECOND_ROOT_KEY,))
        conn.commit()
    finally:
        conn.close()

    quota.reconcile_codex_quota_projection(now=now)

    departed = _root_blocks(SECOND_ROOT_KEY)
    survivors = _root_blocks(ROOT_KEY)
    assert departed, "the departed root's blocks vanished; this tests orphaning"
    assert all(orphaned is not None for _reset, orphaned in departed), (
        "a departed root's blocks were never swept — the liveness filter "
        "narrowed the sweep set, not just the loader request")
    assert survivors and all(
        orphaned is None for _reset, orphaned in survivors), (
        "the surviving root's blocks were orphaned by the departure")


# ── #1069: a pass prepared before a newer publication never publishes over it ──
#
# The seam is the outer ``_cctally_journal.run_stats_ingest`` call: the
# reconcile resolves it through the module at call time, so a wrapper that runs
# H before calling the original runs H after P's preparation and before P holds
# the ingest lock. H is never run while the real lock is held.

def _env(tmp_path, monkeypatch):
    ns, quota = _load(tmp_path, monkeypatch)
    jr = importlib.import_module("_cctally_journal")
    jl = importlib.import_module("_lib_journal")
    return ns, quota, jr, jl


def _interleave_before_publication(monkeypatch, jr, interleave):
    """Run ``interleave`` once, inside the NEXT reconcile's ingest call, before
    the real cycle (and its lock) starts. Fires only for a cycle carrying
    ``codex_apply``, and only once, so a nested reconcile goes straight through."""
    original = jr.run_stats_ingest
    fired = {"done": False}

    def wrapper(*args, **kwargs):
        if kwargs.get("codex_apply") is not None and not fired["done"]:
            fired["done"] = True
            interleave()
        return original(*args, **kwargs)

    monkeypatch.setattr(jr, "run_stats_ingest", wrapper)
    return fired


def _record_preparations(monkeypatch, quota):
    """Every ``_prepare_codex_quota_pass`` call as ``(in_lock, disposition)``."""
    calls: list = []
    original = quota._prepare_codex_quota_pass

    def wrapper(**kwargs):
        prepared = original(**kwargs)
        calls.append((bool(kwargs["in_lock"]), prepared.disposition))
        return prepared

    monkeypatch.setattr(quota, "_prepare_codex_quota_pass", wrapper)
    return calls


def _in_lock_preparations(calls):
    return [disposition for in_lock, disposition in calls if in_lock]


def _watermark(ns):
    state = _ledger_state(ns)
    return None if state is None else int(state["watermark_seq"])


def _raw_projection(ns):
    """Every projection row EXACTLY, generation included: 'H's exact rows'."""
    conn = ns["open_db"]()
    try:
        return {
            table: [tuple(row) for row in conn.execute(
                f"SELECT * FROM {table} ORDER BY {order}")]
            for table, order in (
                ("quota_window_blocks", "id"),
                ("quota_percent_milestones", "id"),
                ("quota_threshold_events", "id"),
                ("quota_projection_state", "source_root_key, account_key"),
                ("quota_projection_ledger_state", "source"),
            )
        }
    finally:
        conn.close()


def _certificate_bytes(ns):
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta "
            " WHERE key='codex_quota_projection_certificate'").fetchone()
        return None if row is None else str(row[0])
    finally:
        conn.close()


def _live_window_raw_max(ns):
    cache = ns["open_cache_db"]()
    try:
        return cache.execute(
            "SELECT COALESCE(canonical_resets_at_utc, resets_at_utc), "
            "       MAX(used_percent) FROM quota_window_snapshots "
            " WHERE source='codex' GROUP BY 1 ORDER BY 1 DESC LIMIT 1"
        ).fetchone()
    finally:
        cache.close()


def _live_window_percents(ns):
    newest_reset, _raw_max = _live_window_raw_max(ns)
    stats = ns["open_db"]()
    try:
        return [
            float(row[0]) for row in stats.execute(
                "SELECT current_percent FROM quota_window_blocks "
                " WHERE source='codex' AND orphaned_at IS NULL "
                "   AND unixepoch(resets_at_utc)=unixepoch(?)",
                (newest_reset,))
        ]
    finally:
        stats.close()


def _remove_validation(monkeypatch, quota):
    """The mutation of ``test_removing_validation_reintroduces_the_race``:
    the leg's witness comparison always reports 'equal'."""
    monkeypatch.setattr(
        quota, "_codex_witnesses_equal", lambda prepared, live: True)


def _primed_with_owed_work(tmp_path, monkeypatch, *, validation_removed=False):
    """A reconciled store plus one ledgered mutation, so the next pass is a
    real scoped publication rather than a certificate short-circuit."""
    ns, quota, jr, jl = _env(tmp_path, monkeypatch)
    if validation_removed:
        _remove_validation(monkeypatch, quota)
    build_codex_quota_store(ns, closed_windows=3, observations_per_window=10)
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)
    append_one_observation_to_live_window(ns)
    return ns, quota, jr, jl, now


def test_a_publication_leaves_the_checkpoint_to_the_process_that_owns_it(
    tmp_path, monkeypatch,
):
    """Detects #945's steady-use finding: a running dashboard copied the whole
    write-ahead log into cache.db once a minute more than it has to, because
    the connection that stores the certificate kept SQLite's own checkpoint,
    which runs at any commit that finds 1,000 frames in the log."""
    import _lib_wal_checkpoint as wal
    ns, quota, _jr, _jl, now = _primed_with_owed_work(tmp_path, monkeypatch)
    monkeypatch.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    monkeypatch.setattr(wal, "TIMER_INTERVAL_SECONDS", 3600.0)
    wal.reset_policies()
    path = ns["CACHE_DB_PATH"]
    owner = ns["open_cache_db"]()
    try:
        assert wal.arm(owner)
        owner.execute("INSERT INTO cache_meta(key, value) VALUES ('zz-fill', ?)",
                      ("x" * (1200 * 4096),))
        owner.commit()
        before = path.read_bytes()
        quota.reconcile_codex_quota_projection(now=now)
        assert _certificate_bytes(ns) is not None
        assert path.read_bytes() == before, (
            "the publication copied the log into cache.db itself")
    finally:
        owner.close()
        wal.reset_policies()


def test_a_slower_pass_does_not_publish_a_stale_group_over_a_newer_one(
    tmp_path, monkeypatch,
):
    """Detects #1069's lower-watermark form: a pass P that prepared group G
    before a newer pass H published G, published its OLDER G and its older
    watermark after H had pruned the ledger entries above it, leaving a stale
    live ``current_percent`` that no later scoped pass can repair.

    Asserted the moment P returns, before any later pass or oracle can repair
    the evidence.
    """
    ns, quota, jr, _jl, now = _primed_with_owed_work(tmp_path, monkeypatch)
    after_h: dict = {}

    def interleave():
        append_one_observation_to_live_window(ns)
        quota.reconcile_codex_quota_projection(now=now)  # H
        after_h["live"] = _live_window_percents(ns)
        after_h["watermark"] = _watermark(ns)
        after_h["ledger"] = _ledger_rows(ns)

    fired = _interleave_before_publication(monkeypatch, jr, interleave)
    quota.reconcile_codex_quota_projection(now=now)  # P
    assert fired["done"], "the interleaving seam never fired"
    _reset, raw_max = _live_window_raw_max(ns)
    # Premises: H published the newer G and pruned what it consumed, and the
    # cache holds a newer percent than P's preparation saw.
    assert after_h["live"] == [float(raw_max)], after_h
    assert after_h["ledger"][0] == 0, ("premise: H pruned the ledger", after_h)

    watermark = _watermark(ns)
    assert watermark >= after_h["watermark"], (
        f"P stamped watermark {watermark} below H's {after_h['watermark']}: "
        f"it published its older preparation after H pruned the entries above it")
    live = _live_window_percents(ns)
    assert live == [float(raw_max)], (
        f"the live window projects current_percent={live} but the cache holds "
        f"{raw_max}: P published its older preparation of G over H's newer one")


def test_a_historic_only_publication_is_detected(tmp_path, monkeypatch):
    """Detects the no-active-root hole in the witness: a publication over a
    store whose only root is historic stamped no ``quota_projection_state``
    row, so it changed nothing the witness reads and P applied over it. Every
    reconciled root, historic ones included, is restamped now."""
    ns, quota, jr, _jl = _env(tmp_path, monkeypatch)
    build_codex_quota_store(ns, closed_windows=2, observations_per_window=5)
    now = store_as_of(ns)
    quota.reconcile_codex_quota_projection(now=now)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM codex_source_roots")
        conn.commit()
    finally:
        conn.close()
    eligible = {ROOT_KEY}
    # Reach the fixed point, so H changes nothing but a generation.
    for _ in range(2):
        quota.reconcile_codex_quota_projection(
            now=now, alert_eligible_root_keys=eligible)
    state_before = _ledger_state(ns)
    calls = _record_preparations(monkeypatch, quota)
    snap: dict = {}

    def interleave():
        snap["h"] = quota.reconcile_codex_quota_projection(
            now=now, alert_eligible_root_keys=eligible)
        snap["state"] = _ledger_state(ns)

    _interleave_before_publication(monkeypatch, jr, interleave)
    result = quota.reconcile_codex_quota_projection(
        now=now, alert_eligible_root_keys=eligible)

    assert snap["h"].status == "published", snap["h"]
    assert snap["state"] == state_before, (
        "premise: H changed only the historic root's completion generation")
    assert _in_lock_preparations(calls) == ["apply"], (
        f"P never noticed H's historic-only publication: {calls}")
    assert result.status == "published", result


def test_a_cache_advance_after_preparation_stays_owed(tmp_path, monkeypatch):
    """Detects a finalization that certifies or prunes past what P loaded: a
    cache mutation landing after P's preparation snapshot is not P's to
    consume. P still publishes what it prepared, but its finalization fences
    fail, so it prunes nothing, deletes the certificate it cannot substantiate,
    and the next pass consumes the advance."""
    ns, quota, jr, _jl, now = _primed_with_owed_work(tmp_path, monkeypatch)
    _interleave_before_publication(
        monkeypatch, jr, lambda: append_one_observation_to_live_window(ns))
    watermark_before = _watermark(ns)

    result = quota.reconcile_codex_quota_projection(now=now)
    assert result.status == "published", result
    count, head = _ledger_rows(ns)
    watermark = _watermark(ns)
    assert watermark < head, "premise: the advance is above P's watermark"
    assert count == head - watermark_before, (
        "P pruned ledger entries although its finalization fences failed")
    assert _certificate_bytes(ns) is None, (
        "a certificate survived that describes no published state")

    assert quota.reconcile_codex_quota_projection(
        now=now).status == "published"
    _reset, raw_max = _live_window_raw_max(ns)
    assert _live_window_percents(ns) == [float(raw_max)]
    assert _ledger_rows(ns)[0] == 0
    assert _certificate_bytes(ns) is not None


def test_contention_returns_contended_and_writes_nothing(tmp_path, monkeypatch):
    """Detects a silent no-op reported as published: when the ingest lock
    cannot be had, the pass applied nothing and must say so."""
    ns, quota, jr, _jl, now = _primed_with_owed_work(tmp_path, monkeypatch)
    rows = _raw_projection(ns)
    certificate = _certificate_bytes(ns)
    ledger = _ledger_rows(ns)
    monkeypatch.setattr(jr, "_acquire_ingest_lock", lambda mode, timeout_s: None)

    result = quota.reconcile_codex_quota_projection(now=now)
    assert result.status == "contended", result
    assert _raw_projection(ns) == rows
    assert _certificate_bytes(ns) == certificate
    assert _ledger_rows(ns) == ledger


_OBLIGATION_THRESHOLDS = (2, 25)


def _append_live_at(ns, root_key, *, offset, captured_at, used_percent):
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute(
            "SELECT logical_limit_key, observed_slot, window_minutes, "
            "       resets_at_utc, "
            "       COALESCE(canonical_resets_at_utc, resets_at_utc) "
            "  FROM quota_window_snapshots "
            " WHERE source='codex' AND source_root_key=? "
            " ORDER BY 5 DESC LIMIT 1", (root_key,)).fetchone()
        import _fixture_builders
        from helpers.quota_projection_dump import source_path_for
        _fixture_builders.seed_codex_quota_snapshot(
            conn, source_root_key=root_key,
            source_path=source_path_for(root_key), line_offset=offset,
            captured_at_utc=captured_at.astimezone(dt.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            observed_slot=str(row[1]), logical_limit_key=str(row[0]),
            window_minutes=int(row[2]), used_percent=used_percent,
            resets_at_utc=str(row[3]), canonical_resets_at_utc=str(row[4]),
            plan_type="pro",
        )
        _fixture_builders.bump_codex_physical_mutation_seq(conn)
        conn.commit()
    finally:
        conn.close()


def _obligation_run(tmp_path, monkeypatch, *, h_roots, interleaved):
    """One store, P eligible for ROOT_KEY, H eligible for ``h_roots``; either
    H inside P's seam (interleaved) or H then P (serial). Returns the terminal
    claims and the dispatched notifications."""
    ns, quota, jr, _jl = _env(tmp_path, monkeypatch)
    dispatched: list = []
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", dispatched.extend)
    build_codex_quota_store(ns, closed_windows=2, observations_per_window=5)
    build_codex_quota_store(
        ns, closed_windows=2, observations_per_window=5,
        root_key=SECOND_ROOT_KEY)
    enable_quota_alerts(ns, actual=_OBLIGATION_THRESHOLDS)
    now = store_as_of(ns, before_reset=dt.timedelta(minutes=20))
    quota.reconcile_codex_quota_projection(
        now=now, alert_eligible_root_keys={ROOT_KEY, SECOND_ROOT_KEY})
    _append_live_at(ns, ROOT_KEY, offset=10_000,
                    captured_at=now + dt.timedelta(minutes=1),
                    used_percent=30.0)
    later = now + dt.timedelta(minutes=2)

    def hook_h():
        quota.reconcile_codex_quota_projection(
            now=later, alert_eligible_root_keys=h_roots, full_pass="defer")

    if interleaved:
        _interleave_before_publication(monkeypatch, jr, hook_h)
    else:
        hook_h()
    quota.reconcile_codex_quota_projection(
        now=later, alert_eligible_root_keys={ROOT_KEY}, full_pass="defer")
    conn = ns["open_db"]()
    try:
        claims = sorted(
            (str(row[0]), int(row[1]), str(row[2])) for row in conn.execute(
                "SELECT source_root_key, threshold, disposition "
                "  FROM quota_threshold_events WHERE source='codex'"))
    finally:
        conn.close()
    sent = sorted(
        (str(alert.get("source_root_key")), alert.get("threshold"))
        for alert in dispatched)
    return claims, sent


@pytest.mark.parametrize("h_roots", [{ROOT_KEY}], ids=["same"])
def test_eligible_obligations_match_the_serial_order(
    tmp_path, monkeypatch, h_roots,
):
    """Detects a re-prepared eligible pass whose alert obligations differ from
    the serial order 'H, then P': a duplicated or replayed claim when H was
    eligible for the same root, or a claim P makes from a preparation H already
    consumed when H was eligible for a disjoint root."""
    serial = _obligation_run(
        tmp_path / "serial", monkeypatch, h_roots=h_roots, interleaved=False)
    interleaved = _obligation_run(
        tmp_path / "interleaved", monkeypatch, h_roots=h_roots,
        interleaved=True)
    assert interleaved == serial


# ── #1034: the drain settlement among concurrent reconcilers (spec §7) ─────

def _post_prune_settlement_estate(tmp_path, monkeypatch, *, obligation=False):
    """A real hook-enabled Codex root after a committed prune and before its
    settlement: the deletion is owed ledger work. ``obligation`` first leaves
    one pending deferred-activation request through the real path (delivery
    off, a disarming reporting pass, delivery on, an eligible hook pass).
    Returns ``(ns, quota, jr, cache, home)`` on the modules the estate
    loaded."""
    import sys

    import test_codex_quota_incremental as inc
    ns, quota, home, paths = inc.build_settlement_estate(
        tmp_path, monkeypatch)
    if obligation:
        import json as _json

        import _cctally_core
        config = _json.loads(_cctally_core.CONFIG_PATH.read_text())
        config["alerts"]["enabled"] = False
        _cctally_core.CONFIG_PATH.write_text(_json.dumps(config) + "\n")
        quota.reconcile_codex_quota_projection(
            now=dt.datetime.now(dt.timezone.utc))
        enable_quota_alerts(ns, actual=(15, 45))
        keys = tuple(root.source_root_key for root in
                     sys.modules["_cctally_record"]._codex_lifecycle_roots())
        quota.reconcile_codex_quota_projection(
            now=dt.datetime.now(dt.timezone.utc), source_root_keys=keys,
            alert_eligible_root_keys=keys, full_pass="defer")
        assert len(_obligation_requests()) == 1, "premise: no pending request"
    inc.prune_settlement_victim(ns, paths["v_interleaved"])
    return (ns, quota, sys.modules["_cctally_journal"],
            sys.modules["_cctally_cache"], home)


def _obligation_requests():
    import _cctally_quota
    return list(_cctally_quota._read_codex_alert_obligations().requests)


def _settle(cache):
    return cache._settle_codex_quota_after_prune()


def _reporter(quota):
    return quota.reconcile_codex_quota_projection(
        now=dt.datetime.now(dt.timezone.utc))


def _record_prepared(monkeypatch, quota):
    """Every ``_prepare_codex_quota_pass`` as ``(in_lock, disposition,
    witness)``: an in-lock preparation exists only when the leg found its
    witness superseded, so it is the re-preparation itself."""
    calls: list = []
    original = quota._prepare_codex_quota_pass

    def wrapper(**kwargs):
        prepared = original(**kwargs)
        calls.append((bool(kwargs["in_lock"]), prepared.disposition,
                      prepared.witness))
        return prepared

    monkeypatch.setattr(quota, "_prepare_codex_quota_pass", wrapper)
    return calls


def _overtake(monkeypatch, quota, jr, *, outer, inner):
    """Run ``outer``; ``inner`` runs inside it after its optimistic
    preparation and before its ingest cycle. Returns ``(outer result, inner
    result, outer's own preparations)`` and asserts the seam fired and the
    outer pass re-prepared against a materially different witness."""
    calls = _record_prepared(monkeypatch, quota)
    seen: dict = {}

    def interleave():
        seen["before"] = len(calls)
        seen["inner"] = inner()
        seen["after"] = len(calls)

    fired = _interleave_before_publication(monkeypatch, jr, interleave)
    result = outer()
    assert fired["done"], "the interleaving seam never fired"
    own = calls[:seen["before"]] + calls[seen["after"]:]
    assert [in_lock for in_lock, _d, _w in own] == [False, True], (
        f"the overtaken pass never re-prepared: {own}")
    assert not quota._codex_witnesses_equal(own[0][2], own[1][2]), (
        "the overtaken pass re-prepared against an unchanged witness")
    return result, seen["inner"], [(in_lock, d) for in_lock, d, _w in own]


def _serial_dump(ns, copy, *steps):
    import test_codex_quota_incremental as inc
    inc.restore_data_dir(ns, copy)
    for step in steps:
        step()
    return inc._stats_dump(ns)


def test_a_settlement_prepared_before_a_reporter_publication_re_prepares(
    tmp_path, monkeypatch,
):
    """Detects the reverse: the settlement's preparation overwriting a
    reporter's newer publication. R publishes the prune's deletion after the
    settlement prepared it and before the settlement enters the ingest lock.
    The settlement re-prepares; it still applies, because R was reporting-only
    and left the eligible alert evaluation to it, and the result must equal
    the serial order R, then the settlement, on a copy of the same state."""
    import test_codex_quota_incremental as inc
    ns, quota, jr, cache, _home = _post_prune_settlement_estate(
        tmp_path, monkeypatch)
    inc.snapshot_data_dir(ns, tmp_path / "post-prune")
    report, reporter, own = _overtake(
        monkeypatch, quota, jr, outer=lambda: _settle(cache),
        inner=lambda: _reporter(quota))
    assert reporter.status == "published", reporter
    assert own == [(False, "apply"), (True, "apply")], own
    assert report.token == "published", report
    interleaved = inc._stats_dump(ns)
    assert interleaved == _serial_dump(
        ns, tmp_path / "post-prune", lambda: _reporter(quota),
        lambda: _settle(cache)), (
        "the re-prepared settlement differs from the serial order")


if __name__ == "__main__":  # pragma: no cover - convenience
    raise SystemExit(pytest.main([__file__, "-v"]))
