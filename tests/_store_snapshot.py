"""Copies of a test's store directory that cost no data writes (#1248).

A test that snapshots a data directory at a branch point and restores it before
each sibling multiplies the store's bytes by the number of branches: one F17
family case copied about 101 MB. On APFS a clone shares the source's blocks
until either side is written, so :func:`copy_store_tree` clones every file and
the copy costs metadata only. Where a clone is impossible (another filesystem,
another volume, another platform) it makes a real, independent copy; both come
from ``bin/_lib_clone_copy.py`` (#940), whose errors other than "cannot clone"
propagate.

Either way the copy is a set of NEW files: a new inode with a link count of
one, the source's mode, and a modification time of now. The last point is
deliberate. Several in-process memos key on a file's identity, and a restored
store must never look like the one it replaces.

:func:`create_empty_stores` applies the same copy to a setup helper that opens
and closes empty stores in a new data directory. Creating a store writes five
to ten times its size, so the helper gets copies of one checked input instead.
"""
from __future__ import annotations

import errno
import importlib
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid

import _lib_test_isolation as _iso
import _shared_corpus


def clone_copy():
    """The process's one instance of ``bin/_lib_clone_copy.py``."""
    return _shared_corpus._load_clone_copy()


def copy_store_tree(source, destination, *, counts=None):
    """Copy the directory ``source`` to the new path ``destination``.

    A symlink is copied as the file it names, like ``shutil.copytree``'s
    default. No connection may be writing to a store in ``source``: the files
    are copied one by one, so a database and its sidecars are consistent only
    while they are at rest. ``counts`` is incremented per file under ``clone``
    or ``copy``.
    """
    return shutil.copytree(source, destination, copy_function=_fresh_copy(counts))


def _fresh_copy(counts):
    copier = clone_copy().copy2

    def fresh(src, dst):
        copier(src, dst, counts=counts)
        os.utime(dst)
        return dst

    return fresh


def fill_store_tree(source, destination, *, counts=None):
    """Copy the entries of ``source`` into the existing, empty directory
    ``destination``, file by file as :func:`copy_store_tree` does.

    A destination that holds anything raises `FileExistsError` before a file is
    copied. Its own mode stays the caller's.
    """
    if os.listdir(destination):
        raise FileExistsError(
            errno.EEXIST, "the store directory is not empty", str(destination))
    fresh = _fresh_copy(counts)
    for entry in os.scandir(source):
        target = os.path.join(destination, entry.name)
        if entry.is_dir():
            shutil.copytree(entry.path, target, copy_function=fresh)
        else:
            fresh(entry.path, target)


# -- empty stores for setup helpers -----------------------------------------

#: Each store's file, and the module and name of the opener that creates it.
_STORES = {
    "stats": ("stats.db", "_cctally_core", "open_db"),
    "cache": ("cache.db", "_cctally_cache", "open_cache_db"),
    "conversations": ("conversations.db", "_cctally_cache", "open_conversations_db"),
}

# Taken when conftest imports this module, before any test can replace them.
_POPEN = subprocess.Popen
_PYTHON = sys.executable
_PATH = os.environ.get("PATH", os.defpath)
_BUILD_LIMIT_S = 60
_BUILD = """\
import json, sys
sys.path[:0] = sys.argv[1:3]
import _store_snapshot
print(json.dumps(_store_snapshot._build_input(sys.argv[3:])))
"""

_INPUT_PARENT = None   # the session's directory for inputs; None: create natively
_INPUTS = {}           # ordered store names -> their checked input tree
_DECLARED = {}         # store -> [head, migration names], from the building child


def set_input_parent(path) -> None:
    """Keep this session's inputs under ``path``, or with None create every
    store natively."""
    global _INPUT_PARENT
    _INPUT_PARENT = None if path is None else pathlib.Path(path)
    _INPUTS.clear()


def _declared(stores) -> dict:
    """What the loaded product declares for each store: the ``user_version`` of
    a current one, and the migrations its opener would run."""
    core = importlib.import_module("_cctally_core")
    out = {}
    for store in stores:
        if store == "stats":
            head, registry = core.STATS_INDEX_EPOCH, core._cctally()._STATS_MIGRATIONS
        else:
            registry = getattr(importlib.import_module("_cctally_cache"),
                               "_%s_MIGRATIONS" % store.upper())
            head = len(registry)
        out[store] = [head, [migration.name for migration in registry]]
    return out


def _open_and_close(stores) -> None:
    for store in stores:
        _file, module, opener = _STORES[store]
        getattr(importlib.import_module(module), opener)().close()


def _build_input(stores) -> dict:
    """The child's whole work: create ``stores`` in its own data directory."""
    import _script_loader
    _script_loader.load_script_module()
    with importlib.import_module("_cctally_core").establish_authority("process"):
        _open_and_close(stores)
    return _declared(stores)


def store_input(*stores):
    """The checked input tree of these stores in this order, built on first use
    by a child that inherits nothing a test may have changed."""
    if stores not in _INPUTS:
        base = pathlib.Path(tempfile.mkdtemp(prefix="-".join(stores) + "-", dir=_INPUT_PARENT))
        tree, home, scratch = (base / name for name in ("tree", "home", "tmp"))
        for directory in (tree, home, scratch):
            directory.mkdir(mode=0o700)
        env = {"PATH": _PATH, "HOME": str(home), "TMPDIR": str(scratch), "TZ": "Etc/UTC",
               "CCTALLY_DATA_DIR": str(tree), "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
               "CCTALLY_DISABLE_TELEMETRY": "1"}
        tests = pathlib.Path(__file__).resolve().parent
        child = _POPEN([_PYTHON, "-B", "-c", _BUILD, str(tests), str(tests.parent / "bin"),
                        *stores], env=env, cwd=str(base), text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = child.communicate(timeout=_BUILD_LIMIT_S)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise
        if child.returncode != 0:
            raise RuntimeError("building the store input %s failed (exit %d):\n%s" % (
                "-".join(stores), child.returncode, err))
        _DECLARED.update(json.loads(out.splitlines()[-1]))
        check_store_input(tree, stores)
        _INPUTS[stores] = tree
    return _INPUTS[stores]


def check_store_input(tree, stores) -> None:
    """Raise `AssertionError` unless ``tree`` holds ``stores`` closed, intact,
    at their declared head and with every declared migration in the ledger."""
    tree = pathlib.Path(tree)

    def require(holds, what):
        if not holds:
            raise AssertionError("store input %s: %s" % (tree, what))

    require(not (tree / "logs" / "migration-errors.log").exists(), "a migration failed")
    for store in stores:
        name = _STORES[store][0]
        head, migrations = _DECLARED[store]
        for sidecar in (tree / (name + "-wal"), tree / (name + "-journal")):
            require(not sidecar.exists() or sidecar.stat().st_size == 0,
                    "%s is not empty" % sidecar.name)
        # Immutable, so the check leaves the sidecars as the product left them.
        conn = sqlite3.connect("%s?mode=ro&immutable=1" % (tree / name).as_uri(), uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            require(version == head, "%s: head %s, not %s" % (name, version, head))
            ledger = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
            missing = [migration for migration in migrations if migration not in ledger]
            require(not missing, "%s: migration ledger lacks %s" % (name, missing))
            verdict = conn.execute("PRAGMA quick_check").fetchall()
            require(verdict == [("ok",)], "%s: quick_check says %s" % (name, verdict))
        finally:
            conn.close()


def _reusable_input(app_dir, stores):
    """The input to copy into ``app_dir``, or None when these stores must be
    created there: something in the directory, or a migration registry of the
    test's own, would give creation another result."""
    if (_INPUT_PARENT is None or os.environ.get("CCTALLY_TEST_NATIVE_STORES") == "1"
            or not app_dir.is_dir() or os.listdir(app_dir)
            or not _iso._under_scratch(os.path.realpath(app_dir))):
        return None
    tree = store_input(*stores)
    if _declared(stores) != {store: _DECLARED[store] for store in stores}:
        return None
    return tree


def create_empty_stores(*stores, counts=None) -> None:
    """Open and close each of ``stores`` (``stats``, ``cache``,
    ``conversations``), in this order, in the product's current data directory.

    For a setup helper that does exactly that in a new directory, under the
    authority it already holds. Where the directory is empty the files come from
    :func:`store_input`, and the product's openers then open and close them;
    anywhere else, and under ``CCTALLY_TEST_NATIVE_STORES=1``, the openers
    create them. ``counts`` is incremented per file under ``clone`` or
    ``copy``, or per store under ``native``.

    The files equal native ones; the process does not. Only creation prints
    ``[cache] migrated codex cache``, imports the cache writer lock and warms
    the FTS5, build-key and reset-backfill memos, and lock files carry the
    umask of the input's build. A helper whose tests depend on any of that
    creates its stores itself.
    """
    core = importlib.import_module("_cctally_core")
    app_dir = pathlib.Path(core.APP_DIR)
    tree = _reusable_input(app_dir, stores)
    if tree is None:
        if counts is not None:
            counts["native"] = counts.get("native", 0) + len(stores)
    else:
        fill_store_tree(tree, app_dir, counts=counts)
        for store in stores:
            _renew(app_dir / _STORES[store][0], core.now_utc_iso())
    _open_and_close(stores)


def _renew(path, now) -> None:
    """Give a copied store what creation gives each store of its own: the time
    its migrations were applied, and its incarnation id."""
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute("UPDATE schema_migrations SET applied_at_utc=?", (now,))
            if path.name == "conversations.db":
                conn.execute("UPDATE cache_meta SET value=? WHERE "
                             "key='conversations_incarnation_id'", (uuid.uuid4().hex,))
    finally:
        conn.close()
