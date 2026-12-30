"""Source-qualified dashboard detail routes for #294 S4."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib
import shutil
import socketserver
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from _source_bundle import source_bundle
from _lib_dashboard_sources import (
    CapabilityRecord,
    SourceDashboardState,
    build_metadata_health,
)
from conftest import load_script, redirect_paths

from tests._support_http import PRESENCE_BACKSTOP_SECONDS, start, stop


UTC = dt.timezone.utc
REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"


def _state(source, now, data):
    return SourceDashboardState(
        source=source,
        availability="ok",
        freshness="fresh",
        warnings=(),
        data_version=f"{source}-v1",
        last_success_at=now,
        capabilities={
            "sessions": CapabilityRecord("supported"),
            "projects": CapabilityRecord("supported"),
            "quota": CapabilityRecord("supported"),
        },
        data=data,
        # #834 S2 (#828, #829): a healthy Codex generation publishes the typed
        # result its detail-horizon probe observed, and the detail routes now
        # decide from it. Omitting it here would build a state production never
        # publishes, and every Codex detail route would degrade to the partial
        # branch — which is the correct reading of an absent carrier (absence
        # is no evidence, never a clean bill of health) and the wrong fixture.
        metadata_health=(
            build_metadata_health("healthy") if source == "codex" else None
        ),
    )


def _boot(ns, tmp_path, monkeypatch):
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    # #787 / #861: a dashboard's startup owner creates its stores before any
    # route serves; a request thread no longer creates one.
    core = ns["_cctally_core"]
    with core.establish_authority("process"):
        core.open_db().close()
        ns["_cctally_cache"].open_cache_db().close()
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    claude = _state("claude", now, {
        "sessions": {"rows": ({"key": "session:claude", "label": "Claude session"},)},
        "projects": {"rows": ({"key": "project:claude", "label": "Claude project"},)},
        "quota": {"blocks": ({"key": "block:claude", "label": "Claude block"},)},
    })
    codex = _state("codex", now, {
        "sessions": {"rows": ({"key": "session:codex", "label": "Codex session"},)},
        "projects": {"rows": ({"key": "project:codex", "label": "Codex project"},)},
        "quota": {"blocks": ({"key": "block:codex", "label": "Codex block"},)},
    })
    snap = ns["_empty_dashboard_snapshot"]()
    snap.source_bundle = source_bundle(claude, codex)
    handler = ns["DashboardHTTPHandler"]
    handler.snapshot_ref = ns["_SnapshotRef"](snap)
    handler.hub = ns["SSEHub"]()
    handler.sync_lock = threading.Lock()
    handler.run_sync_now = staticmethod(lambda: None)
    handler.static_dir = ns["STATIC_DIR"]
    handler.cctally_host = "127.0.0.1"
    handler.cctally_expose_transcripts = False
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread = start(server)
    return server, thread


def _boot_snapshot(ns, snap):
    handler = ns["DashboardHTTPHandler"]
    handler.snapshot_ref = ns["_SnapshotRef"](snap)
    handler.hub = ns["SSEHub"]()
    handler.sync_lock = threading.Lock()
    handler.run_sync_now = staticmethod(lambda: None)
    handler.static_dir = ns["STATIC_DIR"]
    handler.cctally_host = "127.0.0.1"
    handler.cctally_expose_transcripts = False
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread = start(server)
    return server, thread


def _boot_real_codex(ns, tmp_path, monkeypatch, *, incomplete_metadata=False):
    """Publish a real two-root Codex state with colliding relative paths."""
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    roots = (tmp_path / "root-a", tmp_path / "root-b")
    for root, fixture in zip(roots, ("root-a-collision.jsonl", "root-b-collision.jsonl")):
        rollout = root / "sessions" / "2026" / "07" / "16" / "rollout-shared.jsonl"
        rollout.parent.mkdir(parents=True)
        shutil.copyfile(CORPUS / fixture, rollout)
    monkeypatch.setenv("CODEX_HOME", ",".join(str(root) for root in roots))

    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    now = dt.datetime(2026, 7, 16, 18, tzinfo=UTC)
    try:
        ns["sync_codex_cache"](cache)
        if incomplete_metadata:
            cache.execute(
                "UPDATE codex_session_entries SET conversation_key=NULL "
                "WHERE id=(SELECT id FROM codex_session_entries ORDER BY id LIMIT 1)"
            )
            cache.commit()
        # The collision fixtures intentionally carry odd 330/10020-minute
        # limits. Add coherent native 300/10080 evidence so this route suite
        # exercises a real current-cycle activity block rather than treating a
        # weekly quota summary as one.
        rooted_paths = tuple(cache.execute(
            "SELECT source_root_key, canonical_root_path FROM codex_source_roots "
            "ORDER BY source_root_key"
        ))
        for index, (root_key, root_path) in enumerate(rooted_paths):
            cache.executemany(
                "INSERT INTO quota_window_snapshots "
                "(source, source_root_key, source_path, line_offset, captured_at_utc, "
                "observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
                "used_percent, resets_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    (
                        "codex", root_key, f"{root_path}/fixture-5h.jsonl", 300 + index,
                        "2026-07-14T16:04:00+00:00", "fixture-5h",
                        "fixture-5h", "fixture-5h", "Fixture 5-hour limit", 300,
                        25.0, "2026-07-14T17:00:00+00:00",
                    ),
                    (
                        "codex", root_key, f"{root_path}/fixture-weekly.jsonl", 10_080 + index,
                        (now - dt.timedelta(minutes=1)).isoformat(), "fixture-weekly",
                        "fixture-weekly", "fixture-weekly", "Fixture weekly limit", 10_080,
                        25.0, (now + dt.timedelta(days=1)).isoformat(),
                    ),
                ),
            )
        ns["_cctally_cache"]._bump_codex_physical_mutation_seq(cache)
        cache.commit()
        ns["reconcile_codex_quota_projection"](
            source_root_keys=tuple(str(row[0]) for row in rooted_paths), now=now,
        )
        source_module = __import__("sys").modules["_cctally_dashboard_sources"]
        semantics = source_module.resolve_dashboard_source_semantics(
            {}, display_tz_name="UTC",
        )
        codex = source_module.build_codex_source_state(
            source_module.DashboardReadContext(
                cache_conn=cache,
                stats_conn=stats,
                range_start=dt.datetime(2026, 7, 1, tzinfo=UTC),
                now_utc=now,
                display_tz_name=semantics.display_tz_name,
                week_start_idx=semantics.week_start_idx,
                week_start_name=semantics.week_start_name,
                speed=semantics.speed,
                codex_budget=semantics.codex_budget,
            ),
            data_version="codex-real-v1",
        )
    finally:
        cache.close()
        stats.close()
    claude = _state("claude", now, {
        "sessions": {"rows": ()}, "projects": {"rows": ()},
        "quota": {"blocks": ()},
    })
    snap = ns["_empty_dashboard_snapshot"]()
    snap.generated_at = now
    snap.source_bundle = source_bundle(claude, codex)
    return (*_boot_snapshot(ns, snap), codex, roots)


def _seed_retained_route_history(ns, *, now, block_key):
    """Add large old history after the public keys have been published."""
    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    old_accounting_path = "/private/retained/native-accounting-history.jsonl"
    old_quota_path = "/private/retained/native-quota-history.jsonl"
    old_timestamp = (now - dt.timedelta(days=730)).isoformat()
    try:
        thread = cache.execute(
            "SELECT source_root_key, conversation_key, native_thread_id, root_thread_id "
            "FROM codex_conversation_threads ORDER BY source_root_key LIMIT 1"
        ).fetchone()
        assert thread is not None
        cache.executemany(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            "input_tokens, output_tokens, total_tokens, source_root_key, conversation_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    old_accounting_path, index, old_timestamp,
                    "native-retained-session", "gpt-5", 1, 1, 2,
                    thread[0], thread[1],
                )
                for index in range(100_000)
            ),
        )

        source_module = __import__("sys").modules["_cctally_dashboard_sources"]
        raw_block = None
        for row in stats.execute(
            "SELECT source_root_key, logical_limit_key, observed_slot, window_minutes, "
            "limit_id, resets_at_utc FROM quota_window_blocks "
            "WHERE source='codex' ORDER BY resets_at_utc DESC, source_root_key, "
            "logical_limit_key, observed_slot"
        ):
            candidate = source_module.dashboard_resource_key(
                "block", "codex", row[0], row[1], row[2], row[3], row[5],
            )
            if candidate == block_key:
                raw_block = row
                break
        assert raw_block is not None

        old_reset = (now - dt.timedelta(days=729)).isoformat()
        cache.executemany(
            "INSERT INTO quota_window_snapshots "
            "(source, source_root_key, source_path, line_offset, captured_at_utc, "
            "observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
            "used_percent, resets_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    "codex", raw_block[0], old_quota_path, index, old_timestamp,
                    f"retained-slot-{index}", f"retained-limit-{index}",
                    f"retained-limit-id-{index}", "Retained native quota", 300,
                    10.0, old_reset,
                )
                for index in range(5_000)
            ),
        )
        active_old_capture = (now - dt.timedelta(days=60)).isoformat()
        cache.execute(
            "INSERT INTO quota_window_snapshots "
            "(source, source_root_key, source_path, line_offset, captured_at_utc, "
            "observed_slot, logical_limit_key, limit_id, limit_name, window_minutes, "
            "used_percent, resets_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "codex", raw_block[0], "/private/retained/active-window.jsonl", 1,
                active_old_capture, raw_block[2], raw_block[1], raw_block[4],
                "Active retained quota", raw_block[3], 1.0, raw_block[5],
            ),
        )
        cache.commit()
        return {
            "active_old_capture": active_old_capture,
            "private_values": {
                str(value) for value in (
                    old_accounting_path, old_quota_path,
                    "/private/retained/active-window.jsonl",
                    "native-retained-session", thread[0], thread[1], thread[2], thread[3],
                    raw_block[0],
                    "retained-limit-4999", "retained-limit-id-4999",
                ) if value
            },
        }
    finally:
        cache.close()
        stats.close()


def _get(server, path):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=PRESENCE_BACKSTOP_SECONDS)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        status = response.status
    finally:
        conn.close()
    payload = json.loads(body)
    return status, payload


def _close(server, thread):
    stop(server, thread)


def test_claude_safe_adapters_emit_opaque_cross_navigation_without_native_ids():
    ns = load_script()
    dashboard = __import__("sys").modules["_cctally_dashboard"]
    source_module = __import__("sys").modules["_cctally_dashboard_sources"]
    raw_session_id = "native-session-id"
    raw_project_key = "project-red"
    raw_path = "/private/projects/project-red/native-session-id.jsonl"
    session_key = source_module.dashboard_resource_key(
        "session", "claude", raw_session_id,
    )
    project_key = source_module.dashboard_resource_key(
        "project", "claude", raw_project_key,
    )

    session = dashboard._source_safe_claude_session_detail(
        SimpleNamespace(
            session_id=raw_session_id,
            started_at=dt.datetime(2026, 7, 14, 10, tzinfo=UTC),
            last_activity_at=dt.datetime(2026, 7, 14, 10, 30, tzinfo=UTC),
            duration_minutes=30,
            project_label="project-red",
            project_path="/private/projects/project-red",
            source_paths=[raw_path],
            models=[("claude-opus-4-8", "primary")],
            input_tokens=100,
            cache_creation_tokens=200,
            cache_read_tokens=700,
            output_tokens=50,
            cache_hit_pct=70.0,
            cost_per_model=[("claude-opus-4-8", 4.25)],
            cost_total_usd=4.25,
        ),
        key=session_key,
        project_key=raw_project_key,
    )
    assert session["project_label"] == "project-red"
    assert session["project_key"] == project_key
    assert "privacy_note" in session

    project = dashboard._source_safe_claude_project_detail(
        {
            "window_weeks": 4,
            "window_cost_usd": 4.25,
            "window_attributed_pct": 25.0,
            "models": [],
            "sessions": [{
                "session_id": raw_session_id,
                "started_at": "2026-07-14T10:00:00Z",
                "last_activity_at": "2026-07-14T10:30:00Z",
                "primary_model": "claude-opus-4-8",
                "cost_usd": 4.25,
            }],
            "models_total": 0,
            "sessions_total": 1,
        },
        key=project_key,
        label="project-red",
    )
    assert project["label"] == "project-red"
    assert project["sessions"][0]["key"] == session_key

    public = json.dumps({"session": session, "project": project})
    assert raw_session_id not in public
    assert raw_path not in public


def test_claude_session_identity_resolves_project_recent_key_outside_panel_rows(
    monkeypatch,
):
    load_script()
    dashboard = __import__("sys").modules["_cctally_dashboard"]
    source_module = __import__("sys").modules["_cctally_dashboard_sources"]
    native_session_id = "project-recent-session"
    session_key = source_module.dashboard_resource_key(
        "session", "claude", native_session_id,
    )
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE session_files (session_id TEXT)")
    conn.executemany(
        "INSERT INTO session_files(session_id) VALUES (?)",
        [("panel-session",), (native_session_id,), (None,)],
    )
    # #787 / #861: the route reads through the counted query session.
    monkeypatch.setattr(dashboard, "open_cache_query_counted",
                        lambda **_kwargs: conn)

    assert dashboard._claude_session_id_for_source_key(
        SimpleNamespace(sessions=()), session_key,
    ) == native_session_id


def test_build_source_detail_accepts_claude_session_emitted_by_project_detail(
    monkeypatch,
):
    load_script()
    dashboard = __import__("sys").modules["_cctally_dashboard"]
    calls = []

    def _missing_published_row(*_args, **_kwargs):
        raise dashboard.SourceResourceNotFound()

    def _detail_builder(snapshot, *, resource, key, row, window_weeks):
        calls.append((snapshot, resource, key, row, window_weeks))
        return {"detail_kind": "claude_session", "key": key}

    snapshot = SimpleNamespace(source_bundle=object())
    monkeypatch.setattr(dashboard, "source_detail_lookup", _missing_published_row)
    monkeypatch.setattr(dashboard, "_build_claude_source_detail", _detail_builder)

    assert dashboard.build_source_detail(
        snapshot=snapshot,
        source="claude",
        resource="session",
        key="opaque-project-recent-session",
    ) == {
        "detail_kind": "claude_session",
        "key": "opaque-project-recent-session",
    }
    assert calls == [(
        snapshot,
        "session",
        "opaque-project-recent-session",
        {},
        4,
    )]


# #1153: four heuristic Claude 5-hour blocks, all closed at ``_BLOCKS_NOW``.
# The panel lists them newest-first, so every block after 02:00 is a "later
# row". The oldest (20:00 on the 13th) stays in the cache and the panel but is
# left out of the published bundle, so its key exercises the publication gate
# rather than an unbuildable block.
_BLOCKS_NOW = dt.datetime(2026, 7, 15, 12, tzinfo=UTC)
_BLOCK_ENTRY_TIMES = (
    dt.datetime(2026, 7, 13, 20, 30, tzinfo=UTC),
    dt.datetime(2026, 7, 14, 9, 10, tzinfo=UTC),
    dt.datetime(2026, 7, 14, 9, 40, tzinfo=UTC),
    dt.datetime(2026, 7, 14, 16, 20, tzinfo=UTC),
    dt.datetime(2026, 7, 15, 2, 5, tzinfo=UTC),
)
_UNPUBLISHED_START = "2026-07-13T20:00:00+00:00"


def _boot_claude_blocks(ns, tmp_path, monkeypatch, *,
                        entry_times=_BLOCK_ENTRY_TIMES,
                        unpublished=_UNPUBLISHED_START,
                        raw_resets=(), with_current_week=False,
                        week_tz=UTC):
    """A dashboard serving real Claude block rows whose keys are minted by the
    production envelope -> source-bundle path, over a real seeded cache.

    ``raw_resets`` seeds weekly snapshots carrying a 5h reset and no 5h
    percent (what a direct ``record-usage --five-hour-resets-at`` without
    ``--five-hour-percent`` writes), so no canonical block backs them.
    ``with_current_week`` installs the panel's week on the served snapshot;
    ``week_tz`` is the zone its bounds are expressed in, as the dashboard
    parses the stored week into the host zone."""
    import sys

    redirect_paths(ns, monkeypatch, tmp_path / "data")
    core = ns["_cctally_core"]
    week_start = dt.datetime(2026, 7, 13, tzinfo=UTC).astimezone(week_tz)
    week_end = dt.datetime(2026, 7, 20, tzinfo=UTC).astimezone(week_tz)
    with core.establish_authority("process"):
        stats = core.open_db()
        try:
            for offset, reset in enumerate(raw_resets):
                stats.execute(
                    "INSERT INTO weekly_usage_snapshots (week_start_date,"
                    " week_end_date, captured_at_utc, week_start_at,"
                    " weekly_percent, five_hour_percent, five_hour_resets_at,"
                    " five_hour_window_key, payload_json) VALUES"
                    " ('2026-07-13', '2026-07-20', ?, ?, ?, NULL, ?, ?, '{}')",
                    (
                        (week_start + dt.timedelta(minutes=offset)).isoformat(),
                        week_start.isoformat(), 10.0 + offset, reset.isoformat(),
                        ns["_canonical_5h_window_key"](int(reset.timestamp())),
                    ),
                )
            stats.commit()
        finally:
            stats.close()
        cache = ns["_cctally_cache"].open_cache_db()
        try:
            source_path = "/private/projects/blocks/session-1153.jsonl"
            cache.execute(
                "INSERT INTO session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at, session_id, project_path)"
                " VALUES (?, 0, 0, 0, ?, 'session-1153', '/private/projects/blocks')",
                (source_path, _BLOCKS_NOW.isoformat()),
            )
            for offset, moment in enumerate(entry_times):
                cache.execute(
                    "INSERT INTO session_entries (source_path, line_offset,"
                    " timestamp_utc, model, input_tokens, output_tokens,"
                    " cache_create_tokens, cache_read_tokens, usage_extra_json,"
                    " cost_usd_raw) VALUES (?, ?, ?, 'claude-sonnet-4-5',"
                    " 1000, 200, 0, 0, '{}', 0.25)",
                    (source_path, offset, moment.isoformat()),
                )
            cache.commit()
        finally:
            cache.close()
        stats = core.open_db()
        try:
            view = ns["_dashboard_build_blocks_view"](
                stats, _BLOCKS_NOW,
                week_start_at=week_start, week_end_at=week_end,
                skip_sync=True,
            )
        finally:
            stats.close()
    tui = sys.modules["_cctally_tui"]
    snap = ns["_empty_dashboard_snapshot"]()
    snap.blocks_panel = list(view.rows)
    snap.blocks_panel_anchors = view.recorded_anchors
    snap.generated_at = _BLOCKS_NOW
    envelope = ns["snapshot_to_envelope"](snap, now_utc=_BLOCKS_NOW)
    claude_data = tui._tui_project_claude_source_data(envelope)
    claude_data["quota"]["blocks"] = [
        row for row in claude_data["quota"]["blocks"]
        if row["start_at"] != unpublished
    ]
    if with_current_week:
        snap.current_week = SimpleNamespace(
            week_start_at=week_start, week_end_at=week_end,
        )
    claude = dataclasses.replace(
        _state("claude", _BLOCKS_NOW, claude_data),
        clock_data={tui._CLAUDE_BLOCK_ANCHORS_KEY: view.recorded_anchors})
    codex = _state("codex", _BLOCKS_NOW, {
        "sessions": {"rows": ()},
        "projects": {"rows": ()},
        "quota": {"blocks": ({"key": "block:codex", "label": "Codex block"},)},
    })
    snap.source_bundle = source_bundle(claude, codex)
    server, thread = _boot_snapshot(ns, snap)
    return server, thread, snap, list(claude_data["quota"]["blocks"])


def test_claude_block_route_serves_every_issued_key_not_only_the_first(
    monkeypatch, tmp_path,
):
    """#1153 (accuracy): the Claude block-detail route reconstructed each
    published row's key from its start, trying a parsed datetime as one
    identity; the key builder refuses a datetime, so scanning past the first
    row raised and every later block answered 400 instead of its detail.

    Each issued key must resolve to its own block (not the first row's), also
    when the current panel no longer holds that block (a panel rebuilt beside
    a retained earlier bundle); a key that was never published is refused even
    though its block is buildable; and a Claude key never resolves under the
    Codex owner."""
    from urllib.parse import quote

    ns = load_script()
    sources = __import__("sys").modules["_cctally_dashboard_sources"]
    server, thread, snap, rows = _boot_claude_blocks(ns, tmp_path, monkeypatch)

    def _served(row):
        status, payload = _get(
            server, f"/api/source/claude/block/{quote(row['key'], safe='')}",
        )
        assert status == 200, (row["start_at"], payload)
        assert payload["source"] == "claude"
        assert payload["resource"] == "block"
        return payload["data"]

    try:
        assert [row["start_at"] for row in rows] == [
            "2026-07-15T02:00:00+00:00",
            "2026-07-14T16:00:00+00:00",
            "2026-07-14T09:00:00+00:00",
        ], "precondition: three published blocks, newest first"
        entries_by_start = {
            "2026-07-15T02:00:00+00:00": 1,
            "2026-07-14T16:00:00+00:00": 1,
            "2026-07-14T09:00:00+00:00": 2,
        }
        for row in rows:
            detail = _served(row)
            assert detail["detail_kind"] == "claude_block"
            assert detail["key"] == row["key"]
            assert detail["facts_source"] == "computed"
            assert dt.datetime.fromisoformat(
                detail["start_at"].replace("Z", "+00:00"),
            ) == dt.datetime.fromisoformat(row["start_at"])
            assert detail["entries_count"] == entries_by_start[row["start_at"]]

        # A key that was never published is refused, although its block is
        # in the cache and in the panel: the published bundle is the index.
        assert _UNPUBLISHED_START in {r.start_at for r in snap.blocks_panel}
        unpublished = sources.dashboard_resource_key(
            "block", "claude", _UNPUBLISHED_START,
        )
        assert unpublished not in {row["key"] for row in rows}
        status, payload = _get(
            server, f"/api/source/claude/block/{quote(unpublished, safe='')}",
        )
        assert status == 404
        assert payload == {
            "code": "source_resource_not_found",
            "error": "source resource not found",
        }

        # Provider-specific validation is unchanged: a Claude key is not a
        # Codex resource, and a Codex key is not a Claude one.
        later = quote(rows[-1]["key"], safe="")
        status, payload = _get(server, f"/api/source/codex/block/{later}")
        assert status == 404
        assert payload["code"] == "source_resource_not_found"
        status, payload = _get(server, "/api/source/claude/block/block%3Acodex")
        assert status == 404
        assert payload["code"] == "source_resource_not_found"

        # A published row stays the authority when the current panel was
        # rebuilt without its block (the bundle is retained across a failed
        # source build): its key still serves its own block.
        rebuilt = dataclasses.replace(snap, blocks_panel=[
            r for r in snap.blocks_panel if r.start_at == rows[0]["start_at"]
        ])
        # `_SnapshotRef` holds its own stamped copy, so install a new one.
        ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](rebuilt)
        assert [r.start_at for r in (
            ns["DashboardHTTPHandler"].snapshot_ref.get().blocks_panel
        )] == [rows[0]["start_at"]]
        detail = _served(rows[-1])
        assert detail["entries_count"] == 2
    finally:
        _close(server, thread)


def _utc(day, hour, minute=0):
    return dt.datetime(2026, 7, day, hour, minute, tzinfo=UTC)


def _keyed_block_answers(server, row):
    """``(status, body)`` of `/api/block` and of the qualified route for the
    listed ``row``; the qualified detail is reduced to the fields `/api/block`
    has, which carries one more, the panel label."""
    from urllib.parse import quote

    key, start = quote(row["key"], safe=""), quote(row["start_at"], safe="")
    status, legacy = _get(server, f"/api/block/{start}?key={key}")
    qualified_status, qualified = _get(
        server, f"/api/source/claude/block/{key}")
    if qualified_status == 200:
        detail = qualified["data"]
        assert (detail.pop("detail_kind"), detail.pop("key")) == (
            "claude_block", row["key"])
        qualified = {**detail, "label": legacy.get("label")}
    return [(status, legacy), (qualified_status, qualified)]


_STALE_BLOCK_ANSWERS = [
    (409, {"code": "block_stale",
           "error": "block no longer matches its listing"}),
    (409, {"code": "source_resource_stale",
           "error": "source resource no longer matches its listing"}),
]


def _delete_block_entries(ns, moments):
    with ns["_cctally_core"].establish_authority("process"):
        cache = ns["_cctally_cache"].open_cache_db()
        cache.executemany(
            "DELETE FROM session_entries WHERE timestamp_utc = ?",
            [(moment.isoformat(),) for moment in moments])
        cache.commit()
        cache.close()


def _conflicting(first):
    """Raw-only resets at ``first`` (two readings), +4h (three), +8h (two)."""
    return ([first] * 2 + [first + dt.timedelta(hours=4)] * 3
            + [first + dt.timedelta(hours=8)] * 2)


@pytest.mark.parametrize(("entries", "first_reset", "week_tz", "listed"), [
    ((_utc(14, 11, 40), _utc(14, 19)), _utc(14, 12, 20), UTC,
     ["2026-07-14T15:20:00+00:00", "2026-07-14T07:20:00+00:00"]),
])
def test_claude_block_details_regroup_a_block_selected_from_conflicting_resets(
    monkeypatch, tmp_path, entries, first_reset, week_tz, listed,
):
    """#1153 review P1-1 (accuracy): conflicting raw-only 5h resets (two
    readings, then three 4h later, then two 4h after that) are resolved by a
    weighted non-overlap selection that is not local. Over the panel's week
    it keeps the first and last, so the panel lists the block before the
    first reset, holding the entry 40 minutes before it; over only that
    block widened by one block it saw the first two, kept the middle one,
    regrouped the entry into another block and answered 404 for the listed
    block on both `/api/block` and the qualified route. A block the current
    panel lists is regrouped with the panel's own anchors. Once its entries
    are gone, a click on the row says the listing changed (#1168), never
    that the block does not exist."""
    from urllib.parse import quote

    ns = load_script()
    server, thread, _snap, rows = _boot_claude_blocks(
        ns, tmp_path, monkeypatch,
        entry_times=entries, unpublished=None,
        raw_resets=_conflicting(first_reset),
        with_current_week=True, week_tz=week_tz,
    )
    try:
        assert [row["start_at"] for row in rows] == listed, (
            "precondition: the panel kept the first and last anchors"
        )
        for row in rows:
            status, payload = _get(
                server, f"/api/source/claude/block/{quote(row['key'], safe='')}",
            )
            assert status == 200, (row["start_at"], payload)
            assert payload["data"]["entries_count"] == 1
            status, legacy = _get(
                server, f"/api/block/{quote(row['start_at'], safe='')}",
            )
            assert status == 200, (row["start_at"], legacy)
            assert legacy["entries_count"] == 1
            assert _keyed_block_answers(server, row) == [(200, legacy)] * 2
        _delete_block_entries(ns, entries)
        for row in rows:
            assert _keyed_block_answers(server, row) == _STALE_BLOCK_ANSWERS
    finally:
        _close(server, thread)


def _entry_cost(moment):
    """A stored cost no other seeded entry of the same day has, so a total
    names the entries it was summed from."""
    return (moment.hour * 60 + moment.minute) / 1000


def _seed_block_store(ns, readings, entry_times):
    """Commit ``readings`` (``(captured_at, week_start, reset)``, raw-only as
    in `_boot_claude_blocks`) and Claude entries to the stores."""
    core = ns["_cctally_core"]
    with core.establish_authority("process"):
        stats = core.open_db()
        for captured, week, reset in readings:
            stats.execute(
                "INSERT INTO weekly_usage_snapshots (week_start_date,"
                " week_end_date, captured_at_utc, week_start_at, week_end_at,"
                " weekly_percent, five_hour_percent, five_hour_resets_at,"
                " five_hour_window_key, payload_json) VALUES"
                " (?, ?, ?, ?, ?, 10.0, NULL, ?, ?, '{}')",
                (week.date().isoformat(),
                 (week + dt.timedelta(days=7)).date().isoformat(),
                 captured.isoformat(), week.isoformat(),
                 (week + dt.timedelta(days=7)).isoformat(), reset.isoformat(),
                 ns["_canonical_5h_window_key"](int(reset.timestamp()))))
        stats.commit()
        stats.close()
        cache = ns["_cctally_cache"].open_cache_db()
        path = "/private/projects/blocks/session-1168.jsonl"
        cache.execute(
            "INSERT OR IGNORE INTO session_files (path, size_bytes, mtime_ns,"
            " last_byte_offset, last_ingested_at, session_id, project_path)"
            " VALUES (?, 0, 0, 0, ?, 'session-1168', '/private/projects/blocks')",
            (path, _BLOCKS_NOW.isoformat()))
        for moment in entry_times:
            cache.execute(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, input_tokens, output_tokens,"
                " cache_create_tokens, cache_read_tokens, usage_extra_json,"
                " cost_usd_raw) VALUES (?, ?, ?, 'claude-sonnet-4-5',"
                " 1000, 200, 0, 0, '{}', ?)",
                (path, int(moment.timestamp()), moment.isoformat(),
                 _entry_cost(moment)))
        cache.commit()
        cache.close()


def _retained_block_world(ns, tmp_path, monkeypatch, *, entries, before, after,
                          rolled_over, failed_build=False):
    """Two real builds: the first publishes the Claude blocks of ``entries``
    grouped under the ``before`` resets; the second runs after the ``after``
    resets were recorded (in the next week when ``rolled_over``) while
    another process holds the cache writer lock, or its source build raises
    (``failed_build``), so its Blocks panel is current and its Claude source
    is the first build's, retained."""
    import fcntl
    import sys

    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    week = _utc(13, 0)
    readings = [(_BLOCKS_NOW - dt.timedelta(hours=1, minutes=n), week, reset)
                for n, reset in enumerate(before)]
    _seed_block_store(ns, readings, entries)
    first = ns["_tui_build_snapshot"](
        now_utc=_BLOCKS_NOW, skip_sync=True, precompute_envelope=True)
    later_week = _utc(20, 0) if rolled_over else week
    now = _utc(20, 12) if rolled_over else _BLOCKS_NOW + dt.timedelta(hours=1)
    _seed_block_store(
        ns, [(now - dt.timedelta(minutes=n + 1), later_week, reset)
             for n, reset in enumerate(after)], ())

    def failing(**_kwargs):
        raise RuntimeError("1168 source build failure")

    with ns["CACHE_LOCK_PATH"].open("a+") as lock, monkeypatch.context() as patch:
        if failed_build:
            patch.setattr(sys.modules["_cctally_tui"],
                          "_tui_build_source_bundle", failing)
        else:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        second = ns["_tui_build_snapshot"](
            now_utc=now, skip_sync=failed_build, precompute_envelope=True)
    claude = second.source_bundle.sources["claude"]
    assert "claude" in second.retained_providers
    assert claude.data is first.source_bundle.sources["claude"].data
    monkeypatch.setenv("CCTALLY_AS_OF", now.isoformat())
    server, thread = _boot_snapshot(ns, second)
    return server, thread, second, list(claude.data["quota"]["blocks"])


@pytest.mark.parametrize(
    ("entries", "before", "after", "rolled_over", "failed_build", "published",
     "panel", "bare"), [
        # The published week chose the first and last of three conflicting
        # resets; the panel has moved to the next week. A bare start is still
        # looked up in the readings around it, which have no such block.
        ((_utc(14, 11, 40), _utc(14, 19)), _conflicting(_utc(14, 12, 20)),
         [_utc(20, 15)], True, False,
         {_utc(14, 15, 20): [_utc(14, 19)], _utc(14, 7, 20): [_utc(14, 11, 40)]},
         {}, {_utc(14, 7, 20): None}),
        # Later readings outweigh the published anchor: today's evidence no
        # longer has a block starting there.
        ((_utc(14, 11, 40),), [_utc(14, 12, 20)], [_utc(14, 14, 20)] * 3,
         False, True,
         {_utc(14, 7, 20): [_utc(14, 11, 40)]},
         {_utc(14, 9, 20): [_utc(14, 11, 40)]}, {}),
        # Both listings show 12:00, but a later reading gave the second entry
        # to a window of its own.
        ((_utc(14, 12, 10), _utc(14, 14, 30)), [_utc(15, 15)],
         [_utc(14, 18)], False, False,
         {_utc(14, 12): [_utc(14, 12, 10), _utc(14, 14, 30)]},
         {_utc(14, 13): [_utc(14, 14, 30)], _utc(14, 12): [_utc(14, 12, 10)]},
         {}),
        # The same after a rollover: a saved link to 12:00 keeps the lookup's
        # answer although a retained listing shows that start.
        ((_utc(14, 12, 10), _utc(14, 14, 30)), [_utc(15, 15)],
         [_utc(20, 15), _utc(14, 18)], True, False,
         {_utc(14, 12): [_utc(14, 12, 10), _utc(14, 14, 30)]},
         {}, {_utc(14, 12): [_utc(14, 12, 10)]}),
    ], ids=("rolled-over", "regrouped-failed-build", "shared-start",
            "shared-start-rolled-over"))
def test_1168_a_retained_claude_block_opens_as_it_was_published(
    monkeypatch, tmp_path, entries, before, after, rolled_over, failed_build,
    published, panel, bare,
):
    """#1168 (accuracy): the All view kept showing a retained Claude listing
    while its rows' details were regrouped from today's readings, so opening
    a listed block answered "Block not found" or another block's cost and
    entries. A current row, a deep link and an alert open as before."""
    from urllib.parse import quote

    def facts(payload):
        return (payload["start_at"], payload["end_at"], payload["anchor"],
                pytest.approx(payload["cost_usd"], abs=1e-9))

    def assert_block(answer, moments, listed=None):
        status, payload = answer
        assert status == 200, payload
        assert [s["t"] for s in payload["samples"]] == [
            moment.isoformat() for moment in moments]
        assert payload["cost_usd"] == pytest.approx(
            sum(map(_entry_cost, moments)), abs=1e-9)
        if listed is not None:
            assert facts(payload) == facts(listed)

    ns = load_script()
    server, thread, snap, rows = _retained_block_world(
        ns, tmp_path, monkeypatch, entries=entries, before=before,
        after=after, rolled_over=rolled_over, failed_build=failed_build)
    try:
        assert [row["start_at"] for row in rows] == [
            start.isoformat() for start in published]
        assert [row.start_at for row in snap.blocks_panel] == [
            start.isoformat() for start in panel]
        for row, moments in zip(rows, published.values()):
            for answer in _keyed_block_answers(server, row):
                assert_block(answer, moments, row)
        # The current panel's own rows open as the panel shows them.
        for row, moments in zip(snap.blocks_panel, panel.values()):
            assert_block(
                _get(server, f"/api/block/{quote(row.start_at, safe='')}"),
                moments, dataclasses.asdict(row))
        for start, moments in bare.items():
            answer = _get(
                server, f"/api/block/{quote(start.isoformat(), safe='')}")
            if moments is None:
                assert answer == (404, {"error": "block not found"})
            else:
                assert_block(answer, moments)
    finally:
        _close(server, thread)


def test_1168_a_retained_claude_block_that_changed_says_so(
    monkeypatch, tmp_path,
):
    """#1168 (accuracy): a listed row whose entries changed after it was
    published opened with a cost the row does not show, or answered that the
    block does not exist. Only a block published as active may have grown."""
    from urllib.parse import quote

    ns = load_script()
    closed = [_utc(14, 12, 10), _utc(14, 14, 30)]
    active = [_utc(15, 10, 30), _utc(15, 11)]
    server, thread, snap, rows = _retained_block_world(
        ns, tmp_path, monkeypatch, entries=(*closed, *active),
        before=[_utc(15, 15)], after=[_utc(14, 18)], rolled_over=False)

    def counts(row):
        return [(status, body.get("entries_count"))
                for status, body in _keyed_block_answers(server, row)]

    try:
        assert [(r["start_at"], r["is_active"]) for r in rows] == [
            ("2026-07-15T10:00:00+00:00", True),
            ("2026-07-14T12:00:00+00:00", False)]
        active_row, closed_row = rows
        # The panel shows the active row unchanged; it is retained all the
        # same, so it is checked like any other.
        assert snap.blocks_panel[0].cost_usd == active_row["cost_usd"]

        # A key names one row: neither another start nor an unknown key
        # falls back to the block at the start.
        start = quote(closed_row["start_at"], safe="")
        for key in (quote(active_row["key"], safe=""), "unknown"):
            assert _get(server, f"/api/block/{start}?key={key}") \
                == _STALE_BLOCK_ANSWERS[0]
        assert _get(server, "/api/source/claude/block/unknown") == (
            404, {"code": "source_resource_not_found",
                  "error": "source resource not found"})
        assert _get(server, f"/api/block/{start}?key=")[0] == 200

        added = [_utc(14, 13), _utc(15, 11, 40)]
        _seed_block_store(ns, (), added)
        assert counts(active_row) == [(200, 3)] * 2
        assert _keyed_block_answers(server, closed_row) == _STALE_BLOCK_ANSWERS
        _delete_block_entries(ns, added)
        assert counts(active_row) == counts(closed_row) == [(200, 2)] * 2

        for lost in ((closed[1], active[1]), (closed[0], active[0])):
            _delete_block_entries(ns, lost)
            for row in rows:
                assert _keyed_block_answers(server, row) \
                    == _STALE_BLOCK_ANSWERS
        assert _get(server, f"/api/block/{start}") == (
            404, {"error": "block not found"})
    finally:
        _close(server, thread)


def test_1168_two_retained_rows_with_one_key_say_so(monkeypatch, tmp_path):
    """#1168 (accuracy): a credit can end a window minutes before the next
    one begins, so two rows of one listing share a start and with it their
    key. Opening either then showed the first one's cost."""
    ns = load_script()
    server, thread, snap, rows = _boot_claude_blocks(ns, tmp_path, monkeypatch)
    row = rows[0]
    bundle = snap.source_bundle
    claude = bundle.sources["claude"]
    twin = {**row, "end_at": "2026-07-15T02:10:00+00:00", "cost_usd": 0.0}
    try:
        for blocks, status in (((row,), 200), ((row, twin), 409)):
            ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](
                dataclasses.replace(
                    snap, retained_providers=frozenset({"claude"}),
                    source_bundle=dataclasses.replace(bundle, sources={
                        **bundle.sources, "claude": dataclasses.replace(
                            claude, data={**claude.data,
                                          "quota": {"blocks": blocks}}),
                    })))
            assert [answer[0] for answer in _keyed_block_answers(
                server, row)] == [status] * 2
    finally:
        _close(server, thread)


@pytest.mark.parametrize(("source", "resource", "key"), [("claude", "block", "block:claude"), ("codex", "block", "block:codex")])
def test_source_routes_return_provider_native_detail_not_published_summary_row(
    monkeypatch, tmp_path, source, resource, key,
):
    ns = load_script()
    dashboard = __import__("sys").modules["_cctally_dashboard"]
    server, thread = _boot(ns, tmp_path, monkeypatch)
    calls = []

    def _detail_builder(*, snapshot, source, resource, key):
        if not key.endswith(source):
            raise dashboard.SourceResourceNotFound()
        calls.append((snapshot, source, resource, key))
        return {
            "detail_kind": f"{source}_{resource}",
            "key": key,
            "provider_metric": 17,
        }

    monkeypatch.setattr(dashboard, "build_source_detail", _detail_builder)
    try:
        status, payload = _get(server, f"/api/source/{source}/{resource}/{key}")
        assert status == 200
        assert payload == {
            "source": source,
            "resource": resource,
            "data": {
                "detail_kind": f"{source}_{resource}",
                "key": key,
                "provider_metric": 17,
            },
        }
        assert len(calls) == 1
        assert calls[0][1:] == (source, resource, key)
        # The published summary row is deliberately not the response payload.
        assert "label" not in payload["data"]

        other_source = "claude" if source == "codex" else "codex"
        cross_status, cross_payload = _get(
            server, f"/api/source/{other_source}/{resource}/{key}",
        )
        assert cross_status == 404
        assert cross_payload == {
            "code": "source_resource_not_found",
            "error": "source resource not found",
        }
        assert len(calls) == 1
    finally:
        _close(server, thread)


def test_source_routes_do_not_ingest_or_parse_rollouts_on_detail_reads(
    monkeypatch, tmp_path,
):
    ns = load_script()
    dashboard = __import__("sys").modules["_cctally_dashboard"]
    server, thread = _boot(ns, tmp_path, monkeypatch)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("source detail read attempted ingest or rollout parsing")

    cache = __import__("sys").modules["_cctally_cache"]
    monkeypatch.setattr(dashboard, "sync_cache", _forbidden)
    monkeypatch.setattr(cache, "sync_codex_cache", _forbidden)
    monkeypatch.setattr(dashboard.pathlib.Path, "rglob", _forbidden)
    try:
        status, payload = _get(server, "/api/source/codex/session/session%3Acodex")
        # #769 S6 / #781: the session detail is now served from the published
        # row, so this key resolves rather than falling through the year-long
        # relational read to a 404. The 404 was incidental to the synthetic
        # fixture — a published row carrying no accounting fields — and never
        # what this case is about. The three `_forbidden` patches above are,
        # and they still hold: the request performed no ingest and parsed no
        # rollout, only more decisively than before, because the route opened
        # no store at all.
        assert status == 200
        assert payload["data"]["detail_kind"] == "codex_session"
        assert payload["data"]["key"] == "session:codex"
        assert payload["data"]["cost_usd"] is None
    finally:
        _close(server, thread)


def test_codex_source_routes_bound_real_relational_reads_over_retained_history(
    monkeypatch, tmp_path,
):
    ns = load_script()
    dashboard = __import__("sys").modules["_cctally_dashboard"]
    cache_module = __import__("sys").modules["_cctally_cache"]
    analytics = __import__("sys").modules["_cctally_source_analytics"]
    quota = __import__("sys").modules["_cctally_quota"]
    server, thread, codex, roots = _boot_real_codex(ns, tmp_path, monkeypatch)
    session_rows = codex.data["sessions"]["rows"]
    project_row = codex.data["projects"]["rows"][0]
    block_row = codex.data["quota"]["blocks"][0]
    seeded = _seed_retained_route_history(
        ns, now=dt.datetime(2026, 7, 16, 18, tzinfo=UTC), block_key=block_row["key"],
    )

    cache_sql = []
    stats_sql = []
    qualified_calls = []
    scoped_calls = []
    quota_calls = []
    # #787 / #861: the detail routes read through query sessions (the
    # counted cache session and the held stats session), not the owner
    # openers, so those are what the trace wraps.
    original_open_cache = dashboard.open_cache_query_counted
    original_open_stats = dashboard._query_held
    original_qualified = analytics.load_qualified_codex_entries
    original_scoped = analytics.load_codex_project_scoped_entries
    original_quota = quota.load_codex_quota_observations

    def _traced_open_cache(**kwargs):
        conn = original_open_cache(**kwargs)
        conn.set_trace_callback(cache_sql.append)
        return conn

    def _traced_open_stats(primary, **kwargs):
        conn = original_open_stats(primary, **kwargs)
        conn.set_trace_callback(
            stats_sql.append if primary == "stats" else cache_sql.append)
        return conn

    def _traced_qualified(start, end, *, speed, sync=True, group="git-root", cache_conn=None):
        result = original_qualified(
            start, end, speed=speed, sync=sync, group=group, cache_conn=cache_conn,
        )
        qualified_calls.append({
            "start": start, "end": end, "sync": sync,
            "shared_connection": cache_conn is not None, "rows": len(result),
        })
        return result

    def _traced_scoped(start, end, *, speed, matches_project_key,
                       cache_conn=None, group="git-root", root_scope=None):
        result = original_scoped(
            start, end, speed=speed, matches_project_key=matches_project_key,
            cache_conn=cache_conn, group=group, root_scope=root_scope,
        )
        scoped_calls.append({
            "start": start, "end": end,
            "shared_connection": cache_conn is not None, "rows": len(result),
        })
        return result

    def _traced_quota(**kwargs):
        result = original_quota(**kwargs)
        quota_calls.append({
            name: value for name, value in kwargs.items() if name != "cache_conn"
        } | {
            "shared_connection": kwargs.get("cache_conn") is not None,
            "rows": len(result),
        })
        return result

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("source detail route attempted ingest or rollout parsing")

    monkeypatch.setattr(dashboard, "open_cache_query_counted",
                        _traced_open_cache)
    monkeypatch.setattr(dashboard, "_query_held", _traced_open_stats)
    monkeypatch.setattr(analytics, "load_qualified_codex_entries", _traced_qualified)
    monkeypatch.setattr(
        analytics, "load_codex_project_scoped_entries", _traced_scoped)
    monkeypatch.setattr(quota, "load_codex_quota_observations", _traced_quota)
    monkeypatch.setattr(dashboard, "sync_cache", _forbidden)
    monkeypatch.setattr(cache_module, "sync_codex_cache", _forbidden)
    monkeypatch.setattr(pathlib.Path, "rglob", _forbidden)

    try:
        assert len(session_rows) == 2
        assert len({row["key"] for row in session_rows}) == 2
        session_details = []
        for row in session_rows:
            status, payload = _get(server, f"/api/source/codex/session/{row['key']}")
            assert status == 200
            assert payload["data"]["detail_kind"] == "codex_session"
            assert payload["data"]["total_tokens"] > 0
            session_details.append(payload["data"])
        assert {detail["key"] for detail in session_details} == {
            row["key"] for row in session_rows
        }

        status, payload = _get(
            server, f"/api/source/codex/project/{project_row['key']}",
        )
        assert status == 200
        project = payload["data"]
        assert project["detail_kind"] == "codex_project"
        assert 0 < len(project["sessions"]) < 100

        status, payload = _get(
            server, f"/api/source/codex/block/{block_row['key']}",
        )
        assert status == 200
        block = payload["data"]
        assert block["detail_kind"] == "codex_block"
        assert 0 < len(block["observations"]) <= 250
        assert "2026-07-14T16:04:00+00:00" in {
            item["captured_at"] for item in block["observations"]
        }

        # #769 S6 / #781: the two collision-safe SESSION requests perform NO
        # relational accounting load at all — they are served from the
        # published row. #769 S9 / #815 then split the remaining two: the
        # BLOCK route never read the qualified accounting it loaded, so only
        # the PROJECT request performs one, and only the BLOCK request loads
        # quota observations. This case is a route-level smoke test beside the
        # focused materialisation assertions in
        # `tests/test_codex_detail_bounded_reads.py`.
        assert qualified_calls == [], (
            "no detail route performs the unscoped year-long qualified read "
            f"any more; got {qualified_calls}"
        )
        assert len(scoped_calls) == 1
        for call in scoped_calls:
            assert call["shared_connection"] is True
            assert call["end"] - call["start"] == dt.timedelta(
                days=365, microseconds=1,
            )
            assert call["rows"] < 100

        # The quota read is the requested block's own snap-equivalent physical
        # group. The 35-day predicate and the thousand-row cap are gone,
        # because the group is now the bound: that cap was on CARDINALITY
        # rather than on the answer, so it could drop members of the very
        # window the request named.
        assert len(quota_calls) == 1
        for call in quota_calls:
            assert call["shared_connection"] is True
            assert "captured_at_or_after" not in call
            assert "max_rows" not in call
            assert call["physical_groups"]
            assert call["active_at"] == dt.datetime(2026, 7, 16, 18, tzinfo=UTC)
            assert call["source_root_keys"]

        normalized_cache_sql = [" ".join(statement.split()) for statement in cache_sql]
        accounting_queries = [
            statement for statement in normalized_cache_sql
            if statement.startswith("SELECT entries.timestamp_utc")
            and "FROM codex_session_entries AS entries" in statement
        ]
        # #769 S9 / #815: the project route seeks ONE cache identity per
        # statement instead of reading the year, so it issues one query per
        # surviving identity rather than a single unscoped read. Every one of
        # them names a seeking index and stays inside the window.
        #
        # AN EXACT COUNT, not merely "some". The number is deterministic for
        # this fixture — the requested project resolves to one conversation
        # identity and one aliased path identity, so two shards — and a bare
        # truthiness check would pass a regression that issued one statement
        # per row in the corpus, which is precisely the unbounded shape this
        # case exists to refuse.
        assert len(accounting_queries) == 2, accounting_queries
        assert all(
            "INDEXED BY idx_codex_entries_conversation" in sql
            or "INDEXED BY idx_codex_entries_root_path" in sql
            for sql in accounting_queries
        ), accounting_queries
        # The trace callback inlines bound parameters, so each predicate is
        # matched without its placeholder.
        assert all(
            "entries.conversation_key = " in sql
            or "entries.source_path = " in sql
            for sql in accounting_queries
        ), accounting_queries
        assert all("entries.timestamp_utc >=" in sql and "entries.timestamp_utc <" in sql
                   for sql in accounting_queries)
        # EVERY non-PRAGMA statement over the relation, not only the ones
        # already carrying the loader's `source_root_key IS NOT NULL` clause.
        # Filtering on a clause that only the intended statements contain makes
        # any OTHER unbounded read of this table invisible to the bound below —
        # the loader's root-scoped operator-attribution overlay and the
        # adoption pass both read it through different shapes. The route
        # currently issues exactly one such statement; the filter is wide so
        # that a second one has to satisfy the assertions rather than escape
        # them.
        quota_queries = [
            statement for statement in normalized_cache_sql
            if "quota_window_snapshots" in statement
            and not statement.upper().startswith("PRAGMA")
        ]
        # #1071: the block detail first discovers the root's stored key
        # spellings (a Spark block's rows sit under two keys). That read is a
        # loose index scan, ONE statement per root whatever the key count
        # (this fixture holds 5,000 keys), forced onto the physical-group index
        # so it can never walk the root's rows; its plan is pinned in
        # tests/test_codex_quota_group_filter.py. It is counted on its own and
        # every other statement still has to satisfy the bounds below.
        discovery = [sql for sql in quota_queries if "MIN(logical_limit_key)" in sql]
        assert len(discovery) <= 1, discovery
        assert all(
            "INDEXED BY idx_qws_physical_group" in sql
            and "logical_limit_key >" in sql for sql in discovery
        ), discovery
        quota_queries = [sql for sql in quota_queries if sql not in discovery]
        # ONE SHARD PER GROUP, never a disjunction over all of them: a
        # multi-identity OR makes SQLite abandon the index and scan. The
        # snap-equivalent closure is bounded at nine tuples per input group.
        assert 1 <= len(quota_queries) <= 9, quota_queries
        assert all(
            "source_root_key IS NOT NULL" in sql for sql in quota_queries
        ), quota_queries
        assert all("unixepoch(captured_at_utc) >=" not in sql for sql in quota_queries)
        assert all("LIMIT 1000" not in sql for sql in quota_queries)
        # The trace callback inlines bound parameters, so the predicate is
        # matched without its placeholder.
        assert all("AND observed_slot=" in sql for sql in quota_queries), quota_queries

        normalized_stats_sql = [" ".join(statement.split()) for statement in stats_sql]
        block_queries = [
            statement for statement in normalized_stats_sql
            if "FROM quota_window_blocks WHERE source='codex'" in statement
        ]
        assert len(block_queries) == 1
        assert "LIMIT 250" in block_queries[0]

        public = json.dumps(session_details + [project, block])
        for root in roots:
            assert str(root) not in public
        for private_value in seeded["private_values"]:
            assert private_value not in public
    finally:
        _close(server, thread)


@pytest.mark.parametrize("path", ["/api/source/codex/session/%ZZ"])
def test_source_routes_reject_invalid_owners_resources_and_percent_encoding(monkeypatch, tmp_path, path):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, payload = _get(server, path)
        assert status == 400
        assert payload["code"] == "source_capability_unavailable"
        assert payload["error"] == "source capability unavailable"
    finally:
        _close(server, thread)


def test_source_route_logs_private_detail_without_returning_it(monkeypatch, tmp_path):
    ns = load_script()
    dashboard = __import__("sys").modules["_cctally_dashboard"]
    server, thread = _boot(ns, tmp_path, monkeypatch)
    logged = []
    canary = "/private/root source-fingerprint logical-limit native-conversation-id"

    def _boom(*_args, **_kwargs):
        raise RuntimeError(canary)

    def _log_error(self, fmt, *args):
        logged.append(fmt % args)

    monkeypatch.setattr(dashboard, "build_source_detail", _boom)
    monkeypatch.setattr(dashboard.DashboardHTTPHandler, "log_error", _log_error)
    try:
        status, payload = _get(server, "/api/source/codex/session/session%3Acodex")
        assert status == 400
        assert payload == {
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
        }
        assert canary not in json.dumps(payload)
        assert any(canary in item for item in logged)
    finally:
        _close(server, thread)


def test_a_refused_projection_read_answers_503_with_its_remedy(monkeypatch, tmp_path):
    """#496 S5b. `QuotaProjectionIncomplete` is a RETRY signal over a VALID
    index, and both routes that can meet it reported a server fault instead —
    this one as a 400 "source capability unavailable" — while the message
    naming `cctally cache-sync` reached the server log only.

    The injection is at the REAL seam. An earlier form monkeypatched
    `build_source_detail` wholesale, which proves the handler branch but not
    that the route can meet the real signal: the gate lives inside
    `_build_codex_block_detail`, several frames below that patch, so a route
    that never reached the gate would have satisfied it just as well. Patching
    `assert_projection_readable` is the same seam the milestones sibling uses,
    so both tests exercise the path a real incomplete projection takes.
    """
    ns = load_script()
    import _cctally_quota

    server, thread = _boot(ns, tmp_path, monkeypatch)

    def _refuse(*_args, **_kwargs):
        raise _cctally_quota.QuotaProjectionIncomplete(
            "the published quota projection is incomplete; "
            + _cctally_quota.QUOTA_PROJECTION_REMEDY
        )

    # The detail builder imports this by name at call time, so patching the
    # attribute on its home module is what the handler resolves.
    monkeypatch.setattr(
        _cctally_quota, "assert_projection_readable", _refuse)
    try:
        status, payload = _get(server, "/api/source/codex/block/block%3Acodex")
        assert status == 503
        assert payload == {
            "code": "quota_projection_incomplete",
            "error": "quota view reconciling",
            "action": "cctally cache-sync",
        }
    finally:
        _close(server, thread)


def _reaped_pid() -> int:
    """A PID that names no process: a child that has exited and been reaped."""
    import subprocess
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


@pytest.mark.parametrize(("reason", "owner_resolved"), [("recovery_pending", True)])
def test_source_session_route_answers_a_pending_cache_with_a_retryable_503(
        monkeypatch, tmp_path, reason, owner_resolved):
    """#787 / #861 spec 5.11 ("detail routes never turn unavailability into
    not found"), Task C acceptance P3's source twin: a Claude session key the
    published bundle does not list resolves through a cache read, and a store
    that cannot be read now refuses it. Detects a route that reports the
    unreadable store as "source resource not found" (404, which the modal
    renders as a permanent miss) instead of the retryable 503 with
    ``Retry-After`` the block route sends, and one that never hands an
    owner-resolved state (a pending recovery, a schema behind) to its owner,
    so nothing resolves it on a `--no-sync` dashboard."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    core = ns["_cctally_core"]
    db = __import__("sys").modules["_cctally_db"]
    heard: list = []
    monkeypatch.setattr(core, "_OWNER_ATTENTION_COALESCE_S", 0.0)
    monkeypatch.setattr(core, "_OWNER_ATTENTION_CALLBACKS", [
        lambda store, r: heard.append((store, r.readable, r.reason))])
    cache_path = pathlib.Path(core.CACHE_DB_PATH)
    claim = None
    if reason == "recovery_pending":
        # A dead owner's marker (R32-1): the owner recovers it; a live
        # owner's is maintenance instead.
        claim = db._repair_marker_path(cache_path)
        claim.write_text(json.dumps({
            "version": db._REPAIR_OWNER_VERSION, "pid": _reaped_pid(),
            "process_start": "proc:1", "claim_id": "test-dead"}))
    elif reason == "live_repair":
        claim, why = db._claim_repair_marker(cache_path)
        assert claim is not None, why
    else:
        dashboard = __import__("sys").modules["_cctally_dashboard"]

        def refused(**_k):
            raise core.StoreUnavailable(f"cache.db is not readable ({reason})",
                                        store="cache", reason=reason)

        monkeypatch.setattr(dashboard, "open_cache_query_counted", refused)
    import http.client
    try:
        conn = http.client.HTTPConnection(
            "127.0.0.1", server.server_address[1],
            timeout=PRESENCE_BACKSTOP_SECONDS)
        try:
            conn.request("GET", "/api/source/claude/session/session:claude")
            response = conn.getresponse()
            status, body = response.status, json.loads(response.read())
            retry_after = response.getheader("Retry-After")
        finally:
            conn.close()
    finally:
        if reason == "live_repair":
            db._release_repair_marker(cache_path, claim)
        elif claim is not None:
            claim.unlink(missing_ok=True)
        _close(server, thread)
    assert status == 503, (status, body)
    assert body == {"error": "source detail unavailable"}, body
    assert retry_after == "1"
    assert (("cache", False, reason) in heard) is owner_resolved, heard
