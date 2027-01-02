"""The conversation reader's answers for the fixed corpus.

`tests/fixtures/transcripts/oracle` was written by the reader that kept every
transcript's text in the database. Each test here detects history that a user
had and no longer sees, or a comparison that would not notice it.
"""
from __future__ import annotations

import copy
import os
import re
import subprocess
import sys
from urllib.parse import unquote

import pytest

import _transcript_oracle as oracle
import _transcript_seed as seed


@pytest.fixture(scope="module")
def differences(tmp_path_factory):
    """A process of its own, because cctally binds its data folder at import."""
    out = tmp_path_factory.mktemp("oracle") / "answers"
    built = subprocess.run(
        [sys.executable, oracle.__file__, "--out", str(out)],
        capture_output=True, text=True)
    assert built.returncode == 0, built.stderr[-4000:]
    return oracle.compare(oracle.read_oracle(), oracle.read_oracle(out))


def _provider(problem: str) -> str:
    """Whose conversations the request of a difference asks for."""
    import _lib_conversation_dispatch as dispatch
    request = problem.split(": ", 1)[1]
    key = re.search(r"/(v1\.[^/?:]+)", request)
    ref = key and dispatch.resolve_conversation_ref(unquote(key[1]))
    return "codex" if "source=codex" in request or (
        ref and ref.source == "codex") else "claude"


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_the_reader_gives_the_recorded_answers(differences, provider):
    """Lost history: a message, search hit, payload or exported line that the
    reader named in `meta.json` showed for the same files and this one does not.
    """
    problems = [one for one in differences if _provider(one) == provider]
    assert not problems, f"{len(problems)} differences:\n" + "\n".join(
        problems[:40])


def _answers() -> dict:
    return {"detail": {"/c": {"status": 200, "type": "application/json", "body": {
        "items": [
            {"ts": "2026-07-01T00:00:00Z", "text": "a", "anchor": {"id": 1}},
            {"ts": "2026-07-01T00:00:00Z", "text": "b", "anchor": {"id": 2}},
            {"ts": "2026-07-01T00:00:01Z", "text": "c", "anchor": {"id": 3}}],
        "page": {"next_after": 3}, "pricingSnapshotDate": "2026-07-01"}}},
        "export": {"/c/export": {"status": 200, "type": "text/markdown", "body": [
            "# t", "## You · 2026-07-01T00:00:00Z", "a",
            "## You · 2026-07-01T00:00:00Z", "b",
            "## You · 2026-07-01T00:00:01Z", "c"]}}}


def _items(answers):
    return answers["detail"]["/c"]["body"]["items"]


def _swap(entries, one, two):
    entries[one], entries[two] = entries[two], entries[one]


def _other_ids(answers):
    for item in _items(answers):
        item["anchor"]["id"] += 1000
    answers["detail"]["/c"]["body"]["page"]["next_after"] += 1000


@pytest.mark.parametrize("change", [
    _other_ids,
    lambda a: _swap(_items(a), 0, 1),
    lambda a: _swap(a["export"]["/c/export"]["body"], 2, 4),
    lambda a: a["detail"]["/c"]["body"].update(source_state="present"),
    lambda a: a["detail"]["/c"]["body"].update(
        pricingSnapshotDate="2026-07-02"),
], ids=["ids", "equal times", "equal times in an export", "state field",
        "newer prices"])
def test_a_permitted_difference_passes(change):
    """A correct reader that is rejected, so that its state is never trusted."""
    answers = _answers()
    change(answers)
    assert oracle.compare(_answers(), answers) == []


@pytest.mark.parametrize("change", [
    lambda a: _items(a).pop(),
    lambda a: _items(a)[2].update(text="d"),
    lambda a: _items(a)[2].pop("text"),
    lambda a: _items(a)[2].update(extra=None),
    lambda a: _swap(_items(a), 1, 2),
    lambda a: _items(a)[0].update(copy.deepcopy(_items(a)[1])),
    lambda a: _items(a)[2]["anchor"].update(id=1),
    lambda a: a["detail"]["/c"]["body"]["page"].update(next_after=9),
    lambda a: _swap(a["export"]["/c/export"]["body"], 4, 6),
    lambda a: a["detail"].pop("/c"),
    lambda a: a["detail"]["/c"].update(status=404),
], ids=["a record is missing", "other text", "a field is missing",
        "a new field", "other order", "one record twice", "two records share an id",
        "a page continues elsewhere", "other export order", "no answer",
        "other status"])
def test_a_loss_is_reported(change):
    """Lost history that the comparison would let through."""
    answers = _answers()
    change(answers)
    assert oracle.compare(_answers(), answers)


def _replace_text(value, old: str, new: str):
    if isinstance(value, dict):
        return {key: _replace_text(one, old, new) for key, one in value.items()}
    if isinstance(value, list):
        return [_replace_text(one, old, new) for one in value]
    return value.replace(old, new) if isinstance(value, str) else value


@pytest.mark.parametrize("surface, old, new", [
    ("detail", "-distinct-tail-beta", ""),
    ("detail", "-distinct-tail-beta", "-distinct-tail-alpha"),
    ("detail", "Unique event-only note", "Unique event-only"),
    ("export", "-distinct-tail-beta", ""),
    ("export", "Unique event-only note", "Unique event-only"),
    ("export", "… [truncated]", "… "),
    ("export", "row 00001 of a long table", "row 00001"),
], ids=["a shorter message", "the other message's end", "another message",
        "a shorter export", "another exported message", "no mark",
        "a changed tool output"])
def test_a_named_text_hides_no_other_loss(surface, old, new):
    """A cut or changed text that the accepted texts of #1272 would cover up,
    in the conversations that hold them."""
    recorded = {surface: {
        request: answer for request, answer in
        oracle.read_oracle()[surface].items()
        if oracle._with_whole_texts(surface, answer) != answer}}
    assert recorded[surface]
    assert oracle.compare(recorded, recorded), "the cut texts themselves"
    now = {surface: {request: oracle._with_whole_texts(surface, answer)
                     for request, answer in recorded[surface].items()}}
    assert oracle.compare(recorded, now) == []
    changed = _replace_text(now, old, new)
    assert changed != now
    assert oracle.compare(recorded, changed)


def _patterns(*entries) -> dict:
    return {"export": {"/c/anon-map": {"status": 200, "body": {"patterns": [
        {"name": name, "source": source, "ignoreCase": True, "keepGroup1": True}
        for name, source in entries]}}}}


@pytest.mark.parametrize("change", [
    lambda p: p[0].update(source="key-[a-z]+"),
    lambda p: p[1].update(ignoreCase=False),
    lambda p: p[2].update(keepGroup1=False),
    lambda p: p[2].update(name="secret"),
    lambda p: p.append(dict(p[2])),
    lambda p: p.pop(),
    lambda p: _swap(p, 0, 1),
], ids=["another pattern", "a flag", "a flag of the second", "a name",
        "a third one", "only one", "another place"])
def test_only_the_named_pattern_may_be_wider(change):
    """A reader that no longer finds a key, or finds it in another order, while
    the wider pattern of #1276 is accepted."""
    recorded = _patterns(("aws-key", "AKIA[0-9]+"), ("secret-assignment", "secret="))
    now = _patterns(("aws-key", "AKIA[0-9]+"), ("secret-assignment", "secret[=:]"),
                    ("secret-assignment", "_secret="))
    assert oracle.compare(recorded, now) == []
    change(now["export"]["/c/anon-map"]["body"]["patterns"])
    assert oracle.compare(recorded, now)


def test_a_seed_row_that_no_parser_produces_is_refused(tmp_path):
    """A test that passes on rows a user's files can never lead to."""
    with pytest.raises(ValueError):
        seed.write_claude_transcript(tmp_path, "s", [{
            "uuid": "u1", "timestamp_utc": "2026-07-01T00:00:00Z",
            "entry_type": "assistant", "text": "said", "model": "m",
            "search_tool": "words of a tool that the record does not hold"}])
    with pytest.raises(ValueError):
        seed.write_codex_rollout(tmp_path, [{
            "timestamp_utc": "2026-07-01T00:00:00Z", "kind": "user",
            "text": "said", "search_thinking": "words nobody thought"}],
            native_id="0198dddd-0000-7000-8000-000000000001",
            started="2026-07-01T00:00:00Z")
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_claude_project_keys_match_oracle_without_macos_home_firmlink(
        tmp_path, monkeypatch):
    """The frozen oracle was recorded on macOS, where `/home` is a firmlink to
    `/System/Volumes/Data/home`. On Linux `realpath('/home/u/proj')` stays
    `/home/u/proj`; `_stable_identities` must keep the recorded project keys.
    """
    import _lib_conversation_dispatch as dispatch

    real_realpath = os.path.realpath

    def linux_realpath(path, **kwargs):
        text = os.fspath(path)
        if text == "/home" or text.startswith("/home/"):
            return os.path.normpath(text)
        return real_realpath(path, **kwargs)

    monkeypatch.setattr(os.path, "realpath", linux_realpath)
    memo = {}
    with oracle._stable_identities(tmp_path):
        assert dispatch._claude_project_attribution("/home/u/proj", memo) == (
            "project:0e0782cd12a34cad11c8c3c4", "proj")
        # Repeat with the populated memo dict to confirm cached hits normalize too.
        assert dispatch._claude_project_attribution("/home/u/proj", memo) == (
            "project:0e0782cd12a34cad11c8c3c4", "proj")
        assert dispatch._claude_project_attribution("/home/u/other", memo) == (
            "project:443ad8f2e9cc999efda9bf35", "other")
