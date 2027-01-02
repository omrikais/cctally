"""#945 spec §13: one measured run of the transcript store.

`run-transcripts.sh` starts this; see its head for the arguments and
README.md § "The transcript store" for the method and how to read a result.

A run is a verdict only when every process of it has a final reading of the
kernel's write counter, the environment was the intended one, the source did
not change, a second process really wrote beside the measured one and the
indexes equal an independent reading of the originals. Otherwise it is invalid
(exit 2) and ``result.json`` says why. Exit 0: every limit is kept. Exit 1: a
valid run that missed one.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import datetime as dt
import http.client
import json
import os
import pathlib
import pwd
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rusage  # noqa: E402
import transcripts_compare as _compare  # noqa: E402

MiB = 1024 * 1024
MODES = ("migrate", "rebuild", "moved-root", "steady", "speed")
#: Spec §13. P1 to P3 are shares of the resulting store.
STORE_SHARE, WRITE_FACTOR, HOLD_SECONDS = 0.25, 3, 5.0
LOG_BYTES = 256 * MiB
#: #1271: the worst minute of steady use, and the average of its worst five
#: minutes. The operator chose both on 2 January 2027 in place of the 4.4 MiB
#: of the specification.
MINUTE_BYTES, AVERAGE_MINUTE_BYTES = 16 * MiB, 10 * MiB
OPEN_LARGEST_SECONDS, OPEN_P90_SECONDS = 3.0, 0.5
#: The two locks and the databases whose write lock P4 judges. The locks of the
#: accounting are listed beside them.
STORE_LOCKS = ("conversations.db.lock", "conversations.db.codex.lock",
               "conversations.db.maintenance.lock")
#: Programs that the product starts to ask something. They write no file, and
#: the interposer cannot be loaded into a program of the system.
STAND_INS = ("security", "npm", "brew", "osascript")
ONLY_ASKED = {"ps", "head", "lsof", "git", "sysctl", "sw_vers", "uname", "stat",
              "zstd", "ioreg", "scutil", "xcrun", "arch", *STAND_INS}
#: The kernel writes a changed page out by itself after some time and charges
#: nobody. Pushing them out more often than that puts them on a counter.
FLUSH_SECONDS = 10.0
SAMPLE_SECONDS, SAMPLE_GAP_SECONDS = 0.2, 5.0
#: A dashboard is at rest when it writes no more than this in ``--quiet``
#: seconds. After a rebuild it clears old read models for many minutes first.
REST_BYTES, REST_LIMIT_SECONDS = 64 * 1024, 2 * 3600
#: What the product reads a compressed rollout with.
DECODER = ("try: import compression.zstd\n"
           "except ImportError: import backports.zstd")
WORKERS = ("_codex-replay-drain", "_codex-prune-drain",
           "_codex-inventory-bootstrap")
MAX_ROUNDS = 12
#: Before the name of a Codex home that `moved-root` has put out of sight. Not
#: a name that `codex*` finds.
AWAY = ".moved-root-away."


class Invalid(Exception):
    """The run cannot be judged."""


def say(text: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def mib(size: float) -> str:
    return f"{size / MiB:,.2f} MiB"


# --- what must never be touched ---------------------------------------------------

def refuse_live(path: pathlib.Path) -> None:
    """The home folder comes from the password database: HOME can be anything."""
    home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)
    real = pathlib.Path(os.path.realpath(path))
    live = [home / ".local" / "share" / "cctally",
            home / ".local" / "share" / "cctally-dev", home / ".claude",
            home / ".codex", home / ".gemini"]
    for one in live:
        one = pathlib.Path(os.path.realpath(one))
        if real == one or one in real.parents or real in one.parents:
            raise Invalid(f"refused: {path} is, holds or lies in {one}, which "
                          "belongs to the live installation; give a copy")
    if any(part.startswith("cctally-data.noindex") for part in real.parts):
        raise Invalid(f"refused: {path} lies in the live data volume folder")


class Source:
    """SRC_ROOT: a folder with a copy of the transcripts at the place that the
    copied data folder names them by. Read in place and never written;
    `moved-root` alone renames the Codex homes for a while (`without_codex`)."""

    def __init__(self, root: pathlib.Path, data: pathlib.Path | None):
        self.root = pathlib.Path(os.path.realpath(root))
        layout = {}
        if (self.root / "source.json").is_file():
            layout = json.loads((self.root / "source.json").read_text())
        self.data = pathlib.Path(os.path.realpath(
            data or self.root / layout.get("data", "data")))
        self.claude = self._roots(layout, "claude", "projects")
        self.codex = self._roots(layout, "codex", "sessions")
        for one in (self.root, self.data, *self.claude, *self.codex):
            refuse_live(one)
        for away in (*self.root.glob(f"{AWAY}*"),
                     *(one.with_name(AWAY + one.name) for one in self.codex)):
            if os.path.lexists(away):
                raise Invalid(
                    "a moved-root run that was killed left a Codex home "
                    f"renamed: rename {away} back to "
                    f"{away.name.removeprefix(AWAY)} first")
        if not self.data.is_dir():
            raise Invalid(f"there is no data folder at {self.data}")
        if not self.claude and not self.codex:
            raise Invalid(f"no transcripts below {self.root}: a folder "
                          "claude*/projects or codex*/sessions is expected")

    def _roots(self, layout, name: str, below: str) -> "list[pathlib.Path]":
        if name in layout:
            return [self.root / one for one in layout[name]]
        return [one for one in sorted(self.root.glob(f"{name}*"))
                if (one / below).is_dir()]

    @contextlib.contextmanager
    def without_codex(self, listed: pathlib.Path):
        """Every Codex home is gone from its place, as after a move, and back
        on every way out of here. `run-transcripts.sh` does the same with
        ``listed`` for a run that is killed."""
        pairs = [(one.with_name(AWAY + one.name), one) for one in self.codex]
        listed.write_text("".join(f"{away}\t{place}\n"
                                  for away, place in pairs))
        try:
            for away, place in pairs:
                place.rename(away)
            yield
        finally:
            for away, place in pairs:
                if away.exists() and not place.exists():
                    away.rename(place)

    def inventory(self) -> dict:
        found = {}
        for root in (*self.claude, *self.codex, self.data):
            for folder, _, names in os.walk(root):
                for name in names:
                    path = os.path.join(folder, name)
                    st = os.lstat(path)
                    found[path] = st.st_ino, st.st_size, st.st_mtime_ns
        return found

    def check_places(self, database: pathlib.Path) -> dict:
        """A data folder made from other places would have everything read
        again and everything old looked for: another outcome than the one that
        is to be measured."""
        with_paths = {"claude": "session_files", "codex": "codex_session_files"}
        roots = {"claude": self.claude, "codex": self.codex}
        facts = {}
        conn = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        try:
            for provider, table in with_paths.items():
                known = {os.path.realpath(path) for path, in conn.execute(
                    f"SELECT path FROM {table}")}
                files = _compare.originals(provider, map(str, roots[provider]))
                # An archived rollout is stored under its dated place.
                stored = known | {
                    os.path.join(root, os.path.basename(path))
                    for path in known if provider == "codex"
                    for root in [str(one / "archived_sessions") for one in
                                 roots[provider] if one in
                                 pathlib.Path(path).parents]}
                both = sum(real.removesuffix(".zst") in stored
                           for real in files)
                facts[provider] = {"files": len(files), "stored": len(known),
                                   "both": both}
                fewer = min(len(files), len(known))
                if fewer and both * 2 < fewer:
                    prefix = os.path.commonpath(known)
                    raise Invalid(
                        f"wrong environment: the data folder names {len(known)} "
                        f"{provider} files below {prefix}, and only {both} of "
                        f"the {len(files)} files of the source are among them. "
                        "Put the source at the place it was read from")
        finally:
            conn.close()
        return facts


# --- the processes ----------------------------------------------------------------

class Life:
    """One process from its start to its end. A pid may name several."""

    def __init__(self, pid: int, began: float, role: str = ""):
        self.pid, self.began, self.role = pid, began, role
        self.program = ""
        self.traced = False
        self.final: dict | None = None
        self.last: dict | None = None
        self.ended: float | None = None
        self.stopped: dict | None = None

    @property
    def written(self) -> int | None:
        if self.stopped is not None:
            return self.stopped["dwrite"]
        return self.final["diskioWritten"] if self.final else None

    @property
    def snapshot(self) -> dict:
        return self.final or self.last or {}


def _rows(path: pathlib.Path) -> "list[dict]":
    """The whole lines of a trace; a process that was killed may leave a
    part of one."""
    rows = []
    if path.exists():
        for line in path.read_text(errors="replace").split("\n")[:-1]:
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append({"broken": True})
    return rows


def lives(prefix: pathlib.Path, started: "dict[int, list]",
          stopped: "list[dict]") -> "list[Life]":
    """The processes of a phase from its trace. ``started``: what this program
    started itself, pid to roles; ``stopped``: the readings of those that it
    stopped before it killed them."""
    found: list[Life] = []
    open_: dict[int, Life] = {}
    roles = {pid: list(names) for pid, names in started.items()}
    exits: dict[int, list] = {}

    def begin(row, role="") -> Life:
        life = Life(row["pid"], row["t"], role)
        open_[row["pid"]] = life
        found.append(life)
        return life

    for row in _rows(prefix.with_name(prefix.name + ".procs")):
        if row.get("broken"):
            raise Invalid("a line of the process trace cannot be read")
        pid, life = row["pid"], open_.get(row["pid"])
        if row["ev"] == "fork":
            parent = open_.get(row["ppid"])
            begin(row, f"{parent.role} (child)" if parent else "child")
        elif row["ev"] == "start":
            if life is None:
                names = roles.get(pid)
                life = begin(row, names.pop(0) if names else "child")
            life.traced = True
        elif row["ev"] == "exec":
            life = life or begin(row)
            life.program, life.traced = row["program"], False
            life.role = _role(row) or life.role
        elif row["ev"] == "spawn":
            recent = next((one for one in reversed(found)
                           if one.pid == pid and abs(one.began - row["t"]) < 5),
                          None)
            recent = recent or begin(row)
            recent.program, recent.role = row["program"], (
                _role(row) or recent.role)
        elif row["ev"] == "exit" and life is not None:
            lines = exits.setdefault(pid, _rows(
                prefix.with_name(f"{prefix.name}.{pid}.exit")))
            life.final = lines.pop(0) if lines else None
            life.ended = row["t"]
            open_.pop(pid)
    for reading in stopped:
        # The last process with this pid that was there at that time.
        for life in reversed(found):
            if life.pid == reading["pid"] and life.began <= reading["t"]:
                life.stopped, life.ended = reading, reading["t"]
                break
        else:
            raise Invalid(f"a killed process ({reading['role']}) is not in "
                          "the trace")
    seen = collections.Counter(life.role for life in found)
    for pid, names in roles.items():
        if names:
            raise Invalid(f"the interposer was not loaded into {names[0]} "
                          f"(there are {sum(seen.values())} others)")
    for life in found:
        periodic = _rows(prefix.with_name(f"{prefix.name}.{life.pid}"))
        stop = _rows(prefix.with_name(f"{prefix.name}.{life.pid}.stop"))
        rows = [row for row in periodic + stop if not row.get("broken")
                and life.began <= row["t"]
                and (life.ended is None or row["t"] <= life.ended + 1)]
        life.last = max(rows, key=lambda row: row["t"], default=None)
    return found


def _role(row: dict) -> str:
    """What a program was started for: a command of cctally, or its name."""
    words = row["args"].split(" ")
    for at, word in enumerate(words):
        if os.path.basename(word) in ("cctally", "transcripts_driver.py"):
            return " ".join(words[at + 1:at + 3])
    return os.path.basename(row["program"])


def without_reading(found: "list[Life]") -> "tuple[list[str], dict]":
    """The processes that nothing was read from: those that make the run
    invalid, and the programs that only answer a question."""
    bad, asked = [], collections.Counter()
    for life in found:
        if life.written is not None:
            continue
        name = os.path.basename(life.program)
        if not life.traced and name in ONLY_ASKED:
            asked[name] += 1
            continue
        bad.append(f"no final reading of {life.role or name or 'a process'} "
                   f"(pid {life.pid})")
    for life in found:
        shot = life.snapshot
        if shot.get("dropped") or shot.get("run", {}).get("lost"):
            bad.append(f"the interposer lost records of {life.role}")
    return bad, dict(asked)


FAMILIES = (
    (re.compile(r"transcripts-(claude|codex)-\d+\.db"), "index"),
    (re.compile(r"transcripts-kept\.db"), "kept store"),
    (re.compile(r"conversations(-old-\d+)?\.db"), "old store"),
    (re.compile(r"cache\.db"), "cache.db"),
    (re.compile(r"stats\.db"), "stats.db"),
)


def family_of(path: str, data: str) -> str:
    """The file family that a path belongs to; its write-ahead log or rollback
    journal is counted apart."""
    name = os.path.basename(path)
    if "etilqs_" in name:
        return "sort files"
    if not path.startswith(data + os.sep):
        return "outside the data folder"
    below = os.path.relpath(path, data)
    log = " log" if name.endswith(("-wal", "-journal", "-shm")) else ""
    for form, family in FAMILIES:
        if form.match(name) and not name.endswith(".lock"):
            return family + log
    if below.startswith("journal"):
        return "journal"
    if below.startswith("logs") or name.endswith(".log"):
        return "logs"
    return "other files"


# --- one phase: some commands and everything they start -----------------------------

class Phase:
    """What runs between `begin` and `end`, and what is measured meanwhile."""

    def __init__(self, run: "Run", name: str, data: pathlib.Path, env: dict):
        self.run, self.name, self.data = run, name, data
        self.prefix = run.out / "trace" / name
        self.prefix.parent.mkdir(exist_ok=True)
        self.env = {**env, "WTRACE_OUT": str(self.prefix), "WTRACE_RUN": "1",
                    "WTRACE_PERIOD": "1", "WTRACE_DYLIB": str(run.dylib),
                    "DYLD_INSERT_LIBRARIES": str(run.dylib)}
        if run.unreadable:
            self.env["WTRACE_DENY"] = str(run.unreadable)
        self.started: dict[int, list] = collections.defaultdict(list)
        self.stopped: list[dict] = []
        self.processes: list[subprocess.Popen] = []
        self.flushed: list[tuple[float, int]] = []
        self.samples: dict[int, list] = collections.defaultdict(list)
        self.needed = self.growth = self.freed = self.log_bytes = 0
        self.needed_for: dict[str, int] = {}
        self.gap = 0.0
        self._flush_lock = threading.Lock()

    def __enter__(self) -> "Phase":
        self.began = time.time()
        self.before, self.had = {}, collections.Counter()
        for path, st in self._files():
            self.before[st.st_ino] = st.st_blocks * 512
            self.had[family_of(path, str(self.data))] += st.st_blocks * 512
        self._done = threading.Event()
        self._watcher = threading.Thread(target=self._watch, daemon=True)
        self._watcher.start()
        return self

    def __exit__(self, kind, *_) -> None:
        if kind is None:
            self.wait_for_children()
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.flush()
        self._done.set()
        self._watcher.join()
        self.ended = time.time()
        if kind is None:
            self.lives = lives(self.prefix, self.started, self.stopped)

    # -- running -----------------------------------------------------------------

    def start(self, role: str, *args: str) -> subprocess.Popen:
        log = open(self.run.out / f"{self.name}.log", "ab")
        with log:
            process = subprocess.Popen(
                [self.run.python, *args], env=self.env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=log, cwd=self.run.out, start_new_session=True)
        self.processes.append(process)
        self.started[process.pid].append(role)
        return process

    def cctally(self, *args: str, role: str = "", options=()) -> int:
        """One command to its end. Returns its exit code; -SIGSTOP when it
        stopped itself."""
        role = role or " ".join(args)
        say(f"{self.name}: cctally {' '.join(args)}")
        process = self.start(role, str(HERE / "transcripts_driver.py"), "run",
                             str(self.run.tree), *options, "--", *args)
        code = self.wait(process)
        say(f"{self.name}: cctally {' '.join(args)}: "
            + ("stopped" if code == -signal.SIGSTOP else f"exit {code}"))
        return code

    def wait(self, process: subprocess.Popen) -> int:
        told, log = time.monotonic(), self.run.out / f"{self.name}.log"
        while True:
            pid, status = os.waitpid(process.pid, os.WNOHANG | os.WUNTRACED)
            if pid and os.WIFSTOPPED(status):
                return -signal.SIGSTOP
            if pid:
                process.returncode = os.waitstatus_to_exitcode(status)
                return process.returncode
            self.run.check_time()
            if time.monotonic() - told >= 30:
                told = time.monotonic()
                share = re.findall(rb"(\w+ transcripts: \d+% done)",
                                   log.read_bytes()[-20000:])
                here = rusage.sample(process.pid)["dwrite"] or 0
                say(f"{self.name}: {share[-1].decode() if share else 'working'}"
                    f"; written {mib(here)}, new files {mib(self.growth)}")
            time.sleep(0.02)

    def kill_stopped(self, process: subprocess.Popen, role: str) -> None:
        """Take the last reading of a stopped process, then kill it. What it
        left in memory is pushed out first and is on this program's counter."""
        self.flush()
        reading = rusage.sample(process.pid)
        if reading["rc"]:
            raise Invalid(f"the stopped {role} could not be read")
        self.stopped.append({**reading, "role": role})
        process.kill()
        process.wait()

    def children(self) -> "list[int]":
        """The pids that are alive, whoever started them."""
        alive = []
        for row in _rows(self.prefix.with_name(self.prefix.name + ".procs")):
            if row.get("ev") in ("start", "fork", "spawn"):
                alive.append(row["pid"])
            elif row.get("ev") == "exit" and row["pid"] in alive:
                alive.remove(row["pid"])
        killed = {one["pid"] for one in self.stopped}
        return [pid for pid in dict.fromkeys(alive) if pid not in killed
                and rusage.sample(pid)["rc"] == 0]

    def wait_for_children(self) -> None:
        """Detached workers belong to the run and end by themselves."""
        told = time.monotonic()
        while left := self.children():
            self.run.check_time()
            for process in self.processes:
                process.poll()
            if time.monotonic() - told > 30:
                told = time.monotonic()
                say(f"{self.name}: waiting for {len(left)} worker(s)")
            time.sleep(0.05)

    # -- watching ----------------------------------------------------------------

    def _files(self):
        for folder, _, names in os.walk(self.data):
            for name in names:
                path = os.path.join(folder, name)
                try:
                    yield path, os.lstat(path)
                except OSError:
                    continue

    def _watch(self) -> None:
        last = flushed = time.monotonic()
        while not self._done.is_set():
            size, holds = 0, collections.Counter()
            for path, st in self._files():
                holds[family_of(path, str(self.data))] += st.st_blocks * 512
                size += max(0, st.st_blocks * 512
                            - self.before.get(st.st_ino, 0))
                if path.endswith("-wal"):
                    self.log_bytes = max(self.log_bytes, st.st_size)
            self.growth = max(self.growth, size)
            # The copy may share its blocks with the source, but the store of a
            # real installation does not: its space is free once it is gone.
            # Nothing else that shrinks or goes counts as room.
            freed = max(0, sum(self.had[name] - holds[name]
                               for name in ("old store", "old store log")))
            self.freed = max(self.freed, freed)
            needed = size - freed
            if needed > self.needed:
                self.needed = needed
                self.needed_for = {
                    name: holds[name] - self.had[name]
                    for name in sorted({*holds, *self.had})
                    if holds[name] != self.had[name]}
            for pid in list(self.started) + self.run.watched:
                sample = rusage.sample(pid)
                if sample["rc"] == 0:
                    self.samples[pid].append((sample["t"], sample["dwrite"]))
            now = time.monotonic()
            self.gap, last = max(self.gap, now - last), now
            if now - flushed >= FLUSH_SECONDS:
                self.flush()
                flushed = time.monotonic()
                last = flushed
            self._done.wait(SAMPLE_SECONDS)

    def flush(self) -> None:
        with self._flush_lock:
            before = rusage.sample(os.getpid())["dwrite"]
            for folder, _, names in os.walk(self.data):
                for name in names:
                    path = os.path.join(folder, name)
                    try:
                        if os.lstat(path).st_mtime < self.began - 1:
                            continue
                        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    except OSError:
                        continue
                    try:
                        os.fsync(fd)
                    except OSError:
                        pass
                    finally:
                        os.close(fd)
            after = rusage.sample(os.getpid())["dwrite"]
            self.flushed.append((time.time(), after - before))

    # -- what came of it ---------------------------------------------------------

    def windows(self) -> "list[tuple[float, float, int, int]]":
        """When a transcript part began and ended, what it wrote, and its
        process."""
        found, begun = [], {}
        stops = {one["pid"]: one for one in self.stopped}
        for row in self.marks():
            if row["ev"] == "begin":
                begun[row["pid"]] = row
            elif row["ev"] == "end":
                first = begun.pop(row["pid"])
                found.append((first["t"], row["t"],
                              row["dwrite"] - first["dwrite"], row["pid"]))
        for pid, first in begun.items():
            if pid not in stops:
                raise Invalid("a transcript part began and did not end")
            found.append((first["t"], stops[pid]["t"],
                          stops[pid]["dwrite"] - first["dwrite"], pid))
        return found

    def marks(self) -> "list[dict]":
        return _rows(self.prefix.with_name(self.prefix.name + ".marks"))

    def measured(self) -> dict:
        """The writes of this phase and everything that explains them."""
        bad, asked = without_reading(self.lives)
        self.run.invalid += [f"{self.name}: {one}" for one in bad]
        if self.gap > SAMPLE_GAP_SECONDS:
            self.run.invalid.append(
                f"{self.name}: {self.gap:.1f} s between two looks at the files")
        windows = self.windows()
        pushed = sum(size for _, size in self.flushed)
        inside = sum(size for at, size in self.flushed
                     if any(begin <= at <= end for begin, end, *_ in windows))
        total = pushed + sum(life.written or 0 for life in self.lives)
        transcripts = inside + sum(size for _, _, size, _ in windows)
        families = collections.Counter()
        roles: dict[str, dict] = {}
        for life in self.lives:
            touched = 0
            for path, (size, _) in life.snapshot.get("paths", {}).items():
                family = family_of(path, str(self.data))
                families[family] += size
                touched += size if family.startswith(
                    ("index", "kept", "old store")) else 0
            role = roles.setdefault(life.role or "child", {
                "processes": 0, "writtenBytes": 0, "peakFootprintBytes": 0})
            role["processes"] += 1
            role["writtenBytes"] += life.written or 0
            role["peakFootprintBytes"] = max(
                role["peakFootprintBytes"],
                life.snapshot.get("footprintPeak") or 0,
                (life.stopped or {}).get("footprint_peak") or 0)
            in_window = any(pid == life.pid and life.began <= begin
                            for begin, _, _, pid in windows)
            if touched and not in_window:
                # The second writer and any worker that wrote the store.
                transcripts += life.written or 0
        runs = [life.snapshot.get("run", {}) for life in self.lives]
        return {
            "seconds": round(self.ended - self.began, 2),
            "writtenBytes": total, "transcriptBytes": transcripts,
            "accountingBytes": total - transcripts, "flushedBytes": pushed,
            "processes": len(self.lives), "askedPrograms": asked,
            "roles": roles, "submittedBytesByFamily": dict(families),
            "extraDiskBytes": self.needed + sum(
                one.get("tempPeak", 0) for one in runs),
            "extraDiskByFamily": self.needed_for,
            "freedOldStoreBytes": self.freed,
            "newFilesBytes": self.growth,
            "largestLogBytes": max([self.log_bytes, *(
                size for one in runs for path, size in
                one.get("logs", {}).items() if path.endswith("-wal"))]),
            "readBytes": {
                "jsonl": sum(one.get("readPlain", 0) for one in runs),
                "zst": sum(one.get("readZst", 0) for one in runs)},
            "refusedOpens": sum(one.get("denied", 0) for one in runs),
            "locks": self.locks(runs)}

    def locks(self, runs) -> "list[dict]":
        merged: dict = {}
        for one in runs:
            for path, kind, times, longest, total, ended in one.get(
                    "locks", ()):
                if not path.startswith(str(self.data) + os.sep):
                    continue
                name = os.path.basename(path)
                lock = merged.setdefault((name, kind), {
                    "lock": name, "kind": {"x": "exclusive", "s": "shared",
                                           "w": "SQLite write"}[kind],
                    "times": 0, "longestSeconds": 0.0, "totalSeconds": 0.0,
                    "endedAt": None, "judged": kind != "s" and (
                        name in STORE_LOCKS or name.startswith("transcripts-")
                        and not name.endswith(".owner.lock"))})
                lock["times"] += times
                lock["totalSeconds"] = round(lock["totalSeconds"] + total, 4)
                if longest > lock["longestSeconds"]:
                    lock["longestSeconds"] = round(longest, 4)
                    lock["endedAt"] = round(ended - self.began, 2)
        return sorted(merged.values(), key=lambda one: -one["longestSeconds"])


# --- the run -----------------------------------------------------------------------

class Run:
    def __init__(self, args):
        self.mode, self.args = args.mode, args
        self.out = pathlib.Path(os.path.realpath(args.out))
        self.root = pathlib.Path(os.path.realpath(args.clone))
        self.tree = pathlib.Path(os.path.realpath(args.tree))
        self.dylib = pathlib.Path(args.dylib).resolve()
        self.writer = pathlib.Path(os.path.realpath(args.writer))
        self.python = args.python
        self.invalid: list[str] = []
        self.checks: list[dict] = []
        self.result: dict = {"mode": self.mode, "tag": args.tag, "phases": {}}
        self.watched: list[int] = []
        self.deadline = time.monotonic() + args.deadline
        for one in (self.out, self.root, self.writer):
            refuse_live(one)
        self.source = Source(args.source, args.data)
        self.unreadable = None
        if args.unreadable:
            self.unreadable = pathlib.Path(os.path.realpath(args.unreadable))
            if not self.unreadable.is_file() or not any(
                    root in self.unreadable.parents for root in
                    (*self.source.claude, *self.source.codex)):
                raise Invalid("--unreadable names no transcript of the source")

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise Invalid(f"not done after {self.args.deadline} s")

    def check(self, name: str, what: str, value, limit, unit: str = "") -> None:
        kept = value <= limit
        self.checks.append({"id": name, "what": what, "value": value,
                            "limit": limit, "unit": unit, "pass": kept})

    # -- preparing ---------------------------------------------------------------

    def environment(self, codex=None) -> dict:
        """Everything the product may see. Nothing is inherited but the token
        that finds the processes of this run again."""
        home = self.out / "home"
        temporary = self.out / "tmp"
        for one in (home, temporary):
            one.mkdir(exist_ok=True)
        env = {key: os.environ[key] for key in (
            "WA_RUN_TOKEN", "WA_PEER_PERIOD_S", "LANG")
            if key in os.environ}
        codex = self.source.codex if codex is None else codex
        return {**env,
                # Nothing leaves this machine, whatever sign-in a copy holds.
                "https_proxy": "http://127.0.0.1:9",
                "http_proxy": "http://127.0.0.1:9", "no_proxy": "127.0.0.1",
                "PATH": f"{self.stand_ins()}:/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": str(home), "TMPDIR": f"{temporary}/",
                "CCTALLY_DATA_DIR": str(self.root / "data"),
                "CLAUDE_CONFIG_DIR": ",".join(map(str, (
                    *self.source.claude, self.writer / "scratch" / "claude"))),
                "CODEX_HOME": ",".join(map(str, (
                    *codex, self.writer / "scratch" / "codex"))),
                "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
                "CCTALLY_DISABLE_TELEMETRY": "1",
                "CCTALLY_DISABLE_UPDATE_CHECK": "1",
                "CCTALLY_DISABLE_PRICING_UPDATES": "1",
                # A cold start would compile the program into the counter.
                "PYTHONPYCACHEPREFIX": str(self.out / "pycache"),
                "TZ": "Etc/UTC"}

    def stand_ins(self) -> pathlib.Path:
        """Programs that fail in the place of those that a measured copy must
        not reach: the keychain has the operator's real sign-in, whatever HOME
        says, and with it a dashboard asks for live usage. What npm and brew
        write could not be counted."""
        folder = self.out / "bin"
        folder.mkdir(exist_ok=True)
        for name in STAND_INS:
            path = folder / name
            if not path.exists():
                path.write_text("#!/bin/sh\nexit 1\n")
                path.chmod(0o755)
        return folder

    def clone(self, origin: pathlib.Path, target: pathlib.Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        done = subprocess.run(["cp", "-cRp", str(origin), str(target)],
                              capture_output=True, text=True)
        if done.returncode:
            raise Invalid("the copy could not be cloned; the source and the "
                          f"scratch folder must be on one APFS volume: "
                          f"{done.stderr.strip()[:300]}")

    def prepare(self) -> None:
        self.inventory = self.source.inventory()
        if not (self.source.data / "cache.db").is_file():
            raise Invalid("the data folder has no cache.db")
        if any(path.endswith(".zst") for path in self.inventory) and (
                subprocess.run([self.python, "-c", DECODER],
                               capture_output=True).returncode):
            raise Invalid("this Python cannot read the compressed rollouts of "
                          "the source, so another outcome would be measured; "
                          "set WA_PYTHON to 3.14 or later")
        old = self.source.data / "conversations.db"
        if self.mode == "migrate" and not old.is_file():
            raise Invalid("the data folder has no conversations.db of an older "
                          "version, so there is nothing to migrate")
        if self.mode in ("rebuild", "moved-root", "steady") and not (
                self.source.data / "transcripts-active.json").is_file():
            raise Invalid("the data folder has no transcript index yet; give "
                          "the folder that a migrate run left with --data")
        self.clone(self.source.data, self.root / "data")
        # On the clone: even a reader leaves two files beside a database.
        self.result["source"] = self.source.check_places(
            self.root / "data" / "cache.db")
        self.set_retention()
        import workload

        if not (self.writer / "scratch").is_dir():
            workload.seed_scratch(self.writer)
        self.start_window = self.cutoff()

    def set_retention(self) -> None:
        path = self.root / "data" / "config.json"
        config = json.loads(path.read_text()) if path.is_file() else {}
        kept = config.setdefault("conversation", {})
        if self.args.retention_days is not None:
            kept["retention_days"] = self.args.retention_days
        # The default of the product, said aloud.
        self.days = kept.setdefault("retention_days", 90)
        path.write_text(json.dumps(config))
        self.result["retentionDays"] = self.days

    def cutoff(self) -> str | None:
        if not self.days:
            return None
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(
            days=self.days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def settle(self, *args, options=()) -> None:
        """Bring the copy up to date before anything is judged."""
        with Phase(self, "before", self.root / "data",
                   self.environment()) as phase:
            for _ in range(MAX_ROUNDS):
                code = phase.cctally("cache-sync", *args, options=options)
                if code:
                    raise Invalid(f"the copy could not be brought up to date "
                                  f"(exit {code}; before.log)")
                phase.wait_for_children()
                if options or not self.outstanding(self.root / "data"):
                    break
            else:
                raise Invalid("the copy never came to rest")
        self.phase(phase)

    def phase(self, phase: Phase) -> dict:
        measured = phase.measured()
        self.result["phases"][phase.name] = measured
        say(f"{phase.name}: wrote {mib(measured['writtenBytes'])} in "
            f"{measured['processes']} process(es), "
            f"{mib(measured['transcriptBytes'])} of it for transcripts, "
            f"{measured['seconds']} s")
        return measured

    @staticmethod
    def outstanding(data: pathlib.Path) -> "list[str]":
        """What a later visit still has to do, from the stores alone."""
        left = []
        conn = sqlite3.connect(f"{(data / 'cache.db').as_uri()}?mode=ro",
                               uri=True)
        try:
            tables = {name for name, in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'")}
            if "codex_prune_debt" in tables and conn.execute(
                    "SELECT 1 FROM codex_prune_debt LIMIT 1").fetchone():
                left.append("rows of removed rollouts")
        finally:
            conn.close()
        pointer = data / "transcripts-active.json"
        active = (_compare.active_indexes(data) if pointer.exists() else {})
        for provider in _compare.PROVIDERS:
            if provider not in active:
                left.append(f"no {provider} index")
                continue
            for path in data.glob(f"transcripts-{provider}-*.db"):
                if path.name != active[provider].name:
                    left.append(f"another {provider} generation")
            conn = _compare._read_only(active[provider])
            try:
                if provider == "claude" and not conn.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name = "
                        "'idx_record_turn_key'").fetchone():
                    left.append("the index of turn keys")
                if conn.execute("SELECT 1 FROM conversation WHERE hidden = 0 "
                                "AND derive_pending = 1 LIMIT 1").fetchone():
                    left.append(f"{provider} conversations to derive")
            finally:
                conn.close()
        return left

    # -- the parts -----------------------------------------------------------------

    def go(self) -> None:
        self.prepare()
        getattr(self, self.mode.replace("-", "_"))()
        if self.inventory != self.source.inventory():
            self.invalid.append("the source changed during the run")

    def migrate(self) -> None:
        old = self.root / "data" / "conversations.db"
        self.settle(options=("--without-transcripts",))
        log = old.with_name("conversations.db-wal")
        log_before = log.stat().st_size if log.exists() else 0
        measured = self.filled("migrate", "cache-sync")
        store = self.compared()
        files = measured["submittedBytesByFamily"]
        extra = store["unsuppliedBytes"]
        self.judge_store()
        self.check("P3", "writes of the migration for transcripts",
                   measured["transcriptBytes"],
                   WRITE_FACTOR * store["storeBytes"] + extra, "bytes")
        # Both sides as the disk holds them, in whole blocks.
        self.check("P3", "extra disk", measured["extraDiskBytes"],
                   store["storeBytes"] + store["unusedInBlocksBytes"] + extra,
                   "bytes")
        self.check("P3", "bytes written into the old store beyond emptying "
                   "its log", files.get("old store", 0)
                   + files.get("old store log", 0), log_before + 65536, "bytes")
        self.judge_filled(measured)

    def rebuild(self) -> None:
        self.settle()
        measured = self.filled("rebuild", "cache-sync", "--rebuild")
        store = self.compared()
        self.judge_store()
        self.check("P2", "writes of the rebuild for transcripts",
                   measured["transcriptBytes"],
                   WRITE_FACTOR * store["storeBytes"], "bytes")
        self.judge_filled(measured)

    def filled(self, name: str, *command: str) -> dict:
        """The measured command with a second writer beside it, one kill where
        it is asked for, and a last visit for what the second one added."""
        stop = self.out / "stop-peer"
        data = self.root / "data"
        with Phase(self, name, data, self.environment()) as phase:
            peer = phase.start("second writer", str(
                HERE / "transcripts_driver.py"), "peer", str(self.tree),
                str(self.writer), str(stop))
            self.watched = [peer.pid]
            while not any(row["ev"] == "peer" for row in phase.marks()):
                if peer.poll() is not None:
                    raise Invalid("the second writer ended at once "
                                  f"({name}.log)")
                self.check_time()
                time.sleep(0.05)
            if self.args.kill_after:
                self.killed(phase, command)
            else:
                self.ended(phase, phase.cctally(*command))
            stop.touch()
            if phase.wait(peer):
                self.invalid.append(f"the second writer failed ({name}.log)")
            self.ended(phase, phase.cctally("cache-sync",
                                            role="cache-sync at the end"))
        self.watched = []
        if left := self.outstanding(data):
            self.invalid.append("not finished: " + ", ".join(left))
        measured = self.phase(phase)
        self.judge_peer(phase, measured)
        if self.unreadable and not measured["refusedOpens"]:
            self.invalid.append("nothing ever tried to open the file that "
                                "was to be unreadable")
        return measured

    def ended(self, phase: Phase, code: int) -> None:
        """A file that cannot be read is told by an exit code of its own."""
        if code and not (self.unreadable and code in (1, 3)):
            raise Invalid(f"the command ended with {code} ({phase.name}.log)")

    def killed(self, phase: Phase, command) -> None:
        data = self.root / "data"
        code = phase.cctally(*command, options=(
            "--kill-after", str(self.args.kill_after)))
        if code != -signal.SIGSTOP:
            raise Invalid(f"there were fewer than {self.args.kill_after} "
                          f"batches (exit {code}); nothing was killed")
        before = committed(data, unpublished=True)
        phase.kill_stopped(phase.processes[-1], " ".join(command))
        say(f"{phase.name}: killed after {self.args.kill_after} batches with "
            f"{sum(map(len, before.values())):,} committed records")
        self.ended(phase, phase.cctally(
            *command, role=f"restart of {' '.join(command)}"))
        again, gone = inserted_again(before, committed(data))
        self.result["killed"] = {
            "afterBatches": self.args.kill_after,
            "committedRecords": sum(map(len, before.values())),
            "insertedAgain": again, "goneRecords": gone,
            "committedOriginalBytes": sum(
                size for one in before.values() for _, size in one.values()),
        }
        self.check("P4", "committed records inserted again after the kill",
                   again, 0, "records")

    def compared(self, codex=None, only=_compare.PROVIDERS) -> dict:
        roots = {"claude": [*self.source.claude,
                            self.writer / "scratch" / "claude"],
                 "codex": [*(self.source.codex if codex is None else codex),
                           self.writer / "scratch" / "codex"]}
        say("comparing every record with the originals")
        read, told = 0, time.monotonic()

        def progress(size: int) -> None:
            nonlocal read, told
            read += size
            self.check_time()
            if time.monotonic() - told >= 30:
                told = time.monotonic()
                say(f"compared {mib(read)}")

        try:
            found = _compare.compare(
                self.root / "data", self.tree,
                {name: [str(one) for one in paths]
                 for name, paths in roots.items()},
                unreadable=[self.unreadable] if self.unreadable else [],
                cutoffs=(self.start_window, self.cutoff()), only=only,
                progress=progress)
        except _compare.NoDecoder as exc:
            raise Invalid(str(exc)) from exc
        # Paths stay out of what is shown and handed on.
        (self.out / "places.json").write_text(json.dumps(
            {key: found.pop(key) for key in ("places", "listedPlaces")}))
        listed = collections.Counter(
            (one["provider"], one["reason"]) for one in found.pop("listed"))
        found["listed"] = [{"provider": provider, "reason": reason, "files": n}
                           for (provider, reason), n in sorted(listed.items())]
        self.result["comparison"] = found
        self.check("comparison", "differences from the originals",
                   sum(one.get("problems", 0)
                       for one in found["providers"].values())
                   or len(found["problems"]), 0)
        return found["store"]

    # -- judging ---------------------------------------------------------------------

    def judge_store(self) -> None:
        found = self.result["comparison"]
        store = found["store"]["storeBytes"]
        retained = sum(one.get("retainedBytes", 0)
                       for one in found["providers"].values())
        if not retained:
            self.invalid.append("no transcript lies inside the window")
            return
        self.result["storeShare"] = {
            name: round(one["indexBytes"] / one["retainedBytes"], 4)
            for name, one in found["providers"].items()
            if one.get("retainedBytes")}
        self.check("P1", "store / retained transcript bytes",
                   round(store / retained, 4), STORE_SHARE)

    def judge_filled(self, measured: dict) -> None:
        for lock in measured["locks"]:
            if lock["judged"]:
                self.check("P4", f"longest hold of {lock['lock']} "
                           f"({lock['kind']})", lock["longestSeconds"],
                           HOLD_SECONDS, "s")
        self.check("P4", "largest write-ahead log", measured["largestLogBytes"],
                   LOG_BYTES, "bytes")
        judged = {lock["lock"] for lock in measured["locks"] if lock["judged"]}
        for name in STORE_LOCKS[:2]:
            if name not in judged:
                self.invalid.append(f"no hold of {name} was seen")
        if not any(name.startswith("transcripts-") for name in judged):
            self.invalid.append("no write lock of an index was seen")

    def judge_peer(self, phase: Phase, measured: dict) -> None:
        """The second process has to have written while the first one did."""
        windows = phase.windows()
        rows = [row for row in phase.marks() if row["ev"] == "peer"]
        beside = [row for row in rows if any(
            begin - 1 <= row["t"] <= end + 1 for begin, end, *_ in windows)]
        if not beside:
            self.invalid.append("the second process did not write beside the "
                                "measured one")
        measured["secondWriter"] = {
            "visits": len(rows), "beside": len(beside), **{
                provider: {
                    "states": dict(collections.Counter(
                        row[provider]["transcripts"] for row in rows)),
                    "longestTranscriptSeconds": max(
                        row[provider]["transcriptSeconds"] for row in rows),
                    "longestAccountingSeconds": max(
                        row[provider]["accountingSeconds"] for row in rows)}
                for provider in _compare.PROVIDERS}}

    # -- another CODEX_HOME ------------------------------------------------------------

    def moved_root(self) -> None:
        self.settle()
        data = self.root / "data"
        other = self.root / "rebuilt"
        self.clone(data, other)
        moved = []
        for number, root in enumerate(self.source.codex):
            moved.append(self.root / "moved" / f"codex-{number}")
            self.clone(root, moved[-1])
        with self.source.without_codex(self.out / "away.tsv"), Phase(
                self, "moved-root", data,
                self.environment(codex=moved)) as phase:
            first = phase.cctally("cache-sync", "--source", "codex",
                                  role="cache-sync of the new root")
            if first:
                raise Invalid(f"reading the new root ended with {first}")
            seen = None
            for _ in range(MAX_ROUNDS):
                phase.wait_for_children()
                now = self.state(data)
                if not self.outstanding(data) and now == seen:
                    break
                seen = now
                if phase.cctally("cache-sync", "--source", "codex",
                                 role="cache-sync afterwards"):
                    raise Invalid("a visit after the new root failed")
            else:
                raise Invalid("work was still outstanding after "
                              f"{MAX_ROUNDS} visits")
        measured = self.phase(phase)
        ends = [life.ended for life in phase.lives
                if life.role == "cache-sync of the new root"]
        new = sum(life.written for life in phase.lives
                  if life.role == "cache-sync of the new root") + sum(
                      size for at, size in phase.flushed if at <= ends[0])
        env = {**self.environment(), "CCTALLY_DATA_DIR": str(other)}
        with Phase(self, "rebuild-beside", other, env) as beside:
            code = beside.cctally("cache-sync", "--rebuild", "--source",
                                  "codex")
            if code:
                raise Invalid(f"the rebuild to compare with ended with {code}")
        limit = self.phase(beside)["writtenBytes"]
        measured["newRootBytes"] = new
        measured["afterwardsBytes"] = measured["writtenBytes"] - new
        self.check("P6", "writes of the new root and of what follows for the "
                   "old one", measured["writtenBytes"], limit, "bytes")
        self.compared(codex=moved, only=("codex",))

    @staticmethod
    def state(data: pathlib.Path) -> dict:
        """What a visit without anything to do leaves as it is."""
        found = {}
        for name, path, tables in (
                ("cache", data / "cache.db", (
                    "codex_session_files", "codex_session_entries")),
                *((provider, path, ("file", "record", "conversation"))
                  for provider, path in _compare.active_indexes(data).items())):
            conn = _compare._read_only(path)
            try:
                for table in tables:
                    found[name, table] = conn.execute(
                        f"SELECT count(*), max(rowid) FROM {table}").fetchone()
            finally:
                conn.close()
            found[name] = path.name
        return found

    # -- steady use ----------------------------------------------------------------------

    def steady(self) -> None:
        import workload

        self.settle()
        data, args = self.root / "data", self.args
        before = _compare.active_indexes(data)
        hidden = hidden_conversations(before)
        with Phase(self, "steady", data, self.environment()) as phase:
            dashboard = phase.start(
                "dashboard", str(self.tree / "bin" / "cctally"), "dashboard",
                "--host", "127.0.0.1", "--port", str(args.port), "--no-browser")
            warm = time.monotonic() + args.warm
            answered = False
            while time.monotonic() < warm or not answered:
                self.check_time()
                if dashboard.poll() is not None:
                    raise Invalid("the dashboard ended (steady.log)")
                self.watched = phase.children()
                if not answered:
                    answered = _get(args.port, "/api/conversations?limit=1")[
                        0] == 200
                time.sleep(0.5)
            settling = self.at_rest(phase, dashboard)
            say(f"steady: appending for {args.measure} s")
            wrote: dict = {}
            adding = threading.Thread(target=lambda: wrote.update(
                workload.append(self.writer, args.measure + 5, 100,
                                scratch=True)))
            begin = time.time()
            adding.start()
            while adding.is_alive():
                self.check_time()
                self.watched = phase.children()
                time.sleep(0.5)
            end = begin + args.measure
            if dashboard.poll() is not None:
                raise Invalid("the dashboard ended (steady.log)")
            waited = self.until_visible(args.port, data)
            for pid in phase.children():
                self.stop_and_read(phase, pid, dashboard)
        self.watched = []
        measured = self.phase(phase)
        after = _compare.active_indexes(data)
        steps = write_steps(phase)
        minute, five = worst_window(steps, begin, end, 60), worst_window(
            steps, begin, end, min(300, args.measure))
        measured.update({
            "settling": settling,
            "measuredSeconds": args.measure, "appendedBytes": wrote["bytes"],
            "windowBytes": sum(size for at, size in steps
                               if begin <= at <= end),
            "worstMinuteBytes": minute,
            "worstFiveMinutesPerMinute": round(
                five / (min(300, args.measure) / 60)),
            "secondsUntilVisible": waited,
            "newGeneration": [name for name in after
                              if after[name] != before.get(name)],
            "conversationsExpired": hidden_conversations(after) - hidden})
        if measured["newGeneration"] or measured["conversationsExpired"]:
            say("steady: a compaction or an expiry lies in this run; read its "
                "minutes apart")
        self.check("P5", "worst minute", minute, MINUTE_BYTES, "bytes")
        if args.measure >= 300:  # a shorter run has no five minutes
            self.check("P5", "average of the worst five minutes",
                       measured["worstFiveMinutesPerMinute"],
                       AVERAGE_MINUTE_BYTES, "bytes")
        self.check("P5", "appended lines that are not visible",
                   0 if waited is not None else 1, 0)
        self.compared()

    def at_rest(self, phase: Phase, dashboard) -> dict:
        """Wait until nothing is written for ``--quiet`` seconds. What a
        dashboard has to do once, after a rebuild for example, is not steady
        use; how long it took and what it wrote is reported apart."""
        def total() -> int:
            return (sum(max((one for _, one in list(rows)), default=0)
                        for rows in list(phase.samples.values()))
                    + sum(size for _, size in list(phase.flushed)))

        began = quiet = time.monotonic()
        last = total()
        while time.monotonic() - quiet < self.args.quiet:
            self.check_time()
            if dashboard.poll() is not None:
                raise Invalid("the dashboard ended (steady.log)")
            if time.monotonic() - began > REST_LIMIT_SECONDS:
                raise Invalid("the dashboard did not come to rest in "
                              f"{REST_LIMIT_SECONDS} s")
            self.watched = phase.children()
            time.sleep(0.5)
            if (now := total()) - last > REST_BYTES:
                last, quiet = now, time.monotonic()
        seconds = round(quiet - began, 1)
        say(f"steady: at rest after {seconds} s more; written {mib(last)}")
        return {"secondsAfterWarm": seconds, "bytesBefore": last}

    def stop_and_read(self, phase: Phase, pid: int, dashboard) -> None:
        role = "dashboard" if pid == dashboard.pid else "a worker"
        try:
            os.kill(pid, signal.SIGSTOP)
        except ProcessLookupError:
            return
        time.sleep(0.2)
        phase.flush()
        reading = rusage.sample(pid)
        if reading["rc"] == 0:
            phase.stopped.append({**reading, "role": role})
        os.kill(pid, signal.SIGKILL)
        if pid == dashboard.pid:
            dashboard.wait()

    def until_visible(self, port: int, data: pathlib.Path) -> float | None:
        """Every appended line is a record of the index, and the reader shows
        the last one."""
        import workload

        began = time.monotonic()
        claude = str(workload._claude_target(self.writer, True))
        codex = str(workload._codex_target(self.writer, True)[0])
        wanted = {"claude": (claude, _last(claude, "claude")),
                  "codex": (codex, _last(codex, "codex"))}
        last = json.loads(pathlib.Path(claude).read_bytes().splitlines()[-1])
        while time.monotonic() - began < 180:
            indexes = _compare.active_indexes(data)
            there = all(_has(indexes[name], path, offset)
                        for name, (path, offset) in wanted.items())
            if there:
                code, body = _get(port, "/api/conversation/"
                                  f"{last['sessionId']}?tail=1&limit=5")
                if code == 200 and last["uuid"].encode() in body:
                    return round(time.monotonic() - began, 1)
            time.sleep(1)
        return None

    # -- speed ---------------------------------------------------------------------------

    def speed(self) -> None:
        """How long opening and searching take, over HTTP alone, so that an
        older version on its own data is timed in the same way."""
        port, times = self.args.port, {}
        with Phase(self, "speed", self.root / "data",
                   self.environment()) as phase:
            def serve():
                process = phase.start(
                    "dashboard", str(self.tree / "bin" / "cctally"),
                    "dashboard", "--host", "127.0.0.1", "--port", str(port),
                    "--no-browser", "--no-sync")
                until = time.monotonic() + 300
                while _get(port, "/api/conversations?limit=1")[0] != 200:
                    if process.poll() is not None or time.monotonic() > until:
                        raise Invalid("the dashboard did not answer (speed.log)")
                    time.sleep(0.2)
                return process

            def end(process):
                self.stop_and_read(phase, process.pid, process)

            process = serve()
            sizes = _conversations(port)
            end(process)
            if not sizes:
                raise Invalid("the list shows no conversation")
            order = sorted(sizes, key=sizes.get)
            around = order[max(0, int(len(order) * 0.9) - 5):][:10]
            process = serve()
            times["largest"] = _timed(port, _detail(order[-1]))
            times["p90"] = [_timed(port, _detail(key)) for key in around]
            times["search"] = [
                _timed(port, "/api/conversation/search?limit=50&q="
                       + urllib.parse.quote(word))
                for word in self.args.words for _ in range(2)]
            end(process)
        self.phase(phase)
        self.result["speed"] = {
            "conversations": len(sizes), "largestItems": sizes[order[-1]],
            "largestSeconds": times["largest"],
            "p90Seconds": max(times["p90"]),
            "searchSeconds": sorted(times["search"])}
        self.check("P7", "opening the largest conversation", times["largest"],
                   OPEN_LARGEST_SECONDS, "s")
        self.check("P7", "opening a conversation of the p90 size",
                   max(times["p90"]), OPEN_P90_SECONDS, "s")


# --- parts of the judgement that need no process --------------------------------------

def committed(data: pathlib.Path, *, unpublished: bool = False
              ) -> "dict[str, dict]":
    """Every record that is committed in the newest generation of each
    provider: its place to its id and its length. With ``unpublished`` only
    where that one is still being filled: a kill does not begin a published one
    anew, and that one goes when the new one takes its place."""
    found = {}
    pointer = data / "transcripts-active.json"
    active = (set(_compare.active_indexes(data).values())
              if pointer.exists() else set())
    for provider in _compare.PROVIDERS:
        paths = sorted(data.glob(f"transcripts-{provider}-*.db"),
                       key=lambda path: int(path.stem.rsplit("-", 1)[1]))
        if not paths or unpublished and paths[-1] in active:
            continue
        conn = _compare._read_only(paths[-1])
        try:
            found[f"{provider} {paths[-1].stem}"] = {
                (path, kept, offset): (number, size)
                for path, kept, offset, number, size in conn.execute(
                    "SELECT f.path, f.kept_source, r.offset, r.id, r.length "
                    "FROM record r JOIN file f ON f.id = r.file_id")}
        finally:
            conn.close()
    return found


def inserted_again(before: "dict[str, dict]", after: "dict[str, dict]"
                   ) -> "tuple[int, int]":
    """How many records of ``before`` have another id now, and how many are
    not there. A generation that was begun anew has none of them, and its
    records are the same ones again: ids are never used twice in a file."""
    again = gone = 0
    for name, places in before.items():
        now = after.get(name)
        if now is None:
            again += len(places)
            continue
        for place, (number, _) in places.items():
            if place not in now:
                gone += 1
            elif now[place][0] != number:
                again += 1
    return again, gone


def hidden_conversations(indexes) -> int:
    total = 0
    for path in indexes.values():
        conn = _compare._read_only(path)
        try:
            total += conn.execute("SELECT count(*) FROM conversation "
                                  "WHERE hidden = 1").fetchone()[0]
        finally:
            conn.close()
    return total


def write_steps(phase: Phase) -> "list[tuple[float, int]]":
    """When how much was written, over every process of the phase."""
    steps = list(phase.flushed)
    for life in phase.lives:
        last = 0
        series = [(at, total) for at, total in phase.samples.get(life.pid, ())
                  if life.began <= at <= (life.ended or at)]
        series.append((life.ended or phase.ended, life.written or 0))
        for at, total in series:
            if total > last:
                steps.append((at, total - last))
                last = total
    return sorted(steps)


def worst_window(steps, begin: float, end: float, seconds: float) -> int:
    """The most that any window of this length inside the interval holds. A
    step counts whole at the time it was seen, and both ends belong to the
    window, so this is never too small."""
    inside = [(at, size) for at, size in steps if begin <= at <= end]
    worst = total = first = 0
    for at, size in inside:
        total += size
        while inside[first][0] < at - seconds - 2 * SAMPLE_SECONDS:
            total -= inside[first][1]
            first += 1
        worst = max(worst, total)
    return worst


def _last(path: str, provider: str) -> int:
    return max(line.offset for line in _compare.records(provider, path))


def _has(index: pathlib.Path, path: str, offset: int) -> bool:
    conn = _compare._read_only(index)
    try:
        return conn.execute(
            "SELECT 1 FROM record r JOIN file f ON f.id = r.file_id "
            "WHERE f.path = ? AND r.offset = ?", (path, offset)
        ).fetchone() is not None
    finally:
        conn.close()


def _get(port: int, path: str) -> "tuple[int | None, bytes]":
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.request("GET", path)
        answer = conn.getresponse()
        return answer.status, answer.read()
    except OSError:
        return None, b""
    finally:
        conn.close()


def _timed(port: int, path: str) -> float:
    began = time.monotonic()
    code, _ = _get(port, path)
    if code != 200:
        raise Invalid(f"a request was answered with {code}")
    return round(time.monotonic() - began, 3)


def _detail(key: str) -> str:
    return "/api/conversation/" + urllib.parse.quote(key, safe="")


def _conversations(port: int) -> "dict[str, int]":
    """Every conversation of the list with its number of items."""
    found: dict[str, int] = {}
    for source in ("", "&source=codex"):
        at = 0
        while at is not None:
            code, body = _get(port, "/api/conversations?limit=200"
                              f"&offset={at}{source}")
            if code != 200:
                break
            answer = json.loads(body)
            for row in answer.get("conversations", ()):
                key = row.get("session_id") or row.get("conversation_key")
                if key:
                    found[key] = (row.get("msg_count") or row.get("item_count")
                                  or 0)
            page = answer.get("page") or {}
            at = page.get("next_offset") if page.get("has_more") else None
    return found


# --- the command ------------------------------------------------------------------------

def report(run: "Run | None", result: dict, checks, invalid) -> int:
    print()
    for one in checks:
        value, limit = one["value"], one["limit"]
        if one["unit"] == "bytes":
            value, limit = mib(value), mib(limit)
        print(f"{'pass' if one['pass'] else 'FAIL'}  {one['id']}  "
              f"{one['what']}: {value} (limit {limit}"
              f"{' ' + one['unit'] if one['unit'] not in ('', 'bytes') else ''})")
    for reason in invalid:
        print(f"INVALID  {reason}")
    code = 2 if invalid else 0 if all(one["pass"] for one in checks) else 1
    result.update({"checks": checks, "invalid": invalid, "verdict": {
        0: "PASS", 1: "FAIL", 2: "INVALID"}[code]})
    print(f"verdict: {result['verdict']}", flush=True)
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("source", type=pathlib.Path)
    parser.add_argument("tag")
    parser.add_argument("tree", type=pathlib.Path)
    parser.add_argument("--data", type=pathlib.Path)
    parser.add_argument("--kill-after", type=int, default=0)
    parser.add_argument("--unreadable", type=pathlib.Path)
    parser.add_argument("--retention-days", type=int)
    parser.add_argument("--port", type=int, default=8917)
    parser.add_argument("--warm", type=int, default=300)
    parser.add_argument("--quiet", type=int, default=60)
    parser.add_argument("--measure", type=int, default=300)
    parser.add_argument("--deadline", type=int, default=6 * 3600)
    parser.add_argument("--words", nargs="+",
                        default=["error", "index", "commit", "retention"])
    for name in ("out", "clone", "writer", "dylib", "python"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args(argv)
    result: dict = {"mode": args.mode, "tag": args.tag}
    checks, invalid = [], []
    run = None
    try:
        run = Run(args)
        result, checks, invalid = run.result, run.checks, run.invalid
        run.go()
    except Invalid as exc:
        invalid.append(str(exc))
    code = report(run, result, checks, invalid)
    pathlib.Path(args.out, "result.json").write_text(
        json.dumps(result, indent=1, sort_keys=True) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
