"""Regression tests for the README screenshot pipeline: port selection in
bin/build-readme-screenshots.sh (#367), and bin/_capture_dashboard.py's wait
for panel data (end of file).

Drives the pipeline through its README_SCREENSHOTS_SELFTEST dev hook, so no
`freeze`, Playwright, or marketing fixture is needed. Every subprocess call
passes an explicit timeout so a regression fails the test instead of hanging
the suite.
"""
from __future__ import annotations

import contextlib
import errno
import importlib.util
import re
import http.server
import os
import socket
import socketserver
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tests._support_http import start, stop

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "bin" / "build-readme-screenshots.sh"
DEFAULT_PORT = 8789


class _Ok200Handler(http.server.BaseHTTPRequestHandler):
    """Minimal always-200 responder."""

    def do_GET(self):  # noqa: N802 - stdlib callback name
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence stderr noise into pytest
        pass


class _QuietThreadingHTTPServer(socketserver.ThreadingTCPServer):
    """Keep expected probe disconnects out of process-global stderr."""

    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError, socket.timeout)):
            return
        super().handle_error(request, client_address)


def test_fixture_server_swallows_expected_client_disconnect(capsys):
    """A probe that resets its socket must not pollute another test's stderr."""
    srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    try:
        try:
            raise ConnectionResetError("probe disconnected")
        except ConnectionResetError:
            srv.handle_error(None, ("127.0.0.1", 12345))
    finally:
        srv.server_close()
    assert capsys.readouterr().err == ""


@contextlib.contextmanager
def default_port_occupied():
    """Guarantee a real HTTP responder on 127.0.0.1:8789 for the duration.

    A bare listening socket is NOT enough: the pre-change script probes with
    `curl -fsS` and no timeout, so a socket that accepts but never answers
    makes the old code hang instead of exiting 1 — the RED run would then fail
    for the wrong reason and prove nothing about the diagnosed refusal.

    On the maintainer's machine the live dashboard already holds the port, so
    bind fails EADDRINUSE and that IS the precondition. EACCES is not
    accepted: it means we could not bind, not that a listener exists.
    """
    try:
        srv = _QuietThreadingHTTPServer(("127.0.0.1", DEFAULT_PORT), _Ok200Handler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            yield
            return
        pytest.skip(f"cannot establish a listener on {DEFAULT_PORT}: {exc}")
    with srv:
        srv._test_thread = start(srv)
        try:
            yield
        finally:
            stop(srv, srv._test_thread)


@contextlib.contextmanager
def holding():
    """Occupy an ephemeral port and yield the one actually bound.

    The responder binds port 0 and reports what the kernel gave it, so the port
    is never free between choosing it and holding it. Choosing a port first and
    binding it afterwards leaves a window in which
    another process on the machine can take it, and the test then fails saying
    the code under test did not refuse a busy port when in truth the port was
    not busy. `SO_REUSEADDR` is deliberately not set: it would let the child
    bind alongside this responder and turn the whole case vacuous.
    """
    srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), _Ok200Handler)
    with srv:
        srv._test_thread = start(srv)
        try:
            yield srv.server_address[1]
        finally:
            stop(srv, srv._test_thread)


def _is_a_bind_collision(result, port: int) -> bool:
    """Whether RESULT is the script refusing PORT because somebody took it."""
    return (
        result.returncode == 1
        and str(port) in (result.stderr or "")
        and "already in use" in (result.stderr or "")
    )


def with_a_pinned_port(attempt, *, attempts: int = 5):
    """Run ATTEMPT(port) on a freshly reserved port; retry a real collision.

    A test that asserts the code bound one specific number has to name that
    number before the code runs, and the only way to learn a free one is to bind
    it and let go. The window between letting go and the child binding cannot be
    removed, so it is DETECTED: a collision is identified positively from the
    script's own refusal, and every observation from that attempt is discarded
    rather than asserted on. Retrying without discarding would assert on a run
    that never got the port it was given.
    """
    last = None
    for _ in range(attempts):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        result = attempt(port)
        if not _is_a_bind_collision(result, port):
            return port, result
        last = result
    pytest.skip(
        "every attempt lost its reserved port to another process on this "
        "machine; last refusal: %r" % ((last.stderr or "")[-400:],)
    )


def run_selftest(mode: str, env_extra: dict | None = None, timeout: float = 60):
    env = dict(os.environ)
    env["README_SCREENSHOTS_SELFTEST"] = mode
    env.pop("DASHBOARD_PORT", None)          # never inherit the operator's pin
    env.update(env_extra or {})
    return subprocess.run(
        [str(SCRIPT)], env=env, capture_output=True, text=True, timeout=timeout
    )


# --- Case A: the regression ------------------------------------------------
def test_busy_default_port_auto_selects():
    """With no DASHBOARD_PORT, a busy 8789 must be a non-event (#367)."""
    with default_port_occupied():
        r = run_selftest("port")
    assert r.returncode == 0, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "port=0" in r.stdout.splitlines(), r.stdout


# --- Case B: an explicit pin on a busy port still refuses ------------------
def test_explicit_busy_port_refuses():
    with holding() as p:
        r = run_selftest("port", {"DASHBOARD_PORT": str(p)})
    assert r.returncode == 1, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert str(p) in r.stderr and "already in use" in r.stderr, r.stderr


# --- Case C: an explicit pin on a free port wins exactly -------------------
def test_explicit_free_port_is_pinned():
    p, r = with_a_pinned_port(
        lambda port: run_selftest("port", {"DASHBOARD_PORT": str(port)})
    )
    assert r.returncode == 0, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert f"port={p}" in r.stdout.splitlines(), r.stdout


# --- A non-numeric pin is rejected cleanly, not via a Python traceback -----
def test_non_numeric_port_is_rejected_cleanly():
    r = run_selftest("port", {"DASHBOARD_PORT": "not-a-port"})
    assert r.returncode == 1, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "must be a number" in r.stderr, r.stderr
    # The whole point of the guard: int() must never throw out of port_busy,
    # because that traceback lands in the promote log looking like a crash of
    # the release tool itself.
    assert "Traceback" not in r.stderr, r.stderr


# --- dashboard-launch cases (D, D2, F, G, H) -------------------------------
STUB_SRC = '''#!/usr/bin/env python3
"""Stand-in for `cctally dashboard`, driven by CCTALLY_STUB_MODE.

Modes: serve (normal), nobanner, die (banner then exit), unresponsive
(binds and accepts via backlog but never answers HTTP).

nobanner writes its diagnostic and exits before the heavyweight imports and
the bind. That ordering is load-bearing, not tidiness: the caller's banner
poll re-reads the log and then breaks on observed child death, so exiting
makes "the line is in the log" happen-before "the caller gives up". A variant
that printed and then stayed alive would instead be read at a 0.1s-tick
deadline, which a cold interpreter under a loaded CI box loses (measured: a
2.5s startup tail against a 0.5s window).
"""
import os, sys

mode = os.environ.get("CCTALLY_STUB_MODE", "serve")
if mode == "nobanner":
    # Emit SOMETHING that is not a banner, so the failure path's log echo is
    # pinned against real captured content rather than only the empty-log
    # placeholder. This is what a real dashboard dying mid-startup looks like.
    print("STUB-DIAGNOSTIC: no banner for you", flush=True)
    sys.exit(0)

import argparse, http.server, pathlib, socketserver, time

p = argparse.ArgumentParser()
p.add_argument("command")
p.add_argument("--host", default="127.0.0.1")
p.add_argument("--port", type=int, default=0)
p.add_argument("--no-browser", action="store_true")
args, _unknown = p.parse_known_args()


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


# Like the dashboard (#1021), bind without HTTPServer's reverse DNS
# lookup. A stalled resolver can outlast the entire banner poll.
srv = socketserver.ThreadingTCPServer((args.host, args.port), H)
srv.daemon_threads = True
bound = srv.server_address[1]

rec = os.environ.get("CCTALLY_STUB_RECORD")
if rec:
    pathlib.Path(rec).write_text("requested=%s\\nbound=%s\\n" % (args.port, bound))

if mode == "silent":
    pass                       # writes nothing at all — the empty-log branch
else:
    # Byte-identical to bin/_cctally_dashboard.py's loopback banner.
    print("dashboard: serving http://localhost:%d/ \\u2014 Ctrl-C to stop" % bound, flush=True)

if mode == "die":
    sys.exit(0)
if mode == "unresponsive":
    while True:
        time.sleep(1)          # bound + backlog, but never serviced
srv.serve_forever()
'''


@pytest.fixture
def stub(tmp_path):
    path = tmp_path / "cctally-stub"
    path.write_text(STUB_SRC)
    path.chmod(0o755)
    return path


def run_dashboard_selftest(stub_path, tmp_path, mode="serve",
                           dashboard_port=None, wait_ticks=None, timeout=60):
    extra = {
        "CCTALLY_BIN": str(stub_path),
        "CCTALLY_STUB_MODE": mode,
        "CCTALLY_STUB_RECORD": str(tmp_path / "stub-record.txt"),
    }
    if dashboard_port is not None:
        extra["DASHBOARD_PORT"] = str(dashboard_port)
    if wait_ticks is not None:
        # Both budgets: a readiness tick costs up to 2.1s (curl's own
        # --max-time), so leaving READY_TICKS at its 30 default would make the
        # unresponsive case take ~60s instead of ~10s.
        extra["README_SCREENSHOTS_WAIT_TICKS"] = str(wait_ticks)
        extra["README_SCREENSHOTS_READY_TICKS"] = str(wait_ticks)
    return run_selftest("dashboard", extra, timeout=timeout)


def _record(tmp_path) -> dict:
    text = (tmp_path / "stub-record.txt").read_text()
    return dict(line.split("=", 1) for line in text.splitlines() if line)


# --- Case D: auto path parses the port the kernel actually assigned --------
def test_auto_port_parses_bound_port(stub, tmp_path):
    r = run_dashboard_selftest(stub, tmp_path)
    assert r.returncode == 0, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    rec = _record(tmp_path)
    assert rec["requested"] == "0", rec
    assert f"url=http://127.0.0.1:{rec['bound']}/" in r.stdout.splitlines(), r.stdout


# --- Case D2: an explicit pin must reach the LAUNCH, not just the log line -
def test_explicit_port_reaches_the_dashboard(stub, tmp_path):
    p, r = with_a_pinned_port(
        lambda port: run_dashboard_selftest(stub, tmp_path, dashboard_port=port)
    )
    assert r.returncode == 0, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    rec = _record(tmp_path)
    assert rec["requested"] == str(p), rec
    assert rec["bound"] == str(p), rec
    assert f"url=http://127.0.0.1:{p}/" in r.stdout.splitlines(), r.stdout


# --- Case F: output, but never a banner -----------------------------------
def test_no_banner_fails_loudly(stub, tmp_path):
    """Deliberately NOT tick-pinned: the stub exits right after it prints.

    The poll breaks as soon as it observes the child gone, so the wait budget
    is a ceiling this never spends (~0.4s end to end) rather than a deadline
    the child has to beat. Pinning it low is what made this flaky on CI: a
    cold interpreter under load took up to 2.5s to reach its first write and
    the log was still empty when a 0.5s window closed.
    """
    r = run_dashboard_selftest(stub, tmp_path, mode="nobanner")
    assert r.returncode == 1, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "did not report a bound port" in r.stderr, r.stderr
    # Pin the CONTENT, not just the prefix: asserting only "dashboard|" would
    # be satisfied by the empty-log "(no output captured)" placeholder and
    # would never prove the captured log actually reaches stderr.
    assert "dashboard| STUB-DIAGNOSTIC: no banner for you" in r.stderr, r.stderr


# --- Case F2: the log is genuinely empty -> the placeholder branch --------
def test_silent_dashboard_reports_empty_log(stub, tmp_path):
    """The other half of dump_dashboard_log: nothing captured at all.

    `sed` over an empty file prints no lines, so without the placeholder a
    failure here would emit a bare error with no log section — indistinguishable
    from "the log was swallowed".
    """
    r = run_dashboard_selftest(stub, tmp_path, mode="silent", wait_ticks=5)
    assert r.returncode == 1, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "did not report a bound port" in r.stderr, r.stderr
    assert "dashboard| (no output captured)" in r.stderr, r.stderr


# --- Case G: banner then the child dies ----------------------------------
def test_banner_then_child_death_fails(stub, tmp_path):
    r = run_dashboard_selftest(stub, tmp_path, mode="die", wait_ticks=5)
    assert r.returncode == 1, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "dashboard|" in r.stderr, "captured dashboard log must be echoed"


# --- Case H: banner, accepts TCP, never answers — must NOT hang -----------
def test_unresponsive_dashboard_does_not_hang(stub, tmp_path):
    r = run_dashboard_selftest(stub, tmp_path, mode="unresponsive",
                               wait_ticks=5, timeout=45)
    assert r.returncode == 1, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "dashboard|" in r.stderr, "captured dashboard log must be echoed"


# --- Case E: the REAL dashboard, so banner drift cannot go unnoticed ------
def test_real_dashboard_banner_is_parseable(tmp_path):
    """Drive the actual bin/cctally through the hook.

    The stub cases pin the parser against a format WE wrote down; only this
    one pins it against the format production emits. Fully isolated from the
    operator's real data: CCTALLY_DATA_DIR alone is not enough — sync_cache
    discovers transcripts via CLAUDE_CONFIG_DIR and a Codex sync walks
    CODEX_HOME, so all three are pinned at empty scratch roots plus the
    dev-autodetect suppressor.
    """
    home = tmp_path / "home"
    claude = tmp_path / "claude"
    codex = tmp_path / "codex"
    (claude / "projects").mkdir(parents=True)
    codex.mkdir(parents=True)
    (home / ".local" / "share" / "cctally").mkdir(parents=True)

    r = run_selftest(
        "dashboard",
        {
            "CCTALLY_BIN": str(REPO_ROOT / "bin" / "cctally"),
            "HOME": str(home),
            "CCTALLY_DATA_DIR": str(home / ".local" / "share" / "cctally"),
            "CLAUDE_CONFIG_DIR": str(claude),
            "CODEX_HOME": str(codex),
            "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        },
        timeout=110,
    )
    assert r.returncode == 0, f"stdout={r.stdout!r} stderr={r.stderr!r}"
    urls = [ln for ln in r.stdout.splitlines() if ln.startswith("url=")]
    assert len(urls) == 1, r.stdout
    port = int(urls[0].rsplit(":", 1)[1].rstrip("/"))
    assert 1024 < port < 65536, urls[0]
    assert port != 8789, "auto path must not land on the hardcoded default"


# --- The dashboard capture waits for panel data ------------------------------

CAPTURE = REPO_ROOT / "bin" / "_capture_dashboard.py"


def _load_capture(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "_capture_dashboard_under_test", CAPTURE)
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve their annotations through sys.modules.
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


class _StillLoading(Exception):
    pass


class _LoadingPage:
    """A dashboard page whose panels never finish loading: the data wait
    raises, and every other page call is a no-op."""

    def __init__(self, written):
        self._written = written

    def wait_for_function(self, *_args, **_kwargs):
        raise _StillLoading()

    def screenshot(self, **_kwargs):
        self._written.append("page")

    def locator(self, _selector):
        return types.SimpleNamespace(
            screenshot=lambda **_kwargs: self._written.append("element"))

    def __getattr__(self, _name):  # goto, wait_for_selector, add_style_tag, ...
        return lambda *_args, **_kwargs: None


def test_dashboard_capture_never_screenshots_a_page_whose_panels_are_loading(
        monkeypatch, tmp_path):
    """Detects: README dashboard shots taken while the panels still show their
    loading skeletons, as the v1.125.1 README refresh published. A dashboard
    whose panel data never arrives must fail the capture (which fails the
    pipeline, so readme-refresh publishes nothing) without writing an image."""
    capture = _load_capture(monkeypatch)
    written = []
    page = _LoadingPage(written)
    context = types.SimpleNamespace(
        add_init_script=lambda _script: None, new_page=lambda: page,
        close=lambda: None)
    browser = types.SimpleNamespace(
        new_context=lambda **_kwargs: context, close=lambda: None)
    playwright = types.SimpleNamespace(
        chromium=types.SimpleNamespace(launch=lambda **_kwargs: browser))

    @contextlib.contextmanager
    def sync_playwright():
        yield playwright

    api = types.ModuleType("playwright.sync_api")
    api.sync_playwright = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    with pytest.raises(_StillLoading):
        capture.capture_all(dashboard_url="http://127.0.0.1:9/", out_dir=tmp_path)
    assert written == []


def test_the_capture_waits_on_loading_markers_the_client_renders(monkeypatch):
    """Detects: a client rename of a loading marker, which would let the data
    wait pass while the panels still load and publish skeletons again."""
    capture = _load_capture(monkeypatch)
    sources = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (REPO_ROOT / "dashboard" / "web" / "src").rglob("*.tsx")
        if ".test." not in path.name)
    classes = re.findall(r"\.([A-Za-z][\w-]*)", capture._LOADING_SELECTOR)
    attributes = re.findall(r"\[([\w-]+=\"[^\"]*\")\]", capture._LOADING_SELECTOR)
    assert classes and attributes
    for name in classes:
        assert re.search(r'className="[^"]*\b' + re.escape(name) + r'\b', sources), name
    for attribute in attributes:
        assert attribute in sources, attribute
