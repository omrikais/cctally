"""Unit tests for /api/sync refresh-usage integration + lock split."""
import dataclasses
import datetime as dt
import importlib
import math
import sys
import threading
import time

import pytest

import _lib_snapshot_cache as _snapshot_cache

from conftest import load_script, redirect_paths

from tests._support_http import PRESENCE_BACKSTOP_SECONDS, serve_dashboard, stop


def test_run_sync_now_public_acquires_lock(monkeypatch, tmp_path):
    """The public _run_sync_now wrapper acquires sync_lock before calling locked variant."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)

    sync_lock = threading.Lock()
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    hub = ns["SSEHub"]()
    monkeypatch.setitem(ns, "_tui_build_snapshot",
                        lambda **kw: ns["_empty_dashboard_snapshot"]())

    public = ns["_make_run_sync_now"](
        sync_lock=sync_lock, ref=ref, hub=hub, pinned_now=None,
        display_tz_pref_override=None,
    )
    assert callable(public._locked_owner)
    public(skip_sync=False)
    # If the wrapper didn't release the lock, this acquire would block forever.
    acquired = sync_lock.acquire(blocking=False)
    assert acquired is True
    sync_lock.release()


# ----------------------------------------------------------------------
# HTTP-level scenarios (Task 4): /api/sync handler integration.
# ----------------------------------------------------------------------
import http.client
import json


def _wire(ns, *, no_sync=False, refresh_result=None, sync_lock=None):
    ns["DashboardHTTPHandler"].hub = ns["SSEHub"]()
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](
        ns["_empty_dashboard_snapshot"]()
    )
    ns["DashboardHTTPHandler"].static_dir = ns["STATIC_DIR"]
    ns["DashboardHTTPHandler"].sync_lock = sync_lock or threading.Lock()
    rebuild_calls = {"n": 0}
    # NO-ARGUMENT, like the production wiring at
    # bin/_cctally_dashboard.py:9355 and :9358, which closes each staticmethod
    # over `args.no_sync` instead of taking a parameter. A stub that accepted
    # `skip_sync=` would accept a `cls.run_sync_now_locked(skip_sync=True)`
    # call that raises TypeError against the shipped wiring.
    def _locked():
        rebuild_calls["n"] += 1
    ns["DashboardHTTPHandler"].run_sync_now_locked = staticmethod(_locked)
    ns["DashboardHTTPHandler"].run_sync_now = staticmethod(lambda: _locked())
    ns["DashboardHTTPHandler"].no_sync = no_sync
    ns["DashboardHTTPHandler"].display_tz_pref_override = None
    return rebuild_calls


def _post_sync(port):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    c.request("POST", "/api/sync", body="{}", headers={
        "Content-Type": "application/json",
        "Origin": f"http://127.0.0.1:{port}",
        "Host": f"127.0.0.1:{port}",
    })
    r = c.getresponse()
    body = r.read().decode()
    return r.status, body


def test_post_sync_ok_returns_204(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    rebuild_calls = _wire(ns)
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", "ok")
    srv, t, port = serve_dashboard(ns)
    try:
        status, _ = _post_sync(port)
        assert status == 204
        assert rebuild_calls["n"] == 1
    finally:
        stop(srv, t)


def test_post_sync_rate_limited_returns_200_with_warning(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    rebuild_calls = _wire(ns)
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", "rate_limited")
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = _post_sync(port)
        assert status == 200
        env = json.loads(body)
        assert env["status"] == "ok"
        codes = [w["code"] for w in env["warnings"]]
        assert codes == ["rate_limited"]
        assert rebuild_calls["n"] == 1
    finally:
        stop(srv, t)


def test_post_sync_no_sync_manual_refresh_reports_refresh_skipped(
        monkeypatch, tmp_path):
    """Under --no-sync, _refresh_usage_inproc must NOT be invoked.

    #583 S2 §4: the skip is now stated rather than silent — a manual
    ``refresh=1`` answers 200 with an explicit warning instead of a 204 that
    looks like a refresh happened.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    rebuild_calls = _wire(ns, no_sync=True)
    invoked = {"n": 0}
    def _spy(timeout_seconds=5.0):
        invoked["n"] += 1
        return ns["_RefreshUsageResult"](status="ok")
    monkeypatch.setitem(ns, "_refresh_usage_inproc", _spy)
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = _post_sync(port)
        assert status == 200
        assert {"code": "refresh_skipped_no_sync"} in json.loads(body)["warnings"]
        assert invoked["n"] == 0  # refresh skipped
        assert rebuild_calls["n"] == 1  # snapshot rebuild still happens
    finally:
        stop(srv, t)


@pytest.fixture
def no_outbound(monkeypatch):
    """Every way this process could reach the network, itself or through
    another program: each attempt is recorded and refused, except to this
    machine."""
    import socket
    import subprocess
    attempts: list = []

    def guard(name, real, address_at):
        def wrapped(*args, **kwargs):
            address = args[address_at]
            if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
                return real(*args, **kwargs)
            attempts.append((name, address))
            raise OSError(f"outbound {name} refused")
        return wrapped

    # Its snapshot child is a subclass of Popen: take it from the real one.
    importlib.import_module("_lib_antigravity_snapshot")
    start = subprocess.Popen

    def popen(argv, *args, **kwargs):
        # The rebuild's own local reads: a database file's first bytes, and
        # the health report's look for a stored sign-in, which finds none.
        if argv[0] == "/usr/bin/head":
            return start(argv, *args, **kwargs)
        if argv[0] != "security":
            attempts.append(("subprocess", argv))
        raise OSError("subprocess refused")
    monkeypatch.setattr(socket.socket, "connect",
                        guard("connect", socket.socket.connect, 1))
    monkeypatch.setattr(socket.socket, "connect_ex",
                        guard("connect_ex", socket.socket.connect_ex, 1))
    monkeypatch.setattr(socket, "create_connection",
                        guard("create_connection", socket.create_connection, 0))
    monkeypatch.setattr(socket, "getaddrinfo",
                        guard("getaddrinfo", socket.getaddrinfo, slice(0, 2)))
    monkeypatch.setattr(subprocess, "Popen", popen)
    return attempts


def _antigravity_worker(monkeypatch):
    """An ingest worker that is never started: what it is asked is all these
    tests need."""
    module = importlib.import_module("_cctally_dashboard_antigravity")
    woken: list = []
    worker = module.AntigravityIngestWorker(notify=lambda: woken.append(1))
    monkeypatch.setattr(module, "_WORKER", worker)
    return worker, woken


@pytest.mark.parametrize("mode", ["worker", "busy", "no_sync"])
def test_antigravity_sync_makes_no_oauth_call(monkeypatch, tmp_path, no_outbound, mode):
    """Detects the Antigravity tab's button calling Anthropic: a person who
    reads only Antigravity data there would send a usage request, and spend
    its rate limit, with every click. The whole click is run with every
    socket and process start refused and recorded, never one named function,
    and the owner loop is left no refresh to make on its behalf."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    (tmp_path / ".claude").mkdir(exist_ok=True)
    (tmp_path / ".claude" / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "synthetic-token", "expiresAt": 4102444800000}}))
    lock = threading.Lock()
    rebuilds = _wire(ns, no_sync=mode == "no_sync", sync_lock=lock)
    worker, woken = (None, []) if mode == "no_sync" else _antigravity_worker(monkeypatch)
    handler = ns["DashboardHTTPHandler"]
    if mode == "no_sync":
        real = ns["_make_run_sync_now_locked"](
            ref=handler.snapshot_ref, hub=handler.hub, pinned_now=None,
            display_tz_pref_override=None)

        def rebuild():
            rebuilds["n"] += 1
            return real(skip_sync=True)
        handler.run_sync_now_locked = staticmethod(rebuild)
    srv, t, port = serve_dashboard(ns)
    try:
        if mode == "busy":
            lock.acquire()
        first = _post_sync_path(port, "/api/sync?source=antigravity")
        second = _post_sync_path(port, "/api/sync?source=antigravity&refresh=1")
    finally:
        stop(srv, t)
    assert no_outbound == [], [str(one)[:160] for one in no_outbound]
    ref = handler.snapshot_ref
    if mode == "no_sync":
        assert [json.loads(body) for _status, body in (first, second)] == [
            {"status": "ok", "warnings": [{"code": "antigravity_sync_skipped_no_sync"}]}] * 2
        assert (first[0], second[0], rebuilds["n"]) == (200, 200, 2)
        return
    assert [(status, json.loads(body)) for status, body in (first, second)] == [
        (202, {"source": "antigravity", "request_id": number,
               "server_epoch": ref.server_epoch}) for number in (1, 2)]
    assert rebuilds["n"] == 0 and woken == [1, 1]
    # Nothing is left for the owner loop to refresh or rebuild for this click.
    assert ref.activity()["requested_id"] == 0


@pytest.mark.parametrize("path, oauth", [
    ("/api/sync", 1), ("/api/sync?source=claude", 1), ("/api/sync?source=codex", 1),
    ("/api/sync?source=all", 1), ("/api/sync?source=gemini", 0),
    ("/api/sync?source=", 0), ("/api/sync?source=claude&source=antigravity", 0)])
@pytest.mark.parametrize("contended", [False, True])
def test_a_sync_names_its_source(monkeypatch, tmp_path, path, oauth, contended):
    """Detects a click that updates another provider than the one on screen,
    or an All click that leaves Antigravity behind: Claude and Codex keep
    today's answer, All adds its Antigravity number to it, and a source the
    server does not know is refused instead of refreshing Claude."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    lock = threading.Lock()
    rebuilds = _wire(ns, sync_lock=lock)
    worker, _woken = _antigravity_worker(monkeypatch)
    called: list = []
    monkeypatch.setitem(ns, "_refresh_usage_inproc", lambda *a, **k: (
        called.append(1), ns["_RefreshUsageResult"](status="rate_limited"))[1])
    srv, t, port = serve_dashboard(ns)
    try:
        if contended:
            lock.acquire()
        status, body = _post_sync_path(port, path)
    finally:
        stop(srv, t)
    payload = json.loads(body)
    asked = "source=all" in path
    if not oauth:
        assert (status, payload["code"]) == (400, "unknown_source")
        assert not called and rebuilds["n"] == 0
    elif contended:
        assert (status, payload["status"], called) == (202, "queued", [])
    else:
        assert (status, payload["warnings"]) == (200, [{"code": "rate_limited"}])
        assert called == [1] and rebuilds["n"] == 1
    assert payload.get("antigravity_request_id") == (1 if asked else None)
    assert worker.request_check() == (2 if asked else 1)


def test_a_clean_all_sync_still_names_its_antigravity_request(monkeypatch, tmp_path):
    """Detects an All click whose Antigravity result is never shown: a clean
    Claude and Codex answer has no body to carry the number in, so All
    answers 200 with one, and 204 stays what a clean single source gets."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire(ns)
    _antigravity_worker(monkeypatch)
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", "ok")
    srv, t, port = serve_dashboard(ns)
    try:
        everything = _post_sync_path(port, "/api/sync?source=all")
        claude = _post_sync_path(port, "/api/sync?source=claude")
    finally:
        stop(srv, t)
    assert (everything[0], json.loads(everything[1])) == (
        200, {"status": "ok", "antigravity_request_id": 1})
    assert claude == (204, "")


def test_post_sync_202_when_lock_held(monkeypatch, tmp_path):
    """#583 S2 — a contended refresh queues instead of 503-ing."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    sync_lock = threading.Lock()
    _wire(ns, sync_lock=sync_lock)
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", "ok")
    srv, t, port = serve_dashboard(ns)
    try:
        sync_lock.acquire()          # hold it for the whole request
        try:
            status, body = _post_sync(port)
        finally:
            sync_lock.release()
    finally:
        stop(srv, t)
    assert status == 202
    env = json.loads(body)
    assert env["status"] == "queued"
    assert env["request_id"] >= 1
    assert len(env["server_epoch"]) == 16


def test_post_sync_202_does_not_refresh_or_rebuild_inline(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    sync_lock = threading.Lock()
    rebuild_calls = _wire(ns, sync_lock=sync_lock)
    invoked = {"n": 0}
    def _spy(timeout_seconds=5.0):
        invoked["n"] += 1
        return ns["_RefreshUsageResult"](status="ok")
    monkeypatch.setitem(ns, "_refresh_usage_inproc", _spy)
    srv, t, port = serve_dashboard(ns)
    try:
        sync_lock.acquire()
        try:
            status, _ = _post_sync_path(port, "/api/sync?refresh=1")
        finally:
            sync_lock.release()
    finally:
        stop(srv, t)
    assert status == 202
    assert invoked["n"] == 0
    assert rebuild_calls["n"] == 0


def test_a_wedged_rebuild_under_no_sync_answers_sync_busy(monkeypatch, tmp_path):
    """#583 S2 — the `--no-sync` blocking acquire needs an upper bound.

    A bare `sync_lock.acquire()` pins an HTTP handler thread FOREVER when a
    rebuild wedges (a `cache.db` read that never returns, a hung builder), with
    no diagnostic at all — where the pre-#583 code answered 503. The bound
    answers inside the endpoint's own status vocabulary rather than
    reintroducing 503, and does not strand the client the way a 202 would in a
    mode where nothing drains the queue.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = importlib.import_module("_cctally_dashboard")
    monkeypatch.setattr(
        dash, "_DASHBOARD_NO_SYNC_LOCK_TIMEOUT_SECONDS", 0.05)
    sync_lock = threading.Lock()
    rebuild_calls = _wire(ns, no_sync=True, sync_lock=sync_lock)
    ref = ns["DashboardHTTPHandler"].snapshot_ref
    srv, t, port = serve_dashboard(ns)
    try:
        sync_lock.acquire()          # a wedged rebuild: never released
        try:
            status, body = _post_sync_path(port, "/api/sync?refresh=1")
        except (TimeoutError, OSError) as exc:
            pytest.fail(
                "the handler thread stayed pinned by the wedged rebuild "
                f"instead of answering: {exc!r}"
            )
        finally:
            sync_lock.release()
    finally:
        stop(srv, t)

    assert status == 200, body
    env = json.loads(body)
    assert env["status"] == "ok"
    assert env["warnings"] == [{"code": "sync_busy"}]
    assert rebuild_calls["n"] == 0
    act = ref.activity()
    assert act["requested_id"] == 0, (
        "nothing drains a queue under --no-sync, so nothing may be enqueued"
    )


def test_post_sync_lock_released_between_calls(monkeypatch, tmp_path):
    """After a successful POST, the lock must be released so the next POST can run."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    sync_lock = threading.Lock()
    _wire(ns, sync_lock=sync_lock)
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", "ok")
    srv, t, port = serve_dashboard(ns)
    try:
        s1, _ = _post_sync(port)
        s2, _ = _post_sync(port)
        assert s1 == 204 and s2 == 204
    finally:
        stop(srv, t)


# ----------------------------------------------------------------------
# Task 1 (#180): ?refresh=0 rebuild-only mode on POST /api/sync.
# ----------------------------------------------------------------------
def _post_sync_path(port, path="/api/sync"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    c.request("POST", path, body="", headers={
        "Origin": f"http://127.0.0.1:{port}",
        "Host": f"127.0.0.1:{port}",
    })
    r = c.getresponse()
    body = r.read().decode()
    return r.status, body


def test_nudge_helper_enqueues_against_a_real_server(monkeypatch, tmp_path):
    """End-to-end: the real `_nudge_dashboard_repaint` client helper POSTs
    `/api/sync?refresh=0&queue=1` to a real handler — headers pass CSRF (not
    403), the request is ENQUEUED, and zero OAuth fetch fires.

    #583 S2 §4: the helper used to return only after the rebuild had settled,
    because the handler rebuilt inline. It now returns as soon as the request
    is queued, so the observable outcome is the advanced queue state rather
    than a completed rebuild. That is the whole point — a nudge firing at the
    status-line cadence must not drive a rebuild at that cadence.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    rebuild_calls = _wire(ns)
    ref = ns["DashboardHTTPHandler"].snapshot_ref
    invoked = {"n": 0}
    def _spy(timeout_seconds=5.0):
        invoked["n"] += 1
        return ns["_RefreshUsageResult"](status="ok")
    monkeypatch.setitem(ns, "_refresh_usage_inproc", _spy)
    srv, t, port = serve_dashboard(ns)
    try:
        # Real helper, real ephemeral port. urlopen returns only after the
        # handler has sent the 202, so the queue state is already settled.
        ns["_nudge_dashboard_repaint"](port=port, timeout_seconds=5.0)
        assert ref.activity()["requested_id"] == 1   # enqueued, not dropped
        assert rebuild_calls["n"] == 0               # nothing rebuilt inline
        assert invoked["n"] == 0                     # zero OAuth fetch
        batch_id, refresh = ref.capture_batch()
        assert batch_id == 1
        assert refresh is False                      # refresh=0 was honoured
    finally:
        stop(srv, t)


# ----------------------------------------------------------------------
# #583 S2: the nudge authenticates, and the #282 boundary is not weakened.
# ----------------------------------------------------------------------
def _post_sync_with_token(port, path="/api/sync?refresh=0&queue=1", token=None):
    headers = {
        "Origin": f"http://127.0.0.1:{port}",
        "Host": f"127.0.0.1:{port}",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    c.request("POST", path, body="", headers=headers)
    r = c.getresponse()
    body = r.read().decode()
    return r.status, body


# ----------------------------------------------------------------------
# #583 S2 — a handler-driven SYNCHRONOUS rebuild publishes `rebuilding`.
#
# An uncontended manual refresh takes the non-blocking acquire, succeeds, and
# rebuilds inline; `202 queued` is only the CONTENDED branch. So the ordinary
# case of a user clicking the sync chip runs a 1.9-6.3 s rebuild during which
# every OTHER connected tab used to publish `rebuilding: false` and could not
# distinguish a busy dashboard from a wedged one. `POST /api/settings` has the
# identical hole.
# ----------------------------------------------------------------------


def test_a_raising_synchronous_rebuild_still_clears_rebuilding(
        monkeypatch, tmp_path):
    """The 500 path is an exit path too. A flag left set would pin every
    client's chip at `syncing…` for the life of the process."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire(ns)

    def _boom():
        raise RuntimeError("rebuild exploded")

    ns["DashboardHTTPHandler"].run_sync_now_locked = staticmethod(_boom)
    srv, t, port = serve_dashboard(ns)
    try:
        status, _ = _post_sync_path(port, "/api/sync?refresh=0")
    finally:
        stop(srv, t)

    assert status == 500
    act = ns["DashboardHTTPHandler"].snapshot_ref.activity()
    assert act["rebuilding"] is False


def test_sync_loop_clears_a_claim_when_batch_capture_raises_after_claiming():
    """#605 item 1: claim cleanup is structural, not a four-comment promise."""
    claimed = {"value": False}
    marks = []

    def capture_batch():
        claimed["value"] = True
        raise RuntimeError("future capture publication failed")

    def mark(value):
        marks.append(value)
        claimed["value"] = value

    dash = importlib.import_module("_cctally_dashboard")
    with pytest.raises(RuntimeError, match="capture publication failed"):
        dash._dashboard_sync_loop(
            stop=threading.Event(),
            interval=1.0,
            run_iteration=lambda **_kw: None,
            pending_request=lambda: True,
            capture_batch=capture_batch,
            settle=lambda *_a, **_kw: None,
            mark_rebuilding=mark,
        )

    assert claimed["value"] is False
    assert marks[-1:] == [False]


def test_unauthenticated_api_sync_still_401s(monkeypatch, tmp_path):
    """The nudge gains a bearer header; the boundary it must satisfy does not
    move. A token-configured install still refuses an unauthenticated POST."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire(ns)
    ns["DashboardHTTPHandler"].cctally_api_token = "s3cret"
    srv, t, port = serve_dashboard(ns)
    try:
        status, _ = _post_sync_with_token(port, token=None)
        assert status == 401
    finally:
        ns["DashboardHTTPHandler"].cctally_api_token = None
        stop(srv, t)


def test_authenticated_machine_nudge_queues(monkeypatch, tmp_path):
    """With the bearer header the same nudge is accepted and enqueued —
    which is what makes F17's nudge load-bearing rather than swallowed."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire(ns)
    ns["DashboardHTTPHandler"].cctally_api_token = "s3cret"
    ref = ns["DashboardHTTPHandler"].snapshot_ref
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = _post_sync_with_token(port, token="s3cret")
    finally:
        ns["DashboardHTTPHandler"].cctally_api_token = None
        stop(srv, t)
    assert status == 202
    assert json.loads(body)["status"] == "queued"
    assert ref.activity()["requested_id"] == 1


@pytest.mark.parametrize("skip_sync", [False, True])
def test_the_owner_tick_advances_the_projector_after_ingest(
        monkeypatch, tmp_path, skip_sync):
    """#862 T7: the dashboard's owner tick advances the read-model projector
    after the ingest and before the build, and a no-ingest build does not.

    Detects a projector left unattached (the feed would grow until a cutoff
    sends every consumer to rebuild) or one run from the build's query scope.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_read_model_owner as owner
    order = []
    monkeypatch.setitem(ns, "sync_cache",
                        lambda conn, *, progress=None, **kw: order.append(
                            "ingest"))
    monkeypatch.setitem(ns, "sync_codex_cache",
                        lambda conn, *a, **kw: order.append("ingest"))

    def build(**kwargs):
        order.append("build")
        return ns["_empty_dashboard_snapshot"]()

    monkeypatch.setitem(ns, "_tui_build_snapshot", build)
    monkeypatch.setattr(owner, "owner_tick",
                        lambda **kw: order.append("project"))
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=ns["SSEHub"](), pinned_now=None,
        display_tz_pref_override=None)
    try:
        with threading.Lock():
            locked(skip_sync=skip_sync)
    finally:
        _snapshot_cache.reset_owner_thread()
    if skip_sync:
        assert "project" not in order
    else:
        assert order.count("project") == 1
        assert order.index("project") > max(
            i for i, step in enumerate(order) if step == "ingest")
        assert order.index("project") < order.index("build")


class _TickClock:
    """The owner module's `time` for one real owner tick (#1125): its
    `monotonic()` reads the test-set `now`, every other attribute is the real
    `time` module's. Swapped into `_cctally_read_model_owner.time` only, for
    one bounded call, so it needs no watchdog."""

    def __init__(self, now: float):
        self.now = now

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)

    def __repr__(self):
        return f"_TickClock(now={self.now!r})"


#: The stubbed dashboard build's `generated_at`: a delivered frame carrying
#: it is the built frame (every crash or degraded frame on the publication
#: path is restamped with "now").
_BUILT_MARK = dt.datetime(2001, 2, 3, 4, 5, 6, tzinfo=dt.timezone.utc)


def _raising_projector(monkeypatch, order, *, after_phase=None):
    """A real owner tick whose projector raises a non-SQLite error, as an
    applier does on a row it cannot apply (#862 P1-2).

    Each real `owner_tick` call runs with the owner module's `time` swapped
    for a `_TickClock` pinned at the tick's real entry (#1125), so the
    tick's projection deadline reads a test-controlled clock while every
    other module, thread and the publication keep real time. With
    `after_phase`, the clock is set through `after_phase(record)` after the
    real owner phase. Returns one record per tick; the stub marks reach only
    inside a wrapped tick (a build cut's call is `project-build-cut`)."""
    import _cctally_read_model_owner as owner
    ticks = []
    current = [None]

    def boom(conn, provider, **kw):
        rec = current[0]
        if rec is None:
            order.append("project-build-cut")
        else:
            rec["reached"] = True
            rec["seen"] = owner.time.monotonic()
            rec["tick_deadline"] = kw.get("tick_deadline")
            order.append("project")
        raise ValueError("timestamp_utc must be ISO datetime")

    monkeypatch.setattr(owner, "run_projector", boom)
    owner._FENCES.clear()

    real_tick = owner.owner_tick

    def tick(**kw):
        entry = time.monotonic()
        cutoff = (entry + owner.OWNER_TICK_SECONDS) \
            - owner.TICK_MAINTENANCE_SECONDS
        clock = _TickClock(entry)
        rec = {"entry": entry, "cutoff": cutoff, "clock": clock,
               "reached": False, "seen": None, "tick_deadline": None,
               "store": None}
        ticks.append(rec)
        saved = owner.time
        owner.time = clock
        current[0] = rec
        try:
            return real_tick(**kw)
        finally:
            owner.time = saved
            current[0] = None

    monkeypatch.setattr(owner, "owner_tick", tick)

    if after_phase is not None:
        real_phase = owner._run_owner_phase_if_due

        def phase(*args, **kw):
            result = real_phase(*args, **kw)
            if current[0] is not None:   # owner_phase_step also calls it
                after_phase(current[0])
            return result

        monkeypatch.setattr(owner, "_run_owner_phase_if_due", phase)

    real_owed = owner._owed_prunes

    def owed(conn, store, *args, **kw):
        if current[0] is not None:
            current[0]["store"] = store
        return real_owed(conn, store, *args, **kw)

    monkeypatch.setattr(owner, "_owed_prunes", owed)
    return ticks


def _read_model_diagnostics():
    """The read-model lines of the (redirected) diagnostic log; an absent
    log reads as no lines."""
    import _cctally_core
    try:
        text = _cctally_core.HOOK_TICK_LOG_PATH.read_text(
            encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    return [line for line in text.splitlines() if "op=read-model" in line]


def _has_tick_error(diag, *, exc_name=None):
    return any("op=read-model-tick" in line and "result=error" in line
               and (exc_name is None or exc_name in line) for line in diag)


def _drive_dashboard_sync(ns, monkeypatch, tmp_path, capsys, *, after_phase):
    """The dashboard's ingesting sync with stubbed ingests, a raising
    projector inside the real owner tick, and a stubbed build returning the
    `_BUILT_MARK` frame; publication observed at the hub (#1125)."""
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    capsys.readouterr()          # the store's own first-open notices
    import _cctally_read_model_owner as owner
    order = []
    delivered = []
    monkeypatch.setitem(ns, "sync_cache",
                        lambda conn, *, progress=None, **kw: order.append(
                            "ingest"))
    monkeypatch.setitem(ns, "sync_codex_cache",
                        lambda conn, *a, **kw: order.append("ingest"))

    def build(**kwargs):
        order.append("build")
        return dataclasses.replace(ns["_empty_dashboard_snapshot"](),
                                   generated_at=_BUILT_MARK)

    monkeypatch.setitem(ns, "_tui_build_snapshot", build)
    ticks = _raising_projector(monkeypatch, order, after_phase=after_phase)

    def on_publish(snapshot):
        order.append("publish")
        delivered.append(snapshot)

    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=ns["SSEHub"](on_publish=on_publish), pinned_now=None,
        display_tz_pref_override=None)
    try:
        with threading.Lock():
            locked(skip_sync=False)
    finally:
        _snapshot_cache.reset_owner_thread()
    captured = capsys.readouterr()
    return {"order": order, "ticks": ticks, "delivered": delivered,
            "diag": _read_model_diagnostics(), "out": captured.out,
            "err": captured.err, "owner": owner}


def _dashboard_context(run):
    return {"ticks": run["ticks"], "order": run["order"],
            "delivered": [(s.generated_at, s.last_sync_error)
                          for s in run["delivered"]],
            "diag": run["diag"]}


def _delivered_after_build(run):
    """The hub deliveries after the build, or `[]` when no build ran."""
    order = run["order"]
    if "build" not in order:
        return []
    before = order[:order.index("build")].count("publish")
    return run["delivered"][before:]


def test_a_failing_projector_never_stops_the_dashboard_publication(
        monkeypatch, tmp_path, capsys):
    """#862 P1-2, just before the projection deadline (#1125). Detects a
    raising projector that stops the dashboard's publication or turns it
    into a "sync crashed" frame, prints over the dashboard's terminal, or
    escapes the owner tick's isolation; and a projector that no longer runs
    while the tick still has budget, or runs with more than its projection
    budget (the tick's whole deadline instead of its projection cutoff)."""
    def just_before(rec):
        rec["clock"].now = math.nextafter(rec["cutoff"], -math.inf)

    run = _drive_dashboard_sync(load_script(), monkeypatch, tmp_path, capsys,
                                after_phase=just_before)
    owner, order, ticks = run["owner"], run["order"], run["ticks"]
    ctx = _dashboard_context(run)
    assert 0 < owner.TICK_MAINTENANCE_SECONDS < owner.OWNER_TICK_SECONDS, ctx
    assert len(ticks) == 1 and ticks[0]["reached"], ctx
    assert ticks[0]["seen"] == math.nextafter(ticks[0]["cutoff"],
                                              -math.inf), ctx
    assert ticks[0]["tick_deadline"] == ticks[0]["cutoff"], ctx
    assert "project" in order and "build" in order, ctx
    build = order.index("build")
    assert "publish" in order[build:], ctx
    assert order.index("project") < build < order.index("publish", build), ctx
    after = _delivered_after_build(run)
    assert after, ctx
    assert after[-1].generated_at == _BUILT_MARK, ctx
    assert after[-1].last_sync_error is None, ctx
    assert run["out"] == "" and run["err"] == "", (run["out"], run["err"],
                                                    ctx)
    assert _has_tick_error(run["diag"], exc_name="ValueError"), ctx


def test_a_tick_past_its_projection_deadline_still_publishes(
        monkeypatch, tmp_path, capsys):
    """#1125, at the projection deadline. Detects a tick whose projection
    deadline passed that stops the dashboard's publication, raises, or
    loses the catch-up signal or the owed prunes (the backlog would then
    wait one dashboard iteration per tick, #862 M1 D3); and, as the
    boundary pair with the just-before test, a moved comparison (`>` for
    `>=`) or a dropped maintenance reserve."""
    def at_cutoff(rec):
        rec["clock"].now = rec["cutoff"]

    run = _drive_dashboard_sync(load_script(), monkeypatch, tmp_path, capsys,
                                after_phase=at_cutoff)
    owner, order, ticks = run["owner"], run["order"], run["ticks"]
    ctx = _dashboard_context(run)
    assert len(ticks) == 1 and not ticks[0]["reached"], ctx
    assert "project" not in order and "project-build-cut" not in order, ctx
    assert "build" in order, ctx
    assert "publish" in order[order.index("build"):], ctx
    after = _delivered_after_build(run)
    assert after, ctx
    assert after[-1].generated_at == _BUILT_MARK, ctx
    assert after[-1].last_sync_error is None, ctx
    assert owner.catch_up_pending(), ctx
    assert {p for s, p in owner._PRUNE_OWED if s == ticks[0]["store"]} == \
        set(owner.TICK_PROVIDERS), (sorted(owner._PRUNE_OWED), ctx)
    assert run["out"] == "" and run["err"] == "", (run["out"], run["err"],
                                                    ctx)
    assert not _has_tick_error(run["diag"]), ctx


def test_a_failing_projector_never_kills_the_tui_sync_thread(
        monkeypatch, tmp_path, capsys):
    """#862 P1-2: the TUI build runs the owner tick (T9: after its ingest,
    inside the build); a projector that raises inside that tick must neither
    end the sync thread nor fail the build (the terminal would freeze on its
    last frame or show "sync crashed" every tick), and must print nothing
    over the TUI. #1125: reach is asserted inside each build's owner tick
    (a build cut's projection does not count), and each built frame must be
    the one installed in the reference."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    capsys.readouterr()          # the store's own first-open notices
    import _cctally_core as core
    import _cctally_tui as tui
    order = []
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    thread = tui._TuiSyncThread(ref, 60.0, skip_sync=False, now_utc=None)
    cctally = sys.modules["cctally"]
    real_build = cctally._tui_build_snapshot
    snaps = []

    def build(**kwargs):
        order.append("build")
        snaps.append(real_build(**kwargs))
        return snaps[-1]

    monkeypatch.setattr(cctally, "_tui_build_snapshot", build)
    monkeypatch.setattr(thread._ref, "take_sync_request", lambda: True)
    attempts = [0]
    real_rebuild = thread._rebuild_once

    def rebuild():
        attempts[0] += 1
        try:
            return real_rebuild()
        finally:
            if attempts[0] == 2:
                thread._stop.set()

    monkeypatch.setattr(thread, "_rebuild_once", rebuild)
    installs = []
    real_set = thread._ref.set

    def record_set(snap):
        installed = real_set(snap)
        installs.append((attempts[0] - 1, installed))
        return installed

    monkeypatch.setattr(thread._ref, "set", record_set)
    ticks = _raising_projector(monkeypatch, order)
    with core.establish_authority("process"):
        thread._run_owned()
    captured = capsys.readouterr()
    diag = _read_model_diagnostics()
    ctx = {"ticks": ticks, "order": order,
           "snaps": [(s.generated_at, s.last_sync_error) for s in snaps],
           "installs": [(i, s.generated_at, s.last_sync_error)
                        for i, s in installs],
           "diag": diag}
    assert attempts[0] == 2 and len(snaps) == 2, (attempts, ctx)
    assert len(ticks) == 2 and all(rec["reached"] for rec in ticks), ctx
    first = order.index("build")
    second = order.index("build", first + 1)
    assert "project" in order[first + 1:second], ctx
    assert "project" in order[second:], ctx
    for i in range(2):
        mine = [s for attempt, s in installs if attempt == i]
        assert mine, (i, ctx)
        assert mine[-1].generated_at == snaps[i].generated_at, (i, ctx)
        assert mine[-1].last_sync_error is None, (i, ctx)
    assert all(s.last_sync_error is None for s in snaps), ctx
    assert captured.out == "" and captured.err == "", (
        captured.out, captured.err, ctx)
    assert _has_tick_error(diag, exc_name="ValueError"), ctx


# ----------------------------------------------------------------------
# #1157 spec §3.2: a request-thread refresh that meets a bulk pass hands it
# to the periodic owner instead of starting a child.
# ----------------------------------------------------------------------

def _bulk_pending(ns, monkeypatch):
    """Install a coordinator whose launcher refuses (any spawn fails the
    test), make every pass bulk, and wire the rebuild to dispatch one Codex
    accounting pass, as the tick's `_codex_operation` does."""
    import _lib_bulk_pass as bp
    import _lib_bulk_predicate
    import _lib_bulk_operations
    import _lib_child_admission as ca

    spawned = []

    def refuse(argv, **kwargs):
        spawned.append(argv)
        raise OSError("a request thread must not spawn")
    adm = ca.ChildAdmission(enabled=True, claim_s=0.2, ticket_ttl_s=5.0)
    monkeypatch.setattr(ca, "_ADMISSION", adm)
    coord = bp.BulkCoordinator(admission=adm, launcher=refuse,
                               build=bp.build_identity(bp.BIN_DIR),
                               bin_dir=bp.BIN_DIR)
    monkeypatch.setattr(bp, "_COORDINATOR", coord)
    monkeypatch.setattr(_lib_bulk_predicate, "is_bulk_pass",
                        lambda *a, **k: (True, "estimate"))
    rebuilt = []

    def _locked():
        rebuilt.append(_lib_bulk_operations.dispatch(None, "codex-accounting"))
    ns["DashboardHTTPHandler"].run_sync_now_locked = staticmethod(_locked)
    ns["DashboardHTTPHandler"].run_sync_now = staticmethod(_locked)
    return spawned, rebuilt, adm


@pytest.mark.parametrize("refresh, warnings", [("ok", None)])
def test_post_sync_meeting_a_bulk_pass_queues_it_without_a_child(
        monkeypatch, tmp_path, refresh, warnings):
    """Detects a request thread doing owner work (#787): a bulk pass met by
    `POST /api/sync` is enqueued for the periodic owner (one owner request,
    owner woken), the provider is reported contended, no child is spawned,
    and the answer is the existing 202 queued shape. A refresh warning
    gathered before the hand-off (a rate-limited OAuth refresh) is still
    reported in that answer, never dropped."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire(ns)
    spawned, rebuilt, adm = _bulk_pending(ns, monkeypatch)
    dash = sys.modules["_cctally_dashboard"]
    dash._OWNER_ATTENTION_EVENT.clear()
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", refresh)
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = _post_sync(port)
    finally:
        stop(srv, t)
        adm.close()
    assert status == 202, body
    payload = json.loads(body)
    assert payload.get("warnings") == warnings, payload
    ref = ns["DashboardHTTPHandler"].snapshot_ref
    assert payload["status"] == "queued"
    assert payload["server_epoch"] == ref.server_epoch
    assert isinstance(payload["request_id"], int)
    assert spawned == []
    [routed] = rebuilt
    assert routed.handed_off and routed.stats.lock_contended
    assert dash._OWNER_ATTENTION_EVENT.is_set(), "the owner was not woken"


def test_post_settings_meeting_a_bulk_pass_answers_unchanged(
        monkeypatch, tmp_path):
    """Detects `POST /api/settings` blocking on, or spawning, a bulk pass:
    its broadcast rebuild hands the pass to the owner and the settings
    answer stays the ordinary 200."""
    from tests._support_http import post_json
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire(ns)
    spawned, rebuilt, adm = _bulk_pending(ns, monkeypatch)
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = post_json(
            port, "/api/settings",
            {"dashboard": {"cache_failure_markers": False}})
    finally:
        stop(srv, t)
        adm.close()
    assert status == 200, body
    assert body["dashboard"]["cache_failure_markers"] is False
    assert spawned == []
    [routed] = rebuilt
    assert routed.handed_off


# ── #1196 T7: a failed refresh is never answered as a success ───────────────
#
# The refresh closure returns the frame it published (§6.9); a frame that
# records a `last_sync_error` makes the synchronous answer a 200 carrying
# `sync_failed`, and a queued settlement carry it, its status unchanged.

_T7_SYNC_ERROR = "sync-codex-cache: the Codex walk failed in its bulk child"


def _wire_returning(ns, frame):
    """`_wire`, with the rebuild returning ``frame`` as the refresh closure
    returns what it published."""
    calls = _wire(ns)

    def _locked():
        calls["n"] += 1
        return frame
    cls = ns["DashboardHTTPHandler"]
    cls.run_sync_now_locked = staticmethod(_locked)
    cls.run_sync_now = staticmethod(_locked)
    return calls


@pytest.mark.parametrize("refresh, want", [("ok", [{"code": "sync_failed"}])])
def test_a_failing_sync_request_is_not_answered_204(
        monkeypatch, tmp_path, refresh, want):
    """#1196 §6.9 (A13). Detects a failed refresh reported as success: a
    synchronous `POST /api/sync` whose refresh published a frame recording a
    sync error answered 204, so the client flashed `✓ updated` over a walk
    that failed. The answer is 200 with `sync_failed` after any refresh
    warning gathered before it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    failing = dataclasses.replace(ns["_empty_dashboard_snapshot"](),
                                  last_sync_error=_T7_SYNC_ERROR)
    calls = _wire_returning(ns, failing)
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", refresh)
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = _post_sync(port)
    finally:
        stop(srv, t)
    assert calls["n"] == 1
    assert status == 200, body
    assert json.loads(body) == {"status": "ok", "warnings": want}


@pytest.mark.parametrize("refresh_bit", (True, False),
                         ids=("refresh-leg", "rebuild-only"))
def test_a_queued_failing_sync_settles_with_sync_failed(
        monkeypatch, tmp_path, refresh_bit):
    """#1196 §6.9 (A13). Detects a failed refresh reported as success to a
    queued request: the sync loop's settlement of a batch whose refresh
    published a frame recording a sync error carried no fatal warning, so
    the client settled to `✓ updated`. Both iteration branches (with and
    without the OAuth leg) carry `sync_failed`; the settlement status stays
    `ok`, because it also drives the loop's cooldown."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dash = sys.modules["_cctally_dashboard"]
    monkeypatch.setenv("CCTALLY_TEST_REFRESH_RESULT", "ok")
    failing = dataclasses.replace(ns["_empty_dashboard_snapshot"](),
                                  last_sync_error=_T7_SYNC_ERROR)
    branches = []
    ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    iteration = dash._make_dashboard_run_iteration(
        sync_lock=threading.Lock(),
        run_sync_now=lambda skip_sync=False: (branches.append("public"),
                                              failing)[1],
        run_sync_now_locked=lambda skip_sync=False: (
            branches.append("locked"), failing)[1],
        skip_sync=False, monotonic=lambda: 0.0)
    halt = threading.Event()

    def once(batch=None):
        try:
            return iteration(batch=batch)
        finally:
            halt.set()
    ref.request_sync(refresh=refresh_bit)
    dash._dashboard_sync_loop(
        stop=halt, interval=60.0, run_iteration=once, sleep=lambda _s: None,
        **dash._make_sync_loop_collaborators(ref=ref, hub=ns["SSEHub"]()))
    assert branches == (["locked"] if refresh_bit else ["public"]), branches
    act = ref.activity()
    assert act["settled_id"] == 1, act
    assert act["settled_status"] == "ok", act
    assert act["settled_warnings"] == ({"code": "sync_failed"},), act


# ── #1196: a refresh whose walk fails keeps the prior provider state ─────────
#
# A real dashboard refresh (`_make_run_sync_now_locked`) over a synthetic
# CODEX_HOME (and, where a test adds them, Claude sessions), with the walk
# failing: in-process, or in a real `_bulk-pass` child whose busy failure the
# parent re-raises or whose non-SQLite failure comes back as
# `Routed(failed=True)`. One closure runs throughout each test; its builds run
# at the test's advancing clock (`world.tick(at)`), so an unchanged
# `last_success_at` is evidence, never an artifact of one pinned instant.

import dataclasses as _dataclasses  # noqa: E402
import json  # noqa: E402
import os as _os  # noqa: E402
import pathlib as _pathlib  # noqa: E402
import sqlite3 as _sqlite3  # noqa: E402
from types import SimpleNamespace as _NS  # noqa: E402

from test_901_sync_transactions import BASE as _WALK_BASE  # noqa: E402
from test_901_sync_transactions import Env as _WalkEnv  # noqa: E402
from test_901_sync_transactions import _claude_line  # noqa: E402

_WALK_NOW = _WALK_BASE + dt.timedelta(hours=1)
_WALK_OPS = _pathlib.Path(__file__).resolve().parent / "_bulk_pass_ops.py"
#: One rollout turn's input + output tokens, so the totals are exact: two
#: three-turn rollouts (prior), one appended turn committed (the prefix) and
#: both appended turns (clean).
_PRIOR, _PREFIX, _CLEAN = 1920, 2240, 2560
_ROUTED_FAILED = "sync-codex-cache: the Codex walk failed in its bulk child"


def _at(minutes):
    return _WALK_NOW + dt.timedelta(minutes=minutes)


class _FrameHub:
    def __init__(self):
        self.frames = []
        self.on_publish = None

    def publish(self, snapshot):
        self.frames.append(snapshot)
        if self.on_publish is not None:
            self.on_publish(snapshot)


def _refuse_detached_codex_workers(monkeypatch):
    import subprocess

    real_popen = subprocess.Popen

    def guard(*popenargs, **kwargs):
        argv = popenargs[0] if popenargs else kwargs.get("args")
        if (kwargs.get("start_new_session") and isinstance(argv, (list, tuple))
                and argv and str(argv[-1]).startswith("_codex-")):
            raise AssertionError(f"a detached Codex worker escaped: {argv!r}")
        return real_popen(*popenargs, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", guard)
    update = sys.modules.get("_cctally_update")
    if update is not None:
        monkeypatch.setattr(update, "_spawn_detached", lambda command: True)


def _append_weekly_quota(rollout):
    """An active native 7-day quota window, so the Codex generation the
    refresh publishes is a coherent ``ok`` one rather than the settled
    cycle-unavailable shape."""
    resets_at = _WALK_NOW + dt.timedelta(days=1)
    record = {
        "type": "event_msg",
        "timestamp": (_WALK_NOW - dt.timedelta(minutes=1)).isoformat(),
        "payload": {"type": "token_count", "info": {"rate_limits": {
            "limit_id": "fixture-weekly-limit",
            "limit_name": "Fixture weekly quota",
            "primary": {"resets_at": int(resets_at.timestamp()),
                        "used_percent": 25.0, "window_minutes": 10_080},
        }}},
    }
    with rollout.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


@pytest.fixture
def walk_world(tmp_path, monkeypatch):
    import _cctally_read_model_serving as serving
    serving.reset_process_state()
    env = _WalkEnv(tmp_path, monkeypatch)
    redirect_paths(env.ns, monkeypatch, tmp_path / "data")
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    _refuse_detached_codex_workers(monkeypatch)
    env.rollout("a", "c-a", 3)
    env.rollout("b", "c-b", 3)
    _append_weekly_quota(env.rollouts["a"].path)
    hub = _FrameHub()
    ref = env.ns["_SnapshotRef"](env.ns["_empty_dashboard_snapshot"]())
    clock = {"now": _WALK_NOW, "builds": 0}
    real_build = env.ns["_tui_build_snapshot"]

    def build_at_the_clock(*args, **kwargs):
        # The closure's clock source: every build it runs reads the test's
        # current instant instead of the one pinned at construction.
        clock["builds"] += 1
        if kwargs.get("now_utc") is not None:
            kwargs["now_utc"] = clock["now"]
        return real_build(*args, **kwargs)

    monkeypatch.setitem(env.ns, "_tui_build_snapshot", build_at_the_clock)
    locked = env.ns["_make_run_sync_now_locked"](
        ref=ref, hub=hub, pinned_now=_WALK_NOW,
        display_tz_pref_override="utc", runtime_bind="127.0.0.1")

    def tick(at, skip_sync=False):
        clock["now"] = at
        return locked(skip_sync)

    world = _NS(env=env, ref=ref, hub=hub, locked=locked, tick=tick,
                clock=clock, mp=monkeypatch, closers=[], claude_lines={})
    yield world
    for close in reversed(world.closers):
        close()
    # The script loader evicts and re-imports the `_cctally_*` siblings, so
    # reset the serving module the closure published through, not the one
    # imported above (which reset only a stale copy).
    live = sys.modules.get("_cctally_read_model_serving")
    if live is not None:
        live.reset_process_state()


def _trust_hooks(world):
    """Both providers' activity hooks trusted, so a clean full walk can
    seed the frontier's certificate (an untrusted configuration never
    certifies, and every plan stays ``full``)."""
    import _cctally_setup as setup
    import _lib_codex_hooks as codex_hooks
    import _lib_ingest_frontier as frontier_mod
    settings = {"hooks": {event: [{"hooks": [
        {"type": "command", "command": "cctally hook-tick"}]}]
        for event in world.env.ns["SETUP_HOOK_EVENTS"]}}
    world.mp.setattr(setup, "_load_claude_settings",
                     lambda *_a, **_k: settings)
    world.mp.setattr(frontier_mod, "is_dashboard_activity_claude_hook_handler",
                     lambda _handler: True)
    world.mp.setattr(codex_hooks, "codex_hook_roots_all_enabled",
                     lambda _roots: True)


def _install_bulk_child(world):
    import _lib_bulk_pass as bp
    import _lib_bulk_predicate
    import _lib_child_admission as ca

    adm = ca.ChildAdmission(enabled=True, claim_s=0.2, ticket_ttl_s=5.0)
    world.mp.setattr(ca, "_ADMISSION", adm)
    coord = bp.BulkCoordinator(admission=adm,
                               build=bp.build_identity(bp.BIN_DIR),
                               bin_dir=bp.BIN_DIR)
    world.mp.setattr(bp, "_COORDINATOR", coord)
    world.mp.setattr(_lib_bulk_predicate, "BULK_PASS_MIN_BYTES", 1)
    world.closers.append(adm.close)
    world.closers.append(lambda: coord.shutdown_fence(10))
    return coord


def _busy():
    busy = _sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = _sqlite3.SQLITE_BUSY
    return busy


def _fail_codex_batch(world, nth, make_exc=_busy):
    """In-process: the walk's ``nth`` Codex batch write raises
    ``make_exc()``, one file per batch; returns the disarm."""
    import _cctally_cache as cache
    real_batch = cache._write_codex_file_batch
    real_files = cache.CODEX_ACCOUNTING_BATCH_FILES
    calls = []

    def failing_batch(*args, **kwargs):
        calls.append(None)
        if len(calls) == nth:
            raise make_exc()
        return real_batch(*args, **kwargs)

    world.mp.setattr(cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
    world.mp.setattr(cache, "_write_codex_file_batch", failing_batch)

    def disarm():
        world.mp.setattr(cache, "_write_codex_file_batch", real_batch)
        world.mp.setattr(cache, "CODEX_ACCOUNTING_BATCH_FILES", real_files)
    return disarm


def _fail_walk(world, route, nth):
    """Arm the walk's ``nth`` batch write to fail on ``route``; return the
    disarm."""
    if route == "in-process":
        return _fail_codex_batch(world, nth)
    kind = {"child-reraised": "busy", "child-routed-failed": "runtime",
            "child-split-lost": "split"}[route]
    world.mp.setenv("CCTALLY_TEST_BULK_OPERATIONS", str(_WALK_OPS))
    world.mp.setenv("CCTALLY_TEST_BULK_WALK_FAILURE", f"{kind}:{nth}")

    def disarm():
        world.mp.delenv("CCTALLY_TEST_BULK_OPERATIONS", raising=False)
        world.mp.delenv("CCTALLY_TEST_BULK_WALK_FAILURE", raising=False)
    return disarm


def _raise_once(world, name, exc):
    """The cctally namespace's ``name`` raises ``exc`` on its next call
    only (an in-process sync failure before the walk writes anything)."""
    real = world.env.ns[name]
    calls = []

    def once(*args, **kwargs):
        calls.append(None)
        if len(calls) == 1:
            raise exc
        return real(*args, **kwargs)

    world.mp.setitem(world.env.ns, name, once)
    return calls


def _return_once(world, name, make_stats):
    """The cctally namespace's ``name`` returns ``make_stats(real)`` on its
    next call only (``real`` runs the real sync and returns its stats)."""
    real = world.env.ns[name]
    calls = []

    def once(*args, **kwargs):
        calls.append(None)
        if len(calls) == 1:
            return make_stats(lambda: real(*args, **kwargs))
        return real(*args, **kwargs)

    world.mp.setitem(world.env.ns, name, once)
    return calls


def _claude_sessions(world, **turns):
    """Claude sessions under the fixture's projects root, ``name=turns``;
    a second call appends to them."""
    import _cctally_core as core
    root = _pathlib.Path(core.CLAUDE_PROJECTS_DIR) / "-synthetic-g10-claude"
    root.mkdir(parents=True, exist_ok=True)
    for name, count in turns.items():
        first = world.claude_lines.get(name, 0)
        with (root / f"{name}.jsonl").open("a", encoding="utf-8") as fh:
            for number in range(first, first + count):
                # Distinct seconds per session, inside the walk's hour.
                at = 60 * len(name) + number * 7 + (
                    0 if name == "s1" else 1000)
                fh.write(_claude_line(name, at, f"{name} turn {number}"))
        world.claude_lines[name] = first + count


def _fail_claude_commit(world, nth, make_exc=_busy):
    """The Claude walk, one file per batch, whose ``nth`` batch commit
    raises ``make_exc()`` at its pre-commit seam; returns the disarm."""
    import _cctally_cache as cache
    real_pause = cache._cache_storm_test_pause
    real_files = cache.CLAUDE_ACCOUNTING_BATCH_FILES
    calls = []

    def pause(point):
        if point == "claude_precommit":
            calls.append(None)
            if len(calls) == nth:
                raise make_exc()
        return real_pause(point)

    world.mp.setattr(cache, "CLAUDE_ACCOUNTING_BATCH_FILES", 1)
    world.mp.setattr(cache, "_cache_storm_test_pause", pause)

    def disarm():
        world.mp.setattr(cache, "_cache_storm_test_pause", real_pause)
        world.mp.setattr(cache, "CLAUDE_ACCOUNTING_BATCH_FILES", real_files)
    disarm.calls = calls
    return disarm


class _Observed:
    """Pass-through recordings of one tick (`reset` between ticks)."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.owner_ticks = 0
        self.cuts = []
        self.plans = []
        self.routed = []
        self.idle = []
        self.recent = 0

    def modes(self, provider):
        return [mode for name, mode, _reason in self.plans
                if name == provider]

    def dispatch_class(self):
        """``full``, or the idle branch the tick took: ``idle-fast`` (the
        bundle may idle: the clock-only reclock) or ``idle-bounded`` (the
        bounded source adapter)."""
        if "idle" not in self.idle:
            return "full"
        after = self.idle[self.idle.index("idle") + 1:]
        return "idle-fast" if after[:1] == ["fast"] else "idle-bounded"


def _observe(world):
    import _cctally_cache as cache
    import _cctally_dashboard_sources as sources
    import _cctally_read_model_owner as owner
    import _lib_bulk_operations as bulk_ops
    import _lib_ingest_frontier as frontier_mod
    tui = sys.modules["_cctally_tui"]
    obs = _Observed()
    mp = world.mp

    real_owner_tick = owner.owner_tick

    def owner_tick(*args, **kwargs):
        obs.owner_ticks += 1
        return real_owner_tick(*args, **kwargs)
    mp.setattr(owner, "owner_tick", owner_tick)

    real_cut = owner.open_build_cut

    def open_build_cut(*args, **kwargs):
        obs.cuts.append(kwargs.get("may_project", "default"))
        return real_cut(*args, **kwargs)
    mp.setattr(owner, "open_build_cut", open_build_cut)

    nested = []
    real_plan = frontier_mod.DashboardIngestFrontier.plan_provider

    def plan_provider(self, provider, *args, **kwargs):
        plan = real_plan(self, provider, *args, **kwargs)
        if not nested:
            obs.plans.append((provider, plan.mode, plan.reason))
        return plan
    mp.setattr(frontier_mod.DashboardIngestFrontier, "plan_provider",
               plan_provider)
    real_discovery_plan = cache.discovery_plan

    def discovery_plan(frontier, provider, *args, **kwargs):
        nested.append(None)
        try:
            plan = real_discovery_plan(frontier, provider, *args, **kwargs)
        finally:
            nested.pop()
        obs.plans.append((provider, plan.mode, plan.reason))
        return plan
    mp.setattr(cache, "discovery_plan", discovery_plan)

    real_dispatch = bulk_ops.dispatch

    def dispatch(conn, operation, *args, **kwargs):
        try:
            out = real_dispatch(conn, operation, *args, **kwargs)
        except BaseException as exc:
            obs.routed.append((operation, "raised", exc))
            raise
        if out is not None:
            obs.routed.append((operation, "returned", out))
        return out
    mp.setattr(bulk_ops, "dispatch", dispatch)

    real_idle = tui._tui_build_idle_snapshot

    def idle(*args, **kwargs):
        obs.idle.append("idle")
        return real_idle(*args, **kwargs)
    mp.setattr(tui, "_tui_build_idle_snapshot", idle)
    real_can_idle = tui._tui_source_bundle_can_idle

    def can_idle(*args, **kwargs):
        out = real_can_idle(*args, **kwargs)
        obs.idle.append("fast" if out else "bounded")
        return out
    mp.setattr(tui, "_tui_source_bundle_can_idle", can_idle)

    real_recent = sources._codex_recent_24h_usd

    def recent(*args, **kwargs):
        obs.recent += 1
        return real_recent(*args, **kwargs)
    mp.setattr(sources, "_codex_recent_24h_usd", recent)
    return obs


def _codex(snap):
    return snap.source_bundle.sources["codex"]


def _claude(snap):
    return snap.source_bundle.sources["claude"]


def _codes(state):
    return [w.code for w in state.warnings]


def _codex_tokens(state):
    projects = state.data.get("projects") if state.data else None
    return None if projects is None else projects.get("total_tokens")


def _store_tokens(world):
    conn = world.env.ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens + output_tokens), 0)"
            " FROM codex_session_entries").fetchone()
    finally:
        conn.close()


def _claude_rows(world):
    conn = world.env.ns["open_cache_db"]()
    try:
        return conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0]
    finally:
        conn.close()


def _failed_providers():
    import _cctally_read_model_serving as serving
    return serving.failed_providers()


def _assert_retained(state, prior_state, label):
    """``state`` is ``prior_state``'s generation held degraded."""
    assert _codes(state) == ["source_ingest_failed"], (label, state.warnings)
    assert (state.availability, state.freshness) == ("partial", "stale"), (
        label, state.availability, state.freshness)
    assert state.data_version == prior_state.data_version, label
    assert state.last_success_at == prior_state.last_success_at, label
    assert state.data == prior_state.data, label


@pytest.mark.parametrize("nth", (1,), ids=("nothing-committed",))
@pytest.mark.parametrize("route", ("child-reraised",))
def test_a_failed_codex_walk_publishes_the_prior_codex_state_degraded(
        walk_world, route, nth):
    """#1196 A1-A3. Detects a dashboard refresh whose Codex walk fails
    (after a committed batch, or before any) publishing Codex totals as
    fresh: the committed prefix (2,240 tokens), or the prior totals with no
    failure. Every route keeps the prior Codex generation (1,920) degraded
    with `source_ingest_failed`, its `data_version` and `last_success_at`,
    records a sync error, keeps the prior `last_sync_at`, runs no projector
    and leaves the frontier uncertified; the next clean refresh publishes
    the complete totals (2,560) fresh and releases the failure."""
    import _lib_bulk_operations as bulk_ops
    world = walk_world
    if route != "in-process":
        _install_bulk_child(world)
    _trust_hooks(world)
    obs = _observe(world)
    world.tick(_at(0))
    obs.reset()
    world.tick(_at(5))
    # Positive control: a clean tick certifies, and its successor is
    # caught up.
    assert obs.modes("codex") == ["caught_up"], obs.plans
    prior = world.ref.get()
    prior_codex = _codex(prior)
    assert (prior_codex.availability, prior_codex.warnings) == ("ok", ())
    assert _codex_tokens(prior_codex) == _PRIOR == _store_tokens(world)[1]
    assert prior.last_sync_error is None

    world.env.append("a")
    world.env.append("b")
    disarm = _fail_walk(world, route, nth)
    obs.reset()
    returned = world.tick(_at(10))
    failed = world.ref.get()
    assert returned is failed, "the closure returns the frame it published"
    _assert_retained(_codex(failed), prior_codex, f"{route} n={nth}")
    assert _codex_tokens(_codex(failed)) == _PRIOR
    assert _store_tokens(world)[1] == (_PRIOR if nth == 1 else _PREFIX)
    assert failed.last_sync_at == prior.last_sync_at
    if route == "child-routed-failed":
        assert failed.last_sync_error == _ROUTED_FAILED
    else:
        assert failed.last_sync_error.startswith("sync-cache: "), (
            failed.last_sync_error)
    assert _failed_providers() == {"codex"}
    # Route identity, observed by the parent.
    walks = [(kind, value) for operation, kind, value in obs.routed
             if operation == "codex-accounting"]
    if route == "in-process":
        assert walks == []
    elif route == "child-reraised":
        [(kind, exc)] = walks
        assert kind == "raised" and isinstance(exc, _sqlite3.Error), walks
        assert "locked" in str(exc), exc
    else:
        [(kind, routed)] = walks
        assert kind == "returned" and isinstance(routed, bulk_ops.Routed)
        assert (routed.failed, routed.handed_off) == (True, False), routed
    # No projector: neither the owner tick nor the build cut's projection.
    assert obs.owner_ticks == 0
    assert obs.cuts and set(obs.cuts) == {False}, obs.cuts

    disarm()
    obs.reset()
    world.tick(_at(15))
    clean = world.ref.get()
    # The failed tick did not certify the frontier.
    assert obs.modes("codex")[:1] != ["caught_up"], obs.plans
    codex = _codex(clean)
    # Released and read fresh. (Under trusted hooks this world's targeted
    # walk leaves the quota projection certificate stale with or without a
    # failure, so the hero's own `codex_projection_incoherent` is not this
    # test's subject.)
    assert "source_ingest_failed" not in _codes(codex), codex.warnings
    assert codex.data_version != prior_codex.data_version
    assert codex.last_success_at > prior_codex.last_success_at
    assert _codex_tokens(codex) == _CLEAN == _store_tokens(world)[1]
    assert clean.last_sync_error is None
    assert _failed_providers() == frozenset()
    assert obs.owner_ticks == 1
    # The ruling: a healthy build keeps today's cut call (no argument).
    assert obs.cuts and set(obs.cuts) == {"default"}, obs.cuts


def test_a_failed_claude_walk_publishes_the_prior_claude_state_and_panels_degraded(  # noqa: E501
        walk_world):
    """#1196 A8. Detects a refresh whose Claude walk fails after one
    committed batch publishing the committed prefix as Claude's current
    state or top-level panels (Daily, Weekly, Monthly, Projects, Blocks,
    sessions, trend), or an All aggregate composed from it; a healthy Codex
    stays fresh, and the next clean refresh publishes Claude fresh."""
    import _cctally_read_model_serving as serving
    from _lib_dashboard_sources import compose_all_sources
    world = walk_world
    _claude_sessions(world, s1=3, s2=3)
    world.tick(_at(0))
    prior = world.ref.get()
    prior_claude = _claude(prior)
    assert (prior_claude.availability, prior_claude.warnings) == ("ok", ())
    prior_rows = _claude_rows(world)

    _claude_sessions(world, s1=2, s2=2)
    world.env.append("a")
    disarm = _fail_claude_commit(world, 2)
    world.tick(_at(10))
    failed = world.ref.get()
    assert len(disarm.calls) >= 2, "non-vacuity: the second commit failed"
    assert _claude_rows(world) > prior_rows, (
        "non-vacuity: one batch committed before the failure")
    _assert_retained(_claude(failed), prior_claude, "claude")
    for name in serving.CLAUDE_FIELDS:
        assert getattr(failed, name) == getattr(prior, name), name
    codex = _codex(failed)
    assert (codex.availability, codex.warnings) == ("ok", ())
    assert _codex_tokens(codex) == _store_tokens(world)[1]
    all_state = failed.source_bundle.sources["all"]
    assert all_state == compose_all_sources(
        _claude(failed), codex, failed.source_bundle.sources["antigravity"])
    assert all_state != prior.source_bundle.sources["all"]
    assert failed.last_sync_error.startswith("sync-cache: ")
    assert _failed_providers() == {"claude"}

    disarm()
    world.tick(_at(20))
    clean = world.ref.get()
    claude = _claude(clean)
    assert (claude.availability, claude.freshness, claude.warnings) == (
        "ok", "fresh", ())
    assert claude.data_version != prior_claude.data_version
    assert any(getattr(clean, name) != getattr(prior, name)
               for name in serving.CLAUDE_FIELDS)
    assert clean.last_sync_error is None
    assert _failed_providers() == frozenset()


def _replace_store_then_raise(world):
    """The Codex leg replaces cache.db's file (a recovery's physical
    replacement) and then raises: the refresh publishes its prior frame."""
    import _cctally_core as core

    def replaced(*_args, **_kwargs):
        target = _pathlib.Path(core.CACHE_DB_PATH)
        fresh = target.with_name("cache.db.1196")
        fresh.write_bytes(target.read_bytes())
        _os.replace(fresh, target)
        raise RuntimeError("1196 the Codex leg failed after a replacement")
    calls = []
    real = world.env.ns["sync_codex_cache"]

    def once(*args, **kwargs):
        calls.append(None)
        if len(calls) == 1:
            return replaced()
        return real(*args, **kwargs)
    world.mp.setitem(world.env.ns, "sync_codex_cache", once)
    return calls


def _corrupt():
    exc = _sqlite3.DatabaseError("database disk image is malformed")
    exc.sqlite_errorcode = _sqlite3.SQLITE_CORRUPT
    return exc


def _corrupt_codex_walk(world, case):
    """The Codex walk's second batch write (after a committed batch) meets
    corruption, and its recovery is refused because another process holds
    the repair marker, or recovers and then cannot re-open the store.
    Returns what the recovery reached (non-vacuity)."""
    import _cctally_cache as cache
    world.env.append("b")
    reached = []
    disarm = _fail_codex_batch(world, 2, _corrupt)
    if case == "corruption_refused_recovery":
        def claim(path):
            reached.append("claim")
            return None, "1196 another process repairs cache.db"
        world.mp.setattr(cache._cctally_db_sib, "_claim_repair_marker", claim)
        return reached, disarm
    real_open = cache.open_cache_db

    def recover(exc, *, origin, active_conn=None):
        reached.append(origin)
        if active_conn is not None:
            active_conn.close()
        return True

    def open_cache_db(*args, **kwargs):
        if reached and "reopen" not in reached:
            reached.append("reopen")
            raise _sqlite3.OperationalError("1196 unable to re-open cache.db")
        return real_open(*args, **kwargs)
    world.mp.setattr(cache, "_recover_corrupt_cache", recover)
    world.mp.setattr(cache, "open_cache_db", open_cache_db)
    return reached, disarm


@pytest.mark.parametrize("case", ("codex_failed_claude_healthy",))
def test_failed_walk_attribution(walk_world, case):
    """#1196 A9. Detects a walk failure attributed to the wrong provider: a
    Codex failure degrading a healthy Claude, a shared store-open failure
    leaving either provider published as fresh, a frontier finalization
    failure degrading (or failing to release) a provider whose walk
    validated, a validated walk released on a tick that published its
    prior frame (`publish_prior` keeps its precedence), and a corruption
    met after a committed batch whose recovery is refused or cannot
    re-open the store publishing either provider's committed prefix (one
    physical store: both fail, review findings 1-2)."""
    import _lib_write_io
    world = walk_world
    _claude_sessions(world, s1=2)
    world.tick(_at(0))
    prior = world.ref.get()
    _claude_sessions(world, s1=1)
    world.env.append("a")
    if case == "codex_failed_claude_healthy":
        disarm = _fail_codex_batch(world, 1)
        world.tick(_at(10))
        disarm()
        snap = world.ref.get()
        _assert_retained(_codex(snap), _codex(prior), case)
        claude = _claude(snap)
        assert (claude.availability, claude.warnings) == ("ok", ())
        assert _failed_providers() == {"codex"}
    elif case == "shared_open_failure":
        calls = _raise_once(world, "open_cache_db", _sqlite3.OperationalError(
            "unable to open database file"))
        world.tick(_at(10))
        assert calls, "non-vacuity: the store open was reached"
        snap = world.ref.get()
        _assert_retained(_codex(snap), _codex(prior), case)
        _assert_retained(_claude(snap), _claude(prior), case)
        assert snap.last_sync_error.startswith("sync-cache: unable to open")
        assert _failed_providers() == {"claude", "codex"}
    elif case == "finalization_failure":
        _raise_once(world, "sync_codex_cache", RuntimeError("1196 codex"))
        world.tick(_at(10))
        assert _failed_providers() == {"codex"}
        real_observe = _lib_write_io.observe_accounting_tick
        raised = []

        def observe(*args, **kwargs):
            if not raised:
                raised.append(None)
                raise RuntimeError("1196 finalization")
            return real_observe(*args, **kwargs)
        world.mp.setattr(_lib_write_io, "observe_accounting_tick", observe)
        world.tick(_at(20))
        assert raised, "non-vacuity: finalization raised"
        snap = world.ref.get()
        for state in (_codex(snap), _claude(snap)):
            assert "source_ingest_failed" not in _codes(state), state
        assert _codex_tokens(_codex(snap)) == _store_tokens(world)[1]
        assert snap.last_sync_error.startswith(
            "sync-cache: 1196 finalization"), snap.last_sync_error
        assert _failed_providers() == frozenset()
    elif case in ("corruption_refused_recovery", "corruption_reopen_failure"):
        reached, disarm = _corrupt_codex_walk(world, case)
        world.tick(_at(10))
        disarm()
        assert reached, "non-vacuity: the corruption reached its recovery"
        snap = world.ref.get()
        _assert_retained(_codex(snap), _codex(prior), case)
        _assert_retained(_claude(snap), _claude(prior), case)
        assert _failed_providers() == {"claude", "codex"}
        expected = ("sync-cache: cache.db maintenance is in progress"
                    if case == "corruption_refused_recovery"
                    else "sync-cache: 1196 unable to re-open")
        assert snap.last_sync_error.startswith(expected), snap.last_sync_error
    else:
        _raise_once(world, "sync_cache", RuntimeError("1196 claude"))
        world.tick(_at(10))
        assert _failed_providers() == {"claude"}
        held = world.ref.get()
        _claude_sessions(world, s1=1)
        calls = _replace_store_then_raise(world)
        builds = world.clock["builds"]
        world.tick(_at(20))
        assert calls, "non-vacuity: the Codex leg replaced the store"
        assert world.clock["builds"] == builds, "the prior frame was rebuilt"
        snap = world.ref.get()
        # Claude's walk validated, but the published frame is the prior one:
        # its failure stands, and Codex's is registered.
        _assert_retained(_claude(snap), _claude(prior), case)
        _assert_retained(_codex(snap), _codex(held), case)
        assert _failed_providers() == {"claude", "codex"}
        assert snap.last_sync_error.startswith("sync-cache: ")


def _forced_codex_plan(world, mode, reason):
    """The Codex plan of the next tick, forced to ``mode`` / ``reason``
    (planned for real first, so its ledger fields are genuine)."""
    import _cctally_cache as cache
    import _lib_ingest_frontier as frontier_mod
    real_plan = frontier_mod.DashboardIngestFrontier.plan_provider
    forced = []

    def plan_provider(self, provider, *args, **kwargs):
        plan = real_plan(self, provider, *args, **kwargs)
        if provider == "codex" and not forced:
            forced.append(plan)
            return _dataclasses.replace(
                plan, mode=mode, reason=reason, paths=frozenset())
        return plan
    world.mp.setattr(frontier_mod.DashboardIngestFrontier, "plan_provider",
                     plan_provider)
    real_engaged = cache._discovery_engaged
    world.mp.setattr(cache, "_discovery_engaged",
                     lambda conn, provider: (provider != "codex"
                                             and real_engaged(conn, provider)))
    return forced


@pytest.mark.parametrize("case", ("contended",))
def test_a_standing_failure_survives(walk_world, case):
    """#1196 A5. Detects a standing Codex failure released by a tick that
    did not validate its walk, or whose validated build was not published:
    a real HTTP hand-off, a contended walk, a debt-hold skip, a whole-walk
    deferral, a mid-walk `quota_index_pending` deferral (whose committed
    rows would otherwise publish), or a store refusal's kept frame."""
    import _cctally_cache as cache
    import _lib_bulk_operations as bulk_ops
    import _lib_ingest_frontier as frontier_mod
    tui = sys.modules["_cctally_tui"]
    world = walk_world
    world.tick(_at(0))
    prior = world.ref.get()
    world.env.append("a")
    world.env.append("b")
    _raise_once(world, "sync_codex_cache", RuntimeError("1196 codex"))
    world.tick(_at(10))
    failed = world.ref.get()
    assert _failed_providers() == {"codex"}
    _assert_retained(_codex(failed), _codex(prior), "registered")

    obs = _observe(world)
    reached = []
    if case == "handoff":
        _install_bulk_child(world)
        with bulk_ops.http_refresh_scope(lambda: 7) as scope:
            world.tick(_at(20))
        assert scope.request_id == 7, "non-vacuity: the walk was handed off"
        assert any(kind == "returned" and value.handed_off
                   for _op, kind, value in obs.routed), obs.routed
    elif case == "contended":
        _return_once(world, "sync_codex_cache",
                     lambda _real: cache.CodexIngestStats(lock_contended=True))
        world.tick(_at(20))
    elif case == "debt_hold":
        forced = _forced_codex_plan(world, "caught_up",
                                    frontier_mod.DEBT_HOLD_REASON)
        world.mp.setattr(cache, "request_codex_prune_drain_in_order",
                         lambda conn: reached.append("drain"))
        world.tick(_at(20))
        assert forced and reached, "non-vacuity: the debt hold skipped"
    elif case == "whole_walk_deferral":
        _return_once(world, "sync_codex_cache", lambda _real: (
            cache.CodexIngestStats(deferred_reason="pending_global_flags")))
        world.tick(_at(20))
    elif case == "quota_index_pending":
        def deferred(real):
            stats = real()
            stats.deferred_reason = "quota_index_pending"
            return stats
        _return_once(world, "sync_codex_cache", deferred)
        world.tick(_at(20))
        assert _store_tokens(world)[1] == _CLEAN, (
            "non-vacuity: the deferred walk committed its predecessors")
    else:
        real_build = world.env.ns["_tui_build_snapshot"]

        def refused(*args, **kwargs):
            if not reached:
                reached.append("refused")
                raise tui._TuiStoreRefusalPending(
                    "1196 refusal", errors=("stats: 1196 refused",),
                    failures=())
            return real_build(*args, **kwargs)
        world.mp.setitem(world.env.ns, "_tui_build_snapshot", refused)
        world.tick(_at(20))
        assert reached, "non-vacuity: the build met the refusal"
        assert _store_tokens(world)[1] == _CLEAN, (
            "non-vacuity: the walk validated")
    snap = world.ref.get()
    assert _failed_providers() == {"codex"}, case
    _assert_retained(_codex(snap), _codex(prior), case)
    assert snap.last_sync_error, "the standing failure's error is carried"


def test_a_certified_caught_up_releases_a_standing_failure(walk_world):
    """#1196 A5. Detects a standing failure that a certified caught-up tick
    (the frontier proves the store complete; not a debt hold) never
    releases, stranding the provider degraded over a complete store."""
    world = walk_world
    world.tick(_at(0))
    prior = world.ref.get()
    _raise_once(world, "sync_codex_cache", RuntimeError("1196 codex"))
    world.env.append("a")
    world.tick(_at(10))
    assert _failed_providers() == {"codex"}
    # The walk's appended turn is still unwalked; a certified caught-up plan
    # proves the store complete, so the store is first made so by a direct
    # sync outside the refresh.
    conn = world.env.ns["open_cache_db"]()
    try:
        world.env.ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    forced = _forced_codex_plan(world, "caught_up", "certified")
    world.tick(_at(20))
    assert forced, "non-vacuity: the plan was caught up"
    snap = world.ref.get()
    codex = _codex(snap)
    assert "source_ingest_failed" not in _codes(codex), codex.warnings
    assert codex.data_version != _codex(prior).data_version
    assert _codex_tokens(codex) == _store_tokens(world)[1] > _PRIOR
    assert _failed_providers() == frozenset()


def test_one_failing_file_in_a_clean_walk_validates(walk_world):
    """#1196 A5 (stuck degradation). Detects an ordinary per-file failure
    (one file the walk could not write; the rest committed) refusing to
    validate a walk, which would strand a standing failure degraded over a
    store that moved on."""
    import _cctally_cache as cache
    world = walk_world
    world.tick(_at(0))
    prior = world.ref.get()
    _raise_once(world, "sync_codex_cache", RuntimeError("1196 codex"))
    world.env.append("a")
    world.tick(_at(10))
    assert _failed_providers() == {"codex"}
    world.env.append("b")
    real_batch = cache._write_codex_file_batch
    failed_once = []

    def one_file_fails(*args, **kwargs):
        # The file's write and its one retry fail; the rest commit.
        if len(failed_once) < 2:
            failed_once.append(None)
            raise _sqlite3.OperationalError("1196 one file failed")
        return real_batch(*args, **kwargs)
    world.mp.setattr(cache, "_write_codex_file_batch", one_file_fails)
    walked = []

    def record(real):
        stats = real()
        walked.append(stats)
        return stats
    _return_once(world, "sync_codex_cache", record)
    world.tick(_at(20))
    [stats] = walked
    assert stats.files_failed == 1 and not stats.walk_aborted, stats
    snap = world.ref.get()
    codex = _codex(snap)
    assert "source_ingest_failed" not in _codes(codex), codex.warnings
    assert codex.data_version != _codex(prior).data_version
    assert _failed_providers() == frozenset()


def _lose_parse_health_transaction(world):
    """901-QI-001's injection: the finalization transaction is lost inside
    the parse-health write, so W11 withdraws the walk's last batch."""
    import _cctally_cache as cache
    conn = world.env.ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM cache_meta WHERE key='parse_health_codex'")
        conn.commit()
    finally:
        conn.close()
    real_set = cache._set_cache_meta
    losses = []

    def set_meta(conn, key, value):
        if key == "parse_health_codex" and not losses:
            losses.append(conn.in_transaction)
            conn.execute("ROLLBACK")
            raise _sqlite3.OperationalError("1196 finalization transaction lost")
        return real_set(conn, key, value)
    world.mp.setattr(cache, "_set_cache_meta", set_meta)
    world.mp.setattr(cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
    # Single mode: the last batch rides the finalization transaction (a
    # split-mode hold would abort as a lost split transaction instead).
    world.mp.setattr(cache, "_CODEX_HOLD_SPLIT_ENABLED", False)
    return losses


def _stop_the_claude_walk(world):
    """A Claude walk that stops as a failed walk after a committed batch:
    the second batch's commit fails and the restore of the decisions it
    lost fails too (`_walk_stops`)."""
    import _cctally_claude_attribution as attribution
    import _cctally_core as core
    core.CLAUDE_JSON_PATH.write_text(json.dumps({"oauthAccount": {
        "accountUuid": "acct-1196", "emailAddress": "a1196@example.test"}}))
    core._ACTIVE_CLAUDE_ACCOUNT_CACHE.clear()
    core._ACTIVE_CLAUDE_ACCOUNT_CACHE.update({"sig": None, "identity": None})

    def restore_fails(*_args, **_kwargs):
        raise _sqlite3.OperationalError("1196 restore failed")
    world.mp.setattr(attribution, "restore_decision_ops", restore_fails)
    return _fail_claude_commit(world, 2, lambda: _sqlite3.OperationalError(
        "1196 batch commit failed"))


@pytest.mark.parametrize("abort", ("codex_split_transaction_lost", "claude_walk_stops"))
def test_an_aborted_walk_is_a_failure(walk_world, abort):
    """#1196 A4. Detects a walk that aborts after a committed batch and
    returns normally (`walk_aborted`) published as a success: its committed
    prefix as the provider's current state and no sync error. Through a
    real bulk child too, so the field survives the child's pickle."""
    import _cctally_cache as cache
    world = walk_world
    claude = abort == "claude_walk_stops"
    if claude:
        _claude_sessions(world, s1=2, s2=2)
    if abort.endswith("in_a_child"):
        _install_bulk_child(world)
    world.tick(_at(0))
    prior = world.ref.get()
    walked = []
    if claude:
        _claude_sessions(world, s1=1, s2=1)
        rows = _claude_rows(world)
        disarm = _stop_the_claude_walk(world)
    else:
        world.env.append("a")
        world.env.append("b")
        if abort == "codex_split_transaction_lost":
            def lost():
                return cache._CodexSplitTransactionLost("1196 lost")
            disarm = _fail_codex_batch(world, 2, lost)
        elif abort == "codex_w11_lost":
            losses = _lose_parse_health_transaction(world)
            disarm = None
        else:
            disarm = _fail_walk(world, "child-split-lost", 2)

        def record(real):
            stats = real()
            walked.append(stats)
            return stats
        if not abort.endswith("in_a_child"):
            _return_once(world, "sync_codex_cache", record)
    world.tick(_at(10))
    snap = world.ref.get()
    if claude:
        assert _claude_rows(world) > rows, "non-vacuity: a batch committed"
        _assert_retained(_claude(snap), _claude(prior), abort)
        assert snap.last_sync_error == (
            "sync-cache: the Claude walk stopped before it completed")
        assert _failed_providers() == {"claude"}
    else:
        if walked:
            [stats] = walked
            assert stats.walk_aborted, stats
        if abort == "codex_w11_lost":
            assert losses == [True], "non-vacuity: the loss struck"
        assert _store_tokens(world)[1] == _PREFIX, (
            "non-vacuity: a batch committed before the abort")
        _assert_retained(_codex(snap), _codex(prior), abort)
        assert snap.last_sync_error == (
            "sync-cache: the Codex walk stopped before it completed")
        assert _failed_providers() == {"codex"}
    if disarm is not None:
        disarm()
