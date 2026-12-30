"""#787 / #861 Task B groups 1 and 3 — query sessions.

Group 1: per-store query admission and readiness. A query that creates,
migrates, recovers or waits on maintenance is a persistent write or a hang on
a read path (spec 4.3 D3/D8/D9); each case asserts the typed reason and the
file effects (spec 5.4: cache/conversations may gain only ``-shm`` and a
0-byte ``-wal``; stats nothing).

Group 3: TEMP, ATTACH and identity under the composed authorizer and the
5.13 snapshot protocol.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import errno
import fcntl
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types

import pytest

import _store_snapshot
from conftest import load_script, redirect_paths

REPO = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated stores created by the owner openers under `process`, in a
    private (0700) data directory."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = sys.modules["_cctally_core"]
    cache = sys.modules["_cctally_cache"]
    app = pathlib.Path(core.APP_DIR)
    app.mkdir(parents=True, exist_ok=True)
    os.chmod(app, 0o700)
    with core.establish_authority("process"):
        _store_snapshot.create_empty_stores("stats", "cache", "conversations")
    import _cctally_store_access as access
    return {
        "ns": ns, "core": core, "cache": cache, "db": sys.modules["_cctally_db"],
        "store": sys.modules["_cctally_store"], "access": access,
        "root": tmp_path, "app": app,
    }


def _path(env, store):
    core = env["core"]
    return pathlib.Path({"stats": core.DB_PATH, "cache": core.CACHE_DB_PATH,
                         "conversations": core.CONVERSATIONS_DB_PATH}[store])


def _lock(env, store):
    core = env["core"]
    return pathlib.Path({
        "stats": core.STATS_LOCK_MAINTENANCE_PATH,
        "cache": core.CACHE_LOCK_MAINTENANCE_PATH,
        "conversations": core.CONVERSATIONS_LOCK_MAINTENANCE_PATH}[store])


def _head(env, store):
    if store == "stats":
        return env["core"].STATS_INDEX_EPOCH
    db = env["db"]
    return len(db._CACHE_MIGRATIONS if store == "cache"
               else db._CONVERSATIONS_MIGRATIONS)


def _listing(root):
    """Every entry's identity; a directory's size/mtime is excluded because
    an allowed new sidecar legitimately changes them."""
    out = {}
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        if p.is_dir():
            out[str(p.relative_to(root))] = ("dir", st.st_mode)
        else:
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns,
                                             st.st_mode)
    return out


def _assert_only_allowed_effects(env, store, before, *, attached=()):
    """Spec 5.4: nothing changes except, for cache/conversations, a new
    ``-shm`` and a new 0-byte ``-wal`` beside the store (and beside each
    ``attached`` store)."""
    after = _listing(env["root"])
    allowed = set()
    for name in (store, *attached):
        if name != "stats":
            db_rel = str(_path(env, name).relative_to(env["root"]))
            allowed |= {db_rel + "-shm", db_rel + "-wal"}
    for name in set(after) | set(before):
        if name in allowed:
            if name.endswith("-wal") and name in after and name not in before:
                assert after[name][0] == 0, f"{name} gained frames"
            continue
        if name.endswith("-shm") or name.endswith("-wal"):
            # Existing sidecars of OTHER stores are never touched.
            assert before.get(name) == after.get(name), name
            continue
        assert before.get(name) == after.get(name), f"{name} changed"


def _stamp(path, version):
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
    finally:
        conn.close()


def _seed(env, store, state):
    path = _path(env, store)
    if state == "absent":
        path.unlink()
        return "absent"
    if state == "missing_lock":
        _lock(env, store).unlink()
        return "absent"
    if state == "behind":
        _stamp(path, _head(env, store) - 1)
        return "schema_behind"
    if state == "ahead":
        _stamp(path, _head(env, store) + 1)
        return "schema_ahead"
    if state == "corrupt":
        for suffix in ("-wal", "-shm"):
            pathlib.Path(f"{path}{suffix}").unlink(missing_ok=True)
        path.write_bytes(b"definitely not sqlite" * 256)
        return "corrupt"
    if state == "recovery":
        if store == "stats":
            path.with_name(path.name + ".rebuilding-20260101T000000_000000"
                           ).write_bytes(b"")
            return "recovery_pending"
        if store == "cache":
            env["db"]._quarantine_pending_path(path).write_text("{}")
            return "recovery_pending"
        env["cache"]._conversation_recovery_state_path().write_text("{}")
        return "maintenance"
    if state == "fence":
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, 'x')",
                     (env["db"]._MIGRATION_FENCE_PREFIX + "t",))
        conn.commit()
        conn.close()
        return "recovery_pending"
    if state == "non_private":
        os.chmod(env["app"], 0o755)
        return "unavailable"
    raise AssertionError(state)


_STATES = ["absent", "missing_lock", "behind", "ahead", "corrupt",
           "recovery", "non_private"]


@pytest.mark.parametrize("store", ["stats"])
@pytest.mark.parametrize("state", (_STATES + ["fence"])[:])
def test_query_admission_typed_states(env, store, state):
    """Detects a query that creates, migrates or recovers a store it cannot
    read (D3, D8, D9), or that reports an untyped error."""
    if state == "fence" and store != "cache":
        pytest.skip("migration fences are a cache.db state")
    expected = _seed(env, store, state)
    before = _listing(env["root"])
    with pytest.raises(env["core"].StoreUnavailable) as info:
        with env["access"].QueryService.session(store, policy="command"):
            pass  # pragma: no cover
    assert info.value.reason == expected
    _assert_only_allowed_effects(env, store, before)


@pytest.mark.parametrize("store", ["stats", "cache", "conversations"])
def test_maintenance_held_is_refused_within_interactive_budget(env, store):
    """Detects the D9 hang: a held maintenance lock must refuse an
    interactive query, never wait it out (the lock is held throughout)."""
    fh = open(_lock(env, store), "r")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        before = _listing(env["root"])
        started = time.monotonic()
        with pytest.raises(env["core"].StoreUnavailable) as info:
            with env["access"].QueryService.session(store):
                pass  # pragma: no cover
        elapsed = time.monotonic() - started
    finally:
        fh.close()
    assert info.value.reason == "maintenance"
    assert elapsed < 5.0
    _assert_only_allowed_effects(env, store, before)


@pytest.mark.parametrize("store", ["stats", "cache", "conversations"])
def test_current_store_is_readable_without_owner_effects(env, store):
    """Detects a query on a healthy store that still writes (journal_mode,
    chmod, close-time WAL removal, content-revision install)."""
    before = _listing(env["root"])
    with env["access"].QueryService.session(store) as s:
        assert s.readiness["primary"].readable
        assert isinstance(s.conn, env["access"]._QueryConnection)
        s.conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    _assert_only_allowed_effects(env, store, before)


def test_stats_wal_header_without_sidecars_refused(env):
    """Spec 5.6 mandatory obligation: a current-epoch stats.db whose header
    declares WAL with no -wal/-shm must be refused without a sidecar."""
    path = _path(env, "stats")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    assert not pathlib.Path(f"{path}-wal").exists()
    assert path.read_bytes()[18:20] == b"\x02\x02"
    before = _listing(env["root"])
    with pytest.raises(env["core"].StoreUnavailable) as info:
        with env["access"].QueryService.session("stats"):
            pass  # pragma: no cover
    assert info.value.reason == "unavailable"
    assert str(info.value) == "stats.db header is not a rollback-journal index"
    assert _listing(env["root"]) == before


class _RecordingTime:
    """A stand-in for `access.time` (#1130 §5.2): `monotonic()` returns the
    real clock and appends ``["read", value]`` to `events`, `sleep()`
    appends ``["sleep", seconds]`` and sleeps, and every other attribute is
    the real module's. Bound only to `access`, so the admission deadline in
    `_cctally_core` and the test's own clock stay real."""

    def __init__(self, events):
        self._events = events

    def monotonic(self):
        value = time.monotonic()
        self._events.append(["read", value])
        return value

    def sleep(self, seconds):
        self._events.append(["sleep", seconds])
        time.sleep(seconds)

    def __getattr__(self, name):
        return getattr(time, name)


class _RecordingStdout:
    """Delegates to the child's stdout pipe and appends ``["close", None]``
    once the delegated `close()` has completed. Hashes by identity and
    delegates `fileno()` and `closed`, so `communicate()`'s selector path
    can register it and key its output on it (#1130 §5.2, §9)."""

    def __init__(self, real, events):
        self._real = real
        self._events = events

    def close(self):
        self._real.close()
        self._events.append(["close", None])

    def __getattr__(self, name):
        return getattr(self._real, name)


def _real_child_spy(access, launched, *, argv=("/bin/sleep", "30"),
                    launch_delay=0.0, kill_delay=0.0, kill_noop=False,
                    on_unbounded_wait=None, events=None):
    """A `Popen` spy that launches `argv` (a real child that stalls) in place
    of the probe, optionally delaying the launch or the kill, or stubbing
    the kill out so the child survives it. With `events` (a list) it also
    records, in program order, ``launch_enter``/``launch_exit`` around the
    real `Popen`, ``communicate_enter`` (timeout) and ``communicate_exit``
    (``timeout`` or ``exit``), ``kill`` (whether it was sent),
    ``wait_enter`` (timeout) and ``wait_exit`` (``timeout`` or ``exit``),
    and ``close`` from a stdout wrapper. A wait `communicate()` makes
    internally is not a probe-requested wait and is not recorded."""
    real_popen = access.subprocess.Popen

    def spy(probe_argv, **kwargs):
        if launch_delay:
            time.sleep(launch_delay)
        if events is not None:
            events.append(["launch_enter", None])
        proc = real_popen(list(argv), **kwargs)
        if events is not None:
            events.append(["launch_exit", None])
        real_kill, real_wait = proc.kill, proc.wait
        real_communicate = proc.communicate
        communicating = []

        def kill():
            if kill_delay:
                time.sleep(kill_delay)
            if events is not None:
                events.append(["kill", not kill_noop])
            if not kill_noop:
                real_kill()

        def wait(timeout=None):
            if timeout is None and on_unbounded_wait is not None:
                on_unbounded_wait()
            if events is None or communicating:
                return real_wait(timeout=timeout)
            events.append(["wait_enter", timeout])
            try:
                rc = real_wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                events.append(["wait_exit", "timeout"])
                raise
            events.append(["wait_exit", "exit"])
            return rc

        def communicate(input=None, timeout=None):
            events.append(["communicate_enter", timeout])
            communicating.append(True)
            try:
                res = real_communicate(input=input, timeout=timeout)
            except subprocess.TimeoutExpired:
                events.append(["communicate_exit", "timeout"])
                raise
            finally:
                communicating.clear()
            events.append(["communicate_exit", "exit"])
            return res

        proc.kill = kill
        proc.wait = wait
        if events is not None:
            proc.communicate = communicate
            if proc.stdout is not None:
                proc.stdout = _RecordingStdout(proc.stdout, events)
        launched.append(proc)
        return proc

    return spy


def _leave_remaining(core, seconds):
    remaining = core.remaining_deadline()
    time.sleep(max(0.0, remaining - seconds))
    return core.admission_deadline()


#: The AD19 cleanup reserve as a literal, so a changed production constant
#: cannot redefine the oracle (#1130 §5.2).
_AD19_RESERVE_S = 0.05
#: Setup attempts in all before setup exhaustion fails the test (§5.2).
_SETUP_ATTEMPTS = 3


def _assert_exact_probe_record(record) -> None:
    """The exact clock-read checks C1-C5 over one launched probe attempt's
    record (#1130 §5.2). Every allowance is compared with float equality
    against the same expression the probe evaluates, so none depends on how
    loaded the machine is. Each message starts with its check's tag and
    carries ``ended - D`` and the record."""
    events, deadline = record["events"], record["deadline"]
    why = "ended-D=%r record=%r" % (record["ended"] - deadline, record)
    ops = [[name, arg] for name, arg in events if name != "read"]
    names = [name for name, _arg in ops]
    head = ["launch_enter", "launch_exit", "communicate_enter",
            "communicate_exit", "kill", "wait_enter", "wait_exit"]
    tail = ["close"] if record["close_observed"] else []
    one_wait = head + tail
    two_waits = head + ["wait_enter", "wait_exit"] + tail
    assert names in (one_wait, two_waits), "C1: sequence %r; %s" % (names, why)
    second = names == two_waits
    assert (ops[3][1] == "timeout" and ops[4][1] is True
            and isinstance(ops[5][1], float)
            and ops[6][1] == ("timeout" if second else "exit")
            and (not second or (ops[7][1] is None and ops[8][1] == "exit"))), (
        "C1: outcomes %r; %s" % (ops, why))
    at = {}
    for index, (name, _arg) in enumerate(events):
        at.setdefault(name, index)
    reads = [(i, arg) for i, (name, arg) in enumerate(events)
             if name == "read"]

    def last_read_before(index):
        prior = [(i, value) for i, value in reads if i < index]
        return prior[-1] if prior else (None, None)

    i, read = last_read_before(at["communicate_enter"])
    assert i is not None and i > at["launch_exit"], (
        "C2: no read after launch_exit before communicate; %s" % why)
    timeout = events[at["communicate_enter"]][1]
    assert timeout == max(0.0, deadline - _AD19_RESERVE_S - read), (
        "C2: communicate timeout %r, expected %r; %s" % (
            timeout, max(0.0, deadline - _AD19_RESERVE_S - read), why))
    i, read = last_read_before(at["wait_enter"])
    assert i is not None and i > at["kill"], (
        "C3: no read after kill before the bounded wait; %s" % why)
    t1 = events[at["wait_enter"]][1]
    assert t1 == max(0.0, deadline - read), (
        "C3: bounded wait %r, expected %r; %s" % (
            t1, max(0.0, deadline - read), why))
    assert (record["returned"] is None and names.count("launch_enter") == 1
            and record["returncode"] is not None), "C4: not reaped; %s" % why
    boundary = (at["close"] if record["close_observed"]
                else max(i for i, (name, _a) in enumerate(events)
                         if name == "wait_exit"))
    after = [value for i, value in reads if i > boundary]
    assert len(after) == 1, (
        "C5: %d reads after the cleanup, not one exit read; %s" % (
            len(after), why))
    exit_read = after[0]
    expected = ([["stats_header_probe", exit_read - deadline]]
                if exit_read > deadline else [])
    assert record["sink"] == expected, (
        "C5: sink %r, expected %r; %s" % (record["sink"], expected, why))


def _probe_one_deadline(env, monkeypatch, request, admission, *,
                        launch_delay, kill_delay) -> dict:
    """Run the probe once against a real stalled child with 0.15 s of an
    `interactive` admission left, record every clock read and child
    operation in program order, attach the launched attempt's record to the
    item as ``header_probe_record`` and assert C1-C5 on it (#1130 §5.2).
    A setup that left less than the reserve, decided from the probe's
    second pre-launch read, is retried with a fresh admission, at most
    `_SETUP_ATTEMPTS` attempts in all; a refusal with the reserve still
    left is a product violation. Any child still unreaped is killed and
    waited for at the end."""
    access, core = env["access"], env["core"]
    events: list = []
    sink: list = []
    launched: list = []
    monkeypatch.setattr(access, "time", _RecordingTime(events))
    monkeypatch.setattr(access.subprocess, "Popen", _real_child_spy(
        access, launched, launch_delay=launch_delay, kill_delay=kill_delay,
        events=events))
    path = _path(env, "stats")
    try:
        for attempt in range(1, _SETUP_ATTEMPTS + 1):
            outer = (core.operation_deadline("command") if admission ==
                     "nested_tighter" else contextlib.nullcontext())
            with outer:
                with core.operation_deadline("interactive"):
                    if admission == "nested_tighter":
                        assert core.remaining_deadline() <= 0.5
                    deadline = _leave_remaining(core, 0.15)
                    del events[:], sink[:]
                    token = access._ADMISSION_OVERRUNS.set(sink)
                    try:
                        returned = access._run_header_probe(path)
                    finally:
                        access._ADMISSION_OVERRUNS.reset(token)
                    ended = time.monotonic()
            if launched:
                break
            reads = [arg for name, arg in events if name == "read"]
            assert (returned is None and sink == [] and len(reads) == 2
                    and len(events) == 2
                    and deadline - reads[1] < _AD19_RESERVE_S), (
                ("launch failed (Popen raised): "
                 if any(name == "launch_enter" for name, _a in events) else
                 "refused with the reserve still left (product violation): ")
                + "ended-D=%r deadline=%r events=%r sink=%r returned=%r" % (
                    ended - deadline, deadline, events, sink, returned))
        else:
            pytest.fail("setup exhaustion: %d attempts left less than the "
                        "%.2f s reserve (last ended-D=%r)" % (
                            _SETUP_ATTEMPTS, _AD19_RESERVE_S,
                            ended - deadline))
        record = {
            "events": [list(e) for e in events],
            "deadline": deadline,
            "attempts": attempt,
            "close_observed": True,
            "sink": [[what, seconds] for what, seconds in sink],
            "returned": None if returned is None else repr(returned),
            "returncode": launched[0].returncode,
            "ended": ended,
        }
        request.node.user_properties.append(("header_probe_record", record))
        _assert_exact_probe_record(record)
        return record
    finally:
        for proc in launched:       # e.g. a probe that returned unreaped
            if proc.returncode is None:
                with contextlib.suppress(OSError):
                    os.kill(proc.pid, 9)
                type(proc).wait(proc)   # the real wait, not the spy's


@pytest.mark.parametrize("admission", ["nearly_exhausted"])
@pytest.mark.parametrize("delay", ["stalled_child"])
def test_header_probe_one_deadline_through_cleanup(env, monkeypatch, request,
                                                   admission, delay):
    """AD19 (revision 13): launch, communication and cleanup share ONE
    absolute deadline D, min(now + 2 s, the operation's), with the 50 ms
    cleanup reserve inside it, and the child is reaped. A real stalled
    child is probed with 0.15 s left; every clock read the probe makes and
    every child operation are recorded, and the allowances are checked
    exactly (#1130 §5.2), not as elapsed time within a wall-clock slack, so
    the checks do not depend on runner load. Detects a probe that waits its
    own 2 s, computes the communication allowance before the launch or
    restarts it after, kills at D instead of D - reserve (C2), gives the
    bounded wait a fresh allowance (C3), sleeps before killing (C1),
    returns before reaping (C1, C4), or records a late exit wrongly, twice
    or before the stdout close (C5): a stats.db child outliving the
    admission #386's drain relies on, or an overrun Task C cannot see."""
    _probe_one_deadline(
        env, monkeypatch, request, admission,
        launch_delay=0.08 if delay == "delayed_launch" else 0.0,
        kill_delay=0.03 if delay == "delayed_cleanup" else 0.0)


def test_header_probe_never_returns_with_a_live_child(env, monkeypatch):
    """AD19 (revision 14): a child that survives SIGKILL past the deadline is
    waited for until it exits, still under the stats store's shared
    maintenance admission, and the overrun is recorded on the session. The
    kill is stubbed out so termination outlasts the reserve. Detects a probe
    that releases the admission (and so lets #386's drain proceed) while a
    child may still hold a stats.db descriptor."""
    access = env["access"]
    lock = _lock(env, "stats")
    held_during_wait = []

    def probe_lock():
        with open(lock, "r") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held_during_wait.append(True)
            else:
                fcntl.flock(fh, fcntl.LOCK_UN)
                held_during_wait.append(False)

    launched = []
    monkeypatch.setattr(access.subprocess, "Popen", _real_child_spy(
        access, launched, argv=("/bin/sleep", "0.8"), kill_noop=True,
        on_unbounded_wait=probe_lock))
    access._HEADER_CACHE.clear()
    started = time.monotonic()
    with pytest.raises(env["core"].StoreUnavailable) as info:
        with access.QueryService.session("stats"):
            pass  # pragma: no cover
    elapsed = time.monotonic() - started
    access._HEADER_CACHE.clear()
    assert info.value.reason == "unavailable"
    assert len(launched) == 1
    assert launched[0].returncode == 0       # it exited on its own, reaped
    assert elapsed >= 0.75
    assert held_during_wait == [True]
    overruns = info.value.admission_overruns
    assert [what for what, _s in overruns] == ["stats_header_probe"]
    assert overruns[0][1] > 0.1


def _write_access_record(env, **override):
    st = os.stat(env["app"])
    payload = {"st_dev": st.st_dev, "st_ino": st.st_ino,
               "st_mode": st.st_mode, "st_uid": st.st_uid}
    payload.update(override)
    record = env["app"] / "data-dir-access.json"
    record.write_text(json.dumps(payload))
    os.chmod(record, 0o600)
    return record


def _foreign_record_owner(env, monkeypatch):
    """Report the access record's OPENED descriptor as owned by another user,
    as when another user replaced it (a test cannot chown without root). Only
    the descriptor's ``fstat`` lies: a check that trusts a path ``lstat``
    taken before the open would still accept the record."""
    core = env["core"]
    ino = os.stat(env["app"] / "data-dir-access.json").st_ino
    real = core.os.fstat

    def fstat(fd):
        st = real(fd)
        if st.st_ino == ino:
            fields = list(st)
            fields[4] = st.st_uid + 1          # st_uid
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(core.os, "fstat", fstat)


@pytest.mark.parametrize("case", ["permissive_no_record", "record_foreign_owner"])
def test_data_dir_access_policy_refuses(env, monkeypatch, case):
    """AD20 controls: a permissive data directory is accepted only with the
    owner's matching, user-owned access record, so a 0755 directory on an
    enforcing filesystem (where 0644 sidecars would be world-readable) never
    passes, and a stale record (another inode or mode, as after a remount),
    one another user replaced, or a symlink to a matching record elsewhere
    does not either. The record is judged through its opened descriptor
    (``O_NOFOLLOW``, ``fstat``). Each refuses `unavailable` without a write
    (detects a check that infers unenforced modes or trusts any record)."""
    os.chmod(env["app"], 0o755)
    store = "stats"
    if case == "sidecar_no_record":
        store = "cache"
        holder = sqlite3.connect(_path(env, "cache"))
        holder.execute("SELECT count(*) FROM sqlite_master").fetchone()
        assert pathlib.Path(f"{_path(env, 'cache')}-shm").exists()
    else:
        holder = None
    if case == "record_other_inode":
        _write_access_record(env, st_ino=os.stat(env["app"]).st_ino + 1)
    elif case == "record_other_mode":
        _write_access_record(env, st_mode=os.stat(env["app"]).st_mode | 0o2)
    elif case == "record_foreign_owner":
        _write_access_record(env)
        _foreign_record_owner(env, monkeypatch)
    elif case == "record_symlink":
        target = _write_access_record(env)
        elsewhere = env["root"] / "planted-access.json"
        target.rename(elsewhere)
        target.symlink_to(elsewhere)
    try:
        before = _listing(env["root"])
        with pytest.raises(env["core"].StoreUnavailable) as info:
            with env["access"].QueryService.session(store, policy="command"):
                pass  # pragma: no cover
        assert info.value.reason == "unavailable"
        assert _listing(env["root"]) == before
    finally:
        if holder is not None:
            holder.close()


@pytest.mark.parametrize("err, mints", [("EACCES", False), ("EPERM", True)])
def test_data_dir_access_record_on_chmod_error(env, monkeypatch, err, mints):
    """AD20 (revision 20): a ``chmod`` of the user-owned data directory that
    raises ``EPERM``, ``ENOTSUP`` or ``EOPNOTSUPP`` is how Linux ``vfat`` and
    ``exfat`` refuse mode changes, so the owner mints the access record and
    the query then accepts the directory (detects every query refusing, and
    every facade falling back to JSONL, on such a mount). Any other error
    (``EIO``, ``EACCES``) is an ordinary hardening failure: no record, and
    the query keeps refusing (detects an owner that records any permissive
    directory it failed to harden)."""
    access, core = env["access"], env["core"]
    os.chmod(env["app"], 0o755)
    real = core.os.chmod
    app = os.fspath(env["app"])
    code = getattr(errno, err)

    def chmod(target, mode, *a, **kw):
        if os.fspath(target) == app:
            raise OSError(code, os.strerror(code), app)
        return real(target, mode, *a, **kw)

    monkeypatch.setattr(core.os, "chmod", chmod)
    with core.establish_authority("process"):
        core.ensure_dirs()
    record = env["app"] / "data-dir-access.json"
    assert record.exists() is mints
    if mints:
        assert stat_mode(record) == 0o600
        with access.QueryService.session("stats", policy="command") as s:
            s.conn.execute("SELECT 1").fetchall()
        return
    with pytest.raises(core.StoreUnavailable) as info:
        with access.QueryService.session("stats", policy="command"):
            pass  # pragma: no cover
    assert info.value.reason == "unavailable"


def stat_mode(p):
    return os.stat(p).st_mode & 0o777


def test_legacy_stats_readable_with_obligation(env):
    """Spec 5.6 / AD8: a legacy store a deferred migration keeps below the
    cutover baseline stays readable, carrying legacy_migration_pending."""
    core = env["core"]
    fixture = (REPO / "tests/fixtures/migrations/per-migration/"
               "009_recompute_five_hour_blocks_dedup_fix")
    path = _path(env, "stats")
    for suffix in ("", "-wal", "-shm", "-journal"):
        pathlib.Path(f"{path}{suffix}").unlink(missing_ok=True)
    shutil.copyfile(fixture / "pre.sqlite", path)
    shutil.copyfile(fixture / "pre-cache.sqlite", _path(env, "cache"))
    for suffix in ("-wal", "-shm"):
        pathlib.Path(f"{_path(env, 'cache')}{suffix}").unlink(missing_ok=True)
    with core.establish_authority("process"):
        try:
            core.open_db().close()
        except BaseException:
            pass
    with contextlib.closing(sqlite3.connect(path)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version <= core.LEGACY_STATS_HEAD
    with env["access"].QueryService.session("stats") as s:
        r = s.readiness["primary"]
        assert r.readable
        assert "legacy_migration_pending" in r.obligations


def _write_stats(env, sql, params=()):
    conn = sqlite3.connect(_path(env, "stats"))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("obligation", ["quota_projection_incomplete", "legacy_migration_pending"])
def test_obligation_predicates(env, obligation):
    """Detects a readable store whose outstanding owner work is invisible to
    the owner (spec 5.5), so nothing would ever drain it."""
    core, db = env["core"], env["db"]
    store = "cache" if obligation in ("migration_error_sentinel",
                                      "codex_maintenance_debt") else "stats"
    if obligation == "quota_projection_incomplete":
        _write_stats(env, "INSERT OR REPLACE INTO "
                          "stats_quota_projection_state(id, incomplete) "
                          "VALUES (1, 1)")
    elif obligation == "content_revision_missing":
        conn = sqlite3.connect(_path(env, "stats"))
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND name LIKE 'trg_content_revision_%'")]
        for name in names:
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DROP TABLE stats_content_revision_scopes")
        conn.execute("DROP TABLE stats_content_revision")
        conn.commit()
        conn.close()
    elif obligation == "legacy_migration_pending":
        _stamp(_path(env, "stats"), core.LEGACY_STATS_HEAD)
    elif obligation == "migration_error_sentinel":
        first = db._CACHE_MIGRATIONS[0].name
        pathlib.Path(core.MIGRATION_ERROR_LOG_PATH).write_text(
            f"[2026-01-01T00:00:00Z] cache.db:{first}\nboom\n\n")
    else:
        conn = sqlite3.connect(_path(env, "cache"))
        conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, ?)",
                     (env["cache"].CODEX_FINALIZATION_DEBT_KEY, "x"))
        conn.commit()
        conn.close()
    with env["access"].QueryService.session(store) as s:
        r = s.readiness["primary"]
    assert r.readable
    assert obligation in r.obligations


@pytest.mark.parametrize("store", ["stats"])
@pytest.mark.parametrize("artifact", ["marker", "pending"])
def test_diagnostic_admission_refuses_claimed_recovery(env, store, artifact,
                                                       monkeypatch):
    """N2: a repair marker or pending quarantine refuses a diagnostic session
    AND the metadata reader with `maintenance` before any connection exists:
    a destructive recovery that claimed its marker must see no new handle."""
    path = _path(env, store)
    target = ((env["store"]._stats_repair_marker(path) if store == "stats"
               else env["db"]._repair_marker_path(path))
              if artifact == "marker"
              else env["db"]._quarantine_pending_path(path))
    target.write_text("{}")
    connects = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: connects.append(a) or real(*a, **k))
    access = env["access"]
    for opener in (lambda: access.QueryService.session(store,
                                                       policy="diagnostic"),
                   lambda: access.QueryService.metadata(store)):
        with pytest.raises(env["core"].StoreUnavailable) as info:
            with opener():
                pass  # pragma: no cover
        assert info.value.reason == "maintenance"
    assert connects == []


def _dead_pid() -> int:
    """A PID that names no process: a child that has exited and been reaped."""
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


def _write_owner_record(marker, owner):
    """Write ``marker`` as the repair owner records it: ``live`` (this
    process, its real start identity), ``reused`` (this live PID with another
    process's start identity), ``dead`` (a reaped PID), ``overflow`` (a
    legacy or corrupt PID beyond a C int) or ``unreadable`` (a record that
    does not decode)."""
    db = sys.modules["_cctally_db"]
    if owner == "unreadable":
        marker.write_text("{}")
        return
    pid = {"dead": _dead_pid(), "overflow": 2 ** 40}.get(owner, os.getpid())
    start = (db._process_start_identity(os.getpid()) if owner == "live"
             else "proc:1")
    assert start, "premise: this platform reports a process start identity"
    marker.write_text(json.dumps({
        "version": db._REPAIR_OWNER_VERSION, "pid": pid,
        "process_start": start, "claim_id": f"test-{owner}"}))


@pytest.mark.parametrize(("owner", "query_reason"), [("live", "maintenance"), ("dead", "recovery_pending")])
def test_query_classifies_a_cache_repair_marker_by_its_owner(
        env, monkeypatch, owner, query_reason):
    """R32-1 (#787 / #861 revision 32): a cache.db repair marker whose owner
    record decodes and names a live PID is a repair in progress, refused as
    `maintenance` as today's owner open reported it, so the facades keep
    their direct-JSONL fallback; a marker with no decodable record or a dead
    owner, and a pending quarantine without a marker, stay
    `recovery_pending` (the owner's to recover). Diagnostic sessions keep
    `maintenance` for every marker. Detects a query that reports a live
    repair as an owner-resolved state (the dashboard then kept an empty
    frame where `main` read the transcripts), one that reports a dead
    owner's marker as maintenance (nothing ever recovers it), and a query
    scope that spawns a process to read the owner's start identity."""
    path = _path(env, "cache")
    db, access = env["db"], env["access"]
    if owner == "pending":
        db._quarantine_pending_path(path).write_text("{}")
    else:
        _write_owner_record(db._repair_marker_path(path), owner)

    def no_process(*_a, **_k):
        raise AssertionError("a query scope created a process")

    monkeypatch.setattr(subprocess, "run", no_process)
    monkeypatch.setattr(subprocess, "Popen", no_process)
    for policy, expected in (("interactive", query_reason),
                             ("command", query_reason),
                             ("diagnostic", "maintenance")):
        with pytest.raises(env["core"].StoreUnavailable) as info:
            with access.QueryService.session("cache", policy=policy):
                pass  # pragma: no cover
        assert (info.value.reason, policy) == (expected, policy)
        text = str(info.value)
        assert (("maintenance is in progress" in text)
                is (expected == "maintenance")), text


def test_an_owner_conversations_open_refused_at_cache_closes_its_connection(
        env, monkeypatch):
    """The owner's conversations open attaches cache.db; while another
    process repairs cache.db that attach is refused, and the writer
    connection it had opened must close before the refusal propagates.
    Detects the leak the Task C recorder caught (R32-V5 live-owner state
    under `dashboard --no-sync`): the abandoned connection was closed later
    by the garbage collector, inside a request's query scope, and that
    close checkpointed and deleted conversations.db-wal/-shm, owner work
    a query scope must never do."""
    store, cache = env["store"], env["cache"]
    opened = []
    real_open_index = store.open_index

    def recording_open_index(name, *args, **kwargs):
        conn = real_open_index(name, *args, **kwargs)
        if name == "conversations":
            opened.append(conn)
        return conn

    monkeypatch.setattr(store, "open_index", recording_open_index)
    _write_owner_record(env["db"]._repair_marker_path(_path(env, "cache")),
                        "live")
    with env["core"].establish_authority("process"):
        with pytest.raises(sqlite3.DatabaseError,
                           match="maintenance is in progress"):
            cache.open_conversations_db()
    assert opened, "premise: the owner opened a conversations connection"
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")


# ── group 3: TEMP, ATTACH and identity ───────────────────────────────────


def _conv_session(env, **kw):
    return env["access"].QueryService.session(
        "conversations", attach=("cache",), **kw)


def _commit_conversations_meta(env, key):
    conn = sqlite3.connect(_path(env, "conversations"), timeout=5)
    conn.execute("INSERT INTO cache_meta(key, value) VALUES (?, 'v')", (key,))
    conn.commit()
    conn.close()


def test_interleaving_commit_between_identity_and_temp(env, monkeypatch):
    """Detects a split snapshot: a writer commit after the identity reads and
    before the TEMP build must not be visible to the session."""
    cache = env["cache"]
    real = cache.scope_conversations_db_to_account

    def interleaved(conn, account, **kw):
        _commit_conversations_meta(env, "interleave-a")
        return real(conn, account, **kw)

    monkeypatch.setattr(cache, "scope_conversations_db_to_account",
                        interleaved)
    with _conv_session(env, account="unattributed") as s:
        assert s.conn.execute("SELECT 1 FROM main.cache_meta WHERE key = "
                              "'interleave-a'").fetchone() is None


def _replace_same_content(path: pathlib.Path):
    tmp = path.with_name(path.name + ".replacement")
    shutil.copyfile(path, tmp)
    os.replace(tmp, path)


@pytest.mark.parametrize("point", ["pre_open"])
def test_replaced_file_fails_binding(env, monkeypatch, point):
    """Detects an identity bound to a file other than the one read: a
    same-content (repeated incarnation) replacement between the pre-open
    stat and the open, or between the open and the post-read stat, retries
    once and then raises busy, never yielding an identity."""
    access = env["access"]
    path = _path(env, "cache")
    replaced = []
    if point == "pre_open":
        real = access._connect_ro

        def connect(store, p, policy, tag):
            _replace_same_content(path)
            replaced.append(1)
            return real(store, p, policy, tag)
        monkeypatch.setattr(access, "_connect_ro", connect)
    else:
        real = access._read_store

        def read(conn, store, schema, **kw):
            out = real(conn, store, schema, **kw)
            _replace_same_content(path)
            replaced.append(1)
            return out
        monkeypatch.setattr(access, "_read_store", read)
    yielded = []
    with pytest.raises(env["core"].StoreUnavailable) as info:
        with access.QueryService.session("cache") as s:
            yielded.append(s.identity)  # pragma: no cover
    assert info.value.reason == "busy"
    assert replaced == [1, 1]
    assert yielded == []


def test_attached_cache_admission_order(env, monkeypatch):
    """Detects attached-cache admission in the wrong lock order (conversations
    maintenance, then cache maintenance — the full opener's order)."""
    access = env["access"]
    order = []
    real = access._admit
    monkeypatch.setattr(access, "_admit",
                        lambda store, policy: order.append(store)
                        or real(store, policy))
    with _conv_session(env):
        pass
    assert order == ["conversations", "cache"]
    for held in ("conversations", "cache"):
        order.clear()
        fh = open(_lock(env, held), "r")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            with pytest.raises(env["core"].StoreUnavailable) as info:
                with _conv_session(env):
                    pass  # pragma: no cover
        finally:
            fh.close()
        assert info.value.reason == "maintenance"
        assert order[-1] == held


# ── QueryService entry readers (spec 5.11) ───────────────────────────────

_READERS = ["entries", "claude_session_entries", "codex_entries"]
_FACADES = {"entries": "get_entries",
            "claude_session_entries": "get_claude_session_entries",
            "codex_entries": "get_codex_entries"}


def _seed_claude_rows(env):
    conn = sqlite3.connect(_path(env, "cache"))
    try:
        for i, ts in enumerate(("2026-11-01T10:00:00+00:00",
                                "2026-11-02T11:00:00+00:00")):
            conn.execute(
                "INSERT INTO session_entries(source_path, line_offset, "
                "timestamp_utc, model, input_tokens, output_tokens) "
                "VALUES (?, ?, ?, 'claude-opus-4-1', 10, 20)",
                (f"/p/projects/-x/{i}.jsonl", i, ts))
        conn.commit()
    finally:
        conn.close()


def _forbid_owner_reach(env, monkeypatch):
    cache = env["cache"]
    for name in ("sync_cache", "sync_codex_cache", "open_cache_db",
                 "_collect_entries_direct", "_collect_codex_entries_direct",
                 "_direct_parse_claude_session_entries"):
        monkeypatch.setattr(cache, name, lambda *a, _n=name, **k: pytest.fail(
            f"query reader reached {_n}"))


@pytest.mark.parametrize("reader", _READERS[:1])
def test_query_entry_readers_match_facade_without_sync(env, monkeypatch,
                                                       reader):
    """Detects a pure query reader that syncs, opens the full opener, falls
    back to direct JSONL or leaves an owner effect, or that reads different
    rows than the facade's kernel over the same retained cache."""
    import datetime as dt
    core, access = env["core"], env["access"]
    _seed_claude_rows(env)
    start = dt.datetime(2026, 10, 30, tzinfo=dt.timezone.utc)
    end = dt.datetime(2026, 11, 5, tzinfo=dt.timezone.utc)
    with core.establish_authority("process"):
        expected = getattr(env["cache"], _FACADES[reader])(
            start, end, skip_sync=True)
    if reader != "codex_entries":
        assert len(expected) == 2
    _forbid_owner_reach(env, monkeypatch)
    before = _listing(env["root"])
    with core.establish_authority("query"):
        got = getattr(access.QueryService, reader)(start, end)
    assert got == expected
    _assert_only_allowed_effects(env, "cache", before)


def _install_legacy_fixture(env):
    fixture = (REPO / "tests/fixtures/migrations/per-migration/"
               "009_recompute_five_hour_blocks_dedup_fix")
    for store, name in (("stats", "pre.sqlite"), ("cache", "pre-cache.sqlite")):
        path = _path(env, store)
        for suffix in ("", "-wal", "-shm", "-journal"):
            pathlib.Path(f"{path}{suffix}").unlink(missing_ok=True)
        shutil.copyfile(fixture / name, path)


def _legacy_facade_read(env, monkeypatch):
    """Today's facade read: the entries read on the owner connection."""
    cache = env["cache"]

    def owner_read(read, *, account_key, fallback):
        conn = cache.open_cache_db()
        try:
            return read(conn)
        finally:
            conn.close()

    monkeypatch.setattr(cache, "_facade_session_read", owner_read)


@pytest.mark.parametrize("argv", [["report", "--json"]])
def test_cli_legacy_store_output_unchanged(env, monkeypatch, capsys, argv):
    """AD8 / 5.11: on a deferred-legacy store (user_version <= 13 behind the
    cutover baseline) `report` and `weekly` print byte-for-byte what they
    printed when their reads ran on the owner connections (detects a query
    phase that refuses, re-reads or re-buckets a legacy store)."""
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-06-01T00:00:00Z")
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    main = env["ns"]["main"]
    _install_legacy_fixture(env)
    with monkeypatch.context() as m:
        _legacy_facade_read(env, m)
        rc_owner = main(list(argv))
    owner = capsys.readouterr().out
    _install_legacy_fixture(env)
    rc_session = main(list(argv))
    session = capsys.readouterr().out
    assert (rc_session, session) == (rc_owner, owner)


def _observe(env):
    events = []
    env["core"].CAPABILITY_OBSERVERS.append(events.append)
    return events


_CODEX_QUOTA_NO_SYNC = [["history"], ["statusline"], ["forecast"], ["blocks"],
                        ["breakdown", "--reset-at", "2026-11-01T00:00:00Z"]]


@pytest.mark.parametrize("sub", _CODEX_QUOTA_NO_SYNC[:1], ids=lambda s: s[0])
def test_codex_quota_no_sync_still_reconciles(env, monkeypatch, capsys, sub):
    """Spec 5.11: `--no-sync` suppresses exactly today's ingestion, and
    `codex quota` keeps its projection reconcile under `--no-sync` (detects a
    refresh phase that drops the reconcile with the ingest)."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    events = _observe(env)
    try:
        env["ns"]["main"](["codex", "quota", *sub, "--no-sync"])
    finally:
        env["core"].CAPABILITY_OBSERVERS.remove(events.append)
    capsys.readouterr()
    entries = [e.entry for e in events]
    assert "reconcile_codex_quota_projection" in entries
    assert not [e for e in entries if e.startswith("sync_")], entries


@pytest.mark.parametrize("argv", ([["forecast", "--no-sync"]] + [
    ["codex", "quota", *sub, "--no-sync"] for sub in _CODEX_QUOTA_NO_SYNC])[:1])
def test_no_sync_suppresses_only_ingest(env, monkeypatch, capsys, argv):
    """`--no-sync` suppresses only the ingest: no `sync_*` owner entry runs,
    while the startup phase's owner opens still do (create, migrate, recover
    as today). The stats store is absent, so the startup phase has to run
    (AD2 reads a ready store without the owner opener)."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    _path(env, "stats").unlink()
    events = _observe(env)
    try:
        env["ns"]["main"](list(argv))
    finally:
        env["core"].CAPABILITY_OBSERVERS.remove(events.append)
    capsys.readouterr()
    entries = [e.entry for e in events]
    assert not [e for e in entries if e.startswith("sync_")], entries
    assert {"open_db", "open_cache_db"} & set(entries), entries
    assert all(e.authority in ("process", "query", "diagnostic")
               for e in events)


def _stats_write_now(env) -> "str | None":
    """One stats.db write that must not wait: ``timeout=0`` makes a SHARED
    lock still held by a query session fail the commit at once. Returns
    None on success, else the SQLite error."""
    conn = sqlite3.connect(str(_path(env, "stats")), timeout=0,
                           isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO t787_writer VALUES (1)")
        conn.execute("COMMIT")
        return None
    except sqlite3.OperationalError as exc:
        return str(exc)
    finally:
        conn.close()


def _arm_stats_writer(env):
    conn = sqlite3.connect(str(_path(env, "stats")))
    try:
        conn.execute("CREATE TABLE t787_writer (x INTEGER)")
        conn.commit()
    finally:
        conn.close()


# Each command's step right after one of its stats reads returned and
# before the command continues: the forecast inputs read and the project
# command's subscription-week walk.
_COMPUTE_HOOKS = {
    "forecast": (["forecast", "--no-sync", "--json"],
                 "_load_forecast_inputs", "after"),
    "project": (["project", "--json"], "_compute_subscription_weeks",
                "after"),
}


@pytest.mark.parametrize("command", sorted(_COMPUTE_HOOKS)[:1])
def test_stats_writer_commits_while_cli_command_computes(
        env, monkeypatch, capsys, command):
    """AD21: a CLI command reads stats.db in short read units, so a
    `record-usage` style stats write commits immediately while the command
    computes between its reads, and a ready store's reads never take the
    owner opener (detects a session or owner connection held across the
    command's computation, which on a rollback-journal stats.db holds
    SHARED and makes every status-line write wait or fail)."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-06-01T00:00:00Z")
    argv, hook, when = _COMPUTE_HOOKS[command]
    _arm_stats_writer(env)
    ns = env["ns"]
    original = ns[hook]
    outcomes = []

    def computing(*args, **kwargs):
        if when == "before":
            outcomes.append(_stats_write_now(env))
        result = original(*args, **kwargs)
        if when == "after":
            outcomes.append(_stats_write_now(env))
        return result

    monkeypatch.setitem(ns, hook, computing)
    events = _observe(env)
    try:
        rc = ns["main"](list(argv))
    finally:
        env["core"].CAPABILITY_OBSERVERS.remove(events.append)
    capsys.readouterr()
    assert rc == 0
    assert outcomes and all(o is None for o in outcomes), outcomes
    entries = [e.entry for e in events]
    assert "open_db" not in entries, entries


def test_stats_writer_commits_while_dashboard_computes(env, monkeypatch):
    """AD21, the dashboard twin of the test above (#787 / #861 I3b): while
    the dashboard's snapshot build computes between its captures (after the
    weekly and daily panel reads return), a `record-usage` style stats write
    commits at once. Detects a session or transaction held across the
    dashboard build, which on a rollback-journal stats.db holds SHARED and
    makes every status-line write wait or fail for the build's duration.
    The source build's post-capture Codex fold is the third point (I5b),
    and inside the Codex capture group, after its quota observations, the
    fourth (AD29): the group reads stats per statement, as base did
    (`_cctally_tui.py:4544-4555`), so no stats session is held across the
    capture either. Detects a stats session held for the capture group,
    which on a large install stalls `record-usage` and the status line's
    fail-fast reader behind a capture of several seconds."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    _arm_stats_writer(env)
    ns, core = env["ns"], env["core"]
    cctally = sys.modules["cctally"]
    tui = sys.modules["_cctally_tui"]
    sources = sys.modules["_cctally_dashboard_sources"]
    outcomes = []
    # (module, hook, write before the call): the panels write after their
    # reads return, the fold before it runs (its capture just rolled back),
    # the capture group after its quota observations (it is mid-capture).
    for module, hook, before in (
            (cctally, "_dashboard_build_weekly_periods", False),
            (cctally, "_dashboard_build_daily_panel", False),
            (tui, "build_codex_source_state_from_capture", True),
            (sources, "_cached_codex_quota_observations", False)):
        original = getattr(module, hook)

        def computing(*args, _original=original, _before=before, **kwargs):
            if _before:
                outcomes.append(_stats_write_now(env))
            result = _original(*args, **kwargs)
            if not _before:
                outcomes.append(_stats_write_now(env))
            return result

        monkeypatch.setattr(module, hook, computing)
    now = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
    with core.establish_authority("process"):
        with core.operation_boundary("snapshot-build"):
            ns["_tui_build_snapshot"](
                now_utc=now, skip_sync=True, precompute_envelope=True,
                runtime_bind="127.0.0.1")
    assert len(outcomes) >= 4, "non-vacuity: a hooked build step did not run"
    assert all(o is None for o in outcomes), outcomes


def _observe_build(env, monkeypatch):
    """One ordered log, across threads, of every query session's ENCLOSING
    authority (``_session`` narrows on entry, so the authority inside it is
    always its own) and every owner-entry capability event."""
    access, core = env["access"], env["core"]
    log: list = []
    guard = threading.Lock()
    real_session = access._session

    @contextlib.contextmanager
    def observed(primary, **kwargs):
        a = core.current_authority()
        with guard:
            log.append(("session", primary, a.kind if a else None,
                        kwargs.get("policy")))
        with real_session(primary, **kwargs) as s:
            yield s

    # AD28: the Doctor precompute's gather is owner work at `process`; its
    # window is marked so its diagnostic sessions are judged as such.
    cctally = sys.modules["cctally"]
    real_gather = cctally.doctor_gather_state

    def gather(*a, **k):
        auth = core.current_authority()
        with guard:
            log.append(("doctor", "begin", auth.kind if auth else None))
        try:
            return real_gather(*a, **k)
        finally:
            with guard:
                log.append(("doctor", "end", None))

    monkeypatch.setitem(cctally.__dict__, "doctor_gather_state", gather)

    # #973 spec 5.9: the Doctor payload memo keys on the quota conflict
    # revision, read by the same Doctor precompute just before its memo
    # lookup, through a Doctor diagnostic session; it is that precompute's
    # window too.
    doctor_mod = sys.modules.get("_cctally_doctor")
    real_dependency = getattr(doctor_mod, "codex_quota_conflict_dependency",
                              None)
    if real_dependency is not None:
        def dependency(*a, **k):
            auth = core.current_authority()
            with guard:
                log.append(("doctor", "begin", auth.kind if auth else None))
            try:
                return real_dependency(*a, **k)
            finally:
                with guard:
                    log.append(("doctor", "end", None))

        monkeypatch.setattr(doctor_mod, "codex_quota_conflict_dependency",
                            dependency)

    def observer(ev):
        with guard:
            log.append(("entry", ev.entry, ev.authority, ev.permitted))

    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        a = core.current_authority()
        factory = kwargs.get("factory")
        with guard:
            log.append(("connect", str(database),
                        getattr(factory, "__name__", None),
                        a.kind if a else None))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(access, "_session", observed)
    monkeypatch.setattr(sqlite3, "connect", connect)
    core.CAPABILITY_OBSERVERS.append(observer)
    return log, lambda: core.CAPABILITY_OBSERVERS.remove(observer)


def _doctor_window(log):
    """Indices of the log entries inside a Doctor gather (AD28)."""
    inside, depth = set(), 0
    for i, e in enumerate(log):
        if e[:2] == ("doctor", "begin"):
            depth += 1
        elif e[:2] == ("doctor", "end"):
            depth -= 1
        elif depth:
            inside.add(i)
    return inside


def _assert_build_reads_under_query(log, app_dir):
    sessions = [e for e in log if e[0] == "session"]
    assert sessions, "non-vacuity: the build opened no query session"
    doctor = _doctor_window(log)
    # The build's reads narrow to query. The Doctor precompute's gather runs
    # at `process` outside the narrowed reads (AD28), and its database legs
    # open diagnostic sessions there.
    gathers = [e for e in log if e[:2] == ("doctor", "begin")]
    assert {e[2] for e in gathers} <= {"process"}, gathers
    build_reads = [e for i, e in enumerate(log)
                   if e[0] == "session" and i not in doctor]
    doctor_reads = [e for i, e in enumerate(log)
                    if e[0] == "session" and i in doctor]
    assert {e[2] for e in build_reads} == {"query"}, build_reads
    assert all(e[2] == "process" and e[3] == "diagnostic"
               for e in doctor_reads), doctor_reads
    refused = [e for e in log if e[0] == "entry" and not e[3]]
    assert not refused, refused
    # The build's first read: its Doctor precompute (#862 §5.5 amendment 5a)
    # and its read-model owner phase both run before it, at `process`.
    first = next(i for i, e in enumerate(log)
                 if e[0] == "session" and i not in doctor)
    # A caller may mark where its build returned (``("build", "end")``): the
    # owner thread's own work after the build (the #862 read-model owner
    # tick) is at `process` by design and outside the window.
    end = next((i for i, e in enumerate(log) if e == ("build", "end")),
               len(log))
    owner_inside = [e for i, e in enumerate(log[first:end], start=first)
                    if e[0] == "entry" and e[2] == "process"
                    and i not in doctor]
    assert not owner_inside, (
        "an owner entry ran inside the snapshot build, after its first "
        f"query read: {owner_inside}")
    # Spec 5.4 / X16: under a query scope only session-factory connections,
    # `:memory:` and read-only files outside the data directory open.
    apps = {str(pathlib.Path(app_dir)), str(pathlib.Path(app_dir).resolve())}
    stray = [e for e in log if e[0] == "connect" and e[3] == "query"
             and e[2] != "_QueryConnection" and e[1] != ":memory:"
             and any(a in e[1] for a in apps)]
    assert not stray, stray


def test_dashboard_snapshot_build_reads_under_query(env, monkeypatch):
    """#787 / #861 spec 5.12, AD21: the dashboard's shared snapshot build
    narrows to `query(interactive)`. The owner opens (create, migrate,
    epoch deferral, worker launch) run at `process` before it, every store
    read inside it is a query session, and no owner entry is reached inside
    it. Detects a build that reads through owner openers or facades at
    `process`, which can create, migrate, recover or launch from a read."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    ns, core = env["ns"], env["core"]
    log, done = _observe_build(env, monkeypatch)
    now = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
    try:
        with core.establish_authority("process"):
            with core.operation_boundary("snapshot-build") as latch:
                snap = ns["_tui_build_snapshot"](
                    now_utc=now, skip_sync=True, precompute_envelope=True,
                    runtime_bind="127.0.0.1")
    finally:
        done()
    assert not latch.violated, latch.events
    assert snap.last_sync_error is None, snap.last_sync_error
    _assert_build_reads_under_query(log, env["app"])


def test_tui_sync_thread_build_reads_under_query(env, monkeypatch):
    """#787 / #861 spec 5.12: the TUI sync thread establishes `process`,
    refreshes (the ingest) at `process`, then builds its snapshot narrowed to
    `query`. Detects a TUI thread with no authority (every owner entry then
    raises once enforcement is final) and a build that reads through owner
    openers instead of query sessions."""
    ns = env["ns"]
    tui = sys.modules["_cctally_tui"]
    cctally = sys.modules["cctally"]
    log, done = _observe_build(env, monkeypatch)
    now = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
    outcomes: list = []
    built = threading.Event()
    real_build = cctally._tui_build_snapshot

    def build(**kwargs):
        try:
            outcomes.append(real_build(**kwargs))
        except BaseException as exc:  # noqa: BLE001 — recorded, re-raised
            outcomes.append(exc)
            raise
        finally:
            log.append(("build", "end"))
            built.set()

    monkeypatch.setattr(cctally, "_tui_build_snapshot", build)
    ref = ns["_SnapshotRef"](tui._tui_empty_snapshot(now))
    thread = tui._TuiSyncThread(ref, 60.0, skip_sync=False, now_utc=now)
    thread.start()
    try:
        assert built.wait(60), "the TUI sync thread never built"
    finally:
        thread.stop()
        done()
    assert len(outcomes) == 1 and not isinstance(outcomes[0], BaseException), (
        outcomes)
    assert outcomes[0].last_sync_error is None, outcomes[0].last_sync_error
    assert [e for e in log if e[0] == "entry" and e[1] == "sync_cache"], (
        "non-vacuity: the refresh did not ingest")
    _assert_build_reads_under_query(log, env["app"])


def _touch_stats_key(env):
    """Move stats.db's stat key without changing its content, as any stats
    commit does: the next query open must probe the header again (AD19)."""
    path = _path(env, "stats")
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


#: Real seconds a controlled clock may run before it gives up and follows
#: real time (`_ControlledClock.overran`), so a wait looping on it ends at
#: its real bound instead of spinning. A whole dashboard build takes about
#: one to three seconds under a loaded full run, and this stays well under
#: the suite's 120 s per-test timeout, so such a test fails on `overran`
#: rather than being killed with its worker.
_CLOCK_WATCHDOG_S = 60.0


class _ControlledClock:
    """A `time.monotonic` that moves only when the test advances it. Every
    admission deadline, budget debit and measured span then reads the same
    controlled time, so an admission's elapsed time is exactly the delay the
    test injected however loaded the machine is, and the AD29 arithmetic is
    asserted exactly instead of within a wall-clock slack (I5h-2: a span of
    0.548 s under parallel load overran the 0.5 s budget).

    One clock serves every caller that looks `time.monotonic` up when it
    runs, so every deadline on these builds' path, including a caller's
    `admit_by`, is in one scale. A reference bound at import, before the
    clock is installed (`_lib_wal_checkpoint.CLOCK`, a ``clock=
    time.monotonic`` default, `_rank1_clock`), keeps the real clock; none is
    on that path. A read costs `step` only on the thread that installed the
    clock, which also alone records `last`, so another thread's read cannot
    move the test's own arithmetic. Two guards keep it to
    the test (#1111). When the test ends it is released, and from then on
    it is the real clock: anything that captured it, such as a default
    argument bound during the test (``clock=time.monotonic``), agrees with
    every deadline later taken from `time.monotonic`. And once it has run
    `_CLOCK_WATCHDOG_S` real seconds it is released early and records
    `overran`, so a wait looping on it ends at its real bound. While it is
    frozen, a wait for a contended lock outside admission (Doctor's
    maintenance-lock poll) is bounded by the watchdog rather than by its own
    allowance; the isolated store these tests build holds no contended
    lock."""

    def __init__(self, start: float, real):
        self.now = start
        self.step = 0.0         # seconds each read costs (a descheduling)
        self.last = start       # the value the latest read returned
        self.live = False       # True while installed (`_controlled_clock`)
        self.overran = False
        self._real = real
        self._installed = real()
        self._thread = threading.get_ident()

    def __call__(self) -> float:
        if self.live and self._real() - self._installed > _CLOCK_WATCHDOG_S:
            self.overran, self.live = True, False
        if not self.live:
            return self._real()
        now = self.now
        if threading.get_ident() == self._thread:
            self.last = now
            self.now += self.step
        return now

    def advance(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


#: Float rounding only: under `_ControlledClock` the debits and the spans
#: are the same sums of injected delays.
_CLOCK_EXACT_S = 1e-9


def _controlled_clock(monkeypatch) -> _ControlledClock:
    """Replace `time.monotonic` (read by `_cctally_core`'s deadlines and
    budget, `_cctally_store_access` and `_time_admissions`) for the test.
    Real sleeps still pass (a bounded interactive lock poll still ends);
    they just cost the controlled clock nothing."""
    real = time.monotonic
    clock = _ControlledClock(real(), real)
    monkeypatch.setattr(clock, "live", True)     # undone last: released
    monkeypatch.setattr(time, "monotonic", clock)
    return clock


def _slow_admission(env, monkeypatch, seconds, stores=("stats",),
                    inside=None, clock=None):
    """Inject an admission delay of up to `seconds` into each `stores`
    admission, bounded by that admission's own deadline (as a lock poll
    is): a real sleep, or under CLOCK an advance of the controlled clock.
    `inside(store)` runs within the admission after the delay. Returns the
    (store, absolute admission deadline, seconds left at entry) list."""
    access, core = env["access"], env["core"]
    real_admit = access._admit
    seen: list = []

    def slow_admit(store, policy):
        if store in stores:
            remaining = core.remaining_deadline()
            seen.append((store, core.admission_deadline(), remaining))
            delay = max(0.0, min(seconds, remaining or 0.0))
            if clock is not None:
                clock.advance(delay)
            else:
                time.sleep(delay)
            if inside is not None:
                inside(store)
        return real_admit(store, policy)

    monkeypatch.setattr(access, "_admit", slow_admit)
    return seen


def _time_admissions(env, monkeypatch):
    """Wall time of every outermost `_build_session` call (the body of one
    admission), successful or not."""
    access = env["access"]
    real_build = access._build_session
    depth = threading.local()
    spans: list = []

    def timed(*args, **kwargs):
        level = getattr(depth, "n", 0)
        depth.n = level + 1
        started = time.monotonic()
        try:
            return real_build(*args, **kwargs)
        finally:
            depth.n = level
            if level == 0:
                spans.append(time.monotonic() - started)

    monkeypatch.setattr(access, "_build_session", timed)
    return spans


def _spent(budget) -> float:
    return budget.total_s - budget.remaining_s


def test_admission_is_admitted_while_budget_remains_and_refused_after(
        env, monkeypatch):
    """5.3 / AD29: within one read unit, sessions are admitted while its
    budget remains, however long the computation between them (0.3 s of
    controlled time before each, so past 500 ms by the second), and refused once
    admission alone has spent it. Each nested stats admission is slowed by
    up to 150 ms and must run the AD19 probe (the stat key moved), which
    declines to spawn with less than its cleanup reserve left. Asserts the
    exact remaining budget after the refusal. Detects a wall-clock deadline
    (the second session is refused), a budget reset inside the unit or an
    omitted charge (no session is ever refused, and more than 500 ms of
    admission is spent), and a double charge (the remainder falls short of
    the total less the admissions' elapsed times)."""
    access, core = env["access"], env["core"]
    reserve = access._HEADER_PROBE_CLEANUP_RESERVE_S
    clock = _controlled_clock(monkeypatch)
    seen = _slow_admission(env, monkeypatch, 0.15, clock=clock)
    spans = _time_admissions(env, monkeypatch)
    admitted: list = []
    refusal = None
    with core.establish_authority("process"):
        with access.QueryService.session("cache"):
            budget = core.admission_budget()
            for _ in range(10):
                clock.advance(0.3)      # computation between sessions
                _touch_stats_key(env)
                entry = budget.remaining_s
                try:
                    with access.QueryService.session("stats") as s:
                        s.conn.execute("SELECT 1").fetchone()
                        admitted.append(entry)
                except core.StoreUnavailable as exc:
                    refusal = (entry, exc)
                    break
            left = budget.remaining_s
    assert len(admitted) >= 2, (admitted, refusal)
    assert refusal is not None, ("the budget was never spent", spans)
    entry, exc = refusal
    assert exc.reason == "unavailable", exc
    assert entry <= 0.15 + reserve + _CLOCK_EXACT_S, (entry, admitted)
    assert len(seen) == len(admitted) + 1, seen
    assert abs((budget.total_s - left) - sum(spans)) <= \
        _CLOCK_EXACT_S, (left, spans)
    assert sum(spans) <= 0.5 + _CLOCK_EXACT_S, spans


def _reusing_stats_reader(env):
    return env["access"].statement_reader(
        "stats", startup=False, reuse_connection=True)


def test_a_reused_stats_connection_holds_no_lock_between_units(env):
    """Detects a reused reader connection that keeps its read transaction
    (rollback-journal SHARED) between units: a status-line write must commit
    at once between two reads, and the next read sees it."""
    _arm_stats_writer(env)
    with env["core"].establish_authority("process"):
        reader = _reusing_stats_reader(env)
        try:
            before = reader.execute(
                "SELECT COUNT(*) FROM t787_writer").fetchone()[0]
            assert _stats_write_now(env) is None
            after = reader.execute(
                "SELECT COUNT(*) FROM t787_writer").fetchone()[0]
        finally:
            reader.close()
    assert (before, after) == (0, 1)


def test_a_reused_stats_connection_never_reads_a_replaced_file(env):
    """Detects a kept connection read after stats.db was replaced: it still
    names the old inode, so the next unit must open the file the path now
    names (the per-unit binding check, against the kept connection's own
    file)."""
    _arm_stats_writer(env)
    path = _path(env, "stats")
    with env["core"].establish_authority("process"):
        reader = _reusing_stats_reader(env)
        try:
            assert reader.execute(
                "SELECT COUNT(*) FROM t787_writer").fetchone()[0] == 0
            replacement = path.with_name(path.name + ".replacement")
            shutil.copyfile(path, replacement)
            conn = sqlite3.connect(str(replacement))
            conn.execute("INSERT INTO t787_writer VALUES (7)")
            conn.commit()
            conn.close()
            os.replace(replacement, path)
            rows = reader.execute("SELECT x FROM t787_writer").fetchall()
        finally:
            reader.close()
    assert [tuple(r) for r in rows] == [(7,)]


# --- #1218 §5.15: consecutive statements as one read unit -----------------


def test_a_read_group_ends_its_unit_when_the_block_raises(env):
    """Detects a stats.db lock left behind by a failed build step."""
    _arm_stats_writer(env)
    with env["core"].establish_authority("process"):
        reader = _reusing_stats_reader(env)
        try:
            with pytest.raises(ZeroDivisionError):
                with env["access"].read_group(reader):
                    reader.execute("SELECT 1 FROM t787_writer").fetchall()
                    raise ZeroDivisionError
            assert not reader.in_transaction
            assert _stats_write_now(env) is None
        finally:
            reader.close()


# --- #1216 §5.6: the doctor gather's kept cache and stats connections -----


def _count_query_connects(env, monkeypatch):
    """Fresh query connections per store (each `_connect_ro`)."""
    access = env["access"]
    connects: dict = {}
    real_connect = access._connect_ro

    def connect(store, path, policy, tag, **kwargs):
        connects[store] = connects.get(store, 0) + 1
        return real_connect(store, path, policy, tag, **kwargs)

    monkeypatch.setattr(access, "_connect_ro", connect)
    return connects


@contextlib.contextmanager
def _published_doctor_keeps(env):
    """The gather's publication (`_doctor_gather_state_admitted`), without
    the rest of the gather: one kept connection per store, closed at exit."""
    access = env["access"]
    keeps = {"cache": access._KeptConnection(),
             "stats": access._KeptConnection()}
    tokens = (access.DIAGNOSTIC_CACHE_KEEP.set(keeps["cache"]),
              access.DIAGNOSTIC_STATS_KEEP.set(keeps["stats"]))
    try:
        yield keeps
    finally:
        access.DIAGNOSTIC_STATS_KEEP.reset(tokens[1])
        access.DIAGNOSTIC_CACHE_KEEP.reset(tokens[0])
        for keep in keeps.values():
            keep.close()


def _kept_unit(env, store, keeps):
    return env["access"].QueryService.session(
        store, policy="diagnostic", keep=keeps[store])


_TAINTS = [
    ("temp write", lambda conn: conn.execute(
        "CREATE TEMP TABLE t1216_temp(x)")),
    ("pragma setter", lambda conn: conn.execute("PRAGMA cache_size=-4321")),
    ("function registration", lambda conn: conn.create_function(
        "f1216", 0, lambda: 1216)),
    # Review finding 5: a cursor from a factory that is not a cursor class
    # cannot be tracked, so a statement error it raises and the borrower
    # catches would never mark the unit failed.
    ("untrackable cursor factory", lambda conn: conn.cursor(
        lambda c: sqlite3.Cursor(c)).execute("SELECT 1216").fetchone()),
]


@pytest.mark.parametrize("store", ["cache"])
@pytest.mark.parametrize("taint", _TAINTS[:2], ids=[t[0] for t in _TAINTS][:2])
def test_a_tainting_unit_is_followed_by_exactly_one_reconnect(
        env, monkeypatch, store, taint):
    """#1216 §5.6 (review N4): detects a unit's connection-level change (a
    TEMP object, a PRAGMA setting, a registered function) reaching the
    gather's next unit on a kept connection. A tainted unit's connection is
    closed; the next unit connects once and is then kept again."""
    _label, act = taint
    access = env["access"]
    with env["core"].establish_authority("process"):
        with access.QueryService.session(store, policy="diagnostic") as s:
            default = s.conn.execute("PRAGMA cache_size").fetchone()[0]
    connects = _count_query_connects(env, monkeypatch)
    with env["core"].establish_authority("process"), \
            _published_doctor_keeps(env) as keeps:
        with _kept_unit(env, store, keeps) as session:
            session.conn.execute("SELECT COUNT(*) FROM sqlite_master")
        with _kept_unit(env, store, keeps) as session:
            act(session.conn)
        for _ in range(2):
            with _kept_unit(env, store, keeps) as session:
                session.conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master").fetchone()
        # The check runs last: reading `cache_size` is itself not a read
        # PRAGMA, so it would taint the unit it runs in.
        with _kept_unit(env, store, keeps) as session:
            conn = session.conn
            seen = [conn.execute("PRAGMA cache_size").fetchone()[0],
                    conn.execute(
                        "SELECT COUNT(*) FROM sqlite_temp_master").fetchone()[0]]
            try:
                conn.execute("SELECT f1216()").fetchone()
                seen.append("function survived")
            except sqlite3.OperationalError:
                pass
    assert seen == [default, 0]
    assert connects.get(store) == 2, connects


def test_a_doctor_keep_reconnects_to_a_replaced_cache_file(env, monkeypatch):
    """#1216 §5.6: detects the gather's kept cache connection read after
    cache.db was replaced (it still names the old inode); the next unit
    opens the file the path now names."""
    path = _path(env, "cache")
    connects = _count_query_connects(env, monkeypatch)
    with env["core"].establish_authority("process"), \
            _published_doctor_keeps(env) as keeps:
        with _kept_unit(env, "cache", keeps) as session:
            before = session.conn.execute(
                "SELECT COUNT(*) FROM cache_meta WHERE key = 't1216'"
            ).fetchone()[0]
        src = sqlite3.connect(str(path))
        replacement = path.with_name(path.name + ".replacement")
        dst = sqlite3.connect(str(replacement))
        src.backup(dst)
        src.close()
        dst.execute("INSERT INTO cache_meta(key, value) VALUES ('t1216', '1')")
        dst.commit()
        dst.close()
        os.replace(replacement, path)
        with _kept_unit(env, "cache", keeps) as session:
            after = session.conn.execute(
                "SELECT COUNT(*) FROM cache_meta WHERE key = 't1216'"
            ).fetchone()[0]
    assert (before, after) == (0, 1)
    assert connects.get("cache") == 2, connects


def test_a_kept_cache_unit_sees_another_writers_commit(env, monkeypatch):
    """#1216 §5.6: detects a kept connection that carries its read snapshot
    between units: a commit made between two units is visible to the
    second, which still reuses the connection."""
    path = _path(env, "cache")
    connects = _count_query_connects(env, monkeypatch)
    counts = []
    with env["core"].establish_authority("process"), \
            _published_doctor_keeps(env) as keeps:
        for value in ("1", None):
            with _kept_unit(env, "cache", keeps) as session:
                counts.append(session.conn.execute(
                    "SELECT COUNT(*) FROM cache_meta WHERE key = 't1216'"
                ).fetchone()[0])
            if value is not None:
                writer = sqlite3.connect(str(path), timeout=5)
                writer.execute(
                    "INSERT INTO cache_meta(key, value) VALUES ('t1216', ?)",
                    (value,))
                writer.commit()
                writer.close()
    assert counts == [0, 1]
    assert connects.get("cache") == 1, connects


def test_stats_hot_journal_after_precheck_is_unavailable(env, monkeypatch):
    """AD23: a `-journal` that turns hot after the precheck (a writer that
    died between the check and the connect) surfaces from the ``mode=ro``
    connection as SQLite's read-only rollback error. It is the precheck's
    typed refusal, never an unmapped ``DatabaseError`` (which a caller
    renders as a raw error or, in Doctor, an open failure), and the journal
    is never rolled back by the reader."""
    access, core = env["access"], env["core"]
    path = _path(env, "stats")
    journal = pathlib.Path(f"{path}-journal")
    writer = sqlite3.connect(path, isolation_level=None)
    try:
        # synchronous=OFF writes the journal header's magic at once (a
        # syncing writer zeroes it until commit), so the captured bytes are
        # a hot journal: a crashed writer's, waiting for rollback.
        writer.execute("PRAGMA synchronous=OFF")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("CREATE TABLE t787_hot_probe (x)")
        hot = journal.read_bytes()
        writer.execute("ROLLBACK")
    finally:
        writer.close()
    assert hot and not journal.exists()
    real = access._stats_journal_cleared

    def cleared_then_hot(p, policy):
        cleared = real(p, policy)
        journal.write_bytes(hot)
        return cleared

    monkeypatch.setattr(access, "_stats_journal_cleared", cleared_then_hot)
    try:
        with pytest.raises(core.StoreUnavailable) as info:
            with access.QueryService.session("stats", policy="command"):
                pass  # pragma: no cover
        assert info.value.store == "stats"
        assert info.value.reason == "unavailable"
        assert str(info.value) == "stats.db has a -journal side file"
        assert journal.read_bytes() == hot
    finally:
        journal.unlink(missing_ok=True)


def test_codex_quota_observations_surface_a_refused_cache(env):
    """A cache.db the query session refuses is unavailability, never "no
    quota observations": the loader raises the typed refusal for its
    caller's degraded path instead of returning ``()``, which every CLI
    surface would render as an empty quota history."""
    import _cctally_quota
    os.chmod(env["app"], 0o755)
    with pytest.raises(env["core"].StoreUnavailable) as info:
        _cctally_quota.load_codex_quota_observations()
    assert info.value.reason == "unavailable"


def _cli(env, capsys, argv):
    capsys.readouterr()
    rc = env["ns"]["main"](list(argv))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _crash_stats_writer(env, *, hot: bool):
    """A stats writer that dies mid-transaction (``os._exit``), as a crash
    leaves it. ``hot``: its pages spilled into the main file after the
    journal header was written, so the journal is hot and the main file is
    inconsistent until SQLite rolls it back. Otherwise a ``synchronous=FULL``
    writer (the stats policy) died before its first sync: the journal's
    header is still zero, so it is not hot and SQLite leaves it in place."""
    path = _path(env, "stats")
    pragmas = ("PRAGMA synchronous=OFF", "PRAGMA cache_size=5") if hot else (
        "PRAGMA synchronous=FULL",)
    rows = 400 if hot else 1
    code = "\n".join([
        "import os, sqlite3",
        f"c = sqlite3.connect({str(path)!r}, isolation_level=None)",
        *(f"c.execute({p!r})" for p in pragmas),
        "c.execute('BEGIN IMMEDIATE')",
        "c.execute('CREATE TABLE i2f_crash (x)')",
        ("c.execute(\"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 "
         f"FROM n WHERE i<{rows}) INSERT INTO i2f_crash SELECT "
         "randomblob(3000) FROM n\")"),
        "os._exit(0)",
    ])
    size = path.stat().st_size
    subprocess.run([sys.executable, "-c", code], check=True)
    journal = pathlib.Path(f"{path}-journal")
    assert journal.stat().st_size > 0
    assert (journal.read_bytes()[:8] != b"\0" * 8) is hot
    assert (path.stat().st_size > size) is hot


def _leave_stats_sidecar(env, state):
    path = _path(env, "stats")
    if state == "hot_journal":
        _crash_stats_writer(env, hot=True)
    elif state == "cold_journal":
        _crash_stats_writer(env, hot=False)
    elif state == "empty_wal":
        pathlib.Path(f"{path}-wal").write_bytes(b"")
    elif state == "shm_only":
        pathlib.Path(f"{path}-shm").write_bytes(b"\0" * 32768)
    else:
        raise AssertionError(state)


@pytest.mark.parametrize("state", ["hot_journal"])
def test_cli_reads_match_base_beside_crash_left_stats_sidecars(
        env, monkeypatch, capsys, state):
    """I2f item 2: a crash can leave a `-journal` beside the rollback-journal
    stats.db (hot, or with a still-zero header), and a stray zero-byte
    `-wal` or a lone `-shm` can survive the WAL era. SQLite's unix VFS
    treats the zero-byte `-wal` as absent and ignores `-shm` outside WAL
    mode, so base's read-write owner open read all four (rolling the hot
    journal back) and `report` / `project` / `weekly` printed what the
    pristine store printed (verified against base 858945466 on the runner).
    Detects those commands exiting 1 with `Error: stats.db could not be
    read`: the startup phase's owner opener settles the sidecars, and the
    query then reads (it never recovers anything itself, 5.4)."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    path = _path(env, "stats")
    for argv in (["report"], ["project"], ["weekly"]):
        expected = _cli(env, capsys, argv)
        assert expected[0] == 0, expected
        _leave_stats_sidecar(env, state)
        assert _cli(env, capsys, argv) == expected, argv
        for suffix in ("-journal", "-wal", "-shm"):
            assert not pathlib.Path(f"{path}{suffix}").exists(), suffix


_IMMEDIATE_PROBE = "\n".join([
    "import sqlite3, sys",
    "c = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)",
    "try:",
    "    c.execute('BEGIN IMMEDIATE')",
    "    print('acquired')",
    "except sqlite3.OperationalError as exc:",
    "    print('blocked', exc)",
])


def _immediate_from_another_process(path) -> str:
    return subprocess.run(
        [sys.executable, "-c", _IMMEDIATE_PROBE, str(path)],
        capture_output=True, text=True, timeout=60, check=True).stdout.strip()


@pytest.mark.parametrize("state", ["empty_wal"])
def test_sidecar_settlement_holds_the_exclusive_lock_throughout(
        env, monkeypatch, state):
    """#787 / #861 F2 (AD26, AD19): the stats startup phase removes inert
    sidecars only while SQLite's EXCLUSIVE lock on stats.db is held, so
    another process's `BEGIN IMMEDIATE` stays blocked until the settlement
    ends. Detects an in-process descriptor opened and closed on stats.db
    under that lock: on POSIX its close drops every fcntl lock this process
    holds on the inode, SQLite's included, and the sidecars are then
    unlinked while another process may already be writing the store."""
    access, core = env["access"], env["core"]
    path = _path(env, "stats")
    _leave_stats_sidecar(env, state)
    sidecars = {f"{path}{s}" for s in ("-journal", "-wal", "-shm")}
    seen: list = []
    real_unlink = pathlib.Path.unlink

    def unlink(self, *args, **kwargs):
        if (str(self) in sidecars and not seen and sys._getframe(1)
                .f_code.co_name == "_settle_inert_stats_sidecars"):
            seen.append(_immediate_from_another_process(path))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    with core.establish_authority("process"):
        access.StartupService.ensure("stats")
    assert seen, "non-vacuity: the settlement removed no sidecar"
    assert seen[0].startswith("blocked"), seen
    for name in sidecars:
        assert not pathlib.Path(name).exists(), name
    assert _immediate_from_another_process(path) == "acquired"


def _set_stats_wal_header(env):
    conn = sqlite3.connect(_path(env, "stats"))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    assert _path(env, "stats").read_bytes()[18:20] == b"\x02\x02"


@pytest.mark.parametrize("source", ["claude"])
@pytest.mark.parametrize("store, state", [("cache", "behind")])
def test_explain_matches_base_on_fixable_store_state(
        env, monkeypatch, capsys, store, state, source):
    """I2f item 1 (AD2): base's `explain` read cache.db and stats.db through
    a raw ``mode=ro`` open, so it measured a cache.db whose maintenance lock
    is missing, a schema-behind cache.db and a not-yet-converted WAL-header
    stats.db exactly as the pristine store (verified against base
    858945466 on the runner). Detects `explain` withholding every class and
    exiting 3 there: the fixable states run the owner opener first, the
    schema-behind store is read under the diagnostic policy, and no epoch
    rebuild worker is launched. Revision 31 (R30-2): `--source all` too,
    whose forked Codex provider reads the same stores; its startup runs
    once, in the parent, before the fork (a provider child converting
    stats.db beside the parent's Claude read made one half unreadable).
    #1201: a cache behind 060 still serves Claude, but cannot certify the
    Codex denominator, even if it contains the migration's columns."""
    from test_620_s2_diagnosis_sources import (_seed_claude,
                                               _seed_claude_blocks)
    core = env["core"]
    with core.establish_authority("process"):
        _seed_claude(env["ns"], models=(("claude-opus-4-20250514", 50),
                                        ("claude-haiku-4-20250514", 10)))
        _seed_claude_blocks(env["ns"])
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-08-17T00:00:00Z")
    argv = ["explain", "--window", "2026-08-10..2026-08-16",
            "--source", source]
    expected = _cli(env, capsys, argv)
    assert expected[0] == 0, expected
    before_tier = state == "behind" and source == "all"
    if state == "wal_header":
        _set_stats_wal_header(env)
    elif before_tier:
        _stamp(_path(env, "cache"), 59)
    else:
        _seed(env, store, state)
    workers = []
    monkeypatch.setattr(env["store"], "defer_stats_epoch_rebuild",
                        lambda *a, **k: workers.append(a) or "started")
    rc, out, err = _cli(env, capsys, argv)
    # The pricing warning is one-shot per process, so only the first run
    # in this process prints it.
    one_shot = "[cost] unknown model"
    if before_tier:
        # The forked provider alone must withhold, exactly as a direct
        # Codex request does. Keep every other byte, including the summary.
        direct_rc, direct_out, _ = _cli(env, capsys, [*argv[:-1], "codex"])
        assert direct_rc == 3
        codex = direct_out.split("== codex ·", 1)[1].split("Overall:", 1)[0]
        assert "060_codex_service_tier" in codex
        assert "withheld (provider_unavailable)" in codex
        assert "$" not in codex
        prefix, rest = expected[1].split("== codex ·", 1)
        suffix = rest.split("== antigravity ·", 1)[1]
        assert (rc, out) == (0, prefix + "== codex ·" + codex + "== antigravity ·" + suffix)
    else:
        assert (rc, out) == expected[:2]
    assert [ln for ln in err.splitlines() if one_shot not in ln] == [
        ln for ln in expected[2].splitlines() if one_shot not in ln]
    assert workers == []


@pytest.mark.parametrize("source", ["claude"])
def test_explain_builds_in_a_query_phase_after_its_startup(
        env, monkeypatch, capsys, source):
    """#787 AD31 / AD32 (revision 31, R30-2). CLI `explain` runs its owner
    work (the startup phase that converts a WAL-header stats.db) at the
    command's `process` authority BEFORE its build, and the build reads
    only under `query` authority at the `command` policy: every store
    session the build opens, the held conversations reader included, and
    the `source=all` forked provider's handoff, so the provider child reads
    as a query and can do no owner work. Detects the build running at
    `process`, where the provider child converted stats.db beside the
    parent's Claude read and one half came back unreadable (exit 3)."""
    core, access = env["core"], env["access"]
    sources = env["ns"]["_load_sibling"]("_cctally_diagnosis_sources")
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-08-17T00:00:00Z")
    _set_stats_wal_header(env)
    events: list = []

    def _kind():
        a = core.current_authority()
        return (a.kind, a.policy) if a is not None else None

    real_ensure = access.StartupService.ensure
    monkeypatch.setattr(access.StartupService, "ensure", staticmethod(
        lambda store: (events.append(("ensure", store, _kind())),
                       real_ensure(store))[1]))
    real_build = sources.build_diagnosis

    def _build(*args, **kwargs):
        events.append(("build", None, _kind()))
        return real_build(*args, **kwargs)

    monkeypatch.setattr(sources, "build_diagnosis", _build)
    real_session = access._session

    @contextlib.contextmanager
    def _session(primary, **kwargs):
        events.append(("session", primary, _kind()))
        with real_session(primary, **kwargs) as s:
            yield s

    monkeypatch.setattr(access, "_session", _session)
    real_held = access.held_query_connection

    def _held(store, path, policy):
        events.append(("held", store, _kind()))
        return real_held(store, path, policy)

    monkeypatch.setattr(access, "held_query_connection", _held)
    real_start = sources._start_forked_provider

    def _start(args):
        events.append(("fork", None, core.authority_handoff()[:2]))
        return real_start(args)

    monkeypatch.setattr(sources, "_start_forked_provider", _start)
    rc, out, err = _cli(env, capsys, [
        "explain", "--window", "2026-08-10..2026-08-16", "--source", source,
        "--json"])
    assert rc == 0, (out, err)
    assert _path(env, "stats").read_bytes()[18:20] == b"\x01\x01"
    build = next(i for i, e in enumerate(events) if e[0] == "build")
    # The owner work: before the build, at `process`.
    assert ("ensure", "stats", ("process", None)) in events[:build]
    after = events[build + 1:]
    assert [e for e in after if e[0] == "ensure"] == []
    reads = [e for e in after if e[0] in ("session", "held")]
    assert {e[1] for e in reads} >= {"stats", "cache", "conversations"}
    assert {e[2] for e in reads} == {("query", "command")}, reads
    forks = [e for e in after if e[0] == "fork"]
    assert forks == ([("fork", None, ("query", "command"))]
                     if source == "all" else [])


def test_explain_conversations_read_refuses_a_non_private_data_dir(env):
    """Spec 5.4: a reader-created sidecar is acceptable only inside a data
    directory an owner established as private, so the `explain` reader (CLI
    and GET /api/diagnosis; `conversation_ro_guarded`, which keeps #1000
    5.10's held admission) declines with the existing sentence before any
    connection. Detects that reader opening conversations.db `mode=ro` in a
    directory no owner made private, creating `-wal`/`-shm` there."""
    from test_620_s3_generation import _scope, _visible_plan
    sources = env["ns"]["_load_sibling"]("_cctally_diagnosis_sources")

    def _read():
        bundle = sources.StoreBundle(_scope(), _visible_plan())
        try:
            conn = bundle.connection("conversations")
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            bundle.close()

    _read()  # non-vacuity: the private directory's store is read
    os.chmod(env["app"], 0o755)
    before = _listing(env["root"])
    lock = os.path.realpath(_lock(env, "conversations"))
    opened = []
    real_open = os.open

    def _spy(file, flags, *args, **kwargs):
        if os.path.realpath(os.fsdecode(file)) == lock:
            opened.append(flags)
        return real_open(file, flags, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "open", _spy)
        with pytest.raises(sources.EstablishmentFailure) as info:
            _read()
    assert info.value.code == "store_unavailable"
    assert info.value.message == (
        "conversations store could not be opened read-only: "
        "conversations.db could not be read")
    assert _listing(env["root"]) == before
    # AD31: refused before the maintenance lock is even opened.
    assert opened == []


# ── N2: a snapshot build reads at the interactive policy (spec 5.3) ───────


_N2_NOW = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)


def test_build_under_held_stats_maintenance_keeps_the_prior_frame_promptly(
        env, monkeypatch):
    """5.3 / #932: stats maintenance taken after a build's owner phase (a
    rebuild worker starting between the owner open and the narrowed reads)
    refuses the narrowed stats reads fast, as `maintenance`, and the build
    publishes nothing of its own: the publisher keeps the prior frame's
    data, as base's build did when its owner stats open met maintenance.
    Detects a build that waits about 5 s per refused stats read (the command
    policy), and one that records each refused read as a leg failure and
    publishes a frame mixing fresh cache panels with emptied stats ones."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    ns, core = env["ns"], env["core"]
    tui = sys.modules["_cctally_tui"]

    class Hub:
        def __init__(self):
            self.published = []

        def publish(self, snapshot):
            self.published.append(snapshot)

    with core.establish_authority("process"):
        prior = ns["_tui_build_snapshot"](
            now_utc=_N2_NOW, skip_sync=True, precompute_envelope=True,
            runtime_bind="127.0.0.1")
    ref = ns["_SnapshotRef"](prior)
    hub = Hub()
    locked = ns["_make_run_sync_now_locked"](
        ref=ref, hub=hub, pinned_now=_N2_NOW, display_tz_pref_override=None,
        runtime_bind="127.0.0.1")
    holder = open(_lock(env, "stats"), "r")
    real_owner = tui._tui_build_owner_phase
    held: list = []

    def owner_then_maintenance(*, skip_sync):
        out = real_owner(skip_sync=skip_sync)
        fcntl.flock(holder, fcntl.LOCK_EX)
        held.append(True)
        return out

    monkeypatch.setattr(tui, "_tui_build_owner_phase",
                        owner_then_maintenance)
    outcome: dict = {}

    def run():
        try:
            with core.establish_authority("process"):
                with core.operation_boundary("snapshot-build"):
                    started = time.monotonic()
                    locked(skip_sync=True)
                    outcome["elapsed"] = time.monotonic() - started
        except BaseException as exc:  # noqa: BLE001 — handed back
            outcome["raised"] = exc

    t = threading.Thread(target=run)
    t.start()
    try:
        t.join(timeout=240)
    finally:
        holder.close()
        t.join(timeout=60)
    assert not t.is_alive()
    assert held, "non-vacuity: maintenance was never held during the build"
    assert "raised" not in outcome, outcome
    assert outcome["elapsed"] < 30.0, outcome
    published = hub.published[-1]
    assert "maintenance" in (published.last_sync_error or ""), (
        published.last_sync_error)
    # The prior frame's data, not a rebuilt (mixed) one.
    for field in ("current_week", "forecast", "trend", "sessions",
                  "weekly_periods", "monthly_periods", "blocks_panel",
                  "daily_panel", "doctor_payload"):
        assert getattr(published, field) is getattr(prior, field), field


# ── 5.11: an owner-resolved cache state keeps the last coherent frame ──────

_KEEP_NOW = dt.datetime(2026, 6, 1, 12, tzinfo=dt.timezone.utc)
#: The frame fields a dashboard or TUI build derives from cache.db.
_CACHE_PANELS = ("current_week", "sessions", "daily_panel", "weekly_periods",
                 "monthly_periods", "blocks_panel")
_DASHBOARD_CACHE_PANELS = _CACHE_PANELS + (
    "projects_envelope", "cache_report", "source_bundle")


def _write_claude_turns(env, session_id, stamps):
    """Priced Claude turns in one transcript the sync ingest reads."""
    # Under the fake HOME `redirect_paths` pins, which the ingest walks.
    transcript = (pathlib.Path(env["root"]) / ".claude" / "projects"
                  / "-work-alpha" / f"{session_id}.jsonl")
    transcript.parent.mkdir(parents=True, exist_ok=True)
    with transcript.open("a") as fh:
        for n, stamp in enumerate(stamps):
            fh.write(json.dumps({
                "type": "assistant", "sessionId": session_id,
                "timestamp": stamp, "requestId": f"req_{session_id}_{n}",
                "cwd": "/work/alpha",
                "message": {
                    "id": f"msg_{session_id}_{n}", "model": "claude-opus-4-1",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 1000, "output_tokens": 500,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}},
            }) + "\n")


def _dashboard_publisher(env, monkeypatch, *, tz_override=None):
    """A dashboard publisher over its sync-mode seed frame, as
    `cmd_dashboard` wires it; returns ``tick(skip_sync=...)`` -> the frame it
    published. ``tz_override``: the dashboard's `--tz`."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    ns, core = env["ns"], env["core"]
    tui = sys.modules["_cctally_tui"]

    class Hub:
        def __init__(self):
            self.published = []

        def publish(self, snapshot):
            self.published.append(snapshot)

    seed = tui._tui_empty_snapshot(_KEEP_NOW)
    ref = ns["_SnapshotRef"](
        __import__("dataclasses").replace(seed, hydrating=True))
    hub = Hub()
    lockeds: dict = {}

    def tick(*, skip_sync, now=_KEEP_NOW):
        # One publisher per pinned clock, all over the same frame and hub, so
        # a later tick can run at a later instant.
        if now not in lockeds:
            lockeds[now] = ns["_make_run_sync_now_locked"](
                ref=ref, hub=hub, pinned_now=now,
                display_tz_pref_override=tz_override, runtime_bind="127.0.0.1")
        locked = lockeds[now]
        before = len(hub.published)
        with core.establish_authority("process"):
            with core.operation_boundary("snapshot-build"):
                locked(skip_sync=skip_sync)
        assert len(hub.published) > before, "the tick published nothing"
        return hub.published[-1]

    tick.ref, tick.hub = ref, hub
    return tick


def _hear_owner_attention(env, monkeypatch):
    core = env["core"]
    heard: list = []
    monkeypatch.setattr(core, "_OWNER_ATTENTION_COALESCE_S", 0.0)
    monkeypatch.setattr(core, "_OWNER_ATTENTION_CALLBACKS", [
        lambda store, r: heard.append((store, r.readable, r.reason))])
    return heard


def _assert_coherent(snap):
    """Non-vacuity: the frame holds the transcript's cache-derived data."""
    assert snap.last_sync_error is None, snap.last_sync_error
    assert snap.sessions, "the build read no sessions"
    assert any(row.cost_usd > 0 for row in snap.daily_panel), snap.daily_panel
    assert snap.projects_envelope is not None
    assert snap.cache_report is not None


def _seed_current_week(env, *, captured_at="2026-05-31T11:00:00Z"):
    """A Claude usage snapshot whose subscription week holds `_KEEP_NOW`,
    so the dashboard builds its current-week panels (Blocks among them)."""
    import _cctally_journal as journal
    import _lib_journal as wire
    resets_at = int(dt.datetime(2026, 6, 3, tzinfo=dt.timezone.utc)
                    .timestamp())
    journal.append_record(wire.make_obs(
        at=captured_at, src="statusline", provider="claude",
        payload={"weekly_percent": 10.0, "resets_at": resets_at,
                 "source": "statusline",
                 "captured_at": captured_at}))
    journal.run_stats_ingest(mode="authoritative")


def _record_cache_connections(env, monkeypatch):
    """Every connection to cache.db (or ATTACH of it) made from here on, by
    the query layer or by a raw `sqlite3.connect`, as a list of the calls."""
    access = env["access"]
    name = _path(env, "cache").name
    opened: list = []
    real_uri, real_connect_ro = access._ro_uri, access._connect_ro
    real_connect = sqlite3.connect

    def _uri(path):
        if pathlib.Path(path).name == name:
            opened.append(("ro_uri", str(path)))
        return real_uri(path)

    def _connect_ro(store, path, *a, **k):
        if pathlib.Path(path).name == name:
            opened.append(("connect_ro", str(path)))
        return real_connect_ro(store, path, *a, **k)

    def _connect(database, *a, **k):
        if name in str(database):
            opened.append(("connect", str(database)))
        conn = real_connect(database, *a, **k)
        conn.set_trace_callback(
            lambda sql: opened.append(("attach", sql))
            if "ATTACH" in sql.upper() and name in sql else None)
        return conn

    monkeypatch.setattr(access, "_ro_uri", _uri)
    monkeypatch.setattr(access, "_connect_ro", _connect_ro)
    monkeypatch.setattr(sqlite3, "connect", _connect)
    return opened


@pytest.mark.parametrize("skip_sync", [False],
                         ids=["ingesting"])
def test_live_cache_repair_holds_ingest_and_preserves_settings_fallback(
        env, monkeypatch, skip_sync):
    """#1101: a repair must not trigger a whole transcript scan each tick
    or claim retained data is fresh. An explicit settings build still reads
    the transcripts (#787 R32-1). Neither path may open cache.db, lose the
    Projects envelope or strand the dashboard after the repair ends."""
    envelope = sys.modules["_cctally_dashboard_envelope"]
    _write_claude_turns(env, "live-a", ("2026-05-31T10:00:00.000Z",))
    tick = _dashboard_publisher(env, monkeypatch)
    first = tick(skip_sync=False)
    _assert_coherent(first)
    _write_claude_turns(env, "live-b", ("2026-05-31T11:00:00.000Z",))
    heard = _hear_owner_attention(env, monkeypatch)
    db, cache_path = env["db"], _path(env, "cache")
    claim, why = db._claim_repair_marker(cache_path)
    assert claim is not None, why
    try:
        with monkeypatch.context() as patched:
            opened = _record_cache_connections(env, patched)
            if not skip_sync:
                patched.setattr(
                    env["cache"], "_direct_parse_claude_session_entries",
                    lambda *a, **kw: pytest.fail("full scan during repair"))
                tick(skip_sync=False)
            later = _KEEP_NOW + dt.timedelta(seconds=10)
            held = tick(skip_sync=skip_sync, now=later)
    finally:
        db._release_repair_marker(cache_path, claim)
    assert "recovery is pending" not in (held.last_sync_error or ""), (
        held.last_sync_error)
    if skip_sync:
        assert "live-b" in {row.session_id for row in held.sessions}
    else:
        assert held.generated_at == later
        assert held.last_sync_at == first.last_sync_at
        assert held.data_version == first.data_version
        assert not held.hydrating
        for field in _CACHE_PANELS:
            assert getattr(held, field) == getattr(first, field), field
        for source, state in held.source_bundle.sources.items():
            prior = first.source_bundle.sources[source]
            assert state.last_success_at == prior.last_success_at
            assert state.data == prior.data
            assert state.freshness == "stale"
            assert set(state.domain_freshness.values()) == {"stale"}
        assert all(f.database != "stats" for f in held.sync_failures)
        released = tick(skip_sync=False, now=later + dt.timedelta(seconds=5))
        _assert_coherent(released)
        assert "live-b" in {row.session_id for row in released.sessions}
        assert released.source_bundle.sources["claude"].freshness == "fresh"
    assert ("cache", False, "recovery_pending") not in heard, heard
    assert held.projects_envelope is not None, (
        "the running dashboard lost its Projects data", held.last_sync_error)
    assert held.projects_envelope == first.projects_envelope
    assert opened == [], opened
    published = envelope.snapshot_to_envelope(held, now_utc=_KEEP_NOW)
    assert published["projects"] == envelope.snapshot_to_envelope(
        first, now_utc=_KEEP_NOW)["projects"]
    assert published["sync_failure"]["kind"] == "maintenance_active", (
        published["sync_failure"])


@pytest.mark.parametrize("skip_sync", [False],
                         ids=["ingesting"])
@pytest.mark.parametrize("change", ["week_rollover", "zone"])
def test_a_live_cache_repair_carries_no_projects_across_a_period_or_zone(
        env, monkeypatch, change, skip_sync):
    """F3 (R35-1's guards): the Projects carry-forward during a live cache
    repair reuses the last frame's envelope only on the idle path's terms,
    so a subscription week that rolled over, or a display zone (config) that
    changed, since that frame carries nothing: the panel then shows its
    loading skeleton under `maintenance_active` rather than the previous
    week's projects or rows bucketed in the old zone. Detects the
    carry-forward republishing a stale week's or zone's Projects envelope,
    and a zone saved during the repair that stays hidden until it ends
    (#1103)."""
    envelope = sys.modules["_cctally_dashboard_envelope"]
    config = sys.modules["_cctally_config"]
    _seed_current_week(env)
    _write_claude_turns(env, "live-a", ("2026-05-31T10:00:00.000Z",))
    tick = _dashboard_publisher(env, monkeypatch)
    first = tick(skip_sync=False)
    _assert_coherent(first)
    week_end = first.current_week.week_end_at
    assert week_end is not None and week_end > _KEEP_NOW, "premise"
    now = _KEEP_NOW
    if change == "week_rollover":
        now = week_end + dt.timedelta(hours=1)
    else:
        # Same calendar day in both zones, so only the zone changes.
        config.save_config({**config.load_config(),
                            "display": {"tz": "Asia/Tokyo"}})
    db, cache_path = env["db"], _path(env, "cache")
    claim, why = db._claim_repair_marker(cache_path)
    assert claim is not None, why
    try:
        with monkeypatch.context() as patched:
            opened = _record_cache_connections(env, patched)
            held = tick(skip_sync=skip_sync, now=now)
            if not skip_sync:
                repeated = tick(skip_sync=False, now=now + dt.timedelta(seconds=5))
                assert repeated.projects_envelope is None, change
    finally:
        db._release_repair_marker(cache_path, claim)
    assert held.projects_envelope is None, change
    assert opened == [], opened
    published = envelope.snapshot_to_envelope(held, now_utc=now)
    assert published["projects"] is None
    if change == "zone":
        assert published["display"]["resolved_tz"] == "Asia/Tokyo"
    assert published["sync_failure"]["kind"] == "maintenance_active", (
        published["sync_failure"])


@pytest.mark.parametrize(("reason", "prior_built", "kept"), [("recovery_pending", True, True)])
def test_owner_resolved_cache_refusal_keeps_the_last_coherent_frame(
        env, monkeypatch, reason, prior_built, kept):
    """5.11: a reason the full opener resolved inline keeps the last coherent
    frame, marks it pending and tells the owner; a reason the facade raised,
    and a refusal on the very first build, keep their existing paths. The
    transcript grows between the two builds, so a kept frame is the only
    one still showing the first build's sessions. Detects a classifier that
    keeps a frame for a facade-raised reason (a dashboard frozen on old data
    while the direct-JSONL fallback could serve), one that misses an
    owner-resolved reason (empty panels), and a first build that raises or
    keeps the empty seed instead of recording its legs."""
    access = env["access"]
    _write_claude_turns(env, "keep-a", ("2026-05-31T10:00:00.000Z",))
    tick = _dashboard_publisher(env, monkeypatch)
    real = access._precheck

    def refuse(store, policy):
        if store == "cache" and policy != "diagnostic":
            raise access._unavailable(
                "cache", reason, f"cache.db is not readable ({reason})")
        return real(store, policy)

    first = None
    if prior_built:
        first = tick(skip_sync=False)
        _assert_coherent(first)
        _write_claude_turns(env, "keep-b", ("2026-05-31T11:00:00.000Z",))
    heard = _hear_owner_attention(env, monkeypatch)
    monkeypatch.setattr(access, "_precheck", refuse)
    published = tick(skip_sync=not (first is None))
    refusal = f"cache.db is not readable ({reason})"
    assert refusal in (published.last_sync_error or ""), (
        published.last_sync_error)
    if kept:
        for field in _DASHBOARD_CACHE_PANELS:
            assert getattr(published, field) == getattr(first, field), field
        assert ("cache", False, reason) in heard, heard
    elif first is not None:
        assert published.sessions != first.sessions
    else:
        assert published.sessions == [], published.sessions


def _start_no_sync_owner(env, monkeypatch, *, drain=None, interval=0.05):
    """The `--no-sync` obligation thread (AD12) as the dashboard wires it,
    on a short interval: the real loop, its owner opens and its
    outstanding-work probe. Returns the pass times, the attention event and
    a stop function."""
    core = env["core"]
    dash = sys.modules["_cctally_dashboard"]
    attention = threading.Event()
    monkeypatch.setattr(dash, "_OWNER_ATTENTION_EVENT", attention)
    monkeypatch.setattr(dash, "_OWNER_ATTENTION_NO_SYNC", True)
    monkeypatch.setattr(core, "_OWNER_ATTENTION_CALLBACKS",
                        [dash._dashboard_owner_attention])
    passes: list = []
    marker_passes: list = []
    drain_gate = threading.Lock()
    idle = threading.Event()

    def outstanding():
        pending = dash._obligation_outstanding(dash._obligation_readiness)
        if not pending:
            idle.set()
        return pending

    def counted():
        with drain_gate:
            passes.append(time.monotonic())
            (drain or dash._dashboard_obligation_drain)()

    marker_drain = dash._make_dashboard_marker_drain()

    def counted_marker():
        with drain_gate:
            marker_passes.append(time.monotonic())
            marker_drain()

    stop = threading.Event()
    thread = threading.Thread(target=dash._owner_thread_target(
        lambda: dash._dashboard_obligation_loop(
            stop=stop, attention=attention, interval=interval,
            drain=counted,
            outstanding=outstanding,
            marker_present=dash._cache_repair_marker_present,
            marker_drain=counted_marker)),
        daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not passes and time.monotonic() < deadline:
        time.sleep(0.02)
    assert passes, "the obligation thread never ran its startup pass"

    def halt():
        stop.set()
        attention.set()
        thread.join(5)

    halt.marker_passes = marker_passes
    halt.drain_gate = drain_gate
    halt.idle = idle
    return passes, attention, halt


def _settle(passes, quiet=0.4, limit=10.0):
    """Wait until the thread has run no pass for ``quiet`` seconds."""
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if passes and time.monotonic() - passes[-1] >= quiet:
            return
        time.sleep(0.05)
    pytest.fail(f"the obligation thread never went idle ({len(passes)} passes)")


def test_no_sync_owner_recovers_a_stale_cache_marker_naming_a_reused_pid(
        env, monkeypatch):
    """R32-V1 (#787 / #861 revision 33): a stale cache.db repair marker whose
    record names a live but reused PID reads as `maintenance` to a query
    (R32-1 never checks the start identity), and maintenance is nobody's
    owner work, so nothing woke the idle `--no-sync` owner and the marker
    blocked every cache read until a restart. While a marker exists the
    thread runs the owner cache open once per interval, whose full identity
    check recovers it. Detects a `--no-sync` dashboard whose panels read the
    transcripts forever behind a dead repair."""
    _write_claude_turns(env, "stale-a", ("2026-05-31T10:00:00.000Z",))
    tick = _dashboard_publisher(env, monkeypatch)
    _assert_coherent(tick(skip_sync=False))
    _passes, _attention, halt = _start_no_sync_owner(env, monkeypatch)
    try:
        assert halt.idle.wait(10), "the owner never drained startup work"
        marker = env["db"]._repair_marker_path(_path(env, "cache"))
        # The idle owner polls the marker independently of the query. Keep
        # it from recovering the marker until the query sees the premise.
        with halt.drain_gate:
            _write_owner_record(marker, "reused")
            with pytest.raises(env["core"].StoreUnavailable) as refused:
                with env["access"].QueryService.session("cache"):
                    pass  # pragma: no cover
            assert refused.value.reason == "maintenance", "premise"
        deadline = time.monotonic() + 5
        while marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not marker.exists(), (
            "the --no-sync owner never recovered a reused PID's marker")
        assert halt.marker_passes, "the marker-only pass never ran"
        with env["access"].QueryService.session("cache"):
            pass
    finally:
        halt()


def test_no_sync_owner_leaves_a_live_owners_cache_marker_in_place(
        env, monkeypatch, capsys):
    """R32-V1: the owner cache open the `--no-sync` thread runs while a
    marker exists applies the full owner check, so a live repair's marker
    (this process, its real start identity) is refused, never recovered.
    Detects an owner pass that removes a live repair's marker, which would
    let a query read the file the repair is rewriting.

    F5 (round 9): while only the marker is outstanding the thread runs only
    that owner cache open, once per interval, and logs its refusal once per
    marker. Detects the whole drain (owner `open_db()`, conversations
    readiness, Doctor recovery) running every interval for as long as a
    repair lasts, forever for a hung one, and a stderr line on every pass."""
    db, cache_path = env["db"], _path(env, "cache")
    passes, _attention, halt = _start_no_sync_owner(env, monkeypatch)
    try:
        _settle(passes)
        capsys.readouterr()
        claim, why = db._claim_repair_marker(cache_path)
        assert claim is not None, why
        try:
            before = len(passes)
            marker_before = len(halt.marker_passes)
            time.sleep(0.6)
            marker = db._repair_marker_path(cache_path)
            assert marker.exists(), "the owner removed a live repair's marker"
            owner, _record = db._read_repair_owner_record(marker)
            assert owner is not None and owner["claim_id"] == claim.claim_id
            assert len(halt.marker_passes) - marker_before >= 3, (
                "non-vacuity: the marker's owner cache open did not run "
                "once per interval while the marker existed")
            assert len(passes) == before, (
                "the whole obligation drain ran while only a marker was "
                "outstanding", len(passes) - before)
            logged = capsys.readouterr().err.count(
                "obligation pass: cache open failed")
            assert logged == 1, logged
        finally:
            db._release_repair_marker(cache_path, claim)
    finally:
        halt()


def _seed_usage_journal(env):
    import _cctally_journal as journal
    import _lib_journal as wire
    resets_at = int(dt.datetime(2026, 8, 6, tzinfo=dt.timezone.utc)
                    .timestamp())
    journal.append_record(wire.make_obs(
        at="2026-08-02T12:00:00Z", src="statusline", provider="claude",
        payload={"weekly_percent": 12.0, "resets_at": resets_at,
                 "source": "statusline",
                 "captured_at": "2026-08-02T12:00:00Z"}))
    journal.run_stats_ingest(mode="authoritative")


def _epoch_worker_in_thread(env, monkeypatch):
    """Stand in for the detached epoch worker AD12 lets the owner `open_db`
    launch: the real worker body, on a thread of this process. Returns the
    worker results and a function that joins every worker it started."""
    import types
    store = env["store"]
    ran: list = []
    workers: list = []

    def spawn(_command, _launch_id):
        def body():
            with env["core"].establish_authority("process"):
                ran.append(store.cmd_stats_epoch_rebuild_internal(
                    types.SimpleNamespace()))
        worker = threading.Thread(target=body, daemon=True)
        workers.append(worker)
        worker.start()
        return os.getpid()

    def join_workers():
        for worker in workers:
            # timing-budget: the presence backstop; a worker that finished its
            # rebuild returns at once
            worker.join(30)

    monkeypatch.setattr(store, "_spawn_rebuild_worker", spawn)
    return ran, join_workers


def test_no_sync_owner_heals_a_stats_index_that_went_version_ahead(
        env, monkeypatch):
    """R32-2 (#787 / #861 revision 32, browser finding B3): a version-ahead
    stats.db is owner work, because the owner `open_db` defers it to the
    epoch rebuild worker, which rebuilds the disposable index from the
    retained journal. Detects an owner-attention filter that treats it as
    nobody's work: under `--no-sync` every stats panel and Explain stayed
    refused, where `main`'s request opener rebuilt the index."""
    core, access = env["core"], env["access"]
    _seed_usage_journal(env)
    ran, join_epoch_workers = _epoch_worker_in_thread(env, monkeypatch)
    passes, _attention, halt = _start_no_sync_owner(env, monkeypatch)
    try:
        _settle(passes)
        stats_path = _path(env, "stats")
        _stamp(stats_path, _head(env, "stats") + 1)
        with pytest.raises(core.StoreUnavailable) as refused:
            with access.QueryService.session("stats"):
                pass  # pragma: no cover
        assert refused.value.reason == "schema_ahead", "premise"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if access.QueryService.readiness("stats").readable:
                break
            time.sleep(0.1)
        assert access.QueryService.readiness("stats").readable, (
            "the --no-sync owner left a version-ahead stats.db unhealed",
            ran)
    finally:
        halt()
        join_epoch_workers()


@pytest.mark.parametrize("store", ["stats"])
def test_no_sync_probe_never_wakes_the_owner_on_an_unhealable_store(
        env, monkeypatch, store):
    """R32-V2 (#787 / #861 revision 33): the `--no-sync` thread's
    outstanding-work probe read readiness through the notifying path, so a
    version-ahead store it observed woke the thread itself, reset its
    backoff and retried a state the owner cannot heal (a stats index with no
    retained journal, a cache trim that keeps failing) at the coalescing
    rate for the dashboard's lifetime. Detects a probe that notifies: the
    owner passes over a fixed window must stay within the backoff's
    schedule, and the probe must set no attention."""
    dash = sys.modules["_cctally_dashboard"]
    _stamp(_path(env, store), _head(env, store) + 1)
    if store == "stats":
        # No retained journal: the epoch worker cannot rebuild it.
        monkeypatch.setattr(env["store"], "_spawn_rebuild_worker",
                            lambda *_a: None)
    else:
        def failing_owner(*_a, **_k):
            raise sqlite3.DatabaseError("cache trim failed")

        monkeypatch.setattr(dash, "open_cache_db_owner", failing_owner)
    wakes: list = []
    monkeypatch.setattr(dash, "_wake_schema_writer",
                        lambda *a, **k: wakes.append(k))
    passes, attention, halt = _start_no_sync_owner(env, monkeypatch)
    try:
        time.sleep(3.0)
        window = [t for t in passes if t - passes[0] <= 3.0]
        woken = len(wakes)
    finally:
        halt()
    # Doubling from 0.05 s: passes at about 0, 0.05, 0.15, 0.35, 0.75, 1.55
    # and 3.15 s. A cache notification wakes the schema writer, whose full
    # conversations open runs the owner cache open too: one more attempt.
    assert len(window) + woken <= 7, (
        f"{len(window)} owner passes and {woken} schema-writer wakes in 3 s: "
        "the probe woke the owner")
    attention.clear()
    assert dash._obligation_outstanding(dash._obligation_readiness) is True
    assert not attention.is_set(), "the outstanding-work probe notified"


# ── #862 Task B I8r: the request writer's one connection ──────────────────
#
# A live-tail growth cycle runs one cache.db and one conversations.db request
# entry (spec 5.9). Each entry admitted its store through a read-only query
# session and then opened a second, writable connection, so every entry
# parsed each schema twice (cache.db holds about 300 schema objects: 2.5 ms
# per parse at full size). The guards below pin that every
# admission check still runs on the one connection, with the outcome a cold
# query session gives for the same store.


def _writer_attach(store):
    return ("cache",) if store == "conversations" else ()


def _cold_refusal(env, store):
    """The reason a cold query session over the request writer's family
    refuses with, or None when it admits."""
    try:
        with env["access"].QueryService.session(
                store, attach=_writer_attach(store)):
            return None
    except env["core"].StoreUnavailable as exc:
        return exc.reason


def _writer_refusal(env, store, body=None):
    """The reason `request_writer(store)` refuses with, or None after
    running ``body(conn)`` on the admitted connection."""
    core = env["core"]
    with core.establish_authority("request_writer"):
        try:
            with env["access"].WriterService.request_writer(store) as conn:
                if body is not None:
                    body(conn)
                return None
        except core.StoreUnavailable as exc:
            return exc.reason


def _ahead_in_wal_only(env, store):
    """A newer binary's version, committed to the WAL and not yet
    checkpointed (a reader open in this process keeps the close from
    checkpointing it). Returns the held reader, the expected reason."""
    path = _path(env, store)
    holder = sqlite3.connect(str(path), isolation_level=None)
    holder.execute("PRAGMA wal_autocheckpoint = 0")
    holder.execute("SELECT 1 FROM sqlite_master").fetchone()
    writer = sqlite3.connect(str(path), isolation_level=None)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute(f"PRAGMA user_version = {_head(env, store) + 1}")
    writer.close()
    with open(path, "rb") as fh:
        fh.seek(60)
        on_disk = int.from_bytes(fh.read(4), "big")
    assert on_disk == _head(env, store), (
        "non-vacuity: the version reached the main file")
    return holder, "schema_ahead"


@pytest.mark.parametrize("store", ["cache"])
@pytest.mark.parametrize("state", (_STATES + [
    "fence", "ahead_in_wal", "maintenance", "attached_ahead",
    "attached_maintenance"])[:3])
def test_a_request_writer_refuses_exactly_as_a_cold_session(
        env, store, state):
    """Detects a request writer admitted where a cold query session over the
    same stores refuses (a schema-ahead version still only in the WAL, a
    held maintenance lock, a recovery, a fence, an unreadable attached
    cache), or refused for another reason: every check runs on the writer's
    own connection before any write."""
    if state == "fence" and store != "cache":
        pytest.skip("migration fences are a cache.db state")
    if state.startswith("attached_") and store != "conversations":
        pytest.skip("only conversations attaches cache.db")
    held = []
    if state == "ahead_in_wal":
        holder, expected = _ahead_in_wal_only(env, store)
        held.append(holder)
    elif state in ("maintenance", "attached_maintenance"):
        fh = open(_lock(env, "cache" if state.startswith("attached_")
                        else store), "r")
        fcntl.flock(fh, fcntl.LOCK_EX)
        held.append(fh)
        expected = "maintenance"
    elif state == "attached_ahead":
        expected = _seed(env, "cache", "ahead")
    else:
        expected = _seed(env, store, state)
    try:
        assert _cold_refusal(env, store) == expected
        before = _listing(env["root"])
        assert _writer_refusal(env, store) == expected
        if state != "ahead_in_wal":
            _assert_only_allowed_effects(env, store, before,
                                         attached=_writer_attach(store))
    finally:
        for h in held:
            h.close()


def _commit_marker(path, key, value="v"):
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) "
                     "VALUES (?, ?)", (key, value))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("store", ["cache"])
@pytest.mark.parametrize("change", ["replaced", "schema"])
def test_a_request_writer_sees_the_store_as_a_cold_open(env, store, change):
    """Detects a writer bound to the store as it was, not as it is: between
    two entries the file is replaced (new inode, same path), another
    connection changes the schema (the cookie moves), or another process
    commits; the next entry must read and write what a fresh open sees."""
    path = _path(env, store)
    marker = None
    _writer_refusal(env, store, lambda conn: conn.execute(
        "SELECT count(*) FROM cache_meta").fetchone())
    if change == "replaced":
        replacement = path.with_name(path.name + ".replacement")
        shutil.copyfile(path, replacement)
        _commit_marker(replacement, "i8r-replaced")
        os.replace(replacement, path)
        for suffix in ("-wal", "-shm"):
            pathlib.Path(f"{path}{suffix}").unlink(missing_ok=True)
        marker = ("SELECT value FROM cache_meta WHERE key = 'i8r-replaced'",
                  ("v",))
    elif change == "schema":
        conn = sqlite3.connect(str(path))
        conn.execute("CREATE TABLE i8r_cookie (x INTEGER)")
        conn.execute("INSERT INTO i8r_cookie VALUES (7)")
        conn.commit()
        conn.close()
        marker = ("SELECT x FROM i8r_cookie", (7,))
    else:
        code = (
            "import sqlite3, sys\n"
            "c = sqlite3.connect(sys.argv[1], timeout=5)\n"
            "c.execute(\"INSERT INTO cache_meta(key, value) "
            "VALUES ('i8r-other', 'p')\")\n"
            "c.commit()\nc.close()\n")
        subprocess.run([sys.executable, "-c", code, str(path)], check=True)
        marker = ("SELECT value FROM cache_meta WHERE key = 'i8r-other'",
                  ("p",))
    got = []

    def body(conn):
        got.append(conn.execute(marker[0]).fetchone())
        conn.execute("INSERT INTO cache_meta(key, value) "
                     "VALUES ('i8r-after', 'w')")
        conn.commit()

    assert _writer_refusal(env, store, body) is None
    assert got == [marker[1]]
    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute(marker[0]).fetchone() == marker[1]
        assert conn.execute("SELECT value FROM cache_meta WHERE key = "
                            "'i8r-after'").fetchone() == ("w",)
    finally:
        conn.close()


# ── #1156 PANEL-RETRY: refusals of a panel retry (spec §5.6, T8, T10) ─────


def _counted(monkeypatch, module, name):
    real = getattr(module, name)
    calls = {"n": 0}

    def counting(*args, **kwargs):
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, counting)
    return calls


# ── #1199: stats.db reads beside a live writer ───────────────────────────


def _stats_rows(env, *, policy="interactive", attach=()):
    with env["access"].QueryService.session(
            "stats", policy=policy, attach=attach) as s:
        return [x for (x,) in s.conn.execute(
            "SELECT x FROM t787_writer ORDER BY x")]


def _warm_stats_read(env):
    """One committed row (1), read once, so the AD19 header verdict is known
    and no later read spawns its probe."""
    _arm_stats_writer(env)
    assert _stats_write_now(env) is None
    assert _stats_rows(env) == [1]


@contextlib.contextmanager
def _stats_writer(env, begin, *, hold_s=None):
    """A second connection inside a stats.db write transaction that has
    inserted row 2. It lives on its own thread and rolls back when the block
    ends, or commits ``hold_s`` seconds after it took its lock. Yields the
    event set at that commit."""
    entered, leave, committed = (threading.Event() for _ in range(3))
    errors: list = []

    def write():
        conn = sqlite3.connect(str(_path(env, "stats")), timeout=5,
                               isolation_level=None)
        try:
            conn.execute(begin)
            conn.execute("INSERT INTO t787_writer VALUES (2)")
            assert pathlib.Path(f"{_path(env, 'stats')}-journal").exists()
            entered.set()
            if hold_s is not None and not leave.wait(hold_s):
                conn.execute("COMMIT")
                committed.set()
            leave.wait(60)
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)
            entered.set()
        finally:
            conn.close()

    thread = threading.Thread(target=write, daemon=True)
    thread.start()
    try:
        assert entered.wait(10)
        assert not errors, errors
        yield committed
    finally:
        leave.set()
        thread.join(10)
    assert not errors, errors


def _count_stats_admissions(env, monkeypatch):
    """Every admission of a stats.db read unit (`_build_session` call)."""
    access = env["access"]
    real = access._build_session
    calls: list = []

    def build(primary, *args, **kwargs):
        if primary == "stats":
            calls.append(primary)
        return real(primary, *args, **kwargs)

    monkeypatch.setattr(access, "_build_session", build)
    return calls


@pytest.mark.parametrize("allowance", [None], ids=["request"])
def test_a_scoped_stats_read_proceeds_beside_a_reserved_writer(
        env, allowance):
    """#1199 §4.1. Detects a dashboard build or request that loses its stats
    panels, or answers 404, because some cctally process has an uncommitted
    transaction open: SQLite lets the read proceed on the committed state.
    The uncommitted row must not show, and a `command` read inside the scope
    and an `interactive` read outside one keep the bounded wait and its
    refusal."""
    access, core = env["access"], env["core"]
    _warm_stats_read(env)
    with core.establish_authority("process"):
        with _stats_writer(env, "BEGIN IMMEDIATE"):
            with access.stats_beside_writer(allowance):
                assert _stats_rows(env) == [1]
                # The Projects reader's shape: stats with cache attached.
                assert _stats_rows(env, attach=("cache",)) == [1]
                with core.operation_deadline("interactive"):
                    with pytest.raises(core.StoreUnavailable) as command:
                        _stats_rows(env, policy="command")
            with pytest.raises(core.StoreUnavailable) as unscoped:
                _stats_rows(env)
    for refused in (command.value, unscoped.value):
        assert refused.reason == "unavailable"
        assert str(refused) == access._STATS_JOURNAL_REFUSAL


@pytest.mark.parametrize("attach", [()],
                         ids=["alone"])
def test_a_build_waits_out_an_exclusive_writer(env, attach):
    """#1199 §4.2. Detects a build that loses its stats panels to a commit
    longer than SQLite's 250 ms busy wait. The read runs inside a held
    read-model cut whose own admission budget is already spent, which is
    where most of a build's stats reads run: drawing on that budget would
    refuse it at once. A writer that outlasts the allowance ends the build
    with the typed busy refusal, and an uncontended read after that still
    succeeds, so a spent allowance never fails a build by itself. With
    cache.db attached, SQLite first reads stats.db inside the ATTACH: the lock
    must not be taken for cache.db's, which a build never waits for."""
    access, core = env["access"], env["core"]
    _warm_stats_read(env)
    env["cache"].open_cache_db().close()
    with core.establish_authority("process"):
        held = access.QueryService.held_snapshot(
            "cache", purpose="read-model-cut")
        try:
            cut_budget = core.admission_budget()
            cut_budget.debit(cut_budget.remaining_s)
            with access.stats_beside_writer(2.0):
                with _stats_writer(env, "BEGIN EXCLUSIVE",
                                   hold_s=0.4) as committed:
                    assert not committed.is_set()
                    assert _stats_rows(env, attach=attach) == [1, 2]
                assert core.admission_budget() is cut_budget
            with access.stats_beside_writer(0.1):
                with _stats_writer(env, "BEGIN EXCLUSIVE"):
                    started = time.monotonic()
                    with pytest.raises(core.StatsReadInterrupted) as ended:
                        _stats_rows(env, attach=attach)
                    waited = time.monotonic() - started
                assert _stats_rows(env, attach=attach) == [1, 2]
        finally:
            held.release()
    refusal = ended.value.refusal
    assert (refusal.store, refusal.reason) == ("stats", "busy")
    assert "locked" in str(refusal)
    assert waited >= 0.1, waited


def test_the_build_allowance_is_shared_and_never_replenished(
        env, monkeypatch):
    """#1199 §4.2. Detects an allowance that starts again per read unit, per
    nested scope or per query phase: a build that reads stats.db in dozens
    of units beside one long writer would then wait two seconds in each,
    some of them under the ingest's cache writer flock. The second unit
    meets a spent allowance, so it gets one admission and no busy wait."""
    access, core = env["access"], env["core"]
    _warm_stats_read(env)
    calls = _count_stats_admissions(env, monkeypatch)
    with core.establish_authority("process"):
        with _stats_writer(env, "BEGIN EXCLUSIVE"):
            with access.stats_beside_writer(0.3) as scope:
                with core.authority_scope("query", policy="interactive"):
                    with pytest.raises(core.StatsReadInterrupted):
                        _stats_rows(env)
                assert scope.allowance_s <= 0
                calls.clear()
                started = time.monotonic()
                with access.stats_beside_writer(2.0) as inner:
                    with core.authority_scope("query", policy="interactive"):
                        with pytest.raises(core.StatsReadInterrupted):
                            _stats_rows(env)
                elapsed = time.monotonic() - started
                assert inner is scope
    assert calls == ["stats"]
    assert elapsed < 1.5, elapsed  # a fresh allowance would wait 2 s


def test_a_stats_maintenance_refusal_is_not_retried(env, monkeypatch):
    """#1199 §4.2 item 4. Detects a build that waits two seconds for a real
    rebuild, which can run for minutes, before it reports the maintenance."""
    access, core = env["access"], env["core"]
    _warm_stats_read(env)
    calls = _count_stats_admissions(env, monkeypatch)
    with open(_lock(env, "stats"), "r") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with core.establish_authority("process"):
            with access.stats_beside_writer(2.0):
                started = time.monotonic()
                with pytest.raises(core.StatsReadInterrupted) as ended:
                    _stats_rows(env)
                elapsed = time.monotonic() - started
    assert ended.value.refusal.reason == "maintenance"
    assert ended.value.refusal.maintenance_source == "lock"
    assert calls == ["stats"]
    assert elapsed < 1.5, elapsed  # a retry would wait 2 s


def _failure_label(text, failures):
    envelope = sys.modules["_cctally_dashboard_envelope"]
    return envelope._sync_failure_envelope(text, failures)["label"]


def test_a_request_never_waits_past_its_own_budget(env, monkeypatch):
    """#1199 §4.5. Detects a detail request that polls a long writer in a
    loop, holding its HTTP thread, or that ends in the build's signal, which
    no route handler catches."""
    access, core = env["access"], env["core"]
    _warm_stats_read(env)
    calls = _count_stats_admissions(env, monkeypatch)
    with core.establish_authority("query", policy="interactive"):
        with _stats_writer(env, "BEGIN EXCLUSIVE"):
            with access.stats_beside_writer():
                started = time.monotonic()
                with pytest.raises(core.StoreUnavailable) as refused:
                    _stats_rows(env)
                elapsed = time.monotonic() - started
    assert refused.value.reason == "busy"
    assert len(calls) <= 2
    assert elapsed < 10.0, elapsed


_DETAIL_ROUTES = ("block", "qualified_block", "milestones")


@contextlib.contextmanager
def _detail_routes(env, monkeypatch):
    """A dashboard server over a closed block with retained facts and a week
    with milestones. Yields ``get(route) -> (status, headers, body)``."""
    from http.client import HTTPConnection
    from types import SimpleNamespace
    from urllib.parse import quote
    from test_dashboard_api_block import (
        _FROZEN_START, _freeze_block_facts, _start_dashboard_server)
    from test_milestone_history import _seed_full
    from tests._support_http import PRESENCE_BACKSTOP_SECONDS, stop

    ns = env["ns"]
    utc = dt.timezone.utc
    srv = _start_dashboard_server(ns, env["root"], monkeypatch)
    try:
        _freeze_block_facts(ns)
        conn = ns["open_db"]()
        try:
            _seed_full(conn)
            conn.execute("CREATE TABLE t787_writer (x INTEGER)")
            conn.commit()
            week = next(e["key"] for e in ns["build_claude_week_index"](conn)
                        if e["start_at_utc"] == "2026-05-15T00:00:00Z")
            view = ns["_dashboard_build_blocks_view"](
                conn, dt.datetime(2026, 4, 22, 20, tzinfo=utc),
                week_start_at=dt.datetime(2026, 4, 20, tzinfo=utc),
                week_end_at=dt.datetime(2026, 4, 27, tzinfo=utc),
                skip_sync=True)
        finally:
            conn.close()
        snap = ns["_empty_dashboard_snapshot"]()
        snap.blocks_panel = list(view.rows)
        snap.generated_at = dt.datetime(2026, 4, 22, 20, tzinfo=utc)
        claude = sys.modules["_cctally_tui"]._tui_project_claude_source_data(
            ns["snapshot_to_envelope"](snap, now_utc=snap.generated_at))
        block = next(r["key"] for r in claude["quota"]["blocks"]
                     if r["start_at"] == _FROZEN_START)
        snap.source_bundle = SimpleNamespace(sources={
            "claude": SimpleNamespace(availability="ok", data=claude)})
        ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
        paths = {
            "block": "/api/block/" + quote(_FROZEN_START, safe=""),
            "qualified_block":
                "/api/source/claude/block/" + quote(block, safe=""),
            "milestones":
                "/api/milestones/claude/week/" + quote(week, safe=""),
        }

        def get(route):
            client = HTTPConnection("127.0.0.1", srv.server_address[1],
                                    timeout=PRESENCE_BACKSTOP_SECONDS)
            try:
                client.request("GET", paths[route])
                answer = client.getresponse()
                return answer.status, dict(answer.getheaders()), answer.read()
            finally:
                client.close()

        yield get
    finally:
        stop(srv, srv._test_thread)


@contextlib.contextmanager
def _held_stats_maintenance(env):
    with open(_lock(env, "stats"), "r") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        yield


@pytest.mark.parametrize(("skip_sync", "refusal", "tz_override"), [
    (False, "maintenance", None), (True, "maintenance", None),
    (True, "deferral", None), (True, "maintenance", "America/New_York"),
    (True, "leftover-marker", None),
], ids=["tick", "settings", "settings-during-rebuild", "tz-flag",
        "leftover-marker"])
def test_a_zone_saved_during_stats_maintenance_shows_at_once(
        env, monkeypatch, skip_sync, refusal, tz_override):
    """#1103. Detects a page that keeps every time in the old zone after the
    user saved another one, because the rebuild the save asked for met stats.db
    maintenance or a detached index rebuild and republished the old settings
    beside the old rows. The dashboard's `--tz` still wins over the saved
    zone, and the first build after the hold is complete. Detects also a
    `--no-sync` dashboard that rebuilds every few seconds for as long as a
    leftover repair marker stays, which only `db unblock` clears."""
    from zoneinfo import ZoneInfo
    db, tui = env["db"], sys.modules["_cctally_tui"]
    stats_path = _path(env, "stats")
    from _lib_view_models import blocks_row_label
    envelope = sys.modules["_cctally_dashboard_envelope"]
    config = sys.modules["_cctally_config"]
    _seed_current_week(env)
    _write_claude_turns(env, "zone", ("2026-05-31T10:00:00.000Z",
                                      "2026-05-31T20:00:00.000Z"))
    tick = _dashboard_publisher(env, monkeypatch, tz_override=tz_override)
    first = tick(skip_sync=False)
    _assert_coherent(first)
    assert first.blocks_panel, "premise: a frame with zone-formatted rows"
    config.save_config({**config.load_config(),
                        "display": {"tz": "Asia/Tokyo"}})
    shown = tz_override or "Asia/Tokyo"
    monkeypatch.setattr(env["store"], "_STATS_OPEN_MAINTENANCE_WAIT_S", 0.05)
    with contextlib.ExitStack() as hold, monkeypatch.context() as patched:
        if refusal == "leftover-marker":
            claim, why = db._claim_repair_marker(stats_path)
            assert claim is not None, why
            hold.callback(db._release_repair_marker, stats_path, claim)
        else:
            hold.enter_context(_held_stats_maintenance(env))
        if refusal == "deferral":
            def rebuilding(**_kwargs):
                raise db.StatsEpochRebuildDeferred("pending")
            patched.setitem(env["ns"], "_tui_build_snapshot", rebuilding)
        held = tick(skip_sync=skip_sync)
    assert held.last_sync_error, "premise: the build was refused"
    assert held.daily_panel is first.daily_panel, "premise: the kept rows"
    display = envelope.snapshot_to_envelope(
        held, now_utc=_KEEP_NOW,
        display_tz_pref_override=tz_override)["display"]
    assert display["resolved_tz"] == shown, display
    assert [row.label for row in held.blocks_panel] == [
        blocks_row_label(dt.datetime.fromisoformat(row.start_at),
                         ZoneInfo(shown)) for row in first.blocks_panel]
    assert tui._tui_snapshot_retries_stats(held) is (
        refusal != "leftover-marker"), held.sync_failures
    settled = tick(skip_sync=skip_sync)
    _assert_coherent(settled)
    assert not tui._tui_snapshot_retries_stats(settled)
    assert [row.label for row in settled.blocks_panel] == [
        row.label for row in held.blocks_panel]


def _assert_detail_unavailable(answer):
    status, headers, body = answer
    assert status == 503, answer
    assert headers.get("Retry-After") == "1", headers
    assert json.loads(body)["error"].endswith("detail unavailable"), body


@pytest.mark.parametrize("route", _DETAIL_ROUTES[:1])
def test_detail_routes_answer_beside_a_stats_writer(env, monkeypatch, route):
    """#1199 §4.5. Detects a modal that says "block not found" about a block
    the panel lists, or answers 500 or different numbers, because a cctally
    process is writing stats.db. An uncommitted transaction and a commit
    shorter than the request's budget change nothing; a longer one, and
    maintenance, answer the retryable 503 and never an absence. A corrupt
    stats.db keeps the answer it had."""
    with _detail_routes(env, monkeypatch) as get:
        settled = get(route)
        assert settled[0] == 200, settled
        with _stats_writer(env, "BEGIN IMMEDIATE"):
            assert get(route)[::2] == settled[::2]
        with _stats_writer(env, "BEGIN EXCLUSIVE", hold_s=0.3):
            assert get(route)[::2] == settled[::2]
        with _stats_writer(env, "BEGIN EXCLUSIVE"):
            _assert_detail_unavailable(get(route))
        with _held_stats_maintenance(env):
            _assert_detail_unavailable(get(route))
        assert get(route)[::2] == settled[::2]
        _seed(env, "stats", "corrupt")
        corrupt = get(route)
    assert corrupt[0] == {"block": 200, "qualified_block": 200,
                          "milestones": 500}[route], corrupt


@pytest.mark.parametrize("route", ["block"])
def test_a_refused_retained_facts_read_is_not_recomputed(
        env, monkeypatch, route):
    """#1199 §4.5. A closed block's retained total is frozen; its entries
    are worth another amount by now. Detects a modal that shows the
    recomputed total because the read of the retained one met a writer."""
    dash = sys.modules["_cctally_dashboard"]
    real = dash._retained_block_facts_or_none
    with _detail_routes(env, monkeypatch) as get:
        status, _headers, body = get(route)
        settled = json.loads(body)
        settled = settled.get("data", settled)
        assert status == 200
        assert settled["facts_source"] == "retained"
        assert abs(settled["cost_usd"] - 4.5) < 1e-9
        # Non-vacuity: recomputing would answer another total.
        assert abs(settled["samples"][-1]["cum"] - 4.5) > 1.0

        def beside_a_writer(*args, **kwargs):
            with _stats_writer(env, "BEGIN EXCLUSIVE"):
                return real(*args, **kwargs)

        monkeypatch.setattr(dash, "_retained_block_facts_or_none",
                            beside_a_writer)
        _assert_detail_unavailable(get(route))


@pytest.mark.parametrize("point, heals", [("first_probe", 0), ("malformed", 1)])
def test_a_locked_stats_open_is_busy_not_corrupt(env, monkeypatch, point,
                                                 heals):
    """#1199 §4.7. Detects an owner open that calls a database another
    process is committing to corrupt, tells the user to rebuild or repair it,
    and hands it to the corruption heal. Every step of the live open that can
    meet the lock, and a first open that lost the race to create the index,
    says busy and closes its connection; a malformed file still takes the
    corruption path."""
    core, db, store = env["core"], env["db"], env["store"]
    _arm_stats_writer(env)
    path = _path(env, "stats")
    good = path.read_bytes()
    opened: list = []
    healed: list = []
    real_open, real_harden = store.stats_open_guarded, store._harden_stats_family

    with contextlib.ExitStack() as writers:
        def lock():
            writers.enter_context(_stats_writer(env, "BEGIN EXCLUSIVE"))

        def open_guarded(*args, **kwargs):
            conn = real_open(*args, **kwargs)
            conn.execute("PRAGMA busy_timeout=50")
            opened.append(conn)
            return conn

        def harden(*args, **kwargs):
            real_harden(*args, **kwargs)
            if point == "epoch_read":       # the probe has passed
                opened[-1].execute("PRAGMA busy_timeout=50")
                lock()

        def heal(_store, _exc, **_kw):
            healed.append(point)
            if point != "post_heal_probe":
                return False
            path.write_bytes(good)
            lock()
            return True

        real_guard = store.stats_open_time_guard

        @contextlib.contextmanager
        def another_open_won(**kwargs):
            with real_guard(**kwargs):
                # While this first open waited, another one created the index
                # and a writer has it.
                path.write_bytes(good)
                opened[-1].execute("PRAGMA busy_timeout=50")
                lock()
                yield

        if point == "first_open":
            path.unlink()
            monkeypatch.setattr(store, "stats_open_time_guard",
                                another_open_won)
        monkeypatch.setattr(store, "stats_open_guarded", open_guarded)
        monkeypatch.setattr(store, "_harden_stats_family", harden)
        monkeypatch.setattr(store, "HEAL_HOOK", heal)
        if point in ("post_heal_probe", "malformed"):
            path.write_bytes(b"definitely not sqlite" * 256)
        elif point == "first_probe":
            lock()
        with core.establish_authority("process"):
            with pytest.raises(sqlite3.DatabaseError) as raised:
                core.open_db()
    if point == "malformed":
        assert type(raised.value) is db.StatsDbCorruptError
    else:
        assert type(raised.value) is db.StatsDbBusyError, raised.value
        assert isinstance(raised.value, sqlite3.OperationalError)
        assert str(raised.value) == (
            "stats.db is busy: another process kept it locked; try again")
        assert db._is_sqlite_busy_error(raised.value.__cause__)
    assert len(healed) == heals
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


# ── #1199: a build that meets a stats.db writer keeps the frame ──────────


_BUILD_PANELS = _CACHE_PANELS + ("forecast", "trend", "percent_milestones")


def _shorten_stats_waits(env, monkeypatch):
    """A writer in these tests holds its lock past every wait, so each wait
    is made short: the owner open's busy timeout and the build allowance."""
    store = env["store"]
    real = store.apply_connection_policy

    def policy(conn, name, **kwargs):
        real(conn, name, **kwargs)
        if name == "stats":
            conn.execute("PRAGMA busy_timeout=50")

    monkeypatch.setattr(store, "apply_connection_policy", policy)
    real_open = store.stats_open_guarded

    def open_guarded(*args, **kwargs):
        conn = real_open(*args, **kwargs)
        conn.execute("PRAGMA busy_timeout=50")
        return conn

    monkeypatch.setattr(store, "stats_open_guarded", open_guarded)
    monkeypatch.setattr(env["access"], "STATS_BUILD_ALLOWANCE_S", 0.1)


@contextlib.contextmanager
def _contended_builds(env, monkeypatch, *, owner_open=False):
    """Every build of the block meets another connection's EXCLUSIVE lock on
    stats.db: from its owner phase's end on, or (``owner_open``) already at
    that phase's own open. Yields the list of the build attempts."""
    tui = sys.modules["_cctally_tui"]
    real = tui._tui_build_owner_phase
    attempts: list = []
    with contextlib.ExitStack() as writers, monkeypatch.context() as patched:
        _shorten_stats_waits(env, patched)

        def owner_phase(*, skip_sync):
            out = None if owner_open else real(skip_sync=skip_sync)
            attempts.append(skip_sync)
            if len(attempts) == 1:
                writers.enter_context(_stats_writer(env, "BEGIN EXCLUSIVE"))
            return real(skip_sync=skip_sync) if owner_open else out

        patched.setattr(tui, "_tui_build_owner_phase", owner_phase)
        yield attempts


def _stats_status(snap):
    return [(f.leg, f.database, f.refusal, f.refusal_source)
            for f in snap.sync_failures]


_BUSY_STATUS = [("stats-read", "stats", "busy", None)]


def _publishing_surface(env, monkeypatch, surface):
    """``(publish(), ref)`` for one of the three publishers of a snapshot
    build."""
    if surface != "tui":
        tick = _dashboard_publisher(env, monkeypatch)
        return (lambda **kw: tick(
            skip_sync=kw.get("skip_sync", surface == "settings"))), tick.ref
    core, tui = env["core"], sys.modules["_cctally_tui"]
    ref = env["ns"]["_SnapshotRef"](tui._tui_empty_snapshot(_KEEP_NOW))
    thread = tui._TuiSyncThread(ref, 60.0, skip_sync=False, now_utc=_KEEP_NOW)

    def publish(**_kw):
        with core.establish_authority("process"):
            with core.operation_boundary("snapshot-build"):
                thread._rebuild_once()
        return ref.get()

    return publish, ref


@pytest.mark.parametrize("met_at", ["read"])
@pytest.mark.parametrize("surface", ["ingest"])
def test_a_contended_build_keeps_the_frame(env, monkeypatch, surface, met_at):
    """#1199 §4.3. Detects a dashboard or terminal UI that empties its
    panels, or stamps a fresh sync time over them, because another cctally
    process kept stats.db locked for the length of one build. The frame stays
    whole with the busy status alone, and the build after it runs in full
    although nothing it reads has changed: the aborted one may already have
    consumed input of its own tick."""
    tui = sys.modules["_cctally_tui"]
    _seed_current_week(env)
    _arm_stats_writer(env)
    _write_claude_turns(env, "keep", ("2026-05-31T10:00:00.000Z",))
    publish, _ref = _publishing_surface(env, monkeypatch, surface)
    first = publish(skip_sync=False)
    assert first.last_sync_error is None, first.last_sync_error
    assert first.sessions and first.current_week and first.percent_milestones
    panels = _BUILD_PANELS + (
        () if surface == "tui" else _DASHBOARD_CACHE_PANELS)
    with _contended_builds(env, monkeypatch,
                           owner_open=met_at == "owner_open") as attempts:
        kept = publish()
    assert len(attempts) == 1, "the refused build was repeated"
    for field in panels:
        assert getattr(kept, field) == getattr(first, field), field
    assert kept.last_sync_at == (
        None if surface == "settings" else first.last_sync_at)
    assert kept.hydrating is False
    assert _stats_status(kept) == _BUSY_STATUS, kept.sync_failures
    assert "locked" in kept.last_sync_error, kept.last_sync_error
    full = _counted(monkeypatch, tui, "_tui_build_sessions")
    cleared = publish()
    assert full["n"] >= 1, "the next build reused the idle frame"
    assert cleared.last_sync_error is None, cleared.last_sync_error
    assert cleared.sync_failures == ()
    assert cleared.sessions == first.sessions
    full["n"] = 0
    publish(skip_sync=False)
    assert surface == "tui" or full["n"] == 0, "idle reuse never came back"


@pytest.mark.parametrize("point", ["fold"])
def test_an_abort_releases_the_codex_overlay(env, monkeypatch, point):
    """#1199 §4.3. A build holds the Codex source gate from its capture to
    its fold. Detects a refused stats.db read that leaves it held, which
    blocks every later share render until it times out, or that leaves the
    caches half changed, so the next build publishes other Codex numbers than
    an uninterrupted one."""
    from _codex_zstd_fixtures import token_records, write_rollout
    now = dt.datetime(2026, 7, 20, 12, tzinfo=dt.timezone.utc)
    tui = sys.modules["_cctally_tui"]
    sources = sys.modules["_cctally_dashboard_sources"]
    _arm_stats_writer(env)
    rollouts = (pathlib.Path(env["root"]) / ".codex" / "sessions"
                / "2026" / "07" / "20")

    def turns(name, count):
        write_rollout(rollouts / f"rollout-{name}.jsonl", token_records(
            count, session_id=f"00000000-0000-4000-8000-00000000000{name}"))

    turns(1, 2)
    tick = _dashboard_publisher(env, monkeypatch)
    first = tick(skip_sync=False, now=now)
    assert first.last_sync_error is None, first.last_sync_error
    turns(2, 3)
    seen: list = []
    with contextlib.ExitStack() as writers, monkeypatch.context() as patched:
        _shorten_stats_waits(env, patched)

        def lock():
            if not seen:
                seen.append(point)
                writers.enter_context(_stats_writer(env, "BEGIN EXCLUSIVE"))

        def around(module, name, *, before):
            real = getattr(module, name)

            def wrapped(*args, **kwargs):
                if before:
                    lock()
                try:
                    out = real(*args, **kwargs)
                except BaseException as exc:
                    seen.append(type(exc).__name__)
                    raise
                if not before:
                    lock()
                return out

            patched.setattr(module, name, wrapped)

        if point == "capture":
            around(sources, "codex_projection_coherence", before=True)
        elif point == "between":
            around(tui, "capture_codex_source_state", before=False)
        else:
            around(tui, "build_codex_source_state_from_capture", before=True)
        kept = tick(skip_sync=False, now=now)
    assert seen[:1] == [point], "precondition: the build reached the point"
    assert (seen[1:] == ["StatsReadInterrupted"]) is (point != "between"), seen
    assert _stats_status(kept) == _BUSY_STATUS, kept.last_sync_error
    assert sources._CODEX_SOURCE_OPEN_OVERLAYS == 0
    assert sources._CODEX_SOURCE_OWNER_SECTIONS == 0
    after = tick(skip_sync=False, now=now).source_bundle.sources["codex"]
    env["ns"]["_lib_snapshot_cache"].reset_dispatch_state()
    sources.reset_codex_account_scope_cache()
    cold = tick(skip_sync=False, now=now).source_bundle.sources["codex"]
    assert after.data == cold.data
    before = first.source_bundle.sources["codex"]
    assert after.availability == cold.availability == before.availability
    assert after.data != before.data, "the second rollout never arrived"


@pytest.mark.parametrize("mode", ["sync", "frozen"])
def test_a_dashboard_starts_beside_a_busy_writer(env, monkeypatch, mode):
    """#1199 §4.3 and §4.6. Detects a dashboard that does not start, or
    starts on empty panels, because a cctally process holds stats.db: it
    binds a loading frame that says so. A frozen dashboard has no sync thread
    to replace that frame, so its settle loop must run for it, must survive a
    maintenance command it meets on the way (which used to end it for good),
    and must end on the first complete frame. An update check that republishes
    the loading frame must not turn it into "no data"."""
    from types import SimpleNamespace
    dash, tui = sys.modules["_cctally_dashboard"], sys.modules["_cctally_tui"]
    core = env["core"]
    _seed_current_week(env)
    _arm_stats_writer(env)
    _write_claude_turns(env, "keep", ("2026-05-31T10:00:00.000Z",))
    tick = _dashboard_publisher(env, monkeypatch)
    with core.establish_authority("process"):
        env["cache"].sync_cache(conn := env["cache"].open_cache_db())
        conn.close()
        with _contended_builds(env, monkeypatch,
                               owner_open=mode != "frozen_read"):
            with contextlib.ExitStack() as writers, \
                    monkeypatch.context() as patched:
                def lock(*_args):
                    writers.enter_context(
                        _stats_writer(env, "BEGIN EXCLUSIVE"))

                if mode == "sync":
                    lock()
                elif mode == "sync_read":
                    real_week = tui._tui_build_current_week

                    def lock_then_read(*args, **kwargs):
                        lock()
                        return real_week(*args, **kwargs)

                    patched.setattr(tui, "_tui_build_current_week",
                                    lock_then_read)
                initial = dash._dashboard_initial_snapshot(
                    SimpleNamespace(no_sync=mode.startswith("frozen"),
                                    host="127.0.0.1"),
                    pinned_now=_KEEP_NOW, display_tz_pref_override=None)
    assert initial.hydrating is True and not initial.sessions
    assert tui._tui_is_hydrating_source_bundle(initial.source_bundle)
    assert _stats_status(initial) == _BUSY_STATUS, initial.sync_failures
    assert initial.doctor_payload and initial.envelope_precompute
    assert initial.last_sync_at is None
    assert tui._tui_snapshot_awaits_stats(initial)
    tick.ref.set(initial)
    env["ns"]["_DashboardUpdateCheckThread"](
        threading.Event(), hub=tick.hub, snapshot_ref=tick.ref,
        sync_lock=threading.Lock())._republish_with_fresh_envelope()
    assert tick.hub.published[-1].hydrating is True
    if mode.startswith("sync"):
        _assert_coherent(tick(skip_sync=False))
        return
    frames: list = []
    monkeypatch.setattr(env["store"], "_STATS_OPEN_MAINTENANCE_WAIT_S", 0.2)

    def locked(*, skip_sync):
        with (contextlib.nullcontext() if frames
              else _held_stats_maintenance(env)):
            frames.append(tick(skip_sync=skip_sync))

    stop, wanted, lock = (threading.Event(), threading.Event(),
                          threading.Lock())
    thread = dash._make_frozen_deferral_settle_thread(
        stop=stop, wanted=wanted, interval=0.05, ref=tick.ref, hub=tick.hub,
        sync_lock=lock, run_sync_now_locked=locked)
    wanted.set()
    thread.start()
    # timing-budget: a presence backstop; the loop ends by itself
    limit = time.monotonic() + 120
    while len(frames) < 2 and time.monotonic() < limit:
        time.sleep(0.01)
    dash._retire_frozen_deferral_settle(
        stop=stop, wanted=wanted, sync_lock=lock, thread=thread)
    assert len(frames) == 2, [f.last_sync_error for f in frames]
    met, settled = frames
    assert met.hydrating is True and tui._tui_snapshot_awaits_stats(met)
    assert tui._tui_is_hydrating_source_bundle(met.source_bundle)
    assert [f.refusal for f in met.sync_failures] == ["maintenance"]
    _assert_coherent(settled)
    assert settled.hydrating is False
    assert not tui._tui_snapshot_retries_stats(settled)


def _commit_reading(env, percent, minute):
    """A status-line reading another process records: journal line, index
    row and the milestones it crosses, in one committed ingest. On a thread
    of its own, which inherits none of the build's narrowed authority."""
    import _cctally_journal as journal
    import _lib_journal as wire
    at = f"2026-05-31T12:{minute:02d}:00Z"
    resets_at = int(dt.datetime(2026, 6, 3, tzinfo=dt.timezone.utc)
                    .timestamp())
    failed: list = []

    def commit():
        try:
            with env["core"].establish_authority("process"):
                journal.append_record(wire.make_obs(
                    at=at, src="statusline", provider="claude",
                    payload={"weekly_percent": float(percent),
                             "resets_at": resets_at, "source": "statusline",
                             "captured_at": at}))
                journal.run_stats_ingest(mode="authoritative")
        except BaseException as exc:  # noqa: BLE001 — asserted below
            failed.append(exc)

    thread = threading.Thread(target=commit)
    thread.start()
    thread.join(60)
    assert not thread.is_alive() and not failed, failed


def _panel_percents(snap):
    return (int(snap.current_week.used_pct + 1e-9),
            snap.percent_milestones[-1].percent)


@pytest.mark.parametrize("case", ["periodic"])
def test_a_commit_between_two_panel_reads_converges(env, monkeypatch, case):
    """#1199 §4.3 (R1). Each panel reads stats.db on its own, so a reading
    committed between two of them shows 10% used beside a 21% milestone. A
    periodic build corrects that on its next tick. Detects a frozen dashboard
    that keeps the disagreement for its whole life, in its first build or in
    the last one of its settle loop; a check that trusts the file's
    modification time, which two commits can share; a check that repeats
    without end while a process keeps committing; and a refused repeat that
    throws away the build completed before it, which no later tick redoes."""
    from types import SimpleNamespace
    dash, tui = sys.modules["_cctally_dashboard"], sys.modules["_cctally_tui"]
    core = env["core"]
    _seed_current_week(env)
    _write_claude_turns(env, "keep", ("2026-05-31T10:00:00.000Z",))
    tick = _dashboard_publisher(env, monkeypatch)
    tick(skip_sync=False)
    env["ns"]["_lib_snapshot_cache"].reset_dispatch_state()
    path = _path(env, "stats")
    real = tui._tui_build_current_week
    builds: list = []

    def read_then_commit(*args, **kwargs):
        out = real(*args, **kwargs)
        builds.append(out.used_pct)
        if len(builds) == 1 or case == "every_build":
            before = path.stat()
            _commit_reading(env, 20 + len(builds), len(builds))
            if case == "frozen_first_same_mtime":
                os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        return out

    monkeypatch.setattr(tui, "_tui_build_current_week", read_then_commit)
    if case == "refused_repeat":
        _arm_stats_writer(env)
        real_build = tui._tui_build_snapshot
        with contextlib.ExitStack() as contended:
            def build(*args, **kwargs):
                out = real_build(*args, **kwargs)
                if len(builds) == 1:
                    contended.enter_context(
                        _contended_builds(env, monkeypatch))
                return out

            monkeypatch.setitem(env["ns"], "_tui_build_snapshot", build)
            final = tick(skip_sync=True)
        assert final.last_sync_error is None, final.last_sync_error
        assert _panel_percents(final) == (10, 21)
        return
    if case == "periodic":
        # Non-vacuity: this is the disagreement the other cases must not keep.
        assert _panel_percents(tick(skip_sync=False)) == (10, 21)
        assert len(builds) == 1, "a periodic build was repeated"
        final = tick(skip_sync=False)
    elif case == "settle":
        final = tick(skip_sync=True)
    else:
        with core.establish_authority("process"):
            with core.operation_boundary("snapshot-build"):
                final = dash._dashboard_initial_snapshot(
                    SimpleNamespace(no_sync=True, host="127.0.0.1"),
                    pinned_now=_KEEP_NOW, display_tz_pref_override=None)
    if case == "every_build":
        assert len(builds) == 3
        assert _panel_percents(final) == (22, 23)
        return
    assert len(builds) == 2
    assert final.last_sync_error is None, final.last_sync_error
    assert _panel_percents(final) == (21, 21)


def _sync_failure_label(snap):
    return _failure_label(snap.last_sync_error, snap.sync_failures)


@pytest.mark.parametrize("evidence, met_at", [("lock", "owner_open"), ("repair_marker", "owner_open")])
def test_maintenance_needs_lock_evidence(env, monkeypatch, evidence, met_at):
    """#1199 §4.6. Detects a dashboard that reports a command maintaining
    stats.db when none runs (a stranded marker or record, a lock call the
    system refused), or that reads any of them as a cache repair. Only
    another process's lock is proof, whichever read of the build met it."""
    db, store = env["db"], env["store"]
    tui = sys.modules["_cctally_tui"]
    _seed_current_week(env)
    _write_claude_turns(env, "keep", ("2026-05-31T10:00:00.000Z",))
    tick = _dashboard_publisher(env, monkeypatch)
    first = tick(skip_sync=False)
    _assert_coherent(first)
    monkeypatch.setattr(store, "_STATS_OPEN_MAINTENANCE_WAIT_S", 0.1)
    path = _path(env, "stats")
    real_owner = tui._tui_build_owner_phase

    with contextlib.ExitStack() as held:
        def appear():
            if evidence == "lock":
                held.enter_context(_held_stats_maintenance(env))
            elif evidence == "repair_marker":
                marker = store._stats_repair_marker(path)
                marker.write_text("{}")
                held.callback(marker.unlink)
            elif evidence == "pending_quarantine":
                pending = db._quarantine_pending_path(path)
                pending.write_text("{}")
                held.callback(pending.unlink)
            else:
                real_flock = fcntl.flock

                def flock(fh, operation):
                    if getattr(fh, "name", None) == str(_lock(env, "stats")):
                        raise OSError(errno.ENOLCK, "No locks available")
                    return real_flock(fh, operation)

                held.enter_context(monkeypatch.context()).setattr(
                    store.fcntl, "flock", flock)

        def owner_phase(*, skip_sync):
            if met_at == "owner_open":
                appear()
            out = real_owner(skip_sync=skip_sync)
            if met_at == "read":
                appear()
            return out

        monkeypatch.setattr(tui, "_tui_build_owner_phase", owner_phase)
        kept = tick(skip_sync=True)
    monkeypatch.setattr(tui, "_tui_build_owner_phase", real_owner)
    assert kept.current_week == first.current_week
    assert _stats_status(kept) == [
        ("stats-open", "stats", "maintenance",
         "lock" if evidence == "lock" else None)], kept.last_sync_error
    assert _sync_failure_label(kept) == (
        "stats maintenance in progress" if evidence == "lock"
        else "⚠ server sync error")
    if met_at == "read":
        # The ended build may have consumed input of its own tick.
        full = _counted(monkeypatch, tui, "_tui_build_sessions")
        _assert_coherent(tick(skip_sync=False))
        assert full["n"] >= 1, "the next build reused the idle frame"
