"""Filling the transcript index: the same facts as today's store, from files that
are read once, in batches of any size."""
from __future__ import annotations

import json
import sqlite3

import pytest

import _transcript_oracle as oracle
from _transcript_seed import (ingest_transcripts, write_claude_transcript,
                              write_codex_rollout)
from conftest import load_script, redirect_paths

START = "2026-06-01T10:00:00.000Z"
NATIVE = "019e0000-0000-7000-8000-000000000001"


@pytest.fixture
def ns(monkeypatch, tmp_path):
    loaded = load_script()
    redirect_paths(loaded, monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / "claude" / "projects").mkdir(parents=True)
    (tmp_path / "codex" / "sessions").mkdir(parents=True)
    return loaded


@pytest.fixture
def ingest(ns):
    import _cctally_transcript_index
    return _cctally_transcript_index


def _index(provider):
    import _lib_transcript_store as store
    return store.connect(store.serving_index(provider).path, "ro")


def _rows(provider, sql, *values):
    conn = _index(provider)
    try:
        return conn.execute(sql, values).fetchall()
    finally:
        conn.close()


def _accounting(ns, provider):
    conn = ns["open_cache_db"]()
    try:
        ns["sync_cache" if provider == "claude" else "sync_codex_cache"](conn)
    finally:
        conn.close()


def _new_generation(ingest, provider, **limits):
    """Fill a further index from the files alone."""
    import _lib_transcript_kept as kept
    import _lib_transcript_sources as sources
    import _lib_transcript_store as store
    ref = store.create_index(provider, reason="test", accounting_mark=None)
    results = []
    with ingest.Index.open(ref) as index:
        evidence = kept.open_kept(mode="rw")
        lock = ingest.ProviderLock(provider)
        found = sources.adapter(provider).discover().sources
        try:
            for result in ingest.ingest_files(
                    index, evidence, found, lock=lock,
                    limits=sources.BatchLimits(**limits)):
                results.append(result)
            assert lock.acquire()
            ingest.derive_conversations(index, ingest.outstanding(index.conn))
            lock.release()
        finally:
            evidence.close()
    return results


def _prompt(number, text=None, **more):
    return {"entry_type": "human", "uuid": f"u-{number}",
            "timestamp_utc": f"2026-06-01T10:00:{number:02d}.000Z",
            "text": text or f"question {number}", "cwd": "/synthetic", **more}


def _answer(number, **more):
    return {"entry_type": "assistant", "uuid": f"a-{number}",
            "timestamp_utc": f"2026-06-01T10:00:{number:02d}.500Z",
            "text": f"answer {number}", "model": "claude-opus-4-1",
            "msg_id": f"m-{number}", "req_id": f"r-{number}",
            "usage": {"input_tokens": 1000, "output_tokens": 500}, **more}


def _said(number, kind="user", family="response_item", **more):
    return {"kind": kind, "record_family": family,
            "timestamp_utc": f"2026-06-01T10:00:{number:02d}.000Z",
            "text": f"words {number}", **more}


# --- the whole corpus ---------------------------------------------------------

#: What today's store and the index both answer, by table. An id is named by its
#: place; render revisions count something else in each store.
_CLAUDE = {
    "conversation_messages": (
        "source_path, byte_offset, session_id, uuid, parent_uuid, "
        "timestamp_utc, entry_type, model, msg_id, req_id, cwd, git_branch, "
        "is_sidechain, source_tool_use_id, stop_reason, attribution_skill, "
        "attribution_plugin, account_key"),
    "conversation_sessions": (
        "session_id, msg_count, started_utc, last_activity_utc, project_label,"
        " cost_usd, cache_rebuild_count, git_branch, models_json, title"),
}
_CODEX = {
    "codex_conversation_events": (
        "source_path, line_offset, source_root_key, conversation_key, "
        "native_thread_id, root_thread_id, parent_thread_id, timestamp_utc, "
        "record_type, event_type, turn_id, call_id, account_key"),
    "codex_conversation_messages": (
        "source_path, line_offset, conversation_key, source_root_key, "
        "timestamp_utc, turn_id, call_id, kind, event_type, record_family, "
        "model, content_digest, content_len, account_key"),
    "codex_conversation_rollups": (
        "conversation_key, source_root_key, parent_thread_id, item_count, "
        "started_utc, last_activity_utc, project_key, project_label, "
        "models_json, title"),
}


def _facts(conn, tables):
    return {name: {row[:2] if "offset" in columns else row[0]: row
                   for row in conn.execute(f"SELECT {columns} FROM {name}")}
            for name, columns in tables.items()}


def _indexed():
    claude, codex = _index("claude"), _index("codex")
    try:
        facts = _facts(claude, _CLAUDE) | _facts(codex, _CODEX)
        touched = ("SELECT f.path, r.offset, t.file_path, t.tool FROM {} t "
                   "JOIN record r ON r.id = t.message_id "
                   "JOIN file f ON f.id = r.file_id")
        facts["claude touches"] = set(claude.execute(
            touched.format("conversation_file_touches")))
        facts["codex touches"] = set(codex.execute(
            touched.format("codex_conversation_file_touches")))
        facts["titles"] = set(claude.execute(
            "SELECT session_id, ai_title, path, byte_offset "
            "FROM conversation_ai_titles JOIN file ON file.id = file_id"))
        facts["publication"] = set(codex.execute(
            "SELECT key, required_revision, ready_certificate_revision, "
            "published_revision FROM conversation WHERE required_revision "
            "AND item_count IS NOT NULL"))
        facts["capacity"] = set(codex.execute(
            "SELECT path, offset, number FROM turn JOIN file ON id = file_id "
            "WHERE fact = 'capacity'"))
        facts["lifecycle"] = set(codex.execute(
            "SELECT path, offset, fact = 'started' FROM turn "
            "JOIN file ON id = file_id WHERE fact IN ('started', 'completed')"))
        # What no table of today holds, to compare one fill with another.
        facts["own"] = {name: set(conn.execute(sql)) for name, conn, sql in (
            ("claude facts", claude, "SELECT path, offset, fold_facts "
             "FROM record JOIN file ON file.id = file_id"),
            ("codex facts", codex, "SELECT path, offset, fold_facts, "
             "content_len, detail_len FROM record JOIN file "
             "ON file.id = file_id"),
            ("turns", codex, "SELECT path, offset, fact, number, turn.value, "
             "word.value FROM turn JOIN file ON file.id = file_id "
             "LEFT JOIN word ON word.id = turn_no"),
            ("conversations", claude, "SELECT key, newest_record_utc, "
             "compaction_count FROM conversation"),
            ("codex conversations", codex, "SELECT key, newest_record_utc, "
             "published_thread FROM conversation"),
            *((f"{name} names", conn, "SELECT origin, d.value, s.value, "
               "a.value, key FROM scrub LEFT JOIN word d ON d.id = dir_no "
               "LEFT JOIN word s ON s.id = scrub.source_root_no "
               "LEFT JOIN word a ON a.id = account_no "
               "LEFT JOIN conversation c ON c.id = conversation_id")
              for name, conn in (("claude", claude), ("codex", codex))))}
        return facts
    finally:
        claude.close()
        codex.close()


def _differences(want, got):
    problems = []
    for name, expected in want.items():
        found = got[name]
        if isinstance(expected, set):
            problems += [f"{name}: missing {row}" for row in expected - found]
            problems += [f"{name}: extra {row}" for row in found - expected]
            continue
        for key in expected.keys() | found.keys():
            if expected.get(key) != found.get(key):
                problems.append(f"{name}: {expected.get(key)}\n"
                                f"      not {found.get(key)}")
    return "\n".join(problems)


def test_an_index_that_grew_equals_one_built_again(ns, ingest, monkeypatch,
                                                   tmp_path):
    """A lost or changed row, title, cost or account after the index was built
    again, from files that grew, were compressed and changed their login
    meanwhile."""
    root = tmp_path
    for name, value in oracle.environment(root).items():
        if name not in ("HOME", "CCTALLY_DATA_DIR"):
            monkeypatch.setenv(name, value)
    core = ingest._cctally_core
    monkeypatch.setattr(core, "CLAUDE_JSON_PATH", root / "home/.claude.json")
    core.CONFIG_PATH.write_text(json.dumps(
        {"conversation": {"retention_days": 0}}))
    for folder in oracle._HOMES.values():
        (root / folder).mkdir(parents=True, exist_ok=True)
    layout = json.loads((oracle.CORPUS / "layout.json").read_text())
    for step in layout["steps"]:
        for home in oracle._HOMES:
            oracle._sign_in(root, home, layout["logins"][step[home]])
        for name, lines in step["files"].items():
            oracle._place(root, name, lines, name in layout["compressed"])
        for provider in ("claude", "codex"):
            oracle.seed.ingest_transcripts(ns, provider)
    grown = _indexed()
    own = grown.pop("own")
    assert min(map(len, grown.values())) > 0

    for provider in ("claude", "codex"):
        _new_generation(ingest, provider, records=1)
    again = _indexed()
    assert _differences(grown, again) == ""
    assert _differences(own, again["own"]) == ""


# --- appends, restarts and failures -------------------------------------------

def test_an_append_reads_only_what_is_new(ns, ingest, monkeypatch, tmp_path):
    """A long session that is read from its start again with every message."""
    import _lib_transcript_sources as sources
    projects = tmp_path / "claude" / "projects"
    rows = [_prompt(1), *(_answer(n, text="long " * 4000) for n in range(2, 9))]
    path = write_claude_transcript(projects, "s", rows)
    _accounting(ns, "claude")
    ingest.sync_transcripts("claude")
    before = _rows("claude", "SELECT title, started_utc FROM conversation")

    taken = []
    read = sources._Stream.read
    monkeypatch.setattr(sources._Stream, "read", lambda self, offset, length: (
        taken.append(length), read(self, offset, length))[1])
    size = path.stat().st_size
    write_claude_transcript(projects, "s", [_prompt(9)], append=True)
    stats = ingest.sync_transcripts("claude")
    assert stats.rows_changed == 1
    assert sum(taken) < size / 2
    assert _rows("claude", "SELECT title, started_utc FROM conversation"
                 ) == before
    assert _rows("claude", "SELECT msg_count, last_activity_utc "
                 "FROM conversation_sessions") == [(9, "2026-06-01T10:00:09.000Z")]

    assert ingest.sync_transcripts("claude").files_skipped_unchanged == 1


def test_a_replaced_file_leaves_none_of_its_old_records(ns, ingest, tmp_path):
    """Messages of a file's former content beside its new ones."""
    projects = tmp_path / "claude" / "projects"
    path = write_claude_transcript(
        projects, "s", [_prompt(n) for n in range(1, 6)])
    ingest.sync_transcripts("claude")
    path.unlink()
    write_claude_transcript(projects, "s", [_prompt(7), _prompt(8)])
    stats = ingest.sync_transcripts("claude")
    assert stats.files_reset_truncated == 1
    assert _rows("claude", "SELECT uuid FROM conversation_messages "
                 "ORDER BY byte_offset") == [("u-7",), ("u-8",)]
    assert _rows("claude", "SELECT msg_count, started_utc "
                 "FROM conversation_sessions") == [(2, "2026-06-01T10:00:07.000Z")]


def test_a_large_file_is_cleared_without_keeping_the_lock(
        ns, ingest, monkeypatch, tmp_path):
    """Everything that waits for a lock while a long session is replaced, or
    records twice because another process read the file in between."""
    projects = tmp_path / "claude" / "projects"
    path = write_claude_transcript(
        projects, "s", [_prompt(n) for n in range(1, 8)])
    ingest.sync_transcripts("claude")
    path.unlink()
    write_claude_transcript(projects, "s", [_prompt(8), _prompt(9)])
    monkeypatch.setattr(ingest, "_REMOVE_STEP", 2)
    left, nested = [], []
    release = ingest.ProviderLock.release

    def between(self):
        release(self)
        if nested:
            return
        left.append(_rows("claude", "SELECT COUNT(*) FROM record")[0][0])
        if left[-1] == 3:
            nested.append(1)
            ingest.sync_transcripts("claude")

    monkeypatch.setattr(ingest.ProviderLock, "release", between)
    ingest.sync_transcripts("claude")
    ingest.sync_transcripts("claude")
    assert nested and 5 in left
    assert _rows("claude", "SELECT uuid FROM conversation_messages "
                 "ORDER BY uuid") == [("u-8",), ("u-9",)]


def test_a_login_that_is_being_written_defers_the_pass(ns, ingest, monkeypatch,
                                                        tmp_path):
    """Records filed under no account for good, because the login file was
    read in the middle of a write."""
    write_claude_transcript(tmp_path / "claude" / "projects", "s",
                            [_prompt(1)])
    core = ingest._cctally_core
    resolve = core._resolve_active_claude_identity
    monkeypatch.setattr(core, "_resolve_active_claude_identity", lambda: {
        "account_key": "unattributed", "status": "torn"})
    stats = ingest.sync_transcripts("claude")
    assert (stats.deferred_reason, stats.full_walk_complete) == (
        "identity_torn", False)
    assert _rows("claude", "SELECT * FROM file") == []

    monkeypatch.setattr(core, "_resolve_active_claude_identity", resolve)
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {
        "accountUuid": "10000000-0000-4000-8000-000000000001",
        "emailAddress": "one@example.test"}}))
    ingest.sync_transcripts("claude")
    (account,), = _rows("claude",
                        "SELECT account_key FROM conversation_messages")
    assert account


def test_a_record_keeps_the_account_it_was_first_read_with(ns, ingest,
                                                           tmp_path):
    """Old messages that move to another account when the index is rebuilt
    after a new login."""
    projects = tmp_path / "claude" / "projects"

    def sign_in(number):
        (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": f"10000000-0000-4000-8000-00000000000{number}",
            "emailAddress": f"{number}@example.test"}}))
        ingest._cctally_core._ACTIVE_CLAUDE_ACCOUNT_CACHE.clear()

    sign_in(1)
    write_claude_transcript(projects, "s", [_prompt(1)])
    ingest.sync_transcripts("claude")
    sign_in(2)
    write_claude_transcript(projects, "s", [_prompt(2)], append=True)
    ingest.sync_transcripts("claude")
    sql = "SELECT account_key FROM conversation_messages ORDER BY byte_offset"
    before = _rows("claude", sql)
    assert len(set(before)) == 2
    sign_in(3)
    _new_generation(ingest, "claude")
    assert _rows("claude", sql) == before


def test_a_cost_that_changes_without_a_new_line_reaches_the_conversation(
        ns, ingest, tmp_path):
    """A conversation that keeps showing the cost of before a correction."""
    write_claude_transcript(tmp_path / "claude" / "projects", "s",
                            [_prompt(1), _answer(2)])
    ingest.sync_transcripts("claude")        # the transcript comes first
    sql = "SELECT cost_usd, render_revision FROM conversation"
    assert _rows("claude", sql)[0][0] == 0
    _accounting(ns, "claude")
    ingest.sync_transcripts("claude")
    (cost, revision), = _rows("claude", sql)
    assert cost > 0

    conn = ns["open_cache_db"]()
    import _cctally_cache as cache
    conn.execute("UPDATE session_entries SET output_tokens = output_tokens * 2,"
                 " mutation_seq = ?", (cache._bump_mutation_seq(conn),))
    conn.commit()
    conn.close()
    ingest.sync_transcripts("claude")
    (more, later), = _rows("claude", sql)
    assert more > cost and later > revision
    ingest.sync_transcripts("claude")
    assert _rows("claude", sql) == [(more, later)]


def test_costs_that_changed_while_another_process_had_the_lock_arrive(
        ns, ingest, monkeypatch, tmp_path):
    """Conversations that keep the cost of before for good, because the pass
    that had begun to correct them lost the lock to another process."""
    import _cctally_cache as cache
    for number in range(1, 4):
        write_claude_transcript(tmp_path / "claude" / "projects",
                                f"s{number}", [_prompt(number), _answer(number)])
    _accounting(ns, "claude")
    ingest.sync_transcripts("claude")
    sql = "SELECT cost_usd FROM conversation ORDER BY key"
    before = _rows("claude", sql)
    conn = ns["open_cache_db"]()
    conn.execute("UPDATE session_entries SET output_tokens = output_tokens * 2,"
                 " mutation_seq = ?", (cache._bump_mutation_seq(conn),))
    conn.commit()
    conn.close()
    lost = []
    derive, acquire = ingest._derive_one, ingest.ProviderLock.acquire

    def deriving(*args):
        if not lost:
            lost.append("soon")
        return derive(*args)

    def acquiring(lock):
        if lost == ["soon"]:
            lost.append("now")
            return False
        return acquire(lock)

    with monkeypatch.context() as patch:
        patch.setattr(ingest, "_DERIVE_SECONDS", -1)
        patch.setattr(ingest, "_derive_one", deriving)
        patch.setattr(ingest.ProviderLock, "acquire", acquiring)
        ingest.sync_transcripts("claude")
    assert len(lost) == 2
    assert sum(one != other for one, other in zip(
        before, _rows("claude", sql))) == 1
    ingest.sync_transcripts("claude")
    assert all(one[0] < other[0] for one, other in zip(
        before, _rows("claude", sql)))


def test_a_new_derivation_reaches_the_conversations_that_are_there(
        ns, ingest, monkeypatch, tmp_path):
    """A corrected count or title that only conversations with a new message
    ever show."""
    write_claude_transcript(tmp_path / "claude" / "projects", "s",
                            [_prompt(1), _answer(2)])
    _accounting(ns, "claude")
    ingest.sync_transcripts("claude")
    sql = "SELECT input_fingerprint FROM conversation"
    (before,), = _rows("claude", sql)
    ingest.sync_transcripts("claude")
    assert _rows("claude", sql) == [(before,)]
    monkeypatch.setattr(ingest, "DERIVATION_VERSION",
                        ingest.DERIVATION_VERSION + 1)
    ingest.sync_transcripts("claude")
    (after,), = _rows("claude", sql)
    assert after and after != before


def test_an_older_process_leaves_the_costs_of_a_newer_one(
        ns, ingest, monkeypatch, tmp_path):
    """Costs that go back to old prices while two versions run."""
    import _lib_pricing as pricing
    projects = tmp_path / "claude" / "projects"
    write_claude_transcript(projects, "s", [_prompt(1), _answer(2)])
    _accounting(ns, "claude")
    ingest.sync_transcripts("claude")
    sql = "SELECT cost_usd, item_count FROM conversation"
    (cost, _), = _rows("claude", sql)
    now = pricing.PRICING_SNAPSHOT_DATE
    write_claude_transcript(projects, "s", [_answer(3)], append=True)
    _accounting(ns, "claude")
    monkeypatch.setattr(pricing, "PRICING_SNAPSHOT_DATE", "2020-01-01")
    ingest.sync_transcripts("claude")
    assert _rows("claude", sql) == [(cost, 3)]
    monkeypatch.setattr(pricing, "PRICING_SNAPSHOT_DATE", now)
    ingest.sync_transcripts("claude")
    assert _rows("claude", sql) == [(pytest.approx(2 * cost), 3)]


@pytest.mark.parametrize("repaired", ["file", "program"])
def test_one_bad_file_does_not_hold_back_the_others(ns, ingest, monkeypatch,
                                                    tmp_path, repaired):
    """No new message in any conversation because one file cannot be read; a
    large file that is read for nothing on every tick; and a file that stays
    unread after its problem is gone."""
    import _lib_transcript_store as store
    projects = tmp_path / "claude" / "projects"
    bad = write_claude_transcript(projects, "bad", [_prompt(1)])
    write_claude_transcript(projects, "good", [_prompt(2)])
    add = store.add_records

    def refusing(conn, file_id, rows, cursor):
        if cursor.path == str(bad):
            raise sqlite3.IntegrityError("synthetic")
        add(conn, file_id, rows, cursor)

    monkeypatch.setattr(store, "add_records", refusing)
    stats = ingest.sync_transcripts("claude")
    assert stats.failed_paths == {str(bad)} and not stats.full_walk_complete
    assert _rows("claude", "SELECT session_id FROM conversation_messages"
                 ) == [("good",)]
    assert _rows("claude", "SELECT path FROM file WHERE last_error IS NOT NULL"
                 ) == [(str(bad),)]
    opened = []
    with monkeypatch.context() as watched:
        import _lib_transcript_sources as sources
        watched.setattr(sources, "_check_place", opened.append)
        stats = ingest.sync_transcripts("claude")
    assert opened == []
    assert stats.failed_paths == {str(bad)} and not stats.full_walk_complete
    monkeypatch.setattr(store, "add_records", add)
    if repaired == "file":
        with open(bad, "a") as stream:
            stream.write("\n")
    else:
        monkeypatch.setattr(ingest, "_CODE", ["the next version"])
    assert ingest.sync_transcripts("claude").full_walk_complete
    assert _rows("claude", "SELECT COUNT(*), COUNT(last_error) FROM file"
                 ) == [(2, 0)]


def test_half_a_character_does_not_fail_a_file(ns, ingest, tmp_path):
    """A whole session that is missing because one message was cut inside an
    emoji."""
    path = write_claude_transcript(tmp_path / "claude" / "projects", "s",
                                   [_prompt(1, "cut here"), _prompt(2)])
    path.write_bytes(path.read_bytes().replace(b"cut here", b"cut \\ud83d here"))
    assert ingest.sync_transcripts("claude").full_walk_complete
    assert _rows("claude", "SELECT msg_count, title FROM conversation_sessions"
                 ) == [(2, "cut \N{REPLACEMENT CHARACTER} here")]


def test_a_commit_makes_one_search_segment_and_derives_nothing(
        ns, ingest, tmp_path):
    """A fill that writes several times the size of its store. The title is
    the one of the file that was written to last."""
    import _lib_transcript_store as store
    for number, name in ((9, "a"), (3, "b"), (4, "c")):
        write_claude_transcript(
            tmp_path / "claude" / "projects", "s",
            [_prompt(1), _answer(number), {"ai_title": f"title {name}"}],
            file_name=f"{name}.jsonl")
    results = _new_generation(ingest, "claude")
    assert [len(result.finished) for result in results] == [3]
    conn = _index("claude")
    assert store.segment_count(conn) == 1
    assert conn.execute("SELECT render_revision, item_count FROM conversation"
                        ).fetchall() == [(1, 6)]
    assert conn.execute("SELECT ai_title FROM conversation_ai_titles"
                        ).fetchall() == [("title a",)]
    conn.close()


def test_a_file_that_another_process_read_on_is_left_alone(ns, ingest,
                                                           tmp_path):
    """Records twice, or a pass that fails, when two processes read a file."""
    import _lib_transcript_kept as kept
    import _lib_transcript_sources as sources
    import _lib_transcript_store as store
    write_claude_transcript(tmp_path / "claude" / "projects", "s",
                            [_prompt(1), _prompt(2)])
    ref = store.create_index("claude", reason="test", accounting_mark=None)
    source, = sources.adapter("claude").discover().sources
    evidence = kept.open_kept(mode="rw")
    lock = ingest.ProviderLock("claude")

    class Meanwhile:
        """The lock comes free only after another process used it."""
        def acquire(self):
            ingest.sync_transcripts("claude")
            return lock.acquire()

        release = staticmethod(lock.release)

    with ingest.Index.open(ref) as index:
        result, = ingest.ingest_file(index, evidence, source, lock=Meanwhile())
    evidence.close()
    assert (result.records, result.superseded) == (0, [source.path])
    assert _rows("claude", "SELECT COUNT(*) FROM record") == [(2,)]


# --- Codex -------------------------------------------------------------------

@pytest.mark.parametrize("records", [None, 1])
def test_equal_codex_records_stay_two(ns, ingest, monkeypatch, tmp_path,
                                      records):
    """One of two equal events that is lost, or found twice, when a batch or a
    restart falls between them."""
    import _lib_transcript_sources as sources
    write_codex_rollout(tmp_path / "codex", [
        _said(1), _said(1), _said(1, text="other")],
        native_id=NATIVE, started=START)
    _accounting(ns, "codex")
    found = []
    parse = sources.CodexAdapter.parse

    def noting(self, lines, state):
        parsed, state = parse(self, lines, state)
        found.extend(one.identity for one in parsed)
        return parsed, state

    monkeypatch.setattr(sources.CodexAdapter, "parse", noting)
    _new_generation(ingest, "codex", records=records)
    assert len(set(found)) == len(found) == _rows(
        "codex", "SELECT COUNT(*) FROM record")[0][0]


def test_an_event_without_a_message_moves_the_newest_time(ns, ingest, tmp_path):
    """A running conversation that looks finished: its last events show no
    message."""
    path = write_codex_rollout(tmp_path / "codex", [_said(1)],
                               native_id=NATIVE, started=START)
    _accounting(ns, "codex")
    ingest.sync_transcripts("codex")
    with open(path, "a") as stream:
        stream.write(json.dumps({
            "timestamp": "2026-06-01T10:09:00.000Z", "type": "event_msg",
            "payload": {"type": "synthetic_progress"}}) + "\n")
    _accounting(ns, "codex")
    ingest.sync_transcripts("codex")
    assert _rows("codex", "SELECT last_activity_utc, newest_record_utc "
                 "FROM conversation") == [
        ("2026-06-01T10:00:01Z", "2026-06-01T10:09:00Z")]


def test_a_compressed_rollout_waits_for_its_account(ns, ingest, tmp_path):
    """A rollout filed for good under whoever is signed in when it is found."""
    write_codex_rollout(tmp_path / "codex", [_said(1)], native_id=NATIVE,
                        started=START, compressed=True)
    ns["open_cache_db"]().close()
    stats = ingest.sync_transcripts("codex")
    assert stats.deferred_reason == "accounting_pending"
    assert stats.outstanding_paths and not stats.failed_paths
    assert _rows("codex", "SELECT * FROM record") == []
    ingest_transcripts(ns, "codex")
    assert ingest.sync_transcripts("codex").full_walk_complete
    assert _rows("codex", "SELECT COUNT(*) FROM codex_conversation_messages"
                 ) == [(1,)]
