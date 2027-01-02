"""cmd_cache_sync: --rebuild aggregates a non-zero exit on lock contention
(was silently exit 0); --prune-orphans runs the helper and reports."""
from __future__ import annotations
import argparse, contextlib, fcntl, json, os, pathlib, shutil, sqlite3, subprocess, sys
import pytest
from conftest import load_script, redirect_paths
from _old_conversation_store import old_store
from _transcript_seed import index_transcripts

from _retention_fixtures import (
    LAUNCH_TIMEOUT_S,
    SWITCH,
    assert_holds_expired,
    counts,
    fork,
    seed,
    stage,
    write_retention,
)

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


@pytest.mark.parametrize("rebuild", [False, True],
                         ids=["routine", "rebuild"])
def test_transcripts_that_cannot_be_read_keep_the_costs(env, capsys, rebuild):
    """Detects a transcript index that cannot be worked on now (another process
    still has the store of an older version open) taking the costs down with
    it, or a rebuild without its transcripts being told as a success."""
    ns, tmp_path, _monkeypatch = env
    _write_claude_entry(tmp_path)
    args = argparse.Namespace(
        source="claude", rebuild=rebuild, prune_orphans=False,
        prune_conversations=False,
    )
    with old_store(ns["_cctally_core"].CONVERSATIONS_DB_PATH):
        assert ns["cmd_cache_sync"](args) == int(rebuild)
        err = capsys.readouterr().err
        assert "claude transcript index incomplete: another cctally process" in err
        assert "core accounting/quota sync is complete" in err
        with contextlib.closing(ns["open_cache_db"]()) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM session_entries").fetchone()[0] == 1
    args.rebuild = False
    assert ns["cmd_cache_sync"](args) == 0
    assert "claude transcripts done: 1 new record(s)" in capsys.readouterr().err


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
    index_transcripts("claude")
    shutil.rmtree(pdir)
    args = argparse.Namespace(source="claude", rebuild=False, prune_orphans=True)
    rc = ns["cmd_cache_sync"](args)
    assert rc == 0
    assert "pruned 1 orphaned file" in capsys.readouterr().err.lower()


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
    index_transcripts("claude")
    shutil.rmtree(pdir)
    args = argparse.Namespace(source="all", rebuild=False, prune_orphans=True)
    rc = ns["cmd_cache_sync"](args)
    assert rc == 0
    assert "pruned 1 orphaned file" in capsys.readouterr().err.lower()


def _shown_sessions() -> list:
    from _lib_transcript_reader import open_reader
    with open_reader("claude") as reader:
        return [row[0] for row in reader.execute(
            "SELECT DISTINCT session_id FROM conversation_messages ORDER BY 1")]


@pytest.mark.parametrize("retention_days, said, shown", [
    (90, "pruned transcripts older than 90d: claude 1 conversation(s) / "
         "1 record(s)", ["fresh"]),
    (0, "transcript retention is disabled", ["fresh", "old"]),
])
def test_prune_conversations_cli(env, capsys, retention_days, said, shown):
    """The user's own prune (#313 P3). Far-past / far-future timestamps keep
    the assertion time-independent (the command uses real `now`)."""
    ns, tmp_path, _monkeypatch = env
    # #965: deletion is this test's subject, so it opts into retention
    # explicitly, after the transcripts were read without one.
    ns["save_config"]({"conversation": {"retention_days": 0}})
    pdir = tmp_path / ".claude" / "projects" / "-p"
    pdir.mkdir()
    for sid, ts in (("old", "2020-01-01T00:00:00.000Z"),
                    ("fresh", "2099-01-01T00:00:00.000Z")):
        (pdir / f"{sid}.jsonl").write_text(json.dumps({
            "type": "user", "uuid": f"u-{sid}", "sessionId": sid,
            "timestamp": ts, "message": {"role": "user", "content": "hi"},
        }) + "\n")
    index_transcripts("claude")
    assert _shown_sessions() == ["fresh", "old"]
    ns["save_config"]({"conversation": {"retention_days": retention_days}})
    capsys.readouterr()

    args = argparse.Namespace(
        source="all", rebuild=False, prune_orphans=False, prune_conversations=True)
    assert ns["cmd_cache_sync"](args) == 0
    assert said in capsys.readouterr().err
    assert _shown_sessions() == shown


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


# ── #965 T4: the real CLI under the test default, with deletion controls ──

@pytest.mark.parametrize("window", [None], ids=["test-default"])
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


def test_862_a_cut_transcript_leaves_the_provider_ready(env):
    """Detects a cut transcript that makes every reader wait for a rebuild of
    all Claude rows, or that retracts the turns of the others (#945)."""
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
        assert after[:3] == before[:3] and after[3] == before[3]
        assert ("session_entries", "delete") not in _rm_feed_ops(
            probe, "claude", before[4])
        assert probe.execute(
            "SELECT 1 FROM cache_meta WHERE key = ?",
            (_RM_VERDICTS[0],)).fetchone() is not None
        assert conn.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone() == (3,)
    finally:
        probe.close()
        conn.close()


def test_862_orphan_verdict_deletion_does_not_trip_the_fence(env, monkeypatch):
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
        # #945: only a file whose state could not be written takes the verdict.
        cache = ns["_cctally_cache"]
        monkeypatch.setattr(
            cache, "observe_sources",
            lambda *_a, **_k: cache.ObservationResult(contended=True))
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
