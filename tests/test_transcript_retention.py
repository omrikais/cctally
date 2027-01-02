"""What a transcript index leaves out, what leaves it later, and what the
archive keeps of it."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import shutil

import pytest

from _transcript_seed import write_claude_transcript, write_codex_rollout
from test_transcript_generations import (UUIDS, _content, _killed, _served,
                                         kept, life, projects,  # noqa: F401
                                         store)
from test_transcript_ingest import (NATIVE, _accounting, _answer,
                                    _prompt, _said, ingest, ns)  # noqa: F401

SESSIONS = "SELECT session_id FROM conversation_sessions ORDER BY session_id"
OLD, NEW = "2026-05-10T10:00:00.000Z", "2026-06-25T10:00:00.000Z"


@pytest.fixture
def at(life, monkeypatch):  # noqa: F811
    """Set the time and the window. It is the first of July, with 30 days."""
    def set_to(*, days=30, archive=False, now=(2026, 7, 1), hours=0):
        moment = (dt.datetime(*now, tzinfo=dt.timezone.utc)
                  + dt.timedelta(hours=hours))
        monkeypatch.setattr(life._retention, "now_utc", lambda: moment)
        life._cctally_core.CONFIG_PATH.write_text(json.dumps({"conversation": {
            "retention_days": days, "archive": archive}}))
        return moment
    set_to()
    return set_to


def _files(store):  # noqa: F811
    """Every file of the store, as a write would change it. SQLite's own
    bookkeeping beside a database is new after each opening."""
    return {path.name: (path.stat().st_size, None if path.name.endswith("-wal")
                        else path.stat().st_mtime_ns)
            for path in store._folder().glob("transcripts-*")
            if not path.name.endswith(("-shm", ".lock"))
            and not (path.name.endswith("-wal") and not path.stat().st_size)}


def _shown(session_id):
    """The conversation as the viewer gets it, with its state."""
    import _lib_conversation_query as cq
    from _lib_transcript_reader import open_reader
    with open_reader("claude") as reader:
        found = cq.get_conversation(reader, session_id)
        assert not reader.source_state(session_id).fields()
        # The list says the same.
        assert not reader.source_states([session_id])
    return [(item["anchor"], item["text"]) for item in found["items"]]


@pytest.fixture
def reads(monkeypatch):
    """The transcripts that were read, by name."""
    import _lib_transcript_sources as sources
    seen = []
    read = sources._Stream.read

    def noting(self, offset, length):
        seen.append(self._place.rsplit("/", 1)[-1])
        return read(self, offset, length)

    monkeypatch.setattr(sources._Stream, "read", noting)
    return seen


def test_an_old_conversation_goes_and_comes_back_complete(
        life, store, at, reads, projects):  # noqa: F811
    """Old conversations that fill the index again, half a conversation after
    the setting was raised or a new message arrived, and hours of reading the
    same old files."""
    write_claude_transcript(projects, "old", [
        _prompt(1, timestamp_utc=OLD, cwd="/secret/folder"),
        _answer(2, timestamp_utc=OLD), {"ai_title": "A name"}])
    write_claude_transcript(projects, "new", [_prompt(3, timestamp_utc=NEW)])
    life.owner_pass("claude")
    assert _served(store, "claude", SESSIONS) == [("new",)]
    assert _served(store, "claude", UUIDS) == [("u-3",)]
    # An export hides its names all the same.
    assert ("/secret/folder",) in _served(
        store, "claude", "SELECT value FROM scrub JOIN word ON word.id = dir_no")
    reads.clear()
    life.owner_pass("claude")
    life.run_fill("claude", reason="rebuild")
    assert "old.jsonl" not in reads

    at(days=0)
    life.owner_pass("claude")
    everything = _content(store, "claude")
    assert _served(store, "claude", UUIDS) == [("a-2",), ("u-1",), ("u-3",)]
    assert ("old", "A name") in _served(
        store, "claude", "SELECT session_id, ai_title "
        "FROM conversation_ai_titles")
    life.run_fill("claude", reason="rebuild")
    assert _content(store, "claude") == everything

    at()
    result = life.owner_pass("claude").retention
    assert (result.conversations_hidden, result.records_removed,
            result.finished) == (1, 2, True)
    assert _served(store, "claude", SESSIONS) == [("new",)]
    assert _served(store, "claude", UUIDS) == [("u-3",)]
    assert _served(store, "claude", "SELECT COUNT(*) FROM record") == [(1,)]
    write_claude_transcript(projects, "old", [_prompt(4, timestamp_utc=NEW)],
                            file_name="-secret-folder/old.jsonl", append=True)
    life.owner_pass("claude")
    assert _served(store, "claude", SESSIONS) == [("new",), ("old",)]
    assert len(_served(store, "claude", UUIDS)) == 4


def test_old_files_are_looked_through_together(life, ingest, store, at,  # noqa: F811
                                               reads, projects, monkeypatch):
    """An index after a long history that writes the same pages once for each
    of thousands of old files, or a stop after which all are read again."""
    for number in range(1, 10):
        write_claude_transcript(projects, f"old-{number}", [
            _prompt(number, timestamp_utc=OLD)])
    write_claude_transcript(projects, "new", [_prompt(10, timestamp_utc=NEW)])
    monkeypatch.setattr(life._retention, "_SUMMARY_FILES", 4)
    _killed(lambda: life.run_fill("claude", reason="first"), ingest,
            "summaries")
    reads.clear()
    reached = []
    monkeypatch.setattr(ingest, "_reached", reached.append)
    life.owner_pass("claude")
    assert len({name for name in reads if name.startswith("old-")}) == 5
    assert reached.count("summaries") == 2
    assert _served(store, "claude", SESSIONS) == [("new",)]
    assert _served(store, "claude", "SELECT COUNT(*) FROM conversation "
                   "WHERE hidden = 1") == [(9,)]


@pytest.mark.parametrize("order", ["fill", "later"])
def test_a_resumed_conversation_has_its_beginning(life, store, at, projects,  # noqa: F811
                                                  order):
    """A conversation that was resumed after months and starts in the middle,
    because its first file is old."""
    write_claude_transcript(projects, "s", [_prompt(1, timestamp_utc=OLD)],
                            file_name="-synthetic/first.jsonl")
    if order == "later":
        life.owner_pass("claude")
        assert _served(store, "claude", SESSIONS) == []
    write_claude_transcript(projects, "s", [_prompt(2, timestamp_utc=NEW)],
                            file_name="-synthetic/second.jsonl")
    life.owner_pass("claude")
    assert _served(store, "claude", UUIDS) == [("u-1",), ("u-2",)]
    assert _served(store, "claude", "SELECT msg_count, started_utc "
                   "FROM conversation_sessions") == [(2, OLD)]


@pytest.mark.parametrize("window_first", [True, False])
def test_a_running_codex_conversation_stays(ns, life, store, at, tmp_path,  # noqa: F811
                                            window_first):
    """A long task that disappears while it runs, because its last message is
    old."""
    path = write_codex_rollout(tmp_path / "codex", [
        _said(1, timestamp_utc=OLD)], native_id=NATIVE, started=OLD)
    with open(path, "a") as stream:
        stream.write(json.dumps({
            "timestamp": NEW, "type": "event_msg",
            "payload": {"type": "synthetic_progress"}}) + "\n")
    if not window_first:
        at(days=0)
    _accounting(ns, "codex")
    life.owner_pass("codex")
    at()
    result = life.owner_pass("codex").retention
    assert result.conversations_hidden == 0 and result.finished
    count = "SELECT COUNT(*) FROM codex_conversation_rollups"
    assert _served(store, "codex", count) == [(1,)]
    at(now=(2026, 8, 1))
    assert life.owner_pass("codex").retention.conversations_hidden == 1
    assert _served(store, "codex", count) == [(0,)]


def test_one_file_can_hold_an_old_and_a_new_conversation(life, store, at,  # noqa: F811
                                                         projects):
    """An expired conversation that stays in the list as long as a newer one
    is written into its file."""
    write_claude_transcript(projects, "new", [
        _prompt(1, timestamp_utc=OLD, session_id="old"),
        _prompt(2, timestamp_utc=NEW)])
    for _ in range(2):
        life.owner_pass("claude")
        assert _served(store, "claude", SESSIONS) == [("new",)]
        assert _served(store, "claude", UUIDS) == [("u-2",)]
    at(now=(2026, 8, 1))
    life.owner_pass("claude")
    assert _served(store, "claude", "SELECT COUNT(*) FROM record") == [(0,)]


def test_a_file_that_cannot_be_read_never_expires(life, store, at, tmp_path,  # noqa: F811
                                                  projects):
    """Conversations that are thrown away while their disk is unplugged, with
    newer messages on it."""
    at(days=0)
    path = write_claude_transcript(projects, "s", [
        _prompt(1, timestamp_utc=OLD)])
    life.owner_pass("claude")
    away = projects.rename(tmp_path / "unplugged")
    now = at()
    for _ in range(2):
        assert life.owner_pass("claude").retention.conversations_hidden == 0
        assert life.retention_visit("claude", now=now).conversations_hidden == 0
        assert _served(store, "claude", UUIDS) == [("u-1",)]
    away.rename(projects)
    assert path.exists()
    assert life.owner_pass("claude").retention.conversations_hidden == 1
    assert _served(store, "claude", UUIDS) == []


def test_the_list_names_files_that_may_not_be_read_any_more(life, store, at,  # noqa: F811
                                                            projects):
    """A conversation that looks complete in the list and has no text when it
    is opened, because the permission of a file was taken away after it had
    been read; and one that keeps the mark when the permission is back."""
    from _lib_transcript_reader import open_reader

    at(days=0)
    files = [write_claude_transcript(projects, "s", [_prompt(number)],
                                     file_name=f"-synthetic/{number}.jsonl")
             for number in (1, 2)]

    def listed():
        life.owner_pass("claude")
        with open_reader("claude") as reader:
            return {key: state.fields() for key, state
                    in reader.source_states(["s"]).items()}

    assert listed() == {}
    try:
        files[1].chmod(0)
        assert listed() == {"s": {
            "source_state_reason": "permission", "incomplete": 1}}
        files[0].chmod(0)
        assert listed() == {"s": {
            "source_state": "unavailable",
            "source_state_reason": "permission", "incomplete": 2}}
    finally:
        for path in files:
            path.chmod(0o644)
    assert listed() == {}


def test_a_visit_without_work_writes_nothing(ns, life, store, at, tmp_path,  # noqa: F811
                                             projects):
    """A disk that is written to all day although nothing happens."""
    write_claude_transcript(projects, "old", [_prompt(1, timestamp_utc=OLD)])
    write_claude_transcript(projects, "new", [_prompt(2, timestamp_utc=NEW)])
    for number, stamp in ((1, OLD), (2, NEW)):
        write_codex_rollout(
            tmp_path / "codex", [_said(1, timestamp_utc=stamp)],
            native_id=NATIVE[:-1] + str(number), started=stamp)
    _accounting(ns, "codex")
    for provider in ("claude", "codex"):
        life.owner_pass(provider)
        life.owner_pass(provider)
    before = _files(store)
    now = at()
    for provider in ("claude", "codex"):
        life.retention_visit(provider, now=now)
        life.owner_pass(provider)
        life.owner_pass(provider, only_paths=frozenset())
    assert _files(store) == before


def test_old_records_leave_in_small_steps(ingest, life, kept, store,  # noqa: F811
                                          monkeypatch, at, projects):
    """A Mac that writes gigabytes when the setting is lowered, or a deletion
    that starts over after every restart."""
    at(days=0)
    write_claude_transcript(projects, "s", [
        _prompt(n, timestamp_utc=OLD) for n in range(20)])
    life.owner_pass("claude")
    postings = "SELECT COUNT(*), SUM(LENGTH(block)) FROM fts_data"
    index = _served(store, "claude", postings)
    left = "SELECT COUNT(*) FROM record"
    monkeypatch.setitem(life._retention._REMOVE_STEP, "claude", 2)
    monkeypatch.setitem(life._retention._REMOVE_BYTES, "claude", 1024 * 1024)
    at()
    _killed(lambda: life.owner_pass("claude"), ingest, "removed")
    assert _served(store, "claude", left) == [(18,)]
    counts = []
    for minute in range(12):
        now = at(hours=minute / 60)
        result = life.owner_pass("claude").retention
        counts.append(_served(store, "claude", left)[0][0])
        # Gone from the list at once, whatever is still to be removed.
        assert _served(store, "claude", UUIDS) == []
        if result.finished:
            break
    assert result.finished and counts[-1] == 0
    assert max(a - b for a, b in zip([18] + counts, counts)) <= 6
    assert _served(store, "claude", postings) == index
    assert life.retention_visit("claude", now=now).records_removed == 0


def test_the_archive_outlives_the_original(ingest, life, kept, store, at,  # noqa: F811
                                           projects):
    """A copy that lacks what was written before the archive was switched on
    or while the power failed; a conversation without its text although a copy
    is there; or a copy that stays for ever."""
    def copies():
        with contextlib.closing(kept.open_kept(mode="rw")) as conn:
            return [b"\n".join(one.data for one in kept.read_copy(
                conn, copy.source_id)) for copy in
                kept.kept_sources(conn, "claude")]

    path = write_claude_transcript(projects, "s", [
        _prompt(1, timestamp_utc=NEW), _answer(2, timestamp_utc=NEW)])
    life.owner_pass("claude")
    assert copies() == []
    at(archive=True)
    write_claude_transcript(projects, "s", [_prompt(3, timestamp_utc=NEW)],
                            append=True)
    _killed(lambda: life.owner_pass("claude"), ingest, "kept")
    assert b"u-3" in copies()[0]
    assert len(_served(store, "claude", UUIDS)) == 2
    assert life.owner_pass("claude").archived_bytes
    original = path.read_bytes()
    assert copies() == [original.rstrip(b"\n")]
    assert life.owner_pass("claude").archived_bytes == 0
    before = _content(store, "claude")
    shown = _shown("s")

    path.unlink()
    assert _shown("s") == shown
    for hours in (1, 26):
        at(archive=True, hours=hours)
        life.owner_pass("claude")
        assert _shown("s") == shown
    assert _served(store, "claude", "SELECT source_state, kept_source > 0 "
                   "FROM file ORDER BY id") == [("deleted", 0), ("present", 1)]
    after = _content(store, "claude")
    for name in before:
        assert after[name] == before[name], name
    # Switched off, the copy is still read, by a rebuilt index too.
    at(hours=26)
    life.run_fill("claude", reason="rebuild")
    assert _content(store, "claude")["conversation_messages"] == before[
        "conversation_messages"]
    write_claude_transcript(projects, "t", [_prompt(4, timestamp_utc=NEW)])
    life.owner_pass("claude")
    assert len(copies()) == 1

    at(now=(2026, 8, 1))
    result = life.owner_pass("claude").retention
    assert (result.copies_dropped, result.finished) == (1, True)
    assert copies() == []
    assert _served(store, "claude", SESSIONS) == []
    assert _served(store, "claude", "SELECT path FROM file WHERE path LIKE "
                   "'%/s.jsonl'") == []


@pytest.mark.parametrize("archive,visit", [
    (True, True), (True, False), (False, False)])
def test_a_moved_codex_home_shows_each_conversation_once(
        ns, life, store, at, monkeypatch, tmp_path, archive, visit):  # noqa: F811
    """A list with every Codex conversation twice after the folder moved: once
    from its new place, and once from the archive or from the index before."""
    at(days=365, archive=archive)
    home = tmp_path / "codex"
    paths = [write_codex_rollout(home, [_said(number)], started=NEW,
                                 native_id=NATIVE[:-1] + str(number))
             for number in (1, 2, 3)]
    _accounting(ns, "codex")
    life.owner_pass("codex")
    listed = "SELECT title FROM codex_conversation_rollups ORDER BY title"
    assert len(_served(store, "codex", listed)) == 3
    # One is known to be deleted, so the kept store speaks for it.
    paths[2].unlink()
    for hours in (1, 26):
        at(days=365, archive=archive, hours=hours)
        life.owner_pass("codex")
    assert len(_served(store, "codex", listed)) == 3
    shutil.copytree(home, tmp_path / "moved")
    shutil.rmtree(home)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "moved"))
    _accounting(ns, "codex")
    if visit:
        assert life.owner_pass("codex").fill.outcome == "published"
    else:
        assert life.run_fill("codex", reason="rebuild").outcome == "published"
    assert len(_served(store, "codex", listed)) == 2


def test_a_rebuild_after_a_folder_was_renamed_misses_nothing(
        life, store, projects):  # noqa: F811
    """`cache-sync --rebuild` right after a project folder was renamed: every
    conversation of it says that a part is missing, although nothing is."""
    path = write_claude_transcript(projects, "s", [
        _prompt(1, timestamp_utc=NEW), _answer(2, timestamp_utc=NEW)])
    life.run_fill("claude", reason="first")
    before = _shown("s")
    path.parent.rename(projects / "-renamed")
    assert life.run_fill("claude", reason="rebuild").outcome == "published"
    assert _shown("s") == before
    assert _served(store, "claude", "SELECT COUNT(*) FROM file") == [(1,)]
