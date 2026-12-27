"""Source-safe dashboard share backend contract for #294 S4."""
from __future__ import annotations

import datetime as dt
import http.client
import json
import socketserver
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from _lib_dashboard_sources import (
    SOURCE_SCHEMA_VERSION,
    CapabilityRecord,
    SourceDashboardBundle,
    SourceDashboardState,
    SourceDashboardWarning,
    compose_all_state,
)
import _store_snapshot
from conftest import load_script, redirect_paths

from tests._support_http import PRESENCE_BACKSTOP_SECONDS, start, stop


def _installed_digest_version() -> int:
    """The installed `_SHARE_DATA_DIGEST_VERSION` (#862 §4.2 item 3): every
    landing part that redefines the digest bumps it, so a recipe stamped
    "current" reads it rather than pinning a number."""
    import importlib
    return importlib.import_module(
        "_cctally_dashboard_share")._SHARE_DATA_DIGEST_VERSION


UTC = dt.timezone.utc


def _quota_history(*, status, projected=82.5, current=61.0, now=None, stale_after=3600):
    """One Codex weekly quota history row with an explicit forecast status."""
    return {
        "key": "quota:codex:weekly",
        "source": "codex",
        "label": "Weekly limit",
        "observed_slot": "primary",
        "window_minutes": 10_080,
        "current_percent": current,
        "captured_at": (now or dt.datetime(2026, 7, 16, tzinfo=UTC)).isoformat(),
        "freshness": "stale" if status == "stale" else "fresh",
        "stale_after_seconds": stale_after,
        "forecast": {
            "status": status,
            "current_percent": current,
            "rate_percent_per_hour": 0.5,
            "projected_percent": projected,
            "resets_at": (
                (now or dt.datetime(2026, 7, 16, tzinfo=UTC)) + dt.timedelta(days=2)
            ).isoformat(),
            "remaining_seconds": 172_800,
            "sample_count": 6,
            "sample_span_seconds": 7_200,
            "confidence": "high",
        },
    }


def _state(source, now, *, total_cost, daily_label=None, quota_histories=(),
           budget=None):
    return SourceDashboardState(
        source=source,
        availability="ok",
        freshness="fresh",
        warnings=(),
        data_version=f"{source}-v1",
        last_success_at=now,
        capabilities={"sessions": CapabilityRecord("supported", "inclusive-input-tokens")},
        data={
            "hero": {"cost_usd": total_cost, "total_tokens": 1200},
            "sessions": {
                "total_sessions": 1,
                "total_cost_usd": total_cost,
                "total_tokens": 1200,
                "rows": ({
                    "key": f"session:{source}", "label": f"{source.title()} session",
                    "cost_usd": total_cost, "total_tokens": 1200,
                    "last_activity": now.isoformat(),
                },),
            },
            "projects": {
                "total_cost_usd": total_cost,
                "total_tokens": 1200,
                "rows": ({
                    "key": f"project:{source}", "label": f"{source.title()} project",
                    "cost_usd": total_cost, "total_tokens": 1200,
                },),
            },
            "periods": {
                "daily": {
                    "total_cost_usd": total_cost,
                    "total_tokens": 1200,
                    "rows": ({
                        "label": daily_label or f"{source.title()} current day",
                        "cost_usd": total_cost,
                        "total_tokens": 1200,
                    },),
                },
                "monthly": {
                    "total_cost_usd": total_cost,
                    "total_tokens": 1200,
                    "display_tz": "UTC",
                    "rows": ({
                        "label": "2026-07", "cost_usd": total_cost,
                        "total_tokens": 1200,
                    },),
                },
                "weekly": {
                    "total_cost_usd": total_cost,
                    "total_tokens": 1200,
                    "display_tz": "UTC",
                    "rows": ({
                        "label": "2026-07-13", "cost_usd": total_cost,
                        "total_tokens": 1200,
                    },),
                },
            },
            "quota": {
                "blocks": (), "histories": tuple(quota_histories), "milestones": (),
            },
            **({"budget": budget} if budget is not None else {}),
        },
    )


def _boot(ns, tmp_path, monkeypatch):
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    # #787 / #861: the dashboard's startup owner creates its stores before
    # any route serves; a share request no longer creates one.
    core = ns["_cctally_core"]
    with core.establish_authority("process"):
        _store_snapshot.create_empty_stores("stats", "cache")
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    claude = _state("claude", now, total_cost=1.0)
    codex = _state("codex", now, total_cost=2.0)
    snap = ns["_empty_dashboard_snapshot"]()
    snap.source_bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex, "all": compose_all_state(claude, codex)},
    )
    handler = ns["DashboardHTTPHandler"]
    handler.snapshot_ref = ns["_SnapshotRef"](snap)
    handler.hub = ns["SSEHub"]()
    handler.sync_lock = threading.Lock()
    handler.run_sync_now = staticmethod(lambda: None)
    handler.run_sync_now_locked = staticmethod(lambda: None)
    handler.no_sync = True
    handler.display_tz_pref_override = None
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread = start(server)
    return server, thread


def _render(
    server, *, source_marker, panel="sessions", template_id="sessions-recap",
    options=None,
):
    payload = {
        "panel": panel,
        "template_id": template_id,
        "options": {"format": "md", "theme": "light", "reveal_projects": False},
    }
    if options:
        payload["options"].update(options)
    if source_marker is not None:
        payload["source"] = source_marker
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    try:
        conn.request(
            "POST", "/api/share/render", body=json.dumps(payload),
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
            },
        )
        response = conn.getresponse()
        body = json.loads(response.read())
        return response.status, body
    finally:
        conn.close()


def _request(server, method, path, payload=None):
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=PRESENCE_BACKSTOP_SECONDS)
    try:
        headers = {"Host": f"127.0.0.1:{port}"}
        body = None
        if payload is not None:
            body = json.dumps(payload)
            headers.update({
                "Origin": f"http://127.0.0.1:{port}",
                "Content-Type": "application/json",
            })
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read()) if response.length != 0 else None
    finally:
        conn.close()


def _sessions_recipe(source):
    return {
        "snapshot": {
            "panel": "sessions",
            "template_id": "sessions-recap",
            "source": source,
            "options": {
                "format": "html", "theme": "light",
                "reveal_projects": False, "no_branding": False,
                "show_chart": True, "show_table": True,
            },
            "data_digest_at_add": "sha256:outdated",
            "data_digest_version_at_add": _installed_digest_version(),
            "kernel_version": 1,
        },
    }


def _current_week_recipe(source, digest):
    return {
        "snapshot": {
            "panel": "current-week",
            "template_id": "current-week-recap",
            "source": source,
            "options": {
                "format": "html", "theme": "light",
                "reveal_projects": False, "no_branding": False,
                "show_chart": True, "show_table": True,
            },
            "data_digest_at_add": digest,
            "data_digest_version_at_add": _installed_digest_version(),
            "kernel_version": 1,
        },
    }


def _set_hero_freshness(ns, *, claude=None, codex=None):
    """Stale ONE provider's own current-cycle evidence.

    #556 S1 §4.7 makes the share note source-specific, so this writes each
    provider's own field rather than the shared `domain_freshness.hero` axis
    (which now means accounting resolvability): Claude's percent-observation
    label under `hero.current_week.freshness`, Codex's additive
    `hero.cycle_freshness`, which is omitted while fresh.
    """
    snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
    old_claude = snap.source_bundle.sources["claude"]
    old_codex = snap.source_bundle.sources["codex"]

    def changed(state, value):
        if value is None:
            return state
        data = dict(state.data)
        hero = dict(data["hero"])
        if state.source == "claude":
            current_week = dict(hero.get("current_week") or {})
            current_week["freshness"] = {
                "label": value, "age_seconds": 900,
                "captured_at": "2026-07-16T00:00:00Z",
            }
            hero["current_week"] = current_week
        elif value == "stale":
            hero["cycle_freshness"] = "stale"
        else:
            hero.pop("cycle_freshness", None)
        data["hero"] = hero
        return replace(state, data=data)

    new_claude = changed(old_claude, claude)
    new_codex = changed(old_codex, codex)
    snap.source_bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={
            "claude": new_claude,
            "codex": new_codex,
            "all": compose_all_state(new_claude, new_codex),
        },
    )
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
    return old_claude, old_codex, new_claude, new_codex


def test_source_share_defaults_omitted_source_to_legacy_claude_response(monkeypatch, tmp_path):
    ns = load_script()
    share_lib = ns["_share_load_lib"]()
    rendered = []
    original_render = share_lib.render

    def _capture_render(snap, **kwargs):
        rendered.append(snap)
        return original_render(snap, **kwargs)

    monkeypatch.setattr(share_lib, "render", _capture_render)
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, omitted = _render(server, source_marker=None)
        assert status == 200
        assert "source" not in omitted["snapshot"]
        assert rendered[-1].source == "claude"
        assert rendered[-1].source_label is None

        status, explicit = _render(server, source_marker="claude")
        assert status == 200
        assert explicit["snapshot"]["source"] == "claude"
        assert explicit["snapshot"]["data_digest"] != omitted["snapshot"]["data_digest"]
        assert rendered[-1].source == "claude"
        assert rendered[-1].source_label == "Claude"
    finally:
        stop(server, thread)


def test_source_share_uses_native_codex_snapshot_and_labeled_all_composition(monkeypatch, tmp_path):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        codex_status, codex = _render(server, source_marker="codex")
        assert codex_status == 200
        assert codex["snapshot"]["source"] == "codex"
        assert "Codex" in codex["body"]

        all_status, combined = _render(server, source_marker="all")
        assert all_status == 200
        assert combined["snapshot"]["source"] == "all"
        assert "Claude" in combined["body"]
        assert "Codex" in combined["body"]
        assert combined["snapshot"]["data_digest"] != codex["snapshot"]["data_digest"]
    finally:
        stop(server, thread)


def test_native_source_share_uses_the_requested_provider_panel_rows(monkeypatch, tmp_path):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, result = _render(
            server,
            source_marker="codex",
            panel="projects",
            template_id="projects-recap",
            options={"reveal_projects": True},
        )
        assert status == 200
        assert "Codex project" in result["body"]
        assert "Codex session" not in result["body"]
    finally:
        stop(server, thread)


def test_codex_current_week_share_uses_canonical_week_period_and_token_chrome(
    monkeypatch, tmp_path,
):
    ns = load_script()
    lib = ns["_share_load_lib"]()
    rendered = []
    original = lib.render

    def capture(snapshot, **kwargs):
        rendered.append(snapshot)
        return original(snapshot, **kwargs)

    monkeypatch.setattr(lib, "render", capture)
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, result = _render(
            server,
            source_marker="codex",
            panel="current-week",
            template_id="current-week-recap",
        )
        assert status == 200
        snapshot = rendered[-1]
        assert snapshot.source == "codex"
        assert snapshot.source_label == "Codex"
        assert snapshot.period.start == dt.datetime(2026, 7, 13, tzinfo=UTC)
        assert snapshot.period.end == dt.datetime(2026, 7, 16, tzinfo=UTC)
        assert (snapshot.period.end - snapshot.period.start) > dt.timedelta(days=1)
        assert [column.label for column in snapshot.columns] == ["Week", "Tokens", "$ Cost"]
        assert "Current data" not in result["body"]
    finally:
        stop(server, thread)


def test_current_week_hero_freshness_changes_disclosure_digest_and_composer_drift(
    monkeypatch, tmp_path,
):
    """RED for #400: weekly rows and provider data_version stay byte-identical
    while the panel-local hero freshness changes."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    note = "Codex current-week spend is based on stale provider-cycle evidence."
    try:
        fresh_by_format = {}
        for fmt in ("md", "html", "svg"):
            status, result = _render(
                server,
                source_marker="codex",
                panel="current-week",
                template_id="current-week-recap",
                options={"format": fmt},
            )
            assert status == 200
            assert note not in result["body"]
            assert "$2.00" in result["body"]
            fresh_by_format[fmt] = result

        assert len({
            result["snapshot"]["data_digest"]
            for result in fresh_by_format.values()
        }) == 1
        fresh_digest = fresh_by_format["md"]["snapshot"]["data_digest"]

        status, weekly_fresh = _render(
            server,
            source_marker="codex",
            panel="weekly",
            template_id="weekly-recap",
        )
        assert status == 200

        old_claude, old_codex, new_claude, new_codex = _set_hero_freshness(
            ns, codex="stale",
        )
        assert old_codex.data_version == new_codex.data_version == "codex-v1"
        assert old_codex.data["periods"]["weekly"] == new_codex.data["periods"]["weekly"]
        assert old_claude.data_version == new_claude.data_version == "claude-v1"

        stale_by_format = {}
        for fmt in ("md", "html", "svg"):
            status, result = _render(
                server,
                source_marker="codex",
                panel="current-week",
                template_id="current-week-recap",
                options={"format": fmt},
            )
            assert status == 200
            assert note in result["body"]
            assert "$2.00" in result["body"]
            stale_by_format[fmt] = result

        stale_digests = {
            result["snapshot"]["data_digest"]
            for result in stale_by_format.values()
        }
        assert len(stale_digests) == 1
        stale_digest = stale_by_format["md"]["snapshot"]["data_digest"]
        assert stale_digest != fresh_digest

        status, weekly_stale = _render(
            server,
            source_marker="codex",
            panel="weekly",
            template_id="weekly-recap",
        )
        assert status == 200
        assert weekly_stale["snapshot"]["data_digest"] == weekly_fresh["snapshot"]["data_digest"]
        assert note not in weekly_stale["body"]

        status, composed = _request(server, "POST", "/api/share/compose", {
            "title": "Current week", "theme": "light", "format": "html",
            "no_branding": False, "reveal_projects": False,
            "sections": [_current_week_recipe("codex", fresh_digest)],
        })
        assert status == 200
        section = composed["snapshot"]["section_results"][0]
        assert section["data_digest_at_add"] == fresh_digest
        assert section["data_digest_now"] == stale_digest
        assert section["drift_detected"] is True
        assert note in composed["body"]
        assert "$2.00" in composed["body"]

        status, refreshed = _request(server, "POST", "/api/share/compose", {
            "title": "Current week", "theme": "light", "format": "html",
            "no_branding": False, "reveal_projects": False,
            "sections": [_current_week_recipe("codex", stale_digest)],
        })
        assert status == 200
        section = refreshed["snapshot"]["section_results"][0]
        assert section["data_digest_now"] == stale_digest
        assert section["drift_detected"] is False
        assert note in refreshed["body"]
    finally:
        stop(server, thread)


def test_1222_a_focused_codex_share_discloses_its_own_evidence_age(
    monkeypatch, tmp_path,
):
    """#1222: the merged hero describes the first account. Detects its stale
    note printed on another account's export, and a stale account exported
    without the note because the first one is fresh."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    note = "Codex current-week spend is based on stale provider-cycle evidence."
    stale, fresh = "a" * 32, "b" * 32
    try:
        for hero in ("stale", "fresh"):
            _set_hero_freshness(ns, codex=hero)
            bundle = ns["DashboardHTTPHandler"].snapshot_ref.get().source_bundle
            codex = bundle.sources["codex"]
            data = dict(codex.data)
            data["accounts"] = (
                {"accountKey": stale, "cycleFreshness": "stale"},
                {"accountKey": fresh})
            data["account_scopes"] = {
                key: {"periods": data["periods"]} for key in (stale, fresh)}
            snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
            changed = replace(codex, data=data)
            snap.source_bundle = replace(bundle, sources={
                **bundle.sources, "codex": changed,
                "all": compose_all_state(bundle.sources["claude"], changed)})
            for account, disclosed in ((stale, True), (fresh, False)):
                status, result = _request(
                    server, "POST", "/api/share/render", {
                        "panel": "current-week",
                        "template_id": "current-week-recap",
                        "source": "codex", "account": account,
                        "options": {"format": "md", "theme": "light",
                                    "reveal_projects": False}})
                assert status == 200, result
                assert (note in result["body"]) is disclosed, (hero, account)
    finally:
        stop(server, thread)


@pytest.mark.parametrize(
    ("focused", "spent"), ((False, True), (True, True), (True, False)))
def test_1222_a_current_week_share_exports_the_resolved_cycle(focused, spent):
    """#1222: an account can hold two live weekly windows. Detects an export of
    the one that started later, which the card and the modal do not show, and
    one that takes another account's cycle from the merged hero. A window with
    no spend yet has no weekly row; the export then states it at $0.00, as its
    card does, not the spend of another window."""
    ns = load_script()
    import _cctally_dashboard_share as share
    import _lib_share as ls

    now = dt.datetime(2026, 7, 20, tzinfo=UTC)
    # The resolved cycle's own start is 90 s after its period's: a period
    # merges starts that differ by provider jitter.
    cycle = {"start_at": "2026-07-15T00:01:30+00:00",
             "resets_at": "2026-07-22T00:01:30+00:00"}
    other = {"start_at": "2026-07-16T00:00:00+00:00",
             "resets_at": "2026-07-23T00:00:00+00:00"}
    rows = tuple(
        {"label": start[5:10] + " 00:00", "cost_usd": cost, "total_tokens": 1,
         "start_at": start, "end_at": end}
        for start, end, cost in (
            ("2026-07-08T00:00:00+00:00", "2026-07-15T00:00:00+00:00", 5.0),
            ("2026-07-15T00:00:00+00:00", "2026-07-22T00:01:30+00:00", 8.0),
            (other["start_at"], other["resets_at"], 3.0))
        if spent or cost != 8.0)
    state = _state("codex", now, total_cost=1.0)
    data = dict(state.data)
    data["periods"] = {**data["periods"],
                       "weekly": {**data["periods"]["weekly"], "rows": rows}}
    data["hero"] = {**data["hero"], "cycle": other if focused else cycle}
    if focused:
        data["hero"]["cycles"] = (
            {"accountKey": "b" * 32, **other}, {"accountKey": "a" * 32, **cycle})
        data["account_scopes"] = {"a" * 32: {"periods": data["periods"]}}
    state = share._share_scope_codex_state(
        replace(state, data=data), "a" * 32 if focused else None)
    snapshot = share._build_codex_source_share_snapshot(
        ls, state=state, panel="current-week",
        template_id="current-week-recap", options={})
    assert snapshot.period.start.replace(minute=0, second=0) == dt.datetime(
        2026, 7, 15, tzinfo=UTC)
    assert [row.cells["cost"].usd for row in snapshot.rows] == [
        8.0 if spent else 0.0]


@pytest.mark.parametrize("panel", ("current-week", "weekly", "trend"))
def test_1222_a_codex_weekly_share_states_its_cycles_real_start(panel):
    """#1222: a Codex weekly row is labelled `08-08 19:00`, which is no date.
    Detects an export that states the last seven days, or an empty range, as
    the period of a cycle that began at another instant."""
    ns = load_script()
    import _cctally_dashboard_share as share

    now = dt.datetime(2026, 8, 12, tzinfo=UTC)
    starts = [dt.datetime(2026, 8, day, 19, tzinfo=UTC) for day in (1, 8)]
    rows = [{"label": f"{start:%m-%d %H:%M}", "start_at": start.isoformat()}
            for start in starts]
    bounds = share._share_codex_period_bounds(
        state=_state("codex", now, total_cost=1.0), panel=panel, options={},
        rows=rows[-1:] if panel == "current-week" else rows,
        display_tz="America/New_York")
    assert bounds == (starts[-1 if panel == "current-week" else 0], now)


@pytest.mark.parametrize(
    ("claude_freshness", "codex_freshness", "expected", "absent"),
    (
        ("fresh", "stale", "Codex current-week spend", "Claude current-week spend"),
        ("stale", "fresh", "Claude current-week spend", "Codex current-week spend"),
    ),
)
def test_all_current_week_disclosure_stays_provider_local(
    monkeypatch, tmp_path, claude_freshness, codex_freshness, expected, absent,
):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        _set_hero_freshness(
            ns, claude=claude_freshness, codex=codex_freshness,
        )
        for fmt in ("md", "html", "svg"):
            status, result = _render(
                server,
                source_marker="all",
                panel="current-week",
                template_id="current-week-recap",
                options={"format": fmt},
            )
            assert status == 200
            assert expected in result["body"]
            assert absent not in result["body"]
            assert "Claude" in result["body"]
            assert "Codex" in result["body"]
            assert "$2.00" in result["body"]
    finally:
        stop(server, thread)


def test_the_current_week_share_note_ignores_the_shared_freshness_axes(
    monkeypatch, tmp_path,
):
    """#556 S1 §4.7 — the note is source-specific, not axis-driven.

    `domain_freshness.hero` was repointed to accounting resolvability, so it no
    longer describes the evidence this note is about. The aggregate `quota`
    axis is NOT the substitute either: a stale five-hour row stales it
    independently of the weekly cycle. Moving both axes to `stale` while every
    provider-local field stays fresh must therefore produce no note.
    """
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
        staled = {
            source: replace(
                state,
                domain_freshness={
                    "hero": "stale", "quota": "stale", "sessions": "fresh"},
            )
            for source, state in (
                ("claude", snap.source_bundle.sources["claude"]),
                ("codex", snap.source_bundle.sources["codex"]),
            )
        }
        snap.source_bundle = SourceDashboardBundle(
            source_schema_version=SOURCE_SCHEMA_VERSION,
            default_source="claude",
            source_order=("claude", "codex", "all"),
            sources={
                **staled,
                "all": compose_all_state(staled["claude"], staled["codex"]),
            },
        )
        ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)

        for marker in ("claude", "codex"):
            status, result = _render(
                server,
                source_marker=marker,
                panel="current-week",
                template_id="current-week-recap",
            )
            assert status == 200
            assert "stale provider-cycle evidence" not in result["body"]
    finally:
        stop(server, thread)


def test_explicit_claude_current_week_retains_actual_and_digests_hero_freshness(
    monkeypatch, tmp_path,
):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    note = "Claude current-week spend is based on stale provider-cycle evidence."
    try:
        status, fresh = _render(
            server,
            source_marker="claude",
            panel="current-week",
            template_id="current-week-recap",
        )
        assert status == 200
        assert note not in fresh["body"]
        assert "$0.00" in fresh["body"]

        old_claude, _old_codex, new_claude, _new_codex = _set_hero_freshness(
            ns, claude="stale",
        )
        assert old_claude.data_version == new_claude.data_version == "claude-v1"
        assert (
            old_claude.data["periods"]["weekly"]
            == new_claude.data["periods"]["weekly"]
        )

        status, stale = _render(
            server,
            source_marker="claude",
            panel="current-week",
            template_id="current-week-recap",
        )
        assert status == 200
        assert note in stale["body"]
        assert "$0.00" in stale["body"]
        assert stale["snapshot"]["data_digest"] != fresh["snapshot"]["data_digest"]
    finally:
        stop(server, thread)


def test_source_less_current_week_keeps_legacy_shape_when_hero_is_stale(
    monkeypatch, tmp_path,
):
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-08-01T12:00:00Z")
    ns = load_script()
    monkeypatch.setitem(
        ns, "_share_now_utc_iso", lambda: "2026-08-01T12:00:00Z"
    )
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, fresh = _render(
            server,
            source_marker=None,
            panel="current-week",
            template_id="current-week-recap",
        )
        assert status == 200
        _set_hero_freshness(ns, claude="stale")
        monkeypatch.setitem(
            ns, "_share_now_utc_iso", lambda: "2026-08-01T12:00:01Z"
        )
        status, stale = _render(
            server,
            source_marker=None,
            panel="current-week",
            template_id="current-week-recap",
        )
        assert status == 200
        assert stale["body"] == fresh["body"]
        assert stale["content_type"] == fresh["content_type"]
        assert fresh["snapshot"]["generated_at"] == "2026-08-01T12:00:00Z"
        assert stale["snapshot"] == {
            **fresh["snapshot"],
            "generated_at": "2026-08-01T12:00:01Z",
        }
        assert "stale provider-cycle evidence" not in stale["body"]
    finally:
        stop(server, thread)


def test_codex_render_branches_before_claude_panel_build(monkeypatch, tmp_path):
    ns = load_script()
    share = __import__("sys").modules["_cctally_dashboard_share"]

    def claude_failure(*_args, **_kwargs):
        raise RuntimeError("claude-only panel builder failed")

    monkeypatch.setattr(share, "_build_share_panel_data", claude_failure)
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, result = _render(server, source_marker="codex")
        assert status == 200
        assert result["snapshot"]["source"] == "codex"
        status, body = _render(server, source_marker="claude")
        assert status == 500
        assert body == {
            "code": "source_render_failed",
            "error": "source render failed",
        }
    finally:
        stop(server, thread)


def test_codex_data_change_updates_digest_and_compose_drift(monkeypatch, tmp_path):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, first = _render(server, source_marker="codex")
        assert status == 200
        first_digest = first["snapshot"]["data_digest"]

        snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
        old_codex = snap.source_bundle.sources["codex"]
        changed_data = dict(old_codex.data)
        changed_sessions = dict(changed_data["sessions"])
        changed_rows = [dict(row) for row in changed_sessions["rows"]]
        changed_rows[0]["total_tokens"] = 9999
        changed_sessions["rows"] = tuple(changed_rows)
        changed_data["sessions"] = changed_sessions
        changed_codex = SourceDashboardState(
            source="codex", availability="ok", freshness="fresh", warnings=(),
            data_version="codex-v2", last_success_at=old_codex.last_success_at,
            capabilities=old_codex.capabilities, data=changed_data,
        )
        claude = snap.source_bundle.sources["claude"]
        snap.source_bundle = SourceDashboardBundle(
            source_schema_version=SOURCE_SCHEMA_VERSION, default_source="claude",
            source_order=("claude", "codex", "all"),
            sources={
                "claude": claude, "codex": changed_codex,
                "all": compose_all_state(claude, changed_codex),
            },
        )

        status, second = _render(server, source_marker="codex")
        assert status == 200
        assert second["snapshot"]["data_digest"] != first_digest
        recipe = _sessions_recipe("codex")
        recipe["snapshot"]["data_digest_at_add"] = first_digest
        status, composed = _request(server, "POST", "/api/share/compose", {
            "title": "Drift", "theme": "light", "format": "html",
            "no_branding": False, "reveal_projects": False,
            "sections": [recipe],
        })
        assert status == 200
        result = composed["snapshot"]["section_results"][0]
        assert result["data_digest_now"] == second["snapshot"]["data_digest"]
        assert result["drift_detected"] is True
    finally:
        stop(server, thread)


@pytest.mark.parametrize("endpoint", ["render", "compose"])
def test_source_share_exceptions_log_private_canaries_and_return_generic_envelopes(
    monkeypatch, tmp_path, endpoint,
):
    ns = load_script()
    share = __import__("sys").modules["_cctally_dashboard_share"]
    canary = "/private/root fingerprint:abc native-conversation-id"
    logged = []

    def provider_failure(*_args, **_kwargs):
        raise RuntimeError(canary)

    def log_error(self, fmt, *args):
        logged.append(fmt % args)

    monkeypatch.setattr(share, "_share_codex_state_for_period", provider_failure)
    monkeypatch.setattr(ns["DashboardHTTPHandler"], "log_error", log_error)
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        if endpoint == "render":
            status, body = _render(server, source_marker="codex")
        else:
            status, body = _request(server, "POST", "/api/share/compose", {
                "title": "Private", "theme": "light", "format": "html",
                "no_branding": False, "reveal_projects": False,
                "sections": [_sessions_recipe("codex")],
            })
        assert status == 500
        assert body == {
            "code": "source_render_failed",
            "error": "source render failed",
        }
        assert canary not in json.dumps(body)
        assert any(canary in line for line in logged)
    finally:
        stop(server, thread)


@pytest.mark.parametrize("source", ["codex", "all"])
def test_noncurrent_source_share_rebuilds_codex_provider_state_without_sync(
    monkeypatch, tmp_path, source,
):
    ns = load_script()
    share = __import__("sys").modules["_cctally_dashboard_share"]
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    rebuilt = _state("codex", now, total_cost=7.0, daily_label="Prior Codex day")
    calls = []

    def _rebuild(data_snap, *, panel, options):
        calls.append((data_snap, panel, options))
        return rebuilt

    monkeypatch.setattr(share, "_share_codex_state_for_period", _rebuild)
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, result = _render(
            server,
            source_marker=source,
            panel="daily",
            template_id="daily-recap",
            options={"period": {"kind": "previous"}},
        )
        assert status == 200
        assert "Prior Codex day" in result["body"]
        assert "Codex current day" not in result["body"]
        assert len(calls) == 1
        _, panel, options = calls[0]
        assert panel == "daily"
        assert options["period"] == {"kind": "previous"}
    finally:
        stop(server, thread)


def test_source_share_rejects_unknown_source_with_generic_capability_error(monkeypatch, tmp_path):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, body = _render(server, source_marker="source-root-canary")
        assert status == 400
        assert body == {
            "code": "source_capability_unavailable",
            "error": "source capability unavailable",
        }
    finally:
        stop(server, thread)


def test_source_identity_round_trips_presets_history_and_legacy_records_without_mutating_them(
    monkeypatch, tmp_path,
):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    legacy = {
        "share": {
            "presets": {"sessions": {"legacy": {
                "template_id": "sessions-recap", "options": {},
            }}},
            "history": [{
                "recipe_id": "legacy", "panel": "sessions",
                "template_id": "sessions-recap", "options": {},
                "format": "md", "destination": "download",
            }],
        },
    }
    ns["CONFIG_PATH"].write_text(json.dumps(legacy), encoding="utf-8")
    try:
        status, presets = _request(server, "GET", "/api/share/presets")
        assert status == 200
        assert presets["presets"]["sessions"]["legacy"]["source"] == "claude"
        status, history = _request(server, "GET", "/api/share/history")
        assert status == 200
        assert history["history"][0]["source"] == "claude"
        # Reading a legacy recipe only resolves its source in the response.
        assert json.loads(ns["CONFIG_PATH"].read_text(encoding="utf-8")) == legacy

        status, saved = _request(server, "POST", "/api/share/presets", {
            "panel": "sessions", "name": "codex-recap",
            "template_id": "sessions-recap", "options": {}, "source": "codex",
        })
        assert status == 200
        assert saved["source"] == "codex"
        status, recorded = _request(server, "POST", "/api/share/history", {
            "panel": "sessions", "template_id": "sessions-recap",
            "options": {"format": "md"}, "source": "all",
            "format": "md", "destination": "download",
        })
        assert status == 200
        assert recorded["source"] == "all"

        stored = json.loads(ns["CONFIG_PATH"].read_text(encoding="utf-8"))
        assert stored["share"]["presets"]["sessions"]["codex-recap"]["source"] == "codex"
        assert stored["share"]["history"][-1]["source"] == "all"
    finally:
        stop(server, thread)


def test_source_compose_expands_all_and_supports_native_forecast(monkeypatch, tmp_path):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    try:
        status, composed = _request(server, "POST", "/api/share/compose", {
            "title": "Provider composition", "theme": "light", "format": "html",
            "no_branding": False, "reveal_projects": False,
            "sections": [_sessions_recipe("codex"), _sessions_recipe("all")],
        })
        assert status == 200
        assert [row["source"] for row in composed["snapshot"]["section_results"]] == [
            "codex", "all",
        ]
        assert composed["body"].count('<section class="share-section"') == 3
        assert "Claude" in composed["body"] and "Codex" in composed["body"]

        status, forecast = _request(server, "POST", "/api/share/render", {
            "panel": "forecast", "template_id": "forecast-recap",
            "source": "codex", "options": {"format": "md"},
        })
        assert status == 200
        assert forecast["snapshot"]["source"] == "codex"
        assert "Forecast" in forecast["body"]
    finally:
        stop(server, thread)


# =========================================================================
# #350 spec §3.6 — the shared forecast never publishes a stale projection.
#
# Both the build and the idle clock deliberately PRESERVE `projected_percent`
# alongside `status = "stale"`. Today that is masked because a stale Codex source
# collapses to `unavailable` in the share adapter; §3.4 unmasks it by keeping the
# source coherent, so a shared forecast would publish a stale projection in
# violation of "Projections blank. Actuals stay."
# =========================================================================


def _boot_forecast(ns, tmp_path, monkeypatch, *, status, projected=82.5):
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    claude = _state("claude", now, total_cost=1.0)
    codex = _state(
        "codex", now, total_cost=2.0,
        quota_histories=(_quota_history(status=status, projected=projected, now=now),),
    )
    snap = ns["_empty_dashboard_snapshot"]()
    snap.source_bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex, "all": compose_all_state(claude, codex)},
    )
    handler = ns["DashboardHTTPHandler"]
    handler.snapshot_ref = ns["_SnapshotRef"](snap)
    handler.hub = ns["SSEHub"]()
    handler.sync_lock = threading.Lock()
    handler.run_sync_now = staticmethod(lambda: None)
    handler.run_sync_now_locked = staticmethod(lambda: None)
    handler.no_sync = True
    handler.display_tz_pref_override = None
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread = start(server)
    return server, thread


# =========================================================================
# #556 S5 §5.12 — the shared Forecast artifact carries the CONFIGURED budget.
#
# Before this the artifact published quota projections and said nothing about
# the budget the user set, so a shared Forecast stated strictly less than the
# panel it was taken from — and after S5 that panel renders both side by side.
# =========================================================================

_S5_SHARE_BUDGET_STATUS = {
    "period": "calendar-month",
    "budget_usd": 100.0,
    "spent_usd": 38.5,
    "remaining_usd": 61.5,
    "consumption_pct": 38.5,
    "verdict": "ok",
    "low_confidence": False,
    "window_start_at": "2026-07-01T00:00:00Z",
    "window_end_at": "2026-08-01T00:00:00Z",
    "recent_24h_usd": 4.2,
    "alert_thresholds": (90, 100),
    "pace": {
        "daily_usd": 1.6, "projected_low_usd": 48.0,
        "projected_high_usd": 55.0, "week_avg_projection_usd": 50.0,
    },
}


def _boot_forecast_with_budget(ns, tmp_path, monkeypatch, *, budget):
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    claude = _state("claude", now, total_cost=1.0)
    codex = _state(
        "codex", now, total_cost=2.0,
        quota_histories=(_quota_history(status="ok", projected=82.5, now=now),),
        budget=budget,
    )
    snap = ns["_empty_dashboard_snapshot"]()
    snap.source_bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex,
                 "all": compose_all_state(claude, codex)},
    )
    handler = ns["DashboardHTTPHandler"]
    handler.snapshot_ref = ns["_SnapshotRef"](snap)
    handler.hub = ns["SSEHub"]()
    handler.sync_lock = threading.Lock()
    handler.run_sync_now = staticmethod(lambda: None)
    handler.run_sync_now_locked = staticmethod(lambda: None)
    handler.no_sync = True
    handler.display_tz_pref_override = None
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread = start(server)
    return server, thread


def test_share_forecast_carries_the_configured_budget_status(monkeypatch, tmp_path):
    ns = load_script()
    server, thread = _boot_forecast_with_budget(
        ns, tmp_path, monkeypatch,
        budget={"status": _S5_SHARE_BUDGET_STATUS, "milestones": (), "projected": ()},
    )
    try:
        status_code, forecast = _request(
            server, "POST", "/api/share/render", _forecast_recipe(),
        )
        assert status_code == 200
        assert "Budget (calendar-month): $38.50 of $100.00 (38.5%) — ok" in (
            forecast["body"])
        # The quota projection it sits beside is untouched.
        assert "| 61.0% | 82.5% |" in forecast["body"]
    finally:
        stop(server, thread)


def test_share_forecast_omits_the_budget_note_when_none_is_configured(
    monkeypatch, tmp_path,
):
    """Additive and omitted when inapplicable, so an install with no budget
    produces a byte-identical artifact."""
    ns = load_script()
    server, thread = _boot_forecast_with_budget(
        ns, tmp_path, monkeypatch,
        budget={"status": None, "milestones": (), "projected": ()},
    )
    try:
        status_code, forecast = _request(
            server, "POST", "/api/share/render", _forecast_recipe(),
        )
        assert status_code == 200
        assert "Budget (" not in forecast["body"]
        assert "| 61.0% | 82.5% |" in forecast["body"]
    finally:
        stop(server, thread)


def _forecast_recipe():
    return {
        "panel": "forecast", "template_id": "forecast-recap", "source": "codex",
        "options": {"format": "md"},
    }


_S5_SHARE_ACCOUNT = "a" * 32

# Deliberately unequal to the Codex parent ($100) and to the Codex child ($40),
# on a different period, so no assertion below can pass by reading the wrong
# provider's note.
_S5_SHARE_CLAUDE_BUDGET_STATUS = {
    **_S5_SHARE_BUDGET_STATUS,
    "period": "subscription-week",
    "budget_usd": 250.0,
    "spent_usd": 212.75,
    "remaining_usd": 37.25,
    "consumption_pct": 85.1,
    "verdict": "warn",
}

_S5_SHARE_CODEX_CHILD_BUDGET_STATUS = {
    **_S5_SHARE_BUDGET_STATUS,
    "budget_usd": 40.0,
    "spent_usd": 36.0,
    "consumption_pct": 90.0,
    "verdict": "warn",
}


def _boot_forecast_budget_matrix(ns, tmp_path, monkeypatch):
    """Claude + Codex parent + one Codex account child, all with DIFFERENT
    budget figures, so every note below is attributable to exactly one of them.
    """
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    claude = _state(
        "claude", now, total_cost=1.0,
        budget={"status": _S5_SHARE_CLAUDE_BUDGET_STATUS},
    )
    codex = _state(
        "codex", now, total_cost=2.0,
        quota_histories=(_quota_history(status="ok", projected=82.5, now=now),),
        budget={"status": _S5_SHARE_BUDGET_STATUS, "milestones": (), "projected": ()},
    )
    codex = replace(codex, data={
        **dict(codex.data),
        "account_scopes": {_S5_SHARE_ACCOUNT: {
            "budget": {
                "status": _S5_SHARE_CODEX_CHILD_BUDGET_STATUS,
                "milestones": (), "projected": (),
            },
        }},
    })
    snap = ns["_empty_dashboard_snapshot"]()
    snap.source_bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={"claude": claude, "codex": codex,
                 "all": compose_all_state(claude, codex)},
    )
    handler = ns["DashboardHTTPHandler"]
    handler.snapshot_ref = ns["_SnapshotRef"](snap)
    handler.hub = ns["SSEHub"]()
    handler.sync_lock = threading.Lock()
    handler.run_sync_now = staticmethod(lambda: None)
    handler.run_sync_now_locked = staticmethod(lambda: None)
    handler.no_sync = True
    handler.display_tz_pref_override = None
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    thread = start(server)
    return server, thread


def test_share_claude_forecast_carries_its_configured_budget_status(
    monkeypatch, tmp_path,
):
    """#556 S5 §5.12 / Unit 2 review F7 — §5.12 says "the configured-budget
    sections", and after S5 the CLAUDE Forecast panel renders one too. The note
    was wired into the Codex builder only, so a shared Claude Forecast said less
    than the panel it came from.
    """
    ns = load_script()
    server, thread = _boot_forecast_budget_matrix(ns, tmp_path, monkeypatch)
    try:
        status_code, forecast = _request(
            server, "POST", "/api/share/render",
            {**_forecast_recipe(), "source": "claude"},
        )
        assert status_code == 200
        assert "Budget (subscription-week): $212.75 of $250.00 (85.1%) — warn" in (
            forecast["body"])
        # Never the OTHER provider's budget — nothing is composed across them.
        assert "calendar-month" not in forecast["body"]
    finally:
        stop(server, thread)


def test_share_all_forecast_budget_note_is_the_ACCOUNT_status_not_the_vendor_one(
    monkeypatch, tmp_path,
):
    """#556 S5 §5.12 / Unit 2 review F14 — the privacy claim needed a gate.

    `_share_budget_notes` reads `data["budget"]["status"]` AFTER
    `_share_scope_codex_state` has substituted the focused account's children,
    so a focused share is supposed to carry that account's own budget. Nothing
    asserted it: every existing case named `source: "codex"` with no account at
    all, which never reaches the substitution.

    The parent and the child amounts are deliberately DIFFERENT ($100 vs $40),
    and the spend and verdict differ too, so a parent-for-child substitution
    changes what this test reads instead of passing on an identical string.
    """
    ns = load_script()
    server, thread = _boot_forecast_budget_matrix(ns, tmp_path, monkeypatch)
    try:
        status_code, forecast = _request(
            server, "POST", "/api/share/render",
            {**_forecast_recipe(), "source": "all", "account": _S5_SHARE_ACCOUNT},
        )
        assert status_code == 200
        assert "Budget (calendar-month): $36.00 of $40.00 (90.0%) — warn" in (
            forecast["body"])
        # The Claude section keeps its OWN vendor-wide budget: the account
        # qualifier is Codex's, and no figure is composed across providers.
        assert "Budget (subscription-week): $212.75 of $250.00 (85.1%) — warn" in (
            forecast["body"])
        # The Codex VENDOR-wide figures must not appear anywhere.
        assert "$100.00" not in forecast["body"]
        assert "$38.50" not in forecast["body"]

        # NON-VACUOUS: the same recipe WITHOUT the account carries the Codex
        # parent's status, so the assertion above is discriminating rather than
        # a restatement of the only string this fixture can produce.
        status_code, unfocused = _request(
            server, "POST", "/api/share/render",
            {**_forecast_recipe(), "source": "all"},
        )
        assert status_code == 200
        assert "Budget (calendar-month): $38.50 of $100.00 (38.5%) — ok" in (
            unfocused["body"])
        assert "$40.00" not in unfocused["body"]
    finally:
        stop(server, thread)


@pytest.mark.parametrize(
    "status", ("stale", "future", "insufficient-history", "unavailable"),
)
def test_share_forecast_blanks_a_projection_whose_status_is_not_ok(
    monkeypatch, tmp_path, status,
):
    ns = load_script()
    server, thread = _boot_forecast(ns, tmp_path, monkeypatch, status=status)
    try:
        status_code, forecast = _request(
            server, "POST", "/api/share/render", _forecast_recipe(),
        )
        assert status_code == 200
        # The backward-looking actual is untouched — only the projection blanks.
        assert "| 61.0% | \u2014 |" in forecast["body"]
        assert "82.5%" not in forecast["body"]

        # Same rule on the compose path.
        status_code, composed = _request(server, "POST", "/api/share/compose", {
            "title": "Forecast", "theme": "light", "format": "html",
            "no_branding": False, "reveal_projects": False,
            "sections": [{
                "snapshot": {
                    "panel": "forecast", "template_id": "forecast-recap",
                    "source": "codex",
                    "options": {
                        "format": "html", "theme": "light",
                        "reveal_projects": False, "no_branding": False,
                        "show_chart": True, "show_table": True,
                    },
                    "data_digest_at_add": "sha256:outdated",
                    "kernel_version": 1,
                },
            }],
        })
        assert status_code == 200
        assert "82.5%" not in composed["body"]
        assert "61.0%" in composed["body"]
    finally:
        stop(server, thread)


def test_share_forecast_publishes_an_ok_projection_unchanged(monkeypatch, tmp_path):
    """Non-vacuity: an `ok` forecast still publishes its projection verbatim."""
    ns = load_script()
    server, thread = _boot_forecast(ns, tmp_path, monkeypatch, status="ok")
    try:
        status_code, forecast = _request(
            server, "POST", "/api/share/render", _forecast_recipe(),
        )
        assert status_code == 200
        assert "| 61.0% | 82.5% |" in forecast["body"]
    finally:
        stop(server, thread)


def test_share_forecast_blanks_after_an_idle_clock_turns_the_status_stale(
    monkeypatch, tmp_path,
):
    """The clock re-stamps `forecast.status = "stale"` while PRESERVING
    `projected_percent`, so the share gate must read the status, not the value."""
    import _cctally_dashboard_sources as source_module

    ns = load_script()
    server, thread = _boot_forecast(ns, tmp_path, monkeypatch, status="ok")
    try:
        snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
        bundle = snap.source_bundle
        idle_now = dt.datetime(2026, 7, 16, tzinfo=UTC) + dt.timedelta(hours=4)
        clocked = source_module.refresh_codex_source_clock(
            bundle.sources["codex"], now_utc=idle_now,
        )
        history = clocked.data["quota"]["histories"][0]
        assert history["forecast"]["status"] == "stale"
        assert history["forecast"]["projected_percent"] is not None

        claude = bundle.sources["claude"]
        snap.source_bundle = SourceDashboardBundle(
            source_schema_version=SOURCE_SCHEMA_VERSION,
            default_source="claude",
            source_order=("claude", "codex", "all"),
            sources={
                "claude": claude, "codex": clocked,
                "all": compose_all_state(claude, clocked),
            },
        )
        ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)

        status_code, forecast = _request(
            server, "POST", "/api/share/render", _forecast_recipe(),
        )
        assert status_code == 200
        assert "| 61.0% | \u2014 |" in forecast["body"]
    finally:
        stop(server, thread)


# =====================================================================
# #503 S2 review — M5: the sixth yearless date cell.
#
# `bin/_cctally_dashboard_sources.py` renders each Codex quota block's
# `label` as `%H:%M %b %d` for the dashboard chip, and the Codex source
# `blocks` share panel put that presentational string straight into the
# artifact's `Quota` column. Every other blocks artifact states a full
# ISO instant (`2026-05-07T05:00:00Z`), so the same fact was spelled two
# ways and the Codex one named no year.
# =====================================================================

def _m5_blocks_state(now):
    state = _state("codex", now, total_cost=2.0)
    blocks = ({
        "key": "block:codex:1",
        "source": "codex",
        # Exactly what `_blocks_wire` emits for the dashboard chip.
        "label": "13:00 May 07 UTC",
        "start_at": dt.datetime(2026, 5, 7, 13, 0, tzinfo=UTC).isoformat(),
        "resets_at": dt.datetime(2026, 5, 7, 18, 0, tzinfo=UTC).isoformat(),
        "current_percent": 32.5,
        "window_minutes": 300,
        "cost_usd": 1.85,
    },)
    data = dict(state.data)
    data["quota"] = {**data["quota"], "blocks": blocks}
    return replace(state, data=data)


def test_a_codex_blocks_artifact_states_a_full_iso_block_start(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    ls = ns["_share_load_lib"]()
    share = ns["_load_sibling"]("_cctally_dashboard_share")
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    snap = share._build_codex_source_share_snapshot(
        ls, state=_m5_blocks_state(now), panel="blocks",
        template_id="blocks-recap",
        options={"format": "md", "theme": "light", "reveal_projects": False,
                 "display_tz": "Etc/UTC"},
    )
    cell = snap.rows[0].cells["label"]
    assert cell.text == "2026-05-07T13:00:00Z", cell.text
    assert "May" not in cell.text


@pytest.mark.parametrize("pool_facts, suffix", [
    ({}, ""),
    ({"model_pools": ({"model_pool": "gpt-5.3-codex-spark",
                       "current_percent": 36.0},)}, ""),
    ({"model_scoped": True, "model_pool": "gpt-5.3-codex-spark"},
     " (gpt-5.3-codex-spark only)"),
])
def test_1074_a_shared_blocks_artifact_names_a_model_only_window(
    tmp_path, monkeypatch, pool_facts, suffix,
):
    """Detects an exported artifact that states one model's separate limit as
    the account's usage, and an account row whose cell gained text."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    ls = ns["_share_load_lib"]()
    share = ns["_load_sibling"]("_cctally_dashboard_share")
    now = dt.datetime(2026, 7, 16, tzinfo=UTC)
    state = _m5_blocks_state(now)
    quota = state.data["quota"]
    state = replace(state, data={**state.data, "quota": {
        **quota, "blocks": ({**quota["blocks"][0], **pool_facts},)}})
    snap = share._build_codex_source_share_snapshot(
        ls, state=state, panel="blocks", template_id="blocks-recap",
        options={"format": "md", "theme": "light", "reveal_projects": False,
                 "display_tz": "Etc/UTC"},
    )
    assert {key: cell.text for key, cell in snap.rows[0].cells.items()} == {
        "label": f"2026-05-07T13:00:00Z{suffix}", "usage": "32.5%",
        "resets": "2026-05-07T18:00:00+00:00"}


@pytest.mark.parametrize(
    "zone,now,start_at,resets_at,expected_facts",
    [
        (
            "America/New_York",
            dt.datetime(2026, 5, 8, 6, 0, tzinfo=UTC),
            dt.datetime(2026, 5, 7, 2, 0, tzinfo=UTC),
            dt.datetime(2026, 5, 7, 7, 0, tzinfo=UTC),
            "_2026-05-07 → 2026-05-08 (America/New\\_York)_",
        ),
        (
            "Asia/Tokyo",
            dt.datetime(2026, 5, 7, 10, 0, tzinfo=UTC),
            dt.datetime(2026, 5, 7, 13, 0, tzinfo=UTC),
            dt.datetime(2026, 5, 8, 18, 0, 0, 500000, tzinfo=UTC),
            "_2026-05-07 → 2026-05-08 (Asia/Tokyo)_",
        ),
    ],
)
def test_codex_blocks_frontmatter_contains_every_printed_instant_outside_utc(
        zone, now, start_at, resets_at, expected_facts, tmp_path, monkeypatch):
    """The reachable #528 surface pins both offset directions."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    ls = ns["_share_load_lib"]()
    share = ns["_load_sibling"]("_cctally_dashboard_share")
    state = _m5_blocks_state(now)
    block = {
        **state.data["quota"]["blocks"][0],
        "start_at": start_at.isoformat(),
        "resets_at": resets_at.isoformat(),
    }
    data = dict(state.data)
    data["quota"] = {**data["quota"], "blocks": (block,)}
    state = replace(state, data=data)
    snap = share._build_codex_source_share_snapshot(
        ls, state=state, panel="blocks", template_id="blocks-recap",
        options={"format": "md", "theme": "light",
                 "reveal_projects": False, "display_tz": zone},
    )

    markdown = ls.render(
        snap, format="md", theme="light", branding=True,
        reveal_projects=False)
    period_line = next(
        line.removeprefix("period: ") for line in markdown.splitlines()
        if line.startswith("period: "))
    raw_start, raw_end = period_line.split("..", 1)
    bound_start = dt.datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
    bound_end = dt.datetime.fromisoformat(raw_end.replace("Z", "+00:00"))

    assert bound_start <= start_at <= bound_end
    assert bound_start <= resets_at <= bound_end
    assert expected_facts in markdown


@pytest.mark.parametrize("row,expected", [
    # No usable start AND no reset: nothing identifies the row.
    ({"label": "13:00 May 07 UTC"}, None),
    ({"label": "13:00 May 07 UTC", "start_at": ""}, None),
    ({"label": "13:00 May 07 UTC", "start_at": "not-a-timestamp"}, None),
    # The row still carries its own reset instant, which names the block
    # and states its year. Discarding it for `(unknown)` threw away
    # information the row was holding (#503 S2 third review).
    ({"label": "13:00 May 07 UTC",
      "resets_at": "2026-05-07T18:00:00Z"}, "resets 2026-05-07T18:00:00Z"),
    ({"label": "13:00 May 07 UTC", "start_at": "not-a-timestamp",
      "resets_at": "2026-05-07T18:00:00+00:00"},
     "resets 2026-05-07T18:00:00Z"),
    # A parseable start always wins, and is stated bare.
    ({"label": "13:00 May 07 UTC", "start_at": "2026-05-07T13:00:00Z",
      "resets_at": "2026-05-07T18:00:00Z"}, "2026-05-07T13:00:00Z"),
])
def test_a_block_row_states_a_full_instant_or_says_it_has_none(
        row, expected, tmp_path, monkeypatch):
    """The fallback reached for `label`, which is only ever the yearless
    chip — so the fix's own escape hatch put the string back.

    Neither D4 tripwire could see it: the module scan does not cover
    `bin/_cctally_dashboard_sources.py`, where the chip is formatted, and
    the golden scan has no committed artifact for this panel (#503 S2
    second review N4).
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    ls = ns["_share_load_lib"]()
    share = ns["_load_sibling"]("_cctally_dashboard_share")
    label = share._codex_block_label(ls, row)
    assert not _M5_YEARLESS_MONTH.search(label), label
    assert label == (share._CODEX_BLOCK_LABEL_UNKNOWN if expected is None
                     else expected)


_M5_YEARLESS_MONTH = __import__("re").compile(
    # Hardcoded literal, deliberately NOT imported from any production
    # constant: a tripwire that reads the value it guards cannot fail
    # when that value changes.
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}\b"
    r"(?!,?\s*\d{4})"
)

_M5_SHARE_MODULES = (
    "bin/_lib_share.py",
    "bin/_lib_share_templates.py",
    "bin/_cctally_share.py",
    "bin/_cctally_source_analytics.py",
    "bin/_cctally_codex.py",
    "bin/_cctally_dashboard_share.py",
)

# `(module, literal)` pairs that render something OTHER than a share
# artifact and may keep a yearless date. An entry here is an explicit
# decision, which is the point of the tripwire.
_M5_ALLOWED_YEARLESS_FORMATS: set = {
    # The terminal window line of `codex weekly --current-window` (spec
    # U3: `Window: Dec 03 09:26 → Dec 10 09:26 · 41% used`). Its share
    # artifact states full dates through `%b %d, %Y %H:%M` (spec W3).
    ("bin/_cctally_codex.py", "%b %d %H:%M"),
}


def test_no_share_builder_module_formats_a_yearless_date():
    """#503 S2 D4/F15 asserted six `%b %d` titles and four date cells
    became full ISO. Nothing stopped a seventh from being written."""
    import ast as _ast
    from pathlib import Path as _Path
    root = _Path(__file__).resolve().parents[1]
    offenders = []
    for rel in _M5_SHARE_MODULES:
        tree = _ast.parse((root / rel).read_text(encoding="utf-8"))
        docstrings = set()
        for node in _ast.walk(tree):
            if isinstance(node, (_ast.Module, _ast.ClassDef, _ast.FunctionDef,
                                 _ast.AsyncFunctionDef)):
                body = getattr(node, "body", None)
                if (body and isinstance(body[0], _ast.Expr)
                        and isinstance(body[0].value, _ast.Constant)
                        and isinstance(body[0].value.value, str)):
                    docstrings.add(id(body[0].value))
        for node in _ast.walk(tree):
            if (isinstance(node, _ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in docstrings
                    and ("%b %d" in node.value or "%b %-d" in node.value)
                    # A literal that also formats `%Y` states its year.
                    and "%Y" not in node.value
                    and (rel, node.value) not in _M5_ALLOWED_YEARLESS_FORMATS):
                offenders.append((rel, node.lineno, node.value))
    assert not offenders, offenders


def test_no_committed_share_artifact_states_a_yearless_date():
    """The output-level half of the same tripwire: a format string moved
    to another module would still be caught here."""
    from pathlib import Path as _Path
    root = _Path(__file__).resolve().parents[1]
    offenders = []
    for tree_name in ("share", "share-v2", "source-aware", "budget"):
        base = root / "tests" / "fixtures" / tree_name
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            name = path.name
            # ARTIFACT formats only. The Codex `terminal` and `json`
            # goldens legitimately carry `Jul 01, 2026`, whose year the
            # table wraps onto the next line.
            if not (name.endswith((".md.golden", ".html.golden",
                                   ".svg.golden"))
                    or path.parent.name == "compose"
                    or (name.startswith("golden-fmt-md")
                        or name.startswith("golden-fmt-html")
                        or name.startswith("golden-fmt-svg"))):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for match in _M5_YEARLESS_MONTH.finditer(text):
                offenders.append((str(path.relative_to(root)), match.group(0)))
    assert not offenders, offenders[:20]


# =====================================================================
# #503 S3 §4 — the drift digest asserts a data change
#
# The digest must hash a canonical projection of the BUILT, PRE-TOGGLE
# ShareSnapshots and nothing else. Today it hashes ambient process state:
# `claude_panel_data` carries `_share_now_utc()` readings at microsecond
# resolution (`projects.period_end`, `current-week.kpi_days_remaining`),
# and `providers[]` carries `data_version` plus a whole source-state
# domain the artifact never draws. The tests below are the reproduction
# and its discrimination controls.
# =====================================================================

_S3_T0 = dt.datetime(2026, 7, 16, 12, 0, 0, tzinfo=UTC)


class _S3Clock:
    """A settable `_share_now_utc` so a render can be driven at an instant."""

    def __init__(self, moment):
        self.moment = moment

    def __call__(self):
        return self.moment

    def advance_ms(self, milliseconds):
        self.moment = self.moment + dt.timedelta(milliseconds=milliseconds)


def _s3_pin_clock(ns, monkeypatch, moment=_S3_T0):
    clock = _S3Clock(moment)
    monkeypatch.setitem(ns, "_share_now_utc", clock)
    monkeypatch.setitem(
        ns, "_share_now_utc_iso",
        lambda: clock.moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    # Template builders have their own clock seam. Keep artifact metadata at
    # the initial instant while individual tests move the dashboard data clock;
    # otherwise two equivalent bodies can differ when wall time crosses a
    # second between HTTP requests.
    monkeypatch.setenv(
        "CCTALLY_AS_OF", moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    # Deterministic + DB-free: the current-week builder aggregates
    # `[week_start, now]` through this helper on every call.
    monkeypatch.setitem(ns, "_share_top_projects_for_range",
                        lambda *_args, **_kwargs: [])
    return clock


def _s3_projects_envelope(*, cost=12.5):
    return {
        "current_week": {
            "week_start_at": (_S3_T0 - dt.timedelta(days=3)).isoformat(),
            "total_cost_usd": cost,
            "rows": [{
                "key": "alpha", "bucket_path": "/repos/alpha",
                "cost_usd": cost, "attributed_pct": 4.0, "sessions_count": 3,
            }],
        },
        "trend": {},
    }


def _s3_current_week(*, spent_usd=9.0, week_end_at=None):
    return SimpleNamespace(
        week_start_at=_S3_T0 - dt.timedelta(days=3),
        week_end_at=week_end_at or (_S3_T0 + dt.timedelta(days=4)),
        used_pct=42.0,
        five_hour_pct=None,
        five_hour_resets_at=None,
        spent_usd=spent_usd,
        dollars_per_percent=0.21,
        latest_snapshot_at=_S3_T0,
    )


def _s3_install_claude_panels(ns, *, projects=None, current_week=None):
    """Give the served DataSnapshot the Claude panel state a share reads."""
    snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
    snap.projects_envelope = (
        _s3_projects_envelope() if projects is None else projects
    )
    snap.current_week = (
        _s3_current_week() if current_week is None else current_week
    )
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
    return snap


def _s3_replace_source(ns, source, state):
    """Swap one provider state into the served bundle, recomposing `all`."""
    snap = ns["DashboardHTTPHandler"].snapshot_ref.get()
    sources = dict(snap.source_bundle.sources)
    sources[source] = state
    claude = sources["claude"]
    codex = sources["codex"]
    snap.source_bundle = SourceDashboardBundle(
        source_schema_version=SOURCE_SCHEMA_VERSION,
        default_source="claude",
        source_order=("claude", "codex", "all"),
        sources={
            "claude": claude, "codex": codex,
            "all": compose_all_state(claude, codex),
        },
    )
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
    return state


def _s3_codex_state(ns):
    return ns["DashboardHTTPHandler"].snapshot_ref.get().source_bundle.sources["codex"]


def _s3_with_data(state, data):
    return replace(state, data=data)


def _s3_digest(server, **render_kwargs):
    status, result = _render(server, **render_kwargs)
    assert status == 200, result
    return result["snapshot"]["data_digest"], result


def _s3_recipe(*, panel, template_id, source, digest, options=None):
    return {
        "snapshot": {
            "panel": panel,
            "template_id": template_id,
            "source": source,
            "options": {
                "format": "md", "theme": "light",
                "reveal_projects": False, "no_branding": False,
                **(options or {}),
            },
            "data_digest_at_add": digest,
            "data_digest_version_at_add": _installed_digest_version(),
            "kernel_version": 1,
        },
    }


@pytest.mark.parametrize(
    ("panel", "template_id"),
    (("projects", "projects-recap"), ("current-week", "current-week-recap")),
)
def test_share_digest_is_stable_across_ten_milliseconds(
    monkeypatch, tmp_path, panel, template_id,
):
    """#503 S3 §4 reproduction: with every source datum frozen, two renders
    ten milliseconds apart inside one civil day must produce one digest.

    Today they do not: `_share_now_utc()` reaches the digest raw through
    `claude_panel_data` (`projects.period_end`, `current-week`'s
    `kpi_days_remaining`), and `_data_digest` serializes a datetime with
    `default=str` — microsecond resolution.
    """
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    clock = _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        digests = []
        for offset_ms in (0, 10):
            clock.moment = _S3_T0 + dt.timedelta(milliseconds=offset_ms)
            digest, _ = _s3_digest(
                server, source_marker="claude", panel=panel,
                template_id=template_id,
            )
            digests.append(digest)
        assert digests[0] == digests[1], (
            "a 10 ms clock delta moved the digest; a wall-clock reading "
            "reaches it raw"
        )
    finally:
        stop(server, thread)


@pytest.mark.parametrize(
    ("panel", "template_id"),
    (("projects", "projects-recap"), ("current-week", "current-week-recap")),
)
def test_share_digest_ten_milliseconds_later_does_not_compose_as_drift(
    monkeypatch, tmp_path, panel, template_id,
):
    """The compose half of the same reproduction: a section added at t and
    composed at t+10 ms is not outdated."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    clock = _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        at_add, _ = _s3_digest(
            server, source_marker="claude", panel=panel,
            template_id=template_id,
        )
        clock.advance_ms(10)
        status, composed = _request(server, "POST", "/api/share/compose", {
            "title": "Ten milliseconds", "theme": "light", "format": "md",
            "no_branding": False, "reveal_projects": False,
            "sections": [_s3_recipe(
                panel=panel, template_id=template_id, source="claude",
                digest=at_add,
            )],
        })
        assert status == 200, composed
        section = composed["snapshot"]["section_results"][0]
        assert section["data_digest_now"] == at_add
        assert section["drift_detected"] is False
    finally:
        stop(server, thread)


def test_share_digest_changes_when_a_rendered_project_cost_changes(
    monkeypatch, tmp_path,
):
    """The inverse control. Without it the timing test above could pass
    against a digest that never moves at all."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        before, first = _s3_digest(
            server, source_marker="claude", panel="projects",
            template_id="projects-recap",
        )
        assert "12.50" in first["body"]

        _s3_install_claude_panels(
            ns, projects=_s3_projects_envelope(cost=99.5),
        )
        after, second = _s3_digest(
            server, source_marker="claude", panel="projects",
            template_id="projects-recap",
        )
        assert "99.50" in second["body"]
        assert after != before
    finally:
        stop(server, thread)


# --- The eight discrimination controls (spec §4 Verification table) ---


def _s3_codex_blocks_state(ns, *, block_minute=0, history_remaining=172_800):
    """A Codex state whose quota domain carries one drawn block row plus
    history the blocks artifact never draws."""
    base = _s3_codex_state(ns)
    day = dt.datetime(2026, 7, 16, tzinfo=UTC)
    start_at = day + dt.timedelta(hours=9, minutes=block_minute)
    data = dict(base.data)
    data["quota"] = {
        "blocks": ({
            "start_at": start_at.isoformat(),
            "resets_at": (start_at + dt.timedelta(hours=5)).isoformat(),
            "current_percent": 40.0,
        },),
        "histories": ({
            "key": "quota:codex:weekly",
            "current_percent": 61.0,
            "forecast": {
                "status": "ok", "projected_percent": 82.5,
                "remaining_seconds": history_remaining,
            },
        },),
        "milestones": (),
    }
    return _s3_with_data(base, data)


def test_s3_control_codex_trend_and_forecast_content_moves_the_digest(
    monkeypatch, tmp_path,
):
    """Control 1. `_share_state_domain` routes `trend` and `forecast` to
    domains Codex does not publish, so today only `data_version` separates
    two different Codex Trend/Forecast artifacts."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    base = _s3_codex_state(ns)
    _s3_replace_source(ns, "codex", _s3_with_data(base, {
        **dict(base.data),
        "quota": {
            "blocks": (),
            "histories": ({"key": "quota:codex:weekly", "label": "Weekly limit",
                           "current_percent": 61.0,
                           "forecast": {"status": "ok",
                                        "projected_percent": 82.5}},),
            "milestones": (),
        },
    }))
    try:
        trend_before, trend_first = _s3_digest(
            server, source_marker="codex", panel="trend",
            template_id="trend-recap",
        )
        forecast_before, forecast_first = _s3_digest(
            server, source_marker="codex", panel="forecast",
            template_id="forecast-recap",
        )
        assert "61.0%" in forecast_first["body"]

        state = _s3_codex_state(ns)
        data = dict(state.data)
        periods = {key: dict(value) for key, value in data["periods"].items()}
        weekly_rows = [dict(row) for row in periods["weekly"]["rows"]]
        weekly_rows[0]["cost_usd"] = 88.25
        periods["weekly"] = {**periods["weekly"], "rows": tuple(weekly_rows),
                             "total_cost_usd": 88.25}
        data["periods"] = periods
        histories = [dict(row) for row in data["quota"]["histories"]]
        histories[0]["current_percent"] = 77.5
        data["quota"] = {**data["quota"], "histories": tuple(histories)}
        # data_version is deliberately NOT advanced: the control must prove
        # rendered CONTENT is the signal.
        _s3_replace_source(ns, "codex", _s3_with_data(state, data))

        trend_after, trend_second = _s3_digest(
            server, source_marker="codex", panel="trend",
            template_id="trend-recap",
        )
        forecast_after, forecast_second = _s3_digest(
            server, source_marker="codex", panel="forecast",
            template_id="forecast-recap",
        )
        assert trend_second["body"] != trend_first["body"]
        assert "77.5%" in forecast_second["body"]
        assert trend_after != trend_before
        assert forecast_after != forecast_before
    finally:
        stop(server, thread)


def test_s3_control_all_mode_codex_only_change_moves_the_digest(
    monkeypatch, tmp_path,
):
    """Control 2. Both child snapshots are in the projection, so a change
    confined to the Codex child still moves the composite digest."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        before, first = _s3_digest(
            server, source_marker="all", panel="weekly",
            template_id="weekly-recap",
        )
        state = _s3_codex_state(ns)
        data = dict(state.data)
        periods = {key: dict(value) for key, value in data["periods"].items()}
        rows = [dict(row) for row in periods["weekly"]["rows"]]
        rows[0]["cost_usd"] = 55.5
        periods["weekly"] = {**periods["weekly"], "rows": tuple(rows),
                             "total_cost_usd": 55.5}
        data["periods"] = periods
        _s3_replace_source(ns, "codex", _s3_with_data(state, data))

        after, second = _s3_digest(
            server, source_marker="all", panel="weekly",
            template_id="weekly-recap",
        )
        assert second["body"] != first["body"]
        assert after != before
    finally:
        stop(server, thread)


@pytest.mark.parametrize(
    ("panel", "template_id"),
    (
        ("current-week", "current-week-recap"),
        ("trend", "trend-recap"),
        ("forecast", "forecast-recap"),
        ("daily", "daily-recap"),
        ("monthly", "monthly-recap"),
        ("weekly", "weekly-recap"),
        ("blocks", "blocks-recap"),
        ("sessions", "sessions-recap"),
        ("projects", "projects-recap"),
    ),
)
@pytest.mark.parametrize("availability", ("partial", "empty"))
def test_s3_control_codex_availability_change_moves_the_digest(
    monkeypatch, tmp_path, panel, template_id, availability,
):
    """Control 3. Every Codex panel projects state availability into its
    built snapshot, visible source chrome, and version-2 drift digest.

    Keep all underlying rows fixed: this isolates the state transition from
    the generic Codex builder's row-count-derived default.
    """
    ns = load_script()
    share_lib = ns["_share_load_lib"]()
    rendered = []
    original_render = share_lib.render

    def capture(snapshot, **kwargs):
        rendered.append(snapshot)
        return original_render(snapshot, **kwargs)

    monkeypatch.setattr(share_lib, "render", capture)
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    try:
        before, first = _s3_digest(
            server, source_marker="codex", panel=panel,
            template_id=template_id,
        )
        assert rendered[-1].availability == "ok"
        assert rendered[-1].availability_reason is None

        state = _s3_codex_state(ns)
        _s3_replace_source(ns, "codex", replace(state, availability=availability))

        after, second = _s3_digest(
            server, source_marker="codex", panel=panel,
            template_id=template_id,
        )
        expected = "unavailable" if availability == "partial" else "empty"
        expected_reason = (
            "source data unavailable" if expected == "unavailable" else None
        )
        expected_chrome = (
            "Unavailable: source data unavailable"
            if expected == "unavailable" else "No data"
        )
        assert rendered[-1].availability == expected
        assert rendered[-1].availability_reason == expected_reason
        assert expected_chrome in second["body"]
        assert second["body"] != first["body"]
        assert after != before
    finally:
        stop(server, thread)


def test_s3_control_codex_blocks_reclock_leaves_the_digest_alone(
    monkeypatch, tmp_path,
):
    """Control 4. `blocks` draws only `quota.blocks`; histories, forecast
    seconds and the summary never enter the built snapshot, so an idle
    reclock must not drift a basket section."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_replace_source(ns, "codex", _s3_codex_blocks_state(ns))
    try:
        before, first = _s3_digest(
            server, source_marker="codex", panel="blocks",
            template_id="blocks-recap",
        )
        _s3_replace_source(
            ns, "codex",
            _s3_codex_blocks_state(ns, history_remaining=169_200),
        )
        after, second = _s3_digest(
            server, source_marker="codex", panel="blocks",
            template_id="blocks-recap",
        )
        assert second["body"] == first["body"]
        assert after == before
    finally:
        stop(server, thread)


def test_s3_control_two_same_day_codex_blocks_windows_move_the_digest(
    monkeypatch, tmp_path,
):
    """Control 5 — the pre-toggle control. With `show_table: false` the
    rows are the only field carrying window identity, and the toggle
    erases them before the digest is taken."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_replace_source(ns, "codex", _s3_codex_blocks_state(ns, block_minute=0))
    try:
        before, first = _s3_digest(
            server, source_marker="codex", panel="blocks",
            template_id="blocks-recap", options={"show_table": False},
        )
        _s3_replace_source(
            ns, "codex", _s3_codex_blocks_state(ns, block_minute=45),
        )
        after, second = _s3_digest(
            server, source_marker="codex", panel="blocks",
            template_id="blocks-recap", options={"show_table": False},
        )
        # The hidden table is what makes the two artifacts identical.
        assert second["body"] == first["body"]
        assert after != before
    finally:
        stop(server, thread)


def test_s3_control_current_week_visual_ignores_days_remaining(
    monkeypatch, tmp_path,
):
    """Control 6. `current-week-visual` never places the KPI in rows,
    chart or totals, so moving the reset instant alone is not a data
    change for that template."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        before, first = _s3_digest(
            server, source_marker="claude", panel="current-week",
            template_id="current-week-visual",
        )
        _s3_install_claude_panels(ns, current_week=_s3_current_week(
            week_end_at=_S3_T0 + dt.timedelta(days=6),
        ))
        after, second = _s3_digest(
            server, source_marker="claude", panel="current-week",
            template_id="current-week-visual",
        )
        assert second["body"] == first["body"]
        assert after == before
    finally:
        stop(server, thread)


def test_s3_control_data_version_alone_leaves_the_digest_alone(
    monkeypatch, tmp_path,
):
    """Control 7. No snapshot builder consumes `data_version`; it is
    provider bookkeeping, not a rendered value."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    try:
        before, first = _s3_digest(server, source_marker="codex")
        state = _s3_codex_state(ns)
        _s3_replace_source(ns, "codex", replace(state, data_version="codex-v9"))
        after, second = _s3_digest(server, source_marker="codex")
        assert second["body"] == first["body"]
        assert after == before
    finally:
        stop(server, thread)


def test_s3_control_content_toggles_leave_the_digest_alone(
    monkeypatch, tmp_path,
):
    """Control 8. `show_chart` / `show_table` are render knobs — the
    comment above the render digest already promises they are not drift."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        both_on, shown = _s3_digest(
            server, source_marker="claude", panel="projects",
            template_id="projects-recap",
            options={"show_chart": True, "show_table": True},
        )
        both_off, hidden = _s3_digest(
            server, source_marker="claude", panel="projects",
            template_id="projects-recap",
            options={"show_chart": False, "show_table": False},
        )
        assert hidden["body"] != shown["body"]
        assert both_off == both_on
    finally:
        stop(server, thread)


# The four render-only knobs, one variation at a time against a fixed
# baseline. Spec §4 states the contract as covering all four together —
# "no current template builder reads any of those four (`format`, `theme`,
# `reveal_projects`, `no_branding`)" — so a matrix that varied `format`
# alone defended a quarter of it. Each entry differs from the baseline in
# exactly one knob, which is what makes a failure name the guilty knob.
_S3_RENDER_ONLY_VARIANTS = (
    ("format=md",            {"format": "md"}),
    ("format=html",          {"format": "html"}),
    ("format=svg",           {"format": "svg"}),
    ("theme=dark",           {"format": "md", "theme": "dark"}),
    ("reveal_projects=True", {"format": "md", "reveal_projects": True}),
    ("no_branding=True",     {"format": "md", "no_branding": True}),
)


def test_share_digest_ignores_every_render_only_knob_across_the_registry(
    monkeypatch, tmp_path,
):
    """The widened form of the single-template assertion above.

    The digest is render-knob-independent by CONTRACT, not by construction:
    compose inserts `format`, `theme`, `reveal_projects` and `no_branding`
    into builder options before the snapshot is built, and what makes the
    digest survive that is only that no current builder reads those four.
    Driving the whole registry × every source × all four knobs is what keeps
    a future builder from quietly starting to read one of them.

    `reveal_projects` is also where the anonymization claim is pinned: the
    digest hashes the snapshots the builders produced, and every scrub
    happens later inside `render()` / `compose()`, so flipping the privacy
    knob must leave every section's digest byte-identical.
    """
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        # Warms the late-loaded registry into sys.modules; the handler and
        # this test then read the same ShareTemplate instances.
        assert _render(server, source_marker="claude")[0] == 200
        tpl_mod = __import__("sys").modules["_lib_share_templates"]
        assert len(tpl_mod.SHARE_TEMPLATES) == 27

        checked = []
        for source in ("claude", "codex", "all"):
            for template in tpl_mod.SHARE_TEMPLATES:
                digests = {}
                statuses = set()
                for label, options in _S3_RENDER_ONLY_VARIANTS:
                    status, result = _render(
                        server, source_marker=source, panel=template.panel,
                        template_id=template.id, options=options,
                    )
                    statuses.add(status)
                    if status == 200:
                        digests[label] = result["snapshot"]["data_digest"]
                assert len(statuses) == 1, (source, template.id, statuses)
                if statuses == {200}:
                    # Non-vacuity per cell: every knob variation actually
                    # produced a digest to compare, so a silently-dropped
                    # axis cannot masquerade as agreement.
                    assert len(digests) == len(_S3_RENDER_ONLY_VARIANTS), (
                        source, template.id, sorted(digests),
                    )
                    assert len(set(digests.values())) == 1, (
                        source, template.id, digests,
                    )
                    checked.append((source, template.id))
        # Non-vacuity: the matrix must actually have rendered a full
        # registry's worth of combinations, not silently degraded to none.
        assert len(checked) >= 27, checked
        assert len(_S3_RENDER_ONLY_VARIANTS) == 6, _S3_RENDER_ONLY_VARIANTS
    finally:
        stop(server, thread)


def test_s3_a_section_stored_under_an_older_digest_version_is_not_drifted(
    monkeypatch, tmp_path,
):
    """A6. Redefining the digest must not badge every stored basket section
    Outdated exactly once. A missing or older `data_digest_version_at_add`
    is NOT COMPARABLE, and not comparable is not drifted."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        stale, _ = _s3_digest(
            server, source_marker="claude", panel="projects",
            template_id="projects-recap",
        )
        # A genuine data change, so a COMPARABLE digest would drift.
        _s3_install_claude_panels(ns, projects=_s3_projects_envelope(cost=99.5))

        def compose_with(version):
            recipe = _s3_recipe(
                panel="projects", template_id="projects-recap",
                source="claude", digest=stale,
            )
            if version is None:
                recipe["snapshot"].pop("data_digest_version_at_add")
            else:
                recipe["snapshot"]["data_digest_version_at_add"] = version
            status, composed = _request(server, "POST", "/api/share/compose", {
                "title": "Version gate", "theme": "light", "format": "md",
                "no_branding": False, "reveal_projects": False,
                "sections": [recipe],
            })
            assert status == 200, composed
            return composed["snapshot"]["section_results"][0]

        # 2 is the version a basket item saved before #862's exact-sum
        # upgrade carries (§4.2 item 3): its digest hashed the old float
        # spellings, so it must read as not comparable, never as drifted.
        for version in (None, 1, 2):
            result = compose_with(version)
            assert result["digest_comparable"] is False
            assert result["drift_detected"] is False
            assert result["data_digest_now"] != stale

        installed = _installed_digest_version()
        assert installed > 2, "the exact-sum digest change bumps the version"
        current = compose_with(installed)
        assert current["digest_comparable"] is True
        assert current["drift_detected"] is True
        assert current["data_digest_version"] == installed
    finally:
        stop(server, thread)


def test_s3_a_failing_digest_projection_still_answers_with_an_empty_digest(
    monkeypatch, tmp_path,
):
    """The projection runs INSIDE the render handler's defensive `try`.

    `_share_digest_value` raises `TypeError` on a value it cannot serialize,
    which is deliberate — it keeps the empty-digest fallback defensive rather
    than letting a `repr` be hashed. But `do_POST` has no exception guard, so
    building the projection outside that `try` turned a raise into a dropped
    connection instead of the artifact plus the empty digest the fallback
    promises. The compose handler always had the call inside its guard.
    """
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    _s3_install_claude_panels(ns)
    try:
        # One real render first, so the share module is loaded and the
        # baseline shows the digest is normally non-empty here.
        status, healthy = _render(
            server, source_marker="claude", panel="projects",
            template_id="projects-recap",
        )
        assert status == 200, healthy
        assert healthy["snapshot"]["data_digest"].startswith("sha256:")

        share = __import__("sys").modules["_cctally_dashboard_share"]

        def _unserializable(**_kwargs):
            raise TypeError("unsupported value in the digest projection")

        monkeypatch.setattr(share, "_share_digest_input", _unserializable)

        status, result = _render(
            server, source_marker="claude", panel="projects",
            template_id="projects-recap",
        )
        # The artifact still ships; only the digest degrades.
        assert status == 200, result
        assert result["body"]
        assert result["snapshot"]["data_digest"] == ""
        assert result["snapshot"]["data_digest_version"] == (
                _installed_digest_version())
    finally:
        stop(server, thread)


def test_s3_render_stamps_the_digest_version(monkeypatch, tmp_path):
    """The version travels on the render response so the client can store it
    beside the digest it belongs to."""
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    _s3_pin_clock(ns, monkeypatch)
    try:
        for source_marker in (None, "claude", "codex", "all"):
            status, result = _render(server, source_marker=source_marker)
            assert status == 200, result
            assert result["snapshot"]["data_digest_version"] == (
                _installed_digest_version())
    finally:
        stop(server, thread)


def test_a_codex_period_share_folds_off_the_marked_owner_thread(
        monkeypatch, tmp_path):
    """#862 FIX5 item 8 (probe P, through the real route). In production
    the dashboard marks its sync thread as the snapshot-cache owner
    (`_lib_snapshot_cache.mark_owner_thread`), and a share request runs on
    an HTTP request thread. A Codex share over a period other than the
    current one rebuilds the Codex read model on that thread; its fold
    checkpointed the owner's accounting carrier, whose owner assertion
    raised off the owner thread, so the share failed. Detects: a Codex
    period share that raises (or answers an error) because it mutates
    owner state from a request thread, or whose bytes differ from the
    isolated fold's, or that changes or clears the owner's accounting
    carrier, or whose fold runs on the owner thread or after unmarking it."""
    import importlib
    import _lib_snapshot_cache as sc
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    marked, done = threading.Event(), threading.Event()
    owner = None
    try:
        # Both renders compare bytes, and a `previous` period plus the
        # artifact's `generated_at` read the share clock at one-second
        # resolution: pin it, or two equivalent shares differ when wall time
        # crosses a second between the requests (#1162; the race this file's
        # other equality tests pin away).
        _s3_pin_clock(ns, monkeypatch)
        request = dict(source_marker="codex", panel="daily",
                       template_id="daily-recap",
                       options={"period": {"kind": "previous"}})
        # The owner's carrier retains a value, so a share that clears or
        # replaces the carrier's contents fails the identity check below (an
        # empty carrier would pass it either way).
        retained = object()
        monkeypatch.setitem(sc._CODEX_ACCOUNTING_CACHE_STATE,
                            "retained_by_the_owner", retained)
        # The isolated fold: the same share with no owner thread marked.
        monkeypatch.setattr(sc, "_OWNER_THREAD_IDENT", None)
        isolated_status, isolated = _render(server, **request)
        assert isolated_status == 200, (isolated_status, isolated)
        # A LIVE owner thread: a finished thread's ident can be reused by the
        # request thread, which would then pass the owner assertion.

        def owner_main():
            sc.mark_owner_thread()
            marked.set()
            done.wait(PRESENCE_BACKSTOP_SECONDS)

        started = threading.Thread(target=owner_main, daemon=True)
        started.start()
        owner = started
        assert marked.wait(PRESENCE_BACKSTOP_SECONDS)
        owner_ident = owner.ident
        assert sc._OWNER_THREAD_IDENT == owner_ident != threading.get_ident()
        sources = importlib.import_module("_cctally_dashboard_sources")
        reached: list = []
        for name in ("capture_codex_source_state",
                     "build_codex_source_state_from_capture"):
            real = getattr(sources, name)

            def spy(*a, _real=real, _name=name, **k):
                # The thread each call ran on, and the owner marked at that
                # moment: a share that unmarked the owner disarms its guard.
                reached.append((_name, threading.get_ident(),
                                sc._OWNER_THREAD_IDENT))
                return _real(*a, **k)

            monkeypatch.setattr(sources, name, spy)
        carrier = dict(sc._CODEX_ACCOUNTING_CACHE_STATE)
        assert carrier.get("retained_by_the_owner") is retained, (
            "non-vacuity: the owner's carrier retains a value", carrier)
        status, result = _render(server, **request)
        assert status == 200, ("the Codex period share failed off the "
                               "owner thread", status, result)
        assert result.get("body"), result
        assert result == isolated, (
            "the share's bytes differ from the isolated fold's")
        state = sc._CODEX_ACCOUNTING_CACHE_STATE
        assert state.keys() == carrier.keys() and all(
            state[key] is carrier[key] for key in carrier), (
            "the share changed the owner's accounting carrier")
        for name in ("capture_codex_source_state",
                     "build_codex_source_state_from_capture"):
            assert any(n == name and ident != owner_ident
                       and marker == owner_ident
                       for n, ident, marker in reached), (
                "non-vacuity: the route ran the Codex fold off the marked "
                "owner thread", name, owner_ident, reached)
    finally:
        done.set()
        if owner is not None:
            owner.join(PRESENCE_BACKSTOP_SECONDS)
        stop(server, thread)


# ── #960: the Current Week share follows the focused Claude account ──────
#
# The Current Week artifact was always the card owner's: a flow focused on
# another Claude account exported the owner's percentage and reset over every
# account's daily spend and projects.

_960_A, _960_B, _960_C = "a" * 32, "b" * 32, "c" * 32
_960_CODEX = "d" * 32
_960_NOW = dt.datetime(2026, 4, 30, 11, 0, 30, tzinfo=UTC)
_960_WEEK = ("2026-04-27T00:00:00+00:00", "2026-05-04T00:00:00+00:00")
_960_ENDS_TODAY = ("2026-04-23T18:00:00+00:00", "2026-04-30T18:00:00+00:00")


def _960_seed(ns):
    """Alice owns the card at 21%. Bob is at 41% after a credit at 06:00 on
    29 April that starts his cycle there. Cleo has no reading at all."""
    conn = ns["open_db"]()
    try:
        for key, label in ((_960_A, "alice"), (_960_B, "bob"),
                           (_960_C, "cleo")):
            conn.execute(
                "INSERT INTO accounts (account_key, provider, natural_id,"
                " label) VALUES (?, 'claude', ?, ?)", (key, label, label))
        conn.execute(
            "INSERT INTO week_reset_events (detected_at_utc,"
            " old_week_end_at, new_week_end_at, effective_reset_at_utc,"
            " account_key) VALUES ('2026-04-29T06:00:00Z', ?, ?,"
            " '2026-04-29T06:00:00Z', ?)",
            (_960_WEEK[1], _960_WEEK[1], _960_B))
        for key, percent, captured in (
                (_960_B, 41.0, "2026-04-30T10:45:00Z"),
                (_960_A, 21.0, "2026-04-30T11:00:00Z")):
            conn.execute(
                "INSERT INTO weekly_usage_snapshots (week_start_date,"
                " week_end_date, week_start_at, week_end_at,"
                " captured_at_utc, weekly_percent, weekly_observation_held,"
                " account_key, payload_json) VALUES ('2026-04-27',"
                " '2026-05-04', ?, ?, ?, ?, 0, ?, '{}')",
                (*_960_WEEK, captured, percent, key))
        conn.commit()
    finally:
        conn.close()
    cache = ns["open_cache_db"]()
    try:
        for mid, ts, usd, key, project in (
                ("a1", "2026-04-29T12:00:00Z", 6.0, _960_A, "/w/alpha"),
                ("a2", "2026-04-30T10:30:00Z", 4.5, _960_A, "/w/alpha"),
                # Before Bob's credit: the nominal week holds it, his does not.
                ("b0", "2026-04-28T12:00:00Z", 99.0, _960_B, "/w/before"),
                ("b1", "2026-04-29T12:00:00Z", 30.0, _960_B, "/w/bravo"),
                # 29 April in UTC, 30 April in Tokyo.
                ("b2", "2026-04-29T23:30:00Z", 11.0, _960_B, "/w/beacon")):
            path = f"/p/{mid}.jsonl"
            cache.execute(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, msg_id, req_id, input_tokens,"
                " output_tokens, cache_create_tokens, cache_read_tokens,"
                " cost_usd_raw, account_key) VALUES (?, 0, ?,"
                " 'claude-opus-4-7', ?, ?, 10, 100, 0, 0, ?, ?)",
                (path, ts, mid, "r-" + mid, usd, key))
            cache.execute(
                "INSERT INTO session_files (path, size_bytes, mtime_ns,"
                " last_byte_offset, last_ingested_at, session_id,"
                " project_path) VALUES (?, 1, 1, 1, '2026-04-30T11:00:00Z',"
                " ?, ?)", (path, "s-" + mid, project))
        cache.commit()
    finally:
        cache.close()


class _960Share:
    """A dashboard serving a real two-reading build of `_960_seed`, beside a
    decorated Codex state, with every snapshot handed to the kernel kept."""

    def __init__(self, ns, tmp_path, monkeypatch):
        self.ns = ns
        self.server, self.thread = _boot(ns, tmp_path, monkeypatch)
        _960_seed(ns)
        self.set_now(monkeypatch, _960_NOW)
        snap = ns["_tui_build_snapshot"](
            now_utc=_960_NOW, skip_sync=True, display_tz_pref_override="utc",
            precompute_envelope=True, runtime_bind="127.0.0.1")
        assert {c.account_key: c.state for c in snap.claude_account_weeks} \
            == {_960_A: "available", _960_B: "available",
                _960_C: "no_current_reading"}, "precondition"
        served = ns["DashboardHTTPHandler"].snapshot_ref.get()
        claude, codex = (served.source_bundle.sources[s]
                         for s in ("claude", "codex"))
        scoped = _state("codex", _960_NOW, total_cost=77.25).data
        codex = replace(codex, data={
            **codex.data, "account_scopes": {_960_CODEX: scoped}})
        snap.source_bundle = SourceDashboardBundle(
            source_schema_version=SOURCE_SCHEMA_VERSION,
            default_source="claude",
            source_order=("claude", "codex", "all"),
            sources={"claude": claude, "codex": codex,
                     "all": compose_all_state(claude, codex)})
        self.publish(snap)
        self.kernel = []
        lib = ns["_share_load_lib"]()
        real_render, real_compose = lib.render, lib.compose

        def render(snapshot, **kwargs):
            self.kernel.append((snapshot,))
            return real_render(snapshot, **kwargs)

        def compose(sections, **kwargs):
            self.kernel.append(tuple(s.snap for s in sections))
            return real_compose(sections, **kwargs)

        monkeypatch.setattr(lib, "render", render)
        monkeypatch.setattr(lib, "compose", compose)

    def set_now(self, monkeypatch, moment):
        monkeypatch.setitem(self.ns, "_share_now_utc", lambda: moment)
        monkeypatch.setenv(
            "CCTALLY_AS_OF", moment.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def publish(self, snap):
        self.snap = snap
        self.ns["DashboardHTTPHandler"].snapshot_ref = (
            self.ns["_SnapshotRef"](snap))

    def recipe(self, claude_account, *, panel="current-week",
               template="current-week-detail", source="claude", options=None,
               **extra):
        return {
            "panel": panel, "template_id": template, "source": source,
            "options": {"format": "md", "theme": "light",
                        "reveal_projects": False, "display_tz": "Etc/UTC",
                        **(options or {})},
            "claude_account": claude_account, **extra}

    def render(self, *args, **kwargs):
        return _request(self.server, "POST", "/api/share/render",
                        self.recipe(*args, **kwargs))

    def compose(self, *recipes):
        return _request(self.server, "POST", "/api/share/compose", {
            "title": "t", "theme": "light", "format": "md",
            "no_branding": False, "reveal_projects": False,
            "sections": [{"snapshot": r} for r in recipes]})


@pytest.fixture
def share960(monkeypatch, tmp_path):
    share = _960Share(load_script(), tmp_path, monkeypatch)
    yield share
    stop(share.server, share.thread)


def _960_facts(snapshot):
    """The figures one built Current Week section states."""
    return {
        "projects": {r.cells["project"].label: r.cells["cost"].usd
                     for r in snapshot.rows},
        "daily": [(p.x_label, p.y_value) for p in snapshot.chart.points],
        "totals": {t.label: t.value for t in snapshot.totals},
        "period": (snapshot.period.start, snapshot.period.end),
    }


def _960_assert_bob(snapshot, daily):
    from _lib_forecast import corrected_percent_point
    facts = _960_facts(snapshot)
    assert facts["projects"] == {"/w/bravo": 30.0, "/w/beacon": 11.0}
    assert facts["daily"] == daily
    assert sum(cost for _day, cost in facts["daily"]) == pytest.approx(41.0)
    assert facts["totals"] == {
        "$ spent": "$41.00", "% used": "41.0%",
        "$/% rate": f"${41.0 / corrected_percent_point(41.0):.3f}",
        "Days remaining": "3.5"}
    assert facts["period"] == (
        dt.datetime(2026, 4, 29, 6, tzinfo=UTC),
        dt.datetime(2026, 5, 4, tzinfo=UTC)), (
        "the credit's effective start, not the nominal seven days")


@pytest.mark.parametrize("template", [
    "current-week-recap", "current-week-visual", "current-week-detail"])
@pytest.mark.parametrize("zone, daily", [
    ("Etc/UTC", [("2026-04-29", 41.0), ("2026-04-30", 0.0)]),
    ("Asia/Tokyo", [("2026-04-29", 30.0), ("2026-04-30", 11.0)]),
])
def test_960_a_focused_claude_share_is_that_accounts_only(
        share960, template, zone, daily):
    """#960 A8. Detects: a share focused on Bob built from the owner's card,
    the merged daily rows or projects, his spend before the credit, days
    grouped in another zone, or a seven-day period from the nominal start."""
    status, result = share960.render(
        _960_B, template=template, options={"display_tz": zone})
    assert status == 200, result
    (snapshot,), = share960.kernel
    if template == "current-week-detail":
        _960_assert_bob(snapshot, daily)
    facts = _960_facts(snapshot)
    assert facts["daily"] == daily
    assert facts["period"][0] == dt.datetime(2026, 4, 29, 6, tzinfo=UTC)
    assert "2026-04-29" in result["body"] and "2026-04-27" not in result["body"]
    for leaked in (_960_A, _960_B, "alpha", "before", "bob", "21.0%"):
        assert leaked not in result["body"], leaked
    meta = result["snapshot"]
    assert (meta["claude_account"], meta["claude_account_label"]) == (
        _960_B, "Account B")
    assert "account" not in meta


def test_960_both_focuses_scope_their_own_half_under_all(share960):
    """#960 A8. Detects: the Claude focus dropped or applied to the Codex
    half (or the reverse) when both are set under All."""
    status, result = share960.render(
        _960_B, source="all", account=_960_CODEX,
        options={"reveal_projects": True})
    assert status == 200, result
    (claude, codex), = share960.kernel
    _960_assert_bob(claude, [("2026-04-29", 41.0), ("2026-04-30", 0.0)])
    assert "$77.25" in result["body"] and "$2.00" not in result["body"]
    assert codex.source == "codex"
    meta = result["snapshot"]
    assert (meta["account"], meta["claude_account"],
            meta["claude_account_label"]) == (_960_CODEX, _960_B, "bob")


def test_960_an_unfocused_share_describes_the_account_its_modal_shows(
        share960):
    """#960 A7. Detects: a report opened under All accounts that states one
    account's spend and percentage over every account's days and projects, a
    null qualifier treated as a focus, or an echoed key nobody asked for."""
    status, focused_null = share960.render(None)
    assert status == 200
    payload = share960.recipe(None)
    del payload["claude_account"]
    status, absent = _request(
        share960.server, "POST", "/api/share/render", payload)
    assert status == 200
    assert absent["body"] == focused_null["body"]
    assert absent["snapshot"]["data_digest"] == \
        focused_null["snapshot"]["data_digest"]
    assert "claude_account" not in absent["snapshot"]
    facts = _960_facts(share960.kernel[0][0])
    assert facts["projects"] == {"/w/alpha": 10.5}
    assert sum(cost for _day, cost in facts["daily"]) == pytest.approx(10.5)
    assert (facts["totals"]["$ spent"], facts["totals"]["% used"]) == (
        "$10.50", "21.0%")
    assert "_Account A_" in absent["body"] and "alice" not in absent["body"]


def test_960_an_unfocused_share_survives_a_failed_account_read(share960):
    """#960 A7. Detects: a report nobody scoped refused, or one naming an
    account it does not describe, because the card owner's own read failed."""
    built = share960.snap
    share960.publish(replace(built, claude_account_weeks=tuple(
        replace(c, state="build_failed", current_week=None)
        for c in built.claude_account_weeks)))
    status, result = share960.render(None)
    assert status == 200
    assert share960.kernel[0][0].subtitle is None
    assert "Account" not in result["body"]


@pytest.mark.parametrize("reveal", [False, True])
def test_960_each_scoped_section_names_its_account(share960, reveal):
    """#960 A7. Detects: two accounts' sections of one report that cannot be
    told apart, or a real account label printed because project names, the
    only thing the toggle mentions, were revealed."""
    recipes = [share960.recipe(key, options={"reveal_projects": reveal})
               for key in (_960_A, _960_B)]
    status, result = _request(share960.server, "POST", "/api/share/compose", {
        "title": "t", "theme": "light", "format": "md", "no_branding": False,
        "reveal_projects": reveal,
        "sections": [{"snapshot": recipe} for recipe in recipes]})
    assert status == 200, result
    assert [s.subtitle for s in share960.kernel[-1]] == [
        "Account A", "Account B"]
    assert "alice" not in result["body"] and "bob" not in result["body"]
    assert ("bravo" in result["body"]) is reveal


_960_REFUSED = {
    "code": "source_capability_unavailable",
    "error": "source capability unavailable"}


@pytest.mark.parametrize("claude_account, kwargs", [
    pytest.param("e" * 32, {}, id="unknown"),
    pytest.param("*", {}, id="every-account"),
    pytest.param("unattributed", {}, id="unattributed"),
    pytest.param(_960_C, {}, id="no-reading"),
    pytest.param("bob", {}, id="not-a-key"),
    pytest.param(7, {}, id="not-a-string"),
    pytest.param(_960_B, {"source": "codex"}, id="codex-source"),
    pytest.param(_960_B, {"panel": "trend", "template": "trend-recap"},
                 id="another-panel"),
])
def test_960_a_claude_account_the_server_cannot_serve_is_refused(
        share960, claude_account, kwargs):
    """#960 A8. Detects: a qualifier the server cannot honor answered with
    the owner's figures, by render or by compose."""
    assert share960.render(claude_account, **kwargs) == (400, _960_REFUSED)
    assert share960.compose(share960.recipe(claude_account, **kwargs)) == (
        400, _960_REFUSED)
    assert share960.kernel == []


def test_960_a_child_the_snapshot_no_longer_answers_for_is_refused(
        share960, monkeypatch):
    """#960 A8. Detects: a share of a failed read, of a cycle that ended
    after the build, or of a key captured before decoration disappeared."""
    built = share960.snap
    for children in (
            tuple(replace(c, state="build_failed", current_week=None)
                  if c.account_key == _960_B else c
                  for c in built.claude_account_weeks), ()):
        share960.publish(replace(built, claude_account_weeks=children))
        assert share960.render(_960_B) == (400, _960_REFUSED)
    share960.publish(built)
    end = dt.datetime(2026, 5, 4, tzinfo=UTC)
    share960.set_now(monkeypatch, end - dt.timedelta(seconds=1))
    assert share960.render(_960_B)[0] == 200
    share960.set_now(monkeypatch, end)
    assert share960.render(_960_B) == (400, _960_REFUSED)


@pytest.mark.parametrize("streaming", [False, True])
def test_960_a_store_the_fold_cannot_read_refuses_the_share(
        share960, monkeypatch, streaming):
    """#960 A8. Detects: an unreadable cache answered with an empty $0.00
    week for a focused account; #1179: or, once its rows stream, with a
    server error."""
    import sqlite3
    import _cctally_core
    import _cctally_dashboard as dash

    def unavailable(*_a, **_k):
        if streaming:
            raise sqlite3.OperationalError("disk I/O error")
        raise _cctally_core.StoreUnavailable("maintenance")

    monkeypatch.setattr(dash, "get_claude_session_entries", unavailable)
    assert share960.render(_960_B) == (400, _960_REFUSED)


@pytest.mark.parametrize("when", ["held-after-a-failed-walk",
                                  "refilling-before", "refilling-between"])
def test_960_a_refill_never_yields_a_partial_focused_share(
        share960, monkeypatch, when):
    """#960 A8. Detects: a share whose figures agree with each other but
    cover half-refilled rows, in particular a refill that starts between the
    early check and the fold's first row."""
    import sqlite3
    import _cctally_core
    import _cctally_db as db
    import _cctally_read_model_serving as serving

    def start_refill():
        # Another process's writer: this thread may hold query authority only.
        conn = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH), timeout=10)
        try:
            assert db.accounting_rebuild_transition(conn, "claude"), (
                "precondition: an armed store")
            conn.commit()
        finally:
            conn.close()

    import _cctally_read_model_owner as owner
    conn = share960.ns["open_cache_db"]()
    try:
        assert owner.arm_owner_phase(conn).armed
    finally:
        conn.close()
    assert share960.render(_960_B)[0] == 200, "precondition: servable"
    share960.kernel.clear()
    if when == "held-after-a-failed-walk":
        monkeypatch.setattr(
            serving, "failed_providers", lambda: frozenset({"claude"}))
    elif when == "refilling-before":
        start_refill()
    else:
        early = serving.refuse_rebuilding

        def then_refill(providers):
            early(providers)
            start_refill()

        monkeypatch.setattr(serving, "refuse_rebuilding", then_refill)
    warning = (serving.FAILED_WARNING if when == "held-after-a-failed-walk"
               else serving.UNAVAILABLE_WARNING)
    assert share960.render(_960_B) == (503, serving.rebuilding_body(warning))
    assert share960.kernel == []


def test_960_a_stale_child_carries_the_evidence_note(share960):
    """#960 A8. Detects: the staleness note read from the owner's card."""
    built = share960.snap

    def label(value):
        share960.publish(replace(built, claude_account_weeks=tuple(
            replace(c, current_week=replace(
                c.current_week, freshness_label=value))
            if c.account_key == _960_B else c
            for c in built.claude_account_weeks)))
        status, result = share960.render(_960_B)
        assert status == 200
        return "stale provider-cycle evidence" in result["body"]

    assert label("stale") and not label("fresh")


def test_960_the_claude_account_is_part_of_the_digest(share960):
    """#960 A8. Detects: two focuses with equal content sharing one digest,
    so a basket section stays "current" after its account changed."""
    import _cctally_dashboard_share as share
    inputs = [
        share._share_digest_input(
            panel="current-week", template_id="current-week-recap",
            source="claude", snapshots=(), claude_account=key)
        for key in (None, _960_A, _960_B)]
    assert inputs[0] == {
        "panel": "current-week", "template_id": "current-week-recap",
        "source": "claude", "snapshots": []}
    assert len({json.dumps(i, sort_keys=True) for i in inputs}) == 3
    assert share._SHARE_DATA_DIGEST_VERSION == 4


def test_960_a_basket_section_keeps_its_claude_account(share960):
    """#960 A8. Detects: a composed document that drops one section's
    account, or reports the section as drifted against its own preview."""
    recipes = []
    for key in (_960_A, _960_B):
        status, result = share960.render(key)
        assert status == 200
        meta = result["snapshot"]
        recipes.append(share960.recipe(
            key, data_digest_at_add=meta["data_digest"],
            data_digest_version_at_add=meta["data_digest_version"]))
    share960.kernel.clear()
    status, composed = share960.compose(*recipes)
    assert status == 200, composed
    (alice, bob), = share960.kernel
    assert _960_facts(alice)["projects"] == {"/w/alpha": 10.5}
    _960_assert_bob(bob, [("2026-04-29", 41.0), ("2026-04-30", 0.0)])
    assert [r["drift_detected"]
            for r in composed["snapshot"]["section_results"]] == [False, False]
    recipes[0]["claude_account"] = _960_B
    status, composed = share960.compose(*recipes)
    assert [r["drift_detected"]
            for r in composed["snapshot"]["section_results"]] == [True, False]


def test_960_history_keeps_the_claude_account(share960):
    """#960 A8. Detects: a recent share that replays unqualified, in either
    row shape, and a stored recipe that every replay would refuse."""
    def post(payload):
        return _request(share960.server, "POST", "/api/share/history", payload)

    row = {**share960.recipe(_960_B), "format": "md", "destination": "copy"}
    status, stored = post(row)
    assert (status, stored["claude_account"]) == (200, _960_B)
    composed = {"kind": "composed", "composite": {"title": "t"},
                "sections": [share960.recipe(_960_B),
                             share960.recipe(None)]}
    status, stored = post(composed)
    assert status == 200, stored
    assert [s.get("claude_account") for s in stored["sections"]] == [
        _960_B, None]
    assert "claude_account" not in stored["sections"][1]
    _status, listed = _request(share960.server, "GET", "/api/share/history")
    assert listed["history"][0]["claude_account"] == _960_B
    assert listed["history"][1]["sections"] == stored["sections"]

    assert post({**row, "source": "codex"}) == (400, _960_REFUSED)
    assert post({**composed, "claude_account": _960_B})[0] == 400
    composed["sections"][0]["panel"] = "trend"
    composed["sections"][0]["template_id"] = "trend-recap"
    status, refused = post(composed)
    assert (status, refused["field"]) == (400, "sections[0].claude_account")


# ── #1179: a share is refused when a read behind it failed ───────────────
#
# A failed panel read leaves an empty list, so the artifact stated $0.00 (or
# listed no project) for a period whose rows exist.

_1179_NOW = dt.datetime(2026, 7, 16, 12, tzinfo=UTC)
_1179_REFUSED = (400, {"code": "source_capability_unavailable",
                       "error": "source capability unavailable"})


def _1179_both(server, source, panel, *, options=None):
    """One recipe's answer from both routes that build a share."""
    recipe = {
        "panel": panel, "template_id": f"{panel}-recap", "source": source,
        "options": {"format": "md", "theme": "light",
                    "reveal_projects": False, "display_tz": "Etc/UTC",
                    **(options or {})}}
    return (
        _request(server, "POST", "/api/share/render", recipe),
        _request(server, "POST", "/api/share/compose", {
            "title": "t", "theme": "light", "format": "md",
            "no_branding": False, "reveal_projects": False,
            "sections": [{"snapshot": recipe}]}))


def _1179_publish(ns, *, legacy=(), codex=((), ()), **panels):
    """Serve ``panels`` with these failed reads recorded beside them."""
    _s3_replace_source(ns, "codex", replace(
        _s3_codex_state(ns), panel_read_failures=codex))
    snap = replace(
        ns["DashboardHTTPHandler"].snapshot_ref.get(),
        panel_read_failures=tuple(legacy), **panels)
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)


@pytest.fixture
def share1179(monkeypatch, tmp_path):
    ns = load_script()
    server, thread = _boot(ns, tmp_path, monkeypatch)
    monkeypatch.setitem(ns, "_share_now_utc", lambda: _1179_NOW)
    # The artifact's `generated_at` is a clock of its own, in whole seconds:
    # unpinned, two equal reports differ when a second passes between them.
    monkeypatch.setenv("CCTALLY_AS_OF", _1179_NOW.isoformat())
    yield ns, server
    stop(server, thread)


_1179_CHILD = ((), (("a" * 32, ("blocks",)),))


@pytest.mark.parametrize("source, panel, failures, refused", [
    ("claude", "blocks", {"legacy": ("blocks",)}, True),
    # The report lists the daily rows beside the card's figures.
    ("claude", "current-week", {"legacy": ("daily",)}, True),
    ("codex", "trend", {"codex": (("weekly",), ())}, True),
    ("codex", "current-week", {"codex": (("weekly",), ())}, True),
    # The merged Blocks list is the union of the accounts'.
    ("codex", "blocks", {"codex": _1179_CHILD}, True),
    ("all", "daily", {"legacy": ("daily",)}, True),
    ("all", "weekly", {"codex": (("weekly",), ())}, True),
    ("claude", "sessions", {}, False),
    ("claude", "daily", {"legacy": ("blocks",),
                         "codex": (("weekly",), ())}, False),
    ("codex", "daily", {"legacy": ("daily",),
                        "codex": (("weekly",), ())}, False),
])
def test_1179_a_share_of_a_failed_read_is_refused(
        share1179, source, panel, failures, refused):
    """Detects: a zero or empty report exported for a panel that says its
    data could not be read; or a healthy panel, a genuinely empty one
    included, refused for some other panel's or provider's failure."""
    ns, server = share1179
    _1179_publish(ns, **failures)
    for answer in _1179_both(server, source, panel):
        if refused:
            assert answer == _1179_REFUSED
        else:
            assert answer[0] == 200, answer


@pytest.mark.parametrize("source", ["claude", "codex", "all"])
def test_1179_a_past_period_is_judged_by_its_own_reads(
        share1179, monkeypatch, source):
    """Detects: a past period that could not be read answered with an empty
    report or a bare server error, and one that was read again refused for
    the current period's failure."""
    import sqlite3
    ns, server = share1179
    past = {"period": {"kind": "previous"}}
    share = __import__("sys").modules["_cctally_dashboard_share"]
    fresh = {"state": _s3_codex_state(ns)}
    monkeypatch.setattr(share, "_share_codex_state_for_period",
                        lambda *_a, **_k: fresh["state"])
    _1179_publish(ns, legacy=("weekly",), codex=(("weekly",), ()))
    for answer in _1179_both(server, source, "weekly", options=past):
        assert answer[0] == 200, answer

    _1179_publish(ns)
    if source != "claude":
        fresh["state"] = replace(
            fresh["state"], panel_read_failures=(("weekly",), ()))
        for answer in _1179_both(server, source, "weekly", options=past):
            assert answer == _1179_REFUSED
        fresh["state"] = replace(
            fresh["state"], panel_read_failures=((), ()))
    if source != "codex":
        failed = []

        def unreadable(*_a, **_k):
            failed.append(True)
            raise sqlite3.OperationalError("1179 fault")

        monkeypatch.setitem(ns, "_dashboard_build_weekly_periods", unreadable)
        for answer in _1179_both(server, source, "weekly", options=past):
            assert answer == _1179_REFUSED
        assert len(failed) == 2


def _1179_rows(panel):
    """One priced row for a Claude panel whose report lists its projects."""
    start = _1179_NOW - dt.timedelta(hours=2)
    models = [{"model": "claude-opus-4-7", "cost_usd": 3.0}]
    return {
        "daily": {"daily_panel": [SimpleNamespace(
            date="2026-07-16", cost_usd=3.0, models=models)]},
        "monthly": {"monthly_periods": [SimpleNamespace(
            label="2026-07", cost_usd=3.0, models=models)]},
        "blocks": {"blocks_panel": [SimpleNamespace(
            start_at=start.isoformat(),
            end_at=(start + dt.timedelta(hours=5)).isoformat(),
            cost_usd=3.0, is_active=True, cost_basis=None,
            last_observed_at=None)]},
    }[panel]


@pytest.mark.parametrize("panel, read", [
    ("daily", "projects"), ("daily", "projects per day"),
    ("monthly", "projects"), ("blocks", "projects"),
    ("blocks", "projects per block"),
])
def test_1179_a_share_never_omits_projects_it_could_not_read(
        share1179, monkeypatch, panel, read):
    """Detects: a report whose total has a cost while its project list is
    silently empty. Each breakdown swallowed its own failed read, and the
    refusal is a ValueError, which the panels' date guards caught."""
    import sqlite3
    import sys
    ns, server = share1179
    _1179_publish(ns, **_1179_rows(panel))
    dash = sys.modules["_cctally_dashboard"]
    real = dash.get_claude_session_entries
    fault = {"on": False, "failed": 0}

    def entries(*args, **kwargs):
        folded = "consume" in kwargs    # only the panel-wide list folds
        if fault["on"] and folded is (read == "projects"):
            fault["failed"] += 1
            raise sqlite3.OperationalError("1179 fault")
        return real(*args, **kwargs)

    monkeypatch.setattr(dash, "get_claude_session_entries", entries)
    healthy = [body["body"] for status, body in
               _1179_both(server, "claude", panel) if status == 200]
    assert len(healthy) == 2 and "$3.00" in healthy[0]
    fault["on"] = True
    for answer in _1179_both(server, "claude", panel):
        assert answer == _1179_REFUSED
    assert fault["failed"] == 2
    fault["on"] = False
    assert _1179_both(server, "claude", panel)[0][1]["body"] == healthy[0]


def test_1179_the_older_share_refusals_keep_their_own_answers(
        share1179, monkeypatch):
    """Detects: an invalid period or a refill in progress, each of which
    tells the reader what to do, answered with the generic refusal."""
    import _cctally_read_model_serving as serving
    ns, server = share1179
    _1179_publish(ns, legacy=("weekly",), codex=(("weekly",), ()))
    for status, body in _1179_both(
            server, "all", "weekly", options={"period": {"kind": "bogus"}}):
        assert status == 400 and body["field"].endswith("options.period.kind")

    monkeypatch.setattr(
        serving, "failed_providers", lambda: frozenset({"codex"}))
    for answer in _1179_both(
            server, "all", "weekly", options={"period": {"kind": "previous"}}):
        assert answer == (503, serving.rebuilding_body(serving.FAILED_WARNING))


def test_1179_a_focused_report_ignores_the_merged_daily_failure(share960):
    """Detects: an account's own report, priced from its own entries, refused
    because the merged daily rows failed; or an unscoped one that lists those
    rows exported without them."""
    share960.publish(replace(share960.snap, panel_read_failures=("daily",)))
    for account in (_960_B, None):    # None: the card owner's own report
        assert share960.render(account)[0] == 200
        assert share960.compose(share960.recipe(account))[0] == 200
    share960.publish(replace(share960.snap, claude_account_weeks=()))
    assert share960.render(None) == _1179_REFUSED
    assert share960.compose(share960.recipe(None)) == _1179_REFUSED


@pytest.mark.parametrize("own", [True, False])
def test_1179_a_focused_codex_share_is_judged_by_its_own_reads(share960, own):
    """Detects: one Codex account's zero report exported because only the
    provider's list was checked, or its healthy report refused because the
    provider's or another account's read failed."""
    failures = (("weekly",), ()) if not own else (
        (), ((_960_CODEX, ("weekly",)),))
    _s3_replace_source(share960.ns, "codex", replace(
        _s3_codex_state(share960.ns), panel_read_failures=failures))
    recipe = share960.recipe(
        None, source="codex", panel="weekly", template="weekly-recap",
        account=_960_CODEX)
    for status, body in (
            _request(share960.server, "POST", "/api/share/render", recipe),
            share960.compose(recipe)):
        assert ((status, body) == _1179_REFUSED) if own else status == 200


def _1230_forecast(share):
    """#960 plus enough non-held readings for both accounts to project."""
    from test_five_hour_block_envelope import _960_raw_snapshot
    conn = share.ns["open_db"]()
    try:
        for key, previous in ((_960_A, 17), (_960_B, 11)):
            _960_raw_snapshot(conn, key, week=_960_WEEK, percent=2,
                              captured="2026-04-29T06:30:00Z")
            _960_raw_snapshot(conn, key, week=_960_WEEK, percent=previous,
                              captured="2026-04-29T11:00:30Z")
    finally:
        conn.close()
    snap = share.ns["_tui_build_snapshot"](
        now_utc=_960_NOW, skip_sync=True, display_tz_pref_override="utc",
        precompute_envelope=True, runtime_bind="127.0.0.1")
    bundle = share.snap.source_bundle
    claude = _state("claude", _960_NOW, total_cost=999,
                    budget={"status": _S5_SHARE_BUDGET_STATUS})
    share.publish(replace(snap, panel_read_failures=("forecast",),
                          source_bundle=replace(bundle, sources={
                              **bundle.sources, "claude": claude})))


def test_1230_scoped_forecast_artifacts_and_basket_keep_both_identities(share960):
    _1230_forecast(share960)
    histories = []
    for template in ("forecast-recap", "forecast-visual", "forecast-detail"):
        options = dict(panel="forecast", template=template,
                       options={"reveal_projects": True})
        status, result = share960.render(_960_B, **options)
        assert status == 200, result
        body = result["body"]
        assert "Account B" in body and _960_B not in body and "bob" not in body
        assert "$41.00" in body and "$38.50" not in body and "$10.50" not in body
        elapsed = 29 + 30 / 3600
        left = 114 - elapsed
        for value in (41, 40.5 * 114 / elapsed, 40.5 + 30 / 24 * left):
            assert f"{value:.1f}%" in body
        for target in (90, 100):
            assert f"${(target - 40.5) * 41 / 40.5 * 24 / left:.2f}" in body
        assert "meter" in body.lower() and "cap" in body.lower()
        assert share960.kernel[-1][0].chart.points[0].y_value == pytest.approx(40.5)
        assert result["snapshot"]["claude_account"] == _960_B
        assert result["snapshot"]["source"] == "claude"
    for key, scope in ((_960_A, {}), (_960_B, {"source": "all", "account": _960_CODEX})):
        recipe = share960.recipe(key, panel="forecast", template="forecast-recap", **scope)
        histories.append(recipe)
    status, result = share960.compose(*histories)
    assert status == 200, result
    a, b = result["snapshot"]["section_results"]
    assert a["source"] == "claude" and a["claude_account"] == _960_A and "account" not in a
    assert (b["source"], b["claude_account"], b["account"]) == ("all", _960_B, _960_CODEX)
    assert "$10.50" in result["body"] and "$41.00" in result["body"]
    status, history = _request(share960.server, "POST", "/api/share/history", {
        "kind": "composed", "composite": {"title": "t"}, "sections": histories})
    assert status == 200, history
    assert [s["claude_account"] for s in history["sections"]] == [_960_A, _960_B]
    assert history["sections"][1]["account"] == _960_CODEX


def test_1230_unservable_forecasts_never_reach_the_renderer(share960, monkeypatch):
    _1230_forecast(share960)
    built = share960.snap
    for key, fields in ((_960_C, {}), (_960_B, {"forecast_failed": True}),
                        (_960_B, {"forecast_view": None}), (_960_B, {})):
        if fields:
            share960.publish(replace(built, claude_account_weeks=tuple(
                replace(c, **fields) if c.account_key == key else c
                for c in built.claude_account_weeks)))
        elif key == _960_B:
            share960.publish(built)
            share960.set_now(monkeypatch, dt.datetime(2026, 5, 4, tzinfo=UTC))
        kwargs = dict(panel="forecast", template="forecast-recap")
        assert share960.render(key, **kwargs) == (400, _960_REFUSED)
        assert share960.compose(share960.recipe(key, **kwargs)) == (400, _960_REFUSED)
    assert share960.kernel == []


def test_1230_scoped_share_preserves_calibrated_cap_and_missing_recent(share960):
    """No meter pace can be projected at a censored reading, even with a fit."""
    _1230_forecast(share960)
    built = share960.snap
    bob = next(c for c in built.claude_account_weeks if c.account_key == _960_B)
    view = bob.forecast_view
    inputs = replace(view.output.inputs, p_now=100, p_now_corrected=None,
                     right_censored=True, calibrated_projection_pct=118.75,
                     calibrated_withheld_code=None, calibrated_consumption_pct=31,
                     calibrated_headroom_pct=69)
    fc = share960.ns["_compute_forecast"](inputs, [100, 90])
    capped = replace(view, output=fc, dashboard_verdict="capped",
                     week_avg_projection_pct=118.75, recent_24h_projection_pct=None,
                     budget_100_per_day_usd=None, budget_90_per_day_usd=None)
    for focused, stale in ((capped, True), (view, False)):
        if not stale:
            focused = replace(view, output=replace(view.output, r_recent=None),
                              recent_24h_projection_pct=None)
        confirmation = _960_NOW - dt.timedelta(seconds=300 if stale else 1)
        card = replace(bob.current_week, used_pct=focused.output.inputs.p_now,
                       latest_weekly_reading_at=confirmation)
        share960.publish(replace(built, claude_account_weeks=tuple(
            replace(c, current_week=card, forecast_view=focused) if c is bob else c
            for c in built.claude_account_weeks)))
        status, result = share960.render(_960_B, panel="forecast", template="forecast-recap")
        assert status == 200, result
        body = result["body"]
        assert ("stale" in body) == stale
        assert "| Recent 24h | n/a |" in body
        if stale:
            assert "118.8%" in body and "calibrated" in body and "capped" in body
            assert share960.kernel[-1][0].chart is None


def test_1230_dual_focus_requires_the_captured_codex_forecast(share960):
    """Never put a merged quota or budget under a captured Codex identity."""
    _1230_forecast(share960)
    kwargs = dict(panel="forecast", template="forecast-recap",
                  source="all", account=_960_CODEX)
    recipe = share960.recipe(_960_B, **kwargs)
    merged = _state("codex", _960_NOW, total_cost=100,
                    quota_histories=(_quota_history(status="ok", projected=87),),
                    budget={"status": _S5_SHARE_BUDGET_STATUS})
    warning = SourceDashboardWarning(
        "codex_account_scope_unresolved", "Account registry unavailable", "accounts")
    _s3_replace_source(share960.ns, "codex", replace(merged, warnings=(warning,)))
    # A request with no Codex focus may still use that published quota.
    status, result = share960.render(_960_B, **{**kwargs, "account": None})
    assert status == 200 and "87.0%" in result["body"]
    share960.kernel.clear()
    assert share960.render(_960_B, **kwargs) == (400, _960_REFUSED)
    assert share960.compose(recipe) == (400, _960_REFUSED)
    assert not share960.kernel

    scope = {"quota": {"histories": (_quota_history(status="ok", projected=63),)}}
    _s3_replace_source(share960.ns, "codex", replace(
        merged, data={**merged.data, "account_scopes": {_960_CODEX: scope}}))
    for status, result in (share960.render(_960_B, **kwargs), share960.compose(recipe)):
        assert status == 200, result
        assert "63.0%" in result["body"] and "87.0%" not in result["body"]
        assert "$38.50" not in result["body"]


def test_1230_focused_export_rechecks_the_served_provider_warning(share960):
    """An already open report and basket observe a later ingest hold."""
    _1230_forecast(share960)
    claude = share960.snap.source_bundle.sources["claude"]
    kwargs = dict(panel="forecast", template="forecast-recap")
    recipe = share960.recipe(_960_B, **kwargs)
    # A failed owner forecast and an unrelated budget warning are harmless.
    unrelated = SourceDashboardWarning("budget_unavailable", "Budget unavailable", "budget")
    _s3_replace_source(share960.ns, "claude", replace(claude, warnings=(unrelated,)))
    assert share960.render(_960_B, **kwargs)[0] == 200
    share960.kernel.clear()
    for warning in (SourceDashboardWarning("source_ingest_contended", "Busy", "ingest"),
                    SourceDashboardWarning("source_build_failed", "Failed", "read_model")):
        _s3_replace_source(share960.ns, "claude", replace(
            claude, warnings=(unrelated, warning)))
        expected = (503, {"code": warning.code, "error": warning.message})
        assert share960.render(_960_B, **kwargs) == expected
        assert share960.compose(recipe) == expected
    assert not share960.kernel


def test_1230_clearing_top_n_keeps_the_forecast_detail_rows(share960):
    _1230_forecast(share960)
    kwargs = dict(panel="forecast", template="forecast-detail")
    assert share960.render(_960_B, **kwargs)[0] == 200
    rows = share960.kernel[-1][0].rows
    assert rows and rows[-1].cells["metric"].text == "2026-05-06"
    kwargs["options"] = {"top_n": None}
    for status, result in (share960.render(_960_B, **kwargs),
                           share960.compose(share960.recipe(_960_B, **kwargs))):
        assert status == 200, result
        assert "2026-05-06" in result["body"]
    assert all(items[0].rows == rows for items in share960.kernel)


def test_1230_thin_single_reading_cannot_be_its_own_prior(share960):
    """One reading supports a week average, never an observed flat day."""
    bob = next(c for c in share960.snap.claude_account_weeks if c.account_key == _960_B)
    view = bob.forecast_view
    assert view.week_avg_projection_pct == pytest.approx(40.5 * 114 / (29 + 30 / 3600))
    assert view.dashboard_verdict == "cap" and view.budget_90_per_day_usd > 0
    assert view.low_confidence and view.output.projection_basis == "corrected-meter"
    assert view.output.inputs.p_24h_ago is None
    assert view.output.r_recent is None and view.recent_24h_projection_pct is None
    for template in ("forecast-recap", "forecast-visual", "forecast-detail"):
        kwargs = dict(panel="forecast", template=template)
        for status, result in (share960.render(_960_B, **kwargs),
                               share960.compose(share960.recipe(_960_B, **kwargs))):
            assert status == 200, result
            body = result["body"]
            assert "Recent 24h n/a" in body and "24 hours" in body
            if template == "forecast-recap":
                assert "| Recent 24h | n/a |" in body


def test_1230_thin_short_history_cannot_inflate_verdict_or_mask_real_zero(share960):
    """A held point cannot qualify a short spike. Bob's flat whole day is real."""
    from test_five_hour_block_envelope import _960_raw_snapshot
    conn = share960.ns["open_db"]()
    try:
        for key, pct, at, held in (
                (_960_A, 1, "2026-04-29T10:00:00Z", 1),
                (_960_A, 2, "2026-04-30T09:00:00Z", 0),
                (_960_A, 9, "2026-04-30T10:00:00Z", 0),
                (_960_B, 41, "2026-04-29T11:00:30Z", 0)):
            _960_raw_snapshot(conn, key, week=_960_WEEK, percent=pct,
                              captured=at, held=held)
    finally:
        conn.close()
    snap = share960.ns["_tui_build_snapshot"](
        now_utc=_960_NOW, skip_sync=True, display_tz_pref_override="utc",
        precompute_envelope=True, runtime_bind="127.0.0.1")
    share960.publish(replace(snap, source_bundle=share960.snap.source_bundle))
    weeks = share960.ns["snapshot_to_envelope"](
        share960.snap, now_utc=_960_NOW)["claude_current_weeks"]
    bob = weeks[_960_B]["forecast"]
    assert bob["explain"]["rates"]["recent_24h_pct_per_hour"] == 0
    assert bob["recent_24h_projection_pct"] == 40.5
    status, result = share960.render(_960_B, panel="forecast", template="forecast-recap")
    assert status == 200 and "| Recent 24h | $0.00 |" in result["body"]
    alice = weeks[_960_A]["forecast"]
    assert alice["verdict"] == "ok"
    assert alice["recent_24h_projection_pct"] is None
    assert alice["explain"]["rates"]["recent_24h_pct_per_hour"] is None
    band = alice["explain"]["forecast"]
    assert band["final_percent_high"] == band["final_percent_low"] == pytest.approx(
        20.5 * 168 / (83 + 30 / 3600), abs=.001)
    assert "no_sample_ge_24h" in band["low_confidence_reasons"]


def test_1230_thin_cycle_start_explains_missing_pace_and_dollars(share960):
    """Neither a zero-length week nor absent dollar evidence supports a rate."""
    from test_five_hour_block_envelope import _960_raw_snapshot
    conn = share960.ns["open_db"]()
    try:
        _960_raw_snapshot(conn, _960_C, percent=0, captured="2026-04-30T11:00:30Z",
                          week=(_960_NOW.isoformat(), "2026-05-07T11:00:30+00:00"))
    finally:
        conn.close()
    snap = share960.ns["_tui_build_snapshot"](
        now_utc=_960_NOW, skip_sync=True, display_tz_pref_override="utc",
        precompute_envelope=True, runtime_bind="127.0.0.1")
    share960.publish(replace(snap, source_bundle=share960.snap.source_bundle))
    cleo = next(c for c in snap.claude_account_weeks if c.account_key == _960_C)
    view = cleo.forecast_view
    assert view.output.inputs.elapsed_hours == 0
    assert view.output.inputs.dollars_per_percent is None
    assert view.output.r_avg is None and view.week_avg_projection_pct is None
    status, result = share960.render(_960_C, panel="forecast", template="forecast-recap")
    assert status == 200, result
    body = result["body"]
    assert "| Avg to-date | n/a |" in body and "| Budget to 90% | n/a |" in body
    assert "elapsed" in body and "dollars per percent" in body
