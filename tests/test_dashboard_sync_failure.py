"""Privacy-safe dashboard sync-failure classifications for issue #344."""
from __future__ import annotations

import datetime as dt
import dataclasses
import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from conftest import load_script, redirect_paths


@pytest.fixture
def ns(monkeypatch, tmp_path):
    loaded = load_script()
    redirect_paths(loaded, monkeypatch, tmp_path)
    return loaded


def test_projects_retry_pending_only_when_a_scheduled_retry_covers_projects(
    ns, monkeypatch,
):
    """#1156 §5.7. The Projects panel trades its "restart the dashboard" copy
    for the loading state on this flag. Emitting it with no periodic publisher
    (`--no-sync`) or for a record that does not name the Projects leg would
    promise a recovery that never comes; emitting it on a record-free frame
    would change every existing envelope's bytes."""
    import sys

    import _cctally_tui

    envelope_mod = sys.modules[ns["snapshot_to_envelope"].__module__]
    monkeypatch.setattr(envelope_mod, "_PANEL_RETRY_SCHEDULED", False,
                        raising=False)
    now = dt.datetime(2026, 12, 5, 8, 0, tzinfo=dt.timezone.utc)
    base = dataclasses.replace(ns["_empty_dashboard_snapshot"](),
                               generated_at=now)

    def with_legs(*legs):
        return dataclasses.replace(base, panel_retry=_cctally_tui._TuiPanelRetry(
            legs=legs, not_before=float("inf")))

    def emitted(snap, **kwargs):
        return ns["snapshot_to_envelope"](snap, now_utc=now, **kwargs)

    projects = with_legs("sessions", "projects-envelope")
    assert "projects_retry_pending" not in emitted(projects)

    envelope_mod.set_panel_retry_scheduled(True)
    assert emitted(projects)["projects_retry_pending"] is True
    # The browser's SSE frames come from the publication template.
    assert emitted(projects, delivery_slots=True)["projects_retry_pending"] is True
    assert "projects_retry_pending" not in emitted(with_legs("sessions"))
    assert "projects_retry_pending" not in emitted(base)


@pytest.mark.parametrize(
    ("raw_error", "kind", "label", "action"),
    [
        (
            "sync-cache: database disk image is malformed at "
            "/private/secret/cache.db",
            "cache_corruption",
            "⚠ cache recovery needed",
            "cctally cache-sync --rebuild",
        ),
        (
            "sync-cache-open: cache.db maintenance is in progress "
            "(/private/secret/cache.db.repairing)",
            "maintenance_active",
            "cache repair in progress",
            None,
        ),
        (
            "sync-cache-open: cache.db maintenance is in progress: could not "
            "remove stale repair marker /private/secret/cache.db.repairing",
            "maintenance_stale",
            "⚠ cache repair blocked",
            "cctally cache-sync --rebuild",
        ),
        (
            "sync-cache: disk gone at /private/secret/cache.db",
            "server_sync",
            "⚠ server sync error",
            None,
        ),
    ],
)
def test_sync_failure_is_actionable_without_leaking_raw_error(
    ns, raw_error, kind, label, action,
):
    now = dt.datetime(2026, 7, 24, 8, 0, tzinfo=dt.timezone.utc)
    snap = dataclasses.replace(
        ns["_empty_dashboard_snapshot"](),
        generated_at=now,
        last_sync_error=raw_error,
    )

    envelope = ns["snapshot_to_envelope"](snap, now_utc=now)

    assert envelope["sync_failure"]["kind"] == kind
    assert envelope["sync_failure"]["label"] == label
    assert envelope["sync_failure"]["action"] == action
    assert "/private/secret" not in str(envelope["sync_failure"])


def test_sync_failure_is_null_when_sync_is_healthy(ns):
    now = dt.datetime(2026, 7, 24, 8, 0, tzinfo=dt.timezone.utc)
    envelope = ns["snapshot_to_envelope"](
        ns["_empty_dashboard_snapshot"](),
        now_utc=now,
    )

    assert envelope["sync_failure"] is None


def test_stale_maintenance_remedy_outranks_a_secondary_cache_busy_fault(ns):
    """#605 item 2: a stale repair owner can also make a later leg busy.

    The raw stale-marker evidence names the recovery action.  A typed busy
    attribution from another leg in the same tick must not replace that with
    the unrelated checkpoint remedy.
    """
    import _cctally_tui as tui
    import _cctally_dashboard_envelope as dashboard_envelope

    result = dashboard_envelope._sync_failure_envelope(
        "sync-cache-open: stale repair marker blocks cache recovery",
        (
            tui.SyncFailureAttribution(
                leg="source-build", database="cache", corruption=False,
                sqlite_busy=True,
            ),
        ),
    )

    assert result is not None
    assert result["kind"] == "maintenance_stale"
    assert result["action"] == "cctally cache-sync --rebuild"


def test_typed_conversations_corruption_never_becomes_cache_recovery(ns):
    """Typed transcript ownership wins over corruption-shaped raw text."""
    import _cctally_tui as tui

    now = dt.datetime(2026, 7, 24, 8, 0, tzinfo=dt.timezone.utc)
    raw_error = (
        "conversation-title: database disk image is malformed at "
        "/private/secret/conversations.db"
    )
    snap = dataclasses.replace(
        ns["_empty_dashboard_snapshot"](),
        generated_at=now,
        last_sync_error=raw_error,
        sync_failures=(
            tui.SyncFailureAttribution(
                leg="conversation-title",
                database="conversations",
                corruption=True,
            ),
        ),
    )

    envelope = ns["snapshot_to_envelope"](snap, now_utc=now)

    assert envelope["sync_failure"] == {
        "kind": "server_sync",
        "label": "⚠ server sync error",
        "detail": "The server could not complete its background sync.",
        "action": None,
    }
    assert "/private/secret" not in str(envelope["sync_failure"])


def test_tui_attribution_preserves_conversations_ownership(ns):
    import _cctally_tui as tui

    class NoStatsProbe:
        def execute(self, _sql):
            raise AssertionError("transcript attribution queried stats.db")

    database, corruption = tui._tui_attribute_corruption(
        NoStatsProbe(),
        RuntimeError("database disk image is malformed"),
        database="conversations",
    )

    assert database == "conversations"
    assert corruption is True


def test_a_refused_quota_projection_is_rendered_with_its_remedy(ns):
    """#496 S5b. The refusal message names `cctally cache-sync`, but it lands in
    `last_sync_error`, which this module's contract forbids putting in a
    visible text, title or aria surface. Without a branch of its own the
    attribution reached the terminal default — "⚠ server sync error" with no
    action — because `database="other"` matches nothing above it.
    """
    import _cctally_tui as tui

    now = dt.datetime(2026, 7, 24, 8, 0, tzinfo=dt.timezone.utc)
    snap = dataclasses.replace(
        ns["_empty_dashboard_snapshot"](),
        generated_at=now,
        last_sync_error=(
            "quota-projection: the published quota projection is incomplete; "
            "run `cctally cache-sync` to reconcile it"
        ),
        sync_failures=(
            tui.SyncFailureAttribution(
                leg="quota-projection", database="other", corruption=False,
            ),
        ),
    )

    envelope = ns["snapshot_to_envelope"](snap, now_utc=now)

    assert envelope["sync_failure"]["kind"] == "quota_projection_incomplete"
    assert envelope["sync_failure"]["label"] == "quota view reconciling"
    assert envelope["sync_failure"]["action"] == "cctally cache-sync"


def test_another_other_leg_is_not_captured_by_the_projection_branch(ns):
    """Non-vacuity: the branch keys on the LEG, not on `database="other"`,
    which is deliberately generic and carries several unrelated legs."""
    import _cctally_tui as tui

    now = dt.datetime(2026, 7, 24, 8, 0, tzinfo=dt.timezone.utc)
    snap = dataclasses.replace(
        ns["_empty_dashboard_snapshot"](),
        generated_at=now,
        last_sync_error="prior-source-bundle: something else went wrong",
        sync_failures=(
            tui.SyncFailureAttribution(
                leg="prior-source-bundle", database="other", corruption=False,
            ),
        ),
    )

    envelope = ns["snapshot_to_envelope"](snap, now_utc=now)

    assert envelope["sync_failure"]["kind"] == "server_sync"
    assert envelope["sync_failure"]["action"] is None


def test_a_stats_fault_still_wins_a_mixed_projection_failure(ns):
    """Ordering: stats ownership is decided above the projection branch, so a
    tick that met both reports the one with the destructive remedy."""
    import _cctally_tui as tui

    now = dt.datetime(2026, 7, 24, 8, 0, tzinfo=dt.timezone.utc)
    snap = dataclasses.replace(
        ns["_empty_dashboard_snapshot"](),
        generated_at=now,
        last_sync_error="stats-open: database disk image is malformed",
        sync_failures=(
            tui.SyncFailureAttribution(
                leg="quota-projection", database="other", corruption=False,
            ),
            tui.SyncFailureAttribution(
                leg="stats-open", database="stats", corruption=True,
            ),
        ),
    )

    envelope = ns["snapshot_to_envelope"](snap, now_utc=now)

    assert envelope["sync_failure"]["kind"] == "stats_corruption"


# --- #1179: the failed-read key ------------------------------------------

_1179_NOW = dt.datetime(2026, 12, 24, 8, 0, tzinfo=dt.timezone.utc)


def _1179_key(ns, snap, monkeypatch, *, scheduled=True):
    """``panel_read_failures`` of ``snap``'s envelope, None when absent."""
    envelope_mod = sys.modules[ns["snapshot_to_envelope"].__module__]
    monkeypatch.setattr(envelope_mod, "_PANEL_RETRY_SCHEDULED", scheduled)
    return ns["snapshot_to_envelope"](snap, now_utc=_1179_NOW).get(
        "panel_read_failures")


def _1179_seed(ns):
    """The sync-mode seed: hydrating, over the bootstrap source bundle."""
    tui = ns["_cctally_tui"]
    return dataclasses.replace(
        ns["_empty_dashboard_snapshot"](), generated_at=_1179_NOW,
        hydrating=True, source_bundle=tui._tui_hydrating_source_bundle())


def _1179_tick(ns, monkeypatch, held, exc):
    """The frame the publisher holds after a build over ``held`` raised."""
    ref = ns["_SnapshotRef"](held)

    def raising(**_kwargs):
        raise exc

    monkeypatch.setitem(ns, "_tui_build_snapshot", raising)
    ns["_make_run_sync_now_locked"](
        ref=ref, hub=SimpleNamespace(publish=lambda _snap: None),
        pinned_now=_1179_NOW, display_tz_pref_override=None)(skip_sync=True)
    return ref.get()


def _1179_refused(tui, held):
    """``held`` kept because the next build's stats read was refused."""
    return tui._tui_last_coherent_frame(
        held, tui._TuiStoreRefusalPending(
            None, errors=("stats-open: maintenance",), failures=()),
        now_utc=_1179_NOW)


def test_1179_a_frame_no_build_completed_names_every_unread_panel(
        ns, monkeypatch):
    """Detects: the exhausted-corruption frame and a crash of the first build
    both publish empty panels that read as "no data", and one that promises a
    retry nobody scheduled for it. A crash over a frame a build did complete
    keeps that frame's own list, because its rows are still that build's. Also
    detects a rebuild that runs over such a frame shown as failed."""
    tui = ns["_cctally_tui"]
    db = sys.modules["_cctally_db"]
    seed = _1179_seed(ns)
    assert _1179_key(ns, seed, monkeypatch) is None, "a seed is loading"
    dead = tui._tui_stats_retry_degraded_snapshot(
        now_utc=_1179_NOW,
        exc=sqlite3.DatabaseError("database disk image is malformed"),
        precompute_envelope=False, runtime_bind=None)
    crashed = _1179_tick(ns, monkeypatch, seed, RuntimeError("/secret/boom"))
    assert not crashed.hydrating and "sync crashed:" in crashed.last_sync_error
    for frame in (dead, crashed):
        assert frame.source_bundle is None
        key = _1179_key(ns, frame, monkeypatch)
        assert key == {"claude": {"retrying": False,
                                  "legacy": list(tui.PANEL_READ_IDS)}}
        # Kept through maintenance it is still unread; under a rebuild that
        # runs it is loading.
        assert _1179_key(ns, _1179_refused(tui, frame), monkeypatch) == key
        running = _1179_tick(ns, monkeypatch, frame,
                             db.StatsEpochRebuildDeferred("spawned"))
        assert running.hydrating
        assert _1179_key(ns, running, monkeypatch) is None
    bundle = tui._tui_hydrating_source_bundle()
    built = dataclasses.replace(
        seed, hydrating=False, panel_read_failures=("sessions",),
        source_bundle=dataclasses.replace(bundle, sources={
            name: dataclasses.replace(state, data_version=f"gen:{name}")
            for name, state in bundle.sources.items()}))
    kept = _1179_tick(ns, monkeypatch, built, RuntimeError("boom"))
    assert kept.panel_read_failures == ("sessions",)


def test_1179_only_a_rebuild_nobody_runs_reads_as_failed(ns, monkeypatch):
    """Detects: a rebuild whose worker never started shown as loading
    forever, and a running rebuild shown as failed. The first open, the
    publisher and the returned heal frame each build such a frame."""
    tui = ns["_cctally_tui"]
    db = sys.modules["_cctally_db"]
    dash = sys.modules["_cctally_dashboard"]

    def frames(outcome):
        exc = db.StatsEpochRebuildDeferred(outcome)
        yield dash._dashboard_stats_deferred_snapshot(
            SimpleNamespace(no_sync=False, host="127.0.0.1"),
            pinned_now=_1179_NOW, exc=exc)
        yield tui._tui_stats_retry_degraded_snapshot(
            now_utc=_1179_NOW, exc=db.StatsHealDeferred(outcome),
            precompute_envelope=False, runtime_bind=None)
        yield _1179_tick(ns, monkeypatch, _1179_seed(ns), exc)

    every = list(tui.PANEL_READ_IDS)
    for frame in frames("failed"):
        assert frame.hydrating
        key = _1179_key(ns, frame, monkeypatch)
        assert key["claude"] == {
            "retrying": True, "legacy": every, "source": every}
        assert key["codex"] == {"retrying": True, "source": every}
        assert _1179_key(ns, frame, monkeypatch, scheduled=False)[
            "claude"]["retrying"] is False
        # The next admission succeeds: the frame is loading again.
        for outcome in ("spawned", "pending"):
            running = _1179_tick(ns, monkeypatch, frame,
                                 db.StatsEpochRebuildDeferred(outcome))
            assert running.hydrating
            assert _1179_key(ns, running, monkeypatch) is None
        # So is one whose next read met maintenance, which ends by itself.
        kept = _1179_refused(tui, frame)
        assert kept.hydrating
        assert _1179_key(ns, kept, monkeypatch) is None
        # A settings rebuild ends the wait when the refusal is not one that
        # ends by itself: the frame is not loading, so it must not read empty.
        ended = _1179_tick(ns, monkeypatch, frame, tui._TuiStoreRefusalPending(
            None, errors=("stats-read: corrupt",), failures=()))
        assert not ended.hydrating
        assert _1179_key(ns, ended, monkeypatch) == {
            **key, "claude": {**key["claude"], "retrying": False}}
    for frame in frames("spawned"):
        assert _1179_key(ns, frame, monkeypatch) is None


def test_1179_a_failed_walk_carries_its_own_panels_ids(ns, monkeypatch):
    """Detects: a failed first walk whose defaulted panels read as empty,
    with a source bundle or without one; a held generation that loses its own
    failed reads, or its Blocks rows' anchors (#1168), or takes the live
    build's; a freeze that hides a failed live read (alerts are read from
    stats on every build); and a persisted freeze that breaks an older
    binary."""
    import _cctally_read_model_serving as serving
    tui = ns["_cctally_tui"]
    seed = _1179_seed(ns)
    live_only = {"alerts", "meter-rate-changes"}
    try:
        serving.note_walk_failed("claude", seed, sync_error="e",
                                 prior_sync_at=None, coherent=False)
        for frame in (seed, dataclasses.replace(seed, source_bundle=None)):
            held = serving.retain_failed(frame)
            assert set(held.panel_read_failures) == (
                set(tui.PANEL_READ_IDS) - live_only)
            assert _1179_key(ns, held, monkeypatch)["claude"]["legacy"] == (
                list(held.panel_read_failures))
        serving.reset_process_state()
        prior = dataclasses.replace(
            seed, panel_read_failures=("alerts", "sessions"),
            blocks_panel_anchors=(("held",), (), ()))
        live = dataclasses.replace(
            seed, panel_read_failures=("milestones", "trend"),
            blocks_panel_anchors=(("live",), (), ()))
        serving.note_walk_failed("claude", dataclasses.replace(
            prior, source_bundle=dataclasses.replace(
                seed.source_bundle, sources={
                    name: dataclasses.replace(state, data_version="gen",
                                              data={})
                    for name, state in seed.source_bundle.sources.items()})),
            sync_error="e", prior_sync_at=None, coherent=True)
        held = serving.retain_failed(live)
        assert held.panel_read_failures == ("milestones", "sessions")
        assert held.blocks_panel_anchors == (("held",), (), ())
        freeze = serving._FAILED["claude"].freeze
        # An older binary replaces the frame's fields with the payload's
        # panels, so a name it does not know there ends its every build.
        payload = serving.encode_payload("claude", None, freeze.panels)
        assert {name for name, _ in json.loads(payload)["panels"]["d"]} \
            == set(serving.CLAUDE_FIELDS)
        assert serving.decode_payload("claude", payload)[1] == dict(
            freeze.panels)
        assert serving._apply(live, {"claude": freeze}).panel_read_failures \
            == ("milestones", "sessions")
        # A refill with nothing to serve is loading, whatever the build met;
        # an older binary's payload names no failure.
        nothing = serving.Freeze("claude", "t", None, None)
        assert serving._apply(live, {"claude": nothing}).panel_read_failures \
            == ("milestones",)
        older = {k: v for k, v in freeze.panels.items()
                 if k != "panel_read_failures"}
        assert serving._apply(live, {"claude": dataclasses.replace(
            freeze, panels=older)}).panel_read_failures == ("milestones",)
    finally:
        serving.reset_process_state()


def test_1168_a_frozen_listing_keeps_its_anchors(ns):
    """Detects: opening a Blocks row after a restart or during a rebuild
    answers that the listing changed, or another block's cost, because the
    held listing lost the 5-hour anchors it was grouped with or took those of
    the listing beside it; and an older binary's payload served under the live
    build's anchors."""
    import _cctally_read_model_serving as serving
    from _lib_blocks import pack_recorded_anchors, unpack_recorded_anchors

    def anchors(day):
        reset = dt.datetime(2026, 12, day, 10, 20, tzinfo=dt.timezone.utc)
        start = reset - dt.timedelta(hours=5)
        exact = (start, reset + dt.timedelta(seconds=7))
        zone = dt.timezone(dt.timedelta(hours=2))
        grouped = {"recorded_windows": [reset],
                   "block_start_overrides": {reset: start},
                   "canonical_intervals": {reset: exact}}
        packed = pack_recorded_anchors(
            [reset.astimezone(zone)], {reset: start.astimezone(zone)},
            {reset: exact})
        assert unpack_recorded_anchors(packed) == grouped
        assert packed[0][0].tzinfo is dt.timezone.utc
        return packed

    key = ns["_cctally_tui"]._CLAUDE_BLOCK_ANCHORS_KEY
    seed = _1179_seed(ns)
    listed, current, live = anchors(20), anchors(21), anchors(22)
    state = dataclasses.replace(
        seed.source_bundle.sources["claude"], data_version="gen", data={},
        clock_data={key: listed})
    panels = serving._frame_panels(
        dataclasses.replace(seed, blocks_panel_anchors=current))
    building = dataclasses.replace(seed, blocks_panel_anchors=live)

    def served(payload):
        held, held_panels, _legs = serving.decode_payload("claude", payload)
        snap = serving._apply(building, {"claude": serving.Freeze(
            "claude", "t", held, held_panels)})
        return (held.clock_data[key], snap.blocks_panel_anchors,
                snap.source_bundle.sources["claude"].clock_data[key])

    payload = serving.encode_payload("claude", state, panels)
    assert served(payload) == (listed, current, listed)
    older = {k: v for k, v in json.loads(payload).items()
             if k != "blocks_panel_anchors"}
    assert served(json.dumps(older).encode()) == (listed, None, listed)
    # Nothing to serve while the rows are refilled: no rows, no anchors.
    assert serving._apply(building, {"claude": serving.Freeze(
        "claude", "t", None, None)}).blocks_panel_anchors is None


def test_1179_a_failed_rate_change_read_is_flagged_and_recovers(
        ns, monkeypatch):
    """Detects: a real SQL error on a current store reading as "no rate
    changes". Only a store older than epoch 1012 lacks the shape."""
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO meter_rate_change_events (provider, account_key,"
            " effective_from, previous_units_per_point, new_units_per_point,"
            " severity, detected_at_utc, created_at_utc) VALUES ('claude',"
            " 'unattributed', '2026-12-20T00:00:00+00:00', 2.0, 1.0, 'alarm',"
            " '2026-12-21T00:00:00+00:00', '2026-12-21T00:00:00+00:00')")
        conn.commit()
    finally:
        conn.close()

    def build():
        return ns["_tui_build_snapshot"](
            now_utc=_1179_NOW, skip_sync=True, precompute_envelope=True)

    def alter(sql):
        conn = ns["open_db"]()
        try:
            conn.execute(sql)
            conn.commit()
        finally:
            conn.close()

    good = build()
    assert len(good.meter_rate_changes) == 1
    assert _1179_key(ns, good, monkeypatch) is None
    alter("ALTER TABLE meter_rate_change_events"
          " RENAME COLUMN baseline_withheld_days TO gone")
    import _lib_snapshot_cache as sc
    sc.reset_dispatch_state()
    failed = build()
    assert "meter_rate_changes: no such column" in failed.last_sync_error
    key = _1179_key(ns, failed, monkeypatch)
    assert key["claude"]["legacy"] == ["meter-rate-changes"]
    assert "no such column" not in str(key)
    alter("ALTER TABLE meter_rate_change_events"
          " RENAME COLUMN gone TO baseline_withheld_days")
    recovered = build()
    assert recovered.meter_rate_changes == good.meter_rate_changes
    assert _1179_key(ns, recovered, monkeypatch) is None

    build_rows = ns["_build_meter_rate_change_array"]
    old = sqlite3.connect(":memory:")
    try:
        old.execute("CREATE TABLE accounts (account_key TEXT, provider TEXT,"
                    " email TEXT, label TEXT)")
        old.execute("PRAGMA user_version = 1011")
        assert build_rows(old) == []
        old.execute("PRAGMA user_version = 1012")
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            build_rows(old)
        # Another error on an old store is a failed read there too.
        old.execute("PRAGMA user_version = 1011")
        old.execute("CREATE VIEW meter_rate_change_events AS"
                    " SELECT nofunc(1) AS provider")
        with pytest.raises(sqlite3.OperationalError, match="no such function"):
            build_rows(old)
    finally:
        old.close()
