import json
import sys
import pathlib


sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _cctally_cache as cc
import _lib_conversation_query as cq
from _transcript_store import (  # noqa: F401 -- fixtures
    _loaded, new_store, store_conn as _conn, store_msg as _msg, stores)

_MODEL = "claude-opus-4-8"  # real id from CLAUDE_MODEL_PRICING so cost > 0


def test_session_source_paths_returns_distinct_files():
    c = _conn()
    _msg(c, session_id="s1", uuid="h1", source_path="/p/a.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:00:00Z", entry_type="human", text="hi")
    _msg(c, session_id="s1", uuid="a1", source_path="/p/a.jsonl", byte_offset=1,
         timestamp_utc="2026-06-01T00:00:05Z", entry_type="assistant", text="x",
         model=_MODEL, msg_id="m1", req_id="r1")
    _msg(c, session_id="s1", uuid="a2", source_path="/p/b.jsonl", byte_offset=0,
         timestamp_utc="2026-06-01T00:01:00Z", entry_type="assistant", text="y",
         model=_MODEL, msg_id="m2", req_id="r2")
    _msg(c, session_id="s2", uuid="o1", source_path="/p/c.jsonl", byte_offset=0,
         timestamp_utc="2026-06-02T00:00:00Z", entry_type="human", text="z")
    got = sorted(cq.session_source_paths(c, "s1"))
    assert got == [str(c.path("/p/a.jsonl")), str(c.path("/p/b.jsonl"))]


def test_session_source_paths_unknown_session_is_empty():
    c = _conn()
    assert cq.session_source_paths(c, "nope") == []


from conftest import load_script, redirect_paths


def _asst_line(uuid, msg_id, req_id, text, *, sid="s1",
               ts="2026-06-01T00:00:00Z", model="claude-opus-4-8", out_tokens=5):
    return json.dumps({
        "type": "assistant", "uuid": uuid, "sessionId": sid,
        "requestId": req_id, "timestamp": ts,
        "message": {"role": "assistant", "id": msg_id, "model": model,
                    "content": [{"type": "text", "text": text}],
                    "usage": {"input_tokens": 10, "output_tokens": out_tokens,
                              "cache_creation_input_tokens": 0,
                              "cache_read_input_tokens": 0}},
    }) + "\n"


def test_a_look_at_some_files_leaves_the_others_alone(tmp_path, monkeypatch):
    """A live tail that reads one file: conversations of files it did not look
    at disappear, or a pass over some files is taken for a look at all."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_transcript_index as ingest
    import _lib_transcript_store as store
    projects = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    projects.mkdir(parents=True)
    a, b = projects / "a.jsonl", projects / "b.jsonl"
    a.write_text(_asst_line("a1", "m1", "r1", "A"))
    b.write_text(_asst_line("b1", "m2", "r2", "B", sid="s2"))
    assert ingest.sync_transcripts("claude").full_walk_complete
    b.unlink()
    with a.open("a") as stream:
        stream.write(_asst_line("a2", "m3", "r3", "AA"))
    stats = ingest.sync_transcripts("claude", only_paths={str(a)})
    assert (stats.files_processed, stats.full_walk_complete) == (1, False)
    conn = store.connect(store.serving_index("claude").path, "ro")
    try:
        assert conn.execute("SELECT uuid FROM conversation_messages "
                            "ORDER BY uuid").fetchall() == [
            ("a1",), ("a2",), ("b1",)]
    finally:
        conn.close()


def test_live_tail_default_on(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    assert ns["_config_known_value"]({}, "dashboard.live_tail") is True


def test_live_tail_set_false_then_read(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cfg = {"dashboard": {"live_tail": False}}
    assert ns["_config_known_value"](cfg, "dashboard.live_tail") is False


# --- #787 / #861 spec 5.9: the live-tail cycle's two phases -----------------
#
# A live-tail stream runs under the request_writer ceiling. Each cycle reads
# through a query(interactive) session and ingests growth only through the
# request-writer entries, so a stream can never create, migrate, recover or
# launch anything (owner work) on a request thread.


def _tail_once(port, jsonl, events_path, appends):
    from tests._support_http import read_event
    from tests.test_dashboard_conversation_events import _open_sse
    s = _open_sse(port, events_path)
    try:
        read_event(s, marker="event: baselined")
        for line in appends:
            with open(jsonl, "a", encoding="utf-8") as fh:
                fh.write(line)
            read_event(s, marker="event: tail")
    finally:
        s.close()


def test_live_tail_cycle_only_ingest_current(tmp_path, monkeypatch):
    """Detects a live-tail cycle that reaches an owner entry (WRITE, STARTUP,
    MAINTENANCE or LAUNCH) from the request thread: every guard event while a
    stream tails growth asks only for READ or INGEST_CURRENT, and is granted."""
    from tests._support_http import stop
    from tests.test_dashboard_conversation_events import _asst_line as line
    from tests.test_dashboard_conversation_events import _boot
    ns = load_script()
    srv, _projects, jsonl = _boot(ns, tmp_path, monkeypatch)
    core = ns["_cctally_core"]
    events = []
    monkeypatch.setattr(core, "CAPABILITY_OBSERVERS", [events.append])
    try:
        _tail_once(srv.server_address[1], jsonl, "/api/conversation/s1/events",
                   [line("a2", "m2", "r2", "answer two", sid="s1")])
    finally:
        stop(srv, srv._test_thread)
    assert events, "the cycle reached no guarded entry at all"
    assert {e.capability for e in events} <= {"READ", "INGEST_CURRENT"}, (
        sorted({(e.entry, e.capability) for e in events
                if e.capability not in ("READ", "INGEST_CURRENT")}))
    assert all(e.permitted for e in events)


def test_live_tail_phase_switching_under_ceiling(tmp_path, monkeypatch):
    """Detects a read phase that holds the ingest capability, or an ingest
    that runs at a query authority: across two growth cycles, every statement
    the stream reads runs at query (no INGEST_CURRENT), every request entry
    runs at the request_writer ceiling, and the phases alternate."""
    from tests._support_http import stop
    from tests.test_dashboard_conversation_events import _asst_line as line
    from tests.test_dashboard_conversation_events import _boot
    ns = load_script()
    srv, _projects, jsonl = _boot(ns, tmp_path, monkeypatch)
    core = ns["_cctally_core"]
    store = sys.modules["_cctally_store"]
    trail = []

    def on_read(_sql):
        a = core.current_authority()
        trail.append(("read", a.kind if a else None,
                      bool(a and "INGEST_CURRENT" in a.capabilities)))

    def on_event(e):
        if e.capability == "INGEST_CURRENT":
            trail.append(("ingest", e.authority, True))

    monkeypatch.setattr(store, "_TRACE_HOOK", on_read)
    monkeypatch.setattr(core, "CAPABILITY_OBSERVERS", [on_event])
    try:
        _tail_once(srv.server_address[1], jsonl, "/api/conversation/s1/events",
                   [line("a2", "m2", "r2", "answer two", sid="s1"),
                    line("a3", "m3", "r3", "answer three", sid="s1")])
    finally:
        stop(srv, srv._test_thread)
    reads = [t for t in trail if t[0] == "read"]
    ingests = [t for t in trail if t[0] == "ingest"]
    assert reads and ingests, trail
    assert {t[1] for t in reads} == {"query"}, sorted(set(reads))
    assert not any(t[2] for t in reads), "a read phase held INGEST_CURRENT"
    assert {t[1] for t in ingests} == {"request_writer"}, sorted(set(ingests))
    # read -> ingest -> read, at least twice.
    phases = [t[0] for i, t in enumerate(trail)
              if i == 0 or trail[i - 1][0] != t[0]]
    assert phases.count("ingest") >= 2 and phases[-1] == "read", phases
