"""#179: the dashboard binds before its first sync, and a nested subagent links."""
import gc
import json
import sys
import types
import sqlite3

from conftest import (  # type: ignore
    load_script,
    redirect_paths,
)

from tests._support_http import (PRESENCE_BACKSTOP_SECONDS,
                                 inert_startup_heap_freeze, start, stop)


def test_dashboard_initial_snapshot_never_syncs(monkeypatch, tmp_path):
    """#179 + #278 A1: the foreground initial snapshot must never run the heavy
    sync — that work is owned by the background _DashboardSyncThread.

    --no-sync keeps the full pre-bind build via _tui_build_snapshot(skip_sync=True).
    A NORMAL launch now uses the cheap A1 seed, which bypasses _tui_build_snapshot
    entirely and calls the current_week / forecast builders directly with
    skip_sync=True — so it likewise never ingests before the bind."""
    import types
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import cctally  # the loaded main module namespace
    import _cctally_tui as tui
    import _cctally_dashboard as dash

    # --no-sync: the full pre-bind build, skip_sync=True.
    cap_full = {}

    def fake_build(*a, **kw):
        cap_full["skip_sync"] = kw.get("skip_sync")
        return object()  # opaque snapshot; helper just returns it

    monkeypatch.setattr(cctally, "_tui_build_snapshot", fake_build)
    dash._dashboard_initial_snapshot(
        types.SimpleNamespace(no_sync=True), pinned_now=None,
        display_tz_pref_override=None)
    assert cap_full["skip_sync"] is True, "--no-sync must still skip_sync"

    # Normal launch: the cheap seed bypasses _tui_build_snapshot and calls the
    # headline builders directly with skip_sync=True (never ingesting).
    cap_full.clear()
    seed_calls = {}

    def fake_cw(conn, now_utc, *, skip_sync=False, **kw):
        seed_calls["cw"] = skip_sync
        return None

    def fake_fc(conn, now_utc, *, skip_sync=False, **kw):
        seed_calls["fc"] = skip_sync
        return None

    monkeypatch.setattr(tui, "_tui_build_current_week", fake_cw)
    monkeypatch.setattr(tui, "_tui_build_forecast_view", fake_fc)
    dash._dashboard_initial_snapshot(
        types.SimpleNamespace(no_sync=False), pinned_now=None,
        display_tz_pref_override=None)
    assert seed_calls == {"cw": True, "fc": True}
    assert "skip_sync" not in cap_full, (
        "a normal launch must NOT route through _tui_build_snapshot (cheap seed)"
    )


# --- U8-G1: real-server bind-before-sync (#179 regression, #217 S1) ---------
# A REAL ThreadingHTTPServer on an ephemeral port (mirrors production's
# _QuietThreadingHTTPServer) proving the HTTP port is bound and ACCEPTING before
# the heavy sync completes. The existing tests/test_dashboard_reingest_179.py
# coverage above is monkeypatch-level (asserts _dashboard_initial_snapshot uses
# skip_sync=True); this exercises the end-to-end ordering against a live socket.

import argparse     # noqa: E402
import socketserver  # noqa: E402
import threading     # noqa: E402
from http.client import HTTPConnection  # noqa: E402


def _make_snapshot(ns):
    return ns["_empty_dashboard_snapshot"]()


def test_real_server_binds_and_serves_before_sync_completes(tmp_path, monkeypatch):
    """The #179 invariant, end-to-end: with the background sync still mid-flight
    (a run_sync_now blocked on a test-held event), the bound HTTP port must
    ACCEPT and answer /api/data from the seeded snapshot — proving the bind does
    not wait on sync_cache. A pre-#179 ordering (sync before bind) would make the
    port unreachable until the event released."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)

    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]

    HandlerCls.snapshot_ref = SnapshotRef(_make_snapshot(ns))
    HandlerCls.hub = SSEHub()
    # #583 S3 §7: `/api/data` serves the most recently PUBLISHED state,
    # so a bare reference is not enough — seed the hub exactly as
    # `cmd_dashboard` does before the HTTP server binds.
    HandlerCls.hub.publish(HandlerCls.snapshot_ref.get())
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.no_sync = False
    HandlerCls.cctally_host = "127.0.0.1"

    # A "heavy sync" that blocks until the test releases it — stands in for a
    # long sync_cache / reingest. The background sync thread enters it and parks.
    sync_entered = threading.Event()
    release_sync = threading.Event()
    sync_completed = threading.Event()

    def blocking_sync():
        sync_entered.set()
        release_sync.wait(timeout=10)
        sync_completed.set()

    HandlerCls.run_sync_now = staticmethod(blocking_sync)

    # Background sync thread starts (and parks inside blocking_sync) BEFORE the
    # bind — the production ordering: _DashboardSyncThread.start() precedes the
    # ThreadingHTTPServer construction.
    sync_thread = threading.Thread(target=blocking_sync, daemon=True)
    sync_thread.start()
    assert sync_entered.wait(timeout=PRESENCE_BACKSTOP_SECONDS), "sync thread did not start"

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), HandlerCls)
    http_thread = start(srv)
    try:
        port = srv.server_address[1]
        # The sync is STILL blocked — prove it, then prove the port answers.
        assert not sync_completed.is_set(), "sync should still be blocked"
        c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/data")
        r = c.getresponse()
        body = r.read()
        c.close()
        assert r.status == 200, (r.status, body)
        # Still blocked at the moment we got served — the bind did not wait.
        assert not sync_completed.is_set(), (
            "port answered only after sync completed — bind blocked on sync (#179)"
        )
    finally:
        release_sync.set()
        stop(srv, http_thread)
        # timing-budget: the background sync thread has returned now that `release_sync` is set
        sync_thread.join(timeout=PRESENCE_BACKSTOP_SECONDS)


# --- #218 I-C.3: real cmd_dashboard bind-before-sync, at the production call site
# The test above proves the invariant against a HAND-BUILT ThreadingTCPServer.
# This drives the PRODUCTION cmd_dashboard far enough to construct its OWN real
# HTTP server (the bind) and proves that bind is reached while the background
# _DashboardSyncThread's sync is blocked mid-flight — the #179 ordering at the
# real call site. We stop AT the bind (a sentinel raised from the server ctor) so
# serve_forever / the browser open / the signal wait never run.


class _BindReached(Exception):
    """Raised from the patched server ctor right after the real bind to
    short-circuit cmd_dashboard before serve_forever."""


def test_real_cmd_dashboard_binds_before_background_sync_completes(tmp_path, monkeypatch):
    """The #179 invariant END-TO-END through cmd_dashboard: with the background
    _DashboardSyncThread's sync provably blocked (parked in a patched
    _make_run_sync_now), cmd_dashboard must still reach and complete the real
    ThreadingHTTPServer bind — proving the bind does not wait on the first
    background sync.

    Regression guard: a pre-#179 ordering that gated the bind on the first
    background sync would hang the worker on the blocked sync, so the bind event
    would never fire within the join timeout."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    (tmp_path / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
    import _cctally_dashboard as dash   # same module object load_script loaded

    # Background sync seam: park the _DashboardSyncThread's sync indefinitely so
    # it is provably mid-flight (and can NEVER complete) for the whole run.
    sync_entered = threading.Event()
    park_forever = threading.Event()   # never set → the bg sync daemon parks

    def fake_make_run_sync_now(*a, **k):
        def _blocking(*aa, **kk):
            sync_entered.set()
            park_forever.wait()        # park (no spin); daemon dies at exit
        return _blocking
    monkeypatch.setattr(dash, "_make_run_sync_now", fake_make_run_sync_now)

    # Neutralize the update-check thread (no network / side effects).
    class _NoopThread(threading.Thread):
        def __init__(self, *a, **k):
            super().__init__(daemon=True)

        def run(self):
            pass
    monkeypatch.setattr(dash, "_DashboardUpdateCheckThread", _NoopThread)
    real_thread = threading.Thread

    def _thread_factory(*args, **kwargs):
        if kwargs.get("name") == "dashboard-conversations-sync":
            return _NoopThread()
        return real_thread(*args, **kwargs)

    # #630 S2: patch the IMPORTER's reference, never the shared
    # stdlib module object, which every other importer and every
    # concurrent thread resolves through.
    _iso_threading = types.SimpleNamespace(**vars(dash.threading))
    _iso_threading.Thread = _thread_factory
    monkeypatch.setattr(dash, "threading", _iso_threading)

    # #1104: the collector hook that keeps a full collection from walking the
    # whole heap is installed by the time the page can be asked for anything.
    def heap_policies():
        return [hook for hook in gc.callbacks
                if isinstance(getattr(hook, "__self__", None),
                              dash._StartupHeapFreeze)]

    # Record the REAL bind, then stop cmd_dashboard before serve_forever.
    bound: dict = {}
    _RealServer = dash._QuietThreadingHTTPServer

    class _RecordingServer(_RealServer):
        def __init__(self, addr, handler):
            super().__init__(addr, handler)         # the REAL bind happens here
            bound["port"] = self.server_address[1]
            bound["heap_policy"] = heap_policies()
            self.server_close()                     # release the listening socket
            raise _BindReached
    monkeypatch.setattr(dash, "_QuietThreadingHTTPServer", _RecordingServer)
    inert_startup_heap_freeze(monkeypatch, dash)

    args = argparse.Namespace(host="127.0.0.1", port=0, no_browser=True,
                              no_sync=False, sync_interval=1000, tz=None)

    rc: dict = {}

    def run_it():
        try:
            # #787 / #861 spec 5.1: `cmd_dashboard` runs on the CLI main
            # thread at `process`; the test's thread establishes it.
            with sys.modules["_cctally_core"].establish_authority("process"):
                rc["ret"] = dash.cmd_dashboard(args)
        except _BindReached:
            rc["bind_reached"] = True
        except BaseException as exc:                # surface anything unexpected
            rc["err"] = repr(exc)
    before_threads = set(threading.enumerate())
    worker = real_thread(target=run_it, daemon=True)
    worker.start()
    # timing-budget: `cmd_dashboard` has raised `_BindReached` on its own thread, so `rc` and `bound` are final
    worker.join(timeout=PRESENCE_BACKSTOP_SECONDS)

    assert not worker.is_alive(), f"cmd_dashboard hung before the bind; rc={rc}"
    assert rc.get("err") is None, rc["err"]
    # The real HTTP bind was reached even though the background sync can never
    # complete (park_forever is never set) — bind is not gated on sync (#179).
    assert rc.get("bind_reached") is True, rc
    assert bound.get("port", 0) > 0, rc
    assert len(bound["heap_policy"]) == 1, "no collector policy while serving"
    assert heap_policies() == [], "the collector hook outlived the command"
    # #787 / #861: a cmd_dashboard that stops before serving unregisters its
    # owner-attention callback. A leaked callback outlives the run (the
    # kernel is never reloaded), and a later reader that meets a behind store
    # wakes a schema writer through this run's namespace, writing to whatever
    # data directory is current then.
    core = sys.modules["_cctally_core"]
    assert dash._dashboard_owner_attention not in \
        core._OWNER_ATTENTION_CALLBACKS, "owner-attention callback leaked"
    # Non-vacuity: the background sync seam was genuinely exercised and parked, so
    # the "blocked sync" premise is real (not a sync that was skipped entirely).
    assert sync_entered.wait(timeout=PRESENCE_BACKSTOP_SECONDS), "background sync seam was never exercised"

    # #630 S2: release the parked background sync and reap its thread. Leaving
    # it parked leaked a live daemon into every later test on this worker, and
    # the #630 S2 leaked-thread guard reports exactly that. "The daemon dies at
    # exit" is true of the process, not of the run: the thread outlives this
    # item by minutes and can observe a later test's patches while it does.
    park_forever.set()
    reaped = []
    for parked in threading.enumerate():
        if parked in before_threads or parked is threading.current_thread():
            continue
        # `cmd_dashboard` raised `_BindReached` before returning the sync
        # thread it started, so the only handle on that thread's stop event is
        # the bound method it runs. `_TuiSyncThread._run` polls `_stop` every
        # 0.1 s, so setting it ends the loop promptly.
        #
        # A thread WITHOUT that shape was not started by `cmd_dashboard`, and
        # this test owns neither its lifetime nor its failure. Joining every
        # thread that merely appeared during the window cost thirty seconds and
        # then failed this test for someone else's thread — which under
        # `--dist load`, where an unrelated thread can start at any moment, is
        # the load-fragile red this session removes.
        owner = getattr(getattr(parked, "_target", None), "__self__", None)
        if isinstance(owner, dash._StartupHeapFreeze):
            # #1110: the heap-freeze worker starts before the server is built
            # and waits for a first complete frame that never comes, and the
            # bind abort skips the shutdown that would stop it. Left alone it
            # waits for the rest of the worker's life; the leaked-thread
            # teardown fails this test 30 s later for it.
            owner.stop()
            # timing-budget: `run` returns as soon as `stop` sets its wake event
            parked.join(timeout=PRESENCE_BACKSTOP_SECONDS)
            assert not parked.is_alive(), "the heap-freeze worker did not exit after stop()"
            continue
        stop_event = getattr(owner, "_stop", None)
        if not isinstance(stop_event, threading.Event):
            continue
        stop_event.set()
        # timing-budget: `_TuiSyncThread._run` polls the `_stop` event just set every 0.1 s
        parked.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        reaped.append(parked)
        assert not parked.is_alive(), (
            f"thread {parked.name!r} started by cmd_dashboard did not exit "
            f"after its stop event was set")
    assert reaped, (
        "no cmd_dashboard sync thread matched the stop-event shape, so this "
        "loop reaped nothing; the background-sync assertion above says one was "
        "started")


# --- #217 S1 / U6: nested-agent links ------------------------------------------
# A >16 KB nested-subagent grandchild result whose `agentId:` trailer lands past
# the 16 KB tool_result clip still links to its subagent, instead of degrading
# to a flat top-level card.

def _spawn_and_grandchild_lines():
    """An assistant spawn (Task tool_use) + a user grandchild tool_result whose
    string content carries an agentId: trailer PAST the 16 KB cap."""
    spawn = json.dumps({
        "type": "assistant", "uuid": "a-spawn", "sessionId": "s1",
        "requestId": "r1", "timestamp": "2026-06-01T00:00:00Z",
        "message": {"role": "assistant", "id": "m1", "model": "claude-opus-4-7",
                    "content": [{"type": "tool_use", "name": "Task", "id": "tu-g",
                                 "input": {"description": "deep audit",
                                           "subagent_type": "Explore"}}],
                    "usage": {"input_tokens": 10, "output_tokens": 5,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}}}) + "\n"
    filler = "F" * 16500   # pushes the agentId: trailer past the 16 KB cap
    body = (filler + "\nagentId: eeee5555 (use SendMessage to continue)\n"
            "<usage>subagent_tokens: 321 tool_uses: 4 duration_ms: 88</usage>")
    result = json.dumps({
        "type": "user", "uuid": "u-result", "sessionId": "s1",
        "timestamp": "2026-06-01T00:01:00Z",
        "message": {"role": "user",
                    "content": [{"type": "tool_result", "content": body,
                                 "tool_use_id": "tu-g"}]}}) + "\n"
    return spawn + result


def _grandchild_links(ns):
    """True iff session s1's grandchild eeee5555 links into subagent_meta."""
    import _lib_conversation_query as cq
    from _lib_transcript_reader import open_reader
    from _transcript_seed import index_transcripts
    (ns["_cctally_core"].APP_DIR / "config.json").write_text(
        '{"conversation": {"retention_days": 0}}')      # the lines have old dates
    index_transcripts("claude")
    with open_reader("claude") as reader:
        out = cq.get_conversation(reader, "s1")
    return out is not None and "eeee5555" in (out.get("subagent_meta") or {})


def test_017_grandchild_over_16kb_links(tmp_path, monkeypatch):
    """The load-bearing end-to-end #217 S1 / U6 case: a >16 KB grandchild links
    (the structured stamp runs over the full raw)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True, exist_ok=True)
    (projects / "s1.jsonl").write_text(_spawn_and_grandchild_lines())
    assert _grandchild_links(ns)
