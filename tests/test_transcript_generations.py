"""The life of a transcript index: filled, published, replaced and retired,
with a stop at any point."""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import itertools
import json
import os
import shutil
import signal
import sqlite3
import sys
import threading
import time
import traceback

import pytest

from _transcript_seed import (ingest_transcripts, write_claude_transcript,
                              write_codex_rollout)
from test_transcript_ingest import (NATIVE, START, _CLAUDE, _CODEX, _answer,
                                    _accounting, _facts, _prompt, _said,
                                    ingest, ns)  # noqa: F401

UUIDS = "SELECT uuid FROM conversation_messages ORDER BY uuid"


@pytest.fixture
def life(ns, monkeypatch):  # noqa: F811
    import _cctally_transcript_lifecycle as lifecycle
    monkeypatch.setattr(lifecycle, "_DRAIN_SECONDS", 0)
    return lifecycle


@pytest.fixture
def store(ns):  # noqa: F811
    import _lib_transcript_store
    return _lib_transcript_store


@pytest.fixture
def kept(ns):  # noqa: F811
    import _lib_transcript_kept
    return _lib_transcript_kept


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "claude" / "projects"


def _served(store, provider, sql):
    ref = store.serving_index(provider)
    with contextlib.closing(store.connect(ref.path, "ro")) as conn:
        return conn.execute(sql).fetchall()


def _content(store, provider):
    """Everything a reader gets, and what the search finds."""
    ref = store.serving_index(provider)
    with contextlib.closing(store.connect(ref.path, "ro")) as conn:
        facts = _facts(conn, _CLAUDE if provider == "claude" else _CODEX)
        facts["names"] = sorted(conn.execute(
            "SELECT origin, d.value, a.value FROM scrub LEFT JOIN word d "
            "ON d.id = dir_no LEFT JOIN word a ON a.id = account_no"), key=repr)
        facts["found"] = conn.execute(
            "SELECT COUNT(*) FROM fts JOIN record ON record.id = fts.rowid "
            "WHERE fts MATCH 'synthetic'").fetchone()
        return facts


def _generations(store, provider="claude"):
    return [(ref.generation, ref.active) for ref in store.generations(provider)]


def _write(tmp_path, provider):
    """Three files that share a conversation, and one of their own."""
    if provider == "codex":
        for number in range(1, 4):
            write_codex_rollout(
                tmp_path / "codex",
                [_said(n, text=f"synthetic {n}") for n in range(1, 4)],
                native_id=NATIVE[:-1] + str(number), started=START)
        return
    folder = tmp_path / "claude" / "projects"
    for name, session, first in (("a", "s1", 1), ("b", "s1", 5),
                                 ("c", "s2", 9)):
        write_claude_transcript(
            folder, session, [_prompt(first, text="synthetic words"),
                              _answer(first + 1), _prompt(first + 2)],
            file_name=f"-synthetic/{name}.jsonl")


def _limit(monkeypatch, life, **limits):
    import _lib_transcript_sources as sources
    monkeypatch.setattr(life, "BatchLimits",
                        lambda: sources.BatchLimits(**limits))


def _counting(monkeypatch, store):
    added = []
    add = store.add_records

    def counting(conn, file_id, rows, cursor):
        add(conn, file_id, rows, cursor)
        added.extend((cursor.path, row.offset) for row in rows)

    monkeypatch.setattr(store, "add_records", counting)
    return added


def _owner_authority():
    """A forked process starts without one."""
    import _cctally_core
    return _cctally_core.establish_authority("process")


def _killed(work, reached, point, nth=1):
    """Do the work in a process that is killed when it gets to the point."""
    child = os.fork()
    if not child:
        try:
            seen = []

            def reach(name):
                seen.append(name)
                if seen.count(point) == nth:
                    os.kill(os.getpid(), signal.SIGKILL)

            reached._reached = reach
            with _owner_authority():
                work()
        except BaseException:
            traceback.print_exc(file=sys.__stderr__)
        os._exit(1)
    assert os.waitpid(child, 0)[1] == signal.SIGKILL


# --- a stop at any point ------------------------------------------------------

@pytest.mark.parametrize("provider,first,point,nth", [
    ("claude", True, "created", 1),
    ("claude", True, "batch", 2),
    ("claude", False, "kept", 3),
    ("codex", False, "batch", 2),
    ("claude", False, "merge", 1),
    ("claude", False, "turn-index", 1),
    ("claude", False, "ready", 1),
    ("claude", False, "finished", 1),
    ("claude", True, "finished", 1),
    ("claude", False, "pointer", 1),
    ("claude", False, "deleting", 2),
])
def test_an_interrupted_fill_goes_on(ns, ingest, life, store, monkeypatch,
                                     tmp_path, provider, first, point, nth):  # noqa: F811
    """After a power cut: a search without results, a conversation that is
    gone or there twice, a rebuild that starts from nothing again, or disk
    space that never comes back."""
    _limit(monkeypatch, life, records=2)
    monkeypatch.setattr(store, "FILL_SEGMENTS_DONE", 2)
    _write(tmp_path, provider)
    _accounting(ns, provider)
    assert life.run_fill(provider, reason="first").outcome == "published"
    undisturbed = _content(store, provider)
    total, = _served(store, provider, "SELECT COUNT(*) FROM record")[0]
    assert undisturbed["found"][0]
    if first:
        for ref in store.generations(provider):
            ref.path.unlink()
        (store._folder() / store.POINTER_NAME).unlink()

    _killed(lambda: life.run_fill(provider, reason="rebuild"), ingest, point,
            nth)
    newest = store.generations(provider)[-1]
    with contextlib.closing(store.open_index(newest, mode="rw")) as conn:
        committed, = conn.execute("SELECT COUNT(*) FROM record").fetchone()
    if not first:
        # Nobody notices it while it is filled.
        assert _content(store, provider) == undisturbed

    added = _counting(monkeypatch, store)
    life.finish_interrupted(provider)
    life.finish_interrupted(provider)
    if life.pending_work(provider).new_generation_reason:
        result = life.run_fill(provider, reason="rebuild")
        assert result.outcome == "published"
    assert _content(store, provider) == undisturbed
    assert _generations(store, provider) == [(newest.generation, True)]
    assert len(added) == total - committed
    assert life.pending_work(provider).new_generation_reason is None


def test_only_the_leftovers_of_this_store_are_removed(life, store, monkeypatch):
    """Another file of the data folder that is deleted, a file that somebody
    is writing, or leftovers that fill the disk."""
    folder = store.index_path("claude", 1).parent
    folder.mkdir(parents=True, exist_ok=True)
    leftovers = [
        ".transcripts-claude-3.db.0a1b2c3d.tmp",
        ".transcripts-codex-12.db.0a1b2c3d.tmp-journal",
        ".transcripts-active.json.0a1b2c3d.tmp",
        ".transcripts-kept.db.0a1b2c3d.tmp"]
    others = ["conversations.db", ".transcripts-claude-3.db.mine.tmp",
              ".config.json.0a1b2c3d.tmp", "transcripts-kept-damaged-1.db"]
    for name in leftovers + others:
        (folder / name).write_bytes(b"x")
    monkeypatch.setattr(life, "_LOCK_PATIENCE", 0)
    with open(life._cctally_core.CONVERSATIONS_LOCK_MAINTENANCE_PATH,
              "a") as writer:
        fcntl.flock(writer, fcntl.LOCK_SH)
        life._remove_temporaries()
        assert all((folder / name).exists() for name in leftovers)
    life._remove_temporaries()
    assert {name for name in leftovers + others
            if (folder / name).exists()} == set(others)


def test_two_processes_fill_one_index(ingest, life, store, monkeypatch,  # noqa: F811
                                      tmp_path):
    """Every message read twice, or two rebuilds after each other, when the
    hook and the dashboard start one together."""
    _write(tmp_path, "claude")
    added = _counting(monkeypatch, store)
    out, into = os.pipe()

    def fill():
        return life.run_fill("claude", reason="first", accounting_mark="m1")

    child = os.fork()
    if not child:
        def begun(point):
            if point == "created":
                os.write(into, b"\n")
                time.sleep(0.3)

        try:
            ingest._reached = begun
            with _owner_authority():
                os.write(into, json.dumps(
                    [fill().outcome, len(added)]).encode())
        except BaseException:
            traceback.print_exc(file=sys.__stderr__)
        os._exit(0)
    os.close(into)
    with open(out) as pipe:
        assert pipe.readline() == "\n"
        result = fill()
        assert json.load(pipe) == ["published", 9]
    os.waitpid(child, 0)
    assert (result.outcome, len(added)) == ("published", 0)
    assert _generations(store) == [(1, True)]


# --- beside readers and writers -----------------------------------------------

@pytest.mark.parametrize("moment", ["batch", "merge"])
def test_a_reader_delays_a_batch_and_never_fails_it(ingest, life, store,  # noqa: F811
                                                    monkeypatch, tmp_path,
                                                    moment):
    """A first fill that dies, or loses count of what it read, because
    somebody reads the conversations that are there already."""
    _limit(monkeypatch, life, records=2)
    monkeypatch.setattr(store, "FILL_SEGMENTS", 2)
    monkeypatch.setattr(store, "_OWNER_BUSY_TIMEOUT_MS", 20)
    _write(tmp_path, "claude")
    readers = []
    merge = store.merge_step

    def read(point):
        if point == moment and not readers:
            conn = sqlite3.connect(
                f"{store.serving_index('claude').path.as_uri()}?mode=ro",
                uri=True, isolation_level=None, check_same_thread=False)
            conn.execute("BEGIN")
            readers.append(conn.execute(UUIDS).fetchall())
            threading.Timer(0.3, conn.close).start()

    def merging(*args):
        read("merge")
        return merge(*args)

    monkeypatch.setattr(store, "merge_step", merging)
    monkeypatch.setattr(ingest, "_reached", read)
    result = life.run_fill("claude", reason="first")
    assert readers[0] and result.outcome == "published"
    assert (result.records, result.files_failed, result.share_done) == (
        9, 0, 1.0)
    assert len(_served(store, "claude", UUIDS)) == 9


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_the_list_fills_while_the_transcripts_are_read(
        ingest, life, monkeypatch, tmp_path, projects, provider):  # noqa: F811
    """After an update the list stays empty until the last transcript is read,
    minutes later, although it says how far the reading is."""
    import _lib_codex_conversation_query as codex
    import _lib_conversation_query as claude
    import _lib_transcript_reader as reading
    _limit(monkeypatch, life, records=1)
    monkeypatch.setattr(life, "_LIST_SECONDS", 0, raising=False)
    monkeypatch.setattr(life, "_LIST_SHARE", 1e9, raising=False)
    for number in range(1, 5):
        path = (write_claude_transcript(projects, f"s{number}",
                                        [_prompt(number)])
                if provider == "claude" else write_codex_rollout(
                    tmp_path / "codex", [_said(number)],
                    native_id=NATIVE[:-1] + str(number), started=START))
        os.utime(path, (1_780_000_000 + number,) * 2)
    shown = []

    def look(point):
        if point != "batch":
            return
        with reading.open_reader(provider) as reader:
            rows = (claude.list_conversations(reader)["conversations"]
                    if provider == "claude" else
                    codex.list_codex_conversations(
                        reader, effective_speed="standard")["rows"])
            shown.append([row["started_utc"][17:19] for row in rows])

    monkeypatch.setattr(ingest, "_reached", look)
    assert life.run_fill(provider, reason="first").outcome == "published"
    look("batch")
    assert [rows for rows, _ in itertools.groupby(shown)] == [
        [], ["04"], ["04", "03"], ["04", "03", "02"],
        ["04", "03", "02", "01"]]


@pytest.mark.parametrize("much", [False, True])
def test_a_line_that_arrives_during_the_publication(ingest, life, store,  # noqa: F811
                                                    monkeypatch, tmp_path,
                                                    projects, much):
    """The last answer missing from the new index, or half a line in it."""
    _write(tmp_path, "claude")
    path = projects / "-synthetic" / "a.jsonl"
    half = json.dumps({
        "type": "user", "sessionId": "s1", "uuid": "late",
        "timestamp": START, "message": {"role": "user", "content": "x"}})
    if much:
        monkeypatch.setattr(life, "LAST_READ_BYTES", 10)
    refused = []

    def grow(point):
        if point == "turn-index" and not refused:
            write_claude_transcript(
                projects, "s1", [_prompt(30), {"raw": half[:40]}],
                file_name="-synthetic/a.jsonl", append=True)
            refused.append(
                life.publish(store.generations("claude")[-1]) if much
                else None)

    monkeypatch.setattr(ingest, "_reached", grow)
    assert life.run_fill("claude", reason="first").outcome == "published"
    assert refused == [False if much else None]
    assert ("u-30",) in _served(store, "claude", UUIDS)
    with open(path, "a") as handle:
        handle.write(half[40:] + "\n")
    assert life.owner_pass("claude").sync.rows_changed == 1
    assert ("late",) in _served(store, "claude", UUIDS)
    assert len(_served(store, "claude", UUIDS)) == 11


def test_batches_shrink_until_the_lock_is_free_in_time(ingest, life,  # noqa: F811
                                                       monkeypatch, projects):
    """Everything that writes stands still while a slow disk takes a batch."""
    import _lib_transcript_store as store
    write_claude_transcript(projects, "s", [
        _answer(n % 60, uuid=f"a{n}", text="word " * 40) for n in range(160)])
    _limit(monkeypatch, life, input_bytes=16_000, seconds=0.02)
    clock = [0.0]
    add = store.add_records

    def slow(conn, file_id, rows, cursor):
        clock[0] += len(rows) / 1000
        add(conn, file_id, rows, cursor)

    monkeypatch.setattr(store, "add_records", slow)
    monkeypatch.setattr(ingest.time, "monotonic", lambda: clock[0])
    sizes, done = [], [0]

    def note(_name, result):
        sizes.append(result.records - done[0])
        done[0] = result.records

    result = life.run_fill("claude", reason="first", progress=note)
    assert result.outcome == "published" and sum(sizes) == 160
    assert sizes[0] > 20 and max(sizes[2:]) <= 20
    assert set(result.longest_hold) == {"maintenance", "claude"}


def _segments(store, provider="claude"):
    with contextlib.closing(store.open_index(
            store.generations(provider)[-1], mode="ro")) as conn:
        return store.segment_count(conn)


def _found(store, word):
    return _served(store, "claude", "SELECT COUNT(*) FROM fts WHERE fts "
                                    f"MATCH '{word}'")[0][0]


@pytest.mark.parametrize("batches", [11, 45])
def test_a_fill_leaves_few_search_segments(life, store, monkeypatch, projects,
                                           batches):
    """Megabytes of writes for one new line, again and again: in service
    SQLite works on all the segments that the fill left."""
    _limit(monkeypatch, life, records=1)
    write_claude_transcript(projects, "s", [
        _prompt(n, text=f"word{n}") for n in range(1, batches + 1)])
    assert life.run_fill("claude", reason="first").outcome == "published"
    assert 0 < _segments(store) < store.FILL_SEGMENTS_DONE
    assert _found(store, "word1") == _found(store, f"word{batches}") == 1


def test_the_last_merge_of_a_fill_goes_on_after_a_stop(
        ingest, life, store, monkeypatch, projects):  # noqa: F811
    """An index that is published half merged because the visit was over, a
    fill that never ends, or a dashboard that waits for the lock until all of
    it is merged."""
    _limit(monkeypatch, life, records=1)
    monkeypatch.setattr(store, "FILL_MERGE_PAGES", 1)
    write_claude_transcript(projects, "s", [
        _prompt(n, text=" ".join(f"word{n}x{word}" for word in range(900)))
        for n in range(1, 21)])
    reached = []

    def reach(point):
        reached.append(point)
        if point == "merge":
            other = ingest.ProviderLock("claude")
            assert other.acquire()
            other.release()

    monkeypatch.setattr(ingest, "_reached", reach)
    result = life.run_fill("claude", reason="first",
                           stop=lambda: "merge" in reached)
    assert (result.outcome, result.progressed) == ("partial", True)
    assert reached.count("merge") == 1 and "turn-index" not in reached
    assert "ready" not in reached
    assert _segments(store) >= store.FILL_SEGMENTS_DONE
    reached.clear()
    result = life.run_fill("claude", reason="first")
    assert (result.outcome, result.records) == ("published", 0)
    assert reached.count("merge") > 1
    assert _segments(store) < store.FILL_SEGMENTS_DONE
    assert _found(store, "word1x0") == _found(store, "word20x899") == 1


@pytest.mark.parametrize("starts", [2, 1000])
def test_a_paced_fill_pays_for_its_merges(life, store, kept, monkeypatch,
                                          tmp_path, starts):
    """Background work that writes hundreds of megabytes at once, because a
    merge during the reading, or the last one, does not count."""
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    now = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setattr(life._retention, "now_utc", lambda: now)
    monkeypatch.setattr(life, "_PACED_LIMITS", life.BatchLimits(records=1))
    monkeypatch.setattr(store, "FILL_SEGMENTS", starts)
    monkeypatch.setattr(store, "FILL_SEGMENTS_LEFT", 2)
    monkeypatch.setattr(store, "FILL_SEGMENTS_DONE", 2)
    life.run_fill("claude", reason="compaction", paced=True)
    with contextlib.closing(kept.open_kept(mode="ro")) as conn:
        balance, = conn.execute("SELECT balance_bytes FROM allowance"
                                ).fetchone()
    credit = kept._budget.MAINTENANCE_CREDIT_BYTES
    assert balance < credit - 4096 * store.FILL_MERGE_PAGES


def test_a_fill_in_short_visits_merges_its_search_index(
        life, store, monkeypatch, projects):
    """A compaction that opens the index anew for every few batches: thousands
    of search segments, until SQLite merges all of them in one commit and keeps
    every writer out for minutes."""
    _limit(monkeypatch, life, records=1)
    monkeypatch.setattr(store, "FILL_SEGMENTS", 5)
    monkeypatch.setattr(store, "FILL_SEGMENTS_LEFT", 3)
    monkeypatch.setattr(life, "LAST_READ_FILES", 0)
    write_claude_transcript(projects, "s", [_prompt(n) for n in range(1, 15)])
    segments = []
    while True:
        seen = []
        result = life.run_fill("claude", reason="first",
                               stop=lambda: any(seen),
                               progress=lambda _, now: seen.append(
                                   now.records))
        if result.outcome == "published":
            break
        segments.append(_segments(store))
    assert len(segments) > 10 and max(segments) < 8


@pytest.mark.parametrize("ends", ["spent", "stopped"])
def test_a_paced_fill_pays_for_what_it_wrote(life, kept, monkeypatch, tmp_path,
                                             ends):
    """Background work that writes more than its allowance, because the last
    batch before the allowance or the visit ended is never paid."""
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    now = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setattr(life._retention, "now_utc", lambda: now)
    monkeypatch.setattr(life, "LAST_READ_FILES", 0)
    monkeypatch.setattr(life, "_PACED_LIMITS", life.BatchLimits(records=1))
    left = []

    def balance():
        with contextlib.closing(kept.open_kept(mode="ro")) as conn:
            return conn.execute(
                "SELECT balance_bytes FROM allowance").fetchone()[0]

    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        kept.take_allowance(conn, now, 1)

        def spend(*_):
            while ends == "spent" and kept.take_allowance(conn, now, 1 << 20):
                pass
            left.append(balance())

        result = life.run_fill("claude", reason="compaction", paced=True,
                               progress=spend, stop=lambda: (
                                   ends == "stopped" and bool(left)))
    assert result.outcome == "partial"
    assert balance() <= left[0] - 65536


def test_a_replaced_generation_waits_for_its_reader(life, store, tmp_path):
    """An open conversation that breaks off when a rebuild is done."""
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    old = store.serving_index("claude")
    with contextlib.closing(store.connect(old.path, "ro")) as reader:
        assert len(reader.execute(UUIDS).fetchall()) == 9
        assert life.run_fill("claude", reason="rebuild").outcome == "published"
        assert _generations(store) == [(1, False), (2, True)]
        assert life.retire("claude") == 0
        assert len(reader.execute(UUIDS).fetchall()) == 9
    assert life.retire("claude") == 1
    assert _generations(store) == [(2, True)]
    assert not list(old.path.parent.glob("transcripts-claude-1.db*"))


# --- what cannot be read or written -------------------------------------------

def test_a_rebuild_keeps_what_it_cannot_read_in_the_list(life, store,
                                                         monkeypatch, tmp_path,
                                                         projects):
    """Conversations that vanish with a rebuild because a file is broken or
    its folder is away just then."""
    write_claude_transcript(projects, "good", [_prompt(1)])
    write_claude_transcript(projects, "bad", [
        _prompt(2), _answer(3), {"ai_title": "A name"}])
    away = write_claude_transcript(projects, "away", [_prompt(4, cwd="/away")])
    assert life.run_fill("claude", reason="first").outcome == "published"
    listed = ("SELECT session_id, msg_count, title, project_label, "
              "last_activity_utc FROM conversation_sessions ORDER BY 1")
    before = _served(store, "claude", listed)
    titles = _served(store, "claude",
                     "SELECT session_id, ai_title FROM conversation_ai_titles")
    assert len(before) == 3 and titles == [("bad", "A name")]

    hidden = away.parent.rename(tmp_path / "elsewhere")
    add = store.add_records

    def refusing(conn, file_id, rows, cursor):
        if cursor.path.endswith("bad.jsonl"):
            raise sqlite3.IntegrityError("synthetic")
        add(conn, file_id, rows, cursor)

    monkeypatch.setattr(store, "add_records", refusing)
    result = life.run_fill("claude", reason="rebuild")
    assert (result.outcome, result.files_failed) == ("published", 1)
    assert _served(store, "claude", listed) == before
    assert _served(store, "claude", "SELECT session_id, ai_title "
                   "FROM conversation_ai_titles") == titles
    assert _served(store, "claude", UUIDS) == [("u-1",)]
    # And in the next one, which has no index left that ever read them.
    assert life.run_fill("claude", reason="rebuild").outcome == "published"
    assert _served(store, "claude", listed) == before

    monkeypatch.setattr(store, "add_records", add)
    monkeypatch.setattr(life._index, "_CODE", ["another build"])
    hidden.rename(away.parent)
    life.owner_pass("claude")
    assert _served(store, "claude", listed) == before
    assert len(_served(store, "claude", UUIDS)) == 4
    assert _served(store, "claude", "SELECT * FROM carried") == []


@pytest.mark.parametrize("change", ["older epoch", "damaged"])
def test_a_new_index_hides_the_names_of_the_one_before(
        life, store, tmp_path, change):
    """An anonymized export that shows the account or the folder of a
    conversation, because its file was deleted before the store was built
    anew for a new version or after a disk error."""
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    path = store.serving_index("claude").path
    with contextlib.closing(store.connect(path, "rw")) as conn:
        with store.transaction(conn):
            life._index.add_scrub(conn, {
                ("synthetic", "/gone/folder", None, "gone-account", None)})
        broken, = conn.execute("SELECT rootpage FROM sqlite_schema "
                               "WHERE name = 'file'").fetchone()
        size, = conn.execute("PRAGMA page_size").fetchone()
        if change == "older epoch":
            conn.execute(f"PRAGMA user_version = {store.INDEX_EPOCH - 1}")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if change == "damaged":
        with open(path, "r+b") as file:
            file.seek((broken - 1) * size)
            file.write(b"\xff" * size)
    assert life.run_fill("claude", reason="rebuild").outcome == "published"
    assert ("/gone/folder", "gone-account") in _served(
        store, "claude", "SELECT d.value, a.value FROM scrub "
        "JOIN word d ON d.id = dir_no JOIN word a ON a.id = account_no")


@pytest.mark.parametrize("cause", ["decoder-unavailable", "decode-error"])
def test_a_compressed_rollout_that_nobody_can_read_hides_no_other(
        ns, life, store, monkeypatch, tmp_path, cause):  # noqa: F811
    """No Codex conversation is ever shown, because accounting never decides
    about one compressed rollout: this Python has no decoder, or the file is
    damaged. Or because a large one always looks like too much to be read
    while the index is published."""
    import _lib_codex_rollout_container as rc
    monkeypatch.setattr(life, "LAST_READ_BYTES", 10)
    home = tmp_path / "codex"
    write_codex_rollout(home, [_said(1)], native_id=NATIVE, started=START)
    path = write_codex_rollout(home, [_said(2), _said(3)], started=START,
                               native_id=NATIVE[:-1] + "2", compressed=True)
    whole = path.read_bytes()
    said = "SELECT COUNT(*) FROM codex_conversation_messages"
    with monkeypatch.context() as patch:
        if cause == "decode-error":
            path.write_bytes(whole[:len(whole) // 2])
        else:
            patch.setattr(rc, "resolve_zstd_backend", lambda: rc.UNAVAILABLE)
        _accounting(ns, "codex")
        result = life.run_fill("codex", reason="first")
        assert (result.outcome, result.files_failed) == ("published", 1)
        assert _served(store, "codex", said) == [(1,)]
        assert _served(store, "codex", "SELECT last_error FROM file "
                       "WHERE last_error IS NOT NULL") == [
            (f"unavailable: {cause}",)]
    path.write_bytes(whole)
    ingest_transcripts(ns, "codex")
    assert _served(store, "codex", said) == [(3,)]


def test_a_full_disk_ends_the_fill_and_costs_nothing(life, store, monkeypatch,
                                                     tmp_path):
    """The last free space eaten by a rebuild, or one that writes the same
    again and again on a full disk."""
    _write(tmp_path, "claude")
    added = _counting(monkeypatch, store)
    _limit(monkeypatch, life, records=2)
    usage = life.shutil.disk_usage
    rooms = iter([10 ** 12] * 6)
    monkeypatch.setattr(life.shutil, "disk_usage", lambda path: usage(
        path)._replace(free=next(rooms, 1000)))
    result = life.run_fill("claude", reason="first")
    assert result.outcome == "disk_full" and 0 < result.share_done < 1
    here = len(added)
    assert 0 < here < 9
    assert life.run_fill("claude", reason="first").outcome == "disk_full"
    assert len(added) == here
    monkeypatch.setattr(life.shutil, "disk_usage", usage)
    assert life.run_fill("claude", reason="first").outcome == "published"
    assert len(added) == 9


def test_a_new_kept_store_never_gives_old_records_todays_account(
        ns, life, kept, store, monkeypatch, tmp_path, projects):  # noqa: F811
    """After a disk error: messages of one login filed under another one, in a
    file that was not in the index at that moment too; or the repaired store
    set aside once more by the other provider's owner."""
    import _cctally_core as core

    def sign_in(number):
        (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": f"10000000-0000-4000-8000-00000000000{number}",
            "emailAddress": f"{number}@example.test"}}))
        core._ACTIVE_CLAUDE_ACCOUNT_CACHE.clear()

    sign_in(1)
    write_claude_transcript(projects, "s", [_prompt(1)])
    life.owner_pass("claude")
    write_claude_transcript(projects, "unread", [_prompt(2)])
    sign_in(2)
    kept.kept_path().write_bytes(b"not a database" * 400)
    maintenance = life._maintenance
    first = [1]

    @contextlib.contextmanager
    def behind_another_owner():
        while first:
            first.pop()
            life._repair_kept()
        with maintenance() as held:
            yield held

    monkeypatch.setattr(life, "_maintenance", behind_another_owner)
    result = life.owner_pass("claude")
    assert result.state is None and len(kept.damaged_stores()) == 1
    write_claude_transcript(projects, "s", [_prompt(3)], append=True)
    life.owner_pass("claude")
    accounts = dict(_served(store, "claude", "SELECT uuid, account_key "
                            "FROM conversation_messages"))
    assert accounts["u-2"] is None
    assert None not in (accounts["u-1"], accounts["u-3"])
    assert accounts["u-1"] != accounts["u-3"]


def test_a_damaged_index_is_replaced(life, store, tmp_path):
    """Conversations that stay gone after a disk error."""
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    before = _content(store, "claude")
    path = store.serving_index("claude").path
    path.write_bytes(b"not a database" * 4000)
    assert life.pending_work("claude").new_generation_reason == "damaged"
    assert life.owner_pass("claude").fill.outcome == "published"
    assert _content(store, "claude") == before
    assert _generations(store) == [(2, True)]


def _broken(*_args, **_kwargs):
    error = sqlite3.DatabaseError("database disk image is malformed")
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    raise error


def _visits(life, most=20):
    """What an owner does that is called again at once while it wants that."""
    results = []
    while len(results) < most:
        results.append(life.owner_pass("claude"))
        if not results[-1].more:
            return results
    raise AssertionError("the owner never came to rest")


@pytest.mark.parametrize("published", [False, True])
def test_a_failing_disk_does_not_rebuild_without_end(
        life, store, monkeypatch, tmp_path, projects, published):
    """A disk that breaks every new index: gigabytes written over and over,
    after each restart again, until the disk is dead."""
    _write(tmp_path, "claude")
    if published:
        life.run_fill("claude", reason="first")
        write_claude_transcript(projects, "s3", [_prompt(20)])
    now = dt.datetime.now(dt.timezone.utc)
    started = []
    create = store.create_index
    with monkeypatch.context() as failing:
        failing.setattr(store, "create_index", lambda *args, **kw: (
            started.append(1), create(*args, **kw))[1])
        failing.setattr(store, "add_records", _broken)
        assert _visits(life)[-1].state == "damaged"
        # The first fill of a new installation is no repair yet.
        assert len(started) == (2 if published else 3)
        for _ in range(3):
            result, = _visits(life)
            assert result.state == "damaged"
        assert len(started) == (2 if published else 3)
        # Somebody who asks for a rebuild gets one.
        life.run_fill("claude", reason="rebuild")
        assert len(started) == (3 if published else 4)
    monkeypatch.setattr(life._retention, "now_utc", lambda: (
        now + dt.timedelta(hours=25)))
    assert _visits(life)[-1].state is None
    assert len(_served(store, "claude", UUIDS)) == (10 if published else 9)


def test_a_kept_store_that_breaks_again_is_not_replaced_without_end(
        life, kept, tmp_path):
    """A disk that fills with copies of a damaged store, each with the only
    copies of old conversations in it."""
    _write(tmp_path, "claude")
    life.owner_pass("claude")
    for wanted in (1, 2, 2):
        kept.kept_path().write_bytes(b"not a database" * 400)
        results = _visits(life)
        assert len(kept.damaged_stores()) == wanted
    assert results[-1].state == "damaged"


def test_a_broken_search_index_is_replaced_without_checking_the_file(
        life, store, monkeypatch, tmp_path, projects):
    """A viewer that never shows a new message again, because an older SQLite
    finds nothing wrong with the file; or one that reads gigabytes for that
    answer in every pass."""
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    path = store.serving_index("claude").path
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("UPDATE fts_data SET block = X'0000000001' "
                     "WHERE id = 10")
    checked = []
    monkeypatch.setattr(life, "_is_sound", lambda one: (
        checked.append(one), True)[1])
    write_claude_transcript(projects, "s3", [_prompt(20)])
    assert _visits(life)[-1].state is None
    assert path not in checked and len(checked) < 2
    assert ("u-20",) in _served(store, "claude", UUIDS)
    assert _generations(store) == [(2, True)]


def test_a_damaged_accounting_store_costs_no_index(
        life, ingest, store, monkeypatch, tmp_path, projects):  # noqa: F811
    """Every transcript indexed anew, twice, because the store of the costs is
    broken, which that does not repair."""
    import _cctally_cache
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    write_claude_transcript(projects, "s3", [_answer(20)])
    whole = ingest._cctally_core.CACHE_DB_PATH
    with contextlib.closing(sqlite3.connect(whole)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        pages = conn.execute("SELECT rootpage FROM sqlite_schema "
                             "WHERE tbl_name = 'cache_meta'").fetchall()
        size, = conn.execute("PRAGMA page_size").fetchone()
    data = bytearray(whole.read_bytes())
    for page, in pages:
        data[(page - 1) * size:page * size] = b"\xff" * size
    damaged = tmp_path / "damaged.db"
    damaged.write_bytes(data)
    # Its own owner has not noticed yet.
    monkeypatch.setattr(_cctally_cache, "open_cache_db", lambda: conn)
    monkeypatch.setattr(ingest._cctally_core, "CACHE_DB_PATH", damaged)
    result, = _visits(life)
    assert (result.state, result.fill) == ("accounting_damaged", None)
    assert _generations(store) == [(1, True)]


@pytest.mark.parametrize("first", [False, True])
def test_an_owner_that_got_nowhere_waits_for_its_next_turn(
        life, store, monkeypatch, tmp_path, first):
    """A dashboard that keeps a processor busy for as long as another process
    has the locks."""
    import _cctally_core as core
    _write(tmp_path, "claude")
    if not first:
        life.run_fill("claude", reason="first")
        write_claude_transcript(tmp_path / "claude" / "projects", "s3",
                                [_prompt(20)])
    life._open_kept("claude").close()
    with monkeypatch.context() as impatient:
        impatient.setattr(life, "_LOCK_PATIENCE", 0)
        impatient.setattr(life, "_INNER_PATIENCE", 0)
        with open(core.CONVERSATIONS_LOCK_PATH, "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            assert len(_visits(life)) == 1
        with open(core.CONVERSATIONS_LOCK_MAINTENANCE_PATH, "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            assert len(_visits(life)) == 1
    _visits(life)
    assert len(_served(store, "claude", UUIDS)) == (9 if first else 10)


# --- when a new generation is due ---------------------------------------------

def test_a_look_that_finds_nothing_writes_nothing(life, store, tmp_path):
    """A dashboard on an idle machine writes hundreds of megabytes a day: each
    look makes the log files of the index anew and deletes them again."""
    from _lib_wal_checkpoint import release
    _write(tmp_path, "claude")
    assert life.run_fill("claude", reason="first").outcome == "published"
    path = store.serving_index("claude").path
    release(path)                       # As in a process that just started.
    with _owner_authority():
        life.owner_pass("claude")
        beside = path.with_name(path.name + "-shm").stat()
        life.owner_pass("claude")
    again = path.with_name(path.name + "-shm").stat()
    assert (again.st_ino, again.st_mtime_ns) == (
        beside.st_ino, beside.st_mtime_ns)


@pytest.mark.parametrize("change", [
    "tokenizer", "older epoch", "newer epoch", "roots"])
def test_an_index_that_no_longer_fits_is_rebuilt_once(
        ns, life, store, monkeypatch, tmp_path, change):  # noqa: F811
    """A search that misses words after an update of SQLite, conversations of
    a Codex folder under a wrong name, two versions that rebuild for each other
    without an end, or an old version that deletes what a newer one wrote."""
    provider = "codex" if change == "roots" else "claude"
    _write(tmp_path, provider)
    _accounting(ns, provider)
    life.run_fill(provider, reason="first")
    assert life.owner_pass(provider).fill is None
    if change == "tokenizer":
        monkeypatch.setattr(store, "_BEHAVIOUR", ["another"])
    elif change == "roots":
        (tmp_path / "more" / "sessions").mkdir(parents=True)
        monkeypatch.setenv(
            "CODEX_HOME", f"{tmp_path / 'codex'},{tmp_path / 'more'}")
    else:
        path = store.serving_index(provider).path
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA user_version = %d" % (
                store.INDEX_EPOCH + (1 if change == "newer epoch" else -1)))
    result = life.owner_pass(provider)
    if change == "newer epoch":
        assert (result.state, result.fill) == ("newer", None)
        assert _generations(store, provider) == [(1, True)]
        return
    assert result.fill.outcome == "published"
    assert _generations(store, provider) == [(2, True)]
    assert life.owner_pass(provider).fill is None
    if change == "tokenizer":
        # The process with the other SQLite waits for a day.
        monkeypatch.setattr(store, "_BEHAVIOUR", ["a third"])
        assert life.owner_pass(provider).fill is None


def test_a_moved_codex_home_is_read_once(
        ns, life, store, monkeypatch, tmp_path):  # noqa: F811
    """A disk that gets every rollout of a moved Codex folder twice, for the
    index that is about to go and for the one that replaces it; and after a
    second move on the same day, a day without the conversations."""
    _write(tmp_path, "codex")
    _accounting(ns, "codex")
    life.run_fill("codex", reason="first")
    records = "SELECT COUNT(*) FROM record"
    (everything,), = _served(store, "codex", records)
    home = tmp_path / "codex"
    for name in ("moved", "again"):
        # To another disk: other inodes, and the old place is gone.
        shutil.copytree(home, tmp_path / name)
        shutil.rmtree(home)
        home = tmp_path / name
        monkeypatch.setenv("CODEX_HOME", str(home))
        _accounting(ns, "codex")
        result = life.owner_pass("codex")
        if name == "moved":
            assert result.fill.outcome == "published"
            assert result.sync.rows_changed == 0
            assert _served(store, "codex", records) == [(everything,)]
        else:
            assert result.fill is None
            assert result.sync.rows_changed == everything
        assert _generations(store, "codex") == [(2, True)]


def test_a_compaction_goes_on_at_the_pace_of_background_work(
        life, kept, store, monkeypatch, tmp_path, projects):
    """An index that only grows, or a compaction that fills the disk's queue
    or starts over and over."""
    _write(tmp_path, "claude")
    life.run_fill("claude", reason="first")
    (projects / "-synthetic" / "b.jsonl").write_bytes(b"")
    life.owner_pass("claude")
    before = _content(store, "claude")
    assert _generations(store) == [(1, True)]
    monkeypatch.setattr(life, "DEAD_BYTES", 1)
    monkeypatch.setattr(life, "DEAD_SHARE", 0.2)
    now = dt.datetime.now(dt.timezone.utc)
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        kept.take_allowance(conn, now, 6 * 1024 * 1024)
        while kept.take_allowance(conn, now, 1024 * 1024):
            pass
    monkeypatch.setattr(life._retention, "now_utc", lambda: now)
    result = life.owner_pass("claude")
    assert (result.fill.outcome, result.more) == ("partial", False)
    assert _content(store, "claude") == before
    for minute in range(1, 6):
        monkeypatch.setattr(life._retention, "now_utc", lambda: (
            now + dt.timedelta(minutes=minute)))
        fill = life.owner_pass("claude").fill
        if fill.outcome == "published":
            break
    assert _generations(store) == [(2, True)]
    assert _content(store, "claude") == before
    assert life.owner_pass("claude").fill is None


# --- files that move and go ---------------------------------------------------

def test_a_conversation_outlives_its_file(life, store, monkeypatch, tmp_path,
                                          projects):
    """A list that forgets a conversation the moment its file is deleted, or
    keeps showing text that is no longer anywhere; and a moved file that is
    counted twice."""
    gone = write_claude_transcript(projects, "gone", [_prompt(1), _answer(2)])
    moved = write_claude_transcript(projects, "moved", [_prompt(3)])
    life.owner_pass("claude")
    listed = ("SELECT session_id, msg_count, title FROM conversation_sessions "
              "ORDER BY 1")
    before = _served(store, "claude", listed)
    gone.unlink()
    (projects / "-other").mkdir()
    moved.rename(projects / "-other" / moved.name)
    now = dt.datetime.now(dt.timezone.utc)
    for hours, state, left in ((0, "missing_pending", 3), (23, None, 3),
                               (25, "deleted", 1)):
        monkeypatch.setattr(life._retention, "now_utc", lambda: (
            now + dt.timedelta(hours=hours)))
        result = life.owner_pass("claude")
        assert bool(result.files_changed_state) == (state is not None)
        assert _served(store, "claude", listed) == before
        assert len(_served(store, "claude", UUIDS)) == left
        if state:
            assert _served(store, "claude", "SELECT source_state FROM file "
                           "WHERE path LIKE '%gone%'") == [(state,)]
    assert _served(store, "claude", "SELECT COUNT(*) FROM file") == [(2,)]
    # The file comes back from a backup.
    write_claude_transcript(projects, "gone", [_prompt(1), _answer(2)])
    life.owner_pass("claude")
    assert _served(store, "claude", listed) == before
    assert len(_served(store, "claude", UUIDS)) == 3
