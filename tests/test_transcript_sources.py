"""Sources of transcripts: what is read, what is refused, what counts as gone."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil
import time

import pytest

from _transcript_seed import write_claude_transcript, write_codex_rollout
from conftest import load_script, redirect_paths

DAY = 24 * 3600
START = "2026-06-01T10:00:00.000Z"
NATIVE = "019e0000-0000-7000-8000-000000000001"


@pytest.fixture
def ns(monkeypatch, tmp_path):
    loaded = load_script()
    redirect_paths(loaded, monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    (tmp_path / "claude" / "projects").mkdir(parents=True)
    (tmp_path / "codex" / "sessions").mkdir(parents=True)
    return loaded


@pytest.fixture
def sources(ns):
    import _lib_transcript_sources
    return _lib_transcript_sources


def _prompt(number, text=None):
    return {"entry_type": "human", "uuid": f"u-{number}",
            "timestamp_utc": f"2026-06-01T10:00:{number:02d}.000Z",
            "text": text or f"question {number}", "cwd": "/synthetic"}


def _said(number, kind="user", family="response_item", **more):
    return {"kind": kind, "record_family": family,
            "timestamp_utc": f"2026-06-01T10:00:{number:02d}.000Z",
            "text": f"words {number}", **more}


def _projects(tmp_path):
    return tmp_path / "claude" / "projects"


def _read(sources, adapter, source, *, records=None):
    """Every batch of a source, and what the parser makes of it."""
    limits = sources.BatchLimits(records=records)
    cursor, parsed = None, []
    state = adapter.resume(source, None)
    while True:
        batch = adapter.read_records(source, cursor, limits)
        found, state = adapter.parse(batch.records, state)
        parsed += found
        cursor = batch.cursor
        if batch.end_reached:
            adapter.close()
            return cursor, parsed
        # As after a restart of the process.
        state = adapter.resume(source, state.dump())


def _addresses(sources, source, cursor, parsed):
    known = dataclasses.replace(source, cursor=cursor)
    return [sources.RecordAddress(number, known, one.offset, one.length,
                                  one.digest)
            for number, one in enumerate(parsed)]


def _fetch(sources, addresses, memo=None, **more):
    return sources.fetch_records(
        addresses, deadline=time.monotonic() + 30,
        memo=memo or sources.ParseMemo(), **more)


# --- records are only what was indexed ----------------------------------------

def _rewritten(path, _tmp):
    data = path.read_bytes()
    path.write_bytes(data.replace(b"question 2", b"QUESTION 2"))


def _rewritten_with_old_times(path, tmp):
    st = path.stat()
    _rewritten(path, tmp)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def _cut(path, _tmp):
    os.truncate(path, path.read_bytes().index(b"question 2"))


def _file_is_a_link(path, tmp):
    shutil.copy(path, tmp / "elsewhere.jsonl")
    path.unlink()
    path.symlink_to(tmp / "elsewhere.jsonl")


def _folder_is_a_link(path, tmp):
    shutil.move(path.parent, tmp / "elsewhere")
    path.parent.symlink_to(tmp / "elsewhere")


@pytest.mark.parametrize("remembered", [False, True], ids=["read", "memo"])
@pytest.mark.parametrize("change", [
    _rewritten, _rewritten_with_old_times, _cut, _file_is_a_link,
    _folder_is_a_link], ids=lambda change: change.__name__.strip("_"))
def test_a_changed_file_never_supplies_a_record(sources, tmp_path, change,
                                                remembered):
    """Text of another file, or text that was edited later, shown as this
    message (S11)."""
    path = write_claude_transcript(_projects(tmp_path), "s1", [
        _prompt(1), _prompt(2), _prompt(3)])
    adapter = sources.adapter("claude")
    source, = adapter.discover().sources
    wanted = _addresses(sources, source, *_read(sources, adapter, source))
    memo = sources.ParseMemo()
    if remembered:
        found = _fetch(sources, wanted, memo)
        assert [found[n].message.text for n in range(3)] == [
            "question 1", "question 2", "question 3"]
    change(path, tmp_path)
    found = _fetch(sources, wanted, memo)
    assert found[1].state == "changed"
    if change in (_file_is_a_link, _folder_is_a_link):
        assert {gap.state for gap in found.values()} == {"changed"}


def test_an_append_needs_no_second_parse_and_a_memo_hit_no_read(
        sources, tmp_path, monkeypatch):
    """Every page of a running conversation parsed again from its start."""
    rows = [_prompt(1), _prompt(2)]
    path = write_claude_transcript(_projects(tmp_path), "s1", rows)
    adapter = sources.adapter("claude")
    source, = adapter.discover().sources
    wanted = _addresses(sources, source, *_read(sources, adapter, source))
    memo = sources.ParseMemo()
    first = _fetch(sources, wanted, memo)
    monkeypatch.setattr(sources.ClaudeAdapter, "parse_one", None)
    with monkeypatch.context() as patch:
        patch.setattr(sources, "_Stream", None)
        assert _fetch(sources, wanted, memo) == first
    write_claude_transcript(_projects(tmp_path), "s1", [_prompt(3)],
                            append=True)
    assert _fetch(sources, wanted, memo) == first
    os.utime(path)
    assert _fetch(sources, wanted, memo) == first


def test_the_memo_stays_within_its_limit(sources, tmp_path):
    """A dashboard whose memory grows with every conversation it showed."""
    write_claude_transcript(_projects(tmp_path), "s1", [
        _prompt(n, f"{n} " * 5000) for n in range(1, 9)])
    adapter = sources.adapter("claude")
    source, = adapter.discover().sources
    wanted = _addresses(sources, source, *_read(sources, adapter, source))
    memo = sources.ParseMemo(limit_bytes=40_000)
    found = _fetch(sources, wanted, memo)
    assert len(found) == 8 and 0 < memo.size_bytes <= 40_000


def test_a_request_out_of_time_says_so(sources, tmp_path):
    """A page that waits for a slow disk without an end."""
    write_claude_transcript(_projects(tmp_path), "s1", [_prompt(1)])
    adapter = sources.adapter("claude")
    source, = adapter.discover().sources
    wanted = _addresses(sources, source, *_read(sources, adapter, source))
    with pytest.raises(sources.SourceDeadline):
        sources.fetch_records(wanted, deadline=time.monotonic() - 1,
                              memo=sources.ParseMemo())


def test_only_ordinary_files_inside_the_roots_are_sources(sources, tmp_path):
    """A pipe that blocks the ingest for good, or a file outside the
    transcript folders that a hook names."""
    outside = tmp_path / "outside.jsonl"
    outside.write_text("{}\n")
    inside = write_claude_transcript(_projects(tmp_path), "s1", [_prompt(1)])
    os.mkfifo(inside.with_name("pipe.jsonl"))
    link = inside.with_name("linked.jsonl")
    link.symlink_to(outside)
    adapter = sources.adapter("claude")
    found = adapter.discover()
    assert found.complete
    assert {s.path: s.container_path is not None for s in found.sources} == {
        str(inside): inside.resolve() != inside, str(link): True}
    named = adapter.targets([str(outside), str(inside),
                             str(inside.with_name("pipe.jsonl"))])
    assert [s.path for s in named] == [str(inside)]


@pytest.mark.parametrize("compressed", [False, True])
def test_a_codex_event_alone_is_what_it_was_in_its_rollout(
        sources, tmp_path, compressed):
    """A message that loses its turn, its model or its conversation when the
    viewer reads it again by its place."""
    write_codex_rollout(tmp_path / "codex", [
        _said(1, turn_id="turn-1", model="gpt-5"), _said(2, "assistant"),
        _said(3, turn_id="turn-2", model="gpt-5.1"),
        {"kind": "reasoning", "search_thinking": "thought",
         "timestamp_utc": START}],
        native_id=NATIVE, started=START, compressed=compressed)
    adapter = sources.adapter("codex")
    source, = adapter.discover().sources
    assert source.path.endswith(".jsonl")
    cursor, parsed = _read(sources, adapter, source)
    wanted = [address._replace(context=(
        source.path, source.source_root_key, thread, one.row.turn_id,
        one.row.model))
        for thread in [parsed[0].thread]
        for address, one in zip(
            _addresses(sources, source, cursor, parsed), parsed)]
    found = _fetch(sources, wanted)
    assert [found[n].message for n in range(len(parsed))] == [
        one.message for one in parsed]
    assert [found[n].event for n in range(len(parsed))] == [
        one.event for one in parsed]


def test_a_kept_copy_is_read_through_the_same_door(sources, tmp_path):
    """A deleted conversation that the user kept but cannot open."""
    import _lib_transcript_kept as kept

    path = write_claude_transcript(_projects(tmp_path), "s1", [
        _prompt(1), _prompt(2)])
    live = sources.adapter("claude")
    source, = live.discover().sources
    cursor, parsed = _read(sources, live, source)
    data = path.read_bytes()
    conn = kept.open_kept(mode="rw")
    kept.put_copy(conn, kept.KeptSource(
        "claude", str(path), cursor.incarnation, "raw", "save"), [
        kept.KeptRecord(one.offset, data[one.offset:one.offset + one.length])
        for one in parsed])
    path.unlink()

    @contextlib.contextmanager
    def unit():
        yield conn

    copy, = kept.kept_sources(conn, "claude")
    reader = sources.adapter("claude", kept_unit=unit)
    stored = sources.SourceRef("claude", str(path), container="kept",
                               kept_source=copy.source_id)
    again_cursor, again = _read(sources, reader, stored, records=1)
    assert [one.message for one in again] == [one.message for one in parsed]
    found = _fetch(sources, _addresses(sources, stored, again_cursor, again),
                   kept_unit=unit)
    assert [found[n].message.text for n in range(2)] == [
        "question 1", "question 2"]
    conn.close()


# --- reading on ---------------------------------------------------------------

def test_reading_continues_behind_the_cursor_of_an_untouched_beginning(
        sources, tmp_path):
    """A hook that reads a long transcript from its start for every message."""
    projects = _projects(tmp_path)
    path = write_claude_transcript(projects, "s1", [
        _prompt(1, "long " * 5000), _prompt(2)])
    adapter = sources.adapter("claude")
    source, = adapter.discover().sources
    cursor, _ = _read(sources, adapter, source)
    adapter.close()
    write_claude_transcript(projects, "s1", [_prompt(3)], append=True)
    source, = adapter.discover().sources
    batch = adapter.read_records(source, cursor, sources.BatchLimits())
    assert not batch.restarted
    assert [json.loads(r.data)["uuid"] for r in batch.records] == ["u-3"]
    adapter.close()
    # The same text in a new file is the same transcript.
    data = path.read_bytes()
    path.unlink()
    path.write_bytes(data)
    source, = adapter.discover().sources
    batch = adapter.read_records(source, batch.cursor, sources.BatchLimits())
    assert not batch.restarted and not batch.records and batch.end_reached
    # Another beginning is another one, with a new incarnation.
    path.write_bytes(data.replace(b"question 2", b"QUESTION 2"))
    again = sources.adapter("claude").read_records(
        source, batch.cursor, sources.BatchLimits())
    assert again.restarted and len(again.records) == 3
    assert again.cursor.incarnation != cursor.incarnation


def test_a_record_is_read_when_its_line_is_complete(sources, tmp_path):
    """Half a message in the index, and the rest of it never read."""
    projects = _projects(tmp_path)
    path = write_claude_transcript(projects, "s1", [
        _prompt(1), {"raw": '{"type":"user","uuid":"u-2",'}])
    adapter = sources.adapter("claude")
    source, = adapter.discover().sources
    cursor, parsed = _read(sources, adapter, source)
    assert len(parsed) == 1 and cursor.at_end
    with open(path, "a") as stream:
        stream.write('"sessionId":"s1","timestamp":"2026-06-01T10:00:02.000Z",'
                     '"message":{"role":"user","content":"rest"}}\n')
    adapter.close()
    batch = adapter.read_records(source, cursor, sources.BatchLimits())
    found, _ = adapter.parse(batch.records, adapter.resume(source, None))
    assert [one.message.text for one in found] == ["rest"]


# --- identity -----------------------------------------------------------------

def _twins(tmp_path):
    same = {"timestamp": "2026-06-01T10:00:05.000Z", "type": "event_msg",
            "payload": {"type": "agent_message", "message": "again"}}
    write_codex_rollout(tmp_path / "codex", [
        _said(1, turn_id="turn-1"), same, same, _said(6), same],
        native_id=NATIVE, started=START)


@pytest.mark.parametrize("records", [None, 1], ids=["one-batch", "one-by-one"])
def test_equal_codex_records_keep_their_numbers(sources, tmp_path, records):
    """A record that is taken for its twin, so that one of the two is lost
    when an old store is carried over."""
    _twins(tmp_path)
    adapter = sources.adapter("codex")
    source, = adapter.discover().sources
    _, parsed = _read(sources, adapter, source, records=records)
    names = [one.identity for one in parsed]
    assert len(set(names)) == len(names)
    assert [name[-1] for name in names if name[-3] == "agent_message"] == [
        0, 1, 2]
    # The columns of an old row give the same name.
    seen = sources.OccurrenceCounter()
    assert names == [sources.record_identity(
        "codex", seen=seen, source_root_key=one.event.source_root_key,
        path=source.path + ".zst", timestamp_utc=one.event.timestamp_utc,
        record_type=one.event.record_type, event_type=one.event.event_type,
        call_id=one.event.call_id) for one in parsed]


# --- presence -----------------------------------------------------------------

class _Gone:
    """One indexed source, whose file a test then takes away."""

    def __init__(self, sources, tmp_path, provider="claude"):
        self.sources = sources
        self.volumes = {"": "volume-1"}
        self.provider = provider
        if provider == "claude":
            self.path = write_claude_transcript(
                _projects(tmp_path), "s1", [_prompt(1), _prompt(2)],
                file_name="p1/deep/s1.jsonl")
            (_projects(tmp_path) / "p0").mkdir()
        else:
            self.path = write_codex_rollout(
                tmp_path / "codex", [_said(1, turn_id="turn-1")],
                native_id=NATIVE, started=START)
        adapter = self.adapter()
        self.source, = adapter.discover().sources
        cursor, _ = _read(sources, adapter, self.source)
        adapter.close()
        self.source = dataclasses.replace(self.source, cursor=cursor)

    def adapter(self):
        return self.sources.adapter(self.provider, volumes=self._volume)

    def _volume(self, folder):
        best = max((name for name in self.volumes if folder.startswith(name)),
                   key=len)
        return self.volumes[best]

    def probe(self, now=0.0, last=None):
        return self.adapter().probe(self.source, last, now=now)


def test_a_file_that_is_gone_twice_a_day_apart_is_deleted(sources, tmp_path):
    """A conversation that leaves the list after one look, or never leaves."""
    gone = _Gone(sources, tmp_path)
    assert gone.probe().state == "present"
    gone.path.unlink()
    first = gone.probe(now=1000)
    assert (first.state, first.due) == ("missing_pending", 1000 + DAY)
    early = gone.probe(now=999 + DAY, last=first.evidence)
    assert (early.state, early.due) == ("missing_pending", 1000 + DAY)
    stored = sources.Observation.load(early.evidence.dump())
    assert gone.probe(now=1000 + DAY, last=stored).state == "deleted"


def test_a_removed_project_folder_is_confirmed_from_what_is_left(
        sources, tmp_path):
    """Conversations of a project that Claude Code removed, "temporarily
    unavailable" for good."""
    gone = _Gone(sources, tmp_path)
    shutil.rmtree(gone.path.parent.parent)
    first = gone.probe()
    assert first.state == "missing_pending"
    assert gone.probe(now=DAY, last=first.evidence).state == "deleted"


def _root_away(gone, tmp):
    root = tmp / gone.provider
    root.rename(tmp / "away")


def _root_empty_mount_point(gone, tmp):
    gone.path.unlink()
    gone.volumes[""] = "volume-of-the-parent"


def _child_mount_away(gone, tmp):
    folder = gone.path.parent
    gone.path.unlink()
    gone.volumes[str(folder.resolve())] = "volume-of-the-parent"


def _volume_unknown(gone, tmp):
    gone.path.unlink()
    gone.volumes[""] = None


def _folder_is_another_link(gone, tmp):
    shutil.rmtree(gone.path.parent)
    (tmp / "empty").mkdir()
    gone.path.parent.symlink_to(tmp / "empty")


def _link_to_nowhere(gone, tmp):
    shutil.rmtree(gone.path.parent)
    gone.path.parent.symlink_to(tmp / "not-mounted")


def _unreadable_neighbour(gone, tmp):
    gone.path.unlink()
    (gone.path.parent.parent.parent / "p0").chmod(0)


def _unreadable_folder(gone, tmp):
    gone.path.parent.chmod(0)


def _changing_folder(gone, tmp):
    gone.path.unlink()
    gone.sources._between_looks = (
        lambda: (gone.path.parent / "new.txt").touch())


def _two_candidates(gone, tmp):
    for name in ("p2", "p3"):
        (_projects(tmp) / name).mkdir()
        shutil.copy(gone.path, _projects(tmp) / name)
    gone.path.unlink()


@pytest.mark.parametrize("problem", [
    _root_away, _root_empty_mount_point, _child_mount_away, _volume_unknown,
    _folder_is_another_link, _link_to_nowhere, _unreadable_neighbour,
    _unreadable_folder, _changing_folder, _two_candidates],
    ids=lambda problem: problem.__name__.strip("_"))
def test_doubt_never_confirms_a_deletion(sources, tmp_path, problem,
                                         monkeypatch):
    """History removed from view because a disk was not connected."""
    if os.geteuid() == 0 and "unreadable" in problem.__name__:
        pytest.skip("root reads every folder")
    gone = _Gone(sources, tmp_path)
    monkeypatch.setattr(sources, "_between_looks", None)
    earlier = sources.Observation(
        -10 * DAY, "volume-1",
        (os.path.realpath(_projects(tmp_path)),), str(gone.path.parent))
    problem(gone, tmp_path)
    try:
        found = gone.probe(last=earlier)
        assert found.state == "unavailable" and found.reason
        # The earlier look still counts once the doubt is gone.
        assert found.evidence == earlier
    finally:
        for folder, _, _ in os.walk(_projects(tmp_path)):
            os.chmod(folder, 0o700)
        for name in ("p0", "p1/deep"):
            if (_projects(tmp_path) / name).is_dir():
                (_projects(tmp_path) / name).chmod(0o700)


def test_a_look_at_another_root_starts_again(sources, tmp_path):
    """A deletion confirmed from two looks at two different folders."""
    gone = _Gone(sources, tmp_path)
    gone.path.unlink()
    earlier = sources.Observation(-10 * DAY, "volume-1", ("/other",), "/other")
    found = gone.probe(last=earlier)
    assert (found.state, found.due) == ("missing_pending", DAY)


def test_a_moved_file_is_found_again(sources, tmp_path):
    """A renamed project folder that costs the user the conversation."""
    gone = _Gone(sources, tmp_path)
    moved = _projects(tmp_path) / "renamed"
    gone.path.parent.rename(moved)
    found = gone.probe()
    assert (found.state, found.reason) == ("present", "moved")
    assert found.found.path == str(moved / "s1.jsonl")
    # A file of the same name with other content is not the missing one.
    (moved / "s1.jsonl").write_text('{"type":"user"}\n' * 40)
    assert gone.probe().state == "missing_pending"


def test_a_codex_rollout_is_the_same_in_every_container(sources, tmp_path):
    """A conversation reported missing because Codex compressed or archived
    its rollout."""
    from _codex_zstd_fixtures import zstd_bytes

    gone = _Gone(sources, tmp_path, "codex")
    data = gone.path.read_bytes()
    gone.path.unlink()
    twin = gone.path.with_name(gone.path.name + ".zst")
    twin.write_bytes(zstd_bytes(data))
    found = gone.probe()
    assert (found.state, found.reason) == ("present", "other_container")
    batch = gone.adapter().read_records(
        found.found, gone.source.cursor, sources.BatchLimits())
    assert not batch.restarted and not batch.records
    twin.unlink()
    archive = tmp_path / "codex" / "archived_sessions"
    archive.mkdir()
    (archive / gone.path.name).write_bytes(data)
    found = gone.probe()
    assert (found.found.path, found.found.location) == (
        str(gone.path), "archive")


def test_a_home_that_is_no_longer_configured_is_out_of_scope(
        sources, tmp_path, monkeypatch):
    """Rollouts of a home the user left out of CODEX_HOME reported as
    deleted, or a configured home on a disk that is away reported as left
    out."""
    gone = _Gone(sources, tmp_path, "codex")
    (tmp_path / "codex").rename(tmp_path / "away")
    assert (gone.probe().state, gone.probe().reason) == (
        "unavailable", "root_missing")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "other"))
    assert gone.probe().state == "out_of_scope"


def test_a_file_replaced_in_its_place_is_changed(sources, tmp_path):
    """Text of another conversation under the old entry in the list."""
    gone = _Gone(sources, tmp_path)
    os.truncate(gone.path, 10)
    assert gone.probe().state == "changed"
