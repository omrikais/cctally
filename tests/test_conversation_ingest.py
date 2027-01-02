import json
import sqlite3, sys, pathlib
import types

from _fts5_gate import require_fts5  # the ONE FTS5 capability gate (#630 S6)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _cctally_db as db

from conftest import load_script, redirect_paths

def _fresh():
    conn = sqlite3.connect(":memory:")
    db._apply_cache_schema(conn)
    return conn

def test_schema_creates_conversation_messages():
    conn = _fresh()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(conversation_messages)")}
    assert {"id", "session_id", "uuid", "parent_uuid", "source_path", "byte_offset",
            "timestamp_utc", "entry_type", "text", "blocks_json", "model", "msg_id",
            "req_id", "cwd", "git_branch", "is_sidechain"} <= cols

def test_storage_dedup_is_source_path_byte_offset_not_uuid():
    conn = _fresh()
    # same uuid replayed across two files must BOTH persist (resume replay)
    for path in ("a.jsonl", "b.jsonl"):
        conn.execute(
            "INSERT OR IGNORE INTO conversation_messages"
            "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,text,blocks_json,is_sidechain)"
            " VALUES('s','dup',?,0,'t','human','x','[]',0)", (path,))
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 2
    # re-inserting the same (source_path,byte_offset) is idempotent
    conn.execute(
        "INSERT OR IGNORE INTO conversation_messages"
        "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,text,blocks_json,is_sidechain)"
        " VALUES('s','dup','a.jsonl',0,'t','human','x','[]',0)")
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 2

def test_fts_present_when_available_and_indexes_text():
    conn = _fresh()
    require_fts5()
    conn.execute("INSERT INTO conversation_messages"
                 "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,text,blocks_json,is_sidechain)"
                 " VALUES('s','u','f',0,'t','assistant','token limit window','[]',0)")
    hits = conn.execute("SELECT rowid FROM conversation_fts WHERE conversation_fts MATCH 'token'").fetchall()
    assert len(hits) == 1
    flag = conn.execute("SELECT value FROM cache_meta WHERE key='fts5_unavailable'").fetchone()
    assert flag is None  # not set when FTS works

def test_delete_propagates_to_fts():
    conn = _fresh()
    require_fts5()
    conn.execute("INSERT INTO conversation_messages"
                 "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,text,blocks_json,is_sidechain)"
                 " VALUES('s','u','f',0,'t','assistant','findme','[]',0)")
    conn.execute("DELETE FROM conversation_messages")
    assert conn.execute("SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH 'findme'").fetchone()[0] == 0

def test_fts_unavailable_sets_flag_and_skips_fts_table(monkeypatch):
    # The documented test seam: when the sqlite build lacks FTS5, _apply_cache_schema
    # must create NEITHER the virtual table NOR the triggers, and persist the flag so
    # search falls back to LIKE.
    monkeypatch.setattr(db, "_fts5_available", lambda conn: False)
    conn = sqlite3.connect(":memory:")
    db._apply_cache_schema(conn)
    flag = conn.execute("SELECT value FROM cache_meta WHERE key='fts5_unavailable'").fetchone()
    assert flag is not None and flag[0] == "1"
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "conversation_fts" not in names
    trigs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert not any(t.startswith("conv_fts_") for t in trigs)

def test_update_text_reindexes_fts():
    conn = _fresh()
    require_fts5()
    conn.execute("INSERT INTO conversation_messages"
                 "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,text,blocks_json,is_sidechain)"
                 " VALUES('s','u','f',0,'t','assistant','alpha','[]',0)")
    conn.execute("UPDATE conversation_messages SET text='beta' WHERE uuid='u'")
    assert conn.execute("SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH 'beta'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH 'alpha'").fetchone()[0] == 0


# ──────────────────────────────────────────────────────────────────────────
# #177 S6: the split multi-column conversation_fts(text, search_tool,
# search_thinking) replaces the old prose + aux pair — present / delete-
# propagates / per-column-update-reindexes — plus the FTS-unavailable drop and
# the create-failure all-or-nothing envelope under the single fts5_unavailable
# flag.
# ──────────────────────────────────────────────────────────────────────────

def _insert_split(conn, uuid, off, *, text="", search_tool="", search_thinking="",
                  entry_type="assistant"):
    conn.execute(
        "INSERT INTO conversation_messages"
        "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,text,"
        " blocks_json,is_sidechain,search_tool,search_thinking)"
        " VALUES('s',?,?,?, 't',?,?,'[]',0,?,?)",
        (uuid, f"f{off}", off, entry_type, text, search_tool, search_thinking),
    )


def test_split_fts_present_when_available_and_indexes_columns():
    conn = _fresh()
    require_fts5()
    _insert_split(conn, "u", 0, text="PROSETOKEN", search_tool="TOOLTOKEN command",
                  search_thinking="THINKTOKEN")
    # each column matchable via the column-filter syntax; prose-only and
    # tool-only stay disjoint.
    assert conn.execute(
        "SELECT rowid FROM conversation_fts WHERE conversation_fts MATCH '{text}: PROSETOKEN'"
    ).fetchall() == [(1,)]
    assert conn.execute(
        "SELECT rowid FROM conversation_fts WHERE conversation_fts MATCH '{search_tool}: TOOLTOKEN'"
    ).fetchall() == [(1,)]
    assert conn.execute(
        "SELECT rowid FROM conversation_fts WHERE conversation_fts MATCH '{search_thinking}: THINKTOKEN'"
    ).fetchall() == [(1,)]
    # a tool-only token does NOT match the {text} column filter.
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH '{text}: TOOLTOKEN'"
    ).fetchone()[0] == 0


def test_split_delete_propagates_to_fts():
    conn = _fresh()
    require_fts5()
    _insert_split(conn, "u", 0, search_tool="findtool")
    conn.execute("DELETE FROM conversation_messages")
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH 'findtool'"
    ).fetchone()[0] == 0


def test_split_update_reindexes_each_column():
    conn = _fresh()
    require_fts5()
    _insert_split(conn, "u", 0, search_tool="alphatool", search_thinking="alphathink")
    conn.execute("UPDATE conversation_messages SET search_tool='betatool' WHERE uuid='u'")
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH 'betatool'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH 'alphatool'"
    ).fetchone()[0] == 0
    # the AU trigger fires on any of text/search_tool/search_thinking — a
    # search_thinking update reindexes too.
    conn.execute("UPDATE conversation_messages SET search_thinking='betathink' WHERE uuid='u'")
    assert conn.execute(
        "SELECT COUNT(*) FROM conversation_fts WHERE conversation_fts MATCH 'betathink'"
    ).fetchone()[0] == 1
    conn.execute("INSERT INTO conversation_fts(conversation_fts) VALUES('integrity-check')")


def test_fts_unavailable_drops_table_under_one_flag(monkeypatch):
    """The single fts5_unavailable flag covers the consolidated index — when
    FTS5 is unavailable conversation_fts does not exist and no conv_fts_* trigger
    survives. (The old conversation_fts_aux is gone under the split shape.)"""
    monkeypatch.setattr(db, "_fts5_available", lambda conn: False)
    conn = sqlite3.connect(":memory:")
    db._apply_cache_schema(conn)
    flag = conn.execute("SELECT value FROM cache_meta WHERE key='fts5_unavailable'").fetchone()
    assert flag is not None and flag[0] == "1"
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "conversation_fts" not in names
    assert "conversation_fts_aux" not in names
    trigs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert not any(t.startswith("conv_fts_") for t in trigs)


def test_split_fts_create_failure_drops_and_insert_still_commits(monkeypatch):
    """If the split FTS create fails, the schema apply must drop the index +
    trigger set, set the fts5_unavailable flag, and a later
    conversation_messages INSERT must still commit (the shared write txn — which
    also carries session_entries cost ingest — is NOT rolled back)."""
    conn = sqlite3.connect(":memory:")
    require_fts5()

    # Fail the split-table create by feeding a malformed DDL through the seam the
    # apply uses (the _CONV_FTS_SPLIT_DDL execute). Simulate by monkeypatching
    # _create_conversation_fts_triggers to raise AFTER the table create — that
    # exercises the same except-arm cleanup (drop table + trigger set + flag).
    def _boom(c):
        raise sqlite3.OperationalError("simulated split fts trigger create failure")

    monkeypatch.setattr(db, "_create_conversation_fts_triggers", _boom)
    db._apply_cache_schema(conn)

    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "conversation_fts" not in names, "split FTS must be dropped on create failure"
    assert "conversation_fts_aux" not in names
    trigs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert not any(t.startswith("conv_fts_") for t in trigs), "trigger set dropped"
    flag = conn.execute("SELECT value FROM cache_meta WHERE key='fts5_unavailable'").fetchone()
    assert flag is not None and flag[0] == "1", "the shared flag is set"

    # The load-bearing assertion: a conversation_messages INSERT still commits —
    # no orphan trigger over a missing table rolls back the shared write txn.
    conn.execute(
        "INSERT INTO conversation_messages"
        "(session_id,uuid,source_path,byte_offset,timestamp_utc,entry_type,text,"
        " blocks_json,is_sidechain,search_tool)"
        " VALUES('s','u','f',0,'t','assistant','x','[]',0,'a')")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0] == 1


# ──────────────────────────────────────────────────────────────────────────
# Task 4: sync_cache second seek-and-walk ingest + lifecycle (real path)
#
# Driven against the real ``sync_cache`` via the established
# ``load_script() + redirect_paths()`` harness (per the "HOME-only test
# loader reads prod DB" gotcha — bare ``setenv(HOME)`` would read the
# developer's real cache.db once ``_cctally_core`` is cached). The harness
# pins every path constant (including ``CACHE_DB_PATH`` and the Claude
# projects dir at ``<tmp>/.claude/projects``) to the per-test tmp tree.
# ──────────────────────────────────────────────────────────────────────────


def _asst_line(uuid, msg_id, req_id, text, *, ts="2026-06-01T00:00:00Z",
               model="claude-opus-4-7", out_tokens=5):
    """One assistant JSONL line carrying both a cost (msg_id/req_id/usage)
    AND a conversation surface (content text)."""
    return json.dumps({
        "type": "assistant",
        "uuid": uuid,
        "sessionId": "s1",
        "requestId": req_id,
        "timestamp": ts,
        "message": {
            "role": "assistant", "id": msg_id, "model": model,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": out_tokens,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
        },
    }) + "\n"


def _user_line(uuid, text, *, ts="2026-06-01T00:01:00Z"):
    return json.dumps({
        "type": "user", "uuid": uuid, "sessionId": "s1", "timestamp": ts,
        "message": {"role": "user", "content": text},
    }) + "\n"


def test_iter_sync_entries_parses_each_line_once(monkeypatch):
    """#138 acceptance: the fused walker parses each JSONL line exactly once
    (one json.loads per line), yielding (offset, cost) for a billable one."""
    import io
    import _cctally_cache as cache
    before = _asst_line("a1", "m1", "r1", "one") + _user_line("u1", "two")
    body = before + _asst_line("a2", "m2", "r2", "three")
    fh = io.StringIO(body)

    calls = {"n": 0}
    real = json.loads

    def spy(s, *a, **k):
        calls["n"] += 1
        return real(s, *a, **k)

    # Rebind the name on the IMPORTING module, not on the shared stdlib object.
    # `cache.json is json`, so `monkeypatch.setattr(cache.json, "loads", spy)`
    # replaced json.loads process-wide for the duration of this test, where any
    # concurrent thread would have seen the spy. #628 fixed exactly this at
    # tests/test_speed_column_read_paths.py:151-176; this was the second
    # instance.
    cache_local_json = types.SimpleNamespace(**vars(json))
    cache_local_json.loads = spy
    monkeypatch.setattr(cache, "json", cache_local_json)
    out = list(cache._iter_sync_entries(fh, "/p/a.jsonl"))

    assert json.loads('{"unrelated": true}') == {"unrelated": True}, (
        "the cache-local spy must not replace stdlib json.loads process-wide"
    )

    assert calls["n"] == 3, f"one json.loads per line expected, got {calls['n']}"
    # The cost tuple is (UsageEntry, msg_id, req_id).
    assert [(offset, cost[1:]) for offset, cost in out] == [
        (0, ("m1", "r1")), (len(before), ("m2", "r2"))]


def test_iter_sync_entries_partial_tail_rewinds():
    """A mid-write tail line (no trailing newline) rewinds the handle and stops,
    so fh.tell() after the loop is the cost cursor's final_offset and the next
    sync re-reads the line once complete — same discipline as the leaf walkers."""
    import io
    import _cctally_cache as cache
    complete = _asst_line("a1", "m1", "r1", "ok")
    partial = '{"type":"assistant","uuid":"a2"'  # no newline
    fh = io.StringIO(complete + partial)
    out = list(cache._iter_sync_entries(fh, "/p/a.jsonl"))
    assert len(out) == 1
    assert fh.tell() == len(complete)  # rewound to start of the partial line
    assert fh.readline().startswith('{"type":"assistant","uuid":"a2"')


def test_backfill_migration_stamped_not_run_on_fresh_install(tmp_path, monkeypatch):
    """A fresh install (no session_entries) must STAMP the backfill migration
    without invoking its handler — there is no history to populate. Opening a
    brand-new cache.db must leave 002 marked applied with conversation_messages
    empty and no error."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    # Fresh open: no JSONL on disk, brand-new cache.db.
    conn = ns["open_cache_db"]()
    try:
        applied = conn.execute(
            "SELECT 1 FROM schema_migrations "
            "WHERE name='002_conversation_messages_backfill'"
        ).fetchone()
        assert applied is not None, (
            "fresh install must STAMP the backfill migration (framework "
            "fresh-install fast-path)"
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages"
        ).fetchone()[0] == 0
    finally:
        conn.close()


# ──────────────────────────────────────────────────────────────────────────
# #186 Task 1B: parser-level command-marker classification at ingest. A
# slash-command echo carried as a plain (non-isMeta) user line is classified
# entry_type='meta', text='' at ingest — mirroring the isMeta convention so the
# body stays out of FTS, title derivation, and the entry_type='human' prompts
# facet. The all-text guard mirrors the tool_result block-shape gate so an
# attachment-bearing row is never folded.
# ──────────────────────────────────────────────────────────────────────────


def test_command_marker_user_row_classified_meta_at_ingest():
    from _lib_conversation import _normalize
    obj = {"type": "user", "uuid": "u1",
           "message": {"content": "<local-command-stdout>done</local-command-stdout>"}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "meta"
    assert row.text == ""               # kept out of FTS / title / prompts-facet
    # the body survives in blocks_json for rendering (isMeta convention)
    assert "<local-command-stdout>done</local-command-stdout>" in row.blocks_json


def test_command_marker_row_with_media_block_stays_human():
    # all-text guard: a marker text PLUS a non-text block must NOT fold
    from _lib_conversation import _normalize
    obj = {"type": "user", "uuid": "u2", "message": {"content": [
        {"type": "text", "text": "<local-command-stdout>x</local-command-stdout>"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": "AA"}},
    ]}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "human"


def test_command_marker_as_text_block_list_classified_meta():
    # the all-text list shape (a single text block whose body is the marker) also
    # folds to META — the common shape for a multi-block user content array.
    from _lib_conversation import _normalize
    obj = {"type": "user", "uuid": "u3", "message": {"content": [
        {"type": "text",
         "text": "<local-command-stderr>boom</local-command-stderr>"},
    ]}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "meta"
    assert row.text == ""


def test_plain_user_prose_stays_human_at_ingest():
    # a real prompt that merely quotes a tag mid-sentence is NOT a marker
    from _lib_conversation import _normalize
    obj = {"type": "user", "uuid": "u4", "message": {
        "content": "see <local-command-stdout>x</local-command-stdout> above"}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "human"
    assert "see <local-command-stdout>" in row.text


# ──────────────────────────────────────────────────────────────────────────
# #188 Task A2: a slash-command invocation carrying a real prompt in
# <command-args> is a USER turn — promote it at ingest (entry_type='human',
# text=args) BEFORE the empty-args/stdout system-marker fold. /clear and friends
# (empty args) and stdout-only markers STAY meta (text='').
# ──────────────────────────────────────────────────────────────────────────


def test_command_args_promoted_to_human_at_ingest():
    from _lib_conversation import _normalize
    raw = ("<command-message>frontend-design:frontend-design</command-message>"
           "<command-name>/frontend-design</command-name>"
           "<command-args>Audit the reader UI and file issues.</command-args>")
    obj = {"type": "user", "uuid": "u1",
           "message": {"content": [{"type": "text", "text": raw}]}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "human"
    assert row.text == "Audit the reader UI and file issues."
    # the raw wrapper survives in blocks_json (badge derives command_name from it)
    assert "<command-name>/frontend-design</command-name>" in row.blocks_json


def test_command_args_str_content_promoted_to_human_at_ingest():
    # the str-content carrier shape (content is a bare string) also promotes
    from _lib_conversation import _normalize
    raw = ("<command-name>/effort</command-name><command-args>max</command-args>")
    obj = {"type": "user", "uuid": "u1b", "message": {"content": raw}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "human" and row.text == "max"


def test_empty_command_args_stays_meta_at_ingest():
    from _lib_conversation import _normalize
    raw = ("<command-name>/clear</command-name>"
           "<command-message>clear</command-message><command-args></command-args>")
    obj = {"type": "user", "uuid": "u2",
           "message": {"content": [{"type": "text", "text": raw}]}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "meta"
    assert row.text == ""


def test_command_args_with_attachment_stays_human_unpromoted_full_text():
    # all-text guard: a marker text block PLUS an image is NOT a clean command
    # invocation → it stays a plain human turn (not a promoted args turn).
    from _lib_conversation import _normalize
    raw = "<command-name>/x</command-name><command-args>hi</command-args>"
    obj = {"type": "user", "uuid": "u3", "message": {"content": [
        {"type": "text", "text": raw},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": "AA"}},
    ]}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "human"
    # NOT collapsed to args — the full raw text rides through (the marker+image
    # case is the documented non-promotion shape)
    assert row.text == raw


def test_command_args_promoted_text_is_fts_searchable():
    # the promoted args become the searchable `text` column (title + FTS facet)
    from _lib_conversation import _normalize
    raw = ("<command-name>/review</command-name>"
           "<command-args>Review the conversation reader code.</command-args>")
    obj = {"type": "user", "uuid": "u4",
           "message": {"content": [{"type": "text", "text": raw}]}}
    row = _normalize(obj, "user", 0)
    assert row.entry_type == "human"
    assert "conversation reader" in row.text


# ──────────────────────────────────────────────────────────────────────────
# #186 Task 1E: _strip_ansi helper + ingest-layer ANSI stripping. ANSI control
# sequences (terminal SGR/CSI/OSC) are stripped from the str-content path, the
# text-block txt, and thinking text in _blocks_and_text — so FTS indexes clean
# tokens for new rows. _stringify is NOT stripped (Bash colors preserved).
# ──────────────────────────────────────────────────────────────────────────


def test_blocks_and_text_strips_ansi_str_path():
    from _lib_conversation import _blocks_and_text
    blocks, text = _blocks_and_text("Set model to \x1b[1mFable 5\x1b[22m now")
    assert "\x1b" not in text and "Fable 5" in text
    assert all("\x1b" not in b.get("text", "") for b in blocks)


def test_blocks_and_text_strips_ansi_text_block():
    from _lib_conversation import _blocks_and_text
    blocks, text = _blocks_and_text(
        [{"type": "text", "text": "hello \x1b[31mred\x1b[0m world"}])
    assert "\x1b" not in text and "red" in text
    assert all("\x1b" not in b.get("text", "") for b in blocks)


def test_blocks_and_text_strips_ansi_thinking():
    from _lib_conversation import _blocks_and_text
    blocks, _ = _blocks_and_text(
        [{"type": "thinking", "thinking": "weigh \x1b[1moptions\x1b[22m"}])
    think = [b for b in blocks if b["kind"] == "thinking"][0]
    assert "\x1b" not in think["text"] and "options" in think["text"]


def test_stringify_preserves_ansi_for_bash():
    from _lib_conversation import _stringify
    # Bash tool_result stringifier MUST preserve SGR for AnsiText colorization.
    assert "\x1b[31m" in _stringify("\x1b[31mred\x1b[0m")
    assert "\x1b[32m" in _stringify(
        [{"type": "text", "text": "\x1b[32mgreen\x1b[0m"}])


def test_strip_ansi_handles_osc_and_lone_esc():
    from _lib_conversation import _strip_ansi
    # OSC (BEL-terminated)
    assert _strip_ansi("a\x1b]0;title\x07b") == "ab"
    # OSC (ST-terminated)
    assert _strip_ansi("a\x1b]0;title\x1b\\b") == "ab"
    # lone / truncated ESC
    assert _strip_ansi("a\x1bb") == "ab"
    # SGR / CSI
    assert _strip_ansi("a\x1b[1mb") == "ab"
    assert _strip_ansi("\x1b[38;5;201mx\x1b[0m") == "x"
    # ordinary '[', digits, 'm' in prose are untouched
    assert _strip_ansi("array[0] has m items") == "array[0] has m items"
    # empty / None passthrough
    assert _strip_ansi("") == ""
    assert _strip_ansi(None) is None
