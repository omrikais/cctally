"""#968 T5: the publication barrier through every consumer surface (5.11)."""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import _lib_codex_conversation_query as q  # noqa: E402
import _lib_conversation_dispatch as disp  # noqa: E402
from _codex_zstd_fixtures import (  # noqa: E402
    conversation_records, token_records, write_rollout, zstd_bytes)
from conftest import load_script, redirect_paths  # noqa: E402
from test_codex_bounded_ingest import _auth_json  # noqa: E402
from test_codex_publication_barrier import (
    OTHER_SESSION,
    REAL_RESOLVE,
    SESSION,
    _cache,
    _certificate,
    _compress,
    _key,
    _meta_only,
    _name,
    _one,
    _replace_container,
    _sync,
    _sync_stopping_after,
    _unfixed_prune,
    _with_quota,
    env,
)  # noqa: E402,F401 (env is a fixture)

SPEED = "standard"
TITLE_SESSION = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0a07"


def _conv(ns, **kwargs):
    conn = ns["open_conversations_db"]()
    try:
        return ns["sync_codex_conversations"](conn, **kwargs)
    finally:
        conn.close()


def _conv_rows(ns, sql, params=()):
    conn = ns["open_conversations_db"]()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _lines(records) -> bytes:
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def _append(path, records) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def _accounts(ns) -> list[str]:
    return sorted({row[0] or "unattributed" for row in _conv_rows(
        ns, "SELECT account_key FROM codex_conversation_messages")})


def _label(ns, cwd: str):
    """The project label the rollup writer derives for a bare cwd."""
    cache = ns["open_cache_db"]()
    try:
        root = cache.execute(
            "SELECT source_root_key FROM codex_session_files LIMIT 1").fetchone()[0]
    finally:
        cache.close()
    return _cache()._codex_conversation_project_attribution(root, cwd, None)[1]


def _list_row(conn, key):
    rows = q.list_codex_conversations(conn, effective_speed=SPEED, limit=500)["rows"]
    return next((row for row in rows if row["conversation_key"] == key), None)


def _surfaces(ns, key, accounts=()):
    """What every consumer surface reports for one conversation."""
    out = {}
    conn = ns["open_conversations_db"]()
    try:
        row = _list_row(conn, key)
        out["list"] = None if row is None else (
            row["title"], row["project_label"], row["count"])
        detail = q.get_codex_conversation(
            conn, key, effective_speed=SPEED, limit=0)
        out["detail"] = (detail["status"], len(detail.get("items") or ()))
        out["find"] = q.find_in_codex_conversation(conn, key, "Answer").get("total")
        hits = disp.neutral_search(
            conn, "Answer", source="codex", limit=50).get("hits") or ()
        out["search"] = key in {hit.get("conversation_key") for hit in hits}
        out["export"] = disp.neutral_export(conn, key)["status"]
        out["preflight"] = disp.neutral_events_preflight(conn, key)["status"]
        thread = conn.execute(
            "SELECT cwd FROM codex_conversation_threads WHERE conversation_key=?",
            (key,)).fetchone()
        out["thread"] = None if thread is None else thread[0]
    finally:
        conn.close()
    for account in accounts:
        conn = ns["open_conversations_db"]()
        try:   # a fresh scoped connection, as every qualified request gets
            ns["scope_conversations_db_to_account"](conn, account)
            row = _list_row(conn, key)
            out[f"scoped:{account}"] = None if row is None else (
                row["project_label"], row["count"])
        finally:
            conn.close()
    return out


def _publication(ns, key):
    rows = _conv_rows(ns, "SELECT published_revision, legacy_uncertified "
                          "FROM codex_conversation_publications "
                          "WHERE conversation_key=?", (key,))
    return rows[0] if rows else None


def _render_revision(ns, key):
    rows = _conv_rows(ns, "SELECT render_revision FROM codex_conversation_rollups "
                          "WHERE conversation_key=?", (key,))
    return rows[0][0] if rows else None


def _message_ids(ns, key):
    return [row[0] for row in _conv_rows(
        ns, "SELECT id FROM codex_conversation_messages "
            "WHERE conversation_key=? ORDER BY id", (key,))]


def test_the_conversation_pass_first_publishes_nothing_until_certified(env):
    """Barrier case 1: the conversation pass runs before cache accounting."""
    ns, provider, day, _ = env
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    _compress(a)
    stats = _conv(ns)
    assert _conv_rows(ns, "SELECT COUNT(*) FROM codex_conversation_messages") == [(0,)]
    assert stats.barrier_files_deferred == 1
    # #939 D5 residual: an uncovered deferral is named, with its cause, and no
    # publication; a residual that missed it would let writeIo settle early.
    assert set(stats.barrier_deferred_keys) == {str(a)}
    assert stats.barrier_deferred_targets[str(a)][1] is False
    assert stats.barrier_retry_causes == {"uncovered"}
    assert stats.barrier_published_paths == set()
    _sync(ns)
    key = _key(ns, a)
    assert _surfaces(ns, key)["list"] is None      # certified, not yet published
    stats = _conv(ns)
    assert stats.barrier_keys_published == 1
    # covered, deferred in phase one and published in phase two of one pass
    assert stats.barrier_deferred_keys[str(a)] == frozenset({key})
    assert stats.barrier_deferred_targets[str(a)][1] is True
    assert stats.barrier_published_paths == {str(a)}
    assert stats.barrier_retry_causes == set()
    accounts = _accounts(ns)
    s = _surfaces(ns, key, accounts)
    assert s["list"][1] == _label(ns, "/tmp/proj-a") and s["list"][2] > 0
    assert (s["detail"][0], s["export"], s["preflight"]) == ("ok", "ok", "ok")
    assert s["thread"] == "/tmp/proj-a" and s["search"] and s["find"] > 0
    assert all(s[f"scoped:{acct}"] is not None for acct in accounts)


def test_a_new_conversation_waits_for_every_readable_contributor(env):
    """Barrier cases 2 and 4 for a conversation with no publication yet."""
    ns, provider, day, _ = env
    a, b = day / _name(11, 1), day / _name(12, 2)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    _compress(a)
    write_rollout(b, _meta_only(SESSION, "/tmp/proj-b"))
    _sync_stopping_after(ns, 1)      # accounting stops after the message-bearing file
    key = _key(ns, a)
    assert _certificate(ns, key) is None
    stats = _conv(ns)
    assert stats.barrier_files_deferred == 2
    assert stats.barrier_keys_published == 0
    # #939 D5 residual: a covered deferral left unpublished (no seal) beside an
    # uncovered one; both stay in the residual, neither as published.
    assert stats.barrier_deferred_keys == {str(a): frozenset({key}),
                                           str(b): frozenset({key})}
    assert stats.barrier_deferred_targets[str(a)][1] is True
    assert stats.barrier_deferred_targets[str(b)][1] is False
    assert stats.barrier_published_paths == set()
    assert "uncovered" in stats.barrier_retry_causes
    pending = _surfaces(ns, key)
    assert pending["list"] is None and pending["search"] is False
    assert pending["detail"][0] == "normalization_pending"
    assert pending["export"] == pending["preflight"] == "normalization_pending"
    _sync(ns)
    _conv(ns)
    accounts = _accounts(ns)
    s = _surfaces(ns, key, accounts)
    assert s["thread"] == "/tmp/proj-b"
    assert s["list"][1] == _label(ns, "/tmp/proj-b")
    for acct in accounts:
        assert s[f"scoped:{acct}"][0] == _label(ns, "/tmp/proj-b")


def test_a_replacement_keeps_the_old_publication_until_certified(env):
    """Barrier case 3: G0's cursor never certifies G1, and G0 stays published."""
    ns, provider, day, _ = env
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(6, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    zpath = _compress(a)
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    accounts = _accounts(ns)
    before = _surfaces(ns, key, accounts)
    _replace_container(zpath, _lines(conversation_records(
        1, session_id=SESSION, label="z", cwd="/tmp/proj-z")))
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    _sync(ns)
    _conv(ns)
    after = _surfaces(ns, key, accounts)
    assert after["thread"] == "/tmp/proj-z"
    assert after["list"][2] < before["list"][2]


def test_a_torn_final_line_publishes_and_converges(env):
    """Barrier case 5."""
    ns, provider, day, _ = env
    records = conversation_records(3, session_id=SESSION, label="a")
    head, tail = _lines(records[:-4]), _lines(records[-4:])
    zpath = day / (_name(11, 1) + ".zst")
    zpath.write_bytes(zstd_bytes(head + tail[:25]))
    _sync(ns)
    _conv(ns)
    key = _key(ns, day / _name(11, 1))
    first = _surfaces(ns, key)
    assert first["detail"][0] == "ok" and first["list"] is not None
    _replace_container(zpath, head + tail)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, key) == first
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    _sync(ns)
    _conv(ns)
    after = _surfaces(ns, key)
    assert after["list"][2] > first["list"][2]
    assert after["find"] > first["find"]


@pytest.mark.parametrize("hold", ["decode-error"])
def test_a_degraded_contributor_never_withdraws_a_publication(
        env, monkeypatch, hold):
    """Barrier case 6 through the readers."""
    ns, provider, day, _ = env
    leaf = sys.modules["_lib_codex_rollout_container"]
    a, b, o = day / _name(11, 1), day / _name(12, 2), day / _name(13, 3)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    write_rollout(b, _meta_only(SESSION, "/tmp/proj-b"))
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    accounts = _accounts(ns)
    before = _surfaces(ns, key, accounts)
    good = a.read_bytes()
    zpath = a.with_name(a.name + ".zst")
    if hold == "decoder-unavailable":
        zpath.write_bytes(zstd_bytes(good))
        monkeypatch.setattr(leaf, "resolve_zstd_backend", lambda: leaf.UNAVAILABLE)
    else:
        zpath.write_bytes(zstd_bytes(good)[:-7])        # a truncated frame
    a.unlink()
    write_rollout(o, conversation_records(1, session_id=OTHER_SESSION, label="o"))
    if hold == "decode-error":
        _compress(o)        # with a decoder, the unrelated conversation is compressed
    _sync(ns)
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before
    assert _surfaces(ns, _key(ns, o))["list"] is not None    # others progress
    monkeypatch.setattr(leaf, "resolve_zstd_backend", REAL_RESOLVE)
    _replace_container(zpath, good)                          # recovery
    _sync(ns)
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before
    assert _publication(ns, key)[0] > 0


# Review P1-1, P2-4 and N2: barrier case 6 over the matrix Task 10 states.
# The test above is known membership with retained evidence; the three below
# are unknown membership with retained evidence, a mixed legacy-unverified
# and live-plain conversation, and unknown membership without retained
# evidence.


@pytest.mark.parametrize("decoder", ["present"])
def test_compression_under_verification_changes_nothing_visible(
        env, monkeypatch, decoder):
    """Barrier case 7: no retraction on container change, no adoption churn."""
    ns, provider, day, _ = env
    leaf = sys.modules["_lib_codex_rollout_container"]
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(3, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    # A readable newest sibling keeps the provider root positively recognized
    # while the candidate becomes unreadable; this isolates U6 from root safety.
    write_rollout(day / _name(20, 9), token_records(1, session_id="keeper-0009"))
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    accounts = _accounts(ns)
    before = _surfaces(ns, key, accounts)
    revision, ids = _render_revision(ns, key), _message_ids(ns, key)
    _compress(a)
    if decoder == "absent":
        monkeypatch.setattr(leaf, "resolve_zstd_backend", lambda: leaf.UNAVAILABLE)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before
    assert _render_revision(ns, key) == revision
    assert _message_ids(ns, key) == ids
    assert _publication(ns, key)[0] > 0        # certified without a derived write


def test_a_live_append_publishes_only_when_eligible(env):
    """Barrier case 8: no withdrawal on append, no early leak."""
    ns, provider, day, _ = env
    a, b = day / _name(11, 1), day / _name(12, 2)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a"))
    _compress(a)
    write_rollout(b, conversation_records(1, session_id=SESSION, label="b"))
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    accounts = _accounts(ns)
    before = _surfaces(ns, key, accounts)
    _append(b, conversation_records(2, session_id=SESSION, label="b")[-4:])
    stats = _conv(ns)                       # the cache has not accounted it
    assert stats.barrier_files_deferred == 1
    assert _surfaces(ns, key, accounts) == before
    _sync_stopping_after(ns, 0)             # the hook's budget ends first
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before
    _sync(ns)
    _conv(ns)
    after = _surfaces(ns, key, accounts)
    assert after["list"][2] > before["list"][2]
    assert after["detail"][0] == "ok" and after["thread"] == before["thread"]


def test_legacy_rollups_stay_visible_and_repair_in_place(env):
    """Barrier case 9: a correct and two stale legacy materializations.

    ``y`` is stale in a thread-derived field, which the first full pass's
    rollup reconcile repairs from the last-good view while its replacement
    container still awaits verification (#972 §5.8 rule 1, revisions 5 and
    6). ``z`` is stale only in its title, a field the reconcile never
    compares: it stays visible while its publication is pending, and
    certification's in-place repair rewrites it (#968 §5.11 as amended)."""
    ns, provider, day, _ = env
    x, y = day / _name(11, 1), day / _name(12, 2)
    z = day / _name(14, 4)
    write_rollout(x, conversation_records(2, session_id=SESSION, label="x",
                                          cwd="/tmp/proj-x"))
    write_rollout(y, conversation_records(2, session_id=OTHER_SESSION, label="y",
                                          cwd="/tmp/proj-y"))
    write_rollout(z, conversation_records(2, session_id=TITLE_SESSION, label="z",
                                          cwd="/tmp/proj-z"))
    _sync(ns)
    _conv(ns)
    kx, ky, kz = _key(ns, x), _key(ns, y), _key(ns, z)
    accounts = _accounts(ns)
    good_z = _surfaces(ns, kz, accounts)
    assert good_z["list"][0] not in (None, "stale")
    conn = ns["open_conversations_db"]()
    try:   # stale materializations an earlier binary left behind
        conn.execute("UPDATE codex_conversation_rollups SET project_key='stale', "
                     "project_label='stale' WHERE conversation_key=?", (ky,))
        conn.execute("UPDATE codex_conversation_rollups SET title='stale' "
                     "WHERE conversation_key=?", (kz,))
        conn.commit()
    finally:
        conn.close()
    good_x = _surfaces(ns, kx, accounts)
    revision_x, revision_y = _render_revision(ns, kx), _render_revision(ns, ky)
    revision_z = _render_revision(ns, kz)
    ids = (_message_ids(ns, kx), _message_ids(ns, ky))
    _compress(x)
    _compress(y)
    _compress(z)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, kx, accounts) == good_x        # visible immediately
    pending_z = _surfaces(ns, kz, accounts)
    assert pending_z["list"][0] == "stale"              # legacy value stays
    assert pending_z["list"][1:] == good_z["list"][1:]
    assert _publication(ns, kz)[1] == 1
    assert _render_revision(ns, kz) == revision_z
    # #972 §5.8 rule 1 (revisions 5 and 6): the replacement containers await
    # verification, so the accounting walk is not complete, but a pending
    # mark writes container state only: both of y's cursors keep their
    # logical identity, decoded offsets and the accepted plain generation
    # (size, inode, content anchor), so accounting still covers its
    # `session_meta` from the generation the conversation events came from.
    assert _generation(ns, y)[0] == _generation(ns, y)[1]
    # The reconcile repairs y's thread-derived fields from the published
    # thread the last-good view serves, before certification (the #968
    # amendment), without reading withheld metadata.
    assert not _full_walk_complete(ns)
    pending_y = _surfaces(ns, ky, accounts)
    assert pending_y["list"][1] == _label(ns, "/tmp/proj-y")
    assert pending_y["thread"] == "/tmp/proj-y"
    assert _render_revision(ns, ky) > revision_y
    assert _publication(ns, kx)[1] == 1 and _publication(ns, ky)[1] == 1
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, kx, accounts) == good_x
    assert _render_revision(ns, kx) == revision_x       # certified, no derived write
    repaired = _surfaces(ns, ky, accounts)
    assert repaired["list"][1] == _label(ns, "/tmp/proj-y")
    for acct in accounts:
        assert repaired[f"scoped:{acct}"][0] == _label(ns, "/tmp/proj-y")
    assert _render_revision(ns, ky) > revision_y        # repaired in place
    assert (_message_ids(ns, kx), _message_ids(ns, ky)) == ids
    assert _publication(ns, kx)[1] == 0 and _publication(ns, ky)[1] == 0
    assert _surfaces(ns, kz, accounts)["list"] == good_z["list"]
    assert _render_revision(ns, kz) > revision_z        # certification repaired
    assert _publication(ns, kz)[1] == 0


@pytest.mark.parametrize(
    "scenario", ["interrupted"])
def test_publication_is_atomic_and_monotonic(env, monkeypatch, scenario):
    """Barrier case 10."""
    ns, provider, day, _ = env
    cc = _cache()
    a, b = day / _name(11, 1), day / _name(12, 2)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a"))
    _compress(a)
    write_rollout(b, conversation_records(1, session_id=SESSION, label="b"))
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    accounts = _accounts(ns)
    before = _surfaces(ns, key, accounts)
    published = _publication(ns, key)[0]
    ids = _message_ids(ns, key)
    _append(b, conversation_records(2, session_id=SESSION, label="b")[-4:])
    _sync(ns)
    certified = _certificate(ns, key)["revision"]
    assert certified > published
    real_plan = cc._plan_codex_publication_units
    if scenario == "interrupted":
        def explode(conn, keys):
            raise sqlite3.OperationalError("injected interruption before commit")
        monkeypatch.setattr(cc, "_CODEX_PUBLICATION_PRECOMMIT_HOOK", explode)
        stats = _conv(ns)
        assert stats.barrier_retry is True
        assert "publication_error" in stats.barrier_retry_causes
        assert _surfaces(ns, key, accounts) == before
        assert _message_ids(ns, key) == ids
        assert _publication(ns, key)[0] == published
        monkeypatch.setattr(cc, "_CODEX_PUBLICATION_PRECOMMIT_HOOK", None)
        _conv(ns)
        assert _publication(ns, key)[0] == certified
        assert _surfaces(ns, key, accounts)["list"][2] > before["list"][2]
    elif scenario == "superseded":
        newer = certified + 10**6

        def plan_then_compete(conn, work):
            units = real_plan(conn, work)
            assert not conn.in_transaction
            competitor = sqlite3.connect(
                str(sys.modules["_cctally_core"].CONVERSATIONS_DB_PATH), timeout=0)
            try:
                competitor.execute(
                    "UPDATE codex_conversation_publications "
                    "SET published_revision=? WHERE conversation_key=?",
                    (newer, key))
                competitor.commit()
            finally:
                competitor.close()
            return units

        monkeypatch.setattr(cc, "_plan_codex_publication_units", plan_then_compete)
        _conv(ns)
        assert _publication(ns, key)[0] == newer      # the newer publication stands
        assert _message_ids(ns, key) == ids           # the stale batch wrote nothing
        assert _surfaces(ns, key, accounts) == before
    else:
        def plan_then_rearm(conn, work):
            units = real_plan(conn, work)
            cache = ns["open_cache_db"]()
            try:   # a newer requirement lands after the certificate was captured
                cache.execute(
                    "UPDATE codex_barrier_population SET "
                    "required_revision=required_revision+5 WHERE conversation_key=?",
                    (key,))
                cache.execute(
                    "INSERT OR REPLACE INTO codex_barrier_repairs "
                    "(conversation_key, revision, reason) SELECT conversation_key, "
                    "required_revision, 'test' FROM codex_barrier_population "
                    "WHERE conversation_key=?", (key,))
                cache.commit()
            finally:
                cache.close()
            return units

        monkeypatch.setattr(cc, "_plan_codex_publication_units", plan_then_rearm)
        _conv(ns)
        assert _publication(ns, key)[0] == certified  # the captured one still publishes
        published_view = _surfaces(ns, key, accounts)
        assert published_view["list"][2] > before["list"][2]
        monkeypatch.setattr(cc, "_plan_codex_publication_units", real_plan)
        revision = _render_revision(ns, key)
        _sync(ns)
        _conv(ns)
        assert _publication(ns, key)[0] == certified + 5
        assert _surfaces(ns, key, accounts) == published_view
        assert _render_revision(ns, key) == revision


@pytest.mark.parametrize("heal", ["automatic"])
def test_a_pruned_store_heals_through_every_reader(env, monkeypatch, heal):
    """T5 heal: rows, attribution and every consumer surface equal the
    never-pruned control, with no materialized "(unassigned)"."""
    ns, provider, day, _ = env
    cc = _cache()
    premech = day / _name(11, 2)
    decided = day / _name(12, 1)
    keeper = day / _name(20, 9)          # newest: keeps the root recognized
    write_rollout(premech, conversation_records(
        2, session_id="0199aaaa-bbbb-7ccc-8ddd-eeeeffff0b02", label="p",
        cwd="/tmp/proj-p"))
    with monkeypatch.context() as m:     # pre-#416 history: no decision anywhere
        m.setattr(cc, "_append_codex_file_account_decision", lambda **_kw: None)
        m.setattr(cc, "record_codex_file_account", lambda *_a, **_kw: None)
        _sync(ns)
    cache = ns["open_cache_db"]()
    try:
        root_key = cache.execute("SELECT source_root_key FROM codex_session_files "
                                 "WHERE path=?", (str(premech),)).fetchone()[0]
        cache.execute("DELETE FROM codex_file_incarnations WHERE file_identity=?",
                      (cc.codex_file_key_for_entry_path(root_key, str(premech)),))
        cache.execute("UPDATE codex_session_entries SET account_key=NULL "
                      "WHERE source_path=?", (str(premech),))
        cache.commit()
    finally:
        cache.close()
    write_rollout(decided, conversation_records(
        3, session_id="0199aaaa-bbbb-7ccc-8ddd-eeeeffff0b01", label="d",
        cwd="/tmp/proj-d"))
    write_rollout(keeper, token_records(1, session_id="keeper-0009",
                                        start_minute=50))
    _sync(ns)
    _conv(ns)
    keys = sorted(row[0] for row in _conv_rows(
        ns, "SELECT conversation_key FROM codex_conversation_rollups"))
    assert len(keys) == 2
    accounts = _accounts(ns)
    control = {key: _surfaces(ns, key, accounts) for key in keys}
    _compress(premech)
    _compress(decided)
    _unfixed_prune(ns, monkeypatch)
    gone = (str(premech), str(decided))
    count_sql = ("SELECT COUNT(*) FROM codex_conversation_messages "
                 "WHERE source_path IN (?,?)")
    assert _conv_rows(ns, count_sql, gone) == [(0,)]
    (provider / "auth.json").write_text(_auth_json("acct-b", "b@example.com"))
    if heal == "conversation-first":
        _conv(ns)
        assert _conv_rows(ns, count_sql, gone) == [(0,)]
        _sync(ns)
    elif heal == "rebuild":
        # Exercise the documented entrypoint: its off-hook provenance preparation
        # precedes the raw historical walk, as Task 10 requires.
        import argparse
        assert cc.cmd_cache_sync(argparse.Namespace(
            source="codex", rebuild=True, prune_orphans=False,
            prune_conversations=False)) == 0
    else:
        _sync(ns)
    # Automatic fixture workers are intentionally not spawned. Drive the real
    # admitted provenance worker so its queued history hold can settle.
    assert cc.run_codex_history_provenance_drain(
        wait_for_requests=False).outcome in {"settled", "already-settled"}
    _sync(ns)
    _conv(ns)
    assert {key: _surfaces(ns, key, accounts) for key in keys} == control
    labels = [row[0] for row in _conv_rows(
        ns, "SELECT project_label FROM codex_conversation_rollups")]
    assert "(unassigned)" not in labels


@pytest.mark.parametrize("first", ["cache"])
def test_a_drained_contributor_deletion_keeps_readers_coherent(env, first):
    """Review P3-10: one contributor of a published two-file conversation is
    legitimately deleted. Each prune executor deletes in its own per-identity
    transaction; the cache executor re-arms the key in the same transaction
    as its deletion, so the key is queued and repaired, and every reader sees
    the old publication or the new one, never a mix, whichever executor
    commits first."""
    ns, provider, day, _ = env
    cc = _cache()
    a, b = day / _name(11, 1), day / _name(12, 2)
    keeper = day / _name(20, 9)          # newest: keeps the root recognized
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    write_rollout(b, _meta_only(SESSION, "/tmp/proj-b"))
    write_rollout(keeper, token_records(1, session_id="keeper-0009",
                                        start_minute=50))
    _compress(a)
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    accounts = _accounts(ns)
    before = _surfaces(ns, key, accounts)
    assert before["thread"] == "/tmp/proj-b"   # the later contributor's thread
    ids = _message_ids(ns, key)
    b.unlink()
    _sync(ns)        # records cache prune debt; the hook path deletes nothing
    _conv(ns)        # records conversations prune debt
    assert _surfaces(ns, key, accounts) == before
    executors = [cc.run_codex_prune_drain, cc.run_codex_conversation_prune_drain]
    if first == "conversations":
        executors.reverse()
    executors[0](wait_for_requests=False)
    assert _surfaces(ns, key, accounts) == before      # the old publication, whole
    executors[1](wait_for_requests=False)
    assert _surfaces(ns, key, accounts) == before
    assert _one(ns, "SELECT COUNT(*) FROM codex_barrier_repairs "
                    "WHERE conversation_key=?", (key,)) == (1,)
    _sync(ns)
    cc.run_codex_barrier_seal_drain(wait_for_requests=False)
    _conv(ns)
    after = _surfaces(ns, key, accounts)
    # 92e06df85 semantics: `a.jsonl.zst` is invisible, so the conversation never
    # holds a's messages and the deletion withdraws it entirely.
    assert after["thread"] == "/tmp/proj-a"            # the new publication
    assert _message_ids(ns, key) == ids
    assert _one(ns, "SELECT COUNT(*) FROM codex_barrier_repairs "
                    "WHERE conversation_key=?", (key,)) == (0,)
    labels = [row[0] for row in _conv_rows(
        ns, "SELECT project_label FROM codex_conversation_rollups")]
    assert "(unassigned)" not in labels


def test_family_links_and_the_cli_follow_the_last_good_threads(env, capsys):
    """The unqualified family readers (`_children_of`, `_parent_of`, the spawn
    links behind `_attach_spawn_child_links`, `codex_conversation_source_paths`)
    and the CLI `transcript export` see a compressed child only once it is
    published; `transcript search` goes through `neutral_search`, which
    `_surfaces` covers."""
    ns, provider, day, _ = env
    parent, child = day / _name(11, 1), day / _name(12, 2)
    write_rollout(parent, conversation_records(2, session_id=SESSION, label="p",
                                               cwd="/tmp/proj-a"))
    _sync(ns)
    _conv(ns)
    parent_key = _key(ns, parent)
    records = conversation_records(2, session_id=OTHER_SESSION, label="c",
                                   cwd="/tmp/proj-a")
    records[0]["payload"].update({
        "forked_from_id": SESSION, "parent_thread_id": SESSION,
        "agent_path": "/root/child", "thread_source": "subagent",
        "source": {"subagent": {"thread_spawn": {
            "parent_thread_id": SESSION, "agent_path": "/root/child",
            "depth": 1}}}})
    write_rollout(child, records)
    _compress(child)

    def family():
        conn = ns["open_conversations_db"]()
        try:
            kids = [c["conversation_key"]
                    for c in q._children_of(conn, parent_key, SPEED)]
            paths = set(q.codex_conversation_source_paths(conn, parent_key))
            link = q._spawn_child_link(conn, parent_key, "/root/child")
            return kids, paths, link
        finally:
            conn.close()

    _conv(ns)                       # the conversation pass first: deferred
    assert _conv_rows(ns, "SELECT COUNT(*) FROM codex_conversation_messages "
                          "WHERE source_path=?", (str(child),)) == [(0,)]
    _sync(ns)                       # certified, not yet published
    assert _one(ns, "SELECT 1 FROM codex_session_files WHERE path=?",
                (str(child),)) is not None
    child_key = _key(ns, child)
    _kids, paths, link = family()
    assert str(child) not in paths and link is None
    capsys.readouterr()
    assert ns["main"](["transcript", "export", child_key]) == 1
    # D5: the barrier-pending cause prints the generic note; exit 1 unchanged.
    assert ("transcript: Codex conversation is not yet normalized — retry shortly"
            in capsys.readouterr().err)
    _conv(ns)                       # published
    kids, paths, link = family()
    assert kids == [child_key]
    assert str(child) in paths
    assert link is not None and link["conversation_key"] == child_key
    conn = ns["open_conversations_db"]()
    try:
        assert q._parent_of(conn, child_key)["conversation_key"] == parent_key
    finally:
        conn.close()
    capsys.readouterr()
    assert ns["main"](["transcript", "export", child_key]) == 0
    assert "Answer c0" in capsys.readouterr().out


def test_plain_only_conversations_keep_todays_behavior(env):
    """A conversation outside the population publishes exactly as before.

    This is not the R4 reproduction: it never interleaves a metadata-only
    contributor with the conversation pass, so it cannot show R4. Task 15
    Step 4 runs the plain-only variant of T5 case 2 against 92e06df85."""
    ns, provider, day, _ = env
    a, b = day / _name(11, 1), day / _name(12, 2)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    write_rollout(b, _meta_only(SESSION, "/tmp/proj-b"))
    _sync(ns)
    stats = _conv(ns)
    assert (stats.barrier_files_deferred, stats.barrier_keys_published) == (0, 0)
    assert _conv_rows(ns, "SELECT COUNT(*) FROM codex_conversation_publications") == [(0,)]
    conn = ns["open_conversations_db"]()
    try:
        view = conn.execute("SELECT * FROM codex_conversation_threads "
                            "ORDER BY conversation_key").fetchall()
        raw = conn.execute("SELECT * FROM cache_db.codex_conversation_threads "
                           "ORDER BY conversation_key").fetchall()
    finally:
        conn.close()
    assert view == raw


# --- #972 T1: the R4 plain metadata interleave --------------------------------
#
# A metadata-only contributor B is consumed by the conversation pass before
# accounting accepts it, so the rollup was materialized from A's thread and no
# later pass rewrote it. The failure each test detects is a stored project that
# no longer matches the retained thread metadata, on every reader surface.


def _r4_store(tmp_path, monkeypatch, name):
    """An independent second store (own data dir) over the SAME provider tree,
    so physical identities and conversation keys compare directly."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / name)
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)
    return ns


def _r4_files(day):
    a, b = day / _name(11, 1), day / _name(12, 2)
    write_rollout(a, _with_quota(conversation_records(
        2, session_id=SESSION, label="a", cwd="/tmp/proj-a")))
    write_rollout(b, _meta_only(SESSION, "/tmp/proj-b"))
    return a, b


def _attribution(ns, cwd: str):
    cache = ns["open_cache_db"]()
    try:
        root = cache.execute(
            "SELECT source_root_key FROM codex_session_files LIMIT 1").fetchone()[0]
    finally:
        cache.close()
    return _cache()._codex_conversation_project_attribution(root, cwd, None)


# --- #972 T6: the reconcile's scope and barrier boundaries --------------------


def _rollup_project(ns, key):
    rows = _conv_rows(ns, "SELECT project_key, project_label "
                          "FROM main.codex_conversation_rollups "
                          "WHERE conversation_key=?", (key,))
    return tuple(rows[0]) if rows else None


def _make_stale(ns, key):
    """A persisted attribution that no longer matches the thread (drift)."""
    conn = ns["open_conversations_db"]()
    try:
        conn.execute("UPDATE codex_conversation_rollups SET project_key='stale', "
                     "project_label='stale' WHERE conversation_key=?", (key,))
        conn.commit()
    finally:
        conn.close()


def _plain_conversation(ns, day):
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    _sync(ns)
    _conv(ns)
    return a, _key(ns, a)


def _full_walk_complete(ns) -> bool:
    cache = ns["open_cache_db"]()
    try:
        return cache.execute(
            "SELECT 1 FROM cache_meta WHERE key=?",
            (_cache()._ingest_frontier.CODEX_FULL_WALK_COMPLETE_KEY,),
        ).fetchone() is not None
    finally:
        cache.close()


# --- #972 §5.8 rule 1 (revision 6): coverage from the same file generation ----


def _generation(ns, path):
    """Both walks' generation evidence for one path: (accounting, conversation)
    each as (size_bytes, inode, anchor version, anchor offset, anchor)."""
    cols = ("size_bytes, inode, content_anchor_version, "
            "content_anchor_offset, content_anchor")
    cache = ns["open_cache_db"]()
    try:
        f = cache.execute(f"SELECT {cols} FROM codex_session_files WHERE path=?",
                          (str(path),)).fetchone()
    finally:
        cache.close()
    c = _conv_rows(ns, f"SELECT {cols} FROM codex_conversation_source_files "
                       "WHERE path=?", (str(path),))
    return (None if f is None else tuple(f)), (c[0] if c else None)


def _vc1_settled(ns, day):
    """A and B settle on B's project; A then gains project-A metadata."""
    a, b = _r4_files(day)
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    settled = _rollup_project(ns, key)
    assert settled == _attribution(ns, "/tmp/proj-b")
    _append(a, [dict(_meta_only(SESSION, "/tmp/proj-a")[0],
                     timestamp="2026-07-20T12:30:00.000Z")])
    return a, b, key, settled


def _vc1_accounting_reads_a_only(ns, a, b):
    import _cctally_journal
    _cctally_journal.ensure_quota_index(budgeted=False)
    before = _generation(ns, b)[0]
    _sync_stopping_after(ns, 1)
    assert _generation(ns, b)[0] == before          # B's old cursor stands
    cache = ns["open_cache_db"]()
    try:
        assert cache.execute(
            "SELECT cwd FROM codex_conversation_threads WHERE conversation_key=?",
            (_key(ns, a),)).fetchone()[0] == "/tmp/proj-a"
    finally:
        cache.close()


def _vc1_ordered_control(tmp_path, monkeypatch, a):
    """The same final provider tree, read in order by a fresh store."""
    ns = _r4_store(tmp_path, monkeypatch, "data-ordered")
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    return _rollup_project(ns, key)


@pytest.mark.parametrize("change", ["replaced"])
def test_a_stale_generation_cursor_is_not_coverage(
        env, tmp_path, monkeypatch, change):
    """#972 §5.8 rule 1 (revision 6, VC-1). A path and an offset are
    coordinates, not generation evidence. B's accounting cursor is a legacy
    row with no content anchor, and B is then replaced at its pathname by a
    new file (a new inode at B's own size, so only the inode tells them
    apart) or truncated in place and rewritten smaller (the same inode, so
    only the size tells them apart), and accounting stops after A. The
    conversation pass resets B and consumes its new `session_meta` while B's
    accounting cursor still holds the earlier incarnation's larger offset; a
    reconcile that took that offset as coverage rewrote the rollup to A's
    project from a thread row that never saw B's new metadata. It must keep
    the stored project until accounting re-reads B, then converge to what an
    ordered read of the same files yields."""
    ns, provider, day, _ = env
    a, b, key, settled = _vc1_settled(ns, day)
    old = b.read_bytes()
    cache = ns["open_cache_db"]()
    try:   # a cursor written before content anchors existed
        cache.execute("UPDATE codex_session_files SET content_anchor=NULL, "
                      "content_anchor_version=NULL, "
                      "content_anchor_offset=NULL WHERE path=?", (str(b),))
        cache.commit()
    finally:
        cache.close()
    if change == "replaced":
        new = json.dumps(_meta_only(SESSION, "/tmp/proj-c")[0],
                         separators=(",", ":")).encode() + b"\n"
        assert len(new) == len(old)
        tmp = b.with_name("replacement.tmp")
        tmp.write_bytes(new)
        inode = b.stat().st_ino
        os.replace(tmp, b)
        assert b.stat().st_ino != inode
        final_cwd = "/tmp/proj-c"
    else:
        inode = b.stat().st_ino
        write_rollout(b, _meta_only(SESSION, "/tmp/c"))   # in place, smaller
        assert b.stat().st_ino == inode and b.stat().st_size < len(old)
        final_cwd = "/tmp/c"
    _vc1_accounting_reads_a_only(ns, a, b)
    assert _generation(ns, b)[0][0] == len(old)     # offset beyond line 0
    _conv(ns)
    events = _conv_rows(ns, "SELECT line_offset, payload_json "
                            "FROM codex_conversation_events "
                            "WHERE source_path=? AND record_type='session_meta'",
                        (str(b),))
    assert [row[0] for row in events] == [0] and final_cwd in events[0][1]
    assert _rollup_project(ns, key) == settled      # BASE: A's project
    assert _rollup_project(ns, key) != _attribution(ns, "/tmp/proj-a")
    _sync(ns)
    _conv(ns)
    accounting, conversation = _generation(ns, b)
    assert accounting == conversation
    assert _surfaces(ns, key)["thread"] == final_cwd
    converged = _rollup_project(ns, key)
    assert converged == _attribution(ns, final_cwd)
    assert _vc1_ordered_control(tmp_path, monkeypatch, a) == converged


@pytest.mark.parametrize(
    "change", ["thread-deleted"])
def test_a_change_after_detection_is_admitted_again_inside_the_batch(
        env, monkeypatch, change):
    """#972 §5.8 rule 8. Accounting writes under its own locks, so between
    detection and a repair batch a drifted conversation's thread row can
    vanish, its cwd can become underivable, or its accounting cursor can fall
    back behind its `session_meta`. A batch that trusted detection wrote
    `(unassigned)` over a correct label, failed the whole pass on the
    underivable cwd, or wrote from unaccounted metadata; the batch must
    re-admit inside its own snapshot and still repair the other drifted key
    beside it."""
    ns, provider, day, _ = env
    a, key = _plain_conversation(ns, day)
    b = day / _name(12, 2)
    write_rollout(b, conversation_records(1, session_id=OTHER_SESSION, label="b",
                                          cwd="/tmp/proj-b"))
    _sync(ns)
    _conv(ns)
    other = _key(ns, b)
    expected = _rollup_project(ns, other)
    _make_stale(ns, key)
    _make_stale(ns, other)
    cc = _cache()
    real = cc._reconcile_codex_rollup_batch
    batches: list = []

    def interleave(conn, batch, stats, attributions):
        batches.append(sorted(batch))
        cache = ns["open_cache_db"]()
        try:   # another writer, between detection and this batch
            if change == "thread-deleted":
                cache.execute("DELETE FROM codex_conversation_threads "
                              "WHERE conversation_key=?", (key,))
            elif change == "cwd-unusable":
                cache.execute("UPDATE codex_conversation_threads "
                              "SET cwd = '/tmp/proj' || char(0) || 'nul' "
                              "WHERE conversation_key=?", (key,))
            else:
                cache.execute("UPDATE codex_session_files SET last_byte_offset=0 "
                              "WHERE path=?", (str(a),))
            cache.commit()
        finally:
            cache.close()
        return real(conn, batch, stats, attributions)

    monkeypatch.setattr(cc, "_reconcile_codex_rollup_batch", interleave)
    stats = _conv(ns)
    assert batches == [sorted([key, other])]       # detection admitted both
    assert stats.rollups_reattributed == 1
    assert stats.rollups_reconcile_skipped == int(change == "cwd-unusable")
    assert _rollup_project(ns, other) == expected
    assert _rollup_project(ns, key) == ("stale", "stale")


def test_one_underivable_rollup_is_skipped_and_the_rest_repair(env):
    """#972 §5.8 rule 4. A cwd the filesystem layer refuses (an embedded NUL
    makes `realpath` raise ValueError) skips that one rollup and is counted;
    it must not fail every full pass and block every other repair."""
    ns, provider, day, _ = env
    a, key = _plain_conversation(ns, day)
    b = day / _name(12, 2)
    write_rollout(b, conversation_records(1, session_id=OTHER_SESSION, label="b",
                                          cwd="/tmp/proj-b"))
    _sync(ns)
    _conv(ns)
    other = _key(ns, b)
    expected = _rollup_project(ns, other)
    _make_stale(ns, key)
    _make_stale(ns, other)
    cache = ns["open_cache_db"]()
    try:
        cache.execute("UPDATE codex_conversation_threads "
                      "SET cwd = '/tmp/proj' || char(0) || 'nul' "
                      "WHERE conversation_key=?", (key,))
        cache.commit()
    finally:
        cache.close()
    stats = _conv(ns)
    assert stats.files_failed == 0
    assert stats.rollups_reconcile_skipped == 1
    assert stats.rollups_reattributed == 1
    assert _rollup_project(ns, other) == expected
    assert _rollup_project(ns, key) == ("stale", "stale")


def test_publication_statements_build_no_history_sized_temp_structures(env):
    """#901 G1 for every statement the conversation barrier adds."""
    import _sql_plan_guard as guard
    ns, provider, day, _ = env
    a, b = day / _name(11, 1), day / _name(12, 2)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a"))
    _compress(a)
    write_rollout(b, conversation_records(1, session_id=SESSION, label="b"))
    _sync(ns)
    with guard.capture_sql_plans() as recorder:
        _conv(ns)
        key = _key(ns, a)
        _surfaces(ns, key, _accounts(ns))
    names = ("codex_conversation_publications", "codex_conversation_published_threads",
             "codex_barrier", "codex_last_good_threads")
    findings = [f for f in guard.temp_findings(recorder.statements)
                if any(name in f.statement.sql for name in names)]
    # The list SQL names the shadow table, while its expanded plan names the
    # last-good view. Judge the actual call site, never just SQL spelling.
    lists = [st for st in recorder.statements
             if "_lib_codex_conversation_query._stored_browse_page_queries"
             in st.call_sites and "SELECT r.conversation_key," in st.sql]
    assert lists, "the real stored list page must be assessed"
    assert all("FROM codex_conversation_rollups r" in st.sql for st in lists)
    expanded = [st for st in recorder.statements
                if st in lists or any(name in line for name in names for line in st.plan)]
    list_findings = [f for f in guard.temp_findings(expanded)
                     if not (f.statement in lists
                             and f.detail == "USE TEMP B-TREE FOR ORDER BY")]
    for st in lists:
        assert not any("<explain failed:" in line for line in st.plan)
        print("TASK11_R01_LIST_PLAN " + json.dumps({
            "sql": st.sql, "plan": st.plan, "callSites": st.call_sites}))
    # The existing ORDER BY sorter predates the barrier. Its unchanged shape
    # is outside this correction; every new materialization/index is judged.
    assert findings + list_findings == [], guard.format_findings(
        findings + list_findings)


def test_shared_contributor_publication_keeps_every_conversation(env):
    """One shared file's keys publish as a settled unit without losing a key."""
    ns, _provider, day, _ = env
    shared, metadata = day / _name(11, 1), day / _name(12, 2)
    write_rollout(shared, conversation_records(2, session_id=SESSION, label="a",
                                              cwd="/tmp/proj-a")
                  + conversation_records(2, session_id=OTHER_SESSION, label="b",
                                         cwd="/tmp/proj-b"))
    _compress(shared)
    write_rollout(metadata, _meta_only(SESSION, "/tmp/proj-final"))
    _sync(ns)
    stats = _conv(ns)
    conn = ns["open_conversations_db"]()
    try:
        keys = [r[0] for r in conn.execute(
            "SELECT conversation_key FROM codex_conversation_rollups ORDER BY conversation_key")]
        assert len(keys) == 2
        assert all(q.get_codex_conversation(conn, key, effective_speed=SPEED,
                                           limit=0)["items"] for key in keys)
        assert conn.execute("SELECT COUNT(*) FROM codex_conversation_publications "
                            "WHERE published_revision>0").fetchone() == (2,)
    finally:
        conn.close()
    assert stats.barrier_keys_published == 2
    accounts = _accounts(ns)
    states = [_surfaces(ns, key, accounts) for key in keys]
    assert {s["thread"] for s in states} == {"/tmp/proj-final", "/tmp/proj-b"}
    assert all(s["find"] == 2 and s["search"] for s in states)
    assert all(s[f"scoped:{account}"] for s in states for account in accounts)


# ── #1052: a terminal contributor certifies without publishing ──────────────

#: The equal-length message-text mutation the cache adopts (its legacy check
#: compares no messages it does not hold) and the conversations store rejects
#: (its legacy check compares every event and message): #1052 M3.
_TERMINAL_TEXT = (b'"text":"Answer a0"', b'"text":"Answer q0"')
#: Unit shapes: the terminal file alone, or with a quiet plain sibling that
#: sorts before it (the terminal file is met last) or after it (first).
_TERMINAL_HOURS = {"alone": (11, None), "sibling_first": (12, 11),
                   "sibling_last": (11, 12)}


def _anchorless(ns, path) -> None:
    """Both stores' cursors become legacy rows: no content anchor, so only
    derived-content equivalence decides their verification."""
    for opener, table in (("open_cache_db", "codex_session_files"),
                          ("open_conversations_db",
                           "codex_conversation_source_files")):
        conn = ns[opener]()
        try:
            conn.execute(
                f"UPDATE {table} SET content_anchor=NULL, "
                "content_anchor_version=NULL, content_anchor_offset=NULL "
                "WHERE path=?", (str(path),))
            conn.commit()
        finally:
            conn.close()


def _terminal_unit(ns, day, shape):
    """#1052 M3 on a real two-store fixture: the cache accepted the
    compressed container of ``a`` (target READY, sealed), the conversations
    store ended it ``unverified/legacy-inequivalent``, and the certificate
    naming ``a`` is unpublished. With a sibling, ``b`` feeds the same
    conversation and carries certified bytes the conversations store has not
    consumed. Returns ``(a, zpath, good, b, key)``."""
    terminal_hour, sibling_hour = _TERMINAL_HOURS[shape]
    a = day / _name(terminal_hour, 1)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    b = None
    if sibling_hour is not None:
        b = day / _name(sibling_hour, 2)
        write_rollout(b, token_records(0, session_id=SESSION)[:1]
                      + conversation_records(1, session_id=SESSION,
                                             label="b")[1:])
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    if b is not None:
        assert _key(ns, b) == key
    _anchorless(ns, a)
    good = a.read_bytes()
    assert _TERMINAL_TEXT[0] in good
    zpath = a.with_name(a.name + ".zst")
    zpath.write_bytes(zstd_bytes(good.replace(*_TERMINAL_TEXT, 1)))
    a.unlink()
    _sync(ns)
    _conv(ns)                       # both stores now hold the transition pending
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    if b is not None:
        _append(b, conversation_records(2, session_id=SESSION,
                                        label="b")[-4:])
    _sync(ns)
    _cache().run_codex_barrier_seal_drain(wait_for_requests=False)
    _sync(ns)
    cache_cursor = _one(ns, "SELECT container_state, container_kind "
                            "FROM codex_session_files WHERE path=?", (str(a),))
    conv_cursor = _conv_rows(
        ns, "SELECT container_state, container_state_reason "
            "FROM codex_conversation_source_files WHERE path=?", (str(a),))
    target = _one(ns, "SELECT state FROM codex_barrier_targets "
                      "WHERE source_path=?", (str(a),))
    assert (tuple(cache_cursor), conv_cursor, tuple(target)) == (
        ("accepted", "zstd"), [("unverified", "legacy-inequivalent")],
        ("ready",)), "the fixture did not reach #1052 M3"
    cert = _certificate(ns, key)
    assert cert is not None and str(a) in _paths_of(cert)
    published = _publication(ns, key)
    assert published is None or published[0] < cert["revision"]
    return a, zpath, good, b, key


def _paths_of(cert) -> set:
    return {c["path"] for c in cert["contributors"]}


def _file_rows(ns, path):
    """The conversations store's cursor, message and event rows of a file."""
    return (
        _conv_rows(ns, "SELECT * FROM codex_conversation_source_files "
                       "WHERE path=?", (str(path),)),
        _conv_rows(ns, "SELECT * FROM codex_conversation_messages "
                       "WHERE source_path=? ORDER BY id", (str(path),)),
        _conv_rows(ns, "SELECT * FROM codex_conversation_events "
                       "WHERE source_path=? ORDER BY line_offset", (str(path),)))


def _seal_tokens(ns):
    import _lib_codex_publication_barrier as barrier
    conn = ns["open_conversations_db"]()
    try:
        sealed = conn.execute("SELECT value FROM cache_db.cache_meta WHERE key=?",
                              (barrier.SEAL_SEQ_KEY,)).fetchone()
        seen = conn.execute("SELECT value FROM main.cache_meta WHERE key=?",
                            (barrier.PUBLISHED_SEQ_KEY,)).fetchone()
    finally:
        conn.close()
    return (None if sealed is None else sealed[0],
            None if seen is None else seen[0])


def _reader_seams(monkeypatch):
    """Count the conversation reader's reads and the full-stream validations
    (decodes) per logical path. The reader seam is the record iterator the
    conversation pass consumes a file through; the bounded root-recognition
    read of a full walk's prune scope is not a publication read."""
    leaf = sys.modules["_lib_codex_rollout_container"]
    cc = _cache()
    opened, validated = [], []
    real_read = cc._iter_codex_fused_records_with_offsets
    real_validate = leaf.validate_full_stream

    def read(fh, path_str, *args, **kwargs):
        opened.append(str(path_str))
        return real_read(fh, path_str, *args, **kwargs)

    def validate_full_stream(container, *args, **kwargs):
        validated.append(str(container.logical))
        return real_validate(container, *args, **kwargs)

    monkeypatch.setattr(cc, "_iter_codex_fused_records_with_offsets", read)
    monkeypatch.setattr(leaf, "validate_full_stream", validate_full_stream)
    return opened, validated


def _codex_roots():
    return tuple(r.walk_root for r in _cache()._codex_provider_roots())


def _seeded_frontier(ns):
    """A trusted Codex conversation frontier seeded from the last pass."""
    import _lib_ingest_frontier as frontier
    app_dir = ns["APP_DIR"] / "frontier-1052"
    state = frontier.ConversationSyncFrontier(app_dir)
    conn = ns["open_conversations_db"]()
    try:
        assert state.seed_provider("codex", conn, roots=_codex_roots(),
                                   trusted=True), state.last_seed_failure
    finally:
        conn.close()
    return state, app_dir


def _plan(ns, state):
    conn = ns["open_conversations_db"]()
    try:
        return state.plan_provider("codex", conn, roots=_codex_roots())
    finally:
        conn.close()


def _force_conversation_state(ns, path, state) -> None:
    conn = ns["open_conversations_db"]()
    try:
        conn.execute("UPDATE codex_conversation_source_files "
                     "SET container_state=? WHERE path=?", (state, str(path)))
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("shape", ["alone"])
def test_a_terminal_unit_certifies_without_publishing(env, monkeypatch, shape):
    """Detects (#1052): a terminal conversations-store verdict that fails the
    Codex transcript pass retryably on every pass (`barrier_retry` /
    `unit_failed`, so neither provider's frontier ever certifies), that
    publishes or reads the unverified container or a sibling of its unit, or
    that is classified by its reason alone. The controls keep every other
    held contributor retryable."""
    import _lib_ingest_frontier as frontier
    ns, _provider, day, _ = env
    unit_shape = "alone" if shape.startswith("control_") else shape
    a, _zpath, _good, b, key = _terminal_unit(ns, day, unit_shape)
    if shape.startswith("control_"):
        kwargs = {}
        if shape == "control_pending":
            _force_conversation_state(ns, a, "pending")
        elif shape == "control_other_state":
            _force_conversation_state(ns, a, "quarantined")
        else:
            kwargs["executor_paths"] = frozenset({str(a)})
        stats = _conv(ns, **kwargs)
        assert getattr(stats, "barrier_keys_terminal", 0) == 0
        assert str(a) not in (getattr(stats, "barrier_terminal_keys", {}) or {})
        if shape != "control_executor":
            assert stats.barrier_retry is True
            assert not frontier.conversation_sync_certifiable("full", stats)
        return
    accounts = _accounts(ns)
    surfaces, publication = _surfaces(ns, key, accounts), _publication(ns, key)
    rows = _file_rows(ns, a)
    sibling_rows = None if b is None else _file_rows(ns, b)[0]
    opened, validated = _reader_seams(monkeypatch)
    for _ in range(2):
        del opened[:], validated[:]
        stats = _conv(ns)
        assert stats.barrier_retry is False, sorted(stats.barrier_retry_causes)
        assert stats.barrier_keys_terminal == 1
        assert stats.barrier_keys_deferred >= stats.barrier_keys_terminal
        assert stats.barrier_terminal_keys == {str(a): frozenset({key})}
        assert stats.container_reads_held == 0
        assert frontier.conversation_sync_certifiable("full", stats)
        assert _surfaces(ns, key, accounts) == surfaces
        assert _publication(ns, key) == publication
        assert _file_rows(ns, a) == rows
        sealed, seen = _seal_tokens(ns)
        assert sealed is not None and seen == sealed
        assert str(a) not in opened and str(a) not in validated
        if b is not None:
            assert str(b) not in opened, "the terminal unit read its sibling"
            assert _file_rows(ns, b)[0] == sibling_rows
    conn = ns["open_conversations_db"]()
    try:
        assert frontier._codex_publication_backlog(conn) == (False, frozenset())
    finally:
        conn.close()
    state, _app_dir = _seeded_frontier(ns)
    plan = _plan(ns, state)
    if b is not None:
        # The sibling's certified bytes stay unconsumed behind its cursor, so
        # the recent-activity restat names it while that cursor is younger
        # than its window: a bounded, certifiable pass that reads nothing.
        assert (plan.mode, plan.reason, plan.paths) == (
            "targeted", "recent_activity", frozenset({str(b)})), plan
        del opened[:], validated[:]
        stats = _conv(ns, only_paths=set(plan.paths))
        assert stats.barrier_terminal_keys == {str(a): frozenset({key})}
        assert frontier.conversation_sync_certifiable(
            "targeted", stats, expected_paths=len(plan.paths))
        assert not set(opened) & {str(a), str(b)} and str(a) not in validated
        real_floor = frontier._recency_floor_iso
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
            seconds=frontier.FRONTIER_RECENT_ACTIVITY_SECONDS + 1)
        monkeypatch.setattr(frontier, "_recency_floor_iso",
                            lambda now=None: real_floor(now or later))
        plan = _plan(ns, state)
    assert plan.mode == "caught_up", (plan.mode, plan.reason)


@pytest.mark.parametrize("unrelated", [20])
def test_due_pass_file_work_is_fixed_by_the_closure(env, monkeypatch, unrelated):
    """Detects (#1052 A5): a later due pass whose file work grows with
    unrelated stored history rather than with the outstanding closure (the
    ticketed paths plus the contributors of every unpublished certificate),
    or that reads a terminal contributor."""
    import _lib_ingest_frontier as frontier
    ns, _provider, day, _ = env
    for index in range(unrelated):
        path = day / _name(15, 100 + index)
        write_rollout(path, conversation_records(
            1, session_id=f"0199aaaa-bbbb-7ccc-8ddd-eeeeffff{2000 + index:04d}",
            label=f"u{index}"))
        _compress(path)
    o = day / _name(13, 3)
    write_rollout(o, conversation_records(1, session_id=OTHER_SESSION,
                                          label="o"))
    _compress(o)
    p = day / _name(14, 5)
    write_rollout(p, token_records(0, session_id=OTHER_SESSION)[:1]
                  + conversation_records(1, session_id=OTHER_SESSION,
                                         label="p")[1:])
    a, _zpath, _good, _b, _key = _terminal_unit(ns, day, "alone")
    assert frontier.conversation_sync_certifiable("full", _conv(ns))
    state, _app_dir = _seeded_frontier(ns)
    assert _plan(ns, state).mode == "caught_up"
    # A new seal for one unrelated conversation, from an append (no directory
    # moves), makes the publication backlog due.
    _append(p, conversation_records(2, session_id=OTHER_SESSION,
                                    label="p")[-4:])
    _sync(ns)
    closure = {str(a), str(o), str(p)}
    conn = ns["open_conversations_db"]()
    try:
        assert frontier._codex_publication_backlog(conn) == (
            True, frozenset(closure))
    finally:
        conn.close()
    plan = _plan(ns, state)
    assert plan.mode == "targeted" and set(plan.paths) == closure, plan
    selected: list = []
    real_select = _cache()._select_codex_container

    def select(logical, *args, **kwargs):
        selected.append(str(logical))
        return real_select(logical, *args, **kwargs)

    monkeypatch.setattr(_cache(), "_select_codex_container", select)
    opened, validated = _reader_seams(monkeypatch)
    stats = _conv(ns, only_paths=set(plan.paths))
    assert set(selected) == closure
    assert str(a) not in opened and str(a) not in validated
    assert frontier.conversation_sync_certifiable(
        "targeted", stats, expected_paths=len(plan.paths)), (
        stats.barrier_retry, sorted(stats.barrier_retry_causes))


# ── #1218 §5.5: a targeted pass reads the rows of its own files ────────────
