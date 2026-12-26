"""cmd_cache_sync: --rebuild aggregates a non-zero exit on lock contention
(was silently exit 0); --prune-orphans runs the helper and reports."""
from __future__ import annotations
import argparse, fcntl, json, multiprocessing, os, pathlib, shutil, sqlite3, subprocess, sys, time
import pytest
from conftest import load_script, redirect_paths
from _fts5_gate import requires_fts5

from tests._support_http import PRESENCE_BACKSTOP_SECONDS

import _lib_test_isolation as _iso
from _retention_fixtures import (
    LAUNCH_TIMEOUT_S, SWITCH, assert_holds_expired, copy_layout, counts, fork,
    seed, stage, write_retention)
from conftest import as_process_owner  # noqa: E402

_REPO = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CCTALLY_TEST_CONVERSATION_PROBE_COPY", "1")
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    (tmp_path / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
    return ns, tmp_path, monkeypatch


def _force_confirmed_forensics(ns, monkeypatch):
    """Keep orchestration tests explicit: their synthetic trigger is confirmed."""
    db_mod = ns["_cctally_db"]
    real_write = db_mod.write_corruption_forensics

    def confirmed(*args, **kwargs):
        assert kwargs.get("return_result") is True
        result = real_write(*args, **kwargs)
        assert isinstance(result, db_mod.CorruptionForensicsResult)
        assert result.path is not None
        payload = json.loads(result.path.read_text())
        payload["probeDisposition"] = "confirmed"
        payload["probeReason"] = "test_confirmed"
        result.path.write_text(json.dumps(payload, indent=2, sort_keys=True))
        return db_mod.CorruptionForensicsResult(
            path=result.path,
            disposition=db_mod.CorruptionProbeDisposition.CONFIRMED,
            reason="test_confirmed",
            integrity_check=result.integrity_check,
        )

    monkeypatch.setattr(db_mod, "write_corruption_forensics", confirmed)


def test_rebuild_contended_returns_nonzero(env, capsys):
    ns, tmp_path, monkeypatch = env
    # Speed: lower the rebuild lock timeout so the test doesn't wait 30s.
    # cmd_cache_sync reads the constant from its OWN module (_cctally_cache),
    # so patch there (the `cctally` re-export copy is not what it reads).
    monkeypatch.setattr(
        ns["_cctally_cache"], "_REBUILD_LOCK_TIMEOUT_SECONDS", 0.3, raising=False
    )
    # Bootstrap the schema before simulating an in-flight writer. A real holder
    # cannot enter sync/rebuild until first-open schema work has completed; this
    # keeps the test on the rebuild-contention path rather than the distinct
    # first-open schema wait.
    bootstrap = ns["open_cache_db"]()
    bootstrap.close()
    lock_path = ns["_cctally_core"].CACHE_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = open(lock_path, "w"); fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        args = argparse.Namespace(source="claude", rebuild=True, prune_orphans=False)
        rc = ns["cmd_cache_sync"](args)
        assert rc == 1
        assert "rebuild skipped" in capsys.readouterr().err.lower()
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN); holder.close()


def test_transcript_open_failure_preserves_successful_core_sync(env, capsys):
    ns, tmp_path, monkeypatch = env
    pdir = pathlib.Path(os.environ["HOME"]) / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(json.dumps({
        "type": "assistant", "timestamp": "2026-07-01T00:00:00Z",
        "requestId": "r1", "sessionId": "S1", "uuid": "u1",
        "message": {"id": "m1", "model": "claude-opus-4-7", "usage": {
            "input_tokens": 0, "output_tokens": 5,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
        }},
    }) + "\n")

    def unavailable():
        raise sqlite3.OperationalError("database is locked")

    import sqlite3
    monkeypatch.setattr(
        ns["_cctally_cache"], "open_conversations_db", unavailable,
    )
    args = argparse.Namespace(
        source="claude", rebuild=False, prune_orphans=False,
        prune_conversations=False,
    )
    assert ns["cmd_cache_sync"](args) == 0
    assert "core accounting/quota sync is complete" in capsys.readouterr().err
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0] == 1
    finally:
        conn.close()


def test_transcript_open_failure_makes_explicit_rebuild_nonzero(env, capsys):
    ns, _tmp_path, monkeypatch = env

    def unavailable():
        raise sqlite3.OperationalError("database is locked")

    import sqlite3
    monkeypatch.setattr(
        ns["_cctally_cache"],
        "_open_conversations_db_for_recovery",
        unavailable,
    )
    args = argparse.Namespace(
        source="claude", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )
    assert ns["cmd_cache_sync"](args) == 1
    stderr = capsys.readouterr().err
    assert "store=conversations.db phase=recovery" in stderr
    assert "core accounting/quota sync is complete" in stderr
    assert "Re-run `cctally cache-sync --rebuild`." in stderr


def test_transcript_lock_contention_names_phase_and_retry(env, monkeypatch, capsys):
    ns, _tmp_path, _fixture_monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    monkeypatch.setattr(
        cache_mod, "_REBUILD_LOCK_TIMEOUT_SECONDS", 0.1
    )
    bootstrap = ns["open_conversations_db"](attach_cache=False)
    bootstrap.close()
    lock_path = ns["_cctally_core"].CONVERSATIONS_LOCK_PATH
    holder = open(lock_path, "w")
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        args = argparse.Namespace(
            source="claude",
            rebuild=True,
            prune_orphans=False,
            prune_conversations=False,
        )
        assert ns["cmd_cache_sync"](args) == 1
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    stderr = capsys.readouterr().err
    assert "store=conversations.db phase=recovery" in stderr
    assert "provider locks" in stderr
    assert "Re-run `cctally cache-sync --rebuild`." in stderr


def _leave_pending_wal(path: pathlib.Path) -> None:
    """Leave committed frames in `path`'s WAL, as a crashed writer does."""
    actor = (
        "import sqlite3,sys,time\n"
        "c=sqlite3.connect(sys.argv[1])\n"
        "c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "c.execute(\"INSERT OR REPLACE INTO cache_meta(key,value) "
        "VALUES('issue_1000_wal_evidence','pending')\")\n"
        "c.commit()\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", actor, str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        assert process.stdout.readline().strip() == "ready"
    finally:
        process.kill()
        process.wait(timeout=10)
        process.stdout.close()
    assert pathlib.Path(f"{path}-wal").stat().st_size > 0


@pytest.mark.parametrize("wal", ["wal-less", "wal-pending"])
def test_rebuild_on_a_filesystem_without_clones_checks_the_store_in_place(
        env, capfd, wal):
    """A store whose filesystem cannot clone must still rebuild its transcripts.

    Stored-data accuracy (#1000 T7, D1): ext4 rejects `cp --reflink=always`.
    The probe never falls back to a byte copy; with no pending WAL it checks
    the live file in place (no skip line), and with a pending WAL it skips
    with cp's own refusal and the exact WAL clause. Either way the rebuild
    continues instead of failing on every invocation. The fake `cp` refuses
    the clone the way GNU coreutils does on hosted Linux, without the pytest
    copy seam, and Linux is selected on the importer's own `sys`.
    """
    ns, tmp_path, monkeypatch = env
    monkeypatch.delenv("CCTALLY_TEST_CONVERSATION_PROBE_COPY")
    cache_mod = ns["_cctally_cache"]
    iso_sys = type(sys)("sys")
    iso_sys.__dict__.update(vars(cache_mod.sys))
    iso_sys.platform = "linux"
    monkeypatch.setattr(cache_mod, "sys", iso_sys)
    fake_bin = tmp_path / "no-clone-bin"
    fake_bin.mkdir()
    invoked = tmp_path / "fake-cp-invoked"
    fake_cp = fake_bin / "cp"
    fake_cp.write_text(
        "#!/bin/sh\n"
        f"echo invoked >> '{invoked}'\n"
        "for last; do :; done\n"
        "echo \"cp: failed to clone '$last': Operation not supported\" >&2\n"
        "exit 1\n"
    )
    fake_cp.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    _write_claude_entry(tmp_path)
    bootstrap = ns["open_conversations_db"](attach_cache=False)
    bootstrap.close()
    conversations_path = pathlib.Path(
        ns["_cctally_core"].CONVERSATIONS_DB_PATH)
    if wal == "wal-pending":
        _leave_pending_wal(conversations_path)
    args = argparse.Namespace(
        source="claude",
        rebuild=True,
        prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 0
    stderr = capfd.readouterr().err
    assert invoked.exists(), "the probe never reached the clone"
    assert "transcript rebuild failed" not in stderr
    skipped = [line for line in stderr.splitlines()
               if "integrity check skipped" in line]
    if wal == "wal-less":
        assert not skipped, stderr
    else:
        prefix = (
            "[cache-sync] conversations.db integrity check skipped before the "
            "transcript rebuild (copy-on-write transcript probe unavailable "
            "for conversations.db: cp: failed to clone '"
        )
        suffix = (
            "': Operation not supported; conversations.db-wal is not empty, "
            "so the live file cannot be checked on its own); continuing "
            "without automatic corruption recovery"
        )
        assert len(skipped) == 1, stderr
        assert skipped[0].startswith(prefix) and skipped[0].endswith(suffix)
        assert "'" not in skipped[0][len(prefix):-len(suffix)]
    assert "claude transcripts done: 1 processed" in stderr
    conversations = ns["open_conversations_db"](attach_cache=False)
    try:
        assert conversations.execute(
            "SELECT COUNT(*) FROM cache_meta "
            "WHERE key='conversation_rebuild_claude_pending'"
        ).fetchone()[0] == 0
    finally:
        conversations.close()
    data_dir = conversations_path.parent
    assert not list(data_dir.glob(".conversations-probe-*"))
    assert not list((data_dir / "quarantine").glob("conversations.db-*"))


def test_transcript_file_failure_names_phase_and_retry(
    env, monkeypatch, capsys,
):
    ns, tmp_path, _fixture_monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _write_claude_entry(tmp_path)

    def fail_touches(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache_mod, "_fill_file_touches", fail_touches)
    args = argparse.Namespace(
        source="claude",
        rebuild=True,
        prune_orphans=False,
        prune_conversations=False,
    )
    assert ns["cmd_cache_sync"](args) == 1
    stderr = capsys.readouterr().err
    assert "provider=claude store=conversations.db phase=ingest" in stderr
    assert "1 file(s) failed" in stderr
    assert (
        "Re-run `cctally cache-sync --source claude --rebuild`." in stderr
    )


def test_explicit_rebuild_bounds_a_stuck_claude_transcript_phase(env, capfd):
    """#395 RED: the real cmd orchestration must outlive a wedged transcript leg.

    The outer process is the test's fail-loud hard ceiling. Before the fix,
    cmd_cache_sync calls the patched leg in-process and this child survives the
    join ceiling; the test kills it and fails instead of hanging pytest.
    """
    ns, tmp_path, monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    # Fixed-date fixture: durable under the test default
    # (docs/fixtures-gotchas.md, "Conversation retention is off in test
    # environments (#965)").
    _write_claude_entry(tmp_path)
    # The no-progress window also covers the worker's spawn, open, lock and
    # prepare phases, which emit no progress of their own. At 0.2 s a loaded
    # host spent it there (public Linux 3.11 on v1.118.0, reproduced under
    # CPU contention: phase=spawn/open/lock), so the stall below was never
    # reached. Two seconds keeps startup latency out of the budget; the
    # 30-minute production default and the 30 s ceiling stay far apart.
    phase_timeout_seconds = 2.0
    monkeypatch.setattr(
        cache_mod,
        "_TRANSCRIPT_REBUILD_PHASE_TIMEOUT_SECONDS",
        phase_timeout_seconds,
        raising=False,
    )
    real_fill_file_touches = cache_mod._fill_file_touches

    def stuck(*_args, **_kwargs):
        while True:
            time.sleep(0.01)

    # This seam is transcript-only and occurs after the durable pending marker
    # but before the file cursor/message transaction commits.
    monkeypatch.setattr(cache_mod, "_fill_file_touches", stuck)
    args = argparse.Namespace(
        source="claude",
        rebuild=True,
        prune_orphans=False,
        prune_conversations=False,
    )
    ctx = multiprocessing.get_context("fork")
    results = ctx.SimpleQueue()

    def invoke() -> None:
        results.put(ns["cmd_cache_sync"](args))

    proc = ctx.Process(target=as_process_owner(invoke))
    started = time.monotonic()
    proc.start()
    # timing-budget: the cache-sync child has exited; `finished` below records whether it did, and the assertion reads that flag rather than the elapsed time
    proc.join(timeout=PRESENCE_BACKSTOP_SECONDS)
    elapsed = time.monotonic() - started
    finished = not proc.is_alive()
    if not finished:
        proc.kill()
        # timing-budget: the killed cache-sync child has been reaped
        proc.join(timeout=PRESENCE_BACKSTOP_SECONDS)

    assert finished, (
        "cmd_cache_sync did not contain the stuck Claude transcript phase "
        f"within the test ceiling ({elapsed:.3f}s)"
    )
    assert proc.exitcode == 0
    assert results.get() == 1
    stderr = capfd.readouterr().err
    # The patched watchdog, not another exit path, ended the stalled phase.
    assert (
        "provider=claude store=conversations.db phase=ingest after "
        f"{phase_timeout_seconds:.1f}s without progress"
    ) in stderr
    assert "core accounting/quota sync is complete" in stderr
    assert "partial transcript state remains retry-safe and incomplete" in stderr

    core = ns["open_cache_db"]()
    try:
        assert core.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        core_count = core.execute(
            "SELECT COUNT(*) FROM session_entries"
        ).fetchone()[0]
        assert core_count == 1
    finally:
        core.close()
    conversations = ns["open_conversations_db"](attach_cache=False)
    try:
        assert conversations.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0] == "ok"
        assert conversations.execute(
            "SELECT COUNT(*) FROM cache_meta "
            "WHERE key='conversation_rebuild_claude_pending'"
        ).fetchone()[0] == 1
    finally:
        conversations.close()

    # Retry with the injected stall removed. It must clear the retry marker and
    # converge without changing the already-committed core accounting count.
    monkeypatch.setattr(cache_mod, "_fill_file_touches", real_fill_file_touches)
    monkeypatch.setattr(
        cache_mod, "_TRANSCRIPT_REBUILD_PHASE_TIMEOUT_SECONDS", 5.0
    )
    assert ns["cmd_cache_sync"](args) == 0
    retry_stderr = capfd.readouterr().err
    assert "claude transcripts phase=prepare" in retry_stderr
    assert "claude transcripts: 1/1 files" in retry_stderr
    assert "claude transcripts done: 1 processed" in retry_stderr
    core = ns["open_cache_db"]()
    try:
        assert core.execute(
            "SELECT COUNT(*) FROM session_entries"
        ).fetchone()[0] == core_count
    finally:
        core.close()
    conversations = ns["open_conversations_db"](attach_cache=False)
    try:
        assert conversations.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0] == "ok"
        assert conversations.execute(
            "SELECT COUNT(*) FROM cache_meta "
            "WHERE key='conversation_rebuild_claude_pending'"
        ).fetchone()[0] == 0
        assert conversations.execute(
            "SELECT COUNT(*) FROM conversation_messages"
        ).fetchone()[0] >= 1
    finally:
        conversations.close()


def test_transcript_timeout_tracks_no_progress_not_total_wall_time(
    env, monkeypatch,
):
    """A healthy large phase may outlive the bound while still advancing."""
    ns, _tmp_path, _fixture_monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    step_seconds = 0.04
    phase_timeout_seconds = step_seconds * 25
    startup_delay_seconds = step_seconds * 5
    progress_steps = 30
    monkeypatch.setattr(
        cache_mod,
        "_TRANSCRIPT_REBUILD_PHASE_TIMEOUT_SECONDS",
        phase_timeout_seconds,
    )

    class FakeConnection:
        def close(self) -> None:
            pass

    def delayed_open():
        # Exercise worker-startup scheduling latency without letting it consume
        # the deliberately proportional no-progress budget.
        time.sleep(startup_delay_seconds)
        return FakeConnection()

    def advancing(_conn, *, progress, **_kwargs):
        stats = cache_mod.IngestStats(files_total=progress_steps)
        for completed in range(1, progress_steps + 1):
            time.sleep(step_seconds)
            stats.files_processed = completed
            progress("ingest", stats)
        return stats

    monkeypatch.setattr(
        cache_mod,
        "_open_conversations_db_for_recovery",
        delayed_open,
    )
    monkeypatch.setattr(cache_mod, "sync_claude_conversations", advancing)

    started = time.monotonic()
    outcome = cache_mod._run_transcript_rebuild_worker(
        "claude", lock_timeout=0.1
    )
    elapsed = time.monotonic() - started

    assert elapsed > phase_timeout_seconds
    assert outcome.timed_out is False
    assert outcome.error is None
    assert outcome.stats is not None
    assert outcome.stats.files_processed == progress_steps


def test_rebuild_recovers_post_open_corruption_and_retries_once(
    env, capsys,
):
    ns, _tmp_path, monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _force_confirmed_forensics(ns, monkeypatch)
    real_sync = cache_mod.sync_cache
    attempts = 0
    first_conn = None

    def corrupt_once(conn, **kwargs):
        nonlocal attempts, first_conn
        attempts += 1
        if attempts == 1:
            first_conn = conn
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_sync(conn, **kwargs)

    monkeypatch.setattr(cache_mod, "sync_cache", corrupt_once)
    args = argparse.Namespace(
        source="claude", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 0
    assert attempts == 2
    assert "claude done" in capsys.readouterr().err
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        assert first_conn is not None
        first_conn.execute("SELECT 1")

    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_post_open_noncorruption_is_non_destructive_and_closes_connection(
    env, monkeypatch,
):
    ns, _tmp_path, _fixture_monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    path = pathlib.Path(ns["_cctally_core"].CACHE_DB_PATH)
    first_conn = None
    recovered = False

    def locked(conn, **_kwargs):
        nonlocal first_conn
        first_conn = conn
        raise sqlite3.OperationalError("database is locked")

    def unexpected_recovery(_exc):
        nonlocal recovered
        recovered = True
        return True

    monkeypatch.setattr(cache_mod, "sync_cache", locked)
    monkeypatch.setattr(cache_mod, "_recover_corrupt_cache", unexpected_recovery)
    args = argparse.Namespace(
        source="claude", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 1

    assert recovered is False
    assert path.exists()
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        assert first_conn is not None
        first_conn.execute("SELECT 1")


def _write_claude_entry(tmp_path: pathlib.Path) -> None:
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(json.dumps({
        "type": "assistant",
        "timestamp": "2026-07-01T00:00:00Z",
        "requestId": "r1",
        "sessionId": "S1",
        "uuid": "u1",
        "message": {
            "id": "m1",
            "model": "claude-opus-4-7",
            "usage": {
                "input_tokens": 0,
                "output_tokens": 5,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        },
    }) + "\n")


def test_real_claude_file_loop_reraises_classified_corruption_for_recovery(
    env, monkeypatch,
):
    ns, tmp_path, _fixture_monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _force_confirmed_forensics(ns, monkeypatch)
    _write_claude_entry(tmp_path)
    real_ensure = cache_mod._ensure_session_files_row
    attempts = 0

    def corrupt_once(conn, source_path, **kw):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_ensure(conn, source_path, **kw)

    monkeypatch.setattr(cache_mod, "_ensure_session_files_row", corrupt_once)
    args = argparse.Namespace(
        source="claude", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 0
    assert attempts == 2
    incidents = list(
        (pathlib.Path(ns["_cctally_core"].APP_DIR) / "quarantine").glob(
            "cache.db-*"
        )
    )
    assert len(incidents) == 1
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0] == 1
    finally:
        conn.close()


def test_rebuild_file_failure_is_not_reported_as_success(env, monkeypatch):
    ns, tmp_path, _fixture_monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _write_claude_entry(tmp_path)

    def fail_file(_conn, _source_path, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache_mod, "_ensure_session_files_row", fail_file)
    args = argparse.Namespace(
        source="claude", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 1
    assert not (
        pathlib.Path(ns["_cctally_core"].APP_DIR) / "quarantine"
    ).exists()


def test_all_plan_restarts_claude_after_codex_leg_recovers(env, monkeypatch):
    ns, tmp_path, _fixture_monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _force_confirmed_forensics(ns, monkeypatch)
    _write_claude_entry(tmp_path)
    real_claude = cache_mod.sync_cache
    real_codex = cache_mod.sync_codex_cache
    claude_runs = 0
    codex_runs = 0

    def count_claude(conn, **kwargs):
        nonlocal claude_runs
        claude_runs += 1
        return real_claude(conn, **kwargs)

    def corrupt_codex_once(conn, **kwargs):
        nonlocal codex_runs
        codex_runs += 1
        if codex_runs == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return real_codex(conn, **kwargs)

    monkeypatch.setattr(cache_mod, "sync_cache", count_claude)
    monkeypatch.setattr(cache_mod, "sync_codex_cache", corrupt_codex_once)
    args = argparse.Namespace(
        source="all", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 0
    assert claude_runs == 2
    assert codex_runs == 2
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT COUNT(*) FROM session_entries").fetchone()[0] == 1
    finally:
        conn.close()


def test_prune_orphans_cli(env, capsys):
    ns, tmp_path, monkeypatch = env
    pdir = pathlib.Path(os.environ["HOME"]) / ".claude" / "projects" / "-p-gone"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(json.dumps({"type": "assistant",
        "timestamp": "2026-07-01T00:00:00Z", "requestId": "r1", "sessionId": "S1",
        "uuid": "u1", "parentUuid": None,
        "message": {"id": "m1", "model": "claude-opus-4-7",
            "usage": {"input_tokens": 0, "output_tokens": 5,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}) + "\n")
    conn = ns["open_cache_db"](); ns["sync_cache"](conn); conn.close()
    conversations = ns["open_conversations_db"]()
    ns["sync_claude_conversations"](conversations)
    conversations.close()
    shutil.rmtree(pdir)
    args = argparse.Namespace(source="claude", rebuild=False, prune_orphans=True)
    rc = ns["cmd_cache_sync"](args)
    assert rc == 0
    assert "pruned 1 orphaned file" in capsys.readouterr().err.lower()


def test_prune_orphans_source_codex_is_noop(env, capsys):
    # --prune-orphans applies to the Claude cache only; --source codex must
    # print a note and no-op (exit 0) rather than silently pruning Claude.
    ns, tmp_path, monkeypatch = env
    pdir = pathlib.Path(os.environ["HOME"]) / ".claude" / "projects" / "-p-gone"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(json.dumps({"type": "assistant",
        "timestamp": "2026-07-01T00:00:00Z", "requestId": "r1", "sessionId": "S1",
        "uuid": "u1", "parentUuid": None,
        "message": {"id": "m1", "model": "claude-opus-4-7",
            "usage": {"input_tokens": 0, "output_tokens": 5,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}) + "\n")
    conn = ns["open_cache_db"](); ns["sync_cache"](conn); conn.close()
    conversations = ns["open_conversations_db"]()
    ns["sync_claude_conversations"](conversations)
    conversations.close()
    shutil.rmtree(pdir)
    args = argparse.Namespace(source="codex", rebuild=False, prune_orphans=True)
    rc = ns["cmd_cache_sync"](args)
    assert rc == 0
    assert "claude cache only" in capsys.readouterr().err.lower()
    # The Claude orphan was NOT pruned (source codex was respected).
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT count(*) FROM session_files WHERE size_bytes>0"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_prune_orphans_source_all(env, capsys):
    # --source all (the default) prunes the Claude surface, same as --source claude.
    ns, tmp_path, monkeypatch = env
    pdir = pathlib.Path(os.environ["HOME"]) / ".claude" / "projects" / "-p-gone"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(json.dumps({"type": "assistant",
        "timestamp": "2026-07-01T00:00:00Z", "requestId": "r1", "sessionId": "S1",
        "uuid": "u1", "parentUuid": None,
        "message": {"id": "m1", "model": "claude-opus-4-7",
            "usage": {"input_tokens": 0, "output_tokens": 5,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}) + "\n")
    conn = ns["open_cache_db"](); ns["sync_cache"](conn); conn.close()
    conversations = ns["open_conversations_db"]()
    ns["sync_claude_conversations"](conversations)
    conversations.close()
    shutil.rmtree(pdir)
    args = argparse.Namespace(source="all", rebuild=False, prune_orphans=True)
    rc = ns["cmd_cache_sync"](args)
    assert rc == 0
    assert "pruned 1 orphaned file" in capsys.readouterr().err.lower()


def test_prune_conversations_cli(env, capsys):
    # On-demand transcript retention prune (#313 P3, Task 10). Far-past /
    # far-future timestamps keep the assertion time-independent (the command
    # uses real `now`).
    ns, tmp_path, monkeypatch = env
    # #965: deletion is this test's subject, so it opts into retention explicitly.
    ns["save_config"]({"conversation": {"retention_days": 90}})
    conn = ns["open_conversations_db"](attach_cache=False)
    for off, (sid, ts) in enumerate(
        [("old", "2020-01-01T00:00:00.000Z"),
         ("fresh", "2099-01-01T00:00:00.000Z")], start=1
    ):
        conn.execute(
            "INSERT INTO conversation_messages "
            "(session_id, uuid, source_path, byte_offset, timestamp_utc, entry_type, text) "
            "VALUES (?,?,?,?,?,?,?)",
            (sid, f"u{off}", "seed.jsonl", off, ts, "human", "hi"))
    conn.commit()
    conn.close()

    args = argparse.Namespace(
        source="all", rebuild=False, prune_orphans=False, prune_conversations=True)
    rc = ns["cmd_cache_sync"](args)
    assert rc == 0
    assert "pruned transcripts" in capsys.readouterr().err.lower()

    conn = ns["open_conversations_db"](attach_cache=False)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='fresh'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_prune_conversations_disabled_when_retention_zero(env, capsys):
    ns, tmp_path, monkeypatch = env
    ns["save_config"]({"conversation": {"retention_days": 0}})
    conn = ns["open_conversations_db"](attach_cache=False)
    conn.execute(
        "INSERT INTO conversation_messages "
        "(session_id, uuid, source_path, byte_offset, timestamp_utc, entry_type, text) "
        "VALUES ('old','u1','seed.jsonl',1,'2020-01-01T00:00:00.000Z','human','hi')")
    conn.commit()
    conn.close()

    args = argparse.Namespace(
        source="all", rebuild=False, prune_orphans=False, prune_conversations=True)
    rc = ns["cmd_cache_sync"](args)
    assert rc == 0
    assert "disabled" in capsys.readouterr().err.lower()
    conn = ns["open_conversations_db"](attach_cache=False)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='old'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_a_refused_transcript_rebuild_is_not_reported_as_success(env, capsys):
    """#705: `cache-sync --rebuild` is the operator's recovery path, so a
    rebuild refused because this cctally's pricing table is older than the one
    recorded in the store must say so rather than print `done: 0 processed`
    and exit 0.

    sync_claude_conversations already sets deferred_reason on that path; the
    outcome ladder simply never read it, so the refusal fell through to the
    final success branch.
    """
    ns, tmp_path, monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _write_claude_entry(tmp_path)
    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_claude_conversations(conn)
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
            (cache_mod.CONVERSATION_ROLLUP_PRICING_FP_KEY, "2026-09-30"),
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(cache_mod, "PRICING_SNAPSHOT_DATE", "2026-08-25")

    args = argparse.Namespace(
        source="claude", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 1
    stderr = capsys.readouterr().err
    assert "provider=claude store=conversations.db phase=pricing" in stderr
    assert "Upgrade or restart cctally" in stderr
    assert (
        "Re-run `cctally cache-sync --source claude --rebuild`." in stderr
    )
    assert "claude transcripts done" not in stderr, \
        "a refused rebuild must not be reported as success"


def test_a_refused_rebuild_names_the_unorderable_cause_too(env, capsys):
    """#705: "older than the one recorded in the store" is not the only cause.

    `_pricing_write_authorized` also refuses a recorded value that is not an
    ISO date, which is not "older" — no version can order it, `--rebuild` is
    refused too, and only clearing that one `cache_meta` row gets out of it.
    `docs/commands/doctor.md` documents that state; the `cache-sync` stderr and
    its own doc contradicted it, so an operator hitting the unorderable state
    read a cause that does not apply and a remedy that does nothing.

    Mutation: restoring the single-cause wording on either surface.
    """
    ns, tmp_path, monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _write_claude_entry(tmp_path)
    conn = ns["open_conversations_db"]()
    try:
        cache_mod.sync_claude_conversations(conn)
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
            (cache_mod.CONVERSATION_ROLLUP_PRICING_FP_KEY, "v2/2026-09-02"),
        )
        conn.commit()
    finally:
        conn.close()

    args = argparse.Namespace(
        source="claude", rebuild=True, prune_orphans=False,
        prune_conversations=False,
    )

    assert ns["cmd_cache_sync"](args) == 1
    stderr = capsys.readouterr().err
    assert "provider=claude store=conversations.db phase=pricing" in stderr
    assert "older than the one recorded in the store" not in stderr, \
        "the store's fingerprint is not older here; it cannot be ordered at all"
    assert "ISO date" in stderr
    assert "cctally doctor" in stderr, \
        "the unorderable state's only remedy is the one doctor names"

    doc = (pathlib.Path(__file__).resolve().parent.parent
           / "docs" / "commands" / "cache-sync.md").read_text()
    assert "ISO date" in doc, \
        "the documented cause list must carry the second cause too"


# --- #1058: a fenced Codex transcript pass is reported as deferred, not done

_CODEX_ROLLOUT = (_REPO / "tests" / "fixtures" / "codex-parity" / "v1"
                  / "rollouts" / "thread-source-absent-mcp.jsonl")
_ROUTINE_RETRY = "run `cctally cache-sync --source codex` again"
_REBUILD_RETRY = "run `cctally cache-sync --source codex --rebuild` again"
_ROUTINE_DEFERRED = "[cache-sync] codex transcripts deferred: "
_REBUILD_DEFERRED = ("[cache-sync] transcript rebuild deferred: "
                     "provider=codex store=conversations.db")


def _stage_codex_rollouts(tmp_path, monkeypatch, *, unreadable):
    """One readable rollout, plus a second one made unreadable (mode 000).

    A real Codex sync hands quota verification to a detached worker
    (`_cctally_update._spawn_detached`); in a test that child would outlive
    the test and its scratch store, so the launch is stubbed here."""
    import _cctally_update
    monkeypatch.setattr(_cctally_update, "_spawn_detached",
                        lambda command, **kwargs: True)
    day = tmp_path / "codex" / "sessions" / "2026" / "11" / "04"
    day.mkdir(parents=True)
    shutil.copyfile(_CODEX_ROLLOUT,
                    day / "rollout-2026-11-04T10-00-00-readable.jsonl")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    if not unreadable:
        return None
    second = day / "rollout-2026-11-04T11-00-00-second.jsonl"
    shutil.copyfile(_CODEX_ROLLOUT, second)
    second.chmod(0)
    if os.access(second, os.R_OK):
        second.chmod(0o644)
        pytest.skip("this OS reads a mode-000 file (root)")
    return second


def _codex_args(*, rebuild):
    return argparse.Namespace(source="codex", rebuild=rebuild,
                              prune_orphans=False, prune_conversations=False)


def _cache_meta_value(ns, key):
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                           (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


@pytest.mark.parametrize("rebuild, rc, line, retry", [
    (False, 0, _ROUTINE_DEFERRED, _ROUTINE_RETRY),
    (True, 1, _REBUILD_DEFERRED, _REBUILD_RETRY),
], ids=["routine", "rebuild"])
def test_a_fenced_codex_transcript_pass_is_reported_as_deferred(
    env, capsys, rebuild, rc, line, retry,
):
    """Detects a Codex transcript pass fenced by a blocked byte-zero replay
    being reported as `codex transcripts done: 0 processed` on either
    completion path, and the deferral changing either path's exit status
    (#1058: routine 0; `--rebuild` 1 through the cache leg's failed file)."""
    ns, tmp_path, monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    second = _stage_codex_rollouts(tmp_path, monkeypatch, unreadable=True)
    try:
        if not rebuild:
            conn = ns["open_cache_db"]()
            try:
                cache_mod.arm_codex_replay_from_zero(conn)
                conn.commit()
            finally:
                conn.close()

        assert ns["cmd_cache_sync"](_codex_args(rebuild=rebuild)) == rc
        err = capsys.readouterr().err
        assert _cache_meta_value(
            ns, cache_mod.CODEX_REPLAY_BLOCKED_KEY) is not None, (
            "precondition: the unreadable rollout must block the replay")
    finally:
        second.chmod(0o644)
    assert line in err, err
    assert "the Codex cache replay has not finished" in err
    assert "Codex transcript replay" in err
    assert retry in err
    assert "codex transcripts done:" not in err


def test_a_pending_replay_without_a_blocked_record_is_reported_as_deferred(
    env, capsys,
):
    """Detects the deferral line depending on a blocked record: a walk that
    returns before the blocked writer (a failed attribution rehydration)
    leaves the replay marker pending with no record, and the transcript pass
    is fenced all the same (#1058 review F1)."""
    ns, tmp_path, monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    import _cctally_journal

    _stage_codex_rollouts(tmp_path, monkeypatch, unreadable=False)
    conn = ns["open_cache_db"]()
    try:
        cache_mod.arm_codex_replay_from_zero(conn)
        conn.commit()
    finally:
        conn.close()

    def fail_rehydration(*_a, **_k):
        raise RuntimeError("injected rehydration failure")

    monkeypatch.setattr(_cctally_journal, "rehydrate_codex_journal_families",
                        fail_rehydration)
    ns["cmd_cache_sync"](_codex_args(rebuild=False))
    err = capsys.readouterr().err
    assert "deferring the Codex walk" in err, "precondition: walk returned"
    assert _cache_meta_value(
        ns, cache_mod.CODEX_REPLAY_FROM_ZERO_KEY) is not None
    assert _cache_meta_value(ns, cache_mod.CODEX_REPLAY_BLOCKED_KEY) is None
    assert _ROUTINE_DEFERRED in err, err
    assert "the Codex cache replay has not finished" in err
    assert _ROUTINE_RETRY in err
    assert "codex transcripts done:" not in err


@pytest.mark.parametrize("rebuild, line, retry", [
    (False, _ROUTINE_DEFERRED, _ROUTINE_RETRY),
    (True, _REBUILD_DEFERRED, _REBUILD_RETRY),
], ids=["routine", "rebuild"])
@pytest.mark.parametrize("reason, why", [
    ("cache_heal_pending", "Codex cache maintenance is still pending"),
    ("barrier_unavailable", "the Codex publication views could not be opened"),
    ("not_a_known_fence", None),
], ids=["heal", "barrier", "unmapped"])
def test_heal_and_barrier_fences_are_reported_on_both_paths(
    env, capsys, rebuild, line, retry, reason, why,
):
    """Detects a heal or barrier fence reported as `codex transcripts done:`,
    a reason wired into only one completion path, and the deferral changing
    the exit status (#1058). An unmapped reason keeps today's `done:` line.
    The fence is injected at the module function the sync (and the forked
    `--rebuild` worker, which inherits the patch) calls."""
    ns, tmp_path, monkeypatch = env
    cache_mod = ns["_cctally_cache"]
    _stage_codex_rollouts(tmp_path, monkeypatch, unreadable=False)

    expected_rc = ns["cmd_cache_sync"](_codex_args(rebuild=rebuild))
    assert "codex transcripts done:" in capsys.readouterr().err, (
        "precondition: the unfenced pass completes")

    monkeypatch.setattr(cache_mod, "codex_conversation_sync_deferral",
                        lambda _conn: reason)
    assert ns["cmd_cache_sync"](_codex_args(rebuild=rebuild)) == expected_rc
    err = capsys.readouterr().err
    if why is None:
        assert "codex transcripts done:" in err
        assert "transcripts deferred" not in err
        assert "transcript rebuild deferred" not in err
        return
    assert line in err, err
    assert why in err
    assert retry in err
    assert "codex transcripts done:" not in err


# --- #729: `--prune-orphans` exit contract when the rollup re-derive is refused


def _orphan_then_remove(ns):
    """One fully ingested transcript whose directory is then deleted."""
    pdir = pathlib.Path(os.environ["HOME"]) / ".claude" / "projects" / "-gone"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(json.dumps({
        "type": "assistant", "timestamp": "2026-07-01T00:00:00Z",
        "requestId": "r1", "sessionId": "S1", "uuid": "u1",
        "parentUuid": None,
        "message": {"id": "m1", "model": "claude-opus-4-7", "usage": {
            "input_tokens": 0, "output_tokens": 5,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
        }},
    }) + "\n")
    conn = ns["open_cache_db"]()
    try:
        ns["sync_cache"](conn)
    finally:
        conn.close()
    conn = ns["open_conversations_db"]()
    try:
        ns["sync_claude_conversations"](conn)
    finally:
        conn.close()
    shutil.rmtree(pdir)


def _prune_args():
    return argparse.Namespace(
        source="claude", rebuild=False, prune_orphans=True,
        prune_conversations=False,
    )


def test_prune_orphans_exits_3_when_the_rollup_rederive_is_refused(env, capsys):
    """Staged failure under docs/cli-contract.md, not a usage error: the
    deletions committed and the re-derive that should have followed them did
    not, so the store is left partially derived."""
    ns, tmp_path, monkeypatch = env
    _orphan_then_remove(ns)
    monkeypatch.setattr(
        ns["_cctally_cache"], "PRICING_SNAPSHOT_DATE", "2020-01-01")
    assert ns["cmd_cache_sync"](_prune_args()) == 3
    err = capsys.readouterr().err
    assert "refused" in err
    assert "1 file" in err


def test_the_refusal_message_names_the_cause_that_actually_occurred(
        env, capsys, monkeypatch):
    """#769 S3 A2. The message stated one cause — "this process's pricing table
    is older than the one the store recorded" — which #728 made non-exclusive:
    a MALFORMED stored value and a read that FAILED refuse too, and neither is
    about which table is older.
    """
    ns, tmp_path, monkeypatch2 = env
    _orphan_then_remove(ns)
    cache = ns["_cctally_cache"]
    import _lib_pricing
    obs = _lib_pricing.classify_pricing_fingerprint(
        found=False, raw=None, error_kind="operational_error")
    monkeypatch.setattr(
        cache, "_read_pricing_fingerprint_observation",
        lambda conn, key=None: obs)
    assert ns["cmd_cache_sync"](_prune_args()) == 3
    err = capsys.readouterr().err
    assert "refused" in err
    assert "older" not in err, (
        "a read that failed says nothing about which pricing table is older"
    )
    assert cache.pricing_refusal_cause_phrase("degraded") in err


def test_the_older_pricing_message_survives_for_the_state_it_describes(
        env, capsys, monkeypatch):
    ns, tmp_path, monkeypatch2 = env
    _orphan_then_remove(ns)
    monkeypatch.setattr(
        ns["_cctally_cache"], "PRICING_SNAPSHOT_DATE", "2020-01-01")
    assert ns["cmd_cache_sync"](_prune_args()) == 3
    err = capsys.readouterr().err
    assert ns["_cctally_cache"].pricing_refusal_cause_phrase("present") in err


def test_prune_orphans_exits_0_when_the_rederive_is_authorized(env, capsys):
    ns, tmp_path, monkeypatch = env
    _orphan_then_remove(ns)
    assert ns["cmd_cache_sync"](_prune_args()) == 0
    assert "refused" not in capsys.readouterr().err


def test_prune_orphans_reports_contention_before_a_refusal(env, capsys):
    """Precedence: contention is reported first because NOTHING was attempted,
    so there is no refusal to outrank — the pricing table is irrelevant on a
    path that never reached the recompute."""
    ns, tmp_path, monkeypatch = env
    monkeypatch.setattr(
        ns["_cctally_cache"], "_REBUILD_LOCK_TIMEOUT_SECONDS", 0.3,
        raising=False)
    monkeypatch.setattr(
        ns["_cctally_cache"], "PRICING_SNAPSHOT_DATE", "2020-01-01")
    _orphan_then_remove(ns)
    lock_path = ns["_cctally_core"].CACHE_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = open(lock_path, "w")
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert ns["cmd_cache_sync"](_prune_args()) == 1
        err = capsys.readouterr().err
        assert "another process holds the lock" in err
        assert "refused" not in err
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()


# ── #965: one seeded store per module, forked per row (runtime cost) ─────────

def _checkout_cache_sync(staged, *args):
    # timing-budget: #965 hang bound for one cctally launch, LAUNCH_TIMEOUT_S (45 s) from tests/_retention_fixtures.py; a node makes at most two in sequence, under the 120 s cap
    proc = subprocess.run(
        [sys.executable, str(_REPO / "bin" / "cctally"), "cache-sync", *args],
        env=staged.env, capture_output=True, text=True, timeout=LAUNCH_TIMEOUT_S)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


@pytest.fixture(scope="module")
def retention_template(tmp_path_factory):
    """A store seeded ONCE per module and xdist worker through the checkout CLI
    with retention explicitly off. Every T2 and T4 row forks it and reads the
    same source tree through the same explicit CODEX_HOME, so the seed proves
    that each row's launch reads a Codex root holding expired transcripts."""
    staged = stage(tmp_path_factory.mktemp("retention-965-template"))
    assert staged.env.get(SWITCH) == "1", "the copied environment lost the switch"
    seed(staged.data, lambda *args: _checkout_cache_sync(staged, *args))
    return staged


def _forked(template, tmp_path, explicit):
    """The row's own store: a fork proven to hold expired transcripts, then the
    row's retention setting (None removes the template's explicit 0)."""
    staged = fork(template, tmp_path)
    assert_holds_expired(staged.data, when="after forking the template")
    write_retention(staged.data, explicit)
    return staged


# ── #965 T2: eligibility follows the executed code (real subprocess pruning) ──

# id, layout, switch (None = unset), explicit window, declared control, survives.
# Spec T2's "an explicit positive window still prunes in an eligible checkout" is
# T4's test_965_rebuild_under_the_test_default[explicit-window], which runs the
# real checkout, so no copied-checkout row repeats it.
_LAYOUT_ROWS = [
    ("packaged-switch", "packaged", "1", None, True, False),
    ("npm-switch", "npm", "1", None, True, False),
    ("brew-switch", "brew", "1", None, True, False),
    ("checkout-switch", "checkout", "1", None, False, True),
    ("worktree-switch", "worktree", "1", None, False, True),
    ("checkout-unset", "checkout", None, None, True, False),
    ("worktree-unset", "worktree", None, None, True, False),
    ("packaged-explicit-zero", "packaged", "1", 0, True, True),
]


@pytest.fixture(scope="module")
def retention_layouts(tmp_path_factory):
    root = tmp_path_factory.mktemp("retention-965-layouts")
    return {kind: copy_layout(kind, root / kind)
            for kind in ("packaged", "npm", "brew", "checkout", "worktree")}


def _layout_cache_sync(launcher, staged, *args, switch, declared):
    env = dict(staged.env)
    if switch is None:
        env.pop(SWITCH, None)
    else:
        env[SWITCH] = switch
    argv = [sys.executable, str(launcher), "cache-sync", *args]

    def run():
        # Always from a checkout working directory: eligibility follows the code.
        # timing-budget: #965 hang bound for one cctally launch, LAUNCH_TIMEOUT_S (45 s) from tests/_retention_fixtures.py; a node makes at most two in sequence, under the 120 s cap
        return subprocess.run(argv, env=env, cwd=_REPO, capture_output=True,
                              text=True, timeout=LAUNCH_TIMEOUT_S)

    if declared:
        with _iso.retention_launch_control(
                "production-behavior",
                reason="#965 T2: production semantics are this row's subject"):
            proc = run()
    else:
        proc = run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


@pytest.mark.parametrize(
    "layout,switch,explicit,declared,survives",
    [row[1:] for row in _LAYOUT_ROWS], ids=[row[0] for row in _LAYOUT_ROWS])
def test_965_eligibility_follows_the_executed_code(
        retention_template, retention_layouts, tmp_path,
        layout, switch, explicit, declared, survives):
    staged = _forked(retention_template, tmp_path, explicit)
    _layout_cache_sync(retention_layouts[layout], staged, "--source", "all",
                       "--rebuild", switch=switch, declared=declared)
    got = counts(staged.data)
    assert got["recent_claude"] > 0, f"the rebuild lost the recent survivor: {got}"
    if survives:
        assert got["expired_claude"] > 0 and got["expired_codex"] > 0, (
            f"{layout}: the expired transcripts were deleted: {got}")
    else:
        assert got["expired_claude"] == 0 and got["expired_codex"] == 0, (
            f"{layout}: expired transcripts survived production retention: {got}")


# ── #965 T4: the real CLI under the test default, with deletion controls ──

@pytest.mark.parametrize("window", [None, 30], ids=["test-default", "explicit-window"])
def test_965_rebuild_under_the_test_default(retention_template, tmp_path, window):
    staged = _forked(retention_template, tmp_path, window)
    assert staged.env.get(SWITCH) == "1", "the copied environment lost the switch"
    _checkout_cache_sync(staged, "--source", "all", "--rebuild")
    got = counts(staged.data)
    assert got["recent_claude"] > 0, got
    if window is None:
        assert got["expired_claude"] > 0 and got["expired_codex"] > 0, (
            f"the test default deleted expired transcripts on --rebuild: {got}")
    else:
        assert got["expired_claude"] == 0 and got["expired_codex"] == 0, got


@pytest.mark.parametrize("window", [None, 30], ids=["test-default", "explicit-window"])
def test_965_explicit_prune_under_the_test_default(retention_template, tmp_path, window):
    # The template ingested with retention explicitly off, so the prune below is
    # the only deleter.
    staged = _forked(retention_template, tmp_path, window)
    _checkout_cache_sync(staged, "--prune-conversations")
    got = counts(staged.data)
    assert got["recent_claude"] > 0, got
    if window is None:
        assert got["expired_claude"] > 0 and got["expired_codex"] > 0, (
            f"the test default deleted expired transcripts on --prune-conversations: {got}")
    else:
        assert got["expired_claude"] == 0 and got["expired_codex"] == 0, got


# --- #1094 D6: cache-sync runs the automatic FTS verification step ---------


def _fts_spy(monkeypatch):
    """Wrap the kernel's step so a test sees each call and its result."""
    import _lib_conversation_fts_integrity as fts
    calls = []
    real = fts.verify_conversation_fts

    def spy(**kw):
        result = real(**kw)
        calls.append((kw, result))
        return result

    monkeypatch.setattr(fts, "verify_conversation_fts", spy)
    return calls


def _write_claude_text_entry(tmp_path: pathlib.Path) -> None:
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(json.dumps({
        "type": "assistant", "timestamp": "2026-07-01T00:00:00Z",
        "requestId": "r1", "sessionId": "S1", "uuid": "u1",
        "message": {"id": "m1", "model": "claude-opus-4-7", "role": "assistant",
                    "content": [{"type": "text",
                                 "text": "hello world from the assistant"}],
                    "usage": {"input_tokens": 0, "output_tokens": 5,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}},
    }) + "\n")


def _seed_stale_postings_unverified(path: pathlib.Path) -> None:
    """Give one ingested message postings its content does not produce (what
    a build with another tokenizer leaves behind) and drop the tokenizer
    state, as on a store from before #1094."""
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute(
            "SELECT id, text, search_tool, search_thinking "
            "FROM conversation_messages ORDER BY id LIMIT 1").fetchone()
        assert row is not None, "the entry was not ingested"
        conn.execute(
            "INSERT INTO conversation_fts(conversation_fts, rowid, text, "
            "search_tool, search_thinking) VALUES('delete', ?, ?, ?, ?)", row)
        conn.execute(
            "INSERT INTO conversation_fts(rowid, text, search_tool, "
            "search_thinking) VALUES(?, ?, ?, ?)",
            (row[0], "phantom postings", row[2], row[3]))
        conn.execute("DELETE FROM cache_meta "
                     "WHERE key LIKE 'conversation_fts_tokenizer%'")
        conn.commit()
    finally:
        conn.close()


def _rank1_consistent(path: pathlib.Path) -> bool:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("INSERT INTO conversation_fts(conversation_fts, rank) "
                     "VALUES('integrity-check', 1)")
        return True
    except sqlite3.DatabaseError:
        return False
    finally:
        conn.close()


@requires_fts5
@pytest.mark.parametrize("rebuild", [False, True], ids=["routine", "rebuild"])
def test_cache_sync_verifies_and_repairs_the_conversation_search_index(
        env, rebuild):
    """Detects (#1094 D6): a store whose search postings another SQLite
    tokenizer wrote staying broken after `cache-sync` (search misses the
    message, deleting it orphans postings), whether the run is routine or
    `--rebuild`; and a verified store paying a rank-1 pass on every run."""
    ns, tmp_path, monkeypatch = env
    _write_claude_text_entry(tmp_path)
    args = argparse.Namespace(source="claude", rebuild=False,
                              prune_orphans=False, prune_conversations=False)
    assert ns["cmd_cache_sync"](args) == 0
    path = pathlib.Path(ns["_cctally_core"].CONVERSATIONS_DB_PATH)
    _seed_stale_postings_unverified(path)
    assert not _rank1_consistent(path)
    calls = _fts_spy(monkeypatch)

    args.rebuild = rebuild
    assert ns["cmd_cache_sync"](args) == 0
    [(kw, result)] = calls
    assert kw["mode"] == "automatic"
    assert result.outcome == "verified", result
    claude = {ix.name: ix for ix in result.indexes}["conversation_fts"]
    # A routine run repairs the index; `--rebuild` already rebuilt it.
    assert claude.action == ("none" if rebuild else "rebuilt")
    assert _rank1_consistent(path)

    calls.clear()
    args.rebuild = False
    assert ns["cmd_cache_sync"](args) == 0
    assert [result.outcome for _kw, result in calls] == ["skipped"]


def test_a_failing_search_index_check_never_fails_cache_sync(env, capsys):
    """Detects (#1094 D6): a conversation store the verification cannot open
    turning a successful `cache-sync` (a launchd prime) into a failure exit,
    or the failure going unreported."""
    ns, tmp_path, monkeypatch = env
    import _lib_conversation_fts_integrity as fts

    def unopenable(**_kw):
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(fts, "verify_conversation_fts", unopenable)
    _write_claude_entry(tmp_path)
    args = argparse.Namespace(source="claude", rebuild=False,
                              prune_orphans=False, prune_conversations=False)
    assert ns["cmd_cache_sync"](args) == 0
    assert "file is not a database" in capsys.readouterr().err


# ── #862 T4: the writer side of the 054 protocol ────────────────────────────
#
# Each case arms a store the real migrations built, in SQL only (exactly the
# rows the owner phase leaves), and observes readiness from a SECOND
# connection, at every commit the sync makes: what a reader could have seen.

_RM_VERDICTS = ("claude_ingest_walk_complete",
                "claude_ingest_walk_orphan_residual")
_RM_CODEX_COMPLETE = "dashboard_codex_full_walk_complete"
_RM_COUNTS = {
    "session_entries": ("claude", "SELECT COUNT(*) FROM session_entries"),
    "session_files": ("claude", "SELECT COUNT(*) FROM session_files"),
    "codex_session_entries": (
        "codex", "SELECT COUNT(*) FROM codex_session_entries"),
    "codex_session_files": ("codex", "SELECT COUNT(*) FROM codex_session_files"),
    "codex_source_roots": ("codex", "SELECT COUNT(*) FROM codex_source_roots"),
    "quota_window_snapshots:codex": (
        "codex",
        "SELECT COUNT(*) FROM quota_window_snapshots WHERE source = 'codex'"),
}


def _rm_arm(conn) -> None:
    for provider, keys in (("claude", _RM_VERDICTS),
                           ("codex", (_RM_CODEX_COMPLETE,))):
        marks = ", ".join("?" for _ in keys)
        ready = conn.execute(
            f"SELECT 1 FROM cache_meta WHERE key IN ({marks})", keys
        ).fetchone() is not None
        conn.execute(
            "INSERT INTO accounting_provider_state (provider, state,"
            " rebuild_token, rebuild_origin, changed_at)"
            " VALUES (?, ?, 'tok0', NULL, 'fixture')",
            (provider, "ready" if ready else "rebuilding"))
        conn.execute(
            "INSERT INTO accounting_feed_state (provider, format, feed_epoch)"
            " VALUES (?, 1, ?)", (provider, f"epoch-{provider}"))
        # A live consumer at the start of the feed (a dashboard's projector)
        # keeps the events the writers append from being pruned at the end of
        # each sync, so the test can read them.
        conn.execute(
            "INSERT INTO accounting_feed_consumers (name, provider, format,"
            " kernel_version, store_incarnation, feed_epoch, acknowledged_seq,"
            " staged_through_seq, page_seq, lease_owner, lease_token,"
            " lease_until, state) VALUES (?, ?, 1, 1, 'i', 'e', 0, 0, 0, 'x',"
            " 'tok', '2999-01-01T00:00:00.000Z', 'live')",
            (f"fixture:{provider}", provider))
    for count_key, (provider, sql) in _RM_COUNTS.items():
        conn.execute(
            "INSERT INTO read_model_counts (count_key, provider, n, seeded)"
            " VALUES (?, ?, ?, 1)",
            (count_key, provider, conn.execute(sql).fetchone()[0]))
    conn.execute("INSERT INTO cache_meta (key, value)"
                 " VALUES ('accounting_feed_armed', '1')")
    conn.commit()


def _rm_state(probe, provider):
    return probe.execute(
        "SELECT p.state, p.rebuild_token, p.rebuild_origin, f.feed_epoch,"
        " f.head_seq, f.retraction_seq FROM accounting_provider_state AS p"
        " JOIN accounting_feed_state AS f USING (provider)"
        " WHERE provider = ?", (provider,)).fetchone()


def _rm_sample_commits(conn, probe, provider):
    """Readiness as a second connection sees it after each COMMIT."""
    samples: list = []
    after = {"commit": False}

    def trace(sql):
        if after["commit"]:
            after["commit"] = False
            samples.append(_rm_state(probe, provider))
        if sql.lstrip().upper().startswith("COMMIT"):
            after["commit"] = True

    conn.set_trace_callback(trace)
    return samples


def _rm_line(n: int) -> str:
    return json.dumps({
        "type": "assistant", "timestamp": "2026-07-01T00:00:00Z",
        "requestId": f"r{n}", "sessionId": "S1", "uuid": f"u{n}",
        "message": {"id": f"m{n}", "model": "claude-opus-4-7", "usage": {
            "input_tokens": n, "output_tokens": 5,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0}},
    }) + "\n"


def _rm_open(env):
    ns, tmp_path, _monkeypatch = env
    conn = ns["open_cache_db"]()
    probe = sqlite3.connect(str(ns["_cctally_core"].CACHE_DB_PATH))
    return ns, tmp_path, conn, probe


def _rm_feed_ops(probe, provider, after_seq):
    return probe.execute(
        "SELECT source_table, op FROM accounting_change_feed"
        " WHERE provider = ? AND seq > ? ORDER BY seq",
        (provider, after_seq)).fetchall()


def test_862_rebuild_wipe_fences_claude_until_its_own_walk_completes(env):
    """Detects a wipe that leaves Claude `ready` while the walk refills it
    (or relies on the older writer's conservative fence, which feeds one
    delete per row): a reader would publish partial values, and the projector
    would replay O(history) retractions instead of one `full` event. Also
    detects a full, non-targeted rebuild walk that does not complete the
    rebuild it started (P3-8): Claude would stay frozen until the next
    sync."""
    ns, tmp_path, conn, probe = _rm_open(env)
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(_rm_line(1) + _rm_line(2))
    try:
        ns["_cctally_cache"].sync_cache(conn)
        _rm_arm(conn)
        before = _rm_state(probe, "claude")
        assert before[0] == "ready"
        samples = []
        after_commit = {"flag": False}

        def trace(sql):
            if after_commit["flag"]:
                after_commit["flag"] = False
                samples.append((_rm_state(probe, "claude"), probe.execute(
                    "SELECT COUNT(*) FROM session_entries").fetchone()[0]))
            if sql.lstrip().upper().startswith("COMMIT"):
                after_commit["flag"] = True

        conn.set_trace_callback(trace)
        try:
            ns["_cctally_cache"].sync_cache(conn, rebuild=True)
        finally:
            conn.set_trace_callback(None)
        after = _rm_state(probe, "claude")
        assert (after[0], after[2]) == ("ready", "writer")
        assert after[1] != before[1] and after[3] != before[3]
        assert after[5] == before[5] + 1
        assert samples, "non-vacuity: the rebuild made no commit"
        states = [state[0] for state, _rows in samples]
        assert "rebuilding" in states, samples
        for state, rows in samples[states.index("rebuilding"):]:
            if state[0] == "ready":
                assert rows == 2, samples   # never ready while partial
        ops = _rm_feed_ops(probe, "claude", before[4])
        assert ops.count(("cache_meta", "full")) == 1
        assert ("session_entries", "delete") not in ops
        ns["_cctally_cache"].sync_cache(conn)
        assert _rm_state(probe, "claude")[:2] == ("ready", after[1])
    finally:
        probe.close()
        conn.close()


def test_862_truncation_escalation_completes_on_the_next_no_op_walk(env):
    """Detects an escalation wipe that is fed row by row with Claude still
    `ready` (partial values served mid-walk), and a completion that needs the
    verdict write to change a row (the escalation walk already wrote it, so
    Claude would stay `rebuilding` for good)."""
    ns, tmp_path, conn, probe = _rm_open(env)
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    jsonl = pdir / "s.jsonl"
    jsonl.write_text(_rm_line(1) + _rm_line(2))
    try:
        ns["_cctally_cache"].sync_cache(conn)
        _rm_arm(conn)
        before = _rm_state(probe, "claude")
        jsonl.write_text(_rm_line(3))
        ns["_cctally_cache"].sync_cache(conn)
        after = _rm_state(probe, "claude")
        assert (after[0], after[2]) == ("rebuilding", "writer")
        assert ("session_entries", "delete") not in _rm_feed_ops(
            probe, "claude", before[4])
        assert probe.execute(
            "SELECT 1 FROM cache_meta WHERE key = ?",
            (_RM_VERDICTS[0],)).fetchone() is not None
        ns["_cctally_cache"].sync_cache(conn)
        assert _rm_state(probe, "claude")[:2] == ("ready", after[1])
    finally:
        probe.close()
        conn.close()


def test_862_orphan_verdict_deletion_does_not_trip_the_fence(env):
    """Detects a 054 writer's verdict deletion without the transaction-local
    writer marker: the conservative fence (meant for older writers) would
    re-mint the epoch and force every projector to rebuild whenever a
    worktree is deleted."""
    ns, tmp_path, conn, probe = _rm_open(env)
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "a.jsonl").write_text(_rm_line(1))
    (pdir / "b.jsonl").write_text(_rm_line(2))
    try:
        ns["_cctally_cache"].sync_cache(conn)
        _rm_arm(conn)
        before = _rm_state(probe, "claude")
        (pdir / "b.jsonl").unlink()
        samples = _rm_sample_commits(conn, probe, "claude")
        try:
            ns["_cctally_cache"].sync_cache(conn)
        finally:
            conn.set_trace_callback(None)
        assert samples, "non-vacuity: the orphan walk made no commit"
        assert probe.execute(
            "SELECT 1 FROM cache_meta WHERE key = ?",
            (_RM_VERDICTS[0],)).fetchone() is None
        assert all(sample[0] == "ready" for sample in samples), samples
        now = _rm_state(probe, "claude")
        assert now[:4] + now[5:] == before[:4] + before[5:]
    finally:
        probe.close()
        conn.close()


def test_862_rows_changed_ignores_trigger_writes(env, capsys):
    """Detects `rows_changed` counted from `total_changes`, which also counts
    the armed feed's trigger writes: the `cache-sync` progress line ("N rows
    changed") would change once the feed is armed."""
    ns, tmp_path, conn, probe = _rm_open(env)
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    jsonl = pdir / "s.jsonl"
    jsonl.write_text(_rm_line(1))
    try:
        ns["_cctally_cache"].sync_cache(conn)
        with jsonl.open("a") as fh:
            fh.write(_rm_line(2))
        unarmed = ns["_cctally_cache"].sync_cache(conn).rows_changed
        _rm_arm(conn)
        head = _rm_state(probe, "claude")[4]
        with jsonl.open("a") as fh:
            fh.write(_rm_line(3))
        armed = ns["_cctally_cache"].sync_cache(conn).rows_changed
        assert ("session_entries", "insert") in _rm_feed_ops(
            probe, "claude", head), "non-vacuity: the feed must be armed"
        assert unarmed == armed == 1
    finally:
        probe.close()
        conn.close()


def test_862_codex_withdrawal_reverts_this_walks_readiness(env, monkeypatch):
    """Detects a Codex completion withdrawn after its finalization committed
    `ready` (an exception in a later stage) that leaves Codex `ready` with no
    completion key: readers would serve a Codex walk that never certified."""
    ns, tmp_path, conn, probe = _rm_open(env)
    codex_home = tmp_path / ".codex"
    rollout = (codex_home / "sessions" / "2026" / "07" / "20"
               / "rollout-modern-full.jsonl")
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(
        pathlib.Path(__file__).resolve().parent / "fixtures" / "codex-parity"
        / "v1" / "rollouts" / "modern-full.jsonl", rollout)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cache = ns["_cctally_cache"]
    real = cache._record_codex_container_status
    seen = []

    def fail_after_completion(c, *args, **kwargs):
        seen.append(c.execute("SELECT 1 FROM cache_meta WHERE key = ?",
                              (_RM_CODEX_COMPLETE,)).fetchone() is not None)
        raise RuntimeError("injected failure after the completion stage")

    try:
        _rm_arm(conn)
        assert _rm_state(probe, "codex")[0] == "rebuilding"
        monkeypatch.setattr(cache, "_record_codex_container_status",
                            fail_after_completion)
        with pytest.raises(RuntimeError):
            cache.sync_codex_cache(conn)
        assert seen == [True], "non-vacuity: the walk must certify first"
        assert probe.execute("SELECT 1 FROM cache_meta WHERE key = ?",
                             (_RM_CODEX_COMPLETE,)).fetchone() is None
        state = _rm_state(probe, "codex")
        assert state[:2] == ("rebuilding", "tok0")
        monkeypatch.setattr(cache, "_record_codex_container_status", real)
        cache.sync_codex_cache(conn)
        assert _rm_state(probe, "codex")[:2] == ("ready", "tok0")
        # An ordinary later deletion of the key (a walk that is not
        # full-complete) never reverts.
        conn.execute("DELETE FROM cache_meta WHERE key = ?",
                     (_RM_CODEX_COMPLETE,))
        conn.commit()
        assert _rm_state(probe, "codex")[0] == "ready"
    finally:
        probe.close()
        conn.close()


def _rm_args(*, rebuild=False):
    return argparse.Namespace(rebuild=rebuild, source="claude",
                              prune_orphans=False, prune_conversations=False)


def test_862_cache_sync_drains_the_projector_through_its_head(env, capsys):
    """Detects an explicit `cache-sync` that never registers the real
    applier, so it neither drains the projector through the head its walks
    committed (P3-10) nor, after `--rebuild`, serves the rebuilt provider
    (P3-8)."""
    ns, tmp_path, monkeypatch = env
    import _cctally_read_model_owner as owner
    owner.register_applier(None)
    owner._FENCES.clear()
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "s.jsonl").write_text(_rm_line(1) + _rm_line(2))
    probe = None
    try:
        assert ns["cmd_cache_sync"](_rm_args()) == 0
        probe = sqlite3.connect(str(ns["_cctally_core"].CACHE_DB_PATH))
        token = _rm_state(probe, "claude")[1]

        def served():
            state = _rm_state(probe, "claude")
            assert state[0] == "ready", state
            row = probe.execute(
                "SELECT generation, applied_seq, feed_epoch"
                " FROM read_model_generations WHERE provider = 'claude'"
                " AND state = 'active'").fetchone()
            assert row is not None, "no active Claude generation"
            assert (row[1], row[2]) == (state[4], state[3]), (row, state)
            return row[0]

        generation = served()
        assert ns["cmd_cache_sync"](_rm_args(rebuild=True)) == 0
        capsys.readouterr()
        assert _rm_state(probe, "claude")[1] != token
        assert served() != generation
        with (pdir / "s.jsonl").open("a") as fh:
            fh.write(_rm_line(3))
        assert ns["cmd_cache_sync"](_rm_args()) == 0
        served()
    finally:
        if probe is not None:
            probe.close()
        owner.register_applier(None)
        owner._FENCES.clear()


@pytest.mark.parametrize("error", [sqlite3.OperationalError("locked"),
                                   ValueError("bad")])
def test_862_cache_sync_logs_an_arming_failure_silently(env, capsys, error):
    """Detects an owner phase whose failure `cache-sync` swallows without a
    trace (P3-9), crashes on (a non-SQLite error), or prints (its output
    must stay byte-identical)."""
    ns, _tmp_path, monkeypatch = env
    import _cctally_read_model_owner as owner

    def boom(conn, **kw):
        raise error

    monkeypatch.setattr(owner, "arm_owner_phase", boom)
    conn = ns["open_cache_db"]()
    capsys.readouterr()          # the store's own first-open notices
    try:
        ns["_cctally_cache"]._cache_sync_read_model_owner_phase(conn)
        assert not conn.in_transaction
    finally:
        conn.close()
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")
    log = ns["_cctally_core"].HOOK_TICK_LOG_PATH
    text = log.read_text() if log.exists() else ""
    assert "op=read-model-arm result=" in text
    assert type(error).__name__ in text
