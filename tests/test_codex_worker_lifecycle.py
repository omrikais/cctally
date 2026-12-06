"""#939 D5: detached Codex worker attempt records.

writeIo's admission hold must not settle while a detached Codex worker is
requested, running, or between stages: such a worker is still doing startup
work, and its gate or lock is momentarily free between identities. Every test
here names the false release (or the permanent hold) it would detect.
"""
import json
import os
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import _lib_codex_worker_lifecycle as lc  # noqa: E402
from conftest import load_script, redirect_paths  # noqa: E402

CMD = "_codex-replay-drain"


class _Alive:
    def __init__(self, *pids):
        self.pids = set(pids)

    def __call__(self, pid):
        return pid in self.pids


def _records(app_dir, command=CMD):
    return sorted((pathlib.Path(app_dir) / "codex-workers").glob(f"{command}.*.json"))


def test_the_three_worker_commands_are_named():
    assert set(lc.WORKER_COMMANDS) == {
        "_codex-replay-drain", "_codex-prune-drain", "_codex-inventory-bootstrap"}
    assert lc.HANDOFF_SECONDS == 120
    assert lc.ATTEMPT_ENV == "CCTALLY_WORKER_ATTEMPT"


def test_a_requested_worker_is_in_progress_only_through_the_handoff(tmp_path):
    """Detects: a spawned child that has not taken any lock yet read as idle
    (a false release), or a child that never started holding forever."""
    attempt = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    assert attempt
    record = json.loads(_records(tmp_path)[0].read_text())
    assert record["requestedAt"] == 1000.0 and record.get("pid") is None
    alive = _Alive()
    assert lc.in_progress(tmp_path, CMD, now=1119.0, pid_alive=alive)
    assert not lc.in_progress(tmp_path, CMD, now=1120.0, pid_alive=alive)
    assert not lc.in_progress(tmp_path, "_codex-prune-drain", now=1001.0,
                              pid_alive=alive)


def _lock_path(app_dir, attempt, command=CMD):
    return pathlib.Path(app_dir) / "codex-workers" / f"{command}.{attempt}.lock"


def _hold(path):
    """Hold ``path``'s flock through a descriptor of this test's own: flock is
    per open file description, so the probe's separate open still sees it."""
    import fcntl
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_a_started_worker_is_in_progress_between_stages_until_it_ends(tmp_path):
    """Detects: a worker between identities (no store lock held) read as idle,
    or an ended worker still holding the hold."""
    attempt = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    lock = lc.mark_started(tmp_path, CMD, attempt, pid=4242, now=1001.0)
    record = json.loads(_records(tmp_path)[0].read_text())
    assert (record["pid"], record["startedAt"]) == (4242, 1001.0)
    # Liveness is the worker's lifetime lock, not its pid.
    assert lc.in_progress(tmp_path, CMD, now=5000.0, pid_alive=_Alive())
    lc.end_attempt(tmp_path, CMD, attempt, lock)
    assert _records(tmp_path) == []
    assert not _lock_path(tmp_path, attempt).exists()
    assert not lc.in_progress(tmp_path, CMD, now=1002.0, pid_alive=_Alive(4242))


def test_a_started_record_whose_lock_is_free_is_dead_even_with_a_live_pid(tmp_path):
    """Detects: a worker killed without its ``finally`` (SIGKILL, logout,
    reboot) whose recorded pid now belongs to an unrelated long-lived process
    holding writeIo's admission forever."""
    attempt = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    lock = lc.mark_started(tmp_path, CMD, attempt, pid=4242, now=1001.0)
    os.close(lock)                      # the worker died; its lock went with it
    assert _records(tmp_path), "the killed worker's record stays behind"
    assert not lc.in_progress(tmp_path, CMD, now=1002.0, pid_alive=_Alive(4242))
    # A missing lock file is dead too; the probe never creates it.
    _lock_path(tmp_path, attempt).unlink()
    assert not lc.in_progress(tmp_path, CMD, now=1002.0, pid_alive=_Alive(4242))
    assert not _lock_path(tmp_path, attempt).exists()


def test_a_started_record_whose_lock_is_held_is_live(tmp_path):
    """Detects: a running worker read as idle because its pid looks dead to
    this process (another pid namespace, a recycled check)."""
    attempt = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    lock = lc.mark_started(tmp_path, CMD, attempt, pid=4242, now=1001.0)
    os.close(lock)
    held = _hold(_lock_path(tmp_path, attempt))
    try:
        assert lc.in_progress(tmp_path, CMD, now=9999.0, pid_alive=_Alive())
    finally:
        os.close(held)
    assert not lc.in_progress(tmp_path, CMD, now=9999.0, pid_alive=_Alive())


def test_an_unstarted_record_counts_only_while_its_spawned_child_lives(tmp_path):
    """Detects: a child that always dies before marking its start keeping a
    young pid-less record (re-spawned every minute) live forever."""
    attempt = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    lc.note_spawned(tmp_path, CMD, attempt, pid=77)
    record = json.loads(_records(tmp_path)[0].read_text())
    assert record["spawnPid"] == 77 and record.get("startedAt") is None
    assert not lc.in_progress(tmp_path, CMD, now=1001.0, pid_alive=_Alive())
    assert lc.in_progress(tmp_path, CMD, now=1119.0, pid_alive=_Alive(77))
    assert not lc.in_progress(tmp_path, CMD, now=1120.0, pid_alive=_Alive(77))


def _wait_until_exited(proc):
    """Until ``proc`` has exited, without reaping it."""
    import subprocess
    import time
    deadline = time.time() + 20
    while True:
        if hasattr(os, "waitid"):
            if os.waitid(os.P_PID, proc.pid,
                         os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                return
        else:
            stat = subprocess.run(["ps", "-o", "stat=", "-p", str(proc.pid)],
                                  capture_output=True, text=True).stdout.strip()
            if not stat or stat.startswith("Z"):
                return
        assert time.time() < deadline, "the child never exited"
        time.sleep(0.05)


@pytest.mark.parametrize("waitid", ["available", "missing"])
def test_an_exited_unreaped_launched_child_is_not_alive(tmp_path, monkeypatch,
                                                         waitid):
    """Detects: ``os.kill(pid, 0)`` answering for the dashboard's own exited,
    not yet reaped child (a zombie), so a child that always dies before
    marking its start keeps admission held, including on a Python without
    ``os.waitid`` (macOS 3.11 and 3.12, #939 R8-04); and a probe that takes
    the child's exit status away from its handle (R7-03)."""
    import subprocess
    import time
    now = time.time()
    attempt = lc.begin_attempt(tmp_path, CMD, now=now)
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    lc.remember_launch(proc, attempt=attempt)
    lc.note_spawned(tmp_path, CMD, attempt, pid=proc.pid)
    _wait_until_exited(proc)
    if waitid == "missing":
        monkeypatch.delattr(os, "waitid", raising=False)
    try:
        assert not lc.in_progress(tmp_path, CMD, now=now + 1)
    finally:
        assert proc.wait() == 3          # the owner still collects its status


def test_probing_a_child_it_did_not_launch_keeps_its_exit_status(tmp_path):
    """Detects: the liveness probe reaping another child of the process that
    reused a recorded pid, taking its exit status from its real owner
    (#939 R7-03)."""
    import subprocess
    import time
    proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    _wait_until_exited(proc)
    now = time.time()
    attempt = lc.begin_attempt(tmp_path, CMD, now=now)
    lc.note_spawned(tmp_path, CMD, attempt, pid=proc.pid)
    try:
        alive = lc.in_progress(tmp_path, CMD, now=now + 1)
        if hasattr(os, "waitid"):
            assert not alive
    finally:
        assert proc.wait() == 3


def test_a_retained_launch_answers_only_for_its_own_attempt(tmp_path):
    """Detects: a retained handle of this process's exited launch answering
    for another attempt whose child reused its pid (another cctally process's
    worker still in its handoff), so a live handoff stops blocking admission
    (#939 R9-02)."""
    class Exited:
        pid = os.getpid()               # a pid `kill(pid, 0)` answers for

        def poll(self):
            return 3

    now = 1000.0
    ours = lc.begin_attempt(tmp_path, CMD, now=now)
    lc.remember_launch(Exited(), attempt=ours)
    lc.note_spawned(tmp_path, CMD, ours, pid=os.getpid())
    assert not lc.in_progress(tmp_path, CMD, now=now + 1)
    theirs = lc.begin_attempt(tmp_path, CMD, now=now + 2)
    lc.note_spawned(tmp_path, CMD, theirs, pid=os.getpid())
    assert lc.in_progress(tmp_path, CMD, now=now + 3)


def test_noting_the_spawn_never_clobbers_a_started_record(tmp_path):
    """Detects: the spawner's late ``spawnPid`` write erasing the child's
    ``startedAt`` (a lost update), so a running worker expires after the
    handoff."""
    attempt = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    lock = lc.mark_started(tmp_path, CMD, attempt, pid=4242, now=1000.5)
    lc.note_spawned(tmp_path, CMD, attempt, pid=4242)
    record = json.loads(_records(tmp_path)[0].read_text())
    assert record["startedAt"] == 1000.5
    lc.end_attempt(tmp_path, CMD, attempt, lock)
    lc.note_spawned(tmp_path, CMD, attempt, pid=4242)    # after the end
    assert _records(tmp_path) == []
    assert not _lock_path(tmp_path, attempt).exists()


def test_one_attempts_end_never_retires_another(tmp_path):
    """Detects: a second worker that lost the command's lock and exited
    removing the first, still running, worker's record."""
    first = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    first_lock = lc.mark_started(tmp_path, CMD, first, pid=11, now=1000.5)
    second = lc.begin_attempt(tmp_path, CMD, now=1001.0)
    second_lock = lc.mark_started(tmp_path, CMD, second, pid=12, now=1001.5)
    lc.end_attempt(tmp_path, CMD, second, second_lock)
    assert lc.in_progress(tmp_path, CMD, now=5000.0, pid_alive=_Alive())
    assert _lock_path(tmp_path, first).exists()
    lc.end_attempt(tmp_path, CMD, first, first_lock)
    assert not lc.in_progress(tmp_path, CMD, now=5001.0, pid_alive=_Alive(11))


def test_the_next_request_removes_only_stale_records(tmp_path):
    """Detects: records of dead or never-started workers accumulating, or a
    live worker's record removed by the next spawner."""
    dead = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    os.close(lc.mark_started(tmp_path, CMD, dead, pid=20, now=1000.0))
    live = lc.begin_attempt(tmp_path, CMD, now=1000.0)
    live_lock = lc.mark_started(tmp_path, CMD, live, pid=21, now=1000.0)
    lc.begin_attempt(tmp_path, CMD, now=1000.0)           # never starts
    fresh = lc.begin_attempt(tmp_path, CMD, now=1200.0)
    names = {p.name for p in _records(tmp_path)}
    assert names == {f"{CMD}.{live}.json", f"{CMD}.{fresh}.json"}
    assert not _lock_path(tmp_path, dead).exists()
    assert _lock_path(tmp_path, live).exists()
    lc.end_attempt(tmp_path, CMD, live, live_lock)


def test_filesystem_errors_are_never_fatal(tmp_path):
    """Detects: an unwritable data directory crashing a spawner or a worker."""
    blocker = tmp_path / "codex-workers"
    blocker.write_text("not a directory")
    assert lc.begin_attempt(tmp_path, CMD, now=1.0) is None
    lock = lc.mark_started(tmp_path, CMD, "abc", pid=1, now=1.0)
    lc.note_spawned(tmp_path, CMD, "abc", pid=1)
    lc.end_attempt(tmp_path, CMD, "abc", lock)
    assert not lc.in_progress(tmp_path, CMD, now=1.0, pid_alive=_Alive())


# ── the spawn sites and the worker entry points ─────────────────────────────

@pytest.fixture
def ns(tmp_path, monkeypatch):
    namespace = load_script()
    redirect_paths(namespace, monkeypatch, tmp_path)
    return namespace


def _app_dir():
    return pathlib.Path(sys.modules["_cctally_core"].APP_DIR)


def _spawn_spy(monkeypatch, *, ok=True):
    update = sys.modules["_cctally_update"]
    seen = []

    def spawn(command):
        records = [json.loads(p.read_text()) for p in _records(_app_dir(), command)]
        seen.append((command, dict(update.detached_env_current()), records))
        return ok

    monkeypatch.setattr(update, "_spawn_detached", spawn)
    return seen


@pytest.mark.parametrize("command", [
    "_codex-replay-drain", "_codex-prune-drain", "_codex-inventory-bootstrap"])
def test_each_spawn_site_begins_an_attempt_and_passes_its_id(
        ns, monkeypatch, command):
    """Detects: a worker spawned with no attempt record (writeIo settles while
    it runs), or a record whose id the child never receives."""
    cache = sys.modules["_cctally_cache"]
    seen = _spawn_spy(monkeypatch)
    assert cache._request_codex_drain_worker(command) == "spawned"
    ((spawned, env, records),) = seen
    assert spawned == command
    assert [r["attempt"] for r in records] == [env[lc.ATTEMPT_ENV]]
    assert lc.in_progress(_app_dir(), command, now=records[0]["requestedAt"] + 1)
    # A throttled request spawns nothing and writes nothing.
    before = _records(_app_dir(), command)
    assert cache._request_codex_drain_worker(command) == "throttled"
    assert len(seen) == 1 and _records(_app_dir(), command) == before


def test_the_spawner_records_the_childs_pid_with_the_merged_environment(
        ns, monkeypatch):
    """Detects: a spawned child's pid never reaching its attempt record (a
    child that dies before marking its start then counts for the whole
    handoff, on every re-spawn), or a launch that drops the parent's
    environment while passing the attempt id."""
    cache = sys.modules["_cctally_cache"]
    update = sys.modules["_cctally_update"]
    seen = {}

    class FakePopen:
        # A pid that `kill(pid, 0)` answers for, whose handle says it exited:
        # only the retained launch handle can tell (#939 R8-04).
        def __init__(self, argv, **kwargs):
            seen["env"] = kwargs.get("env")
            self.pid = os.getpid()

        def poll(self):
            return 3

    monkeypatch.setattr(update.subprocess, "Popen", FakePopen)
    monkeypatch.setenv("CCTALLY_939_PROBE", "kept")
    assert cache._request_codex_drain_worker("_codex-prune-drain") == "spawned"
    (record,) = [json.loads(p.read_text())
                 for p in _records(_app_dir(), "_codex-prune-drain")]
    assert record["spawnPid"] == os.getpid()
    assert not lc.in_progress(_app_dir(), "_codex-prune-drain",
                              now=record["requestedAt"] + 1)
    assert seen["env"][lc.ATTEMPT_ENV] == record["attempt"]
    assert seen["env"]["CCTALLY_939_PROBE"] == "kept"


def test_a_failed_spawn_ends_its_attempt(ns, monkeypatch):
    """Detects: a spawn that never happened holding admission for the whole
    handoff window."""
    cache = sys.modules["_cctally_cache"]
    _spawn_spy(monkeypatch, ok=False)
    assert cache._request_codex_drain_worker("_codex-prune-drain") == "failed"
    assert _records(_app_dir(), "_codex-prune-drain") == []


@pytest.mark.parametrize("command,entry,body", [
    ("_codex-replay-drain", "cmd_codex_replay_drain_internal",
     "_cmd_codex_replay_drain_body"),
    ("_codex-prune-drain", "cmd_codex_prune_drain_internal",
     "_cmd_codex_prune_drain_body"),
    ("_codex-inventory-bootstrap", "cmd_codex_inventory_bootstrap_internal",
     "_cmd_codex_inventory_bootstrap_body"),
])
@pytest.mark.parametrize("outcome", ["returns", "raises"])
def test_each_worker_marks_started_first_and_ends_its_attempt(
        ns, monkeypatch, command, entry, body, outcome):
    """Detects: a worker that does its work before marking itself started (a
    requested-then-expired record reads idle while it runs), or one that leaves
    its record behind on an exception."""
    cache = sys.modules["_cctally_cache"]
    attempt = lc.begin_attempt(_app_dir(), command, now=1.0)
    monkeypatch.setenv(lc.ATTEMPT_ENV, attempt)
    observed = {}

    def fake_body(_args):
        (record,) = [json.loads(p.read_text())
                     for p in _records(_app_dir(), command)]
        observed["record"] = record
        observed["env"] = os.environ.get(lc.ATTEMPT_ENV)
        observed["locked"] = lc.in_progress(
            _app_dir(), command, now=1e12, pid_alive=_Alive())
        if outcome == "raises":
            raise RuntimeError("injected")
        return 0

    monkeypatch.setattr(cache, body, fake_body)
    if outcome == "raises":
        with pytest.raises(RuntimeError):
            getattr(cache, entry)(None)
    else:
        assert getattr(cache, entry)(None) == 0
    assert observed["record"]["pid"] == os.getpid()
    assert observed["record"]["startedAt"] is not None
    assert observed["env"] is None, "a grandchild must not inherit the attempt"
    assert observed["locked"], "the worker holds its lifetime lock while it runs"
    assert _records(_app_dir(), command) == []
    assert list((_app_dir() / "codex-workers").glob("*.lock")) == []


# ═══ #1157: the `_bulk-pass` child, its coordinator, fences and capture ═══
#
# Every test names the failure it detects: a partial commit certified, a
# duplicate pass, two high-memory children overlapping, an orphaned child or
# grandchild, or a blocked request.

import fcntl  # noqa: E402
import signal  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import _lib_bulk_pass as bp  # noqa: E402
import _lib_child_admission as ca  # noqa: E402

OPS = pathlib.Path(__file__).resolve().parent / "_bulk_pass_ops.py"
BUILD = bp.build_identity(bp.BIN_DIR)


@pytest.fixture
def bulk(tmp_path, monkeypatch):
    """A loaded cctally with redirected paths, the test operations seam, a
    fresh enabled admission point and a coordinator over the real bin/."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv(bp.TEST_OPERATIONS_ENV, str(OPS))
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    adm = ca.ChildAdmission(enabled=True, claim_s=0.2, ticket_ttl_s=5.0)
    monkeypatch.setattr(ca, "_ADMISSION", adm)
    made = []

    def coordinator(**kwargs):
        kwargs.setdefault("build", BUILD)
        coord = bp.BulkCoordinator(admission=adm, bin_dir=bp.BIN_DIR,
                                   **kwargs)
        made.append(coord)
        return coord
    yield ns, adm, coordinator
    for coord in made:
        coord.shutdown_fence(10)
    adm.close()


def _request(mode, *, identities=(), build=BUILD, wait="unbounded", **args):
    data_dir, roots, claude = bp.current_paths()
    return bp.BulkRequest(
        operation="codex-accounting", args={"mode": mode, **args},
        data_dir=data_dir, codex_roots=roots, claude_dir=claude,
        wait_policy=wait, quota_reconcile_armed=False, cpu_duty=0.5,
        trace_armed=False, identities=tuple(identities), build=build,
        budget="bulk-accounting")


def _make_store(store):
    """A small real SQLite file at ``store``'s path, plus its lock file."""
    db_path, lock_path = bp._store_paths(store)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS x (v)")
    conn.execute("INSERT INTO x VALUES (1)")
    conn.commit()
    conn.close()
    lock_path.touch()
    return db_path


def _replace_file(db_path):
    fresh = db_path.with_name(db_path.name + ".new")
    fresh.write_bytes(db_path.read_bytes())
    os.replace(fresh, db_path)


def _family_bytes(directory):
    return {p.name: p.read_bytes() for p in sorted(pathlib.Path(
        directory).iterdir()) if p.is_file() and not p.name.endswith(".lock")}


def _gone(pid):
    """Whether ``pid`` no longer runs (a zombie counts as gone)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    return out == "" or out.startswith("Z")


def _wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _script_launcher(code, seen=None):
    """A launcher running ``code`` with the result fd as ``argv[1]`` in
    place of the real child, keeping every launch argument."""
    def launcher(argv, **kwargs):
        if seen is not None:
            seen.append(argv)
        return subprocess.Popen([sys.executable, "-c", code, argv[-1]],
                                **kwargs)
    return launcher


# ── coordinator cases ──────────────────────────────────────────────────────

def test_a_spawn_refusal_leaves_the_pass_pending_and_frees_the_slot(bulk):
    """Detects: a launch failure reported as a possibly changed pass (a
    needless uncertified replan) or one that keeps the admission slot, so
    no high-memory child is ever admitted again."""
    ns, adm, coordinator = bulk

    def refuse(argv, **kwargs):
        raise OSError("fork refused")
    with pytest.raises(bp.BulkChildFailed) as info:
        coordinator(launcher=refuse).run(_request("echo"))
    assert info.value.failure.origin == "spawn"
    assert info.value.possibly_changed is False
    assert not adm.held({"bulk-pass"})


def test_a_build_mismatch_is_refused_before_any_work(bulk):
    """Detects: a child whose bin/ was replaced in place running the
    parent's request anyway (two builds sharing one store), or its refusal
    arriving unreadable and counted as a possibly changed pass."""
    ns, adm, coordinator = bulk
    other = "0" * 64
    with pytest.raises(bp.BulkChildFailed) as info:
        coordinator(build=other).run(_request("echo", build=other, n=3))
    assert info.value.failure.refusal == "build_mismatch"
    assert info.value.possibly_changed is False


def test_an_identity_change_while_queued_spawns_nothing(bulk):
    """Detects: a pass admitted against a store replaced while it waited in
    the queue (a child certifying against the wrong family)."""
    ns, adm, coordinator = bulk
    db_path = _make_store("cache")
    request = _request("echo", identities=(bp.stat_identity("cache"),))
    launched = []
    held = adm.reserve("bulk-pass")
    out = {}

    def run():
        try:
            out["result"] = coordinator(
                launcher=_script_launcher("pass", launched)).run(request)
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
    thread = threading.Thread(target=run)
    thread.start()
    assert _wait_for(lambda: adm.snapshot()["queued"] == 1, 5)
    _replace_file(db_path)
    held.release()
    thread.join(10)
    assert isinstance(out.get("error"), bp.BulkChildFailed)
    assert out["error"].failure.refusal == "identity_mismatch"
    assert out["error"].possibly_changed is False
    assert launched == [], "a child was spawned against a replaced store"


def test_an_identity_change_before_certification_is_uncertified(bulk):
    """Detects: a pass certified although its store was replaced while the
    child ran (the post-reply identity check)."""
    ns, adm, coordinator = bulk
    _make_store("cache")
    request = _request("replace", identities=(bp.stat_identity("cache"),))
    with pytest.raises(bp.BulkChildFailed) as info:
        coordinator().run(request)
    assert info.value.failure.refusal == "identity_mismatch"
    assert info.value.failure.origin == "post-reply"
    assert info.value.possibly_changed is True


def test_a_lock_contended_result_is_an_ordinary_result(bulk):
    """Detects: a completed lock-contended pass turned into a failure, so
    its ordinary certifiability path (retry later, nothing lost) is
    bypassed."""
    ns, adm, coordinator = bulk
    result = coordinator().run(_request("contended"))
    assert result.counters == {"outcome": "lock_contended"}


def test_a_system_exit_inside_an_operation_keeps_its_captured_effects(bulk):
    """An operation that raises ``SystemExit`` (a library helper calling
    ``sys.exit``) after capturing an owner notification still ends the child
    with a typed failure carrying that effect, so the parent replays it.
    Detects the effect being dropped (the child's catch-all reply was built
    with an empty effect list), which loses an owner request the pass owed."""
    ns, adm, coordinator = bulk
    with pytest.raises(bp.BulkChildFailed) as info:
        coordinator().run(_request("exit"))
    failure = info.value.failure
    assert failure is not None and failure.exc_class == "SystemExit", failure
    assert [effect.kind for effect in failure.effects] == ["notify_owner"]


def test_a_malformed_reply_is_uncertified_and_the_child_reaped(bulk):
    """Detects: garbage on the result pipe accepted as a result, or the
    child left unreaped (a zombie holding its reservation)."""
    ns, adm, coordinator = bulk
    code = ("import os, sys; os.write(int(sys.argv[1]), b'not a frame' * 8)")
    with pytest.raises(bp.BulkChildFailed) as info:
        coordinator(launcher=_script_launcher(code)).run(_request("echo"))
    assert info.value.failure.origin == "reply"
    assert info.value.possibly_changed is True
    assert not adm.held({"bulk-pass"})
    assert [row["role"] for row in adm.ledger()] == ["bulk-pass"]


@pytest.mark.parametrize("case", ["cache-replaced", "cache-pending",
                                  "conversations-pending", "stats-pending"])
def test_a_fenced_child_refuses_a_replaced_or_recovering_dependency(
        bulk, case):
    """Detects: a child that opens, migrates or derives a store replaced
    after admission (here an older file that would migrate), or one with a
    pending quarantine it must not resume: either way the child must refuse
    and leave every family file byte-identical."""
    ns, adm, coordinator = bulk
    stores = ("cache", "conversations", "stats")
    paths = {store: _make_store(store) for store in stores}
    identities = tuple(bp.stat_identity(store) for store in stores)
    db_mod = sys.modules["_cctally_db"]
    store = case.split("-")[0]
    launcher = None
    if case.endswith("replaced"):
        def launcher(argv, **kwargs):
            # After the coordinator's admission check, before the child's
            # fence: only the child can catch it.
            fresh = paths["cache"].with_name("cache.db.new")
            conn = sqlite3.connect(fresh)
            conn.execute("PRAGMA user_version = 0")
            conn.execute("CREATE TABLE old (v)")
            conn.commit()
            conn.close()
            os.replace(fresh, paths["cache"])
            launcher.before = _family_bytes(paths["cache"].parent)
            return subprocess.Popen(argv, **kwargs)
        expected = "identity_mismatch"
    else:
        db_mod._quarantine_pending_path(paths[store]).write_text("{}")
        expected = "recovery_pending"
    before = None if launcher else _family_bytes(paths["cache"].parent)
    with pytest.raises(bp.BulkChildFailed) as info:
        coordinator(launcher=launcher).run(_request(
            "echo", identities=identities))
    assert info.value.failure.refusal == expected
    assert info.value.possibly_changed is False
    before = launcher.before if launcher else before
    assert _family_bytes(paths["cache"].parent) == before


def test_cancellation_ends_the_child_and_its_group(bulk, tmp_path):
    """Detects: a cancelled pass whose child keeps running (or keeps a
    store lock) after the dashboard gave up on it, or one that ends only by
    escalation: the cancel flag must stop it at its next checkpoint with a
    typed cancellation, before the coordinator's group SIGTERM deadline."""
    ns, adm, coordinator = bulk
    coord = coordinator()
    ready = tmp_path / "ready"
    lock = tmp_path / "op.lock"
    cancelled = []
    out = {}

    def run():
        try:
            coord.run(_request("lock", lock=str(lock), ready=str(ready)),
                      on_cancel=lambda: cancelled.append(True))
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
    thread = threading.Thread(target=run)
    thread.start()
    assert _wait_for(ready.exists, 30)
    child = int(ready.read_text())
    started = time.monotonic()
    coord.cancel_all()
    elapsed = time.monotonic() - started
    thread.join(30)
    assert isinstance(out.get("error"), bp.BulkChildFailed)
    failure = out["error"].failure
    assert failure is not None, "no typed reply: the child was killed"
    assert (failure.exc_class, failure.origin) == ("PaceCancelled",
                                                    "cancelled"), failure
    assert elapsed < bp.TERM_WAIT_S, "cancellation waited for escalation"
    assert cancelled == [True]
    assert _gone(child)
    with open(lock, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released


# ── real subprocess cases ─────────────────────────────────────────────────

def test_a_lost_reply_after_a_committed_prefix_retries_to_the_control(
        bulk, tmp_path):
    """Detects: a pass whose reply was lost after it committed a prefix
    being certified, or a retry that duplicates or skips rows, so the store
    differs from an uninterrupted pass."""
    ns, adm, coordinator = bulk
    coord = coordinator()
    control = tmp_path / "control.db"
    coord.run(_request("rows", db=str(control)))
    store = tmp_path / "store.db"
    marker = tmp_path / "lost"
    with pytest.raises(bp.BulkChildFailed) as info:
        coord.run(_request("rows", db=str(store), lose=str(marker)))
    assert info.value.failure is None and info.value.possibly_changed
    coord.run(_request("rows", db=str(store), lose=str(marker)))

    def dump(db):
        conn = sqlite3.connect(db)
        try:
            return (conn.execute("SELECT * FROM t ORDER BY id").fetchall(),
                    conn.execute("SELECT * FROM cursor").fetchall())
        finally:
            conn.close()
    assert dump(store) == dump(control)


@pytest.mark.parametrize("stopped, batches, settled, failed", [
    (True, 0, False, True),
    (True, 2, False, False),
    (False, 0, True, False),
], ids=["stopped-empty", "stopped-committed", "debt-only"])
def test_a_stopped_slice_without_committed_work_is_a_typed_failure(
        bulk, stopped, batches, settled, failed):
    """#1157 spec §3.8 rule 8: a stopped slice always committed a batch or
    unit before it stopped, so a stopped reply with an empty witness is a
    typed failure (the existing failure handling, not a relaunch loop),
    while a pass that did not stop is never one for an empty witness (a
    debt-only child commits no batch). The lifecycle record carries the
    witness either way. Detects a child that makes no progress being
    relaunched on every tick, or a debt-only child refused."""
    ns, adm, coordinator = bulk
    coord = coordinator()
    request = _request("slice", stopped=stopped, batches=batches,
                       settled=settled)
    if failed:
        with pytest.raises(bp.BulkChildFailed) as info:
            coord.run(request)
        assert info.value.failure is not None
        assert info.value.failure.exc_class == "EmptySliceWitness"
    else:
        coord.run(request)
    [row] = coord.lifecycle()
    assert row["slice"]["stopped"] is stopped, row
    assert row["outcome"].startswith("failure") is failed, row


def test_a_reply_larger_than_a_pipe_buffer_arrives_whole(bulk):
    """Detects: a parent that waits for the child's exit before draining the
    result pipe (a deadlock on any reply over the pipe buffer) or that cuts
    a large reply short."""
    ns, adm, coordinator = bulk
    result = coordinator().run(_request("big"))
    assert len(result.spans[0]["blob"]) == 2 * 1024 * 1024


_PARENT_SCRIPT = r"""
import os, pathlib, sys
sys.path.insert(0, sys.argv[1])
import _lib_bulk_pass as bp
import _lib_child_admission as ca
request = bp.BulkRequest(
    operation="codex-accounting", args=eval(sys.argv[3]),
    data_dir=sys.argv[4], codex_roots=tuple(eval(sys.argv[5])),
    claude_dir=sys.argv[6], wait_policy="unbounded",
    quota_reconcile_armed=False, cpu_duty=0.5, trace_armed=False,
    identities=(), build=sys.argv[2], budget="bulk-accounting")
coord = bp.BulkCoordinator(admission=ca.ChildAdmission(enabled=True),
                           build=sys.argv[2], bin_dir=sys.argv[1])
coord.run(request)
"""


def _spawn_parent(args, env):
    data_dir, roots, claude = bp.current_paths()
    return subprocess.Popen(
        [sys.executable, "-c", _PARENT_SCRIPT, str(bp.BIN_DIR), BUILD,
         repr(args), data_dir, repr(list(roots)), claude],
        env=env, start_new_session=True)


def test_parent_loss_during_a_locked_operation_releases_the_lock(
        bulk, tmp_path):
    """Detects: a child that outlives its dashboard while holding a lock
    (control-pipe EOF must set the cancel flag that its next checkpoint
    honors)."""
    ns, adm, coordinator = bulk
    ready, lock = tmp_path / "ready", tmp_path / "op.lock"
    parent = _spawn_parent({"mode": "lock", "lock": str(lock),
                            "ready": str(ready)}, dict(os.environ))
    try:
        assert _wait_for(ready.exists, 30)
        child = int(ready.read_text())
        parent.kill()
        parent.wait()
        assert _wait_for(lambda: _gone(child), 20), "child outlived its parent"
        with open(lock, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


def test_hard_parent_loss_kills_the_child_and_its_grandchild(bulk, tmp_path):
    """Detects: an orphaned child or reclaim-planner grandchild after the
    dashboard is SIGKILLed mid-pass in code that never reaches a checkpoint:
    the watchdog's group kill must end both within its grace (shortened to
    2 s through the test seam) plus 5 s."""
    ns, adm, coordinator = bulk
    pids = tmp_path / "pids"
    grace_s = 2.0
    parent = _spawn_parent({"mode": "grandchild", "pids": str(pids)},
                           dict(os.environ,
                                CCTALLY_TEST_BULK_WATCHDOG_S=str(grace_s)))
    child = helper = None
    try:
        assert _wait_for(pids.exists, 30)
        child, helper = (int(p) for p in pids.read_text().split())
        assert os.getpgid(helper) == child, "the grandchild left the group"
        parent.kill()
        parent.wait()
        started = time.monotonic()
        assert _wait_for(lambda: _gone(child) and _gone(helper),
                         grace_s + 5.0)
        assert time.monotonic() - started <= grace_s + 5.0
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        for pid in (child, helper):
            if pid is not None and not _gone(pid):
                os.kill(pid, signal.SIGKILL)


def _live_child(bulk, tmp_path):
    ns, adm, coordinator = bulk
    coord = coordinator()
    bp.install_coordinator(coord)
    ready, lock = tmp_path / "ready", tmp_path / "op.lock"
    thread = threading.Thread(
        target=lambda: pytest.raises(bp.BulkChildFailed, coord.run, _request(
            "lock", lock=str(lock), ready=str(ready))), daemon=True)
    thread.start()
    assert _wait_for(ready.exists, 30)
    return coord, int(ready.read_text()), thread


@pytest.mark.parametrize("site", ["teardown", "execvp", "install-watcher"])
def test_the_shutdown_fence_runs_before_teardown_and_each_re_exec(
        bulk, tmp_path, monkeypatch, site):
    """Detects: a dashboard that tears down or replaces its image while a
    bulk child still runs (an orphan holding store locks under the new
    image)."""
    coord, child, thread = _live_child(bulk, tmp_path)
    seen = []
    try:
        if site == "teardown":
            sys.modules["_cctally_dashboard"]._bulk_shutdown_fence()
        else:
            update = sys.modules["_cctally_update"]

            def fake_exec(entrypoint, argv):
                seen.append(_gone(child))
            # Both sites call this helper with their own exec function (the
            # call shapes are pinned by the next test).
            update._exec_after_bulk_fence(fake_exec, "cctally", ["x"])
        thread.join(30)
        assert _gone(child)
        if site != "teardown":
            assert seen == [True], "the image was replaced before the fence"
    finally:
        bp.install_coordinator(None)


def test_both_re_exec_paths_go_through_the_fence():
    """Detects: a re-exec site that calls ``os.execvp`` or ``self._exec``
    directly, skipping the fence (the production call shapes)."""
    source = (bp.BIN_DIR / "_cctally_update.py").read_text()
    assert "_exec_after_bulk_fence(os.execvp, entrypoint, exec_argv)" in source
    assert "_exec_after_bulk_fence(self._exec, entrypoint, argv)" in source
    assert "\n            os.execvp(" not in source
    assert "\n            self._exec(entrypoint" not in source


# ── fences ─────────────────────────────────────────────────────────────────

def _probe_exclusive(lock_path):
    """Whether someone holds ``lock_path`` EXCLUSIVE right now."""
    with open(lock_path, "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
        return False


@pytest.mark.parametrize("store", ["cache", "conversations", "stats"])
def test_every_family_replacement_holds_the_store_admission_lock_exclusive(
        tmp_path, monkeypatch, store):
    """Detects: a family replacement (a recovery's quarantine, a stats
    rebuild's publication) that does not hold the store's admission lock
    EXCLUSIVE, so a bulk child's SHARED fence would not exclude it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    core = sys.modules["_cctally_core"]
    db_mod = sys.modules["_cctally_db"]
    cache_mod = sys.modules["_cctally_cache"]
    journal = sys.modules.get("_cctally_journal") or __import__(
        "_cctally_journal")
    lock_path = bp._store_paths(store)[1]
    calls = []

    def probing(real):
        def wrapper(*args, **kwargs):
            calls.append(_probe_exclusive(lock_path))
            return real(*args, **kwargs)
        return wrapper
    if store == "stats":
        for name in ("_publish_stats_index_in_place",
                     "_preserve_stats_family_for_cutover"):
            monkeypatch.setattr(journal, name, probing(getattr(journal, name)))
        import _lib_journal as lj
        import _lib_accounts
        journal.append_record(lj.make_account_observe(
            at="2026-05-01T00:00:00Z",
            account_key=_lib_accounts.account_key("claude", "uuid-A"),
            provider="claude",
            natural_id="uuid-A", email="a@x.com", plan_type="max",
            label="a", label_source="auto"))
        conn = ns["open_db"]()
        conn.close()
        assert ns["main"](["db", "rebuild", "--db", "stats", "--json"]) == 0
    else:
        monkeypatch.setattr(db_mod, "quarantine_db_family",
                            probing(db_mod.quarantine_db_family))
        path = pathlib.Path(core.CACHE_DB_PATH if store == "cache"
                            else core.CONVERSATIONS_DB_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not a sqlite database")
        trigger = sqlite3.DatabaseError("file is not a database")
        if store == "cache":
            cache_mod._recover_corrupt_cache(trigger, origin="cache.open")
        else:
            cache_mod._recover_corrupt_conversations(
                trigger, origin="cache_sync.cli.conversations.open",
                providers=("claude", "codex"), lock_timeout=5.0)
    assert calls, "the replacement path was not exercised"
    assert all(calls), "a family replacement ran without the lock EXCLUSIVE"


def test_a_concurrent_family_replacement_never_interleaves_with_a_fence(
        bulk):
    """Detects: a replacement landing between a child's identity check and
    its open (the fence must exclude every EXCLUSIVE holder until
    ``opened``)."""
    ns, adm, coordinator = bulk
    db_path = _make_store("cache")
    fence = bp.StoreFence((bp.stat_identity("cache"),))
    assert fence.acquire() is None
    replaced = threading.Event()

    def replace():
        with open(bp._store_paths("cache")[1], "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            _replace_file(db_path)
            replaced.set()
    thread = threading.Thread(target=replace)
    thread.start()
    assert not replaced.wait(0.5), "a replacement interleaved with the fence"
    assert bp.stat_identity("cache") == fence.identities[0]
    fence.opened()
    thread.join(5)
    assert replaced.is_set()


def test_a_disabled_recovery_refuses_instead_of_resuming(bulk):
    """Detects: a child opener that upgrades to EXCLUSIVE to resume a
    pending quarantine (a self-deadlock against its own fence, and recovery
    done outside the owning thread)."""
    ns, adm, coordinator = bulk
    core = sys.modules["_cctally_core"]
    db_mod = sys.modules["_cctally_db"]
    cache_mod = sys.modules["_cctally_cache"]
    db_path = _make_store("cache")
    pending = db_mod._quarantine_pending_path(db_path)
    pending.write_text("{}")
    before = _family_bytes(db_path.parent)
    try:
        core.disable_recovery()
        with pytest.raises(core.RecoveryPendingRefusal):
            cache_mod._cache_open_guarded()
        assert cache_mod._recover_corrupt_cache(
            sqlite3.DatabaseError("database disk image is malformed"),
            origin="cache.open") is False
    finally:
        core.RECOVERY_DISABLED = False
    assert _family_bytes(db_path.parent) == before


# ── spawn capture ──────────────────────────────────────────────────────────

def test_a_detached_spawn_inside_a_child_is_trapped(bulk):
    """Detects: a launcher that escaped capture and spawned a detached
    worker from a bulk child (a second high-memory child behind admission's
    back): the child reports it as a typed failure."""
    ns, adm, coordinator = bulk
    with pytest.raises(bp.BulkChildFailed) as info:
        coordinator().run(_request("spawn"))
    assert info.value.failure.exc_class == "SpawnCaptureError"


def _spawn_spies(monkeypatch):
    update = sys.modules["_cctally_update"]
    seen = []
    monkeypatch.setattr(update, "_spawn_detached",
                        lambda command, *, env=None: seen.append(command)
                        or True)
    monkeypatch.setattr(update, "_spawn_detached_with_pid",
                        lambda command, *, env=None: seen.append(command)
                        or 4242)
    return seen


def test_an_epoch_pending_store_yields_one_parent_launch(bulk, monkeypatch):
    """Detects: an epoch rebuild spawned from inside a bulk child, or its
    obligation lost with the child's `StatsEpochRebuildDeferred`: the parent
    must launch it exactly once after the child exits."""
    ns, adm, coordinator = bulk
    core = sys.modules["_cctally_core"]
    store = sys.modules["_cctally_store"]
    db_mod = sys.modules["_cctally_db"]
    conn = ns["open_db"]()
    conn.close()
    conn = sqlite3.connect(core.DB_PATH)
    conn.execute(f"PRAGMA user_version = {core.STATS_INDEX_EPOCH - 1}")
    conn.commit()
    conn.close()
    seen = _spawn_spies(monkeypatch)
    with bp._capture_scope() as effects:
        with pytest.raises(db_mod.StatsEpochRebuildDeferred):
            ns["open_db"]()
    assert seen == [], "the child spawned the epoch worker itself"
    assert [e.kind for e in effects] == ["launch:stats-epoch-rebuild"]
    assert not store._stats_epoch_rebuild_marker_path().exists()
    outcomes = bp.replay_effects(effects)
    assert seen == [store.STATS_EPOCH_REBUILD_COMMAND]
    assert outcomes == [("launch:stats-epoch-rebuild", "spawned")]


def test_a_corrupt_stats_heal_is_captured_before_its_election(
        bulk, monkeypatch):
    """Detects: a heal elected (its private reservation written) or spawned
    inside a bulk child; the parent must elect, launch once and report."""
    ns, adm, coordinator = bulk
    store = sys.modules["_cctally_store"]
    db_mod = sys.modules["_cctally_db"]
    journal = sys.modules.get("_cctally_journal") or __import__(
        "_cctally_journal")
    monkeypatch.setattr(journal, "journal_high_water", lambda: ("j", 3))
    monkeypatch.setattr(db_mod, "_would_block_prod_stats", lambda path: False)
    reserved = []
    real_reserve = store._reserve_stats_corruption_heal

    def spy(request, **kwargs):
        reserved.append(request["healId"])
        return real_reserve(request, **kwargs)
    monkeypatch.setattr(store, "_reserve_stats_corruption_heal", spy)
    seen = _spawn_spies(monkeypatch)
    trigger = sqlite3.DatabaseError("database disk image is malformed")
    with bp._capture_scope() as effects:
        with pytest.raises(db_mod.StatsHealDeferred):
            store._stats_heal_hook("stats", trigger, post_query=True)
    assert reserved == [] and seen == []
    (effect,) = effects
    assert effect.kind == "launch:stats-corruption-heal"
    assert effect.payload["probe"] == "post_query"
    heal_id = effect.payload["request"]["healId"]
    outcomes = bp.replay_effects(effects)
    assert reserved == [heal_id]
    assert seen == [store.STATS_CORRUPTION_HEAL_COMMAND]
    assert outcomes == [("launch:stats-corruption-heal", "spawned")]


@pytest.mark.parametrize("launch", [
    "inventory", "replay", "prune", "prune-in-order", "quota-verify",
    "quota-index", "retention"])
def test_each_launcher_in_a_child_captures_before_any_stamp(
        bulk, monkeypatch, launch):
    """Detects: a launcher that stamps its marker or throttle before it is
    captured (the parent's replay would then be throttled away), or that
    spawns from the child."""
    ns, adm, coordinator = bulk
    core = sys.modules["_cctally_core"]
    cache = sys.modules["_cctally_cache"]
    seen = _spawn_spies(monkeypatch)
    app = pathlib.Path(core.APP_DIR)
    before = set(app.iterdir())
    with bp._capture_scope() as effects:
        if launch == "inventory":
            cache.request_codex_inventory_bootstrap()
        elif launch == "replay":
            cache._defer_codex_replay_drain(short=True)
        elif launch == "prune":
            cache._request_codex_drain_worker(cache.CODEX_PRUNE_DRAIN_COMMAND)
        elif launch == "prune-in-order":
            cache.request_codex_prune_drain_in_order()
        elif launch == "quota-verify":
            sys.modules["_cctally_quota"]._defer_codex_quota_verification()
        elif launch == "quota-index":
            sys.modules["_cctally_journal"].request_quota_index_rebuild()
        else:
            sys.modules["_cctally_retention"].defer_artifact_retention()
    assert seen == []
    assert len(effects) == 1 and effects[0].kind.startswith("launch:")
    assert set(app.iterdir()) == before, "a captured launch stamped a file"


# ── admission across processes ────────────────────────────────────────────

def test_the_census_holds_at_a_queue_barrier_and_across_the_drain_exec(
        bulk, monkeypatch, tmp_path):
    """Detects: writeIo's admission hold settling while a Codex worker is
    queued behind another child, or between a drain and the verify it
    exec's into (same pid, no attempt record yet)."""
    ns, adm, coordinator = bulk
    dash = __import__("_cctally_dashboard")
    lifecycle_mod = sys.modules["_lib_codex_worker_lifecycle"]
    monkeypatch.setattr(lifecycle_mod, "any_in_progress",
                        lambda *a, **k: False)
    assert dash._codex_worker_in_progress() is False
    active = adm.reserve("bulk-pass")
    assert adm.reserve("replay-drain", blocking=False,
                       coalesce_key="_codex-replay-drain") is None
    assert dash._codex_worker_in_progress() is True, "queued drain unseen"
    active.release()
    assert _wait_for(lambda: not adm.held({"bulk-pass"}), 5)
    adm = ca.ChildAdmission(enabled=True)  # the drain half, on its own
    monkeypatch.setattr(ca, "_ADMISSION", adm)
    res = adm.reserve("prune-drain", blocking=False,
                      coalesce_key="_codex-prune-drain")
    assert res is not None
    verify = tmp_path / "verify.py"
    verify.write_text("import time; time.sleep(0.6)")
    drain = subprocess.Popen([sys.executable, "-c",
                              "import os, sys; os.execv(sys.executable, "
                              f"[sys.executable, {str(verify)!r}])"])
    with res.bound():
        assert ca.attach_current(drain)
    res.release()
    time.sleep(0.3)  # the drain has exec'd into its verify by now
    assert dash._codex_worker_in_progress() is True, "lost across the exec"
    assert _wait_for(lambda: not dash._codex_worker_in_progress(), 10)


@pytest.mark.parametrize("entry", ["shutdown_fence", "cancel_all"])
def test_a_fence_during_a_launch_ends_the_child_it_launches(bulk, entry):
    """Detects: a shutdown fence (before teardown or a re-exec) or a
    cancellation that runs while an admitted pass is still launching its
    child sees no child, returns at once, and leaves the child launched a
    moment later running past it, holding the bulk-pass slot and its
    store locks (the 15 s stalled-child flake, caught by its stack dump)."""
    ns, adm, coordinator = bulk
    entered, go = threading.Event(), threading.Event()
    pids = []

    def launch(argv, **kwargs):
        entered.set()
        go.wait(10)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        pids.append(proc.pid)
        return proc
    coord = coordinator(launcher=launch)
    out = {}

    def run():
        try:
            coord.run(_request("echo"))
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
    runner = threading.Thread(target=run, daemon=True)
    runner.start()
    assert entered.wait(10)
    args = (15,) if entry == "shutdown_fence" else ()
    fence = threading.Thread(target=getattr(coord, entry), args=args,
                             daemon=True)
    fence.start()
    time.sleep(0.3)  # the fence waits on the launch (or, defective, returned)
    go.set()
    fence.join(20)
    assert not fence.is_alive()
    assert _wait_for(lambda: pids, 10), "the launch never completed"
    assert _gone(pids[0]), "the launched child outlived the fence"
    runner.join(20)
    assert isinstance(out.get("error"), bp.BulkChildFailed), out
    # It never received its request, so nothing can have changed.
    assert out["error"].possibly_changed is False
    assert not adm.held({"bulk-pass"})


# ── pacing ─────────────────────────────────────────────────────────────────

_STALLED = r"""
import os, signal, sys, time
time.sleep(float(sys.argv[2]))
os.write(int(sys.argv[1]), open(sys.argv[3], 'rb').read())
"""


def test_a_stalled_child_with_a_full_control_pipe_blocks_nothing(
        bulk, tmp_path):
    """Detects: a pacing publisher that blocks the dashboard when a child
    stops reading its control pipe (a stalled request or shutdown), or that
    stops SIGTERM cancellation from reaching the child."""
    ns, adm, coordinator = bulk
    import _lib_cpu_pacer
    reply = tmp_path / "reply.bin"
    reply.write_bytes(bp.encode_frame("result", bp.BulkResult(
        total_changes=1), build=BUILD))

    def launcher(delay):
        def launch(argv, **kwargs):
            return subprocess.Popen(
                [sys.executable, "-c", _STALLED, argv[-1], str(delay),
                 str(reply)], **kwargs)
        return launch
    coord = coordinator(launcher=launcher(1.5),
                        pacer=_lib_cpu_pacer.CpuPacer(reading=lambda: 0.2))
    out = {}
    thread = threading.Thread(target=lambda: out.update(
        result=coord.run(_request("echo"))))
    thread.start()
    time.sleep(0.2)
    state = {"reading": 0.1, "pad": "x" * 4096}
    started = time.monotonic()
    for index in range(400):  # ~1.6 MiB: far past any pipe buffer
        coord.publish_pacing(dict(state, n=index))
    assert time.monotonic() - started < 1.0, "publish_pacing blocked"
    thread.join(20)
    assert out["result"].total_changes == 1
    # A child that never reads, cancelled by the shutdown fence.
    slow = coordinator(launcher=launcher(60))
    thread = threading.Thread(target=lambda: pytest.raises(
        bp.BulkChildFailed, slow.run, _request("echo")), daemon=True)
    thread.start()
    assert _wait_for(lambda: adm.held({"bulk-pass"}), 10)
    for index in range(400):
        slow.publish_pacing(dict(state, n=index))
    started = time.monotonic()
    slow.shutdown_fence(15)
    thread.join(15)
    assert time.monotonic() - started < 15
    assert not adm.held({"bulk-pass"})


def test_the_childs_actual_cpu_reaches_the_reconcile(bulk):
    """Detects: the parent learning nothing from a bulk child's CPU (the
    waiting thread's own idle CPU booked instead), so the next booking is
    sized wrong). The child burns at least 0.3 s of CPU, so the learned
    cost must reach 0.2 s: the parent's idle wait books far less."""
    ns, adm, coordinator = bulk
    import _lib_cpu_pacer
    pacer = _lib_cpu_pacer.CpuPacer(reading=lambda: 0.0)
    coordinator(pacer=pacer).run(_request("burn", cpu_s=0.3))
    learned = pacer._costs.get(("bulk-pass", "codex-accounting"))
    assert learned is not None and learned >= 0.2, learned


def test_an_external_cpu_reconcile_closes_the_owner_booking():
    """Detects: the owner thread's booking for a bulk child left open (its
    credit owed forever) or reconciled with the thread's own idle CPU."""
    import _lib_cpu_pacer
    pacer = _lib_cpu_pacer.CpuPacer(reading=lambda: 0.0)
    pacer.armed = True
    with pacer.owner_unit("refresh") as unit:
        pacer.admit_owner(1.0, op="bulk")
        assert unit.booking is not None and pacer._bookings
        pacer.reconcile_external(2.5, "bulk-pass", "codex-accounting")
        assert unit.booking is None and not pacer._bookings
        pacer.note_external_pause(3.0)
        assert unit.external_paused == 3.0
    assert pacer._costs[("bulk", "admit")] == 2.5
    assert pacer._costs[("bulk-pass", "codex-accounting")] == 2.5


# ── entry point ────────────────────────────────────────────────────────────

def test_direct_invocation_without_a_channel_exits_2_and_touches_nothing(
        tmp_path):
    """Detects: the hidden child running (creating a data directory,
    migrating, checking for updates) when invoked by hand."""
    data = tmp_path / "data"
    env = dict(os.environ, CCTALLY_DATA_DIR=str(data), HOME=str(tmp_path))
    for argv in ([], ["--result-fd", "7"]):
        proc = subprocess.run(
            [sys.executable, str(bp.BIN_DIR / "cctally"), "_bulk-pass", *argv],
            stdin=subprocess.DEVNULL, capture_output=True, env=env,
            timeout=60)
        assert proc.returncode == 2
    assert not data.exists()
    assert not (tmp_path / ".local").exists()


def test_a_malformed_request_exits_2_before_any_store(tmp_path):
    """Detects: a child that dispatches a store module on an unversioned
    or unrecognized request."""
    data = tmp_path / "data"
    env = dict(os.environ, CCTALLY_DATA_DIR=str(data), HOME=str(tmp_path))
    ctrl_r, ctrl_w = os.pipe()
    res_r, res_w = os.pipe()
    os.write(ctrl_w, b"garbage")
    os.close(ctrl_w)
    try:
        proc = subprocess.run(
            [sys.executable, str(bp.BIN_DIR / "cctally"), "_bulk-pass",
             "--result-fd", str(res_w)], stdin=ctrl_r, pass_fds=(res_w,),
            capture_output=True, env=env, timeout=60)
    finally:
        for fd in (ctrl_r, res_r, res_w):
            os.close(fd)
    assert proc.returncode == 2
    assert not data.exists()


def test_the_child_resolves_the_parents_paths_or_refuses(bulk, monkeypatch):
    """Detects: a child that runs against a different data directory, Codex
    root or Claude directory than its parent (another install's stores)."""
    ns, adm, coordinator = bulk
    coord = coordinator()
    assert coord.run(_request("echo", n=2)).total_changes == 2
    request = _request("echo")
    wrong = bp.BulkRequest(**{**request.__dict__,
                              "claude_dir": "/nonexistent/claude"})
    with pytest.raises(bp.BulkChildFailed) as info:
        coord.run(wrong)
    assert info.value.failure.refusal == "identity_mismatch"
