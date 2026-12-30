"""bin/cctally-test-all, driven for real over a small scratch suite.

Every case runs the real program against a scratch root of stub harnesses and
tiny test files, in a process of its own (it owns signals and child CPU
accounting). The driver changes only what a scratch suite cannot supply: the
root, the serial list, the ceiling, the clock, and a cleanup that fails.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "bin"

DRIVER = r"""
import importlib.machinery, importlib.util, json, pathlib, sys, time, types
opts = json.loads(sys.argv[1])
sys.dont_write_bytecode = True
loader = importlib.machinery.SourceFileLoader("cctally_test_all", opts["program"])
module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(module)
import _lib_test_selection, _lib_test_temp
_lib_test_selection.SERIAL = tuple(opts["serial"])
module.CEILING_CPU_SECONDS = opts["ceiling"]
if opts["cleanup_fails"]:
    _lib_test_temp.remove = lambda path: types.SimpleNamespace(removed=False, refusals=[])
if opts["hold"]:
    module.HOLD = opts["hold"]
clock = (lambda: time.monotonic() * opts["clock_rate"])
sys.exit(module.main(opts["argv"], root=pathlib.Path(opts["root"]), clock=clock))
"""

PASS = "exit 0\n"
ONE_TEST = "def test_one():\n    pass\n"


class Suite:
    def __init__(self, tmp_path, harnesses=None, tests=None):
        self.root = tmp_path / "root"
        self.tmp = tmp_path / "tmp"
        self.outcome_file = tmp_path / "outcome.json"
        (self.root / "bin").mkdir(parents=True)
        (self.root / "tests").mkdir()
        self.tmp.mkdir()
        for name, body in (harnesses or {"alpha": PASS}).items():
            script = self.root / "bin" / ("cctally-%s-test" % name)
            script.write_text("#!/usr/bin/env bash\n" + body)
            script.chmod(0o755)
        for name, body in (tests or {"test_bulk.py": ONE_TEST}).items():
            (self.root / "tests" / name).write_text(body)
        for name in ("_xdist_recovery.py", "_pytest_durations_plugin.py"):
            shutil.copy(REPO / "tests" / name, self.root / "tests" / name)

    def command(self, *argv, env=None, serial=(), ceiling=None, clock_rate=1,
                cleanup_fails=False, hold=None):
        opts = {"program": str(BIN / "cctally-test-all"), "root": str(self.root), "argv": argv,
                "serial": serial, "ceiling": ceiling, "clock_rate": clock_rate,
                "cleanup_fails": cleanup_fails, "hold": hold}
        environ = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "TMPDIR": str(self.tmp),
                   "TZ": "Etc/UTC", "PYTHONPATH": str(BIN),
                   "CCTALLY_OUTER_JOBS": "2", "CCTALLY_INNER_JOBS": "1", "CCTALLY_PYTEST_JOBS": "1",
                   "CCTALLY_TEST_ALL_OUTCOME_FILE": str(self.outcome_file)}
        environ.update(env or {})
        return [sys.executable, "-c", DRIVER, json.dumps(opts)], environ

    def run(self, *argv, **options):
        command, environ = self.command(*argv, **options)
        proc = subprocess.run(command, env=environ, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=100, cwd=self.root)
        return self.result(proc.returncode, proc.stdout)

    def result(self, code, text):
        last = text.rstrip("\n").splitlines()[-1]
        head, _, body = last.partition(" ")
        assert head == "cctally-test-all-outcome:", text
        outcome = json.loads(body)
        assert outcome == json.loads(self.outcome_file.read_text()), text
        assert outcome["exitCode"] == code, text
        return outcome, text

    def leftovers(self):
        return sorted(p.name for p in self.tmp.iterdir() if p.name.startswith("cs."))


def codes(outcome):
    return [(r["code"], r["phase"], r["subject"]) for r in outcome["reasons"]]


def test_a_passing_run_reports_every_harness_and_test_and_all_their_cpu(tmp_path):
    """Detects a pass over work that did not run, and CPU that never reaches
    the total: a harness's own child, and a test inside an xdist worker."""
    burn = "import time\nend = time.process_time() + 0.4\nwhile time.process_time() < end: pass\n"
    suite = Suite(tmp_path, {"alpha": "'%s' - <<'PY'\n%sPY\n" % (sys.executable, burn),
                             "reconcile": PASS, "beta": 'env > "$OLDPWD/env.txt" 2>/dev/null; '
                             'env > "%s"\n' % (tmp_path / "env.txt")},
                  {"test_bulk.py": "import os, pytest\n"
                                   "def test_burn():\n    " + burn.replace("\n", "\n    ") + "\n"
                                   "    assert 'CCTALLY_TEST_ALL_OUTCOME_FILE' not in os.environ\n"
                                   "    assert 'PYTEST_ADDOPTS' not in os.environ\n"
                                   "@pytest.mark.xfail\ndef test_expected():\n    assert 0\n"
                                   "def test_skip():\n    pytest.skip('no')\n",
                   "test_serial.py": ONE_TEST})
    outcome, text = suite.run(serial=["tests/test_serial.py"],
                              env={"PYTEST_ADDOPTS": "-k nothing", "CCTALLY_TEST_RUN_ID": "r"})
    assert outcome["exitCode"] == 0 and outcome["class"] == "passed" and not outcome["reasons"], text
    assert outcome["schemaVersion"] == 2
    assert outcome["coverage"] == {"mode": "complete", "harnesses": 3, "pytest": True}
    assert outcome["workers"] == {"outer": 2, "inner": 1, "pytest": 1}
    assert outcome["pytest"] == {"collected": 4, "passed": 2, "failed": 0, "skipped": 2}, text
    cpu = outcome["cpuSeconds"]
    assert cpu["harness"] >= 0.4 and cpu["bulk"] >= 0.4 and cpu["serial"] > 0, cpu
    assert outcome["weightedCpuSeconds"] == pytest.approx(
        cpu["harness"] / 4 + cpu["bulk"] / 10 + cpu["serial"], abs=0.01)
    assert (outcome["ceilingApplied"], outcome["ceilingSkippedReason"]) == (False, "not set")
    assert outcome["slowest"]["tests"][0][0] == "tests/test_bulk.py::test_burn", outcome
    assert outcome["slowest"]["harnesses"][0][0] == "alpha", outcome
    env = dict(line.split("=", 1) for line in (tmp_path / "env.txt").read_text().splitlines()
               if "=" in line)
    assert "CCTALLY_TEST_ALL_OUTCOME_FILE" not in env and "CCTALLY_TEST_RUN_ID" not in env
    assert env["CCTALLY_TEST_JOBS"] == env["CCTALLY_RELEASE_TEST_JOBS"] == "1"
    assert env["CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF"] == "1"
    details = json.loads((tmp_path / "outcome-tests.json").read_text())
    assert details["harnesses"]["reconcile"][0] == "passed"
    assert details["tests"]["tests/test_serial.py::test_one"][0] == "passed"
    assert suite.leftovers() == []


def test_failures_exit_1_and_name_every_failure(tmp_path):
    """Detects a failing harness, test or collection reported as anything but
    a failure. Each leg must still run after the one before it failed."""
    suite = Suite(tmp_path, {"alpha": "echo 'FAIL case'; exit 1\n", "beta": PASS},
                  {"test_bulk.py": "def test_bad():\n    assert 1 == 2\n",
                   "test_serial.py": "import nonexistent_module\n"})
    outcome, text = suite.run(serial=["tests/test_serial.py"])
    assert outcome["exitCode"] == 1 and outcome["class"] == "failed", text
    assert codes(outcome) == [
        ("harness-failed", "harness", "alpha"),
        ("test-failed", "bulk", "tests/test_bulk.py::test_bad"),
        ("collection-error", "serial", "tests/test_serial.py")], text
    assert suite.leftovers() == []


@pytest.mark.parametrize("body", ["exit 2\n", "kill -KILL $$\n"], ids=["exit-2", "killed"])
def test_a_harness_that_did_not_finish_is_incomplete(tmp_path, body):
    outcome, text = Suite(tmp_path, {"alpha": body}).run()
    assert outcome["exitCode"] == 3 and outcome["class"] == "incomplete", text
    assert codes(outcome) == [("harness-incomplete", "harness", "alpha")], text


def test_a_lost_worker_and_a_test_that_never_ran_are_incomplete(tmp_path):
    """Detects a leg reported green after its worker died (parallel leg) or
    after pytest exited 0 without running everything it collected (serial)."""
    suite = Suite(tmp_path, tests={
        "test_bulk.py": "import os\ndef test_dies():\n    os._exit(9)\ndef test_ok():\n    pass\n",
        "test_serial.py": "import pytest\n"
                          "@pytest.fixture(autouse=True)\n"
                          "def quiet_stop(request):\n    yield\n"
                          "    request.session.shouldstop = 'enough'\n"
                          "def test_first():\n    pass\ndef test_never():\n    pass\n",
        # A stop asked for by a test exits 2; make it look clean.
        "conftest.py": "def pytest_sessionfinish(session):\n"
                       "    if not hasattr(session.config, 'workerinput') and session.shouldstop:\n"
                       "        session.exitstatus = 0\n"})
    outcome, text = suite.run(serial=["tests/test_serial.py"])
    assert outcome["exitCode"] == 3 and outcome["class"] == "incomplete", text
    found = codes(outcome)
    assert ("worker-lost", "bulk", "gw0") in found, text
    assert ("test-not-finished", "bulk", "tests/test_bulk.py::test_dies") in found, text
    assert ("test-not-finished", "serial", "tests/test_serial.py::test_never") in found, text
    assert outcome["pytest"]["failed"] == 0, text


def test_an_interrupted_run_stops_its_harness_and_is_incomplete(tmp_path):
    """Detects an interruption that leaves a harness running, leaves the suite
    directory behind, or passes. The second signal is what cctally-suite-run
    sends while the first is still being handled."""
    pidfile = tmp_path / "pid"
    suite = Suite(tmp_path, {"alpha": 'sleep 60 &\necho $! > "%s"\nwait\n' % pidfile, "beta": PASS})
    command, environ = suite.command()
    proc = subprocess.Popen(command, env=environ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, cwd=suite.root)
    try:
        deadline = time.monotonic() + 30
        while not (pidfile.exists() and pidfile.read_text().strip()):
            assert time.monotonic() < deadline, "the harness never started"
            time.sleep(0.02)
        proc.send_signal(signal.SIGINT)
        proc.send_signal(signal.SIGTERM)
        text = proc.communicate(timeout=60)[0]
    finally:
        proc.kill()
        proc.wait()
    outcome, text = suite.result(proc.returncode, text)
    assert outcome["exitCode"] == 3 and outcome["class"] == "incomplete", text
    assert ("interrupted", "harness", "") in codes(outcome), text
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    assert suite.leftovers() == []


def test_a_failed_cleanup_is_incomplete(tmp_path):
    outcome, text = Suite(tmp_path).run(cleanup_fails=True)
    assert outcome["exitCode"] == 3, text
    assert [c[:2] for c in codes(outcome)] == [("cleanup-failed", "cleanup")], text


@pytest.mark.parametrize("complete, stopped, code, kept", [
    (False, False, "leftover-processes", 1), (True, True, "harness-incomplete", 0),
], ids=["unsettled", "stopped-by-someone-else"])
def test_a_harness_its_holder_could_not_vouch_for_is_incomplete(tmp_path, complete, stopped, code, kept):
    """Detects removing the directory under a process that still writes there,
    and passing a harness that was stopped although this run asked for no stop."""
    hold = tmp_path / "hold.py"
    hold.write_text(
        "import json, os, subprocess, sys\n"
        "rc = subprocess.call(sys.argv[sys.argv.index('--') + 1:])\n"
        "control = sys.argv[sys.argv.index('--control') + 1]\n"
        "json.dump({'rc': rc, 'complete': %r, 'stopped': %r},\n"
        "          open(os.path.join(control, 'status'), 'w'))\n" % (complete, stopped))
    suite = Suite(tmp_path)
    outcome, text = suite.run("--harness", "alpha", hold=str(hold))
    assert outcome["exitCode"] == 3, text
    assert (code, "harness", "alpha") in codes(outcome), text
    assert len(suite.leftovers()) == kept


def test_a_subset_is_never_a_pass(tmp_path):
    suite = Suite(tmp_path, {"alpha": PASS, "beta": "exit 1\n"})
    outcome, text = suite.run("--harness", "alpha")
    assert outcome["exitCode"] == 3 and codes(outcome) == [("subset", "selection", "")], text
    assert outcome["coverage"] == {"mode": "subset", "harnesses": 1, "pytest": False}
    outcome, text = suite.run("--harness", "beta", "--with-pytest")
    assert outcome["exitCode"] == 3 and outcome["pytest"]["passed"] == 1, text
    assert ("harness-failed", "harness", "beta") in codes(outcome), text


@pytest.mark.parametrize("argv, env, says", [
    (["--harness", "nope"], {}, "nope"),
    (["--harness", "alpha", "--harness", "alpha"], {}, "alpha"),
    (["--harness"], {}, "--harness"),
    (["--with-pytest"], {}, "--harness"),
    (["--harness", "alpha"], {"CCTALLY_AUTHORITATIVE_RUN": "1"}, "CCTALLY_AUTHORITATIVE_RUN"),
    ([], {"CCTALLY_OUTER_JOBS": "0"}, "CCTALLY_OUTER_JOBS"),
    ([], {"CCTALLY_REGEN_GOLDENS": ""}, "CCTALLY_REGEN_GOLDENS"),
], ids=["unknown", "duplicate", "no-name", "pytest-alone", "authoritative-subset", "workers",
        "regeneration"])
def test_a_refused_request_starts_nothing(tmp_path, argv, env, says):
    """Detects a run that would test the wrong thing, or rewrite the goldens
    it compares against, and still starts."""
    suite = Suite(tmp_path, {"alpha": 'touch "%s"\n' % (tmp_path / "started")})
    outcome, text = suite.run(*argv, env=env)
    assert outcome["exitCode"] == 2 and outcome["class"] == "usage", text
    assert says in text and not (tmp_path / "started").exists(), text


def test_a_harness_without_its_executable_bit_is_refused(tmp_path):
    """Detects a harness that lost `chmod +x` and silently left the run."""
    suite = Suite(tmp_path, {"alpha": PASS, "beta": PASS})
    (suite.root / "bin" / "cctally-beta-test").chmod(0o644)
    outcome, text = suite.run()
    assert outcome["exitCode"] == 2 and "cctally-beta-test" in text, text


@pytest.mark.skipif(sys.platform != "darwin", reason="the refusal protects a Mac's internal disk")
def test_a_private_checkout_on_a_mac_runs_only_under_the_runner_supervisor(tmp_path):
    """Detects a suite that writes its scratch to a Mac's internal disk."""
    suite = Suite(tmp_path)
    (suite.root / ".mirror-allowlist").write_text("")
    outcome, text = suite.run()
    assert outcome["exitCode"] == 2 and "on this Mac run it as" in text, text
    outcome, text = suite.run("--harness", "alpha", env={"CCTALLY_RUNNER_RUN_DIR": str(tmp_path)})
    assert outcome["exitCode"] == 3, text


def test_a_run_over_the_ceiling_fails_and_names_the_slowest_tests(tmp_path):
    """Detects a suite that outgrew its limit and still passes (#1249)."""
    suite = Suite(tmp_path, tests={"test_bulk.py": "import time\n"
                                   "def test_slow():\n    time.sleep(0.3)\ndef test_quick():\n    pass\n"})
    calibrated = {"CCTALLY_OUTER_JOBS": "4", "CCTALLY_INNER_JOBS": "2", "CCTALLY_PYTEST_JOBS": "10"}
    outcome, text = suite.run(env=calibrated, ceiling=0)
    assert outcome["exitCode"] == 1 and outcome["class"] == "failed", text
    assert codes(outcome) == [("over-ceiling", "ceiling", "")], text
    assert outcome["ceilingApplied"] is True and outcome["ceilingSeconds"] == 0, text
    assert "%.1f" % outcome["weightedCpuSeconds"] in text and "ceiling of 0" in text, text
    named = text.split("ceiling of 0", 1)[1].split("cctally-test-all-outcome:", 1)[0]
    assert named.index("tests/test_bulk.py::test_slow") < named.index("tests/test_bulk.py::test_quick")


@pytest.mark.parametrize("env, reason", [
    ({}, "workers"), ({"CCTALLY_OUTER_JOBS": "4", "CCTALLY_INNER_JOBS": "2", "TZ": "Asia/Tokyo"}, "TZ"),
], ids=["workers", "time-zone"])
def test_an_uncalibrated_run_is_not_judged_by_the_ceiling(tmp_path, env, reason):
    """Its CPU is not comparable, so it can neither pass nor fail the ceiling;
    a run past 20 minutes of elapsed time still says what was slow."""
    if reason == "TZ":
        env = dict(env, CCTALLY_PYTEST_JOBS="10")
    outcome, text = Suite(tmp_path).run(env=env, ceiling=0, clock_rate=10_000)
    assert outcome["exitCode"] == 0 and outcome["ceilingApplied"] is False, text
    assert reason in outcome["ceilingSkippedReason"], text
    assert outcome["wallSeconds"] > 1200 and "warning" in text, text
    assert "tests/test_bulk.py::test_one" in text.split("warning", 1)[1].split(
        "cctally-test-all-outcome:", 1)[0], text


def test_private_text_stays_out_of_hosted_output(tmp_path):
    """Detects a private path, or a parameter value, in a public log or in
    the uploaded extract. The unscrubbed text goes only to the detail file."""
    secret = "/Users/someone/clients/acme-billing/ledger.db"
    suite = Suite(tmp_path, {"alpha": "echo 'FAIL: could not open %s'; exit 1\n" % secret},
                  {"test_bulk.py": "import pytest\n@pytest.mark.parametrize('v', ['acme-billing'])\n"
                                   "def test_bad(v):\n    raise ValueError('%s')\n" % secret})
    export, detail = tmp_path / "export", tmp_path / "detail.txt"
    outcome, text = suite.run(env={"GITHUB_ACTIONS": "true", "CCTALLY_TEST_ALL_EXPORT_DIR": str(export),
                                   "CCTALLY_TEST_ALL_DETAIL_FILE": str(detail)})
    assert outcome["exitCode"] == 1, text
    exported = {p.name: p.read_text() for p in export.iterdir()}
    assert sorted(exported) == ["failure-context.txt", "outcome.json"]
    for public in (text, *exported.values()):
        assert "acme" not in public and "someone" not in public, public
        assert "test_bad" in public and "alpha" in public, public
    assert secret in detail.read_text() and "test_bad[acme-billing]" in detail.read_text()


def test_the_slow_network_defaults_are_replaced_for_every_test():
    """Detects losing the two shared speed-ups of tests/conftest.py: 0.5 s per
    stopped server, and a DNS lookup per server started."""
    import inspect
    import socket
    import socketserver
    assert inspect.signature(socketserver.BaseServer.serve_forever).parameters[
        "poll_interval"].default == 0.01
    assert socket.getfqdn("192.0.2.1") == "192.0.2.1"
