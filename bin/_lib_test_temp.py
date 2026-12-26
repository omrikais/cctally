"""Release and remove an owned scratch tree without following links (#963, spec 5.1).

One traversal, three operations: ``inspect`` reports what would block deletion
and changes nothing; ``release`` makes the tree deletable without deleting it;
``remove`` deletes it.

The rules (spec 5.1, J3). ``lstat`` only, and a symlink is never followed:
removal unlinks the link itself. Directories are repaired top-down to
``mode | 0o700``; a regular file's mode is never changed, because a mode, like
a flag, belongs to the inode and a hard link shares it with a checkout. A
device crossing is reported before it is entered or modified. Only
UF_IMMUTABLE, UF_APPEND, SF_IMMUTABLE and SF_APPEND are cleared and every other
flag bit is kept; a flag is cleared on a non-directory only when it is singly
linked and owned by this user. Darwin deletion denies have the same guards.
Removal checks ACLs only on permission failure, and only on the entry and
its in-tree parent. Every mutation (ACL, flag, mode, unlink, rmdir) is
preceded by a fresh ``lstat`` that must show the same device, inode and file
type. A privileged or unsupported flag fails visibly; there is no sudo and
no fallback.

Installed with the runner supervisor (``bin/_lib_runner_client.py`` INSTALL_SET),
so it parses on Python 3.9 and imports nothing outside the standard library.
"""
from __future__ import annotations

import ctypes
import errno
import functools
import os
import stat
import sys
from dataclasses import dataclass, field

UF_IMMUTABLE = 0x00000002
UF_APPEND = 0x00000004
SF_IMMUTABLE = 0x00020000
SF_APPEND = 0x00040000
BLOCKING_FLAGS = (("UF_IMMUTABLE", UF_IMMUTABLE), ("UF_APPEND", UF_APPEND),
                  ("SF_IMMUTABLE", SF_IMMUTABLE), ("SF_APPEND", SF_APPEND))
BLOCKING_MASK = UF_IMMUTABLE | UF_APPEND | SF_IMMUTABLE | SF_APPEND
REFUSAL_KINDS = frozenset({"device", "nlink", "owner", "identity", "privileged", "error"})


@dataclass(frozen=True)
class Finding:
    path: str
    kind: str      # mode | flag | acl | device | nlink | owner | identity | privileged | error
    detail: str


@dataclass
class Result:
    findings: list = field(default_factory=list)
    left: list = field(default_factory=list)   # entries refused or not removable
    removed: bool = False                      # remove(): the root is gone

    @property
    def refusals(self):
        return [f for f in self.findings if f.kind in REFUSAL_KINDS]

    @property
    def ok(self):
        return not self.refusals and not self.left


# The real operations, bound once at import. A test that monkeypatches
# ``os.lstat`` (tests/test_write_attribution_tools.py does, to fake an
# unreadable probe) may still have it patched when a fixture releases its tree,
# because the monkeypatch fixture can be torn down after that fixture; the
# kernel must see the real filesystem regardless.
_LSTAT = os.lstat
_LISTDIR = os.listdir
_CHMOD = os.chmod
_CHFLAGS = getattr(os, "chflags", None)
_UNLINK = os.unlink
_RMDIR = os.rmdir
_GETEUID = os.geteuid
_OPEN = os.open
_FSTAT = os.fstat
_CLOSE = os.close


class RealOps(object):
    """The filesystem seam. Tests substitute facts the host cannot produce."""

    def lstat(self, path, *, dir_fd=None):
        if dir_fd is not None:
            return _LSTAT(os.path.basename(path), dir_fd=dir_fd)
        return _LSTAT(path)

    def listdir(self, path, *, dir_fd):
        names = _LISTDIR(dir_fd)
        return [os.fsencode(n) for n in names] if isinstance(path, bytes) else names

    def chmod_dir(self, path, mode):
        try:
            _CHMOD(path, mode, follow_symlinks=False)
        except NotImplementedError:
            # No lchmod on Linux; the caller has just verified by lstat that
            # this name is a directory, never a link.
            _CHMOD(path, mode)

    def set_flags(self, path, flags):
        if _CHFLAGS is None:
            raise AttributeError("os.chflags is not available on this platform")
        _CHFLAGS(path, flags, follow_symlinks=False)

    def clear_deletion_denies(self, path, st, rights):
        # The path lookup is only a probe. Read and modify the actual ACL
        # through one verified descriptor, including on mode-000 files.
        fd = _OPEN(path, getattr(os, "O_EVTONLY", 0x8000) | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            current = _FSTAT(fd)
            if (not os.path.samestat(st, current) or stat.S_IFMT(current.st_mode) != stat.S_IFMT(st.st_mode) or
                    current.st_uid != st.st_uid or
                    (not stat.S_ISDIR(current.st_mode) and current.st_nlink != 1)):
                raise OSError("entry changed before ACL write")
            lib = _acl_lib()
            acl = lib.acl_get_fd_np(fd, _ACL_EXTENDED)
            if not acl:
                _check_acl(-1)
            try:
                if _trim_denies(lib, acl, rights) != rights:
                    raise OSError("ACL changed before repair")
                current = _FSTAT(fd)
                if current.st_uid != st.st_uid or (not stat.S_ISDIR(current.st_mode) and current.st_nlink != 1):
                    raise OSError("entry changed before ACL write")
                _check_acl(lib.acl_set_fd(fd, acl))
            finally:
                lib.acl_free(acl)
        finally:
            _CLOSE(fd)

    def unlink(self, path):
        _UNLINK(path)

    def rmdir(self, path):
        _RMDIR(path)

    def uid(self):
        return _GETEUID()


def _flags(st):
    return getattr(st, "st_flags", 0) or 0


def _why(exc):
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


def _entry_findings(path, st, root_dev):
    if st.st_dev != root_dev:
        return [Finding(path, "device", "device crossing")]
    out = []
    if stat.S_ISDIR(st.st_mode) and st.st_mode & 0o700 != 0o700:
        out.append(Finding(path, "mode", "directory missing owner rwx (mode 0o%03o)"
                           % stat.S_IMODE(st.st_mode)))
    for name, bit in BLOCKING_FLAGS:
        if _flags(st) & bit:
            out.append(Finding(path, "flag", "deletion-blocking flag " + name))
    return out


def _top(root, ops, res):
    try:
        return ops.lstat(root)
    except FileNotFoundError:
        return None
    except OSError as exc:
        res.findings.append(Finding(root, "error", "inspection error: " + _why(exc)))
        return None


def _children(path, st, ops, res):
    """Pin the directory we visited for both enumeration and child lstat.

    A vanished directory or child (e.g. git auto-gc) cannot block deletion.
    A replacement must never supply the walk with new identities to trust.
    """
    try:
        fd = _OPEN(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(st, _FSTAT(fd)):
                res.findings.append(Finding(path, "identity", "directory changed before listing"))
                return None
            out = []
            for name in sorted(ops.listdir(path, dir_fd=fd)):
                child = os.path.join(path, name)
                try:
                    out.append((child, ops.lstat(child, dir_fd=fd)))
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    res.findings.append(Finding(child, "error", "inspection error: " + _why(exc)))
            return out
        finally:
            _CLOSE(fd)
    except FileNotFoundError:
        return []
    except OSError as exc:
        res.findings.append(Finding(path, "error", "inspection error: " + _why(exc)))
        return None


# _recheck's answer for an entry that no longer exists: nothing to mutate and
# nothing left behind, so neither a finding nor a refusal.
_GONE = object()


def _recheck(path, st, ops, res):
    """A fresh lstat of ``path`` that still shows the device, inode and file
    type the walk saw, else None with the refusal recorded, or _GONE when the
    entry has vanished. Every mutation (flag, mode, unlink, rmdir) is preceded
    by one (spec 5.1, J3)."""
    try:
        now = ops.lstat(path)
    except FileNotFoundError:
        return _GONE
    except OSError as exc:
        res.findings.append(Finding(path, "error", "repair refused: " + _why(exc)))
        return None
    if (now.st_dev, now.st_ino, stat.S_IFMT(now.st_mode)) != \
            (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode)):
        res.findings.append(Finding(path, "identity", "repair refused: entry changed during traversal"))
        return None
    return now


def _owned_inode(path, st, uid, res):
    if st.st_uid != uid:
        res.findings.append(Finding(path, "owner", "repair refused: owned by uid %d" % st.st_uid))
        return False
    if not stat.S_ISDIR(st.st_mode) and st.st_nlink != 1:
        res.findings.append(Finding(path, "nlink", "repair refused: inode has %d links" % st.st_nlink))
        return False
    return True


def _repair(path, st, ops, uid, res):
    """Make one entry deletable. False means refused: never descend into it.
    None means the entry vanished: there is nothing to repair or descend into."""
    blocking = _flags(st) & BLOCKING_MASK
    is_dir = stat.S_ISDIR(st.st_mode)
    needs_mode = is_dir and st.st_mode & 0o700 != 0o700
    if not blocking and not needs_mode:
        return True
    now = _recheck(path, st, ops, res)
    if now is _GONE:
        return None
    if now is None:
        return False
    if blocking:
        if not _owned_inode(path, now, uid, res):
            return False
        try:
            ops.set_flags(path, _flags(now) & ~BLOCKING_MASK)
        except (OSError, AttributeError) as exc:   # AttributeError: no chflags here
            names = ", ".join(n for n, b in BLOCKING_FLAGS if blocking & b)
            res.findings.append(Finding(path, "privileged", "repair refused: cannot clear %s (%s)"
                                        % (names, _why(exc))))
            return False
    if needs_mode:
        try:
            ops.chmod_dir(path, stat.S_IMODE(now.st_mode) | 0o700)
        except OSError as exc:
            res.findings.append(Finding(path, "error", "repair refused: " + _why(exc)))
            return False
    return True


# Darwin <sys/acl.h>. Work on a private copy of the ACL, preserving order,
# qualifiers, flags, allow entries and the other rights in a mixed deny.
_ACL_EXTENDED = 0x100
_DENY = 2
_DELETE = 1 << 4
_DELETE_CHILD = 1 << 6
_ONLY_INHERIT = 1 << 8


@functools.lru_cache(maxsize=1)
def _acl_lib():
    lib = ctypes.CDLL(None, use_errno=True)
    ptr, integer, mask = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint64
    lib.acl_get_link_np.argtypes = [ctypes.c_char_p, integer]
    lib.acl_get_link_np.restype = ptr
    lib.acl_get_fd_np.argtypes = [integer, integer]
    lib.acl_get_fd_np.restype = ptr
    lib.acl_get_entry.argtypes = [ptr, integer, ctypes.POINTER(ptr)]
    lib.acl_get_tag_type.argtypes = [ptr, ctypes.POINTER(integer)]
    lib.acl_get_qualifier.argtypes = [ptr]
    lib.acl_get_qualifier.restype = ptr
    lib.mbr_uuid_to_id.argtypes = [ptr, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(integer)]
    lib.mbr_uid_to_uuid.argtypes = [ctypes.c_uint, ptr]
    lib.mbr_check_membership.argtypes = [ptr, ptr, ctypes.POINTER(integer)]
    lib.acl_get_flagset_np.argtypes = [ptr, ctypes.POINTER(ptr)]
    lib.acl_get_flag_np.argtypes = [ptr, integer]
    lib.acl_get_permset_mask_np.argtypes = [ptr, ctypes.POINTER(mask)]
    lib.acl_set_permset_mask_np.argtypes = [ptr, mask]
    lib.acl_delete_entry.argtypes = [ptr, ptr]
    lib.acl_set_fd.argtypes = [integer, ptr]
    lib.acl_free.argtypes = [ptr]
    return lib


def _check_acl(status):
    if status < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return status


def _applies_to_user(lib, entry):
    """Darwin <membership.h>: resolve a user or check membership in a group."""
    qualifier = lib.acl_get_qualifier(entry)
    if not qualifier:
        _check_acl(-1)
    try:
        ident, kind = ctypes.c_uint(), ctypes.c_int()
        err = lib.mbr_uuid_to_id(qualifier, ctypes.byref(ident), ctypes.byref(kind))
        if err:
            raise OSError(err, os.strerror(err))
        if kind.value == 0:  # ID_TYPE_UID
            return ident.value == _GETEUID()
        if kind.value != 1:  # ID_TYPE_GID
            raise OSError("unknown ACL principal type")
        if ident.value == 12:  # Darwin's everyone group
            return True
        user, member = ctypes.create_string_buffer(16), ctypes.c_int()
        err = (lib.mbr_uid_to_uuid(_GETEUID(), user) or
               lib.mbr_check_membership(user, qualifier, ctypes.byref(member)))
        if err:
            raise OSError(err, os.strerror(err))
        return bool(member.value)
    finally:
        lib.acl_free(qualifier)


def _trim_denies(lib, acl, rights):
    entry, tag = ctypes.c_void_p(), ctypes.c_int()
    flags, mask = ctypes.c_void_p(), ctypes.c_uint64()
    removed = index = 0
    while True:
        if lib.acl_get_entry(acl, index, ctypes.byref(entry)) < 0:
            if ctypes.get_errno() == errno.EINVAL:  # past the last entry
                return removed
            _check_acl(-1)
        index += 1
        _check_acl(lib.acl_get_tag_type(entry, ctypes.byref(tag)))
        _check_acl(lib.acl_get_permset_mask_np(entry, ctypes.byref(mask)))
        if not mask.value & rights:
            continue
        _check_acl(lib.acl_get_flagset_np(entry, ctypes.byref(flags)))
        if _check_acl(lib.acl_get_flag_np(flags, _ONLY_INHERIT)):
            continue
        if not _applies_to_user(lib, entry):
            continue
        if tag.value != _DENY:
            # An earlier allow settles the right before any later deny.
            rights &= ~mask.value
            continue
        removed |= mask.value & rights
        if mask.value & ~rights:
            _check_acl(lib.acl_set_permset_mask_np(entry, mask.value & ~rights))
        else:
            _check_acl(lib.acl_delete_entry(acl, entry))
            index -= 1  # the next entry moved into this slot


def _deletion_acl(path, st, ops, res, uid=None, rights=_DELETE):
    """Inspect (uid=None) or repair. True if found, False if absent, None if refused."""
    if sys.platform != "darwin" or stat.S_ISLNK(st.st_mode):
        return False
    try:
        lib = _acl_lib()
        ctypes.set_errno(0)
        acl = lib.acl_get_link_np(os.fsencode(path), _ACL_EXTENDED)
        if not acl:
            if ctypes.get_errno() in (0, errno.ENOENT, getattr(errno, "ENOATTR", 93)):
                return False
            _check_acl(-1)
        try:
            denied = _trim_denies(lib, acl, rights)
            if not denied:
                return False
            for bit, name in ((_DELETE, "delete"), (_DELETE_CHILD, "delete_child")):
                if denied & bit:
                    res.findings.append(Finding(path, "acl", "deletion-blocking ACL deny " + name))
            if uid is None:
                return True
            now = _recheck(path, st, ops, res)
            if now is _GONE:
                return False
            if now is None or not _owned_inode(path, now, uid, res):
                return None
            ops.clear_deletion_denies(path, now, denied)
            return True
        finally:
            lib.acl_free(acl)
    except (AttributeError, OSError) as exc:
        res.findings.append(Finding(path, "error", "cannot process deletion ACL: " + _why(exc)))
        return None


def _remove_one(path, st, parent, ops, uid, res):
    """A single retry, only after repairing a deny on the target or its in-tree parent."""
    delete = ops.rmdir if stat.S_ISDIR(st.st_mode) else ops.unlink
    try:
        for attempt in range(2):
            now = _recheck(path, st, ops, res)
            if now is _GONE:
                return True
            if now is None:
                return False
            try:
                delete(path)
                return True
            except PermissionError:
                if attempt or sys.platform != "darwin":
                    raise
                changed = _deletion_acl(path, st, ops, res, uid, _DELETE)
                if changed is None:
                    return False
                if parent is not None:
                    repaired = _deletion_acl(os.path.dirname(path), parent, ops, res, uid, _DELETE_CHILD)
                    if repaired is None:
                        return False
                    changed |= repaired
                if not changed:
                    raise
    except FileNotFoundError:
        return True
    except OSError as exc:
        res.findings.append(Finding(path, "error", "repair refused: " + _why(exc)))
        return False


def inspect(root, *, ops=None):
    """Every finding under ``root``; changes nothing."""
    ops = ops or RealOps()
    root = os.fspath(root)
    res = Result()
    top = _top(root, ops, res)
    if top is None:
        return res
    stack = [(root, top)]
    while stack:
        path, st = stack.pop()
        found = _entry_findings(path, st, top.st_dev)
        res.findings.extend(found)
        if st.st_dev != top.st_dev:
            continue
        kids = _children(path, st, ops, res) if stat.S_ISDIR(st.st_mode) else []
        if kids is None:
            continue
        _deletion_acl(path, st, ops, res, rights=_DELETE | _DELETE_CHILD if kids else _DELETE)
        if kids:
            stack.extend(reversed(kids))
    return res


def _walk(root, ops, delete):
    ops = ops or RealOps()
    root = os.fspath(root)
    res = Result()
    top = _top(root, ops, res)
    if top is None:
        res.removed = delete and not res.findings
        return res
    uid = ops.uid()
    blocked = set()   # directories with something left below them

    def block_parent(path):
        if path != root:
            blocked.add(os.path.dirname(path))

    # Keep the parent's original identity for a denied child removal. The
    # root has no in-scope parent, even when it is a file.
    stack = [(root, top, None, False)]
    while stack:
        path, st, parent, exiting = stack.pop()
        if exiting:
            if path in blocked:
                block_parent(path)
            elif not _remove_one(path, st, parent, ops, uid, res):
                res.left.append(path)
                block_parent(path)
            continue
        found = _entry_findings(path, st, top.st_dev)
        res.findings.extend(found)
        repaired = False if any(f.kind == "device" for f in found) else _repair(path, st, ops, uid, res)
        if repaired is None:
            continue
        is_dir = stat.S_ISDIR(st.st_mode)
        kids = _children(path, st, ops, res) if repaired and is_dir else []
        if repaired and kids is not None and not delete:
            rights = _DELETE | _DELETE_CHILD if kids else _DELETE
            repaired = _deletion_acl(path, st, ops, res, uid, rights) is not None
        if not repaired or kids is None:
            res.left.append(path)
            block_parent(path)
            continue
        if is_dir:
            if delete:
                stack.append((path, st, parent, True))
            for child, cst in reversed(kids):
                stack.append((child, cst, st, False))
        elif delete and not _remove_one(path, st, parent, ops, uid, res):
            res.left.append(path)
            block_parent(path)
    if delete:
        try:
            ops.lstat(root)
        except FileNotFoundError:
            res.removed = True
        except OSError:
            res.removed = False
    return res


def release(root, *, ops=None):
    """Make ``root`` deletable without deleting it. Findings are recorded before
    each repair, so a caller can fail on what it found (spec J2)."""
    return _walk(root, ops, False)


def remove(root, *, ops=None):
    """Release and delete ``root`` in one walk; ``left`` names what stayed."""
    return _walk(root, ops, True)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2 or argv[0] not in ("inspect", "release", "remove"):
        sys.stderr.write("usage: _lib_test_temp.py {inspect|release|remove} PATH\n")
        return 2
    op, path = argv
    res = {"inspect": inspect, "release": release, "remove": remove}[op](path)
    shown = res.findings if op == "inspect" else res.refusals
    for f in shown:
        sys.stderr.write("%s: %s\n" % (f.detail, f.path))
    if op == "inspect":
        return 1 if res.findings else 0
    if op == "release":
        return 1 if res.refusals else 0
    return 0 if res.removed else 1


if __name__ == "__main__":
    sys.exit(main())
