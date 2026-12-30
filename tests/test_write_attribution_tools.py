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
    ("run-op.sh", ["{live}/nonexistent-copy/conversations.db", "t",
                   "/nonexistent-tree", "--live", "--"]),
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
