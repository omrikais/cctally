"""_prune_orphaned_cache_entries: safe whole-dir prune vs the three
residual gates (A session-id shared, B a file the transcript index never had,
C surviving key overlap), and what a missing file does to the walk-complete
marker."""
from __future__ import annotations
import json, os
import pytest
from conftest import load_script, redirect_paths


def _assistant(msg_id, req_id, *, uuid=None, out=10, ts="2026-07-01T00:00:00Z"):
    obj = {
        "type": "assistant", "timestamp": ts, "requestId": req_id,
        "sessionId": None,
        "message": {"id": msg_id, "model": "claude-opus-4-7",
                    "usage": {"input_tokens": 0, "output_tokens": out,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}},
    }
    if uuid is not None:
        obj["uuid"] = uuid
        obj["parentUuid"] = None
    return obj


def _write(path, sid, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    out = []
    for ln in lines:
        ln = dict(ln); ln["sessionId"] = sid
        out.append(json.dumps(ln))
    path.write_text("\n".join(out) + "\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    projects = tmp_path / ".claude" / "projects"
    conn = ns["open_cache_db"]()
    import _cctally_transcript_lifecycle as lifecycle
    import _cctally_update
    monkeypatch.setattr(lifecycle, "_DRAIN_SECONDS", 0)
    monkeypatch.setattr(_cctally_update, "_spawn_detached", lambda _cmd: True)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    yield ns, conn, projects
    conn.close()


def _sync(ns, conn, *, index=True):
    """``index``: also read the transcripts into the index, whose records
    prove what a file was counted with (#945)."""
    ns["sync_cache"](conn)
    if index:
        import _cctally_transcript_lifecycle as lifecycle
        lifecycle.owner_pass("claude")


def _counts(conn, path):
    return (
        conn.execute("SELECT count(*) FROM session_files WHERE path=?", (path,)).fetchone()[0],
        conn.execute("SELECT count(*) FROM session_entries WHERE source_path=?", (path,)).fetchone()[0],
    )


def test_safe_whole_dir_prune(env):
    ns, conn, projects = env
    orphan = projects / "-proj-gone" / "s1.jsonl"
    _write(orphan, "S1", [_assistant("m1", "r1", uuid="u1"),
                          _assistant("m2", "r2", uuid="u2")])
    _sync(ns, conn)
    assert _counts(conn, str(orphan)) == (1, 2)
    import shutil; shutil.rmtree(orphan.parent)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 1 and res.pruned_entries == 2
    assert res.residual_paths == []
    assert _counts(conn, str(orphan)) == (0, 0)


def test_residual_gate_a_shared_session(env):
    ns, conn, projects = env
    live = projects / "-proj-live" / "a.jsonl"
    gone = projects / "-proj-gone" / "b.jsonl"
    _write(live, "S9", [_assistant("m1", "r1", uuid="u1")])
    _write(gone, "S9", [_assistant("m2", "r2", uuid="u2")])
    _sync(ns, conn)
    import os; os.remove(gone)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 0
    assert str(gone) in res.residual_paths


def test_residual_gate_c_surviving_key(env):
    ns, conn, projects = env
    # Different session ids (Gate A passes) but the surviving file physically
    # shares (m1,r1) — Gate C must catch it. Force ingest order so the shared
    # deduped session_entries row pins to `gone` (first inserter), making Gate
    # C's own-key scan deterministically find it under a surviving path.
    live = projects / "-proj-live" / "a.jsonl"
    gone = projects / "-proj-gone" / "b.jsonl"
    _write(gone, "GONE", [_assistant("m1", "r1", uuid="u1b")])
    _sync(ns, conn)              # pins (m1,r1) -> gone
    _write(live, "LIVE", [_assistant("m1", "r1", uuid="u1")])
    _sync(ns, conn)
    import os; os.remove(gone)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 0 and str(gone) in res.residual_paths
    # Safety invariant: the shared cost row survives (never dropped).
    assert conn.execute("SELECT count(*) FROM session_entries WHERE msg_id='m1' AND req_id='r1'").fetchone()[0] == 1


def test_residual_gate_b_never_indexed(env):
    ns, conn, projects = env
    gone = projects / "-proj-gone" / "b.jsonl"
    _write(gone, "SOLO", [_assistant("m1", "r1", uuid="u1")])
    _sync(ns, conn, index=False)
    assert _counts(conn, str(gone))[1] == 1
    import os; os.remove(gone)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 0 and str(gone) in res.residual_paths
    assert res.refusals == {"no_evidence": 1}


def test_marker_survives_a_missing_file_and_its_prune(env):
    """#945: a missing file is settled in the table of the source states, so
    it no longer makes every sync read all transcripts' places again."""
    ns, conn, projects = env
    keep = projects / "-proj-keep" / "k.jsonl"
    gone = projects / "-proj-gone" / "g.jsonl"
    _write(keep, "KEEP", [_assistant("m9", "r9", uuid="u9")])
    _write(gone, "GONE", [_assistant("m1", "r1", uuid="u1")])
    _sync(ns, conn)
    import os; os.remove(gone)
    _sync(ns, conn)
    assert conn.execute("SELECT 1 FROM cache_meta WHERE key='claude_ingest_walk_complete'").fetchone() is not None
    assert ns["_prune_orphaned_cache_entries"](
        conn, lock_timeout=None).pruned_files == 1
    _sync(ns, conn)
    assert conn.execute("SELECT 1 FROM cache_meta WHERE key='claude_ingest_walk_complete'").fetchone() is not None


def test_null_session_id_residual(env):
    ns, conn, projects = env
    gone = projects / "-proj-gone" / "n.jsonl"
    _write(gone, "SID", [_assistant("m1", "r1", uuid="u1")])
    _sync(ns, conn)
    conn.execute("UPDATE session_files SET session_id=NULL WHERE path=?", (str(gone),))
    conn.commit()
    import os; os.remove(gone)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 0 and str(gone) in res.residual_paths


def test_contended_returns_without_mutating(env):
    ns, conn, projects = env
    import fcntl
    gone = projects / "-proj-gone" / "c.jsonl"
    _write(gone, "CID", [_assistant("m1", "r1", uuid="u1")])
    _sync(ns, conn)
    import os; os.remove(gone)
    lock_path = ns["_cctally_core"].CACHE_LOCK_PATH
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = open(lock_path, "w")
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=0.1)
        assert res.contended is True
        assert res.pruned_files == 0
        # Untouched: the orphan row is still tracked.
        assert conn.execute("SELECT count(*) FROM session_files WHERE path=?", (str(gone),)).fetchone()[0] == 1
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN); holder.close()


# ---------------------------------------------------------------------------
# #195 review gate P2a. Cache migration 030 arms the cache-write-split re-walk
# by zeroing every per-file cursor. Both orphan gates read `size_bytes` as the
# "this path had ingested bytes" bit (`_prune_orphaned_cache_entries` and
# sync_cache's detect-only leg), and a path no longer on disk is never revisited
# by the re-walk — so a blanket `size_bytes = 0` would erase that bit
# PERMANENTLY and turn both gates into no-ops for every pre-upgrade orphan.
# ---------------------------------------------------------------------------

def _arm_030(ns, conn):
    handler = next(m.handler for m in ns["_CACHE_MIGRATIONS"]
                   if m.name == "030_session_entries_cache_creation_split")
    handler(conn)
    return handler


def test_030_leaves_a_deleted_path_prunable(env):
    ns, conn, projects = env
    orphan = projects / "-proj-gone" / "s1.jsonl"
    _write(orphan, "S1", [_assistant("m1", "r1", uuid="u1"),
                          _assistant("m2", "r2", uuid="u2")])
    _sync(ns, conn)
    assert _counts(conn, str(orphan)) == (1, 2)
    import shutil; shutil.rmtree(orphan.parent)
    _arm_030(ns, conn)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 1 and res.pruned_entries == 2, (
        "030 destroyed the orphan evidence: --prune-orphans can never reclaim "
        "this path again")
    assert _counts(conn, str(orphan)) == (0, 0)


def test_030_leaves_a_deleted_path_visible_to_sync_detection(env):
    """The D5a leg: sync_cache must still see the missing file after 030 has
    armed the re-walk, and give it its state (#945)."""
    ns, conn, projects = env
    live = projects / "-proj-live" / "a.jsonl"
    gone = projects / "-proj-gone" / "b.jsonl"
    _write(live, "S8", [_assistant("m1", "r1", uuid="u1")])
    _write(gone, "S9", [_assistant("m2", "r2", uuid="u2")])
    _sync(ns, conn)
    assert conn.execute(
        "SELECT 1 FROM cache_meta WHERE key='claude_ingest_walk_complete'"
    ).fetchone() is not None, "guard: the clean walk must have set the marker"
    import os; os.remove(gone)
    _arm_030(ns, conn)
    _sync(ns, conn)
    assert conn.execute(
        "SELECT path, state FROM transcript_source_state"
    ).fetchall() == [(str(gone), "missing_pending")], (
        "030 hid the orphan from sync_cache's detect-only leg")


def test_030_does_not_invent_orphans_for_never_ingested_rows(env):
    """The inverse hazard: a `size_bytes = 0` row holds no session_entries, so
    its absence from disk leaves no orphan. Fixtures deliberately seed such
    rows; 030 must not promote them into orphan candidates."""
    ns, conn, projects = env
    live = projects / "-proj-live" / "a.jsonl"
    _write(live, "S8", [_assistant("m1", "r1", uuid="u1")])
    _sync(ns, conn)
    conn.execute(
        "INSERT INTO session_files(path, size_bytes, mtime_ns, last_byte_offset, "
        "last_ingested_at) VALUES('/nowhere/synthetic.jsonl', 0, 0, 0, '2026-07-25T00:00:00Z')")
    conn.commit()
    _arm_030(ns, conn)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 0 and res.residual_paths == []


# ---------------------------------------------------------------------------
# #944 L2 / spec 5.6: the prune deletes accounting rows, so it links every
# unlinked one (an old writer's stamp) to a journaled decision first. The
# dashboard's automatic self-heal calls the function directly; the operator's
# form is `cache-sync --prune-orphans`.
# ---------------------------------------------------------------------------

def _old_writer_orphan(ns, conn, projects):
    """Sync one transcript as a writer that knows nothing of attribution
    decisions (its row is stamped A and unlinked), then remove it."""
    import _cctally_claude_attribution as G
    from test_claude_account_attribution import _login
    gone = projects / "-proj-gone" / "o.jsonl"
    _write(gone, "OLD", [_assistant("m1", "r1", uuid="u1")])
    text = gone.read_text()
    a = _login("A")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(G, "schema_present", lambda _conn: False)
        _sync(ns, conn)
    assert conn.execute(
        "SELECT account_key, attribution_decision_key FROM session_entries"
    ).fetchall() == [(a, None)]
    import shutil; shutil.rmtree(gone.parent)
    return gone, text, a


def _prune(ns, conn, how):
    if how == "direct":
        return ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    args = ns["build_parser"]().parse_args(
        ["cache-sync", "--source", "claude", "--prune-orphans"])
    return args.func(args)


@pytest.mark.parametrize("how", ["direct"])
def test_prune_links_unlinked_rows_before_deleting_them(env, how):
    """Detects: a prune deleting an old writer's stamped row with no decision,
    so the restored transcript re-ingests under whoever is logged in then."""
    from test_claude_account_attribution import _login
    ns, conn, projects = env
    gone, text, a = _old_writer_orphan(ns, conn, projects)
    _login("B")
    _prune(ns, conn, how)
    assert _counts(conn, str(gone)) == (0, 0)
    assert conn.execute(
        "SELECT account_key, basis FROM claude_cost_decisions"
    ).fetchall() == [(a, "preserved_history")]
    gone.parent.mkdir(parents=True)
    gone.write_text(text)
    _sync(ns, conn)
    assert conn.execute(
        "SELECT e.account_key FROM session_entries e JOIN claude_cost_decisions"
        " d ON d.decision_key = e.attribution_decision_key"
    ).fetchall() == [(a,)]


def test_prune_with_an_unwritable_journal_prunes_nothing(env, monkeypatch,
                                                          capsys):
    """Detects: a prune deleting rows whose decisions it could not journal."""
    import _cctally_journal as jr
    ns, conn, projects = env
    gone, _text, _a = _old_writer_orphan(ns, conn, projects)

    def boom(*_a, **_k):
        raise OSError(30, "Read-only file system")
    monkeypatch.setattr(jr, "append_records", boom)
    capsys.readouterr()
    assert _prune(ns, conn, "cli") == 1
    assert ("[cache-sync] prune-orphans skipped: the cctally journal could not"
            " be written.") in capsys.readouterr().err
    assert _counts(conn, str(gone)) == (1, 1)


# ---------------------------------------------------------------------------
# #916: a full walk whose only defect is residual orphan rows (since #945 a
# missing file whose state could not be written) writes the
# `claude_ingest_walk_orphan_residual` token instead of the walk-complete
# marker. The accounting frontier accepts either; every other reader of the
# marker (the upgrade gate, the dashboard debug state) still sees it absent.
# ---------------------------------------------------------------------------

_MARKER = "claude_ingest_walk_complete"
_TOKEN = "claude_ingest_walk_orphan_residual"


def _meta(conn, key):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def _residual_store(ns, conn, projects, monkeypatch):
    """Two surviving transcripts and one deleted one, whose state cannot be
    written while ``observe_sources`` is replaced."""
    import _cctally_cache as cache
    keep = projects / "-proj-keep" / "k.jsonl"
    other = projects / "-proj-keep" / "o.jsonl"
    gone = projects / "-proj-gone" / "g.jsonl"
    _write(keep, "KEEP", [_assistant("mk", "rk", uuid="uk")])
    _write(other, "OTHER", [_assistant("mo", "ro", uuid="uo")])
    _write(gone, "GONE", [_assistant("mg", "rg", uuid="ug")])
    _sync(ns, conn)
    assert _meta(conn, _MARKER) is not None, "guard: the store starts complete"
    monkeypatch.setattr(cache, "observe_sources",
                        lambda *_a, **_k: cache.ObservationResult(contended=True))
    import os; os.remove(gone)
    return keep, other, gone


def _append(path, sid, *lines):
    with path.open("a") as fh:
        for ln in lines:
            ln = dict(ln); ln["sessionId"] = sid
            fh.write(json.dumps(ln) + "\n")


def test_a_residual_only_walk_leaves_the_marker_absent(env, monkeypatch):
    """#916 A7. Detects: certifying the frontier by writing the walk-complete
    marker over orphan rows, which would let the upgrade gate stamp the
    008/009/010 recomputes over data that no longer has a source."""
    ns, conn, projects = env
    keep, other, gone = _residual_store(
        ns, conn, projects, monkeypatch)
    stats = ns["sync_cache"](conn)

    assert _meta(conn, _TOKEN) is not None
    assert _meta(conn, _MARKER) is None
    assert stats.full_walk_complete is False
    assert stats.full_walk_residual_only is True
    assert stats.orphan_residual_count == 1
    assert json.loads(_meta(conn, _TOKEN))["orphans"] == 1
    import _cctally_db as db
    with pytest.raises(db.MigrationGateNotMet):
        db._gate_001_post_ingest_completed(conn, [projects], data_present=True)


def test_identical_residual_walks_write_nothing_and_a_changed_set_rewrites_once(
        env, monkeypatch):
    """#916 A8 (#901 W8). Detects: a residual-only walk rewriting its token on
    every dashboard tick, and a changed orphan set leaving a stale token."""
    ns, conn, projects = env
    keep, other, gone = _residual_store(
        ns, conn, projects, monkeypatch)
    ns["sync_cache"](conn)
    first = _meta(conn, _TOKEN)
    assert first is not None

    before = conn.total_changes
    ns["sync_cache"](conn)
    assert conn.total_changes == before, "an identical residual-only walk wrote"
    assert _meta(conn, _TOKEN) == first

    import os; os.remove(other)
    ns["sync_cache"](conn)
    second = _meta(conn, _TOKEN)
    assert second != first
    assert json.loads(second)["orphans"] == 2
    assert json.loads(second)["fingerprint"] != json.loads(first)["fingerprint"]

    before = conn.total_changes
    ns["sync_cache"](conn)
    assert conn.total_changes == before, "the rewritten token was rewritten again"
    assert _meta(conn, _TOKEN) == second


def test_residual_token_lifecycle(env, monkeypatch):
    """#916 A9. Detects: a targeted live-tail walk disturbing the token, and a
    cleared residual leaving the token beside the marker it replaces."""
    ns, conn, projects = env
    import _cctally_cache as cache
    observe = cache.observe_sources
    keep, other, gone = _residual_store(
        ns, conn, projects, monkeypatch)
    ns["sync_cache"](conn)
    token = _meta(conn, _TOKEN)
    assert token is not None

    _append(keep, "KEEP", _assistant("mk2", "rk2", uuid="uk2"))
    targeted = ns["sync_cache"](conn, only_paths={str(keep)})
    assert targeted.targeted_clean and targeted.files_processed == 1, targeted
    assert _meta(conn, _TOKEN) == token, "a targeted walk touched the token"
    assert _meta(conn, _MARKER) is None

    monkeypatch.setattr(cache, "observe_sources", observe)
    res = ns["_prune_orphaned_cache_entries"](conn, lock_timeout=None)
    assert res.pruned_files == 1 and res.residual_paths == [], res
    stats = ns["sync_cache"](conn)
    assert stats.full_walk_complete and not stats.full_walk_residual_only
    assert _meta(conn, _MARKER) is not None
    assert _meta(conn, _TOKEN) is None, "the marker and the token are exclusive"
