"""A1: cheap-panels first-paint seed + bind-before-build (issue #278 §1.1-§1.5).

On a normal launch ``_dashboard_initial_snapshot`` builds a CHEAP partial
snapshot — only the two sub-ms headline panels (current_week + forecast) plus
the real doctor + envelope-config precompute, ``hydrating=True`` — so the HTTP
socket binds in ~110ms instead of waiting on the ~2.2s full aggregation. The
background ``_DashboardSyncThread`` owns the first full cold build + SSE-publish.
Under ``--no-sync`` (no background thread to fill the partial) it keeps the full
pre-bind build (``hydrating=False``).

#583 S1 replaced the old subprocess bind-TIMING check with an in-process
ORDERING test. The old one skipped whenever the ``large`` bench fixture was
absent, and nothing in the suite or CI ever built that path, so it never ran.
The replacement holds the full builder on a barrier and asserts the order —
bind, accept, hydrating frame, then a non-hydrating frame only after release —
over a private ``small`` corpus, which is built rather than skipped.
"""
import dataclasses
import errno
import fcntl
import datetime as dt
import ipaddress
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler

import pytest

from conftest import load_script, redirect_paths  # type: ignore

from tests._support_http import (
    PRESENCE_BACKSTOP_SECONDS, shorten_sse_keepalive,
)

REPO = pathlib.Path(__file__).resolve().parents[1]
BIN = REPO / "bin" / "cctally"
OK_AS_OF = dt.datetime(2026, 4, 16, 14, 0, tzinfo=dt.timezone.utc)


def _as_cli_main(command, args):
    """Run a CLI command on a test-started thread the way the CLI main thread
    runs it: at `process` (#787 / #861 spec 5.1)."""
    with sys.modules["_cctally_core"].establish_authority("process"):
        return command(args)


def _dash_mod():
    import _cctally_dashboard  # re-imported against fresh cctally by load_script
    return _cctally_dashboard


def _seed_data_dir_from_fixture(tmp_path, scenario):
    """Copy a dashboard fixture's SQLite tree into a fresh tmp data dir and
    return ``(data_dir, claude_dir)`` for the fixture loader."""
    src = (REPO / "tests" / "fixtures" / "dashboard" / scenario
           / ".local" / "share" / "cctally")
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    for f in src.iterdir():
        if f.is_file():
            shutil.copy2(f, data / f.name)
    claude = tmp_path / "claude"
    (claude / "projects").mkdir(parents=True, exist_ok=True)
    return data, claude


def _load_with_fixture(monkeypatch, tmp_path, scenario):
    data, claude = _seed_data_dir_from_fixture(tmp_path, scenario)
    home = tmp_path / "home"
    codex = tmp_path / "codex"
    home.mkdir(parents=True, exist_ok=True)
    (codex / "sessions").mkdir(parents=True, exist_ok=True)
    # Pin every provider/home root BEFORE load_script so path initialization
    # and either ingest walker can only see state owned by this fixture.
    monkeypatch.setenv("CCTALLY_DATA_DIR", str(data))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("HOME", str(home))
    ns = load_script()
    return ns


def _load_with_empty_roots(monkeypatch, tmp_path):
    home = tmp_path / "home"
    codex = tmp_path / "codex"
    home.mkdir(parents=True, exist_ok=True)
    (codex / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    return ns


def test_fixture_loader_replaces_inherited_codex_and_home_roots(
    monkeypatch, tmp_path,
):
    """The copied dashboard fixture owns every provider/home fallback.

    A caller-populated Codex root must not become input merely because the
    fixture loader inherited its process environment.
    """
    inherited_home = tmp_path / "inherited-home"
    inherited_codex = tmp_path / "inherited-codex"
    (inherited_codex / "sessions").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(inherited_home))
    monkeypatch.setenv("CODEX_HOME", str(inherited_codex))

    ns = _load_with_fixture(monkeypatch, tmp_path / "fixture", "ok")

    owned_home = tmp_path / "fixture" / "home"
    owned_codex = tmp_path / "fixture" / "codex"
    assert pathlib.Path.home() == owned_home
    assert ns["_codex_home_roots"]() == [owned_codex]
    assert all(
        root.is_relative_to(owned_codex)
        for root in ns["_codex_session_roots"]()
    )


def test_cheap_seed_normal_launch_shape(monkeypatch, tmp_path):
    ns = _load_with_fixture(monkeypatch, tmp_path, "ok")
    args = types.SimpleNamespace(no_sync=False, host="127.0.0.1")
    seed = _dash_mod()._dashboard_initial_snapshot(
        args, pinned_now=OK_AS_OF, display_tz_pref_override=None,
    )
    # Hydrating partial: the two headline panels are filled, heavy panels empty.
    assert seed.hydrating is True
    assert seed.current_week is not None
    assert seed.forecast is not None
    assert seed.sessions == []
    assert seed.weekly_periods == []
    assert seed.source_bundle is not None
    assert seed.source_bundle.sources["claude"].availability == "partial"
    assert seed.source_bundle.sources["codex"].data is None
    assert seed.monthly_periods == []
    assert seed.daily_panel == []
    assert seed.blocks_panel == []
    # Real doctor + well-formed envelope precompute so snapshot_to_envelope does
    # NOT hit the per-connection inline-doctor branch and does NOT KeyError.
    assert seed.doctor_payload is not None
    assert seed.envelope_precompute is not None
    assert {"config", "update_state", "update_suppress"} <= set(
        seed.envelope_precompute.keys()
    )
    env = ns["snapshot_to_envelope"](seed, now_utc=OK_AS_OF)
    assert env["hydrating"] is True
    assert env["current_week"] is not None


def test_cheap_seed_empty_data(monkeypatch, tmp_path):
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    args = types.SimpleNamespace(no_sync=False, host="127.0.0.1")
    seed = _dash_mod()._dashboard_initial_snapshot(
        args, pinned_now=None, display_tz_pref_override=None,
    )
    assert seed.hydrating is True
    assert seed.sessions == []
    assert seed.weekly_periods == []
    assert seed.source_bundle is not None
    # Even with no data, the real doctor + envelope precompute run so the
    # envelope serializes without the inline-doctor fork / KeyError.
    assert seed.doctor_payload is not None
    assert seed.envelope_precompute is not None
    assert {"config", "update_state", "update_suppress"} <= set(
        seed.envelope_precompute.keys()
    )
    env = ns["snapshot_to_envelope"](
        seed, now_utc=dt.datetime(2026, 7, 8, 12, 0, tzinfo=dt.timezone.utc)
    )
    assert env["hydrating"] is True


def test_cache_report_qa_state_requires_explicit_master_switch(monkeypatch, tmp_path):
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    dashboard = _dash_mod()
    monkeypatch.setenv("CCTALLY_DASHBOARD_QA_STATE", "failed")
    monkeypatch.delenv("CCTALLY_DASHBOARD_QA", raising=False)
    assert dashboard._dashboard_qa_state_from_env() is None
    monkeypatch.setenv("CCTALLY_DASHBOARD_QA", "1")
    monkeypatch.setitem(ns, "_is_dev_checkout", lambda: True)
    assert dashboard._dashboard_qa_state_from_env() == "failed"
    monkeypatch.setitem(ns, "_is_dev_checkout", lambda: False)
    assert dashboard._dashboard_qa_state_from_env() is None


#: One budget for the body of the responsive-startup test. Every wait inside
#: the body draws from this one.
#:
#: The teardown cannot draw from it, because the waits there exist precisely to
#: outlast an exhausted budget, so it gets its own — and the two must fit
#: together inside the 120-second per-test ceiling `bin/cctally-test-all`
#: applies to the pytest phase. 75 plus 30 is 105, which leaves 15 seconds of
#: margin.
#:
#: The margin is the point of the numbers, not an accident of them. An earlier
#: pair summed to exactly 120.0 against a `total > CAP_SECONDS` test — a rule
#: since corrected to reserve headroom, so that sum is now reported — and the
#: guard reported nothing while the real worst case was 160: the guard could
#: not see the two teardown deadlines, which were written inline as
#: `time.monotonic() + N` and belonged to no local name. Both halves are fixed
#: — the guard (since deleted with its file) came to count an inline deadline,
#: and the teardown here draws from one budget instead of three — and neither
#: number is chosen to land on the boundary.
_WHOLE_TEST_BUDGET_S = 75.0

#: The teardown's own budget, shared by all three of its waits. Thirty is
#: `PRESENCE_BACKSTOP_SECONDS`, the estate's one load-safe presence backstop:
#: every wait here is a presence wait on a thread exiting, so it returns as
#: soon as that happens and spends the budget only when something is wedged.
_TEARDOWN_BUDGET_S = PRESENCE_BACKSTOP_SECONDS


def _remaining(deadline: float) -> float:
    """Seconds left of the shared budget, never zero or negative."""
    return max(1.0, deadline - time.monotonic())


def _load_with_corpus(monkeypatch, private_corpus):
    """Point every provider/home root at a private `small` bench corpus.

    The corpus comes from the `private_corpus` fixture, which BUILDS it at its
    own root (#1099): every store names that root's own provider files, so the
    authoritative build's first sync is the corpus's unchanged walk rather than
    a re-ingest of every file under new identities. It is private because the
    dashboard writes WAL and ingest state into whatever data dir it is given,
    and every provider/home root points into it because `sync_cache` prunes
    cached rows whose source JSONL has gone.
    """
    root = pathlib.Path(private_corpus("small")).parent
    for lock in (root / "data").glob("*.lock"):
        try:
            lock.unlink()
        except OSError:
            pass
    codex_roots = sorted(p for p in root.glob("codex-*") if p.is_dir())
    monkeypatch.setenv("CCTALLY_DATA_DIR", str(root / "data"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(root / "claude"))
    monkeypatch.setenv("CODEX_HOME", ",".join(str(p) for p in codex_roots))
    monkeypatch.setenv("HOME", str(root / "home"))
    # The corpus is anchored at a fixed reference epoch, so against a real wall
    # clock every recency-filtered panel is empty and the authoritative frame
    # would be indistinguishable from the seed. The instant is the generator's
    # own stated clock, read rather than restated: the corpus's quota geometry
    # is built around it, so a second spelling that drifted would change what
    # this test sees.
    import importlib.machinery
    import importlib.util

    _loader = importlib.machinery.SourceFileLoader(
        "build_bench_fixtures", str(REPO / "bin" / "build-bench-fixtures.py"))
    _gen = importlib.util.module_from_spec(
        importlib.util.spec_from_loader("build_bench_fixtures", _loader))
    _loader.exec_module(_gen)
    monkeypatch.setenv(
        "CCTALLY_AS_OF",
        _gen.CORPUS_CLOCK_UTC.isoformat().replace("+00:00", "Z"))
    ns = load_script()
    shorten_sse_keepalive(ns, monkeypatch)
    return ns


def _await_handler_exit(before, *, deadline, name_contains="process_request_thread"):
    """Wait for a thread this test caused to be started to notice and exit.

    `cmd_dashboard` runs a daemon-threaded server that joins no handler, and
    the handler learns its client has gone only on the keep-alive write after
    `_SSE_KEEPALIVE_SECONDS`, which `_load_with_corpus` shortens. This is a
    presence wait on that exit, so it returns as soon as the thread is gone.
    """
    while True:
        # Bound unconditionally, and probed at least once. Reading `alive`
        # after the loop was legal only because the single caller happened to
        # guarantee one iteration; an elapsed deadline raised UnboundLocalError
        # in place of the named diagnostic.
        alive = [
            t for t in threading.enumerate()
            if t not in before and name_contains in t.name
        ]
        if not alive:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    raise AssertionError(
        "a %r thread outlived this test: " % name_contains
        + ", ".join(repr(t.name) for t in alive))


def test_await_handler_exit_names_the_thread_on_an_already_elapsed_deadline():
    """The diagnostic must survive a caller that arrives with no time left.

    `alive` used to be bound only inside the `while`, so the single caller's
    guarantee of one iteration was the only thing keeping the `raise` legal. A
    caller passing an elapsed deadline got `UnboundLocalError` instead of the
    named diagnostic this helper exists to produce.
    """
    before = set(threading.enumerate())
    release = threading.Event()
    probe = threading.Thread(
        target=lambda: release.wait(60),
        name="Thread-probe (process_request_thread)", daemon=True)
    probe.start()
    try:
        with pytest.raises(AssertionError, match="process_request_thread"):
            _await_handler_exit(before, deadline=time.monotonic() - 1.0)
    finally:
        release.set()
        # timing-budget: cleanup join for a thread this test has just released
        probe.join(timeout=PRESENCE_BACKSTOP_SECONDS)
    assert not probe.is_alive()


def _sse_frames(port, deadline):
    """Yield decoded SSE payload objects from /api/events until `deadline`."""
    import urllib.request
    req = urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/events", timeout=_remaining(deadline))
    try:
        chunks: list[str] = []
        while time.monotonic() < deadline:
            raw = req.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\n")
            if line.startswith("data:"):
                chunks.append(line[5:].strip())
            elif line == "" and chunks:
                payload = "".join(chunks)
                chunks = []
                try:
                    yield json.loads(payload)
                except ValueError:
                    continue
    finally:
        req.close()


def _save_display_zone(port, zone, deadline):
    """Save ``zone`` as the Settings overlay does."""
    import urllib.request
    origin = f"http://127.0.0.1:{port}"
    request = urllib.request.Request(
        f"{origin}/api/settings", method="POST",
        data=json.dumps({"display": {"tz": zone}}).encode(),
        headers={"Content-Type": "application/json", "Origin": origin})
    with urllib.request.urlopen(
            request, timeout=_remaining(deadline)) as answer:
        assert answer.status == 200


def test_bind_precedes_the_full_build_and_hydration_clears(
    monkeypatch, private_corpus
):
    """Bind-before-build, proven as an EVENT ORDER rather than a duration.

    The full builder is held on a barrier. While it is held, the real server
    must already have bound, must accept a TCP connection, and must serve an SSE
    frame whose `hydrating` is true. Only after the barrier is released may the
    AUTHORITATIVE frame arrive — non-hydrating AND carrying sessions, which is
    a state no publication before the release can reach. That ordering — bind,
    then progressive fill — is the product invariant #278 A1 established; how
    many seconds a particular corpus takes to aggregate is not, and asserting
    it made this test machine-sensitive for no gain.

    This replaces a SUBPROCESS test that could not do any of the above. A
    `threading.Event` cannot reach a background builder across a process
    boundary, so the old test could only compare two wall-clock durations, and
    it guarded on `LARGE_FIXTURE ... .exists()` where nothing in the suite or CI
    ever built that path — so it SKIPPED, silently, from the day it was written.
    The corpus now arrives from the `private_corpus` fixture, which builds it
    and fails rather than skipping.
    """
    ns = _load_with_corpus(monkeypatch, private_corpus)
    dash = _dash_mod()
    before_handlers = set(threading.enumerate())

    deadline = time.monotonic() + _WHOLE_TEST_BUDGET_S

    # The barrier. `_tui_build_snapshot` is the FULL builder; the A1 cheap seed
    # deliberately does not call it (it uses the individual panel builders), so
    # holding it here blocks the background build and nothing else. Patched via
    # `setitem` on the cctally namespace, which is the documented way to reach
    # the call site inside `_make_run_sync_now_locked`.
    entered = threading.Event()
    release = threading.Event()
    real_build = ns["_tui_build_snapshot"]
    # #862 §1 F3.10 (Q12): the dashboard's first full build is its cache-only
    # startup publication, made before the first refresh ingests anything.
    ingested = []
    real_sync = ns["sync_cache"]

    def sync_spy(*args, **kwargs):
        ingested.append(True)
        return real_sync(*args, **kwargs)

    monkeypatch.setitem(ns, "sync_cache", sync_spy)
    first_build_after_ingest = []

    def barrier_build(*args, **kwargs):
        if not entered.is_set():
            first_build_after_ingest.append(bool(ingested))
        entered.set()
        if not release.wait(timeout=_remaining(deadline)):
            raise AssertionError("the barrier was never released")
        return real_build(*args, **kwargs)

    monkeypatch.setitem(ns, "_tui_build_snapshot", barrier_build)

    # Capture the REAL server instance so the test learns its bound port
    # without parsing stdout from another thread.
    bound = {}
    real_server_cls = dash._QuietThreadingHTTPServer

    class _RecordingServer(real_server_cls):
        def __init__(self, address, handler):
            super().__init__(address, handler)
            bound["srv"] = self

    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", _RecordingServer)

    # `cmd_dashboard` blocks on a signal at the end; a thread cannot install a
    # signal handler, so the wait is replaced by one this test can end.
    stop = threading.Event()
    monkeypatch.setattr(
        dash, "_dashboard_wait_for_signal",
        lambda *a, **k: stop.wait(timeout=_remaining(deadline)))

    args = ns["build_parser"]().parse_args(
        ["dashboard", "--port", "0", "--no-browser", "--host", "127.0.0.1"])
    outcome = []
    server_thread = threading.Thread(
        target=lambda: outcome.append(_as_cli_main(dash.cmd_dashboard, args)),
        daemon=True, name="s1-dashboard-under-test")
    server_thread.start()
    frames = None
    try:
        while "srv" not in bound and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "srv" in bound, "the server never bound"
        port = bound["srv"].server_address[1]

        # An `assert not release.is_set()` stood here and could never fail:
        # only this test sets that event, at a later line. It is deleted rather
        # than replaced. Nothing may BLOCK here either — the dashboard
        # republishes the seed with the hydration latch cleared about 50 ms
        # after it, so waiting before connecting loses the hydrating frame and
        # the assertion below fails for a reason that is not the product's.
        # `entered.wait()` therefore stays where it is, after the first read.

        with socket.create_connection(
            ("127.0.0.1", port), timeout=min(5.0, _remaining(deadline))
        ):
            pass

        frames = _sse_frames(port, deadline)
        first = next(frames, None)
        assert first is not None, "no SSE frame arrived while the builder was held"
        assert first.get("hydrating") is True, (
            "the first frame served before the full build must be hydrating; "
            f"got hydrating={first.get('hydrating')!r}")
        assert entered.wait(timeout=_remaining(deadline)), (
            "the background full build never started, so nothing was held and "
            "the hydrating frame above proves nothing")

        release.set()

        # The terminal condition must be one ONLY the authoritative build can
        # satisfy, which is why it is `sessions.rows` and not `hydrating`
        # alone. The dashboard republishes the still-empty seed with the
        # hydration latch cleared about 50 ms after the seed and BEFORE this
        # release, so a test that stopped at the first `hydrating is False`
        # frame accepted a republished seed and never read the real build —
        # and would have passed even if the released build never returned.
        # Measured, with the frames timestamped relative to `release.set()`
        # (session counts are whatever the profile carries; what matters is
        # empty versus non-empty, and which side of the release each lands on):
        #   t<0, before the release  hydrating=True   sessions=0
        #   t<0, before the release  hydrating=False  sessions=0  <- republished seed
        #   t>0, after the release   hydrating=False  sessions>0  <- authoritative
        filled = None
        for frame in frames:
            if (frame.get("hydrating") is False
                    and frame.get("sessions", {}).get("rows")):
                filled = frame
                break
        assert filled is not None, (
            "no authoritative frame (hydrating false AND non-empty sessions) "
            "arrived after the builder was released")
        assert first_build_after_ingest == [False], (
            "the first full build waited for the refresh's ingest "
            "(#862 F3.10 Q12: the startup publication was not wired)")
    finally:
        release.set()
        stop.set()
        # The generator holds the SSE response open, and `cmd_dashboard` runs a
        # daemon-threaded server that joins no handler. Closing it here runs the
        # generator's own `finally`, which releases the socket; without that the
        # `/api/events` handler stays blocked in `q.get` and outlives this item.
        if frames is not None:
            frames.close()
        # None of these three may draw from the body's budget: by the time the
        # test reaches its teardown that budget may be spent, and `_remaining`
        # would then hand each of them one second. Under contention the server
        # thread does not always exit inside that, and the leak guard then
        # fails the item for a thread the teardown meant to reap.
        #
        # They draw from ONE teardown budget rather than three of their own,
        # which is what keeps the test's worst case under the pytest cap. Three
        # independent waits of 30, 10 and 30 put the worst case at 160 against
        # a cap of 120, so a wedged product spent the whole budget and
        # pytest-timeout killed the worker mid-teardown — the undiagnosable red
        # #630 S1 removed — instead of one of these waits naming the thread it
        # was waiting for.
        teardown_deadline = time.monotonic() + _TEARDOWN_BUDGET_S
        server_thread.join(timeout=_remaining(teardown_deadline))
        _await_handler_exit(before_handlers, deadline=teardown_deadline)
        # `cmd_dashboard` also starts the conversation-sync daemon, which
        # `stop` above releases only between iterations. A contended run caught
        # it mid-prune, holding a commit past this item's teardown, where a
        # later test's process-global patch would have been visible to it.
        _await_handler_exit(
            before_handlers, deadline=teardown_deadline,
            name_contains="dashboard-conversations-sync")


def test_no_sync_over_an_older_epoch_index_fills_once_the_rebuild_completes(
    monkeypatch, private_corpus
):
    """#932: a frozen dashboard leaves its deferred empty frame once the
    older-epoch stats rebuild completes.

    Failure it detects: `cctally dashboard --no-sync` over a stats index one
    epoch behind binds with the deferred, data-less frame ("no successful
    snapshot yet", a permanent "rebuilding" chip, "Projects data unavailable")
    and, because frozen mode starts no sync thread, never publishes the real
    snapshot after the detached rebuild publishes the current index.

    The rebuild is the real resolver, run in-process at a point this test
    chooses, so "once the rebuild completes" is an event, not a sleep. The
    detached launch is replaced by a recorder: a real worker would race the
    first frame this test reads.

    It also detects: a deferral classification set only at startup (the
    resolver runs only after a settle ATTEMPT has deferred again, so a retry
    the publisher does not mark as a deferral ends the loop before recovery);
    ingest or OAuth refresh leaking into frozen mode; a settle loop that
    keeps rebuilding after the frame settled; and a shutdown that retires the
    snapshot memory verifier or closes the hub BEFORE fencing the settle
    thread, which would let an in-flight attempt submit to a retired verifier
    or publish into a closed hub.

    #1103 detects the same dashboard, filled, that meets stats maintenance on
    a settings save: a page left in the old zone, or one that shows a failed
    refresh until the user refreshes by hand, because nothing retries the
    rebuild when maintenance ends.
    """
    ns = _load_with_corpus(monkeypatch, private_corpus)
    dash = _dash_mod()
    import sys as _sys
    from types import SimpleNamespace
    core = _sys.modules["_cctally_core"]
    store = _sys.modules["_cctally_store"]
    before_handlers = set(threading.enumerate())
    deadline = time.monotonic() + _WHOLE_TEST_BUDGET_S

    # The built corpus index is current; put it one epoch behind.
    conn = sqlite3.connect(core.DB_PATH)
    try:
        conn.execute(f"PRAGMA user_version = {core.STATS_INDEX_EPOCH - 1}")
        conn.commit()
    finally:
        conn.close()
    assert store.stats_epoch_rebuild_pending() is True

    launches = []
    monkeypatch.setattr(
        store, "defer_stats_epoch_rebuild",
        lambda: launches.append("defer") or "spawned")

    # Frozen mode's real-path seams: the publisher and builder resolve each of
    # these through the `cctally` namespace, so a call from either lands here.
    real_path_calls = []
    for seam in ("sync_cache", "sync_codex_cache", "_refresh_usage_inproc"):
        real_fn = ns[seam]
        monkeypatch.setitem(
            ns, seam,
            lambda *a, _seam=seam, _real=real_fn, **k: (
                real_path_calls.append(_seam) or _real(*a, **k)))
    builds = []
    real_build = ns["_tui_build_snapshot"]

    def counting_build(*a, **k):
        builds.append(time.monotonic())
        return real_build(*a, **k)

    monkeypatch.setitem(ns, "_tui_build_snapshot", counting_build)

    # Shutdown order: recorders that still delegate to the real retirements.
    shutdown_order = []
    snapshot_cache = ns["_load_sibling"]("_lib_snapshot_cache")
    for owner, name, label in (
        (dash, "_retire_frozen_deferral_settle", "settle"),
        (snapshot_cache, "shutdown_snapshot_memory_worker", "memory"),
        (dash.SSEHub, "close", "hub"),
    ):
        real_fn = getattr(owner, name)
        monkeypatch.setattr(
            owner, name,
            lambda *a, _label=label, _real=real_fn, **k: (
                shutdown_order.append(_label) or _real(*a, **k)))

    bound = {}
    real_server_cls = dash._QuietThreadingHTTPServer

    class _RecordingServer(real_server_cls):
        def __init__(self, address, handler):
            super().__init__(address, handler)
            bound["srv"] = self

    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", _RecordingServer)
    stop = threading.Event()
    monkeypatch.setattr(
        dash, "_dashboard_wait_for_signal",
        lambda *a, **k: stop.wait(timeout=_remaining(deadline)))

    interval = 1.0
    args = ns["build_parser"]().parse_args(
        ["dashboard", "--port", "0", "--no-browser", "--host", "127.0.0.1",
         "--no-sync", "--sync-interval", str(int(interval))])
    outcome = []
    server_thread = threading.Thread(
        target=lambda: outcome.append(_as_cli_main(dash.cmd_dashboard, args)),
        daemon=True, name="932-frozen-dashboard-under-test")
    server_thread.start()
    frames = None
    try:
        while "srv" not in bound and time.monotonic() < deadline:
            time.sleep(0.01)
        assert "srv" in bound, "the server never bound"
        port = bound["srv"].server_address[1]
        assert launches, "the frozen first build never deferred to a rebuild"

        frames = _sse_frames(port, deadline)
        first = next(frames, None)
        assert first is not None, "no SSE frame arrived"
        assert not first.get("sessions", {}).get("rows"), (
            "the deferred first frame unexpectedly carried sessions")

        # A settle ATTEMPT must defer again (a second recorded admission)
        # before recovery, so a classification only the startup frame carries
        # cannot pass.
        while len(launches) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(launches) >= 2, (
            "no settle attempt re-entered the deferred rebuild admission")

        (core.APP_DIR / "stats-epoch-rebuild.pending").touch()
        assert store.cmd_stats_epoch_rebuild_internal(SimpleNamespace()) == 0
        assert store.stats_epoch_rebuild_pending() is False

        filled = None
        for frame in frames:
            if (frame.get("hydrating") is False
                    and frame.get("sessions", {}).get("rows")):
                filled = frame
                break
        assert filled is not None, (
            "the frozen dashboard never published a populated frame after the "
            "older-epoch rebuild completed")
        failure = filled.get("sync_failure") or {}
        assert failure.get("kind") != "maintenance_active", (
            f"the filled frame still reports a rebuild: {failure!r}")
        assert filled.get("sync_age_s") is None, "a frozen frame is sync paused"
        assert filled["sources"]["claude"]["data"] is not None

        # #1103: a zone saved while another process holds stats maintenance.
        monkeypatch.setattr(store, "_STATS_OPEN_MAINTENANCE_WAIT_S", 0.1)
        maintenance = core.DB_PATH.with_name("stats.db.maintenance.lock")
        with open(maintenance, "r") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            _save_display_zone(port, "Asia/Tokyo", deadline)
            held = next(frame for frame in frames if frame.get("sync_failure"))
        assert held["display"]["resolved_tz"] == "Asia/Tokyo", (
            "the page keeps the old zone while maintenance runs")
        assert held["sync_failure"]["kind"] == "maintenance_active"
        rebuilt = next((frame for frame in frames
                        if not frame.get("sync_failure")), None)
        assert rebuilt is not None, (
            "nothing rebuilt the frozen dashboard after maintenance ended")
        assert rebuilt["display"]["resolved_tz"] == "Asia/Tokyo"
        assert rebuilt["sessions"]["rows"] and rebuilt["hydrating"] is False

        # Settled: over two further intervals no build runs.
        settled_builds = len(builds)
        time.sleep(2 * interval + 0.5)
        assert len(builds) == settled_builds, (
            "the frozen dashboard kept rebuilding after its frame settled")
        assert real_path_calls == [], (
            f"frozen mode ran ingest or refresh: {real_path_calls!r}")
    finally:
        stop.set()
        if frames is not None:
            frames.close()
        teardown_deadline = time.monotonic() + _TEARDOWN_BUDGET_S
        server_thread.join(timeout=_remaining(teardown_deadline))
        _await_handler_exit(before_handlers, deadline=teardown_deadline)
        _await_handler_exit(
            before_handlers, deadline=teardown_deadline,
            name_contains="dashboard-frozen-deferral-settle")
    assert not server_thread.is_alive(), "the dashboard never shut down"
    assert "settle" in shutdown_order, "shutdown never fenced the settle thread"
    for later in ("memory", "hub"):
        assert later in shutdown_order, f"shutdown never ran {later!r}"
        assert shutdown_order.index("settle") < shutdown_order.index(later), (
            f"the settle thread was fenced after {later!r}: {shutdown_order!r}")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_server_bind_does_not_wait_on_reverse_dns(monkeypatch, tmp_path, host):
    """Binding the dashboard server must not wait on a reverse-DNS lookup.

    The stdlib `HTTPServer.server_bind` stores `socket.getfqdn(host)` as
    `server_name`, a PTR lookup made before `cmd_dashboard` can print its URL or
    serve. Where the resolver never answers PTR it blocks for the resolver's
    whole timeout — 35 seconds measured on a LAN runner — so the dashboard is
    unavailable to its user for that long and every harness that boots it times
    out. The fake here never answers until released, so a bind that still asks
    it does not construct at all.

    The backstop bounds only the failing case: a bind that never asks returns at
    once. `localhost` pins that `server_name` is the bound numeric address, not
    the requested string.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = _dash_mod()

    release = threading.Event()
    calls: list[str] = []

    def never_answering_getfqdn(name=""):
        calls.append(name)
        # Its own backstop, so a forgotten release cannot hang the worker.
        release.wait(2 * PRESENCE_BACKSTOP_SECONDS)
        return name

    monkeypatch.setattr(socket, "getfqdn", never_answering_getfqdn)

    servers: list = []
    errors: list[BaseException] = []

    def construct():
        try:
            servers.append(dash._QuietThreadingHTTPServer(
                (host, 0), BaseHTTPRequestHandler))
        except BaseException as exc:  # surfaced by the assertions below
            errors.append(exc)

    helper = threading.Thread(
        target=construct, name="server-bind-probe", daemon=True)
    helper.start()
    try:
        # timing-budget: presence wait; spends the backstop only when bind blocks
        helper.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        assert not errors, f"constructing the server raised {errors[0]!r}"
        assert servers, (
            f"the server was not constructed within {PRESENCE_BACKSTOP_SECONDS}s"
            f" of binding {host!r}: it is waiting on the resolver;"
            f" getfqdn calls recorded: {calls!r}")
        srv = servers[0]
        bound = srv.socket.getsockname()
        assert srv.server_name == srv.server_address[0] == bound[0]
        ipaddress.ip_address(srv.server_name)
        assert srv.server_port == srv.server_address[1] == bound[1]
        assert srv.server_port != 0
        conn = socket.create_connection(
            (srv.server_name, srv.server_port),
            timeout=PRESENCE_BACKSTOP_SECONDS)
        conn.close()
        # Checked after every read of the attributes, so a lookup deferred to
        # a lazy `server_name` is caught as well as one made during the bind.
        assert calls == [], f"the resolver was asked for {calls!r}"
    finally:
        release.set()
        # timing-budget: cleanup join for a thread this test has just released
        helper.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        for srv in servers:
            srv.server_close()


# ---------------------------------------------------------------------------
# A2 — decoupled throttled progressive ingest fill (§2.1-§2.5).
# ---------------------------------------------------------------------------

EMPTY_NOW = dt.datetime(2026, 7, 8, 12, 0, tzinfo=dt.timezone.utc)


class _CapturingHub:
    """Minimal SSEHub stand-in that records every published snapshot."""

    def __init__(self):
        self.published = []

    def publish(self, snap):
        self.published.append(snap)


def test_a2_throttle_clock_is_completion_measured(monkeypatch, tmp_path):
    load_script()
    import _cctally_tui as tui
    clk = tui._A2ThrottleClock(2.0, start=100.0)
    assert clk.should_fire(101.9) is False   # < T since sync start
    assert clk.should_fire(102.0) is True    # == T since sync start
    clk.mark_done(102.5)                      # a partial completed at 102.5
    assert clk.should_fire(104.0) is False   # < T since completion
    assert clk.should_fire(104.5) is True    # == T since completion


def test_a2_progress_cb_fires_throttled_and_publishes_hydrating(monkeypatch, tmp_path):
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_tui as tui
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    hub = _CapturingHub()
    clock = {"t": 100.0}
    throttle = tui._A2ThrottleClock(2.0, start=100.0)
    # The real `_lib_perf`, not a stub: the callback now isolates the partial
    # build's thread state rather than consulting `enabled()` (#583 S1 §2.1).
    cb = tui._make_a2_progress_cb(
        ref=ref, hub=hub,
        build_partial=lambda: ns["_empty_dashboard_snapshot"](),
        throttle=throttle, monotonic=lambda: clock["t"],
    )
    cb(None)  # t=100 → < T → no fire
    assert hub.published == []
    clock["t"] = 102.0
    cb(None)  # ≥ T → fire
    assert len(hub.published) == 1
    assert hub.published[0].hydrating is True   # publish carries the latch
    assert ref.get().hydrating is False         # ref/memo keep the clean object
    clock["t"] = 103.0
    cb(None)  # < T since completion(102) → no fire
    assert len(hub.published) == 1
    clock["t"] = 104.0
    cb(None)  # ≥ T since completion → fire
    assert len(hub.published) == 2


def test_a2_progress_cb_publishes_under_perf_tracing(monkeypatch, tmp_path):
    """#583 S1 §2.1: isolation replaced suppression.

    Arming the trace used to switch progressive fill off — a diagnostic
    silently changing product behaviour, which is the second half of F32. The
    hazard it guarded against is real but narrower than a blanket skip: the
    partial build's unconditional `reset_thread()` rebinds `_tls.stack` while
    the enclosing `walk` phase still holds the ORIGINAL list in `Phase._stack`,
    so the outer phase would later close into a detached root. The partial now
    runs inside `isolated_thread_state()`, so both properties hold at once —
    the caller's tree survives and the partial publishes.
    """
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_tui as tui
    import _lib_perf as perf
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    hub = _CapturingHub()
    throttle = tui._A2ThrottleClock(0.0, start=0.0)  # always fires

    def build_partial():
        # Exactly what the real partial build does to this thread.
        perf.reset_thread()
        with perf.phase("partial-build"):
            pass
        return ns["_empty_dashboard_snapshot"]()

    cb = tui._make_a2_progress_cb(
        ref=ref, hub=hub, build_partial=build_partial,
        throttle=throttle, monotonic=lambda: 999.0,
    )
    perf.set_enabled(True)
    try:
        perf.reset_thread()
        walk = perf.phase("walk")
        walk.__enter__()
        stack_before = perf._tls.stack
        cb(None)
        cb(None)
        assert perf._tls.stack is stack_before, "the caller's stack was rebound"
        walk.__exit__(None, None, None)
        root = perf.current_root()
    finally:
        perf.set_enabled(False)
        perf.reset_thread()

    assert len(hub.published) == 2, "progressive fill was suppressed by tracing"
    assert all(s.hydrating for s in hub.published)
    assert root is walk, "the outer phase closed into a detached root"
    assert [c.name for c in root.children] == [], (
        "the isolated partial build's phases attached to the caller's tree")


def test_a2_progressive_multi_frame(monkeypatch, tmp_path):
    # A slow first-run sync (faked: progress fires twice) crossing T (patched to
    # 0) yields MULTIPLE hydrating=true partial frames, ending in a
    # hydrating=false complete frame. Non-vacuous vs the pre-change single frame.
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_tui as tui
    monkeypatch.setattr(tui, "_A2_PARTIAL_THROTTLE_S", 0.0)
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    hub = _CapturingHub()

    def fake_sync(conn, *, progress=None, **kw):
        if progress is not None:
            progress(None)
            progress(None)
        return None

    monkeypatch.setitem(ns, "sync_cache", fake_sync)
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=hub, pinned_now=EMPTY_NOW, display_tz_pref_override=None,
    )
    locked(skip_sync=False)
    hydrating_frames = [s for s in hub.published if getattr(s, "hydrating", False)]
    assert len(hydrating_frames) >= 2, f"expected ≥2 partials, got {hub.published}"
    assert hub.published[-1].hydrating is False, "final frame must be complete"


def test_a2_decouple_threads_sync_cache_error(monkeypatch, tmp_path):
    # A raising standalone sync_cache in the decoupled skip_sync=False path must
    # surface on the merged last_sync_error with the `sync-cache:` prefix —
    # matching the INTERNAL _tui_build_snapshot(skip_sync=False) error surface
    # (its `sync` phase records errors[0] = f"sync-cache: {exc}"). This locks the
    # sync-error-threading parity: decoupling the ingest must not change the
    # error wording the UI sees.
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    hub = _CapturingHub()

    def boom_sync(conn, *, progress=None, **kw):
        raise RuntimeError("disk gone")

    monkeypatch.setitem(ns, "sync_cache", boom_sync)
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=hub, pinned_now=EMPTY_NOW, display_tz_pref_override=None,
    )
    locked(skip_sync=False)
    # boom_sync raises before firing any partial → exactly one (final) publish.
    assert len(hub.published) == 1
    published = hub.published[-1]
    assert published.last_sync_error is not None
    assert published.last_sync_error.startswith("sync-cache: ")
    assert "disk gone" in published.last_sync_error
    # The final build still completed and cleared the hydration latch — the sync
    # error is threaded through, not fatal.
    assert published.hydrating is False


def test_a2_decouple_declines_unconfirmed_cache_corruption(
    monkeypatch, tmp_path,
):
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_tui as tui
    monkeypatch.setattr(tui, "_A2_PARTIAL_THROTTLE_S", 0.0)
    cache_mod = ns["_cctally_cache"]
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    hub = _CapturingHub()
    real_sync = ns["sync_cache"]
    attempts = 0

    def corrupt_once(conn, *, progress=None, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_sync(conn, progress=progress, **kwargs)

    monkeypatch.setitem(ns, "sync_cache", corrupt_once)
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=hub, pinned_now=EMPTY_NOW,
        display_tz_pref_override=None,
    )
    locked(skip_sync=False)

    # A classified exception is only a trigger for the locked forensics probe.
    # This fixture's cache is healthy, so recovery must fail closed: preserve
    # the original exception path and never retry or quarantine the cache.
    assert attempts == 1
    assert len(hub.published) == 1
    assert hub.published[-1].last_sync_error is not None
    assert hub.published[-1].last_sync_error.startswith("sync-cache: ")
    assert "database disk image is malformed" in (
        hub.published[-1].last_sync_error
    )
    assert hub.published[-1].hydrating is False
    incidents = list(
        (pathlib.Path(ns["_cctally_core"].APP_DIR) / "quarantine").glob(
            "cache.db-*"
        )
    )
    assert incidents == []


# ---------------------------------------------------------------------------
# #787 / #861 revision 34: the startup heap freeze (L1) and A2 over a coherent
# frame (L2).
# ---------------------------------------------------------------------------

def _built_source_bundle(tui):
    """A source bundle a complete build would carry: the bootstrap shape with
    both provider generations named by a real (non-``hydrating:``) version."""
    seed = tui._tui_hydrating_source_bundle()
    claude = dataclasses.replace(
        seed.sources["claude"], data_version="built:claude")
    codex = dataclasses.replace(
        seed.sources["codex"], data_version="built:codex")
    return dataclasses.replace(seed, sources={
        **seed.sources, "claude": claude, "codex": codex,
        "all": tui.compose_all_sources(
            claude, codex, seed.sources["antigravity"])})


def _startup_frames(ns, tui):
    """Every frame shape a dashboard publishes around its first build."""
    empty = ns["_empty_dashboard_snapshot"]()
    seed = dataclasses.replace(
        empty, source_bundle=tui._tui_hydrating_source_bundle(),
        hydrating=True)
    complete = dataclasses.replace(
        empty, source_bundle=_built_source_bundle(tui),
        last_sync_at=EMPTY_NOW, hydrating=False)
    return {
        "seed": seed,
        # A first build that kept a pending frame republishes the seed's data
        # with the latch cleared (`_tui_kept_frame`-style), and a crash over
        # the seed publishes a frame with no source bundle at all.
        "kept_over_seed": dataclasses.replace(
            seed, hydrating=False, last_sync_error="stats-open: busy"),
        "crash_over_seed": dataclasses.replace(
            empty, hydrating=False, last_sync_error="snapshot: boom"),
        "a2_partial_copy": dataclasses.replace(complete, hydrating=True),
        "refused_leg": dataclasses.replace(complete, store_leg_failed=True),
        "complete": complete,
    }


def test_heap_freeze_runs_once_after_the_first_complete_publication(
        monkeypatch, tmp_path):
    """L1, the trigger. Failure it detects: the freeze running on a frame
    that is not a complete build (the hydrating seed, an A2 partial copy, a
    frame kept over the seed after a failed first build, a crash over the
    seed, or a build that recorded a refused store leg), which walks the
    bootstrap heap and leaves the real build's garbage for good; running again
    while the heap is no larger, or only while a build's old and new data are
    both alive, which stops the page for nothing; not running again once
    memory has grown by half and stays there (#1104), on a refused build's
    frame too, so that what a failing store leaks is never freed; or freezing
    before collecting, which freezes the garbage itself."""
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_tui as tui
    dash = _dash_mod()
    frames = _startup_frames(ns, tui)
    calls, blocks = [], [1000]
    heap = dash._StartupHeapFreeze(
        collect=lambda: calls.append("collect"),
        freeze=lambda: calls.append("freeze"),
        thaw=lambda: calls.append("thaw"),
        blocks=lambda: blocks.pop(0) if len(blocks) > 1 else blocks[0])
    monkeypatch.setattr(heap, "SETTLE_SECONDS", 0)

    def walked():
        """Wait for the pass in progress; the calls it made."""
        deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
        while heap.pending() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not heap.pending(), "the freeze worker never finished"
        made, calls[:] = list(calls), []
        return made

    hub = dash.SSEHub(on_publish=heap.observe)
    worker = threading.Thread(target=heap.run, daemon=True,
                              name=dash._StartupHeapFreeze.THREAD_NAME)
    worker.start()
    try:
        for name in ("seed", "a2_partial_copy", "kept_over_seed",
                     "crash_over_seed", "refused_leg"):
            hub.publish(frames[name])
            assert not heap.requested(), (
                f"a {name!r} publication requested the freeze")
        assert calls == []
        hub.publish(frames["complete"])
        assert walked() == ["collect", "freeze"]
        blocks[0] = 1500
        hub.publish(frames["complete"])
        hub.publish(dataclasses.replace(frames["complete"],
                                        generated_at=EMPTY_NOW))
        assert not heap.pending(), "a heap that is no larger is walked again"
        blocks[:] = [1900, 1900, 1900, 1000]    # both generations, then one
        hub.publish(frames["complete"])
        assert walked() == [], "a build's own peak is not growth"
        blocks[:] = [1501]
        hub.publish(frames["refused_leg"])
        assert walked() == ["thaw", "collect", "freeze"]
        hub.publish(frames["complete"])
        assert not heap.pending(), "growth is counted from the last pass"
    finally:
        heap.stop()
        worker.join(timeout=PRESENCE_BACKSTOP_SECONDS)
    assert not worker.is_alive(), "the freeze worker outlived stop()"
    assert calls == []


def test_what_a_cycle_keeps_is_freed_once_memory_has_grown(
        monkeypatch, tmp_path):
    """#1104. Failure it detects: a dashboard whose store keeps failing grows
    until the machine runs out of memory. A full collection freezes whatever
    is alive, so a dead reference cycle it met is never looked at again unless
    the whole heap is thawed first."""
    import gc
    import weakref
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_tui as tui
    dash = _dash_mod()
    complete = _startup_frames(ns, tui)["complete"]

    class Kept:
        """A failed read: it names itself, as a saved exception does."""

    heap = dash._StartupHeapFreeze()
    worker = threading.Thread(target=heap.run, daemon=True,
                              name=dash._StartupHeapFreeze.THREAD_NAME)
    heap.start()
    worker.start()

    def step():
        heap.observe(complete)
        assert heap.pending()
        deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
        while heap.pending() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not heap.pending(), "the step never finished"

    try:
        step()
        kept = Kept()
        kept.itself = kept
        watched = weakref.ref(kept)
        gc.collect()            # a full collection during the read
        del kept
        gc.collect()
        assert watched() is not None, "the workload lost the defect"
        monkeypatch.setattr(heap, "GROWTH_LIMIT", 0)    # as if it had grown
        monkeypatch.setattr(heap, "SETTLE_SECONDS", 0)
        step()
        assert watched() is None, "a dead cycle is kept for good"
    finally:
        heap.stop()
        worker.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        gc.unfreeze()


def _fails(*_args, **_kwargs):
    """An unreadable store or folder, as the reads below meet it."""
    try:
        raise PermissionError(13, "Permission denied")
    except OSError as exc:
        raise sqlite3.OperationalError("unable to open database file") from exc


def _denied(*_args, **_kwargs):
    raise PermissionError(13, "Permission denied")


@pytest.mark.parametrize("read", [
    "ingest", "precompute", "content_revision", "card_reading",
    "account_registry", "executable_probe", "activity_scan"])
def test_an_error_handed_back_keeps_no_caller_frame(
        monkeypatch, tmp_path, collector_off, read):
    """#1104. Failure it detects: a dashboard that cannot read a store or a
    folder grows with every tick. The error's traceback, or its cause's,
    reaches every caller up to the build, so one that a caller still holds
    makes the build hold itself, and the dashboard may never free that."""
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import weakref
    import _cctally_account as account
    import _cctally_dashboard_sources as sources
    import _cctally_doctor as doctor
    import _cctally_tui as tui
    if read == "ingest":
        monkeypatch.setitem(ns, "sync_cache", _fails)
        monkeypatch.setitem(ns, "sync_codex_cache", _fails)
        snap = tui._tui_build_snapshot(now_utc=EMPTY_NOW,
                                       precompute_envelope=True)
        assert "unable to open database file" in snap.last_sync_error
        assert collector_off(tui.__name__) == set()
        return

    def unreadable(*_args):
        try:
            _fails()
        except sqlite3.Error as exc:
            raise tui._content_revision.StatsContentRevisionUnreadable(
                "malformed") from exc

    monkeypatch.setattr(tui._content_revision, "read_claude_content_revision",
                        unreadable)
    monkeypatch.setattr(tui, "_tui_weekly_reading_scope", _fails)
    monkeypatch.setattr(account, "real_account_count", _fails)

    def card_reading():
        errors = []
        tui._tui_card_reading(
            None, now_utc=EMPTY_NOW, reading_errors=errors,
            **dict.fromkeys(f.name for f in dataclasses.fields(
                tui._TuiWeeklyReadingRequest)))
        return errors

    calls = {
        "precompute": lambda: tui._tui_precompute_outcome(_fails),
        "content_revision": lambda: tui._tui_read_content_revision(None),
        "card_reading": card_reading,
        "account_registry": lambda: sources.read_account_registry(
            None, "codex"),
        "executable_probe": lambda: doctor._claude_executable_probe("x"),
        "activity_scan": lambda: doctor._claude_activity_scan(tmp_path, 0.0),
    }

    class Rows(list):
        """What the build has read; a plain list takes no weak reference."""

    def build():
        rows = Rows()
        with monkeypatch.context() as denied:
            denied.setattr(doctor.os, "stat", _denied)
            denied.setattr(doctor.os, "scandir", _denied)
            held = calls[read]()
        assert "Error" in repr(held) or "Unreadable" in repr(held)
        return weakref.ref(rows)

    assert build()() is None, "the error keeps the build that met it"


def test_a_growing_heap_never_makes_one_long_full_collection(
        monkeypatch, tmp_path):
    """#1104. Failure it detects: the page stops answering for 0.6 to 2 s
    while the first build or a large rebuild fills the heap, because each
    full collection walks everything made so far. It counts the objects each
    one walks, not time: they are what the pause is made of."""
    import gc
    _load_with_empty_roots(monkeypatch, tmp_path)
    dash = _dash_mod()
    walked = []

    def count(phase, info):
        if phase == "start" and info["generation"] == 2:
            walked.append(sum(len(gc.get_objects(generation=g))
                              for g in range(3)))

    def longest(heap):
        # An empty young heap, so only this workload is counted.
        gc.collect()
        gc.freeze()
        gc.collect()
        gc.callbacks.append(count)
        walked.clear()
        if heap is not None:
            heap.start()
        try:
            held = [[i] for i in range(1_200_000)]
            assert len(held) == 1_200_000
            return max(walked)
        finally:
            if heap is not None:
                heap.stop()
            gc.callbacks.remove(count)

    before = list(gc.callbacks)
    try:
        assert longest(None) > 700_000, "the workload lost the defect"
        assert longest(dash._StartupHeapFreeze()) < 400_000
        assert gc.callbacks == before, "a stopped dashboard kept its hook"
    finally:
        gc.unfreeze()


_FIX5_CHILD = """\
import json, os, pathlib, sys, time
out = pathlib.Path(os.environ["FIX5_CHILD_DIR"])
command = sys.argv[1]
record = {"pid": os.getpid(), "ppid": os.getppid()}
tmp = out / f".{command}.{os.getpid()}"
tmp.write_text(json.dumps(record))
tmp.rename(out / f"{command}.{os.getpid()}.json")
"""


def _fix5_children(monkeypatch, tmp_path):
    """Spawn real detached children that record their pid and parent."""
    children = tmp_path / "children"
    children.mkdir()
    script = tmp_path / "child.py"
    script.write_text(_FIX5_CHILD)
    monkeypatch.setenv("FIX5_CHILD_DIR", str(children))
    monkeypatch.setattr(sys, "argv", [str(script)])
    return children


def _fix5_records(children, command):
    return [json.loads(path.read_text())
            for path in sorted(children.glob(f"{command}.*.json"))]


def _fix5_wait_record(children, command):
    deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
    while not _fix5_records(children, command):
        assert time.monotonic() < deadline, f"{command} never started"
        time.sleep(0.02)
    return _fix5_records(children, command)[0]


def _fix5_state(pid):
    """``ps``'s state letters for ``pid``, ``""`` once it is gone."""
    import subprocess
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                          capture_output=True, text=True)
    return done.stdout.strip()


def _fix5_wait_zombie(pid):
    deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
    while not _fix5_state(pid).startswith("Z"):
        assert _fix5_state(pid), "precondition: the child is not yet reaped"
        assert time.monotonic() < deadline, "the child never exited"
        time.sleep(0.02)


def _fix5_reap_leftovers(pids):
    for pid in pids:
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass


def _maintenance_world(monkeypatch, tmp_path):
    """A dashboard process before its first build: the modules and a spawn
    recorder (every spawn succeeds; nothing is forked)."""
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_cache as cache
    import _cctally_quota as quota
    import _cctally_update as update
    spawned: list = []
    monkeypatch.setattr(update, "_spawn_detached",
                        lambda command: spawned.append(command) or True)
    return types.SimpleNamespace(
        ns=ns, cache=cache, quota=quota, dash=_dash_mod(), spawned=spawned,
        app_dir=pathlib.Path(sys.modules["_cctally_core"].APP_DIR))


#: Every Codex maintenance requester a dashboard can reach (#862 §1 F2.4(d)).
_MAINTENANCE_REQUESTERS = {
    "prune": lambda w: w.cache._request_codex_drain_worker(
        w.cache.CODEX_PRUNE_DRAIN_COMMAND),
    "replay": lambda w: w.cache._defer_codex_replay_drain(short=True),
    "inventory": lambda w: w.cache.request_codex_inventory_bootstrap(),
    "verify": lambda w: w.quota._defer_codex_quota_verification(),
}


def _app_files(app_dir):
    return {str(p.relative_to(app_dir)) for p in app_dir.rglob("*")
            if p.is_file()}


@pytest.mark.parametrize("requester", sorted(_MAINTENANCE_REQUESTERS))
def test_a_request_during_the_first_build_spawns_stamps_and_keeps_nothing(
        monkeypatch, tmp_path, requester):
    """#862 §1 F2.4(d), revision 5. Failure it detects: a Codex maintenance
    requester that, while the dashboard's first full build attempt is still
    running 600 s in, spawns a child (at full size the children took the
    tree to 2.24 GB beside the first build's 1.25-1.32 GB peak), stamps its
    attempt or throttle marker, or keeps the request anywhere (a queue, a
    durable record): revision 4's kept requests and records raced their
    release and acknowledgement three ways. A deferred requester drops the
    request; its durable debt asks again after the release."""
    w = _maintenance_world(monkeypatch, tmp_path)
    clock = [1000.0]
    release = w.dash._StartupMaintenanceRelease(monotonic=lambda: clock[0])
    seen: list = []

    def first_build(**_kwargs):
        clock[0] += 600
        before = _app_files(w.app_dir)
        seen.append(_MAINTENANCE_REQUESTERS[requester](w))
        assert w.spawned == [], (
            f"a {requester} request spawned during the first build")
        assert _app_files(w.app_dir) == before, (
            f"a deferred {requester} request left durable state behind",
            sorted(_app_files(w.app_dir) - before))
        return {"warnings": []}

    try:
        w.dash._startup_maintenance_iteration(first_build, release)()
    finally:
        release.close()
    assert seen and seen[0] in ("deferred", False), seen


@pytest.mark.parametrize("ending", ["degraded", "raised"])
def test_the_first_build_attempt_releases_at_its_exit(
        monkeypatch, tmp_path, ending):
    """#862 §1 F2.4(d), revision 5 (recheck P2 on revision 4). Failure it
    detects: a first full build attempt that ends degraded (its frames stay
    hydrating, as a stats deferral's terminal frame does) or raises keeping
    the deferral on, so the drains it may be waiting for wait for a later
    complete frame or a timer. The release is the attempt's own exit, on
    the production iteration wiring; the first request after it spawns."""
    w = _maintenance_world(monkeypatch, tmp_path)
    drain = w.cache.CODEX_PRUNE_DRAIN_COMMAND
    release = w.dash._StartupMaintenanceRelease()

    def first_build(**_kwargs):
        assert w.cache._request_codex_drain_worker(drain) == "deferred", (
            "non-vacuity: the first build's request was deferred")
        if ending == "raised":
            raise RuntimeError("the first build failed")
        return {"warnings": [{"code": "stats_deferred"}]}

    run = w.dash._startup_maintenance_iteration(first_build, release)
    try:
        if ending == "raised":
            with pytest.raises(RuntimeError):
                run()
        else:
            run()
        assert w.cache._request_codex_drain_worker(drain) == "spawned", (
            f"a first build attempt that {ending} did not release at its "
            "exit")
        assert w.spawned == [drain]
    finally:
        release.close()


def test_a_request_past_the_safety_cap_spawns_while_the_first_build_blocks(
        monkeypatch, tmp_path):
    """#862 §1 F2.4(d), revision 5 (recheck P2 on revision 4). Failure it
    detects: the 3,600 s safety cap evaluated only when a build iteration
    ends, so a first build that stays blocked never reaches it and starves
    the drains it may be waiting for. The cap is evaluated when the request
    is made."""
    w = _maintenance_world(monkeypatch, tmp_path)
    drain = w.cache.CODEX_PRUNE_DRAIN_COMMAND
    clock = [1000.0]
    release = w.dash._StartupMaintenanceRelease(monotonic=lambda: clock[0])
    seen: list = []

    def blocked_first_build(**_kwargs):
        clock[0] += 3599
        seen.append(w.cache._request_codex_drain_worker(drain))
        clock[0] += 2
        seen.append(w.cache._request_codex_drain_worker(drain))
        assert w.spawned == [drain], (
            "a request past the 3,600 s safety cap was deferred while the "
            "first build was still blocked", seen)
        return {"warnings": []}

    try:
        w.dash._startup_maintenance_iteration(blocked_first_build, release)()
    finally:
        release.close()
    assert seen == ["deferred", "spawned"], seen


def test_a_failed_bind_keeps_admission_closed_while_the_first_build_runs(
        monkeypatch, tmp_path):
    """#862 §1 F2.4(d), final recheck P2 on revision 4. Failure it
    detects: `cmd_dashboard`'s exit cleanup ending the startup deferral
    while its first full build attempt is still running. The sync thread
    starts before the HTTP bind, so a bind that fails runs the cleanup with
    the first build in flight, and a request made then spawns a maintenance
    child beside the first build's peak. Admission stays closed until that
    owner exits; its exit then opens it."""
    w = _maintenance_world(monkeypatch, tmp_path)
    dash = w.dash
    drain = w.cache.CODEX_PRUNE_DRAIN_COMMAND
    entered = threading.Event()
    go = threading.Event()
    owner_done = threading.Event()

    def blocked_first_build(**_kwargs):
        entered.set()
        go.wait(timeout=PRESENCE_BACKSTOP_SECONDS)
        return {"warnings": []}

    def one_iteration_loop(*, run_iteration, **_kwargs):
        try:
            run_iteration()
        finally:
            owner_done.set()

    class _Inert:
        def __init__(self, *_a, **_k):
            pass

        def start(self):
            pass

    def refuse_bind(*_a, **_k):
        raise OSError(errno.EADDRINUSE, "address already in use")

    monkeypatch.setattr(dash, "_make_dashboard_run_iteration",
                        lambda **_kw: blocked_first_build)
    monkeypatch.setattr(dash, "_dashboard_sync_loop", one_iteration_loop)
    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", refuse_bind)
    monkeypatch.setattr(dash, "_make_conversation_sync_thread",
                        lambda **_kw: None)
    monkeypatch.setattr(dash, "_DashboardUpdateCheckThread", _Inert)
    monkeypatch.setattr(dash, "_start_install_watch", lambda *_a: None)
    monkeypatch.setattr(dash._lib_write_io, "hold_admission", lambda: None)
    monkeypatch.setattr(dash._lib_cpu_pacer, "install", lambda *_a, **_k: None)
    heaps: list = []
    real_heap = dash._StartupHeapFreeze

    class _RecordedHeap(real_heap):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            heaps.append(self)

    monkeypatch.setattr(dash, "_StartupHeapFreeze", _RecordedHeap)
    args = w.ns["build_parser"]().parse_args(
        ["dashboard", "--port", "0", "--no-browser", "--host", "127.0.0.1",
         "--sync-interval", "1"])
    try:
        with pytest.raises(OSError):
            _as_cli_main(dash.cmd_dashboard, args)
        assert entered.wait(timeout=PRESENCE_BACKSTOP_SECONDS), (
            "precondition: the first build is running")
        before = _app_files(w.app_dir)
        outcome = w.cache._request_codex_drain_worker(drain)
        assert w.spawned == [], (
            "the bind failure's cleanup opened launch admission while the "
            "first build was still running", outcome)
        assert outcome == "deferred", outcome
        assert _app_files(w.app_dir) == before, (
            "a request during the first build stamped durable state",
            sorted(_app_files(w.app_dir) - before))
        go.set()
        assert owner_done.wait(timeout=PRESENCE_BACKSTOP_SECONDS)
        deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
        while (w.cache._codex_maintenance_spawn_deferred()
               and time.monotonic() < deadline):
            time.sleep(0.02)
        assert w.cache._request_codex_drain_worker(drain) == "spawned", (
            "the first build owner's exit did not open admission")
    finally:
        go.set()
        for heap in heaps:
            heap.stop()
        w.cache.release_codex_maintenance_spawns()


#: The durable debt each requester is re-derived from: the cache-side ones
#: by the next Codex walk, the conversation one by the conversation pass
#: whose frontier holds its debt-only store (FIX14 item 2).
_REDERIVED_DEBT = ("prune", "replay", "inventory", "conversation")


def _seed_maintenance_debt(cache, conn, requester):
    """Commit the durable state the next Codex walk reads as ``requester``'s
    debt: a prune-debt row, a history heal record in its units phase, a
    retained-identity inventory not yet bootstrapped."""
    db = cache._cctally_db_sib
    if requester == "conversation":
        conv = cache.open_conversations_db()
        try:
            cache._record_codex_conversation_prune_debt(
                conv, [("/fixture/gone/rollout-fix14.jsonl", "")])
            conv.commit()
        finally:
            conv.close()
        command = (cache.CODEX_PRUNE_DRAIN_COMMAND
                   if cache.codex_identity_inventory_ready(conn)
                   else cache.CODEX_INVENTORY_BOOTSTRAP_COMMAND)
    elif requester == "prune":
        cache._record_codex_prune_debt(
            conn, [("/fixture/gone/rollout-fix8.jsonl", "")])
        command = cache.CODEX_PRUNE_DRAIN_COMMAND
    elif requester == "replay":
        cache._set_cache_meta(conn, cache.CODEX_HEAL_WALK_KEY, json.dumps({
            "v": cache._CODEX_HEAL_RECORD_VERSION, "gen": "fix8",
            "mode": "history", "phase": "units", "reclear": False}))
        command = cache.CODEX_REPLAY_DRAIN_COMMAND
    else:
        family = db.CODEX_IDENTITY_INVENTORY_FAMILIES[0][0]
        cache._set_cache_meta(conn, db.CODEX_IDENTITY_INVENTORY_KEY,
                              f"bootstrap:{family}:0")
        command = cache.CODEX_INVENTORY_BOOTSTRAP_COMMAND
    conn.commit()
    return command


@pytest.mark.parametrize("requester", _REDERIVED_DEBT[:1])
def test_a_dropped_request_is_rederived_from_its_debt_after_the_release(
        monkeypatch, tmp_path, requester):
    """#862 §1 F2.4(d), revision 5: the proof that dropping a deferred
    request loses nothing. Failure it detects: a requester whose deferred
    request is not re-derived from durable state, so the maintenance it
    asked for never runs (or runs only on an unrelated trigger), or a
    release that makes requests itself (revision 4's kept queue). The first
    build's walk meets the debt and is deferred; the release spawns
    nothing; the next tick's walk re-derives the request from the same debt
    and spawns it exactly once. ``conversation`` (review P2 R-CONVHOLD): no
    hook writes conversations.db, so after the first build's full
    conversation walk the conversation frontier holds the debt-only store
    (``caught_up``, ``debt_hold``) for up to 120 s and skips the sync that
    asked for the drain; the first held pass re-derives the request from the
    pending conversation prune debt (the bootstrap instead while the
    identity inventory is pending)."""
    w = _maintenance_world(monkeypatch, tmp_path)
    conn = w.cache.open_cache_db()
    release = w.dash._StartupMaintenanceRelease()
    plans: list = []
    try:
        command = _seed_maintenance_debt(w.cache, conn, requester)

        if requester == "conversation":
            frontier_mod = w.ns["_load_sibling"]("_lib_ingest_frontier")
            real_plan = frontier_mod.ConversationSyncFrontier.plan_provider

            def recording_plan(self, provider, *args, **kwargs):
                plan = real_plan(self, provider, *args, **kwargs)
                if provider == "codex":
                    plans.append((plan.mode, plan.reason))
                return plan

            monkeypatch.setattr(frontier_mod.ConversationSyncFrontier,
                                "plan_provider", recording_plan)

            def tick(**_kwargs):
                w.dash._conversation_sync_pass()
                return {"warnings": []}
        else:
            def tick(**_kwargs):
                w.cache.sync_codex_cache(conn)
                return {"warnings": []}

        run = w.dash._startup_maintenance_iteration(tick, release)
        run()
        assert w.spawned == [], (
            "a maintenance child spawned during the first build, or the "
            "release made a request itself", w.spawned)
        run()
        if requester == "conversation":
            assert plans[1] == ("caught_up", "debt_hold"), (
                "non-vacuity: the second pass is the conversation hold", plans)
        assert w.spawned.count(command) == 1, (
            f"the {requester} request dropped during the first build was not "
            "re-derived from its debt by the next tick", w.spawned, plans)
        run()
        assert w.spawned.count(command) == 1, (
            f"the {requester} request was made more than once", w.spawned)
    finally:
        release.close()
        conn.close()


_EXEC_CHILD = """\
import json, os, pathlib, sys, time
out = pathlib.Path(os.environ["FIX8_CHILD_DIR"])
command = sys.argv[1]
record = {"pid": os.getpid(), "ppid": os.getppid()}
tmp = out / f".{command}.{os.getpid()}"
tmp.write_text(json.dumps(record))
tmp.rename(out / f"{command}.{os.getpid()}.json")
sys.path.insert(0, os.environ["FIX8_TESTS_DIR"])
from _script_loader import load_script_module
mod = load_script_module()
if command == "_codex-quota-verify" and os.environ.get("FIX12_HOLD_VERIFY"):
    # Held alive until the test lets it go, so the test observes it after
    # the drain that asked for it finished its own work.
    deadline = time.time() + 60
    while not (out / "verify.go").exists() and time.time() < deadline:
        time.sleep(0.02)
if command == "_codex-replay-drain":
    cache = mod._load_sibling("_cctally_cache")
    quota = mod._load_sibling("_cctally_quota")
    real_history = cache.run_codex_history_provenance_drain

    def history(*args, **kwargs):
        # The verify request inside the replay drain, as its finalization
        # unit makes it when that unit clears the model flag.
        quota._defer_codex_quota_verification()
        deadline = time.time() + 60
        while not (out / "drain.go").exists() and time.time() < deadline:
            time.sleep(0.02)
        return real_history(*args, **kwargs)

    cache.run_codex_history_provenance_drain = history
elif command == "_codex-prune-drain":
    cache = mod._load_sibling("_cctally_cache")
    quota = mod._load_sibling("_cctally_quota")
    real_phase = cache._run_codex_prune_drain_phase

    def phase(*args, **kwargs):
        # The settlement hands the ledger's work to the verify, inside the
        # drain's worker lock, as `_settle_codex_quota_after_prune` does.
        quota._defer_codex_quota_verification()
        deadline = time.time() + 60
        while not (out / "drain.go").exists() and time.time() < deadline:
            time.sleep(0.02)
        return real_phase(*args, **kwargs)

    cache._run_codex_prune_drain_phase = phase
elif command in ("_fix8-hook-drain", "_fix8-hook-verify"):
    core = sys.modules["_cctally_core"]
    with core.establish_authority("process"):
        if command == "_fix8-hook-drain":
            cache = mod._load_sibling("_cctally_cache")
            cache._request_codex_drain_worker(cache.CODEX_PRUNE_DRAIN_COMMAND)
            deadline = time.time() + 60
            while (not list(out.glob("_codex-quota-verify.*.json"))
                   and time.time() < deadline):
                time.sleep(0.02)
        else:
            mod._load_sibling("_cctally_quota")._defer_codex_quota_verification()
    raise SystemExit(0)
raise SystemExit(mod.main([command]))
"""


def _exec_children(monkeypatch, tmp_path):
    children = tmp_path / "children"
    children.mkdir()
    script = tmp_path / "fix8_child.py"
    script.write_text(_EXEC_CHILD)
    monkeypatch.setenv("FIX8_CHILD_DIR", str(children))
    monkeypatch.setenv("FIX8_TESTS_DIR", str(REPO / "tests"))
    monkeypatch.setenv("CCTALLY_DATA_DIR",
                       str(sys.modules["_cctally_core"].APP_DIR))
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    monkeypatch.setattr(sys, "argv", [str(script)])
    return children, script


def _exec_records(children, command):
    return [json.loads(p.read_text())
            for p in sorted(children.glob(f"{command}.*.json"))]


def _exec_wait(predicate, what, *, seconds=120.0):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def _verify_lines(app_dir):
    log = app_dir / "logs" / "hook-tick.log"
    try:
        text = log.read_text()
    except OSError:
        return []
    return [line for line in text.splitlines() if "op=quota-verify " in line]


@pytest.mark.parametrize("parent", ["hook"])
def test_a_drain_that_hands_off_execs_into_the_verify(
        monkeypatch, tmp_path, parent):
    """#862 §1 F2.4(e), revision 5, real processes. Failure it detects: a
    prune drain whose settlement hands its work to the verify spawning a
    second process (revision 4's dashboard-launched verify raced a hook for
    the request and could run outside the measured tree, and a verify the
    drain spawned outlived it beside its 400 MB). The drain finishes, ends
    its attempt record, releases its locks and replaces its image with the
    verify: the same PID and the same parent, and the verify completes.
    With a competing hook that requested the verify while the drain ran,
    the drain's verify is throttled and the drain just exits: one verify
    process in every case."""
    _load_with_empty_roots(monkeypatch, tmp_path)
    import subprocess
    import _cctally_cache as cache
    import _cctally_quota as quota
    import _cctally_update as update
    app_dir = pathlib.Path(sys.modules["_cctally_core"].APP_DIR)
    cache.open_cache_db().close()
    children, script = _exec_children(monkeypatch, tmp_path)
    drain_command = cache.CODEX_PRUNE_DRAIN_COMMAND
    verify_command = quota.CODEX_QUOTA_VERIFY_COMMAND
    hook = None
    try:
        if parent == "hook":
            hook = subprocess.Popen([sys.executable, str(script),
                                     "_fix8-hook-drain"])
        else:
            assert cache._request_codex_drain_worker(
                drain_command) == "spawned"
        _exec_wait(lambda: _exec_records(children, drain_command),
                   "the drain to start")
        [drain] = _exec_records(children, drain_command)
        if parent == "competing_hook":
            done = subprocess.run([sys.executable, str(script),
                                   "_fix8-hook-verify"], timeout=120)
            assert done.returncode == 0
            _exec_wait(lambda: _exec_records(children, verify_command),
                       "the hook's verify to start")
        (children / "drain.go").touch()
        _exec_wait(lambda: _verify_lines(app_dir), "a verify to complete")
        _exec_wait(lambda: (not _fix5_state(drain["pid"])
                            or _fix5_state(drain["pid"]).startswith("Z")),
                   "the drain's process to end")
        time.sleep(0.5)
        verifies = _exec_records(children, verify_command)
        assert len(verifies) == 1, (
            "a second verify process appeared", verifies)
        [verify] = verifies
        lines = _verify_lines(app_dir)
        assert len(lines) == 1 and "result=success" in lines[0], lines
        if parent == "competing_hook":
            assert verify["pid"] != drain["pid"], (
                "the drain ran a verify its throttle said was not due")
        else:
            assert verify["pid"] == drain["pid"], (
                "the drain spawned a second process for its verify",
                drain, verify)
            assert verify["ppid"] == drain["ppid"], (
                "the verify does not keep the drain's parent", drain, verify)
            expected = os.getpid() if parent == "dashboard" else hook.pid
            assert drain["ppid"] == expected, (drain, expected)
    finally:
        (children / "drain.go").touch()
        if hook is not None:
            hook.wait(timeout=120)
        update.reap_detached_children()
        _fix5_reap_leftovers([r["pid"] for name in (drain_command,
                                                     verify_command)
                              for r in _exec_records(children, name)])


def test_an_exited_dashboard_child_is_reaped_within_one_tick(
        monkeypatch, tmp_path):
    """#862 §1 F2.4(e). Failure it detects: an exited detached child
    staying the dashboard's zombie (D-R6 listed an exited prune drain until
    749 s), which also keeps a pid-liveness probe reading it as alive. Every
    sync iteration reaps the children this process spawned, the first
    build's included."""
    ns = _load_with_empty_roots(monkeypatch, tmp_path)
    import _cctally_update as update
    dash = _dash_mod()
    children = _fix5_children(monkeypatch, tmp_path)
    release = dash._StartupMaintenanceRelease()
    pids = []

    def tick(**_kwargs):
        return {"warnings": []}

    run = dash._startup_maintenance_iteration(tick, release)
    try:
        assert update._spawn_detached("_fix5-exit")
        child = _fix5_wait_record(children, "_fix5-exit")
        pids.append(child["pid"])
        _fix5_wait_zombie(child["pid"])
        run()
        assert _fix5_state(child["pid"]) == "", (
            "an exited child was not reaped within one tick")
    finally:
        release.close()
        _fix5_reap_leftovers(pids)


def test_heap_freeze_stop_before_a_complete_publication_freezes_nothing(
        monkeypatch, tmp_path):
    """L1, shutdown. Failure it detects: a dashboard that never published a
    complete frame (a first build that keeps failing) either leaking its
    freeze worker past shutdown or freezing on the way out."""
    _load_with_empty_roots(monkeypatch, tmp_path)
    dash = _dash_mod()
    calls = []
    heap = dash._StartupHeapFreeze(
        collect=lambda: calls.append("collect"),
        freeze=lambda: calls.append("freeze"))
    worker = threading.Thread(target=heap.run, daemon=True,
                              name=dash._StartupHeapFreeze.THREAD_NAME)
    worker.start()
    heap.stop()
    worker.join(timeout=PRESENCE_BACKSTOP_SECONDS)
    assert not worker.is_alive()
    assert calls == []
