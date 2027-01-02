#!/usr/bin/env python3
"""What an older cctally does to the transcript indexes (#945 M3).

An older version knows only `conversations.db` and would build it again from
nothing: hours of work and, on a large history, tens of GB. It has to be
refused, by a message about that store, and may change no file of the new one.

This starts every exported older tree on a copy of a prepared data folder, has
it read, rebuild and run a `db` command, and judges the exit code, the message
and the files. The data folder is prepared in three states:

    fenced    the first step of the takeover is done: the old store has its new
              name, and nothing was imported yet
    imported  the last step is done: the old store is gone
    new       this version made the data folder

The first tree also writes the old store of the first two states, so that it
is one an older version really left. All files are synthetic and below one new
scratch folder. Run it through the remote wrapper, never on the development
machine, on trees that were exported from their tags:

    bin/cctally-test-remote bash -c '
      cd "$CCTALLY_RUNNER_RUN_DIR" && trees=()
      for tag in v1.77.0 v1.83.1 v1.130.0; do
        mkdir -p "old/$tag" && git -C "$OLDPWD" archive "$tag" bin | tar -x -C "old/$tag"
        trees+=("old/$tag")
      done
      python3 "$OLDPWD/bench/transcripts/older_versions.py" --tree "${trees[@]}"'

It prints one JSON line per command and exits 1 when one of them was not
refused as it should be.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
STATES = ("fenced", "imported", "new")
#: ``read`` may answer with exit 0 and a message where it always did so.
COMMANDS = {
    "read": ("transcript", "search", "synthetic"),
    "sync": ("cache-sync", "--source", "all"),
    "rebuild": ("cache-sync", "--source", "all", "--rebuild"),
    "db": ("db", "vacuum", "--db", "conversations"),
}
MUST_FAIL = ("read", "rebuild", "db")
#: How the refusals name the store. Up to v1.83.1 they carry SQLite's own words
#: for a folder; the command names the store then.
REFUSALS = ("conversations.db", "transcript DB", "transcript store",
            "Error: unable to open database file")
SESSION = "00000000-0000-4000-8000-000000000945"


def write_sources(home: pathlib.Path) -> None:
    """One Claude transcript and one Codex rollout, all made up."""
    project = home / ".claude" / "projects" / "-synthetic"
    project.mkdir(parents=True)
    lines = [{
        "type": role, "uuid": f"u-{number}", "sessionId": SESSION,
        "timestamp": f"2026-07-01T00:00:0{number}.000Z", "cwd": "/synthetic",
        "message": {"role": role, "content": f"synthetic line {number}"},
    } for number, role in enumerate(("user", "assistant", "user"))]
    (project / f"{SESSION}.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines))
    day = home / ".codex" / "sessions" / "2026" / "07" / "01"
    day.mkdir(parents=True)
    rollout = REPO / "tests/fixtures/codex-parity/v1/rollouts/modern-full.jsonl"
    lines = [json.loads(line) for line in rollout.read_text().splitlines()]
    for line in lines:
        # Quota readings go into stats.db, which is not what this is about.
        info = (line.get("payload") or {}).get("info") or {}
        info.pop("rate_limits", None)
        line.get("payload", {}).pop("rate_limits", None)
    (day / f"rollout-2026-07-01T00-00-00-{SESSION}.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines))


def environment(home: pathlib.Path, data: pathlib.Path) -> dict[str, str]:
    return {
        **{name: value for name, value in os.environ.items()
           if not name.startswith(("CCTALLY_", "CLAUDE", "CODEX"))},
        "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CODEX_HOME": str(home / ".codex"), "CCTALLY_DATA_DIR": str(data),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1", "TZ": "Etc/UTC",
    }


def run(tree: pathlib.Path, env: dict[str, str], *args: str):
    return subprocess.run(
        [sys.executable, str(tree / "bin" / "cctally"), *args],
        env=env, capture_output=True, text=True, timeout=300)


def expect_ok(done, what: str) -> None:
    if done.returncode:
        raise SystemExit(f"could not prepare: {what}: exit {done.returncode}\n"
                         f"{done.stdout}{done.stderr}")


def prepare(state: str, first: pathlib.Path, home: pathlib.Path,
            data: pathlib.Path) -> None:
    env = environment(home, data)
    if state != "new":
        expect_ok(run(first, env, "cache-sync", "--source", "all"),
                  f"the store of {first.name}")
        if not (data / "conversations.db").is_file():
            raise SystemExit(f"{first.name} left no conversations.db")
    if state == "fenced":
        fence = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
                 "from _script_loader import load_script_module\n"
                 "load_script_module()\n"
                 "import _cctally_transcript_migration as migration\n"
                 "assert migration.prepare_store().state == 'ready'\n")
        expect_ok(subprocess.run(
            [sys.executable, "-c", fence, str(REPO / "bin"),
             str(REPO / "tests")],
            env=env, capture_output=True, text=True, timeout=300), state)
    else:
        for _ in range(3):
            expect_ok(run(REPO, env, "cache-sync", "--source", "all"), state)
    left = sorted(path.name for path in data.glob("conversations-old-*.db"))
    if bool(left) != (state == "fenced"):
        raise SystemExit(f"not {state}: {left}")


def new_store(data: pathlib.Path) -> dict[str, str]:
    """Every file of the new store, and what is in it."""
    return {
        str(path.relative_to(data)):
            hashlib.sha256(path.read_bytes()).hexdigest()
            if path.is_file() else "folder"
        for start in ("transcripts", "conversations")
        for top in data.glob(f"{start}*")
        for path in (top, *(top.rglob("*") if top.is_dir() else ()))
        if not path.name.endswith(".lock")}


def judge(name: str, done, before: dict, after: dict) -> dict:
    said = f"{done.stdout}\n{done.stderr}"
    changed = sorted(path for path in {*before, *after}
                     if before.get(path) != after.get(path))
    line = next((text for text in said.splitlines()
                 if any(refusal in text for refusal in REFUSALS)), None)
    return {
        "command": " ".join(COMMANDS[name]), "exit": done.returncode,
        "says": line, "changed": changed,
        "ok": (line is not None and not changed and "Traceback" not in said
               and (done.returncode != 0 or name not in MUST_FAIL)),
        **({} if line else {"output": said.strip()[-600:]}),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tree", nargs="+", required=True, type=pathlib.Path,
                        help="exported trees of older versions, oldest first")
    parser.add_argument("--state", nargs="+", choices=STATES, default=STATES)
    args = parser.parse_args()
    trees = [tree.resolve() for tree in args.tree]
    for tree in trees:
        if not (tree / "bin" / "cctally").is_file():
            parser.error(f"no exported tree: {tree}")
    failed = 0
    with tempfile.TemporaryDirectory(prefix="older-versions-") as scratch:
        root = pathlib.Path(scratch)
        home = root / "home"
        write_sources(home)
        for state in args.state:
            prepared = root / state
            prepare(state, trees[0], home, prepared)
            for tree in trees:
                data = root / f"{state}-{tree.name}"
                # Before the journal an older version stops at a newer stats.db,
                # ahead of the store in question. Without one it makes its own.
                shutil.copytree(prepared, data,
                                ignore=shutil.ignore_patterns("stats.db*"))
                for name, command in COMMANDS.items():
                    before = new_store(data)
                    verdict = judge(name, run(tree, environment(home, data),
                                              *command),
                                    before, new_store(data))
                    failed += not verdict["ok"]
                    print(json.dumps({"tree": tree.name, "state": state,
                                      **verdict}), flush=True)
    print(json.dumps({"failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
