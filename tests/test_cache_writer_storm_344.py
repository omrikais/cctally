"""Cross-provider cache.db writer durability regressions for issue #344."""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys
import time

import pytest
from tests._support_http import PRESENCE_BACKSTOP_SECONDS

# Every cache-sync probes Antigravity, even with Claude and Codex redirected.
pytestmark = pytest.mark.usefixtures("isolated_home")

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _write_codex_rollout(codex_home: pathlib.Path) -> None:
    sessions = codex_home / "sessions" / "2026" / "07" / "24"
    sessions.mkdir(parents=True)
    rollout = (
        sessions
        / "rollout-2026-07-24T08-00-00-aaaaaaaa-0000-0000-0000-aaaaaaaaaaaa.jsonl"
    )
    rollout.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-07-24T08:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": "sess-344"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-07-24T08:00:00Z",
                        "type": "turn_context",
                        "payload": {"model": "gpt-5"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-07-24T08:00:01Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 100,
                                    "output_tokens": 10,
                                    "cached_input_tokens": 20,
                                    "reasoning_output_tokens": 5,
                                    "total_tokens": 135,
                                },
                                "total_token_usage": {"total_tokens": 135},
                            },
                        },
                    }
                ),
            ]
        )
        + "\n"
    )


def _write_claude_session(claude_dir: pathlib.Path) -> pathlib.Path:
    projects = claude_dir / "projects" / "-Users-u-project-A"
    projects.mkdir(parents=True)
    session = projects / "sess-344.jsonl"
    session.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-07-24T08:00:00Z",
                "requestId": "req-344",
                "message": {
                    "id": "msg-344",
                    "model": "claude-opus-4-8",
                    "usage": {"input_tokens": 100, "output_tokens": 10},
                },
            }
        )
        + "\n"
    )
    return session


def test_codex_real_process_respects_global_cache_writer_lock(tmp_path):
    """The Claude lock must exclude every writer/checkpointer on cache.db.

    The pre-#344 design used ``cache.db.lock`` for Claude and
    ``cache.db.codex.lock`` for Codex, so this real Codex CLI process could
    commit while a Claude writer owned its lock. That is the exact
    cross-connection write/checkpoint overlap required by SQLite's WAL-reset
    corruption class.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    empty_claude = tmp_path / "claude"
    (empty_claude / "projects").mkdir(parents=True)
    env = os.environ.copy()
    env.update(
        {
            "CCTALLY_DATA_DIR": str(data_dir),
            "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
            "CCTALLY_DISABLE_TELEMETRY": "1",
            "CLAUDE_CONFIG_DIR": str(empty_claude),
            "CODEX_HOME": str(codex_home),
        }
    )
    bootstrap = subprocess.run(
        [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
         "--source", "all"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert bootstrap.returncode == 0, bootstrap.stderr
    _write_codex_rollout(codex_home)

    global_lock = data_dir / "cache.db.lock"
    global_lock.touch()
    holder = global_lock.open("w")
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
             "--source", "codex"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()

    assert proc.returncode == 0, proc.stderr
    cache_path = data_dir / "cache.db"
    conn = sqlite3.connect(cache_path)
    try:
        assert conn.execute(
            "SELECT count(*) FROM codex_session_entries"
        ).fetchone()[0] == 0
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_repeated_real_process_writer_storm_converges_exactly(tmp_path):
    """A multiprocess Claude/Codex storm must serialize and then converge."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    claude_dir = tmp_path / "claude"
    codex_home = tmp_path / "codex-home"
    (claude_dir / "projects").mkdir(parents=True)
    codex_home.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "CCTALLY_DATA_DIR": str(data_dir),
            "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
            "CCTALLY_DISABLE_TELEMETRY": "1",
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CODEX_HOME": str(codex_home),
        }
    )

    session = _write_claude_session(claude_dir)
    _write_codex_rollout(codex_home)
    rollout = next(codex_home.rglob("*.jsonl"))
    commands = [
        [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
         "--source", source]
        for source in ("claude", "codex") * 6
    ]
    procs = [
        subprocess.Popen(
            command,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for command in commands
    ]
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"{stdout}\n{stderr}"

    survivor = subprocess.run(
        [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
         "--source", "all"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert survivor.returncode == 0, survivor.stderr

    cache_path = data_dir / "cache.db"
    conn = sqlite3.connect(cache_path)
    try:
        assert conn.execute(
            "SELECT count(*) FROM session_entries"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT size_bytes,last_byte_offset FROM session_files"
        ).fetchone() == (session.stat().st_size, session.stat().st_size)
        assert conn.execute(
            "SELECT count(*) FROM codex_session_entries"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT size_bytes,last_byte_offset FROM codex_session_files"
        ).fetchone() == (rollout.stat().st_size, rollout.stat().st_size)
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    wal_path = pathlib.Path(f"{cache_path}-wal")
    assert (wal_path.stat().st_size if wal_path.exists() else 0) <= 128 * 1024 * 1024
    assert (data_dir / "cache.db.lock").stat().st_mode & 0o777 == 0o600
    assert (data_dir / "cache.db.codex.lock").stat().st_mode & 0o777 == 0o600


def test_killed_claude_transaction_retries_cursor_without_corruption(tmp_path):
    """SIGKILL before a Claude commit must not advance its file cursor."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    claude_dir = tmp_path / "claude"
    session = _write_claude_session(claude_dir)
    marker = tmp_path / "claude-precommit.marker"

    env = os.environ.copy()
    env.update(
        {
            "CCTALLY_DATA_DIR": str(data_dir),
            "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
            "CCTALLY_DISABLE_TELEMETRY": "1",
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CCTALLY_TEST_CACHE_STORM_PAUSE_AT": "claude_precommit",
            "CCTALLY_TEST_CACHE_STORM_MARKER": str(marker),
        }
    )
    victim = subprocess.Popen(
        [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
         "--source", "claude"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not marker.exists():
            if victim.poll() is not None:
                break
            time.sleep(0.02)
        if not marker.exists():
            stdout, stderr = victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)
            pytest.fail(
                "victim never reached the controlled precommit point\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            )
        os.kill(victim.pid, signal.SIGKILL)
        victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)

    survivor_env = {
        key: value
        for key, value in env.items()
        if not key.startswith("CCTALLY_TEST_CACHE_STORM_")
    }
    survivor = subprocess.run(
        [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
         "--source", "claude"],
        env=survivor_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert survivor.returncode == 0, survivor.stderr

    conn = sqlite3.connect(data_dir / "cache.db")
    try:
        assert conn.execute(
            "SELECT count(*) FROM session_entries"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT size_bytes, last_byte_offset FROM session_files"
        ).fetchone() == (session.stat().st_size, session.stat().st_size)
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_killed_codex_transaction_retries_cursor_without_corruption(tmp_path):
    """SIGKILL before commit must leave the source bytes retryable."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    codex_home = tmp_path / "codex-home"
    _write_codex_rollout(codex_home)
    rollout = next(codex_home.rglob("*.jsonl"))
    marker = tmp_path / "codex-precommit.marker"

    env = os.environ.copy()
    env.update(
        {
            "CCTALLY_DATA_DIR": str(data_dir),
            "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
            "CCTALLY_DISABLE_TELEMETRY": "1",
            "CODEX_HOME": str(codex_home),
            "CCTALLY_TEST_CACHE_STORM_PAUSE_AT": "codex_precommit",
            "CCTALLY_TEST_CACHE_STORM_MARKER": str(marker),
        }
    )
    victim = subprocess.Popen(
        [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
         "--source", "codex"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not marker.exists():
            if victim.poll() is not None:
                break
            time.sleep(0.02)
        if not marker.exists():
            stdout, stderr = victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)
            pytest.fail(
                "victim never reached the controlled precommit point\n"
                f"stdout:\n{stdout}\nstderr:\n{stderr}"
            )
        os.kill(victim.pid, signal.SIGKILL)
        victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)

    survivor_env = {
        key: value
        for key, value in env.items()
        if not key.startswith("CCTALLY_TEST_CACHE_STORM_")
    }
    survivor = subprocess.run(
        [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
         "--source", "codex"],
        env=survivor_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert survivor.returncode == 0, survivor.stderr

    conn = sqlite3.connect(data_dir / "cache.db")
    try:
        assert conn.execute(
            "SELECT count(*) FROM codex_session_entries"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT size_bytes, last_byte_offset FROM codex_session_files"
        ).fetchone() == (rollout.stat().st_size, rollout.stat().st_size)
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def _codex_line(timestamp: str, kind: str, payload: dict) -> str:
    return json.dumps({"timestamp": timestamp, "type": kind,
                       "payload": payload})


def _write_codex_conversation(codex_home: pathlib.Path, name: str,
                              turns: int) -> pathlib.Path:
    """One rollout, its own conversation ``sess-1187-<name>``, with
    ``turns`` token counts."""
    sessions = codex_home / "sessions" / "2026" / "07" / "24"
    sessions.mkdir(parents=True, exist_ok=True)
    rollout = sessions / f"rollout-2026-07-24T08-00-00-{name}.jsonl"
    lines = [
        _codex_line("2026-07-24T08:00:00Z", "session_meta",
                    {"id": f"sess-1187-{name}"}),
        _codex_line("2026-07-24T08:00:00Z", "turn_context",
                    {"model": "gpt-5"}),
    ]
    rollout.write_text("\n".join(lines) + "\n")
    _append_codex_turns(rollout, 0, turns)
    return rollout


def _append_codex_turns(rollout: pathlib.Path, start: int, turns: int) -> None:
    with rollout.open("a") as fh:
        for index in range(start, start + turns):
            fh.write(_codex_line(
                f"2026-07-24T08:{index // 60:02}:{index % 60:02}Z",
                "event_msg", {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 100, "output_tokens": 10,
                            "cached_input_tokens": 20,
                            "reasoning_output_tokens": 5,
                            "total_tokens": 135},
                        "total_token_usage": {
                            "total_tokens": 135 * (index + 1)},
                    }}) + "\n")


@pytest.mark.parametrize("kill_after", ["w11_prefix"])
def test_killed_split_codex_sync_leaves_a_boundary_state(tmp_path, monkeypatch,
                                                        kill_after):
    """#1187 T9: a bulk-pass Codex sync killed after a split-mode commit must
    leave a state today's code can leave, and the next sync must converge. A
    prefix that kept the old barrier census would let a seal drain certify a
    conversation from a partial population (stored-data corruption of the
    conversation certificates)."""
    if str(ROOT / "tests") not in sys.path:
        sys.path.insert(0, str(ROOT / "tests"))
    from conftest import load_script, redirect_paths

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    codex_home = tmp_path / "codex-home"
    x = _write_codex_conversation(codex_home, "x", 2)
    y = _write_codex_conversation(codex_home, "y", 2)
    marker = tmp_path / "codex-postcommit.marker"
    env = os.environ.copy()
    env.update({
        "CCTALLY_DATA_DIR": str(data_dir),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
        "CODEX_HOME": str(codex_home),
    })
    command = [sys.executable, str(ROOT / "bin" / "cctally"), "cache-sync",
               "--source", "codex"]
    first = subprocess.run(command, env=env, capture_output=True, text=True,
                           timeout=60, check=False)
    assert first.returncode == 0, first.stderr

    # The kernel, loaded only for its helpers; every read and write below is
    # on the subprocesses' own cache.db through a plain connection.
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "in-process")
    import _cctally_cache as cache
    import _lib_ingest_frontier as frontier
    conn = sqlite3.connect(data_dir / "cache.db")
    try:
        # Inherited settlement debt: point (b) predicts the single-mode final
        # transaction over the budget, so the last batch commits as a prefix.
        cache.add_codex_finalization_debt(conn, model=True)
        conn.commit()
        status_before = conn.execute(
            "SELECT value FROM cache_meta WHERE key=?",
            (cache.CODEX_CONTAINER_STATUS_KEY,)).fetchone()
        assert conn.execute(
            "SELECT 1 FROM cache_meta WHERE key=?",
            (frontier.CODEX_FULL_WALK_COMPLETE_KEY,)).fetchone()
    finally:
        conn.close()
    _append_codex_turns(x, 2, 1)
    _append_codex_turns(y, 2, 1)

    victim_env = dict(env)
    victim_env.update({
        "CCTALLY_TEST_CACHE_STORM_PAUSE_AT": "codex_postcommit",
        "CCTALLY_TEST_CACHE_STORM_PAUSE_KIND": kill_after,
        "CCTALLY_TEST_CACHE_STORM_MARKER": str(marker),
    })
    victim = subprocess.Popen(command, env=victim_env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not marker.exists():
            if victim.poll() is not None:
                break
            time.sleep(0.02)
        if not marker.exists():
            stdout, stderr = victim.communicate(
                timeout=PRESENCE_BACKSTOP_SECONDS)
            pytest.fail("victim never reached the post-commit point\n"
                        f"stdout:\n{stdout}\nstderr:\n{stderr}")
        os.kill(victim.pid, signal.SIGKILL)
        victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.communicate(timeout=PRESENCE_BACKSTOP_SECONDS)

    conn = sqlite3.connect(data_dir / "cache.db")
    try:
        def meta(key):
            row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                               (key,)).fetchone()
            return None if row is None else row[0]

        # Both appends committed with their cursors (the prefix); the old
        # completion key and readiness token are withdrawn.
        assert dict(conn.execute(
            "SELECT path, last_byte_offset FROM codex_session_files")) == {
                str(x): x.stat().st_size, str(y): y.stat().st_size}
        assert meta(frontier.CODEX_FULL_WALK_COMPLETE_KEY) is None
        assert meta(frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY) is None
        assert meta(cache.CODEX_FINALIZATION_DEBT_KEY) is not None
        if kill_after == "w11_prefix":
            assert meta(cache.CODEX_BARRIER_CENSUS_KEY) == "0"
            # The seal drain refuses on the census: nothing is certified
            # from the partial population.
            seal = cache._codex_barrier_seal_pending(conn)
            assert seal.census == "walk-incomplete" and seal.sealed == 0, seal
        else:
            # 6.6: the census by today's formula; the status record is the
            # previous one until the verdict writes it. After an adoption
            # unit (6.7) the debt still holds its attribution or items.
            assert meta(cache.CODEX_BARRIER_CENSUS_KEY) == "1"
            assert conn.execute(
                "SELECT value FROM cache_meta WHERE key=?",
                (cache.CODEX_CONTAINER_STATUS_KEY,)).fetchone() == status_before
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    survivor = subprocess.run(command, env=env, capture_output=True,
                              text=True, timeout=60, check=False)
    assert survivor.returncode == 0, survivor.stderr
    conn = sqlite3.connect(data_dir / "cache.db")
    try:
        assert conn.execute(
            "SELECT count(*) FROM codex_session_entries").fetchone()[0] == 6
        assert conn.execute(
            "SELECT 1 FROM cache_meta WHERE key=?",
            (frontier.CODEX_FULL_WALK_COMPLETE_KEY,)).fetchone()
        assert conn.execute(
            "SELECT value FROM cache_meta WHERE key=?",
            (cache.CODEX_BARRIER_CENSUS_KEY,)).fetchone() == ("1",)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
