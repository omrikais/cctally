"""Self-test of `run-transcripts.sh` (#945): the whole-run mode of the
interposer, then every part on a synthetic copy, and two runs that have to be
judged invalid.

usage: run-transcripts.sh self-test TREE OLD_TREE      (macOS)

OLD_TREE is an exported older version (`git archive v1.130.0 bin | tar -x`): it
writes the store that the migrate part takes over. The transcripts are the
corpus of the tests and some generated sessions, so the shares of P1 to P3 mean
nothing here (a store of some hundred pages is mostly its schema) and may fail;
everything else has to hold. Prints how long each part took. Exit 0 and
`self-test: PASS`, or 1.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import pathlib
import random
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import transcripts  # noqa: E402

CORPUS = HERE.parents[1] / "tests" / "fixtures" / "transcripts" / "corpus"
SESSIONS, ROLLOUTS, LINES = 40, 20, 150
#: What a small store cannot keep.
SIZES = {"P1", "P2", "P3", "P6"}

fail: list[str] = []


def expect(true, what: str) -> None:
    if not true:
        fail.append(what)
        print("  not so:", what[:900], flush=True)


# --- the interposer --------------------------------------------------------------

PROBE = '''
import ctypes, fcntl, os, sqlite3, subprocess, sys, tempfile, time
folder, part = sys.argv[1], sys.argv[2]
os.chdir(folder)
if part == "child":
    open("child", "wb").write(b"c" * 5_000_000)
    os._exit(0)
lock = open("one.lock", "w")
fcntl.flock(lock, fcntl.LOCK_EX)
time.sleep(0.3)
fcntl.flock(lock, fcntl.LOCK_UN)
for mode in ("wal", "delete"):
    conn = sqlite3.connect(f"{mode}.db", isolation_level=None)
    conn.execute(f"PRAGMA journal_mode = {mode}")
    conn.execute("CREATE TABLE t(x)")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO t VALUES (zeroblob(300000))")
    time.sleep(0.2)
    conn.execute("COMMIT")
    conn.close()
try:
    open("secret.jsonl").read()
    print("readable")
except PermissionError:
    print("refused")
open("read.jsonl").read()
open("buffered", "wb").write(b"b" * 3_000_000)
subprocess.run([sys.executable, __file__, folder, "child"], check=True)
if os.fork() == 0:
    open("forked", "wb").write(b"f" * 1_000_000)
    os._exit(0)
os.wait()
subprocess.run(["/bin/ps", "-p", "1"], stdout=subprocess.DEVNULL)
'''


def interposer(folder: pathlib.Path, dylib: pathlib.Path) -> None:
    print("the interposer", flush=True)
    folder.mkdir()
    folder = folder.resolve()
    (folder / "secret.jsonl").write_text("{}\n")
    (folder / "read.jsonl").write_text("x" * 70_000)
    program = folder.parent / "probe.py"
    program.write_text(PROBE)
    prefix = folder.parent / "probe"
    process = subprocess.Popen(
        [sys.executable, str(program), str(folder), "all"], text=True,
        stdout=subprocess.PIPE, env={
            **os.environ, "WTRACE_OUT": str(prefix), "WTRACE_RUN": "1",
            "WTRACE_PERIOD": "0.1", "DYLD_INSERT_LIBRARIES": str(dylib),
            "WTRACE_DENY": str(folder / "secret.jsonl")})
    said, _ = process.communicate(timeout=60)
    expect(said.strip() == "refused", "a denied file could be opened")
    found = transcripts.lives(prefix, {process.pid: ["probe"]}, [])
    bad, asked = transcripts.without_reading(found)
    expect(not bad, f"a process without a reading: {bad}")
    expect(asked == {"ps": 1}, f"the programs that were asked: {asked}")
    expect(len([one for one in found if one.written is not None]) == 3,
           "the probe, its child and its fork are three processes")
    main = found[0].snapshot
    paths = {os.path.basename(path): size
             for path, (size, _) in main["paths"].items()}
    expect(paths.get("buffered") == 3_000_000 and "child" not in paths
           and "forked" not in paths, f"bytes at the wrong process: {paths}")
    expect(found[0].written >= 3_000_000 + 300_000,
           f"buffered bytes are missing: {found[0].written}")
    expect(sum(one.written or 0 for one in found) >= 9_300_000,
           "the children's buffered bytes are missing")
    run = main["run"]
    locks = {(os.path.basename(path), kind): longest
             for path, kind, _, longest, _, _ in run["locks"]}
    expect(0.3 <= locks.get(("one.lock", "x"), 0) < 0.6,
           f"the flock was held 0.3 s: {locks}")
    for name in ("wal.db", "delete.db"):
        expect(0.2 <= locks.get((name, "w"), 0) < 0.5,
               f"the write lock of {name} was held 0.2 s: {locks}")
    logs = {os.path.basename(path): size for path, size in run["logs"].items()}
    expect(logs.get("wal.db-wal", 0) > 300_000, f"the log's size: {logs}")
    expect(run["readPlain"] == 70_000 and run["denied"] == 1,
           f"what was read: {run['readPlain']}, refused: {run['denied']}")


# --- a copy to measure --------------------------------------------------------------

def _text(random_: random.Random, words: int) -> str:
    return " ".join(random_.choice(WORDS) + str(random_.randrange(400))
                    for _ in range(words))


WORDS = ("index", "commit", "error", "window", "record", "retention", "store",
         "offset", "reader", "lock", "session", "journal", "batch", "kernel")


def make_source(root: pathlib.Path) -> None:
    """The corpus and some generated files, as a user's folders hold them."""
    layout = json.loads((CORPUS / "layout.json").read_text())
    homes = {"claude": root / "claude" / "projects",
             "codex-a": root / "codex-a", "codex-b": root / "codex-b"}
    for path in sorted(CORPUS.rglob("*.jsonl")):
        name = path.relative_to(CORPUS).as_posix()
        home, _, rest = name.partition("/")
        target = homes[home] / rest
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        if name in layout["compressed"]:
            subprocess.run(["zstd", "-q", "--rm", str(target)], check=True)
    chance = random.Random(945)
    now = dt.datetime.now(dt.timezone.utc)

    def stamp(number: int, line: int) -> str:
        return (now - dt.timedelta(hours=number, seconds=LINES - line)
                ).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    for number in range(SESSIONS):
        session = f"00000000-0000-4000-8000-{number:012d}"
        with open(homes["claude"] / "-fake-proj" / f"{session}.jsonl",
                  "w") as fh:
            for line in range(LINES):
                asks = line % 2 == 0
                fh.write(json.dumps({
                    "type": "user" if asks else "assistant",
                    "uuid": f"{number:08d}-0000-4000-8000-{line:012d}",
                    "parentUuid": None, "sessionId": session,
                    "timestamp": stamp(number, line), "cwd": "/fake/proj",
                    "gitBranch": "main", "requestId": f"req-{number}-{line}",
                    "message": {
                        "id": f"msg-{number}-{line}",
                        "role": "user" if asks else "assistant",
                        "content": _text(chance, 60 if asks else 150),
                        **({} if asks else {
                            "model": "claude-sonnet-4-5-20250929",
                            "usage": {"input_tokens": 10, "output_tokens": 90,
                                      "cache_read_input_tokens": 0,
                                      "cache_creation_input_tokens": 0}})}})
                    + "\n")
    for number in range(ROLLOUTS):
        began = now - dt.timedelta(hours=number)
        thread = f"0198bbbb-0000-7000-8000-{number:012d}"
        folder = homes["codex-a"] / "sessions" / began.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        name = began.strftime("rollout-%Y-%m-%dT%H-%M-%S-") + thread
        rows = [{"timestamp": stamp(number, 0), "type": "session_meta",
                 "payload": {"id": thread, "session_id": thread,
                             "timestamp": stamp(number, 0), "cwd": "/fake/proj",
                             "originator": "codex_exec", "cli_version": "0.160.0",
                             "source": "exec", "thread_source": "user",
                             "model_provider": "openai"}},
                {"timestamp": stamp(number, 0), "type": "turn_context",
                 "payload": {"cwd": "/fake/proj", "model": "gpt-5"}}]
        for line in range(LINES):
            asks = line % 2 == 0
            rows.append({"timestamp": stamp(number, line),
                         "type": "response_item", "payload": {
                             "type": "message",
                             "role": "user" if asks else "assistant",
                             "content": [{
                                 "type": "input_text" if asks
                                 else "output_text",
                                 "text": _text(chance, 100)}]}})
            rows.append({"timestamp": stamp(number, line), "type": "event_msg",
                         "payload": {"type": "token_count", "info": {
                             "last_token_usage": {
                                 "input_tokens": 10, "cached_input_tokens": 0,
                                 "output_tokens": 5,
                                 "reasoning_output_tokens": 0,
                                 "total_tokens": 15},
                             "total_token_usage": {
                                 "total_tokens": 15 * (line + 1)}}}})
        (folder / f"{name}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows))


def make_old_store(root: pathlib.Path, old_tree: pathlib.Path) -> None:
    """Let an older version read it, then lose two originals."""
    data, home = root / "data", root / "home"
    data.mkdir(mode=0o700)
    home.mkdir()
    (data / "config.json").write_text(json.dumps(
        {"conversation": {"retention_days": 0}}))
    env = {**{key: os.environ[key] for key in ("PATH", "TMPDIR")},
           "HOME": str(home), "CCTALLY_DATA_DIR": str(data),
           "CLAUDE_CONFIG_DIR": str(root / "claude"),
           "CODEX_HOME": f"{root / 'codex-a'},{root / 'codex-b'}",
           "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
           "CCTALLY_DISABLE_TELEMETRY": "1", "CCTALLY_DISABLE_UPDATE_CHECK":
           "1", "CCTALLY_DISABLE_PRICING_UPDATES": "1", "TZ": "Etc/UTC"}
    for _ in range(3):
        subprocess.run([sys.executable, str(old_tree / "bin" / "cctally"),
                        "cache-sync"], env=env, check=True, timeout=600)
    until = time.monotonic() + 120
    while subprocess.run(["pgrep", "-f", str(old_tree)],
                         stdout=subprocess.DEVNULL).returncode == 0:
        if time.monotonic() > until:
            raise SystemExit("the older version's workers did not end")
        time.sleep(0.5)
    rows = sqlite3.connect(data / "conversations.db").execute(
        "SELECT (SELECT count(*) FROM conversation_messages), "
        "(SELECT count(*) FROM codex_conversation_events)").fetchone()
    expect(rows[0] > SESSIONS * LINES and rows[1] > ROLLOUTS * LINES,
           f"the older version read too little: {rows}")
    next((root / "claude").rglob("*-000000000003.jsonl")).unlink()
    next((root / "codex-a").rglob("*-000000000005.jsonl")).unlink()


# --- the parts ------------------------------------------------------------------------

def part(scratch, mode, source, tag, tree, *options, expect_code=(0, 1),
         meanwhile=None) -> dict:
    began = time.monotonic()
    env = {**os.environ, "WRITE_ATTRIBUTION_SCRATCH": str(scratch),
           "WA_PYTHON": sys.executable, "WA_INTERPOSER_TESTED": "1", "WA_PEER_PERIOD_S": "0.1"}
    process = subprocess.Popen(
        [str(HERE / "run-transcripts.sh"), mode, str(source), tag, str(tree),
         *map(str, options)], env=env)
    if meanwhile:
        threading.Thread(target=meanwhile, daemon=True).start()
    code = process.wait(timeout=1800)
    print(f"== {tag}: exit {code} after {time.monotonic() - began:.0f} s",
          flush=True)
    result = json.loads((scratch / f"run-{tag}" / "result.json").read_text())
    expect(code in expect_code, f"{tag} ended with {code}: {result['invalid']}")
    for one in result["checks"]:
        expect(one["pass"] or one["id"] in SIZES,
               f"{tag}: {one['id']} {one['what']}: {one['value']}")
    return result


def interrupted_move(scratch, source, tree, data) -> None:
    """Ctrl-C while the source's Codex homes are renamed, and a home that a
    killed run left renamed."""
    before = transcripts.Source(source, data).inventory()
    away = source / f"{transcripts.AWAY}codex-a"
    process = subprocess.Popen(
        [str(HERE / "run-transcripts.sh"), "moved-root", str(source), "stopped",
         str(tree), "--data", str(data)],
        env={**os.environ, "WRITE_ATTRIBUTION_SCRATCH": str(scratch),
             "WA_PYTHON": sys.executable, "WA_INTERPOSER_TESTED": "1"})
    while not (seen := away.exists()) and process.poll() is None:
        time.sleep(0.01)
    process.terminate()
    process.wait(timeout=120)
    expect(seen, "the old Codex home was still there when its copy was read")
    expect(transcripts.Source(source, data).inventory() == before,
           "a stopped run did not bring the Codex homes back")
    (source / "codex-a").rename(away)
    refused = part(scratch, "moved-root", source, "left", tree, "--data", data,
                   expect_code=(2,))
    away.rename(source / "codex-a")
    expect(any("rename" in one for one in refused["invalid"]),
           f"a home that was left renamed was not seen: {refused['invalid']}")


def kill_second_writer(scratch: pathlib.Path, tag: str):
    """What a crash or somebody else's `kill` does to a measured process."""
    def now():
        marks = scratch / f"run-{tag}" / "trace" / "rebuild.marks"
        while not marks.exists():
            time.sleep(0.05)
        while not (rows := [row for row in transcripts._rows(marks)
                            if row["ev"] == "peer"]):
            time.sleep(0.05)
        os.kill(rows[0]["pid"], signal.SIGKILL)
    return now


def main(argv: "list[str]") -> int:
    scratch = pathlib.Path(argv[0]).resolve() / f"selftest-{os.getpid()}"
    tree, old_tree = (pathlib.Path(one).resolve() for one in argv[1:3])
    scratch.mkdir(parents=True)
    dylib = scratch / "wtrace.dylib"
    subprocess.run(["clang", "-O2", "-dynamiclib", "-o", str(dylib),
                    str(HERE / "wtrace.c")], check=True)
    interposer(scratch / "probe", dylib)
    # The one of the older runs, once for every part.
    subprocess.run(
        [sys.executable, str(HERE / "selftest.py"), str(scratch / "older")],
        env={**os.environ, "WTRACE_TEST_PAUSE_US": "300000",
             "DYLD_INSERT_LIBRARIES": str(dylib), "WTRACE_DYLIB": str(dylib)},
        check=True, stdout=subprocess.DEVNULL)
    source = scratch / "source"
    make_source(source)
    make_old_store(source, old_tree)

    unreadable = next((source / "claude").rglob("*-000000000007.jsonl"))
    migrated = part(scratch, "migrate", source, "migrate", tree,
                    "--kill-after", 2, "--unreadable", unreadable)
    if not migrated["invalid"]:
        found = migrated["comparison"]
        expect(migrated["killed"]["committedRecords"] > 0,
               "something was committed before the kill")
        # The session, the rollout, and what of the file nobody could open.
        expect(sum(one["records"] for one in found["kept"]) >= 3 * LINES,
               f"the copies of what is lost: {found['kept']}")
        expect(found["providers"]["claude"]["unreadable"] == 1,
               "the unreadable file is listed")
        phase = migrated["phases"]["migrate"]
        expect(phase["transcriptBytes"] >= found["store"]["indexBytes"],
               "fewer bytes were written than the store has")
        expect(phase["secondWriter"]["beside"] > 0, "nobody wrote beside it")
        expect(phase["freedOldStoreBytes"] > 0,
               "the room of the deleted old store was not seen")
    data = scratch / "clone-migrate" / "data"
    days = (dt.date.today() - dt.date(2026, 7, 19)).days
    rebuilt = part(scratch, "rebuild", source, "rebuild", tree, "--data", data,
                   "--kill-after", 1, "--retention-days", days,
                   "--unreadable", unreadable)
    if not rebuilt["invalid"]:
        both = rebuilt["comparison"]["providers"].values()
        expect(sum(one.get("expiredRecords", 0) for one in both) > 0,
               "nothing of the old corpus lies outside the window")
    # As in a chain: the data folder that the part before left.
    part(scratch, "moved-root", source, "moved-root", tree, "--data",
         scratch / "clone-rebuild" / "data")
    interrupted_move(scratch, source, tree, scratch / "clone-rebuild" / "data")
    steady = part(scratch, "steady", source, "steady", tree, "--data", data,
                  "--warm", 5, "--quiet", 5, "--measure", 20)
    if not steady["invalid"]:
        measured = steady["phases"]["steady"]
        expect(measured["worstMinuteBytes"] > 0 and measured["appendedBytes"],
               "nothing was written while lines were appended")
        expect(measured["settling"]["bytesBefore"] > 0,
               "what the dashboard wrote before it came to rest is not told")
    part(scratch, "speed", source, "speed", tree, "--data", data)

    killed = part(scratch, "rebuild", source, "killed", tree, "--data", data,
                  expect_code=(2,),
                  meanwhile=kill_second_writer(scratch, "killed"))
    expect(any("no final reading of second writer" in one
               for one in killed["invalid"]),
           f"a killed process does not make a run invalid: {killed['invalid']}")
    elsewhere = scratch / "elsewhere"
    subprocess.run(["cp", "-cRp", str(source), str(elsewhere)], check=True)
    shutil.move(source / "claude", scratch / "claude-away")
    wrong = part(scratch, "migrate", elsewhere, "elsewhere", tree,
                 expect_code=(2,))
    expect(any("wrong environment" in one for one in wrong["invalid"]),
           f"a copy at another place was measured: {wrong['invalid']}")
    for one in fail:
        print("self-test: FAIL", one)
    print("self-test:", "FAIL" if fail else "PASS", flush=True)
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
