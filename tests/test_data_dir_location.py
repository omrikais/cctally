"""Where cctally keeps its data, and who may use that folder (#1001).

Each test names the failure a user would meet. The folders and links are real,
in a temporary home. Only the ``errno`` table replaces ``flock``.
"""
from __future__ import annotations

import contextlib
import errno
import importlib.util
import json
import os
import pathlib
import pickle
import shutil
import subprocess
import sys
import threading

import pytest

import _lib_data_dir as D
from conftest import load_script, redirect_paths


@pytest.fixture(autouse=True)
def _no_gate():
    D.release_gate()
    yield
    D.release_gate()


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    (folder / ".local" / "share").mkdir(parents=True)
    return folder


def _default(home) -> pathlib.Path:
    return home / ".local" / "share" / "cctally"


def _folder(path, folder_id=None, role="active") -> pathlib.Path:
    path.mkdir(parents=True)
    (path / "row").write_text(folder_id or "plain")
    if folder_id:
        D.write_marker(path, {"folderId": folder_id, "role": role})
    return path


def _entry(path, folder_id):
    return {"path": str(path), "folderId": folder_id}


def _active(path, folder_id):
    return {**_entry(path, folder_id), "since": "2026-12-29T00:00:00Z"}


def _record(home, *, active=None, move=None, retained=()):
    D.write_record(home, {"active": active, "move": move, "retained": list(retained)})


def _move(kind, source, target, *, staging=None, original=None, link_text=None):
    return {"id": "m1", "kind": kind, "from": source, "to": target,
            "stagingPath": staging and str(staging),
            "originalPath": original and str(original),
            "linkText": link_text and str(link_text),
            "startedAt": "2026-12-29T00:00:00Z"}


def _exchange(a, b):
    spare = pathlib.Path(str(a) + ".spare")
    os.rename(a, spare)
    os.rename(b, a)
    os.rename(spare, b)


def _view(home, **kwargs):
    where = D.classify(home, **kwargs)
    return where.state, where.phase, where.folder and os.path.basename(where.folder)


# ── the classifier table (spec §4.2) ───────────────────────────────────────

def _table(home, disk, row):
    default = _default(home)
    x = disk / "x"
    if row == "absent":
        return "default"
    if row == "real":
        _folder(default)
        return "default"
    if row == "real, retained copies only":
        _folder(default, "id-now")
        _record(home, retained=[{**_entry(disk / "old", "id-old"), "sealed": True}])
        return "default"
    if row == "split":
        _folder(default)
        _record(home, active=_active(_folder(x, "id-x"), "id-x"))
        return "split"
    if row == "hand-made link":
        default.symlink_to(_folder(x))
        return "link"
    if row == "recorded":
        default.symlink_to(_folder(x, "id-x"))
        _record(home, active=_active(x, "id-x"))
        return "recorded"
    if row == "recorded, volume renamed":
        default.symlink_to(_folder(x, "id-x"))
        _record(home, active=_active(disk / "former-name", "id-x"))
        return "recorded"
    if row == "another folder at the path":
        default.symlink_to(_folder(x, "id-other"))
        _record(home, active=_active(x, "id-x"))
        return "mismatch"
    if row == "folder without a marker":
        default.symlink_to(_folder(x))
        _record(home, active=_active(x, "id-x"))
        return "mismatch"
    if row == "recorded, disk gone":
        default.symlink_to(x)
        _record(home, active=_active(x, "id-x"))
        return "missing"
    if row == "hand-made link, disk gone":
        default.symlink_to(x)
        return "missing"
    if row == "denied":
        default.symlink_to(_folder(x, "id-x"))
        _record(home, active=_active(x, "id-x"))
        x.chmod(0)
        return "denied"
    if row == "lost link":
        _record(home, active=_active(_folder(x, "id-x"), "id-x"))
        return "lost-link"
    if row in ("record is garbage", "record from a newer version", "record lacks a path"):
        _folder(default)
        text = {"record is garbage": "{",
                "record from a newer version": json.dumps(
                    {"schemaVersion": 99, "active": None, "move": None, "retained": []}),
                "record lacks a path": json.dumps(
                    {"schemaVersion": 1, "active": {"folderId": "a"}, "move": None,
                     "retained": []})}[row]
        D.record_path(home).write_text(text)
        return "record-invalid"
    if row == "linked to a retained copy":
        default.symlink_to(_folder(x, "id-old", role="retained"))
        return "mismatch"
    if row == "linked to a copy that is not sealed yet":
        # The marker still says active: only the record knows it was replaced.
        default.symlink_to(_folder(x, "id-old"))
        _record(home, retained=[{**_entry(x, "id-old"), "sealed": False}])
        return "mismatch"
    if row == "linked to an unfinished copy":
        default.symlink_to(_folder(x, "id-new", role="incoming"))
        return "mismatch"
    raise AssertionError(row)


@pytest.mark.parametrize("row", [
    "absent", "real", "real, retained copies only", "split", "hand-made link",
    "recorded", "recorded, volume renamed", "another folder at the path",
    "folder without a marker", "recorded, disk gone", "hand-made link, disk gone",
    "denied", "lost link", "record is garbage", "record from a newer version",
    "record lacks a path", "linked to a retained copy",
    "linked to a copy that is not sealed yet", "linked to an unfinished copy",
])
def test_the_default_path_decides_and_the_record_only_refuses(home, tmp_path, row):
    """A valid installation is locked out, or a wrong folder becomes active."""
    disk = tmp_path / "disk"
    disk.mkdir()
    expected = _table(home, disk, row)
    try:
        where = D.classify(home)
        assert where.state == expected
        usable = expected in ("default", "link", "recorded")
        assert (where.problem is None) == usable
        assert (where.folder is not None) == usable
        if usable:
            assert where.folder == os.path.realpath(_default(home))
        else:
            text = D.refusal_text(where)
            assert where.next_step and where.next_step in text
            # The user has to learn which folder or which file to look at.
            assert any(str(path) in text for path in (
                _default(home), D.record_path(home), disk / "x"))
    finally:
        if (disk / "x").is_dir():
            (disk / "x").chmod(0o700)


def test_refusals_carry_the_commands_a_user_needs(home, tmp_path):
    """A refusal that does not say how to get the data back."""
    x = tmp_path / "my disk" / "x"
    _record(home, active=_active(x, "id-x"))
    _folder(x, "id-x")
    lost = D.refusal_text(D.classify(home))
    assert f"ln -s '{x}' {_default(home)}" in lost
    shutil.rmtree(x)
    _default(home).symlink_to(x)
    missing = D.refusal_text(D.classify(home))
    assert str(x) in missing and "cctally setup --data-dir" in missing
    assert str(D.record_path(home)) in missing


# ── every point of every switch (spec §4.8) ────────────────────────────────

def _switch(home, disk, case):
    """Yield ``(point, state, phase, folder name)`` along one move."""
    default = _default(home)
    a, x = disk / "a", disk / "x"
    kind = "copy" if case.endswith("copy") else "rename"
    new_id = "id-new" if kind == "copy" else "id-old"
    if case.startswith("default"):
        source, start, active = _folder(default, "id-old"), "default", None
    else:
        source, start = _folder(a, "id-old"), "recorded"
        default.symlink_to(a)
        active = _active(a, "id-old")
    to_default = "to default" in case
    target = default if to_default else x
    staging = pathlib.Path(f"{target}.incoming-m1")
    original = default.with_name("cctally.original-20261229T000000Z")
    move = _move(kind, _entry(source, "id-old"), _entry(target, new_id),
                 staging=staging if kind == "copy" else None,
                 original=original if case == "default to x, copy" else None,
                 link_text=None if case.startswith("default") else a)
    _record(home, active=active, move=move)
    before = (start, "uncommitted", source.name)
    yield ("recorded", *before)
    if kind == "copy":
        _folder(staging, "id-new", role="incoming")
        yield ("staged", *before)
        if not to_default:
            os.rename(staging, x)
            yield ("renamed", *before)
    if case == "default to x, copy":
        original.symlink_to(x)
        yield ("prepared", *before)
        _exchange(original, default)
    elif case == "a to x, copy":
        spare = default.with_name("cctally.link")
        spare.symlink_to(x)
        yield ("prepared", *before)
        os.replace(spare, default)
    elif case == "a to default, copy":
        _exchange(staging, default)
    elif case == "default to x, rename":
        x.symlink_to(x)
        yield ("prepared", *before)
        _exchange(x, default)
    elif case == "a to x, rename":
        x.symlink_to(x)
        yield ("prepared", *before)
        _exchange(x, a)
    elif case == "a to default, rename":
        _exchange(default, a)
    end = "default" if to_default else "recorded"
    after = (end, "committed", target.name)
    yield ("switched", *after)
    if case == "a to default, copy":
        staging.unlink()
        yield ("tidied", *after)
    elif case == "a to x, rename":
        spare = default.with_name("cctally.link")
        spare.symlink_to(x)
        os.replace(spare, default)
        yield ("relinked", *after)
        a.unlink()
        yield ("tidied", *after)
    elif case == "a to default, rename":
        a.unlink()
        yield ("tidied", *after)
    D.write_marker(target, {"folderId": new_id, "role": "active"})
    yield ("marked", *after)
    retained = [{**_entry(original if case == "default to x, copy" else source, "id-old"),
                 "sealed": False}] if kind == "copy" else []
    _record(home, active=None if to_default else _active(x, new_id), retained=retained)
    yield ("finished", end, None, target.name)


CASES = ["default to x, copy", "a to x, copy", "a to default, copy",
         "default to x, rename", "a to x, rename", "a to default, rename"]


@pytest.mark.parametrize("case", CASES)
def test_a_move_killed_at_any_point_leaves_one_active_folder(home, tmp_path, case):
    """A killed move locks the user out, or lets both folders be written."""
    disk = tmp_path / "disk"
    disk.mkdir()
    for point, state, phase, folder in _switch(home, disk, case):
        assert _view(home) == (state, phase, folder), point
        where = D.classify(home)
        old = {entry["folderId"] for entry in where.inactive}
        replaced = case.endswith("copy") and phase != "uncommitted"
        assert ("id-old" in old) == replaced, point
        if replaced:
            # The old folder is refused from every other direction too.
            for path in (disk / "a", _default(home).with_name(
                    "cctally.original-20261229T000000Z")):
                if path.is_dir():
                    seen = D.classify(home, override=str(path))
                    assert seen.state == "mismatch" and seen.problem, point


@pytest.mark.parametrize("case", [c for c in CASES if "to default" not in c])
def test_a_target_disk_that_leaves_after_the_switch_does_not_revive_the_old_folder(
        home, tmp_path, case):
    """After the switch the disk is unplugged and cctally writes to the old copy."""
    disk = tmp_path / "disk"
    disk.mkdir()
    for point, *_rest in _switch(home, disk, case):
        if point == "switched":
            break
    os.rename(disk / "x", tmp_path / "unplugged")
    where = D.classify(home)
    assert (where.state, where.phase, where.folder) == ("missing", "undetermined", None)
    if case.endswith("copy"):
        assert [e["folderId"] for e in where.inactive] == ["id-old"]
    # Another disk now offers a folder at the same path.
    _folder(disk / "x", "id-stranger")
    where = D.classify(home)
    assert (where.state, where.phase) == ("mismatch", "undetermined")
    shutil.rmtree(disk / "x")
    os.rename(tmp_path / "unplugged", disk / "x")
    assert D.classify(home).phase == "committed"


def test_an_unfinished_move_never_yields_a_usable_state_when_nothing_matches(home, tmp_path):
    """A real folder appears at the default path in the middle of a move."""
    disk = tmp_path / "disk"
    _record(home, move=_move("copy", _entry(_default(home), "id-old"),
                             _entry(disk / "x", "id-new")))
    assert _view(home) == ("missing", "undetermined", None)
    _folder(_default(home))
    assert _view(home) == ("mismatch", "undetermined", None)


def test_leftover_copies_are_named_until_the_user_removes_them(home, tmp_path):
    """Gigabytes of an abandoned copy stay on the disk and nothing names them."""
    disk = tmp_path / "disk"
    active = _folder(disk / "x", "id-x")
    _default(home).symlink_to(active)
    _record(home, active=_active(active, "id-x"))
    left = _folder(disk / "y.incoming-m1", "id-y", role="incoming")
    beside = _folder(_default(home).with_name("cctally.incoming-m2"), "id-z", role="incoming")
    (disk / "other.incoming-notes").mkdir()
    _record(home, active=_active(active, "id-x"),
            retained=[{**_entry(disk / "old", "id-old"), "sealed": True}])
    assert set(D.classify(home).leftovers) == {str(left), str(beside)}


# ── overrides ──────────────────────────────────────────────────────────────

def test_an_override_of_the_recorded_folder_is_the_default_path(home, tmp_path):
    """The disk is unplugged and a hook's CCTALLY_DATA_DIR recreates the folder
    as a new empty installation at the mount point."""
    disk = tmp_path / "disk"
    x = _folder(disk / "x", "id-x")
    alias = tmp_path / "alias"
    alias.symlink_to(disk)
    default = _default(home)
    default.symlink_to(x)
    _record(home, active=_active(x, "id-x"))
    spellings = [str(x), f"{disk}/./x/", str(alias / "x"), str(default)]
    for raw in spellings:
        assert D.normalize_override(home, raw) == str(default), raw
    assert D.normalize_override(home, str(tmp_path / "elsewhere")) == str(tmp_path / "elsewhere")
    shutil.rmtree(x)
    for raw in spellings:
        assert D.normalize_override(home, raw) == str(default), raw
        assert D.classify(home, override=raw).state == "missing", raw
        assert D.admit(home, D.normalize_override(home, raw), override=raw).status == "unusable"
    assert not x.exists()
    # The same holds for a link the user made without any record.
    D.write_record(home, None)
    assert not D.record_path(home).exists()
    assert D.normalize_override(home, str(x)) == str(default)


def test_any_other_override_works_as_before(home, tmp_path):
    """CCTALLY_DATA_DIR for a second installation stops working."""
    other = tmp_path / "other"
    where = D.classify(home, override=str(other))
    assert (where.state, where.source, where.folder) == (
        "default", "environment", os.path.realpath(other))
    assert D.classify(home, development=True).source == "development"
    assert D.classify(home, override=str(other), preview=True).source == "preview"
    # A split default installation does not disturb it.
    _folder(_default(home))
    _record(home, active=_active(tmp_path / "x", "id-x"))
    assert D.classify(home, override=str(other)).problem is None


@pytest.mark.parametrize("role", ["retained", "incoming"])
def test_an_override_cannot_reach_an_inactive_folder(home, tmp_path, role):
    """New readings are written into the copy the user is about to delete."""
    old = _folder(tmp_path / "old", "id-old", role=role)
    where = D.classify(home, override=str(old))
    assert where.state == "mismatch" and where.folder is None
    assert D.admit(home, str(old), override=str(old)).status == "unusable"
    assert sorted(p.name for p in old.iterdir()) == [D.MARKER_NAME, "row"]


# ── the gate (spec §4.3) ───────────────────────────────────────────────────

def _busy(path) -> bool:
    """Whether a mover could not take ``path`` right now."""
    fd = D.lock_exclusive(path, 0)
    if fd is None:
        return True
    os.close(fd)
    return False



def test_running_processes_share_the_folder_and_hold_off_a_mover(home):
    """A move starts while a hook is still writing."""
    folder = _folder(_default(home))
    assert D.admit(home, folder).status == "admitted"
    assert _busy(folder) and not _busy(home)
    with D.hold_shared(folder):
        assert _busy(folder)
    assert _busy(folder)
    D.release_gate()
    assert not _busy(folder)


@pytest.mark.parametrize("held", ["home", "folder"])
def test_nothing_is_admitted_while_a_move_holds_a_lock(home, held):
    """A hook starts writing in the middle of a move."""
    folder = _folder(_default(home))
    fd = D.lock_exclusive(home if held == "home" else folder, 0)
    try:
        admission = D.admit(home, folder)
        assert admission.status == "moving"
        assert not D.still_admitted()
        with pytest.raises(D.DataDirLost):
            D.require_admitted()
        if held == "folder":
            with pytest.raises(D.Moving):
                with D.hold_shared(folder):
                    pass
    finally:
        os.close(fd)
    assert D.admit(home, folder).status == "admitted"


def test_a_forked_child_keeps_the_folder_after_its_parent_left(home):
    """hook-tick's detached child writes on while a move thinks nobody is there."""
    folder = _folder(_default(home))
    assert D.admit(home, folder).status == "admitted"
    down_r, down_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(down_w)
        os.read(down_r, 1)
        os._exit(0 if D.still_admitted() else 9)
    os.close(down_r)
    D.release_gate()
    try:
        assert _busy(folder)
    finally:
        os.close(down_w)
        _pid, status = os.waitpid(pid, 0)
    assert status == 0
    assert not _busy(folder)


def test_a_first_run_holds_off_setup_until_its_folder_is_locked(home):
    """Setup links another folder while the first run is creating this one."""
    folder = _default(home)
    assert D.admit(home, folder).status == "bootstrap"
    assert _busy(home)
    assert D.still_admitted() and _busy(home)
    folder.mkdir()
    D.require_admitted()
    assert _busy(folder) and not _busy(home)


def test_a_legacy_folder_is_migrated_under_the_home_lock(home):
    """The former data folder is ignored, or migrated while setup runs."""
    legacy = _folder(home / ".local" / "share" / "ccusage-subscription")
    seen = []

    def migrate():
        seen.append(_busy(home))
        os.rename(legacy, _default(home))

    assert D.admit(home, _default(home), migrate=migrate).status == "admitted"
    assert seen == [True]
    # A refused process leaves it alone.
    os.rename(_default(home), legacy)
    _record(home, active=_active(home / "gone", "id-x"))
    assert D.admit(home, _default(home), migrate=migrate).status == "unusable"
    assert len(seen) == 1


def test_a_folder_that_was_replaced_is_no_longer_admitted(home, tmp_path):
    """A dashboard writes into another disk that appeared at the same path."""
    x = _folder(tmp_path / "disk" / "x")
    _default(home).symlink_to(x)
    assert D.admit(home, _default(home)).status == "admitted"
    assert D.still_admitted()
    os.rename(x, tmp_path / "gone")
    assert not D.still_admitted()
    _folder(x)
    assert not D.still_admitted()
    with pytest.raises(D.DataDirLost, match="cctally"):
        D.require_admitted()


def test_a_second_admission_lets_go_of_the_first_folder(home, tmp_path):
    """A folder stays locked by a process that no longer uses it."""
    first, second = _folder(_default(home)), _folder(tmp_path / "second")
    D.admit(home, first)
    held = D.held_fds()
    assert D.admit(home, second, override=str(second)).status == "admitted"
    assert not _busy(first) and _busy(second)
    assert len(held) == len(D.held_fds()) == 1
    assert not os.get_inheritable(D.held_fds()[0])


@pytest.mark.parametrize("broken", ["absent", "unreadable"])
def test_an_override_does_not_need_a_home_folder(tmp_path, broken):
    """A service with no usable home but a set CCTALLY_DATA_DIR stops working."""
    home, folder = tmp_path / "nobody", tmp_path / "data"
    if broken == "unreadable":
        home.mkdir()
        home.chmod(0)
    try:
        assert D.admit(home, folder, override=str(folder)).status == "bootstrap"
        folder.mkdir()
        assert D.still_admitted()
        assert _busy(folder)
    finally:
        if broken == "unreadable":
            home.chmod(0o700)


SUPPORT = ("ENOTSUP", "EOPNOTSUPP", "ENOSYS")


@pytest.mark.parametrize("name,later,status", [
    *((name, None, "admitted") for name in SUPPORT),
    ("EINVAL", "EINVAL", "admitted"),
    ("EBADF", "EBADF", "admitted"),
    ("EINVAL", "", "unusable"),
    ("EBADF", "ENOLCK", "unusable"),
    ("ENOLCK", None, "unusable"),
    ("EIO", None, "unusable"),
    ("EACCES", None, "unusable"),
])
def test_only_a_filesystem_without_folder_locks_runs_without_one(
        home, monkeypatch, name, later, status):
    """A network home is locked out for good, or a real lock failure is ignored
    and a move and a hook write together.

    ``later`` is what a fresh descriptor meets: an error name, or an empty
    string for success.
    """
    folder = _folder(_default(home))
    calls = []

    def flock(fd, op):
        calls.append(op)
        error = name if len(calls) == 1 or later is None else later
        if error:
            raise OSError(getattr(errno, error), error)

    monkeypatch.setattr(D.fcntl, "flock", flock)
    admission = D.admit(home, folder)
    assert admission.status == status
    if status == "unusable":
        assert admission.location.problem and D.held_fds() == ()
    else:
        assert D.still_admitted()
    calls.clear()
    if later != "":
        with pytest.raises(D.LockUnsupported):
            D.lock_exclusive(folder, 0)


# ── files ──────────────────────────────────────────────────────────────────

def test_the_record_is_private_and_replaced_whole(home):
    """A half-written record locks the user out."""
    _record(home, active=_active(home / "x", "id-x"))
    path = D.record_path(home)
    assert path.stat().st_mode & 0o777 == 0o600
    assert D.read_record(home)["active"]["folderId"] == "id-x"
    _record(home)
    assert D.read_record(home) == {"schemaVersion": 1, "active": None, "move": None,
                                   "retained": []}
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_an_installation_that_never_chose_a_folder_gets_no_file(home):
    """Every user finds new files they did not ask for."""
    folder = _folder(_default(home))
    D.classify(home)
    D.admit(home, folder)
    D.require_admitted()
    assert [p.name for p in _default(home).parent.iterdir()] == ["cctally"]
    assert [p.name for p in folder.iterdir()] == ["row"]


def test_init_paths_uses_the_default_spelling_of_the_recorded_folder(home, tmp_path, monkeypatch):
    """The status line's continuation gets a physical path in its environment and
    recreates the folder after the disk left."""
    import _cctally_core as core
    monkeypatch.setenv("HOME", str(home))
    x = tmp_path / "disk" / "x"
    _default(home).symlink_to(x)
    _record(home, active=_active(x, "id-x"))
    monkeypatch.setenv("CCTALLY_DATA_DIR", str(x))
    try:
        core._init_paths_from_env()
        assert core.APP_DIR == _default(home)
        assert core.DB_PATH == _default(home) / "stats.db"
    finally:
        monkeypatch.undo()
        core._init_paths_from_env()


# ── every process is admitted (spec §4.4) ──────────────────────────────────

BIN = pathlib.Path(__file__).resolve().parents[1] / "bin"
HOOK = b'{"hook_event_name": "Stop", "session_id": "s", "transcript_path": "", "cwd": "/"}'
PROMPT = json.dumps({
    "session_id": "s", "model": {"id": "claude-opus-4-7", "display_name": "Opus 4.7"},
    "workspace": {"current_dir": "/"}, "cost": {"total_cost_usd": 1.25},
    "rate_limits": {"five_hour": {"used_percentage": 36, "resets_at": 4102444800},
                    "seven_day": {"used_percentage": 35, "resets_at": 4102444800}},
}).encode()


def _environment(home, **extra) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CCTALLY_DATA_DIR", "CCTALLY_AS_OF", "CCTALLY_CHANNEL")}
    env.update(HOME=str(home), TZ="Etc/UTC", CCTALLY_DISABLE_DEV_AUTODETECT="1",
               CCTALLY_DISABLE_TELEMETRY="1", CCTALLY_DISABLE_UPDATE_CHECK="1", **extra)
    return env


def _cctally(home, *argv, stdin=b"", **extra):
    return subprocess.run(
        [sys.executable, str(BIN / "cctally"), *argv], input=stdin,
        capture_output=True, env=_environment(home, **extra), timeout=60)


def _tree(*roots) -> set:
    return {str(p) for root in roots for p in [root, *root.rglob("*")]}


#: argv, stdin, exit code, whether stdout and stderr carry anything.
REFUSED = {
    "--version": (["--version"], b"", 0, True, False),
    "--help": (["--help"], b"", 0, True, False),
    "setup --status": (["setup", "--status"], b"", 0, True, None),
    "setup --dry-run": (["setup", "--dry-run"], b"", 0, True, None),
    "setup": (["setup"], b"", 1, False, True),
    "doctor": (["doctor"], b"", 2, True, False),
    "hook-tick": (["hook-tick"], HOOK, 0, False, False),
    "codex hook": (["hook-tick", "--source", "codex", "--foreground"], HOOK, 0, False, False),
    "hook-tick --explain": (["hook-tick", "--explain"], b"", 3, False, True),
    "statusline": (["statusline"], PROMPT, 0, True, False),
    "claude statusline": (["claude", "statusline"], PROMPT, 0, True, False),
    "statusline, bad payload": (["statusline"], b"{", 1, False, True),
    "weekly": (["weekly"], b"", 3, False, True),
    "db status": (["db", "status", "--json"], b"", 3, False, True),
    "record-usage": (["record-usage", "--percent", "5", "--resets-at", "4102444800"],
                     b"", 3, False, True),
    "a worker": (["_update-check"], b"", 3, False, True),
    "agy worker": (["_antigravity-quota-worker", "--registration", "r"], b"", 3, False, True),
}


def _assert_result(done, rc, out, err, *names):
    assert done.returncode == rc, done
    for stream, wanted in ((done.stdout, out), (done.stderr, err)):
        if wanted is not None:
            assert bool(stream.strip()) is wanted, done
    for name in names:
        assert str(name) in done.stderr.decode(), done


@pytest.mark.parametrize("row", REFUSED)
def test_a_missing_disk_stops_a_command_and_leaves_hooks_quiet(home, tmp_path, row):
    """The disk is unplugged: Claude Code shows a hook error at every prompt, or
    cctally starts a second, empty history."""
    disk = tmp_path / "disk"
    disk.mkdir()
    _default(home).symlink_to(disk / "cctally")
    before = _tree(home, disk)
    argv, stdin, rc, out, err = REFUSED[row]
    done = _cctally(home, *argv, stdin=stdin)
    _assert_result(done, rc, out, err, *([disk / "cctally"] if rc == 3 else []))
    assert _tree(home, disk) == before
    if "statusline" in row and rc == 0:
        for part in (b"$1.25 session", b"36%", b"35%"):
            assert part in done.stdout
        for unknown in (b"today", b"block", b"/hr", b"$0.00"):
            assert unknown not in done.stdout


@pytest.mark.parametrize("row, rc", [
    ("--version", 0), ("setup --status", 3), ("setup", 1), ("doctor", 3), ("hook-tick", 0),
    ("statusline", 0), ("weekly", 3)])
def test_a_running_move_keeps_every_other_process_out(home, row, rc):
    """A command writes to the old folder while it is being copied."""
    folder = _folder(_default(home))
    before = _tree(home)
    fd = D.lock_exclusive(folder, 0)
    try:
        argv, stdin, *_ = REFUSED[row]
        done = _cctally(home, *argv, stdin=stdin)
    finally:
        os.close(fd)
    _assert_result(done, rc, rc == 0 and row != "hook-tick", rc != 0,
                   *([folder] if rc else []))
    assert _tree(home) == before


@pytest.mark.parametrize("row, rc", [("weekly", 3), ("hook-tick", 0), ("setup --status", 0)])
def test_a_folder_that_macos_closes_to_the_process_is_a_refusal(home, tmp_path, row, rc):
    """Without the Removable Volumes permission the user reads a traceback, or
    the status report that would explain it fails as well."""
    folder = _folder(tmp_path / "disk" / "x")
    _default(home).symlink_to(folder)
    folder.chmod(0)
    try:
        argv, stdin, *_ = REFUSED[row]
        done = _cctally(home, *argv, stdin=stdin)
        _assert_result(done, rc, row == "setup --status", rc != 0, *([folder] if rc else []))
    finally:
        folder.chmod(0o700)
    assert _tree(folder) == {str(folder), str(folder / "row")}


@pytest.mark.parametrize("row, rc", [("data-dir", 3), ("doctor", 2), ("setup --status", 0)])
def test_a_folder_that_cannot_be_locked_is_reported(home, row, rc):
    """Every command refuses, and the reports that should explain it say that
    all is well."""
    _folder(_default(home))
    home.chmod(0o300)
    try:
        done = _cctally(home, *row.split())
    finally:
        home.chmod(0o700)
    assert done.returncode == rc and b"Traceback" not in done.stderr, done
    assert b"denied" in done.stdout or f"{home} cannot be locked".encode() in done.stdout


@pytest.mark.parametrize("shape, source, state", [
    ("ordinary", "default", "default"), ("linked", "link", "link"),
    ("recorded", "recorded", "recorded"), ("override", "environment", "default"),
    ("gone", "recorded", "missing")])
def test_every_report_names_the_same_folder(
        monkeypatch, tmp_path, capsys, shape, source, state):
    """Two commands disagree on where the data is, and the user backs up or
    removes the wrong folder."""
    import _cctally_core as core
    ns = load_script()
    home = tmp_path / "home"
    _default(home).parent.mkdir(parents=True)
    x = tmp_path / "disk" / "x"
    folder = x
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CCTALLY_DATA_DIR", raising=False)
    if shape == "ordinary":
        folder = _folder(_default(home))
    elif shape == "override":
        monkeypatch.setenv("CCTALLY_DATA_DIR", str(_folder(x)))
    else:
        _folder(x, "a" if shape != "linked" else None)
        _default(home).symlink_to(x)
        if shape != "linked":
            _record(home, active=_active(x, "a"))
        if shape == "gone":
            shutil.rmtree(x)
            folder = _default(home)
    core._init_paths_from_env()
    before = _tree(tmp_path)

    def run(*argv):
        rc = ns["main"](list(argv))
        return rc, capsys.readouterr().out

    _rc, version = run("--version")
    _rc, status = run("setup", "--status")
    _rc, status_json = run("setup", "--status", "--json")
    rc, doctor = run("doctor", "--json")
    label = source if state in ("default", source) else f"{source}, {state}"
    assert version.splitlines()[1] == f"data folder: {folder} ({label})"
    assert f"{folder}/" in status and f"({label})" in status
    data = json.loads(status_json)["data"]
    assert (data["path"], data["source"], data["state"]) == (str(folder), source, state)
    checks = {c["id"]: c for cat in json.loads(doctor)["categories"] for c in cat["checks"]}
    check = checks["install.data_dir"]
    assert (check["details"]["source"], check["details"]["state"]) == (source, state)
    if shape == "gone":
        assert (rc, check["severity"], check["details"]["folder"]) == (2, "fail", None)
        assert _tree(tmp_path) == before
    else:
        assert check["details"]["folder"] == str(folder)


def test_doctor_opens_nothing_in_a_replaced_folder(home, tmp_path):
    """Doctor changes the copy that a move kept, by opening its databases."""
    import sqlite3
    kept = _folder(tmp_path / "disk" / "kept", "k", role="retained")
    with contextlib.closing(sqlite3.connect(kept / "stats.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (a)")
    before = _tree(kept)
    done = _cctally(home, "doctor", CCTALLY_DATA_DIR=str(kept))
    assert done.returncode == 2, done
    assert _tree(kept) == before
    assert str(kept) in (done.stdout + done.stderr).decode()


def test_removing_the_antigravity_status_line_works_under_an_override(home, tmp_path):
    """The user cannot take cctally out of agy, because the command was refused
    as a location change."""
    done = _cctally(home, "setup", "--antigravity", "--uninstall",
                    CCTALLY_DATA_DIR=str(tmp_path / "other"))
    assert done.returncode == 0, done


@pytest.mark.parametrize("argv, kind", [
    ("", "bare"), ("--version", "bare"), ("weekly --help", "bare"),
    ("repair-symlinks", "bare"), ("-v weekly", "bare"), ("update --version 1.2.3", "ordinary"),
    ("transcript search -- --help", "ordinary"),
    ("data-dir", "inspect"), ("data-dir move /x", "inspect"), ("doctor --json", "inspect"),
    ("setup --status", "inspect"), ("setup --dry", "inspect"),
    ("setup --antigravity --status", "inspect"),
    ("data-dir move /x --yes", "relocate"), ("setup --data-dir /x", "relocate"),
    ("setup --data-dir=/x", "relocate"), ("setup --uninstall --purge", "relocate"),
    ("setup --antigravity --uninstall", "ordinary"),
    ("setup --antigravity-hooks --uninstall", "ordinary"), ("setup", "ordinary"),
    ("hook-tick", "hook"), ("hook-tick --explain", "ordinary"),
    ("statusline --config x", "statusline"), ("claude statusline", "statusline"),
    ("_statusline-continue", "ordinary"), ("weekly", "ordinary")])
def test_command_classes(argv, kind):
    """A command is refused where it is needed to repair the location, or runs
    where it could write to the wrong folder."""
    assert load_script()["_data_dir_command_class"](argv.split()) == kind


# ── a folder that changes under a running process (spec §4.4) ──────────────

@pytest.fixture
def swapped(monkeypatch, tmp_path):
    """A process admitted to one folder, whose path now leads to another."""
    home = tmp_path
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    default = _default(home)
    if default.exists():
        shutil.rmtree(default)
    default.parent.mkdir(parents=True, exist_ok=True)
    default.symlink_to(_folder(tmp_path / "disk" / "x"))
    assert D.admit(home, default).status == "admitted"
    default.unlink()
    other = tmp_path / "disk" / "other"
    other.mkdir()
    default.symlink_to(other)
    yield ns, other
    assert list(other.iterdir()) == []


@pytest.mark.parametrize("writer", [
    "ensure_dirs", "config", "store lock", "update state", "update suppress",
    "update log", "update lock", "install result", "cache", "conversations",
    "cache worker"])
def test_no_writer_reaches_a_folder_that_took_the_place(swapped, writer):
    """Another disk mounts at the same path and half of the history goes there."""
    import _cctally_core as core
    import _lib_cache_writer_lock as locks
    ns, _other = swapped
    update = sys.modules["_cctally_update"]
    call = {
        "ensure_dirs": core.ensure_dirs,
        "config": lambda: ns["save_config"]({}),
        "store lock": lambda: locks.acquire_ordered_flocks(
            [(core.APP_DIR / "cache.db.lock", 2)], timeout=0),
        "update state": lambda: update._save_update_state({}),
        "update suppress": lambda: update._save_update_suppress({}),
        "update log": lambda: update._open_update_log(),
        "update lock": lambda: update._acquire_update_lock(),
        "install result": lambda: update._write_install_success_record("1.2.3"),
        "cache": lambda: ns["open_cache_db"](),
        "conversations": lambda: ns["open_conversations_db"](),
        "cache worker": lambda: sys.modules["_cctally_cache"]._create_app_dir(),
    }[writer]
    with pytest.raises(D.DataDirLost):
        call()


def test_the_tui_stops_at_its_next_refresh(swapped):
    """The TUI goes on writing to whatever folder now has the path."""
    ns, _other = swapped
    thread = ns["_TuiSyncThread"](ns["_SnapshotRef"](ns["_empty_dashboard_snapshot"]()), 1.0, skip_sync=True)
    with pytest.raises(D.DataDirLost):
        thread._rebuild_once()
    thread._run()                    # Ends instead of trying again for ever.
    assert thread.data_dir_lost


@pytest.mark.parametrize("command, rc", [("weekly", 3), ("hook-tick", 0)])
def test_a_folder_lost_while_a_command_runs_has_its_own_exit_code(
        monkeypatch, tmp_path, capfd, command, rc):
    """The user reads "Error" and exit 1, or a hook fails."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    def lost(_args):
        raise D.DataDirLost("the folder is gone")

    monkeypatch.setitem(ns, "cmd_" + command.replace("-", "_"), lost)
    assert ns["main"]([command]) == rc
    out, err = capfd.readouterr()
    assert out == "" and bool(err) is (rc != 0)


def test_a_first_run_locks_the_folder_that_it_creates(monkeypatch, tmp_path):
    """Setup moves the folder that a first run is filling."""
    import _cctally_core as core
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    default = _default(tmp_path)
    shutil.rmtree(default, ignore_errors=True)
    default.parent.mkdir(parents=True, exist_ok=True)
    assert D.admit(tmp_path, default).status == "bootstrap"
    core.ensure_dirs()
    assert _busy(default) and not _busy(tmp_path)


def test_the_dashboard_watch_needs_two_failures_in_a_row(home, tmp_path, monkeypatch):
    """The dashboard writes to another disk after a swap, or stops at one hiccup."""
    load_script()
    dash = sys.modules["_cctally_dashboard"]
    import _cctally_core as core
    monkeypatch.setattr(dash, "_DATA_DIR_WATCH_S", 0.01)
    monkeypatch.setattr(core, "APP_DIR", _default(home))
    monkeypatch.setattr(core, "DEV_MODE", False)
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    stop, lost, answers = threading.Event(), threading.Event(), [False, True, False, False]
    monkeypatch.setattr(D, "still_admitted", lambda: answers.pop(0))
    _folder(_default(home))
    assert dash._start_data_dir_watch(stop, lost.set) is None      # an ordinary folder
    shutil.rmtree(_default(home))
    _default(home).symlink_to(_folder(tmp_path / "disk" / "x"))
    thread = dash._start_data_dir_watch(stop, lost.set)
    assert lost.wait(5) and answers == []
    thread.join(5)
    assert not thread.is_alive()


def test_a_dashboard_stops_when_its_disk_leaves(home, tmp_path):
    """The disk is pulled and the dashboard runs on, until another disk takes
    the same path and it fills that one."""
    x = _folder(tmp_path / "disk" / "x")
    _default(home).symlink_to(x)
    server = subprocess.Popen(
        [sys.executable, str(BIN / "cctally"), "dashboard", "--port", "0", "--no-browser",
         "--sync-interval", "1"],
        env=_environment(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for line in server.stdout:
            if "Ctrl-C to stop" in line:
                break
        os.rename(x, tmp_path / "disk" / "away")
        _out, err = server.communicate(timeout=40)
    finally:
        server.kill()
        server.wait()
    assert server.returncode == 3, err
    assert str(x) in err
    assert os.listdir(tmp_path / "disk") == ["away"]


@pytest.mark.skipif(not (BIN / "cctally-classify-incidents").exists(),
                    reason="the public tree has no classifier script")
def test_reading_a_corpus_of_incidents_is_refused_like_a_command(home, tmp_path):
    """The classifier script writes verdicts into a folder that was replaced."""
    _default(home).symlink_to(tmp_path / "gone" / "x")
    done = subprocess.run([sys.executable, str(BIN / "cctally-classify-incidents")],
                          capture_output=True, env=_environment(home), timeout=60)
    _assert_result(done, 3, False, True, tmp_path / "gone" / "x")


def test_a_diagnosis_worker_is_admitted_like_its_dashboard(home, tmp_path):
    """The Explain panel reads a folder that a move is replacing."""
    load_script()
    sources = sys.modules.get("_cctally_diagnosis_sources")
    if sources is None:
        import _cctally_diagnosis_sources as sources
    folder = _folder(_default(home))
    assert D.gate_request() is None
    D.readmit(None)
    D.admit(home, folder)
    request = pickle.loads(pickle.dumps(D.gate_request()))
    D.release_gate()
    D.readmit(request)
    assert _busy(folder)
    D.release_gate()
    fd = D.lock_exclusive(folder, 0)
    try:
        with pytest.raises(D.DataDirLost):
            D.readmit(request)
    finally:
        os.close(fd)


@pytest.mark.parametrize("child", ["antigravity snapshot", "status-line continuation"])
def test_a_child_that_works_on_the_folder_holds_it_too(home, monkeypatch, child):
    """The parent ends first and a move starts under the child that still writes."""
    load_script()
    import _lib_antigravity_snapshot as snapshot
    # A fresh copy: the loader replaces the spawn seam of the shared one.
    spec = importlib.util.spec_from_file_location(
        "_statusline_with_its_spawn", BIN / "_cctally_statusline.py")
    statusline = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, statusline)
    spec.loader.exec_module(statusline)
    seen = []

    def popen(_argv, **kwargs):
        seen.extend(kwargs.get("pass_fds", ()))
        raise RuntimeError("not started")

    D.admit(home, _folder(_default(home)))
    monkeypatch.setattr(subprocess, "Popen", popen)
    if child == "antigravity snapshot":
        monkeypatch.setattr(snapshot, "_Child", popen)      # its own Popen class
        with pytest.raises(RuntimeError, match="not started"):
            snapshot.run_child({"units": []})
    else:
        statusline._spawn_continuation("resume", os.open(home, os.O_RDONLY))
    assert D.held_fds() and set(D.held_fds()) <= set(seen)
