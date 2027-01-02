"""#620 S3 — the dashboard route's transcript gate (spec §5.3, C6, C20, D-E).

The route evaluates `_transcripts_visible_to_request` ONCE, before the plan is
resolved, and passes the result into plan stage 1. A class denied there is
settled: the store it would have needed is never opened, probed or digested,
and the identifier the response publishes describes what actually ran.

Three things this file pins that nothing else can:

  * a denied request is 200, not 403. A whole-route 403 would discard the
    accounting evidence the request IS authorized to see.
  * a denied request opens no conversations connection at all. Before this
    session's fix the route called `build_diagnosis` without the gate value,
    so the `True` default applied and every request — denied or not — paid for
    the projection and published a `generationId` bound to transcript-derived
    facts.
  * Codex `subagent_fanout` still measures on a denied route, because it reads
    `codex_conversation_threads` and `codex_session_entries`, both of which
    live in `cache.db`. That is the Codex table of Section 3, and it is the
    one cell where the same class name renders two verdicts in one report.
"""
from __future__ import annotations

import ast
import fcntl
import functools
import hashlib
import http.client
import inspect
import json
import os
import pathlib
import sys
import textwrap

import pytest

from _transcript_store import store_in
from conftest import load_script, redirect_paths
from test_620_s2_diagnosis_route import _run_bounded_in_process
from test_620_s2_diagnosis_sources import (
    WINDOW_END,
    WINDOW_START,
    _seed_claude,
    _seed_claude_blocks,
)
from test_620_s3_evaluators import _seed_churn

from tests._support_http import start, stop

_WINDOW = f"{WINDOW_START.date().isoformat()}..{WINDOW_END.date().isoformat()}"
_WINDOW_QUERY = f"{_WINDOW}&tz=Etc%2FUTC"

# A loopback IP literal is visible; a HOSTNAME is the DNS-rebinding vector the
# gate rejects, so it is how a denied request is produced without binding this
# test to a LAN interface. Both go through `_transcripts_visible_to_request`
# unmodified — D-E requires exercising the configuration, never inventing a
# denial by patching the predicate.
_DENIED_HOST = "dashboard.example.test"


def _dash():
    return sys.modules["_cctally_dashboard"]


def _sources():
    """The adapter module, loaded the way the route loads it.

    `sys.modules` alone is not enough: the route lazy-loads this sibling on
    the first request, so a test that patches it before any request has run
    would raise `KeyError` rather than patch anything.
    """
    return load_script()["_load_sibling"]("_cctally_diagnosis_sources")


class _Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def json(self):
        return json.loads(self.body)


class _Client:
    def __init__(self, port):
        self.port = port

    def get(self, path, *, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {}
            if host is not None:
                headers["Host"] = host
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            body = response.read().decode()
            return _Response(response.status, dict(response.getheaders()), body)
        finally:
            conn.close()


def _boot(ns, *, bind="127.0.0.1", expose=False):
    dash = _dash()
    handler = dash.DashboardHTTPHandler
    handler.hub = ns["SSEHub"]()
    handler.snapshot_ref = ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]())
    handler.hub.publish(handler.snapshot_ref.get())
    handler.no_sync = True
    # Stated rather than inherited: these are CLASS attributes, so a value a
    # neighbouring module left behind would decide this test's gate.
    handler.cctally_host = bind
    handler.cctally_expose_transcripts = expose
    handler.cctally_api_token = None
    server = dash._QuietThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = start(server)
    return server, thread, _Client(server.server_address[1])


@pytest.fixture
def claude_server(tmp_path, monkeypatch):
    """A Claude store with accounting evidence AND transcript evidence."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_AS_OF",
                       WINDOW_END.isoformat().replace("+00:00", "Z"))
    # Distinct session names, because `_seed_churn` owns `sess-a`.
    _seed_claude(ns, models=(("claude-opus-4-20250514", 50),
                             ("claude-haiku-4-20250514", 10)),
                 projects=("/repo/x", "/repo/y"),
                 sessions=("sess-x", "sess-y"))
    _seed_claude_blocks(ns)
    ns["transcripts"] = store_in(ns, monkeypatch, tmp_path)
    _seed_churn(ns, compaction_before_window=False)
    server, thread, client = _boot(ns)
    try:
        yield client
    finally:
        stop(server, thread)


def _by_kind(response, index=0):
    return {c["contributorClass"]: c
            for c in response.json["results"][index]["classes"]}


# --- the denial is partial, never a 403 ---------------------------------

def test_a_denied_request_returns_200_with_s2_classes_still_measured(
        claude_server):
    """A whole-route 403 would discard accounting evidence the request IS
    authorized to see, and would contradict S2's partially-withheld contract.
    """
    response = claude_server.get(f"/api/diagnosis?source=claude&window={_WINDOW_QUERY}",
                                 host=_DENIED_HOST)
    assert response.status == 200, response.body
    by_kind = _by_kind(response)
    assert by_kind["model_mix"]["verdict"] != "withheld"
    for kind in ("cache_churn", "short_high_context", "subagent_fanout"):
        assert by_kind[kind]["code"] == "transcripts_not_visible", kind


def test_a_denied_request_never_opens_the_conversations_store(
        claude_server, monkeypatch):
    """C20. Before the gate was threaded the route paid for the projection on
    every request and published a `generationId` bound to transcript-derived
    facts, whether or not the request was allowed to read them.

    #1279: nor does it read a Claude folder. How many sessions left no
    transcript is a fact about transcripts, so a denied caller gets the cause
    and not the count, and the folders are not even listed."""
    sources = _sources()
    claude = os.environ["CLAUDE_CONFIG_DIR"]
    left = (pathlib.Path(claude) / "session-env"
            / "0198aaaa-0000-4000-8000-000000000001")
    left.mkdir(parents=True)
    moment = WINDOW_START.timestamp() + 3600
    os.utime(left, (moment, moment))
    listed = []
    real_scandir = os.scandir

    def _spy_scandir(path="."):
        listed.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _spy_scandir)
    opened = []
    real = sources.open_read_only

    def _spy(kind):
        opened.append(kind)
        return real(kind)

    monkeypatch.setattr(sources, "open_read_only", _spy)
    # #787 / #861 AD21: the bundle opens stats and cache as query sessions.
    real_session = sources.query_session

    def _spy_session(kind):
        opened.append(kind)
        return real_session(kind)

    monkeypatch.setattr(sources, "query_session", _spy_session)
    _run_bounded_in_process(monkeypatch, sources)
    response = claude_server.get(f"/api/diagnosis?source=claude&window={_WINDOW_QUERY}",
                                 host=_DENIED_HOST)
    assert response.status == 200, response.body
    assert not [kind for kind in opened if "transcripts" in kind], opened
    # Non-vacuity: the accounting stores WERE opened, so the absence above is
    # a decision rather than a request that never reached the adapter.
    assert "cache" in opened, opened
    field = response.json["results"][0]["sessionsWithoutTranscript"]
    assert (field["state"], field["value"], field["code"]) == (
        "withheld", None, "transcripts_not_visible")
    assert not [path for path in listed if path.startswith(claude)], listed
    allowed = claude_server.get(
        f"/api/diagnosis?source=claude&window={_WINDOW_QUERY}")
    assert allowed.json["results"][0]["sessionsWithoutTranscript"][
        "value"] == 1
    assert [path for path in listed if path.startswith(claude)]


def _probe_stub_worker_init(cctally_path, store_paths, *rest, delay, log,
                            move_identity):
    """The worker's initializer with AD19's probe stubbed (#787 AD30).

    Module-level and bound with `functools.partial`, so it pickles by
    reference into the forkserver worker, where a parent monkeypatch never
    reaches. It runs the real initializer (paths, and the handed-over header
    verdicts), then delays every probe child by DELAY seconds and records
    each launch in LOG. MOVE_IDENTITY bumps stats.db's mtime after the
    handoff, so the verdict the worker was handed no longer matches."""
    sys.modules["_cctally_diagnosis_sources"]._spawn_worker_init(
        cctally_path, store_paths, *rest)
    access = sys.modules["_cctally_store_access"]
    real_argv = access._header_probe_argv

    def slow_argv(target):
        with open(log, "a") as fh:
            fh.write("probe\n")
        return [sys.executable, "-c",
                f"import os,sys,time; time.sleep({delay}); "
                "os.execv(sys.argv[1], sys.argv[1:])", *real_argv(target)]

    access._header_probe_argv = slow_argv
    if move_identity:
        st = os.stat(store_paths["DB_PATH"])
        os.utime(store_paths["DB_PATH"],
                 ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    with open(log, "a") as fh:
        fh.write("installed\n")


@pytest.mark.parametrize("moved", [None])
def test_the_diagnosis_worker_inherits_the_parents_header_verdict(
        claude_server, tmp_path, monkeypatch, moved):
    """#787 AD30. The route builds in a one-shot forkserver worker whose AD19
    header cache starts empty, so a probe child whose launch outlasts the
    500 ms interactive budget refused stats.db and served 503 under load
    (I5f-1). The parent hands the worker its cached verdict for stats.db's
    current stat identity, so the worker launches no probe and serves 200.
    A stat identity that moved, before the handoff (the parent holds only
    the old identity's verdict) or after it (the worker was handed a verdict
    for an identity the file no longer has), re-probes exactly as an empty
    cache would: the delayed probe refuses and the route serves base's 503.
    The conversations maintenance lock is held, as in the route-gate test
    above, so the worker provably ran with the parent's handed-over paths."""
    lock = tmp_path / "parent-only" / "conversations.db.maintenance.lock"
    lock.parent.mkdir()
    lock.touch()
    # `_sources()` first: it reloads the siblings, and the route reads the
    # modules it leaves registered.
    sources = _sources()
    core = sys.modules["_cctally_core"]
    access = sys.modules["_cctally_store_access"]
    monkeypatch.setattr(core, "CONVERSATIONS_LOCK_MAINTENANCE_PATH", lock)
    log = tmp_path / "probe-stub.log"
    monkeypatch.setattr(sources, "_spawn_worker_init", functools.partial(
        _probe_stub_worker_init, delay=0.8, log=str(log),
        move_identity=(moved == "in_worker")))
    with access._HEADER_CACHE_LOCK:
        access._HEADER_CACHE.clear()
    # The parent's own stats read leaves its verdict, as a snapshot build does.
    assert access._stats_header_kind(core.DB_PATH) == "rollback"
    if moved == "before_handoff":
        st = os.stat(core.DB_PATH)
        os.utime(core.DB_PATH, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    query = f"/api/diagnosis?source=claude&window={_WINDOW_QUERY}"
    with open(lock, "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        response = claude_server.get(query, host="127.0.0.1")
    launches = log.read_text().split()
    # Non-vacuity: the stub ran in the worker that served this request.
    assert "installed" in launches
    if moved is None:
        assert response.status == 200, response.body
        assert "probe" not in launches
        assert "conversations" not in response.json["results"][0]["generation"]
    else:
        assert "probe" in launches
        assert response.status == 503, response.body


# --- the predicate itself is untouched ----------------------------------

def _function_source_sha(module_path, name):
    source = pathlib.Path(module_path).read_text()
    lines = source.splitlines(keepends=True)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            body = "".join(lines[node.lineno - 1:node.end_lineno])
            return hashlib.sha256(textwrap.dedent(body).encode()).hexdigest()
    raise AssertionError(f"{name} not found in {module_path}")


# The predicate as of #620 S3. D-E: `_transcripts_visible_to_request` is
# unchanged and the twelve routes that call it are untouched, so a change to
# it must be a deliberate act that also updates this literal.
_GATE_SHA = "af98055decf2a3bcbf9e576fb2ba002a4a9b87c2e72b160ae210025762621799"


def test_transcripts_visible_predicate_is_not_modified():
    module = sys.modules.get("_cctally_dashboard")
    if module is None:
        load_script()
        module = sys.modules["_cctally_dashboard"]
    assert _function_source_sha(
        inspect.getfile(module), "_transcripts_visible_to_request"
    ) == _GATE_SHA


# --- the parameter is required, so an unthreaded call fails loudly ------

def test_build_diagnosis_requires_the_gate_value_explicitly():
    """R9. The `True` default let a call site forget the gate and silently
    read transcripts; the route was exactly that call site. A missing keyword
    must now raise rather than default to visible."""
    sources = _sources()
    for name in ("build_diagnosis", "build_provider_diagnosis"):
        parameter = inspect.signature(
            getattr(sources, name)).parameters["transcripts_visible"]
        assert parameter.default is inspect.Parameter.empty, name
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY, name


def test_the_route_threads_the_gate_rather_than_defaulting():
    """The call site, read as source. The behavioural tests above would also
    pass if the route hard-coded `True` on a build that had no gate at all, so
    the argument it actually passes is stated here."""
    module = sys.modules.get("_cctally_dashboard")
    if module is None:
        load_script()
        module = sys.modules["_cctally_dashboard"]
    body = _handler_method_source(inspect.getfile(module),
                                  "_handle_get_diagnosis")
    assert "transcripts_visible=" in body
    assert "_transcripts_visible_to_request()" in body


def _handler_method_source(module_path, name):
    source = pathlib.Path(module_path).read_text()
    lines = source.splitlines(keepends=True)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return "".join(lines[node.lineno - 1:node.end_lineno])
    raise AssertionError(f"{name} not found in {module_path}")
