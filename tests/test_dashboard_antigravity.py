"""The dashboard's Antigravity source (#1146 S3): the ingest worker (§6.2)
and the source state (§6.4-§6.10).

The worker's loop body is one method, ``step(now)``, so these tests drive it
with a fake clock, scripted store operations and no thread. Three tests use
the real thing: the rebuild closures that mint its grants, ``cmd_dashboard``'s
wiring, and one read of a synthetic store through the production operations.

The state tests build synthetic conversation stores and quota receipts, read
them through the real ingest, and hand the builder a scripted worker record.
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import http.client
import importlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import test_antigravity_accounting as accounting
from conftest import load_script, redirect_paths
from tests._support_http import (
    PRESENCE_BACKSTOP_SECONDS, inert_startup_heap_freeze, post_json, serve_dashboard, stop)

NOW = dt.datetime(2026, 12, 29, 12, 0, tzinfo=dt.timezone.utc)


def _worker_module():
    return importlib.import_module("_cctally_dashboard_antigravity")


def _result(walk_seq=1, state="complete", **fields):
    ingest = importlib.import_module("_cctally_antigravity_ingest")
    return ingest.AntigravitySyncResult(walk_seq=walk_seq, state=state, **fields)


class Rig:
    """A worker over scripted operations on one fake clock."""

    def __init__(self):
        self.now = 1000.0
        self.fingerprint = "a"
        self.sweep_cpu = 0.0
        self.absent = False
        self.endpoints: dict = {}
        self.cost = 0.0
        self.outcomes: list = []        # scripted results; then complete ones
        self.during = None              # runs inside a sync
        self.sweeps: list = []
        self.probes: list = []
        self.syncs: list = []
        self.prunes: list = []
        self.checks: list = []          # looks for resets
        self.check_runs: list = []      # scripted: ran, or an error; then True
        self.notified = 0
        self.module = _worker_module()
        self.worker = self.module.AntigravityIngestWorker(
            notify=self._notify, clock=lambda: self.now,
            ops=self.module.WorkerOps(
                sweep=self._sweep, absent=lambda _sweep: self.absent,
                probe=self._probe, sync=self._sync, prune=self._prune,
                find_resets=self._find_resets, writes=lambda: 3 * len(self.syncs)))

    def _notify(self):
        self.notified += 1

    def _sweep(self):
        self.sweeps.append(self.now)
        if isinstance(self.fingerprint, Exception):
            raise self.fingerprint
        return self.module.Sweep(self.fingerprint, None, self.sweep_cpu)

    def _probe(self, paths, on_start):
        self.probes.append(self.now)
        return {path: self.endpoints[path] for path in paths}

    def _sync(self, sweep, should_stop, on_child):
        self.syncs.append((self.now, sweep.fingerprint))
        self.now += self.cost
        if self.during is not None:
            self.during()
        outcome = self.outcomes.pop(0) if self.outcomes else _result(len(self.syncs))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _prune(self):
        self.prunes.append(self.now)
        return "not_due"

    def _find_resets(self):
        self.checks.append(self.now)
        outcome = self.check_runs.pop(0) if self.check_runs else True
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def step(self, *, grant=True):
        if grant:
            self.worker.mint_grant(len(self.syncs) + 1)
        return self.worker.step(self.now)

    def run(self, seconds, *, grant=True):
        """The thread's loop for ``seconds`` of the fake clock."""
        end = self.now + seconds
        while self.now < end:
            self.now += max(self.step(grant=grant), 0.001)


@pytest.fixture
def rig():
    load_script()
    return Rig()


def _rebuilds(monkeypatch, tmp_path, worker, events):
    """The dashboard's two rebuild closures over an empty home, granting
    ``worker`` as ``cmd_dashboard`` wires them, with the frame build stubbed."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    tui = sys.modules["_cctally_tui"]
    codex = tui.sync_codex_cache

    def codex_spy(*args, **kwargs):
        events.append("codex")
        return codex(*args, **kwargs)

    def build(**_kwargs):
        events.append("build")
        return dataclasses.replace(ns["_empty_dashboard_snapshot"](), generated_at=NOW)

    monkeypatch.setattr(tui, "sync_codex_cache", codex_spy)
    monkeypatch.setitem(ns, "_tui_build_snapshot", build)
    shared = dict(ref=ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]()),
                  hub=SimpleNamespace(publish=lambda _snap: None),
                  pinned_now=NOW, display_tz_pref_override=None)
    manual = ns["_make_run_sync_now_locked"](**shared)
    periodic = ns["_make_run_sync_now"](sync_lock=threading.Lock(), **shared)

    def grant(rebuild_id):
        events.append("grant")
        worker.mint_grant(rebuild_id)
    manual.on_ingested = periodic._locked_owner.on_ingested = grant
    return ns, manual, periodic


@pytest.mark.parametrize("path", ["periodic", "manual", "repair", "skip_sync", "contended"])
def test_at_most_one_sync_per_grant(monkeypatch, tmp_path, path):
    """Detects a dashboard that keeps a laptop busy: Antigravity reads beside
    every Claude and Codex rebuild it was given, and never more than one for
    each, however long work stays pending. A rebuild that ingests nothing
    (a settings save) gives it none (#1146 S3 §6.2, A10)."""
    events: list = []
    if path == "contended":
        load_script()
        rig = Rig()
        rig.outcomes = [_result(0, "incomplete", contended=True) for _ in range(9)]
        for rebuild in (1, 2, 3):
            rig.worker.mint_grant(rebuild)      # one is held, however many come
        rig.run(300, grant=False)
        assert len(rig.syncs) == 1 and rig.worker.view().pending
        rig.worker.mint_grant(4)
        rig.run(300, grant=False)
        assert [row["rebuildId"] for row in rig.worker.debug()["recentSyncs"]] == [1, 4]
        return
    holder: list = []
    ns, manual, periodic = _rebuilds(
        monkeypatch, tmp_path, SimpleNamespace(
            mint_grant=lambda rebuild: holder[0].worker.mint_grant(rebuild)), events)
    rig = Rig()
    holder.append(rig)
    rig.outcomes = [_result(1, "incomplete") for _ in range(9)]
    if path == "repair":
        db = sys.modules["_cctally_db"]
        cache_path = sys.modules["_cctally_core"].CACHE_DB_PATH
        ns["open_cache_db"]().close()
        claim, why = db._claim_repair_marker(cache_path)
        assert claim is not None, why
    try:
        rebuild = periodic if path == "periodic" else manual
        for wanted in (1, 2):
            events.clear()
            rebuild(skip_sync=path == "skip_sync")
            rig.run(300, grant=False)
            assert len(rig.syncs) == (0 if path == "skip_sync" else wanted)
            if path in ("periodic", "manual"):
                assert events.index("codex") < events.index("grant") < events.index("build")
    finally:
        if path == "repair":
            db._release_repair_marker(cache_path, claim)
    granted = [row["rebuildId"] for row in rig.worker.debug()["recentSyncs"]]
    assert len(set(granted)) == len(granted) == len(rig.syncs)


@pytest.mark.parametrize("no_sync", [False, True], ids=["sync", "no-sync"])
def test_no_sync_constructs_no_worker(monkeypatch, tmp_path, no_sync):
    """Detects a frozen dashboard that reads or writes on its own, and a
    normal one whose worker is never started, never granted by one of its two
    rebuild paths, or left running at exit (#1146 S3 §6.2, A10)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = sys.modules["_cctally_dashboard"]
    module = _worker_module()
    events: list = []

    class Recorder:
        def __init__(self, *, notify, usable):
            events.append("constructed")
            assert usable is dash._data_dir_usable
            assert not dash._OWNER_ATTENTION_EVENT.is_set()
            notify()
            assert dash._OWNER_ATTENTION_EVENT.is_set(), "an attempt wakes the owner loop"

        def start(self):
            events.append("started")

        def stop(self, timeout_s=2.0):
            events.append("stopped")

        def mint_grant(self, rebuild_id):
            events.append("granted")

        def view(self):
            return "the worker's view"

    class Noop:
        def __init__(self, *_a, **_k):
            pass

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(module, "AntigravityIngestWorker", Recorder)
    monkeypatch.setattr(dash, "_conversation_sync_loop", lambda **kw: None)
    monkeypatch.setattr(dash, "_DashboardUpdateCheckThread", Noop)
    monkeypatch.setitem(ns, "_TuiSyncThread", Noop)
    monkeypatch.setitem(ns, "_tui_build_snapshot", lambda **_k: dataclasses.replace(
        ns["_empty_dashboard_snapshot"](), generated_at=NOW))
    inert_startup_heap_freeze(monkeypatch, dash)
    servers: list = []
    real_server_cls = dash._QuietThreadingHTTPServer

    class Server(real_server_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append(self)

    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", Server)

    def serving(*_args):
        events.append(module.worker_view())
        dash.DashboardHTTPHandler.run_sync_now()
        dash.DashboardHTTPHandler.run_sync_now_locked()

    monkeypatch.setattr(dash, "_dashboard_wait_for_signal", serving)
    args = argparse.Namespace(host="127.0.0.1", port=0, no_browser=True,
                              no_sync=no_sync, sync_interval=1000, tz=None)
    try:
        assert dash.cmd_dashboard(args) == 0
    finally:
        for server in servers:
            server.server_close()
    disabled = module.WorkerView(enabled=False, pending=False, first_attempt_done=True,
                                 last_attempt=None, last_walk_seq=None, check=None)
    assert events == ([disabled] if no_sync else [
        "constructed", "started", "the worker's view", "granted", "granted", "stopped"])
    assert module.worker_view() == disabled, "the worker ends with its dashboard"


@pytest.mark.parametrize("outcome, pending, last, ended_ok", [
    (dict(), False, "ok", True),
    (dict(mirror_pending=True), True, "ok", None),
    (dict(state="incomplete"), True, "incomplete", True),
    (dict(state="superseded"), True, "incomplete", True),
    (dict(state="incomplete", contended=True), True, "contended", False),
    (dict(state="incomplete", incomplete_reason="abandoned"), True, "contended", False),
    (RuntimeError("boom"), True, "failed", False),
], ids=["complete", "mirror", "incomplete", "superseded", "contended", "abandoned", "raised"])
def test_acknowledgement_table(rig, outcome, pending, last, ended_ok):
    """Detects new activity the dashboard never shows: only a complete walk
    that left no mirror to read ends the pending work, and the manual check
    waiting on it says how the attempt ended (#1146 S3 §6.2)."""
    rig.outcomes = [outcome if isinstance(outcome, Exception) else _result(**outcome)]
    request = rig.worker.request_check()
    before = rig.notified
    rig.step()
    view = rig.worker.view()
    assert (view.pending, view.last_attempt, view.first_attempt_done) == (pending, last, True)
    assert rig.notified == before + 1, "a build is asked to show the attempt"
    assert rig.syncs == [(1000.0, "a")]
    if ended_ok is None:
        assert view.check is None, "the sync that reads the mirror ends the check"
        rig.run(10)
        view = rig.worker.view()
        assert (view.check.walk_seq, view.pending) == (2, False)
        ended_ok = True
    assert (view.check.request_id, view.check.ended_ok) == (request, ended_ok)


def test_acknowledges_only_what_the_walk_could_see(rig):
    """Detects a message written while a sync runs that stays unread until
    some later activity: the walk vouches for the inventory taken before it
    started. A build that finds the store unsettled asks again, and proven
    absence needs no walk at all."""
    rig.during = lambda: setattr(rig, "fingerprint", "b")
    rig.step()
    rig.during = None
    assert not rig.worker.view().pending
    rig.run(10)
    assert [seen for _at, seen in rig.syncs] == ["a", "b"]
    assert not rig.worker.view().pending

    rig.worker.note_unsettled()
    assert rig.worker.view().pending
    rig.run(40)
    assert len(rig.syncs) == 3 and not rig.worker.view().pending

    rig.absent, rig.fingerprint = True, "gone"
    rig.worker.request_check()
    rig.run(300)
    view = rig.worker.view()
    assert len(rig.syncs) == 3 and not view.pending and view.first_attempt_done
    assert (view.check.walk_seq, view.check.ended_ok) == (None, True)


def test_duty_floor_and_retry_delay(rig):
    """Detects a dashboard that pegs a core: a slow sync is followed by at
    least three times its own length of rest even while new messages arrive
    all the time, an unreadable store is retried less and less often, and a
    sweep of very many conversations stays under 2% of one core. A click
    skips the retry delay and never the rest (#1146 S3 §6.2)."""
    churn = iter(range(10_000))
    rig.during = lambda: setattr(rig, "fingerprint", f"v{next(churn)}")
    rig.cost = 5.0
    rig.run(100)
    starts = [at for at, _seen in rig.syncs]
    assert len(starts) == 5 and min(b - a for a, b in zip(starts, starts[1:])) >= 20.0
    rig.cost = 0.0
    rig.run(40)
    starts = [at for at, _seen in rig.syncs][5:]
    assert min(b - a for a, b in zip(starts, starts[1:])) >= 2.0

    rig.during, rig.fingerprint = None, "still"
    rig.run(10)
    rig.syncs.clear()
    rig.outcomes = [_result(9, "incomplete") for _ in range(99)]
    rig.fingerprint = "unreadable root"
    rig.run(125)
    starts = [at for at, _seen in rig.syncs]
    gaps = [round(b - a) for a, b in zip(starts, starts[1:])]
    assert gaps == [2, 4, 8, 16, 30, 30, 30]

    rig.cost = 5.0
    rig.run(30)
    started = rig.syncs[-1][0]
    rig.worker.request_check()
    count = len(rig.syncs)
    rig.run(started + 19.9 - rig.now)
    assert len(rig.syncs) == count, "a click keeps the rest"
    rig.run(0.2)
    assert len(rig.syncs) == count + 1, "a click skips the retry delay"
    count = len(rig.syncs)
    rig.fingerprint = "new evidence"
    rig.run(20.1)
    assert len(rig.syncs) == count + 1

    rig.sweep_cpu = 0.1
    rig.run(10)
    rig.sweeps.clear()
    rig.worker.view()
    rig.outcomes, rig.cost = [], 0.0
    rig.run(100)
    assert len(rig.sweeps) <= 22, "0.1 s of CPU every five seconds, plus one before a sync"


def test_check_covers_only_earlier_requests(rig):
    """Detects a "Read new data" click that reports success for a read which
    started before it (#1146 S3 §6.10). A click also asks for a grant when
    none is held, and nothing pending means no sync."""
    rig.step()                                      # the first read
    assert len(rig.syncs) == 1
    before = rig.notified
    assert rig.worker.request_check() == 1
    assert rig.notified == before + 1, "no grant is held: ask the owner loop for one"
    rig.now += 1.0
    assert rig.worker.step(rig.now) >= 0
    check = rig.worker.view().check
    assert (check.request_id, check.walk_seq, check.ended_ok) == (1, None, True)
    assert len(rig.syncs) == 1 and rig.sweeps[-1] == rig.now

    rig.now += 60
    rig.fingerprint = "b"
    assert rig.worker.request_check() == 2
    rig.during = lambda: rig.worker.request_check()
    rig.step()
    rig.during = None
    assert rig.worker.view().check.request_id == 2, "request 3 came after the sweep"
    assert rig.worker.step(rig.now) >= 0
    assert rig.worker.view().check.request_id == 3
    assert rig.worker.request_check() == 4 and rig.worker.request_check() == 5
    rig.worker.step(rig.now)
    assert rig.worker.view().check.request_id == 5, "one check covers both"


def test_probe_backs_off_while_the_tail_is_unchanged(rig):
    """Detects a Python process started every two seconds for days because an
    interrupted Antigravity left a half-published commit, and a published one
    that is never read: it changes no file (#1146 S3 §4.2, §6.2)."""
    tail = dict(ambiguous_tails=("/s.db",), tail_endpoints={"/s.db": "e1"})
    rig.endpoints = {"/s.db": "e1"}
    rig.outcomes = [_result(1, **tail)]
    rig.run(125)
    gaps = [round(b - a) for a, b in zip([1000.0, *rig.probes], rig.probes)]
    assert gaps == [2, 4, 8, 16, 30, 30, 30] and len(rig.syncs) == 1

    # Other activity re-reads the same tail: the backoff goes on.
    rig.fingerprint = "b"
    rig.outcomes = [_result(2, **tail)]
    rig.probes.clear()
    rig.run(35)
    assert len(rig.syncs) == 2 and len(rig.probes) <= 2

    rig.worker.request_check()
    rig.probes.clear()
    rig.step()
    assert rig.probes == [rig.now], "a click probes at once"

    rig.endpoints = {"/s.db": "e2"}
    rig.outcomes = [_result(3)]
    rig.run(35)
    assert len(rig.syncs) == 3 and not rig.worker.view().pending
    rig.probes.clear()
    rig.run(60)
    assert rig.probes == [], "the tail is resolved"

    # A tail that cannot be probed is read instead, no more often than that.
    rig.fingerprint = "c"
    rig.outcomes = [_result(n, **tail) for n in range(4, 40)]
    rig.endpoints = {"/s.db": "unreadable"}
    rig.syncs.clear()
    rig.run(300)
    assert 2 <= len(rig.syncs) <= 14


def test_a_crashing_step_is_logged_once_and_retried(rig, capsys):
    """Detects an Antigravity source that stops for good after one bad read,
    or a terminal filled with the same line (#1146 S3 §6.2)."""
    rig.fingerprint = OSError("inventory")
    request = rig.worker.request_check()
    rig.run(120)
    view = rig.worker.view()
    assert view.last_attempt == "failed" and view.pending and view.first_attempt_done
    assert (view.check.request_id, view.check.ended_ok) == (request, False)
    assert capsys.readouterr().err.count("inventory") == 1
    assert len(rig.sweeps) <= 9, "a failing step follows the retry delay"
    assert rig.worker.debug()["syncStarts"] == 0, "no store was opened"
    rig.fingerprint = "a"
    rig.run(40)
    assert rig.worker.view().last_attempt == "ok" and not rig.worker.view().pending


def test_feed_is_pruned_after_activity_stops(rig):
    """Detects a change feed that keeps weeks of rows once the user stops
    using Antigravity: with nothing to read the worker still asks, once a
    minute at most (#1146 S3 §6.3)."""
    rig.run(300)
    assert len(rig.syncs) == 1 and 4 <= len(rig.prunes) <= 5
    assert min(b - a for a, b in zip(rig.prunes, rig.prunes[1:])) >= 60


def test_update_restart_ends_the_reader(rig, monkeypatch):
    """Detects a restart into an update that leaves the old image's reader
    process running, with its copies of the user's conversations and its hold
    on the data folder, and a dashboard that never reads Antigravity again
    after a restart that failed."""
    update = sys.modules["_cctally_update"]
    monkeypatch.setattr(rig.module, "_WORKER", rig.worker)
    alive = []

    def restart(_entrypoint, _argv):
        alive.append(rig.worker._thread.is_alive())
        raise OSError("no such program")
    rig.worker.start()
    try:
        with pytest.raises(OSError):
            update._exec_after_bulk_fence(restart, "cctally", ["dashboard"])
        assert alive == [False] and rig.worker._thread.is_alive()
        rig.worker.stop()
        assert not rig.worker._thread.is_alive()
    finally:
        rig.worker.stop()


def test_reader_ends_when_the_data_folder_is_gone(rig):
    """Detects a dashboard that goes on reading Antigravity history into
    whatever folder took the place of the user's data folder after its disk
    left (#1001 §4.4)."""
    rig.worker = rig.module.AntigravityIngestWorker(
        notify=rig._notify, ops=rig.worker._ops, usable=lambda: False)
    rig.worker.mint_grant(1)
    rig.worker.start()
    rig.worker._thread.join(30)
    assert not rig.worker._thread.is_alive() and not rig.sweeps and not rig.syncs


SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)"]


@pytest.mark.parametrize("when", ["running", "registered-after-stop"])
def test_child_registered_after_stop_is_killed(rig, when):
    """Detects a reader process left on the user's machine after the
    dashboard exits, whether it was already running or started in the same
    instant (#1146 S3 §6.2)."""
    snap = importlib.import_module("_lib_antigravity_snapshot")
    children: list = []
    up = threading.Event()

    def sync(_sweep, _should_stop, on_child):
        if when == "registered-after-stop":
            rig.worker.stop(0)

        def register(proc):
            children.append(proc)
            on_child(proc)
            up.set()
        snap._communicate_child({}, timeout_s=60, argv=SLEEPER, on_start=register)
        return _result(1)

    rig.worker = rig.module.AntigravityIngestWorker(
        notify=rig._notify, ops=dataclasses.replace(rig.worker._ops, sync=sync))
    rig.worker.mint_grant(1)
    started = time.monotonic()
    if when == "running":
        rig.worker.start()
        assert up.wait(30)
        rig.worker.stop()
        assert not rig.worker._thread.is_alive()
    else:
        rig.worker.step(started)
    assert time.monotonic() - started < 30
    (child,) = children
    assert child.returncode is not None and child.returncode < 0, "killed and reaped"
    with pytest.raises(ProcessLookupError):
        os.kill(child.pid, 0)
    assert rig.notified == 0 and not rig.worker.view().first_attempt_done


def test_worker_reads_a_real_store(tmp_path, monkeypatch):
    """Detects production operations that do not fit together: the worker
    proves absence without a walk, reads a store that appears, reports the
    child's CPU, notices a commit that changes no file time, and leaves no
    scratch directory and no file beside the user's conversations."""
    world = accounting.make_world(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    module = _worker_module()
    world.ns["open_cache_db"]().close()
    worker = module.AntigravityIngestWorker(notify=lambda: None)
    core = sys.modules["_cctally_core"]
    now = time.monotonic()

    def step(at):
        worker.mint_grant(1)
        with core.establish_authority("process"):
            worker.step(at)
        return worker.view()

    assert step(now).pending is False
    assert world.rows("SELECT COUNT(*) FROM antigravity_walks") == [(0,)]

    db, _shm_a, shm_b = accounting.paused_producer(tmp_path)
    beside = sorted(os.listdir(db.parent))
    view = step(now + 5)
    assert (view.pending, view.last_attempt, view.last_walk_seq) == (False, "ok", 1)
    assert accounting._settled(world, world.discover(home=tmp_path / "home")).state == "settled"
    calls = world.rows("SELECT COUNT(*) FROM antigravity_attempts")[0][0]
    debug = worker.debug()
    assert debug["syncChildStarts"] == 1 and debug["childCpuSeconds"] > 0
    assert debug["writeTransactions"] > 0 and debug["recentSyncs"][0]["walkSeq"] == 1

    # The commit is published through the shared memory alone, whose times no
    # fingerprint can use.
    shm = accounting.side(db, "-shm")
    with open(shm, "r+b") as fh:
        fh.write(shm_b)
    view = step(now + 100)
    assert (view.last_walk_seq, view.pending) == (2, False)
    assert worker.debug()["probeStarts"] == 1
    assert world.rows("SELECT COUNT(*) FROM antigravity_attempts")[0][0] > calls
    assert sorted(os.listdir(db.parent)) == beside
    scratch = world.app_dir / "antigravity-scratch"
    assert not scratch.exists() or not os.listdir(scratch)


# ══ the source state (§6.4-§6.10) ═════════════════════════════════════════

AS_OF = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.timezone.utc)       # a Wednesday
RANGE_START = dt.datetime(2026, 11, 17, 5, 0, tzinfo=dt.timezone.utc)  # midnight, New York
ZONE = "America/New_York"
PRICED, UNPRICED = "gemini-4-hydrogen", "claude-sonnet-4-6"
LANES = (1200, 300, None, 400, 80, 220)     # 1,900 verified tokens
FIGURES = ("calls", "input_tokens", "output_tokens", "cache_creation_tokens",
           "cache_read_tokens", "thinking_tokens", "visible_output_tokens",
           "total_tokens", "cost_usd", "priced_calls", "unpriced_calls")
PROFILE = "/home/board/.gemini/antigravity-cli"


def _at(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text).replace(tzinfo=dt.timezone.utc)


def _plain(value):
    """A published (frozen) value as JSON would carry it."""
    if hasattr(value, "items"):
        return {key: _plain(item) for key, item in value.items()}
    return [_plain(item) for item in value] if isinstance(value, (tuple, list)) else value


class Board:
    """One redirected cctally with synthetic Antigravity stores under the
    home directory, and the builder over it at one instant."""

    def __init__(self, base, monkeypatch, config=None, world=None):
        self.world = world or accounting.make_world(base, monkeypatch)
        self.monkeypatch = monkeypatch
        self.root = self.world.tmp / accounting.AGY_APP
        self.module = _worker_module()
        self.now = AS_OF
        self.config = {"display": {"tz": ZONE}, **(config or {})}
        self.view = dataclasses.replace(self.module.DISABLED_VIEW, enabled=True,
                                        last_attempt="ok")
        self._nonce = 0
        (self.world.app_dir / "config.json").write_text(json.dumps(self.config))
        self.world.ns["open_cache_db"]().close()
        self.world.ns["open_db"]().close()

    def store(self, number, *calls, workspace="/fixtures/board/alpha", root=None,
              parent=None):
        """One conversation; each call is ``(instant, model)``."""
        B = accounting.B
        db = accounting.make_store(
            (root or self.root) / "conversations" / f"{B.native_id(number)}.db",
            [(index, accounting.gen_blob(
                primary=B.usage(f"r{number}-{index}", tokens=LANES), model=model,
                stamp=accounting.ts(int(_at(when).timestamp()))))
             for index, (when, model) in enumerate(calls, start=1)])
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE trajectory_metadata_blob SET data = ?",
                         (B.trajectory_metadata(workspace, parent),))
            conn.commit()
        return db

    def sync(self):
        result = self.world.sync(self.world.discover())
        assert result.state in ("complete", "incomplete"), result
        return result

    def quota(self, when, used, *, email="alpha@example.invalid", profile=PROFILE,
              resets=None):
        """One status-line receipt at ``when``, through the real journal."""
        jr = importlib.import_module("_cctally_journal")
        captured = _at(when)
        five, week = _at("2026-12-16T14:00"), _at("2026-12-19T00:00")
        resets = resets or {}
        self._nonce += 1
        jr.append_record(accounting.agc_obs(
            captured=captured, used=used, email=email, nonce=self._nonce,
            profile_root=profile,
            resets={bucket: resets.get(bucket, five if bucket.endswith("5h") else week)
                    for bucket in used}))
        for _ in range(5):
            if jr.run_stats_ingest(mode="authoritative").consumed == 0:
                return

    @contextlib.contextmanager
    def context(self, **fields):
        cache = self.world.ns["open_cache_db"]()
        stats = self.world.ns["open_db"]()
        try:
            yield self.module.AntigravityReadContext(**{
                "cache_conn": cache, "stats_conn": stats, "now_utc": self.now,
                "range_start": RANGE_START, "display_tz_name": ZONE,
                "week_start_idx": 0, "raw_config": self.config,
                "data_dir": self.world.app_dir,
                "discovery": self.world.discover(), **fields})
        finally:
            cache.close()
            stats.close()

    def build(self, held=None, *, view=None, **fields):
        prior_sync = fields.pop("prior_sync", None)
        with self.context(**fields) as ctx:
            built = self.module.build_antigravity_state(
                ctx, worker=view or self.view, held=held, prior_sync=prior_sync)
            assert not ctx.cache_conn.in_transaction
            return built

    def frame(self, seconds=0.0, now=None):
        """One dashboard rebuild that ingests nothing, as the loop runs it."""
        return self.world.ns["_tui_build_snapshot"](
            now_utc=(now or self.now) + dt.timedelta(seconds=seconds), skip_sync=True,
            precompute_envelope=True)

    def detail(self, resource, key, **fields):
        with self.context(**fields) as ctx:
            return self.module.antigravity_detail(ctx, resource, key)

    def cli(self, *argv):
        self.monkeypatch.setenv("CCTALLY_AS_OF", self.now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert self.world.ns["main"]([*argv, "--json"]) == 0, argv
        return json.loads(out.getvalue())


@pytest.fixture
def board(tmp_path, monkeypatch):
    return Board(tmp_path, monkeypatch)


def _codes(state):
    return {warning.code for warning in state.warnings}


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", lambda m: "_" + m[1].lower(), name)


def _cli_figures(row: dict) -> dict:
    """The figures of one CLI JSON row under the dashboard's names."""
    named = {"cost_usd" if key in ("costUSD", "costUsd") else _snake(key): value
             for key, value in row.items()}
    return {name: named[name] for name in FIGURES}


def _figures(row) -> dict:
    return {name: row[name] for name in FIGURES}


def _mixed_board(base, monkeypatch) -> Board:
    """Two projects, priced and unpriced models, a parent and its child,
    calls outside the range and after now, two quota readings and a budget."""
    board = Board(base, monkeypatch, {
        "collector": {"week_start": "sunday"},
        "budget": {"antigravity": {"amount_usd": 0.01, "period": "calendar-month",
                                   "alert_thresholds": [50, 100], "alerts_enabled": True}}})
    board.store(1, ("2026-12-16T10:00", PRICED), ("2026-12-14T09:00", PRICED))
    board.store(2, ("2026-12-15T02:00", UNPRICED), ("2026-12-15T18:00", PRICED),
                workspace="/fixtures/board/beta")
    board.store(3, ("2026-11-25T10:00", PRICED), parent=accounting.B.native_id(1))
    board.store(4, ("2026-12-16T13:00", PRICED))
    board.store(5, ("2026-11-14T10:00", PRICED))
    board.sync()
    for when, five, week in (("2026-12-16T09:30", 10.0, 1.2), ("2026-12-16T10:00", 14.0, 2.6),
                             ("2026-12-16T11:55", 21.5, 4.1)):
        board.quota(when, {"gemini-5h": five, "gemini-weekly": week, "3p-5h": 3.0,
                           "3p-weekly": 2.0})
    return board


@pytest.fixture(scope="module")
def parity(tmp_path_factory):
    """The dashboard's data and every CLI report over one store and instant."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("TZ", "Etc/UTC")
        board = _mixed_board(tmp_path_factory.mktemp("parity"), monkeypatch)
        # Both third-party windows get a credit (#1253); one percent is
        # reached again in the weekly one and none in the 5-hour one. A reset
        # is proven by two falling levels before it (#1260).
        board.quota("2026-12-16T10:05", {"3p-5h": 2.9, "3p-weekly": 1.9})
        for when, used in (("2026-12-16T10:10", 0.0), ("2026-12-16T10:20", 0.0),
                           ("2026-12-16T10:30", 0.02)):
            board.quota(when, {"3p-5h": used, "3p-weekly": used})
        board.quota("2026-12-16T11:40", {"3p-weekly": 1.2})
        since = ("--since", "2026-11-17")
        reports = {
            "daily": board.cli("antigravity", "daily", *since),
            "weekly": board.cli("antigravity", "weekly", "--calendar-weeks", *since),
            "monthly": board.cli("antigravity", "monthly", *since),
            "session": board.cli("antigravity", "session", *since),
            "project": board.cli("project", "--source", "antigravity", *since),
            "cache-report": board.cli("cache-report", "--source", "antigravity", *since),
            "quota-statusline": board.cli("antigravity", "quota", "statusline", "--no-sync"),
            "quota-blocks": board.cli("antigravity", "quota", "blocks", "--no-sync"),
            "quota-forecast": board.cli("antigravity", "quota", "forecast", "--no-sync"),
            "quota-breakdown": board.cli("antigravity", "quota", "breakdown", "--bucket",
                                         "gemini-weekly", "--reset-at",
                                         "2026-12-19T00:00:00Z", "--no-sync"),
            "credited": {bucket: board.cli(
                "antigravity", "quota", "breakdown", "--bucket", bucket,
                "--reset-at", reset, "--no-sync", *whole) for bucket, reset, *whole in (
                    ("3p-weekly", "2026-12-19T00:00:00Z", "--segment", "all"),
                    ("3p-5h", "2026-12-16T14:00:00Z"))},
            "budget": board.cli("budget", "--vendor", "antigravity"),
        }
        built = board.build(week_start_idx=6)
        assert built.state.availability == "partial" and not built.unsettled
        data = _plain(built.state.data)
        details = {
            "session": board.detail("session", data["sessions"]["rows"][0]["key"]),
            "project": board.detail("project", data["projects"]["rows"][0]["key"]),
            "block": board.detail("block", data["quota"]["blocks"]["rows"][0]["key"]),
            "credited-block": board.detail("block", next(
                row["key"] for row in data["quota"]["blocks"]["rows"]
                if row["bucket_id"] == "3p-5h")),
            "milestones": board.detail(
                "milestones", data["quota"]["milestones"][0]["key"]),
            "credited-weekly": [board.detail("milestones", row["key"])
                                for row in data["quota"]["milestone_index"]
                                if row["bucket_id"] == "3p-weekly"]}
        text = json.dumps([data, _plain(details)])
        for private in ("/fixtures", accounting.B.native_id(1)[:13], "example.invalid",
                        str(board.world.tmp), PROFILE):
            assert private not in text, private
        return data, reports, _plain(details)


@pytest.mark.parametrize("panel", [
    "daily", "weekly", "monthly", "session", "project", "cache-report", "quota-blocks",
    "quota-forecast", "quota-breakdown", "budget"])
def test_panels_equal_cli_values(parity, panel):
    """Detects a dashboard number that differs from the command the panel
    names: another bucket edge, a dropped unpriced call, a priced zero, a
    reset or percentage from another cycle, or a second budget rule (§6.5)."""
    data, reports, details = parity
    report = reports[panel]
    if panel in ("project", "cache-report"):
        report = report["data"]
    if panel in ("daily", "weekly", "monthly"):
        shown, key = data["periods"][panel], {"daily": "date", "weekly": "week",
                                              "monthly": "month"}[panel]
        assert [(row["label"], _figures(row)) for row in shown["rows"]] == [
            (row[key], _cli_figures(row)) for row in report[panel]]
        assert len(shown["rows"]) >= 2
        assert _figures(shown["totals"]) == _cli_figures(report["totals"])
        first = report[panel][-1]["models"]
        assert {m["model"]: (m["calls"], m["cost_usd"], m["unpriced_reason"])
                for m in shown["rows"][-1]["models"]} == {
            name: (m["calls"], m["costUSD"], m["unpricedReason"]) for name, m in first.items()}
        coverage = report["coverage"]
        assert data["coverage"]["observations"] == coverage["observations"]
        assert data["coverage"]["undated_observations"] == coverage["undatedObservations"]
        assert data["coverage"]["pricing_snapshot_date"] == coverage["pricingSnapshotDate"]
        # The unpriced and unverified calls are on the rows; a note about them
        # would tell the reader the same thing twice.
        assert not any("excluded from" in note for part in (data, data["hero"])
                       for note in part["coverage"]["notes"])
        if panel == "weekly":
            hero = data["hero"]
            assert hero["period"]["start_at"] == "2026-12-13T05:00:00Z"
            assert report["weekly"][-1]["week"] == "2026-12-13"
            assert _figures(hero) == _cli_figures(report["weekly"][-1])
    elif panel == "session":
        rows = data["sessions"]["rows"]
        assert [(row["last_activity"], _figures(row)) for row in rows] == [
            (row["lastActivity"], _cli_figures(row)) for row in reversed(report["sessions"])]
        assert data["sessions"]["total_sessions"] == len(rows) == 3
        assert _figures(details["session"]) == _figures(rows[0])
        assert details["session"]["child_keys"] == [rows[-1]["key"]]
    elif panel == "project":
        rows = data["projects"]["rows"]
        assert [(row["key"], row["label"], row["session_count"], row["first_seen"],
                 row["last_seen"], _figures(row)) for row in rows] == [
            (row["projectKey"], row["displayLabel"], row["sessionCount"], row["firstSeen"],
             row["lastSeen"], _cli_figures({"costUsd": row["costUsd"], **row["tokens"]}))
            for row in report["projects"]]
        assert {row["label"] for row in rows} == {"alpha", "beta"}
        assert _figures(data["projects"]["totals"]) == _cli_figures(report["totals"])
        assert _figures(details["project"]) == _figures(rows[0])
        assert {row["project_key"] for row in data["sessions"]["rows"]} == {
            row["key"] for row in rows}
    elif panel == "cache-report":
        measures = ("verifiedCalls", "cacheReadPercent", "cacheReadSavingsUsd",
                    "cacheReadSavingsPricedCalls", "cacheReadSavingsUnpricedCalls",
                    "cacheReadTokens", "cacheCreationTokens", "inputTokens")
        rows = report["sections"][0]["data"]["rows"]
        assert [(row["date"], row["cost_usd"], [row["measures"][_snake(m)] for m in measures])
                for row in data["cache_report"]["rows"]] == [
            (row["label"], row["costUsd"], [row[m] for m in measures]) for row in rows]
        assert [data["cache_report"]["totals"]["measures"][_snake(m)]
                for m in measures if m in report["totals"]] == [
            report["totals"][m] for m in measures if m in report["totals"]]
        assert data["cache_report"]["not_applicable"] == rows[0]["notApplicable"]
    elif panel == "quota-blocks":
        expected = [row for row in report["blocks"] if row["windowMinutes"] == 300]
        shown = data["quota"]["blocks"]
        assert sorted((row["label"], row["reset_at"], row["nominal_start_at"], row["ends_at"],
                       row["first_observed_at"], row["last_observed_at"],
                       row["first_percent"], row["current_percent"])
                      for row in shown["rows"]) == sorted(
            (row["label"], row["resetAt"], row["nominalStartAt"], row["endsAt"],
             row["firstObservedAt"], row["lastObservedAt"], row["firstPercent"],
             row["currentPercent"]) for row in expected)
        assert shown["total"] == len(expected) == 2 and shown["withheld"] == []
        assert details["block"]["cycle"]["reset_at"] == shown["rows"][0]["reset_at"]
    elif panel == "quota-forecast":
        fields = ("label", "bucketId", "profileKey", "status", "reason", "currentPercent",
                  "ratePercentPerHour", "projectedPercent", "resetsAt", "remainingSeconds",
                  "sampleCount", "sampleSpanSeconds", "confidence")
        assert [[row[_snake(f)] for f in fields] for row in data["quota"]["forecasts"]] == [
            [row[f] for f in fields] for row in report["forecasts"]]
        # Both third-party windows hold a credit at 10:10. The newest reading
        # of the 5-hour one waits, so its current value is old (#1260).
        pace = {row["bucket_id"]: (row["status"], row["sample_span_seconds"],
                                   row["sample_count"], row["confidence"])
                for row in data["quota"]["forecasts"]}
        assert pace["3p-weekly"] == ("ok", 6600, 1, "low")
        assert pace["3p-5h"] == ("stale", 6600, 1, "low")
        (one,) = data["quota"]["sets"]
        assert [(w["label"], w["state"], w["used_percent"], w["resets_at"],
                 w["freshness"]["state"], w["freshness"]["captured_at"])
                for w in one["windows"]] == [
            (w["label"], w["state"], w["current"]["usedPercent"], w["current"]["resetsAt"],
             w["freshness"]["state"], w["freshness"]["capturedAt"])
            for w in reports["quota-statusline"]["windows"]]
    elif panel == "quota-breakdown":
        (cycle,) = [c for c in data["quota"]["milestones"] if c["bucket_id"] == "gemini-weekly"]
        expected = [(m["percent"], m["capturedAt"], m["usedPercent"])
                    for m in report["milestones"]]
        assert [(m["percent"], m["captured_at"], m["used_percent"])
                for m in cycle["milestones"]] == expected and len(expected) == 4
        assert cycle["cycle"]["reset_at"] == report["cycle"]["resetAt"]
        assert details["milestones"]["milestones"] == cycle["milestones"]
        assert "credits" not in cycle and not any("segment" in m for m in cycle["milestones"])
        # A week with a reset is shown in its parts, the current one first; a
        # 5-hour block is shown whole.
        (weekly,) = [c for c in data["quota"]["milestones"] if c["bucket_id"] == "3p-weekly"]
        parts = details["credited-weekly"]
        assert weekly == {name: parts[-1][name] for name in weekly}
        assert [[m["percent"] for m in part["milestones"]] for part in parts] == [[1, 2], [1]]
        report = reports["credited"]["3p-weekly"]
        assert [part["segment"] for part in parts] == [
            {_snake(name): value for name, value in one.items()} for one in report["segments"]]
        assert [(part["segment"]["index"], m["percent"], m["captured_at"])
                for part in parts for m in part["milestones"]] == [
            (m["segment"], m["percent"], m["capturedAt"]) for m in report["milestones"]]
        shown, report = details["credited-block"], reports["credited"]["3p-5h"]
        assert [(m["segment"], m["percent"], m["captured_at"]) for m in shown["milestones"]] == [
            (m["segment"], m["percent"], m["capturedAt"]) for m in report["milestones"]]
        assert [m["percent"] for m in shown["milestones"]] == [1, 2, 3]
        assert shown["credits"] == [
            {"credited_at": c["creditedAt"], "prior_percent": c["priorPercent"],
             "post_percent": c["postPercent"]} for c in report["credits"]]
        assert [c["credited_at"] for c in shown["credits"]] == ["2026-12-16T10:10:00Z"]
    else:
        status = data["budget"]["status"]
        for name in ("amountUsd", "period", "periodStartAt", "periodEndAt",
                     "pricedLowerBoundUsd", "consumptionPct", "coverage", "verdict",
                     "alertsEnabled", "alertThresholds", "alertsLatched"):
            assert status[_snake(name)] == report[name], name
        assert status["priced_lower_bound_usd"] > 0 and status["verdict"] == "over"


def _case_absent(board):
    return {"availability": "empty", "participation": "neutral", "has_data": False,
            "codes": {"antigravity_store_absent"}, "calls": 0}


def _case_no_activity_in_range(board):
    board.store(5, ("2026-11-14T10:00", PRICED))
    board.sync()
    return {"availability": "empty", "participation": "neutral", "has_data": True,
            "codes": set(), "calls": 0, "cost": None, "tokens": 0}


def _case_older_activity_in_range(board):
    board.store(3, ("2026-11-25T10:00", PRICED))
    board.sync()
    return {"availability": "ok", "participation": "participating", "has_data": True,
            "codes": set(), "calls": 0, "cost": None, "tokens": 0}


def _case_complete(board):
    board.store(1, ("2026-12-16T10:00", PRICED))
    board.sync()
    return {"availability": "ok", "participation": "participating", "codes": set(),
            "calls": 1, "tokens": 1900}


def _case_some_unpriced(board):
    board.store(1, ("2026-12-16T10:00", PRICED), ("2026-12-16T10:30", UNPRICED))
    board.sync()
    return {"availability": "partial", "participation": "participating", "calls": 2,
            "codes": {"antigravity_priced_subset", "antigravity_verified_subset"},
            "tokens": 1900}


def _case_none_priced(board):
    board.store(1, ("2026-12-16T10:30", UNPRICED))
    board.sync()
    return {"availability": "partial", "participation": "participating", "calls": 1,
            "codes": {"antigravity_cost_unavailable", "antigravity_tokens_unavailable"},
            "cost": None, "tokens": None}


def _case_incomplete_with_calls(board):
    board.store(1, ("2026-12-16T10:00", PRICED))
    (board.root / "conversations" / f"{accounting.B.native_id(9)}.pb").write_bytes(b"x")
    board.sync()
    return {"availability": "partial", "participation": "participating", "calls": 1,
            "codes": {"antigravity_coverage_incomplete"}, "tokens": 1900}


def _case_incomplete_without_calls(board):
    (board.root / "conversations").mkdir(parents=True)
    (board.root / "conversations" / f"{accounting.B.native_id(9)}.pb").write_bytes(b"x")
    board.sync()
    return {"availability": "partial", "participation": "participating", "calls": 0,
            "has_data": False, "codes": {"antigravity_coverage_incomplete"}, "cost": None,
            "tokens": 0}


def _case_quota_alone(board):
    board.quota("2026-12-16T11:55", {"gemini-5h": 21.5})
    return {"availability": "ok", "participation": "participating", "has_data": True,
            "codes": {"antigravity_store_absent"}, "calls": 0}


def _case_never_read(board):
    (board.root / "conversations").mkdir(parents=True)
    return {"availability": "unavailable", "participation": "unread", "has_data": False,
            "codes": {"antigravity_not_read"}, "unsettled": True}


def _case_never_read_with_quota(board):
    (board.root / "conversations").mkdir(parents=True)
    board.quota("2026-12-16T11:55", {"gemini-5h": 21.5})
    return {"availability": "partial", "participation": "participating", "has_data": True,
            "codes": {"antigravity_not_read"}, "unsettled": True}


def _case_first_read_pending(board):
    (board.root / "conversations").mkdir(parents=True)
    board.view = dataclasses.replace(board.view, first_attempt_done=False)
    return {"availability": "partial", "participation": "unread", "has_data": False,
            "codes": set(), "unsettled": True, "version": "hydrating:antigravity"}


def _case_not_admitted(board):
    (board.root / "conversations").mkdir(parents=True)
    board.monkeypatch.setattr(sys.modules["_cctally_db"], "accounting_admits_antigravity",
                              lambda _conn: False)
    return {"availability": "unavailable", "participation": "unread", "has_data": False,
            "codes": {"antigravity_unavailable"}}


def _case_budget_alone(board):
    board.config["budget"] = {"antigravity": {
        "amount_usd": 5.0, "period": "calendar-month", "alert_thresholds": [90],
        "alerts_enabled": True}}
    return {"availability": "ok", "participation": "participating", "has_data": False,
            "codes": {"antigravity_store_absent"}, "calls": 0}


AVAILABILITY_CASES = [value for name, value in sorted(globals().items())
                      if name.startswith("_case_")]


@pytest.mark.parametrize("case", AVAILABILITY_CASES,
                         ids=lambda case: case.__name__[len("_case_"):])
def test_availability_and_incompleteness_table(board, case):
    """Detects a zero shown for a cost nobody could price, a "no data" tab
    for a store that was never read, a partial figure shown as complete, and
    a user without Antigravity who would see All change (§6.5, §6.7, §6.9)."""
    expected = case(board)
    built = board.build()
    state = built.state
    assert (state.availability, state.participation, _codes(state), built.unsettled) == (
        expected["availability"], expected["participation"], expected["codes"],
        expected.get("unsettled", False))
    assert built.has_data is expected.get("has_data", True)
    if "version" in expected:
        assert state.data_version == expected["version"]
    if "calls" in expected:
        hero = state.data["hero"]
        assert hero["calls"] == expected["calls"]
        if "cost" in expected:
            assert hero["cost_usd"] is expected["cost"]
        if "tokens" in expected:
            assert hero["total_tokens"] == expected["tokens"]
        assert state.aggregate_scope["range"]["start_at"] == "2026-11-17T05:00:00Z"
        assert hero["period"] == {
            "kind": "calendar_week", "label": "Antigravity calendar week",
            "start_at": "2026-12-14T05:00:00Z", "end_at": "2026-12-21T05:00:00Z"}
    elif state.data is not None:
        assert state.data["hero"] is None and state.data["periods"] is None
        assert state.data["quota"]["sets"]
    if state.data is not None:
        quota = state.data["quota"]
        assert (quota["installation_state"], bool(quota["message"])) == (
            ("current", False) if quota["sets"]
            else ("app_ide_only" if board.root.exists() else "integration_not_installed", True))
    if state.availability in ("ok", "partial") and state.data is not None:
        assert state.capabilities["trend"].semantics == "spend-not-attributed-to-quota"
        assert state.capabilities["conversations"].status == "deferred"
        assert state.capabilities["blocks"].status == (
            "derived" if quota["sets"] else "unavailable")


def test_failure_and_hold_table(board):
    """Detects a tab that goes blank, or silently keeps an old total as if it
    were current, after a failed or interrupted read, and one that recovers
    before anything was read again (§6.8)."""
    board.store(1, ("2026-12-16T10:00", PRICED))
    board.sync()
    good = board.build()
    assert good.state.freshness == "fresh" and good.held is not None
    figures = _figures(good.state.data["hero"])

    def shown(built):
        state = built.state
        return (state.availability, state.freshness, _codes(state),
                None if state.data is None or state.data["hero"] is None
                else _figures(state.data["hero"]) == figures)

    failed = dataclasses.replace(board.view, last_attempt="failed")
    contended = dataclasses.replace(board.view, last_attempt="contended")
    # A settled store: unread changes may exist after a failed attempt.
    assert shown(board.build(view=failed)) == ("partial", "stale", {"source_ingest_failed"}, True)
    assert shown(board.build(view=contended)) == (
        "partial", "stale", {"source_ingest_contended"}, True)

    # Unsettled: the held generation, and nothing at all without one.
    board.store(2, ("2026-12-16T11:00", PRICED))
    accounting._interrupted(board.world, board.monkeypatch)
    held = board.build(good.held)
    assert shown(held) == ("ok", "fresh", set(), True)
    assert held.unsettled and held.held is good.held
    assert held.accounting_key == good.accounting_key
    assert held.state.last_success_at == good.state.last_success_at
    assert shown(board.build(good.held, view=failed)) == (
        "partial", "stale", {"source_ingest_failed"}, True)
    pending = dataclasses.replace(board.view, first_attempt_done=False)
    waiting = board.build(view=pending)
    assert shown(waiting) == ("partial", "stale", set(), None)
    assert waiting.state.participation == "participating", "retained data is never unread"
    lost = board.build(view=failed)
    assert shown(lost) == ("unavailable", "stale",
                           {"source_ingest_failed", "antigravity_not_read"}, None)
    assert "cctally cache-sync --source antigravity" in " ".join(
        warning.message for warning in lost.state.warnings)
    assert shown(board.build(view=board.module.DISABLED_VIEW))[2] == {"antigravity_not_read"}
    serving = importlib.import_module("_cctally_read_model_serving")
    session_key = good.state.data["sessions"]["rows"][0]["key"]
    with pytest.raises(serving.SourceRebuilding):
        board.detail("session", session_key)

    # The read itself fails: held and stale, and the next build reads again.
    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    with board.monkeypatch.context() as patch:
        patch.setattr(board.world.ingest, "settled_read", broken)
        unread = board.build(good.held)
    assert unread.read_failed and shown(unread)[1] == "stale" and shown(unread)[3] is True

    # Only a settled read ends the hold, and it shows the new call.
    board.sync()
    after = board.build(good.held)
    assert not after.unsettled and after.held is not good.held
    assert after.state.data["hero"]["calls"] == 2
    assert board.detail("session", session_key)["calls"] == 1
    with pytest.raises(KeyError):
        board.detail("session", "session:unknown")
    with pytest.raises(serving.SourceRebuilding):
        # cache.db cannot be opened: "try again", not a server error.
        board.detail("session", session_key, cache_conn=None)


def test_check_finishes_only_on_a_settled_read(board):
    """Detects a click on "sync" that reports success while the total on
    screen does not include what that check read (§6.10)."""
    CheckOutcome = board.module.CheckOutcome
    board.store(1, ("2026-12-16T10:00", PRICED))
    walk = board.sync().walk_seq

    def result(check, *, prior=None, **view):
        return _plain(board.build(
            prior_sync=prior,
            view=dataclasses.replace(board.view, check=check, **view)).state.sync)

    done = {"finished_id": 1, "status": "ok", "warnings": []}
    assert result(None) == {"finished_id": 0, "status": None, "warnings": []}
    assert result(CheckOutcome(1, walk, True)) == done
    assert result(CheckOutcome(1, None, True)) == done, "no sync was needed"
    # A walk this read does not show yet: the id stays where it was.
    assert result(CheckOutcome(2, walk + 1, True), prior=done) == done
    assert result(CheckOutcome(2, walk + 1, True), prior=done, last_attempt="failed") == {
        "finished_id": 2, "status": "failed", "warnings": ["source_ingest_failed"]}
    # An attempt that raised has no walk; the settled store is older news.
    assert result(CheckOutcome(2, None, False, ("source_ingest_contended",)), prior=done,
                  last_attempt="contended") == {
        "finished_id": 2, "status": "failed", "warnings": ["source_ingest_contended"]}
    # A settled store with an incomplete walk.
    os.chmod(board.root / "conversations" / f"{accounting.B.native_id(1)}.db", 0)
    walk = board.sync().walk_seq
    os.chmod(board.root / "conversations" / f"{accounting.B.native_id(1)}.db", 0o600)
    assert result(CheckOutcome(3, walk, True), prior=done)["status"] == "incomplete"


MEMO_CASES = {
    "nothing": lambda board: {},
    "walk": lambda board: board.sync() and {},
    "witness_log": lambda board: (board.world.ingest.witness_path(
        board.world.app_dir).open("a").write("\n") and {}) or {},
    "budget": lambda board: {"raw_config": {**board.config, "budget": {"antigravity": {
        "amount_usd": 7.0, "period": "calendar-week"}}}},
    "zone": lambda board: {"display_tz_name": "Asia/Tokyo"},
    "week_start": lambda board: {"week_start_idx": 6},
    "local_day": lambda board: {"now_utc": AS_OF + dt.timedelta(days=1)},
    "range_start": lambda board: {"range_start": RANGE_START + dt.timedelta(days=9)},
    "project_identity": lambda board: importlib.import_module(
        "_lib_snapshot_cache").bump_generation() and {} or {},
    "pricing": lambda board: board.monkeypatch.setattr(
        sys.modules["_lib_pricing"], "antigravity_accounting_identity", lambda: "new") or {},
    "eligible_call": lambda board: {"now_utc": _at("2026-12-16T13:00")},
    "unreadable": lambda board: board.monkeypatch.setattr(
        board.module, "_witness_identity", lambda _ctx: None) or {},
}


@pytest.mark.parametrize("case", MEMO_CASES)
def test_memo_refuses_each_changed_input(board, case):
    """Detects a panel that keeps its old figure after one of its inputs
    changed: a renamed project, a new day, a future-dated call whose time
    came, a budget edit or a new price (§6.4)."""
    board.store(1, ("2026-12-16T10:00", PRICED))
    board.store(4, ("2026-12-16T13:00", PRICED))
    board.sync()
    first = board.build()
    assert first.state.data["hero"]["calls"] == 1
    assert first.next_due <= _at("2026-12-16T13:00")
    again = board.build(first.held)
    assert again.held is first.held and again.accounting_key == first.accounting_key
    assert again.state.data_version == first.state.data_version
    fields = MEMO_CASES[case](board)
    changed = board.build(first.held, **fields)
    assert (changed.held is first.held) == (case == "nothing")
    assert (changed.accounting_key == first.accounting_key) == (case == "nothing")
    if case == "eligible_call":
        assert changed.state.data["hero"]["calls"] == 2


def test_multiple_identities_are_never_merged(board):
    """Detects one percentage shown for two profiles or accounts, and an
    account address in what the browser receives (§6.6, R8)."""
    other = "/home/other/.gemini/antigravity-cli"
    board.quota("2026-12-16T11:50", {"gemini-5h": 20.0, "gemini-weekly": 5.0})
    board.quota("2026-12-16T11:55", {"gemini-5h": 60.0, "gemini-weekly": 9.0},
                email="beta@example.invalid")
    board.quota("2026-12-16T11:56", {"gemini-5h": 80.0, "gemini-weekly": 7.0}, profile=other)
    built = board.build()
    quota = _plain(built.state.data["quota"])
    order = [(w["profileKey"], w["accountKey"]) for w in board.cli(
        "antigravity", "quota", "statusline", "--no-sync", "--bucket", "gemini-5h")["windows"]]
    assert [(one["profile_key"], one["account_key"]) for one in quota["sets"]] == order
    shown = {(one["profile_key"], one["account_key"]): one["windows"][0]["used_percent"]
             for one in quota["sets"]}
    assert sorted(shown.values()) == pytest.approx([20.0, 60.0, 80.0])
    assert len({one["label"] for one in quota["sets"]}) == 3
    assert len({row["key"] for row in quota["forecasts"]}) == 12
    assert "example.invalid" not in json.dumps(_plain(built.state.data))
    assert "used_percent" not in quota and "used_percent" not in built.state.data["hero"]


def test_expired_reading_is_not_current(board):
    """Detects yesterday's percentage shown as today's after its window
    reset, and a stale or ambiguous reading that keeps claiming a reset
    (§6.6)."""
    board.quota("2026-12-16T11:55", {"gemini-5h": 88.0, "gemini-weekly": 9.0})
    built = board.build()

    def window(built, index=0):
        return _plain(built.state.data["quota"]["sets"][0]["windows"][index])

    def refreshed(when):
        with board.context(now_utc=_at(when)) as ctx:
            return board.module.refresh_antigravity_live(ctx, built, worker=board.view)

    five = window(built)
    assert (five["used_percent"], five["resets_at"], five["freshness"]["state"]) == (
        88.0, "2026-12-16T14:00:00Z", "fresh")
    assert built.next_due == _at("2026-12-16T12:25:01"), "when the reading goes stale"

    stale = refreshed("2026-12-16T12:30")
    assert window(stale)["used_percent"] == 88.0
    assert window(stale)["freshness"]["state"] == "stale"
    assert window(stale, 1)["freshness"]["state"] == "fresh"
    assert stale.state.data["quota"]["installation_state"] == "current"
    assert stale.next_due == _at("2026-12-16T12:55:01")
    assert stale.held is built.held and stale.state.data_version != built.state.data_version

    ended = refreshed("2026-12-16T14:00")
    five = window(ended)
    assert (five["used_percent"], five["resets_at"], five["current"]) == (None, None, False)
    assert five["reading"] == {"used_percent": 88.0, "resets_at": "2026-12-16T14:00:00Z",
                               "captured_at": "2026-12-16T11:55:00Z"}
    assert window(ended, 1)["used_percent"] == pytest.approx(9.0)
    (forecast,) = [row for row in ended.state.data["quota"]["forecasts"]
                   if row["bucket_id"] == "gemini-5h"]
    assert (forecast["status"], forecast["reason"]) == ("withheld", "cycle_ended")
    assert ended.state.data["quota"]["installation_state"] == "stale"
    assert ended.state.domain_freshness["quota"] == "stale"
    assert ended.state.domain_freshness["hero"] == "fresh"

    # Resets that cannot be told apart withhold the reset and everything
    # drawn from its cycle.
    board.quota("2026-12-16T11:58", {"gemini-5h": 90.0}, resets={
        "gemini-5h": _at("2026-12-16T14:30")})
    unclear = board.build()
    five = window(unclear)
    assert (five["state"], five["used_percent"], five["resets_at"]) == (
        "reset_ambiguous", 90.0, None)
    quota = unclear.state.data["quota"]
    assert not [row for row in quota["blocks"]["rows"]] and len(quota["blocks"]["withheld"]) == 2
    assert [row["reason"] for row in quota["forecasts"]
            if row["bucket_id"] == "gemini-5h"] == ["reset_ambiguous"]


# ── quota weeks (#1267) ───────────────────────────────────────────────────

WEEKS_SINCE = AS_OF - dt.timedelta(weeks=12)


def _weeks_board(base, monkeypatch) -> Board:
    """Both weekly limits with thirteen Gemini weeks that start in the last
    twelve calendar ones, two of them divided by a reset, one week before
    that, a gap, and a call of a model that no limit names."""
    board = Board(base, monkeypatch)
    older = [(f"{day}T00:00", "g") for day in (
        "09-24", "09-30", "10-07", "10-14", "10-21", "10-28", "11-04", "11-18")]
    board.store(1, *((f"2026-{at}", accounting._WKS_MODELS[model]) for at, model in (
        *older, *accounting._WKS_CALLS, ("12-14T00:00", "g"))))
    board.sync()
    for at, bucket, reset, used in (*accounting._WKS_QUOTA, *(
            (at, "gemini-weekly", "12-17T15:00", used) for at, used in (
                ("12-12T10:00", 40.0), ("12-12T11:00", 39.5), ("12-13T10:00", 5.0),
                ("12-13T10:20", 5.0), ("12-13T10:40", 5.3), ("12-15T01:00", 12.2)))):
        board.quota(f"2026-{at}", {bucket: used}, resets={bucket: _at(f"2026-{reset}")})
    return board


def _cli_weeks(board, *argv) -> dict:
    """The command's own rows, by section and start, as the page names them."""
    report = board.cli("antigravity", "weekly", *argv)
    return {section["label"]: (section["state"], {
        row["weekStartAt"]: (
            row["week"], row["weekEndAt"], row["resetsAt"], row["weekSource"],
            row["usedPct"], row["dollarsPerPercent"], row["dollarsPerPercentWithheldReason"],
            row["figuresWithheldReason"], _cli_figures(row))
        for row in report["weekly"] if row["section"] == section["key"]})
        for section in report["sections"]}


def _shown_weeks(weekly) -> dict:
    return {limit["label"]: (limit["state"], {
        row["start_at"]: (
            row["label"], row["end_at"], row["resets_at"], row["week_source"],
            row["used_percent"], row["dollars_per_percent"],
            row["dollars_per_percent_withheld_reason"], row["figures_withheld_reason"],
            _figures(row))
        for row in weekly["rows"] if row["limit_key"] == limit["key"]})
        for limit in weekly["limits"]}


def test_weekly_rows_equal_the_command(tmp_path, monkeypatch):
    """Detects a Weekly view whose dates, percent or cost differ from
    `antigravity weekly`, a first week cut short, more than twelve weeks, and
    usage that is in no row and that no line names (D2, D3)."""
    board = _weeks_board(tmp_path, monkeypatch)
    weekly = _plain(board.build().state.data["weekly"])
    command = {label: (state, dict(sorted(
        (start, row) for start, row in rows.items()
        if start >= WEEKS_SINCE.isoformat())[-12:]))
        for label, (state, rows) in _cli_weeks(
            board, "--since", "2026-09-01", "--tz", ZONE).items()}
    assert _shown_weeks(weekly) == command
    gemini, third = (command[limit["label"]][1] for limit in weekly["limits"])
    assert (len(gemini), min(gemini), len(third)) == (12, "2026-10-06T09:00:00Z", 2)
    starts = [[row["start_at"] for row in weekly["rows"] if row["limit_key"] == limit["key"]]
              for limit in weekly["limits"]]
    assert all(one == sorted(one, reverse=True) for one in starts), "newest first"
    assert len({row["key"] for row in weekly["rows"]}) == 14
    assert [row["start_at"] for row in weekly["rows"] if row["is_current"]] == [
        max(gemini), max(third)]
    assert [(limit["pool_id"], limit["message"], limit["population_start_at"],
             limit["outside"] and limit["outside"]["calls"]) for limit in weekly["limits"]] == [
        ("gemini-weekly", None, min(gemini), 1), ("3p-weekly", None, min(third), None)]
    assert [(one["pool_id"], one["reason"], one["calls"]) for one in weekly["unassigned"]] == [
        (None, "unidentified_model", 1)]
    # Every call but the two of the weeks that were left out.
    assert weekly["totals"]["calls"] == 16
    assert weekly["coverage"]["complete"] is True
    assert board.build().state.capabilities["weekly"].semantics == "quota-week"


def test_weekly_follows_the_quota_over_held_accounting(tmp_path, monkeypatch):
    """Detects a Weekly view that keeps its old percent or its old weeks when
    only the quota changed, also while a store is half read, in a page that
    never syncs, and on a refresh for the clock alone (D4)."""
    board = _weeks_board(tmp_path, monkeypatch)
    first = board.build()

    def newest(built):
        return [(row["start_at"], row["used_percent"] and round(row["used_percent"], 6),
                 row["calls"]) for row in built.state.data["weekly"]["rows"]
                if row["is_current"]]
    gemini, third = "2026-12-13T10:00:00Z", "2026-12-12T00:00:00Z"
    assert newest(first) == [(gemini, 12.2, 1), (third, 2.0, 1)]
    board.store(2, ("2026-12-16T11:00", PRICED))
    accounting._interrupted(board.world, monkeypatch)
    for at, used in (("2026-12-16T11:30", 14.0), ("2026-12-16T11:40", 14.1)):
        board.quota(at, {"gemini-weekly": used},
                    resets={"gemini-weekly": _at("2026-12-17T15:00")})
    held = board.build(first.held)
    assert held.held is first.held and newest(held) == [(gemini, 14.1, 1), (third, 2.0, 1)]
    assert held.state.data_version != first.state.data_version
    with board.context() as ctx:
        again = board.module.refresh_antigravity_live(ctx, first, worker=board.view)
    assert again.state.data["weekly"] == held.state.data["weekly"]
    board.sync()
    unsynced = board.build(view=board.module.DISABLED_VIEW)
    assert newest(unsynced) == [(gemini, 14.1, 2), (third, 2.0, 1)]


def _weekly_pending(patch):
    patch.setattr(importlib.import_module("_cctally_antigravity_quota").AR,
                  "resets_pending", lambda _conn: True)


def _weekly_unreadable(patch):
    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    patch.setattr(importlib.import_module("_cctally_antigravity_weeks"),
                  "read_weekly_limits", broken)


@pytest.mark.parametrize("breaks, state, outside, unassigned", [
    (_weekly_pending, "pending", [15, 2], [(None, "unidentified_model", 1)]),
    (_weekly_unreadable, "unreadable", [None, None], [
        ("gemini-weekly", "quota_unreadable", 15), ("3p-weekly", "quota_unreadable", 2),
        (None, "unidentified_model", 1)]),
])
def test_weekly_without_its_weeks_says_why(
        tmp_path, monkeypatch, breaks, state, outside, unassigned):
    """Detects guessed or calendar weeks, or usage that disappears, while
    resets are looked for or the quota cannot be read (D6)."""
    board = _weeks_board(tmp_path, monkeypatch)
    fine = board.build()
    with monkeypatch.context() as patch:
        breaks(patch)
        built = board.build(fine.held)
    weekly = _plain(built.state.data["weekly"])
    assert weekly["rows"] == [] and weekly["totals"]["calls"] == 18
    assert [(limit["state"], bool(limit["message"]), limit["population_start_at"],
             limit["outside"] and limit["outside"]["calls"])
            for limit in weekly["limits"]] == [
        (state, True, "2026-09-23T12:00:00Z", calls) for calls in outside]
    assert [(one["pool_id"], one["reason"], one["calls"])
            for one in weekly["unassigned"]] == unassigned
    assert built.state.data["hero"] == fine.state.data["hero"]
    assert built.read_failed == (state == "unreadable"), "it is read again"


def test_weekly_without_quota_or_without_a_finished_read(board):
    """Detects an empty Weekly view for a user who has usage and no quota
    history, or whose only calls are older than the other panels show, and a
    zero where nothing was read yet (D6, D13a)."""
    (board.root / "conversations").mkdir(parents=True)
    board.quota("2026-12-16T11:00", {"3p-weekly": 5.0})
    assert board.build().state.data["weekly"] is None
    board.store(5, ("2026-11-04T10:00", PRICED))
    board.sync()
    weekly = _plain(board.build().state.data["weekly"])
    (week,) = [row for row in weekly["rows"] if row["week_source"] == "calendar"]
    assert (week["label"], week["start_at"], week["end_at"], week["calls"], week["cost_usd"],
            week["used_percent"]) == (
        "2026-11-02", "2026-11-02T05:00:00Z", "2026-11-09T05:00:00Z", 1, None, None)
    gemini, third = weekly["limits"]
    assert gemini["state"] == "no_history" and gemini["message"]
    # A recorded week that nobody used: known percent, no cost of zero.
    (row,) = [row for row in weekly["rows"] if row["limit_key"] == third["key"]]
    assert (row["calls"], row["cost_usd"], f"{row['used_percent']:.1f}") == (0, None, "5.0")


def test_old_usage_alone_reaches_the_page(board):
    """Detects an All tab that hides Antigravity weeks because every other
    panel is empty: the source is then neutral, and its weeks are sent (D13a)."""
    board.store(5, ("2026-11-04T10:00", PRICED))
    board.sync()
    frame = board.frame()
    state = frame.source_bundle.sources["antigravity"]
    assert (state.participation, state.data["hero"]["calls"]) == ("neutral", 0)
    envelope = board.world.ns["snapshot_to_envelope"](frame, now_utc=AS_OF)
    weekly = envelope["sources"]["antigravity"]["data"]["weekly"]
    assert [row["label"] for row in weekly["rows"]] == ["2026-11-02"]
    # A limit that nobody used does not speak of calendar weeks it has not.
    assert [bool(limit["message"]) for limit in weekly["limits"]] == [True, False]


# ── mid-window resets (#1260) ─────────────────────────────────────────────

def _reference_board(base, monkeypatch, **kwargs):
    """The board over the plan's reference table, as of its last reading."""
    store = accounting.agr_reference_store(base, monkeypatch, accounting=False, **kwargs)
    board = Board(base, monkeypatch, world=store.world)
    board.now = accounting.agr_at(80)
    return board, store


def test_a_window_with_resets_is_shown_in_its_parts(tmp_path, monkeypatch):
    """Detects a page that shows the percent from before a reset as current,
    hides what was used before it, offers an earlier part that does not open,
    or shows a 5-hour window without the credit and the week that started
    again during it (#1260). The numbers are the plan's reference table."""
    board, store = _reference_board(tmp_path, monkeypatch)
    lds = importlib.import_module("_lib_dashboard_sources")
    T = accounting._agr_wire
    quota = _plain(board.build().state.data["quota"])

    def part(index, count, opened, start, end, peak):
        return {"index": index, "count": count, "opened_by": opened, "start_at": T(start),
                "end_at": T(end), "peak_percent": pytest.approx(peak)}
    current = {"gemini-weekly": part(1, 2, "partial", 20, 680, 5.8),
               "gemini-5h": part(1, 2, "zero", 20, 200, 1.2),
               "3p-weekly": part(0, 1, "moved", 20, 5760, 1.1)}
    (one,) = quota["sets"]
    windows = {w["bucket_id"]: w for w in one["windows"]}
    assert {bucket: w["used_percent"] for bucket, w in windows.items()} == {
        "gemini-weekly": pytest.approx(5.8), "gemini-5h": pytest.approx(1.2),
        "3p-weekly": pytest.approx(1.1), "3p-5h": None}
    assert {b: w["segment"] for b, w in windows.items() if "segment" in w} == current
    forecasts = {row["bucket_id"]: row for row in quota["forecasts"]}
    assert {b: (row["rate_percent_per_hour"], row["projected_percent"], row["segment"])
            for b, row in forecasts.items() if b in current} == {
        "gemini-weekly": (pytest.approx(2.0), pytest.approx(25.8), current["gemini-weekly"]),
        "gemini-5h": (pytest.approx(1.2), pytest.approx(3.6), current["gemini-5h"]),
        "3p-weekly": (pytest.approx(1.1), pytest.approx(100.0), current["3p-weekly"])}

    index = quota["milestone_index"]
    assert [(row["bucket_id"], row["segment"], row["start_at"], row["end_at"],
             row["reset_at"], row["current"]) for row in index] == [
        ("gemini-weekly", part(0, 2, None, -9400, 20, 30.0), T(-9400), T(20), T(680), False),
        ("gemini-weekly", current["gemini-weekly"], T(20), T(680), T(680), True),
        ("3p-weekly", part(0, 1, None, 1440 - 10080, 20, 50.0), T(1440 - 10080), T(20),
         T(1440), False),
        ("3p-weekly", current["3p-weekly"], T(20), T(5760), T(5760), True)]
    # A part that no reset opened keeps the address its window always had.
    assert index[0]["key"] == lds.dashboard_resource_key(
        "milestones", "antigravity", *store.identity("gemini-weekly"),
        store.AQ._floor_ms(accounting.agr_at(680)))
    assert len({row["key"] for row in index}) == 4
    assert [row["window_key"] for row in index] == [
        windows[row["bucket_id"]]["key"] for row in index]
    details = [_plain(board.detail("milestones", row["key"])) for row in index]
    assert [[m["percent"] for m in one["milestones"]] for one in details] == [
        list(range(1, 31)), [4, 5], list(range(1, 51)), [1]]
    assert [one["segment"] for one in details] == [row["segment"] for row in index]
    assert quota["milestones"] == [
        {name: value for name, value in details[n].items() if name != "source"}
        for n in (1, 3)]

    rows = quota["blocks"]["rows"]
    assert [(row["reset_at"], row.get("credits"), row.get("crossed_seven_day_reset"))
            for row in rows] == [
        (T(200), [{"credited_at": T(20), "prior_percent": pytest.approx(5.0),
                   "post_percent": 0.0}], True),
        (T(-100), None, None), (T(-400), None, None)]
    block = _plain(board.detail("block", rows[0]["key"]))
    assert (block["credits"], block["crossed_seven_day_reset"]) == (rows[0]["credits"], True)
    assert [(m["segment"], m["percent"]) for m in block["milestones"]] == [
        *((0, percent) for percent in range(1, 7)), (1, 1)]


def test_a_correction_reaches_the_page(tmp_path, monkeypatch):
    """Detects a page that goes on showing a reset the user removed, because
    no new reading came (#1260)."""
    import _cctally_antigravity_resets as AR
    board, store = _reference_board(tmp_path, monkeypatch)
    lds = importlib.import_module("_lib_dashboard_sources")

    def seen():
        with board.context() as ctx:
            digest = lds.antigravity_stats_digest(ctx.stats_conn)
        state = board.build().state
        return digest, state.data_version, [
            (row["bucket_id"], row["segment"]["index"])
            for row in state.data["quota"]["milestone_index"]
            if row["bucket_id"] == "gemini-weekly"]
    before = seen()
    assert before[2] == [("gemini-weekly", 0), ("gemini-weekly", 1)] and seen() == before
    identity = store.identity("gemini-weekly")
    with board.context() as ctx:
        (reset,) = AR.load_resets(ctx.stats_conn, identity)
    for revision, action, parts in ((1, "remove", before[2][:1]), (2, "restore", before[2])):
        store.append(AR.correction_op(identity, reset, action=action, revision=revision,
                                      at=accounting.agr_at(79)))
        store.ingest()
        after = seen()
        assert after[2] == parts
        assert after[0] != before[0] and (after[1] == before[1]) == (action == "restore")


def test_quota_waits_until_resets_were_looked_for(tmp_path, monkeypatch, serve):
    """Detects a page that shows a percent as current before cctally looked
    for resets in the history it holds, or that says there is no quota or an
    error at that moment (#1260)."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    board, store = _reference_board(tmp_path, monkeypatch)
    served = serve(board)
    quota = _plain(served.data)["quota"]
    paths = [DETAIL["milestones"] + quota["milestone_index"][0]["key"],
             DETAIL["block"] + quota["blocks"]["rows"][0]["key"]]
    assert [served.get(path)[0] for path in paths] == [200, 200]
    store.rebuild()
    served.refresh()
    state = served.frame.source_bundle.sources["antigravity"]
    quota = _plain(state.data)["quota"]
    assert (quota["installation_state"], quota["message"]) == (
        "resets_pending", store.AQ.PENDING_LINE)
    assert not (quota["sets"] or quota["forecasts"] or quota["milestones"]
                or quota["milestone_index"] or quota["blocks"]["rows"])
    assert state.participation == "participating", "it has quota, only not yet read"
    assert (state.capabilities["quota"].status, state.capabilities["quota"].semantics) == (
        "unavailable", "resets_pending")
    for path in paths:
        status, headers, body = served.raw(path)
        assert (status, headers.get("Retry-After")) == (503, "1")
        assert store.AQ.PENDING_LINE in body.decode("utf-8")
    for panel in ("forecast", "weekly"):
        status, body = served.share("antigravity", panel)
        assert status == 503, body
    for panel in ("blocks", "weekly"):
        status, body = served.share("all", panel)
        assert status == 200 and "being checked for earlier resets" in body
    store.ingest()
    served.refresh()
    assert _plain(served.data)["quota"]["sets"]
    assert [served.get(path)[0] for path in paths] == [200, 200]


def test_a_page_alone_looks_for_resets_itself(tmp_path, monkeypatch, serve):
    """Detects a page that says "Try again in a moment" without end after an
    update, because no other cctally process runs beside it, and one that
    keeps writing or rebuilding while the check cannot finish (#1260)."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    board, store = _reference_board(tmp_path, monkeypatch)
    served = serve(board)
    module = _worker_module()
    rig = Rig()
    monkeypatch.setattr(module, "_WORKER", rig.worker)
    rig.step(grant=False)
    served.refresh()
    rig.step(grant=False)
    assert rig.checks == [], "a page whose resets are known asks for nothing"

    def state():
        served.refresh()
        return _plain(served.data)["quota"]["installation_state"]
    store.rebuild()
    assert state() == "resets_pending"
    rig.check_runs = [False, sqlite3.OperationalError("disk I/O error"), True]
    before, started = rig.notified, rig.now
    for _second in range(20):
        rig.step(grant=False)
        served.refresh()            # every build asks again
        rig.now += 1
    assert [at - started for at in rig.checks] == [0, 2, 6, 14]
    assert rig.notified - before == 2, "only a check that ran asks for a build"

    worker = module.AntigravityIngestWorker(
        notify=rig._notify, clock=lambda: rig.now, ops=dataclasses.replace(
            rig.worker._ops, find_resets=module._StoreOps().find_resets))
    monkeypatch.setattr(module, "_WORKER", worker)
    assert state() == "resets_pending"
    worker.step(rig.now)
    assert state() == "current"
    assert _plain(served.data)["quota"]["sets"]


def test_a_shared_forecast_names_the_part_it_counts(tmp_path, monkeypatch, serve):
    """Detects a shared forecast that states the whole week as its period
    although the percent counts only since a reset (#1260)."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    board, _store = _reference_board(tmp_path, monkeypatch)
    served = serve(board)
    status, body = served.share("antigravity", "forecast")
    body = body.replace("\\", "")
    assert status == 200 and "25.8%" in body
    assert "2026-12-05" not in body, "the week began then, the count did not"
    assert "Gemini weekly is counted from its reset at 2026-12-12T10:20:00Z." in body
    assert body.count("is counted from its reset at") == 3


@pytest.mark.parametrize("second_account", [False, True], ids=["one-account", "two-accounts"])
def test_quota_alerts_are_listed_once_with_the_budget_alerts(
        tmp_path, monkeypatch, second_account):
    """Detects a delivered quota alert that the page never shows, one that a
    list of budget alerts pushes out although it is newer, one shown for a
    threshold that was only suppressed, a second alert after a reset taken for
    the first, and one that does not say whose it is (#1260)."""
    board, store = _reference_board(tmp_path, monkeypatch, second_account=second_account)
    AQ, at = store.AQ, accounting.agr_at
    weekly = store.identity("gemini-weekly")
    with board.context() as ctx:
        (component,) = AQ.antigravity_components(ctx.stats_conn, weekly, board.now)
        view = AQ.window_view(ctx.stats_conn, component, board.now)
    first, second = view.segments
    store.append(
        AQ._terminal_record(weekly, component, 5, "alerted", first.last, at(40)),
        AQ._terminal_record(weekly, component, 5, "alerted", second.last, at(60),
                            segment_key=second.key),
        AQ._terminal_record(weekly, component, 3, "suppressed_backfill", second.last, at(61),
                            segment_key=second.key))
    store.ingest()
    with board.context() as ctx:
        for threshold, minute in ((50, 50), (90, 70)):
            ctx.stats_conn.execute(
                "INSERT INTO budget_milestones (vendor, period_start_at, period, threshold,"
                " budget_usd, spent_usd, consumption_pct, crossed_at_utc, alerted_at) VALUES"
                " ('antigravity', '2026-12-01T00:00:00+00:00', 'calendar-month', ?, 20.0,"
                " 19.0, 95.0, ?, ?)", (threshold, accounting._agr_wire(minute),
                                       accounting._agr_wire(minute)))
        ctx.stats_conn.commit()
    state = board.build().state
    assert state.capabilities["alerts"].semantics == "budget-and-quota"
    rows = _plain(state.data["alerts"]["rows"])
    assert [(row["axis"], row["threshold"], row["alerted_at"]) for row in rows] == [
        ("antigravity_budget", 90, accounting._agr_wire(70)),
        ("quota", 5, accounting._agr_wire(60)), ("antigravity_budget", 50, accounting._agr_wire(50)),
        ("quota", 5, accounting._agr_wire(40))]
    assert len({row["id"] for row in rows}) == len({row["key"] for row in rows}) == 4
    ids = {row["id"] for row in rows if row["axis"] == "quota"}
    assert ids == {event["id"] for event in store.events("quota_threshold_event")
                   if event["payload"]["disposition"] == "alerted"}
    after, before = (row for row in rows if row["axis"] == "quota")
    assert (after["source"], after["pool_id"], after["bucket_id"], after["window_minutes"],
            after["percent"], after["resets_at"]) == (
        "antigravity", "gemini", "gemini-weekly", 10080, pytest.approx(5.8),
        accounting._agr_wire(680))
    assert after["segment"] == {"opened_by": "partial", "start_at": accounting._agr_wire(20)}
    assert "segment" not in before
    named = [name for name in after if name.lower().startswith("account")]
    assert sorted(named) == (["accountKey", "accountLabel", "account_key"]
                             if second_account else [])
    with board.context() as ctx:
        cut = board.module.antigravity_alert_rows(ctx.stats_conn, limit=2)
    assert [row["key"] for row in cut] == [row["key"] for row in rows[:2]]


def test_live_read_refusal_ends_the_build(board):
    """Detects a frame that shows an emptied quota area because the stats
    index was being rebuilt under the read (#1199)."""
    core = sys.modules["_cctally_core"]

    class Refused:
        in_transaction = False

        def execute(self, *_args):
            raise core.StatsReadInterrupted("maintenance")
    with pytest.raises(core.StatsReadInterrupted):
        board.build(stats_conn=Refused())


# ══ composition and publication (§6.4, §6.9) ══════════════════════════════

@pytest.fixture
def shown(board, monkeypatch):
    """The board as a dashboard that syncs shows it: a scripted worker, and
    how each frame got its Antigravity state."""
    board.noted = 0
    board.made: list = []

    def note():
        board.noted += 1
    monkeypatch.setattr(board.module, "worker_view", lambda: board.view)
    monkeypatch.setattr(board.module, "active_worker",
                        lambda: SimpleNamespace(note_unsettled=note))
    for name, label in (("build_antigravity_state", "build"),
                        ("refresh_antigravity_live", "live")):
        def spy(*args, _real=getattr(board.module, name), _label=label, **kwargs):
            board.made.append(_label)
            return _real(*args, **kwargs)
        monkeypatch.setattr(board.module, name, spy)
    return board


def _recomposed(frame):
    """The frame's Antigravity state, after checking that All is composed
    from exactly the three providers it carries."""
    lds = sys.modules["_lib_dashboard_sources"]
    sources = frame.source_bundle.sources
    composed = lds.compose_all_sources(
        sources["claude"], sources["codex"], sources["antigravity"])
    assert sources["all"].data_version == composed.data_version
    assert "composed" in sources["all"].data
    return sources["antigravity"]


@pytest.mark.parametrize("path", [
    "idle", "claude_frozen", "codex_frozen", "claude_walk_failed", "bundle_failed",
    "repair", "qa_failed", "qa_degraded"])
def test_every_recomposition_keeps_antigravity(shown, monkeypatch, path):
    """Detects Antigravity vanishing from the dashboard, or from All, on one
    of the frames that are not an ordinary rebuild (§6.8, §6.9)."""
    shown.store(1, ("2026-12-16T10:00", PRICED))
    shown.sync()
    first = shown.frame()
    before = _recomposed(first)
    assert before.data["hero"]["calls"] == 1
    serving = sys.modules["_cctally_read_model_serving"]
    tui = sys.modules["_cctally_tui"]
    dashboard = sys.modules["_cctally_dashboard"]
    if path == "idle":
        frame = shown.frame(5)
        assert frame.generated_at != first.generated_at
    elif path.endswith("_frozen"):
        provider = path.split("_")[0]
        state = dataclasses.replace(first.source_bundle.sources[provider], data_version="held")
        frame = serving._apply(first, {provider: serving.Freeze(provider, "t", state)})
        assert frame.source_bundle.sources[provider].data_version == "held"
    elif path == "claude_walk_failed":
        serving.note_walk_failed("claude", first, sync_error="sync-cache: x",
                                 prior_sync_at=None, coherent=True)
        try:
            frame = serving.retain_failed(first)
        finally:
            serving.forget_failed()
        assert frame.source_bundle.sources["claude"].freshness == "stale"
    elif path == "bundle_failed":
        shown.store(2, ("2026-12-16T11:00", PRICED))
        shown.sync()

        def broken(**_kwargs):
            raise RuntimeError("source bundle")
        monkeypatch.setattr(tui, "_tui_build_source_bundle", broken)
        tui._TUI_IDLE_VETO[0] = True
        frame = shown.frame(5)
        assert _recomposed(frame).data["hero"]["calls"] == 2, "it does not wait for the others"
        return
    elif path == "repair":
        bundle = tui._tui_repair_bundle(first, AS_OF, {})
        assert bundle.sources["antigravity"].data == before.data
        assert bundle.sources["antigravity"].freshness == "stale"
        assert "composed" in bundle.sources["all"].data
        return
    else:
        frame = dashboard._dashboard_apply_qa_state(
            first, "failed" if path == "qa_failed" else "forensics-degraded")
    assert _recomposed(frame) is before


IDLE_CASES = {
    # case: (what changes, seconds later, how the state was made, a new state)
    "nothing": (lambda board: None, 10, [], False),
    "a_minute": (lambda board: None, 61, ["live"], True),
    "a_call": (lambda board: (board.store(2, ("2026-12-16T11:00", PRICED)), board.sync()),
               10, ["build"], True),
    "a_reading": (lambda board: board.quota("2026-12-16T11:59", {"gemini-5h": 30.0}),
                  10, ["live"], True),
    "a_failed_attempt": (lambda board: setattr(board, "view", dataclasses.replace(
        board.view, last_attempt="failed")), 10, ["build"], True),
    "a_finished_check": (lambda board: setattr(board, "view", dataclasses.replace(
        board.view, check=board.module.CheckOutcome(1, None, True))), 10, ["build"], True),
    "the_day": (lambda board: None, 17 * 3600 + 1, ["build"], True),
    "the_project": (lambda board: importlib.import_module(
        "_lib_snapshot_cache").bump_generation(), 10, ["build"], True),
}


@pytest.mark.parametrize("case", IDLE_CASES)
def test_idle_inputs(shown, case):
    """Detects a dashboard that rebuilds Antigravity every few seconds while
    nothing changed, and one that keeps an old figure, percentage or warning
    after something did (§6.4, A5)."""
    change, seconds, made, replaced = IDLE_CASES[case]
    shown.store(1, ("2026-12-16T10:00", PRICED), ("2026-12-16T10:30", UNPRICED))
    shown.sync()
    shown.quota("2026-12-16T11:55", {"gemini-5h": 21.5, "gemini-weekly": 4.1})
    first = shown.frame()
    state = _recomposed(first)
    assert state.availability == "partial", "a mixed-model store may still idle"
    assert shown.made == ["build"]
    shown.made.clear()
    change(shown)
    frame = shown.frame(seconds)
    assert shown.made == made
    assert (_recomposed(frame) is not state) == replaced
    assert (frame.data_version != first.data_version) == (
        case in ("a_call", "a_reading", "the_day", "the_project"))
    assert shown.noted == 0


def test_an_unsettled_or_unread_store_is_asked_again(shown, monkeypatch):
    """Detects a tab stuck on a held or failed state because the dashboard
    went idle over it (§6.4, §6.8)."""
    shown.store(1, ("2026-12-16T10:00", PRICED))
    shown.sync()
    first = _recomposed(shown.frame())
    with monkeypatch.context() as patch:
        def broken(*_args, **_kwargs):
            raise RuntimeError("a defect in the builder")
        patch.setattr(shown.module, "build_antigravity_state", broken)
        patch.setattr(shown.module, "antigravity_inputs_key", lambda _ctx: None)
        frame = shown.frame(5)
        state = _recomposed(frame)
        assert (state.freshness, state.data) == ("stale", first.data)
        assert [frame.source_bundle.sources[one].availability for one in ("claude", "codex")] == [
            "empty", "empty"], "neither provider is touched"
        assert [w.code for w in state.warnings] == ["source_build_failed"]
    assert _recomposed(shown.frame(6)) is first
    shown.made.clear()
    shown.store(2, ("2026-12-16T11:00", PRICED))
    accounting._interrupted(shown.world, monkeypatch)
    for later in (7, 8):
        assert _recomposed(shown.frame(later)).data["hero"]["calls"] == 1
    assert shown.made == ["build", "build"] and shown.noted == 2
    shown.sync()
    assert _recomposed(shown.frame(9)).data["hero"]["calls"] == 2


def test_an_old_week_leaves_an_idle_page(shown):
    """Detects a week that stays on an open page after it passed the twelve
    weeks, or that leaves it only with the next call (D7)."""
    shown.store(1, ("2026-09-29T10:00", PRICED), ("2026-12-20T10:00", PRICED))
    shown.sync()
    passes = _at("2026-12-21T04:00")        # a Monday's midnight, twelve weeks on
    first = shown.frame(now=passes - dt.timedelta(seconds=20))
    state = _recomposed(first)
    assert [row["label"] for row in state.data["weekly"]["rows"]] == [
        "2026-12-14", "2026-09-28"]
    assert state.clock_data[shown.module.NEXT_DUE_KEY] - passes < dt.timedelta(seconds=1)
    shown.made.clear()
    frame = shown.frame(now=passes + dt.timedelta(seconds=1))
    after = _recomposed(frame)
    assert shown.made == ["live"]
    assert [row["label"] for row in after.data["weekly"]["rows"]] == ["2026-12-14"]
    assert after.data_version != state.data_version
    assert after.data["periods"] == state.data["periods"]


def test_the_terminal_interface_reads_no_antigravity(shown, monkeypatch):
    """Detects `cctally tui`, which shows Claude only, paying for this source
    on every refresh (§6.4)."""
    shown.store(1, ("2026-12-16T10:00", PRICED))
    shown.sync()
    monkeypatch.setattr(shown.module, "next_antigravity_build",
                        lambda _open: pytest.fail("the TUI built the source"))
    frame = shown.world.ns["_tui_build_snapshot"](now_utc=AS_OF, skip_sync=True)
    assert frame.source_bundle is None


def test_no_antigravity_costs_no_rebuild(shown):
    """Detects a dashboard without Antigravity that republishes for it, a
    changed All, or a change signal that refetches open details (§6.11)."""
    lds = sys.modules["_lib_dashboard_sources"]
    first = shown.frame()
    sources = first.source_bundle.sources
    assert sources["antigravity"].participation == "neutral"
    assert sources["all"] == lds.compose_all_state(sources["claude"], sources["codex"])
    later = shown.frame(90)
    assert later.source_bundle.sources["antigravity"] is sources["antigravity"]
    assert later.source_bundle.sources["all"].data_version == sources["all"].data_version
    assert later.data_version == first.data_version and ".g" not in first.data_version
    envelope = shown.world.ns["snapshot_to_envelope"](later, now_utc=AS_OF)
    assert envelope["default_source"] == "claude"
    assert "default_source_pending" not in envelope


def test_first_visit_source_and_next_due(shown):
    """Detects a user with only Antigravity who lands on an empty Claude tab,
    and a frame that keeps an expired percentage until something else
    happens (§6.9, §6.4)."""
    tui = sys.modules["_cctally_tui"]
    assert tui._tui_hydrating_source_bundle().default_source_pending
    (shown.root / "conversations").mkdir(parents=True)
    shown.view = dataclasses.replace(shown.view, first_attempt_done=False)
    bundle = shown.frame().source_bundle
    assert (bundle.default_source, bundle.default_source_pending) == ("claude", True)
    shown.view = dataclasses.replace(shown.view, first_attempt_done=True)
    bundle = shown.frame(1).source_bundle
    assert (bundle.default_source, bundle.default_source_pending) == ("claude", False)
    shown.quota("2026-12-16T11:55", {"gemini-5h": 21.5})
    frame = shown.frame(2)
    assert (frame.source_bundle.default_source,
            frame.source_bundle.default_source_pending) == ("antigravity", False)
    due = sys.modules["_cctally_dashboard"]._snapshot_next_due_at(frame, AS_OF.timestamp())
    assert due == _at("2026-12-16T12:25:01").timestamp()
    envelope = shown.world.ns["snapshot_to_envelope"](frame, now_utc=AS_OF)
    assert envelope["source_order"] == ["claude", "codex", "antigravity", "all"]
    assert envelope["sources"]["antigravity"]["sync"] == {
        "finished_id": 0, "status": None, "warnings": []}
    assert all("sync" not in envelope["sources"][one] for one in ("claude", "codex", "all"))
    assert envelope["sources"]["all"]["data"]["composed"]["alerts"] == {"rows": []}


# ══ the routes (§6.10) ════════════════════════════════════════════════════

DETAIL = {"session": "/api/source/antigravity/session/",
          "project": "/api/source/antigravity/project/",
          "block": "/api/source/antigravity/block/",
          "milestones": "/api/milestones/antigravity/week/"}


class Served:
    """The board's dashboard over HTTP, showing the board's newest frame."""

    def __init__(self, board, monkeypatch):
        self.board, ns = board, board.world.ns
        self.dash = sys.modules["_cctally_dashboard"]
        self.handler = ns["DashboardHTTPHandler"]
        self.saves: list = []
        monkeypatch.setenv("CCTALLY_AS_OF", AS_OF.strftime("%Y-%m-%dT%H:%M:%SZ"))
        monkeypatch.setattr(board.module, "worker_view", lambda: board.view)
        for name, value in {
                "hub": ns["SSEHub"](), "snapshot_ref": None, "static_dir": ns["STATIC_DIR"],
                "sync_lock": threading.Lock(), "no_sync": True,
                "run_sync_now": staticmethod(self.refresh),
                "run_sync_now_locked": staticmethod(self.refresh),
                "display_tz_pref_override": None, "cctally_host": "127.0.0.1",
                "cctally_expose_transcripts": False}.items():
            monkeypatch.setattr(self.handler, name, value, raising=False)
        real_save = self.dash.save_config

        def save(config):
            self.saves.append(config)
            return real_save(config)
        monkeypatch.setattr(self.dash, "save_config", save)
        self.refresh()
        self.server, self.thread, self.port = serve_dashboard(ns)

    def refresh(self):
        self.frame = self.board.frame()
        self.handler.snapshot_ref = self.board.world.ns["_SnapshotRef"](self.frame)
        return self.frame

    @property
    def data(self):
        return self.frame.source_bundle.sources["antigravity"].data

    def get(self, path):
        status, _headers, body = self.raw(path)
        return status, json.loads(body)

    def raw(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=PRESENCE_BACKSTOP_SECONDS)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def post(self, path, payload):
        return post_json(self.port, path, payload)

    def share(self, source, panel, *, template="recap", **options):
        status, body = self.post("/api/share/render", {
            "panel": panel, "template_id": f"{panel}-{template}", "source": source,
            "options": {"format": "md", "reveal_projects": False, **options}})
        return (status, body["body"] if status == 200 else body)


@pytest.fixture
def serve(monkeypatch):
    running: list = []

    def start(board):
        running.append(Served(board, monkeypatch))
        return running[-1]
    yield start
    for served in running:
        stop(served.server, served.thread)


def test_every_route_names_its_source(board, serve):
    """Detects an address that answers an Antigravity question with Claude's
    or Codex's data, and an unknown source answered as if it were one of
    them (§6.10)."""
    served = serve(board)
    unsupported = {"code": "source_capability_unavailable",
                   "error": "source capability unavailable"}
    missing = {"code": "source_resource_not_found", "error": "source resource not found"}
    refused = {"error": "Antigravity conversations aren't available here yet.",
               "code": "antigravity_conversations_unavailable"}
    for source in ("claude", "codex", "antigravity", "all", "gemini"):
        one = source in ("claude", "codex", "antigravity")
        for resource in ("session", "project"):
            assert served.get(f"/api/source/{source}/{resource}/{resource}:none") == (
                (404, missing) if one else (400, unsupported)), (source, resource)
        status, body = served.get(f"/api/milestones/{source}/week/milestones:none")
        if one and source != "claude":
            assert (status, body["code"]) == (404, "unknown_key"), source
        else:
            assert status == 400 and body == {"error": (
                "invalid cycle key" if source == "claude" else "invalid source")}
        for path in ("/api/conversations?source={}", "/api/conversations/facets?source={}",
                     "/api/conversation/search?q=x&source={}"):
            status, body = served.get(path.format(source))
            if source == "antigravity":
                assert (status, body) == (400, refused), path
            elif source in ("all", "gemini"):
                assert status == 400 and "invalid source" in body["error"], path
            else:
                assert body.get("code") != refused["code"], path
        status, body = served.get(f"/api/diagnosis?source={source}&window=last-7d&account=nobody")
        assert status == 400 and body["code"] == (
            "account_unresolved" if one else "invalid_selector"), source
    # A page on another machine learns nothing, not even which source it is.
    served.handler.cctally_host = "0.0.0.0"
    assert served.raw("/api/conversations?source=antigravity")[0] == 403


def test_details_over_http(tmp_path, monkeypatch, serve):
    """Detects an Antigravity detail that differs from the row it was opened
    from, one that answers another account's question, and a store between
    two reads reported as "not found" (§6.10)."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    board = _mixed_board(tmp_path, monkeypatch)
    served = serve(board)
    data = _plain(served.data)
    keys = {"session": data["sessions"]["rows"][0]["key"],
            "project": data["projects"]["rows"][0]["key"],
            "block": data["quota"]["blocks"]["rows"][0]["key"],
            "milestones": data["quota"]["milestones"][0]["key"]}
    for resource, key in keys.items():
        want = _plain(board.detail(resource, key, range_start=_range_start(served)))
        status, body = served.get(DETAIL[resource] + key)
        assert status == 200, body
        if resource != "milestones":
            # The page picks its view by this, so a missing one is a blank detail.
            want = {"detail_kind": f"antigravity_{resource}", **want}
        assert (body if resource == "milestones" else body["data"]) == json.loads(
            json.dumps(want))
        for account, status in (("unattributed", 200), ("a" * 32, 404)):
            assert served.get(f"{DETAIL[resource]}{key}?account={account}")[0] == status
    board.store(9, ("2026-12-16T11:00", PRICED))
    accounting._interrupted(board.world, monkeypatch)
    status, headers, _body = served.raw(DETAIL["session"] + keys["session"])
    assert (status, headers.get("Retry-After")) == (503, "1")
    assert served.get(DETAIL["block"] + keys["block"])[0] == 200, "quota is not accounting"


def _range_start(served):
    tui = sys.modules["_cctally_tui"]
    return tui._tui_common_source_range_start(
        served.frame.daily_panel, now_utc=AS_OF, display_tz=ZoneInfo(ZONE))


def test_alert_test_reaches_the_antigravity_axis(board, serve, monkeypatch):
    """Detects a test alert that cannot be sent for Antigravity's budget, or
    that arrives under another provider's name (§6.10)."""
    served = serve(board)
    sent: list = []
    monkeypatch.setitem(board.world.ns, "_dispatch_alert_notification",
                        lambda payload, **_kw: sent.append(payload) or "queued")
    status, body = served.post("/api/alerts/test",
                               {"axis": "antigravity_budget", "threshold": 90})
    assert status == 200, body
    assert body["alert"]["axis"] == "antigravity_budget" and body["dispatch"] == "queued"
    status, body = served.post("/api/alerts/test", {"axis": "gemini_budget"})
    assert status == 400 and "antigravity_budget" in body["error"]


# ── settings ──────────────────────────────────────────────────────────────

BUDGET = {"amount_usd": 0.01, "period": "calendar-month", "alert_thresholds": [50, 100],
          "alerts_enabled": False}


def test_combined_save_with_antigravity_alerts(tmp_path, monkeypatch, serve):
    """Detects a settings save that hangs on the lock it already holds, saves
    half of what was asked, or sets up a budget nobody chose (§6.10)."""
    board = Board(tmp_path, monkeypatch, {"budget": {"antigravity": BUDGET}})
    board.store(1, ("2026-12-16T10:00", PRICED))
    board.sync()
    served = serve(board)
    path = board.world.app_dir / "config.json"
    before = path.read_text()
    for budget, field in (
            ({"weekly_usd": 120, "antigravity": {"alerts_enabled": "yes"}},
             "budget.antigravity.alerts_enabled"),
            ({"weekly_usd": 120, "antigravity": True}, "budget.antigravity"),
            ({"weekly_usd": 120, "antigravity": {"amount_usd": 5}},
             "budget.antigravity.amount_usd"),
            ({"weekly_usd": -1, "antigravity": {"alerts_enabled": True}},
             "budget.weekly_usd")):
        status, body = served.post("/api/settings", {"budget": budget})
        assert (status, body["field"]) == (400, field), body
        assert path.read_text() == before and not served.saves
    status, body = served.post("/api/settings", {
        "display": {"tz": "UTC"},
        "budget": {"weekly_usd": 120, "antigravity": {"alerts_enabled": True}}})
    assert status == 200, body
    assert body["budget"]["antigravity"] == {**BUDGET, "alerts_enabled": True}
    saved = json.loads(path.read_text())
    assert len(served.saves) == 1
    assert saved["budget"] == {**saved["budget"], "weekly_usd": 120,
                               "antigravity": {**BUDGET, "alerts_enabled": True}}
    settings = board.world.ns["snapshot_to_envelope"](
        served.frame, now_utc=AS_OF)["alerts_settings"]
    assert (settings["antigravity_budget_configured"],
            settings["antigravity_budget_alerts_enabled"]) == (True, True)
    # Without an amount the switch has nothing to arm.
    path.write_text(json.dumps({"budget": {"weekly_usd": 100}}))
    status, body = served.post("/api/settings", {
        "budget": {"weekly_usd": 130, "antigravity": {"alerts_enabled": True}}})
    assert (status, body["field"]) == (400, "budget.antigravity")
    assert "cctally budget set <amount> --vendor antigravity" in body["error"]
    assert json.loads(path.read_text()) == {"budget": {"weekly_usd": 100}}


@pytest.mark.parametrize("store", ["settled", "held", "unknown"])
def test_enabling_alerts_reads_only_a_finished_store(tmp_path, monkeypatch, serve, store):
    """Detects a click that starts reading Antigravity's files, and a switch
    turned on while nobody knows what was already spent, which would later
    announce an old crossing as new (§6.10)."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    budget = {**BUDGET, "amount_usd": 0.008}
    board = Board(tmp_path, monkeypatch, {
        "display": {"tz": "utc"}, "budget": {"antigravity": budget}})
    board.store(1, ("2026-12-16T10:00", PRICED), ("2026-12-15T10:00", PRICED))
    if store != "unknown":
        board.sync()
    served = serve(board)
    if store == "held":
        board.store(2, ("2026-12-16T11:00", PRICED))
        accounting._interrupted(board.world, monkeypatch)
    ingest = sys.modules["_cctally_antigravity_ingest"]
    monkeypatch.setattr(ingest, "sync_antigravity_cache",
                        lambda *_a, **_k: pytest.fail("a request started an ingest"))
    status, body = served.post("/api/settings",
                               {"budget": {"antigravity": {"alerts_enabled": True}}})
    saved = json.loads((board.world.app_dir / "config.json").read_text())
    jr = importlib.import_module("_cctally_journal")
    jr.run_stats_ingest(mode="authoritative")
    with contextlib.closing(board.world.ns["open_db"]()) as conn:
        latched = conn.execute(
            "SELECT threshold, alerted_at FROM budget_milestones"
            " WHERE vendor = 'antigravity' ORDER BY threshold").fetchall()
    if store == "unknown":
        assert (status, body["code"]) == (409, "antigravity_not_read"), body
        assert "cctally cache-sync --source antigravity" in body["error"]
        assert saved["budget"]["antigravity"] == budget and not latched
        return
    assert status == 200, body
    assert saved["budget"]["antigravity"]["alerts_enabled"] is True
    assert [tuple(row) for row in latched] == [(50, None), (100, None)]
    # Switching it off, or saving it again, latches nothing more.
    again = served.post("/api/settings", {"budget": {"antigravity": {"alerts_enabled": True}}})
    assert again[0] == 200


# ── diagnosis ─────────────────────────────────────────────────────────────

def test_diagnosis_equals_the_command(tmp_path, monkeypatch, serve):
    """Detects a "where did it go" answer in the browser that differs from
    `cctally explain` over the same store, and a store between two reads
    explained from half its calls (§6.10)."""
    from test_620_s2_diagnosis_route import _run_bounded_in_process
    monkeypatch.setenv("TZ", "Etc/UTC")
    board = _mixed_board(tmp_path, monkeypatch)
    _run_bounded_in_process(monkeypatch, board.world.ns["_load_sibling"](
        "_cctally_diagnosis_sources"))
    served = serve(board)
    for source, query, argv in (
            ("antigravity", "window=this-week", ("--window", "this-week")),
            ("antigravity", "window=last-7d&account=unattributed",
             ("--window", "last-7d", "--account", "unattributed")),
            ("all", "window=this-week", ("--window", "this-week"))):
        code, want = _explain(board, "--source", source, *argv)
        status, got = served.get(f"/api/diagnosis?source={source}&{query}&reveal_projects=0")
        assert status == (503 if code == 3 else 200), got
        assert got == want, (source, query)
    assert got["windowBasis"] == "calendar" and len(got["results"]) == 3
    status, body = served.get("/api/diagnosis?source=antigravity&account=" + "a" * 32)
    assert (status, body["code"]) == (400, "account_unresolved")

    board.store(9, ("2026-12-16T11:00", PRICED))
    accounting._interrupted(board.world, monkeypatch)
    assert served.raw("/api/diagnosis?source=antigravity")[0] == 503
    status, body = served.get("/api/diagnosis?source=all&window=last-7d")
    assert [(one["source"], one["code"]) for one in body["results"]][2] == (
        "antigravity", "provider_unavailable")


def _explain(board, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = board.world.ns["main"](["explain", "--json", *argv])
    return code, json.loads(out.getvalue())


def test_diagnosis_without_antigravity_is_unchanged(board, serve, monkeypatch):
    """Detects an "all providers" answer that grows a third, empty provider
    for a user who has no Antigravity (§6.11)."""
    from test_620_s2_diagnosis_route import _run_bounded_in_process
    _run_bounded_in_process(monkeypatch, board.world.ns["_load_sibling"](
        "_cctally_diagnosis_sources"))
    served = serve(board)
    _status, body = served.get("/api/diagnosis?source=all&window=last-7d")
    assert [one["source"] for one in body["results"]] == ["claude", "codex"]
    assert "windowBasis" not in body


# ── share ─────────────────────────────────────────────────────────────────

SECRET_MODEL = "acme-internal-model-9"
SHARED = ("current-week", "forecast", "daily", "weekly", "monthly", "blocks", "sessions",
          "projects")


def _shared_board(base, monkeypatch) -> Board:
    """The mixed board with a model nobody published and a second account."""
    board = _mixed_board(base, monkeypatch)
    board.store(6, ("2026-12-16T09:00", SECRET_MODEL), workspace="/fixtures/board/gamma")
    board.sync()
    board.quota("2026-12-16T11:56", {"gemini-5h": 63.0, "gemini-weekly": 31.0},
                email="beta@example.invalid")
    return board


def test_shares_carry_their_figures_and_no_secret(tmp_path, monkeypatch, serve):
    """Detects a shared report that shows a folder, an account, a private
    model name or an identifier, that prints an unknown cost as $0.00, or
    that is missing for a panel the tab can show (§6.10); and a total shared
    without the board's word about a conversation it could not read (§6.7)."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    board = _shared_board(tmp_path, monkeypatch)
    (board.root / "conversations" / f"{accounting.B.native_id(7)}.db").write_bytes(
        b"not a database" * 99)
    board.sync()
    served = serve(board)
    data = _plain(served.data)
    (unread,) = [note for note in data["coverage"]["notes"] if "could not be read" in note]
    accounts = [one["account_label"] for one in data["quota"]["sets"]]
    assert len(set(accounts)) == 2
    private = (SECRET_MODEL, "/fixtures", "example.invalid", str(board.world.tmp), PROFILE,
               accounting.B.native_id(1)[:13], data["sessions"]["rows"][0]["key"])
    artifacts = {}
    for panel in SHARED:
        for source in ("antigravity", "all"):
            for template in ("recap", "detail"):
                status, body = served.share(source, panel, template=template)
                assert status == 200, (panel, source, body)
                assert "Antigravity" in body, (panel, source)
                for secret in (*private, *accounts, "beta", "gamma"):
                    assert secret not in body, (panel, source, secret)
                artifacts[source, panel] = body.replace("\\", "")
        status, html = served.share("antigravity", panel, format="html")
        assert status == 200 and not [one for one in private if one in html], panel
    import _lib_fmt
    week = data["hero"]
    assert f"${week['cost_usd']:,.2f}*" in artifacts["antigravity", "current-week"]
    for source in ("antigravity", "all"):
        for panel in ("current-week", "daily", "weekly", "monthly", "sessions", "projects"):
            assert unread.replace("`", "") in artifacts[source, panel].replace("`", ""), (
                source, panel)
    for panel in ("daily", "monthly", "sessions", "projects"):
        totals = (data["periods"][panel] if panel in data["periods"] else data[panel])["totals"]
        assert _lib_fmt._fmt_num(totals["total_tokens"]) in artifacts["antigravity", panel]
        assert "could not be priced" in artifacts["antigravity", panel]
    assert "Model 1" in artifacts["antigravity", "daily"]
    for name, percent in (("Account A", "21.5%"), ("Account B", "63.0%")):
        for panel in ("forecast", "blocks"):
            assert name in artifacts["antigravity", panel]
            assert percent in artifacts["antigravity", panel]
        assert name in artifacts["antigravity", "weekly"]
    # A session none of whose calls has a price or a token count says so.
    assert artifacts["antigravity", "sessions"].count("| — | — |") == 1
    assert "at least $" in artifacts["antigravity", "forecast"]
    # Project names appear only when the user asks for them; what the user is
    # told then is about projects, so an account keeps its position even so.
    revealed = served.share("antigravity", "projects", reveal_projects=True)[1]
    assert "gamma" in revealed and "/fixtures" not in revealed
    forecast = served.share("antigravity", "forecast", reveal_projects=True)[1]
    assert "Account A" in forecast and not [one for one in accounts if one in forecast]
    # A window whose reset is unclear is named as missing, not left out.
    assert "not listed" not in artifacts["antigravity", "blocks"]
    board.quota("2026-12-16T11:58", {"gemini-5h": 90.0},
                resets={"gemini-5h": _at("2026-12-16T14:30")})
    served.refresh()
    blocks = served.share("antigravity", "blocks")[1].replace("\\", "")
    assert "2 quota windows with an unclear reset time are not listed." in blocks

    status, body = served.share("antigravity", "trend")
    assert (status, body["code"]) == (400, "source_capability_unavailable")
    status, trend = served.share("all", "trend")
    assert status == 200 and "Antigravity" not in trend


def test_share_periods_recipes_and_history(tmp_path, monkeypatch, serve):
    """Detects a report of last week that shows this week's Antigravity
    figures, one built from half-read calls, and a saved recipe that comes
    back under Claude (§6.10)."""
    monkeypatch.setenv("TZ", "Etc/UTC")
    board = _mixed_board(tmp_path, monkeypatch)
    served = serve(board)
    custom = {"period": {"kind": "custom", "start": "2026-11-25T05:00:00Z",
                         "end": "2026-11-26T05:00:00Z"}}
    status, body = served.share("antigravity", "daily", **custom)
    assert status == 200 and "| 2026-11-25" in body and "2026-12" not in body
    recipe = {"panel": "daily", "template_id": "daily-recap", "source": "antigravity",
              "options": {"format": "md", "reveal_projects": False}}
    status, body = served.post("/api/share/presets", {**recipe, "name": "mine"})
    assert status == 200, body
    assert served.get("/api/share/presets")[1]["presets"]["daily"]["mine"]["source"] == (
        "antigravity")
    status, body = served.post("/api/share/history", {
        **recipe, "format": "md", "destination": "copy"})
    assert status == 200, body
    status, body = served.post("/api/share/compose", {
        "title": "Two weeks", "format": "md", "theme": "light", "reveal_projects": False,
        "no_branding": False, "sections": [{"snapshot": recipe}]})
    assert status == 200 and "Antigravity" in body["body"], body

    board.store(9, ("2026-12-16T11:00", PRICED))
    accounting._interrupted(board.world, monkeypatch)
    assert served.share("antigravity", "daily", **custom)[0] == 503
    status, body = served.share("all", "daily", **custom)
    assert status == 200 and "Antigravity" in body and "| 2026-11-25" not in body


def test_a_shared_weekly_report_holds_the_weeks_of_its_period(
        tmp_path, monkeypatch, serve):
    """Detects a shared Weekly report in calendar weeks, with two limits under
    one date and no name, with a total or a period that its rows do not have,
    or without a word about usage outside them (D8)."""
    import _lib_fmt
    board = _weeks_board(tmp_path, monkeypatch)
    served = serve(board)

    def table(body):
        return [[cell.strip() for cell in line.split("|")[1:-1]]
                for line in body.replace("\\", "").splitlines() if line.startswith("| ")]
    status, body = served.share("antigravity", "weekly")
    assert status == 200, body
    head, *rows = table(body)
    assert head[:2] == ["Limit", "Week"] and head[-2:] == ["Used %", "$/1%"]
    weekly = _plain(served.data["weekly"])
    limits = {limit["key"]: limit["label"] for limit in weekly["limits"]}
    assert [(row[0], row[1], row[-2]) for row in rows if row[0] in limits.values()] == [
        (limits[row["limit_key"]], row["label"],
         "—" if row["used_percent"] is None else f"{row['used_percent']:.1f}%")
        for row in weekly["rows"]]
    shown = body.replace("\\", "")
    assert _lib_fmt._fmt_num(1900 * 12) in shown, "the third-party calls have no total"
    assert "Gemini weekly: 1 call · 1,900 tokens · $" in shown and "outside its weeks" in shown
    assert "1 call in no week, because" in shown
    assert "2026-10-06T09:00:00Z..2026-12-16T" in shown

    def custom(start, end):
        status, body = served.share("antigravity", "weekly", period={
            "kind": "custom", "start": start, "end": end})
        assert status == 200, body
        return body.replace("\\", ""), [row[:2] for row in table(body)[1:]
                                        if row[0] in limits.values()]
    # Older than the page's twelve weeks, and whole weeks of the period.
    body, rows = custom("2026-09-24T05:00:00Z", "2026-10-01T05:00:00Z")
    assert rows == [["Gemini weekly", "2026-09-29"], ["Gemini weekly", "2026-09-22"]]
    assert "2026-09-22T09:00:00Z..2026-10-01T05:00:00Z" in body
    assert _lib_fmt._fmt_num(1900 * 2) in body
    body, rows = custom("2026-08-01T05:00:00Z", "2026-08-09T05:00:00Z")
    assert rows == [] and "2026-08-01T05:00:00Z..2026-08-09T05:00:00Z" in body


def test_shared_weeks_of_one_date_show_their_times():
    """Two rows of one limit under the same date, after a reset a few hours
    into its week."""
    import _cctally_dashboard_share as share
    rows = [{"key": key, "limit_key": limit, "start_at": f"2026-12-{at}:00Z"}
            for key, limit, at in (("a", "g", "10T15:00"), ("b", "g", "10T20:00"),
                                   ("c", "3p", "10T15:00"), ("d", "g", "03T15:00"))]
    assert share._antigravity_week_starts(
        rows, lambda raw: dt.datetime.fromisoformat(raw), dt.timezone.utc) == {
        "a": "2026-12-10 15:00", "b": "2026-12-10 20:00", "c": "2026-12-10",
        "d": "2026-12-03"}


@pytest.mark.parametrize("state", ["neutral", "unread", "unavailable"])
def test_all_shares_without_antigravity_are_unchanged(board, serve, state):
    """Detects a Claude and Codex user whose shared All report changes
    because this Mac could, but does not, have Antigravity (§6.11)."""
    served = serve(board)
    bundle = served.frame.source_bundle
    assert bundle.sources["antigravity"].participation == "neutral"
    want = {panel: served.share("all", panel) for panel in (*SHARED, "trend")}
    for panel, (status, body) in want.items():
        assert status == 200 and "Antigravity" not in body, panel
        assert f"Claude + Codex {panel.replace('-', ' ').title()}" in body
    if state == "neutral":
        return
    other = (board.module.hydrating_state() if state == "unread"
             else board.module.failed_state(participation="unread"))
    frame = dataclasses.replace(served.frame, source_bundle=dataclasses.replace(
        bundle, sources={**bundle.sources, "antigravity": other}))
    served.handler.snapshot_ref = board.world.ns["_SnapshotRef"](frame)
    assert {panel: served.share("all", panel) for panel in want} == want
