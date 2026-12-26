"""Codex request pricing, whole-report overrides and configuration isolation."""
from __future__ import annotations

import json as _json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _script_loader import load_script_module  # the ONE cctally loader (#630 S6)

REPO_ROOT = Path(__file__).resolve().parent.parent
CCTALLY = REPO_ROOT / "bin" / "cctally"


def _load_cctally_module():
    mod = load_script_module()
    return mod


@pytest.fixture(scope="module")
def cc():
    return _load_cctally_module()


# ── fast multiplier table ─────────────────────────────────────────────────
@pytest.mark.parametrize("model,expected", [
    ("gpt-5.5", 2.5),
    ("gpt-5.4", 2.0),
    ("gpt-5.3-codex", 2.0),
    ("gpt-5", 2.0),            # unlisted → fallback
    ("gpt-5.2-codex", 2.0),    # unlisted → fallback
    ("totally-unknown", 2.0),  # unknown → fallback
])
def test_fast_multiplier(cc, model, expected):
    assert cc._codex_fast_multiplier(model) == expected


# ── kernel multiply ───────────────────────────────────────────────────────
def test_kernel_fast_scales_standard(cc):
    args = ("gpt-5.5", 1_000, 0, 500, 0)
    std = cc._calculate_codex_entry_cost(*args, speed="standard")
    fast = cc._calculate_codex_entry_cost(*args, speed="fast")
    assert std > 0
    assert fast == pytest.approx(std * 2.5)


def test_kernel_default_is_standard(cc):
    args = ("gpt-5.5", 1_000, 0, 500, 0)
    assert cc._calculate_codex_entry_cost(*args) == cc._calculate_codex_entry_cost(*args, speed="standard")


def test_unresolved_pricing_is_never_silently_standard(cc):
    with pytest.raises(ValueError):
        cc._calculate_codex_entry_cost("gpt-5", 10, 1, 2, 0, speed="auto")
    with pytest.raises(ValueError):
        cc._load_sibling("_lib_pricing").codex_cache_saved_usd(
            "gpt-5", 10, 1, speed="auto")


@pytest.mark.parametrize("requested", ["auto", "fast", "standard"])
def test_resolve_passthrough(cc, requested):
    assert cc._resolve_codex_speed(requested) == requested


def _write_session(root, thread, requests):
    records = [("session_meta", {"id": thread}), ("turn_context", {"model": "gpt-5"})]
    for index, (minute, tier) in enumerate(requests, start=1):
        if tier:
            records.append(("event_msg", {
                "type": "thread_settings_applied", "thread_id": thread,
                "thread_settings": {"service_tier": tier}}))
        records.append(("event_msg", {
            "type": "token_count", "info": {
                "last_token_usage": {"input_tokens": 100000, "cached_input_tokens": 40000,
                                     "output_tokens": 20000, "reasoning_output_tokens": 10000,
                                     "total_tokens": 120000},
                "total_token_usage": {"total_tokens": index * 120000}}},
            minute))
    directory = root / "sessions"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"rollout-{thread}.jsonl").open("w") as f:
        for kind, payload, *minute in records:
            _json.dump({"timestamp": f"2026-04-17T10:{(minute or [0])[0]:02}:00Z",
                        "type": kind, "payload": payload}, f)
            f.write("\n")


def test_mixed_requests_in_concurrent_sessions_and_roots(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    _write_session(a, "aaaa", [(1, "default"), (3, "priority"), (5, "default")])
    _write_session(a, "bbbb", [(2, "standard"), (4, None)])
    _write_session(b, "cccc", [(3, None)])
    env = dict(os.environ, HOME=str(tmp_path), CODEX_HOME=f"{a},{b}",
               CCTALLY_DATA_DIR=str(tmp_path / "data"), CCTALLY_DISABLE_UPDATE_CHECK="1",
               CCTALLY_AS_OF="2026-04-20T00:00:00Z", TZ="Etc/UTC")

    def daily(speed):
        proc = subprocess.run(
            [sys.executable, str(CCTALLY), "codex-daily", "--speed", speed, "--json"],
            capture_output=True, text=True, env=env, check=True)
        return _json.loads(proc.stdout)["totals"]["costUSD"]

    # Per request, 60k uncached + 40k cached + 20k output costs $0.28.
    assert daily("standard") == pytest.approx(1.68)
    assert daily("fast") == pytest.approx(3.36)
    assert daily("auto") == pytest.approx(1.96)
    (b / "config.toml").write_text('service_tier = "fast"\n')
    assert daily("auto") == pytest.approx(1.96)
