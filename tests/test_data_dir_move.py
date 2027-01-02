"""Moving the data folder, and choosing it at setup (#1001).

The data is a real, small installation in a temporary home, and every rename,
link and lock is a real one. One volume stands in for two: ``move_kind`` is
replaced where a copy is wanted. The other processes are asked for with
``lsof`` only in the tests about them, because it is slow.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import pathlib
import re
import shlex
import socket
import sqlite3
import subprocess
import sys

import pytest

import _cctally_data_dir as M
import _lib_data_dir as D

OLD_COPY = "id-older"
_USERS_OF = M._users_of


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """No flush to the drive, no search for other processes, short waits."""
    D.release_gate()
    monkeypatch.setattr(D, "_fsync", lambda fd: None)
    monkeypatch.setattr(M, "_users_of", lambda paths, **_kw: {})
    for name in ("HOME_LOCK_S", "FOLDER_LOCK_S", "STORE_LOCK_S"):
        monkeypatch.setattr(M, name, 0.2)
    yield
    D.release_gate()


@pytest.fixture
def user(tmp_path, monkeypatch):
    yield _User(tmp_path, monkeypatch)
    for root, _folders, _files in os.walk(tmp_path):    # Protected originals.
        os.chmod(root, 0o700)


class _User:
    """One home folder with an installation, and a second disk."""

    def __init__(self, root, monkeypatch):
        self.monkeypatch = monkeypatch
        self.root = pathlib.Path(os.path.realpath(root))
        self.enter("one")

    def enter(self, name):
        """Start over in a fresh home."""
        self.home = self.root / name / "home"
        self.disk = self.root / name / "disk"
        self.default = self.home / ".local" / "share" / "cctally"
        self.default.parent.mkdir(parents=True)
        self.disk.mkdir()
        self.monkeypatch.setenv("HOME", str(self.home))
        self.monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: self.home))
        self.monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        self.monkeypatch.delenv("CODEX_HOME", raising=False)
        import _cctally_core as core
        self.monkeypatch.setattr(core, "APP_DIR", self.default)
        return self

    def install(self, folder=None):
        """An installation at the default path, or in ``folder`` through a link."""
        real = pathlib.Path(folder or self.default)
        real.mkdir(mode=0o700)
        with contextlib.closing(sqlite3.connect(real / "stats.db")) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE seen (value)")
            conn.execute("INSERT INTO seen VALUES ('sentinel')")
            conn.commit()
        self._write_transcripts(real)
        (real / "config.json").write_text("{}")
        (real / "journal").mkdir()
        (real / "journal" / "0001.jsonl").write_text("line\n" * 100)
        (real / "journal" / "latest").symlink_to("0001.jsonl")
        (real / ".DS_Store").write_text("finder")
        backup = real / "stats.db.bak-20261229T000000Z"
        members = []
        for suffix in ("", "-wal", "-shm"):
            member = pathlib.Path(f"{backup}{suffix}")
            member.write_text(f"backup{suffix}")
            info = member.stat()
            members.append({"name": member.name, "size": info.st_size, "mtime": info.st_mtime,
                            "device": info.st_dev, "inode": info.st_ino})
        pathlib.Path(f"{backup}.classification.json").write_text(
            json.dumps({"confidence": "exact", "members": members}))
        if folder:
            self.default.symlink_to(real)
            D.write_marker(real, {"folderId": "id-a", "role": "active"})
            D.write_record(self.home, {"active": self._active(real, "id-a"), "move": None,
                                       "retained": []})
        return real

    @staticmethod
    def _write_transcripts(real):
        """What was kept, an index in use whose log is not empty, and an old
        store that is still being taken over, with a log of its own."""
        for name, mode in (("transcripts-kept.db", "DELETE"),
                           ("transcripts-claude-3.db", "WAL"),
                           ("conversations-old-1.db", "WAL")):
            with contextlib.closing(sqlite3.connect(real / name)) as conn:
                conn.execute(f"PRAGMA journal_mode={mode}")
                conn.execute("CREATE TABLE seen (value)")
                conn.execute("INSERT INTO seen VALUES ('sentinel')")
                conn.commit()
                if mode == "WAL":
                    files = {end: pathlib.Path(f"{real / name}{end}").read_bytes()
                             for end in ("", "-wal")}
            if mode == "WAL":
                for end, content in files.items():
                    pathlib.Path(f"{real / name}{end}").write_bytes(content)
        (real / "conversations.db").mkdir()
        (real / "transcripts-active.json").write_text('{"active": {"claude": 3}}')

    @staticmethod
    def _active(path, folder_id):
        return {"path": str(path), "folderId": folder_id, "since": "2026-12-29T00:00:00Z"}

    def keep_an_older_copy(self):
        older = self.disk / "older"
        older.mkdir()
        D.write_marker(older, {"folderId": OLD_COPY, "role": "retained"})
        record = D.read_record(self.home) or {"active": None, "move": None, "retained": []}
        record["retained"] = [{"path": str(older), "folderId": OLD_COPY, "sealed": True}]
        D.write_record(self.home, record)

    def where(self) -> D.Location:
        return D.classify(self.home)

    def rows(self, folder=None, name="stats.db"):
        """A protected copy is read as it is: SQLite cannot add its files there."""
        mode = "immutable=1" if folder else "mode=ro"
        path = pathlib.Path(folder or self.default) / name
        with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?{mode}", uri=True)) as conn:
            return [row[0] for row in conn.execute("SELECT value FROM seen")]

    def write(self, value):
        """What the next status line does, through the default path."""
        with contextlib.closing(sqlite3.connect(self.default / "stats.db")) as conn:
            conn.execute("INSERT INTO seen VALUES (?)", (value,))
            conn.commit()

    def move(self, target=None, *, step=lambda name: None, kind=None):
        if kind:
            self.monkeypatch.setattr(M, "move_kind", lambda source, target: kind)
        plan = M.plan_move(target and str(target), to_default=target is None)
        return M.run_move(plan, step=step)

    def retained(self):
        return [entry["folderId"] for entry in self.where().inactive]


CASES = [(start, end, kind) for kind in ("copy", "rename")
         for start, end in (("default", "x"), ("a", "x"), ("a", "default"))]


def _begin(user, name, start, end):
    user.enter(name)
    source = user.install(None if start == "default" else user.disk / "a")
    user.keep_an_older_copy()
    return source, (None if end == "default" else user.disk / "x")


def _picked(names):
    """The first and the last call of every step."""
    picked = {}
    for index, name in enumerate(names):
        picked.setdefault(name, []).append(index)
    return sorted({i for calls in picked.values() for i in (calls[0], calls[-1])})


class _Stop(Exception):
    pass


def _interrupt(user, how, target, kind, at):
    """Run a move that ends at its ``at``-th step. Returns the raised error."""
    calls = []

    def step(name):
        calls.append(name)
        if len(calls) == at + 1:
            if how == "kill":
                os._exit(9)
            raise _Stop(name)

    if how == "raise":
        try:
            user.move(target, step=step, kind=kind)
        except M.LocationError as exc:
            return exc
        return None
    pid = os.fork()
    if pid == 0:
        try:
            user.move(target, step=step, kind=kind)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9


@pytest.mark.parametrize("how", ["raise", "kill"])
@pytest.mark.parametrize("start, end, kind", CASES)
def test_a_move_interrupted_anywhere_loses_and_splits_nothing(user, start, end, kind, how):
    """A crash, Ctrl-C or power cut during a move loses history, leaves two
    folders in use, or leaves a move that cannot be finished."""
    names = []
    _source, target = _begin(user, "whole", start, end)
    user.move(target, step=names.append, kind=kind)
    assert "15-switch" in names and set(names) <= set(M.STEPS)
    switch = names.index("15-switch")

    for at in _picked(names):
        point = f"{at} {names[at]}"
        source, target = _begin(user, f"at-{at}", start, end)
        new, old_id = target or user.default, None
        error = _interrupt(user, how, target, kind, at)

        where = user.where()
        done = at >= switch
        assert where.problem is None, point
        assert where.folder == str(new if done else source), point
        assert user.rows() == ["sentinel"], point
        assert (error is None) == (done or how == "kill"), point
        if how == "raise":
            assert where.move is None and where.leftovers == (), point
        user.write("later")
        copies = [p for p in (source, target, *user.default.parent.iterdir(),
                              *user.disk.iterdir())
                  if p and p.is_dir() and not p.is_symlink() and (p / "stats.db").exists()]
        assert {str(p) for p in copies if "later" in user.rows(p)} == {where.folder}, point

        user.move(target, kind=kind)
        where = user.where()
        assert (where.folder, where.problem, where.move) == (str(new), None, None), point
        assert user.rows() == ["sentinel", "later"], point
        for name in ("transcripts-kept.db", "transcripts-claude-3.db",
                     "conversations-old-1.db"):
            assert user.rows(name=name) == ["sentinel"], (point, name)
        kept = user.retained()
        assert kept[0] == OLD_COPY and len(kept) == (2 if kind == "copy" else 1), point
        assert all(entry["sealed"] for entry in where.inactive), point
        links = [p.name for p in (*user.default.parent.iterdir(), *user.disk.iterdir())
                 if p.is_symlink()]
        assert links == ([] if end == "default" else ["cctally"]), point


def test_a_copy_has_everything_and_the_original_is_protected(user, monkeypatch):
    """A moved installation lacks files, or old backups can never be cleaned up
    again, or a program still writes to the replaced folder."""
    from _lib_artifact_retention import backup_sidecar_applies
    source = user.install()
    with contextlib.closing(socket.socket(socket.AF_UNIX)) as listener:
        with monkeypatch.context() as inside:    # A socket path has at most 104 bytes.
            inside.chdir(source)
            listener.bind("agent.sock")
    result = user.move(user.disk / "x", kind="copy")
    x = user.disk / "x"
    original = pathlib.Path(result["original"]["path"])
    left_out = {".DS_Store", "agent.sock", D.MARKER_NAME}
    names = {str(p.relative_to(original)) for p in original.rglob("*")}
    assert {str(p.relative_to(x)) for p in x.rglob("*")} - left_out == names - left_out
    backup = "stats.db.bak-20261229T000000Z"
    for name in ("stats.db", "journal/0001.jsonl", backup, f"{backup}-wal", f"{backup}-shm"):
        assert (x / name).read_bytes() == (original / name).read_bytes()
        assert (x / name).stat().st_mtime_ns == (original / name).stat().st_mtime_ns
    # The log of an index is brought into it; the old store goes as it is.
    assert not (x / "transcripts-claude-3.db-wal").exists()
    assert (x / "conversations-old-1.db-wal").stat().st_size
    for name in ("transcripts-kept.db", "transcripts-claude-3.db"):
        assert user.rows(name=name) == ["sentinel"], name
    assert user.rows(original, "transcripts-kept.db") == ["sentinel"]
    assert os.readlink(x / "journal" / "latest") == "0001.jsonl"
    sidecar = json.loads((x / f"{backup}.classification.json").read_text())
    observed = [{"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime,
                 "device": p.stat().st_dev, "inode": p.stat().st_ino}
                for p in (x / f"{backup}{s}" for s in ("", "-wal", "-shm"))]
    assert backup_sidecar_applies(sidecar=sidecar, observed=observed)
    with pytest.raises(PermissionError):
        (original / "new").write_text("")
    with pytest.raises(PermissionError):
        (original / "config.json").open("a")


def test_the_printed_command_removes_a_protected_original(user, capsys):
    """The full disk stays full, because `rm -rf` fails on the kept original."""
    user.install()
    result = user.move(user.disk / "x", kind="copy")
    original = result["original"]
    assert os.path.isdir(original["path"])
    M._print_result(result)
    assert original["removeCommand"] in capsys.readouterr().out
    subprocess.run(["/bin/sh", "-c", original["removeCommand"]], check=True)
    assert not os.path.exists(original["path"])
    where = user.where()
    assert where.problem is None and len(where.inactive) == 1
    result = user.move(user.disk / "x")
    assert (result["status"], result["folder"]) == ("unchanged", str(user.disk / "x"))


def test_a_second_move_and_a_move_back_keep_every_copy_listed(user):
    """An old copy is forgotten, and a later command starts to write to it."""
    user.install()
    seen = []
    for target in (user.disk / "x", user.disk / "y", None):
        user.move(target, kind="copy")
        assert user.retained()[:len(seen)] == seen
        seen = user.retained()
    assert len(seen) == 3 and user.where().source == "default"
    assert user.rows() == ["sentinel"]
    record = D.read_record(user.home)
    assert record["active"] is None
    x = user.disk / "x"
    code, _text = M.plan_move(str(x), to_default=False).blockers[0]
    assert code == "target-retained"
    subprocess.run(["/bin/sh", "-c", M.removal_command(x)], check=True)
    if user.disk.with_name("DISK").exists():    # The disk ignores case.
        x = user.disk / "X"
    listed = []
    user.move(x, kind="copy", step=lambda name: listed.append(
        D.read_record(user.home)))
    # From the moment at which the record names the move.
    listed = [record["retained"] for record in listed if record["move"]] + [
        D.read_record(user.home)["retained"]]
    # Else the removal of the folder in use would be printed.
    assert not any(entry["path"].lower() == str(x).lower() for some in listed for entry in some)
    assert user.where().folder == str(x) and len(user.retained()) == 3


def test_a_kept_copy_whose_disk_may_be_away_is_not_forgotten(user):
    """An empty mount point is taken for a removed copy, and the list no longer
    has the copy when its disk is back."""
    user.install()
    place = user.disk / "mount"
    place.mkdir()
    user.move(place / "x", kind="copy")
    user.move(None, kind="copy")
    os.rename(place, user.disk / "away")
    place.mkdir()
    (code, text), = M.plan_move(str(place / "x"), to_default=False).blockers
    assert code == "target-retained" and "rm -rf" not in text


def test_moving_there_and_back_on_one_disk_leaves_an_ordinary_installation(user):
    """Files of a feature that is no longer used confuse a later version."""
    user.install()
    user.move(user.disk / "x")
    assert (user.disk / "x").is_dir() and user.default.is_symlink()
    done = _cli(user, "data-dir", "move", user.default, "--yes")
    assert done.returncode == 0, done.stderr
    assert not user.default.is_symlink() and D.read_record(user.home) is None
    assert user.where().state == "default"


# ── failures while copying ─────────────────────────────────────────────────

def _flip(user, x):
    copy = next(user.disk.glob("x.incoming-*")) / "journal" / "0001.jsonl"
    stamp = copy.stat().st_mtime_ns
    copy.write_text("lime\n" + "line\n" * 99)
    os.utime(copy, ns=(stamp, stamp))


def _lose(user, x):
    (next(user.disk.glob("x.incoming-*")) / "config.json").unlink()


def _change_source(user, x):
    with (user.default / "journal" / "0001.jsonl").open("a") as stream:
        stream.write("more\n")


def _take_the_target(user, x):
    x.mkdir()


@pytest.mark.parametrize("at, damage, code", [
    ("10-copy", _flip, "copy"), ("10-copy", _lose, "copy"),
    ("11-verify", _change_source, "source-changed"),
    ("12-recheck", _take_the_target, None)])
def test_a_bad_copy_is_never_used(user, at, damage, code):
    """A faulty disk or a concurrent writer turns into silently wrong data, or
    the move replaces a folder that somebody created meanwhile."""
    user.install()
    x = user.disk / "x"
    with pytest.raises(M.LocationError) as caught:
        user.move(x, kind="copy", step=lambda name: name == at and damage(user, x))
    assert caught.value.exit_code == 3
    where = user.where()
    assert (where.state, where.move, where.leftovers) == ("default", None, ())
    assert user.rows() == ["sentinel"]
    assert [p.name for p in user.disk.iterdir()] == (["x"] if code is None else [])
    assert D.read_record(user.home) is None


def _damage(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (v)")
        conn.executemany("INSERT INTO t VALUES (?)", [("x" * 900,)] * 50)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    raw = bytearray(path.read_bytes())
    raw[4096:4096 * 3] = b"\xff" * 4096 * 2
    path.write_bytes(raw)


@pytest.mark.parametrize("name, advice", [
    ("cache.db", "Run cctally doctor and follow"),
    ("transcripts-kept.db", "Run cctally doctor --deep and follow"),
    ("conversations.db", "Run cctally cache-sync")])
def test_a_damaged_database_is_reported_before_the_copy(user, name, advice):
    """A user moves a damaged database and deletes the only other copy, or is
    sent to a command that does not look at the damaged store (#1063)."""
    source = user.install()
    if name == "conversations.db":
        (source / name).rmdir()
    _damage(source / name)
    with pytest.raises(M.LocationError, match=re.escape(name)) as caught:
        user.move(user.disk / "x", kind="copy")
    assert advice in str(caught.value)
    assert user.where().state == "default" and list(user.disk.iterdir()) == []


def test_a_damaged_index_stops_no_move(user):
    """A user cannot move the data folder for a file that the next sync builds
    again from the transcripts."""
    _damage(user.install() / "transcripts-claude-3.db")
    user.move(user.disk / "x", kind="copy")
    assert user.rows(name="transcripts-kept.db") == ["sentinel"]


def test_a_full_disk_during_the_copy_leaves_the_old_folder(user, monkeypatch):
    """The target disk fills up and the installation is left half moved."""
    user.install()
    real = M._copy_file

    def full(source, target, entry, progress):
        if source.endswith("0001.jsonl"):
            pathlib.Path(target).write_text("half")
            raise OSError(28, "No space left on device", target)
        return real(source, target, entry, progress)

    monkeypatch.setattr(M, "_copy_file", full)
    with pytest.raises(M.LocationError, match="No space left"):
        user.move(user.disk / "x", kind="copy")
    assert user.where().state == "default" and list(user.disk.iterdir()) == []


# ── a disk that leaves, and recovery ───────────────────────────────────────

@pytest.mark.parametrize("start, end, kind", CASES)
def test_a_target_that_left_just_before_the_switch_is_not_used(user, start, end, kind):
    """The disk is unplugged at the last moment, and cctally switches to a path
    with nothing behind it (review round 3, finding 3)."""
    source, target = _begin(user, "gone", start, end)
    away = user.disk / "away"
    # What the default path is about to lead to: the finished copy, or for a
    # rename the folder itself.
    last = "14-rename" if kind == "copy" and target else "15-link" if target else (
        "13-sidecar" if kind == "copy" else "8-record")

    def leave(name):
        if name != last or away.exists():
            return
        ready = (source if kind == "rename" else target or
                 next(user.default.parent.glob("cctally.incoming-*")))
        if kind == "rename":
            # The same name, but another folder, like a disk mounted in its place.
            os.rename(ready, away)
            ready.mkdir()
        else:
            os.rename(ready, away)

    with pytest.raises(M.LocationError):
        user.move(target, step=leave, kind=kind)
    if kind == "rename":
        source.rmdir()
        os.rename(away, source)
    where = user.where()
    assert (where.folder, where.problem) == (str(source), None)
    assert user.rows() == ["sentinel"]


def test_a_move_whose_disk_left_after_the_switch_waits_for_it(user):
    """Recovery forgets the move while its disk is away, and the replaced folder
    comes back to life with old data."""
    user.install()
    x, away = user.disk / "x", user.disk / "away"

    def leave(name):
        if name == "15-switch":
            os.rename(x, away)
            raise _Stop

    with pytest.raises(M.LocationError):
        user.move(x, step=leave, kind="copy")
    where = user.where()
    assert (where.state, where.phase, where.folder) == ("missing", "undetermined", None)
    with pytest.raises(M.LocationError) as caught:
        user.move(x, kind="copy")
    assert caught.value.exit_code == 3 and user.where().move
    os.rename(away, x)
    user.move(x, kind="copy")
    where = user.where()
    assert (where.folder, where.move) == (str(x), None)
    assert [entry["sealed"] for entry in where.inactive] == [True]


def test_a_source_disk_that_dies_during_a_move_leaves_a_way_out(user):
    """The old disk breaks while its data is copied. Every command refuses, and
    none says how to start again."""
    a = user.install(user.disk / "a")

    def die(name):
        if name == "10-file" and a.exists():
            os.rename(a, user.disk / "dead")
            raise _Stop

    with pytest.raises(M.LocationError) as caught:
        user.move(user.disk / "x", step=die, kind="copy")
    shown = _cli(user, "data-dir").stdout
    for text in (str(caught.value), shown):
        assert f"remove {user.default} and {D.record_path(user.home)}" in text
        assert "go back" not in text    # There is no older copy.
    user.keep_an_older_copy()
    assert "go back" in _cli(user, "data-dir").stdout
    user.default.unlink()
    D.record_path(user.home).unlink()
    assert user.where().state == "default"


def test_a_partial_copy_on_a_disk_that_left_is_named(user):
    """The new disk is unplugged during the copy, and gigabytes stay on it that
    no message ever names."""
    user.install()
    away = user.root / "unplugged"

    def leave(name):
        if name == "10-file" and not away.exists():
            os.rename(user.disk, away)
            raise _Stop

    with pytest.raises(M.LocationError) as caught:
        user.move(user.disk / "x", step=leave, kind="copy")
    assert user.where().folder == str(user.default) and user.where().move is None
    os.rename(away, user.disk)
    left, = user.disk.glob("x.incoming-*")
    command = str(caught.value).rpartition(": ")[2]
    assert str(left) in command
    subprocess.run(["/bin/sh", "-c", command], check=True)
    assert not left.exists()


@pytest.mark.parametrize("at", ["10-copy", "14-rename"])
def test_leftovers_never_block_the_next_attempt_and_are_never_deleted(user, at):
    """After a power cut every new attempt is refused because of the first one's
    remains (round 3, finding 1), or a file that the user put there is deleted."""
    user.install()
    x = user.disk / "x"
    index = []
    user.move(x, step=index.append, kind="copy")
    source, _ = _begin(user, "again", "default", "x")
    x = user.disk / "x"
    _interrupt(user, "kill", x, "copy", index.index(at))
    left = x if at == "14-rename" else next(user.disk.glob("x.incoming-*"))
    (left / "mine.txt").write_text("keep")
    assert M.plan_move(str(x), to_default=False).blockers == ()
    result = user.move(x, kind="copy")
    assert result["folder"] == str(x) and not (x / "mine.txt").exists()
    kept, = result["leftovers"]
    assert (pathlib.Path(kept["path"]) / "mine.txt").read_text() == "keep"
    subprocess.run(["/bin/sh", "-c", kept["removeCommand"]], check=True)
    assert user.where().leftovers == ()


def test_an_original_that_could_not_be_protected_is_finished_later(user, monkeypatch):
    """`doctor` names a command to finish the protection, and it is refused, so
    the warning never goes away."""
    user.install()
    real = os.chmod
    monkeypatch.setattr(M.os, "chmod", lambda p, mode, **kw: (_ for _ in ()).throw(
        PermissionError(1, "Operation not permitted")) if mode in (0o400, 0o500)
        else real(p, mode, **kw))
    result = user.move(user.disk / "x", kind="copy")
    assert result["notProtected"] and not user.where().inactive[0]["sealed"]
    monkeypatch.setattr(M.os, "chmod", real)
    command = shlex.split(M.finish_seal_command(user.where()))
    assert command[:3] == ["cctally", "data-dir", "move"]
    assert user.move(command[3])["status"] == "unchanged"
    assert user.where().inactive[0]["sealed"]


# ── one-step renames ───────────────────────────────────────────────────────

def test_a_rename_never_replaces_an_empty_folder(tmp_path, monkeypatch):
    """A folder that appeared at the target during the copy is replaced."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    with pytest.raises(FileExistsError):
        M.rename_exclusive(a, b)

    def unsupported(*_args, **_kw):
        raise OSError(45, "not supported") if sys.platform == "darwin" else OSError(95, "no")

    monkeypatch.setattr(M, "_rename_with", unsupported)
    with pytest.raises(FileExistsError):
        M.rename_exclusive(a, b)
    b.rmdir()
    M.rename_exclusive(a, b)
    assert b.is_dir() and not a.exists()


def test_a_disk_without_the_exchange_gets_a_copy(user, monkeypatch):
    """The move fails halfway on a disk that cannot swap two names."""
    a = user.install(user.disk / "a")
    real = M._probe_exchange
    monkeypatch.setattr(M, "_probe_exchange", lambda p, q: False)
    result = user.move(user.disk / "x", kind="rename")
    assert result["kind"] == "copy" and (a / "stats.db").exists()
    user.enter("two").install()
    with pytest.raises(M.LocationError) as caught:
        user.move(user.disk / "x", kind="rename")
    assert caught.value.blockers[0][0] == "home-exchange"
    assert user.where().state == "default" and list(user.disk.iterdir()) == []
    assert real(user.disk, user.disk) and list(user.disk.iterdir()) == []


# ── what is refused ────────────────────────────────────────────────────────

def _snapshot(root):
    return {str(p): (p.lstat().st_mode, p.lstat().st_mtime_ns, p.lstat().st_ino)
            for p in [root, *root.rglob("*")]}


def _pin(user, flag, folder):
    import _lib_antigravity_setup as setup
    receiver = f"/usr/bin/python3 /opt/{setup.RECEIVER_MODULE}"
    if flag == "--antigravity":
        path = setup._target(user.home)
        value = {"statusLine": {"command": f"{receiver} --registration r --data-dir {folder}"}}
    else:
        path = setup._hooks_target(user.home)
        value = {setup.HOOKS_ENTRY_NAME: setup._hooks_entry(
            f"{receiver} --hook --registration r --data-dir {folder}")}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def _obstacle(user, name):
    """Put one obstacle in place. Returns the target to ask for."""
    source, x = user.default, user.disk / "x"
    if name == "target-parent":
        return user.disk / "absent" / "x"
    if name == "target-mount-point":
        return pathlib.Path("/")
    if name == "target-not-a-folder":
        x.write_text("")
    elif name == "target-not-empty":
        x.mkdir()
        (x / "file").write_text("")
    elif name == "target-overlaps":
        return source / "inner"
    elif name == "target-reserved":
        (user.home / ".claude").mkdir()
        return user.home / ".claude" / "data"
    elif name == "target-space":
        user.monkeypatch.setattr(M.shutil, "disk_usage",
                                 lambda p: type("U", (), {"free": 10})())
    elif name == "source-link":
        (source / "elsewhere").symlink_to(user.disk)
    elif name == "source-special":
        os.mkfifo(source / "pipe")
    elif name == "source-unreadable":
        (source / "config.json").chmod(0)
    elif name == "dashboard-running":
        import _lib_write_io
        user.monkeypatch.setattr(_lib_write_io, "read_instance_descriptors",
                                 lambda f: [{"pid": 1, "port": 8789, "host": "127.0.0.1"}])
        user.monkeypatch.setattr(_lib_write_io, "descriptor_is_live", lambda d: True)
    else:
        marker = {
            "pending-quarantine": "cache.db.quarantine-pending.json",
            "pending-repair": "stats.db.repairing",
            "pending-publication": "stats.db.rebuilding-20261229T000000_000000",
            "pending-heal": "stats-corruption-heal.pending",
            "pending-reclaim": ".reclaim-pending-1.json"}[name]
        (source / marker).write_text("{}")
    return x


@pytest.mark.parametrize("name, code", [
    *((name, 2) for name in (
        "target-parent", "target-mount-point", "target-not-a-folder", "target-not-empty",
        "target-overlaps", "target-reserved", "target-space")),
    *((name, 3) for name in (
        "source-link", "source-special", "source-unreadable", "dashboard-running",
        "pending-quarantine", "pending-repair", "pending-publication", "pending-heal",
        "pending-reclaim"))])
def test_every_obstacle_is_found_before_anything_is_written(user, name, code):
    """A move starts and then fails on something that was known from the start,
    or an unsuitable place is accepted."""
    user.install()
    user.monkeypatch.setattr(M, "move_kind", lambda source, target: "copy")
    target = _obstacle(user, name)
    before = _snapshot(user.root)
    plan = M.plan_move(str(target), to_default=False)
    assert plan.blockers[0][0] == name and M.exit_code_of(plan.blockers) == code
    assert _snapshot(user.root) == before
    with pytest.raises(M.LocationError) as caught:
        M.run_move(plan)
    assert caught.value.exit_code == code
    assert _snapshot(user.root) == before


@pytest.mark.parametrize("lacks", ["locks", "privacy", "exact times"])
def test_an_unsuitable_disk_is_found_before_the_copy(user, monkeypatch, lacks):
    """The data moves to a disk where two processes can write at once, other
    users can read it, or old status-line readings are counted wrongly."""
    import _cctally_core as core
    user.install()
    if lacks == "locks":
        def no_locks(path, timeout_s, real=D.lock_exclusive):
            if ".cctally-probe-" in str(path):
                raise D.LockUnsupported(45, "Operation not supported")
            return real(path, timeout_s)
        monkeypatch.setattr(D, "lock_exclusive", no_locks)
    elif lacks == "privacy":
        monkeypatch.setattr(M.os, "mkdir", lambda path, mode=0o777, real=os.mkdir: (
            real(path, mode), os.chmod(path, 0o777)))
    else:
        real = os.utime
        monkeypatch.setattr(M.os, "utime", lambda path, ns: real(
            path, ns=tuple(value // 10**9 * 10**9 for value in ns)))
        user.move(user.disk / "without old files", kind="copy")
        user.move(None, kind="copy")
        old = user.default / "old-marker"
        old.write_text("")
        real(old, ns=(1_700_000_000_123_456_789,) * 2)
        monkeypatch.setattr(core, "STATUSLINE_OBSERVE_MARKER_PATH", old)
    before = user.where()
    with pytest.raises(M.LocationError) as caught:
        user.move(user.disk / "x", kind="copy")
    assert caught.value.blockers[0][0] == "target-unsuitable" and caught.value.exit_code == 2
    assert user.where() == before and not (user.disk / "x").exists()
    assert [p for p in user.disk.iterdir() if "probe" in p.name] == []


@pytest.mark.parametrize("flag", ["--antigravity", "--antigravity-hooks"])
def test_antigravity_that_writes_to_the_folder_directly_stops_the_move(user, flag):
    """Agy keeps writing to the replaced folder, and its quota history splits."""
    a = user.install(user.disk / "a")
    _pin(user, flag, a)
    code, text = M.plan_move(str(user.disk / "x"), to_default=False).blockers[0]
    assert code == "antigravity-pin" and f"cctally setup {flag} --uninstall" in text
    _pin(user, flag, user.default)
    assert M.plan_move(str(user.disk / "x"), to_default=False).blockers == ()


def test_an_obstacle_that_appears_after_the_plan_is_found_under_the_locks(user, monkeypatch):
    """A repair that starts between the preview and the move is copied halfway."""
    source = user.install()
    real = M._Locks.stores

    def appear(self, folder, names):
        (source / "cache.db.repairing").write_text("")
        return real(self, folder, names)

    monkeypatch.setattr(M._Locks, "stores", appear)
    with pytest.raises(M.LocationError) as caught:
        user.move(user.disk / "x", kind="copy")
    assert caught.value.blockers[0][0] == "pending-repair"
    assert list(user.disk.iterdir()) == [] and D.read_record(user.home) is None


def test_a_disk_that_is_not_there_refuses_the_move(user):
    """The move starts from an empty place and "succeeds" without the data."""
    a = user.install(user.disk / "a")
    os.rename(a, user.disk / "away")
    plan = M.plan_move(str(user.disk / "x"), to_default=False)
    assert plan.blockers[0][0] == "missing" and M.exit_code_of(plan.blockers) == 3


# ── other processes ────────────────────────────────────────────────────────

@pytest.mark.parametrize("what", ["the folder", "a store lock"])
def test_a_move_waits_for_a_running_cctally_and_gives_up(user, what):
    """The move takes the folder away from a command that is writing to it."""
    source = user.install()
    held = source if what == "the folder" else source / "cache.db.lock"
    held.exists() or held.write_text("")
    fd = os.open(held, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        with pytest.raises(M.LocationError) as caught:
            user.move(user.disk / "x")
    finally:
        os.close(fd)
    assert caught.value.exit_code == 3 and user.where().state == "default"
    user.move(user.disk / "x")


def test_a_process_of_an_earlier_version_is_found_by_its_open_files(user, monkeypatch):
    """An old dashboard, which takes no folder lock, keeps writing to the
    replaced folder. The refusal names the cctally command: with "Python" alone
    a user cannot tell what to wait for."""
    monkeypatch.setattr(M, "_users_of", _USERS_OF)
    source = user.default
    source.mkdir(parents=True, exist_ok=True)
    (source / "stats.db").write_text("")
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; f = open(sys.argv[1]); print(1, flush=True); "
         "sys.stdin.read()", str(source / "stats.db"), "/opt/bin/cctally", "_worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        child.stdout.readline()
        (code, text), = M._process_blockers(source)
        assert code == "folder-in-use" and f"cctally _worker (pid {child.pid})" in text
    finally:
        child.communicate()
    with open(source / "stats.db"):
        assert M._process_blockers(source) == []
    monkeypatch.setattr(M, "_users_of", lambda paths, **_kw: None)
    assert M._process_blockers(source)[0][0] == "processes-unknown"


def test_a_long_copy_reports_progress_on_stderr(user, monkeypatch, capsys):
    """A copy of many gigabytes looks like a hang, and the user kills it."""
    monkeypatch.setattr(M._Progress, "EVERY_S", 0.0)
    user.install()
    user.move(user.disk / "x", kind="copy")
    out, err = capsys.readouterr()
    assert out == "" and "Copying" in err and "Checking" in err


# ── choosing the folder at setup ───────────────────────────────────────────

BIN = pathlib.Path(M.__file__).parent


def _environment(user, **extra):
    """This home, and no other cctally on the PATH."""
    env = {name: value for name, value in os.environ.items() if name not in (
        "CCTALLY_DATA_DIR", "CCTALLY_AS_OF", "CCTALLY_CHANNEL", "CODEX_HOME",
        "CLAUDE_CONFIG_DIR")}
    env.update(HOME=str(user.home), PATH="/usr/bin:/bin:/usr/sbin", TZ="Etc/UTC",
               SHELL="/bin/zsh", CCTALLY_DISABLE_DEV_AUTODETECT="1",
               CCTALLY_DISABLE_TELEMETRY="1", CCTALLY_DISABLE_UPDATE_CHECK="1", **extra)
    return env


def _cli(user, *argv, **extra):
    """The real program."""
    return subprocess.run([sys.executable, str(BIN / "cctally"), *map(str, argv)],
                          capture_output=True, text=True, env=_environment(user, **extra),
                          timeout=60, stdin=subprocess.DEVNULL)


def _start(user, *argv):
    """The same, still running."""
    return subprocess.Popen([sys.executable, str(BIN / "cctally"), *map(str, argv)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=_environment(user))


def _publishable(user, shape):
    """One installation that may take ``x`` as its folder."""
    x = user.disk / "x"
    if shape == "empty default, empty target":
        user.default.mkdir()
        x.mkdir()
    elif shape == "target with cctally's marker only":
        x.mkdir()
        D.write_marker(x, {"folderId": "id-x", "role": "active"})
    elif shape in ("hand-made link", "restored copy"):
        user.install(x)
        D.write_record(user.home, None)
        (x / D.MARKER_NAME).unlink()
        if shape == "restored copy":
            user.default.unlink()
    elif shape == "renamed disk":
        user.install(user.disk / "a")
        os.rename(user.disk / "a", x)
    elif shape == "lost link":
        user.install(x)
        user.default.unlink()
    return x


@pytest.mark.parametrize("shape", [
    "fresh", "empty default, empty target", "target with cctally's marker only",
    "hand-made link", "restored copy", "renamed disk", "lost link"])
def test_setup_takes_a_folder_and_finishes_after_a_kill(user, shape):
    """A new user cannot choose a folder, a user with a renamed disk or a
    restored backup cannot come back, or a kill leaves setup stuck."""
    names = []
    _publishable(user, shape)
    M.publish_location(user.disk / "x", step=names.append)
    for at in range(len(names)):
        user.enter(f"at-{at}")
        x = _publishable(user, shape)
        data = (x / "stats.db").exists()

        def kill(_name, calls=[]):
            calls.append(1)
            if len(calls) == at + 1:
                raise _Stop

        with pytest.raises(_Stop):
            M.publish_location(x, step=kill)
        for _attempt in range(2):
            where = M.publish_location(x)
            assert (where.state, where.folder) == ("recorded", str(x)), names[at]
            assert D.read_marker(x)["role"] == "active"
            assert os.readlink(user.default) == str(x) or shape == "hand-made link"
        assert not data or user.rows() == ["sentinel"]


@pytest.mark.parametrize("shape, code, rc", [
    ("data at the default path", "holds-data", 3), ("another identity", "target-identity", 2),
    ("unfinished move", "unfinished-move", 3), ("waiting legacy folder", "legacy-folder", 3),
    ("pending repair", "pending-repair", 3), ("pinned Antigravity", "antigravity-pin", 3)])
def test_setup_refuses_a_folder_that_would_split_the_data(user, shape, code, rc):
    """Setup hides an existing history behind a new folder."""
    x = user.disk / "x"
    if shape == "data at the default path":
        user.install()
    elif shape == "another identity":
        user.install(user.disk / "a")
        os.rename(user.disk / "a", user.disk / "away")
        x.mkdir()
        (x / "config.json").write_text("{}")
        D.write_marker(x, {"folderId": "id-other", "role": "active"})
    elif shape == "unfinished move":
        user.install()
        _interrupt(user, "kill", x, "copy", 3)
    elif shape == "waiting legacy folder":
        (user.default.parent / "ccusage-subscription").mkdir()
    elif shape == "pending repair":
        x.mkdir()
        (x / "stats.db").write_text("")
        (x / "stats.db.repairing").write_text("")
    else:
        x.mkdir()
        (x / "stats.db").write_text("")
        _pin(user, "--antigravity", x)
    before = _snapshot(user.root)
    with pytest.raises(M.LocationError) as caught:
        M.publish_location(x)
    assert caught.value.blockers[0][0] == code and caught.value.exit_code == rc
    assert _snapshot(user.root) == before


# ── the commands ───────────────────────────────────────────────────────────

def _claude(user):
    settings = user.home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{}")
    return settings


def test_setup_with_a_folder_then_status_move_and_purge(user):
    """The whole life of a chosen folder: setup, move, uninstall and purge name
    the right folder, and purge removes that data and nothing else."""
    settings = _claude(user)
    x, y = user.disk / "x", user.disk / "y"
    planned = _cli(user, "setup", "--dry-run", "--data-dir", x)
    assert planned.returncode == 0 and str(x) in planned.stdout and not x.exists()
    done = _cli(user, "setup", "--data-dir", x)
    assert done.returncode == 0, done.stderr
    assert str(x) in done.stdout and "hook-tick" in settings.read_text()
    assert (x / "cache.db").exists() and os.readlink(user.default) == str(x)

    shown = json.loads(_cli(user, "data-dir", "--json").stdout)
    assert shown["schemaVersion"] == 1
    assert (shown["state"], shown["folder"]) == ("recorded", str(x))

    preview = _cli(user, "data-dir", "move", y)
    assert preview.returncode == 0 and str(y) in preview.stdout and not y.exists()
    moved = _cli(user, "data-dir", "move", y, "--yes", "--json")
    assert moved.returncode == 0, moved.stderr
    assert json.loads(moved.stdout)["folder"] == str(y) and not x.exists()

    kept = user.disk / "kept"
    kept.mkdir()
    D.write_marker(kept, {"folderId": "id-kept", "role": "retained"})
    D.write_record(user.home, {**D.read_record(user.home), "retained": [
        {"path": str(kept), "folderId": "id-kept", "sealed": True}]})
    done = _cli(user, "setup", "--uninstall", "--purge", "--yes")
    assert done.returncode == 0, done.stderr
    assert not y.exists() and not os.path.lexists(user.default)
    assert kept.is_dir() and str(kept) in done.stdout
    record = D.read_record(user.home)
    assert record["active"] is None and len(record["retained"]) == 1
    assert "hook-tick" not in settings.read_text()


@pytest.mark.parametrize("shape, state", [
    ("ordinary", "link"), ("link removed", "lost-link"), ("another folder", "split"),
    ("link to another folder", "mismatch"), ("link to nothing", "missing")])
def test_uninstall_keeps_the_data_and_the_way_to_it(user, shape, state):
    """Uninstall loses the way to the data, or does not say where it is, and the
    next installation starts with an empty history."""
    _claude(user)
    x = user.install(user.disk / "x")
    if shape != "ordinary":
        user.default.unlink()
    if shape == "another folder":
        user.default.mkdir()
    elif shape.startswith("link to"):
        other = user.disk / "other"
        user.default.symlink_to(other)
        if shape == "link to another folder":
            other.mkdir()
    done = _cli(user, "setup", "--uninstall")
    assert done.returncode == 0 and str(x) in done.stdout
    assert user.rows(x) == ["sentinel"] and user.where().state == state
    kept = D.record_path(user.home)
    assert kept.exists() is (shape != "ordinary")
    assert (str(kept) in done.stdout) is kept.exists()


@pytest.mark.parametrize("purge", [False, True])
@pytest.mark.parametrize("error", [D.LockUnsupported, PermissionError])
def test_uninstall_works_where_folders_cannot_be_locked(user, monkeypatch, purge, error):
    """On a home folder on a network disk, or in one that cannot be opened,
    cctally cannot be removed."""
    user.install()

    def unsupported(path, _timeout):
        raise error(errno.EPERM, "not supported", str(path))

    monkeypatch.setattr(D, "lock_exclusive", unsupported)
    with M.uninstall_location(purge=purge) as place:
        assert place.folder == str(user.default)


@pytest.mark.parametrize("answer", ["y", "n"])
def test_the_purge_question_does_not_stop_other_processes(user, answer):
    """The question waits for an hour, and in that time nothing is recorded."""
    _claude(user)
    x = user.install(user.disk / "x")
    with _start(user, "setup", "--uninstall", "--purge") as asking:
        asked = ""
        while not asked.endswith("[y/N] "):
            letter = asking.stdout.read(1)
            assert letter, asking.stderr.read()
            asked += letter
        assert str(x) in asked
        for folder in (user.home, x):
            os.close(D.lock_exclusive(folder, 0))
        out, err = asking.communicate(answer + "\n", timeout=60)
    assert asking.returncode == (0 if answer == "y" else 3), err
    assert x.exists() is (answer == "n") and ("declined" in out) is (answer == "n")


@pytest.mark.parametrize("purge", [False, True])
def test_uninstall_under_an_override_works_on_that_folder_alone(user, purge):
    """A user with a second folder in CCTALLY_DATA_DIR cannot uninstall, or a
    purge of it takes the recorded history, or its way back, along."""
    settings = _claude(user)
    settings.write_text(json.dumps({"hooks": {"Stop": [{"matcher": "", "hooks": [
        {"type": "command", "command": "/usr/bin/cctally hook-tick", "timeout": 5}]}]}}))
    x, other = user.install(user.disk / "x"), user.disk / "other"
    user.keep_an_older_copy()
    other.mkdir()
    (other / "config.json").write_text("{}")
    kept = _snapshot(x), D.read_record(user.home), os.readlink(user.default)
    done = _cli(user, "setup", "--uninstall", *(["--purge", "--yes"] if purge else []),
                CCTALLY_DATA_DIR=str(other))
    assert done.returncode == 0, done.stderr
    assert str(other) in done.stdout and str(user.disk / "older") not in done.stdout
    assert "hook-tick" not in settings.read_text() and other.exists() is not purge
    assert (_snapshot(x), D.read_record(user.home), os.readlink(user.default)) == kept


@pytest.mark.parametrize("shape", ["hand-made link", "disk gone", "unfinished move",
                                   "override names a replaced copy"])
def test_purge_refuses_before_it_removes_a_hook(user, shape):
    """Purge reports success while the data is still there, or deletes a folder
    that cctally does not own, or leaves an installation without hooks."""
    settings = _claude(user)
    x = user.install(user.disk / "x")
    extra, named = {}, user.disk / "y" if shape == "unfinished move" else x
    if shape == "hand-made link":
        D.write_record(user.home, None)
        (x / D.MARKER_NAME).unlink()
    elif shape == "disk gone":
        os.rename(x, user.disk / "away")
    elif shape == "unfinished move":
        _interrupt(user, "kill", user.disk / "y", "copy", 3)
    else:
        user.keep_an_older_copy()
        extra, named = {"CCTALLY_DATA_DIR": str(user.disk / "older")}, user.disk / "older"
    settings.write_text(json.dumps({"hooks": {"Stop": [{"matcher": "", "hooks": [
        {"type": "command", "command": "/usr/bin/cctally hook-tick", "timeout": 5}]}]}}))
    before = _snapshot(user.root)
    done = _cli(user, "setup", "--uninstall", "--purge", "--yes", **extra)
    assert done.returncode == 3 and str(named) in done.stderr
    assert _snapshot(user.root) == before


def test_purge_of_a_waiting_legacy_folder_still_removes_it(user):
    """Purge leaves the history of an old version, which then comes back."""
    _claude(user)
    legacy = user.default.parent / "ccusage-subscription"
    legacy.mkdir()
    (legacy / "stats.db").write_text("")
    done = _cli(user, "setup", "--uninstall", "--purge", "--yes")
    assert done.returncode == 0, done.stderr
    assert not legacy.exists() and not user.default.exists()


@pytest.mark.parametrize("argv, extra, rc", [
    (["data-dir", "move"], {}, 2), (["data-dir", "move", "X", "--default"], {}, 2),
    (["data-dir", "move", "X"], {"CCTALLY_DATA_DIR": "O"}, 2),
    (["data-dir", "move", "X", "--yes"], {"CCTALLY_DATA_DIR": "O"}, 2),
    (["setup", "--data-dir", "X"], {"CCTALLY_DATA_DIR": "O"}, 2),
    (["setup", "--uninstall", "--data-dir", "X"], {}, 2),
    (["data-dir", "move", "X/deeper/x", "--yes"], {}, 2)])
def test_wrong_use_changes_nothing(user, argv, extra, rc):
    """A command under CCTALLY_DATA_DIR changes the other installation."""
    _claude(user)
    user.install()
    before = _snapshot(user.root)
    names = {"X": str(user.disk / "x"), "O": str(user.disk / "other")}
    done = _cli(user, *(a.replace("X", names["X"]) for a in argv),
                **{k: names[v] for k, v in extra.items()})
    assert (done.returncode, done.stdout) == (rc, ""), done.stderr
    assert done.stderr and "Traceback" not in done.stderr
    assert _snapshot(user.root) == before


def test_data_dir_reports_every_copy_and_how_to_go_on(user):
    """A user with a full disk cannot find what may be removed, or a missing
    disk is reported as an error of the replaced copy."""
    user.install()
    user.keep_an_older_copy()
    os.rename(user.disk / "older", user.disk / "elsewhere")
    x = user.disk / "x"
    _interrupt(user, "kill", x, "copy", 5)
    facts = json.loads(_cli(user, "data-dir", "--json").stdout)
    assert facts["unfinishedMove"]["finishCommand"] == f"cctally data-dir move {x} --yes"
    assert len(facts["leftovers"]) == 1 and facts["retained"][0]["found"] is False
    text = _cli(user, "data-dir")
    assert text.returncode == 0
    for name in (facts["leftovers"][0]["path"], str(user.disk / "older"),
                 facts["unfinishedMove"]["finishCommand"]):
        assert name in text.stdout
    done = _cli(user, "data-dir", "move", x, "--yes")
    assert done.returncode == 0, done.stderr
    assert user.where().folder == str(x)

    os.rename(x, user.disk / "away")
    gone = _cli(user, "data-dir")
    assert gone.returncode == 3 and str(x) in gone.stdout
    assert "go back" not in gone.stdout    # Not while no copy can be found.
    os.rename(user.disk / "elsewhere", user.disk / "older")
    assert "go back" in _cli(user, "data-dir").stdout


@pytest.mark.parametrize("switched_only, link", [(False, True), (True, True), (True, False)])
def test_the_kept_original_can_be_used_again(user, switched_only, link):
    """The new disk breaks. The history is still on the old one, but cctally
    refuses it, and the only command it prints for that copy deletes it. Or a
    hook that runs before the last step starts an empty installation, a kill
    hides the way on, or an older copy is forgotten."""
    _claude(user)
    user.install()
    x = user.disk / "x"
    if switched_only:    # Killed right after the switch, so the original has no mark yet.
        names = []
        user.move(x, step=names.append, kind="copy")
        user.enter("again")
        _claude(user)
        user.install()
        x = user.disk / "x"
        user.keep_an_older_copy()
        _interrupt(user, "kill", x, "copy", names.index("15-switch"))
    else:
        user.keep_an_older_copy()
        user.move(x, kind="copy")
    fine = json.loads(_cli(user, "data-dir", "--json").stdout)["retained"][-1]
    assert fine["useAgainCommand"] is None
    os.rename(x, user.disk / "broken")
    if not link:    # The user tried to help.
        user.default.unlink()

    *older, kept = json.loads(_cli(user, "data-dir", "--json").stdout)["retained"]
    text = _cli(user, "data-dir").stdout
    assert kept["useAgainCommand"] in text and kept["removeCommand"] not in text
    shell, _, argv = kept["useAgainCommand"].rpartition(" && cctally ")
    subprocess.run(["/bin/sh", "-c", shell], check=True, timeout=60)
    assert user.where().state == "missing"
    for last in ("marker", "record", "link"):
        def kill(name):
            if name == last:
                raise _Stop

        with pytest.raises(_Stop):
            M.publish_location(kept["path"], step=kill)
        where = user.where()
        if last == "record":    # Restores the link as well.
            command = "ln -sfn" if link else "ln -s"
            assert f"{command} {kept['path']} {user.default}" in where.next_step
    done = _cli(user, *shlex.split(argv))
    assert done.returncode == 0, done.stderr
    where = user.where()
    assert (where.state, where.folder) == ("recorded", kept["path"])
    assert [e["path"] for e in where.inactive] == [e["path"] for e in older] != []
    user.write("later")
    assert user.rows() == ["sentinel", "later"]


def test_data_dir_during_a_move_says_so(user):
    """A user looks where the data is while it moves, and gets an error or a
    wrong folder."""
    user.install()
    fd = D.lock_exclusive(user.default, 1)
    try:
        shown = _cli(user, "data-dir", "--json")
        assert shown.returncode == 0 and json.loads(shown.stdout)["moving"] is True
        assert _cli(user, "data-dir", "move", user.disk / "x").returncode == 3
    finally:
        os.close(fd)
