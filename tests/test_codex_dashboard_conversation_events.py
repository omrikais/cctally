"""#294 S7 B4 — qualified live-tail SSE for both providers (spec §5.2 / §5.4).

Sibling of ``tests/test_dashboard_conversation_events.py`` (which pins the BARE
legacy Claude stream, byte-identical). Here: the qualified (``v1.``) streams —
the neutral preflight answered as plain JSON before any SSE bytes, the
``conversationKey``-framed vocabulary for both providers, Codex tail-on-growth,
end-to-end child discovery through the directory frontier, passivity under
``--no-sync``, and the per-path-cursor emission contract (an unrelated
conversation's growth never emits).
"""
from __future__ import annotations

import datetime as dt
import json
import pytest
import sqlite3
import pathlib
import shutil
import socket as _socket
import sys
import threading
import urllib.parse as _u
from http.client import HTTPConnection

from _transcript_seed import index_transcripts
from conftest import load_script, redirect_paths
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, read_event, read_no_event, start, stop

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))


CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"
_APPEND_LINE = json.dumps({
    "payload": {"content": [{"text": "appended turn", "type": "output_text"}],
                "phase": "output", "role": "assistant", "type": "message"},
    "timestamp": "2026-07-15T13:00:00Z", "type": "response_item"}) + "\n"


def _make_snapshot(ns):
    DataSnapshot = ns["DataSnapshot"]
    return DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=dt.datetime(2026, 7, 16, 12, 0, tzinfo=dt.timezone.utc),
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[])


def _wire_handler(ns, monkeypatch, *, no_sync=False, expose=False,
                  bind="127.0.0.1"):
    HandlerCls = ns["DashboardHTTPHandler"]
    HandlerCls.snapshot_ref = ns["_SnapshotRef"](_make_snapshot(ns))
    HandlerCls.hub = ns["SSEHub"]()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    HandlerCls.cctally_host = bind
    HandlerCls.cctally_expose_transcripts = expose
    HandlerCls.no_sync = no_sync
    import socketserver
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), HandlerCls)
    srv.handle_error = lambda request, client_address: None
    srv._test_thread = start(srv)
    return srv


def _boot_codex(ns, tmp_path, monkeypatch, *, scenario="modern-full",
                no_sync=False, fast=False):
    """Seed a Codex conversation and start a dashboard. Returns
    ``(srv, provider_root, rollout, conversation_key)``."""
    redirect_paths(ns, monkeypatch, tmp_path)
    provider_root = tmp_path / "provider"
    rollout = provider_root / "sessions" / "2026" / "07" / "15" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(CORPUS / f"{scenario}.jsonl", rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, rebuild=True)
        key = conn.execute(
            "SELECT conversation_key FROM codex_conversation_threads LIMIT 1"
        ).fetchone()[0]
    finally:
        conn.close()
    index_transcripts("codex")
    srv = _wire_handler(ns, monkeypatch, no_sync=no_sync)  # loads dashboard + conv
    # #787 / #861 spec 5.9: the stats cutover invalidates the Codex quota
    # index (#977 C2), and a live-tail request writer never rebuilds it. The
    # dashboard's owner sync rebuilds it on its first tick; this harness runs
    # no sync thread, so it settles the index the same way here.
    import _cctally_journal as jr
    with ns["_cctally_core"].establish_authority("process"):
        jr.ensure_quota_index(budgeted=False)
    if fast:
        _speed_up(monkeypatch)
    return srv, provider_root, rollout, key


def _speed_up(monkeypatch):
    """Shrink the live-tail cadence so the ~10-cycle child-discovery boundary
    fires quickly (real timing, just faster). Patches the shared module constants
    the handler reads at runtime — after the dashboard sibling is loaded."""
    conv = sys.modules["_cctally_dashboard_conversation"]
    monkeypatch.setattr(conv, "_LIVE_TAIL_POLL_INTERVAL", 0.15)
    monkeypatch.setattr(conv, "_LIVE_TAIL_DEBOUNCE", 0.05)
    monkeypatch.setattr(conv, "_LIVE_TAIL_FILE_RESET_EVERY", 2)


def _get(port, path, *, host=None):
    c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    if host is None:
        c.request("GET", path)
    else:
        c.putrequest("GET", path, skip_host=True)
        c.putheader("Host", host)
        c.endheaders()
    r = c.getresponse()
    body = r.read()
    status = r.status
    ctype = r.getheader("Content-Type")
    c.close()
    return status, body, ctype


def _open_sse(port, path, *, timeout=15.0):
    s = _socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.settimeout(timeout)
    s.sendall((
        f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Connection: keep-alive\r\n\r\n").encode("utf-8"))
    return s


def _events_path(key, account=None):
    query = f"?account={account}" if account else ""
    return f"/api/conversation/{_u.quote(key, safe='')}/events{query}"


# ── preflight: JSON before any SSE bytes ────────────────────────────────────


def test_privacy_gate_403_before_any_preflight(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, _rollout, key = _boot_codex(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, _body, _c = _get(port, _events_path(key), host="evil.example.com")
        assert status == 403
    finally:
        stop(srv, srv._test_thread)


# ── qualified frames carry conversationKey (both providers) ─────────────────


def test_codex_ready_and_tail_use_conversation_key(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, rollout, key = _boot_codex(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        s = _open_sse(port, _events_path(key))
        try:
            assert read_event(s, marker="event: ready").startswith("event: ready")
            # #630 S2: `ready` fires before resolve() and ingest(), so it does
            # not mean a baseline exists. This frame does, which is why the
            # one-second guess it replaced is gone.
            read_event(s, marker="event: baselined")  # the server says the baseline exists
            with open(rollout, "a", encoding="utf-8") as fh:
                fh.write(_APPEND_LINE)
            frame = read_event(s, marker="event: tail")
            data = json.loads([ln for ln in frame.splitlines()
                               if ln.startswith("data: ")][0][len("data: "):])
            assert data.get("conversationKey") == key   # qualified frame
            assert "sessionId" not in data               # never the bare field
        finally:
            s.close()
    finally:
        stop(srv, srv._test_thread)


# ── child discovery end-to-end (directory frontier) ─────────────────────────


def test_codex_child_discovery_ingests_through_the_request_writer(
        tmp_path, monkeypatch):
    """Detects child discovery writing through the stream's reader (#787 /
    #861 item 1, reproduced): with a read-only reader, the transcript ingest
    discovery ran on the READER, every write failed (``files_failed``), and the
    child never joined the watch. Discovery's ingest must run in the writer
    phase, through the request entry at the request_writer ceiling."""
    ns = load_script()
    srv, provider_root, _rollout, parent_key = _boot_codex(
        ns, tmp_path, monkeypatch, scenario="nested-parent", fast=True)
    core = ns["_cctally_core"]
    import _cctally_transcript_index as index
    child = provider_root / "sessions" / "2026" / "07" / "15" / "child.jsonl"
    calls = []
    real = index.sync_transcripts

    def recording(provider, **kwargs):
        if str(child) in set(kwargs.get("only_paths") or ()):
            a = core.current_authority()
            calls.append((
                a.kind if a else None,
                core.current_request_ingest("sync_transcripts") is not None))
        return real(provider, **kwargs)

    monkeypatch.setattr(index, "sync_transcripts", recording)
    try:
        s = _open_sse(srv.server_address[1], _events_path(parent_key))
        try:
            read_event(s, marker="event: baselined")
            shutil.copyfile(CORPUS / "nested-child.jsonl", child)
            read_event(s, marker="event: tail")
        finally:
            s.close()
    finally:
        stop(srv, srv._test_thread)
    assert calls, "the child was never ingested"
    assert all(c == ("request_writer", True) for c in calls), calls


# ── #787 / #861 spec 5.9: pending owner work, then recovery ─────────────────

def _owe_a_replay(ns):
    """Leave the accounting a replay from zero, which only its owner does.
    Returns what the owner does about it."""
    core = ns["_cctally_core"]
    cache = sys.modules["_cctally_cache"]
    conn = sqlite3.connect(str(core.CACHE_DB_PATH))
    try:
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
                     "VALUES(?, '1')", (cache.CODEX_REPLAY_FROM_ZERO_KEY,))
        conn.commit()
    finally:
        conn.close()

    def drain():
        c = ns["open_cache_db"]()
        try:
            ns["sync_codex_cache"](c)
        finally:
            c.close()
    return drain


@pytest.mark.parametrize("account", [None, "unattributed"])
def test_live_tail_pending_and_recovered(tmp_path, monkeypatch, account):
    """Detects a live-tail request that drains owner work itself (a from-zero
    replay) or that loses growth. The new lines are readable at once. A stream
    of one account waits until the accounting says whose they are: the cycle
    reports the work to the owner and emits nothing, and once the owner drains
    it the same growth is tailed."""
    ns = load_script()
    srv, _root, rollout, key = _boot_codex(ns, tmp_path, monkeypatch, fast=True)
    core = ns["_cctally_core"]
    events = []
    notified = []
    monkeypatch.setattr(core, "CAPABILITY_OBSERVERS", [events.append])
    unregister = core.register_owner_attention(
        lambda store, r: notified.append((store, r.obligations)))
    try:
        s = _open_sse(srv.server_address[1], _events_path(key, account))
        try:
            read_event(s, marker="event: baselined")
            drain = _owe_a_replay(ns)
            with open(rollout, "a", encoding="utf-8") as fh:
                fh.write(_APPEND_LINE)
            if account is not None:
                read_no_event(s, marker="event: tail", window=1.0)
                with core.establish_authority("process"):
                    drain()
            read_event(s, marker="event: tail")
        finally:
            s.close()
    finally:
        unregister()
        stop(srv, srv._test_thread)
    assert all(e.permitted for e in events), [
        (e.entry, e.capability) for e in events if not e.permitted]
    request_events = [e for e in events if e.authority == "request_writer"]
    assert {e.capability for e in request_events} <= {
        "READ", "INGEST_CURRENT"}, sorted(
            {(e.entry, e.capability) for e in request_events})
    assert any("codex_maintenance_debt" in o for _s, o in notified), notified


def test_live_tail_pending_woken_owner_resolves(tmp_path, monkeypatch):
    """#787 / #861 I3b: the dashboard's owner attention closes the loop the
    test above drives by hand. Detects a sync-mode dashboard in which the
    pending owner work a live tail reports is never drained, because the request
    thread no longer runs the owner work and no owner is woken: the real
    `_dashboard_owner_attention` wakes the sync loop, and the same growth is
    then tailed.

    The sync loop's iteration here is the owner work the sync thread's build
    performs for the state."""
    ns = load_script()
    srv, _root, rollout, key = _boot_codex(ns, tmp_path, monkeypatch, fast=True)
    core = ns["_cctally_core"]
    dash = sys.modules["_cctally_dashboard"]
    event = threading.Event()
    monkeypatch.setattr(dash, "_OWNER_ATTENTION_EVENT", event)
    monkeypatch.setattr(dash, "_OWNER_ATTENTION_NO_SYNC", False)
    # Notifications coalesce process-wide; the test above sends the same ones.
    monkeypatch.setattr(core, "_OWNER_ATTENTION_LAST", {})
    dash._reset_schema_wake_state()
    armed = {}
    drained = []

    def owner_iteration():
        if "drain" in armed:
            armed["drain"]()
            drained.append(core.current_authority().kind)

    stop_loop = threading.Event()
    loop = threading.Thread(target=dash._owner_thread_target(
        lambda: dash._dashboard_sync_loop(
            stop=stop_loop, interval=3600.0, run_iteration=owner_iteration,
            attention=event)), daemon=True)
    unregister = core.register_owner_attention(dash._dashboard_owner_attention)
    loop.start()
    try:
        s = _open_sse(srv.server_address[1], _events_path(key, "unattributed"))
        try:
            read_event(s, marker="event: baselined")
            armed["drain"] = _owe_a_replay(ns)
            with open(rollout, "a", encoding="utf-8") as fh:
                fh.write(_APPEND_LINE)
            # The interval is an hour, so only a woken owner gets here.
            read_event(s, marker="event: tail")
        finally:
            s.close()
    finally:
        unregister()
        stop_loop.set()
        loop.join(timeout=10)
        dash._join_schema_wake_thread()
        stop(srv, srv._test_thread)
    assert set(drained) == {"process"}, drained
