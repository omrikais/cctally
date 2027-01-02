"""File-path search axis: _derive_file_touches and kind=files cross-session
search (#217 S2 / I-3).

Load-bearing findings exercised:
  * ``_derive_file_touches`` extracts WRITE-class tools only (Edit / MultiEdit /
    Write / NotebookEdit); Read / Bash excluded.
  * P1-3 — two replay lines sharing ``(session_id, uuid)`` do not mix their files.
  * P3-10 — ``kind=files`` returns DISTINCT (session, file_path) anchored to the
    most-recent touch with ``match_kinds:["file"]``, by any part of the path.
  * ``kind=files`` respects the browse filters (filtered-search composes).
  * P1-1 — ``/find?kind=files`` -> 400 (find-kind set excludes ``files``).
"""
from __future__ import annotations

import json
import pathlib
import socketserver
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _lib_conversation as conv  # noqa: E402
import _lib_conversation_query as cq  # noqa: E402
from _transcript_store import (  # noqa: F401 -- fixtures
    _loaded, new_store, store_conn as _conn, store_in, stores)

from conftest import load_script, redirect_paths  # noqa: E402
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, start, stop

_MODEL = "claude-opus-4-8"


def _tu(name, file_path):
    """A normalized tool_use block as it lives in blocks_json (``kind`` key,
    bounded ``input``)."""
    return {"kind": "tool_use", "name": name, "input": {"file_path": file_path}}


def _insert_msg(c, *, session_id, uuid, source_path, byte_offset,
                blocks, timestamp_utc="2026-06-01T00:00:00Z",
                cwd=None, msg_id=None, req_id=None):
    """One assistant message with these blocks."""
    c.message(session_id=session_id, uuid=uuid, source_path=source_path,
              byte_offset=byte_offset, timestamp_utc=timestamp_utc,
              entry_type="assistant", blocks_json=blocks, model=_MODEL,
              msg_id=msg_id, req_id=req_id, cwd=cwd, git_branch="main")


def _touches(c):
    return [tuple(row) for row in c.execute(
        "SELECT session_id, uuid, file_path, tool "
        "FROM conversation_file_touches ORDER BY message_id, file_path, tool")]


# --- I-3a: _derive_file_touches pure helper -------------------------------

def test_derive_file_touches_write_class_only():
    """Plan's literal shape: raw API blocks use ``type``; the helper must extract
    write-class tools only (Read / Bash excluded)."""
    blocks = [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "bin/cctally"}},
        {"type": "tool_use", "name": "Write", "input": {"file_path": "docs/x.md"}},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "bin/cctally"}},
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls bin/cctally"}},
    ]
    assert sorted(conv._derive_file_touches(blocks)) == [
        ("bin/cctally", "Edit"), ("docs/x.md", "Write")]


def test_derive_file_touches_stored_kind_shape():
    """The STORED blocks_json form uses ``kind`` (not ``type``) — the helper must
    also derive touches from the normalized shape."""
    blocks = [
        _tu("Edit", "bin/cctally"),
        _tu("MultiEdit", "bin/_cctally_db.py"),
        _tu("NotebookEdit", "nb.ipynb"),
        {"kind": "tool_use", "name": "Read", "input": {"file_path": "bin/cctally"}},
        {"kind": "thinking", "text": "ponder bin/cctally"},
        {"kind": "tool_result", "text": "edited bin/cctally"},
    ]
    assert sorted(conv._derive_file_touches(blocks)) == [
        ("bin/_cctally_db.py", "MultiEdit"),
        ("bin/cctally", "Edit"),
        ("nb.ipynb", "NotebookEdit"),
    ]


def test_derive_file_touches_skips_missing_or_nonstring_path():
    blocks = [
        {"kind": "tool_use", "name": "Edit", "input": {}},          # no file_path
        {"kind": "tool_use", "name": "Edit", "input": {"file_path": ""}},   # empty
        {"kind": "tool_use", "name": "Write", "input": {"file_path": 5}},   # non-str
        {"kind": "tool_use", "name": "Write"},                      # no input
        "not a dict",
        None,
    ]
    assert conv._derive_file_touches(blocks) == []
    assert conv._derive_file_touches(None) == []
    assert conv._derive_file_touches([]) == []


# --- the touches of a record

def test_replayed_message_keeps_the_files_of_each_line():
    """Two lines of a resumed session share (session_id, uuid) in two files but
    touch different files: each path belongs to its own line, and both are
    found."""
    c = _conn()
    _insert_msg(c, session_id="s1", uuid="u1", source_path="a.jsonl",
                byte_offset=0, blocks=[_tu("Edit", "bin/a"),
                                       _tu("Read", "bin/read")])
    _insert_msg(c, session_id="s1", uuid="u1", source_path="b.jsonl",
                byte_offset=0, blocks=[_tu("Write", "bin/b")])
    assert sorted(_touches(c)) == [("s1", "u1", "bin/a", "Edit"),
                                   ("s1", "u1", "bin/b", "Write")]


# --- I-3d: kind=files cross-session search --------------------------------

def _seed_search_corpus(c):
    # sa: touches bin/cctally (Edit), in proj-a.
    _insert_msg(c, session_id="sa", uuid="ua1", source_path="a.jsonl",
                      byte_offset=0, timestamp_utc="2026-06-01T00:00:00Z",
                      cwd="/home/u/proj-a", msg_id="m1", req_id="r1",
                      blocks=[_tu("Edit", "bin/cctally")])
    # sa later touches bin/cctally AGAIN (Write) — most-recent anchor for that path.
    _insert_msg(c, session_id="sa", uuid="ua2", source_path="a.jsonl",
                       byte_offset=1, timestamp_utc="2026-06-01T01:00:00Z",
                       cwd="/home/u/proj-a", blocks=[_tu("Write", "bin/cctally")])
    # sb: touches bin/cctally-dashboard.py (Edit), in proj-b.
    _insert_msg(c, session_id="sb", uuid="ub1", source_path="b.jsonl",
                      byte_offset=0, timestamp_utc="2026-06-02T00:00:00Z",
                      cwd="/home/u/proj-b", blocks=[_tu("Edit", "bin/cctally-dashboard.py")])
    # sc: touches docs/commands/dashboard.md (Write) — substring 'dashboard' but
    # NOT a 'bin/' prefix.
    _insert_msg(c, session_id="sc", uuid="uc1", source_path="c.jsonl",
                      byte_offset=0, timestamp_utc="2026-06-03T00:00:00Z",
                      cwd="/home/u/proj-c", blocks=[_tu("Write", "docs/commands/dashboard.md")])


def test_kind_files_returns_touching_sessions():
    c = _conn()
    _seed_search_corpus(c)
    res = cq.search_conversations(c, "bin/cctally", kind="files")
    assert res["kind"] == "files"
    # DISTINCT (session, file_path): sa/bin/cctally and sb/bin/cctally-dashboard.py
    # both match the prefix 'bin/cctally'.
    got = {(h["session_id"], h["snippet"]) for h in res["hits"]}
    assert got == {("sa", "bin/cctally"), ("sb", "bin/cctally-dashboard.py")}
    for h in res["hits"]:
        assert h["match_kinds"] == ["file"]
        assert h["session_id"] and h["uuid"]
    # The sa/bin/cctally hit is anchored to the MOST-RECENT touch (the Write at
    # ua2), not the first (Edit at ua1).
    sa_hit = [h for h in res["hits"] if h["session_id"] == "sa"][0]
    assert sa_hit["uuid"] == "ua2"
    assert res["total"] == 2


def test_kind_files_basename_match():
    """#223 item 1 — a bare basename (no leading path separator, not a path
    prefix) matches via substring. The old prefix branch returned nothing for
    a non-prefix basename."""
    c = _conn()
    _seed_search_corpus(c)
    res = cq.search_conversations(c, "dashboard.md", kind="files")
    got = {(h["session_id"], h["snippet"]) for h in res["hits"]}
    assert got == {("sc", "docs/commands/dashboard.md")}
    assert res["total"] == 1


def test_kind_files_fragment_match():
    """#223 item 1 — a mid-path fragment matches every path that contains it
    anywhere (substring), still anchored to each group's most-recent touch.
    The old prefix branch (cctally%) matched nothing because no path STARTS
    with 'cctally'."""
    c = _conn()
    _seed_search_corpus(c)
    res = cq.search_conversations(c, "cctally", kind="files")
    got = {(h["session_id"], h["snippet"]) for h in res["hits"]}
    assert got == {("sa", "bin/cctally"), ("sb", "bin/cctally-dashboard.py")}
    sa_hit = [h for h in res["hits"] if h["session_id"] == "sa"][0]
    assert sa_hit["uuid"] == "ua2"
    assert res["total"] == 2


def test_kind_files_substring_everywhere():
    """#223 item 1 — the Files facet does substring matching for EVERY query
    (no prefix special-case). A no-separator query matches mid-path
    occurrences the old prefix branch excluded; a leading-separator query is
    the same substring match."""
    c = _conn()
    _seed_search_corpus(c)
    # 'dashboard' (no leading separator) now matches BOTH bin/cctally-dashboard.py
    # and docs/commands/dashboard.md (mid-path) — the old prefix branch matched
    # NEITHER (no path starts with 'dashboard').
    res = cq.search_conversations(c, "dashboard", kind="files")
    got = {h["session_id"] for h in res["hits"]}
    assert got == {"sb", "sc"}
    # A leading-separator fragment shared by both bin paths still matches both.
    res2 = cq.search_conversations(c, "/cctally", kind="files")
    assert {h["session_id"] for h in res2["hits"]} == {"sa", "sb"}


def test_kind_files_case_insensitive():
    c = _conn()
    _seed_search_corpus(c)
    res = cq.search_conversations(c, "BIN/CCTALLY", kind="files")
    assert {h["snippet"] for h in res["hits"]} == {
        "bin/cctally", "bin/cctally-dashboard.py"}


def test_kind_files_empty_query_is_empty():
    c = _conn()
    _seed_search_corpus(c)
    res = cq.search_conversations(c, "   ", kind="files")
    assert res["hits"] == [] and res["total"] == 0 and res["kind"] == "files"


def test_kind_files_respects_filters():
    c = _conn()
    _seed_search_corpus(c)
    base = cq.search_conversations(c, "bin", kind="files")["total"]
    filt = cq.search_conversations(c, "bin", kind="files", projects=["proj-a"])
    assert {h["session_id"] for h in filt["hits"]} == {"sa"}
    assert filt["total"] <= base
    assert filt["total"] == 1


def test_files_in_search_kinds_not_find_kinds():
    """P1-1 (kernel side): the cross-session search-kind set carries ``files``;
    the find-kind set does NOT."""
    assert "files" in cq._SEARCH_KINDS
    assert "files" not in cq._FIND_KINDS


def test_find_in_conversation_rejects_files_kind():
    c = _conn()
    _seed_search_corpus(c)
    with pytest.raises(ValueError):
        cq.find_in_conversation(c, "sa", "bin/cctally", kind="files")


# --- HTTP route: the kind-validation split (P1-1) -------------------------

def _seed_http_cache(ns, tmp_path, monkeypatch):
    c = store_in(ns, monkeypatch, tmp_path)
    _insert_msg(c, session_id="s1", uuid="h1", source_path="a.jsonl",
                byte_offset=0, blocks=[_tu("Edit", "bin/cctally")],
                cwd="/home/u/proj")
    c.publish()


def _boot(ns, tmp_path, monkeypatch):
    import datetime as dt
    redirect_paths(ns, monkeypatch, tmp_path)
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))
    _seed_http_cache(ns, tmp_path, monkeypatch)
    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]
    DataSnapshot = ns["DataSnapshot"]
    snap = DataSnapshot(
        current_week=None, forecast=None, trend=[], sessions=[],
        last_sync_at=None, last_sync_error=None,
        generated_at=dt.datetime(2026, 6, 3, 12, 0, tzinfo=dt.timezone.utc),
        percent_milestones=[], weekly_history=[],
        weekly_periods=[], monthly_periods=[],
        blocks_panel=[], daily_panel=[])
    HandlerCls.snapshot_ref = SnapshotRef(snap)
    HandlerCls.hub = SSEHub()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    HandlerCls.cctally_host = "127.0.0.1"
    HandlerCls.cctally_expose_transcripts = False
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), HandlerCls)
    srv._test_thread = start(srv)
    return srv


def _get(port, path):
    from http.client import HTTPConnection
    c = HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    c.request("GET", path)
    r = c.getresponse()
    body = r.read()
    status = r.status
    c.close()
    return status, body


def test_find_rejects_files_kind_400(tmp_path, monkeypatch):
    """P1-1: the shared /find route 400s ``files`` (find-kind set excludes it); it
    MUST NOT reach the kernel and 500."""
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, body = _get(port, "/api/conversation/s1/find?q=bin&kind=files")
        assert status == 400, (status, body)
        assert "error" in json.loads(body)
    finally:
        stop(srv, srv._test_thread)


def test_search_accepts_files_kind_200(tmp_path, monkeypatch):
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, body = _get(port, "/api/conversation/search?q=bin/cctally&kind=files")
        assert status == 200, (status, body)
        out = json.loads(body)
        assert out["kind"] == "files"
        assert out["hits"] and out["hits"][0]["session_id"] == "s1"
        assert out["hits"][0]["match_kinds"] == ["file"]
    finally:
        stop(srv, srv._test_thread)
