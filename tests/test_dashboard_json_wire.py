"""Strict JSON wire-contract coverage for dashboard HTTP/SSE boundaries."""
import http.client
import ast
import json
import pathlib
import sys
import threading
import time

import pytest

from conftest import load_script

from tests._support_http import PRESENCE_BACKSTOP_SECONDS, shorten_sse_keepalive, start, stop


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    """Keep doctor/dashboard reads away from the developer's live data."""
    (tmp_path / ".local" / "share" / "cctally").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)


def _reject_nonfinite(token: str):
    raise ValueError(f"non-finite JSON token: {token}")


def _strict_loads(raw: str):
    return json.loads(raw, parse_constant=_reject_nonfinite)


def _get(ns, path: str):
    srv = ns["ThreadingHTTPServer"](
        ("127.0.0.1", 0), ns["DashboardHTTPHandler"]
    )
    thread = start(srv)
    try:
        conn = http.client.HTTPConnection(
            "127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS
        )
        conn.request("GET", path)
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        conn.close()
        return result
    finally:
        stop(srv, thread)


def test_api_doctor_absent_statusline_markers_emit_nullable_strict_json(
        doctor_claude_present):
    """Missing freshness markers must not leak bare ``Infinity`` to browsers."""
    ns = load_script()
    srv = ns["ThreadingHTTPServer"](
        ("127.0.0.1", 0), ns["DashboardHTTPHandler"]
    )
    thread = start(srv)
    try:
        conn = http.client.HTTPConnection(
            "127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS
        )
        conn.request("GET", "/api/doctor")
        response = conn.getresponse()
        raw = response.read().decode("utf-8")

        assert response.status == 200
        assert all(token not in raw for token in ("NaN", "Infinity", "-Infinity"))
        payload = _strict_loads(raw)
        data_category = next(
            category for category in payload["categories"]
            if category["id"] == "data"
        )
        pipeline = next(
            check for check in data_category["checks"]
            if check["id"] == "data.statusline_pipeline"
        )
        assert pipeline["summary"] == "no recent regular-pool timer observed"
        assert pipeline["details"]["transport_age_seconds"] is None
        assert pipeline["details"]["selected_age_seconds"] is None
        conn.close()
    finally:
        stop(srv, thread)


def test_api_data_recursively_normalizes_nonfinite_values(monkeypatch):
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](
        ns["_empty_dashboard_snapshot"]()
    )
    # #583 S3 §7: `/api/data` serves the most recently PUBLISHED state, so a
    # bare reference is not enough — seed the hub exactly as `cmd_dashboard`
    # does before the HTTP server binds.
    ns["DashboardHTTPHandler"].hub = ns["SSEHub"]()
    ns["DashboardHTTPHandler"].hub.publish(
        ns["DashboardHTTPHandler"].snapshot_ref.get()
    )
    monkeypatch.setattr(
        dash,
        "snapshot_to_envelope",
        lambda *_args, **_kwargs: {
            "finite": 4.5,
            "nested": [{"nan": float("nan")}, (float("inf"), -float("inf"))],
        },
    )

    status, headers, raw_bytes = _get(ns, "/api/data")
    raw = raw_bytes.decode("utf-8")

    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    payload = _strict_loads(raw)
    assert isinstance(payload.pop("transcriptsEnabled"), bool)
    assert payload == {
        "finite": 4.5,
        "nested": [{"nan": None}, [None, None]],
    }


def test_api_events_recursively_normalizes_nonfinite_values(monkeypatch):
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    hub = ns["SSEHub"]()
    snap = ns["_empty_dashboard_snapshot"]()
    ns["DashboardHTTPHandler"].hub = hub
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
    monkeypatch.setattr(
        dash,
        "snapshot_to_envelope",
        lambda *_args, **_kwargs: {
            "nested": {"positive": float("inf"), "negative": -float("inf")},
        },
    )
    shorten_sse_keepalive(ns, monkeypatch)
    srv = ns["ThreadingHTTPServer"](
        ("127.0.0.1", 0), ns["DashboardHTTPHandler"]
    )
    srv.handle_error = lambda request, client_address: None
    thread = start(srv)
    conn = response = None
    try:
        hub.publish(snap)
        conn = http.client.HTTPConnection(
            "127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS
        )
        conn.request("GET", "/api/events")
        response = conn.getresponse()
        frame = b""
        deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
        while b"\n\n" not in frame and time.monotonic() < deadline:
            frame += response.fp.read1(4096)
        data_line = next(
            line for line in frame.decode("utf-8").splitlines()
            if line.startswith("data: ")
        )
        payload = _strict_loads(data_line.removeprefix("data: "))
        assert isinstance(payload.pop("transcriptsEnabled"), bool)
        assert payload == {
            "nested": {"positive": None, "negative": None},
        }
    finally:
        # The response as well as the connection: `socket.makefile()` holds an
        # io-reference, so closing the connection alone leaves the descriptor
        # open and the SSE handler never learns its client has gone.
        stop(srv, thread, connections=[c for c in (conn, response) if c is not None])


def test_api_data_unsupported_objects_fail_with_clean_json_500(monkeypatch):
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](
        ns["_empty_dashboard_snapshot"]()
    )
    monkeypatch.setattr(
        dash,
        "snapshot_to_envelope",
        lambda *_args, **_kwargs: {"unsupported": object()},
    )

    status, _, raw = _get(ns, "/api/data")

    assert status == 500
    assert _strict_loads(raw.decode("utf-8")) == {"error": "internal error"}


def test_dashboard_modules_have_no_permissive_json_dumps_calls():
    """New HTTP/SSE emitters must use the shared strict wire chokepoint.

    The source-identity hashes are not outbound frames; they remain an
    explicitly equivalent audited boundary with ``allow_nan=False``.
    """
    root = pathlib.Path(__file__).resolve().parents[1]
    for path in sorted((root / "bin").glob("_cctally_dashboard*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported_dump_aliases = [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "json"
            for alias in node.names
            if alias.name in {"dump", "dumps"}
        ]
        assert imported_dump_aliases == [], path.name
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "json"
            and node.func.attr in {"dump", "dumps"}
        ]
        if path.name != "_cctally_dashboard_sources.py":
            assert calls == [], path.name
            continue
        assert calls, "the audited source-identity hashes unexpectedly disappeared"
        for call in calls:
            allow_nan = next(
                (kw.value for kw in call.keywords if kw.arg == "allow_nan"),
                None,
            )
            assert isinstance(allow_nan, ast.Constant) and allow_nan.value is False


# --- #583 S3 §6: Accept-Encoding negotiation --------------------------------


@pytest.mark.parametrize("header,expected", [
    (None, False),
    ("", False),
    ("gzip", True),
    ("gzip, deflate, br", True),
    ("GZIP", True),
    ("gzip;q=0", False),                 # an explicit refusal
    ("gzip;q=0.0", False),
    ("gzip;q=0.001", True),
    ("deflate, gzip;q=0.5", True),
    ("identity", False),
    ("*", True),
    ("*;q=0", False),
    ("notgzip", False),                  # a substring match would say True
    ("x-gzip", False),
    ("gzip;q=bogus", False),             # malformed -> identity, never raise
])
def test_accepts_gzip(header, expected):
    """A substring test for "gzip" compresses for a client that explicitly
    refused it with `gzip;q=0`, and for an unrelated token like `notgzip`. A
    malformed quality value must fall back to identity rather than raise,
    because this runs on the publish path and must never take a connection
    down."""
    ns = load_script()
    assert ns["_accepts_gzip"](header) is expected


# --- #862 §5.11: oversized results stream with identical bytes ---------------


def _oversized_envelope(*_args, **_kwargs):
    import hashlib
    return {
        "long": "é😀\"x\u0001" * 30000,
        "nan": float("nan"),
        # Incompressible enough that the gzip body also passes the spool's
        # memory bound.
        "rows": [{"i": i, "h": hashlib.sha256(str(i).encode()).hexdigest()}
                 for i in range(2000)],
    }


def _fetch_data(port, accept_encoding):
    conn = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    conn.putrequest("GET", "/api/data", skip_accept_encoding=True)
    conn.putheader("Host", f"127.0.0.1:{port}")
    conn.putheader("Accept-Encoding", accept_encoding)
    conn.endheaders()
    response = conn.getresponse()
    body = response.read()
    headers = {k.lower(): v for k, v in response.getheaders()
               if k.lower() not in ("date", "server")}
    conn.close()
    return response.status, headers, body


@pytest.mark.parametrize("accept_encoding", ["gzip", "identity"])
def test_oversized_api_data_streams_through_a_spool_with_identical_bytes(
        monkeypatch, accept_encoding):
    """#862 §5.11: a result over the delivery admission is never encoded or
    compressed whole; it streams in bounded segments into a spool (memory,
    then a temporary file in the data directory) and is sent with the same
    status, headers, Content-Length framing and decoded bytes as an admitted
    one. Detects: an oversized first publication allocating the encoded body
    and its gzip copy per request, or a streamed body differing from the
    admitted one."""
    import gzip
    import tempfile
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    # #862 §1 F1.1: the path follows the bound published with the snapshot.
    published_bound = [0]
    monkeypatch.setattr(dash, "_snapshot_wire_bound",
                        lambda *_a, **_k: published_bound[0])
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](
        ns["_empty_dashboard_snapshot"]())
    ns["DashboardHTTPHandler"].hub = ns["SSEHub"]()
    ns["DashboardHTTPHandler"].hub.publish(
        ns["DashboardHTTPHandler"].snapshot_ref.get())
    monkeypatch.setattr(dash, "snapshot_to_envelope", _oversized_envelope)
    srv = ns["ThreadingHTTPServer"](
        ("127.0.0.1", 0), ns["DashboardHTTPHandler"])
    thread = start(srv)
    spools = []
    real_spool = tempfile.SpooledTemporaryFile

    def recording_spool(*args, **kwargs):
        spool = real_spool(*args, **kwargs)
        spools.append((spool, kwargs.get("dir")))
        return spool

    try:
        port = srv.server_address[1]
        admitted = _fetch_data(port, accept_encoding)
        assert not spools
        published_bound[0] = dash._DELIVERY_ADMISSION_BYTES + 1
        ns["DashboardHTTPHandler"].hub.publish(
            ns["DashboardHTTPHandler"].snapshot_ref.get())
        monkeypatch.setattr(dash, "_DELIVERY_SPOOL_MEMORY_BYTES", 16384,
                            raising=False)
        monkeypatch.setattr(tempfile, "SpooledTemporaryFile", recording_spool)
        streamed = _fetch_data(port, accept_encoding)
    finally:
        stop(srv, thread)
    assert admitted[0] == streamed[0] == 200
    assert len(spools) == 1, "the oversized body was not spooled"
    spool, where = spools[0]
    assert spool._rolled, "non-vacuity: the spool went past its memory bound"
    assert str(where) == str(ns["APP_DIR"])
    assert spool.closed
    a_headers = dict(admitted[1], **{"content-length": None})
    s_headers = dict(streamed[1], **{"content-length": None})
    assert a_headers == s_headers
    assert int(streamed[1]["content-length"]) == len(streamed[2])
    decode = gzip.decompress if accept_encoding == "gzip" else bytes
    assert decode(streamed[2]) == decode(admitted[2])
    assert len(decode(admitted[2])) > 4096 * 8


class _SSEFrames:
    """One stream's frames in order, each up to and including its blank
    line, decoded through the connection's decompressor."""

    def __init__(self, response, decompressor):
        self._response, self._decompressor = response, decompressor
        self._text = b""

    def next(self):
        deadline = time.monotonic() + PRESENCE_BACKSTOP_SECONDS
        while b"\n\n" not in self._text:
            assert time.monotonic() < deadline, ("no SSE frame", self._text)
            chunk = self._response.fp.read1(65536)
            assert chunk, ("the stream closed", self._text)
            self._text += (chunk if self._decompressor is None
                           else self._decompressor.decompress(chunk))
        frame, self._text = self._text.split(b"\n\n", 1)
        return frame + b"\n\n"

    def update(self):
        """The next ``update`` frame; keep-alive comments are skipped."""
        while True:
            frame = self.next()
            if not frame.startswith(b":"):
                return frame


@pytest.mark.parametrize("accept_encoding", ["gzip", "identity"])
def test_oversized_sse_frame_streams_with_identical_bytes_and_is_not_retained(
        monkeypatch, accept_encoding):
    """#862 §5.11: an SSE frame over the delivery admission is fed to the
    connection's compressor in bounded segments (identity: written in
    segments), giving the same decoded frame as an admitted one, and is never
    retained in the frame cache. Detects: an oversized frame built whole per
    publication and cached against the 32 MiB budget."""
    import zlib
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    hub = ns["SSEHub"]()
    snap = ns["_empty_dashboard_snapshot"]()
    ns["DashboardHTTPHandler"].hub = hub
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
    monkeypatch.setattr(dash, "snapshot_to_envelope", _oversized_envelope)
    # A live tick's snapshot carries its envelope precompute and is shared
    # through the frame cache; the empty fixture snapshot is not.
    monkeypatch.setattr(dash, "_delivery_is_shareable", lambda _s: True)
    # #862 §1 F1.1: the path follows the bound published with the snapshot.
    published_bound = [0]
    monkeypatch.setattr(dash, "_snapshot_wire_bound",
                        lambda *_a, **_k: published_bound[0])
    shorten_sse_keepalive(ns, monkeypatch)
    srv = ns["ThreadingHTTPServer"](
        ("127.0.0.1", 0), ns["DashboardHTTPHandler"])
    srv.handle_error = lambda request, client_address: None
    thread = start(srv)
    held = []
    frames = []
    counts = []
    try:
        for oversized in (False, True):
            if oversized:
                # Published before the stream opens, so its seed carries the
                # oversized bound as well.
                published_bound[0] = dash._DELIVERY_ADMISSION_BYTES + 1
                hub.publish(snap)
            conn = http.client.HTTPConnection(
                "127.0.0.1", srv.server_address[1],
                timeout=PRESENCE_BACKSTOP_SECONDS)
            conn.putrequest("GET", "/api/events", skip_accept_encoding=True)
            conn.putheader("Accept-Encoding", accept_encoding)
            conn.endheaders()
            response = conn.getresponse()
            held += [conn, response]
            decompressor = (zlib.decompressobj(16 + zlib.MAX_WBITS)
                            if accept_encoding == "gzip" else None)
            stream = _SSEFrames(response, decompressor)
            if not oversized:
                # Nothing is published yet, so a keep-alive comes first: the
                # read below must skip it (#862 F3: a keep-alive ended the
                # read early when one beat the update).
                assert stream.next() == b": keep-alive\n\n"
            # Published once the stream is open (the second stream is also
            # seeded with the first publication; either is the same frame).
            hub.publish(snap)
            frames.append(stream.update())
            stats = hub.latest().cache_stats()
            counts.append((stats["entryCount"], stats["fallbackCount"]))
    finally:
        stop(srv, thread, connections=held)
    assert counts[0][0] >= 1, ("non-vacuity: the admitted frame is cached",
                               counts)
    assert counts[1][0] == counts[0][0], ("the oversized frame was retained",
                                          counts)
    assert counts[1][1] > counts[0][1], counts
    assert frames[0] == frames[1]
    assert frames[0].startswith(b"event: update\ndata: {")
    assert len(frames[0]) > 4096 * 8


# --- #862 §1 Amendment F1 (F1.1): one admission decision per published snapshot


#: A title at the titler's cap (120 characters plus the ellipsis), built from
#: the characters with the widest strict encodings: a four-byte code point, an
#: escaped quote and a control character escaped as `\u0001`.
_MAX_TITLE = ("😀\"\u0001é" * 30)[:120] + "…"

#: The title's occurrences on an open wire in `_titled_snapshot`: two legacy
#: `sessions.rows`, two source-scoped Claude rows, one merged Codex row and its
#: account-scoped twin.
_TITLE_OCCURRENCES = 6


def _titled_snapshot(ns, title=_MAX_TITLE, *,
                     session_ids=("claude-a", "claude-b"),
                     codex_session_ids=("codex-private",)):
    """A live-tick-shaped snapshot (envelope precompute and doctor payload, so
    its projection is a function of the snapshot) whose request-gated title
    occurs on every wire site it can occupy; each of ``codex_session_ids``
    is one merged Codex row and its account-scoped twin, each labelled."""
    import dataclasses
    import datetime as dt
    import types
    from _lib_dashboard_sources import (
        SOURCE_SCHEMA_VERSION, SourceDashboardBundle, SourceDashboardState,
        compose_all_state, dashboard_resource_key,
    )
    now = dt.datetime(2026, 4, 20, 12, 0, tzinfo=dt.timezone.utc)
    sessions = [
        types.SimpleNamespace(
            session_id=sid, started_at=now, duration_minutes=3.0,
            model_primary="model", project_label="project", project_key=None,
            cost_usd=1.0, cache_hit_pct=None, title=title)
        for sid in session_ids
    ]
    claude = SourceDashboardState(
        source="claude", availability="ok", freshness="fresh", warnings=(),
        data_version="claude-v1", last_success_at=now, capabilities={},
        data={"sessions": {"rows": tuple(
            {"key": dashboard_resource_key("session", "claude", sid),
             "source": "claude", "started_at": now, "nan": float("nan")}
            for sid in session_ids)}},
        account_scope={"real_account_count": 1},
    )
    codex_keys = tuple(f"session:{sid}" for sid in codex_session_ids)
    codex_rows = tuple({"key": key, "source": "codex"} for key in codex_keys)
    codex = SourceDashboardState(
        source="codex", availability="ok", freshness="fresh", warnings=(),
        data_version="codex-v1", last_success_at=now, capabilities={},
        data={
            "sessions": {"rows": codex_rows},
            "account_scopes": {"account-a": {"sessions": {
                "rows": codex_rows}}},
        },
        account_scope={"real_account_count": 1},
    )
    object.__setattr__(codex, "private_session_labels",
                       {key: title for key in codex_keys})
    snap = dataclasses.replace(
        ns["_empty_dashboard_snapshot"](),
        generated_at=now,
        sessions=sessions,
        envelope_precompute={
            "config": {},
            "update_state": None,
            "update_suppress": {"skipped_versions": [], "remind_after": None},
        },
        doctor_payload={
            "severity": "ok", "counts": {"ok": 1, "warn": 0, "fail": 0},
            "generated_at": "2026-04-20T12:00:00Z",
            "fingerprint": "sha1:" + "0" * 40, "rebuild_worker": None,
        },
    )
    snap.source_bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION, default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex,
                 "all": compose_all_state(claude, codex)},
    )
    return snap


def _gate_transcripts_on_header(ns, monkeypatch):
    """Each request states its own privacy variant (the gate itself is
    covered elsewhere); `X-Test-Visible: 1` opens it."""
    monkeypatch.setattr(
        ns["DashboardHTTPHandler"], "_transcripts_visible_to_request",
        lambda self: self.headers.get("X-Test-Visible") == "1")


def _reference_body(ns, snap, visible):
    """Today's admitted body for one delivery: the whole envelope, its
    request-local signal, the strict ensure_ascii=False encoder."""
    import datetime as dt
    dash = sys.modules["_cctally_dashboard"]
    handler = ns["DashboardHTTPHandler"]
    env = sys.modules["_cctally_dashboard_envelope"].snapshot_to_envelope(
        snap, now_utc=dt.datetime(2026, 4, 21, tzinfo=dt.timezone.utc),
        monotonic_now=0.0, oauth_usage_cfg=None,
        display_tz_pref_override=handler.display_tz_pref_override,
        runtime_bind=handler.cctally_host, transcripts_visible=visible)
    env["transcriptsEnabled"] = visible
    return dash.encode_dashboard_json_bytes(env, ensure_ascii=False)


def _get_api_data(port, *, visible, accept_encoding="gzip"):
    import gzip
    conn = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    conn.putrequest("GET", "/api/data", skip_accept_encoding=True)
    conn.putheader("Host", f"127.0.0.1:{port}")
    conn.putheader("Accept-Encoding", accept_encoding)
    conn.putheader("X-Test-Visible", "1" if visible else "0")
    conn.endheaders()
    response = conn.getresponse()
    body = response.read()
    status = response.status
    length = response.getheader("Content-Length")
    encoded = response.getheader("Content-Encoding") == "gzip"
    conn.close()
    assert status == 200, (status, body[:200])
    assert int(length) == len(body)
    return gzip.decompress(body) if encoded else body


def _open_events(port, *, visible, accept_encoding="gzip"):
    import zlib
    conn = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    conn.putrequest("GET", "/api/events", skip_accept_encoding=True)
    conn.putheader("Accept-Encoding", accept_encoding)
    conn.putheader("X-Test-Visible", "1" if visible else "0")
    conn.endheaders()
    response = conn.getresponse()
    decompressor = (zlib.decompressobj(16 + zlib.MAX_WBITS)
                    if response.getheader("Content-Encoding") == "gzip"
                    else None)
    return conn, response, _SSEFrames(response, decompressor)


def _serve_hub(ns, snap):
    hub = ns["SSEHub"]()
    ns["DashboardHTTPHandler"].hub = hub
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
    srv = ns["ThreadingHTTPServer"](
        ("127.0.0.1", 0), ns["DashboardHTTPHandler"])
    srv.handle_error = lambda request, client_address: None
    return hub, srv, start(srv)


def test_delivery_admission_sizes_each_published_snapshot_once(monkeypatch):
    """#862 §1 F1.1: the wire bound is computed once, when the snapshot is
    published, and every later delivery reads it: concurrent `/api/data`
    requests of both privacy variants (each with its own clock), SSE
    frame-cache misses for both variants and a reconnect add no sizing walk.
    Detects: a whole-envelope sizing walk per request or per frame-cache miss
    (the measured `/api/data` p95 regression), a lazy walk by the first
    delivery, or more than one walk at publication."""
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    walks = []
    for name in ("dashboard_json_exceeds", "dashboard_wire_bound"):
        real = getattr(dash, name, None)
        if real is None:
            continue

        def counting(*args, _real=real, _name=name, **kwargs):
            walks.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(dash, name, counting)
    _gate_transcripts_on_header(ns, monkeypatch)
    shorten_sse_keepalive(ns, monkeypatch)
    snap = _titled_snapshot(ns)
    hub, srv, thread = _serve_hub(ns, snap)
    held = []
    try:
        port = srv.server_address[1]
        hub.publish(snap)
        at_publication = len(walks)
        bodies = {}

        def fetch(index, visible):
            bodies[index] = _get_api_data(port, visible=visible)

        fetchers = [threading.Thread(target=fetch, args=(i, i % 2 == 0))
                    for i in range(4)]
        for fetcher in fetchers:
            fetcher.start()
        for fetcher in fetchers:
            fetcher.join(PRESENCE_BACKSTOP_SECONDS)
        # Two variants (two frame-cache misses), then a reconnect: its seed
        # is a fresh delivery over the same publication.
        for visible in (True, False, True):
            conn, response, frames = _open_events(port, visible=visible)
            held += [conn, response]
            assert frames.update().startswith(b"event: update\ndata: {")
    finally:
        stop(srv, thread, connections=held)
    assert len(bodies) == 4
    assert (at_publication, len(walks) - at_publication) == (1, 0), walks


@pytest.mark.parametrize("bound_case", ["at_limit", "one_above", "unknown"])
def test_delivery_path_is_selected_from_the_published_bound(
        monkeypatch, bound_case):
    """#862 §1 F1.1: a published bound at exactly the 32 MiB admission is
    delivered whole; one byte above it, or an unknown bound, streams on
    `/api/data` and on SSE without ever constructing the whole request-local
    envelope. Every privacy variant's body equals the reference encoder's
    (gzip decoded), with the maximum-length title repeated on the wire.
    Detects: admission decided by walking a constructed envelope, an
    oversized delivery materializing the whole envelope, or streaming every
    delivery."""
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    limit = dash._DELIVERY_ADMISSION_BYTES
    assert limit == 32 * 1024 * 1024
    bound = {"at_limit": limit, "one_above": limit + 1,
             "unknown": None}[bound_case]
    streamed = bound_case != "at_limit"
    monkeypatch.setattr(dash, "_snapshot_wire_bound",
                        lambda *_a, **_k: bound, raising=False)
    real_envelope = dash.snapshot_to_envelope

    def guarded(*args, **kwargs):
        if streamed and not kwargs.get("lazy_sources"):
            raise AssertionError(
                "the whole request-local envelope was constructed on the "
                "oversized path")
        return real_envelope(*args, **kwargs)

    monkeypatch.setattr(dash, "snapshot_to_envelope", guarded)
    spooled = []
    real_spool = dash._spool_dashboard_json

    def recording_spool(*args, **kwargs):
        spooled.append(1)
        return real_spool(*args, **kwargs)

    monkeypatch.setattr(dash, "_spool_dashboard_json", recording_spool)
    _gate_transcripts_on_header(ns, monkeypatch)
    shorten_sse_keepalive(ns, monkeypatch)
    snap = _titled_snapshot(ns)
    expected = {v: _reference_body(ns, snap, v) for v in (True, False)}
    title_wire = json.dumps(_MAX_TITLE, ensure_ascii=False).encode("utf-8")
    assert expected[True].count(title_wire) == _TITLE_OCCURRENCES, (
        "non-vacuity: every title site is open")
    hub, srv, thread = _serve_hub(ns, snap)
    held = []
    try:
        port = srv.server_address[1]
        streams = {}
        for visible in (True, False):
            conn, response, frames = _open_events(port, visible=visible)
            held += [conn, response]
            streams[visible] = frames
        hub.publish(snap)
        frames = {v: streams[v].update() for v in (True, False)}
        stats = hub.latest().cache_stats()
        bodies = {v: _get_api_data(port, visible=v) for v in (True, False)}
    finally:
        stop(srv, thread, connections=held)
    for visible in (True, False):
        assert bodies[visible] == expected[visible], visible
        assert frames[visible] == (
            b"event: update\ndata: " + expected[visible] + b"\n\n"), visible
    assert len(spooled) == (2 if streamed else 0), spooled
    assert (stats["entryCount"], stats["fallbackCount"]) == (
        (0, 2) if streamed else (2, 0)), stats


def test_published_bound_covers_every_title_occurrence(monkeypatch):
    """#862 §1 F1.1: the bound computed at publication is never below the
    wire of any privacy variant, with the maximum-length title counted at
    every occurrence it can have, and it is the value admission compares:
    a limit equal to it delivers whole, one byte less streams, each with the
    reference bytes. Detects: a bound that under-estimates (admitting an
    oversized envelope into memory) or one that misses a title site."""
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    import datetime as dt
    snap = _titled_snapshot(ns)
    bound = dash._snapshot_wire_bound(
        snap, now_utc=dt.datetime(2026, 4, 21, tzinfo=dt.timezone.utc),
        monotonic_now=0.0)
    closed = _reference_body(ns, snap, False)
    opened = _reference_body(ns, snap, True)
    title_wire = len(json.dumps(_MAX_TITLE, ensure_ascii=False).encode())
    assert len(opened) - len(closed) >= _TITLE_OCCURRENCES * title_wire
    assert bound >= len(opened), (bound, len(opened))
    spooled = []
    real_spool = dash._spool_dashboard_json

    def recording_spool(*args, **kwargs):
        spooled.append(1)
        return real_spool(*args, **kwargs)

    monkeypatch.setattr(dash, "_spool_dashboard_json", recording_spool)
    _gate_transcripts_on_header(ns, monkeypatch)
    for limit, expect_spooled in ((bound, 0), (bound - 1, 1)):
        monkeypatch.setattr(dash, "_DELIVERY_ADMISSION_BYTES", limit)
        spooled.clear()
        hub, srv, thread = _serve_hub(ns, snap)
        try:
            hub.publish(snap)
            body = _get_api_data(srv.server_address[1], visible=True)
        finally:
            stop(srv, thread)
        assert body == opened
        assert len(spooled) == expect_spooled, (limit, bound)


# --- #862 §1 F3.2 (Q2b): publication fragments and delivery slots ----------


#: A title longer than one escaped string piece and one 64 KiB segment, made
#: of the characters with the widest strict encodings.
_LONG_TITLE = "é😀\"\u0001\n" * 14000

_UTC = __import__("datetime").timezone.utc


def _clocked(ns, snap):
    """``snap`` with a current week whose ages and countdowns, freshness and
    sync age all follow the delivery's clocks, and non-finite values in the
    published panels."""
    import dataclasses
    import datetime as dt
    import types
    now = dt.datetime(2026, 4, 20, 12, 0, tzinfo=_UTC)
    cw = types.SimpleNamespace(
        week_start_at=now - dt.timedelta(days=2),
        week_end_at=now + dt.timedelta(days=5),
        used_pct=41.5, five_hour_pct=float("inf"),
        five_hour_resets_at=now + dt.timedelta(hours=2),
        spent_usd=float("nan"), dollars_per_percent=1.25,
        latest_snapshot_at=now - dt.timedelta(seconds=90),
        latest_weekly_reading_at=now - dt.timedelta(seconds=40),
        total_tokens=123, five_hour_block=None, account_decorated=False)
    return dataclasses.replace(snap, current_week=cw, last_sync_at=1000.0)


def _eager_body(ns, snap, *, visible, now_utc, monotonic_now):
    """The eager encoder's body for one delivery's inputs."""
    dash = sys.modules["_cctally_dashboard"]
    handler = ns["DashboardHTTPHandler"]
    env = sys.modules["_cctally_dashboard_envelope"].snapshot_to_envelope(
        snap, now_utc=now_utc, monotonic_now=monotonic_now,
        oauth_usage_cfg=dict(sys.modules["cctally"]._OAUTH_USAGE_DEFAULTS),
        display_tz_pref_override=handler.display_tz_pref_override,
        runtime_bind=handler.cctally_host, transcripts_visible=visible)
    env["transcriptsEnabled"] = visible
    return dash.encode_dashboard_json_bytes(env, ensure_ascii=False)


@pytest.mark.parametrize("bound_case", ["admitted", "unknown", "over"])
@pytest.mark.parametrize("accept_encoding", ["gzip", "identity"])
def test_deliveries_fill_the_publication_template_with_the_eager_bytes(
        monkeypatch, accept_encoding, bound_case):
    """#862 §1 F3.2 (Q2b): an admitted publication is encoded once, on the
    publishing thread, into fixed fragments and delivery slots, and no
    `/api/data` request or SSE frame builds or encodes the whole envelope
    again. Every delivery's body, identity or gzip-decoded, equals the eager
    encoder's for that delivery's own inputs: two request clocks on one
    publication, both privacy states, an SSE frame and a reconnect's fresh
    seed clock, non-finite values and a title longer than one escaped piece
    and one segment; an unknown bound and a bound over the admission stream
    the same bytes. Detects: the request thread's whole-envelope projection
    and `json.dumps` (M-R3A's 25-48 ms uninterrupted unit), or a template
    whose slots, commas or visibility sites differ from the eager wire."""
    import datetime as dt
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    env_mod = sys.modules["_cctally_dashboard_envelope"]
    _gate_transcripts_on_header(ns, monkeypatch)
    shorten_sse_keepalive(ns, monkeypatch)
    if bound_case == "unknown":
        monkeypatch.setattr(dash, "_snapshot_wire_bound",
                            lambda *_a, **_k: None)
    elif bound_case == "over":
        monkeypatch.setattr(dash, "_DELIVERY_ADMISSION_BYTES", 4096)
    snap = _clocked(ns, _titled_snapshot(ns, title=_LONG_TITLE))
    base = dt.datetime(2026, 4, 21, 9, 30, tzinfo=_UTC)
    publication = (base, 2000.0)
    seed = (base + dt.timedelta(seconds=7), 2007.0)
    requests = [(base + dt.timedelta(seconds=s), 2000.0 + s)
                for s in (3, 3, 5, 5)]
    # The clock each delivery reads: set before it starts.
    sse_clock, request_clock = [publication], [requests[0]]
    monkeypatch.setattr(dash, "_delivery_clock", lambda: sse_clock[0],
                        raising=False)
    monkeypatch.setattr(dash, "_now_utc", lambda: request_clock[0][0])
    monkeypatch.setattr(dash, "_monotonic", lambda: request_clock[0][1],
                        raising=False)
    calls = []
    for module, name in ((dash, "snapshot_to_envelope"),
                         (env_mod, "snapshot_to_envelope"),
                         (dash, "encode_dashboard_json_bytes")):
        real = getattr(module, name)

        def counting(*args, _real=real, _name=name, **kwargs):
            if not kwargs.get("delivery_slots"):
                calls.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(module, name, counting)
    hub, srv, thread = _serve_hub(ns, snap)
    held = []
    try:
        port = srv.server_address[1]
        streams = {}
        for visible in (True, False):
            conn, response, frames = _open_events(
                port, visible=visible, accept_encoding=accept_encoding)
            held += [conn, response]
            streams[visible] = frames
            assert frames.next() == b": keep-alive\n\n"
        hub.publish(snap)
        calls.clear()
        frames = {v: streams[v].update() for v in (True, False)}
        bodies = []
        for clock, visible in zip(requests, (True, False, True, False)):
            request_clock[0] = clock
            bodies.append((_get_api_data(port, visible=visible,
                                         accept_encoding=accept_encoding),
                           visible, clock))
        sse_clock[0] = seed
        conn, response, reconnect = _open_events(
            port, visible=True, accept_encoding=accept_encoding)
        held += [conn, response]
        reseeded = reconnect.update()
    finally:
        stop(srv, thread, connections=held)
    if bound_case == "admitted":
        assert calls == [], (
            "a delivery built or encoded the whole envelope", calls)
    for body, visible, (now_utc, mono) in bodies:
        assert body == _eager_body(ns, snap, visible=visible, now_utc=now_utc,
                                   monotonic_now=mono), (visible, now_utc)
    for visible in (True, False):
        assert frames[visible] == (
            b"event: update\ndata: "
            + _eager_body(ns, snap, visible=visible,
                          now_utc=publication[0],
                          monotonic_now=publication[1])
            + b"\n\n"), visible
    assert reseeded == (
        b"event: update\ndata: "
        + _eager_body(ns, snap, visible=True, now_utc=seed[0],
                      monotonic_now=seed[1]) + b"\n\n")
    opened = bodies[0][0]
    title_wire = json.dumps(_LONG_TITLE, ensure_ascii=False).encode("utf-8")
    assert opened.count(title_wire) == _TITLE_OCCURRENCES, (
        "non-vacuity: every title site is open")
    assert bodies[1][0].count(title_wire) == 0
    assert bodies[0][0] != bodies[2][0], "non-vacuity: the two clocks differ"
    assert b'"five_hour_pct": null' in opened, "non-vacuity: non-finite"


def _longest_gil_unit_ms(work, *, repeats=3):
    """The longest interval a 0.2 ms ticker thread waited for the
    interpreter while ``work`` ran, the minimum over ``repeats`` runs (a
    real long unit recurs in every run; scheduling noise does not), and the
    runs' durations. The
    switch interval is 0.5 ms, so pure Python yields well within the 5 ms
    unit and only an uninterrupted C call or collection shows. Automatic
    collection is off: a collection is not a delivery unit."""
    import gc
    worst = []
    took = []
    interval = sys.getswitchinterval()
    collecting = gc.isenabled()
    gc.disable()
    sys.setswitchinterval(0.0005)
    try:
        for _ in range(repeats):
            stop_event = threading.Event()
            gap = [0.0]
            started = threading.Event()

            def tick():
                last = time.perf_counter()
                started.set()
                while not stop_event.is_set():
                    time.sleep(0.0002)
                    now = time.perf_counter()
                    gap[0] = max(gap[0], now - last)
                    last = now

            ticker = threading.Thread(target=tick, daemon=True)
            ticker.start()
            started.wait(5)
            time.sleep(0.02)
            gap[0] = 0.0
            began = time.perf_counter()
            work()
            took.append(time.perf_counter() - began)
            stop_event.set()
            ticker.join(5)
            worst.append(gap[0] * 1000.0)
    finally:
        sys.setswitchinterval(interval)
        if collecting:
            gc.enable()
    return min(worst), worst, took


def _longest_checkless_cpu_ms(work, *, repeats=3):
    """The longest thread CPU time any delivery unit ran between two handoff
    checks (or between its entry or exit and its nearest check) while
    ``work`` ran, the minimum over ``repeats`` runs, with automatic
    collection off. A pure-Python loop yields the interpreter but not the
    handoff, so this, not the interpreter ticker, is how long an
    announcement waits for the unit; thread CPU time leaves out the host's
    scheduling, while a checkpoint-free loop recurs in every run (#862 R3-E
    R6). Returns ``(longest, every run's longest)``."""
    import contextlib
    import gc
    import _lib_dashboard_json as lib
    gate = lib.DELIVERY_GATE
    real_check = lib.delivery_checkpoint
    real_enter, real_exit, real_outside = gate.enter, gate.exit, gate.outside
    spans = threading.local()
    lock = threading.Lock()
    worst = [0.0]

    def depth():
        return getattr(gate._local, "depth", 0)

    def close_span():
        began = getattr(spans, "began", None)
        spans.began = None
        if began is not None:
            gap = time.thread_time() - began
            with lock:
                worst[0] = max(worst[0], gap)

    def open_span():
        spans.began = time.thread_time()

    def check():
        if depth():
            close_span()
            open_span()
        real_check()

    def enter():
        outermost = not depth()
        real_enter()
        if outermost:
            open_span()

    def exit_():
        if depth() == 1:
            close_span()
        real_exit()

    @contextlib.contextmanager
    def outside():
        inside = depth() > 0
        if inside:
            close_span()
        with real_outside():
            yield
        if inside:
            open_span()

    modules = [module for module in (
        sys.modules.get(name) for name in (
            "_lib_dashboard_json", "_cctally_dashboard_envelope",
            "_cctally_dashboard"))
        if getattr(module, "delivery_checkpoint", None) is real_check]
    runs = []
    collecting = gc.isenabled()
    gc.disable()
    try:
        for module in modules:
            module.delivery_checkpoint = check
        gate.enter, gate.exit, gate.outside = enter, exit_, outside
        for _ in range(repeats):
            worst[0] = 0.0
            work()
            runs.append(worst[0] * 1000.0)
    finally:
        for name in ("enter", "exit", "outside"):
            gate.__dict__.pop(name, None)
        for module in modules:
            module.delivery_checkpoint = real_check
        if collecting:
            gc.enable()
    return min(runs), runs


def _host_noise_ms(seconds):
    """The same ticker's longest wait while this thread only sleeps for
    ``seconds``: what the host's scheduling (other processes and test
    workers) adds without any long unit in this process."""
    noise, _runs, _took = _longest_gil_unit_ms(
        lambda: time.sleep(seconds))
    return noise


# The 5 ms budget is an absolute CPU time calibrated on, and measured by, the
# macOS runners that run the private suite. The public matrix's hosted 2-vCPU
# Linux runners took 6.4-11.5 ms for the same units at v1.125.0 (Actions run
# 47611935828 on omrikais/cctally, 2026-12-06): a slower CPU, not a missing
# handoff check, so the bound is not asserted there.
@pytest.mark.skipif(sys.platform != "darwin",
                    reason="the CPU budget is calibrated on the macOS runners")
@pytest.mark.parametrize("titles", ["claude", "codex"])
def test_request_and_publisher_units_stay_within_the_handoff_budget(
        monkeypatch, titles):
    """#862 §1 F3.2 (Q2a, Q2b): the longest uninterrupted delivery unit is
    5 ms. On an envelope of about 10 MB, an `/api/data` request (gzip and
    identity) and the publication that encodes its template must each leave
    the interpreter to another thread within that budget, plus the host's
    own scheduling delay measured by the same ticker over an idle interval
    of the same length (a loaded runner widens every gap; a long C call
    recurs in each run). The envelope's titles are 20,000 Claude session
    titles (``claude``) or 20,000 Codex session labels on the merged rows
    and their account-scoped twins (``codex``, #862 R3-E R6: 40,000 title
    overlays the overlay prefix and signature walks cover). Each unit must
    also reach a handoff check within 5 ms of its own CPU, the time an
    announcement waits for it (R6), over a fresh template and a memo hit.
    Detects: a whole `json.dumps`, `gzip.compress` input or body join on the
    request path (the uninterrupted call M-R3A measured at 25-70 ms), a
    publisher that hands a large subtree to one C call, or a Python loop
    (an overlay walk, the signature or the template's byte count) that runs
    longer than the budget without a handoff check."""
    ns = load_script()
    dash = sys.modules["_cctally_dashboard"]
    budget_ms = 5.0
    _gate_transcripts_on_header(ns, monkeypatch)
    many = tuple(f"{titles}-{i:05d}" for i in range(20000))
    snap = _clocked(ns, _titled_snapshot(
        ns, **({"session_ids": many} if titles == "claude"
               else {"codex_session_ids": many})))
    hub, srv, thread = _serve_hub(ns, snap)
    try:
        port = srv.server_address[1]
        publisher_ms, publisher_runs, publisher_took = _longest_gil_unit_ms(
            lambda: hub.publish(snap))
        sizes = []

        def requests():
            for encoding in ("gzip", "identity"):
                sizes.append(len(_get_api_data(
                    port, visible=True, accept_encoding=encoding)))

        request_ms, request_runs, request_took = _longest_gil_unit_ms(
            requests)
        request_cpu_ms, request_cpu_runs = _longest_checkless_cpu_ms(
            requests)
        memo = sys.modules["_lib_dashboard_json"]._FRAGMENT_MEMO

        def publications():
            # A fresh template, as every changed publication is, then one
            # that reuses its frozen trees' fragments (the memo's hit path).
            memo.clear()
            hub.publish(snap)
            hub.publish(snap)

        publisher_cpu_ms, publisher_cpu_runs = _longest_checkless_cpu_ms(
            publications)
    finally:
        stop(srv, thread)
    noise_ms = _host_noise_ms(min(max(request_took), 5.0))
    assert min(sizes) > 8 * 1024 * 1024, ("non-vacuity: a large body", sizes)
    assert request_ms <= budget_ms + noise_ms, (
        f"a request held the interpreter {request_ms:.1f} ms in one unit "
        f"(budget {budget_ms:.0f} ms + host noise {noise_ms:.1f} ms)",
        request_runs)
    assert publisher_ms <= budget_ms + noise_ms, (
        f"the publisher held the interpreter {publisher_ms:.1f} ms in one "
        f"unit (budget {budget_ms:.0f} ms + host noise {noise_ms:.1f} ms)",
        publisher_runs, publisher_took)
    # #862 R3-E R6: a pure-Python loop yields the interpreter but not the
    # handoff; an announcement drains only at the units' handoff checks.
    for who, cpu_ms, runs in (("request", request_cpu_ms, request_cpu_runs),
                              ("publisher", publisher_cpu_ms,
                               publisher_cpu_runs)):
        assert 0 < cpu_ms <= budget_ms, (
            f"a {who} unit ran {cpu_ms:.2f} ms of CPU without a handoff "
            f"check (budget {budget_ms:.0f} ms)", runs)
