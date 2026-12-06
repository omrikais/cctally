"""#789/#863 Task B T2: the FSEvents mechanism and the discovery producer.

Every matrix case runs in-process against `tests/_fake_fsevents.py` (spec §7:
fake devices, UUIDs, history, mounts and ids, so every loss path is
deterministic). One subprocess smoke test drives the real mechanism.
Assertions are made at producer level: the registry records, rescan reasons,
watermarks, boot stamps, re-arms and incomplete reasons each case names.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import _lib_discovery_producer as dp  # noqa: E402
import _lib_fsevents as fse  # noqa: E402
import _lib_ingest_frontier as frontier  # noqa: E402

#: The product's covered providers, before a fixture widens them.
_PRODUCT_COVERED = frontier.DISCOVERY_COVERED_PROVIDERS
from _fake_fsevents import NEVER, FakeFSEvents  # noqa: E402
from _lib_source_predicate import (  # noqa: E402
    ROLE_CLAUDE_PROJECTS, ROLE_CODEX_ARCHIVE, ROLE_CODEX_DIRECT,
    ROLE_CODEX_SESSIONS, RootSpec)

FILE = {"created", "modified", "is_file"}
UUID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"


def _rollout(n: int = 1) -> str:
    return f"rollout-2026-07-20T10-00-00-{UUID[:-1]}{n}.jsonl"


class World:
    """Three fake volumes: 1 boot (history), 2 external (history), 3
    external without history. Claude on 1, Codex sessions + archive on 2.
    The data dir is on 1, so the one-shot fence's single marker directory
    (#789 fix7 R6-1) is on another device than the Codex roots; the
    temporary directory on 2 must never receive a marker."""

    def __init__(self, base: pathlib.Path, monkeypatch):
        self.fake = FakeFSEvents()
        fse.set_backend(self.fake)
        self.base = base
        self.app = base / "volA" / "data"
        self.tmp = base / "volB" / "tmp"
        for dev, uuid, name, history, boot in (
                (1, "VOL-A", "volA", True, True),
                (2, "VOL-B", "volB", True, False),
                (3, "VOL-C", "volC", False, False)):
            self.fake.add_device(dev, uuid, base / name, history=history,
                                 boot_volume=boot)
        self.claude = base / "volA" / "claude" / "projects"
        self.sessions = base / "volB" / "codex" / "sessions"
        self.archive = base / "volB" / "codex" / "archived_sessions"
        self.nohist = base / "volC" / "codex-direct"
        for d in (self.claude / "p1", self.sessions / "2026" / "07" / "20",
                  self.archive, self.nohist, self.app, self.tmp):
            d.mkdir(parents=True)
        monkeypatch.setattr(tempfile, "tempdir", str(self.tmp))
        self.specs = [
            RootSpec("claude", ROLE_CLAUDE_PROJECTS, str(self.claude)),
            RootSpec("codex", ROLE_CODEX_SESSIONS, str(self.sessions)),
            RootSpec("codex", ROLE_CODEX_ARCHIVE, str(self.archive)),
        ]

    def producer(self, role=dp.ROLE_HOLDER):
        return dp.Producer(self.app, root_specs=lambda: list(self.specs),
                           role=role, clock=lambda: self.fake.now)

    def catch_up(self, specs=None, budget_s=1.0):
        def sleep(seconds):
            self.fake.now += seconds
        return dp.catch_up(self.app, list(specs or self.specs),
                           budget_s=budget_s, clock=lambda: self.fake.now,
                           sleep=sleep)

    def write(self, path, flags=FILE, **kw) -> pathlib.Path:
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
        self.fake.emit(str(path), flags, **kw)
        return path

    def records(self) -> "list[dict]":
        try:
            raw = frontier.activity_marker_path(self.app).read_bytes()
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in raw.splitlines()]

    def rescans(self, after=0) -> "list[tuple[str, str]]":
        return [(r["provider"], r["reason"]) for r in self.records()[after:]
                if r.get("kind") == "rescan"]

    def changes(self, after=0) -> "list[tuple[str, str]]":
        return [(r["provider"], r["path"]) for r in self.records()[after:]
                if r.get("kind") == "change"]

    def coverage(self) -> dict:
        return dp._read_coverage(self.app)

    def root_entry(self, path) -> dict:
        for entry in self.coverage().get("roots", []):
            if entry["path"] == str(path):
                return entry
        raise AssertionError("root not recorded")

    def established(self):
        """A holder ran once and released: every root has a watermark."""
        p = self.producer()
        assert p.acquire()
        p.upkeep()
        p.release()
        return len(self.records())


@pytest.fixture
def world(tmp_path, monkeypatch):
    # The suite pins the mechanism off (tests/conftest.py); these cases run
    # the producer against the fake backend, so they opt back in.
    monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
    # #789 fix12: the producer's mechanics (streams, rescans, fences,
    # replays) are per provider, and the product covers Claude alone (Codex
    # is ``incomplete:held_open_writers``). These cases exercise those
    # mechanics with the Codex roots standing in for a second covered
    # provider; the product's own set is pinned by
    # `test_a_codex_root_change_publishes_no_codex_record`.
    monkeypatch.setattr(frontier, "DISCOVERY_COVERED_PROVIDERS",
                        frozenset({"claude", "codex"}))
    w = World(pathlib.Path(os.path.realpath(tmp_path)), monkeypatch)
    yield w
    fse.set_backend(None)


# ── F6: loss flags, scoped ──────────────────────────────────────────────────

@pytest.mark.parametrize("kind,reason", [
    ("user_dropped", "dropped"), ("kernel_dropped", "dropped"),
    ("ids_wrapped", "ids_wrapped")])
def test_a_loss_flag_rescans_only_its_streams_provider(world, kind, reason):
    """Detects (F6, M14/M15): a drop on one stream that forces every
    provider to walk, or that is silently ignored (a missed change)."""
    start = world.established()
    p = world.producer()
    assert p.acquire()
    mark = len(world.records())
    world.fake.drop(kind, str(world.claude / "p1"))
    world.write(world.sessions / "2026" / "07" / "20" / _rollout())
    p.pump()
    assert world.rescans(mark) == [("claude", reason)]
    assert [c[0] for c in world.changes(mark)] == ["codex"]
    assert start > 0
    p.release()


def test_shared_queue_overflow_rescans_every_provider(world):
    """Detects (F6, M14): an overflow of the shared callback queue scoped to
    one provider, so another provider's lost events are never walked."""
    p = world.producer()
    assert p.acquire()
    mark = len(world.records())
    world.fake.drop("overflow")
    p.pump()
    assert sorted(world.rescans(mark)) == [("claude", "dropped"),
                                           ("codex", "dropped")]
    p.release()


@pytest.mark.parametrize("event", ["root_changed", "mount"])
def test_root_changed_and_mount_on_a_claude_root_rescan_claude_only(
        world, event):
    """Detects (F6, M10/M10b/M16): a topology event on one provider's root
    that walks the other provider, or a child mount left uncovered."""
    world.established()
    p = world.producer()
    assert p.acquire()
    mark = len(world.records())
    if event == "root_changed":
        world.fake.emit(str(world.claude), {"root_changed"})
    else:
        world.fake.mount_below(world.claude / "mnt")
    world.write(world.sessions / "2026" / "07" / "20" / _rollout())
    p.pump()
    expected = "root_changed" if event == "root_changed" else "mount"
    assert world.rescans(mark) == [("claude", expected)]
    assert [c[0] for c in world.changes(mark)] == ["codex"]
    incomplete = {(e["provider"], e["reason"])
                  for e in world.coverage().get("incomplete", [])}
    assert (("claude", "child_mount") in incomplete) is (event == "mount")
    p.release()


# ── F7: history, volumes, overlap, child mounts, bindings ───────────────────

def test_a_root_without_history_is_never_covered_and_journals_nothing(
        world):
    """Detects (F7, M20, #789 P-NH): a no-history volume counted as covered
    once its rescan was walked (its streams may deliver nothing, so hookless
    changes there go stale with no expiry walk while covered), or a
    `rescan:no_history` appended at every holder start and every one-shot
    (journal growth on each hook fire). A root that gains history later is
    proven through the normal path."""
    world.specs.append(RootSpec("codex", ROLE_CODEX_DIRECT,
                                str(world.nohist)))
    world.specs = [s for s in world.specs if s.role != ROLE_CODEX_SESSIONS]
    world.established()
    mark = len(world.records())
    p = world.producer()
    assert p.acquire()
    p.upkeep()
    live = frontier.live_coverage(world.app, world.specs)
    assert (live.proven, live.unproven_reasons) == (
        {"claude"}, {"codex": "no_history"})
    held = world.catch_up()
    assert (held.proven, held.unproven_reasons) == (
        {"claude"}, {"codex": "no_history"})
    p.release()
    for _ in range(5):
        coverage = world.catch_up()
        assert (coverage.proven, coverage.unproven_reasons) == (
            {"claude"}, {"codex": "no_history"})
    assert len(world.records()) == mark
    device = world.fake.devices[3]          # remounted with history
    device.history, device.history_uuid = True, "H-VOL-C"
    p = world.producer()
    assert p.acquire()
    p.release()
    assert world.rescans(mark) == [("codex", "root_membership")]
    # Armed through the normal path, and proven: the fence's one marker
    # lives in the data dir whatever device the roots are on (#789 fix7
    # R6-1).
    coverage = world.catch_up()
    assert (coverage.proven, coverage.unproven_reasons) == (
        {"claude", "codex"}, {})


def test_a_discarded_volume_database_rescans_that_provider(world):
    """Detects (F7, M15/M20): a replay trusted across a changed FSEvents
    database UUID (the retained history it relied on is gone)."""
    world.established()
    world.fake.discard_history(2)
    mark = len(world.records())
    p = world.producer()
    assert p.acquire()
    p.release()
    assert world.rescans(mark) == [("codex", "volume_changed")]


def test_an_id_regression_after_an_id_above_since_is_loss(world):
    """Detects (F7, M15): ids that go backwards accepted as new events."""
    p = world.producer()
    assert p.acquire()
    day = world.sessions / "2026" / "07" / "20"
    top = world.write(day / _rollout(1))
    world.fake.event_id += 50
    world.write(day / _rollout(2))
    mark = len(world.records())
    world.write(day / _rollout(3), event_id=world.fake.event_id - 10)
    p.pump()
    assert ("codex", "ids_wrapped") in world.rescans(mark)
    assert top.exists()
    p.release()


def test_the_shared_rule_infers_loss_from_id_order_only_after_history_done(
        tmp_path):
    """Detects (#789 fix4 R-ORD, F7/M19): a history replay, which FSEvents
    coalesces per path and orders by path rather than id, read as an id
    regression (a rescan per restart, every fence unproven); or a live
    regression after HistoryDone no longer treated as loss."""
    root = tmp_path / "sessions"
    day = root / "2026" / "07" / "20"
    day.mkdir(parents=True)
    spec = RootSpec("codex", ROLE_CODEX_SESSIONS, str(root))
    key = dp.root_key(spec)

    def ev(n, event_id):
        return fse.Event(str(day / _rollout(n)), frozenset(FILE), event_id,
                         None)

    done = fse.Event("", frozenset({"history_done"}), 0, None)
    replay = [ev(1, 130), ev(2, 120), ev(3, 110), done]

    def mapped(events):
        return dp.map_events([(key, e) for e in events], [spec],
                             since={key: 100}, same_boot={key: True},
                             enumerate_dir=lambda s, d: [])

    batch = mapped(replay)
    assert batch.rescans() == []
    assert sorted(r["path"] for r in batch.records
                  if r["kind"] == "change") == sorted(
        str(day / _rollout(n)) for n in (1, 2, 3))
    assert ("codex", "ids_wrapped") in mapped(replay + [ev(4, 125)]).rescans()


@pytest.mark.parametrize("held", [False, True])
def test_a_replay_out_of_id_order_is_proven_not_loss(world, held):
    """Detects (#789 fix4 R-ORD, M19 and the fence): a one-shot or a holder
    restart whose replay of offline changes arrives in path order (the real
    mechanism's order) recorded as ``ids_wrapped`` instead of the changes,
    so every restart rescans and every fence is unproven."""
    world.established()
    world.fake.replay_by_path = True
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    day = world.sessions / "2026" / "07" / "20"
    mark = len(world.records())
    written = {str(world.write(day / _rollout(n))) for n in (3, 2, 1)}
    try:
        coverage = world.catch_up()
        assert "codex" in coverage.proven, coverage.unproven_reasons
        if held:
            assert written <= set(coverage.extra_targets.get("codex", ()))
        else:
            assert written <= {path for provider, path
                               in world.changes(mark) if provider == "codex"}
        assert ("codex", "ids_wrapped") not in world.rescans(mark)
    finally:
        if holder is not None:
            holder.release()
    if not held:
        restart = world.producer()
        assert restart.acquire()
        restart.pump()
        restart.release()
        assert ("codex", "ids_wrapped") not in world.rescans(mark)


def test_offline_change_on_a_history_volume_replays_while_no_history_walks(
        world):
    """Detects (F7, M19/M20): a no-history root's fallback spilling onto the
    history volume's provider, or an offline change on the history volume
    lost behind the watermark."""
    world.specs = [world.specs[0], RootSpec("codex", ROLE_CODEX_DIRECT,
                                            str(world.nohist))]
    world.established()
    claude_file = world.write(world.claude / "p1" / "s.jsonl")
    world.write(world.nohist / _rollout())
    mark = len(world.records())
    p = world.producer()
    assert p.acquire()
    p.pump()
    p.release()
    assert world.changes(mark) == [("claude", str(claude_file))]
    assert world.rescans(mark) == []
    assert p.unproven == {"codex": "no_history"}


def test_the_full_history_overlap_is_discarded_within_one_boot(world):
    """Detects (F7, M34): a replay that re-reads its first history chunk,
    so an acknowledged directory rename or removal walks again on every
    one-shot."""
    p = world.producer()
    assert p.acquire()
    day = world.sessions / "2026" / "07" / "20"
    gone = world.write(day / _rollout(4))
    gone.unlink()
    world.fake.emit(str(gone), {"removed", "is_file"})
    moved = day / "moved"
    moved.mkdir()
    world.fake.emit(str(moved), {"renamed", "is_dir"})
    p.upkeep()
    p.release()
    assert ("codex", "directory_changed") in world.rescans()
    settled = len(world.records())
    for _ in range(10):
        coverage = world.catch_up()
        assert coverage.proven == {"claude", "codex"}
        assert not coverage.extra_targets
    assert len(world.records()) == settled


def test_after_a_reboot_boot_roots_reestablish_and_others_map_overlap_once(
        world):
    """Detects (F7, M34, §5.12 reboot): a boot-volume watermark trusted
    across a boot (event ids before it are not covered), or another
    volume's genuine overlap events dropped as already recorded."""
    p = world.producer()
    assert p.acquire()
    renamed = world.sessions / "2026" / "07" / "21"
    renamed.mkdir()
    world.fake.emit(str(renamed), {"renamed", "is_dir"})
    p.upkeep()
    p.release()
    world.fake.reboot(unclean=True)
    mark = len(world.records())
    p = world.producer()
    assert p.acquire()
    p.pump()
    p.release()
    assert sorted(world.rescans(mark)) == [("claude", "no_watermark"),
                                           ("codex", "directory_changed")]
    assert world.root_entry(world.sessions)["boot"] == world.fake.boot
    assert world.root_entry(world.claude)["boot"] == world.fake.boot
    mark = len(world.records())
    p = world.producer()
    assert p.acquire()
    p.pump()
    p.release()
    assert world.rescans(mark) == []


def test_a_remount_with_a_new_device_number_rearms_proven(world):
    """Detects (F7, M35): a stream left on a device number its root no
    longer has (every later write missed), or a remount treated as a new
    volume (needless walks beyond the mount rescan)."""
    world.established()
    p = world.producer()
    assert p.acquire()
    mark = len(world.records())
    world.fake.remount(2, 22)
    p.pump()
    assert world.rescans(mark) == [("codex", "mount")]
    assert world.root_entry(world.sessions)["binding"]["dev"] == 22
    after = len(world.records())
    path = world.write(world.sessions / "2026" / "07" / "20" / _rollout(5))
    p.pump()
    assert ("codex", str(path)) in world.changes(after)
    assert world.rescans(after) == []
    p.release()


def test_device_relative_spellings_translate_existing_and_removed_paths(
        world):
    """Detects (F7, §5.1): a mount-point join used instead of the root's own
    device-relative spelling (the firmlinked home), which routes nothing."""
    world.fake.set_spelling(world.claude, "/Users/someone/projects")
    keep = world.claude / "p1" / "keep.jsonl"
    keep.write_text("{}\n")
    p = world.producer()
    assert p.acquire()
    binding = fse.root_binding(str(world.claude))
    assert binding.spelling == "/Users/someone/projects"
    assert binding.canonical == str(world.claude)
    world.fake.emit(str(keep), {"modified", "is_file"})
    gone = world.claude / "p1" / "gone.jsonl"
    world.fake.emit(str(gone), {"removed", "is_file"})
    mark = len(world.records())
    p.pump()
    assert world.changes(mark) == [("claude", str(keep)),
                                   ("claude", str(gone))]
    p.release()


def test_a_child_mount_made_during_the_gap_keeps_only_its_provider_off(
        world):
    """Detects (F7, M10b): a change on a file system mounted below a root
    (invisible to a device-relative stream) accepted as covered."""
    world.established()
    world.fake.mount_below(world.claude / "mnt")
    (world.claude / "mnt" / "x.jsonl").write_text("{}\n")
    coverage = world.catch_up()
    assert coverage.unproven_reasons["claude"] == "incomplete:child_mount"
    assert "codex" in coverage.proven


def test_a_root_added_in_config_rescans_its_provider_only(world):
    """Detects (M17): a configured root the recorded set never held treated
    as continuing (its existing sources never walked)."""
    world.established()
    added = world.base / "volB" / "second" / "sessions"
    added.mkdir(parents=True)
    world.specs.append(RootSpec("codex", ROLE_CODEX_SESSIONS, str(added)))
    mark = len(world.records())
    p = world.producer()
    assert p.acquire()
    p.release()
    assert world.rescans(mark) == [("codex", "root_membership")]


# ── F8: replay over budget ──────────────────────────────────────────────────

def test_a_one_shot_replay_over_budget_rescans_but_a_holder_never_does(
        world):
    """Detects (F8, M21): a one-shot that waits forever on a long replay,
    or that accepts a replay that never reached HistoryDone."""
    world.established()
    world.fake.withhold_history_done = True
    mark = len(world.records())
    coverage = world.catch_up(budget_s=0.05)
    assert sorted(world.rescans(mark)) == [("claude", "replay_budget"),
                                           ("codex", "replay_budget")]
    assert coverage.unproven_reasons == {
        "claude": "discovery_rescan:replay_budget",
        "codex": "discovery_rescan:replay_budget"}
    mark = len(world.records())
    p = world.producer()
    assert p.acquire()
    world.fake.now += 120
    p.upkeep()
    p.release()
    assert world.rescans(mark) == []


# ── F19: takeover ───────────────────────────────────────────────────────────

def test_takeover_replays_unrecorded_batches_without_a_rescan(world):
    """Detects (F19): events a dead holder received but never recorded lost
    at takeover, or a takeover that walks everything."""
    world.established()
    first = world.producer()
    assert first.acquire()
    path = world.write(world.claude / "p1" / "late.jsonl")
    first._stop_streams()        # dies before pumping
    first._unlock()
    mark = len(world.records())
    second = world.producer()
    assert second.acquire()
    second.pump()
    assert world.changes(mark) == [("claude", str(path))]
    assert world.rescans(mark) == []
    second.release()


# ── F20: re-arm with a write in between ─────────────────────────────────────

def test_a_stalled_stream_is_replaced_before_the_rescan_and_the_stop(
        world, monkeypatch):
    """Detects (F20, M22): a write between a stalled stream's last event and
    the rescan falling into neither the new stream nor the walk (the rescan
    appended before the replacement started, or the old stopped first).
    The Codex root's proven restart from its watermark is refused once, so
    its replacement is armed from now with `producer_stall`."""
    p = world.producer()
    assert p.acquire()
    real = frontier.write_registry

    def logged(app_dir, **kw):
        for record in kw.get("records") or ():
            if record.get("kind") == "rescan":
                world.fake.timeline.append(("rescan", record["reason"]))
        return real(app_dir, **kw)

    monkeypatch.setattr(frontier, "write_registry", logged)
    old = {root.key: root.stream._handle.serial for root in p.roots.values()}
    sessions = dp.root_key(world.specs[1])
    real_start, refused = p._start, []

    def start(root, since):
        if root.key == sessions and not refused:
            refused.append(since)
            return False
        return real_start(root, since)

    monkeypatch.setattr(p, "_start", start)
    world.fake.stall()
    world.write(world.sessions / "2026" / "07" / "20" / _rollout(6))  # gap
    world.fake.timeline.clear()
    mark = len(world.records())
    p.upkeep()
    assert refused and world.rescans(mark) == [("codex", "producer_stall")]
    line = world.fake.timeline
    started = line.index(("start", p.roots[sessions].stream._handle.serial))
    assert started < line.index(("rescan", "producer_stall"))
    assert started < line.index(("stop", old[sessions]))
    claude = dp.root_key(world.specs[0])
    assert line.index(("start", p.roots[claude].stream._handle.serial)) < (
        line.index(("stop", old[claude])))
    p.release()


# ── F23: directories, aliases, access, missing roots ────────────────────────

@pytest.mark.parametrize("count,expect_overflow", [(3, False), (2001, True)])
def test_a_created_directory_expands_up_to_the_cap(world, count,
                                                   expect_overflow):
    """Detects (F23, M8): sources inside a newly created directory never
    reported (no event names them), or an unbounded expansion."""
    p = world.producer()
    assert p.acquire()
    new = world.claude / "p2"
    new.mkdir()
    for i in range(count):
        (new / f"s{i}.jsonl").write_text("{}\n")
    mark = len(world.records())
    world.fake.emit(str(new), {"created", "is_dir"})
    p.pump()
    if expect_overflow:
        assert world.rescans(mark) == [("claude", "directory_overflow")]
        assert world.changes(mark) == []
    else:
        assert sorted(world.changes(mark)) == sorted(
            ("claude", str(new / f"s{i}.jsonl")) for i in range(count))
        assert world.rescans(mark) == []
    p.release()


@pytest.mark.parametrize("target,flags,reason", [
    ("sub", {"removed", "is_dir"}, "directory_changed"),
    ("sub", {"renamed", "is_dir"}, "directory_changed"),
    ("sub", {"must_scan_subdirs", "is_dir"}, "subdirs"),
    ("root", {"created", "must_scan_subdirs", "is_dir"}, "subdirs"),
    ("ancestor", {"created", "must_scan_subdirs", "is_dir"}, "subdirs"),
    ("sub", {"must_scan_subdirs"}, "subdirs"),
    ("root", {"must_scan_subdirs"}, "subdirs"),
    ("ancestor", {"must_scan_subdirs"}, "subdirs"),
    ("sub", {"inode_meta", "is_dir"}, "access_changed"),
    ("sub", {"change_owner", "is_dir"}, "access_changed"),
])
def test_directory_events_other_than_pure_creation_rescan(world, target,
                                                          flags, reason):
    """Detects (F23, M8b/M8c/M18): a moved, removed or coalesced directory,
    or an access change, handled as anything less than a full walk; a
    coalesced `must_scan_subdirs` that lost its ItemIsDir flag (V5)
    ignored."""
    root = world.claude
    if target == "ancestor":
        # Only a missing root is watched through its ancestors, which is
        # where an ancestor's events reach a stream.
        root = world.claude / "absent" / "projects"
    world.specs = [RootSpec("claude", ROLE_CLAUDE_PROJECTS, str(root))]
    p = world.producer()
    assert p.acquire()
    path = {"sub": world.claude / "p1", "root": world.claude,
            "ancestor": world.claude / "absent"}[target]
    mark = len(world.records())
    world.fake.emit(str(path), flags)
    p.pump()
    assert reason in [r for _p, r in world.rescans(mark)]
    assert all(provider == "claude" for provider, _r in world.rescans(mark))
    assert world.changes(mark) == []
    p.release()


@pytest.mark.parametrize("native,target,rescan", [
    (True, "log", False),
    (True, "tmp/deep", False),
    (True, "sessions/2026/07/20", True),
    (False, "log", True),
])
def test_a_direct_root_rescans_only_within_its_walk_scope(world, native,
                                                          target, rescan):
    """Detects (#789 D-scope): a holder that watches a Codex home as a direct
    root (the home was missing when it started) walking the whole Codex
    estate each time Codex removes one of its own log, cache or temp
    directories after the home became native, though the walk then descends
    only into ``sessions/``; and a directory a direct walk does descend
    into, or one inside a session root, losing its rescan."""
    import shutil
    home = world.base / "volB" / "home-codex"
    (home / target).mkdir(parents=True)
    if native:
        (home / "sessions" / "2026" / "07" / "20").mkdir(parents=True,
                                                         exist_ok=True)
    world.specs = [
        RootSpec("codex", ROLE_CODEX_SESSIONS, str(home / "sessions")),
        RootSpec("codex", ROLE_CODEX_ARCHIVE, str(home / "archived_sessions")),
        RootSpec("codex", ROLE_CODEX_DIRECT, str(home))]
    p = world.producer()
    assert p.acquire()
    mark = len(world.records())
    shutil.rmtree(home / target)
    world.fake.emit(str(home / target), {"removed", "is_dir"})
    p.pump()
    assert (("codex", "directory_changed") in world.rescans(mark)) is rescan
    p.release()


def test_a_symlink_made_inside_a_root_is_a_recorded_change(world):
    """Detects (#789 fix4 R-ALIAS, F23/M18b): a symlink created inside a
    root (whose later writes are reported against its target) treated as a
    rescan that withholds the provider forever, rather than a change the
    covered plan targets and the ack then polls."""
    p = world.producer()
    assert p.acquire()
    link = world.claude / "p1" / "link.jsonl"
    (world.base / "outside.jsonl").write_text("{}\n")
    os.symlink(world.base / "outside.jsonl", link)
    mark = len(world.records())
    world.fake.emit(str(link), {"created", "is_symlink"})
    p.pump()
    assert world.rescans(mark) == []
    assert ("claude", str(link)) in world.changes(mark)
    assert not [e for e in world.coverage().get("incomplete") or ()
                if e["provider"] == "claude"]
    p.release()


def test_a_populated_dot_claude_renamed_into_place_rearms_the_root(world):
    """Detects (F23, M36): a missing root watched through its ancestor never
    re-armed when it appears, so its sources stay unseen."""
    home = world.base / "volA" / "home"
    root = home / ".claude" / "projects"
    home.mkdir()
    world.specs = [RootSpec("claude", ROLE_CLAUDE_PROJECTS, str(root))]
    p = world.producer()
    assert p.acquire()
    assert world.root_entry(root)["binding"]["canonical"] == str(home)
    staged = home / "staged"
    (staged / "projects" / "p1").mkdir(parents=True)
    source = staged / "projects" / "p1" / "s.jsonl"
    source.write_text("{}\n")
    staged.rename(home / ".claude")
    mark = len(world.records())
    world.fake.emit(str(home / ".claude"), {"renamed", "is_dir"})
    p.pump()
    assert ("claude", "root_membership") in world.rescans(mark)
    assert world.root_entry(root)["binding"]["canonical"] == str(root)
    after = len(world.records())
    world.write(root / "p1" / "s.jsonl", {"modified", "is_file"})
    p.pump()
    assert world.changes(after) == [("claude", str(root / "p1" / "s.jsonl"))]
    p.release()


# ── one-shot failure, budget and publication (#789 fix round 3) ─────────────

@pytest.mark.parametrize("failure", ["registry", "lock"])
def test_a_registry_failure_leaves_a_one_shot_unproven(world, monkeypatch,
                                                       failure):
    """Detects (V1): an OSError from the registry (ENOSPC, or EACCES on a
    lock or journal a `sudo cctally` left behind) escaping `catch_up`, so a
    report exits 1 where it printed, the Claude hook child skips its ingest
    and the TUI skips its sync; and a failed one-shot that keeps the
    lease."""
    world.established()
    lock = frontier.producer_lock_path(world.app)
    real = frontier.write_registry
    if failure == "registry":
        def full(app_dir, **kw):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(frontier, "write_registry", full)
    else:
        lock.chmod(0)
    try:
        coverage = world.catch_up()
    finally:
        lock.chmod(0o600)
        monkeypatch.setattr(frontier, "write_registry", real)
    assert coverage.proven == frozenset()
    assert coverage.unproven_reasons == {"claude": "registry_error",
                                         "codex": "registry_error"}
    assert set(coverage.unproven_reasons.values()) <= dp.UNPROVEN_REASONS
    assert world.catch_up().proven == {"claude", "codex"}


def test_a_one_shot_keeps_its_budget_over_a_large_replay(world, monkeypatch):
    """Detects (V2): a one-shot whose replay drain runs with no deadline and
    whose release adds up to 3 s, so a report or hook fire over a large
    replay takes seconds; and a drain cut off by the budget that publishes a
    watermark past events it never recorded."""
    world.established()
    target = world.sessions / "2026" / "07" / "20" / _rollout(7)
    for _ in range(6 * dp.DRAIN_BATCH):
        world.fake.emit(str(target), FILE)
    real = fse.Stream.drain

    def costly(self, limit):
        events = real(self, limit)
        if events:
            world.fake.now += 0.25      # each delivered batch costs time
        return events

    monkeypatch.setattr(fse.Stream, "drain", costly)
    mark = len(world.records())
    started = world.fake.now
    coverage = world.catch_up(budget_s=1.0)
    assert world.fake.now - started <= 1.0 + 0.25 + 1e-9
    assert "codex" not in coverage.proven
    assert ("codex", "replay_budget") in world.rescans(mark)


def test_a_drop_during_the_last_drain_is_in_the_same_publication(
        world, monkeypatch):
    """Detects (V4): a queue drop that happens while the last root drains,
    after every root's overflow check, so the publication advances that
    root's watermark with no `dropped` rescan beside it (a process that dies
    before its next drain loses the dropped events)."""
    p = world.producer()
    assert p.acquire()
    archive = p.roots[dp.root_key(world.specs[2])]
    real, injected = fse.Stream.drain, []

    def dropping(self, limit):
        if not injected and self is archive.stream:
            injected.append(True)
            world.fake.drop("overflow")
        return real(self, limit)

    monkeypatch.setattr(fse.Stream, "drain", dropping)
    mark = len(world.records())
    p.pump()
    assert injected
    assert sorted(world.rescans(mark)) == [("claude", "dropped"),
                                           ("codex", "dropped")]
    p.release()


def test_a_steady_one_shot_publishes_the_discovery_file_once(
        world, monkeypatch):
    """Detects (V7): a one-shot that rewrites and fsyncs the discovery file
    three times (the lease's generation, an empty arm publication, the
    release) on every report, every hook fire and every 10 s TUI tick."""
    world.established()
    assert world.catch_up().proven == {"claude", "codex"}
    target = frontier.discovery_state_path(world.app)
    real, writes = frontier._publish_json, []

    def counting(path, body):
        if pathlib.Path(path) == target:
            writes.append(body.get("coverage", {}).get("generation"))
        return real(path, body)

    monkeypatch.setattr(frontier, "_publish_json", counting)
    generation = world.coverage()["generation"]
    for _ in range(3):
        writes.clear()
        assert world.catch_up().proven == {"claude", "codex"}
        assert len(writes) <= 1
    assert world.coverage()["generation"] > generation


def test_kept_records_past_the_cap_become_one_dropped_rescan(
        world, monkeypatch):
    """Detects (CR5 over-cap, V8): repeated publication failures that keep
    change records without bound, or lose them past the cap without asking
    for a walk."""
    monkeypatch.setattr(dp, "RETAIN_CAP", 3)
    p = world.producer()
    assert p.acquire()
    real = frontier.write_registry

    def full(app_dir, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(frontier, "write_registry", full)
    day = world.sessions / "2026" / "07" / "20"
    for attempt in range(2):
        for i in range(3):
            world.write(day / _rollout(10 * attempt + i))
        with pytest.raises(OSError):
            p.pump()
    monkeypatch.setattr(frontier, "write_registry", real)
    mark = len(world.records())
    p.upkeep()
    assert world.rescans(mark) == [("codex", "dropped")]
    assert world.changes(mark) == []
    p.release()


# ── F29: uncovered roots ────────────────────────────────────────────────────

def test_a_caller_root_the_holder_never_watched_is_unproven(world):
    """Detects (F29, M17b): a CLI with its own CODEX_HOME, or a different
    role for the same path, trusting the holder's watermark for a root the
    holder never watched (its appends lost)."""
    p = world.producer()
    assert p.acquire()
    p.upkeep()
    other_home = world.base / "volB" / "other" / "sessions"
    other_home.mkdir(parents=True)
    other = [world.specs[0],
             RootSpec("codex", ROLE_CODEX_SESSIONS, str(other_home))]
    coverage = world.catch_up(other)
    assert coverage.unproven_reasons == {"codex": "uncovered_root"}
    assert coverage.proven == {"claude"}
    as_direct = [RootSpec("codex", ROLE_CODEX_DIRECT, str(world.archive))]
    coverage = world.catch_up(as_direct)
    assert coverage.unproven_reasons == {"codex": "uncovered_root"}
    p.release()


def test_a_held_replay_returns_offline_changes_as_extra_targets(world):
    """Detects (§5.4 step 3): a one-shot beside a live holder that misses a
    change the holder has not recorded yet, or writes a record itself."""
    p = world.producer()
    assert p.acquire()
    p.upkeep()
    path = world.write(world.claude / "p1" / "fresh.jsonl")
    mark = len(world.records())
    coverage = world.catch_up()
    assert coverage.proven == {"claude", "codex"}
    assert coverage.extra_targets == {"claude": frozenset({str(path)})}
    assert len(world.records()) == mark
    p.release()


# ── the fence's delivery proof (#789 fix5 R-FENCE) ──────────────────────────

def _files_under(*dirs) -> "set[str]":
    out = set()
    for top in dirs:
        for dirpath, _dirs, names in os.walk(top):
            out.update(os.path.join(dirpath, n) for n in names)
    return out


def _late_source(world, provider: str) -> pathlib.Path:
    path = (world.claude / "p1" / "late.jsonl" if provider == "claude"
            else world.sessions / "2026" / "07" / "20" / _rollout(9))
    path.write_text("{}\n")
    return path


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_write_still_in_flight_at_the_call_is_in_the_plan(world, held,
                                                             provider):
    """Detects (§5.4 fence, §9, #789 fix5 R-FENCE): a hookless write that
    completed just before a report but was still on its way to fseventsd
    when the replay was read (HistoryDone, a flush and a drain cannot
    deliver it), left out of the one-shot's plan while its provider counts
    as proven, so the report silently misses it; and a fence that writes
    inside a caller's root."""
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    path = _late_source(world, provider)
    world.fake.in_flight(str(path), FILE)
    roots_before = _files_under(*(spec.path for spec in world.specs))
    mark = len(world.records())
    try:
        coverage = world.catch_up()
        recorded = (provider, str(path)) in world.changes(mark)
    finally:
        if holder is not None:
            holder.release()
    assert provider in coverage.proven
    if held:
        assert str(path) in coverage.extra_targets.get(provider, ())
    else:
        assert recorded
    assert _files_under(*(spec.path for spec in world.specs)) == roots_before


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
def test_an_unusable_fence_directory_is_unproven_no_fence(world, held):
    """Detects (R-FENCE, #789 fix7 R6-1): a one-shot whose marker directory
    in the data dir cannot be made (here a file stands in its place)
    counting its providers as proven with no delivery proof, or falling
    back to a marker somewhere else (the temporary directory)."""
    world.established()
    (world.app / dp.FENCE_DIRNAME).write_text("")
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    try:
        coverage = world.catch_up()
    finally:
        if holder is not None:
            holder.release()
    assert coverage.proven == frozenset()
    assert coverage.unproven_reasons == {"claude": "no_fence",
                                         "codex": "no_fence"}
    assert "no_fence" in dp.UNPROVEN_REASONS
    assert not os.listdir(world.tmp)
    assert not world.fake.noticed


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
def test_one_marker_in_the_data_dir_proves_roots_on_other_devices(
        world, held):
    """Detects (#789 fix7 R6-1, machine safety and accuracy): a fence that
    writes its marker outside the data dir (the per-user temporary
    directory on the internal disk, one write per hook sync on the
    operator's machine, where only the data dir is on the external disk),
    one marker per root device instead of one per call, or a root whose
    device holds no marker directory left unproven although ids are
    system-wide (fix 6's cross-device probe). The data dir is on a fourth
    device here, apart from both roots' devices."""
    world.fake.add_device(4, "VOL-D", world.base / "volD")
    world.app = world.base / "volD" / "data"
    world.app.mkdir(parents=True)
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    paths = {p: _late_source(world, p) for p in ("claude", "codex")}
    for path in paths.values():
        world.fake.in_flight(str(path), FILE)
    mark = len(world.records())
    before = set(world.fake.noticed)
    try:
        coverage = world.catch_up()
        changes = world.changes(mark)
    finally:
        if holder is not None:
            holder.release()
    assert coverage.proven == {"claude", "codex"}
    for provider, path in paths.items():
        assert ((provider, str(path)) in changes or str(path)
                in coverage.extra_targets.get(provider, ()))
    markers = set(world.fake.noticed) - before
    assert len(markers) == 1
    fence = str(world.app / dp.FENCE_DIRNAME)
    assert all(os.path.dirname(m) == fence for m in markers)
    assert not os.listdir(world.tmp)
    assert not os.listdir(fence)


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_a_write_only_the_post_marker_replay_delivers_is_in_the_plan(
        world, held, provider):
    """Detects (#789 fix7 gate A, accuracy): a fence that takes the marker's
    arrival plus one flush and drain of the root stream as delivery. Fix 6
    measured that a write numbered before the marker can still be on its
    way to an already running stream (24-163 of 1,000 trials missed), so a
    report counted the provider proven and missed the write. Here the
    running streams never get the write; only a fresh history replay
    started after the marker arrived holds it."""
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    path = _late_source(world, provider)
    world.fake.in_flight(str(path), FILE, live_lag=NEVER)
    mark = len(world.records())
    try:
        coverage = world.catch_up()
        recorded = (provider, str(path)) in world.changes(mark)
    finally:
        if holder is not None:
            holder.release()
    assert provider in coverage.proven
    assert recorded or str(path) in coverage.extra_targets.get(provider, ())
    assert _fence_files(world) == set()


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
def test_a_replay_that_never_completes_in_budget_is_unproven(world, held):
    """Detects (#789 fix7 gate A, the §5.4 budget): a one-shot that counts
    its providers proven when the post-marker history replay never reached
    its ``HistoryDone`` within the budget (the replay, not the first
    flush, is the delivery proof), or that overruns its budget waiting for
    it."""
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    # Every stream started once the marker has arrived (the replays).
    world.fake.withhold_history_done_for = lambda stream: bool(
        world.fake.noticed) and not stream.watched.endswith(dp.FENCE_DIRNAME)
    path = _late_source(world, "claude")
    world.fake.in_flight(str(path), FILE, live_lag=NEVER)
    start = world.fake.now
    try:
        coverage = world.catch_up()
    finally:
        world.fake.withhold_history_done_for = None
        if holder is not None:
            holder.release()
    assert world.fake.noticed, "the marker never arrived"
    assert world.fake.now - start <= 1.0 + 2 * dp.LEASE_RETRY_S
    assert coverage.proven == frozenset()
    assert coverage.unproven_reasons == {"claude": "budget",
                                         "codex": "budget"}
    assert _fence_files(world) == set()


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
def test_a_marker_that_never_arrives_leaves_its_providers_unproven(
        world, held):
    """Detects (R-FENCE): a one-shot that counts a provider proven although
    its delivery proof never arrived, that overruns its budget waiting for
    it, or whose release moves a watermark past events it never drained
    (they would then never be recorded)."""
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    path = _late_source(world, "claude")
    world.fake.in_flight(str(path), FILE)
    world.fake.marker_blackhole = True
    budget = 1.0
    start = world.fake.now
    late: "list[int]" = []
    late_path = world.claude / "p1" / "later.jsonl"

    def sleep(seconds):
        world.fake.now += seconds
        if not late and world.fake.now >= start + budget:
            late_path.write_text("{}\n")
            late.append(world.fake.emit(str(late_path), FILE))

    mark = len(world.records())
    try:
        coverage = dp.catch_up(world.app, list(world.specs),
                               budget_s=budget, clock=lambda: world.fake.now,
                               sleep=sleep)
    finally:
        if holder is not None:
            holder.release()
    assert world.fake.now - start <= budget + 2 * dp.LEASE_RETRY_S
    assert coverage.proven == frozenset()
    assert coverage.unproven_reasons == {"claude": "budget",
                                         "codex": "budget"}
    if held:
        return
    assert late, "the budget never elapsed in a wait"
    through = world.root_entry(world.claude)["through_id"]
    assert through < late[0] or (
        ("claude", str(late_path)) in world.changes(mark))
    world.fake.marker_blackhole = False
    again = len(world.records())
    coverage = world.catch_up()
    assert "claude" in coverage.proven
    planned = {p for _prov, p in world.changes(mark)}
    planned |= set(coverage.extra_targets.get("claude", ()))
    assert {str(path), str(late_path)} <= planned, (again, planned)


def _fence_files(world) -> "set[str]":
    """Files in the fence directory, and anything in the temporary
    directory (where no marker may ever go, #789 fix7 R6-1)."""
    return _files_under(world.app / dp.FENCE_DIRNAME, world.tmp)


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
def test_the_fence_leaves_no_marker_file_behind(world, held):
    """Detects (R-FENCE bounded cost, #789 fix6 R6-2): a fence that leaves a
    file in the data dir or the temporary directory on every report
    (unbounded growth), or that writes on a volume no caller root is on."""
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    try:
        for _ in range(3):
            assert world.catch_up().proven == {"claude", "codex"}
    finally:
        if holder is not None:
            holder.release()
    assert world.fake.noticed, "no fence marker reached a stream"
    assert _fence_files(world) == set()
    assert not any(p.startswith(str(world.base / "volC"))
                   for p in world.fake.noticed)


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
@pytest.mark.parametrize("foreign", ["marker", "f-1-0123456789abcdef"])
def test_another_callers_marker_event_never_proves_delivery(world, held,
                                                            foreign):
    """Detects (#789 fix6 R6-2, accuracy): a fence that accepts any newer
    event in its marker directory as its own proof. Another caller's older
    marker write, numbered while a hookless write queued behind it in the
    kernel is still in flight, then stands in for this call's own marker:
    the provider counts as proven and the report misses that write."""
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    fence = world.app / dp.FENCE_DIRNAME
    world.fake.foreign_markers.append(
        (str(fence / foreign), {"created", "modified", "is_file"}))
    path = _late_source(world, "claude")
    world.fake.in_flight(str(path), FILE)
    world.fake.marker_lag = 1
    mark = len(world.records())
    try:
        coverage = world.catch_up()
        recorded = ("claude", str(path)) in world.changes(mark)
    finally:
        if holder is not None:
            holder.release()
    assert not world.fake.foreign_markers, "the foreign event never arrived"
    assert "claude" in coverage.proven
    assert recorded or str(path) in coverage.extra_targets.get("claude", ())
    assert _fence_files(world) == set()


@pytest.mark.parametrize("exit_path", ["timeout", "exception"])
def test_the_marker_file_is_removed_on_every_exit_path(world, monkeypatch,
                                                       exit_path):
    """Detects (#789 fix6 R6-2, machine safety): a marker file left in the
    data dir or the temporary directory when the proof times out or a step
    raises, so each failed report adds a file."""
    world.established()
    if exit_path == "timeout":
        world.fake.marker_blackhole = True
        coverage = world.catch_up()
        assert coverage.proven == frozenset()
    else:
        real = fse.Stream.drain

        def failing(self, limit):
            if os.path.basename(self.binding.canonical) == (
                    dp.FENCE_DIRNAME):
                raise RuntimeError("injected")
            return real(self, limit)

        monkeypatch.setattr(fse.Stream, "drain", failing)
        with pytest.raises(RuntimeError):
            world.catch_up()
    assert _fence_files(world) == set()


def test_stale_fence_leftovers_are_swept_within_a_cap(world):
    """Detects (#789 fix6 R6-2, machine safety): marker files a crashed
    caller left behind accumulating without bound, a sweep that removes
    more than a bounded number per call (a report stalled on a huge
    directory), or one that touches anything outside the fence directory
    or a file a live caller may still be waiting on."""
    world.established()
    fence = world.app / dp.FENCE_DIRNAME
    fence.mkdir(mode=0o700, exist_ok=True)
    import time as _time
    old = _time.time() - 120
    stale = []
    for i in range(20):
        f = fence / f"f-999-{i:016x}"
        f.write_text("")
        os.utime(f, (old, old))
        stale.append(f)
    fresh = [fence / "f-998-fresh0", fence / "f-998-fresh1"]
    for f in fresh:
        f.write_text("")
    subdir = fence / "keep-dir"
    subdir.mkdir()
    os.utime(subdir, (old, old))
    outside = world.app / "outside-old"
    outside.write_text("")
    os.utime(outside, (old, old))
    assert world.catch_up().proven == {"claude", "codex"}
    assert sum(1 for f in stale if f.exists()) == 20 - 16
    assert all(f.exists() for f in fresh)
    assert subdir.is_dir() and outside.exists()
    assert world.catch_up().proven == {"claude", "codex"}
    assert not any(f.exists() for f in stale)
    assert all(f.exists() for f in fresh)
    assert subdir.is_dir() and outside.exists()


def _is_marker_stream(stream) -> bool:
    return os.path.basename(stream.binding.canonical) == dp.FENCE_DIRNAME


@pytest.mark.parametrize("held", [False, True], ids=["lease", "beside_holder"])
@pytest.mark.parametrize("crossing", ["history", "before_flush",
                                      "before_drain"])
def test_no_blocking_step_starts_after_the_deadline(world, monkeypatch, held,
                                                    crossing):
    """Detects (#789 fix6 R6-3, the §5.4 budget): a one-shot that starts a
    stream, a flush or a drain batch after its deadline has passed (one
    uninterruptible FlushSync took about a second in the fix-5 fence
    certification), so a report or hook fire overruns its 1 s budget, or
    that counts a provider proven although the post-marker flush or drain
    was cut off."""
    world.established()
    holder = None
    if held:
        holder = world.producer()
        assert holder.acquire()
        holder.upkeep()
    if crossing == "history":
        world.fake.withhold_history_done = True
    budget = 1.0
    deadline = world.fake.now + budget
    inside = []
    late_steps: "list[str]" = []
    state = {"marker_seen": False}
    real_start, real_flush, real_drain = (
        fse.Stream.start, fse.Stream.flush_sync, fse.Stream.drain)

    def note(name):
        if inside and world.fake.now >= deadline:
            late_steps.append(name)

    def start(self):
        note("start")
        return real_start(self)

    def flush_sync(self):
        note("flush_sync")
        real_flush(self)
        if (crossing == "before_drain" and state["marker_seen"]
                and not _is_marker_stream(self) and inside):
            world.fake.now = deadline + 0.001

    def drain(self, limit):
        note("drain")
        events = real_drain(self, limit)
        if inside and _is_marker_stream(self) and any(
                "created" in ev.flags or "modified" in ev.flags
                for ev in events):
            state["marker_seen"] = True
            if crossing == "before_flush":
                world.fake.now = deadline + 0.001
        return events

    monkeypatch.setattr(fse.Stream, "start", start)
    monkeypatch.setattr(fse.Stream, "flush_sync", flush_sync)
    monkeypatch.setattr(fse.Stream, "drain", drain)
    inside.append(True)
    try:
        coverage = world.catch_up(budget_s=budget)
    finally:
        inside.clear()
        if holder is not None:
            holder.release()
    assert late_steps == []
    assert coverage.proven == frozenset()
    expected = ("discovery_rescan:replay_budget"
                if crossing == "history" and not held else "budget")
    assert coverage.unproven_reasons == {"claude": expected,
                                         "codex": expected}
    assert _fence_files(world) == set()


def test_the_run_loop_is_never_woken_after_its_thread_may_have_exited():
    """Detects (#789 fix5, machine safety): a stream release that reads the
    run-loop reference under the backend lock but wakes it after letting
    the lock go. The loop thread, seeing no streams, exits and frees its
    run loop in between, and the wake-up traps (EXC_BREAKPOINT in
    CFRunLoopWakeUp, observed during the fence certification): the report,
    hook or TUI process dies with SIGTRAP. Here the loop thread exits as
    soon as the lock is free and no stream is left."""
    backend = fse._CoreServicesBackend()
    freed = []

    class _Loop:
        pass

    class _CF:
        @staticmethod
        def CFRunLoopStop(ref):
            assert ref not in freed, "woke a run loop its thread freed"

    class _ExitingLock:
        def __init__(self):
            import threading
            self.inner = threading.Lock()

        def __enter__(self):
            self.inner.acquire()
            return self

        def __exit__(self, *exc):
            self.inner.release()
            if backend._streams == 0 and backend._loop_ref is not None:
                freed.append(backend._loop_ref)      # the thread exits
                backend._loop_ref = None
                backend._loop_thread = None
            return False

    backend.CF = _CF
    backend._lock = _ExitingLock()
    backend._loop_ref = _Loop()
    backend._streams = 1
    backend._released()
    assert backend._streams == 0


def test_the_unavailable_seam_forces_the_fallback(world, monkeypatch):
    """Detects (§5.12, F9 seam): a mechanism the hidden seam cannot turn
    off, so Task C's fallback measurement would measure coverage."""
    monkeypatch.setenv("CCTALLY_DISCOVERY_MECHANISM", "unavailable")
    assert not fse.available()
    assert not world.producer().acquire()
    coverage = world.catch_up()
    assert coverage.proven == frozenset()
    assert set(coverage.unproven_reasons.values()) == {
        "mechanism_unavailable"}


def test_diagnostics_carry_no_paths(world):
    """Detects (§11): a path or volume identity leaking into diagnostics."""
    p = world.producer()
    assert p.acquire()
    p.upkeep()
    text = json.dumps(p.diagnostics())
    p.release()
    assert str(world.base) not in text and "VOL-" not in text


# ── idle cost, durable watermarks, drains and callback loss (CR2–CR9) ──────

class _Home:
    """A boot volume holding HOME, the data dir under it, a present Claude
    root and a missing Codex root watched through HOME (its nearest existing
    ancestor), so every write in the data dir, and anything else under HOME,
    reaches the missing root's stream."""

    def __init__(self, base: pathlib.Path, monkeypatch):
        self.fake = FakeFSEvents()
        fse.set_backend(self.fake)
        self.fake.add_device(1, "VOL-A", base / "volA", history=True,
                             boot_volume=True)
        self.home = base / "volA" / "home"
        self.app = self.home / ".local" / "share" / "cctally"
        self.app.mkdir(parents=True)
        self.claude = self.home / ".claude" / "projects"
        (self.claude / "p1").mkdir(parents=True)
        self.missing = self.home / ".codex" / "sessions"
        self.specs = [
            RootSpec("claude", ROLE_CLAUDE_PROJECTS, str(self.claude)),
            RootSpec("codex", ROLE_CODEX_SESSIONS, str(self.missing))]
        self.publishes = []
        real = frontier.write_registry

        def counting(app_dir, **kw):
            self.publishes.append(len(kw.get("records") or ()))
            out = real(app_dir, **kw)
            if self.echo:
                # A real stream on HOME reports the producer's own writes.
                for path in (frontier.discovery_state_path(self.app),
                             frontier.activity_marker_path(self.app),
                             frontier.ledger_state_path(self.app)):
                    self.fake.emit(str(path), {"modified", "is_file"})
            return out

        self.echo = False
        monkeypatch.setattr(frontier, "write_registry", counting)

    def producer(self):
        return dp.Producer(self.app, root_specs=lambda: list(self.specs),
                           role=dp.ROLE_HOLDER, clock=lambda: self.fake.now)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("CCTALLY_DISCOVERY_MECHANISM", raising=False)
    h = _Home(pathlib.Path(os.path.realpath(tmp_path)), monkeypatch)
    yield h
    fse.set_backend(None)


def test_own_data_dir_and_unrelated_home_events_never_publish(home):
    """Detects (CR2, machine safety): a producer whose missing root is
    watched through HOME publishing on its own discovery-file, journal,
    sidecar, store and WAL writes (each publication's write causing the
    next, about once a second all day) and on any unrelated HOME churn,
    or letting those events fill the shared queue (an overflow then
    forces a `dropped` walk for every provider)."""
    p = home.producer()
    assert p.acquire()
    p.pump()
    mark = len(home.publishes)
    events = p.diagnostics()["events"]
    for path in (frontier.discovery_state_path(home.app),
                 frontier.activity_marker_path(home.app),
                 frontier.ledger_state_path(home.app),
                 home.app / "cache.db", home.app / "cache.db-wal",
                 home.app / "logs" / "dashboard.log",
                 home.home / "Library" / "Caches" / "x.db"):
        home.fake.emit(str(path), {"modified", "is_file"})
        p.pump()
    home.fake.emit(str(home.home / "Library"), {"modified", "is_dir",
                                                "inode_meta"})
    p.pump()
    assert len(home.publishes) == mark
    assert p.diagnostics()["events"] == events, (
        "unrelated events reached the shared queue")
    source = home.claude / "p1" / "s.jsonl"
    source.write_text("{}\n")
    home.fake.emit(str(source), FILE)
    p.pump()
    assert home.publishes[mark:] == [1]
    p.release()


def test_fence_markers_never_become_records_or_wake_a_holder(home):
    """Detects (R-FENCE, machine safety): a one-shot's fence marker write
    journaled as a source change, queued on a holder's or an observer's
    stream (a missing root watched through HOME sees the data dir), or
    making the holder publish, so every report costs each dashboard a
    publication."""
    p = home.producer()
    assert p.acquire()
    p.upkeep()
    observer = fse.Stream(fse.root_binding(str(home.missing)), fse.SINCE_NOW,
                          keep=dp.event_filter(str(home.missing), home.app))
    assert observer.start()
    mark = len(home.publishes)
    events = p.diagnostics()["events"]

    def sleep(seconds):
        home.fake.now += seconds

    for _ in range(2):
        dp.catch_up(home.app, list(home.specs), budget_s=1.0,
                    clock=lambda: home.fake.now, sleep=sleep)
        p.pump()
    assert home.fake.noticed, "no fence marker reached a stream"
    assert len(home.publishes) == mark
    assert p.diagnostics()["events"] == events
    assert observer.drain(100) == []
    observer.stop()
    p.release()
    # Without a holder the one-shot takes the lease and publishes; its
    # marker is still no record.
    before = home.publishes[:]
    dp.catch_up(home.app, list(home.specs), budget_s=1.0,
                clock=lambda: home.fake.now, sleep=sleep)
    assert sum(home.publishes[len(before):]) == 0
    raw = frontier.activity_marker_path(home.app)
    lines = raw.read_bytes().splitlines() if raw.exists() else []
    assert not any(str(home.app) in json.loads(line).get("path", "")
                   for line in lines)


def test_an_idle_producer_publishes_at_most_once_per_upkeep_interval(home):
    """Detects (CR2, spec §5.3 idle cost): an idle holder that rewrites the
    discovery file on every pump, every binding check or every echo of its
    own writes, instead of one rewrite per upkeep interval."""
    home.echo = True
    p = home.producer()
    assert p.acquire()
    mark = len(home.publishes)
    last_bindings = home.fake.now
    minutes = 5
    while home.fake.now < minutes * 60:
        home.fake.now += 0.25
        p.pump()
        if p.upkeep_due():
            p.upkeep()
        if home.fake.now - last_bindings >= dp.WATCHDOG_INTERVAL_S:
            last_bindings = home.fake.now
            p.check_bindings()
    assert len(home.publishes) - mark <= minutes + 1, home.publishes[mark:]
    home.echo = False
    p.release()


def test_a_failed_publication_keeps_the_watermark_and_the_records(
        world, monkeypatch):
    """Detects (CR5, D5): a watermark advanced before the write carrying
    its records succeeded, so an ENOSPC/EIO/EPERM write loses the records
    and the next publication covers the lost paths (consumers never read
    them)."""
    world.established()
    p = world.producer()
    assert p.acquire()
    claude = dp.root_key(world.specs[0])
    before = world.root_entry(world.claude)["through_id"]
    path = world.write(world.claude / "p1" / "lost.jsonl")
    real = frontier.write_registry
    failures = [OSError(28, "no space")]

    def failing(app_dir, **kw):
        if failures and kw.get("records"):
            raise failures.pop()
        return real(app_dir, **kw)

    monkeypatch.setattr(frontier, "write_registry", failing)
    mark = len(world.records())
    with pytest.raises(OSError):
        p.pump()
    assert world.root_entry(world.claude)["through_id"] == before
    assert p.roots[claude].through_id == before
    p.upkeep()
    entry = world.root_entry(world.claude)
    assert entry["through_id"] > before
    assert (("claude", str(path)) in world.changes(mark)
            or ("claude", "dropped") in world.rescans(mark))
    p.release()


@pytest.mark.parametrize("budget", ["ample", "starved"])
def test_release_never_publishes_a_watermark_past_undrained_events(
        world, budget):
    """Detects (CR6): a release or upkeep that drains one batch (4,096
    events) and then publishes the current event id, or stops the streams
    and discards the rest, so a successor skips every event still queued.
    With the release budget exhausted the watermark stays behind the first
    event not recorded."""
    world.established()
    ticks = {"n": 0}

    def clock():
        if budget == "starved":
            ticks["n"] += 1
            return world.fake.now + ticks["n"] * 0.5
        return world.fake.now

    p = dp.Producer(world.app, root_specs=lambda: list(world.specs),
                    role=dp.ROLE_HOLDER, clock=clock)
    assert p.acquire()
    ids = {}
    for n in range(dp.DRAIN_BATCH + 900):
        path = world.claude / "p1" / f"s{n}.jsonl"
        ids[str(path)] = world.fake.emit(str(path), FILE)
    p.release()
    recorded = {path for provider, path in world.changes()
                if provider == "claude"}
    through = world.root_entry(world.claude)["through_id"]
    missed = [i for path, i in ids.items()
              if i <= through and path not in recorded]
    assert not missed, f"{len(missed)} events at or below the watermark"
    if budget == "ample":
        assert recorded >= set(ids)


def test_upkeep_before_history_done_does_not_advance_a_delivered_id(world):
    """Detects (CR6): an upkeep that trusts `latest_event_id()` on a volume
    whose replay has not reached HistoryDone, publishing an id the stream
    delivered but the producer never recorded."""
    world.established()
    world.fake.withhold_history_done = True
    p = world.producer()
    assert p.acquire()
    sessions = dp.root_key(world.specs[1])
    root = p.roots[sessions]
    before = world.root_entry(world.sessions)["through_id"]
    index = world.fake.streams.index(root.stream._handle)
    world.fake.advance_ids(5)
    world.fake.deliver_raw(index, [(
        "elsewhere/x.jsonl", fse.bits_from_flags({"modified", "is_file"}),
        world.fake.event_id, None)])
    p.upkeep()
    assert world.root_entry(world.sessions)["through_id"] == before
    world.fake.deliver_raw(index, [(
        root.stream._handle.watched, fse.bits_from_flags({"history_done"}),
        0, None)])
    p.upkeep()
    assert world.root_entry(world.sessions)["through_id"] > before
    p.release()


def test_a_callback_failure_becomes_a_dropped_rescan(world):
    """Detects (CR9): a CoreServices callback that swallows an exception and
    drops its batch with no loss accounting (the batch's changes are never
    recorded and nothing asks for a walk)."""
    import types

    p = world.producer()
    assert p.acquire()
    mark = len(world.records())

    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("CoreFoundation call failed")

    root = next(iter(p.roots.values()))
    callback = fse._CoreServicesStream.__new__(fse._CoreServicesStream)
    callback.backend = types.SimpleNamespace(CF=Broken())
    callback.deliver = root.stream._deliver
    callback._on_events(None, None, 1, None, None, None)
    p.pump()
    assert sorted(world.rescans(mark)) == [("claude", "dropped"),
                                           ("codex", "dropped")]
    p.release()


# ── the root set ────────────────────────────────────────────────────────────

def test_missing_configured_locations_join_the_root_set(tmp_path,
                                                        monkeypatch):
    """Detects (§5.3 root set): a configured Codex home or Claude projects
    dir that does not exist yet left unwatched, so its creation and first
    sources are never seen; and a read path's root set changed by it."""
    from conftest import load_script, redirect_paths
    ns = load_script()
    base = pathlib.Path(os.path.realpath(tmp_path))
    redirect_paths(ns, monkeypatch, base / "data")
    monkeypatch.setenv("HOME", str(base / "home"))
    (base / "home").mkdir()
    claude_dir = base / "claude-cfg"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    native = base / "native"
    (native / "sessions").mkdir(parents=True)
    missing = base / "not-yet"
    monkeypatch.setenv("CODEX_HOME", f"{native},{missing}")
    cache = sys.modules["_cctally_cache"]
    specs = {(s.provider, s.role, s.path)
             for s in cache.discovery_root_specs()}
    assert ("claude", ROLE_CLAUDE_PROJECTS,
            str(claude_dir / "projects")) in specs
    for role, path in ((ROLE_CODEX_SESSIONS, missing / "sessions"),
                       (ROLE_CODEX_ARCHIVE, missing / "archived_sessions"),
                       (ROLE_CODEX_DIRECT, missing),
                       (ROLE_CODEX_SESSIONS, native / "sessions"),
                       (ROLE_CODEX_ARCHIVE, native / "archived_sessions")):
        assert ("codex", role, str(path)) in specs
    walk_roots = [r.walk_root for r in cache._codex_provider_roots()]
    assert walk_roots == [native / "sessions"]


# ── the delivery notification (#789 fix8 R-DURABLE) ───────────────────────

def test_a_delivered_batch_notifies_once_and_a_filtered_one_never(world):
    """Detects (#789 fix8 R-DURABLE): a delivery that reaches the shared
    queue without telling the producer thread (which then sleeps out its
    step before the record), a notification for a batch the stream's own
    filter discarded (a wake per irrelevant write), or a raising
    notification that loses the batch."""
    calls = []
    kept = str(world.claude / "p1" / "kept.jsonl")
    stream = fse.Stream(fse.root_binding(str(world.claude)), fse.SINCE_NOW,
                        keep=lambda path, flags: path == kept)
    assert stream.start()
    fse.set_delivery_notify(lambda: calls.append(1))
    try:
        world.fake.emit(str(world.claude / "p1" / "other.jsonl"), FILE)
        assert calls == []
        world.fake.emit(kept, FILE)
        assert calls == [1]
        assert [ev.path for ev in stream.drain(10)] == [kept]

        def raising():
            raise RuntimeError("notify failed")

        fse.set_delivery_notify(raising)
        world.fake.emit(kept, FILE)
        assert [ev.path for ev in stream.drain(10)] == [kept]
        assert not stream.overflowed()
    finally:
        fse.set_delivery_notify(None)
        stream.stop()


# ── the real mechanism (smoke) ──────────────────────────────────────────────

_SMOKE = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    import _lib_fsevents as fse
    if not fse.available():
        print("UNAVAILABLE"); raise SystemExit(0)
    root = os.path.realpath(sys.argv[2])
    binding = fse.root_binding(root)
    stream = fse.Stream(binding, fse.SINCE_NOW)
    if not stream.start():
        print("START_FAILED"); raise SystemExit(1)
    time.sleep(0.5)
    target = os.path.join(root, "one.jsonl")
    with open(target, "w") as fh:
        fh.write("{}\\n")
    deadline = time.monotonic() + 6
    seen, delivered = False, 0
    while time.monotonic() < deadline and not seen:
        stream.flush_sync()
        events = stream.drain(1000)
        delivered += len(events)
        seen = any(ev.path == target for ev in events)
        if not seen:
            time.sleep(0.2)
    stream.stop()
    print("SEEN" if seen else ("MISSED" if delivered else "SILENT"))
""")


@pytest.mark.skipif(sys.platform != "darwin", reason="FSEvents is macOS")
def test_the_real_mechanism_delivers_a_write(tmp_path):
    """Detects (§5.1, §7 smoke; CR7): a CoreServices binding, run-loop or
    translation fault that no fake can show (every covered plan would rest
    on a stream that never delivers). Only a delivered write passes: an
    environment whose streams start but deliver nothing at all skips with
    its reason instead of passing vacuously (Task C certifies live delivery
    on a real Mac)."""
    root = tmp_path / "watched"
    root.mkdir()
    env = {k: v for k, v in os.environ.items()
           if k != "CCTALLY_DISCOVERY_MECHANISM"}
    proc = subprocess.run(
        [sys.executable, "-c", _SMOKE, str(REPO_ROOT / "bin"), str(root)],
        capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr[-2000:]
    status = proc.stdout.strip()
    if status == "UNAVAILABLE":
        pytest.skip("FSEvents is unavailable in this environment")
    if status == "SILENT":
        pytest.skip("FSEvents streams start but deliver no events in this "
                    "environment (the LAN test runner); live delivery is "
                    "certified on a real Mac by Task C")
    assert status == "SEEN", proc.stdout


# ── #789 fix10 R-HELDOPEN: the fake's held-open writer ─────────────────────

def test_a_held_open_append_reaches_no_fsevents_path_until_close(world):
    """Detects (#789 fix10 R-HELDOPEN, the fake's contract): a fake that lets
    an append through a held-open descriptor reach a plan through a flush,
    the one-shot fence's marker, a replay or a producer restart, which would
    let a held-open RED pass for the wrong reason (macOS posts the content
    change only at the close of a written vnode); or a writer whose creation
    or close emits other than once."""
    world.established()
    path = world.sessions / "2026" / "07" / "20" / _rollout(5)
    holder = world.producer()
    assert holder.acquire()
    holder.upkeep()
    mark = len(world.records())
    writer = world.fake.open_writer(path)
    writer.write("{}\n")
    holder.upkeep()
    assert world.changes(mark) == [("codex", str(path))]
    device = world.fake.devices[2]
    ids, history = world.fake.event_id, len(device.events)
    mark = len(world.records())
    writer.write("{}\n")
    assert path.read_bytes() == b"{}\n{}\n"
    assert (world.fake.event_id, len(device.events)) == (ids, history)
    assert world.fake.pending == [] and world.fake.lagged == []
    holder.upkeep()                     # a flush and a drain
    holder.release()
    coverage = world.catch_up()         # the fence marker and its replay
    assert "codex" in coverage.proven
    assert str(path) not in coverage.extra_targets.get("codex", ())
    restarted = world.producer()        # a producer restart replays
    assert restarted.acquire()
    restarted.upkeep()
    assert world.changes(mark) == []
    writer.close()
    restarted.upkeep()
    assert world.changes(mark) == [("codex", str(path))]
    restarted.release()


# ── #789 fix12: Codex roots get no stream, record, wake or fence ───────────

def test_a_codex_root_change_publishes_no_codex_record(world, monkeypatch):
    """Detects (#789 fix12 Q2'): a Codex filesystem record (a change or a
    rescan) published to the shared journal, or a Codex root streamed at
    all. FSEvents reports a held-open Codex rollout's appends only at close,
    so Codex discovery stays on the fallback planner; and the legacy marker
    decoder keeps a record's provider and path but drops its kind, so a
    Codex filesystem record would read as hook-ticket activity there. A
    Claude change in the same batch is still recorded, and a one-shot
    reports Codex with its closed reason, unfenced."""
    monkeypatch.setattr(frontier, "DISCOVERY_COVERED_PROVIDERS",
                        _PRODUCT_COVERED)
    holder = world.producer()
    assert holder.acquire()
    holder.upkeep()
    world.write(world.sessions / "2026" / "07" / "20" / _rollout())
    world.write(world.archive / _rollout(2))
    claude = world.write(world.claude / "p1" / "s.jsonl")
    world.fake.drop("overflow")
    holder.pump()
    holder.upkeep()
    assert [r for r in world.records() if r.get("provider") == "codex"] == []
    assert ("claude", str(claude)) in world.changes()
    assert {e["provider"] for e in world.coverage().get("roots", [])} == {
        "claude"}
    assert all(root.spec.provider == "claude"
               for root in holder.roots.values())
    holder.release()
    coverage = world.catch_up()
    assert coverage.unproven_reasons.get("codex") == (
        "incomplete:held_open_writers")
    assert "claude" in coverage.proven
    assert [r for r in world.records() if r.get("provider") == "codex"] == []


@pytest.mark.parametrize("holder_live", [True, False])
def test_a_listed_codex_reason_never_replaces_held_open_writers(
        world, monkeypatch, holder_live):
    """Detects (#789 fix13 P3): a one-shot that reports a Codex reason an
    earlier build listed in the discovery file (``too_many_aliases``) instead
    of the closed ``incomplete:held_open_writers``, whether it replays from a
    live holder or holds the lease itself. Codex's reason is fixed: it is
    never covered, whatever the registry still lists."""
    monkeypatch.setattr(frontier, "DISCOVERY_COVERED_PROVIDERS",
                        _PRODUCT_COVERED)
    holder = world.producer()
    assert holder.acquire()
    holder.upkeep()
    frontier.write_registry(world.app, coverage={"incomplete_add": [
        {"provider": "codex", "reason": "too_many_aliases"}]})
    assert ("codex", "too_many_aliases") in dp._listed_incomplete(world.app)
    if not holder_live:
        holder.release()
    try:
        coverage = world.catch_up()
    finally:
        if holder_live:
            holder.release()
    assert coverage.unproven_reasons.get("codex") == (
        "incomplete:held_open_writers")
    assert "codex" not in coverage.proven
