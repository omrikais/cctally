"""Integration tests for the dashboard's doctor surface (Task 16):

  * SSE snapshot envelope carries a `doctor` aggregate block per tick
    (spec §5.5 — severity + counts + Z-suffix generated_at + sha1: fp).
  * `GET /api/doctor` returns the full kernel-serialized JSON report
    on demand (spec §5.6).
  * Runtime-bind override propagates from cmd_dashboard (`args.host`)
    into `doctor_gather_state` so `safety.dashboard_bind` reflects
    what the process is ACTUALLY bound to, not the config-only view
    the CLI sees (Codex H4).
  * The fingerprint is stable across ticks when the severity tree
    hasn't shifted — even though `generated_at` drifts each tick.

Mirrors the in-process pattern used by tests/test_dashboard_api_data.py
and tests/test_dashboard_api_block.py (boot a TCPServer thread, fire
http.client requests, parse JSON), rather than the slower subprocess
pattern. `redirect_paths` pins HOME so doctor_gather_state never
touches the developer's real ~/.local/share/cctally.
"""
import contextlib
import datetime as dt
import http.client
import json
import pathlib
import socket
import sys
import threading
import time

import pytest

from conftest import load_script, redirect_paths
from tests._doctor_maintenance_helpers import (
    CACHE_CHECK_IDS as _CACHE_CHECK_IDS,
    CACHE_DEPENDENT_ROW as _CACHE_DEPENDENT_ROW,
    MAINTENANCE_DEPENDENT_ROWS as _DEPENDENT_ROWS,
    MAINTENANCE_FILE_ROWS as _FILE_ROWS,
    STATS_AND_CACHE_CHECK_IDS as _STATS_AND_CACHE_CHECK_IDS,
    STATS_CHECK_IDS as _STATS_CHECK_IDS,
    STRANDED_CASES as _STRANDED_CASES,
    assert_stranded_report as _assert_stranded_report,
    held_exclusive as _held_exclusive,
    move_stats_into_completed_incident as _move_stats_into_completed_incident,
    pin_claude_present as _pin_claude_present,
    seed_real_store as _seed_real_store,
    seed_stranded_store as _seed_stranded_store,
    stats_only_results as _stats_only_results,
    store_files as _store_files,
)
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, shorten_sse_keepalive, start, stop


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _start_handler(ns, tmp_path, monkeypatch, *, runtime_bind="127.0.0.1"):
    """Boot a real DashboardHTTPHandler against a clean fixture HOME.

    Wires the class attrs `cmd_dashboard` would normally set, plus the
    new `cctally_host` attribute that `_handle_get_doctor` reads.
    """
    redirect_paths(ns, monkeypatch, tmp_path)
    # #630 S2: the /api/events handler blocks in `q.get(timeout=...)` and only
    # learns its client has gone on the keep-alive write after that timeout —
    # and on a socket the peer has closed the FIRST write still succeeds. At
    # the shipped period that is two full timeouts, which is the whole
    # presence backstop, so stop() could not reap the handler at all.
    shorten_sse_keepalive(ns, monkeypatch)
    # Allow `import _lib_doctor` to resolve from bin/ (matches what
    # cmd_dashboard's import path does in the real process).
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))

    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]

    snap = ns["_empty_dashboard_snapshot"]()
    HandlerCls.snapshot_ref = SnapshotRef(snap)
    HandlerCls.hub = SSEHub()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    HandlerCls.cctally_host = runtime_bind

    srv = ns["ThreadingHTTPServer"](("127.0.0.1", 0), HandlerCls)
    srv._test_thread = start(srv)
    return srv, snap


def _first_data_line(buf):
    """The first `data:` line inside a COMPLETE frame of `buf`, or `None`.

    Only complete frames are scanned. Splitting on the frame terminator and
    dropping the last part is what excludes a partial trailing frame, and it is
    also what skips a `:`-prefixed keep-alive comment frame without mistaking
    its terminator for the data frame's.
    """
    text = buf.decode("utf-8", errors="ignore")
    for frame in text.split("\n\n")[:-1]:
        for line in frame.splitlines():
            if line.startswith("data: "):
                return line[len("data: "):]
    return None


def _read_first_sse_data_frame(response, *, deadline_s=2.0):
    """Pull bytes off the SSE socket until a complete frame carrying a `data:`
    line arrives, then return that payload parsed.

    #630 S2 shortens `_SSE_KEEPALIVE_SECONDS` to 0.5 s in this file, which turns
    an interleaved `b": keep-alive\\n\\n"` comment frame from a theoretical
    possibility into a real one. That comment frame is a complete
    `\\n\\n`-terminated frame with no `data:` line, so stopping at the first
    `\\n\\n` raised "no data frame in SSE buffer" on a perfectly healthy stream.
    tests/test_dashboard_api_events.py carries the same guard for the same
    reason.
    """
    import time
    buf = b""
    deadline = time.monotonic() + deadline_s
    while True:
        line = _first_data_line(buf)
        if line is not None:
            return json.loads(line)
        if time.monotonic() >= deadline:
            break
        try:
            chunk = response.fp.read1(4096)
        except TimeoutError:
            break
        if not chunk:
            break
        buf += chunk
    line = _first_data_line(buf)
    if line is not None:
        return json.loads(line)
    raise AssertionError(
        f"no data frame in SSE buffer: "
        f"{buf.decode('utf-8', errors='ignore')!r}")


class _ScriptedSSEStream:
    """A stand-in response whose `fp.read1` hands back pre-baked SSE chunks."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.fp = self

    def read1(self, _size):
        return self._chunks.pop(0) if self._chunks else b""


def test_read_first_sse_data_frame_reads_past_an_interleaved_keep_alive():
    """A `: keep-alive` comment frame must not be mistaken for the data frame.

    #630 S2 shortens `_SSE_KEEPALIVE_SECONDS` to 0.5 s in this file so an
    abandoned `/api/events` handler notices its closed client inside `stop()`'s
    backstop. The handler writes `b": keep-alive\\n\\n"`, which is a complete
    `\\n\\n`-terminated frame carrying no `data:` line, so stopping at the first
    `\\n\\n` reports "no data frame in SSE buffer" for a healthy stream.
    tests/test_dashboard_api_events.py carries the same guard for the same
    reason.
    """
    stream = _ScriptedSSEStream([b": keep-alive\n\n", b'data: {"ok": true}\n\n'])
    assert _read_first_sse_data_frame(stream) == {"ok": True}


def _raw_get(port, path):
    """Return every byte written for one close-delimited HTTP request."""
    chunks = []
    sock = socket.create_connection(("127.0.0.1", port), timeout=PRESENCE_BACKSTOP_SECONDS)
    try:
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Connection: close\r\n\r\n".encode()
        )
        while True:
            block = sock.recv(65536)
            if not block:
                break
            chunks.append(block)
    except OSError:
        pass
    finally:
        sock.close()
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# GET /api/doctor
# ---------------------------------------------------------------------------

def test_api_doctor_get_returns_full_payload(tmp_path, monkeypatch):
    """`GET /api/doctor` returns the kernel-serialized JSON with the
    ten spec'd category ids and schema_version=1."""
    ns = load_script()
    srv, _snap = _start_handler(ns, tmp_path, monkeypatch)
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/doctor")
        r = c.getresponse()
        assert r.status == 200, r.status
        assert r.getheader("Content-Type", "").startswith("application/json")
        payload = json.loads(r.read())
    finally:
        stop(srv, srv._test_thread)

    assert payload["schema_version"] == 1
    cats = {c["id"] for c in payload["categories"]}
    assert cats == {
        "install", "hooks", "auth", "db", "journal", "data", "accounts",
        "accounting", "pricing", "quota", "safety", "telemetry", "performance",
    }
    assert set(payload["overall"]["counts"].keys()) == {"ok", "warn", "fail"}
    assert payload["overall"]["severity"] in {"ok", "warn", "fail"}
    assert payload["generated_at"].endswith("Z")


def test_api_doctor_no_csrf_required(tmp_path, monkeypatch):
    """GETs are read-only; loopback bind is the protection. `_handle_get_doctor`
    must NOT route through `_check_origin_csrf` (which would 403 a vanilla
    HTTP/1.1 client that doesn't send an Origin header)."""
    ns = load_script()
    srv, _ = _start_handler(ns, tmp_path, monkeypatch)
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        # No Origin header — same shape as `curl` from a terminal.
        c.request("GET", "/api/doctor")
        r = c.getresponse()
        assert r.status == 200, r.status
    finally:
        stop(srv, srv._test_thread)


def test_api_doctor_preparation_failure_returns_one_json_500(
        tmp_path, monkeypatch):
    """A failure before headers are sent still has a usable status channel."""
    ns = load_script()
    monkeypatch.setitem(
        ns, "doctor_gather_state",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("prepare boom")),
    )
    srv, _ = _start_handler(ns, tmp_path, monkeypatch)
    try:
        raw = _raw_get(srv.server_address[1], "/api/doctor")
    finally:
        stop(srv, srv._test_thread)

    assert raw.count(b"HTTP/1.") == 1, raw[:400]
    assert raw.split(b"\r\n", 1)[0].split()[1:2] == [b"500"], raw[:200]
    assert b'"error"' in raw


def test_api_doctor_committed_write_failure_never_appends_a_second_response(
        tmp_path, monkeypatch):
    """A partial doctor body cannot be followed by a second HTTP response."""
    ns = load_script()
    handler = ns["DashboardHTTPHandler"]
    real_doctor = handler._handle_get_doctor
    fired = []

    def fail_first_body_write(self):
        real_write = self.wfile.write

        def write(data):
            if data[:1] == b"{" and not fired:
                fired.append(bytes(data))
                raise BrokenPipeError("simulated peer gone mid-body")
            return real_write(data)

        self.wfile.write = write
        try:
            return real_doctor(self)
        finally:
            self.wfile.write = real_write

    monkeypatch.setattr(handler, "_handle_get_doctor", fail_first_body_write)
    srv, _ = _start_handler(ns, tmp_path, monkeypatch)
    try:
        raw = _raw_get(srv.server_address[1], "/api/doctor")
    finally:
        stop(srv, srv._test_thread)

    assert fired, "the injected doctor body failure never fired"
    assert raw.split(b"\r\n", 1)[0].split()[1:2] == [b"200"], raw[:200]
    assert raw.count(b"HTTP/1.") == 1, (
        "a second HTTP response followed the committed doctor response: %r"
        % (raw[:400],)
    )


def test_api_doctor_safety_dashboard_bind_runtime_override(tmp_path, monkeypatch):
    """Boot with `cctally_host = "0.0.0.0"` (LAN exposure) while
    `config.json` is absent (default = loopback). `safety.dashboard_bind`
    must WARN and surface `runtime_bind = "0.0.0.0"` in details."""
    ns = load_script()
    srv, _ = _start_handler(ns, tmp_path, monkeypatch, runtime_bind="0.0.0.0")
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/doctor")
        r = c.getresponse()
        payload = json.loads(r.read())
    finally:
        stop(srv, srv._test_thread)

    safety = next(c for c in payload["categories"] if c["id"] == "safety")
    bind_chk = next(c for c in safety["checks"] if c["id"] == "safety.dashboard_bind")
    assert bind_chk["severity"] == "warn"
    assert bind_chk["details"]["runtime_bind"] == "0.0.0.0"


def test_api_doctor_runtime_bind_loopback_stays_ok(tmp_path, monkeypatch):
    """Mirror of the WARN test: when `cctally_host` is loopback (the
    default), safety.dashboard_bind stays OK and reports the loopback
    runtime override."""
    ns = load_script()
    srv, _ = _start_handler(ns, tmp_path, monkeypatch, runtime_bind="127.0.0.1")
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/doctor")
        payload = json.loads(c.getresponse().read())
    finally:
        stop(srv, srv._test_thread)

    safety = next(c for c in payload["categories"] if c["id"] == "safety")
    bind_chk = next(c for c in safety["checks"] if c["id"] == "safety.dashboard_bind")
    assert bind_chk["severity"] == "ok"
    assert bind_chk["details"]["runtime_bind"] == "127.0.0.1"


# ---------------------------------------------------------------------------
# SSE envelope
# ---------------------------------------------------------------------------

def test_sse_envelope_includes_doctor_block(tmp_path, monkeypatch):
    """The SSE snapshot envelope grows a `doctor` aggregate block
    (severity + counts + generated_at + fingerprint) so the dashboard
    can render a status chip without a separate /api/doctor fetch."""
    ns = load_script()
    srv, snap = _start_handler(ns, tmp_path, monkeypatch)
    hub = ns["DashboardHTTPHandler"].hub
    c = r = None
    try:
        # Seed one snapshot BEFORE the SSE client subscribes so the
        # initial frame path emits immediately (no keep-alive wait).
        hub.publish(snap)

        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/events")
        r = c.getresponse()
        assert r.status == 200
        payload = _read_first_sse_data_frame(r)
    finally:
        stop(srv, srv._test_thread,
             connections=[x for x in (c, r) if x is not None])

    assert "doctor" in payload, "envelope missing `doctor` block"
    doc = payload["doctor"]
    assert {"severity", "counts", "generated_at", "fingerprint"} <= set(doc.keys())
    assert doc["severity"] in {"ok", "warn", "fail"}
    assert set(doc["counts"].keys()) == {"ok", "warn", "fail"}
    assert doc["generated_at"].endswith("Z")
    assert doc["fingerprint"].startswith("sha1:")
    # SHA1 hex digest is 40 chars after the prefix.
    assert len(doc["fingerprint"]) == len("sha1:") + 40


def test_sse_doctor_fingerprint_stable_across_age_drift(tmp_path, monkeypatch):
    """Identity slice (severity tree shape) is stable across two ticks
    on the same fixture HOME — even though `generated_at` advances.
    Re-publishing the same snapshot triggers a second SSE frame; both
    should carry the SAME fingerprint."""
    ns = load_script()
    srv, snap = _start_handler(ns, tmp_path, monkeypatch)
    hub = ns["DashboardHTTPHandler"].hub
    c = r = None
    try:
        hub.publish(snap)
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/events")
        r = c.getresponse()
        payload_a = _read_first_sse_data_frame(r)
        hub.publish(snap)
        payload_b = _read_first_sse_data_frame(r)
    finally:
        stop(srv, srv._test_thread,
             connections=[x for x in (c, r) if x is not None])

    fp_a = payload_a["doctor"]["fingerprint"]
    fp_b = payload_b["doctor"]["fingerprint"]
    assert fp_a == fp_b, (
        f"fingerprint drifted across ticks despite no state change: "
        f"{fp_a!r} → {fp_b!r}"
    )


def test_sse_envelope_doctor_block_serializes_as_json(tmp_path, monkeypatch):
    """Hard guard: the doctor block must json-serialize without raising
    so the SSE pipeline never crashes mid-stream on a bad value type
    (e.g., a datetime that slipped through the kernel's `_iso_z`)."""
    ns = load_script()
    srv, snap = _start_handler(ns, tmp_path, monkeypatch)
    hub = ns["DashboardHTTPHandler"].hub
    c = r = None
    try:
        hub.publish(snap)
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
        c.request("GET", "/api/events")
        r = c.getresponse()
        payload = _read_first_sse_data_frame(r)
    finally:
        stop(srv, srv._test_thread,
             connections=[x for x in (c, r) if x is not None])

    # If the frame parsed via json.loads above, the dict is by definition
    # JSON-serializable. Re-stringify to confirm round-trip stability.
    json.dumps(payload["doctor"])


# ---------------------------------------------------------------------------
# #1005: GET /api/doctor during stats maintenance
# ---------------------------------------------------------------------------

def _timed_doctor_get(port, bound_s):
    start = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=bound_s)
    try:
        conn.request("GET", "/api/doctor")
        response = conn.getresponse()
        body = response.read()
    except (TimeoutError, socket.timeout) as exc:
        raise AssertionError(
            f"/api/doctor gave no response within {bound_s}s "
            f"({time.monotonic() - start:.2f}s elapsed)") from exc
    finally:
        conn.close()
    elapsed = time.monotonic() - start
    assert response.status == 200, response.status
    payload = json.loads(body)
    return elapsed, {check["id"]: check for category in payload["categories"]
                     for check in category["checks"]}


def _assert_maintenance_freshness(check):
    assert check["severity"] == "warn", check
    assert check["summary"] == "unavailable (stats.db maintenance in progress)"
    assert check["remediation"] == "Retry after the stats.db maintenance finishes."
    assert check["details"]["freshness_unavailable_reason"] == "stats_maintenance"
    assert check["details"]["effective_freshness_at"] is None
    assert check["details"]["effective_freshness_age_s"] is None


def _stats_fails(checks):
    return [(i, checks[i]["summary"]) for i in _STATS_CHECK_IDS
            if checks[i]["severity"] == "fail"]


def test_api_doctor_reports_held_stats_maintenance_promptly(
        tmp_path, monkeypatch):
    """T1 (failure: the Doctor modal hangs ~40 s per open during stats
    maintenance, one full 5 s opener wait per guarded stats read). #1053
    test 2 (failure: the Doctor modal shows a FAIL and purge advice during
    a rebuild): the same rows as the CLI, through the real handler."""
    ns = load_script()
    srv, _snap = _start_handler(ns, tmp_path, monkeypatch)
    _pin_claude_present(monkeypatch, tmp_path)
    try:
        import _cctally_core
        _seed_real_store()
        _elapsed, checks = _timed_doctor_get(srv.server_address[1], 90.0)
        assert _stats_fails(checks) == []
        with _held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH):
            elapsed, checks = _timed_doctor_get(srv.server_address[1], 90.0)
        assert elapsed < 3.0, f"/api/doctor took {elapsed:.2f}s"
        assert _stats_fails(checks) == []
        stats_file = checks["db.stats.file"]
        assert (stats_file["severity"], stats_file["summary"],
                stats_file["remediation"]) == ("warn", *_FILE_ROWS["lock"])
        assert stats_file["details"]["maintenance_kind"] == "lock"
        assert stats_file["details"]["refusal"]["reason"] == "maintenance"
        for check_id in ("data.forked_buckets", "data.post_credit_milestones",
                         "db.migrations.applied", "journal.index_freshness"):
            check = checks[check_id]
            assert (check["severity"], check["summary"],
                    check["remediation"]) == (
                "warn", *_DEPENDENT_ROWS["lock"]), check
        assert checks["db.integrity"]["summary"].startswith(
            "not checked (fast gather"), checks["db.integrity"]
        _assert_maintenance_freshness(checks["data.latest_snapshot_age"])
        for check_id in _STATS_CHECK_IDS:
            remediation = (checks[check_id].get("remediation") or "").lower()
            assert not any(word in remediation for word in (
                "restore", "purge", "repair", "rebuild")), (
                check_id, remediation)
    finally:
        stop(srv, srv._test_thread)


@pytest.mark.parametrize("kind, store", _STRANDED_CASES)
def test_api_doctor_names_the_command_for_stranded_stats_evidence(
        tmp_path, monkeypatch, kind, store):
    """#1220 T1 through the handler (failures: the Doctor modal advises the
    user to purge recoverable history, or calls a missing stats.db a fresh
    install; the route cannot tell a dead owner and says to wait)."""
    ns = load_script()
    srv, _snap = _start_handler(ns, tmp_path, monkeypatch)
    _pin_claude_present(monkeypatch, tmp_path)
    try:
        _seed_stranded_store(kind, store)
        before = _store_files()
        _elapsed, checks = _timed_doctor_get(srv.server_address[1], 90.0)
        _assert_stranded_report(checks, kind, deep=False)
        assert _store_files() == before
    finally:
        stop(srv, srv._test_thread)


def test_api_doctor_keeps_a_corrupt_stats_store_a_failure(
        tmp_path, monkeypatch):
    """#1053 test 4 through the handler (failure: the Doctor modal
    downgrades a genuinely unreadable stats.db to a warning)."""
    ns = load_script()
    srv, _snap = _start_handler(ns, tmp_path, monkeypatch)
    _pin_claude_present(monkeypatch, tmp_path)
    try:
        import _cctally_core
        _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
        _cctally_core.APP_DIR.chmod(0o700)
        _cctally_core.STATS_LOCK_MAINTENANCE_PATH.touch()
        _cctally_core.DB_PATH.write_bytes(
            b"this is not a sqlite database at all")
        _elapsed, checks = _timed_doctor_get(srv.server_address[1], 90.0)
        stats_file = checks["db.stats.file"]
        assert (stats_file["severity"], stats_file["summary"],
                stats_file["remediation"]) == (
            "fail", "could not open: file is not a database",
            "Restore from backup, or `cctally setup --uninstall --purge` "
            "+ re-record")
        assert stats_file["details"]["refusal"]["reason"] == "corrupt"
        assert "maintenance" not in stats_file["details"]
    finally:
        stop(srv, srv._test_thread)


def test_api_doctor_reports_held_cache_maintenance_as_a_warning(
        tmp_path, monkeypatch):
    """#1053 §8 test 11 through the handler (failure: the Doctor modal shows
    `db.cache.file` FAIL with rebuild advice during an eager cache migration
    or cache repair, or a check whose cache.db read the hold skipped shows
    data Doctor never read). The hold adds no FAIL to the report. #1219 T6
    (failure: the wait for cache.db spends the time meant for stats.db): each
    stats.db read of the unheld report is made again, cold, and completes."""
    ns = load_script()
    srv, _snap = _start_handler(ns, tmp_path, monkeypatch)
    _pin_claude_present(monkeypatch, tmp_path)
    try:
        import _cctally_core
        import _cctally_store_access
        _seed_real_store()
        if not _cctally_core.CACHE_DB_PATH.exists():
            ns["open_cache_db"]().close()
        gathered = []
        real_gather = sys.modules["cctally"].doctor_gather_state

        def gather(**kwargs):
            gathered.append(real_gather(**kwargs))
            return gathered[-1]

        monkeypatch.setattr(
            sys.modules["cctally"], "doctor_gather_state", gather)
        _elapsed, checks = _timed_doctor_get(srv.server_address[1], 90.0)
        assert checks["db.cache.file"]["severity"] == "ok", (
            checks["db.cache.file"])
        baseline_fails = _fail_ids(checks)
        stats_only = _stats_only_results(checks)
        # Cold, as after a change of the file: the header is probed again.
        _cctally_store_access._HEADER_CACHE.clear()
        with _held_exclusive(_cctally_core.CACHE_LOCK_MAINTENANCE_PATH):
            elapsed, checks = _timed_doctor_get(srv.server_address[1], 90.0)
        assert elapsed < 3.0, f"/api/doctor took {elapsed:.2f}s"
        assert _fail_ids(checks) == baseline_fails
        cache_file = checks["db.cache.file"]
        assert (cache_file["severity"], cache_file["summary"],
                cache_file["remediation"]) == (
            "warn", "cache.db maintenance is in progress",
            "Wait for maintenance to finish, then re-run Doctor."), cache_file
        assert cache_file["details"]["maintenance"] is True
        assert cache_file["details"]["maintenance_kind"] == "lock"
        baseline, held = (state.stats_db_status["_reads"]
                          for state in gathered)
        assert set(baseline.values()) == {"ok"}, baseline
        assert held == baseline
        assert _stats_only_results(checks) == stats_only
        for check_id in _CACHE_CHECK_IDS + _STATS_AND_CACHE_CHECK_IDS:
            check = checks[check_id]
            assert (check["severity"], check["summary"],
                    check.get("remediation")) == (
                "warn", *_CACHE_DEPENDENT_ROW), check
            assert check["details"]["refused_store"] == "cache.db", check
            assert check["details"]["maintenance_kind"] == "lock", check
    finally:
        stop(srv, srv._test_thread)


def _fail_ids(checks):
    return sorted(i for i, c in checks.items() if c["severity"] == "fail")


@pytest.mark.parametrize("journal_lock", ["held", "absent"])
def test_api_doctor_reports_the_publication_window_promptly(
        tmp_path, monkeypatch, journal_lock):
    """T1b (failure: during a rebuild's physical publication — stats.db absent
    behind a live interrupted-rebuild family — the interrupted-rebuild probe
    blocks on `journal.lock`, or creates it, and the stats opens still pay
    their full waits)."""
    ns = load_script()
    srv, _snap = _start_handler(ns, tmp_path, monkeypatch)
    _pin_claude_present(monkeypatch, tmp_path)
    try:
        import _cctally_core
        _seed_real_store()
        _move_stats_into_completed_incident()
        journal_lock_path = _cctally_core.JOURNAL_LOCK_PATH
        if journal_lock == "held":
            journal_holder = _held_exclusive(journal_lock_path)
        else:
            journal_lock_path.unlink(missing_ok=True)
            journal_holder = contextlib.nullcontext()
        with _held_exclusive(_cctally_core.STATS_LOCK_MAINTENANCE_PATH), \
                journal_holder:
            elapsed, checks = _timed_doctor_get(srv.server_address[1], 20.0)
            assert elapsed < 3.0, f"/api/doctor took {elapsed:.2f}s"
            stats_file = checks["db.stats.file"]
            assert (stats_file["severity"], stats_file["summary"]) == (
                "warn", "stats.db rebuild is in progress"), stats_file
            _assert_maintenance_freshness(checks["data.latest_snapshot_age"])
            # #1053 test 7 (failure: a rebuild's publication window FAILs
            # the checks whose stats reads found the file absent).
            for check_id in ("data.forked_buckets",
                             "data.post_credit_milestones",
                             "db.migrations.applied", "accounts.registry"):
                check = checks[check_id]
                assert (check["severity"], check["summary"],
                        check["remediation"]) == (
                    "warn", *_DEPENDENT_ROWS["live_rebuild"]), check
                assert check["details"]["maintenance_kind"] == "live_rebuild"
            if journal_lock == "absent":
                assert not journal_lock_path.exists()
    finally:
        stop(srv, srv._test_thread)
