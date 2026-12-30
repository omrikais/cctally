"""Tests for /api/share/* HTTP endpoints.

Boots the real DashboardHTTPHandler against a tmp-dir-redirected install
and exercises the share endpoints end-to-end (HTTP wire, CSRF gate,
late-imported template registry, kernel render).

Fixture pattern mirrors tests/test_dashboard_api_block.py — minimal
wiring, no seeded entries (empty snapshot suffices for these contracts).
"""
from __future__ import annotations

import json
import pathlib
import sys
import threading
import urllib.error
import urllib.request

import pytest

import _store_snapshot
from conftest import load_script, redirect_paths
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, start, stop


def _start_share_dashboard_server(ns, tmp_path, monkeypatch):
    """Boot DashboardHTTPHandler with an empty snapshot for share endpoint tests.

    Mirrors tests/test_dashboard_api_block.py's `_start_dashboard_server` —
    same TCPServer + daemon-thread idiom — but skips the cache-seeding step
    since /api/share/* endpoints do not read from `cache.db` (panel_data
    comes from `snapshot_ref`, which we wire to an empty snapshot here).
    """
    redirect_paths(ns, monkeypatch, tmp_path)
    sys.path.insert(0, str(pathlib.Path(ns["__file__"]).resolve().parent))
    # #787 / #861: the dashboard's startup owner creates its stores before
    # any route serves; a share request no longer creates one.
    core = ns["_cctally_core"]
    with core.establish_authority("process"):
        _store_snapshot.create_empty_stores("stats", "cache")

    import socketserver
    HandlerCls = ns["DashboardHTTPHandler"]
    SnapshotRef = ns["_SnapshotRef"]
    SSEHub = ns["SSEHub"]

    HandlerCls.snapshot_ref = SnapshotRef(ns["_empty_dashboard_snapshot"]())
    HandlerCls.hub = SSEHub()
    HandlerCls.sync_lock = threading.Lock()
    HandlerCls.run_sync_now = staticmethod(lambda: None)
    HandlerCls.run_sync_now_locked = staticmethod(lambda: None)
    HandlerCls.no_sync = False
    HandlerCls.display_tz_pref_override = None

    srv = socketserver.TCPServer(("127.0.0.1", 0), HandlerCls)
    srv._test_thread = start(srv)
    return srv


@pytest.fixture
def dashboard_server(tmp_path, monkeypatch):
    """Spin up the cctally dashboard server on a random port.

    Yields (port, csrf_token); csrf_token is None for v2 (Origin/Host parity).
    """
    ns = load_script()
    srv = _start_share_dashboard_server(ns, tmp_path, monkeypatch)
    try:
        port = srv.server_address[1]
        yield port, None
    finally:
        stop(srv, srv._test_thread)


# ---------- M1.5 — GET /api/share/templates ----------


def test_share_templates_rejects_unknown_panel(dashboard_server):
    port, _ = dashboard_server
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/templates?panel=alerts",
        headers={"Host": f"127.0.0.1:{port}"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS)
    assert exc.value.code == 400
    body = json.loads(exc.value.read())
    assert "error" in body


# ---------- M1.6 — POST /api/share/render ----------


def _csrf_headers(port):
    return {
        "Host": f"127.0.0.1:{port}",
        "Origin": f"http://127.0.0.1:{port}",
        "Content-Type": "application/json",
    }


def test_share_render_rejects_inverted_custom_range(dashboard_server):
    """end <= start → 400 (spec §6.2: "invalid options: custom-period range inverted")."""
    port, _ = dashboard_server
    req_body = json.dumps({
        "panel": "weekly", "template_id": "weekly-recap",
        "options": {"format": "md", "period": {"kind": "custom",
                                                "start": "2026-05-10",
                                                "end": "2026-05-04"}},
    }).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/render",
        data=req_body, method="POST", headers=_csrf_headers(port),
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS)
    assert exc.value.code == 400
    err = json.loads(exc.value.read())
    assert "after start" in err["error"].lower() or "inverted" in err["error"].lower()


def test_share_render_custom_period_accepted_for_overridable_panels(dashboard_server):
    """`kind='custom'` with a valid range re-builds via DB and renders."""
    port, _ = dashboard_server
    custom = {"kind": "custom", "start": "2026-04-27", "end": "2026-05-04"}
    for panel, tpl in [
        ("weekly", "weekly-recap"),
        ("daily", "daily-recap"),
        ("trend", "trend-recap"),
    ]:
        req_body = json.dumps({
            "panel": panel, "template_id": tpl,
            "options": {"format": "md", "period": custom},
        }).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/share/render",
            data=req_body, method="POST", headers=_csrf_headers(port),
        )
        with urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS) as r:
            assert r.status == 200, f"panel={panel}"


def test_share_render_csrf_blocks_cross_origin(dashboard_server):
    port, _ = dashboard_server
    req_body = json.dumps({"panel": "weekly", "template_id": "weekly-recap",
                            "options": {"format": "md"}}).encode()
    bad_headers = {
        "Host": f"127.0.0.1:{port}",
        "Origin": "http://evil.example",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/render",
        data=req_body, method="POST", headers=bad_headers,
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS)
    assert exc.value.code == 403


# ---------- M2.3 — /api/share/presets CRUD ----------


def test_presets_post_roundtrip_then_get(dashboard_server):
    port, _ = dashboard_server
    payload = {
        "panel": "weekly", "name": "team-monday",
        "template_id": "weekly-recap",
        "options": {"theme": "dark", "format": "md",
                    "reveal_projects": False, "top_n": 5},
    }
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/presets",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={**_csrf_headers(port), "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS) as r:
        post_body = json.loads(r.read())
    assert post_body["panel"] == "weekly"
    assert post_body["name"] == "team-monday"
    assert "saved_at" in post_body

    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/share/presets", timeout=PRESENCE_BACKSTOP_SECONDS,
    ) as r:
        get_body = json.loads(r.read())
    assert get_body["presets"]["weekly"]["team-monday"]["template_id"] == "weekly-recap"
    assert get_body["presets"]["weekly"]["team-monday"]["options"]["theme"] == "dark"


def test_presets_delete_removes_entry(dashboard_server):
    port, _ = dashboard_server
    payload = {"panel": "weekly", "name": "team-monday",
               "template_id": "weekly-recap",
               "options": {"theme": "light", "format": "md"}}
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/presets",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={**_csrf_headers(port), "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS):
        pass
    del_req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/presets/weekly/team-monday",
        method="DELETE",
        headers=_csrf_headers(port),
    )
    with urllib.request.urlopen(del_req, timeout=PRESENCE_BACKSTOP_SECONDS) as r:
        assert r.status == 204
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/share/presets", timeout=PRESENCE_BACKSTOP_SECONDS,
    ) as r:
        body = json.loads(r.read())
    assert body["presets"] == {}


# ---------- #503 S3 §1 — rename is one atomic, server-authoritative op ----
#
# Rename used to be a client-side create-then-delete (`ManagePresetsModal`
# issued savePreset then deletePreset), which rebuilt the record from four
# fields. It therefore dropped `source`, reset `saved_at`, and silently
# overwrote whatever preset already held the target name.


def _presets_post(port, payload, path="/api/share/presets"):
    """POST to a preset endpoint, returning `(status, body)` for 4xx too."""
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={**_csrf_headers(port), "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, (json.loads(raw) if raw else None)


def _presets_get(port):
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/share/presets", timeout=PRESENCE_BACKSTOP_SECONDS,
    ) as r:
        return json.loads(r.read())["presets"]


def _seed_preset(port, name, *, panel="weekly", template_id="weekly-recap",
                 source="codex", theme="dark", overwrite=False):
    status, body = _presets_post(port, {
        "panel": panel, "name": name, "template_id": template_id,
        "source": source, "overwrite": overwrite,
        "options": {"theme": theme, "format": "md"},
    })
    assert status == 200, (status, body)
    return body


def test_presets_rename_preserves_source_and_saved_at(dashboard_server):
    """A1. The record MOVES; nothing reconstructs it, so the fields the
    client never sends survive."""
    port, _ = dashboard_server
    saved = _seed_preset(port, "team-monday", source="codex")
    status, body = _presets_post(port, {
        "panel": "weekly", "from_name": "team-monday",
        "to_name": "team-tuesday",
    }, path="/api/share/presets/rename")
    assert status == 200, (status, body)

    presets = _presets_get(port)["weekly"]
    assert "team-monday" not in presets
    moved = presets["team-tuesday"]
    assert moved["source"] == "codex"
    assert moved["saved_at"] == saved["saved_at"]
    assert moved["template_id"] == "weekly-recap"
    assert moved["options"]["theme"] == "dark"


def test_presets_rename_onto_an_existing_name_conflicts(dashboard_server):
    """A2. Decided under the writer lock, so a stale client preflight cannot
    destroy the target."""
    port, _ = dashboard_server
    _seed_preset(port, "team-monday", source="codex", theme="dark")
    _seed_preset(port, "deep-dive", source="claude", theme="light")

    status, body = _presets_post(port, {
        "panel": "weekly", "from_name": "team-monday", "to_name": "deep-dive",
    }, path="/api/share/presets/rename")
    assert status == 409
    assert body["code"] == "preset_name_conflict"
    assert body["field"] == "to_name"

    presets = _presets_get(port)["weekly"]
    assert set(presets) == {"team-monday", "deep-dive"}
    assert presets["deep-dive"]["source"] == "claude"
    assert presets["team-monday"]["source"] == "codex"


def test_presets_rename_with_overwrite_replaces_and_removes_the_source(
    dashboard_server,
):
    port, _ = dashboard_server
    moving = _seed_preset(port, "team-monday", source="codex", theme="dark")
    _seed_preset(port, "deep-dive", source="claude", theme="light")

    status, body = _presets_post(port, {
        "panel": "weekly", "from_name": "team-monday", "to_name": "deep-dive",
        "overwrite": True,
    }, path="/api/share/presets/rename")
    assert status == 200, (status, body)

    presets = _presets_get(port)["weekly"]
    assert set(presets) == {"deep-dive"}
    assert presets["deep-dive"]["source"] == "codex"
    assert presets["deep-dive"]["saved_at"] == moving["saved_at"]


def test_presets_self_rename_is_rejected_and_keeps_the_record(dashboard_server):
    """A2's second half: a move-then-delete on one key deletes the record."""
    port, _ = dashboard_server
    _seed_preset(port, "team-monday", source="codex")
    status, body = _presets_post(port, {
        "panel": "weekly", "from_name": "team-monday",
        "to_name": "team-monday",
    }, path="/api/share/presets/rename")
    assert status == 400
    assert body["field"] == "to_name"

    presets = _presets_get(port)["weekly"]
    assert presets["team-monday"]["source"] == "codex"


@pytest.mark.parametrize("path", ("/api/share/presets",))
def test_preset_mutations_reject_non_boolean_overwrite(
    dashboard_server, path,
):
    """A truthy JSON string must not bypass either conflict gate."""
    port, _ = dashboard_server
    _seed_preset(port, "team-monday", source="codex", theme="dark")
    _seed_preset(port, "deep-dive", source="claude", theme="light")
    payload = (
        {
            "panel": "weekly", "name": "team-monday",
            "template_id": "weekly-recap", "source": "claude",
            "options": {"theme": "light", "format": "html"},
            "overwrite": "false",
        }
        if path.endswith("presets") else
        {
            "panel": "weekly", "from_name": "team-monday",
            "to_name": "deep-dive", "overwrite": "false",
        }
    )

    status, body = _presets_post(port, payload, path=path)

    assert status == 400, body
    assert body["field"] == "overwrite"
    presets = _presets_get(port)["weekly"]
    assert presets["team-monday"]["source"] == "codex"
    assert presets["deep-dive"]["source"] == "claude"


def test_presets_post_csrf_gate(dashboard_server):
    """POST without matching Origin returns 403."""
    port, _ = dashboard_server
    payload = {"panel": "weekly", "name": "x", "template_id": "weekly-recap",
               "options": {}}
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/presets",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Origin": "http://evil.example.com",
                 "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS)
        raised = None
    except urllib.error.HTTPError as e:
        raised = e
    assert raised is not None and raised.code == 403


# ---------- M3.2 — POST /api/share/compose ----------


def _compose_request(port: int, sections: list[dict], **overrides):
    payload = {
        "title": "Test compose",
        "theme": "light",
        "format": "html",
        "no_branding": False,
        "reveal_projects": False,
        "sections": sections,
    }
    payload.update(overrides)
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/compose",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={**_csrf_headers(port), "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


_CURRENT_DIGEST_VERSION = object()


def _section_recipe(panel: str, template_id: str, digest: str = "sha256:fake",
                    digest_version: "int | None | object" = _CURRENT_DIGEST_VERSION):
    """One compose section recipe.

    `digest_version` defaults to the CURRENT `_SHARE_DATA_DIGEST_VERSION`
    (#503 S3 §4): two digests are compared only when the stored version
    matches, so a recipe that omits it is deliberately not comparable and
    can never report drift. Pass `None` to exercise that legacy case.
    """
    snapshot = {
        "panel": panel, "template_id": template_id,
        "options": {
            "format": "html", "theme": "light",
            "reveal_projects": True, "no_branding": False,
            "top_n": 5, "show_chart": True, "show_table": True,
            "period": None, "project_allowlist": None,
        },
        "data_digest_at_add": digest,
        "kernel_version": 1,
    }
    if digest_version is _CURRENT_DIGEST_VERSION:
        import importlib
        digest_version = importlib.import_module(
            "_cctally_dashboard_share")._SHARE_DATA_DIGEST_VERSION
    if digest_version is not None:
        snapshot["data_digest_version_at_add"] = digest_version
    return {"snapshot": snapshot}


def test_compose_multi_section_in_order(dashboard_server):
    port, _ = dashboard_server
    sections = [
        _section_recipe("weekly", "weekly-recap"),
        _section_recipe("trend", "trend-recap"),
        _section_recipe("forecast", "forecast-recap"),
    ]
    resp = _compose_request(port, sections)
    assert resp["body"].count('<section class="share-section"') == 3
    # Section order preserved by header presence + ordering. Use the
    # composite H1 title to confirm the wrapper exists, then check the
    # three section blocks appear in declared order via the section
    # opening tags themselves.
    body = resp["body"]
    sec_positions = []
    pos = 0
    for _ in range(3):
        idx = body.find('<section class="share-section"', pos)
        assert idx >= 0
        sec_positions.append(idx)
        pos = idx + 1
    assert sec_positions == sorted(sec_positions)


def test_compose_response_carries_section_drift_flags(dashboard_server):
    port, _ = dashboard_server
    # Both sections supply a digest that won't match the freshly-computed
    # one (we passed "sha256:fake") → both should be drift_detected.
    sections = [_section_recipe("weekly", "weekly-recap"),
                _section_recipe("daily",  "daily-recap")]
    resp = _compose_request(port, sections)
    assert "section_results" in resp["snapshot"]
    results = resp["snapshot"]["section_results"]
    assert len(results) == 2
    for r in results:
        assert r["drift_detected"] is True
        assert r["data_digest_at_add"] == "sha256:fake"
        assert r["data_digest_now"].startswith("sha256:")


def test_compose_ignores_client_supplied_body(dashboard_server):
    """Server must re-render from recipe; client `body` must be silently ignored."""
    port, _ = dashboard_server
    malicious = "<svg>real-name-leak-here</svg>"
    section = _section_recipe("weekly", "weekly-recap")
    # Plant a body field on the section — server MUST NOT echo it.
    section["body"] = malicious
    section["content_type"] = "image/svg+xml"
    resp = _compose_request(port, [section], format="svg")
    assert "real-name-leak-here" not in resp["body"], (
        "server echoed client-supplied body — privacy chokepoint broken"
    )


def test_compose_csrf_gate(dashboard_server):
    port, _ = dashboard_server
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/compose",
        data=json.dumps({"title": "X", "theme": "light", "format": "html",
                         "no_branding": False, "reveal_projects": False,
                         "sections": [_section_recipe("weekly", "weekly-recap")]}).encode(),
        method="POST",
        headers={"Origin": "http://evil.example.com",
                 "Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS)
        raised = None
    except urllib.error.HTTPError as e:
        raised = e
    assert raised is not None and raised.code == 403


# ---------- M4.3 — /api/share/history ring buffer ----------


def test_history_post_appends_and_trims_to_20(dashboard_server):
    """Spec §11.4 — server-side ring buffer caps at 20, FIFO trim so the
    newest entry is always the last element."""
    port, _ = dashboard_server
    for _ in range(25):
        payload = {
            "panel": "weekly",
            "template_id": "weekly-recap",
            "options": {"format": "md"},
            "format": "md",
            "destination": "download",
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/share/history",
            data=json.dumps(payload).encode(),
            method="POST",
            headers=_csrf_headers(port),
        )
        with urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS) as r:
            assert r.status == 200
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/share/history", timeout=PRESENCE_BACKSTOP_SECONDS,
    ) as r:
        body = json.loads(r.read())
    assert len(body["history"]) == 20
    # FIFO trim: oldest dropped, newest at the end. `exported_at` is a
    # monotonic UTC timestamp so the last entry must be >= the first.
    assert body["history"][-1]["exported_at"] >= body["history"][0]["exported_at"]


# ---------- #503 S3 §3 — history is a discriminated union on `kind` -------
#
# A composed export used to record nothing at all: the history record was
# structurally single-panel (the server rejects a payload whose template_id
# does not belong to its panel), so the five composer export handlers had
# nowhere to write. A composed row carries `panel: null`, which an older
# client's `h.panel === panel` filter evaluates false, so it hides rather
# than mis-renders it. No migration: a missing `kind` reads as "panel".


def _history_post(port, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/history",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={**_csrf_headers(port), "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, (json.loads(raw) if raw else None)


def _history_get(port):
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}/api/share/history", timeout=PRESENCE_BACKSTOP_SECONDS,
    ) as r:
        return json.loads(r.read())["history"]


def _composed_row(sections=None, **overrides):
    payload = {
        "kind": "composed",
        "sections": sections if sections is not None else [
            {"panel": "weekly", "template_id": "weekly-recap",
             "options": {"top_n": 5}, "source": "claude"},
            {"panel": "daily", "template_id": "daily-visual",
             "options": {}, "source": "codex"},
        ],
        "composite": {
            "title": "Monday roundup", "theme": "dark",
            "reveal_projects": False, "no_branding": True,
        },
        "format": "md",
        "destination": "download",
    }
    payload.update(overrides)
    return payload


def test_history_composed_row_round_trips(dashboard_server):
    """A3's server half."""
    port, _ = dashboard_server
    status, record = _history_post(port, _composed_row())
    assert status == 200, record
    assert record["kind"] == "composed"
    assert record["panel"] is None
    assert record["recipe_id"]
    assert record["exported_at"]
    assert [s["panel"] for s in record["sections"]] == ["weekly", "daily"]
    assert record["sections"][1]["source"] == "codex"
    assert record["composite"]["title"] == "Monday roundup"
    assert "template_id" not in record
    assert "source" not in record

    rows = _history_get(port)
    assert len(rows) == 1
    assert rows[0] == record


def test_history_legacy_row_reads_as_panel_without_being_written_back(
    dashboard_server, tmp_path,
):
    """A4. A `config.json` written before `kind` existed must read and
    recall correctly, and a GET must stay read-only."""
    port, _ = dashboard_server
    status, _ = _history_post(port, {
        "panel": "weekly", "template_id": "weekly-recap",
        "options": {"format": "md"}, "format": "md",
        "destination": "download",
    })
    assert status == 200

    config_path = tmp_path / ".local" / "share" / "cctally" / "config.json"
    stored = json.loads(config_path.read_text())
    # Simulate the pre-#503-S3 bytes: strip the discriminator entirely.
    stored["share"]["history"][0].pop("kind", None)
    config_path.write_text(json.dumps(stored))
    before = config_path.read_text()

    rows = _history_get(port)
    assert rows[0]["kind"] == "panel"
    assert rows[0]["panel"] == "weekly"
    assert rows[0]["source"] == "claude"
    assert config_path.read_text() == before, "GET must not write config back"


@pytest.mark.parametrize(("section", "field"), (
    ({"panel": "weekly", "template_id": "weekly-recap", "options": []},
     "sections[0].options"),
))
def test_history_composed_row_validates_every_section(
    dashboard_server, section, field,
):
    """The panel-membership and template-ownership halves live on the three
    parameterized pinning tests above; these are the remaining per-section
    invariants."""
    port, _ = dashboard_server
    status, body = _history_post(port, _composed_row(sections=[section]))
    assert status == 400, body
    assert body["field"] == field, body


@pytest.mark.parametrize(("payload", "field"), (({"kind": "composed", "panel": "weekly"}, "panel"),))
def test_history_rejects_a_row_that_mixes_the_two_branches(
    dashboard_server, payload, field,
):
    port, _ = dashboard_server
    body_payload = dict(payload)
    if body_payload.get("kind") == "composed":
        base = _composed_row()
        base.update(body_payload)
        body_payload = base
    status, body = _history_post(port, body_payload)
    assert status == 400, body
    assert body["field"] == field, body


def test_history_delete_csrf_gate(dashboard_server):
    """Cross-origin DELETE must be refused with 403."""
    port, _ = dashboard_server
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/history",
        method="DELETE",
        headers={"Origin": "http://evil.example.com"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS)
    assert exc.value.code == 403


# ---------- #279 S1 F3 — share POST body cap ----------


_SHARE_POST_CAP = 64 * 1024


@pytest.mark.parametrize("endpoint", ["render"])
def test_share_post_body_cap(dashboard_server, endpoint):
    """Oversized (> 64 KiB) POST bodies to the share endpoints are rejected
    with 400 before the body is read/parsed. Under-cap happy paths stay
    covered by the render/compose/presets/history success tests above.

    Slow-loris / memory-exhaustion hardening: every other POST (settings,
    alerts test) already caps at 4 KB; the share composer legitimately sends
    larger multi-panel payloads, so these cap at a generous 64 KiB.
    """
    port, _ = dashboard_server
    big = b"{" + b" " * (_SHARE_POST_CAP + 1) + b"}"   # Content-Length > cap
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/{endpoint}",
        data=big, method="POST", headers=_csrf_headers(port),
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=PRESENCE_BACKSTOP_SECONDS)
    assert exc.value.code == 400
    body = json.loads(exc.value.read())
    assert "too large" in body["error"].lower()


# ---------- #503 S1 F3 — an omitted `reveal_projects` must fail closed ------
#
# The point of these tests is that they OMIT the field. No test in this file
# did, which is exactly why `/api/share/render` shipped defaulting it OPEN
# while `/api/share/compose` defaulted it closed — the two endpoints
# disagreed and nothing noticed.


def _render_request(port: int, *, panel: str, template_id: str, options: dict):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/render",
        data=json.dumps({
            "panel": panel, "template_id": template_id, "options": options,
        }).encode(),
        method="POST", headers=_csrf_headers(port),
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


@pytest.mark.parametrize("path,payload,field", (
    (
        "/api/share/render",
        {
            "panel": "weekly", "template_id": "weekly-recap",
            "options": {
                "format": "md", "theme": "light",
                "reveal_projects": "false",
            },
        },
        "options.reveal_projects",
    ),
))
def test_share_endpoints_reject_non_boolean_reveal_projects(
    dashboard_server, path, payload, field,
):
    """The string ``false`` must never become a truthy privacy opt-out."""
    port, _ = dashboard_server
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(), method="POST",
        headers={**_csrf_headers(port), "Content-Type": "application/json"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 400
    body = json.loads(exc.value.read())
    assert body["field"] == field


@pytest.fixture
def dashboard_server_with_projects(tmp_path, monkeypatch):
    """A server whose snapshot carries REAL project rows.

    The default fixture boots on `_empty_dashboard_snapshot()`, which has no
    projects at all — so a mode assertion is the only thing an anonymization
    test can make against it, and F3 is about a silent REVEAL. This fixture
    supplies labels that would be visible if the endpoint's default resolved
    open.
    """
    ns = load_script()
    srv = _start_share_dashboard_server(ns, tmp_path, monkeypatch)
    snap = ns["_empty_dashboard_snapshot"]()
    snap.projects_envelope = {
        "current_week": {
            "rows": [
                {"key": "cctally-dev", "bucket_path": "/repos/cctally-dev",
                 "cost_usd": 12.50, "attributed_pct": 4.2, "sessions_count": 7},
                {"key": "acme-billing", "bucket_path": "/repos/acme-billing",
                 "cost_usd": 3.25, "attributed_pct": 1.1, "sessions_count": 2},
            ],
            "total_cost_usd": 15.75,
        },
        "trend": {},
    }
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](snap)
    try:
        yield srv.server_address[1], None
    finally:
        stop(srv, srv._test_thread)


def test_render_replaces_a_real_project_label_when_reveal_is_absent(
        dashboard_server_with_projects):
    """An omitted `reveal_projects` must ANONYMIZE, not merely claim to.

    The mode assertion above proves the default resolves closed. This proves
    the closed default actually reached the labels: a real project name is
    replaced by its alias on the render endpoint with the field omitted,
    which is the disclosure F3 describes.
    """
    port, _ = dashboard_server_with_projects
    body = _render_request(
        port, panel="projects", template_id="projects-detail",
        options={"format": "md", "theme": "light", "no_branding": False,
                 "top_n": 50, "period": {"kind": "current"},
                 "project_allowlist": None},
    )["body"]
    assert "project-1" in body
    assert "project-2" in body
    assert "cctally-dev" not in body
    assert "acme-billing" not in body


def test_render_reveals_a_real_project_label_when_asked(
        dashboard_server_with_projects):
    """Non-vacuity for the test above: the labels ARE reachable."""
    port, _ = dashboard_server_with_projects
    body = _render_request(
        port, panel="projects", template_id="projects-detail",
        options={"format": "md", "theme": "light", "no_branding": False,
                 "top_n": 50, "period": {"kind": "current"},
                 "reveal_projects": True,
                 "project_allowlist": None},
    )["body"]
    assert "acme-billing" in body


# --- #503 S1 B1: the render response reports whether the export carries
# project names at all, so the modal's status line can stop over-warning ----

def test_compose_anonymizes_when_reveal_projects_is_absent(dashboard_server):
    port, _ = dashboard_server
    section = _section_recipe("weekly", "weekly-recap")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/share/compose",
        data=json.dumps({
            "title": "Composite", "theme": "light", "format": "md",
            "no_branding": False, "sections": [section],
        }).encode(),
        method="POST", headers=_csrf_headers(port),
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        body = json.loads(r.read())["body"]
    assert "anonymized: true" in body


def test_projects_subtitle_states_only_its_count():
    import importlib.util as _ilu
    import sys as _sys
    if "_lib_share_templates" in _sys.modules:
        _T = _sys.modules["_lib_share_templates"]
    else:
        _tpl = pathlib.Path(__file__).resolve().parents[1] / "bin" / "_lib_share_templates.py"
        _spec = _ilu.spec_from_file_location("_lib_share_templates", _tpl)
        _T = _ilu.module_from_spec(_spec)
        _sys.modules["_lib_share_templates"] = _T
        _spec.loader.exec_module(_T)
    # #503 S2 D5 — the subtitle keeps ONLY its count. The privacy claim
    # is now the facts strip's, which reads the provenance marker rather
    # than this options dict, so an omitted field cannot make it wrong.
    assert _T._projects_subtitle(3) == "3 projects"
    assert _T._projects_subtitle(3) == "3 projects"  # no privacy clause
