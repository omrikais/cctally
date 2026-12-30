"""One pytest leg's report for bin/cctally-test-all: what was collected, what
ran, and how long each test took.

Loaded with `-p tests._pytest_durations_plugin`; it writes JSON to
CCTALLY_DURATIONS_PATH when the session ends, and does nothing without that
variable or inside an xdist worker (xdist hands `-p` on to its workers, and the
controller receives every worker's reports). A leg killed outright leaves no
file, which the aggregator reads as an incomplete leg.

    {"exitStatus": int, "collected": int,
     "tests": {node id: [outcome, seconds]},   # finished tests only
     "unfinished": [node id],                  # collected, never finished
     "lostWorkers": [worker id], "collectErrors": [node id]}

A test is finished once its teardown is reported. The report xdist invents for
the test a crashed worker was running (phase `???`) finishes nothing, so that
test is `unfinished`: its worker died, so its result is unknown. Outcomes are
pytest's own: an expected failure counts as skipped.
"""
import json
import os

import pytest

_OUT_ENV = "CCTALLY_DURATIONS_PATH"
_RANK = {"passed": 0, "skipped": 1, "failed": 2}


def plain_nodeid(nodeid):
    """``nodeid`` without the ``@<group>`` suffix `--dist loadgroup` adds.

    xdist's own rule: the last ``@`` must follow the last ``]``, and here also
    the last ``::``, so an ``@`` inside a parameter id or a directory is kept."""
    at = nodeid.rfind("@")
    if at > nodeid.rfind("]") and at > nodeid.rfind("::"):
        return nodeid[:at]
    return nodeid


class LegReport:
    def __init__(self, path):
        self.path = path
        self.collected = set()
        self.running = {}      # node id -> [outcome, seconds], until its teardown
        self.tests = {}
        self.lost_workers = []
        self.collect_errors = set()

    def pytest_collection_finish(self, session):
        # Empty on an xdist controller, which collects nothing itself.
        self.collected.update(plain_nodeid(item.nodeid) for item in session.items)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        self.collected.update(map(plain_nodeid, ids))

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        # `keyboard-interrupt` is how xdist reports a worker that stopped in
        # order (a collection error, --maxfail); it lost nothing by itself.
        if error and error != "keyboard-interrupt":
            self.lost_workers.append(node.gateway.id)

    def pytest_collectreport(self, report):
        if report.failed:
            self.collect_errors.add(report.nodeid)

    def pytest_runtest_logreport(self, report):
        if report.when not in ("setup", "call", "teardown"):
            return
        node = plain_nodeid(report.nodeid)
        state = self.running.setdefault(node, ["passed", 0.0])
        state[1] += report.duration
        if _RANK[report.outcome] > _RANK[state[0]]:
            state[0] = report.outcome
        if report.when == "teardown":
            self.tests[node] = [state[0], round(state[1], 3)]

    def pytest_sessionfinish(self, session, exitstatus):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({
                "exitStatus": int(exitstatus),
                "collected": len(self.collected),
                "tests": self.tests,
                "unfinished": sorted(self.collected - set(self.tests)),
                "lostWorkers": self.lost_workers,
                "collectErrors": sorted(self.collect_errors),
            }, handle)


def pytest_configure(config):
    path = os.environ.get(_OUT_ENV)
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(LegReport(path), "cctally-leg-report")
