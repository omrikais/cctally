"""Clone-first copies (#940 D2, spec §6.7).

`bin/_lib_clone_copy.py` copies a file or a tree by APFS clone where it can
and by a real copy where it cannot, with the results `shutil.copy2` and
`shutil.copytree` give for the same inputs. These tests hold it to three
things: the clone is actually taken on a same-volume APFS copy (a spy on the
clone call and the module's own counts), it is never a hardlink, and every
observable result — contents, modes, timestamps, symlink policy, ignore lists
and what happens when the destination already exists — equals the stdlib's.
"""

import errno
import importlib.util
import os
import pathlib
import shutil
import sqlite3
import stat
import sys

import pytest

import _store_snapshot
from conftest import load_script, redirect_paths

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "_lib_clone_copy_under_test", str(ROOT / "bin" / "_lib_clone_copy.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CC = _load()

# The runners' scratch is APFS (the internal disk, or the enrolled root image),
# so a Darwin run clones; any other platform takes the real copy.
EXPECT_CLONE = sys.platform == "darwin"


def _source_tree(base):
    src = base / "src"
    (src / "sub" / "deep").mkdir(parents=True)
    (src / "a.txt").write_bytes(b"alpha\n" * 1000)
    (src / "exec.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    os.chmod(str(src / "exec.sh"), 0o755)
    (src / "private").write_bytes(b"secret")
    os.chmod(str(src / "private"), 0o600)
    (src / "sub" / "b.bin").write_bytes(bytes(range(256)) * 64)
    (src / "sub" / "deep" / "c.txt").write_text("gamma\n", encoding="utf-8")
    (src / "sub" / "skip.pyc").write_bytes(b"compiled")
    (src / "empty").write_bytes(b"")
    os.symlink("a.txt", str(src / "link-to-file"))
    os.symlink("sub", str(src / "link-to-dir"))
    old = 1_500_000_000_123_456_789
    os.utime(str(src / "a.txt"), ns=(old, old))
    os.utime(str(src / "sub" / "deep"), ns=(old + 7, old + 7))
    os.chmod(str(src / "sub" / "deep"), 0o750)
    return src


def _snapshot(root):
    """Every observable property of a copied tree, keyed by relative path."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(str(root)):
        for name in sorted(dirnames + filenames):
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, str(root))
            st = os.lstat(path)
            entry = {"mode": stat.S_IMODE(st.st_mode), "type": stat.S_IFMT(st.st_mode)}
            if stat.S_ISLNK(st.st_mode):
                entry["target"] = os.readlink(path)
            else:
                entry["mtime_ns"] = st.st_mtime_ns
            if stat.S_ISREG(st.st_mode):
                with open(path, "rb") as fh:
                    entry["data"] = fh.read()
            out[rel] = entry
    return out


@pytest.mark.parametrize("symlinks", [pytest.param(False, id="follow"),
                                      pytest.param(True, id="symlinks")])
@pytest.mark.parametrize("ignored", [pytest.param(False, id="all"),
                                     pytest.param(True, id="ignore")])
def test_a_tree_copy_equals_shutil_copytree(tmp_path, symlinks, ignored):
    src = _source_tree(tmp_path)
    ignore = shutil.ignore_patterns("*.pyc") if ignored else None
    shutil.copytree(str(src), str(tmp_path / "oracle"), symlinks=symlinks, ignore=ignore)
    counts = {}
    CC.copytree(str(src), str(tmp_path / "clone"), symlinks=symlinks, ignore=ignore,
                counts=counts)
    assert _snapshot(tmp_path / "clone") == _snapshot(tmp_path / "oracle")
    if ignored:
        assert not (tmp_path / "clone" / "sub" / "skip.pyc").exists()
    files = sum(1 for e in _snapshot(tmp_path / "clone").values()
                if e["type"] == stat.S_IFREG)
    assert sum(counts.values()) == files, counts
    assert counts.get("clone" if EXPECT_CLONE else "copy") == files, counts


def test_a_same_volume_copy_calls_the_clone_and_is_never_a_hardlink(tmp_path, monkeypatch):
    src = tmp_path / "f.bin"
    src.write_bytes(os.urandom(1 << 16))
    calls = []
    real = CC._clone_fd

    def spy(fd, destination):
        calls.append(destination)
        return real(fd, destination)

    monkeypatch.setattr(CC, "_clone_fd", spy)
    counts = {}
    dst = tmp_path / "g.bin"
    assert CC.copy2(str(src), str(dst), counts=counts) == str(dst)
    assert len(calls) == 1, "the clone path was not taken"
    assert counts == {("clone" if EXPECT_CLONE else "copy"): 1}
    s, d = os.stat(str(src)), os.stat(str(dst))
    assert s.st_ino != d.st_ino
    assert s.st_nlink == 1 and d.st_nlink == 1
    assert dst.read_bytes() == src.read_bytes()
    # Independence: writing the copy leaves the source untouched.
    with open(str(dst), "r+b") as fh:
        fh.write(b"changed")
    assert src.read_bytes() != dst.read_bytes()


@pytest.mark.parametrize("code", [pytest.param(errno.EXDEV, id="cross-volume"),
                                  pytest.param(errno.ENOTSUP, id="unsupported")])
def test_an_unsupported_or_cross_volume_clone_falls_back_to_a_real_copy(
        tmp_path, monkeypatch, code):
    def refuse(fd, destination):
        raise OSError(code, os.strerror(code), destination)

    monkeypatch.setattr(CC, "_clone_fd", refuse)
    src = _source_tree(tmp_path)
    shutil.copytree(str(src), str(tmp_path / "oracle"))
    counts = {}
    CC.copytree(str(src), str(tmp_path / "copy"), counts=counts)
    assert _snapshot(tmp_path / "copy") == _snapshot(tmp_path / "oracle")
    assert "clone" not in counts and counts["copy"] > 0, counts


def test_linux_takes_the_real_copy(tmp_path, monkeypatch):
    # The module's own platform lookup, never the interpreter-wide
    # `sys.platform`, which every other module reads too (#940 D-2 F16).
    monkeypatch.setattr(CC, "_PLATFORM", "linux")
    src = tmp_path / "f"
    src.write_bytes(b"x" * 4096)
    counts = {}
    CC.copy2(str(src), str(tmp_path / "g"), counts=counts)
    assert counts == {"copy": 1}
    assert (tmp_path / "g").read_bytes() == src.read_bytes()


@pytest.mark.parametrize("code", [pytest.param(errno.EIO, id="eio"),
                                  pytest.param(errno.ENOSPC, id="enospc"),
                                  pytest.param(errno.EACCES, id="eacces")])
def test_a_genuine_io_error_propagates(tmp_path, monkeypatch, code):
    def fail(fd, destination):
        raise OSError(code, os.strerror(code), destination)

    monkeypatch.setattr(CC, "_clone_fd", fail)
    src = tmp_path / "f"
    src.write_bytes(b"data")
    with pytest.raises(OSError) as info:
        CC.copy2(str(src), str(tmp_path / "g"))
    assert info.value.errno == code
    assert not (tmp_path / "g").exists(), "a genuine failure fell back to a copy"


def test_file_level_behaviour_equals_shutil_copy2(tmp_path):
    src = _source_tree(tmp_path)
    for name in ("into-dir-oracle", "into-dir-clone"):
        (tmp_path / name).mkdir()
    # Into a directory: the basename is kept.
    assert CC.copy2(str(src / "a.txt"), str(tmp_path / "into-dir-clone")) == \
        os.path.join(str(tmp_path / "into-dir-clone"), "a.txt")
    shutil.copy2(str(src / "a.txt"), str(tmp_path / "into-dir-oracle"))
    assert _snapshot(tmp_path / "into-dir-clone") == _snapshot(tmp_path / "into-dir-oracle")
    # follow_symlinks=False copies the link itself.
    CC.copy2(str(src / "link-to-file"), str(tmp_path / "l-clone"), follow_symlinks=False)
    shutil.copy2(str(src / "link-to-file"), str(tmp_path / "l-oracle"), follow_symlinks=False)
    assert os.readlink(str(tmp_path / "l-clone")) == os.readlink(str(tmp_path / "l-oracle"))
    # The same file is refused the same way.
    with pytest.raises(shutil.SameFileError):
        CC.copy2(str(src / "a.txt"), str(src / "a.txt"))
    # A missing source fails the same way.
    with pytest.raises(FileNotFoundError):
        CC.copy2(str(src / "absent"), str(tmp_path / "absent-copy"))


def test_an_existing_destination_file_is_overwritten_in_place_as_copy2_does(tmp_path):
    src = tmp_path / "src.txt"
    src.write_bytes(b"new contents\n")
    results = {}
    for name, copier in (("oracle", shutil.copy2), ("clone", CC.copy2)):
        dst = tmp_path / ("dst-" + name)
        dst.write_bytes(b"old contents that are longer\n")
        inode = os.stat(str(dst)).st_ino
        copier(str(src), str(dst))
        results[name] = (dst.read_bytes(), os.stat(str(dst)).st_ino == inode,
                         os.stat(str(dst)).st_mtime_ns)
    assert results["clone"] == results["oracle"]


def test_destination_collisions_behave_as_copytree(tmp_path):
    src = _source_tree(tmp_path)
    for name in ("oracle", "clone"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.txt").write_bytes(b"pre-existing")
    with pytest.raises(FileExistsError):
        shutil.copytree(str(src), str(tmp_path / "oracle"))
    with pytest.raises(FileExistsError):
        CC.copytree(str(src), str(tmp_path / "clone"))
    shutil.copytree(str(src), str(tmp_path / "oracle"), dirs_exist_ok=True)
    CC.copytree(str(src), str(tmp_path / "clone"), dirs_exist_ok=True)
    assert _snapshot(tmp_path / "clone") == _snapshot(tmp_path / "oracle")


def test_a_dangling_symlink_behaves_as_copytree(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "real").write_bytes(b"r")
    os.symlink("missing-target", str(src / "dangling"))
    with pytest.raises(shutil.Error):
        shutil.copytree(str(src), str(tmp_path / "oracle"))
    with pytest.raises(shutil.Error):
        CC.copytree(str(src), str(tmp_path / "clone"))
    shutil.copytree(str(src), str(tmp_path / "oracle2"), ignore_dangling_symlinks=True)
    CC.copytree(str(src), str(tmp_path / "clone2"), ignore_dangling_symlinks=True)
    assert _snapshot(tmp_path / "clone2") == _snapshot(tmp_path / "oracle2")
    shutil.copytree(str(src), str(tmp_path / "oracle3"), symlinks=True)
    CC.copytree(str(src), str(tmp_path / "clone3"), symlinks=True)
    assert _snapshot(tmp_path / "clone3") == _snapshot(tmp_path / "oracle3")


def test_the_module_is_public_and_imports_nothing_private():
    source = (ROOT / "bin" / "_lib_clone_copy.py").read_text(encoding="utf-8")
    import ast
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}, imported
    ast.parse(source, feature_version=(3, 9))
    # Public, so public tests can import it (spec §6.7): `bin/_lib_*` is not a
    # public glob, so the module needs its own allowlist entry. The allowlist
    # is itself mirror-private, so the public mirror checks only the module.
    if (ROOT / ".mirror-allowlist").is_file():
        allowlist = (ROOT / ".mirror-allowlist").read_text(
            encoding="utf-8").splitlines()
        assert "bin/_lib_clone_copy.py" in allowlist
        assert "!bin/_lib_clone_copy.py" not in allowlist


def test_the_shared_corpus_copier_clones_a_data_dir_under_its_shared_lock(
        tmp_path, monkeypatch):
    # copy_shared_corpus takes every file of the DATA DIRECTORY through the
    # clone path, with the scale's build lock held SHARED for the whole walk,
    # and still excludes the SQLite sidecars. It copies no provider root: a
    # corpus whose stores must describe its own tree is built, not copied
    # (#1099), so the sibling `claude/` here must not reach the copy.
    import fcntl

    import _shared_corpus as SC
    scale = tmp_path / "corpus" / "small"
    data = scale / "data"
    (data / "journal").mkdir(parents=True)
    (data / "stats.db").write_bytes(b"s" * 8192)
    (data / "stats.db-wal").write_bytes(b"w")
    (data / "journal" / "a.jsonl").write_text("{}\n", encoding="utf-8")
    (scale / "claude").mkdir()
    (scale / "claude" / "b.jsonl").write_text("{}\n", encoding="utf-8")
    module = SC._load_clone_copy()
    lock = SC.corpus_lock_path(scale.parent, scale.name)
    real = module._clone_fd
    calls, held = [], []

    def spy(fd, destination):
        with open(str(lock), "a") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                held.append(False)
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
        calls.append(os.path.basename(destination))
        return real(fd, destination)

    monkeypatch.setattr(module, "_clone_fd", spy)
    result = SC.copy_shared_corpus(data, tmp_path / "copy")
    assert result == tmp_path / "copy"
    assert sorted(calls) == ["a.jsonl", "stats.db"], calls
    assert held == [True, True], "the shared build lock was not held during the copy"
    assert not (result / "stats.db-wal").exists()
    assert (result / "stats.db").read_bytes() == b"s" * 8192
    assert (result / "journal" / "a.jsonl").read_text(encoding="utf-8") == "{}\n"
    assert not (result / "claude").exists()
    assert os.stat(str(result / "stats.db")).st_ino != os.stat(str(data / "stats.db")).st_ino



# --- clone_regular_file: the strict clone (#1000 spec 5.1, T2) ---------------
#
# The transcript probe must never write a byte copy of the store. Its clone is
# therefore this strict variant: any failure raises, with the syscall errno, and
# nothing is ever copied, hardlinked or overwritten in its place.


def _as_darwin(monkeypatch):
    """Make the strict clone reach its clone call on any host."""
    monkeypatch.setattr(CC, "_PLATFORM", "darwin")
    monkeypatch.setattr(CC, "_fclonefileat", lambda: (lambda *_a: 0))


_STRICT_ERRNOS = ("ENOTSUP", "EOPNOTSUPP", "EXDEV", "EINVAL", "EPERM",
                  "EEXIST", "EIO", "ENOSPC")


@pytest.mark.parametrize("name", [n for n in _STRICT_ERRNOS if hasattr(errno, n)])
def test_the_strict_clone_raises_every_clone_errno_and_copies_nothing(
        tmp_path, monkeypatch, name):
    """Stored-data safety: a clone the filesystem refuses (HFS+/exFAT ENOTSUP,
    a cross-volume EXDEV) or fails (EIO, ENOSPC, ...) must raise that errno and
    never fall back to a byte copy, which on a 4 GB transcript store fills the
    volume (#1000)."""
    code = getattr(errno, name)
    _as_darwin(monkeypatch)
    attempts = []

    def refuse(fd, destination):
        attempts.append(destination)
        raise OSError(code, os.strerror(code), destination)

    monkeypatch.setattr(CC, "_clone_fd", refuse)
    src = tmp_path / "f"
    src.write_bytes(b"store bytes")
    with pytest.raises(OSError) as info:
        CC.clone_regular_file(str(src), str(tmp_path / "g"), counts={})
    assert info.value.errno == code
    assert attempts, "the clone call was never attempted"
    assert not (tmp_path / "g").exists(), "a refused clone created a destination"


@pytest.mark.parametrize("case", ["no-symbol", "not-darwin"])
def test_the_strict_clone_without_fclonefileat_is_unsupported(
        tmp_path, monkeypatch, case):
    """Machine safety: a host that cannot clone at all reports ENOTSUP, the
    refusal the probe maps to "unavailable", rather than copying the store."""
    if case == "no-symbol":
        monkeypatch.setattr(CC, "_PLATFORM", "darwin")
        monkeypatch.setattr(CC, "_fclonefileat", lambda: None)
    else:
        monkeypatch.setattr(CC, "_PLATFORM", "linux")
    src = tmp_path / "f"
    src.write_bytes(b"x")
    with pytest.raises(OSError) as info:
        CC.clone_regular_file(str(src), str(tmp_path / "g"))
    assert info.value.errno == errno.ENOTSUP
    assert not (tmp_path / "g").exists()


def test_the_strict_clone_refuses_a_fifo_without_blocking(tmp_path, monkeypatch):
    """Machine safety: a FIFO planted where the store should be must fail with
    EINVAL at once; a blocking open would hang the rebuild under its locks."""
    import threading

    _as_darwin(monkeypatch)

    def unexpected(fd, destination):
        raise AssertionError("a non-regular source reached the clone call")

    monkeypatch.setattr(CC, "_clone_fd", unexpected)
    fifo = tmp_path / "fifo"
    os.mkfifo(str(fifo))
    outcome = []

    def run():
        try:
            CC.clone_regular_file(str(fifo), str(tmp_path / "g"))
        except OSError as exc:
            outcome.append(exc.errno)
        else:
            outcome.append(None)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "opening a FIFO source blocked"
    assert outcome == [errno.EINVAL]
    assert not (tmp_path / "g").exists()


def test_the_strict_clone_never_follows_a_symlinked_source(tmp_path, monkeypatch):
    """Stored-data safety: a symlinked store member must fail (ELOOP) rather
    than clone whatever the link points at."""
    _as_darwin(monkeypatch)
    monkeypatch.setattr(CC, "_clone_fd", lambda fd, destination: None)
    target = tmp_path / "target"
    target.write_bytes(b"elsewhere")
    os.symlink(str(target), str(tmp_path / "link"))
    with pytest.raises(OSError) as info:
        CC.clone_regular_file(str(tmp_path / "link"), str(tmp_path / "g"))
    assert info.value.errno == errno.ELOOP
    assert not (tmp_path / "g").exists()


def test_the_strict_clone_counts_one_clone_and_never_a_copy(tmp_path, monkeypatch):
    """Measurement accuracy: a successful strict clone is reported as a clone,
    so the counts can never hide a copy."""
    _as_darwin(monkeypatch)

    def clone(fd, destination):
        with open(destination, "xb") as fh:
            fh.write(os.pread(fd, 1 << 16, 0))

    monkeypatch.setattr(CC, "_clone_fd", clone)
    src = tmp_path / "f"
    src.write_bytes(b"cloned")
    counts = {}
    dst = str(tmp_path / "g")
    assert CC.clone_regular_file(str(src), dst, counts=counts) == dst
    assert counts == {"clone": 1}
    assert (tmp_path / "g").read_bytes() == b"cloned"


def test_the_strict_clone_takes_a_real_apfs_clone(tmp_path):
    """Stored-data accuracy: on the runner's APFS scratch, with no seam, the
    strict clone produces a destination with the source's bytes on a new inode;
    elsewhere it reports ENOTSUP and creates nothing."""
    src = tmp_path / "f.bin"
    src.write_bytes(os.urandom(1 << 16))
    dst = tmp_path / "g.bin"
    counts = {}
    if not EXPECT_CLONE:
        with pytest.raises(OSError) as info:
            CC.clone_regular_file(str(src), str(dst), counts=counts)
        assert info.value.errno == errno.ENOTSUP
        assert not dst.exists() and counts == {}
        return
    CC.clone_regular_file(str(src), str(dst), counts=counts)
    assert counts == {"clone": 1}
    assert dst.read_bytes() == src.read_bytes()
    assert os.stat(str(dst)).st_ino != os.stat(str(src)).st_ino
    assert os.stat(str(dst)).st_nlink == 1


# -- tests/_store_snapshot.py (#1248) ---------------------------------------

@pytest.mark.parametrize("path", ["clone", "copy"])
def test_a_store_snapshot_restores_independent_fresh_files(monkeypatch, tmp_path, path):
    """Accuracy (#1248): a restored world must never share a write with the
    snapshot or a sibling world, and must never look like the store it
    replaced to a memo keyed on a file's identity. Holds on both paths: new
    inodes with one link, new modification times, the source's modes, a
    symlink's target copied as a file, and the SQLite sidecars kept with their
    database."""
    if path == "copy":
        monkeypatch.setattr(_store_snapshot.clone_copy(), "_PLATFORM", "linux")
    live = tmp_path / "live"
    (live / "journal").mkdir(parents=True)
    live.chmod(0o700)
    (tmp_path / "outside").write_bytes(b"linked")
    (live / "link").symlink_to(tmp_path / "outside")
    (live / "journal" / "observations.jsonl").write_bytes(b"{}\n")
    writer = sqlite3.connect(live / "cache.db")
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE t(v)")
    writer.execute("INSERT INTO t VALUES('committed in the WAL')")
    writer.commit()
    assert (live / "cache.db-wal").stat().st_size > 0
    (live / "cache.db").chmod(0o600)
    for item in live.rglob("*"):
        os.utime(item, ns=(10**18, 10**18))

    counts = {}
    snapshot = tmp_path / "snapshot"
    _store_snapshot.copy_store_tree(live, snapshot, counts=counts)
    worlds = [tmp_path / "world-1", tmp_path / "world-2"]
    for world in worlds:
        _store_snapshot.copy_store_tree(snapshot, world, counts=counts)
    if sys.platform == "darwin":
        # Restored again at the SAME path, as the F17 walk does. APFS never
        # reuses an inode, and that alone tells the restores apart: a clone
        # keeps its source's birth time. Elsewhere an inode may come back.
        load_script()
        import _cctally_journal as journal
        same_path = tmp_path / "same-path"
        replaced = None
        for _restore in range(3):
            _store_snapshot.copy_store_tree(snapshot, same_path)
            info, identity = journal._quota_identity(path=str(same_path / "cache.db"))
            assert journal._quota_same_file(identity, info, identity[3])
            assert replaced is None or not journal._quota_same_file(
                replaced, info, identity[3]), "the replaced store's identity"
            replaced = identity
            shutil.rmtree(same_path)
    files = ["cache.db", "cache.db-wal", "cache.db-shm", "link",
             "journal/observations.jsonl"]
    expected = "clone" if path == "clone" and EXPECT_CLONE else "copy"
    assert counts == {expected: 3 * len(files)}
    seen = {(live / name).stat().st_ino for name in files}
    for tree in (snapshot, *worlds):
        assert sorted(str(item.relative_to(tree)) for item in tree.rglob("*")
                      if not item.is_dir()) == sorted(files)
        assert stat.S_IMODE(tree.stat().st_mode) == 0o700
        assert stat.S_IMODE((tree / "cache.db").stat().st_mode) == 0o600
        for name in files:
            info = (tree / name).lstat()
            assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1, name
            assert info.st_mtime_ns > 10**18, name
            assert info.st_ino not in seen, name
            seen.add(info.st_ino)

    writer.close()

    def rows(tree):
        conn = sqlite3.connect(tree / "cache.db")
        try:
            return [row[0] for row in conn.execute("SELECT v FROM t ORDER BY rowid")]
        finally:
            conn.close()

    conn = sqlite3.connect(worlds[0] / "cache.db")
    conn.execute("INSERT INTO t VALUES('world 1 only')")
    conn.commit()
    conn.close()
    (worlds[0] / "link").write_bytes(b"changed")
    with open(worlds[0] / "journal" / "observations.jsonl", "ab") as fh:
        fh.write(b"{}\n")
    assert rows(worlds[0]) == ["committed in the WAL", "world 1 only"]
    for tree in (worlds[1], snapshot):
        assert rows(tree) == ["committed in the WAL"]
        assert (tree / "link").read_bytes() == b"linked"
        assert (tree / "journal" / "observations.jsonl").read_bytes() == b"{}\n"
    assert (tmp_path / "outside").read_bytes() == b"linked"


STORES = ("stats", "cache", "conversations")
INCARNATION = "conversations_incarnation_id"


def _new_app(monkeypatch, root):
    """The empty data directory of a freshly loaded product, as the setup
    helpers of `create_empty_stores` hold it."""
    redirect_paths(load_script(), monkeypatch, root)
    return pathlib.Path(sys.modules["_cctally_core"].APP_DIR)


def _create(monkeypatch, *stores, native=False):
    counts = {}
    if native:
        monkeypatch.setenv("CCTALLY_TEST_NATIVE_STORES", "1")
    else:
        monkeypatch.delenv("CCTALLY_TEST_NATIVE_STORES", raising=False)
    with sys.modules["_cctally_core"].establish_authority("process"):
        _store_snapshot.create_empty_stores(*stores, counts=counts)
    return counts


def _closed(path):
    """A store at rest, read without touching its sidecars."""
    return sqlite3.connect("%s?mode=ro&immutable=1" % path.as_uri(), uri=True)


def _store_contents(path):
    conn = _closed(path)
    try:
        schema = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY 1, 2").fetchall()
        rows = {name: conn.execute('SELECT * FROM "%s"' % name).fetchall()
                for kind, name, _table, sql in schema
                if kind == "table" and not (sql or "").startswith("CREATE VIRTUAL")}
        # The two cells a reused store must renew.
        rows["schema_migrations"] = [name for name, _at in rows["schema_migrations"]]
        rows["cache_meta"] = [row for row in rows.get("cache_meta", ())
                              if row[0] != INCARNATION]
        pragmas = {name: conn.execute("PRAGMA " + name).fetchone()
                   for name in ("user_version", "page_size", "auto_vacuum")}
    finally:
        conn.close()
    # An immutable connection reports no WAL mode; the header's version bytes do.
    return schema, rows, pragmas, path.read_bytes()[18:20]


def _tree_entries(root):
    return {str(item.relative_to(root)): (
        stat.S_IMODE(item.stat().st_mode), item.stat().st_size if item.is_file() else None)
        for item in root.rglob("*")}


def _incarnation(app):
    conn = _closed(app / "conversations.db")
    try:
        return conn.execute(
            "SELECT value FROM cache_meta WHERE key=?", (INCARNATION,)).fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("path", ["clone", "copy"])
def test_reused_empty_stores_equal_native_ones(monkeypatch, tmp_path, path):
    """Accuracy (#1248): a helper whose stores come from the shared input must
    leave exactly what creating them leaves. A missing file, another mode or
    journal mode, a lost row or a stale schema would make every test behind
    that helper check a store no user has."""
    if path == "copy":
        monkeypatch.setattr(_store_snapshot.clone_copy(), "_PLATFORM", "linux")
    native = _new_app(monkeypatch, tmp_path / "native")
    assert _create(monkeypatch, *STORES, native=True) == {"native": len(STORES)}
    reused = _new_app(monkeypatch, tmp_path / "reused")
    counts = _create(monkeypatch, *STORES)
    assert set(counts) == {"clone" if path == "clone" and EXPECT_CLONE else "copy"}
    assert _tree_entries(reused) == _tree_entries(native)
    for store in STORES:
        assert _store_contents(reused / (store + ".db")) == \
            _store_contents(native / (store + ".db")), store


@pytest.mark.parametrize("path", ["clone", "copy"])
def test_reused_stores_share_nothing(monkeypatch, tmp_path, path):
    """Accuracy (#1248): a write by one test must reach neither another test's
    stores nor the input the next test is given, and two stores with one
    incarnation id would let a memo take one for the other. A store that kept
    the input's migration times would claim to be older than its test."""
    if path == "copy":
        monkeypatch.setattr(_store_snapshot.clone_copy(), "_PLATFORM", "linux")
    apps = []
    for name, now in (("one", "2031-01-02T03:04:05Z"), ("two", "2032-01-02T03:04:05Z")):
        apps.append(_new_app(monkeypatch, tmp_path / name))
        monkeypatch.setattr(sys.modules["_cctally_core"], "now_utc_iso", lambda now=now: now)
        source = _store_snapshot.store_input(*STORES)
        before = {item: item.read_bytes() for item in source.rglob("*") if item.is_file()}
        assert "native" not in _create(monkeypatch, *STORES)
        for store in STORES:
            conn = _closed(apps[-1] / (store + ".db"))
            assert conn.execute("SELECT DISTINCT applied_at_utc FROM schema_migrations"
                                ).fetchall() == [(now,)], store
            conn.close()
    assert len({_incarnation(tree) for tree in (source, *apps)}) == 3
    for store in STORES:
        conn = sqlite3.connect(apps[0] / (store + ".db"))
        conn.execute("INSERT INTO schema_migrations VALUES('written by one', 'now')")
        conn.commit()
        conn.close()
        for tree, written in ((apps[0], 1), (apps[1], 0), (source, 0)):
            conn = _closed(tree / (store + ".db"))
            assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE "
                                "name='written by one'").fetchone() == (written,), store
            conn.close()
    assert {item: item.read_bytes()
            for item in source.rglob("*") if item.is_file()} == before


def test_a_directory_with_history_gets_native_stores(monkeypatch, tmp_path):
    """Accuracy (#1248): a stats.db created beside an existing cache exports
    that cache's Codex quota history to the journal. An empty store put there
    instead would skip the import and lose the history for good."""
    from test_cutover import _seed_quota
    app = _new_app(monkeypatch, tmp_path)
    _seed_quota(sys.modules["_cctally_core"])
    assert _create(monkeypatch, "stats") == {"native": 1}
    import _lib_journal
    exported = b"".join(item.read_bytes()
                        for item in (app / "journal").glob("bootstrap-*.jsonl"))
    assert _lib_journal.bootstrap_id("quota_window_snapshots", 1).encode() in exported


def test_a_changed_migration_registry_gets_native_stores(monkeypatch, tmp_path):
    """Accuracy (#1248): a test that registers its own migration must get
    stores that ran it, not the input's, which never did."""
    app = _new_app(monkeypatch, tmp_path)
    cache = sys.modules["_cctally_cache"]
    registry = cache._CONVERSATIONS_MIGRATIONS
    extra = type(registry[0])(len(registry) + 1, "999_test_only", lambda conn: None)
    monkeypatch.setattr(cache, "_CONVERSATIONS_MIGRATIONS", [*registry, extra])
    assert _create(monkeypatch, *STORES) == {"native": len(STORES)}
    conn = _closed(app / "conversations.db")
    assert conn.execute("SELECT COUNT(*) FROM schema_migrations "
                        "WHERE name='999_test_only'").fetchone() == (1,)
    conn.close()


@pytest.mark.parametrize("damage, message", [
    ("ledger", "cache.db: migration ledger"), ("head", "conversations.db: head"),
    ("wal", "cache.db-wal"), ("error", "a migration failed")])
def test_a_damaged_store_input_is_refused(monkeypatch, tmp_path, damage, message):
    """Accuracy (#1248): a half-built input (a migration that failed or did not
    run, an older head, commits still in the WAL) would otherwise become the stores of
    every converted test on the worker."""
    _new_app(monkeypatch, tmp_path / "app")
    tree = tmp_path / "input"
    shutil.copytree(_store_snapshot.store_input(*STORES), tree)
    _store_snapshot.check_store_input(tree, STORES)
    if damage == "wal":
        (tree / "cache.db-wal").write_bytes(b"frames")
    elif damage == "error":
        (tree / "logs" / "migration-errors.log").write_text("failed")
    else:
        name, statement = {
            "ledger": ("cache.db", "DELETE FROM schema_migrations WHERE rowid=1"),
            "head": ("conversations.db", "PRAGMA user_version=1")}[damage]
        conn = sqlite3.connect(tree / name)
        conn.execute(statement)
        conn.commit()
        conn.close()
    with pytest.raises(AssertionError, match=message):
        _store_snapshot.check_store_input(tree, STORES)


def test_a_failed_input_build_raises(monkeypatch, tmp_path):
    """Accuracy (#1248): when the product cannot create its stores in a clean
    process, the test must fail there. Creating them natively instead would
    hide the failure from every converted helper."""
    app = _new_app(monkeypatch, tmp_path)
    monkeypatch.setattr(_store_snapshot, "_INPUTS", {})
    monkeypatch.setattr(_store_snapshot, "_BUILD", "raise SystemExit('no stores')")
    with pytest.raises(RuntimeError, match="no stores"):
        _create(monkeypatch, *STORES)
    assert os.listdir(app) == []


def test_filling_a_store_directory_refuses_existing_files(tmp_path):
    """Stored-data safety (#1248): filling a directory that already holds a
    store would replace or mix it with the input's files. The directory's own
    mode is the caller's, because a query session refuses one that is not
    private."""
    source, destination = tmp_path / "source", tmp_path / "destination"
    (source / "logs").mkdir(parents=True)
    source.chmod(0o755)
    (source / "stats.db").write_bytes(b"input")
    destination.mkdir()
    destination.chmod(0o700)
    (destination / "cache.db").write_bytes(b"history")
    with pytest.raises(FileExistsError):
        _store_snapshot.fill_store_tree(source, destination)
    assert os.listdir(destination) == ["cache.db"]
    assert (destination / "cache.db").read_bytes() == b"history"
    (destination / "cache.db").unlink()
    _store_snapshot.fill_store_tree(source, destination)
    assert sorted(os.listdir(destination)) == ["logs", "stats.db"]
    assert (destination / "stats.db").read_bytes() == b"input"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o700
