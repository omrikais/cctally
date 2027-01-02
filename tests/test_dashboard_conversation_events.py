"""Tests for the per-conversation live-tail SSE endpoint
``GET /api/conversation/<id>/events`` (conversation live-tail, spec §2).

Boots a real ``DashboardHTTPHandler`` against a fixture cache.db seeded from
REAL JSONL files on disk (the watch loop fast-polls + targeted-syncs the
session's actual files), then drives the SSE stream over a raw socket with the
``read1``/deadline pattern from ``tests/test_dashboard_api_events.py`` (a
Content-Length-less ``text/event-stream`` blocks on ``read(n)`` under Python
3.14, so we read whatever is buffered and stop at a deadline).

Covered: the fail-closed privacy gate (non-IP-literal Host → 403), tail-on-
growth (append a JSONL line → ``event: tail`` arrives + the new turn is
queryable), and ``--no-sync`` passivity (no ingest, no emit; data is frozen).
"""
import datetime as dt
import json
import pathlib
import socket as _socket
import socketserver
import sys
import threading
import time
from http.client import HTTPConnection

from _transcript_seed import index_transcripts
from conftest import load_script, redirect_paths
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, read_event, read_no_event, start, stop

# A real model id from CLAUDE_MODEL_PRICING so token-derived cost is non-zero.
_MODEL = "claude-opus-4-8"


def _asst_line(uuid, msg_id, req_id, text, *, sid="s1",
               ts="2026-06-01T00:00:00Z", model=_MODEL, out_tokens=5):
    return json.dumps({
        "type": "assistant", "uuid": uuid, "sessionId": sid,
        "requestId": req_id, "timestamp": ts,
        "message": {"role": "assistant", "id": msg_id, "model": model,
                    "content": [{"type": "text", "text": text}],
                    "usage": {"input_tokens": 10, "output_tokens": out_tokens,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}},
    }) + "\n"


def _background_lines(*, sid="s1", task_id="kravg1b9s",
                      tool_use_id="toolu_bg"):
    placeholder = (
        'MCP tool "codex/codex" is still running after 120s. It was moved to '
        f'the background as task {task_id} and keeps running; you\'ll receive a '
        'notification with the result when it completes. To stop it, use '
        f'TaskStop with task_id "{task_id}".'
    )
    call = json.dumps({
        "type": "assistant", "uuid": "a_bg", "sessionId": sid,
        "requestId": "r_bg", "timestamp": "2026-07-30T20:40:00Z",
        "message": {
            "role": "assistant", "id": "m_bg", "model": _MODEL,
            "content": [{"type": "tool_use", "id": tool_use_id,
                         "name": "mcp__codex__codex",
                         "input": {"prompt": "inspect the repository"}}],
            "usage": {"input_tokens": 10, "output_tokens": 5,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
        },
    }) + "\n"
    pending = json.dumps({
        "type": "user", "uuid": "u_bg", "sessionId": sid,
        "timestamp": "2026-07-30T20:42:00Z",
        "message": {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": tool_use_id,
            "content": placeholder,
        }]},
    }) + "\n"
    result = '{"threadId":"t-live","content":"recovered live"}'
    notification = json.dumps({
        "type": "attachment", "uuid": "n_bg", "sessionId": sid,
        "timestamp": "2026-07-30T20:51:16.312Z",
        "attachment": {
            "type": "queued_command", "commandMode": "task-notification",
            "prompt": (
                "<task-notification>\n"
                f"<task-id>{task_id}</task-id>\n"
                "<status>completed</status>\n"
                "<summary>MCP task kravg1b9 done.</summary>\n"
                f"<result>{result}</result>\n"
                "</task-notification>"
            ),
        },
    }) + "\n"
    return call + pending, notification, result, tool_use_id


def _make_snapshot(ns):
    DataSnapshot = ns["DataSnapshot"]
    return DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=dt.datetime(2026, 6, 3, 12, 0, tzinfo=dt.timezone.utc),
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[],
    )


def _boot(ns, tmp_path, monkeypatch, *, bind="127.0.0.1", expose=False,
          no_sync=False, initial_jsonl=None):
    """Seed cache.db from a REAL JSONL file (session ``s1``) and start a
    server. Returns ``(srv, projects_dir, session_jsonl)``; caller must
    ``stop(srv, srv._test_thread)``."""
    redirect_paths(ns, monkeypatch, tmp_path)
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))

    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True, exist_ok=True)
    jsonl = projects / "s1.jsonl"
    jsonl.write_text(
        initial_jsonl
        if initial_jsonl is not None
        else _asst_line("a1", "m1", "r1", "answer A", sid="s1")
    )

    # Full core and transcript ingest, so the watch loop can resolve and
    # baseline the session.
    conn = ns["open_cache_db"]()
    try:
        ns["sync_cache"](conn, rebuild=True)
    finally:
        conn.close()
    (ns["_cctally_core"].APP_DIR / "config.json").write_text(
        '{"conversation": {"retention_days": 0}}')      # the lines have old dates
    index_transcripts("claude")

    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]

    HandlerCls.snapshot_ref = SnapshotRef(_make_snapshot(ns))
    HandlerCls.hub = SSEHub()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    HandlerCls.cctally_host = bind
    HandlerCls.cctally_expose_transcripts = expose
    HandlerCls.no_sync = no_sync

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), HandlerCls)
    # #630 S2: `socketserver.ThreadingTCPServer` sets `daemon_threads = False`
    # as its class default, so `start()` sets the flag on this instance and
    # installs the holder that records the resulting daemon handlers. An
    # earlier form assigned `daemon_threads = False` here on the belief that
    # `block_on_close` is `not daemon_threads` and that the stdlib list is
    # otherwise unusable; the first half is false — see `_TrackedHandlerThreads`
    # — and the assignment only restated the class default. A live-tail handler
    # that outlived `stop()`'s reap was therefore a non-daemon thread, and a
    # non-daemon thread blocks its xdist worker's interpreter exit for its full
    # remaining duration.
    # #220, as amended by #630 S2: this server's in-flight watch-loop handler
    # used to be abandoned at teardown, because callers only `srv.shutdown()`,
    # which stops the accept loop and nothing else. That daemon thread could
    # then raise a NON-disconnect exception after the test returned (its
    # tmp_path JSONL / cache.db went away — the handler catches BrokenPipe and
    # ConnectionReset but not these), and the stdlib default `handle_error`
    # dumped the traceback into a LATER test's capsys window under serial
    # pytest. `stop()` now joins the handler, so the abandonment is gone; the
    # silencing stays, because a throwaway test server's teardown-window
    # handler errors are noise either way and production uses
    # `_QuietThreadingHTTPServer` for the same reason.
    srv.handle_error = lambda request, client_address: None
    srv._test_thread = start(srv)
    return srv, projects, jsonl


def _stored_records():
    """Session, uuid and kind of every record of the index, by place."""
    from _lib_transcript_reader import open_reader
    reader = open_reader("claude")
    with reader.unit():
        return [tuple(row) for row in reader.execute(
            "SELECT session_id, uuid, entry_type FROM conversation_messages "
            "ORDER BY source_path, byte_offset")]


def _get(port, path, *, host=None):
    """Plain GET helper. With ``host`` set, send it as the literal Host header
    (skip_host=True) so the privacy gate sees a non-loopback authority."""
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
    c.close()
    return status, body


def _open_sse(port, path, *, timeout=10.0):
    """Open an SSE stream over a raw socket and return the connected socket.

    The stream is a long-lived ``text/event-stream`` with no Content-Length,
    so the caller reads frames via ``read_event``.
    """
    s = _socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.settimeout(timeout)
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Connection: keep-alive\r\n\r\n"
    ).encode("utf-8")
    s.sendall(req)
    return s


def test_events_403_for_non_loopback_host(tmp_path, monkeypatch):
    """The events route is behind the same fail-closed privacy gate: a
    non-IP-literal Host header (DNS-rebinding shape) → 403."""
    ns = load_script()
    srv, _projects, _jsonl = _boot(ns, tmp_path, monkeypatch,
                                   bind="127.0.0.1", expose=False)
    try:
        port = srv.server_address[1]
        status, _ = _get(port, "/api/conversation/s1/events",
                         host="evil.example.com")
        assert status == 403
    finally:
        stop(srv, srv._test_thread)


def test_events_emits_tail_on_file_growth(tmp_path, monkeypatch):
    """Appending a new turn to the open session's JSONL pushes ``event: tail``,
    and the appended turn becomes queryable through the reader route."""
    ns = load_script()
    srv, _projects, jsonl = _boot(ns, tmp_path, monkeypatch,
                                  bind="127.0.0.1", expose=False)
    try:
        port = srv.server_address[1]
        s = _open_sse(port, "/api/conversation/s1/events")
        try:
            # Wait for the connect-ingest + cache-cursor `seen` baseline to be
            # ESTABLISHED before the append, so the growth is detected by the
            # steady-state poll loop (a write landing mid-connect-ingest would
            # be consumed by it and baselined away — that catch-up path is the
            # client's `open` pollTail, not the `tail` ping this test asserts).
            # #630 S2: `ready` fires before resolve() and ingest(), so it does
            # not mean a baseline exists. This frame does, which is why the
            # one-second guess it replaces is gone.
            read_event(s, marker="event: baselined")
            # Append a new assistant turn carrying a distinctive token.
            with open(jsonl, "a", encoding="utf-8") as fh:
                fh.write(_asst_line("a2", "m2", "r2", "answer AA", sid="s1"))
            frame = read_event(s, marker="event: tail")
            assert frame.startswith("event: tail")
            data_line = [ln for ln in frame.splitlines()
                         if ln.startswith("data: ")][0]
            assert json.loads(data_line[len("data: "):])["sessionId"] == "s1"
        finally:
            s.close()
        # The appended turn is now queryable (the targeted ingest applied it).
        status, body = _get(port, "/api/conversation/s1")
        assert status == 200, (status, body)
        items = json.loads(body)["items"]
        assert any("AA" in (it.get("text") or "") for it in items)
    finally:
        stop(srv, srv._test_thread)


def test_a_live_tail_goes_on_across_a_publication(tmp_path, monkeypatch):
    """An open conversation that stops, or repeats what it shows, because the
    index was filled anew meanwhile: the line after it arrives, and the reader
    asks for what follows its last item by an anchor of the index before."""
    import _cctally_transcript_lifecycle as lifecycle
    ns = load_script()
    srv, _projects, jsonl = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        _status, body = _get(port, "/api/conversation/s1")
        shown = json.loads(body)["items"]
        s = _open_sse(port, "/api/conversation/s1/events")
        try:
            read_event(s, marker="event: baselined")
            assert lifecycle.run_fill(
                "claude", reason="rebuild").outcome == "published"
            with open(jsonl, "a", encoding="utf-8") as fh:
                fh.write(_asst_line("a2", "m2", "r2", "answer AA"))
            read_event(s, marker="event: tail")
        finally:
            s.close()
        _status, body = _get(
            port, f"/api/conversation/s1?after={shown[-1]['anchor']['id']}")
        assert [item["text"] for item in json.loads(body)["items"]] == [
            "answer AA"]
        _status, body = _get(port, "/api/conversation/s1")
        assert [item["anchor"] for item in json.loads(body)["items"]][
            :len(shown)] == [item["anchor"] for item in shown]
    finally:
        stop(srv, srv._test_thread)


def test_a_line_written_while_a_live_tail_connects_arrives(
        tmp_path, monkeypatch):
    """The line comes after the connect ingest read the file and before the
    stream notes what it has seen, so no later growth points to it."""
    ns = load_script()
    srv, _projects, jsonl = _boot(ns, tmp_path, monkeypatch)
    conversation = sys.modules["_cctally_dashboard_conversation"]
    ingest = conversation.sync_transcripts_request

    def slow(*args, **kwargs):
        result = ingest(*args, **kwargs)
        if "late" not in jsonl.read_text():
            with open(jsonl, "a", encoding="utf-8") as fh:
                fh.write(_asst_line("a3", "m3", "r3", "late"))
        return result

    monkeypatch.setattr(conversation, "sync_transcripts_request", slow)
    with open(jsonl, "a", encoding="utf-8") as fh:
        fh.write(_asst_line("a2", "m2", "r2", "early"))
    try:
        port = srv.server_address[1]
        s = _open_sse(port, "/api/conversation/s1/events")
        try:
            read_event(s, marker="event: tail")
        finally:
            s.close()
        _status, body = _get(port, "/api/conversation/s1")
        assert [item["text"] for item in json.loads(body)["items"]] == [
            "answer A", "early", "late"]
    finally:
        stop(srv, srv._test_thread)


def test_background_completion_live_tail_updates_the_open_conversation_once(
        tmp_path, monkeypatch):
    """A real task-notification appended after the reader SSE is live is
    incrementally ingested once and immediately changes the same session from
    its pending placeholder to the recovered payload. This is the direct Task B
    product path: no restart and no full transcript rebuild."""
    ns = load_script()
    initial, notification, result, tool_use_id = _background_lines()
    srv, _projects, jsonl = _boot(
        ns, tmp_path, monkeypatch, bind="127.0.0.1", expose=False,
        initial_jsonl=initial,
    )
    try:
        port = srv.server_address[1]
        status, body = _get(port, "/api/conversation/s1")
        assert status == 200, (status, body)
        before = json.loads(body)
        pending = next(
            block
            for item in before["items"]
            for block in item.get("blocks", [])
            if block.get("tool_use_id") == tool_use_id
        )
        assert pending["background_status"] == "running"
        assert "background_completed_at" not in pending
        assert "still running after 120s" in pending["result"]["text"]

        before_records = _stored_records()

        s = _open_sse(port, "/api/conversation/s1/events")
        try:
            # #630 S2: `ready` fires before resolve() and ingest(), so it does
            # not mean a baseline exists. This frame does, which is why the
            # one-second guess it replaces is gone.
            read_event(s, marker="event: baselined")  # the server says the baseline exists
            with open(jsonl, "a", encoding="utf-8") as fh:
                fh.write(notification)
            frame = read_event(s, marker="event: tail")
            assert json.loads(next(
                line[len("data: "):]
                for line in frame.splitlines()
                if line.startswith("data: ")
            )) == {"sessionId": "s1"}
        finally:
            s.close()

        status, body = _get(port, "/api/conversation/s1")
        assert status == 200, (status, body)
        after = json.loads(body)
        recovered = next(
            block
            for item in after["items"]
            for block in item.get("blocks", [])
            if block.get("tool_use_id") == tool_use_id
        )
        assert recovered["background_status"] == "completed"
        assert recovered["background_completed_at"] == "2026-07-30T20:51:16.312Z"
        assert recovered["result"]["text"] == result
        assert all(
            not any(block.get("task_id") == "kravg1b9s"
                    for block in item.get("blocks", []))
            for item in after["items"]
        ), "the folded notification must not survive as a duplicate meta row"

        status, body = _get(
            port,
            f"/api/conversation/s1/payload?tool_use_id={tool_use_id}&which=result",
        )
        assert status == 200, (status, body)
        payload = json.loads(body)
        assert payload["text"] == result
        assert payload["full_length"] == len(result)

        assert _stored_records() == before_records + [("s1", "n_bg", "meta")]
    finally:
        stop(srv, srv._test_thread)


def test_events_passive_under_no_sync(tmp_path, monkeypatch):
    """Under ``--no-sync`` the stream is frozen: appending to the JSONL must NOT
    produce an ``event: tail`` (no ingest, no emit — keep-alive only)."""
    ns = load_script()
    srv, _projects, jsonl = _boot(ns, tmp_path, monkeypatch,
                                  bind="127.0.0.1", expose=False, no_sync=True)
    try:
        port = srv.server_address[1]
        s = _open_sse(port, "/api/conversation/s1/events")
        try:
            with open(jsonl, "a", encoding="utf-8") as fh:
                fh.write(_asst_line("a2", "m2", "r2", "answer AA", sid="s1"))
            read_no_event(s, marker="event: tail", window=3.0)
        finally:
            s.close()
    finally:
        stop(srv, srv._test_thread)


def test_events_emits_ready_when_active(tmp_path, monkeypatch):
    """#278 Theme B: an ACTIVE (non-passive) live-tail stream emits a one-time
    ``event: ready`` at the top of the loop so the client can distinguish real
    server liveness from a merely-open socket. Closing the peer must also reap
    that stream without waiting for the next 15-second keep-alive write."""
    ns = load_script()
    srv, _projects, _jsonl = _boot(ns, tmp_path, monkeypatch,
                                   bind="127.0.0.1", expose=False)
    conv = sys.modules["_cctally_dashboard_conversation"]
    monkeypatch.setattr(conv, "_LIVE_TAIL_KEEPALIVE", 60.0)
    monkeypatch.setattr(conv, "_LIVE_TAIL_POLL_INTERVAL", 0.05)
    try:
        port = srv.server_address[1]
        s = _open_sse(port, "/api/conversation/s1/events")
        try:
            frame = read_event(s, marker="event: ready")
            assert frame.startswith("event: ready")
        finally:
            s.close()
        deadline = time.monotonic() + 1.0
        while any(thread.is_alive() for thread in srv._threads):
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        assert not any(thread.is_alive() for thread in srv._threads), (
            "a closed live-tail peer retained its handler until the next "
            "keep-alive write")
    finally:
        # Keep cleanup bounded if the peer-close regression returns, so this
        # assertion cannot strand the worker until its 60-second keep-alive.
        monkeypatch.setattr(conv, "_LIVE_TAIL_KEEPALIVE", 0.05)
        stop(srv, srv._test_thread)
