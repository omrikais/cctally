"""What `cctally db` and `cctally doctor` say about the files of the transcript
store, and what `db` does to them."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
from pathlib import Path

import pytest

from _fts5_gate import requires_fts5
from test_transcript_generations import (_limit, _write, kept, life,  # noqa: F401
                                         store)
from test_transcript_ingest import _accounting, ingest, ns  # noqa: F401
from test_transcript_migration import _store_with_a_log

KEPT_NAME = "transcripts-kept.db"


@pytest.fixture
def commands(ns, life):  # noqa: F811
    import _cctally_transcript_commands
    return _cctally_transcript_commands


@pytest.fixture
def folder(ns, tmp_path):  # noqa: F811
    import _cctally_core
    path = Path(_cctally_core.APP_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture
def filled(ns, life, tmp_path):  # noqa: F811
    """Both providers served, and a log beside each index."""
    for provider in ("claude", "codex"):
        _write(tmp_path, provider)
        _accounting(ns, provider)
        assert life.owner_pass(provider).fill.outcome == "published"


@pytest.fixture
def db(ns, capsys):  # noqa: F811
    def run(*argv):
        args = ns["build_parser"]().parse_args(["db", *argv])
        capsys.readouterr()
        code = args.func(args)
        said = capsys.readouterr()
        return code, said.out, said.err
    return run


@pytest.fixture
def command(ns, capsys):  # noqa: F811
    """Any command: its exit code and what it says on stderr."""
    def run(*argv):
        args = ns["build_parser"]().parse_args(argv)
        capsys.readouterr()
        return args.func(args), capsys.readouterr().err
    return run


def _keep(kept, text=b"the only copy", *, number=0):  # noqa: F811
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        kept.put_copy(conn, kept.KeptSource(
            "claude", f"/synthetic/{number}.jsonl", f"incarnation-{number}",
            "raw", "archive" if number % 2 else "old:conversations-old-1.db"),
            [kept.KeptRecord(0, text)])


def _begin_a_fill(ns, life, tmp_path, monkeypatch):  # noqa: F811
    _write(tmp_path, "claude")
    _accounting(ns, "claude")
    _limit(monkeypatch, life, records=1)
    monkeypatch.setattr(life, "LAST_READ_FILES", 0)
    seen = []
    assert life.run_fill(
        "claude", reason="first", stop=lambda: bool(seen),
        progress=lambda *_: seen.append(1)).outcome == "partial"


def _names(folder):
    return sorted(os.listdir(folder))


# --- db status, skip and unskip ------------------------------------------------

def test_db_status_shows_every_file_of_the_store(
        ns, life, db, folder, filled, kept):  # noqa: F811
    """The transcripts are in files with new names: whoever looks for them, or
    for what takes the room, finds nothing in `db status`."""
    _keep(kept)
    before = _names(folder)
    code, out, _ = db("status")
    assert code == 0
    assert f"conversations.db ({folder / KEPT_NAME})" in out
    assert "001_transcripts_kept" in out and "applied" in out
    assert "transcripts-claude-1.db" in out and "in use" in out
    code, out, _ = db("status", "--json")
    document = json.loads(out)["databases"]["conversations.db"]
    assert (document["user_version"], document["registry_size"]) == (1, 1)
    codex = document["transcripts"]["indexes"]["codex"]
    assert (codex["state"], codex["file"], codex["shareDone"]) == (
        "active", "transcripts-codex-1.db", 1.0)
    assert document["transcripts"]["kept"]["keptRecords"] == 1
    # It looks; it makes nothing that an owner would have to make.
    assert {name for name in _names(folder)
            if not name.endswith(("-shm", "-wal"))} == {
        name for name in before if not name.endswith(("-shm", "-wal"))}


def test_db_status_before_and_during_the_first_fill(
        ns, life, db, folder, tmp_path, monkeypatch):  # noqa: F811
    """The list of conversations is short because half of it is still being
    read, and nothing says so."""
    code, out, _ = db("status")
    assert code == 0 and "not built yet" in out
    assert not (folder / KEPT_NAME).exists()
    _begin_a_fill(ns, life, tmp_path, monkeypatch)
    code, out, _ = db("status")
    assert code == 0
    line, = [one for one in out.splitlines() if "transcripts-claude-1" in one]
    assert "being built" in line and "100%" not in line


def test_a_migration_of_the_kept_store_can_be_skipped_and_not_an_old_one(
        ns, life, db, folder, kept):  # noqa: F811
    """`db skip` makes an empty store in the place of a lost one, or records a
    skip where nobody looks for it."""
    name = "conversations.db:001_transcripts_kept"
    assert db("skip", name)[0] == 1
    assert db("unskip", name)[0] == 0
    assert not (folder / KEPT_NAME).exists()
    kept.open_kept(mode="rw").close()
    code, _, err = db("skip", name)
    assert code == 1 and "already applied" in err
    code, _, err = db("skip", "001_transcripts_kept")
    assert code == 1 and "already applied" in err
    code, _, err = db("skip", "conversations.db:010_no_such_thing")
    assert code == 1 and "unknown migration" in err


# --- db checkpoint and vacuum --------------------------------------------------

def _grow_log(store, provider):  # noqa: F811
    ref = store.serving_index(provider)
    writer = store.connect(ref.path, "rw")
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("INSERT OR REPLACE INTO meta VALUES ('test', ?)",
                   ("x" * 40000,))
    assert store._log_size(ref.path) > 40000
    return writer


def test_checkpoint_drains_the_log_of_every_index(
        ns, life, store, db, filled):  # noqa: F811
    """The logs of the indexes fill the disk, and the command that doctor
    names for it says that there is no database."""
    with contextlib.closing(_grow_log(store, "claude")), \
            contextlib.closing(_grow_log(store, "codex")):
        code, out, _ = db("checkpoint", "--db", "conversations", "--json")
        document = json.loads(out)
        assert code == 0 and document["truncated"] and document["present"]
        assert document["walBytesBefore"] > 80000
        assert document["walBytesAfter"] == 0
        assert [one["db"] for one in document["indexes"]] == [
            "transcripts-claude-1.db", "transcripts-codex-1.db"]
        assert store._log_size(store.serving_index("codex").path) == 0


@pytest.mark.parametrize("lock,mode", [
    ("CONVERSATIONS_LOCK_CODEX_PATH", fcntl.LOCK_EX),
    ("CONVERSATIONS_LOCK_MAINTENANCE_PATH", fcntl.LOCK_EX)])
def test_checkpoint_waits_for_the_writer_of_either_provider(
        ns, life, store, db, filled, lock, mode):  # noqa: F811
    """A checkpoint under a sync or a publication says that it worked."""
    import _cctally_core
    with contextlib.closing(_grow_log(store, "claude")), \
            open(getattr(_cctally_core, lock), "a") as held:
        fcntl.flock(held, mode)
        code, out, _ = db("checkpoint", "--db", "conversations",
                          "--busy-timeout-ms", "100", "--json")
        assert code == 3 and json.loads(out)["busy"]
        assert store._log_size(store.serving_index("claude").path) > 40000


def test_vacuum_makes_the_kept_store_smaller(
        ns, life, db, folder, kept):  # noqa: F811
    """What the retention dropped goes on taking room, and `db vacuum` looks
    for a database that is not there any more."""
    code, out, _ = db("vacuum", "--db", "conversations")
    assert code == 0 and "nothing to reclaim" in out
    assert not (folder / KEPT_NAME).exists()
    for number in range(4):
        _keep(kept, os.urandom(200_000), number=number)
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        for source in [one.source_id for one in kept.kept_sources(conn)][1:]:
            kept.drop_kept_records(conn, source, [0])
    before = (folder / KEPT_NAME).stat().st_size
    with contextlib.closing(kept.open_kept(mode="ro")) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM copy_chunk").fetchone()
        code, _, err = db("vacuum", "--db", "conversations")
        assert code == 3 and f"{KEPT_NAME} is in use" in err
    code, out, _ = db("vacuum", "--db", "conversations")
    assert code == 0
    assert (folder / KEPT_NAME).stat().st_size < before / 2
    with contextlib.closing(kept.open_kept(mode="ro")) as conn:
        assert [one.records for one in kept.kept_sources(conn)] == [1]


# --- db backup -------------------------------------------------------------------

def test_backup_holds_what_nothing_can_build_again(
        ns, life, db, folder, tmp_path, kept):  # noqa: F811
    """The one store that cannot be rebuilt has no backup command, or its
    backup lacks what was kept."""
    code, out, _ = db("backup", "--db", "conversations")
    assert code == 0 and "nothing to back up" in out
    _keep(kept, b"nobody else has this")
    code, out, err = db("backup", "--db", "conversations")
    assert (code, err) == (0, "")
    copy, = folder.glob(f"{KEPT_NAME}.bak-*")
    with contextlib.closing(sqlite3.connect(copy)) as conn:
        conn.isolation_level = None
        source, = kept.kept_sources(conn)
        assert [one.data for one in kept.read_copy(
            conn, source.source_id)] == [b"nobody else has this"]
    code, _, err = db("backup", "--db", "conversations", "--output", str(copy))
    assert code == 2 and "already exists" in err


def test_backup_says_what_it_has_not_got(
        ns, life, db, folder, kept):  # noqa: F811
    """A backup that lacks the only copies, because the old store was not
    taken over yet or the kept one was lost, is reported as complete."""
    old = folder / "conversations.db"
    _store_with_a_log(old, "the only copy")
    code, _, err = db("backup", "--db", "conversations")
    assert code == 3 and "conversations.db still holds" in err
    _keep(kept)
    code, _, err = db("backup", "--db", "conversations")
    assert code == 0 and "conversations.db still holds" in err
    (folder / KEPT_NAME).rename(folder / "transcripts-kept-damaged-1.db")
    code, _, err = db("backup", "--db", "conversations")
    assert code == 3 and "is missing" in err


# --- db reindex-search --------------------------------------------------------------

def _break(store, how):  # noqa: F811
    ref = store.serving_index("claude")
    with contextlib.closing(store.connect(ref.path, "rw")) as conn:
        if how == "row":
            conn.execute("DELETE FROM fts_docsize WHERE id = "
                         "(SELECT min(id) FROM record WHERE kind_no NOT NULL)")
        elif how == "tokenizer":
            store.set_meta(conn, "tokenizer", "another")
        elif how == "structure":
            conn.execute("UPDATE fts_data SET block = zeroblob(length(block)) "
                         "WHERE id > 10")
        else:
            conn.execute("DELETE FROM conversation_title_fts_docsize")
            conn.execute("DELETE FROM conversation_title_fts_data "
                         "WHERE id > 10")


@requires_fts5
@pytest.mark.parametrize("how", ["row", "tokenizer", "structure", "title"])
@pytest.mark.parametrize("reads", [True, False], ids=["reads", "writes"])
def test_a_search_index_that_misses_something_is_found_and_built_again(
        ns, life, store, db, filled, monkeypatch, commands, how,  # noqa: F811
        reads):
    """A search does not find a message that is there, and the check says that
    everything is in order; or it finds the damage and leaves it."""
    if not reads:
        monkeypatch.setattr(commands, "_READS_FTS", (99,))
    elif sqlite3.sqlite_version_info < commands._READS_FTS:
        pytest.skip("this SQLite has no xIntegrity")
    with contextlib.closing(store.connect(
            store.serving_index("claude").path, "rw")) as conn:
        conn.execute("INSERT OR REPLACE INTO conversation_ai_titles "
                     "VALUES ('s1', 'a title', 1, 0)")
    code, out, _ = db("reindex-search", "--check", "--json")
    document = json.loads(out)
    assert (code, document["outcome"]) == (0, "verified"), document
    assert [one["name"] for one in document["indexes"]] == [
        "conversation_fts", "conversation_title_fts", "codex_conversation_fts"]
    _break(store, how)
    code, out, _ = db("reindex-search", "--check")
    assert code == 1 and "out of date" in out
    assert store.serving_index("claude").generation == 1
    code, out, err = db("reindex-search")
    assert code == 0 and "rebuilt" in out, (out, err)
    assert store.serving_index("claude").generation == 2
    assert store.serving_index("codex").generation == 1
    assert db("reindex-search", "--check")[0] == 0


@requires_fts5
def test_reindex_search_where_there_is_nothing_to_check_yet(
        ns, life, store, db, tmp_path, monkeypatch):  # noqa: F811
    """"Search indexes match" for an index that does not exist, or that has
    only a part of the messages."""
    code, out, _ = db("reindex-search", "--check")
    assert code == 0 and "No search index yet" in out
    _begin_a_fill(ns, life, tmp_path, monkeypatch)
    code, _, err = db("reindex-search", "--check")
    assert code == 3 and "still being built" in err


@requires_fts5
def test_reindex_search_says_why_it_did_not_build(
        ns, life, store, db, filled, commands, monkeypatch):  # noqa: F811
    """Without room for a new index the command reports success or a
    traceback, and `--json` prints nothing that a script can read."""
    import shutil
    _break(store, "row")
    monkeypatch.setattr(life, "MIN_FREE_BYTES",
                        shutil.disk_usage("/").total * 1000)
    code, out, _ = db("reindex-search", "--json")
    document = json.loads(out)
    assert (code, document["outcome"]) == (3, "disk")
    assert document["needBytes"] > document["availBytes"]
    assert next(iter(document)) == "schemaVersion"

    def refused(**_):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(commands, "check_search", refused)
    code, out, err = db("reindex-search", "--json")
    assert code == 3 and "unable to open" in err
    assert "unable to open" in json.loads(out)["error"]


# --- what a command says when it cannot go on -------------------------------------------

@pytest.mark.parametrize("argv,module,name,code", [
    (("cache-sync", "--source", "claude"), "lifecycle", "_visit", 0),
    (("cache-sync", "--prune-conversations"), "lifecycle", "retention_visit",
     1),
    (("db", "reindex-search"), "commands", "check_search", 3),
    (("transcript", "search", "word"), "lifecycle", "go_on_filling", 3)],
    ids=lambda value: " ".join(value) if isinstance(value, tuple) else None)
def test_a_command_says_what_is_in_its_way(
        ns, life, commands, command, folder, monkeypatch,  # noqa: F811
        argv, module, name, code):
    """A traceback in the place of a sentence, for a store that a newer
    version wrote, a damaged cache.db, a stats.db that cannot be asked about
    an old store or a damaged copy."""
    import _cctally_db
    import _lib_transcript_kept as kept  # noqa: F811
    import _lib_transcript_reader as reader
    import _lib_transcript_store as store  # noqa: F811
    (folder / "config.json").write_text(
        '{"conversation": {"retention_days": 30}}')
    for trouble, said in (
            (store.TranscriptStoreState("newer", "x"), "newer cctally"),
            (_cctally_db.DowngradeDetected("x", 99, 1), "newer cctally"),
            (life._index.AccountingDamaged("x"), "cache.db is damaged"),
            (life._migration.CutoverPending("x"), "stats.db"),
            (kept.KeptCopyError("x"), "kept copy"),
            (reader.TranscriptChanged("x"), "changed")):
        def stopped(*_args, **_options):
            raise trouble

        monkeypatch.setattr(life if module == "lifecycle" else commands, name,
                            stopped)
        answer, err = command(*argv)
        assert answer == code and said in err, (trouble, err)


@requires_fts5
def test_a_python_without_fts5_leaves_the_search_index_to_the_others(
        ns, life, store, command, filled, monkeypatch, tmp_path):  # noqa: F811
    """One process of an old Python, such as a hook: a traceback every few
    seconds, or an index without search in the place of a good one."""
    from _transcript_seed import write_claude_transcript
    from test_transcript_ingest import _prompt
    write_claude_transcript(tmp_path / "claude" / "projects", "new",
                            [_prompt(9)])
    with monkeypatch.context() as old:
        old.setattr(store, "_BEHAVIOUR", [None])
        for _ in range(2):
            assert life.owner_pass("claude").state == "no_fts5"
        code, err = command("cache-sync", "--source", "claude")
        assert code == 0 and "FTS5" in err and "Python" in err
        code, err = command("cache-sync", "--source", "claude", "--rebuild")
        assert code == 1 and "FTS5" in err
    assert store.serving_index("claude").generation == 1
    visit = life.owner_pass("claude")
    assert visit.state is None and visit.sync.rows_changed == 1


# --- doctor -------------------------------------------------------------------------

@pytest.fixture
def doctor(ns, commands, folder):  # noqa: F811
    """What `cctally doctor` says about the store, by check."""
    import _lib_doctor

    def look():
        state = type("State", (), {
            "transcripts": commands.describe(whole=True)})()
        return {name: getattr(_lib_doctor, f"_check_db_{name}")(state)
                for name in ("transcript_indexes", "transcripts_kept",
                             "transcripts_old_store")}
    return look


def test_doctor_says_why_there_are_no_conversations(
        ns, life, doctor, tmp_path, monkeypatch):  # noqa: F811
    """A dashboard that was started with --no-sync shows an empty list for
    good, and nothing says that something has to build it."""
    found = doctor()
    assert {one.severity for one in found.values()} == {"ok"}
    assert "not built yet" in found["transcript_indexes"].summary
    assert "cctally cache-sync" in found["transcript_indexes"].summary
    _begin_a_fill(ns, life, tmp_path, monkeypatch)
    summary = doctor()["transcript_indexes"].summary
    assert "claude: being built" in summary and "100%" not in summary
    assert "codex: not built yet" in summary


def test_doctor_shows_sizes_and_the_files_that_cannot_be_read(
        ns, life, store, doctor, db, filled, kept):  # noqa: F811
    """A transcript is missing from the list, and nobody says which one and
    why; a healthy store is reported as broken; or the dashboard's page names
    a private folder to whoever opens it from the network."""
    found = doctor()
    assert found["transcript_indexes"].severity == "ok"
    assert found["transcript_indexes"].summary.count("of its transcripts") == 2
    ref = store.serving_index("claude")
    with contextlib.closing(store.connect(ref.path, "rw")) as conn:
        conn.execute("UPDATE file SET last_error = 'permission' "
                     "WHERE id = (SELECT min(id) FROM file)")
        path, = conn.execute("SELECT path FROM file ORDER BY id").fetchone()
    for number in (1, 2):
        _keep(kept, os.urandom(3_000_000), number=number)
    found = doctor()
    check = found["transcript_indexes"]
    assert check.severity == "warn"
    assert "1 transcript file(s) could not be read" in check.summary
    assert "permission" in check.remediation
    assert "cctally db status" in check.remediation
    assert path not in json.dumps([
        check.summary, check.remediation, check.details])
    code, out, _ = db("status")
    line, = [one for one in out.splitlines() if path in one]
    assert code == 0 and "permission" in line
    assert found["transcripts_kept"].severity == "ok"
    sizes = found["transcripts_kept"].details["kept"]
    assert sizes["kept_bytes"] > 3_000_000 < sizes["archived_bytes"]


def _newer_index(store, life, folder):  # noqa: F811
    with contextlib.closing(sqlite3.connect(
            store.serving_index("claude").path)) as conn:
        conn.execute("PRAGMA user_version = 99")


def _lost_index(store, life, folder):  # noqa: F811
    path = store.serving_index("claude").path
    for name in folder.glob(f"{path.name}*"):
        name.unlink()


def _damaged_index(store, life, folder):  # noqa: F811
    life._note_damage(store.serving_index("claude"))


def _full_disk(store, life, folder):  # noqa: F811
    life.MIN_FREE_BYTES = 1 << 62
    with contextlib.closing(store.connect(
            store.serving_index("claude").path, "rw")) as conn:
        store.set_meta(conn, "tokenizer", "another")
    assert life.owner_pass("claude").fill.outcome == "disk_full"


def _damaged_accounting(store, life, folder):  # noqa: F811
    cache = folder / "cache.db"
    cache.write_bytes(b"no database at all" * 4096)
    for suffix in ("-wal", "-shm"):
        Path(f"{cache}{suffix}").unlink(missing_ok=True)
    import _cctally_cache
    open_cache = _cctally_cache.open_cache_db
    _cctally_cache.open_cache_db = lambda: sqlite3.connect(cache).execute(
        "SELECT 1 FROM sqlite_schema")
    try:
        assert life.owner_pass("claude").state == "accounting_damaged"
    finally:
        _cctally_cache.open_cache_db = open_cache


@pytest.mark.parametrize("trouble,said,remedy", [
    (_newer_index, "newer cctally", "cctally update"),
    (_lost_index, "published file is missing", "cache-sync"),
    (_damaged_index, "file is damaged", "--rebuild"),
    (_full_disk, "no room", "Free up space"),
    (_damaged_accounting, "waits for cache.db", "--rebuild")])
def test_doctor_names_what_stops_an_index_and_the_way_out(
        ns, life, store, doctor, folder, filled, monkeypatch,  # noqa: F811
        trouble, said, remedy):
    """The list stopped growing days ago and doctor is green."""
    monkeypatch.setattr(life, "MIN_FREE_BYTES", life.MIN_FREE_BYTES)
    trouble(store, life, folder)
    check = doctor()["transcript_indexes"]
    assert check.severity == "warn"
    assert said in check.summary and remedy in check.remediation, check


def test_doctor_forgets_a_trouble_that_is_over(
        ns, life, store, doctor, folder, filled, monkeypatch):  # noqa: F811
    """There is room again, and doctor goes on warning for good."""
    monkeypatch.setattr(life, "MIN_FREE_BYTES", life.MIN_FREE_BYTES)
    room = life.MIN_FREE_BYTES
    _full_disk(store, life, folder)
    life.MIN_FREE_BYTES = room
    while life.owner_pass("claude").more:
        pass
    assert doctor()["transcript_indexes"].severity == "ok"


def test_doctor_tells_a_kept_store_in_trouble_from_a_healthy_one(
        ns, life, doctor, db, folder, kept, monkeypatch):  # noqa: F811
    """The only copies are in a file that was set aside or that is gone, and
    somebody deletes it, or never looks for it."""
    path = folder / KEPT_NAME
    _keep(kept)
    assert doctor()["transcripts_kept"].severity == "ok"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA user_version = 99")
    check = doctor()["transcripts_kept"]
    assert check.severity == "warn" and "newer cctally" in check.summary
    path.write_bytes(b"no database at all" * 4096)
    check = doctor()["transcripts_kept"]
    assert check.severity == "fail" and "damaged" in check.summary
    # Beside an index in use, of whichever provider, it is not a new one.
    pointer = life._store.read_pointer
    monkeypatch.setattr(life._store, "read_pointer", lambda: {"codex": 1})
    path.write_bytes(b"")
    check = doctor()["transcripts_kept"]
    assert check.severity == "warn" and "missing" in check.summary
    code, out, _ = db("status")
    assert code == 0 and "missing" in out
    monkeypatch.setattr(life._store, "read_pointer", pointer)
    path.write_bytes(b"no database at all" * 4096)
    path.rename(folder / "transcripts-kept-damaged-1.db")
    check = doctor()["transcripts_kept"]
    assert check.severity == "warn" and "missing" in check.summary
    kept.replace_damaged(path, None)
    check = doctor()["transcripts_kept"]
    assert check.severity == "warn"
    assert "transcripts-kept-damaged-1.db" in check.summary


def test_doctor_shows_an_old_store_until_it_is_gone(
        ns, life, doctor, folder, monkeypatch):  # noqa: F811
    """Gigabytes of an old store stay for ever, because a dashboard of the
    version before still has it open, and nobody names that process."""
    import _cctally_db
    import _cctally_transcript_migration as migration
    old = folder / "conversations.db"
    _store_with_a_log(old, "something")
    check = doctor()["transcripts_old_store"]
    assert check.severity == "ok" and "waits to be taken over" in check.summary
    with monkeypatch.context() as patched:
        patched.setattr(_cctally_db, "_db_family_open_pids", lambda _: {4242})
        check = doctor()["transcripts_old_store"]
    assert check.severity == "warn" and "4242" in check.summary
    assert "cctally cache-sync" in check.remediation
    assert migration.prepare_store().state == "ready"
    check = doctor()["transcripts_old_store"]
    assert check.severity == "ok"
    assert "conversations-old-1.db" in check.summary
    assert "being taken over" in check.summary
    with contextlib.closing(life._open_kept("claude")) as kept:  # noqa: F811
        for provider in ("claude", "codex"):
            migration._note_progress(kept, "conversations-old-1.db", provider, {
                "done": True, "unreadable": 2, "reason": "malformed row"})
    check = doctor()["transcripts_old_store"]
    assert check.severity == "warn" and "4 row(s)" in check.summary
    assert "malformed row" in check.remediation
    assert str(folder / "conversations-old-1.db") in check.remediation
