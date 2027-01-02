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


def _estimate(env, scope=None):
    conn = _cache_conn(env)
    try:
        return (env.pred.estimate_pass_work(conn, "codex-accounting", scope),
                env.pred.is_bulk_pass(conn, "codex-accounting", scope,
                                      rebuild=False))
    finally:
        conn.close()


def _is_bulk(env, conn, scope=None):
    return env.pred.is_bulk_pass(conn, "codex-accounting", scope,
                                 rebuild=False)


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


# ── classifier and sync agreement (Review Focus 2) ───────────────────────


def test_the_sync_takes_its_rebuild_branch_exactly_when_classified(env):
    """The sync records the reason of the branch it took, and it equals what
    its classifier reported on the same store just before. Detects the
    predicate and the sync drifting apart (a rebuild run in-process, or a
    child spawned for a pass that rebuilds nothing)."""
    env.rollout("cv", "c-cv", 1)
    _sync_accounting(env)
    conn = _cache_conn(env)
    try:
        assert env.cache.classify_codex_accounting_rebuild(
            conn, rebuild=False) is None
        assert env.cache.sync_codex_cache(conn).rebuild_reason is None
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
    estimate, bulk = _estimate(env)
    assert estimate.unknown_compressed == 0, estimate
    assert bulk == (False, "")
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


def test_a_container_that_failed_to_decode_is_no_work_until_it_changes(env):
    """A compressed container whose bytes fail to decode is skipped by the
    walk on every pass and gets no cursor, so it reads as unknown work. The
    skipping pass reports its exact fingerprint; once memoized, the same
    container counts nothing, and any change to it makes it unknown work
    again. Detects a child spawned on every pass for a corrupt container no
    walk can read."""
    logical, container = _corrupt_container(env, "bad")
    conn = _cache_conn(env)
    try:
        assert _is_bulk(env, conn) == (True, "unknown_compressed")
        stats = env.cache.sync_codex_cache(conn)
        fp = env.cache._select_codex_container(logical).fingerprint
        assert stats.decode_error_containers == [fp], stats
        env.pred.remember_decode_errors(stats)
        assert _is_bulk(env, conn) == (False, "")
        with open(container, "ab") as fh:
            fh.write(b"\0" * 16)
        assert _is_bulk(env, conn) == (True, "unknown_compressed")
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


def test_a_replay_its_sync_refuses_stays_in_process_until_it_clears(
        env, monkeypatch):
    """A byte-zero replay that the sync refuses and keeps, here for compressed
    history it cannot decode, is not bulk; the in-process sync refuses as it
    would in a child, and the marker survives. Once the condition clears the
    same marker is bulk again. Detects a bulk child spawned on every pass for
    a replay it can never perform."""
    import _lib_codex_rollout_container as rc
    env.rollout("keep", "c-keep", 1)
    source = env.rollout("zr", "c-zr", 2)
    container = source.path.with_name(source.path.name + ".zst")
    container.write_bytes(zstd_bytes(source.path.read_bytes()))
    os.unlink(source.path)
    _sync_accounting(env)
    conn = _cache_conn(env)
    try:
        marker = env.cache.CODEX_REPLAY_FROM_ZERO_KEY
        _meta(conn, marker)
        resolve = rc.resolve_zstd_backend
        monkeypatch.setattr(rc, "resolve_zstd_backend", lambda: rc.UNAVAILABLE)
        assert _is_bulk(env, conn) == (False, "")
        assert env.cache.codex_accounting_sync_refusal(
            conn, rebuild=False, targeted=False) == "decoder-unavailable"
        stats = env.cache.sync_codex_cache(conn)
        assert stats.rebuild_refused == "decoder-unavailable", stats
        assert conn.execute("SELECT 1 FROM cache_meta WHERE key=?",
                            (marker,)).fetchone(), "the refusal kept no marker"
        monkeypatch.setattr(rc, "resolve_zstd_backend", resolve)
        assert _is_bulk(env, conn) == (True, "replay_pending")
    finally:
        conn.close()


def test_a_file_the_walk_holds_on_every_pass_counts_no_work(env, monkeypatch):
    """A full walk never reads a discovered path whose retained identity the
    prune scope refuses (``protected_paths``: here no root is recognizable),
    and writes no cursor for it, so the estimate counts it as no work. When
    the root is recognizable again the work counts again. Detects a child
    spawned on every pass for bytes no walk will read."""
    logical = env.rollout("cv", "c-cv", 1).path
    _sync_accounting(env)
    conn = _cache_conn(env)
    try:
        _grow_sparse(logical, env.pred.BULK_PASS_MIN_BYTES)
        recognizable = env.cache._codex_file_is_recognizable
        monkeypatch.setattr(env.cache, "_codex_file_is_recognizable",
                            lambda path: False)

        def cursor():
            return conn.execute(
                "SELECT last_byte_offset, container_size_bytes "
                "FROM codex_session_files WHERE path=?",
                (str(logical),)).fetchone()
        estimate = env.pred.estimate_pass_work(conn, "codex-accounting", None)
        assert (estimate.total, estimate.unknown_compressed) == (0, 0), \
            estimate
        assert _is_bulk(env, conn) == (False, "")
        before = cursor()
        env.cache.sync_codex_cache(conn)
        assert cursor() == before, "the walk read a file it holds"
        monkeypatch.setattr(env.cache, "_codex_file_is_recognizable",
                            recognizable)
        assert _is_bulk(env, conn) == (True, "estimate")
    finally:
        conn.close()


# ── the transcript indexes (#945) ────────────────────────────────────────


def test_only_a_visit_with_much_to_read_leaves_the_dashboard(
        env, tmp_path, monkeypatch):
    """Detects a first index, or a backlog, that is read inside the dashboard,
    which keeps that memory for as long as it runs; and a child started at
    every look through the folders although there is nothing to read, or
    because an old store that another process has open keeps the visit from
    its work."""
    from _transcript_seed import index_transcripts
    import _cctally_core
    import _cctally_transcript_migration as migration

    projects = tmp_path / "home" / ".claude" / "projects" / "p"
    projects.mkdir(parents=True)
    path = projects / "s.jsonl"
    path.write_text(json.dumps({
        "type": "user", "uuid": "u1", "sessionId": "s1",
        "timestamp": "2026-06-01T00:00:00.000Z", "cwd": "/home/u/p",
        "message": {"role": "user", "content": "prompt"}}) + "\n")
    old = pathlib.Path(_cctally_core.CONVERSATIONS_DB_PATH)
    old.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(old).close()
    old.touch()
    with monkeypatch.context() as held:
        held.setattr(migration, "prepare_store",
                     lambda: migration.PrepareResult("waiting", "open"))
        assert not env.pred.is_bulk_visit("claude")
    old.unlink()
    assert env.pred.is_bulk_visit("claude")
    index_transcripts("claude")
    assert not env.pred.is_bulk_visit("claude")
    _grow_sparse(path, env.pred.BULK_PASS_MIN_BYTES - 1)
    assert not env.pred.is_bulk_visit("claude")
    _grow_sparse(path, 1)
    assert env.pred.is_bulk_visit("claude")


# ── #1218 §§5.5, 5.8: a targeted estimate's reads, a full one's pauses ─────


def test_a_targeted_estimate_reads_only_its_own_rows(env, monkeypatch):
    """#1218. Detects a targeted pass, one every few seconds, that reads the
    cursor of every retained source to size one file (12,220 rows at full
    size). And a pass misrouted because a cursor was missed: every file here
    has one unread byte, so a row the read drops counts its whole file. 401
    paths take more than one statement."""
    paths = [env.sessions / f"rollout-{i}.jsonl" for i in range(410)]
    conn = _cache_conn(env)
    try:
        for path in paths:
            path.write_bytes(b"x" * 100)
        conn.executemany(
            "INSERT INTO codex_session_files (path, size_bytes, mtime_ns, "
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
                conn, "codex-accounting", {str(path) for path in scope})
            assert (estimate.unread, estimate.retired,
                    estimate.unknown_compressed) == (len(scope), 0, 0)
            assert read == [len(scope)]
    finally:
        conn.close()


def test_a_full_codex_estimate_spends_nothing_of_its_callers_bound(
        tmp_path, monkeypatch):
    """#1218. Detects an estimate that spends the allowance of the locked
    walk that follows it."""
    from test_conversation_sync_loop_bound import _PacedCodex

    paced = _PacedCodex(tmp_path, monkeypatch)
    import _lib_bulk_predicate as pred

    conn = paced.open()
    try:
        with paced.pacer.owner_unit(), paced.pacer.safe_region(), \
                paced.pacer.bounded(0.3):
            pred.estimate_pass_work(conn, "codex-accounting", None)
            assert paced.process._cap_left() == 0.3
        assert paced.events == []
    finally:
        conn.close()
