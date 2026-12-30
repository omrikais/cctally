"""#294 S7 — dual-form conversation route layer end-to-end (spec §2 / §6.1).

Boots a real ``DashboardHTTPHandler`` against a fixture cache.db seeded with BOTH
a Codex provider (the ``tests/fixtures/codex-parity/v1`` corpus) and a genuine
Claude session, and drives every conversation route over real HTTP:

- lexical dual-form entity dispatch (v1 Codex + v1 Claude → the neutral envelope;
  bare UUID **and** bare non-UUID ids → the legacy path byte-identical; malformed
  ``v1.*`` → the neutral 404);
- strict ``?source=`` parsing on the three collection routes (blank / duplicate /
  ``all`` / unknown → 400; legacy-only axes with ``source`` present → 400; the
  qualified ``limit`` bounds + malformed-cursor 400s; the facets full rejection set);
- two-page browse pagination over real HTTP for BOTH providers (raw
  conversation-key cursors echo back unmodified);
- the §2.3 status → HTTP transport table (export's markdown leg, payload's 410
  ``gone``, the SSE preflight answered as JSON before any SSE bytes);
- the privacy gate 403 for qualified requests BEFORE any capability answer;
- the Codex payload ``block_key`` selector at the route boundary (disambiguated
  pairs, a call-id-less call whose ``which=output`` is 404, a structural-only
  mutation → 410 ``gone``, the containment guard against a symlink escape);
- Codex export scope rejection; the media capability gate;
- the two anonymization acceptance rows on the ``secret-canary`` fixture plus the
  mixed-database bare-Claude byte-stability regression (§3.6).

The deep payload magnitude/containment KERNEL invariants (1,000,000-char ceiling,
etc.) are proven at the kernel level in ``tests/test_codex_conversation_normalization.py``
(spec §6.2); this file certifies the ROUTE transport of those outcomes.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sys
import threading
import urllib.parse as _u
from http.client import HTTPConnection

import pytest

from conftest import load_script, redirect_paths
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, start, stop

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _lib_conversation_dispatch as disp  # noqa: E402
from tests._provider_token_text import (  # noqa: E402
    assert_export_attribution,
    assert_token_carried,
    assert_tokens_absent,
    per_run_literals,
)

CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"
_MODEL = "claude-opus-4-8"


# ── Claude seed ──────────────────────────────────────────────────────────────


def _claude_lines(sid, *, cwd="/home/u/proj-claude"):
    user = json.dumps({
        "type": "user", "uuid": f"{sid}-h1", "sessionId": sid,
        "timestamp": "2026-06-01T00:00:00.000Z", "cwd": cwd,
        "message": {"role": "user",
                    "content": [{"type": "text",
                                 "text": "synthetic claude prompt about widgets"}]}}) + "\n"
    asst = json.dumps({
        "type": "assistant", "uuid": f"{sid}-a1", "parentUuid": f"{sid}-h1",
        "sessionId": sid, "timestamp": "2026-06-01T00:00:05.000Z", "cwd": cwd,
        "requestId": f"{sid}-r1",
        "message": {"id": f"{sid}-m1", "model": _MODEL, "role": "assistant",
                    "content": [{"type": "text",
                                 "text": "synthetic claude reply about gadgets"}],
                    "usage": {"input_tokens": 10, "output_tokens": 20,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}}}) + "\n"
    return user + asst


# ── handler wiring ───────────────────────────────────────────────────────────


def _make_snapshot(ns):
    DataSnapshot = ns["DataSnapshot"]
    return DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=dt.datetime(2026, 7, 16, 12, 0, tzinfo=dt.timezone.utc),
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[])


def _wire_handler(ns, *, no_sync=False, expose=False, bind="127.0.0.1"):
    import socketserver
    HandlerCls = ns["DashboardHTTPHandler"]
    HandlerCls.snapshot_ref = ns["_SnapshotRef"](_make_snapshot(ns))
    HandlerCls.hub = ns["SSEHub"]()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    HandlerCls.cctally_host = bind
    HandlerCls.cctally_expose_transcripts = expose
    HandlerCls.no_sync = no_sync
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), HandlerCls)
    srv.handle_error = lambda request, client_address: None
    srv._test_thread = start(srv)
    return srv


def _boot(ns, tmp_path, monkeypatch, *, codex_scenarios=("modern-full",),
          claude_sids=("s1",), no_sync=False):
    """Seed a Codex provider + Claude sessions, start a dashboard. Returns
    ``(srv, provider_root, codex_keys, rollouts)`` where ``codex_keys`` maps a
    scenario name → its opaque ``v1.`` conversation key."""
    redirect_paths(ns, monkeypatch, tmp_path)
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))
    provider_root = tmp_path / "provider"
    rollouts = {}
    if codex_scenarios:
        for i, scen in enumerate(codex_scenarios):
            rollout = (provider_root / "sessions" / "2026" / "07"
                       / f"{15 + i:02d}" / f"{scen}.jsonl")
            rollout.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(CORPUS / f"{scen}.jsonl", rollout)
            rollouts[scen] = rollout
        monkeypatch.setenv("CODEX_HOME", str(provider_root))
    for sid in claude_sids:
        proj = tmp_path / ".claude" / "projects" / f"-proj-{sid}"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{sid}.jsonl").write_text(_claude_lines(sid))
    conn = ns["open_cache_db"]()
    codex_keys = {}
    try:
        if codex_scenarios:
            ns["sync_codex_cache"](conn, rebuild=True)
        if claude_sids:
            ns["sync_cache"](conn, rebuild=True)
            import _cctally_cache as _cc
            _cc._recompute_conversation_sessions(conn)
            conn.commit()
        for scen in codex_scenarios:
            row = conn.execute(
                "SELECT conversation_key FROM codex_conversation_threads "
                "WHERE source_path LIKE ?", (f"%/{scen}.jsonl",)).fetchone()
            if row:
                codex_keys[scen] = row[0]
    finally:
        conn.close()
    conversations = ns["open_conversations_db"]()
    try:
        if codex_scenarios:
            ns["sync_codex_conversations"](conversations, rebuild=True)
        if claude_sids:
            ns["sync_claude_conversations"](conversations, rebuild=True)
    finally:
        conversations.close()
    srv = _wire_handler(ns, no_sync=no_sync)
    return srv, provider_root, codex_keys, rollouts


def _claude_key(sid="s1"):
    return disp._mint_claude_conversation_key(sid)


# ── HTTP helpers ─────────────────────────────────────────────────────────────


def _get(port, path, *, host=None):
    c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    if host is None:
        c.request("GET", path)
    else:
        c.putrequest("GET", path, skip_host=True)
        c.putheader("Host", host)
        c.endheaders()
    r = c.getresponse()
    body = r.read()
    status = r.status
    ctype = r.getheader("Content-Type")
    c.close()
    return status, body, ctype


def _get_json(port, path, *, host=None):
    status, body, ctype = _get(port, path, host=host)
    parsed = json.loads(body) if body else None
    return status, parsed, ctype


def _entity_path(key, suffix=""):
    return f"/api/conversation/{_u.quote(key, safe='')}{suffix}"


# ── §2.1 lexical dual-form entity dispatch ───────────────────────────────────


def test_detail_v1_codex_returns_neutral_envelope(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, body, ctype = _get_json(port, _entity_path(keys["modern-full"]))
        assert status == 200
        assert "application/json" in ctype
        assert body["status"] == "ok"
        assert body["conversation_key"] == keys["modern-full"]
        assert "items" in body           # neutral detail shape
    finally:
        stop(srv, srv._test_thread)


def test_malformed_v1_key_is_neutral_404(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, _keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        for suffix in ("", "/outline", "/prompts", "/find"):
            status, body, ctype = _get_json(
                port, _entity_path("v1.not-a-real-key", suffix))
            assert status == 404, suffix
            assert "application/json" in ctype, suffix
            assert body["status"] == "not_found", suffix
    finally:
        stop(srv, srv._test_thread)


# ── §2.3 transport: export markdown leg + scope rejection ────────────────────


def test_export_v1_codex_markdown_leg(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, body, ctype = _get(port, _entity_path(keys["modern-full"], "/export"))
        assert status == 200
        assert "text/markdown" in ctype
        assert body.startswith(b"#")            # markdown, not JSON
    finally:
        stop(srv, srv._test_thread)


# ── §3.4 payload transport (route level) ─────────────────────────────────────


def _codex_tool_blocks(port, key):
    _s, detail, _c = _get_json(port, _entity_path(key))
    blocks = []
    for it in detail["items"]:
        for b in it.get("blocks", []):
            if b.get("kind") == "tool_call":
                blocks.append(b)
    return blocks


def test_payload_v1_codex_disambiguates_pairs(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        key = keys["modern-full"]
        by_call = {b.get("call_id"): b for b in _codex_tool_blocks(port, key)}
        # THREE identified call/output pairs, each addressed by its own block_key.
        for call_id in ("fn-1", "custom-1", "search-1"):
            bk = by_call[call_id]["block_key"]
            s_call, call, _ = _get_json(
                port, _entity_path(key, "/payload")
                + f"?block_key={_u.quote(bk)}&which=call")
            s_out, out, _ = _get_json(
                port, _entity_path(key, "/payload")
                + f"?block_key={_u.quote(bk)}&which=output")
            assert s_call == 200 and call["status"] == "ok" and call["content"]
            assert s_out == 200 and out["status"] == "ok" and out["content"]
        # the call-id-less web_search_call is call-only: which=output → 404.
        ws_bk = by_call[None]["block_key"]
        s_ws, ws, _ = _get_json(
            port, _entity_path(key, "/payload")
            + f"?block_key={_u.quote(ws_bk)}&which=output")
        assert s_ws == 404 and ws["status"] == "not_found"
    finally:
        stop(srv, srv._test_thread)


# ── §3.5 media capability gate ───────────────────────────────────────────────


def test_media_privacy_gate_403_before_capability(tmp_path, monkeypatch):
    """The Host/loopback privacy gate is the first act — a rebinding Host is a 403
    BEFORE any capability answer, even for a Codex media request."""
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        s, _b, _c = _get(
            port, _entity_path(keys["modern-full"], "/media") + "?tool_use_id=x&index=0",
            host="evil.example.com")
        assert s == 403
    finally:
        stop(srv, srv._test_thread)


# ── §2.5 privacy gate before capability for JSON entity routes ───────────────


def test_privacy_gate_403_before_qualified_answer(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        for suffix in ("", "/outline", "/prompts", "/export", "/anon-map"):
            s, _b, _c = _get(
                port, _entity_path(keys["modern-full"], suffix),
                host="rebind.example.com")
            assert s == 403, suffix
    finally:
        stop(srv, srv._test_thread)


# ── §2.2 strict ?source= on collection routes ────────────────────────────────


@pytest.mark.parametrize("source", ["codex"])
def test_browse_reuses_an_unchanged_store_and_rereads_a_changed_one(
        tmp_path, monkeypatch, source):
    """#862 I8g: the browser re-requests page 1 of each rail on every change
    signal, and each request re-read every retained conversation (808 ms of
    CPU per Codex request at full size). A request against stores unchanged
    since an earlier one must reuse that read; a request after any commit, or
    against a store modified too recently to certify, must read again and
    answer exactly what an unreused read answers (accuracy: a stale rail)."""
    ns = load_script()
    srv, _root, _keys, _r = _boot(ns, tmp_path, monkeypatch,
                                  claude_sids=("s1", "s2"))
    dc = ns["_load_sibling"]("_cctally_dashboard_conversation")
    dmod = ns["_load_sibling"]("_lib_conversation_dispatch")
    reads = []
    if source == "codex":
        real = dmod.q.list_codex_conversations
        monkeypatch.setattr(dmod.q, "list_codex_conversations",
                            lambda *a, **k: reads.append(1) or real(*a, **k))
    else:
        real = dmod._all_claude_conversations
        monkeypatch.setattr(dmod, "_all_claude_conversations",
                            lambda *a, **k: reads.append(1) or real(*a, **k))
    getattr(dc, "_browse_reuse_clear", lambda: None)()
    path = f"/api/conversations?source={source}&limit=50"
    try:
        port = srv.server_address[1]
        # The stores were written just now: not certifiable, never reused.
        first = _get(port, path)
        assert _get(port, path) == first
        assert len(reads) == 2
        monkeypatch.setattr(dc, "_BROWSE_REUSE_SETTLE_NS", 0, raising=False)
        reads.clear()
        settled = _get(port, path)
        assert _get(port, path) == settled == first
        assert len(reads) == 1, "an unchanged store was read again"
        # Any commit is a different store: read again, equal to a fresh read.
        proj = tmp_path / ".claude" / "projects" / "-proj-s3"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "s3.jsonl").write_text(_claude_lines("s3"))
        conn = ns["open_cache_db"]()
        try:
            ns["sync_cache"](conn)
        finally:
            conn.close()
        conversations = ns["open_conversations_db"]()
        try:
            ns["sync_claude_conversations"](conversations)
        finally:
            conversations.close()
        reads.clear()
        changed = _get(port, path)
        assert len(reads) == 1, "a changed store was answered from reuse"
        dc._browse_reuse_clear()
        assert _get(port, path) == changed
        if source == "claude":
            assert changed != first
    finally:
        stop(srv, srv._test_thread)


def test_account_qualifier_reaches_collection_and_entity_queries(
        tmp_path, monkeypatch):
    """#347 route proof: fresh fixtures are stably unattributed, so an explicit
    account qualifier must preserve their browse/search/detail visibility. The
    cross-account exclusion itself is pinned by test_conversation_account_dimension.
    """
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        s, browse, _c = _get_json(
            port, "/api/conversations?source=codex&account=unattributed"
        )
        assert s == 200
        assert browse["status"] == "ok"
        assert [row["conversation_key"] for row in browse["rows"]] == [
            keys["modern-full"]
        ]

        s, search, _c = _get_json(
            port,
            "/api/conversation/search?source=codex&account=unattributed&q=Synthetic",
        )
        assert s == 200
        assert search["status"] == "ok"
        assert search["total"] > 0

        s, detail, _c = _get_json(
            port,
            _entity_path(keys["modern-full"]) + "?account=unattributed",
        )
        assert s == 200
        assert detail["status"] == "ok"
    finally:
        stop(srv, srv._test_thread)


def test_account_scoped_browse_keeps_unscoped_codex_project_identity(
        tmp_path, monkeypatch):
    """#497 HTTP regression: account focus partitions leaves, not projects."""
    ns = load_script()
    srv, _root, keys, _r = _boot(
        ns, tmp_path, monkeypatch,
        codex_scenarios=("modern-full", "secret-canary"),
        claude_sids=(),
    )
    account_a = "a" * 32
    account_b = "b" * 32
    assignments = {
        keys["modern-full"]: account_a,
        keys["secret-canary"]: account_b,
    }
    conversations = ns["open_conversations_db"]()
    try:
        for conversation_key, account_key in assignments.items():
            conversations.execute(
                "UPDATE codex_conversation_messages SET account_key=? "
                "WHERE conversation_key=?",
                (account_key, conversation_key),
            )
        conversations.commit()
    finally:
        conversations.close()
    accounting = ns["open_cache_db"]()
    try:
        for conversation_key, account_key in assignments.items():
            accounting.execute(
                "UPDATE codex_session_entries SET account_key=? "
                "WHERE conversation_key=?",
                (account_key, conversation_key),
            )
        accounting.commit()
    finally:
        accounting.close()

    try:
        port = srv.server_address[1]
        status, merged, _ctype = _get_json(
            port, "/api/conversations?source=codex"
        )
        assert status == 200
        merged_projects = {
            row["conversation_key"]: (row["project_key"], row["project_label"])
            for row in merged["rows"]
        }

        for conversation_key, account_key in assignments.items():
            status, scoped, _ctype = _get_json(
                port,
                "/api/conversations?source=codex&account=" + account_key,
            )
            assert status == 200
            assert [row["conversation_key"] for row in scoped["rows"]] == [
                conversation_key
            ]
            assert (
                scoped["rows"][0]["project_key"],
                scoped["rows"][0]["project_label"],
            ) == merged_projects[conversation_key]
            status, facets, _ctype = _get_json(
                port,
                "/api/conversations/facets?source=codex&account=" + account_key,
            )
            assert status == 200
            assert facets["facets"]["projects"] == [{
                "project_key": merged_projects[conversation_key][0],
                "project_label": merged_projects[conversation_key][1],
                "count": 1,
            }]
    finally:
        stop(srv, srv._test_thread)


# ── §6.1 two-page browse pagination over real HTTP (both providers) ──────────


def _browse_page(port, source, cursor=None):
    path = f"/api/conversations?source={source}&limit=1"
    if cursor is not None:
        path += "&cursor=" + _u.quote(cursor, safe="")
    s, body, _c = _get_json(port, path)
    assert s == 200
    return body


def test_browse_two_page_codex_cursor_echoes(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, _keys, _r = _boot(
        ns, tmp_path, monkeypatch,
        codex_scenarios=("modern-full", "nested-parent"), claude_sids=())
    try:
        port = srv.server_address[1]
        p1 = _browse_page(port, "codex")
        assert len(p1["rows"]) == 1
        cursor = p1["page"]["cursor"]
        assert cursor and cursor.startswith("v1.")       # raw conversation key
        p2 = _browse_page(port, "codex", cursor)
        assert len(p2["rows"]) == 1
        assert p1["rows"][0]["conversation_key"] != p2["rows"][0]["conversation_key"]
    finally:
        stop(srv, srv._test_thread)


# ── §4.3 search cursor round-trip over real HTTP (base64url external form) ────


def test_search_cursor_roundtrip_over_http(tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, _keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        s, p1, _c = _get_json(
            port, "/api/conversation/search?source=codex&q=Synthetic&limit=1")
        assert s == 200 and p1["status"] == "ok"
        # The modern-full slice carries several 'Synthetic…' items (distinct
        # item_keys), so 'Synthetic' at limit=1 MUST yield a second page. Fail
        # loudly if the corpus ever thins below that guarantee.
        assert p1["total"] >= 2, p1["total"]
        cursor = p1["page"]["cursor"]
        assert cursor is not None
        # The external cursor is base64url over the kernel cursor — the raw NUL
        # separator never leaks into the wire form.
        assert "\x00" not in cursor
        s2, p2, _c = _get_json(
            port, "/api/conversation/search?source=codex&q=Synthetic&limit=1"
            "&cursor=" + _u.quote(cursor, safe=""))
        assert s2 == 200 and p2["status"] == "ok"
        first = p1["hits"][0]
        second = p2["hits"][0]
        assert (first["conversation_key"], first["item_key"]) != \
               (second["conversation_key"], second["item_key"])
    finally:
        stop(srv, srv._test_thread)


# ── §3.6 anonymization + mixed-database byte stability (route level) ─────────


def test_anon_map_v1_codex_includes_roots_and_scrubs(tmp_path, monkeypatch):
    """The qualified anon-map serves a plan whose wire form scrubs the Codex
    provider root — the codex-anon-plan-includes-roots acceptance row."""
    ns = load_script()
    srv, _root, keys, _r = _boot(
        ns, tmp_path, monkeypatch, codex_scenarios=("root-a-collision",),
        claude_sids=())
    try:
        port = srv.server_address[1]
        key = keys["root-a-collision"]
        s, wire, ctype = _get_json(port, _entity_path(key, "/anon-map"))
        assert s == 200 and "application/json" in ctype
        # The wire plan must carry a replacement keyed on the observed Codex root.
        flat = json.dumps(wire)
        assert "/synthetic/root-a/project-red" in flat or "project-red" in flat
    finally:
        stop(srv, srv._test_thread)


def test_scoped_claude_anon_map_excludes_other_account_file_path(
        tmp_path, monkeypatch):
    ns = load_script()
    srv, _root, _keys, _r = _boot(
        ns, tmp_path, monkeypatch, codex_scenarios=(),
        claude_sids=("s1", "s2"),
    )
    account_a = "a" * 32
    account_b = "b" * 32
    conversations = ns["open_conversations_db"]()
    try:
        conversations.execute(
            "UPDATE conversation_messages SET account_key=? WHERE session_id='s1'",
            (account_a,),
        )
        conversations.execute(
            "UPDATE conversation_messages SET account_key=? WHERE session_id='s2'",
            (account_b,),
        )
        conversations.commit()
    finally:
        conversations.close()
    accounting = ns["open_cache_db"]()
    try:
        accounting.execute(
            "UPDATE session_files SET project_path=?,account_key=? "
            "WHERE session_id='s2'",
            ("/Users/bravo/private-project", account_b),
        )
        accounting.commit()
    finally:
        accounting.close()
    try:
        port = srv.server_address[1]
        path = _entity_path(_claude_key("s1"), "/anon-map")
        s, wire, ctype = _get_json(
            port, path + f"?account={account_a}"
        )
        assert s == 200 and "application/json" in ctype
        assert "/Users/bravo/private-project" not in json.dumps(wire)
    finally:
        stop(srv, srv._test_thread)


def test_scoped_codex_anonymization_refuses_ambiguous_thread_cwd(
        tmp_path, monkeypatch):
    """A surviving B row does not prove a conversation-level CWD is B-owned."""
    ns = load_script()
    srv, _root, keys, _r = _boot(
        ns, tmp_path, monkeypatch, codex_scenarios=("modern-full",),
        claude_sids=())
    account_a = "a" * 32
    account_b = "b" * 32
    alice_path = "/Users/alice/account-a-project"
    conversations = ns["open_conversations_db"]()
    try:
        key = keys["modern-full"]
        conversations.execute(
            "UPDATE codex_conversation_messages SET account_key=?",
            (account_b,),
        )
        conversations.execute(
            "UPDATE codex_conversation_events SET account_key=?",
            (account_a,),
        )
        conversations.commit()
    finally:
        conversations.close()
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "UPDATE codex_conversation_threads SET cwd=? "
            "WHERE conversation_key=?", (alice_path, key),
        )
        cache.commit()
    finally:
        cache.close()
    try:
        port = srv.server_address[1]
        for suffix in ("/export?anonymize=1", "/anon-map"):
            separator = "&" if "?" in suffix else "?"
            path = _entity_path(key, suffix) + f"{separator}account={account_b}"
            if suffix.startswith("/export"):
                status, raw_body, content_type = _get(port, path)
                body = json.loads(raw_body) if raw_body.startswith(b"{") else None
            else:
                status, body, content_type = _get_json(port, path)
            assert status == 409, (suffix, status, body)
            assert "application/json" in content_type
            assert body["status"] == "anonymization_unavailable"
            assert body["ambiguous_cwd_rows"] == 2  # CWD + provider root
            assert body["reason"] == "ambiguous_account_provenance"
            assert "undecodable_cwd_rows" not in body
            assert "markdown" not in body
            assert "tokens" not in body
    finally:
        stop(srv, srv._test_thread)


def test_scoped_codex_anonymization_uses_only_proven_account_paths(
        tmp_path, monkeypatch):
    """A proven A path is scrubbed while B's root never reaches A's map."""
    ns = load_script()
    srv, _root, keys, _r = _boot(
        ns, tmp_path, monkeypatch,
        codex_scenarios=("modern-full",),
        claude_sids=())
    account_a = "a" * 32
    account_b = "b" * 32
    key_a = keys["modern-full"]
    alice_path = "/Users/alice/account-a-project"
    bravo_path = "/Users/bravo/account-b-project"
    conversations = ns["open_conversations_db"]()
    try:
        conversations.execute(
            "UPDATE codex_conversation_messages SET account_key=? "
            "WHERE conversation_key=?", (account_a, key_a),
        )
        conversations.execute(
            "UPDATE codex_conversation_messages SET account_key=? "
            "WHERE id=(SELECT MAX(id) FROM codex_conversation_messages "
            "WHERE conversation_key=?)", (account_b, key_a),
        )
        conversations.execute(
            "UPDATE codex_conversation_events SET account_key=?",
            (account_a,),
        )
        source_root_key = conversations.execute(
            "SELECT source_root_key FROM codex_conversation_events "
            "WHERE conversation_key=? LIMIT 1", (key_a,),
        ).fetchone()[0]
        conversations.execute(
            "INSERT INTO codex_conversation_events "
            "(source_path,line_offset,source_root_key,conversation_key,"
            "native_thread_id,root_thread_id,record_type,payload_json,account_key) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("account-a.jsonl", 0, source_root_key, key_a, "a-thread",
             "a-thread", "session_meta",
             json.dumps({"type": "session_meta", "payload": {
                 "cwd": alice_path,
             }}), account_a),
        )
        conversations.execute(
            "INSERT INTO codex_conversation_events "
            "(source_path,line_offset,source_root_key,conversation_key,"
            "native_thread_id,root_thread_id,record_type,payload_json,account_key) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("foreign.jsonl", 0, "foreign-root", "v1.foreign", "foreign",
             "foreign", "session_meta",
             json.dumps({"type": "session_meta", "payload": {
                 "cwd": bravo_path,
             }}), account_b),
        )
        conversations.execute(
            "UPDATE codex_conversation_messages SET text=? "
            "WHERE id=(SELECT MIN(id) FROM codex_conversation_messages "
            "WHERE conversation_key=? AND account_key=?)",
            (f"A says {alice_path}", key_a, account_a),
        )
        conversations.commit()
    finally:
        conversations.close()
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "UPDATE codex_conversation_threads SET cwd=? "
            "WHERE conversation_key=?", (alice_path, key_a),
        )
        cache.execute(
            "UPDATE codex_source_roots SET canonical_root_path=? "
            "WHERE source_root_key=(SELECT source_root_key FROM "
            "codex_conversation_threads WHERE conversation_key=?)",
            ("/Users/alice/provider-root", key_a),
        )
        cache.execute(
            "INSERT INTO codex_source_roots "
            "(source_root_key,canonical_root_path,first_seen_utc,last_seen_utc) "
            "VALUES(?,?,?,?)",
            ("foreign-root", "/Users/bravo/provider-root",
             "2026-08-04T00:00:00Z", "2026-08-04T00:00:00Z"),
        )
        cache.commit()
    finally:
        cache.close()
    try:
        port = srv.server_address[1]
        status, wire, _ctype = _get_json(
            port, _entity_path(key_a, "/anon-map")
            + f"?account={account_a}")
        assert status == 200, wire
        flat = json.dumps(wire)
        assert alice_path in flat
        assert "/Users/alice/provider-root" in flat
        assert bravo_path not in flat
        assert "/Users/bravo/provider-root" not in flat

        status, body, _ctype = _get(
            port, _entity_path(key_a, "/export")
            + f"?anonymize=1&account={account_a}")
        assert status == 200
        assert alice_path.encode() not in body
        assert bravo_path.encode() not in body
        assert b"A says" in body
    finally:
        stop(srv, srv._test_thread)


def test_anon_privacy_gate_secret_canary(tmp_path, monkeypatch):
    """The anonymization privacy gate — a qualified export of the secret-canary
    scrubs the documented secret patterns end to end (the
    codex-anonymization-privacy-gate row). The secret-canary rollout now carries a
    real turned conversation (§294 S7 F1), so this is an honest route-level proof:
    resolve the v1 key, GET /export?anonymize=1, assert every canary token is
    absent while the surrounding prose survives, then assert the raw leg still
    carries the tokens (non-vacuity)."""
    ns = load_script()
    srv, _root, keys, _r = _boot(
        ns, tmp_path, monkeypatch, codex_scenarios=("secret-canary",),
        claude_sids=())
    try:
        port = srv.server_address[1]
        key = keys["secret-canary"]        # secret-canary normalizes to one thread
        # Anonymized export: every canary token scrubbed; surrounding text survives.
        s_anon, anon_body, _c = _get(
            port, _entity_path(key, "/export") + "?anonymize=1")
        assert s_anon == 200
        assert b"sk-fixture-not-a-secret" not in anon_body      # api-key shape
        assert b"Bearer fixture-token" not in anon_body         # bearer token shape
        assert b"/synthetic/root-a/project-red" not in anon_body  # provider root
        assert b"project-red" not in anon_body                    # project label
        assert b"Canary widget configuration prompt" in anon_body  # prose survives
        # Raw export (no anonymize): the same tokens ARE present — proving the
        # anonymized assertions above are non-vacuous.
        s_raw, raw_body, _c = _get(port, _entity_path(key, "/export"))
        assert s_raw == 200
        assert b"sk-fixture-not-a-secret" in raw_body
        assert b"Bearer fixture-token" in raw_body
        assert b"Canary widget configuration prompt" in raw_body
    finally:
        stop(srv, srv._test_thread)


def test_mixed_db_bare_claude_export_bytes_unchanged(tmp_path, monkeypatch):
    """Codex rows present must NOT change bare-Claude anonymized export bytes
    (the §3.6 mixed-database regression, at the route boundary)."""
    ns_a = load_script()
    srv_a, _r, _k, _ro = _boot(ns_a, tmp_path / "a", monkeypatch,
                               codex_scenarios=(), claude_sids=("s1",))
    try:
        port = srv_a.server_address[1]
        s, bytes_claude_only, _c = _get(
            port, _entity_path("s1", "/export") + "?anonymize=1")
        assert s == 200
    finally:
        stop(srv_a, srv_a._test_thread)

    ns_b = load_script()
    srv_b, _r, _k, _ro = _boot(ns_b, tmp_path / "b", monkeypatch,
                               codex_scenarios=("modern-full", "root-a-collision"),
                               claude_sids=("s1",))
    try:
        port = srv_b.server_address[1]
        s, bytes_mixed, _c = _get(
            port, _entity_path("s1", "/export") + "?anonymize=1")
        assert s == 200
    finally:
        stop(srv_b, srv_b._test_thread)

    assert bytes_claude_only == bytes_mixed


# ── #463 S1 — Phase C hydration is a hard failure, and the route reports it ───


def test_page_hydration_miss_raises_and_the_route_answers_500(tmp_path, monkeypatch):
    """Phase C raises instead of degrading, and the raise reaches the client as a
    500 rather than an unhandled traceback.

    The narrow index pass and the wide hydrating read select from the SAME table
    on the same conversation key, so a position present in one and absent from
    the other means the two reads disagree. Degrading to the narrow row would
    render an EMPTY block, because the narrow row carries no ``text`` — a silent
    wrong answer. Raising converts that into a loud one, and this test pins both
    the message (it must name the count and the first missing positions, so an
    operator can act on it) and the transport.
    """
    import pytest

    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch, claude_sids=())
    key = keys["modern-full"]
    q = ns["_load_sibling"]("_lib_codex_conversation_query")
    real_load = q._load_rows_at_positions
    dropped = {}

    def _drop_one(conn, conversation_key, positions):
        hydrated = real_load(conn, conversation_key, positions)
        if hydrated:
            victim = sorted(hydrated)[0]
            dropped["position"] = victim
            hydrated.pop(victim)
        return hydrated

    monkeypatch.setattr(q, "_load_rows_at_positions", _drop_one)
    try:
        conn = ns["open_conversations_db"]()
        try:
            with pytest.raises(RuntimeError) as excinfo:
                q.get_codex_conversation(conn, key, effective_speed="standard")
        finally:
            conn.close()
        message = str(excinfo.value)
        # The count of misses, not just "something went wrong".
        assert "missed 1 of " in message, message
        # The first missing positions, so the miss is locatable.
        assert "first missing positions:" in message, message
        assert repr(dropped["position"][0]) in message, message

        # The same failure over real HTTP: a 500, with a body, not a traceback.
        port = srv.server_address[1]
        status, body, ctype = _get(port, _entity_path(key))
        assert status == 500, (status, body)
        assert "application/json" in (ctype or ""), ctype
        assert json.loads(body).get("error"), body
    finally:
        stop(srv, srv._test_thread)


# ── #463 S3 — the export path is insensitive to the read-time enrichment ─────


def _raw_string_lines(rollout_path):
    """Every LINE of every string the retained rollout holds, as a set.

    Used to attribute a token in a rendered surface: a line that is a member of
    this set was rendered verbatim from provider bytes, while a line that is not
    was composed by a decoder.

    Line MEMBERSHIP, not substring containment against a joined blob: a derived
    line consisting of nothing but the bare integer `70001` is a substring of
    almost any blob carrying the token, so a containment test would attribute a
    decoder's own output to the provider and pass while the property failed.
    """
    parts = []

    def walk(value):
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                parts.append(str(key))
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for line in rollout_path.read_text().splitlines():
        if line.strip():
            walk(json.loads(line))
    return {segment.strip()
            for part in parts for segment in part.splitlines()
            if segment.strip()}


# ── #463 S3 §6.5 — the privacy gate over the tool-legibility surfaces ────────


# Every provider session id the tool-legibility rollout holds. Named once so a
# new session added to the fixture cannot quietly escape the leak assertions.
_S3_PROVIDER_SESSION_IDS = ("70001", "70002", "70003", "70004")


_S3_ROUTE_ABSENT = ("card", "session_index", "payload_card", "anon_plan")


def _collect_s3_route_surfaces(port, key):
    """Boundary label -> served texts of the tool-legibility conversation.

    Asserts the structural non-vacuity facts on the way: every route answers,
    cards were examined, the session index publishes ordinal 1, every
    write_stdin payload card is a `session_ref` (the `s3-fc-stdin-a` one with
    ref "1"), and the anon-map plan offers tokens.
    """
    s, detail, _c = _get_json(port, _entity_path(key, ""))
    assert s == 200 and detail["status"] == "ok"
    assert detail["session_index"]["sessions"]["1"]["ordinal"] == 1
    cards, args, stdin_blocks = [], [], []
    for item in detail["items"]:
        for block in item["blocks"]:
            block_detail = block.get("detail") or {}
            if block_detail.get("name") == "write_stdin":
                stdin_blocks.append(block)
            args.append(block_detail.get("args") or "")
            for card in (block_detail.get("card"),
                         ((block.get("output") or {}).get("detail") or {}).get("card")):
                if card is not None:
                    cards.append(json.dumps(card))
    assert cards
    assert any(b.get("call_id") == "s3-fc-stdin-a" for b in stdin_blocks)
    payload_cards, payload_content = [], []
    for block in stdin_blocks:
        s_pay, payload, _c = _get_json(
            port, _entity_path(key, "/payload")
            + f"?block_key={_u.quote(block['block_key'])}&which=call")
        assert s_pay == 200 and payload["status"] == "ok"
        assert payload["card"]["type"] == "session_ref"
        if block.get("call_id") == "s3-fc-stdin-a":
            assert payload["card"]["ref"] == "1"
        payload_cards.append(json.dumps(payload["card"]))
        payload_content.append(payload["content"])
    s_map, plan, _c = _get_json(port, _entity_path(key, "/anon-map"))
    assert s_map == 200 and plan["tokens"]
    s_exp, exported, _c = _get(port, _entity_path(key, "/export") + "?anonymize=1")
    assert s_exp == 200
    return {
        "card": cards,
        "session_index": [json.dumps(detail["session_index"])],
        "payload_card": payload_cards,
        "anon_plan": [json.dumps(plan)],
        "args": args,
        "payload_content": payload_content,
        "export": exported.decode(),
    }


def _s3_route_surfaces(tmp_path, monkeypatch):
    """Boot the tool-legibility conversation and collect its served texts,
    with the per-run literals of the HOME the product itself reads."""
    ns = load_script()
    srv, _root, keys, _r = _boot(
        ns, tmp_path, monkeypatch, codex_scenarios=("tool-legibility",),
        claude_sids=())
    try:
        surfaces = _collect_s3_route_surfaces(
            srv.server_address[1], keys["tool-legibility"])
    finally:
        stop(srv, srv._test_thread)
    return surfaces, per_run_literals(os.path.expanduser("~"))


def _check_s3_route_surfaces(surfaces, raw_lines, per_run):
    """The S3 route privacy oracle over collected texts (spec §5).

    ABSENT: every S3-derived surface — the cards, the session index, the
    payload readback card and the anon-map plan.

    Boundary 1 — `detail.args` is the pre-existing generic disclosure and is
    stored at ingest, so rewriting it would break the read-time-only rule; it
    still shows the provider's own argument JSON verbatim.

    Boundary 2 — the payload readback serves the raw re-read record, which is
    the route's entire purpose, so every readback `content` still carries it.

    Boundary 3 — an anonymized export, which is a DIFFERENT code path from the
    anon map: the export body is scrubbed server-side, while per-card copy is
    scrubbed client-side through the plan, so a test of one is not a test of
    the other. The export renders provider bytes verbatim and is byte-frozen,
    so the token survives there — in the raw `exec` program source, in a
    retained output's harness preamble and in the raw `write_stdin` arguments.
    What is asserted is that every export line carrying it is provider bytes,
    which no S3-derived field can produce (spec §4.3 of #463 S3: a short
    integer cannot be scrubbed).
    """
    for label in _S3_ROUTE_ABSENT + ("args", "payload_content", "export"):
        # A surface of only empty strings would make its arm pass vacuously.
        assert any(surfaces.get(label) or ()), f"missing surface {label}"
    for label in _S3_ROUTE_ABSENT:
        assert_tokens_absent(surfaces[label], _S3_PROVIDER_SESSION_IDS, label, per_run)
    assert_token_carried(surfaces["args"], _S3_PROVIDER_SESSION_IDS, "args", per_run)
    assert_token_carried(surfaces["payload_content"], _S3_PROVIDER_SESSION_IDS,
                         "payload_content", per_run, each=True)
    assert_export_attribution(surfaces["export"], raw_lines,
                              _S3_PROVIDER_SESSION_IDS, per_run)


def _s3_raw_lines():
    return _raw_string_lines(CORPUS / "tool-legibility.jsonl")


def test_s3_no_raw_session_id_reaches_any_served_route(tmp_path, monkeypatch):
    """Spec §4.3 / §6.5, at the ROUTE boundary.

    The provider's own `session_id` (70001, 70002) is present in the underlying
    rollout arguments and in the harness preamble of a retained output. The
    reader is served a conversation-local ordinal instead, so the token must be
    ABSENT from the detail envelope, the anon-map plan and an anonymized
    export — not scrubbed, absent. It cannot be scrubbed: these are short
    integers, and a rule that replaced a bare `70001` would corrupt arbitrary
    text elsewhere in the conversation.

    THREE boundaries are recorded (wire contract §8), and this test asserts each
    of them positively rather than leaving it implied: `detail.args` is the
    pre-existing generic disclosure, the payload readback's `content` is the raw
    re-read record, and the byte-frozen export renders provider prose verbatim.
    Each is asserted to still carry the token, because a boundary that silently
    stopped carrying it would mean the recorded rule no longer describes the
    code. What is asserted as ABSENT is every S3-derived surface: the cards, the
    session index and the anon plan.

    #887: the searches are digest-aware — a token inside a recognized opaque
    key or the test's own per-run path is not a leak — through the shared
    matcher in tests/_provider_token_text.py.
    """
    surfaces, per_run = _s3_route_surfaces(tmp_path, monkeypatch)
    _check_s3_route_surfaces(surfaces, _s3_raw_lines(), per_run)


_S3_ALL_TOKENS_HEX = "".join(_S3_PROVIDER_SESSION_IDS)   # 20 decimal (hex) digits


def test_s3_patch_card_paths_are_covered_by_the_anon_plan(tmp_path, monkeypatch):
    """Spec §4.3 / §6.5 — patch file paths are surfaced as STRUCTURED card
    fields rather than inside a raw blob, but they are the same token class the
    plan already draws from authoritative roots, so no new anon source is
    required. This asserts that: every path the patch event card publishes is a
    token the served plan can scrub, and applying the plan removes it.
    """
    ns = load_script()
    srv, _root, keys, _r = _boot(
        ns, tmp_path, monkeypatch, codex_scenarios=("tool-legibility",),
        claude_sids=())
    try:
        port = srv.server_address[1]
        key = keys["tool-legibility"]
        s, detail, _c = _get_json(port, _entity_path(key, ""))
        assert s == 200
        paths = [f["path"]
                 for item in detail["items"] for block in item["blocks"]
                 for f in (((block.get("detail") or {}).get("card") or {}).get("files") or [])
                 if f.get("path")]
        # Non-vacuity: the dict-shaped patch event really did decode per file.
        assert any(p.startswith("/synthetic/root-a/project-red") for p in paths), paths

        s_map, plan, _c = _get_json(port, _entity_path(key, "/anon-map"))
        assert s_map == 200
        tokens = {t["text"]: t["replacement"] for t in plan["tokens"]}
        for path in paths:
            if not path.startswith("/synthetic/"):
                continue
            # The plan scrubs by longest-token replacement over known roots, so
            # the covering token is a prefix of the card path.
            assert any(path.startswith(token) for token in tokens), (path, sorted(tokens))
    finally:
        stop(srv, srv._test_thread)


# ── #850 §4.9 — the two anonymized routes fail closed (A24, A25) ────────────

_A850_BAD = b"/synthetic/\xffproject"
_A850_ACCOUNT = "c" * 32
_A850_REFUSAL = {
    "status": "anonymization_unavailable",
    "undecodable_cwd_rows": 1,
    "remedy": "cctally cache-sync --source codex --rebuild",
}


def _a850_corrupt(ns, conversation_key):
    """Make the thread's `cwd` undecodable and give the rows one owner.

    The account stamp is what keeps the scoped arms non-vacuous: an
    account-scoped request whose conversation is filtered out answers 404 for
    a reason that has nothing to do with the refusal under test.
    """
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
            "WHERE conversation_key = ?", (_A850_BAD, conversation_key))
        cache.commit()
    finally:
        cache.close()
    conversations = ns["open_conversations_db"]()
    try:
        conversations.execute(
            "UPDATE codex_conversation_messages SET account_key = ?",
            (_A850_ACCOUNT,))
        conversations.commit()
    finally:
        conversations.close()


def test_850_a24_both_anonymized_routes_refuse_with_the_typed_status(
    tmp_path, monkeypatch,
):
    """A24. `/export?anonymize=1` and `/anon-map` answer 409 with the typed
    body, scoped and unscoped; the raw export and the Claude key are
    untouched. All four refusal arms fail today: the planner swallows the
    decode error and hands back a plan whose vocabulary is silently short."""
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        codex_key = keys["modern-full"]
        _a850_corrupt(ns, codex_key)
        for suffix in ("/export?anonymize=1", "/anon-map"):
            for account in ("", f"&account={_A850_ACCOUNT}"
                            if "?" in suffix else f"?account={_A850_ACCOUNT}"):
                path = _entity_path(codex_key, suffix) + account
                status, body, _ctype = _get_json(port, path)
                assert status == 409, (path, status, body)
                assert body == _A850_REFUSAL, (path, body)

        status, body, ctype = _get(port, _entity_path(codex_key, "/export"))
        assert status == 200 and b"#" in body
        assert "text/markdown" in ctype

        claude = _claude_key("s1")
        status, _body, _ctype = _get(
            port, _entity_path(claude, "/export?anonymize=1"))
        assert status == 200
        status, body, _ctype = _get_json(port, _entity_path(claude, "/anon-map"))
        assert status == 200 and body is not None
    finally:
        stop(srv, srv._test_thread)


def test_850_both_anonymized_routes_refuse_when_the_count_read_fails(
    tmp_path, monkeypatch,
):
    """M5 is fail-closed on BOTH routes. The planner's count answered a
    `sqlite3.Error` with zero, so `/export?anonymize=1` handed back a
    transcript and `/anon-map` handed back a token map, each built from a scrub
    vocabulary the store had never established. Neither may emit anything now:
    the error reaches `_run_conversation_query`'s handler and is answered as a
    typed JSON error on a non-2xx status.
    """
    ns = load_script()
    srv, _root, keys, _r = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        codex_key = keys["modern-full"]
        # The raw-table reference is resolved at call time; pointing it at a
        # table that is not there makes the count statement raise
        # `OperationalError: no such table`. The viewer's own key set binds the
        # resolver at import time, so only the planner leg fails.
        import _lib_codex_metadata as metadata
        monkeypatch.setattr(
            metadata, "resolve_codex_threads_table",
            lambda conn: "main.codex_conversation_threads_absent")

        for suffix in ("/export?anonymize=1", "/anon-map"):
            path = _entity_path(codex_key, suffix)
            status, body, ctype = _get_json(port, path)
            assert status == 500, (path, status, body)
            assert "application/json" in (ctype or ""), (path, ctype)
            assert "no such table" in body["error"], (path, body)
            assert "markdown" not in body, (path, body)
            assert "tokens" not in body, (path, body)

        # The raw export is not part of the anonymized contract and is
        # unaffected: it never reaches the planner.
        status, body, ctype = _get(port, _entity_path(codex_key, "/export"))
        assert status == 200 and b"#" in body
        assert "text/markdown" in ctype
    finally:
        stop(srv, srv._test_thread)
