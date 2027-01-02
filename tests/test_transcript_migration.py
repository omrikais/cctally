"""The way of an existing installation to the transcript indexes: nothing that
the old store alone still holds is lost, and nothing gets a wrong account."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import _old_conversation_store as old
from test_transcript_reader import compress_in_place
from _transcript_seed import (sign_in_claude, write_claude_transcript,
                              write_codex_rollout)
from test_transcript_generations import (_killed, _owner_authority,  # noqa: F401
                                         life, store)
from test_transcript_ingest import (NATIVE, START, _accounting, _answer,
                                    _prompt, _said, ingest, ns)  # noqa: F401


@pytest.fixture
def migration(ns, life, monkeypatch):  # noqa: F811
    import _cctally_transcript_migration as module
    monkeypatch.setattr(module, "_DRAIN_SECONDS", 0)
    monkeypatch.setattr(module, "_LOCK_PATIENCE", 0.2)
    return module


def _content(path):
    """Every row of every table; the way a page is written says nothing."""
    with contextlib.closing(sqlite3.connect(
            f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)) as conn:
        names = [name for name, in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' "
            "ORDER BY name")]
        return {name: sorted(conn.execute(f"SELECT * FROM '{name}'"), key=repr)
                for name in names if "fts" not in name}


# --- setting the old store aside ----------------------------------------------

def _store_with_a_log(path, note):
    """A database whose last row is only in its log, as after a power cut."""
    path.parent.mkdir(parents=True, exist_ok=True)
    source = path.with_name("being-written.db")
    with contextlib.closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("CREATE TABLE note(text)")
        conn.commit()
        conn.execute("INSERT INTO note VALUES (?)", (note,))
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{source}{suffix}", f"{path}{suffix}")
    for suffix in ("", "-wal", "-shm"):
        Path(f"{source}{suffix}").unlink(missing_ok=True)


def _notes(path):
    return [text for text, in _content(path)["note"]]


def _aside(folder):
    return sorted(one.name for one in folder.glob("conversations-old-*.db"))


@pytest.mark.parametrize("point,nth", [
    ("record", 1), ("log", 1), ("renamed", 1), ("folder", 1)])
def test_a_stop_while_the_old_store_is_set_aside(migration, point, nth):
    """After a power cut during the first start: the old store is half moved,
    its newest rows are lost with the log, or an older version finds its place
    empty and reads every transcript again."""
    path = migration.old_store_path()
    _store_with_a_log(path, "the only copy")
    _killed(migration.prepare_store, sys.modules["_cctally_transcript_index"],
            point, nth)
    assert json.loads(migration.record_path().read_text())[
        "schemaVersion"] == 2
    assert migration.prepare_store().state == "ready"
    assert path.is_dir() and not os.listdir(path)
    assert _aside(path.parent) == ["conversations-old-1.db"]
    assert _notes(path.parent / "conversations-old-1.db") == ["the only copy"]
    # Nothing is left to be done, and nothing is done twice.
    before = migration.record_path().stat().st_mtime_ns
    assert migration.prepare_store().state == "ready"
    assert migration.record_path().stat().st_mtime_ns == before


def test_a_log_that_cannot_be_emptied_stays_with_its_store(
        migration, monkeypatch):
    """The disk is full at the first start: the rows in the log are lost,
    because the database got its new name without it."""
    path = migration.old_store_path()
    _store_with_a_log(path, "only in the log")
    monkeypatch.setattr(migration, "_empty_log", lambda path: None)
    # A stop between two of the renames.
    _killed(migration.prepare_store, sys.modules["_cctally_transcript_index"],
            "renamed", 2)
    assert migration.prepare_store().state == "ready"
    assert _notes(path.parent / "conversations-old-1.db") == ["only in the log"]


def test_an_older_version_that_ran_between_two_renames(
        migration, monkeypatch):
    """The old store gets the log that it had before the older version wrote
    to it, which breaks it, and a second log lies on the disk for good."""
    path = migration.old_store_path()
    _store_with_a_log(path, "first")
    monkeypatch.setattr(migration, "_empty_log", lambda path: None)
    _killed(migration.prepare_store, sys.modules["_cctally_transcript_index"],
            "renamed", 1)
    assert path.exists() and not Path(f"{path}-wal").exists()
    _store_with_a_log(path, "later")
    assert migration.prepare_store().state == "ready"
    assert _notes(path.parent / "conversations-old-1.db") == ["later"]
    assert {one.name.split(".db")[0] for one in path.parent.glob(
        "conversations-old-*")} == {"conversations-old-1"}


def test_a_new_installation_keeps_older_versions_out_at_once(migration):
    """Somebody tries an older version beside the new one: it builds the big
    store that this version got rid of."""
    path = migration.old_store_path()
    assert migration.prepare_store().state == "ready"
    assert path.is_dir()
    assert not _aside(path.parent)
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(path)
    assert json.loads(migration.record_path().read_text())[
        "schemaVersion"] == 2


def test_a_store_that_stands_there_later_is_one_more_source(migration):
    """An older version was started after the folder was removed by hand: what
    only it recorded is deleted unread, or takes the place of the first one."""
    path = migration.old_store_path()
    for number, note in enumerate(("first", "second"), 1):
        if path.is_dir():
            path.rmdir()
        _store_with_a_log(path, note)
        assert migration.prepare_store().state == "ready"
        assert _aside(path.parent) == [f"conversations-old-{one}.db"
                                       for one in range(1, number + 1)]
        assert _notes(path.parent / f"conversations-old-{number}.db") == [note]


def test_a_store_that_another_process_uses_is_left_alone(migration):
    """The dashboard of the previous version still runs: its store is moved
    away under it, and what it writes afterwards is lost."""
    path = migration.old_store_path()
    _store_with_a_log(path, "in use")
    other = subprocess.Popen(
        [sys.executable, "-c",
         "import sqlite3, sys\n"
         "conn = sqlite3.connect(sys.argv[1])\n"
         "conn.execute('SELECT * FROM note').fetchall()\n"
         "print('open', flush=True)\n"
         "sys.stdin.read()", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline() == "open\n"
        found = migration.prepare_store()
        assert (found.state, found.reason) == ("waiting", "open")
        assert path.is_file() and not migration.record_path().exists()
    finally:
        other.communicate("")
    assert migration.prepare_store().state == "ready"
    assert _notes(path.parent / "conversations-old-1.db") == ["in use"]


def test_an_unfinished_recovery_leaves_two_stores(migration):
    """An older version was putting a damaged store away when it was stopped:
    what is still readable in it is never looked at."""
    path = migration.old_store_path()
    incident = path.parent / "quarantine" / "conversations.db-1"
    incident.mkdir(parents=True)
    _store_with_a_log(path, "damaged")
    # It had moved the log, and not yet the rest.
    for suffix in ("-wal", "-shm"):
        os.rename(f"{path}{suffix}", incident / f"{path.name}{suffix}")
    migration._pending_quarantine().write_text(json.dumps({
        "schemaVersion": 1, "originalPath": str(path),
        "incidentPath": str(incident),
        "members": [f"{path.name}-wal", f"{path.name}-shm", path.name]}))
    migration.record_path().write_text(json.dumps({
        "schemaVersion": 1, "providers": ["claude"], "phase": "confirmed"}))
    assert migration.prepare_store().state == "ready"
    record = json.loads(migration.record_path().read_text())
    assert record["quarantined"] == [incident.name]
    assert record["earlier"]["phase"] == "confirmed"
    assert _notes(incident / path.name) == ["damaged"]
    assert not _aside(path.parent) and path.is_dir()


# --- what an old store alone still knows --------------------------------------

class Installation:
    """Transcripts that an older version has read, and what a reader of the
    new one gets."""

    def __init__(self, ns, tmp_path, monkeypatch):  # noqa: F811
        self.ns, self.home, self._patch = ns, tmp_path, monkeypatch
        #: The rows of an old store when it was set aside, by its name.
        self.before = {}
        self.login = None
        self.projects = tmp_path / "claude" / "projects"
        self.codex = tmp_path / "codex"
        self.sign_in("first")

    def sign_in(self, name):
        import _cctally_core
        sign_in_claude(self.home, name)
        before = self.login
        self.login = _cctally_core._resolve_active_claude_identity()[
            "account_key"]
        assert self.login not in (None, "unattributed", before)
        return self.login

    def write(self, name, rows, session="s1", **options):
        return write_claude_transcript(
            self.projects, session, rows, file_name=f"-p/{name}.jsonl",
            **options)

    def read_as_before(self, *providers):
        """What the version did that kept the copies."""
        for provider in providers or ("claude", "codex"):
            _accounting(self.ns, provider)
            old.read(self._old_path(), provider)

    @staticmethod
    def _old_path():
        import _cctally_transcript_migration as module
        return module.old_store_path()

    def old_store(self):
        return old.old_store(self._old_path())

    def migrate(self):
        """What the owner does until nothing is left. Until the old store goes
        its rows stay the same."""
        import _cctally_transcript_migration as module
        assert module.prepare_store().state == "ready"
        folder = module.old_store_path().parent
        self.before = {path.name: _content(path) for path in
                       folder.glob("conversations-old-*.db")}
        remove = module._remove_family

        def look(kept, source):
            assert _content(source.path) == self.before[source.name]
            return remove(kept, source)

        self._patch.setattr(module, "_remove_family", look)
        self.go_on()
        for path in folder.glob("conversations-old-*.db"):
            assert _content(path) == self.before[path.name]

    def go_on(self):
        import _cctally_transcript_lifecycle as lifecycle
        for provider in ("claude", "codex"):
            for _ in range(20):
                result = lifecycle.owner_pass(provider)
                assert result.state is None, result
                if not result.more:
                    break
            assert result.fill is None or result.fill.outcome == "published"

    def said(self, provider="claude"):
        """Text and account of every record that a reader gets, by uuid or
        time, in the order of the index."""
        import _lib_transcript_reader as reading
        import _lib_transcript_store as store  # noqa: F811
        with contextlib.closing(store.connect(
                store.serving_index(provider).path, "ro")) as conn:
            owners = dict(conn.execute(
                "SELECT r.id, (SELECT value FROM word WHERE id = r.account_no)"
                " FROM record r JOIN conversation c "
                "ON c.id = r.conversation_id WHERE c.hidden = 0 "
                "AND r.kind_no IS NOT NULL ORDER BY r.id"))
        with reading.open_reader(provider) as reader:
            found = reader.records(list(owners))
        said = []
        for number, account in owners.items():
            one = found[number]
            said.append((one.message.uuid if provider == "claude"
                         else one.message.timestamp_utc,
                         one.message.text, account))
        return sorted(said, key=repr)

    def old_said(self):
        with self.old_store() as conn:
            return [text for text, in conn.execute(
                "SELECT text FROM codex_conversation_messages "
                "ORDER BY line_offset")]

    def kept(self):
        """The place and the content of every kept row."""
        import _lib_transcript_kept as kept
        with contextlib.closing(kept.open_kept(mode="rw")) as conn:
            return [(copy.source.path, record.offset, json.loads(record.data))
                    for copy in kept.kept_sources(conn)
                    for record in kept.read_copy(conn, copy.source_id)]

    def sources(self):
        import _cctally_transcript_migration as module
        import _lib_transcript_kept as kept
        with contextlib.closing(kept.open_kept(mode="rw")) as conn:
            return {one.name: one.state for one in module.old_sources(conn)}


@pytest.fixture
def installation(ns, migration, tmp_path, monkeypatch):  # noqa: F811
    import _cctally_config
    monkeypatch.setattr(_cctally_config, "resolve_prune_retention_days",
                        lambda config: 0)
    return Installation(ns, tmp_path, monkeypatch)


def test_a_message_that_no_original_has_any_more(installation):
    """After the update a transcript that was deleted, or a part of one, is
    gone for good, or everything old belongs to the login of today."""
    home = installation
    gone = home.write("gone", [_prompt(1), _answer(2)], "s1")
    cut = home.write("cut", [_prompt(3), _answer(4), _prompt(5)], "s2")
    whole = home.write("whole", [_prompt(6), _answer(7)], "s3")
    home.read_as_before("claude")
    first = home.login
    second = home.sign_in("second")
    gone.unlink()
    lines = cut.read_bytes().splitlines(keepends=True)
    cut.write_bytes(lines[0] + lines[2])
    home.write("whole", [_prompt(8)], "s3", append=True)
    home.migrate()
    assert home.said() == sorted([
        *((f"u-{n}", f"question {n}", first) for n in (1, 3, 5, 6)),
        *((f"a-{n}", f"answer {n}", first) for n in (2, 4, 7)),
        ("u-8", "question 8", second)])
    assert [(path, body["row"]["uuid"]) for path, _, body in home.kept()] == [
        (str(gone), "u-1"), (str(gone), "a-2"), (str(cut), "a-4")]
    assert whole.exists()
    assert home.sources() == {"conversations-old-1.db": "removed"}


def test_an_edited_message_is_shown_once_as_it_is_now(installation):
    """Claude Code rewrote a transcript before the update: a message appears
    twice, or in the words that it no longer has."""
    home = installation
    path = home.write("a", [_prompt(1), _answer(2), _prompt(3)])
    home.read_as_before("claude")
    first = home.login
    home.sign_in("second")
    home.write("a", [_prompt(1, text="other words, and longer ones"),
                     _prompt(3)])
    home.migrate()
    assert home.said() == sorted([
        ("u-1", "other words, and longer ones", first),
        ("a-2", "answer 2", first), ("u-3", "question 3", first)])
    assert [(place, body["row"]["uuid"]) for place, _, body in home.kept()
            ] == [(str(path), "a-2")]


def _drop_rows(conn, *uuids):
    marks = ", ".join("?" * len(uuids))
    conn.execute(f"DELETE FROM conversation_messages WHERE uuid IN ({marks})",
                 uuids)


@pytest.mark.parametrize("evidence", ["stamp", "gap", "nothing"])
@pytest.mark.parametrize("cursor", [True, False])
def test_evidence_without_a_row(installation, evidence, cursor):
    """Retention or a rebuild had removed the rows, and a lost cursor their
    file: records of another login are shown as today's."""
    home = installation
    home.write("a", [_prompt(1), _answer(2)])
    home.read_as_before("claude")
    first = home.login
    with home.old_store() as conn:
        if evidence != "stamp":
            conn.execute("DELETE FROM claude_conversation_account_stamps")
        if evidence == "gap":
            conn.execute(
                "INSERT INTO claude_conversation_account_stamp_gaps "
                "SELECT source_path, byte_offset, 'source_unreadable', "
                "account_key FROM conversation_messages")
        _drop_rows(conn, "u-1", "a-2")
        if not cursor:
            conn.execute("DELETE FROM conversation_source_files")
    second = home.sign_in("second")
    home.write("a", [_prompt(3)], append=True)
    home.migrate()
    said = {uuid: account for uuid, _, account in home.said()}
    if evidence == "nothing" and not cursor:
        # The old store has never heard of this file. The costs have.
        assert (said["a-2"], said["u-3"]) == (first, second)
        return
    assert said["u-3"] == second
    known = first if evidence == "stamp" or (
        evidence == "gap" and cursor) else None
    assert (said["u-1"], said["a-2"]) == (known, known)


def test_the_accounts_of_a_file_that_comes_back(installation):
    """A transcript was away during the update, on a disk that was not
    plugged in. When it is back, its records belong to today's login."""
    home = installation
    path = home.write("a", [_prompt(1), _answer(2)])
    home.read_as_before("claude")
    first = home.login
    away = path.with_suffix(".away")
    path.rename(away)
    second = home.sign_in("second")
    home.migrate()
    assert {row["account"] for _, _, row in home.kept()} == {first}
    away.rename(path)
    home.write("a", [_prompt(3)], append=True)
    home.go_on()
    assert home.said() == sorted([
        ("u-1", "question 1", first), ("a-2", "answer 2", first),
        ("u-3", "question 3", second)])
    assert home.kept() == []


def _title(conn, session, path, title):
    conn.execute("INSERT INTO conversation_ai_titles(session_id, ai_title, "
                 "source_path, byte_offset) VALUES (?, ?, ?, 9)",
                 (session, title, str(path)))


def test_what_the_window_lets_go(installation, monkeypatch):
    """The user keeps conversations for 90 days: the update brings one back
    that was over and keeps it for good, or takes one, or its name, away that
    was not."""
    import _cctally_config
    import _cctally_transcript_lifecycle as lifecycle
    import _lib_transcript_reader as reading
    home = installation
    soon = {"timestamp_utc": "2099-06-01T10:00:00.000Z"}
    over = home.write("over", [_prompt(1, cwd="/synthetic/over")], "s1")
    recent = home.write("recent", [_prompt(2, **soon)], "s2")
    # The rest of that conversation, which the index knows from its original.
    home.write("rest", [_prompt(3)], "s1")
    home.read_as_before("claude")
    with home.old_store() as conn:
        _title(conn, "s1", over, "the old one")
        _title(conn, "s2", recent, "the recent one")
    over.unlink()
    recent.unlink()
    monkeypatch.setattr(_cctally_config, "resolve_prune_retention_days",
                        lambda config: 90)
    home.migrate()
    assert home.said() == [("u-2", "question 2", home.login)]
    assert home.sources() == {"conversations-old-1.db": "removed"}
    with reading.open_reader("claude") as reader:
        assert reader.execute(
            "SELECT session_id, ai_title FROM conversation_ai_titles"
            ).fetchall() == [("s2", "the recent one")]
        # The costs still name its folder, so an export has to hide it.
        assert ("/synthetic/over",) in reader.execute(
            "SELECT w.value FROM main.scrub AS s JOIN main.word AS w "
            "ON w.id = s.dir_no").fetchall()
    assert [body.get("title") or body["row"]["uuid"]
            for _, _, body in home.kept()] == ["u-2", "the recent one"]
    # Later the other one is over as well.
    for year, left in ((2099, ["u-2", "the recent one"]), (2101, [])):
        for minute in range(5):
            lifecycle.retention_visit("claude", now=dt.datetime(
                year, 7, 1, 0, minute, tzinfo=dt.timezone.utc))
        assert [body.get("title") or body["row"]["uuid"]
                for _, _, body in home.kept()] == left
    assert home.said() == []


def _merged_copy(path, copy):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    shutil.copyfile(path, copy)


def test_an_older_version_that_ran_once_more(installation, migration):
    """Somebody went back to an older version for a while and removed the
    folder that kept it out: what only that one has read is lost, or what the
    first store had is there twice."""
    home = installation
    gone = [home.write("a", [_prompt(1)], "s1")]
    home.read_as_before("claude")
    path = migration.old_store_path()
    first = path.with_name("first-store")
    _merged_copy(path, first)
    gone += [home.write("a", [_answer(2)], "s1", append=True),
             home.write("b", [_prompt(3)], "s2")]
    home.read_as_before("claude")
    later = path.with_name("later-store")
    _merged_copy(path, later)
    for one in {*gone}:
        one.unlink()
    _remove(path)
    first.rename(path)
    home.migrate()
    assert [uuid for uuid, *_ in home.said()] == ["u-1"]
    path.rmdir()
    later.rename(path)
    assert migration.prepare_store().state == "ready"
    second = path.with_name("conversations-old-2.db")
    home.before[second.name] = _content(second)
    home.go_on()
    assert home.said() == sorted([
        ("u-1", "question 1", home.login), ("a-2", "answer 2", home.login),
        ("u-3", "question 3", home.login)])
    assert len(home.kept()) == 3
    assert home.sources() == dict.fromkeys(
        ["conversations-old-1.db", "conversations-old-2.db"], "removed")


def _remove(path):
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def test_a_store_that_a_recovery_had_put_away(installation, migration):
    """An older version had put a damaged store into quarantine: what is still
    readable in it is not shown, or `db prune` deletes it before it was."""
    import _cctally_retention
    home = installation
    gone = home.write("a", [_prompt(1), _answer(2)])
    home.read_as_before("claude")
    gone.unlink()
    path = migration.old_store_path()
    incident = path.parent / "quarantine" / "conversations.db-1"
    incident.mkdir(parents=True)
    _merged_copy(path, incident / path.name)
    _remove(path)
    migration.record_path().write_text(json.dumps({
        "schemaVersion": 1, "providers": ["claude"], "phase": "quarantined",
        "quarantineDir": str(incident)}))

    def protected():
        markers = _cctally_retention._read_control_markers(
            path.parent, sorted(os.listdir(path.parent)))
        return str(incident) in markers["pending_incidents"]

    assert migration.prepare_store().state == "ready"
    assert protected()
    home.go_on()
    assert [uuid for uuid, *_ in home.said()] == ["a-2", "u-1"]
    assert len(home.kept()) == 2
    # It is not ours to delete; from now on `db prune` may do it.
    assert (incident / path.name).exists() and not protected()


def test_a_split_of_the_stores_that_was_cut_short(installation, migration):
    """The older version was stopped while it moved the transcripts out of
    `cache.db`: only one of the two halves is taken over, or a row that is in
    both appears twice."""
    home = installation
    gone = home.write("a", [_prompt(1), _answer(2), _prompt(3)])
    home.read_as_before("claude")
    gone.unlink()
    path = migration.old_store_path()
    cache = path.with_name("cache.db")
    with contextlib.closing(sqlite3.connect(cache)) as conn:
        conn.execute("ATTACH DATABASE ? AS half", (str(path),))
        # As the step that splits them leaves it for the import.
        conn.execute("CREATE TABLE old_conversation_messages AS "
                     "SELECT * FROM half.conversation_messages")
        conn.execute("DELETE FROM half.conversation_messages "
                     "WHERE uuid = 'u-3'")
        conn.commit()
    home.migrate()
    assert [uuid for uuid, *_ in home.said()] == ["a-2", "u-1", "u-3"]
    assert len(home.kept()) == 3
    with contextlib.closing(sqlite3.connect(cache)) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema "
                                "WHERE name LIKE 'old_%'").fetchall()


def _forget_migration(conn, name):
    conn.execute("DELETE FROM schema_migrations WHERE name = ?", (name,))


@pytest.mark.parametrize("step", ["009 half way", "005 not run",
                                  "no account column"])
def test_a_store_whose_accounts_were_not_migrated(installation, step,
                                                  monkeypatch):
    """The update comes in the middle of an older one: everything old gets no
    account, or the one of today."""
    home = installation
    home.write("a", [_prompt(1), _answer(2)])
    home.read_as_before("claude")
    first = home.login
    import _cctally_core
    path = _cctally_core.CONVERSATIONS_DB_PATH
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM claude_conversation_account_stamps"
                     + (" WHERE byte_offset = 0" if "009" in step else ""))
        conn.execute("DELETE FROM cache_meta WHERE key = "
                     "'claude_account_stamp_coverage_complete'")
        _forget_migration(conn,
                          "009_conversation_title_staging_and_account_stamps")
        if "009" not in step:
            _forget_migration(conn, "005_conversation_account_dimension")
            conn.execute("UPDATE conversation_messages SET account_key = NULL")
        if step == "no account column":
            conn.execute("DROP INDEX idx_conv_messages_account_session")
            conn.execute("ALTER TABLE conversation_messages "
                         "DROP COLUMN account_key")
        conn.commit()
    import _cctally_transcript_migration as module
    monkeypatch.setattr(module, "_cutover_account", lambda: "at-the-cutover")
    home.sign_in("second")
    home.migrate()
    owner = first if "009" in step else "at-the-cutover"
    assert home.said() == sorted([
        ("u-1", "question 1", owner), ("a-2", "answer 2", owner)])


# --- Codex --------------------------------------------------------------------

def _rollout(home, events, **options):
    return write_codex_rollout(home.codex, events, native_id=NATIVE,
                               started=START, **options)


def test_a_rollout_that_was_rewritten_before_the_update(installation):
    """Codex archives a rollout and writes it anew, so that every record lies
    elsewhere: the whole conversation appears twice."""
    home = installation
    events = [_said(1), _said(2, "assistant"), _said(2, "assistant"),
              _said(3)]
    path = _rollout(home, events)
    home.read_as_before("codex")
    records = [json.loads(line) for line in path.read_text().splitlines()]
    path.unlink()
    archive = home.codex / "archived_sessions" / path.name
    archive.parent.mkdir()
    # Written anew: longer lines, and one record fewer than there was.
    del records[3]
    archive.write_text("".join(json.dumps(
        {"archived": True, **record}) + "\n" for record in records))
    home.migrate()
    texts = [text for _, text, _ in home.said("codex")]
    assert texts == ["words 1", "words 2", "words 2", "words 3"]
    # The second of the two equal ones is the one that is missing.
    assert [body["number"] for *_, body in home.kept()] == [2]


def test_a_rollout_that_is_gone(installation):
    """A rollout was deleted before the update, or lies under a Codex home
    that is not configured now: its text is lost."""
    home = installation
    path = _rollout(home, [
        _said(1), {"kind": "tool_call", "call_id": "c-1",
                   "search_tool": "shell\nls",
                   "timestamp_utc": "2026-06-01T10:00:02.000Z"}, _said(3)])
    home.read_as_before("codex")
    before = home.old_said()
    path.unlink()
    home.migrate()
    assert [text for _, text, _ in home.said("codex")] == before
    # A reader of raw lines, such as an export, gets them too.
    import _lib_transcript_reader as reading
    with reading.open_reader("codex") as reader:
        key, = reader.execute("SELECT key FROM conversation").fetchone()
        *_, last = reader.codex_indexed(key).ids
        assert b'"words 3"' in reader.codex_line(key, last)


# --- old schemas, and stores that something had happened to -------------------

GOLDENS = Path(__file__).parent / "fixtures" / "migrations" / "per-migration"


def _rows_of(path):
    """What an old schema holds, read without the product."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return (sorted((row[0], row[1], row[2] or "") for row in conn.execute(
            "SELECT source_path, byte_offset, text "
            "FROM conversation_messages")), sorted(conn.execute(
                "SELECT source_path, line_offset, payload_json "
                "FROM codex_conversation_events")))


@pytest.mark.parametrize("golden,schema", [
    (old.OLD_STORES / "before-005.sqlite", "conversations.db"),
    (old.OLD_STORES / "before-006.sqlite", "conversations.db"),
    (old.OLD_STORES / "before-009.sqlite", "conversations.db"),
    (old.OLD_STORES / "before-011.sqlite", "conversations.db"),
    (GOLDENS / "025_codex_conversation_normalization/pre.sqlite", "cache.db"),
    (GOLDENS / "028_split_conversation_store/pre.sqlite", "cache.db"),
])
def test_every_schema_that_an_old_store_can_have(installation, migration,
                                                 monkeypatch, golden, schema):
    """Somebody skipped several versions: the update finds a column missing,
    and the only copies are not taken over."""
    home = installation
    monkeypatch.setattr(migration, "_cutover_account", lambda: None)
    folder = migration.old_store_path().parent
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(golden, folder / schema)
    messages, events = _rows_of(golden)
    assert messages or events
    home.migrate()
    kept = home.kept()
    assert sorted((path, offset, body["row"]["text"])
                  for path, offset, body in kept if "row" in body) == messages
    assert sorted((path, offset, body["line"])
                  for path, offset, body in kept if "line" in body) == events
    import _lib_transcript_kept as store
    with contextlib.closing(store.open_kept(mode="rw")) as conn:
        assert migration.describe_old_sources(conn) == []
    with contextlib.closing(sqlite3.connect(folder / "cache.db")) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema "
                                "WHERE name LIKE 'old_%'").fetchall()


def test_an_old_rebuild_that_was_cut_short(installation):
    """The older version had begun to read everything again and had removed
    its rows: what it knew about their accounts is lost with them."""
    home = installation
    home.write("a", [_prompt(1), _answer(2)])
    home.write("b", [_prompt(3), _answer(4)], "s2")
    home.read_as_before("claude")
    first = home.login
    with home.old_store() as conn:
        _drop_rows(conn, "u-1", "a-2", "u-3")
        conn.execute("UPDATE conversation_source_files SET "
                     "last_byte_offset = 0 WHERE path LIKE '%/a.jsonl'")
        conn.execute("INSERT INTO cache_meta VALUES "
                     "('conversation_rebuild_claude_pending', '1')")
    home.sign_in("second")
    home.migrate()
    assert {account for *_, account in home.said()} == {first}
    assert len(home.said()) == 4 and not home.kept()


def _break(path, page):
    """Overwrite a page, as a bad disk does."""
    data = bytearray(path.read_bytes())
    data[(page - 1) * 4096:page * 4096] = b"\xaa" * 4096
    path.write_bytes(data)


def _page_with(path, needle):
    at = path.read_bytes().find(needle)
    assert at > 0
    return at // 4096 + 1


def _root_page(path, index):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT rootpage FROM sqlite_schema "
                            "WHERE name = ?", (index,)).fetchone()[0]


def _last_leaf(path, index):
    """The page with the greatest entries of an index that has several."""
    page = path.read_bytes()[(_root_page(path, index) - 1) * 4096:]
    assert page[0] == 2
    return int.from_bytes(page[8:12], "big")


@pytest.mark.parametrize("provider,where,dropped", [
    ("claude", "row", ()),
    ("claude", "row", ("idx_conv_session_ts",)),
    ("claude", "row", ("idx_conv_session_ts", "idx_conv_session_uuid")),
    ("claude", "idx_conv_session_ts", ()),
    ("claude", "idx_conv_session_uuid", ()),
    ("codex", "row", ()),
    ("codex", "sqlite_autoindex_codex_conversation_events_1", ()),
])
def test_a_damaged_old_store(installation, migration, monkeypatch, provider,
                             where, dropped):
    """One page of the old store is broken: the new index is taken for the
    broken one and filled for ever, the rest of the old store is dropped, or
    the file goes that somebody could still repair."""
    import _cctally_config
    import _cctally_transcript_lifecycle as lifecycle
    import _lib_transcript_kept as kept
    import _lib_transcript_store as store  # noqa: F811
    monkeypatch.setattr(_cctally_config, "resolve_prune_retention_days",
                        lambda config: 9999)
    # What has its number already is not kept again under another one.
    monkeypatch.setattr(migration, "_STEP_ROWS", 7)
    home = installation
    words = [f"mark-{n} " + "x" * 1500 for n in range(1, 50)]
    if provider == "claude":
        gone = home.write("gone", [
            *(_prompt(n, text=text) for n, text in enumerate(words, 1)),
            {"ai_title": "A name"}])
        home.write("here", [_prompt(55)], "s2")
    else:
        gone = _rollout(home, [_said(1, text="twice"), _said(1, text="twice"),
                               *(_said(n, text=text)
                                 for n, text in enumerate(words, 2))])
    home.read_as_before(provider)
    gone.unlink()
    path = migration.old_store_path()
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        conn.execute("DROP TABLE conversation_fts")
        conn.execute("DROP TABLE codex_conversation_messages")
        for name in dropped:
            conn.execute(f"DROP INDEX {name}")
        conn.commit()
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    _break(path, _page_with(path, b"mark-15 ") if where == "row"
           else _root_page(path, where) if provider == "claude"
           else _last_leaf(path, where))
    home.sign_in("second")
    assert migration.prepare_store().state == "ready"
    home.go_on()
    said = [text for _, text, _ in home.said(provider)
            if text.startswith("mark-")]
    if where == "row":
        # The rows of that page, and hardly more.
        assert 40 <= len(said) < len(words)
        assert not any(text.startswith("mark-15 ") for text in said)
    else:
        assert sorted(said) == sorted(words)
    if provider == "claude":
        with contextlib.closing(store.connect(
                store.serving_index("claude").path, "ro")) as conn:
            assert conn.execute("SELECT session_id, ai_title FROM "
                                "conversation_ai_titles").fetchall() == [
                                    ("s1", "A name")]
    assert home.sources() == {"conversations-old-1.db": "imported"}
    assert (path.parent / "conversations-old-1.db").exists()
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        found, = migration.describe_old_sources(conn)
    assert found["unreadable"] >= 1 and "malformed" in found["reason"]
    assert not lifecycle._times_damaged(provider)


@pytest.fixture
def old_store_stays(migration, monkeypatch):
    """Nothing removes the old store until the test asks for it."""
    with monkeypatch.context() as patch:
        remove = migration.remove_old_sources
        patch.setattr(migration, "remove_old_sources",
                      lambda *args, **options: False)
        yield remove


def test_an_old_store_with_many_copies_goes_after_some_visits(
        installation, old_store_stays, monkeypatch):
    """Reading the copies back takes longer than one visit: every visit reads
    all of them again, and the old store stays on the disk for good."""
    import _lib_transcript_kept as kept
    home = installation
    for number in range(1, 5):
        home.write(f"gone-{number}", [_prompt(number)], f"s{number}")
    home.read_as_before("claude")
    for path in home.projects.rglob("gone-*.jsonl"):
        path.unlink()
    home.migrate()
    seen, read = [], kept.read_copy
    monkeypatch.setattr(kept, "read_copy", lambda conn, number, *args, **more: (
        seen.append(number), read(conn, number, *args, **more))[1])
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        for visit in range(1, 10):
            if old_store_stays(conn, stop=lambda: len(seen) >= visit):
                break
    assert home.sources() == {"conversations-old-1.db": "removed"}
    assert len(seen) == len(set(seen)) == 4


def test_no_old_store_goes_beside_a_damaged_kept_store(
        installation, old_store_stays):
    """The damaged file may hold copies that only the old store has as well."""
    import _lib_transcript_kept as kept
    home = installation
    home.write("a", [_prompt(1)])
    home.read_as_before("claude")
    home.migrate()
    aside = kept.kept_path().with_name("transcripts-kept-damaged-1.db")
    aside.write_bytes(b"\xaa" * 8192)
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        assert not old_store_stays(conn, stop=lambda: False)
        aside.unlink()
        assert old_store_stays(conn, stop=lambda: False)


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_damaged_copy_costs_only_itself(installation, migration, provider,
                                          capsys):
    """One chunk of the kept store no longer has its bytes: no index of the
    provider is ever built again, nothing expires, and `cache-sync` ends in a
    traceback."""
    import _cctally_cache as cache
    import _cctally_transcript_lifecycle as lifecycle
    import _lib_transcript_kept as kept
    import _lib_transcript_reader as reading
    home = installation
    gone = (home.write("gone", [_prompt(1)]) if provider == "claude"
            else _rollout(home, [_said(1)]))
    home.write("here", [_prompt(3)], "s2")
    home.read_as_before(provider)
    data = gone.read_bytes()
    gone.unlink()
    home.migrate()
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        conn.execute("UPDATE copy_chunk SET data = zeroblob(length(data))")
    with reading.open_reader(provider) as reader:
        number, = reader.execute(
            "SELECT r.id FROM record r JOIN file f ON f.id = r.file_id "
            "WHERE f.kept_source != 0 ORDER BY r.id DESC").fetchone()
        assert reader.records([number])[number] == (
            "unavailable", "copy_damaged")

    capsys.readouterr()
    assert cache._sync_transcript_index(provider, rebuild=True)
    assert "1 kept copy" in capsys.readouterr().err
    # The original is back: the copy is not needed, and not deleted either.
    gone.write_bytes(data)
    for _ in range(3):
        result = lifecycle.owner_pass(provider)
        assert result.state is None and result.retention is not None
    assert any("1" in text for _, text, _ in home.said(provider))
    with contextlib.closing(kept.open_kept(mode="rw")) as conn:
        assert len(list(kept.kept_sources(conn, provider))) == 1


def test_a_damaged_kept_store(installation):
    """The file with the accounts breaks during the migration: old records
    get the login of today."""
    home = installation
    gone = home.write("gone", [_prompt(1)])
    home.write("here", [_prompt(2), _answer(3)], "s2")
    home.read_as_before("claude")
    first = home.login
    gone.unlink()
    home.sign_in("second")
    import _cctally_transcript_migration as module
    import _lib_transcript_kept as kept
    keep = module.remove_old_sources
    module.remove_old_sources = lambda *args, **options: False
    try:
        home.migrate()
    finally:
        module.remove_old_sources = keep
    kept.kept_path().write_bytes(b"\xaa" * 8192)
    home.go_on()
    assert {uuid: account for uuid, _, account in home.said()} == {
        "u-1": first, "u-2": first, "a-3": first}


def test_a_rollout_without_a_decoder(installation, monkeypatch):
    """Without zstd the old store holds the only readable copy of a compressed
    rollout: the update deletes it."""
    import _lib_codex_rollout_container as rc
    home = installation
    path = _rollout(home, [_said(1), _said(2)])
    home.read_as_before("codex")
    compress_in_place(path)
    with monkeypatch.context() as patch:
        patch.setattr(rc, "resolve_zstd_backend", lambda: rc.UNAVAILABLE)
        home.migrate()
        assert [text for _, text, _ in home.said("codex")] == [
            "words 1", "words 2"]
        assert home.kept()
    home.go_on()
    assert [text for _, text, _ in home.said("codex")] == [
        "words 1", "words 2"]
    assert home.kept() == []


# --- a stop, and a full disk ---------------------------------------------------

@pytest.mark.parametrize("point,nth", [
    ("evidence", 1), ("copy", 1), ("takeover", 2), ("removing", 2)])
def test_a_stop_in_the_middle_of_the_takeover(
        installation, migration, monkeypatch, tmp_path, point, nth):
    """A power cut during the migration: messages are missing or there twice,
    or the old store goes before its last row was kept."""
    home = installation
    gone = home.write("gone", [_prompt(n) for n in range(1, 12)])
    home.write("here", [_prompt(40), _answer(41)], "s2")
    rollout = _rollout(home, [_said(n) for n in range(1, 12)])
    home.read_as_before()
    first = home.login
    gone.unlink()
    rollout.unlink()
    home.sign_in("second")
    monkeypatch.setattr(migration, "_STEP_ROWS", 3)
    _killed(home.go_on, sys.modules["_cctally_transcript_index"], point, nth)
    home.go_on()
    assert home.said() == sorted([
        *((f"u-{n}", f"question {n}", first) for n in (*range(1, 12), 40)),
        ("a-41", "answer 41", first)], key=repr)
    assert [text for _, text, _ in home.said("codex")] == [
        f"words {n}" for n in sorted(range(1, 12))]
    assert len(home.kept()) == len({row[:2] for row in home.kept()}) == 23
    assert home.sources() == {"conversations-old-1.db": "removed"}
    assert not list(migration.old_store_path().parent.glob(
        "conversations-old-*"))


def test_a_full_disk_stops_the_migration_and_loses_nothing(
        installation, migration, monkeypatch):
    """There is no room for the copies: the old store goes all the same, or
    the update fails and never goes on."""
    import _cctally_transcript_lifecycle as lifecycle
    import _lib_transcript_kept as kept
    home = installation
    gone = home.write("gone", [_prompt(1), _answer(2)])
    home.read_as_before("claude")
    gone.unlink()

    def full(*args, **options):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(kept, "put_copy", full)
        result = lifecycle.owner_pass("claude")
        assert result.fill.outcome == "disk_full" and not result.more
    assert (migration.old_store_path().parent
            / "conversations-old-1.db").exists()
    home.go_on()
    assert [uuid for uuid, *_ in home.said()] == ["a-2", "u-1"]
    assert home.sources() == {"conversations-old-1.db": "removed"}


def test_the_old_store_is_shown_as_being_read(installation, migration,
                                              monkeypatch):
    """The dashboard of the version before still runs: the viewer says that
    there is no conversation at all."""
    import _cctally_transcript_lifecycle as lifecycle
    home = installation
    home.write("a", [_prompt(1)])
    home.read_as_before("claude")
    monkeypatch.setattr(migration, "prepare_store",
                        lambda: migration.PrepareResult("waiting", "open"))
    result = lifecycle.owner_pass("claude")
    assert result.state == "old_store" and not result.more
    assert lifecycle.run_fill(
        "claude", reason="rebuild").outcome == "old_store"


def test_the_log_of_the_accounting_takes_no_room_beside_the_old_store(
        installation, migration, monkeypatch):
    """On a nearly full disk the update stops for want of room, because one
    burst of new lines left the log of cache.db at its largest size."""
    import _cctally_core
    import _cctally_transcript_index as index
    import _cctally_transcript_lifecycle as lifecycle
    home = installation
    home.write("a", [_prompt(1), _answer(2)])
    home.read_as_before()
    log = Path(f"{_cctally_core.CACHE_DB_PATH}-wal")
    sizes = {}

    def look(point):
        if point in ("batch", "turn-index"):
            sizes.setdefault(point, log.stat().st_size)

    monkeypatch.setattr(index, "_reached", look)
    with contextlib.closing(home.ns["open_cache_db"]()) as conn:
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.execute("INSERT INTO cache_meta(key, value) VALUES ('fill', ?)",
                     ("x" * (2 * lifecycle._ROOM_LOG_BYTES),))
        conn.commit()
        home.migrate()
    assert home.sources() == {"conversations-old-1.db": "removed"}
    assert sizes["batch"] > lifecycle._ROOM_LOG_BYTES > sizes["turn-index"]


def test_the_last_index_waits_for_the_room_of_the_old_store(
        installation, migration, monkeypatch):
    """On a nearly full disk the update stops for want of room, although tens
    of gigabytes go at its end; or a corrected cost is not shown meanwhile."""
    import _cctally_cache as cache
    import _cctally_transcript_lifecycle as lifecycle
    import _lib_transcript_store as store  # noqa: F811
    home = installation
    home.write("a", [_prompt(1), _answer(2)])
    home.read_as_before()

    def look(sql):
        with contextlib.closing(store.connect(
                store.serving_index("claude").path, "ro")) as conn:
            return conn.execute(sql).fetchone()[0]

    def has_index():
        return look("SELECT COUNT(*) FROM sqlite_schema "
                    "WHERE name = 'idx_record_turn_key'") == 1

    def cost():
        return look("SELECT cost_usd FROM conversation")

    def correct():
        with contextlib.closing(home.ns["open_cache_db"]()) as conn:
            conn.execute("UPDATE session_entries SET output_tokens = "
                         "output_tokens * 2, mutation_seq = ?",
                         (cache._bump_mutation_seq(conn),))
            conn.commit()

    while "claude" not in (store.read_pointer() or {}):
        assert lifecycle.owner_pass("claude").state is None
    first = cost()
    correct()
    assert lifecycle.owner_pass("claude").state is None
    second = cost()
    assert not has_index() and second > first > 0

    home.go_on()
    assert home.sources() == {"conversations-old-1.db": "removed"}
    assert has_index()
    correct()
    assert lifecycle.owner_pass("claude").state is None
    assert cost() > second


def test_the_share_done_counts_the_old_store_too(installation, migration,
                                                 monkeypatch):
    """The viewer says 100 % for minutes while the update still copies what
    only the old store has, and the user takes it for a hang."""
    import _cctally_transcript_index as index
    import _lib_transcript_reader as reading
    home = installation
    gone = home.write("gone", [_prompt(1), _answer(2)], "s1")
    home.write("cut", [_prompt(3), _answer(4)], "s2")
    home.write("here", [_prompt(5)], "s3")
    home.read_as_before("claude")
    gone.unlink()
    home.write("cut", [_prompt(3)], "s2")
    monkeypatch.setattr(migration, "_STEP_ROWS", 1)
    shown = []

    def look(point):
        if point in ("evidence", "takeover"):
            with reading.open_reader("claude") as reader:
                reader.execute("SELECT 1", ())
                if reader.indexing is not None:    # Else it is Codex's turn.
                    shown.append(reader.indexing)

    monkeypatch.setattr(index, "_reached", look)
    home.migrate()
    assert shown == sorted(shown) and len(set(shown)) > 2
    assert 0 < shown[0] and shown[-1] < 1
    with reading.open_reader("claude") as reader:
        reader.execute("SELECT 1", ())
        assert reader.indexing is None


def test_an_old_store_that_was_moved_to_another_disk_still_goes(
        installation, migration, monkeypatch, tmp_path):
    """`cctally data-dir move` during the update: the old store, tens of
    gigabytes, stays in the new folder for good."""
    home = installation
    home.write("a", [_prompt(1)])
    home.read_as_before("claude")
    remove = migration._remove_family

    def moved(kept, source):
        before = source.path.stat().st_ino
        shutil.copy2(source.path, tmp_path / "copy")
        os.replace(tmp_path / "copy", source.path)
        assert source.path.stat().st_ino != before
        return remove(kept, source)

    monkeypatch.setattr(migration, "_remove_family", moved)
    home.migrate()
    assert home.sources() == {"conversations-old-1.db": "removed"}
