"""R1 (#963 spec 9.1): the release kernel over injected filesystem facts, and on the real Darwin kernel.

Most of this module drives the portable branches through an ops seam whose
lstat reports flags, link counts, devices and identity swaps the host cannot
produce; the last section runs the real flags on Darwin.
"""
from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

import _lib_test_temp as T

REPO = Path(__file__).resolve().parent.parent
KERNEL = REPO / "bin" / "_lib_test_temp.py"
UF_NODUMP = 0x1
UF_HIDDEN = 0x8000


class FakeOps(T.RealOps):
    """Real files, plus injected facts the host filesystem cannot carry."""

    def __init__(self, flags=None, nlink=None, dev=None, swap=(), refuse=()):
        self.flags = {str(k): v for k, v in (flags or {}).items()}
        self.nlink = {str(k): v for k, v in (nlink or {}).items()}
        self.dev = {str(k): v for k, v in (dev or {}).items()}
        self.swap = {str(k) for k in swap}
        self.refuse = set(refuse)
        self.seen = {}
        self.calls = []

    def lstat(self, path, *, dir_fd=None):
        path = str(path)
        st = super().lstat(path, dir_fd=dir_fd)
        count = self.seen.get(path, 0)
        self.seen[path] = count + 1
        # A swapped entry shows a new inode from its second lstat on: the
        # walk saw one inode, and something else now sits at the same name.
        ino = st.st_ino + (10 ** 9 if path in self.swap and count >= 1 else 0)
        return types.SimpleNamespace(
            st_mode=st.st_mode, st_ino=ino, st_dev=self.dev.get(path, st.st_dev),
            st_nlink=self.nlink.get(path, st.st_nlink), st_uid=st.st_uid,
            st_flags=self.flags.get(path, 0))

    def listdir(self, path, *, dir_fd):
        self.calls.append(("listdir", str(path)))
        return super().listdir(path, dir_fd=dir_fd)

    def chmod_dir(self, path, mode):
        self.calls.append(("chmod_dir", str(path), mode))
        os.chmod(path, mode)

    def set_flags(self, path, flags):
        path = str(path)
        if self.flags.get(path, 0) & ~flags & sum(self.refuse):
            raise PermissionError(1, "Operation not permitted", path)
        self.calls.append(("set_flags", path, flags))
        self.flags[path] = flags

    def unlink(self, path):
        if self.flags.get(str(path), 0) & T.BLOCKING_MASK:
            raise PermissionError(1, "Operation not permitted", str(path))
        os.unlink(path)

    def rmdir(self, path):
        if self.flags.get(str(path), 0) & T.BLOCKING_MASK:
            raise PermissionError(1, "Operation not permitted", str(path))
        os.rmdir(path)



class VanishingOps(FakeOps):
    """A concurrent writer removes ``victim`` after the walk listed its parent
    and before the walk lists ``victim`` itself: git's detached auto-gc pruning
    a loose-object fan-out directory (``.git/objects/6f``) while the guard
    inspects the tree of the test whose commit started it (#963 census)."""

    def __init__(self, victim):
        super().__init__()
        self.victim = str(victim)

    def listdir(self, path, *, dir_fd):
        if str(path) == self.victim and os.path.isdir(self.victim):
            for name in os.listdir(self.victim):
                os.unlink(os.path.join(self.victim, name))
            os.rmdir(self.victim)
        return super().listdir(path, dir_fd=dir_fd)

@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    r.mkdir()
    yield r
    # The test's own cleanup, through real operations: a refusal test leaves
    # real (unflagged) entries behind, and the hygiene guard checks tmp_path.
    for dirpath, dirnames, _files in os.walk(r):
        for d in dirnames:
            p = os.path.join(dirpath, d)
            if not os.path.islink(p):
                os.chmod(p, 0o700)
    leftover = T.remove(r)
    assert leftover.removed, leftover.findings


def _ro(path, mode=0o555):
    os.chmod(path, mode)


def test_remove_deletes_the_abort_shape(root, tmp_path):
    """Spec 1.1's remnant: read-only directories whose only entries are a
    symlink, or an empty read-only directory. pytest's handler aborts on both."""
    target = tmp_path / "outside-target"
    target.mkdir()
    one = root / "freeze" / "roots" / "1"
    (one / "-p").mkdir(parents=True)
    os.symlink(str(target / "memory"), str(one / "-p" / "memory"))
    (root / "chain" / "inner").mkdir(parents=True)
    for d in (one / "-p", one, root / "chain" / "inner", root / "chain"):
        _ro(d)
    res = T.remove(root)
    assert res.removed and not res.refusals, res.findings
    assert target.is_dir() and list(target.iterdir()) == []


def test_a_hard_link_and_a_symlink_target_are_never_changed(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    shared = outside / "shared.txt"
    shared.write_text("checkout bytes")
    os.chmod(shared, 0o444)
    d = root / "d"
    d.mkdir()
    os.link(str(shared), str(d / "alias"))
    os.symlink(str(outside), str(d / "link"))
    _ro(d, 0o500)
    res = T.remove(root)
    assert res.removed and not res.refusals, res.findings
    assert shared.read_text() == "checkout bytes"
    assert stat.S_IMODE(os.lstat(shared).st_mode) == 0o444, "a hard-linked file's mode changed"
    assert os.lstat(shared).st_nlink == 1
    assert sorted(p.name for p in outside.iterdir()) == ["shared.txt"]


def test_release_clears_only_the_blocking_flags(root):
    f = root / "f"
    f.write_text("x")
    d = root / "d"
    d.mkdir()
    ops = FakeOps(flags={f: T.UF_IMMUTABLE | UF_NODUMP, d: T.UF_APPEND | UF_HIDDEN})
    res = T.release(root, ops=ops)
    assert not res.refusals, res.findings
    assert ops.flags[str(f)] == UF_NODUMP, "a blocking flag survived release, or an unrelated flag was cleared"
    assert ops.flags[str(d)] == UF_HIDDEN, "a blocking flag survived release, or an unrelated flag was cleared"
    assert {(x.path, x.detail) for x in res.findings if x.kind == "flag"} == {
        (str(f), "deletion-blocking flag UF_IMMUTABLE"),
        (str(d), "deletion-blocking flag UF_APPEND"),
    }
    assert T.remove(root, ops=ops).removed


def test_a_flagged_multiply_linked_inode_is_refused(root, tmp_path):
    alias = tmp_path / "alias"
    alias.write_text("x")
    linked = root / "linked"
    os.link(str(alias), str(linked))
    ops = FakeOps(flags={linked: T.UF_IMMUTABLE})
    res = T.remove(root, ops=ops)
    assert [(x.path, x.kind) for x in res.refusals] == [(str(linked), "nlink")], res.findings
    assert not any(c[0] == "set_flags" for c in ops.calls), "cleared a flag on a multiply linked inode"
    assert res.left == [str(linked)] and linked.exists() and not res.removed


def test_an_identity_swap_is_refused_before_any_mutation(root):
    sealed = root / "sealed"
    sealed.mkdir()
    (sealed / "f").write_text("x")
    _ro(sealed, 0o500)
    ops = FakeOps(swap={sealed})
    res = T.release(root, ops=ops)
    assert not any(c[0] == "chmod_dir" and c[1] == str(sealed) for c in ops.calls), (
        "repaired an entry whose identity changed")
    assert [(x.path, x.kind) for x in res.refusals] == [(str(sealed), "identity")], res.findings


@pytest.mark.parametrize("kind", ["file", "empty-dir"])
def test_an_identity_swap_is_refused_before_unlink_and_rmdir(root, kind):
    """963-CD-K6: the rechecks before unlink and rmdir are their own. A writable,
    unflagged file and an empty owner-rwx directory need no repair, so the only
    identity check between the walk's lstat and the deletion is the one right
    before it; a replacement at the same name must survive, refused and left."""
    entry = root / "victim"
    if kind == "file":
        entry.write_text("replacement")
    else:
        entry.mkdir()
    ops = FakeOps(swap={entry})
    res = T.remove(root, ops=ops)
    assert [(x.path, x.kind) for x in res.refusals] == [(str(entry), "identity")], res.findings
    assert os.path.lexists(entry), "deleted an entry whose identity changed"
    if kind == "file":
        assert entry.read_text() == "replacement"
    assert str(entry) in res.left and not res.removed, (res.left, res.removed)
    assert root.is_dir(), "removed the parent of a refused entry"


def test_a_privileged_flag_is_refused_visibly(root):
    f = root / "f"
    f.write_text("x")
    ops = FakeOps(flags={f: T.SF_IMMUTABLE}, refuse={T.SF_IMMUTABLE})
    res = T.release(root, ops=ops)
    assert [(x.path, x.kind) for x in res.refusals] == [(str(f), "privileged")], (
        "no visible refusal for a flag this user cannot clear: %r" % (res.findings,))
    assert "SF_IMMUTABLE" in res.refusals[0].detail


def test_a_device_crossing_is_reported_and_never_entered(root):
    mnt = root / "mnt"
    (mnt / "inner").mkdir(parents=True)
    _ro(mnt / "inner", 0o500)
    ops = FakeOps(dev={mnt: os.lstat(root).st_dev + 1})
    res = T.remove(root, ops=ops)
    assert res.left == [str(mnt)]
    assert [(x.path, x.detail) for x in res.findings if x.kind == "device"] == [(str(mnt), "device crossing")]
    assert ("listdir", str(mnt)) not in ops.calls
    assert stat.S_IMODE(os.lstat(mnt / "inner").st_mode) == 0o500


def test_inspect_reports_and_mutates_nothing(root):
    (root / "a" / "b").mkdir(parents=True)
    _ro(root / "a" / "b")
    _ro(root / "a")
    res = T.inspect(root)
    assert sorted((x.path, x.detail) for x in res.findings) == sorted([
        (str(root / "a"), "directory missing owner rwx (mode 0o555)"),
        (str(root / "a" / "b"), "directory missing owner rwx (mode 0o555)"),
    ]), "inspection found nothing: %r" % (res.findings,)
    assert stat.S_IMODE(os.lstat(root / "a").st_mode) == 0o555


def test_the_cli_removes_refuses_and_rejects_usage(tmp_path):
    victim = tmp_path / "v"
    (victim / "x").mkdir(parents=True)
    _ro(victim / "x")
    r = subprocess.run([sys.executable, "-B", str(KERNEL), "remove", str(victim)],
                       capture_output=True, text=True, timeout=45)
    assert r.returncode == 0 and not victim.exists(), r.stderr
    r = subprocess.run([sys.executable, "-B", str(KERNEL), "bogus", str(victim)],
                       capture_output=True, text=True, timeout=45)
    assert r.returncode == 2, r.stderr


@pytest.mark.parametrize("op", ["inspect", "release", "remove"])
def test_an_entry_a_concurrent_writer_removes_is_not_a_finding(root, op):
    """A vanished entry cannot block deletion, so it is neither a finding nor a
    refusal, and a removal still completes (#963 census: a guard false positive
    on a git repository whose detached auto-gc pruned objects/<xx>)."""
    gone = root / ".git" / "objects" / "6f"
    gone.mkdir(parents=True)
    (gone / "obj").write_text("x")
    res = getattr(T, op)(root, ops=VanishingOps(gone))
    assert res.findings == [], "a vanished entry was reported: %r" % (res.findings,)
    assert not gone.exists()
    if op == "remove":
        assert res.removed and res.left == [], res


# ---------------------------------------------------------------- the real Darwin kernel
# The injected facts above cannot prove that the real chflags and lstat calls
# clear a blocking flag, read a hard link's count, or leave a linked file's mode
# and flags outside the tree alone. A wrong answer there wedges a runner's
# disk with undeletable scratch or changes a file the tests never owned.
DARWIN = pytest.mark.skipif(sys.platform != "darwin", reason="UF_IMMUTABLE and chflags are Darwin kernel "
                            "properties; the injected facts above prove the portable branches")


@pytest.fixture
def native_scratch(tmp_path):
    """Release THIS test's temporary tree through the kernel after every process the test
    started has exited, so pytest can remove it."""
    yield tmp_path
    res = T.release(tmp_path)
    assert not res.refusals, res.refusals


def _acl_lines(path):
    return subprocess.check_output(["/bin/ls", "-lde", str(path)], text=True).splitlines()[1:]


def _disarm_acl(path):
    # The runner outside this test may not yet know how to remove a deny.
    try:
        st = path.lstat()
    except FileNotFoundError:
        return
    assert st.st_uid == os.geteuid()
    assert stat.S_ISDIR(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
    subprocess.run(["/bin/chmod", "-N", path], check=True)


@DARWIN
def test_a_swapped_directory_cannot_supply_outside_children(root, tmp_path):
    """A directory switched after its lstat must not redirect ACL repair or unlink."""
    sub = root / "sub"
    sub.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    kept = outside / "kept"
    kept.write_text("kept")

    class SwapAfterStat(T.RealOps):
        def lstat(self, path, **kwargs):
            st = super().lstat(path, **kwargs)
            if path == str(sub) and stat.S_ISDIR(st.st_mode):
                sub.rename(tmp_path / "original")
                sub.symlink_to(outside)
            return st

    try:
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete", kept], check=True)
        before = _acl_lines(kept)
        res = T.remove(root, ops=SwapAfterStat())
        assert res.refusals and not res.removed
        assert kept.exists() and kept.read_text() == "kept" and _acl_lines(kept) == before
    finally:
        if sub.is_symlink():
            sub.unlink()
        _disarm_acl(kept)


@DARWIN
def test_an_empty_directorys_delete_child_deny_is_harmless(root):
    """An empty directory's deny blocks neither its own removal nor any child."""
    try:
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete_child", root], check=True)
        before = _acl_lines(root)
        inspected, released = T.inspect(root), T.release(root)
        assert not inspected.findings and not released.findings, (inspected, released)
        assert before and _acl_lines(root) == before
    finally:
        _disarm_acl(root)


@DARWIN
def test_release_repairs_only_deletion_acl_rights(root):
    """#1233: a mixed deny must retain its other permissions and neighboring ACEs."""
    sub = root / "sub"
    sub.mkdir()
    f = sub / "f"
    f.write_text("x")
    try:
        for entry in ("everyone deny delete,delete_child,chown", "everyone allow list"):
            subprocess.run(["/bin/chmod", "+a", entry, sub], check=True)
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete", f], check=True)
        before = _acl_lines(sub)
        inspected = T.inspect(root)
        assert _acl_lines(sub) == before and {x.path for x in inspected.findings} == {str(sub), str(f)}
        os.chmod(sub, 0)
        os.chflags(sub, stat.UF_IMMUTABLE)
        res = T.release(root)
        assert res.ok, res.findings
        after = _acl_lines(sub)
        assert any("deny chown" in line for line in after) and any("allow list" in line for line in after), after
        assert not any("delete" in line for line in after + _acl_lines(f))
        f.unlink()
        sub.rmdir()
    finally:
        if sub.exists() and stat.S_ISDIR(sub.lstat().st_mode):
            os.chflags(sub, 0)
            os.chmod(sub, 0o700)
            _disarm_acl(sub)
            _disarm_acl(f)


@DARWIN
@pytest.mark.parametrize("refusal", ["owner", "nlink", "identity"])
def test_a_deletion_acl_is_not_repaired_on_an_unsafe_inode(root, refusal):
    """Fake the unsafe fact so a failed test cannot leave a shared deny on disk."""
    f = root / "f"
    f.write_text("x")
    ops = FakeOps(swap=[f] if refusal == "identity" else (), nlink={f: 2} if refusal == "nlink" else {})
    if refusal == "owner":
        ops.uid = lambda: os.geteuid() + 1
    try:
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete", f], check=True)
        before = _acl_lines(f)
        res = T.release(root, ops=ops)
        assert [(x.path, x.kind) for x in res.refusals] == [(str(f), refusal)], res.findings
        assert _acl_lines(f) == before
    finally:
        _disarm_acl(f)


@DARWIN
def test_release_does_not_change_another_users_deletion_deny(root):
    """An ACE for someone else is not a deletion obstacle for the owner."""
    try:
        subprocess.run(["/bin/chmod", "+a", "user:root deny delete", root], check=True)
        before = _acl_lines(root)
        assert before and T.release(root).findings == []
        assert _acl_lines(root) == before
    finally:
        _disarm_acl(root)


@DARWIN
def test_delete_child_repair_stays_inside_the_supplied_root(root, tmp_path):
    """#1233: never repair an outside parent or change an inode through a link."""
    target = tmp_path / "target"
    target.write_text("kept")
    subprocess.run(["/bin/chmod", "+a", "everyone deny chown", target], check=True)
    before = _acl_lines(target)
    alias = root / "alias"
    os.link(target, alias)
    (root / "link").symlink_to(target)
    try:
        subprocess.run(["/bin/chmod", "+a", "everyone deny delete_child", root], check=True)
        refused = T.remove(alias)
        assert refused.refusals and alias.exists() and any("delete_child" in line for line in _acl_lines(root))
        assert T.remove(root).removed
        assert target.read_text() == "kept" and _acl_lines(target) == before
    finally:
        _disarm_acl(root)


@DARWIN
def test_the_kernel_clears_real_blocking_flags_and_keeps_unrelated_ones(native_scratch):
    """R1 on the real kernel: blocking flags cleared, unrelated flags kept."""
    root = native_scratch / "kernel"
    (root / "d").mkdir(parents=True)
    f = root / "d" / "f"
    f.write_text("x")
    os.chflags(f, stat.UF_IMMUTABLE | stat.UF_NODUMP)
    os.chflags(root / "d", stat.UF_APPEND | stat.UF_HIDDEN)
    res = T.release(root)
    assert not res.refusals, res.findings
    assert os.lstat(f).st_flags & (stat.UF_IMMUTABLE | stat.UF_APPEND) == 0, "a real blocking flag survived release"
    assert os.lstat(f).st_flags & stat.UF_NODUMP
    assert os.lstat(root / "d").st_flags & stat.UF_HIDDEN
    assert T.remove(root).removed


# The runner rightly refuses to repair a shared inode. The process that sets
# the flag must therefore survive a SIGKILL of pytest (#1247). Its stdin has
# one writer (pytest), and the runner's TERM sweep also wakes it, even if the
# signal arrives between setting the flag and entering select.
_FLAG_OWNER = """
import ctypes, os, select, signal, stat, sys

fd = int(sys.argv[1])
wake, send = os.pipe()
os.set_blocking(send, False)
signal.set_wakeup_fd(send, warn_on_full_buffer=False)
signals = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
for sig in signals:
    signal.signal(sig, lambda *_: None)
signal.pthread_sigmask(signal.SIG_UNBLOCK, signals)

fchflags = ctypes.CDLL(None, use_errno=True).fchflags
fchflags.argtypes = (ctypes.c_int, ctypes.c_uint)
def set_flags(flags):
    if fchflags(fd, flags) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    if os.fstat(fd).st_flags != flags:
        raise RuntimeError("fixture flags did not stick")

st = os.fstat(fd)
if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 2
        or st.st_flags & stat.UF_IMMUTABLE
        or not all(os.path.samestat(st, os.lstat(p)) for p in sys.argv[2:])):
    raise RuntimeError("unexpected immutable fixture identity")
if not select.select([0, wake], [], [], 0)[0]:
    try:
        set_flags(st.st_flags | stat.UF_IMMUTABLE)
        os.write(1, b"+")
        select.select([0, wake], [], [])
    finally:
        set_flags(st.st_flags)
"""


@contextmanager
def _immutable_pair(alias, peer):
    """Pin our new inode from exclusive creation through verified restoration."""
    with alias.open("xb", buffering=0) as fixture:
        fixture.write(b"x")
        fd = fixture.fileno()
        before = os.fstat(fd)
        os.link(alias, peer)
        with subprocess.Popen([sys.executable, "-B", "-c", _FLAG_OWNER, str(fd), alias, peer],
                              pass_fds=(fd,), start_new_session=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as owner:
            if owner.stdout.read(1) != b"+":
                raise RuntimeError(f"fixture owner exited before arming {alias}")
            yield
            after = alias.lstat()
            assert os.path.samestat(before, after) and os.path.samestat(after, peer.lstat())
            assert after.st_nlink == 2 and after.st_mode == before.st_mode
            assert after.st_flags == before.st_flags | stat.UF_IMMUTABLE
        # Popen.__exit__ closes the writer and waits for the owner.
        assert owner.returncode == 0 and os.fstat(fd).st_flags == before.st_flags


@DARWIN
def test_the_kernel_refuses_a_real_flagged_hard_link(native_scratch):
    """R1 on the real kernel: flags apply to the inode, so a flagged file with a
    second link is refused and its outside alias keeps the flag."""
    alias = native_scratch / "alias"
    root = native_scratch / "kernel"
    root.mkdir()
    with _immutable_pair(alias, root / "linked"):
        res = T.remove(root)
        assert [(x.path, x.kind) for x in res.refusals] == [(str(root / "linked"), "nlink")], res.findings


@DARWIN
def test_an_update_test_cleanup_failure_fails_the_harness_and_spares_hard_links(native_scratch):
    """O1 (#963): bin/cctally-update-test cleans through the kernel. A recursive
    chmod would change a hard-linked file's mode through the link; the kernel
    never changes a file's mode, refuses a flagged multiply linked inode, and
    the refusal turns an otherwise passing run into a failure."""
    repo = Path(__file__).resolve().parent.parent
    tmpdir = native_scratch / "tmpdir"
    tmpdir.mkdir()
    flagged_alias = native_scratch / "flagged-alias"
    mode_alias = native_scratch / "mode-alias"
    mode_alias.write_text("y")
    os.chmod(mode_alias, 0o444)
    original = mode_alias.lstat()
    env = dict(os.environ, TMPDIR=str(tmpdir), CCTALLY_TEST_JOBS="4")
    proc = subprocess.Popen([str(repo / "bin" / "cctally-update-test")], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    try:
        root = None
        deadline = time.monotonic() + 20
        while root is None and time.monotonic() < deadline and proc.poll() is None:
            found = sorted(tmpdir.glob("cctally-update-test.*"))
            root = found[0] if found else None
            time.sleep(0.02)
        assert root is not None and proc.poll() is None, (
            "the harness finished before the obstacles could be planted")
        os.link(mode_alias, root / "mode-obstacle")
        obstacle = root / "flag-obstacle"
        with _immutable_pair(flagged_alias, obstacle):
            out, err = proc.communicate(timeout=85)
            mode = mode_alias.lstat()
            assert os.path.samestat(original, mode) and mode.st_nlink == 1
            assert stat.S_IMODE(mode.st_mode) == 0o444 and mode.st_flags == original.st_flags
        assert "failed: 0" in out, "the scenarios must pass for this test to mean anything:\n" + out
        assert any("refused" in line and "2 links" in line and str(obstacle) in line
                   for line in err.splitlines()), err
        assert any("cctally-update-test:" in line and "scratch" in line and str(root) in line
                   for line in err.splitlines()), err
        assert proc.returncode == 1, (
            "a cleanup failure did not fail the harness (status %r)\n%s" % (proc.returncode, err))
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        os.chmod(mode_alias, 0o644)


# One line per pytest report of the nested session, so the flag owner's
# TEARDOWN report itself is read: a nonzero exit and a diagnostic somewhere in
# the output are also what a guard that saw the flag only at the session
# backstop would produce (963-CD-K5).
FLAG_TAP = '''
import json, os

def pytest_runtest_logreport(report):
    with open(os.environ["FLAG_TAP_OUT"], "a") as fh:
        fh.write(json.dumps({"nodeid": report.nodeid, "when": report.when,
                             "outcome": report.outcome, "text": report.longreprtext}) + "\\n")
'''


@DARWIN
def test_the_guard_fails_a_real_blocking_flag_and_releases_it(native_scratch):
    """G1's flag case on the real kernel (#963 spec 9.1): the flag owner's
    teardown fails with the flagged path and its own node id."""
    repo = Path(__file__).resolve().parent.parent
    child = native_scratch / "child"
    child.mkdir()
    (child / "test_flag.py").write_text(textwrap.dedent('''
        import os, stat
        def test_leaves_a_flag(tmp_path):
            f = tmp_path / "f"
            f.write_text("x")
            os.chflags(f, stat.UF_IMMUTABLE)
    '''))
    tap = native_scratch / "tap"
    tap.mkdir()
    (tap / "flag_tap.py").write_text(FLAG_TAP)
    reports_path = tap / "reports.jsonl"
    env = {"HOME": str(native_scratch / "fake-home"), "TZ": "Etc/UTC", "PATH": "/usr/bin:/bin",
           "PYTHONPATH": os.pathsep.join([str(repo / "tests"), str(repo / "bin"), str(tap)]),
           "FLAG_TAP_OUT": str(reports_path)}
    bt = native_scratch / "bt"
    proc = subprocess.run([sys.executable, "-m", "pytest", "-p", "conftest", "-p", "flag_tap", "-q",
                           "-p", "no:cacheprovider", "--basetemp", str(bt), str(child)],
                          env=env, capture_output=True, text=True, timeout=110, cwd=str(child))
    flagged = [p for p in bt.rglob("f") if os.lstat(p).st_flags & stat.UF_IMMUTABLE]
    reports = ([json.loads(line) for line in reports_path.read_text().splitlines()]
               if reports_path.exists() else [])
    try:
        assert proc.returncode == 1, "a test that left UF_IMMUTABLE passed:\n" + proc.stdout
        teardown = [r for r in reports if r["nodeid"].endswith("::test_leaves_a_flag")
                    and r["when"] == "teardown"]
        assert len(teardown) == 1, "expected one teardown report: %r" % (reports,)
        owner = teardown[0]
        assert owner["outcome"] == "failed", (
            "the flag owner's teardown did not fail:\n%s\n%s" % (owner, proc.stdout))
        planted = [p for p in bt.rglob("f") if p.parent.name.startswith("test_leaves_a_flag")]
        assert len(planted) == 1, planted
        assert any("temp hygiene: %s left deletion-blocking flag UF_IMMUTABLE by %s" % (
            spelling, owner["nodeid"]) in owner["text"]
            for spelling in {str(planted[0]), os.path.realpath(planted[0])}), owner["text"]
        assert flagged == [], "the guard reported the flag but did not release it"
    finally:
        for p in flagged:
            os.chflags(p, 0)
