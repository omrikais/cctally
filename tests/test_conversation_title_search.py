"""kind=title cross-session search + the kind-validation split + filtered-search
(#217 S2 / E7 + Filtered-search; subtasks I-2c / I-2d).

Kernel-level tests plus HTTP-route tests
that boot a real ``DashboardHTTPHandler`` to prove the kind-validation split
(``/find?kind=title`` → 400, never 500) and that the search route threads the
browse filters.

Load-bearing findings exercised:
  * P1-1 — ``/find?kind=title`` returns 400 (search-kinds include ``title``;
    find-kinds do NOT), never a 500 KeyError.
  * P2-9 — ``kind=title`` ``total`` counts ONLY anchorable sessions (a title row
    whose session has no surviving message rows is excluded from both ``total``
    and the page).
"""
from __future__ import annotations

import json
import pathlib
import re
import socketserver
import sys
import threading

import pytest
from _fts5_gate import require_fts5  # the ONE FTS5 capability gate (#630 S6)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _lib_conversation_query as cq  # noqa: E402
from _transcript_store import (  # noqa: F401 -- fixtures
    _loaded, new_store, store_conn as _conn, store_msg as _msg,
    store_in, stores)

from conftest import load_script, redirect_paths  # noqa: E402
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, start, stop

_MODEL = "claude-opus-4-8"


def _title(c, sid, title, path="a.jsonl"):
    c.title(sid, title, path)


def _seed_titles(c):
    # s1: title matches 'refactor', anchorable (has a message row).
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi",
         cwd="/home/u/proj", git_branch="main")
    _msg(c, session_id="s1", uuid="a1", source_path="a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant",
         text="ok", model=_MODEL, msg_id="m1", req_id="r1", cwd="/home/u/proj")
    _title(c, "s1", "refactor the cache module")
    # s2: title does NOT match 'refactor'.
    _msg(c, session_id="s2", uuid="h2", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human", text="yo",
         cwd="/home/u/other")
    _title(c, "s2", "budget weekly usage", "b.jsonl")


# --- I-2c: kind=title kernel search ---------------------------------------

@pytest.mark.parametrize("fa", [True, False])
def test_kind_title_returns_session_hit(fa):
    c = _conn()
    if fa:
        require_fts5()
    _seed_titles(c)
    res = cq.search_conversations(c, "refactor", kind="title", fts_available=fa)
    assert res["kind"] == "title"
    assert len(res["hits"]) == 1
    h = res["hits"][0]
    assert h["session_id"] == "s1"
    assert h["uuid"] == "h1"                       # anchored to the FIRST turn
    assert h["match_kinds"] == ["title"]
    assert "refactor" in h["snippet"].lower()      # snippet = the matched title
    assert h["title"] == "refactor the cache module"
    # one hit per session; total == #anchorable matching sessions.
    assert res["total"] == 1


@pytest.mark.parametrize("fa", [True, False])
def test_kind_title_total_counts_only_anchorable(fa):
    """P2-9: a title row whose session has NO message rows must not count toward
    total or appear in the page."""
    c = _conn()
    if fa:
        require_fts5()
    # s-orphan: title matches 'orphan' but the session has no conversation_messages.
    _title(c, "s-orphan", "orphan title here")
    # s-real: anchorable match for 'orphan'.
    _msg(c, session_id="s-real", uuid="hr", source_path="r.jsonl", byte_offset=0,
         timestamp_utc="2026-06-05T00:00:00Z", entry_type="human", text="x",
         cwd="/home/u/r")
    _title(c, "s-real", "orphan rescue plan")
    res = cq.search_conversations(c, "orphan", kind="title", fts_available=fa)
    assert {h["session_id"] for h in res["hits"]} == {"s-real"}
    assert res["total"] == len(res["hits"]) == 1


def test_kind_title_empty_query_is_empty():
    c = _conn()
    _seed_titles(c)
    res = cq.search_conversations(c, "   ", kind="title", fts_available=False)
    assert res["hits"] == [] and res["total"] == 0 and res["kind"] == "title"


def test_title_in_search_kinds_not_find_kinds():
    """P1-1 (kernel side): the cross-session search-kind set carries ``title``;
    the find-kind set does NOT (so the shared /find route 400s it, not 500s)."""
    assert "title" in cq._SEARCH_KINDS
    assert "title" not in cq._FIND_KINDS


def test_find_in_conversation_rejects_title_kind():
    """find_in_conversation must reject ``title`` with ValueError (route → 400),
    NOT reach _KIND_COLUMN/_FIND_KIND_COLUMNS and KeyError → 500."""
    c = _conn()
    _seed_titles(c)
    with pytest.raises(ValueError):
        cq.find_in_conversation(c, "s1", "refactor", kind="title")


# --- I-2d: filtered-search -------------------------------------------------

def _seed_filter_corpus(c):
    # proj-a session, cost via a session_entries-backed turn; matches 'needle'.
    _msg(c, session_id="sa", uuid="ua", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="assistant",
         text="the needle in the haystack", model=_MODEL, msg_id="m1",
         req_id="r1", cwd="/home/u/proj-a")
    # proj-b session; also matches 'needle'.
    _msg(c, session_id="sb", uuid="ub", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="assistant",
         text="another needle entirely", model=_MODEL, msg_id="m2",
         req_id="r2", cwd="/home/u/proj-b")


@pytest.mark.parametrize("fa", [True, False])
def test_search_applies_project_filter(fa):
    c = _conn()
    if fa:
        require_fts5()
    _seed_filter_corpus(c)
    base = cq.search_conversations(c, "needle", kind="all", fts_available=fa)
    assert base["total"] == 2
    filt = cq.search_conversations(c, "needle", kind="all",
                                   projects=["proj-a"], fts_available=fa)
    assert {h["session_id"] for h in filt["hits"]} == {"sa"}
    assert filt["total"] == 1


@pytest.mark.parametrize("fa", [True, False])
def test_search_applies_date_filter(fa):
    c = _conn()
    if fa:
        require_fts5()
    _seed_filter_corpus(c)
    # date_to is the EXCLUSIVE next-day bound; only sa (2026-06-01) qualifies.
    res = cq.search_conversations(c, "needle", kind="all",
                                  date_to="2026-06-02T00:00:00Z", fts_available=fa)
    assert {h["session_id"] for h in res["hits"]} == {"sa"}
    assert res["total"] == 1


@pytest.mark.parametrize("fa", [True, False])
def test_title_kind_respects_filters(fa):
    c = _conn()
    if fa:
        require_fts5()
    # two anchorable sessions, both titles match 'plan'.
    _msg(c, session_id="ta", uuid="hta", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="x",
         cwd="/home/u/proj-a")
    _title(c, "ta", "the grand plan")
    _msg(c, session_id="tb", uuid="htb", source_path="b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human", text="y",
         cwd="/home/u/proj-b")
    _title(c, "tb", "another plan", "b.jsonl")
    res = cq.search_conversations(c, "plan", kind="title",
                                  projects=["proj-b"], fts_available=fa)
    assert {h["session_id"] for h in res["hits"]} == {"tb"}
    assert res["total"] == 1


def test_search_no_filter_byte_stable():
    c = _conn()
    _seed_filter_corpus(c)
    a = cq.search_conversations(c, "needle", kind="all", fts_available=False)
    # The pre-filter-arg signature still defaults to the same shape.
    b = cq.search_conversations(c, "needle", kind="all", fts_available=False,
                                date_from=None, date_to=None, projects=None,
                                cost_min=None, cost_max=None, rebuild_min=None)
    assert a == b


# --- HTTP routes: the kind-validation split (P1-1) ------------------------

def _seed_http_cache(ns, tmp_path, monkeypatch):
    c = store_in(ns, monkeypatch, tmp_path)
    _msg(c, session_id="s1", uuid="h1", timestamp_utc="2026-06-01T00:00:00Z",
         entry_type="human", text="hi", cwd="/home/u/proj", git_branch="main")
    _title(c, "s1", "refactor the cache")
    for index, (sid, accounts, title) in enumerate(_1062_SESSIONS):
        for line, account in enumerate(accounts):
            _msg(c, session_id=sid, uuid=f"{sid}-{line}",
                 source_path=f"{sid}.jsonl",
                 timestamp_utc=f"2026-06-0{index + 2}T00:0{line}:00Z",
                 entry_type="human", text=f"prompt {sid} {line}",
                 cwd="/home/u/proj", account_key=account)
        _title(c, sid, title, f"{sid}.jsonl")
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


def test_search_accepts_title_kind_200(tmp_path, monkeypatch):
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, body = _get(port, "/api/conversation/search?q=refactor&kind=title")
        assert status == 200, (status, body)
        out = json.loads(body)
        assert out["kind"] == "title"
        assert out["hits"] and out["hits"][0]["session_id"] == "s1"
        assert out["hits"][0]["match_kinds"] == ["title"]
    finally:
        stop(srv, srv._test_thread)


def test_search_threads_browse_filters(tmp_path, monkeypatch):
    """The search route must call _parse_conversation_filters and thread the
    filter dict into the kernel (filtered-search). A project filter for a
    non-existent project drops the only hit."""
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        status, body = _get(
            port, "/api/conversation/search?q=refactor&kind=title&projects=nope")
        assert status == 200, (status, body)
        out = json.loads(body)
        assert out["hits"] == [] and out["total"] == 0
        # a bad numeric filter is a 400 (parsed by _parse_conversation_filters).
        status, body = _get(
            port, "/api/conversation/search?q=refactor&kind=title&cost_min=abc")
        assert status == 400, (status, body)
    finally:
        stop(srv, srv._test_thread)


# --- #1036: title snippets as structured parts ------------------------------

_BRACKET_TITLE = "Review [P1] findings for the tail poll"


def _title_original(c, sid, left="[", right="]"):
    """SQLite's own title snippet() on the same connection (the pre-#1036 bytes,
    or with empty decorations the plain excerpt)."""
    return c.execute(
        f"SELECT snippet(conversation_title_fts, 0, '{left}', '{right}', ' … ', 12) "
        "FROM conversation_title_fts f "
        "JOIN conversation_ai_titles t ON t.rowid = f.rowid "
        "WHERE f.conversation_title_fts MATCH ? AND t.session_id = ?",
        (cq._fts_query("findings", prefix_last=True), sid)).fetchone()[0]


def _seed_bracket_title(c, title=_BRACKET_TITLE):
    _msg(c, session_id="s1", uuid="h1", source_path="a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi",
         cwd="/home/u/proj")
    _title(c, "s1", title)


def test_1036_title_parts_keep_literal_brackets():
    """Detects the title path marking `[P1]` (a literal bracket pair in the
    title) instead of only the FTS match, or drifting the legacy bytes."""
    require_fts5()
    c = _conn()
    _seed_bracket_title(c)
    res = cq.search_conversations(c, "findings", kind="title")
    hit, = res["hits"]
    assert res["total"] == 1
    assert hit["snippet_parts"] == [
        {"text": "Review [P1] ", "match": False},
        {"text": "findings", "match": True},
        {"text": " for the tail poll", "match": False}]
    assert hit["snippet"] == _title_original(c, "s1") == \
        "Review [P1] [findings] for the tail poll"


def test_1036_title_marker_collision_is_retried():
    """Detects a title containing a whole marker being parsed as a highlight."""
    require_fts5()
    c = _conn()
    _seed_bracket_title(c, "cctally:0:open findings [x]")
    hit, = cq.search_conversations(c, "findings", kind="title")["hits"]
    assert "".join(p["text"] for p in hit["snippet_parts"]) == \
        _title_original(c, "s1", left="", right="")
    assert [p["text"] for p in hit["snippet_parts"] if p["match"]] == ["findings"]
    assert hit["snippet"] == _title_original(c, "s1")


def test_1036_title_like_hit_is_one_unmatched_part():
    """Detects the title LIKE fallback inventing a highlight or changing bytes."""
    c = _conn()
    _seed_bracket_title(c)
    hit, = cq.search_conversations(
        c, "findings", kind="title", fts_available=False)["hits"]
    assert hit["snippet"] == _BRACKET_TITLE
    assert hit["snippet_parts"] == [{"text": _BRACKET_TITLE, "match": False}]


# --- #1062: account-scoped title search over HTTP ---------------------------

_1062_A = "a" * 32
_1062_B = "b" * 32
# (session, account per message, title), one file each.
_1062_SESSIONS = (
    ("sa1", (_1062_A, _1062_A), _BRACKET_TITLE),
    ("sb1", (_1062_B, _1062_B), "Bravo findings first"),
    ("sa2", (_1062_A, _1062_A), "Alpha findings second"),
    ("smx", (_1062_A, _1062_B), "Mixed findings session"),
)


@pytest.mark.parametrize("qualified", [False], ids=["legacy"])
def test_1062_account_title_search_route_is_fts_and_account_local(
        tmp_path, monkeypatch, qualified):
    """Detects the dashboard's account-focused title search returning nothing
    (or another account's or a mixed session's title), or degrading to LIKE
    with no highlight, on the legacy and the qualified `source=claude` route."""
    require_fts5()
    ns = load_script()
    srv = _boot(ns, tmp_path, monkeypatch)
    disp = ns["_load_sibling"]("_lib_conversation_dispatch")
    try:
        port = srv.server_address[1]
        prefix = "source=claude&" if qualified else ""
        status, body = _get(
            port, f"/api/conversation/search?{prefix}q=findings&kind=title")
        assert status == 200, (status, body)
        assert json.loads(body)["total"] == 4, "unscoped reference"
        status, body = _get(
            port, f"/api/conversation/search?{prefix}q=findings&kind=title"
            f"&account={_1062_A}")
        assert status == 200, (status, body)
        out = json.loads(body)
        assert out["mode"] == "fts"
        assert out["total"] == 2
        if qualified:
            keys = {h["conversation_key"] for h in out["hits"]}
            assert keys == {disp._mint_claude_conversation_key(s)
                            for s in ("sa1", "sa2")}
        else:
            assert {h["session_id"] for h in out["hits"]} == {"sa1", "sa2"}
        for hit in out["hits"]:
            assert [p["text"] for p in hit["snippet_parts"] if p["match"]] == [
                "findings"]
    finally:
        stop(srv, srv._test_thread)


# --- #1093: the first-turn anchor is resolved per matched session ----------

_1093_A = "a" * 32


def _seed_1093_corpus(c, account=None):
    """Eight sessions whose titles match ``plan``, across two projects and two
    model families; one whose two earliest rows share a timestamp (the earlier
    line is the anchor), one whose earliest row has no timestamp, an orphan
    title, and a non-matching titled session."""
    who = {} if account is None else {"account_key": account}

    def row(sid, uuid, ts, etype="human", model=None, proj="proj-a"):
        if ts is None:
            return c.record(session_id=sid, uuid=uuid, timestamp_utc=None,
                            source_path=f"{sid}.jsonl", content=f"turn {uuid}")
        _msg(c, session_id=sid, uuid=uuid, source_path=f"{sid}.jsonl",
             timestamp_utc=ts, entry_type=etype, text=f"turn {uuid}",
             model=model, cwd=f"/home/u/{proj}", **who,
             **({"msg_id": f"m-{uuid}", "req_id": f"r-{uuid}"}
                if etype == "assistant" else {}))

    sonnet = "claude-sonnet-4-5"
    row("t-tie", "z-first", "2026-06-10T00:00:00Z")
    row("t-tie", "a-second", "2026-06-10T00:00:00Z")
    row("t-tie", "tie-late", "2026-06-10T00:05:00Z", "assistant", sonnet)
    _title(c, "t-tie", "plan alpha tie", "t-tie.jsonl")
    if account is None:
        row("t-null", "n-ts", "2026-06-12T00:00:00Z", "assistant", _MODEL,
            "proj-b")
        row("t-null", "n-null", None)
        _title(c, "t-null", "plan alpha null", "t-null.jsonl")
    for i, (day, proj, model) in enumerate((
            ("2026-05-03", "proj-a", _MODEL),
            ("2026-05-20", "proj-b", sonnet),
            ("2026-06-05", "proj-a", sonnet),
            ("2026-06-20", "proj-b", _MODEL),
            ("2026-07-02", "proj-a", _MODEL),
            ("2026-07-15", "proj-b", sonnet))):
        sid = f"s0{i}"
        row(sid, f"{sid}-h", f"{day}T01:00:00Z", proj=proj)
        row(sid, f"{sid}-a", f"{day}T01:00:05Z", "assistant", model, proj)
        _title(c, sid, f"plan {'alpha ' if i % 2 else ''}number {i}",
               f"{sid}.jsonl")
    _title(c, "t-orphan", "plan alpha orphan", "orphan.jsonl")
    row("t-other", "o-h", "2026-06-15T00:00:00Z")
    _title(c, "t-other", "budget weekly usage", "t-other.jsonl")


@pytest.mark.parametrize("fa", [True, False], ids=["fts", "like"])
def test_1093_title_search_anchors_pages_and_filters(fa):
    """Accuracy failure detected: a Titles hit anchored to another turn than the
    session's first one, pages that repeat or lose a session, an orphan title
    counted, or a filter that is not applied to the count as to the page."""
    if fa:
        require_fts5()
    c = _conn()
    _seed_1093_corpus(c)

    def ask(**options):
        return cq.search_conversations(c, options.pop("q", "plan"), kind="title",
                                       fts_available=fa, **options)

    newest = ["s05", "s04", "s03", "t-null", "t-tie", "s02", "s01", "s00"]
    everything = ask(limit=500)
    assert [h["session_id"] for h in everything["hits"]] == newest
    assert everything["total"] == len(newest)
    by_sid = {h["session_id"]: h for h in everything["hits"]}
    assert by_sid["t-tie"]["uuid"] == "z-first"
    assert by_sid["t-null"]["uuid"] == "n-null"
    assert by_sid["t-null"]["ts"] is None
    pages = [ask(limit=3, offset=at) for at in (0, 3, 6, 30)]
    assert [h for page in pages for h in page["hits"]] == everything["hits"]
    assert {page["total"] for page in pages} == {len(newest)}
    for filters, expected in (
            ({"date_from": "2026-06-01T00:00:00Z",
              "date_to": "2026-07-01T00:00:00Z"},
             ["s03", "t-null", "t-tie", "s02"]),
            ({"projects": ["proj-b"]}, ["s05", "s03", "t-null", "s01"]),
            ({"models": ["sonnet"]}, ["s05", "t-tie", "s02", "s01"]),
            ({"date_from": "2026-05-15T00:00:00Z", "models": ["opus"],
              "projects": ["proj-a"]}, ["s04"])):
        found = ask(**filters)
        assert [h["session_id"] for h in found["hits"]] == expected, filters
        assert found["total"] == len(expected), filters


@pytest.mark.parametrize("scope", [None, _1093_A], ids=["unscoped", "real"])
def test_1093_title_statements_seek_per_session(scope):
    """Machine-safety failure detected: a Titles count or page that walks every
    stored record (on a real store, minutes of disk reads per search) instead of
    seeking the matched sessions' own."""
    require_fts5()
    c = _conn()
    _seed_1093_corpus(c, scope)
    reader = c.scoped(scope).reader
    asked, execute = [], reader.execute
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(reader, "execute", lambda sql, args=(): (
            asked.append((sql, args)), execute(sql, args))[1])
        assert cq.search_conversations(reader, "plan", kind="title")["hits"]
    title = [one for one in asked if "conversation_title_fts" in one[0]
             and "snippet(" not in one[0]]
    assert len(title) == 2, "the count and the page"
    for sql, args in title:
        plan = [row[3] for row in execute("EXPLAIN QUERY PLAN " + sql, args)]
        records = [step for step in plan if re.match(r"(SCAN|SEARCH) r\b", step)]
        assert records, plan
        assert all(step.startswith("SEARCH") and (
            "conversation_id=?" in step or "rowid=?" in step)
            for step in records), plan


