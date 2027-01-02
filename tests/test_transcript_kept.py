"""The kept store: accounts, copies and progress that nothing can rebuild."""
from __future__ import annotations

import datetime as dt
import hashlib
import sqlite3
import zlib

import pytest

from conftest import load_script, redirect_paths

MIB = 1024 * 1024
NOW = dt.datetime(2026, 7, 1, 12, tzinfo=dt.timezone.utc)


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


@pytest.fixture
def ns(monkeypatch, tmp_path):
    loaded = load_script()
    redirect_paths(loaded, monkeypatch, tmp_path)
    return loaded


@pytest.fixture
def kept(ns):
    import _lib_transcript_kept
    return _lib_transcript_kept


@pytest.fixture
def store(ns):
    import _lib_transcript_store
    return _lib_transcript_store


@pytest.fixture
def conn(kept):
    opened = kept.open_kept(mode="rw")
    yield opened
    opened.close()


# --- accounts ----------------------------------------------------------------

def _spans(kept, *spans):
    return [kept.AccountSpan(*span) for span in spans]


def _answers(kept, conn, *offsets, incarnation="i1"):
    found = [kept.account_at(conn, incarnation, offset, _digest(str(offset)))
             for offset in offsets]
    return [(a.kind, a.account_key, a.cause) for a in found]


def test_every_record_below_the_mark_keeps_what_was_known_about_it(kept, conn):
    """A rebuild that gives old records to whoever is logged in today."""
    kept.extend_ranges(conn, "i1", _spans(
        kept, (0, 100, "recorded", "acc-a"),
        (150, 200, "gap", "acc-b", "rewritten"),
        (200, 210, "recorded", None)), 300)
    kept.extend_ranges(conn, "i1", _spans(
        kept, (300, 400, "recorded", "acc-a")), 400)
    a, b = ("recorded", "acc-a", None), ("gap", "acc-b", "rewritten")
    unknown, new = ("unknown", None, None), ("new", None, None)
    assert _answers(kept, conn, 0, 99, 100, 149, 150, 199, 200, 209, 210, 299,
                    300, 399, 400) == [
        a, a, unknown, unknown, b, b, ("recorded", None, None),
        ("recorded", None, None), unknown, unknown, a, a, new]
    assert _answers(kept, conn, 0, incarnation="i2") == [new]


def test_a_batch_repeated_under_another_login_changes_nothing(kept, conn):
    """Records that move to the account that was active when an interrupted
    batch was done again."""
    kept.extend_ranges(conn, "i1", _spans(
        kept, (0, 50, "recorded", "acc-a")), 100)
    kept.extend_ranges(conn, "i1", _spans(
        kept, (0, 200, "recorded", "acc-b")), 200)
    assert _answers(kept, conn, 0, 60, 100, 199, 200) == [
        ("recorded", "acc-a", None), ("unknown", None, None),
        ("recorded", "acc-b", None), ("recorded", "acc-b", None),
        ("new", None, None)]


@pytest.mark.parametrize("spans,mark", [
    ([(0, 50), (40, 90)], 90), ([(50, 90), (0, 40)], 90),
    ([(10, 10)], 90), ([(0, 50)], 40)])
def test_spans_that_contradict_each_other_are_refused(kept, conn, spans, mark):
    """Two accounts for one record, of which a reader gets either."""
    with pytest.raises(ValueError):
        kept.extend_ranges(conn, "i1", _spans(
            kept, *((*span, "recorded", "acc-a") for span in spans)), mark)
    assert _answers(kept, conn, 0) == [("new", None, None)]


def test_exact_evidence_decides_before_a_range_and_only_for_its_bytes(
        kept, conn):
    """An old record whose own stamp is overruled by its neighbours, or a
    stamp that is applied to other bytes at the same place."""
    kept.extend_ranges(conn, "i1", _spans(
        kept, (0, 1000, "recorded", "acc-a")), 5000)
    entries = [kept.ExactAccount(n, _digest(str(n)), "recorded", f"acc-{n % 3}")
               for n in range(0, 5000, 7)]
    kept.put_exact(conn, "i1", entries[::2])
    kept.put_exact(conn, "i1", [
        *entries, kept.ExactAccount(3, _digest("3"), "gap", None, "shrunk"),
        kept.ExactAccount(7, _digest("other"), "unknown"),
        kept.ExactAccount(9000, _digest("9000"), "recorded", "acc-z")])
    for entry in entries:
        assert _answers(kept, conn, entry.offset) == [
            ("recorded", entry.account_key, None)]
    assert _answers(kept, conn, 3, 4, 2001, 9000, 9001) == [
        ("gap", None, "shrunk"), ("recorded", "acc-a", None),
        ("unknown", None, None), ("recorded", "acc-z", None),
        ("new", None, None)]
    assert kept.account_at(conn, "i1", 7, _digest("other")).kind == "unknown"


# --- copies ------------------------------------------------------------------

def _source(kept, **facts):
    return kept.KeptSource(**{
        "provider": "claude", "path": "/p/a.jsonl", "incarnation": "i1",
        "representation": "raw", "origin": "archive", **facts})


def _records(kept, *sizes, start=0):
    return [kept.KeptRecord(start + 10 * n, bytes([65 + n % 26]) * size)
            for n, size in enumerate(sizes)]


def test_a_copy_gives_back_every_byte(kept, conn):
    """A transcript that is the only one left and comes back cut or changed.
    A large record has its own chunk, so it does not make others costly."""
    records = _records(kept, 10, 700_000, 700_000, 3 * MIB, 0, 5)
    source = _source(kept, representation="legacy", cannot_supply=("media",))
    receipt = kept.put_copy(conn, source, iter(records))
    assert (receipt.added, receipt.chunks) == (6, 4)
    assert list(kept.read_copy(conn, receipt.source_id)) == records
    assert list(kept.read_copy(conn, receipt.source_id, [50, 10, 77])) == [
        records[1], records[5]]
    listed, = kept.kept_sources(conn, "claude")
    assert (listed.source_id, listed.source, listed.records) == (
        receipt.source_id, source, 6)
    assert list(kept.kept_sources(conn, "codex")) == []


def test_a_copy_grows_without_repeating_and_refuses_other_bytes(kept, conn):
    """A crash after a copied batch that leaves every record twice, or a sole
    copy that later bytes replace in silence."""
    records = _records(kept, 10, 20, 30, 40)
    first = kept.put_copy(conn, _source(kept), records[1:3])
    again = kept.put_copy(conn, _source(kept), records)
    assert (again.source_id, again.added, again.already) == (
        first.source_id, 2, 2)
    assert list(kept.read_copy(conn, first.source_id)) == records
    with pytest.raises(ValueError):
        kept.put_copy(conn, _source(kept), [
            kept.KeptRecord(99, b"new"), kept.KeptRecord(10, b"other")])
    assert list(kept.read_copy(conn, first.source_id)) == records


@pytest.mark.parametrize("fault", ["disk", "source"])
def test_a_copy_that_fails_leaves_no_trace(kept, conn, fault):
    """An old store that is deleted because a broken copy counted as one."""
    good = kept.put_copy(conn, _source(kept), _records(kept, 10))

    def records():
        yield kept.KeptRecord(100, b"a" * 2 * MIB)
        yield kept.KeptRecord(200, b"b" * 2 * MIB)
        if fault == "source":
            raise OSError("the original went away")

    if fault == "disk":
        # What is stored is not what was written.
        conn.execute(
            "CREATE TEMP TRIGGER bad_disk AFTER INSERT ON main.copy_chunk "
            "WHEN new.first_offset = 200 BEGIN UPDATE copy_chunk "
            "SET data = zeroblob(length(data)) WHERE id = new.id; END")
    for source in (_source(kept), _source(kept, path="/p/b.jsonl")):
        with pytest.raises(OSError if fault == "source"
                           else kept.KeptCopyError):
            kept.put_copy(conn, source, records())
    listed = list(kept.kept_sources(conn))
    assert [(entry.source_id, entry.records) for entry in listed] == [
        (good.source_id, 1)]
    assert conn.execute("SELECT COUNT(*) FROM copy_chunk").fetchone()[0] == 1


def test_a_damaged_chunk_is_reported_and_not_shown(kept, conn):
    """A viewer that shows other text than the transcript had."""
    receipt = kept.put_copy(conn, _source(kept), _records(kept, 100))
    conn.execute("UPDATE copy_chunk SET data = ?",
                 (zlib.compress(b"B" * 100),))
    with pytest.raises(kept.KeptCopyError):
        list(kept.read_copy(conn, receipt.source_id))


def test_dropping_kept_records_leaves_the_others(kept, conn):
    """A record without an original that goes because its neighbour expired."""
    records = _records(kept, 10, 700_000, 700_000, 30)
    receipt = kept.put_copy(conn, _source(kept), records)
    assert kept.drop_kept_records(conn, receipt.source_id, [10, 0, 77]) == 2
    assert list(kept.read_copy(conn, receipt.source_id)) == records[2:]
    assert kept.drop_kept_records(conn, receipt.source_id, [20, 30]) == 2
    assert list(kept.kept_sources(conn)) == []


# --- carried conversations, progress and the allowance -------------------------

def test_carried_conversations_and_progress_survive_a_restart(kept, conn):
    """A conversation that leaves the list because its file is on a drive
    that is not connected, or a migration that starts over."""
    kept.carry_conversation(conn, "claude", "s1", {"title": "old"},
                            "original_unavailable", "volume")
    kept.carry_conversation(conn, "claude", "s1", {"title": "é", "count": 3},
                            "original_unavailable", None)
    kept.carry_conversation(conn, "codex", "s1", {}, "original_missing", None)
    kept.set_progress(conn, "old-1", "claude", {"rowid": 1})
    kept.set_progress(conn, "old-1", "claude", {"rowid": 7})
    conn.close()
    again = kept.open_kept(mode="ro")
    try:
        carried, = kept.carried_conversations(again, "claude")
        assert (carried.key, carried.metadata, carried.state,
                carried.reason) == (
            "s1", {"title": "é", "count": 3}, "original_unavailable", None)
        assert kept.get_progress(again, "old-1", "claude") == {"rowid": 7}
        assert kept.get_progress(again, "old-1", "codex") is None
    finally:
        again.close()
    owner = kept.open_kept(mode="rw")
    try:
        kept.drop_carried(owner, "claude", "s1")
        assert not list(kept.carried_conversations(owner, "claude"))
        assert len(list(kept.carried_conversations(owner, "codex"))) == 1
    finally:
        owner.close()


def test_one_allowance_for_all_processes_and_restarts(kept, conn):
    """Background maintenance that wears out a disk, because every process or
    every restart begins with a full allowance."""
    def later(seconds):
        return NOW + dt.timedelta(seconds=seconds)

    other = kept.open_kept(mode="rw")
    try:
        assert kept.take_allowance(conn, NOW, 3 * MIB) == 3 * MIB
        # 1 MiB is left: the next one starts and leaves 2 MiB of debt.
        assert kept.take_allowance(other, NOW, 3 * MIB) == 3 * MIB
        assert kept.take_allowance(conn, NOW, 1) == 0
    finally:
        other.close()
    restarted = kept.open_kept(mode="rw")
    try:
        assert kept.take_allowance(restarted, later(-30), 1) == 0
        assert kept.take_allowance(restarted, later(29), 1) == 0
        assert kept.take_allowance(restarted, later(31), 5 * MIB) == 5 * MIB
        assert kept.take_allowance(restarted, later(32), 1) == 0
        # A long rest gives one minute's worth, not a day's.
        assert kept.take_allowance(restarted, later(86400), 4 * MIB) == 4 * MIB
        assert kept.take_allowance(restarted, later(86400), 1) == 1
        assert kept.take_allowance(restarted, later(86400), 1) == 0
        # The clock was a day ahead and was set right: nobody waits a day.
        assert kept.take_allowance(restarted, later(100), 1) == 0
        assert kept.take_allowance(restarted, later(130), 1) == 1
    finally:
        restarted.close()


# --- opening, damage and versions ----------------------------------------------

def test_a_newer_store_is_refused_and_left_alone(kept, conn):
    """A downgrade that trims, or advises to trim, what nothing can rebuild."""
    kept.set_progress(conn, "old-1", "claude", {"rowid": 1})
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    before = kept.kept_path().read_bytes()
    import _cctally_db
    for mode in ("rw", "ro"):
        with pytest.raises(_cctally_db.DowngradeDetected) as caught:
            kept.open_kept(mode=mode)
        assert "db recover" not in str(caught.value)
    assert kept.kept_path().read_bytes() == before


def test_a_reader_never_creates_or_repairs_the_store(kept, store, tmp_path):
    """A viewer that meets a new installation, or a killed writer's journal,
    and answers with an empty store or a database error."""
    with pytest.raises(store.TranscriptStoreState) as caught:
        kept.open_kept(mode="ro")
    assert caught.value.state == "absent" and not kept.kept_path().exists()
    conn = kept.open_kept(mode="rw")
    path = kept.kept_path()
    receipt = kept.put_copy(conn, _source(kept), _records(kept, 10))
    conn.execute("PRAGMA cache_size = 5")
    conn.execute("BEGIN IMMEDIATE")
    conn.executemany("INSERT INTO word (value) VALUES (?)",
                     [(f"{n}" * 900,) for n in range(200)])
    crashed = {suffix: path.with_name(path.name + suffix).read_bytes()
               for suffix in ("", "-journal")}
    conn.execute("ROLLBACK")
    conn.close()
    for suffix, content in crashed.items():
        path.with_name(path.name + suffix).write_bytes(content)
    with pytest.raises(store.TranscriptStoreState) as caught:
        kept.open_kept(mode="ro")
    assert caught.value.state == "busy"
    owner = kept.open_kept(mode="rw")
    try:
        assert len(list(kept.read_copy(owner, receipt.source_id))) == 1
        assert owner.execute("SELECT COUNT(*) FROM word").fetchone()[0] == 0
    finally:
        owner.close()


@pytest.fixture
def indexed(kept, store, tmp_path):
    """A kept store beside a published Claude index over one file of 100 bytes: two records of an
    account, a hole, and an old record without an account."""
    kept.open_kept(mode="rw").close()
    original = tmp_path / "a.jsonl"
    original.write_bytes(b"x" * 100)
    ref = store.create_index("claude", reason="test", accounting_mark=None)
    conn = store.open_index(ref, mode="rw")
    cursor = store.FileCursor(path=str(original), incarnation="i1",
                              committed_offset=80, size_bytes=80)
    rows = [store.RecordRow(offset=offset, length=length, kind="human",
                            conversation_key="s1", account_key=account,
                            record_sha256=_digest(str(offset)))
            for offset, length, account in (
                (0, 10, "acc-a"), (10, 10, "acc-a"), (30, 10, "acc-a"),
                (40, 10, None))]
    with store.transaction(conn):
        file_id = store.register_file(conn, cursor)
        store.add_records(conn, file_id, rows, cursor)
    store.enter_service(conn)
    conn.close()
    store.write_pointer({"claude": 1})
    return store.serving_index("claude")


_AFTER_REPAIR = [
    ("recorded", "acc-a", None), ("recorded", "acc-a", None),
    ("unknown", None, None), ("recorded", "acc-a", None),
    ("unknown", None, None), ("unknown", None, None), ("new", None, None)]


def test_a_damaged_store_is_set_aside_and_accounts_come_back(
        kept, indexed):
    """Old records that get today's account after a disk error, or the only
    copy of a transcript deleted with the damaged file."""
    conn = kept.open_kept(mode="rw")
    kept.extend_ranges(conn, "i1", _spans(
        kept, (0, 50, "recorded", "acc-a")), 80)
    conn.close()
    path = kept.kept_path()
    damaged = b"not a database" * 400
    path.write_bytes(damaged)
    with pytest.raises(sqlite3.DatabaseError):
        kept.open_kept(mode="rw")
    lies = kept.replace_damaged(path, indexed)
    assert lies != path and lies.read_bytes() == damaged
    conn = kept.open_kept(mode="rw")
    try:
        assert _answers(kept, conn, 0, 19, 20, 30, 40, 99, 100) == _AFTER_REPAIR
    finally:
        conn.close()
    path.write_bytes(damaged)
    second = kept.replace_damaged(path, indexed)
    assert second != lies and lies.exists() and second.exists()
    assert set(kept.damaged_stores()) == {lies, second}


@pytest.mark.parametrize("state", ["removed", "interrupted", "emptied"])
def test_a_store_that_is_gone_is_not_replaced_by_an_empty_one(
        kept, store, indexed, state):
    """Today's account on every old record, after a repair that stopped half
    way or after somebody deleted the file."""
    path = kept.kept_path()
    lies = path.with_name("transcripts-kept-damaged-1.db")
    path.unlink()
    if state == "interrupted":
        lies.write_bytes(b"damaged")
        path.with_name(path.name + "-journal").write_bytes(b"its journal")
    elif state == "emptied":
        path.write_bytes(b"")
    with pytest.raises(store.TranscriptStoreState) as caught:
        kept.open_kept(mode="rw")
    assert caught.value.state == "absent"
    assert path.exists() == (state == "emptied")
    found = kept.replace_damaged(path, indexed)
    assert found == (lies if state == "interrupted" else None)
    assert kept.damaged_stores() == [lies] * (state == "interrupted")
    if state == "interrupted":
        assert lies.with_name(lies.name + "-journal").exists()
    conn = kept.open_kept(mode="rw")
    try:
        assert _answers(kept, conn, 0, 19, 20, 30, 40, 99, 100) == _AFTER_REPAIR
    finally:
        conn.close()
