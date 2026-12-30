import sqlite3, sys, pathlib
import pytest
from _fts5_gate import require_fts5  # the ONE FTS5 capability gate (#630 S6)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _cctally_db as db
import _cctally_cache as cc
import _lib_conversation_query as cq
from _support_http import PRESENCE_BACKSTOP_SECONDS

# A real model id from CLAUDE_MODEL_PRICING so token-derived cost is genuinely
# non-zero (the plan's placeholder "opus" resolves to None -> $0, which can't
# satisfy the cost_usd > 0 assertions). The kernel logic is identical; only the
# fixture literal needs to be a recognized model.
_MODEL = "claude-opus-4-8"


@pytest.fixture(autouse=True)
def _clear_assembly_memo():
    """#278: the _assemble_session memo is module-global process state. Clear it
    before every test so a cached entry from a sibling test (same session_id +
    watermark, distinct in-memory DB) can never leak across tests — the memo/
    consumer tests populate it, and pytest-xdist runs a worker's tests in one
    process sharing these globals."""
    cq._assemble_memo_clear()
    yield


def _conn():
    c = sqlite3.connect(":memory:")
    db._apply_cache_schema(c)
    return c


def _list_conversations(c, **kw):
    """list_conversations with the browse-rail rollup populated first, so these
    direct-seed tests exercise the FAST rollup read path (the production read
    when conversation_sessions is authoritative) rather than only the live
    GROUP-BY fallback. In production sync_cache maintains the rollup; here we
    direct-insert conversation_messages and never run sync_cache, so we recompute
    it explicitly. No backfill flag is armed, so _rollup_authoritative is True
    and list_conversations reads conversation_sessions (the production fast
    path)."""
    cc._recompute_conversation_sessions(c)
    return cq.list_conversations(c, **kw)


def _msg(c, **kw):
    # The #177 enrichment columns (stop_reason / attribution_skill /
    # attribution_plugin / search_tool / search_thinking) are TAIL-APPENDED,
    # matching the production INSERT tuple. #177 S6: search_tool / search_thinking
    # carry the split non-prose index. (#217 S1 / U7a: the documented-dead
    # search_aux column was dropped from the live schema by migration 016, so it
    # is no longer inserted here.)
    cols = ("session_id", "uuid", "parent_uuid", "source_path", "byte_offset",
            "timestamp_utc", "entry_type", "text", "blocks_json", "model",
            "msg_id", "req_id", "cwd", "git_branch", "is_sidechain",
            "source_tool_use_id", "stop_reason", "attribution_skill",
            "attribution_plugin")
    row = {k: kw.get(k) for k in cols}
    row["blocks_json"] = kw.get("blocks_json", "[]")
    row["text"] = kw.get("text", "")
    row["is_sidechain"] = kw.get("is_sidechain", 0)
    row["search_tool"] = kw.get("search_tool", "")
    row["search_thinking"] = kw.get("search_thinking", "")
    row["id"] = kw.get("id")   # explicit rowid when a test pins it (else autoinc)
    id_col = "id," if row["id"] is not None else ""
    id_val = ":id," if row["id"] is not None else ""
    c.execute(
        "INSERT OR IGNORE INTO conversation_messages "
        f"({id_col}session_id,uuid,parent_uuid,source_path,byte_offset,timestamp_utc,"
        " entry_type,text,blocks_json,model,msg_id,req_id,cwd,git_branch,is_sidechain,"
        " source_tool_use_id,stop_reason,attribution_skill,attribution_plugin,"
        " search_tool,search_thinking)"
        f" VALUES({id_val}:session_id,:uuid,:parent_uuid,:source_path,:byte_offset,"
        ":timestamp_utc,:entry_type,:text,:blocks_json,:model,:msg_id,:req_id,"
        ":cwd,:git_branch,:is_sidechain,:source_tool_use_id,:stop_reason,"
        ":attribution_skill,:attribution_plugin,"
        ":search_tool,:search_thinking)", row)


def _entry(c, *, source_path, line_offset, model, msg_id, req_id,
           inp=0, out=0, cc=0, cr=0, cost_usd_raw=None, speed=None):
    # cost_usd_raw is the vendor-provided override the cost helper honors when
    # present (bypassing token-derived math) — the #177 "same source row, not
    # same arithmetic" guard seeds it to prove tokens surface independently.
    c.execute(
        "INSERT OR IGNORE INTO session_entries "
        "(source_path,line_offset,timestamp_utc,model,msg_id,req_id,"
        " input_tokens,output_tokens,cache_create_tokens,cache_read_tokens,"
        " cost_usd_raw,speed)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (source_path, line_offset, "t", model, msg_id, req_id,
         inp, out, cc, cr, cost_usd_raw, speed))


def test_list_conversations_groups_by_session_with_cost():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi",
         cwd="/home/u/proj", git_branch="main")
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant", text="hello",
         model=_MODEL, msg_id="m1", req_id="r1")
    _entry(c, source_path="a.jsonl", line_offset=1, model=_MODEL,
           msg_id="m1", req_id="r1", inp=1000, out=500)
    _msg(c, session_id="s2", uuid="h2", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human", text="yo",
         cwd="/home/u/other")
    out = _list_conversations(c, sort="recent", limit=50, offset=0)
    rows = out["conversations"]
    assert [r["session_id"] for r in rows] == ["s2", "s1"]          # recent first
    s1 = next(r for r in rows if r["session_id"] == "s1")
    assert s1["project_label"] == "proj"                            # basename only
    assert s1["git_branch"] == "main"
    assert s1["msg_count"] == 2
    assert s1["cost_usd"] > 0
    assert s1["started_utc"] == "2026-06-01T00:00:00Z"
    assert s1["last_activity_utc"] == "2026-06-01T00:00:05Z"
    assert out["page"]["has_more"] is False


def test_list_conversations_pagination():
    c = _conn()
    for i in range(5):
        _msg(c, session_id=f"s{i}", uuid=f"u{i}", source_path=f"{i}.jsonl",
             byte_offset=0, timestamp_utc=f"2026-06-0{i+1}T00:00:00Z",
             entry_type="human", text="x")
    page = _list_conversations(c, sort="recent", limit=2, offset=0)
    assert len(page["conversations"]) == 2
    assert page["page"]["has_more"] is True
    assert page["page"]["next_offset"] == 2
    last = _list_conversations(c, sort="recent", limit=2, offset=4)
    assert len(last["conversations"]) == 1
    assert last["page"]["has_more"] is False


def test_list_conversations_projects_selected_row_outside_page():
    c = _conn()
    for i in range(5):
        _msg(c, session_id=f"s{i}", uuid=f"u{i}", source_path=f"{i}.jsonl",
             byte_offset=0, timestamp_utc=f"2026-06-0{i+1}T00:00:00Z",
             entry_type="human", text=f"prompt {i}")
    page = _list_conversations(
        c, sort="recent", limit=2, offset=0, selected="s0")
    assert [row["session_id"] for row in page["conversations"]] == ["s4", "s3"]
    assert page["selected"]["session_id"] == "s0"
    assert page["selected"]["title"] == "prompt 0"


# ---------------------------------------------------------------------------
# #217 S4 / I-2.1: rail sort keys (cost / messages / project) + sort_degraded
# ---------------------------------------------------------------------------

def _seed_sortable(c):
    """Three sessions with DISTINCT cost / msg_count / project_label (incl. one
    NULL-cwd and one '' / no-cwd) so the cost/messages/project orderings (and
    the NULL/'' label-last rule) are all exercised, plus a session_entries row
    per assistant turn so cost_usd is genuinely non-zero and distinct.

      sP: 1 msg, project "alpha",  small cost
      sQ: 3 msgs, project "zeta",  big cost
      sR: 2 msgs, NO cwd (project '' sentinel), mid cost
      sS: 1 msg,  cwd=None (project_label NULL), zero cost
    """
    # sP — project alpha, one assistant turn, small cost.
    _msg(c, session_id="sP", uuid="p1", source_path="p.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="alpha turn", model=_MODEL, msg_id="mp", req_id="rp",
         cwd="/home/u/alpha")
    _entry(c, source_path="p.jsonl", line_offset=0, model=_MODEL,
           msg_id="mp", req_id="rp", inp=100, out=50)
    # sQ — project zeta, three turns, the BIGGEST cost.
    for i in range(3):
        _msg(c, session_id="sQ", uuid=f"q{i}", source_path="q.jsonl",
             byte_offset=i, timestamp_utc=f"2026-06-02T00:00:0{i}Z",
             entry_type="assistant", text="zeta turn", model=_MODEL,
             msg_id=f"mq{i}", req_id=f"rq{i}", cwd="/home/u/zeta")
        _entry(c, source_path="q.jsonl", line_offset=i, model=_MODEL,
               msg_id=f"mq{i}", req_id=f"rq{i}", inp=5000, out=5000)
    # sR — NO cwd at all (project_label resolves to '' sentinel), mid cost.
    for i in range(2):
        _msg(c, session_id="sR", uuid=f"r{i}", source_path="r.jsonl",
             byte_offset=i, timestamp_utc=f"2026-06-03T00:00:0{i}Z",
             entry_type="assistant", text="rho turn", model=_MODEL,
             msg_id=f"mr{i}", req_id=f"rr{i}")
        _entry(c, source_path="r.jsonl", line_offset=i, model=_MODEL,
               msg_id=f"mr{i}", req_id=f"rr{i}", inp=1000, out=500)
    # sS — single human row, cwd=None (project_label NULL), zero cost.
    _msg(c, session_id="sS", uuid="s1", source_path="s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-04T00:00:00Z", entry_type="human", text="hi")


def test_list_conversations_sort_cost_desc():
    c = _conn()
    _seed_sortable(c)
    rows = _list_conversations(c, sort="cost", limit=50)["conversations"]
    costs = [r["cost_usd"] for r in rows]
    assert costs == sorted(costs, reverse=True), costs
    # sQ (biggest cost) first; sS (zero cost) last.
    assert rows[0]["session_id"] == "sQ"
    assert rows[-1]["session_id"] == "sS"


def test_list_conversations_sort_messages_desc():
    c = _conn()
    _seed_sortable(c)
    rows = _list_conversations(c, sort="messages", limit=50)["conversations"]
    counts = [r["msg_count"] for r in rows]
    assert counts == sorted(counts, reverse=True), counts
    assert rows[0]["session_id"] == "sQ"   # 3 msgs


def test_list_conversations_sort_project_null_empty_last():
    c = _conn()
    _seed_sortable(c)
    rows = _list_conversations(c, sort="project", limit=50)["conversations"]
    labels = [r["project_label"] for r in rows]
    # Real labels ascending FIRST, then NULL/'' (both render '') LAST.
    assert labels[0] == "alpha"
    assert labels[1] == "zeta"
    # The two empty-label sessions (sR '' sentinel, sS NULL) sort last.
    assert all(lbl == "" for lbl in labels[2:]), labels
    assert {rows[2]["session_id"], rows[3]["session_id"]} == {"sR", "sS"}


def test_list_conversations_sort_messages_live_parity():
    """With the rollup backfill PENDING (live branch), sort=messages still
    orders by COUNT(*) DESC and matches the rollup order; no sort_degraded."""
    c = _conn()
    _seed_sortable(c)
    # Authoritative rollup reference.
    cc._recompute_conversation_sessions(c)
    ref = cq.list_conversations(c, sort="messages", limit=50)
    ref_ids = [r["session_id"] for r in ref["conversations"]]
    assert "sort_degraded" not in ref["page"]
    # Now force the live branch: empty the rollup + arm the pending flag.
    c.execute("DELETE FROM conversation_sessions")
    c.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
              "VALUES('conversation_sessions_backfill_pending','1')")
    live = cq.list_conversations(c, sort="messages", limit=50)
    assert [r["session_id"] for r in live["conversations"]] == ref_ids
    assert "sort_degraded" not in live["page"]


def test_list_conversations_sort_cost_project_degrade_under_live():
    """Under the pending (live) branch, cost/project fall back to recent order
    AND the page carries sort_degraded=True. recent/messages never carry it; an
    unknown sort falls back to recent with NO sort_degraded key (byte-stable)."""
    c = _conn()
    _seed_sortable(c)
    # Authoritative recent order = the fallback order for degraded sorts.
    cc._recompute_conversation_sessions(c)
    recent_ids = [r["session_id"]
                  for r in cq.list_conversations(c, sort="recent", limit=50)
                  ["conversations"]]
    # Force the live branch.
    c.execute("DELETE FROM conversation_sessions")
    c.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
              "VALUES('conversation_sessions_backfill_pending','1')")

    for s in ("cost", "project"):
        res = cq.list_conversations(c, sort=s, limit=50)
        assert res["page"].get("sort_degraded") is True, s
        assert [r["session_id"] for r in res["conversations"]] == recent_ids, s

    # recent + messages never carry the key under the live branch.
    for s in ("recent", "messages"):
        assert "sort_degraded" not in cq.list_conversations(
            c, sort=s, limit=50)["page"], s

    # An UNKNOWN sort also falls back to recent but must NOT add the key
    # (byte-stability — the requested-sort keying guard).
    bogus = cq.list_conversations(c, sort="bogus", limit=50)
    assert "sort_degraded" not in bogus["page"]
    assert [r["session_id"] for r in bogus["conversations"]] == recent_ids


def test_list_conversations_sort_degraded_absent_when_authoritative():
    """When the rollup is authoritative, cost/project run on the rollup branch
    and never carry sort_degraded."""
    c = _conn()
    _seed_sortable(c)
    cc._recompute_conversation_sessions(c)
    for s in ("recent", "oldest", "cost", "messages", "project"):
        assert "sort_degraded" not in cq.list_conversations(
            c, sort=s, limit=50)["page"], s


# ---------------------------------------------------------------------------
# Task 5: reader (get_conversation)
# ---------------------------------------------------------------------------
import json as _json


def test_get_conversation_dedups_and_groups_turns_cost_once():
    c = _conn()
    # human prompt
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="question",
         cwd="/home/u/proj", git_branch="main")
    # assistant turn (m1,r1) split into 2 fragments: thinking-only + prose
    _msg(c, session_id="s1", uuid="a1a", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:04Z", entry_type="assistant", text="",
         blocks_json=_json.dumps([{"kind": "thinking", "text": "..."}]),
         model=_MODEL, msg_id="m1", req_id="r1")
    _msg(c, session_id="s1", uuid="a1b", source_path="a.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant", text="answer",
         blocks_json=_json.dumps([{"kind": "text", "text": "answer"}]),
         model=_MODEL, msg_id="m1", req_id="r1")
    # replay of the SAME turn in b.jsonl (resume) — must NOT double the cost
    _msg(c, session_id="s1", uuid="a1b", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant", text="answer",
         blocks_json=_json.dumps([{"kind": "text", "text": "answer"}]),
         model=_MODEL, msg_id="m1", req_id="r1")
    _entry(c, source_path="a.jsonl", line_offset=2, model=_MODEL,
           msg_id="m1", req_id="r1", inp=1000, out=500)   # ONE session_entries row
    out = cq.get_conversation(c, "s1", after=None, limit=500)
    items = out["items"]
    assert [it["kind"] for it in items] == ["human", "assistant"]   # 1 human + 1 turn
    turn = items[1]
    assert turn["model"] == _MODEL
    assert turn["text"] == "answer"                                 # merged prose
    assert turn["anchor"]["uuid"] == "a1b"                          # prose-bearing fragment
    assert turn["anchor"]["session_id"] == "s1"                     # anchor carries session
    assert set(turn["member_uuids"]) == {"a1a", "a1b"}              # all fragments map here
    assert turn["cost_usd"] > 0
    # cost counted ONCE despite the cross-file replay
    assert abs(sum(it.get("cost_usd", 0.0) for it in items) - out["cost_usd"]) < 1e-9
    assert out["project_label"] == "proj" and out["git_branch"] == "main"


def test_get_conversation_interleaved_tool_result_coalesces_one_turn_cost_once():
    # C1 regression (#164-updated): a tool-using turn interleaves a tool_result
    # (user) line BETWEEN two assistant fragments sharing the SAME (msg_id,
    # req_id). The turn coalesces to exactly ONE assistant item (grouping over
    # the whole logical list, NOT by adjacency). With the id-bearing tool pair
    # the tool_result now FOLDS into that turn's tool_call.result (#164 Task A3)
    # — it is NOT a standalone item — and its uuid joins the turn's
    # member_uuids. Cost must be counted ONCE — proven with MULTIPLE turns so
    # the cardinality invariant sum(assistant item cost) == header cost is
    # non-vacuous.
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="do a thing",
         cwd="/home/u/proj", git_branch="main")
    # turn 1 (m1,r1) fragment A: thinking + tool_use (no prose), id-bearing
    _msg(c, session_id="s1", uuid="t1a", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant", text="",
         blocks_json=_json.dumps([{"kind": "thinking", "text": "plan"},
                                  {"kind": "tool_use", "name": "Bash",
                                   "input_summary": "{}", "id": "t1",
                                   "preview": "ls"}]),
         model=_MODEL, msg_id="m1", req_id="r1")
    # tool_result (user) BREAKS the adjacency run within turn 1; its
    # tool_use_id matches t1 so it folds into turn 1's tool_call.
    _msg(c, session_id="s1", uuid="tr1", source_path="a.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="tool_result",
         text="",
         blocks_json=_json.dumps([{"kind": "tool_result", "text": "out",
                                   "truncated": False, "is_error": False,
                                   "tool_use_id": "t1"}]))
    # turn 1 (m1,r1) fragment B: SAME msg_id/req_id, carries the prose
    _msg(c, session_id="s1", uuid="t1b", source_path="a.jsonl", byte_offset=3,
         timestamp_utc="2026-06-01T00:00:03Z", entry_type="assistant", text="done",
         blocks_json=_json.dumps([{"kind": "text", "text": "done"}]),
         model=_MODEL, msg_id="m1", req_id="r1")
    _entry(c, source_path="a.jsonl", line_offset=3, model=_MODEL,
           msg_id="m1", req_id="r1", inp=2000, out=800)   # ONE row for turn 1
    # a SECOND distinct turn (m2,r2) so the invariant is multi-turn
    _msg(c, session_id="s1", uuid="t2", source_path="a.jsonl", byte_offset=4,
         timestamp_utc="2026-06-01T00:00:04Z", entry_type="assistant", text="follow up",
         blocks_json=_json.dumps([{"kind": "text", "text": "follow up"}]),
         model=_MODEL, msg_id="m2", req_id="r2")
    _entry(c, source_path="a.jsonl", line_offset=4, model=_MODEL,
           msg_id="m2", req_id="r2", inp=1000, out=400)   # ONE row for turn 2

    out = cq.get_conversation(c, "s1", after=None, limit=500)
    items = out["items"]
    # human, turn-1 (coalesced; the tool_result FOLDED in), turn-2. The
    # tool_result is no longer a standalone item (#164).
    assert [it["kind"] for it in items] == ["human", "assistant", "assistant"]
    assert all(it["kind"] != "tool_result" for it in items)
    turn1 = items[1]
    # exactly ONE assistant item for the interleaved turn, with ALL fragment
    # uuids PLUS the folded tool_result uuid (#160 anchor).
    assert set(turn1["member_uuids"]) == {"t1a", "t1b", "tr1"}
    assert turn1["text"] == "done"                 # prose-bearing fragment
    assert turn1["anchor"]["uuid"] == "t1b"
    # the tool_use became a tool_call carrying the folded result.
    call = next(b for b in turn1["blocks"] if b["kind"] == "tool_call")
    assert call["tool_use_id"] == "t1"
    assert call["result"]["text"] == "out"
    # exactly two distinct assistant items, each with its own non-zero cost
    asst = [it for it in items if it["kind"] == "assistant"]
    assert len(asst) == 2
    assert all(it["cost_usd"] > 0 for it in asst)
    # the cardinality invariant: cost counted ONCE per turn, header == sum, multi-turn
    assert abs(sum(it["cost_usd"] for it in asst) - out["cost_usd"]) < 1e-9
    assert out["cost_usd"] > 0


def test_get_conversation_null_msg_id_assistant_does_not_crash():
    # I2 regression: an assistant row with msg_id=None routes to _build_simple
    # (kind="assistant", no internal _msg_id/_req_id). The cost loop must NOT
    # KeyError on it; the item carries an explicit cost_usd of 0.0.
    c = _conn()
    _msg(c, session_id="s5", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi")
    _msg(c, session_id="s5", uuid="anull", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="no turn key here", model=_MODEL, msg_id=None, req_id=None)
    # a real turn so the header is non-zero and the invariant is non-vacuous
    _msg(c, session_id="s5", uuid="areal", source_path="a.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="assistant", text="answer",
         model=_MODEL, msg_id="m1", req_id="r1")
    _entry(c, source_path="a.jsonl", line_offset=2, model=_MODEL,
           msg_id="m1", req_id="r1", inp=1000, out=500)

    out = cq.get_conversation(c, "s5", after=None, limit=500)   # must NOT raise
    items = out["items"]
    null_item = next(it for it in items if it["anchor"]["uuid"] == "anull")
    assert null_item["kind"] == "assistant"
    assert null_item["cost_usd"] == 0.0
    assert "_msg_id" not in null_item and "_req_id" not in null_item
    asst = [it for it in items if it["kind"] == "assistant"]
    assert abs(sum(it["cost_usd"] for it in asst) - out["cost_usd"]) < 1e-9
    assert out["cost_usd"] > 0


def test_get_conversation_stale_cursor_returns_empty_page():
    # M1 regression: a non-None `after` matching no item's anchor (stale/deleted
    # cursor) must return an EMPTY page, never silently re-serve the head.
    c = _conn()
    for i in range(3):
        _msg(c, session_id="s1", uuid=f"u{i}", source_path="a.jsonl", byte_offset=i,
             timestamp_utc=f"2026-06-01T00:00:0{i}Z", entry_type="human", text=f"m{i}")
    out = cq.get_conversation(c, "s1", after="9999999", limit=500)
    assert out["items"] == []
    assert out["page"]["has_more"] is False
    assert out["page"]["next_after"] is None
    # session metadata still populated (not None) — only the page is empty
    assert out["session_id"] == "s1"


def test_get_conversation_synthetic_null_req_id_is_zero_cost():
    c = _conn()
    _msg(c, session_id="s3", uuid="a9", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="assistant", text="synthetic note",
         model="<synthetic>", msg_id="m9", req_id=None)   # NULL req_id, no session_entries row
    out = cq.get_conversation(c, "s3", after=None, limit=500)
    turn = out["items"][0]
    assert turn["cost_usd"] == 0.0          # by construction, no join
    assert out["cost_usd"] == 0.0


def test_get_conversation_unknown_session_is_none():
    assert cq.get_conversation(_conn(), "nope", after=None, limit=500) is None


def test_get_conversation_cursor_pagination():
    c = _conn()
    for i in range(4):
        _msg(c, session_id="s1", uuid=f"u{i}", source_path="a.jsonl", byte_offset=i,
             timestamp_utc=f"2026-06-01T00:00:0{i}Z", entry_type="human", text=f"m{i}")
    p1 = cq.get_conversation(c, "s1", after=None, limit=2)
    assert len(p1["items"]) == 2 and p1["page"]["has_more"] is True
    p2 = cq.get_conversation(c, "s1", after=p1["page"]["next_after"], limit=2)
    assert len(p2["items"]) == 2 and p2["page"]["has_more"] is False
    # no overlap
    seen = {it["anchor"]["uuid"] for it in p1["items"]} | {it["anchor"]["uuid"] for it in p2["items"]}
    assert len(seen) == 4


# ---------------------------------------------------------------------------
# #164 Task A3: two-phase tool_use<->tool_result pairing into merged tool_call
# blocks. Pairing is by tool_use_id (robust to parallel + reordered results);
# a folded tool_result row's uuid joins the owning turn's member_uuids; orphan
# / multi-owner / mixed rows stay standalone; id-less rows degrade to
# request-only (result:null) + standalone, never crash. Cost-once is preserved.
# ---------------------------------------------------------------------------
_TS = "2026-06-01T00:00:0{}Z"


def _seed_assistant(conn, *, sid, uuid, msg_id, req_id, blocks,
                    ts="2026-06-01T00:00:01Z", model=None, source_path="a.jsonl",
                    byte_offset=0, stop_reason=None, attribution_skill=None,
                    attribution_plugin=None):
    """An assistant turn fragment carrying tool_use blocks (and optionally
    prose). Mirrors the existing _msg INSERT shape. The #177 enrichment fields
    (stop_reason / attribution_*) are optional tail args."""
    _msg(conn, session_id=sid, uuid=uuid, source_path=source_path,
         byte_offset=byte_offset,
         timestamp_utc=ts, entry_type="assistant",
         text="".join(b.get("text", "") for b in blocks if b.get("kind") == "text"),
         blocks_json=_json.dumps(blocks), model=model, msg_id=msg_id, req_id=req_id,
         stop_reason=stop_reason, attribution_skill=attribution_skill,
         attribution_plugin=attribution_plugin)


def _seed_tool_result(conn, *, sid, uuid, blocks,
                      ts="2026-06-01T00:00:02Z", source_path="a.jsonl"):
    """A user/tool_result row carrying one or more tool_result blocks."""
    _msg(conn, session_id=sid, uuid=uuid, source_path=source_path, byte_offset=1,
         timestamp_utc=ts, entry_type="tool_result", text="",
         blocks_json=_json.dumps(blocks))


def _seed_assistant_with_cost(conn, *, sid, uuid, msg_id, req_id, blocks, model,
                              ts="2026-06-01T00:00:01Z", source_path="a.jsonl",
                              byte_offset=0, line_offset=0,
                              inp=1000, out=500, cc=0, cr=0, cost_usd_raw=None,
                              stop_reason=None, attribution_skill=None,
                              attribution_plugin=None):
    """An assistant turn + its single deduped session_entries cost row. The
    token counts and the optional cost_usd_raw override are passed through so a
    raw-cost-override turn can surface tokens AND the override cost (#177).
    `byte_offset`/`line_offset` must be made distinct when seeding TWO rows under
    the SAME source_path — conversation_messages is UNIQUE(source_path,
    byte_offset), so a second row at the default offset 0 is silently dropped by
    the INSERT OR IGNORE."""
    _seed_assistant(conn, sid=sid, uuid=uuid, msg_id=msg_id, req_id=req_id,
                    blocks=blocks, ts=ts, model=model, source_path=source_path,
                    byte_offset=byte_offset,
                    stop_reason=stop_reason, attribution_skill=attribution_skill,
                    attribution_plugin=attribution_plugin)
    _entry(conn, source_path=source_path, line_offset=line_offset, model=model,
           msg_id=msg_id, req_id=req_id, inp=inp, out=out, cc=cc, cr=cr,
           cost_usd_raw=cost_usd_raw)


def test_pairs_tool_use_with_result_by_id():
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "id": "t1", "preview": "/x.py"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "file body", "truncated": False,
                 "is_error": False, "tool_use_id": "t1"}])
    out = cq.get_conversation(conn, "s1")
    items = out["items"]
    assert all(it["kind"] != "tool_result" for it in items)
    turn = next(it for it in items if it["kind"] == "assistant")
    call = next(b for b in turn["blocks"] if b["kind"] == "tool_call")
    assert call["tool_use_id"] == "t1"
    assert call["preview"] == "/x.py"
    assert call["result"]["text"] == "file body"
    assert call["result"]["is_error"] is False


def test_pairs_parallel_tools_reordered_results():
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "t1", "preview": "a"},
                {"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "t2", "preview": "b"}])
    _seed_tool_result(conn, sid="s1", uuid="u2", ts="2026-06-01T00:00:02Z",
        blocks=[{"kind": "tool_result", "text": "R2", "truncated": False, "is_error": False, "tool_use_id": "t2"}])
    _seed_tool_result(conn, sid="s1", uuid="u1", ts="2026-06-01T00:00:03Z", source_path="b.jsonl",
        blocks=[{"kind": "tool_result", "text": "R1", "truncated": False, "is_error": False, "tool_use_id": "t1"}])
    turn = next(it for it in cq.get_conversation(conn, "s1")["items"] if it["kind"] == "assistant")
    calls = {b["tool_use_id"]: b["result"]["text"] for b in turn["blocks"] if b["kind"] == "tool_call"}
    assert calls == {"t1": "R1", "t2": "R2"}   # paired by id, not by order


def test_result_before_use_in_order_still_pairs():
    # the empirical edge Codex found: a result row sorts BEFORE its use
    conn = _conn()
    _seed_tool_result(conn, sid="s1", uuid="u1", ts="2026-01-01T00:00:00Z",
        blocks=[{"kind": "tool_result", "text": "R", "truncated": False, "is_error": False, "tool_use_id": "t1"}])
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="2026-01-01T00:00:01Z",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "t1", "preview": "a"}])
    turn = next(it for it in cq.get_conversation(conn, "s1")["items"] if it["kind"] == "assistant")
    call = next(b for b in turn["blocks"] if b["kind"] == "tool_call")
    assert call["result"]["text"] == "R"   # two-phase resolves regardless of order


def test_folded_result_uuid_joins_owning_turn_member_uuids():
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "t1", "preview": "a"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "R", "truncated": False, "is_error": False, "tool_use_id": "t1"}])
    turn = next(it for it in cq.get_conversation(conn, "s1")["items"] if it["kind"] == "assistant")
    assert "u1" in turn["member_uuids"]              # #160 anchor preserved
    assert "a1" in turn["member_uuids"]


def test_orphan_result_stays_standalone():
    conn = _conn()
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "R", "truncated": False, "is_error": False, "tool_use_id": "NOPE"}])
    items = cq.get_conversation(conn, "s1")["items"]
    orphan = next(it for it in items if it["kind"] == "tool_result")
    assert orphan["member_uuids"] == ["u1"]


def test_idless_rows_degrade_request_only_and_standalone():
    # pre-migration data: tool_use has no id, tool_result has no tool_use_id
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": None, "preview": "a"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "R", "truncated": False, "is_error": False, "tool_use_id": None}])
    items = cq.get_conversation(conn, "s1")["items"]
    turn = next(it for it in items if it["kind"] == "assistant")
    call = next(b for b in turn["blocks"] if b["kind"] == "tool_call")
    assert call["result"] is None                    # request-only, never crashes
    assert any(it["kind"] == "tool_result" for it in items)  # result stays standalone


def test_multi_owner_result_row_stays_standalone():
    # a single tool_result row whose blocks resolve to TWO different turns must
    # NOT fold (a uuid may join exactly one item's member_uuids).
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="2026-06-01T00:00:01Z",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "t1", "preview": "a"}])
    _seed_assistant(conn, sid="s1", uuid="a2", msg_id="m2", req_id="r2", ts="2026-06-01T00:00:02Z",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "t2", "preview": "b"}])
    _seed_tool_result(conn, sid="s1", uuid="u1", ts="2026-06-01T00:00:03Z",
        blocks=[{"kind": "tool_result", "text": "R1", "truncated": False, "is_error": False, "tool_use_id": "t1"},
                {"kind": "tool_result", "text": "R2", "truncated": False, "is_error": False, "tool_use_id": "t2"}])
    items = cq.get_conversation(conn, "s1")["items"]
    assert any(it["kind"] == "tool_result" and it["member_uuids"] == ["u1"] for it in items)
    # neither owning turn got a folded result (request-only)
    for turn in (it for it in items if it["kind"] == "assistant"):
        for b in turn["blocks"]:
            if b["kind"] == "tool_call":
                assert b["result"] is None


def test_cost_once_unchanged_after_folding():
    # one turn with a session_entries cost row + a folded result must keep
    # header == sum of rounded per-item assistant costs.
    conn = _conn()
    _seed_assistant_with_cost(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "t1", "preview": "a"}],
        model=_MODEL)
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "R", "truncated": False, "is_error": False, "tool_use_id": "t1"}])
    out = cq.get_conversation(conn, "s1")
    summed = round(sum(it.get("cost_usd", 0.0) for it in out["items"]), 6)
    assert summed == out["cost_usd"] and out["cost_usd"] > 0


def test_null_msg_id_assistant_tool_use_paired_and_swept():
    # Codex P2: a _build_simple assistant item (null msg_id) must ALSO have its
    # tool_use indexed (Phase 1) + swept to tool_call (Phase 3), and pair.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="anull", msg_id=None, req_id=None,
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}", "id": "tn", "preview": "p"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "RN", "truncated": False, "is_error": False, "tool_use_id": "tn"}])
    items = cq.get_conversation(conn, "s1")["items"]
    assert all(it["kind"] != "tool_result" for it in items)
    null_item = next(it for it in items if it["anchor"]["uuid"] == "anull")
    call = next(b for b in null_item["blocks"] if b["kind"] == "tool_call")
    assert call["result"]["text"] == "RN"
    assert "u1" in null_item["member_uuids"]
    # no bare tool_use block survives the sweep on any assistant item
    for it in items:
        if it["kind"] == "assistant":
            assert all(b["kind"] != "tool_use" for b in it["blocks"])


# ---------------------------------------------------------------------------
# Task 6: search (search_conversations) + FTS/LIKE parity
# ---------------------------------------------------------------------------
def _seed_search_corpus(c):
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="the token limit window resets every five hours", model=_MODEL,
         msg_id="m1", req_id="r1", cwd="/home/u/proj")
    _entry(c, source_path="a.jsonl", line_offset=0, model=_MODEL,
           msg_id="m1", req_id="r1", inp=10, out=5)
    _msg(c, session_id="s2", uuid="b1", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human",
         text="how do I budget my weekly usage", cwd="/home/u/proj")
    # replay of a1 in c.jsonl — search must dedup to ONE hit
    _msg(c, session_id="s1", uuid="a1", source_path="c.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="the token limit window resets every five hours", model=_MODEL,
         msg_id="m1", req_id="r1", cwd="/home/u/proj")


def test_search_fts_dedups_and_costs():
    c = _conn()
    require_fts5()
    _seed_search_corpus(c)
    out = cq.search_conversations(c, "token", limit=50, offset=0)
    assert out["mode"] == "fts"
    assert len(out["hits"]) == 1                       # replay deduped to one
    hit = out["hits"][0]
    assert hit["session_id"] == "s1" and hit["uuid"] == "a1"
    assert "token" in hit["snippet"].lower()
    assert hit["project_label"] == "proj"
    assert hit["cost_usd"] > 0


def test_search_like_fallback_same_hit_set():
    c = _conn()
    _seed_search_corpus(c)
    fts = cq.search_conversations(c, "token", limit=50, offset=0) if db._fts5_available(c) else None
    like = cq.search_conversations(c, "token", limit=50, offset=0, fts_available=False)
    assert like["mode"] == "like"
    assert {(h["session_id"], h["uuid"]) for h in like["hits"]} == {("s1", "a1")}
    if fts is not None:
        assert {(h["session_id"], h["uuid"]) for h in fts["hits"]} == \
               {(h["session_id"], h["uuid"]) for h in like["hits"]}   # parity (modulo rank)


def test_search_dedup_is_load_bearing():
    # Non-vacuity proof (#149): dedup now lives in the SQL window (PARTITION BY
    # session_id, uuid), not a Python _dedup_hits pass. The corpus genuinely
    # contains a replayed physical row (s1/a1 in BOTH a.jsonl and c.jsonl), so a
    # naive query WOULD return 2 rows for that one logical message; the window
    # dedup must collapse them to a single hit with total == 1.
    c = _conn()
    _seed_search_corpus(c)
    # smoking gun: two physical conversation_messages rows match for (s1, a1).
    raw = c.execute(
        "SELECT COUNT(*) FROM conversation_messages "
        "WHERE text LIKE '%token%' AND session_id='s1' AND uuid='a1'"
    ).fetchone()[0]
    assert raw == 2
    out = cq.search_conversations(c, "token", limit=50, offset=0,
                                  fts_available=False)
    assert len(out["hits"]) == 1 and out["total"] == 1        # collapsed in SQL
    assert [(h["session_id"], h["uuid"]) for h in out["hits"]] == [("s1", "a1")]


def test_search_empty_query_is_empty():
    c = _conn()
    _seed_search_corpus(c)
    out = cq.search_conversations(c, "   ", limit=50, offset=0, fts_available=False)
    assert out["hits"] == [] and out["total"] == 0


def test_search_fts_punctuation_does_not_error():
    c = _conn()
    require_fts5()
    _seed_search_corpus(c)
    # raw FTS operators / punctuation in user input must not raise — _fts_query
    # quotes each term as a string literal.
    for q in ('token AND', 'token "OR', 'token*', '"', '(token)'):
        res = cq.search_conversations(c, q, limit=50, offset=0)
        assert res["mode"] == "fts"   # did not raise / fall through to error


# ---------------------------------------------------------------------------
# #149: SQL-bounded search pagination — dedup + page + total all in SQL so the
# Python side never materializes more than one page of hits/snippets.
# ---------------------------------------------------------------------------
def _seed_distinct_hits(c, n, *, term="needle"):
    """n distinct logical hits (distinct session_id/uuid + source_path), each
    matching `term`, with strictly descending-sortable timestamps."""
    for i in range(n):
        _msg(c, session_id=f"s{i}", uuid=f"u{i}", source_path=f"f{i}.jsonl",
             byte_offset=0,
             timestamp_utc=f"2026-06-01T00:{i // 60:02d}:{i % 60:02d}Z",
             entry_type="human", text=f"row {i} has the {term} keyword here",
             cwd="/home/u/proj")


def _search_modes(c):
    """Modes to exercise: always LIKE; FTS too when the build supports it."""
    modes = [False]
    if db._fts5_available(c):
        modes.append(True)
    return modes


def test_search_pagination_disjoint_ordered_stable_total():
    c = _conn()
    n = 5
    _seed_distinct_hits(c, n, term="needle")
    for fa in _search_modes(c):
        p1 = cq.search_conversations(c, "needle", limit=2, offset=0, fts_available=fa)
        p2 = cq.search_conversations(c, "needle", limit=2, offset=2, fts_available=fa)
        p3 = cq.search_conversations(c, "needle", limit=2, offset=4, fts_available=fa)
        # total is the exact post-dedup count and stable across every page.
        assert p1["total"] == p2["total"] == p3["total"] == n, fa
        assert [len(p["hits"]) for p in (p1, p2, p3)] == [2, 2, 1], fa
        keys = [(h["session_id"], h["uuid"])
                for p in (p1, p2, p3) for h in p["hits"]]
        assert len(set(keys)) == n, fa          # pages disjoint + fully covering
        # deferred snippet attach is correct on every page (incl. offset > 0).
        for p in (p1, p2, p3):
            for h in p["hits"]:
                assert "needle" in h["snippet"].lower(), fa
    # LIKE order is deterministic (timestamp DESC) — assert the exact boundary.
    like1 = cq.search_conversations(c, "needle", limit=2, offset=0, fts_available=False)
    like2 = cq.search_conversations(c, "needle", limit=2, offset=2, fts_available=False)
    assert [h["uuid"] for h in like1["hits"]] == ["u4", "u3"]
    assert [h["uuid"] for h in like2["hits"]] == ["u2", "u1"]


def test_search_total_is_post_dedup_logical_count():
    c = _conn()
    _seed_distinct_hits(c, 3, term="alpha")
    # Two extra physical rows replaying the SAME logical message (s0, u0).
    for dup in ("dup1.jsonl", "dup2.jsonl"):
        _msg(c, session_id="s0", uuid="u0", source_path=dup, byte_offset=0,
             timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
             text="row 0 has the alpha keyword here", cwd="/home/u/proj")
    for fa in _search_modes(c):
        out = cq.search_conversations(c, "alpha", limit=50, offset=0, fts_available=fa)
        assert out["total"] == 3, fa                       # logical, not 5 physical
        assert len({(h["session_id"], h["uuid"]) for h in out["hits"]}) == 3, fa


def test_search_snippet_generation_bounded_to_page_like(monkeypatch):
    # Non-vacuity for the bound (LIKE): _manual_snippet must run only for the
    # page, not once per corpus match. Pre-fix it was called for every match.
    c = _conn()
    _seed_distinct_hits(c, 8, term="beta")
    calls = {"n": 0}
    real = cq._manual_snippet
    def counting(text, q, width=80):
        calls["n"] += 1
        return real(text, q, width)
    monkeypatch.setattr(cq, "_manual_snippet", counting)
    out = cq.search_conversations(c, "beta", limit=3, offset=0, fts_available=False)
    assert len(out["hits"]) == 3 and out["total"] == 8
    assert calls["n"] <= 3            # snippet bounded to the page, not all 8


def test_search_snippet_generation_bounded_to_page_fts(monkeypatch):
    # Non-vacuity for the bound (FTS): the snippet batch must be issued for only
    # the page's rowids, not every match.
    c = _conn()
    require_fts5()
    _seed_distinct_hits(c, 8, term="beta")
    seen = {"max": 0}
    real = cq._fts_snippets
    def spy(conn, fts_q, ids, col=0):
        # #177 S6: _fts_snippets may be called more than once per page (col-0
        # prose pass + a tool/thinking preference pass); each call still covers
        # AT MOST one page of rowids. Assert the per-call bound, not the count.
        seen["max"] = max(seen["max"], len(list(ids)))
        return real(conn, fts_q, ids, col=col)
    monkeypatch.setattr(cq, "_fts_snippets", spy)
    out = cq.search_conversations(c, "beta", limit=3, offset=0)
    assert out["mode"] == "fts"
    assert len(out["hits"]) == 3 and out["total"] == 8
    assert seen["max"] <= 3     # each snippet batch bounded to the page


def _seed_tool_only_hits(c, n, *, term="needle"):
    """n distinct logical assistant hits, each matching `term` ONLY in
    search_tool (so all are badged 'tool' with NO prose match — the pre-fix code
    issues one rowid=? prose probe per badged hit)."""
    for i in range(n):
        _msg(c, session_id=f"s{i}", uuid=f"u{i}", source_path=f"f{i}.jsonl",
             byte_offset=0, timestamp_utc=f"2026-06-01T00:00:{i:02d}Z",
             entry_type="assistant", text="", model=_MODEL,
             msg_id=f"m{i}", req_id=f"r{i}",
             search_tool=f"row {i} ran the {term} command", cwd="/home/u/proj")


class _ExecCountingConn:
    """A thin proxy over a sqlite3.Connection that records every `.execute` SQL
    string (sqlite3.Connection.execute is read-only, so it can't be monkeypatched
    in place). Forwards every other attribute to the wrapped connection."""
    def __init__(self, conn):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "sqls", [])

    def execute(self, sql, *a, **k):
        self.sqls.append(" ".join(str(sql).split()))
        return self._conn.execute(sql, *a, **k)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _count_fts_query_shapes(conn, fn):
    """Run `fn(proxy)` with the connection's `.execute` recorded, then classify
    the FTS5 round-trips that U3 batches:

      - corpus_match: a ``conversation_fts MATCH`` query JOINing
        conversation_messages with NO ``rowid`` restriction — the corpus-wide
        scan (the COUNT, the page CTE, and the pre-fix third
        ``_all_matched_rids_by_group`` scan all have this shape; we count them
        and assert U3 removed exactly the third).
      - single_rowid_match: a ``conversation_fts.rowid = ?`` probe — the pre-fix
        per-hit ``_prefer_snippet_columns`` prose probe (collapsed to one IN-list
        MATCH by U3, so this count must drop to 0).
    """
    proxy = _ExecCountingConn(conn)
    fn(proxy)
    sqls = proxy.sqls
    # A corpus-wide MATCH has NO row-set restriction bound to a PARAMETER —
    # i.e. none of `rowid IN (?…)`, `cm.id IN (?…)`, or `rowid = ?`. (The JOIN's
    # `ON cm.id = conversation_fts.rowid` is structural, NOT a row restriction,
    # so it must not count.) Only the COUNT, the page CTE, and the pre-fix third
    # rids-by-group scan are truly corpus-wide.
    def _bounded(s):
        return ("rowid IN (" in s or ".id IN (" in s
                or "conversation_fts.rowid = ?" in s)
    corpus_match = sum(
        1 for s in sqls
        if "conversation_fts MATCH" in s
        and "conversation_messages" in s
        and not _bounded(s))
    single_rowid_match = sum(
        1 for s in sqls
        if "conversation_fts MATCH" in s and "conversation_fts.rowid = ?" in s)
    return {"corpus_match": corpus_match,
            "single_rowid_match": single_rowid_match, "all": sqls}


def test_search_query_count_batched(monkeypatch):
    """U3 (#217 S1): a search page build must NOT run a third full-corpus FTS
    MATCH to recover the page groups' rows, and must NOT issue a per-hit prose
    probe. Pre-fix: COUNT + page-CTE + the third corpus scan = 3 corpus MATCHes,
    plus one rowid=? prose probe per badged hit. Post-fix: 2 corpus MATCHes
    (COUNT + page CTE) and ONE bounded IN-list prose probe (not per-hit)."""
    c = _conn()
    require_fts5()
    _seed_tool_only_hits(c, 6, term="needle")
    stats = _count_fts_query_shapes(
        c, lambda px: cq.search_conversations(px, "needle", kind="all",
                                              limit=200, offset=0))
    # The third corpus-wide MATCH (the rids-by-group scan) is gone: only the
    # COUNT and the page CTE remain corpus-wide.
    assert stats["corpus_match"] <= 2, stats["all"]
    # The per-hit prose probe loop collapsed: at most ONE single-rowid MATCH
    # survives (and U3 replaces it with an IN-list, so ideally zero).
    assert stats["single_rowid_match"] == 0, stats["all"]


def test_search_query_count_batched_byte_identical_results():
    """U3: the batched path returns byte-identical hits/badges to a baseline the
    existing badge/snippet units pin — re-asserted here for the tool-only corpus
    the query-count test exercises (all badged 'tool', drawn from the tool
    snippet column)."""
    c = _conn()
    require_fts5()
    _seed_tool_only_hits(c, 6, term="needle")
    out = cq.search_conversations(c, "needle", kind="all", limit=200, offset=0)
    assert out["total"] == 6
    assert {h["uuid"] for h in out["hits"]} == {f"u{i}" for i in range(6)}
    for h in out["hits"]:
        assert h["match_kinds"] == ["tool"]           # badged off search_tool
        assert "needle" in h["snippet"].lower()       # snippet from the tool col


# ---------------------------------------------------------------------------
# #155: subagent_key derivation + reader passthrough
# ---------------------------------------------------------------------------
def test_subagent_key_derivation():
    assert cq._subagent_key("/p/agent-a34de77e.jsonl") == "a34de77e"
    assert cq._subagent_key("/p/agent-acompact-a572884f.jsonl") == "acompact-a572884f"
    assert cq._subagent_key("/p/16b00b55-2e61.jsonl") is None      # main session file
    assert cq._subagent_key("") is None
    assert cq._subagent_key(None) is None


def test_get_conversation_exposes_subagent_key_and_parent_uuid_no_source_path():
    c = _conn()
    # main human (main file -> subagent_key None), then a sidechain human from an
    # agent file (subagent_key derived), parented to the main item (cross-file).
    _msg(c, session_id="s1", uuid="h1", parent_uuid=None,
         source_path="/p/s1.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="main")
    _msg(c, session_id="s1", uuid="g1", parent_uuid="h1",
         source_path="/p/agent-aaaa1111.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="human",
         text="subagent task", is_sidechain=1)
    out = cq.get_conversation(c, "s1", after=None, limit=500)
    items = out["items"]
    by = {it["anchor"]["uuid"]: it for it in items}
    # main item: subagent_key None, parent_uuid None
    assert by["h1"]["subagent_key"] is None
    assert by["h1"]["parent_uuid"] is None
    # sidechain item: derived key + raw parent_uuid passthrough
    assert by["g1"]["subagent_key"] == "aaaa1111"
    assert by["g1"]["parent_uuid"] == "h1"
    # NEGATIVE privacy guarantee: no raw source_path leaks on ANY item
    for it in items:
        assert "source_path" not in it
        assert "subagent_key" in it and "parent_uuid" in it


def test_get_conversation_turn_parent_uuid_is_seed_sourced_not_prose_anchor():
    # Codex P1: a multi-fragment sidechain assistant turn whose SEED fragment
    # parents to a MAIN uuid (the real entry point) and whose prose fragment
    # parents intra-turn. The emitted turn item must carry the SEED parent_uuid,
    # so cross-file nesting keys on the entry point — NOT the intra-turn link.
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", parent_uuid=None,
         source_path="/p/s1.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="main")
    # seed fragment (thinking-only): parent = main h1 (cross-file entry point)
    _msg(c, session_id="s1", uuid="g1a", parent_uuid="h1",
         source_path="/p/agent-bbbb2222.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant", text="",
         blocks_json=_json.dumps([{"kind": "thinking", "text": "..."}]),
         model=_MODEL, msg_id="mb", req_id="rb", is_sidechain=1)
    # prose fragment: parent = g1a (intra-turn)
    _msg(c, session_id="s1", uuid="g1b", parent_uuid="g1a",
         source_path="/p/agent-bbbb2222.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="assistant",
         text="subagent answer",
         blocks_json=_json.dumps([{"kind": "text", "text": "subagent answer"}]),
         model=_MODEL, msg_id="mb", req_id="rb", is_sidechain=1)
    out = cq.get_conversation(c, "s1", after=None, limit=500)
    turn = next(it for it in out["items"] if it["kind"] == "assistant")
    assert set(turn["member_uuids"]) == {"g1a", "g1b"}      # coalesced turn
    assert turn["anchor"]["uuid"] == "g1b"                   # prose-bearing anchor
    assert turn["subagent_key"] == "bbbb2222"
    assert turn["parent_uuid"] == "h1"                       # SEED parent, not "g1a"


# --- title derivation: _is_system_marker parity (#165 Q2) -----------------
# Parity scoped to ASCII whitespace + the marker vectors, mirroring
# dashboard/web/src/conversations/systemMarkers.test.ts. Exotic Unicode/control
# whitespace (BOM, FS-US) is an explicit non-goal (spec §4.1 caveat).
def test_is_system_marker_parity():
    M = cq._is_system_marker
    # positive: each single wrapper
    assert M("<command-name>clear</command-name>")
    assert M("<local-command-caveat>do not respond</local-command-caveat>")
    # #186: the two new command-family tags (slash-command stdout/stderr echo)
    assert M("<local-command-stdout>Set model to Fable 5</local-command-stdout>")
    assert M("<local-command-stderr>boom</local-command-stderr>")
    # positive: concatenated wrappers (the /clear shape)
    assert M("<command-name>clear</command-name>"
             "<command-message>clear</command-message>"
             "<command-args></command-args>")
    # positive: ASCII-whitespace wrapped + between
    assert M("  <command-name>clear</command-name>\n  ")
    assert M("<command-name>a</command-name>\t<command-args>b</command-args>")
    # negative: a sentence merely QUOTING a tag is not a marker
    assert not M("See <command-name>clear</command-name> for details.")
    # negative: a marker embedded in prose
    assert not M("prefix <command-name>clear</command-name>")
    # negative: empty / plain prose
    assert not M("")
    assert not M("how does the reset work")
    # ReDoS guard: a valid prefix then trailing prose terminates (no hang)
    assert not M("<command-name>x</command-name>" + "y" * 5000)


# --- title derivation: _session_titles_map (#165 §4.1) --------------------
def test_session_titles_basic_and_marker_skip():
    c = _conn()
    # s1: clean first human → title is its first non-blank line
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="how does the reset work\nsecond line", cwd="/home/u/proj")
    # s2: marker-first → skip to the SECOND human
    _msg(c, session_id="s2", uuid="h2a", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human",
         text="<command-name>clear</command-name>", cwd="/home/u/proj")
    _msg(c, session_id="s2", uuid="h2b", source_path="b.jsonl", byte_offset=1,
         timestamp_utc="2026-06-02T00:00:01Z", entry_type="human",
         text="the real prompt", cwd="/home/u/proj")
    # s3: a SIDECHAIN human (subagent Task line) must be ignored
    _msg(c, session_id="s3", uuid="h3", source_path="agent-x.jsonl", byte_offset=0,
         timestamp_utc="2026-06-03T00:00:00Z", entry_type="human",
         text="subagent task prompt", cwd="/home/u/proj", is_sidechain=1)
    titles = cq._session_titles_map(c, ["s1", "s2", "s3"])
    assert titles["s1"] == "how does the reset work"   # first non-blank LINE only
    assert titles["s2"] == "the real prompt"            # marker skipped
    assert "s3" not in titles                           # sidechain-only → no title

def test_session_titles_skips_unknown_command_family_tag():
    # #186 belt-and-suspenders: an UNKNOWN command-family tag (not in
    # _MARKER_TAGS) — e.g. a future `<local-command-future>` — must still be
    # skipped for the title via the broader, title-only command-family predicate,
    # falling through to the next real prompt. Strict `_is_system_marker` does
    # NOT know the tag, so this proves the broader predicate is wired in.
    c = _conn()
    _msg(c, session_id="s", uuid="h0", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="<local-command-future>whatever</local-command-future>",
         cwd="/home/u/proj")
    _msg(c, session_id="s", uuid="h1", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="human",
         text="the real prompt", cwd="/home/u/proj")
    titles = cq._session_titles_map(c, ["s"])
    assert titles["s"] == "the real prompt"


def test_looks_like_command_plumbing_predicate():
    # The title-only liberal predicate: prefix shape (command-* / local-command-*),
    # NOT the strict known-tag list. Whole-string only; mid-sentence quoting and
    # plain prose are NOT plumbing.
    P = cq._looks_like_command_plumbing
    assert P("<command-name>clear</command-name>")                 # known tag
    assert P("<local-command-future>x</local-command-future>")     # unknown family tag
    assert P("<command-foo>a</command-foo><command-bar>b</command-bar>")  # concatenated
    assert P("  <local-command-stdout>x</local-command-stdout>\n")  # whitespace-wrapped
    assert not P("see <command-name>clear</command-name> here")    # mid-sentence
    assert not P("the real prompt")                                # plain prose
    assert not P("")                                               # empty
    assert not P("<notcommand>x</notcommand>")                     # non-command tag


def test_session_titles_truncation_with_ellipsis():
    c = _conn()
    long = "x" * 200
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text=long)
    t = cq._session_titles_map(c, ["s1"])["s1"]
    assert len(t) == 121 and t.endswith("…") and t[:120] == "x" * 120

def test_session_titles_empty_for_unknown():
    assert cq._session_titles_map(_conn(), []) == {}


def test_list_conversations_includes_title_with_fallback():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="design the rail title", cwd="/home/u/proj")
    # s2: NO human (assistant-only) → title falls back to project_label
    _msg(c, session_id="s2", uuid="a2", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="assistant",
         text="hi", model=_MODEL, msg_id="m2", req_id="r2", cwd="/home/u/other")
    rows = _list_conversations(c)["conversations"]
    s1 = next(r for r in rows if r["session_id"] == "s1")
    s2 = next(r for r in rows if r["session_id"] == "s2")
    assert s1["title"] == "design the rail title"
    assert s2["title"] == "other"        # fallback → project_label basename


def test_search_hits_include_title():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="how does the reset work", cwd="/home/u/proj")
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         text="the reset uses a sliding token window", model=_MODEL,
         msg_id="m1", req_id="r1", cwd="/home/u/proj")
    out = cq.search_conversations(c, "sliding token", fts_available=False)
    assert out["hits"], "expected at least one hit"
    assert out["hits"][0]["title"] == "how does the reset work"


def test_search_hits_include_title_fts():
    # Sibling of test_search_hits_include_title for the FTS branch: pins
    # _attach_titles directly on the fts_available=True path (otherwise covered
    # only transitively by the golden harness). Skips cleanly when the sqlite
    # build lacks FTS5.
    c = _conn()
    require_fts5()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="how does the reset work", cwd="/home/u/proj")
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         text="the reset uses a sliding token window", model=_MODEL,
         msg_id="m1", req_id="r1", cwd="/home/u/proj")
    out = cq.search_conversations(c, "sliding token")
    assert out["mode"] == "fts"
    assert out["hits"], "expected at least one hit"
    assert out["hits"][0]["title"] == "how does the reset work"


# ---------------------------------------------------------------------------
# #166: subagent-kind correlation scan in get_conversation. Isolated kernel
# units for the edge branches of the spawn<->result join that builds the
# top-level `subagent_meta` map and pop-strips the parser-only block keys.
# The blocks_json seeded here carries the POST-PARSER shape: `subagent_type`
# on the tool_use block; `agent_id` + `subagent_meta` on the tool_result block
# (i.e. what _lib_conversation.py would have emitted).
# ---------------------------------------------------------------------------
def test_subagent_meta_spawn_without_result_is_title_only():
    # A spawn tool_use with a null `id` (so the spawn never enters spawn_kind):
    # produces NO subagent_meta entry — the card degrades to title-only. Also
    # covers the "result absent" arm: even a kept spawn would title-only when
    # agent_link has no matching tool_use_id.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Task", "input_summary": "{}",
                 "id": None, "preview": "audit", "subagent_type": "Explore"}])
    out = cq.get_conversation(conn, "s1")
    assert out["subagent_meta"] == {}        # null id -> not keyed -> no entry


def test_subagent_meta_empty_meta_kind_only():
    # Spawn + result where the toolUseResult carried ONLY agentId (no metric
    # fields). The `meta or {}` path keys the entry; the entry is just
    # {kind: ...} with NO total_tokens/total_duration_ms/etc.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Task", "input_summary": "{}",
                 "id": "t1", "preview": "audit", "subagent_type": "Explore"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "done", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "aaaa1111", "subagent_meta": {}}])
    out = cq.get_conversation(conn, "s1")
    # §4 1b adds parent linkage to EVERY linked spawn (additive): the holding
    # item is the main turn a1 (subagent_key=None, anchor uuid a1), the spawn id
    # is t1. No aaaa1111 thread bucket exists here, so 1c derives nothing.
    assert out["subagent_meta"] == {"aaaa1111": {
        "kind": "Explore", "parent_subagent_key": None,
        "spawn_uuid": "a1", "spawn_tool_use_id": "t1"}}
    entry = out["subagent_meta"]["aaaa1111"]
    assert "total_tokens" not in entry and "total_duration_ms" not in entry
    assert "total_tool_use_count" not in entry and "status" not in entry
    assert "totals_derived" not in entry


def test_coincidental_nonspawn_agent_id_does_not_corrupt_parent_linkage():
    """#218 I-B.5: a NON-spawn tool_result whose structured agent_id COLLIDES
    with a real spawn's child hash must not hijack that spawn's parent linkage.

    The structured-agent_id populate runs mid-harvest (before spawn_kind is
    complete) so it can't self-gate; the post-harvest prune drops any agent_link
    entry whose owning tool_use is not a spawn, mirroring the nested fallback's
    spawn gate. Here a real spawn `t1` (item a1) links child 'X', and a LATER
    non-spawn tool_use `t2` (item a2) coincidentally carries the same agent_id
    'X'. The parent-linkage loop is gated on `_aid in subagent_meta`, NOT spawn
    ownership, so without the prune `t2` overwrites the spawn's linkage with the
    wrong owner.

    Non-vacuity: pre-fix the linkage points at the non-spawn owner (a2 / t2)."""
    conn = _conn()
    # Real spawn t1 in main item a1; its child result carries structured agent 'X'.
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        ts="2026-06-01T00:00:00Z", byte_offset=0,
        blocks=[{"kind": "tool_use", "name": "Task", "input_summary": "{}",
                 "id": "t1", "preview": "audit", "subagent_type": "Explore"}])
    _seed_tool_result(conn, sid="s1", uuid="u1", ts="2026-06-01T00:00:01Z",
        source_path="a.jsonl",
        blocks=[{"kind": "tool_result", "text": "done", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "X", "subagent_meta": {}}])
    # A LATER NON-spawn tool_use t2 in a DIFFERENT main item a2 (a Read, no
    # subagent_type); its result coincidentally carries the SAME structured 'X'.
    _seed_assistant(conn, sid="s1", uuid="a2", msg_id="m2", req_id="r2",
        ts="2026-06-01T00:00:02Z", byte_offset=2,
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "id": "t2", "preview": "/x.py"}])
    _seed_tool_result(conn, sid="s1", uuid="u2", ts="2026-06-01T00:00:03Z",
        source_path="b.jsonl",
        blocks=[{"kind": "tool_result", "text": "agentId: X", "truncated": False,
                 "is_error": False, "tool_use_id": "t2", "agent_id": "X"}])
    out = cq.get_conversation(conn, "s1")
    # Exactly one keyed entry ('X'), anchored to the SPAWN (a1 / t1) — the
    # coincidental non-spawn owner (a2 / t2) is dropped by the prune.
    assert "X" in out["subagent_meta"]
    entry = out["subagent_meta"]["X"]
    assert entry["kind"] == "Explore"
    assert entry["spawn_tool_use_id"] == "t1"
    assert entry["spawn_uuid"] == "a1"


def test_grandchild_over_16kb_links_via_ingest_stamp():
    # #217 S1 / U6: a nested grandchild result whose agentId: trailer lands PAST
    # the 16 KB clip is stamped with a STRUCTURED block["agent_id"] at ingest, so
    # the kernel's structured-id consumer (b.pop("agent_id")) links it — even
    # though the clipped block["text"] no longer carries the agentId: trailer (the
    # read-time regex over text would have returned None -> a flat card). This
    # test seeds the post-ingest shape: clipped text WITHOUT the trailer + the
    # structured agent_id stamp, and asserts the grandchild links into
    # subagent_meta rather than degrading to a flat top-level card.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Task", "input_summary": "{}",
                 "id": "t1", "preview": "audit", "subagent_type": "Explore"}])
    clipped_text = "F" * 16000   # 16 KB clipped body — NO agentId: trailer in it
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": clipped_text, "truncated": True,
                 "full_length": 16500, "is_error": False, "tool_use_id": "t1",
                 "agent_id": "cccc3333",          # the ingest stamp (#217 S1 U6)
                 "subagent_meta": {"total_tokens": 100, "status": "completed"}}])
    out = cq.get_conversation(conn, "s1")
    # the grandchild LINKS — keyed by its agent_id in subagent_meta (not flat).
    assert "cccc3333" in out["subagent_meta"]
    entry = out["subagent_meta"]["cccc3333"]
    assert entry["kind"] == "Explore"
    assert entry["total_tokens"] == 100
    assert entry["spawn_tool_use_id"] == "t1"
    # the parser-only keys are pop-stripped off the rendered blocks.
    for it in out["items"]:
        for b in it["blocks"]:
            assert "agent_id" not in b and "subagent_meta" not in b


def test_subagent_meta_happy_path_and_block_keys_stripped():
    # Happy path: spawn + result with full meta. subagent_meta[<agent_id>]
    # carries the kind + every present metric field. The returned items'
    # tool_call/tool_result blocks must NOT leak the parser-only keys
    # (subagent_type / agent_id / subagent_meta) — the pop-strip.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Task", "input_summary": "{}",
                 "id": "t1", "preview": "audit", "subagent_type": "Explore"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "done", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "aaaa1111",
                 "subagent_meta": {"total_tokens": 23285,
                                   "total_duration_ms": 10668,
                                   "total_tool_use_count": 1,
                                   "status": "completed"}}])
    out = cq.get_conversation(conn, "s1")
    # §4 1b adds the parent-linkage fields (additive) to the authoritative-totals
    # entry; status/totals stay authoritative (no totals_derived).
    assert out["subagent_meta"] == {"aaaa1111": {
        "kind": "Explore", "total_tokens": 23285, "total_duration_ms": 10668,
        "total_tool_use_count": 1, "status": "completed",
        "parent_subagent_key": None, "spawn_uuid": "a1",
        "spawn_tool_use_id": "t1"}}
    assert "totals_derived" not in out["subagent_meta"]["aaaa1111"]
    # the spawn folded its result into a tool_call; NO parser-only keys leak on
    # any block of any item.
    items = out["items"]
    turn = next(it for it in items if it["kind"] == "assistant")
    call = next(b for b in turn["blocks"] if b["kind"] == "tool_call")
    assert call["result"]["text"] == "done"      # result folded in
    for it in items:
        for b in it["blocks"]:
            assert "subagent_type" not in b
            assert "agent_id" not in b
            assert "subagent_meta" not in b


def test_subagent_meta_untyped_general_purpose_spawn_gets_meta():
    # #225: an Agent spawn dispatched WITHOUT a subagent_type (default
    # general-purpose) must still get a subagent_meta entry. The spawn block
    # carries no subagent_type; the result carries the structured agent_id. The
    # kind defaults to "general-purpose" and the description is harvested from
    # the spawn input.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Agent", "input_summary": "{}",
                 "input": {"description": "Implement I-1 F3 analytics"},
                 "id": "t1", "preview": "Implement I-1 F3 analytics"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "done", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "aaaa1111",
                 "subagent_meta": {"status": "async_launched"}}])
    out = cq.get_conversation(conn, "s1")
    assert "aaaa1111" in out["subagent_meta"]
    entry = out["subagent_meta"]["aaaa1111"]
    assert entry["kind"] == "general-purpose"
    assert entry["description"] == "Implement I-1 F3 analytics"
    # §4 1b parent linkage still attaches (additive).
    assert entry["spawn_tool_use_id"] == "t1"
    assert entry["spawn_uuid"] == "a1"


def test_untyped_nonspawn_tool_with_agent_id_gets_no_meta():
    # #225 / #218 I-B.5: a NON-spawn tool (Read) carrying a description AND a
    # coincidental structured agent_id must NOT be treated as a spawn — the
    # name gate (Agent/Task only) excludes it, so no meta entry is keyed for it.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "input": {"description": "/x.py"},
                 "id": "t1", "preview": "/x.py"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "contents", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "bbbb2222"}])
    out = cq.get_conversation(conn, "s1")
    assert "bbbb2222" not in out["subagent_meta"]
    assert out["subagent_meta"] == {}


def test_subagent_meta_untyped_totals_derived_from_thread():
    # #225: with the entry now created, the existing usage-derivation pass fills
    # tokens/duration/tool-count from the untyped agent's own child thread.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        ts="2026-06-01T00:00:00Z",
        blocks=[{"kind": "tool_use", "name": "Agent", "input_summary": "{}",
                 "input": {"description": "Code-review I-1"},
                 "id": "t1", "preview": "Code-review I-1"}])
    _seed_tool_result(conn, sid="s1", uuid="u1", ts="2026-06-01T00:00:01Z",
        blocks=[{"kind": "tool_result", "text": "ok", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "cccc3333", "subagent_meta": {}}])
    # Child thread (two timestamped, costed assistant rows under agent-cccc3333).
    # Distinct byte_offset/line_offset so BOTH rows survive the
    # UNIQUE(source_path, byte_offset) INSERT OR IGNORE (same source_path).
    _seed_assistant_with_cost(conn, sid="s1", uuid="c1", msg_id="cm1", req_id="cr1",
        ts="2026-06-01T00:00:02Z", model=_MODEL,
        source_path="agent-cccc3333.jsonl", byte_offset=0, line_offset=0,
        inp=100, out=50, cc=0, cr=0,
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "id": "ct1", "preview": "x"}])
    _seed_assistant_with_cost(conn, sid="s1", uuid="c2", msg_id="cm2", req_id="cr2",
        ts="2026-06-01T00:00:09Z", model=_MODEL,
        source_path="agent-cccc3333.jsonl", byte_offset=1, line_offset=1,
        inp=10, out=20, cc=0, cr=0,
        blocks=[{"kind": "text", "text": "done"}])
    out = cq.get_conversation(conn, "s1")
    entry = out["subagent_meta"]["cccc3333"]
    assert entry["kind"] == "general-purpose"
    assert entry["description"] == "Code-review I-1"
    assert entry.get("totals_derived") is True
    assert entry["total_tool_use_count"] == 1          # the child Read
    assert entry["total_duration_ms"] == 7000          # 00:09 - 00:02 over the child bucket
    assert entry["total_tokens"] == 180                # 100+50 + 10+20


# ---- injected-meta classification (skill / command / context) ------------

def _meta_blocks(text):
    return _json.dumps([{"kind": "text", "text": text}])


def test_get_conversation_meta_skill_row_classified_with_name():
    c = _conn()
    body = "Base directory for this skill: /x/skills/brainstorming\n\n# Brainstorming Ideas"
    # a true meta row: entry_type='meta', text='' (parser), body in blocks
    _msg(c, session_id="s", uuid="m1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="meta", text="", blocks_json=_meta_blocks(body))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "meta"
    assert it["meta_kind"] == "skill"
    assert it["skill_name"] == "brainstorming"
    assert "Brainstorming Ideas" in it["text"]            # render body populated from blocks


def test_get_conversation_meta_command_and_context():
    c = _conn()
    _msg(c, session_id="s", uuid="m1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t1", entry_type="meta", text="",
         blocks_json=_meta_blocks("<command-name>clear</command-name>"))
    _msg(c, session_id="s", uuid="m2", source_path="/p/s.jsonl", byte_offset=1,
         timestamp_utc="t2", entry_type="meta", text="",
         blocks_json=_meta_blocks("## Git Context\n- branch: main"))
    items = cq.get_conversation(c, "s")["items"]
    by_uuid = {it["anchor"]["uuid"]: it for it in items}
    assert by_uuid["m1"]["meta_kind"] == "command" and by_uuid["m1"]["skill_name"] is None
    assert by_uuid["m2"]["meta_kind"] == "context" and by_uuid["m2"]["skill_name"] is None


# #186: a PRE-FIX human row whose body is a command-marker echo (seeded directly
# as entry_type='human', simulating a row ingested before the parser-level
# classification shipped) must be reclassified read-time to meta/command so it
# renders as a System-marker pill, drops from the rail, and never becomes the
# title — the read-time fallback for already-indexed rows.
def test_pre_fix_human_command_marker_reclassified_read_time():
    c = _conn()
    body = "<local-command-stdout>Set model to Fable 5</local-command-stdout>"
    _msg(c, session_id="s", uuid="h0", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text=body,
         blocks_json=_meta_blocks(body))
    _msg(c, session_id="s", uuid="h1", source_path="/p/s.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="human",
         text="the real first prompt", blocks_json=_meta_blocks("the real first prompt"))
    items = cq.get_conversation(c, "s")["items"]
    by_uuid = {it["anchor"]["uuid"]: it for it in items}
    # the pre-fix human command echo folds to meta/command read-time
    assert by_uuid["h0"]["kind"] == "meta"
    assert by_uuid["h0"]["meta_kind"] == "command"
    assert by_uuid["h0"]["skill_name"] is None
    # the next REAL human prompt is untouched and wins the title
    assert by_uuid["h1"]["kind"] == "human"
    title = cq._session_titles_map(c, ["s"])["s"]
    assert title == "the real first prompt"


# #188 Task A3: a slash-command invocation carrying a real prompt in
# <command-args> presents at READ TIME as a "You" turn (kind='human',
# text=args), with a `command_name` field derived from the BLOCKS (not the
# scalar text, which after migration holds args). This fixes display + outline +
# reader-title for EXISTING cached META rows with NO rebuild. /clear (empty args)
# stays a hidden command meta.
def test_read_time_promotes_legacy_meta_command_with_args():
    c = _conn()
    raw = ("<command-message>review:review</command-message>"
           "<command-name>/review</command-name>"
           "<command-args>Review feat/x vs main.</command-args>")
    # legacy shape: entry_type='meta', text='' (parser), raw wrapper in blocks
    _msg(c, session_id="s", uuid="u1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="meta", text="",
         blocks_json=_meta_blocks(raw))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "human"
    assert it["text"] == "Review feat/x vs main."
    assert it["command_name"] == "/review"


def test_read_time_post_migration_human_command_keeps_badge():
    # idempotent with ingest/migration: a row already promoted to entry_type=
    # 'human' with text=args still derives the command_name badge from its blocks
    c = _conn()
    raw = ("<command-name>/frontend-design</command-name>"
           "<command-args>do the thing</command-args>")
    _msg(c, session_id="s", uuid="u1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="do the thing", blocks_json=_meta_blocks(raw))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "human"
    assert it["text"] == "do the thing"
    assert it["command_name"] == "/frontend-design"


def test_read_time_empty_args_command_stays_meta():
    c = _conn()
    _msg(c, session_id="s", uuid="u1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="meta", text="",
         blocks_json=_meta_blocks("<command-name>/clear</command-name>"
                                  "<command-args></command-args>"))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "meta" and it["meta_kind"] == "command"
    # a non-promoted item carries no command_name (the badge is promotion-only)
    assert "command_name" not in it or it.get("command_name") is None


def test_read_time_plain_human_has_no_command_name():
    c = _conn()
    _msg(c, session_id="s", uuid="u1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="a normal prompt", blocks_json=_meta_blocks("a normal prompt"))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "human"
    assert it.get("command_name") is None


def test_outline_includes_promoted_command_as_human():
    c = _conn()
    raw = ("<command-name>/frontend-design</command-name>"
           "<command-args>Audit the reader UI.</command-args>")
    _msg(c, session_id="s", uuid="u1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="meta", text="",
         blocks_json=_meta_blocks(raw))
    outline = cq.get_conversation_outline(c, "s")
    t0 = outline["turns"][0]
    assert t0["kind"] == "human"
    assert t0["label"] == "Audit the reader UI."


def test_reader_title_from_promoted_command_read_time():
    # the in-conversation reader title (read-time) picks the promoted args even
    # for a legacy META row, with no rebuild (the LIST title needs migration 011
    # to flip entry_type — that split is intentional and covered separately).
    c = _conn()
    raw = ("<command-name>/frontend-design</command-name>"
           "<command-args>Audit the reader UI and file issues.</command-args>")
    _msg(c, session_id="s", uuid="u1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="meta", text="",
         blocks_json=_meta_blocks(raw))
    items = cq.get_conversation(c, "s")["items"]
    # the assembled first item presents as human with text=args — the client
    # deriveReaderTitle picks it (it's no longer a marker).
    assert items[0]["kind"] == "human"
    assert items[0]["text"] == "Audit the reader UI and file issues."


# #186 Task 1F: read-time ANSI stripping for rows already in the DB with raw
# `\x1b` (pre-fix, ingested before the ingest-layer strip). No ANSI survives into
# get_conversation prose / command <pre> body, get_conversation_outline labels,
# or _session_titles_map titles — but a Bash tool_result's ANSI is PRESERVED
# (the documented BashCard/AnsiText scope boundary).
def test_read_time_strips_ansi_but_preserves_bash_tool_result():
    c = _conn()
    # a PRE-FIX dirty human prompt: raw ESC[1m in the stored text + blocks
    dirty_title = "the \x1b[1mreal\x1b[22m first prompt"
    _msg(c, session_id="s", uuid="h1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text=dirty_title, blocks_json=_meta_blocks(dirty_title), cwd="/home/u/proj")
    # an assistant turn carrying dirty prose + a Bash tool_call whose folded
    # tool_result text carries SGR (must be PRESERVED for AnsiText).
    _msg(c, session_id="s", uuid="a1", source_path="/p/s.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="answer with \x1b[32mgreen\x1b[0m prose",
         blocks_json=_json.dumps([
             {"kind": "text", "text": "answer with \x1b[32mgreen\x1b[0m prose"},
             {"kind": "thinking", "text": "ponder \x1b[1mhard\x1b[22m"},
             {"kind": "tool_use", "name": "Bash", "id": "tu1",
              "input_summary": '{"command":"ls"}', "preview": "ls"},
         ]),
         model=_MODEL, msg_id="m1", req_id="r1", cwd="/home/u/proj")
    _msg(c, session_id="s", uuid="tr1", source_path="/p/s.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="tool_result", text="",
         blocks_json=_json.dumps([
             {"kind": "tool_result", "text": "out \x1b[31mERROR\x1b[0m line",
              "truncated": False, "is_error": False, "tool_use_id": "tu1"}]),
         cwd="/home/u/proj")
    _entry(c, source_path="/p/s.jsonl", line_offset=1, model=_MODEL,
           msg_id="m1", req_id="r1", inp=100, out=50)

    # title: no ANSI
    title = cq._session_titles_map(c, ["s"])["s"]
    assert "\x1b" not in title and "real" in title

    # outline labels: no ANSI
    outline = cq.get_conversation_outline(c, "s")
    for t in outline["turns"]:
        assert "\x1b" not in (t.get("label") or "")
        for ln in (t.get("thinking") or []):
            assert "\x1b" not in ln

    # reader page: prose / thinking stripped, Bash tool_result PRESERVED
    items = cq.get_conversation(c, "s")["items"]
    for it in items:
        assert "\x1b" not in (it.get("text") or "")
        for b in it["blocks"]:
            if b.get("kind") in ("text", "thinking"):
                assert "\x1b" not in (b.get("text") or "")
    # the Bash tool_result block text still carries its SGR (AnsiText boundary)
    asst = next(it for it in items if it["kind"] == "assistant")
    tool_call = next(b for b in asst["blocks"] if b.get("kind") == "tool_call")
    assert "\x1b[31m" in tool_call["result"]["text"], "Bash tool_result ANSI preserved"


def test_pre_fix_human_command_marker_with_media_stays_human():
    # the read-time all-text guard (Codex P1b): a human row mixing a marker text
    # block with a non-text (image) block must NOT reclassify — its user-authored
    # content is preserved.
    c = _conn()
    blocks = _json.dumps([
        {"kind": "text", "text": "<local-command-stdout>x</local-command-stdout>"},
        {"kind": "image", "media_type": "image/png", "bytes": 2, "index": 0},
    ])
    _msg(c, session_id="s", uuid="h0", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="<local-command-stdout>x</local-command-stdout>", blocks_json=blocks)
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "human"
    assert "meta_kind" not in it


def _set_reingest_pending(c):
    c.execute("INSERT INTO cache_meta(key, value) VALUES('conversation_reingest_pending','1') "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    c.commit()


def test_get_conversation_human_skill_preamble_read_time_fallback_only_while_pending():
    # A NOT-yet-reingested row: still entry_type='human' with the body in `text`.
    # The read-time fallback renders it as skill-meta ONLY while the 005 reingest
    # flag is pending (Codex code-review P1).
    c = _conn()
    _set_reingest_pending(c)
    body = "Base directory for this skill: /a/b/systematic-debugging\n\nbody"
    _msg(c, session_id="s", uuid="h1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="human", text=body, blocks_json=_meta_blocks(body))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "meta"
    assert it["meta_kind"] == "skill" and it["skill_name"] == "systematic-debugging"


def test_human_skill_preamble_stays_human_after_reingest_consumed():
    # Flag NOT pending (post-reingest steady state): a genuine human prompt that
    # merely STARTS WITH the skill preamble must stay a "You" turn, never a hidden
    # collapsed skill pill (the Codex code-review P1 false-positive guard).
    c = _conn()
    body = "Base directory for this skill: is what I'd name the function — thoughts?"
    _msg(c, session_id="s", uuid="h1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="human", text=body, blocks_json=_meta_blocks(body))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "human"
    assert "meta_kind" not in it
    # ...but a TRUE meta row still classifies even with the flag cleared.
    c2 = _conn()
    skill = "Base directory for this skill: /x/skills/brainstorming\n\nbody"
    _msg(c2, session_id="s", uuid="m1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="meta", text="", blocks_json=_meta_blocks(skill))
    it2 = cq.get_conversation(c2, "s")["items"][0]
    assert it2["kind"] == "meta" and it2["meta_kind"] == "skill"


def test_get_conversation_human_non_skill_stays_human():
    c = _conn()
    _msg(c, session_id="s", uuid="h1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="human", text="a real prompt",
         blocks_json=_meta_blocks("a real prompt"))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "human"
    assert "meta_kind" not in it


def test_meta_row_excluded_from_session_title():
    # title derivation must skip a meta skill body even if it sorts first
    c = _conn()
    skill = "Base directory for this skill: /x/skills/brainstorming\n\nbody"
    _msg(c, session_id="s", uuid="m1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t1", entry_type="meta", text="", blocks_json=_meta_blocks(skill))
    _msg(c, session_id="s", uuid="h1", source_path="/p/s.jsonl", byte_offset=1,
         timestamp_utc="t2", entry_type="human", text="Resolve the cache bug",
         blocks_json=_meta_blocks("Resolve the cache bug"))
    title = _list_conversations(c)["conversations"][0]["title"]
    assert title == "Resolve the cache bug"


def test_pre_reingest_human_skill_body_skipped_as_title_while_pending():
    # A not-yet-reingested skill body (still entry_type='human') that LEADS the
    # transcript must not become the rail title while the 005 flag is pending
    # (Codex code-review P2); derivation falls through to the real prompt.
    c = _conn()
    _set_reingest_pending(c)
    skill = "Base directory for this skill: /x/skills/using-superpowers\n\nbody"
    _msg(c, session_id="s", uuid="h0", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t1", entry_type="human", text=skill, blocks_json=_meta_blocks(skill))
    _msg(c, session_id="s", uuid="h1", source_path="/p/s.jsonl", byte_offset=1,
         timestamp_utc="t2", entry_type="human", text="Resolve the cache bug",
         blocks_json=_meta_blocks("Resolve the cache bug"))
    title = _list_conversations(c)["conversations"][0]["title"]
    assert title == "Resolve the cache bug"


# ---- skill-content nesting: fold a skill body into its Skill tool chip -------

_SKILL_BODY = "Base directory for this skill: /x/skills/brainstorming\n\n# Brainstorming"


def _seed_skill_triple(conn, *, sid="s1", tool_id="toolu_S",
                       source_tool_use_id="toolu_S", body=_SKILL_BODY):
    """A real Skill triple: an assistant turn with a Skill tool_use, its
    "Launching skill" tool_result, and the isMeta skill body row linking back
    via source_tool_use_id. Returns the body row's uuid."""
    _seed_assistant(conn, sid=sid, uuid="a1", msg_id="m1", req_id="r1",
        ts="2026-06-01T00:00:01Z",
        blocks=[{"kind": "tool_use", "name": "Skill",
                 "input_summary": '{"skill":"brainstorming"}',
                 "id": tool_id, "preview": "brainstorming"}])
    _seed_tool_result(conn, sid=sid, uuid="u-res", ts="2026-06-01T00:00:02Z",
        blocks=[{"kind": "tool_result", "text": "Launching skill: brainstorming",
                 "truncated": False, "is_error": False, "tool_use_id": tool_id}])
    _msg(conn, session_id=sid, uuid="u-body", source_path="a.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:03Z", entry_type="meta", text="",
         blocks_json=_meta_blocks(body), source_tool_use_id=source_tool_use_id)
    return "u-body"


def _find_skill_chip(items, tool_use_id):
    for it in items:
        if it["kind"] != "assistant":
            continue
        for b in it["blocks"]:
            if b.get("kind") == "tool_call" and b.get("tool_use_id") == tool_use_id:
                return it, b
    return None, None


def test_skill_body_folds_into_matching_tool_call():
    conn = _conn()
    body_uuid = _seed_skill_triple(conn)
    out = cq.get_conversation(conn, "s1")
    items = out["items"]
    # the standalone skill meta item is GONE (folded into the chip)
    assert not any(it["kind"] == "meta" and it.get("meta_kind") == "skill"
                   for it in items)
    # the Skill tool_call carries the body + skill name, "Launching" result cleared
    owner, chip = _find_skill_chip(items, "toolu_S")
    assert chip is not None
    assert chip["skill_body"].startswith("Base directory for this skill:")
    assert chip["skill_name"] == "brainstorming"
    assert chip["result"] is None
    # the body uuid joined the owner turn's member_uuids (jump anchor)
    assert body_uuid in owner["member_uuids"]
    # the internal threading field never leaks into the public item JSON
    assert all("_source_tool_use_id" not in it for it in items)


def test_unlinked_skill_body_stays_standalone():
    # A SessionStart-injected skill body: a true meta skill row with NO
    # source_tool_use_id -> no tooluse_index hit -> standalone pill (permanent).
    conn = _conn()
    _msg(conn, session_id="s1", uuid="m1", source_path="/p/s.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="meta", text="",
         blocks_json=_meta_blocks(_SKILL_BODY), source_tool_use_id=None)
    items = cq.get_conversation(conn, "s1")["items"]
    assert any(it["kind"] == "meta" and it.get("meta_kind") == "skill"
               for it in items)
    assert all("_source_tool_use_id" not in it for it in items)


def test_skill_body_no_matching_tool_use_stays_standalone():
    # source_tool_use_id present but resolves to no tool_use in the session
    # (the id-collision / orphan posture) -> standalone pill, never crash.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        ts="2026-06-01T00:00:01Z",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "id": "toolu_OTHER", "preview": "/x.py"}])
    _msg(conn, session_id="s1", uuid="u-body", source_path="a.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:03Z", entry_type="meta", text="",
         blocks_json=_meta_blocks(_SKILL_BODY), source_tool_use_id="toolu_MISSING")
    items = cq.get_conversation(conn, "s1")["items"]
    assert any(it["kind"] == "meta" and it.get("meta_kind") == "skill"
               for it in items)


def test_pre_reingest_null_column_skill_body_stays_standalone():
    # Pre-006 steady state: a paired skill body still has NULL source_tool_use_id
    # (the column add landed but the reingest hasn't run). It must fall back to
    # the standalone pill purely on the NULL column (no flag gates this).
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        ts="2026-06-01T00:00:01Z",
        blocks=[{"kind": "tool_use", "name": "Skill",
                 "input_summary": '{"skill":"brainstorming"}',
                 "id": "toolu_S", "preview": "brainstorming"}])
    _msg(conn, session_id="s1", uuid="u-body", source_path="a.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:03Z", entry_type="meta", text="",
         blocks_json=_meta_blocks(_SKILL_BODY), source_tool_use_id=None)
    items = cq.get_conversation(conn, "s1")["items"]
    assert any(it["kind"] == "meta" and it.get("meta_kind") == "skill"
               for it in items)
    # and the Skill chip keeps its own (request-only) shape, no skill_body
    _owner, chip = _find_skill_chip(items, "toolu_S")
    assert chip is not None
    assert "skill_body" not in chip


# ---------------------------------------------------------------------------
# #177 Session 1: enriched data contract surfaced in the reader payload.
# Per-turn token usage (a NEW _turn_usage_map, NOT touching _turn_cost_map),
# stop_reason / attribution (tail-appended columns), structured tool input
# pass-through, and result.full_length. All ADDITIVE — no existing key changes.
# ---------------------------------------------------------------------------

# ---- 2.1: _turn_usage_map + token stamping --------------------------------
def test_turn_item_carries_tokens_from_session_entries():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="q")
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="answer", model=_MODEL, msg_id="m1", req_id="r1")
    # the SAME deduped session_entries row cost is computed from
    _entry(c, source_path="a.jsonl", line_offset=1, model=_MODEL,
           msg_id="m1", req_id="r1", inp=100, out=20, cc=5, cr=3)
    out = cq.get_conversation(c, "s1")
    turn = [it for it in out["items"]
            if it["kind"] == "assistant" and "tokens" in it][0]
    assert turn["tokens"] == {"input": 100, "output": 20,
                              "cache_creation": 5, "cache_read": 3}


def test_turn_without_session_entries_omits_tokens():
    # An assistant turn whose (msg_id, req_id) has NO session_entries row: no
    # tokens key (absent, not zero-filled), and cost_usd stays 0.0.
    c = _conn()
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="answer", model=_MODEL, msg_id="m1", req_id="r1")
    out = cq.get_conversation(c, "s1")
    turn = [it for it in out["items"] if it["kind"] == "assistant"][0]
    assert "tokens" not in turn
    assert turn["cost_usd"] == 0.0


def test_null_msg_id_assistant_never_carries_tokens():
    # A _build_simple assistant (null msg_id) has no turn key -> no usage join ->
    # never a tokens key (the usage stamp lives only in the turn-cost loop).
    c = _conn()
    _msg(c, session_id="s1", uuid="anull", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="no turn key", model=_MODEL, msg_id=None, req_id=None)
    out = cq.get_conversation(c, "s1")
    turn = [it for it in out["items"] if it["kind"] == "assistant"][0]
    assert "tokens" not in turn
    assert turn["cost_usd"] == 0.0


_RAW_COST_OVERRIDE = 0.4242


def test_raw_cost_override_row_still_surfaces_tokens_and_raw_cost():
    # The Codex P1 "same source row, NOT same arithmetic" guard: a
    # session_entries row carrying cost_usd_raw AND token columns. tokens come
    # from the row; cost_usd equals the raw override (token-derived math is
    # bypassed by the helper) — so the two are deliberately NOT equal, and this
    # test asserts NEITHER a token-derived cost NOR token==cost.
    c = _conn()
    _seed_assistant_with_cost(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "text", "text": "answer"}], model=_MODEL,
        inp=100, out=20, cc=5, cr=3, cost_usd_raw=_RAW_COST_OVERRIDE)
    out = cq.get_conversation(c, "s1")
    turn = [it for it in out["items"]
            if it["kind"] == "assistant" and "tokens" in it][0]
    assert turn["tokens"]["input"] == 100 and turn["tokens"]["output"] == 20
    assert turn["cost_usd"] == round(_RAW_COST_OVERRIDE, 6)   # the raw override, not f(tokens)


def test_search_hit_still_returns_numeric_cost_usd():
    # Sibling-map isolation (#177): _turn_usage_map is separate from
    # _turn_cost_map, which the search path's _attach_costs still consumes for a
    # numeric cost. A search hit must still carry a numeric cost_usd.
    c = _conn()
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="the token limit resets hourly", model=_MODEL,
         msg_id="m1", req_id="r1", cwd="/home/u/proj")
    _entry(c, source_path="a.jsonl", line_offset=0, model=_MODEL,
           msg_id="m1", req_id="r1", inp=1000, out=500)
    out = cq.search_conversations(c, "token", fts_available=False)
    assert out["hits"], "expected at least one hit"
    hit = out["hits"][0]
    assert isinstance(hit["cost_usd"], (int, float))
    assert hit["cost_usd"] > 0


# ---- 2.2: stop_reason / attribution threading (tail-appended) -------------
def test_turn_surfaces_stop_reason_and_attribution():
    c = _conn()
    _seed_assistant_with_cost(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "text", "text": "answer"}], model=_MODEL,
        stop_reason="end_turn", attribution_skill="superpowers:brainstorming",
        attribution_plugin="superpowers")
    turn = [it for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"][0]
    assert turn["stop_reason"] == "end_turn"
    assert turn["attribution_skill"] == "superpowers:brainstorming"
    assert turn["attribution_plugin"] == "superpowers"


def test_stop_reason_is_last_non_null_across_fragments():
    # Two fragments share (m1,r1): the SEED fragment has stop_reason=None, the
    # later (prose) fragment carries the terminal 'tool_use'. last-non-null wins.
    c = _conn()
    _msg(c, session_id="s1", uuid="a1a", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant", text="",
         blocks_json=_json.dumps([{"kind": "thinking", "text": "..."}]),
         model=_MODEL, msg_id="m1", req_id="r1", stop_reason=None)
    _msg(c, session_id="s1", uuid="a1b", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="assistant",
         text="done",
         blocks_json=_json.dumps([{"kind": "text", "text": "done"}]),
         model=_MODEL, msg_id="m1", req_id="r1", stop_reason="tool_use")
    turn = [it for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"][0]
    assert turn["stop_reason"] == "tool_use"


def test_stop_reason_last_non_null_keeps_earlier_when_later_is_null():
    # Reverse ordering: the SEED fragment carries the reason; a LATER fragment is
    # null. last-non-null must KEEP the seed value, never blank it.
    c = _conn()
    _msg(c, session_id="s1", uuid="a1a", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="first",
         blocks_json=_json.dumps([{"kind": "text", "text": "first"}]),
         model=_MODEL, msg_id="m1", req_id="r1", stop_reason="end_turn")
    _msg(c, session_id="s1", uuid="a1b", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="assistant", text="",
         blocks_json=_json.dumps([{"kind": "thinking", "text": "..."}]),
         model=_MODEL, msg_id="m1", req_id="r1", stop_reason=None)
    turn = [it for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"][0]
    assert turn["stop_reason"] == "end_turn"


def test_stop_reason_and_attribution_absent_when_null():
    # No stop_reason / attribution on the row -> the keys are omitted, never
    # emitted as null (the absent-when-absent contract).
    c = _conn()
    _seed_assistant_with_cost(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "text", "text": "answer"}], model=_MODEL)
    turn = [it for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"][0]
    assert "stop_reason" not in turn
    assert "attribution_skill" not in turn
    assert "attribution_plugin" not in turn


def test_build_simple_null_msg_id_assistant_surfaces_stop_reason():
    # A null-msg_id assistant routes to _build_simple; its stop_reason /
    # attribution must still surface (the _build_simple tail-unpack path).
    c = _conn()
    _msg(c, session_id="s1", uuid="anull", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="no turn key", model=_MODEL, msg_id=None, req_id=None,
         stop_reason="max_tokens", attribution_skill="sk", attribution_plugin="pl")
    turn = [it for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"][0]
    assert turn["stop_reason"] == "max_tokens"
    assert turn["attribution_skill"] == "sk"
    assert turn["attribution_plugin"] == "pl"


def test_human_item_never_carries_stop_reason():
    # stop_reason / attribution are assistant-only — a human item must not carry
    # them even if the columns were somehow populated.
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi",
         stop_reason="end_turn")
    item = cq.get_conversation(c, "s1")["items"][0]
    assert item["kind"] == "human"
    assert "stop_reason" not in item


def test_tail_appended_columns_do_not_shift_cwd_branch_positions():
    # The tail-append must NOT disturb _latest(logical, 10/11) (cwd/git_branch).
    # A turn whose cwd/branch are populated must still surface project_label +
    # git_branch correctly.
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi",
         cwd="/home/u/myproj", git_branch="feature-x")
    out = cq.get_conversation(c, "s1")
    assert out["project_label"] == "myproj"
    assert out["git_branch"] == "feature-x"


# ---- 2.3: input / input_truncated pass-through + result.full_length -------
def test_input_keys_survive_to_tool_call():
    # input / input_truncated ride through blocks_json -> the Phase-3
    # tool_use->tool_call sweep (renames kind, moves id) and Phase-4b (skill
    # fold) must NOT strip them.
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Edit", "input_summary": "{}",
                 "input": {"file_path": "/a.py", "old_string": "x"},
                 "input_truncated": False, "id": "t1", "preview": "/a.py"}])
    out = cq.get_conversation(c, "s1")
    calls = [b for it in out["items"] if it["kind"] == "assistant"
             for b in it["blocks"] if b.get("kind") == "tool_call"]
    assert calls, "expected a tool_call block"
    assert calls[0]["input"] == {"file_path": "/a.py", "old_string": "x"}
    assert calls[0]["input_truncated"] is False


def test_input_truncated_flag_survives():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Write", "input_summary": "{}",
                 "input": {"content": "clipped…"}, "input_truncated": True,
                 "id": "t1", "preview": "x"}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert call["input_truncated"] is True


def test_result_carries_full_length():
    # A tool_use + matching tool_result whose block carries full_length: the
    # Phase-2 fold must copy full_length into use_block["result"].
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "input": {"file_path": "/x"}, "input_truncated": False,
                 "id": "t1", "preview": "/x"}])
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "BODY", "truncated": True,
                 "full_length": 99999, "is_error": False, "tool_use_id": "t1"}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"]
            if b.get("kind") == "tool_call" and b.get("result")][0]
    assert call["result"]["full_length"] == 99999
    assert call["result"]["truncated"] is True
    assert call["result"]["text"] == "BODY"


def test_result_full_length_none_when_absent():
    # A pre-enrichment tool_result block lacking full_length -> the folded
    # result carries full_length: None (the .get default), never KeyErrors.
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "id": "t1", "preview": "/x"}])
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "B", "truncated": False,
                 "is_error": False, "tool_use_id": "t1"}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"]
            if b.get("kind") == "tool_call" and b.get("result")][0]
    assert call["result"]["full_length"] is None


def test_ask_answers_surface_on_tool_call():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "AskUserQuestion", "input_summary": "{}",
                 "input": {"questions": []}, "input_truncated": False,
                 "id": "t1", "preview": "Q?"}])
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "...", "is_error": False,
                 "tool_use_id": "t1",
                 "ask_answers": {"Q?": "Comprehensive"},
                 "ask_annotations": {"Q?": {"notes": "n"}}}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert call["answers"] == {"Q?": "Comprehensive"}
    assert call["annotations"] == {"Q?": {"notes": "n"}}


def test_ask_answers_never_leak_on_orphan_result():
    # A tool_result whose tool_use_id matches NO request stays a standalone
    # orphan item; its internal ask_* keys must be stripped from public JSON.
    c = _conn()
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "x", "is_error": False,
                 "tool_use_id": "nomatch",
                 "ask_answers": {"Q": "A"}}])
    out = cq.get_conversation(c, "s1")
    for it in out["items"]:
        for b in it["blocks"]:
            assert "ask_answers" not in b
            assert "ask_annotations" not in b


def test_tool_call_without_ask_answers_has_no_answers_key():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "input": {"file_path": "/x"}, "input_truncated": False,
                 "id": "t1", "preview": "/x"}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert "answers" not in call
    assert "annotations" not in call


# ---------------------------------------------------------------------------
# #177 S3: Bash stderr/interrupted Phase-1-pop / Phase-3-stamp onto tool_call.
# Mirrors the ask_answers join: the parser stashed bash_stderr/bash_interrupted
# on the tool_result block; Phase 1 pops them into bash_link keyed by
# tool_use_id; Phase 3 stamps call.stderr/call.interrupted as siblings of
# `result`. The split must survive even when the Phase-2 fold SKIPS the result
# row (orphan / multi-owner / mixed) — exactly the class the pattern exists for.
# ---------------------------------------------------------------------------
def test_bash_streams_surface_on_tool_call():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Bash", "input_summary": "{}",
                 "input": {"command": "ls"}, "input_truncated": False,
                 "id": "t1", "preview": "ls"}])
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "out\nboom", "is_error": True,
                 "tool_use_id": "t1",
                 "bash_stderr": "boom", "bash_interrupted": True}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert call["stderr"] == "boom"
    assert call["interrupted"] is True


def test_bash_streams_stamped_on_tool_call_even_when_fold_skipped():
    # The tool_result row carries a NON-result block alongside the result block,
    # so the Phase-2 fold SKIPS it (result stays standalone). The Phase-1-pop /
    # Phase-3-stamp must still put stderr/interrupted on the matching tool_call —
    # this is the whole reason for the pattern (the fold is the wrong carrier).
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Bash", "input_summary": "{}",
                 "input": {"command": "x"}, "input_truncated": False,
                 "id": "toolu_b", "preview": "x"}])
    _seed_tool_result(c, sid="s1", uuid="r1",
        blocks=[{"kind": "tool_result", "text": "out\nerr", "is_error": False,
                 "tool_use_id": "toolu_b",
                 "bash_stderr": "err", "bash_interrupted": True},
                {"kind": "text", "text": "sibling block defeats the fold"}])
    detail = cq.get_conversation(c, "s1")
    call = [b for it in detail["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert call["stderr"] == "err"
    assert call["interrupted"] is True
    # the result row did NOT fold (mixed row) — it stays standalone, and the
    # request-only tool_call carries the stamp despite result being None.
    assert call["result"] is None
    assert any(it["kind"] == "tool_result" for it in detail["items"])
    # private keys never leak into ANY emitted block:
    dumped = _json.dumps(detail)
    assert "bash_stderr" not in dumped
    assert "bash_interrupted" not in dumped


def test_bash_streams_never_leak_on_orphan_result():
    # A tool_result whose tool_use_id matches NO request stays standalone; its
    # internal bash_* keys must be stripped from public JSON (Phase-1 pop).
    c = _conn()
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "x", "is_error": False,
                 "tool_use_id": "nomatch",
                 "bash_stderr": "boom", "bash_interrupted": True}])
    out = cq.get_conversation(c, "s1")
    for it in out["items"]:
        for b in it["blocks"]:
            assert "bash_stderr" not in b
            assert "bash_interrupted" not in b


def test_tool_call_without_bash_streams_has_no_stderr_key():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "input": {"file_path": "/x"}, "input_truncated": False,
                 "id": "t1", "preview": "/x"}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert "stderr" not in call
    assert "interrupted" not in call


# ---------------------------------------------------------------------------
# Task* checklist fold (_fold_task_runs): the live to-do mechanism. State spans
# the whole session, keyed on the explicit (never-reused) task id; the running
# todos[] snapshot is stamped onto each Task* run's FIRST tool_call.
# ---------------------------------------------------------------------------
def _task_use(name, tuid, **inp):
    return {"kind": "tool_use", "name": name, "input_summary": "{}",
            "input": inp, "input_truncated": False, "id": tuid,
            "preview": inp.get("subject") or inp.get("status") or ""}


def _task_res(tuid, **extra):
    return {"kind": "tool_result", "text": "ok", "is_error": False,
            "tool_use_id": tuid, **extra}


def test_task_fold_stamps_snapshot_on_first_call_of_run():
    # NOTE: conversation_messages has UNIQUE(source_path, byte_offset) and
    # _seed_tool_result hardcodes byte_offset=1, so distinct result rows must
    # carry distinct source_path values (same disambiguation the existing
    # parallel-result test uses) or the second INSERT OR IGNORE silently drops.
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="t1",
        blocks=[_task_use("TaskCreate", "c1", subject="Alpha", activeForm="Alphaing"),
                _task_use("TaskCreate", "c2", subject="Beta", activeForm="Betaing")])
    _seed_tool_result(c, sid="s1", uuid="u1", ts="t2", source_path="r1.jsonl", blocks=[_task_res("c1", task_id="1")])
    _seed_tool_result(c, sid="s1", uuid="u2", ts="t3", source_path="r2.jsonl", blocks=[_task_res("c2", task_id="2")])
    _seed_assistant(c, sid="s1", uuid="a2", msg_id="m2", req_id="r2", ts="t4", source_path="t2.jsonl",
        blocks=[_task_use("TaskUpdate", "u3id", taskId="1", status="in_progress")])
    _seed_tool_result(c, sid="s1", uuid="u3", ts="t5", source_path="r3.jsonl", blocks=[_task_res("u3id", task_id="1")])
    items = cq.get_conversation(c, "s1")["items"]
    calls = [b for it in items if it["kind"] == "assistant"
             for b in it["blocks"] if b.get("kind") == "tool_call"]
    snap1 = calls[0]["task_snapshot"]
    assert [(t["content"], t["status"]) for t in snap1] == [("Alpha", "pending"), ("Beta", "pending")]
    assert snap1[0]["activeForm"] == "Alphaing"
    assert "task_snapshot" not in calls[1]
    snap2 = calls[2]["task_snapshot"]
    assert [(t["content"], t["status"]) for t in snap2] == [("Alpha", "in_progress"), ("Beta", "pending")]


def test_task_fold_drops_deleted_tasks():
    # distinct source_path per row to dodge UNIQUE(source_path, byte_offset).
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="t1",
        blocks=[_task_use("TaskCreate", "c1", subject="Alpha", activeForm="A"),
                _task_use("TaskCreate", "c2", subject="Beta", activeForm="B")])
    _seed_tool_result(c, sid="s1", uuid="u1", ts="t2", source_path="r1.jsonl", blocks=[_task_res("c1", task_id="1")])
    _seed_tool_result(c, sid="s1", uuid="u2", ts="t3", source_path="r2.jsonl", blocks=[_task_res("c2", task_id="2")])
    _seed_assistant(c, sid="s1", uuid="a2", msg_id="m2", req_id="r2", ts="t4", source_path="t2.jsonl",
        blocks=[_task_use("TaskUpdate", "d1", taskId="1", status="deleted")])
    _seed_tool_result(c, sid="s1", uuid="u3", ts="t5", source_path="r3.jsonl", blocks=[_task_res("d1", task_id="1")])
    calls = [b for it in cq.get_conversation(c, "s1")["items"] if it["kind"] == "assistant"
             for b in it["blocks"] if b.get("kind") == "tool_call"]
    assert [t["content"] for t in calls[-1]["task_snapshot"]] == ["Beta"]


def test_task_fold_tasklist_seeds_snapshot_from_result():
    # reviewer adj. 1: TaskList toolUseResult shape VERIFIED against real data
    # ({"tasks":[{id,subject,status,blockedBy}]}); the reseed path is exercised
    # here through the parser-stashed task_list link.
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="t1",
        blocks=[_task_use("TaskList", "l1")])
    _seed_tool_result(c, sid="s1", uuid="u1", ts="t2",
        blocks=[_task_res("l1", task_list=[
            {"id": "1", "subject": "X", "status": "completed"},
            {"id": "2", "subject": "Y", "status": "pending"}])])
    call = [b for it in cq.get_conversation(c, "s1")["items"] if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert [(t["content"], t["status"]) for t in call["task_snapshot"]] == [("X", "completed"), ("Y", "pending")]


def test_task_internal_keys_never_leak():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="t1",
        blocks=[_task_use("TaskCreate", "c1", subject="Alpha", activeForm="A")])
    _seed_tool_result(c, sid="s1", uuid="u1", ts="t2", blocks=[_task_res("c1", task_id="1")])
    for it in cq.get_conversation(c, "s1")["items"]:
        for b in it["blocks"]:
            assert "task_id" not in b and "task_list" not in b


def test_non_task_run_has_no_snapshot():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="t1",
        blocks=[{"kind": "tool_use", "name": "Read", "input_summary": "{}",
                 "input": {"file_path": "/x"}, "input_truncated": False, "id": "t1", "preview": "/x"}])
    call = [b for it in cq.get_conversation(c, "s1")["items"] if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert "task_snapshot" not in call


def test_task_fold_scopes_per_subagent():
    # Two parallel subagents each run their OWN checklist with DISJOINT task ids
    # (the real shape: agent A creates #7..#8, agent B creates #1..#2). A single
    # shared fold state would bleed one subagent's tasks into the other's card;
    # scoping by subagent_key keeps each thread's snapshot to its own tasks.
    c = _conn()
    # subagent A (source_path agent-aaaa1111.jsonl -> subagent_key "aaaa1111")
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="t1",
        source_path="agent-aaaa1111.jsonl",
        blocks=[_task_use("TaskCreate", "ca7", subject="Alpha7"),
                _task_use("TaskCreate", "ca8", subject="Alpha8")])
    _seed_tool_result(c, sid="s1", uuid="ua7", ts="t2", source_path="ra7.jsonl", blocks=[_task_res("ca7", task_id="7")])
    _seed_tool_result(c, sid="s1", uuid="ua8", ts="t3", source_path="ra8.jsonl", blocks=[_task_res("ca8", task_id="8")])
    # subagent B (source_path agent-bbbb2222.jsonl -> subagent_key "bbbb2222")
    _seed_assistant(c, sid="s1", uuid="b1", msg_id="m2", req_id="r2", ts="t4",
        source_path="agent-bbbb2222.jsonl",
        blocks=[_task_use("TaskCreate", "cb1", subject="Beta1"),
                _task_use("TaskCreate", "cb2", subject="Beta2")])
    _seed_tool_result(c, sid="s1", uuid="ub1", ts="t5", source_path="rb1.jsonl", blocks=[_task_res("cb1", task_id="1")])
    _seed_tool_result(c, sid="s1", uuid="ub2", ts="t6", source_path="rb2.jsonl", blocks=[_task_res("cb2", task_id="2")])
    items = cq.get_conversation(c, "s1")["items"]
    snaps = {}
    for it in items:
        if it["kind"] != "assistant":
            continue
        for b in it["blocks"]:
            if b.get("kind") == "tool_call" and "task_snapshot" in b:
                snaps[it["subagent_key"]] = [t["content"] for t in b["task_snapshot"]]
                break
    assert snaps["aaaa1111"] == ["Alpha7", "Alpha8"]
    assert snaps["bbbb2222"] == ["Beta1", "Beta2"]


def test_task_fold_omits_snapshot_when_no_create_recognized():
    # Degradation guard: a Task* run whose create results carry NO id (a future
    # unhandled result shape, or pre-fix legacy rows) must NOT stamp an empty
    # snapshot — the frontend then falls back to generic chips instead of a
    # misleading "0 / 0" card. The tell is the ABSENCE of the task_snapshot key.
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1", ts="t1",
        blocks=[_task_use("TaskCreate", "c1", subject="Alpha")])
    # result row carries no task_id (unrecognized shape) -> empty task_link
    _seed_tool_result(c, sid="s1", uuid="u1", ts="t2", source_path="r1.jsonl", blocks=[_task_res("c1")])
    _seed_assistant(c, sid="s1", uuid="a2", msg_id="m2", req_id="r2", ts="t3", source_path="t2.jsonl",
        blocks=[_task_use("TaskUpdate", "u2", taskId="1", status="completed")])
    _seed_tool_result(c, sid="s1", uuid="u3", ts="t4", source_path="r3.jsonl", blocks=[_task_res("u2")])
    calls = [b for it in cq.get_conversation(c, "s1")["items"] if it["kind"] == "assistant"
             for b in it["blocks"] if b.get("kind") == "tool_call"]
    assert calls, "expected the Task* tool_calls to survive"
    assert all("task_snapshot" not in b for b in calls)


# ---------------------------------------------------------------------------
# #178: on-demand "load full" kernels. locate_tool_payload finds the JSONL line
# holding a tool_use (which='input') or tool_result (which='result') by an
# instr() prefilter (NOT LIKE — tool_use_ids contain '_', a LIKE wildcard) +
# exact match; read_full_payload re-reads that raw line from disk and returns
# the full un-capped input dict or result text + Bash stderr. The cache stores
# only capped text, so the full body is always re-derived here (the #178 point).
# ---------------------------------------------------------------------------
def test_locate_tool_payload_uses_instr_not_like():
    # tool_use_id contains '_' (a LIKE wildcard). instr() must match it
    # literally and NOT match a near-miss id where '_' stood in for another char.
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a", msg_id="m1", req_id="r1",
        source_path="/p.jsonl", byte_offset=10,
        blocks=[{"kind": "tool_use", "name": "Edit", "input_summary": "{}",
                 "input": {"file_path": "/f.py", "old_string": "a", "new_string": "b"},
                 "input_truncated": False, "id": "toolu_abc", "preview": "/f.py"}])
    assert cq.locate_tool_payload(c, "s1", "toolu_abc", "input") == ("/p.jsonl", 10)
    # 'tooluXabc' would match 'toolu_abc' under LIKE (the '_' wildcard); instr
    # is literal so it must NOT resolve.
    assert cq.locate_tool_payload(c, "s1", "tooluXabc", "input") is None
    # no tool_result row carries this id -> which='result' is None.
    assert cq.locate_tool_payload(c, "s1", "toolu_abc", "result") is None


def test_locate_tool_payload_finds_result_row():
    c = _conn()
    _seed_tool_result(c, sid="s1", uuid="u1", source_path="/r.jsonl",
        blocks=[{"kind": "tool_result", "text": "out", "is_error": False,
                 "tool_use_id": "toolu_res"}])
    # _seed_tool_result hard-codes byte_offset=1.
    assert cq.locate_tool_payload(c, "s1", "toolu_res", "result") == ("/r.jsonl", 1)
    assert cq.locate_tool_payload(c, "s1", "toolu_res", "input") is None


def test_locate_tool_payload_unknown_id_is_none():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a", msg_id="m1", req_id="r1",
        source_path="/p.jsonl", byte_offset=0,
        blocks=[{"kind": "tool_use", "name": "Bash", "input_summary": "{}",
                 "input": {"command": "ls"}, "input_truncated": False,
                 "id": "toolu_b", "preview": "ls"}])
    assert cq.locate_tool_payload(c, "s1", "toolu_missing", "input") is None


def test_read_full_payload_input_beyond_leaf_cap(tmp_path):
    # The full input dict is re-derived from the raw JSONL line, so the
    # 8000-char _INPUT_LEAF_CAP that bounds the cached input never applies here.
    line = _json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "toolu_e",
         "input": {"file_path": "/f.py", "old_string": "X" * 9000, "new_string": "Y"}},
    ]}}).encode() + b"\n"
    p = tmp_path / "s.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    got = cq.read_full_payload(str(p), 0, "toolu_e", "input")
    assert got["which"] == "input"
    assert got["tool_use_id"] == "toolu_e"
    assert got["input"]["old_string"] == "X" * 9000   # FULL, beyond the leaf cap
    assert got["full_length"] > 9000
    assert got["truncated"] is False


def test_read_full_payload_result_with_bash_stderr(tmp_path):
    line = _json.dumps({
        "toolUseResult": {"stdout": "out\n", "stderr": "boom", "interrupted": False},
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_b",
             "content": [{"type": "text", "text": "out\nboom"}], "is_error": True},
        ]}}).encode() + b"\n"
    p = tmp_path / "r.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    got = cq.read_full_payload(str(p), 0, "toolu_b", "result")
    assert got["which"] == "result"
    assert got["text"] == "out\nboom"
    assert got["is_error"] is True
    assert got["stderr"] == "boom"
    assert got["truncated"] is False
    # #217 S1 / U5: a short (sub-ceiling) stderr reports stderr_truncated False —
    # the contract is now HONEST about the per-stream stderr bound, not just text.
    assert got["stderr_truncated"] is False


def test_read_full_payload_emits_stderr_truncated(tmp_path):
    # #217 S1 / U5 (data-contract honesty): the `text` stream and the Bash
    # `stderr` stream are each bounded to _FULL_PAYLOAD_CEILING INDEPENDENTLY, so
    # `truncated` (which describes only `text`) cannot tell the client whether
    # `stderr` was clipped. A stderr longer than the ceiling must surface
    # stderr_truncated=True (and the served stderr is clipped to the ceiling),
    # while `truncated` (the text stream) stays False because the text is short.
    big_err = "E" * (cq._FULL_PAYLOAD_CEILING + 123)
    line = _json.dumps({
        "toolUseResult": {"stdout": "ok\n", "stderr": big_err, "interrupted": False},
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_se",
             "content": [{"type": "text", "text": "short"}], "is_error": True},
        ]}}).encode() + b"\n"
    p = tmp_path / "se.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    got = cq.read_full_payload(str(p), 0, "toolu_se", "result")
    assert got["which"] == "result"
    assert got["text"] == "short"
    assert got["truncated"] is False              # the TEXT stream is short
    assert len(got["stderr"]) == cq._FULL_PAYLOAD_CEILING   # stderr per-stream bound
    assert got["stderr_truncated"] is True        # the STDERR stream was clipped


def test_read_full_payload_no_stderr_omits_stderr_truncated(tmp_path):
    # A result with NO stderr stream must NOT carry an stderr_truncated key (the
    # flag is emitted only when stderr is present, mirroring `stderr` itself).
    line = _json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_ne",
         "content": [{"type": "text", "text": "out"}]}]}}).encode() + b"\n"
    p = tmp_path / "ne.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    got = cq.read_full_payload(str(p), 0, "toolu_ne", "result")
    assert "stderr" not in got
    assert "stderr_truncated" not in got


def test_read_full_payload_seeks_to_byte_offset(tmp_path):
    # Two lines in one file; the second is the target. read_full_payload must
    # seek the given byte_offset and read THAT line.
    first = _json.dumps({"message": {"content": []}}).encode() + b"\n"
    second = _json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "toolu_2", "input": {"k": "v"}}]}}).encode() + b"\n"
    p = tmp_path / "multi.jsonl"
    with open(p, "wb") as fh:
        fh.write(first)
        fh.write(second)
    got = cq.read_full_payload(str(p), len(first), "toolu_2", "input")
    assert got is not None and got["input"] == {"k": "v"}


def test_read_full_payload_source_gone_returns_none(tmp_path):
    assert cq.read_full_payload(str(tmp_path / "missing.jsonl"), 0, "x", "result") is None


def test_read_full_payload_id_absent_in_line_returns_none(tmp_path):
    line = _json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "toolu_other", "input": {}}]}}).encode() + b"\n"
    p = tmp_path / "s.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    assert cq.read_full_payload(str(p), 0, "toolu_missing", "input") is None


def test_read_full_payload_result_huge_hits_ceiling(tmp_path):
    big = "z" * (cq._FULL_PAYLOAD_CEILING + 100)
    line = _json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": "toolu_big",
         "content": [{"type": "text", "text": big}]}]}}).encode() + b"\n"
    p = tmp_path / "big.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    got = cq.read_full_payload(str(p), 0, "toolu_big", "result")
    assert got["full_length"] == len(big)
    assert len(got["text"]) == cq._FULL_PAYLOAD_CEILING
    assert got["truncated"] is True


def test_read_full_payload_input_single_giant_leaf_hits_ceiling(tmp_path):
    # A single string leaf larger than the ceiling: the returned input dict MUST
    # serialize within _FULL_PAYLOAD_CEILING and truncated MUST be True.
    big = "X" * (cq._FULL_PAYLOAD_CEILING + 5000)
    line = _json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "toolu_e",
         "input": {"file_path": "/f.py", "old_string": big, "new_string": "Y"}},
    ]}}).encode() + b"\n"
    p = tmp_path / "s.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    got = cq.read_full_payload(str(p), 0, "toolu_e", "input")
    assert len(_json.dumps(got["input"], ensure_ascii=False)) <= cq._FULL_PAYLOAD_CEILING
    assert got["truncated"] is True
    # full_length describes the UN-capped input (so the UI can show "X of Y").
    assert got["full_length"] > cq._FULL_PAYLOAD_CEILING


def test_read_full_payload_input_many_sub_ceiling_leaves_aggregate(tmp_path):
    # Many leaves that are EACH below the ceiling but TOGETHER serialize past it.
    # This is the aggregate-guard case: a pure per-leaf clip (the pre-fix
    # behavior) would leave every leaf un-clipped and the dict would serialize to
    # ~2 MB while only flipping truncated=True (no actual shrink). The shared
    # remaining-char budget must shrink it to <= the ceiling.
    leaf = "Q" * (cq._FULL_PAYLOAD_CEILING // 2)   # 2 of these alone exceed the ceiling
    line = _json.dumps({"message": {"content": [
        {"type": "tool_use", "id": "toolu_m",
         "input": {"a": leaf, "b": leaf, "c": leaf}},   # ~1.5 MB of leaves
    ]}}).encode() + b"\n"
    p = tmp_path / "m.jsonl"
    with open(p, "wb") as fh:
        fh.write(line)
    got = cq.read_full_payload(str(p), 0, "toolu_m", "input")
    assert len(_json.dumps(got["input"], ensure_ascii=False)) <= cq._FULL_PAYLOAD_CEILING
    assert got["truncated"] is True


# ---------------------------------------------------------------------------
# #177 S4: web_search / web_fetch Phase-1-pop / Phase-3 NAME-KEYED stamp, and
# result.media ride-through. Mirrors the ask_answers / bash join exactly: the
# parser stashed web_search/web_fetch on the tool_result block, Phase 1 pops
# them, Phase 3 stamps the owning tool_call ONLY when the call's NAME matches
# (WebSearch / WebFetch) so a shape-coincident toolUseResult on some other tool
# never decorates the wrong card (Codex F3). `media` is a PUBLIC key and rides
# the fold onto result.media (and survives on orphan blocks).
# ---------------------------------------------------------------------------
def test_web_search_folds_onto_websearch_call():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "WebSearch", "input_summary": "{}",
                 "input": {"query": "q"}, "input_truncated": False,
                 "id": "tw", "preview": "q"}])
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "x", "is_error": False,
                 "tool_use_id": "tw",
                 "web_search": {"query": "q",
                                "links": [{"title": "T", "url": "https://e/x"}]}}])
    detail = cq.get_conversation(c, "s1")
    call = [b for it in detail["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert call["web_search"] == {"query": "q",
                                  "links": [{"title": "T", "url": "https://e/x"}]}
    # the folded result dict must NOT carry the parser-private key:
    assert call["result"] is not None and "web_search" not in call["result"]
    assert "web_search" not in _json.dumps(call["result"])


def test_web_fetch_folds_onto_webfetch_call():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "WebFetch", "input_summary": "{}",
                 "input": {"url": "https://e/x"}, "input_truncated": False,
                 "id": "tf", "preview": "https://e/x"}])
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "# md", "is_error": False,
                 "tool_use_id": "tf",
                 "web_fetch": {"code": 200, "code_text": "OK"}}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert call["web_fetch"] == {"code": 200, "code_text": "OK"}


def test_web_keys_never_stamp_on_other_tool_names():
    # Same result-block keys, but the OWNING tool is not WebSearch/WebFetch ->
    # the name-keyed Phase-3 join must refuse to decorate it (Codex F3).
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Grep", "input_summary": "{}",
                 "input": {"pattern": "x"}, "input_truncated": False,
                 "id": "tg", "preview": "x"}])
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "x", "is_error": False,
                 "tool_use_id": "tg",
                 "web_search": {"query": "q", "links": []},
                 "web_fetch": {"code": 200, "code_text": "OK"}}])
    detail = cq.get_conversation(c, "s1")
    call = [b for it in detail["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert "web_search" not in call
    assert "web_fetch" not in call
    # and never leak anywhere in the emitted JSON either:
    dumped = _json.dumps(detail)
    assert "web_search" not in dumped and "web_fetch" not in dumped


def test_orphan_result_drops_private_web_keys_but_keeps_media():
    # A tool_result with NO owning assistant stays standalone. The parser-private
    # web_search/web_fetch keys are popped in Phase 1 (never leak), but the PUBLIC
    # `media` placeholder + tool_use_id survive so orphaned screenshots render.
    c = _conn()
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "x", "is_error": False,
                 "tool_use_id": "nomatch",
                 "web_search": {"query": "q", "links": []},
                 "web_fetch": {"code": 200, "code_text": "OK"},
                 "media": [{"kind": "image", "media_type": "image/png",
                            "bytes": 4, "index": 0}]}])
    out = cq.get_conversation(c, "s1")
    orphan = [b for it in out["items"] for b in it["blocks"]
              if b.get("kind") == "tool_result"][0]
    assert "web_search" not in orphan and "web_fetch" not in orphan
    assert orphan["tool_use_id"] == "nomatch"
    assert orphan["media"] == [{"kind": "image", "media_type": "image/png",
                                "bytes": 4, "index": 0}]
    assert "web_search" not in _json.dumps(out) and "web_fetch" not in _json.dumps(out)


def test_result_media_rides_fold():
    c = _conn()
    _seed_assistant(c, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "mcp__x__screenshot",
                 "input_summary": "{}", "input": {}, "input_truncated": False,
                 "id": "ts", "preview": "screenshot"}])
    media = [{"kind": "image", "media_type": "image/png", "bytes": 4, "index": 0}]
    _seed_tool_result(c, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "took screenshot", "is_error": False,
                 "tool_use_id": "ts", "media": media}])
    call = [b for it in cq.get_conversation(c, "s1")["items"]
            if it["kind"] == "assistant"
            for b in it["blocks"] if b.get("kind") == "tool_call"][0]
    assert call["result"]["media"] == media


# ---------------------------------------------------------------------------
# #177 S4: locate_media / read_media_bytes kernel pair (mirrors
# locate_tool_payload / read_full_payload). The media walk in read_media_bytes
# IS iter_media_items — the SAME chokepoint the ingest placeholders use, so
# ordinals cannot drift (spec §4.1).
# ---------------------------------------------------------------------------
import base64 as _b64test

PNG_B64 = _b64test.b64encode(b"\x89PNG_fake_pixels").decode()


def _media_line(tmp_path, content_blocks, name="m.jsonl"):
    p = tmp_path / name
    line = _json.dumps({"type": "user", "uuid": "u1", "sessionId": "s1",
                        "timestamp": "t",
                        "message": {"role": "user", "content": content_blocks}})
    p.write_text(line + "\n")
    return str(p)


def test_read_media_bytes_roundtrip_tool_result(tmp_path):
    src = _media_line(tmp_path, [
        {"type": "tool_result", "tool_use_id": "tu1", "content": [
            {"type": "image", "source": {"media_type": "image/png", "data": PNG_B64}}]}])
    status, mt, raw = cq.read_media_bytes(src, 0, tool_use_id="tu1", index=0)
    assert (status, mt, raw) == ("ok", "image/png", b"\x89PNG_fake_pixels")


def test_read_media_bytes_uuid_mode_and_ordinal_agreement(tmp_path):
    # one text + two media items at message level: index 1 must return the SECOND
    src = _media_line(tmp_path, [
        {"type": "text", "text": "x"},
        {"type": "image", "source": {"media_type": "image/png", "data": PNG_B64}},
        {"type": "document", "source": {"media_type": "application/pdf",
                                        "data": _b64test.b64encode(b"%PDF-fake").decode()}}])
    status, mt, raw = cq.read_media_bytes(src, 0, uuid="u1", index=1)
    assert (status, mt) == ("ok", "application/pdf") and raw == b"%PDF-fake"


def test_read_media_bytes_failures(tmp_path):
    src = _media_line(tmp_path, [
        {"type": "image", "source": {"media_type": "image/bmp", "data": PNG_B64}},   # not allowlisted
        {"type": "image", "source": {"media_type": "image/png", "data": "%%%bad%%%"}}])  # invalid b64
    assert cq.read_media_bytes(src, 0, uuid="u1", index=0)[0] == "unsupported"
    assert cq.read_media_bytes(src, 0, uuid="u1", index=1)[0] == "gone"
    assert cq.read_media_bytes(src, 0, uuid="u1", index=9)[0] == "gone"      # ordinal drift
    assert cq.read_media_bytes(str(tmp_path / "nope"), 0, uuid="u1", index=0)[0] == "gone"


def test_read_media_bytes_encoded_precheck_never_decodes(monkeypatch, tmp_path):
    big = "A" * (cq._MEDIA_PAYLOAD_CEILING * 4 // 3 + 8)
    src = _media_line(tmp_path, [{"type": "image",
                                  "source": {"media_type": "image/png", "data": big}}])
    called = []
    monkeypatch.setattr(cq._base64, "b64decode",
                        lambda *a, **k: called.append(1))
    assert cq.read_media_bytes(src, 0, uuid="u1", index=0)[0] == "too_large"
    assert not called          # precheck fired BEFORE any decode (Codex F4)


def test_read_media_bytes_line_ceiling(monkeypatch, tmp_path):
    # An over-cap raw line (here via a tiny test-local ceiling) -> too_large,
    # before any parse/decode.
    src = _media_line(tmp_path, [
        {"type": "image", "source": {"media_type": "image/png", "data": PNG_B64}}])
    monkeypatch.setattr(cq, "_MEDIA_LINE_CEILING", 8)
    assert cq.read_media_bytes(src, 0, uuid="u1", index=0)[0] == "too_large"


def test_locate_media_both_modes(tmp_path):
    c = _conn()
    # tool_result row with a media placeholder + a user-content image row.
    _seed_tool_result(c, sid="s1", uuid="ur",
        blocks=[{"kind": "tool_result", "text": "x", "is_error": False,
                 "tool_use_id": "tu1",
                 "media": [{"kind": "image", "media_type": "image/png",
                            "bytes": 4, "index": 0}]}])
    _msg(c, session_id="s1", uuid="u1", source_path="img.jsonl", byte_offset=7,
         timestamp_utc="2026-06-01T00:00:03Z", entry_type="human", text="",
         blocks_json=_json.dumps([{"kind": "image", "media_type": "image/png",
                                   "bytes": 4, "index": 0}]))
    # _seed_tool_result writes byte_offset=1, source_path="a.jsonl"
    assert cq.locate_media(c, "s1", tool_use_id="tu1", index=0) == ("a.jsonl", 1)
    assert cq.locate_media(c, "s1", uuid="u1", index=0) == ("img.jsonl", 7)
    # misses
    assert cq.locate_media(c, "s1", tool_use_id="tu1", index=9) is None
    assert cq.locate_media(c, "s1", tool_use_id="nope", index=0) is None
    assert cq.locate_media(c, "s1", uuid="nope", index=0) is None


# === #177 S6 Task 1b: split multi-column conversation FTS shape ===

def _legacy_conn():
    """Build an OLD-shape cache DB: single-column conversation_fts(text) + the
    legacy conversation_fts_aux(search_aux) + legacy trigger sets + the
    migration-010 pending flag set. Models a pre-S6 install whose sync-side swap
    has not yet run. The base table still gains search_tool/search_thinking
    (idempotent column-adds) so backfill UPDATEs target real columns."""
    c = sqlite3.connect(":memory:")
    db._apply_cache_schema(c)
    if not db._fts5_available(c):
        return c
    # Tear the split shape down and rebuild the legacy two-table shape.
    db._drop_conversation_fts_triggers(c)
    c.execute("DROP TABLE IF EXISTS conversation_fts")
    c.execute("DROP TABLE IF EXISTS conversation_fts_aux")
    c.execute("CREATE VIRTUAL TABLE conversation_fts "
              "USING fts5(text, content='conversation_messages', content_rowid='id')")
    db._create_conversation_fts_aux_table(c)
    db._create_conversation_fts_legacy_triggers(c)
    db._set_cache_meta(c, "conversation_search_split_pending", "1")
    c.commit()
    return c


def test_fresh_schema_has_split_fts():
    c = _conn()
    require_fts5()
    cols = [r[1] for r in c.execute("PRAGMA table_info(conversation_fts)")]
    assert cols == ["text", "search_tool", "search_thinking"]
    assert c.execute(
        "SELECT 1 FROM sqlite_master WHERE name='conversation_fts_aux'"
    ).fetchone() is None


def test_split_triggers_index_all_three_columns():
    c = _conn()
    require_fts5()
    _msg(c, id=1, session_id="s", uuid="u1", source_path="f", byte_offset=0,
         entry_type="assistant", text="alpha",
         search_tool="beta", search_thinking="gamma")
    for col, needle in (("text", "alpha"), ("search_tool", "beta"),
                        ("search_thinking", "gamma")):
        got = c.execute(
            "SELECT rowid FROM conversation_fts WHERE conversation_fts MATCH ?",
            (f"{{{col}}}: {needle}",)).fetchall()
        assert got == [(1,)], (col, got)


def test_split_fts_rebuildable_external_content_column_names():
    # External-content FTS5 binds columns BY NAME — a mismatch creates fine but
    # breaks 'rebuild'. This pins the names match content-table columns.
    c = _conn()
    require_fts5()
    _msg(c, id=1, session_id="s", uuid="u1", source_path="f", byte_offset=0,
         entry_type="assistant", text="alpha",
         search_tool="beta", search_thinking="gamma")
    c.execute("INSERT INTO conversation_fts(conversation_fts) VALUES('rebuild')")
    c.execute("INSERT INTO conversation_fts(conversation_fts) VALUES('integrity-check')")
    assert c.execute(
        "SELECT rowid FROM conversation_fts WHERE conversation_fts MATCH '{search_tool}: beta'"
    ).fetchall() == [(1,)]


def test_legacy_shape_left_alone_when_pending():
    c = _legacy_conn()
    require_fts5()
    db._apply_cache_schema(c)   # re-apply must NOT swap the legacy shape
    cols = [r[1] for r in c.execute("PRAGMA table_info(conversation_fts)")]
    assert cols == ["text"]     # untouched until the sync-side swap
    assert c.execute(
        "SELECT 1 FROM sqlite_master WHERE name='conversation_fts_aux'"
    ).fetchone() is not None
    assert db._conversation_fts_is_split(c) is False


# ===========================================================================
# #177 S6 Task 2 — search kernel: kinds, badges, prefix, find endpoint.
# ===========================================================================
import pytest as _pytest


# --- 2a: _fts_query prefix + _kind_match_expr units ------------------------

def test_fts_query_prefix_last_term():
    assert cq._fts_query("npm ru", prefix_last=True) == '"npm" "ru"*'
    assert cq._fts_query('say "hi', prefix_last=True) == '"say" """hi"*'
    # a '*' inside the quotes is a literal char (FTS5 prefix-* lives OUTSIDE the
    # closing quote), so a lone "lone*" term gets quoted then suffixed.
    assert cq._fts_query("lone*", prefix_last=True) == '"lone*"*'
    assert cq._fts_query("", prefix_last=True) == '""'
    # default (no prefix) is byte-identical to the legacy builder.
    assert cq._fts_query("npm ru") == '"npm" "ru"'


def test_kind_match_expr():
    assert cq._kind_match_expr("tools", '"a" "b"') == '{search_tool}: ("a" "b")'
    assert cq._kind_match_expr("thinking", '"a"') == '{search_thinking}: ("a")'
    assert cq._kind_match_expr("prompts", '"a"') == '{text}: ("a")'
    assert cq._kind_match_expr("assistant", '"a"') == '{text}: ("a")'
    assert cq._kind_match_expr("all", '"a"') == '"a"'


# --- 2b: search_conversations kinds / badges / prefix / prose-only / LIKE --

def _seed_kind_corpus(c):
    """Three rows: prose-only (A), tool-only (B), thinking-only (C)."""
    _msg(c, session_id="s1", uuid="A", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="deploy notes about npm releases", cwd="/home/u/proj")
    _msg(c, session_id="s2", uuid="B", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="assistant",
         text="", model=_MODEL, msg_id="mB", req_id="rB",
         search_tool="npm run build", cwd="/home/u/proj")
    _msg(c, session_id="s3", uuid="C", source_path="c.jsonl", byte_offset=0,
         timestamp_utc="2026-06-03T00:00:00Z", entry_type="assistant",
         text="", model=_MODEL, msg_id="mC", req_id="rC",
         search_thinking="should I rerun npm", cwd="/home/u/proj")


def test_search_kind_tools_finds_tool_content_and_badges():
    c = _conn()
    require_fts5()
    _seed_kind_corpus(c)
    out = cq.search_conversations(c, "npm", kind="tools")
    assert [h["uuid"] for h in out["hits"]] == ["B"]
    assert out["total"] == 1
    assert out["search_depth"] == "full" and out["kind"] == "tools"
    out_all = cq.search_conversations(c, "npm", kind="all")
    kinds = {h["uuid"]: h.get("match_kinds", []) for h in out_all["hits"]}
    assert kinds["B"] == ["tool"]
    assert kinds["C"] == ["thinking"]
    assert kinds["A"] == []                       # prose never badges


def test_search_badge_probe_is_marker_based_not_nonempty():
    # A row matching ONLY in prose, but whose search_tool is non-empty (and would
    # yield an unmarked snippet): match_kinds MUST stay empty (spec F3).
    c = _conn()
    require_fts5()
    _msg(c, session_id="s1", uuid="P", source_path="p.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="alpha beta gamma", search_tool="totally unrelated tool text",
         cwd="/home/u/proj")
    out = cq.search_conversations(c, "alpha", kind="all")
    assert [h["uuid"] for h in out["hits"]] == ["P"]
    assert out["hits"][0].get("match_kinds", []) == []


def test_search_badges_aggregate_across_group_rows():
    # Two physical rows, SAME (session_id, uuid): one matches in text, the other
    # in search_tool. The single deduped hit badges across BOTH rows (F3).
    c = _conn()
    require_fts5()
    _msg(c, id=1, session_id="s1", uuid="G", source_path="g1.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="needle here", model=_MODEL, msg_id="mG", req_id="rG",
         cwd="/home/u/proj")
    _msg(c, id=2, session_id="s1", uuid="G", source_path="g2.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="", model=_MODEL, msg_id="mG", req_id="rG",
         search_tool="needle in tool", cwd="/home/u/proj")
    out = cq.search_conversations(c, "needle", kind="all")
    assert len(out["hits"]) == 1
    assert out["hits"][0]["uuid"] == "G"
    assert out["hits"][0]["match_kinds"] == ["tool"]   # aggregated off the 2nd row


def test_search_badge_facet_scope_carries_entry_type_predicate():
    """U3 facet-scope (Codex P2): the bounded rids-by-group lookup must carry the
    SAME entry_type predicate the page query used. A group (s1, G) has a HUMAN
    physical row matching prose AND an ASSISTANT physical row of the same
    (session_id, uuid) carrying a tool match. Under kind='prompts' (entry_type =
    human) the human row is the hit; the assistant row's tool badge must NOT leak
    into the prompts facet — the lookup's et_pred excludes it. Without the
    predicate the row set would include the assistant row and badge ['tool']."""
    c = _conn()
    require_fts5()
    _msg(c, id=1, session_id="s1", uuid="G", source_path="g1.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="needle prompt", cwd="/home/u/proj")
    _msg(c, id=2, session_id="s1", uuid="G", source_path="g2.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="", model=_MODEL, msg_id="mG", req_id="rG",
         search_tool="needle in tool", cwd="/home/u/proj")
    out = cq.search_conversations(c, "needle", kind="prompts")
    assert [h["uuid"] for h in out["hits"]] == ["G"]
    # facet-scoped: the prompts hit must NOT inherit the assistant row's tool badge.
    assert out["hits"][0]["match_kinds"] == []


def test_search_prompts_vs_assistant_entry_type_predicate():
    c = _conn()
    require_fts5()
    _msg(c, session_id="s1", uuid="H", source_path="h.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="shared marker word", cwd="/home/u/proj")
    _msg(c, session_id="s1", uuid="AA", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         text="shared marker word", model=_MODEL, msg_id="m1", req_id="r1",
         cwd="/home/u/proj")
    pr = cq.search_conversations(c, "marker", kind="prompts")
    asst = cq.search_conversations(c, "marker", kind="assistant")
    assert [h["uuid"] for h in pr["hits"]] == ["H"]
    assert [h["uuid"] for h in asst["hits"]] == ["AA"]


def test_search_kind_totals_exact_and_pages_disjoint():
    c = _conn()
    require_fts5()
    n = 5
    for i in range(n):
        _msg(c, session_id=f"s{i}", uuid=f"u{i}", source_path=f"f{i}.jsonl",
             byte_offset=0,
             timestamp_utc=f"2026-06-01T00:00:{i:02d}Z", entry_type="assistant",
             text="", model=_MODEL, msg_id=f"m{i}", req_id=f"r{i}",
             search_tool=f"row {i} has the needle keyword", cwd="/home/u/proj")
    p1 = cq.search_conversations(c, "needle", kind="tools", limit=2, offset=0)
    p2 = cq.search_conversations(c, "needle", kind="tools", limit=2, offset=2)
    p3 = cq.search_conversations(c, "needle", kind="tools", limit=2, offset=4)
    assert p1["total"] == p2["total"] == p3["total"] == n
    assert [len(p["hits"]) for p in (p1, p2, p3)] == [2, 2, 1]
    keys = [(h["session_id"], h["uuid"]) for p in (p1, p2, p3) for h in p["hits"]]
    assert len(set(keys)) == n


def test_search_prefix_last_term_matches_while_typing():
    c = _conn()
    require_fts5()
    _msg(c, session_id="s1", uuid="K", source_path="k.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="", model=_MODEL, msg_id="mK", req_id="rK",
         search_tool="cache.db.lock path", cwd="/home/u/proj")
    out = cq.search_conversations(c, "cache.d", kind="tools")
    assert [h["uuid"] for h in out["hits"]] == ["K"]


def test_search_prose_only_mode_when_pending():
    c = _legacy_conn()
    require_fts5()
    # legacy single-column FTS still indexes prose; seed a human + assistant row.
    _msg(c, id=1, session_id="s1", uuid="H", source_path="h.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="needle prompt", cwd="/home/u/proj")
    _msg(c, id=2, session_id="s1", uuid="AA", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         text="needle reply", model=_MODEL, msg_id="m1", req_id="r1",
         cwd="/home/u/proj")
    # kind="all" works via the legacy prose table.
    allout = cq.search_conversations(c, "needle", kind="all")
    assert allout["search_depth"] == "prose-only"
    assert {h["uuid"] for h in allout["hits"]} == {"H", "AA"}
    # tools / thinking short-circuit to empty while prose-only.
    for k in ("tools", "thinking"):
        out = cq.search_conversations(c, "needle", kind=k)
        assert out["hits"] == [] and out["total"] == 0
        assert out["search_depth"] == "prose-only"
    # prompts / assistant still filter by entry_type.
    pr = cq.search_conversations(c, "needle", kind="prompts")
    assert [h["uuid"] for h in pr["hits"]] == ["H"]
    asst = cq.search_conversations(c, "needle", kind="assistant")
    assert [h["uuid"] for h in asst["hits"]] == ["AA"]


def test_search_invalid_kind_raises_value_error():
    c = _conn()
    with _pytest.raises(ValueError):
        cq.search_conversations(c, "x", kind="bogus")


def test_search_like_mode_kinds_and_badges():
    c = _conn()
    _seed_kind_corpus(c)
    # tools kind in LIKE mode scans search_tool only.
    out = cq.search_conversations(c, "npm", kind="tools", fts_available=False)
    assert out["mode"] == "like"
    assert [h["uuid"] for h in out["hits"]] == ["B"]
    # all kind: badges via per-column LIKE probes.
    out_all = cq.search_conversations(c, "npm", kind="all", fts_available=False)
    kinds = {h["uuid"]: h.get("match_kinds", []) for h in out_all["hits"]}
    assert kinds["B"] == ["tool"] and kinds["C"] == ["thinking"]
    assert kinds["A"] == []


def test_search_response_carries_kind_and_depth_on_empty():
    c = _conn()
    out = cq.search_conversations(c, "  ", kind="tools")
    assert out["hits"] == [] and out["total"] == 0
    assert out["kind"] == "tools" and out["search_depth"] == "full"


# --- 2c: find_in_conversation ----------------------------------------------

def _seed_find_session(c):
    """An assistant turn (m1/r1) with prose 'reply' plus a folded tool_result
    row whose search_tool carries 'needle', then a later human row matching
    'needle' in prose. Mirrors a real tool-using transcript."""
    # human kickoff
    _msg(c, id=1, session_id="s1", uuid="hu", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="kick off", cwd="/home/u/proj")
    # assistant turn with a tool_use
    _msg(c, id=2, session_id="s1", uuid="as", source_path="f.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="reply prose", model=_MODEL, msg_id="m1", req_id="r1",
         blocks_json=_json.dumps([
             {"kind": "text", "text": "reply prose"},
             {"kind": "tool_use", "id": "tu1", "name": "Bash",
              "input": {"command": "rg needle"}}]),
         search_tool="rg needle", cwd="/home/u/proj")
    # tool_result row owned by tu1 (folds into the assistant turn's anchor)
    _msg(c, id=3, session_id="s1", uuid="tr", source_path="f.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="tool_result",
         text="found needle line", source_tool_use_id="tu1",
         blocks_json=_json.dumps([
             {"kind": "tool_result", "tool_use_id": "tu1",
              "text": "found needle line"}]),
         search_tool="found needle line", cwd="/home/u/proj")
    # later human row matching 'needle' in prose
    _msg(c, id=4, session_id="s1", uuid="h2", source_path="f.jsonl", byte_offset=3,
         timestamp_utc="2026-06-01T00:00:03Z", entry_type="human",
         text="recheck the needle", cwd="/home/u/proj")


def test_find_returns_rendered_turn_anchors_in_document_order():
    c = _conn()
    require_fts5()
    _seed_find_session(c)
    out = cq.find_in_conversation(c, "s1", "needle")
    assert out is not None
    # anchor 0 = the assistant turn (the tool_result folds into it; F1),
    # badged 'tool'; anchor 1 = the later human prose turn (unbadged).
    assert len(out["anchors"]) == 2
    assert out["anchors"][0]["uuid"] == "as"
    assert out["anchors"][0]["match_kinds"] == ["tool"]
    assert out["anchors"][1]["uuid"] == "h2"
    assert out["anchors"][1]["match_kinds"] == []
    assert out["total"] == 2 and out["anchors_truncated"] is False
    assert out["mode"] == "fts" and out["search_depth"] == "full"


def test_find_collapses_multi_member_matches_to_one_anchor():
    c = _conn()
    require_fts5()
    # two assistant fragments sharing (msg_id, req_id): u1 matches in text,
    # u2 matches in search_thinking → ONE anchor, ["thinking"] (prose unbadged).
    _msg(c, id=1, session_id="s1", uuid="u1", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="needle prose", model=_MODEL, msg_id="m1", req_id="r1",
         cwd="/home/u/proj")
    _msg(c, id=2, session_id="s1", uuid="u2", source_path="f.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="", model=_MODEL, msg_id="m1", req_id="r1",
         search_thinking="needle thought", cwd="/home/u/proj")
    out = cq.find_in_conversation(c, "s1", "needle")
    assert len(out["anchors"]) == 1
    assert out["anchors"][0]["uuid"] == "u1"        # prose fragment is the anchor
    assert out["anchors"][0]["match_kinds"] == ["thinking"]
    assert out["total"] == 1


def test_find_cap_and_truncated_flag():
    c = _conn()
    require_fts5()
    for i in range(12):
        _msg(c, id=i + 1, session_id="s1", uuid=f"u{i}", source_path="f.jsonl",
             byte_offset=i, timestamp_utc=f"2026-06-01T00:00:{i:02d}Z",
             entry_type="human", text=f"needle {i}", cwd="/home/u/proj")
    out = cq.find_in_conversation(c, "s1", "needle", cap=10)
    assert len(out["anchors"]) == 10
    assert out["anchors_truncated"] is True
    assert out["total"] == 12


def test_find_unknown_session_returns_none():
    c = _conn()
    assert cq.find_in_conversation(c, "nope", "x") is None


def test_find_empty_query_returns_empty():
    c = _conn()
    _seed_find_session(c)
    out = cq.find_in_conversation(c, "s1", "   ")
    assert out is not None
    assert out["anchors"] == [] and out["total"] == 0


def test_find_empty_query_skips_session_assembly(monkeypatch):
    """Opening the find bar (empty q) must NOT pay the full session assembly —
    the existence probe short-circuits before _assemble_session runs."""
    c = _conn()
    _seed_find_session(c)
    calls = []
    monkeypatch.setattr(cq, "_assemble_session",
                        lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(
                            AssertionError("assembly should be skipped")))
    out = cq.find_in_conversation(c, "s1", "   ")
    assert out is not None
    assert out["anchors"] == [] and out["total"] == 0
    assert calls == []
    # A prose-only-blocked kind short-circuits the same way (still no assembly).
    blocked = cq.find_in_conversation(c, "s1", "", kind="tools")
    assert blocked["anchors"] == [] and calls == []


def test_find_unknown_session_empty_query_returns_none(monkeypatch):
    """Unknown session → None even for an empty query (the route's 404), and the
    existence probe gets there WITHOUT assembling — precedence pinned."""
    c = _conn()
    _seed_find_session(c)
    monkeypatch.setattr(cq, "_assemble_session",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("assembly should be skipped")))
    assert cq.find_in_conversation(c, "nope", "   ") is None
    assert cq.find_in_conversation(c, "nope", "needle") is None


def test_find_zero_match_skips_assembly(monkeypatch):
    """U2 (#217 S1): a NON-EMPTY query that matches ZERO rows in a KNOWN session
    must return the empty base WITHOUT assembling — the match probe runs first
    and short-circuits before _assemble_session. (Today the assembly runs before
    the match, paying a full session walk for a no-result find.)"""
    c = _conn()
    require_fts5()
    _seed_find_session(c)
    calls = []
    real_assemble = cq._assemble_session
    monkeypatch.setattr(
        cq, "_assemble_session",
        lambda *a, **k: calls.append(1) or real_assemble(*a, **k))
    out = cq.find_in_conversation(c, "s1", "zzznotpresentzzz")
    assert out is not None
    assert out["anchors"] == [] and out["total"] == 0
    assert out["anchors_truncated"] is False
    assert calls == [], "zero-match find must not assemble the session"
    # Same for the LIKE fallback path.
    out_like = cq.find_in_conversation(
        c, "s1", "zzznotpresentzzz", fts_available=False)
    assert out_like["anchors"] == [] and out_like["total"] == 0
    assert calls == []


def test_find_nonzero_match_output_unchanged():
    """U2: a query that DOES match still assembles and produces byte-identical
    output to the pre-reorder behavior (anchors, badges, totals, mode/depth).
    Compared field-by-field against the known-good the existing find tests pin."""
    c = _conn()
    require_fts5()
    _seed_find_session(c)
    out = cq.find_in_conversation(c, "s1", "needle")
    assert out is not None
    # Byte-identical to test_find_returns_rendered_turn_anchors_in_document_order.
    assert out["anchors"] == [
        {"uuid": "as", "match_kinds": ["tool"]},
        {"uuid": "h2", "match_kinds": []},
    ]
    assert out["total"] == 2
    assert out["anchors_truncated"] is False
    assert out["mode"] == "fts"
    assert out["search_depth"] == "full"
    assert out["kind"] == "all"


def test_find_kind_scoping_and_like_mode():
    c = _conn()
    require_fts5()
    _seed_find_session(c)
    # kind="thinking" matches nothing here (no thinking column carries 'needle').
    out = cq.find_in_conversation(c, "s1", "needle", kind="thinking")
    assert out["anchors"] == []
    # kind="tools" matches only the assistant-folded tool row → its anchor.
    tools = cq.find_in_conversation(c, "s1", "needle", kind="tools")
    assert [a["uuid"] for a in tools["anchors"]] == ["as"]
    # LIKE mode returns the same anchors as FTS for a simple needle.
    likeout = cq.find_in_conversation(c, "s1", "needle", fts_available=False)
    assert [a["uuid"] for a in likeout["anchors"]] == ["as", "h2"]
    assert likeout["mode"] == "like"


def test_find_prose_only_mode_blocks_tool_thinking():
    c = _legacy_conn()
    require_fts5()
    _msg(c, id=1, session_id="s1", uuid="hu", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="needle prompt", cwd="/home/u/proj")
    out = cq.find_in_conversation(c, "s1", "needle", kind="all")
    assert out["search_depth"] == "prose-only"
    assert [a["uuid"] for a in out["anchors"]] == ["hu"]
    blocked = cq.find_in_conversation(c, "s1", "needle", kind="tools")
    assert blocked["anchors"] == [] and blocked["total"] == 0


# --- 2c-bis: find_in_conversation regex / case scan (#217 S4 / I-1.1) -------
# These exercise the physical-row Python-scan branch that bypasses FTS/LIKE
# when ``regex`` or ``case`` is set. The default path (both false) stays the
# untouched FTS/LIKE fast path — byte-stable (test_find_no_regex_no_case_*).

def test_find_no_regex_no_case_byte_stable():
    """Default args change nothing: the (regex=False, case=False) call is
    byte-identical to the no-kwargs call (the existing FTS/LIKE path)."""
    c = _conn()
    require_fts5()
    _seed_find_session(c)
    base = cq.find_in_conversation(c, "s1", "needle", kind="all")
    same = cq.find_in_conversation(c, "s1", "needle", kind="all",
                                   regex=False, case=False)
    assert same == base


def test_find_case_sensitive_substring():
    """``case=True`` is a case-sensitive substring scan over the physical rows;
    only the exact-case turn matches and ``mode == 'like'``."""
    c = _conn()
    _msg(c, id=1, session_id="s1", uuid="u1", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="The Foo report", cwd="/home/u/proj")
    _msg(c, id=2, session_id="s1", uuid="u2", source_path="f.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="human",
         text="the foo report", cwd="/home/u/proj")
    out = cq.find_in_conversation(c, "s1", "Foo", kind="all", case=True)
    assert [a["uuid"] for a in out["anchors"]] == ["u1"]
    assert out["mode"] == "like"
    assert out["search_depth"] == "full"
    # case-insensitive default (no kwargs) finds both.
    base = cq.find_in_conversation(c, "s1", "foo", kind="all")
    assert {a["uuid"] for a in base["anchors"]} == {"u1", "u2"}


def test_find_regex_match_and_mode():
    """A regex pattern (``f.o``) returns the expected anchors with
    ``mode == 'regex'`` and ``search_depth == 'full'``."""
    c = _conn()
    _msg(c, id=1, session_id="s1", uuid="u1", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="the foo report", cwd="/home/u/proj")
    _msg(c, id=2, session_id="s1", uuid="u2", source_path="f.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="human",
         text="bar baz", cwd="/home/u/proj")
    out = cq.find_in_conversation(c, "s1", r"f.o", kind="all", regex=True)
    assert [a["uuid"] for a in out["anchors"]] == ["u1"]
    assert out["mode"] == "regex"
    assert out["search_depth"] == "full"
    # regex is case-insensitive by default; case=True makes it case-sensitive.
    cap = cq.find_in_conversation(c, "s1", r"F.O", kind="all", regex=True)
    assert [a["uuid"] for a in cap["anchors"]] == ["u1"]
    sens = cq.find_in_conversation(c, "s1", r"F.O", kind="all",
                                   regex=True, case=True)
    assert sens["anchors"] == []


def test_find_regex_matches_tool_corpus():
    """Codex P0 guard: the scan reads the PHYSICAL ``conversation_messages``
    rows (the ``search_tool``/``search_thinking`` corpus), NOT the rendered
    assembled items. The needle lives ONLY in a tool_result row's
    ``search_tool`` column (no prose carries it), so a rendered-item scan would
    miss it entirely."""
    c = _conn()
    # human kickoff (no needle)
    _msg(c, id=1, session_id="s1", uuid="hu", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="kick off", cwd="/home/u/proj")
    # assistant turn with a tool_use; prose does NOT carry the needle
    _msg(c, id=2, session_id="s1", uuid="as", source_path="f.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="reply prose", model=_MODEL, msg_id="m1", req_id="r1",
         blocks_json=_json.dumps([
             {"kind": "text", "text": "reply prose"},
             {"kind": "tool_use", "id": "tu1", "name": "Bash",
              "input": {"command": "rg xyzzy"}}]),
         search_tool="rg xyzzy", cwd="/home/u/proj")
    # tool_result row owned by tu1 (folds into the assistant turn's anchor);
    # the needle 'xyzzy' lives ONLY in search_tool (tool corpus).
    _msg(c, id=3, session_id="s1", uuid="tr", source_path="f.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="tool_result",
         text="found a match line", source_tool_use_id="tu1",
         blocks_json=_json.dumps([
             {"kind": "tool_result", "tool_use_id": "tu1",
              "text": "the xyzzy line"}]),
         search_tool="the xyzzy line", cwd="/home/u/proj")
    res = cq.find_in_conversation(c, "s1", "xyzzy", kind="tools", regex=True)
    assert res["total"] >= 1
    assert any(a["match_kinds"] == ["tool"] for a in res["anchors"])
    # kind="all" finds it too, badged 'tool', collapsed onto the assistant turn.
    allres = cq.find_in_conversation(c, "s1", "xyzzy", kind="all", regex=True)
    assert [a["uuid"] for a in allres["anchors"]] == ["as"]
    assert allres["anchors"][0]["match_kinds"] == ["tool"]


def test_find_regex_anchors_match_fts_for_simple_term():
    """For a plain (non-regex-meta) needle, the regex scan and the FTS path
    produce identical anchors/ordering/match_kinds — only the matcher differs
    (proves the scan reuses the existing assembly-to-anchor loop)."""
    c = _conn()
    require_fts5()
    _seed_find_session(c)
    fts = cq.find_in_conversation(c, "s1", "needle", kind="all")
    rx = cq.find_in_conversation(c, "s1", "needle", kind="all", regex=True)
    assert rx["anchors"] == fts["anchors"]
    assert rx["total"] == fts["total"]
    assert rx["kind"] == fts["kind"]


def test_find_regex_bounded_query_length():
    """Codex P2 bounded scan: an over-long pattern/query is rejected (returns
    an empty result rather than scanning) — the cap is ``_FIND_REGEX_MAX_LEN``."""
    c = _conn()
    _msg(c, id=1, session_id="s1", uuid="u1", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="a" * 50, cwd="/home/u/proj")
    over = "a" * (cq._FIND_REGEX_MAX_LEN + 1)
    out = cq.find_in_conversation(c, "s1", over, kind="all", regex=True)
    assert out["total"] == 0 and out["anchors"] == []
    # at the cap it still scans normally.
    at = cq.find_in_conversation(c, "s1", "a" * 10, kind="all", regex=True)
    assert at["total"] == 1


def test_find_regex_unknown_session_returns_none():
    """The unknown-session → None contract holds on the scan path too."""
    c = _conn()
    assert cq.find_in_conversation(c, "nope", "x", regex=True) is None


def test_find_regex_empty_query_returns_empty():
    c = _conn()
    _seed_find_session(c)
    out = cq.find_in_conversation(c, "s1", "   ", regex=True)
    assert out is not None
    assert out["anchors"] == [] and out["total"] == 0


def test_find_case_scan_honors_kind_entry_type():
    """The scan honors ``_KIND_ENTRY_TYPE`` like the FTS/LIKE path: a
    ``kind='prompts'`` scan matches only human rows, ``kind='assistant'`` only
    assistant rows."""
    c = _conn()
    _msg(c, id=1, session_id="s1", uuid="hu", source_path="f.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="needle prompt", cwd="/home/u/proj")
    _msg(c, id=2, session_id="s1", uuid="as", source_path="f.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="needle reply", model=_MODEL, msg_id="m1", req_id="r1",
         cwd="/home/u/proj")
    pr = cq.find_in_conversation(c, "s1", "needle", kind="prompts", case=True)
    assert [a["uuid"] for a in pr["anchors"]] == ["hu"]
    asst = cq.find_in_conversation(c, "s1", "needle", kind="assistant", case=True)
    assert [a["uuid"] for a in asst["anchors"]] == ["as"]


def test_find_scan_clips_per_row_text_at_cap():
    """The per-row scan clips each searchable value to ``_FIND_SCAN_TEXT_CAP``
    (#217 S4 / I-1 fixup) so one huge tool result can't pin the regex engine — a
    needle that lives PAST the cap is NOT matched, while a needle BEFORE the cap
    IS. Both the regex and the case-sensitive substring predicates scan the
    clipped slice, so the contract holds for either."""
    cap = cq._FIND_SCAN_TEXT_CAP
    c = _conn()
    # Row 1: needle sits AT/PAST the cap boundary — beyond the scanned slice.
    # `cap` filler chars push the first occurrence of NEEDLE to index `cap`, so
    # `text[:cap]` ends exactly before it → never matched.
    _msg(c, id=1, session_id="s1", uuid="past", source_path="f.jsonl",
         byte_offset=0, timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text=("a" * cap) + "NEEDLE", cwd="/home/u/proj")
    # Row 2: needle sits BEFORE the cap (index 5) → inside the scanned slice.
    _msg(c, id=2, session_id="s1", uuid="before", source_path="f.jsonl",
         byte_offset=1, timestamp_utc="2026-06-01T00:00:01Z", entry_type="human",
         text="hello NEEDLE " + ("b" * cap), cwd="/home/u/proj")
    # case-sensitive substring scan: only the before-cap row matches.
    cs = cq.find_in_conversation(c, "s1", "NEEDLE", kind="all", case=True)
    assert [a["uuid"] for a in cs["anchors"]] == ["before"]
    # regex scan: same — the clip applies before the predicate either way.
    rx = cq.find_in_conversation(c, "s1", "NEEDLE", kind="all", regex=True,
                                 case=True)
    assert [a["uuid"] for a in rx["anchors"]] == ["before"]


# ---- #191: read-time recovery of already-ingested injected user lines ----
import json as _json191


def test_stale_human_compaction_recovers_to_meta():
    c = _conn()
    body = "This session is being continued from a previous conversation that ran out of context."
    # already-ingested shape: entry_type='human', text=the raw body
    _msg(c, session_id="s", uuid="c1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text=body,
         blocks_json=_json191.dumps([{"kind": "text", "text": body}]))
    conv = cq.get_conversation(c, "s")
    it = conv["items"][0]
    assert it["kind"] == "meta" and it["meta_kind"] == "compaction"


def test_stale_human_task_notification_recovers_to_meta():
    c = _conn()
    body = "<task-notification>\n<task-id>x</task-id>\n<summary>done</summary>\n</task-notification>"
    _msg(c, session_id="s", uuid="n1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text=body,
         blocks_json=_json191.dumps([{"kind": "text", "text": body}]))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "meta" and it["meta_kind"] == "notification"


def test_stale_human_bash_echo_recovers_to_command_meta():
    c = _conn()
    body = "<bash-input>pwd</bash-input>"
    _msg(c, session_id="s", uuid="b1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text=body,
         blocks_json=_json191.dumps([{"kind": "text", "text": body}]))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "meta" and it["meta_kind"] == "command"


def test_remote_control_text_stripped_at_read_time():
    c = _conn()
    body = "<system-reminder>Message sent at Sat 2026-06-13 10:47:42 UTC.</system-reminder>\nApproved."
    _msg(c, session_id="s", uuid="rc1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text=body,
         blocks_json=_json191.dumps([{"kind": "text", "text": body}]))
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "human"
    assert it["text"] == "Approved."


def test_title_skips_compaction_first_row_and_strips_remote_control():
    c = _conn()
    # session A: leads with a compaction summary -> title must NOT be the summary
    comp = "This session is being continued from a previous conversation that ran out of context."
    _msg(c, session_id="A", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text=comp,
         blocks_json=_json191.dumps([{"kind": "text", "text": comp}]))
    _msg(c, session_id="A", uuid="a2", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:01:00Z", entry_type="human", text="the real first prompt",
         blocks_json=_json191.dumps([{"kind": "text", "text": "the real first prompt"}]))
    # session B: leads with a remote-control reply -> title strips the stamp
    rc = "<system-reminder>Message sent at Sat 2026-06-13 10:47:42 UTC.</system-reminder>\nMerge to main."
    _msg(c, session_id="B", uuid="b1", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human", text=rc,
         blocks_json=_json191.dumps([{"kind": "text", "text": rc}]))
    titles = {cv["session_id"]: cv["title"] for cv in _list_conversations(c)["conversations"]}
    assert titles["A"] == "the real first prompt"
    assert titles["B"] == "Merge to main."


def test_fresh_meta_compaction_excluded_from_prompts_search():
    # P2a: a FRESH compaction row (entry_type='meta', text='') is not in the
    # prose FTS / prompts facet. (Stale human rows are NOT asserted -- they heal
    # on reingest.)
    c = _conn()
    body = "This session is being continued from a previous conversation that ran out of context."
    _msg(c, session_id="s", uuid="c1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="meta", text="",
         blocks_json=_json191.dumps([{"kind": "text", "text": body}]))
    # P1c both-halves: a fresh META row (text='') still recovers its label from
    # the body at read time.
    it = cq.get_conversation(c, "s")["items"][0]
    assert it["kind"] == "meta" and it["meta_kind"] == "compaction"
    # P2a: and it is absent from the prose / prompts search facet.
    res = cq.search_conversations(c, "continued from a previous", kind="prompts")
    assert all("c1" not in (h.get("uuid") or "") for h in res.get("hits", []))


# ---------------------------------------------------------------------------
# #193 Task 2: conversation_ai_titles table + _AI_TITLE_UPSERT_SQL
# ---------------------------------------------------------------------------

def test_conversation_ai_titles_table_and_upsert():
    c = _conn()  # cache.db conn with _apply_cache_schema already run
    cols = {r[1] for r in c.execute("PRAGMA table_info(conversation_ai_titles)")}
    assert cols == {"session_id", "ai_title", "source_path", "byte_offset"}
    import _cctally_cache as cc
    up = cc._AI_TITLE_UPSERT_SQL
    c.execute(up, ("s1", "First", "/p/s1.jsonl", 10)); c.commit()
    c.execute(up, ("s1", "Second", "/p/s1.jsonl", 50)); c.commit()  # later write wins
    assert c.execute(
        "SELECT ai_title FROM conversation_ai_titles WHERE session_id='s1'"
    ).fetchone()[0] == "Second"


# ---------------------------------------------------------------------------
# #193 Task 4: _session_titles_map ai-title precedence + fallback chain
# ---------------------------------------------------------------------------

def test_session_titles_prefers_ai_title():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="Do the thing")
    c.execute("INSERT INTO conversation_ai_titles VALUES('s1','AI Title','/p',9)")
    c.commit()
    assert cq._session_titles_map(c, ["s1"]).get("s1") == "AI Title"


def test_session_titles_falls_back_to_first_prompt():
    c = _conn()
    _msg(c, session_id="s2", uuid="h2", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="Do the thing")  # NO ai-title for s2
    assert cq._session_titles_map(c, ["s2"]).get("s2") == "Do the thing"


def test_session_titles_mixed_some_ai_some_fallback():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="first prompt one")
    _msg(c, session_id="s2", uuid="h2", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="first prompt two")
    c.execute("INSERT INTO conversation_ai_titles VALUES('s1','AI One','/p',9)")
    c.commit()
    m = cq._session_titles_map(c, ["s1", "s2"])
    assert m.get("s1") == "AI One"          # ai-title wins
    assert m.get("s2") == "first prompt two"  # falls back


def test_session_titles_table_absent_degrades_to_first_prompt():
    # a :memory: conn WITHOUT the ai-titles table must not raise — degrades to
    # the existing first-prompt scan (table-absent OperationalError swallowed).
    c = sqlite3.connect(":memory:")
    c.executescript(
        "CREATE TABLE conversation_messages ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, uuid TEXT,"
        " parent_uuid TEXT, source_path TEXT NOT NULL, byte_offset INTEGER NOT NULL,"
        " timestamp_utc TEXT, entry_type TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',"
        " blocks_json TEXT NOT NULL DEFAULT '[]', model TEXT, msg_id TEXT, req_id TEXT,"
        " cwd TEXT, git_branch TEXT, is_sidechain INTEGER NOT NULL DEFAULT 0,"
        " source_tool_use_id TEXT, search_tool TEXT NOT NULL DEFAULT '',"
        " search_thinking TEXT NOT NULL DEFAULT '', search_aux TEXT NOT NULL DEFAULT '');"
    )
    c.execute(
        "INSERT INTO conversation_messages(session_id,source_path,byte_offset,"
        " timestamp_utc,entry_type,text,is_sidechain) VALUES('s3','c.jsonl',0,"
        " '2026-06-01T00:00:00Z','human','only prompt',0)")
    c.commit()
    assert cq._session_titles_map(c, ["s3"]).get("s3") == "only prompt"


# ---------------------------------------------------------------------------
# #193 Task 5: get_conversation returns `title` in BOTH return paths
# ---------------------------------------------------------------------------

def test_get_conversation_includes_title_ai():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="Hello there", cwd="/home/u/proj")
    c.execute("INSERT INTO conversation_ai_titles VALUES('s1','AI Title','/p',9)")
    c.commit()
    d = cq.get_conversation(c, "s1")
    assert d["title"] == "AI Title"


def test_get_conversation_title_falls_back_to_first_prompt():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="Hello there", cwd="/home/u/proj")   # no ai-title
    d = cq.get_conversation(c, "s1")
    assert d["title"] == "Hello there"


def test_get_conversation_title_on_empty_page():
    # an after-cursor past the end -> the early empty-page return must still carry title
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="Hello there", cwd="/home/u/proj")
    c.execute("INSERT INTO conversation_ai_titles VALUES('s1','AI Title','/p',9)")
    c.commit()
    d = cq.get_conversation(c, "s1", after="9999999")
    assert d["items"] == []                # empty/stale-cursor page
    assert d["title"] == "AI Title"        # title still stamped on the early return


def test_get_conversation_title_label_then_sid_fallback():
    # no ai-title AND no human first-prompt -> falls to project label, then sid.
    c = _conn()
    _msg(c, session_id="s9", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="only assistant", model=_MODEL, msg_id="m1", req_id="r1",
         cwd="/home/u/proj")
    d = cq.get_conversation(c, "s9")
    assert d["title"] == "proj"            # project label (no human prompt, no ai-title)


# ---------------------------------------------------------------------------
# #193 Task 6: subagent description harvest into subagent_meta
# ---------------------------------------------------------------------------

def test_subagent_meta_carries_spawn_description():
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Task",
                 "input": {"subagent_type": "general-purpose",
                           "description": "Code review Phase A"},
                 "id": "t1", "preview": "audit", "subagent_type": "general-purpose"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "done", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "abc", "subagent_meta": {}}])
    d = cq.get_conversation(conn, "s1")
    meta = d["subagent_meta"]["abc"]
    assert meta["kind"] == "general-purpose"
    assert meta["description"] == "Code review Phase A"


def test_subagent_meta_no_description_when_absent():
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Task",
                 "input": {"subagent_type": "Explore"},   # no description
                 "id": "t1", "preview": "audit", "subagent_type": "Explore"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "done", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "abc", "subagent_meta": {}}])
    d = cq.get_conversation(conn, "s1")
    assert "description" not in d["subagent_meta"]["abc"]


def test_subagent_meta_blank_description_dropped():
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Task",
                 "input": {"subagent_type": "Explore", "description": "   "},
                 "id": "t1", "preview": "audit", "subagent_type": "Explore"}])
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "done", "truncated": False,
                 "is_error": False, "tool_use_id": "t1",
                 "agent_id": "abc", "subagent_meta": {}}])
    d = cq.get_conversation(conn, "s1")
    assert "description" not in d["subagent_meta"]["abc"]


def test_bash_description_not_harvested_as_subagent():
    # a Bash tool_use with input.description but NO subagent_type must not create
    # or pollute any subagent_meta entry.
    conn = _conn()
    _seed_assistant(conn, sid="s1", uuid="a1", msg_id="m1", req_id="r1",
        blocks=[{"kind": "tool_use", "name": "Bash",
                 "input": {"command": "ls -la", "description": "List files"},
                 "id": "t1", "preview": "ls -la"}])   # NO subagent_type
    _seed_tool_result(conn, sid="s1", uuid="u1",
        blocks=[{"kind": "tool_result", "text": "out", "truncated": False,
                 "is_error": False, "tool_use_id": "t1"}])
    d = cq.get_conversation(conn, "s1")
    # no subagent entry at all (no subagent_type), and certainly no description leak
    assert d["subagent_meta"] == {}


# ---------------------------------------------------------------------------
# Cache-failure detection kernel (_stamp_cache_failures). Pure-function units
# over synthetic ordered item lists (the shape _assemble_session produces just
# before the cache-failure stamp): each assistant item carries kind / subagent_key
# / model and a `tokens` dict {input, output, cache_creation, cache_read}. The
# rule (spec §1): per (subagent_key, model) key, with rm = running-max cache_read
# BEFORE the turn — flag iff rm>=20_000 and cc>=20_000 and cr<=0.5*rm and
# cc/(cc+cr)>=0.75; then running_max[key] = max(rm, cr). Reset a key at a
# compaction boundary; skip items lacking a `tokens` dict.
# ---------------------------------------------------------------------------
def _aturn(cc, cr, *, sk=None, model="claude-opus-4-8"):
    return {"kind": "assistant", "subagent_key": sk, "model": model,
            "tokens": {"input": 2, "output": 100, "cache_creation": cc, "cache_read": cr}}


def _compaction():
    """A compaction-boundary meta item, as _assemble_session emits it (#191)."""
    return {"kind": "meta", "subagent_key": None, "meta_kind": "compaction"}


def test_cache_failure_flags_clear_mid_session_loss():
    items = [_aturn(50_000, 0),        # first prime — must NOT flag (rm=0)
             _aturn(1_000, 70_000),    # healthy
             _aturn(222_890, 18_888)]  # collapse: rm=70k, cr<=0.5*rm, frac~0.92 -> FLAG
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[0]
    assert "cache_failure" not in items[1]
    cf = items[2]["cache_failure"]
    assert cf["prev_cached"] == 70_000
    assert cf["tokens_recreated"] == min(222_890, 70_000 - 18_888)  # lost-prefix basis
    assert cf["est_wasted_usd"] > 0


def test_first_prime_never_flags():
    items = [_aturn(50_000, 0)]
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[0]


def test_recreate_fraction_guard_rejects_low_fraction():
    # rm=100k, cr=40k (<=0.5*rm) but cc=20k -> frac=20/60=0.33 < 0.75 -> NO flag.
    # This is the non-vacuity guard test for the cc/(cc+cr)>=0.75 term: drop that
    # term and this turn flags (running-max collapse alone trips).
    items = [_aturn(1_000, 100_000), _aturn(20_000, 40_000)]
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]


def test_healthy_turn_not_flagged():
    # cr ~ rm (ratio ~1.0): the running-max never collapses -> not a failure.
    items = [_aturn(1_000, 100_000), _aturn(2_000, 99_000)]
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]


def test_collapse_boundary_cr_equals_half_rm_flags():
    # cr == 0.5*rm is the inclusive `<=` edge. rm=100k, cr=50k, cc=200k ->
    # frac=200/250=0.8 >= 0.75 -> FLAG (the boundary is on the failure side).
    items = [_aturn(1_000, 100_000), _aturn(200_000, 50_000)]
    cq._stamp_cache_failures(items)
    assert items[1]["cache_failure"]["prev_cached"] == 100_000


def test_collapse_boundary_just_above_half_rm_not_flagged():
    # cr just over 0.5*rm fails the collapse predicate -> not flagged (proves the
    # `<=` boundary is real, not a `<` that would also catch the equal case).
    items = [_aturn(1_000, 100_000), _aturn(200_000, 50_001)]
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]


def test_model_switch_not_flagged():
    items = [_aturn(1_000, 100_000, model="claude-opus-4-8"),
             _aturn(60_000, 0, model="claude-haiku-4-5")]  # new model = fresh cache key
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]


def test_subagent_thread_independent():
    items = [_aturn(1_000, 100_000, sk=None),
             _aturn(5_000, 2_000, sk="agent-1")]  # subagent's own small cache, not a main drop
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]


def test_genuine_subagent_failure_flags_on_its_own_thread():
    # A subagent thread that primes a real cache then collapses flags on ITS key,
    # independent of the main thread's running-max.
    items = [_aturn(1_000, 100_000, sk=None),            # main healthy
             _aturn(1_000, 80_000, sk="agent-1"),        # subagent prime
             _aturn(120_000, 5_000, sk="agent-1")]       # subagent collapse -> FLAG
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[0]
    assert "cache_failure" not in items[1]
    assert items[2]["cache_failure"]["prev_cached"] == 80_000


def test_floors_suppress_tiny_turns():
    items = [_aturn(1_000, 10_000), _aturn(15_000, 0)]  # rm=10k<20k floor AND cc<20k floor
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]


def test_create_floor_suppresses_small_recreation():
    # rm is meaningful (100k), cr collapses to 0, BUT cc=15k < CREATE_FLOOR ->
    # not a substantial enough re-creation -> not flagged.
    items = [_aturn(1_000, 100_000), _aturn(15_000, 0)]
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]


def test_total_loss_flags():
    items = [_aturn(1_000, 130_000), _aturn(134_000, 0)]  # cr=0, rm high, frac=1.0
    cq._stamp_cache_failures(items)
    assert items[1]["cache_failure"]["prev_cached"] == 130_000


def test_compaction_resets_running_max():
    # A compaction boundary clears the key's running-max, so the legitimate
    # post-compaction re-prime is NOT read as a loss.
    items = [_aturn(1_000, 130_000),   # primes rm=130k on (None, opus)
             _compaction(),            # compaction boundary -> reset
             _aturn(134_000, 0)]       # re-prime after compaction: rm reset -> NO flag
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[2]


def test_multiple_failures_each_flag():
    items = [_aturn(1_000, 130_000),   # prime
             _aturn(140_000, 5_000),   # failure 1
             _aturn(2_000, 150_000),   # healthy re-prime (rm back up to 150k)
             _aturn(160_000, 1_000)]   # failure 2
    cq._stamp_cache_failures(items)
    assert "cache_failure" in items[1]
    assert "cache_failure" in items[3]
    assert items[1]["cache_failure"]["prev_cached"] == 130_000
    assert items[3]["cache_failure"]["prev_cached"] == 150_000


def test_failure_cr_does_not_lower_running_max():
    # After a failure (small cr), the running-max must stay at the pre-failure
    # high so a subsequent low-cr turn is still measured against the real prefix.
    items = [_aturn(1_000, 130_000),   # rm=130k
             _aturn(140_000, 5_000),   # failure; rm must STAY 130k (max(130k,5k))
             _aturn(135_000, 0)]       # measured against 130k, not 5k -> FLAG
    cq._stamp_cache_failures(items)
    assert items[2]["cache_failure"]["prev_cached"] == 130_000


def test_missing_tokens_skipped_and_does_not_move_max():
    items = [_aturn(1_000, 100_000),
             {"kind": "assistant", "subagent_key": None, "model": "claude-opus-4-8"},  # no tokens
             _aturn(150_000, 5_000)]  # rm must still be 100k from item[0]
    cq._stamp_cache_failures(items)
    assert "cache_failure" not in items[1]
    assert items[2]["cache_failure"]["prev_cached"] == 100_000


def test_wasted_cost_is_write_minus_read_on_lost_prefix():
    from _lib_pricing import _calculate_entry_cost
    items = [_aturn(1_000, 130_000), _aturn(140_000, 0)]
    cq._stamp_cache_failures(items)
    cf = items[1]["cache_failure"]
    lost = min(140_000, max(0, 130_000 - 0))   # 130_000
    assert cf["tokens_recreated"] == lost
    write = _calculate_entry_cost("claude-opus-4-8",
                                  {"cache_creation_input_tokens": lost},
                                  request_at=None)
    read = _calculate_entry_cost("claude-opus-4-8",
                                 {"cache_read_input_tokens": lost},
                                 request_at=None)
    assert abs(cf["est_wasted_usd"] - (write - read)) < 1e-12
    assert cf["est_wasted_usd"] > 0


def test_unknown_model_wasted_cost_zero(capsys):
    # An unrecognized model resolves to $0 pricing on both legs, so the marginal
    # waste is exactly 0. The one-shot `[cost] unknown model` stderr warning is
    # expected (and captured here, not suppressed).
    items = [_aturn(1_000, 130_000, model="totally-unknown-model"),
             _aturn(140_000, 0, model="totally-unknown-model")]
    cq._stamp_cache_failures(items)
    cf = items[1]["cache_failure"]
    assert cf["tokens_recreated"] == 130_000     # still flagged (token rule is price-free)
    assert cf["est_wasted_usd"] == 0.0
    capsys.readouterr()   # drain the expected one-shot warning


def test_get_conversation_passes_cache_failure_through_on_failing_turn():
    # Task 2: get_conversation items are a pass-through, so the cache_failure flag
    # stamped by _assemble_session rides along on EXACTLY the failing turn. Seed a
    # healthy prime turn (high cache_read) then a collapse turn through the REAL
    # assembly path (conversation_messages + session_entries).
    c = _conn()
    # prime: healthy turn, big cache_read -> establishes running-max
    _msg(c, session_id="cf1", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="primed", model=_MODEL, msg_id="m1", req_id="r1",
         blocks_json=_json.dumps([{"kind": "text", "text": "primed"}]))
    _entry(c, source_path="a.jsonl", line_offset=0, model=_MODEL,
           msg_id="m1", req_id="r1", inp=10, out=20, cc=1_000, cr=130_000)
    # collapse: cache_read drops to 0, cache_creation balloons -> FAILURE
    _msg(c, session_id="cf1", uuid="a2", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         text="rebuilt", model=_MODEL, msg_id="m2", req_id="r2",
         blocks_json=_json.dumps([{"kind": "text", "text": "rebuilt"}]))
    _entry(c, source_path="a.jsonl", line_offset=1, model=_MODEL,
           msg_id="m2", req_id="r2", inp=10, out=20, cc=134_000, cr=0)
    out = cq.get_conversation(c, "cf1", after=None, limit=500)
    items = out["items"]
    prime = next(it for it in items if it["anchor"]["uuid"] == "a1")
    fail = next(it for it in items if it["anchor"]["uuid"] == "a2")
    assert "cache_failure" not in prime            # healthy turn: absent (not zero)
    cf = fail["cache_failure"]
    assert cf["prev_cached"] == 130_000
    assert cf["tokens_recreated"] == min(134_000, 130_000 - 0)
    assert cf["est_wasted_usd"] > 0


# ---------------------------------------------------------------------------
# U1 (#217 S1): the lightweight rebuild-count path off the flock-held rollup.
# `session_cache_rebuild_count` must build an ordered event stream from a narrow
# query (no block-body parse / fold / meta-classify / subagent correlation) and
# feed it to the SAME pure cache-failure predicate the full `_assemble_session`
# path uses — yielding a byte-identical count. The parity fixtures exercise the
# event-stream normalization edges that distinguish the light path from a naive
# assistant-row SELECT: compaction resets, duplicate UUIDs, non-consecutive
# fragments, a model switch, and multi-subagent.
# ---------------------------------------------------------------------------
def _full_assembly_rebuild_count(conn, session_id):
    """The full-assembly cache-failure count: assemble the whole session through
    the reader pipeline, re-stamp, and count flagged items. This is the
    known-good the lightweight path must match (it is the pre-U1 behavior of
    `session_cache_rebuild_count`, computed inline so the parity test never
    depends on the production function under test)."""
    asm = cq._assemble_session(conn, session_id)
    if asm is None:
        return 0
    items = asm["items"]
    cq._stamp_cache_failures(items)
    return sum(1 for it in items if "cache_failure" in it)


def _seed_compaction_row(conn, *, sid, uuid, ts, source_path="a.jsonl",
                         byte_offset=99):
    """A compaction-boundary row as the parser emits it: an entry_type='meta'
    row whose all-text body opens with the compaction sentinel. The assembly
    path classifies it to meta_kind='compaction' and the cache-failure rule
    resets its running-max on it."""
    body = ("This session is being continued from a previous conversation "
            "that ran out of context. The summary follows.")
    _msg(conn, session_id=sid, uuid=uuid, source_path=source_path,
         byte_offset=byte_offset, timestamp_utc=ts, entry_type="meta",
         text="", blocks_json=_json.dumps([{"kind": "text", "text": body}]))


def _seed_rebuild_parity_session(conn):
    """A single session exercising every event-stream edge in one transcript,
    each edge engineered to be LOAD-BEARING for the flag count (so removing the
    corresponding normalization in the lightweight builder flips the count — the
    non-vacuity guard the parity test relies on):

    FLAG #1 (MAIN, compaction-gated): a healthy prime (rm=130k) then a collapse —
      but a compaction boundary sits BETWEEN them, so the collapse is measured
      against the RESET running-max → it must NOT flag. A SECOND prime+collapse
      AFTER the compaction is the real flag. (Drop compaction-reset detection and
      the first collapse spuriously flags too → over-count.)

    DEDUP edge: a duplicate-UUID replay of a turn under a DIFFERENT (msg_id,
      req_id) — the realistic "same logical row re-emitted with a fresh request
      envelope" replay. The replay's tokens are collapse-shaped on the main key.
      With UUID dedup it is dropped (one logical row) → no extra flag; WITHOUT
      dedup it becomes a distinct collapse event → over-count.

    MODEL-PROMOTION edge (FLAG #2): a healthy prime on model HAIKU, then a
      two-fragment turn whose SEED fragment is model OPUS (no prior cache) and
      whose PROSE fragment promotes the turn to model HAIKU. The turn's tokens
      collapse against HAIKU's running-max. With first-prose promotion the event
      keys on (None, HAIKU) → collapses → FLAG; WITHOUT promotion it keys on
      (None, OPUS) which has no prior rm → no flag → under-count.

    SUBAGENT edge (FLAG #3): a subagent thread (agent-<hash>.jsonl) that primes
      then collapses on ITS OWN (agent-hash, OPUS) key. The MAIN OPUS key has NO
      running-max at that point (the main thread only ever primed HAIKU), so
      merging the subagent into the main key (subagent_key dropped → (None, OPUS))
      leaves no prior rm → no flag → under-count. With the subagent_key the
      collapse is measured against the subagent's own prime → FLAG.
    """
    sid = "rb1"
    a = "a.jsonl"
    OPUS, HAIKU, SONNET = _MODEL, "claude-haiku-4-5", "claude-sonnet-4-5"
    # === compaction-gated main flag (#1) ===
    _msg(conn, session_id=sid, uuid="m_prime1", source_path=a, byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="prime1", model=OPUS, msg_id="m1", req_id="r1",
         blocks_json=_json.dumps([{"kind": "text", "text": "prime1"}]))
    _entry(conn, source_path=a, line_offset=0, model=OPUS,
           msg_id="m1", req_id="r1", inp=10, out=20, cc=1_000, cr=130_000)
    # compaction BETWEEN the prime and the collapse → resets (None, OPUS) rm.
    _seed_compaction_row(conn, sid=sid, uuid="cmp", ts="2026-06-01T00:00:01Z")
    # collapse-shaped turn right after compaction: rm reset → NOT a flag.
    _msg(conn, session_id=sid, uuid="m_postcmp", source_path=a, byte_offset=1,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="assistant",
         text="postcmp", model=OPUS, msg_id="m2", req_id="r2",
         blocks_json=_json.dumps([{"kind": "text", "text": "postcmp"}]))
    _entry(conn, source_path=a, line_offset=1, model=OPUS,
           msg_id="m2", req_id="r2", inp=10, out=20, cc=134_000, cr=0)
    # genuine post-compaction prime then collapse on (None, OPUS) → FLAG #1.
    _msg(conn, session_id=sid, uuid="m_prime2", source_path=a, byte_offset=2,
         timestamp_utc="2026-06-01T00:00:03Z", entry_type="assistant",
         text="prime2", model=OPUS, msg_id="m3", req_id="r3",
         blocks_json=_json.dumps([{"kind": "text", "text": "prime2"}]))
    _entry(conn, source_path=a, line_offset=2, model=OPUS,
           msg_id="m3", req_id="r3", inp=10, out=20, cc=1_000, cr=120_000)
    _msg(conn, session_id=sid, uuid="m_collapse", source_path=a, byte_offset=3,
         timestamp_utc="2026-06-01T00:00:04Z", entry_type="assistant",
         text="collapse", model=OPUS, msg_id="m4", req_id="r4",
         blocks_json=_json.dumps([{"kind": "text", "text": "collapse"}]))
    _entry(conn, source_path=a, line_offset=3, model=OPUS,
           msg_id="m4", req_id="r4", inp=10, out=20, cc=130_000, cr=5_000)
    # === DEDUP edge: duplicate-UUID replay under a fresh (msg_id, req_id) ===
    # Same uuid as the real collapse, but a new request envelope. Collapse-shaped
    # on (None, OPUS). UUID dedup drops it (first occurrence wins); without dedup
    # it is a second collapse event → over-count.
    _msg(conn, session_id=sid, uuid="m_collapse", source_path="dup.jsonl",
         byte_offset=0, timestamp_utc="2026-06-01T00:00:05Z",
         entry_type="assistant", text="collapse", model=OPUS,
         msg_id="m4b", req_id="r4b",
         blocks_json=_json.dumps([{"kind": "text", "text": "collapse"}]))
    _entry(conn, source_path="dup.jsonl", line_offset=0, model=OPUS,
           msg_id="m4b", req_id="r4b", inp=10, out=20, cc=130_000, cr=5_000)
    # === MODEL-PROMOTION edge (FLAG #2) ===
    # Prime a HAIKU cache on the main thread.
    _msg(conn, session_id=sid, uuid="m_haiku_prime", source_path=a, byte_offset=4,
         timestamp_utc="2026-06-01T00:00:06Z", entry_type="assistant",
         text="haiku prime", model=HAIKU, msg_id="m5", req_id="r5",
         blocks_json=_json.dumps([{"kind": "text", "text": "haiku prime"}]))
    _entry(conn, source_path=a, line_offset=4, model=HAIKU,
           msg_id="m5", req_id="r5", inp=10, out=20, cc=1_000, cr=140_000)
    # Two-fragment turn: SEED fragment model SONNET (no prose, and SONNET is
    # never primed anywhere), interleaved tool_result, then PROSE fragment model
    # HAIKU. The prose fragment promotes the turn to HAIKU, so the collapse keys
    # on (None, HAIKU) → FLAG (HAIKU has the 140k prime above). Without promotion
    # it keys on (None, SONNET) which has NO prior running-max → no flag. (SONNET,
    # not OPUS, precisely because OPUS retains a 120k running-max here — a fresh
    # model is what makes this edge load-bearing.)
    _msg(conn, session_id=sid, uuid="m_frag1", source_path=a, byte_offset=5,
         timestamp_utc="2026-06-01T00:00:07Z", entry_type="assistant",
         text="", model=SONNET, msg_id="m6", req_id="r6",
         blocks_json=_json.dumps([{"kind": "tool_use", "id": "tu6",
                                   "name": "Read", "input_summary": "{}"}]))
    _seed_tool_result(conn, sid=sid, uuid="tr6",
                      ts="2026-06-01T00:00:08Z",
                      blocks=[{"kind": "tool_result", "tool_use_id": "tu6",
                               "text": "body", "truncated": False,
                               "is_error": False}])
    _msg(conn, session_id=sid, uuid="m_frag2", source_path=a, byte_offset=6,
         timestamp_utc="2026-06-01T00:00:09Z", entry_type="assistant",
         text="frag2 prose", model=HAIKU, msg_id="m6", req_id="r6",
         blocks_json=_json.dumps([{"kind": "text", "text": "frag2 prose"}]))
    _entry(conn, source_path=a, line_offset=6, model=HAIKU,
           msg_id="m6", req_id="r6", inp=10, out=20, cc=140_000, cr=5_000)
    # === SUBAGENT edge (FLAG #3 + the non-vacuity over-count guard) ===
    # The subagent thread primes (120k) then collapses on (agent-hash, SONNET) →
    # FLAG #3 on its OWN key. Crucially, a MAIN-thread SONNET turn is interleaved
    # BETWEEN the subagent's prime and collapse, collapse-shaped (cc=140k, cr=0).
    # On the main (None, SONNET) key that turn has NO prior running-max → no flag.
    # But if the subagent_key is dropped (the subagent merges into (None, SONNET)),
    # the subagent's 120k prime becomes the main turn's running-max → it
    # SPURIOUSLY flags → over-count. So subagent_key is load-bearing: with it the
    # count is 3; without it the count is 4.
    ag = "agent-deadbeef.jsonl"
    _msg(conn, session_id=sid, uuid="sa_prime", source_path=ag, byte_offset=0,
         timestamp_utc="2026-06-01T00:00:10Z", entry_type="assistant",
         text="sa prime", model=SONNET, msg_id="m7", req_id="r7", is_sidechain=1,
         blocks_json=_json.dumps([{"kind": "text", "text": "sa prime"}]))
    _entry(conn, source_path=ag, line_offset=0, model=SONNET,
           msg_id="m7", req_id="r7", inp=10, out=20, cc=1_000, cr=120_000)
    # interleaved MAIN-thread SONNET turn (no prior main-SONNET cache), ordered
    # strictly BETWEEN the subagent prime (:10) and collapse (:12).
    _msg(conn, session_id=sid, uuid="m_sonnet", source_path=a, byte_offset=7,
         timestamp_utc="2026-06-01T00:00:11Z", entry_type="assistant",
         text="main sonnet", model=SONNET, msg_id="m9", req_id="r9",
         blocks_json=_json.dumps([{"kind": "text", "text": "main sonnet"}]))
    _entry(conn, source_path=a, line_offset=7, model=SONNET,
           msg_id="m9", req_id="r9", inp=10, out=20, cc=140_000, cr=0)
    _msg(conn, session_id=sid, uuid="sa_collapse", source_path=ag, byte_offset=1,
         timestamp_utc="2026-06-01T00:00:12Z", entry_type="assistant",
         text="sa collapse", model=SONNET, msg_id="m8", req_id="r8", is_sidechain=1,
         blocks_json=_json.dumps([{"kind": "text", "text": "sa collapse"}]))
    _entry(conn, source_path=ag, line_offset=1, model=SONNET,
           msg_id="m8", req_id="r8", inp=10, out=20, cc=130_000, cr=4_000)
    return sid


def test_session_cache_rebuild_count_lightweight_matches_full_assembly():
    c = _conn()
    sid = _seed_rebuild_parity_session(c)
    full = _full_assembly_rebuild_count(c, sid)
    # Exactly three real collapses flag (compaction-gated main #1, model-promoted
    # #2, subagent #3); the pre-compaction collapse, the duplicate-UUID replay,
    # and every prime are non-flags. Each flag is load-bearing on one
    # normalization edge (see _seed_rebuild_parity_session) so the parity is
    # genuinely non-vacuous.
    assert full == 3, f"fixture sanity: expected 3 flags, got {full}"
    light = cq.session_cache_rebuild_count(c, sid)
    assert light == full
    # The lightweight path also runs through the SAME pure predicate over its
    # event stream (single source of truth) — assert the builder + predicate
    # compose to the same count directly, so a regression in either half shows.
    events = cq._lightweight_rebuild_events(c, sid)
    assert cq._cache_failure_count_over_events(events) == full


def test_lightweight_rebuild_count_unknown_session_is_zero():
    c = _conn()
    assert cq.session_cache_rebuild_count(c, "nope") == 0
    assert cq._cache_failure_count_over_events(
        cq._lightweight_rebuild_events(c, "nope")) == 0


def test_lightweight_rebuild_seeds_subagent_key_from_first_fragment():
    """#218 I-A.1: on first-prose promotion the lightweight builder keeps the
    SEED fragment's subagent_key (re-promoting ONLY the model), matching the full
    `_build_turn` path — it must NOT re-derive subagent_key from the PROSE
    fragment's source_path.

    Real data never splits one (msg_id, req_id) turn across two files, so this
    engineers that split: a no-prose SEED fragment on the MAIN file
    (`_subagent_key` -> None) and a later PROSE fragment on an `agent-*.jsonl`
    file (`_subagent_key` -> 'beef'). The seeded key must survive promotion, so
    the event keys on (None, <promoted model>).

    Non-vacuity: the pre-fix re-derivation keys the event on ('beef', model) —
    this assertion FAILS until the builder keeps the seed key."""
    c = _conn()
    sid = "ka1"
    # SEED fragment: main file, NO prose (tool_use only) -> subagent_key None,
    # seed model OPUS, turn not yet prose-promoted.
    _msg(c, session_id=sid, uuid="f1", source_path="main.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="", model=_MODEL, msg_id="mm", req_id="rr",
         blocks_json=_json.dumps([{"kind": "tool_use", "id": "tu",
                                   "name": "Read", "input_summary": "{}"}]))
    # PROSE fragment under the SAME (msg_id, req_id) but on an agent-*.jsonl file
    # (subagent_key 'beef') — the engineered cross-file split. Promotes prose and
    # the model (to HAIKU).
    _msg(c, session_id=sid, uuid="f2", source_path="agent-beef.jsonl",
         byte_offset=1, timestamp_utc="2026-06-01T00:00:01Z",
         entry_type="assistant", text="prose", model="claude-haiku-4-5",
         msg_id="mm", req_id="rr",
         blocks_json=_json.dumps([{"kind": "text", "text": "prose"}]))
    # session_entries row for the turn key so the event is not dropped as
    # no-token (the cost-once attribution drops keyless turns).
    _entry(c, source_path="main.jsonl", line_offset=0, model="claude-haiku-4-5",
           msg_id="mm", req_id="rr", inp=10, out=20, cc=1_000, cr=1_000)
    events = cq._lightweight_rebuild_events(c, sid)
    assert len(events) == 1, events
    # Seed subagent_key (None) holds; only the model is promoted to HAIKU.
    assert events[0].key == (None, "claude-haiku-4-5"), events[0].key


def test_rollup_fill_does_not_call_assemble_session(monkeypatch):
    """The flock-held rollup-fill path must NOT run a full `_assemble_session`
    per session — U1's headline win. Spy the function and assert zero calls when
    `_fill_conversation_sessions_filter_columns` recomputes the rebuild count."""
    import _cctally_cache as _cc
    c = _conn()
    _seed_rebuild_parity_session(c)
    # Materialize the structural rollup columns first (the INSERT pass), then
    # spy assembly across the filter-column fill (which calls the rebuild count).
    calls = []
    real_assemble = cq._assemble_session
    monkeypatch.setattr(
        cq, "_assemble_session",
        lambda *a, **k: calls.append(1) or real_assemble(*a, **k))
    _cc._recompute_conversation_sessions(c)
    assert calls == [], "rollup fill must not call _assemble_session (U1)"
    # And the stored count still equals the full-assembly truth.
    stored = c.execute(
        "SELECT cache_rebuild_count FROM conversation_sessions "
        "WHERE session_id='rb1'").fetchone()[0]
    assert stored == _full_assembly_rebuild_count(c, "rb1") == 3


# --- U7b: cost-map / latest-meta SQL consolidation parity (#217 S1) ---------
# These pin the consolidated shapes against the prior per-path SQL so a future
# regression (or the refactor itself) cannot silently change a cost or a
# latest-non-null cwd/branch. The cost-map test feeds the SAME turn keys to both
# public maps and a hand-rolled per-key reference; the meta-map test exercises
# the "latest non-null cwd vs git_branch land on DIFFERENT rows" edge that a
# plain MAX() would get wrong.

def _reference_turn_costs(c, keys):
    """Independent per-(msg_id,req_id) cost reference computed one key at a time
    (NOT via the production helper), so the parity assertion is non-vacuous."""
    out = {}
    for m, r in keys:
        if m is None or r is None:
            continue
        row = c.execute(
            "SELECT model, input_tokens, output_tokens, cache_create_tokens, "
            "cache_read_tokens, cost_usd_raw, cache_create_1h_tokens "
            "FROM session_entries WHERE msg_id=? AND req_id=?",
            (m, r)).fetchone()
        if row is None:
            continue
        # #195: the split is a REQUIRED keyword on `_entry_cost`, so the
        # reference has to fetch it too — a reference that silently priced
        # every 1-hour write at the 5-minute rate would make the parity
        # assertion agree with the production helper only by both being wrong.
        out[(m, r)] = cq._entry_cost(
            *row[:6], cc_1h=row[6], speed=row[7] if len(row) > 7 else None,
            request_at=None,
        )
    return out


def test_session_and_turn_cost_map_share_helper_parity():
    """_session_cost_map and _turn_cost_map must agree with an independent
    per-key cost reference — proving the extracted shared (msg_id,req_id) cost
    helper both delegate to is correct across multiple sessions + a vendor
    cost_usd_raw override + a key absent from session_entries."""
    c = _conn()
    # s1: two turns; m2/r2 carries a vendor cost_usd_raw override.
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         model=_MODEL, msg_id="m1", req_id="r1")
    _entry(c, source_path="a.jsonl", line_offset=0, model=_MODEL,
           msg_id="m1", req_id="r1", inp=1000, out=500, cc=200, cr=100)
    _msg(c, session_id="s1", uuid="a2", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         model=_MODEL, msg_id="m2", req_id="r2")
    _entry(c, source_path="a.jsonl", line_offset=1, model=_MODEL,
           msg_id="m2", req_id="r2", inp=10, out=10, cost_usd_raw=4.25)
    # s2: one turn.
    _msg(c, session_id="s2", uuid="a3", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="assistant",
         model=_MODEL, msg_id="m3", req_id="r3")
    _entry(c, source_path="b.jsonl", line_offset=0, model=_MODEL,
           msg_id="m3", req_id="r3", inp=2000, out=1000)
    # A turn key present in conversation_messages but ABSENT from session_entries
    # (a <synthetic> walker-skipped row) -> contributes 0 by omission.
    _msg(c, session_id="s2", uuid="a4", source_path="b.jsonl", byte_offset=1,
         timestamp_utc="2026-06-02T00:00:05Z", entry_type="assistant",
         model=_MODEL, msg_id="m4", req_id="r4")

    keys = [("m1", "r1"), ("m2", "r2"), ("m3", "r3"), ("m4", "r4"),
            (None, None)]
    ref_turn = _reference_turn_costs(c, keys)
    turn = cq._turn_cost_map(c, keys)
    assert turn == ref_turn, (turn, ref_turn)

    # _session_cost_map sums the per-(msg,req) costs into the owning session.
    sess = cq._session_cost_map(c, ["s1", "s2"])
    assert sess["s1"] == pytest.approx(
        ref_turn[("m1", "r1")] + ref_turn[("m2", "r2")])
    assert sess["s2"] == pytest.approx(ref_turn[("m3", "r3")])
    # The override turn is the dominant cost -> sanity that it actually flowed.
    assert sess["s1"] >= 4.25


def test_session_latest_meta_map_parity_latest_non_null_distinct_rows():
    """_session_latest_meta_map must return the LATEST non-null cwd and the
    LATEST non-null git_branch INDEPENDENTLY — even when they land on different
    rows, and even when the newest row has them NULL. A plain MAX() (or a single
    row's values) would get this wrong."""
    c = _conn()
    # Three rows, ascending time. cwd's latest non-null is on the MIDDLE row
    # (newest row has cwd NULL); git_branch's latest non-null is on the NEWEST.
    _msg(c, session_id="s1", uuid="r1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         cwd="/old/proj", git_branch="old-branch")
    _msg(c, session_id="s1", uuid="r2", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="human",
         cwd="/new/proj", git_branch=None)
    _msg(c, session_id="s1", uuid="r3", source_path="a.jsonl", byte_offset=2,
         timestamp_utc="2026-06-01T00:00:10Z", entry_type="human",
         cwd=None, git_branch="new-branch")
    # A second session with ALL-NULL meta -> (None, None).
    _msg(c, session_id="s2", uuid="z1", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human")

    meta = cq._session_latest_meta_map(c, ["s1", "s2"])
    assert meta["s1"] == ("/new/proj", "new-branch"), meta["s1"]
    assert meta["s2"] == (None, None)


def _reference_latest_meta(c, sids):
    """Independent per-session latest-non-null cwd/branch reference computed via
    two separate ordered scans — the prior correlated-subquery semantics, so the
    parity assertion against the (possibly-consolidated) production map is
    non-vacuous."""
    out = {}
    for sid in sids:
        cwd = c.execute(
            "SELECT cwd FROM conversation_messages "
            "WHERE session_id=? AND cwd IS NOT NULL "
            "ORDER BY timestamp_utc DESC, id DESC LIMIT 1", (sid,)).fetchone()
        branch = c.execute(
            "SELECT git_branch FROM conversation_messages "
            "WHERE session_id=? AND git_branch IS NOT NULL "
            "ORDER BY timestamp_utc DESC, id DESC LIMIT 1", (sid,)).fetchone()
        out[sid] = (cwd[0] if cwd else None, branch[0] if branch else None)
    return out


def test_session_latest_meta_map_matches_reference_scan():
    """The production map equals an independent two-scan reference across a mix
    of sessions (distinct-row latest, all-null, single-row)."""
    c = _conn()
    _msg(c, session_id="s1", uuid="r1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         cwd="/a", git_branch="b1")
    _msg(c, session_id="s1", uuid="r2", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="human",
         cwd="/b", git_branch=None)
    _msg(c, session_id="s3", uuid="q1", source_path="c.jsonl", byte_offset=0,
         timestamp_utc="2026-06-03T00:00:00Z", entry_type="human",
         cwd="/only", git_branch="main")
    _msg(c, session_id="s2", uuid="z1", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human")
    sids = ["s1", "s2", "s3"]
    assert cq._session_latest_meta_map(c, sids) == _reference_latest_meta(c, sids)


# ---------------------------------------------------------------------------
# #243: main-session-first model ordering. The conversation `models` list (rail
# chip + reader header) must rank the MAIN-session model first, not the
# alphabetical-first one — opus driving haiku subagents must read "opus", not
# "haiku". A plain sorted() ranked haiku ahead of opus pre-fix.
# ---------------------------------------------------------------------------
def test_models_main_first_orders_main_then_subagent():
    # opus drove the main session; haiku ran only in a subagent (agent-*.jsonl,
    # is_sidechain=1). Main first regardless of alphabet (haiku < opus).
    rows = [
        ("claude-opus-4-8", "/p/sess.jsonl", 0),
        ("claude-haiku-4-5-20251001", "/p/agent-ab12.jsonl", 1),
    ]
    assert cq._models_main_first(rows) == [
        "claude-opus-4-8", "claude-haiku-4-5-20251001"]


def test_models_main_first_dual_use_model_counts_as_main():
    # a model used in BOTH the main session and a subagent is MAIN (it's a model
    # the user actually drove the session with).
    rows = [
        ("claude-opus-4-8", "/p/sess.jsonl", 0),
        ("claude-opus-4-8", "/p/agent-ab12.jsonl", 1),
        ("claude-haiku-4-5-20251001", "/p/agent-ab12.jsonl", 1),
    ]
    assert cq._models_main_first(rows) == [
        "claude-opus-4-8", "claude-haiku-4-5-20251001"]


def test_models_main_first_inline_sidechain_is_subagent():
    # old-format inline sidechain: haiku turns share the MAIN file's source_path
    # but carry is_sidechain=1 → still subagent; opus (non-sidechain) is main.
    rows = [
        ("claude-haiku-4-5-20251001", "/p/sess.jsonl", 1),
        ("claude-opus-4-8", "/p/sess.jsonl", 0),
    ]
    assert cq._models_main_first(rows) == [
        "claude-opus-4-8", "claude-haiku-4-5-20251001"]


def test_models_main_first_main_only_alphabetical_within_group():
    # two main-session models (no subagents) stay alphabetical within the group.
    rows = [
        ("claude-opus-4-8", "/p/sess.jsonl", 0),
        ("claude-sonnet-4-6", "/p/sess.jsonl", 1),  # sonnet here is a sidechain
        ("claude-haiku-4-5-20251001", "/p/sess.jsonl", 0),  # main
    ]
    # main = {opus, haiku} sorted -> [haiku, opus]; sub-only = {sonnet}.
    assert cq._models_main_first(rows) == [
        "claude-haiku-4-5-20251001", "claude-opus-4-8", "claude-sonnet-4-6"]


def _seed_main_opus_subagent_haiku(c, sid="sx"):
    """A session whose MAIN file ran opus and whose subagent (agent-*.jsonl,
    is_sidechain=1) ran haiku — the #243 reproduction (matches the real
    eb36d017 session shape: one main opus file + one haiku Explore subagent)."""
    main = f"{sid}.jsonl"
    agent = "agent-ab12cd34.jsonl"
    _msg(c, session_id=sid, uuid="h1", source_path=main, byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="go",
         cwd="/home/u/proj")
    _msg(c, session_id=sid, uuid="a1", source_path=main, byte_offset=1,
         timestamp_utc="2026-06-01T00:00:01Z", entry_type="assistant",
         text="on it", model="claude-opus-4-8", msg_id="m1", req_id="r1")
    _msg(c, session_id=sid, uuid="s1", source_path=agent, byte_offset=0,
         timestamp_utc="2026-06-01T00:00:02Z", entry_type="assistant",
         text="explored", model="claude-haiku-4-5-20251001", msg_id="m2",
         req_id="r2", is_sidechain=1)


def test_list_conversations_models_main_session_first():
    c = _conn()
    _seed_main_opus_subagent_haiku(c)
    row = _list_conversations(c, sort="recent", limit=50)["conversations"][0]
    # opus (main) first, haiku (subagent) second — NOT alphabetical.
    assert row["models"] == ["claude-opus-4-8", "claude-haiku-4-5-20251001"]


def test_get_conversation_models_main_session_first():
    c = _conn()
    _seed_main_opus_subagent_haiku(c)
    out = cq.get_conversation(c, "sx", after=None, limit=500)
    assert out["models"] == ["claude-opus-4-8", "claude-haiku-4-5-20251001"]


# ---------------------------------------------------------------------------
# #278 Theme B: assembly memo — a thread-safe capacity-4 LRU in front of
# _assemble_session, keyed by (session_id, msg_count, last_activity_utc,
# entry_mutation_seq). These tests direct-seed conversation_messages + a cost
# row, then recompute the conversation_sessions rollup so the memo watermark
# key resolves (production maintains the rollup under sync_cache's flock).
# ---------------------------------------------------------------------------
_MEMO_SID = "memo_s1"
_FIVE_SIDS = [f"memo_multi_{i}" for i in range(5)]


def _seed_memo_session(c, sid=_MEMO_SID):
    """A small human+assistant session with a cost row; recompute the rollup so
    the memo watermark (msg_count, last_activity_utc) resolves, and arm the #270
    session_entries_mutation_seq counter (production stamps it every ingest; a
    direct seed does not, so the seq-leg bump test has a row to increment)."""
    _msg(c, session_id=sid, uuid=f"{sid}-h", source_path=f"{sid}.jsonl",
         byte_offset=0, timestamp_utc="2026-06-01T00:00:00Z",
         entry_type="human", text="hi there", cwd="/home/u/proj",
         git_branch="main")
    _msg(c, session_id=sid, uuid=f"{sid}-a", source_path=f"{sid}.jsonl",
         byte_offset=1, timestamp_utc="2026-06-01T00:00:05Z",
         entry_type="assistant", text="hello world", model=_MODEL,
         msg_id=f"{sid}-m1", req_id=f"{sid}-r1")
    _entry(c, source_path=f"{sid}.jsonl", line_offset=1, model=_MODEL,
           msg_id=f"{sid}-m1", req_id=f"{sid}-r1", inp=1000, out=500)
    cc._recompute_conversation_sessions(c)
    c.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
              "VALUES('session_entries_mutation_seq','1')")
    c.commit()


def _seed_memo_multi(c):
    for sid in _FIVE_SIDS:
        _seed_memo_session(c, sid)


def _append_message_and_bump_rollup(c, sid=_MEMO_SID):
    """Simulate live-tail growth: insert a NEW assistant turn + recompute the
    rollup so (msg_count, last_activity_utc) advance."""
    _msg(c, session_id=sid, uuid=f"{sid}-a2", source_path=f"{sid}.jsonl",
         byte_offset=2, timestamp_utc="2026-06-01T00:10:00Z",
         entry_type="assistant", text="more text", model=_MODEL,
         msg_id=f"{sid}-m2", req_id=f"{sid}-r2")
    _entry(c, source_path=f"{sid}.jsonl", line_offset=2, model=_MODEL,
           msg_id=f"{sid}-m2", req_id=f"{sid}-r2", inp=100, out=50)
    cc._recompute_conversation_sessions(c)
    c.commit()


def test_memo_hit_returns_identical_object():
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    a = cq._assemble_session_memoized(c, _MEMO_SID)
    b = cq._assemble_session_memoized(c, _MEMO_SID)
    assert a is b                      # same cached object on a hit


def test_memo_non_vacuous_single_cold_assemble(monkeypatch):
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    calls = {"n": 0}
    real = cq._assemble_session
    def counting(conn, sid):
        calls["n"] += 1
        return real(conn, sid)
    monkeypatch.setattr(cq, "_assemble_session", counting)
    cq._assemble_session_memoized(c, _MEMO_SID)
    cq._assemble_session_memoized(c, _MEMO_SID)
    assert calls["n"] == 1             # second call hit the memo


def test_memo_misses_on_growth():
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    first = cq._assemble_session_memoized(c, _MEMO_SID)
    _append_message_and_bump_rollup(c)   # INSERT row + recompute watermark
    second = cq._assemble_session_memoized(c, _MEMO_SID)
    assert second is not first         # watermark changed -> miss


def test_memo_misses_on_shrink():
    # AC4 (#278): prune/shrink -> different key -> miss. Same key mechanism as
    # growth, opposite direction; pinned explicitly (review Minor #3).
    c = _conn(); _seed_memo_session(c)
    _append_message_and_bump_rollup(c)              # now 2 assistant turns
    cq._assemble_memo_clear()
    first = cq._assemble_session_memoized(c, _MEMO_SID)
    c.execute("DELETE FROM conversation_messages WHERE session_id=? AND uuid=?",
              (_MEMO_SID, f"{_MEMO_SID}-a2"))         # prune the appended turn
    cc._recompute_conversation_sessions(c)
    c.commit()
    second = cq._assemble_session_memoized(c, _MEMO_SID)
    assert second is not first         # msg_count/last_activity shrank -> miss


def test_memo_misses_on_entry_mutation_seq_bump():
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    first = cq._assemble_session_memoized(c, _MEMO_SID)
    c.execute("UPDATE cache_meta SET value=CAST(value AS INTEGER)+1 "
              "WHERE key='session_entries_mutation_seq'")
    c.commit()
    second = cq._assemble_session_memoized(c, _MEMO_SID)
    assert second is not first         # seq changed -> miss (Codex F1)


def test_memo_misses_on_same_shape_replay_revision():
    """Count and last timestamp can stay identical while rendered text moves."""
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    first = cq._assemble_session_memoized(c, _MEMO_SID)
    assert first["items"][-1]["text"] == "hello world"

    # Model a source-file replacement/replay with the same logical shape and
    # timestamp. The browse rollup's count/MAX watermark is unchanged, so only
    # the render revision can invalidate the completed assembly.
    c.execute(
        "UPDATE conversation_messages SET text=? "
        "WHERE session_id=? AND uuid=?",
        ("replacement text", _MEMO_SID, f"{_MEMO_SID}-a"),
    )
    cc._recompute_conversation_sessions(c, [_MEMO_SID])
    c.commit()

    second = cq._assemble_session_memoized(c, _MEMO_SID)
    assert second is not first
    assert second["items"][-1]["text"] == "replacement text"


def test_memo_misses_on_same_path_database_replacement(tmp_path):
    """Equal logical watermarks cannot cross a new inode at the same path."""
    seeded = _conn(); _seed_memo_session(seeded)
    live_path = tmp_path / "conversations.db"
    live = sqlite3.connect(live_path)
    seeded.backup(live)
    live.close(); seeded.close()

    cq._assemble_memo_clear()
    first_conn = sqlite3.connect(live_path)
    first = cq._assemble_session_memoized(first_conn, _MEMO_SID)
    assert first["items"][-1]["text"] == "hello world"
    first_conn.close()

    replacement_path = tmp_path / "replacement.db"
    replacement = sqlite3.connect(replacement_path)
    source = sqlite3.connect(live_path)
    source.backup(replacement)
    source.close()
    replacement.execute(
        "UPDATE conversation_messages SET text=? "
        "WHERE session_id=? AND uuid=?",
        ("new inode text", _MEMO_SID, f"{_MEMO_SID}-a"),
    )
    # Deliberately preserve every logical memo watermark.
    replacement.commit(); replacement.close()
    replacement_path.replace(live_path)

    second_conn = sqlite3.connect(live_path)
    try:
        second = cq._assemble_session_memoized(second_conn, _MEMO_SID)
        assert second["items"][-1]["text"] == "new inode text"
        assert second is not first
    finally:
        cq._assemble_memo_clear()
        second_conn.close()


def test_rollup_recompute_stamps_monotonic_render_revision():
    c = _conn(); _seed_memo_session(c)
    first = c.execute(
        "SELECT render_revision FROM conversation_sessions WHERE session_id=?",
        (_MEMO_SID,),
    ).fetchone()[0]
    cc._recompute_conversation_sessions(c, [_MEMO_SID])
    second = c.execute(
        "SELECT render_revision FROM conversation_sessions WHERE session_id=?",
        (_MEMO_SID,),
    ).fetchone()[0]
    assert second > first >= 1


def test_memo_bypasses_and_clears_when_non_authoritative():
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    cq._assemble_session_memoized(c, _MEMO_SID)          # populate
    assert len(cq._ASM_MEMO) == 1
    c.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
              "VALUES('conversation_sessions_backfill_pending','1')")
    c.commit()
    cq._assemble_session_memoized(c, _MEMO_SID)          # non-authoritative
    assert len(cq._ASM_MEMO) == 0                        # cleared (Codex F2)


def test_memo_bypasses_on_missing_rollup_row():
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    c.execute("DELETE FROM conversation_sessions WHERE session_id=?", (_MEMO_SID,))
    c.commit()
    assert cq._assemble_session_memoized(c, _MEMO_SID) is not None   # uncached, still works
    assert len(cq._ASM_MEMO) == 0


def test_memo_capacity_evicts_lru(monkeypatch):
    c = _conn(); _seed_memo_multi(c)
    cq._assemble_memo_clear()
    for sid in _FIVE_SIDS:                       # cap is 4
        cq._assemble_session_memoized(c, sid)
    assert len(cq._ASM_MEMO) == 4
    bounded = dict(cq.conversation_assembly_cache_stats())
    assert bounded["estimatedBytes"] <= bounded["maxBytes"]
    assert bounded["entryCount"] == 4

    cq._assemble_memo_clear()
    monkeypatch.setattr(cq, "_ASM_MEMO_MAX_BYTES", 1)
    result = cq._assemble_session_memoized(c, _FIVE_SIDS[0])
    assert result is not None, "the cap changes reuse, never the response"
    capped = dict(cq.conversation_assembly_cache_stats())
    assert capped["entryCount"] == 0
    assert capped["fallbackCount"] == 1


def test_memo_concurrent_access_safe(tmp_path):
    import threading
    dbpath = tmp_path / "cache.db"
    seed = sqlite3.connect(str(dbpath))
    db._apply_cache_schema(seed)
    _seed_memo_session(seed)
    seed.close()
    cq._assemble_memo_clear()
    errs = []
    def worker():
        # A per-thread connection to the same on-disk DB — exercises the memo
        # LOCK under real concurrency (a shared :memory: conn would be a
        # different empty DB; a shared file conn would test sqlite threading).
        conn = sqlite3.connect(str(dbpath))
        try:
            for _ in range(50):
                cq._assemble_session_memoized(conn, _MEMO_SID)
        except Exception as e:      # noqa
            errs.append(e)
        finally:
            conn.close()
    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts: t.start()
    for t in ts: t.join()
    assert not errs


def test_memo_concurrent_cold_consumers_share_one_producer(tmp_path, monkeypatch):
    """A real reader opens detail and outline concurrently.

    Thread safety alone is insufficient: the pre-#682 memo released its lock
    before calling the canonical assembler, so every cold caller observed the
    same miss and independently assembled the whole session.  Hold the first
    producer until every waiter has entered, then prove exactly one canonical
    call served all four connections.
    """
    import threading

    dbpath = tmp_path / "cache.db"
    seed = sqlite3.connect(str(dbpath))
    db._apply_cache_schema(seed)
    _seed_memo_session(seed)
    seed.close()
    cq._assemble_memo_clear()

    real = cq._assemble_session
    producer_entered = threading.Event()
    release_producer = threading.Event()
    calls = {"n": 0}
    calls_lock = threading.Lock()

    def blocked(conn, sid):
        with calls_lock:
            calls["n"] += 1
        producer_entered.set()
        assert release_producer.wait(PRESENCE_BACKSTOP_SECONDS), (
            "test producer was never released")
        return real(conn, sid)

    monkeypatch.setattr(cq, "_assemble_session", blocked)
    results, errors = [], []

    def worker():
        conn = sqlite3.connect(str(dbpath))
        try:
            results.append(cq._assemble_session_memoized(conn, _MEMO_SID))
        except Exception as exc:  # noqa: BLE001 - collected for assertion
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    assert producer_entered.wait(PRESENCE_BACKSTOP_SECONDS)
    release_producer.set()
    for thread in threads:
        thread.join(PRESENCE_BACKSTOP_SECONDS)
        assert not thread.is_alive()

    assert not errors
    assert len(results) == 4
    assert calls["n"] == 1
    assert all(result is results[0] for result in results)


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_a_cancelled_outline_frees_what_it_built(
        source, monkeypatch, collector_off):
    """#1104. Failure it detects: each time the reader leaves a conversation
    before its outline is ready, the dashboard keeps the half-built outline.
    The saved error held the frames of the callers it was raised in, and they
    held the flight it was saved on; a full collection during the build
    freezes that cycle for the life of the process."""
    import threading
    import weakref
    import _lib_codex_conversation_query as ccq

    class Built(list):
        """A list a weak reference can watch."""

    entered, waiting, built = threading.Event(), threading.Event(), []

    def cancelled_build(*_args, **_kwargs):
        partial = Built([1, 2, 3])
        built.append(weakref.ref(partial))
        entered.set()
        assert waiting.wait(PRESENCE_BACKSTOP_SECONDS)
        raise RuntimeError("cancelled")

    if source == "claude":
        module, inflight = cq, cq._ASM_INFLIGHT
        monkeypatch.setattr(cq, "_rollup_authoritative", lambda _conn: True)
        monkeypatch.setattr(cq, "_assemble_memo_key", lambda *_a: ("k",))
        monkeypatch.setattr(cq, "_assemble_session", cancelled_build)
        ask = lambda: cq._assemble_session_memoized(None, "sid")
    else:
        module, inflight = ccq, ccq._CODEX_OUTLINE_INFLIGHT
        monkeypatch.setattr(ccq, "_codex_outline_memo_key", lambda *_a: ("k",))
        monkeypatch.setattr(ccq, "_outline_envelope", cancelled_build)
        ask = lambda: ccq._codex_outline_memoized(None, "v1.k", "standard")
    raised = []

    def reader():
        try:
            ask()
        except RuntimeError as exc:
            raised.append(str(exc))

    try:
        producer = threading.Thread(target=reader)
        producer.start()
        assert entered.wait(PRESENCE_BACKSTOP_SECONDS)
        flight = inflight[("k",)]
        real_wait = flight.event.wait

        def announced_wait(*args):
            waiting.set()
            return real_wait(*args)

        flight.event.wait = announced_wait
        waiter = threading.Thread(target=reader)
        waiter.start()
        for thread in (producer, waiter):
            thread.join(PRESENCE_BACKSTOP_SECONDS)
            assert not thread.is_alive()
        assert raised == ["cancelled"] * 2, "both readers saw the failure"
        del flight, real_wait, announced_wait
        assert built[0]() is None, f"{module.__name__} kept the outline"
    finally:
        waiting.set()


# ---------------------------------------------------------------------------
# #278 Theme B / Task 3: get_conversation page-copy mutation safety. Because the
# assembled items are now shared out of the memo, get_conversation must COPY the
# page items it stamps (anchor.session_id) + ANSI-strips rather than mutating in
# place. Proven non-vacuously by capturing the exact assembled object and
# asserting it stays session-agnostic after the call.
# ---------------------------------------------------------------------------
def test_get_conversation_does_not_mutate_cached_asm(monkeypatch):
    c = _conn(); _seed_memo_session(c)
    real = cq._assemble_session
    captured = {}
    def capturing(conn, sid):
        asm = real(conn, sid)
        captured["asm"] = asm
        return asm
    monkeypatch.setattr(cq, "_assemble_session", capturing)
    cq.get_conversation(c, _MEMO_SID)          # returns a page, stamps session_id
    # every assembled anchor stays session-agnostic (session_id None) — only the
    # RETURNED page's copies are stamped, never the shared/cacheable asm items.
    assert all(it["anchor"]["session_id"] is None
               for it in captured["asm"]["items"])


def test_get_conversation_page_copy_strips_ansi_without_mutating_cached_blocks(monkeypatch):
    # Codex review Minor #2 (#278): pin the BLOCK-text half of the page copy
    # NON-VACUOUSLY. The prior mutation test only proved the anchor.session_id
    # stamp (fixtures had no ANSI), so a revert of just the block-text copy would
    # pass. Seed an assistant turn whose text/thinking BLOCKS carry raw SGR: the
    # returned page must be ANSI-stripped while the cached asm keeps the raw bytes.
    c = _conn()
    RAW = "\x1b[31mred\x1b[0m answer"
    _msg(c, session_id=_MEMO_SID, uuid=f"{_MEMO_SID}-h",
         source_path=f"{_MEMO_SID}.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human",
         text="hi", cwd="/home/u/proj", git_branch="main")
    _msg(c, session_id=_MEMO_SID, uuid=f"{_MEMO_SID}-a",
         source_path=f"{_MEMO_SID}.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         text=RAW, model=_MODEL, msg_id=f"{_MEMO_SID}-m1", req_id=f"{_MEMO_SID}-r1",
         blocks_json=_json.dumps([{"kind": "thinking", "text": RAW},
                                  {"kind": "text", "text": RAW}]))
    _entry(c, source_path=f"{_MEMO_SID}.jsonl", line_offset=1, model=_MODEL,
           msg_id=f"{_MEMO_SID}-m1", req_id=f"{_MEMO_SID}-r1", inp=1000, out=500)
    cc._recompute_conversation_sessions(c)
    c.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
              "VALUES('session_entries_mutation_seq','1')")
    c.commit()

    captured = {}
    real = cq._assemble_session
    def capturing(conn, sid):
        asm = real(conn, sid); captured["asm"] = asm; return asm
    monkeypatch.setattr(cq, "_assemble_session", capturing)

    page = cq.get_conversation(c, _MEMO_SID)

    def _block_texts(items):
        return [b["text"] for it in items for b in it.get("blocks", [])
                if b.get("kind") in ("text", "thinking")]
    returned = _block_texts(page["items"])
    cached = _block_texts(captured["asm"]["items"])
    assert returned, "expected text/thinking blocks in the returned page"
    assert all("\x1b[" not in t for t in returned)   # returned page: ANSI stripped
    assert any("\x1b[" in t for t in cached)          # cached asm: raw SGR preserved (copy, not mutate)


# ---------------------------------------------------------------------------
# #278 Theme B / Task 4: all five consumers route through _assemble_session_memoized.
# Parity — a warm (memo-hit) snapshot is deep-equal to the cold snapshot across
# every consumer; find_in_conversation uses a MATCHED query so it actually
# assembles (an unmatched query returns before assembly — Codex F6). Plus a
# cross-consumer check that an outline computed AFTER a get_conversation call
# (which populates + would, pre-fix, mutate the shared asm) equals a cold outline.
# ---------------------------------------------------------------------------
def test_all_consumers_parity_memo_vs_cold():
    c = _conn(); _seed_memo_session(c)
    matched_q = "hello"     # present in the seeded assistant text ("hello world")
    def snapshot():
        return (
            cq.get_conversation(c, _MEMO_SID),
            cq.get_conversation_outline(c, _MEMO_SID),
            cq.get_conversation_prompts(c, _MEMO_SID),
            cq.get_conversation_export(c, _MEMO_SID, "chat"),
            cq.find_in_conversation(c, _MEMO_SID, matched_q),
        )
    cq._assemble_memo_clear()
    cold = snapshot()                 # all cold
    warm = snapshot()                 # all memo hits
    assert warm == cold
    assert cold[4]["total"] >= 1      # find genuinely matched -> it assembled


def test_outline_after_detail_matches_cold():
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    cold = cq.get_conversation_outline(c, _MEMO_SID)   # cold
    cq._assemble_memo_clear()
    cq.get_conversation(c, _MEMO_SID)                  # populate + (old bug) mutate
    warm = cq.get_conversation_outline(c, _MEMO_SID)   # memo hit
    assert warm == cold                                # no corruption


def test_consumers_share_one_cold_assemble(monkeypatch):
    # Non-vacuity for the swap (Task 4): with all five consumers routed through
    # the memo, five calls on the same session at one watermark trigger exactly
    # ONE cold _assemble_session (RED pre-swap: five direct calls).
    c = _conn(); _seed_memo_session(c)
    cq._assemble_memo_clear()
    calls = {"n": 0}
    real = cq._assemble_session
    def counting(conn, sid):
        calls["n"] += 1
        return real(conn, sid)
    monkeypatch.setattr(cq, "_assemble_session", counting)
    cq.get_conversation(c, _MEMO_SID)
    cq.get_conversation_outline(c, _MEMO_SID)
    cq.get_conversation_prompts(c, _MEMO_SID)
    cq.get_conversation_export(c, _MEMO_SID, "chat")
    cq.find_in_conversation(c, _MEMO_SID, "hello")
    assert calls["n"] == 1     # all five share ONE cold assemble via the memo


# ---------------------------------------------------------------------------
# Theme C (#278 S3): per-model-family browse/search/facet filter axis
# ---------------------------------------------------------------------------
# Family classification rides the SAME _chip_for_model the dashboard chips use
# (opus/sonnet/haiku/fable/other; 'other' never selectable). The axis is a live
# session_id IN (SELECT ... conversation_messages.model ...) restriction, so it
# applies on BOTH the rollup-authoritative and live-fallback branches and NEVER
# sets filter_degraded (it is deliberately absent from _ROLLUP_ONLY_FILTER_KEYS).
_C_OP = "claude-opus-4-8"
_C_OP1 = "claude-opus-4-1"
_C_HAIKU = "claude-haiku-4-5"
_C_SON = "claude-sonnet-5"


def _seed_models(c):
    """Four sessions spanning the model families, each carrying 'the-needle' in
    prose so ONE fixture exercises browse AND search (LIKE mode):

      s_op       — one Opus assistant turn.
      s_op_haiku — an Opus MAIN turn + a Haiku SIDECHAIN turn (any-appearance:
                   matches BOTH opus and haiku).
      s_son      — one Sonnet assistant turn.
      s_op2      — two Opus POINT-RELEASES (claude-opus-4-8 + claude-opus-4-1) so
                   the facet fold-then-count proves a session counts ONCE under
                   opus despite two distinct opus model ids.
    """
    _msg(c, session_id="s_op", uuid="op1", source_path="op.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="the-needle in opus", model=_C_OP, msg_id="mop", req_id="rop",
         cwd="/home/u/proj")
    _msg(c, session_id="s_op_haiku", uuid="oh1", source_path="oh.jsonl",
         byte_offset=0, timestamp_utc="2026-06-02T00:00:00Z",
         entry_type="assistant", text="the-needle opus main", model=_C_OP,
         msg_id="moh", req_id="roh", cwd="/home/u/proj")
    _msg(c, session_id="s_op_haiku", uuid="oh2", source_path="oh.jsonl",
         byte_offset=1, timestamp_utc="2026-06-02T00:00:05Z",
         entry_type="assistant", text="the-needle haiku sub", model=_C_HAIKU,
         msg_id="moh2", req_id="roh2", cwd="/home/u/proj", is_sidechain=1)
    _msg(c, session_id="s_son", uuid="sn1", source_path="sn.jsonl", byte_offset=0,
         timestamp_utc="2026-06-03T00:00:00Z", entry_type="assistant",
         text="the-needle in sonnet", model=_C_SON, msg_id="msn", req_id="rsn",
         cwd="/home/u/proj")
    _msg(c, session_id="s_op2", uuid="o21", source_path="o2.jsonl", byte_offset=0,
         timestamp_utc="2026-06-04T00:00:00Z", entry_type="assistant",
         text="the-needle opus eight", model=_C_OP, msg_id="mo21", req_id="ro21",
         cwd="/home/u/proj")
    _msg(c, session_id="s_op2", uuid="o22", source_path="o2.jsonl", byte_offset=1,
         timestamp_utc="2026-06-04T00:00:05Z", entry_type="assistant",
         text="the-needle opus one", model=_C_OP1, msg_id="mo22", req_id="ro22",
         cwd="/home/u/proj")


@pytest.fixture
def seeded_conn():
    """Rollup AUTHORITATIVE: recompute the conversation_sessions rollup so the
    browse/search filter runs the fast (rollup) branch (no backfill flag)."""
    c = _conn()
    _seed_models(c)
    cc._recompute_conversation_sessions(c)
    return c


@pytest.fixture
def live_pending_conn():
    """Rollup PENDING: arm the durable backfill flag so _rollup_authoritative is
    False and the LIVE GROUP-BY fallback serves the query (rollup left empty)."""
    c = _conn()
    _seed_models(c)
    c.execute("INSERT OR REPLACE INTO cache_meta(key,value) "
              "VALUES('conversation_sessions_backfill_pending','1')")
    return c


def test_model_clause_absent_is_no_restriction():
    c = _conn(); _seed_models(c)
    assert cq._model_clause(c, None) == ("", [])
    assert cq._model_clause(c, []) == ("", [])


def test_browse_model_filter_rollup(seeded_conn):
    res = cq.list_conversations(seeded_conn, models=["opus"])
    ids = {r["session_id"] for r in res["conversations"]}
    assert ids == {"s_op", "s_op_haiku", "s_op2"}      # sonnet-only excluded
    assert "filter_degraded" not in res["page"]


def test_browse_model_filter_any_appearance(seeded_conn):
    # s_op_haiku matches BOTH opus (main) and haiku (sidechain).
    ids = {r["session_id"]
           for r in cq.list_conversations(seeded_conn, models=["haiku"])
           ["conversations"]}
    assert ids == {"s_op_haiku"}


def test_browse_model_multi_select_is_union(seeded_conn):
    ids = {r["session_id"]
           for r in cq.list_conversations(seeded_conn, models=["opus", "sonnet"])
           ["conversations"]}
    assert ids == {"s_op", "s_op_haiku", "s_op2", "s_son"}


def test_browse_model_present_but_empty_matches_nothing(seeded_conn):
    # No Fable sessions in the fixture -> a PRESENT axis returns ZERO, not all.
    assert cq.list_conversations(seeded_conn, models=["fable"])["conversations"] == []


def test_browse_model_present_but_empty_matches_nothing_live(live_pending_conn):
    # Present-but-empty must match NOTHING on the LIVE branch too — the
    # match-nothing sentinel is branch-independent (never widen to all rows).
    assert cq.list_conversations(live_pending_conn, models=["fable"])["conversations"] == []


def test_browse_model_only_never_degrades_on_live_branch(live_pending_conn):
    res = cq.list_conversations(live_pending_conn, models=["opus"])
    ids = {r["session_id"] for r in res["conversations"]}
    assert ids == {"s_op", "s_op_haiku", "s_op2"}
    assert "filter_degraded" not in res["page"]


def test_browse_no_model_filter_byte_stable(seeded_conn):
    assert cq.list_conversations(seeded_conn) == \
           cq.list_conversations(seeded_conn, models=None)


# --- Theme C: model axis in cross-session search --------------------------
# LIKE mode (fts_available=False) keeps these deterministic across FTS5-less
# builds: the LIKE scan matches 'the-needle' directly on conversation_messages.

def test_search_model_filter_rollup(seeded_conn):
    res = cq.search_conversations(seeded_conn, "the-needle", models=["opus"],
                                  fts_available=False)
    sids = {h["session_id"] for h in res["hits"]}
    assert sids == {"s_op", "s_op_haiku", "s_op2"}     # sonnet-only excluded
    assert "filter_degraded" not in res


def test_search_model_only_never_degrades_live(live_pending_conn):
    # Model is not a rollup-only axis: a model-only search under a pending
    # rollup still restricts AND does NOT set filter_degraded.
    res = cq.search_conversations(live_pending_conn, "the-needle",
                                  models=["opus"], fts_available=False)
    sids = {h["session_id"] for h in res["hits"]}
    assert sids == {"s_op", "s_op_haiku", "s_op2"}
    assert "filter_degraded" not in res
    # Contrast: a project-only filter in the SAME live state DOES degrade
    # (project is a rollup-only axis the live fallback can't express).
    proj = cq.search_conversations(live_pending_conn, "the-needle",
                                   projects=["proj"], fts_available=False)
    assert proj.get("filter_degraded") is True


def test_search_model_present_but_empty_matches_nothing(seeded_conn):
    res = cq.search_conversations(seeded_conn, "the-needle", models=["fable"],
                                  fts_available=False)
    assert res["hits"] == [] and res["total"] == 0


def test_search_model_present_but_empty_matches_nothing_live(live_pending_conn):
    # Live/backfill-pending branch: present-but-empty still matches nothing.
    res = cq.search_conversations(live_pending_conn, "the-needle", models=["fable"],
                                  fts_available=False)
    assert res["hits"] == [] and res["total"] == 0


def test_search_no_model_filter_byte_stable(seeded_conn):
    assert cq.search_conversations(seeded_conn, "the-needle",
                                   fts_available=False) == \
           cq.search_conversations(seeded_conn, "the-needle", models=None,
                                   fts_available=False)


# --- Theme C: facets per-family session counts (fold-then-count) -----------

def test_facets_models_fold_then_count(seeded_conn):
    fac = cq.list_conversation_facets(seeded_conn)
    counts = {m["family"]: m["count"] for m in fac["models"]}
    # s_op2 used TWO opus point-releases -> counts ONCE under opus.
    # opus sessions: s_op, s_op_haiku, s_op2 = 3.
    assert counts["opus"] == 3
    assert counts["haiku"] == 1          # s_op_haiku (sidechain) counts under haiku
    assert counts["sonnet"] == 1         # s_son
    assert "other" not in counts and "fable" not in counts  # no fable; other never emitted
    # Fixed display order among present families (opus, sonnet, haiku, fable).
    assert [m["family"] for m in fac["models"]] == ["opus", "sonnet", "haiku"]
    # projects key unchanged / still present.
    assert "projects" in fac


# --- #717: facets say when the project list is degraded --------------------


def test_authoritative_facets_carry_no_degradation_key(seeded_conn):
    """Byte stability on the ordinary path. The flag is OPTIONAL and omitted
    when the rollup is authoritative, so every existing consumer sees exactly
    the envelope it saw before."""
    fac = cq.list_conversation_facets(seeded_conn)
    assert set(fac) == {"projects", "models"}
    assert fac["projects"], "the fixture must have projects to lose"


def test_a_pending_rollup_reports_degraded_facets_with_live_models(
        live_pending_conn):
    """The rollup is what `projects` is read from, so while it is being
    rebuilt the project list is empty for a reason the client cannot infer
    from an empty array. `models` does NOT read the rollup — it folds
    `conversation_messages` directly — so its counts stay live and correct."""
    fac = cq.list_conversation_facets(live_pending_conn)
    assert fac["filter_degraded"] is True
    assert fac["projects"] == []
    counts = {m["family"]: m["count"] for m in fac["models"]}
    assert counts["opus"] == 3, (
        "model counts do not come from the rollup and must survive")


def test_the_flag_is_not_keyed_on_the_pricing_refusal_latch(seeded_conn):
    """A rebuild pre-clear refusal coexists with an intact authoritative
    rollup and arms no backfill flag, so it must not degrade the facets."""
    seeded_conn.execute(
        "INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?,?)",
        (cc.CONVERSATION_ROLLUP_PRICING_REFUSED_KEY,
         '{"process_snapshot_date": "2026-01-01", '
         '"store_snapshot_date": "2026-09-09", '
         '"first_refused_at_utc": "2026-09-01T00:00:00Z", "active": true}'))
    fac = cq.list_conversation_facets(seeded_conn)
    assert "filter_degraded" not in fac
    assert fac["projects"]


def test_a_store_whose_authority_cannot_be_read_reports_degraded(seeded_conn):
    """`_rollup_authoritative` fails closed on a read it could not perform, and
    the facets must follow it rather than serving an unexplained empty list.

    The condition is produced in the STORE, not by patching the function.
    Patching `_rollup_authoritative` to return False certified the branch that
    reads the flag's answer and said nothing about the fail-closed read that
    produces it, which is the half #728's read side actually added. Here
    `cache_meta` is present — so the structural carve-out does not apply — and
    the flag SELECT cannot run against it, which is the shape a foreign or
    partially-migrated store has.
    """
    seeded_conn.execute(
        "ALTER TABLE cache_meta RENAME COLUMN key TO legacy_key")
    assert cq._cache_meta_table_present(seeded_conn) is True, (
        "the carve-out for a store with nowhere to record state must not be "
        "what answers here")
    with pytest.raises(sqlite3.OperationalError):
        seeded_conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='conversation_sessions_backfill_pending'")
    assert cq._rollup_authoritative(seeded_conn) is False
    fac = cq.list_conversation_facets(seeded_conn)
    assert fac["filter_degraded"] is True and fac["projects"] == []


def test_the_authority_read_fails_closed_on_a_locked_store(tmp_path):
    """The other unreadable store, and the one the source names first.

    A real file store, a real second connection holding an exclusive lock, and
    a reader with no busy timeout: the flag SELECT raises `database is locked`
    for real, and the answer must be "not authoritative" rather than the
    `except: return True` this replaced, which served a rollup nothing had
    verified.
    """
    path = tmp_path / "conversations.db"
    writer = sqlite3.connect(str(path))
    db._apply_cache_schema(writer)
    # Rollback-journal mode: in WAL a reader is never blocked by a writer, so
    # the condition under test would not arise.
    writer.execute("PRAGMA journal_mode=DELETE")
    writer.commit()
    writer.close()

    reader = sqlite3.connect(str(path), timeout=0)
    holder = sqlite3.connect(str(path), timeout=0)
    holder.isolation_level = None
    try:
        assert cq._rollup_authoritative(reader) is True, (
            "a readable store with no pending flag is authoritative")
        # BEGIN EXCLUSIVE, not BEGIN IMMEDIATE: IMMEDIATE takes a RESERVED lock,
        # under which a rollback-journal reader still reads.
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute(
            "INSERT OR REPLACE INTO cache_meta(key,value) VALUES('probe','1')")
        with pytest.raises(sqlite3.OperationalError):
            reader.execute(
                "SELECT 1 FROM cache_meta "
                "WHERE key='conversation_sessions_backfill_pending'")
        assert cq._rollup_authoritative(reader) is False, (
            "a read that did not happen must report the rollup as "
            "non-authoritative, which costs live aggregation rather than a "
            "wrong answer")
    finally:
        try:
            holder.rollback()
        except sqlite3.Error:
            pass
        holder.close()
        reader.close()


# ---- #281 S4: anon-plan identity source + existence probe -------------------

def _sf(c, *, path, session_id=None, project_path=None):
    """Insert a session_files row (project_path is the legacy fallback source)."""
    c.execute(
        "INSERT OR REPLACE INTO session_files "
        "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at,"
        " session_id,project_path) VALUES(?,?,?,?,?,?,?)",
        (path, 1, 1, 1, "t", session_id, project_path))


def test_build_anon_plan_for_db_scrubs_observed_cwds_labels_home_user():
    from _lib_conversation_anon import scrub_text
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi",
         cwd="/Users/alice/repos/cctally-dev")
    _msg(c, session_id="s2", uuid="h2", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human", text="yo",
         cwd="/Volumes/EXT/repos/project")
    # legacy fallback: a session_files.project_path with no matching cwd row.
    _sf(c, path="c.jsonl", session_id="s3", project_path="/home/bob/work/api")
    plan = cq.build_anon_plan_for_db(c, home_dir="/Users/alice")
    out = scrub_text(
        "cwd /Users/alice/repos/cctally-dev and /home/bob/work/api by alice, bob "
        "home /Users/alice repo cctally-dev", plan)
    assert "/Users/alice/repos/cctally-dev" not in out    # primary cwd root
    assert "/home/bob/work/api" not in out                # session_files fallback root
    assert "/Users/alice" not in out                       # bare home dir → ~
    assert "alice" not in out and "bob" not in out         # usernames (home basenames)
    assert "cctally-dev" not in out                        # label (bounded)
    assert "~" in out and "user" in out                    # home + username replacements


def test_build_anon_plan_for_db_deterministic_across_calls():
    from _lib_conversation_anon import plan_to_wire
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="human", text="hi",
         cwd="/Volumes/EXT/repos/zeta")
    _msg(c, session_id="s2", uuid="h2", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="human", text="yo",
         cwd="/Users/alice/repos/alpha")
    p1 = plan_to_wire(cq.build_anon_plan_for_db(c, home_dir="/Users/alice"))
    p2 = plan_to_wire(cq.build_anon_plan_for_db(c, home_dir="/Users/alice"))
    assert p1 == p2
    # lexical numbering by root path: /Users/... < /Volumes/...
    reps = {t["text"]: t["replacement"] for t in p1["tokens"]}
    assert reps["/Users/alice/repos/alpha"] == "project-1"
    assert reps["/Volumes/EXT/repos/zeta"] == "project-2"


def test_conversation_exists_true_false():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="t", entry_type="human", text="hi")
    assert cq.conversation_exists(c, "s1") is True
    assert cq.conversation_exists(c, "nope") is False


# ---- backgrounded-MCP result recovery (spec 2026-07-31 §2) -------------------
# Shape B: the completion arrives ONLY as an attachment carrying <task-id> and
# NO <tool-use-id>, so the bridge back to the call is the placeholder
# tool_result, which names the task twice. The selection FAILS CLOSED: a task id
# claimed by more than one placeholder — or matched by more than one completed
# notification — joins NOTHING and the placeholder stands.

def _bg_placeholder(task_id="kravg1b9s", tool='codex/codex'):
    return (
        f'MCP tool "{tool}" is still running after 120s. It was moved to the '
        f'background as task {task_id} and keeps running; you\'ll receive a '
        f'notification with the result when it completes. You can keep working '
        f'in the meantime. To stop it, use TaskStop with task_id "{task_id}". '
        f'Note: it does not survive exiting this session.'
    )


def _seed_bg_call(conn, *, sid, tool_use_id, task_id, uuid_a, uuid_r,
                  ts_a="2026-06-01T00:00:01Z", ts_r="2026-06-01T00:00:02Z",
                  source_path="a.jsonl", off_a=0, off_r=1, msg_id=None,
                  placeholder=None):
    """An mcp__codex__codex tool_use plus its harness placeholder tool_result."""
    _msg(conn, session_id=sid, uuid=uuid_a, source_path=source_path,
         byte_offset=off_a, timestamp_utc=ts_a, entry_type="assistant", text="",
         blocks_json=_json.dumps([{"kind": "tool_use", "name": "mcp__codex__codex",
                                   "input_summary": "{}", "id": tool_use_id,
                                   "preview": "codex"}]),
         msg_id=(msg_id or f"m_{tool_use_id}"), req_id=f"r_{tool_use_id}")
    _msg(conn, session_id=sid, uuid=uuid_r, source_path=source_path,
         byte_offset=off_r, timestamp_utc=ts_r, entry_type="tool_result", text="",
         blocks_json=_json.dumps([{
             "kind": "tool_result",
             "text": placeholder if placeholder is not None else _bg_placeholder(task_id),
             "truncated": False, "full_length": 400, "is_error": False,
             "tool_use_id": tool_use_id}]))


def _seed_bg_notification(conn, *, sid, uuid, task_id, result,
                          status="completed", summary="MCP task xx done.",
                          ts="2026-06-01T00:00:09Z", source_path="a.jsonl",
                          byte_offset=9, truncated=False):
    """The bounded META row `_background_notification_row` writes at ingest."""
    header = f"Background task {task_id} — {status or 'unknown'}"
    if summary:
        header += f"\n{summary}"
    block = {"kind": "text",
             "text": header + (("\n\n" + result) if result else ""),
             "task_id": task_id, "background_status": status, "summary": summary,
             "result_offset": (len(header) + 2) if result else None,
             "result_full_length": len(result or ""),
             "result_truncated": truncated}
    _msg(conn, session_id=sid, uuid=uuid, source_path=source_path,
         byte_offset=byte_offset, timestamp_utc=ts, entry_type="meta", text="",
         blocks_json=_json.dumps([block]),
         search_tool=(result or ""))


def _bg_call_block(items, tool_use_id):
    for it in items:
        for b in it["blocks"]:
            if b.get("kind") == "tool_call" and b.get("tool_use_id") == tool_use_id:
                return b
    raise AssertionError(f"no tool_call {tool_use_id} in items")


def _bg_notification_items(items):
    return [it for it in items
            if any(b.get("task_id") for b in it["blocks"])]


def test_background_result_is_joined_into_the_call():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="kravg1b9s",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="u_notif", task_id="kravg1b9s",
                          result='{"threadId":"t1","content":"hello"}',
                          ts="2026-07-30T20:51:16.312Z")
    items = cq.get_conversation(conn, "s1")["items"]
    call = _bg_call_block(items, "toolu_A")
    assert '"content":"hello"' in call["result"]["text"]
    assert call["background_status"] == "completed"
    assert call["background_completed_at"] == "2026-07-30T20:51:16.312Z"
    assert not _bg_notification_items(items), "a folded row must be removed"
    owner = next(it for it in items if it["kind"] == "assistant")
    assert "u_notif" in owner["member_uuids"]


def test_background_join_strips_the_synthesized_header():
    # The stored notification text is `header\n\n<result>`. The card decodes a
    # BARE {"threadId":…,"content":…} envelope — leaving the header on would make
    # the parse fail and silently fall back to raw rendering.
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="kravg1b9s",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="u_notif", task_id="kravg1b9s",
                          result='{"threadId":"t1","content":"hello"}')
    call = _bg_call_block(cq.get_conversation(conn, "s1")["items"], "toolu_A")
    assert call["result"]["text"] == '{"threadId":"t1","content":"hello"}'
    assert "Background task" not in call["result"]["text"]


def test_background_join_carries_truncation_metadata():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="u_notif", task_id="t1",
                          result='{"content":"x"}', truncated=True)
    call = _bg_call_block(cq.get_conversation(conn, "s1")["items"], "toolu_A")
    assert call["result"]["truncated"] is True
    assert call["result"]["full_length"] == len('{"content":"x"}')
    assert call["result"]["is_error"] is False


def test_running_notification_keeps_placeholder_and_stays_visible():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="u_notif", task_id="t1",
                          result=None, status="running")
    items = cq.get_conversation(conn, "s1")["items"]
    call = _bg_call_block(items, "toolu_A")
    assert "still running after 120s" in call["result"]["text"]
    assert call["background_status"] == "running"
    assert "background_completed_at" not in call
    assert _bg_notification_items(items), \
        "a non-completed notification is the only evidence — never fold it"


def test_completed_without_result_keeps_placeholder_and_stays_visible():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="u_notif", task_id="t1",
                          result=None, status="completed")
    items = cq.get_conversation(conn, "s1")["items"]
    call = _bg_call_block(items, "toolu_A")
    assert "still running after 120s" in call["result"]["text"]
    assert call["background_status"] == "completed"
    assert _bg_notification_items(items)


def test_a_completed_status_alone_is_never_a_recovery():
    """The client's recovered-predicate is ``background_completed_at`` is set —
    NOT ``background_status == 'completed'``.

    `background_status` is stamped from whatever the notification claimed, and
    two unrecovered cases legitimately claim "completed": a completion carrying
    no <result>, and an ambiguity whose candidates are all completed. Deriving
    "recovered" from the status would render `✓ ok` directly above the "still
    running after 120s" placeholder — the exact false success spec §5 exists to
    prevent. `background_completed_at` is stamped ONLY by a real join, so it is
    the honest predicate."""
    # (a) completed, no <result>.
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="u_notif", task_id="t1",
                          result=None, status="completed")
    call = _bg_call_block(cq.get_conversation(conn, "s1")["items"], "toolu_A")
    assert call["background_status"] == "completed"
    assert "background_completed_at" not in call, (
        "an unrecovered call must fail the recovered-predicate")
    assert "still running after 120s" in call["result"]["text"]

    # (b) ambiguity in which EVERY candidate is completed.
    conn = _conn()
    _seed_bg_call(conn, sid="s2", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s2", uuid="n1", task_id="t1",
                          result='{"content":"a"}', byte_offset=9)
    _seed_bg_notification(conn, sid="s2", uuid="n2", task_id="t1",
                          result='{"content":"b"}', byte_offset=10,
                          ts="2026-06-01T00:00:10Z")
    call = _bg_call_block(cq.get_conversation(conn, "s2")["items"], "toolu_A")
    assert call["background_status"] == "completed"
    assert "background_completed_at" not in call
    assert "still running after 120s" in call["result"]["text"]

    # Non-vacuity: a REAL recovery does carry it.
    conn = _conn()
    _seed_bg_call(conn, sid="s3", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s3", uuid="u_notif", task_id="t1",
                          result='{"content":"real"}')
    call = _bg_call_block(cq.get_conversation(conn, "s3")["items"], "toolu_A")
    assert call["background_completed_at"] == "2026-06-01T00:00:09Z"


def test_absent_notification_leaves_placeholder_untouched():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    call = _bg_call_block(cq.get_conversation(conn, "s1")["items"], "toolu_A")
    assert "still running after 120s" in call["result"]["text"]
    assert call["background_status"] == "running"


def test_repeated_task_id_joins_nothing():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="dup",
                  uuid_a="a1", uuid_r="u1", off_a=0, off_r=1)
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_B", task_id="dup",
                  uuid_a="a2", uuid_r="u2", off_a=2, off_r=3,
                  ts_a="2026-06-01T00:00:03Z", ts_r="2026-06-01T00:00:04Z")
    _seed_bg_notification(conn, sid="s1", uuid="u_notif", task_id="dup",
                          result='{"content":"which one?"}')
    items = cq.get_conversation(conn, "s1")["items"]
    for tuid in ("toolu_A", "toolu_B"):
        assert "still running after 120s" in _bg_call_block(items, tuid)["result"]["text"]
    assert _bg_notification_items(items), "an unjoined notification stays visible"


def test_conflicting_task_claims_for_one_tool_id_join_nothing():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    # A surviving standalone result disagrees with the result already folded
    # into the call. Both are claimants; neither may win by insertion order.
    _msg(conn, session_id="s1", uuid="u2", source_path="b.jsonl",
         byte_offset=2, timestamp_utc="2026-06-01T00:00:03Z",
         entry_type="tool_result", text="",
         blocks_json=_json.dumps([{
             "kind": "tool_result", "text": _bg_placeholder("t2"),
             "truncated": False, "full_length": 400, "is_error": False,
             "tool_use_id": "toolu_A"}]))
    _seed_bg_notification(conn, sid="s1", uuid="n1", task_id="t1",
                          result='{"content":"one"}', byte_offset=9)
    _seed_bg_notification(conn, sid="s1", uuid="n2", task_id="t2",
                          result='{"content":"two"}', byte_offset=10,
                          ts="2026-06-01T00:00:10Z")
    items = cq.get_conversation(conn, "s1")["items"]
    call = _bg_call_block(items, "toolu_A")
    assert "still running after 120s" in call["result"]["text"]
    assert call["background_status"] == "running", (
        "an ambiguous claimant must still render pending, never false-success")
    assert "background_completed_at" not in call


def test_missing_completion_timestamp_is_not_recovered():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="n1", task_id="t1",
                          result='{"content":"no provenance"}', ts=None)
    items = cq.get_conversation(conn, "s1")["items"]
    call = _bg_call_block(items, "toolu_A")
    assert "still running after 120s" in call["result"]["text"]
    assert "background_completed_at" not in call
    assert _bg_notification_items(items), (
        "timestamp-less completion stays visible instead of looking recovered")


def test_two_completed_notifications_for_one_task_join_nothing():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="t1",
                  uuid_a="a1", uuid_r="u1")
    _seed_bg_notification(conn, sid="s1", uuid="n1", task_id="t1",
                          result='{"content":"a"}', byte_offset=9)
    _seed_bg_notification(conn, sid="s1", uuid="n2", task_id="t1",
                          result='{"content":"b"}', byte_offset=10,
                          ts="2026-06-01T00:00:10Z")
    items = cq.get_conversation(conn, "s1")["items"]
    assert "still running after 120s" in _bg_call_block(items, "toolu_A")["result"]["text"]


def test_out_of_order_and_concurrent_calls_join_correctly():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="tA",
                  uuid_a="a1", uuid_r="u1", off_a=0, off_r=1)
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_B", task_id="tB",
                  uuid_a="a2", uuid_r="u2", off_a=2, off_r=3,
                  ts_a="2026-06-01T00:00:03Z", ts_r="2026-06-01T00:00:04Z")
    # B completes FIRST, A second.
    _seed_bg_notification(conn, sid="s1", uuid="nB", task_id="tB",
                          result='{"content":"B"}', byte_offset=8,
                          ts="2026-06-01T00:00:08Z")
    _seed_bg_notification(conn, sid="s1", uuid="nA", task_id="tA",
                          result='{"content":"A"}', byte_offset=9,
                          ts="2026-06-01T00:00:09Z")
    items = cq.get_conversation(conn, "s1")["items"]
    assert '"content":"A"' in _bg_call_block(items, "toolu_A")["result"]["text"]
    assert '"content":"B"' in _bg_call_block(items, "toolu_B")["result"]["text"]
    assert not _bg_notification_items(items)


def test_resumed_session_across_source_files_joins():
    # A resumed session is assembled across every source file; the notification
    # can land in a different JSONL than the call it completes.
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="tA",
                  uuid_a="a1", uuid_r="u1", source_path="a.jsonl")
    _seed_bg_notification(conn, sid="s1", uuid="nA", task_id="tA",
                          result='{"content":"resumed"}', source_path="b.jsonl",
                          byte_offset=0)
    call = _bg_call_block(cq.get_conversation(conn, "s1")["items"], "toolu_A")
    assert '"content":"resumed"' in call["result"]["text"]


def test_ordinary_prose_naming_a_task_is_never_a_placeholder():
    conn = _conn()
    _seed_bg_call(conn, sid="s1", tool_use_id="toolu_A", task_id="tA",
                  uuid_a="a1", uuid_r="u1",
                  placeholder="We moved as task tA to the background yesterday.")
    _seed_bg_notification(conn, sid="s1", uuid="nA", task_id="tA",
                          result='{"content":"nope"}')
    items = cq.get_conversation(conn, "s1")["items"]
    call = _bg_call_block(items, "toolu_A")
    assert call["result"]["text"] == "We moved as task tA to the background yesterday."
    assert "background_status" not in call
    assert _bg_notification_items(items)


# ===========================================================================
# #1036 — search snippets as structured parts from collision-checked markers.
# The client used to bracket-parse `snippet`, so a literal `[WARN]` in a
# transcript rendered as a highlight and lost its brackets. The kernel now
# publishes `snippet_parts` (literal text + match flags) beside the unchanged
# legacy `snippet` (the CLI's form, O2).
# ===========================================================================
_FTS_COLS = ("text", "search_tool", "search_thinking")
_COL_KIND = {0: "all", 1: "tools", 2: "thinking"}


def _marker(n, which):
    return "cctally:" + str(n) + ":" + which + ""


def _original_snippet(c, col, match_expr, rid, left="[", right="]",
                      table="conversation_fts", src="conversation_messages",
                      rid_col="id"):
    """SQLite's own snippet() with literal decorations, on the same connection:
    the exact bytes the pre-#1036 kernel published (or, with empty decorations,
    the plain excerpt)."""
    row = c.execute(
        f"SELECT snippet({table}, {int(col)}, '{left}', '{right}', ' … ', 12) "
        f"FROM {table} JOIN {src} s ON s.{rid_col} = {table}.rowid "
        f"WHERE {table} MATCH ? AND s.{rid_col} = ?", (match_expr, rid)).fetchone()
    return row[0] if row else None


def _needle_expr(col=0):
    return cq._kind_match_expr(_COL_KIND[col], cq._fts_query("needle", prefix_last=True))


def _one_msg(c, rid, **kw):
    base = dict(id=rid, session_id=f"s{rid}", uuid=f"u{rid}",
                source_path=f"f{rid}.jsonl", byte_offset=0,
                timestamp_utc=f"2026-06-01T00:00:{rid:02d}Z",
                entry_type="assistant", cwd="/home/u/proj")
    base.update(kw)
    _msg(c, **base)


class _ParamRecordingConn:
    """Records every (sql, params) pair; forwards everything else."""
    def __init__(self, conn):
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "calls", [])

    def execute(self, sql, params=()):
        self.calls.append((" ".join(str(sql).split()), tuple(params)))
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.parametrize("column", _FTS_COLS)
def test_1036_snippet_parts_keep_source_brackets(column):
    """Detects the #1036 defect at its source: the published excerpt must keep
    every literal bracket and mark exactly the FTS token, on each FTS column
    (prose; tool and thinking through _prefer_snippet_columns), with a non-BMP
    character inside the fragment, while `snippet` keeps its legacy bytes."""
    require_fts5()
    c = _conn()
    body = "[WARN] needle arr[0] [x] \U0001d11e done"
    _one_msg(c, 1, **{column: body})
    hit, = cq.search_conversations(c, "needle")["hits"]
    assert hit["snippet_parts"] == [
        {"text": "[WARN] ", "match": False},
        {"text": "needle", "match": True},
        {"text": " arr[0] [x] \U0001d11e done", "match": False}]
    col = _FTS_COLS.index(column)
    assert hit["snippet"] == _original_snippet(c, col, _needle_expr(col), 1)


_LEGACY_BODIES = [
    "needle needle needle tail",                                    # adjacent
    "needle " + " ".join(f"w{i}" for i in range(20)),               # at start
    " ".join(f"w{i}" for i in range(20)) + " needle",               # at end
    " ".join(f"w{i}" for i in range(15)) + " [pi] needle "
    + " ".join(f"v{i}" for i in range(15)),                         # both edges
    "needle " + " ".join(f"w{i}" for i in range(30)) + " needle",   # far apart
]


@pytest.mark.parametrize("body", _LEGACY_BODIES)
def test_1036_legacy_snippet_equals_original_expression(body):
    """Detects drift of the legacy `snippet` bytes (O2: the CLI prints them)
    from SQLite's original snippet(…,'[',']',' … ',12): a moved ellipsis, a
    lost or doubled bracket, merged adjacent matches."""
    require_fts5()
    c = _conn()
    _one_msg(c, 1, text=body)
    hit, = cq.search_conversations(c, "needle")["hits"]
    assert hit["snippet"] == _original_snippet(c, 0, _needle_expr(), 1)


@pytest.mark.parametrize("body", _LEGACY_BODIES)
def test_1036_parts_rebuild_legacy_and_plain_excerpt(body):
    """Detects parts that do not concatenate to SQLite's plain excerpt, carry
    empty unmatched parts, merge adjacent matches, or fail to rebuild the
    legacy string."""
    require_fts5()
    c = _conn()
    _one_msg(c, 1, text=body)
    hit, = cq.search_conversations(c, "needle")["hits"]
    parts = hit["snippet_parts"]
    assert "".join(p["text"] for p in parts) == _original_snippet(
        c, 0, _needle_expr(), 1, left="", right="")
    assert cq._legacy_from_parts(parts) == hit["snippet"]
    assert all(p["text"] for p in parts if not p["match"])
    assert [p["text"] for p in parts if p["match"]] == \
        ["needle"] * hit["snippet"].count("[needle]")


def test_1036_empty_and_null_columns_extract_as_original():
    """Detects an empty or NULL FTS column producing a fabricated part or a
    changed legacy value ("" stays "", NULL stays NULL). The conversation
    columns are NOT NULL, so NULL is driven through the extraction helper over
    a nullable external-content table."""
    require_fts5()
    c = _conn()
    _one_msg(c, 1, text="", search_tool="needle here")
    for col in (0, 2):
        (legacy, parts), = cq._fts_snippets(c, _needle_expr(1), [1], col=col).values()
        assert legacy == _original_snippet(c, col, _needle_expr(1), 1) == ""
        assert parts == []
    n = sqlite3.connect(":memory:")
    n.execute("CREATE TABLE docs(id INTEGER PRIMARY KEY, a TEXT, b TEXT)")
    n.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(a, b, content='docs', "
              "content_rowid='id')")
    n.execute("INSERT INTO docs VALUES(1, NULL, 'needle here')")
    n.execute("INSERT INTO docs_fts(rowid, a, b) VALUES(1, NULL, 'needle here')")
    got = cq._extract_fts_snippets(
        n, fts_table="docs_fts", content_table="docs", content_rowid="id",
        source_col="a", col=0, match_expr="needle", rowids=[1])
    assert got == {1: (_original_snippet(n, 0, "needle", 1, table="docs_fts",
                                         src="docs"), [])}


def test_1036_marker_collision_retries_only_the_colliding_row():
    """Detects a transcript that contains the marker characters (or a whole
    marker) being parsed as a highlight, and one colliding row degrading its
    batch neighbours: the colliding row is retried at the next candidate and
    the clean row is accepted at candidate 0."""
    require_fts5()
    c = _conn()
    tricky = ("  " + _marker(0, "open") + " " + _marker(0, "close")
              + " cctally:1:op needle")
    _one_msg(c, 1, text=tricky)
    _one_msg(c, 2, text="plain [b] needle")
    proxy = _ParamRecordingConn(c)
    got = cq._fts_snippets(proxy, _needle_expr(), [1, 2], col=0)
    by_candidate = {}
    for _sql, params in proxy.calls:
        for n in range(64):
            if params and params[0] == _marker(n, "open"):
                by_candidate.setdefault(n, set()).update(
                    p for p in params if isinstance(p, int))
    assert by_candidate == {0: {1, 2}, 1: {1}}
    for rid in (1, 2):
        legacy, parts = got[rid]
        assert legacy == _original_snippet(c, 0, _needle_expr(), rid)
        assert "".join(p["text"] for p in parts) == _original_snippet(
            c, 0, _needle_expr(), rid, left="", right="")
        assert [p["text"] for p in parts if p["match"]] == ["needle"]
    assert got[2][1] == [{"text": "plain [b] ", "match": False},
                         {"text": "needle", "match": True}]


def test_1036_marker_exhaustion_publishes_plain_excerpt():
    """Detects the 64-candidate fallback publishing synthetic brackets as
    literal text: an exhausted row gets one unmatched part holding SQLite's
    empty-marker excerpt, and `snippet` keeps the legacy expression."""
    require_fts5()
    c = _conn()
    _one_msg(c, 1, text=" ".join(_marker(n, "open") for n in range(64)) + " needle")
    (legacy, parts), = cq._fts_snippets(c, _needle_expr(), [1], col=0).values()
    assert parts == [{"text": _original_snippet(
        c, 0, _needle_expr(), 1, left="", right=""), "match": False}]
    assert legacy == _original_snippet(c, 0, _needle_expr(), 1)


def test_1036_prose_only_fts_shape_carries_parts():
    """Detects the legacy single-column (`prose-only`) FTS store losing the
    structured parts or the legacy bytes."""
    c = _legacy_conn()
    require_fts5()
    _one_msg(c, 1, text="[WARN] needle [x]")
    out = cq.search_conversations(c, "needle")
    assert out["search_depth"] == "prose-only"
    hit, = out["hits"]
    assert hit["snippet_parts"] == [{"text": "[WARN] ", "match": False},
                                    {"text": "needle", "match": True},
                                    {"text": " [x]", "match": False}]
    assert hit["snippet"] == _original_snippet(
        c, 0, cq._fts_query("needle", prefix_last=True), 1)


def test_1036_grouped_row_keeps_primary_snippet_when_replacement_misses():
    """Detects the column replacement NULLing a grouped row's snippet (R3-P2):
    badges aggregate over every row of a (session_id, uuid), so the tool-column
    replacement can miss the selected row, which must keep its primary prose
    snippet bytes and parts."""
    require_fts5()
    c = _conn()
    _one_msg(c, 1, text="prose fallback", search_thinking="needle thought")
    _one_msg(c, 2, session_id="s1", uuid="u1", text="",
             search_tool="needle tool", byte_offset=1)
    hit, = cq.search_conversations(c, "needle", kind="thinking")["hits"]
    assert set(hit["match_kinds"]) == {"thinking", "tool"}
    assert hit["snippet"] == "prose fallback"
    assert hit["snippet_parts"] == [{"text": "prose fallback", "match": False}]


def test_1036_like_and_plain_hits_carry_one_unmatched_part():
    """Detects a LIKE (no-FTS5) hit inventing a highlight or omitting parts:
    it carries exactly one unmatched part equal to its snippet, `[]` when empty."""
    c = _conn()
    _one_msg(c, 1, text="[WARN] needle [x]")
    _one_msg(c, 2, text="", search_tool="needle in a tool")
    hits = {h["uuid"]: h for h in cq.search_conversations(
        c, "needle", fts_available=False)["hits"]}
    assert hits["u1"]["snippet_parts"] == [
        {"text": hits["u1"]["snippet"], "match": False}]
    assert hits["u2"]["snippet"] == ""
    assert hits["u2"]["snippet_parts"] == []
    assert cq.plain_snippet_parts("a [b] c") == [{"text": "a [b] c", "match": False}]
    assert cq.plain_snippet_parts("") == [] and cq.plain_snippet_parts(None) == []


def _wal_store(tmp_path):
    path = tmp_path / "conversations.db"
    w = sqlite3.connect(path)
    db._apply_cache_schema(w)
    w.execute("PRAGMA journal_mode=WAL")
    w.commit()
    return path, w


def test_1036_message_extraction_reads_the_page_snapshot(tmp_path, monkeypatch):
    """Detects page selection and snippet extraction reading different
    snapshots: a writer that rewrites one selected message and deletes another
    between them must not drop a hit or change its snippet."""
    require_fts5()
    path, w = _wal_store(tmp_path)
    _one_msg(w, 1, text="needle alpha")
    _one_msg(w, 2, text="needle beta")
    w.commit()
    real = cq._extract_fts_snippets
    fired = []

    def racing(conn, **kw):
        if not fired:
            fired.append(1)
            w.execute("UPDATE conversation_messages SET text='needle rewritten' "
                      "WHERE id=2")
            w.execute("DELETE FROM conversation_messages WHERE id=1")
            w.commit()
        return real(conn, **kw)

    monkeypatch.setattr(cq, "_extract_fts_snippets", racing)
    reader = sqlite3.connect(path)
    out = cq.search_conversations(reader, "needle")
    assert fired
    assert [h["uuid"] for h in out["hits"]] == ["u2", "u1"]
    assert [h["snippet"] for h in out["hits"]] == ["[needle] beta", "[needle] alpha"]
    assert out["hits"][1]["snippet_parts"] == [
        {"text": "needle", "match": True}, {"text": " alpha", "match": False}]
    assert reader.in_transaction is False


def test_1036_search_snapshot_transaction_ownership(tmp_path, monkeypatch):
    """Detects a search that ends a caller's transaction, drops TEMP objects the
    caller made first (account scoping's views), fails on the dashboard's
    read-only reader, runs extraction outside its snapshot, or leaks its own
    transaction after an FTS error (the LIKE fallback must still run)."""
    require_fts5()
    path, w = _wal_store(tmp_path)
    _one_msg(w, 1, text="needle alpha")
    w.execute(cc._AI_TITLE_UPSERT_SQL, ("s1", "needle title", "f1.jsonl", 0))
    w.commit()
    w.close()
    real = cq._extract_fts_snippets
    seen = []

    def spy(conn, **kw):
        seen.append(conn.in_transaction)
        return real(conn, **kw)

    monkeypatch.setattr(cq, "_extract_fts_snippets", spy)
    ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    ro.execute("CREATE TEMP VIEW scoped AS SELECT id FROM conversation_messages")
    for kind in ("all", "title"):
        assert cq.search_conversations(ro, "needle", kind=kind)["hits"], kind
        assert ro.in_transaction is False
    assert seen == [True, True]
    assert ro.execute("SELECT COUNT(*) FROM scoped").fetchone() == (1,)

    c = sqlite3.connect(path)
    c.execute("BEGIN")
    c.execute("CREATE TEMP VIEW scoped_txn AS SELECT 1 AS one")
    assert cq.search_conversations(c, "needle")["hits"]
    assert c.in_transaction is True
    assert c.execute("SELECT one FROM scoped_txn").fetchone() == (1,)
    c.execute("ROLLBACK")

    def broken(conn, **kw):
        raise sqlite3.OperationalError("fts gone")

    monkeypatch.setattr(cq, "_extract_fts_snippets", broken)
    out = cq.search_conversations(ro, "needle")
    assert out["mode"] == "like" and out["hits"]
    assert ro.in_transaction is False


# --- #1068 D5: the session cost sum follows (uuid, id), never the plan -------

def _cost_order_db(scope):
    """One session whose document (id) order and timestamp order both differ
    from its (uuid, id) order, with a NULL uuid, an equal-uuid pair and every
    turn key repeated. Under a scope, every row is in that scope."""
    c = sqlite3.connect(":memory:")
    c.executescript(
        "CREATE TABLE conversation_messages (id INTEGER PRIMARY KEY, "
        "session_id TEXT, uuid TEXT, msg_id TEXT, req_id TEXT, "
        "account_key TEXT, timestamp_utc TEXT);"
        "CREATE INDEX idx_conv_session_uuid ON conversation_messages"
        "(session_id, uuid);"
        "CREATE INDEX idx_conv_messages_account_session ON conversation_messages"
        "(account_key, session_id, timestamp_utc, id);"
        "CREATE TABLE session_entries (msg_id TEXT, req_id TEXT, model TEXT, "
        "input_tokens INTEGER, output_tokens INTEGER, cache_create_tokens "
        "INTEGER, cache_read_tokens INTEGER, cost_usd_raw REAL, "
        "cache_create_1h_tokens INTEGER, speed TEXT, mutation_seq INTEGER, "
        "account_key TEXT, timestamp_utc TEXT);")
    accounts = {"table": ["x", None, "y", "unattributed", "x"],
                "real": ["acct-a"] * 5,
                "unattributed": [None, "unattributed", None, "unattributed",
                                 None]}[scope]
    # (id, uuid, key, timestamp): (uuid, id) order -> K2, K3, K1;
    # id order -> K1, K2, K3; timestamp order -> K1, K3, K2.
    rows = [(1, "c", "K1", 1), (2, None, "K2", 5), (3, "a", "K3", 2),
            (4, "a", "K1", 4), (5, "b", "K2", 3)]
    for (rid, uuid, key, ts), acct in zip(rows, accounts):
        c.execute("INSERT INTO conversation_messages VALUES (?,?,?,?,?,?,?)",
                  (rid, "s", uuid, "m" + key, "r" + key, acct, f"t{ts}"))
    for key, raw, seq in (("K1", 1.0, None), ("K2", 1e16, 7), ("K3", -1e16, 3)):
        c.execute("INSERT INTO session_entries VALUES "
                  "(?,?,'m',0,0,0,0,?,0,NULL,?,?,'2026-06-01T00:00:00Z')",
                  ("m" + key, "r" + key, raw, seq, accounts[0]))
    c.execute("CREATE TEMP TABLE _scope (account_key TEXT)")
    c.execute("INSERT INTO _scope VALUES ('acct-a')")
    predicate = {
        "table": None,
        "real": "account_key = (SELECT account_key FROM _scope)",
        "unattributed": "(account_key IS NULL OR account_key = 'unattributed')",
    }[scope]
    if predicate:
        c.execute("CREATE TEMP VIEW conversation_messages AS SELECT * FROM "
                  f"main.conversation_messages WHERE {predicate}")
    return c


def _sum_in(c, order_sql, costs):
    total = 0.0
    keys = dict.fromkeys(c.execute(
        "SELECT msg_id, req_id FROM main.conversation_messages " + order_sql))
    for key in keys:
        total = total + costs[key]
    return total


@pytest.mark.parametrize("scope", ["table", "real", "unattributed"])
def test_session_cost_map_sums_in_uuid_then_id_order(monkeypatch, scope):
    """#1068 D5 (T7). Accuracy failure detected: a session cost whose float
    sum follows the query plan, so a scoped derivation (reading through the
    account index) and the stored unscoped row disagree in the last bits and a
    reused row stops being byte-identical to a fresh one."""
    monkeypatch.setattr(cq, "_entry_cost",
                        lambda model, inp, out, cc, cr, raw, *, cc_1h,
                        speed, request_at: raw)
    c = _cost_order_db(scope)
    costs = {("mK1", "rK1"): 1.0, ("mK2", "rK2"): 1e16, ("mK3", "rK3"): -1e16}
    # The frozen pre-#1068 traversal: the old statement's encounter order
    # through idx_conv_session_uuid, first occurrence of each key, summed.
    frozen = 0.0
    for key in dict.fromkeys(
            (m, r) for _sid, m, r in c.execute(
                "SELECT session_id, msg_id, req_id FROM main.conversation_messages "
                "INDEXED BY idx_conv_session_uuid WHERE session_id IN ('s') "
                "AND msg_id IS NOT NULL AND req_id IS NOT NULL")):
        frozen = frozen + costs[key]
    oracle = _sum_in(c, "ORDER BY uuid IS NOT NULL, uuid, id", costs)
    assert frozen == oracle == 1.0
    # Non-vacuity: the document and timestamp orders give another float.
    assert _sum_in(c, "ORDER BY id", costs) == 0.0
    assert _sum_in(c, "ORDER BY timestamp_utc, id", costs) == 0.0

    assert cq._session_cost_map(c, ["s"]) == {"s": 1.0}
    # The accounting half: three distinct keys with an entry, the NULL
    # mutation_seq one included, and the largest non-NULL sequence.
    assert cq._session_cost_and_accounting_map(c, ["s"]) == {"s": (1.0, 3, 7)}


def test_turn_cost_rows_carry_the_mutation_seq_and_project_to_costs():
    """#1068 D2: the rows behind a session's cost also carry each entry's
    mutation_seq, so the fingerprint's accounting half is read from the very
    rows the cost is."""
    c = _conn()
    _entry(c, source_path="a.jsonl", line_offset=0, model=_MODEL,
           msg_id="m1", req_id="r1", inp=1000, out=500)
    c.execute("UPDATE session_entries SET mutation_seq=41 WHERE msg_id='m1'")
    keys = [("m1", "r1"), ("m-absent", "r-absent")]
    rows = cq._turn_cost_rows_for_keys(c, keys)
    assert set(rows) == {("m1", "r1")} and rows[("m1", "r1")][1] == 41
    assert cq._turn_costs_for_keys(c, keys) == {
        ("m1", "r1"): rows[("m1", "r1")][0]}


def test_missing_column_takes_todays_path():
    """#1068: a store whose rollup lacks input_fingerprint (here the cache
    schema's legacy table) recomputes exactly as before and the refresh is a
    no-op. Stored-data failure detected: a writer raising `no such column` on
    a store migration 013 has not reached."""
    c = _conn()
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         model=_MODEL, msg_id="m1", req_id="r1")
    _entry(c, source_path="a.jsonl", line_offset=0, model=_MODEL,
           msg_id="m1", req_id="r1", inp=1000, out=500)
    assert "input_fingerprint" not in {
        r[1] for r in c.execute("PRAGMA table_info(conversation_sessions)")}
    assert cc._recompute_conversation_sessions(c) is True
    row = c.execute("SELECT msg_count, cost_usd FROM conversation_sessions "
                    "WHERE session_id='s1'").fetchone()
    assert row[0] == 1 and row[1] == round(
        cq._session_cost_map(c, ["s1"])["s1"], 6) > 0
    assert cc._refresh_uncertified_conversation_sessions(c) == 0
