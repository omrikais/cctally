"""Settings validation tests for the ``cache_report`` config block.

Covers ``_validate_cache_report_settings`` (the pure-fn validator) and
the ``POST /api/settings`` integration (handler round-trip: invalid
blocks → HTTP 400 with ``{error, field}``; valid blocks → 200 + the
merged block on the next envelope). Matches the project convention
of HTTP 400 (not 422) for every block validation error at
``_cctally_dashboard.py:4587-4602``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import conftest  # noqa: E402


def _bootstrap():
    """Load bin/cctally and return its dashboard sibling."""
    conftest.load_script()
    return sys.modules["_cctally_dashboard"]


def test_validate_accepts_default():
    dash = _bootstrap()
    block = {"anomaly_threshold_pp": 15}
    result = dash._validate_cache_report_settings(block)
    assert result == {"anomaly_threshold_pp": 15}


def test_validate_accepts_low_bound():
    dash = _bootstrap()
    result = dash._validate_cache_report_settings({"anomaly_threshold_pp": 1})
    assert result == {"anomaly_threshold_pp": 1}


def test_validate_accepts_high_bound():
    dash = _bootstrap()
    result = dash._validate_cache_report_settings({"anomaly_threshold_pp": 100})
    assert result == {"anomaly_threshold_pp": 100}


def test_validate_rejects_negative_threshold():
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings({"anomaly_threshold_pp": -1})
    assert exc.value.field == "anomaly_threshold_pp"


def test_validate_rejects_zero_threshold():
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings({"anomaly_threshold_pp": 0})
    assert exc.value.field == "anomaly_threshold_pp"


def test_validate_rejects_over_100_threshold():
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings({"anomaly_threshold_pp": 101})
    assert exc.value.field == "anomaly_threshold_pp"


def test_validate_rejects_string_threshold():
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings({"anomaly_threshold_pp": "abc"})
    assert exc.value.field == "anomaly_threshold_pp"


def test_validate_rejects_float_threshold():
    """The threshold is documented as an integer; floats are rejected so
    a future ``15.0`` slip-up gets caught at validation, not at
    integer-only math downstream."""
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings({"anomaly_threshold_pp": 15.0})
    assert exc.value.field == "anomaly_threshold_pp"


def test_validate_rejects_bool_threshold():
    """bool is an int subclass in Python; reject it explicitly (mirrors
    the ``update.check.ttl_hours`` precedent at
    _cctally_dashboard.py:4598-4601)."""
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings({"anomaly_threshold_pp": True})
    assert exc.value.field == "anomaly_threshold_pp"


def test_validate_rejects_unknown_key():
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings(
            {"anomaly_threshold_pp": 15, "frobnicate": True}
        )
    assert "unknown" in str(exc.value).lower()


def test_validate_rejects_anomaly_window_days_in_v1():
    """v1 deliberately rejects ``anomaly_window_days`` from the config
    block — only ``anomaly_threshold_pp`` is user-configurable
    (spec §6.1, F10 tracks lifting this)."""
    dash = _bootstrap()
    with pytest.raises(dash._CacheReportConfigError) as exc:
        dash._validate_cache_report_settings(
            {"anomaly_threshold_pp": 15, "anomaly_window_days": 14}
        )
    assert "unknown" in str(exc.value).lower() or "anomaly_window_days" in str(exc.value)


def test_validate_accepts_empty_block_returns_no_keys():
    """Empty block is accepted and returns an empty dict.

    Partial-PUT semantics: the validator only carries forward keys the
    caller explicitly supplied. Defaults are resolved at handler
    merge-time so a combined save with an empty ``cache_report`` does
    NOT clobber a previously persisted threshold (see H3 in the
    /check-review pass).
    """
    dash = _bootstrap()
    result = dash._validate_cache_report_settings({})
    assert result == {}


# ---------------------------------------------------------------------------
# HTTP integration — POST /api/settings round-trip
# ---------------------------------------------------------------------------

import http.client
import json
import threading

from conftest import load_script, redirect_paths

from tests._support_http import post_json, serve_dashboard, stop  # noqa: E402


def _wire_handlers(ns):
    """Minimal wiring so the POST settings handler can run (mirrors
    tests/test_dashboard_csrf.py)."""
    ns["DashboardHTTPHandler"].hub = ns["SSEHub"]()
    ns["DashboardHTTPHandler"].snapshot_ref = ns["_SnapshotRef"](
        ns["_empty_dashboard_snapshot"]()
    )
    ns["DashboardHTTPHandler"].static_dir = ns["STATIC_DIR"]
    ns["DashboardHTTPHandler"].sync_lock = threading.Lock()
    ns["DashboardHTTPHandler"].run_sync_now = staticmethod(lambda: None)
    ns["DashboardHTTPHandler"].run_sync_now_locked = staticmethod(lambda: None)
    ns["DashboardHTTPHandler"].no_sync = False
    ns["DashboardHTTPHandler"].display_tz_pref_override = None


def test_http_cache_report_valid_round_trip(monkeypatch, tmp_path):
    """Valid block returns 200 + the echoed cache_report block."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire_handlers(ns)
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = post_json(
            port, "/api/settings",
            {"cache_report": {"anomaly_threshold_pp": 25}},
        )
        assert status == 200
        assert body is not None
        assert body["cache_report"] == {"anomaly_threshold_pp": 25}
        # The persisted config carries the new threshold.
        cfg = json.loads(ns["CONFIG_PATH"].read_text())
        assert cfg.get("cache_report", {}).get("anomaly_threshold_pp") == 25
    finally:
        stop(srv, t)


def test_http_cache_report_non_dict_block_returns_400(monkeypatch, tmp_path):
    """cache_report: "abc" → 400 with field='cache_report'."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire_handlers(ns)
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = post_json(
            port, "/api/settings",
            {"cache_report": "not-a-dict"},
        )
        assert status == 400, body
        assert body is not None
        assert body.get("field") == "cache_report"
    finally:
        stop(srv, t)


def test_http_cache_report_partial_save_overwrites_existing_value(
    monkeypatch, tmp_path,
):
    """When the request explicitly carries a new threshold, it overrides
    the persisted value (sanity check for the partial-PUT merge — keys
    present in the input MUST take precedence)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _wire_handlers(ns)
    ns["CONFIG_PATH"].write_text(
        json.dumps({"cache_report": {"anomaly_threshold_pp": 42}}),
    )
    srv, t, port = serve_dashboard(ns)
    try:
        status, body = post_json(
            port, "/api/settings",
            {"cache_report": {"anomaly_threshold_pp": 30}},
        )
        assert status == 200, body
        assert body["cache_report"] == {"anomaly_threshold_pp": 30}
        cfg = json.loads(ns["CONFIG_PATH"].read_text())
        assert cfg["cache_report"]["anomaly_threshold_pp"] == 30
    finally:
        stop(srv, t)
