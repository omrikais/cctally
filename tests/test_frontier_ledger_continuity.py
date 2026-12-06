"""The activity ledger proves gap-free consumption (#769 S6, #716 Task A).

The ticket ledger is rotated at 4 MiB by replacement with a file holding only
the latest payload, and the existing inode and byte-offset checks fail closed
within one process but cannot prove that a consumer saw every ticket across a
rotation or a restart. An inode number is reusable, a sidecar can be lost, and
two consumers can drift onto different ledger generations without either one
noticing.

So each ticket takes the next durable sequence under the activity-marker lock,
rotation advances a ledger epoch while the sequence keeps counting globally,
and each consumer persists its acknowledged ``(epoch, sequence)``. SEVEN named
discontinuities force exhaustive recovery, and each one is asserted below to
produce ``full`` with its own reason rather than ``caught_up``.

The seventh is the cross-consumer one. Two consumers legitimately sit at
different sequences inside one generation, because they plan and commit
independently, but two different GENERATIONS are irreconcilable: neither one
can tell which tickets the other already consumed, so only an exhaustive walk
restores a shared frontier.
"""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _lib_ingest_frontier as frontier  # noqa: E402


# ── the pure kernel ────────────────────────────────────────────────────────

def _classify(**kwargs):
    base = dict(
        ack_epoch="e1", ack_sequence=10, epoch="e1", tail_sequence=10,
        sequences=(),
    )
    base.update(kwargs)
    return frontier.classify_ledger_continuity(**base)


def test_an_unchanged_epoch_with_no_new_tickets_is_continuous():
    assert _classify() is None


def test_a_contiguous_run_from_the_acknowledged_sequence_is_continuous():
    assert _classify(sequences=(11, 12, 13), tail_sequence=13) is None


def test_a_changed_epoch_forces_recovery():
    assert _classify(epoch="e2", tail_sequence=11, sequences=(11,)) == (
        "ledger_epoch_changed")


def test_a_first_sequence_beyond_acknowledged_plus_one_is_a_gap():
    assert _classify(sequences=(12,), tail_sequence=12) == "ledger_sequence_gap"


def test_a_gap_inside_the_run_is_a_gap():
    assert _classify(sequences=(11, 13), tail_sequence=13) == (
        "ledger_sequence_gap")


def test_a_repeated_sequence_is_a_duplicate():
    assert _classify(sequences=(11, 11), tail_sequence=11) == (
        "ledger_sequence_duplicated")


def test_a_sequence_that_goes_backwards_regresses():
    assert _classify(sequences=(11, 12, 11), tail_sequence=12) == (
        "ledger_sequence_regressed")


def test_a_first_sequence_below_acknowledged_plus_one_regresses():
    assert _classify(sequences=(5,), tail_sequence=12) == (
        "ledger_sequence_regressed")


def test_an_acknowledgement_beyond_the_ledger_tail_forces_recovery():
    assert _classify(ack_sequence=40, tail_sequence=10) == (
        "ledger_cursor_beyond_tail")


def test_a_ticket_without_a_sequence_is_legacy_and_forces_recovery():
    """A marker written before this protocol carries no sequence at all."""
    assert _classify(sequences=(None,), tail_sequence=11) == (
        "ledger_legacy_record")


def test_an_unknown_ledger_state_forces_recovery():
    """An absent or unreadable sidecar reports no epoch, which never matches."""
    assert _classify(epoch=None, tail_sequence=0) == "ledger_epoch_changed"


# ── the two consumers must agree ───────────────────────────────────────────

def test_two_consumers_on_one_epoch_reconcile():
    assert frontier.reconcile_acknowledgements(("e1", 10), ("e1", 4)) is None


def test_two_consumers_on_different_epochs_cannot_reconcile():
    assert frontier.reconcile_acknowledgements(("e1", 10), ("e2", 10)) == (
        "ledger_acknowledgements_irreconcilable")


def test_a_missing_acknowledgement_reconciles_with_anything():
    assert frontier.reconcile_acknowledgements(None, ("e1", 4)) is None
    assert frontier.reconcile_acknowledgements(("e1", 4), None) is None


# ── the writer ─────────────────────────────────────────────────────────────

def _tickets(app_dir: pathlib.Path):
    raw = frontier.activity_marker_path(app_dir).read_bytes()
    return [json.loads(line) for line in raw.splitlines()]


def test_each_ticket_takes_the_next_global_sequence(tmp_path):
    app_dir = tmp_path / "data"
    for index in range(3):
        assert frontier.record_activity(app_dir, "codex", f"/a/{index}.jsonl")
    assert [item["seq"] for item in _tickets(app_dir)] == [1, 2, 3]
    epochs = {item["epoch"] for item in _tickets(app_dir)}
    assert len(epochs) == 1


def test_the_sequence_is_global_across_providers(tmp_path):
    """One byte cursor is shared, so one counter has to cover both."""
    app_dir = tmp_path / "data"
    frontier.record_activity(app_dir, "codex", "/a/0.jsonl")
    frontier.record_activity(app_dir, "claude", "/b/0.jsonl")
    frontier.record_activity(app_dir, "codex", "/a/1.jsonl")
    assert [item["seq"] for item in _tickets(app_dir)] == [1, 2, 3]


def test_rotation_starts_a_new_epoch_at_zero_and_links_the_closed_tail(
    tmp_path, monkeypatch,
):
    """Detects (#789 F12): a format-2 rotation that keeps v1's continued
    numbering, or that writes no link, so a caught-up consumer could never
    cross it without a full walk."""
    app_dir = tmp_path / "data"
    frontier.record_activity(app_dir, "codex", "/a/0.jsonl")
    first = _tickets(app_dir)[0]
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 1)
    frontier.record_activity(app_dir, "codex", "/a/1.jsonl")
    rotated = _tickets(app_dir)
    assert len(rotated) == 1, "rotation keeps only the new epoch's records"
    assert rotated[0]["seq"] == 1
    assert rotated[0]["epoch"] != first["epoch"]
    ledger = frontier.read_ledger_state(app_dir)
    discovery = frontier.read_discovery_state(app_dir, ledger)
    assert discovery.valid
    assert discovery.previous == (first["epoch"], first["seq"])


def test_a_lost_ledger_state_mints_a_fresh_epoch(tmp_path):
    """A sequence that restarts under the OLD epoch would look continuous."""
    app_dir = tmp_path / "data"
    frontier.record_activity(app_dir, "codex", "/a/0.jsonl")
    before = _tickets(app_dir)[0]["epoch"]
    frontier.ledger_state_path(app_dir).unlink()
    frontier.record_activity(app_dir, "codex", "/a/1.jsonl")
    assert _tickets(app_dir)[-1]["epoch"] != before


# ── the reader, end to end ─────────────────────────────────────────────────

def _store(tmp_path) -> pathlib.Path:
    """The smallest cache store `seed_provider` will certify."""
    path = tmp_path / "cache.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "CREATE TABLE codex_session_files("
            "path TEXT PRIMARY KEY, size_bytes INTEGER, mtime_ns INTEGER,"
            " last_byte_offset INTEGER, last_ingested_at TEXT,"
            " ingest_complete INTEGER NOT NULL DEFAULT 1,"
            " device_id INTEGER, inode INTEGER)")
        conn.execute(
            "INSERT INTO cache_meta VALUES(?, '1')",
            (frontier.CODEX_FULL_WALK_COMPLETE_KEY,))
        conn.commit()
    finally:
        conn.close()
    return path


@pytest.fixture
def seeded(tmp_path):
    """A seeded Codex certificate over a store and a root that already exist.

    The rollout is created BEFORE the seed on purpose: creating a file inside
    a tracked root moves that directory's mtime, and `filesystem_changed`
    would then answer every plan before the ledger check this module is
    about ever ran.
    """
    app_dir = tmp_path / "data"
    app_dir.mkdir(parents=True, exist_ok=True)
    roots = (tmp_path / "sessions",)
    roots[0].mkdir(parents=True, exist_ok=True)
    (roots[0] / "rollout.jsonl").write_text('{"a": 1}\n', encoding="utf-8")
    conn = sqlite3.connect(_store(tmp_path))
    state = frontier.DashboardIngestFrontier(app_dir)
    assert state.seed_provider("codex", conn, roots=roots), (
        state.last_seed_failure)
    yield state, conn, app_dir, roots
    conn.close()


def _rollout(roots) -> str:
    """The already-created rollout, appended to rather than replaced."""
    path = pathlib.Path(roots[0]) / "rollout.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"a": 1}\n')
    return str(path)


def test_a_plan_over_an_unchanged_ledger_is_caught_up(seeded):
    state, conn, _app_dir, roots = seeded
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("caught_up", "unchanged")


def test_a_plan_over_one_new_ticket_is_targeted(seeded):
    state, conn, app_dir, roots = seeded
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("targeted", "activity")
    assert plan.ledger_sequence == 1


def test_a_rotation_the_inode_check_cannot_see_still_forces_recovery(seeded):
    """The epoch is what closes the inode-number-reuse hole.

    A filesystem may hand a replacement file the same inode number the old one
    held, and then ``marker_replaced`` never fires. Rotating the epoch under
    the writer's lock is evidence that does not depend on the inode at all, so
    the test simulates exactly that: the marker keeps its recorded identity
    while the ledger generation moves underneath it.
    """
    state, conn, app_dir, roots = seeded
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    marker = frontier.activity_marker_path(app_dir)
    st = marker.stat()
    provider_state = state._states["codex"]
    provider_state.marker_identity = (st.st_dev, st.st_ino)
    written = json.loads(frontier.ledger_state_path(app_dir).read_text())
    frontier.ledger_state_path(app_dir).write_text(
        json.dumps({**written, "epoch": "a-different-generation"}))
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("full", "ledger_epoch_changed")


def test_a_missing_sequence_forces_recovery(seeded):
    state, conn, app_dir, roots = seeded
    target = _rollout(roots)
    frontier.record_activity(app_dir, "codex", target)
    plan = state.plan_provider("codex", conn, roots=roots)
    state.commit_provider(plan, conn, roots=roots)
    # A ticket the consumer never saw: the ledger counter advances while the
    # record itself never reaches the file.
    written = json.loads(frontier.ledger_state_path(app_dir).read_text())
    frontier.ledger_state_path(app_dir).write_text(
        json.dumps({**written, "sequence": written["sequence"] + 5}))
    frontier.record_activity(app_dir, "codex", target)
    plan = state.plan_provider("codex", conn, roots=roots)
    # A format-2 writer meets the journal ending below the sidecar as damage
    # and repairs it by a rotation without a link (#789 spec 5.2), so the
    # fallback reader sees a replaced journal on a new epoch: still full.
    assert plan.mode == "full"
    assert plan.reason in {"marker_replaced", "ledger_epoch_changed"}, (
        plan.reason)


def test_an_acknowledgement_beyond_the_tail_forces_recovery(seeded):
    state, conn, app_dir, roots = seeded
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    plan = state.plan_provider("codex", conn, roots=roots)
    state.commit_provider(plan, conn, roots=roots)
    written = json.loads(frontier.ledger_state_path(app_dir).read_text())
    frontier.ledger_state_path(app_dir).write_text(
        json.dumps({**written, "sequence": 0}))
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("full", "ledger_cursor_beyond_tail")


def test_a_truncated_ledger_forces_recovery(seeded):
    state, conn, app_dir, roots = seeded
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    plan = state.plan_provider("codex", conn, roots=roots)
    state.commit_provider(plan, conn, roots=roots)
    marker = frontier.activity_marker_path(app_dir)
    with marker.open("r+b") as fh:
        fh.truncate(0)
    plan = state.plan_provider("codex", conn, roots=roots)
    assert plan.mode == "full"
    assert plan.reason == "ledger_cursor_beyond_tail", plan.reason


def test_a_malformed_ledger_record_forces_recovery(seeded):
    state, conn, app_dir, roots = seeded
    marker = frontier.activity_marker_path(app_dir)
    with marker.open("ab") as fh:
        fh.write(b"not json\n")
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("full", "malformed")


def test_a_legacy_ticket_forces_one_recovery(seeded):
    """An upgraded install still holds pre-protocol tickets ahead of its cursor."""
    state, conn, app_dir, roots = seeded
    marker = frontier.activity_marker_path(app_dir)
    with marker.open("ab") as fh:
        fh.write(json.dumps(
            {"provider": "codex", "path": _rollout(roots)},
            separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n")
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("full", "ledger_legacy_record")


def test_committing_a_plan_advances_the_acknowledged_sequence(seeded):
    state, conn, app_dir, roots = seeded
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    plan = state.plan_provider("codex", conn, roots=roots)
    state.commit_provider(plan, conn, roots=roots)
    assert state._states["codex"].ack_sequence == 1
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    second = state.plan_provider("codex", conn, roots=roots)
    assert (second.mode, second.reason) == ("targeted", "activity")


def test_another_providers_ticket_still_advances_the_acknowledgement(seeded):
    """One shared byte cursor means one shared counter.

    A Claude ticket consumes a sequence the Codex consumer must acknowledge,
    or the Codex consumer's next plan sees a hole that is not a hole.
    """
    state, conn, app_dir, roots = seeded
    frontier.record_activity(app_dir, "claude", "/elsewhere/a.jsonl")
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("caught_up", "unchanged")
    state.commit_provider(plan, conn, roots=roots)
    assert state._states["codex"].ack_sequence == 1
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    second = state.plan_provider("codex", conn, roots=roots)
    assert (second.mode, second.reason) == ("targeted", "activity")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))


# ── the seventh discontinuity: the two consumers cannot be reconciled ───────

def _conversation_store(path: pathlib.Path) -> pathlib.Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            "CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE conversation_source_files(path TEXT);"
            "CREATE TABLE codex_conversation_source_files("
            "  path TEXT PRIMARY KEY, size_bytes INTEGER, mtime_ns INTEGER,"
            "  last_byte_offset INTEGER, last_ingested_at TEXT,"
            "  device_id INTEGER, inode INTEGER);"
        )
        conn.commit()
    finally:
        conn.close()
    return path


@pytest.fixture
def both_consumers(tmp_path):
    """Both frontiers seeded over one app dir, one ledger and one root."""
    app_dir = tmp_path / "data"
    app_dir.mkdir(parents=True, exist_ok=True)
    roots = (tmp_path / "sessions",)
    roots[0].mkdir(parents=True, exist_ok=True)
    (roots[0] / "rollout.jsonl").write_text('{"a": 1}\n', encoding="utf-8")
    cache = sqlite3.connect(_store(tmp_path))
    conversations = sqlite3.connect(
        _conversation_store(tmp_path / "conversations.db"))
    accounting = frontier.DashboardIngestFrontier(app_dir)
    transcripts = frontier.ConversationSyncFrontier(app_dir)
    assert accounting.seed_provider("codex", cache, roots=roots), (
        accounting.last_seed_failure)
    assert transcripts.seed_provider("codex", conversations, roots=roots), (
        transcripts.last_seed_failure)
    yield accounting, transcripts, cache, conversations, app_dir, roots
    cache.close()
    conversations.close()


def _rotate_ledger_generation(app_dir: pathlib.Path) -> None:
    """Move the ledger onto a new generation without touching the marker."""
    written = json.loads(frontier.ledger_state_path(app_dir).read_text())
    frontier.ledger_state_path(app_dir).write_text(json.dumps(
        {**written, "epoch": "a-generation-nobody-acknowledged"}))


def test_two_consumers_on_different_generations_force_recovery(both_consumers):
    """One consumer recovering alone is not a shared frontier.

    After a rotation the accounting consumer's own continuity check answers
    ``ledger_epoch_changed`` and its recovery walk reseeds it onto the new
    generation. The transcript consumer has not planned since, so it is still
    acknowledging the generation before the rotation. At that point the
    accounting consumer's OWN evidence is self-consistent and every other
    guard is satisfied, so nothing but the cross-consumer comparison can see
    that the two of them no longer describe one ledger.
    """
    accounting, _transcripts, cache, _conv, app_dir, roots = both_consumers
    _rotate_ledger_generation(app_dir)

    recovery = accounting.plan_provider("codex", cache, roots=roots)
    assert (recovery.mode, recovery.reason) == ("full", "ledger_epoch_changed")
    accounting.commit_provider(recovery, cache, roots=roots)

    plan = accounting.plan_provider("codex", cache, roots=roots)
    assert (plan.mode, plan.reason) == (
        "full", "ledger_acknowledgements_irreconcilable")


def test_the_transcript_consumer_sees_it_from_its_own_side(both_consumers):
    _accounting, transcripts, _cache, conversations, app_dir, roots = (
        both_consumers)
    _rotate_ledger_generation(app_dir)

    recovery = transcripts.plan_provider("codex", conversations, roots=roots)
    assert (recovery.mode, recovery.reason) == ("full", "ledger_epoch_changed")
    transcripts.commit_provider(recovery, conversations, roots=roots)

    plan = transcripts.plan_provider("codex", conversations, roots=roots)
    assert (plan.mode, plan.reason) == (
        "full", "ledger_acknowledgements_irreconcilable")


def test_the_escalation_clears_once_both_consumers_recover(both_consumers):
    """Fail-closed, and self-correcting — not a permanent full-walk loop."""
    accounting, transcripts, cache, conversations, app_dir, roots = (
        both_consumers)
    _rotate_ledger_generation(app_dir)
    for owner, conn in ((accounting, cache), (transcripts, conversations)):
        recovery = owner.plan_provider("codex", conn, roots=roots)
        assert recovery.mode == "full"
        owner.commit_provider(recovery, conn, roots=roots)

    plan = accounting.plan_provider("codex", cache, roots=roots)
    assert (plan.mode, plan.reason) == ("caught_up", "unchanged")


def test_two_consumers_at_different_sequences_still_reconcile(both_consumers):
    """They plan and commit independently, so they MUST be allowed to differ."""
    accounting, _transcripts, cache, _conv, app_dir, roots = both_consumers
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    plan = accounting.plan_provider("codex", cache, roots=roots)
    accounting.commit_provider(plan, cache, roots=roots)
    assert accounting._states["codex"].ack_sequence == 1

    caught_up = accounting.plan_provider("codex", cache, roots=roots)
    assert caught_up.mode in {"caught_up", "targeted"}
    assert caught_up.reason != "ledger_acknowledgements_irreconcilable"


def test_a_dropped_consumer_stops_being_reconciled_against(both_consumers):
    """`drop_provider` abandons the certificate, so its cursor is not evidence."""
    accounting, transcripts, cache, _conv, app_dir, roots = both_consumers
    _rotate_ledger_generation(app_dir)
    assert transcripts.drop_provider("codex") is True

    recovery = accounting.plan_provider("codex", cache, roots=roots)
    assert recovery.mode == "full"
    accounting.commit_provider(recovery, cache, roots=roots)

    plan = accounting.plan_provider("codex", cache, roots=roots)
    assert (plan.mode, plan.reason) == ("caught_up", "unchanged")


# ── #1052: one consumer stuck after a rotation, in both directions ─────────

def _refused_walk(stuck: str) -> None:
    """A walk that may not certify, through the predicate its owner uses."""
    import types
    if stuck == "conversation":
        stats = types.SimpleNamespace(barrier_retry=True, files_total=1,
                                      files_processed=1)
        assert not frontier.conversation_sync_certifiable("full", stats)
    else:
        stats = types.SimpleNamespace(full_walk_complete=False)
        assert not frontier.provider_sync_certifiable("full", stats)


@pytest.mark.parametrize("exit_", ["recovery", "drop"])
@pytest.mark.parametrize("stuck", ["accounting", "conversation"])
def test_a_stuck_peer_after_rotation_recovers_or_is_dropped(
        both_consumers, monkeypatch, stuck, exit_):
    """Detects (#1052, from #916): the two-consumer ledger coupling wedging
    either consumer after a rotation. While one consumer's walk keeps being
    refused, the other recovers and still plans irreconcilable full walks;
    the stuck consumer's own recovery, or dropping it (an abandoned
    accounting frontier is replaced, never reused), ends that."""
    accounting, transcripts, cache, conversations, app_dir, roots = (
        both_consumers)
    clock = frontier._now()
    monkeypatch.setattr(frontier, "_now", lambda: clock)   # below expiry
    owners = {"accounting": (accounting, cache),
              "conversation": (transcripts, conversations)}
    healthy = "conversation" if stuck == "accounting" else "accounting"
    stuck_owner, stuck_conn = owners[stuck]
    healthy_owner, healthy_conn = owners[healthy]
    _rotate_ledger_generation(app_dir)
    for round_ in range(2):
        plan = stuck_owner.plan_provider("codex", stuck_conn, roots=roots)
        assert (plan.mode, plan.reason) == ("full", "ledger_epoch_changed")
        _refused_walk(stuck)           # seed and commit withheld
        recovery = healthy_owner.plan_provider("codex", healthy_conn,
                                               roots=roots)
        assert (recovery.mode, recovery.reason) == ("full", (
            "ledger_epoch_changed" if round_ == 0
            else "ledger_acknowledgements_irreconcilable"))
        healthy_owner.commit_provider(recovery, healthy_conn, roots=roots)
        assert "codex" in healthy_owner._states, healthy_owner.last_seed_failure
        after = healthy_owner.plan_provider("codex", healthy_conn, roots=roots)
        assert (after.mode, after.reason) == (
            "full", "ledger_acknowledgements_irreconcilable")
    if exit_ == "recovery":
        plan = stuck_owner.plan_provider("codex", stuck_conn, roots=roots)
        assert plan.mode == "full"
        stuck_owner.commit_provider(plan, stuck_conn, roots=roots)
        assert "codex" in stuck_owner._states, stuck_owner.last_seed_failure
        for owner, conn in owners.values():
            plan = owner.plan_provider("codex", conn, roots=roots)
            assert (plan.mode, plan.reason) == ("caught_up", "unchanged")
        return
    if stuck == "conversation":
        assert transcripts.drop_provider("codex") is True
    else:
        frontier.frontier_generations(app_dir).drop(
            "codex", frontier.DashboardIngestFrontier.CONSUMER)
        replacement = frontier.DashboardIngestFrontier(app_dir)
        assert replacement is not accounting
        fresh = replacement.plan_provider("codex", cache, roots=roots)
        assert (fresh.mode, fresh.reason) == ("full", "unseeded")
    for _ in range(2):
        plan = healthy_owner.plan_provider("codex", healthy_conn, roots=roots)
        assert (plan.mode, plan.reason) == ("caught_up", "unchanged")
        healthy_owner.commit_provider(plan, healthy_conn, roots=roots)


# ── #789/#863 registry format 2 (spec §5.2): F12, F13, F16, F27 ─────────────

import datetime as _dt  # noqa: E402
import importlib.util as _ilu  # noqa: E402


def _now_iso(days_ago: float = 0.0) -> str:
    moment = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry(epoch, sequence, pub=1, days_ago=0.0):
    return {"store": "cache", "epoch": epoch, "sequence": sequence,
            "population": "p", "pub": pub, "at": _now_iso(days_ago)}


def _change(path="/r/a.jsonl", provider="claude"):
    return frontier.change_record(provider, path, 7, ["modified"])


def _ledger(app_dir):
    return frontier.read_ledger_state(app_dir)


def _discovery(app_dir):
    return frontier.read_discovery_state(app_dir, _ledger(app_dir))


def test_an_empty_journal_is_valid_only_at_sequence_zero(tmp_path):
    """Detects (#789 spec 5.2 step 1): an empty journal accepted under a
    nonzero sequence, which hides the records an older writer's crash lost."""
    app_dir = tmp_path / "data"
    ledger = frontier.write_registry(app_dir)
    assert ledger.sequence == 0
    assert frontier.check_journal(app_dir, ledger).status == "ok"
    frontier.write_registry(app_dir, records=[_change()])
    frontier.activity_marker_path(app_dir).write_bytes(b"")
    assert frontier.check_journal(app_dir, _ledger(app_dir)).status == (
        "tail_missing")


@pytest.mark.parametrize("damage,status,reason", [
    ("older_writer_crash", "tail_missing", "ledger_tail_missing"),
    ("empty_under_nonzero", "tail_missing", "ledger_tail_missing"),
    ("unterminated", "damaged", "ledger_damaged"),
    ("malformed", "damaged", "ledger_damaged"),
    ("foreign_epoch", "damaged", "ledger_damaged"),
    ("gap", "damaged", "ledger_damaged"),
])
def test_journal_damage_plans_full_and_the_next_writer_repairs_it(
        tmp_path, damage, status, reason):
    """Detects (#789 F16): a torn, malformed, gapped or short journal that a
    reader accepts as an empty or partial slice (a silent miss), or a writer
    that appends past the damage instead of repairing it by a rotation
    without a link. Each case has no later event of its own."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change("/r/a.jsonl"),
                                              _change("/r/b.jsonl")])
    before = _ledger(app_dir)
    marker = frontier.activity_marker_path(app_dir)
    state_path = frontier.ledger_state_path(app_dir)
    if damage == "older_writer_crash":
        # v1 published the sidecar first and died before its append.
        state_path.write_text(json.dumps(
            {"epoch": before.epoch, "sequence": before.sequence + 1}))
    elif damage == "empty_under_nonzero":
        marker.write_bytes(b"")
    elif damage == "unterminated":
        with marker.open("ab") as fh:
            fh.write(b'{"provider":"claude","path":"/r/c.jsonl"')
    elif damage == "malformed":
        with marker.open("ab") as fh:
            fh.write(b"not json\n")
    elif damage == "foreign_epoch":
        lines = marker.read_bytes().splitlines(keepends=True)
        record = json.loads(lines[1])
        record["epoch"] = "another-epoch"
        marker.write_bytes(lines[0] + json.dumps(record).encode() + b"\n")
    elif damage == "gap":
        lines = marker.read_bytes().splitlines(keepends=True)
        record = json.loads(lines[1])
        record["seq"] = 3
        marker.write_bytes(lines[0] + json.dumps(record).encode() + b"\n")
        state_path.write_text(json.dumps(
            {"epoch": before.epoch, "sequence": 3}))
    ledger = _ledger(app_dir)
    assert frontier.check_journal(app_dir, ledger).status == status
    for ack in ((before.epoch, 0), (before.epoch, 1)):
        result = frontier.read_slice(app_dir, ack)
        assert (result.records, result.reason) == ([], reason)

    repairs = frontier.registry_counters()["repairs"]
    after = frontier.write_registry(app_dir)
    assert after.epoch != before.epoch and after.sequence == 0
    assert frontier.registry_counters()["repairs"] == repairs + 1
    assert marker.read_bytes() == b""
    discovery = _discovery(app_dir)
    assert discovery.valid and discovery.previous is None, (
        "a repair rotation writes no link")
    # The empty journal a repair leaves is consistent: no repeated repair.
    again = frontier.write_registry(app_dir)
    assert again.epoch == after.epoch
    assert frontier.registry_counters()["repairs"] == repairs + 1


def test_concurrent_journal_readers_never_report_damage(tmp_path,
                                                       monkeypatch):
    """Detects (#789 CR1): two threads of one process validating the same
    new journal tail through the shared per-process index, so one of them
    sees the other's offsets, reads a sequence gap that is not in the file
    and marks the journal damaged. The next writer then "repairs" it with a
    linkless rotation: a new epoch, and a full walk for every consumer in
    every process. Damage may come only from the file's own bytes."""
    import threading
    import time

    app_dir = tmp_path / "data"
    first = frontier.write_registry(app_dir)
    ack = (first.epoch, 0)
    real = frontier._valid_record_fields

    def interleaving(value):
        time.sleep(0.0003)       # widen the window the readers share
        return real(value)

    monkeypatch.setattr(frontier, "_valid_record_fields", interleaving)
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    repairs = frontier.registry_counters()["repairs"]
    seen = []
    try:
        for batch in range(12):
            frontier.write_registry(app_dir, records=[
                _change(f"/r/{batch}-{k}.jsonl") for k in range(15)])
            gate = threading.Barrier(4)

            def read(k):
                gate.wait()
                if k % 2:
                    seen.append(frontier.read_slice(app_dir, ack).reason)
                else:
                    seen.append(frontier.check_journal(
                        app_dir, _ledger(app_dir)).status)

            threads = [threading.Thread(target=read, args=(k,))
                       for k in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
    finally:
        sys.setswitchinterval(interval)
    assert "ledger_damaged" not in seen and "damaged" not in seen
    assert "ledger_sequence_gap" not in seen
    after = frontier.write_registry(app_dir, records=[_change("/r/z.jsonl")])
    assert after.epoch == first.epoch
    assert frontier.registry_counters()["repairs"] == repairs


def test_a_crash_between_append_and_publish_replays_as_duplicates(
        tmp_path, monkeypatch):
    """Detects (#789 F16, M31): complete records past the sidecar treated as
    damage (a needless full walk for everyone), returned to a reader before
    the sidecar names them, or overwritten by the next writer's sequences."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change("/r/a.jsonl")])
    real = frontier._write_ledger_state

    def crash(*_args, **_kwargs):
        raise OSError("killed before the publish")

    monkeypatch.setattr(frontier, "_write_ledger_state", crash)
    with pytest.raises(OSError):
        frontier.write_registry(app_dir, records=[_change("/r/b.jsonl")])
    monkeypatch.setattr(frontier, "_write_ledger_state", real)
    ledger = _ledger(app_dir)
    assert ledger.sequence == 1
    assert frontier.check_journal(app_dir, ledger).status == "tail_ahead"
    result = frontier.read_slice(app_dir, (ledger.epoch, 0))
    assert result.reason is None
    assert [r["path"] for r in result.records] == ["/r/a.jsonl"]

    after = frontier.write_registry(app_dir, records=[_change("/r/c.jsonl")])
    assert (after.epoch, after.sequence) == (ledger.epoch, 3)
    result = frontier.read_slice(app_dir, (ledger.epoch, 1))
    assert [(r["seq"], r["path"]) for r in result.records] == [
        (2, "/r/b.jsonl"), (3, "/r/c.jsonl")]


def test_read_slice_returns_exactly_the_records_after_the_ack(tmp_path):
    """Detects: a slice that re-reads acknowledged records or drops one."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[
        _change("/r/a.jsonl"), frontier.rescan_record("codex", "dropped"),
        _change("/r/b.jsonl", "codex")])
    epoch = _ledger(app_dir).epoch
    result = frontier.read_slice(app_dir, (epoch, 1))
    assert result.reason is None and result.ack == (epoch, 1)
    assert [(r["seq"], r["kind"]) for r in result.records] == [
        (2, "rescan"), (3, "change")]
    assert result.records[0]["reason"] == "dropped"
    assert frontier.read_slice(app_dir, (epoch, 3)).records == []
    assert frontier.read_slice(app_dir, (epoch, 4)).reason == (
        "ledger_cursor_beyond_tail")
    assert frontier.read_slice(app_dir, ("other", 3)).reason == (
        "ledger_epoch_changed")


@pytest.mark.parametrize("consumer,size_over,rotates", [
    ("lagging_recent", "soft", False),
    ("lagging_recent", "hard", True),
    ("lagging_stale", "soft", True),
    ("caught_up", "soft", True),
    ("other_epoch", "soft", True),
])
def test_rotation_defers_for_a_recent_lagging_consumer_until_the_hard_cap(
        tmp_path, monkeypatch, consumer, size_over, rotates):
    """Detects (#789 F12): a caught-up consumer's rotation discarding records
    a lagging consumer published within 30 days still needs, or a deferral
    that ignores the 16 MiB hard cap (unbounded growth) or a stale entry."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change(), _change()])
    ledger = _ledger(app_dir)
    entries = {
        "lagging_recent": _entry(ledger.epoch, 1),
        "lagging_stale": _entry(ledger.epoch, 1, days_ago=31),
        "caught_up": _entry(ledger.epoch, 2),
        "other_epoch": _entry("older-epoch", 0),
    }
    frontier.write_registry(app_dir, consumer=("c1:claude", entries[consumer]))
    size = frontier.activity_marker_path(app_dir).stat().st_size
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 1)
    if size_over == "hard":
        monkeypatch.setattr(frontier, "_MARKER_HARD_CAP_BYTES", size)
    after = frontier.write_registry(app_dir, records=[_change()])
    assert (after.epoch != ledger.epoch) is rotates
    if not rotates:
        assert after.sequence == 3
        return
    assert after.sequence == 1
    if consumer == "lagging_recent":
        # Retired by the hard cap: its own ack no longer crosses.
        result = frontier.read_slice(app_dir, (ledger.epoch, 1))
        assert result.reason == "ledger_epoch_changed"


def test_an_old_codex_discovery_ack_never_defers_rotation(
        tmp_path, monkeypatch):
    """Detects (#789 fix12 Q3'): a lagging Codex discovery-ack entry, left
    by a binary that still covered Codex, deferring the journal's rotation
    for up to 30 days (to the 16 MiB hard cap), although no Codex plan reads
    a discovery ack any more. A Claude entry still defers."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change(), _change()])
    ledger = _ledger(app_dir)
    frontier.write_registry(app_dir, consumer=(
        "c1:codex", _entry(ledger.epoch, 1)))
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 1)
    after = frontier.write_registry(app_dir, records=[_change()])
    assert after.epoch != ledger.epoch
    frontier.write_registry(app_dir, consumer=(
        "c2:claude", _entry(after.epoch, 0)))
    again = frontier.write_registry(app_dir, records=[_change()])
    assert again.epoch == after.epoch


def test_a_caught_up_consumer_crosses_the_link_without_a_walk(
        tmp_path, monkeypatch):
    """Detects (#789 F12, M26): a caught-up consumer forced to full-walk at
    every rotation, its ack translated after the sequence check (so it reads
    as beyond the tail), or an entry at the closed tail left untranslated so
    it stops deferring the next rotation while its store stays offline."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change(), _change()])
    old = _ledger(app_dir)
    frontier.write_registry(app_dir, consumer=(
        "c1:claude", _entry(old.epoch, old.sequence)))
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 1)
    new = frontier.write_registry(app_dir, records=[_change("/r/new.jsonl")])
    assert new.epoch != old.epoch
    discovery = _discovery(app_dir)
    assert discovery.previous == (old.epoch, old.sequence)
    translated = discovery.consumers["c1:claude"]
    assert (translated["epoch"], translated["sequence"]) == (new.epoch, 0)

    result = frontier.read_slice(app_dir, (old.epoch, old.sequence))
    assert result.reason is None
    assert result.ack == (new.epoch, 0)
    assert [r["path"] for r in result.records] == ["/r/new.jsonl"]
    behind = frontier.read_slice(app_dir, (old.epoch, old.sequence - 1))
    assert behind.reason == "ledger_epoch_changed"

    # The translated entry now lags the new tail and keeps deferring.
    deferred = frontier.registry_counters()["rotations_deferred"]
    again = frontier.write_registry(app_dir, records=[_change()])
    assert again.epoch == new.epoch
    assert frontier.registry_counters()["rotations_deferred"] == deferred + 1

    # A consumer that slept through two rotations meets no link it can cross.
    monkeypatch.setattr(frontier, "_MARKER_HARD_CAP_BYTES", 1)
    third = frontier.write_registry(app_dir, records=[_change()])
    assert third.epoch not in (old.epoch, new.epoch)
    assert frontier.read_slice(app_dir, (old.epoch, old.sequence)).reason == (
        "ledger_epoch_changed")


def test_consumer_publications_replace_only_a_lower_pub(tmp_path):
    """Detects (#789 F12/F13): a delayed publication, including one from
    before a store reset, overwriting a newer entry."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change(), _change()])
    epoch = _ledger(app_dir).epoch
    frontier.write_registry(app_dir, consumer=("c1:claude", _entry(epoch, 2, pub=5)))
    frontier.write_registry(app_dir, consumer=("c1:claude", _entry(epoch, 1, pub=4)))
    assert _discovery(app_dir).consumers["c1:claude"]["pub"] == 5
    frontier.write_registry(app_dir, consumer=("c1:claude", _entry(epoch, 0, pub=6)))
    assert _discovery(app_dir).consumers["c1:claude"]["sequence"] == 0


def _older_writer_ticket(app_dir, path, *, rotate=False):
    """What a v1 binary's `record_activity` does: sidecar first, then the
    append, or on rotation a new epoch continuing the old numbering whose
    journal holds only this ticket."""
    state = json.loads(frontier.ledger_state_path(app_dir).read_text())
    epoch = frontier._mint_ledger_epoch() if rotate else state["epoch"]
    sequence = state["sequence"] + 1
    frontier.ledger_state_path(app_dir).write_text(
        json.dumps({"epoch": epoch, "sequence": sequence}))
    line = json.dumps({"provider": "claude", "path": path, "epoch": epoch,
                       "seq": sequence}, sort_keys=True).encode() + b"\n"
    marker = frontier.activity_marker_path(app_dir)
    if rotate:
        marker.write_bytes(line)
    else:
        with marker.open("ab") as fh:
            fh.write(line)
    return epoch, sequence


def test_an_older_writers_rotation_is_valid_and_costs_one_walk(tmp_path):
    """Detects (#789 F12/F13, X5): an older writer's healthy rotation (whose
    epoch continues the old numbering) repaired as damage, or a format-2
    consumer crossing it without a link."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change(), _change()])
    old = _ledger(app_dir)
    frontier.write_registry(app_dir, consumer=(
        "c1:claude", _entry(old.epoch, old.sequence)))
    epoch, sequence = _older_writer_ticket(app_dir, "/r/v1.jsonl", rotate=True)
    ledger = _ledger(app_dir)
    check = frontier.check_journal(app_dir, ledger)
    assert (check.status, check.base) == ("ok", old.sequence + 1)
    assert not _discovery(app_dir).valid, "left at the old epoch"
    assert frontier.read_slice(app_dir, (old.epoch, old.sequence)).reason == (
        "ledger_epoch_changed")

    repairs = frontier.registry_counters()["repairs"]
    after = frontier.write_registry(app_dir, records=[_change("/r/v2.jsonl")])
    assert (after.epoch, after.sequence) == (epoch, sequence + 1)
    assert frontier.registry_counters()["repairs"] == repairs
    assert _discovery(app_dir).valid, "the format-2 writer republishes"
    result = frontier.read_slice(app_dir, (epoch, sequence))
    assert [r["path"] for r in result.records] == ["/r/v2.jsonl"]


def test_older_writer_tickets_leave_the_discovery_file_intact(tmp_path):
    """Detects (#789 F13): an older writer's ordinary ticket append making
    the discovery file invalid (coverage lost) or being read as damage."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change()],
                            coverage={"state": "live", "generation": 3})
    before = frontier.discovery_state_path(app_dir).read_bytes()
    _older_writer_ticket(app_dir, "/r/v1.jsonl")
    assert frontier.discovery_state_path(app_dir).read_bytes() == before
    discovery = _discovery(app_dir)
    assert discovery.valid and discovery.coverage["generation"] == 3
    assert frontier.check_journal(app_dir, _ledger(app_dir)).status == "ok"


def test_a_crash_before_the_discovery_file_is_repaired_by_the_next_writer(
        tmp_path, monkeypatch):
    """Detects (#789 F13): a rotation that died between its sidecar and its
    discovery file leaving consumers on a stale link forever."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change()])
    old = _ledger(app_dir)
    real = frontier._publish_json

    def crash(*_args, **_kwargs):
        raise OSError("killed before the discovery file")

    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 1)
    monkeypatch.setattr(frontier, "_publish_json", crash)
    with pytest.raises(OSError):
        frontier.write_registry(app_dir, records=[_change()])
    monkeypatch.setattr(frontier, "_publish_json", real)
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 4 * 1024 * 1024)
    assert _ledger(app_dir).epoch != old.epoch
    assert not _discovery(app_dir).valid
    assert frontier.read_slice(app_dir, (old.epoch, old.sequence)).reason == (
        "ledger_epoch_changed")
    assert frontier.record_activity(app_dir, "claude", "/r/hook.jsonl")
    assert _discovery(app_dir).valid


def test_hook_tickets_go_through_the_one_writer(tmp_path, monkeypatch):
    """Detects (#789 F13): a second writer of the journal or sidecar that
    bypasses validation, rotation and the discovery file."""
    app_dir = tmp_path / "data"
    calls = []
    real = frontier._write_registry_locked

    def spy(*args, **kwargs):
        calls.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(frontier, "_write_registry_locked", spy)
    assert frontier.record_activity(app_dir, "codex", "/a/0.jsonl",
                                    configuration_generation="g1")
    assert frontier.record_activity(app_dir, "claude", "/b/0.jsonl")
    assert [records[0]["path"] for records in calls] == [
        "/a/0.jsonl", "/b/0.jsonl"]
    assert _ledger(app_dir).configuration_generation == "g1"
    assert [t["seq"] for t in _tickets(app_dir)] == [1, 2]
    assert set(_tickets(app_dir)[0]) == {"provider", "path", "epoch", "seq",
                                         "cfg"}


def test_a_repair_then_a_fallback_reseed_rotates_nothing_more(tmp_path):
    """Detects (#789 F12): a repair that leaves a state the next writer or
    the fallback's cutoff capture repairs again (a walk on every tick)."""
    app_dir = tmp_path / "data"
    frontier.write_registry(app_dir, records=[_change()])
    frontier.activity_marker_path(app_dir).write_bytes(b"torn")
    repaired = frontier.write_registry(app_dir)
    repairs = frontier.registry_counters()["repairs"]
    cutoff = frontier.DashboardIngestFrontier(app_dir).capture_cutoff()
    assert isinstance(cutoff, frontier.MarkerCutoff)
    assert (cutoff.ledger_epoch, cutoff.ledger_sequence) == (repaired.epoch, 0)
    frontier.write_registry(app_dir, consumer=(
        "c1:claude", _entry(repaired.epoch, 0)))
    assert _ledger(app_dir).epoch == repaired.epoch
    assert frontier.registry_counters()["repairs"] == repairs


def _v1_reader():
    path = REPO_ROOT / "tests" / "fixtures" / "discovery" / "v1_ledger_reader.py"
    spec = _ilu.spec_from_file_location("_v1_ledger_reader_789", path)
    module = _ilu.module_from_spec(spec)
    sys.modules[spec.name] = module      # @dataclass resolves its module
    spec.loader.exec_module(module)
    return module


def test_an_older_reader_decodes_format_two_records(tmp_path):
    """Detects (#789 F27, control): a format-2 record today's decoder rejects
    (every older reader would stay unseeded and walk on every tick), a change
    record that is not a ticket for its path, or a rescan that does not plan
    a full walk."""
    v1 = _v1_reader()
    app_dir = tmp_path / "data"
    root = tmp_path / "projects"
    root.mkdir()
    sources = [root / "a.jsonl", root / "b.jsonl"]
    for source in sources:
        source.write_text("{}\n", encoding="utf-8")
    frontier.write_registry(app_dir, records=[
        frontier.change_record("claude", str(sources[0]), 1, ["modified"]),
        frontier.change_record("claude", str(sources[1]), 2, ["created"])])
    marker = frontier.activity_marker_path(app_dir)
    identity, end, records = v1._read_marker(marker, 0)
    epoch = v1.read_ledger_state(app_dir).epoch
    v1._validate_marker_prefix(marker, v1.MarkerCutoff(identity, end, epoch, 2))
    assert v1.classify_ledger_continuity(
        ack_epoch=epoch, ack_sequence=0, epoch=epoch, tail_sequence=2,
        sequences=[r[3] for r in records]) is None
    paths, reason = v1._ticket_target_paths("claude", records, (root,))
    assert reason is None
    assert paths == frozenset(str(s) for s in sources)

    frontier.write_registry(app_dir, records=[
        frontier.rescan_record("claude", "dropped")])
    identity, end, records = v1._read_marker(marker, 0)
    v1._validate_marker_prefix(marker, v1.MarkerCutoff(identity, end, epoch, 3))
    assert v1._ticket_target_paths("claude", records, (root,)) == (
        None, "ambiguous_activity")
    assert v1._ticket_target_paths("codex", records, ()) == (frozenset(), None)


def test_the_fallback_reseeds_after_a_format_two_rotation(seeded, monkeypatch):
    """Detects (#789 F27): a fallback reader that cannot seed over the empty
    journal a format-2 rotation leaves, or plans past it incorrectly."""
    state, conn, app_dir, roots = seeded
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 1)
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    monkeypatch.setattr(frontier, "_MARKER_ROTATE_BYTES", 4 * 1024 * 1024)
    plan = state.plan_provider("codex", conn, roots=roots)
    assert plan.mode == "full"
    state.commit_provider(plan, conn, roots=roots)
    assert "codex" in state._states, state.last_seed_failure
    frontier.record_activity(app_dir, "codex", _rollout(roots))
    plan = state.plan_provider("codex", conn, roots=roots)
    assert (plan.mode, plan.reason) == ("targeted", "activity")


@pytest.mark.parametrize("kinds", [("rescan",), ("change",),
                                   ("change", "rescan")])
def test_an_unread_codex_discovery_record_is_not_hook_evidence(
        both_consumers, kinds):
    """Detects (#789 fix13 P1): a journal written by a #789 build before fix
    12 holding a Codex ``change`` or ``rescan`` record past a consumer's cutoff,
    read by the native planner as a hook ticket: a full walk (the rescan's
    empty path is ``ambiguous_activity``) or an extra target (the change
    record's path). Codex is never covered, so its planners plan from hook
    tickets alone; the records still consume their sequences."""
    accounting, transcripts, cache, conversations, app_dir, roots = (
        both_consumers)
    rollout = _rollout(roots)                     # an append, no ticket
    records = {
        "change": frontier.change_record("codex", rollout, 1, ["modified"]),
        "rescan": frontier.rescan_record("codex", "dropped"),
    }
    frontier.write_registry(app_dir, records=[records[k] for k in kinds])
    tail = frontier.read_ledger_state(app_dir).sequence
    for owner, conn in ((accounting, cache), (transcripts, conversations)):
        plan = owner.plan_provider("codex", conn, roots=roots)
        assert (plan.mode, plan.reason, plan.paths) == (
            "caught_up", "unchanged", frozenset()), type(owner).__name__
        assert plan.ledger_sequence == tail
        owner.commit_provider(plan, conn, roots=roots)
        assert owner._states["codex"].ack_sequence == tail
    frontier.record_activity(app_dir, "codex", rollout)
    plan = accounting.plan_provider("codex", cache, roots=roots)
    assert (plan.mode, plan.reason, plan.paths) == (
        "targeted", "activity", frozenset({rollout}))


@pytest.fixture
def claude_consumers(tmp_path):
    """Both native Claude frontiers seeded over one app dir and one root: a
    seeded Claude consumer that has temporarily lost coverage plans through
    exactly these planners (spec §5.5 "Fallback plan")."""
    base = pathlib.Path(os.path.realpath(tmp_path))
    app_dir = base / "data"
    app_dir.mkdir(parents=True, exist_ok=True)
    roots = (base / "projects",)
    (roots[0] / "p1").mkdir(parents=True, exist_ok=True)
    source = roots[0] / "p1" / "s.jsonl"
    source.write_text('{"a": 1}\n', encoding="utf-8")
    cache = sqlite3.connect(base / "cache.db")
    cache.executescript(
        "CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE session_files(path TEXT PRIMARY KEY,"
        " size_bytes INTEGER, mtime_ns INTEGER, last_byte_offset INTEGER);")
    cache.execute("INSERT INTO cache_meta VALUES(?, '1')",
                  (frontier._COMPLETE_KEYS["claude"],))
    cache.commit()
    conversations = sqlite3.connect(base / "conversations.db")
    conversations.executescript(
        "CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE conversation_source_files(path TEXT PRIMARY KEY,"
        " size_bytes INTEGER, mtime_ns INTEGER, last_byte_offset INTEGER,"
        " source_ctime_ns INTEGER);")
    conversations.commit()
    accounting = frontier.DashboardIngestFrontier(app_dir)
    transcripts = frontier.ConversationSyncFrontier(app_dir)
    assert accounting.seed_provider("claude", cache, roots=roots), (
        accounting.last_seed_failure)
    assert transcripts.seed_provider("claude", conversations, roots=roots), (
        transcripts.last_seed_failure)
    yield accounting, transcripts, cache, conversations, app_dir, roots, source
    cache.close()
    conversations.close()


def test_a_claude_change_record_stays_evidence_on_the_fallback(
        claude_consumers):
    """Detects (#789 fix14 R1, a regression of fix13): a seeded Claude
    consumer that temporarily lacks coverage, and so plans through its native
    planner, ignoring a holder's Claude ``change`` record that carries no hook
    ticket. It answered ``caught_up`` until expiry, so the grown transcript's
    cost and messages waited up to the certificate age. Spec §5.5: on the
    fallback "a change record in that slice is just a ticket"; only Codex
    discovery records stop being evidence."""
    (accounting, transcripts, cache, conversations, app_dir, roots,
     source) = claude_consumers
    with source.open("a", encoding="utf-8") as fh:
        fh.write('{"a": 2}\n')                    # an append, no hook ticket
    frontier.write_registry(app_dir, records=[
        frontier.change_record("claude", str(source), 1, ["modified"])])
    for owner, conn in ((accounting, cache), (transcripts, conversations)):
        plan = owner.plan_provider("claude", conn, roots=roots)
        assert (plan.mode, plan.paths) == (
            "targeted", frozenset({str(source)})), (
            type(owner).__name__, plan.mode, plan.reason)
