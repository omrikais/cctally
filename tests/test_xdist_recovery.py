"""A pytest-xdist worker death in a `--dist loadgroup` leg (#1086).

bin/cctally-test-all's bulk leg runs
pytest under `-n N --dist loadgroup` (bin/_lib_test_selection.py `_xdist`).
Under pytest-xdist 3.8.0 a worker death in that mode can strand the leg until
the run's deadline (the replacement or a survivor is handed an all-completed
unit, or holds one item for ever), or end it in an `INTERNALERROR` that loses
the rest of the leg (work assigned to a replacement whose collection has not
registered). tests/_xdist_recovery.py replaces the scheduler and adds an
outcome gate, so every death ends in a bounded, classified outcome.

`test_worker_death_subprocess` drives real nested xdist sessions, built with
the same argv `pytest_legs` gives the bulk leg, because a worker death and
its teardown are process behaviour. Every death it injects is either a
recorded precondition or a handshake with the controller's own records, never
a sleep, and an unmet precondition fails the case.
"""
from __future__ import annotations

import pytest

xdist = pytest.importorskip("xdist")
from xdist.remote import Producer  # noqa: E402
from xdist.scheduler import LoadGroupScheduling  # noqa: E402

from tests import _xdist_recovery as recovery  # noqa: E402

Recovering = recovery.scheduler_class()

# --- in-process cases ------------------------------------------------------
#
# A stand-in config and fake worker nodes drive the scheduler directly. Where a
# case reproduces an upstream defect, the same driver also runs against
# upstream `LoadGroupScheduling` and asserts the defect, so the case is not
# vacuous.


class FakeNode:
    """A worker as the scheduler sees it: it records every index list sent and
    runs them in order (`outstanding`)."""

    def __init__(self, wid, log=None):
        self.gateway = type("Gateway", (), {"id": wid})()
        self.shutting_down = False
        self.sent: list[list[int]] = []
        self.outstanding: list[int] = []
        self._log = log if log is not None else []

    def send_runtest_some(self, indices):
        self.sent.append(list(indices))
        self.outstanding.extend(indices)
        self._log.append(("send", self.gateway.id, list(indices)))

    def shutdown(self):
        self.shutting_down = True
        self._log.append(("shutdown", self.gateway.id))

    def __repr__(self):
        return f"<FakeNode {self.gateway.id}>"


class FakeConfig:
    def __init__(self, numnodes, reorder=True):
        self.option = type("Option", (), {"loadscopereorder": reorder})()
        self._values = {"tx": [f"{numnodes}*popen"], "dist": "loadgroup"}
        self.hook = type("Hook", (), {"pytest_collectreport": staticmethod(lambda report: None)})()

    def getvalue(self, name):
        return self._values[name]


def _singles(n, prefix="s"):
    return [f"tests/test_a.py::test_{prefix}[{i}]" for i in range(n)]


def _group(name, n):
    return [f"tests/test_g.py::test_{name}[{i}]@{name}" for i in range(n)]


def _scheduler(cls, nodes, numnodes=None, reorder=True):
    sched = cls(FakeConfig(numnodes or len(nodes), reorder), Producer("test", enabled=False))
    for node in nodes:
        sched.add_node(node)
    return sched


def _register(sched, nodes, collection):
    for node in nodes:
        sched.add_node_collection(node, collection)


def _give(sched, node, unit):
    """Hand ``node`` a unit as if it had been sent earlier: its pending items
    are outstanding on the node."""
    scope = sched._split_scope(next(iter(unit)))
    sched.assigned_work.setdefault(node, {})[scope] = unit
    collection = sched.registered_collections[node]
    node.outstanding.extend(collection.index(n) for n, done in unit.items() if not done)


def _drain(sched, nodes, limit=10_000):
    """Every live node completes its outstanding items in turn; a node that
    holds nothing after shutdown finishes normally (`worker_workerfinished`)."""
    for _ in range(limit):
        progressed = False
        for node in nodes:
            if node not in sched.assigned_work:
                continue
            if node.outstanding:
                sched.mark_test_complete(node, node.outstanding.pop(0))
                progressed = True
            elif node.shutting_down:
                assert sched.remove_node(node) is None
                progressed = True
        if not progressed:
            return
    raise AssertionError("the simulation did not settle")


def _late_death_state(cls):
    """A dead node that completed ten single units and a group's prefix, died
    running the group's third member with its fourth and a single item
    prefetched; two survivors hold two items each, one unit is queued."""
    singles = _singles(14)
    group = _group("grp", 4)
    extra = "tests/test_extra.py::test_x"
    collection = [*singles, *group, "tests/test_q.py::test_q", extra]
    dead, b, c = FakeNode("gw0"), FakeNode("gw1"), FakeNode("gw2")
    sched = _scheduler(cls, [dead, b, c])
    _register(sched, [dead, b, c], collection)
    sched.collection = list(collection)
    for nid in singles[:10]:
        _give(sched, dead, {nid: True})
    _give(sched, dead, {group[0]: True, group[1]: True, group[2]: False, group[3]: False})
    _give(sched, dead, {singles[10]: False})
    _give(sched, b, {singles[11]: False})
    _give(sched, b, {singles[12]: False})
    _give(sched, c, {singles[13]: False})
    _give(sched, c, {"tests/test_q.py::test_q": False})
    sched.workqueue[extra] = {extra: False}
    dead.outstanding.clear()
    return sched, dead, (b, c), collection, group


def test_late_death_requeues_only_unfinished_units():
    """Detects the stall of a late death (#1086, spec 4.3 item 1): re-queued
    completed units reach the survivors as empty sends, which absorb each one
    into idleness until the run's deadline."""
    sched, dead, live, collection, group = _late_death_state(Recovering)
    crash = sched.remove_node(dead)
    assert crash == group[2]
    # Only units with pending items were re-queued; the completed ones never.
    assert all(not all(unit.values()) for unit in sched.workqueue.values())
    _drain(sched, list(live))
    sends = [indices for node in live for indices in node.sent]
    assert [] not in sends
    sent_ids = [collection[i] for indices in sends for i in indices]
    assert group[2] not in sent_ids, "the crash item ran again"
    assert sorted(sent_ids) == sorted(["tests/test_extra.py::test_x", group[3],
                                       "tests/test_a.py::test_s[10]"])
    assert sched.unfinished_count() == 0 and not sched.assigned_work

    upstream, dead, live, _collection, _group_ids = _late_death_state(LoadGroupScheduling)
    upstream.remove_node(dead)
    _drain(upstream, list(live))
    assert [] in [indices for node in live for indices in node.sent], "upstream defect absent"


def test_group_remainder_moves_whole():
    """Detects a group split across workers, or its completed or crashed
    members sent again, after the group's worker dies mid-group."""
    group = _group("grp", 5)
    collection = [*group, *_singles(2)]
    dead, survivor = FakeNode("gw0"), FakeNode("gw1")
    sched = _scheduler(Recovering, [dead, survivor])
    _register(sched, [dead, survivor], collection)
    sched.collection = list(collection)
    _give(sched, dead, {group[0]: True, group[1]: False, group[2]: False, group[3]: False,
                        group[4]: False})
    _give(sched, survivor, {collection[5]: False})
    dead.outstanding.clear()
    assert sched.remove_node(dead) == group[1]
    remainder = [[collection[i] for i in indices] for indices in survivor.sent]
    assert remainder == [group[2:]]


def _registered_run(cls, nodes, collection):
    sched = _scheduler(cls, nodes)
    _register(sched, nodes, collection)
    sched.schedule()
    return sched


def test_replacement_gets_lookahead():
    """Detects a replacement left holding one item while units stay queued:
    a worker starts an item only once it knows the next one, so it waits for
    ever (spec 4.3 item 2)."""
    collection = _singles(12)
    for cls, expected in ((Recovering, 2), (LoadGroupScheduling, 1)):
        a, b = FakeNode("gw0"), FakeNode("gw1")
        sched = _registered_run(cls, [a, b], collection)
        replacement = FakeNode("gw2")
        sched.add_node(replacement)
        sched.add_node_collection(replacement, collection)
        sched.schedule()
        assert sched.workqueue
        assert sum(len(i) for i in replacement.sent) == expected, cls.__name__


def _second_death_state(cls):
    collection = _singles(20)
    a, b = FakeNode("gw0"), FakeNode("gw1")
    sched = _registered_run(cls, [a, b], collection)
    replacement = FakeNode("gw2")
    sched.add_node(replacement)  # its collection has not registered
    return sched, a, b, replacement


def test_unregistered_node_is_never_assigned():
    """Detects work assigned to a replacement whose collection has not
    registered: upstream raises `KeyError`, an `INTERNALERROR` or a lost unit
    and crash report (spec 4.3 item 3)."""
    sched, a, _b, replacement = _second_death_state(Recovering)
    crash = sched.remove_node(a)
    assert crash == "tests/test_a.py::test_s[0]"
    assert sched.assigned_work[replacement] == {} and replacement.sent == []
    # The dead node's prefetched item is queued again, for the replacement to
    # take once its collection registers.
    assert "tests/test_a.py::test_s[2]" in sched.workqueue

    upstream, a, _b, _replacement = _second_death_state(LoadGroupScheduling)
    with pytest.raises(KeyError):
        upstream.remove_node(a)


class GoneNode(FakeNode):
    """A worker whose process has gone while its death event is still queued:
    execnet refuses every send on the closed channel or broken pipe."""

    def send_runtest_some(self, indices):
        self._log.append(("refused", self.gateway.id, list(indices)))
        raise OSError("cannot send (already closed?)")


@pytest.mark.timeout(10, method="thread")
def test_a_refused_send_leaves_the_death_to_its_own_event():
    """Detects a send to a worker that has gone, before its death event is
    handled, raising `OSError` out of the scheduler: an `INTERNALERROR` that
    loses the rest of the leg, as the double-death `KeyError` did. The unit
    must go back to the queue, so the death is attributed by what the worker
    actually held: its running item, or none (an itemless death)."""
    collection = _singles(20)
    for cls in (Recovering, LoadGroupScheduling):
        a, b = FakeNode("gw0"), FakeNode("gw1")
        sched = _registered_run(cls, [a, b], collection)
        held = {nid for unit in sched.assigned_work[b].values() for nid in unit}
        b.__class__ = GoneNode  # gw1 dies; gw0's death is handled first
        if cls is LoadGroupScheduling:
            with pytest.raises(OSError):
                sched.remove_node(a)
            continue
        assert sched.remove_node(a) == "tests/test_a.py::test_s[0]"
        assert {nid for unit in sched.assigned_work[b].values() for nid in unit} == held
        assert sched.remove_node(b) == "tests/test_a.py::test_s[1]"
        # Every item but the two crash items is queued again; none is lost.
        assert sched.unfinished_count() == 18 and not sched.assigned_work

    # A worker that reports its last item and dies idle stays an itemless
    # death: the refused unit is not charged to it as a crash item.
    a, b = FakeNode("gw0"), FakeNode("gw1")
    sched = _registered_run(Recovering, [a, b], collection)
    queued_before = list(sched.workqueue)
    b.__class__ = GoneNode
    for index in list(b.outstanding):
        sched.mark_test_complete(b, index)
    assert list(sched.workqueue) == queued_before
    assert sched.remove_node(b) is None


def _first_schedule_race(cls):
    """Three originals; gw0 registers and dies before the first schedule, and
    its replacement is still collecting when the other two register. Two units
    for three nodes."""
    collection = _singles(2)
    a, b, c = FakeNode("gw0"), FakeNode("gw1"), FakeNode("gw2")
    sched = _scheduler(cls, [a, b, c])
    sched.add_node_collection(a, collection)
    assert sched.remove_node(a) is None
    replacement = FakeNode("gw3")
    sched.add_node(replacement)
    sched.add_node_collection(b, collection)
    sched.add_node_collection(c, collection)
    assert sched.collection_is_completed
    return sched, replacement, collection


def test_first_schedule_keeps_uncollected_replacement():
    """Detects the first schedule retiring an uncollected replacement, whose
    later collection then fails an assertion (spec 4.3 item 5)."""
    sched, replacement, collection = _first_schedule_race(Recovering)
    sched.schedule()
    assert replacement in sched.assigned_work and not replacement.shutting_down
    assert replacement.sent == []
    sched.add_node_collection(replacement, collection)
    sched.schedule()
    assert replacement.shutting_down  # nothing left to give it

    upstream, replacement, collection = _first_schedule_race(LoadGroupScheduling)
    upstream.schedule()
    assert replacement not in upstream.assigned_work and replacement.shutting_down
    with pytest.raises(AssertionError):
        upstream.add_node_collection(replacement, collection)

    # The set-aside node is restored even when the first schedule raises.
    sched, replacement, _collection = _first_schedule_race(Recovering)

    def boom():
        raise RuntimeError("collection check failed")

    sched._check_nodes_have_same_collection = boom
    with pytest.raises(RuntimeError):
        sched.schedule()
    assert replacement in sched.assigned_work


def test_mismatched_replacement_collection_raises():
    """Detects a replacement with a different collection silently stranding
    the queued work it should take over."""
    collection = _singles(6)
    a, b = FakeNode("gw0"), FakeNode("gw1")
    sched = _registered_run(Recovering, [a, b], collection)
    replacement = FakeNode("gw2")
    sched.add_node(replacement)
    with pytest.raises(RuntimeError) as excinfo:
        sched.add_node_collection(replacement, collection[:-1])
    assert "gw2" in str(excinfo.value) and "#1086" in str(excinfo.value)
    assert replacement not in sched.registered_collections


def _healthy_log(cls):
    log: list = []
    nodes = [FakeNode(f"gw{i}", log) for i in range(3)]
    collection = [*_group("ga", 5), *_singles(7), *_group("gb", 3), *_singles(9, "t"),
                  *_group("gc", 1)]
    sched = _registered_run(cls, nodes, collection)
    _drain(sched, nodes)
    return log, sched


def test_healthy_dispatch_matches_upstream():
    """Detects the corrected scheduler changing a healthy leg's dispatch: the
    lookahead and the first-schedule set-aside must be no-ops when no worker
    dies."""
    recovered, sched = _healthy_log(Recovering)
    upstream, _ = _healthy_log(LoadGroupScheduling)
    assert recovered == upstream
    assert sum(1 for event in recovered if event[0] == "shutdown") == 3
    assert sched.unfinished_count() == 0


class FakeDSession:
    """The parts of xdist's DSession the gate touches; `worker_errordown`
    mirrors 3.8.0's: remove the node, swallow `KeyError`, report a crash item,
    count the death."""

    def __init__(self, sched, max_restart, events=None):
        self.sched = sched
        self.shouldstop = False
        self._failed_nodes_count = 0
        self._max_worker_restart = max_restart
        self.crashes: list[str] = []
        self.events = events if events is not None else []

    def worker_errordown(self, node, error):
        self.events.append(("original", node.gateway.id))
        try:
            crash = self.sched.remove_node(node)
        except KeyError:
            pass
        else:
            if crash:
                self.crashes.append(crash)
        self._failed_nodes_count += 1


class FakeReporter:
    def __init__(self, events):
        self.events = events
        self.lines: list[str] = []

    def short_test_summary(self):
        self.events.append(("summary",))

    def write_line(self, line, **_kw):
        self.lines.append(line)

    def write_sep(self, sep, title="", **_kw):
        self.lines.append(title)


class FakePluginManager:
    def __init__(self, plugins):
        self._plugins = plugins

    def get_plugin(self, name):
        return self._plugins.get(name)


class FakeSessionConfig:
    def __init__(self, plugins, numprocesses=3, dist="loadgroup"):
        self.pluginmanager = FakePluginManager(plugins)
        self.option = type("Option", (), {"numprocesses": numprocesses})()
        self._dist = dist

    def getvalue(self, name):
        assert name == "dist"
        return self._dist


def test_unfinished_count_and_death_attribution():
    """Detects a worker death with no assigned item finishing green (spec 4.3
    item 9), and a normal finish counted as such a death, which would fail
    every healthy leg with exit 3."""
    sched, _dead, _live, _collection, _group_ids = _late_death_state(Recovering)
    # One queued item; pending: the dead node's three, two on each survivor.
    assert sched.unfinished_count() == 1 + 3 + 2 + 2

    # A normal finish: remove_node on an all-completed workload, as
    # worker_workerfinished calls it, records nothing.
    sched, nodes = _finished_state(Recovering)
    gate = recovery.OutcomeGate(config=None)
    dsession = FakeDSession(sched, max_restart=10)
    gate.install(dsession)
    assert sched.remove_node(nodes[0]) is None
    assert gate.itemless_deaths == []
    upstream, nodes = _finished_state(LoadGroupScheduling)
    assert upstream.remove_node(nodes[0]) is None  # the silent green upstream

    # The death wrapper: an empty workload, an all-completed one, an absent
    # node each record the id; a node holding a pending item records nothing.
    sched, nodes = _finished_state(Recovering)
    empty = FakeNode("gw9")
    sched.add_node(empty)
    gate = recovery.OutcomeGate(config=None)
    dsession = FakeDSession(sched, max_restart=10)
    gate.install(dsession)
    dsession.worker_errordown(empty, "crashed")
    dsession.worker_errordown(nodes[0], "crashed")
    dsession.worker_errordown(FakeNode("gw8"), "crashed")  # KeyError swallowed
    assert gate.itemless_deaths == ["gw9", "gw0", "gw8"]
    assert dsession._failed_nodes_count == 3

    sched, dead, _live, _collection, group = _late_death_state(Recovering)
    gate = recovery.OutcomeGate(config=None)
    dsession = FakeDSession(sched, max_restart=10)
    gate.install(dsession)
    dsession.worker_errordown(dead, "crashed")
    assert gate.itemless_deaths == [] and dsession.crashes == [group[2]]


def _finished_state(cls):
    """Two nodes that each completed all they were given."""
    collection = _singles(4)
    nodes = [FakeNode("gw0"), FakeNode("gw1")]
    sched = _scheduler(cls, nodes)
    _register(sched, nodes, collection)
    sched.collection = list(collection)
    _give(sched, nodes[0], {collection[0]: True})
    _give(sched, nodes[0], {collection[1]: True})
    _give(sched, nodes[1], {collection[2]: True})
    return sched, nodes


def test_version_guard(monkeypatch):
    """Detects the plugin running unaudited against another pytest-xdist
    release, whose internals it overrides, instead of failing loudly."""
    monkeypatch.setattr(xdist, "__version__", "3.9.0")
    with pytest.raises(pytest.UsageError) as excinfo:
        recovery.pytest_configure(FakeSessionConfig({}))
    assert "3.9.0" in str(excinfo.value) and recovery.SUPPORTED_XDIST in str(excinfo.value)
    worker = FakeSessionConfig({})
    worker.workerinput = {"workerid": "gw0"}
    for config in (worker, FakeSessionConfig({}, numprocesses=0),
                   FakeSessionConfig({}, dist="load")):
        recovery.pytest_configure(config)
    monkeypatch.setattr(xdist, "__version__", recovery.SUPPORTED_XDIST)
    recovery.pytest_configure(FakeSessionConfig({}))


def _gate_session(max_restart, sched=None):
    events: list = []
    if sched is None:
        sched, _nodes = _finished_state(Recovering)
    dsession = FakeDSession(sched, max_restart, events)
    reporter = FakeReporter(events)
    config = FakeSessionConfig({"dsession": dsession, "terminalreporter": reporter})
    session = type("Session", (), {"config": config})()
    loop = recovery.pytest_runtestloop(session)
    next(loop)  # the gate is installed; xdist's loop would run now
    return loop, dsession, reporter, events


def test_outcome_gate():
    """Detects a leg that exhausts its restart limit draining the survivors'
    held work and ending exit 1 as if complete, a leg that ends with items
    unrun or after an itemless death ending green, and a failure summary
    that is lost (status 3 suppresses pytest's) or written twice."""
    # A death below the limit returns normally.
    loop, dsession, reporter, events = _gate_session(max_restart=1)
    sched = dsession.sched
    node = next(iter(sched.assigned_work))
    pending = FakeNode("gw5")
    sched.add_node(pending)
    sched.registered_collections[pending] = sched.collection
    _give(sched, pending, {sched.collection[3]: False})
    dsession.worker_errordown(pending, "crashed")
    assert events == [("original", "gw5")]

    # The death that exceeds the limit aborts at once, after the original ran,
    # with nothing unrun: summary once, then Exit(3) carrying the reason.
    with pytest.raises(pytest.exit.Exception) as excinfo:
        dsession.worker_errordown(node, "crashed")
    assert events == [("original", "gw5"), ("original", "gw0"), ("summary",)]
    assert excinfo.value.returncode == 3
    assert sched.unfinished_count() == 0
    reason = str(excinfo.value.msg)
    assert reason.startswith("xdist recovery (#1086):") and "2 crashed" in reason
    assert not any(reason in line for line in reporter.lines)

    # An interrupt is not relabelled as exhaustion: a worker that exits with
    # status 2 reaches `worker_errordown` after xdist set `shouldstop`, and the
    # loop must raise its own `Interrupted` (exit 2), not exit 3.
    loop, dsession, reporter, events = _gate_session(max_restart=0)
    dsession.shouldstop = "gw0 received keyboard-interrupt"
    dsession.worker_errordown(next(iter(dsession.sched.assigned_work)), "keyboard-interrupt")
    assert events == [("original", "gw0")]

    # A normal loop end with unfinished items exits 3 naming them.
    loop, dsession, reporter, events = _gate_session(max_restart=10)
    queued = dsession.sched.collection[3]
    dsession.sched.workqueue[queued] = {queued: False}
    with pytest.raises(pytest.exit.Exception) as excinfo:
        loop.send(True)
    assert excinfo.value.returncode == 3 and " 1 item" in excinfo.value.msg
    assert events == [("summary",)]

    # After an itemless death the leg finishes its work, then exits 3.
    loop, dsession, reporter, events = _gate_session(max_restart=10)
    dsession.worker_errordown(next(iter(dsession.sched.assigned_work)), "crashed")
    with pytest.raises(pytest.exit.Exception) as excinfo:
        loop.send(True)
    assert excinfo.value.returncode == 3 and "gw0" in excinfo.value.msg

    # A normal end with neither returns the loop's result.
    loop, dsession, reporter, events = _gate_session(max_restart=10)
    with pytest.raises(StopIteration) as stop:
        loop.send(True)
    assert stop.value.value is True and events == []

    # A loop that raised passes through untouched.
    loop, dsession, reporter, events = _gate_session(max_restart=10)
    boom = KeyboardInterrupt("interrupted")
    with pytest.raises(KeyboardInterrupt) as raised:
        loop.throw(boom)
    assert raised.value is boom and events == []

    # Elsewhere (a worker, another --dist) the hook only yields.
    for config in (FakeSessionConfig({}), FakeSessionConfig({"dsession": object()},
                                                            dist="load")):
        loop = recovery.pytest_runtestloop(type("Session", (), {"config": config})())
        next(loop)
        with pytest.raises(StopIteration):
            loop.send(True)


# --- subprocess cases ------------------------------------------------------
