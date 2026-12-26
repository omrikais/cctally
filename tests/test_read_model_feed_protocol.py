"""Owner side of the 054 feed protocol (#862 T5, spec §5.1, §5.5, §5.6).

Every case runs the real owner module against a store the real migrations
built (``open_cache_db``), with base rows written by real statements so the
054 triggers write the feed. Projection maintenance is the applier's job
(I3), so a small test-only applier stands in for it: one contribution per
entry, ``input_tokens`` times a weight its ``session_files`` row decides,
versioned exactly as the seam documents. A served projection is compared
with the same value computed from the base rows, and a duplicate
contribution fails the read outright.

Detects: an owner phase that arms before ``user_version >= 54``, trusts
events fed before arming, marks Codex ready without completion evidence,
leaves a crashed writer's marker in place, or leaves a count unseeded; a
projector that applies an event twice after a response lost at any commit
(apply, page, stage, scope chunk, promote) or after a crash before one; a
fence that accepts a stale lease, epoch, incarnation, page position, floor,
marker or arm key; a bootstrap whose replay double-counts or drops a row
written between pages; a versioned application that shows a half-applied
state or touches projection rows when it promotes; a cutoff that leaves an
overtaken consumer live, re-mints the epoch, overtakes a consumer of another
kernel or digest that kept up, or lets the overtaken generation be served at
the new head; pruning never run without a dashboard, or one that drops an
expired consumer's events before the cutoff; a stale owner writing after a
takeover; a generation collected under a live reader, a reader admitted
between collection batches, a dead pid's lease blocking collection, an older
digest's generation kept, or superseded generations and closed versions never
collected by the owner tick; an owner tick whose exception escapes, or that
retries a deterministic applier failure forever; an owner-phase capture
that commits past any of its four limits; and (the 054 trigger cases that run
the cache writer or the owner) a guarded upsert fed wrongly either way, or
alias counts that the arming seed or a Codex clear leaves disagreeing with
the groups.
"""
from __future__ import annotations

import collections
import datetime as dt
import itertools
import math
import os
import shutil
import sqlite3
import sys
import threading
import time

import pytest

from conftest import load_script, redirect_paths


BIG = dict(max_rows=512, max_bytes=1 << 20, max_ms=60_000)
TOY_DDL = (
    "CREATE TABLE IF NOT EXISTS toy_contrib (generation INTEGER NOT NULL,"
    " entry_id INTEGER NOT NULL, path TEXT NOT NULL, tokens INTEGER NOT NULL,"
    " v_from INTEGER NOT NULL, v_to INTEGER)")
_SERIAL = itertools.count(1)


# ── store and applier ───────────────────────────────────────────────────────

@pytest.fixture
def world(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    import _cctally_core
    import _cctally_db
    import _cctally_read_model_owner as owner
    path = str(_cctally_core.CACHE_DB_PATH)
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    owner.register_applier(None)
    owner._FENCES.clear()
    monkeypatch.setattr(owner, "_CATCH_UP_PENDING", [False], raising=False)
    yield {"ns": ns, "db": _cctally_db, "owner": owner, "path": path,
           "mp": monkeypatch, "tmp": tmp_path}
    while _OPEN:
        _OPEN.pop().close()
    for prepared in list(getattr(owner, "_PAGE_PREPARERS", {})):
        owner._drop_page_preparer(prepared)
    owner.register_applier(None)
    owner._FENCES.clear()


_OPEN = []


def _wide_handoff_d4(mp, owner, max_ms=5000.0):
    """Give the step-2 handoff, and only the handoff, a D4 time of
    ``max_ms``: ``test_snapshot_bounded_work._rm_wide_handoff_d4`` (#1135).
    A test whose subject is not the 50 ms wall-clock D4 time (a racing
    writer's pause inside the flock, an injected refusal, the frames and
    checkpoints around the pin) would otherwise fail by host load: a loaded
    host overruns that time and the product refuses the handoff by design.
    The projector's own budget keeps the real time."""
    _bounded_work()._rm_wide_handoff_d4(mp, owner, max_ms)


def _connect(path):
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    conn.execute(TOY_DDL)
    _OPEN.append(conn)
    return conn


def _clone(world, name):
    dest = world["tmp"] / name
    dest.mkdir()
    target = dest / "cache.db"
    shutil.copyfile(world["path"], target)
    return str(target)


def _weight(conn, path):
    row = conn.execute("SELECT account_key FROM session_files WHERE path = ?",
                       (path,)).fetchone()
    return 2 if row is not None and row[0] == "double" else 1


def _file(conn, path, account=None):
    conn.execute(
        "INSERT INTO session_files (path, size_bytes, mtime_ns,"
        " last_byte_offset, last_ingested_at, account_key)"
        " VALUES (?, 0, 0, 0, 't', ?) ON CONFLICT(path) DO UPDATE"
        " SET account_key = excluded.account_key", (path, account))


def _entry(conn, path, tokens):
    n = next(_SERIAL)
    return conn.execute(
        "INSERT INTO session_entries (source_path, line_offset, timestamp_utc,"
        " model, msg_id, req_id, input_tokens, output_tokens)"
        " VALUES (?, ?, '2026-03-01T00:00:00Z', 'claude-x', ?, ?, ?, 1)",
        (path, n, f"m{n}", f"r{n}", tokens)).lastrowid


def _oracle(conn):
    return {eid: tokens * _weight(conn, path) for eid, path, tokens in
            conn.execute("SELECT id, source_path, input_tokens"
                         " FROM session_entries")}


def _projection(conn, generation, at):
    out = {}
    for eid, tokens in conn.execute(
            "SELECT entry_id, tokens FROM toy_contrib WHERE generation = ?"
            " AND v_from <= ? AND (v_to IS NULL OR v_to > ?)",
            (generation, at, at)):
        assert eid not in out, f"entry {eid} contributes twice"
        out[eid] = tokens
    return out


def _served(owner, conn):
    generation = owner.serving_generation(conn, "claude")
    assert generation is not None
    return _projection(conn, generation.generation,
                       generation.applied_seq), generation


class _Crash(BaseException):
    """The process dying mid-transaction (not an applier error)."""


class Toy:
    """The seam's contract on one table (module docstring)."""

    def __init__(self, owner, *, scope_pending=False):
        self.o = owner
        self.scope_pending = scope_pending
        self.calls = []
        self.fail_once = False
        self.fail_with: BaseException = _Crash("crash before commit")
        self.extra_writes = 0

    def _gen(self, conn):
        generation = self.o.applying_generation()
        applied = conn.execute(
            "SELECT applied_seq FROM read_model_generations"
            " WHERE generation = ?", (generation,)).fetchone()[0]
        return generation, applied

    def _retract(self, conn, generation, applied, eid, version_at):
        if version_at is None:
            return conn.execute(
                "DELETE FROM toy_contrib WHERE generation = ? AND entry_id = ?"
                " AND v_to IS NULL", (generation, eid)).rowcount
        n = conn.execute(
            "DELETE FROM toy_contrib WHERE generation = ? AND entry_id = ?"
            " AND v_to IS NULL AND v_from > ?",
            (generation, eid, applied)).rowcount
        return n + conn.execute(
            "UPDATE toy_contrib SET v_to = ? WHERE generation = ?"
            " AND entry_id = ? AND v_to IS NULL AND v_from <= ?",
            (version_at, generation, eid, applied)).rowcount

    def _install(self, conn, generation, eid, path, tokens, version_at):
        conn.execute(
            "INSERT INTO toy_contrib VALUES (?, ?, ?, ?, ?, NULL)",
            (generation, eid, path, tokens * _weight(conn, path),
             0 if version_at is None else version_at))
        return 1

    def _refresh(self, conn, generation, applied, eid, version_at):
        n = self._retract(conn, generation, applied, eid, version_at)
        row = conn.execute(
            "SELECT source_path, input_tokens FROM session_entries"
            " WHERE id = ?", (eid,)).fetchone()
        if row is not None:
            n += self._install(conn, generation, eid, row[0], row[1],
                               version_at)
        return n

    def apply_events(self, conn, provider, events, *, version_at):
        generation, applied = self._gen(conn)
        self.calls.append(("apply", version_at))
        if self.fail_once:
            self.fail_once = False
            raise self.fail_with
        n = 0
        pending = []
        for event in events:
            if event.source_table == "session_entries":
                if event.old is not None and event.apply_old:
                    n += self._retract(conn, generation, applied,
                                       event.old_row_id, version_at)
                if event.new is not None and event.apply_new:
                    n += self._install(conn, generation, event.row_id,
                                       event.new["source_path"],
                                       event.new["input_tokens"], version_at)
            elif event.source_table == "session_files":
                paths = set()
                if event.old is not None and event.apply_old:
                    paths.add(event.old["path"])
                if event.new is not None and event.apply_new:
                    paths.add(event.new["path"])
                for path in sorted(paths):
                    if self.scope_pending:
                        pending.append(self.o.ScopeRef("path", path))
                        continue
                    for (eid,) in conn.execute(
                            "SELECT entry_id FROM toy_contrib WHERE"
                            " generation = ? AND path = ? AND v_to IS NULL",
                            (generation, path)).fetchall():
                        n += self._refresh(conn, generation, applied, eid,
                                           version_at)
        return self.o.ApplyStats(rows_written=n + self.extra_writes,
                                 scopes_pending=tuple(pending))

    def bootstrap_page(self, conn, provider, relation, lo_id, hi_id, *,
                       generation_id):
        assert self.o.applying_generation() == generation_id
        self.calls.append(("page", lo_id, hi_id))
        n = 0
        for eid, path, tokens in conn.execute(
                "SELECT id, source_path, input_tokens FROM session_entries"
                " WHERE id BETWEEN ? AND ?", (lo_id, hi_id)).fetchall():
            n += self._install(conn, generation_id, eid, path, tokens, None)
        return self.o.ApplyStats(rows_written=n)

    def recompute_scope_chunk(self, conn, provider, scope_kind, scope_key,
                              lo_id, hi_id, *, version_at):
        generation, applied = self._gen(conn)
        self.calls.append(("chunk", scope_key, lo_id, hi_id, version_at))
        ids = {row[0] for row in conn.execute(
            "SELECT entry_id FROM toy_contrib WHERE generation = ?"
            " AND path = ? AND entry_id BETWEEN ? AND ? AND v_to IS NULL",
            (generation, scope_key, lo_id, hi_id))}
        ids |= {row[0] for row in conn.execute(
            "SELECT id FROM session_entries WHERE source_path = ?"
            " AND id BETWEEN ? AND ?", (scope_key, lo_id, hi_id))}
        n = 0
        for eid in sorted(ids):
            n += self._refresh(conn, generation, applied, eid, version_at)
        return self.o.ApplyStats(rows_written=n)

    def event_scopes(self, provider, event):
        def scopes(image, column):
            return [] if image is None else [
                self.o.ScopeRef("path", image[column])]
        column = ("source_path" if event.source_table == "session_entries"
                  else "path")
        return scopes(event.old, column), scopes(event.new, column)

    def collect_versions(self, conn, provider, generation_id, through_seq, *,
                         limit):
        return conn.execute(
            "DELETE FROM toy_contrib WHERE rowid IN (SELECT rowid FROM"
            " toy_contrib WHERE generation = ? AND v_to IS NOT NULL"
            " AND v_to <= ? LIMIT ?)",
            (generation_id, through_seq, limit)).rowcount


def _arm(owner, conn, **kwargs):
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't') ON CONFLICT(key) DO NOTHING")
    return owner.arm_owner_phase(conn, **kwargs)


def _drive(owner, conn, applier, *, budget=None, now=None, holder=None):
    budget = budget or owner.TxBudget(**BIG)
    for _ in range(100):
        progress = owner.run_projector(
            conn, "claude", budget=budget, applier=applier, now=now,
            holder=holder, tick_deadline=time.monotonic() + 30)
        if progress.state != "working":
            return progress
    raise AssertionError("projector never caught up")


def _hook_commits(monkeypatch, owner, fn):
    original = owner._Tx.commit
    count = {"n": 0}

    def commit(self):
        original(self)
        count["n"] += 1
        fn(count["n"], self.conn)

    monkeypatch.setattr(owner._Tx, "commit", commit)
    return count


def _consumer(conn, name=None):
    sql = ("SELECT name, acknowledged_seq, staged_through_seq, page_seq,"
           " state, lease_token, lease_owner FROM accounting_feed_consumers")
    if name is None:
        return conn.execute(sql).fetchall()
    return conn.execute(sql + " WHERE name = ?", (name,)).fetchone()


def _feed_state(conn, provider="claude"):
    return conn.execute(
        "SELECT feed_epoch, head_seq, floor_seq FROM accounting_feed_state"
        " WHERE provider = ?", (provider,)).fetchone()


def _seed_two_paths(conn):
    _file(conn, "a")
    _file(conn, "b")
    for path, tokens in (("a", 1), ("a", 2), ("a", 3), ("b", 5), ("b", 7)):
        _entry(conn, path, tokens)


def _live_other_holder(db):
    pid = os.getppid()
    return f"{pid}:{db._process_start_identity(pid) or 'unknown'}"


# ── the owner phase ─────────────────────────────────────────────────────────

def test_owner_phase_arms_with_readiness_counts_and_bootstrap(world):
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    assert conn.execute("SELECT COUNT(*) FROM accounting_change_feed"
                        ).fetchone()[0] == 0
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    conn.execute(f"PRAGMA user_version = {owner._migration_index() - 1}")
    assert _arm(owner, conn).armed is False
    assert not db.accounting_feed_armed(conn)
    conn.execute(f"PRAGMA user_version = {version}")
    # A writer that crashed between inserting and deleting its marker.
    conn.execute("INSERT INTO cache_meta (key, value) VALUES (?, '1')",
                 (db.ACCOUNTING_WRITER_MARKER_KEY,))
    conn.execute(
        "INSERT INTO codex_conversation_threads (conversation_key,"
        " source_root_key, native_thread_id, root_thread_id, source_path)"
        " VALUES ('c1', 'rk', 'n1', 'r1', '/a'), ('c2', 'rk', 'n1', 'r2', '/b')")

    report = _arm(owner, conn)

    assert report.armed and report.newly_armed
    # #1144 S1 §6.12: an admitted store arms Antigravity too (rebuilding
    # until its first complete walk); scheduling stays the work set's.
    assert dict(report.readiness) == {"claude": "ready",
                                      "codex": "rebuilding",
                                      "antigravity": "rebuilding"}
    assert conn.execute("SELECT 1 FROM cache_meta WHERE key = ?",
                        (db.ACCOUNTING_WRITER_MARKER_KEY,)).fetchone() is None
    for provider in ("claude", "codex"):
        _epoch, head, floor = _feed_state(conn, provider)
        assert floor == head
    for count_key, provider, sql in owner._count_sources():
        n, seeded = conn.execute(
            "SELECT n, seeded FROM read_model_counts WHERE count_key = ?",
            (count_key,)).fetchone()
        assert (n, seeded) == (conn.execute(sql).fetchone()[0], 1), count_key
    assert set(report.scheduled) == {"claude"}
    assert conn.execute(
        "SELECT state FROM read_model_generations WHERE generation = ?",
        (report.scheduled["claude"],)).fetchone()[0] == "bootstrap_pending"
    assert "arm" in report.lock_holds_ms
    # Ruling 1: alias counts are seeded in the arming transaction.
    assert conn.execute("SELECT kind, root_key, native_id, n"
                        " FROM codex_alias_count").fetchall() == [
        ("thread", "rk", "n1", 2)]
    again = _arm(owner, conn)
    assert (again.newly_armed, again.seeded, dict(again.scheduled)) == (
        False, (), {})


# ── bootstrap, steady state, versioned application ──────────────────────────

def test_bootstrap_replay_and_steady_state_match_the_base(world):
    owner = world["owner"]
    world["mp"].setattr(owner, "PAGE_IDS", 2)
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)

    def between(n, c):
        # Writes landing between pages and during the replay: an insert in
        # the tail, an update in a page not yet built, a delete in a built one.
        if n == 1:
            _entry(c, "b", 11)
            c.execute("UPDATE session_entries SET input_tokens = 40"
                      " WHERE id = 4")
        elif n == 2:
            c.execute("DELETE FROM session_entries WHERE id = 1")
        elif n == 4:
            _entry(c, "a", 13)

    _hook_commits(world["mp"], owner, between)
    progress = _drive(owner, conn, applier)
    assert progress.state == "caught_up"
    served, generation = _served(owner, conn)
    assert served == _oracle(conn)
    assert generation.applied_seq == _feed_state(conn)[1]
    assert any(call[0] == "page" for call in applier.calls)

    _entry(conn, "b", 17)
    conn.execute("UPDATE session_entries SET input_tokens = 9 WHERE id = 2")
    conn.execute("DELETE FROM session_entries WHERE id = 5")
    _file(conn, "b", "double")
    _drive(owner, conn, applier)
    served, generation = _served(owner, conn)
    assert served == _oracle(conn)
    assert generation.applied_seq == _feed_state(conn)[1]


class _VirtualClock:
    """The owner module's ``time`` with a ``monotonic`` the applier moves,
    so a transaction's lock hold is exactly the cost the test gives it."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def advance_ms(self, ms):
        self.now += ms / 1000.0

    def __getattr__(self, name):
        return getattr(time, name)


class _CostlyPages(Toy):
    """A bootstrap page whose lock hold grows with its rows."""

    def __init__(self, owner, clock, ms_per_row):
        super().__init__(owner)
        self.clock, self.ms_per_row = clock, ms_per_row

    def bootstrap_page(self, conn, provider, relation, lo_id, hi_id, *,
                       generation_id):
        stats = super().bootstrap_page(conn, provider, relation, lo_id, hi_id,
                                       generation_id=generation_id)
        self.clock.advance_ms(self.ms_per_row * stats.rows_written)
        return stats


def _drive_bootstrap(owner, conn, applier, budget):
    """Run the projector to caught_up, keeping every run's progress."""
    runs = []
    for _ in range(2000):
        runs.append(owner.run_projector(
            conn, "claude", budget=budget, applier=applier,
            tick_deadline=owner.time.monotonic() + 3600))
        if runs[-1].state != "working":
            return runs
    raise AssertionError("projector never caught up")


@pytest.mark.parametrize("ms_per_row,entries,gap", [
    (0.4, 600, 0), (0.4, 600, 5000), (80.0, 3, 0)])
def test_bootstrap_pages_hold_the_lock_within_d4_or_count_an_overrun(
        world, ms_per_row, entries, gap):
    """#862 M1 D2: at full size a 512-id bootstrap page held the writer lock
    159-173 ms against D4's 50 ms, and ``overruns`` stayed 0. A page sized by
    its measured cost stays within the budget (0.4 ms a row, the full-size
    Claude rate), also when a long run of deleted ids precedes the dense rows
    (the full-size ids are sparse: cheap empty pages must not grow the next
    page past what a dense one can afford); a single row dearer than the
    whole budget (80 ms) cannot, and every such committed page counts as an
    overrun."""
    owner = world["owner"]
    clock = _VirtualClock()
    world["mp"].setattr(owner, "time", clock)
    conn = _connect(world["path"])
    _file(conn, "a")
    for _ in range(gap):
        _entry(conn, "a", 3)
    conn.execute("DELETE FROM session_entries")
    for _ in range(entries):
        _entry(conn, "a", 3)
    _arm(owner, conn)
    applier = _CostlyPages(owner, clock, ms_per_row)
    budget = owner.TxBudget()

    runs = _drive_bootstrap(owner, conn, applier, budget)

    assert runs[-1].state == "caught_up"
    served, _generation = _served(owner, conn)
    assert served == _oracle(conn)
    pages = [call for call in applier.calls if call[0] == "page"]
    held = max(run.max_lock_hold_ms for run in runs)
    overruns = sum(run.overruns for run in runs)
    if ms_per_row * 1 <= budget.max_ms:
        assert held <= budget.max_ms
        assert overruns == 0
    else:
        assert held > budget.max_ms
        assert overruns >= len(pages) >= 1


#: D-TC1 (#862 fix round 2): the first page after a CPU-pacer pause runs the
#: same work per row 2.36 times more slowly than an ordinary page.
_POST_GAP_SLOWDOWN = 2.36


class _PostGapPages(_CostlyPages):
    """D-TC1's cost model: an ordinary page costs ``ms_per_row`` a row, every
    second one ``dear`` times that (rows vary in cost, so a page can measure
    dearer than the one its width was sized from), and the first page after
    a pacer pause ``_POST_GAP_SLOWDOWN`` times more. Records each page's
    ``(rows, hold_ms, after_gap)``."""

    def __init__(self, owner, clock, ms_per_row, *, dear=1.3):
        super().__init__(owner, clock, ms_per_row)
        self.dear = dear
        self.slow_next = False
        self.pages = []

    def bootstrap_page(self, conn, provider, relation, lo_id, hi_id, *,
                       generation_id):
        stats = Toy.bootstrap_page(self, conn, provider, relation, lo_id,
                                   hi_id, generation_id=generation_id)
        factor = self.dear if len(self.pages) % 2 else 1.0
        if self.slow_next:
            factor *= _POST_GAP_SLOWDOWN
        started = self.clock.now
        self.clock.advance_ms(self.ms_per_row * stats.rows_written * factor)
        # The hold as the owner's transaction measures it on this clock.
        hold = (self.clock.now - started) * 1000.0
        self.pages.append((stats.rows_written, hold, self.slow_next))
        self.slow_next = False
        return stats


def _pausing_pacer(world, clock, applier, *, every, pause_ms=251.0):
    """The owner's CPU pacer pausing ``pause_ms`` at every ``every``-th
    checkpoint between two fenced transactions (D-TC1: ``pace()`` p50
    251 ms from ``run_projector``'s checkpoint); ``every`` 0 never pauses."""
    import _lib_cpu_pacer
    calls = {"n": 0}

    def pace():
        calls["n"] += 1
        if every and calls["n"] % every == 0:
            clock.advance_ms(pause_ms)
            applier.slow_next = True
            return pause_ms / 1000.0
        return 0.0

    world["mp"].setattr(_lib_cpu_pacer, "pace", pace)
    return calls


def _gap_world(world, path, *, entries, every, ms_per_row=0.05):
    owner = world["owner"]
    clock = _VirtualClock()
    world["mp"].setattr(owner, "time", clock)
    conn = _connect(path)
    _file(conn, "a")
    for _ in range(entries):
        _entry(conn, "a", 3)
    _arm(owner, conn)
    applier = _PostGapPages(owner, clock, ms_per_row)
    _pausing_pacer(world, clock, applier, every=every)
    runs = _drive_bootstrap(owner, conn, applier, owner.TxBudget())
    assert runs[-1].state == "caught_up"
    return conn, applier, runs


def test_the_page_after_a_pacer_pause_stays_within_d4(world):
    """#862 T-C1 (D-TC1 Q1): in the dashboard 7-9 % of the bootstrap pages
    held the writer lock 50-255 ms, nearly all of them the first page after
    a CPU-pacer pause: that page runs 2.36 times more slowly per row, and its
    width was sized from the fast pages before the pause. Every page,
    including the post-pause ones, must stay within D4's 50 ms, and no page
    may count an overrun. Detects: a page width carried unchanged across an
    owner-thread gap."""
    owner = world["owner"]
    conn, applier, runs = _gap_world(world, world["path"], entries=4000,
                                     every=6)
    budget = owner.TxBudget()
    after_gap = [hold for _rows, hold, gap in applier.pages if gap]
    assert after_gap, "non-vacuity: some page followed a pacer pause"
    held = max(run.max_lock_hold_ms for run in runs)
    assert held <= budget.max_ms, (
        f"a page held the writer lock {held:.1f} ms against D4's "
        f"{budget.max_ms} ms", applier.pages)
    assert sum(run.overruns for run in runs) == 0
    served, _generation = _served(owner, conn)
    assert served == _oracle(conn)


def test_back_to_back_pages_size_from_the_previous_page_alone(world):
    """Preservation control for the T-C1 change: with no owner-thread gap
    between pages, each page's width is exactly what ``_next_page_width``
    gives from the previous page's width and measured hold, as before.
    Detects: a gap rule that also narrows the ordinary pages."""
    owner = world["owner"]
    conn, applier, _runs = _gap_world(world, world["path"], entries=4000,
                                      every=0)
    budget = owner.TxBudget()
    pages = applier.pages
    assert len(pages) > 4 and not any(gap for _r, _h, gap in pages)
    assert pages[0][0] == owner.PAGE_START_ROWS
    for (rows, hold, _gap), (nxt, _h, _g) in zip(pages, pages[1:-1]):
        assert nxt == owner._next_page_width(rows, hold, budget)


def _page_fence_coverage(conn):
    """Every page fence ``(lo, hi)`` of the bootstrapped relation."""
    return sorted(conn.execute(
        "SELECT lo_id, hi_id FROM read_model_fences WHERE kind = 'page'"
        " AND fence_key = 'session_entries'").fetchall())


def test_a_bootstrap_with_pacer_pauses_installs_the_same_projection(world):
    """Preservation control for the T-C1 change: a bootstrap whose pages are
    resized around pacer pauses installs exactly the projection rows of one
    without pauses, and in both every entry id lies in exactly one page
    fence. Detects: a resized page that skips or repeats ids, or records a
    fence wider than what it applied."""
    results = []
    for name, every in (("steady", 0), ("paused", 6)):
        conn, applier, _runs = _gap_world(
            world, _clone(world, name), entries=1500, every=every)
        rows = sorted(conn.execute(
            "SELECT generation, entry_id, path, tokens, v_from, v_to"
            " FROM toy_contrib").fetchall())
        fences = _page_fence_coverage(conn)
        ids = [eid for (eid,) in conn.execute(
            "SELECT id FROM session_entries ORDER BY id")]
        assert fences and ids
        for eid in ids:
            covering = [f for f in fences if f[0] <= eid <= f[1]]
            assert len(covering) == 1, (name, eid, covering)
        assert any(gap for _r, _h, gap in applier.pages) == bool(every)
        results.append(rows)
        conn.close()
    assert results[0] == results[1]
    assert results[0], "non-vacuity: the bootstrap installed rows"


# ── split bootstrap pages (§1 F1.6, F1.7) ───────────────────────────────────

def _oracle_world(world):
    """The real applier's world (``test_read_model_oracle``'s writers, driver
    and cold-truth check) on this module's store."""
    import _cctally_read_model_apply as apply
    import _lib_pricing
    import test_read_model_oracle as oracle
    conn = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
    _OPEN.append(conn)
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't'),"
        " ('dashboard_codex_full_walk_complete', 't')"
        " ON CONFLICT(key) DO NOTHING")
    model = sorted(_lib_pricing.current_pricing_snapshot().claude_pricing)[0]
    return oracle, {"owner": world["owner"], "apply": apply, "conn": conn,
                    "mp": world["mp"], "model": model, "path": world["path"]}


def _hooked_applier(*, page=None, events=None):
    """The real applier, with ``page(conn, provider, relation, lo, hi)``
    called after each bootstrap page's own work on the page's connection,
    and ``events(generation, events)`` before each event application."""
    import _cctally_read_model_apply as apply

    class Hooked(apply.ReadModelApplier):
        def bootstrap_page(self, conn, provider, relation, lo_id, hi_id, *,
                           generation_id):
            stats = super().bootstrap_page(conn, provider, relation, lo_id,
                                           hi_id, generation_id=generation_id)
            if page is not None:
                page(conn, provider, relation, lo_id, hi_id)
            return stats

        def apply_events(self, conn, provider, evs, *, version_at):
            if events is not None:
                events(owner_module().applying_generation(), evs)
            return super().apply_events(conn, provider, evs,
                                        version_at=version_at)

    return Hooked()


def owner_module():
    import _cctally_read_model_owner as owner
    return owner


def _split_estate(oracle, w, entries=6, provider="claude"):
    """``entries`` entries of one Claude session, or of one Codex
    conversation with its thread and file rows, in pages of two rows."""
    w["mp"].setattr(w["owner"], "PAGE_START_ROWS", 2)
    if provider == "codex":
        ids = []
        for k in range(2):
            path = f"/r/c{k}.jsonl"
            oracle.codex_thread(w, "root", f"c{k}", "native", path,
                                cwd="/w", root_thread=f"t{k}")
            oracle.codex_file(w, "root", path, "native")
            ids += [oracle.codex_entry(w, "root", path, f"c{k}", minute,
                                       10 + minute)
                    for minute in range(entries // 2)]
        return ids
    path = "/Users/u/.claude/projects/-p/a.jsonl"
    oracle.claude_file(w, path, session="s-a", project="/p")
    return [oracle.claude_entry(w, path, minute, 10 + minute)
            for minute in range(entries)]


def _page_state(conn, generation):
    """Everything a page installation writes: the consumer positions, the
    generation's fences and page progress, and its projection rows."""
    import test_read_model_oracle as oracle
    return (
        conn.execute("SELECT name, acknowledged_seq, staged_through_seq,"
                     " page_seq, lease_token FROM accounting_feed_consumers"
                     " ORDER BY name").fetchall(),
        conn.execute("SELECT kind, fence_key, lo_id, hi_id, fence_seq"
                     " FROM read_model_fences WHERE generation = ?"
                     " ORDER BY kind, fence_key, lo_id",
                     (generation,)).fetchall(),
        conn.execute("SELECT page_progress FROM read_model_generations"
                     " WHERE generation = ?", (generation,)).fetchone(),
        oracle.snapshot(conn, generation, 1 << 62))


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_bootstrap_page_holds_the_writer_lock_only_to_install(world,
                                                                provider):
    """#862 §1 F1.6 (M-FULL2 item 1, finding (b)): with F2.1's sizing, 12
    production-shape bootstrap pages still held the writer lock 51-66 ms
    while the owner thread ran 13-32 ms of CPU and other dashboard threads
    held the interpreter: the page's source reads and contribution
    preparation ran inside its ``BEGIN IMMEDIATE``, so every delay of the
    preparation was a writer-lock hold. A page whose preparation costs
    120 ms must still hold the lock within D4's 50 ms, count no overrun and
    install the cold truth, while the page's own time includes the
    preparation; for Codex, on each of its three relations. Detects: page
    preparation inside the writer transaction."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w, provider=provider)
    stall = 0.12
    pages = []

    def page(_conn, _provider, relation, lo, hi):
        pages.append((relation, lo, hi))
        time.sleep(stall)

    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    # The measured holds must be the pages' own. The bootstrap's ungated
    # transactions (the replay switch and the plain ``_Tx`` commits) run with
    # automatic collection enabled, and in file order a full collection
    # comes due around here (127-141 ms over ~175k objects on the runner,
    # #1175), so it could land inside one of those holds by chance (one
    # whole-file run recorded 174.4 ms). Collecting first resets the
    # generation counts; a page prepared inside its writer transaction
    # still holds the lock for the 120 ms preparation.
    import gc
    gc.collect()
    runs = []
    started = time.monotonic()
    for _ in range(50):
        runs.append(owner.run_projector(
            conn, provider, budget=owner.TxBudget(),
            tick_deadline=time.monotonic() + 30))
        if runs[-1].state != "working":
            break
    elapsed_ms = (time.monotonic() - started) * 1000.0

    assert runs[-1].state == "caught_up", runs[-1]
    assert len(pages) >= 2, "non-vacuity: the bootstrap ran several pages"
    assert {relation for relation, _lo, _hi in pages} == set(
        w["apply"].BOOTSTRAP_RELATIONS[provider])
    assert elapsed_ms >= len(pages) * stall * 1000.0, (
        "precondition: every page's time includes its preparation")
    held = max(run.max_lock_hold_ms for run in runs)
    assert held < owner.TxBudget().max_ms, (
        f"a page held the writer lock {held:.1f} ms with a "
        f"{stall * 1000:.0f} ms preparation (D4 {owner.TxBudget().max_ms} ms)")
    assert sum(run.overruns for run in runs) == 0
    oracle.assert_oracle(w, provider)


def test_a_change_after_a_page_capture_replays_against_the_captured_fence(
        world):
    """#862 §1 F1.7, the split's lease-intact case: a value committed on
    another connection after a page's source snapshot is captured and
    before the page installs. The page installs what it prepared, its
    stored ``F_page`` is the head its snapshot read (the capture head), and
    the change is replayed exactly once against that fence, so the result
    equals the cold truth. Detects: a page that holds the writer lock while
    it prepares (the change cannot commit), records the installation-time
    head as its fence (the change is never replayed), or replays it twice."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w)
    other = sqlite3.connect(world["path"], isolation_level=None, timeout=0.5)
    _OPEN.append(other)
    race, seen = {}, []

    def page(c, provider, _relation, lo, _hi):
        if race or lo == 1:
            return
        race["lo"] = lo
        race["capture"] = owner.feed_head(c, provider)
        race["generation"] = owner.applying_generation()
        try:
            other.execute("UPDATE session_entries SET input_tokens ="
                          " input_tokens + 1000 WHERE id = ?", (lo,))
        except sqlite3.OperationalError as exc:
            race["error"] = str(exc)
            return
        race["change"] = owner.feed_head(other, provider)

    def events(generation, evs):
        seen.extend((generation, e.seq, e.apply_old, e.apply_new)
                    for e in evs if e.source_table == "session_entries")

    owner.register_applier(_hooked_applier(page=page, events=events))
    owner.arm_owner_phase(conn)
    oracle.drive(w, "claude")

    assert "error" not in race, (
        "a change could not commit between the page's capture and its "
        "installation: the page prepared inside the writer lock", race)
    assert race["change"] == race["capture"] + 1
    generation = race["generation"]
    assert conn.execute(
        "SELECT fence_seq FROM read_model_fences WHERE generation = ?"
        " AND kind = 'page' AND fence_key = 'session_entries'"
        " AND lo_id = ?", (generation, race["lo"])).fetchone() == (
        race["capture"],)
    assert [s for s in seen if s[:2] == (generation, race["change"])] == [
        (generation, race["change"], True, True)], seen
    oracle.assert_oracle(w, "claude")


def test_a_takeover_between_capture_and_installation_installs_nothing(world):
    """#862 §1 F1.7, the split's lease-takeover case: between a page's
    capture and its installation another connection commits a row change
    and a successor takes the projector lease. The stale installer must
    change no contribution, fence or position; after a restart under the
    successor the page progresses atomically (every entry in exactly one
    page fence) and the result equals the cold truth. Detects: a prepared
    page installed under a lease it no longer holds, or a partial page."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    ids = _split_estate(oracle, w)
    other = sqlite3.connect(world["path"], isolation_level=None, timeout=0.5)
    _OPEN.append(other)
    race = {}

    def page(_c, provider, _relation, lo, _hi):
        if race or lo == 1:
            return
        race["lo"] = lo
        race["generation"] = owner.applying_generation()
        try:
            other.execute("UPDATE session_entries SET input_tokens ="
                          " input_tokens + 1000 WHERE id = ?", (lo,))
            owner.enrol(other, provider, owner.pricing_digest(provider))
        except sqlite3.OperationalError as exc:
            race["error"] = str(exc)
            return
        race["before"] = _page_state(other, race["generation"])

    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    # The stale installer runs under a holder no longer alive, so the
    # successor (this process) may take its lease.
    stale = owner.run_projector(
        conn, "claude", budget=owner.TxBudget(**BIG), holder="999999999:gone",
        tick_deadline=time.monotonic() + 30)

    assert "error" not in race, (
        "a change and a takeover could not commit between the page's "
        "capture and its installation", race)
    assert stale.state == "leased", stale
    assert _page_state(conn, race["generation"]) == race["before"]

    owner._FENCES.clear()
    oracle.drive(w, "claude")
    fences = conn.execute(
        "SELECT lo_id, hi_id FROM read_model_fences WHERE generation = ?"
        " AND kind = 'page' AND fence_key = 'session_entries'",
        (race["generation"],)).fetchall()
    for eid in ids:
        assert len([f for f in fences if f[0] <= eid <= f[1]]) == 1, (
            eid, fences)
    assert owner.active_generation(conn, "claude").generation == \
        race["generation"]
    oracle.assert_oracle(w, "claude")


def _relation_next(owner, conn, generation, relation="session_entries"):
    loaded = owner.load_generation(conn, generation)
    return int(loaded.progress["relations"][relation]["next"])


def test_a_page_whose_preparation_outlasts_the_tick_installs_nothing(world):
    """#862 §1 F1.6 (FIX12-B item 2): the split keeps the inline page's
    tick bound. The tick's absolute deadline is carried through the page's
    preparation and its install admission: a preparation that uses up the
    rest of the tick yields the page with its progress untouched (no
    fence, no position, no contribution), and a later tick installs it, so
    the bootstrap still ends at the cold truth. Detects a split page that
    installs after its tick ended, running the owner past the 250 ms tick
    budget."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w)
    tick, race = {}, {}

    def page(c, _provider, _relation, lo, _hi):
        if race or lo == 1:
            return
        race["lo"] = lo
        race["generation"] = owner.applying_generation()
        time.sleep(max(0.0, tick["deadline"] - time.monotonic()) + 0.02)

    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    tick["deadline"] = time.monotonic() + 5.0
    run = owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                              tick_deadline=tick["deadline"])
    assert race, "non-vacuity: a later page's preparation outlasted the tick"
    assert run.state == "working", run
    assert _relation_next(owner, conn, race["generation"]) == race["lo"], (
        "a page whose preparation outlasted its tick was installed")
    assert conn.execute(
        "SELECT COUNT(*) FROM read_model_fences WHERE generation = ?"
        " AND kind = 'page' AND lo_id = ?",
        (race["generation"], race["lo"])).fetchone()[0] == 0
    oracle.drive(w, "claude")
    oracle.assert_oracle(w, "claude")


def _width_key(owner, conn, generation, relation="session_entries"):
    return (owner._store_identity(conn), generation, relation)


def test_a_page_the_rest_of_the_tick_cannot_fit_is_not_prepared(world):
    """#862 §1 F1.6 (FIX13 item 2; M-FULL3 finding (b)): in the
    production-shape upgrade 1,167 of 7,142 page preparations were started
    with too little of the tick left, interrupted at its deadline and
    discarded. A page whose predicted cost (its relation's measured cost per
    row times the page's width) exceeds what is left of a tick in which
    another page already ran ends the step without being prepared, with its
    width unchanged. Detects a preparation started however little of the
    tick remains."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w, entries=8)
    mp = world["mp"]
    tick, seen, prepared, steps, widths = {}, {}, [], [], []
    real_prepare = owner._prepare_page
    real_step = owner.bootstrap_step
    real_width = owner._next_page_width

    def counting_prepare(*args, **kwargs):
        prepared.append(args[5])        # the page's lo
        return real_prepare(*args, **kwargs)

    def recording_step(*args, **kwargs):
        steps.append(real_step(*args, **kwargs))
        return steps[-1]

    def recording_width(*args, **kwargs):
        widths.append(real_width(*args, **kwargs))
        return widths[-1]

    mp.setattr(owner, "_prepare_page", counting_prepare)
    mp.setattr(owner, "bootstrap_step", recording_step)
    mp.setattr(owner, "_next_page_width", recording_width)

    def page(_c, _provider, _relation, lo, _hi):
        if lo == 1:
            seen["generation"] = owner.applying_generation()
            # The first page costs most of the tick, so the next page's
            # predicted cost is well above what is left of it.
            time.sleep(max(0.0, tick["deadline"] - time.monotonic() - 0.2))

    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    tick["deadline"] = time.monotonic() + 1.5
    run = owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                              tick_deadline=tick["deadline"])
    assert seen, "non-vacuity: the first page ran"
    assert prepared == [1], (
        "a page was prepared although its predicted cost exceeded the rest "
        "of the tick", prepared)
    assert time.monotonic() < tick["deadline"], (
        "non-vacuity: the step ended before the tick's deadline")
    assert run.state == "working", run
    assert steps[-1].yielded and steps[-1].prepare_ms == 0, steps[-1]
    assert len(widths) == 1, ("the refused page resized the width", widths)
    assert owner._PAGE_WIDTHS[_width_key(
        owner, conn, seen["generation"])] == widths[0], (
        "the refused page changed its relation's width")
    assert _relation_next(owner, conn, seen["generation"]) == 3
    oracle.drive(w, "claude")
    oracle.assert_oracle(w, "claude")


def test_a_late_start_interrupted_early_keeps_the_width(world):
    """#862 §1 F1.6 (FIX13 item 2; M-FULL3 finding (b)): a page admitted
    alone in its tick but started with less than its predicted cost left,
    and interrupted at the deadline a few milliseconds later, has measured
    only part of its cost: its partial time must not resize the width. On
    the code before it a preparation interrupted 3 ms after a late start
    read as a 3 ms page and doubled the width. Detects the width resized
    from a late yield's partial time."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w, entries=40)
    mp = world["mp"]
    tick, seen, steps = {}, {}, []
    real_step = owner.bootstrap_step

    def recording_step(*args, **kwargs):
        steps.append(real_step(*args, **kwargs))
        return steps[-1]

    def page(_c, _provider, _relation, _lo, _hi):
        seen.setdefault("generation", owner.applying_generation())
        time.sleep(max(0.0, tick["deadline"] - time.monotonic()) + 0.001)

    mp.setattr(owner, "bootstrap_step", recording_step)
    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    # Tick A creates the generation; its first page outlasts the tick.
    tick["deadline"] = time.monotonic() + 0.25
    owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                        tick_deadline=tick["deadline"])
    assert seen, "non-vacuity: tick A prepared the first page"
    key = _width_key(owner, conn, seen["generation"])
    # Each attempt: the relation's recorded cost is 4 ms a row, so a 16-row
    # page is predicted at 64 ms, far above the late start's window. An
    # attempt counts when its preparation was interrupted shortly after it
    # started: under 16 ms, where a resize from the partial time grows the
    # width (a longer one is a lower bound above the target, which may
    # shrink it under either rule).
    late: list = []
    for _ in range(30):
        mp.setitem(owner._PAGE_WIDTHS, key, 16)
        mp.setattr(owner, "_PAGE_ROW_MS", {key: 4.0}, raising=False)
        steps.clear()
        tick["deadline"] = time.monotonic() + 0.006
        owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                            tick_deadline=tick["deadline"])
        late = [s for s in steps
                if s.yielded and 0 < s.prepare_ms < 16]
        if late:
            break
    assert late, (
        "non-vacuity: a late-started preparation ran and was interrupted "
        "shortly after its start")
    assert owner._PAGE_WIDTHS[key] == 16, (
        "a preparation interrupted shortly after a late start resized the "
        "width from its partial time", owner._PAGE_WIDTHS[key], late)
    assert _relation_next(owner, conn, seen["generation"]) == 1


def test_an_uncosted_page_is_prepared_and_one_outlasting_a_tick_shrinks(
        world):
    """Preservation control for FIX13 item 2 (#862 §1 F1.6): the admission
    rule never stalls a relation it has no cost for, and a preparation that
    outlasts a whole tick still shrinks the width, so a page too dear for
    any tick reaches one it fits. Detects an admission that refuses an
    uncosted page, or a late-yield rule that stops shrinking a page whose
    preparation really outlasted its tick."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w, entries=40)
    world["mp"].setattr(owner, "PAGE_START_ROWS", 8)
    tick, seen = {}, {}

    def page(_c, _provider, _relation, lo, _hi):
        seen.setdefault("generation", owner.applying_generation())
        if lo == 1 and "slept" not in seen:
            seen["slept"] = True
            time.sleep(max(0.0, tick["deadline"] - time.monotonic()) + 0.02)

    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    tick["deadline"] = time.monotonic() + owner.OWNER_TICK_SECONDS
    run = owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                              tick_deadline=tick["deadline"])
    assert seen.get("slept"), "the uncosted first page was not prepared"
    assert run.state == "working", run
    key = _width_key(owner, conn, seen["generation"])
    assert owner._PAGE_WIDTHS[key] < 8, (
        "a preparation that outlasted a whole tick did not shrink the width",
        owner._PAGE_WIDTHS.get(key))
    assert _relation_next(owner, conn, seen["generation"]) == 1
    oracle.drive(w, "claude")
    oracle.assert_oracle(w, "claude")


def test_a_transient_preparation_error_retries_the_split_outside_the_lock(
        world):
    """#862 §1 F1.6 (FIX12-B item 5): a non-lock SQLite error while a page
    is prepared must not restore the writer-locked inline page F1.6
    required splitting. The page is yielded with its progress untouched,
    and a later step prepares it again outside the lock and installs it
    through the split; the bootstrap ends at the cold truth. Detects a
    preparation error that falls straight back to repeating the source
    reads and the contribution calculation inside ``BEGIN IMMEDIATE``."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w)
    calls: list = []
    failed: list = []

    def page(c, _provider, _relation, lo, _hi):
        calls.append((lo, "inline" if c is conn else "split"))

    real_plan = owner.PageRows.plan

    def plan(self):
        if not failed and calls and calls[-1][0] != 1:
            failed.append(calls[-1][0])
            raise sqlite3.DatabaseError("disk I/O error")
        return real_plan(self)

    world["mp"].setattr(owner.PageRows, "plan", plan)
    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    oracle.drive(w, "claude")

    assert failed, "non-vacuity: a page's preparation failed once"
    assert [mode for _lo, mode in calls if mode == "inline"] == [], (
        "a transient preparation error fell back to the inline page", calls)
    assert [mode for lo, mode in calls if lo == failed[0]] == [
        "split", "split"], ("the failed page was not prepared again "
                            "through the split", calls)
    oracle.assert_oracle(w, "claude")


def test_an_idle_page_preparer_lets_maintenance_drain_the_family(world):
    """#862 §1 F1.6 (FIX12-B item 6): between two bootstrap steps the page
    preparer holds no descriptor of the store, so a repair or a quarantine
    that needs every family handle drained (``_db_family_open_pids``) can
    proceed while a bootstrap pauses between pages; the bootstrap then
    resumes to the cold truth. Detects a cached preparer that keeps the
    store attached between ticks outside guarded admission, so this
    process never drains and the repair refuses."""
    import pathlib
    import _cctally_db
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w)
    tick = {}

    def page(_c, _provider, _relation, _lo, _hi):
        if "paused" not in tick:
            tick["paused"] = True
            time.sleep(max(0.0, tick["deadline"] - time.monotonic()) + 0.02)

    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    tick["deadline"] = time.monotonic() + 5.0
    owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                        tick_deadline=tick["deadline"])
    assert tick.get("paused") and owner._PAGE_PREPARERS, (
        "non-vacuity: a page was prepared and the bootstrap paused")
    while _OPEN:
        _OPEN.pop().close()
    path = pathlib.Path(world["path"])
    drained = _cctally_db._await_family_drained(path, time.monotonic() + 2.0)
    assert drained is not None and os.getpid() not in drained, (
        "the idle page preparer kept the store open between pages", drained)
    w["conn"] = sqlite3.connect(world["path"], isolation_level=None,
                                timeout=10)
    _OPEN.append(w["conn"])
    oracle.drive(w, "claude")
    oracle.assert_oracle(w, "claude")


def test_a_page_after_a_long_post_commit_checkpoint_sees_the_real_gap(world):
    """#862 §1 F2.1 (FIX12-B item 7): the gap a bootstrap page is sized by
    runs from its relation's previous page's COMMIT. Each commit here is
    followed by 300 ms of post-commit WAL work; the next page must see its
    previous page's end at the commit itself, so it is sized as a post-gap
    page. Detects ``_PAGE_ENDS`` stamped after the post-commit WAL work,
    which hides the gap that should narrow the next page."""
    owner = world["owner"]
    clock = _VirtualClock()
    world["mp"].setattr(owner, "time", clock)
    conn = _connect(world["path"])
    _file(conn, "a")
    for _ in range(200):
        _entry(conn, "a", 3)
    _arm(owner, conn)
    last_commit = [None]
    seen: list = []
    real_after = owner._wal_after_commit

    def after_commit(c):
        last_commit[0] = clock.now
        clock.advance_ms(300)
        return real_after(c)

    class Pages(_CostlyPages):
        def bootstrap_page(self, c, provider, relation, lo_id, hi_id, *,
                           generation_id):
            key = (owner._store_identity(c), generation_id, relation)
            if key in owner._PAGE_ENDS:
                seen.append((owner._PAGE_ENDS[key], last_commit[0]))
            return super().bootstrap_page(c, provider, relation, lo_id,
                                          hi_id, generation_id=generation_id)

    world["mp"].setattr(owner, "_wal_after_commit", after_commit)
    runs = _drive_bootstrap(owner, conn, Pages(owner, clock, 0.05),
                            owner.TxBudget())
    assert runs[-1].state == "caught_up"
    assert seen, "non-vacuity: a page followed another page"
    assert all(ended == committed for ended, committed in seen), (
        "a page end was stamped after its post-commit WAL work", seen[:3])
    served, _generation = _served(owner, conn)
    assert served == _oracle(conn)


def test_a_split_page_after_a_long_post_commit_checkpoint_sees_the_real_gap(
        world):
    """#1175 §7.3 (the gap check on the split path): a split page's end is
    the moment its one installation statement returned, ``committed_at``.
    Each commit is followed by 300 ms of post-commit WAL work, which runs
    after the install window reopened; every page end a later preparation
    sees must be a commit moment, never one after that work. Detects a split
    page's end stamped after its post-commit WAL work, which hides the gap
    that should narrow the next page."""
    oracle, w, clock, installed, _prepared = _f31_world(world, entries=300)
    owner, mp, conn = w["owner"], world["mp"], w["conn"]
    commits: set = set()
    seen: list = []
    real_after = owner._wal_after_commit

    def after_commit(c):
        commits.add(clock.now)
        clock.advance_ms(300)
        return real_after(c)

    w["hooks"].append(lambda _c, _provider, _lo: seen.extend(
        owner._PAGE_ENDS.values()))
    mp.setattr(owner, "_wal_after_commit", after_commit)
    for _ in range(400):
        run = owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                                  tick_deadline=clock.now + 30)
        if run.state != "working":
            break
    assert run.state == "caught_up", run
    assert len(installed) >= 2 and seen, (
        "non-vacuity: a split page followed another", installed, seen)
    late = [ended for ended in seen if ended not in commits]
    assert not late, ("a split page's end was stamped after its post-commit "
                      "WAL work", late[:3], sorted(commits)[:3])
    oracle.assert_oracle(w, "claude")


def test_a_page_its_preparation_cannot_hold_is_installed_in_one_transaction(
        world):
    """#862 §1 F1.6: the preparation connection reads the store read-only,
    so a page that writes a table outside the applier's ``page_tables``
    fails there with the store's own error, on every attempt. Each failed
    preparation yields the page untouched and a later step prepares it
    again outside the lock (FIX12-B item 5); after
    ``PAGE_PREPARE_ATTEMPTS`` consecutive failures the page is prepared
    inside its transaction, as before the split, with a diagnostic line,
    so the bootstrap completes with the cold truth and every page's extra
    write (the control for the transient-error case). Detects: a
    preparation failure that wedges the bootstrap, drops a page's writes,
    or falls back before the bound."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _connect(world["path"])  # the store's toy_contrib, outside page_tables
    _split_estate(oracle, w)
    world["mp"].setattr(owner, "_DIAG_LAST", {})
    modes: dict = {}

    def page(c, _provider, _relation, lo, hi):
        modes.setdefault(lo, []).append("inline" if c is conn else "split")
        c.execute("INSERT INTO toy_contrib VALUES (0, ?, 'page', ?, 0, NULL)",
                  (lo, hi))

    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    oracle.drive(w, "claude")

    bound = owner.PAGE_PREPARE_ATTEMPTS
    assert bound >= 2 and modes, "non-vacuity: a bound, and pages ran"
    for lo, seq in modes.items():
        assert seq == ["split"] * bound + ["inline"], (
            "a persistent preparation error did not reach the inline page "
            "exactly at the bound", lo, seq)

    assert sorted(conn.execute(
        "SELECT entry_id, tokens FROM toy_contrib WHERE path = 'page'"
    ).fetchall()) == sorted(conn.execute(
        "SELECT lo_id, hi_id FROM read_model_fences WHERE kind = 'page'"
        " AND fence_key = 'session_entries' AND hi_id < ?",
        (owner._TAIL_HI,)).fetchall())
    assert "op=read-model-page-prepare result=inline" in _hook_log()
    oracle.assert_oracle(w, "claude")


# ── #862 §1 F3.1: bootstrap throughput ──────────────────────────────────────

#: D-TC3 Q1's cost model for a split page: a preparation outside the writer
#: lock that costs more than the whole 17.5 ms width target, beside a short
#: installation inside it.
_F31_PREPARE_MS = 25.0
_F31_INSTALL_MS = 2.0
_F31_PATH = "/Users/u/.claude/projects/-p/a.jsonl"


def _f31_world(world, *, entries, start_rows=4):
    """The real applier on one Claude session of ``entries`` dense entries,
    under a virtual clock that each split page's preparation advances by
    ``_F31_PREPARE_MS`` and each page installation by ``_F31_INSTALL_MS``.
    Returns ``(oracle, w, clock, installed, prepared)``: every installed page
    as ``(lo, hi)`` in order, and every prepared page's ``lo``."""
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    clock = _VirtualClock()
    mp.setattr(owner, "time", clock)
    mp.setattr(owner, "PAGE_START_ROWS", start_rows)
    oracle.claude_file(w, _F31_PATH, session="s-a", project="/p")
    for minute in range(entries):
        oracle.claude_entry(w, _F31_PATH, minute, 10 + minute)
    installed, prepared, hooks = [], [], []
    # #1175: the installation is one statement on the owner connection, so
    # its virtual time passes inside that call (the hold the page is sized
    # from), observed at the recording connection's boundary.
    current: dict = {}
    real_install = owner._install

    def install(c, request, **kwargs):
        page_ = request.kind == "page" and request.fence_record[4] < (
            owner._TAIL_HI)
        current["page"] = page_
        try:
            result = real_install(c, request, **kwargs)
        finally:
            current.clear()
        if page_ and result.committed:
            installed.append(tuple(request.fence_record[3:5]))
        return result

    def before(_c, kind, sql):
        if current.get("page") and _is_install(kind, sql):
            clock.advance_ms(_F31_INSTALL_MS)

    def page(c, provider, _relation, lo, _hi):
        clock.advance_ms(_F31_PREPARE_MS)
        prepared.append(lo)
        for hook in list(hooks):
            hook(c, provider, lo)

    _boundary_owner(w).before = before
    mp.setattr(owner, "_install", install)
    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(w["conn"])
    w["hooks"] = hooks
    return oracle, w, clock, installed, prepared


def _building_generation(conn):
    return conn.execute(
        "SELECT generation FROM read_model_generations WHERE provider ="
        " 'claude' AND state = 'building'").fetchone()[0]


def test_split_pages_size_from_the_install_hold_and_fill_a_funded_tick(world):
    """#862 §1 F3.1 (D-TC3 Q1): F1.6's split costs a fixed preparation per
    page outside the writer lock, and ``_next_page_width`` counted it against
    the 17.5 ms width target, so pages fell from about 120 rows to 68-75 and
    time to head regressed (280.9 s against 200.9 s offline). With 25 ms of
    preparation beside a 2 ms installation the width must grow, since it is
    sized from the installation's hold; the step estimate (preparation,
    installation and post-commit work) must admit a further page inside the
    same funded 250 ms tick; and a remaining slot shorter than that estimate
    must yield without preparing or advancing. The bootstrap ends at the cold
    truth. Detects: a split page sized from its whole step, which shrinks
    every page to one row once the preparation alone passes the target."""
    oracle, w, clock, installed, prepared = _f31_world(world, entries=2000)
    owner, conn = w["owner"], w["conn"]
    budget = owner.TxBudget()

    deadline = clock.now + owner.OWNER_TICK_SECONDS
    run = owner.run_projector(conn, "claude", budget=budget,
                              tick_deadline=deadline)
    widths = [hi - lo + 1 for lo, hi in installed]
    assert run.state == "working", run
    assert len(widths) >= 2, (
        "a funded tick admitted only one split page", widths)
    assert widths[0] == owner.PAGE_START_ROWS
    # It grows until D4's dependent-write bound (512 rows written, about
    # five per entry here) caps it.
    assert widths[0] < widths[1] < widths[2], (
        "the split page's width did not grow from its 2 ms installation "
        "beside a 25 ms preparation", widths)
    assert clock.now <= deadline, "the tick ran past its deadline"
    assert run.max_lock_hold_ms <= budget.max_ms and run.overruns == 0, run

    # A slot that admits one page but not the step estimate of the next.
    generation = _building_generation(conn)
    done = len(installed)
    deadline = clock.now + (_F31_PREPARE_MS + _F31_INSTALL_MS + 10) / 1000.0
    run = owner.run_projector(conn, "claude", budget=budget,
                              tick_deadline=deadline)
    assert run.state == "working", run
    assert len(installed) == done + 1, (
        "the short slot did not yield after its one page",
        installed[done:])
    assert len(prepared) == done + 1, (
        "a page was prepared although the slot left less than its estimate")
    assert clock.now < deadline, "the yield waited out the slot"
    assert _relation_next(owner, conn, generation) == installed[-1][1] + 1

    oracle.assert_oracle(w, "claude")


def _preparer_attachments(world):
    """Count every ATTACH a page preparer's connection runs after it was
    built (its own construction attaches once, uncounted), and answer
    whether the store's preparer is attached now."""
    owner = world["owner"]
    attaches = []
    real_init = owner._PagePreparer.__init__

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        self.conn.set_trace_callback(
            lambda sql: attaches.append(sql)
            if sql.lstrip().upper().startswith("ATTACH") else None)

    world["mp"].setattr(owner._PagePreparer, "__init__", init)

    def attached():
        prep = owner._PAGE_PREPARERS.get(world["path"])
        return prep is not None and any(
            row[1] == "src"
            for row in prep.conn.execute("PRAGMA database_list"))

    return attaches, attached


@pytest.mark.parametrize("event", ["change", "takeover", "drain"])
def test_a_burst_attaches_its_source_once_and_ends_at_the_cold_truth(
        world, event):
    """#862 §1 F3.1: re-attaching the store for every split page re-parsed
    its whole schema each time (D-TC3: 22 % of the offline samples in
    ``attachFunc``, 40 s of the 80 s regression). The preparer attaches its
    source once per funded burst of pages and detaches when the owner
    yields or exits, and at the first page that meets a maintenance fence,
    so an idle preparer never holds the store against a repair; each page
    still reads its own fresh snapshot. With a source change committed
    mid-burst, a lease takeover mid-burst, or a maintenance drain requested
    mid-burst, the bootstrap ends at the cold truth. Detects: a preparer that
    attaches per page, keeps its attachment after the burst or while a
    maintenance fence stands, or reuses one page's snapshot for the next."""
    import pathlib
    import _cctally_db
    oracle, w, clock, installed, prepared = _f31_world(world, entries=300)
    owner, conn, mp = w["owner"], w["conn"], world["mp"]
    attaches, attached = _preparer_attachments(world)
    other = sqlite3.connect(world["path"], isolation_level=None, timeout=0.5)
    _OPEN.append(other)
    store = pathlib.Path(world["path"])
    state = {}
    returns = []
    real_prepare = owner._prepare_page

    def prepare(*args, **kwargs):
        try:
            return real_prepare(*args, **kwargs)
        finally:
            returns.append(attached())

    mp.setattr(owner, "_prepare_page", prepare)

    def hook(c, provider, lo):
        if state or len(prepared) < 3:
            return
        state["at"] = len(prepared)
        state["attaches"] = len(attaches)
        if event == "change":
            other.execute("UPDATE session_entries SET input_tokens ="
                          " input_tokens + 1000 WHERE id IN (1, 250)")
        elif event == "takeover":
            owner.enrol(other, provider, owner.pricing_digest(provider))
        else:
            state["claim"], _reason = (
                _cctally_db._claim_keeper_yield_request(store))
            assert state["claim"] is not None, _reason

    w["hooks"].append(hook)
    holder = "999999999:gone" if event == "takeover" else None
    run = owner.run_projector(
        conn, "claude", budget=owner.TxBudget(**BIG), holder=holder,
        tick_deadline=clock.now + owner.OWNER_TICK_SECONDS)
    assert state, "non-vacuity: the event happened inside the burst"
    assert state["attaches"] == 0, (
        "the burst re-attached its source for each page before the event",
        attaches)
    assert not attached(), (
        "the preparer kept the store attached after its burst ended", run)
    if event == "drain":
        fenced = returns[state["at"]:]
        assert fenced and not any(fenced), (
            "a page prepared under a maintenance fence left the store "
            "attached", returns)
        _cctally_db._release_keeper_yield_request(store, state["claim"])
    else:
        assert len(attaches) == 0, (
            "the burst re-attached its source after the event", attaches)
    if event == "takeover":
        assert run.state == "leased", run
        owner._FENCES.clear()
    oracle.assert_oracle(w, "claude")


def _plan_operands(plan):
    """Every operand row a page's installation stages (#1175): each
    delete's key, each update's values and key, each insert's image."""
    return [row for op in plan.ops
            for row in (list(op.deletes)
                        + [r for _cols, rows in op.updates for r in rows]
                        + list(op.inserts))]


def _operand_bytes(rows):
    return sum(len(value) if isinstance(value, (str, bytes)) else 8
               for row in rows for value in row)


def _direct_plan_estate(oracle, w, provider):
    """Several sessions (or Codex conversations, with their thread and file
    rows) whose entries arrive out of time order and across two accounts,
    so later pages both add new keys and move the first/last witnesses of
    rows earlier pages wrote (indexed columns of ``accounting_contrib``,
    ``accounting_rollup`` and the session and path rows)."""
    order = [5, 1, 9, 3, 7, 0, 8, 2, 6, 4, 11, 10]
    if provider == "codex":
        for k in range(3):
            path = f"/r/c{k}.jsonl"
            oracle.codex_thread(w, "root", f"c{k}", f"n{k % 2}", path,
                                cwd=f"/w{k % 2}", root_thread=f"t{k}")
            oracle.codex_file(w, "root", path, f"n{k % 2}")
        for minute in order * 2:
            for k in range(3):
                oracle.codex_entry(
                    w, "root", f"/r/c{k}.jsonl", f"c{k}", minute * 3 + k,
                    10 + minute, account=("a1" if minute % 2 else "a2"))
        return
    for s in range(3):
        path = f"/Users/u/.claude/projects/-p{s % 2}/s{s}.jsonl"
        oracle.claude_file(w, path, session=f"s-{s}", project=f"/p{s % 2}")
    for minute in order * 2:
        for s in range(3):
            oracle.claude_entry(
                w, f"/Users/u/.claude/projects/-p{s % 2}/s{s}.jsonl",
                minute * 3 + s, 10 + minute,
                account=("a1" if minute % 2 else "a2"))


def _projection_rows(conn, generation):
    """``{(table, primary key): row}`` over every page table."""
    import _cctally_db
    out = {}
    for table in _cctally_db.ACCOUNTING_VERSIONED_TABLES:
        info = conn.execute(
            "SELECT name, pk FROM pragma_table_info(?)", (table,)).fetchall()
        names = [name for name, _pk in info]
        keys = [names.index(name) for name, pk in
                sorted((r for r in info if r[1]), key=lambda r: r[1])]
        for row in conn.execute(f"SELECT * FROM {table} WHERE generation = ?",
                                (generation,)):
            out[(table, tuple(row[i] for i in keys))] = tuple(row)
    return out


def _count_row_operations(conn):
    """Count every row operation on a page table of ``conn``, a REPLACE's
    implicit delete included (TEMP triggers on this connection, with
    recursive triggers on); returns the counter. TEMP storage is set to
    memory first, while no TEMP object exists, so the installer's
    one-statement route stays available (#1175 P3)."""
    import _cctally_db
    assert conn.execute("SELECT count(*) FROM temp.sqlite_master"
                        ).fetchone() == (0,), "TEMP objects exist already"
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA recursive_triggers = ON")
    conn.execute("CREATE TEMP TABLE _test_row_ops (op TEXT NOT NULL)")
    for table in _cctally_db.ACCOUNTING_VERSIONED_TABLES:
        for verb in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(
                f"CREATE TEMP TRIGGER _test_{verb.lower()}_{table} AFTER"
                f" {verb} ON main.{table} BEGIN INSERT INTO _test_row_ops"
                f" VALUES ('{verb}'); END")
    return lambda c: c.execute(
        "SELECT count(*) FROM temp._test_row_ops").fetchone()[0]


def _bootstrap_fixed_pages(w, conn, provider, applier, frames, ops=None):
    """Drive ``provider``'s bootstrap on ``conn`` with fixed page widths
    (``PAGE_START_ROWS``) and ``applier``; returns, per installed page,
    ``(row operations of the install, net changed keys)`` and adds the main
    WAL frames the connection appended to ``frames``. ``ops`` counts row
    operations (default: ``total_changes``). A split page is measured across
    its one installation call (#1175: the trigger writes the page and its
    fence inside one statement), which must take the one-statement route;
    an inline page between its ``_advance`` and its ``_record_fence``."""
    owner, mp = w["owner"], w["mp"]
    ops = ops or (lambda c: c.total_changes)
    marks, pages = {}, []
    real_advance, real_fence = owner._advance, owner._record_fence
    real_install = owner._install

    def install(c, request, **kwargs):
        measured = (c is conn and request.kind == "page"
                    and request.fence_record[4] < owner._TAIL_HI)
        if measured:
            generation = request.generation_id
            before, changes = _projection_rows(c, generation), ops(c)
        result = real_install(c, request, **kwargs)
        if measured:
            assert result.route == "statement", result
            if result.committed:
                after = _projection_rows(c, generation)
                changed = sum(1 for k in set(before) | set(after)
                              if before.get(k) != after.get(k))
                pages.append((ops(c) - changes, changed))
        return result

    def advance(c, f, **kwargs):
        result = real_advance(c, f, **kwargs)
        if c is conn:
            generation = _building(c, provider)
            marks.update(changes=ops(c), generation=generation,
                         before=_projection_rows(c, generation))
        return result

    def record_fence(c, generation, provider_, kind, key, lo, hi, seq):
        if (c is conn and kind == "page" and hi < owner._TAIL_HI
                and "changes" in marks):
            after = _projection_rows(c, generation)
            before = marks.pop("before")
            changed = sum(1 for k in set(before) | set(after)
                          if before.get(k) != after.get(k))
            pages.append((ops(c) - marks.pop("changes"), changed))
        return real_fence(c, generation, provider_, kind, key, lo, hi, seq)

    mp.setattr(owner, "_advance", advance)
    mp.setattr(owner, "_record_fence", record_fence)
    mp.setattr(owner, "_install", install)
    import _lib_wal_checkpoint
    real_take = _lib_wal_checkpoint.take_frames
    real_take(conn, reset=True)     # the estate's own frames are not counted

    def take(c, *, reset=True):
        n = real_take(c, reset=reset)
        if reset and c is conn and n:
            frames.append(n)
        return n

    mp.setattr(_lib_wal_checkpoint, "take_frames", take)
    owner.register_applier(applier)
    owner.arm_owner_phase(conn)
    for _ in range(4000):
        run = owner.run_projector(conn, provider, budget=owner.TxBudget(**BIG),
                                  tick_deadline=time.monotonic() + 30)
        if run.state != "working":
            break
    assert run.state == "caught_up", run
    frames.append(real_take(conn, reset=True) or 0)
    mp.setattr(_lib_wal_checkpoint, "take_frames", real_take)
    mp.setattr(owner, "_advance", real_advance)
    mp.setattr(owner, "_record_fence", real_fence)
    mp.setattr(owner, "_install", real_install)
    return pages


def _building(conn, provider):
    row = conn.execute(
        "SELECT generation FROM read_model_generations WHERE provider = ?"
        " AND state = 'building'", (provider,)).fetchone()
    return None if row is None else row[0]


def test_page_rows_read_their_own_pending_changes_and_plan_net_changes(
        world):
    """#862 §1 F3.9 Q8: a direct page keeps its pending changes in a
    page-local map keyed by table and primary key. Every later read of the
    page, an ordered witness seek included, sees its earlier pending
    inserts, updates and deletes; repeated changes to a key coalesce; and
    the installation is one insert per new row, one update of the changed
    columns per changed row, one delete per removed row and nothing for a
    row that ends unchanged. Detects: a pending map a later read does not
    see (a stale witness or a resurrected row), a key written twice, and an
    installation that rewrites an unchanged row."""
    owner = world["owner"]
    conn = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
    _OPEN.append(conn)
    table = "accounting_membership"
    for member, n in (("a", 1), ("b", 1), ("c", 1), ("f", 1)):
        conn.execute(
            f"INSERT INTO {table} (generation, kind, scope_key, member_key,"
            " v_from, v_to, n) VALUES (7, 'k', 's', ?, 0, NULL, ?)",
            (member, n))
    before = conn.execute(f"SELECT * FROM {table} ORDER BY member_key"
                          ).fetchall()
    rows = owner.PageRows(conn)
    key = ("generation", "kind", "scope_key", "member_key", "v_from")

    def image(member, n):
        return {"generation": 7, "kind": "k", "scope_key": "s",
                "member_key": member, "v_from": 0, "v_to": None, "n": n}

    def pk(member):
        return (7, "k", "s", member, 0)

    def seek(desc=False, limit=1):
        return rows.select(
            table, ("member_key", "n"),
            eq=(("generation", 7), ("kind", "k"), ("scope_key", "s")),
            order=(("member_key", desc),), limit=limit)

    assert rows.open_row(table, dict(zip(key[:4], pk("a")[:4]))) == image(
        "a", 1)
    rows.put(table, pk("a"), image("a", 2))
    rows.put(table, pk("a"), image("a", 1))        # back to its stored value
    rows.put(table, pk("b"), image("b", 5))
    rows.put(table, pk("b"), image("b", 7))        # coalesces with the first
    rows.put(table, pk("c"), None)
    rows.put(table, pk("d"), image("d", 3))
    rows.put(table, pk("e"), image("e", 4))
    rows.put(table, pk("e"), None)                 # inserted, then removed
    rows.put(table, pk("f"), None)
    rows.put(table, pk("f"), image("f", 9))        # removed, then restored
    assert rows.open_row(table, dict(zip(key[:4], pk("c")[:4]))) is None
    assert rows.open_row(table, dict(zip(key[:4], pk("d")[:4]))) == image(
        "d", 3)
    assert seek(limit=None) == [("a", 1), ("b", 7), ("d", 3), ("f", 9)]
    assert seek(desc=True) == [("f", 9)]
    assert rows.select(
        table, ("member_key",),
        eq=(("generation", 7), ("kind", "k"), ("scope_key", "s")),
        extra=(("member_key", ">=", "c"), ("member_key", "<", "f")),
        order=(("member_key", False),), limit=1) == [("d",)], (
        "an ordered seek did not skip a pending delete for a pending insert")
    plan = rows.plan()
    assert plan.rows == 4, ("b updated, c deleted, d inserted, f updated; "
                            "a and e write nothing", plan)
    # #1175: the structured form the one-statement installer stages
    # describes the same net changes as the statements.
    columns = rows.shape(table).columns
    assert plan.ops == (owner._TableOps(
        table, deletes=(pk("c"),),
        updates=((("n",), ((7,) + pk("b"), (9,) + pk("f"))),),
        inserts=(tuple(image("d", 3)[c] for c in columns),)),), plan.ops
    conn.execute("BEGIN IMMEDIATE")
    changes = conn.total_changes
    for statement, params in plan.statements:
        conn.executemany(statement, params)
    assert conn.total_changes - changes == plan.rows
    conn.execute("COMMIT")
    after = dict((r[3], r) for r in conn.execute(
        f"SELECT * FROM {table} ORDER BY member_key"))
    assert {m: r[-1] for m, r in after.items()} == {
        "a": 1, "b": 7, "d": 3, "f": 9}
    assert before[0] == after["a"]


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_direct_page_plan_writes_each_net_change_once(world, provider):
    """#862 §1 F3.9 Q8: the split page wrote its contributions into a TEMP
    overlay through ``INSTEAD OF`` triggers, scanned the overlay back
    (``collect``) and installed every row it touched with an unconditional
    ``INSERT OR REPLACE``, which deletes and reinserts an existing row and
    all of its index entries: about 19 s of extra CPU and 13.8 s of extra
    off-CPU commit and checkpoint time offline at current size. The page now
    produces its installation directly: no TEMP write and no read of a TEMP
    object on the preparation connection, one durable operation per net
    changed key at installation, and no more main-WAL frames than the same
    pages applied inline on an identical clone. The result is the cold
    truth. Detects: TEMP projection writes or a collection scan on the
    direct path, an installation operation that changes nothing, a rewrite
    of an unchanged row, and write amplification against the inline page."""
    oracle, w = _oracle_world(world)
    owner, mp, conn = w["owner"], w["mp"], w["conn"]
    mp.setattr(owner, "PAGE_START_ROWS", 7)
    mp.setattr(owner, "_next_page_width",
               lambda width, *args, **kwargs: width)
    mp.setattr(owner, "_bounded_page_width",
               lambda width, *args, **kwargs: width)
    _direct_plan_estate(oracle, w, provider)
    clone_path = str(world["path"]) + ".clone"
    clone = sqlite3.connect(clone_path, isolation_level=None, timeout=10)
    _OPEN.append(clone)
    conn.backup(clone)
    clone.execute("PRAGMA journal_mode = WAL")

    temp_actions = []
    real_init = owner._PagePreparer.__init__

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)

        def authorize(action, _arg1, _arg2, database, _trigger):
            if database == "temp" and action in (
                    sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE,
                    sqlite3.SQLITE_DELETE, sqlite3.SQLITE_READ):
                temp_actions.append((action, _arg1))
            return sqlite3.SQLITE_OK

        self.conn.set_authorizer(authorize)

    mp.setattr(owner._PagePreparer, "__init__", init)
    split_frames, inline_frames = [], []
    explicit = []
    real_diagnostic = owner._diagnostic

    def diagnostic(op, outcome, **kwargs):
        if op == "read-model-page-install":
            explicit.append((outcome, kwargs.get("detail")))
        return real_diagnostic(op, outcome, **kwargs)

    mp.setattr(owner, "_diagnostic", diagnostic)
    split = _bootstrap_fixed_pages(w, conn, provider, _hooked_applier(),
                                   split_frames,
                                   ops=_count_row_operations(conn))
    assert conn.execute("PRAGMA temp_store").fetchone() == (2,)
    assert not explicit, ("a split page left the one-statement route",
                          explicit)
    import _cctally_read_model_apply as apply

    class Inline(apply.ReadModelApplier):
        page_tables = ()

    inline = _bootstrap_fixed_pages(w, clone, provider, Inline(),
                                    inline_frames)
    problems = []
    if temp_actions:
        problems.append(("a direct page wrote or scanned a TEMP object on its "
                         "preparation connection", len(temp_actions),
                         temp_actions[:3]))
    extra = [(n, page) for n, page in enumerate(split) if page[0] != page[1]]
    if extra:
        problems.append(("an installation's operations differ from its net "
                         "changed keys (page, (changes, net keys))",
                         len(extra), extra[:5]))
    if sum(split_frames) > sum(inline_frames):
        problems.append(("the direct pages appended more main-WAL frames "
                         "than the same pages applied inline",
                         sum(split_frames), sum(inline_frames)))
    assert len(split) >= 4, ("non-vacuity: several pages installed", split)
    assert len(inline) == len(split), (len(inline), len(split))
    assert not problems, problems
    owner.register_applier(_hooked_applier())
    oracle.assert_oracle(w, provider)


@pytest.mark.parametrize("bound", ["rows", "bytes"])
def test_a_split_page_over_its_write_bound_is_shortened_and_recaptured(
        world, bound):
    """#862 §1 F3.1: the split page had no operand-byte or dependent-write
    bound, so a page sized only by time could install more rows, or more
    operand bytes, than D4 allows in one transaction. A page whose prepared
    installation exceeds the budget's rows or bytes is shortened and
    prepared again before anything is installed; only a single-row page
    that alone exceeds the bound installs over it, as a counted overrun.
    The bootstrap ends at the cold truth. Detects: an installation that
    writes past D4's dependent-write or operand-byte bound."""
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    mp.setattr(owner, "PAGE_START_ROWS", 16)
    for s in range(4):
        path = f"/Users/u/.claude/projects/-p/s{s}.jsonl"
        oracle.claude_file(w, path, session=f"s-{s}", project="/p")
        for minute in range(40):
            oracle.claude_entry(w, path, minute * 7 + s, 10 + minute)
    conn = w["conn"]
    # A one-row page writes about 14 rows and 2.8 KB of operands here, and
    # a 16-row page about 80 rows and 18 KB.
    budget = (owner.TxBudget(max_rows=40) if bound == "rows"
              else owner.TxBudget(max_bytes=8000))
    prepared, pages = [], []
    # #1175: a page is observed at its one installation call. Its writes
    # are the durable row operations on the page tables across that call,
    # its operand bytes those of the plan it staged.
    ops = _count_row_operations(conn)
    real_install = owner._install

    def install(c, request, **kwargs):
        record = request.kind == "page" and request.fence_record[4] < (
            owner._TAIL_HI)
        before = ops(c)
        result = real_install(c, request, **kwargs)
        if record and result.committed:
            _p, _k, _key, lo, hi, _seq = request.fence_record
            pages.append((lo, hi, ops(c) - before,
                          _operand_bytes(_plan_operands(request.plan))))
        return result

    def page(_c, _provider, _relation, lo, hi):
        prepared.append((lo, hi))

    mp.setattr(owner, "_install", install)
    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)
    runs = []
    for _ in range(400):
        runs.append(owner.run_projector(conn, "claude", budget=budget,
                                        tick_deadline=time.monotonic() + 30))
        if runs[-1].state != "working":
            break
    assert runs[-1].state == "caught_up", runs[-1]
    limit = budget.max_rows if bound == "rows" else budget.max_bytes
    measure = 2 if bound == "rows" else 3
    wide = [p for p in pages if p[1] > p[0]]
    assert wide, ("non-vacuity: some installed page held several rows",
                  pages)
    over = [p for p in wide if p[measure] > limit]
    assert not over, (
        f"a page installed past its {bound} bound of {limit}", over)
    recaptured = [(lo, hi) for lo, hi in prepared
                  if (lo, hi) not in {(p[0], p[1]) for p in pages}]
    assert recaptured, ("non-vacuity: some prepared page was shortened and "
                        "prepared again", prepared, pages)
    single_over = [p for p in pages if p[1] == p[0] and p[measure] > limit]
    if single_over:
        assert sum(run.overruns for run in runs) >= len(single_over)
    oracle.assert_oracle(w, "claude")


@pytest.mark.parametrize("bound", ["rows", "bytes"])
def test_a_page_at_its_write_bound_sizes_the_next_one_below_it(world, bound):
    """#862 §1 F3.1: a split page whose installation wrote D4's whole
    dependent-write (or operand-byte) bound sized the next page to write the
    bound again, so ordinary variation in writes per row put a third of the
    offline current-size Claude pages over it (974 of 3,105 steps prepared
    twice), each throwing its first preparation away. The next width leaves
    headroom below the bound, and a page over it is shortened below it too.
    Detects: a sizing rule that aims a page's writes at the bound itself."""
    owner = world["owner"]
    budget = owner.TxBudget()
    rows, data = ((budget.max_rows, 1000) if bound == "rows"
                  else (100, budget.max_bytes))
    at_bound = owner._PagePlan((), rows, data)
    width = 200
    following = owner._next_page_width(width, 1.0, budget, step_ms=1.0,
                                       plan=at_bound)
    assert width // 2 < following < width, (
        "the page after one that wrote its whole bound was sized at "
        f"{following} rows from {width}")
    over = owner._PagePlan((), rows * 5 // 4, data * 5 // 4)
    shorter = owner._bounded_page_width(width, over, budget)
    assert shorter < width * 4 // 5, (
        f"a page 1.25 times over its bound shortened only to {shorter} of "
        f"{width} rows")


def test_projector_connection_follows_the_checkpoint_and_cache_policies(
        world):
    """#862 M1 D2: the projector's connection kept SQLite's automatic
    checkpoint, which runs inside a commit once the WAL holds 1,000 frames;
    at full size those commits took 70-116 ms of a page transaction's
    95-195 ms writer-lock hold. Its connection must be a writer-owned
    checkpoint writer (#901 W9) that reports every commit's frames.

    #862 I8b: it also kept SQLite's default page cache (about 2 MB), so a
    full-size bootstrap page or reconcile chunk re-read its indexes from
    the page cache's evictions; §5.11 budgets the projector an 8 MiB page
    cache with mmap off."""
    owner = world["owner"]
    import _lib_wal_checkpoint as wal
    reported = []
    real_after_commit = wal.after_commit
    world["mp"].setattr(wal, "after_commit", lambda conn, **kw: (
        reported.append(conn), real_after_commit(conn, **kw))[-1])
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)

    progress = _drive(owner, conn, Toy(owner))

    assert progress.state == "caught_up"
    assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
    assert reported and all(c is conn for c in reported)
    assert conn.execute("PRAGMA main.cache_size").fetchone()[0] == -8192
    assert conn.execute("PRAGMA main.mmap_size").fetchone()[0] == 0


def test_versioned_application_is_invisible_until_its_o1_promotion(world):
    owner = world["owner"]
    world["mp"].setattr(owner, "PAGE_IDS", 2)
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    before = _oracle(conn)
    applier.scope_pending = True
    _file(conn, "a", "double")
    after = _oracle(conn)
    assert before != after
    seen = {"states": [], "promotions": 0}
    last = {}

    def check(_n, c):
        generation = owner.active_generation(c, "claude")
        rows = sorted(c.execute("SELECT * FROM toy_contrib").fetchall())
        value = _projection(c, generation.generation, generation.applied_seq)
        assert value in (before, after), "a half-applied state was visible"
        seen["states"].append(value == after)
        if last and generation.applied_seq != last["applied"] and \
                last["versioned"]:
            seen["promotions"] += 1
            assert rows == last["rows"], "the promotion rewrote projections"
        last.update(applied=generation.applied_seq, rows=rows,
                    versioned=bool(generation.progress.get("versioned")))

    _hook_commits(world["mp"], owner, check)
    _drive(owner, conn, applier)
    assert seen["promotions"] == 1
    assert seen["states"][0] is False and seen["states"][-1] is True
    assert any(call[0] == "chunk" for call in applier.calls)
    served, _generation = _served(owner, conn)
    assert served == after


def test_promotion_happens_under_a_continuously_appending_writer(world):
    """Ruling 2: a bootstrap and a versioned application promote at their
    own staged position while a writer appends after every projector
    commit; detects a promotion that waits for the feed head and so starves
    under sustained arrivals. The oracle holds after catch-up."""
    owner = world["owner"]
    world["mp"].setattr(owner, "PAGE_IDS", 2)
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    state = {"writing": True, "promoted_while_writing": [], "versioned": False}

    def append(_n, c):
        generation = owner.active_generation(c, "claude")
        if generation is not None and state["writing"]:
            versioned = bool(generation.progress.get("versioned"))
            if state["versioned"] and not versioned:
                state["promoted_while_writing"].append("versioned")
            if "bootstrap" not in state["promoted_while_writing"]:
                state["promoted_while_writing"].append("bootstrap")
            state["versioned"] = versioned
        if state["writing"]:
            _entry(c, "b", 3)

    _hook_commits(world["mp"], owner, append)

    def run(ticks):
        for _ in range(ticks):
            owner.run_projector(conn, "claude",
                                budget=owner.TxBudget(**BIG), applier=applier,
                                tick_deadline=time.monotonic() + 0.05)

    run(20)
    assert "bootstrap" in state["promoted_while_writing"]
    applier.scope_pending = True
    _file(conn, "a", "double")
    run(20)
    assert "versioned" in state["promoted_while_writing"]
    state["writing"] = False
    applier.scope_pending = False
    _drive(owner, conn, applier)
    served, generation = _served(owner, conn)
    assert served == _oracle(conn)
    assert generation.applied_seq == _feed_state(conn)[1]


def _scenario(owner, conn, applier):
    _seed_two_paths(conn)
    _arm(owner, conn)
    _drive(owner, conn, applier)
    _entry(conn, "a", 19)
    conn.execute("DELETE FROM session_entries WHERE id = 4")
    _drive(owner, conn, applier)
    applier.scope_pending = True
    _file(conn, "a", "double")
    _entry(conn, "a", 23)
    _drive(owner, conn, applier)
    served, _generation = _served(owner, conn)
    assert served == _oracle(conn)


def test_a_response_lost_after_any_commit_never_applies_twice(world):
    owner = world["owner"]
    world["mp"].setattr(owner, "PAGE_IDS", 2)
    dry = Toy(owner)
    original = owner._Tx.commit
    total = _hook_commits(world["mp"], owner, lambda _n, _c: None)
    conn = _connect(_clone(world, "dry"))
    _scenario(owner, conn, dry)
    conn.close()
    kinds = {call[0] if call[0] != "apply" else
             ("staged" if call[1] is not None else "in_place")
             for call in dry.calls}
    assert {"page", "in_place", "staged", "chunk"} <= kinds
    commits = total["n"]
    for lose in range(1, commits + 1):
        owner._FENCES.clear()
        state = {"lost": False}

        def lose_response(n, _conn, lose=lose, state=state):
            if n == lose and not state["lost"]:
                state["lost"] = True
                raise owner._FenceLost()

        world["mp"].setattr(owner._Tx, "commit", original)
        _hook_commits(world["mp"], owner, lose_response)
        conn = _connect(_clone(world, f"lose{lose}"))
        _scenario(owner, conn, Toy(owner))
        assert state["lost"], f"commit {lose} never happened"
        conn.close()


def test_a_crash_before_commit_leaves_positions_and_rows(world):
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    _entry(conn, "b", 29)
    consumer = _consumer(conn)
    rows = conn.execute("SELECT COUNT(*) FROM toy_contrib").fetchone()
    applier.fail_once = True
    with pytest.raises(_Crash):
        _drive(owner, conn, applier)
    assert _consumer(conn) == consumer
    assert conn.execute("SELECT COUNT(*) FROM toy_contrib").fetchone() == rows
    assert not conn.in_transaction
    _drive(owner, conn, applier)
    served, _generation = _served(owner, conn)
    assert served == _oracle(conn)
    # A one-off applier error is retried at once from the same positions,
    # never recorded as a persistent failure.
    applier.fail_with = RuntimeError("transient")
    applier.fail_once = True
    _entry(conn, "a", 31)
    assert _drive(owner, conn, applier).state == "caught_up"
    served, generation = _served(owner, conn)
    assert served == _oracle(conn) and generation.state == "active"


# ── the fence, enrolment and takeover ───────────────────────────────────────

_PERTURBATIONS = {
    "incarnation": "UPDATE cache_meta SET value = 'other'"
                   " WHERE key = 'cache_incarnation_id'",
    "marker": "DELETE FROM schema_migrations"
              " WHERE name = '054_accounting_read_models'",
    "arm_key": "DELETE FROM cache_meta WHERE key = 'accounting_feed_armed'",
    "page_seq": "UPDATE accounting_feed_consumers SET page_seq = page_seq + 1",
    "rebuilding": "UPDATE accounting_provider_state SET state = 'rebuilding'"
                  " WHERE provider = 'claude'",
    "floor": "UPDATE accounting_feed_state SET floor_seq = head_seq + 1"
             " WHERE provider = 'claude'",
    "epoch": "UPDATE accounting_feed_state SET feed_epoch = 'other'"
             " WHERE provider = 'claude'",
    "token": "UPDATE accounting_feed_consumers SET lease_token = 'other'",
    "expired": "UPDATE accounting_feed_consumers"
               " SET lease_until = '2000-01-01T00:00:00.000Z'",
    "cutoff": "UPDATE accounting_feed_consumers"
              " SET state = 'rebuild_required'",
}


@pytest.mark.parametrize("perturbation", sorted(_PERTURBATIONS))
def test_the_fence_refuses_every_stale_position(world, perturbation):
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    f = owner.enrol(conn, "claude", owner.pricing_digest("claude"))
    head = _feed_state(conn)[1]
    conn.execute("BEGIN IMMEDIATE")
    assert owner.fence(conn, f, new_ack=head, new_staged=head,
                       new_page=f.page_seq + 1)
    # The same expected positions again: a lost response replayed.
    assert not owner.fence(conn, f, new_ack=head, new_staged=head,
                           new_page=f.page_seq + 1)
    conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(_PERTURBATIONS[perturbation])
    assert not owner.fence(conn, f, new_ack=head, new_staged=head,
                           new_page=f.page_seq + 1)
    conn.rollback()


def test_takeover_fences_out_the_stale_owner_and_keeps_applied(world):
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    dead = "999999999:gone"
    _drive(owner, conn, applier, holder=dead)
    stale = owner._FENCES[(owner._store_identity(conn),
                           owner.consumer_name(
                               "claude", owner.pricing_digest("claude")))]
    applied = owner.active_generation(conn, "claude").applied_seq
    live = _live_other_holder(db)
    conn.execute("UPDATE accounting_feed_consumers SET lease_owner = ?",
                 (live,))
    with pytest.raises(owner.FenceRefused) as refused:
        owner.enrol(conn, "claude", owner.pricing_digest("claude"))
    assert refused.value.reason == "leased"
    conn.execute("UPDATE accounting_feed_consumers SET lease_owner = ?",
                 (dead,))
    taken = owner.enrol(conn, "claude", owner.pricing_digest("claude"))
    assert taken.token != stale.token
    assert owner.active_generation(conn, "claude").applied_seq == applied
    _entry(conn, "a", 31)
    head = _feed_state(conn)[1]
    conn.execute("BEGIN IMMEDIATE")
    assert not owner.fence(conn, stale, new_ack=head, new_staged=head,
                           new_page=stale.page_seq)
    conn.rollback()
    owner._FENCES.clear()
    _drive(owner, conn, applier)
    served, _generation = _served(owner, conn)
    assert served == _oracle(conn)


def test_epoch_rotation_rebuilds_a_new_generation(world):
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    first = owner.active_generation(conn, "claude").generation
    conn.execute("BEGIN IMMEDIATE")
    token = db.accounting_rebuild_transition(conn, "claude", "writer")
    conn.commit()
    assert owner.serving_generation(conn, "claude") is None
    assert _drive(owner, conn, applier).state == "rebuilding"
    _entry(conn, "b", 37)
    conn.execute("BEGIN IMMEDIATE")
    assert db.accounting_complete_rebuild(conn, "claude", token)
    conn.commit()
    assert owner.serving_generation(conn, "claude") is None
    _drive(owner, conn, applier)
    served, generation = _served(owner, conn)
    assert generation.generation != first
    assert served == _oracle(conn)


def test_a_stale_incarnation_after_054_053_054_is_never_resumed(world):
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    old_incarnation = owner.store_incarnation(conn)
    stale = next(iter(owner._FENCES.values()))
    registry = list(db._CACHE_MIGRATIONS)
    names = [migration.name for migration in registry]
    head_053 = names.index(db.ACCOUNTING_READ_MODELS_MIGRATION)
    # Back to head 053: 054 and every later marker are trimmed.
    db._recover_version_ahead(conn, registry[:head_053], "cache.db")
    assert not db.accounting_feed_armed(conn)
    assert _drive(owner, conn, applier).state == "disarmed"
    _entry(conn, "a", 41)  # written while disarmed: no feed row
    db._054_accounting_read_models(conn)
    # The handler recreates every 054 table, the real projections among
    # them; the toy table stands in for those.
    conn.execute("DELETE FROM toy_contrib")
    # The later migrations re-apply after 054, exactly as an upgrade runs them.
    for later in registry[head_053 + 1:]:
        later.handler(conn)
    conn.executemany("INSERT INTO schema_migrations (name, applied_at_utc)"
                     " VALUES (?, 't')",
                     [(name,) for name in names[head_053:]])
    conn.execute(f"PRAGMA user_version = {len(registry)}")
    _arm(owner, conn)
    assert owner.store_incarnation(conn) != old_incarnation
    conn.execute("BEGIN IMMEDIATE")
    assert not owner.fence(conn, stale, new_ack=0, new_staged=0, new_page=0)
    conn.rollback()
    _drive(owner, conn, applier)
    served, generation = _served(owner, conn)
    assert generation.store_incarnation == owner.store_incarnation(conn)
    assert served == _oracle(conn)


# ── pruning and the cutoff ──────────────────────────────────────────────────

def test_cutoff_isolates_consumers_and_never_serves_the_overtaken(world):
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    epoch = _feed_state(conn)[0]
    other = "projector:claude:1:99:otherdigest"
    conn.execute(
        "INSERT INTO accounting_feed_consumers (name, provider, format,"
        " kernel_version, store_incarnation, feed_epoch, acknowledged_seq,"
        " staged_through_seq, page_seq, lease_owner, lease_token, lease_until,"
        " state) VALUES (?, 'claude', 1, 99, ?, ?, ?, ?, 0, ?, 'tok',"
        " '2999-01-01T00:00:00.000Z', 'live')",
        (other, owner.store_incarnation(conn), epoch, _feed_state(conn)[1],
         _feed_state(conn)[1], _live_other_holder(world["db"])))
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    for tokens in range(10):
        _entry(conn, "b", tokens)
    # Ours keeps up (and prunes); the other kernel's consumer lags past it.
    _drive(owner, conn, applier)
    name = owner.consumer_name("claude", owner.pricing_digest("claude"))
    assert _consumer(conn, name)[4] == "live"
    lagging = _consumer(conn, other)
    assert (lagging[4], lagging[5]) == ("rebuild_required", None)
    epoch_after, head, floor = _feed_state(conn)
    assert epoch_after == epoch and floor > lagging[1]
    assert conn.execute(
        "SELECT COUNT(*) FROM accounting_change_feed WHERE provider = 'claude'"
        " AND seq <= ?", (floor,)).fetchone()[0] == 0
    served, generation = _served(owner, conn)
    assert served == _oracle(conn)

    # Now ours lags: the cutoff overtakes it, and its generation stays
    # unserved until the rebuilt one is promoted.
    for tokens in range(10):
        _entry(conn, "a", tokens)
    owner.prune_feed(conn, "claude", budget=owner.TxBudget(**BIG))
    assert _consumer(conn, name)[4] == "rebuild_required"
    assert owner.serving_generation(conn, "claude") is None
    old = generation.generation
    _drive(owner, conn, applier)
    served, rebuilt = _served(owner, conn)
    assert rebuilt.generation != old
    assert served == _oracle(conn)
    assert _feed_state(conn)[0] == epoch
    while owner.collect_step(conn, budget=owner.TxBudget(max_rows=4)):
        pass
    assert conn.execute("SELECT 1 FROM read_model_generations"
                        " WHERE generation = ?", (old,)).fetchone() is None


def test_expiry_then_prune_and_the_seven_day_cutoff(world):
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    name = owner.consumer_name("claude", owner.pricing_digest("claude"))
    other = owner.consumer_name("claude", "expired")
    conn.execute(
        "INSERT INTO accounting_feed_consumers (name, provider, format,"
        " kernel_version, store_incarnation, feed_epoch, acknowledged_seq,"
        " staged_through_seq, page_seq, lease_owner, lease_token, lease_until,"
        " state) VALUES (?, 'claude', ?, ?, ?, ?, 0, 0, 0, 'x', 'tok',"
        " '2000-01-01T00:00:00.000Z', 'live')",
        (other, owner.PROJECTION_FORMAT, owner.KERNEL_VERSION,
         owner.store_incarnation(conn), _feed_state(conn)[0]))
    _entry(conn, "a", 43)
    _drive(owner, conn, applier)
    _epoch, head, floor = _feed_state(conn)
    # The expired consumer's acknowledgement still bounds pruning (P2-3).
    assert head == _consumer(conn, name)[1] and floor < head
    assert conn.execute("SELECT COUNT(*) FROM accounting_change_feed"
                        " WHERE provider = 'claude'").fetchone()[0] == (
        head - floor)
    # No generation of its digest is left to maintain: it re-enrols at the
    # head.
    resumed = owner.enrol(conn, "claude", "expired")
    assert resumed.acknowledged_seq == head and resumed.page_seq == 1

    _entry(conn, "a", 47)
    later = time.time() + 8 * 86400
    owner.prune_feed(conn, "claude", budget=owner.TxBudget(**BIG), now=later)
    epoch, head, floor = _feed_state(conn)
    assert floor == head
    assert conn.execute("SELECT COUNT(*) FROM accounting_change_feed"
                        " WHERE provider = 'claude'").fetchone()[0] == 0
    assert _consumer(conn, name)[4] == "rebuild_required"
    assert epoch == _epoch


# ── #1152: elapsed-bounded prune writes (helpers) ───────────────────────────

class _ProbeConn(sqlite3.Connection):
    """Calls ``before(sql)`` and ``after(sql)`` around every statement while
    they are set: #1152's write-boundary oracles."""

    before = None
    after = None

    def execute(self, sql, *args):
        if self.before is not None:
            self.before(sql)
        cursor = super().execute(sql, *args)
        if self.after is not None:
            self.after(sql)
        return cursor


def _probe_connection(world, *, legacy=False, timeout=10):
    """A prune connection: legacy-mode as production opens it
    (``bin/_cctally_store.py``) or autocommit."""
    kwargs = {} if legacy else {"isolation_level": None}
    conn = sqlite3.connect(world["path"], timeout=timeout, factory=_ProbeConn,
                           **kwargs)
    _OPEN.append(conn)
    return conn


def _statement(sql):
    """``(verb, table)`` of a DML statement; ``(verb, None)`` otherwise."""
    words = sql.split()
    verb = words[0].upper() if words else ""
    if verb == "UPDATE" and len(words) > 1:
        return verb, words[1]
    if verb in ("DELETE", "INSERT") and len(words) > 2:
        return verb, words[2]
    return verb, None


def _feed_seqs(conn, provider="claude"):
    return [seq for (seq,) in conn.execute(
        "SELECT seq FROM accounting_change_feed WHERE provider = ?"
        " ORDER BY seq", (provider,))]


def _released(conn, provider="claude"):
    """Retained events at or below the floor (a released prefix)."""
    return conn.execute(
        "SELECT COUNT(*) FROM accounting_change_feed WHERE provider = ?"
        " AND seq <= (SELECT floor_seq FROM accounting_feed_state"
        " WHERE provider = ?)", (provider, provider)).fetchone()[0]


def _bulk_events(conn, n, path="a"):
    conn.execute("BEGIN")
    for tokens in range(n):
        _entry(conn, path, tokens)
    conn.execute("COMMIT")


def _add_consumers(conn, owner, names, ack, *, provider="claude",
                   until="2999-01-01T00:00:00.000Z", token="tok"):
    """Live consumers of ``provider`` acknowledged through ``ack``."""
    epoch = _feed_state(conn, provider)[0]
    incarnation = owner.store_incarnation(conn)
    conn.execute("BEGIN")
    conn.executemany(
        "INSERT INTO accounting_feed_consumers (name, provider, format,"
        " kernel_version, store_incarnation, feed_epoch, acknowledged_seq,"
        " staged_through_seq, page_seq, lease_owner, lease_token, lease_until,"
        " state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'x', ?, ?, 'live')",
        [(name, provider, owner.PROJECTION_FORMAT, owner.KERNEL_VERSION,
          incarnation, epoch, ack, ack, token, until) for name in names])
    conn.execute("COMMIT")


def _prune_until_idle(owner, conn, *, budget=None, now=None, calls=2000):
    """The soak settler's stop rule: ``prune_feed`` until it returns 0."""
    budget = budget or owner.TxBudget()
    for _ in range(calls):
        if not owner.prune_feed(conn, "claude", budget=budget, now=now):
            return
    raise AssertionError("prune_feed never returned 0")


@pytest.mark.parametrize("mode", ["legacy", "autocommit"])
def test_prune_is_bounded_and_advances_the_floor_with_the_delete(world, mode):
    """#1152 R1/R4 lock boundary. After every statement a prune runs, a
    second connection with a zero busy timeout opens ``BEGIN IMMEDIATE`` and
    rolls back, and the retained events and the durable floor are read.
    Detects a writer lock held across Python execution between two prune
    statements (beside a CPU-bound thread of the same process #862 measured
    156 ms held against a 50 ms budget, so a hook or CLI writer waited that
    long), and rows lost or kept at a write boundary: an event above the
    floor deleted, or a floor more than the batch in flight ahead of the
    retained rows. Run on a legacy-mode connection (as production opens
    ``cache.db``) and an autocommit one."""
    owner = world["owner"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    _bulk_events(setup, 9)
    events = _feed_seqs(setup)
    conn = _probe_connection(world, legacy=(mode == "legacy"))
    level = conn.isolation_level
    probe = sqlite3.connect(world["path"], isolation_level=None, timeout=0)
    _OPEN.append(probe)
    probe.execute("PRAGMA busy_timeout = 0")
    budget = owner.TxBudget(max_rows=4)
    refused, boundaries = [], []

    def at_boundary(sql):
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.execute("ROLLBACK")
        except sqlite3.OperationalError as exc:
            refused.append((" ".join(sql.split()[:3]), str(exc)))
        boundaries.append((_feed_state(probe)[2], set(_feed_seqs(probe))))

    conn.after = at_boundary
    assert owner.prune_feed(conn, "claude", budget=budget) == 4
    conn.after = None
    first = setup.execute("SELECT MIN(seq) FROM accounting_change_feed"
                          " WHERE provider = 'claude'").fetchone()[0]
    assert _feed_state(setup)[2] == first - 1
    conn.after = at_boundary
    _prune_until_idle(owner, conn, budget=budget)
    conn.after = None
    assert not refused, (
        "a second writer could not take the writer lock between two prune "
        "statements", refused[:3])
    for floor, kept in boundaries:
        assert all(seq in kept for seq in events if seq > floor), (
            "an event above the floor was deleted", floor, sorted(kept))
        assert len([seq for seq in kept if seq <= floor]) <= budget.max_rows, (
            "the floor ran more than one batch ahead of the retained rows",
            floor, sorted(kept))
    _epoch, head, floor = _feed_state(setup)
    assert floor == head and not _feed_seqs(setup)
    assert not owner._prune_due(setup, "claude", time.time())
    assert conn.isolation_level == level


def test_sync_cache_prunes_the_feed_without_a_dashboard(world):
    """#862 §5.1: the feed is pruned with no dashboard running. #1152 T5:
    detects hook-only starvation (a sync whose prune returned short leaves a
    backlog no later sync drains) and a settler that stops early: the soak
    settler's rule, ``prune_feed`` until it returns 0 with no other writer,
    must leave ``_prune_due`` false from a pending cut, more overtaken
    consumers than one mark batch and leaked writer rows, including when
    earlier calls in the process left estimates above the allowance."""
    owner, ns = world["owner"], world["ns"]
    conn = _connect(world["path"])
    _arm(owner, conn)
    conn.close()
    pdir = world["tmp"] / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(
        '{"type": "assistant", "timestamp": "2026-07-01T00:00:00Z",'
        ' "requestId": "r1", "sessionId": "S1", "uuid": "u1", "message":'
        ' {"id": "m1", "model": "claude-opus-4-7", "usage": {"input_tokens":'
        ' 3, "output_tokens": 5, "cache_creation_input_tokens": 0,'
        ' "cache_read_input_tokens": 0}}}\n')
    cache = ns["open_cache_db"]()
    try:
        ns["_cctally_cache"].sync_cache(cache)
    finally:
        cache.close()
    conn = _connect(world["path"])
    assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0]
    _epoch, head, floor = _feed_state(conn)
    assert head > 0 and floor == head
    assert conn.execute("SELECT COUNT(*) FROM accounting_change_feed"
                        " WHERE provider = 'claude'").fetchone()[0] == 0

    # More than ``max_rows`` releasable events, each deleted row costing
    # 2 ms on the prune clock: every sync's prune returns short, and later
    # syncs, each on a fresh connection, drain the rest.
    mp = world["mp"]
    next(_SERIAL)  # the JSONL line above took msg m1 / request r1
    _bulk_events(conn, owner.TxBudget().max_rows + 88)
    extra = [0.0]
    real_write = owner._prune_write

    def costly(c, op, sql, params):
        result = real_write(c, op, sql, params)
        if op == "delete" and result.outcome == "ok":
            ms = 2.0 * result.rows
            extra[0] += ms / 1000.0
            result = result._replace(elapsed_ms=result.elapsed_ms + ms)
        return result

    mp.setattr(owner, "_prune_write", costly)
    mp.setattr(owner, "_prune_clock", lambda: time.monotonic() + extra[0])
    left = []
    for _ in range(200):
        cache = ns["open_cache_db"]()
        try:
            ns["_cctally_cache"].sync_cache(cache)
        finally:
            cache.close()
        left.append(len(_feed_seqs(conn)))
        if not left[-1]:
            break
    assert left[0] > 0, ("precondition: one sync's prune returned short", left)
    assert left[-1] == 0, ("repeated syncs never drained the feed", left[-5:])

    # The settler's rule from a pending cut, 513 overtaken consumers (more
    # than one mark batch) and a leaked writer marker, with per-row and
    # release estimates an earlier call left above the 50 ms allowance.
    mp.setattr(owner, "_prune_write", real_write)
    mp.setattr(owner, "_prune_clock", time.monotonic)
    mp.setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    _bulk_events(conn, 20)
    names = [f"projector:claude:9:9:lag{i:04d}" for i in range(513)]
    _add_consumers(conn, owner, names, _feed_state(conn)[2])
    db = world["db"]
    conn.execute("INSERT INTO cache_meta (key, value) VALUES (?, 't')",
                 (db.ACCOUNTING_WRITER_MARKER_KEY,))
    mp.setitem(owner._PRUNE_EST, (owner._store_identity(conn), "claude"),
               {"per_row": 80.0, "release": 80.0})
    _prune_until_idle(owner, conn)
    assert not owner._prune_due(conn, "claude", time.time()), (
        "the settler stopped with work due", _feed_state(conn),
        len(_feed_seqs(conn)))
    assert conn.execute(
        "SELECT COUNT(*) FROM accounting_feed_consumers WHERE state = 'live'"
        " AND name LIKE 'projector:claude:9:9:lag%'").fetchone()[0] == 0
    assert conn.execute("SELECT 1 FROM cache_meta WHERE key = ?",
                        (db.ACCOUNTING_WRITER_MARKER_KEY,)).fetchone() is None


# ── #1152: admission, the cutoff, the paced release, connection state ───────

class _PruneCosts:
    """A virtual prune clock (#1152 T2): only the costs a test assigns move
    it. A feed DELETE costs ``per_row`` ms per row it removes (``once`` ms
    per row for the next one only), every other write ``write_ms``, every
    SELECT ``read_ms`` and every post-commit WAL step ``wal_ms``."""

    def __init__(self):
        self.t = 1000.0
        self.per_row = self.write_ms = self.read_ms = self.wal_ms = 0.0
        self.delete_fixed_ms = 0.0
        self.once = None
        self.deletes = []
        self.starts = []
        self.offset_reads = 0

    def __call__(self):
        return self.t

    def spend(self, ms):
        self.t += ms / 1000.0


class _CostedConn(sqlite3.Connection):
    costs = None

    def execute(self, sql, *args):
        costs = self.costs
        if costs is None:
            return super().execute(sql, *args)
        verb, table = _statement(sql)
        start = costs.t
        cursor = super().execute(sql, *args)
        if verb == "SELECT":
            costs.spend(costs.read_ms)
            if " OFFSET " in sql.upper():
                costs.offset_reads += 1
        elif verb == "DELETE" and table == "accounting_change_feed":
            rows = max(0, cursor.rowcount)
            per_row = costs.per_row if costs.once is None else costs.once
            costs.once = None
            costs.spend(costs.delete_fixed_ms + rows * per_row)
            costs.deletes.append(rows)
            costs.starts.append(("delete", start))
        elif verb in ("UPDATE", "DELETE", "INSERT"):
            costs.spend(costs.write_ms)
            costs.starts.append((table, start))
        return cursor


def _costed_world(world):
    owner = world["owner"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    conn = sqlite3.connect(world["path"], isolation_level=None, timeout=10,
                           factory=_CostedConn)
    _OPEN.append(conn)
    costs = _PruneCosts()
    conn.costs = costs
    world["mp"].setattr(owner, "_prune_clock", costs, raising=False)
    real_wal = owner._wal_after_commit

    def wal(c):
        real_wal(c)
        if c is conn:
            costs.spend(costs.wal_ms)

    world["mp"].setattr(owner, "_wal_after_commit", wal)
    return owner, setup, conn, costs


def test_prune_admission_follows_elapsed_feedback(world):
    """#1152 §5.5-§5.6 on a virtual clock. Detects ignored elapsed feedback
    (a DELETE width that neither starts at ``min(16, max_rows)`` nor follows
    the measured cost toward ``PAGE_TARGET_FRACTION`` of the budget, or grows
    more than twofold), a fixed per-statement cost under the target (M1: the
    post-step GIL wait) that pins the width at 1, so a contended drain runs
    one row per statement, a slice that starts a unit at or after its deadline
    or admits one past its allowance, a write admitted after planning spent
    the allowance, an expensive sample that blocks every later slice, a zero
    sample that stalls growth, a positive cut read again on every call, a
    backlog whose returned counts do not sum to the events deleted, and a
    starved cutoff release: under a steady per-statement cost, each slice
    repeated the completed mark, so the release never fit and the feed
    stopped pruning below a pinned cutoff."""
    owner, setup, conn, costs = _costed_world(world)
    _bulk_events(setup, 3000)
    budget = owner.TxBudget()
    limit = budget.max_ms / 1000.0
    target_rows = owner.PAGE_TARGET_FRACTION * budget.max_ms / 0.5

    # A fresh process starts at min(16, max_rows) rows.
    costs.per_row, costs.write_ms, costs.wal_ms = 0.5, 1.0, 0.5
    owner.prune_feed(conn, "claude", budget=budget)
    assert costs.deletes and costs.deletes[0] == min(16, budget.max_rows), (
        "the first DELETE did not start at the starting width",
        costs.deletes[:3])

    def one_slice(b=budget):
        begin, first = costs.t, len(costs.starts)
        result = owner._prune(conn, "claude", budget=b, tick_deadline=None,
                              now=None)
        writes = costs.starts[first:]
        for i, (kind, at) in enumerate(writes):
            paired = (kind == "delete" and i > 0
                      and writes[i - 1][0] == "accounting_feed_state")
            if not paired:
                assert at < begin + b.max_ms / 1000.0, (
                    "a unit started at or after the deadline", kind,
                    (at - begin) * 1000.0)
        return result, costs.t - begin

    # Widths grow, at most twofold, toward 17.5 ms / 0.5 ms = 35 rows; with
    # accurate estimates no slice runs past its allowance.
    for _ in range(4):
        _result, spent = one_slice()
        assert spent <= limit + 1e-9, (
            "a slice admitted a unit past its allowance", spent * 1000.0)
    widths = list(costs.deletes)
    assert all(b <= 2 * a for a, b in zip(widths, widths[1:])), widths
    assert max(widths) <= target_rows and max(widths[1:]) > widths[0], widths

    # Dearer rows shrink the width toward 17.5 ms / 2 ms; a DELETE under the
    # target grows it by a row, so it may probe one row past that.
    costs.per_row = 2.0
    mark = len(costs.deletes)
    for _ in range(4):
        one_slice()
    shrunk = costs.deletes[mark + 1:]
    assert shrunk and max(shrunk) <= int(
        owner.PAGE_TARGET_FRACTION * budget.max_ms / 2.0) + 1, (
        costs.deletes[mark:])

    # A fixed per-statement cost under the target (M1: a 13.3-14.0 ms GIL wait
    # after every step) must not pin the width at 1: a DELETE that finished
    # under 17.5 ms grows the width by at least one row.
    target_ms = owner.PAGE_TARGET_FRACTION * budget.max_ms
    assert len(owner._PRUNE_WIDTH) == 1, owner._PRUNE_WIDTH
    key = next(iter(owner._PRUNE_WIDTH))
    owner._PRUNE_WIDTH[key] = 1
    costs.per_row, costs.delete_fixed_ms = 0.01, 13.0
    mark = len(costs.deletes)
    for _ in range(6):
        one_slice()
    grown = costs.deletes[mark:]
    assert grown and grown[0] == 1, ("precondition: the width was 1", grown)
    assert 13.0 + 0.01 * max(grown) < target_ms, (
        "precondition: every DELETE finished under the target", grown)
    assert max(grown) >= 4, (
        "a fixed per-statement cost under the target pinned the width", grown)
    # A DELETE over the target still shrinks the width.
    costs.delete_fixed_ms = target_ms + 5.0
    before, mark = owner._PRUNE_WIDTH[key], len(costs.deletes)
    one_slice()
    assert len(costs.deletes) > mark, "precondition: a DELETE ran"
    assert owner._PRUNE_WIDTH[key] < before, (
        "a DELETE over the target did not shrink the width",
        before, owner._PRUNE_WIDTH[key])
    costs.delete_fixed_ms = 0.0

    # Planning that spends the allowance admits no write.
    costs.read_ms = budget.max_ms + 10.0
    writes = len(costs.starts)
    assert owner.prune_feed(conn, "claude", budget=budget) == 0
    assert len(costs.starts) == writes, (
        "a write was admitted after planning spent the allowance")
    costs.read_ms = 0.0

    # One sample above max_ms (100 ms a row): refused slices halve the
    # estimate until a unit fits, and its fresh sample replaces it.
    costs.per_row = 0.5
    costs.once = 2 * budget.max_ms
    one_slice()
    assert costs.once is None, "precondition: the expensive DELETE ran"
    outcomes = []
    for _ in range(8):
        result, _spent = one_slice()
        outcomes.append((result.outcome, result.deleted))
        if result.deleted:
            break
    assert outcomes[-1][1] > 0, ("the estimate never recovered", outcomes)
    assert 1 <= len(outcomes) - 1 <= 3 and all(
        refused == ("refused", 0) for refused in outcomes[:-1]), outcomes
    mark = len(costs.deletes)
    for _ in range(6):
        one_slice()
    assert max(costs.deletes[mark:]) >= 16, (
        "the expensive sample was never replaced", costs.deletes[mark:])

    # A zero sample admits growth: each DELETE doubles the width.
    costs.per_row = costs.write_ms = costs.wal_ms = 0.0
    mark = len(costs.deletes)
    one_slice()
    run = costs.deletes[mark:]
    assert len(run) >= 3 and all(
        b == 2 * a for a, b in zip(run[:-2], run[1:-1])), run

    # A positive cut is read once across the calls its marks take.
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    floor = _feed_state(setup)[2]
    _add_consumers(setup, owner,
                   [f"projector:claude:9:9:lag{i}" for i in range(5)], floor)
    costs.write_ms = 0.6 * budget.max_ms
    small = owner.TxBudget(max_rows=2)
    reads = costs.offset_reads
    at_release, call = [], [0]
    real_write = owner._prune_write

    def write(c, op, sql, params):
        if op == "release" and not at_release:
            at_release.append((costs.offset_reads - reads, call[0]))
        return real_write(c, op, sql, params)

    world["mp"].setattr(owner, "_prune_write", write)
    for call[0] in range(1, 11):
        one_slice(small)
        if at_release:
            break
    assert at_release and at_release[0][0] == 1 and at_release[0][1] > 1, (
        "the cut was read again before its release", at_release)

    # A backlog needing many slices drains; the counts sum to the deletions.
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 131_072)
    costs.per_row, costs.write_ms, costs.wal_ms = 1.0, 0.5, 0.5
    total = len(_feed_seqs(setup))
    returned = []
    for _ in range(2000):
        n = owner.prune_feed(conn, "claude", budget=budget)
        if not n:
            break
        returned.append(n)
    assert len(returned) > 1 and sum(returned) == total, (len(returned), total)
    assert not _feed_seqs(setup)
    assert not owner._prune_due(setup, "claude", time.time())

    # A steady per-statement cost that fits the post-plan allowance once but
    # not twice: a slice completes the marks and has too little left for the
    # release. The next slice must release, not repeat the completed marks.
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    _bulk_events(setup, 20)
    floor = _feed_state(setup)[2]
    stalled = [f"projector:claude:9:9:stall{i}" for i in range(3)]
    _add_consumers(setup, owner, stalled, floor)
    costs.spend(1000.0 * (owner.FEED_CUTOFF_RECHECK_SECONDS + 1))
    costs.per_row, costs.read_ms, costs.wal_ms = 1.0, 0.0, 0.0
    costs.write_ms = 0.6 * budget.max_ms
    key = (owner._store_identity(conn), "claude")
    owner._PRUNE_EST[key]["release"] = costs.write_ms
    assert costs.write_ms <= budget.max_ms < 2 * costs.write_ms, (
        "precondition: one write fits a slice, a mark and a release do not")
    ops = []

    def record(c, op, sql, params):
        ops.append(op)
        return real_write(c, op, sql, params)

    world["mp"].setattr(owner, "_prune_write", record)
    for _ in range(2):
        owner.prune_feed(conn, "claude", budget=budget)
        if _feed_state(setup)[2] > floor:
            break
    assert _feed_state(setup)[2] > floor, (
        "the cutoff release starved behind repeated completed marks",
        _feed_state(setup), "marks", ops.count("mark"),
        "releases", ops.count("release"))
    assert {row[0] for row in setup.execute(
        "SELECT name FROM accounting_feed_consumers"
        " WHERE state = 'rebuild_required' AND lease_token IS NULL")} >= set(
            stalled)

    # A sporadic checkpoint sample: a commit that ran a size-triggered
    # PASSIVE checkpoint left a ~200 ms WAL estimate, so one paced pair is
    # estimated at about 400 ms against the 50 ms allowance, while later
    # commits cost 0.1 ms. Detects that a sporadic checkpoint sample made
    # prune_feed yield 0 with work due, so the soak settler stopped with
    # prune still due.
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 131_072)
    world["mp"].setattr(owner, "_prune_write", real_write)
    costs.per_row, costs.write_ms, costs.read_ms, costs.wal_ms = (
        0.05, 0.5, 0.0, 0.0)
    _prune_until_idle(owner, conn)
    assert not owner._prune_due(setup, "claude", time.time()), (
        "precondition: the feed drained")
    _bulk_events(setup, 40)
    costs.read_ms, costs.wal_ms = 0.5, 0.1
    owner._PRUNE_EST[key].update(per_row=0.05, release=0.5, wal=200.0)
    assert owner._prune_cost(owner._PRUNE_EST[key], "pair") > 4 * (
        budget.max_ms), "precondition: one pair's estimate is far above"
    _prune_until_idle(owner, conn)
    assert not owner._prune_due(setup, "claude", time.time()), (
        "a sporadic checkpoint sample made prune_feed yield 0 with work due",
        dict(owner._PRUNE_EST[key]), len(_feed_seqs(setup)))


@pytest.mark.parametrize("interruption", [
    "partial_marks", "all_marks", "deadline_between_marks"])
def test_an_interrupted_cutoff_keeps_its_marks_and_the_next_call_completes(
        world, interruption):
    """#1152 §5.4 unit 3. Detects lost rebuild marking: a cutoff interrupted
    after a partial mark batch, after all its marks, or by its deadline
    between two mark batches must leave every consumer it marked
    ``rebuild_required`` with a null lease token and the floor and events
    unchanged (marks and the release are separate durable writes), and the
    next call must finish the marks, release the floor and drain."""
    owner = world["owner"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    _bulk_events(setup, 10)
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    state = _feed_state(setup)
    names = [f"projector:claude:9:9:lag{i}" for i in range(5)]
    _add_consumers(setup, owner, names, state[2])
    events = _feed_seqs(setup)
    budget = owner.TxBudget(max_rows=2)
    conn = _connect(world["path"])
    real_write = owner._prune_write
    extra = [0.0]
    marks = []

    def write(c, op, sql, params):
        result = real_write(c, op, sql, params)
        if op == "mark":
            marks.append(result.rows)
            if interruption == "partial_marks" and len(marks) == 1:
                raise _Crash("interrupted after a partial mark batch")
            if interruption == "all_marks" and result.rows < budget.max_rows:
                raise _Crash("interrupted after the last mark batch")
            if interruption == "deadline_between_marks" and len(marks) == 1:
                extra[0] += 3600.0
        return result

    world["mp"].setattr(owner, "_prune_write", write)
    world["mp"].setattr(owner, "_prune_clock",
                        lambda: time.monotonic() + extra[0])
    if interruption == "deadline_between_marks":
        result = owner._prune(conn, "claude", budget=budget,
                              tick_deadline=None, now=None)
        assert (result.outcome, result.progressed, result.deleted) == (
            "deadline", True, 0), result
    else:
        with pytest.raises(_Crash):
            owner.prune_feed(conn, "claude", budget=budget)
    marked = {row[0] for row in setup.execute(
        "SELECT name FROM accounting_feed_consumers"
        " WHERE state = 'rebuild_required' AND lease_token IS NULL")}
    assert marked <= set(names) and len(marked) == (
        len(names) if interruption == "all_marks" else budget.max_rows), marked
    for name in set(names) - marked:
        assert _consumer(setup, name)[4:6] == ("live", "tok")
    assert _feed_state(setup) == state and _feed_seqs(setup) == events

    world["mp"].setattr(owner, "_prune_write", real_write)
    _prune_until_idle(owner, conn, budget=budget)
    assert {row[0] for row in setup.execute(
        "SELECT name FROM accounting_feed_consumers"
        " WHERE state = 'rebuild_required' AND lease_token IS NULL")} == set(
            names)
    _epoch, head, floor = _feed_state(setup)
    assert floor == head and not _feed_seqs(setup)
    assert not owner._prune_due(setup, "claude", time.time())


def test_cutoff_marks_and_release_respect_consumers_that_move(world):
    """#1152 §5.4 unit 3, §5.7 (a). Detects an overtaken consumer left live
    or a live one overtaken: a fence that advances a consumer across the cut
    just before the marks leaves it live; a consumer that re-enrols live
    below the cut between the marks and the release holds the floor below
    the cut until a later mark covers it; and a mark over 10,000 consumers
    the cut does not overtake changes nothing."""
    owner = world["owner"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    _bulk_events(setup, 10)
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    _epoch, head, floor = _feed_state(setup)
    events = _feed_seqs(setup)
    fenced = "projector:claude:9:9:fenced"
    lagging = "projector:claude:9:9:lagging"
    late = "projector:claude:9:9:late"
    _add_consumers(setup, owner, [fenced, lagging], floor)
    real_write = owner._prune_write
    floors, marks = [], []

    def write(c, op, sql, params):
        if op == "mark" and not marks:
            setup.execute(
                "UPDATE accounting_feed_consumers SET acknowledged_seq = ?,"
                " staged_through_seq = ? WHERE name = ?", (head, head, fenced))
        if op == "release" and not floors:
            _add_consumers(setup, owner, [late], events[0])
        result = real_write(c, op, sql, params)
        if op == "mark":
            marks.append(result.rows)
        if op == "release":
            floors.append(_feed_state(setup)[2])
        return result

    world["mp"].setattr(owner, "_prune_write", write)
    conn = _connect(world["path"])
    _prune_until_idle(owner, conn)
    assert _consumer(setup, fenced)[4] == "live"
    assert _consumer(setup, lagging)[4:6] == ("rebuild_required", None)
    assert _consumer(setup, late)[4:6] == ("rebuild_required", None)
    assert floors[0] == events[0], (
        "the release passed a consumer that re-enrolled below the cut", floors)
    assert _feed_state(setup)[2] == head and not _feed_seqs(setup)

    # 10,000 live consumers, none overtaken by a seven-day cut at the head.
    _bulk_events(setup, 3)
    head = _feed_state(setup)[1]
    setup.execute("UPDATE accounting_feed_consumers SET acknowledged_seq = ?,"
                  " staged_through_seq = ? WHERE state = 'live'", (head, head))
    _add_consumers(setup, owner,
                   [f"projector:claude:9:9:m{i:05d}" for i in range(10_000)],
                   head)
    marks.clear()
    _prune_until_idle(owner, conn, now=time.time() + 8 * 86400)
    assert marks and not any(marks), marks
    assert setup.execute(
        "SELECT COUNT(*) FROM accounting_feed_consumers WHERE state = 'live'"
        " AND lease_token = 'tok'").fetchone()[0] == 10_001
    assert _feed_state(setup)[2] == head and not _feed_seqs(setup)


_INVALIDATIONS = ("epoch", "incarnation", "armed", "marker")


def _invalidate(conn, owner, db, what):
    """Apply one guard invalidation through ``conn``; returns its undo."""
    if what == "epoch":
        old = _feed_state(conn)[0]
        conn.execute("UPDATE accounting_feed_state SET feed_epoch = 'stale'"
                     " WHERE provider = 'claude'")
        return lambda: conn.execute(
            "UPDATE accounting_feed_state SET feed_epoch = ?"
            " WHERE provider = 'claude'", (old,))
    if what == "incarnation":
        old = owner.store_incarnation(conn)
        assert old is not None
        conn.execute("UPDATE cache_meta SET value = 'stale'"
                     " WHERE key = 'cache_incarnation_id'")
        return lambda: conn.execute(
            "UPDATE cache_meta SET value = ?"
            " WHERE key = 'cache_incarnation_id'", (old,))
    if what == "armed":
        row = conn.execute("SELECT key, value FROM cache_meta WHERE key = ?",
                           (db.ACCOUNTING_FEED_ARMED_KEY,)).fetchone()
        conn.execute("DELETE FROM cache_meta WHERE key = ?", (row[0],))
        return lambda: conn.execute(
            "INSERT INTO cache_meta (key, value) VALUES (?, ?)", row)
    row = conn.execute("SELECT * FROM schema_migrations WHERE name = ?",
                       (db.ACCOUNTING_READ_MODELS_MIGRATION,)).fetchone()
    conn.execute("DELETE FROM schema_migrations WHERE name = ?",
                 (db.ACCOUNTING_READ_MODELS_MIGRATION,))
    return lambda: conn.execute(
        "INSERT INTO schema_migrations VALUES"
        f" ({', '.join('?' * len(row))})", row)


@pytest.mark.parametrize("kind", [
    "clear_leaked", "mark", "cut_release", "release", "delete"])
def test_every_prune_write_kind_is_guarded(world, kind):
    """#1152 §5.4 guard. Detects a stale-plan write: invalidating the
    provider's epoch (a re-arm), the store incarnation (a rebuild), the
    armed key or the 054 marker (a disarm or downgrade) just before a write
    of each kind must make that write change nothing and end the slice
    ``stale``; this includes a leaked-row cleanup whose guard misses. T3:
    a write that changed nothing, the cutoff's release (after a zero-row
    mark) or the paced release that does not advance the floor included,
    counts as no progress."""
    owner, db = world["owner"], world["db"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    _bulk_events(setup, 12)
    if kind == "mark":
        world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
        _add_consumers(setup, owner, ["projector:claude:9:9:lag"],
                       _feed_state(setup)[2])
    if kind == "cut_release":
        # A cut with no consumer to overtake: its mark updates 0 rows.
        world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    op_kind = "release" if kind == "cut_release" else kind
    conn = _connect(world["path"])
    real_write = owner._prune_write
    budget = owner.TxBudget(max_rows=4)
    # The guard is the subject, not timing: a frozen prune clock keeps
    # admission deterministic. On the real clock a runner stall inside one
    # iteration's write left an inflated estimate that refused the next
    # iteration's unit, so no write of the kind was attempted.
    world["mp"].setattr(owner, "_prune_clock", lambda: 1000.0, raising=False)

    def state():
        return (_feed_state(setup), _consumer(setup), _feed_seqs(setup),
                setup.execute(
                    "SELECT key FROM cache_meta WHERE key IN (?, ?)"
                    " ORDER BY key", (db.ACCOUNTING_WRITER_MARKER_KEY,
                                      db.ACCOUNTING_FEED_SUPPRESS_KEY)
                ).fetchall())

    for what in _INVALIDATIONS:
        if kind == "clear_leaked":
            setup.execute("INSERT OR IGNORE INTO cache_meta (key, value)"
                          " VALUES (?, 't')", (db.ACCOUNTING_WRITER_MARKER_KEY,))
        seen, undo = [], []

        def write(c, op, sql, params):
            if op != op_kind or seen:
                return real_write(c, op, sql, params)
            undo.append(_invalidate(setup, owner, db, what))
            before = state()
            result = real_write(c, op, sql, params)
            seen.append((result, before, state(), "cut" in params))
            return result

        world["mp"].setattr(owner, "_prune_write", write)
        result = owner._prune(conn, "claude", budget=budget,
                              tick_deadline=None, now=None)
        for step in undo:
            step()
        assert seen, (f"no {kind} write was attempted ({what})", result)
        written, before, after, at_cut = seen[0]
        if op_kind == "release":
            assert at_cut == (kind == "cut_release"), (
                kind, what, "precondition: the release kind")
        assert written.rows == 0 and before == after, (kind, what, written)
        assert result.outcome == "stale", (kind, what, result)
        if kind != "delete":
            # (A pair's DELETE follows a productive paced release.)
            assert not result.progressed, (
                "a write that changed nothing counted as progress", kind,
                what, result)


@pytest.mark.parametrize("recheck", ["sequences", "seconds"])
def test_a_zero_count_cut_is_carried_and_rechecked(world, recheck):
    """#1152 §5.3. Providers share one sequence, so the head can run more
    than the cutoff's event count ahead of the floor while the provider's
    own count cut is 0. Detects a zero cut re-read on every call (an OFFSET
    scan per prune) and one never recomputed: after
    ``FEED_CUTOFF_RECHECK_SEQ`` further sequences, or with no further
    sequence after ``FEED_CUTOFF_RECHECK_SECONDS``, the real cut must be
    found."""
    owner = world["owner"]
    mp = world["mp"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    mp.setattr(owner, "FEED_CUTOFF_EVENTS", 8)
    mp.setattr(owner, "FEED_CUTOFF_RECHECK_SEQ", 30, raising=False)
    clock = [1000.0]
    mp.setattr(owner, "_prune_clock", lambda: clock[0], raising=False)
    lag = "projector:claude:9:9:lag"
    _add_consumers(setup, owner, [lag], _feed_state(setup)[2])

    def other_provider(n):
        setup.executemany(
            "INSERT INTO accounting_change_feed (captured_at, provider,"
            " source_table, op) VALUES (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),"
            " 'codex', 'codex_session_entries', 'insert')", [()] * n)

    _entry(setup, "a", 1)
    other_provider(20)
    _entry(setup, "a", 2)
    conn = _probe_connection(world)
    reads = []
    conn.after = lambda sql: reads.append(sql) if " OFFSET " in sql.upper() \
        else None
    budget = owner.TxBudget()

    def prune():
        return owner._prune(conn, "claude", budget=budget, tick_deadline=None,
                            now=None)

    assert prune().outcome == "idle" and len(reads) == 1
    _bulk_events(setup, 7)
    assert owner._prune_due(setup, "claude", time.time()), (
        "precondition: a real count cut exists")
    assert prune().outcome == "idle" and len(reads) == 1, (
        "the carried zero cut was read again")
    assert _consumer(setup, lag)[4] == "live"
    if recheck == "sequences":
        other_provider(25)
        _entry(setup, "a", 3)
    else:
        clock[0] += 61.0
    result = prune()
    assert len(reads) > 1 and result.progressed, (reads, result)
    assert _consumer(setup, lag)[4:6] == ("rebuild_required", None)


@pytest.mark.parametrize("case", [
    "expired_consumer", "two_pruners", "failure", "contended", "drained"])
def test_paced_release_never_outruns_live_consumers_or_stacks(world, case):
    """#1152 §5.4 unit 4, §5.7. Detects events lost after a crash or a
    contended delete between a paced release and its delete (a released
    prefix over one batch, or one the next call does not drain before it
    reads the cut), a release that ignores an expired lease's
    acknowledgement, a second pruner stacking a release on one whose delete
    has not run, and a floor left ahead of the retained rows once a paced
    prefix has drained (within the window, a generation whose
    ``applied_seq`` lies in the released batch is unservable, as §5.4
    permits)."""
    owner = world["owner"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    budget = owner.TxBudget(max_rows=4)
    if case == "drained":
        _seed_two_paths(setup)
        _drive(owner, setup, Toy(owner))
    _bulk_events(setup, 12)
    events = _feed_seqs(setup)
    conn = _probe_connection(world)

    def drains_first():
        world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
        order = []

        def record(sql):
            if _statement(sql) == ("DELETE", "accounting_change_feed"):
                order.append("drain")
            elif " OFFSET " in sql.upper():
                order.append("cut")

        conn.after = record
        owner.prune_feed(conn, "claude", budget=owner.TxBudget(max_rows=8))
        conn.after = None
        assert order and order[0] == "drain", (
            "the next call read the cut before draining the released prefix",
            order)

    if case == "expired_consumer":
        hold = events[5]
        _add_consumers(setup, owner, ["projector:claude:9:9:expired"], hold,
                       until="2000-01-01T00:00:00.000Z")
        floors = []
        conn.after = lambda sql: floors.append(_feed_state(setup)[2])
        _prune_until_idle(owner, conn, budget=budget)
        conn.after = None
        assert max(floors) == hold == _feed_state(setup)[2], floors
        assert _feed_seqs(setup) == [seq for seq in events if seq > hold]
    elif case == "two_pruners":
        other = _probe_connection(world, timeout=0.2)
        bounds, stacked = [], []

        def dies(sql):
            if _statement(sql) == ("UPDATE", "accounting_feed_state"):
                raise _Crash("pruner A dies between its release and delete")

        def interleave(sql):
            if (_statement(sql) == ("UPDATE", "accounting_feed_state")
                    and not stacked):
                other.after = dies
                with pytest.raises(_Crash):
                    owner.prune_feed(other, "claude", budget=budget)
                other.after = None
                stacked.append((_feed_state(setup)[2], _released(setup)))

        conn.before = interleave
        conn.after = lambda sql: bounds.append(_released(setup))
        owner.prune_feed(conn, "claude", budget=budget)
        conn.before = conn.after = None
        assert stacked, "precondition: pruner B planned before A released"
        floor, prefix = stacked[0]
        assert 0 < prefix <= budget.max_rows, stacked
        assert max(bounds) <= budget.max_rows, (
            "a second release stacked on one whose delete had not run", bounds)
        assert _released(setup) == 0 and _feed_state(setup)[2] == floor
    elif case in ("failure", "contended"):
        blocker = sqlite3.connect(world["path"], isolation_level=None,
                                  timeout=10)
        _OPEN.append(blocker)

        def interrupt(sql):
            if _statement(sql) != ("UPDATE", "accounting_feed_state"):
                return
            if case == "failure":
                raise _Crash("dies between the paced release and its delete")
            if not blocker.in_transaction:
                blocker.execute("BEGIN IMMEDIATE")

        conn.after = interrupt
        if case == "failure":
            with pytest.raises(_Crash):
                owner.prune_feed(conn, "claude", budget=budget)
        else:
            try:
                assert owner.prune_feed(conn, "claude", budget=budget) == 0
            finally:
                conn.after = None
                if blocker.in_transaction:
                    blocker.execute("ROLLBACK")
        conn.after = None
        assert 0 < _released(setup) <= budget.max_rows
        drains_first()
    else:
        generation = owner.active_generation(setup, "claude")
        head = _feed_state(setup)[1]
        setup.execute("UPDATE read_model_generations SET applied_seq = ?"
                      " WHERE generation = ?",
                      (events[1], generation.generation))
        setup.execute("UPDATE accounting_feed_consumers SET acknowledged_seq"
                      " = ?, staged_through_seq = ? WHERE provider = 'claude'",
                      (head, head))
        assert owner.serving_generation(setup, "claude") is not None
        window, drained = [], []

        def watch(sql):
            statement = _statement(sql)
            if statement == ("UPDATE", "accounting_feed_state") and not window:
                window.append(owner.serving_generation(setup, "claude"))
            if (statement == ("DELETE", "accounting_change_feed")
                    and _released(setup) == 0):
                kept = set(_feed_seqs(setup))
                drained.append((_feed_state(setup)[2],
                                max(seq for seq in events if seq not in kept)))

        conn.after = watch
        _prune_until_idle(owner, conn, budget=budget)
        conn.after = None
        assert window == [None], window
        assert drained and all(floor == top for floor, top in drained), drained


def test_prune_restores_connection_state_and_caps_lock_waits(world):
    """#1152 §5.2. Detects a connection left in autocommit or with a changed
    busy timeout after a prune, including one that raises after a committed
    write; a prune that writes inside its caller's open transaction; an
    unbounded lock wait (a write that waits the connection's busy timeout,
    seconds, instead of the time its slice has left); and a lost count (a
    contended slice must return the events it already deleted, not
    raise)."""
    owner, mp = world["owner"], world["mp"]
    setup = _connect(world["path"])
    _arm(owner, setup)
    _bulk_events(setup, 40)
    conn = _probe_connection(world, legacy=True)
    conn.execute("PRAGMA busy_timeout = 4321")

    def settings():
        return (conn.isolation_level,
                conn.execute("PRAGMA busy_timeout").fetchone()[0])

    budget = owner.TxBudget(max_rows=4)
    assert owner.prune_feed(conn, "claude", budget=budget) == 4
    assert settings() == ("", 4321)
    conn.execute("INSERT INTO cache_meta (key, value) VALUES ('t7', 'x')")
    assert conn.in_transaction, "the implicit transaction no longer opens"
    conn.rollback()

    floor = _feed_state(setup)[2]
    real_wal = owner._wal_after_commit

    def boom(c):
        raise RuntimeError("after a committed write")

    mp.setattr(owner, "_wal_after_commit", boom)
    with pytest.raises(RuntimeError):
        owner.prune_feed(conn, "claude", budget=budget)
    mp.setattr(owner, "_wal_after_commit", real_wal)
    assert _feed_state(setup)[2] > floor, "the committed write was lost"
    assert settings() == ("", 4321)

    conn.execute("INSERT INTO cache_meta (key, value) VALUES ('t7', 'x')")
    snapshot = (_feed_state(setup), _feed_seqs(setup))
    assert owner.prune_feed(conn, "claude", budget=budget) == 0
    assert (_feed_state(setup), _feed_seqs(setup)) == snapshot
    assert conn.in_transaction
    conn.rollback()

    blocker = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
    _OPEN.append(blocker)
    real_write = owner._prune_write
    attempts = []

    def write(c, op, sql, params):
        busy = c.execute("PRAGMA busy_timeout").fetchone()[0]
        result = real_write(c, op, sql, params)
        attempts.append((op, busy, result))
        if op == "delete" and result.rows and not blocker.in_transaction:
            blocker.execute("BEGIN IMMEDIATE")
        return result

    mp.setattr(owner, "_prune_write", write)
    slow = owner.TxBudget(max_rows=512, max_ms=40.0)
    started = time.monotonic()
    try:
        n = owner.prune_feed(conn, "claude", budget=slow)
    finally:
        if blocker.in_transaction:
            blocker.execute("ROLLBACK")
    wall = time.monotonic() - started
    mp.setattr(owner, "_prune_write", real_write)
    deleted = [r.rows for op, _busy, r in attempts
               if op == "delete" and r.outcome == "ok"]
    contended = [(busy, r) for _op, busy, r in attempts
                 if r.outcome == "contended"]
    assert n == sum(deleted) > 0, (n, attempts)
    assert contended, ("precondition: a write met the held writer lock",
                       attempts)
    for busy, r in contended:
        assert 1 <= busy <= math.ceil(slow.max_ms), busy
        assert r.elapsed_ms <= busy + 100.0, (busy, r)
    assert wall < 1.0, wall
    assert settings() == ("", 4321)


# ── generation leases and collection ────────────────────────────────────────

def test_collection_honors_live_readers_and_refuses_late_ones(world):
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    first = owner.active_generation(conn, "claude").generation
    conn.execute("BEGIN IMMEDIATE")
    token = db.accounting_rebuild_transition(conn, "claude", "owner")
    db.accounting_complete_rebuild(conn, "claude", token)
    conn.commit()
    _drive(owner, conn, applier)
    assert owner.load_generation(conn, first).state == "superseded"
    live = _live_other_holder(db)
    lease = owner.acquire_generation_lease(conn, first, "reader", holder=live)
    assert lease is not None
    owner.collect_step(conn, budget=owner.TxBudget(max_rows=1))
    assert owner.load_generation(conn, first).state == "retiring"
    assert conn.execute("SELECT COUNT(*) FROM read_model_fences"
                        " WHERE generation = ?", (first,)).fetchone()[0]
    assert owner.acquire_generation_lease(conn, first, "reader") is None
    soon = time.time() + 400
    owner.renew_leases(conn, holder=live, now=soon)
    assert conn.execute(
        "SELECT lease_until FROM read_model_generation_leases WHERE holder = ?",
        (live,)).fetchone()[0] == lease.lease_until
    # The reader's process dies: its unexpired lease no longer blocks.
    conn.execute("UPDATE read_model_generation_leases SET holder = ?",
                 ("999999999:gone",))
    batches = 0
    while owner.load_generation(conn, first) is not None:
        owner.collect_step(conn, budget=owner.TxBudget(max_rows=1))
        batches += 1
        if owner.load_generation(conn, first) is not None:
            assert owner.acquire_generation_lease(
                conn, first, "reader") is None
        assert batches < 100
    assert conn.execute("SELECT COUNT(*) FROM read_model_fences"
                        " WHERE generation = ?", (first,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM read_model_generation_leases"
                        " WHERE generation = ?", (first,)).fetchone()[0] == 0
    served, _generation = _served(owner, conn)
    assert served == _oracle(conn)


def test_renewal_extends_only_half_expired_admissible_leases(world):
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    _drive(owner, conn, Toy(owner))
    generation = owner.active_generation(conn, "claude").generation
    lease = owner.acquire_generation_lease(conn, generation, "reader")
    owner.renew_leases(conn, now=time.time() + 60)
    assert conn.execute(
        "SELECT lease_until FROM read_model_generation_leases").fetchone()[0] \
        == lease.lease_until
    owner.renew_leases(conn, now=time.time() + 400)
    assert conn.execute(
        "SELECT lease_until FROM read_model_generation_leases").fetchone()[0] \
        > lease.lease_until


def _superseded(owner, conn, digest):
    conn.execute("BEGIN IMMEDIATE")
    generation = owner._insert_generation(
        conn, "claude", digest, state="superseded",
        epoch=_feed_state(conn)[0], now=time.time())
    conn.commit()
    return generation


def test_lease_maintenance_releases_only_its_own_builder_leases(world):
    """#862 T9 ruling 3. Detects: the owner's lease maintenance deleting the
    reader lease a publication was built from, which lets collection retire
    the generation a published value still describes."""
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    _drive(owner, conn, Toy(owner))
    read_from = _superseded(owner, conn, "reader-digest")
    built = _superseded(owner, conn, "builder-digest")
    assert owner.acquire_generation_lease(conn, read_from, "reader")
    assert owner.acquire_generation_lease(conn, built, "builder")
    owner.maintain_generation_leases(conn)
    held = dict(conn.execute(
        "SELECT generation, purpose FROM read_model_generation_leases"
        " WHERE holder = ?", (owner.process_holder(),)).fetchall())
    assert held.get(read_from) == "reader", held
    assert built not in held, held


def test_reader_leases_follow_the_publication_they_back(world):
    """A reader lease follows the INSTALLED publication (§5.5 amendment 5a,
    *Leases*): builds that capture a replacement generation and are then
    rejected or kept, twice, leave the installed publication's lease in
    place; it is released only once the replacement is installed. Detects:
    a reader lease released while the publication built from it is still
    the one served (two rejected captures of a replacement generation drop
    it, so collection can retire the generation a published value still
    describes), or one kept forever (collection blocked)."""
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    _drive(owner, conn, Toy(owner))
    world["mp"].setattr(owner, "_PUBLISHED_READERS", {})
    first = _superseded(owner, conn, "first-digest")
    second = owner.active_generation(conn, "claude").generation

    def readers():
        return {g for g, purpose in conn.execute(
            "SELECT generation, purpose FROM read_model_generation_leases"
            " WHERE holder = ?", (owner.process_holder(),))
            if purpose == "reader"}

    assert owner.hold_reader_leases(conn, [first])
    assert readers() == {first}
    owner.note_installed("claude", first)
    for attempt in ("first", "second"):
        # A build captures the replacement generation and is rejected.
        assert owner.hold_reader_leases(conn, [second])
        assert readers() == {first, second}, (
            f"the {attempt} rejected capture released the installed "
            "publication's lease")
    owner.note_installed("claude", second)
    assert owner.hold_reader_leases(conn, [second])
    assert readers() == {second}, "the replaced publication's lease"
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE read_model_generations SET state = 'retiring'"
                 " WHERE generation = ?", (first,))
    conn.commit()
    assert not owner.hold_reader_leases(conn, [first]), (
        "a retiring generation admits no reader")


def test_an_older_digests_generation_is_collected(world):
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    conn.execute("BEGIN IMMEDIATE")
    # Activated, and last maintained, by an older binary.
    old = owner._insert_generation(conn, "claude", "olddigest",
                                   state="active",
                                   epoch=_feed_state(conn)[0],
                                   now=time.time() - 86400)
    conn.commit()
    _drive(owner, conn, Toy(owner))
    ours = owner.active_generation(conn, "claude").generation
    while owner.collect_step(conn):
        pass
    assert owner.load_generation(conn, old) is None
    assert owner.load_generation(conn, ours).state == "active"


# ── the owner-phase fallback capture ────────────────────────────────────────

@pytest.mark.parametrize("limit", ["events", "bytes", "writes", "elapsed",
                                   "lease", "none"])
def test_owner_phase_capture_respects_all_four_limits(world, limit):
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    for tokens in (53, 59, 61):
        _entry(conn, "b", tokens)
    consumer = _consumer(conn)
    budget = owner.TxBudget(**BIG)
    read_cut = lambda c: c.execute(  # noqa: E731
        "SELECT COUNT(*) FROM session_entries").fetchone()[0]
    if limit == "events":
        budget = owner.TxBudget(max_rows=2, max_ms=60_000)
    elif limit == "bytes":
        budget = owner.TxBudget(max_bytes=64, max_ms=60_000)
    elif limit == "writes":
        applier.extra_writes = 600
    elif limit == "elapsed":
        budget = owner.TxBudget(max_ms=5)

        def read_cut(c):
            time.sleep(0.05)
            return 0
    elif limit == "lease":
        owner._FENCES.clear()
    result = owner.owner_phase_capture(conn, ["claude"], read_cut=read_cut,
                                       applier=applier, budget=budget)
    if limit == "none":
        assert result.captured and result.value == 8
        served, generation = _served(owner, conn)
        assert served == _oracle(conn)
        assert generation.applied_seq == _feed_state(conn)[1]
        return
    assert (result.captured, result.reason) == (False, limit)
    assert _consumer(conn) == consumer
    assert not conn.in_transaction
    generation = owner.active_generation(conn, "claude")
    assert generation.applied_seq < _feed_state(conn)[1]


def test_build_capture_fallback_keeps_the_cut_it_read_inside_its_commit(
        world):
    """§5.5 step 2 and its handoff (amendment 5a): the build's fallback
    applies the tail under the cache writer flock and opens the build's cut
    handle before releasing it, so a writer that takes the flock, as every
    feed writer does, commits only after the handle pinned its snapshot,
    and the build serves the cut the fallback made. Detects: a fallback
    that releases the writer flock (or never takes it) before the handle's
    first read, so a hook commit landing between the two (sustained writes)
    leaves the build with no cut and on its cold builder (#862 F11)."""
    import fcntl
    import threading
    import _cctally_core
    from _lib_cache_writer_lock import (
        acquire_ordered_flocks,
        release_cache_writer_flocks,
    )
    owner = world["owner"]
    mp = world["mp"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    _entry(conn, "b", 53)  # the tail the build's capture must apply
    head = _feed_state(conn)[1]
    # The tick's projector loses its race (another commit after its run),
    # so only the fallback can make the cut match.
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    real = owner.owner_phase_capture
    raced = []

    errors: list = []

    def writer():
        # A feed writer: the cache writer flock first, then its commit.
        held = acquire_ordered_flocks(
            [(_cctally_core.CACHE_LOCK_PATH, fcntl.LOCK_EX)], timeout=10)
        if held is None:
            errors.append("the feed writer never took the writer flock")
            return
        try:
            # Its own connection, closed on its own thread.
            racer = sqlite3.connect(world["path"], isolation_level=None,
                                    timeout=10)
            try:
                raced.append(_entry(racer, "a", 59))
            finally:
                racer.close()
        except BaseException as exc:  # surfaced after the join
            errors.append(exc)
        finally:
            release_cache_writer_flocks(held)

    racers = []

    def racing(c, providers, **kwargs):
        result = real(c, providers, **kwargs)
        thread = threading.Thread(target=writer)  # commits right after it
        thread.start()
        racers.append(thread)
        time.sleep(0.5)  # a writer that does not wait for the flock wins
        return result

    mp.setattr(owner, "owner_phase_capture", racing)
    _wide_handoff_d4(mp, owner)
    cut = owner.build_capture(("claude",), may_project=True)
    for thread in racers:
        thread.join(15)
    assert errors == [] and not any(t.is_alive() for t in racers), errors
    assert raced, "non-vacuity: the fallback ran and a writer raced it"
    assert _feed_state(conn)[1] > head, "non-vacuity: the head moved"
    assert cut is not None, "the racing commit left the build with no cut"
    assert cut.of("claude").head_seq == head == cut.of("claude").applied_seq


def test_frozen_payload_codec_keeps_zone_names_and_refuses_foreign_classes(
        world):
    """§5.6 persisted freeze (#862 F13): a decoded payload equals what was
    encoded, a named fixed-offset zone included, and a payload naming any
    class outside the freeze's own allowlist is refused before anything is
    constructed. Detects: a restarted dashboard publishing a timestamp
    whose zone lost its name, and a ``cache.db`` row that makes the serving
    process instantiate an arbitrary program class (an enum, a named tuple
    or a dataclass the freeze never stores)."""
    import datetime as dt
    import _cctally_read_model_owner as owner
    import _cctally_read_model_serving as serving
    named = dt.timezone(dt.timedelta(hours=5, minutes=30), "IST")
    moment = dt.datetime(2026, 7, 4, 12, 0, tzinfo=named)
    back = serving.decode(serving.encode({"at": moment}))["at"]
    assert back == moment and back.tzname() == "IST", back.tzname()
    built = []

    class _Spy:
        def __init__(self, *args, **kwargs):
            built.append(args)

        @classmethod
        def _make(cls, values):
            built.append(tuple(values))
            return cls()

    world["mp"].setattr(owner, "_FreezeSpy", _Spy, raising=False)
    for node in ({"en": "_cctally_read_model_owner:_FreezeSpy", "v": 1},
                 {"nt": "_cctally_read_model_owner:_FreezeSpy", "v": [1]},
                 {"dc": "_cctally_read_model_owner:CaptureResult",
                  "f": [["captured", True]]}):
        with pytest.raises((TypeError, ValueError)):
            serving.decode(node)
    assert built == [], "a foreign class was constructed"
    with pytest.raises(TypeError):
        serving.encode(owner.CaptureResult(True))


# ── frozen publication ──────────────────────────────────────────────────────

def test_frozen_publication_persists_once_per_compatibility_key(world):
    owner = world["owner"]
    conn = _connect(world["path"])
    _arm(owner, conn)
    compat = owner.current_compat(conn, "claude")
    first = owner.FrozenSourceResult(compat, b"one", "t1")
    owner.persist_frozen(conn, "claude", first)
    owner.persist_frozen(conn, "claude",
                         owner.FrozenSourceResult(compat, b"two", "t2"))
    assert owner.load_frozen(conn, "claude", compat) == first
    other = compat._replace(rebuild_token="next")
    assert owner.load_frozen(conn, "claude", other) is None
    for changed in (compat._replace(kernel=compat.kernel + 1),
                    compat._replace(pricing_digest="x"),
                    compat._replace(store_incarnation="y")):
        assert owner.load_frozen(conn, "claude", changed) is None
    owner.persist_frozen(conn, "claude",
                         owner.FrozenSourceResult(other, b"three", "t3"))
    assert owner.load_frozen(conn, "claude", compat) is None
    assert owner.load_frozen(conn, "claude", other).payload == b"three"




# ── pruning keeps an expired consumer's events (P2-3) ───────────────────────

def test_an_expired_consumer_resumes_without_a_bootstrap_until_the_cutoff(
        world):
    """Detects pruning that drops an expired consumer's events before the
    cutoff: every dashboard or TUI start more than ten minutes after the last
    one would rebuild the whole projection history instead of resuming."""
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    _drive(owner, conn, applier)
    name = owner.consumer_name("claude", owner.pricing_digest("claude"))
    generation = owner.active_generation(conn, "claude").generation

    def stop_owner():
        conn.execute("UPDATE accounting_feed_consumers SET lease_until ="
                     " '2000-01-01T00:00:00.000Z' WHERE name = ?", (name,))
        owner._FENCES.clear()

    stop_owner()
    ack = _consumer(conn, name)[1]
    for tokens in (71, 73, 79):
        _entry(conn, "b", tokens)
    # The hook's maintenance prune, with no dashboard running.
    owner.prune_feed(conn, "claude", budget=owner.TxBudget(**BIG))
    assert _feed_state(conn)[2] <= ack
    pages = sum(1 for call in applier.calls if call[0] == "page")
    _drive(owner, conn, applier, holder="424242:next-process")
    served, resumed = _served(owner, conn)
    assert resumed.generation == generation
    assert sum(1 for call in applier.calls if call[0] == "page") == pages
    assert served == _oracle(conn)

    # Past the cutoff the expired consumer is dropped and re-enrols.
    stop_owner()
    world["mp"].setattr(owner, "FEED_CUTOFF_EVENTS", 3)
    for tokens in range(10):
        _entry(conn, "a", tokens)
    owner.prune_feed(conn, "claude", budget=owner.TxBudget(**BIG))
    assert _consumer(conn, name)[4:6] == ("rebuild_required", None)
    _drive(owner, conn, applier, holder="424243:later-process")
    served, rebuilt = _served(owner, conn)
    assert rebuilt.generation != generation
    assert served == _oracle(conn)


# ── the owner phase redelivers missing triggers (P3-1) ─────────────────────

def test_the_owner_phase_redelivers_missing_triggers_before_arming(world):
    """Detects an owner phase that arms a store whose 054 triggers were never
    delivered (a crash after the dispatcher's stamp): the feed would stay
    silent while the projections looked servable."""
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    conn.execute(f"DROP TRIGGER {db.ACCOUNTING_READ_MODEL_TRIGGERS[0]}")
    assert _arm(owner, conn).armed
    assert {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        " AND name LIKE 'trg_rm_%'")} == set(db.ACCOUNTING_READ_MODEL_TRIGGERS)


# ── enrolment probes a holder outside its write transaction (P3-6) ─────────

def test_enrol_probes_the_lease_holder_outside_its_write_transaction(world):
    """Detects an enrolment that runs the holder liveness probe (which may
    spawn ``ps``) while holding ``BEGIN IMMEDIATE``, blocking every writer
    for the probe's duration."""
    owner = world["owner"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    _drive(owner, conn, Toy(owner))
    name = owner.consumer_name("claude", owner.pricing_digest("claude"))
    conn.execute("UPDATE accounting_feed_consumers SET lease_owner = ?"
                 " WHERE name = ?", ("999999999:gone", name))
    owner._FENCES.clear()
    probes = []
    real = owner.holder_alive

    def probe(holder):
        probes.append(conn.in_transaction)
        return real(holder)

    world["mp"].setattr(owner, "holder_alive", probe)
    owner.enrol(conn, "claude", owner.pricing_digest("claude"))
    assert probes and not any(probes), probes


# ── the owner-thread tick (#862 T7) ─────────────────────────────────────────

def _fresh_process(owner):
    """Forget this process's owner state, as a restart would."""
    owner._FENCES.clear()
    for name in ("_OWNER_STATE", "_DIAG_LAST", "_OWNER_ARM_RETRY_AT",
                 "_PRUNE_WIDTH", "_PRUNE_EST", "_PRUNE_PLAN", "_PRUNE_MARKED",
                 "_PRUNE_OWED", "_PRUNE_TURN"):
        state = getattr(owner, name, None)
        if state is not None:
            state.clear()


def _tick_until(owner, done, *, ticks=200):
    for _ in range(ticks):
        owner.owner_tick()
        if done():
            return
    raise AssertionError("the owner tick never reached the condition")


def _hook_log():
    import _cctally_core
    path = _cctally_core.HOOK_TICK_LOG_PATH
    return path.read_text() if path.exists() else ""


def _wal_backlog_world(world, *, size_trigger=None):
    """A store whose WAL holds over 1,000 frames no checkpoint copied (a
    writer with the automatic checkpoint off left them, as the startup sync
    did in D-TC1's U7j), and the owner phase still due."""
    owner = world["owner"]
    import _lib_wal_checkpoint as wal
    world["mp"].delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    if size_trigger is not None:
        world["mp"].setattr(wal, "SIZE_TRIGGER_BYTES", size_trigger)
    filler = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
    _OPEN.append(filler)
    filler.execute("PRAGMA wal_autocheckpoint = 0")
    filler.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't')")
    filler.execute("CREATE TABLE fix3_backlog (b BLOB)")
    filler.execute("BEGIN")
    for _ in range(1500):
        filler.execute("INSERT INTO fix3_backlog VALUES (randomblob(4000))")
    filler.execute("COMMIT")
    _entry(filler, "a", 3)
    _fresh_process(owner)
    return owner


def test_owner_tick_arms_its_connection_before_the_owner_phase_writes(world):
    """#862 fix round 2 (D-TC1 Q2): ``owner_tick``'s fresh connection ran the
    054 owner phase before anything armed its writer-owned checkpoints, so
    the arm's commit kept SQLite's automatic checkpoint: in U7j it copied
    84,736 un-backfilled frames into the main file inside the commit, a
    3,513 ms writer-lock hold. On the tick's connection the arm must run with
    ``wal_autocheckpoint`` 0, and the owner phase must not write the main
    file. Detects: an owner write connection left at SQLite's default."""
    owner = _wal_backlog_world(world)
    from test_901_sync_transactions import _main_file_digest, _shm_backfill
    path = world["path"]
    seen, entry, after = [], [], []
    real_seed, real_arm = owner._seed_alias_counts, owner.arm_owner_phase

    def seed(conn):
        seen.append(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
        return real_seed(conn)

    def arm(conn, **kw):
        entry.append((_shm_backfill(path), _main_file_digest(path)))
        report = real_arm(conn, **kw)
        after.append(_main_file_digest(path))
        return report

    world["mp"].setattr(owner, "_seed_alias_counts", seed)
    world["mp"].setattr(owner, "arm_owner_phase", arm)
    owner.owner_tick()

    assert entry and after, "the tick ran the owner phase"
    (max_frame, backfilled), before = entry[0]
    assert max_frame - backfilled >= 1000, (
        "precondition: a backlog the automatic checkpoint would copy",
        max_frame, backfilled)
    assert seen == [0], (
        "the arm ran with SQLite's automatic checkpoint", seen)
    assert after[0] == before, (
        "the owner phase's commits checkpointed the backlog into the main "
        "file inside the writer lock")


def test_owner_phase_commits_still_feed_the_wal_checkpoint_policy(world):
    """#862 fix round 2 (D-TC1 Q2): once the owner connection owns its
    checkpoints, the policy's post-commit checkpoint must still copy what
    every owner transaction committed (here with a size trigger every commit
    reaches), so the WAL is checkpointed after the owner phase. The arm's,
    the seeds' and the leases' commits bypassed the policy, so their frames
    waited for the 60 s timer. Detects: an owner commit whose frames the
    policy never counts."""
    owner = _wal_backlog_world(world, size_trigger=1)
    from test_901_sync_transactions import _shm_backfill
    owner.owner_tick()
    max_frame, backfilled = _shm_backfill(world["path"])
    assert backfilled == max_frame, (
        "frames the owner tick committed stayed un-checkpointed",
        max_frame, backfilled)


def test_the_arm_hold_excludes_its_post_commit_checkpoint(world):
    """#862 M-FULL2 finding (c): ``ArmReport.lock_holds_ms['arm']`` reported
    3,513 ms for a 33.5 ms arm transaction, because it was timed through
    ``_commit``, whose post-commit step (``_wal_after_commit``) ran a
    3,480 ms size-triggered checkpoint after the commit, outside the writer
    lock. With a forced large post-commit checkpoint every step's hold must
    stay its transaction's, and the checkpoint must be reported on its own.
    Detects: post-commit WAL work counted as a D4 hold, or not reported."""
    owner = _wal_backlog_world(world, size_trigger=1)
    import _lib_wal_checkpoint as wal
    real, stall, ran = wal.after_commit, 0.3, []

    def after_commit(conn):
        result = real(conn)
        ran.append(True)
        time.sleep(stall)
        return result

    world["mp"].setattr(wal, "after_commit", after_commit)
    conn = _connect(world["path"])
    report = owner.arm_owner_phase(conn)

    assert report.armed and "arm" in report.lock_holds_ms and ran
    holds = dict(report.lock_holds_ms)
    assert all(ms < stall * 1000.0 for ms in holds.values()), (
        "a hold counted the post-commit checkpoint", holds)
    post = dict(report.post_commit_wal_ms)
    assert set(post) == set(holds)
    assert all(ms >= stall * 1000.0 for ms in post.values()), post


class _CountedConnection(sqlite3.Connection):
    """A connection that stretches one counted statement (``spec["sql"]``)
    by ``spec["delay"]`` seconds before it runs, calls ``spec["after"]``
    once it has run, and logs every ``BEGIN`` and count it executes in
    ``spec["log"]``."""

    spec = None

    def execute(self, sql, *args):
        spec = self.spec
        if spec is None:
            return super().execute(sql, *args)
        if sql.lstrip().upper().startswith("BEGIN"):
            spec["log"].append(sql.strip().upper())
            spec.setdefault("begun_at", []).append(time.perf_counter())
            return super().execute(sql, *args)
        if sql != spec["sql"]:
            return super().execute(sql, *args)
        spec["log"].append("COUNT")
        if spec.get("delay"):
            time.sleep(spec["delay"])
        cursor = super().execute(sql, *args)
        if spec.get("after") is not None:
            spec["after"](self)
        return cursor


def _counted_connection(world, **spec):
    conn = sqlite3.connect(world["path"], isolation_level=None, timeout=10,
                           factory=_CountedConnection)
    conn.execute(TOY_DDL)
    _OPEN.append(conn)
    owner = world["owner"]
    spec["sql"] = dict((key, sql) for key, _p, sql
                       in owner._count_sources())["session_entries"]
    spec.setdefault("log", [])
    return conn, spec


def _count_row(conn, sql):
    n, seeded = conn.execute(
        "SELECT n, seeded FROM read_model_counts"
        " WHERE count_key = 'session_entries'").fetchone()
    return (n, seeded), (conn.execute(sql).fetchone()[0], 1)


@pytest.mark.parametrize("phase", ["first", "reseed"])
def test_a_cold_count_seed_scans_outside_the_writer_lock(world, phase):
    """#862 R3-E R1: R3-D's full-size dashboard arm (U7P) held the writer
    lock 1,403 and 1,459 ms in ``seed:session_entries`` (acquisition
    0.007 ms, commit 0.09 ms): the count scanned a cold table inside the
    lock, and every hook-tick and ingest writer waited that long, against
    F3.2's count-seed bound of under 1 s. With the counted statement alone
    stretched by 1.5 s, at the first arm and at the reseed after a rebuild
    transition unseeded the count, the seed's recorded hold stays a few
    milliseconds and the seeded count is exact. Detects: a count seed that
    scans under the writer lock."""
    owner, db = world["owner"], world["db"]
    conn, spec = _counted_connection(world, delay=1.5)
    _seed_two_paths(conn)
    if phase == "reseed":
        assert _arm(owner, conn).armed
        conn.execute("BEGIN IMMEDIATE")
        db.accounting_rebuild_transition(conn, "claude", "writer")
        conn.commit()
        assert _count_row(conn, spec["sql"])[0][1] == 0, (
            "precondition: the transition unseeded the count")
    conn.spec = spec
    # The measured hold must be the seed's own work. The arm path runs with
    # automatic collection enabled, and in file order a full collection
    # comes due around here (one measured 108.7 ms over ~175k objects on
    # the runner, #1175), so it could land inside the seed's hold by
    # chance. Collecting first resets the generation counts; a count scanned
    # under the lock still holds it for the stretched 1.5 s.
    import gc
    gc.collect()
    report = _arm(owner, conn)
    conn.spec = None
    assert "session_entries" in report.seeded and "COUNT" in spec["log"], (
        "non-vacuity: the stretched count seeded", report.seeded)
    hold = report.lock_holds_ms["seed:session_entries"]
    assert hold < 50.0, (
        f"the count seed held the writer lock {hold:.1f} ms while its "
        "1.5 s count ran")
    got, want = _count_row(conn, spec["sql"])
    assert got == want, (got, want)


@pytest.mark.parametrize("racer", ["once", "every", "held"])
def test_a_count_seed_racing_a_writer_stays_exact(world, racer):
    """#862 R3-E R1: a count taken outside the writer lock is exact only if
    nothing committed between its snapshot and the write that seeds it.
    A second connection inserts and deletes entries between the count and
    the seeding write once (``once``: the seed retries), at every snapshot
    attempt (``every``: the seed falls back to its locked count), or holds
    the writer lock across the write (``held``: the write fails at once
    instead of waiting inside a busy handler). The seeded count equals a
    cold count, and the trigger-maintained count stays exact over later
    writes. Detects: a stale count seeded after a racing commit, or a seed
    that waits for a busy writer inside its upgrade."""
    owner = world["owner"]
    conn, spec = _counted_connection(world)
    _seed_two_paths(conn)
    other = sqlite3.connect(world["path"], isolation_level=None, timeout=10,
                            check_same_thread=False)
    _OPEN.append(other)
    raced: list = []
    release: list = []

    def after(_conn):
        snapshot = spec["log"][-2] == "BEGIN"
        if not snapshot or (racer != "every" and raced):
            return
        raced.append(time.perf_counter())
        if racer == "held":
            other.execute("BEGIN IMMEDIATE")
            timer = threading.Timer(0.5, lambda: other.execute("ROLLBACK"))
            timer.daemon = True
            timer.start()
            release.append(timer)
            return
        other.execute("BEGIN IMMEDIATE")
        _entry(other, "a", 11)
        _entry(other, "b", 13)
        gone = _entry(other, "a", 17)
        other.execute("DELETE FROM session_entries WHERE id = ?", (gone,))
        other.commit()

    spec["after"] = after
    conn.spec = spec
    try:
        report = _arm(owner, conn)
    finally:
        conn.spec = None
        for timer in release:
            timer.join(5)
    assert raced, ("non-vacuity: a writer raced the snapshot count",
                   spec["log"])
    assert "session_entries" in report.seeded
    counts = [i for i, item in enumerate(spec["log"]) if item == "COUNT"]
    assert len(counts) >= 2, ("the raced count was seeded", spec["log"])
    final_begin = spec["log"][counts[-1] - 1]
    if racer == "once":
        assert final_begin == "BEGIN", (
            "a single race left the snapshot path", spec["log"])
    else:
        assert final_begin == "BEGIN IMMEDIATE", (
            "the seed never fell back to its locked count", spec["log"])
    if racer == "held":
        # The failed write did not wait for the holder's 0.5 s: the retry's
        # snapshot began at once.
        retry = min(at for at in spec["begun_at"] if at > raced[0])
        assert retry - raced[0] < 0.25, (
            f"the seed waited {(retry - raced[0]) * 1000:.0f} ms for a busy "
            "writer inside its upgrade")
    got, want = _count_row(conn, spec["sql"])
    assert got == want, ("the seeded count is stale", got, want)
    for tokens in (3, 5, 7):
        _entry(conn, "a", tokens)
    conn.execute("DELETE FROM session_entries WHERE id = (SELECT MAX(id)"
                 " FROM session_entries)")
    got, want = _count_row(conn, spec["sql"])
    assert got == want, ("the maintained count drifted", got, want)


def test_owner_tick_arms_when_needed_and_bounds_each_projector_run(world):
    """Detects an owner thread that re-runs the owner phase on every tick
    (its count seeds take the store lock), never re-runs it after a Claude
    wipe (counts stay unseeded until restart) or a downgrade and re-upgrade
    in the same process (the store stays disarmed), projects past the 250 ms
    tick budget, or runs without the real applier registered."""
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't')")
    _entry(conn, "a", 3)
    arms, runs = [], []
    real_arm, real_run = owner.arm_owner_phase, owner.run_projector

    def arm(c, **kw):
        arms.append(1)
        return real_arm(c, **kw)

    def run(c, provider, **kw):
        runs.append((provider, kw["tick_deadline"] - time.monotonic(),
                     owner.DEFAULT_APPLIER))
        return real_run(c, provider, **kw)

    world["mp"].setattr(owner, "arm_owner_phase", arm)
    world["mp"].setattr(owner, "run_projector", run)
    _fresh_process(owner)
    owner.owner_tick()
    owner.owner_tick()
    assert arms == [1]
    assert {provider for provider, _, _ in runs} == {"claude", "codex"}
    assert all(0 < left <= owner.OWNER_TICK_SECONDS for _, left, _ in runs)
    import _cctally_read_model_apply
    assert all(applier is _cctally_read_model_apply.APPLIER
               for _, _, applier in runs)
    assert owner.active_generation(conn, "claude") is not None

    # A Claude wipe mid-process unseeds its counts: the next tick reseeds.
    conn.execute("BEGIN IMMEDIATE")
    db.accounting_rebuild_transition(conn, "claude", "writer")
    conn.commit()
    seeded = ("SELECT seeded FROM read_model_counts"
              " WHERE count_key = 'session_entries'")
    assert conn.execute(seeded).fetchone() == (0,)
    owner.owner_tick()
    assert len(arms) == 2
    assert conn.execute(seeded).fetchone() == (1,)
    owner.owner_tick()
    assert len(arms) == 2

    # A downgrade, then the next tick's open re-upgrades: it re-arms.
    registry = list(db._CACHE_MIGRATIONS)
    head_053 = [migration.name for migration in registry].index(
        db.ACCOUNTING_READ_MODELS_MIGRATION)
    db._recover_version_ahead(conn, registry[:head_053], "cache.db")
    assert not db.accounting_feed_armed(conn)
    owner.owner_tick()
    assert db.accounting_feed_armed(conn)


@pytest.mark.parametrize("states,pending", [
    (("working", "caught_up"), True),
    (("caught_up", "caught_up"), False),
])
def test_owner_tick_reports_projection_its_deadline_cut_short(
        world, states, pending):
    """#862 M1 D3: the dashboard runs extra owner ticks only while the last
    one left projection work; a flag stuck on would raise steady-state duty,
    one never set leaves the bootstrap at one tick per iteration."""
    owner = world["owner"]
    _fresh_process(owner)
    world["mp"].setattr(owner, "_owner_phase_due", lambda *a: False)
    answers = iter(states)
    world["mp"].setattr(owner, "run_projector", lambda c, provider, **kw: (
        owner.ProjectorProgress(provider, state=next(answers))))
    owner.owner_tick()
    assert owner.catch_up_pending() is pending


def test_owner_tick_owes_and_rotates_deferred_prunes(world):
    """#1152 §5.8. Detects a projector or a fixed provider order that
    starves pruning: a tail prune its tick deadline cut short must write
    nothing and be owed, and the next tick must run it before projecting
    and count it as progress; a provider the first one's projection skipped
    is pruned at the start of the next tick; with both owed the starting
    provider rotates; a contended owed prune stays owed and keeps the
    catch-up cadence pending."""
    owner, mp = world["owner"], world["mp"]
    conn = _connect(world["path"])
    _arm(owner, conn)
    _bulk_events(conn, 8)
    events = _feed_seqs(conn)
    floor = _feed_state(conn)[2]
    store = owner._store_identity(conn)

    progress = owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                                   applier=Toy(owner),
                                   tick_deadline=time.monotonic() - 1.0)
    assert progress.pruned == 0 and _feed_seqs(conn) == events, (
        "the projector's tail pruned past its tick deadline", progress.pruned)
    assert _feed_state(conn)[2] == floor

    calls = []
    real_prune = owner._prune

    def prune(c, provider, **kw):
        result = real_prune(c, provider, **kw)
        calls.append(("prune", provider, result))
        return result

    def project(c, provider, **kw):
        calls.append(("project", provider, None))
        return owner.ProjectorProgress(provider, state="caught_up")

    mp.setattr(owner, "_prune", prune)
    mp.setattr(owner, "run_projector", project)
    mp.setattr(owner, "_owner_phase_due", lambda *a: False)
    owner.owner_tick()
    assert calls[0][:2] == ("prune", "claude") and calls[0][2].deleted > 0, (
        "the owed prune did not run first", calls)
    assert ("project", "claude", None) in calls
    assert owner.last_tick_advanced() and not owner.catch_up_pending()

    first, second = owner.PROVIDERS

    def slow(c, provider, **kw):
        calls.append(("project", provider, None))
        if provider == first:
            time.sleep(max(0.0, kw["tick_deadline"] - time.monotonic()) + 0.002)
        return owner.ProjectorProgress(provider, state="caught_up")

    mp.setattr(owner, "run_projector", slow)
    calls.clear()
    owner.owner_tick()
    assert [p for kind, p, _ in calls if kind == "project"] == [first]
    assert owner.catch_up_pending()
    calls.clear()
    owner.owner_tick()
    assert calls[0][:2] == ("prune", second), (
        "the provider the first one's projection skipped was not pruned "
        "first", calls)

    mp.setattr(owner, "run_projector", project)
    orders = []
    for _ in range(2):
        owner._PRUNE_OWED.update((store, p) for p in owner.PROVIDERS)
        calls.clear()
        owner.owner_tick()
        orders.append([p for kind, p, _ in calls if kind == "prune"][:2])
    assert sorted(orders[0]) == sorted(owner.PROVIDERS), orders
    assert orders[1] == orders[0][::-1], ("the owed order never rotates",
                                          orders)

    _bulk_events(conn, 8)
    blocker = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
    _OPEN.append(blocker)

    def contended(c, provider, **kw):
        blocker.execute("BEGIN IMMEDIATE")
        try:
            result = real_prune(c, provider, **kw)
        finally:
            blocker.execute("ROLLBACK")
        calls.append(("prune", provider, result))
        return result

    mp.setattr(owner, "_prune", contended)
    owner._PRUNE_OWED.add((store, "claude"))
    calls.clear()
    owner.owner_tick()
    assert calls[0][:2] == ("prune", "claude"), calls
    assert calls[0][2].outcome == "contended", calls[0]
    assert owner.catch_up_pending(), "a contended owed prune was dropped"
    mp.setattr(owner, "_prune", prune)
    calls.clear()
    owner.owner_tick()
    assert calls[0][:2] == ("prune", "claude") and calls[0][2].deleted > 0
    assert not owner.catch_up_pending()

    # A lock error in the plan read finds no work, so it owes nothing (and
    # keeps an earlier debt): an owed turn every tick for a pair with
    # nothing to prune would hold the catch-up cadence on.
    _bulk_events(conn, 8)

    def locked(c, provider):
        raise sqlite3.OperationalError("database is locked")

    mp.setattr(owner, "_plan_read", locked)
    for owed_before in (False, True):
        if owed_before:
            owner._PRUNE_OWED.add((store, "claude"))
        result = real_prune(conn, "claude", budget=owner.TxBudget(),
                            tick_deadline=None, now=None)
        assert result.outcome == "contended", result
        assert ((store, "claude") in owner._PRUNE_OWED) == owed_before, (
            "a lock error before any work was found changed the debt",
            owed_before, owner._PRUNE_OWED)


def test_owner_tick_prunes_a_backlog_every_tick_once_caught_up(world):
    """#1152 §5.8. Detects a cadence that stalls: with projection caught up,
    a prune backlog larger than one slice must shrink on every successive
    owner tick (a productive tail slice owes nothing, and the next tick's
    tail prunes again) until it drains."""
    owner, mp = world["owner"], world["mp"]
    conn = _connect(world["path"])
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't')")
    _entry(conn, "a", 3)
    _fresh_process(owner)
    real_prune = owner._prune
    paused = [True]

    def prune(c, provider, **kw):
        if paused[0]:
            return owner.PruneSliceResult(0, False, "idle")
        return real_prune(c, provider, **kw)

    mp.setattr(owner, "_prune", prune)
    owner.owner_tick()
    assert owner.active_generation(conn, "claude") is not None
    _bulk_events(conn, owner.TxBudget().max_rows + 88)

    def caught_up():
        generation = owner.active_generation(conn, "claude")
        return (generation is not None
                and generation.applied_seq >= _feed_state(conn)[1])

    _tick_until(owner, caught_up)
    assert len(_feed_seqs(conn)) > owner.TxBudget().max_rows, (
        "precondition: a backlog over one slice is left")
    paused[0] = False
    shrank = []
    for _ in range(30):
        before = len(_feed_seqs(conn))
        if not before:
            break
        owner.owner_tick()
        shrank.append(before - len(_feed_seqs(conn)))
    assert not _feed_seqs(conn), ("the backlog never drained", shrank)
    assert len(shrank) >= 2 and all(n > 0 for n in shrank), shrank


@pytest.mark.parametrize("error", [
    sqlite3.OperationalError("database is locked"),
    ValueError("timestamp_utc must be ISO datetime"),
    RuntimeError("witness re-seek found no member"),
    KeyError("c50"),
])
def test_owner_tick_isolates_every_exception(world, capsys, error):
    """Detects an owner tick whose exception escapes into the sync loop: the
    dashboard reports "sync crashed" on every tick and the TUI sync thread
    dies (P1-2). The failure is logged to the diagnostic log, never to the
    terminal."""
    owner = world["owner"]

    def boom(c, **kw):
        raise error

    world["mp"].setattr(owner, "arm_owner_phase", boom)
    _fresh_process(owner)
    owner.owner_tick()
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")
    outcome = ("contended" if isinstance(error, sqlite3.OperationalError)
               else "error")
    assert f"op=read-model-tick result={outcome}" in _hook_log()
    assert type(error).__name__ in _hook_log()


def test_a_failing_owner_phase_backs_off_instead_of_retrying_every_tick(
        world):
    """Detects an owner phase that, failing with an error other than lock
    contention, takes its write transaction again on every tick for as long
    as the store is broken (#862 F1 verification incidental 3); lock
    contention still retries on the next tick."""
    owner = world["owner"]
    calls = []

    def broken(c, **kw):
        calls.append("broken")
        raise ValueError("arming failed")

    world["mp"].setattr(owner, "arm_owner_phase", broken)
    _fresh_process(owner)
    owner.owner_tick()
    owner.owner_tick()
    assert calls == ["broken"]
    owner._OWNER_ARM_RETRY_AT.clear()  # the back-off has elapsed
    owner.owner_tick()
    assert calls == ["broken", "broken"]

    def locked(c, **kw):
        calls.append("locked")
        raise sqlite3.OperationalError("database is locked")

    world["mp"].setattr(owner, "arm_owner_phase", locked)
    owner._OWNER_ARM_RETRY_AT.clear()
    owner.owner_tick()
    owner.owner_tick()
    assert calls[2:] == ["locked", "locked"]


class _Failing(Toy):
    """Raises on the entry whose ``input_tokens`` is 666, every time."""

    def apply_events(self, conn, provider, events, *, version_at):
        for event in events:
            if (event.new is not None and event.apply_new
                    and event.new.get("input_tokens") == 666):
                self.calls.append(("raise", event.seq))
                raise ValueError("timestamp_utc must be ISO datetime")
        return super().apply_events(conn, provider, events,
                                    version_at=version_at)


def test_a_persistent_applier_failure_marks_the_generation_failed(world):
    """Detects a projector that retries a deterministic applier failure on
    every tick, serves the generation it could not maintain, or re-bootstraps
    the same compatibility key after a restart in a loop; a new rebuild token
    clears the failure."""
    owner, db = world["owner"], world["db"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = _Failing(owner)
    owner.register_applier(applier)
    _fresh_process(owner)

    def caught_up():
        generation = owner.active_generation(conn, "claude")
        return (generation is not None
                and generation.applied_seq == _feed_state(conn)[1])

    _tick_until(owner, caught_up)
    generation = owner.active_generation(conn, "claude").generation
    good = _entry(conn, "a", 5)
    bad = _entry(conn, "a", 666)
    bad_seq = conn.execute(
        "SELECT MAX(seq) FROM accounting_change_feed WHERE provider ="
        " 'claude' AND source_table = 'session_entries' AND row_id = ?",
        (bad,)).fetchone()[0]
    owner.owner_tick()
    failed = owner.load_generation(conn, generation)
    assert failed.state == "failed"
    assert failed.progress["failure"]["seq"] == bad_seq
    assert "ValueError" in failed.progress["failure"]["reason"]
    assert owner.serving_generation(conn, "claude") is None
    assert good in {row[0] for row in conn.execute(
        "SELECT entry_id FROM toy_contrib WHERE generation = ?",
        (generation,))}
    assert "op=read-model-apply result=failed" in _hook_log()
    calls = len(applier.calls)
    owner.owner_tick()
    assert len(applier.calls) == calls
    _fresh_process(owner)
    owner.owner_tick()
    owner.owner_tick()
    assert len(applier.calls) == calls
    assert conn.execute(
        "SELECT COUNT(*) FROM read_model_generations WHERE provider ="
        " 'claude' AND state IN ('bootstrap_pending', 'building', 'active')"
    ).fetchone()[0] == 0

    # A new rebuild token clears it: the provider builds again.
    conn.execute("DELETE FROM session_entries WHERE id = ?", (bad,))
    conn.execute("BEGIN IMMEDIATE")
    token = db.accounting_rebuild_transition(conn, "claude", "writer")
    db.accounting_complete_rebuild(conn, "claude", token)
    conn.commit()
    _tick_until(owner, caught_up)
    served, rebuilt = _served(owner, conn)
    assert rebuilt.generation != generation
    assert served == _oracle(conn)


def test_owner_tick_collects_superseded_generations_and_closed_versions(
        world):
    """Detects generations and versions that are never collected (P1-1):
    every re-enrolment, rebuild, clear, cutoff or re-upgrade would leave a
    full projection copy behind, and every versioned application its closed
    versions. Also: the owner holds a lease on the generation it maintains,
    and a generation another live process leases is not collected."""
    owner, db = world["owner"], world["db"]
    import _cctally_read_model_apply as apply
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't')")
    _fresh_process(owner)

    def caught_up():
        generation = owner.active_generation(conn, "claude")
        return (generation is not None
                and generation.applied_seq == _feed_state(conn)[1])

    _tick_until(owner, caught_up)
    first = owner.active_generation(conn, "claude").generation
    assert owner.process_holder() in {row[0] for row in conn.execute(
        "SELECT holder FROM read_model_generation_leases WHERE generation = ?",
        (first,))}

    def closed():
        return sum(conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE generation = ?"
            " AND v_to IS NOT NULL", (first,)).fetchone()[0]
            for table in apply.VERSIONED_TABLES)

    # A versioned application (an oversized reconciliation) closes versions;
    # project it without the tick, then let the tick collect them.
    world["mp"].setattr(apply, "RECONCILE_GROUP_LIMIT", 0)
    conn.execute("UPDATE session_files SET session_id = 'S-moved'"
                 " WHERE path = 'a'")
    for _ in range(100):
        progress = owner.run_projector(
            conn, "claude", budget=owner.TxBudget(**BIG),
            tick_deadline=time.monotonic() + 30)
        if progress.state != "working":
            break
    assert caught_up() and closed() > 0
    _tick_until(owner, lambda: closed() == 0)

    # A re-enrolment supersedes the generation; another live process still
    # reads it, so it stays until that reader's process is gone.
    live = _live_other_holder(db)
    assert owner.acquire_generation_lease(conn, first, "reader", holder=live)
    conn.execute("BEGIN IMMEDIATE")
    token = db.accounting_rebuild_transition(conn, "claude", "owner")
    db.accounting_complete_rebuild(conn, "claude", token)
    conn.commit()
    _tick_until(owner, lambda: caught_up() and owner.active_generation(
        conn, "claude").generation != first)
    for _ in range(10):
        owner.owner_tick()
    assert owner.load_generation(conn, first) is not None

    def rows():
        return sum(conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE generation = ?",
            (first,)).fetchone()[0]
            for table, _pk in owner._generation_tables(conn))

    assert rows() > 0
    conn.execute("UPDATE read_model_generation_leases SET holder ="
                 " '999999999:gone' WHERE generation = ? AND holder = ?",
                 (first, live))
    _tick_until(owner, lambda: owner.load_generation(conn, first) is None
                and rows() == 0)


# ── migration 054 trigger cases that run the cache writer or the owner ─────
# Moved from tests/test_cache_migration_054_accounting_read_models.py, whose
# fixtures and helpers they reuse, so that module tests only
# bin/_cctally_db.py and the libraries.

from test_cache_migration_054_accounting_read_models import (  # noqa: E402,F401
    COMPLETE, VERDICT, _alias_rows, _arm as _arm_054, _assert_counts_match,
    _codex_file, _feed, _ops, _state, conn, db, ns)


def test_guarded_upsert_both_ways(ns, conn):
    import _cctally_cache as cache
    _arm_054(conn)

    def upsert(tokens):
        conn.execute(cache.SESSION_ENTRY_UPSERT_SQL, (
            "/p/a.jsonl", 0, "2026-03-01T12:00:00Z", "claude-x", "m1", "r1",
            tokens, 0, 0, 0, None, None, None, None, None, 1, None, None))

    upsert(10)
    upsert(5)  # guard rejects a smaller total: DO UPDATE writes nothing
    upsert(20)  # guard takes it: one update event
    assert _ops(conn) == [("session_entries", "insert"),
                          ("session_entries", "update")]
    _assert_counts_match(conn)


def test_the_alias_seed_and_the_triggers_agree_on_empty_native_ids(conn):
    """Detects an arming seed that counts thread aliases the triggers never
    count (an empty native id): the seeded and the trigger-maintained counts
    of the same rows would disagree (P3-3)."""
    import _cctally_read_model_owner as owner
    _arm_054(conn)
    conn.execute(
        "INSERT INTO codex_conversation_threads (conversation_key,"
        " source_root_key, native_thread_id, root_thread_id, source_path)"
        " VALUES ('c1', 'rk', 'n1', 'r1', '/a'), ('c2', 'rk', '', 'r2', '/b'),"
        " ('c3', 'rk', '', 'r3', '/c')")
    _codex_file(conn, path="/r/a/one.jsonl", native="")
    maintained = _alias_rows(conn)
    assert maintained == [("thread", "rk", "n1", 1)]
    owner._seed_alias_counts(conn)
    assert _alias_rows(conn) == maintained


def test_the_codex_clear_keeps_alias_counts_equal_to_the_groups(
        ns, tmp_path, monkeypatch):
    """Detects a Codex clear whose suppressed triggers leave
    ``codex_alias_count`` at the pre-clear sizes: after the refill every
    count doubles and every single-alias recency update emits an alias
    scope row (P2-1)."""
    from conftest import redirect_paths
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_cache
    import _cctally_read_model_owner as owner
    conn = ns["open_cache_db"]()
    try:
        conn.execute(f"INSERT INTO cache_meta (key, value) VALUES"
                     f" ('{COMPLETE}', 'x'), ('{VERDICT}', 'x')")
        conn.commit()
        assert owner.arm_owner_phase(conn).armed

        def fill():
            conn.execute(
                "INSERT INTO codex_conversation_threads (conversation_key,"
                " source_root_key, native_thread_id, root_thread_id,"
                " source_path, last_seen_utc) VALUES"
                " ('c1', 'rk', 'n1', 'r1', '/r/a', 't0'),"
                " ('c2', 'rk', 'n2', 'r1', '/r/b', 't0'),"
                " ('c3', 'rk', 'n2', 'r2', '/r/c', 't0')")
            _codex_file(conn, path="/r/a/one.jsonl", native="n1")
            conn.commit()

        fill()
        groups = [("file", "rk", "n1", 1), ("thread", "rk", "n1", 1),
                  ("thread", "rk", "n2", 2)]
        assert _alias_rows(conn) == groups
        _cctally_cache._clear_codex_derived_rows(conn)
        conn.commit()
        assert _alias_rows(conn) == []
        fill()
        assert _alias_rows(conn) == groups
        conn.execute(f"DELETE FROM cache_meta WHERE key = '{COMPLETE}'")
        conn.execute(f"INSERT INTO cache_meta VALUES ('{COMPLETE}', 'y')")
        conn.commit()
        assert _state(conn, "codex")[0] == "ready"
        base = len(_feed(conn))
        conn.execute("UPDATE codex_conversation_threads SET last_seen_utc ="
                     " 't1' WHERE conversation_key = 'c1'")
        conn.commit()
        assert len(_feed(conn)) == base
    finally:
        conn.close()


# ── the step-2 handoff, the pin and the deadlines (§5.5 amendment 5a,
#    revisions 3 and 4) ──────────────────────────────────────────────────────

def _bounded_work():
    """The dashboard read-model worlds and their build helpers (one corpus
    for every build-level read-model test)."""
    import test_snapshot_bounded_work as bw
    return bw


class _FlockWatch:
    """Records when the cache writer flock is held, through the shared
    flock helpers every writer and the handoff use."""

    def __init__(self, mp):
        import _cctally_core
        import _lib_cache_writer_lock as lock
        self.held = False
        self.events: list = []
        self.before_writer = None
        real_acquire = lock.acquire_ordered_flocks
        real_release = lock.release_cache_writer_flocks
        path = _cctally_core.CACHE_LOCK_PATH

        def acquire(locks, **kwargs):
            writer = any(p == path for p, _mode in locks)
            if writer and self.before_writer is not None:
                hook, self.before_writer = self.before_writer, None
                hook()
            got = real_acquire(locks, **kwargs)
            if got is not None and writer:
                self.held = True
                self.events.append(("flock",))
                got = _Held(got)
            return got

        def release(held):
            if isinstance(held, _Held):
                self.held = False
                self.events.append(("release",))
                held = held.fds
            return real_release(held)

        mp.setattr(lock, "acquire_ordered_flocks", acquire)
        mp.setattr(lock, "release_cache_writer_flocks", release)


class _Held(list):
    def __init__(self, fds):
        super().__init__(fds)
        self.fds = list(fds)


@pytest.mark.parametrize("pin", ["pinned", "refused"])
def test_the_handoff_pins_its_snapshot_then_releases_the_flock(world, pin):
    """§5.5 step 2 (amendment 5a, revision 3): under the writer flock the
    tail is applied and committed, the cut handle's snapshot is pinned
    (its admission and first read) within the remaining D4 time, the flock
    is released at once, and only then is the provider set verified in the
    pinned snapshot (no generation, feed or cut read under the flock after
    the commit). A refused pin keeps the projector's committed progress
    and opens no second cut (#862 §1 F2.2, revision 5: the build publishes
    through the provider keep plan; revision 4 expected a second cut at
    the new head here). Detects a flock held across the handle's
    verification queries (every hook-tick ingest of that window skips), a
    refusal that rolls back or loses the committed application, and a
    refusal that opens a second cut."""
    import _cctally_core
    import _cctally_read_model_query as query
    import _cctally_store_access as access
    owner, mp = world["owner"], world["mp"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    _entry(conn, "b", 53)
    head = _feed_state(conn)[1]
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    _wide_handoff_d4(mp, owner)  # #1135: D4 is not this test's subject
    watch = _FlockWatch(mp)
    real_capture = owner.owner_phase_capture

    def capture(*a, **k):
        out = real_capture(*a, **k)
        watch.events.append(("commit", out.captured))
        return out

    mp.setattr(owner, "owner_phase_capture", capture)
    real_held = access.QueryService.held_snapshot
    refused = []

    def held_snapshot(*a, **k):
        if pin == "refused" and watch.held and not refused:
            refused.append(1)
            raise _cctally_core.StoreUnavailable("cache", "busy", "test")
        snapshot = real_held(*a, **k)
        watch.events.append(("pin", watch.held))
        return snapshot

    mp.setattr(access.QueryService, "held_snapshot",
               staticmethod(held_snapshot))
    real_cut = query.capture_cut

    def cut_read(session, providers, **k):
        watch.events.append(("cut-read", watch.held))
        return real_cut(session, providers, **k)

    mp.setattr(query, "capture_cut", cut_read)
    cut = owner.build_capture(("claude",), may_project=True)
    events = watch.events
    commit = events.index(("commit", True))
    release = events.index(("release",))
    assert commit < release, events
    under = events[commit + 1:release]
    assert not [e for e in under if e[0] == "cut-read"], (
        "a cut read ran under the writer flock after the commit", events)
    if pin == "pinned":
        assert under == [("pin", True)], (
            "the snapshot was not pinned under the flock, or the flock "
            "outlived the pin", events)
    else:
        assert refused and under == [], events
    generation = owner.serving_generation(conn, "claude")
    assert generation is not None and generation.applied_seq == head, (
        "the committed application was lost")
    if pin == "pinned":
        assert [e for e in events[release:] if e[0] == "cut-read"], (
            "non-vacuity: the cut was verified after the release", events)
        assert cut is not None and cut.of("claude").applied_seq == head \
            == cut.of("claude").head_seq
    else:
        # #862 §1 F2.2 (revision 5): a refusal after the commit opens no
        # second cut; the build publishes through the provider keep plan.
        assert not [e for e in events[release:] if e[0] == "cut-read"], (
            "a refused handoff opened a second cut", events)
        assert cut is None, "a refused handoff returned a cut"


def test_the_handoff_reports_its_commit_frames_after_the_pin(world):
    """#862 §1 F2.2 (recheck P2): the step-2 handoff commits directly so
    nothing runs between its commit and its pin, and its connection closes
    with the build, so the frames that commit appended never reached the
    writer-owned checkpoint policy: they waited for the 60 s timer. With a
    size trigger the handoff's commit crosses, the frames must reach the
    policy at the next safe owner point after the pin (the flock released,
    the provider set verified), and no checkpoint work may run before the
    pin. Detects: a handoff commit whose frames the policy never counts,
    and a report moved ahead of the pin."""
    import _cctally_read_model_query as query
    import _lib_wal_checkpoint as wal
    owner, mp = world["owner"], world["mp"]
    mp.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    mp.setattr(wal, "SIZE_TRIGGER_BYTES", 1)
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    _entry(conn, "b", 53)
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    _wide_handoff_d4(mp, owner)  # #1135: D4 is not this test's subject
    watch = _FlockWatch(mp)
    real_capture = owner.owner_phase_capture

    def capture(*a, **k):
        out = real_capture(*a, **k)
        watch.events.append(("commit", out.captured))
        return out

    mp.setattr(owner, "owner_phase_capture", capture)
    real_pin = query.pin_cut_snapshot

    def pin(*a, **k):
        snapshot = real_pin(*a, **k)
        watch.events.append(("pin", snapshot is not None))
        return snapshot

    mp.setattr(query, "pin_cut_snapshot", pin)
    real_record = wal.WalCheckpointPolicy.record_frames
    real_attempt = wal.WalCheckpointPolicy.attempt

    def record_frames(self, frames, *a, **k):
        watch.events.append(("frames", int(frames)))
        return real_record(self, frames, *a, **k)

    def attempt(self, *a, **k):
        watch.events.append(("checkpoint",))
        return real_attempt(self, *a, **k)

    mp.setattr(wal.WalCheckpointPolicy, "record_frames", record_frames)
    mp.setattr(wal.WalCheckpointPolicy, "attempt", attempt)
    cut = owner.build_capture(("claude",), may_project=True)
    events = watch.events
    assert ("commit", True) in events, ("non-vacuity: the handoff captured",
                                        events)
    commit = events.index(("commit", True))
    pinned = events.index(("pin", True))
    after = events[commit + 1:]
    assert not [e for e in events[commit + 1:pinned]
                if e[0] in ("frames", "checkpoint")], (
        "checkpoint work ran between the handoff's commit and its pin",
        events)
    reported = [e for e in after if e[0] == "frames" and e[1] > 0]
    assert reported, (
        "the handoff commit's frames never reached the checkpoint policy",
        events)
    assert ("checkpoint",) in after[after.index(reported[0]):], (
        "the size trigger the handoff crossed ran no checkpoint", events)
    assert cut is not None


@pytest.mark.parametrize("exit_", ["refused", "raises"])
def test_a_committed_handoff_without_a_verified_pin_reports_its_frames_once(
        world, exit_):
    """#862 §1 F2.2, FIX7 item 4 (recheck P2): §5.5 keeps the step-2
    commit when its pin admission is refused (``refused``), and the
    verification of the pinned snapshot can raise after the writer flock
    is released (``raises``). With a size trigger the commit crosses, each
    such committed exit must report the commit's frames to the
    writer-owned policy exactly once, run its checkpoint with no query
    handle live, and keep the commit (the build keeps its prior
    publication when no cut follows). Detects: a committed handoff whose
    frames reach the policy only through the 60 s timer (the verification
    exception skipped the report), a report made twice, or a checkpoint run
    inside a live handle."""
    import _cctally_core
    import _cctally_read_model_query as query
    import _cctally_store_access as access
    import _lib_wal_checkpoint as wal
    owner, mp = world["owner"], world["mp"]
    mp.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    mp.setattr(wal, "SIZE_TRIGGER_BYTES", 1)
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    _entry(conn, "b", 53)
    head = _feed_state(conn)[1]
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    _wide_handoff_d4(mp, owner)  # #1135: D4 is not this test's subject
    watch = _FlockWatch(mp)
    events = watch.events
    real_capture = owner.owner_phase_capture

    def capture(*a, **k):
        out = real_capture(*a, **k)
        events.append(("commit", out.captured))
        return out

    mp.setattr(owner, "owner_phase_capture", capture)
    if exit_ == "refused":
        real_held = access.QueryService.held_snapshot

        def held_snapshot(*a, **k):
            if watch.held and ("refused",) not in events:
                events.append(("refused",))
                raise _cctally_core.StoreUnavailable("cache", "busy", "test")
            return real_held(*a, **k)

        mp.setattr(access.QueryService, "held_snapshot",
                   staticmethod(held_snapshot))
    else:
        real_verify = query.verify_cut_handle

        def verify(snapshot, providers):
            if snapshot is not None and ("raised",) not in events:
                events.append(("raised",))
                snapshot.release()
                raise sqlite3.OperationalError("disk I/O error")
            return real_verify(snapshot, providers)

        mp.setattr(query, "verify_cut_handle", verify)
    real_record = wal.WalCheckpointPolicy.record_frames
    real_attempt = wal.WalCheckpointPolicy.attempt

    def record_frames(self, frames, *a, **k):
        events.append(("frames", int(frames),
                       bool(access.held_snapshots_open())))
        return real_record(self, frames, *a, **k)

    def attempt(self, *a, **k):
        events.append(("checkpoint", None,
                       bool(access.held_snapshots_open())))
        return real_attempt(self, *a, **k)

    mp.setattr(wal.WalCheckpointPolicy, "record_frames", record_frames)
    mp.setattr(wal.WalCheckpointPolicy, "attempt", attempt)
    cut = owner.build_capture(("claude",), may_project=True)
    assert ("commit", True) in events, ("non-vacuity: the handoff captured",
                                        events)
    assert (("refused",) if exit_ == "refused" else ("raised",)) in events, (
        "non-vacuity: the pin was refused or its verification raised",
        events)
    after = events[events.index(("commit", True)) + 1:]
    reported = [e for e in after if e[0] == "frames" and e[1] > 0]
    assert len(reported) == 1, (
        "the committed handoff's frames were not reported exactly once",
        events)
    assert [e for e in after if e[0] == "checkpoint"], (
        "the size trigger the commit crossed ran no checkpoint", events)
    assert not [e for e in after
                if e[0] in ("frames", "checkpoint") and e[2]], (
        "checkpoint work ran inside a live query handle", events)
    generation = owner.serving_generation(conn, "claude")
    assert generation is not None and generation.applied_seq == head, (
        "the committed application was lost")
    if exit_ == "raises":
        assert cut is None, "a cut followed a verification that raised"


def _handoff_checkpoint_world(world):
    """A handoff whose commit crosses a 1-byte size trigger (the projector
    held back, so the build's owner phase hands off), with every frame
    report and checkpoint attempt recorded as ``(kind, frames, live)``,
    ``live`` whether a query handle was open. Returns ``(owner, mp, conn,
    head, watch)``."""
    import _cctally_store_access as access
    import _lib_wal_checkpoint as wal
    owner, mp = world["owner"], world["mp"]
    mp.delenv("CCTALLY_TEST_W9_DISABLE", raising=False)
    mp.setattr(wal, "SIZE_TRIGGER_BYTES", 1)
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    _entry(conn, "b", 53)
    head = _feed_state(conn)[1]
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    _wide_handoff_d4(mp, owner)  # #1135: D4 is not this test's subject
    watch = _FlockWatch(mp)
    events = watch.events
    real_record = wal.WalCheckpointPolicy.record_frames
    real_attempt = wal.WalCheckpointPolicy.attempt

    def record_frames(self, frames, *a, **k):
        events.append(("frames", int(frames),
                       bool(access.held_snapshots_open())))
        return real_record(self, frames, *a, **k)

    def attempt(self, *a, **k):
        events.append(("checkpoint", None,
                       bool(access.held_snapshots_open())))
        return real_attempt(self, *a, **k)

    mp.setattr(wal.WalCheckpointPolicy, "record_frames", record_frames)
    mp.setattr(wal.WalCheckpointPolicy, "attempt", attempt)
    return owner, mp, conn, head, watch


def test_a_fence_bookkeeping_failure_after_the_handoff_commit_reports_its_frames(
        world):
    """#862 §1 F2.2 (revision 5): the commit marker is set at the
    successful commit itself, before the fence memory is updated, so a
    bookkeeping failure after the step-2 commit cannot suppress the
    report. Detects a committed handoff whose frames never reach the
    writer-owned policy (they wait for the 60 s timer) because the marker
    was set only once ``owner_phase_capture`` returned."""
    owner, mp, conn, head, watch = _handoff_checkpoint_world(world)
    events = watch.events
    real_remember = owner._remember_fence
    real_capture = owner.owner_phase_capture
    committed: list = []

    def capture(*a, on_commit=None, **k):
        def marked():
            committed.append(True)
            if on_commit is not None:
                on_commit()
        return real_capture(*a, on_commit=marked, **k)

    def remember(*a, **k):
        # The handoff's own fence memory, after its commit (FIX12: it runs
        # after the pin and the flock release).
        if committed and ("fence-failed",) not in events:
            events.append(("fence-failed",))
            raise RuntimeError("fence bookkeeping failed")
        return real_remember(*a, **k)

    mp.setattr(owner, "owner_phase_capture", capture)
    mp.setattr(owner, "_remember_fence", remember)
    owner.build_capture(("claude",), may_project=True)
    assert ("fence-failed",) in events, (
        "non-vacuity: the fence bookkeeping after the commit failed", events)
    generation = owner.serving_generation(conn, "claude")
    assert generation is not None and generation.applied_seq == head, (
        "non-vacuity: the handoff committed", events)
    # The handoff's own reports: the world's earlier commits report too.
    handoff = events[events.index(("flock",)):]
    release = handoff.index(("release",))
    reported = [e for e in handoff if e[0] == "frames" and e[1] > 0]
    assert len(reported) == 1, (
        "the committed handoff's frames were not reported exactly once",
        events)
    assert handoff.index(reported[0]) > release, (
        "the frames were reported under the writer flock", events)


def test_the_handoff_pins_before_its_post_commit_fence_bookkeeping(world):
    """#862 §1 F2.2 (FIX12-B item 3): nothing of the owner's runs between
    the step-2 handoff's commit and its pin. The fence memory after the
    commit (the pricing digest and ``_remember_fence``'s
    ``PRAGMA database_list``) spends more than the rest of the handoff's D4
    time; the pin must still precede it and succeed, opening a covering
    handle. Detects post-commit bookkeeping that runs inside the flock
    before the pin and so spends the D4 time the pin is admitted within
    (the pin refused, or pinned late). #1135: the bookkeeping spends that
    time on the owner's clock, which it moves past the handoff's active D4
    deadline, instead of sleeping on the wall clock; the handoff keeps 5 s
    of real time (``_wide_handoff_d4``), so a loaded host's own delay
    before the pin is not mistaken for the bookkeeping's."""
    import types
    import _cctally_read_model_query as query
    owner, mp = world["owner"], world["mp"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    _entry(conn, "b", 53)
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    d4_s = 5.0
    _wide_handoff_d4(mp, owner, max_ms=d4_s * 1000)
    real_time, skew = owner.time, [0.0]
    names = {name: getattr(real_time, name) for name in dir(real_time)
             if not name.startswith("_")}
    names["monotonic"] = lambda: real_time.monotonic() + skew[0]
    mp.setattr(owner, "time", types.SimpleNamespace(**names))
    order: list = []
    committed: list = []
    real_capture, real_pin = owner.owner_phase_capture, query.pin_cut_snapshot
    real_digest, real_remember = owner.pricing_digest, owner._remember_fence

    def spend_the_d4_time():
        order.append("bookkeeping")
        skew[0] += d4_s + 1.0  # past the deadline, wherever the clock was

    def capture(*a, on_commit=None, **k):
        def marked():
            committed.append(True)
            order.append("commit")
            if on_commit is not None:
                on_commit()
        return real_capture(*a, on_commit=marked, **k)

    def pin(*a, **k):
        if k.get("admit_by") is not None:
            order.append("pin")
        return real_pin(*a, **k)

    def digest(provider):
        if committed and "bookkeeping" not in order:
            spend_the_d4_time()
        return real_digest(provider)

    def remember(*a, **k):
        if committed and "bookkeeping" not in order:
            spend_the_d4_time()
        return real_remember(*a, **k)

    mp.setattr(owner, "owner_phase_capture", capture)
    mp.setattr(query, "pin_cut_snapshot", pin)
    mp.setattr(owner, "pricing_digest", digest)
    mp.setattr(owner, "_remember_fence", remember)
    handle = owner.open_build_cut(("claude",), may_project=True)
    try:
        assert "commit" in order and "bookkeeping" in order, (
            "non-vacuity: the handoff committed and kept its fence", order)
        assert "pin" in order and order.index("pin") < order.index(
            "bookkeeping"), (
            "post-commit bookkeeping ran before the handoff's pin", order)
        assert handle is not None and handle.cut is not None, (
            "the slow bookkeeping cost the handoff its pin", order)
    finally:
        if handle is not None:
            handle.release()


def test_a_threshold_crossing_handoff_checkpoints_only_after_the_handle_is_released(
        world):
    """#862 §1 F2.2 (revision 5): on the success path the handoff records
    its commit's frames at once, but the checkpoint they make due runs only
    after the build's live query handle is released. Detects a passive
    checkpoint run on the owner connection while the handle it just
    verified still pins the WAL."""
    owner, _mp, _conn, _head, watch = _handoff_checkpoint_world(world)
    events = watch.events
    handle = owner.open_build_cut(("claude",), may_project=True)
    try:
        assert handle is not None and handle.cut is not None, (
            "non-vacuity: the handoff opened a covering handle", events)
        # The handoff's own reports: the world's earlier commits report too.
        handoff = events[events.index(("flock",)):]
        reported = [e for e in handoff if e[0] == "frames" and e[1] > 0]
        assert len(reported) == 1, (
            "the handoff's frames were not recorded at once", events)
        assert not [e for e in handoff if e[0] == "checkpoint"], (
            "a checkpoint ran while the handoff's query handle was live",
            events)
    finally:
        if handle is not None:
            handle.release()
    handoff = events[events.index(("flock",)):]
    assert [e for e in handoff if e[0] == "checkpoint" and not e[2]], (
        "the size trigger the commit crossed ran no checkpoint after the "
        "handle's release", events)


def test_a_deferred_handoff_checkpoint_yields_to_a_keeper_yield_request(
        world):
    """#862 §1 F2.2 with #901 W9 Q15 (FIX12-B item 4): the checkpoint a
    handoff's commit made due runs after the cut handle's release, through
    this process's keeper. A keeper-yield request published by a process
    that needs the family drained while the handle is still live must be
    honoured at that deferred attempt exactly as at a timer round: the
    keeper closes without a checkpoint and the store is suspended, with
    zero PASSIVE attempts. Detects a deferred checkpoint that checks only
    the keeper's file identity and runs PASSIVE through a fenced keeper."""
    import pathlib
    import _cctally_db
    import _lib_wal_checkpoint as wal
    owner, _mp, _conn, _head, watch = _handoff_checkpoint_world(world)
    events = watch.events
    handle = owner.open_build_cut(("claude",), may_project=True)
    claim = None
    try:
        assert handle is not None and handle.cut is not None, (
            "non-vacuity: the handoff opened a covering handle", events)
        assert wal._key(world["path"]) in wal.kept_stores(), (
            "non-vacuity: this process keeps the store")
        claim, _reason = _cctally_db._claim_keeper_yield_request(
            pathlib.Path(world["path"]))
        assert claim is not None, "non-vacuity: the request was published"
        mark = len(events)
        handle.release()
        handle = None
        attempts = [e for e in events[mark:] if e[0] == "checkpoint"]
        assert attempts == [], (
            "the deferred checkpoint ran PASSIVE through a fenced keeper",
            events[mark:])
        assert wal._key(world["path"]) not in wal.kept_stores(), (
            "the keeper did not yield to the request")
        assert wal._key(world["path"]) in wal.suspended_stores()
    finally:
        if handle is not None:
            handle.release()
        if claim is not None:
            _cctally_db._release_keeper_yield_request(
                pathlib.Path(world["path"]), claim)


def test_the_handoff_pins_within_the_d4_time_however_long_it_pauses(world):
    """#1111: the pin's admission deadline is the handoff's start plus the
    D4 time, taken as one absolute value. It was rebuilt as a later clock
    read plus a remainder read earlier, so a pause between the two reads
    (a descheduled thread under load) moved the deadline out by the pause
    and the pin could hold the cache writer flock past its D4 time, while
    every hook-tick ingest of that window skips. The owner's clock is held
    still until the capture commits, then each read costs half a second."""
    import threading
    import types
    import _cctally_read_model_query as query
    owner, mp = world["owner"], world["mp"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    _entry(conn, "b", 53)
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    real_time, me = owner.time, threading.get_ident()
    clock = {"now": real_time.monotonic(), "step": 0.0}

    def monotonic():
        now = clock["now"]
        if threading.get_ident() == me:
            clock["now"] += clock["step"]
        return now

    names = {name: getattr(real_time, name) for name in dir(real_time)
             if not name.startswith("_")}
    names["monotonic"] = monotonic
    mp.setattr(owner, "time", types.SimpleNamespace(**names))
    start = clock["now"]
    real_capture, real_pin = owner.owner_phase_capture, query.pin_cut_snapshot
    deadlines = []

    def capture(*a, **k):
        out = real_capture(*a, **k)
        clock["step"] = 0.5         # every later read: a long pause
        return out

    def pin(*a, **k):
        clock["step"] = 0.0
        deadlines.append(k.get("admit_by"))
        return real_pin(*a, **k)

    mp.setattr(owner, "owner_phase_capture", capture)
    mp.setattr(query, "pin_cut_snapshot", pin)
    owner.build_capture(("claude",), may_project=True)
    assert deadlines, "non-vacuity: the handoff never pinned"
    assert deadlines[0] == start + owner.TxBudget().max_ms / 1000, (
        "the pin's deadline moved with a pause", deadlines[0] - start)


def test_the_handoff_recomputes_every_provider_under_the_flock(tmp_path,
                                                               monkeypatch):
    """§5.5 step 2 (amendment 5a, revision 3): Claude matches and Codex lags
    when the owner decides to hand off; a Claude append commits just before
    the handoff takes the writer flock. Under the flock eligibility and the
    pending tail of every provider the build reads are decided again and
    applied together, so the build's cut handle matches both providers.
    Detects a handoff that applies only the providers an earlier read found
    pending: Claude is then left behind the append (kept at its last
    publication for a tick) while Codex is applied."""
    bw = _bounded_work()
    ns, cache, stats, _module = bw._rm_codex_world(tmp_path, monkeypatch)
    import _cctally_read_model_owner as owner  # the world's loaded modules
    written = [0]

    def claude_append():
        k = written[0]
        written[0] += 1
        ts = bw._rm_iso(bw._RM_HELD_TS + dt.timedelta(seconds=k))
        cache.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model, msg_id, req_id, input_tokens,"
            " output_tokens, cache_read_tokens, cache_create_tokens)"
            " VALUES ('/claude/handoff.jsonl', ?, ?, ?, ?, ?, ?, 9, 0, 0)",
            (700_000 + k, ts, bw._RM_MODEL, f"m-hand-{k}", f"r-hand-{k}",
             400 + k))
        cache.commit()

    try:
        claude_append()
        bw._rm_codex_drain(ns)
        bw._rm_codex_mutate(cache, "append", 950_001)  # Codex lags
        with monkeypatch.context() as patcher:
            patcher.setattr(owner, "run_projector", lambda *a, **k: None)
            watch = _FlockWatch(patcher)
            watch.before_writer = claude_append
            handle = owner.open_build_cut(("claude", "codex"),
                                          may_project=True)
        try:
            assert written[0] == 2, "non-vacuity: the Claude append landed"
            assert handle is not None and handle.cut is not None
            heads = {p: owner.feed_head(cache, p) for p in owner.PROVIDERS}
            got = {p: (None if handle.cut.of(p) is None
                       else handle.cut.of(p).applied_seq)
                   for p in owner.PROVIDERS}
            assert got == heads, (
                "the handoff left a provider behind its feed head", got,
                heads)
        finally:
            if handle is not None:
                handle.release()
    finally:
        cache.close()
        stats.close()


def test_a_second_owner_cannot_move_the_cut_during_the_handoff(world):
    """§5.5 step 2 (amendment 5a, revision 3, lock-or-lease): between the
    handoff's commit and its pin, a second owner (another dashboard or a
    ``cache-sync``: another holder, its own fence memory, no writer flock)
    runs every cut-invalidating transition that does not take the writer
    flock: projector application and enrolment (a new shadow generation),
    the ``cache-sync`` arming, lease maintenance, retirement of a replaced
    pointer and collection. Each is refused by the projector lease or the
    generation lease the step-2 owner holds, or writes nothing a cut reads,
    so the cut-relevant rows are unchanged and the build's cut matches.
    Detects a transition that can commit in that window without the flock
    or a lease (the cut the handoff made would then be lost although it fit
    D4)."""
    import _cctally_cache
    owner, mp, db = world["owner"], world["mp"], world["db"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    applier = Toy(owner)
    owner.register_applier(applier)
    _drive(owner, conn, applier)
    # Another binary's pointer for the provider, newer than ours: ours is
    # retirable as replaced unless a live lease holds it.
    newer = owner._insert_generation(
        conn, "claude", "another-digest", state="active",
        epoch=_feed_state(conn)[0], now=time.time() + 3600)
    owner._save_generation(conn, newer, now=time.time() + 3600,
                           applied_seq=_feed_state(conn)[1],
                           target_seq=_feed_state(conn)[1])
    ours = owner.pricing_digest("claude")
    _entry(conn, "b", 53)
    head = _feed_state(conn)[1]
    real_run = owner.run_projector
    other = _live_other_holder(db)
    real_capture = owner.owner_phase_capture
    seen: dict = {}

    def cut_rows(c):
        return (
            c.execute("SELECT provider, feed_epoch, head_seq FROM"
                      " accounting_feed_state ORDER BY provider").fetchall(),
            c.execute("SELECT provider, state, rebuild_token FROM"
                      " accounting_provider_state ORDER BY provider"
                      ).fetchall(),
            c.execute("SELECT generation, state, applied_seq, feed_epoch"
                      " FROM read_model_generations WHERE pricing_digest = ?"
                      " ORDER BY generation", (ours,)).fetchall(),
            db.accounting_feed_armed(c))

    def second_owner():
        c2 = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
        c2.execute(TOY_DDL)
        fences = owner._FENCES
        owner._FENCES = {}  # the second owner's own process memory
        try:
            before = cut_rows(c2)
            digest = owner.pricing_digest("claude")
            with pytest.raises(owner.FenceRefused) as refused:
                owner.enrol(c2, "claude", digest, holder=other)
            seen["enrol"] = refused.value.reason
            seen["project"] = real_run(
                c2, "claude", budget=owner.TxBudget(**BIG), applier=applier,
                holder=other, tick_deadline=time.monotonic() + 5).state
            _cctally_cache._cache_sync_read_model_owner_phase(c2)
            active = owner.active_generation(c2, "claude")
            seen["retire"] = owner.retire_generation(c2, active.generation)
            owner.maintain_generation_leases(c2, holder=other)
            owner.collect_step(c2, budget=owner.TxBudget(**BIG),
                               applier=applier)
            seen["rows"] = (before, cut_rows(c2))
        finally:
            owner._FENCES = fences
            c2.close()

    def capture(*a, **k):
        out = real_capture(*a, **k)
        if out.captured and not seen:
            second_owner()
        return out

    mp.setattr(owner, "owner_phase_capture", capture)
    # The build's own projector loses its race; the second owner's is the
    # real one.
    mp.setattr(owner, "run_projector", lambda *a, **k: None)
    # The second owner's whole run sits between the handoff's commit and its
    # pin, and no flocked writer waits on it, so the window is unbounded.
    _wide_handoff_d4(mp, owner, max_ms=60_000.0)
    cut = owner.build_capture(("claude",), may_project=True)
    assert seen, "non-vacuity: the second owner ran inside the handoff"
    assert seen["enrol"] == "leased" and seen["project"] == "leased", seen
    assert seen["retire"] is False, (
        "a second owner retired the generation the handoff pins")
    before, after = seen["rows"]
    assert before == after, ("a second owner moved a cut input", before,
                             after)
    assert cut is not None and cut.of("claude").applied_seq == head \
        == cut.of("claude").head_seq


@pytest.mark.parametrize("process,held_s", [
    ("live", 14), ("live", 40), ("restarted", 40)])
def test_a_projected_build_within_the_pin_ceiling_installs(
        tmp_path, monkeypatch, process, held_s):
    """§1 Amendment F1 (F1.2): one 60 s ceiling bounds the protected read
    phase; 10 s is the build-P95 acceptance limit, not a discard deadline.
    A fully projected build held 14 s or 40 s inside its protected reads,
    from a distinct prior live publication (``live``) or as a restarted
    process's first publication (``restarted``), installs its changed
    values and stamps on its first call, with no cold builder and no
    expiry. Detects the 10 s pin that discarded two of every three complete
    current-size builds (12 to 14 s) and tripled a 40 s double-size
    rebuild."""
    bw = _bounded_work()
    ns, paths = bw._rm_warm_world(tmp_path, monkeypatch, 6)
    prior = bw._rm_dashboard_build(ns)
    bw._rm_hook_commit(paths, 0)
    if process == "restarted":
        bw._rm_new_process()
    with monkeypatch.context() as patcher:
        advance = bw._rm_pin_clock(patcher)
        slowed = bw._rm_slow_first_read(patcher, advance, held_s)
        expiries = bw._rm_expiries(patcher)
        with bw._rm_cold_calls(monkeypatch) as cold:
            snap = bw._rm_dashboard_build(ns)
    assert slowed, "non-vacuity: a protected read was held"
    assert expiries and True not in expiries, (
        "a build within the ceiling expired", expiries)
    assert cold == [], ("a projected build ran a cold builder", cold)
    assert bw._rm_held_open() == ()
    after = bw._rm_fresh_cold(ns, monkeypatch)
    assert after.daily_total_cost_usd > prior.daily_total_cost_usd, (
        "non-vacuity: the commit moves the published cost")
    bw._rm_assert_coherent(snap, after, "a build within the ceiling")
    assert snap.data_version != prior.data_version, (
        "the installed build kept the prior stamps")


def test_a_no_sync_dashboard_falls_back_to_its_cold_initialization(
        tmp_path, monkeypatch):
    """§5.5 amendment 5a (*Lifetime*), unchanged by §1 Amendment F1:
    ``dashboard --no-sync`` builds once and has no next tick, so a pin
    past its 60 s ceiling falls back to its existing bounded cache-only
    initialization (the cold build), not to an unavailable provider.
    Detects a frozen dashboard whose only frame is unavailable forever
    because its single build reached the pin ceiling."""
    bw = _bounded_work()
    import types
    ns, paths = bw._rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_read_model_owner as owner  # the world's loaded modules
    bw._rm_hook_commit(paths, 0)
    bw._rm_new_process()
    monkeypatch.setattr(owner, "_PROJECTING", [False])  # never projects
    dashboard = sys.modules["_cctally_dashboard"]
    with monkeypatch.context() as patcher:
        advance = bw._rm_pin_clock(patcher)
        bw._rm_slow_first_read(patcher, advance, 61)
        expiries = bw._rm_expiries(patcher)
        snap = dashboard._dashboard_initial_snapshot(
            types.SimpleNamespace(no_sync=True, host=None),
            pinned_now=bw._RM_NOW, display_tz_pref_override=None)
    assert True in expiries, (
        "non-vacuity: the single build's pin expired", expiries)
    assert bw._rm_held_open() == ()
    assert snap.source_bundle.sources["claude"].availability \
        != "unavailable", "the frozen dashboard published Claude unavailable"
    bw._rm_assert_coherent(snap, bw._rm_fresh_cold(ns, monkeypatch),
                           "the cache-only initialization")


def test_a_lost_generation_lease_is_never_installed(tmp_path, monkeypatch):
    """§5.5 amendment 5a (*Lifetime*): the generation lease is revalidated
    before installation. Another owner removes this process's leases while
    a build reads its cut handle (a takeover or collection during a long
    build): the build installs nothing it read and keeps the last coherent
    publication, its reader leases stay with the installed publication,
    and the next build leases again and publishes. Detects a build that
    installs a publication from a generation nothing protects any more
    (collection may delete its rows before the next build reads them)."""
    bw = _bounded_work()
    ns, paths = bw._rm_warm_world(tmp_path, monkeypatch, 6)
    import _cctally_core  # the world's loaded modules
    import _cctally_read_model_owner as owner
    import _cctally_read_model_query as query
    prior = bw._rm_dashboard_build(ns)
    bw._rm_hook_commit(paths, 0)
    readers = dict(owner._PUBLISHED_READERS)
    holder = owner.process_holder()
    removed = []
    real_read = query.read_through

    def read_through(provider, fn):
        if not removed:
            c = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=10)
            try:
                removed.append(c.execute(
                    "DELETE FROM read_model_generation_leases"
                    " WHERE holder = ?", (holder,)).rowcount)
                c.commit()
            finally:
                c.close()
        return real_read(provider, fn)

    with monkeypatch.context() as patcher:
        patcher.setattr(query, "read_through", read_through)
        with bw._rm_cold_calls(monkeypatch) as cold:
            snap = bw._rm_dashboard_build(ns)
    assert removed and removed[0] > 0, "non-vacuity: the leases were held"
    assert cold == [], ("a lost lease ran a cold builder", cold)
    assert bw._rm_held_open() == ()
    bw._rm_assert_coherent(snap, prior, "a build whose lease was lost")
    assert owner._PUBLISHED_READERS == readers, (
        "a build whose lease was lost recorded an installation")
    final = bw._rm_dashboard_build(ns)
    bw._rm_assert_coherent(final, bw._rm_fresh_cold(ns, monkeypatch),
                           "the next build")


# ── #862 §1 F3.2: the install handoff, collections and the hold's bounds ────


def _dashboard_json():
    import _lib_dashboard_json
    return _lib_dashboard_json


@pytest.fixture
def handoff(world):
    """The process's delivery gate and collection state, restored after the
    test (the gate outlives one test's modules)."""
    import gc
    lib = _dashboard_json()
    thresholds, enabled = gc.get_threshold(), gc.isenabled()
    yield lib
    gc.set_threshold(*thresholds)
    (gc.enable if enabled else gc.disable)()
    gate = getattr(lib, "DELIVERY_GATE", None)
    if gate is not None:
        gate.reopen()
        gate._burst_tick = None
        gate._owed = 0


class _InstallLog:
    """#1175: every page installation's window, observed at call boundaries
    through the gate's methods: from the return of ``_Admission.enter``
    (admission closed and drained) to the start of ``_Admission.release``
    (reopening), with the one install call inside. ``self.conn`` is the
    owner connection, a ``_BoundaryConnection`` that becomes ``w["conn"]``.
    A window is marked ``page`` when its install call ran, and records the
    call's ``outcome`` (``commit``, ``abort``, ``busy`` or ``error``; none
    when the attempt was withdrawn before dispatch). ``on_page(window)``
    runs before a window's install call, ``on_call(window)`` too, and
    ``call_sleep`` then stretches the call (a delay in the recording
    connection around the one statement)."""

    def __init__(self, w, owner, mp, *, call_sleep=0.0, on_call=None,
                 on_page=None):
        self.windows: list = []
        self.current = None
        self.conn = conn = _boundary_owner(w)
        self._sleep = call_sleep
        self._on_call = on_call
        self._on_page = on_page
        real_enter, real_release = (owner._Admission.enter,
                                    owner._Admission.release)
        log = self

        def enter(admission):
            real_enter(admission)
            log.current = {"begin": time.perf_counter(), "page": False,
                           "outcome": None}

        def release(admission):
            if log.current is not None:
                log.current["end"] = time.perf_counter()
                log.windows.append(log.current)
                log.current = None
            return real_release(admission)

        mp.setattr(owner._Admission, "enter", enter)
        mp.setattr(owner._Admission, "release", release)
        designated = owner._designated_abort
        refused = owner._refused

        def before(_c, kind, sql):
            window = log.current
            if window is None or not _is_install(kind, sql):
                return
            window["page"] = True
            if self._on_page is not None:
                self._on_page(window)
            if self._on_call is not None:
                self._on_call(window)
            if self._sleep:
                time.sleep(self._sleep)

        def boundary(kind, sql, exc):
            window = log.current
            if window is None or not _is_install(kind, sql):
                return
            window["outcome"] = (
                "commit" if exc is None else "abort" if designated(exc)
                else "busy" if refused(exc) else "error")

        conn.before = before
        conn.on_boundary = boundary

    def pages(self):
        return [w for w in self.windows if w["page"]]

    def census(self):
        """Every window by class (#1174): a page window by its install
        outcome (``unrecorded`` when the call left none), and a window
        that closed with no observed install call."""
        return dict(collections.Counter(
            (w["outcome"] or "unrecorded") if w["page"]
            else "no install call"
            for w in self.windows))


class _Deliveries:
    """``clients`` threads polling ``/api/data`` on a served hub with a
    published live-tick snapshot, and the time of every step the request
    threads take in the delivery modules (a profile hook on the envelope and
    encoder modules, the gate's own parking excluded)."""

    def __init__(self, world, mp, *, clients=4, sessions=300):
        import test_dashboard_json_wire as wire
        self._wire = wire
        ns = world["ns"]
        wire._gate_transcripts_on_header(ns, mp)
        snap = wire._titled_snapshot(
            ns, session_ids=tuple(f"s{i:04d}" for i in range(sessions)))
        self.events: list = []
        self.requests: list = []
        watch = {sys.modules["_cctally_dashboard_envelope"].__file__,
                 _dashboard_json().__file__}
        skip = ("DeliveryGate.", "delivery_checkpoint", "_GcSuppression.")
        events = self.events

        def profile(frame, _event, _arg):
            code = frame.f_code
            if (code.co_filename in watch
                    and not code.co_qualname.startswith(skip)):
                events.append(time.perf_counter())

        threading.setprofile(profile)
        self.hub, self.srv, self.thread = wire._serve_hub(ns, snap)
        self.hub.publish(snap)
        self._stop = threading.Event()
        self._clients = [threading.Thread(target=self._poll, daemon=True)
                         for _ in range(clients)]
        for client in self._clients:
            client.start()
        deadline = time.monotonic() + 30
        while len(self.requests) < 4 * clients:
            assert time.monotonic() < deadline, "the clients never polled"
            time.sleep(0.01)

    def _poll(self):
        port = self.srv.server_address[1]
        while not self._stop.is_set():
            sent = time.perf_counter()
            self._wire._get_api_data(port, visible=True,
                                     accept_encoding="identity")
            self.requests.append((sent, time.perf_counter()))

    def close(self):
        self._stop.set()
        for client in self._clients:
            client.join(30)
        threading.setprofile(None)
        from tests._support_http import stop
        stop(self.srv, self.thread)

    def ran_inside(self, window):
        return [t for t in self.events
                if window["begin"] < t < window["end"]]

    def in_flight(self, window):
        return [r for r in self.requests
                if r[0] < window["end"] and r[1] > window["begin"]]


@pytest.mark.parametrize("outcome", ["commit", "rollback"])
def test_a_page_installation_parks_deliveries_until_commit_or_rollback(
        world, handoff, outcome):
    """#862 §1 F3.2 (Q2a): M-R3A's convoys held the writer lock 110-161 ms
    while the owner used 1.5-2.1 ms of CPU, because request threads took the
    interpreter between the installation's successive SQL calls. With four
    clients polling `/api/data` across installations whose one install call
    is stretched (#1175: the window is observed at call boundaries, from
    admission close to reopen), no delivery step may run inside the window,
    whether the call commits or aborts on a lost page position; the
    announcement that parked them ends its tick's burst, so a second page
    cannot park them again in the same tick; and they run again between two
    installations. Detects: a handoff that reopens before the install call
    returns, or lets a tick park the same deliveries page after page."""
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    _split_estate(oracle, w, entries=16)
    lost = {"n": 0}

    def lose(_window):
        if outcome == "rollback" and lost["n"] == 0:
            lost["n"] += 1
            other = sqlite3.connect(w["path"], isolation_level=None,
                                    timeout=10)
            try:
                other.execute("UPDATE read_model_generations SET"
                              " page_progress = page_progress || ' '"
                              " WHERE state = 'building'")
            finally:
                other.close()
            time.sleep(0.02)

    log = _InstallLog(w, owner, mp, call_sleep=0.004, on_call=lose)
    conn = log.conn
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    deliveries = _Deliveries(world, mp)
    ticks = []
    try:
        for _ in range(40):
            before = len(log.windows)
            run = owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                                      tick_deadline=time.monotonic() + 30)
            ticks.append([w for w in log.windows[before:] if w["page"]])
            if run.state != "working" or len(log.pages()) >= 4:
                break
    finally:
        deliveries.close()
    pages = log.pages()
    assert len(pages) >= 2, ("non-vacuity: installations ran", ticks)
    if outcome == "rollback":
        assert any(w["outcome"] == "abort" for w in pages), pages
    for window in pages:
        assert len(deliveries.in_flight(window)) >= 4, (
            "non-vacuity: four deliveries were in flight across the "
            "installation", window)
        ran = deliveries.ran_inside(window)
        assert not ran, (
            f"{len(ran)} delivery steps ran inside an installation's "
            f"{(window['end'] - window['begin']) * 1000:.1f} ms window "
            f"({window['outcome']})")
    assert all(len(tick) <= 1 for tick in ticks), (
        "a second page parked the deliveries again in the same tick",
        [len(tick) for tick in ticks])
    for earlier, later in zip(pages, pages[1:]):
        assert any(earlier["end"] < t < later["begin"]
                   for t in deliveries.events), (
            "the parked deliveries got no turn between two installations")
    stats = handoff.DELIVERY_GATE.stats()
    assert stats["parkedDeliveries"] > 0 and stats["maxDelayMs"] > 0, stats


def _collections():
    """Every collection's ``(start, stop, thread)``, from ``gc.callbacks``;
    the callback is removed by ``done()``."""
    import gc
    starts: dict = {}
    intervals: list = []

    def callback(phase, _info):
        ident = threading.get_ident()
        if phase == "start":
            starts[ident] = time.perf_counter()
        elif phase == "stop" and ident in starts:
            intervals.append((starts.pop(ident), time.perf_counter(), ident))

    gc.callbacks.append(callback)

    def done():
        gc.callbacks.remove(callback)
        return intervals

    return done


def _overlapping(intervals, windows):
    return [(a, b) for a, b in intervals for window in windows
            if a < window["end"] and b > window["begin"]]


def _install_ticks(owner, conn, log, *, pages, ticks=2000, seconds=30.0,
                provider="claude"):
    runs = []
    deadline = time.monotonic() + seconds
    for _ in range(ticks):
        if time.monotonic() > deadline:
            break
        runs.append(owner.run_projector(conn, provider,
                                        budget=owner.TxBudget(),
                                        tick_deadline=time.monotonic() + 30))
        if runs[-1].state != "working" or len(log.pages()) >= pages:
            break
    return runs


@pytest.mark.parametrize("guard", ["suppressed", "positive_control"])
@pytest.mark.parametrize("allocator", ["owner", "competitor"])
def test_no_automatic_collection_runs_inside_a_page_installation(
        world, handoff, allocator, guard):
    """#862 §1 F3.2 (Q2c): gen2 collections reached 1.9 s on the owner thread
    and 2.27 s on conversation sync; one inside an installation would breach
    F1.6's 50 ms. With a low threshold and tracked allocations during every
    writer window, in one bounded turn at its install call (by the owner
    itself, or by a competing thread that acknowledges the turn), no
    threshold-driven collection may overlap a page installation's window
    (#1175: admission close to reopen, the one install call inside); with
    the suppression made a no-op (the positive control) a collection on the
    allocating thread overlaps a committed one. The gate's clock is frozen
    (#1174): the handoff allowance has its own test, and a host stall
    before dispatch must not withdraw the attempts this oracle needs.
    Detects: an installation that leaves automatic collection enabled."""
    import gc
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    _split_estate(oracle, w, entries=12)
    gate = handoff.DELIVERY_GATE
    # A frozen clock never ends the gate's drain or turn wait: this
    # fixture has no deliveries, so it starts with none owed or active.
    assert (gate._owed, gate._active) == (0, 0), "a clean delivery gate"
    mp.setattr(owner, "time", _FrozenGateClock())
    mp.setattr(handoff, "time", _FrozenGateClock())
    if guard == "positive_control":
        class _NoSuppression:
            def suppress(self):
                pass

            def restore(self):
                pass

        mp.setattr(handoff, "GC_SUPPRESSION", _NoSuppression(),
                   raising=False)
    def garbage(n):
        # Reference cycles: refcounting cannot free them, so the young
        # generation's count rises until a threshold collection runs.
        for _ in range(n):
            cycle = []
            cycle.append(cycle)

    stop_event = threading.Event()
    turns = threading.Condition()
    ledger = {"requested": 0, "served": 0, "missed": 0}

    def take_turn():
        # #1174: one numbered, acknowledged allocation turn. The competitor
        # serves the newest request it has read, so an acknowledgement
        # credits only a request posted before its allocation began; after
        # one miss no turn is requested or credited again.
        with turns:
            if ledger["missed"]:
                return False
            ledger["requested"] += 1
            mine = ledger["requested"]
            turns.notify_all()
            if turns.wait_for(lambda: ledger["served"] >= mine, 5.0):
                return True
            ledger["missed"] += 1
            stop_event.set()
            turns.notify_all()
            return False

    def allocate(window):
        # One allocation turn inside the window, after admission (#1174).
        if allocator == "owner":
            garbage(400)
            window["turn"] = True
        else:
            window["turn"] = take_turn()

    log = _InstallLog(w, owner, mp, call_sleep=0.003, on_call=allocate)
    conn = log.conn

    def compete():
        while True:
            with turns:
                turns.wait_for(lambda: stop_event.is_set() or
                               ledger["requested"] > ledger["served"], 0.05)
                if stop_event.is_set():
                    return
                if ledger["requested"] <= ledger["served"]:
                    continue
                mine = ledger["requested"]
            garbage(400)
            with turns:
                ledger["served"] = mine
                turns.notify_all()

    competitor = threading.Thread(target=compete, daemon=True)
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    gc.enable()
    gc.set_threshold(100, 10, 10)
    done = _collections()
    if allocator == "competitor":
        competitor.start()
    allocating = (competitor.ident if allocator == "competitor"
                  else threading.get_ident())
    runs: list = []
    try:
        runs = _install_ticks(owner, conn, log, pages=4)
    finally:
        stop_event.set()
        with turns:
            turns.notify_all()
        if competitor.is_alive():
            competitor.join(5)
        alive = competitor.is_alive()
        intervals = done()
    assert not alive, "the competitor exited before its records were read"
    assert not ledger["missed"], (
        "the competitor acknowledged every allocation turn", ledger)
    pages = log.pages()
    served = [p for p in pages if p["outcome"] == "commit" and p.get("turn")]
    # #1174: a short floor names its cause from every window's class and
    # every projector run.
    assert len(served) >= 2, (
        "non-vacuity: two installations committed after an allocation turn",
        log.census(), sum(1 for p in pages if p.get("turn")),
        [(r.state, r.transactions, r.overruns,
          round(r.max_lock_hold_ms, 1)) for r in runs])
    assert intervals, "non-vacuity: collections ran"
    if guard == "positive_control":
        mine = [(a, b) for a, b, ident in intervals if ident == allocating]
        assert _overlapping(mine, served), (
            "positive control: without the suppression a collection on the "
            "allocating thread runs inside a committed installation",
            len(served), len(mine), len(intervals))
    else:
        overlapping = _overlapping([(a, b) for a, b, _ in intervals], pages)
        assert not overlapping, (
            f"{len(overlapping)} collections ran inside a page "
            "installation's window")


@pytest.mark.parametrize("first", ["collector", "install"])
def test_the_startup_collection_never_overlaps_a_page_installation(
        world, handoff, first):
    """#862 §1 F3.2 (Q2c): the dashboard's startup collect-and-freeze runs
    one full collection (580-820 ms on a full heap) on its own thread. Raced
    against the owner's page installations in either arrival order, it never
    overlaps an installation's writer window: an installation defers while
    it is pending or running, and it waits for the installation in progress.
    Detects: an explicit collection that ignores the install window."""
    import gc
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    _split_estate(oracle, w, entries=12)
    world["ns"]["SSEHub"]
    dash = sys.modules["_cctally_dashboard"]
    interval: dict = {}

    def collect():
        interval["start"] = time.perf_counter()
        gc.collect()
        time.sleep(0.08)
        interval["end"] = time.perf_counter()

    freeze = dash._StartupHeapFreeze(collect=collect, freeze=lambda: None)
    freeze._requested = True
    collector = threading.Thread(target=freeze.run, daemon=True)

    def on_page(window):
        if first == "install" and not collector.is_alive() \
                and "start" not in interval:
            freeze._wake.set()
            collector.start()
            time.sleep(0.03)

    log = _InstallLog(w, owner, mp, call_sleep=0.002, on_page=on_page)
    conn = log.conn
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    if first == "collector":
        freeze._wake.set()
        collector.start()
        deadline = time.monotonic() + 10
        while "start" not in interval:
            assert time.monotonic() < deadline
            time.sleep(0.001)
    _install_ticks(owner, conn, log, pages=4)
    collector.join(10)
    assert "end" in interval, "non-vacuity: the startup collection ran"
    pages = log.pages()
    assert pages, "non-vacuity: installations ran"
    overlapping = _overlapping([(interval["start"], interval["end"])], pages)
    assert not overlapping, (
        "the startup collection overlapped a page installation", first)


@pytest.mark.parametrize("outcome", ["commit", "abort", "busy", "withdrawn",
                                     "staging"])
@pytest.mark.parametrize("initially", ["enabled", "disabled"])
def test_an_installation_restores_the_exact_collection_state(
        world, handoff, initially, outcome):
    """#862 §1 F3.2 (Q2c), re-expressed at #1175's call boundary:
    collection is off through the one install call and the prior state is
    restored exactly, and so are the connection settings the installer
    changes (``isolation_level`` and ``busy_timeout``), after a commit, a
    position abort, a busy writer (yielded at once, never waited on inside
    the handoff), a withdrawal before dispatch and a staging failure.
    Detects: an installation that collects inside its call, leaves
    collection disabled (or enables it when it was off), blocks on a busy
    writer while admission is closed, or leaves a tick connection with
    ``busy_timeout = 0`` or in autocommit."""
    import gc
    oracle, w, owner, conn, _clock, deadline = _boundary_estate(
        world, handoff, entries=8)
    mp, path = world["mp"], w["path"]
    conn.isolation_level = ""
    conn.execute("PRAGMA busy_timeout = 1234")
    inside: list = []
    holder: dict = {}

    def before(c, kind, sql):
        if not _is_install(kind, sql):
            return
        inside.append((gc.isenabled(), c.isolation_level,
                       c.execute("PRAGMA busy_timeout").fetchone()[0]))
        if "done" in holder:
            return
        holder["done"] = True
        if outcome == "abort":
            other = sqlite3.connect(path, isolation_level=None, timeout=10)
            other.execute("UPDATE read_model_generations SET page_progress ="
                          " page_progress || ' ' WHERE state = 'building'")
            other.close()
        elif outcome == "busy":
            other = sqlite3.connect(path, isolation_level=None, timeout=0)
            other.execute("BEGIN IMMEDIATE")
            holder["blocker"] = other
            holder["at"] = time.perf_counter()

    if outcome == "withdrawn":
        real_outlasted = owner._Admission.outlasted

        def outlasted(self):
            if "done" not in holder:
                holder["done"] = True
                return True
            return real_outlasted(self)

        mp.setattr(owner._Admission, "outlasted", outlasted)
    if outcome == "staging":
        real_stage = owner._stage_plan

        def stage(*args, **kwargs):
            if "done" not in holder:
                holder["done"] = True
                raise sqlite3.OperationalError("injected staging failure")
            return real_stage(*args, **kwargs)

        mp.setattr(owner, "_stage_plan", stage)
    conn.before = before
    (gc.enable if initially == "enabled" else gc.disable)()
    raised = None
    try:
        run = _run(owner, conn, "claude", deadline)
    except sqlite3.OperationalError as exc:
        raised, run = exc, None
    finally:
        if "blocker" in holder:
            waited = time.perf_counter() - holder["at"]
            holder["blocker"].execute("ROLLBACK")
            holder["blocker"].close()
    assert "done" in holder, "non-vacuity: the outcome was injected"
    assert gc.isenabled() is (initially == "enabled"), (
        "the collection state was not restored exactly", initially, outcome)
    assert conn.isolation_level == ""
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    if outcome == "staging":
        assert raised is not None and "injected" in str(raised), raised
    else:
        assert raised is None, raised
    if outcome == "busy":
        assert waited < 0.5, (
            f"the installation waited {waited * 1000:.0f} ms for a busy "
            "writer inside the handoff")
        assert run.state == "working", run
    if outcome in ("commit", "abort"):
        # A page's install runs gated (nonblocking, collection off); the
        # replay switch's runs outside the handoff, with the connection's
        # own busy timeout.
        pages = [state for state in inside if state[2] == 0]
        assert pages, "non-vacuity: a page's install call ran"
        assert all(state[:2] == (False, None) for state in pages), (
            "collection on, or the connection not autocommit, inside a "
            "page's install call", inside)
        assert all(state[1:] == (None, 1234) for state in inside
                   if state[2] != 0), inside
    conn.before = None
    final = _run_to_end(owner, conn, "claude", deadline)
    assert final.state == "caught_up", final
    oracle.assert_oracle(w, "claude")


class _GateClock:
    """The gate's clock (``perf_counter``) under the test's control, shared
    by the owner and the gate modules; every other attribute is ``time``'s."""

    def __init__(self):
        self.t = 1000.0

    def perf_counter(self):
        return self.t

    def advance_ms(self, ms):
        self.t += ms / 1000.0

    def __getattr__(self, name):
        return getattr(time, name)


def _first_page_install(owner, mp, path, state):
    """Wrap ``_install`` so the first page's attempt records its durable
    state before the call, its result or its yield, and the install calls
    dispatched before it (``state['calls']`` against ``state['log']``)."""
    real_install = owner._install

    def install(c, request, **kwargs):
        if request.kind != "page" or "generation" in state:
            return real_install(c, request, **kwargs)
        state.update(generation=request.generation_id,
                     before=_durable(path, request.generation_id),
                     calls=len(state["log"]))
        try:
            result = real_install(c, request, **kwargs)
        except owner._PageYielded as exc:
            state["yielded"] = exc
            raise
        state["result"] = result
        return result

    mp.setattr(owner, "_install", install)


@pytest.mark.parametrize("late", ["dispatch", "reopen", "none"])
def test_the_handoff_allowance_covers_admission_through_dispatch(
        world, handoff, late):
    """#862 R3-E R7 (§1 F3.2), re-expressed for #1175 (A9): the handoff's
    one 5 ms allowance runs from the announcement's close through dispatch
    of the install call, on the gate's clock, and reopening is timed into
    ``handoff_ms``. A dispatch that would start past the allowance is
    withdrawn untouched: no install call runs, durable state is unchanged,
    the preparation-failure count stays zero, admission reopens and
    collection is restored, and a later step installs the page. A 20 ms
    reopening after a commit is timed into ``handoff_ms`` and the committed
    page is never reported withdrawn. Replaces
    ``test_the_handoff_allowance_covers_the_writer_attempt`` and its direct
    ``_HandoffTx`` use. Detects: a dispatch that outlasts the allowance and
    installs anyway, a withdrawal that changes durable state or counts a
    preparation failure, or reopening outside the timed allowance."""
    import gc
    oracle, w = _oracle_world(world)
    owner, mp, path = w["owner"], world["mp"], w["path"]
    _split_estate(oracle, w, entries=8)
    clock = _GateClock()
    mp.setattr(owner, "time", clock)
    mp.setattr(handoff, "time", clock)
    conn = _boundary_owner(w)
    gate = handoff.DELIVERY_GATE
    allowance = gate.ALLOWANCE_SECONDS * 1000.0
    state: dict = {"log": []}
    conn.before = lambda _c, kind, sql: (
        state["log"].append(sql) if _is_install(kind, sql) else None)
    _first_page_install(owner, mp, path, state)
    if late == "dispatch":
        real_announce = gate.announce

        def announce(*args, **kwargs):
            admitted = real_announce(*args, **kwargs)
            if "generation" in state and "late" not in state:
                state["late"] = True
                clock.advance_ms(allowance + 1.0)
            return admitted

        mp.setattr(gate, "announce", announce)
    elif late == "reopen":
        real_end = gate.end_install

        def end_install():
            if "late" not in state:
                state["late"] = True
                clock.advance_ms(20.0)
            return real_end()

        mp.setattr(gate, "end_install", end_install)
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    gc.enable()
    run = owner.run_projector(conn, "claude", budget=owner.TxBudget(),
                              tick_deadline=time.monotonic() + 30)
    assert "generation" in state, "non-vacuity: a page reached the handoff"
    assert late == "none" or state.get("late"), "non-vacuity: delayed"
    assert not gate.closed and gc.isenabled(), (
        "admission or collection was left suspended", gate.closed)
    generation = state["generation"]
    if late == "dispatch":
        yielded = state.get("yielded")
        assert yielded is not None, ("a dispatch past the allowance was not "
                                     "withdrawn", state.get("result"))
        assert len(state["log"]) == state["calls"], (
            "the withdrawn page's install call ran")
        assert yielded.handoff_ms > allowance, yielded.handoff_ms
        assert _durable(path, generation) == state["before"]
        assert run.state == "working" and run.lost_fences == 0, run
        assert not owner._PAGE_PREPARE_FAILURES
    else:
        result = state.get("result")
        assert result is not None and result.committed, state
        if late == "reopen":
            assert result.handoff_ms >= 20.0 - 1e-6, (
                f"the reopening is outside the timed handoff "
                f"({result.handoff_ms:.2f} ms)")
        else:
            assert result.handoff_ms <= allowance, result.handoff_ms
        assert len(_durable(path, generation)[1]) > len(state["before"][1])
    final = _run_to_end(owner, conn, "claude",
                        lambda: time.monotonic() + 30)
    assert final.state == "caught_up", final
    oracle.assert_oracle(w, "claude")


@pytest.mark.parametrize("delay_in", ["call", "release", "reopen", "policy"])
def test_only_pre_commit_work_and_the_commit_lengthen_an_installation_hold(
        world, handoff, delay_in):
    """#862 §1 F3.2 (Q2d), at #1175's call boundary: the timing control. An
    independent 40 ms delay inside a page's one install call lengthens its
    recorded hold and its window; the same delay in the release check after
    the call returned (#1175 §5 step 11: ``t1`` is stamped at the return,
    before §5.5's checks) does not lengthen the hold; in the reopening it
    lengthens the handoff (``handoff_ms``) but not the hold; in the
    post-commit checkpoint policy call it lengthens neither, and that call
    runs with delivery admission reopened and collection restored, on a
    connection armed with ``wal_autocheckpoint=0`` (F2.2). Detects:
    post-commit WAL work inside the measured hold or the handoff, a hold
    that misses the install call, or a hold that counts the release check,
    which under a GIL-holding thread recorded overruns for pages whose
    native lock hold stayed within 2 ms (#1175 M1)."""
    import gc
    import _lib_wal_checkpoint
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    _split_estate(oracle, w, entries=8)
    delay = 0.04
    state = {"delayed": False}
    seen: dict = {}
    results: list = []

    def stretch(window):
        if delay_in == "call" and not state["delayed"]:
            state["delayed"] = True
            time.sleep(delay)
        if delay_in == "release" and window.get("page"):
            state["armed"] = True

    log = _InstallLog(w, owner, mp, on_call=stretch)
    conn = log.conn
    real_install = owner._install

    def install(c, request, **kwargs):
        result = real_install(c, request, **kwargs)
        if request.kind == "page":
            results.append(result)
        return result

    mp.setattr(owner, "_install", install)
    if delay_in == "release":
        real_live = owner._live_write_statement

        def live_write_statement(c):
            # The first check after a page's install call returned.
            if state.get("armed") and not state["delayed"]:
                state["delayed"] = True
                time.sleep(delay)
            return real_live(c)

        mp.setattr(owner, "_live_write_statement", live_write_statement)
    gate = handoff.DELIVERY_GATE
    if delay_in == "reopen":
        real_end = gate.end_install

        def end_install():
            if (not state["delayed"] and log.windows
                    and log.windows[-1]["outcome"] == "commit"):
                state["delayed"] = True
                time.sleep(delay)
            return real_end()

        mp.setattr(gate, "end_install", end_install)
    real_after = _lib_wal_checkpoint.after_commit

    def after_commit(c):
        if (delay_in == "policy" and not state["delayed"]
                and log.windows and log.windows[-1]["page"]
                and log.windows[-1]["outcome"] == "commit"):
            state["delayed"] = True
            seen["gate_open"] = not gate.closed
            seen["collecting"] = gc.isenabled()
            time.sleep(delay)
        return real_after(c)

    mp.setattr(_lib_wal_checkpoint, "after_commit", after_commit)
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    gc.enable()
    runs = []
    for _ in range(50):
        runs.append(owner.run_projector(conn, "claude",
                                        budget=owner.TxBudget(),
                                        tick_deadline=time.monotonic() + 30))
        if state["delayed"] or runs[-1].state != "working":
            break
    assert state["delayed"], "non-vacuity: the delay was injected"
    assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
    held = max(run.max_lock_hold_ms for run in runs)
    handoff_ms = max(result.handoff_ms for result in results)
    if delay_in == "call":
        assert held >= delay * 1000.0, (
            f"a delay in the install call did not lengthen the hold "
            f"({held:.1f} ms)")
        assert max(w_["end"] - w_["begin"] for w_ in log.pages()) >= delay
    else:
        assert held < delay * 1000.0, (
            f"the {delay_in} delay reached the hold ({held:.1f} ms)")
    if delay_in == "reopen":
        assert handoff_ms >= delay * 1000.0, handoff_ms
    if delay_in == "policy":
        assert handoff_ms < delay * 1000.0, handoff_ms
        assert seen == {"gate_open": True, "collecting": True}, (
            "the post-commit policy ran inside the handoff", seen)


# ── #1175: a bootstrap page installed by one autocommit statement ──────────


class _BoundaryConnection(sqlite3.Connection):
    """The owner connection as #1175's call-boundary tests observe it: after
    every raw return or exceptional exit of ``execute``, ``executemany`` and
    ``commit``, ``on_boundary(kind, sql, exc)`` runs while it is set;
    ``before(conn, kind, sql)`` runs before each call and ``after(conn,
    kind, sql)`` after each successful one (injection points, which may
    raise). A ``sqlite3.Connection`` subclass, so the owner's statement walk
    reads the real connection handle."""

    on_boundary = None
    before = None
    after = None

    def _act(self, kind, sql, call, *args):
        hook = self.before
        if hook is not None:
            hook(self, kind, sql)
        try:
            result = call(*args)
            hook = self.after
            if hook is not None:
                hook(self, kind, sql)
        except BaseException as exc:
            boundary = self.on_boundary
            if boundary is not None:
                boundary(kind, sql, exc)
            raise
        boundary = self.on_boundary
        if boundary is not None:
            boundary(kind, sql, None)
        return result

    def execute(self, sql, *args):
        return self._act("execute", sql, super().execute, sql, *args)

    def executemany(self, sql, *args):
        return self._act("executemany", sql, super().executemany, sql, *args)

    def commit(self):
        return self._act("commit", "COMMIT", super().commit)


def _boundary_owner(w, *, isolation_level=None):
    """The owner connection on the oracle world's store, through
    ``_BoundaryConnection``; it becomes ``w["conn"]``."""
    conn = sqlite3.connect(w["path"], isolation_level=isolation_level,
                           timeout=10, factory=_BoundaryConnection)
    _OPEN.append(conn)
    w["conn"] = conn
    return conn


def _writer_free(path):
    """Whether another connection can take the writer lock right now: a
    fresh connection's ``BEGIN IMMEDIATE`` with a zero busy timeout."""
    probe = sqlite3.connect(path, isolation_level=None, timeout=0)
    try:
        probe.execute("PRAGMA busy_timeout = 0")
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return False
        probe.execute("ROLLBACK")
        return True
    finally:
        probe.close()


def _row_images(path, tables):
    """``{table: {declared primary key: full row}}`` for ``tables``, read in
    one snapshot on a fresh connection."""
    reader = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        reader.execute("BEGIN")
        out = {}
        for table in tables:
            info = reader.execute(
                "SELECT name, pk FROM pragma_table_info(?)", (table,)
            ).fetchall()
            names = [name for name, _pk in info]
            keys = [names.index(name) for name, pk in
                    sorted((r for r in info if r[1]), key=lambda r: r[1])]
            out[table] = {tuple(row[i] for i in keys): tuple(row)
                          for row in reader.execute(f"SELECT * FROM {table}")}
        reader.execute("ROLLBACK")
        return out
    finally:
        reader.close()


class _CompetitorTurn:
    """A same-process thread that runs one ``sorted()`` over a fixed
    120,000-float list per ``turn()``: a C call that holds the interpreter
    lock throughout (#1175 §4.2's competitor). ``turn`` releases it, waits
    for its acknowledgement and re-raises any exception it reports."""

    def __init__(self):
        import random
        rng = random.Random(1175)
        self.data = [rng.random() for _ in range(120_000)]
        self.turns = 0
        self._go = threading.Event()
        self._done = threading.Event()
        self._stop = False
        self._error = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while True:
            self._go.wait()
            self._go.clear()
            if self._stop:
                self._done.set()
                return
            try:
                sorted(self.data)
            except BaseException as exc:  # noqa: BLE001 — reported to turn()
                self._error = exc
            self._done.set()

    def turn(self):
        self._done.clear()
        self._go.set()
        if not self._done.wait(30):
            raise AssertionError("the competitor never acknowledged its turn")
        self.turns += 1
        if self._error is not None:
            error, self._error = self._error, None
            raise error

    def close(self):
        self._stop = True
        self._go.set()
        self._thread.join(5)


class _FrozenGateClock:
    """``time`` with a ``perf_counter`` that never advances: the delivery
    gate's clock, so neither its allowance nor its drain stops a run whose
    every boundary hands the interpreter to a competitor. ``monotonic``
    (the owner's deadlines and holds) stays real."""

    def perf_counter(self):
        return 1000.0

    def __getattr__(self, name):
        return getattr(time, name)


_INSTALL_PREFIX = 'INSERT INTO temp."_cctally_rmi_install"'


def _codex_boundary_estate(oracle, w):
    """Four Codex conversations (a thread and a file row each) of two
    entries each: at two rows a page, every Codex relation takes at least
    two pages."""
    for k in range(4):
        path = f"/r/c{k}.jsonl"
        oracle.codex_thread(w, "root", f"c{k}", "native", path, cwd="/w",
                            root_thread=f"t{k}")
        oracle.codex_file(w, "root", path, "native")
        for minute in range(2):
            oracle.codex_entry(w, "root", path, f"c{k}", minute * 4 + k,
                               10 + minute)


def _boundary_oracle(world, handoff, provider):
    """#1175 T1's oracle: bootstrap ``provider`` from ``pages`` to
    ``caught_up`` through ``run_projector`` on a ``_BoundaryConnection``,
    with a non-expiring deadline, the delivery gate on a frozen clock and
    fixed two-row pages. In every window (a ``bootstrap_step`` whose entry
    phase is ``pages``, the replay switch included), at every return or
    exceptional exit of the owner's calls, a separate connection must take
    the writer lock at once, the row images are read, and a competitor
    turn runs. Returns the report the tests assert on."""
    import _cctally_db
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    if provider == "codex":
        mp.setattr(owner, "PAGE_START_ROWS", 2)
        _codex_boundary_estate(oracle, w)
    else:
        _split_estate(oracle, w, entries=6)
    mp.setattr(owner, "_next_page_width",
               lambda width, *args, **kwargs: width)
    clock = _FrozenGateClock()
    mp.setattr(handoff, "time", clock)
    mp.setattr(owner, "time", clock)
    conn = _boundary_owner(w)
    path = w["path"]
    tables = ("accounting_feed_consumers", "read_model_generations",
              "read_model_fences", *_cctally_db.ACCOUNTING_VERSIONED_TABLES)
    report = {"busy": [], "problems": [], "hook_errors": [], "windows": [],
              "installed": {}, "replay": 0, "prepare_failures": 0,
              "diagnostics": [], "path": path}
    competitor = _CompetitorTurn()
    real_failed = owner._prepare_failed
    real_diag = owner._diagnostic
    real_rows = owner._PagePreparer.rows
    real_step = owner.bootstrap_step
    window = {}

    def prepare_failed(*args, **kwargs):
        report["prepare_failures"] += 1
        return real_failed(*args, **kwargs)

    def diagnostic(op, outcome, **kwargs):
        report["diagnostics"].append((op, outcome))
        return real_diag(op, outcome, **kwargs)

    def rows(self):
        out = real_rows(self)
        if window:
            window["rows"] = out
        return out

    def boundary(kind, sql, exc):
        try:
            free = _writer_free(path)
            if not free:
                report["busy"].append((len(report["windows"]), kind,
                                       " ".join(str(sql).split())[:80],
                                       None if exc is None
                                       else type(exc).__name__))
            images = _row_images(path, tables)
            if images != window["last"]:
                window["transitions"].append(
                    (kind, str(sql), window["last"], images))
                window["last"] = images
            competitor.turn()
        except BaseException as error:  # noqa: BLE001 — asserted after
            report["hook_errors"].append(repr(error))

    def step(c, provider_, generation_id, **kwargs):
        if c is not conn:
            return real_step(c, provider_, generation_id, **kwargs)
        reader = sqlite3.connect(path, isolation_level=None, timeout=10)
        try:
            entry = owner.load_generation(reader, generation_id)
        finally:
            reader.close()
        if entry is None or entry.progress.get("phase") != "pages":
            return real_step(c, provider_, generation_id, **kwargs)
        window.clear()
        window.update(entry=entry, transitions=[],
                      last=_row_images(path, tables))
        conn.on_boundary = boundary
        outcome = None
        try:
            outcome = real_step(c, provider_, generation_id, **kwargs)
            return outcome
        finally:
            conn.on_boundary = None
            final = _row_images(path, tables)
            if final != window["last"]:
                window["transitions"].append(("exit", "", window["last"],
                                              final))
            report["windows"].append(_judge_window(
                owner, provider_, generation_id, dict(window), outcome,
                report))
            window.clear()

    mp.setattr(owner, "_prepare_failed", prepare_failed)
    mp.setattr(owner, "_diagnostic", diagnostic)
    mp.setattr(owner._PagePreparer, "rows", rows)
    mp.setattr(owner, "bootstrap_step", step)
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    try:
        for _ in range(400):
            run = owner.run_projector(conn, provider, budget=owner.TxBudget(),
                                      tick_deadline=time.monotonic() + 3600)
            if run.state != "working":
                break
    finally:
        conn.on_boundary = None
        competitor.close()
        mp.setattr(owner, "bootstrap_step", real_step)
    report["state"] = run.state
    report["turns"] = competitor.turns
    report["oracle"] = (oracle, w)
    return report


def _judge_window(owner, provider, generation_id, window, outcome, report):
    """(b) and (c) for one window: a window that installed a page or
    switched to replay changed the row images at exactly one return, the
    install ``execute``'s, and the change is the expected one; a window that
    yielded changed nothing."""
    import json
    transitions = window["transitions"]
    entry = window["entry"]
    path = report["path"]
    problems = report["problems"]
    if outcome is None:
        problems.append(("a window raised", len(report["windows"])))
        return window
    installed = outcome.pages_done == 1
    switched = outcome.phase == "replay"
    if not installed and not switched:
        if transitions:
            problems.append(("(b) a yielded window changed the row images",
                             [(k, s[:60]) for k, s, _a, _b in transitions]))
        return window
    if len(transitions) != 1 or not (
            transitions[0][0] == "execute"
            and transitions[0][1].startswith(_INSTALL_PREFIX)):
        problems.append(("(b) the row images did not change at exactly the "
                         "install execute's return",
                         [(k, " ".join(s.split())[:60])
                          for k, s, _a, _b in transitions]))
        if not transitions:
            return window
    _kind, _sql, before, after = transitions[-1]
    f = outcome.fence
    consumer = {k: v for k, v in after["accounting_feed_consumers"].items()
                if before["accounting_feed_consumers"].get(k) != v}
    if len(consumer) != 1:
        problems.append(("(c) the consumer rows changed wrongly", consumer))
    generation_row = after["read_model_generations"][(generation_id,)]
    fences = {k: v for k, v in after["read_model_fences"].items()
              if before["read_model_fences"].get(k) != v}
    changed_pages = {}
    import _cctally_db
    for table in _cctally_db.ACCOUNTING_VERSIONED_TABLES:
        for key in set(before[table]) | set(after[table]):
            if before[table].get(key) != after[table].get(key):
                changed_pages[(table, key)] = after[table].get(key)
    progress = entry.progress
    if switched:
        expected = json.dumps(dict(progress, phase="replay"))
        report["replay"] += 1
        if fences or changed_pages:
            problems.append(("(c) the replay switch wrote fences or rows",
                             fences, len(changed_pages)))
    else:
        relation, info = next((rel, i) for rel, i in
                              progress["relations"].items()
                              if i["next"] <= i["upper"])
        lo = int(info["next"])
        key = (generation_id, provider, "page", relation, lo)
        row = fences.get(key)
        if row is None or len(fences) != 1:
            problems.append(("(c) the page fence row is wrong", key, fences))
            return window
        hi = row[5]
        expected = json.dumps(owner._next_page_progress(entry, relation, hi))
        report["installed"][relation] = report["installed"].get(
            relation, 0) + 1
        rows = window.get("rows")
        if rows is None:
            problems.append(("(c) no page preparation was observed",))
        else:
            planned = {}
            for table, final in rows.final.items():
                shape = rows.shape(table)
                for pk, image in final.items():
                    planned[(table, pk)] = (
                        None if image is None
                        else tuple(image[c] for c in shape.columns))
            stray = sorted(k for k in changed_pages if k not in planned)
            wrong = sorted(k for k, image in planned.items()
                           if after[k[0]].get(k[1]) != image)
            if stray or wrong:
                problems.append(("(c) the page tables do not hold the plan's "
                                 "keys with its images", stray[:3],
                                 wrong[:3]))
    progress_text = generation_row[_column_index(
        path, "read_model_generations", "page_progress")]
    if progress_text != expected:
        problems.append(("(c) the generation's progress is not the "
                         "expected text", progress_text, expected))
    stored = after["accounting_feed_consumers"].get((f.name,))
    fields = ("acknowledged_seq", "staged_through_seq", "page_seq",
              "lease_token", "lease_until")
    published = (f.acknowledged_seq, f.staged_through_seq, f.page_seq,
                 f.token, f.lease_until)
    if stored is None or tuple(
            stored[_column_index(path, "accounting_feed_consumers", c)]
            for c in fields) != published:
        problems.append(("(c) the consumer is not the published successor",
                         stored, f))
    old = before["accounting_feed_consumers"].get((f.name,))
    seq = _column_index(path, "accounting_feed_consumers", "page_seq")
    if old is None or old[seq] + 1 != f.page_seq:
        problems.append(("(c) the page sequence did not advance by one",
                         old, f))
    return window


_COLUMNS: dict = {}


def _column_index(path, table, column):
    """``column``'s position in ``SELECT * FROM table`` (a row image)."""
    if table not in _COLUMNS:
        reader = sqlite3.connect(path)
        try:
            _COLUMNS[table] = [r[1] for r in reader.execute(
                "SELECT * FROM pragma_table_info(?)", (table,))]
        finally:
            reader.close()
    return _COLUMNS[table].index(column)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_bootstrap_page_holds_no_writer_lock_at_any_return_to_python(
        world, handoff, provider):
    """#1175 (A3, A6): a split page's installing transaction held the
    ``cache.db`` writer lock from ``BEGIN IMMEDIATE`` to the commit's
    return, and each return from SQLite to Python inside it waited for the
    interpreter lock, so a same-process thread in long C calls stretched
    the hold to 455 ms against D4's 50 ms. Every page, and the
    pages-to-replay switch, must take and release the lock inside one
    statement: at every return or exceptional exit of the owner's
    ``execute``, ``executemany`` and ``commit`` inside a window, with a
    GIL-holding competitor turn after each, (a) another connection takes
    the writer at once, (b) the stored rows change at exactly one return,
    the install ``execute``'s (none in a yielded window), and (c) the change
    is the published fence, the page's progress text, its fence row and its
    planned rows, ending at the cold truth with no preparation counted as
    failed. Detects: a writer lock held at a return to Python, which a
    same-process interpreter-lock holder stretches without bound (the
    #1175 outage of every other cache writer)."""
    report = _boundary_oracle(world, handoff, provider)
    assert not report["hook_errors"], report["hook_errors"][:3]
    assert not report["busy"], (
        "(a) the writer lock was held at a return to Python "
        "(window, call, statement, exception)", report["busy"][:5])
    assert not report["problems"], report["problems"][:5]
    assert report["state"] == "caught_up", report["state"]
    import _cctally_read_model_apply as apply
    relations = apply.BOOTSTRAP_RELATIONS[provider]
    assert all(report["installed"].get(r, 0) >= 2 for r in relations), (
        "non-vacuity: two pages installed per relation", report["installed"])
    assert report["replay"] == 1, "non-vacuity: the replay switch ran"
    assert report["turns"] > 0, "non-vacuity: competitor turns ran"
    assert report["prepare_failures"] == 0
    assert not [d for d in report["diagnostics"]
                if d[0] in ("read-model-page-prepare",
                            "read-model-page-install")], report["diagnostics"]
    oracle, w = report["oracle"]
    oracle.assert_oracle(w, provider)


def _defective_installer(owner, control):
    """``owner._install`` with one of #1175 T1's three defects: the page's
    writes split over two autocommit statements, a write statement left
    live across a return to Python, or the replay switch installed in an
    explicit ``_Tx`` transaction."""
    real = owner._install

    def install(conn, request, **kwargs):
        if control == "two_statements":
            conn.execute("UPDATE read_model_generations SET updated_at = ?"
                         " WHERE generation = ?",
                         ("defect", request.generation_id))
        elif control == "live_write_cursor":
            cursor = conn.execute(
                "UPDATE read_model_generations SET updated_at = updated_at"
                " WHERE generation = ? RETURNING generation",
                (request.generation_id,))
            cursor.close()
        elif control == "replay_on_tx" and request.kind == "replay":
            with owner._Tx(conn, kwargs["progress"], kwargs["budget"]) as tx:
                conn.execute(owner._FENCE_SQL, request.fence_params)
                conn.execute(
                    "UPDATE read_model_generations SET page_progress = ?"
                    " WHERE generation = ? AND page_progress = ?",
                    (request.new_progress, request.generation_id,
                     request.old_progress))
                tx.commit()
            return owner._InstallResult(
                committed=True, held_ms=tx.held_ms,
                committed_at=tx.committed_at, parked=False, handoff_ms=0.0,
                route="explicit")
        return real(conn, request, **kwargs)

    return install


@pytest.mark.parametrize("control", ["two_statements", "live_write_cursor",
                                     "replay_on_tx"])
def test_the_boundary_oracle_reports_a_defective_installer(world, handoff,
                                                           control):
    """#1175 T1's negative controls: the call-boundary oracle must see each
    defect an installer could reintroduce, or its pass says nothing.
    Splitting a page over two autocommit statements changes the stored rows
    at two returns ((b)); a write statement kept live across a return holds
    the writer there ((a)); a replay switch in ``_Tx`` holds it from its
    ``BEGIN IMMEDIATE`` ((a)). Detects: a vacuous boundary oracle that
    would pass a writer lock held at a return to Python."""
    owner = world["owner"]
    world["mp"].setattr(owner, "_install",
                        _defective_installer(owner, control))
    report = _boundary_oracle(world, handoff, "claude")
    assert not report["hook_errors"], report["hook_errors"][:3]
    if control == "two_statements":
        assert any(p[0].startswith("(b)") for p in report["problems"]), (
            report["problems"][:3])
    else:
        assert report["busy"], "the held writer went unseen"


def _bound_standalone(statement):
    """A trigger statement compiled on its own: each ``NEW."x"`` becomes the
    named parameter ``:x``."""
    import re
    return re.sub(r'NEW\."([a-z_]+)"', r":\1", statement)


def _plan_lines(conn, statement):
    import re
    names = set(re.findall(r":([a-z_]+)", statement))
    return [row[3] for row in conn.execute(
        "EXPLAIN QUERY PLAN " + statement, {n: None for n in names})]


def _install_world(world, provider):
    """A bootstrapped store whose generation is put back to ``building``,
    with the provider's live consumer as a ``ConsumerFence``: the install
    statement's two compare-and-sets then pass, so the trigger's plan work
    can be measured on the store's real page tables."""
    import json
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    _split_estate(oracle, w, provider=provider)
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    for _ in range(100):
        run = owner.run_projector(conn, provider, budget=owner.TxBudget(),
                                  tick_deadline=time.monotonic() + 30)
        if run.state != "working":
            break
    assert run.state == "caught_up", run
    # A fresh connection: the bootstrap's installer objects lived in the
    # TEMP schema of the one it used.
    conn = w["conn"] = sqlite3.connect(w["path"], isolation_level=None,
                                       timeout=10)
    _OPEN.append(conn)
    digest = owner.pricing_digest(provider)
    generation = owner.active_generation(conn, provider, digest)
    conn.execute("UPDATE read_model_generations SET state = 'building'"
                 " WHERE generation = ?", (generation.generation,))
    name = owner.consumer_name(provider, digest)

    def fence():
        row = conn.execute(
            "SELECT format, kernel_version, store_incarnation, feed_epoch,"
            " acknowledged_seq, staged_through_seq, page_seq, lease_owner,"
            " lease_token, lease_until FROM accounting_feed_consumers"
            " WHERE name = ?", (name,)).fetchone()
        return owner.ConsumerFence(
            name=name, provider=provider, pricing_digest=digest,
            token=row[8], holder=row[7] or "", format=row[0],
            kernel_version=row[1], store_incarnation=row[2],
            feed_epoch=row[3], acknowledged_seq=row[4],
            staged_through_seq=row[5], page_seq=row[6], lease_until=row[9])

    def parameters(fence_key):
        f = fence()
        text = conn.execute(
            "SELECT page_progress FROM read_model_generations"
            " WHERE generation = ?", (generation.generation,)).fetchone()[0]
        assert json.loads(text)["phase"] == "done"
        return owner._install_parameters(
            generation_id=generation.generation, old_progress=text,
            new_progress=text, updated_at="t",
            fence_params=owner._fence_params(
                f, new_ack=f.acknowledged_seq,
                new_staged=f.staged_through_seq, new_page=f.page_seq + 1,
                moment=time.time()),
            fence_record=(provider, "page", fence_key, 1, 2, 3))

    return w, generation.generation, parameters, fence


def _template_table(conn, provider, generation):
    """The page table holding the most rows of ``generation``, and one of
    those rows as a column dict."""
    import _cctally_db
    counts = sorted(
        ((conn.execute(f"SELECT count(*) FROM {t} WHERE generation = ?",
                       (generation,)).fetchone()[0], t)
         for t in _cctally_db.ACCOUNTING_VERSIONED_TABLES), reverse=True)
    count, table = counts[0]
    assert count, "non-vacuity: the bootstrap wrote a page table"
    cursor = conn.execute(f"SELECT * FROM {table} WHERE generation = ?"
                          " LIMIT 1", (generation,))
    names = [d[0] for d in cursor.description]
    return table, dict(zip(names, cursor.fetchone()))


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_install_work_does_not_grow_with_the_table_or_the_group(world,
                                                                provider):
    """#1175 T5 (A3): the one-statement installation moves the page's whole
    write into one ``sqlite3_step``, so its native hold is its trigger
    program's work; that work must be bounded by the page, never by the
    table or quadratic in an update group. Plans (diagnostic): every
    generated page statement and the fence record, compiled standalone,
    reach target rows by a full-key search and never scan a page table, and
    the correlated stage lookup binds every key column. Work (decisive):
    the actual install statement's virtual-machine steps, counted by a
    progress handler, grow by less than 2.0 from a 2,000-row to a 32,000-row
    table and by at most 12.0 from an 8-row to a 64-row update group, each
    arm writing exactly its plan; the same trigger with ``NOT INDEXED`` on
    the correlated lookup exceeds 12.0. Detects: an installation whose
    native hold grows with the table or the page size (the #1175 outage
    again, inside one statement)."""
    print("sqlite", sqlite3.sqlite_version)
    owner = world["owner"]
    w, generation, parameters, _fence = _install_world(world, provider)
    conn = w["conn"]
    import _cctally_read_model_apply as apply
    for table in apply.VERSIONED_TABLES:
        shape = owner._table_shape(conn, "main", table)
        stage, create, index = owner._staging_ddl(shape, table)
        conn.execute(create)
        conn.execute(index)
        payload = [c for c in shape.columns if c not in shape.pk]
        statements = owner._trigger_statements(
            {table: shape}, ((table, (tuple(payload[:2]),)),),
            fence_record=True)
        for statement in statements:
            if "accounting_feed_consumers" in statement.split("WHERE")[0]:
                continue
            if "read_model_generations SET" in statement:
                continue
            if statement.startswith("SELECT RAISE"):
                continue
            lines = _plan_lines(conn, _bound_standalone(statement))
            print(table, " ".join(statement.split())[:70], lines)
            target = "read_model_fences" if "read_model_fences" in (
                statement.split("SELECT")[0]) else table
            keys = (("generation", "provider", "kind", "fence_key", "lo_id")
                    if target == "read_model_fences" else shape.pk)
            assert not [l for l in lines
                        if l.startswith(f"SCAN {target}")], lines
            if statement.startswith(("DELETE", "UPDATE")):
                found = [l for l in lines if l.startswith(f"SEARCH {target} ")]
                assert found and all(f"{k}=?" in found[0] for k in keys), (
                    "the target is not reached by a full-key search", lines)
            if " AS s " in statement:
                found = [l for l in lines if l.startswith("SEARCH s ")]
                assert found and all(f"{k}=?" in found[0] for k in shape.pk), (
                    "the correlated stage lookup is not a full-key seek",
                    lines)
            if stage in statement:
                assert not [l for l in lines if l.startswith(f"SCAN {stage}")
                            ], lines

    table, template = _template_table(conn, provider, generation)
    shape = owner._table_shape(conn, "main", table)
    payload = sorted((c for c in shape.columns if c not in shape.pk),
                     key=lambda c: not isinstance(template[c], (int, float)))
    assert payload, "the page table has a payload column"
    changed = (payload[0],)
    value = template[changed[0]]
    new_value = (value + 1 if isinstance(value, (int, float))
                 else value + "x" if isinstance(value, str) else 1)
    stage = owner._staging_ddl(shape, table)[0]   # created above
    conn.execute(owner._view_ddl())
    cols = ", ".join(f'"{c}"' for c in shape.columns)
    marks = ", ".join("?" for _ in shape.columns)

    def image(gen):
        return tuple(gen if c == "generation" else template[c]
                     for c in shape.columns)

    def fill(start, count):
        conn.execute("BEGIN")
        conn.executemany(f'INSERT INTO "{table}" ({cols}) VALUES ({marks})',
                         [image(start + i) for i in range(count)])
        conn.execute("COMMIT")

    trigger = {"name": None}

    def use_trigger(plan_shape, hint=""):
        if trigger["name"] is not None:
            conn.execute(f'DROP TRIGGER temp."{trigger["name"]}"')
        name, ddl = owner._trigger_ddl({table: shape}, plan_shape,
                                       fence_record=True)
        if hint:
            ddl = ddl.replace(f'temp."{stage}" AS s ',
                              f'temp."{stage}" AS s NOT INDEXED ')
            assert "NOT INDEXED" in ddl
        conn.execute(ddl)
        trigger["name"] = name

    arm = itertools.count(1)

    def run(deletes, group, inserts, hint=""):
        """One installation: ``deletes`` and ``group`` rows pre-inserted
        then removed and changed, ``inserts`` new rows; returns its steps
        after checking that exactly the plan's rows changed."""
        k = next(arm) * 10_000
        fill(3_000_000 + k, deletes + group)
        def key(gen):
            return tuple(gen if c == "generation" else template[c]
                         for c in shape.pk)

        doomed = [key(3_000_000 + k + i) for i in range(deletes)]
        targets = [key(3_000_000 + k + deletes + i) for i in range(group)]
        fresh = [image(2_000_000 + k + i) for i in range(inserts)]
        ops = (owner._TableOps(
            table, deletes=tuple(doomed),
            updates=(((changed, tuple((new_value,) + t for t in targets)),)
                     if group else ()),
            inserts=tuple(fresh)),)
        use_trigger(((table, (changed,) if group else ()),), hint)
        owner._stage_plan(conn, {table: shape}, ops)
        before = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        steps = [0]

        def count():
            steps[0] += 1
            return 0

        conn.set_progress_handler(count, 1)
        try:
            conn.execute(owner._INSTALL_SQL, parameters(f"t5-{k}"))
        finally:
            conn.set_progress_handler(None, 0)
        assert not conn.in_transaction
        after = conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        assert after - before == inserts - deletes
        where = " AND ".join(f'"{c}" = ?' for c in shape.pk)
        for pk in doomed:
            assert conn.execute(f'SELECT 1 FROM "{table}" WHERE {where}',
                                pk).fetchone() is None
        for pk in targets:
            assert conn.execute(
                f'SELECT "{changed[0]}" FROM "{table}" WHERE {where}',
                pk).fetchone() == (new_value,)
        for row in fresh:
            pk = tuple(row[shape.columns.index(c)] for c in shape.pk)
            assert conn.execute(f'SELECT {cols} FROM "{table}" WHERE {where}',
                                pk).fetchone() == row
        return steps[0]

    fill(1_000_000, 2_000)
    small_group = run(0, 8, 0)
    large_group = run(0, 64, 0)
    small_table = run(4, 8, 8)
    fill(1_100_000, 30_000)
    large_table = run(4, 8, 8)
    control_small = run(0, 8, 0, hint="NOT INDEXED")
    control_large = run(0, 64, 0, hint="NOT INDEXED")
    print(f"{provider} {table}: table {small_table} -> {large_table} "
          f"({large_table / small_table:.2f}); group {small_group} -> "
          f"{large_group} ({large_group / small_group:.2f}); NOT INDEXED "
          f"{control_small} -> {control_large} "
          f"({control_large / control_small:.2f})")
    assert large_table / small_table < 2.0
    assert large_group / small_group <= 12.0
    assert control_large / control_small > 12.0, (
        "negative control: a stage scan per row must exceed the allowance")


class _FrozenVirtualClock(_VirtualClock):
    """``_VirtualClock`` whose ``perf_counter`` (the delivery gate's clock)
    never advances either."""

    def perf_counter(self):
        return 1000.0


def _boundary_estate(world, handoff, *, provider="claude", entries=6,
                     virtual=False, page=None):
    """A split-page estate driven on a ``_BoundaryConnection``, with the
    gate's clock frozen (owner and gate): ``virtual`` also puts the owner's
    ``monotonic`` on a virtual clock the test moves. Returns ``(oracle, w,
    owner, conn, clock, deadline)``, ``deadline()`` a fresh tick deadline on
    the owner's clock."""
    oracle, w = _oracle_world(world)
    owner, mp = w["owner"], world["mp"]
    _split_estate(oracle, w, entries=entries, provider=provider)
    clock = _FrozenVirtualClock() if virtual else _FrozenGateClock()
    mp.setattr(owner, "time", clock)
    mp.setattr(handoff, "time", _FrozenGateClock())
    conn = _boundary_owner(w)
    owner.register_applier(_hooked_applier(page=page))
    owner.arm_owner_phase(conn)

    def deadline():
        return clock.monotonic() + 3600

    return oracle, w, owner, conn, clock, deadline


def _run(owner, conn, provider, deadline):
    return owner.run_projector(conn, provider, budget=owner.TxBudget(),
                               tick_deadline=deadline())


def _run_to_end(owner, conn, provider, deadline):
    for _ in range(100):
        run = _run(owner, conn, provider, deadline)
        if run.state != "working":
            return run
    raise AssertionError("the projector never left 'working'")


def _hold_log(owner, mp):
    """Every ``_Tx._record_hold`` call, as ``(held_ms, committed)``."""
    log: list = []
    real = owner._Tx._record_hold

    def record(self, held, *, committed):
        log.append((held, committed))
        return real(self, held, committed=committed)

    mp.setattr(owner._Tx, "_record_hold", record)
    return log


def _building_at(path):
    reader = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        return reader.execute(
            "SELECT generation FROM read_model_generations WHERE state ="
            " 'building' ORDER BY generation DESC LIMIT 1").fetchone()[0]
    finally:
        reader.close()


def _durable(path, generation):
    reader = sqlite3.connect(path, isolation_level=None, timeout=10)
    try:
        return _page_state(reader, generation)
    finally:
        reader.close()


def _is_install(kind, sql):
    return kind == "execute" and str(sql).startswith(_INSTALL_PREFIX)


@pytest.mark.parametrize("mode", ["gated", "ungated", "deadline"])
def test_a_busy_page_yields_untouched_and_installs_once_on_resume(
        world, handoff, mode):
    """#1175 T2 (A3, A11; preservation coverage): a page whose one install
    statement meets a busy writer under the gate yields ``busy`` with its
    fence, its durable state and the failure count unchanged and one
    uncommitted hold recorded, then installs exactly once when the writer
    releases. Ungated, the connection's own ``busy_timeout`` still blocks
    and a timeout re-raises as ``contended``. A deadline reached during the
    preparation yields ``tick`` without counting a failure. Detects: a page
    lost or installed twice across a busy yield, a changed ungated
    acquisition, or a deadline yield counted as a preparation failure
    (which would let delay alone select the inline route)."""
    holder: dict = {}

    def page(_conn, _provider, _relation, _lo, _hi):
        if mode == "deadline" and "clock" in holder and "late" not in holder:
            holder["late"] = _durable(holder["path"],
                                      _building_at(holder["path"]))
            holder["clock"].advance_ms(3_700_000)

    oracle, w, owner, conn, clock, deadline = _boundary_estate(
        world, handoff, virtual=(mode == "deadline"), page=page)
    mp, path = world["mp"], w["path"]
    holder.update(path=path)
    holds = _hold_log(owner, mp)
    installs: list = []
    if mode == "ungated":
        mp.setattr(owner, "_delivery_gate", lambda: None)
        conn.execute("PRAGMA busy_timeout = 50")

    def before(c, kind, sql):
        if not _is_install(kind, sql):
            return
        installs.append(len(holds))
        if mode != "deadline" and "blocker" not in holder:
            generation = _building_at(path)
            holder.update(generation=generation, holds=len(holds),
                          state=_durable(path, generation))
            other = sqlite3.connect(path, isolation_level=None, timeout=0)
            other.execute("BEGIN IMMEDIATE")
            holder["blocker"] = other

    conn.before = before
    if mode == "deadline":
        holder["clock"] = clock
    try:
        run = _run(owner, conn, "claude", deadline)
        if mode == "deadline":
            assert "late" in holder, "non-vacuity: the deadline passed"
            assert run.state == "working", run
            assert not installs, "a page past its deadline was dispatched"
            assert _durable(path, _building_at(path)) == holder["late"]
        else:
            assert "blocker" in holder, "non-vacuity: a page met the writer"
            assert run.state == ("working" if mode == "gated"
                                 else "contended"), run
            assert _durable(path, holder["generation"]) == holder["state"], (
                "a refused page changed durable state")
            assert [c for _h, c in holds[holder["holds"]:]] == [False], (
                "the refused attempt's hold", holds[holder["holds"]:])
            if mode == "ungated":
                assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 50
                assert holds[holder["holds"]][0] >= 40.0, holds
    finally:
        if "blocker" in holder:
            holder["blocker"].execute("ROLLBACK")
            holder["blocker"].close()
    assert not owner._PAGE_PREPARE_FAILURES, owner._PAGE_PREPARE_FAILURES
    conn.before = None
    generation = _building_at(path)
    fences = len(_durable(path, generation)[1])
    run = _run(owner, conn, "claude", deadline)
    assert run.lost_fences == 0, run
    assert len(_durable(path, generation)[1]) > fences, (
        "the resumed page did not install")
    final = _run_to_end(owner, conn, "claude", deadline)
    assert final.state == "caught_up", final
    oracle.assert_oracle(w, "claude")


_T3_CASES = ["commit-60", "commit-10", "position-abort", "fence-abort",
             "busy-5", "busy-517", "failed-after-commit",
             "failed-before-execute", "rejected"]


@pytest.mark.parametrize("case", _T3_CASES)
def test_install_outcomes_count_holds_and_overruns_at_the_boundary(
        world, handoff, case):
    """#1175 T3 (A3, A11; replaces the FIX12 in-hold sleep): the install's
    hold is the call wall around its one ``execute``, recorded through
    ``_Tx._record_hold``, so D4's counters keep one meaning. A run ends on a
    busy yield, so the next run's first install uses the cached fence; the
    recording connection then moves the virtual clock during that call or
    injects an outcome: a 60 ms commit counts an overrun and a transaction,
    a 10 ms one neither; a position or fence abort (another connection
    moved the progress text or the lease token) records its 60 ms
    uncommitted hold and maps to a lost fence; codes 5 and 517 yield
    ``busy`` with a 60 ms uncommitted hold; code 10 after the commit is
    re-raised unchanged, keeps the cached fence and costs exactly one
    re-enrolment at the next fenced write, never a second installation;
    code 10 before the execute is re-raised and costs none; a plan whose
    insert breaks the primary key is re-raised and leaves the generation
    building and durable state unchanged. Detects: an over-budget hold the
    D4 counter misses, or a page counted, repeated or lost on an abnormal
    outcome."""
    oracle, w, owner, conn, clock, deadline = _boundary_estate(
        world, handoff, virtual=True, entries=8)
    mp, path = world["mp"], w["path"]
    holds = _hold_log(owner, mp)
    seen = {"installs": 0}
    enrolments: list = []
    real_enrol = owner.enrol

    def enrol(*args, **kwargs):
        enrolments.append(1)
        return real_enrol(*args, **kwargs)

    mp.setattr(owner, "enrol", enrol)
    injected = {}

    def error(code, message):
        exc = sqlite3.OperationalError(message)
        exc.sqlite_errorcode = code
        injected["exc"] = exc
        return exc

    def before(c, kind, sql):
        if not _is_install(kind, sql):
            return
        seen["installs"] += 1
        n = seen["installs"]
        if n == 2:
            raise error(5, "database is locked")   # ends the first run
        if n != 3:
            return
        generation = _building_at(path)
        seen.update(mark=len(holds), generation=generation,
                    state=_durable(path, generation))
        other = sqlite3.connect(path, isolation_level=None, timeout=10)
        try:
            if case == "position-abort":
                other.execute(
                    "UPDATE read_model_generations SET page_progress ="
                    " page_progress || ' ' WHERE generation = ?",
                    (generation,))
            elif case == "fence-abort":
                other.execute("UPDATE accounting_feed_consumers SET"
                              " lease_token = 'moved' WHERE provider ="
                              " 'claude'")
        finally:
            other.close()
        if case in ("commit-60", "position-abort", "fence-abort", "busy-5",
                    "busy-517"):
            clock.advance_ms(60)
        elif case == "commit-10":
            clock.advance_ms(10)
        if case == "busy-5":
            raise error(5, "database is locked")
        if case == "busy-517":
            raise error(517, "database is locked")
        if case == "failed-before-execute":
            raise error(10, "disk I/O error")

    def after(c, kind, sql):
        if (case == "failed-after-commit" and _is_install(kind, sql)
                and seen["installs"] == 3):
            clock.advance_ms(60)
            raise error(10, "disk I/O error")

    dup = {"armed": False, "done": False}
    real_plan = owner.PageRows.plan

    def plan(self):
        out = real_plan(self)
        if dup["armed"] and not dup["done"]:
            for i, op in enumerate(out.ops):
                if op.inserts:
                    ops = list(out.ops)
                    ops[i] = op._replace(inserts=op.inserts + op.inserts[:1])
                    dup["done"] = True
                    return out._replace(ops=tuple(ops))
        return out

    mp.setattr(owner.PageRows, "plan", plan)
    conn.before, conn.after = before, after
    first = _run(owner, conn, "claude", deadline)
    assert first.state == "working" and seen["installs"] == 2, (first, seen)
    dup["armed"] = case == "rejected"
    raised = None
    try:
        second = _run(owner, conn, "claude", deadline)
    except sqlite3.Error as exc:
        raised, second = exc, None
    assert "mark" in seen, "non-vacuity: the run's first install ran"
    record = holds[seen["mark"]]
    if case.startswith("commit"):
        ms = 60.0 if case == "commit-60" else 10.0
        assert record == (pytest.approx(ms), True), record
        assert second.transactions >= 1
        assert second.max_lock_hold_ms == pytest.approx(ms)
        assert second.overruns == (1 if ms > 50 else 0), second
    elif case in ("position-abort", "fence-abort"):
        assert record == (pytest.approx(60.0), False), record
        assert second.lost_fences >= 1 and second.overruns >= 1, second
    elif case.startswith("busy"):
        assert record == (pytest.approx(60.0), False), record
        assert second.state == "working" and second.overruns == 1, second
        assert _durable(path, seen["generation"]) == seen["state"]
    elif case == "failed-after-commit":
        assert raised is injected["exc"], raised
        assert record == (pytest.approx(60.0), False), record
        assert _durable(path, seen["generation"]) != seen["state"], (
            "the commit landed")
    elif case == "failed-before-execute":
        assert raised is injected["exc"], raised
        assert _durable(path, seen["generation"]) == seen["state"]
    else:
        assert dup["done"], "non-vacuity: a plan carried a duplicate insert"
        assert isinstance(raised, sqlite3.IntegrityError), raised
        assert owner._sqlite_code(raised) != 1811, raised
        assert record[1] is False
        assert _durable(path, seen["generation"]) == seen["state"]
        assert conn.execute(
            "SELECT state FROM read_model_generations WHERE generation = ?",
            (seen["generation"],)).fetchone() == ("building",)
    conn.before = conn.after = None
    dup["armed"] = False
    before_enrol = len(enrolments)
    third = _run(owner, conn, "claude", deadline)
    if case in ("failed-after-commit", "failed-before-execute"):
        expected = 1 if case == "failed-after-commit" else 0
        assert len(enrolments) - before_enrol == expected, (
            "re-enrolments", len(enrolments) - before_enrol)
        assert third.lost_fences == expected, third
    final = third if third.state != "working" else _run_to_end(
        owner, conn, "claude", deadline)
    assert final.state == "caught_up", final
    oracle.assert_oracle(w, "claude")


def _install_kit(world, provider="claude"):
    """Direct installations on a bootstrapped store (``_install_world``):
    ``request(kind=…)`` builds an ``_InstallRequest`` whose compare-and-sets
    pass and whose page plan inserts two new rows of the template table, as
    both ``ops`` and explicit-route statements; it returns the request and
    the rows."""
    import json
    w, generation, _parameters, fence = _install_world(world, provider)
    owner, conn = w["owner"], w["conn"]
    table, template = _template_table(conn, provider, generation)
    shape = owner._table_shape(conn, "main", table)
    serial = itertools.count(1)

    def request(kind="page", rows=2):
        k = next(serial)
        f = fence()
        text = conn.execute(
            "SELECT page_progress FROM read_model_generations"
            " WHERE generation = ?", (generation,)).fetchone()[0]
        images = tuple(
            tuple(5_000_000 + k * 100 + i if c == "generation"
                  else template[c] for c in shape.columns)
            for i in range(rows))
        plan = None
        if kind == "page":
            plan = owner._PagePlan(
                ((shape.insert_one, list(images)),), rows, 0,
                (owner._TableOps(table, (), (), images),))
        return owner._InstallRequest(
            kind=kind, generation_id=generation, old_progress=text,
            new_progress=json.dumps(dict(json.loads(text), marker=k)),
            fence_params=owner._fence_params(
                f, new_ack=f.acknowledged_seq,
                new_staged=f.staged_through_seq, new_page=f.page_seq + 1,
                moment=time.time()),
            fence_record=((provider, "page", f"t4-{k}", 1, 2, 3)
                          if kind == "page" else None),
            plan=plan), images

    def fresh():
        c = sqlite3.connect(w["path"], isolation_level=None, timeout=10,
                            factory=_BoundaryConnection)
        _OPEN.append(c)
        return c

    def install(c, req, *, gated=False):
        return owner._install(c, req, progress=owner.ProjectorProgress(
            provider), budget=owner.TxBudget(), tick=None, gated=gated)

    def landed(images):
        where = " AND ".join(f'"{c}" IS ?' for c in shape.columns)
        return all(conn.execute(f'SELECT 1 FROM "{table}" WHERE {where}',
                                image).fetchone() for image in images)

    def page_seq():
        return conn.execute(
            "SELECT page_seq FROM accounting_feed_consumers WHERE provider = ?"
            " AND name = ?", (provider, fence().name)).fetchone()[0]

    return {"w": w, "owner": owner, "conn": conn, "table": table,
            "shape": shape, "generation": generation, "request": request,
            "fresh": fresh, "install": install, "landed": landed,
            "page_seq": page_seq}


def _reserved(c):
    return {(row[0], row[1]) for row in c.execute(
        "SELECT type, name FROM temp.sqlite_master"
        " WHERE substr(name, 1, 13) = '_cctally_rmi_'")}


_PREREQUISITE_CASES = [
    "reuse", "count_changes", "temp_store_explicit",
    "temp_store_explicit_no_handle", "live_returning",
    "walk_unavailable_explicit", "walk_unavailable_counting",
    "release_check", "completion_guard_cleanup", "fence_input_shadow"]


@pytest.mark.parametrize("case", _PREREQUISITE_CASES)
def test_install_prerequisites_and_reuse(world, case):
    """#1175 T4 (A11): the installer checks its connection before every
    installation. First use creates the reserved TEMP objects and a second
    page reuses them with no DDL (the stored-form comparison); a dropped
    staging table or an altered trigger is recreated, and unrelated TEMP
    objects survive. ``count_changes = 1`` is repaired for the call and
    restored. Non-memory TEMP storage beside an unrelated TEMP object
    takes the explicit route (diagnostic, ``temp_store`` and the object
    untouched, the real ``main`` rows written). A live unfetched
    ``RETURNING`` write, which only the statement walk sees, refuses with
    nothing staged; without the walk, ``count_changes`` 0 takes the
    explicit route and ``count_changes`` 1 beside a live DML cursor
    refuses with nothing written. A connection left in a transaction by
    the call fails the release check, and a call that returned inside a
    transaction is refused even when its cleanup fails. The explicit
    route's one-line diagnostic still logs when the connection's handle
    cannot be read. A TEMP ``cache_meta`` (a fence input) refuses before
    any route is chosen. Detects: a page's writes landing beside a live
    writer or in a TEMP shadow, a user's TEMP object dropped, a reserved
    object reused while it differs, a connection setting left changed, an
    explicit page that fails (and so marks its generation failed) because
    its diagnostic could not read the handle, or a failed cleanup that
    keeps the connection in use."""
    kit = _install_kit(world)
    owner, mp = kit["owner"], world["mp"]
    request, fresh, install = kit["request"], kit["fresh"], kit["install"]
    landed, page_seq = kit["landed"], kit["page_seq"]
    diagnostics: list = []
    real_diag = owner._diagnostic
    mp.setattr(owner, "_diagnostic", lambda op, outcome, **kw: (
        diagnostics.append((op, outcome)), real_diag(op, outcome, **kw)))
    c = fresh()
    ddl: list = []

    def log(_c, kind, sql):
        if kind == "execute" and str(sql).lstrip().upper().startswith(
                ("CREATE", "DROP")):
            ddl.append(" ".join(str(sql).split()))

    if case == "reuse":
        req, images = request()
        c.before = log
        assert install(c, req).route == "statement"
        kinds = sorted(kind for kind, _name in _reserved(c))
        assert kinds == ["index", "table", "trigger", "view"], kinds
        assert len(ddl) == 4 and landed(images), ddl
        ddl.clear()
        req, images = request()
        assert install(c, req).route == "statement" and landed(images)
        assert ddl == [], ("a second page re-created its objects", ddl)
        c.before = None
        c.execute("CREATE TEMP TABLE user_note (x)")
        c.execute("CREATE TEMP TRIGGER user_note_t AFTER INSERT ON user_note"
                  " BEGIN SELECT 1; END")
        stage = owner._staging_ddl(kit["shape"], kit["table"])[0]
        c.execute(f'DROP TABLE temp."{stage}"')
        c.before = log
        req, images = request()
        assert install(c, req).route == "statement" and landed(images)
        assert any(s.startswith("CREATE TEMP TABLE") for s in ddl), ddl
        c.before = None
        trigger = next(n for k, n in _reserved(c) if k == "trigger")
        c.execute(f'DROP TRIGGER temp."{trigger}"')
        c.execute(f'CREATE TEMP TRIGGER "{trigger}" INSTEAD OF INSERT ON'
                  ' temp."_cctally_rmi_install" BEGIN SELECT 1; END')
        ddl.clear()
        c.before = log
        req, images = request()
        assert install(c, req).route == "statement" and landed(images), (
            "the altered trigger was used")
        assert any(s.startswith("DROP TRIGGER") for s in ddl), ddl
        assert {("table", "user_note"), ("trigger", "user_note_t")} <= {
            tuple(r) for r in c.execute(
                "SELECT type, name FROM temp.sqlite_master")}
    elif case == "count_changes":
        req, images = request()
        assert install(c, req).route == "statement"
        c.execute("PRAGMA count_changes = 1")
        req, images = request()
        assert install(c, req).route == "statement" and landed(images)
        assert c.execute("PRAGMA count_changes").fetchone()[0] == 1
        c.execute("PRAGMA count_changes = 0")
    elif case.startswith("temp_store_explicit"):
        if case.endswith("no_handle"):
            import _lib_wal_checkpoint

            def unreadable(_conn):
                raise ValueError("injected: the handle cannot be read")

            mp.setattr(_lib_wal_checkpoint, "_connection_handle", unreadable)
        c.execute("CREATE TEMP TABLE user_note (x)")
        before = c.execute("PRAGMA temp_store").fetchone()[0]
        assert before != 2, "precondition: TEMP storage is not memory"
        req, images = request()
        assert install(c, req).route == "explicit" and landed(images)
        assert ("read-model-page-install", "explicit") in diagnostics
        assert c.execute("PRAGMA temp_store").fetchone()[0] == before
        assert c.execute("SELECT name FROM temp.sqlite_master"
                         ).fetchall() == [("user_note",)]
        assert kit["conn"].execute(
            "SELECT hi_id, fence_seq FROM main.read_model_fences"
            " WHERE generation = ? AND fence_key = ?",
            (kit["generation"], req.fence_record[2])).fetchone() == (2, 3)
        assert kit["conn"].execute(
            "SELECT page_progress FROM read_model_generations"
            " WHERE generation = ?", (kit["generation"],)
        ).fetchone()[0] == req.new_progress
    elif case == "live_returning":
        cursor = c.execute("INSERT INTO cache_meta (key, value) VALUES"
                           " ('t4-live', 'x') RETURNING key")
        assert not c.in_transaction, "precondition: only the walk sees it"
        assert owner._live_write_statement(c) is True, (
            "the statement walk is available on this runner")
        seq = page_seq()
        req, images = request()
        with pytest.raises(owner._InstallerInvariant):
            install(c, req)
        assert _reserved(c) == set(), "the refused page staged"
        cursor.close()
        assert page_seq() == seq and not landed(images)
    elif case.startswith("walk_unavailable"):
        mp.setattr(owner, "_live_write_statement", lambda _c: None)
        req, images = request()
        if case == "walk_unavailable_explicit":
            assert install(c, req).route == "explicit" and landed(images)
        else:
            c.execute("PRAGMA count_changes = 1")
            cursor = c.execute("UPDATE cache_meta SET value = value"
                               " WHERE key = 'accounting_feed_armed'")
            seq = page_seq()
            with pytest.raises(owner._InstallerInvariant):
                install(c, req)
            cursor.close()
            c.execute("PRAGMA count_changes = 0")
            assert page_seq() == seq and not landed(images)
    elif case == "release_check":
        def opens(conn_, kind, sql):
            if _is_install(kind, sql):
                sqlite3.Connection.execute(conn_, "BEGIN")
                exc = sqlite3.OperationalError("injected")
                exc.sqlite_errorcode = 1
                raise exc

        c.before = opens
        req, _images = request()
        with pytest.raises(owner._InstallerInvariant):
            install(c, req)
        c.before = None
        c.rollback()
    elif case == "completion_guard_cleanup":
        def opens_first(conn_, kind, sql):
            if _is_install(kind, sql):
                sqlite3.Connection.execute(conn_, "BEGIN")

        def failing_rollback():
            raise sqlite3.OperationalError("injected cleanup failure")

        c.before = opens_first
        c.rollback = failing_rollback
        req, _images = request()
        with pytest.raises(owner._InstallerInvariant):
            install(c, req)
        c.before = None
        del c.rollback
        assert c.in_transaction, "precondition: the call returned inside one"
        c.rollback()
    else:
        c.execute("CREATE TEMP TABLE cache_meta (key TEXT PRIMARY KEY,"
                  " value TEXT)")
        seq = page_seq()
        req, images = request()
        with pytest.raises(owner._InstallerInvariant):
            install(c, req)
        assert ("read-model-page-install", "explicit") not in diagnostics, (
            "a route was chosen before the shadow was refused")
        assert page_seq() == seq and not landed(images)


@pytest.mark.parametrize("at", ["page", "replay"])
def test_install_prerequisites_refuse_a_temp_shadow(world, handoff, at):
    """#1175 T4 (A11): a schema-compatible TEMP ``read_model_fences`` on the
    owner connection, met at a page or at the replay switch, raises
    ``_InstallerInvariant``: nothing changes in ``main``, no generation is
    marked failed, the cached fence is dropped, and a fresh connection
    completes the bootstrap with the real ``main`` fence rows. Detects: a
    page's or the switch's writes landing in a TEMP shadow, or an installer
    fault marking a generation durably failed."""
    oracle, w, owner, conn, _clock, deadline = _boundary_estate(world,
                                                                handoff)
    mp, path = world["mp"], w["path"]
    real = owner._install
    seen: dict = {}

    def install(c, request, **kwargs):
        if request.kind == at and "state" not in seen:
            seen["generation"] = request.generation_id
            seen["state"] = _durable(path, request.generation_id)
            c.execute("CREATE TEMP TABLE read_model_fences AS"
                      " SELECT * FROM main.read_model_fences WHERE 0")
        return real(c, request, **kwargs)

    mp.setattr(owner, "_install", install)
    with pytest.raises(owner._InstallerInvariant):
        _run_to_end(owner, conn, "claude", deadline)
    assert "state" in seen, "non-vacuity: the shadow met an installation"
    assert _durable(path, seen["generation"]) == seen["state"]
    assert conn.execute("SELECT count(*) FROM temp.read_model_fences"
                        ).fetchone() == (0,)
    reader = sqlite3.connect(path, isolation_level=None, timeout=10)
    _OPEN.append(reader)
    state, text = reader.execute(
        "SELECT state, page_progress FROM read_model_generations"
        " WHERE generation = ?", (seen["generation"],)).fetchone()
    import json
    assert state == "building" and json.loads(text)["phase"] == "pages"
    assert reader.execute("SELECT count(*) FROM accounting_feed_consumers"
                          " WHERE failed_token IS NOT NULL").fetchone() == (0,)
    assert not owner._FENCES, "the cached fence was kept"
    w["conn"] = fresh = sqlite3.connect(path, isolation_level=None,
                                        timeout=10)
    _OPEN.append(fresh)
    final = _run_to_end(owner, fresh, "claude", deadline)
    assert final.state == "caught_up", final
    assert reader.execute(
        "SELECT count(*) FROM read_model_fences WHERE generation = ?"
        " AND kind = 'page'", (seen["generation"],)).fetchone()[0] >= 1
    oracle.assert_oracle(w, "claude")


@pytest.mark.parametrize("codex", ["bootstrapping", "active", "reopen_fails"])
def test_cache_sync_reopens_after_an_installer_invariant(world, codex):
    """#1175 T4 (A11): explicit ``cache-sync`` drains both providers on one
    connection. When the installer refuses that connection for the first
    provider (a TEMP shadow on it), the second provider runs on a fresh
    connection: its writes land in ``main`` and the refused connection is
    never used again. When that reopen fails, whatever it raises, the
    best-effort drain stops without raising. Detects: cache-sync writing
    through a connection the installer refused, or a failed reopen
    failing ``cache-sync`` after its sync succeeded."""
    import _cctally_cache
    oracle, w = _oracle_world(world)
    owner, mp, conn = w["owner"], world["mp"], w["conn"]
    _split_estate(oracle, w, entries=4)
    _split_estate(oracle, w, entries=4, provider="codex")
    owner.register_applier(_hooked_applier())
    owner.arm_owner_phase(conn)
    # Feed events after arming, so each provider's drain has a head.
    oracle.claude_entry(w, "/Users/u/.claude/projects/-p/a.jsonl", 40, 77)
    if codex in ("bootstrapping", "reopen_fails"):
        oracle.codex_entry(w, "root", "/r/c0.jsonl", "c0", 50, 99)
    if codex == "active":
        for _ in range(100):
            run = owner.run_projector(conn, "codex", budget=owner.TxBudget(),
                                      tick_deadline=time.monotonic() + 30)
            if run.state != "working":
                break
        assert run.state == "caught_up", run
        oracle.codex_entry(w, "root", "/r/c0.jsonl", "c0", 50, 99)
    used: list = []
    refused: list = []
    real_drain, real_install = owner.drain_through, owner._install

    def drain(c, provider, head):
        used.append((provider, c))
        return real_drain(c, provider, head)

    def install(c, request, **kwargs):
        if request.fence_params["provider"] == "claude" and not refused:
            refused.append(c)
            c.execute("CREATE TEMP TABLE read_model_fences AS"
                      " SELECT * FROM main.read_model_fences WHERE 0")
        return real_install(c, request, **kwargs)

    mp.setattr(owner, "drain_through", drain)
    mp.setattr(owner, "_install", install)
    opened: list = []
    if codex == "reopen_fails":
        real_open = _cctally_cache.open_cache_db

        def open_cache_db(*a, **k):
            opened.append(1)
            if len(opened) == 2:
                raise OSError("injected reopen failure")
            return real_open(*a, **k)

        mp.setattr(_cctally_cache, "open_cache_db", open_cache_db)
    _cctally_cache._cache_sync_drain_read_models("all")
    assert refused, "non-vacuity: the claude installation was refused"
    if codex == "reopen_fails":
        assert len(opened) == 2, "non-vacuity: the drain reopened"
        assert [p for p, _c in used] == ["claude"], used
        return
    assert [p for p, _c in used] == ["claude", "codex"], used
    assert used[1][1] is not refused[0], (
        "codex ran on the connection the installer refused")
    digest = owner.pricing_digest("codex")
    generation = owner.active_generation(conn, "codex", digest)
    if codex == "active":
        assert generation is not None
        assert generation.applied_seq == owner.feed_head(conn, "codex")
    else:
        assert conn.execute(
            "SELECT count(*) FROM read_model_fences f JOIN"
            " read_model_generations g USING (generation)"
            " WHERE g.provider = 'codex' AND f.kind = 'page'"
        ).fetchone()[0] >= 1, "codex's pages did not land in main"


@pytest.mark.parametrize("failing", ["busy_timeout", "end_install"])
def test_an_installation_that_cannot_restore_its_connection_is_discarded(
        world, handoff, failing):
    """#1175 T4 (A11): a restoration that fails after the install committed
    (restoring ``busy_timeout``, or reopening admission) raises
    ``_InstallerInvariant``: the connection's state can no longer be
    trusted, so the cached fence is dropped, while the committed page stays
    committed and a fresh connection continues from the durable progress to
    the cold truth. Every release step is still attempted (§5.4): a failed
    reopening still restores collection and the connection's settings.
    Detects: a tick connection reused with ``busy_timeout = 0``, a
    committed page lost or repeated after a failed restoration, or
    automatic collection left disabled for the process."""
    import gc
    oracle, w, owner, conn, _clock, deadline = _boundary_estate(world,
                                                                handoff)
    path = w["path"]
    seen: dict = {"installs": 0}
    gc.enable()
    if failing == "end_install":
        gate = handoff.DELIVERY_GATE
        real_end = gate.end_install

        def end_install():
            parked = real_end()
            if seen["installs"] == 1 and "failed" not in seen:
                seen["failed"] = True
                raise RuntimeError("injected reopening failure")
            return parked

        world["mp"].setattr(gate, "end_install", end_install)

    def before(c, kind, sql):
        if _is_install(kind, sql):
            seen["installs"] += 1
            seen["generation"] = _building_at(path)
        elif (failing == "busy_timeout" and kind == "execute"
              and seen["installs"] == 1 and "failed" not in seen
              and str(sql).startswith("PRAGMA busy_timeout = ")
              and str(sql) != "PRAGMA busy_timeout = 0"):
            seen["failed"] = True
            raise sqlite3.OperationalError("injected restoration failure")

    conn.before = before
    with pytest.raises(owner._InstallerInvariant):
        _run(owner, conn, "claude", deadline)
    assert seen.get("failed"), "non-vacuity: the restoration failed"
    assert gc.isenabled(), "a failed release left collection disabled"
    if failing == "end_install":
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] != 0, (
            "a failed reopening skipped the busy_timeout restoration")
    assert not owner._FENCES, "the cached fence was kept"
    assert len(_durable(path, seen["generation"])[1]) >= 1, (
        "the committed page was lost")
    w["conn"] = fresh = sqlite3.connect(path, isolation_level=None,
                                        timeout=10)
    _OPEN.append(fresh)
    final = _run_to_end(owner, fresh, "claude", deadline)
    assert final.state == "caught_up", final
    oracle.assert_oracle(w, "claude")


def test_an_installation_window_is_released_only_by_its_owner(world,
                                                              handoff):
    """#1175 §7.2 (A9): while a first attempt owns the install window and
    the GC suppression, a second attempt whose ``begin_install`` is refused,
    and a second attempt that fails before admission, must neither end the
    first attempt's window nor restore collection; only the owner's release
    does. Detects: an attempt that releases what it never acquired, which
    reopens admission or re-enables collection inside another attempt's
    installation."""
    import gc
    kit = _install_kit(world)
    owner, lib = kit["owner"], handoff
    gate = lib.DELIVERY_GATE
    world["mp"].setattr(owner, "time", _FrozenGateClock())
    world["mp"].setattr(lib, "time", _FrozenGateClock())
    gc.enable()
    first = owner._Admission(lib, None)
    first.enter()
    assert gate.closed and not gc.isenabled(), "precondition: owned"
    second = owner._Admission(lib, None)
    with pytest.raises(owner._PageYielded):
        second.enter()
    second.release()
    assert gate.closed and not gc.isenabled(), (
        "a refused attempt released the owner's window or collection")
    c = kit["fresh"]()
    c.execute("CREATE TEMP TABLE read_model_fences (x)")
    req, _images = kit["request"]()
    with pytest.raises(owner._InstallerInvariant):
        kit["install"](c, req, gated=True)
    assert gate.closed and not gc.isenabled(), (
        "an attempt failing before admission released the owner's window")
    first.release()
    assert not gate.closed and gc.isenabled()


@pytest.mark.parametrize("initially", ["enabled", "disabled"])
def test_the_explicit_route_installs_pages_under_the_gate(world, handoff,
                                                          initially):
    """#1175 §7.2 (A9): on a connection whose TEMP storage is not memory and
    already holds an unrelated TEMP object, every page takes the explicit
    route, today's ``_HandoffTx`` transaction under the delivery gate: the
    bootstrap reaches the cold truth with the real ``main`` fence rows, the
    explicit-route diagnostic appears once for the connection, admission is
    reopened and the prior collection state restored, and the unrelated
    object survives. Detects: the degraded route installing outside the
    handoff, leaving admission closed or collection changed, or dropping a
    user's TEMP object."""
    import gc
    oracle, w, owner, conn, _clock, deadline = _boundary_estate(world,
                                                                handoff)
    mp = world["mp"]
    conn.execute("CREATE TEMP TABLE user_note (x)")
    assert conn.execute("PRAGMA temp_store").fetchone()[0] != 2, (
        "precondition: TEMP storage is not memory")
    explicit: list = []
    real_diagnostic = owner._diagnostic

    def diagnostic(op, outcome, **kwargs):
        if op == "read-model-page-install":
            explicit.append(outcome)
        return real_diagnostic(op, outcome, **kwargs)

    mp.setattr(owner, "_diagnostic", diagnostic)
    routes: list = []
    real_install = owner._install

    def install(c, request, **kwargs):
        result = real_install(c, request, **kwargs)
        routes.append((request.kind, result.route))
        return result

    mp.setattr(owner, "_install", install)
    (gc.enable if initially == "enabled" else gc.disable)()
    final = _run_to_end(owner, conn, "claude", deadline)
    assert final.state == "caught_up", final
    pages = [route for kind, route in routes if kind == "page"]
    assert len(pages) >= 2 and set(pages) == {"explicit"}, routes
    assert explicit == ["explicit"], explicit
    assert not handoff.DELIVERY_GATE.closed
    assert gc.isenabled() is (initially == "enabled")
    assert conn.execute("SELECT name FROM temp.sqlite_master"
                        ).fetchall() == [("user_note",)]
    oracle.assert_oracle(w, "claude")


# ── #1181: enrolment as one bounded statement ──────────────────────────────

_ENROL_INSERT = 'INSERT INTO temp."_cctally_rme_'
_ENROL_NOW = 1_800_000_000.0
_ENROL_HOLDER = "4242:enrol-test"
_ENROL_TOKEN = "e1181" * 6 + "ee"
_ENROL_TABLES = ("accounting_feed_consumers", "read_model_generations",
                 "read_model_fences")
_ENROL_TAIL = 1 << 62
_ENROL_CLAUDE_PATH = "/Users/u/.claude/projects/-p/a.jsonl"


class _EnrolRelations:
    """An applier stand-in that names only the shipped bootstrap
    relations (enrolment reads nothing else from the applier)."""

    def bootstrap_relations(self, provider):
        import _cctally_read_model_apply as apply
        return apply.BOOTSTRAP_RELATIONS[provider]


def _enrol_world(world, provider="claude"):
    """An armed, ready ``provider`` with base rows, and rows written after
    arming so the head is past the floor. Returns ``(oracle, w, owner,
    conn, ctx)``; ``ctx`` holds the consumer name, digest, incarnation and
    the feed's epoch, head and floor."""
    oracle, w = _oracle_world(world)
    owner, conn = w["owner"], w["conn"]
    if provider == "codex":
        owner.register_applier(_EnrolRelations())
        _codex_boundary_estate(oracle, w)
    else:
        oracle.claude_file(w, _ENROL_CLAUDE_PATH, session="s-a",
                           project="/p")
        for minute in range(3):
            oracle.claude_entry(w, _ENROL_CLAUDE_PATH, minute, 10 + minute)
    owner.arm_owner_phase(conn)
    if provider == "codex":
        oracle.codex_entry(w, "root", "/r/c0.jsonl", "c0", 99, 7)
    else:
        oracle.claude_entry(w, _ENROL_CLAUDE_PATH, 99, 7)
    conn.execute("UPDATE accounting_provider_state SET state = 'ready'"
                 " WHERE provider = ?", (provider,))
    return oracle, w, owner, conn, _enrol_ctx(owner, conn, provider)


def _enrol_ctx(owner, conn, provider):
    digest = owner.pricing_digest(provider)
    epoch, head, floor = _feed_state(conn, provider)
    return {"provider": provider, "digest": digest,
            "name": owner.consumer_name(provider, digest),
            "inc": owner.store_incarnation(conn), "epoch": epoch,
            "head": head, "floor": floor}


def _put_consumer(owner, conn, ctx, **columns):
    row = {"name": ctx["name"], "provider": ctx["provider"],
           "format": owner.PROJECTION_FORMAT,
           "kernel_version": owner.KERNEL_VERSION,
           "store_incarnation": ctx["inc"], "feed_epoch": ctx["epoch"],
           "acknowledged_seq": ctx["floor"],
           "staged_through_seq": ctx["floor"], "page_seq": 0,
           "lease_owner": "1:expired", "lease_token": "old-token",
           "lease_until": "2000-01-01T00:00:00.000000Z", "state": "live"}
    row.update(columns)
    conn.execute(
        f"INSERT OR REPLACE INTO accounting_feed_consumers ({', '.join(row)})"
        f" VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))


def _put_generation(owner, conn, ctx, state, epoch, *, target=0,
                    parent=None):
    return owner._insert_generation(
        conn, ctx["provider"], ctx["digest"], state=state, epoch=epoch,
        target_seq=target, progress={"phase": "pages"}, parent=parent,
        now=_ENROL_NOW - 3600)


def _drop_generations(conn, provider):
    conn.execute("DELETE FROM read_model_fences WHERE provider = ?",
                 (provider,))
    conn.execute("DELETE FROM read_model_generations WHERE provider = ?",
                 (provider,))


def _enrol_images(path):
    """``{table: {primary key: row dict}}`` for the three tables enrolment
    writes, read in one snapshot on a fresh connection; a generation's
    ``store_identity`` equal to this store's path reads ``<self>``."""
    reader = sqlite3.connect(path, isolation_level=None, timeout=10)
    keys = {"accounting_feed_consumers": ("name",),
            "read_model_generations": ("generation",),
            "read_model_fences": ("generation", "provider", "kind",
                                  "fence_key", "lo_id")}
    try:
        reader.execute("BEGIN")
        out = {}
        for table in _ENROL_TABLES:
            cursor = reader.execute(f"SELECT * FROM {table}")
            columns = [d[0] for d in cursor.description]
            rows = {}
            for values in cursor:
                row = dict(zip(columns, values))
                if row.get("store_identity") == path:
                    row["store_identity"] = "<self>"
                rows[tuple(row[k] for k in keys[table])] = row
            out[table] = rows
        reader.execute("COMMIT")
        return out
    finally:
        reader.close()


def _upper(conn, relation):
    return conn.execute(
        f'SELECT COALESCE(MAX(rowid), 0) FROM "{relation}"').fetchone()[0]


def _progress_text(head, uppers):
    import json
    return json.dumps({"phase": "pages", "start_seq": head,
                       "relations": {r: {"upper": u, "next": 1}
                                     for r, u in uppers},
                       "scopes": [], "versioned": None})


def _expected_replacement(owner, db, images, ctx, *, page, shadow, insert,
                          parent, uppers, head=None):
    """The images after a replacement written by hand from §4.1's rules:
    the consumer at ``ack = staged = head`` with the failure cleared and
    its stored provider kept, every K5 builder retired, ``shadow`` reused
    (or inserted) as the building generation, and one tail fence per
    relation above its upper key."""
    import copy
    head = ctx["head"] if head is None else head
    stamp = owner._iso(_ENROL_NOW)
    out = copy.deepcopy(images)
    consumers = out["accounting_feed_consumers"]
    row = dict(consumers.get((ctx["name"],), {
        "name": ctx["name"], "provider": ctx["provider"]}))
    row.update(format=owner.PROJECTION_FORMAT,
               kernel_version=owner.KERNEL_VERSION,
               store_incarnation=ctx["inc"], feed_epoch=ctx["epoch"],
               acknowledged_seq=head, staged_through_seq=head,
               page_seq=page, lease_owner=_ENROL_HOLDER,
               lease_token=_ENROL_TOKEN,
               lease_until=owner._iso(_ENROL_NOW + owner.LEASE_SECONDS),
               state="live", failed_token=None, failed_seq=None,
               failed_reason=None)
    consumers[(ctx["name"],)] = row
    generations = out["read_model_generations"]
    for g in generations.values():
        if (g["store_incarnation"] == ctx["inc"]
                and g["projection_format"] == owner.PROJECTION_FORMAT
                and g["kernel_version"] == owner.KERNEL_VERSION
                and g["provider"] == ctx["provider"]
                and g["pricing_digest"] == ctx["digest"]
                and g["state"] == "building"):
            g.update(state="failed", updated_at=stamp)
    progress = _progress_text(head, uppers)
    if insert:
        generations[(shadow,)] = {
            "generation": shadow, "provider": ctx["provider"],
            "projection_format": owner.PROJECTION_FORMAT,
            "feed_format": db.ACCOUNTING_FEED_FORMAT,
            "kernel_version": owner.KERNEL_VERSION,
            "pricing_digest": ctx["digest"],
            "speed_policy_version": owner.SPEED_POLICY_VERSION,
            "store_identity": "<self>", "store_incarnation": ctx["inc"],
            "feed_epoch": ctx["epoch"],
            "producer_version": owner.PRODUCER_VERSION,
            "parent_generation": parent, "target_seq": head,
            "applied_seq": 0, "state": "building",
            "page_progress": progress, "created_at": stamp,
            "updated_at": stamp}
    else:
        generations[(shadow,)].update(
            state="building", feed_epoch=ctx["epoch"], target_seq=head,
            applied_seq=0, page_progress=progress, parent_generation=parent,
            updated_at=stamp)
    fences = out["read_model_fences"]
    for relation, upper in uppers:
        key = (shadow, ctx["provider"], "page", relation, upper + 1)
        fences[key] = {"generation": shadow, "provider": ctx["provider"],
                       "kind": "page", "fence_key": relation,
                       "lo_id": upper + 1, "hi_id": _ENROL_TAIL,
                       "fence_seq": head}
    return out


def _fixed_token(mp, owner):
    import types
    mp.setattr(owner.uuid, "uuid4",
               lambda: types.SimpleNamespace(hex=_ENROL_TOKEN))


def _enrol_owner(path, log=None):
    """The owner connection for an enrolment test (``_BoundaryConnection``,
    autocommit, no callbacks); ``log`` collects every ``(kind, sql)``."""
    c = sqlite3.connect(path, isolation_level=None, timeout=10,
                        factory=_BoundaryConnection)
    _OPEN.append(c)
    if log is not None:
        c.before = lambda _c, kind, sql: log.append((kind, str(sql)))
    return c


def _observed_route(log):
    statements = [sql for kind, sql in log if kind == "execute"]
    began = any(sql.lstrip().upper().startswith("BEGIN")
                for sql in statements)
    inserted = sum(sql.startswith(_ENROL_INSERT) for sql in statements)
    if inserted and not began:
        return "statement"
    if began and not inserted:
        return "explicit"
    return ("mixed", began, inserted)


def _t1_case(owner, db, conn, ctx, case):
    """Arrange ``case`` on the base store; returns ``expect(images)``, the
    images and fence the enrolment must produce from ``images``."""
    provider = ctx["provider"]
    until = owner._iso(_ENROL_NOW + owner.LEASE_SECONDS)
    relations = _EnrolRelations().bootstrap_relations(provider) if (
        provider == "codex") else ("session_entries",)

    def fence(ack, staged, page):
        return owner.ConsumerFence(
            ctx["name"], provider, ctx["digest"], _ENROL_TOKEN,
            _ENROL_HOLDER, owner.PROJECTION_FORMAT, owner.KERNEL_VERSION,
            ctx["inc"], ctx["epoch"], ack, staged, page, until)

    def uppers():
        return [(r, _upper(conn, r)) for r in relations]

    if case == "fresh":
        pending = conn.execute(
            "SELECT generation FROM read_model_generations WHERE provider = ?"
            " AND state = 'bootstrap_pending'", (provider,)).fetchall()
        assert len(pending) == 1, "precondition: arming scheduled one"
        shadow, ups = pending[0][0], uppers()
        return lambda images: (_expected_replacement(
            owner, db, images, ctx, page=0, shadow=shadow, insert=False,
            parent=None, uppers=ups), fence(ctx["head"], ctx["head"], 0))
    if case == "resume":
        _drop_generations(conn, provider)
        _put_generation(owner, conn, ctx, "building", ctx["epoch"],
                        target=ctx["head"])
        ack, staged, page = ctx["floor"], ctx["floor"] + 3, 11
        assert len({ack, staged, page}) == 3
        _put_consumer(owner, conn, ctx, acknowledged_seq=ack,
                      staged_through_seq=staged, page_seq=page)

        def expect(images):
            import copy
            out = copy.deepcopy(images)
            out["accounting_feed_consumers"][(ctx["name"],)].update(
                lease_owner=_ENROL_HOLDER, lease_token=_ENROL_TOKEN,
                lease_until=until)
            return out, fence(ack, staged, page)

        return expect
    if case == "replace_codex_pending_reuse":
        _drop_generations(conn, provider)
        conn.execute("DELETE FROM accounting_feed_consumers")
        _put_generation(owner, conn, ctx, "building", "stale-epoch",
                        target=1)
        parent = _put_generation(owner, conn, ctx, "active", "prior-epoch",
                                 target=1)
        _put_generation(owner, conn, ctx, "bootstrap_pending", "older")
        shadow = _put_generation(owner, conn, ctx, "bootstrap_pending", "")
        ups = uppers()
        conn.executemany(
            "INSERT INTO read_model_fences (generation, provider, kind,"
            " fence_key, lo_id, hi_id, fence_seq) VALUES (?, ?, ?, ?, ?, ?,"
            " ?)", [(shadow, provider, "page", ups[0][0], ups[0][1] + 1, 5,
                     1),
                    (shadow, provider, "page", ups[1][0], 1, 2, 1),
                    (parent, provider, "scope", "x", 1, 2, 3)])
        _put_consumer(owner, conn, ctx, feed_epoch="prior-epoch",
                      page_seq=4, failed_token="an-old-token",
                      failed_seq=9, failed_reason="old failure")
        return lambda images: (_expected_replacement(
            owner, db, images, ctx, page=5, shadow=shadow, insert=False,
            parent=parent, uppers=ups), fence(ctx["head"], ctx["head"], 5))
    if case == "replace_insert":
        _drop_generations(conn, provider)
        parent = _put_generation(owner, conn, ctx, "active", ctx["epoch"],
                                 target=1)
        conn.execute("UPDATE accounting_feed_state SET floor_seq = head_seq"
                     " WHERE provider = ?", (provider,))
        ctx.update(_enrol_ctx(owner, conn, provider))
        _put_consumer(owner, conn, ctx, acknowledged_seq=ctx["floor"] - 1,
                      page_seq=2)
        shadow = conn.execute(
            "SELECT seq FROM sqlite_sequence"
            " WHERE name = 'read_model_generations'").fetchone()[0] + 1
        ups = uppers()
        return lambda images: (_expected_replacement(
            owner, db, images, ctx, page=3, shadow=shadow, insert=True,
            parent=parent, uppers=ups), fence(ctx["head"], ctx["head"], 3))
    assert case == "replace_keeps_provider"
    pending = conn.execute(
        "SELECT generation FROM read_model_generations WHERE provider = ?"
        " AND state = 'bootstrap_pending'", (provider,)).fetchone()[0]
    _put_consumer(owner, conn, ctx, provider="codex",
                  state="rebuild_required", page_seq=6)
    ups = uppers()
    return lambda images: (_expected_replacement(
        owner, db, images, ctx, page=7, shadow=pending, insert=False,
        parent=None, uppers=ups), fence(ctx["head"], ctx["head"], 7))


@pytest.mark.parametrize("case", [
    "fresh", "resume", "replace_codex_pending_reuse", "replace_insert",
    "replace_keeps_provider"])
def test_enrol_routes_write_identical_durable_state(world, case):
    """#1181 T1 (A2): on two copies of one store, with the same holder,
    clock and token, the statement route and the explicit route (today's
    transaction) write byte-identical consumer, generation (``page_progress``
    included) and fence rows and return the same fence, and both equal
    the rows written by hand from §4.1's rules. Each leg's route is the one
    its ``execute`` calls show. Detects: a statement-route enrolment whose
    durable state differs from today's (a wrong head, upper key, progress
    text, parent, pending reuse or fence; a rewritten provider; a failure
    left uncleared), which would corrupt a projector's resume or
    bootstrap."""
    import _cctally_db as db
    provider = "codex" if case == "replace_codex_pending_reuse" else (
        "claude")
    _oracle, w, owner, conn, ctx = _enrol_world(world, provider)
    mp = world["mp"]
    expect = _t1_case(owner, db, conn, ctx, case)
    assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    _fixed_token(mp, owner)
    results = {}
    for route in ("statement", "explicit"):
        path = _clone(world, f"t1-{route}")
        before = _enrol_images(path)
        log: list = []
        c = _enrol_owner(path, log)
        if route == "explicit":
            mp.setattr(owner, "_enrol_route",
                       lambda _c, _relations: ("explicit", "forced"))
        f = owner.enrol(c, provider, ctx["digest"], holder=_ENROL_HOLDER,
                        now=_ENROL_NOW)
        assert _observed_route(log) == route, (route, log)
        images = _enrol_images(path)
        expected_images, expected_fence = expect(before)
        assert f == expected_fence, (route, f)
        for table in _ENROL_TABLES:
            assert images[table] == expected_images[table], (route, table)
        results[route] = (images, f)
    assert results["statement"] == results["explicit"]


def _race_world(world, base):
    """A Claude store whose next enrolment resumes (``base="resume"``: a
    valid consumer with a K6 building target, its ack below the head) or
    replaces (``"replace"``: the same consumer with no generation;
    ``"absent"``: no consumer row and no generation)."""
    _oracle, w, owner, conn, ctx = _enrol_world(world, "claude")
    _drop_generations(conn, "claude")
    if base == "resume":
        ctx["target"] = _put_generation(owner, conn, ctx, "building",
                                        ctx["epoch"], target=ctx["head"])
    if base == "absent":
        conn.execute("DELETE FROM accounting_feed_consumers WHERE name = ?",
                     (ctx["name"],))
    else:
        _put_consumer(owner, conn, ctx, acknowledged_seq=ctx["floor"],
                      staged_through_seq=ctx["floor"] + 1, page_seq=3)
    assert ctx["head"] > ctx["floor"], "precondition: the feed moved"
    return w, owner, conn, ctx


_RACE_CASES = {
    # case: (base, expected outcome, dispatches)
    "late_foreign_lease": ("resume", "raced", 1),
    "null_owner_lease": ("resume", "raced", 1),
    "readiness_rebuilding": ("resume", "rebuilding", 1),
    "epoch_changed": ("resume", "replace", 2),
    "incarnation_changed": ("resume", "replace", 2),
    "floor_raised": ("resume", "replace", 2),
    "failure_token": ("resume", "failed", 1),
    "target_disappearing": ("resume", "replace", 2),
    "feed_row_removed": ("resume", TypeError, 1),
    "target_appearing": ("replace", "resume", 2),
    "feed_append_resume": ("resume", "resume", 1),
    "feed_append_replace": ("replace", "replace", 1),
    "relation_rows_appended": ("replace", "replace", 1),
    "non_integer_head": ("replace", ValueError, 1),
    "takeover_after_commit": ("replace", "raced", 1),
    "stale_every_attempt": ("resume", "raced", 3),
}
#: #1181 review (P3): one case per guarded input that no case above changes
#: alone (§5.4's stale guard); each changes only that input, and its first
#: dispatch must abort ``:stale``.
_GUARD_CASES = {
    "armed_flag_cleared": ("resume", "disarmed", 1),
    "rebuild_token_alone": ("resume", "resume", 2),
    "consumer_format": ("resume", "replace", 2),
    "consumer_kernel_version": ("resume", "replace", 2),
    "consumer_state": ("resume", "replace", 2),
    "consumer_staged_resume": ("resume", "resume", 2),
    "consumer_page_seq": ("replace", "replace", 2),
    "consumer_store_incarnation": ("resume", "replace", 2),
    "consumer_row_deleted": ("resume", "replace", 2),
    "consumer_row_created": ("absent", "replace", 2),
}
_RACE_CASES.update(_GUARD_CASES)


@pytest.mark.parametrize("case", list(_RACE_CASES))
def test_enrol_race_at_the_dispatch_boundary(world, case):
    """#1181 T2 (A2): a second connection commits one change between the
    snapshot and the dispatch (after it, for the takeover). A guarded
    input that changed aborts the statement and the retry decides again on
    a fresh snapshot, in today's order: a late live lease (owned or NULL)
    is ``raced``, readiness ``rebuilding``, a failure token ``failed``; an
    epoch, incarnation or floor change or a vanished target replaces; a new
    target resumes; a removed feed row fails as today's unpack. Write-time
    values are never compared: a feed append or new relation rows commit
    first time, the replacement at the new head and above the new upper
    keys. A non-integer head raises ``ValueError`` with nothing written; a
    takeover before the read-back is ``raced`` with the commit counted;
    stale on every attempt is ``raced`` after exactly three dispatches.
    The per-input cases (#1181 review) change exactly one guarded input
    (the armed flag; the rebuild token alone; the consumer's ``format``,
    ``kernel_version``, ``state``, ``staged_through_seq`` on a resume,
    ``page_seq`` and ``store_incarnation``; the consumer row deleted or
    created): the first dispatch aborts ``:stale`` and the retry ends in
    today's outcome for the changed input. Detects: a write between
    snapshot and dispatch producing a decision today's code would not make,
    a lost lease or fence, a decode failure moving past a write, or one
    guard column dropped from the trigger (the stale write would then
    commit a resume or replacement decided on the old value)."""
    base, outcome, dispatches = _RACE_CASES[case]
    w, owner, conn, ctx = _race_world(world, base)
    mp, path, db = world["mp"], w["path"], world["db"]
    other = sqlite3.connect(path, isolation_level=None, timeout=10)
    _OPEN.append(other)
    seen = {"calls": 0}
    real = owner._enrol_dispatch
    future = owner._iso(_ENROL_NOW + 3600)

    def inject(n):
        o, name = other, ctx["name"]
        if case == "late_foreign_lease":
            o.execute("UPDATE accounting_feed_consumers SET lease_owner = ?,"
                      " lease_token = 'foreign', lease_until = ?"
                      " WHERE name = ?", (_live_other_holder(db), future,
                                          name))
        elif case == "null_owner_lease":
            o.execute("UPDATE accounting_feed_consumers SET lease_owner ="
                      " NULL, lease_token = 'foreign', lease_until = ?"
                      " WHERE name = ?", (future, name))
        elif case == "readiness_rebuilding":
            o.execute("UPDATE accounting_provider_state SET state ="
                      " 'rebuilding' WHERE provider = 'claude'")
        elif case == "epoch_changed":
            o.execute("UPDATE accounting_feed_state SET feed_epoch ="
                      " 'epoch-1181' WHERE provider = 'claude'")
        elif case == "incarnation_changed":
            o.execute("UPDATE cache_meta SET value = 'inc-1181'"
                      " WHERE key = 'cache_incarnation_id'")
        elif case == "floor_raised":
            o.execute("UPDATE accounting_feed_state SET floor_seq = ?"
                      " WHERE provider = 'claude'", (ctx["floor"] + 1,))
        elif case == "failure_token":
            o.execute("UPDATE accounting_feed_consumers SET failed_token ="
                      " (SELECT rebuild_token FROM accounting_provider_state"
                      " WHERE provider = 'claude') WHERE name = ?", (name,))
        elif case == "target_disappearing":
            o.execute("UPDATE read_model_generations SET state = 'failed'"
                      " WHERE generation = ?", (ctx["target"],))
        elif case == "feed_row_removed":
            o.execute("DELETE FROM accounting_feed_state"
                      " WHERE provider = 'claude'")
        elif case == "target_appearing":
            ctx["target"] = _put_generation(owner, o, ctx, "building",
                                            ctx["epoch"], target=ctx["head"])
        elif case in ("feed_append_resume", "feed_append_replace"):
            o.execute("UPDATE accounting_feed_state SET head_seq ="
                      " head_seq + 5 WHERE provider = 'claude'")
        elif case == "relation_rows_appended":
            import test_read_model_oracle as oracle
            oracle.claude_entry({"conn": o, "model": w["model"]},
                                _ENROL_CLAUDE_PATH, 98, 3)
        elif case == "non_integer_head":
            o.execute("UPDATE accounting_feed_state SET head_seq = 'x'"
                      " WHERE provider = 'claude'")
        elif case == "stale_every_attempt":
            o.execute("UPDATE accounting_feed_consumers SET lease_until = ?"
                      " WHERE name = ?",
                      (f"2000-02-0{n}T00:00:00.000000Z", name))
        elif case == "armed_flag_cleared":
            o.execute("DELETE FROM cache_meta WHERE key = ?",
                      (db.ACCOUNTING_FEED_ARMED_KEY,))
        elif case == "rebuild_token_alone":
            o.execute("UPDATE accounting_provider_state SET rebuild_token ="
                      " 'token-1181' WHERE provider = 'claude'")
        elif case in ("consumer_format", "consumer_kernel_version"):
            column = case[len("consumer_"):]
            o.execute(f"UPDATE accounting_feed_consumers SET {column} ="
                      f" {column} + 1 WHERE name = ?", (name,))
        elif case == "consumer_state":
            o.execute("UPDATE accounting_feed_consumers SET state ="
                      " 'rebuild_required' WHERE name = ?", (name,))
        elif case == "consumer_staged_resume":
            o.execute("UPDATE accounting_feed_consumers SET"
                      " staged_through_seq = staged_through_seq + 1"
                      " WHERE name = ?", (name,))
        elif case == "consumer_page_seq":
            o.execute("UPDATE accounting_feed_consumers SET page_seq = 8"
                      " WHERE name = ?", (name,))
        elif case == "consumer_store_incarnation":
            o.execute("UPDATE accounting_feed_consumers SET"
                      " store_incarnation = 'inc-elsewhere' WHERE name = ?",
                      (name,))
        elif case == "consumer_row_deleted":
            o.execute("DELETE FROM accounting_feed_consumers WHERE name = ?",
                      (name,))
        elif case == "consumer_row_created":
            _put_consumer(owner, o, ctx, acknowledged_seq=ctx["floor"],
                          staged_through_seq=ctx["floor"] + 1, page_seq=3)

    def dispatch(c, sql, params):
        seen["calls"] += 1
        n = seen["calls"]
        if case != "takeover_after_commit" and (
                n == 1 or case == "stale_every_attempt"):
            inject(n)
            seen["live"] = _enrol_ctx(owner, other, "claude") if (
                case != "feed_row_removed") else None
            seen["upper"] = _upper(other, "session_entries")
            seen["images"] = _enrol_images(path)
            seen["consumer"] = other.execute(
                "SELECT acknowledged_seq, staged_through_seq, page_seq"
                " FROM accounting_feed_consumers WHERE name = ?",
                (ctx["name"],)).fetchone()
        try:
            result = real(c, sql, params)
        except sqlite3.IntegrityError as exc:
            seen.setdefault("aborts", []).append(str(exc))
            raise
        if case == "takeover_after_commit" and n == 1:
            other.execute("UPDATE accounting_feed_consumers SET lease_token"
                          " = 'taken' WHERE name = ?", (ctx["name"],))
            seen["images"] = _enrol_images(path)
        return result

    mp.setattr(owner, "_enrol_dispatch", dispatch)
    _fixed_token(mp, owner)
    progress = owner.ProjectorProgress("claude")
    raised = f = None
    try:
        f = owner.enrol(conn, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                        now=_ENROL_NOW, progress=progress)
    except (owner.FenceRefused, TypeError, ValueError) as exc:
        raised = exc
    assert seen["calls"] == dispatches, (case, seen["calls"], raised)
    assert not conn.in_transaction and _writer_free(path)
    if case in _GUARD_CASES:
        assert seen.get("aborts", [])[:1] == [owner._RME_ABORT_STALE], (
            case, seen.get("aborts"))
    images = _enrol_images(path)
    if isinstance(outcome, type):
        assert isinstance(raised, outcome), (case, raised)
        assert images == seen["images"], "a failed enrolment wrote"
        return
    if outcome in ("raced", "rebuilding", "failed", "disarmed"):
        assert isinstance(raised, owner.FenceRefused), (case, raised)
        assert raised.reason == outcome, (case, raised.reason)
        assert images == seen["images"], "a refused enrolment wrote"
        if case == "takeover_after_commit":
            assert (progress.transactions, progress.enrolments) == (1, 1)
        return
    assert raised is None, (case, raised)
    consumer = images["accounting_feed_consumers"][(ctx["name"],)]
    assert consumer["lease_token"] == _ENROL_TOKEN and f.token == _ENROL_TOKEN
    assert (progress.transactions, progress.enrolments) == (1, 1), progress
    live = seen["live"]
    # The consumer's positions as the retry's snapshot read them (the base
    # rows, floor, floor + 1 and page 3, unless the case changed them).
    stored = seen["consumer"]
    if outcome == "resume":
        assert (f.acknowledged_seq, f.staged_through_seq, f.page_seq) == (
            tuple(stored)), (f, stored)
        assert (consumer["acknowledged_seq"], consumer["staged_through_seq"],
                consumer["page_seq"]) == tuple(stored)
        return
    page = 0 if stored is None else stored[2] + 1
    assert (f.acknowledged_seq, f.staged_through_seq, f.page_seq) == (
        live["head"], live["head"], page), (f, live, stored)
    assert (f.feed_epoch, f.store_incarnation) == (live["epoch"],
                                                   live["inc"])
    building = [g for g in images["read_model_generations"].values()
                if g["state"] == "building"
                and g["store_incarnation"] == live["inc"]]
    assert len(building) == 1 and building[0]["target_seq"] == live["head"]
    assert building[0]["feed_epoch"] == live["epoch"]
    tail = [k for k in images["read_model_fences"]
            if k[0] == building[0]["generation"]]
    assert tail == [(building[0]["generation"], "claude", "page",
                     "session_entries", seen["upper"] + 1)], tail


_ENROL_HOLD_CASES = [
    "statement-commit-default", "statement-commit-custom",
    "statement-stale-default", "statement-missing_receipt-default",
    "statement-restore_fails-default", "statement-failed_cleanup-default",
    "statement-interrupt-default", "explicit-commit-default",
    "explicit-commit-custom", "explicit-rollback-default",
    # #1181 review (P2): the explicit route's abnormal outcomes.
    "explicit-failed_cleanup-default", "explicit-unproven_cleanup-default",
    "explicit-commit_error-default", "explicit-commit_error-custom",
    "explicit-interrupt-default", "explicit-restore_fails-default"]
#: The outcomes whose release is never proven (an unbounded hold).
_UNBOUNDED_OUTCOMES = ("failed_cleanup", "unproven_cleanup")


@pytest.mark.parametrize("case", _ENROL_HOLD_CASES)
def test_enrol_records_every_hold(world, case):
    """#1181 T3 (A3): every enrolment dispatch is recorded once through
    ``_Tx._record_hold`` into the caller's ``ProjectorProgress``, under
    the caller's ``TxBudget``. On a virtual clock each hold lasts 60 ms: a
    commit (either route) adds a transaction, an enrolment, an overrun and
    a 60 ms maximum, and none under ``TxBudget(max_ms=100)``; a stale
    abort or an explicit rollback counts only its overrun; a commit whose
    read-back finds a takeover, or whose restoration fails, stays counted
    once (with one WAL notification); a cleanup that cannot prove release
    records its 10 ms to the cleanup's end as an unbounded hold (an
    overrun below the budget) and raises ``_InstallerInvariant``; an
    interrupt inside the dispatch is recorded once and re-raised as
    itself. On the explicit route (#1181 review), a rollback that raises
    or that leaves the transaction open is that unbounded hold, raised as
    ``_InstallerInvariant`` from its cause; a commit error is recorded
    uncommitted and re-raised as the same object (never ``_FenceLost``); a
    ``KeyboardInterrupt`` inside the body is rolled back, recorded once
    and re-raised as itself; a failed ``count_changes`` restore after a
    commit keeps the commit counted once and raises
    ``_InstallerInvariant``. Detects: an enrolment hold the D4 counter
    misses (today ``enrol`` commits outside ``_Tx``), a hold counted twice,
    a commit whose later failure loses its count, an unproven explicit
    release reported as bounded (or not raised), or a commit error or
    interrupt converted or left unrecorded."""
    route, outcome, budget_name = case.split("-")
    w, owner, conn, ctx = _race_world(world, "replace")
    mp, path = world["mp"], w["path"]
    clock = _VirtualClock()
    mp.setattr(owner, "time", clock)
    holds = _hold_log(owner, mp)
    other = sqlite3.connect(path, isolation_level=None, timeout=10)
    _OPEN.append(other)
    c = _enrol_owner(path)
    budget = owner.TxBudget(max_ms=100.0) if budget_name == "custom" else (
        owner.TxBudget())
    wal: list = []
    real_wal = owner._wal_after_commit
    mp.setattr(owner, "_wal_after_commit",
               lambda conn_: (wal.append(1), real_wal(conn_)))

    def rebuilding():
        other.execute("UPDATE accounting_provider_state SET state ="
                      " 'rebuilding' WHERE provider = 'claude'")

    def failing_rollback():
        clock.advance_ms(5)
        raise sqlite3.OperationalError("injected rollback failure")

    commit_error = sqlite3.OperationalError("injected commit failure")
    if route == "explicit":
        mp.setattr(owner, "_enrol_route",
                   lambda _c, _relations: ("explicit", "forced"))

        def after(_c, kind, sql):
            if kind == "execute" and str(sql) == "BEGIN IMMEDIATE":
                clock.advance_ms(5 if outcome in _UNBOUNDED_OUTCOMES
                                 else 60)

        def before(_c, kind, sql):
            if kind == "execute" and str(sql) == "BEGIN IMMEDIATE" and (
                    outcome in ("rollback",) + _UNBOUNDED_OUTCOMES):
                rebuilding()
            if kind == "commit" and outcome == "commit_error":
                raise commit_error
            if kind == "execute" and outcome == "interrupt" and str(
                    sql).startswith("SELECT provider, format"):
                raise KeyboardInterrupt()

        c.before, c.after = before, after
        if outcome == "unproven_cleanup":
            c.rollback = lambda: clock.advance_ms(5)
    else:
        real = owner._enrol_dispatch

        def dispatch(conn_, sql, params):
            if outcome == "failed_cleanup":
                clock.advance_ms(5)
                sqlite3.Connection.execute(conn_, "BEGIN")
                exc = sqlite3.OperationalError("injected")
                exc.sqlite_errorcode = 1
                raise exc
            clock.advance_ms(60)
            if outcome == "interrupt":
                raise KeyboardInterrupt()
            if outcome == "stale":
                rebuilding()
                other.execute("UPDATE accounting_feed_consumers SET"
                              " lease_until = '2000-03-01T00:00:00.000000Z'"
                              " WHERE name = ?", (ctx["name"],))
            result = real(conn_, sql, params)
            if outcome == "missing_receipt":
                other.execute("UPDATE accounting_feed_consumers SET"
                              " lease_token = 'taken' WHERE name = ?",
                              (ctx["name"],))
            return result

        mp.setattr(owner, "_enrol_dispatch", dispatch)
    if outcome == "restore_fails":
        c.execute("PRAGMA count_changes = 1")
        prior = c.before

        def restoring(_c, kind, sql):
            if str(sql) == "PRAGMA count_changes = 1":
                raise sqlite3.OperationalError("injected restore failure")
            if prior is not None:
                prior(_c, kind, sql)

        c.before = restoring
    if outcome == "failed_cleanup":
        c.rollback = failing_rollback
    progress = owner.ProjectorProgress("claude")
    expected_error = {
        "stale": owner.FenceRefused, "rollback": owner.FenceRefused,
        "missing_receipt": owner.FenceRefused,
        "restore_fails": owner._InstallerInvariant,
        "failed_cleanup": owner._InstallerInvariant,
        "unproven_cleanup": owner._InstallerInvariant,
        "commit_error": sqlite3.OperationalError,
        "interrupt": KeyboardInterrupt}.get(outcome)
    try:
        if expected_error is None:
            owner.enrol(c, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                        now=_ENROL_NOW, progress=progress, budget=budget)
        else:
            with pytest.raises(expected_error) as raised:
                owner.enrol(c, "claude", ctx["digest"],
                            holder=_ENROL_HOLDER, now=_ENROL_NOW,
                            progress=progress, budget=budget)
            if expected_error is owner.FenceRefused:
                assert raised.value.reason == {
                    "missing_receipt": "raced"}.get(outcome, "rebuilding")
            if route == "explicit":
                cause = raised.value.__cause__
                if outcome == "failed_cleanup":
                    assert str(cause) == "injected rollback failure", cause
                elif outcome == "unproven_cleanup":
                    assert isinstance(cause, owner.FenceRefused), cause
                elif outcome == "commit_error":
                    assert raised.value is commit_error, raised.value
    finally:
        c.before = c.after = None
        if outcome in _UNBOUNDED_OUTCOMES:
            del c.rollback
            c.rollback()
        if outcome == "restore_fails":
            c.execute("PRAGMA count_changes = 0")
    assert not c.in_transaction and _writer_free(path)
    committed = outcome in ("commit", "missing_receipt", "restore_fails")
    unbounded = outcome in _UNBOUNDED_OUTCOMES
    held = 10.0 if unbounded else 60.0
    overrun = 1 if (held > budget.max_ms or unbounded) else 0
    assert (progress.transactions, progress.enrolments, progress.overruns,
            progress.unbounded_holds) == (
        int(committed), int(committed), overrun, int(unbounded)), progress
    assert progress.max_lock_hold_ms == pytest.approx(held), progress
    assert holds == [(pytest.approx(held), committed)], holds
    assert len(wal) == int(committed), wal


_EXPLICIT_REASONS = ("no-statement-walk", "temp-store", "journal-mode")


def _explicit_reason_owner(world, why):
    """A copy of the resume store and an owner connection on it that
    ``_enrol_route`` sends down the explicit route for ``why``, arranged as
    a real connection reaches it: no statement walk (``_live_write_
    statement`` unavailable), a TEMP object under file TEMP storage, or a
    rollback journal. Returns ``(owner, ctx, conn, path, log)``."""
    w, owner, conn, ctx = _race_world(world, "resume")
    assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    path = _clone(world, f"explicit-{why}")
    log: list = []
    c = _enrol_owner(path, log)
    if why == "no-statement-walk":
        world["mp"].setattr(owner, "_live_write_statement", lambda _c: None)
    elif why == "temp-store":
        c.execute("CREATE TEMP TABLE user_note (x)")
        assert c.execute("PRAGMA temp_store").fetchone()[0] != 2, (
            "precondition: TEMP storage is not memory")
    else:
        assert c.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == (
            "delete")
    assert owner._enrol_route(c, owner._enrol_relations("claude")) == (
        "explicit", why)
    log.clear()
    return owner, ctx, c, path, log


@pytest.mark.parametrize("why", _EXPLICIT_REASONS)
def test_enrol_explicit_route_writes_the_approved_diagnostic(world, why):
    """#1181 §2 decision (2), §5.6: a connection that cannot use the
    statement enrols on the explicit route and writes exactly one
    ``hook-tick.log`` line ending in the operator-approved
    ``op=read-model-enrol result=explicit why=<reason>``, for each real
    reason, reached naturally. Detects: a diagnostic whose wording differs
    from the approved line (a renamed op, result or key, or a wrong
    reason), which would break the operator's log searches for why an
    enrolment took the unbounded-hold route."""
    owner, ctx, c, _path, log = _explicit_reason_owner(world, why)
    mp = world["mp"]
    mp.setattr(owner, "_DIAG_LAST", {})
    mp.setattr(owner, "_EXPLICIT_NOTED", None)
    before = _hook_log()
    f = owner.enrol(c, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                    now=_ENROL_NOW)
    assert _observed_route(log) == "explicit", log
    assert (f.acknowledged_seq, f.staged_through_seq, f.page_seq) == (
        ctx["floor"], ctx["floor"] + 1, 3), f
    lines = [line for line in _hook_log()[len(before):].splitlines()
             if "op=read-model-enrol" in line]
    assert len(lines) == 1, lines
    assert lines[0].endswith(
        f" op=read-model-enrol result=explicit why={why}"), lines


@pytest.mark.parametrize("why", _EXPLICIT_REASONS)
def test_enrol_explicit_release_proof_uses_the_walk_where_available(world,
                                                                    why):
    """#1181 §5.5 explicit route step 4 (review N1, review P2): on the
    ``temp-store`` and ``journal-mode`` routes the statement walk is
    available, so a rollback after which the walk still sees a live write
    statement on the connection does not prove release: the 10 ms hold is
    recorded uncommitted as an unbounded hold (one overrun under the 50 ms
    budget, one ``unbounded_holds``) and ``_InstallerInvariant`` is raised
    from the refusal. On the ``no-statement-walk`` route ``not
    in_transaction`` alone proves enrolment's own transaction ended: the
    hold is bounded (no overrun) and the refusal re-raises as itself.
    Detects: an explicit route that ignores the walk where it has one (a
    writer left live after the rollback would be reported as a released,
    bounded hold), or one that demands the walk where it is unavailable
    (every refusal there would discard the connection)."""
    owner, ctx, c, path, _log = _explicit_reason_owner(world, why)
    mp = world["mp"]
    clock = _VirtualClock()
    mp.setattr(owner, "time", clock)
    other = sqlite3.connect(path, isolation_level=None, timeout=10)
    _OPEN.append(other)
    rolled = {"back": False}
    real_walk = owner._live_write_statement

    def walk(conn_):
        seen = real_walk(conn_)
        return True if rolled["back"] and seen is not None else seen

    def rollback():
        sqlite3.Connection.rollback(c)
        rolled["back"] = True

    def before(_c, kind, sql):
        if kind == "execute" and str(sql) == "BEGIN IMMEDIATE":
            other.execute("UPDATE accounting_provider_state SET state ="
                          " 'rebuilding' WHERE provider = 'claude'")

    def after(_c, kind, sql):
        if kind == "execute" and str(sql) == "BEGIN IMMEDIATE":
            clock.advance_ms(10)

    mp.setattr(owner, "_live_write_statement", walk)
    c.rollback, c.before, c.after = rollback, before, after
    progress = owner.ProjectorProgress("claude")
    walked = why != "no-statement-walk"
    try:
        with pytest.raises(owner._InstallerInvariant if walked
                           else owner.FenceRefused) as raised:
            owner.enrol(c, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                        now=_ENROL_NOW, progress=progress)
    finally:
        c.before = c.after = None
        del c.rollback
        rolled["back"] = False
    refusal = raised.value.__cause__ if walked else raised.value
    assert isinstance(refusal, owner.FenceRefused), raised.value
    assert refusal.reason == "rebuilding", refusal
    assert not c.in_transaction and _writer_free(path)
    assert (progress.transactions, progress.enrolments, progress.overruns,
            progress.unbounded_holds) == (0, 0, int(walked), int(walked)), (
        progress)
    assert progress.max_lock_hold_ms == pytest.approx(10.0), progress


@pytest.mark.parametrize("mode", ["resume", "replace"])
def test_enrol_statement_route_is_one_result_free_execute(world, mode):
    """#1181 T3 (A1's structure): on the statement route enrolment never
    opens ``BEGIN``; each attempt is a snapshot read followed by exactly one
    ``INSERT INTO temp."_cctally_rme_…"`` (a resume that meets one stale
    abort makes two), a replacement then reads its receipt, and at every
    Python return of the owner's calls a separate connection takes the
    writer lock at once. Detects: an enrolment that holds the writer lock
    across a return to Python (where a GIL-holding thread stalls every
    other writer), or one that opens a transaction."""
    w, owner, conn, ctx = _race_world(world, mode)
    mp, path = world["mp"], w["path"]
    log: list = []
    busy: list = []
    c = _enrol_owner(path, log)
    c.on_boundary = lambda kind, sql, exc: (
        None if _writer_free(path) else busy.append((kind, str(sql)[:60])))
    other = sqlite3.connect(path, isolation_level=None, timeout=10)
    _OPEN.append(other)
    real = owner._enrol_dispatch
    calls = {"n": 0}

    def dispatch(conn_, sql, params):
        calls["n"] += 1
        if mode == "resume" and calls["n"] == 1:
            other.execute("UPDATE accounting_feed_consumers SET lease_until"
                          " = '2000-04-01T00:00:00.000000Z' WHERE name = ?",
                          (ctx["name"],))
        return real(conn_, sql, params)

    mp.setattr(owner, "_enrol_dispatch", dispatch)
    _fixed_token(mp, owner)
    f = owner.enrol(c, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                    now=_ENROL_NOW)
    c.on_boundary = None
    assert f.token == _ENROL_TOKEN
    statements = [sql for kind, sql in log if kind == "execute"]
    assert not [s for s in statements
                if s.lstrip().upper().startswith("BEGIN")], statements
    inserts = [i for i, s in enumerate(statements)
               if s.startswith(_ENROL_INSERT)]
    assert len(inserts) == (2 if mode == "resume" else 1), statements
    previous = -1
    for index in inserts:
        assert any(s.lstrip().upper().startswith("SELECT")
                   for s in statements[previous + 1:index]), (
            "an attempt dispatched without its snapshot", statements)
        previous = index
    after = statements[inserts[-1] + 1:]
    reads_receipt = [s for s in after if "accounting_feed_consumers" in s
                     and s.lstrip().upper().startswith("SELECT")]
    assert bool(reads_receipt) is (mode == "replace"), after
    assert not busy, ("the writer lock was held at a Python return", busy)


def test_enrol_late_trigger_failure_rolls_back_everything(world):
    """#1181 T3: a main-schema ``BEFORE INSERT`` trigger on
    ``read_model_fences`` raises on the second relation's tail fence, after
    the consumer, the retirements, the shadow and the first fence were
    written inside the one statement. The error re-raises unchanged; the
    consumer, generations, fences and the TEMP cut are all as before and
    the connection holds no lock. Detects: a statement-route enrolment that
    leaves a partial write or a held lock when its program fails late."""
    _oracle, w, owner, conn, ctx = _enrol_world(world, "codex")
    path = w["path"]
    log: list = []
    c = _enrol_owner(path, log)
    owner.enrol(c, "codex", ctx["digest"], holder=_ENROL_HOLDER,
                now=_ENROL_NOW)
    cut = c.execute('SELECT k, v FROM temp."_cctally_rme_cut" ORDER BY k'
                    ).fetchall()
    assert cut, "non-vacuity: the first replacement filled the cut"
    conn.execute("UPDATE accounting_feed_state SET feed_epoch = 'late-1181'"
                 " WHERE provider = 'codex'")
    second = _EnrolRelations().bootstrap_relations("codex")[1]
    conn.execute(
        "CREATE TRIGGER t1181_late BEFORE INSERT ON read_model_fences"
        f" WHEN NEW.fence_key = '{second}'"
        " BEGIN SELECT RAISE(ABORT, 'injected late failure'); END")
    before = _enrol_images(path)
    log.clear()
    with pytest.raises(sqlite3.IntegrityError) as raised:
        owner.enrol(c, "codex", ctx["digest"], holder=_ENROL_HOLDER,
                    now=_ENROL_NOW + 1)
    assert str(raised.value) == "injected late failure"
    assert _observed_route(log) == "statement", log
    assert _enrol_images(path) == before
    assert c.execute('SELECT k, v FROM temp."_cctally_rme_cut" ORDER BY k'
                     ).fetchall() == cut
    assert not c.in_transaction and _writer_free(path)


_FOREIGN_TRIGGERS = {
    "view": 'CREATE TEMP TRIGGER t1181_view INSTEAD OF INSERT ON'
            ' "_cctally_rme_resume" BEGIN SELECT 1; END',
    "cut": 'CREATE TEMP TRIGGER t1181_cut AFTER INSERT ON'
           ' "_cctally_rme_cut" BEGIN SELECT 1; END',
    "consumers": "CREATE TEMP TRIGGER t1181_consumers AFTER UPDATE ON"
                 " main.accounting_feed_consumers BEGIN SELECT 1; END",
    "generations": "CREATE TEMP TRIGGER t1181_generations AFTER INSERT ON"
                   " main.read_model_generations BEGIN SELECT 1; END",
    "fences": "CREATE TEMP TRIGGER t1181_fences AFTER INSERT ON"
              " main.read_model_fences BEGIN SELECT 1; END",
    "reserved-name-on-fences": 'CREATE TEMP TRIGGER "_cctally_rme_sneak"'
                               " AFTER INSERT ON main.read_model_fences"
                               " BEGIN SELECT 1; END",
}


@pytest.mark.parametrize("case", list(_FOREIGN_TRIGGERS))
def test_enrol_refuses_foreign_temp_triggers(world, case):
    """#1181 §5.1 step 1: a TEMP trigger on a table the enrolment program
    writes or reads by an unqualified name (the consumer, generation and
    fence tables, or the TEMP cut), whatever its name, and a TEMP trigger
    on an enrolment view whose name is not reserved, refuse the enrolment
    with ``_InstallerInvariant`` before any write and before the reserved
    objects are repaired (so the foreign trigger is still there). Detects:
    an enrolment whose writes a user's TEMP trigger could intercept or
    extend, or a repair that drops the evidence before it is seen."""
    w, owner, conn, ctx = _race_world(world, "resume")
    path = w["path"]
    log: list = []
    c = _enrol_owner(path, log)
    owner.enrol(c, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                now=_ENROL_NOW)
    c.execute(_FOREIGN_TRIGGERS[case])
    objects = c.execute("SELECT type, name, sql FROM temp.sqlite_master"
                        " ORDER BY name").fetchall()
    before = _enrol_images(path)
    log.clear()
    with pytest.raises(owner._InstallerInvariant):
        owner.enrol(c, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                    now=_ENROL_NOW + 1)
    writes = [sql for _kind, sql in log if sql.lstrip().upper().startswith(
        ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP"))]
    assert not writes, writes
    assert c.execute("SELECT type, name, sql FROM temp.sqlite_master"
                     " ORDER BY name").fetchall() == objects
    assert _enrol_images(path) == before


def test_enrol_refuses_a_live_autocommit_writer(world):
    """#1181 §5.1 step 1 (P1): a live, unfetched autocommit ``RETURNING``
    write on the connection holds the writer lock where ``in_transaction``
    cannot see it; enrolment refuses with ``_InstallerInvariant`` before
    its snapshot or any write. Detects: an enrolment that runs beside a
    live writer on its own connection (its hold would then be unbounded)."""
    w, owner, conn, ctx = _race_world(world, "resume")
    path = w["path"]
    log: list = []
    c = _enrol_owner(path)
    cursor = c.execute("INSERT INTO cache_meta (key, value) VALUES"
                       " ('t1181-live', 'x') RETURNING key")
    assert not c.in_transaction, "precondition: only the walk sees it"
    assert owner._live_write_statement(c) is True
    before = _enrol_images(path)
    c.before = lambda _c, kind, sql: log.append(str(sql))
    try:
        with pytest.raises(owner._InstallerInvariant):
            owner.enrol(c, "claude", ctx["digest"], holder=_ENROL_HOLDER,
                        now=_ENROL_NOW)
    finally:
        c.before = None
        cursor.close()
    assert not [s for s in log if "accounting_" in s or "read_model" in s], (
        "the refused enrolment read or wrote", log)
    assert _enrol_images(path) == before


def test_enrolment_only_runs_leave_idle_and_cadence_signals(world):
    """#1181 §5.5 (review F6): enrolment commits count in ``transactions``
    and in ``enrolments``; the idle and cadence signals read the
    difference. An owner tick whose only commit is an enrolment (its page
    then yields) leaves ``last_tick_advanced`` false, so the dashboard's
    catch-up cadence is unchanged; an explicit ``cache-sync`` drain whose
    first run only enrols counts that run toward its three-idle exit, and
    so does the Antigravity drain (#1181 review), which ends
    ``incomplete:stale`` after exactly three runs. Detects: an enrolment
    counted as projection progress, which would raise the dashboard's tick
    duty and lengthen an explicit or Antigravity drain that cannot
    progress."""
    owner, mp = world["owner"], world["mp"]
    conn = _connect(world["path"])
    _seed_two_paths(conn)
    _arm(owner, conn)
    runs: list = []
    real_run = owner.run_projector

    def run(c, provider, **kwargs):
        progress = real_run(c, provider, **kwargs)
        runs.append(progress)
        return progress

    def yielded(c, provider, generation_id, **kwargs):
        return owner.BootstrapProgress(generation_id, "pages",
                                       fence=kwargs["fence"], yielded=True)

    mp.setattr(owner, "run_projector", run)
    mp.setattr(owner, "bootstrap_step", yielded)
    mp.setattr(owner, "_owner_phase_due", lambda *a: False)
    mp.setattr(owner, "OWNER_TICK_SECONDS", 30.0)
    _fresh_process(owner)
    owner.owner_tick()
    claude = [p for p in runs if p.provider == "claude"]
    assert claude and claude[0].enrolments == 1, claude
    assert claude[0].transactions == 1, claude
    assert not owner.last_tick_advanced()
    runs.clear()
    owner._FENCES.clear()
    owner.drain_through(conn, "claude", 10 ** 9, applier=Toy(owner))
    assert [p.enrolments for p in runs] == [1, 0, 0], runs
    conn.execute("UPDATE accounting_provider_state SET state = 'ready'"
                 " WHERE provider = 'antigravity'")
    assert owner._servability(conn, "antigravity") is None, (
        "precondition: the Antigravity drain can step")
    runs.clear()
    owner._FENCES.clear()
    result = owner.drain_antigravity(
        conn, deadline=time.monotonic() + 30.0, selection=None,
        applier=Toy(owner))
    steps = [p for p in runs if p.provider == "antigravity"]
    assert [(p.transactions, p.enrolments) for p in steps] == [
        (1, 1), (0, 0), (0, 0)], steps
    assert result.label == "incomplete:stale", result
