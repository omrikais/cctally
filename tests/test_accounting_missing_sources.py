"""#945 S7: what cctally counted stays counted, whatever happens to the file.

Each case compares the exact totals per account and model before and after.
Every transcript, session, account and identifier here is synthetic.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import pathlib
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO / "bin", REPO / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402
from _codex_zstd_fixtures import (compress_in_place,  # noqa: E402
                                  conversation_records, write_rollout,
                                  zstd_bytes)
from test_codex_bounded_ingest import _auth_json  # noqa: E402
from test_codex_bounded_ingest import _expected_key as codex_key  # noqa: E402
import _lib_accounts as accts  # noqa: E402

HOUR = dt.timedelta(hours=1)
RED = "11111111-1111-4111-8111-111111111111"
BLUE = "22222222-2222-4222-8222-222222222222"
OPUS, HAIKU = "claude-opus-4-7", "claude-haiku-4-5"


# --- Claude ------------------------------------------------------------------

def turn(number, *, out=10, model=OPUS, ids=True, session="s1", cache=0,
         hour=0, speed=None):
    """One assistant record; ``ids=False`` leaves out what identifies it."""
    usage = {"input_tokens": 3, "output_tokens": out,
             "cache_read_input_tokens": 5, "cache_creation_input_tokens": cache}
    if hour:
        usage["cache_creation"] = {"ephemeral_1h_input_tokens": hour,
                                   "ephemeral_5m_input_tokens": cache - hour}
    if speed:
        usage["speed"] = speed
    record = {
        "type": "assistant", "sessionId": session, "uuid": f"u-{number}",
        "cwd": "/synthetic", "timestamp": f"2026-07-20T10:{number:02d}:00.000Z",
        "message": {"model": model, "role": "assistant", "usage": usage,
                    "content": [{"type": "text", "text": f"words {number}"}]}}
    if ids:
        record["requestId"] = f"r-{number}"
        record["message"]["id"] = f"m-{number}"
    return json.dumps(record) + "\n"


class Claude:
    """A Claude folder and the installation that counts it."""

    def __init__(self, base, monkeypatch):
        self.monkeypatch = monkeypatch
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, base)
        monkeypatch.setenv("CODEX_HOME", str(base / "no-codex"))
        monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                            lambda command: True)
        import _cctally_cache as cache
        import _cctally_core as core
        self.cache, self.core = cache, core
        self.projects = base / ".claude" / "projects"
        self.projects.mkdir(parents=True, exist_ok=True)
        self.conn = self.ns["open_cache_db"]()
        self.login(RED)

    def reopen(self):
        self.conn.close()
        self.conn = self.ns["open_cache_db"]()

    def login(self, who):
        self.core.CLAUDE_JSON_PATH.write_text(json.dumps({"oauthAccount": {
            "accountUuid": who, "emailAddress": f"{who[:4]}@example.com",
            "organizationUuid": "org-1", "plan": "max"}}))
        self.core._ACTIVE_CLAUDE_ACCOUNT_CACHE.clear()
        self.core._ACTIVE_CLAUDE_ACCOUNT_CACHE.update(
            {"sig": None, "identity": None})

    def path(self, name, folder="-p"):
        path = self.projects / folder / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def write(self, name, *lines, folder="-p"):
        path = self.path(name, folder)
        path.write_text("".join(lines))
        return path

    def sync(self, **options):
        return self.cache.sync_cache(self.conn, **options)

    def rebuild(self):
        return self.sync(rebuild=True)

    def index(self):
        """Read the transcripts into the index, as every pass does."""
        import _cctally_transcript_lifecycle as lifecycle
        self.monkeypatch.setattr(lifecycle, "_DRAIN_SECONDS", 0)
        return lifecycle.owner_pass("claude")

    def tick(self):
        """What a running dashboard does about missing files."""
        import _cctally_dashboard as dashboard
        dashboard._dashboard_self_heal_orphans(skip_sync=False)

    def totals(self):
        return totals(self.conn.execute(
            "SELECT account_key, model, input_tokens, output_tokens, "
            "cache_create_tokens, cache_read_tokens, cache_create_1h_tokens "
            "FROM session_entries"))

    def turns(self):
        return sorted(self.conn.execute(
            "SELECT msg_id, output_tokens FROM session_entries"), key=repr)

    def states(self):
        return {pathlib.Path(path).name: (state, reason) for
                path, state, reason in self.conn.execute(
                    "SELECT path, state, reason FROM transcript_source_state "
                    "WHERE provider = 'claude'")}

    def complete(self):
        """Whether the incremental scan of the dashboard stays covered."""
        return self.conn.execute(
            "SELECT 1 FROM cache_meta WHERE key = 'claude_ingest_walk_complete'"
        ).fetchone() is not None


def totals(rows):
    """Turns and tokens per account and model. Costs follow from them."""
    out = {}
    for account, model, *tokens in rows:
        key = account, model
        sums = out.setdefault(key, [0] * (len(tokens) + 1))
        sums[0] += 1
        for at, value in enumerate(tokens, 1):
            sums[at] += value or 0
    return out


@pytest.fixture
def claude(tmp_path, monkeypatch):
    world = Claude(pathlib.Path(os.path.realpath(tmp_path)), monkeypatch)
    yield world
    world.conn.close()


@pytest.fixture
def two_accounts(claude):
    """Two files under one login, a third under another; a turn without ids
    and one-hour cache writes among them."""
    claude.write("a", turn(1), turn(2, model=HAIKU, cache=9, hour=4))
    claude.write("b", turn(3, out=70), turn(4, ids=False), folder="-q")
    claude.sync()
    claude.login(BLUE)
    claude.write("c", turn(5, out=30), turn(6, ids=False, out=8))
    claude.sync()
    assert len({account for account, _model in claude.totals()}) == 2
    return claude


def _gone(world):
    world.path("b", "-q").unlink()


def _folder_removed(world):
    world.path("b", "-q").unlink()
    world.path("b", "-q").parent.rmdir()


def _unreadable(world):
    world.path("b", "-q").parent.chmod(0)


def _all_gone(world):
    world.projects.rename(world.projects.with_name("elsewhere"))


@pytest.mark.parametrize("missing", [
    _gone, _folder_removed, _unreadable, _all_gone])
def test_claude_costs_outlive_their_file(two_accounts, missing):
    """A user deletes a transcript or its project folder, or its disk is not
    there: the dashboard, a sync and ``--rebuild`` each took the cost of its
    turns out of every report."""
    before = two_accounts.totals()
    missing(two_accounts)
    try:
        for step in (two_accounts.sync, two_accounts.tick,
                     two_accounts.rebuild, two_accounts.tick,
                     two_accounts.sync):
            step()
            assert two_accounts.totals() == before, step.__name__
    finally:
        folder = two_accounts.projects / "-q"
        if folder.exists():
            folder.chmod(0o700)


def test_a_missing_claude_file_does_not_stop_the_incremental_scan(claude):
    """One deleted transcript made every later sync of the dashboard a walk
    over all files."""
    claude.write("a", turn(1))
    claude.write("b", turn(2))
    claude.sync()
    claude.path("b").unlink()
    claude.sync()
    assert claude.states()["b.jsonl"][0] in ("missing_pending", "unavailable")
    assert claude.complete()
    assert claude.sync().full_walk_complete


def test_a_moved_claude_file_is_counted_once(two_accounts):
    """A renamed project folder: its turns without ids counted twice, or
    under the login of the day."""
    before = two_accounts.totals()
    two_accounts.login(BLUE)
    folder = two_accounts.path("b", "-q").parent
    folder.rename(folder.with_name("-renamed"))
    for step in (two_accounts.sync, two_accounts.tick, two_accounts.rebuild,
                 two_accounts.sync):
        step()
        assert two_accounts.totals() == before, step.__name__


def test_a_claude_file_that_returns_goes_on(two_accounts):
    """A file restored from a backup was counted again, or its new turns
    were not counted at all."""
    before = two_accounts.totals()
    path = two_accounts.path("b", "-q")
    kept = path.read_text()
    path.unlink()
    two_accounts.sync()
    two_accounts.tick()
    assert "b.jsonl" in two_accounts.states()
    path.write_text(kept)
    two_accounts.sync()
    assert two_accounts.totals() == before
    assert two_accounts.states() == {}
    with path.open("a") as stream:
        stream.write(turn(9, out=1))
    two_accounts.sync()
    assert (9 + 1, 1) in [(int(name[2:]) + 1, out) for name, out
                          in two_accounts.turns() if name == "m-9"]
    assert sum(sums[0] for sums in two_accounts.totals().values()) == 7


@pytest.mark.parametrize("read_again", ["shortened", "rebuild"])
def test_the_final_record_of_a_turn_was_in_a_deleted_file(claude, read_again):
    """A resumed session leaves the unfinished record of a turn in the first
    file and the final one in the second. With the second gone, reading the
    first again put the small number back."""
    first = claude.write("a", turn(1, out=2), turn(2), turn(3, ids=False))
    second = claude.write("b", turn(1, out=900))
    claude.sync()
    before = claude.totals()
    second.unlink()
    claude.sync()
    if read_again == "rebuild":
        claude.rebuild()
        assert claude.totals() == before
        return
    first.write_text(turn(1, out=2))
    claude.sync()
    # The turn without ids is replaced with its file; the others were spent.
    assert claude.turns() == [("m-1", 900), ("m-2", 10)]


def test_a_shortened_claude_file_leaves_the_others_alone(two_accounts):
    """One cut transcript made cctally delete and read again everything it
    had counted, and the turns of missing files were lost with it."""
    _gone(two_accounts)
    before = two_accounts.totals()
    two_accounts.write("a", turn(1))
    others = ("SELECT id, source_path, line_offset FROM session_entries "
              "WHERE source_path NOT LIKE '%/a.jsonl' ORDER BY id")
    untouched = two_accounts.conn.execute(others).fetchall()
    two_accounts.sync()
    assert two_accounts.totals() == before
    assert two_accounts.conn.execute(others).fetchall() == untouched


@pytest.mark.parametrize("left", [[1], [2], []])
def test_a_shortened_claude_file_goes_on(claude, left):
    """The turn cut off kept its place in the file, so the next one written
    there was never counted, and the file failed in every later sync."""
    claude.write("a", turn(1), turn(2))
    claude.sync()
    claude.write("a", *(turn(number) for number in left))
    claude.sync()
    claude.write("a", *(turn(number) for number in left), turn(3), turn(4))
    assert claude.sync().files_failed == 0
    assert claude.turns() == [(f"m-{n}", 10) for n in (1, 2, 3, 4)]
    claude.rebuild()
    assert claude.turns() == [(f"m-{n}", 10) for n in (1, 2, 3, 4)]


def test_a_rebuild_enriches_and_keeps_the_first_login(claude):
    """``--rebuild`` moved old turns to today's login, or did not add the
    one-hour cache tokens an older version had not stored."""
    claude.write("a", turn(1, cache=9, hour=4, speed="fast"))
    claude.sync()
    before = claude.totals()
    claude.conn.execute("UPDATE session_entries SET speed = NULL, "
                        "cache_create_1h_tokens = NULL")
    claude.conn.commit()
    revision = claude.cache._read_claude_accounting_generation(claude.conn)
    claude.login(BLUE)
    claude.rebuild()
    assert claude.totals() == before
    assert claude.conn.execute(
        "SELECT speed FROM session_entries").fetchone() == ("fast",)
    # Rollups and milestones follow this value.
    assert claude.cache._read_claude_accounting_generation(
        claude.conn) != revision


def test_a_claude_rebuild_stopped_half_way(two_accounts):
    """Ctrl-C during ``--rebuild`` left every report with a part of the
    costs until somebody ran it again."""
    before = two_accounts.totals()
    _gone(two_accounts)

    def stop(_stats):
        raise KeyboardInterrupt

    with two_accounts.monkeypatch.context() as patch:
        patch.setattr(two_accounts.cache, "CLAUDE_ACCOUNTING_BATCH_FILES", 1)
        with pytest.raises(KeyboardInterrupt):
            two_accounts.sync(rebuild=True, progress=stop)
    two_accounts.reopen()
    assert two_accounts.totals() == before
    two_accounts.sync()
    assert two_accounts.totals() == before
    assert two_accounts.complete()


def test_a_changed_claude_line_replaces_its_turn_without_ids(claude):
    """A turn that nothing identifies stayed beside its replacement."""
    claude.write("a", turn(1, ids=False, out=10), turn(2, ids=False, out=20))
    claude.sync()
    claude.write("a", turn(2, ids=False, out=20))
    claude.sync()
    assert [out for _none, out in claude.turns()] == [20]
    claude.write("a", turn(3, out=1), turn(2, ids=False, out=20))
    claude.sync()
    assert sorted(out for _id, out in claude.turns()) == [1, 20]


# --- the second look ---------------------------------------------------------

def _observe(world, now, provider="claude"):
    return world.cache.observe_sources(world.conn, provider, now=now)


def test_two_observations_without_a_file_event(claude, monkeypatch):
    """A deleted conversation offered text for ever that is nowhere, because
    no later file event brought the second look."""
    claude.write("a", turn(1))
    claude.write("b", turn(2))
    claude.sync()
    claude.index()
    before = claude.totals()
    claude.path("b").unlink()
    now = dt.datetime.now(dt.timezone.utc)
    assert _observe(claude, now).changed == 1
    assert claude.states() == {"b.jsonl": ("missing_pending", "missing")}
    assert _observe(claude, now + 23 * HOUR).changed == 0
    assert _observe(claude, now + 25 * HOUR).changed == 1
    assert claude.states() == {"b.jsonl": ("deleted", None)}
    claude.sync()
    claude.rebuild()
    assert claude.totals() == before
    # The index follows the table.
    claude.index()
    import _lib_transcript_store as store
    ref = store.serving_index("claude")
    with contextlib.closing(store.open_index(ref, mode="ro")) as conn:
        assert conn.execute(
            "SELECT source_state FROM file WHERE path LIKE '%b.jsonl'"
        ).fetchone() == ("deleted",)


def test_a_look_at_a_moved_file_keeps_no_writer_out(claude, monkeypatch):
    """A renamed project folder with gigabytes in it: no cost is recorded
    while every byte of it is read for the proof that it is the same."""
    import fcntl
    import _lib_transcript_sources as sources
    path = claude.write("a", turn(1))
    claude.sync()
    claude.index()
    (claude.projects / "-q").mkdir()
    path.rename(claude.projects / "-q" / path.name)
    free, prove = [], sources._proven_tail

    def proving(*args, **options):
        with open(claude.core.CACHE_LOCK_PATH, "a") as writer:
            try:
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                free.append(False)
            else:
                free.append(True)
        return prove(*args, **options)

    monkeypatch.setattr(sources, "_proven_tail", proving)
    now = dt.datetime.now(dt.timezone.utc)
    seen = claude.cache.observe_sources(
        claude.conn, "claude", now=now, paths=[str(path)])
    assert free == [True]
    assert seen.found[str(path)].path.endswith("-q/a.jsonl")
    # It grows between the proof and the lock: nothing is decided now.
    def growing(*args, **options):
        found = prove(*args, **options)
        with open(claude.projects / "-q" / path.name, "a") as stream:
            stream.write(turn(2))
        return found

    monkeypatch.setattr(sources, "_proven_tail", growing)
    seen = claude.cache.observe_sources(
        claude.conn, "claude", now=now, paths=[str(path)])
    assert (seen.found, seen.changed) == ({}, 0)


def test_an_unmounted_volume_is_never_a_deletion(claude, monkeypatch):
    """A project folder on a disk that is not mounted counted as deleted
    after a day."""
    import _lib_transcript_sources as sources
    claude.write("a", turn(1))
    inside = claude.write("b", turn(2), folder="-disk")
    claude.sync()
    real = sources.adapter
    mounted = {"now": True}

    def volumes(folder):
        on_disk = mounted["now"] and "/-disk" in folder
        return "volume-2" if on_disk else "volume-1"

    monkeypatch.setattr(sources, "adapter", lambda provider, **options: real(
        provider, **{**options, "volumes": volumes}))
    claude.index()
    before = claude.totals()
    mounted["now"] = False
    inside.unlink()                       # the empty mount point stays
    now = dt.datetime.now(dt.timezone.utc)
    for hours in (0, 25, 24 * 40):
        _observe(claude, now + hours * HOUR)
        assert claude.states() == {
            "b.jsonl": ("unavailable", "volume_missing")}
    claude.rebuild()
    assert claude.totals() == before


# --- `cache-sync --prune-orphans` --------------------------------------------

@pytest.fixture
def pruning(claude):
    """A deleted file whose turns nothing else holds, and a survivor."""
    claude.write("keep", turn(1, session="s-keep"))
    claude.write("gone", turn(2, session="s-gone"),
                 turn(3, session="s-gone"))
    claude.sync()
    claude.index()
    return claude


def _prune(world):
    return world.cache._prune_orphaned_cache_entries(world.conn)


def test_prune_removes_what_every_gate_lets_through(pruning):
    """The user asked to remove the costs of deleted transcripts, and they
    stayed."""
    pruning.path("gone").unlink()
    pruning.sync()
    result = _prune(pruning)
    assert (result.pruned_files, result.pruned_entries) == (1, 2)
    assert pruning.turns() == [("m-1", 10)]
    assert pruning.states() == {}
    # The next one has nothing left to remove.
    assert _prune(pruning).pruned_files == 0


@pytest.mark.parametrize("gate", ["A", "B", "C", "C-unindexed"])
def test_prune_keeps_what_a_gate_stops(pruning, gate):
    """The prune took costs that a transcript on disk still accounts for."""
    before = pruning.totals()
    if gate == "A":            # the session goes on in another file
        pruning.write("next", turn(4, session="s-gone"))
        pruning.sync()
        before = pruning.totals()
    elif gate == "B":          # a stored turn is not among its records
        pruning.conn.execute(
            "INSERT INTO session_entries (source_path, line_offset, "
            "timestamp_utc, model, msg_id, req_id, input_tokens, "
            "output_tokens, cache_create_tokens, cache_read_tokens) VALUES "
            "(?, 99999, '2026-07-20T10:59:00+00:00', ?, 'm-x', 'r-x', 1, 1, "
            "0, 0)", (str(pruning.path("gone")), OPUS))
        pruning.conn.commit()
        before = pruning.totals()
    else:                      # a survivor holds the same turn
        text = (turn(3, session="s-other", out=1))
        pruning.write("copy", text)
        if gate == "C":
            pruning.sync()
            pruning.index()
        else:
            pruning.sync()
    pruning.path("gone").unlink()
    pruning.sync()
    result = _prune(pruning)
    assert (result.pruned_files, len(result.residual_paths)) == (0, 1)
    assert pruning.totals() == before


def test_prune_after_the_records_left_the_index(pruning):
    """Once a deletion was confirmed the prune could never decide, or it
    decided without the file's records."""
    pruning.path("gone").unlink()
    now = dt.datetime.now(dt.timezone.utc)
    _observe(pruning, now)
    _observe(pruning, now + 25 * HOUR)
    pruning.index()
    assert pruning.states() == {"gone.jsonl": ("deleted", None)}
    assert _prune(pruning).pruned_entries == 2


# --- Codex -------------------------------------------------------------------

THREAD = "019e0000-0000-7000-8000-0000000000{:02d}"


def _records(number, turns, *, model="gpt-5"):
    return conversation_records(turns, session_id=THREAD.format(number),
                                label=f"r{number}", model=model)


class Codex:
    """Codex homes and the installation that counts them."""

    def __init__(self, base, monkeypatch):
        self.monkeypatch, self.base = monkeypatch, base
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, base / "data")
        monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                            lambda command: True)
        import _cctally_cache as cache
        self.cache = cache
        self.conn = self.ns["open_cache_db"]()
        self.options = {}
        self.home = self.new_home("home-a")

    def new_home(self, name):
        home = self.base / name
        (home / "sessions").mkdir(parents=True)
        self.use(home)
        return home

    def use(self, *homes):
        self.home = homes[0]
        self.monkeypatch.setenv("CODEX_HOME", ",".join(map(str, homes)))

    def login(self, who, home=None):
        ((home or self.home) / "auth.json").write_text(
            _auth_json(f"acct-{who}", f"{who}@example.com"))

    def key(self, who):
        return codex_key(f"acct-{who}", f"{who}@example.com")

    def path(self, number, home=None):
        return ((home or self.home) / "sessions" / "2026" / "07" / "20"
                / f"rollout-2026-07-20T10-00-00-{THREAD.format(number)}.jsonl")

    def write(self, number, turns, **options):
        path = self.path(number)
        self.options[number] = options
        write_rollout(path, _records(number, turns, **options))
        return path

    def grow(self, number, turns):
        """Append turns, as Codex does."""
        path = self.path(number)
        whole = b"".join(json.dumps(record, separators=(",", ":")).encode()
                         + b"\n" for record in _records(
                             number, turns, **self.options[number]))
        done = path.stat().st_size
        assert whole.startswith(path.read_bytes())
        with path.open("ab") as stream:
            stream.write(whole[done:])

    def move_home(self, name):
        """`mv` of the whole home, and the setting follows."""
        target = self.base / name
        self.home.rename(target)
        self.use(target)
        return target

    def sync(self, **options):
        return self.cache.sync_codex_cache(self.conn, **options)

    def rebuild(self):
        return self.sync(rebuild=True)

    def drain(self):
        self.cache.run_codex_prune_drain(wait_for_requests=False)

    def totals(self):
        """What a report counts: the rows its scope does not withhold."""
        scope, _evidence = self.cache.resolve_codex_read_scope(
            self.conn, sync_stats=None, retained=None,
            now_monotonic=time.monotonic())
        return totals(
            row[2:] for row in self.conn.execute(
                "SELECT source_root_key, source_path, account_key, model, "
                "input_tokens, cached_input_tokens, output_tokens, "
                "reasoning_output_tokens, total_tokens "
                "FROM codex_session_entries")
            if not self.cache.codex_row_withheld(scope, row[0], row[1]))

    def count(self):
        """Turns per account."""
        out = {}
        for (account, _model), sums in self.totals().items():
            out[account] = out.get(account, 0) + sums[0]
        return out

    def paths(self):
        return {row[0] for row in self.conn.execute(
            "SELECT DISTINCT source_path FROM codex_session_entries")}


@pytest.fixture
def codex(tmp_path, monkeypatch):
    world = Codex(pathlib.Path(os.path.realpath(tmp_path)), monkeypatch)
    yield world
    world.conn.close()


@pytest.fixture
def two_logins(codex):
    codex.login("red")
    codex.write(1, 3)
    codex.write(2, 2, model="gpt-5-codex")
    codex.sync()
    codex.login("blue")
    codex.write(3, 4)
    codex.grow(2, 4)
    codex.sync()
    assert codex.count() == {codex.key("red"): 5, codex.key("blue"): 6}
    return codex


def _steps(world):
    return (world.sync, world.drain, world.rebuild, world.drain, world.sync)


@pytest.mark.parametrize("missing", ["file", "folder", "unreadable"])
def test_codex_costs_outlive_their_file(two_logins, missing):
    """A deleted or unreachable rollout: the drain, and ``--rebuild``, took
    its costs and its accounts out of every report."""
    before = two_logins.totals()
    path = two_logins.path(1)
    if missing == "file":
        path.unlink()
    elif missing == "folder":
        for number in (1, 2, 3):
            two_logins.path(number).unlink()
        path.parent.rmdir()
        two_logins.write(4, 1)
        two_logins.path(4).rename(
            two_logins.home / "sessions" / two_logins.path(4).name)
        two_logins.sync()
        before = two_logins.totals()
    else:
        two_logins.write(4, 1)
        other = two_logins.home / "sessions" / "2026" / "07" / "21"
        other.mkdir()
        two_logins.path(4).rename(other / two_logins.path(4).name)
        two_logins.sync()
        before = two_logins.totals()
        path.parent.chmod(0)
    try:
        for step in _steps(two_logins):
            step()
            assert two_logins.totals() == before, step.__name__
    finally:
        if path.parent.exists():
            path.parent.chmod(0o700)


def test_a_replay_from_zero_keeps_missing_rollouts(two_logins):
    """An update that reads every rollout again lost the costs of those that
    are gone."""
    before = two_logins.totals()
    two_logins.path(1).unlink()
    two_logins.conn.execute(
        "INSERT OR REPLACE INTO cache_meta VALUES (?, '{}')",
        (two_logins.cache.CODEX_REPLAY_FROM_ZERO_KEY,))
    two_logins.conn.commit()
    two_logins.sync()
    assert two_logins.totals() == before


def test_a_codex_rebuild_stopped_half_way(two_logins):
    """Ctrl-C during ``--rebuild`` left the reports without most of their
    Codex costs."""
    before = two_logins.totals()
    two_logins.path(1).unlink()
    real, calls = two_logins.cache._write_codex_file_batch, []

    def stop(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    with two_logins.monkeypatch.context() as patch:
        patch.setattr(two_logins.cache, "_write_codex_file_batch", stop)
        with pytest.raises(KeyboardInterrupt):
            two_logins.rebuild()
    two_logins.conn.close()
    two_logins.conn = two_logins.ns["open_cache_db"]()
    assert two_logins.totals() == before
    two_logins.sync()
    assert two_logins.totals() == before


def test_a_rollout_in_another_folder_is_counted_once(two_logins):
    """A rollout sorted into another folder: counted twice, now that missing
    files keep their costs."""
    before = two_logins.totals()
    two_logins.login("green")
    other = two_logins.home / "sessions" / "2026" / "07" / "21"
    other.mkdir()
    two_logins.path(3).rename(other / two_logins.path(3).name)
    for step in _steps(two_logins):
        step()
        assert two_logins.totals() == before, step.__name__


def test_a_compressed_rollout_is_the_same_file(two_logins):
    """Codex compresses an old rollout: counted twice, or lost."""
    before = two_logins.totals()
    compress_in_place(two_logins.path(1))
    for step in _steps(two_logins):
        step()
        assert two_logins.totals() == before, step.__name__


def _forget_anchors(world):
    """What a rollout read before #968 looks like, until it grows."""
    world.conn.execute(
        "UPDATE codex_session_files SET content_anchor = NULL, "
        "content_anchor_version = NULL, content_anchor_offset = NULL, "
        "head_sha256 = NULL, tail_sha256 = NULL")
    world.conn.commit()


@pytest.mark.parametrize("compressed,anchored", [
    (False, True), (True, True), (False, False), (True, False)])
def test_a_moved_codex_home_keeps_its_accounts(
        two_logins, compressed, anchored):
    """A user moves the Codex home: every old turn went to the login of the
    day, and one that an older version had read stayed counted at both
    places. Back again, and with both places configured, it stays right."""
    if not anchored:
        _forget_anchors(two_logins)
    before = two_logins.totals()
    two_logins.login("green")
    if compressed:
        compress_in_place(two_logins.path(3))
    old = two_logins.home
    new = two_logins.move_home("home-b")
    for step in _steps(two_logins):
        step()
        assert two_logins.totals() == before, step.__name__
    assert {pathlib.Path(p).parts[:len(new.parts)]
            for p in two_logins.paths()} == {new.parts}
    # The old place is configured again; nothing is there.
    (old / "sessions").mkdir(parents=True)
    two_logins.use(new, old)
    for step in _steps(two_logins):
        step()
        assert two_logins.totals() == before, step.__name__
    # And everything moves back.
    (old / "sessions").rmdir()
    old.rmdir()
    two_logins.use(new)
    two_logins.move_home("home-a")
    for step in _steps(two_logins):
        step()
        assert two_logins.totals() == before, step.__name__


def test_a_copied_codex_home_is_counted_once(two_logins):
    """The old home is still there after the setting changed."""
    import shutil
    before = two_logins.totals()
    old = two_logins.home
    new = two_logins.base / "home-b"
    shutil.copytree(old, new)
    two_logins.use(new)
    two_logins.login("green")
    for step in _steps(two_logins):
        step()
        assert two_logins.totals() == before, step.__name__
    # It is deleted later, and configured again after that.
    shutil.rmtree(old)
    two_logins.sync()
    assert two_logins.totals() == before
    (old / "sessions").mkdir(parents=True)
    two_logins.use(new, old)
    for step in _steps(two_logins):
        step()
    assert two_logins.totals() == before


def test_a_moved_rollout_that_has_grown(two_logins):
    """What was added before cctally looked belongs to the login of now, the
    rest to the logins it had."""
    two_logins.move_home("home-b")
    two_logins.login("green")
    two_logins.grow(1, 5)
    two_logins.sync()
    assert two_logins.count() == {
        two_logins.key("red"): 5, two_logins.key("blue"): 6,
        two_logins.key("green"): 2}
    two_logins.rebuild()
    assert two_logins.count() == {
        two_logins.key("red"): 5, two_logins.key("blue"): 6,
        two_logins.key("green"): 2}


def test_a_moved_rollout_that_grows_after_the_next_login(two_logins):
    """The turns after a later login went to the login at the move."""
    two_logins.move_home("home-b")
    two_logins.login("green")
    two_logins.sync()
    two_logins.login("white")
    two_logins.grow(3, 6)
    two_logins.sync()
    expected = {two_logins.key("red"): 5, two_logins.key("blue"): 6,
                two_logins.key("white"): 2}
    assert two_logins.count() == expected
    two_logins.rebuild()
    assert two_logins.count() == expected


@pytest.mark.parametrize("compressed", [False, True])
def test_a_large_moved_rollout_is_taken_over_in_parts(codex, compressed):
    """A Codex hook has a second or two. Between two of them a moved rollout
    was counted twice or not at all."""
    codex.login("red")
    codex.write(1, 40)
    codex.sync()
    if compressed:
        compress_in_place(codex.path(1))
        codex.sync()
    before = codex.totals()
    codex.move_home("home-b")
    codex.login("green")
    cache, seen = codex.cache, []
    real, committed = cache._write_codex_file_batch, {"n": 0}

    def writing(*args, **kwargs):
        done = real(*args, **kwargs)
        committed["n"] += 1
        return done

    codex.monkeypatch.setattr(cache, "_write_codex_file_batch", writing)
    codex.monkeypatch.setattr(cache, "_codex_walk_split_cap", lambda: (
        cache._CODEX_SPLIT_FILE_OVERHEAD + 12))
    codex.monkeypatch.setattr(
        cache, "_walk_clock", lambda: 0.0 if committed["n"] < 1 else 1e6)
    for _tick in range(60):
        committed["n"] = 0
        stats = codex.sync(budget_seconds=1.0)
        assert codex.totals() == before
        row = codex.conn.execute(
            "SELECT ingest_complete, last_byte_offset FROM "
            "codex_session_files WHERE path = ?",
            (str(codex.path(1)),)).fetchone()
        seen.append(row)
        if row and row[0]:
            break
        assert not getattr(stats, "delta_append_paths", ())
    assert row and row[0]
    assert codex.paths() == {str(codex.path(1))}
    assert codex.conn.execute(
        "SELECT COUNT(*) FROM codex_session_files").fetchone() == (1,)


def _twice(world):
    """The rollout was counted under two homes that are gone."""
    import shutil
    world.login("red")
    world.write(1, 3)
    world.sync()
    first = world.home
    second = world.base / "home-b"
    shutil.copytree(first, second)
    world.use(first, second)
    world.login("blue", second)
    world.sync()
    second.rename(world.base / "home-c")
    shutil.rmtree(first)
    return world.base / "home-c"


def test_two_earlier_places_prove_nothing(codex):
    """With two candidates cctally would have to guess the account."""
    third = _twice(codex)
    codex.use(third)
    codex.login("green")
    found, = codex.cache._discover_codex_files_with_roots()
    assert codex.cache.match_moved_rollout(codex.conn, found) is None


@pytest.mark.parametrize("change,anchored", [
    ("other-thread", True), ("other-content", True), ("shorter", True),
    ("shorter", False), ("other-time", False), ("other-records", False)])
def test_a_rollout_that_only_looks_like_the_old_one(codex, change, anchored):
    """Another file under the old name took over the accounts of the old
    one, and its costs were removed."""
    codex.login("red")
    codex.write(1, 3)
    codex.sync()
    if not anchored:
        _forget_anchors(codex)
    counted = codex.conn.execute(
        "SELECT MAX(line_offset) FROM codex_session_entries").fetchone()[0]
    codex.move_home("home-b")
    codex.login("green")
    path = codex.path(1)
    data = path.read_bytes()
    lines = data.splitlines(keepends=True)
    last = next(n for n in range(len(lines))
                if sum(map(len, lines[:n])) == counted)
    if change == "other-thread":
        path.write_bytes(data.replace(THREAD.format(1).encode(),
                                      THREAD.format(7).encode()))
    elif change == "other-content":
        path.write_bytes(data.replace(b"Prompt r10", b"Prompt r1X"))
    elif change == "other-time":
        assert b'"timestamp":"2026-' in lines[last]
        lines[last] = lines[last].replace(b'"timestamp":"2026-',
                                          b'"timestamp":"2025-')
        path.write_bytes(b"".join(lines))
    elif change == "other-records":
        lines[last - 1], lines[last] = lines[last], lines[last - 1]
        path.write_bytes(b"".join(lines))
    else:
        path.write_bytes(data[:data.rindex(b"\n", 0, -1) + 1])
    found, = codex.cache._discover_codex_files_with_roots()
    assert codex.cache.match_moved_rollout(codex.conn, found) is None
    codex.sync()
    codex.drain()
    old = [p for p in codex.paths() if "home-a" in p]
    assert len(old) == 1


@pytest.mark.parametrize("tail", ["whole", "cut"])
@pytest.mark.parametrize("before,after", [
    ("plain", "zstd"), ("zstd", "zstd"), ("plain", "plain")])
def test_a_move_is_proven_at_the_committed_offset(codex, before, after, tail):
    """The proof compared file sizes, so a compressed rollout and one whose
    last record was cut off were strangers after a move."""
    codex.login("red")
    path = codex.write(1, 3)
    if tail == "cut":
        with path.open("ab") as stream:
            stream.write(b'{"timestamp":"2026-07-20T10:59')
    if before == "zstd":
        path = compress_in_place(path)
    codex.sync()
    expected = codex.totals()
    codex.login("green")
    codex.move_home("home-b")
    plain = codex.path(1)
    if after == "zstd" and before == "plain":
        compress_in_place(plain)
    found, = codex.cache._discover_codex_files_with_roots()
    match = codex.cache.match_moved_rollout(codex.conn, found)
    assert match is not None and match.path == str(path).removesuffix(".zst")
    codex.sync()
    assert codex.totals() == expected
    assert codex.paths() == {str(plain)}


# --- the mark between accounting and the transcripts -------------------------

@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_rebuild_leaves_its_mark_for_the_transcripts(
        claude, tmp_path, monkeypatch, provider):
    """A rebuild interrupted between its two halves read every file again."""
    cache = claude.cache
    if provider == "claude":
        claude.write("a", turn(1))
        claude.sync()
        claude.rebuild()
    else:
        home = tmp_path / "codex-home"
        monkeypatch.setenv("CODEX_HOME", str(home))
        write_rollout(home / "sessions" / "2026" / "07" / "20"
                      / f"rollout-2026-07-20T10-00-00-{THREAD.format(1)}.jsonl",
                      _records(1, 2))
        cache.sync_codex_cache(claude.conn)
        cache.sync_codex_cache(claude.conn, rebuild=True)
    mark = cache.pending_accounting_mark(claude.conn, provider)
    assert mark
    # An ordinary sync keeps it: it belongs to the rebuild.
    (claude.sync if provider == "claude" else (
        lambda: cache.sync_codex_cache(claude.conn)))()
    assert cache.pending_accounting_mark(claude.conn, provider) == mark


@pytest.mark.parametrize("finished", [False, True])
def test_a_rebuild_stopped_before_the_transcripts_does_not_start_over(
        claude, monkeypatch, finished):
    """Ctrl-C while ``--rebuild`` reads the transcripts: the next one read
    every file for the costs again first. And when a dashboard has read the
    transcripts to their end meanwhile, the next one rebuilds no cost at all
    and says that it did."""
    import _cctally_transcript_lifecycle as life
    claude.write("a", turn(1))
    claude.sync()
    claude.index()
    cache, rebuilt = claude.cache, []
    real = cache.sync_cache

    def syncing(conn, **options):
        rebuilt.append(bool(options.get("rebuild")))
        return real(conn, **options)

    def stop(*_args, **_options):
        raise KeyboardInterrupt

    def command():
        return claude.ns["cmd_cache_sync"](argparse.Namespace(
            source="claude", rebuild=True, prune_orphans=False,
            prune_conversations=False))

    monkeypatch.setattr(cache, "sync_cache", syncing)
    with monkeypatch.context() as patch:
        patch.setattr(life, "run_fill", stop)
        with pytest.raises(KeyboardInterrupt):
            command()
    assert cache.pending_accounting_mark(claude.conn, "claude")
    if finished:
        assert life.run_fill(
            "claude", reason="rebuild", accounting_mark=(
                cache.pending_accounting_mark(claude.conn, "claude"))
            ).outcome == "published"
        # What the operator wants rebuilt.
        claude.conn.execute("UPDATE session_entries SET output_tokens = 1")
        claude.conn.commit()
    generation = life._active("claude").generation
    assert command() == 0
    assert rebuilt == [True, finished]
    assert claude.turns() == [("m-1", 10)]
    assert life._active("claude").generation > generation
    assert cache.pending_accounting_mark(claude.conn, "claude") is None
    assert command() == 0
    assert rebuilt == [True, finished, True]
