"""#789/#863 Task B T3: discovery consumers (spec §5.5, §6, §7).

Plan- and store-level conformance for the durable acknowledgement, the
covered planner, the fallback's consistency check and the long-lived
escalation, against the fake event source (`tests/_fake_fsevents.py`). The
sync-level cases drive the real syncs in-process further down.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import sqlite3
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import _lib_codex_rollout_container as rc  # noqa: E402
import _lib_discovery_producer as dp  # noqa: E402
import _lib_fsevents as fse  # noqa: E402
import _lib_ingest_frontier as frontier  # noqa: E402
from _fake_fsevents import FakeFSEvents  # noqa: E402
from test_codex_prune_drain import _no_detached_drains  # noqa: F401,E402
from test_discovery_incarnation import _until_ctime_moves  # noqa: E402
from _lib_source_predicate import (  # noqa: E402
    ROLE_CLAUDE_PROJECTS, ROLE_CODEX_ARCHIVE, ROLE_CODEX_SESSIONS, RootSpec)

UUID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"


def _rollout(n: int = 1) -> str:
    return f"rollout-2026-07-20T10-00-00-{UUID[:-1]}{n}.jsonl"


class Store:
    """A plan-level world: one fake volume holding a Claude root and a Codex
    home, a minimal cache store that `_provider_complete` certifies, and the
    registry in the app dir."""

    def __init__(self, base: pathlib.Path, consumer: str = "accounting"):
        self.fake = FakeFSEvents()
        fse.set_backend(self.fake)
        self.fake.add_device(1, "VOL-A", base, history=True, boot_volume=True)
        self.base = base
        self.app = base / "data"
        self.app.mkdir()
        self.claude = base / "claude" / "projects"
        self.home = base / "codex"
        self.sessions = self.home / "sessions"
        self.archive = self.home / "archived_sessions"
        self.day = self.sessions / "2026" / "07" / "20"
        for d in (self.claude / "p1", self.day, self.archive):
            d.mkdir(parents=True)
        self.specs = [
            RootSpec("claude", ROLE_CLAUDE_PROJECTS, str(self.claude)),
            RootSpec("codex", ROLE_CODEX_SESSIONS, str(self.sessions)),
            RootSpec("codex", ROLE_CODEX_ARCHIVE, str(self.archive)),
        ]
        self.roots = {
            "claude": (self.claude,),
            "codex": frontier.codex_frontier_roots([self.home]),
        }
        self.conn = sqlite3.connect(base / "cache.db", isolation_level=None)
        self.conn.executescript(
            "CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE session_files(path TEXT PRIMARY KEY,"
            " size_bytes INTEGER, mtime_ns INTEGER, last_byte_offset INTEGER);"
            "CREATE TABLE codex_session_files(path TEXT PRIMARY KEY,"
            " size_bytes INTEGER, mtime_ns INTEGER, last_byte_offset INTEGER,"
            " ingest_complete INTEGER NOT NULL DEFAULT 1, device_id INTEGER,"
            " inode INTEGER, container_kind TEXT, container_location TEXT,"
            " container_state TEXT, container_fingerprint TEXT,"
            " decoded_size INTEGER);"
            "CREATE TABLE discovery_orphan_candidates("
            " path TEXT PRIMARY KEY, noted_at TEXT NOT NULL);"
            # A conversation consumer's validators read its cursor tables.
            "CREATE TABLE conversation_source_files(path TEXT PRIMARY KEY,"
            " size_bytes INTEGER, mtime_ns INTEGER, last_byte_offset INTEGER,"
            " source_ctime_ns INTEGER);"
            "CREATE TABLE codex_conversation_source_files("
            " path TEXT PRIMARY KEY, size_bytes INTEGER, mtime_ns INTEGER,"
            " last_byte_offset INTEGER, source_ctime_ns INTEGER,"
            " head_sha256 TEXT, tail_sha256 TEXT);")
        for key in (frontier._COMPLETE_KEYS["claude"],
                    frontier.CODEX_FULL_WALK_COMPLETE_KEY):
            self.conn.execute("INSERT INTO cache_meta VALUES(?, '1')", (key,))
        self.owner = (frontier.DashboardIngestFrontier(self.app)
                      if consumer == "accounting"
                      else frontier.ConversationSyncFrontier(self.app))
        frontier.write_registry(self.app)

    def coverage(self, *providers, extra=None):
        providers = providers or ("claude", "codex")
        return dp.Coverage(frozenset(providers), extra or {}, {}, 7)

    def plan(self, provider, coverage=None, fallback=None):
        return frontier.plan_discovery(
            self.owner, provider, self.conn,
            coverage=coverage if coverage is not None else self.coverage(),
            specs=self.specs, roots=self.roots[provider], fallback=fallback)

    def baseline(self, provider):
        """A certified full walk's ack at the current tail."""
        plan = self.plan(provider, coverage=dp.Coverage(
            frozenset(), {}, {provider: "no_baseline"}, None))
        ledger = frontier.read_ledger_state(self.app)
        plan = frontier.replace(plan, mode="full", discovery=frontier.replace(
            plan.discovery, cutoff=(ledger.epoch, ledger.sequence)))
        assert frontier.complete_discovery(
            self.owner, provider, self.conn, plan, certifiable=True,
            complete=True)
        return frontier.read_durable_ack(self.conn, provider)

    def change(self, provider, path, ev=("modified",)):
        frontier.write_registry(self.app, records=[
            frontier.change_record(provider, str(path), 1, list(ev))])

    def write(self, path, text="{}\n") -> pathlib.Path:
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


@pytest.fixture
def store(tmp_path, monkeypatch):
    # The suite pins the mechanism off (tests/conftest.py); plan-level cases
    # run against the fake backend, so they opt back in.
    monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
    s = Store(pathlib.Path(os.path.realpath(tmp_path)))
    yield s
    s.conn.close()
    fse.set_backend(None)


def _commit(store, plan, provider, **kw):
    kw.setdefault("certifiable", True)
    kw.setdefault("complete", True)
    return frontier.complete_discovery(store.owner, provider, store.conn,
                                       plan, **kw)


# ── the durable acknowledgement ────────────────────────────────────────────

def test_a_baseline_then_an_append_plans_one_targeted_path(store):
    """Detects (F1/M1 plan level): a covered append planned full (an estate
    walk per append) or caught up (the append missed)."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    plan = store.plan("claude")
    assert (plan.mode, plan.paths) == ("targeted", frozenset({str(src)}))
    assert _commit(store, plan, "claude")
    after = store.plan("claude")
    assert after.mode == "caught_up"


def test_a_reset_rotates_the_population_and_the_next_plan_is_full(store):
    """Detects (F10 store level): an acknowledgement that outlives the
    cursor population it describes (a covered plan after a wipe would skip
    every file the wipe reset)."""
    store.baseline("claude")
    store.conn.execute("BEGIN IMMEDIATE")
    assert frontier.rotate_population(store.conn, "claude")
    store.conn.commit()
    plan = store.plan("claude")
    assert (plan.mode, plan.reason) == ("full", "unseeded")


def test_a_delayed_ack_writer_after_a_reset_writes_nothing(store):
    """Detects (F10 delayed writer, M33): a slow consumer that restores a
    position a reset invalidated between its plan and its ack."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    plan = store.plan("claude")
    assert plan.mode == "targeted"
    before = frontier.read_durable_ack(store.conn, "claude")
    store.conn.execute("BEGIN IMMEDIATE")
    frontier.rotate_population(store.conn, "claude")
    store.conn.commit()
    assert not _commit(store, plan, "claude")
    assert frontier.read_durable_ack(store.conn, "claude") == before
    assert store.plan("claude").mode == "full"


def test_rotation_never_mints_a_token_on_a_store_that_never_registered(store):
    """Detects: a reset that writes a population row on a CLI-only store
    (non-deterministic store content, fixture drift, no consumer to
    invalidate)."""
    assert frontier.rotate_population(store.conn, "codex") == ""
    assert frontier._meta_value(
        store.conn, frontier.discovery_population_key("codex")) is None


def test_a_covered_ack_never_lowers_the_stored_position(store):
    """Detects (§5.5 Commit): a slower process's covered ack moving the
    position backwards, which would replay acknowledged records forever."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    slow = store.plan("claude")
    store.change("claude", src)
    fast = store.plan("claude")
    assert _commit(store, fast, "claude")
    assert not _commit(store, slow, "claude")
    assert frontier.read_durable_ack(store.conn, "claude").sequence == (
        fast.ledger_sequence)


def test_an_ack_crash_before_publication_is_repaired_by_the_next_plan(
        store, monkeypatch):
    """Detects (F13): a consumer whose store ack committed but whose entry
    never reached the discovery file, so rotation deferral ignores it."""
    real = frontier.write_registry

    def crash(app_dir, **kw):
        if kw.get("consumer") is not None:
            raise OSError("killed before the publication")
        return real(app_dir, **kw)

    monkeypatch.setattr(frontier, "write_registry", crash)
    store.baseline("claude")
    monkeypatch.setattr(frontier, "write_registry", real)
    ledger = frontier.read_ledger_state(store.app)
    assert frontier.read_discovery_state(store.app, ledger).consumers == {}
    store.plan("claude")
    consumers = frontier.read_discovery_state(
        store.app, frontier.read_ledger_state(store.app)).consumers
    (key, entry), = consumers.items()
    assert key.endswith(":claude") and entry["store"] == "cache"
    assert entry["pub"] == int(frontier._meta_value(
        store.conn, frontier.DISCOVERY_PUBLICATION_SEQ_KEY))


def test_a_caught_up_consumer_crosses_a_rotation_through_the_link(
        store, monkeypatch):
    """Detects (F12/M26): a caught-up consumer forced to walk by an ordinary
    rotation (its ack must be translated through the link first)."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    assert _commit(store, store.plan("claude"), "claude")
    before = frontier.read_ledger_state(store.app)
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 1)
    store.change("claude", src)
    after = frontier.read_ledger_state(store.app)
    assert after.epoch != before.epoch, "a caught-up consumer defers nothing"
    plan = store.plan("claude")
    assert (plan.mode, plan.paths) == ("targeted", frozenset({str(src)}))
    assert plan.ledger_epoch == after.epoch


def test_a_full_walk_whose_epoch_rotated_away_writes_nothing(store):
    """Detects (F12/M33): a walk that started before a rotation installing a
    baseline in an epoch the journal has left."""
    plan = store.plan("claude", coverage=dp.Coverage(frozenset(), {}, {}, 1))
    ledger = frontier.read_ledger_state(store.app)
    plan = frontier.replace(plan, mode="full", discovery=frontier.replace(
        plan.discovery, cutoff=(ledger.epoch, ledger.sequence)))
    frontier.activity_marker_path(store.app).write_bytes(b"torn")
    frontier.write_registry(store.app)    # repair rotation, no link
    assert not _commit(store, plan, "claude")
    assert frontier.read_durable_ack(store.conn, "claude") is None


def test_a_consumer_back_after_two_rotations_walks_once(store, monkeypatch):
    """Detects (F12/M25): a laggard planning from an ack two epochs old (a
    silent miss), or one that cannot install a fresh baseline."""
    store.baseline("claude")
    other = store.write(store.claude / "p1" / "other.jsonl")
    store.change("codex", store.write(store.day / _rollout()))
    # The laggard's entry is behind the tail, so a hard-cap rotation (here
    # forced by repair) leaves it no link to cross.
    for _ in range(2):
        frontier.activity_marker_path(store.app).write_bytes(b"torn")
        frontier.write_registry(store.app)
    plan = store.plan("claude")
    assert (plan.mode, plan.reason) == ("full", "ledger_epoch_changed")
    ledger = frontier.read_ledger_state(store.app)
    plan = frontier.replace(plan, discovery=frontier.replace(
        plan.discovery, cutoff=(ledger.epoch, ledger.sequence)))
    assert _commit(store, plan, "claude")
    store.change("claude", other)
    assert store.plan("claude").mode == "targeted"


# ── the covered slice table ────────────────────────────────────────────────

def test_a_rescan_plans_full_for_its_provider_only(store):
    """Detects (F6 plan level): a covered Claude plan skipping a Claude
    rescan, or a Claude rescan reaching Codex's plan, which is its own
    fallback planner's (#789 fix12)."""
    store.baseline("claude")
    frontier.write_registry(store.app, records=[
        frontier.rescan_record("claude", "root_changed")])
    caught = frontier.FrontierPlan("codex", "caught_up", reason="unchanged")
    claude = store.plan("claude")
    codex = store.plan("codex", fallback=lambda: caught)
    assert (claude.mode, claude.reason) == (
        "full", "discovery_rescan:root_changed")
    assert codex == caught


def test_removed_claude_paths_become_candidates_and_hints_are_qualified(
        store):
    """Detects (F25/M6/M7): a removed source classified as a cursor gap (a
    full walk) or opened, an outside or empty hook hint targeted, or a
    candidate recorded by the transcript consumer."""
    store.baseline("claude")
    gone = store.claude / "p1" / "gone.jsonl"
    store.conn.execute(
        "INSERT INTO session_files VALUES(?, 10, 1, 10)", (str(gone),))
    renamed_from = store.claude / "p1" / "a.jsonl"
    renamed_to = store.write(store.claude / "p1" / "b.jsonl")
    outside = store.write(store.base / "elsewhere" / "x.jsonl")
    store.change("claude", gone, ("removed",))
    store.change("claude", renamed_from, ("renamed",))
    store.change("claude", renamed_to, ("renamed",))
    frontier.record_activity(store.app, "claude", "")
    frontier.record_activity(store.app, "claude", str(outside))
    plan = store.plan("claude")
    assert (plan.mode, plan.paths) == ("targeted", frozenset({str(renamed_to)}))
    assert plan.discovery.orphans == frozenset({str(gone), str(renamed_from)})
    assert _commit(store, plan, "claude")
    rows = {r[0] for r in store.conn.execute(
        "SELECT path FROM discovery_orphan_candidates")}
    assert rows == {str(gone), str(renamed_from)}
    assert store.conn.execute(
        "SELECT COUNT(*) FROM session_files").fetchone()[0] == 1


def test_an_uncovered_root_takes_the_fallback(store):
    """Detects (F29/M17b): a caller whose root the coverage never watched
    planning covered, so an append under that root is lost behind another
    holder's watermark."""
    store.baseline("claude")
    sentinel = frontier.FrontierPlan("claude", "full", reason="unseeded")
    plan = store.plan("claude", coverage=dp.Coverage(
        frozenset({"codex"}), {}, {"claude": "uncovered_root"}, 1),
        fallback=lambda: sentinel)
    assert (plan.mode, plan.reason) == ("full", "unseeded")
    assert not plan.discovery.covered


def test_the_fallback_plans_full_on_a_damaged_journal_and_keeps_outstanding(
        store):
    """Detects (ruling 5, F16/F27 fallback): a fallback reader accepting a
    torn journal as an empty slice, or dropping an ack's outstanding path."""
    ack = store.baseline("claude")
    pending = store.write(store.claude / "p1" / "pending.jsonl")
    store.conn.execute(
        "UPDATE cache_meta SET value=? WHERE key=?",
        (json.dumps({**json.loads(frontier._meta_value(
            store.conn, frontier.discovery_ack_key("claude"))),
            "outstanding": [str(pending)]}),
         frontier.discovery_ack_key("claude")))
    caught = frontier.FrontierPlan("claude", "caught_up")
    uncovered = dp.Coverage(frozenset(), {}, {"claude": "holder_stale"}, None)
    plan = store.plan("claude", coverage=uncovered, fallback=lambda: caught)
    assert (plan.mode, plan.paths) == ("targeted", frozenset({str(pending)}))
    with frontier.activity_marker_path(store.app).open("ab") as fh:
        fh.write(b'{"provider":"claude"')
    plan = store.plan("claude", coverage=uncovered, fallback=lambda: caught)
    assert (plan.mode, plan.reason) == ("full", "ledger_damaged")
    assert ack is not None


def test_an_outstanding_set_past_the_cap_plans_full(store):
    """Detects (§5.5): an outstanding set silently truncated at the cap (an
    unfinished read hidden behind the ack)."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    plan = store.plan("claude")
    many = {f"/x/{i}.jsonl" for i in range(frontier.DISCOVERY_OUTSTANDING_CAP
                                           + 1)}
    assert _commit(store, plan, "claude", outstanding_paths=many)
    assert frontier.read_durable_ack(store.conn, "claude").outstanding == "full"
    plan = store.plan("claude")
    assert (plan.mode, plan.reason) == ("full", "outstanding_full")


def test_an_outstanding_path_is_targeted_until_it_completes(store):
    """Detects (F14/M29 plan level): an ack that drops a path whose read
    stopped short, so its suffix waits for expiry."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    plan = store.plan("claude")
    assert _commit(store, plan, "claude", outstanding_paths={str(src)})
    again = store.plan("claude")
    assert (again.mode, again.paths) == ("targeted", frozenset({str(src)}))
    assert _commit(store, again, "claude")
    assert store.plan("claude").mode == "caught_up"


def _count_ack_writes(store, monkeypatch):
    """Count ack transactions on the store and discovery-file rewrites."""
    counts = {"begin": 0, "publish": 0}

    def trace(statement):
        if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
            counts["begin"] += 1

    store.conn.set_trace_callback(trace)
    real = frontier._publish_json
    discovery = frontier.discovery_state_path(store.app)

    def publishing(target, body):
        if pathlib.Path(target) == discovery:
            counts["publish"] += 1
        return real(target, body)

    monkeypatch.setattr(frontier, "_publish_json", publishing)
    return counts


def test_idle_covered_plans_write_no_ack_until_a_day_has_passed(
        store, monkeypatch):
    """Detects (CR3): every idle covered `caught_up` tick committing a
    BEGIN IMMEDIATE ack, bumping `pub` and rewriting (fsync) the discovery
    file, all day on every tick of both loops; while an unchanged consumer
    entry must still be refreshed at most daily so the 30-day rotation
    deferral keeps seeing it alive."""
    store.baseline("claude")
    counts = _count_ack_writes(store, monkeypatch)
    for _ in range(6):
        plan = store.plan("claude")
        assert plan.mode == "caught_up"
        _commit(store, plan, "claude")
    assert counts == {"begin": 0, "publish": 0}
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    plan = store.plan("claude")
    assert plan.mode == "targeted"
    assert _commit(store, plan, "claude")
    assert counts == {"begin": 1, "publish": 1}
    for _ in range(3):
        _commit(store, store.plan("claude"), "claude")
    assert counts == {"begin": 1, "publish": 1}
    key = frontier.discovery_ack_key("claude")
    value = json.loads(frontier._meta_value(store.conn, key))
    value["at"] = "2020-01-01T00:00:00Z"
    store.conn.execute("UPDATE cache_meta SET value=? WHERE key=?",
                       (json.dumps(value), key))
    for _ in range(3):
        _commit(store, store.plan("claude"), "claude")
    assert counts == {"begin": 2, "publish": 2}
    assert frontier.read_durable_ack(store.conn, "claude").at != (
        "2020-01-01T00:00:00Z")


def test_a_removed_claude_outstanding_path_leaves_the_set_with_its_orphan(
        store):
    """Detects (CR10): a Claude path that stopped short, was then removed
    and handed to the orphan candidates, yet stays in the ack's outstanding
    set forever (every plan re-targets a file that no longer exists)."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    plan = store.plan("claude")
    assert _commit(store, plan, "claude", outstanding_paths={str(src)})
    src.unlink()
    plan = store.plan("claude")
    assert str(src) in plan.discovery.orphans
    assert _commit(store, plan, "claude")
    assert frontier.read_durable_ack(store.conn, "claude").outstanding == (
        frozenset())


def test_a_shrink_escalates_at_once_and_other_failures_after_120s(store):
    """Detects (F11/M29): an endless targeted retry in a long-lived process
    (a shrink that never runs the truncation escalation, or a contended
    store retried forever)."""
    store.baseline("claude")
    src = store.write(store.claude / "p1" / "s.jsonl")
    store.change("claude", src)
    now = [1000.0]
    plan = store.plan("claude")
    _commit(store, plan, "claude", certifiable=False, truncated=True)
    assert store.plan("claude").reason == "source_truncated"
    store.owner._discovery_escalation.clear()
    for elapsed in (0.0, 60.0, 119.0):
        now[0] = 1000.0 + elapsed
        plan = store.plan("claude")
        assert plan.mode == "targeted"
        _commit(store, plan, "claude", certifiable=False,
                clock=lambda: now[0])
    now[0] = 1120.0
    _commit(store, store.plan("claude"), "claude", certifiable=False,
            clock=lambda: now[0])
    assert store.plan("claude").reason == "targeted_uncertified"


def _assistant(msg_id, req_id, out=10, ts="2026-07-20T10:00:00Z",
               session="s-1") -> str:
    return json.dumps({
        "type": "assistant", "timestamp": ts, "requestId": req_id,
        "sessionId": session, "uuid": f"u-{msg_id}",
        "message": {"id": msg_id, "model": "claude-opus-4-7", "usage": {
            "input_tokens": 1, "output_tokens": out,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0}}}) + "\n"


class Live:
    """The real syncs on tmp stores, a fake volume holding HOME, and a holder
    that establishes every root's watermark."""

    def __init__(self, base: pathlib.Path, monkeypatch):
        from conftest import load_script, redirect_paths
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, base)
        monkeypatch.setenv("CODEX_HOME", str(base / "codex-absent"))
        monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
        self.fake = FakeFSEvents()
        fse.set_backend(self.fake)
        self.fake.add_device(1, "VOL-A", base, history=True,
                             boot_volume=True)
        self.cache = sys.modules["_cctally_cache"]
        self.core = sys.modules["_cctally_core"]
        self.app = self.core.APP_DIR
        self.project = base / ".claude" / "projects" / "-p"
        self.project.mkdir(parents=True)
        self.conn = self.ns["open_cache_db"]()

    def holder(self):
        p = dp.Producer(self.app, root_specs=self.cache.discovery_root_specs,
                        role=dp.ROLE_HOLDER, clock=lambda: self.fake.now)
        assert p.acquire()
        p.upkeep()
        return p

    def append(self, name, *lines, emit=True) -> pathlib.Path:
        path = self.project / name
        with path.open("a") as fh:
            fh.writelines(lines)
        if emit:
            self.fake.emit(str(path), {"created", "modified", "is_file"})
        return path

    def sync(self, role="one_shot", provider="claude", consumer="accounting",
             conn=None, **kw):
        return self.cache.discovery_sync(conn or self.conn, provider,
                                         consumer, role=role, **kw)

    def baseline(self, provider="claude", consumer="accounting", conn=None):
        p = self.holder()
        try:
            result = self.sync("explicit", provider, consumer, conn=conn)
        finally:
            p.release()
        ack = frontier.read_durable_ack(conn or self.conn, provider)
        assert ack is not None, "a complete explicit walk installs a baseline"
        return result

    def rows(self):
        return sorted(r[0] for r in self.conn.execute(
            "SELECT msg_id FROM session_entries"))


@pytest.fixture
def live(tmp_path, monkeypatch):
    world = Live(pathlib.Path(os.path.realpath(tmp_path)), monkeypatch)
    yield world
    world.conn.close()
    fse.set_backend(None)


@pytest.mark.parametrize("caller", ["report", "claude_hook_child"])
def test_an_unseeded_one_shot_plans_full_once_then_is_covered(live, caller):
    """Detects (CR11, D11/M28): a CLI-only install (no dashboard ever) whose
    one-shots never engage discovery because no ack and no live holder
    exist, so every report and every Claude hook child walks the whole
    estate forever. Unseeded plans full once, a certified complete walk
    writes the baseline, and the next invocation is covered without a
    directory enumeration."""
    carry = caller == "claude_hook_child"
    live.append("a.jsonl", _assistant("m1", "r1"))
    first = live.sync(carry_outstanding=carry)
    assert (first.plan_mode, live.rows()) == ("full", ["m1"])
    assert frontier.read_durable_ack(live.conn, "claude") is not None
    live.append("a.jsonl", _assistant("m2", "r2"))
    work = sys.modules["_lib_work_counters"]
    work.reset()
    second = live.sync(carry_outstanding=carry)
    assert (second.plan_mode, live.rows()) == ("targeted", ["m1", "m2"])
    assert work.snapshot().get("dir_enumerations", {}).get("claude", 0) == 0
    assert live.sync(carry_outstanding=carry).plan_mode == "caught_up"


def test_an_unavailable_mechanism_keeps_a_one_shot_todays_sync(
        live, monkeypatch):
    """Detects (F9): a one-shot with the mechanism unavailable (off macOS,
    or forced off) that catches up, writes registry state or acks: behavior
    drift where nothing can use it."""
    monkeypatch.setenv("CCTALLY_DISCOVERY_MECHANISM", "unavailable")
    live.append("a.jsonl", _assistant("m1", "r1"))
    result = live.sync()
    assert result.plan_mode == "full"
    assert live.rows() == ["m1"]
    assert frontier.read_durable_ack(live.conn, "claude") is None
    assert not frontier.discovery_state_path(live.app).exists()
    assert not frontier.activity_marker_path(live.app).exists()


def test_a_report_prints_when_the_registry_cannot_be_written(
        live, monkeypatch, capsys):
    """Detects (V1): a registry write failing with ENOSPC (or EACCES on a
    file a `sudo cctally` left) escaping the one-shot catch-up, so a CLI
    report exits 1 with the raw OSError where today it prints."""
    live.append("a.jsonl", _assistant("m1", "r1"))

    def full(app_dir, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(frontier, "write_registry", full)
    code = live.ns["main"](["daily", "--json"])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert "Errno" not in out.err
    assert json.loads(out.out)["daily"]
    assert live.rows() == ["m1"]


def test_a_covered_hookless_append_is_one_targeted_read(live):
    """Detects (F1/F2/F5, M1/M24): a hookless append after a baseline that
    waits for the 120 s expiry, or that the one-shot finds only by walking
    the estate (directory enumerations)."""
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    live.append("a.jsonl", _assistant("m2", "r2"))
    work = sys.modules["_lib_work_counters"]
    work.reset()
    result = live.sync()
    assert (result.plan_mode, live.rows()) == ("targeted", ["m1", "m2"])
    assert work.snapshot().get("dir_enumerations", {}).get("claude", 0) == 0
    again = live.sync()
    assert again.plan_mode == "caught_up"


def test_a_rescan_in_a_one_shot_runs_the_full_path_in_the_same_call(live):
    """Detects (F15/D11): a one-shot that defers a rescan to a later process
    (stale rows printed), or that acknowledges past it without walking."""
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    live.append("b.jsonl", _assistant("m2", "r2"), emit=False)
    frontier.write_registry(live.app, records=[
        frontier.rescan_record("claude", "dropped")])
    result = live.sync()
    assert (result.plan_mode, live.rows()) == ("full", ["m1", "m2"])
    assert live.sync().plan_mode == "caught_up"


def test_a_reporting_one_shot_with_an_outstanding_path_walks(
        live, monkeypatch):
    """Detects (F14/F15, M29): a report printed from a covered targeted sync
    that skipped a replaced file (the old total), or a hook child that walks
    instead of carrying the path forward.

    The replacement is real: the file is replaced on disk between the sync's
    stat and its open (the window its inode check guards), so the sync
    itself skips it (`files_skipped_replaced`) and leaves it outstanding."""
    import builtins
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    src = live.append("a.jsonl", _assistant("m2", "r2"))
    replace_next = [True]

    def replacing_open(file, mode="r", *args, **kwargs):
        if (replace_next[0] and "b" in mode
                and os.fspath(file) == str(src)):
            replace_next[0] = False
            body = src.read_bytes()
            fresh = src.with_name(src.name + ".new")
            fresh.write_bytes(body)
            os.replace(fresh, src)
        return builtins.open(file, mode, *args, **kwargs)

    monkeypatch.setattr(live.cache, "open", replacing_open, raising=False)
    calls = []
    real = live.cache.sync_cache

    def recording(conn, **kw):
        stats = real(conn, **kw)
        calls.append((kw.get("only_paths"), stats.files_skipped_replaced,
                      stats.outstanding_paths))
        return stats

    result = live.sync(sync_fn=recording)
    assert calls[0][0] and calls[0][1] == 1
    assert calls[0][2] == frozenset({str(src)})
    assert result.plan_mode == "full" and calls[-1][0] is None
    assert live.rows() == ["m1", "m2"]
    src = live.append("a.jsonl", _assistant("m3", "r3"))
    replace_next[0] = True
    calls.clear()
    hook = live.sync(sync_fn=recording, carry_outstanding=True)
    assert hook.plan_mode == "targeted" and len(calls) == 1
    ack = frontier.read_durable_ack(live.conn, "claude")
    assert ack.outstanding == frozenset({str(src)})


def test_a_complete_full_walk_records_missing_cursor_paths_as_candidates(
        live):
    """Detects (F25/D13): a removal only a rescan's walk observes that never
    becomes a candidate (the self-heal never decides it), or ingestion that
    prunes the removed source's rows."""
    gone = live.append("gone.jsonl", _assistant("m1", "r1"))
    live.append("kept.jsonl", _assistant("m2", "r2"))
    live.baseline()
    gone.unlink()
    p = live.holder()
    try:
        live.sync("explicit")
    finally:
        p.release()
    rows = {r[0] for r in live.conn.execute(
        "SELECT path FROM discovery_orphan_candidates")}
    assert rows == {str(gone)}
    assert live.rows() == ["m1", "m2"]


def _reset_rebuild(live, conn):
    live.cache.sync_cache(conn, rebuild=True)


def _reset_truncation(live, conn):
    path = live.project / "a.jsonl"
    path.write_text(_assistant("m1", "r1"))
    live.cache.sync_cache(conn)


def _reset_prune(live, conn):
    conv = live.ns["open_conversations_db"]()
    try:
        live.cache.sync_claude_conversations(conv)   # gates B/C's evidence
    finally:
        conv.close()
    (live.project / "b.jsonl").unlink()
    result = live.cache._prune_orphaned_cache_entries(conn)
    assert result.pruned_files == 1


def _reset_migration_001(live, conn):
    # A store that has not applied 001 yet (its wipe runs only then).
    conn.execute("DELETE FROM schema_migrations "
                 "WHERE name='001_dedup_highest_wins'")
    conn.commit()
    sys.modules["_cctally_db"]._001_dedup_highest_wins_locked(conn)
    assert not conn.execute("SELECT 1 FROM session_files").fetchall()


def _reset_migration_030(live, conn):
    sys.modules["_cctally_db"]._030_session_entries_cache_creation_split(conn)


def _reset_transcript_rebuild(live, conn):
    (live.project / "b.jsonl").unlink()      # the stale-source prune too
    live.cache.sync_claude_conversations(conn, rebuild=True)


def _reset_prune_transcripts(live, conn):
    # The orphan prune's conversations-side delete (its own rotation).
    (live.project / "b.jsonl").unlink()
    result = live.cache._prune_orphaned_cache_entries(live.conn)
    assert result.pruned_files == 1 and result.pruned_messages


@pytest.mark.parametrize("store,provider,reset", [
    ("cache", "claude", _reset_rebuild),
    ("cache", "claude", _reset_truncation),
    ("cache", "claude", _reset_prune),
    ("cache", "claude", _reset_migration_001),
    ("cache", "claude", _reset_migration_030),
    ("conversations", "claude", _reset_transcript_rebuild),
    ("conversations", "claude", _reset_prune_transcripts)])
def test_each_reset_site_invalidates_the_ack(live, store, provider, reset):
    """Detects (F10, Review Focus 2): a reset site that leaves an ack
    describing cursors it moved or deleted (a covered plan would then skip
    every file the reset owes a re-read)."""
    live.append("a.jsonl", _assistant("m1", "r1"), _assistant("m2", "r2"))
    live.append("b.jsonl", _assistant("m3", "r3", session="s-2"))
    live.cache.sync_cache(live.conn)
    conn = live.conn
    if store == "conversations":
        conn = live.ns["open_conversations_db"]()
        live.cache.sync_claude_conversations(conn)
    _assert_reset_invalidates_the_ack(live, conn, store, provider, reset)


def _assert_reset_invalidates_the_ack(live, conn, store, provider, reset):
    try:
        population = frontier.ensure_population(conn, provider)
        frontier.write_registry(live.app)
        ledger = frontier.read_ledger_state(live.app)
        specs = live.cache.discovery_root_specs()
        assert frontier.write_durable_ack(
            conn, provider, app_dir=live.app,
            cutoff=(ledger.epoch, ledger.sequence),
            captured_population=population,
            captured_store=frontier._database_identity(conn),
            roots=frontier.roots_digest(specs, provider), outstanding=(),
            full_walk=True, store=store)
        if conn.in_transaction:
            conn.commit()
        reset(live, conn)
        if conn.in_transaction:
            conn.commit()
        # The token itself, not an incidental schema bump a reset also makes.
        assert frontier._meta_value(
            conn, frontier.discovery_population_key(provider)) != population
        ack = frontier.read_durable_ack(conn, provider)
        owner = (frontier.DashboardIngestFrontier(live.app) if store == "cache"
                 else frontier.ConversationSyncFrontier(live.app))
        proven = frontier.coverage_proven(
            owner, provider, conn,
            coverage=dp.Coverage(frozenset({provider}), {}, {}, 1), ack=ack,
            specs=specs)
        assert proven == (False, "unseeded")
    finally:
        if conn is not live.conn:
            conn.close()


def test_the_stale_source_prune_rotates_after_its_cursor_delete(
        live, monkeypatch):
    """Detects (CR12, F10): the transcript rebuild's stale-source prune
    deleting `conversation_source_files` rows with no rotation of its own,
    so the population token stands for cursors the prune removed (only the
    rebuild's earlier rotation, before the delete, would remain)."""
    live.append("a.jsonl", _assistant("m1", "r1"))
    gone = live.append("b.jsonl", _assistant("m3", "r3", session="s-2"))
    conv = live.ns["open_conversations_db"]()
    try:
        live.cache.sync_claude_conversations(conv)
        frontier.ensure_population(conv, "claude")
        gone.unlink()
        module = live.cache._ingest_frontier
        real = module.rotate_population
        after_delete = []

        def recording(conn, provider):
            try:
                left = conn.execute(
                    "SELECT COUNT(*) FROM conversation_source_files "
                    "WHERE path=?", (str(gone),)).fetchone()[0]
            except sqlite3.OperationalError:
                left = None
            if provider == "claude" and left == 0:
                after_delete.append(provider)
            return real(conn, provider)

        monkeypatch.setattr(module, "rotate_population", recording)
        live.cache.sync_claude_conversations(conv, rebuild=True)
        assert after_delete, "no rotation followed the stale-source delete"
    finally:
        conv.close()


import base64  # noqa: E402

import _lib_accounts as accts  # noqa: E402
from _discovery_oracle import (  # noqa: E402
    ClaudeOracle, CodexOracle, claude_line, codex_lines)


def _codex_auth(account: str) -> str:
    def b64(obj):
        return base64.urlsafe_b64encode(
            json.dumps(obj).encode()).decode().rstrip("=")
    payload = {"email": f"{account}@example.invalid",
               "https://api.openai.com/auth": {
                   "chatgpt_account_id": account, "chatgpt_plan_type": "pro"}}
    return json.dumps({"OPENAI_API_KEY": None, "tokens": {
        "id_token": f"{b64({'alg': 'RS256'})}.{b64(payload)}.sig",
        "access_token": "a", "refresh_token": "r"},
        "last_refresh": "2026-07-20T00:00:00Z"})


def _codex_key(account: str) -> str:
    return accts.account_key(
        "codex", account + "\0" + f"{account}@example.invalid")


@pytest.mark.parametrize("order", ["forward", "reverse"])
def test_two_roots_two_accounts_equal_the_history_aware_oracle(
        tmp_path, monkeypatch, order):
    """Detects (section 7, A17): a one-shot that loses, replays or
    misattributes work when two Claude roots (covered) and two Codex roots
    (canonical discovery, #789 fix12) change together under two accounts: a
    replacement read as an append (stale value), a removed source's rows
    pruned by ingestion, or appended Codex bytes stamped with the wrong
    login. Both insertion orders of roots and accounts must reach the same
    oracle state."""
    from conftest import load_script, redirect_paths
    base = pathlib.Path(os.path.realpath(tmp_path))
    ns = load_script()
    redirect_paths(ns, monkeypatch, base / "data")
    claude_dirs = [base / "c1", base / "c2"]
    codex_homes = [base / "x1", base / "x2"]
    accounts = ["acct-one", "acct-two"]
    if order == "reverse":
        claude_dirs.reverse()
        codex_homes.reverse()
        accounts.reverse()
    for d in claude_dirs:
        (d / "projects" / "-p").mkdir(parents=True)
    for home, account in zip(codex_homes, accounts):
        home.mkdir()
        (home / "auth.json").write_text(_codex_auth(account))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", ",".join(map(str, claude_dirs)))
    monkeypatch.setenv("CODEX_HOME", ",".join(map(str, codex_homes)))
    monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
    fake = FakeFSEvents()
    fse.set_backend(fake)
    fake.add_device(1, "VOL-A", base, history=True, boot_volume=True)
    cache = sys.modules["_cctally_cache"]
    core = sys.modules["_cctally_core"]
    conn = ns["open_cache_db"]()
    claude_oracle, codex_oracle = ClaudeOracle(), CodexOracle()
    login = {str(h): a for h, a in zip(codex_homes, accounts)}

    def put(path: pathlib.Path, text: str, *, replace=False, emit=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        if replace:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(text)
            os.replace(tmp, path)
        else:
            path.write_text(text)
        if emit:
            fake.emit(str(path), {"created", "modified", "is_file"})

    def see_claude(path):
        claude_oracle.observe(str(path), path.read_bytes())

    def see_codex(path, home):
        codex_oracle.observe(str(path), path.read_bytes(),
                             _codex_key(login[str(home)]))

    a = claude_dirs[0] / "projects" / "-p" / "a.jsonl"
    b = claude_dirs[1] / "projects" / "-p" / "b.jsonl"
    r = [h / "sessions" / "2026" / "07" / "20" / _rollout(i + 1)
         for i, h in enumerate(codex_homes)]
    try:
        put(a, claude_line("m1", "r1", 10, session="s-a"), emit=False)
        put(b, claude_line("m2", "r2", 10, session="s-b"), emit=False)
        for i, path in enumerate(r):
            put(path, codex_lines(f"sess-{i}", [60, 50]), emit=False)
        holder = dp.Producer(core.APP_DIR,
                             root_specs=cache.discovery_root_specs,
                             role=dp.ROLE_HOLDER, clock=lambda: fake.now)
        assert holder.acquire()
        holder.upkeep()
        try:
            for provider in ("claude", "codex"):
                cache.discovery_sync(conn, provider, "accounting",
                                     role="explicit")
        finally:
            holder.release()
        see_claude(a), see_claude(b)
        for path, home in zip(r, codex_homes):
            see_codex(path, home)
        assert frontier.read_durable_ack(conn, "claude") is not None
        assert frontier.read_durable_ack(conn, "codex") is None

        # Mutations: an append, a replacement, a removal, Codex appends with
        # one login switched underneath.
        put(a, a.read_text() + claude_line("m3", "r3", 15, session="s-a"))
        see_claude(a)
        put(b, claude_line("m2", "r2", 25, session="s-b")
            + claude_line("m4", "r4", 5, session="s-b"), replace=True)
        see_claude(b)
        (codex_homes[1] / "auth.json").write_text(_codex_auth("acct-three"))
        login[str(codex_homes[1])] = "acct-three"
        for i, (path, home) in enumerate(zip(r, codex_homes)):
            put(path, path.read_text() + codex_lines(
                f"sess-{i}", [40], start_total=200, with_header=False))
            see_codex(path, home)
        for provider, mode in (("claude", "targeted"), ("codex", "full")):
            result = cache.discovery_sync(conn, provider, "accounting",
                                          role="one_shot")
            assert result.plan_mode == mode, provider
        removed = claude_dirs[0] / "projects" / "-p" / "gone.jsonl"
        put(removed, claude_line("m5", "r5", 9, session="s-g"))
        see_claude(removed)
        assert cache.discovery_sync(conn, "claude", "accounting",
                                    role="one_shot").plan_mode == "targeted"
        removed.unlink()
        fake.emit(str(removed), {"removed", "is_file"})
        cache.discovery_sync(conn, "claude", "accounting", role="one_shot")

        stored = sorted(conn.execute(
            "SELECT msg_id, req_id, output_tokens FROM session_entries"),
            key=repr)
        assert stored == claude_oracle.rows()
        codex_rows = sorted(
            (p, int(o), int(i), k) for p, o, i, k in conn.execute(
                "SELECT source_path, line_offset, input_tokens, account_key "
                "FROM codex_session_entries"))
        assert codex_rows == codex_oracle.rows()
    finally:
        conn.close()
        fse.set_backend(None)


def _failing_scandir(monkeypatch, directory, failure):
    """``os.scandir`` of ``directory`` fails with ``EIO``: at the listing
    (``listing``) or after yielding its entries (``midway``)."""
    import errno
    real = os.scandir
    target = os.fspath(directory)

    class Midway:
        def __init__(self, entries):
            self.entries = entries

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.entries.close()
            return False

        def __iter__(self):
            yield from self.entries
            raise OSError(errno.EIO, "Input/output error", target)

    def scandir(path="."):
        if os.fspath(path) == target:
            if failure == "listing":
                raise OSError(errno.EIO, "Input/output error", target)
            return Midway(real(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)


@pytest.mark.parametrize("failure", ["permission", "listing", "midway"])
def test_a_full_walk_meeting_an_unreadable_directory_withholds_its_ack(
        live, failure):
    """Detects (ruling 4, F23 access): a full walk that skipped an unreadable
    directory acknowledging the journal (its sources are then never read
    until another rescan), or an `incomplete` entry a clean walk never
    clears (the provider stays on the fallback forever). #789 fix11 (3): an
    ``EIO`` listing, or one failing partway, is as incomplete as a
    ``PermissionError``."""
    live.append("a.jsonl", _assistant("m1", "r1"))
    hidden = live.project.parent / "-hidden"
    hidden.mkdir()
    (hidden / "h.jsonl").write_text(_assistant("m2", "r2", session="s-h"))
    failing = pytest.MonkeyPatch()
    if failure == "permission":
        os.chmod(hidden, 0)
    else:
        _failing_scandir(failing, hidden, failure)
    try:
        p = live.holder()
        try:
            live.sync("explicit")
        finally:
            p.release()
        assert frontier.read_durable_ack(live.conn, "claude") is None
        listed = {(e["provider"], e["reason"]) for e in
                  dp._read_coverage(live.app).get("incomplete") or ()}
        assert ("claude", "unreadable") in listed
    finally:
        os.chmod(hidden, 0o755)
        failing.undo()
    live.baseline()
    listed = {(e["provider"], e["reason"]) for e in
              dp._read_coverage(live.app).get("incomplete") or ()}
    assert ("claude", "unreadable") not in listed
    assert live.rows() == ["m1", "m2"]


def test_frontier_cursor_reads_are_counted(live):
    """Detects (ruling 2, section 5.11): a planner cursor scan the work
    counters never see, so a regression back to whole-table scans per tick
    passes every counter assertion."""
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.cache.sync_cache(live.conn)
    work = sys.modules["_lib_work_counters"]
    work.reset()
    assert frontier._source_paths(live.conn, "claude")
    assert work.snapshot()["cursor_rows"].get("session_files") == 1


def test_an_append_during_the_walk_is_targeted_next_and_one_before_is_not(
        live):
    """Detects (F21): a full walk acknowledging past a write that landed
    after its cutoff (lost until expiry when the walk missed it), or a
    cutoff captured after the walk (a pre-walk append re-targeted forever)."""
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    p = live.holder()
    try:
        live.append("a.jsonl", _assistant("m2", "r2"))     # before the cutoff
        p.upkeep()

        def during(conn, **kw):
            live.append("b.jsonl", _assistant("m3", "r3", session="s-2"))
            p.upkeep()
            return live.cache.sync_cache(conn, **kw)

        assert live.sync("explicit", sync_fn=during).plan_mode == "full"
    finally:
        p.release()
    seen = []

    def spy(conn, **kw):
        seen.append(kw.get("only_paths"))
        return live.cache.sync_cache(conn, **kw)

    result = live.sync(sync_fn=spy)
    assert result.plan_mode == "targeted"
    assert seen == [{str(live.project / "b.jsonl")}]
    assert live.rows() == ["m1", "m2", "m3"]


def test_a_lagging_transcript_consumer_resumes_from_its_own_ack(live):
    """Detects (F3): transcripts sharing accounting's position (they would
    skip what accounting read) or restarting unseeded after a lag (an
    estate walk per resume)."""
    conv = live.ns["open_conversations_db"]()
    try:
        live.append("a.jsonl", _assistant("m0", "r0"))
        live.baseline()
        live.baseline("claude", "transcripts", conn=conv)
        for i in range(1, 6):
            live.append(f"f{i}.jsonl",
                        _assistant(f"m{i}", f"r{i}", session=f"s-{i}"))
            assert live.sync().plan_mode == "targeted"
        seen = []

        def spy(c, **kw):
            seen.append(kw.get("only_paths"))
            return live.cache.sync_claude_conversations(c, **kw)

        result = live.sync(consumer="transcripts", conn=conv, sync_fn=spy)
        assert result.plan_mode == "targeted"
        assert seen == [{str(live.project / f"f{i}.jsonl")
                         for i in range(1, 6)}]
        assert {r[0] for r in conv.execute(
            "SELECT DISTINCT source_path FROM conversation_messages")} == {
            str(live.project / n) for n in
            ["a.jsonl"] + [f"f{i}.jsonl" for i in range(1, 6)]}
    finally:
        conv.close()


def test_a_consumer_killed_before_its_ack_replays_its_slice_as_no_ops(
        live, monkeypatch):
    """Detects (F4): a store commit without its ack forcing a full walk on
    restart, or the replayed slice duplicating rows."""
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    live.append("a.jsonl", _assistant("m2", "r2"))
    real = frontier.write_durable_ack
    monkeypatch.setattr(frontier, "write_durable_ack",
                        lambda *a, **k: False)          # the kill
    assert live.sync().plan_mode == "targeted"
    monkeypatch.setattr(frontier, "write_durable_ack", real)
    work = sys.modules["_lib_work_counters"]
    work.reset()
    again = live.sync()
    assert again.plan_mode == "targeted"
    assert work.snapshot().get("dir_enumerations", {}).get("claude", 0) == 0
    assert again.stats.files_processed == 0          # a no-op re-read
    assert live.rows() == ["m1", "m2"]
    assert live.sync().plan_mode == "caught_up"


def _alias_world(live, provider, monkeypatch, n=1):
    """``n`` symlinked sources inside ``provider``'s root whose targets lie
    outside every root, plus one ordinary source; returns the targets."""
    outside = live.app.parent.parent.parent / "outside"
    outside.mkdir(exist_ok=True)
    targets = []
    if provider == "claude":
        live.append("a.jsonl", _assistant("m0", "r0"), emit=False)
        for i in range(n):
            target = outside / f"t{i}.jsonl"
            target.write_text(_assistant(f"t{i}-1", f"tr{i}-1",
                                         session=f"s-t{i}"))
            os.symlink(target, live.project / f"link{i}.jsonl")
            targets.append(target)
        return targets
    home = live.app.parent.parent.parent / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    day = home / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    (home / "auth.json").write_text(_codex_auth("acct-one"))
    (day / _rollout(9)).write_text(codex_lines("sess-plain", [60]))
    for i in range(n):
        target = outside / f"r{i}.jsonl"
        target.write_text(codex_lines(f"sess-a{i}", [60]))
        os.symlink(target, day / _rollout(i + 1))
        targets.append(target)
    return targets


def _alias_rows(live, provider):
    if provider == "claude":
        return len(live.rows())
    return live.conn.execute(
        "SELECT COUNT(*) FROM codex_session_entries").fetchone()[0]


def test_an_alias_source_is_polled_and_never_withholds_the_ack(
        live, monkeypatch):
    """Detects (#789 fix4 R-ALIAS): a Claude root holding a symlinked source
    whose target lies outside it (the operator's real roots) never getting a
    baseline ack, so every one-shot walks in full forever; or an append to
    the target (which no root event names) never ingested by a covered
    plan, or re-read while it is unchanged. (A Codex alias is canonical
    Codex discovery's since #789 fix12: `test_r_alias_polls_no_codex_alias`.)"""
    (target,) = _alias_world(live, "claude", monkeypatch)
    live.baseline("claude")
    ack = frontier.read_durable_ack(live.conn, "claude")
    assert len(frontier.polled_paths(ack)) == 1
    before = _alias_rows(live, "claude")
    work = sys.modules["_lib_work_counters"]
    work.reset()
    assert live.sync(provider="claude").plan_mode == "caught_up"
    snap = work.snapshot()
    assert snap.get("dir_enumerations", {}).get("claude", 0) == 0
    assert snap.get("source_stats", {}).get("claude", 0) >= 1
    with target.open("a") as fh:
        fh.write(_assistant("t0-2", "tr0-2", session="s-t0"))
    assert live.sync(provider="claude").plan_mode == "targeted"
    assert _alias_rows(live, "claude") == before + 1
    assert live.sync(provider="claude").plan_mode == "caught_up"


def test_a_symlink_created_inside_a_root_joins_the_polled_set(live):
    """Detects (#789 fix4 R-ALIAS): a symlink made inside a covered root
    sending the provider back to full walks, or an alias found by a
    targeted plan never polled afterwards (its target's appends lost)."""
    live.append("a.jsonl", _assistant("m0", "r0"))
    live.baseline()
    outside = live.app.parent.parent.parent / "outside"
    outside.mkdir()
    target = outside / "t.jsonl"
    target.write_text(_assistant("t-1", "tr-1", session="s-t"))
    link = live.project / "link.jsonl"
    os.symlink(target, link)
    live.fake.emit(str(link), {"created", "is_symlink"})
    assert live.sync().plan_mode == "targeted"
    assert "t-1" in live.rows()
    ack = frontier.read_durable_ack(live.conn, "claude")
    assert set(frontier.polled_paths(ack)) == {str(link)}
    with target.open("a") as fh:
        fh.write(_assistant("t-2", "tr-2", session="s-t"))
    assert live.sync().plan_mode == "targeted"
    assert "t-2" in live.rows()


def test_an_alias_set_past_the_cap_falls_back(live, monkeypatch):
    """Detects (#789 fix4 R-ALIAS): an unbounded polled set (every plan
    would stat it), instead of the provider falling back with a closed
    reason a later walk below the cap clears."""
    _alias_world(live, "claude", monkeypatch, n=2)
    monkeypatch.setattr(frontier, "DISCOVERY_POLLED_CAP", 1)
    p = live.holder()
    try:
        live.sync("explicit")
    finally:
        p.release()
    assert frontier.read_durable_ack(live.conn, "claude") is None
    listed = {(e["provider"], e["reason"]) for e in
              dp._read_coverage(live.app).get("incomplete") or ()}
    assert ("claude", "too_many_aliases") in listed
    monkeypatch.setattr(frontier, "DISCOVERY_POLLED_CAP", 2)
    live.baseline()
    listed = {(e["provider"], e["reason"]) for e in
              dp._read_coverage(live.app).get("incomplete") or ()}
    assert ("claude", "too_many_aliases") not in listed


def test_an_alias_free_root_polls_nothing(live):
    """Detects (#789 fix4 R-ALIAS): polling cost (a stat or a wake) charged
    to a user without any symlinked source, whose idle bound must stay
    zero."""
    live.append("a.jsonl", _assistant("m0", "r0"))
    live.baseline()
    ack = frontier.read_durable_ack(live.conn, "claude")
    assert frontier.polled_paths(ack) == {}
    work = sys.modules["_lib_work_counters"]
    work.reset()
    assert live.sync().plan_mode == "caught_up"
    assert work.snapshot().get("source_stats", {}).get("claude", 0) == 0


def test_the_claude_hook_child_carries_an_outstanding_path_forward(
        live, monkeypatch):
    """Detects (§5.8, D11): a Claude hook child that walks the estate in full
    whenever its covered targeted read leaves a path outstanding (every hook
    then pays the walk), instead of carrying the path to the next plan."""
    import argparse
    import builtins
    record = sys.modules["_cctally_record"]
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    src = live.append("a.jsonl", _assistant("m2", "r2"))
    replace_next = [True]

    def replacing_open(file, mode="r", *args, **kwargs):
        if (replace_next[0] and "b" in mode
                and os.fspath(file) == str(src)):
            replace_next[0] = False
            fresh = src.with_name(src.name + ".new")
            fresh.write_bytes(src.read_bytes())
            os.replace(fresh, src)
        return builtins.open(file, mode, *args, **kwargs)

    monkeypatch.setattr(live.cache, "open", replacing_open, raising=False)
    calls = []
    real = live.ns["sync_cache"]

    def recording(conn, **kw):
        stats = real(conn, **kw)
        calls.append(kw.get("only_paths"))
        return stats

    monkeypatch.setitem(live.ns, "sync_cache", recording)
    monkeypatch.setattr(record, "_hook_tick_read_stdin_event",
                        lambda *a, **k: {"event": "Stop", "session_id": "s",
                                         "transcript_path": "", "cwd": ""})
    assert live.ns["cmd_hook_tick"](argparse.Namespace(
        explain=False, foreground=True, no_oauth=True, throttle_seconds=None,
        event=None, mock_oauth_response=None, source=None)) == 0
    assert len(calls) == 1 and calls[0], calls
    ack = frontier.read_durable_ack(live.conn, "claude")
    assert ack.outstanding == frozenset({str(src)})


def test_the_budgeted_targeted_codex_leg_orders_the_active_transcript_first(
        live, monkeypatch):
    """Detects (§5.8): a budgeted covered hook whose budget runs out on
    other targets before the active transcript (live numbers lag)."""
    from _codex_zstd_fixtures import token_records, write_rollout
    home = live.app.parent.parent.parent / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    day = home / "sessions" / "2026" / "07" / "20"
    first, active = day / _rollout(1), day / _rollout(2)
    write_rollout(first, token_records(1, session_id="first"))
    write_rollout(active, token_records(2, session_id="active"))
    files = live.cache._qualify_codex_targets({str(first), str(active)})
    ordered = live.cache._order_codex_targets(files, str(active))
    assert [str(f.source_path) for f in ordered][0] == str(active)
    unchanged = live.cache._order_codex_targets(
        files, str(live.app.parent / "elsewhere.jsonl"))
    assert unchanged == files


# ── per-file residuals never withhold a transcripts ack (#789 fix8) ────────

@pytest.fixture
def conv_store(tmp_path, monkeypatch):
    """A plan-level conversation store (`ConversationSyncFrontier`) with the
    cache module loaded, so a result goes through the real
    `discovery_complete` the dashboard calls. The residual cadence clock is
    pinned through ``now``."""
    from conftest import load_script
    monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
    load_script()
    s = Store(pathlib.Path(os.path.realpath(tmp_path)),
              consumer="conversation")
    now = [1000.0]
    monkeypatch.setattr(frontier, "_discovery_clock", lambda: now[0],
                        raising=False)
    yield s, sys.modules["_cctally_cache"], now
    s.conn.close()
    fse.set_backend(None)


def _full_plan(store, provider):
    plan = store.plan(provider, coverage=dp.Coverage(
        frozenset(), {}, {provider: "no_baseline"}, None))
    ledger = frontier.read_ledger_state(store.app)
    return frontier.replace(plan, mode="full", discovery=frontier.replace(
        plan.discovery, cutoff=(ledger.epoch, ledger.sequence)))


def _claude_residual_stats(cache, *, total, failed=(), **extra):
    """A Claude transcripts pass's stats as `sync_conversations` reports
    them: ``failed`` files named behind ``files_failed``, every other census
    file processed."""
    stats = cache.IngestStats()
    stats.files_total = total
    stats.files_processed = total - len(failed)
    stats.files_failed = len(failed)
    stats.failed_paths = set(failed)
    for name, value in extra.items():
        setattr(stats, name, value)
    return stats


def _claude_sources(store, n):
    return [str(store.write(store.claude / "p1" / f"r{i}.jsonl"))
            for i in range(1, n + 1)]


def _claude_conv_cursor(store, path):
    """The transcripts cursor row a complete read of ``path`` leaves."""
    st = os.stat(path)
    store.conn.execute(
        "INSERT OR REPLACE INTO conversation_source_files(path,"
        " size_bytes, mtime_ns, last_byte_offset) VALUES(?, ?, ?, ?)",
        (str(path), st.st_size, st.st_mtime_ns, st.st_size))


def test_transcripts_residuals_are_retargeted_on_a_record_or_after_60s(
        conv_store):
    """Detects (#789 fix8 R-BARRIER cadence): a residual path (one no read
    can finish now) targeted by every 5 s covered plan, which re-reads the
    same failed source forever; or a residual never retried."""
    store, cache, now = conv_store
    residual, other = _claude_sources(store, 2)
    for path in (residual, other):
        _claude_conv_cursor(store, path)
    plan = _full_plan(store, "claude")
    cache.discovery_complete(
        store.owner, "claude", "transcripts", store.conn, plan,
        _claude_residual_stats(cache, total=2, failed=[residual]))
    assert residual in frontier.read_durable_ack(store.conn,
                                                 "claude").outstanding
    now[0] += 5
    assert store.plan("claude").mode == "caught_up"
    store.change("claude", residual)
    named = store.plan("claude")
    assert (named.mode, named.paths) == ("targeted", frozenset({residual}))
    cache.discovery_complete(
        store.owner, "claude", "transcripts", store.conn, named,
        _claude_residual_stats(cache, total=1, failed=[residual]))
    now[0] += 10
    assert store.plan("claude").mode == "caught_up"
    now[0] += 50
    due = store.plan("claude")
    assert (due.mode, due.paths) == ("targeted", frozenset({residual}))
    cache.discovery_complete(
        store.owner, "claude", "transcripts", store.conn, due,
        _claude_residual_stats(cache, total=1, failed=[residual]))
    now[0] += 1
    assert store.plan("claude").mode == "caught_up"
    del other


def test_a_residual_only_targeted_pass_never_escalates_to_full(conv_store):
    """Detects (#789 fix8 R-BARRIER escalation): a covered targeted pass
    whose only leftovers are per-file residuals treated as uncertified, so
    after 120 s the next plan walks every source (`targeted_uncertified`),
    and the walk's own residual re-arms it: a forced full that loops."""
    store, cache, now = conv_store
    failed, appended = _claude_sources(store, 2)
    cache.discovery_complete(
        store.owner, "claude", "transcripts", store.conn,
        _full_plan(store, "claude"), _claude_residual_stats(cache, total=2))
    store.change("claude", failed)
    store.change("claude", appended)
    plan = store.plan("claude")
    assert plan.mode == "targeted"
    frontier._escalation(store.owner)["claude"] = {
        "since": __import__("time").monotonic() - 500.0}
    cache.discovery_complete(
        store.owner, "claude", "transcripts", store.conn, plan,
        _claude_residual_stats(cache, total=2, failed=[failed]))
    nxt = store.plan("claude")
    assert nxt.reason != "targeted_uncertified"
    assert nxt.mode != "full", nxt.reason
    assert failed in frontier.read_durable_ack(store.conn,
                                               "claude").outstanding


@pytest.mark.parametrize("withheld", [
    {"deferred_reason": "rebuild_pending"},
    {"deferred_reason": "pricing_refused"},
    {"deferred_reason": "insufficient_free_space"},
    {"maintenance_failed": True},
    {"prune_refused": True},
    {"prune_debt_pending": 3},
    {"lock_contended": True},
    {"budget_exhausted": True},
])
def test_a_pass_level_deferral_still_withholds_the_transcripts_ack(
        conv_store, withheld):
    """Detects (#789 fix8 R-BARRIER boundary): the residual rule widened to
    pass-level deferrals (a pending rebuild, a refused pricing write, too
    little free space, a maintenance failure, a refused prune or prune debt,
    contention or an exhausted budget), which would acknowledge a store the
    pass did not bring up to date."""
    store, cache, now = conv_store
    failed, other = _claude_sources(store, 2)
    cache.discovery_complete(
        store.owner, "claude", "transcripts", store.conn,
        _full_plan(store, "claude"),
        _claude_residual_stats(cache, total=2, failed=[failed], **withheld))
    assert frontier.read_durable_ack(store.conn, "claude") is None
    del other


#: #1195: the ledger record a refused Claude accounting walk appends, written
#: raw so that a ledger reader without the reason still sees it.
_INTERRUPTED = {"provider": "claude", "path": "", "v": frontier.REGISTRY_FORMAT,
                "kind": "rescan", "reason": "interrupted"}


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("provider,evidence,expected", [
    ("claude", True, "targeted"), ("claude", False, "source_replaced")])
def test_a_covered_same_size_change_reaches_the_resolver_not_a_rebuild(
        conv_store, provider, evidence, expected, interrupted):
    """Detects (#789 fix8 R-REPLACED): a covered Claude transcripts plan
    turning a change record for a same-size, new-mtime source whose cursor
    row carries the §5.6 evidence into ``full`` / ``source_replaced``, which
    the dashboard runs as a from-zero rebuild of the whole provider's
    transcript store (minutes of CPU, and a `conversation_rebuild_*_pending`
    marker an interrupted rebuild leaves behind); the Claude resolver hashes
    the whole committed prefix, so its targeted read finds a rewrite. (Codex
    plans no covered transcripts pass since #789 fix12.)

    #1195 T3s conversation isolation: a refused Claude accounting walk's
    ``rescan``/``interrupted`` record in the same slice is the accounting
    consumer's alone; a transcripts plan that turned it into
    ``discovery_rescan:interrupted`` would replace a targeted resolver read
    (and the ``source_replaced`` decision) with a weaker full pass."""
    store, cache, now = conv_store
    store.baseline(provider)
    if provider == "claude":
        src = store.write(store.claude / "p1" / "s.jsonl", '{"a":1}\n')
        table = "conversation_source_files"
    else:
        src = store.write(store.day / _rollout(), '{"a":1}\n')
        table = "codex_conversation_source_files"
    st = src.stat()
    store.conn.execute(
        f"INSERT INTO {table}(path, size_bytes, mtime_ns, last_byte_offset,"
        " source_ctime_ns) VALUES(?, ?, ?, ?, ?)",
        (str(src), st.st_size, st.st_mtime_ns - 5_000_000, st.st_size,
         st.st_ctime_ns if evidence else None))
    if provider == "codex" and evidence:
        store.conn.execute(
            f"UPDATE {table} SET head_sha256='h', tail_sha256='t'"
            " WHERE path=?", (str(src),))
    store.change(provider, src)
    if interrupted:
        frontier.write_registry(store.app, records=[dict(_INTERRUPTED)])
    plan = store.plan(provider)
    if expected == "targeted":
        assert (plan.mode, plan.paths) == ("targeted", frozenset({str(src)}))
    else:
        assert (plan.mode, plan.reason) == ("full", "source_replaced")


@pytest.mark.parametrize("change", ["append", "same_size_replacement"])
def test_1195_the_native_transcripts_route_keeps_evaluating_past_the_record(
        live, change):
    """#1195 T3s conversation isolation, native ticket route (the
    dashboard's `ConversationSyncFrontier.plan_provider`). Detects: a
    refused Claude accounting walk's ``rescan``/``interrupted`` record (an
    empty path) planning the transcripts consumer ``full`` /
    ``ambiguous_activity`` (a whole-estate transcript pass) instead of the
    targeted read of the transcript that changed, and an acknowledgement
    that advances before that transcript's new content is in the store.
    The same-size replacement (the #789 fix8 regression shape: same size,
    new mtime) must still replace the transcript's content."""
    cache = live.cache
    conv = live.ns["open_conversations_db"]()
    producer = live.holder()
    try:
        owner = cache._discovery_owner("transcripts")
        roots = cache._discovery_roots("claude")
        live.append("a.jsonl", _assistant("m1", "r1"))
        producer.upkeep()
        cutoff = owner.capture_cutoff()
        assert owner.plan_provider("claude", conv, roots=roots).mode == "full"
        cache.discovery_sync(conv, "claude", "transcripts", role="holder")
        assert owner.seed_provider("claude", conv, roots=roots, trusted=True,
                                   cutoff=cutoff)
        if change == "append":
            path = live.append("a.jsonl", _assistant("m2", "r2"))
            expected = {"m1", "m2"}
        else:
            path = live.project / "a.jsonl"
            replacement = _assistant("m9", "r9")
            assert len(replacement) == path.stat().st_size, "premise"
            st = path.stat()
            path.write_text(replacement)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            assert path.stat().st_size == st.st_size
            live.fake.emit(str(path), {"modified", "is_file"})
            expected = {"m9"}
        producer.upkeep()
        frontier.write_registry(live.app, records=[dict(_INTERRUPTED)])
        cutoff = owner.capture_cutoff()
        plan = owner.plan_provider("claude", conv, roots=roots)
        assert plan.reason not in ("ambiguous_activity",
                                   "discovery_rescan:interrupted"), plan
        if change == "append":
            assert (plan.mode, plan.paths) == (
                "targeted", frozenset({str(path)}))
        else:
            assert (plan.mode, plan.paths) in (
                ("targeted", frozenset({str(path)})),
                ("full", frozenset())), plan
        cache.discovery_sync(
            conv, "claude", "transcripts", role="holder",
            **({"only_paths": set(plan.paths)} if plan.mode == "targeted"
               else {}))
        messages = {msg for (msg,) in conv.execute(
            "SELECT msg_id FROM conversation_messages")}
        assert expected <= messages, messages
        if change != "append":
            assert "m1" not in messages, messages
        # The acknowledgement advances only at the commit, after the content.
        assert owner.plan_provider("claude", conv, roots=roots).mode != (
            "caught_up")
        owner.commit_provider(plan, conv, roots=roots, trusted=True,
                              cutoff=cutoff)
        assert owner.plan_provider("claude", conv, roots=roots).mode == (
            "caught_up")
    finally:
        producer.release()
        conv.close()


# ── #1195 T3s: the durable full-walk trigger of a refused Claude walk ──────


def _1195_interrupted(app) -> list:
    from test_901_sync_transactions import _activity_tickets
    return [t for t in _activity_tickets(pathlib.Path(app))
            if (t.get("provider"), t.get("kind"), t.get("reason"))
            == ("claude", "rescan", "interrupted")]


def _1195_marker(path) -> "tuple | None":
    fresh = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return fresh.execute(
            "SELECT value FROM cache_meta "
            "WHERE key = 'claude_ingest_walk_complete'").fetchone()
    finally:
        fresh.close()


@pytest.mark.parametrize("variant", [
    "held", "released", "failed_withdrawal", "ledger_oserror",
    "malformed_ledger"])
def test_1195_a_refused_full_walk_leaves_a_durable_full_walk_trigger(
        live, monkeypatch, capsys, variant):
    """#1195 T3s (A4), accounting rows. Detects: a full walk refused by an
    exhausted cache.db wait that leaves the walk-complete marker vouching for
    it with nothing else pending, so the accounting consumer's next plan is
    ``caught_up`` and a retained source's unapplied bytes (no change record
    of their own) are never read; a refusal whose lock was released before
    the cleanup that writes a record instead of withdrawing; a non-busy
    withdrawal failure that writes no record; a ledger append failure that
    replaces the typed busy; a malformed ledger that loses the record (or
    whose repair leaves the next plan covered); and a record that the next
    complete walk does not consume.

    ``ledger_oserror`` is residual R2, the one case A4 excludes: the marker
    could not be withdrawn and the record could not be written, so nothing
    durable is left and the next one-shot plan is ``caught_up`` with the
    unapplied bytes of the refused batch unread. The row pins exactly that
    state (and that an explicit walk still converges) rather than a trigger
    the store does not have."""
    from test_901_sync_transactions import (
        _1195_BUSY_MS, _1195_error, _1195_spy_cache_connections,
        _busy_cache_policy, _CacheWriter, _StatementSpy)

    cache = live.cache
    monkeypatch.setattr(cache, "CLAUDE_ACCOUNTING_BATCH_FILES", 1)
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    # Retained sources with unapplied bytes and no change record of their
    # own: the covered plan answers caught_up.
    live.append("a.jsonl", _assistant("m2", "r2"), emit=False)
    live.append("b.jsonl", _assistant("m3", "r3", session="s-2"), emit=False)
    assert live.sync().plan_mode == "caught_up"
    ack = frontier.read_durable_ack(live.conn, "claude")
    if variant == "malformed_ledger":
        frontier.activity_marker_path(live.app).write_text("{not a record\n")
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(live.core.CACHE_DB_PATH)
    state: dict = {}

    def on_commit(paths):
        if "first" not in state:
            state["first"] = paths
            writer.hold()

    def before(conn, sql):
        if (variant == "failed_withdrawal" and "first" in state
                and sql.startswith("DELETE FROM cache_meta")):
            raise _1195_error("ioerr")

    spy.on_commit, spy.before = on_commit, before
    if variant in ("released", "failed_withdrawal"):
        spy.on_busy = writer.release
    if variant == "ledger_oserror":
        real = frontier.write_registry

        def failing(app_dir, **kw):
            if any(r.get("reason") == "interrupted"
                   for r in kw.get("records") or ()):
                raise OSError("the ledger is unwritable")
            return real(app_dir, **kw)

        monkeypatch.setattr(frontier, "write_registry", failing)
    capsys.readouterr()
    try:
        conn = live.ns["open_cache_db"]()
        try:
            with pytest.raises(cache.ClaudeCacheBusy):
                stats = cache.sync_cache(conn)
                pytest.fail(f"the busy did not refuse: {stats}")
        finally:
            conn.close()
    finally:
        writer.close()
    spy.on_commit = spy.before = spy.on_busy = None
    err = capsys.readouterr().err
    records = _1195_interrupted(live.app)
    marker = _1195_marker(live.core.CACHE_DB_PATH)
    if variant == "ledger_oserror":
        # R2: the marker could not be withdrawn and the record not written,
        # so the store keeps no trigger: the next one-shot trusts the
        # refused walk and leaves its unapplied bytes unread.
        assert "could not record an interrupted Claude walk" in err, err
        assert (marker is not None, records) == (True, [])
        monkeypatch.setattr(frontier, "write_registry", real)
        assert frontier.read_durable_ack(live.conn, "claude") == ack
        assert live.sync().plan_mode == "caught_up"
        partial = live.rows()
        assert "m1" in partial and len(partial) < 3, partial
        # Only an explicit (or otherwise triggered) full walk recovers it.
        live.baseline()
        assert live.rows() == ["m1", "m2", "m3"]
        return
    if variant == "malformed_ledger":
        # The repair rotates the ledger (possibly into a new epoch) and
        # appends the record: whatever the next plan's reason, it walks.
        assert marker is not None and len(records) == 1, records
        assert frontier.read_durable_ack(live.conn, "claude") == ack
        first = live.sync()
        assert first.plan_mode == "full", first
        assert live.rows() == ["m1", "m2", "m3"]
        assert live.sync().plan_mode == "caught_up"
        return
    if variant == "released":
        assert (marker, records) == (None, [])
    else:
        assert marker is not None and len(records) == 1, records
        assert (records[0]["epoch"], records[0]["seq"] > ack.sequence) == (
            ack.epoch, True), (records, ack)
    plans: list = []
    real_plan = frontier.plan_discovery

    def recording(*args, **kwargs):
        plan = real_plan(*args, **kwargs)
        plans.append(plan)
        return plan

    monkeypatch.setattr(frontier, "plan_discovery", recording)
    assert live.sync().plan_mode == "full"
    if variant == "released":
        assert plans[0].reason != "discovery_rescan:interrupted", plans[0]
    else:
        assert plans[0].reason == "discovery_rescan:interrupted", plans[0]
    assert live.rows() == ["m1", "m2", "m3"]
    assert live.sync().plan_mode == "caught_up"


@pytest.mark.parametrize("trigger", ["rescan_dropped", "d11_fallback"])
def test_1195_t3s_a_planned_full_walk_refused_keeps_a_durable_trigger(
        live, monkeypatch, trigger):
    """#1195 T3s (A4), planned-walk rows. The full walk here is the one the
    accounting consumer's own one-shot planning chose: from a ledger
    ``rescan`` record of another reason (``dropped``), or as the D11
    fallback after a certified targeted pass whose acknowledgement already
    consumed the change record that planned it. The walk then meets a real
    exhausted cache.db wait (a competing ``BEGIN IMMEDIATE`` after its first
    batch). Detects: a refused planned walk that acknowledges or certifies
    itself (moving the acknowledgement or publication sequence past work it
    did not do); one that leaves no durable trigger once its planning
    trigger is spent, so the next plan is covered and a retained source's
    unapplied bytes (no change record of their own) are never read; and an
    ``interrupted`` record the next complete walk does not consume."""
    from test_901_sync_transactions import (
        _1195_BUSY_MS, _1195_spy_cache_connections, _busy_cache_policy,
        _CacheWriter, _StatementSpy)

    cache = live.cache
    monkeypatch.setattr(cache, "CLAUDE_ACCOUNTING_BATCH_FILES", 1)
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    # Retained sources with unapplied bytes and no change record of their
    # own: only a full walk reads them.
    live.append("a.jsonl", _assistant("m2", "r2"), emit=False)
    live.append("b.jsonl", _assistant("m3", "r3", session="s-2"), emit=False)
    if trigger == "rescan_dropped":
        frontier.write_registry(
            live.app, records=(frontier.rescan_record("claude", "dropped"),))
    else:
        # A change record the targeted pass reads and acknowledges.
        changed = live.append("c.jsonl", _assistant("m4", "r4",
                                                     session="s-3"))
    before = _1195_ack_state(live.core.CACHE_DB_PATH)
    assert before[0] is not None
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(live.core.CACHE_DB_PATH)
    state: dict = {}
    plans: list = []
    real_plan = frontier.plan_discovery

    def recording(*args, **kwargs):
        plan = real_plan(*args, **kwargs)
        plans.append(plan)
        return plan

    def on_commit(paths):
        if state.get("full") and "held" not in state:
            state["held"] = list(paths)
            writer.hold()

    def sync_fn(conn, **kwargs):
        if trigger == "d11_fallback" and kwargs.get("only_paths"):
            # The targeted pass: certified, with its own path outstanding
            # (D11 sends a reporting one-shot on to the full path).
            stats = cache.sync_cache(conn, **kwargs)
            stats.outstanding_paths = frozenset({str(changed)})
            return stats
        # The full walk: everything acknowledged so far is the baseline the
        # refusal must leave in place.
        state["full"] = True
        state["ack_at_walk"] = _1195_ack_state(live.core.CACHE_DB_PATH)
        return cache.sync_cache(conn, **kwargs)

    spy.on_commit = on_commit
    monkeypatch.setattr(frontier, "plan_discovery", recording)
    conn = live.ns["open_cache_db"]()
    try:
        with pytest.raises(cache.ClaudeCacheBusy) as info:
            result = live.sync(conn=conn, sync_fn=sync_fn)
            pytest.fail(f"the planned walk's busy did not refuse: {result}")
        assert (info.value.store, info.value.reason) == ("cache", "busy")
    finally:
        writer.close()
        conn.close()
    spy.on_commit = None
    monkeypatch.setattr(frontier, "plan_discovery", real_plan)
    assert "held" in state, "the planned full walk never committed a batch"
    if trigger == "rescan_dropped":
        # The planner chose this walk from the `dropped` record.
        assert (plans[0].mode, plans[0].reason) == (
            "full", "discovery_rescan:dropped"), plans[0]
        assert state["ack_at_walk"] == before
    else:
        # The targeted pass was planned, run and acknowledged first.
        assert plans[0].mode == "targeted", plans[0]
        assert str(changed) in plans[0].paths
        targeted_ack = state["ack_at_walk"][0]
        assert targeted_ack.sequence > before[0].sequence
        assert str(changed) in targeted_ack.outstanding
    # No acknowledgement or certification of the refused walk itself.
    after = _1195_ack_state(live.core.CACHE_DB_PATH)
    assert after == state["ack_at_walk"], (after, state["ack_at_walk"])
    records = _1195_interrupted(live.app)
    assert len(records) == 1 and records[0]["seq"] > after[0].sequence, (
        records, after)
    expected = ["m1", "m2", "m3"] + (["m4"] if trigger == "d11_fallback"
                                     else [])
    assert len(live.rows()) < len(expected), live.rows()
    # The next accounting plan walks, whatever its reason; it converges and
    # its acknowledgement consumes every pending record.
    nxt = live.sync()
    assert nxt.plan_mode == "full", nxt
    assert live.rows() == expected
    assert live.sync().plan_mode == "caught_up"


def _1195_readiness(path) -> "tuple | None":
    import _cctally_db

    fresh = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return _cctally_db.accounting_provider_readiness(fresh, "claude")
    finally:
        fresh.close()


@pytest.mark.parametrize("variant", ["held", "armed_wipe"])
def test_1195_t3s_a_refused_walk_keeps_rebuild_token_readiness(
        live, monkeypatch, variant):
    """#1195 T3s (A4), armed-store rows. Detects: a refused full walk on an
    armed store that changes Claude's readiness (a held refusal flipping a
    ready provider, or a refused rebuild settling a wipe it never refilled,
    so the read model serves an empty provider as ready); a later walk that
    cannot settle the refused wipe's token; and an acknowledgement refused
    after a successful settlement that reverts it."""
    from test_901_sync_transactions import (
        _1195_BUSY_MS, _1195_spy_cache_connections, _busy_cache_policy,
        _CacheWriter, _StatementSpy)
    import _cctally_read_model_owner as rmo

    cache = live.cache
    db = live.core.CACHE_DB_PATH
    monkeypatch.setattr(cache, "CLAUDE_ACCOUNTING_BATCH_FILES", 1)
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    assert rmo.arm_owner_phase(live.conn).armed
    before = _1195_readiness(db)
    assert before is not None and before[0] == "ready", before
    live.append("a.jsonl", _assistant("m2", "r2"), emit=False)
    live.append("b.jsonl", _assistant("m3", "r3", session="s-2"), emit=False)
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(db)

    def on_commit(paths):
        writer.hold()

    spy.on_commit = on_commit
    try:
        conn = live.ns["open_cache_db"]()
        try:
            with pytest.raises(cache.ClaudeCacheBusy):
                stats = cache.sync_cache(
                    conn, rebuild=(variant == "armed_wipe"))
                pytest.fail(f"the busy did not refuse: {stats}")
        finally:
            conn.close()
    finally:
        writer.close()
    spy.on_commit = None
    refused = _1195_readiness(db)
    if variant == "held":
        assert refused == before, (refused, before)
    else:
        assert refused[0] == "rebuilding" and refused[1] not in (
            None, before[1]), (refused, before)
        # The next walk settles the matching token, and its acknowledgement
        # then meets the lock: the settlement stands.
        ack_writer = _CacheWriter(db)
        real_write = frontier.write_durable_ack

        def held_write(*args, **kwargs):
            ack_writer.hold()
            return real_write(*args, **kwargs)

        monkeypatch.setattr(frontier, "write_durable_ack", held_write)
        try:
            with pytest.raises(cache.ClaudeCacheBusy):
                result = live.sync()
                pytest.fail(f"the acknowledgement's busy did not refuse: "
                            f"{result}")
        finally:
            ack_writer.close()
        monkeypatch.setattr(frontier, "write_durable_ack", real_write)
        settled = _1195_readiness(db)
        assert settled[:2] == ("ready", refused[1]), (settled, refused)
    live.sync()
    assert live.rows() == ["m1", "m2", "m3"]
    assert _1195_readiness(db)[0] == "ready"
    assert live.sync().plan_mode == "caught_up"


# ── #1195 T9: the Claude accounting adapter's own reads and writes ─────────


def _1195_ack_state(path) -> tuple:
    """The stored acknowledgement and publication sequence, read through a
    fresh read-only connection."""
    fresh = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return (frontier.read_durable_ack(fresh, "claude"),
                frontier._meta_value(
                    fresh, frontier.DISCOVERY_PUBLICATION_SEQ_KEY))
    finally:
        fresh.close()


def _1195_spy_issuers(depth: int = 6) -> tuple:
    from test_901_sync_transactions import _1195_SPY_FRAMES

    names: list = []
    frame = sys._getframe(2)   # past the test's own ``before`` hook
    while frame is not None and len(names) < depth:
        if frame.f_code.co_name not in _1195_SPY_FRAMES or names:
            names.append(frame.f_code.co_name)
        frame = frame.f_back
    return tuple(names)


#: (row, issuers, store change before the sync, how the busy arrives).
#: ``issuers`` is the exact innermost chain of the statement the busy hits:
#: republishing and the planner read the same keys first.
_1195_T9_ROWS = [
    ("population_creation", None, "population", "contention"),
    ("ack_acquisition", None, "changed", "contention"),
    ("ack_reread_in_write", ("_meta_value", "read_durable_ack",
                             "write_durable_ack"), "changed", "injected"),
    ("ack_unchanged_read", ("_meta_value", "read_durable_ack",
                            "_ack_unchanged"), "changed", "injected"),
    ("ack_unchanged_schema", ("_schema_identity", "_ack_unchanged"),
     "idle", "injected"),
    ("ack_unchanged_population", ("_meta_value", "_ack_unchanged"),
     "idle", "injected"),
    ("planner_ack_read", ("_meta_value", "read_durable_ack",
                          "plan_discovery"), "idle", "injected"),
    ("coverage_read", ("_meta_value", "coverage_proven"), "idle",
     "injected"),
    ("republish_metadata_read", ("_meta_value", "republish_ack"), "idle",
     "best_effort"),
]


@pytest.mark.parametrize("row,issuers,change,arrival", _1195_T9_ROWS,
                         ids=[r[0] for r in _1195_T9_ROWS])
def test_1195_t9_a_busy_in_the_adapter_refuses_without_acknowledging(
        live, monkeypatch, row, issuers, change, arrival):
    """#1195 T9 (A5, §6.7). Detects: a Claude accounting one-shot whose
    population creation, acknowledgement write or correctness read meets an
    exhausted cache.db wait and either reads it as absence (no baseline, a
    stale acknowledgement, an unseeded store) or acknowledges anyway, so a
    report prints after a store read that never happened or the
    acknowledgement moves past work the walk did not do. Each refusal leaves
    the prior acknowledgement, its outstanding set and the publication
    sequence unchanged. The publication-metadata read of `republish_ack`
    stays best-effort."""
    from test_901_sync_transactions import (
        _1195_BUSY_MS, _1195_error, _1195_spy_cache_connections,
        _busy_cache_policy, _CacheWriter, _StatementSpy)

    cache = live.cache
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    if change == "population":
        live.conn.execute(
            "DELETE FROM cache_meta WHERE key = ?",
            (frontier.discovery_population_key("claude"),))
        live.conn.commit()
    elif change == "changed":
        live.append("a.jsonl", _assistant("m2", "r2"))
    before = _1195_ack_state(live.core.CACHE_DB_PATH)
    assert before[0] is not None
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(live.core.CACHE_DB_PATH)
    state: dict = {}

    def before_statement(conn, sql):
        if issuers is None or "hit" in state:
            return
        if _1195_spy_issuers()[:len(issuers)] == issuers:
            state["hit"] = sql
            raise _1195_error("busy")

    spy.before = before_statement
    if row == "population_creation":
        writer.hold()
    elif row == "ack_acquisition":
        real_write = frontier.write_durable_ack

        def held_write(*args, **kwargs):
            state["hit"] = "write_durable_ack"
            writer.hold()
            return real_write(*args, **kwargs)

        monkeypatch.setattr(frontier, "write_durable_ack", held_write)
    conn = live.ns["open_cache_db"]()
    try:
        if arrival == "best_effort":
            live.sync(conn=conn)
        else:
            with pytest.raises(cache.ClaudeCacheBusy) as info:
                result = live.sync(conn=conn)
                pytest.fail(f"the {row} busy did not refuse: {result}")
            assert (info.value.store, info.value.reason) == ("cache", "busy")
    finally:
        writer.close()
        conn.close()
    if row == "population_creation":
        state["hit"] = "ensure_population"
    assert "hit" in state, f"the {row} statement never ran"
    if arrival != "best_effort":
        assert _1195_ack_state(live.core.CACHE_DB_PATH) == before


def test_1195_t9_a_targeted_ack_before_a_refused_full_fallback_stands(
        live, monkeypatch):
    """#1195 T9 (A5, §6.7 unit of failure). Detects: a one-shot whose
    certified targeted pass was acknowledged (with a path still outstanding)
    and whose same-invocation full fallback meets an exhausted cache.db
    wait, but which either prints from the stopped full walk or rolls the
    targeted acknowledgement back; the targeted acknowledgement stands and
    the report refuses."""
    from test_901_sync_transactions import (
        _1195_BUSY_MS, _busy_cache_policy, _CacheWriter)

    cache = live.cache
    live.append("a.jsonl", _assistant("m1", "r1"))
    live.baseline()
    held = live.append("b.jsonl", _assistant("m2", "r2", session="s-2"))
    before = _1195_ack_state(live.core.CACHE_DB_PATH)
    _busy_cache_policy(monkeypatch, _1195_BUSY_MS)
    writer = _CacheWriter(live.core.CACHE_DB_PATH)
    calls: list = []

    def sync_fn(conn, **kwargs):
        calls.append(kwargs.get("only_paths"))
        if len(calls) == 1:
            stats = cache.sync_cache(conn, **kwargs)
            stats.outstanding_paths = frozenset({str(held)})
            return stats
        writer.hold()
        return cache.sync_cache(conn, **kwargs)

    try:
        with pytest.raises(cache.ClaudeCacheBusy):
            result = live.sync(sync_fn=sync_fn)
            pytest.fail(f"the full fallback's busy did not refuse: {result}")
    finally:
        writer.close()
    assert len(calls) == 2 and calls[0], calls
    ack, pub = _1195_ack_state(live.core.CACHE_DB_PATH)
    assert ack.sequence > before[0].sequence, (ack, before)
    assert str(held) in ack.outstanding
    assert int(pub) == int(before[1]) + 1


# ── #789 fix9: Codex replacements, ack races and residual rules ───────────

_SESSION_A = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0a01"
_SESSION_B = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0a02"


def _codex_conversation_world(live, monkeypatch):
    """One plain rollout of ``_SESSION_A`` (61 turns, past both 4 KiB
    anchors) under a live CODEX_HOME, and the conversations store, read by
    a complete full sync (Codex's canonical discovery, #789 fix12)."""
    from _codex_zstd_fixtures import conversation_records, write_rollout
    home = live.app.parent.parent.parent / "codex"
    day = home / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    (home / "auth.json").write_text(_codex_auth("acct-one"))
    monkeypatch.setenv("CODEX_HOME", str(home))
    rollout = day / _rollout(1)
    write_rollout(rollout, conversation_records(
        61, session_id=_SESSION_A, label="old"))
    conv = live.ns["open_conversations_db"]()
    live.cache.sync_codex_conversations(conv)
    return rollout, conv


def _rewrite_in_place(path, data: bytes):
    """Same inode, same size, a later mtime."""
    st = path.stat()
    assert len(data) == st.st_size
    with open(path, "r+b") as fh:
        fh.write(data)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert path.stat().st_ino == st.st_ino


def _identity_replacement(original: bytes) -> bytes:
    """A same-size rollout of ``_SESSION_B`` that opens with a message
    before its first ``session_meta``."""
    from _codex_zstd_fixtures import conversation_records
    lead = {"timestamp": "2026-07-20T09:59:00.000Z", "type": "response_item",
            "payload": {"type": "message", "role": "user", "phase": "input",
                        "content": [{"type": "input_text",
                                     "text": "Prompt LEAD"}]}}
    records = [lead] + conversation_records(60, session_id=_SESSION_B,
                                            label="new")
    lines = [json.dumps(r, separators=(",", ":")) for r in records]
    body = ("\n".join(lines) + "\n").encode()
    short = len(original) - len(body)
    assert short >= 0
    lead["payload"]["content"][0]["text"] = "Prompt LEAD" + "x" * short
    lines[0] = json.dumps(lead, separators=(",", ":"))
    body = ("\n".join(lines) + "\n").encode()
    assert len(body) == len(original)
    return body


def _codex_messages(conv):
    return conv.execute(
        "SELECT conversation_key, text FROM codex_conversation_messages"
    ).fetchall()


def test_a_full_walk_never_seeds_an_anchor_replacement_with_the_old_thread(
        live, monkeypatch):
    """Detects (#789 fix9 R-REPLACED, outside covered mode): a full walk that
    re-reads a same-size, same-inode rollout from byte zero because an
    anchor changed (the §5.6 check #789 added) but seeds the parser with the
    old cursor's thread, so the replacement's leading message is filed under
    the previous conversation."""
    rollout, conv = _codex_conversation_world(live, monkeypatch)
    try:
        key_a = {k for k, _t in _codex_messages(conv)}
        assert len(key_a) == 1
        _rewrite_in_place(rollout, _identity_replacement(rollout.read_bytes()))
        live.cache.sync_codex_conversations(conv)
        rows = _codex_messages(conv)
        assert "Prompt new30" in {t for _k, t in rows}, "non-vacuity: re-read"
        assert not {k for k, _t in rows} & key_a
    finally:
        conv.close()


def test_a_failed_count_without_its_paths_withholds_the_ack():
    """Detects (#789 fix9 R-BARRIER (g)): a Claude transcripts pass's failed
    count accepted without the paths behind it (hidden behind an unrelated
    outstanding path), so the ack drops work no later plan retries."""
    stats = type("S", (), {})()
    stats.outstanding_paths = frozenset({"/a.jsonl"})   # an unrelated path
    stats.files_failed = 1
    assert frontier.conversation_residual_paths(stats) is None
    stats.failed_paths = {"/f.jsonl"}
    assert frontier.conversation_residual_paths(stats) == frozenset(
        {"/a.jsonl", "/f.jsonl"})


def _second_owner(store):
    return (frontier.DashboardIngestFrontier(store.app)
            if store.owner.CONSUMER == "accounting"
            else frontier.ConversationSyncFrontier(store.app))


def _plan_as(store, owner, provider):
    return frontier.plan_discovery(
        owner, provider, store.conn, coverage=store.coverage(),
        specs=store.specs, roots=store.roots[provider])


@pytest.mark.parametrize("consumer", ["accounting", "conversation"])
def test_a_delayed_ack_keeps_what_another_process_left_outstanding(
        tmp_path, monkeypatch, consumer):
    """Detects (#789 fix9 R-BARRIER (e)): a delayed completion overwriting an
    ack another process wrote at the same sequence, so the outstanding path
    that process recorded (a pending container, a failed read) is dropped
    without being read and its retry is lost. Accounting acks share the
    write path."""
    monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
    store = Store(pathlib.Path(os.path.realpath(tmp_path)), consumer=consumer)
    try:
        store.baseline("claude")
        src = store.write(store.claude / "p1" / "s.jsonl")
        held = str(store.write(store.claude / "p1" / "held.jsonl"))
        store.change("claude", src)
        slow = store.plan("claude")
        assert slow.mode == "targeted"
        other = _second_owner(store)
        fast = _plan_as(store, other, "claude")
        assert frontier.complete_discovery(
            other, "claude", store.conn, fast, certifiable=True,
            complete=True, outstanding_paths={held})
        assert held in frontier.read_durable_ack(store.conn,
                                                 "claude").outstanding
        assert _commit(store, slow, "claude")
        assert held in frontier.read_durable_ack(store.conn,
                                                 "claude").outstanding
    finally:
        store.conn.close()
        fse.set_backend(None)


@pytest.mark.parametrize("branch", ["full", "covered"])
def test_an_unchanged_residual_alias_waits_for_its_cadence(conv_store,
                                                           branch):
    """Detects (#789 fix9 R-BARRIER (h)): a residual symlinked source recorded
    as unread in the polled set, so every plan's alias poll re-targets it
    though its target did not change (for a Codex alias outside the roots,
    a full walk on every plan)."""
    store, cache, now = conv_store
    outside = store.base / "outside"
    outside.mkdir()
    target = outside / "t.jsonl"
    target.write_text('{"a":1}\n')
    link = store.claude / "p1" / "link.jsonl"
    os.symlink(target, link)
    observed = frontier._sp_alias_target_stat("claude", str(link))
    if branch == "full":
        plan = _full_plan(store, "claude")
        assert frontier.complete_discovery(
            store.owner, "claude", store.conn, plan, certifiable=True,
            complete=True, polled={str(link): observed},
            residual_paths={str(link)})
    else:
        store.baseline("claude")
        store.change("claude", link)
        plan = store.plan("claude")
        assert plan.mode == "targeted"
        assert _commit(store, plan, "claude", residual_paths={str(link)})
    assert str(link) in frontier.read_durable_ack(store.conn,
                                                  "claude").outstanding
    now[0] += 5
    assert store.plan("claude").mode == "caught_up"
    now[0] += 60
    due = store.plan("claude")
    assert (due.mode, due.paths) == ("targeted", frozenset({str(link)}))


# ── #789 R-HELDOPEN: held-open Codex rollouts on the fallback planner ───────
#
# Codex holds a session's rollout open across turns and appends through that
# descriptor; FSEvents posts the change only at close, so no record names a
# held-open append (`FakeFSEvents.open_writer`). Since #789 fix12 Codex is
# never covered: each dashboard owner plans Codex with its own per-consumer
# frontier (main's planner: the recently-active restat by commit time and
# the 120 s certificate expiry), and every case requires the append in BOTH
# stores before the writer closes, at the opportunity that planner gives it.

_HELD_SESSION = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff1001"
_DAY = 24 * 3600
_EXPIRY = frontier.FRONTIER_CERTIFICATE_MAX_AGE_SECONDS


def _held_turns(first: int, count: int, *, header: bool = False) -> str:
    """Turns ``first .. first+count-1`` of one rollout (with its
    ``session_meta`` when ``header``), as JSONL."""
    from _codex_zstd_fixtures import conversation_records
    records = conversation_records(first + count, session_id=_HELD_SESSION,
                                   label="h")
    body = records[1 + 4 * first:]
    if header:
        body = records[:1] + body
    return "".join(json.dumps(r, separators=(",", ":")) + "\n"
                   for r in body)


def _session(n: int) -> str:
    return _HELD_SESSION[:-1] + str(n)


def _turns_of(n: int, first: int, count: int, *, header=False) -> str:
    """`_held_turns` for the session numbered ``n``."""
    return _held_turns(first, count, header=header).replace(
        _HELD_SESSION, _session(n))


def _old(path, days=3):
    old = time.time() - days * _DAY
    os.utime(path, (old, old), follow_symlinks=False)


class HeldWorld:
    """A live CODEX_HOME and dashboard-style Codex owners for both consumers,
    each planning through its fallback entry point exactly as the
    accounting tick and the conversation pass do, beside a producer holder
    (the dashboard's, for Claude)."""

    def __init__(self, live, monkeypatch):
        self.live = live
        self.home = live.app.parent.parent.parent / "codex"
        self.day = self.home / "sessions" / "2026" / "07" / "20"
        self.day.mkdir(parents=True)
        self.archive = self.home / "archived_sessions"
        self.archive.mkdir()
        (self.home / "auth.json").write_text(_codex_auth("acct-one"))
        monkeypatch.setenv("CODEX_HOME", str(self.home))
        self.clock = [frontier._now()]
        monkeypatch.setattr(frontier, "_now", lambda: self.clock[0])
        self.conv = live.ns["open_conversations_db"]()
        self.producer = live.holder()
        self.owners = {}
        self.restart()

    def close(self):
        if self.producer is not None:
            self.producer.release()
        self.conv.close()

    def conn(self, consumer):
        return self.live.conn if consumer == "accounting" else self.conv

    def restart(self):
        """A new dashboard process: fresh consumer owners."""
        cache = self.live.cache
        self.owners = {c: cache._discovery_owner(c)
                       for c in ("accounting", "transcripts")}

    def record(self):
        """The holder records what FSEvents delivered: never a Codex
        record (#789 fix12)."""
        self.producer.upkeep()

    def step(self, consumer):
        """One iteration of a dashboard owner for Codex: capture the
        cutoff, plan with the owner's own frontier, sync what is not caught
        up, and seed or commit a certifiable result (the dashboard's
        fallback route, `_conversation_sync_pass` and the accounting
        tick)."""
        cache = self.live.cache
        conn = self.conn(consumer)
        owner = self.owners[consumer]
        assert cache._discovery_engaged(conn, "codex") is False
        roots = cache._discovery_roots("codex")
        cutoff = owner.capture_cutoff()
        plan = owner.plan_provider("codex", conn, roots=roots)
        stats = None
        if plan.mode == "targeted":
            stats = cache.discovery_sync(conn, "codex", consumer,
                                         role="holder",
                                         only_paths=set(plan.paths)).stats
        elif plan.mode == "full":
            stats = cache.discovery_sync(conn, "codex", consumer,
                                         role="holder").stats
        if consumer == "accounting":
            certifiable = frontier.provider_sync_certifiable(plan.mode, stats)
        else:
            certifiable = frontier.conversation_sync_certifiable(
                plan.mode, stats, expected_paths=len(plan.paths))
        if certifiable:
            if plan.mode == "full":
                owner.seed_provider("codex", conn, roots=roots,
                                    trusted=True, cutoff=cutoff)
            else:
                owner.commit_provider(plan, conn, roots=roots, trusted=True,
                                      cutoff=cutoff)
        return plan

    def accounting_rows(self):
        return self.live.conn.execute(
            "SELECT id, source_path, line_offset, total_tokens "
            "FROM codex_session_entries ORDER BY id").fetchall()

    def transcript_rows(self):
        return self.conv.execute(
            "SELECT rowid, conversation_key, text "
            "FROM codex_conversation_messages ORDER BY rowid").fetchall()

    def texts(self):
        return {text for _r, _k, text in self.transcript_rows()}

    def cool(self, days=3):
        """Make every committed read old by cctally's own commit time (and
        every rollout old by mtime), so the recently-active restat names
        none of them."""
        old = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)
        self.live.conn.execute(
            "UPDATE codex_session_files SET last_ingested_at=?",
            (old.isoformat(),))
        self.live.conn.commit()
        self.conv.execute(
            "UPDATE codex_conversation_source_files SET last_ingested_at=?",
            (old.isoformat(),))
        self.conv.commit()
        for rollout in list(self.day.iterdir()) + list(self.archive.iterdir()):
            _old(rollout, days)

    def settle(self, max_plans: int = 3) -> dict:
        """Close-out: each consumer reaches ``caught_up`` within
        ``max_plans`` plans, or the helper fails (#789 fix11 (14)); returns
        each consumer's modes."""
        modes = {}
        for consumer in ("accounting", "transcripts"):
            seen = []
            for _ in range(max_plans):
                seen.append(self.step(consumer).mode)
                if seen[-1] == "caught_up":
                    break
            assert seen[-1] == "caught_up", (consumer, seen)
            modes[consumer] = seen
        return modes


@pytest.fixture
def held(live, monkeypatch):
    world = HeldWorld(live, monkeypatch)
    yield world
    world.close()


def _assert_no_replay(held, writer):
    """Close the writer, settle both consumers, restart, and require
    identical totals and row identities. A restarted owner's first plan is
    its unseeded full walk (main's planner keeps its certificate in the
    process); it must re-read nothing and settle on its next plan."""
    accounting, transcripts = held.accounting_rows(), held.transcript_rows()
    writer.close()
    held.record()
    held.clock[0] += 1
    held.settle()
    held.restart()
    held.settle(max_plans=2)
    assert held.accounting_rows() == accounting
    assert held.transcript_rows() == transcripts


def _no_codex_filesystem_records(held):
    records = frontier.read_slice(held.live.app, (
        frontier.read_ledger_state(held.live.app).epoch, 0)).records
    return [r for r in records if r.get("provider") == "codex"] == []


def test_a_held_open_append_to_a_recent_rollout_is_ingested_before_close(
        held):
    """Detects (#789 R-HELDOPEN, recent): a live Codex session's appends,
    made through the descriptor Codex holds open across turns, invisible to
    a dashboard until the writer closes, in either store (the fallback's
    recently-active restat by commit time is what finds them, with no
    FSEvents record and no hook ticket); or the close that follows or a
    restart re-reading them (a replay)."""
    held.settle()
    rollout = held.day / _rollout(1)
    writer = held.live.fake.open_writer(rollout)
    writer.write(_held_turns(0, 1, header=True))
    held.record()
    held.clock[0] += _EXPIRY        # the creation, at the expiry walk
    held.settle()
    assert len(held.accounting_rows()) == 1
    assert "Prompt h0" in held.texts()
    writer.write(_held_turns(1, 1))
    held.record()                   # FSEvents delivers nothing
    held.clock[0] += 5
    for consumer in ("accounting", "transcripts"):
        plan = held.step(consumer)
        assert (plan.mode, plan.paths) == (
            "targeted", frozenset({str(rollout)})), consumer
    assert len(held.accounting_rows()) == 2
    assert "Prompt h1" in held.texts()
    assert _no_codex_filesystem_records(held)
    _assert_no_replay(held, writer)


def test_a_cold_rollout_resumed_after_a_full_pass_is_ingested_before_close(
        held):
    """Detects (#789 R-HELDOPEN, cold): a resumed old thread (a rollout old
    by cctally's commit time and by mtime, reopened and appended through a
    held-open descriptor just after the owners' full pass) never ingested
    while the writer stays open: the certificate's expiry is the fallback's
    eligible opportunity, and both stores must commit the append there."""
    rollout = held.day / _rollout(2)
    rollout.write_text(_held_turns(0, 1, header=True))
    held.settle()
    held.cool()
    held.clock[0] += _EXPIRY
    for consumer in ("accounting", "transcripts"):
        assert held.step(consumer).mode == "full"       # the full pass
    held.cool()
    writer = held.live.fake.open_writer(rollout, create=False)
    writer.write(_held_turns(1, 1))
    held.record()
    held.clock[0] += _EXPIRY
    for consumer in ("accounting", "transcripts"):
        plan = held.step(consumer)
        assert (plan.mode, plan.reason) == (
            "full", "certificate_expired"), consumer
    assert len(held.accounting_rows()) == 2
    assert "Prompt h1" in held.texts()
    _assert_no_replay(held, writer)


def test_a_dashboard_free_one_shot_reads_a_held_open_append(held):
    """Detects (#789 R-HELDOPEN, one-shot): a `codex-daily`-style report
    trusting an earlier invocation (a covered ack, a sweep time) instead of
    running canonical discovery itself, so a held-open append made in
    between is missing from its output; or the run after close counting it
    again."""
    rollout = held.day / _rollout(3)
    rollout.write_text(_held_turns(0, 1, header=True))
    sync = held.live.sync
    assert sync(provider="codex").plan_mode == "full"
    assert sync(provider="codex", consumer="transcripts",
                conn=held.conv).plan_mode == "full"
    writer = held.live.fake.open_writer(rollout, create=False)
    writer.write(_held_turns(1, 1))
    try:
        assert sync(provider="codex").plan_mode == "full"
        assert len(held.accounting_rows()) == 2
        assert sync(provider="codex", consumer="transcripts",
                    conn=held.conv).plan_mode == "full"
        assert "Prompt h1" in held.texts()
        accounting, transcripts = (held.accounting_rows(),
                                   held.transcript_rows())
    finally:
        writer.close()
    sync(provider="codex")
    sync(provider="codex", consumer="transcripts", conn=held.conv)
    assert held.accounting_rows() == accounting
    assert held.transcript_rows() == transcripts
    assert frontier.read_durable_ack(held.live.conn, "codex") is None


def test_one_consumers_success_never_clears_the_others_held_open_work(held):
    """Detects (#789 R-HELDOPEN, deferred consumer): the transcripts
    consumer reading a held-open append (and committing what it observed)
    while accounting is deferred, after which accounting's next plan treats
    the rollout as already seen and never reads the append."""
    held.settle()
    rollout = held.day / _rollout(4)
    writer = held.live.fake.open_writer(rollout)
    writer.write(_held_turns(0, 1, header=True))
    held.record()
    held.clock[0] += _EXPIRY        # the creation, at the expiry walk
    held.settle()
    writer.write(_held_turns(1, 1))
    held.clock[0] += 5
    assert held.step("transcripts").mode == "targeted"
    assert held.step("transcripts").mode == "caught_up"
    assert "Prompt h1" in held.texts()
    held.clock[0] += 5
    plan = held.step("accounting")
    assert (plan.mode, plan.paths) == ("targeted", frozenset({str(rollout)}))
    assert len(held.accounting_rows()) == 2
    _assert_no_replay(held, writer)


def test_archived_and_compressed_rollouts_count_once_on_the_fallback(held):
    """Detects (#789 R-HELDOPEN, containers): an archived rollout or a
    `.jsonl.zst` container read under its own spelling as well as its
    logical one (duplicate usage or transcript rows across certificate
    expiries), or a held-open append to the archived rollout missed while
    its writer stays open."""
    from _codex_zstd_fixtures import compress_in_place
    archived = held.archive / _rollout(5)
    archived.write_text(_turns_of(5, 0, 1, header=True))
    packed = held.day / _rollout(6)
    packed.write_text(_turns_of(6, 0, 1, header=True))
    compress_in_place(packed)
    held.settle()
    accounting, transcripts = held.accounting_rows(), held.transcript_rows()
    assert len(accounting) == 2 and transcripts
    held.cool()
    held.clock[0] += _EXPIRY
    held.settle()
    assert held.accounting_rows() == accounting
    assert held.transcript_rows() == transcripts
    writer = held.live.fake.open_writer(archived, create=False)
    writer.write(_turns_of(5, 1, 1))
    held.clock[0] += _EXPIRY
    for consumer in ("accounting", "transcripts"):
        assert held.step(consumer).mode == "full", consumer
    assert len(held.accounting_rows()) == len(accounting) + 1
    assert "Prompt h1" in held.texts()
    _assert_no_replay(held, writer)


def test_a_rollout_under_two_spellings_is_counted_once(held):
    """Detects (#789 fix11 (1)): a Codex rollout read under a second
    spelling of one physical file. Ingest keeps the sorted-first spelling
    (an in-root symlink sorting before its target); a discovery that skips
    the link finds only the target, misses its cursor, and reads it from
    byte 0 under a second ``source_path``, double counting its usage and
    transcript rows on a quiet run."""
    target = held.day / _rollout(2)
    target.write_text(_turns_of(2, 0, 2, header=True))
    os.symlink(target.name, held.day / _rollout(1))
    held.settle()
    accounting, transcripts = held.accounting_rows(), held.transcript_rows()
    assert accounting and transcripts
    assert {row[1] for row in accounting} == {str(held.day / _rollout(1))}
    sync = held.live.sync
    sync(provider="codex")
    sync(provider="codex", consumer="transcripts", conn=held.conv)
    held.clock[0] += _EXPIRY
    held.settle()
    assert held.accounting_rows() == accounting
    assert held.transcript_rows() == transcripts


def test_an_external_alias_growth_is_ingested_once(held):
    """Detects (#789 fix12 Q3'): an external-target Codex alias whose growth
    canonical discovery misses (R-ALIAS polling is Claude's only now), or
    reads twice (under the alias and the target), on the fallback planner."""
    regular = held.day / _rollout(1)
    regular.write_text(_turns_of(1, 0, 1, header=True))
    held.settle()
    outside = held.home.parent / "outside"
    outside.mkdir()
    target = outside / _rollout(7)
    target.write_text(_turns_of(7, 0, 1, header=True))
    os.symlink(target, held.day / _rollout(7))
    held.clock[0] += _EXPIRY
    held.settle()
    rows = len(held.accounting_rows())
    with target.open("a") as fh:
        fh.write(_turns_of(7, 1, 1))
    held.clock[0] += _EXPIRY
    held.settle()
    assert len(held.accounting_rows()) == rows + 1
    assert "Prompt h1" in held.texts()
    accounting, transcripts = held.accounting_rows(), held.transcript_rows()
    held.clock[0] += _EXPIRY
    held.settle()
    assert held.accounting_rows() == accounting
    assert held.transcript_rows() == transcripts


@pytest.mark.parametrize("shape", ["never_settles", "restart_never_settles"])
def test_the_close_restart_helper_fails_on_an_unsettled_owner(
        held, monkeypatch, shape):
    """Detects (#789 fix11 (14)): the held-open close/restart helper passing
    while an owner never reaches ``caught_up``, or while a restarted owner
    keeps walking the settled estate after its one unseeded walk."""
    restarted = []
    monkeypatch.setattr(held, "restart",
                        lambda: restarted.append(True))
    modes = iter(["caught_up", "caught_up", "full", "full"])

    def step(consumer):
        if shape == "never_settles":
            return frontier.FrontierPlan("codex", "targeted",
                                         paths=frozenset({"x"}))
        return frontier.FrontierPlan("codex", next(modes, "caught_up"))

    monkeypatch.setattr(held, "step", step)
    with pytest.raises(AssertionError):
        _assert_no_replay(held, _ClosedWriter())


class _ClosedWriter:
    def close(self):
        pass


# ── #789 fix12: Codex on the fallback planner (held_open_writers) ──────────
#
# FSEvents reports a written file only at close, and Codex holds a session's
# rollout open across turns, so no record can prove a Codex rollout unchanged.
# Codex therefore takes its existing fallback entry point in every caller,
# with the closed reason ``incomplete:held_open_writers``; Claude keeps its
# coverage.

def _codex_covered_ack(store, outstanding=frozenset()):
    """A Codex discovery ack as an earlier binary (or a covered fix-11 plan)
    left it, written straight into the store."""
    ledger = frontier.read_ledger_state(store.app)
    assert frontier.write_durable_ack(
        store.conn, "codex", app_dir=store.app,
        cutoff=(ledger.epoch, ledger.sequence),
        captured_population=frontier.ensure_population(store.conn, "codex"),
        captured_store=frontier._database_identity(store.conn),
        roots=frontier.roots_digest(store.specs, "codex"),
        outstanding=frozenset(outstanding), full_walk=True)
    return frontier.read_durable_ack(store.conn, "codex")


def test_codex_plans_through_its_fallback_even_with_a_covered_ack(store):
    """Detects (#789 fix12 Q1'): a Codex plan taking the covered planner
    while FSEvents can prove nothing about a held-open rollout (its appends
    reach no record until close, so ``caught_up`` hides live usage), or the
    generic fallback adapter merging a stored Codex discovery ack's
    outstanding paths into the fallback plan (a covered decision leaking
    into main's planner). Claude, under the same coverage, stays covered."""
    rollout = store.write(store.day / _rollout(1))
    ack = _codex_covered_ack(store, outstanding={str(rollout)})
    assert frontier.coverage_proven(
        store.owner, "codex", store.conn, coverage=store.coverage(),
        ack=ack, specs=store.specs) == (False, "incomplete:held_open_writers")
    fallback = frontier.FrontierPlan("codex", "caught_up", reason="unchanged")
    plan = store.plan("codex", fallback=lambda: fallback)
    assert (plan.mode, plan.paths, plan.reason) == (
        "caught_up", frozenset(), "unchanged")
    assert plan.discovery is None
    store.baseline("claude")
    claude = store.plan("claude")
    assert claude.discovery is not None and claude.discovery.covered


def test_every_codex_caller_takes_its_fallback_entry_point(live):
    """Detects (#789 fix12 Q1'): a Codex dashboard owner, syncing one-shot
    or `cache-sync` engaging discovery (a catch-up, a covered plan or a
    Codex ack) instead of its fallback entry point: the dashboard's
    per-consumer frontier, and canonical discovery in the same invocation
    for a one-shot. The one-shot's result is today's full sync."""
    assert live.cache._discovery_engaged(live.conn, "claude") is True
    assert live.cache._discovery_engaged(live.conn, "codex") is False
    assert live.sync(provider="codex").plan_mode == "full"
    assert live.sync(provider="codex").plan_mode == "full"
    live.sync("explicit", provider="codex")
    assert frontier.read_durable_ack(live.conn, "codex") is None
    coverage = dp.catch_up(live.app, live.cache.discovery_root_specs())
    assert coverage.unproven_reasons.get("codex") == (
        "incomplete:held_open_writers")


def test_r_alias_polls_no_codex_alias(live, monkeypatch):
    """Detects (#789 fix12 Q3'): R-ALIAS polling, or its 2,000 cap, applied
    to a Codex alias: Codex aliases are canonical Codex discovery's again,
    so a polled Codex set would be a second discovery of the same rollouts
    (charged on every plan), and a Codex alias count past the cap would list
    Codex incomplete for no reason. An append to the alias's target is still
    ingested, by canonical discovery."""
    (target,) = _alias_world(live, "codex", monkeypatch)
    polled = []
    real = frontier._poll_aliases

    def recording(provider, paths, candidates):
        if provider == "codex" and paths:
            polled.append(sorted(paths))
        return real(provider, paths, candidates)

    monkeypatch.setattr(frontier, "_poll_aliases", recording)
    p = live.holder()
    try:
        live.sync("explicit", provider="codex")
    finally:
        p.release()
    ack = frontier.read_durable_ack(live.conn, "codex")
    assert ack is None or frontier.polled_paths(ack) == {}
    before = _alias_rows(live, "codex")
    live.sync(provider="codex")
    with target.open("a") as fh:
        fh.write(codex_lines("sess-a0", [40], start_total=100,
                             with_header=False))
    live.sync(provider="codex")
    assert polled == []
    assert _alias_rows(live, "codex") == before + 1
    monkeypatch.setattr(frontier, "DISCOVERY_POLLED_CAP", 0)
    live.sync("explicit", provider="codex")
    listed = {(e["provider"], e["reason"]) for e in
              dp._read_coverage(live.app).get("incomplete") or ()}
    assert ("codex", "too_many_aliases") not in listed


# ── #1193: settled deferrals through the real one-shot paths ─────────────
#
# "report" is the TUI sync thread's and a reporting CLI's `discovery_sync`
# (role one_shot, nothing carried); "claude_hook_child" carries an
# outstanding path forward (spec 4.5, test 578's pair).

def _torn_rewrite(live, *parts) -> pathlib.Path:
    """Rewrite ``a.jsonl`` in place (never shrinking it) and emit its
    change event."""
    path = live.project / "a.jsonl"
    before = path.stat().st_size
    with open(path, "r+b") as fh:
        fh.write("".join(parts).encode())
        fh.truncate()
    assert path.stat().st_size >= before
    live.fake.emit(str(path), {"modified", "is_file"})
    return path


def _live_marker(live, path):
    return live.conn.execute(
        "SELECT deferred_incarnation FROM session_files WHERE path=?",
        (str(path),)).fetchone()[0]


def _live_state(live):
    return sorted(live.conn.execute(
        "SELECT msg_id, req_id, output_tokens, line_offset"
        " FROM session_entries"), key=repr)


def _live_parity(live) -> bool:
    incremental = _live_state(live)
    live.cache.sync_cache(live.conn, rebuild=True)
    return _live_state(live) == incremental


def _live_deferred(live, carry, y):
    """Commit ``ma, mb`` under a baseline, then defer a torn in-place
    rewrite ``mx`` + the first half of ``y`` (long enough that the rewrite
    never shrinks the file) through one covered one-shot."""
    live.append("a.jsonl", _assistant("ma", "ra", 60),
                _assistant("mb", "rb", 50))
    live.baseline()
    x = _assistant("mx", "rx", 40)
    src = _torn_rewrite(live, x, y.rstrip("\n")[:len(y) // 2])
    assert live.sync(carry_outstanding=carry).plan_mode == "targeted"
    assert _live_marker(live, src) is not None
    ack = frontier.read_durable_ack(live.conn, "claude")
    assert ack.outstanding == frozenset()
    return src, x


def _live_spies(live, monkeypatch, src) -> dict:
    """Parses, attribution replays, opens of ``src`` and the paths each
    sync was asked for (``None``: a full walk)."""
    import builtins
    seen = {"parse": 0, "replay": 0, "opens": 0, "calls": []}
    real_parse = live.cache._iter_sync_entries

    def parse(*args, **kwargs):
        seen["parse"] += 1
        return real_parse(*args, **kwargs)
    attr = live.cache._claude_attribution()
    real_replay = attr.rehydrate_claude_attribution

    def replay(*args, **kwargs):
        seen["replay"] += 1
        return real_replay(*args, **kwargs)
    real_os_open, real_open = os.open, builtins.open

    def os_open(path, *args, **kwargs):
        if os.fspath(path) == str(src):
            seen["opens"] += 1
        return real_os_open(path, *args, **kwargs)

    def py_open(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and os.fspath(file) == str(src):
            seen["opens"] += 1
        return real_open(file, *args, **kwargs)
    monkeypatch.setattr(live.cache, "_iter_sync_entries", parse)
    monkeypatch.setattr(attr, "rehydrate_claude_attribution", replay)
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(live.cache, "open", py_open, raising=False)
    return seen


def _recording(live, seen):
    def sync(conn, **kw):
        seen["calls"].append(kw.get("only_paths"))
        return live.cache.sync_cache(conn, **kw)
    return sync


@pytest.mark.parametrize("caller", ["report", "claude_hook_child"])
def test_a_settled_deferral_stays_caught_up_until_its_change_record(
        live, monkeypatch, caller):
    """Detects (#1193 test 9, A9; machine safety): a persistent deferral
    walking the whole estate on every one-shot (an outstanding path), or
    the deferred file read on every call. With a committed marker and the
    retained cursor the durable outstanding set is empty, repeated one-shots
    return ``caught_up`` without a sync, a full walk certifies without
    opening the file, and the change record of the completing write makes
    the next plan target exactly that path and reach parity."""
    carry = caller == "claude_hook_child"
    y = _assistant("my", "ry", 300, session="s-" + "p" * 600)
    src, x = _live_deferred(live, carry, y)
    seen = _live_spies(live, monkeypatch, src)
    for _ in range(2):
        result = live.sync(sync_fn=_recording(live, seen),
                           carry_outstanding=carry)
        assert result.plan_mode == "caught_up"
    # A caught-up plan syncs an empty path set: no source is read.
    assert seen["calls"] == [set(), set()] and seen["opens"] == 0
    stats = live.cache.sync_cache(live.conn)
    assert stats.full_walk_complete and stats.files_deferred_incomplete == 1
    assert (seen["opens"], seen["parse"]) == (0, 0)
    assert frontier.read_durable_ack(live.conn, "claude").outstanding == (
        frozenset())
    _torn_rewrite(live, x, y)
    seen.update(calls=[])
    result = live.sync(sync_fn=_recording(live, seen),
                       carry_outstanding=carry)
    assert result.plan_mode == "targeted"
    assert seen["calls"] == [{str(src)}]
    assert _live_marker(live, src) is None
    assert [r[0] for r in _live_state(live)] == ["mx", "my"]
    assert _live_parity(live)


@pytest.mark.parametrize("caller", ["report", "claude_hook_child"])
@pytest.mark.parametrize("change", ["append", "chmod"])
def test_a_change_before_the_prepass_reads_refreshes_without_a_parse(
        live, monkeypatch, caller, change):
    """Detects (#1193 test 5(c), A7; machine safety, accuracy): a write or a
    metadata-only change landing between the frozen stat and the pre-pass's
    reads that parses the torn file, leaves it outstanding or escalates the
    one-shot to a full walk, on several successive syncs; and the
    completion around those reads either stranded (no evidence left to
    retry it) or read from a moved file. A completion before the frozen
    stat followed by a ctime-only change commits on that sync; one appended
    after the frozen stat leaves this sync's refresh, keeps its change
    record pending and commits on the next targeted sync."""
    carry = caller == "claude_hook_child"
    y = _assistant("my", "ry", 300, session="s-" + "p" * 2000)
    torn = y.rstrip("\n")
    src, x = _live_deferred(live, carry, y)
    seen = _live_spies(live, monkeypatch, src)
    real_os_open = os.open
    armed = []

    def injecting(path, *args, **kwargs):
        if armed and os.fspath(path) == str(src):
            armed.pop()()
        return real_os_open(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", injecting)
    state = (_live_state(live), live.conn.execute(
        "SELECT size_bytes, last_byte_offset FROM session_files"
        " WHERE path=?", (str(src),)).fetchone())
    step = len(torn) // 12
    k = len(torn) // 2
    for _ in range(3):
        k += step
        _torn_rewrite(live, x, torn[:k])
        frozen = src.stat()
        if change == "append":
            k += step
            action = (lambda k=k: _torn_rewrite(live, x, torn[:k]))
        else:
            def action(frozen=frozen):
                # The ctime must really move past the frozen stat, or the
                # pre-pass would see an exact hit instead of a refresh.
                mode = 0o600 if src.stat().st_mode & 0o44 else 0o644
                _until_ctime_moves(src, frozen, lambda: os.chmod(src, mode))
        armed.append(action)
        seen.update(parse=0, replay=0, calls=[])
        result = live.sync(sync_fn=_recording(live, seen),
                           carry_outstanding=carry)
        assert not armed, "the injection before the pre-pass's reads fired"
        assert result.plan_mode == "targeted"
        assert seen["calls"] == [{str(src)}]
        assert (seen["parse"], seen["replay"]) == (0, 0)
        marker = json.loads(_live_marker(live, src))
        assert marker["observed"] == [frozen.st_dev, frozen.st_ino,
                                      frozen.st_size, frozen.st_mtime_ns,
                                      frozen.st_ctime_ns]
        ack = frontier.read_durable_ack(live.conn, "claude")
        assert ack.outstanding == frozenset()
        assert (_live_state(live), live.conn.execute(
            "SELECT size_bytes, last_byte_offset FROM session_files"
            " WHERE path=?", (str(src),)).fetchone()) == state
    seen.update(calls=[])
    if change == "chmod":
        _torn_rewrite(live, x, y)
        completed = src.stat()

        def action():
            mode = 0o600 if src.stat().st_mode & 0o44 else 0o644
            _until_ctime_moves(src, completed, lambda: os.chmod(src, mode))
        armed.append(action)
        live.sync(sync_fn=_recording(live, seen), carry_outstanding=carry)
        assert not armed
    else:
        armed.append(lambda: _torn_rewrite(live, x, y))
        live.sync(sync_fn=_recording(live, seen), carry_outstanding=carry)
        assert not armed
        assert _live_marker(live, src) is not None
        assert [r[0] for r in _live_state(live)] == ["ma", "mb"]
        seen.update(calls=[])
        result = live.sync(sync_fn=_recording(live, seen),
                           carry_outstanding=carry)
        assert result.plan_mode == "targeted"
        assert seen["calls"] == [{str(src)}]
    assert _live_marker(live, src) is None
    assert [r[0] for r in _live_state(live)] == ["mx", "my"]
    assert _live_parity(live)


@pytest.mark.parametrize("caller", ["report", "claude_hook_child"])
def test_sustained_appends_during_the_completing_walk_settle_each_sync(
        live, monkeypatch, caller):
    """Detects (#1193 test 5(d), A7; machine safety, accuracy): a completed
    rewrite that Claude Code keeps appending to during every walk escalating
    to a full walk, going outstanding, committing from a moved file or
    replaying more than ``main`` does for a changed file. Each raced sync
    parses the file once, commits nothing, keeps the cursor, the marker and
    the empty outstanding set, and plans no full walk; the first quiet sync
    commits, a drain sync settles the rest, and the state equals the
    rebuild's."""
    carry = caller == "claude_hook_child"
    y = _assistant("my", "ry", 300, session="s-" + "p" * 600)
    src, x = _live_deferred(live, carry, y)
    seen = _live_spies(live, monkeypatch, src)
    real_readline = live.cache._DigestingReader.readline
    armed = []

    def readline(self):
        line = real_readline(self)
        if armed and line:
            armed.pop()()
        return line
    monkeypatch.setattr(live.cache._DigestingReader, "readline", readline)
    _torn_rewrite(live, x, y)
    tags = []
    for n in range(3):
        tags.append(f"mz{n}")
        armed.append(lambda n=n: live.append(
            "a.jsonl", _assistant(f"mz{n}", f"rz{n}", 20)))
        before = (_live_state(live), _live_marker(live, src),
                  live.conn.execute(
                      "SELECT size_bytes, last_byte_offset FROM session_files"
                      " WHERE path=?", (str(src),)).fetchone())
        seen.update(parse=0, replay=0, calls=[])
        result = live.sync(sync_fn=_recording(live, seen),
                           carry_outstanding=carry)
        assert not armed, "the append during the completing walk fired"
        assert result.plan_mode == "targeted"
        assert seen["calls"] == [{str(src)}]
        assert seen["parse"] == 1
        # A changed file replays once per sync, as on main.
        assert seen["replay"] == 1
        assert (_live_state(live), _live_marker(live, src),
                live.conn.execute(
                    "SELECT size_bytes, last_byte_offset FROM session_files"
                    " WHERE path=?", (str(src),)).fetchone()) == before
        ack = frontier.read_durable_ack(live.conn, "claude")
        assert ack.outstanding == frozenset()
    seen.update(calls=[])
    live.sync(sync_fn=_recording(live, seen), carry_outstanding=carry)
    assert None not in seen["calls"]
    assert _live_marker(live, src) is None
    live.sync(sync_fn=_recording(live, seen), carry_outstanding=carry)
    assert None not in seen["calls"]
    assert sorted(r[0] for r in _live_state(live)) == ["mx", "my"] + tags
    assert _live_parity(live)
