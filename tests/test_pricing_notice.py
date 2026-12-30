"""The dashboard's notice that new model prices are in use (#1185, spec §4.6).

Each test names what a user would see go wrong.
"""
import http.client
import json
import threading

import pytest

from test_dashboard_install_restart import _wire_handler
from test_pricing_pack_fetch import _document, app  # noqa: F401 — a fixture
from tests._support_http import PRESENCE_BACKSTOP_SECONDS, serve_dashboard, stop


@pytest.fixture
def start(app, monkeypatch):  # noqa: F811
    """Start a dashboard process that uses what is stored now; answers with
    the revision of the notice it shows."""
    def start():
        selection = app.pp.select()
        monkeypatch.setattr(app.pp, "_adopted",
                            selection if selection.kind == "pack" else None)
        app.pp.note_dashboard_start()
        notice = app.pp.pending_notice()
        return notice and notice["revision"]
    return start


def _publish(app, days):  # noqa: F811
    text = _document(app.lib, days=days)
    app.store(text)
    revision = json.loads(text)["revision"]
    return f"{revision['claudeCodex']}/{revision['antigravity']}"


def test_the_notice_shows_once_for_each_new_revision(app, start):  # noqa: F811
    """Fails when costs change without a word, when a dismissed notice comes
    back after a restart, or when an old tab dismisses a newer notice."""
    assert start() is None
    first = _publish(app, 1)
    assert start() == first and start() == first
    assert app.pp.pending_notice()["date"] == max(first.split("/"))
    assert not app.pp.dismiss_notice("2020-01-01/2020-01-01")
    assert app.pp.pending_notice()["revision"] == first
    assert app.pp.dismiss_notice(first) and start() is None
    second = _publish(app, 2)
    assert start() == second
    assert not app.pp.dismiss_notice(first)
    assert app.pp.dismiss_notice(second) and not app.pp.dismiss_notice(second)


def test_the_first_dashboard_start_can_already_have_new_prices(
        app, start):  # noqa: F811
    """Fails when another command fetched the prices before the dashboard was
    ever opened, and the user is not told."""
    first = _publish(app, 1)
    assert start() == first


def test_an_upgrade_that_has_the_same_prices_says_nothing(
        app, start, monkeypatch):  # noqa: F811
    """Fails when the user reads the same news again after an upgrade."""
    first = _publish(app, 1)
    assert start() == first and app.pp.dismiss_notice(first)
    app.core.PRICING_PACK_PATH.unlink()
    built_in = app.lib.Revision(*first.split("/"))
    monkeypatch.setattr(app.pp, "active", lambda: app.pp.ActivePricing(
        built_in, "built-in", None))
    assert start() is None


def test_a_damaged_pack_takes_its_notice_away(app, start):  # noqa: F811
    """Fails when the page announces prices that are not in use."""
    first = _publish(app, 1)
    assert start() == first
    app.core.PRICING_PACK_PATH.write_text("{")
    assert start() is None
    _publish(app, 1)
    assert start() == first


@pytest.mark.parametrize("why", ["config", "checkout"])
def test_without_updates_there_is_no_file_and_no_notice(
        app, start, monkeypatch, why):  # noqa: F811
    """Fails when an installation that was told not to update writes state, or
    still shows the notice."""
    first = _publish(app, 1)
    if why == "config":
        app.config(False)
    else:
        monkeypatch.setattr(app.core, "_has_git_checkout_marker", lambda: True)
    assert start() is None
    assert not app.pp.dismiss_notice(first)
    assert not app.core.PRICING_NOTICE_PATH.exists()


def _post(port, body, origin=None):
    conn = http.client.HTTPConnection("127.0.0.1", port,
                                      timeout=PRESENCE_BACKSTOP_SECONDS)
    try:
        conn.request("POST", "/api/pricing/dismiss", json.dumps(body), {
            "Content-Type": "application/json",
            "Origin": origin or f"http://127.0.0.1:{port}"})
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def test_dismissing_removes_the_notice_from_every_tab(app, start):  # noqa: F811
    """Fails when Dismiss works only in the tab it was clicked in, when it
    clears a newer notice, or when another website can press it."""
    import datetime as dt
    ns = app.ns
    first = _publish(app, 1)
    assert start() == first
    _wire_handler(ns)
    handler = ns["DashboardHTTPHandler"]
    tui = ns["_cctally_tui"]
    handler.snapshot_ref.replace_fields(
        envelope_precompute=tui._tui_precompute_envelope_config({}))
    envelopes = []

    def seen(snapshot):
        envelopes.append(ns["snapshot_to_envelope"](
            snapshot, now_utc=dt.datetime.now(dt.timezone.utc)).get("pricing"))
    handler.hub.publish = seen
    seen(handler.snapshot_ref.get())
    srv, thread, port = serve_dashboard(ns)
    try:
        assert _post(port, {"revision": first}, "http://example.com") == 403
        assert _post(port, {"revision": 5}) == 400
        assert _post(port, {"revision": "2020-01-01/2020-01-01"}) == 409
        assert envelopes == [{"notice": {
            "revision": first, "date": max(first.split("/"))}}]
        assert _post(port, {"revision": first}) == 204
        assert envelopes[1:] == [None]
        assert _post(port, {"revision": first}) == 409
    finally:
        stop(srv, thread)


def test_an_open_dashboard_asks_for_new_prices(app, monkeypatch):  # noqa: F811
    """Fails when a user who only keeps the dashboard open never gets them."""
    asked = []
    stopped = threading.Event()
    monkeypatch.setattr(app.pp, "spawn_if_due", lambda: asked.append(1))
    monkeypatch.setitem(app.ns, "_self_heal_current_version", lambda: None)
    monkeypatch.setitem(app.ns, "_is_update_check_due", lambda _config: False)
    waits = []

    def wait(_seconds):
        waits.append(1)
        if len(waits) == 2:
            stopped.set()
    monkeypatch.setattr(stopped, "wait", wait)
    app.ns["_DashboardUpdateCheckThread"](stopped).run()
    assert len(asked) == 2
