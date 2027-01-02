"""#901 spec §6.3 tooling: the fail-closed verdict logic of the maintenance-
operation and workload analyzers, the clone-only write guard, and the latency
summary. The tools themselves run only on the maintainer's machine against
copies; these cases pin the rules that decide what counts as evidence."""
import datetime as dt
import os
import pathlib
import sys

import pytest

TOOLS = pathlib.Path(__file__).resolve().parent.parent / "bench" / "write-attribution"
@pytest.fixture(autouse=True)
def _no_detached_drains(monkeypatch):
    """Patch each fresh sibling, including loads through imported aliases."""
    import conftest
    import subprocess
    import sys

    real_load = conftest.load_script_module
    real_popen = subprocess.Popen
    escaped = []

    def patch_current():
        update = sys.modules.get("_cctally_update")
        if update is not None:
            monkeypatch.setattr(update, "_spawn_detached", lambda command: True)
            monkeypatch.setattr(update, "_spawn_detached_with_pid",
                                lambda command, **_kw: os.getpid())

    def load_without_detaching(*args, **kwargs):
        module = real_load(*args, **kwargs)
        patch_current()
        return module

    def guard_detached(*popenargs, **kwargs):
        argv = popenargs[0] if popenargs else kwargs.get("args")
        if (kwargs.get("start_new_session") and isinstance(argv, (list, tuple))
                and argv and str(argv[-1]).startswith("_codex-")):
            escaped.append(tuple(argv))
            raise AssertionError("a Codex detached worker escaped test isolation")
        return real_popen(*popenargs, **kwargs)

    # Every conftest.load_script alias resolves this primitive at call time;
    # wrapping only this module's load_script name would miss helper-owned loads.
    monkeypatch.setattr(conftest, "load_script_module", load_without_detaching)
    monkeypatch.setattr(subprocess, "Popen", guard_detached)
    patch_current()
    yield
    assert not escaped, f"detached Codex worker attempts: {escaped!r}"


P4K = 4096
FRAME = 2 * P4K + 24
# ── deletion receipts: four separate verdicts (901-SR-014) ───────────────

START = dt.datetime(2026, 10, 3, 12, 0, tzinfo=dt.timezone.utc).timestamp()
END = START + 1800


# ── D7: sqlattr completeness, the hook runner, the journal probe, latency ─

def _git(repo, *args) -> str:
    import subprocess
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", *args], check=True, env=env,
        capture_output=True, text=True).stdout.strip()


# ── revision 12 (Q13): the terminal drain, drain-verdict, P3 and its runner ──

FRAME = 4096 + 24


# ── revision 14 (Q15): no keeper yield in ordinary operation ────────────────

# ── revision 15 (Q16, `dc13` L4): one launch contract for every runner ──────


def _runner(tmp_path, name, args, **env):
    import subprocess as _sp
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    base = {k: v for k, v in os.environ.items()
            if k not in ("WRITE_ATTRIBUTION_INPUTS", "WA_ALLOW_LIVE",
                         "WA_LIVE_ONLY")}
    base.update({"WRITE_ATTRIBUTION_SCRATCH": str(scratch), **env})
    out = _sp.run(["bash", str(TOOLS / name), *args], env=base,
                  capture_output=True, text=True, timeout=120)
    return out, scratch


# ── revision 15 (Q16, `dc13` L1/L3): frozen admission and the live frontier ──

def _row(table, path, **cols):
    return {f"{table}\t{path}": {"table": table, "path": path, **cols}}


# ── Amendment 19 Part U (sr5 HR-1, HR-2, HR-7, HR-17, HR-19, HR-21): every
# runner guards its lifecycle, so an interrupted, overdue or killed runner
# never leaves a process of its family running ─────────────────────────────

def _live_store():
    import pwd
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "share",
                        "cctally")


@pytest.mark.parametrize("name, args", [
    ("run-clone.sh", ["{live}", "t", "1", "9", "/nonexistent-tree", "--live"]),
    ("run-statements.sh", ["{live}/nonexistent-copy", "t", "1", "9",
                           "/nonexistent-tree", "--live"]),
])
def test_a_probe_refuses_the_live_data_directory(tmp_path, name, args):
    """HR-19: a store at or under the live data directory (resolved through
    the password database, never $HOME) is refused before anything is
    created; nothing is read or written there."""
    args = [a.replace("{live}", _live_store()) for a in args]
    out, scratch = _runner(tmp_path, name, args, WRITE_ATTRIBUTION_INPUTS="live")
    assert out.returncode == 2, (out.stdout, out.stderr)
    assert "live data directory" in out.stderr, out.stderr
    assert list(scratch.iterdir()) == []


# ── #945: what decides that a measured run of the transcript store counts ───

@pytest.fixture
def tools(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOLS))


def _trace(tmp_path, events, exits):
    """A process trace as `wtrace.c` writes it: `exits` is pid to the bytes
    that each of its ended processes had written, None for one that left no
    last snapshot."""
    import json
    prefix = tmp_path / "phase"
    base = {"ppid": 1, "program": "/usr/local/bin/python3", "args": ""}
    (tmp_path / "phase.procs").write_text("".join(
        json.dumps({**base, "ev": event, "t": float(at), "pid": pid, **more})
        + "\n" for at, (event, pid, more) in enumerate(events)))
    for pid, written in exits.items():
        (tmp_path / f"phase.{pid}.exit").write_text("".join(
            json.dumps({"t": 0.0, "diskioWritten": size}) + "\n"
            for size in written))
    return prefix


def test_a_process_without_a_final_reading_makes_a_run_invalid(
        tools, tmp_path):
    """Else the bytes of a detached or killed worker are missing from the total
    and a store that writes too much passes its write limit."""
    import transcripts

    prefix = _trace(tmp_path, [
        ("start", 10, {}),
        ("fork", 11, {"ppid": 10}), ("exit", 11, {}),
        # The system gives the number of an ended process to a new one.
        ("fork", 11, {"ppid": 10}), ("exit", 11, {}),
        # A question to the system: no file is written and none is counted.
        ("fork", 12, {"ppid": 10}), ("exec", 12, {"program": "/bin/ps"}),
        ("fork", 13, {"ppid": 10}), ("exec", 13, {"program": "/bin/cp"}),
        ("start", 14, {}), ("start", 15, {}), ("exit", 10, {}),
    ], {10: [100], 11: [1, 2]})
    found = transcripts.lives(
        prefix, {10: ["cache-sync"], 14: ["second writer"], 15: ["killed"]},
        [{"pid": 15, "t": 99.0, "role": "killed", "dwrite": 7}])
    bad, asked = transcripts.without_reading(found)
    assert sorted(life.written for life in found
                  if life.written is not None) == [1, 2, 7, 100]
    assert asked == {"ps": 1}
    assert [(name in reason) for name, reason in
            zip(("cp", "second writer"), sorted(bad), strict=True)] == [
                True, True], bad

    # A program that the interposer was never loaded into is in no trace.
    with pytest.raises(transcripts.Invalid, match="not loaded"):
        transcripts.lives(prefix, {10: ["cache-sync"], 77: ["worker"]}, [])


def test_the_worst_minute_is_not_an_average(tools):
    """One burst in a quiet hour is what a disk and a user meet; spread over
    the interval it would pass the limit for a minute."""
    from transcripts import worst_window

    quiet = [(float(at), 1) for at in range(0, 3600, 60)]
    burst = [(1000.0, 500), (1055.0, 400)]
    assert worst_window(sorted(quiet + burst), 0, 3600, 60) >= 900
    # What was written before or after the interval belongs to no minute of it.
    assert worst_window(quiet + [(4000.0, 9000)], 0, 3600, 60) < 10


def test_a_fill_that_begins_anew_after_a_kill_is_counted(tools):
    """Else a crash during the first fill could make the machine read and
    write everything again, and the run would say that nothing was."""
    from transcripts import inserted_again

    before = {"claude 1": {("a", 0, 0): (1, 9), ("a", 0, 9): (2, 9)}}
    kept = {"claude 1": {**before["claude 1"], ("a", 0, 18): (3, 9)}}
    assert inserted_again(before, kept) == (0, 0)
    assert inserted_again(before, {"claude 2": kept["claude 1"]}) == (2, 0)
    assert inserted_again(before, {"claude 1": {("a", 0, 0): (4, 9)}}) == (1, 1)


def test_the_live_installation_is_no_source_of_a_measured_run(tools):
    """A run on it would rebuild the user's own history."""
    import transcripts

    home = pathlib.Path(_live_store()).parents[2]
    for path in (_live_store(), home, home / ".claude" / "projects",
                 "/Volumes/any/cctally-data.noindex/cctally"):
        with pytest.raises(transcripts.Invalid):
            transcripts.refuse_live(pathlib.Path(path))


@pytest.fixture
def indexed(tools, monkeypatch, tmp_path):
    """A small published store of both providers, and its originals."""
    import _cctally_core
    from _transcript_seed import (ingest_transcripts, write_claude_transcript,
                                  write_codex_rollout)
    from conftest import load_script, redirect_paths

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    claude, codex = tmp_path / "claude", tmp_path / "codex"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    (claude / "projects").mkdir(parents=True)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    write_claude_transcript(claude / "projects", "s-1", [
        {"entry_type": "human", "uuid": f"u-{number}", "timestamp_utc": now,
         "text": f"question {number}", "cwd": "/synthetic"}
        for number in range(3)] + [{"ai_title": "a title"}])
    write_codex_rollout(codex, [
        {"kind": "user", "record_family": "response_item",
         "timestamp_utc": now, "text": f"words {number}"}
        for number in range(3)],
        native_id="019e0000-0000-7000-8000-000000000001", started=now)
    for provider in ("claude", "codex"):
        ingest_transcripts(ns, provider)
    return _cctally_core.APP_DIR, {"claude": [str(claude)],
                                   "codex": [str(codex)]}


#: What an index could have wrong, and part of the sentence that says so.
_WRONG = {
    "lost": ("DELETE FROM record WHERE id = (SELECT max(id) FROM record)",
             "not indexed"),
    "other bytes": ("UPDATE record SET digest = zeroblob(32) WHERE id = "
                    "(SELECT min(id) FROM record)", "other bytes"),
    "invented": ("INSERT INTO record ({into}) SELECT {values} FROM record "
                 "LIMIT 1", "is no record"),
    "title": ("UPDATE file_title SET ai_title = 'another'", "another title"),
    "state": ("UPDATE file SET source_state = 'deleted'", "is called deleted"),
    "hidden": ("UPDATE conversation SET hidden = 1", "is hidden"),
}


def test_an_index_that_differs_from_its_originals_is_found(indexed, tmp_path):
    """The comparison is what says that a migrated history is whole: a record
    that was lost, altered, invented, hidden or misnamed must not pass."""
    import shutil
    import sqlite3

    import transcripts_compare as compare

    data, roots = indexed
    tree = TOOLS.parent.parent
    whole = compare.compare(data, tree, roots)
    assert whole["problems"] == []
    assert all(whole["providers"][one]["records"] >= 3 for one in roots)

    index = compare.active_indexes(data)["claude"]
    for name, (statement, says) in _WRONG.items():
        folder = tmp_path / name
        folder.mkdir()
        shutil.copy(data / "transcripts-active.json", folder)
        with compare._read_only(index) as source:
            conn = sqlite3.connect(folder / index.name)
            source.backup(conn)
            columns = [row[1] for row in conn.execute(
                "PRAGMA table_info(record)") if row[1] != "id"]
            statement = statement.format(into=", ".join(columns), values=(
                ", ".join("offset + 1" if one == "offset" else one
                          for one in columns)))
            assert conn.execute(statement).rowcount
            conn.commit()
            conn.close()
        problems = compare.compare(folder, tree, roots,
                                   only=("claude",))["problems"]
        assert any(says in one for one in problems), (name, problems)


def test_the_older_judges_read_the_transcript_indexes(indexed):
    """Else a drained dashboard of this version is judged by a store that it
    does not have, and the bytes of its indexes are left out."""
    import frontier
    import terminal_drain

    data, _ = indexed
    named = terminal_drain.stores_of(data)
    assert {name.split("-")[1] for name in named[:-1]} == {"claude", "codex"}
    assert all((data / name).exists() for name in named)

    conn = frontier.open_judgement(data)
    try:
        for table, accounting in (
                ("conversation_source_files", "session_files"),
                ("codex_conversation_source_files", "codex_session_files")):
            assert conn.execute(
                f"SELECT path, last_byte_offset FROM {table}").fetchall() == (
                conn.execute(f"SELECT path, last_byte_offset FROM "
                             f"cache_db.{accounting}").fetchall())
    finally:
        conn.close()
