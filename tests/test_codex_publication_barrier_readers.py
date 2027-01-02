"""#968 T5: the publication barrier through every consumer surface (5.11)."""
from __future__ import annotations

import json
import pathlib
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
from _transcript_store import CodexStore  # noqa: E402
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
    env,
)  # noqa: E402,F401 (env is a fixture)

SPEED = "standard"
def _conv(ns):
    """The visits of the owner of the transcript index, until all is read."""
    import _cctally_transcript_lifecycle as lifecycle
    for _ in range(20):
        result = lifecycle.owner_pass("codex")
        if not result.more:
            return result
    raise AssertionError(f"the index was not finished: {result}")


def _rows(sql, params=()):
    conn = CodexStore()
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _message_ids(key):
    return [row[0] for row in _rows(
        "SELECT id FROM codex_conversation_messages "
        "WHERE conversation_key=? ORDER BY id", (key,))]


def _lines(records) -> bytes:
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def _append(path, records) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def _accounts(ns) -> list[str]:
    return sorted({row[0] or "unattributed" for row in _rows(
        "SELECT account_key FROM codex_conversation_messages")})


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
    conn = CodexStore()
    try:
        row = _list_row(conn, key)
        out["list"] = None if row is None else (
            row["title"], row["project_label"], row["count"])
        detail = q.get_codex_conversation(
            conn, key, effective_speed=SPEED, limit=0)
        out["detail"] = (detail["status"], len(detail.get("items") or ()))
        out["find"] = disp.neutral_find(
            conn, key, "Answer", kind="all").get("total")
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
        conn = CodexStore()
        try:   # a fresh scoped connection, as every qualified request gets
            conn.scoped(account)
            row = _list_row(conn, key)
            out[f"scoped:{account}"] = None if row is None else (
                row["project_label"], row["count"])
        finally:
            conn.close()
    return out




def _facts(surfaces):
    """What only a certificate may change. The messages are what the files
    hold now, certified or not."""
    return {"thread": surfaces["thread"], "label": surfaces["list"][1],
            **{name: value and value[0] for name, value in surfaces.items()
               if name.startswith("scoped:")}}


def _index_row(ns, key, names):
    """Stored values of a conversation in the index that readers use."""
    from _lib_transcript_reader import open_reader
    with open_reader("codex") as reader:
        return reader.execute(
            f"SELECT {names} FROM main.conversation WHERE key = ?",
            (key,)).fetchone()


def test_the_conversation_pass_first_publishes_nothing_until_certified(env):
    """Barrier case 1: the conversation pass runs before cache accounting."""
    ns, provider, day, _ = env
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a",
                                          cwd="/tmp/proj-a"))
    _compress(a)
    # The first fill does not run on while nothing but the accounting is missing.
    fill = _conv(ns).fill
    assert (fill.outcome, fill.progressed) == ("waiting", False)
    _sync(ns)
    key = _key(ns, a)
    _conv(ns)
    assert _index_row(ns, key, "published_revision")[0] > 0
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
    _conv(ns)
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
    waiting = _surfaces(ns, key, accounts)
    assert _facts(waiting) == _facts(before)
    assert waiting["detail"][0] == "ok" and waiting["list"][0] == "Prompt z0"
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
    assert _facts(_surfaces(ns, key)) == _facts(first)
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
    # The conversation stays where it was; only its text cannot be read.
    held = _surfaces(ns, key, accounts)
    assert held == {**before, "detail": ("ok", 0), "find": 0,
                    "export": "unavailable"}
    assert _surfaces(ns, _key(ns, o))["list"] is not None    # others progress
    monkeypatch.setattr(leaf, "resolve_zstd_backend", REAL_RESOLVE)
    _replace_container(zpath, good)                          # recovery
    _sync(ns)
    _cache().run_codex_container_verification_drain(wait_for_requests=False)
    _sync(ns)
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before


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
    ids = _message_ids(key)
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
    assert _message_ids(key) == ids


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
    _conv(ns)                               # the cache has not accounted it
    shown = _surfaces(ns, key, accounts)
    assert _facts(shown) == _facts(before)
    assert shown["list"][2] > before["list"][2]
    revision = _index_row(ns, key, "published_revision")
    _sync_stopping_after(ns, 0)             # the hook's budget ends first
    _conv(ns)
    assert _surfaces(ns, key, accounts) == shown
    assert _index_row(ns, key, "published_revision") == revision
    # A new generation of the index knows nothing more and nothing less.
    import _cctally_transcript_lifecycle as lifecycle
    assert lifecycle.run_fill("codex", reason="rebuild").outcome == "published"
    assert _surfaces(ns, key, accounts) == shown
    assert _index_row(ns, key, "published_revision") == revision
    _sync(ns)
    _conv(ns)
    after = _surfaces(ns, key, accounts)
    assert after == shown
    assert _index_row(ns, key, "published_revision") > revision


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
    keys = sorted(row[0] for row in _rows(
        "SELECT conversation_key FROM codex_conversation_rollups"))
    assert len(keys) == 2
    accounts = _accounts(ns)
    control = {key: _surfaces(ns, key, accounts) for key in keys}
    _compress(premech)
    _compress(decided)
    _unfixed_prune(ns, monkeypatch)
    (provider / "auth.json").write_text(_auth_json("acct-b", "b@example.com"))
    if heal == "rebuild":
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
    labels = [row[0] for row in _rows(
        "SELECT project_label FROM codex_conversation_rollups")]
    assert "(unassigned)" not in labels


def test_a_drained_contributor_deletion_keeps_readers_coherent(
        env, monkeypatch):
    """One contributor of a published two-file conversation is legitimately
    deleted. The accounting's prune queues the conversation in the transaction
    of its deletion, so every reader sees the old publication or the new one,
    never a mix."""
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
    ids = _message_ids(key)
    b.unlink()
    # #945: only a rollout that another one counts in full is drained.
    monkeypatch.setattr(cc, "_codex_counted_elsewhere", lambda *_a, **_kw: True)
    _sync(ns)        # records cache prune debt; the hook path deletes nothing
    _conv(ns)
    assert _surfaces(ns, key, accounts) == before
    cc.run_codex_prune_drain(wait_for_requests=False)
    assert _surfaces(ns, key, accounts) == before
    assert _one(ns, "SELECT COUNT(*) FROM codex_barrier_repairs "
                    "WHERE conversation_key=?", (key,)) == (1,)
    _sync(ns)
    cc.run_codex_barrier_seal_drain(wait_for_requests=False)
    _conv(ns)
    after = _surfaces(ns, key, accounts)
    assert after["thread"] == "/tmp/proj-a"            # the new publication
    assert _message_ids(key) == ids
    assert _one(ns, "SELECT COUNT(*) FROM codex_barrier_repairs "
                    "WHERE conversation_key=?", (key,)) == (0,)
    labels = [row[0] for row in _rows(
        "SELECT project_label FROM codex_conversation_rollups")]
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
        conn = CodexStore()
        try:
            kids = [c["conversation_key"]
                    for c in q._children_of(conn, parent_key, SPEED)]
            paths = set(q.codex_conversation_source_paths(conn, parent_key))
            links = q._spawned_agents(conn, parent_key)
            link = q._spawn_child_link(links.get("/root/child", []))
            return kids, paths, link
        finally:
            conn.close()

    _conv(ns)                       # the conversation pass first: deferred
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
    conn = CodexStore()
    try:
        assert q._parent_of(conn, child_key)["conversation_key"] == parent_key
    finally:
        conn.close()
    capsys.readouterr()
    assert ns["main"](["transcript", "export", child_key]) == 0
    assert "Answer c0" in capsys.readouterr().out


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
    _conv(ns)
    conn = CodexStore()
    try:
        keys = [r[0] for r in conn.execute(
            "SELECT conversation_key FROM codex_conversation_rollups ORDER BY conversation_key")]
        assert len(keys) == 2
        assert all(q.get_codex_conversation(conn, key, effective_speed=SPEED,
                                           limit=0)["items"] for key in keys)
        assert conn.execute("SELECT COUNT(*) FROM main.conversation "
                            "WHERE published_revision>0").fetchone() == (2,)
    finally:
        conn.close()
    accounts = _accounts(ns)
    states = [_surfaces(ns, key, accounts) for key in keys]
    assert {s["thread"] for s in states} == {"/tmp/proj-final", "/tmp/proj-b"}
    assert all(s["find"] == 2 and s["search"] for s in states)
    assert all(s[f"scoped:{account}"] for s in states for account in accounts)
