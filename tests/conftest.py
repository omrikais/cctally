"""Shared pytest helpers for cctally tests.

Loads the main script (which has no .py extension and is not a
package) into a throwaway namespace so tests can exercise its
internals without running the CLI.
"""
import gc
import json
import os
import pathlib
import shutil
import socket
import socketserver
import sys
import threading
import types
import weakref

import pytest

# Dev-instance isolation and preamble parity (2026-05-26; widened #529 S4).
# The shell half of the estate neutralizes six variables and exports the #965
# retention switch in bin/_lib-harness-env.sh; this is the pytest half of the
# same contract.
#
# ASSIGN, never setdefault: setdefault lets an inherited runner value WIN,
# which is an inheritance hole rather than a pin, and it is exactly the class
# this contract exists to close. Set at conftest import because collection and
# module-level imports run before any fixture, and _cctally_core computes its
# path constants inside _init_paths_from_env() at import from these values --
# no fixture is early enough, and rewriting os.environ afterwards does not
# rebuild constants already derived. A test that wants a different value still
# uses monkeypatch.setenv, which mutates os.environ after this point and is
# reverted at teardown.
#
# A test MODULE must never set a determinism pin on os.environ, because
# pytest-xdist runs many modules per worker and the pin stays live for every
# sibling module that worker runs afterwards. This root conftest is the stated
# exception: it is imported once per worker before any test module is
# collected and applies uniformly, so it has no victim and no ordering
# dependence.
for _name, _value in (
    ("CCTALLY_DISABLE_DEV_AUTODETECT", "1"),
    ("CCTALLY_DISABLE_UPDATE_CHECK", "1"),
    ("CCTALLY_DISABLE_RETENTION_SWEEP", "1"),
    # #1185: no test may price from a fetched pack or reach its host. A test
    # of the pricing pack removes this with monkeypatch.delenv.
    ("CCTALLY_DISABLE_PRICING_UPDATES", "1"),
    # #965: fixed-date transcript fixtures must not expire under the wall
    # clock. Honored only by checkout code with no retention setting; a test
    # that needs production retention removes it with monkeypatch.delenv or
    # configures a window. docs/fixtures-gotchas.md, "Conversation retention
    # is off in test environments (#965)".
    ("CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF", "1"),
    # #789 CR11: with the mechanism available every one-shot (a CLI report,
    # the hook child) catches up and seeds discovery state in its data dir.
    # The suite's fixture stores, goldens and subprocess commands stay on
    # today's path; a test of discovery installs the fake backend
    # (tests/_fake_fsevents.py) and removes this with monkeypatch.delenv.
    ("CCTALLY_DISCOVERY_MECHANISM", "unavailable"),
):
    os.environ[_name] = _value
# CI / FORCE_COLOR / NO_COLOR are the color inputs of _supports_color_stdout()
# (bin/_lib_fmt.py), which turns ANSI on whenever CI is set. GitHub Actions
# exports CI=true, so an in-process render captured by capsys carried escape
# codes on the public Linux matrix only, never on the LAN runners, and the
# v1.118.0 promotion gate failed on all three legs. Removing them leaves the
# decision to isatty(), which is False under capture, exactly as on the
# runners. A test about color sets the variable it needs with monkeypatch.
# The shell half is deliberately unchanged: its harnesses passed on all three
# legs, and bin/_lib-fixture-harness.sh already pins NO_COLOR=1 on the
# commands it runs.
for _name in ("CODEX_HOME", "ANTIGRAVITY_DATA_DIR", "DO_NOT_TRACK",
              "CCTALLY_DISABLE_TELEMETRY", "CI", "FORCE_COLOR", "NO_COLOR"):
    os.environ.pop(_name, None)

# Two shared speed-ups (#1249): stopping a server waits out one poll, which is
# 0.5 s by default, and starting an HTTP server looks its own address up in
# DNS. A test that patches either one itself still wins.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)
socket.getfqdn = lambda name="": name


_AGENTMEM_TEST_POLICIES = {
    "optional-local",
    "required",
    "hosted-private-unavailable",
}


def _agentmem_policy_error(
    policy: str, agentmem_path: str | None, github_actions: bool
) -> str | None:
    """Return the verification-lane dependency error, if any."""
    if policy not in _AGENTMEM_TEST_POLICIES:
        return (
            f"unsupported CCTALLY_AGENTMEM_TEST_POLICY={policy!r}; "
            f"expected one of {sorted(_AGENTMEM_TEST_POLICIES)}"
        )
    if policy == "required" and agentmem_path is None:
        return (
            "this verification lane requires pinned agentmem, but it is not "
            "on PATH; run bin/cctally-agentmem-dependency provision"
        )
    if policy == "hosted-private-unavailable" and not github_actions:
        return (
            "hosted-private-unavailable is reserved for GitHub Actions lanes "
            "that cannot read the separate private agentmem repository"
        )
    return None


def pytest_sessionstart(session) -> None:
    """Fail before collection when an enforced lane lacks agentmem."""
    policy = os.environ.get("CCTALLY_AGENTMEM_TEST_POLICY", "optional-local")
    error = _agentmem_policy_error(
        policy,
        shutil.which("agentmem"),
        os.environ.get("GITHUB_ACTIONS") == "true",
    )
    if error:
        raise pytest.UsageError(error)
    # Before any test can initialise multiprocessing and cache its temporary
    # directory: on Darwin a root too long for its socket paths sends it to
    # /tmp, which the confined runner kills (#940, spec 6.5).
    problem = _iso.multiprocessing_temp_root_problem()
    if problem:
        raise pytest.UsageError(problem)


def _script_path() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent.parent / "bin" / "cctally"


# bin/cctally is compiled once per process and the code object reused across
# every load_script() call; each call still gets a fresh namespace via exec(),
# preserving isolation. Under pytest-xdist each worker is a fresh Python
# process, so the compile is paid once per worker. Both the cache and the load
# itself live in tests/_script_loader.py since #630 S6 (one implementation, not
# seventy); this module keeps only the path, which several fixtures below read.
#
# THE FIGURES THE OLD COMMENT CITED WERE STALE AND ARE CORRECTED HERE (#529 S4).
# It described a "26K-line script" whose compile() cost ~146 ms and whose exec()
# cost ~16 ms, and claimed the cache cut ~50 s off the suite. Measured on the
# runner: bin/cctally is 3,602 lines and 186 KB, compile() takes 5.4 ms, and a
# warm exec() into a fresh namespace takes 0.2 ms. Nothing comes from a bytecode
# cache either — sys.dont_write_bytecode is True under pytest here and
# bin/__pycache__ does not exist — so a SourceFileLoader load of the same file
# costs 5.7 ms, which is compile plus exec and not a cache read.
_SCRIPT_PATH = _script_path()

# Ensure bin/ is on sys.path so tests can do `import _cctally_core` at the
# top of the file. After 2026-05-22 (issue #84) the 23 in-scope path
# globals live in _cctally_core; tests monkeypatch them via
# ``monkeypatch.setattr(_cctally_core, "X", v)``. The module-top import
# stays stable across ``load_script()`` reloads because the load_script
# preserves ``_cctally_core`` in sys.modules (see note in load_script).
_BIN_DIR = str(_SCRIPT_PATH.parent)
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

# #966(c), spec 4.3: a direct pytest run that inherited the aggregator-owner
# family (an outcome record, a run id) must not hand it to any child; bin/cctally-test-all removes it at its own boundaries.
import _lib_test_generation as _owner_env  # noqa: E402

_owner_env.scrub_owner_env(os.environ)


# Captured at import under the developer's REAL HOME — before any test
# monkeypatches HOME — so the guard below watches the ACTUAL prod log a leaking
# test would pollute, not a per-test fake-HOME path. CCTALLY_DISABLE_DEV_AUTODETECT
# (set above) means an un-redirected _cctally_core resolves APP_DIR to exactly
# this prod layout, so this is the file at risk.
_REAL_PROD_MIGRATION_LOG = (
    pathlib.Path.home() / ".local" / "share" / "cctally" / "logs" / "migration-errors.log"
)

# #1144 S1: no test reads the developer's real Antigravity profile. The
# discovery kernel refuses any root at or below this path (inherited by every
# child process); the account database names the real home, not $HOME.
import pwd as _pwd  # noqa: E402

os.environ["CCTALLY_TEST_FORBID_ANTIGRAVITY_ROOT"] = os.path.realpath(
    os.path.join(_pwd.getpwuid(os.getuid()).pw_dir, ".gemini"))


# --- the fail-closed production-write detector (#529 S4) -------------------
#
# Installed at conftest import, before any test module is collected, because a
# module-level write in a test file would otherwise run unguarded. The audit
# hook cannot be removed once installed, so `install()` is idempotent and later
# calls only rebind the policy it reads.
import _lib_test_isolation as _iso  # noqa: E402  -- bin/ joins sys.path above
import _temp_hygiene as _hyg  # noqa: E402  -- tests/ is on sys.path for conftest imports

_iso.install()
_iso.install_popen_interceptor()
_iso.install_thread_origin_tracker()  # #1110: a late thread's write names its starter
_iso.install_retention_launch_audit()  # #965: the retention arm judges this worker's launches
# #963 spec 5.2: every pytest temp allocation is registered with its owner from
# here on; the guard's hooks are registered in pytest_configure below.
_hyg.install()
import _store_snapshot  # noqa: E402  -- tests/ is on sys.path; keeps PATH and Popen as they are here


def pytest_configure(config):
    """Register the temp hygiene guard's hooks as a global plugin (#963).

    A global plugin, not hooks in this file: pytest calls the fixture hooks for
    a session-scoped fixture through the Session's hook proxy, which leaves out
    this conftest because it sits below the rootdir (see _temp_hygiene.Plugin).

    `xdist_group` is registered here as well as by xdist: the marks
    `_assign_xdist_groups` adds would otherwise be unknown, and warn on every
    grouped item, in a run with `-p no:xdist` (review I3c F11).

    `timeout` is registered for the same reason: pytest-timeout registers it
    when importable, and a plugin-less run must not warn on the few slow
    off-merge-path cases that carry their own budget (#948 T1).
    """
    config.addinivalue_line(
        "markers", "xdist_group(name): run under --dist loadgroup on one xdist worker "
        "with the other items of the same group (tests/conftest.py _assign_xdist_groups)")
    config.addinivalue_line(
        "markers", "timeout(seconds): per-test pytest-timeout budget overriding --timeout")
    _hyg.register(config)


@pytest.fixture(scope="session", autouse=True)
def _isolation_scratch_root(tmp_path_factory):
    """Register the pytest temp base ONCE, not one root per test.

    The interceptor asks whether a child's environment-resolved APP_DIR sits
    beneath a scratch root before deciding to protect it, and that question is
    asked on every launch. Registering per test would grow the list without
    bound and make the answer cost O(tests).
    """
    _iso.register_scratch_root(tmp_path_factory.getbasetemp())
    yield


@pytest.fixture(scope="session", autouse=True)
def _empty_store_inputs(_isolation_scratch_root, tmp_path_factory):
    """Name the directory of this worker's `create_empty_stores` inputs (#1248).

    Session-scoped, so the inputs outlive the test whose setup builds one, and
    under the worker's own base temp, so no two workers share one.
    """
    _store_snapshot.set_input_parent(tmp_path_factory.mktemp("store-inputs"))
    yield
    _store_snapshot.set_input_parent(None)


@pytest.fixture(autouse=True)
def _isolation_detector(request):
    """Attribute writes to the running test.

    Defined FIRST among the autouse fixtures in this file so it sets up first
    and tears down last: a violation caused by another fixture's teardown still
    has to be attributed to this test.

    The ledger is read and the test failed in the temp hygiene plugin's
    pytest_runtest_teardown (tests/_temp_hygiene.py), after EVERY finalizer has
    run, so the result no longer depends on fixture definition order (#963
    spec 5.2). Failing from the ledger rather than from the raised exception is
    the whole point: a test that catches `ProductionWriteBlocked` and returns
    normally is still failed, because the hook recorded the violation before it
    raised.
    """
    node_id = request.node.nodeid
    _iso.set_node_id_getter(lambda: node_id)
    _thread_census(node_id, "at_setup_of", _threads_alive_at_setup_of(node_id))
    yield
    _thread_census(node_id, "outlived", _iso.threads_started_by_test(node_id))


#: The bound of the wait below. Thirty seconds is the estate's load-safe
#: presence backstop (tests/_support_http.PRESENCE_BACKSTOP_SECONDS); the
#: variable exists so the contract's own nested runs need not spend it.
_THREAD_EXIT_WAIT_S = float(os.environ.get("CCTALLY_ISOLATION_THREAD_WAIT_S", "30"))


@pytest.fixture(autouse=True)
def _no_thread_outlives_its_test(request, monkeypatch):
    """Join every thread this test started before its path pins are undone (#1110).

    A thread a test starts and does not join keeps running into the next test
    on the worker. `monkeypatch` undoes `redirect_paths` and the LOG_DIR pin
    at teardown, and `load_script()` evicts every `_cctally_*` sibling, so such
    a thread then resolves the default data directory and writes there (the
    violation lands on a bystander test, or on the session), or re-imports a
    sibling the next test is loading and leaves it partially initialized.

    Requesting `monkeypatch` makes this teardown run BEFORE the shared
    monkeypatch's undo, and a fixture the test requests tears down before this
    one, so the wait happens while pins made through the shared `monkeypatch`,
    or by a fixture the test requests, still hold. It does not hold for a test
    that calls `monkeypatch.undo()` in its body or pins through its own
    `MonkeyPatch`: those pins are already gone, though a late write is still
    charged to the test that started the thread. Defined second among the
    autouse fixtures, it also runs after every later fixture's teardown (the
    W9 timer reset among them). A thread still alive after the bound fails
    THIS test, naming the thread and the stack that started it, so the culprit
    fails rather than a random later test. A thread started by a thread
    inherits its starter's test. Not awaited: a thread started before
    `_isolation_detector` sets this test's node getter, one started after this
    wait, and one whose parent was never stamped.
    """
    yield
    _thread_census(request.node.nodeid, "joined_at_teardown", [
        t for t in _iso.threads_started_by_test(request.node.nodeid)
        if t.name not in _iso.PROCESS_LIFETIME_THREADS])
    survivors = _iso.await_threads_started_by_test(
        request.node.nodeid, _THREAD_EXIT_WAIT_S)
    if survivors:
        pytest.fail(
            "this test left %d thread(s) running %.0fs after its teardown; a "
            "thread that outlives its test writes into the default data directory "
            "once the test's path pins are undone (#1110). Stop and join it:\n  "
            % (len(survivors), _THREAD_EXIT_WAIT_S)
            + "\n  ".join(f"{t.name!r}: {_iso.thread_origin(t)}" for t in survivors),
            pytrace=False)


_CENSUSED_THREADS = weakref.WeakSet()

#: pytest-timeout's per-test Timer under --timeout-method=thread, named
#: "pytest_timeout <nodeid>". It starts before `_isolation_detector` sets the
#: node getter, so it is charged to the previous test, and pytest-timeout
#: cancels and joins it after the test's protocol: it is nobody's leftover.
_PYTEST_TIMEOUT_THREAD_PREFIX = "pytest_timeout"


def _threads_alive_at_setup_of(node_id):
    """Every live non-main thread not charged to ``node_id``: the ones another
    test started, and the unstamped ones, so a leftover the tracker never saw
    shows up too."""
    if not os.environ.get("CCTALLY_ISOLATION_THREAD_CENSUS"):
        return []
    main = threading.main_thread()
    own = set(_iso.threads_started_by_test(node_id))
    return [
        thread for thread in threading.enumerate()
        if thread is not main and thread.is_alive() and thread not in own
    ]


def _thread_census(node_id, phase, threads):
    """#1110 diagnostic, off unless CCTALLY_ISOLATION_THREAD_CENSUS names a
    directory: record every thread `_no_thread_outlives_its_test` had to wait
    for, every thread still alive after its starting test's
    teardown (after every monkeypatch is undone, since this fixture tears
    down last), and once per thread every one still alive when a LATER test
    starts, with the test and stack that started it (an empty origin marks a
    thread the tracker never stamped). pytest-timeout's own timer is left
    out."""
    target = os.environ.get("CCTALLY_ISOLATION_THREAD_CENSUS")
    if not target:
        return
    lines = []
    for thread in threads:
        if thread.name.startswith(_PYTEST_TIMEOUT_THREAD_PREFIX):
            continue
        if phase == "at_setup_of":
            if thread in _CENSUSED_THREADS:
                continue
            _CENSUSED_THREADS.add(thread)
        lines.append(json.dumps({
            phase: node_id, "thread": thread.name,
            "daemon": thread.daemon, "origin": _iso.thread_origin(thread)}))
    if lines:
        os.makedirs(target, exist_ok=True)
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        with open(os.path.join(target, f"{worker}.jsonl"), "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


@pytest.fixture
def collector_off():
    """Only reference counting frees while the test runs (#1104).

    The dashboard never frees a reference cycle that a full collection met,
    so code on its build path must leave none. With the collector off, a weak
    reference to a dropped object is dead only if no cycle holds it.

    The value is a function: the names of a module's functions whose frames an
    error of this test still holds."""
    def tracebacks():
        return [o for o in gc.get_objects() if type(o) is types.TracebackType]

    def held_frames(module):
        held = set()
        for tb in tracebacks():
            frame = None if id(tb) in earlier else tb.tb_frame
            while frame is not None:
                if frame.f_globals.get("__name__") == module:
                    held.add(frame.f_code.co_name)
                frame = frame.f_back
        return held

    was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    # pytest keeps a failed test's traceback.
    earlier = {id(tb): tb for tb in tracebacks()}
    yield held_frames
    if was_enabled:
        gc.enable()


@pytest.fixture
def release_sealed_tmp_path(tmp_path):
    """Release a test's deliberately sealed temporary tree after its assertions (#963).

    Explicit, never autouse: a test that seals real scratch product trees asks
    for it, so the hygiene guard still fails any test that leaves a tree
    undeletable without saying so (spec J2). Requested before the sealing work
    starts, so a capture that fails half way is released too. A refused release
    fails the test.
    """
    yield tmp_path
    _hyg.release_or_fail(tmp_path, "release_sealed_tmp_path")


# --- the agentmem degradation announcement (#529 S6, M4) -------------------
#
# When `agentmem` is absent the run still completes, but it runs a WEAKER
# contract than the remote path does, and D2 requires it to say so: which
# contract ran, and how many tests that cost.
#
# The count is over items carrying the ONE shared gate object, compared by
# IDENTITY. No custom marker is registered, and none may be — pytest.ini records
# that settled decision, and the pre-plan review's marker proposal was rejected
# on that ground.
#
# Aggregation reuses S4's worker-private-ledger plus controller-aggregation
# pattern rather than inventing a second transport: each worker writes its own
# count into its own file under the same per-session directory the isolation
# ledger uses, and the controller — the only process whose exit status the run
# honours — sums them and emits ONE line.
from _agentmem_gate import AGENTMEM_PRESENT, requires_agentmem  # noqa: E402
from _script_loader import load_script_module  # noqa: E402 -- the ONE cctally loader

_AGENTMEM_SKIP_FILE = "agentmem-skips"


def _agentmem_count_path():
    return _iso.state_dir() / _AGENTMEM_SKIP_FILE


def lpt_groups(costs, count, keys):
    """Longest-processing-time-first: a group index below ``count`` for each
    cost, each to the least-loaded group so far (ties to the lower index),
    ordered by descending cost and then by ``keys``, so the answer depends only
    on its inputs."""
    loads = [0.0] * count
    out = [0] * len(costs)
    for index in sorted(range(len(costs)), key=lambda i: (-costs[i], keys[i])):
        group = min(range(count), key=lambda k: (loads[k], k))
        out[index] = group
        loads[group] += costs[index]
    return out


def _assign_xdist_groups(items):
    """Cost-balanced xdist groups for the modules that ask for them (test
    regime reset, session 3).

    A test module that defines ``XDIST_GROUP_COUNT``, ``XDIST_GROUP_PREFIX``
    and ``xdist_case_cost(item)`` has each of its items marked
    ``xdist_group("<prefix>-<k>")``, ``k < XDIST_GROUP_COUNT``, by
    `lpt_groups` over that cost. bin/cctally-test-all runs the pytest phase
    under ``--dist loadgroup``, where one group is one work unit on one
    worker: the module never occupies more than that many workers at once,
    and xdist's default reorder dispatches the large units first.

    Runs from a tryfirst hook because xdist's worker appends ``@<group>`` to
    a grouped item's node id in its own pytest_collection_modifyitems; a mark
    added after that would group nothing. Every worker collects the same
    items, so every worker computes the same assignment. The node id suffix is
    stripped wherever ids are recorded (tests/_pytest_durations_plugin.py and
    the failed-node parser in bin/cctally-test-all)."""
    modules = {}
    for item in items:
        module = getattr(item, "module", None)
        if module is not None and hasattr(module, "XDIST_GROUP_COUNT"):
            modules.setdefault(id(module), (module, []))[1].append(item)
    for module, members in modules.values():
        groups = lpt_groups([float(module.xdist_case_cost(item)) for item in members],
                            module.XDIST_GROUP_COUNT, [item.nodeid for item in members])
        for item, group in zip(members, groups):
            item.add_marker(pytest.mark.xdist_group("%s-%d" % (module.XDIST_GROUP_PREFIX, group)))


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(session, config, items):
    """Assign the declared xdist groups, then record, per worker, how many
    collected items this gate would skip."""
    _assign_xdist_groups(items)
    if AGENTMEM_PRESENT:
        return
    count = 0
    for item in items:
        for mark in item.iter_markers(name="skipif"):
            # Identity, not equality: the point of the single shared object is
            # that "carries THIS gate" is a fact rather than a resemblance.
            if mark is requires_agentmem.mark:
                count += 1
                break
    path = _agentmem_count_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(count), encoding="utf-8")
    except OSError:
        # Instrumentation must never take down the run it is instrumenting.
        # A missing file reads as zero, and the controller says so explicitly.
        pass


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Reset the snapshot-cache accelerators before any fixture of the item.

    #1124 F6: pytest instantiates broader-scoped fixtures before any
    function-scoped autouse fixture of the item, so a module-scoped build
    used to inherit an earlier test's accelerators and money-arithmetic
    watermark. Running here, before
    ``SetupState.setup``, means no fixture inherits them; the autouse
    ``_reset_snapshot_dispatch_state`` still runs the same reset before the
    test body.
    """
    reset_snapshot_cache_test_state()


def _aggregate_agentmem_skips() -> int:
    """The run's count, which is the MAXIMUM across workers rather than the sum.

    Under `pytest -n N` every worker collects the WHOLE estate and only runs its
    share, so each worker's hook sees the same item list and records the same
    number. Summing them would announce N times the real figure — a number that
    is not merely imprecise but false, and false in a way that grows with the
    worker count. The maximum is the count of one complete collection, which is
    what "how many tests this run could not execute" means.
    """
    counts = [0]
    base = _iso.session_dir()
    try:
        children = sorted(base.iterdir())
    except OSError:
        children = []
    seen = set()
    for child in children:
        path = child / _AGENTMEM_SKIP_FILE
        if not path.is_file():
            continue
        seen.add(str(path))
        try:
            counts.append(int(path.read_text(encoding="utf-8").strip() or 0))
        except (OSError, ValueError):
            continue
    own = _agentmem_count_path()
    if own.is_file() and str(own) not in seen:
        try:
            counts.append(int(own.read_text(encoding="utf-8").strip() or 0))
        except (OSError, ValueError):
            pass
    return max(counts)


def _announce_agentmem_contract(session) -> None:
    """One line, from the controller, naming the contract and the cost."""
    policy = os.environ.get("CCTALLY_AGENTMEM_TEST_POLICY", "optional-local")
    if AGENTMEM_PRESENT:
        message = (
            f"agentmem contract: {policy} — agentmem is present, so the "
            f"agentmem-gated tests ran"
        )
    else:
        skipped = _aggregate_agentmem_skips()
        message = (
            f"agentmem contract: {policy} — agentmem is ABSENT, so "
            f"{skipped} agentmem-gated test(s) did not run; this run verified "
            f"less than a run with agentmem present"
        )
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(message)
    else:  # pragma: no cover - only when the terminal plugin is disabled
        print(message, file=sys.stderr)


def _session_violation_message(problems):
    """The controller's session-violation block, as `pytest_sessionfinish`
    prints it.

    Its two headers are a protocol, not incidental wording:
    `bin/_lib_test_evidence.py` recognises exactly these lines
    (SESSION_VIOLATION_HEADERS) to keep the block in the retained failure
    detail (#1109), and tests/test_isolation_contract.py holds the copies in
    agreement. Returns "" for no problems.
    """
    isolation = [p for p in problems if not p.startswith(_hyg.HYGIENE_PREFIX)]
    hygiene = [p for p in problems if p.startswith(_hyg.HYGIENE_PREFIX)]
    blocks = []
    if isolation:
        blocks.append(
            "isolation contract violated after the reporting test finished "
            "(#529 S4):\n  " + "\n  ".join(isolation)
        )
    if hygiene:
        blocks.append(
            "temp hygiene violated outside any single test (#963):\n  "
            + "\n  ".join(hygiene)
        )
    return "\n".join(blocks)


def pytest_sessionfinish(session, exitstatus):
    """Late arrivals fail the SESSION, because their test's report is final.

    A child that writes after its launching test has already been reported
    cannot fail that test. E4 promises that no test PASSES when a covered write
    happens, not that the causing test is always the one that turns red, and
    this is the half of the criterion that difference exists for.

    THE CONTROLLER IS THE ONLY PROCESS WHOSE EXIT STATUS THE RUN HONOURS. Under
    ``pytest -n`` -- which is the configuration the authoritative gate runs, see
    ``bin/cctally-test-all`` phase 3 -- a worker's ``session.exitstatus`` never
    reaches the controller's exit code, measured as ``-n 2`` exiting 0 while
    this hook fired in gw0 and gw1. A worker therefore records what it found and
    returns; the controller reads every worker's ledger and decides the run.
    """
    # Every process: the temp hygiene backstop (#963 spec 5.2) records what no
    # owner checked into this process's own ledger, before the controller reads
    # the ledgers, and each process leaves its timing for the summary line.
    _hyg.session_backstop(session)
    _hyg.write_stats()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        _iso.flush_late_handshake_problems()
        return
    # Controller-only, for the same reason the isolation aggregation is: under
    # `pytest -n` every worker reaches this hook, and announcing from each of
    # them would print the line once per worker instead of once per run.
    _announce_agentmem_contract(session)
    problems = _iso.collect_session_violations()
    if not problems:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    message = _session_violation_message(problems)
    if reporter is not None:
        reporter.write_line(message, red=True)
    else:  # pragma: no cover - only when the terminal plugin is disabled
        print(message, file=sys.stderr)
    session.exitstatus = 1


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """The controller's one temp hygiene summary line (#963; P1 reads it)."""
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        line = _hyg.summary_line()
        if line:
            terminalreporter.write_line(line)


def _migration_log_identity():
    """(mtime_ns, size) of the real prod migration-errors.log, or None if absent."""
    try:
        st = _REAL_PROD_MIGRATION_LOG.stat()
        return (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return None


@pytest.fixture(autouse=True)
def _guard_real_prod_migration_log(tmp_path, monkeypatch):
    """Isolate AND guard the migration-error log for every test (#190).

    PREVENTION. Redirect ``_cctally_core.MIGRATION_ERROR_LOG_PATH`` to a per-test
    tmp file so a migration log write that escapes a test's own path setup lands
    in tmp, not the developer's real prod log. conftest forces
    ``CCTALLY_DISABLE_DEV_AUTODETECT=1`` (above), so an un-redirected
    ``_cctally_core`` otherwise resolves that path to the real
    ``~/.local/share/cctally/logs/migration-errors.log``. ~38 migration tests run
    the dispatcher without redirecting it; a fixture whose ``session_entries``
    predates the ``speed`` column (e.g.
    ``test_cache_001_actually_runs_on_pre_framework_upgrade``) makes cache
    migration 008's ``UPDATE … speed`` fail ``no such column: speed``, and
    ``_log_migration_error`` then writes that fake failure to the developer's
    REAL prod log. The prod statusline renders it as a banner the prod binary
    never clears (it fast-paths an already-applied DB). The sentinel helpers read
    ``_cctally_core.MIGRATION_ERROR_LOG_PATH`` at CALL time, so this setattr is
    honored even by modules already imported; tests that set their OWN log path
    still win (their ``monkeypatch.setattr`` runs after this fixture).

    DETECTION. A test that re-derives the path back to prod mid-run (e.g.
    ``_init_paths_from_env()`` under the real HOME without re-redirecting) would
    escape the setattr above, so ALSO snapshot the real prod log's identity and
    assert it is untouched at teardown — naming any straggler. Run the suite
    serially when bisecting; under pytest-xdist a sibling worker's legitimate
    write could be misattributed.
    """
    import _cctally_core

    monkeypatch.setattr(
        _cctally_core, "MIGRATION_ERROR_LOG_PATH", tmp_path / "migration-errors.log"
    )
    # LOG_DIR too (#529 S4). `_log_migration_error` does
    # `_cctally_core.LOG_DIR.mkdir(parents=True, exist_ok=True)` BEFORE it opens
    # the log path, so pinning only the file left the DIRECTORY unpinned: every
    # test that reached this path created the real ~/.local/share/cctally/logs,
    # and by extension ~/.local/share/cctally. The prevention half of this
    # fixture was therefore incomplete in exactly the way its detection half was
    # never able to see — the identity check watches the log FILE, and creating
    # its parent directory does not change that file.
    #
    # THIS PIN IS WIDER THAN THIS FIXTURE'S NAME. LOG_DIR is not only the
    # migration log's parent: `HOOK_TICK_LOG_DIR` and the update log resolve
    # beside it, and this fixture is autouse, so from here on LOG_DIR is
    # decoupled from APP_DIR for EVERY test rather than only for the ones that
    # touch a migration. Nothing depends on the two agreeing today. What a
    # future reader must not do is write a negative assertion over LOG_DIR in a
    # module that redirects only APP_DIR and read a pass as evidence: it would
    # pass because of this line, not because of the code under test.
    monkeypatch.setattr(_cctally_core, "LOG_DIR", tmp_path / "logs")
    before = _migration_log_identity()
    yield
    after = _migration_log_identity()
    assert after == before, (
        "this test wrote to the developer's REAL prod migration-errors.log "
        f"({_REAL_PROD_MIGRATION_LOG}); a migration log write escaped path "
        "isolation (the autouse redirect was overwritten mid-test — likely a "
        "bare _init_paths_from_env() under the real HOME). Re-redirect "
        "_cctally_core.MIGRATION_ERROR_LOG_PATH to a tmp path after any such "
        "re-init — use the redirect_paths(ns, monkeypatch, tmp_path) helper. "
        f"identity before={before} after={after}"
    )


@pytest.fixture(autouse=True)
def _w9_process_state():
    """#901 W9 (Q14): forget the checkpoint policy module's process state.

    `_lib_wal_checkpoint` keeps, per process, one idle keeper connection per
    armed store, a timer thread and the policies' timing. A pytest worker is
    one process for many tests, so without this reset a keeper (three open
    file descriptors) would outlive every test that armed a store, and one
    test's policy timing would leak into the next.
    """
    yield
    wal = sys.modules.get("_lib_wal_checkpoint")
    if wal is not None:
        wal.reset_policies()


@pytest.fixture(autouse=True)
def _data_dir_gate():
    """#1001: give back the data-folder lock that an entry point run in this
    process took. A program keeps it until it ends, and the next test uses
    another folder."""
    yield
    gate = sys.modules.get("_lib_data_dir")
    if gate is not None:
        gate.release_gate()


@pytest.fixture(autouse=True)
def _bulk_pass_process_state():
    """#1157: forget the high-memory admission point and the bulk
    coordinator, both process-wide. An in-process dashboard enables the
    admission point and installs a coordinator; a pytest worker is one
    process for many tests, so without this reset a later test's launchers
    would queue behind a slot an earlier test still holds."""
    _reset_bulk_pass_process_state()
    yield
    _reset_bulk_pass_process_state()


def _reset_bulk_pass_process_state() -> None:
    bulk = sys.modules.get("_lib_bulk_pass")
    if bulk is not None:
        coordinator = bulk.coordinator()
        if coordinator is not None:
            coordinator.shutdown_fence(10)
        bulk.install_coordinator(None)
        bulk._CAPTURE = None
    admission = sys.modules.get("_lib_child_admission")
    if admission is not None:
        admission._ADMISSION.close()
        admission._ADMISSION = admission.ChildAdmission(enabled=False)
    pacer = sys.modules.get("_lib_cpu_pacer")
    if pacer is not None:
        pacer.set_cancel_check(None)


@pytest.fixture(autouse=True)
def _stats_write_sanction(request):
    """#386: a pytest process is itself a sanctioned stats.db writer.

    `_cctally_store.arm_stats_authorizer` installs a SQLite authorizer on every
    stats connection the store hands out; outside a sanctioned write scope it
    returns `SQLITE_DENY`, and on a dev checkout (which every test run is) a
    denial RAISES. Spec section 3.1's regimes exist to serialize writers ACROSS
    PROCESSES under the multi-agent hook storm. An in-process pytest test has no
    storm and no second writer: it holds the DB alone, and its `open_db()`
    fixtures deliberately hand-construct states — pre-cutover legacy installs,
    orphaned milestones, conflicting journals — that no sanctioned path can
    produce. The fixture IS the serialized writer, so declaring it one is the
    truthful statement, not an exemption.

    **This does not disarm the guard.** The enforcement that matters runs in
    REAL CLI processes, which this fixture never touches:

      - every pytest test that spawns `bin/cctally` as a child. The child is a
        fresh process and inherits `PYTEST_CURRENT_TEST`, so
        `_guard_should_raise()` is True there — including all 24 real-subprocess
        cases in `tests/test_stats_writer_storm_386.py`;
      - `bin/cctally-*-test` shell harnesses that do NOT set
        `CCTALLY_DISABLE_DEV_AUTODETECT`, where `_is_dev_checkout()` is True;
      - a developer invoking `cctally` from the checkout.

    Measured, not assumed: `_is_dev_checkout()` returns False whenever
    `CCTALLY_DISABLE_DEV_AUTODETECT` is set (`bin/_cctally_core.py`), which
    several harness scenarios do — those run the guard in LOG-ONLY mode, and a
    green harness there is NOT evidence that a path is sanctioned. The
    subprocess-from-pytest surface above is the one that actually enforces.

    A module opts out by setting `CCTALLY_STATS_GUARD_LIVE = True` at module
    scope; `tests/test_stats_writer_guard_386.py` does, because its whole
    subject is what happens with no scope held.
    """
    if getattr(request.module, "CCTALLY_STATS_GUARD_LIVE", False):
        yield
        return
    import _cctally_store

    with _cctally_store.stats_write_scope("pytest-in-process"):
        yield


@pytest.fixture(autouse=True)
def _restore_process_timezone():
    """Immunize the whole suite against cross-test timezone leaks.

    Several tests pin a non-UTC host tz with ``monkeypatch.setenv("TZ", ...)``
    followed by ``time.tzset()`` so ``datetime.astimezone()`` observes that
    zone (e.g. test_derive_week_utc_anchor and test_dashboard_period_builders
    use ``America/Los_Angeles``). ``monkeypatch`` restores the TZ *env var* at
    teardown but NOT the process-global libc tz state that ``tzset()`` mutated
    — so the leaked zone persists for every later test sharing the same
    pytest-xdist worker, flipping tz-derived date/bucket boundaries by a day.
    That surfaced on Linux CI as flaky, scheduling-dependent failures in
    test_share_top_projects / test_share_period_resolver / test_project_budget_alerts.
    Snapshot TZ at setup, then re-apply it + re-run tzset() at teardown so libc
    always reverts — independent of which test leaked or monkeypatch's
    finalization order. tzset() is a no-op on the rare non-POSIX host.
    """
    import time

    saved_tz = os.environ.get("TZ")
    try:
        yield
    finally:
        if saved_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved_tz
        if hasattr(time, "tzset"):
            time.tzset()


@pytest.fixture(autouse=True)
def _no_ignored_signal_outlives_its_test():
    """Fail a test that leaves SIGHUP, SIGINT or SIGTERM at SIG_IGN, and undo it.

    An ignored disposition is the one a child inherits across exec, and a bash
    child cannot trap a signal ignored on entry. So a disposition leaked by an
    in-process test silently disarms every later child's trap on that worker.
    In full run 20261022T163749Z-064006cef9dc an in-process gate ``open`` in
    test_session_isolation_native.py left SIGHUP ignored, and the failure
    surfaced 25 minutes later as a SIGHUP test in another module. Failing the
    leaking test points at the leak itself. Restoring the disposition keeps
    the next test unaffected.
    """
    import signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        yield
        return
    watched = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    found = {sig: signal.getsignal(sig) for sig in watched}
    yield
    leaked = [sig for sig in watched
              if found[sig] is not signal.SIG_IGN and signal.getsignal(sig) is signal.SIG_IGN]
    for sig in leaked:
        signal.signal(sig, signal.SIG_DFL if found[sig] is None else found[sig])
    if leaked:
        pytest.fail("this test left %s at SIG_IGN; every later child of this worker would "
                    "inherit it and could not trap it (restored)"
                    % ", ".join(signal.Signals(sig).name for sig in leaked), pytrace=False)


def reset_snapshot_cache_test_state() -> None:
    """Clear the #268 rebuild-cache state that can carry one test's data into another.

    ``_lib_snapshot_cache`` holds several pieces of process-global rebuild state:
    the idle-path ``(signature, snapshot)`` memo, the Group A ``BucketCache`` +
    per-builder watermarks, the ``SessionCache`` + its watermark, the doctor
    payload memo, the weekref-cost, projects-envelope and cache-report caches,
    and the money arithmetic they were filled under. NONE of those signatures
    encode the DB path, so two tests with structurally identical (e.g. empty)
    DBs produce the SAME keys — without this reset a prior test's leftover
    snapshot or cached past-bucket could be served into a later test's first
    ``_tui_build_snapshot`` call, returning stale rows from a different tmp DB.
    Resetting every cache before each test isolates them; a no-op for the vast
    majority of tests that never build a snapshot. (The monotonic generation
    counter is intentionally NOT reset — it bears no cached data, and the
    dispatch-state reset already prevents a stale idle-serve.)

    A run that cannot import the module skips the reset. Once it is imported
    every helper below is required (#1124): a missing helper or one that
    raises fails the test's setup before the watermark is touched, so the
    money-arithmetic guard keeps protecting whatever the failed clear left.
    Called by the ``pytest_runtest_setup`` hook before any fixture of an item
    and again by the ``_reset_snapshot_dispatch_state`` autouse fixture.
    """
    try:
        import _lib_snapshot_cache as _sc  # bin/ is on sys.path (see top)
    except Exception:
        return
    for _name in (
        # #279 S5 F6.3, #1124 F5: the owner-thread tripwire, FIRST. Any test
        # that runs the real locked rebuild body arms it, and an arming that
        # happened on a server request thread that has since exited makes
        # every owner-asserted reset below raise "mutation from non-owner
        # thread". While it was last, those raises were swallowed and the
        # next test started with the previous test's accelerators (#1059 met
        # this and made reset_project_identity_state not owner-asserted). The
        # tests that assert the tripwire stays armed
        # (tests/test_snapshot_cache_owner_thread.py) arm it INSIDE the test,
        # and this reset runs between tests, so they are unaffected.
        "reset_owner_thread",
        "reset_dispatch_state",
        "reset_group_a_state",
        "reset_session_cache_state",
        # Before the identity reset: it can collapse pending Codex forced
        # paths into codex_requalify_all, which the identity reset clears.
        "reset_codex_accounting_cache_state",
        # #888 S2 §5.8: the consumed record and the consumed token live
        # outside the carrier, so no carrier reset clears them; a token an
        # earlier test consumed would otherwise certify a later test's empty
        # carrier. The allocator is not rewound.
        "reset_codex_accounting_consumption_for_tests",
        "reset_doctor_memo",
        # #1124: every root of _snapshot_accelerator_roots() is cleared, so
        # an exact-money test's leftover entries never reach a later test.
        "reset_weekref_cost_state",
        # #271 M4: the projects-envelope week cache, totals and last-seen,
        # plus the current-week accumulator slot (it calls
        # reset_projects_env_current_state).
        "reset_projects_env_state",
        "reset_cache_report_state",
        # #1059: the project-identity registry, sweep deadline and
        # regroup markers. Without this a deadline armed by an earlier
        # test can fall due inside a later one and flip spellings whose
        # scratch directories are gone, so an unrelated build leaves idle.
        "reset_project_identity_state",
    ):
        getattr(_sc, _name)()
    # #888 S2 §5.8: the projected provenance record and the TUI's
    # quota-identity diagnostic latch are process-local too. Only an already
    # loaded module is reset; importing one here would load the CLI's
    # siblings early; a test's stand-in module without the hook is skipped.
    for _module, _hook in (
        ("_cctally_dashboard_sources",
         "reset_codex_projected_provenance_for_tests"),
        ("_cctally_tui", "_tui_reset_quota_identity_diagnostics_for_tests"),
    ):
        _reset = getattr(sys.modules.get(_module), _hook, None)
        if _reset is not None:
            _reset()
    # #1124: only after every clear returned, back to "no accelerator filled
    # yet". Left at an exact-money test's True, a later non-exact test's
    # first guard call clears that test's own seeds (#1123); False
    # would do the same to the next exact-money test.
    _sc._ACCELERATOR_MONEY["exact"] = None


@pytest.fixture(autouse=True)
def _reset_snapshot_dispatch_state():
    """Clear process-global state before each test.

    The ``_lib_snapshot_cache`` part is ``reset_snapshot_cache_test_state``.
    The dashboard-source caches, the milestone-history memo, the read-model
    failed-walk record (#1196) and the owner-attention coalescing map
    (#1210) are reset here, after it, each guarded: the dashboard-source
    caches inside a try, the others only when their module is already
    loaded.
    """
    reset_snapshot_cache_test_state()
    try:
        import _cctally_dashboard_sources as _sources
        _sources.reset_codex_account_scope_cache()
        _sources.reset_codex_quota_observation_cache()
    except Exception:
        pass
    # #1050: the Codex cycle index's process memo. Only an already-loaded
    # module is reset; importing it here would load the CLI's siblings early.
    _mh = sys.modules.get("_cctally_milestone_history")
    if _mh is not None:
        try:
            _mh.reset_codex_cycle_inputs_memo()
        except Exception:
            pass
    # #1196: the failed-walk record is process-wide by design, so a test
    # whose refresh walk failed would otherwise hold that provider degraded
    # in every later test on its worker.
    _serving = sys.modules.get("_cctally_read_model_serving")
    if _serving is not None:
        _serving.forget_failed()
    # #1210: notify_owner drops a notification whose (store, readable,
    # reason, obligations) key already fired within
    # _OWNER_ATTENTION_COALESCE_S (0.25 s), and its timestamp map is
    # process-wide. A test that sent the same notification moments earlier
    # would swallow the next test's, whose callback then sees nothing:
    # test_codex_request_entry_dispositions silenced
    # test_codex_request_on_a_busy_store_reports_busy_pending 0.18 s later
    # whenever tests/test_store_authority_787.py ran whole.
    _core = sys.modules.get("_cctally_core")
    _owner_attention_last = getattr(_core, "_OWNER_ATTENTION_LAST", None)
    if isinstance(_owner_attention_last, dict):
        _owner_attention_last.clear()
    yield


def reset_perf_process_state() -> None:
    """Reset ``_lib_perf``'s process-global state at a test boundary.

    That state is the ``_ENABLED`` flag, this thread's in-flight tree, the two
    stash slots (``_LAST_BACKEND_PERF``, ``_LAST_INGEST_PERF``) and the arming
    mailbox (#583 S1). ``request_enabled`` only records a request, and
    ``apply_pending`` applies it at a later refresh, so a test that ends with an
    unconsumed request (an accepted ``{"enabled": false}`` POST) used to disarm
    the next test's refresh on the same worker (#1083). The mailbox is drained
    with ``apply_pending()`` BEFORE ``set_enabled(False)``, so a request pending
    at the boundary is consumed and then overridden.

    Limit: this covers a request pending when the reset runs. A request made
    after it can only come from a producer that outlived its own test, such as
    a dashboard handler thread that ``stop()`` failed to join, and that test's
    cleanup has then already failed; the reset does not defend against it.
    A no-op when ``_lib_perf`` cannot be imported.
    """
    try:
        import _lib_perf as _perf  # bin/ is on sys.path (see top)
    except Exception:
        return
    # The drain has its own guard, so a failing drain cannot skip the resets
    # below (they never depended on it before #1083).
    try:
        _perf.apply_pending()
    except Exception:
        pass
    try:
        _perf.set_enabled(False)
        _perf.reset_thread()
        _perf._LAST_BACKEND_PERF = None
        _perf._LAST_INGEST_PERF = None
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_perf_state():
    """Isolate the opt-in backend-perf collector (#276) between tests.

    ``_lib_perf`` holds process-global state, among it the module
    ``_ENABLED`` flag and the ``_LAST_BACKEND_PERF`` stash slot. A test that
    enables tracing and builds a snapshot (e.g. ``test_perf_snapshot``) stashes
    a completed ``snapshot`` tree into that slot; without a reset the slot then
    LEAKS into a later same-process test that reads ``last_backend_perf()`` —
    the ``/api/debug/backend`` shape test asserts ``phases is None`` when
    tracing is off, and a leaked stash flips it non-null. (It only survived the
    parallel suite because the two files happened to land on different
    pytest-xdist workers.) ``reset_perf_process_state`` drains the arming
    mailbox, forces the flag off, clears the stash and clears this thread's
    in-flight tree before AND after every test. A no-op for the vast majority
    that never load the module; mirrors ``_reset_snapshot_dispatch_state``.
    """
    reset_perf_process_state()
    yield
    reset_perf_process_state()


@pytest.fixture(autouse=True)
def _reset_frontier_process_state():
    """Isolate the two #769 S6 frontier process globals between tests.

    ``_lib_ingest_frontier`` holds one counter dict and one coordinator
    registry, both keyed by nothing a test owns. The counters accumulate the
    deterministic plan and visit counts a benchmark asserts a tick's SHAPE
    from, so residue quietly inflates a later reading. The coordinator registry
    is the worse of the two: a coordinator holds CONSUMER REGISTRATIONS and
    each consumer's ledger acknowledgement, so an entry left behind by an
    earlier test is exactly the state in which a later one sees a registration
    it never made — a generation that never retires, or a peer acknowledgement
    reconciled against a store that no longer exists.

    The registry is isolated by SUBSTITUTION rather than by a reset function,
    because #769 S6's constraints forbid a production test hook and the module
    had no other reason to expose one. This fixture installs a fresh dict for
    the duration of the test and restores the real registry afterwards, which
    is strictly better than clearing: the real object is never mutated, so its
    identity and its length both survive the test, which is exactly the
    comparison ``tests/_pytest_isolation_plugin.py`` makes over it. The
    counters keep their reset function, which ``bin/cctally-bench`` also calls.

    THE SUBSTITUTION IS A PLAIN SAVE AND RESTORE, NOT ``monkeypatch``, and the
    reason is that ``monkeypatch`` is ONE function-scoped instance shared by
    every fixture and by the test function of an item. A test body that calls
    ``monkeypatch.undo()`` — about fifteen modules in this estate do, among
    them ``test_quota_glue.py``, ``test_stats_perms.py``,
    ``test_artifact_retention_fs.py`` and
    ``test_codex_conversation_normalization.py`` — reverts this fixture's
    substitution along with its own, restoring the REAL coordinator registry
    for the rest of that test. Anything registered afterwards then leaks into
    the next test and is reported against that test rather than against the
    one that wrote it. A plain rebind in a ``try``/``finally`` cannot be undone
    by a test body and keeps the identity-and-length property intact.

    NOTHING HERE IS SWALLOWED. An earlier version wrapped both the import and
    the reset in a bare ``except Exception: pass``, so a renamed or raising
    reset silently stopped isolating anything and the failure resurfaced later
    as a leaked registration reported against an unrelated test — the exact
    failure this fixture exists to prevent. ``bin/`` is on ``sys.path`` from
    the top of this file, so the import cannot fail for any reason a test
    should continue past.
    """
    import _lib_ingest_frontier as _frontier  # bin/ is on sys.path (see top)

    real_registry = _frontier._FRONTIER_GENERATIONS
    _frontier._FRONTIER_GENERATIONS = {}
    _frontier.reset_frontier_counters()
    try:
        yield
    finally:
        _frontier._FRONTIER_GENERATIONS = real_registry
        _frontier.reset_frontier_counters()


def as_process_owner(fn):
    """Wrap ``fn``, a thread or child-process target a test starts, so it
    runs at ``process`` on its own thread (#787 / #861 spec 5.1, D5).

    For a target that stands in for a process owner the test models: a
    concurrent CLI command, writer or hook process, or the CLI main thread
    of a command run off the test thread. A production thread target is never
    wrapped: it establishes its own authority, or raises.
    """
    import functools

    @functools.wraps(fn)
    def owned(*args, **kwargs):
        import _cctally_core
        with _cctally_core.establish_authority("process"):
            return fn(*args, **kwargs)
    return owned


@pytest.fixture(autouse=True)
def _store_authority_process():
    """Plan D5 (#787 / #861 spec 5.1, AD5): each test runs on a test thread
    that holds the `process` authority, as a CLI main thread does.

    Final enforcement makes an unspecified authority raise in every owner
    entry, and a test thread is not a product entry point that establishes
    one. Only this thread receives it: a thread or forked child the test
    starts through a production target still has no authority until its own
    target establishes one (D1, AD16), so a missed owner thread still raises.
    A test that needs no authority runs its body on a fresh thread.
    """
    import _cctally_core

    scope = _cctally_core.establish_authority("process")
    scope.__enter__()
    try:
        yield
    finally:
        scope.__exit__(None, None, None)
        # A test that leaked a narrowed scope must not hand it to the next.
        _cctally_core._STORE_AUTHORITY.set(None)


@pytest.fixture(autouse=True)
def _reset_quota_projection_reconcile_flag():
    """Isolate the #496 S5b per-process quota-projection arming between tests.

    ``_cctally_core.QUOTA_PROJECTION_RECONCILE_ENABLED`` is a PROCESS global,
    deliberately (see `enable_quota_projection_reconciliation`), and
    ``load_script()`` keeps ``_cctally_core`` across reloads so that module — and
    therefore the flag — outlives every test that set it. ``cmd_cache_sync``
    calls the setter for real, so any test exercising `cctally cache-sync` arms
    the whole worker process; a later test asserting that an UNARMED open never
    reads the journal then runs against an armed one and fails. That is not
    hypothetical: `test_an_ordinary_open_never_reads_the_journal_to_reconcile`
    failed exactly this way when `pytest -n`'s default `--dist load` put
    `tests/test_cache_sync_cli.py` on the same worker ahead of it.

    Tests that want the flag on still set it with ``monkeypatch``; this fixture
    only guarantees the starting state.
    """
    import _cctally_core

    saved = _cctally_core.QUOTA_PROJECTION_RECONCILE_ENABLED
    _cctally_core.QUOTA_PROJECTION_RECONCILE_ENABLED = False
    try:
        yield
    finally:
        _cctally_core.QUOTA_PROJECTION_RECONCILE_ENABLED = saved


def load_script():
    """Execute the main script and return its globals dict.

    The dict IS the namespace of a real types.ModuleType registered in
    sys.modules['cctally']. Two facts make this work without behaviour
    change for tests:
      1. exec(code, mod.__dict__) populates the module's namespace from
         the script's globals, and `mod.__dict__ is ns` afterwards.
      2. Attribute lookup on a module reads its __dict__; mutating the
         dict (monkeypatch.setitem(ns, "X", v)) is immediately visible
         as mod.X for siblings that import cctally.

    Net: tests keep their `ns["X"]` / `monkeypatch.setitem(ns, "X", v)`
    patterns AND `import cctally; cctally.X` from sibling lazy modules
    sees the same value. Per-test isolation: each call rebuilds a fresh
    module and re-binds sys.modules['cctally'] (latest call wins).

    Drops cached `_cctally_*.py` sibling modules from sys.modules so
    that when PEP 562 (or the dispatch thunk) next triggers
    `_load_sibling("_cctally_release")`, the sibling re-executes its
    `import cctally` against the FRESH cctally module — not the stale
    instance from the previous test's load_script(). Without this clear,
    `_cctally_release.cctally` remains pinned to the prior module, so
    monkeypatches on the new `cctally.CHANGELOG_PATH` don't propagate
    into MOVED helpers, and tests that monkeypatch real-path constants
    leak writes to the on-disk repo. Spec §5.5 (circular-import safety)
    + §6.0a.

    EXCEPTION: ``_cctally_core`` is the kernel and does NOT
    ``import cctally`` (it uses the call-time ``_cctally()`` accessor),
    so its module-load state is safe across reloads. After 2026-05-22
    (issue #84) the 23 in-scope path globals live in
    ``_cctally_core``; keeping the same instance in sys.modules lets
    tests monkeypatch ``_cctally_core.X`` via a stable module-top
    ``import _cctally_core`` reference without it going stale on the
    next ``load_script()`` call. To preserve the pre-#84 behavior where
    each ``load_script()`` re-derived path constants from the current
    HOME env var, we explicitly call
    ``_cctally_core._init_paths_from_env()`` here. That re-runs the
    same Path.home() / "..." logic against the current env without
    needing a fresh import, so tests doing ``setenv("HOME", tmp) +
    load_script()`` see fresh, HOME-derived path constants — same
    contract as before #84.

    TRAP — patch ordering matters. ``_init_paths_from_env()`` runs at
    the top of EVERY ``load_script()`` call and rebinds every promoted
    global (``APP_DIR``, ``DB_PATH``, ``CLAUDE_SETTINGS_PATH``, etc.)
    from the current ``HOME`` env var. This will CLOBBER any prior
    ``monkeypatch.setattr(_cctally_core, "X", v)`` that ran BEFORE
    ``load_script()``. The correct ordering is ALWAYS:

        ns = load_script()                                        # FIRST
        monkeypatch.setattr(_cctally_core, "X", tmp)              # THEN

    or use the ``redirect_paths(ns, monkeypatch, tmp_path)`` helper
    below which handles ordering correctly. Reversing the order
    silently leaks the patched paths to the host machine — no
    exception, no warning, just stale values from the unpatched
    ``_init_paths_from_env()`` reset.

    Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md §6.0a
    """
    # ONE implementation, in tests/_script_loader.py (#630 S6). Seventy modules
    # hand-rolled this load; the two behaviours documented above are the reason
    # that mattered, and they now live in exactly one place. This function keeps
    # its `dict` return shape, because 369 modules index it as a namespace.
    return load_script_module().__dict__


def make_regroup_tree(root):
    """#1059 fixture tree for project-identity transitions, under ``root``.

    ``mainrepo/`` is a repository (a ``.git`` directory holding ``HEAD``,
    ``objects/`` and ``refs/``) with a worktree ``mainrepo/.worktrees/feature``
    (a ``gitdir:`` ``.git`` file) and ``feature/src``; ``otherrepo/`` is an
    unaffected repository; ``plain/sub/`` has no marker (for a ``git init`` in
    ``plain/``); ``solo/`` is a non-git directory reached through the symlink
    ``links/alias`` (for a same-bucket metadata flip); ``movable/`` is a
    repository with ``movable/sub/`` (for a move). Paths are realpaths, so the
    resolver's normalized spelling of each equals the string returned.
    """
    root = pathlib.Path(os.path.realpath(root))

    def repo(path):
        path.mkdir(parents=True, exist_ok=True)
        git_init(path)
        return path

    main = repo(root / "mainrepo")
    feature = main / ".worktrees" / "feature"
    (feature / "src").mkdir(parents=True)
    (feature / ".git").write_text(
        f"gitdir: {main}/.git/worktrees/feature\n")
    other = repo(root / "otherrepo")
    (root / "plain" / "sub").mkdir(parents=True)
    (root / "solo").mkdir()
    (root / "links").mkdir()
    (root / "links" / "alias").symlink_to(root / "solo")
    movable = repo(root / "movable")
    (movable / "sub").mkdir()
    return types.SimpleNamespace(
        root=root, main=main, feature=feature, other=other,
        plain=root / "plain", plain_sub=root / "plain" / "sub",
        solo=root / "solo", alias=root / "links" / "alias",
        movable=movable, movable_sub=movable / "sub",
    )


def git_init(path):
    """Make ``path`` a repository marker the project walk accepts (#976)."""
    git = pathlib.Path(path) / ".git"
    (git / "objects").mkdir(parents=True, exist_ok=True)
    (git / "refs").mkdir(exist_ok=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")


def remove_worktree(tree):
    """``git worktree remove`` of the fixture's ``feature`` worktree."""
    shutil.rmtree(tree.feature)


def recreate_worktree(tree):
    (tree.feature / "src").mkdir(parents=True)
    (tree.feature / ".git").write_text(
        f"gitdir: {tree.main}/.git/worktrees/feature\n")


def redirect_paths(ns, monkeypatch, tmp_path):
    """Pin the kernel's path constants to a tmp dir.

    After 2026-05-22 (issue #84), the 23 in-scope path constants live
    in bin/_cctally_core.py and `_cctally_core` is the single legal
    monkeypatch target. Every reader (every sibling AND bin/cctally
    itself) goes through `_cctally_core.X` at call time.

    The `ns[X]` MIRROR below is NOT a second patch surface — it just
    keeps `bin/cctally`'s eager re-exports (`cctally.APP_DIR` etc.) in
    sync with the kernel patches, so tests that *read* `ns["X"]` to
    introspect values (e.g. `ns["CONFIG_PATH"].read_text()`) see the
    fixture-redirected paths instead of stale module-load snapshots.
    Tests must STILL patch via `monkeypatch.setattr(_cctally_core,
    "X", v)`; conftest itself is exempt.

    Note: ``CHANGELOG_PATH`` is intentionally NOT redirected. It
    resolves to ``<repo>/CHANGELOG.md`` based on the binary's own
    filesystem location, not HOME — there is no fixture analogue
    inside ``tmp_path`` to point it at, and existing tests that need
    to override it (e.g. tests/test_release_internals.py) do so with
    their own `monkeypatch.setattr(_cctally_core, "CHANGELOG_PATH",
    …)` in the per-test fixture.

    As of the data-globals promotion (2026-05-22, #84), `_cctally_db`
    reads its four path constants
    (``DB_PATH``/``CACHE_DB_PATH``/``LOG_DIR``/``MIGRATION_ERROR_LOG_PATH``)
    via ``_cctally_core.X`` at call time, so the kernel patches above
    propagate directly without a sibling-side re-patch block — the
    previous seed-and-re-patch pair was a vestige of the pre-#84
    bare-name pattern and has been removed.
    """
    share = tmp_path / ".local" / "share" / "cctally"
    share.mkdir(parents=True, exist_ok=True)
    # The data directory cctally creates is private (`ensure_dirs`), and a
    # query session refuses one that is not (#787 / #861 AD20); a store a
    # test builds by hand, without the owner opener, lives in the same
    # directory as in production.
    os.chmod(share, 0o700)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    paths = {
        "APP_DIR": share,
        "LEGACY_APP_DIR": tmp_path / ".local" / "share" / "ccusage-subscription",
        "LOG_DIR": share / "logs",
        "DB_PATH": share / "stats.db",
        "CACHE_DB_PATH": share / "cache.db",
        "CONVERSATIONS_DB_PATH": share / "conversations.db",
        "CACHE_LOCK_PATH": share / "cache.db.lock",
        "CACHE_LOCK_CODEX_PATH": share / "cache.db.codex.lock",
        "CACHE_LOCK_ANTIGRAVITY_PATH": share / "cache.db.antigravity.lock",
        "CACHE_LOCK_MAINTENANCE_PATH": share / "cache.db.maintenance.lock",
        "CONVERSATIONS_LOCK_PATH": share / "conversations.db.lock",
        "CONVERSATIONS_LOCK_CODEX_PATH": share / "conversations.db.codex.lock",
        "CONVERSATIONS_LOCK_MAINTENANCE_PATH": share / "conversations.db.maintenance.lock",
        "STATS_LOCK_MAINTENANCE_PATH": share / "stats.db.maintenance.lock",
        # Append-only observation journal (2026-07-22 DB journal redesign).
        # Pinned so any journal append/ingest a test triggers lands in the
        # per-test tmp APP_DIR, never the developer's real prod journal dir.
        "JOURNAL_DIR": share / "journal",
        "JOURNAL_LOCK_PATH": share / "journal.lock",
        "JOURNAL_INGEST_LOCK_PATH": share / "journal.ingest.lock",
        # Retained-evidence reclamation flock (#496 S6). Pinned for the same
        # reason as the journal locks: every producer takes it, so an unpinned
        # constant would serialize the whole test suite on the developer's real
        # prod lock file.
        "ARTIFACT_RETENTION_LOCK_PATH": share / "artifact-retention.lock",
        # Claude identity file (#341). Pinned so account-attribution reads (the
        # epoch-transition coordinator, record-usage/statusline stamping) hit the
        # per-test fake HOME, never the developer's real ~/.claude.json.
        "CLAUDE_JSON_PATH": tmp_path / ".claude.json",
        # Claude session JSONL root, pinned under the same fake HOME. The
        # constant is derived when the namespace loads, BEFORE this fixture
        # sets HOME, so unpinned it kept the real ~/.claude/projects: a test
        # that seeded a JSONL there (test_block_detail_states[retained]) wrote
        # into the developer's real projects dir, and the hosted Linux matrix
        # (whose HOME is the protected real home) refused it.
        "CLAUDE_PROJECTS_DIR": tmp_path / ".claude" / "projects",
        "CONFIG_LOCK_PATH": share / "config.json.lock",
        "CONFIG_PATH": share / "config.json",
        "MIGRATION_ERROR_LOG_PATH": share / "logs" / "migration-errors.log",
        "HOOK_TICK_LOG_DIR": share / "logs",
        "HOOK_TICK_LOG_PATH": share / "logs" / "hook-tick.log",
        "HOOK_TICK_LOG_ROTATED_PATH": share / "logs" / "hook-tick.log.1",
        "HOOK_TICK_THROTTLE_PATH": share / "hook-tick.last-fetch",
        "HOOK_TICK_THROTTLE_LOCK_PATH": share / "hook-tick.last-fetch.lock",
        # Statusline usage-persistence markers + lock (spec 2026-07-17).
        # Pinned so a persist/backoff write during any test lands in the
        # per-test tmp APP_DIR, never the developer's real prod data dir.
        "STATUSLINE_OBSERVE_MARKER_PATH": share / "statusline-observe.last",
        "STATUSLINE_PERSIST_LOCK_PATH": share / "statusline-persist.lock",
        "STATUSLINE_CANDIDATE_DIR": share / "statusline-candidates",
        "STATUSLINE_SELECTED_PATH": share / "statusline-selected.json",
        "STATUSLINE_TRANSPORT_MARKER_PATH": share / "statusline-transport.last",
        "STATUSLINE_AUTHORITATIVE_7D_PATH": share / "statusline-authoritative-7d.json",
        "STATUSLINE_AUTHORITATIVE_5H_PATH": share / "statusline-authoritative-5h.json",
        # #825/#832 account-bound protocol root and its sidecars; since
        # #797/#823/#840 (spec 4.6 B4) the current root is v2 and v1 is the
        # retired root whose coordination state is legacy spool input; since
        # #1019/#1014 (spec 4.7 C4) the current root is v3 and v2 is retired
        # the same way.
        "STATUSLINE_ACCOUNT_BOUND_V1_DIR": share / "statusline-account-bound-v1",
        "STATUSLINE_ACCOUNT_BOUND_V2_DIR": share / "statusline-account-bound-v2",
        "STATUSLINE_ACCOUNT_BOUND_DIR": share / "statusline-account-bound-v3",
        "LEGACY_SPOOL_BASELINE_PATH": (
            share / "statusline-account-bound-v3" / "legacy-spool-baseline.json"),
        "ACCOUNT_BOUND_CUTOVER_CACHE_PATH": (
            share / "statusline-account-bound-v3" / "cutover-coordinate.json"),
        "ACCOUNT_BOUND_REVISION_CACHE_PATH": (
            share / "statusline-account-bound-v3" / "revision-coordinate.json"),
        "ACCOUNT_BOUND_REVISION3_CACHE_PATH": (
            share / "statusline-account-bound-v3" / "revision3-coordinate.json"),
        "LEGACY_WRITER_EVIDENCE_PATH": (
            share / "statusline-account-bound-v3" / "legacy-writer-evidence.json"),
        # Host-global statusline cache (#529 S4). NOT under share/ — production
        # keeps it in /tmp because the real Claude Code statusline shares it, so
        # the fixture analogue is a per-test tmp file rather than an APP_DIR
        # child. A str, matching the production constant's type.
        "STATUSLINE_OAUTH_CACHE_PATH": str(tmp_path / "statusline-usage-cache.json"),
        "OAUTH_BACKOFF_MARKER_PATH": share / "oauth-backoff.until",
        "OAUTH_BACKOFF_COUNT_PATH": share / "oauth-backoff.count",
        "UPDATE_STATE_PATH": share / "update-state.json",
        "UPDATE_SUPPRESS_PATH": share / "update-suppress.json",
        "UPDATE_LOCK_PATH": share / "update.lock",
        "UPDATE_LOG_PATH": share / "update.log",
        "UPDATE_LOG_ROTATED_PATH": share / "update.log.1",
        "UPDATE_CHECK_LAST_FETCH_PATH": share / "update-check.last-fetch",
        "INSTALL_SUCCESS_RECORD_PATH": share / "install-success.json",
        # Anonymous install-count telemetry markers (spec 2026-07-07). Pinned
        # here so a beat/arm during a test writes install_id + markers to the
        # per-test tmp APP_DIR, never the developer's real prod data dir.
        "TELEMETRY_INSTALL_ID_PATH": share / "install_id",
        "TELEMETRY_LAST_BEAT_PATH": share / "telemetry.last-beat",
        "TELEMETRY_NOTICE_SHOWN_PATH": share / "telemetry.notice-shown",
        "TELEMETRY_FIRST_SEEN_PATH": share / "telemetry.first-seen",
        "PRICING_PACK_PATH": share / "pricing-pack-v1.json",
        "PRICING_UPDATE_STATE_PATH": share / "pricing-update-state.json",
        "PRICING_UPDATE_LAST_FETCH_PATH": share / "pricing-update.last-fetch",
        "PRICING_UPDATE_LOCK_PATH": share / "pricing-update.lock",
        "PRICING_NOTICE_PATH": share / "pricing-notice.json",
        "CLAUDE_SETTINGS_PATH": tmp_path / ".claude" / "settings.json",
    }

    core = sys.modules["_cctally_core"]
    for name, value in paths.items():
        monkeypatch.setattr(core, name, value)
        # Mirror the patch into bin/cctally's namespace so tests that
        # read `ns["X"]` for introspection see the fixture-redirected
        # paths. NOT a second patch target — only the `_cctally_core`
        # patch above propagates to actual readers. This mirror is for
        # test introspection only; per-test `setitem(ns, "<PROMOTED>",
        # …)` from a test_*.py file is still forbidden.
        monkeypatch.setitem(ns, name, value)

    # Note: `_cctally_db` used to require sibling-side re-patching of
    # DB_PATH / CACHE_DB_PATH / LOG_DIR / MIGRATION_ERROR_LOG_PATH
    # because it consumed them via bare-name reads against a seeded
    # `_cctally_db.__dict__`. As of the data-globals promotion
    # (2026-05-22, #84) it reads via `_cctally_core.X` at call time, so
    # the kernel patches above propagate directly — no extra block here.

    (tmp_path / ".claude" / "projects").mkdir(parents=True, exist_ok=True)


#: The persisted ``conversation_sessions`` columns a fresh derivation must
#: reproduce (#1072). ``render_revision`` is a pass counter, not content.
ROLLUP_DERIVED_COLUMNS = (
    "msg_count", "started_utc", "last_activity_utc", "project_label",
    "cost_usd", "cache_rebuild_count", "git_branch", "models_json", "title",
)


def rollup_fresh_mismatches(conn):
    """#1072: every committed ``conversation_sessions`` row that differs from a
    fresh full derivation of the same stores, as ``(session_id, persisted,
    fresh)``.

    ``conn`` must not hold an open transaction: a writer commits its own work,
    and an oracle that committed it would hide a missing commit. Both reads go
    through a separate raw connection (no opener side effects) with cache.db
    attached read-only, so only committed state is compared. The derivation
    writes the staging table inside a transaction this rolls back. A persisted
    ``input_fingerprint`` must be NULL (uncertified) or equal the fresh one."""
    import sqlite3 as _sqlite3

    import _cctally_cache as cache_mod
    import _cctally_core as core_mod
    assert not conn.in_transaction, "writer left an uncommitted transaction"
    cols = ", ".join(ROLLUP_DERIVED_COLUMNS) + ", input_fingerprint"
    conv_path = pathlib.Path(core_mod.CONVERSATIONS_DB_PATH).resolve()
    cache_path = pathlib.Path(core_mod.CACHE_DB_PATH).resolve()
    raw = _sqlite3.connect(conv_path.as_uri(), uri=True)
    try:
        raw.execute("ATTACH DATABASE ? AS cache_db", (cache_path.as_uri() + "?mode=ro",))
        persisted = {row[0]: row[1:] for row in raw.execute(
            f"SELECT session_id, {cols} FROM main.conversation_sessions")}
        try:
            raw.execute("DELETE FROM main.conversation_sessions_staging")
            assert cache_mod._recompute_conversation_sessions(
                raw, None, target="conversation_sessions_staging",
                advance_render_revision=False)
            fresh = {row[0]: row[1:] for row in raw.execute(
                f"SELECT session_id, {cols} FROM main.conversation_sessions_staging")}
        finally:
            raw.rollback()
    finally:
        raw.close()
    out = []
    for sid in sorted(set(persisted) | set(fresh)):
        p, f = persisted.get(sid), fresh.get(sid)
        if (p is None or f is None or p[:-1] != f[:-1]
                or (p[-1] is not None and p[-1] != f[-1])):
            out.append((sid, p, f))
    return out


@pytest.fixture
def doctor_claude_present(monkeypatch, tmp_path):
    """Exercise Claude checks even on a host without Claude installed."""
    from tests._doctor_maintenance_helpers import pin_claude_present
    pin_claude_present(monkeypatch, tmp_path)


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Resolve every HOME-derived path constant under a per-test directory.

    Opt a whole module in with, at module scope::

        pytestmark = pytest.mark.usefixtures("isolated_home")

    This is the narrow pin for the module whose tests call ``load_script()``
    themselves and never take ``tmp_path``. ``redirect_paths`` cannot serve
    them: it patches ``_cctally_core`` attributes, and the very next
    ``load_script()`` re-runs ``_init_paths_from_env()`` and rebinds every one
    of them from the current ``HOME`` — the ordering trap ``load_script``'s own
    docstring describes. Pinning ``HOME`` instead survives an arbitrary number
    of later ``load_script()`` calls, because each of them re-derives from it.

    Introduced by #529 S4, when the write detector caught 19 modules whose
    ``load_config()`` reached ``ensure_dirs()`` and created the maintainer's
    REAL ``~/.local/share/cctally``. Use ``redirect_paths`` instead wherever a
    test already receives ``tmp_path`` and wants the full explicit surface.

    It deliberately does NOT call ``_init_paths_from_env()`` itself. Doing so
    rebinds all 23 constants, which silently destroys a patch an earlier
    fixture already applied — ``TestSelfHealCurrentVersion``'s class-scoped
    autouse fixture pins ``CHANGELOG_PATH`` away from the dev tree, and
    re-deriving put it back, so the issue #42 dev-clone guard short-circuited
    and the test read a stale version. Pinning only the environment leaves
    every existing patch intact and lets the next ``load_script()`` do the
    re-derivation, which is what it already does at its top.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    yield


@pytest.fixture
def isolated_paths(isolated_home):
    """``isolated_home`` plus an immediate re-derivation of the constants.

    Opt in the same way::

        pytestmark = pytest.mark.usefixtures("isolated_paths")

    Use this, and not ``isolated_home``, for a module that loads ``bin/cctally``
    or a sibling through ``SourceFileLoader`` or at module import. Those paths
    never call ``_init_paths_from_env()``, so pinning ``HOME`` alone changes
    nothing: the constants keep whatever values the previous test on this xdist
    worker left behind. That is why the modules needing this were green when run
    alone and red under ``-n 4`` — the difference was which module happened to
    run first on the worker, which is the machine dependence #529 S4 exists to
    remove.

    It re-derives eagerly, which REBINDS all 23 constants and would destroy a
    patch applied earlier in the same test. That is safe only because it runs
    before the test body and before any fixture that patches a path constant;
    where that ordering does not hold, use ``isolated_home`` and let the
    module's own ``load_script()`` do the re-derivation.
    """
    import _cctally_core

    _cctally_core._init_paths_from_env()
    yield


def load_isolated_cctally_module(tmp_path, monkeypatch):
    """Load bin/cctally as a real module under the canonical isolated data dir.

    Shared by the ``*_ns_patch.py`` ``cctally_mod`` fixtures. These fixtures
    patch ``cctally_mod.<X>`` and assert the handler reaches those names via
    the ``_cctally()`` accessor, so they need the module OBJECT (not just the
    globals dict) — but they ALSO need the same ``_cctally_core`` path
    redirection every other test gets.

    Issue #127: the previous bespoke loader only ``setenv("HOME", …)`` and
    relied on ``_cctally_core``'s import-time ``_init_paths_from_env()`` to
    pick up the tmp HOME. That holds ONLY when ``_cctally_core`` is imported
    fresh (test run in isolation). Once any prior test has cached
    ``_cctally_core`` in ``sys.modules`` (every ``load_script()`` user does),
    the bespoke loader skipped re-derivation and the handler read the
    developer's REAL ``~/.local/share/cctally/stats.db`` — intermittently
    failing once that DB held a ``week_reset_events`` row matching the current
    week. Going through ``load_script() + redirect_paths()`` pins
    ``_cctally_core``'s path constants to ``tmp_path`` deterministically,
    independent of import order.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    return sys.modules["cctally"]


@pytest.fixture(scope="session")
def cctally_module():
    """Expose bin/cctally as an attribute-accessible namespace.

    Wraps load_script()'s dict in a SimpleNamespace so unit tests can
    write `cctally_module.add_column_if_missing(...)` instead of dict
    indexing. Reuses the cached compiled code object so this is cheap.
    """
    return types.SimpleNamespace(**load_script())


@pytest.fixture(autouse=True)
def _reset_outline_derivation_cache():
    """Isolate the #463 S4 outline derivation cache between tests.

    ``_lib_codex_conversation_query`` retains up to four ``EventDerivation``
    objects keyed by conversation key for the process lifetime. Nothing has
    collided yet only because the key embeds a per-test ``tmp_path`` hash, so
    two tests that staged the same conversation under one root would cross-
    contaminate — which is a property of the fixtures, not of the cache.
    Mirrors ``_reset_perf_state``: a no-op for every test that never loads the
    module.
    """
    try:
        import _lib_codex_conversation_query as _q  # bin/ is on sys.path
    except Exception:
        _q = None

    def _reset():
        if _q is None:
            return
        try:
            _q.reset_outline_derivation_cache()
        except Exception:
            pass

    _reset()
    yield
    _reset()


# ── #583 S1: the shared bench corpus ──────────────────────────────────────
#
# The mechanisms themselves live in `tests/_shared_corpus.py`, which imports
# neither pytest nor anything from `bin/`, so a separate process can drive the
# copier and prove that it really waits on the build lock. They are re-exported
# here because `from conftest import ...` is how this estate's test modules
# already reach shared test infrastructure.
from _shared_corpus import (  # noqa: E402,F401
    CORPUS_SEED,
    build_private_corpus,
    copy_shared_corpus,
    corpus_lock_path,
    describe_fingerprint_change,
    logical_corpus_fingerprint,
    suspend_corpus_protection,
)


def _load_bench_generator():
    import importlib.machinery
    import importlib.util

    bin_dir = pathlib.Path(__file__).resolve().parents[1] / "bin"
    if str(bin_dir) not in sys.path:
        sys.path.insert(0, str(bin_dir))
    loader = importlib.machinery.SourceFileLoader(
        "build_bench_fixtures", str(bin_dir / "build-bench-fixtures.py"))
    spec = importlib.util.spec_from_loader("build_bench_fixtures", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def corpus_root(tmp_path_factory):
    """One shared bench-corpus root per RUN, in both execution modes.

    Under xdist `getbasetemp()` is `<numbered>/popen-gwN`, so the run's own
    numbered directory is its parent and every worker resolves to the same
    place. Serially there is no worker directory and `getbasetemp()` IS the
    numbered directory. Taking the parent unconditionally was wrong in the
    serial mode reachable through `CCTALLY_PYTEST_JOBS=1`, `CCTALLY_TEST_JOBS=1`
    or a checkout without pytest-xdist: it resolved to `<tmp>/pytest-of-<user>`,
    which pytest never rotates, so the corpus persisted across runs and two
    concurrent runs shared it.
    """
    base = tmp_path_factory.getbasetemp()
    numbered = base.parent if base.name.startswith("popen-gw") else base
    root = numbered / "s1-bench-corpus"
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture(scope="session")
def shared_corpus(corpus_root):
    """Build (or reuse) a bench corpus by scale. FAILS on error; never skips.

    F28 is the worked example of the alternative: a gate that skips when its
    fixture is absent, whose fixture nothing builds, is silently inert forever.

    `build_fixture` now takes its OWN flock, on `build_lock_path(root)`, which
    is a sibling of the corpus root. This fixture's lock is a DIFFERENT file
    (`<corpus_root>/.build-<scale>.lock`), so the two never deadlock — and the
    outer one is still wanted, for a reason the inner one cannot serve. The
    inner lock is taken only AFTER `build_fixture` has re-checked its marker
    and decided to rebuild, so it serialises rebuilds; the outer lock also
    serialises the marker check itself and the `open_fixture_db` reads this
    fixture's callers make immediately afterwards, against a concurrent
    worker's `_clear_previous_corpus`. Without it a reader can open `cache.db`
    in the window between another worker deleting the corpus and rebuilding it.

    A per-test tmp_path would be safe but would discard reuse, so every gate
    would pay a full production ingest. The flock gives one build per scale per
    run instead — the first worker in builds, the rest block briefly and then
    hit the marker.

    `build_fixture_isolated` restores the pinned environment on return;
    `build_fixture` itself deliberately leaves the process pinned.

    Each scale root is registered with the write detector once its build
    completes, so a write into it fails in the process that attempted it and is
    named by that process's own node id. The fingerprint captured alongside is
    only the session-level backstop for the detector's three blind spots — a
    writable `ATTACH`, a native child, and a descriptor opened before the
    protection was installed — and it cannot name a writer, because under xdist
    it would attribute one worker's write to a reader on another.
    """
    import fcntl

    generator = _load_bench_generator()
    built = {}
    fingerprints = {}

    def _build(scale):
        if scale in built:
            return built[scale]
        root = corpus_root / scale
        root.mkdir(parents=True, exist_ok=True)
        with open(corpus_lock_path(corpus_root, scale), "w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                # REBUILD, not refuse (#718). This root is scoped to the
                # pytest numbered directory and only the cheap profiles are
                # built here, so a corpus another tree left behind is simply
                # replaced. A capture refuses instead, because it publishes.
                data_dir = generator.build_fixture_isolated(
                    scale=scale, seed=CORPUS_SEED, root=root,
                    on_mismatch="rebuild")
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        built[scale] = data_dir
        # Baseline BEFORE the root is protected, and the protection last: the
        # build itself writes throughout the root, so registering earlier would
        # fail the very item that built it.
        fingerprints[scale] = (root, logical_corpus_fingerprint(root))
        _iso.add_protected_root(root)
        return data_dir

    yield _build

    problems = []
    for scale, (root, before) in sorted(fingerprints.items()):
        changed = describe_fingerprint_change(
            before, logical_corpus_fingerprint(root))
        # Paired with the `add_protected_root` above, and ordered AFTER the
        # comparison so the fingerprint is still taken with the root guarded.
        _iso.remove_protected_root(root)
        if changed:
            problems.append(
                f"the shared `{scale}` corpus at {root} changed during this "
                "session:\n    " + "\n    ".join(changed[:20]))
    if problems:
        pytest.fail(
            "the write detector's backstop found the shared bench corpus "
            "modified (#741). The detector names the writing test when it can "
            "see the write; this fingerprint fires for the writes it cannot — "
            "a writable ATTACH, a native child process, or a descriptor opened "
            "before the protection was installed.\n" + "\n".join(problems),
            pytrace=False,
        )


@pytest.fixture(scope="session")
def small_corpus(shared_corpus):
    """The built `small` corpus data dir — the larger half of the >=10x pair.

    SHARED, and write-protected. A test that only reads may use it directly; a
    test that writes — a real ingest, a tick, an in-place mutation — must take
    `private_corpus` instead, or the detector fails it by name. Naming does not
    make isolation the default here and no longer claims to: `small_corpus`
    keeps its shared meaning, and D5's protection is what enforces the rule.
    """
    return shared_corpus("small")


@pytest.fixture
def private_corpus(tmp_path):
    """A function-scoped PRIVATE corpus of a scale, BUILT at its own root.

    `private_corpus("small")` returns the corpus's data dir, in the same shape
    `small_corpus` returns for the shared one, so a caller swaps one for the
    other and changes nothing else. Repeated calls for one `(scale, name)`
    inside a single test return the same corpus; a different scale, or the
    same scale under another `name`, gets an independent one, which is what the
    >=10x row-count pair and a test needing two corpora of one scale need. A
    `name` that would put a second scale at a root already built is refused.

    BUILT, not copied (#1099). Every store in a corpus records the absolute
    paths and root keys of the tree it was built in, so a copy of the shared
    corpus named the SHARED tree: its first ingest re-read every file under
    the copy's own identities, doubled the Codex rows and quota history and
    withheld the walk-complete marker, and its snapshots published Codex
    sessions without their project metadata. A build at the private root
    names that root everywhere and refreshes exactly as the shared corpus
    does. It does not touch the shared corpus at all.
    """
    built = {}

    def _build(scale="small", name=None):
        # Memoised by the ROOT the corpus is built at, which is what makes two
        # corpora independent: a name reused for another scale would otherwise
        # reach the same root and be refused by the builder mid-test.
        root = tmp_path / (name or f"private-corpus-{scale}")
        if root in built:
            built_scale, data_dir = built[root]
            if built_scale != scale:
                raise ValueError(
                    f"private_corpus root {root.name!r} already holds the "
                    f"{built_scale!r} corpus; name the {scale!r} one apart")
            return data_dir
        data_dir = build_private_corpus(scale, root)
        built[root] = (scale, data_dir)
        return data_dir

    return _build


# ── #825/#832 account-bound statusline spool helpers ──────────────────────
# The current protocol keeps candidates, transitions and authoritative fences
# under `STATUSLINE_ACCOUNT_BOUND_DIR/accounts/<account_key>/`; the legacy
# flat paths are never written. These helpers locate them for assertions.


def bound_account_dir(ns, account_key="unattributed"):
    return ns["STATUSLINE_ACCOUNT_BOUND_DIR"] / "accounts" / account_key


def bound_tombstone_files(ns, axis, account_key="unattributed"):
    """Every fence file of ``axis`` for one account (any window)."""
    return sorted((bound_account_dir(ns, account_key) / "tombstones").glob(
        f"{axis}-*.json"))


def bound_tombstone(ns, axis, account_key="unattributed"):
    """The single fence document of ``axis`` for one account, or None."""
    import json as _json
    files = bound_tombstone_files(ns, axis, account_key)
    assert len(files) <= 1, files
    return None if not files else _json.loads(files[0].read_text())


def write_bound_candidate(token, *, received_at, seven_day=None, five_hour=None,
                          transcript_path=None):
    """Spool one current candidate bound to the active identity.
    ``seven_day``/``five_hour`` are ``(percent, raw_resets_at)`` pairs. The
    provider-activity witness (#797) is a real capture of
    ``transcript_path`` — with none, the explicit ``no-transcript-path``
    unknown a render without a transcript records."""
    sl = sys.modules["_cctally_statusline"]
    lib = sys.modules["_lib_statusline_candidates"]
    import _lib_provider_activity
    binding = sl._capture_binding()
    assert binding is not None, "the active identity must be stable"
    sl._write_candidate(lib.Candidate(
        token=token, received_at=received_at,
        seven_day=None if seven_day is None else lib.AxisValue(
            float(seven_day[0]), int(seven_day[1])),
        five_hour=None if five_hour is None else lib.AxisValue(
            float(five_hour[0]), int(five_hour[1])),
        binding=binding,
        activity=_lib_provider_activity.capture_activity(
            transcript_path, cache_path=sl._activity_cache_path(token)),
    ))
    return binding
