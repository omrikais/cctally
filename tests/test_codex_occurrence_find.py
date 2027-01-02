from __future__ import annotations

import pathlib
import sys

import pytest

from _codex_zstd_fixtures import conversation_records, write_rollout
from _transcript_store import CodexStore
from conftest import load_script, redirect_paths


BIN_DIR = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _lib_codex_conversation_query as query  # noqa: E402

SESSION = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0f1d"


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    """Write the one conversation and read it. Returns the store, its key and
    the function that writes the rollout again."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    day = home / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    store = CodexStore()

    def write(*items):
        write_rollout(
            day / f"rollout-2026-07-20T10-00-00-{SESSION}.jsonl",
            conversation_records(0, session_id=SESSION) + [
                {"timestamp": f"2026-07-20T10:{at // 60:02d}:{at % 60:02d}.000Z",
                 "type": "response_item", "payload": item}
                for at, item in enumerate(items, 1)])
        store.sync()
        return store.reader.execute(
            "SELECT conversation_key FROM codex_conversation_rollups"
            ).fetchone()[0]

    yield store, write
    store.close()


def _said(text):
    return {"type": "message", "role": "assistant", "phase": "output",
            "content": [{"type": "output_text", "text": text}]}


def _find(store, key, needle="hit", *, regex=False, case_sensitive=False,
          kind="all", **options):
    return query.find_occurrences_in_codex_conversation(
        store, key, needle, regex=regex, case_sensitive=case_sensitive,
        kind=kind, **options)


def _ids(*pages):
    return [one["occurrence_id"] for page in pages
            for one in page["page"]["occurrences"]]


def test_pages_all_occurrences_without_duplicates(conversation):
    store, write = conversation
    key = write(*(_said(f"hit {number}") for number in range(205)))
    first = _find(store, key)
    assert first["total"] == 205
    assert len(first["page"]["occurrences"]) == 100
    assert first["page"]["previous_cursor"] is None
    assert first["page"]["next_cursor"].startswith("ofc1.")
    second = _find(store, key, cursor=first["page"]["next_cursor"])
    third = _find(store, key, cursor=second["page"]["next_cursor"])
    ids = _ids(first, second, third)
    assert len(ids) == len(set(ids)) == 205
    assert third["page"]["start_index"] == 200
    assert third["page"]["next_cursor"] is None

    maximum = _find(store, key, limit=200)
    assert len(maximum["page"]["occurrences"]) == 200
    wrapped_last = _find(store, key, limit=200, direction="previous")
    assert wrapped_last["page"]["start_index"] == 5
    assert len(wrapped_last["page"]["occurrences"]) == 200
    tail = _find(store, key, limit=200, cursor=maximum["page"]["next_cursor"])
    backward = _find(store, key, limit=200, direction="previous",
                     cursor=tail["page"]["previous_cursor"])
    assert backward["page"]["start_index"] == 0
    assert _ids(backward) == _ids(maximum)

    last_100 = _find(store, key, limit=100, direction="previous")
    middle_100 = _find(store, key, limit=100, direction="previous",
                       cursor=last_100["page"]["previous_cursor"])
    head_5 = _find(store, key, limit=100, direction="previous",
                   cursor=middle_100["page"]["previous_cursor"])
    assert head_5["page"]["start_index"] == 0
    assert len(head_5["page"]["occurrences"]) == 5
    assert _ids(head_5, middle_100, last_100) == ids


def test_cursor_staleness_and_around_append_reconciliation(conversation):
    store, write = conversation
    said = [_said(f"hit {number}") for number in range(4)]
    key = write(*said[:3])
    first = _find(store, key, limit=1)
    selected = first["page"]["occurrences"][0]["occurrence_id"]
    cursor = first["page"]["next_cursor"]
    store.sync()
    # A look that found nothing new keeps the page and its cursor.
    assert _find(store, key, limit=1) == first
    assert _find(store, key, limit=1, cursor=cursor)["page"]["start_index"] == 1

    write(*said)
    with pytest.raises(query.StaleFindCursor):
        _find(store, key, limit=1, cursor=cursor)
    reconciled = _find(store, key, limit=1, around=selected)
    assert reconciled["selection_stale"] is False
    assert _ids(reconciled) == [selected]

    write(_said("something else"), *said[1:])
    stale = _find(store, key, limit=1, around=selected)
    assert stale["selection_stale"] is True
    assert stale["page"]["start_index"] == 0


def test_regex_case_kind_and_surfaces(conversation):
    store, write = conversation
    key = write(
        {"type": "reasoning", "summary": [
            {"type": "summary_text", "text": "\u00c4bc abc"}]},
        {"type": "function_call", "name": "shell", "call_id": "c1",
         "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "abc"})
    assert _find(store, key, "\u00e4BC")["total"] == 1
    thinking = _find(store, key, "abc", regex=True, case_sensitive=True,
                     kind="thinking")
    assert thinking["total"] == 1
    assert thinking["page"]["occurrences"][0]["match_kinds"] == ["thinking"]
    tools = _find(store, key, "(?=a)|abc", regex=True, case_sensitive=True,
                  kind="tools")
    assert tools["total"] == 1, "zero-width regex matches are omitted"
    [occurrence] = tools["page"]["occurrences"]
    assert occurrence["surface"] == "output"
    assert occurrence["disclosure"], "the reader has to open the tool's card"
