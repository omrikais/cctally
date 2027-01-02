"""Conversations read from their original files.

Each test detects a page that shows old or foreign words as if they were the
conversation, leaves out a part without a sign of it, or mixes two states of
the store in one answer.
"""
from __future__ import annotations

import os
import sys
import threading

import pytest

import _cctally_core
import _cctally_transcript_lifecycle as lifecycle
import _lib_conversation_query as cq
import _lib_transcript_reader as transcripts
import _lib_transcript_sources as sources
import _transcript_seed as seed
from _codex_zstd_fixtures import compress_in_place
from _transcript_store import (  # noqa: F401
    CodexStore, _loaded, guard_reads, new_store, store_conn, stores)
from conftest import load_script, redirect_paths


@pytest.fixture
def told(monkeypatch):
    """What the owner was told."""
    seen = []
    monkeypatch.setattr(_cctally_core, "notify_owner",
                        lambda store, readiness: seen.append(
                            (store, set(readiness.obligations))))
    return seen


def _two_files():
    store = store_conn()
    for number, name in enumerate(("a.jsonl", "b.jsonl")):
        store.message(session_id="s1", uuid=f"u{number}", entry_type="human",
                      source_path=name, text=f"words of {name}",
                      timestamp_utc=f"2026-06-01T00:0{number}:00Z")
    return store.publish()


def _remove(path):
    path.unlink()


def _overwrite(path):
    """Other words of the same length, with the old times."""
    was = path.stat()
    path.write_bytes(path.read_bytes().replace(b"words of", b"SECRETS "))
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))


def _lock(path):
    path.chmod(0)


def _nothing(_path):
    pass


@pytest.mark.parametrize("first,second,shown,fields", [
    (_nothing, _remove, 1, {"source_state_reason": "missing",
                            "incomplete": 1}),
    (_remove, _remove, 0, {"source_state": "missing_pending",
                           "source_state_reason": "missing",
                           "incomplete": 1}),
    (_nothing, _lock, 1, {"source_state_reason": "permission",
                          "incomplete": 1}),
    (_nothing, _overwrite, 0, {"source_state": "changed",
                               "source_state_reason": "digest",
                               "incomplete": 1}),
], ids=["one-missing", "all-missing", "no-permission", "rewritten"])
def test_what_cannot_be_read_is_named_and_never_shown(
        told, first, second, shown, fields):
    """A conversation that ends early with no hint that more was there, or the
    words of a file that was rewritten since it was read. The owner hears of
    it, so that the list says the same soon."""
    store = _two_files()
    first(store.path("a.jsonl"))
    second(store.path("b.jsonl"))
    try:
        detail = cq.get_conversation(store, "s1")
    finally:
        store.path("a.jsonl").parent.chmod(0o755)
        if store.path("b.jsonl").exists():
            store.path("b.jsonl").chmod(0o644)
    assert [item["text"] for item in detail["items"]] == [
        "words of a.jsonl"][:shown]
    assert "SECRETS" not in repr(detail)
    assert {name: detail.get(name) for name in (
        "source_state", "source_state_reason", "incomplete")
        if name in detail} == fields
    assert told == [("transcripts-claude", {"transcript_unread"})]


def test_paging_through_a_conversation_with_a_gap_reads_it_once(
        told, monkeypatch):
    """Every page of a long conversation takes as long as the first one, for
    as long as one of its files is missing; or the file is back and the page
    goes on without it."""
    store = _two_files()
    words = store.path("b.jsonl").read_bytes()
    built = []
    assemble = cq._assemble_session
    monkeypatch.setattr(cq, "_assemble_session", lambda *args: (
        built.append(1), assemble(*args))[1])

    def page():
        found = cq.get_conversation(store, "s1")
        return len(found["items"]), found.get("incomplete"), len(built)

    store.path("b.jsonl").unlink()
    with monkeypatch.context() as later:
        later.setattr(transcripts, "GAP_SECONDS", 0)
        assert [page(), page()] == [(1, 1, 1), (1, 1, 2)]
    assert [page(), page()] == [(1, 1, 3), (1, 1, 3)]
    store.path("b.jsonl").write_bytes(words)
    assert [page(), page()] == [(2, None, 4), (2, None, 4)]


def test_two_requests_for_one_conversation_both_name_what_is_missing(
        monkeypatch):
    """The viewer asks for the page and the outline at the same time and one
    of the two builds the conversation for both. The other must not pass a
    part of it off as the whole."""
    store = _two_files()
    store.path("b.jsonl").unlink()
    waiting, answers = threading.Event(), []

    class Flight(cq._AssemblyFlight):
        def __init__(self):
            super().__init__()
            wait = self.event.wait
            self.event.wait = lambda: (waiting.set(), wait())

    monkeypatch.setattr(cq, "_AssemblyFlight", Flight)

    def ask():
        with (_cctally_core.establish_authority("query"),
              transcripts.open_reader("claude") as reader):
            answers.append(cq.get_conversation(reader, "s1"))

    second = threading.Thread(target=ask)
    check = sources._before_reading

    def meanwhile():
        check()
        if second.ident is None:
            second.start()
            assert waiting.wait(20)

    monkeypatch.setattr(sources, "_before_reading", meanwhile)
    answers.append(cq.get_conversation(store, "s1"))
    second.join(20)
    assert [answer.get("incomplete") for answer in answers] == [1, 1]


def test_originals_are_not_read_inside_a_store_session():
    """The owner cannot write for as long as a slow disk takes to answer a
    reader."""
    store = _two_files()
    with store.unit() as conn:
        ids = [row[0] for row in conn.execute(
            "SELECT id FROM conversation_messages")]
        with pytest.raises(RuntimeError):
            store.records(ids)
    assert len(store.records(ids)) == 2


class _Handler:
    no_sync = False

    def __init__(self):
        self.answers = []

    def log_error(self, *_args):
        pass

    def _respond_json(self, status, body):
        self.answers.append((status, body))


@pytest.mark.parametrize("change", ["published", "read again"])
@pytest.mark.parametrize("times", [1, 2])
def test_a_change_during_a_request_is_not_mixed_into_its_answer(
        monkeypatch, change, times):
    """One half of a conversation from before a change and the other from
    after it. The request starts again; when that fails as well the client is
    told to come back."""
    store = _two_files()
    dashboard = sys.modules["_cctally_dashboard_conversation"]
    check, asked = sources._before_reading, []

    def meanwhile():
        """After the rows were chosen and before their text is read."""
        check()
        if change == "read again" and len(changed) < min(len(asked), times):
            changed.append(1)
            path = store.path("b.jsonl")
            path.write_bytes(path.read_bytes().replace(
                b"words of", f"{len(asked)} words of".encode()))
            lifecycle.owner_pass("claude")

    changed = []
    monkeypatch.setattr(sources, "_before_reading", meanwhile)

    def kernel(reader):
        asked.append(1)
        body = {"items": [item["text"] for item in cq.get_conversation(
            reader, "s1")["items"]]}
        reader.end_unit()
        if change == "published" and len(asked) <= times:
            assert lifecycle.run_fill(
                "claude", reason="rebuild").outcome == "published"
        return body

    handler = _Handler()
    ok, body = dashboard._run_conversation_query_impl(
        handler, kernel, "/api/conversation", account=None)
    assert len(asked) == 2
    if times == 1:
        assert ok and not handler.answers
        assert len(body["items"]) == 2
    else:
        assert not ok
        (status, answer), = handler.answers
        assert (status, answer["status"]) == (200, "degraded")


def test_a_page_that_takes_too_long_ends():
    """A request that reads for minutes from a disk that hardly answers."""
    _two_files()
    with transcripts.open_reader("claude", deadline_s=0.0) as reader:
        with pytest.raises(sources.SourceDeadline):
            cq.get_conversation(reader, "s1")


# --- Codex ---------------------------------------------------------------------

NATIVE = "0199aaaa-bbbb-7ccc-8ddd-00000000cafe"


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """The Codex folder, and a store over it."""
    redirect_paths(load_script(), monkeypatch, tmp_path)
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    guard_reads(monkeypatch)
    # Nothing that another test parsed.
    monkeypatch.setattr(sources, "_memo", sources.ParseMemo())
    store = CodexStore()
    yield home, store
    store.close()


def _codex_key(store):
    return store.execute(
        "SELECT conversation_key FROM codex_conversation_rollups").fetchone()[0]


def test_a_rollout_without_a_decoder_names_the_remedy(
        codex, monkeypatch, capsys):
    """Codex compressed the rollouts of a user whose Python cannot read zstd.
    The conversation must stay in the list and in the results, and the command
    must say what to install."""
    import _cctally_transcript
    import _lib_codex_conversation_query as query
    import _lib_codex_rollout_container as container
    from test_transcript_cli import _ns_export

    home, store = codex
    path = seed.write_codex_rollout(home, [
        {"kind": "user", "text": "the needle",
         "timestamp_utc": "2026-07-20T10:00:01Z"}],
        native_id=NATIVE, started="2026-07-20T10:00:00Z")
    store.sync()
    key = _codex_key(store)
    compress_in_place(path)
    store.sync()
    store.close()
    monkeypatch.setattr(sources, "_memo", sources.ParseMemo())
    monkeypatch.setattr(container, "resolve_zstd_backend",
                        lambda: container.UNAVAILABLE)

    detail = query.get_codex_conversation(store, key, effective_speed="standard")
    assert (detail["source_state"], detail["source_state_reason"]) == (
        "unavailable", "decoder-unavailable")
    listed = query.list_codex_conversations(store, effective_speed="standard")
    assert [row["conversation_key"] for row in listed["rows"]] == [key]
    hit, = query.search_codex_conversations(
        store, "needle", effective_speed="standard")["hits"]
    assert (hit["snippet"], hit["source_state"]) == (None, "unavailable")
    store.close()

    capsys.readouterr()
    args = _ns_export(key, raw=True)
    assert _cctally_transcript.cmd_transcript(args) == 1
    said = capsys.readouterr()
    assert said.out == ""
    assert "pip install backports.zstd" in said.err


def test_two_accounts_in_one_rollout_never_see_each_others_records(codex):
    """Codex writes a prompt twice. When the login changes between the two
    lines, each account has one of them; the reader of one account must not
    learn the other's key, count or title from the pair."""
    import _lib_codex_conversation_query as query
    from test_codex_bounded_ingest import _expected_key

    home, store = codex
    seed.sign_in_codex(home, "first")
    rows = [
        {"kind": "user", "text": "one prompt",
         "timestamp_utc": "2026-07-20T10:00:01Z"},
        {"type": "event_msg", "timestamp": "2026-07-20T10:00:01Z",
         "payload": {"type": "user_message", "message": "one prompt"}},
        {"kind": "assistant", "text": "answer to the second",
         "timestamp_utc": "2026-07-20T10:00:03Z"}]
    seed.write_codex_rollout(home, rows[:1], native_id=NATIVE,
                             started="2026-07-20T10:00:00Z")
    store.sync()
    seed.sign_in_codex(home, "second")
    seed.write_codex_rollout(home, rows, native_id=NATIVE,
                             started="2026-07-20T10:00:00Z")
    store.sync()
    key = _codex_key(store)

    seen = {}
    for account in ("first", "second"):
        store.scoped(_expected_key(account, f"{account}@example.com"))
        listed, = query.list_codex_conversations(
            store, effective_speed="standard")["rows"]
        detail = query.get_codex_conversation(
            store, key, effective_speed="standard")
        found = query.search_codex_conversations(
            store, "one prompt", effective_speed="standard")
        seen[account] = {
            "count": listed["count"], "title": listed["title"],
            "items": {item["item_key"] for item in detail["items"]},
            "blocks": {block["block_key"] for item in detail["items"]
                       for block in item["blocks"]},
            "hits": {hit["item_key"] for hit in found["hits"]},
        }
        assert found["total"] == 1
    assert "answer to the second" not in repr(seen["first"])
    assert (seen["first"]["count"], seen["second"]["count"]) == (1, 2)
    for name in ("items", "blocks", "hits"):
        assert not seen["first"][name] & seen["second"][name], name
