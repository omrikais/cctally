"""#945 spec §13: runs the tested tree inside a measured process
(`transcripts.py` starts it, always under the write interposer).

usage: transcripts_driver.py run TREE [--kill-after BATCHES]
                                 [--without-transcripts] -- CCTALLY_ARGS...
       transcripts_driver.py peer TREE ROOT STOP_FILE

``run`` is `bin/cctally ARGS` in this process. It notes in $WTRACE_OUT.marks
when the transcript part of `cache-sync` begins and ends, with the process's
own write counter after an fsync, so that the writes of the transcripts and of
the accounting are told apart by the clock of one counter. With
``--kill-after`` it stops itself (SIGSTOP) right after that many committed
batches; whoever started it reads its counters and kills it.
``--without-transcripts`` leaves the transcript part out: the accounting of an
older store is brought up to date before a run begins.

``peer`` is the second process that writes beside the first: it goes on adding
one line to a session and to a rollout below ROOT, and now and then a new
session, and ingests them as a dashboard does. It notes how long each visit
took and ends when STOP_FILE exists.
"""
from __future__ import annotations

import ctypes
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import signal
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rusage  # noqa: E402


def _tracer():
    lib = ctypes.CDLL(os.environ["WTRACE_DYLIB"])
    lib.wtrace_dump_to.argtypes = [ctypes.c_char_p]
    return lib


def _load(tree: pathlib.Path):
    sys.path.insert(0, str(tree / "bin"))
    loader = importlib.machinery.SourceFileLoader(
        "cctally", str(tree / "bin" / "cctally"))
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader("cctally", loader))
    sys.modules["cctally"] = module
    loader.exec_module(module)
    sys.modules["_cctally_core"].establish_script_owner()
    return module


def _written() -> dict:
    return {"dwrite": rusage.sample(os.getpid())["dwrite"]}


def _mark(event: str, **more) -> None:
    line = json.dumps({"ev": event, "t": time.time(), "pid": os.getpid(),
                       **more}) + "\n"
    with open(os.environ["WTRACE_OUT"] + ".marks", "a") as fh:
        fh.write(line)


def run(tree: pathlib.Path, args: "list[str]", *, kill_after: int = 0,
        transcripts: bool = True) -> None:
    tracer = _tracer()
    lock, batches = threading.Lock(), 0

    def window(real):
        def visit(provider, **options):
            if not transcripts:
                return True
            tracer.wtrace_flush()
            _mark("begin", provider=provider, **_written())
            try:
                return real(provider, **options)
            finally:
                tracer.wtrace_flush()
                _mark("end", provider=provider, **_written())
        return visit

    def reached(real):
        def point(name):
            nonlocal batches
            if name == "batch" and kill_after:
                with lock:
                    batches += 1
                    if batches == kill_after:
                        _mark("stop", batches=batches)
                        tracer.wtrace_dump_to(
                            f"{os.environ['WTRACE_OUT']}.{os.getpid()}.stop"
                            .encode())
                        os.kill(os.getpid(), signal.SIGSTOP)
            return real(name)
        return point

    cctally = _load(tree)
    cache = importlib.import_module("_cctally_cache")
    index = importlib.import_module("_cctally_transcript_index")
    cache._sync_transcript_index = window(cache._sync_transcript_index)
    index._reached = reached(index._reached)
    sys.argv = [str(tree / "bin" / "cctally"), *args]
    code = cctally.main(args)
    sys.stdout.flush()
    raise SystemExit(code)


def peer(tree: pathlib.Path, root: pathlib.Path, stop: pathlib.Path) -> None:
    import workload

    cctally = _load(tree)
    index = sys.modules["_cctally_transcript_index"]
    store = sys.modules["_lib_transcript_store"]
    period = float(os.environ.get("WA_PEER_PERIOD_S", "5"))
    number = 0
    while not stop.exists():
        number += 1
        added = workload.append(root, 0.01, 40, scratch=True)
        paths = {"claude": {str(workload._claude_target(root, True))},
                 "codex": {str(workload._codex_target(root, True)[0])}}
        if number % 5 == 1:
            paths["claude"].add(str(_new_session(root, number)))
        took = {}
        for provider in ("claude", "codex"):
            began = time.monotonic()
            conn = cctally.open_cache_db()
            try:
                sync = (cctally.sync_cache if provider == "claude"
                        else cctally.sync_codex_cache)
                accounting = sync(conn, only_paths=paths[provider],
                                  lock_timeout=5.0)
            finally:
                conn.close()
            middle = time.monotonic()
            try:
                stats = index.sync_transcripts(
                    provider, only_paths=paths[provider], lock_timeout=5.0)
                state = ("contended" if stats.lock_contended
                         else stats.deferred_reason or "read")
            except store.TranscriptStoreState as exc:
                state = exc.state
            took[provider] = {
                "accountingSeconds": round(middle - began, 4),
                "accountingContended": bool(accounting.lock_contended),
                "transcriptSeconds": round(time.monotonic() - middle, 4),
                "transcripts": state}
        _mark("peer", number=number, bytes=added["bytes"], **took)
        until = time.monotonic() + period
        while time.monotonic() < until and not stop.exists():
            time.sleep(min(0.1, period))


def _new_session(root: pathlib.Path, number: int) -> pathlib.Path:
    """A lock is held longest while a new file is applied."""
    import workload

    seed = workload._claude_dir(root, True) / "-bench-write-attribution"
    name = f"bench945-{os.getpid()}-{number}"
    row = json.loads((seed / "bench901-seed.jsonl").read_text().splitlines()[0])
    row.update(uuid=f"{name}-0", sessionId=name, requestId=f"req-{name}",
               timestamp=time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()))
    row["message"]["id"] = f"msg-{name}"
    path = seed / f"{name}.jsonl"
    path.write_text(json.dumps(row, separators=(",", ":")) + "\n")
    return path


def main(argv: "list[str]") -> None:
    command, tree, rest = argv[0], pathlib.Path(argv[1]).resolve(), argv[2:]
    if command == "peer":
        peer(tree, pathlib.Path(rest[0]), pathlib.Path(rest[1]))
        return
    options, args = rest[:rest.index("--")], rest[rest.index("--") + 1:]
    run(tree, args, transcripts="--without-transcripts" not in options,
        kill_after=(int(options[options.index("--kill-after") + 1])
                    if "--kill-after" in options else 0))


if __name__ == "__main__":
    main(sys.argv[1:])
