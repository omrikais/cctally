"""#1157 §3.5: one FIFO admission point for the dashboard's high-memory children.

The whole-tree limit holds only if at most one high-memory child (a bulk
pass, a Codex drain or bootstrap, a quota verify or index rebuild, a stats
worker, artifact retention, or an in-process visit's reclaim planner) is live
at a time. Every test here names the overlap, the starved class or the
blocked caller it would detect.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import _lib_child_admission as ca  # noqa: E402
from conftest import load_script, redirect_paths  # noqa: E402


def _admission(**kwargs):
    kwargs.setdefault("claim_s", 0.2)
    kwargs.setdefault("ticket_ttl_s", 5.0)
    return ca.ChildAdmission(enabled=True, **kwargs)


def _in_thread(fn):
    out = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 — reported to the test
            out["error"] = exc
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def _sleeper(seconds):
    return subprocess.Popen([sys.executable, "-c",
                             f"import time; time.sleep({seconds})"])


def test_a_second_child_waits_until_the_first_is_released():
    """Detects: two high-memory children admitted together (the overlap that
    put the removal arm 86 MB over the tree limit)."""
    adm = _admission()
    first = adm.reserve("bulk-pass")
    assert first is not None
    thread, out = _in_thread(lambda: adm.reserve("bulk-pass"))
    time.sleep(0.2)
    assert "value" not in out, "the second reservation did not wait"
    assert adm.held({"bulk-pass"})
    first.release()
    thread.join(5)
    assert out.get("value") is not None
    out["value"].release()
    assert not adm.held({"bulk-pass"})


def test_the_reservation_is_held_until_the_attached_child_is_reaped():
    """Detects: a slot freed when the launcher returns while its detached
    child still runs (the drain's exec'd verify outliving its attempt
    record), and a ledger entry without the child's exit or peak RSS."""
    adm = _admission()
    res = adm.reserve("prune-drain")
    proc = _sleeper(0.6)
    res.attach(proc)
    res.release()
    assert adm.held({"prune-drain"}), "released while the child still runs"
    assert adm.reserve("quota-verify", blocking=False) is None
    deadline = time.time() + 10
    while adm.held({"prune-drain"}) and time.time() < deadline:
        time.sleep(0.05)
    assert not adm.held({"prune-drain"})
    (entry,) = adm.ledger()
    assert entry["role"] == "prune-drain" and entry["pid"] == proc.pid
    assert entry["status"] == 0
    assert entry["exit"] >= entry["start"]
    assert entry["ru_maxrss"] and entry["ru_maxrss"] > 0
    assert proc.returncode == 0, "the owner's handle keeps the exit status"


def test_a_spawn_that_never_happened_frees_the_slot_at_release():
    """Detects: a failed launch holding the admission point forever."""
    adm = _admission()
    with adm.reserve("quota-index-rebuild"):
        assert adm.held({"quota-index-rebuild"})
    assert not adm.held({"quota-index-rebuild"})
    assert adm.ledger() == []


def test_blocking_waiters_are_admitted_in_fifo_order():
    """Detects: a later bulk pass winning the slot ahead of an earlier one
    (repeated passes starving a waiting class)."""
    adm = _admission()
    held = adm.reserve("bulk-pass")
    order = []

    def waiter(tag):
        res = adm.reserve("bulk-pass")
        order.append(tag)
        res.release()
    first = threading.Thread(target=waiter, args=("first",), daemon=True)
    first.start()
    time.sleep(0.1)
    second = threading.Thread(target=waiter, args=("second",), daemon=True)
    second.start()
    time.sleep(0.1)
    held.release()
    first.join(5)
    second.join(5)
    assert order == ["first", "second"]


def test_queued_maintenance_and_a_waiting_bulk_pass_both_run():
    """Detects: either queued class starved: maintenance that never gets a
    turn behind repeated bulk passes, or a bulk pass blocked forever behind a
    maintenance request nobody re-asks for."""
    adm = _admission()
    active = adm.reserve("bulk-pass")
    # The drain asks while the slot is held: deferred, but queued in order.
    assert adm.reserve("prune-drain", blocking=False,
                       coalesce_key="_codex-prune-drain") is None
    assert adm.held({"prune-drain"})
    thread, out = _in_thread(lambda: adm.reserve("bulk-pass"))
    time.sleep(0.1)
    active.release()
    # The maintenance request reached the head first: the waiting bulk pass
    # does not take the slot while its claim window runs.
    time.sleep(0.05)
    assert "value" not in out
    drain = adm.reserve("prune-drain", blocking=False,
                        coalesce_key="_codex-prune-drain")
    assert drain is not None, "the re-derived request did not get its turn"
    drain.release()
    thread.join(5)
    assert out.get("value") is not None
    out["value"].release()
    # A maintenance request nobody re-asks for loses its turn after the
    # claim window, so the bulk pass is not blocked behind it.
    active = adm.reserve("bulk-pass")
    assert adm.reserve("replay-drain", blocking=False,
                       coalesce_key="_codex-replay-drain") is None
    thread, out = _in_thread(lambda: adm.reserve("bulk-pass"))
    time.sleep(0.05)
    active.release()
    thread.join(5)
    assert out.get("value") is not None
    out["value"].release()


def test_equivalent_pending_maintenance_coalesces():
    """Detects: every tick's re-derived request adding one more queue entry
    (a queue that grows without bound and lets one debt take many turns)."""
    adm = _admission()
    active = adm.reserve("bulk-pass")
    for _ in range(5):
        assert adm.reserve("prune-drain", blocking=False,
                           coalesce_key="_codex-prune-drain") is None
    assert adm.snapshot()["queued"] == 1
    active.release()


def test_a_try_reservation_defers_without_queueing():
    """Detects: an in-process retention visit's try either overlapping a live
    child or leaving a queue entry that nobody claims."""
    adm = _admission()
    active = adm.reserve("bulk-pass")
    assert adm.reserve("reclaim-planner", blocking=False) is None
    assert adm.snapshot()["queued"] == 0
    active.release()
    res = adm.reserve("reclaim-planner", blocking=False)
    assert res is not None
    res.release()


def test_a_disabled_admission_never_blocks_or_refuses():
    """Detects: a hook or CLI process (not a dashboard descendant) whose
    launches wait on, or are refused by, a slot only a dashboard keeps."""
    adm = ca.ChildAdmission(enabled=False)
    first = adm.reserve("bulk-pass")
    second = adm.reserve("bulk-pass")
    assert first is not None and second is not None
    assert adm.reserve("reclaim-planner", blocking=False) is not None
    assert not adm.held({"bulk-pass"})
    first.release()
    second.release()


def test_the_ledger_keeps_at_least_sixty_four_children():
    """Detects: a ring too small for one measured arm's children, so the
    analyzer finds a child with no lifecycle record."""
    adm = _admission()
    for index in range(70):
        res = adm.reserve("artifact-retention")
        res.attach(index + 100000, watch=False)
        res.note_reaped(0, 1024)
    ledger = adm.ledger()
    assert len(ledger) >= 64
    assert ledger[-1]["pid"] == 100069


def test_closing_admission_wakes_a_queued_waiter():
    """Detects: a shutdown that hangs on an owner thread waiting in the
    queue."""
    adm = _admission()
    held = adm.reserve("bulk-pass")
    thread, out = _in_thread(lambda: adm.reserve("bulk-pass"))
    time.sleep(0.1)
    adm.close()
    thread.join(5)
    assert isinstance(out.get("error"), ca.AdmissionClosed)
    held.release()
    assert adm.reserve("prune-drain", blocking=False,
                       coalesce_key="x") is None


def test_a_bound_reservation_receives_the_launched_child():
    """Detects: a launcher's detached spawn that the admission point never
    sees, so its slot frees before the worker exits."""
    adm = _admission()
    res = adm.reserve("replay-drain")
    with res.bound():
        proc = _sleeper(0.3)
        assert ca.attach_current(proc, admission=adm)
    res.release()
    assert adm.held({"replay-drain"})
    proc.wait()
    deadline = time.time() + 5
    while adm.held({"replay-drain"}) and time.time() < deadline:
        time.sleep(0.05)
    assert not adm.held({"replay-drain"})
    assert not ca.attach_current(proc, admission=adm), "nothing is bound now"


# ── the launchers under the dashboard's admission ──────────────────────────

@pytest.fixture
def dash_admission(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    adm = _admission()
    monkeypatch.setattr(ca, "_ADMISSION", adm)
    yield ns, adm
    adm.close()  # ends any watcher still polling a test double


def _spawn_spy(monkeypatch):
    update = sys.modules["_cctally_update"]
    seen = []

    def spawn(command, *, env=None):
        seen.append(command)
        return True
    monkeypatch.setattr(update, "_spawn_detached", spawn)
    return seen


@pytest.mark.parametrize("launch", [
    "quota_index_rebuild", "prune_drain", "replay_drain", "inventory",
    "quota_verify", "artifact_retention"])
def test_a_launcher_meeting_a_held_slot_defers_without_stamping(
        dash_admission, monkeypatch, launch):
    """Detects: a maintenance launcher spawning beside a live high-memory
    child (the quota-index rebuild was a separately throttled detached spawn
    no admission saw), or one that stamps its throttle marker while deferred
    so its debt waits out the throttle after the slot frees."""
    ns, adm = dash_admission
    seen = _spawn_spy(monkeypatch)
    core = sys.modules["_cctally_core"]
    before = set(pathlib.Path(core.APP_DIR).glob("*")) if pathlib.Path(
        core.APP_DIR).exists() else set()
    active = adm.reserve("bulk-pass")
    cache = sys.modules["_cctally_cache"]
    if launch == "quota_index_rebuild":
        sys.modules["_cctally_journal"].request_quota_index_rebuild()
        role = "quota-index-rebuild"
    elif launch == "prune_drain":
        assert cache._request_codex_drain_worker(
            cache.CODEX_PRUNE_DRAIN_COMMAND) == "deferred"
        role = "prune-drain"
    elif launch == "replay_drain":
        assert cache._request_codex_drain_worker(
            cache.CODEX_REPLAY_DRAIN_COMMAND) == "deferred"
        role = "replay-drain"
    elif launch == "inventory":
        assert cache.request_codex_inventory_bootstrap() is False
        role = "inventory-bootstrap"
    elif launch == "quota_verify":
        assert sys.modules["_cctally_quota"]._defer_codex_quota_verification(
        ) == "deferred"
        role = "quota-verify"
    else:
        assert sys.modules["_cctally_retention"].defer_artifact_retention(
        ) == "deferred"
        role = "artifact-retention"
    assert seen == [], "a launcher spawned beside a live child"
    after = set(pathlib.Path(core.APP_DIR).glob("*")) if pathlib.Path(
        core.APP_DIR).exists() else set()
    stamped = {p.name for p in after - before}
    assert stamped == set(), f"a deferred launcher stamped {stamped}"
    assert adm.held({role}), "the deferred request kept no place in line"
    active.release()


def test_the_quota_index_rebuild_spawns_under_its_own_reservation(
        dash_admission, monkeypatch):
    """Detects: the quota-index rebuild launched outside the admission point
    (no ledger record, no exclusion of the next child)."""
    ns, adm = dash_admission
    update = sys.modules["_cctally_update"]
    launched = []

    class Proc:
        def __init__(self, argv, **kwargs):
            self.pid = os.getpid()
            self.returncode = None
            launched.append(argv[-1])

        def poll(self):
            return None

    monkeypatch.setattr(update.subprocess, "Popen", Proc)
    sys.modules["_cctally_journal"].request_quota_index_rebuild()
    assert launched == ["_quota-index-rebuild"]
    assert adm.held({"quota-index-rebuild"})
    assert adm.reserve("bulk-pass", blocking=False) is None


def test_an_in_process_retention_try_defers_without_touching_due_state(
        dash_admission, tmp_path, monkeypatch):
    """Detects: an ordinary retention visit (and its reclaim planner)
    running beside a live high-memory child, or a deferred visit that
    stamps its throttle or spends its funds."""
    ns, adm = dash_admission
    import importlib
    retention = (sys.modules.get("_lib_conversation_retention")
                 or importlib.import_module("_lib_conversation_retention"))
    core = sys.modules["_cctally_core"]
    pathlib.Path(core.APP_DIR).mkdir(parents=True, exist_ok=True)
    import sqlite3
    import datetime as dt
    db = tmp_path / "conv.db"
    conn = sqlite3.connect(db)
    touched = []
    monkeypatch.setattr(retention, "read_reclaim_pending",
                        lambda c: touched.append("read") or None)
    active = adm.reserve("bulk-pass")
    try:
        assert retention._maybe_prune_conversation_retention(
            conn, now_utc=dt.datetime.now(dt.timezone.utc),
            retention_days=30, force=True) is None
        assert touched == [], "the visit read or changed its state while deferred"
    finally:
        active.release()
        conn.close()


def test_a_reclaim_planner_under_cancellation_is_on_the_ledger_and_reaped(
        dash_admission):
    """Detects: a planner killed by its timeout left unreaped or missing
    from the ledger, so a second high-memory child is admitted while it
    lives or the analyzer finds an unrecorded child."""
    ns, adm = dash_admission
    pm = sys.modules.get("_lib_process_memory")
    if pm is None:
        import _lib_process_memory as pm
    res = adm.reserve("reclaim-planner", blocking=False)
    assert res is not None
    with res.bound():
        with pytest.raises(subprocess.TimeoutExpired):
            pm.run_child("reclaimPlanner", [sys.executable, "-c",
                                            "import time; time.sleep(30)"],
                         timeout=0.3)
        assert adm.reserve("prune-drain", blocking=False,
                           coalesce_key="k") is None
    res.release()
    (entry,) = [e for e in adm.ledger() if e["role"] == "reclaim-planner"]
    assert entry["status"] is not None and entry["status"] != 0
    assert entry["exit"] >= entry["start"]
    assert not adm.held({"reclaim-planner"})
