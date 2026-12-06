"""GET /api/debug/backend — loopback-only diagnostic endpoint (issue #276).

Structural (never golden) shape assertions + the two Codex-P1 gate cases:
a hostname Host (DNS-rebinding vector) 403s, and expose_transcripts=True does
NOT open this surface (it never consults expose and still requires a loopback
Host). The non-loopback-PEER 403 is covered exhaustively by the pure-gate
matrix in tests/test_transcript_access.py (peer 192.168.0.9 cases) — a real
socket from this test always has a loopback peer.
"""
import json
import socketserver
import sqlite3
import sys
import threading
from http.client import HTTPConnection

from _lib_dashboard_sources import (
    SOURCE_SCHEMA_VERSION,
    CapabilityRecord,
    SourceDashboardBundle,
    SourceDashboardState,
    compose_all_state,
)
from conftest import load_script, redirect_paths  # type: ignore
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, start, stop


def _boot(ns, tmp_path, monkeypatch, *, bind="127.0.0.1", expose=False):
    redirect_paths(ns, monkeypatch, tmp_path)
    H = ns["DashboardHTTPHandler"]
    H.snapshot_ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    H.hub = ns["SSEHub"]()
    H.sync_lock = threading.Lock()
    H.run_sync_now = staticmethod(lambda: None)
    H.static_dir = ns["STATIC_DIR"]
    H.cctally_host = bind
    H.cctally_expose_transcripts = expose
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
    srv._test_thread = start(srv)
    return srv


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
    c.close()
    return status, body


def _source_bundle(now):
    def state(source, *, cost):
        return SourceDashboardState(
            source=source,
            availability="ok",
            freshness="fresh",
            warnings=(),
            data_version=f"{source}-opaque-v1",
            last_success_at=now,
            capabilities={"sessions": CapabilityRecord("supported", "native")},
            data={
                "hero": {"cost_usd": cost, "total_tokens": 1},
                "projects": {"rows": ({"key": f"project:{source}"},)},
                "alerts": {"rows": ({"key": f"alert:{source}"},)},
            },
        )
    claude = state("claude", cost=1.0)
    codex = state("codex", cost=2.0)
    return SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex, "all": compose_all_state(claude, codex)},
    )


def test_debug_backend_shape_over_loopback(monkeypatch, tmp_path):
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    # #787 / #861: the diagnostic route never creates a store, so the
    # known-empty one is an owner's (test_diagnostic_routes_never_recover).
    ns["open_cache_db"]().close()
    try:
        port = srv.server_address[1]
        status, body = _get(port, "/api/debug/backend")
        assert status == 200
        payload = json.loads(body)
        assert payload["schemaVersion"] == 1
        assert set(payload) >= {
            "version", "dataset", "cache_state", "phases", "ingest_phases",
        }
        # tracing off in tests -> phases null + note
        assert payload["phases"] is None
        assert payload["ingest_phases"] is None
        assert payload["note"] == "tracing_disabled"
        assert isinstance(payload["dataset"], dict)
        assert isinstance(payload["cache_state"], dict)
        # dataset row counts are safe cache-table names against a known-empty DB
        assert payload["dataset"].get("session_entries") == 0
        # #862 I8d: request-thread CPU per routed handler, so a measurement
        # can attribute the request path's CPU to routes. The first request
        # is counted once it completes.
        status, body = _get(port, "/api/debug/backend")
        assert status == 200
        spent = json.loads(body)["requestCpu"]["_handle_get_debug_backend"]
        assert spent["requests"] >= 1
        assert isinstance(spent["cpuNs"], int) and spent["cpuNs"] > 0
    finally:
        stop(srv, srv._test_thread)


def test_debug_backend_walks_a_frontier_only_when_its_certificates_change(
    monkeypatch,
):
    """#862 I8d: every `/api/debug/backend` request walked each ingest
    frontier's retained certificates, ~14 ms apiece at full size, two thirds
    of the endpoint's CPU and ~35 % of a core under the harness's poll loop.
    An unchanged frontier must not be walked again; a changed one must be,
    or the reported retained bytes go stale."""
    import dataclasses

    ns = load_script()
    dashboard = ns["_load_sibling"]("_cctally_dashboard")

    @dataclasses.dataclass
    class State:
        marker_offset: int
        directory_identity: dict

    class Frontier:
        def __init__(self):
            self._states = {"claude": State(1, {"a": (1, 2)})}
            self._fallback_count = 0
            self.walks = 0

        def memory_stats(self):
            self.walks += 1
            return {"estimatedBytes": 100 + self.walks, "maxBytes": 1000,
                    "entryCount": len(self._states), "maxEntries": 2,
                    "fallbackCount": self._fallback_count}

    frontier = Frontier()
    monkeypatch.setattr(dashboard._conversation_sync_pass, "_frontier",
                        frontier, raising=False)

    def owner():
        return dashboard._debug_retained_memory(None)["owners"][
            "conversationIngestFrontier"]

    first = owner()
    assert owner() == first
    assert frontier.walks == 1
    # A commit rebinds a certificate's attribute.
    frontier._states["claude"].directory_identity = {"a": (1, 2), "b": (3, 4)}
    assert owner()["estimatedBytes"] == 102
    # A seed admits a provider; a refusal counts a fallback.
    frontier._states["codex"] = State(0, {})
    owner()
    frontier._fallback_count += 1
    assert owner()["fallbackCount"] == 1
    assert frontier.walks == 4
    owner()
    assert frontier.walks == 4


def test_debug_backend_survives_a_conversation_seed_during_its_frontier_walk(
        monkeypatch, tmp_path):
    """#862 I8f: `/api/debug/backend` walked the conversation frontier's live
    `_states` dict while the conversation thread admitted or popped a
    provider, so a full-size bothActive regime lost its dashboard to
    `RuntimeError: dictionary changed size during iteration` (I8e head4).
    The interleaving is forced deterministically: measuring one certificate
    attribute admits another provider, exactly what the conversation
    thread's seed does between two steps of the walk."""
    import dataclasses
    import _lib_ingest_frontier as frontiers

    ns = load_script()
    dashboard = ns["_load_sibling"]("_cctally_dashboard")
    frontier = frontiers.ConversationSyncFrontier(tmp_path)

    @dataclasses.dataclass
    class State:
        marker_offset: object

    class SeedsDuringWalk:
        def __sizeof__(self):
            frontier._states.setdefault("codex", State(0))
            return 64

    frontier._states["claude"] = State(SeedsDuringWalk())
    monkeypatch.setattr(dashboard._conversation_sync_pass, "_frontier",
                        frontier, raising=False)

    owner = dashboard._debug_retained_memory(None)["owners"][
        "conversationIngestFrontier"]
    assert owner["estimatedBytes"] > 0


def test_debug_backend_never_reuses_a_walk_that_raced_a_commit(monkeypatch):
    """#862 I8f: the reuse key is read before the walk and the walk reads the
    live certificates, so a commit landing mid-walk produced bytes for the
    NEW certificate stored under the OLD key. Should the certificate later
    hold the old objects again, the request returned the raced figure
    instead of measuring. The walk is kept only when the key still matches
    after it."""
    import dataclasses

    ns = load_script()
    dashboard = ns["_load_sibling"]("_cctally_dashboard")

    @dataclasses.dataclass
    class State:
        directory_identity: dict

    original = {"a": (1, 2)}
    committed = {"a": (1, 2), "b": (3, 4)}

    class Frontier:
        def __init__(self):
            self._states = {"claude": State(original)}
            self._fallback_count = 0
            self.walks = 0

        def memory_stats(self):
            self.walks += 1
            if self.walks == 1:
                # The conversation thread commits while this walk runs.
                self._states["claude"].directory_identity = committed
            figure = len(self._states["claude"].directory_identity)
            return {"estimatedBytes": figure, "maxBytes": 1000,
                    "entryCount": len(self._states), "maxEntries": 2,
                    "fallbackCount": self._fallback_count}

    frontier = Frontier()
    monkeypatch.setattr(dashboard._conversation_sync_pass, "_frontier",
                        frontier, raising=False)

    def owner():
        return dashboard._debug_retained_memory(None)["owners"][
            "conversationIngestFrontier"]

    owner()
    frontier._states["claude"].directory_identity = original
    assert owner()["estimatedBytes"] == 1


def test_debug_backend_counts_the_codex_page_cost_reuse_as_an_owner(
        monkeypatch):
    """#862 I8q (§5.11): the Codex browse page-cost reuse retains up to
    2,048 conversations / 4 MiB for the process lifetime, but no owner row
    reported it, so the 768 MiB owner bound summed every retained cache but
    this one and the harness could not see it (memory accounting)."""
    import collections

    ns = load_script()
    dashboard = ns["_load_sibling"]("_cctally_dashboard")
    q = ns["_load_sibling"]("_lib_codex_conversation_query")
    entries = collections.OrderedDict(
        (f"v1.k{i}", (0.5, frozenset())) for i in range(3))
    monkeypatch.setattr(q, "_PAGE_COST_ENTRIES", entries)
    monkeypatch.setattr(q, "_PAGE_COST_BYTES", 12_345)
    monkeypatch.setattr(q, "_PAGE_COST_EVICTIONS", 2)
    monkeypatch.setattr(q, "_PAGE_COST_FALLBACKS", 1)

    memory = dashboard._debug_retained_memory(None)
    assert memory["owners"]["codexPageCost"] == {
        "estimatedBytes": 12_345, "maxBytes": 4 * 1024 * 1024,
        "entryCount": 3, "maxEntries": 2048,
        "evictionCount": 2, "fallbackCount": 1,
    }


def test_debug_backend_reports_safe_source_counts_and_never_raw_open_errors(
    monkeypatch, tmp_path,
):
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    now = ns["dt"].datetime(2026, 7, 16, tzinfo=ns["dt"].timezone.utc)
    snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
    snap.source_bundle = _source_bundle(now)
    cache = ns["open_cache_db"]()
    try:
        cache.executemany(
            "INSERT INTO session_entries "
            "(source_path, line_offset, timestamp_utc, model) VALUES (?, ?, ?, ?)",
            [("/private/claude-a.jsonl", 1, "2026-07-16T00:00:00Z", "claude"),
             ("/private/claude-b.jsonl", 2, "2026-07-16T00:00:00Z", "claude")],
        )
        cache.execute(
            "INSERT INTO quota_window_snapshots "
            "(source, source_root_key, source_path, line_offset, captured_at_utc, "
            "observed_slot, logical_limit_key, window_minutes, used_percent, resets_at_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("codex", "private-root", "/private/quota.jsonl", 1,
             "2026-07-16T00:00:00Z", "slot", "logical-limit", 300, 10.0,
             "2026-07-16T05:00:00Z"),
        )
        cache.executemany(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model) "
            "VALUES (?, ?, ?, ?, ?)",
            [("/private/codex-a.jsonl", 1, "2026-07-16T00:00:00Z", "a", "gpt-5"),
             ("/private/codex-b.jsonl", 2, "2026-07-16T00:00:00Z", "b", "gpt-5"),
             ("/private/codex-c.jsonl", 3, "2026-07-16T00:00:00Z", "c", "gpt-5")],
        )
        cache.commit()
    finally:
        cache.close()
    stats = ns["open_db"]()
    stats.close()
    try:
        port = srv.server_address[1]
        status, body = _get(port, "/api/debug/backend")
        assert status == 200
        payload = json.loads(body)
        assert payload["sources"]["claude"]["tables"]["session_entries"] == 2
        assert payload["sources"]["codex"]["tables"]["codex_session_entries"] == 3
        assert payload["sources"]["codex"]["tables"]["quota_window_snapshots"] == 1
        assert payload["sources"]["codex"]["tables"]["quota_window_blocks"] == 0
        assert payload["sources"]["codex"]["tables"]["quota_percent_milestones"] == 0
        assert payload["sources"]["codex"]["tables"]["quota_threshold_events"] == 0
        assert payload["sources"]["codex"]["resources"] == {"projects": 1, "alerts": 1}
        assert payload["sources"]["codex"]["data_version"] == "codex-opaque-v1"
        encoded = json.dumps(payload)
        assert "/private/" not in encoded
        assert "logical-limit" not in encoded

        import _lib_snapshot_cache as snapshot_cache

        def commit_to_cache(key):
            # #862 I8d: the endpoint reuses its store reads while the stores
            # are unchanged, so each injected failure below follows a commit.
            writer = sqlite3.connect(str(ns["CACHE_DB_PATH"]))
            writer.execute("INSERT INTO cache_meta (key, value) VALUES (?, '1')",
                           (key,))
            writer.commit()
            writer.close()

        def signature_failure(*_args, **_kwargs):
            raise sqlite3.Error("/private/root source-fingerprint logical-limit")

        monkeypatch.setattr(snapshot_cache, "compute_signature", signature_failure)
        commit_to_cache("debug_test_signature")
        status, body = _get(port, "/api/debug/backend")
        assert status == 200
        assert json.loads(body)["cache_state"]["signature"] == {"status": "unavailable"}
        assert "private/root" not in body.decode("utf-8")

        def source_open_failure(**_kwargs):
            raise RuntimeError("/private/root source-fingerprint logical-limit native-conversation-id")

        # #787 / #861: the route's cache read is the counted diagnostic
        # session, no longer the owner opener.
        monkeypatch.setattr(sys.modules["_cctally_dashboard"],
                            "open_cache_query_counted", source_open_failure)
        commit_to_cache("debug_test_open")
        status, body = _get(port, "/api/debug/backend")
        assert status == 200
        failure = json.loads(body)
        assert failure["cache_state"] == {"status": "unavailable"}
        assert "private/root" not in json.dumps(failure)
    finally:
        stop(srv, srv._test_thread)


def test_debug_backend_403_on_hostname_host(monkeypatch, tmp_path):
    # A hostname Host from a loopback peer is a DNS-rebinding vector -> 403.
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, _ = _get(port, "/api/debug/backend", host="evil.example.com")
        assert status == 403
    finally:
        stop(srv, srv._test_thread)


def test_debug_backend_403_even_with_expose_transcripts(monkeypatch, tmp_path):
    # expose_transcripts=True + an IP-literal LAN Host (which the TRANSCRIPT
    # gate WOULD allow under expose) must STILL 403 here: this surface never
    # consults expose and requires a loopback Host as defense-in-depth.
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch, bind="0.0.0.0", expose=True)
    try:
        port = srv.server_address[1]
        status, _ = _get(
            port, "/api/debug/backend", host="192.168.0.9:%d" % port
        )
        assert status == 403
    finally:
        stop(srv, srv._test_thread)


# ── #583 S1 §3.1/§3.2: the tick record and the runtime trace arm ────────────


def _post(port, path, body, *, host=None, origin=None, token=None,
          raw_body=None):
    """POST with full control over Host, Origin and the bearer."""
    c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    payload = raw_body if raw_body is not None else json.dumps(body).encode()
    c.putrequest("POST", path, skip_host=True)
    c.putheader("Host", host or f"127.0.0.1:{port}")
    if origin is not None:
        c.putheader("Origin", origin)
    if token is not None:
        c.putheader("Authorization", f"Bearer {token}")
    c.putheader("Content-Type", "application/json")
    c.putheader("Content-Length", str(len(payload)))
    c.endheaders()
    c.send(payload)
    r = c.getresponse()
    status, raw = r.status, r.read()
    c.close()
    return status, raw


def test_debug_backend_reports_the_tick_record_with_tracing_off(
    monkeypatch, tmp_path,
):
    """`phases: null` must stop being the whole answer (spec §3.1)."""
    import _lib_tick_stats as ts
    ns = load_script()
    ts.reset_for_tests()
    t = ts.begin_tick()
    t.set_dispatch("full")
    t.set_codex_regime("active")
    t.mark_ingest(5_000_000)
    t.mark_build(7_000_000)
    t.finish(published_ns=11, published_at="2026-08-15T00:00:00+00:00")
    ts.note_cache_open_failure("weekly")

    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        status, body = _get(srv.server_address[1], "/api/debug/backend")
        assert status == 200
        payload = json.loads(body)
        assert payload["phases"] is None, "precondition: tracing is off here"

        tick = payload["tick"]
        assert tick["dispatch_counts"] == {"idle": 0, "full": 1, "degraded": 0}
        assert tick["cache_open_failures"] == {"daily": 0, "weekly": 1,
                                               "monthly": 0}
        assert tick["tick_seq"] == 1
        assert len(tick["records"]) == 1
        record = tick["records"][0]
        assert set(record) == {
            "seq", "started_ns", "ended_ns", "duration_ns", "ingest_ran",
            "ingest_ns", "builder_ns", "dispatch", "codex_regime",
            "publication", "cold", "published_ns", "published_at", "period_ns",
            "cache_pin_ns", "cut_handle_ns", "cut_handle_wal_peak_bytes",
            "cut_handle_catchup_bytes", "cpu_ns",
            "process_write_bytes", "write_status", "write_overlap",
            # #862 §1 F1.4: catch-up CPU charged to this record's period.
            "catch_up_cpu_ns",
        }, f"the wire names drifted from spec §1.1: {sorted(record)}"
        assert record["dispatch"] == "full"
        assert record["codex_regime"] == "active"
        assert record["ingest_ns"] == 5_000_000
        assert record["builder_ns"] == 7_000_000
        assert record["period_ns"] is None

        tracing = payload["tracing"]
        assert tracing == {"requested": False, "applied": False,
                           "applies_at": "none"}
        # §3.1 wanted the stored tree's instant surfaced so a GET after
        # `--trace off` cannot present an old tree as current. It was already
        # there: `generated_at` IS that instant, read from the same slot the
        # tree comes from. A separate `phases_generated_at` key was added and
        # measured byte-identical to it, so it was removed rather than kept.
        assert "generated_at" in payload
        assert "phases_generated_at" not in payload, (
            "the duplicate key is back")
        assert payload["schemaVersion"] == 1, "both keys are additive"
    finally:
        ts.reset_for_tests()
        stop(srv, srv._test_thread)


def test_debug_backend_retains_ingest_tree_without_leaking_metadata(
    monkeypatch, tmp_path,
):
    import _lib_perf as perf

    ns = load_script()
    perf.set_enabled(True)
    try:
        perf.reset_thread()
        with perf.phase("ingest"):
            with perf.phase("frontier") as phase:
                phase.set_count(12)
                phase.set_meta(result="caught_up")
        perf.stash_last_ingest(
            perf.current_root(), generated_at="2026-08-30T00:00:00+00:00",
        )
        srv = _boot(ns, tmp_path, monkeypatch)
        try:
            status, body = _get(srv.server_address[1], "/api/debug/backend")
            assert status == 200
            payload = json.loads(body)
            assert payload["ingest_phases"]["name"] == "ingest"
            encoded = json.dumps(payload["ingest_phases"])
            assert "/" not in encoded
            assert "caught_up" in encoded
            assert "2026-08-30" not in encoded
        finally:
            stop(srv, srv._test_thread)
    finally:
        perf.set_enabled(False)
        perf.reset_thread()


def test_the_tick_record_leaks_no_path_and_no_prose(monkeypatch, tmp_path):
    """Preserve 18: timings, counts and enum names only."""
    import _lib_tick_stats as ts
    ns = load_script()
    ts.reset_for_tests()
    t = ts.begin_tick()
    t.set_dispatch("idle")
    t.finish(published_ns=1, published_at="2026-08-15T00:00:00+00:00")
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        status, body = _get(srv.server_address[1], "/api/debug/backend")
        assert status == 200
        encoded = json.dumps(json.loads(body)["tick"])
        assert "/" not in encoded.replace("\\/", ""), (
            f"a path-shaped value reached the tick block: {encoded}")
        for value in json.loads(body)["tick"]["records"][0].values():
            assert isinstance(value, (int, bool, str, type(None)))
    finally:
        ts.reset_for_tests()
        stop(srv, srv._test_thread)


def test_debug_backend_publishes_conversation_passes_via_the_real_recorder(
    monkeypatch, tmp_path,
):
    """#583 S4. Populated through `record_conversation_pass`, not a hand-built
    snapshot, so the endpoint and the recorder are proven connected."""
    import _lib_tick_stats as ts
    ns = load_script()
    ts.reset_for_tests()
    ts.record_conversation_pass(
        seq=1, started_ns=0, ended_ns=2_000_000_000,
        duration_ns=2_000_000_000, cpu_ns=1_500_000_000, status="ok",
    )
    ts.record_conversation_pass(
        seq=2, started_ns=4_000_000_000, ended_ns=5_000_000_000,
        duration_ns=1_000_000_000, cpu_ns=500_000_000,
        status="store_unavailable",
        claude_mode="targeted", codex_mode="caught_up",
        claude_files=1, codex_files=0,
    )
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        status, body = _get(srv.server_address[1], "/api/debug/backend")
        assert status == 200
        payload = json.loads(body)
        rows = payload["tick"]["conversation_sync"]
        assert len(rows) == 2
        assert rows[0]["cpu_ns"] == 1_500_000_000
        # Forward interval: the second pass's start finalizes the FIRST
        # record's period, and the newest record has no successor yet.
        assert rows[0]["period_ns"] == 4_000_000_000
        assert rows[1]["period_ns"] is None
        assert rows[1]["status"] == "store_unavailable"
        for row in rows:
            assert set(row) == {
                "seq", "started_ns", "ended_ns", "duration_ns",
                "cpu_ns", "period_ns", "status", "claude_mode", "codex_mode",
                "claude_files", "codex_files",
                "process_write_bytes", "write_status", "write_overlap",
            }, "no field may carry free text"
            for value in row.values():
                assert isinstance(value, (int, str, type(None)))
        # Preserve 18, for the second ring too.
        encoded = json.dumps(payload["tick"])
        assert "/" not in encoded.replace("\\/", "")
    finally:
        ts.reset_for_tests()
        stop(srv, srv._test_thread)


def test_debug_backend_encodes_each_tick_ring_once_per_ring_state(
    monkeypatch, tmp_path,
):
    """#862 I8g: the soak harness polls this endpoint about fifteen times a
    second, and every request re-encoded the tick rings (up to the frozen
    73,728-byte state), the largest part of the 5.6 ms of request CPU each
    poll costs against the CPU gate. A ring is encoded once per ring state;
    the response stays the plain encoding of the same values, and a new
    record reaches the very next response (a stale diagnostic)."""
    import _lib_tick_stats as ts
    from _lib_dashboard_json import encode_dashboard_json_bytes
    ns = load_script()
    ts.reset_for_tests()
    encoded = []
    for cls in (ts.TickRecord, ts.ConversationSyncRecord):
        real = cls.as_wire
        monkeypatch.setattr(
            cls, "as_wire",
            lambda self, real=real: encoded.append(type(self)) or real(self))

    def tick(seq):
        t = ts.begin_tick()
        t.set_dispatch("full")
        t.mark_build(7_000_000 + seq)
        t.finish(published_ns=seq, published_at="2026-08-15T00:00:00+00:00")

    tick(1)
    ts.record_conversation_pass(
        seq=1, started_ns=0, ended_ns=2_000_000_000,
        duration_ns=2_000_000_000, cpu_ns=1_500_000_000, status="ok")
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        bodies = []
        for _ in range(2):
            status, body = _get(port, "/api/debug/backend")
            assert status == 200
            bodies.append(body)
        assert len(encoded) == 2, "an unchanged ring was encoded again"
        for body in bodies:
            payload = json.loads(body)
            assert encode_dashboard_json_bytes(payload) == body
            assert len(payload["tick"]["records"]) == 1
            assert len(payload["tick"]["conversation_sync"]) == 1
        tick(2)
        status, body = _get(port, "/api/debug/backend")
        payload = json.loads(body)
        assert encode_dashboard_json_bytes(payload) == body
        state = ts.snapshot()
        assert payload["tick"]["records"] == [
            r.as_wire() for r in state.records]
        assert payload["tick"]["conversation_sync"] == [
            r.as_wire() for r in state.conversation_records]
    finally:
        ts.reset_for_tests()
        stop(srv, srv._test_thread)


def test_an_empty_conversation_ring_publishes_an_empty_list_not_a_missing_key(
    monkeypatch, tmp_path,
):
    """`--no-sync` never starts the thread, so an empty ring is a reachable
    steady state the reader must be able to distinguish from an old server."""
    import _lib_tick_stats as ts
    ns = load_script()
    ts.reset_for_tests()
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        status, body = _get(srv.server_address[1], "/api/debug/backend")
        assert status == 200
        assert json.loads(body)["tick"]["conversation_sync"] == []
    finally:
        ts.reset_for_tests()
        stop(srv, srv._test_thread)


def test_trace_post_records_the_request_without_applying_it(
    monkeypatch, tmp_path,
):
    import _lib_perf as perf
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    port = srv.server_address[1]
    try:
        perf.set_enabled(False)
        status, body = _post(port, "/api/debug/backend/trace", {"enabled": True},
                             origin=f"http://127.0.0.1:{port}")
        assert status == 200, body
        assert json.loads(body) == {
            "requested": True, "applied": False,
            "applies_at": "next_authoritative_build",
        }
        assert perf.enabled() is False, (
            "the POST applied the flip itself instead of deferring it")
        assert perf.apply_pending() is True
        assert perf.enabled() is True
    finally:
        perf.request_enabled(False)
        perf.apply_pending()
        perf.set_enabled(False)
        stop(srv, srv._test_thread)


def test_trace_post_rejects_every_other_body_shape(monkeypatch, tmp_path):
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    port = srv.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    try:
        for raw in (b"", b"{", b"[]", b'{"enabled": "yes"}',
                    b'{"enabled": 1}', b"{}", b'{"enabled": true, "x": 1}'):
            status, body = _post(port, "/api/debug/backend/trace", None,
                                 origin=origin, raw_body=raw)
            assert status == 400, f"{raw!r} was accepted: {status} {body!r}"
    finally:
        stop(srv, srv._test_thread)


def test_trace_post_403s_without_an_origin(monkeypatch, tmp_path):
    """The behaviour the CLI in Task 16 must work with (spec §3.2)."""
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    port = srv.server_address[1]
    try:
        status, _ = _post(port, "/api/debug/backend/trace", {"enabled": True})
        assert status == 403
        status, _ = _post(port, "/api/debug/backend/trace", {"enabled": True},
                          origin="http://evil.example.com")
        assert status == 403
    finally:
        stop(srv, srv._test_thread)


def test_trace_post_403s_on_a_hostname_host(monkeypatch, tmp_path):
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    port = srv.server_address[1]
    try:
        status, _ = _post(port, "/api/debug/backend/trace", {"enabled": True},
                          host=f"evil.example.com:{port}",
                          origin=f"http://evil.example.com:{port}")
        assert status == 403
    finally:
        stop(srv, srv._test_thread)


def test_trace_post_401s_when_the_bearer_is_required_and_absent(
    monkeypatch, tmp_path,
):
    """Auth runs FIRST, before the loopback and CSRF layers (spec §3.2)."""
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    port = srv.server_address[1]
    handler = ns["DashboardHTTPHandler"]
    handler.cctally_api_token = "s3cret"
    try:
        status, _ = _post(port, "/api/debug/backend/trace", {"enabled": True},
                          origin=f"http://127.0.0.1:{port}")
        assert status == 401
        status, _ = _post(port, "/api/debug/backend/trace", {"enabled": True},
                          origin=f"http://127.0.0.1:{port}", token="wrong")
        assert status == 401
        # A bad Host with a good bearer still fails the loopback layer, which
        # proves auth is not the only gate.
        status, _ = _post(port, "/api/debug/backend/trace", {"enabled": True},
                          host=f"evil.example.com:{port}",
                          origin=f"http://evil.example.com:{port}",
                          token="s3cret")
        assert status == 403
        status, body = _post(port, "/api/debug/backend/trace",
                             {"enabled": False},
                             origin=f"http://127.0.0.1:{port}", token="s3cret")
        assert status == 200, body
    finally:
        handler.cctally_api_token = None
        stop(srv, srv._test_thread)


_PROJECT_WORK_KEYS = {
    "closedWeekComputes", "fullWindowProjectWalks", "currentWeekColdFolds",
    "weekrefCostComputes", "rangeFullRefolds", "codexLoadAll",
    "codexLoadPaths", "codexLoadPathsPaths",
}


def test_debug_backend_project_work_counters_count_only_real_rebuilds(
    monkeypatch, tmp_path,
):
    """#1059 SD3: the work counters are the evidence that a warm tick on an
    unchanged filesystem rebuilds no closed week. A counter that also moved on
    a cache hit (or never moved on a miss) would certify a rebuild storm as
    flat, so a cold cached envelope build must count its closed-week misses and
    the following warm build none."""
    import pathlib
    import _lib_snapshot_cache as sc
    ns = load_script()
    dash = ns["_load_sibling"]("_cctally_dashboard")
    fixture = (pathlib.Path(__file__).resolve().parent / "fixtures"
               / "projects" / "multi-week.db")
    import datetime as dt
    now = dt.datetime(2026, 5, 19, 12, 0, 0, tzinfo=dt.timezone.utc)
    dash._projects_reset_memo()
    sc.reset_projects_env_state()
    conn = sqlite3.connect(fixture)
    try:
        before = sc.project_work_stats()
        dash._build_projects_envelope(
            conn, now_utc=now, weeks_back=12, use_projects_env_cache=True)
        cold = sc.project_work_stats()
        dash._projects_reset_memo()
        dash._build_projects_envelope(
            conn, now_utc=now, weeks_back=12, use_projects_env_cache=True)
        warm = sc.project_work_stats()
        dash._projects_reset_memo()
        dash._build_projects_envelope(conn, now_utc=now, weeks_back=12)
        walked = sc.project_work_stats()
    finally:
        conn.close()
        dash._projects_reset_memo()
        sc.reset_projects_env_state()
    assert cold["closedWeekComputes"] > before["closedWeekComputes"]
    assert cold["currentWeekColdFolds"] == before["currentWeekColdFolds"] + 1
    assert warm["closedWeekComputes"] == cold["closedWeekComputes"]
    assert warm["currentWeekColdFolds"] == cold["currentWeekColdFolds"]
    assert walked["fullWindowProjectWalks"] == (
        warm["fullWindowProjectWalks"] + 1)

    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        status, body = _get(srv.server_address[1], "/api/debug/backend")
        assert status == 200
        work = json.loads(body)["projectWork"]
        assert set(work) == _PROJECT_WORK_KEYS
        assert all(type(value) is int for value in work.values())
    finally:
        stop(srv, srv._test_thread)


def test_debug_backend_project_identity_block_reports_the_sweep(
    monkeypatch, tmp_path,
):
    """#1059: the sweep's cost and outcome are the A2 evidence that the
    cadence bound holds and an unchanged sweep is cheap; a missing or
    mistyped field makes that evidence unreadable."""
    import _lib_snapshot_cache as sc
    from _cctally_cache import _resolve_project_key
    ns = load_script()
    sc.reset_project_identity_state()
    _resolve_project_key(str(tmp_path), "git-root", sc.observing_project_memo())
    sc.revalidate_project_identities(
        resolve=_resolve_project_key, now_monotonic=0.0)
    sc.revalidate_project_identities(
        resolve=_resolve_project_key, now_monotonic=60.0)
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        status, body = _get(srv.server_address[1], "/api/debug/backend")
    finally:
        stop(srv, srv._test_thread)
        sc.reset_project_identity_state()
    assert status == 200
    block = json.loads(body)["projectIdentity"]
    assert set(block) == {
        "sweepAttempts", "sweepSuccesses", "sweepFailures", "spellingsVisited",
        "flips", "flipBatches", "retryBumps", "lastSweepMs", "totalSweepMs",
        "observedSpellings", "regroupGeneration", "forcedCodexPathsPending",
        "codexRequalifyAll", "recentSweeps",
    }
    for name in ("lastSweepMs", "totalSweepMs"):
        assert isinstance(block[name], float)
    assert block["regroupGeneration"] is None
    assert block["codexRequalifyAll"] is False
    assert block["sweepSuccesses"] == 1 and block["observedSpellings"] == 1
    (record,) = block["recentSweeps"]
    assert set(record) == {"id", "at", "ms", "spellings", "flips", "outcome",
                           "retryBump"}
    assert record["outcome"] == "ok" and record["retryBump"] is False
    assert record["spellings"] == 1


# ── #787 / #861 I3b: diagnostic routes never recover (AD6, spec 5.12) ──────

import os
import pathlib

import pytest


@pytest.mark.parametrize("route", [
    ("GET", "/api/debug/backend"),
    ("GET", "/api/debug/backend/write-io"),
    ("POST", "/api/alerts/test"),
])
def test_diagnostic_routes_never_recover(monkeypatch, tmp_path, route):
    """Detects a diagnostic route that creates, migrates or recovers a store
    from a request thread (before #787 the debug backend's cache read was the
    owner `open_cache_db()`, and the alert-test label read the owner stats
    open), and a route that takes a capability beyond its `diagnostic`
    ceiling: over absent stores each route answers and leaves the data
    directory exactly as it found it."""
    ns = load_script()
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    import _cctally_alerts
    monkeypatch.setattr(_cctally_alerts, "_dispatch_alert_notification",
                        lambda payload, **_k: "queued")
    dash = sys.modules["_cctally_dashboard"]
    monkeypatch.setattr(dash, "_dispatch_alert_notification",
                        lambda payload, **_k: "queued", raising=False)
    srv = _boot(ns, tmp_path, monkeypatch)
    core = ns["_cctally_core"]
    app = pathlib.Path(core.APP_DIR)
    app.mkdir(parents=True, exist_ok=True)
    os.chmod(app, 0o700)
    stores = [pathlib.Path(p) for p in (
        core.DB_PATH, core.CACHE_DB_PATH, core.CONVERSATIONS_DB_PATH)]
    for p in stores:
        assert not p.exists(), p
    events = []
    monkeypatch.setattr(core, "CAPABILITY_OBSERVERS", [events.append])
    method, path = route
    port = srv.server_address[1]
    try:
        if method == "GET":
            status, body = _get(port, path)
        else:
            status, body = _post(port, path, {"axis": "weekly"},
                                 origin=f"http://127.0.0.1:{port}")
    finally:
        stop(srv, srv._test_thread)
    assert status == 200, body
    created = [str(p) for p in stores if p.exists()]
    assert created == [], f"{path} created {created}"
    route_events = [e for e in events if e.authority is not None]
    assert all(e.permitted for e in route_events), [
        (e.entry, e.capability, e.authority) for e in route_events
        if not e.permitted]
    assert {e.authority for e in route_events} <= {"diagnostic", "query"}, (
        sorted({(e.entry, e.authority) for e in route_events}))


import pytest  # noqa: E402


@pytest.mark.parametrize("state", ["seeded", "unseeded", "disarmed"])
def test_debug_backend_counts_follow_a_second_connection_commit(
        monkeypatch, tmp_path, state):
    """#862 T7 (§5.10): both public count places read ``read_model_counts``
    once a count is seeded and the feed armed, and a live ``COUNT(*)``
    otherwise; a commit on another connection is visible in both before the
    next publication; the ``readModels`` leaf names each provider's serving
    generation and applied sequence.

    Detects a debug read that still scans every base row per request (the
    158 ms at full size), one that trusts an unseeded or disarmed counter, or
    a count that lags a writer until the next snapshot."""
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    import _cctally_read_model_owner as owner
    cache = ns["open_cache_db"]()
    cache.execute(
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model) VALUES ('/x/a.jsonl', 1,"
        " '2026-07-16T00:00:00Z', 'claude')")
    cache.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't')")
    cache.commit()
    if state != "disarmed":
        owner.arm_owner_phase(cache)
    if state == "seeded":
        # A stored count the request must serve without scanning rows.
        cache.execute("UPDATE read_model_counts SET n = 41"
                      " WHERE count_key = 'session_entries'")
    elif state == "unseeded":
        cache.execute("UPDATE read_model_counts SET seeded = 0, n = 999"
                      " WHERE count_key = 'session_entries'")
    cache.commit()
    cache.close()
    ns["open_db"]().close()  # a stats store, so the stats legs read cleanly
    expected = 41 if state == "seeded" else 1
    dash = sys.modules["_cctally_dashboard"]
    opened = []
    real_open = dash.open_cache_query_counted

    def counted_open(**kwargs):
        opened.append(kwargs)
        return real_open(**kwargs)

    monkeypatch.setattr(dash, "open_cache_query_counted", counted_open)
    try:
        port = srv.server_address[1]
        payload = json.loads(_get(port, "/api/debug/backend")[1])
        assert payload["dataset"]["session_entries"] == expected
        assert payload["sources"]["claude"]["tables"]["session_entries"] == \
            expected
        # #862 I8d: with no commit since, the next request reuses those
        # reads instead of reopening both stores (~20 ms per request at full
        # size under the harness's poll loop), and reports the same counts.
        again = json.loads(_get(port, "/api/debug/backend")[1])
        assert len(opened) == 1
        for key in ("dataset", "cache_state", "sources", "readModels"):
            assert again[key] == payload[key]
        writer = sqlite3.connect(str(ns["CACHE_DB_PATH"]))
        writer.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model) VALUES ('/x/a.jsonl', 2,"
            " '2026-07-16T00:00:01Z', 'claude')")
        writer.commit()
        writer.close()
        payload = json.loads(_get(port, "/api/debug/backend")[1])
        assert len(opened) == 2
        assert payload["dataset"]["session_entries"] == expected + 1
        assert payload["sources"]["claude"]["tables"]["session_entries"] == \
            expected + 1
        leaf = payload["readModels"]
        assert set(leaf) == {"claude", "codex"}
        for provider in ("claude", "codex"):
            assert set(leaf[provider]) == {"generation", "appliedSeq"}
    finally:
        stop(srv, srv._test_thread)


import dataclasses  # noqa: E402


# ── #862 I8p: reuse of the debug body under the harness's closed poll loop ──

#: Fields every GET must produce afresh; a reused body may differ from a cold
#: one in these only.
_FRESH = (("tick", "conversation_sync_clock"), ("writeIo",),
          ("memory", "threadCount"), ("memory", "allocationHighWater"),
          ("requestCpu",), ("cpuPacer",))


def _without_fresh(payload):
    payload = json.loads(json.dumps(payload))
    for path in _FRESH:
        node = payload
        for key in path[:-1]:
            node = node[key]
        node.pop(path[-1], None)
    return payload


def _stores(ns):
    """A cache and a stats store, and a held cache.db reader: the live
    dashboard's own connections keep the WAL sidecars present."""
    cache = ns["open_cache_db"]()
    cache.execute(
        "INSERT INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model) VALUES ('/x/a.jsonl', 1,"
        " '2026-07-16T00:00:00Z', 'claude')")
    cache.commit()
    cache.close()
    ns["open_db"]().close()
    keeper = sqlite3.connect(str(ns["CACHE_DB_PATH"]))
    keeper.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    return keeper


class _StoreReads:
    """Counts each store a debug request opens, and every read it runs on
    them, by (sql, params)."""

    def __init__(self, monkeypatch, dash):
        self.opened, self.reads = [], []
        real_cache, real_stats = dash.open_cache_query_counted, dash._stats_ro_guarded

        def wrap(store, real):
            def opener(*a, **k):
                self.opened.append(store)
                return _Recorded(real(*a, **k), store, self.reads)
            return opener

        monkeypatch.setattr(dash, "open_cache_query_counted",
                            wrap("cache", real_cache))
        monkeypatch.setattr(dash, "_stats_ro_guarded", wrap("stats", real_stats))

    def take(self):
        opened, reads = self.opened, self.reads
        self.opened, self.reads = [], []
        return opened, reads


class _Recorded:
    def __init__(self, conn, store, reads):
        self._conn, self._store, self._reads = conn, store, reads

    def execute(self, sql, params=()):
        self._reads.append((self._store, sql, repr(params)))
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_debug_backend_rereads_only_the_store_that_changed(
        monkeypatch, tmp_path):
    """#862 I8p (Codex Q1 a). The soak harness polls this route in a closed
    loop (a blocking GET, then 50 ms) inside the gated sustained run, where
    it cost 0.080 core at full size (M5). A commit to one store, or a file
    replaced in the shared data directory (the ingest-activity ledger, a
    rollback journal), used to re-open BOTH stores and count the same
    tables twice. Detects a debug read that re-opens a store nothing
    committed to, or repeats an identical read within one request; and,
    through the counts, one that serves a store's reads past its commit."""
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    keeper = _stores(ns)
    dash = sys.modules["_cctally_dashboard"]
    reads = _StoreReads(monkeypatch, dash)
    port = srv.server_address[1]
    try:
        first = json.loads(_get(port, "/api/debug/backend")[1])
        opened, ran = reads.take()
        assert sorted(opened) == ["cache", "stats"]
        assert len(ran) == len(set(ran)), "an identical read ran twice"
        assert first["dataset"]["session_entries"] == 1

        # A file replaced beside the stores is not a store change.
        data_dir = pathlib.Path(ns["CACHE_DB_PATH"]).parent
        staging = data_dir / "dashboard-ingest-activity.state.json.tmp"
        staging.write_text("{}")
        os.replace(staging, data_dir / "dashboard-ingest-activity.state.json")
        again = json.loads(_get(port, "/api/debug/backend")[1])
        assert reads.take() == ([], [])
        assert _without_fresh(again) == _without_fresh(first)

        # A cache.db commit re-reads cache.db only.
        writer = sqlite3.connect(str(ns["CACHE_DB_PATH"]))
        writer.execute(
            "INSERT INTO session_entries (source_path, line_offset,"
            " timestamp_utc, model) VALUES ('/x/a.jsonl', 2,"
            " '2026-07-16T00:00:01Z', 'claude')")
        writer.commit()
        writer.close()
        after = json.loads(_get(port, "/api/debug/backend")[1])
        opened, ran = reads.take()
        assert opened == ["cache"]
        assert len(ran) == len(set(ran)), "an identical read ran twice"
        assert after["dataset"]["session_entries"] == 2
        assert after["sources"]["claude"]["tables"]["session_entries"] == 2

        # A stats.db commit re-reads stats.db only.
        stats = sqlite3.connect(str(ns["DB_PATH"]))
        stats.execute("CREATE TABLE i8p_probe (x)")
        stats.commit()
        stats.close()
        json.loads(_get(port, "/api/debug/backend")[1])
        assert reads.take()[0] == ["stats"]
    finally:
        keeper.close()
        stop(srv, srv._test_thread)


def test_a_warm_debug_body_does_not_re_encode_its_reusable_parts(
        monkeypatch, tmp_path):
    """#862 I8p: with the stores and the published state unchanged, a GET
    re-encodes only what must be fresh. Detects a route whose per-GET
    encoding work grows with the stashed phase trees (tracing on) and the
    tick rings, which are reusable between publications."""
    import _lib_dashboard_json as dj
    import _lib_perf as perf
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    keeper = _stores(ns)
    tree = {"name": "root", "children": [
        {"name": f"phase{i}", "ms": i, "children": []} for i in range(2000)]}
    monkeypatch.setattr(perf, "_LAST_BACKEND_PERF", {
        "generated_at": "2026-08-15T00:00:00+00:00", "generation": 1,
        "phases": tree})
    monkeypatch.setattr(perf, "_LAST_INGEST_PERF", {
        "generated_at": "2026-08-15T00:00:00+00:00", "phases": tree})
    visits = []
    real = dj.normalize_dashboard_json
    monkeypatch.setattr(dj, "normalize_dashboard_json",
                        lambda value: visits.append(1) or real(value))
    port = srv.server_address[1]
    try:
        cold = json.loads(_get(port, "/api/debug/backend")[1])
        visits.clear()
        warm = json.loads(_get(port, "/api/debug/backend")[1])
        assert len(visits) < 2000, len(visits)
        assert _without_fresh(warm) == _without_fresh(cold)
        assert warm["phases"] == tree
    finally:
        keeper.close()
        stop(srv, srv._test_thread)


def _mutate_publication(ns, H):
    import datetime as _dt
    now = _dt.datetime(2026, 8, 15, tzinfo=_dt.timezone.utc)
    snap = H.snapshot_ref.get()
    H.snapshot_ref.set(dataclasses.replace(snap, source_bundle=_source_bundle(now)))
    return lambda body: body["sources"]["claude"]["data_version"] == "claude-opaque-v1"


def _mutate_cache_commit(ns, H):
    writer = sqlite3.connect(str(ns["CACHE_DB_PATH"]))
    writer.execute(
        "INSERT INTO session_entries (source_path, line_offset, timestamp_utc,"
        " model) VALUES ('/x/b.jsonl', 9, '2026-07-16T00:00:02Z', 'claude')")
    writer.commit()
    writer.close()
    return lambda body: body["dataset"]["session_entries"] == 2


def _mutate_generation(ns, H):
    import _lib_snapshot_cache as sc
    value = sc.bump_generation()
    return lambda body: body["cache_state"]["generation"] == value


def _mutate_stats_fault(ns, H):
    dash = sys.modules["_cctally_dashboard"]

    def refuse():
        raise sqlite3.DatabaseError("database disk image is malformed")

    dash._stats_ro_guarded = refuse
    # A real fault reaches the stats store too: its next read must not be
    # answered from before it.
    pathlib.Path(str(ns["DB_PATH"]) + "-journal").write_bytes(b"")
    return lambda body: sorted(f["leg"] for f in body["stats_faults"]) == [
        "debug-cache-state", "debug-source-counts"]


def _mutate_ring(ns, H):
    import _lib_tick_stats as ts
    t = ts.begin_tick()
    t.set_dispatch("full")
    t.mark_build(9_000_000)
    t.finish(published_ns=9, published_at="2026-08-15T00:00:09+00:00")
    seq = ts.snapshot().tick_seq
    return lambda body: (body["tick"]["tick_seq"] == seq
                         and len(body["tick"]["records"]) >= 1)


def _mutate_tracing(ns, H):
    import _lib_perf as perf
    perf.request_enabled(True)
    return lambda body: (body["tracing"]["requested"] is True
                         and body["tracing"]["applies_at"]
                         == "next_authoritative_build")


def _mutate_memory(ns, H):
    dash = sys.modules["_cctally_dashboard"]

    class _Closed:
        def closed_window_stats(self):
            return {"bytes": 4096, "maxBytes": 1 << 25, "entries": 3,
                    "maxEntries": 512, "evictions": 1, "rejections": 0}

    dash._rm_query = lambda: _Closed()
    return lambda body: body["memory"]["owners"]["closedWindows"][
        "estimatedBytes"] == 4096


@pytest.mark.parametrize("mutate", [
    _mutate_publication, _mutate_cache_commit, _mutate_generation,
    _mutate_stats_fault, _mutate_ring, _mutate_tracing, _mutate_memory,
], ids=lambda f: f.__name__[len("_mutate_"):])
def test_a_reused_debug_body_equals_a_cold_one_after_each_change(
        monkeypatch, tmp_path, mutate):
    """#862 I8p oracle: after each change a reused component must observe
    (a publication, an external cache.db commit, a generation change, a stats
    fault, a ring append, a tracing arm, an owner's memory change), the next
    body is byte-for-byte the body a cold request renders at that state, but
    for the fields that are fresh on every GET. Detects a reused fragment
    that outlives the state it was built from."""
    import _lib_tick_stats as ts
    import _lib_perf as perf
    ns = load_script()
    ts.reset_for_tests()
    monkeypatch.setattr(perf, "_PENDING", perf._UNSET)
    srv = _boot(ns, tmp_path, monkeypatch)
    keeper = _stores(ns)
    dash = sys.modules["_cctally_dashboard"]
    monkeypatch.setattr(dash, "_stats_ro_guarded", dash._stats_ro_guarded)
    monkeypatch.setattr(dash, "_rm_query", dash._rm_query)
    H = ns["DashboardHTTPHandler"]
    port = srv.server_address[1]
    try:
        for _ in range(2):  # warm every reusable part
            before = json.loads(_get(port, "/api/debug/backend")[1])
        changed = mutate(ns, H)
        assert not changed(before)
        warm = json.loads(_get(port, "/api/debug/backend")[1])
        assert changed(warm)
        dash._debug_reuse_reset()
        cold = json.loads(_get(port, "/api/debug/backend")[1])
        assert _without_fresh(warm) == _without_fresh(cold)
    finally:
        keeper.close()
        ts.reset_for_tests()
        stop(srv, srv._test_thread)
