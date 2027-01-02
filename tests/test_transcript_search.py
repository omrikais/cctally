"""Search over an index that knows the words and not the text.

Each test detects a match that a user cannot find any more, one that is counted
although it is gone, or an excerpt of something else.
"""
from __future__ import annotations

import json

import pytest

import _lib_conversation_fts_integrity as integrity
import _lib_conversation_query as cq
import _lib_transcript_sources as sources
from _transcript_store import (  # noqa: F401
    _loaded, new_store, store_conn, stores)
from tests._fts5_gate import requires_fts5


def _hits(answer):
    return [(hit["session_id"], hit["uuid"]) for hit in answer["hits"]]


def _store(count=1, word="needle"):
    store = store_conn()
    for number in range(count):
        store.message(
            session_id=f"s{number}", uuid=f"u{number}", entry_type="human",
            source_path=f"{number}.jsonl", text=f"a {word} in {number}",
            timestamp_utc=f"2026-06-0{number + 1}T00:00:00Z")
    return store


@requires_fts5
def test_a_removed_message_is_neither_found_nor_counted():
    """The words of a removed message stay in the index until it is rebuilt. A
    total that counts them promises hits that no page has."""
    store = _store(3)
    assert cq.search_conversations(store, "needle")["total"] == 3
    store.forget("1.jsonl")
    store.message(session_id="s1", uuid="other", entry_type="human",
                  source_path="1.jsonl", text="nothing of it here",
                  timestamp_utc="2026-06-02T00:00:00Z")
    for kind in ("all", "prompts"):
        answer = cq.search_conversations(store, "needle", kind=kind)
        assert sorted(_hits(answer)) == [("s0", "u0"), ("s2", "u2")]
        assert answer["total"] == 2


@requires_fts5
def test_a_hit_stays_when_its_original_is_away():
    """A match that vanishes from the results, or a total that differs from
    them, because the disk with the transcripts is not mounted."""
    store = _store(2).publish()
    store.path("1.jsonl").unlink()
    answer = cq.search_conversations(store, "needle")
    away, = [hit for hit in answer["hits"] if hit["session_id"] == "s1"]
    here, = [hit for hit in answer["hits"] if hit["session_id"] == "s0"]
    assert answer["total"] == 2
    assert (away["snippet"], away["snippet_parts"]) == (None, [])
    assert away["source_state"] == "missing_pending"
    assert here["snippet"] == "a [needle] in 0"
    assert "source_state" not in here


@requires_fts5
def test_no_excerpt_of_a_file_rewritten_after_the_page_was_chosen(monkeypatch):
    """Words of a file as the hit that it does not hold any more."""
    store = _store(1).publish()
    path = store.path("0.jsonl")
    check = sources._before_reading

    def rewrite():
        check()
        path.write_bytes(path.read_bytes().replace(b"needle", b"SECRET"))

    monkeypatch.setattr(sources, "_before_reading", rewrite)
    hit, = cq.search_conversations(store, "needle")["hits"]
    assert hit["snippet"] is None
    assert hit["source_state"] == "changed"


# --- without FTS5 --------------------------------------------------------------

@pytest.fixture
def no_fts5(monkeypatch):
    monkeypatch.setattr(integrity, "fts5_module_available", lambda: False)


@pytest.fixture
def slow(monkeypatch):
    """Let the time of every request be over after so many originals."""
    def after(count):
        read = []
        check = sources._before_reading
        real = sources._Clock.is_late

        def one_more():
            check()
            read.append(1)

        monkeypatch.setattr(sources, "_before_reading", one_more)
        monkeypatch.setattr(sources._Clock, "is_late", lambda self: (
            len(read) > count or real(self)))
        return read.clear
    return after


def test_an_old_match_is_reached_by_going_on(no_fts5, slow):
    """The only match is in the oldest conversation. A first answer without a
    hit that looks final hides it for ever."""
    store = _store(5, "straw")
    store.message(session_id="old", uuid="found", entry_type="human",
                  source_path="old.jsonl", text="the needle",
                  timestamp_utc="2026-01-01T00:00:00Z")
    store.publish()
    again = slow(2)
    first = cq.search_conversations(store, "needle")
    assert (first["hits"], first["total"]) == ([], 0)
    assert first["partial"]["searched_to_utc"] == "2026-06-04T00:00:00Z"
    answer, rounds = first, 1
    while "partial" in answer:
        again()
        answer = cq.search_conversations(
            store, "needle", continuation=answer["partial"]["next_cursor"])
        rounds += 1
        assert rounds < 6
    assert _hits(answer) == [("old", "found")]
    assert answer["hits"][0]["snippet"] == "the needle"


def test_every_hit_comes_once_over_the_pages(no_fts5):
    """A page that begins in the middle of a conversation repeats or skips one
    of its matches. The index may be filled anew between two pages."""
    import _cctally_transcript_lifecycle as lifecycle
    store = _store(2)
    for number in range(5):
        store.message(session_id="s1", uuid=f"more{number}",
                      entry_type="assistant", source_path="1.jsonl",
                      text=f"needle {number}",
                      timestamp_utc="2026-06-02T01:00:00Z")
    found, cursor = [], None
    for _page in range(4):
        answer = cq.search_conversations(
            store, "needle", limit=2, continuation=cursor)
        found += _hits(answer)
        if "partial" not in answer:
            break
        cursor = answer["partial"]["next_cursor"]
        store.close()
        lifecycle.run_fill("claude", reason="rebuild")
    assert len(found) == answer["total"] == 7
    assert len(set(found)) == 7


@pytest.mark.parametrize("change", [
    {"query": "straw"}, {"kind": "prompts"}, {"cost_min": 1.0},
    {"continuation": "scan.bm8"}], ids=lambda change: next(iter(change)))
def test_a_continuation_belongs_to_its_search(no_fts5, change):
    """A cursor that is used for other words goes on in the middle and hides
    every match before it."""
    from _lib_transcript_search import InvalidContinuation
    store = _store(2)
    first = cq.search_conversations(store, "needle", limit=1)
    asked = {"query": "needle", "continuation":
             first["partial"]["next_cursor"], **change}
    with pytest.raises(InvalidContinuation):
        cq.search_conversations(store, asked.pop("query"), **asked)


def test_the_command_prints_where_to_go_on_and_accepts_it(
        no_fts5, slow, capsys):
    """The CLI's part of the same: an old match, reached by the printed
    cursor."""
    from test_transcript_cli import _ns_search
    store = _store(3, "straw")
    store.message(session_id="old", uuid="found", entry_type="human",
                  source_path="old.jsonl", text="the needle",
                  timestamp_utc="2026-01-01T00:00:00Z")
    store.publish().close()
    again = slow(2)
    assert store.ns["cmd_transcript"](_ns_search("needle")) == 0
    text = capsys.readouterr().out
    cursor = text.rsplit("--cursor ", 1)[1].split()[0]
    again()
    assert store.ns["cmd_transcript"](
        _ns_search("needle", cursor=cursor, json=True)) == 0
    answer = json.loads(capsys.readouterr().out)
    assert [hit["uuid"] for hit in answer["hits"]] == ["found"]
    assert "partial" not in answer


# --- compressed rollouts -------------------------------------------------------

@requires_fts5
def test_a_page_of_compressed_rollouts_ends_in_time(
        tmp_path, monkeypatch, slow):
    """Most rollouts are compressed, and an excerpt costs the decoding of a
    whole file. A page that waits for all of them never comes; one that leaves
    out what it did not read hides matches. No file is decoded twice."""
    import _lib_codex_conversation_query as codex_query
    import _lib_codex_rollout_container as container
    import _transcript_seed as seed
    from _transcript_store import CodexStore, guard_reads
    from conftest import load_script, redirect_paths

    redirect_paths(load_script(), monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    guard_reads(monkeypatch)
    for number in range(4):
        seed.write_codex_rollout(tmp_path / "codex", [
            {"kind": kind, "text": f"{kind} needle {number}",
             "timestamp_utc": f"2026-07-2{number}T10:00:01Z"}
            for kind in ("user", "assistant")],
            native_id=f"0199aaaa-bbbb-7ccc-8ddd-00000000000{number}",
            started=f"2026-07-2{number}T10:00:00Z", compressed=True)
    store = CodexStore()
    store.sync()
    monkeypatch.setattr(sources, "_memo", sources.ParseMemo())
    opened, real = [], container.open_decoded

    def counted(path, *args, **kwargs):
        opened.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(container, "open_decoded", counted)
    slow(1)
    try:
        answer = codex_query.search_codex_conversations(
            store, "needle", effective_speed="standard")
    finally:
        store.close()
    assert answer["total"] == len(answer["hits"]) == 8
    read = [hit for hit in answer["hits"] if hit["snippet"] is not None]
    assert 0 < len(read) < 8
    assert len(opened) == len(set(opened))
