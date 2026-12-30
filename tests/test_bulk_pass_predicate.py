"""#1157 spec §3.2 (§6 test 2): which passes leave the dashboard.

The bulk predicate decides, just before each sync call, whether the pass runs
in an exiting child. A wrong answer either keeps corpus-scale work (and its
memory) inside the dashboard for the process's life, or spawns a child for
every recurring no-op walk. These tests pin the predicate's two tests over
real stores and real Codex/Claude trees under ``tmp_path``:

- the rebuild/replay classifiers, which each sync also consults, so the
  predicate and the sync's own branch can never disagree;
- the work estimate at its 64 MiB boundary, against the pass's committed
  cursors (identity, retirement, compressed containers), which never reads or
  decodes a file. Sizes are made with sparse files, so nothing large is
  written.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sqlite3
import sys

import pytest

from conftest import redirect_paths
from test_901_sync_transactions import Env, _no_detached_drains  # noqa: F401
from _codex_zstd_fixtures import zstd_bytes

BIN_DIR = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch)
    redirect_paths(e.ns, monkeypatch, tmp_path / "home")
    import _lib_bulk_predicate
    e.pred = _lib_bulk_predicate
    # The decode-error memo is process state; each test starts empty.
    forget = getattr(_lib_bulk_predicate, "forget_decode_errors", None)
    if forget is not None:
        forget()
        monkeypatch.setattr(_lib_bulk_predicate, "_DECODE_ERRORS", set())
    return e


def _cache_conn(env):
    return env.ns["open_cache_db"]()


def _sync_accounting(env):
    conn = _cache_conn(env)
    try:
        return env.cache.sync_codex_cache(conn)
    finally:
        conn.close()


def _grow_sparse(path: pathlib.Path, extra: int) -> None:
    with open(path, "r+b") as fh:
        fh.truncate(path.stat().st_size + extra)


def _estimate(env, scope=None, operation="codex-accounting"):
    conn = (_cache_conn(env) if operation == "codex-accounting"
            else env.ns["open_conversations_db"]())
    try:
        return (env.pred.estimate_pass_work(conn, operation, scope),
                env.pred.is_bulk_pass(conn, operation, scope, rebuild=False))
    finally:
        conn.close()


# ── the work estimate ────────────────────────────────────────────────────


def test_the_64_mib_boundary_counts_unread_bytes_against_the_cursor(env):
    """64 MiB − 1 of unread bytes stays in-process and 64 MiB leaves. Detects
    a threshold off by one, or an estimate that counts committed bytes again
    (every recurring full walk over a large current store would spawn)."""
    rollout = env.rollout("boundary", "c-boundary", 2)
    _sync_accounting(env)
    estimate, bulk = _estimate(env)
    assert estimate.total == 0 and bulk == (False, ""), estimate
    _grow_sparse(rollout.path, env.pred.BULK_PASS_MIN_BYTES - 1)
    estimate, bulk = _estimate(env)
    assert estimate.unread == env.pred.BULK_PASS_MIN_BYTES - 1, estimate
    assert bulk == (False, "")
    _grow_sparse(rollout.path, 1)
    estimate, bulk = _estimate(env)
    assert estimate.unread == env.pred.BULK_PASS_MIN_BYTES, estimate
    assert bulk == (True, "estimate")
    # The targeted plan's scope is its exact path set.
    estimate, bulk = _estimate(env, scope={str(rollout.path)})
    assert estimate.unread == env.pred.BULK_PASS_MIN_BYTES
    assert bulk == (True, "estimate")


def test_a_changed_identity_counts_the_whole_file(env):
    """A same-path replacement (new inode) re-reads from byte zero, so its
    whole size is unread work. Detects an estimate that trusts the stored
    offset across a replacement and under-counts a re-read."""
    rollout = env.rollout("ident", "c-ident", 3)
    _sync_accounting(env)
    size = rollout.path.stat().st_size
    copy = rollout.path.with_name("copy.tmp")
    shutil.copyfile(rollout.path, copy)
    os.replace(copy, rollout.path)
    estimate, _bulk = _estimate(env)
    assert estimate.unread == size, (estimate, size)


@pytest.mark.parametrize("cursor", ["remounted"])
def test_a_remount_or_a_cursor_without_identity_keeps_the_offset(env, cursor):
    """The walks' rule decides a replacement
    (`_lib_ingest_frontier.source_identity_replaced`: the inode decides, the
    device only corroborates, a missing inode is no evidence). A remount gives
    every file a new `st_dev` with no file changed, and a cursor written before
    #769 S6 / #777 carries no identity; the walk keeps either cursor's offset
    and never rewrites it for an unchanged file. Detects an estimate that
    counts such files as wholly unread: every recurring pass after a remount
    or an upgrade is then bulk, and its child finds nothing to do (observed on
    the full-size removal arm: all three writers, every tick, 18 minutes)."""
    plain = env.rollout("remount", "c-remount", 3)
    source = env.rollout("remount-zst", "c-remount-zst", 2)
    container = source.path.with_name(source.path.name + ".zst")
    container.write_bytes(zstd_bytes(source.path.read_bytes()))
    os.unlink(source.path)
    _sync_accounting(env)
    conn = _cache_conn(env)
    try:
        conn.execute(
            "UPDATE codex_session_files SET device_id = device_id + 1"
            if cursor == "remounted" else
            "UPDATE codex_session_files SET device_id = NULL, inode = NULL")
        conn.commit()
    finally:
        conn.close()
    estimate, bulk = _estimate(env)
    assert (estimate.unread, estimate.unknown_compressed) == (0, 0), estimate
    assert bulk == (False, "")
    # Growth under either cursor still counts only the new bytes.
    _grow_sparse(plain.path, env.pred.BULK_PASS_MIN_BYTES)
    estimate, bulk = _estimate(env)
    assert estimate.unread == env.pred.BULK_PASS_MIN_BYTES, estimate
    assert bulk == (True, "estimate")


def test_the_claude_estimate_reads_its_own_cursor_table(env, tmp_path):
    """The Claude conversation pass's unread bytes come from its own
    transcript tree and cursor table. Detects an estimate wired to the wrong
    enumeration source or cursor table (a Claude backlog never leaving)."""
    projects = tmp_path / "home" / ".claude" / "projects" / "p"
    projects.mkdir(parents=True)
    path = projects / "s.jsonl"
    path.write_text("{}\n")
    _grow_sparse(path, env.pred.BULK_PASS_MIN_BYTES)
    estimate, bulk = _estimate(env, operation="claude-conversations")
    assert estimate.unread == env.pred.BULK_PASS_MIN_BYTES + 3, estimate
    assert bulk == (True, "estimate")


@pytest.mark.parametrize("evidence", ["size_only"])
def test_a_copied_claude_transcript_keeps_its_offset(env, tmp_path, evidence):
    """The Claude conversation walk's unchanged test (#789 spec 5.6) is the
    size alone for a cursor without ctime evidence, and size, mtime, ctime
    and inode with it; any other change goes to the incarnation resolver,
    which decides continuity from the file's content, never from its
    identity. A transcript tree copied to a new disk or restored from a
    clone (new inode and device, same bytes) therefore keeps every offset.
    Detects an estimate that applies the Codex identity rule to Claude
    transcripts: every recurring pass is then bulk by ``estimate`` and its
    child finds nothing to do (observed on the full-size forced arm: a
    Claude conversation child every ~127 s for 45 minutes)."""
    projects = tmp_path / "home" / ".claude" / "projects" / "p"
    projects.mkdir(parents=True)
    path = projects / "s.jsonl"
    path.write_text("".join(json.dumps({
        "type": "user", "uuid": f"u{i}", "sessionId": "s1",
        "timestamp": f"2026-06-01T00:00:0{i}.000Z", "cwd": "/home/u/p",
        "message": {"role": "user", "content": f"prompt {i}"}}) + "\n"
        for i in range(3)))
    conn = env.ns["open_conversations_db"]()
    try:
        env.cache.sync_claude_conversations(conn)
        (offset,) = conn.execute(
            "SELECT last_byte_offset FROM conversation_source_files"
            " WHERE path = ?", (str(path),)).fetchone()
        assert offset == path.stat().st_size
        copy = path.with_name("s.tmp")
        shutil.copy2(path, copy)
        os.replace(copy, path)
        if evidence == "size_only":
            conn.execute(
                "UPDATE conversation_source_files SET source_ctime_ns = NULL")
            conn.commit()
        estimate, bulk = _estimate(env, operation="claude-conversations")
        assert estimate.unread == 0, estimate
        assert bulk == (False, "")
        # The walk agrees, and after it the estimate still finds nothing.
        env.cache.sync_claude_conversations(conn)
        estimate, bulk = _estimate(env, operation="claude-conversations")
        assert (estimate.unread, bulk) == (0, (False, "")), estimate
        # Growth still counts only the new bytes.
        _grow_sparse(path, env.pred.BULK_PASS_MIN_BYTES)
        estimate, bulk = _estimate(env, operation="claude-conversations")
        assert estimate.unread == env.pred.BULK_PASS_MIN_BYTES, estimate
        assert bulk == (True, "estimate")
    finally:
        conn.close()


# ── the classifiers ──────────────────────────────────────────────────────


def _meta(conn, key, value="1"):
    conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, ?)",
                 (key, value))
    conn.commit()


def test_the_codex_accounting_replay_makes_a_whole_tree_pass_bulk(env):
    """The cache-side replay makes the Codex accounting walk bulk; a targeted
    pass, which the sync answers with a deferral (no walk at all), is not,
    however much its scope holds. Detects a replay left in-process (the
    corpus re-read inside the dashboard), or a targeted pass that spawns a
    child which only defers, on every pass the marker stands."""
    rollout = env.rollout("m", "c-m", 1)
    _sync_accounting(env)
    _grow_sparse(rollout.path, env.pred.BULK_PASS_MIN_BYTES)
    conn = _cache_conn(env)
    try:
        _meta(conn, env.cache.CODEX_REPLAY_FROM_ZERO_KEY)
        assert env.cache.classify_codex_accounting_rebuild(
            conn, rebuild=False) == "replay_pending"
        assert env.pred.is_bulk_pass(conn, "codex-accounting", None,
                                     rebuild=False) == (True, "replay_pending")
        assert env.pred.is_bulk_pass(conn, "codex-accounting",
                                     {str(rollout.path)},
                                     rebuild=False) == (False, "")
        assert env.pred.is_bulk_pass(conn, "codex-accounting", None,
                                     rebuild=True) == (True, "rebuild_arg")
    finally:
        conn.close()


def _conversation_store(env):
    env.rollout("cv", "c-cv", 1)
    _sync_accounting(env)
    conn = env.ns["open_conversations_db"]()
    env.cache.sync_codex_conversations(conn)
    return conn


@pytest.mark.parametrize("operation, key, value, reason", [("codex-conversations", "conversation_rebuild_codex_pending", "1", "replay_pending"), ("claude-conversations", "conversation_rebuild_claude_pending", "1", "claude_rebuild_pending")])
def test_each_conversation_marker_makes_the_pass_bulk(
        env, operation, key, value, reason):
    """Each marker a conversation sync consumes (the pending rebuilds, the
    contract rebuild, the byte-zero replay, the resumable from-zero flags)
    makes its whole-tree pass bulk. Detects a corpus replay that stays inside
    the dashboard."""
    conn = _conversation_store(env)
    try:
        _meta(conn, getattr(env.cache, key, key), value)
        classify = (env.cache.classify_codex_conversation_rebuild
                    if operation == "codex-conversations"
                    else env.cache.classify_claude_conversation_rebuild)
        assert classify(conn, rebuild=False) == reason
        assert env.pred.is_bulk_pass(conn, operation, None,
                                     rebuild=False) == (True, reason)
    finally:
        conn.close()


# ── classifier and sync agreement (Review Focus 2) ───────────────────────


@pytest.mark.parametrize("operation, key, value", [
        ("codex-accounting", None, None),
    ])
def test_each_sync_takes_its_rebuild_branch_exactly_when_classified(
        env, operation, key, value):
    """The sync records the reason of the branch it took, and it equals what
    its classifier reported on the same store just before. Detects the
    predicate and the sync drifting apart (a rebuild run in-process, or a
    child spawned for a pass that rebuilds nothing)."""
    conn = _conversation_store(env)
    conn.close()
    if operation == "codex-accounting":
        conn = _cache_conn(env)
        classify = env.cache.classify_codex_accounting_rebuild
        sync = env.cache.sync_codex_cache
    else:
        conn = env.ns["open_conversations_db"]()
        if operation == "codex-conversations":
            classify = env.cache.classify_codex_conversation_rebuild
            sync = env.cache.sync_codex_conversations
        else:
            classify = env.cache.classify_claude_conversation_rebuild
            sync = env.cache.sync_claude_conversations
    try:
        if key is not None:
            _meta(conn, getattr(env.cache, key, key), value)
        expected = classify(conn, rebuild=False)
        assert (expected is None) == (key is None), expected
        stats = sync(conn)
        assert stats.rebuild_reason == expected, (stats, expected)
    finally:
        conn.close()


def test_without_a_decoder_compressed_containers_are_no_work(env, monkeypatch):
    """With no zstd decoder (Python before 3.14 without `backports.zstd`) the
    walks skip every compressed container (`decoder-unavailable`) and write no
    cursor for it, so its decoded size is never recorded. Detects an estimate
    that keeps such a container unknown: every whole-tree pass of both Codex
    writers then goes to a child that skips it again, on every tick. Once a
    decoder is available the container is unknown work again (the walk will
    decode it), so a large one still leaves the dashboard."""
    import _lib_codex_rollout_container as rc
    rollout = env.rollout("nodec", "c-nodec", 2)
    container = rollout.path.with_name(rollout.path.name + ".zst")
    container.write_bytes(zstd_bytes(rollout.path.read_bytes()))
    os.unlink(rollout.path)
    resolve = rc.resolve_zstd_backend
    monkeypatch.setattr(rc, "resolve_zstd_backend", lambda: rc.UNAVAILABLE)
    _sync_accounting(env)
    for operation in ("codex-accounting", "codex-conversations"):
        estimate, bulk = _estimate(env, operation=operation)
        assert estimate.unknown_compressed == 0, (operation, estimate)
        assert bulk == (False, ""), operation
    monkeypatch.setattr(rc, "resolve_zstd_backend", resolve)
    estimate, bulk = _estimate(env)
    assert estimate.unknown_compressed == 1, estimate
    assert bulk == (True, "unknown_compressed")


def _corrupt_container(env, name):
    """A compressed rollout whose stream is cut in half: every decoder fails
    on it (`decode-error`), on every pass."""
    rollout = env.rollout(name, f"c-{name}", 3)
    container = rollout.path.with_name(rollout.path.name + ".zst")
    blob = zstd_bytes(rollout.path.read_bytes())
    container.write_bytes(blob[:len(blob) // 2])
    os.unlink(rollout.path)
    return rollout.path, container


@pytest.mark.parametrize("operation", ["codex-accounting"])
def test_a_container_that_failed_to_decode_is_no_work_until_it_changes(
        env, operation):
    """A compressed container whose bytes fail to decode is skipped by the
    walk on every pass and gets no cursor, so it reads as unknown work. The
    skipping pass reports its exact fingerprint; once memoized, the same
    container counts nothing, and any change to it makes it unknown work
    again. Detects a child spawned on every pass for a corrupt container no
    walk can read."""
    logical, container = _corrupt_container(env, "bad")
    _conversation_store(env).close()
    conn = _open_for(env, operation)
    try:
        assert env.pred.is_bulk_pass(conn, operation, None, rebuild=False) \
            == (True, "unknown_compressed")
        stats = (env.cache.sync_codex_cache if operation == "codex-accounting"
                 else env.cache.sync_codex_conversations)(conn)
        fp = env.cache._select_codex_container(logical).fingerprint
        assert stats.decode_error_containers == [fp], stats
        env.pred.remember_decode_errors(stats)
        assert env.pred.is_bulk_pass(conn, operation, None,
                                     rebuild=False) == (False, "")
        with open(container, "ab") as fh:
            fh.write(b"\0" * 16)
        assert env.pred.is_bulk_pass(conn, operation, None, rebuild=False) \
            == (True, "unknown_compressed")
    finally:
        conn.close()


def test_a_replay_refused_for_a_corrupt_container_stays_in_process(env):
    """A byte-zero replay over history holding a container that fails to
    decode: the predicate cannot know without decoding, so the first pass is
    bulk; its sync refuses (`decode-error`) and reports the fingerprint, and
    with that memoized the refused replay stays in-process until the
    container changes. Detects a child spawned on every pass for a replay
    the preflight refuses each time."""
    env.rollout("ok", "c-ok", 1)
    logical, container = _corrupt_container(env, "bad")
    conn = _cache_conn(env)
    try:
        _meta(conn, env.cache.CODEX_REPLAY_FROM_ZERO_KEY)
        assert env.pred.is_bulk_pass(conn, "codex-accounting", None,
                                     rebuild=False) == (True, "replay_pending")
        stats = env.cache.sync_codex_cache(conn)
        fp = env.cache._select_codex_container(logical).fingerprint
        assert (stats.rebuild_refused, stats.decode_error_containers) == (
            "decode-error", [fp]), stats
        env.pred.remember_decode_errors(stats)
        assert env.pred.is_bulk_pass(conn, "codex-accounting", None,
                                     rebuild=False) == (False, "")
        with open(container, "ab") as fh:
            fh.write(b"\0" * 16)
        assert env.pred.is_bulk_pass(conn, "codex-accounting", None,
                                     rebuild=False) == (True, "replay_pending")
    finally:
        conn.close()


# ── refusals keep a pass in-process (the governing rule of §3.2) ─────────
#
# A predicate input that a successful child pass never clears makes every
# recurring pass a child that does nothing. Each refusal below keeps the
# marker it refuses, so the pass must stay in-process (where the refusal is
# cheap) until the condition clears, and be bulk again after.


def _refusal_fn(env, operation):
    return getattr(env.cache, {
        "codex-accounting": "codex_accounting_sync_refusal",
        "codex-conversations": "codex_conversation_sync_refusal",
        "claude-conversations": "claude_conversation_sync_refusal",
    }[operation])


def _open_for(env, operation):
    return (_cache_conn(env) if operation == "codex-accounting"
            else env.ns["open_conversations_db"]())


@pytest.mark.parametrize("operation, refusal", [
        ("codex-accounting", "decoder-unavailable"),
    ])
def test_a_replay_its_sync_refuses_stays_in_process_until_it_clears(
        env, monkeypatch, operation, refusal):
    """A byte-zero replay that the sync refuses and keeps — compressed
    history it cannot decode, a prune partition that refuses a retained
    identity, or (accounting) a malformed replay record that makes every
    writer decline — is not bulk; the in-process sync refuses as it would
    in a child, and the marker survives. Once the condition clears the same
    marker is bulk again. Detects a bulk child spawned on every pass for a
    replay it can never perform."""
    import _lib_codex_rollout_container as rc
    keep = env.rollout("keep", "c-keep", 1)
    hidden_dir = env.provider / "sessions" / "2026" / "07" / "21"
    if refusal == "decoder-unavailable":
        source = env.rollout("zr", "c-zr", 2)
        container = source.path.with_name(source.path.name + ".zst")
        container.write_bytes(zstd_bytes(source.path.read_bytes()))
        os.unlink(source.path)
    elif refusal == "prune_refused":
        hidden_dir.mkdir(parents=True)
        shutil.copyfile(keep.path, hidden_dir / "rollout-hidden.jsonl")
    _conversation_store(env).close()
    cache_conn = _cache_conn(env)
    conn = _open_for(env, operation)
    try:
        if operation == "codex-accounting":
            _meta(conn, env.cache.CODEX_REPLAY_FROM_ZERO_KEY)
            marker, reason = env.cache.CODEX_REPLAY_FROM_ZERO_KEY, \
                "replay_pending"
            if refusal == "replay_malformed":
                _meta(conn, env.cache.CODEX_HEAL_WALK_KEY, "not-a-record")
        else:
            _meta(conn, env.cache.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY)
            marker, reason = (env.cache.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY,
                              "replay_from_zero")
        resolve = rc.resolve_zstd_backend
        if refusal == "decoder-unavailable":
            monkeypatch.setattr(rc, "resolve_zstd_backend",
                                lambda: rc.UNAVAILABLE)
        elif refusal == "prune_refused":
            shutil.rmtree(hidden_dir)
        assert env.pred.is_bulk_pass(conn, operation, None,
                                     rebuild=False) == (False, "")
        assert _refusal_fn(env, operation)(
            conn, rebuild=False, targeted=False) == (
                "replay_pending" if refusal == "replay_malformed"
                else refusal)
        sync = (env.cache.sync_codex_cache if operation == "codex-accounting"
                else env.cache.sync_codex_conversations)
        stats = sync(conn)
        if refusal == "decoder-unavailable":
            assert stats.rebuild_refused == refusal, stats
        elif refusal == "prune_refused":
            assert stats.prune_refused, stats
        else:
            assert stats.deferred_reason == "replay_pending", stats
        assert conn.execute("SELECT 1 FROM cache_meta WHERE key=?",
                            (marker,)).fetchone(), "the refusal kept no marker"
        # The condition clears: the same marker is bulk again.
        if refusal == "decoder-unavailable":
            monkeypatch.setattr(rc, "resolve_zstd_backend", resolve)
        elif refusal == "prune_refused":
            hidden_dir.mkdir(parents=True)
        else:
            conn.execute("DELETE FROM cache_meta WHERE key=?",
                         (env.cache.CODEX_HEAL_WALK_KEY,))
            conn.commit()
        assert env.pred.is_bulk_pass(conn, operation, None,
                                     rebuild=False) == (True, reason)
    finally:
        conn.close()
        cache_conn.close()


_CURSOR_TABLE = {"codex-accounting": "codex_session_files",
                 "codex-conversations": "codex_conversation_source_files"}


@pytest.mark.parametrize("operation", ["codex-accounting"])
@pytest.mark.parametrize("hold", ["protected"])
def test_a_file_the_walks_hold_on_every_pass_counts_no_work(
        env, monkeypatch, operation, hold):
    """A full walk never reads a discovered path whose retained identity the
    prune scope refuses (``protected_paths``: here no root is recognizable),
    nor a compressed container whose verification rejected exactly its
    current fingerprint; neither ever gets a cursor write, so the estimate
    counts them as no work. When the hold ends (the root is recognizable
    again, or the container changes) the work counts again. Detects a child
    spawned on every pass for bytes no walk will read."""
    if hold == "rejected":
        source = env.rollout("rj", "c-rj", 2)
        container = source.path.with_name(source.path.name + ".zst")
        container.write_bytes(zstd_bytes(source.path.read_bytes()))
        os.unlink(source.path)
        logical = source.path
    else:
        logical = None
    _conversation_store(env).close()
    table = _CURSOR_TABLE[operation]
    conn = _open_for(env, operation)
    try:
        if hold == "protected":
            logical = env.rollouts["cv"].path
            _grow_sparse(logical, env.pred.BULK_PASS_MIN_BYTES)
            recognizable = env.cache._codex_file_is_recognizable
            monkeypatch.setattr(env.cache, "_codex_file_is_recognizable",
                                lambda path: False)
        else:
            with open(container, "ab") as fh:
                fh.write(zstd_bytes(b"\n" * 4096))
            current = env.cache._select_codex_container(logical).fingerprint
            assert conn.execute(
                f"UPDATE {table} SET container_state='unverified', "
                "pending_container_fingerprint=? WHERE path=?",
                (current.to_json(), str(logical))).rowcount == 1
            conn.commit()

        def cursor():
            return conn.execute(
                f"SELECT last_byte_offset, container_size_bytes FROM {table} "
                "WHERE path=?", (str(logical),)).fetchone()
        estimate = env.pred.estimate_pass_work(conn, operation, None)
        assert (estimate.total, estimate.unknown_compressed) == (0, 0), \
            estimate
        assert env.pred.is_bulk_pass(conn, operation, None,
                                     rebuild=False) == (False, "")
        before = cursor()
        (env.cache.sync_codex_cache if operation == "codex-accounting"
         else env.cache.sync_codex_conversations)(conn)
        assert cursor() == before, "the walk read a file it holds"
        if hold == "protected":
            monkeypatch.setattr(env.cache, "_codex_file_is_recognizable",
                                recognizable)
            expected = (True, "estimate")
        else:
            with open(container, "ab") as fh:
                fh.write(zstd_bytes(b"\n" * 4096))
            expected = (True, "unknown_compressed")
        assert env.pred.is_bulk_pass(conn, operation, None,
                                     rebuild=False) == expected
    finally:
        conn.close()


# ── #1218 §§5.5, 5.8: a targeted estimate's reads, a full one's pauses ─────


def _claude_history(tmp_path, count):
    projects = tmp_path / "home" / ".claude" / "projects" / "p"
    projects.mkdir(parents=True)
    return [projects / f"s{index}.jsonl" for index in range(count)]


@pytest.mark.parametrize("operation", ["codex-accounting"])
def test_a_targeted_estimate_reads_only_its_own_rows(
        env, tmp_path, monkeypatch, operation):
    """#1218. Detects a targeted pass, one every few seconds, that reads the
    cursor of every retained source to size one file (12,220 rows at full
    size). And a pass misrouted because a cursor was missed: every file here
    has one unread byte, so a row the read drops counts its whole file. 401
    paths take more than one statement."""
    table = env.pred._CURSOR_TABLES[operation]
    paths = (_claude_history(tmp_path, 410)
             if operation == "claude-conversations"
             else [env.sessions / f"rollout-{i}.jsonl" for i in range(410)])
    conn = _open_for(env, operation)
    try:
        for path in paths:
            path.write_bytes(b"x" * 100)
        conn.executemany(
            f"INSERT INTO {table} (path, size_bytes, mtime_ns, "
            "last_byte_offset, last_ingested_at) "
            "VALUES (?, 99, 1, 99, '2026-07-20T00:00:00Z')",
            [(str(path),) for path in paths])
        conn.commit()
        read = []
        real = env.pred._read_cursors

        def counted(*args, **kwargs):
            rows = real(*args, **kwargs)
            read.append(len(rows))
            return rows

        monkeypatch.setattr(env.pred, "_read_cursors", counted)
        for scope in (paths[:401], paths[:1], []):
            del read[:]
            estimate = env.pred.estimate_pass_work(
                conn, operation, {str(path) for path in scope})
            assert (estimate.unread, estimate.retired,
                    estimate.unknown_compressed) == (len(scope), 0, 0)
            assert read == [len(scope)]
    finally:
        conn.close()


def _paced_estimate(tmp_path, monkeypatch, **kwargs):
    from test_conversation_sync_loop_bound import _PacedCodex

    paced = _PacedCodex(tmp_path, monkeypatch, **kwargs)
    import _lib_bulk_predicate

    paced.conn = paced.open("conversation")
    return paced, _lib_bulk_predicate


@pytest.mark.parametrize("state", ["caller's bound"])
def test_a_full_codex_estimate_pauses_only_where_it_may(
        tmp_path, monkeypatch, state):
    """#1218. Detects an estimate that spends the allowance of the locked
    walk that follows it, or that holds a transaction open while it sleeps,
    though its caller declared the region safe."""
    paced, pred = _paced_estimate(tmp_path, monkeypatch)
    conn = paced.conn

    class _Opaque:
        """A wrapper that cannot say whether a transaction is open."""

        def execute(self, *args):
            return conn.execute(*args)

    try:
        if state == "open":
            conn.execute("BEGIN")
        with paced.pacer.owner_unit(), paced.pacer.safe_region():
            if state == "caller's bound":
                with paced.pacer.bounded(0.3):
                    pred.estimate_pass_work(conn, "codex-conversations", None)
                    assert paced.process._cap_left() == 0.3
            else:
                pred.estimate_pass_work(
                    conn if state == "open" else _Opaque(),
                    "codex-conversations", None)
        assert paced.events == []
    finally:
        conn.close()
