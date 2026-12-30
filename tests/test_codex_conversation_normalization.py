"""#294 S6 — Codex conversation normalization (schema, FTS lifecycle, kernel).

Contract-pinned test module name (S0 ``futureTestTargets``). Grows task-by-task:
Task 2 adds the normalized-table schema + independent Codex FTS lifecycle here;
later tasks add the kernel, ingest, assembly, browse, search, and dispatch
classes to the same file.
"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import sys

import pytest

from conftest import (load_script, redirect_paths)

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _cctally_db as db  # noqa: E402
import _cctally_core as core  # noqa: E402
import _lib_codex_conversation as kern  # noqa: E402
import _lib_codex_landmarks as landmarks  # noqa: E402
import _lib_codex_conversation_query as q  # noqa: E402
import _lib_conversation as lc  # noqa: E402
import _lib_conversation_anon as anon  # noqa: E402
import _lib_conversation_dispatch as disp  # noqa: E402
import _lib_conversation_query as lcq  # noqa: E402
import _lib_jsonl as lj  # noqa: E402
import _lib_pricing as pricing  # noqa: E402
import _lib_source_identity as identity  # noqa: E402
from tests._provider_token_text import (  # noqa: E402
    assert_token_carried,
    assert_tokens_absent,
    per_run_literals,
)

CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1"
ROOT_A = "/synthetic/root-a/project-red"
ROOT_B = "/synthetic/root-b/project-blue"
MODEL = "gpt-synthetic-codex"


def _events(scenario: str, *, root: str = ROOT_A) -> list:
    """Parse a corpus scenario through the S1 fused iterator into the physical
    event batch normalize_codex_events consumes."""
    path = CORPUS / "rollouts" / f"{scenario}.jsonl"
    state = lj._CodexIterState()
    with path.open("rb") as fh:
        emissions = list(lj._iter_codex_fused_records_with_offsets(
            fh, str(path), state=state, source_root_key=identity.source_root_key(root)))
    return [em.event for em in emissions]


def _normalize(scenario: str, *, root: str = ROOT_A) -> kern.CodexNormalizationResult:
    return kern.normalize_codex_events(
        _events(scenario, root=root), initial=kern.CodexStickyState())


# ── schema helpers (mirrors tests/test_codex_fused_ingest.py) ─────────────────


def _cache_schema() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    db._apply_cache_schema(conn)
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> list[tuple[str, str, int]]:
    return [
        (str(row[1]), str(row[2]), int(row[3]))
        for row in conn.execute(f"PRAGMA table_info({table})")
    ]


def _schema_sql(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = ?", (name,)
    ).fetchone()
    assert row is not None and row[0] is not None, f"missing schema object {name}"
    return str(row[0])


def _trigger_map(conn: sqlite3.Connection, like: str) -> dict[str, str]:
    return {
        str(name): str(sql)
        for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE ?",
            (like,),
        )
    }


def _insert_msg(
    conn: sqlite3.Connection,
    *,
    offset: int,
    text: str = "",
    search_tool: str = "",
    search_thinking: str = "",
    conversation_key: str = "conv-a",
    source_root_key: str = "root-a",
    source_path: str = "/synthetic/root-a/a.jsonl",
    kind: str = "assistant",
    record_family: str = "response_item",
) -> None:
    conn.execute(
        """INSERT INTO codex_conversation_messages
           (conversation_key, source_root_key, source_path, line_offset,
            timestamp_utc, turn_id, call_id, kind, event_type, record_family,
            model, text, content_digest, content_len, detail_json,
            search_tool, search_thinking)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            conversation_key, source_root_key, source_path, offset,
            "2026-07-14T12:00:00+00:00", "turn-a", None, kind, None, record_family,
            "gpt-synthetic-codex", text, "d" * 32, len(text.encode("utf-8")), None,
            search_tool, search_thinking,
        ),
    )


# ── §3.1–§3.3 schema exactness ────────────────────────────────────────────────


def test_codex_conversation_messages_schema_is_exact():
    conn = _cache_schema()
    try:
        assert _columns(conn, "codex_conversation_messages") == [
            ("id", "INTEGER", 0),
            ("conversation_key", "TEXT", 1),
            ("source_root_key", "TEXT", 1),
            ("source_path", "TEXT", 1),
            ("line_offset", "INTEGER", 1),
            ("timestamp_utc", "TEXT", 0),
            ("turn_id", "TEXT", 0),
            ("call_id", "TEXT", 0),
            ("kind", "TEXT", 1),
            ("event_type", "TEXT", 0),
            ("record_family", "TEXT", 1),
            ("model", "TEXT", 0),
            ("text", "TEXT", 0),
            ("content_digest", "TEXT", 1),
            ("content_len", "INTEGER", 1),
            ("detail_json", "TEXT", 0),
            ("search_tool", "TEXT", 0),
            ("search_thinking", "TEXT", 0),
        ]
        sql = _schema_sql(conn, "codex_conversation_messages")
        assert "CHECK(content_len >= 0)" in sql
        assert "UNIQUE(source_path, line_offset)" in sql
        assert "AUTOINCREMENT" not in sql  # rowid alias; §3.5 byte-idempotency

        indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {
            "idx_codex_conv_msgs_conversation",
            "idx_codex_conv_msgs_source",
        } <= indexes
    finally:
        conn.close()


def test_codex_conversation_messages_content_len_check_rejects_negative():
    conn = _cache_schema()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO codex_conversation_messages
                   (conversation_key, source_root_key, source_path, line_offset,
                    kind, record_family, content_digest, content_len)
                   VALUES ('c','r','/p',1,'assistant','response_item','d', -1)"""
            )
    finally:
        conn.close()


def test_codex_conversation_messages_unique_physical_key():
    conn = _cache_schema()
    try:
        _insert_msg(conn, offset=1, text="a")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_msg(conn, offset=1, text="b")
    finally:
        conn.close()


def test_codex_conversation_rollups_schema_is_exact():
    conn = _cache_schema()
    try:
        assert _columns(conn, "codex_conversation_rollups") == [
            ("conversation_key", "TEXT", 1),
            ("source_root_key", "TEXT", 1),
            ("parent_thread_id", "TEXT", 0),
            ("item_count", "INTEGER", 1),
            ("started_utc", "TEXT", 0),
            ("last_activity_utc", "TEXT", 0),
            ("project_key", "TEXT", 0),
            ("project_label", "TEXT", 0),
            ("models_json", "TEXT", 0),
            ("title", "TEXT", 0),
            ("render_revision", "INTEGER", 1),
        ]
        sql = _schema_sql(conn, "codex_conversation_rollups")
        assert "PRIMARY KEY" in sql
        indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_codex_conv_rollups_recent" in indexes
        recent_sql = _schema_sql(conn, "idx_codex_conv_rollups_recent")
        assert "last_activity_utc DESC" in recent_sql
        assert "conversation_key DESC" in recent_sql
    finally:
        conn.close()


def test_codex_conversation_file_touches_schema_is_exact():
    conn = _cache_schema()
    try:
        assert _columns(conn, "codex_conversation_file_touches") == [
            ("message_id", "INTEGER", 1),
            ("conversation_key", "TEXT", 1),
            ("source_path", "TEXT", 1),
            ("file_path", "TEXT", 1),
            ("tool", "TEXT", 1),
        ]
        sql = _schema_sql(conn, "codex_conversation_file_touches")
        assert "UNIQUE(message_id, file_path, tool)" in sql
        indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_codex_conv_touches_source" in indexes
    finally:
        conn.close()


def test_codex_session_files_gains_last_turn_id():
    conn = _cache_schema()
    try:
        cols = {c[0] for c in _columns(conn, "codex_session_files")}
        assert "last_turn_id" in cols
    finally:
        conn.close()


# ── §3.4 independent Codex FTS lifecycle ─────────────────────────────────────


def test_fresh_cache_creates_codex_fts_and_leaves_claude_triggers_byte_unchanged():
    conn = _cache_schema()
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "codex_conversation_fts" in tables
        codex_triggers = set(_trigger_map(conn, "codex_conv_fts_%"))
        assert codex_triggers == {"codex_conv_fts_ai", "codex_conv_fts_ad", "codex_conv_fts_au"}

        # Snapshot the Claude message + title FTS trigger SQL, then run the full
        # Codex FTS lifecycle (full-clear + drop/recreate the Codex triggers).
        claude_before = {
            **_trigger_map(conn, "conv_fts_%"),
            **_trigger_map(conn, "conv_title_fts_%"),
        }
        assert "conv_fts_ai" in claude_before and "conv_title_fts_ai" in claude_before

        _insert_msg(conn, offset=1, text="alpha bravo")
        db._codex_conversation_fts_full_clear(conn)
        db._drop_codex_conversation_fts_triggers(conn)
        db._create_codex_conversation_fts_triggers(conn)

        claude_after = {
            **_trigger_map(conn, "conv_fts_%"),
            **_trigger_map(conn, "conv_title_fts_%"),
        }
        # Codex names must never appear in the Claude-scoped snapshot.
        assert not any(name.startswith("codex_") for name in claude_before)
        assert claude_after == claude_before, "Claude FTS trigger SQL must be byte-unchanged"
    finally:
        conn.close()


def test_codex_fts_indexes_and_matches_rows():
    conn = _cache_schema()
    try:
        _insert_msg(conn, offset=1, text="unmistakable prose token")
        _insert_msg(conn, offset=2, text="different words entirely", source_path="/p2")
        hits = conn.execute(
            "SELECT rowid FROM codex_conversation_fts WHERE codex_conversation_fts MATCH ?",
            ("unmistakable",),
        ).fetchall()
        assert len(hits) == 1
    finally:
        conn.close()


def test_legacy_claude_fts_cache_still_gains_codex_fts(tmp_path):
    """A cache whose Claude FTS is the legacy single-column shape (which makes
    _apply_cache_schema early-return) must STILL gain the Codex FTS, because the
    Codex lifecycle runs before that early-return."""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    try:
        db._apply_cache_schema(conn)
        # Tear the split conversation_fts down to the legacy single-column shape.
        db._drop_conversation_fts_triggers(conn)
        conn.execute("DROP TABLE IF EXISTS codex_conversation_fts")
        db._drop_codex_conversation_fts_triggers(conn)
        conn.execute("DROP TABLE IF EXISTS conversation_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE conversation_fts USING fts5("
            "text, content='conversation_messages', content_rowid='id')")
        db._create_conversation_fts_legacy_triggers(conn)
        conn.commit()
    finally:
        conn.close()

    conn = sqlite3.connect(path)
    try:
        # This early-returns for Claude (legacy shape), but must still stand up
        # the Codex FTS beforehand.
        db._apply_cache_schema(conn)
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "codex_conversation_fts" in tables
        assert set(_trigger_map(conn, "codex_conv_fts_%")) == {
            "codex_conv_fts_ai", "codex_conv_fts_ad", "codex_conv_fts_au",
        }
    finally:
        conn.close()


def test_codex_fts_unavailable_at_creation_sets_marker_and_skips_ddl(monkeypatch):
    monkeypatch.setattr(db, "_fts5_available", lambda conn: False)
    conn = _cache_schema()
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "codex_conversation_fts" not in tables
        assert not _trigger_map(conn, "codex_conv_fts_%")
        assert conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='codex_fts_unavailable'"
        ).fetchone() is not None
        # A normalized-row INSERT must still succeed (no orphan trigger).
        _insert_msg(conn, offset=1, text="under like fallback")
    finally:
        conn.close()


def test_codex_capable_then_unavailable_reopen_drops_only_codex_triggers(tmp_path, monkeypatch):
    path = tmp_path / "cap.db"
    conn = sqlite3.connect(path)
    try:
        db._apply_cache_schema(conn)  # FTS-capable creation
        assert set(_trigger_map(conn, "codex_conv_fts_%"))
    finally:
        conn.close()

    # Reopen under a build without FTS5.
    monkeypatch.setattr(db, "_fts5_available", lambda conn: False)
    conn = sqlite3.connect(path)
    try:
        db._apply_cache_schema(conn)
        assert not _trigger_map(conn, "codex_conv_fts_%"), "Codex triggers must be dropped"
        # Claude triggers must ALSO be handled by their own branch; assert Codex
        # marker set and a normalized INSERT succeeds (no orphan trigger error).
        assert conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='codex_fts_unavailable'"
        ).fetchone() is not None
        _insert_msg(conn, offset=5, text="post-downgrade insert")
        conn.commit()
    finally:
        conn.close()


def test_codex_fts_recovery_recreates_and_rebuilds_and_clears_marker(tmp_path, monkeypatch):
    path = tmp_path / "rec.db"
    # Create FTS-unavailable, then ingest a row (no trigger indexes it).
    monkeypatch.setattr(db, "_fts5_available", lambda conn: False)
    conn = sqlite3.connect(path)
    try:
        db._apply_cache_schema(conn)
        _insert_msg(conn, offset=1, text="recoverable token")
        conn.commit()
    finally:
        conn.close()

    # Reopen FTS-capable: recovery must create the vtable, rebuild from base
    # rows, and clear the marker.
    monkeypatch.undo()
    conn = sqlite3.connect(path)
    try:
        db._apply_cache_schema(conn)
        assert conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='codex_fts_unavailable'"
        ).fetchone() is None
        hits = conn.execute(
            "SELECT rowid FROM codex_conversation_fts WHERE codex_conversation_fts MATCH ?",
            ("recoverable",),
        ).fetchall()
        assert len(hits) == 1, "recovery must rebuild pre-recovery rows into the index"
    finally:
        conn.close()


def test_codex_fts_full_clear_empties_index_and_is_shadow_byte_idempotent():
    conn = _cache_schema()
    try:
        _insert_msg(conn, offset=1, text="clearable one")
        _insert_msg(conn, offset=2, text="clearable two", source_path="/p2")
        db._codex_conversation_fts_full_clear(conn)
        # Base + FTS both empty.
        assert conn.execute("SELECT COUNT(*) FROM codex_conversation_messages").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_fts WHERE codex_conversation_fts MATCH ?",
            ("clearable",),
        ).fetchone()[0] == 0

        def shadow_dump() -> list[str]:
            return [
                line for line in conn.iterdump()
                if "codex_conversation_fts" in line
            ]

        first = shadow_dump()
        db._codex_conversation_fts_full_clear(conn)
        second = shadow_dump()
        assert first == second, "repeated full-clear must be shadow-table byte-idempotent"
    finally:
        conn.close()


# ── Task 3: digest contract (§3.1) ────────────────────────────────────────────


def test_digest_known_vectors_and_canonicalization():
    dom = kern.CODEX_CONVERSATION_DIGEST_DOMAIN
    assert dom == b"cctally-codex-conversation-digest-v1\0"
    # empty digests the domain-only prefix.
    assert kern.content_digest("") == hashlib.sha256(dom).hexdigest()[:32]
    assert kern.content_digest(None) == kern.content_digest("")
    # line-ending normalization ONLY.
    assert kern.content_digest("x\r\ny") == kern.content_digest("x\ny")
    assert kern.content_digest("x\ry") == kern.content_digest("x\ny")
    # whitespace/indentation preserved.
    assert kern.content_digest("a  b") != kern.content_digest("a b")
    assert kern.content_digest("\tcode") != kern.content_digest("code")
    # ANSI preserved (never stripped for the digest).
    assert kern.content_digest("\x1b[31mred") != kern.content_digest("red")
    # unicode over UTF-8 bytes.
    u = "héllo — 日本語"
    assert kern.content_digest(u) == hashlib.sha256(dom + u.encode("utf-8")).hexdigest()[:32]


def test_harness_marker_parser_is_closed_trailing_and_privacy_safe():
    clean, markers = kern._segment_harness_markers(
        "Visible prose.\n\n::git-push{cwd=\"/private/synthetic\" branch=\"feat/x\"}")
    assert clean == "Visible prose."
    assert markers == [
        {"schema_version": 1, "type": "git", "action": "push"}]
    assert "/private" not in json.dumps(markers)

    lookalikes = (
        "Inline ::git-stage{cwd=\"/private/inline\"} prose.\n"
        "```text\n::git-stage{cwd=\"/private/fenced\"}\n```\n"
        "::git-stage{cwd=\"/private/bad\" extra=\"unknown\"}")
    assert kern._segment_harness_markers(lookalikes) == (lookalikes, [])
    assert kern._parse_marker_directive(
        "::git-unknown{cwd=\"/private/unknown\"}") is None
    assert kern._parse_memory_citation([
        "<oai-mem-citation>", "<citation_entries>", "not a citation",
        "</citation_entries>", "<rollout_ids>", "</rollout_ids>",
        "</oai-mem-citation>",
    ]) is None
    # content_len is UTF-8 byte length of the canonical text.
    assert kern.content_len("日本") == len("日本".encode("utf-8")) == 6
    assert kern.content_len("x\r\ny") == kern.content_len("x\ny") == 3


def test_display_caps_are_equal_by_test_to_claude_constants():
    assert kern.CODEX_TEXT_CAP == lc._TOOL_RESULT_CAP
    assert kern.CODEX_TITLE_MAX == lcq._TITLE_MAX


# ── Task 3: taxonomy + sticky state (§4.1 / §4.2) ─────────────────────────────


def test_taxonomy_mapping_over_modern_full():
    result = _normalize("modern-full")
    rows = result.rows
    # session_meta / turn_context / token_count never normalize.
    assert not any(r.event_type in ("session_meta", "turn_context", "token_count") for r in rows)
    seen = {(r.record_family, r.event_type): r.kind for r in rows}
    assert seen[("response_item", "message")] in ("user", "assistant")
    assert seen[("response_item", "reasoning")] == "reasoning"
    assert seen[("response_item", "function_call")] == "tool_call"
    assert seen[("response_item", "function_call_output")] == "tool_output"
    assert seen[("response_item", "web_search_call")] == "tool_call"
    assert seen[("event_msg", "agent_message")] == "assistant"
    assert seen[("event_msg", "agent_reasoning")] == "reasoning"
    assert seen[("event_msg", "user_message")] == "user"
    assert seen[("event_msg", "task_started")] == "event"
    assert seen[("event_msg", "patch_apply_end")] == "event"
    # Both prose families are retained (never discarded at ingest).
    families = {r.record_family for r in rows if r.kind == "assistant"}
    assert families == {"response_item", "event_msg"}
    # Sticky turn + model stamped from turn_context.
    assert all(r.turn_id == "turn-a" for r in rows)
    assert all(r.model == MODEL for r in rows)
    # patch_apply_end feeds a file touch.
    assert any(t.file_path == "synthetic.txt" and t.tool == "apply_patch"
               for t in result.touches)


def test_patch_dict_changes_feed_normalized_file_touches():
    event = dataclasses.replace(
        _events("modern-full")[0],
        record_type="event_msg",
        event_type="patch_apply_end",
        line_offset=999,
        conversation_key="dict-patch-conversation",
        payload_json=json.dumps({"payload": {
            "type": "patch_apply_end",
            "changes": {
                "src/alpha.py": {"type": "update"},
                "src/beta.py": {"type": "add", "content": "new\n"},
            },
        }}),
    )

    result = kern.normalize_codex_events(
        [event], initial=kern.CodexStickyState())

    assert [
        (touch.file_path, touch.tool, touch.line_offset)
        for touch in result.touches
    ] == [
        ("src/alpha.py", "apply_patch", 999),
        ("src/beta.py", "apply_patch", 999),
    ]


def test_search_split_columns_route_by_kind():
    rows = _normalize("modern-full").rows
    for r in rows:
        if r.kind in ("user", "assistant"):
            assert r.search_tool == "" and r.search_thinking == ""
        elif r.kind == "reasoning":
            assert r.text == "" and r.search_tool == "" and r.search_thinking
        elif r.kind in ("tool_call", "tool_output", "event"):
            assert r.text == "" and r.search_thinking == "" and r.search_tool


def test_session_meta_resets_and_unknown_types_skip():
    # unknown-records has no session_meta -> identity-less -> zero rows.
    assert _normalize("unknown-records").rows == []
    # legacy-envelope is a bare token_count record with no thread identity.
    assert _normalize("legacy-envelope").rows == []


def test_sticky_turn_delta_resume_seam():
    events = _events("modern-full")
    # Split right after the turn_context record.
    split = next(i for i, e in enumerate(events) if e.record_type == "turn_context") + 1
    first = kern.normalize_codex_events(events[:split], initial=kern.CodexStickyState())
    assert first.terminal.turn_id == "turn-a"
    assert first.terminal.model == MODEL
    second = kern.normalize_codex_events(events[split:], initial=first.terminal)
    assert second.rows, "second batch must produce rows"
    # The first response_item row in the resumed batch inherits the sticky turn.
    first_resp = next(r for r in second.rows if r.record_family == "response_item")
    assert first_resp.turn_id == "turn-a"
    assert first_resp.model == MODEL


def test_field_level_degradation_keeps_the_row():
    ev = lj.CodexPhysicalEvent(
        source_path="/synthetic/root-a/x.jsonl", line_offset=1,
        source_root_key="root-a", conversation_key="conv-x",
        native_thread_id="native", root_thread_id="root", parent_thread_id=None,
        timestamp_utc="2026-07-14T12:00:00+00:00", record_type="response_item",
        event_type="message", turn_id=None, call_id=None,
        payload_json='{"payload": {"type": "message", "role": "assistant", "content": "not-a-list"}}',
    )
    result = kern.normalize_codex_events([ev], initial=kern.CodexStickyState())
    assert len(result.rows) == 1
    assert result.rows[0].kind == "assistant"
    assert result.rows[0].text == ""  # malformed content degrades to empty prose


# ── Task 3: mirror pairing / grouping / title (§5.2 / §5.3 / §4.3) ────────────


def _kept_texts(rows):
    kept, _ = kern.pair_mirrors(rows)
    return [r.text or (r.search_tool or r.search_thinking) for r in kept]


def test_mirror_pairing_shapes():
    rows = _normalize("mirror-pairing").rows
    kept, suppressed = kern.pair_mirrors(rows)
    kept_texts = _kept_texts(rows)

    # exact mirror pair: the event_msg member is suppressed, one canonical kept.
    assert kept_texts.count("Mirror assistant reply") == 1
    # non-mirror event prose survives.
    assert "Unique event-only note" in kept_texts
    # whitespace-sensitive variants never pair (both survive).
    assert "code x  y" in kept_texts and "code x y" in kept_texts
    # multiset: 1 response + 3 identical events -> one pairs, two survive.
    assert kept_texts.count("Triple echo") == 3
    # repeated identical prompts -> both survive (distinct offsets).
    assert kept_texts.count("Repeat prompt") == 2
    # distant identical cross-TURN rows never pair.
    assert kept_texts.count("Distant cross echo") == 2

    # over-cap distinct texts sharing a capped prefix: capped text collides,
    # digests differ, so they must NOT pair.
    over = [r for r in rows if len(r.text) == kern.CODEX_TEXT_CAP]
    assert len(over) == 2
    assert over[0].text == over[1].text  # capped display collides
    assert over[0].content_digest != over[1].content_digest  # pre-cap digest differs
    assert over[0] in kept and over[1] in kept


def test_unturned_adjacency_pairing():
    rows = _normalize("unturned-event-prose").rows
    kept_texts = _kept_texts(rows)
    # adjacent mirror pair collapses to one canonical.
    assert kept_texts.count("Unturned reply") == 1
    # unique event prose survives.
    assert "Solo unturned note" in kept_texts
    # non-adjacent duplicate (intervening same-kind row) retains BOTH.
    assert kept_texts.count("Coincidence") == 2


# ── #463 S1 (F5): reasoning containment beside exact-digest pairing ───────────
#
# Exact-digest pairing structurally cannot collapse the general reasoning case,
# because the two extraction paths build the identity differently: a
# response_item reasoning row's text is `"\n".join([summary, body])` (:1225) and
# an event_msg agent_reasoning row's is the raw single string (:1268). They
# coincide only when the body is empty and the raw text equals the summary
# exactly. The real relation is containment — one aggregate carries the parts
# that each arrived earlier as their own event.
#
# Measured 2026-08-02 against a read-only copy of the production store
# (conversations.db, 5.02 GB, 27,357 reasoning rows). Of the 17,149 turned
# event_msg reasoning rows, 4,883 are already suppressed by exact-digest
# pairing; ALL 12,266 that survive it are contained in exactly one same-turn
# aggregate, with 0 orphans and 0 present-but-not-contained. Rendered reasoning
# rows drop from 22,474 to 10,208, a 2.20x reduction (2.68x measured against the
# raw 27,357-row population, versus the 2.73x the epic predicted).


def _reasoning_row(*, family, turn, title=None, summary=None, body=None,
                   digest=None, offset=None):
    """One normalized reasoning row carrying the stored projection.

    The projection is written into ``detail_json`` — the same place
    ``_reasoning_projection`` puts it and the only place the containment pass is
    allowed to read. ``search_thinking`` is deliberately NOT the source: it is
    capped at 16,000 characters (:1444) and stores `summary + "\\n" + body` for a
    response item (:1225), so it cannot tell a title from a title-plus-body.
    """
    reasoning = {"schema_version": 1,
                 "source": "response_item" if family == "response_item" else "agent_reasoning"}
    if title is not None:
        reasoning["title"] = title
    if summary is not None:
        reasoning["summary"] = summary
    if body is not None:
        reasoning["body"] = body
    text = "\n".join(p for p in (title or summary or "", body or "") if p)
    _reasoning_row.counter = getattr(_reasoning_row, "counter", 0) + 1
    line = _reasoning_row.counter if offset is None else offset
    return kern.CodexNormalizedRow(
        conversation_key="ck", source_root_key="srk",
        source_path="/synthetic/root-a/rollout.jsonl", line_offset=line,
        timestamp_utc=f"2026-07-14T12:00:{line:02d}Z", turn_id=turn,
        call_id=None, kind="reasoning", event_type=None, record_family=family,
        model=MODEL, text="",
        content_digest=digest if digest is not None else kern.content_digest(
            f"{family}:{line}:{text}"),
        content_len=len(text),
        detail_json=json.dumps({"reasoning": reasoning}),
        search_tool="", search_thinking=text)


def test_event_msg_reasoning_contained_in_an_aggregate_is_suppressed():
    rows = [
        _reasoning_row(family="response_item", turn="t1",
                       title="Inspecting git worktree usage",
                       body="checked five roots"),
        _reasoning_row(family="event_msg", turn="t1",
                       title="Inspecting git worktree usage"),
    ]
    kept, suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 1
    assert kept[0].record_family == "response_item"
    assert 1 in suppressed
    # The partner map is the contract search and find use to fold a suppressed
    # row onto its survivor, so a containment match must name its aggregate.
    assert kern.pair_mirror_partners(rows)[1] == 0


def test_orphan_event_msg_reasoning_is_never_suppressed():
    rows = [_reasoning_row(family="event_msg", turn="t1", title="Solo thought")]
    kept, suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 1
    assert suppressed == set()


def test_reasoning_containment_never_crosses_a_turn():
    rows = [
        _reasoning_row(family="response_item", turn="t1", title="Shared heading"),
        _reasoning_row(family="event_msg", turn="t2", title="Shared heading"),
    ]
    kept, suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 2 and suppressed == set()


def test_two_identical_event_rows_consume_the_aggregate_only_once():
    rows = [
        _reasoning_row(family="response_item", turn="t1", title="Same"),
        _reasoning_row(family="event_msg", turn="t1", title="Same"),
        _reasoning_row(family="event_msg", turn="t1", title="Same"),
    ]
    kept, _suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 2, "multiset semantics: the aggregate covers ONE occurrence"


def test_an_aggregate_already_consumed_by_exact_digest_pairing_is_not_reused():
    """The two passes share one budget.

    Identical digests make the existing exact-digest pass claim the aggregate
    for the first event. The containment pass must treat that occurrence as
    spent rather than suppressing the second event as well.
    """
    rows = [
        _reasoning_row(family="response_item", turn="t1", title="Echo", digest="d"),
        _reasoning_row(family="event_msg", turn="t1", title="Echo", digest="d"),
        _reasoning_row(family="event_msg", turn="t1", title="Echo", digest="d"),
    ]
    kept, _suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 2


def test_containment_never_spans_two_aggregates():
    """A concatenated match must not suppress a part no aggregate contains.

    Non-vacuity was demonstrated, not assumed. The event text is chosen so that
    joining the turn's aggregates contains it while neither aggregate alone
    does: because projected texts are already whitespace-normalized, the natural
    naive form is `" ".join(projected)`, which yields "Alpha Beta" and swallows
    this event. A probe implementation written that way was run against this
    test and it failed (`assert 2 == 3`) before the per-aggregate version
    replaced it.
    """
    rows = [
        _reasoning_row(family="response_item", turn="t1", title="Alpha"),
        _reasoning_row(family="response_item", turn="t1", title="Beta"),
        _reasoning_row(family="event_msg", turn="t1", body="Alpha\nBeta"),
    ]
    kept, _suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 3


def test_containment_matches_the_production_multi_part_summary_shape():
    """The shape the production store actually holds (measured 2026-08-02).

    An aggregate's ``summary`` concatenates its bold-wrapped parts; each part
    arrived earlier as its own ``event_msg`` whose projection kept the wrapper.
    Both must fold onto that one aggregate.
    """
    rows = [
        _reasoning_row(family="event_msg", turn="t1",
                       body="**Inspecting git worktree usage**\n\n<!-- -->"),
        _reasoning_row(family="event_msg", turn="t1",
                       body="**Verifying complete output reads**\n\n<!-- -->"),
        _reasoning_row(
            family="response_item", turn="t1",
            summary=("**Inspecting git worktree usage**\n\n<!-- -->\n"
                     "**Verifying complete output reads**\n\n<!-- -->")),
    ]
    kept, suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 1
    assert kept[0].record_family == "response_item"
    assert suppressed == {0, 1}


def test_non_reasoning_mirror_kinds_are_untouched_by_containment():
    """Containment is reasoning-specific; an assistant part inside a longer
    assistant row must still survive, because prose is not an aggregate."""
    def _assistant(family, text, line):
        return kern.CodexNormalizedRow(
            conversation_key="ck", source_root_key="srk",
            source_path="/synthetic/root-a/rollout.jsonl", line_offset=line,
            timestamp_utc=f"2026-07-14T13:00:{line:02d}Z", turn_id="t1",
            call_id=None, kind="assistant", event_type=None,
            record_family=family, model=MODEL, text=text,
            content_digest=kern.content_digest(text), content_len=len(text),
            detail_json=None, search_tool="", search_thinking="")

    rows = [_assistant("response_item", "hello world and more", 1),
            _assistant("event_msg", "hello world", 2)]
    kept, suppressed = kern.pair_mirrors(rows)
    assert len(kept) == 2 and suppressed == set()


def test_rollup_item_count_over_mirror_and_wrapper_scenarios():
    mirror_rows = _normalize("mirror-pairing").rows
    # turn-m response item + 2 repeated prompts + turn-n response item = 4.
    assert kern.rollup_item_count(mirror_rows) == 4
    # 7 wrapper prompts (mirror-paired -> one logical each) + 1 meaningful = 8.
    assert kern.rollup_item_count(_normalize("title-wrapper-window").rows) == 8


def test_canonical_items_classes_and_grouping():
    rows = _normalize("mirror-pairing").rows
    kept, _ = kern.pair_mirrors(rows)
    items = kern.canonical_items(kept)
    klasses = [it["klass"] for it in items]
    assert klasses.count("response") == 2      # turn-m + turn-n
    assert klasses.count("prompt") == 2        # two Repeat prompt items
    # response item for turn-m bundles many assistant-side rows.
    turn_m = next(it for it in items if it["klass"] == "response" and it["turn_id"] == "turn-m")
    assert len(turn_m["rows"]) > 1


def test_derive_title_wrapper_window_and_null_case():
    # Meaningful prompt is beyond physical row 12 but inside logical prompt 12.
    assert kern.derive_title(_normalize("title-wrapper-window").rows) == "First meaningful title prompt"
    # mirror-pairing's first (and only) user prompt is a non-wrapper prompt.
    assert kern.derive_title(_normalize("mirror-pairing").rows) == "Repeat prompt"
    # unturned-event-prose has no user prompt at all -> NULL.
    assert kern.derive_title(_normalize("unturned-event-prose").rows) is None


def test_session_a_injected_taxonomy_and_turn_correlation_kernel():
    rows = _normalize("session-a-turn-contract").rows
    meta = [r for r in rows if r.kind == "meta"]
    assert len(meta) == 9
    labels = {
        json.loads(r.detail_json)["meta_label"]
        for r in meta
    }
    assert labels == {
        "permissions", "role", "mode", "plugins", "agents", "skill",
        "model_switch", "context_bundle",
    }
    assert any(json.loads(r.detail_json)["meta_kind"] == "skill" for r in meta)
    assert all(r.text for r in meta), "meta bodies stay available for detail/export"

    # The resumed portion has no turn_context before its response rows. The
    # later explicit patch/task-complete anchor proves they belong to turn-a.
    resumed = [
        r for r in rows
        if r.timestamp_utc and "10:00:22" <= r.timestamp_utc[11:19] <= "10:00:26"
    ]
    assert resumed and {r.turn_id for r in resumed} == {"turn-a"}

    # Unknown user-authored markup is not hidden by a loose XML heuristic.
    ev = lj.CodexPhysicalEvent(
        source_path="/synthetic/root-a/user.jsonl", line_offset=1,
        source_root_key="root-a", conversation_key="conv-user",
        native_thread_id="native", root_thread_id="root", parent_thread_id=None,
        timestamp_utc="2026-07-21T11:00:00Z", record_type="response_item",
        event_type="message", turn_id="turn-user", call_id=None,
        payload_json=json.dumps({"payload": {"type": "message", "role": "user",
                                              "content": [{"text": "<future_harness>user-authored</future_harness>"}]}}),
    )
    unknown = kern.normalize_codex_events(
        [ev], initial=kern.CodexStickyState()).rows[0]
    assert unknown.kind == "user"

    agentish_ev = dataclasses.replace(
        ev,
        line_offset=2,
        payload_json=json.dumps({"payload": {
            "type": "message", "role": "user",
            "content": [{"text": (
                "# AGENTS.md instructions for /synthetic/project\n\n"
                "<INSTRUCTIONS>synthetic policy</INSTRUCTIONS>\n"
                "This trailing prompt must remain user content."
            )}],
        }}),
    )
    agentish = kern.normalize_codex_events(
        [agentish_ev], initial=kern.CodexStickyState()).rows[0]
    assert agentish.kind == "user"

    bundle_text = (
        "<recommended_plugins>synthetic plugins</recommended_plugins>\n"
        "# AGENTS.md instructions for /synthetic/project\n\n"
        "<INSTRUCTIONS>synthetic project policy</INSTRUCTIONS>\n"
        "<environment_context>synthetic environment</environment_context>"
    )
    bundle_ev = dataclasses.replace(
        ev,
        line_offset=3,
        payload_json=json.dumps({"payload": {
            "type": "message", "role": "user",
            "content": [{"text": bundle_text}],
        }}),
    )
    bundle = kern.normalize_codex_events(
        [bundle_ev], initial=kern.CodexStickyState()).rows[0]
    assert bundle.kind == "meta"
    bundle_detail = json.loads(bundle.detail_json)
    assert bundle_detail == {
        "meta_kind": "context",
        "meta_label": "context_bundle",
        "meta_sections": ["plugins", "agents", "environment"],
    }

    agents_env_text = (
        "# AGENTS.md instructions for /synthetic/project\n\n"
        "<INSTRUCTIONS>synthetic project policy</INSTRUCTIONS>\n"
        "<environment_context>synthetic environment</environment_context>"
    )
    agents_env_ev = dataclasses.replace(
        ev,
        line_offset=4,
        payload_json=json.dumps({"payload": {
            "type": "message", "role": "user",
            "content": [{"text": agents_env_text}],
        }}),
    )
    agents_env = kern.normalize_codex_events(
        [agents_env_ev], initial=kern.CodexStickyState()).rows[0]
    assert agents_env.kind == "meta"
    assert json.loads(agents_env.detail_json)["meta_sections"] == [
        "agents", "environment"]


@pytest.fixture(autouse=True)
def _no_detached_drains(monkeypatch):
    """Patch each fresh sibling, including loads through imported aliases."""
    import conftest
    import subprocess
    import sys

    real_load = conftest.load_script_module
    real_popen = subprocess.Popen
    escaped = []

    def patch_current():
        update = sys.modules.get("_cctally_update")
        if update is not None:
            monkeypatch.setattr(update, "_spawn_detached", lambda command: True)

    def load_without_detaching(*args, **kwargs):
        module = real_load(*args, **kwargs)
        patch_current()
        return module

    def guard_detached(*popenargs, **kwargs):
        argv = popenargs[0] if popenargs else kwargs.get("args")
        if (kwargs.get("start_new_session") and isinstance(argv, (list, tuple))
                and argv and str(argv[-1]).startswith("_codex-")):
            escaped.append(tuple(argv))
            raise AssertionError("a Codex detached worker escaped test isolation")
        return real_popen(*popenargs, **kwargs)

    # Every conftest.load_script alias resolves this primitive at call time;
    # wrapping only this module's load_script name would miss helper-owned loads.
    monkeypatch.setattr(conftest, "load_script_module", load_without_detaching)
    monkeypatch.setattr(subprocess, "Popen", guard_detached)
    patch_current()
    yield
    assert not escaped, f"detached Codex worker attempts: {escaped!r}"


# ── Task 4: ingest integration ───────────────────────────────────────────────


def _split_namespace(ns, monkeypatch):
    """Expose split stores only until the integration user's fixture tears down."""
    open_core = ns["open_cache_db"]
    sync_core = ns["sync_codex_cache"]
    sync_claude_core = ns["sync_cache"]

    def open_split():
        core = open_core()
        core.close()
        return ns["open_conversations_db"]()

    def sync_split(_conn, **kwargs):
        core = open_core()
        try:
            stats = sync_core(core, **kwargs)
        finally:
            core.close()
        ns["sync_codex_conversations"](_conn, **kwargs)
        return stats

    monkeypatch.setitem(ns, "open_cache_db", open_split)
    monkeypatch.setitem(ns, "sync_codex_cache", sync_split)

    def sync_claude_split(_conn, **kwargs):
        core = open_core()
        try:
            stats = sync_claude_core(core, **kwargs)
        finally:
            core.close()
        ns["sync_claude_conversations"](_conn, **kwargs)
        return stats

    monkeypatch.setitem(ns, "sync_cache", sync_claude_split)
    return ns


def _stage_codex_provider(tmp_path, monkeypatch, scenarios):
    """Stage one Codex provider root with the given scenarios as rollout files."""
    ns = load_script()
    # Transcripts are kept regardless of age: docs/fixtures-gotchas.md,
    # "Conversation retention is off in test environments (#965)".
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "provider"
    rollouts = {}
    for scenario in scenarios:
        rollout = provider_root / "sessions" / "2026" / "07" / "15" / f"rollout-{scenario}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(CORPUS / "rollouts" / f"{scenario}.jsonl", rollout)
        rollouts[scenario] = rollout
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    return _split_namespace(ns, monkeypatch), provider_root, rollouts


def _codex_turn_records(tool_payloads, *, turn_id="turn-a"):
    """session_meta + turn_context + the given response_item payloads (in order) —
    a minimal single-turn synthetic rollout for kernel tests (§3.4 payload)."""
    recs = [
        {"payload": {"context_window": 272000,
                     "cwd": "/synthetic/root-a/project-red",
                     "git": {"branch": "b", "repository": "r"},
                     "id": "root-thread-x", "instructions": "x",
                     "model": "gpt-x", "model_context_window": 272000,
                     "model_provider": "p",
                     "session_id": "22222222-2222-4222-8222-222222222222",
                     "source": "codex", "thread_source": "root-thread-x",
                     "tools": [{"name": "t"}], "user": "u"},
         "timestamp": "2026-07-14T12:00:00Z", "type": "session_meta"},
        {"payload": {"model": "gpt-x", "model_context_window": 272000,
                     "turn_id": turn_id},
         "timestamp": "2026-07-14T12:01:00Z", "type": "turn_context"},
    ]
    for i, pl in enumerate(tool_payloads):
        recs.append({"payload": pl,
                     "timestamp": f"2026-07-14T12:{2 + i:02d}:00Z",
                     "type": "response_item"})
    return recs


def _stage_codex_records(tmp_path, monkeypatch, records):
    """Stage an arbitrary record list as one Codex rollout under a provider root."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "provider"
    rollout = provider_root / "sessions" / "2026" / "07" / "15" / "rollout-custom.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    with rollout.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    return _split_namespace(ns, monkeypatch), provider_root, rollout


def test_ingest_writes_normalized_rows_rollup_touches(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        rows = conn.execute(
            "SELECT kind, turn_id, model, record_family FROM codex_conversation_messages"
        ).fetchall()
        assert rows, "normalized rows must be written"
        assert {r[0] for r in rows} >= {
            "user", "assistant", "reasoning", "tool_call", "tool_output", "event"}
        assert all(r[1] == "turn-a" for r in rows)
        assert all(r[2] == MODEL for r in rows)
        assert {"response_item", "event_msg"} <= {r[3] for r in rows}

        rollup = conn.execute(
            "SELECT conversation_key, item_count, title, project_key, models_json, "
            "started_utc, last_activity_utc FROM codex_conversation_rollups"
        ).fetchall()
        assert len(rollup) == 1
        _ck, item_count, title, project_key, models_json, started, last = rollup[0]
        assert item_count == 8
        assert title == "Synthetic first meaningful user prompt"
        assert project_key and project_key.startswith("project:")
        assert MODEL in (models_json or "")
        assert started and last

        touches = conn.execute(
            "SELECT file_path, tool FROM codex_conversation_file_touches").fetchall()
        assert ("synthetic.txt", "apply_patch") in touches
        # message linkage resolves to a real normalized row.
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_file_touches t "
            "JOIN codex_conversation_messages m ON m.id = t.message_id"
        ).fetchone()[0] == len(touches)

        assert conn.execute(
            "SELECT last_turn_id FROM codex_conversation_source_files"
        ).fetchone()[0] == "turn-a"
    finally:
        conn.close()


def test_ingest_normalized_batch_is_atomic_and_next_sync_retries(tmp_path, monkeypatch):
    """A failed transcript batch rolls back and its independent cursor retries."""
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    denied = {"count": 0}

    def deny_first_msg_insert(action, arg1, _arg2, _db, _source):
        if action == sqlite3.SQLITE_INSERT and arg1 == "codex_conversation_messages":
            if denied["count"] == 0:
                denied["count"] += 1
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    try:
        conn.set_authorizer(deny_first_msg_insert)
        ns["sync_codex_cache"](conn)
        conn.set_authorizer(None)
        assert denied == {"count": 1}
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages"
        ).fetchone()[0] == 0
        ns["sync_codex_cache"](conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages").fetchone()[0] > 0
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_rollups").fetchone()[0] == 1
    finally:
        conn.set_authorizer(None)
        conn.close()


def test_truncation_rederives_normalized_rows(tmp_path, monkeypatch):
    # Stage the LARGE mirror-pairing file first, then overwrite with the smaller
    # modern-full file so the size shrinks and the truncation-reset path fires.
    ns, _root, rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["mirror-pairing"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        before = conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages").fetchone()[0]
        assert before > 0
        shutil.copyfile(CORPUS / "rollouts" / "modern-full.jsonl", rollouts["mirror-pairing"])
        ns["sync_codex_cache"](conn)
        texts = {r[0] for r in conn.execute(
            "SELECT text FROM codex_conversation_messages WHERE text != ''")}
        assert "Mirror assistant reply" not in texts        # old content gone
        assert "Synthetic assistant response" in texts       # new content present
        # rollup re-derived for the new conversation only.
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_rollups").fetchone()[0] == 1
    finally:
        conn.close()


def test_rebuild_with_empty_root_preserves_all_three_normalized_tables(
    tmp_path, monkeypatch,
):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages").fetchone()[0] > 0
        tables = (
            "codex_conversation_messages",
            "codex_conversation_file_touches",
            "codex_conversation_rollups",
        )
        before = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }
        before_fts = conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_fts "
            "WHERE codex_conversation_fts MATCH 'Synthetic'"
        ).fetchone()[0]

        # #485: an empty root is unknown filesystem state, not permission to
        # erase the only retained normalized transcript generation.
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-root"))
        refused = ns["sync_codex_cache"](conn, rebuild=True)
        assert refused.prune_refused is True
        assert {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        } == before
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_fts "
            "WHERE codex_conversation_fts MATCH 'Synthetic'"
        ).fetchone()[0] == before_fts
    finally:
        conn.close()


def test_orphan_prune_repairs_rollups_and_survivor_stays_searchable(tmp_path, monkeypatch):
    ns, _root, rollouts = _stage_codex_provider(
        tmp_path, monkeypatch, ["modern-full", "mirror-pairing"])
    conversation_passes = []
    sync_conversations = ns["sync_codex_conversations"]

    def observe_conversations(*args, **kwargs):
        stats = sync_conversations(*args, **kwargs)
        conversation_passes.append(stats)
        return stats

    monkeypatch.setitem(ns, "sync_codex_conversations", observe_conversations)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_rollups").fetchone()[0] == 2
        # Delete conversation A (mirror-pairing) from disk -> orphan prune.
        rollouts["mirror-pairing"].unlink()
        foreground = ns["sync_codex_cache"](conn)
        assert foreground.files_pruned == 0
        assert conversation_passes[-1].files_pruned == 0
        cache = sys.modules["_cctally_cache"]
        assert cache.run_codex_prune_drain(
            wait_for_requests=False).identities_deleted == 1
        assert cache.run_codex_conversation_prune_drain(
            wait_for_requests=False).identities_deleted == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_rollups").fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages "
            "WHERE text = 'Mirror assistant reply'").fetchone()[0] == 0
        # Survivor B (modern-full) stays searchable in FTS AND in LIKE mode.
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_fts "
            "WHERE codex_conversation_fts MATCH 'Synthetic'").fetchone()[0] > 0
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages "
            "WHERE text LIKE '%Synthetic%'").fetchone()[0] > 0
        # And conversation A left no FTS residue.
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_fts "
            "WHERE codex_conversation_fts MATCH 'Mirror'").fetchone()[0] == 0
    finally:
        conn.close()


# ── Task 5: detail / outline assembly (§5.2 / §5.4 / §5.5 / §5.6) ─────────────


def _single_ck(conn) -> str:
    row = conn.execute(
        "SELECT DISTINCT conversation_key FROM codex_conversation_messages").fetchall()
    assert len(row) == 1, f"expected one conversation, got {len(row)}"
    return row[0][0]


# --- item_key algebra (pure, §5.2) ------------------------------------------


def test_item_key_prompt_and_response_share_turn_but_differ():
    resp = q.codex_item_key(
        "conv-x", klass="response", turn_id="turn-a",
        source_path=None, line_offset=None, content_digest=None)
    prompt = q.codex_item_key(
        "conv-x", klass="prompt", turn_id="turn-a",
        source_path="/p", line_offset=3, content_digest="d1")
    assert resp != prompt


def test_item_key_response_is_durable_turn_identity():
    # Same-turn content replacement (different offset + digest) keeps the key —
    # response keys represent durable native-turn identity, not a content gen.
    k1 = q.codex_item_key(
        "conv-x", klass="response", turn_id="turn-a",
        source_path="/p", line_offset=4, content_digest="d1")
    k2 = q.codex_item_key(
        "conv-x", klass="response", turn_id="turn-a",
        source_path="/p2", line_offset=99, content_digest="d2")
    assert k1 == k2


def test_item_key_row_class_offset_scoped_and_independent():
    # Repeated identical prompts -> distinct keys (different offsets); each key is
    # a pure function of its own row, so deleting an earlier duplicate or an
    # out-of-order multi-file append leaves it unchanged.
    a = q.codex_item_key("conv-x", klass="prompt", turn_id=None,
                         source_path="/p", line_offset=1, content_digest="d")
    b = q.codex_item_key("conv-x", klass="prompt", turn_id=None,
                         source_path="/p", line_offset=2, content_digest="d")
    assert a != b
    assert a == q.codex_item_key("conv-x", klass="prompt", turn_id=None,
                                 source_path="/p", line_offset=1, content_digest="d")


def test_item_key_same_offset_replacement_changes_key():
    before = q.codex_item_key("conv-x", klass="prompt", turn_id=None,
                              source_path="/p", line_offset=1, content_digest="old")
    after = q.codex_item_key("conv-x", klass="prompt", turn_id=None,
                             source_path="/p", line_offset=1, content_digest="new")
    assert before != after


def test_item_key_never_leaks_raw_path():
    key = q.codex_item_key("conv-x", klass="prompt", turn_id=None,
                           source_path="/secret/dir/private.jsonl", line_offset=1,
                           content_digest="d")
    assert "/secret/" not in key and "private.jsonl" not in key


# --- cost attribution (§5.4) ------------------------------------------------


@pytest.mark.parametrize("speed", ["standard", "fast"])
def test_detail_cost_reconciles_and_cross_checks(tmp_path, monkeypatch, speed):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        d = q.get_codex_conversation(conn, ck, effective_speed=speed)
        per_item = sum(it["cost_usd"] or 0.0 for it in d["items"])
        assert abs(per_item + d["unattributed_cost_usd"] - d["total_cost_usd"]) < 1e-9
        # modern-full: single accounting row after turn_context -> fully attributed.
        assert abs(d["unattributed_cost_usd"]) < 1e-12
        assert d["total_cost_usd"] > 0
        # cross-check vs codex-session identity (one file = one session = one conv).
        sid = conn.execute(
            "SELECT session_id FROM codex_session_entries").fetchone()[0]
        expected = sum(
            pricing._calculate_codex_entry_cost(m or "", i, c, o, r, speed=speed)
            for m, i, c, o, r in conn.execute(
                "SELECT model, input_tokens, cached_input_tokens, output_tokens, "
                "reasoning_output_tokens FROM codex_session_entries WHERE session_id = ?",
                (sid,)))
        assert abs(d["total_cost_usd"] - expected) < 1e-9
    finally:
        conn.close()


def test_conversation_prices_refresh_after_a_tier_only_change(tmp_path, monkeypatch):
    import _lib_conversation_dispatch as dispatch
    ns, _, _ = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        _write_cache(conn, "UPDATE codex_session_entries SET model='gpt-5'")
        _write_cache(conn, """
            INSERT INTO codex_session_entries (
                source_path, line_offset, timestamp_utc, session_id, model, input_tokens,
                cached_input_tokens, output_tokens, reasoning_output_tokens, total_tokens,
                source_root_key, conversation_key)
            SELECT source_path, line_offset + 1, timestamp_utc, session_id, model, input_tokens,
                cached_input_tokens, output_tokens, reasoning_output_tokens, total_tokens,
                source_root_key, conversation_key FROM codex_session_entries
        """)
        # Each row carries 900 uncached input, 300 cached input and 400 output.
        for units in (2, 3):
            if units == 3:
                _write_cache(conn, "UPDATE codex_session_entries SET service_tier='fast' "
                             "WHERE id=(SELECT MIN(id) FROM codex_session_entries)")
            expected = pytest.approx(units * 0.0051625)
            detail = dispatch.neutral_detail(conn, ck)
            assert detail["total_cost_usd"] == expected
            assert sum(item["cost_usd"] or 0 for item in detail["items"]) == pytest.approx(
                (units - 1) * 0.0051625)
            assert dispatch.neutral_outline(conn, ck)["stats"]["cost_usd"] == expected
            assert _row_costs(dispatch.neutral_browse(conn, source="codex"))[ck] == expected
            assert q._conversation_total_cost(conn, ck, "auto") == expected
        # A warm page is no authority to reuse prices while enrichment is pending.
        _write_cache(conn, "INSERT INTO cache_meta VALUES ('codex_service_tier_pending','1')")
        for read in (lambda: dispatch.neutral_browse(conn, source="codex"),
                     lambda: dispatch.neutral_detail(conn, ck),
                     lambda: dispatch.neutral_outline(conn, ck)):
            with pytest.raises(ns["CodexHistoryUnavailable"]):
                read()
        assert q._conversation_total_cost(conn, ck, "fast") == pytest.approx(4 * 0.0051625)
    finally:
        conn.close()


def test_detail_tokens_are_provider_native(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        d = q.get_codex_conversation(conn, _single_ck(conn), effective_speed="standard")
        assert d["tokens"] == {
            "source": "codex", "input": 1200, "output": 400,
            "cached_input": 300, "reasoning_output": 100}
        # NEVER relabeled into Claude cache vocabulary (S0).
        assert "cache_read" not in d["tokens"] and "cache_create" not in d["tokens"]
        # the carrying response item exposes the same native token union.
        response = next(it for it in d["items"] if it["cost_usd"] is not None)
        assert response["tokens"]["source"] == "codex"
        assert response["tokens"]["reasoning_output"] == 100
    finally:
        conn.close()


# --- threading (§5.5) -------------------------------------------------------


def test_threading_parent_children_from_metadata(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(
        tmp_path, monkeypatch, ["nested-parent", "nested-child"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        parent_ck = conn.execute(
            "SELECT conversation_key FROM codex_conversation_threads "
            "WHERE native_thread_id = 'parent-thread-fixture'").fetchone()[0]
        child_ck = conn.execute(
            "SELECT conversation_key FROM codex_conversation_threads "
            "WHERE parent_thread_id = 'parent-thread-fixture' "
            "AND native_thread_id != 'parent-thread-fixture'").fetchone()[0]

        pd = q.get_codex_conversation(conn, parent_ck, effective_speed="standard")
        assert [c["conversation_key"] for c in pd["children"]] == [child_ck]
        child = pd["children"][0]
        assert child["title"] == "Child thread question"
        assert child["item_count"] == 2
        assert child["cost_usd"] > 0
        assert pd["parent"] is None

        cd = q.get_codex_conversation(conn, child_ck, effective_speed="standard")
        assert cd["parent"] == {"conversation_key": parent_ck,
                                "title": "Parent thread question"}
        assert cd["children"] == []
    finally:
        conn.close()


# ── #463 S1: three-phase assembly + segmentation, end to end ─────────────────


def _big_turn_records(tool_calls: int = 120, *, turn_id="turn-a"):
    """A single turn far past the 40-block segment budget.

    Each call/output pair folds into ONE block, so the turn's block count is
    about ``tool_calls`` plus the surrounding prose — enough to force several
    segments while staying small enough to read in a failure message.
    """
    records = _codex_turn_records([], turn_id=turn_id)
    minute = 2
    for i in range(tool_calls):
        records.append({
            "payload": {"arguments": "{}", "call_id": f"fn-{i}",
                        "name": "fixture_function", "type": "function_call"},
            "timestamp": f"2026-07-14T12:{minute:02d}:{i % 60:02d}Z",
            "type": "response_item"})
        records.append({
            "payload": {"call_id": f"fn-{i}", "output": {"ok": True},
                        "type": "function_call_output"},
            "timestamp": f"2026-07-14T12:{minute + 1:02d}:{i % 60:02d}Z",
            "type": "response_item"})
        minute += 2
    return records


def _detail_of(conn, ck, **kwargs):
    return q.get_codex_conversation(conn, ck, effective_speed="standard", **kwargs)


def test_segmentation_does_not_move_a_turns_cost_carrier(tmp_path, monkeypatch):
    ns, _root, _rollout = _stage_codex_records(
        tmp_path, monkeypatch, _big_turn_records())
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        detail = _detail_of(conn, ck, limit=0)
    finally:
        conn.close()
    responses = [it for it in detail["items"] if it["kind"] == "assistant"]
    # Every non-carrier segment reports null, never zero: a zero is
    # indistinguishable from a genuinely free turn.
    assert all(it["cost_usd"] is None and it["tokens"] is None
               for it in responses[1:])


_APPLY_PATCH_INPUT = (
    "*** Begin Patch\n"
    "*** Update File: synthetic.txt\n"
    "@@\n"
    "-old line\n"
    "+new line\n"
    "*** End Patch"
)


def _fold_shape_records(*, turn_id="turn-a", filler=0, web_owners=2):
    """One turn carrying BOTH fold shapes that id-matching alone does not cover.

    Shape 1 is a native patch completion whose INNER call id differs from the
    outer custom-tool call, which ``_item_blocks_with_rows`` folds by positional
    bracketing — call < event < that call's output — rather than by id. It is the
    common shape in real rollouts: 3,441 of the 4,690 patch completion events in
    the production corpus carry a call id no ``tool_call`` in their turn owns.

    Shape 2 is a ``web_search_completion`` whose call id is owned by
    ``web_owners`` calls, exactly ONE of which is the ``web_search_call``. That
    path narrows its candidates by ``detail.name == "web_search_call"`` BEFORE
    requiring a unique candidate, and imposes no bound on how many calls share
    the id, so it folds at ANY owner count. A registration gate that names a
    fixed count — ``== 1``, or the ``== 2`` this fixture used to be the only
    witness for — leaves the pair ungrouped at every other count, and a segment
    boundary can then fall between the call and its completion.
    """
    recs = _codex_turn_records([], turn_id=turn_id)
    clock = [2]

    def add(record_type, payload):
        minute = clock[0]
        recs.append({
            "payload": payload,
            "timestamp": f"2026-07-14T{12 + minute // 60:02d}:{minute % 60:02d}:00Z",
            "type": record_type,
        })
        clock[0] += 1

    for index in range(filler):
        add("response_item", {"type": "function_call", "call_id": f"pad-{index}",
                              "name": "fixture_function", "arguments": "{}"})
        add("response_item", {"type": "function_call_output",
                              "call_id": f"pad-{index}", "output": {"ok": True}})
    add("response_item", {"type": "custom_tool_call", "call_id": "patch-call-1",
                          "name": "apply_patch", "input": _APPLY_PATCH_INPUT,
                          "status": "completed"})
    add("event_msg", {"type": "patch_apply_end", "call_id": "exec-inner-1",
                      "turn_id": turn_id, "status": "completed",
                      "changes": [{"path": "synthetic.txt"}],
                      "stdout": "ok", "stderr": "", "success": True})
    add("response_item", {"type": "custom_tool_call_output",
                          "call_id": "patch-call-1", "output": {"ok": True}})
    # ``web_owners - 1`` plain function calls share the web search's id, so the
    # turn-scoped owner count is exactly ``web_owners`` and exactly one of those
    # owners is the ``web_search_call`` the completion narrows to.
    for extra in range(web_owners - 1):
        name = "fixture_function" if extra == 0 else f"fixture_function_{extra}"
        add("response_item", {"type": "function_call", "call_id": "web-1",
                              "name": name, "arguments": "{}"})
        add("response_item", {"type": "function_call_output", "call_id": "web-1",
                              "output": {"ok": True}})
    add("response_item", {"type": "web_search_call", "id": "web-1",
                          "status": "completed",
                          "action": {"type": "search", "query": "synthetic query",
                                     "queries": ["synthetic query"]}})
    add("event_msg", {"type": "web_search_end", "call_id": "web-1",
                      "query": "synthetic query",
                      "action": {"type": "search", "query": "synthetic query"},
                      "results": [{"type": "computer_initialize_state",
                                   "domain": "example.test",
                                   "ref_id": "turn0search0",
                                   "snippet": "Synthetic result",
                                   "title": "Synthetic title",
                                   "url": "https://example.test/result"}]})
    return recs


def _block_signature(env):
    """Per-turn block signature, concatenated across that turn's segments."""
    by_turn: dict[str, list] = {}
    for item in env["items"]:
        by_turn.setdefault(item["turn_item_key"], [])
        for block in item["blocks"]:
            detail = block.get("detail") or {}
            card = detail.get("card") if isinstance(detail, dict) else None
            by_turn[item["turn_item_key"]].append((
                block["kind"],
                block.get("call_id"),
                card.get("type") if isinstance(card, dict) else None,
                isinstance(card, dict) and "completion" in card,
                (block.get("output") or {}).get("text"),
            ))
    return by_turn


def test_the_whole_turn_and_the_segments_emit_the_same_blocks(tmp_path, monkeypatch):
    """The page-local builder must agree with the whole-turn builder.

    This is what fold-group atomicity, physical contiguity and the turn-scoped
    ``call_owner_count`` buy: concatenating the segments' blocks reproduces
    exactly what the unsegmented path emits for the same turn.

    The reference is the SAME code path with a large ``SEGMENT_BLOCK_BUDGET``,
    not ``legacy_export=True``. That flag also changes ``fold_patch_completions``,
    ``preserve_marker_text`` and the payload filter, so a comparison against it
    is not single-variable and could pass or fail for a reason unrelated to
    segmentation.

    The fixture carries both fold shapes id-matching alone misses, and the
    budget is swept across every value that produces a boundary, so a boundary
    lands at the tightest possible point rather than at one hand-picked place.
    """
    ns, _root, _rollout = _stage_codex_records(
        tmp_path, monkeypatch, _fold_shape_records(filler=6))
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        monkeypatch.setattr(q.segkern, "SEGMENT_BLOCK_BUDGET", 10 ** 6)
        whole = _block_signature(_detail_of(conn, ck, limit=0))
        assert any(len(sig) > 4 for sig in whole.values()), (
            "the unsegmented reference must hold enough blocks to be split")
        for budget in range(1, 24):
            monkeypatch.setattr(q.segkern, "SEGMENT_BLOCK_BUDGET", budget)
            split = _block_signature(_detail_of(conn, ck, limit=0))
            assert split == whole, f"segment budget {budget} changed the blocks"
    finally:
        conn.close()


# --- status matrix (§5.6) ---------------------------------------------------


def test_detail_pending_status_exact_envelope():
    conn = _cache_schema()   # bare schema, migration 025 NOT stamped -> pending
    try:
        _insert_msg(conn, offset=1, text="x", conversation_key="conv-p")
        d = q.get_codex_conversation(conn, "conv-p", effective_speed="standard")
        assert d == {"status": "normalization_pending",
                     "conversation_key": "conv-p", "items": [], "children": []}
    finally:
        conn.close()


def test_outline_ok_over_modern_full(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        o = q.get_codex_conversation_outline(conn, ck, effective_speed="standard")
        assert o["status"] == "ok"
        assert o["stats"]["items"] == 8
        assert len(o["turns"]) == 8
        labels = [t["label"] for t in o["turns"]]
        assert "Synthetic first meaningful user prompt" in labels
        # #463 S4 §4.3 — the file list is derived read-time now, so each entry
        # also carries its touches and its diff counts. `op` is None here
        # because this fixture's list-shaped change states neither `type` nor
        # `status`, and the derivation reports what the provider said rather
        # than inventing a kind.
        assert o["files"] == [{
            "file_path": "synthetic.txt", "tool": "apply_patch", "count": 1,
            "added": None, "removed": None,
            "touches": [{"item_key": o["files"][0]["touches"][0]["item_key"],
                         "timestamp_utc": "2026-07-14T12:10:00Z", "op": None}],
        }]
        # item keys align with the detail assembly.
        d = q.get_codex_conversation(conn, ck, effective_speed="standard")
        assert [t["item_key"] for t in o["turns"]] == [it["item_key"] for it in d["items"]]
    finally:
        conn.close()


def test_session_b_harness_parser_is_closed_bounded_and_non_executing():
    supported = (
        'const r = await tools.exec_command({cmd: "printf ok", '
        'workdir: "/synthetic", yield_time_ms: 10000}); text(r.output);'
    )
    payload = {"type": "custom_tool_call", "name": "exec",
               "status": "completed", "input": supported}
    assert kern.decode_tool_call_card(payload)["commands"][0]["command"] == "printf ok"

    unsupported = [
        'text("tools.exec_command({cmd: \\\"inside string\\\"})");',
        '// tools.exec_command({cmd: "inside comment"})',
        'const pattern = /tools.exec_command({cmd: "inside regex"})/;',
        'const r = await tools.exec_command({cmd: process.env.SECRET}); text(r.output);',
        supported + ' /* unclosed',
        'const r = await tools.exec_command({cmd: `template`}); text(r.output);',
        'const r = await evil.tools.exec_command({cmd: "nope"}); text(r.output);',
        # The same lookalike with whitespace and a newline around the dot, which
        # JavaScript permits. A guard reading the character immediately before
        # `tools` is defeated by all three; only the previous significant TOKEN
        # decides whether anything binds to `tools` on the left.
        'const r = await evil . tools.exec_command({cmd: "nope"}); text(r.output);',
        'const r = await evil.\n  tools.exec_command({cmd: "nope"}); text(r.output);',
        'const r = await this . tools.exec_command({cmd: "nope"}); text(r.output);',
        ('const r = await tools.exec_command({cmd: "ok", max_output_tokens: '
         + "9" * 5000 + '}); text(r.output);'),
        # #463 S3 adds four more, all of which would defeat a naive tokenizer
        # and let a call inside a literal or a comment reach a card.
        'const s = "he said \\"tools.exec_command(1)\\" and it\'s fine";',
        'const r = /"/; const t = "tools.exec_command(2)";',
        "// it's a comment about tools.exec_command(3)\nconst x = 1;",
        'const t = `a${"tools.exec_command(4)"}b`;',
    ]
    for raw in unsupported:
        bad = dict(payload, input=raw)
        assert kern.decode_tool_call_card(bad) is None, raw

    # TWO assertions are DELIBERATELY INVERTED here (#463 S3, spec sections 3.3
    # and 7). Both inputs are a recognized invocation with an unrecognized
    # statement beside it, and recognizing exactly that is the point of the
    # change: 17,777 uncarded `exec` calls are programs rather than command
    # chains. They no longer refuse; they produce a `program` card that states
    # what it found and says, through `complete: false`, that it is not the whole
    # story. Every other entry in the list above still asserts `None`, and the
    # scanner is what keeps that true — a textual scan would have decoded the
    # string, comment and regex cases as well.
    for raw in ['evil(); ' + supported, supported + ' sendSecret();']:
        inverted = kern.decode_tool_call_card(dict(payload, input=raw))
        assert inverted is not None, raw
        assert inverted["type"] == "program", raw
        assert inverted["complete"] is False, raw
        assert [i["kind"] for i in inverted["invocations"]] == ["command"], raw
        assert inverted["invocations"][0]["command"] == "printf ok", raw

    too_many = "\n".join(
        f'const r{i} = await tools.exec_command({{cmd: "cmd-{i}"}}); '
        f'text(r{i}.output);'
        for i in range(9)
    )
    assert kern.decode_tool_call_card(dict(payload, input=too_many)) is None

    malformed_patch = {
        "type": "custom_tool_call", "name": "apply_patch",
        "status": "completed",
        "input": "*** Begin Patch\n*** Add File: incomplete.txt\n+missing end",
    }
    assert kern.decode_tool_call_card(malformed_patch) is None


def test_session_b_oversized_numeric_literal_falls_back_without_blocking_replay(
    tmp_path, monkeypatch,
):
    program = (
        'const r = await tools.exec_command({cmd: "ok", max_output_tokens: '
        + "9" * 5000
        + '}); text(r.output);'
    )
    records = _codex_turn_records([
        {"call_id": "huge-number", "input": program, "name": "exec",
         "status": "completed", "type": "custom_tool_call"},
        {"call_id": "huge-number", "output": "raw",
         "type": "custom_tool_call_output"},
    ])
    ns, _root, _path = _stage_codex_records(tmp_path, monkeypatch, records)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        assert q.codex_normalization_authoritative(conn) is True
        detail = q.get_codex_conversation(
            conn, _single_ck(conn), effective_speed="standard", limit=0)
        call = next(block for item in detail["items"] for block in item["blocks"]
                    if block.get("call_id") == "huge-number")
        assert "card" not in call["detail"]
        assert "max_output_tokens" in call["detail"]["args"]
    finally:
        conn.close()


def test_session_b_patch_correlation_requires_global_owner_and_same_file_bracket():
    rows = _normalize("session-b-card-wire").rows
    direct_call = next(row for row in rows
                       if row.kind == "tool_call" and row.call_id == "direct-patch")
    direct_event = next(row for row in rows
                        if row.kind == "event" and row.call_id == "direct-patch")
    direct_output = next(row for row in rows
                         if row.kind == "tool_output" and row.call_id == "direct-patch")
    terminal = next(row for row in rows
                    if row.kind == "tool_call" and row.call_id == "exec-ok")
    reused_owner = dataclasses.replace(
        terminal, call_id="direct-patch",
        timestamp_utc="2026-07-21T11:00:11.500000+00:00",
        line_offset=direct_call.line_offset + 1,
    )
    reused_items = kern.canonical_items([
        direct_call, reused_owner, direct_event, direct_output])
    assert any(item["klass"] == "event" for item in reused_items)
    assert not any(item.get("folded_items") for item in reused_items)

    bracket_call = next(row for row in rows
                        if row.kind == "tool_call" and row.call_id == "exec-patch")
    bracket_event = next(row for row in rows
                         if row.kind == "event" and row.call_id == "inner-exec-patch")
    bracket_output = next(row for row in rows
                          if row.kind == "tool_output" and row.call_id == "exec-patch")
    cross_file_output = dataclasses.replace(
        bracket_output, source_path=bracket_output.source_path + ".other")
    cross_file_items = kern.canonical_items([
        bracket_call, bracket_event, cross_file_output])
    assert any(item["klass"] == "event" for item in cross_file_items)
    assert not any(item.get("folded_items") for item in cross_file_items)


def _mcp_protocol_error_payload():
    """The retained provider shape sampled for #494 (transport Ok, MCP error)."""
    return {
        "type": "mcp_tool_call_end", "call_id": "mcp-protocol-error",
        "duration": {"secs": 0, "nanos": 250000000},
        "invocation": {
            "server": "fixture", "tool": "get_issue",
            "arguments": {"number": 999},
        },
        "result": {
            "Ok": {
                "content": [{"type": "text", "text": "synthetic failure"}],
                "isError": True,
            },
        },
    }


def test_mcp_protocol_error_decodes_as_failure():
    """#494 RED: successful transport does not override MCP's own verdict."""
    card = kern.decode_secondary_event_card(_mcp_protocol_error_payload())
    assert card is not None
    assert card["status"] == "error"

    for non_error in (False, "true"):
        payload = _mcp_protocol_error_payload()
        payload["result"]["Ok"]["isError"] = non_error
        assert kern.decode_secondary_event_card(payload)["status"] == "ok"


def test_session_c_completion_correlation_rejects_reused_ids_and_cross_turns():
    rows = _normalize("session-c-secondary-tools").rows
    web_call = next(row for row in rows
                    if row.kind == "tool_call" and row.call_id == "web-ok")
    web_event = next(row for row in rows
                     if row.kind == "event" and row.call_id == "web-ok")
    reused = dataclasses.replace(
        web_call, source_path=web_call.source_path + ".duplicate",
        line_offset=web_call.line_offset + 1,
    )
    ambiguous = kern.canonical_items([web_call, reused, web_event])
    assert any(item["klass"] == "event" for item in ambiguous)
    assert not any(item.get("folded_items") for item in ambiguous)

    other_turn = dataclasses.replace(web_event, turn_id="turn-other")
    cross_turn = kern.canonical_items([web_call, other_turn])
    assert any(item["klass"] == "event" for item in cross_turn)
    assert not any(item.get("folded_items") for item in cross_turn)

    assert q._agent_session_meta({
        "parent_thread_id": "parent", "agent_path": "/root/child",
        "source": {"subagent": {"thread_spawn": {
            "parent_thread_id": "parent", "agent_path": "/root/other",
        }}},
    }) is None
    nonfinite = kern.decode_secondary_tool_call_card({
        "type": "web_search_call", "action": {
            "type": "search", "query": "synthetic", "score": float("nan")},
    })
    assert nonfinite["action"]["score"] is None
    assert nonfinite["truncated"] is True
    assert kern._canonical_json(nonfinite)


def test_session_e_malformed_turn_context_does_not_poison_delta_sticky_state():
    events = _events("session-e-native-families")
    result = kern.normalize_codex_events(
        events, initial=kern.CodexStickyState())
    assert result.terminal.turn_id == "session-e-turn-b"
    assert result.terminal.model is None
    assert all(isinstance(row.turn_id, (str, type(None))) for row in result.rows)


def test_session_a_contract_version_replays_existing_derived_store(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(
        tmp_path, monkeypatch, ["session-a-turn-contract"])
    conn = ns["open_cache_db"]()
    try:
        first = ns["sync_codex_cache"](conn)
        assert first.files_processed == 1
        assert conn.execute(
            "SELECT value FROM cache_meta "
            "WHERE key='codex_conversation_contract_version'"
        ).fetchone() == (kern.CODEX_CONVERSATION_CONTRACT_VERSION,)

        # Simulate an older derived store on unchanged source bytes. The next
        # ordinary sync must replay rather than skip the file as unchanged.
        conn.execute(
            "UPDATE codex_conversation_messages SET kind='user' WHERE kind='meta'"
        )
        conn.execute(
            "UPDATE cache_meta SET value='1' "
            "WHERE key='codex_conversation_contract_version'"
        )
        conn.commit()
        ns["sync_codex_cache"](conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages WHERE kind='meta'"
        ).fetchone() == (9,)
        assert q.codex_normalization_authoritative(conn) is True
    finally:
        conn.close()


# --- collision proofs (§8) --------------------------------------------------


def _stage_claude_seed(tmp_path):
    """Stage the shared-UUID Claude JSONL seed under the redirected projects tree
    (HOME == tmp_path/'data' via redirect_paths)."""
    projects = tmp_path / "data" / ".claude" / "projects" / "-synthetic-root-a-project-red"
    projects.mkdir(parents=True, exist_ok=True)
    seed = CORPUS / "claude-seed" / "11111111-1111-4111-8111-111111111111.jsonl"
    shutil.copyfile(seed, projects / seed.name)


def test_collision_shared_uuid_claude_codex_content_isolated(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    _stage_claude_seed(tmp_path)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ns["sync_cache"](conn)   # ingest the Claude seed via the Claude path
        codex_ck = _single_ck(conn)
        d = q.get_codex_conversation(conn, codex_ck, effective_speed="standard")
        codex_text = " ".join(
            b.get("text", "") or "" for it in d["items"] for b in it["blocks"])
        assert "Synthetic" in codex_text
        assert "Claude seed" not in codex_text   # zero Claude rows in the Codex detail
        # And the Claude side (same session UUID) carries only Claude prose.
        claude_text = " ".join(
            (row[0] or "") + " " + (row[1] or "")
            for row in conn.execute(
                "SELECT text, blocks_json FROM conversation_messages WHERE session_id = ?",
                ("11111111-1111-4111-8111-111111111111",)))
        assert "Claude seed" in claude_text
        assert "Synthetic" not in claude_text
    finally:
        conn.close()


def test_collision_two_roots_shared_uuid_distinct_conversations(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    ns = _split_namespace(ns, monkeypatch)
    prov_a = tmp_path / "provA"
    prov_b = tmp_path / "provB"
    for prov, scenario in ((prov_a, "root-a-collision"), (prov_b, "root-b-collision")):
        rollout = prov / "sessions" / "2026" / "07" / "15" / f"rollout-{scenario}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(CORPUS / "rollouts" / f"{scenario}.jsonl", rollout)
    monkeypatch.setenv("CODEX_HOME", f"{prov_a},{prov_b}")
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        keys = [r[0] for r in conn.execute(
            "SELECT DISTINCT conversation_key FROM codex_conversation_messages")]
        # Shared inner UUID under two roots -> two DISTINCT conversations.
        assert len(keys) == 2
        texts = {}
        for k in keys:
            d = q.get_codex_conversation(conn, k, effective_speed="standard")
            texts[k] = " ".join(
                b.get("text", "") or "" for it in d["items"] for b in it["blocks"])
        red = [t for t in texts.values() if "Root A red" in t]
        blue = [t for t in texts.values() if "Root B blue" in t]
        assert len(red) == 1 and len(blue) == 1
        # per-root isolation: neither conversation carries the other root's prose.
        assert not any("Root B blue" in t for t in red)
        assert not any("Root A red" in t for t in blue)
    finally:
        conn.close()


# ── Task 6: browse kernel (§6.1) ─────────────────────────────────────────────


_BROWSE_MIX = ["modern-full", "mirror-pairing", "nested-parent", "nested-child",
               "unturned-event-prose"]


def test_browse_display_chain_short_id_fallback():
    # stored title → project_label → short native-thread-id prefix.
    assert q._display_chain(
        {"title": "T", "project_label": "P", "native_thread_id": "abc12345-x"}) == "T"
    assert q._display_chain(
        {"title": None, "project_label": "P", "native_thread_id": "abc12345-x"}) == "P"
    assert q._display_chain(
        {"title": None, "project_label": None,
         "native_thread_id": "11111111-1111-4111"}) == "11111111"


def test_browse_rows_titles_counts_forks(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, _BROWSE_MIX)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        env = q.list_codex_conversations(conn, effective_speed="standard")
        assert env["status"] == "ok"
        assert len(env["rows"]) == 5
        by_native = {}
        for row in env["rows"]:
            native = conn.execute(
                "SELECT native_thread_id FROM codex_conversation_threads "
                "WHERE conversation_key = ?", (row["conversation_key"],)).fetchone()[0]
            by_native[native] = row
        # count == rendered logical item count (incl. the mirror scenario).
        assert by_native["22222222-2222-4222-8222-222222222222"]["count"] == 4  # mirror-pairing
        # title fallback chain: NULL title falls to the project_label.
        unturned = by_native["33333333-3333-4333-8333-333333333333"]
        assert unturned["title"] == "project-red"
        # a derived first-prompt title survives.
        modern = by_native["11111111-1111-4111-8111-111111111111"]
        assert modern["title"] == "Synthetic first meaningful user prompt"
        # fork badge from parent_thread_id (child forks, root does not).
        assert by_native["parent-thread-fixture"]["is_fork"] is False
        child = next(r for r in env["rows"]
                     if conn.execute(
                         "SELECT parent_thread_id FROM codex_conversation_threads "
                         "WHERE conversation_key = ?",
                         (r["conversation_key"],)).fetchone()[0] == "parent-thread-fixture"
                     and conn.execute(
                         "SELECT native_thread_id FROM codex_conversation_threads "
                         "WHERE conversation_key = ?",
                         (r["conversation_key"],)).fetchone()[0]
                     == "11111111-1111-4111-8111-111111111111")
        assert child["is_fork"] is True
        # rows ordered by last activity (descending, conversation_key tiebreak).
        keys_order = [(r["last_activity_utc"] or "", r["conversation_key"])
                      for r in env["rows"]]
        assert keys_order == sorted(keys_order, reverse=True)
    finally:
        conn.close()


def test_browse_rollup_fast_path_equals_live_recompute(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, _BROWSE_MIX)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        fast = q.list_codex_conversations(conn, effective_speed="standard")
        fast_page_1 = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2)
        fast_page_2 = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2,
            cursor=fast_page_1["page"]["cursor"])
        fast_invalid_cursor = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2, cursor="not-present")
        selected_key = fast["rows"][-1]["conversation_key"]
        fast_selected = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2, selected=selected_key)
        # Force the live-recompute branch by deleting the stored rollups.
        conn.execute("DELETE FROM codex_conversation_rollups")
        live = q.list_codex_conversations(conn, effective_speed="standard")
        live_page_1 = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2)
        live_page_2 = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2,
            cursor=live_page_1["page"]["cursor"])
        live_invalid_cursor = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2, cursor="not-present")
        live_selected = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2, selected=selected_key)
        assert fast == live
        assert fast_page_1 == live_page_1
        assert fast_page_2 == live_page_2
        assert fast_invalid_cursor == live_invalid_cursor == live_page_1
        assert fast_selected == live_selected
        assert fast_selected["selected"]["conversation_key"] == selected_key
    finally:
        conn.close()


def test_browse_rollup_fast_path_is_constant_query_count(tmp_path, monkeypatch):
    """The authoritative rollup path must page before per-conversation work.

    #438's retained-store reproduction executed four SELECTs per conversation
    before returning a 50-row page.  Count the SQL boundary directly so a
    future refactor cannot hide the same N+1 behind a faster fixture.
    """
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, _BROWSE_MIX)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        statements = []
        conn.set_trace_callback(statements.append)
        env = q.list_codex_conversations(
            conn, effective_speed="standard", limit=2)
        conn.set_trace_callback(None)

        assert env["page"]["total"] == 5
        assert len(env["rows"]) == 2
        selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        # #850 raised this bound from 8 to 11: the request materializes its set
        # of undecodable conversation keys once, which costs one scan of the raw
        # threads table plus the two `sqlite_master` probes that resolve which
        # schema holds it. All three are per REQUEST, so the N+1 this bound
        # guards against — four SELECTs per conversation over five
        # conversations — still fails it.
        # #1201 additionally certifies the cache migration once per page.
        assert sum("060_codex_service_tier" in sql for sql in selects) == 1
        assert len(selects) <= 11 + 1, selects
    finally:
        conn.set_trace_callback(None)
        conn.close()


# ── #862 I8o: exact reuse of browse page costs ───────────────────────────────


_PAGE_COST_MIX = [*_BROWSE_MIX, "session-a-turn-contract"]


def _browse_bytes(env) -> str:
    return json.dumps(env, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def _cold_browse(conn, **kwargs):
    """The browse a process with no retained page costs answers."""
    getattr(q, "_page_cost_reuse_clear", lambda: None)()
    return q.list_codex_conversations(conn, **kwargs)


def _conversation_of(conn, scenario: str) -> str:
    return conn.execute(
        "SELECT conversation_key FROM codex_conversation_threads "
        "WHERE source_path LIKE ?", (f"%rollout-{scenario}.jsonl",),
    ).fetchone()[0]


def _row_costs(env) -> dict:
    return {row["conversation_key"]: row["cost_usd"] for row in env["rows"]}


def _append_token_count(rollout: pathlib.Path) -> None:
    """One more priced turn: a rising cumulative total, as Codex writes it."""
    with rollout.open("a") as handle:
        handle.write(json.dumps({
            "payload": {"info": {
                "last_token_usage": {"cached_input_tokens": 120,
                                     "input_tokens": 480, "output_tokens": 160,
                                     "reasoning_output_tokens": 40,
                                     "total_tokens": 640},
                "model_context_window": 272000, "rate_limits": {},
                "total_token_usage": {"total_tokens": 1120}},
                "type": "token_count"},
            "timestamp": "2026-07-21T10:00:45Z", "type": "event_msg"}) + "\n")


def _entry_ids(conn, key: str) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT id FROM codex_session_entries WHERE conversation_key=? "
        "ORDER BY id", (key,))]


def _cache_path(conn) -> str:
    schemas = {row[1]: row[2] for row in conn.execute("PRAGMA database_list")}
    return schemas.get("cache_db") or schemas["main"]


def _write_cache(conn, sql: str, params=()) -> None:
    """Commit one accounting write the way a writer does: on its own cache.db
    connection (the reader attaches cache.db read-only), triggers armed."""
    writer = sqlite3.connect(_cache_path(conn))
    try:
        writer.execute(sql, params)
        writer.commit()
    finally:
        writer.close()


@pytest.mark.parametrize("mutation", ["append", "delete", "account_scope", "pricing"])
def test_browse_page_cost_reuse_equals_a_cold_read(
        tmp_path, monkeypatch, mutation):
    """#862 I8o: every input of a retained page cost forces a recompute.

    For each key input of the reuse (an append, a deletion, an in-place
    accounting revision, a row moved between conversations, a title change,
    the account scope, a replaced store, the pricing tables, the speed
    selector and a write committed by another process), a browse after the
    change must be byte-identical to the browse of a process that retained
    nothing, and the change must be visible (accuracy: a stale cost).
    """
    ns, _root, rollouts = _stage_codex_provider(
        tmp_path, monkeypatch, _PAGE_COST_MIX)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        key = _conversation_of(conn, "session-a-turn-contract")
        other = _conversation_of(conn, "modern-full")
        warm = _cold_browse(conn, effective_speed="standard")
        speed = "standard"
        reader = conn
        if mutation == "append":
            _append_token_count(rollouts["session-a-turn-contract"])
            ns["sync_codex_cache"](conn)
        elif mutation == "delete":
            _write_cache(conn, "DELETE FROM codex_session_entries WHERE id=?",
                         (_entry_ids(conn, key)[-1],))
        elif mutation == "update":
            _write_cache(conn, "UPDATE codex_session_entries "
                         "SET output_tokens=output_tokens+100000 WHERE id=?",
                         (_entry_ids(conn, key)[0],))
        elif mutation == "move":
            _write_cache(conn, "UPDATE codex_session_entries "
                         "SET conversation_key=? WHERE id=?",
                         (other, _entry_ids(conn, key)[0]))
        elif mutation == "title":
            conn.execute("UPDATE codex_conversation_rollups SET title=? "
                         "WHERE conversation_key=?", ("Renamed rail row", key))
            conn.commit()
        elif mutation == "account_scope":
            conn.execute("UPDATE codex_conversation_messages "
                         "SET account_key='acct-i8o' WHERE conversation_key=?",
                         (key,))
            conn.execute("UPDATE codex_conversation_events "
                         "SET account_key='acct-i8o' WHERE conversation_key=?",
                         (key,))
            conn.commit()
            _write_cache(conn, "UPDATE codex_session_entries "
                         "SET account_key='acct-i8o' WHERE id=?",
                         (_entry_ids(conn, key)[0],))
            # The unscoped rail retains every cost at the new head first.
            warm = q.list_codex_conversations(conn, effective_speed=speed)
            import _cctally_cache as cache_mod
            reader = ns["open_cache_db"]()
            cache_mod.scope_conversations_db_to_account(reader, "acct-i8o")
        elif mutation == "store_replacement":
            # Same path, same schema cookie, same incarnation id and the same
            # accounting sequence: only the file (its inode) is new.
            path = _cache_path(conn)
            conn.close()
            side = path + ".i8o-replacement"
            src = sqlite3.connect(path)
            try:
                src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                dst = sqlite3.connect(side)
                src.backup(dst)
            finally:
                src.close()
            try:
                seq = dst.execute(
                    "SELECT value FROM cache_meta "
                    "WHERE key='codex_accounting_mutation_seq'").fetchone()[0]
                dst.execute(
                    "UPDATE codex_session_entries "
                    "SET output_tokens=output_tokens+100000 WHERE id=("
                    "SELECT MIN(id) FROM codex_session_entries "
                    "WHERE conversation_key=?)", (key,))
                dst.execute(
                    "UPDATE cache_meta SET value=? "
                    "WHERE key='codex_accounting_mutation_seq'", (seq,))
                dst.commit()
            finally:
                dst.close()
            os.replace(side, path)
            conn = reader = ns["open_cache_db"]()
        elif mutation == "pricing":
            # Patch the snapshot the kernel itself reads: another test may
            # have loaded a second copy of the pricing module.
            kernel_globals = q._calculate_codex_entry_cost.__globals__
            live = kernel_globals["current_pricing_snapshot"]()
            doubled = {
                model: {name: (value * 2 if isinstance(value, float) else value)
                        for name, value in card.items()}
                for model, card in live.codex_pricing.items()}
            monkeypatch.setitem(kernel_globals, "_LIVE_PRICING_SNAPSHOT",
                                type(live)(
                                    snapshot_date=live.snapshot_date,
                                    claude_pricing=live.claude_pricing,
                                    codex_pricing=doubled,
                                    aliases=live.aliases,
                                    tier_thresholds=live.tier_thresholds,
                                    fallback_model=live.fallback_model,
                                    cache_write_1h_multiplier=(
                                        live.cache_write_1h_multiplier),
                                    fast_multipliers=live.fast_multipliers))
        elif mutation == "speed":
            speed = "fast"
        elif mutation == "second_process":
            import subprocess
            subprocess.run(
                [sys.executable, "-c",
                 "import sqlite3, sys\n"
                 "c = sqlite3.connect(sys.argv[1])\n"
                 "c.execute('UPDATE codex_session_entries SET output_tokens="
                 "output_tokens+100000 WHERE id=?', (int(sys.argv[2]),))\n"
                 "c.commit()\n",
                 _cache_path(conn), str(_entry_ids(conn, key)[0])],
                check=True, timeout=60)
        try:
            reused = q.list_codex_conversations(reader, effective_speed=speed)
            cold = _cold_browse(reader, effective_speed=speed)
        finally:
            if reader is not conn:
                reader.close()
        assert _browse_bytes(reused) == _browse_bytes(cold)
        if mutation == "title":
            assert ([r["title"] for r in reused["rows"]
                     if r["conversation_key"] == key] == ["Renamed rail row"])
        else:
            assert _row_costs(reused).get(key) != _row_costs(warm)[key]
        if mutation == "move":
            assert _row_costs(reused)[other] != _row_costs(warm)[other]
    finally:
        conn.close()


def test_browse_page_enrichment_does_not_grow_with_retained_history(
        tmp_path, monkeypatch):
    """#862 I8g: retained history must not multiply a browse request's work.

    At full size (2,780 Codex conversations) one ``/api/conversations?
    source=codex`` request cost 808 ms of CPU, 764 ms of it in the page
    statement: its ORDER BY sat on the enriched statement, so the three
    correlated probes of the compound thread views ran for EVERY retained
    conversation before 51 rows were kept. The browser repeats the request on
    every change signal, which made it the largest request-path CPU term of
    the sustained regime. Statement count cannot see this (it was constant);
    SQLite VM steps can. Unrelated older history may add the cost of a plain
    scan of its rollup rows (the facets and the total read every row by
    contract), measured here as a yardstick, not a multiple of it.
    """
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, _BROWSE_MIX)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)

        def steps(fn):
            count = [0]

            def tick():
                count[0] += 1
                return 0
            conn.set_progress_handler(tick, 1)
            try:
                result = fn()
            finally:
                conn.set_progress_handler(None, 0)
            return count[0], result

        def browse():
            return q.list_codex_conversations(
                conn, effective_speed="standard", limit=2)

        def yardstick():
            return conn.execute(
                "SELECT conversation_key, project_key, project_label, "
                "models_json FROM codex_conversation_rollups").fetchall()

        base_steps, base = steps(browse)
        base_yard, _ = steps(yardstick)
        root_key, parent = conn.execute(
            "SELECT source_root_key, parent_thread_id "
            "FROM codex_conversation_rollups "
            "WHERE parent_thread_id IS NOT NULL LIMIT 1").fetchone()
        added = 200
        conn.executemany(
            "INSERT INTO codex_conversation_rollups (conversation_key, "
            "source_root_key, parent_thread_id, item_count, started_utc, "
            "last_activity_utc, project_key, project_label, models_json, title) "
            "VALUES (?,?,?,1,'2020-01-01T00:00:00Z','2020-01-01T00:00:00Z',"
            "NULL,NULL,'[]',NULL)",
            [(f"v1.retained-history-{i:04d}", root_key, parent)
             for i in range(added)])
        grown_steps, grown = steps(browse)
        grown_yard, _ = steps(yardstick)

        assert grown["rows"] == base["rows"]
        assert grown["page"]["total"] == base["page"]["total"] + added
        per_row = (grown_steps - base_steps) / added
        yard_per_row = (grown_yard - base_yard) / added
        assert per_row <= 4 * yard_per_row, (per_row, yard_per_row)
    finally:
        conn.set_progress_handler(None, 0)
        conn.close()


def test_codex_facets_do_not_build_or_price_a_browse_page(tmp_path, monkeypatch):
    """The facets endpoint owns facet aggregation, not a discarded browse page."""
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, _BROWSE_MIX)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        statements = []
        conn.set_trace_callback(statements.append)
        env = q.list_codex_conversation_facets(conn)
        conn.set_trace_callback(None)

        assert env["status"] == "ok"
        assert env["facets"]["projects"]
        assert env["facets"]["models"]
        assert not any("codex_session_entries" in sql for sql in statements)
    finally:
        conn.set_trace_callback(None)
        conn.close()


# --- #717: the Codex facets rail says when it is degraded ------------------


def test_browse_pending_status_exact_envelope():
    conn = _cache_schema()   # migration 025 NOT stamped -> pending
    try:
        _insert_msg(conn, offset=1, text="x", conversation_key="conv-p")
        env = q.list_codex_conversations(conn, effective_speed="standard")
        assert env == {"status": "normalization_pending", "rows": [],
                       "facets": {"projects": [], "models": []},
                       "page": {"total": 0}}
    finally:
        conn.close()


# ── Task 7: search kernel (§6.2) ─────────────────────────────────────────────


def _hit_ids(env) -> set:
    return {(h["conversation_key"], h["item_key"]) for h in env["hits"]}


def _search_like(conn, query, kind):
    """Force the LIKE path by setting the Codex FTS marker for one call."""
    conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) "
                 "VALUES('codex_fts_unavailable', '1')")
    try:
        return q.search_codex_conversations(
            conn, query, kind=kind, effective_speed="standard")
    finally:
        conn.execute("DELETE FROM cache_meta WHERE key='codex_fts_unavailable'")


def test_search_kinds_tuple_is_pinned():
    assert q.CODEX_SEARCH_KINDS == (
        "all", "prompts", "assistant", "tools", "thinking", "title", "files")


def test_search_truncated_content_array_uses_complete_text_parts_only():
    raw = ('[{"text":"readable header","type":"input_text"},'
           '{"text":"unterminated provider payload')
    assert q._search_display_text(raw) == "readable header\n…"


@pytest.mark.parametrize("kind,query", [("all", "Synthetic"), ("title", "meaningful")])
def test_search_fts_like_equivalence_single_term(tmp_path, monkeypatch, kind, query):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        fts = q.search_codex_conversations(
            conn, query, kind=kind, effective_speed="standard")
        assert fts["status"] == "ok" and fts["query"] == query
        assert fts["depth"] == "full"
        assert fts["mode"] == ("fts" if kind not in ("title", "files") else fts["mode"])
        like = _search_like(conn, query, kind)
        assert like["mode"] == "like"
        # single-term queries: FTS and LIKE resolve the SAME collapsed items.
        assert _hit_ids(fts) == _hit_ids(like)
        assert fts["total"] == like["total"] > 0
    finally:
        conn.close()


def test_search_collapses_turned_mirror_pair(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["mirror-pairing"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        for search in (
            lambda: q.search_codex_conversations(
                conn, "Mirror assistant reply", kind="assistant", effective_speed="standard"),
            lambda: _search_like(conn, "Mirror assistant reply", "assistant"),
        ):
            env = search()
            # The response_item member and its suppressed event_msg mirror collapse
            # to ONE item_key -> one hit, never two.
            assert env["total"] == 1
        # distinct repeated prompts are NOT over-collapsed (different offsets).
        repeats = q.search_codex_conversations(
            conn, "Repeat prompt", kind="prompts", effective_speed="standard")
        assert repeats["total"] == 2
        assert _hit_ids(repeats) == _hit_ids(_search_like(conn, "Repeat prompt", "prompts"))
    finally:
        conn.close()


def test_search_pending_status_exact_envelope():
    conn = _cache_schema()   # migration 025 NOT stamped -> pending; FTS available
    try:
        _insert_msg(conn, offset=1, text="anything", conversation_key="conv-p")
        env = q.search_codex_conversations(conn, "anything", effective_speed="standard")
        assert env == {"status": "normalization_pending", "query": "anything",
                       "hits": [], "total": 0, "mode": "fts", "depth": "full"}
    finally:
        conn.close()


# ── Task 8: provider-neutral dispatch + Claude adapter (§5.1 / §5.6) ──────────


def _claude_cache() -> sqlite3.Connection:
    """A bare in-memory cache with the schema applied, forced onto the browse
    LIVE branch (backfill pending) so directly-seeded conversation_messages are
    the browse/detail source of truth without a rollup population step."""
    conn = _cache_schema()
    conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) "
                 "VALUES('conversation_sessions_backfill_pending', '1')")
    lcq._assemble_memo_clear()
    return conn


_CM_COLS = (
    "session_id, uuid, parent_uuid, source_path, byte_offset, timestamp_utc, "
    "entry_type, text, blocks_json, model, msg_id, req_id, cwd, git_branch, "
    "is_sidechain, source_tool_use_id, stop_reason, attribution_skill, "
    "attribution_plugin, search_tool, search_thinking"
)


def _cm(conn, *, session_id, uuid, offset, ts, entry_type, text="", blocks="[]",
        model=None, msg_id=None, req_id=None, cwd="/synthetic/claude/proj",
        parent_uuid=None, source_path="a.jsonl"):
    conn.execute(
        f"INSERT INTO conversation_messages ({_CM_COLS}) "
        f"VALUES ({','.join('?' for _ in _CM_COLS.split(','))})",
        (session_id, uuid, parent_uuid, source_path, offset, ts, entry_type, text,
         blocks, model, msg_id, req_id, cwd, "main", 0, None, None, None, None, "", ""),
    )


def _se(conn, *, source_path="a.jsonl", offset, ts, model, msg_id, req_id,
        inp=0, out=0, cc=0, cr=0):
    conn.execute(
        "INSERT INTO session_entries (source_path, line_offset, timestamp_utc, "
        "model, msg_id, req_id, input_tokens, output_tokens, cache_create_tokens, "
        "cache_read_tokens, cost_usd_raw) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (source_path, offset, ts, model, msg_id, req_id, inp, out, cc, cr, None),
    )


_SID_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _seed_claude_turn_pair(conn, sid=_SID_A, cwd="/synthetic/claude/proj"):
    """One human prompt + one assistant turn (with a session_entries token row)."""
    _cm(conn, session_id=sid, uuid="h1", offset=0, ts="2026-06-01T00:00:00Z",
        entry_type="human", text="First Claude prompt", cwd=cwd)
    _cm(conn, session_id=sid, uuid="a1", offset=1, ts="2026-06-01T00:00:05Z",
        entry_type="assistant", text="Claude assistant reply",
        blocks='[{"kind":"text","text":"Claude assistant reply"}]',
        model="claude-opus-4-8", msg_id="m1", req_id="r1", cwd=cwd)
    _se(conn, offset=1, ts="2026-06-01T00:00:05Z", model="claude-opus-4-8",
        msg_id="m1", req_id="r1", inp=100, out=50, cc=10, cr=20)


# --- resolve_conversation_ref routing (§5.1) --------------------------------


def test_resolve_conversation_ref_routing_and_collision():
    sid = "11111111-1111-4111-8111-111111111111"
    # bare Claude session id -> claude, with a minted IdentityV1 key.
    r = disp.resolve_conversation_ref(sid)
    assert r.source == "claude" and r.native_key == sid
    assert r.conversation_key.startswith("v1.")
    # the minted claude key resolves back to the same native id + source.
    assert disp.resolve_conversation_ref(r.conversation_key) == \
        disp.ConversationRef("claude", r.conversation_key, sid)

    # a valid Codex conversation key -> codex (native key echoed).
    codex_key = identity.canonical_identity_from_root_key(
        "codex", "conversation", identity.source_root_key(ROOT_A), sid, "root-x")
    rc = disp.resolve_conversation_ref(codex_key)
    assert rc == disp.ConversationRef("codex", codex_key, sid)

    # COLLISION: the codex key's nativeKey UUID is ALSO a bare Claude session id.
    # It resolves codex-ONLY (never a cross-provider fallback), and the bare id
    # independently resolves claude.
    assert disp.resolve_conversation_ref(codex_key).source == "codex"
    assert disp.resolve_conversation_ref(sid).source == "claude"

    # garbage / empty / malformed b64 -> None.
    assert disp.resolve_conversation_ref("not-a-key") is None
    assert disp.resolve_conversation_ref("") is None
    assert disp.resolve_conversation_ref("v1.@@@not-base64") is None
    # cross-kind (resourceKind != "conversation") -> None.
    quota_key = identity.canonical_identity_from_root_key(
        "codex", "quota", identity.source_root_key(ROOT_A), sid, None)
    assert disp.resolve_conversation_ref(quota_key) is None
    # a claude opaque key resolves to its bare-session path (native id).
    claude_key = identity.canonical_identity_from_root_key(
        "claude", "conversation", None, sid, None)
    assert disp.resolve_conversation_ref(claude_key) == \
        disp.ConversationRef("claude", claude_key, sid)


# --- neutral detail: both providers, semantic values (§5.6) -----------------


def test_neutral_detail_codex_matches_kernel_and_token_union(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        direct = q.get_codex_conversation(conn, ck, effective_speed="standard")
        via = disp.neutral_detail(conn, ck, effective_speed="standard")
        assert via == direct                      # dispatch is a pure passthrough
        assert set(via["tokens"]) == {
            "source", "input", "output", "cached_input", "reasoning_output"}
        assert via["tokens"]["source"] == "codex"
        assert "unattributed_cost_usd" in via     # Codex carries the bucket
    finally:
        conn.close()


def test_neutral_detail_claude_semantic_envelope():
    conn = _claude_cache()
    try:
        _seed_claude_turn_pair(conn)
        d = disp.neutral_detail(conn, _SID_A, effective_speed="standard")
        assert d["status"] == "ok"
        assert d["title"] == "First Claude prompt"
        assert [it["kind"] for it in d["items"]] == ["human", "assistant"]
        # Claude token union members — never Codex vocabulary; unattributed absent.
        assert d["tokens"] == {"source": "claude", "input": 100, "output": 50,
                               "cache_create": 10, "cache_read": 20}
        assert "unattributed_cost_usd" not in d
        assert d["children"] == [] and d["parent"] is None
        asst = d["items"][1]
        assert asst["tokens"] == {"source": "claude", "input": 100, "output": 50,
                                  "cache_create": 10, "cache_read": 20}
        assert asst["cost_usd"] is not None and d["total_cost_usd"] > 0
        # page over item_key: total counts every rendered item, not physical rows.
        assert d["page"]["total"] == 2 and d["page"]["returned"] == 2
        assert d["page"]["has_after"] is False and d["page"]["after"] is None
        # #1037 twin: a Claude conversation opened from All-providers went
        # through this envelope and showed `— · —` in the reader header,
        # because the project label and branch the native detail carries were
        # dropped here.
        native = lcq.get_conversation(conn, _SID_A)
        assert d["project_label"] == native["project_label"] == "proj"
        assert d["git_branch"] == native["git_branch"] == "main"
        assert "git_branch_status" not in d
    finally:
        conn.close()


def test_neutral_detail_unknown_and_garbage_ref_not_found():
    conn = _claude_cache()
    try:
        # a well-formed but unknown bare session id -> not_found (identity echoed).
        unknown = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        d = disp.neutral_detail(conn, unknown, effective_speed="standard")
        assert d["status"] == "not_found"
        assert d["conversation_key"] == \
            disp.resolve_conversation_ref(unknown).conversation_key
        # a garbage ref -> not_found echoing the raw ref.
        g = disp.neutral_detail(conn, "garbage", effective_speed="standard")
        assert g == {"status": "not_found", "conversation_key": "garbage"}
    finally:
        conn.close()


# --- Claude cursor translation (§5.6) ---------------------------------------


def _seed_ordered_humans(conn, sid, n, start_offset=0):
    for i in range(n):
        _cm(conn, session_id=sid, uuid=f"u{i:02d}", offset=start_offset + i,
            ts=f"2026-06-01T00:{i:02d}:00Z", entry_type="human",
            text=f"message number {i}")


def test_claude_cursor_forward_backward_roundtrip():
    conn = _claude_cache()
    try:
        sid = _SID_A
        _seed_ordered_humans(conn, sid, 6)
        full = disp.neutral_detail(conn, sid, limit=100)
        all_keys = [it["item_key"] for it in full["items"]]
        assert len(all_keys) == 6
        # Page forward in windows of 2 using the neutral `after` cursor.
        walked, cursor = [], None
        while True:
            page = disp.neutral_detail(conn, sid, after=cursor, limit=2)
            walked.extend(it["item_key"] for it in page["items"])
            if not page["page"]["has_after"]:
                break
            cursor = page["page"]["after"]
        assert walked == all_keys
        # Page backward from the tail using the neutral `before` cursor.
        tail = disp.neutral_detail(conn, sid, tail=1, limit=2)
        back = list(tail["items"])
        cursor = tail["page"]["before"]
        while cursor is not None:
            page = disp.neutral_detail(conn, sid, before=cursor, limit=2)
            back = list(page["items"]) + back
            cursor = page["page"]["before"] if page["page"]["has_before"] else None
        assert [it["item_key"] for it in back] == all_keys
    finally:
        conn.close()


def test_claude_cursor_duplicate_uuid_ts_vs_rowid_order():
    conn = _claude_cache()
    try:
        sid = _SID_A
        _cm(conn, session_id=sid, uuid="u00", offset=0, ts="2026-06-01T00:00:00Z",
            entry_type="human", text="first")
        _cm(conn, session_id=sid, uuid="u01", offset=1, ts="2026-06-01T00:01:00Z",
            entry_type="human", text="second")
        # Duplicate uuid: the LATER-ts copy is inserted FIRST (smaller rowid); the
        # EARLIER-ts copy is inserted SECOND (larger rowid). Assembly's canonical
        # selection is earliest (ts, id), so the larger-rowid copy is canonical —
        # timestamp order differs from rowid order.
        _cm(conn, session_id=sid, uuid="udup", offset=2, ts="2026-06-01T00:04:00Z",
            entry_type="human", text="dup later ts")
        _cm(conn, session_id=sid, uuid="udup", offset=3, ts="2026-06-01T00:02:00Z",
            entry_type="human", text="dup earlier ts CANONICAL")
        _cm(conn, session_id=sid, uuid="u03", offset=4, ts="2026-06-01T00:03:00Z",
            entry_type="human", text="third")
        d = disp.neutral_detail(conn, sid, limit=100)
        # Deduped: udup appears exactly once, at its canonical (earliest-ts) slot.
        uuids_via_key = [it["item_key"] for it in d["items"]]
        assert len(uuids_via_key) == 4                 # u00, u01, udup, u03
        dup_key = disp._claude_item_key(sid, "udup")
        assert uuids_via_key.count(dup_key) == 1
        # A forward cursor after u01 lands on the canonical udup item (resolved via
        # the rendered-anchor rule, NOT an arbitrary rowid duplicate).
        after_u01 = disp._claude_item_key(sid, "u01")
        page = disp.neutral_detail(conn, sid, after=after_u01, limit=1)
        assert page["items"][0]["item_key"] == dup_key
    finally:
        conn.close()


def test_claude_cursor_folded_out_uuid_is_not_found():
    conn = _claude_cache()
    try:
        sid = _SID_A
        _cm(conn, session_id=sid, uuid="h1", offset=0, ts="2026-06-01T00:00:00Z",
            entry_type="human", text="prompt")
        # Assistant turn split across two fragments (same msg_id/req_id): the
        # prose fragment (a2) becomes the rendered anchor; a1 is a member uuid
        # folded OUT of the emitted item.
        _cm(conn, session_id=sid, uuid="a1", offset=1, ts="2026-06-01T00:00:05Z",
            entry_type="assistant", text="",
            blocks='[{"kind":"tool_use","name":"Bash","id":"tu1"}]',
            model="claude-opus-4-8", msg_id="m1", req_id="r1")
        _cm(conn, session_id=sid, uuid="a2", offset=2, ts="2026-06-01T00:00:06Z",
            entry_type="assistant", text="the reply",
            blocks='[{"kind":"text","text":"the reply"}]',
            model="claude-opus-4-8", msg_id="m1", req_id="r1")
        d = disp.neutral_detail(conn, sid, limit=100)
        anchors = {it["item_key"] for it in d["items"]}
        assert disp._claude_item_key(sid, "a2") in anchors    # rendered anchor
        assert disp._claude_item_key(sid, "a1") not in anchors  # folded out
        # A cursor on the folded-out member uuid -> not_found (never a restart).
        folded = disp.neutral_detail(
            conn, sid, after=disp._claude_item_key(sid, "a1"), limit=2)
        assert folded["status"] == "not_found"
        # The rendered-anchor cursor resolves fine.
        ok = disp.neutral_detail(
            conn, sid, after=disp._claude_item_key(sid, "a2"), limit=2)
        assert ok["status"] == "ok"
    finally:
        conn.close()


def test_claude_cursor_survives_cache_rebuild_rowid_renumber():
    # Two caches carry the SAME logical session but insert rows in DIFFERENT order
    # (so rowids renumber, as a cache-sync --rebuild does). uuid-based item keys
    # are identical across both, and a cursor derived on one pages on the other.
    conn1 = _claude_cache()
    conn2 = _claude_cache()
    try:
        sid = _SID_A
        rows = [(f"u{i:02d}", i, f"2026-06-01T00:{i:02d}:00Z", f"msg {i}")
                for i in range(5)]
        for uuid, off, ts, text in rows:
            _cm(conn1, session_id=sid, uuid=uuid, offset=off, ts=ts,
                entry_type="human", text=text)
        # conn2 inserts in reversed order -> different rowids, same (ts, uuid).
        for uuid, off, ts, text in reversed(rows):
            _cm(conn2, session_id=sid, uuid=uuid, offset=off, ts=ts,
                entry_type="human", text=text)
        d1 = disp.neutral_detail(conn1, sid, limit=100)
        d2 = disp.neutral_detail(conn2, sid, limit=100)
        keys1 = [it["item_key"] for it in d1["items"]]
        keys2 = [it["item_key"] for it in d2["items"]]
        assert keys1 == keys2                      # rowid-independent, uuid-based
        # a cursor computed on conn1 pages correctly on conn2.
        after = keys1[1]
        page = disp.neutral_detail(conn2, sid, after=after, limit=1)
        assert page["items"][0]["item_key"] == keys1[2]
    finally:
        conn1.close()
        conn2.close()


# --- neutral browse: Claude same-basename project distinctness (§5.6) --------


def test_neutral_browse_claude_same_basename_distinct_project_key():
    conn = _claude_cache()
    try:
        # Two Claude projects sharing the basename "shared-name" under different
        # parent paths -> same display label, DISTINCT project_key.
        _cm(conn, session_id="aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa", uuid="h1",
            offset=0, ts="2026-06-01T00:00:00Z", entry_type="human",
            text="prompt A", cwd="/synthetic/claude-a/shared-name", source_path="a.jsonl")
        _cm(conn, session_id="bbbb2222-bbbb-4bbb-8bbb-bbbbbbbbbbbb", uuid="h1",
            offset=0, ts="2026-06-01T00:10:00Z", entry_type="human",
            text="prompt B", cwd="/synthetic/claude-b/shared-name", source_path="b.jsonl")
        env = disp.neutral_browse(conn, source="claude")
        assert env["status"] == "ok"
        assert len(env["rows"]) == 2
        projects = env["facets"]["projects"]
        assert len(projects) == 2                   # two distinct project_key facets
        assert all(p["project_label"] == "shared-name" for p in projects)
        assert projects[0]["project_key"] != projects[1]["project_key"]
        # count is Claude's physical message count (provider-defined semantics).
        assert all(r["count"] == 1 for r in env["rows"])
        assert all(r["parent"] is None and r["is_fork"] is False for r in env["rows"])
        # filtering by one project_key returns ONLY that project's session.
        pk = projects[0]["project_key"]
        filtered = disp.neutral_browse(conn, source="claude", project_key=pk)
        assert [r["project_key"] for r in filtered["rows"]] == [pk]
        selected = disp.neutral_browse(
            conn, source="claude", limit=1,
            selected="aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        assert selected["selected"]["title"] == "prompt A"
        assert selected["selected"]["conversation_key"] != \
            "aaaa1111-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    finally:
        conn.close()


# --- neutral outline + search: both providers (§5.6) ------------------------


def test_neutral_outline_claude_aligns_with_detail_item_keys():
    conn = _claude_cache()
    try:
        _seed_claude_turn_pair(conn)
        o = disp.neutral_outline(conn, _SID_A)
        d = disp.neutral_detail(conn, _SID_A, limit=100)
        assert o["status"] == "ok"
        assert [t["item_key"] for t in o["turns"]] == [it["item_key"] for it in d["items"]]
        assert o["children"] == []
        assert "stats" in o and "files" in o
        # unknown session -> not_found.
        assert disp.neutral_outline(conn, "cccccccc-cccc-4ccc-8ccc-cccccccccccc") == {
            "status": "not_found",
            "conversation_key": disp.resolve_conversation_ref(
                "cccccccc-cccc-4ccc-8ccc-cccccccccccc").conversation_key}
    finally:
        conn.close()


def test_neutral_outline_claude_preserves_navigation_shape(monkeypatch):
    """A qualified Claude outline must retain every legacy navigation fact."""
    legacy = {
        "session_id": _SID_A,
        "subagent_meta": {
            "child": {
                "kind": "general-purpose",
                "parent_subagent_key": None,
                "spawn_uuid": "a1",
                "spawn_tool_use_id": "toolu_spawn",
            },
        },
        "subagent_costs": {"child": 1.25},
        "stats": {
            "turns": {"total": 1, "human": 0, "assistant": 1,
                      "tool_result": 0, "meta": 0},
            "tool_counts": {"Bash": 1},
            "error_count": 1,
            "models": {"claude-opus-4-8": 1},
            "duration_seconds": 5,
            "tokens": {"input": 1, "output": 2,
                       "cache_creation": 3, "cache_read": 4},
            "cost_usd": 0.5,
            "cache_saved_usd": 0.1,
            "cache_failures": {
                "count": 1,
                "tokens_recreated": 10,
                "est_wasted_usd": 0.2,
                "rebuilds": [{
                    "uuid": "a1", "subagent_key": "child",
                    "ts": "2026-06-01T00:00:05Z",
                    "tokens_recreated": 10, "est_wasted_usd": 0.2,
                }],
            },
        },
        "files": [{
            "path": "src/app.py", "add": 2, "del": 1,
            "touches": [{
                "uuid": "a1", "tool_use_id": "toolu_edit", "op": "edit",
                "add": 2, "del": 1,
            }],
        }],
        "task_completion": {
            "all_done": True, "total": 2, "completed": 2,
            "anchor_uuid": "a1",
        },
        "turns": [{
            "uuid": "a1", "kind": "assistant",
            "ts": "2026-06-01T00:00:05Z", "label": "Failed command",
            "member_uuids": ["a1", "folded"],
            "subagent_key": "child", "parent_uuid": "parent",
            "is_sidechain": True,
            "tools": [{"name": "Bash", "is_error": True}],
            "thinking": ["Investigating"], "model": "claude-opus-4-8",
            "tokens": {"input": 1, "output": 2,
                       "cache_creation": 3, "cache_read": 4},
            "cache_failure": {"tokens_recreated": 10, "prev_cached": 20,
                              "est_wasted_usd": 0.2},
        }],
    }
    monkeypatch.setattr(lcq, "get_conversation_outline",
                        lambda _conn, _sid: legacy)
    monkeypatch.setattr(lcq, "_assemble_session_memoized",
                        lambda _conn, _sid: {"items": []})

    body = disp._claude_outline(object(), _SID_A, "v1.claude")
    item_key = disp._claude_item_key(_SID_A, "a1")

    assert body["turns"] == [{
        "item_key": item_key,
        "kind": "assistant",
        "label": "Failed command",
        "timestamp_utc": "2026-06-01T00:00:05Z",
        "kinds": {"assistant": 1},
        "member_item_keys": [disp._claude_item_key(_SID_A, "folded")],
        "subagent_key": "child",
        "parent_item_key": disp._claude_item_key(_SID_A, "parent"),
        "is_sidechain": True,
        "tools": [{"name": "Bash", "is_error": True}],
        "thinking": ["Investigating"],
        "model": "claude-opus-4-8",
        "tokens": {"input": 1, "output": 2,
                   "cache_creation": 3, "cache_read": 4},
        "cache_failure": {"tokens_recreated": 10, "prev_cached": 20,
                          "est_wasted_usd": 0.2},
    }]
    assert body["stats"]["cache_failures"]["rebuilds"][0]["uuid"] == item_key
    assert body["subagent_meta"]["child"]["spawn_uuid"] == item_key
    assert body["subagent_costs"] == {"child": 1.25}
    assert body["task_completion"]["anchor_uuid"] == item_key
    assert body["files"] == [{
            "file_path": "src/app.py", "tool": "edit", "count": 1,
        "added": 2, "removed": 1,
        "touches": [{
            "item_key": item_key, "timestamp_utc": None,
            "tool_use_id": "toolu_edit", "op": "edit",
            "added": 2, "removed": 1,
        }],
    }]


def test_map_claude_item_preserves_navigation_shape():
    item = {
        "anchor": {"uuid": "a1"},
        "kind": "assistant", "ts": "2026-06-01T00:00:05Z",
        "model": "claude-opus-4-8", "blocks": [], "cost_usd": 0.5,
        "tokens": {"input": 1, "output": 2,
                   "cache_creation": 3, "cache_read": 4},
        "member_uuids": ["a1", "folded"],
        "subagent_key": "child", "parent_uuid": "parent",
        "is_sidechain": True,
        "meta_kind": None, "skill_name": None,
        "command_name": None,
        "cache_failure": {"tokens_recreated": 10, "prev_cached": 20,
                          "est_wasted_usd": 0.2},
    }
    own = disp._claude_item_key(_SID_A, "a1")
    assert disp._map_claude_item(_SID_A, item) == {
        "item_key": own,
        "kind": "assistant",
        "timestamp_utc": "2026-06-01T00:00:05Z",
        "model": "claude-opus-4-8",
        "blocks": [], "cost_usd": 0.5,
        "tokens": {"source": "claude", "input": 1, "output": 2,
                   "cache_create": 3, "cache_read": 4},
        "member_item_keys": [disp._claude_item_key(_SID_A, "folded")],
        "subagent_key": "child",
        "parent_item_key": disp._claude_item_key(_SID_A, "parent"),
        "is_sidechain": True,
        "meta_kind": None, "skill_name": None, "command_name": None,
        "cache_failure": {"tokens_recreated": 10, "prev_cached": 20,
                          "est_wasted_usd": 0.2},
    }


def test_neutral_search_claude_hits_carry_neutral_identity():
    conn = _claude_cache()
    try:
        _seed_claude_turn_pair(conn)
        env = disp.neutral_search(conn, "Claude", source="claude", kind="all")
        assert env["status"] == "ok" and env["query"] == "Claude"
        assert env["total"] >= 1
        conv_key = disp.resolve_conversation_ref(_SID_A).conversation_key
        assert all(h["conversation_key"] == conv_key for h in env["hits"])
        # each hit carries a neutral item_key + navigational badges.
        assert all("item_key" in h and "badges" in h for h in env["hits"])
        assert "cursor" in env["page"] and "returned" in env["page"]
    finally:
        conn.close()


def test_neutral_search_codex_matches_kernel(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        assert disp.neutral_search(conn, "Synthetic", source="codex", kind="all") == \
            q.search_codex_conversations(
                conn, "Synthetic", kind="all", effective_speed="standard",
                limit=20, cursor=None)
    finally:
        conn.close()


def test_neutral_dispatch_claude_never_normalization_pending():
    # Claude is always authoritative — no kernel path can emit the Codex-only
    # normalization_pending status, even on a bare (unstamped-025) cache.
    conn = _claude_cache()
    try:
        _seed_claude_turn_pair(conn)
        assert disp.neutral_detail(conn, _SID_A)["status"] == "ok"
        assert disp.neutral_outline(conn, _SID_A)["status"] == "ok"
        assert disp.neutral_browse(conn, source="claude")["status"] == "ok"
        assert disp.neutral_search(conn, "Claude", source="claude")["status"] == "ok"
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════════════════════
# #294 S7 — capability kernels + dispatch (spec §3, §3.7, §4.3-encoding)
# ═══════════════════════════════════════════════════════════════════════════


def _detail_response_item(conn, ck):
    d = q.get_codex_conversation(conn, ck, effective_speed="standard")
    return d, next(it for it in d["items"] if it["kind"] == "assistant")


# ── A5: payload locate/read (§3.4) ────────────────────────────────────────────


def test_payload_beyond_cap_reread(tmp_path, monkeypatch):
    """Payload serves content beyond the normalized CODEX_TEXT_CAP (16 000)."""
    big = "x" * (kern.CODEX_TEXT_CAP + 5000)
    records = _codex_turn_records([
        {"arguments": "a", "call_id": "c1", "name": "f", "type": "function_call"},
        {"call_id": "c1", "output": big, "type": "function_call_output"},
    ])
    ns, _root, path = _stage_codex_records(tmp_path, monkeypatch, records)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        _d, response = _detail_response_item(conn, ck)
        bk = next(b["block_key"] for b in response["blocks"] if b["kind"] == "tool_call")
        # the stored/rendered output is capped...
        assert len(response["blocks"][-1].get("output", {}).get("text", "")) <= kern.CODEX_TEXT_CAP
        # ...but payload re-read serves the FULL body.
        out = q.read_codex_payload(conn, ck, bk, "output")
        assert out["status"] == "ok" and out["content"] == big and out["truncated"] is False
    finally:
        conn.close()


def test_payload_gone_trio(tmp_path, monkeypatch):
    """gone (410): missing file, truncation below offset, and a STRUCTURAL-only
    mutation (call_id changed, extracted content identical) — validated against the
    stored full record, never content_digest."""
    ns, _root, rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    path = rollouts["modern-full"]
    original = path.read_bytes()

    def _bk_for(conn, call_id="fn-1"):
        ck = _single_ck(conn)
        _d, response = _detail_response_item(conn, ck)
        return ck, next(b["block_key"] for b in response["blocks"]
                        if b.get("call_id") == call_id)

    # (1) missing file
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck, bk = _bk_for(conn)
        path.unlink()
        assert q.read_codex_payload(conn, ck, bk, "call")["status"] == "gone"
    finally:
        conn.close()

    # (2) truncation below the stored offset
    path.write_bytes(original)
    conn = ns["open_cache_db"]()
    try:
        ck, bk = _bk_for(conn)
        path.write_bytes(b"")  # truncate to empty
        assert q.read_codex_payload(conn, ck, bk, "call")["status"] == "gone"
    finally:
        conn.close()

    # (3) structural-only mutation: call_id fn-1 -> fn-9 (same length, name/args
    # identical so content_digest + block_key are UNCHANGED and it still locates).
    path.write_bytes(original)
    conn = ns["open_cache_db"]()
    try:
        ck, bk = _bk_for(conn)
        mutated = original.replace(b'"call_id":"fn-1"', b'"call_id":"fn-9"')
        assert mutated != original and len(mutated) == len(original)
        path.write_bytes(mutated)
        assert q.read_codex_payload(conn, ck, bk, "call")["status"] == "gone"
    finally:
        conn.close()


def _seed_codex_tool_call(conn, *, conversation_key, source_root_key, root_path,
                          source_path, disk_path, call_id="c1"):
    """Seed one tool_call row + its events record + write its file, all consistent,
    and return the block_key. ``source_path`` is what the DB stores; ``disk_path`` is
    where the JSON line physically lives (they differ for a symlink test)."""
    record = {"payload": {"arguments": "AAA", "call_id": call_id, "name": "seedfn",
                          "type": "function_call"},
              "timestamp": "2026-07-14T12:00:00Z", "type": "response_item"}
    ex = kern._extract("response_item", record["payload"])
    digest = kern.content_digest(ex.content_text)
    clen = kern.content_len(ex.content_text)
    capped, _ = kern._cap(ex.content_text)
    core_conn = sqlite3.connect(core.CACHE_DB_PATH)
    core_conn.execute(
        "INSERT OR IGNORE INTO codex_source_roots "
        "(source_root_key, canonical_root_path, first_seen_utc, last_seen_utc) "
        "VALUES (?,?,?,?)",
        (source_root_key, str(root_path), "2026-07-14T00:00:00+00:00",
         "2026-07-14T00:00:00+00:00"))
    core_conn.commit()
    core_conn.close()
    conn.execute(
        "INSERT INTO codex_conversation_messages "
        "(conversation_key, source_root_key, source_path, line_offset, timestamp_utc, "
        "turn_id, call_id, kind, event_type, record_family, model, text, "
        "content_digest, content_len, detail_json, search_tool, search_thinking) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (conversation_key, source_root_key, str(source_path), 0,
         "2026-07-14T12:00:00+00:00", "t", call_id, "tool_call", None,
         "response_item", "gpt-x", "", digest, clen, None, capped, ""))
    conn.execute(
        "INSERT INTO codex_conversation_events "
        "(source_path, line_offset, source_root_key, conversation_key, record_type, "
        "event_type, turn_id, call_id, payload_json) VALUES (?,?,?,?,?,?,?,?,?)",
        (str(source_path), 0, source_root_key, conversation_key, "response_item",
         "function_call", "t", call_id, kern._canonical_json(record)))
    pathlib.Path(disk_path).write_text(json.dumps(record) + "\n", encoding="utf-8")
    conn.commit()
    return q.codex_block_key(conversation_key, source_path=str(source_path),
                             line_offset=0, content_digest=digest)


def test_payload_containment_guard_blocks_symlink_escape(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        root = tmp_path / "seed-root"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        # non-escaping companion: a real file inside the root -> ok (proves the seed
        # is consistent, so the escaping case's not_found is the guard, not a miss).
        real = root / "real.jsonl"
        ok_bk = _seed_codex_tool_call(
            conn, conversation_key="conv-in", source_root_key="rk-in", root_path=root,
            source_path=real, disk_path=real, call_id="in")
        assert q.read_codex_payload(conn, "conv-in", ok_bk, "call")["status"] == "ok"
        # escaping: a symlink INSIDE the root that realpath-resolves OUTSIDE it. The
        # target file is valid + matching, so absent the guard it would read ok.
        target = outside / "secret.jsonl"
        link = root / "link.jsonl"
        link.symlink_to(target)
        bad_bk = _seed_codex_tool_call(
            conn, conversation_key="conv-esc", source_root_key="rk-esc", root_path=root,
            source_path=link, disk_path=target, call_id="esc")
        assert q.read_codex_payload(conn, "conv-esc", bad_bk, "call") == {
            "status": "not_found", "block_key": bad_bk, "which": "call"}
    finally:
        conn.close()


# ── A2: find_in_codex_conversation (§3.1) ─────────────────────────────────────


def test_find_kinds_tuple_matches_claude():
    assert q.CODEX_FIND_KINDS == lcq._FIND_KINDS == (
        "all", "prompts", "assistant", "tools", "thinking")


def test_find_anchors_byte_equal_to_detail_item_keys(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        d = q.get_codex_conversation(conn, ck, effective_speed="standard")
        detail_keys = {it["item_key"] for it in d["items"]}
        res = q.find_in_codex_conversation(conn, ck, "Synthetic", kind="all")
        assert res["status"] == "ok" and res["total"] > 0
        assert res["search_depth"] == "full" and res["kind"] == "all"
        assert all(a["item_key"] in detail_keys for a in res["anchors"])
    finally:
        conn.close()


def test_find_pending_and_not_found():
    conn = _cache_schema()  # migration 025 NOT stamped -> pending
    try:
        _insert_msg(conn, offset=1, text="hi", conversation_key="conv-p")
        pend = q.find_in_codex_conversation(conn, "conv-p", "hi", kind="all")
        assert pend["status"] == "normalization_pending"
        assert pend["anchors"] == [] and pend["total"] == 0
    finally:
        conn.close()


# ── A3: prompts (§3.2) ────────────────────────────────────────────────────────


def test_codex_prompts_pending_and_not_found():
    conn = _cache_schema()
    try:
        _insert_msg(conn, offset=1, text="hi", conversation_key="conv-p", kind="user")
        assert q.codex_conversation_prompts(conn, "conv-p")["status"] == "normalization_pending"
    finally:
        conn.close()


# ── A4: export renderer (§3.3) ────────────────────────────────────────────────


def test_export_deterministic_and_children_as_refs(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(
        tmp_path, monkeypatch, ["nested-parent", "nested-child"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        parent_ck = conn.execute(
            "SELECT conversation_key FROM codex_conversation_threads "
            "WHERE native_thread_id = 'parent-thread-fixture'").fetchone()[0]
        child_ck = conn.execute(
            "SELECT conversation_key FROM codex_conversation_threads "
            "WHERE parent_thread_id = 'parent-thread-fixture' "
            "AND native_thread_id != 'parent-thread-fixture'").fetchone()[0]
        env1 = q.get_codex_conversation_export(conn, parent_ck, effective_speed="standard")
        env2 = q.get_codex_conversation_export(conn, parent_ck, effective_speed="standard")
        assert env1["status"] == "ok" and env1 == env2  # deterministic
        md = env1["markdown"]
        assert md.startswith("# Parent thread question")
        assert md.endswith("\n")
        # provider-native token label vocabulary, never Claude cache vocabulary.
        assert "reasoning_output" in md and "cache_read" not in md
        # child appears as a v1. REFERENCE, never inlined.
        assert child_ck in md and "## Child conversations" in md
        child_md = q.get_codex_conversation_export(conn, child_ck, effective_speed="standard")["markdown"]
        assert child_md not in md  # the child body is not inlined into the parent
    finally:
        conn.close()


def test_export_pending_and_not_found():
    conn = _cache_schema()
    try:
        assert q.get_codex_conversation_export(
            conn, "nope", effective_speed="standard")["status"] == "normalization_pending"
    finally:
        conn.close()


# ── A6: §3.7 hit extension (both providers) ───────────────────────────────────


def test_claude_neutral_search_hits_carry_section_3_7_fields():
    conn = _claude_cache()
    try:
        _seed_claude_turn_pair(conn)
        env = disp.neutral_search(conn, "Claude", source="claude", kind="all")
        assert env["hits"]
        for h in env["hits"]:
            assert "last_activity_utc" in h and "project_label" in h
            assert h["last_activity_utc"] == "2026-06-01T00:00:05Z"
        # #1036: the qualified (All-providers) Claude hit forwards the kernel's
        # structured parts; dropping them would leave the All rail with only
        # the legacy bracket string to render.
        kernel = lcq.search_conversations(conn, "Claude", kind="all", limit=20)
        assert [h["snippet_parts"] for h in env["hits"]] == \
            [h["snippet_parts"] for h in kernel["hits"]]
        assert any(p["match"] for h in env["hits"] for p in h["snippet_parts"])
    finally:
        conn.close()


# ── A7: external search-cursor codec (§4.3) ───────────────────────────────────


def test_search_cursor_codec_roundtrip_and_invalid():
    raw = "v1.someconvkey\x00civ1_someitemkey"
    ext = disp.encode_search_cursor(raw)
    assert "=" not in ext and "\x00" not in ext  # unpadded, NUL never leaks
    assert disp.decode_search_cursor(ext) == raw
    assert disp.encode_search_cursor(None) is None
    assert disp.decode_search_cursor(None) is None
    with pytest.raises(disp.InvalidSearchCursor):
        disp.decode_search_cursor("@@@not-base64@@@")


# ── A8: provider-aware anonymization builder (§3.6) ───────────────────────────


def test_anon_plan_for_sources_covers_codex_roots_cwds_labels(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        result = lcq.build_anon_plan_for_sources(
            conn, home_dir="/home/fixture-user", sources={"codex"})
        assert result.undecodable_cwd_rows == 0
        secret_text = (CORPUS / "rollouts" / "secret-canary.jsonl").read_text()
        scrubbed = anon.scrub_text(secret_text, result.plan)
        # the observed project root path + its display label are scrubbed.
        assert "/synthetic/root-a/project-red" not in scrubbed
        assert "project-red" not in scrubbed
        # the caller home dir collapses to ~.
        assert "/home/fixture-user" not in scrubbed
        # documented secret patterns are redacted.
        assert "sk-fixture-not-a-secret" not in scrubbed
        assert "Bearer fixture-token" not in scrubbed
        assert "[REDACTED:" in scrubbed
    finally:
        conn.close()


# ── A9: dispatch ops + entity status matrix (§3, §5.6 parity) ─────────────────


def test_neutral_find_claude_anchors_are_neutral_item_keys():
    conn = _claude_cache()
    try:
        _seed_claude_turn_pair(conn)
        res = disp.neutral_find(conn, _SID_A, "Claude", kind="all")
        assert res["status"] == "ok" and res["anchors"]
        conv_key = disp.resolve_conversation_ref(_SID_A).conversation_key
        # anchors carry neutral item_keys byte-equal to the detail's.
        d = disp.neutral_detail(conn, _SID_A, effective_speed="standard")
        detail_keys = {it["item_key"] for it in d["items"]}
        assert all(a["item_key"] in detail_keys for a in res["anchors"])
        assert res["conversation_key"] == conv_key
    finally:
        conn.close()


def test_neutral_payload_dispatch_codex_and_claude(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(tmp_path, monkeypatch, ["modern-full"])
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        _d, response = _detail_response_item(conn, ck)
        bk = next(b["block_key"] for b in response["blocks"]
                  if b.get("call_id") == "fn-1")
        via = disp.neutral_payload(conn, ck, which="call", block_key=bk)
        assert via == q.read_codex_payload(conn, ck, bk, "call")
        # Codex ref addressed by the Claude selector (tool_use_id) -> not_found.
        assert disp.neutral_payload(conn, ck, which="call", tool_use_id="x")["status"] == "not_found"
        assert disp.neutral_payload(conn, "garbage", which="call")["status"] == "not_found"
    finally:
        conn.close()


# ── #463 S2 §1: every row-backed block carries an anchor ─────────────────────


def _prose_reasoning_and_tools_records(*, turn_id="turn-a"):
    """A single turn holding prose, reasoning and a tool call/output pair.

    The three block families #463 S2 §1 is about: `tool_call` already carried a
    `block_key`, prose and reasoning carried none.
    """
    records = [
        {"payload": {"context_window": 272000,
                     "cwd": "/synthetic/root-a/project-red",
                     "git": {"branch": "b", "repository": "r"},
                     "id": "root-thread-s2", "instructions": "x",
                     "model": "gpt-x", "model_context_window": 272000,
                     "model_provider": "p",
                     "session_id": "44444444-4444-4444-8444-444444444444",
                     "source": "codex", "thread_source": "root-thread-s2",
                     "tools": [{"name": "t"}], "user": "u"},
         "timestamp": "2026-07-14T12:00:00Z", "type": "session_meta"},
        {"payload": {"model": "gpt-x", "model_context_window": 272000,
                     "turn_id": turn_id},
         "timestamp": "2026-07-14T12:01:00Z", "type": "turn_context"},
        {"payload": {"content": [{"text": "Synthetic S2 prompt",
                                  "type": "input_text"}],
                     "phase": "input", "role": "user", "type": "message"},
         "timestamp": "2026-07-14T12:02:00Z", "type": "response_item"},
        {"payload": {"content": [{"text": "First assistant paragraph",
                                  "type": "output_text"}],
                     "phase": "output", "role": "assistant", "type": "message"},
         "timestamp": "2026-07-14T12:03:00Z", "type": "response_item"},
        {"payload": {"content": [{"text": "Second assistant paragraph",
                                  "type": "output_text"}],
                     "phase": "output", "role": "assistant", "type": "message"},
         "timestamp": "2026-07-14T12:04:00Z", "type": "response_item"},
        {"payload": {"content": [{"text": "Reasoning body", "type": "reasoning_text"}],
                     "encrypted_content": "enc",
                     "summary": [{"text": "**Planning the synthetic turn**",
                                  "type": "summary_text"}],
                     "type": "reasoning"},
         "timestamp": "2026-07-14T12:05:00Z", "type": "response_item"},
        {"payload": {"arguments": "{}", "call_id": "fn-s2",
                     "name": "fixture_function", "type": "function_call"},
         "timestamp": "2026-07-14T12:06:00Z", "type": "response_item"},
        {"payload": {"call_id": "fn-s2", "output": {"ok": True},
                     "type": "function_call_output"},
         "timestamp": "2026-07-14T12:07:00Z", "type": "response_item"},
    ]
    return records


def _all_blocks(page):
    return [(item["item_key"], block)
            for item in page["items"] for block in item["blocks"]]


def test_a_prose_block_key_does_not_become_payload_readable(tmp_path, monkeypatch):
    """#463 S2 §1.1. Generalizing the anchor must not widen the payload route.

    Stable identity and payload-capability are different properties: a prose
    block has a key and no retained payload, so a consumer must never infer
    payload availability from the presence of a key.
    """
    ns, _root, _rollout = _stage_codex_records(
        tmp_path, monkeypatch, _prose_reasoning_and_tools_records())
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        ck = _single_ck(conn)
        page = _detail_of(conn, ck, limit=0)
        prose_key = next(
            block["block_key"] for _k, block in _all_blocks(page)
            if block["kind"] == "assistant")
        read = q.read_codex_payload(conn, ck, prose_key, "call")
        located = q._locate_payload_block(conn, ck, prose_key)
    finally:
        conn.close()
    assert located is None, located
    assert read["status"] == "not_found", read


# --- #463 S3: tool legibility ------------------------------------------------
#
# Spec docs/superpowers/specs/2026-08-03-463-s3-tool-legibility-design.md.
#
# The invariant these tests exist to hold, and the one that is easiest to break
# without noticing: EVERY card addition below is computed at READ time.
# `_extract` keeps storing today's bounded card unchanged (spec section 3.0),
# because `_row_source_bytes` is a row's content length plus its stored
# `detail_json` byte length and that total drives `PAGE_SOURCE_BYTE_BUDGET` page
# boundaries. Persisting the enrichment would make two conversations with
# identical content paginate differently according to which binary ingested them.


def test_s3_output_card_resolves_status_and_strips_the_preamble():
    payload = {"type": "custom_tool_call_output", "call_id": "c1",
               "output": [{"type": "input_text",
                           "text": "Script failed\nWall time 2 seconds\nOutput:\n"},
                          {"type": "input_text", "text": "boom\n"}]}
    card, body = kern.decode_tool_output_card(payload)
    assert card["status"] == "failed" and card["is_error"] is True
    assert card["wall_time_seconds"] == 2.0
    assert "Script failed" not in body and "Wall time" not in body
    assert body == "boom\n"


def test_s3_running_is_not_an_error_and_leaks_no_session_id():
    payload = {"type": "function_call_output", "call_id": "c2",
               "output": "Chunk ID: aa11\nWall time: 1 seconds\n"
                         "Process running with session ID 59671\n"
                         "Original token count: 0\nOutput:\nrunning...\n"}
    card, body = kern.decode_tool_output_card(payload)
    assert card["status"] == "running" and card["is_error"] is False
    assert "59671" not in json.dumps(card)
    assert body == "running...\n"


def test_s3_output_card_publishes_exit_code_and_wall_time_per_grammar():
    """Every grammar, on the card rather than only in the reader (section 4.3)."""
    cases = [
        ("Chunk ID: 8c93bf\nWall time: 0.9007 seconds\n"
         "Process exited with code 0\nOriginal token count: 31\nOutput:\ndone\n",
         "completed", 0, 0.9007, False, "done\n"),
        ("Chunk ID: 8c93bf\nWall time: 0.9007 seconds\n"
         "Process exited with code 127\nOriginal token count: 31\n"
         "Output:\nnot found\n",
         "failed", 127, 0.9007, True, "not found\n"),
        ("Exit code: 0\nWall time: 0.0304 seconds\nOutput:\nSuccess\n",
         "completed", 0, 0.0304, False, "Success\n"),
        ("Wall time: 0.7312 seconds\nOutput:\n{}\n",
         "unknown", None, 0.7312, False, "{}\n"),
    ]
    for raw, status, exit_code, wall, is_error, body_text in cases:
        card, body = kern.decode_tool_output_card(
            {"type": "function_call_output", "call_id": "c", "output": raw})
        assert card["status"] == status, raw
        assert card["exit_code"] == exit_code, raw
        assert card["wall_time_seconds"] == wall, raw
        assert card["is_error"] is is_error, raw
        assert body == body_text, raw
        assert "chunk_id" not in card and "session_id" not in card, raw


def test_s3_an_output_with_no_preamble_is_left_exactly_as_it_was():
    """The 10,177 no-preamble outputs, untouched by construction (section 4.1)."""
    raw = "usage: git [--version] [--help]\n"
    card, body = kern.decode_tool_output_card(
        {"type": "function_call_output", "call_id": "c", "output": raw})
    assert card["status"] == "unknown"
    assert card["is_error"] is False
    assert card["exit_code"] is None and card["wall_time_seconds"] is None
    assert body == raw


# --- #463 S3 Task 3: the patch dict branch and synthesized diffs -------------


def test_s3_patch_dict_changes_decode_per_file():
    payload = {"type": "patch_apply_end", "status": "completed", "success": True,
               "stdout": "", "stderr": "",
               "changes": {
                   "/synthetic/a.py": {"move_path": None, "type": "update",
                                       "unified_diff": "@@ -1 +1 @@\n-old\n+new\n"},
                   "/synthetic/b.py": {"type": "add", "content": "one\ntwo\n"},
                   "/synthetic/c.py": {"type": "delete", "content": "gone\n"},
                   "/synthetic/d.py": {"type": "add", "content": ""}}}
    card = kern.decode_patch_event_card(payload)
    assert card["has_diff"] is True
    by_path = {f["path"]: f for f in card["files"]}
    assert by_path["/synthetic/a.py"]["status"] == "update"
    assert by_path["/synthetic/a.py"]["diff_source"] == "retained"
    assert by_path["/synthetic/b.py"]["diff_source"] == "derived"
    assert by_path["/synthetic/b.py"]["unified_diff"] == (
        "--- /dev/null\n+++ /synthetic/b.py\n@@ -0,0 +1,2 @@\n+one\n+two\n")
    assert by_path["/synthetic/c.py"]["unified_diff"] == (
        "--- /synthetic/c.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-gone\n")
    assert by_path["/synthetic/d.py"]["unified_diff"] == (
        "--- /dev/null\n+++ /synthetic/d.py\n@@ -0,0 +0,0 @@\n")
    # Payload key order is iteration order; `json.loads` preserves it.
    assert [f["path"] for f in card["files"]] == [
        "/synthetic/a.py", "/synthetic/b.py", "/synthetic/c.py", "/synthetic/d.py"]


def test_s3_patch_missing_trailing_newline_marker():
    payload = {"type": "patch_apply_end", "status": "completed", "success": True,
               "stdout": "", "stderr": "",
               "changes": {"/synthetic/e.py": {"type": "add", "content": "no-eol"}}}
    card = kern.decode_patch_event_card(payload)
    assert card["files"][0]["unified_diff"] == (
        "--- /dev/null\n+++ /synthetic/e.py\n@@ -0,0 +1,1 @@\n+no-eol\n"
        "\\ No newline at end of file\n")


def test_s3_one_huge_file_does_not_starve_its_siblings():
    payload = {"type": "patch_apply_end", "status": "completed", "success": True,
               "stdout": "", "stderr": "",
               "changes": {"/synthetic/big.py": {"type": "delete",
                                                 "content": "x\n" * 40000},
                           "/synthetic/small.py": {"type": "add",
                                                   "content": "kept\n"}}}
    card = kern.decode_patch_event_card(payload)
    by_path = {f["path"]: f for f in card["files"]}
    assert by_path["/synthetic/big.py"]["truncated"] is True
    assert "kept" in by_path["/synthetic/small.py"]["unified_diff"]
    assert by_path["/synthetic/small.py"]["truncated"] is False
    # Cut at a line boundary, never mid-line, so what is shown still parses.
    assert by_path["/synthetic/big.py"]["unified_diff"].endswith("\n")


def test_s3_patch_list_shape_unchanged():
    # The existing list branch keeps its diff bytes and gains only `diff_source`.
    payload = {"type": "patch_apply_end", "status": "completed", "success": True,
               "stdout": "", "stderr": "",
               "changes": [{"path": "/synthetic/a.py", "status": "update",
                            "unified_diff": "@@ -1 +1 @@\n-old\n+new\n"}]}
    card = kern.decode_patch_event_card(payload)
    assert card["files"][0]["unified_diff"].endswith("-old\n+new\n")
    assert card["files"][0]["diff_source"] == "retained"


def test_s3_patch_dict_entry_that_is_not_an_object_degrades_without_a_partial_card():
    payload = {"type": "patch_apply_end", "status": "completed", "success": True,
               "stdout": "", "stderr": "",
               "changes": {"/synthetic/weird.py": ["not", "an", "object"]}}
    card = kern.decode_patch_event_card(payload)
    entry = card["files"][0]
    assert entry["path"] == "/synthetic/weird.py"
    assert "unified_diff" not in entry
    assert entry["raw"].startswith("[")
    assert card["has_diff"] is False


def test_s3_a_clip_that_keeps_no_diff_body_publishes_no_unified_diff():
    """Spec section 3.1: `has_diff` means a diff is RENDERABLE.

    A minified single-line file is one physical line, so a clip at a line
    boundary keeps the `---`/`+++`/`@@` headers and nothing else — or, when the
    first line is already longer than the share, nothing at all. Either way the
    client receives a `unified_diff` it cannot render while `has_diff` says it
    can. The key is omitted instead; `truncated` and `diff_source` stay, so the
    reader is told the diff exists and was cut rather than told nothing.
    """
    # A one-line ~20,000-character delete: the whole file body is a single line.
    payload = {"type": "patch_apply_end", "status": "completed", "success": True,
               "stdout": "", "stderr": "",
               "changes": {"/synthetic/min.js": {"type": "delete",
                                                 "content": "x" * 20000}}}
    card = kern.decode_patch_event_card(payload)
    entry = card["files"][0]
    assert "unified_diff" not in entry, entry.get("unified_diff", "")[:120]
    assert entry["truncated"] is True
    assert entry["diff_source"] == "derived"
    assert card["has_diff"] is False

    # The same defect on the RETAINED side: a provider diff for a minified file
    # is a hunk header plus two enormous lines, so the clip keeps the header.
    retained = {"type": "patch_apply_end", "status": "completed", "success": True,
                "stdout": "", "stderr": "",
                "changes": {"/synthetic/min.js": {
                    "type": "update",
                    "unified_diff": "@@ -1 +1 @@\n-" + "x" * 20000
                                    + "\n+" + "y" * 20000 + "\n"}}}
    card = kern.decode_patch_event_card(retained)
    entry = card["files"][0]
    assert "unified_diff" not in entry, entry.get("unified_diff", "")[:120]
    assert entry["truncated"] is True
    assert entry["diff_source"] == "retained"
    assert card["has_diff"] is False


def test_s3_every_patch_file_entry_carries_its_own_truncated_flag():
    """Spec section 3.1 requires per-file `truncated` on EVERY file entry.

    It reached only dict-branch entries that carried a diff, so a client would
    have had to treat absent as false — and the two branches disagreed with each
    other about whether the field existed at all.
    """
    dict_payload = {
        "type": "patch_apply_end", "status": "completed", "success": True,
        "stdout": "", "stderr": "",
        "changes": {
            "/synthetic/a.py": {"type": "update",
                                "unified_diff": "@@ -1 +1 @@\n-old\n+new\n"},
            "/synthetic/b.py": {"type": "update"},        # no diff at all
            "/synthetic/c.py": ["not", "an", "object"]}}  # the raw entry
    card = kern.decode_patch_event_card(dict_payload)
    assert [entry.get("truncated") for entry in card["files"]] == [
        False, False, False]

    list_payload = {
        "type": "patch_apply_end", "status": "completed", "success": True,
        "stdout": "", "stderr": "",
        "changes": [{"path": "/synthetic/a.py", "status": "update",
                     "unified_diff": "@@ -1 +1 @@\n-old\n+new\n"},
                    {"path": "/synthetic/b.py", "status": "update"},
                    ["not", "an", "object"]]}
    served = kern.decode_patch_event_card(list_payload)
    assert [entry.get("truncated") for entry in served["files"]] == [
        False, False, False]
    # STORED stays byte-identical. Per-file `truncated` is read-time only for the
    # same reason `diff_source` is: `detail_json` bytes feed `_row_source_bytes`
    # and therefore the page boundary (spec section 3.0).
    stored = kern.decode_patch_event_card(list_payload, for_storage=True)
    assert all("truncated" not in entry for entry in stored["files"])


def test_s3_the_synthesized_diff_header_names_the_providers_path(monkeypatch):
    """Spec section 3.1, and the rule the patch card family exists for.

    `entry["path"]` is what the shared budget kept; naming THAT in the
    `---`/`+++` header would make the one card family whose purpose is
    provider-truthfulness assert a file that does not exist. The unclipped path
    goes into the header and the shared allocation clips the result, exactly as
    `_allocate_diff_budget` already does for a retained diff.
    """
    seen: list[str] = []
    real = kern._synthesized_unified_diff

    def spy(path, kind, content):
        seen.append(path)
        return real(path, kind, content)

    monkeypatch.setattr(kern, "_synthesized_unified_diff", spy)
    path = "/synthetic/" + "d" * 400 + "/deep.py"
    payload = {"type": "patch_apply_end", "status": "completed", "success": True,
               "stdout": "s" * 15900, "stderr": "",
               "changes": {path: {"type": "add", "content": "one\n"}}}
    card = kern.decode_patch_event_card(payload)
    # Non-vacuity: the budget really did clip the published path, which is the
    # only condition under which the two could differ.
    assert card["files"][0]["path"] != path
    assert seen == [path]


# --- #463 S3 remediation B1: the call side decodes the envelope it retains ---
#
# The call-side card held the complete `*** Begin Patch` envelope in `patch`,
# named each file and its status, and then published a file LIST with no diffs —
# so the reader was shown `1 file · 0 diffs` and "no diff retained" over a card
# that was holding the whole patch. The event side already renders full diffs for
# the sibling `patch_apply_end`, so the two patch surfaces contradicted each
# other on the same conversation.

_S3_CALL_PATCH = (
    "*** Begin Patch\n"
    "*** Update File: synthetic-legible.txt\n"
    "@@\n"
    "-old\n"
    "+new\n"
    "*** Add File: synthetic-added.txt\n"
    "+one\n"
    "+two\n"
    "*** Delete File: synthetic-gone.txt\n"
    "*** End Patch"
)


def _s3_call_patch_card(patch: str = _S3_CALL_PATCH, **kwargs):
    payload = {"type": "custom_tool_call", "name": "apply_patch",
               "status": "completed", "input": patch}
    return kern.decode_tool_call_card(payload, **kwargs)


def test_s3_call_side_patch_decodes_its_retained_envelope_into_per_file_diffs():
    card = _s3_call_patch_card()
    by_path = {entry["path"]: entry for entry in card["files"]}
    # No `has_diff` on this side: the call card publishes no such key and the
    # client derives renderability from the entries themselves.
    assert "has_diff" not in card
    assert any(entry.get("unified_diff") for entry in card["files"])
    # An UPDATE section carries the provider's own body rows. The offsets are
    # relative because the V4A envelope states none, which is the same contract
    # the edit-diff card has always rendered under.
    assert by_path["synthetic-legible.txt"]["unified_diff"] == (
        "--- synthetic-legible.txt\n+++ synthetic-legible.txt\n"
        "@@ -1,1 +1,1 @@\n-old\n+new\n")
    # An ADD section produces the SAME bytes the event side synthesizes from
    # retained `content`, so one patch does not read two ways.
    assert by_path["synthetic-added.txt"]["unified_diff"] == (
        "--- /dev/null\n+++ synthetic-added.txt\n@@ -0,0 +1,2 @@\n+one\n+two\n")
    # Every entry states its provenance and its own truncation.
    for entry in (by_path["synthetic-legible.txt"], by_path["synthetic-added.txt"]):
        assert entry["diff_source"] == "derived"
        assert entry["truncated"] is False
    # A V4A delete names the file and carries no body at all, so the card claims
    # no diff — and says only that, rather than "no diff retained".
    gone = by_path["synthetic-gone.txt"]
    assert "unified_diff" not in gone and "diff_source" not in gone
    assert gone["truncated"] is False
    # The raw envelope is still published for the payload disclosure.
    assert card["patch"] == _S3_CALL_PATCH


def test_s3_call_side_patch_diffs_are_read_time_only():
    """Spec section 3.0 — `detail_json` bytes feed page boundaries."""
    stored = _s3_call_patch_card(for_storage=True)
    assert stored["files"] == [
        {"path": "synthetic-legible.txt", "status": "modified"},
        {"path": "synthetic-added.txt", "status": "added"},
        {"path": "synthetic-gone.txt", "status": "deleted"},
    ]
    assert stored["patch"] == _S3_CALL_PATCH


def test_s3_call_side_patch_carries_a_move_and_numbers_hunks_in_sequence():
    patch = (
        "*** Begin Patch\n"
        "*** Update File: synthetic-old.txt\n"
        "*** Move to: synthetic-new.txt\n"
        "@@\n"
        " keep\n"
        "-a\n"
        "+b\n"
        "@@\n"
        " also\n"
        "+c\n"
        "*** End Patch"
    )
    entry = _s3_call_patch_card(patch)["files"][0]
    assert entry["move_path"] == "synthetic-new.txt"
    # The second hunk continues the running count rather than restarting at 1,
    # so two hunks of one file do not render the same gutter numbers twice.
    assert entry["unified_diff"] == (
        "--- synthetic-old.txt\n+++ synthetic-new.txt\n"
        "@@ -1,2 +1,2 @@\n keep\n-a\n+b\n"
        "@@ -3,1 +3,2 @@\n also\n+c\n")


def test_s3_call_side_patch_diff_is_clipped_within_the_shared_budget():
    """The derived diffs are an ALLOCATION of the card's one text budget.

    They are taken before the raw `patch`, because `patch` is the payload
    disclosure's copy and the reader never renders it, while the diffs are the
    only thing on the card a reader can actually read.
    """
    body = "".join(f"+line {i}\n" for i in range(4000))
    patch = f"*** Begin Patch\n*** Add File: synthetic-huge.txt\n{body}*** End Patch"
    card = _s3_call_patch_card(patch)
    entry = card["files"][0]
    assert entry["truncated"] is True
    assert entry["diff_source"] == "derived"
    # Clipped at a line boundary, so what survived still parses as a hunk.
    assert entry["unified_diff"].endswith("\n")
    assert card["truncated"] is True
    assert len(json.dumps(card)) < 2 * kern.CODEX_TEXT_CAP


# --- #463 S3 Task 4: the program card and the function_call families ---------


def test_s3_wholly_recognised_exec_still_produces_a_terminal_card():
    """The 19,960 calls that already decode must be byte-unchanged."""
    supported = ('const r = await tools.exec_command({cmd: "printf ok", '
                 'workdir: "/synthetic", yield_time_ms: 10000}); text(r.output);')
    card = kern.decode_tool_call_card(
        {"type": "custom_tool_call", "name": "exec", "status": "completed",
         "input": supported})
    assert card["type"] == "terminal"
    assert card["commands"][0]["command"] == "printf ok"
    # No `complete` key: the terminal card's bytes do not move.
    assert "complete" not in card


def test_s3_mixed_program_produces_a_program_card():
    source = ('const names = ALL_TOOLS.filter(x => x.name);\n'
              'const r = await tools.exec_command({cmd: "ls"});\n'
              'const w = await tools.write_stdin({session_id: 7, chars: "y"});\n')
    card = kern.decode_tool_call_card(
        {"type": "custom_tool_call", "name": "exec", "status": "completed",
         "input": source})
    assert card["type"] == "program" and card["complete"] is False
    kinds = [i["kind"] for i in card["invocations"]]
    assert kinds == ["command", "session"]
    assert card["invocations"][1]["ref"] == "7"
    assert card["invocations"][1]["operation"] == "write"
    assert card["invocations"][1]["scope"] == "shell"


def test_s3_function_call_families():
    assert kern.decode_secondary_tool_call_card(
        {"type": "function_call", "name": "exec_command",
         "arguments": '{"cmd": "ls", "workdir": "/synthetic", "tty": true}'}
    )["type"] == "terminal"
    sess = kern.decode_secondary_tool_call_card(
        {"type": "function_call", "name": "write_stdin",
         "arguments": '{"session_id": 7, "chars": "hello"}'})
    assert sess["type"] == "session_ref" and sess["scope"] == "shell"
    assert sess["operation"] == "write" and sess["chars"] == "hello"
    cell = kern.decode_secondary_tool_call_card(
        {"type": "function_call", "name": "wait", "arguments": '{"cell_id": "12"}'})
    assert cell["scope"] == "cell" and cell["operation"] == "poll"
    js = kern.decode_secondary_tool_call_card(
        {"type": "function_call", "name": "js",
         "arguments": '{"code": "const r = await tools.exec_command({cmd: \\"ls\\"});",'
                      ' "title": "list files"}'})
    assert js["type"] == "program" and js["title"] == "list files"
    ts = kern.decode_secondary_tool_call_card(
        {"type": "function_call", "name": "tool_search_call",
         "arguments": '{"query": "github", "limit": 5}'})
    assert ts["type"] == "tool_search" and ts["query"] == "github"


def test_s3_unknown_family_still_refuses():
    assert kern.decode_secondary_tool_call_card(
        {"type": "function_call", "name": "totally_unknown",
         "arguments": '{"x": 1}'}) is None


def test_s3_exec_command_maps_onto_the_existing_terminal_card():
    """Spec section 3.2: no new type, and `BashCard` renders it unchanged."""
    card = kern.decode_secondary_tool_call_card(
        {"type": "function_call", "name": "exec_command", "status": "completed",
         "arguments": '{"cmd": "ls -1", "workdir": "/synthetic", "tty": true,'
                      ' "yield_time_ms": 5000, "unknown_key": "dropped"}'})
    assert card["commands"] == [{
        "command": "ls -1", "workdir": "/synthetic",
        "metadata": {"tty": True, "yield_time_ms": 5000}}]
    assert card["status"] == "completed"


def test_s3_a_program_whose_arguments_the_literal_parser_declines_is_an_other():
    """Spec section 3.3: an entry the parser located but could not read.

    The card degrades that ENTRY rather than failing, because the invocation was
    genuinely located; what it must never do is claim to know arguments it could
    not read.
    """
    source = ('doSomethingElse();\n'
              'const r = await tools.exec_command({cmd: process.env.SECRET});\n')
    card = kern.decode_tool_call_card(
        {"type": "custom_tool_call", "name": "exec", "status": "completed",
         "input": source})
    assert card["type"] == "program"
    assert card["invocations"] == [{"kind": "other", "name": "exec_command"}]


def test_s3_a_program_the_scanner_cannot_lex_produces_no_card():
    for source in ['evil(); const r = await tools.exec_command({cmd: "ls"}); /* open',
                   'evil(); const s = "unterminated']:
        assert kern.decode_tool_call_card(
            {"type": "custom_tool_call", "name": "exec", "status": "completed",
             "input": source}) is None, source


def test_s3_a_program_past_the_invocation_cap_is_truncated_not_dropped():
    source = "evil();\n" + "".join(
        f'await tools.wait({{cell_id: {i}}});\n' for i in range(12))
    card = kern.decode_tool_call_card(
        {"type": "custom_tool_call", "name": "exec", "status": "completed",
         "input": source})
    assert card["type"] == "program"
    assert len(card["invocations"]) == kern._CARD_MAX_COMMANDS
    assert card["truncated"] is True


# --- #463 S3 Task 5: the session index and the external-agent marker ---------


def _s3_tool_legibility_detail(tmp_path, monkeypatch):
    ns, _root, _rollouts = _stage_codex_provider(
        tmp_path, monkeypatch, ["tool-legibility"])
    conn = ns["open_cache_db"]()
    ns["sync_codex_cache"](conn)
    return conn, _single_ck(conn)


# Every provider session id the tool-legibility rollout holds. Named once so a
# new session added to the fixture cannot quietly escape the leak assertions.
_S3_PROVIDER_SESSION_IDS = ("70001", "70002", "70003", "70004")


_S3_KERNEL_ABSENT = ("card", "session_index", "readback_card")


def _s3_kernel_surfaces(tmp_path, monkeypatch):
    """Boundary label -> kernel texts of the tool-legibility conversation."""
    conn, ck = _s3_tool_legibility_detail(tmp_path, monkeypatch)
    try:
        body = _detail_of(conn, ck, tail=True, limit=500)
        stdin_block = next(b for item in body["items"] for b in item["blocks"]
                           if b.get("call_id") == "s3-fc-stdin-a")
        readback = q.read_codex_payload(conn, ck, stdin_block["block_key"], "call")
    finally:
        conn.close()
    assert body["session_index"]["sessions"]["1"]["ordinal"] == 1
    # The READBACK route serves the same card family and must publish the same
    # ordinal. Without this the field's meaning differed by route — the paged
    # detail carried the conversation-local ordinal while
    # `GET /api/conversation/<key>/payload` carried the provider's own id — and a
    # client validator written against the ordinal meaning would be wrong for one
    # of the two (spec sections 4.3 and 6.5 of #463 S3).
    assert readback["status"] == "ok"
    assert readback["card"]["type"] == "session_ref"
    assert readback["card"]["ref"] == "1"
    cards = [json.dumps(card) for item in body["items"] for b in item["blocks"]
             for card in ((b.get("detail") or {}).get("card"),
                          ((b.get("output") or {}).get("detail") or {}).get("card"))
             if card is not None]
    assert cards
    stdin_call = next(b for item in body["items"] for b in item["blocks"]
                      if (b.get("detail") or {}).get("name") == "write_stdin")
    surfaces = {
        "card": cards,
        "session_index": [json.dumps(body["session_index"])],
        "readback_card": [json.dumps(readback["card"])],
        "args": [stdin_call["detail"]["args"]],
        "readback_content": [readback["content"]],
    }
    return surfaces, per_run_literals(tmp_path)


def _check_s3_kernel_surfaces(surfaces, per_run):
    """The kernel S3 privacy oracle (spec §5). The token is ABSENT from every
    card, the session index and the readback card. The boundary is asserted
    rather than left implicit: the PRE-EXISTING generic disclosure
    (`detail.args`, stored at ingest) and the raw payload the readback route
    exists to serve still carry the provider's own arguments verbatim."""
    for label in _S3_KERNEL_ABSENT + ("args", "readback_content"):
        # A surface of only empty strings would make its arm pass vacuously.
        assert any(surfaces.get(label) or ()), f"missing surface {label}"
    for label in _S3_KERNEL_ABSENT:
        assert_tokens_absent(surfaces[label], _S3_PROVIDER_SESSION_IDS, label, per_run)
    assert_token_carried(surfaces["args"], _S3_PROVIDER_SESSION_IDS, "args", per_run)
    assert_token_carried(surfaces["readback_content"], _S3_PROVIDER_SESSION_IDS,
                         "readback_content", per_run, each=True)


def test_s3_no_raw_session_id_reaches_any_card_or_the_index(tmp_path, monkeypatch):
    """Spec section 4.3 and 6.5.

    The reader sees a conversation-local ordinal, never the provider's own
    session id, because these are short integers that cannot be scrubbed without
    corrupting arbitrary text. So the token is REMOVED rather than scrubbed, and
    `build_anon_plan_for_sources` needs no new source.

    #887: the searches are digest-aware through tests/_provider_token_text.py.
    """
    surfaces, per_run = _s3_kernel_surfaces(tmp_path, monkeypatch)
    _check_s3_kernel_surfaces(surfaces, per_run)


_S3_ALL_TOKENS_HEX = "".join(_S3_PROVIDER_SESSION_IDS)


def test_s3_external_agent_marker_negative_cases():
    for text in ["[external_agent_tool_call: X]\nno input line",
                 "[external_agent_tool_call: X]\ninput: {not json",
                 "```\n[external_agent_tool_call: X]\ninput: {}\n```",
                 "prefix [external_agent_tool_call: X]\ninput: {}",
                 "[external_agent_tool_call: " + "n" * 129 + "]\ninput: {}",
                 "[external_agent_tool_call: ]\ninput: {}",
                 "nothing here at all"]:
        assert kern._external_call_from_text(text) is None, text


def test_s3_external_agent_marker_positive_shape():
    card = kern._external_call_from_text(
        'Delegating.\n\n[external_agent_tool_call: ToolSearch]\n'
        'input: {"query": "select:Alpha", "max_results": 5}')
    assert card["schema_version"] == 1
    assert card["name"] == "ToolSearch"
    assert card["input"] == {"query": "select:Alpha", "max_results": 5}
    assert card["truncated"] is False


def test_s3_external_call_publishes_the_span_it_consumed():
    """Spec section 5.5 renders the marker as structure rather than prose.

    The full `[external_agent_tool_call: …]` / `input: …` run stays in the
    served `text`, because the export keeps it verbatim and the export bytes are
    frozen. Without the span the client cannot locate it, so the viewer would
    show the marker twice — once as a card and once as the raw prose behind it.
    """
    text = ('Delegating.\n\n[external_agent_tool_call: ToolSearch]\n'
            'input: {"query": "select:Alpha"}\nand then some prose.\n')
    card = kern._external_call_from_text(text)
    start, end = card["span"]
    assert text[start:end] == ('[external_agent_tool_call: ToolSearch]\n'
                               'input: {"query": "select:Alpha"}\n')
    # Removing the span leaves exactly the prose either side of it, with no
    # orphaned blank line where the marker was.
    assert text[:start] + text[end:] == "Delegating.\n\nand then some prose.\n"


def test_s3_external_call_span_ends_at_the_json_when_no_newline_follows():
    text = '[external_agent_tool_call: X]\ninput: {"a": 1}'
    card = kern._external_call_from_text(text)
    assert card["span"] == [0, len(text)]


def test_s3_external_call_fails_closed_when_clipping_truncates_the_marker():
    """Every strict prefix of a marker must produce no card at all.

    The row's `text` is capped at ingest, so a marker straddling the cap arrives
    clipped. A span published against a marker the served text does not wholly
    contain would not resolve, so the card is withheld instead.
    """
    full = ('[external_agent_tool_call: ToolSearch]\n'
            'input: {"query": "select:Alpha", "max_results": 5}')
    for cut in range(1, len(full)):
        assert kern._external_call_from_text(full[:cut]) is None, full[:cut]
    assert kern._external_call_from_text(full) is not None


def test_s3_external_call_span_guard_rejects_a_span_that_does_not_resolve():
    """The guard is what makes the fail-closed rule enforceable at the seam.

    The assembler publishes the card only when its span resolves inside the very
    string it is about to serve as `block["text"]`.
    """
    text = '[external_agent_tool_call: ToolSearch]\ninput: {}\n'
    card = kern._external_call_from_text(text)
    assert kern.external_call_span_resolves(text, card) is True
    assert kern.external_call_span_resolves("much shorter", card) is False
    assert kern.external_call_span_resolves(text, dict(card, span=[0, 0])) is False
    assert kern.external_call_span_resolves(text, dict(card, span=[5, 9])) is False
    assert kern.external_call_span_resolves(text, dict(card, span=[-1, 4])) is False
    assert kern.external_call_span_resolves(text, dict(card, span="0,4")) is False
    assert kern.external_call_span_resolves(text, {"name": "X"}) is False


# ── #463 S4 Task 2 — the enumerated failed-call classification (spec §6.4) ────


def test_classify_tool_failure_enumerates_every_disjunct():
    """One explicitly enumerated server definition of a failed call.

    Spec §6.4 takes CORRECTNESS OVER BUG-COMPATIBILITY here. The client's
    `OUTCOME_STATUSES` excludes `'error'`, so a card carrying `status: "error"`
    on a call whose call-side card is not `terminal` collapses to `'unknown'`
    and is not flagged client-side, while the server's own
    `decode_tool_output_card` already sets `is_error` for
    `status in {"failed", "error"}`. Reproducing the client exactly would have
    frozen that gap, so this test pins the server's definition and Task 9 brings
    the client to it.
    """
    from _lib_codex_landmarks import classify_tool_failure

    assert classify_tool_failure({"terminal_output": {"is_error": True}}) is True
    assert classify_tool_failure({"patch": {"success": False}}) is True
    assert classify_tool_failure({"patch": {"status": "failed"}}) is True
    assert classify_tool_failure({"web": {"completion": {"status": "error"}}}) is True
    assert classify_tool_failure({"mcp": {"completion": {"status": "error"}}}) is True
    # status "error" IS a failure — §6.4 takes correctness over client bug-compat
    assert classify_tool_failure({"terminal_output": {"status": "error"}}) is True
    # running and unknown are NOT failures
    assert classify_tool_failure({"terminal_output": {"status": "running"}}) is False
    assert classify_tool_failure({"terminal_output": {"status": "unknown"}}) is False


# A hunk whose content lines are indistinguishable from file headers by prefix.
# `-- legacy comment` is a SQL comment, and removing it renders `--- legacy
# comment`; removing the bare rule `--` renders `---`; adding `++i;` renders
# `+++i;`. A `startswith("---")`/`startswith("+++")` header filter drops three
# of these four real content lines.
_HEADER_LOOKALIKE_DIFF = (
    "--- a/schema.sql\n"
    "+++ b/schema.sql\n"
    "@@ -1,3 +1,3 @@\n"
    "--- legacy comment\n"
    "---\n"
    " shared context\n"
    "+++i;\n"
    "+ok\n"
)


def test_patch_touch_counts_do_not_swallow_content_that_looks_like_a_header():
    """Spec §4.5's undercount, arriving by a second route.

    Counting inside `@@` hunks is immune to this: a `---`/`+++` file header can
    only appear BEFORE a hunk opens, and the hunk header states exactly how many
    old-side and new-side lines follow, so nothing inside one has to be
    recognised by its prefix alone.
    """
    payload = {"type": "patch_apply_end", "changes": {
        "/synthetic/root-a/project-red/schema.sql": {
            "type": "update", "unified_diff": _HEADER_LOOKALIKE_DIFF}}}
    assert landmarks.patch_file_touches(payload) == [{
        "path": "/synthetic/root-a/project-red/schema.sql",
        "op": "update", "added": 2, "removed": 2,
    }]


def test_patch_touch_counts_decline_rather_than_guess_without_a_hunk():
    """An undetermined count is None, never 0, because 0 is a claim (§4.5).

    A change entry with no diff and no content — a move-only update — cannot be
    counted at all, and a `unified_diff` carrying no hunk header is not a unified
    diff, so counting its `+`/`-` prefixed lines would be the same guess the
    header filter above made.
    """
    payload = {"type": "patch_apply_end", "changes": {
        "/synthetic/root-a/project-red/moved.py": {
            "type": "update", "move_path": "/synthetic/root-a/project-red/new.py"},
        "/synthetic/root-a/project-red/hunkless.py": {
            "type": "update", "unified_diff": "+one\n-two\n"},
    }}
    touches = {t["path"].rsplit("/", 1)[-1]: t
               for t in landmarks.patch_file_touches(payload)}
    assert touches["moved.py"]["added"] is None
    assert touches["moved.py"]["removed"] is None
    assert touches["hunkless.py"]["added"] is None
    assert touches["hunkless.py"]["removed"] is None


def test_outline_reads_under_one_snapshot(tmp_path, monkeypatch):
    """§4.1 — the route's several reads share one snapshot, and release it."""
    conn, ck = _s3_tool_legibility_detail(tmp_path, monkeypatch)
    seen: list[bool] = []
    real = q._load_conversation_rows

    def spy(conn_, key):
        seen.append(conn_.in_transaction)
        return real(conn_, key)

    try:
        monkeypatch.setattr(q, "_load_conversation_rows", spy)
        body = q.get_codex_conversation_outline(conn, ck, effective_speed="standard")
        assert body["status"] == "ok"
        assert seen == [True], "the wide read must run inside the snapshot"
        assert conn.in_transaction is False, "the route must release the snapshot"
        # Nesting through the guard itself is fine: the outer scope is a read
        # snapshot this module opened, so the inner one reuses it rather than
        # issuing a second BEGIN, which SQLite would refuse.
        with q._read_snapshot(conn):
            again = q.get_codex_conversation_outline(
                conn, ck, effective_speed="standard")
            assert again == body
            assert conn.in_transaction is True
        assert conn.in_transaction is False, "the outer snapshot is released too"
    finally:
        conn.close()


def _outline_memo_store(conn, key):
    """Minimal normalized store whose pricing schema passes the 060 gate."""
    conn.executescript("""
        CREATE TABLE codex_conversation_rollups (
            conversation_key TEXT PRIMARY KEY, render_revision INTEGER NOT NULL
        );
        PRAGMA user_version=60;
        CREATE TABLE schema_migrations (name TEXT PRIMARY KEY);
        CREATE TABLE schema_migrations_skipped (name TEXT PRIMARY KEY);
        INSERT INTO schema_migrations VALUES ('060_codex_service_tier');
        CREATE TABLE codex_session_files (
            last_service_tier TEXT, service_tier_state INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE codex_session_entries (service_tier TEXT);
    """)
    conn.execute("INSERT INTO schema_migrations VALUES (?)",
                 (q.CODEX_NORMALIZATION_MIGRATION,))
    conn.execute("INSERT INTO codex_conversation_rollups VALUES (?, 7)", (key,))


def test_outline_memo_separates_independent_databases(tmp_path, monkeypatch):
    """Equal conversation/revision keys in two stores cannot share an outline."""
    connections = []
    for name in ("first", "second"):
        conn = sqlite3.connect(tmp_path / f"{name}.sqlite")
        _outline_memo_store(conn, "v1.shared")
        conn.commit()
        connections.append(conn)

    def identity_envelope(conn, _conversation_key, *, effective_speed,
                          undecodable_keys=frozenset()):
        path = conn.execute(
            "SELECT file FROM pragma_database_list WHERE name='main'"
        ).fetchone()[0]
        return {"database": pathlib.Path(path).name, "speed": effective_speed}

    monkeypatch.setattr(q, "_outline_envelope", identity_envelope)
    try:
        q._codex_outline_memo_clear()
        first = q.get_codex_conversation_outline(
            connections[0], "v1.shared", effective_speed="standard")
        second = q.get_codex_conversation_outline(
            connections[1], "v1.shared", effective_speed="standard")
        assert first["database"] == "first.sqlite"
        assert second["database"] == "second.sqlite"
    finally:
        q._codex_outline_memo_clear()
        for conn in connections:
            conn.close()


def test_outline_memo_misses_on_same_path_database_replacement(tmp_path, monkeypatch):
    """A new SQLite inode cannot reuse an equal logical outline key."""
    live_path = tmp_path / "conversation.sqlite"

    def make(path, marker):
        conn = sqlite3.connect(path)
        _outline_memo_store(conn, "v1.same")
        conn.execute("CREATE TABLE marker (value TEXT NOT NULL)")
        conn.execute("INSERT INTO marker VALUES (?)", (marker,))
        conn.commit(); conn.close()

    def envelope(conn, _conversation_key, *, effective_speed,
                 undecodable_keys=frozenset()):
        return {"marker": conn.execute("SELECT value FROM marker").fetchone()[0]}

    make(live_path, "old")
    monkeypatch.setattr(q, "_outline_envelope", envelope)
    q._codex_outline_memo_clear()
    first_conn = sqlite3.connect(live_path)
    first = q.get_codex_conversation_outline(
        first_conn, "v1.same", effective_speed="standard")
    first_conn.close()

    replacement = tmp_path / "replacement.sqlite"
    make(replacement, "new")
    replacement.replace(live_path)
    second_conn = sqlite3.connect(live_path)
    try:
        second = q.get_codex_conversation_outline(
            second_conn, "v1.same", effective_speed="standard")
        assert first == {"marker": "old"}
        assert second == {"marker": "new"}
    finally:
        q._codex_outline_memo_clear()
        second_conn.close()


def test_outline_derivation_cache_is_store_qualified(tmp_path, monkeypatch):
    """Nested event derivations cannot cross stores with colliding positions."""
    from types import SimpleNamespace

    connections = []
    for marker in ("first", "second"):
        conn = sqlite3.connect(tmp_path / f"{marker}.sqlite")
        conn.execute("CREATE TABLE marker (value TEXT NOT NULL)")
        conn.execute("INSERT INTO marker VALUES (?)", (marker,))
        conn.commit()
        connections.append(conn)

    row = SimpleNamespace(
        source_path="same.jsonl", line_offset=1, kind="reasoning",
        event_type=None, detail_json='{"reasoning": {}}',
    )
    monkeypatch.setattr(
        q, "_outline_event_watermark", lambda _conn, _key, _prefix: (1, 1, 1))

    def payloads(conn, _key, positions=None):
        marker = conn.execute("SELECT value FROM marker").fetchone()[0]
        return iter([(("same.jsonl", 1), "event", marker)])

    monkeypatch.setattr(q, "_iter_row_payloads", payloads)
    monkeypatch.setattr(
        q.landmarks, "reasoning_heading_texts", lambda payload: (payload,))
    q.reset_outline_derivation_cache()
    try:
        first = q._derive_outline_events(connections[0], "v1.same", [row])
        second = q._derive_outline_events(connections[1], "v1.same", [row])
        assert first.headings_by_position[("same.jsonl", 1)] == ("first",)
        assert second.headings_by_position[("same.jsonl", 1)] == ("second",)
    finally:
        q.reset_outline_derivation_cache()
        for conn in connections:
            conn.close()


# ── #463 S4 Task 3 — tier-1 enrichment and the stats block ───────────────────
#
# These live here rather than in tests/test_codex_conversation_api.py, which the
# plan names: that file drives real HTTP and owns route-level concerns, while
# every existing outline-ENVELOPE assertion in the estate is in this file, next
# to the staging helpers these need.


def _stamped_row(stamp):
    return kern.CodexNormalizedRow(
        conversation_key="conv", source_root_key="root", source_path="p",
        line_offset=0, timestamp_utc=stamp, turn_id=None, call_id=None,
        kind="assistant", event_type=None, record_family="response_item",
        model=None, text="", content_digest="d", content_len=0,
        detail_json=None, search_tool="", search_thinking="")


def test_outline_duration_uses_min_max_not_first_last():
    """Spec §4.2 — min/max over row timestamps, never last minus first.

    Asserted on the helper rather than through the route, because the route
    cannot exhibit the failure and a test that cannot observe the field it names
    is not evidence. `_load_conversation_rows` reads
    `ORDER BY timestamp_utc, source_path, line_offset`, so the rows the outline
    hands this helper are already sorted and the two forms coincide THERE. The
    rule is about the helper's own contract: §3.4 records that item and segment
    emission is physical order rather than timestamp order, and Task 1 found
    five decreases across turns in the corpus, so a caller that later passes an
    item-anchor list — the obvious next caller — must not get a negative
    duration out of it.
    """
    rows = [_stamped_row(s) for s in (
        "2026-07-14T12:00:02Z", "2026-07-14T12:10:00Z",
        "2026-07-14T12:05:00Z", "2026-07-14T12:05:30Z")]
    stamps = [r.timestamp_utc for r in rows]
    assert stamps[-1] < stamps[1], "non-vacuity: this list is not sorted"
    assert q._conversation_duration_seconds(rows) == 598
    assert q._conversation_duration_seconds([]) is None
    assert q._conversation_duration_seconds([_stamped_row(None)]) is None


# ── #463 S4 Task 6 — title cleaning ──────────────────────────────────────────


def test_known_harness_grammar_is_cleaned():
    """The three grammars the census of the real store actually found (§5.4).

    Counts over 438 stored Codex rollup titles on 2026-08-04: the skill link
    165, the command wrapper 41, `<recommended_plugins>` 6. Within the command
    wrapper the tags are dispositioned separately from what their content looks
    like — the slash command is stripped, the message and the args are the human
    text and are kept.
    """
    from _lib_codex_title_clean import clean_codex_title

    assert clean_codex_title(
        "<command-name>/clear</command-name> "
        "<command-message>x</command-message>") == "x"
    assert clean_codex_title(
        "<command-name>/clear</command-name> <command-message>clear"
        "</command-message> <command-args></command-args>") == "clear"
    assert clean_codex_title(
        "<command-name>/model</command-name> <command-message>model"
        "</command-message> <command-args>fable</command-args>") == "model fable"
    assert clean_codex_title(
        "[$cctally-session-kickoff](/Volumes/x/.agents/skills/k/SKILL.md) 294 S4"
    ) == "$cctally-session-kickoff 294 S4"
    # Never closes in the data: titles are capped at 120 characters, so the
    # stored value is the head of a plugin catalogue and nothing survives.
    assert clean_codex_title(
        "<recommended_plugins> Here is a list of plugins that are available") == ""


def test_unknown_markup_passes_through_untouched():
    """NEW coverage, and the spec says so rather than claiming a guard it lacks.

    The existing `<future_harness>` test asserts `unknown.kind == "user"`. It
    pins that the wrapper is not misclassified as a META row, says nothing about
    titles, and a loose stripper would pass it. The closed allowlist stands on
    its own merits — a general tag stripper would eat user-authored angle
    brackets — and this is the case that pins it.
    """
    from _lib_codex_title_clean import clean_codex_title

    for untouched in (
        "<future_harness>real title</future_harness>",
        "Why does <T> not compile?",
        "[a link](https://example.test/page) and prose",
        "  leading and  internal   spacing kept  ",
        "",
    ):
        assert clean_codex_title(untouched) == untouched
    # Idempotent, which matters because the client applies its own skill-link
    # cleaner to the same string.
    once = clean_codex_title(
        "[$commit-cctally](/Volumes/x/skills/c/SKILL.md) ship it")
    assert clean_codex_title(once) == once == "$commit-cctally ship it"


def test_display_chain_cleans_and_falls_through_when_nothing_survives():
    """§5.3 — a construct that strips to empty falls through on its own."""
    assert q._display_chain({
        "title": "<command-name>/clear</command-name> "
                 "<command-message>clear</command-message>",
        "project_label": "proj", "native_thread_id": "abcdef0123"}) == "clear"
    assert q._display_chain({
        "title": "<recommended_plugins> a catalogue",
        "project_label": "proj", "native_thread_id": "abcdef0123"}) == "proj"
    assert q._display_chain({
        "title": "<recommended_plugins> a catalogue",
        "project_label": None, "native_thread_id": "abcdef0123"}) == "abcdef01"


# ── #463 S4 — the Tasks 3-6 review findings ──────────────────────────────────


def test_outline_label_falls_back_when_cleaning_empties_it():
    """A cleaned-to-empty label must not leave the outline row wordless.

    Two of the four allowlisted grammars carry the `strip` disposition and can
    consume the whole string, and §5.3 justifies that on the grounds that
    `_display_chain` is "already a fallback chain". The outline label path has
    no chain at all: it cleans the anchor row's first non-blank line and
    publishes the result, and the client's
    `cleanQualifiedTitle(turn.label) ?? turn.label` passes `''` straight
    through. The reader then gets an outline row with no text, which is worse
    than the raw catalogue head it replaced.
    """
    from _lib_codex_title_clean import clean_codex_title

    plugins = "<recommended_plugins> Here is a list"
    command = "<command-name>/x</command-name>"
    # Non-vacuity: these are the two inputs the kernel really does empty.
    assert clean_codex_title(plugins) == ""
    assert clean_codex_title(command) == ""
    assert q._clean_outline_label(plugins) == plugins
    assert q._clean_outline_label(command) == command
    # The cleaning that CAN produce text is untouched by the fallback.
    assert q._clean_outline_label(
        "<command-name>/model</command-name> <command-message>pick</command-message>"
    ) == "pick"
    assert q._clean_outline_label("ordinary prose title") == "ordinary prose title"


def _landmark_row(**overrides):
    fields = dict(
        conversation_key="conv", source_root_key="root", source_path="p",
        line_offset=0, timestamp_utc="2026-07-14T12:00:00Z", turn_id=None,
        call_id=None, kind="tool_output", event_type=None,
        record_family="response_item", model=None, text="", content_digest="d",
        content_len=0, detail_json=None, search_tool="", search_thinking="")
    fields.update(overrides)
    return kern.CodexNormalizedRow(**fields)


def test_landmark_label_never_falls_through_to_row_prose():
    """§3.6 enumerates exactly two label sources; the fallback must not add a third.

    A failing `tool_output` whose `call_id` is owned by two or more `tool_call`s
    in its turn is not folded, becomes its own group head, and enters
    `failed_calls` directly — so it reaches `_landmark_label` as a row that is
    neither a named `tool_call` nor a typed `event`. The prose fallback then
    published the first non-blank line of the RAW stored `text` column, which
    for a Codex tool output is the harness preamble that
    `decode_tool_output_card(for_storage=False)` exists to remove and which
    `test_s3_no_raw_session_id_reaches_any_served_route` documents as carrying
    the provider `session_id`.
    """
    preamble = ("Chunk ID: ee33ff\n"
                "Session 44444444-4444-4444-8444-444444444444\n"
                "Process exited with code 3\nOutput:\nrefused\n")
    row = _landmark_row(text=preamble)
    # Non-vacuity: the prose fallback's own source really does carry it.
    assert q._first_nonblank_line(q._strip_ansi(q._row_display(row))) == "Chunk ID: ee33ff"
    label = q._landmark_label(row)
    assert "44444444" not in label and "ee33ff" not in label
    assert label == "tool_output"
    # The two enumerated sources are unchanged.
    assert q._landmark_label(_landmark_row(
        kind="tool_call", detail_json=json.dumps({"name": "exec"}))) == "exec"
    assert q._landmark_label(_landmark_row(
        kind="event", event_type="patch_apply_end")) == "patch_apply_end"
    # A `tool_call` whose stored detail names nothing falls back to the row's
    # KIND, which is normalizer vocabulary rather than conversation content.
    assert q._landmark_label(_landmark_row(
        kind="tool_call", text=preamble)) == "tool_call"


# ── #463 S4 remediation ───────────────────────────────────────────────────────


def _model_row(kind, model, offset):
    return kern.CodexNormalizedRow(
        conversation_key="conv", source_root_key="root", source_path="p",
        line_offset=offset, timestamp_utc="2026-08-04T00:00:00Z", turn_id=None,
        call_id=None, kind=kind, event_type=None, record_family="response_item",
        model=model, text="", content_digest="d%d" % offset, content_len=0,
        detail_json=None, search_tool="", search_thinking="")


def test_item_model_reads_the_turn_not_only_its_anchor_row():
    """§4.2 — the unit is the canonical tier-1 assistant TURN.

    Measured against the production store on 2026-08-04: a conversation with 13
    outline turns carrying assistant rows and 82 assistant rows rendered
    `gpt-5.6-sol x2`, and 182 of 200 Codex conversations reported a model total
    under a third of their turn count. The cause is that most Codex response
    items anchor on a `reasoning` row, which carries no model, so reading the
    anchor row alone discards the model the turn plainly states.
    """
    anchor = _model_row("reasoning", None, 0)
    item = {"klass": "response", "anchor_row": anchor,
            "rows": [anchor, _model_row("assistant", "gpt-5.6-sol", 1)]}
    assert q._item_model(item) == "gpt-5.6-sol"
    # The anchor still wins when it has one, so no existing turn can move.
    anchored = _model_row("assistant", "gpt-anchor", 0)
    assert q._item_model({
        "klass": "response", "anchor_row": anchored,
        "rows": [anchored, _model_row("assistant", "gpt-later", 1)]}) == "gpt-anchor"
    # A turn that names no model anywhere still names none.
    silent = _model_row("reasoning", None, 0)
    assert q._item_model({"klass": "response", "anchor_row": silent,
                          "rows": [silent]}) is None


def test_skill_link_is_cleaned_when_prompt_text_abuts_the_paren():
    """F-E — the lookahead required whitespace or end of string after `)`.

    Verified by execution against the served titles: the no-space form returned
    unchanged, so both the reader header and the outline rail rendered the raw
    Markdown link including an absolute filesystem path. Two of 300 served
    titles in the test store carry it.
    """
    from _lib_codex_title_clean import clean_codex_title

    abutting = ("[$cctally-codex-split](/Volumes/x/.agents/skills/s/SKILL.md)"
                "Task B of issue #450.")
    spaced = ("[$cctally-codex-split](/Volumes/x/.agents/skills/s/SKILL.md) "
              "Task B of issue #450.")
    assert clean_codex_title(abutting) == "$cctally-codex-split Task B of issue #450."
    assert clean_codex_title(spaced) == "$cctally-codex-split Task B of issue #450."
    # A path is never left in the output.
    assert "/Volumes/x" not in clean_codex_title(abutting)
    # Still closed: a link that is not a SKILL.md target passes through.
    other = "[a link](https://example.test/page)and prose"
    assert clean_codex_title(other) == other


# ── #850 §4.9 — the Conversation Viewer tolerates an undecodable thread ──────
#
# A thread's `cwd`/`git_json` are TEXT, and `sqlite3` raises
# `OperationalError: Could not decode to UTF-8` on any statement that selects
# one through the default factory. `_thread_facts` selected both columns bare
# and `_rollup_fields` called it unconditionally, so opening the affected
# conversation failed — and so did its spawn-child links, its raw export and
# its live-tail stream, the last at stream setup.
#
# The three stored readers (`_stored_browse_facets`, `_stored_browse_page`,
# `_search_title`) never touched the thread at all: they read the persisted
# rollup, and the thread-update trigger advances only the accounting mutation
# ledger, so a rollup materialized before a later corruption keeps its
# attribution on every viewer surface. One frozen set of undecodable
# conversation keys per request, read past any account-scoped TEMP view, is
# what excludes them.

_V850_BAD = b"/synthetic/\xffproject"
_V850_ROOT = "v850-root"
_V850_ROOT_PATH = "/synthetic/v850-root"
_V850_ACCOUNT = "b" * 32
_V850_SHARED_CWD = "/synthetic/v850-shared"
_V850_KEEP_CWD = "/synthetic/v850-keep"
_V850_CHILD_CWD = "/synthetic/v850-child"

#: `(native_thread_id, parent_thread_id, cwd, git_json, corrupt_column, title,
#:  text)` per conversation. `v850-a` and `v850-titled` share one project with
#: `v850-b`, so excluding them is visible in the facet count; `v850-git` holds
#: a valid `cwd` beside an undecodable `git_json` and must KEEP its
#: attribution, because the viewer's attribution is direct-only and the
#: resolver stops at a usable `cwd`.
_V850_CONVERSATIONS = {
    "v850-a": ("native-aa111111", None, _V850_SHARED_CWD, None, "cwd",
               None, "alpha prose"),
    "v850-b": ("native-bb222222", None, _V850_SHARED_CWD, None, None,
               "Healthy conversation", "beta prose"),
    "v850-titled": ("native-tt333333", None, _V850_SHARED_CWD, None, "cwd",
                    "Corrupted titled conversation", "v850searchtoken prose"),
    "v850-git": ("native-gg444444", None, _V850_KEEP_CWD, "{\"repository\":\"r\"}",
                 "git_json", "Git metadata only", "gamma prose"),
    "v850-child": ("native-cc555555", "native-aa111111", _V850_CHILD_CWD, None,
                   None, "Child of the corrupted one", "delta prose"),
    "v850-outline-child": ("native-oc666666", "native-bb222222", _V850_CHILD_CWD,
                           None, None, None, "epsilon prose"),
}


def _v850_corrupt(cache, key, column):
    cache.execute(
        f"UPDATE codex_conversation_threads SET {column} = CAST(? AS TEXT) "
        "WHERE conversation_key = ?", (_V850_BAD, key))
    cache.commit()


def _v850_store(tmp_path, monkeypatch):
    """A conversations store whose rollups were materialized BEFORE corruption.

    That order is the point: a thread corrupted after its rollup exists keeps
    a stale attribution on every stored reader, and no write to the rollup
    repairs it, because the thread-update trigger advances only the accounting
    mutation ledger.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_cache as _cc

    cache = ns["open_cache_db"]()
    conversations = ns["open_conversations_db"]()
    cache.execute(
        "INSERT INTO codex_source_roots (source_root_key, canonical_root_path,"
        " first_seen_utc, last_seen_utc) VALUES (?,?,?,?)",
        (_V850_ROOT, _V850_ROOT_PATH, "2026-01-01T00:00:00+00:00",
         "2026-09-01T00:00:00+00:00"),
    )
    for index, (key, spec) in enumerate(sorted(_V850_CONVERSATIONS.items())):
        native, parent, cwd, git_json, _corrupt, title, text = spec
        cache.execute(
            "INSERT INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id,"
            " root_thread_id, parent_thread_id, source_path, cwd, git_json,"
            " first_seen_utc, last_seen_utc) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, _V850_ROOT, native, native, parent,
             f"{_V850_ROOT_PATH}/{key}.jsonl", cwd, git_json,
             "2026-01-01T00:00:00+00:00", "2026-09-01T00:00:00+00:00"),
        )
        conversations.execute(
            _cc._CODEX_ACCOUNT_MSG_INSERT_SQL,
            (key, _V850_ROOT, f"{_V850_ROOT_PATH}/{key}.jsonl", 1,
             f"2026-09-0{index + 1}T00:00:00+00:00", None, None, "message",
             "message", "response_item", "gpt-5", text, f"digest-{key}",
             len(text), None, None, None, _V850_ACCOUNT),
        )
    cache.commit()
    # The normalized corpus is authoritative only while the contract version is
    # stamped and neither replay marker is armed; the real ingest sets both, and
    # this fixture writes its rows directly.
    conversations.execute(
        "INSERT OR REPLACE INTO cache_meta(key,value) VALUES "
        "('codex_conversation_contract_version', ?)",
        (kern.CODEX_CONVERSATION_CONTRACT_VERSION,),
    )
    conversations.execute(
        "DELETE FROM cache_meta WHERE key IN (?,?)",
        (q.CODEX_CONTRACT_REBUILD_MARKER,
         kern.CODEX_CONVERSATION_REPLAY_FROM_ZERO_KEY),
    )
    conversations.commit()
    _cc._recompute_codex_rollups(
        conversations, sorted(_V850_CONVERSATIONS), advance_render_revision=True)
    # The derived titles are prompt text; pin the ones the assertions read so a
    # NULL title exposes the `_display_chain` fallback the project label owns.
    for key, spec in _V850_CONVERSATIONS.items():
        conversations.execute(
            "UPDATE codex_conversation_rollups SET title = ? "
            "WHERE conversation_key = ?", (spec[5], key))
    # One file touch on the corrupted-but-titled conversation, so the `files`
    # search kind reaches it.
    message_id = conversations.execute(
        "SELECT id FROM codex_conversation_messages WHERE conversation_key = ?",
        ("v850-titled",)).fetchone()[0]
    conversations.execute(
        "INSERT INTO codex_conversation_file_touches "
        "(message_id, conversation_key, source_path, file_path, tool) "
        "VALUES (?,?,?,?,?)",
        (message_id, "v850-titled", f"{_V850_ROOT_PATH}/v850-titled.jsonl",
         "/synthetic/v850-touched-file.txt", "apply_patch"),
    )
    conversations.commit()
    return ns, cache, conversations


@pytest.fixture
def v850_store(tmp_path, monkeypatch):
    ns, cache, conversations = _v850_store(tmp_path, monkeypatch)
    try:
        yield ns, cache, conversations
    finally:
        conversations.close()
        cache.close()


def _v850_project_key(conversations, key):
    row = conversations.execute(
        "SELECT project_key FROM codex_conversation_rollups "
        "WHERE conversation_key = ?", (key,)).fetchone()
    return row[0] if row else None


def test_850_a26_no_viewer_surface_shows_a_later_corrupted_threads_attribution(
    v850_store,
):
    """A26. Every stored reader excluded the corrupted conversations.

    The rollups were materialized while every thread still read, so each
    corrupted conversation carries a real persisted attribution that no write
    repairs. Before this change the facets counted the shared project three
    times, the filtered page returned three rows, the child inherited its
    parent's project label and every search hit carried a stale label.
    """
    _ns, cache, conversations = v850_store
    shared_key = _v850_project_key(conversations, "v850-b")
    assert shared_key is not None
    assert _v850_project_key(conversations, "v850-a") == shared_key, (
        "precondition: the corrupted conversation shares the healthy one's "
        "persisted project, so excluding it is observable in the count")
    for key, spec in _V850_CONVERSATIONS.items():
        if spec[4] == "cwd":
            _v850_corrupt(cache, key, "cwd")

    facets = q.list_codex_conversation_facets(conversations)
    assert facets["status"] == "ok"
    counts = {
        facet["project_key"]: facet["count"]
        for facet in facets["facets"]["projects"]
    }
    assert counts.get(shared_key) == 1, counts
    # The `git_json`-only corruption is NOT a member: the viewer's attribution
    # is direct-only and the resolver stops at the valid `cwd`.
    assert counts.get(_v850_project_key(conversations, "v850-git")) == 1

    page = q.list_codex_conversations(
        conversations, effective_speed="standard", project_key=shared_key)
    assert [row["conversation_key"] for row in page["rows"]] == ["v850-b"]
    assert page["page"]["total"] == 1
    # The corrupted key is not a usable cursor under that filter either: the
    # cursor lookup carries the same exclusion, so the page restarts.
    cursored = q.list_codex_conversations(
        conversations, effective_speed="standard", project_key=shared_key,
        cursor="v850-a")
    assert [row["conversation_key"] for row in cursored["rows"]] == ["v850-b"]

    unfiltered = {
        row["conversation_key"]: row
        for row in q.list_codex_conversations(
            conversations, effective_speed="standard")["rows"]
    }
    assert unfiltered["v850-a"]["project_key"] is None
    assert unfiltered["v850-a"]["project_label"] is None
    assert unfiltered["v850-b"]["project_key"] == shared_key
    assert unfiltered["v850-git"]["project_label"] == "v850-keep"
    # A parent in the set contributes no label to its child's row. `v850-a`
    # carries no title, so its display chain falls through to the label.
    child_parent = unfiltered["v850-child"]["parent"]
    assert child_parent["conversation_key"] == "v850-a"
    assert child_parent["title"] == "native-a", child_parent

    titles = q.search_codex_conversations(
        conversations, "Corrupted titled", kind="title",
        effective_speed="standard")
    assert [hit["project_label"] for hit in titles["hits"]] == [None]
    messages = q.search_codex_conversations(
        conversations, "v850searchtoken", kind="all",
        effective_speed="standard")
    assert messages["hits"]
    assert {hit["project_label"] for hit in messages["hits"]} == {None}
    files = q.search_codex_conversations(
        conversations, "v850-touched-file", kind="files",
        effective_speed="standard")
    assert files["hits"]
    assert {hit["project_label"] for hit in files["hits"]} == {None}


class _StatementCounter:
    """Transparent connection proxy recording statement and bind counts."""

    def __init__(self, conn):
        self._conn = conn
        self.executions = []

    def execute(self, sql, params=()):
        self.executions.append((" ".join(str(sql).split()), len(params)))
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _seed_many_undecodable_stored_rollups(cache, conversations, count):
    """Stale-attributed rows whose raw metadata is now undecodable."""
    project_key = _v850_project_key(conversations, "v850-b")
    for index in range(count):
        key = f"v860-undecodable-{index:03d}"
        native = f"native-v860-{index:03d}"
        cache.execute(
            "INSERT INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id,"
            " root_thread_id, source_path, cwd, git_json, first_seen_utc,"
            " last_seen_utc) VALUES (?,?,?,?,?,?,?,?,?)",
            (key, _V850_ROOT, native, native,
             f"{_V850_ROOT_PATH}/{key}.jsonl", _V850_SHARED_CWD, None,
             "2026-01-01T00:00:00+00:00", "2026-09-20T00:00:00+00:00"),
        )
        conversations.execute(
            "INSERT INTO codex_conversation_rollups "
            "(conversation_key, item_count, started_utc, last_activity_utc,"
            " project_key, project_label, models_json, title, parent_thread_id,"
            " source_root_key) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, 1, "2026-09-20T00:00:00+00:00",
             f"2026-09-20T00:{index:02d}:00+00:00", project_key,
             "v850-shared", '["gpt-5"]', key, None, _V850_ROOT),
        )
        _v850_corrupt(cache, key, "cwd")
    conversations.commit()
    return [f"v860-undecodable-{index:03d}" for index in range(count)]


def test_860_project_filtered_browse_bounds_binds_below_variable_limit(
    v850_store,
):
    """META-854-A: key-set cardinality never becomes host parameters.

    The active limit is deliberately lower than the undecodable population.
    Before Task A the COUNT statement bound every key in ``NOT IN (...)`` and
    failed with ``too many SQL variables`` before any page could be returned.
    """
    _ns, cache, conversations = v850_store
    shared_key = _v850_project_key(conversations, "v850-b")
    baseline = q.list_codex_conversations(
        conversations, effective_speed="standard", project_key=shared_key,
        model="gpt-5", limit=2, cursor="v850-b", selected="v850-b")
    bad_keys = _seed_many_undecodable_stored_rollups(cache, conversations, 17)

    previous_limit = conversations.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
    counted = _StatementCounter(conversations)
    try:
        q.undecodable_codex_conversation_keys(counted)
        counted.executions.clear()
        # #862 I8o: count the request that prices its page. A retained page
        # cost (an unchanged ledger head) skips that read, and the three
        # reads that certify the head are part of every browse.
        q._page_cost_reuse_clear()
        result = q.list_codex_conversations(
            counted, effective_speed="standard", project_key=shared_key,
            model="gpt-5", limit=2, cursor="v850-b", selected="v850-b")
        assert result["rows"] == baseline["rows"]
        assert result["page"] == baseline["page"]
        assert result["selected"] == baseline["selected"]
        assert _without_tier_admission(counted) == 17
        assert max(bound for _sql, bound in counted.executions) == 6

        unfiltered = q.list_codex_conversations(
            conversations, effective_speed="standard", limit=10)
        visible_bad = [
            row for row in unfiltered["rows"]
            if row["conversation_key"] in bad_keys
        ]
        assert visible_bad
        assert all(
            row["project_key"] is None and row["project_label"] is None
            for row in visible_bad
        )
    finally:
        conversations.setlimit(
            sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous_limit)


def _without_tier_admission(counter):
    """One schema lookup, one version read and one 060 marker per page."""
    statements = [sql for sql, _ in counter.executions]
    assert statements.count("PRAGMA database_list") >= 1
    assert statements.count("PRAGMA cache_db.user_version") == 1
    assert sum("060_codex_service_tier" in sql for sql in statements) == 1
    return len(statements) - 3


# ── #850 §4.9 / A22 — the scrub vocabulary survives an undecodable row ───────
#
# The Codex leg of `build_anon_plan_for_sources` scanned
# `SELECT conversation_key, cwd FROM codex_conversation_threads` inside a loop
# whose `except sqlite3.OperationalError: pass` swallowed the decode error MID
# ITERATION, so every `cwd` after the bad row was silently missing from the
# scrub vocabulary of every anonymized Codex export. A fixture whose bad row is
# last cannot show it.

_A22_PATHS = ("/synthetic/a22-first-project", "/synthetic/a22-third-project")


def _a22_seed(cache):
    cache.execute(
        "INSERT INTO codex_source_roots (source_root_key, canonical_root_path,"
        " first_seen_utc, last_seen_utc) VALUES (?,?,?,?)",
        ("a22-root", "/synthetic/a22-root", "2026-01-01T00:00:00+00:00",
         "2026-09-01T00:00:00+00:00"),
    )
    # Insertion order IS rowid order, so the undecodable row is second and two
    # decodable paths straddle it.
    rows = (
        ("a22-first", _A22_PATHS[0]),
        ("a22-bad", None),
        ("a22-third", _A22_PATHS[1]),
    )
    for key, cwd in rows:
        cache.execute(
            "INSERT INTO codex_conversation_threads "
            "(conversation_key, source_root_key, native_thread_id,"
            " root_thread_id, source_path, cwd, git_json, first_seen_utc,"
            " last_seen_utc) VALUES (?,?,?,?,?,?,?,?,?)",
            (key, "a22-root", f"native-{key}", f"native-{key}",
             f"/synthetic/a22/{key}.jsonl", cwd, None,
             "2026-01-01T00:00:00+00:00", "2026-09-01T00:00:00+00:00"),
        )
    cache.execute(
        "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
        "WHERE conversation_key = 'a22-bad'", (_V850_BAD,))
    cache.commit()


# ── #850 §4.9 / M5 — a read FAILURE is not the answer "no undecodable row" ──
#
# Both fail-closed reads answered a `sqlite3.Error` with the healthy value —
# zero undecodable rows, and the empty key set. A locked or malformed cache.db
# therefore let the anonymized export proceed with a short scrub vocabulary,
# and let the viewer publish attribution that the store could no longer
# confirm. Only the ABSENT-table case is a legitimate zero, and that case
# reaches the caller as `resolve_codex_threads_table`'s `RuntimeError`.


class _RaisesOnStatement:
    """A connection proxy whose ``execute`` raises for one statement.

    Everything else is delegated, so the read under test is the only one that
    fails and the caller's other statements behave exactly as they do against
    the real connection.
    """

    def __init__(self, conn, matches, error):
        self._conn = conn
        self._matches = matches
        self._error = error

    def execute(self, sql, *args, **kwargs):
        if self._matches(sql):
            raise self._error
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _is_fail_closed_count_sql(sql: str) -> bool:
    return sql.strip().startswith("SELECT CAST(cwd AS BLOB) AS cwd_blob")


def test_850_fail_closed_count_propagates_a_read_failure(tmp_path, monkeypatch):
    """The planner's fail-closed count must not report zero for a read it
    could not perform. A locked cache.db used to hand `build_anon_plan_for_sources`
    a `SourceAnonPlan` with `undecodable_cwd_rows == 0`, which every caller
    reads as "nothing is undecodable" and proceeds to emit anonymized bytes.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    cache = ns["open_cache_db"]()
    try:
        _a22_seed(cache)
        healthy = lcq.build_anon_plan_for_sources(
            cache, home_dir="/home/a22-user", sources={"codex"})
        assert healthy.undecodable_cwd_rows == 1
        blocked = _RaisesOnStatement(
            cache, _is_fail_closed_count_sql,
            sqlite3.OperationalError("database is locked"))
        with pytest.raises(sqlite3.OperationalError):
            lcq.build_anon_plan_for_sources(
                blocked, home_dir="/home/a22-user", sources={"codex"})
    finally:
        cache.close()


def test_850_fail_closed_count_still_answers_zero_without_the_table(
    tmp_path, monkeypatch,
):
    """The absent-table case stays a legitimate zero: a store with no Codex
    threads table has no undecodable row, so an anonymized Claude export that
    would otherwise have worked is not refused.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    bare = sqlite3.connect(":memory:")
    try:
        result = lcq.build_anon_plan_for_sources(
            bare, home_dir="/home/a22-user", sources={"codex"})
        assert result.undecodable_cwd_rows == 0
    finally:
        bare.close()


def test_850_undecodable_key_set_still_answers_empty_without_the_table(
    tmp_path, monkeypatch,
):
    """The absent-table case stays the empty set, so a reader that would
    otherwise have worked is not failed by a store with no Codex threads."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    bare = sqlite3.connect(":memory:")
    try:
        assert q.undecodable_codex_conversation_keys(bare) == frozenset()
    finally:
        bare.close()


def test_undecodable_key_scan_decodes_only_rows_without_a_cwd(monkeypatch):
    """#862 I8o: every Codex conversation request (browse, detail, outline)
    scans the whole threads table for this set, and fully decoding each of the
    2,791 rows was most of a Codex detail request's kernel at full size. A row
    whose ``cwd`` reads as a non-empty string is never a member (the resolver
    stops at a usable ``cwd``) and an unreadable ``cwd`` always is, so only a
    row with an absent ``cwd`` needs the full decoder; the set must still equal
    the reference predicate over every row (accuracy: a corrupted project
    attribution served, or a healthy one withheld).
    """
    rows = [
        ("readable-cwd", b"/p", None),
        ("readable-cwd-bad-git", b"/p", b"\xff"),
        ("utf8-cwd", "/pr\u00f6j".encode(), b"\xff"),
        ("bad-cwd", b"\xff\xfe", None),
        ("truncated-cwd", b"/ok\xc3", b"{}"),
        ("empty-cwd-bad-git", b"", b"\xff"),
        ("null-cwd-bad-git", None, b"\xff"),
        ("null-both", None, None),
        ("empty-cwd-good-git", b"", b'{"branch":"x"}'),
        ("text-cwd", "/text", None),
        (None, b"\xff", None),
        ("", b"\xff", None),
    ]
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE codex_conversation_threads "
                     "(conversation_key TEXT, cwd, git_json)")
        conn.executemany(
            "INSERT INTO codex_conversation_threads VALUES (?,?,?)", rows)
        reference = frozenset(
            key for key, cwd, git_json in conn.execute(
                "SELECT conversation_key, CAST(cwd AS BLOB), "
                "CAST(git_json AS BLOB) FROM codex_conversation_threads")
            if key and q.codex_metadata_is_malformed(
                q.decode_codex_project_metadata(cwd, git_json), None))
        assert reference == {"bad-cwd", "truncated-cwd", "empty-cwd-bad-git",
                             "null-cwd-bad-git"}
        decoded = []
        real = q.decode_codex_project_metadata
        monkeypatch.setattr(q, "decode_codex_project_metadata",
                            lambda *a: decoded.append(a) or real(*a))
        assert q.undecodable_codex_conversation_keys(conn) == reference
        assert sorted((repr(cwd) for cwd, _git in decoded)) == [
            "None", "None", "b''", "b''"]
    finally:
        conn.close()

# --- #972 T2/T4: rollups converge to the current thread metadata and filesystem


def _rollup_env(tmp_path, monkeypatch):
    from _codex_zstd_fixtures import conversation_records, write_rollout
    from test_codex_bounded_ingest import _auth_json

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    (provider / "auth.json").write_text(_auth_json("acct-a", "a@example.com"))
    rollout = day / ("rollout-2026-07-20T11-00-00-"
                     "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001.jsonl")

    def write(cwd):
        write_rollout(rollout, conversation_records(
            2, session_id="0199aaaa-bbbb-7ccc-8ddd-eeeeffff0a01", label="a",
            cwd=str(cwd)))

    return ns, rollout, write


def _rollup_sync(ns):
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()


def _rollup_pass(ns):
    conn = ns["open_conversations_db"]()
    try:
        return ns["sync_codex_conversations"](conn)
    finally:
        conn.close()


def _rollup_state(ns):
    """(rollup project fields + revision, the store's render revision)."""
    conn = ns["open_conversations_db"]()
    try:
        rollups = conn.execute(
            "SELECT conversation_key, project_key, project_label, render_revision "
            "FROM main.codex_conversation_rollups").fetchall()
        meta = conn.execute("SELECT value FROM cache_meta "
                            "WHERE key='conversation_render_revision'").fetchone()
    finally:
        conn.close()
    assert len(rollups) == 1, rollups
    return rollups[0], None if meta is None else int(meta[0])


def test_rollup_relabels_when_thread_arrives_after_materialization(
        tmp_path, monkeypatch):
    """#972: a rollup materialized before its thread row existed stamped
    `(unassigned)`, which every reader then preferred permanently."""
    ns, rollout, write = _rollup_env(tmp_path, monkeypatch)
    write("/tmp/proj-t2")
    _rollup_pass(ns)                   # the conversation pass before accounting
    (key, _pk, label, _rev), _ = _rollup_state(ns)
    assert label == "(unassigned)"     # precondition: no thread row yet
    _rollup_sync(ns)                   # the thread row arrives in cache.db
    stats = _rollup_pass(ns)
    assert stats.rollups_reattributed == 1
    (key2, project_key, label, revision), meta = _rollup_state(ns)
    assert key2 == key and label == "proj-t2" and project_key is not None
    stats = _rollup_pass(ns)
    assert stats.rollups_reattributed == 0
    assert _rollup_state(ns) == ((key, project_key, label, revision), meta)


def _rollup_rows(ns):
    """Every rollup's (key, project_key, project_label, render_revision)."""
    conn = ns["open_conversations_db"]()
    try:
        return conn.execute(
            "SELECT conversation_key, project_key, project_label, render_revision "
            "FROM main.codex_conversation_rollups ORDER BY conversation_key"
        ).fetchall()
    finally:
        conn.close()


def test_rollup_keeps_its_label_while_cache_threads_are_absent(
        tmp_path, monkeypatch):
    """#972 §5.8 rules 1-2. A removed (or auto-healed) cache.db has no thread
    rows until its re-ingest; a full conversation pass in that window must not
    rewrite a correct stored label to `(unassigned)` (and back after the
    re-sync), which would churn the render revision and show a wrong project."""
    ns, rollout, write = _rollup_env(tmp_path, monkeypatch)
    write("/tmp/proj-r")
    _rollup_sync(ns)
    _rollup_pass(ns)
    settled = _rollup_state(ns)
    assert settled[0][2] == "proj-r"
    for path in sorted(pathlib.Path(str(core.CACHE_DB_PATH)).parent.glob(
            pathlib.Path(str(core.CACHE_DB_PATH)).name + "*")):
        path.unlink()
    fresh = ns["open_cache_db"]()
    try:
        assert fresh.execute(
            "SELECT COUNT(*) FROM codex_conversation_threads").fetchone() == (0,)
    finally:
        fresh.close()
    stats = _rollup_pass(ns)
    assert stats.rollups_reattributed == 0
    assert _rollup_state(ns) == settled
    _rollup_sync(ns)
    stats = _rollup_pass(ns)
    assert stats.rollups_reattributed == 0
    assert _rollup_state(ns) == settled


def _alias_env(tmp_path, monkeypatch, cwds):
    """Two conversations, one per cwd, under one provider root."""
    from _codex_zstd_fixtures import conversation_records, write_rollout
    from test_codex_bounded_ingest import _auth_json

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    (provider / "auth.json").write_text(_auth_json("acct-a", "a@example.com"))
    for index, cwd in enumerate(cwds):
        write_rollout(
            day / (f"rollout-2026-07-20T11-00-0{index}-"
                   f"0199aaaa-bbbb-7ccc-8ddd-eeeeffff000{index + 1}.jsonl"),
            conversation_records(
                2, session_id=f"0199aaaa-bbbb-7ccc-8ddd-eeeeffff0a0{index + 1}",
                label=f"c{index}", cwd=str(cwd)))
    return ns


def _thread_facts(ns):
    """conversation_key -> (source_root_key, cwd, git_json)."""
    cache = ns["open_cache_db"]()
    try:
        return {row[0]: tuple(row[1:]) for row in cache.execute(
            "SELECT conversation_key, source_root_key, cwd, git_json "
            "FROM codex_conversation_threads")}
    finally:
        cache.close()


def test_an_undecodable_unrelated_thread_never_stops_a_repair(
        tmp_path, monkeypatch):
    """#1218. Guards an equality with the replaced point reads: detection now
    reads every thread row in one statement, and one row of a conversation
    with no rollup can make that statement fail. Detects a pass that fails,
    or a drifted rollup left with its wrong project, because of it."""
    ns = _alias_env(tmp_path, monkeypatch, ["/tmp/proj-drift"])
    _rollup_sync(ns)
    _rollup_pass(ns)
    settled = [row[:3] for row in _rollup_rows(ns)]
    conn = ns["open_conversations_db"]()
    try:
        conn.execute("UPDATE codex_conversation_rollups SET "
                     "project_key='stale', project_label='stale'")
        conn.commit()
    finally:
        conn.close()
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "INSERT INTO codex_conversation_threads (conversation_key, "
            "source_root_key, native_thread_id, root_thread_id, source_path, "
            "parent_thread_id) SELECT 'v1.unrelated', source_root_key, "
            "'native-u', 'root-u', '/unrelated.jsonl', CAST(X'80' AS TEXT) "
            "FROM codex_conversation_threads LIMIT 1")
        cache.commit()
        with pytest.raises(sqlite3.OperationalError):
            cache.execute("SELECT parent_thread_id FROM "
                          "codex_conversation_threads").fetchall()
    finally:
        cache.close()
    assert _rollup_pass(ns).rollups_reattributed == 1
    assert [row[:3] for row in _rollup_rows(ns)] == settled


# ── #1037 — the Codex reader header's project label and git branch ───────────
#
# `get_codex_conversation` carried neither field, so the reader header printed
# `— · —` for every Codex conversation while the rail showed its project. The
# detail now carries the rail's `project_label` (same `_rollup_fields`, same
# undecodable-key exclusion) and the branch from the conversation's OWN
# retained `git_json`, with a status the header uses to say `no branch
# recorded` (operator decision O1).

import _lib_codex_metadata as cmeta  # noqa: E402


def _decoded(cwd="/synthetic/x", git_json=None, undecodable=()):
    return cmeta.DecodedCodexProjectMetadata(
        cwd=cwd, git_json=git_json, undecodable_fields=frozenset(undecodable))


@pytest.mark.parametrize("decoded, expected", [
    (None, (None, "unreadable")),                                   # no thread row
    (_decoded(undecodable=("git_json",)), (None, "unreadable")),
    (_decoded(cwd=None, git_json='{"branch":"main"}', undecodable=("cwd",)),
     ("main", "recorded")),                                         # cwd not consulted
    (_decoded(git_json=None), (None, "not_recorded")),
    (_decoded(git_json=""), (None, "not_recorded")),
    (_decoded(git_json="{not json"), (None, "unreadable")),
    (_decoded(git_json='["main"]'), (None, "unreadable")),
    (_decoded(git_json='"main"'), (None, "unreadable")),
    (_decoded(git_json='{"branch":"main"}'), ("main", "recorded")),
    (_decoded(git_json='{"branch":" feat/x "}'), (" feat/x ", "recorded")),
    (_decoded(git_json='{"branch":"   "}'), (None, "not_recorded")),
    (_decoded(git_json='{"branch":""}'), (None, "not_recorded")),
    (_decoded(git_json='{"branch":7}'), (None, "not_recorded")),
    (_decoded(git_json='{"branch":null}'), (None, "not_recorded")),
    (_decoded(git_json='{"commit_hash":"abc","repository_url":"u"}'),
     (None, "not_recorded")),
])
def test_1037_branch_status_table(decoded, expected):
    """Detects a header that shows a wrong or fabricated branch, says `no
    branch recorded` when the stored metadata is unreadable, or hides a
    readable branch behind an undecodable `cwd` (R-P1)."""
    assert cmeta.derive_codex_git_branch(decoded) == expected
