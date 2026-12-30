"""#302 Task 4 — pricing-fingerprint auto-invalidation of the rollup.

The rail now reads MATERIALIZED cost off the conversation_sessions rollup (Task
3/5) instead of recomputing it live per request. So a pricing change (a pricing
sync bumping PRICING_SNAPSHOT_DATE, or a cctally upgrade) would leave untouched
sessions' stored cost stale until a manual `cache-sync --rebuild`. The
fingerprint auto-invalidation self-heals it: on the flock-held rollup-maintenance
block, if the stored fingerprint != the current PRICING_SNAPSHOT_DATE, arm the
full backfill + advance the stored fingerprint (one committed txn); the existing
full-recompute-then-drop-flag machinery re-derives every session's cost.

Crash-safety is unchanged: the durable backfill flag remains the recompute
signal, so advancing the fingerprint on arm cannot strand stale cost.
"""
import contextlib
import dataclasses
import datetime as dt
import json
import pathlib
import shutil
import sqlite3
import sys

import pytest

from conftest import (  # type: ignore
    load_script,
    redirect_paths,
)

FLAG = "conversation_sessions_backfill_pending"
FP = "conversation_sessions_pricing_fp"


def _asst_line(uuid, msg_id, req_id, text, *, session_id, ts,
               model="claude-opus-4-8"):
    return json.dumps({
        "type": "assistant", "uuid": uuid, "sessionId": session_id,
        "requestId": req_id, "timestamp": ts,
        "message": {
            "role": "assistant", "id": msg_id, "model": model,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 1000, "output_tokens": 500,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
        },
    }) + "\n"


def _bin_on_path(ns):
    bin_dir = str(pathlib.Path(ns["__file__"]).resolve().parent)
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)


def _get_meta(conn, key):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _reopened(cache, conn):
    """Close the store and open it again, returning the fresh connection.

    Every assertion about a refusal must read through a connection that did NOT
    make the write. `sqlite3` runs in implicit-transaction mode, so an uncommitted
    INSERT is visible to its own connection and to nobody else, and
    `Connection.close()` discards it. A refusal asserted through the writing
    connection therefore passes whether or not the record ever reached the file
    — which is exactly how the refused-rebuild path shipped without a commit.
    `_run_transcript_rebuild_worker` closes its connection and calls `os._exit(0)`
    immediately after `sync_claude_conversations` returns, so this reopen is the
    production sequence, not a synthetic one.
    """
    conn.close()
    return cache.open_conversations_db()


def _cache_module(tmp_path, monkeypatch):
    """The cache module with paths redirected, and no store.

    _pricing_write_authorized is a pure function over two date strings, so the
    cases below need no database at all; building a fully synced store for each
    of them was pure cost against the suite's wall time.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _bin_on_path(ns)
    import _cctally_cache as cache
    return cache


def _synced(tmp_path, monkeypatch, *, model="claude-opus-4-8"):
    """A synced, authoritative rollup (flag clear) over one priced session."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _bin_on_path(ns)
    import _cctally_cache as cache
    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True, exist_ok=True)
    (projects / "a.jsonl").write_text(
        _asst_line("a1", "ma1", "ra1", "hi", session_id="s1",
                   ts="2026-06-01T00:00:00Z", model=model))
    core = ns["open_cache_db"]()
    try:
        cache.sync_cache(core)
    finally:
        core.close()
    conn = ns["open_conversations_db"]()
    cache.sync_claude_conversations(conn)
    return cache, conn


def _synced_retained(tmp_path, monkeypatch, *, model="claude-opus-4-8"):
    """`_synced`, but with transcript retention disabled.

    A rebuild deliberately forces the configured retention pass, and these
    fixtures carry fixed 2026-06 timestamps, so under the production default a
    rebuild prunes the very rows the assertion counts. Left that way the test
    reports fixture expiry as a pricing-authorization defect.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _bin_on_path(ns)
    import _cctally_cache as cache
    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True, exist_ok=True)
    (projects / "a.jsonl").write_text(
        _asst_line("a1", "ma1", "ra1", "hi", session_id="s1",
                   ts="2026-06-01T00:00:00Z", model=model))
    core = ns["open_cache_db"]()
    try:
        cache.sync_cache(core)
    finally:
        core.close()
    conn = ns["open_conversations_db"]()
    cache.sync_claude_conversations(conn)
    return cache, conn


def test_sync_records_fingerprint_and_clears_flag(tmp_path, monkeypatch):
    """End-to-end wire-in: a stale fingerprint with NO new messages triggers a
    full re-derive on the next sync, updates a real stale Sonnet 5 cost, then
    clears the flag and records the fingerprint."""
    cache, conn = _synced(tmp_path, monkeypatch, model="claude-sonnet-5")
    try:
        # Recreate the materialized value produced by the superseded $3/$15
        # Sonnet 5 table: 1k input + 500 output = $0.0105. The retained source
        # entry remains untouched, so the fingerprint path must recompute it
        # through the current $2/$10 table to $0.007.
        conn.execute(
            "UPDATE conversation_sessions SET cost_usd=? WHERE session_id='s1'",
            (0.0105,),
        )

        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-08-25"))
        conn.commit()

        cache.sync_claude_conversations(conn)

        assert _get_meta(conn, FLAG) is None, "backfill flag consumed"
        assert _get_meta(conn, FP) == cache.PRICING_SNAPSHOT_DATE
        cost_after = conn.execute(
            "SELECT cost_usd FROM conversation_sessions WHERE session_id='s1'"
        ).fetchone()[0]
        assert cost_after == 0.007
        assert cost_after != 0.0105
    finally:
        conn.close()


@pytest.mark.parametrize("stored,process,expected", [
    (None,           "2026-09-02", True),
    ("2026-08-25",   "2026-09-02", True),
    ("2026-09-30",   "2026-09-02", False),
    ("STALE",        "2026-09-02", False),
])
def test_pricing_write_authorization_is_ordered_and_fails_closed(
        stored, process, expected, tmp_path, monkeypatch):
    # Mutation: `<=` widened to `!=`, or the except branch returning True.
    cache = _cache_module(tmp_path, monkeypatch)
    assert cache._pricing_write_authorized(stored, process) is expected


def test_unparseable_stored_fingerprint_is_refused_not_treated_as_old(
        tmp_path, monkeypatch):
    # The whole point of failing closed: a value this process cannot read was
    # written by a version it cannot reason about, which is exactly where
    # "my table must be newer" is least defensible.
    cache = _cache_module(tmp_path, monkeypatch)
    assert cache._pricing_write_authorized("STALE") is False


def test_a_stale_process_neither_overwrites_cost_nor_backdates_the_fingerprint(
        tmp_path, monkeypatch):
    """#705's reported oscillation, reproduced deterministically.

    A newer process has already derived and stored the correct cost. A process
    holding an OLDER pricing table then syncs. Before the fix it rewrote the
    cost from its stale table and stamped the fingerprint backwards; after it,
    both survive and the refusal is recorded.

    Mutation: reverting the comparison to a bare `!=`.
    """
    cache, conn = _synced(tmp_path, monkeypatch, model="claude-sonnet-5")
    try:
        conn.execute(
            "UPDATE conversation_sessions SET cost_usd=? WHERE session_id='s1'",
            (7.1149,))
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-09-30"))
        conn.commit()

        monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-08-25")
        cache.sync_claude_conversations(conn)

        cost = conn.execute(
            "SELECT cost_usd FROM conversation_sessions WHERE session_id='s1'"
        ).fetchone()[0]
        assert cost == 7.1149, "a stale process must not rewrite materialized cost"
        assert _get_meta(conn, FP) == "2026-09-30", \
            "a stale process must not stamp the fingerprint backwards"
        assert _get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY) is not None
    finally:
        conn.close()


def test_a_refused_process_leaves_the_backfill_flag_set(tmp_path, monkeypatch):
    """A newer process armed the flag and died. A stale successor must decline
    the FULL recompute and leave the flag for the next authorized process,
    rather than recomputing from its old table or declaring the rollup
    authoritative without having recomputed it.

    Mutation: clearing the flag unconditionally after the recompute call.
    """
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FLAG, "1"))
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-09-30"))
        conn.commit()

        monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-08-25")
        cache.sync_claude_conversations(conn)

        assert _get_meta(conn, FLAG) == "1", \
            "a refused process must not consume the backfill flag"
    finally:
        conn.close()


def test_an_authorized_process_recomputes_and_clears_both_keys(
        tmp_path, monkeypatch):
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FLAG, "1"))
        cache._record_pricing_write_refusal(conn, "2026-09-30")
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, cache.PRICING_SNAPSHOT_DATE))
        conn.commit()

        cache.sync_claude_conversations(conn)

        assert _get_meta(conn, FLAG) is None
        # #729: settled, not deleted. The tombstone is what distinguishes a
        # store that never refused from one that refused and recovered.
        settled = json.loads(_get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY))
        assert settled["active"] is False
    finally:
        conn.close()


def test_a_scoped_steady_state_sync_is_also_refused(tmp_path, monkeypatch):
    """Guarding only the arm helper would leave this path writing. The scoped
    branch is the steady-state one a running dashboard actually takes.

    Mutation: moving the guard from _recompute_conversation_sessions up into
    _arm_rollup_backfill_on_pricing_change only.
    """
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        conn.execute(
            "UPDATE conversation_sessions SET cost_usd=? WHERE session_id='s1'",
            (7.1149,))
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-09-30"))
        conn.commit()
        monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-08-25")

        assert cache._recompute_conversation_sessions(conn, {"s1"}) is False
        cost = conn.execute(
            "SELECT cost_usd FROM conversation_sessions WHERE session_id='s1'"
        ).fetchone()[0]
        assert cost == 7.1149
    finally:
        conn.close()


def test_rebuild_authorizes_before_it_destroys(tmp_path, monkeypatch):
    """The rebuild branch deletes conversation_sessions long before the pricing
    check is reached, so guarding only the recompute would let a stale process
    destroy correct cost and THEN be refused the rebuild — leaving an empty
    rollup, which is worse than the overwrite this issue is about.

    The refusal record must also be DURABLE. This path is the one the operator
    reaches through `cache-sync --rebuild`, which runs the sync in a forked
    worker that closes its connection and exits as soon as the sync returns, so
    a record written without a commit is discarded and `doctor
    pricing.conversation_rollup_writer` reports OK after a refused rebuild.
    Every assertion below therefore reads through a REOPENED store.

    Mutation: moving the authorization below the destructive clear, or dropping
    the commit that follows the refusal record on this path.
    """
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        conn.execute(
            "UPDATE conversation_sessions SET cost_usd=? WHERE session_id='s1'",
            (7.1149,))
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-09-30"))
        conn.commit()
        monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-08-25")

        stats = cache.sync_claude_conversations(conn, rebuild=True)

        assert stats.deferred_reason == "pricing_write_refused"
        conn = _reopened(cache, conn)
        rows = conn.execute(
            "SELECT COUNT(*) FROM conversation_sessions").fetchone()[0]
        assert rows > 0, "a refused rebuild must not empty the rollup"
        cost = conn.execute(
            "SELECT cost_usd FROM conversation_sessions WHERE session_id='s1'"
        ).fetchone()[0]
        assert cost == 7.1149
        assert _get_meta(conn, FP) == "2026-09-30"
        assert _get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY) is not None, \
            "the refused rebuild's record must survive the writing connection"
    finally:
        conn.close()


def _legacy_bridge_env(tmp_path, monkeypatch):
    """A cache.db carrying the PRE-028 conversation tables, so the compatibility
    bridge in _open_conversations_db_unlocked has something to import."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _bin_on_path(ns)
    import _cctally_cache as cache
    core = ns["open_cache_db"]()
    try:
        core.execute(
            "INSERT INTO conversation_messages"
            "(session_id,uuid,source_path,byte_offset,timestamp_utc,"
            " entry_type,text,blocks_json,cwd) "
            "VALUES('s9','u9','/legacy/a.jsonl',0,'2026-06-01T00:00:00Z',"
            "'assistant','hi','[]','/home/u/proj')")
        core.execute(
            "INSERT INTO conversation_sessions"
            "(session_id,msg_count,started_utc,last_activity_utc,cost_usd) "
            "VALUES('s9',1,'2026-06-01T00:00:00Z','2026-06-01T00:00:00Z',9.99)")
        core.commit()
    finally:
        core.close()
    return ns, cache


def test_the_legacy_bridge_does_not_inherit_materialized_cost(
        tmp_path, monkeypatch):
    """The bridge copied conversation_sessions including cost_usd straight from
    the attached legacy store, bypassing the recompute path, carrying no
    pricing comparison and copying no fingerprint. The rollup is fully
    derivable from the conversation_messages the bridge does import, so it
    arms the backfill instead of inheriting cost whose provenance is unknown.

    Mutation: restoring "conversation_sessions" to the copied table tuple.
    """
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        assert "conversation_sessions" not in cache._LEGACY_BRIDGE_TABLES
    finally:
        conn.close()


# --- The PRIMARY #705 scenario: a refusal against a CONVERGED store ---------
# Every case above pre-seeds the backfill flag, so none of them exercises the
# situation the issue actually describes: a newer process COMPLETED, which
# advanced the fingerprint AND cleared the flag, and only then does the stale
# long-running process keep ticking. With the flag clear,
# _rollup_authoritative() reads the rollup as authoritative while the refused
# process writes no row for a newly ingested session.


def _stale_process_over_a_converged_store(cache, conn, monkeypatch):
    """Converged store, newer fingerprint, this process holding an older table."""
    assert _get_meta(conn, FLAG) is None, "precondition: the store has converged"
    conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                 (FP, "2026-09-30"))
    conn.commit()
    monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-08-25")


def test_a_session_ingested_by_a_refused_process_stays_on_the_rail(
        tmp_path, monkeypatch):
    """The functional regression the guard would otherwise introduce.

    A refused process still ingests conversation_messages, but writes no rollup
    row. If the rollup still reads as authoritative, the new session is absent
    from the rail permanently — worse than the wrong cost this issue is about,
    because a later scoped recompute only covers sessions its OWN walk touched
    and this process already consumed those bytes.

    Mutation: dropping the arm from _arm_rollup_backfill_on_pricing_change.
    Like the case above, this does NOT pin the arm inside
    _recompute_conversation_sessions — that one has already short-circuited by
    the time this path reaches it.
    """
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        _stale_process_over_a_converged_store(cache, conn, monkeypatch)
        projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
        (projects / "b.jsonl").write_text(
            _asst_line("b1", "mb1", "rb1", "after the refusal",
                       session_id="s2", ts="2026-06-02T00:00:00Z"))

        cache.sync_claude_conversations(conn)

        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id='s2'"
        ).fetchone()[0] == 1, "a refused process still ingests messages"
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_sessions WHERE session_id='s2'"
        ).fetchone()[0] == 0, "and writes no rollup row for it"
        lq = cache._load_lib("_lib_conversation_query")
        page = lq.list_conversations(conn)
        listed = {row["session_id"] for row in page["conversations"]}
        assert "s2" in listed, \
            "the newly ingested session must stay visible through live aggregation"
    finally:
        conn.close()


def test_the_next_authorized_process_clears_the_flag_and_the_refusal_record(
        tmp_path, monkeypatch):
    """The documented remedy, end to end: restart the stale process and the
    warning clears on that tick.

    _clear_pricing_write_refusal is reachable only inside the pending-flag
    branch, so a refusal that armed nothing left a restarted current process
    taking the scoped branch and never clearing the record — doctor warned
    forever.

    Mutation: dropping the arm from the refusal paths.
    """
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        _stale_process_over_a_converged_store(cache, conn, monkeypatch)
        cache.sync_claude_conversations(conn)
        assert _get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY) is not None

        # The operator restarts the dashboard on a binary that is current with
        # the store.
        monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-09-30")
        cache.sync_claude_conversations(conn)

        assert _get_meta(conn, FLAG) is None, \
            "an authorized process consumes the flag its refusal armed"
        # #729: the record is SETTLED atomically with the flag, not deleted.
        # It survives as a tombstone carrying `active: false`, which is what
        # lets doctor tell "never refused" from "refused and recovered"; only
        # active episodes warn.
        settled = json.loads(_get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY))
        assert settled["active"] is False, \
            "and settles the refusal record atomically with it"
    finally:
        conn.close()


def test_a_refused_prune_on_a_converged_store_arms_the_backfill_flag(
        tmp_path, monkeypatch):
    """The arm inside _recompute_conversation_sessions, on one of the two
    production paths that reach it without passing through the arm helper
    first. The other is the legacy bridge in
    _import_legacy_conversation_rows, which
    test_the_legacy_bridge_leaves_the_rollup_authoritative_for_a_no_sync_reader
    and its siblings cover.

    `_prune_orphaned_cache_entries` deletes an orphan's conversation_messages
    and then re-derives the rollup for exactly the pruned session ids. It never
    calls _arm_rollup_backfill_on_pricing_change, so on a CONVERGED store (flag
    clear, stored fingerprint newer than this process's table) a refused
    re-derive that armed nothing would leave the rollup reading as
    authoritative while it still carries a row for a session whose messages
    were just deleted — a ghost the rail would serve forever.

    Mutation: dropping _arm_rollup_backfill_pending from the
    _recompute_conversation_sessions refusal branch.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _bin_on_path(ns)
    import _cctally_cache as cache
    projects = tmp_path / ".claude" / "projects"
    live_dir = projects / "-Users-u-live"
    gone_dir = projects / "-Users-u-gone"
    live_dir.mkdir(parents=True, exist_ok=True)
    gone_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "a.jsonl").write_text(
        _asst_line("a1", "ma1", "ra1", "kept", session_id="live",
                   ts="2026-06-01T00:00:00Z"))
    (gone_dir / "b.jsonl").write_text(
        _asst_line("b1", "mb1", "rb1", "pruned", session_id="gone",
                   ts="2026-06-02T00:00:00Z"))

    core = ns["open_cache_db"]()
    conn = ns["open_conversations_db"]()
    try:
        cache.sync_cache(core)
        cache.sync_claude_conversations(conn)
        assert _get_meta(conn, FLAG) is None, "precondition: the store converged"
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_sessions WHERE session_id='gone'"
        ).fetchone()[0] == 1

        # A newer process has since advanced the store; this one holds an older
        # pricing table and is about to prune.
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-09-30"))
        conn.commit()
        monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-08-25")
        shutil.rmtree(gone_dir)

        result = cache._prune_orphaned_cache_entries(core, lock_timeout=None)
        assert result.pruned_files == 1 and result.pruned_messages == 1, \
            "the prune itself still runs; only the re-derive is refused"

        conn = _reopened(cache, conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages "
            "WHERE session_id='gone'").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_sessions WHERE session_id='gone'"
        ).fetchone()[0] == 1, \
            "the refused re-derive leaves the now-stale rollup row in place"
        assert _get_meta(conn, FLAG) == "1", \
            "so the refusal must arm the flag that makes the rail ignore it"
        assert _get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY) is not None, \
            "and the pruner's own transaction commits the refusal record"

        lq = cache._load_lib("_lib_conversation_query")
        assert lq._rollup_authoritative(conn) is False
        listed = {row["session_id"]
                  for row in lq.list_conversations(conn)["conversations"]}
        assert "gone" not in listed, \
            "the rail must not serve a session whose messages were pruned"
        assert "live" in listed
    finally:
        conn.close()
        core.close()


# --- #705 FIX-4: a failed stamp must not commit the derive it cannot stamp ---


def test_a_failed_fingerprint_stamp_does_not_commit_the_bridge_derive(
        tmp_path, monkeypatch):
    """The legacy bridge's fail-soft `except` must not leave the pair apart.

    Swallowing the `OperationalError` and committing anyway commits a rollup
    this process derived from ITS pricing table under whatever older
    fingerprint the store already records — the exact sequence the stamp exists
    to prevent, and one a later intermediate process then reads as
    authorization to overwrite. The bridge is idempotent and runs at every DB
    open, so discarding the whole import is the coherent outcome.

    Mutation: restoring `pass` in place of the rollback.
    """
    ns, cache = _legacy_bridge_env(tmp_path, monkeypatch)
    conn = ns["open_conversations_db"]()
    conn.execute("DELETE FROM conversation_messages")
    conn.execute("DELETE FROM conversation_sessions")
    conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                 (FP, "2026-08-01"))
    conn.commit()
    conn.close()

    monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-09-02")
    real_set = cache._set_cache_meta

    def _stamp_fails(conn, key, value):
        if key == cache.CONVERSATION_ROLLUP_PRICING_FP_KEY:
            raise __import__("sqlite3").OperationalError("database is locked")
        return real_set(conn, key, value)

    monkeypatch.setattr(cache, "_set_cache_meta", _stamp_fails)

    conn = ns["open_conversations_db"]()
    try:
        stored = _get_meta(conn, FP)
        rows = conn.execute(
            "SELECT COUNT(*) FROM conversation_sessions").fetchone()[0]
        assert not (rows > 0 and stored == "2026-08-01"), (
            "a rollup derived from 2026-09-02 pricing must never be committed "
            f"under the store's older {stored} fingerprint"
        )
    finally:
        conn.close()


# --- #728: four states, because a failed READ is not an empty store ---------
# `_pricing_write_authorized(None)` returned True for BOTH "the store recorded
# nothing" and "the SELECT raised OperationalError", so a locked store read as
# a fresh one and every writer authorized itself over it. The observation type
# separates them, and separates a recorded value that does not parse from a
# recorded value that does.

_PROCESS_DATE = dt.date(2026, 9, 5)


def _pricing_module(tmp_path, monkeypatch):
    return _cache_module(tmp_path, monkeypatch)._load_lib("_lib_pricing")


def _obs(pricing, kind):
    return {
        "absent": lambda: pricing.classify_pricing_fingerprint(
            found=False, raw=None, error_kind=None),
        "empty": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="", error_kind=None),
        "present_older": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="2026-08-25", error_kind=None),
        "present_equal": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="2026-09-05", error_kind=None),
        "present_newer": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="2026-09-30", error_kind=None),
        "malformed": lambda: pricing.classify_pricing_fingerprint(
            found=True, raw="not-a-date", error_kind=None),
        "degraded": lambda: pricing.classify_pricing_fingerprint(
            found=False, raw=None, error_kind="locked"),
    }[kind]()


@pytest.mark.parametrize("kind,expect", [
    ("absent", True),
    ("present_newer", False),
    ("malformed", False),
])
def test_may_write_materialized_cost(kind, expect, tmp_path, monkeypatch):
    pricing = _pricing_module(tmp_path, monkeypatch)
    assert pricing.may_write_materialized_cost(
        _obs(pricing, kind), _PROCESS_DATE) is expect


def test_degraded_is_not_absent(tmp_path, monkeypatch):
    """The load-bearing distinction. Both carry no value; only one is safe."""
    pricing = _pricing_module(tmp_path, monkeypatch)
    degraded = pricing.classify_pricing_fingerprint(
        found=False, raw=None, error_kind="locked")
    absent = pricing.classify_pricing_fingerprint(
        found=False, raw=None, error_kind=None)
    assert degraded.state == "degraded"
    assert degraded.error_kind == "locked"
    assert absent.state == "absent"
    assert absent.error_kind is None
    assert pricing.may_reset_rebuild_target(degraded, _PROCESS_DATE) is False
    assert pricing.may_reset_rebuild_target(absent, _PROCESS_DATE) is True


def test_unparseable_present_is_malformed_not_present(tmp_path, monkeypatch):
    """`PRESENT(parsed_date, raw)` cannot also represent an unparseable value:
    a `parsed_date` of None inside a `present` observation would compare
    against the process date and raise, or be read as absent."""
    pricing = _pricing_module(tmp_path, monkeypatch)
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="not-a-date", error_kind=None)
    assert obs.state == "malformed"
    assert obs.parsed_date is None
    assert obs.raw == "not-a-date"


def test_a_degraded_read_keeps_its_raw_and_error_kind(tmp_path, monkeypatch):
    """An error_kind always wins, even when the read returned something.

    A partially-completed read is not evidence about the store, so classifying
    it by its value would be reading a torn observation as a settled one."""
    pricing = _pricing_module(tmp_path, monkeypatch)
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind="locked")
    assert obs.state == "degraded"
    assert obs.parsed_date is None
    assert obs.error_kind == "locked"


def test_present_parses_through_the_one_date_parser(tmp_path, monkeypatch):
    """`parse_pricing_fingerprint` stays the sole parser; the classifier must
    not grow a second `date.fromisoformat` that can drift from it."""
    pricing = _pricing_module(tmp_path, monkeypatch)
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind=None)
    assert obs.state == "present"
    assert obs.parsed_date == pricing.parse_pricing_fingerprint("2026-08-25")


def test_an_unorderable_process_date_refuses(tmp_path, monkeypatch):
    """Fails closed on BOTH sides. A process whose own snapshot date cannot be
    ordered may not write, exactly as an unorderable stored value refuses."""
    pricing = _pricing_module(tmp_path, monkeypatch)
    obs = pricing.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind=None)
    assert pricing.may_write_materialized_cost(obs, "not-a-date") is False
    assert pricing.may_reset_rebuild_target(obs, None) is False
    assert pricing.may_write_materialized_cost(obs, "2026-09-05") is True


def test_the_pricing_leaf_still_loads_under_a_bare_exec():
    """`_lib_pricing.py` must import when executed under a private name that
    is never registered in `sys.modules`.

    Several test modules load it exactly that way. Under
    `from __future__ import annotations` every field annotation is a string,
    and `dataclasses` resolves a string annotation through
    `sys.modules.get(cls.__module__).__dict__` while building the class — which
    is None for such a load, so a `@dataclasses.dataclass` in this file raises
    `AttributeError` at import and takes every one of those modules down at
    COLLECTION time, before any test of theirs runs.
    """
    import importlib.util
    path = pathlib.Path(__file__).resolve().parents[1] / "bin" / "_lib_pricing.py"
    spec = importlib.util.spec_from_file_location(
        "_pricing_leaf_bare_exec_probe", path)
    module = importlib.util.module_from_spec(spec)
    assert "_pricing_leaf_bare_exec_probe" not in sys.modules
    spec.loader.exec_module(module)
    obs = module.classify_pricing_fingerprint(
        found=True, raw="2026-08-25", error_kind=None)
    assert obs.state == "present"


def test_the_observation_is_immutable(tmp_path, monkeypatch):
    """A frozen record, so a consumer cannot downgrade a degraded read to an
    absent one by assignment."""
    pricing = _pricing_module(tmp_path, monkeypatch)
    obs = pricing.classify_pricing_fingerprint(
        found=False, raw=None, error_kind="locked")
    with pytest.raises(dataclasses.FrozenInstanceError):
        obs.state = "absent"


# --- #728: each of the three writer sites, across all four states ----------
# The three sites have TWO different shapes and must be asserted individually.
# `_arm_rollup_backfill_on_pricing_change` returns True straight from its
# `except sqlite3.OperationalError:` clause and never reaches the predicate at
# all; the other two degrade `stored` to None and then consult it. One
# pattern-based edit written for the degrade-to-None shape silently misses the
# first, and the first is the one a locked store hits first.


def _state_raw(cache, kind):
    """The raw stored value for a state, relative to the LIVE snapshot date.

    Derived rather than hardcoded: a literal "2026-09-30" stops being newer
    than the process the day the embedded pricing table passes it, and the case
    would then assert the opposite of its own name without failing.
    """
    base = dt.date.fromisoformat(cache.PRICING_SNAPSHOT_DATE)
    return {
        "absent": None,
        "present_older": (base - dt.timedelta(days=30)).isoformat(),
        "present_equal": base.isoformat(),
        "present_newer": (base + dt.timedelta(days=30)).isoformat(),
        "malformed": "not-a-date",
        "degraded": None,
    }[kind]


def _observed(cache, kind):
    pricing = cache._load_lib("_lib_pricing")
    raw = _state_raw(cache, kind)
    if kind == "degraded":
        return pricing.classify_pricing_fingerprint(
            found=False, raw=None, error_kind="operational_error")
    return pricing.classify_pricing_fingerprint(
        found=raw is not None, raw=raw, error_kind=None)


def _pin_observation(monkeypatch, cache, kind):
    """Pin what every writer site observes, without pinning HOW it observed it.

    `raising=False` because the helper does not exist on the pre-fix tree: the
    RED run must show each site authorizing anyway, which is the defect.
    """
    obs = _observed(cache, kind)
    monkeypatch.setattr(
        cache, "_read_pricing_fingerprint_observation",
        lambda conn, key=None: obs, raising=False,
    )
    return obs


@contextlib.contextmanager
def _locked_store(tmp_path, name="locked.db"):
    """A REAL store whose reads raise `database is locked`.

    A second connection holds `BEGIN EXCLUSIVE` and the reader is opened with
    `timeout=0`, so every read on it raises immediately instead of blocking.
    This is the failure the four-state observation exists for, and it is not
    interchangeable with a store that merely has no `cache_meta` table: that
    one determinately recorded nothing, while this one cannot be read at all.
    """
    path = tmp_path / name
    writer = sqlite3.connect(str(path), isolation_level=None)
    writer.execute("CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT)")
    writer.execute("BEGIN EXCLUSIVE")
    reader = sqlite3.connect(str(path), timeout=0)
    try:
        yield reader
    finally:
        reader.close()
        try:
            writer.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        writer.close()


def test_the_fingerprint_read_helper_reports_a_failed_read_as_degraded(
        tmp_path, monkeypatch):
    """The DB half of the split: a read that raised is not an empty store."""
    cache = _cache_module(tmp_path, monkeypatch)
    with _locked_store(tmp_path) as reader:
        obs = cache._read_pricing_fingerprint_observation(reader)
        assert obs.state == "degraded"
        assert obs.error_kind is not None
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT)")
        assert cache._read_pricing_fingerprint_observation(conn).state == "absent"
        conn.execute("INSERT INTO cache_meta(key,value) VALUES(?,?)",
                     (cache.CONVERSATION_ROLLUP_PRICING_FP_KEY, "2026-08-25"))
        present = cache._read_pricing_fingerprint_observation(conn)
        assert present.state == "present"
        assert present.raw == "2026-08-25"
    finally:
        conn.close()


def test_a_store_with_no_cache_meta_table_is_absent_not_degraded(
        tmp_path, monkeypatch):
    """A store with nowhere to record a fingerprint determinately recorded
    none. The distinction is read off `sqlite_master`, not off the driver's
    message, and it keeps a store that was never given the schema — every
    hand-built fixture, and a connection opened before `_apply_cache_schema` —
    out of the state reserved for reads that could not be performed."""
    cache = _cache_module(tmp_path, monkeypatch)
    conn = sqlite3.connect(":memory:")
    try:
        obs = cache._read_pricing_fingerprint_observation(conn)
        assert obs.state == "absent"
        assert obs.error_kind is None
    finally:
        conn.close()


@pytest.mark.parametrize("kind,authorized", [("present_newer", False)])
def test_site_arm_rollup_backfill_consults_the_observation(
        kind, authorized, tmp_path, monkeypatch):
    """Site 1. It never consulted the predicate on a failed read: the `except
    sqlite3.OperationalError:` clause returned True directly."""
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-08-25"))
        conn.commit()
        _pin_observation(monkeypatch, cache, kind)
        assert cache._arm_rollup_backfill_on_pricing_change(conn) is authorized
        if not authorized:
            assert _get_meta(conn, FP) == "2026-08-25", (
                "a refused process must not stamp the fingerprint forward"
            )
    finally:
        conn.close()


@pytest.mark.parametrize("kind,authorized", [("present_newer", False)])
def test_site_recompute_conversation_sessions_consults_the_observation(
        kind, authorized, tmp_path, monkeypatch):
    """Site 2. A sentinel cost makes 'wrote' and 'did not write'
    distinguishable — an authorized recompute is idempotent over real rows, so
    row equality alone cannot tell them apart."""
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        conn.execute("UPDATE conversation_sessions SET cost_usd=999.0")
        conn.commit()
        _pin_observation(monkeypatch, cache, kind)
        assert cache._recompute_conversation_sessions(conn, ["s1"]) is authorized
        conn.commit()
        sentinel_survived = conn.execute(
            "SELECT cost_usd FROM conversation_sessions WHERE session_id='s1'"
        ).fetchone()[0] == 999.0
        assert sentinel_survived is (not authorized), (
            "a refused recompute must write no materialized cost"
        )
    finally:
        conn.close()


@pytest.mark.parametrize("kind,authorized", [("present_newer", False)])
def test_site_rebuild_precheck_consults_the_observation(
        kind, authorized, tmp_path, monkeypatch):
    """Site 3, and the one that must fail closed: it clears the whole store
    before re-deriving it, so a clear made on the strength of a read that never
    happened leaves an empty rollup this process may then be refused permission
    to rebuild."""
    cache, conn = _synced_retained(tmp_path, monkeypatch)
    try:
        before = conn.execute(
            "SELECT COUNT(*) FROM conversation_messages").fetchone()[0]
        assert before > 0
        _pin_observation(monkeypatch, cache, kind)
        stats = cache.sync_claude_conversations(conn, rebuild=True)
        if authorized:
            assert stats.deferred_reason is None
        else:
            assert stats.deferred_reason == "pricing_write_refused"
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages"
        ).fetchone()[0] == before
    finally:
        conn.close()


def test_a_null_store_date_in_a_refusal_record_means_the_read_failed(
        tmp_path, monkeypatch):
    """The record shape stays as it was, and that is readable because an ABSENT
    fingerprint is authorized and never latches one. A refusal naming no store
    date can therefore only have come from a read that failed.

    The second half is what doctor DOES with that record (#769 S3 A1). The
    DEGRADED branch fires only while the read is still failing, so a store that
    has since become readable reaches the record branch instead — where the
    version-skew wording renders the absent date verbatim and attaches a remedy
    (restart or upgrade the writer) that cannot fix a read that failed.
    """
    import _lib_doctor as L
    cache, conn = _synced(tmp_path, monkeypatch)
    try:
        _pin_observation(monkeypatch, cache, "degraded")
        cache._arm_rollup_backfill_on_pricing_change(conn)
        record = json.loads(_get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY))
        assert record["store_snapshot_date"] is None
        assert record["process_snapshot_date"] == cache.PRICING_SNAPSHOT_DATE
    finally:
        conn.close()
    rendered = L._check_pricing_conversation_rollup_writer(
        _doctor_state_with_refusal(record))
    assert rendered.severity == "warn"
    assert "None" not in rendered.summary
    assert rendered.remediation != L.ROLLUP_WRITER_REFUSAL_REMEDIATION
    assert rendered.remediation == (
        L.rollup_writer_refused_degraded_read_remediation("conversations.db"))


def _doctor_state_with_refusal(record):
    """A DoctorState carrying one store's refusal record and nothing else.

    Built by field name from the real dataclass rather than from a fixture, so
    it stays honest if `DoctorState` grows a field.
    """
    import dataclasses
    import _lib_doctor as L
    fields = {f.name: None for f in dataclasses.fields(L.DoctorState)}
    fields["conversation_rollup_pricing_refusal"] = record
    return L.DoctorState(**fields)


# --- #728: doctor's TWO reads, one per store -------------------------------
# Doctor adds reads, not a fourth authorization site, but
# `_cctally_doctor._read_rollup_pricing_state` performed its own SELECT and
# collapsed `sqlite3.OperationalError` to absence, so a store it could not read
# reported "no refused pricing write recorded" — an OK verdict over a store
# doctor had no evidence about at all.


def _doctor_module(cache):
    import _cctally_doctor as doctor
    return doctor


def test_doctor_reports_an_unreadable_store_as_degraded_not_absent(
        tmp_path, monkeypatch):
    """The store with no `cache_meta` at all stands in for every read that
    could not be performed — a lock, a schema not yet applied, a file doctor
    may not open. Absence of evidence is not evidence of absence."""
    cache = _cache_module(tmp_path, monkeypatch)
    doctor = _doctor_module(cache)
    with _locked_store(tmp_path) as reader:
        record, stored_fp, obs = doctor._read_rollup_pricing_state(reader)
        assert obs.state == "degraded"
        assert obs.error_kind is not None
        assert record is None and stored_fp is None


def test_doctor_does_not_report_a_degraded_read_value_as_the_stored_one(
        tmp_path, monkeypatch):
    """#769 S3 A8. `_read_rollup_pricing_state` copied `observation.raw` into
    `stored_fp` with no state check. `classify_pricing_fingerprint` accepts
    `found=True, raw=..., error_kind=...`, so a read that failed while still
    carrying a value would be published as the store's recorded fingerprint —
    and an unorderable one routes doctor to the delete-this-row remedy for a
    row the store may not even hold.
    """
    cache = _cache_module(tmp_path, monkeypatch)
    doctor = _doctor_module(cache)
    import _lib_pricing
    degraded_with_value = _lib_pricing.classify_pricing_fingerprint(
        found=True, raw="v2/2026-09-02", error_kind="operational_error")
    assert degraded_with_value.state == "degraded"
    assert degraded_with_value.raw == "v2/2026-09-02"
    monkeypatch.setattr(
        cache, "_read_pricing_fingerprint_observation",
        lambda conn, key=None: degraded_with_value,
    )
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT)")
        _record, stored_fp, obs = doctor._read_rollup_pricing_state(conn)
        assert obs.state == "degraded"
        assert stored_fp is None, (
            "a value read off a failed read is not the store's recorded one"
        )
    finally:
        conn.close()


def test_doctor_still_reports_a_malformed_value_it_actually_read(
        tmp_path, monkeypatch):
    """The negative direction of the gate above: MALFORMED is a value the read
    DID produce, and dropping it would silently retire the unparseable-value
    diagnosis Tranche 1 shipped."""
    cache = _cache_module(tmp_path, monkeypatch)
    doctor = _doctor_module(cache)
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO cache_meta(key,value) VALUES(?,?)",
                     (cache.CONVERSATION_ROLLUP_PRICING_FP_KEY, "not-a-date"))
        _record, stored_fp, obs = doctor._read_rollup_pricing_state(conn)
        assert obs.state == "malformed"
        assert stored_fp == "not-a-date"
    finally:
        conn.close()


def test_doctor_reads_each_store_independently(tmp_path, monkeypatch):
    """Each store is classified on its own evidence: one unreadable store must
    not be reported through the other store's state, in either direction."""
    cache = _cache_module(tmp_path, monkeypatch)
    doctor = _doctor_module(cache)
    readable = sqlite3.connect(":memory:")
    try:
        readable.execute(
            "CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT)")
        readable.execute(
            "INSERT INTO cache_meta(key,value) VALUES(?,?)",
            (cache.CONVERSATION_ROLLUP_PRICING_FP_KEY, "2026-08-25"))
        with _locked_store(tmp_path) as unreadable:
            assert doctor._read_rollup_pricing_state(
                readable)[2].state == "present"
            assert doctor._read_rollup_pricing_state(
                unreadable)[2].state == "degraded"
    finally:
        readable.close()


# --- #729: the refusal record is a tombstone with episode semantics ---------
# `_clear_pricing_write_refusal` dropped the record entirely, so a store that
# had converged carried no evidence it had ever diverged and doctor could not
# distinguish "never refused" from "refused and recovered". The record now
# survives convergence with `active=false`.
#
# The load-bearing half is the OTHER direction. A repeated refusal inside an
# ACTIVE episode must keep its first timestamp, because that timestamp is how
# long the store has been diverging. But an inactive-to-active transition for
# the SAME pair must start a NEW episode with a fresh timestamp: carrying the
# old one across a completed convergence reports a fresh divergence as days
# old, which is the mirror image of the bug being fixed.

def _record(cache, conn):
    raw = _get_meta(conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY)
    return None if raw is None else json.loads(raw)


# --- #1068 D2/D8: the rollup input fingerprint ------------------------------


def _fp_store(tmp_path, monkeypatch, sessions=("s1",)):
    """A synced, certified store with one assistant turn per session."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _bin_on_path(ns)
    import _cctally_cache as cache
    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True, exist_ok=True)
    transcript = projects / "a.jsonl"
    transcript.write_text("".join(
        _asst_line(f"u-{sid}", f"m-{sid}", f"r-{sid}", "hi", session_id=sid,
                   ts=f"2026-06-01T00:00:{n:02d}Z")
        for n, sid in enumerate(sessions)))
    _sync_core(ns, cache)
    conn = ns["open_conversations_db"]()
    cache.sync_claude_conversations(conn)
    return ns, cache, conn, transcript


def _sync_core(ns, cache):
    core = ns["open_cache_db"]()
    try:
        cache.sync_cache(core)
    finally:
        core.close()


def _stored_fp(conn, sid, table="conversation_sessions"):
    row = conn.execute(
        f"SELECT input_fingerprint FROM {table} WHERE session_id=?", (sid,)
    ).fetchone()
    return row[0] if row else None


def _oracle_fp(cache, conn, sid, table="conversation_sessions"):
    """The fingerprint the session's current inputs give, read independently
    of the writer: one aggregate for max_id, one join for the accounting
    half, and the seal over the stored content."""
    epoch = cache._conversation_rollup_epoch(conn)
    assert epoch is not None
    max_id = conn.execute(
        "SELECT MAX(id) FROM main.conversation_messages WHERE session_id=?",
        (sid,)).fetchone()[0]
    entries, max_seq = conn.execute(
        "SELECT COUNT(*), MAX(e.mutation_seq) FROM cache_db.session_entries e "
        "WHERE (e.msg_id, e.req_id) IN (SELECT msg_id, req_id FROM "
        "main.conversation_messages WHERE session_id=?)", (sid,)).fetchone()
    content = conn.execute(
        "SELECT " + ", ".join(cache._ROLLUP_SEAL_COLUMNS)
        + f" FROM {table} WHERE session_id=?", (sid,)).fetchone()
    seq = "" if max_seq is None else str(max_seq)
    return f"{epoch}:{max_id}:{entries}:{seq}:{cache._rollup_row_seal(content)}"


@pytest.mark.parametrize("writer", ["steady", "rebuild"])
def test_fingerprint_written_by_every_writer_path(tmp_path, monkeypatch, writer):
    """#1068 D2 (T5). Accuracy failure detected: a writer path that rewrites a
    rollup row without its fingerprint (or with one describing other inputs),
    so the scoped Viewer either never reuses that row or reuses a row whose
    cost and counts no longer match the session."""
    ns, cache, conn, transcript = _fp_store(tmp_path, monkeypatch)
    try:
        assert _stored_fp(conn, "s1") == _oracle_fp(cache, conn, "s1"), \
            "precondition: the first sync certifies the row"
        conn.execute("UPDATE conversation_sessions SET input_fingerprint=NULL")
        conn.commit()
        with transcript.open("a") as fh:
            fh.write(_asst_line("u2", "m2", "r2", "more", session_id="s1",
                                ts="2026-06-01T00:01:00Z"))
        _sync_core(ns, cache)
        staged = []
        if writer == "steady":
            cache.sync_claude_conversations(conn)
        elif writer == "targeted":
            cache.sync_claude_conversations(conn, only_paths={str(transcript)})
        elif writer == "backfill":
            conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
                         "VALUES(?,?)", (FLAG, "1"))
            conn.commit()
            cache.sync_claude_conversations(conn)
            assert _get_meta(conn, FLAG) is None
        else:
            real = cache._publish_title_generation

            def capture(c, *args, **kwargs):
                staged.append((
                    _stored_fp(c, "s1", "conversation_sessions_staging"),
                    _oracle_fp(cache, c, "s1", "conversation_sessions_staging")))
                return real(c, *args, **kwargs)

            monkeypatch.setattr(cache, "_publish_title_generation", capture)
            cache.sync_claude_conversations(conn, rebuild=True)
            assert staged and staged[0][0] == staged[0][1], \
                "the staging derivation writes the certified fingerprint"
        conn = _reopened(cache, conn)
        stored = _stored_fp(conn, "s1")
        assert stored is not None and stored == _oracle_fp(cache, conn, "s1")
        assert stored.split(":")[2] == "2", "both turns are counted"
        if staged:
            assert stored == staged[0][0], "the publish copies the staged value"
    finally:
        conn.close()


@pytest.mark.parametrize("condition",
                         ["reingest_flag"])
def test_fingerprint_null_under_promote_flag_fence_or_no_cache_attachment(
        tmp_path, monkeypatch, condition):
    """#1068 D2/D3. Accuracy failure detected: a row certified while an
    in-place rewrite or a migration's untracked writes may still change its
    inputs, which a later reader would reuse as current. The reingest flag
    (review F4) changes the title fill itself (skill-preamble prompts are
    skipped while it is set), and it is cleared in a commit separate from the
    backfill arm, so a row certified under it could outlive the flag."""
    ns, cache, conn, _transcript = _fp_store(tmp_path, monkeypatch)
    try:
        if condition in ("promote_flag", "reingest_flag"):
            key = ("conversation_promote_command_args_pending"
                   if condition == "promote_flag"
                   else "conversation_reingest_pending")
            conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
                         "VALUES(?,'1')", (key,))
            conn.commit()
        elif condition == "fence_main":
            conn.execute("INSERT INTO cache_meta(key,value) "
                         "VALUES('migration_fence:test','t')")
            conn.commit()
        else:
            conn.commit()
            other = sqlite3.connect(str(ns["_cctally_core"].CACHE_DB_PATH))
            try:
                other.execute("INSERT INTO cache_meta(key,value) "
                              "VALUES('migration_fence:test','t')")
                other.commit()
            finally:
                other.close()
        assert cache._rollup_certification_allowed(conn) is False
        assert cache._recompute_conversation_sessions(conn, {"s1"}) is True
        assert conn.execute(
            "SELECT msg_count FROM conversation_sessions WHERE session_id='s1'"
        ).fetchone()[0] == 1, "the content is still derived"
        assert _stored_fp(conn, "s1") is None
        assert cache._refresh_uncertified_conversation_sessions(conn) == 0
        conn.rollback()
    finally:
        conn.close()
    # The orphan prune's transcript-only connection (attach_cache=False) can
    # neither read the accounting ledger nor the cache incarnation id.
    bare = ns["open_conversations_db"](attach_cache=False)
    try:
        assert cache._conversation_rollup_epoch(bare) is None
        assert cache._rollup_certification_allowed(bare) is False
    finally:
        bare.close()


def test_refresh_stops_at_its_time_budget(tmp_path, monkeypatch):
    """#1068 D8 (review F1). Machine-safety failure detected: one steady pass
    re-deriving its full batch inside the rollup write transaction held the
    conversations.db write lock for 3-17 s on the production-scale copy, past
    the 15 s busy_timeout other writers wait with, after every epoch change.
    A pass starts no further batch once its budget is spent, always makes
    progress, and resumes in session order on the next pass."""
    sessions = ("s1", "s2", "s3")
    ns, cache, conn, _transcript = _fp_store(tmp_path, monkeypatch, sessions)
    try:
        certified = {sid: _stored_fp(conn, sid) for sid in sessions}
        conn.execute("UPDATE conversation_sessions SET input_fingerprint=NULL")
        conn.commit()
        monkeypatch.setattr(
            cache, "_CONVERSATION_FINGERPRINT_REFRESH_BUDGET_S", 0.0,
            raising=False)
        monkeypatch.setattr(
            cache, "_CONVERSATION_FINGERPRINT_REFRESH_BATCH", 1, raising=False)
        assert cache._refresh_uncertified_conversation_sessions(conn) == 1
        conn.commit()
        assert _stored_fp(conn, "s1") == certified["s1"]
        assert _stored_fp(conn, "s2") is None
        assert cache._refresh_uncertified_conversation_sessions(conn) == 1
        conn.commit()
        assert _stored_fp(conn, "s2") == certified["s2"]
        assert _stored_fp(conn, "s3") is None
    finally:
        conn.close()


def test_refresh_converges_at_most_n_per_pass(tmp_path, monkeypatch):
    """#1068 D8. Accuracy failure detected: rows written before this change
    (NULL), under another epoch, or re-filled without their fingerprint never
    reaching a current fingerprint, or one pass re-deriving the whole store."""
    sessions = ("s1", "s2", "s3", "s4")
    ns, cache, conn, _transcript = _fp_store(tmp_path, monkeypatch, sessions)
    try:
        certified = {sid: _stored_fp(conn, sid) for sid in sessions}
        assert all(certified[sid] == _oracle_fp(cache, conn, sid)
                   for sid in sessions)
        conn.execute("UPDATE conversation_sessions SET input_fingerprint=NULL "
                     "WHERE session_id='s1'")
        conn.execute("UPDATE conversation_sessions SET input_fingerprint=? "
                     "WHERE session_id='s2'",
                     ("0" * 32 + certified["s2"][32:],))
        conn.execute("UPDATE conversation_sessions SET title='tampered' "
                     "WHERE session_id='s3'")
        conn.commit()

        assert cache._refresh_uncertified_conversation_sessions(
            conn, limit=2) == 2
        conn.commit()
        assert _stored_fp(conn, "s1") == certified["s1"]
        assert _stored_fp(conn, "s2") == certified["s2"]
        assert conn.execute("SELECT title FROM conversation_sessions "
                            "WHERE session_id='s3'").fetchone()[0] == "tampered"
        assert cache._refresh_uncertified_conversation_sessions(
            conn, limit=2) == 1
        conn.commit()
        assert {sid: _stored_fp(conn, sid) for sid in sessions} == certified
        assert cache._refresh_uncertified_conversation_sessions(conn) == 0

        # The steady pass runs the refresh with no touched session.
        conn.execute("UPDATE conversation_sessions SET input_fingerprint=NULL "
                     "WHERE session_id='s4'")
        conn.commit()
        cache.sync_claude_conversations(conn)
        conn = _reopened(cache, conn)
        assert _stored_fp(conn, "s4") == certified["s4"]
    finally:
        conn.close()


def test_refused_recompute_leaves_rows(tmp_path, monkeypatch):
    """#1068 D8. Stored-data failure detected: a process the pricing order
    refuses rewriting cost while converging fingerprints, or arming the
    backfill flag on an otherwise idle pass."""
    ns, cache, conn, _transcript = _fp_store(tmp_path, monkeypatch,
                                             ("s1", "s2"))
    try:
        conn.execute("UPDATE conversation_sessions SET input_fingerprint=NULL, "
                     "cost_usd=7.1149 WHERE session_id='s1'")
        conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
                     (FP, "2026-09-30"))
        conn.commit()
        before = conn.execute(
            "SELECT * FROM conversation_sessions ORDER BY session_id").fetchall()
        monkeypatch.setattr(cache, "PRICING_SNAPSHOT_DATE", "2026-08-25")

        assert cache._refresh_uncertified_conversation_sessions(conn) == 0
        conn.commit()
        conn = _reopened(cache, conn)
        assert conn.execute(
            "SELECT * FROM conversation_sessions ORDER BY session_id"
        ).fetchall() == before
        assert _get_meta(conn, FLAG) is None
        assert _get_meta(
            conn, cache.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY) is None
    finally:
        conn.close()
