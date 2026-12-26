"""Mixed-root Codex quota doctor contracts for #294 S2."""
from __future__ import annotations

import json
import pathlib
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from conftest import load_script, redirect_paths
from test_doctor_gather import _run_gather


REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "bin"))

from _lib_source_identity import source_root_key


def _write_owned_hooks(root: pathlib.Path) -> None:
    binary = REPO / "bin" / "cctally"
    command = f"{binary} hook-tick --foreground --source codex"
    root.joinpath("hooks.json").write_text(json.dumps({
        "hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": command, "timeout": 30}]}],
            "SubagentStop": [{"hooks": [{"type": "command", "command": command, "timeout": 30}]}],
        },
    }))


def _seed_quota_cache(home: pathlib.Path, *, stale_root_key: str,
                      fresh_root_key: str) -> None:
    db_path = home / ".local" / "share" / "cctally" / "cache.db"
    db_path.parent.mkdir(parents=True)
    db_path.with_name("cache.db.maintenance.lock").touch()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE quota_window_snapshots (
                source TEXT NOT NULL, source_root_key TEXT, source_path TEXT NOT NULL,
                line_offset INTEGER NOT NULL, captured_at_utc TEXT NOT NULL,
                observed_slot TEXT, logical_limit_key TEXT NOT NULL, limit_id TEXT,
                limit_name TEXT, window_minutes INTEGER NOT NULL, used_percent REAL NOT NULL,
                resets_at_utc TEXT NOT NULL, plan_type TEXT, individual_limit_json TEXT,
                reached_type TEXT
            )
        """)
        conn.executemany("""
            INSERT INTO quota_window_snapshots(
                source, source_root_key, source_path, line_offset, captured_at_utc,
                observed_slot, logical_limit_key, limit_id, limit_name, window_minutes,
                used_percent, resets_at_utc, plan_type, individual_limit_json, reached_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, [
            ("codex", stale_root_key, "/fixture/stale.jsonl", 1,
             "2026-05-13T14:07:30Z", "secondary", "secondary", "secondary",
             "Secondary", 60, 42.0, "2026-05-13T15:00:00Z", None, None, None),
            ("codex", fresh_root_key, "/fixture/fresh.jsonl", 2,
             "2026-05-13T14:22:11Z", "primary", "primary", "primary",
             "Primary", 300, 12.0, "2026-05-13T19:00:00Z", None, None, None),
        ])
        conn.commit()
    finally:
        conn.close()


def test_gather_codex_quota_doctor_state_is_root_qualified_and_privacy_safe(tmp_path):
    root_a = tmp_path / "codex-a"
    root_b = tmp_path / "codex-b"
    (root_a / "sessions").mkdir(parents=True)
    (root_b / "sessions").mkdir(parents=True)
    _write_owned_hooks(root_a)
    stale_key = source_root_key(str(root_a.resolve()))
    fresh_key = source_root_key(str(root_b.resolve()))
    _seed_quota_cache(tmp_path, stale_root_key=stale_key, fresh_root_key=fresh_key)

    log_dir = tmp_path / ".local" / "share" / "cctally" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir.joinpath("hook-tick.log").write_text(
        "2026-05-13T14:22:01Z provider=codex source_root_key=" + stale_key
        + " event=Stop sync=ok windows=2 alerts=1 dur_ms=12 result=success\n"
        + "2026-05-12T14:22:30Z provider=codex source_root_key=" + fresh_key
        + " event=Stop sync=ok windows=2 alerts=1 dur_ms=12 result=success\n"
    )

    state = _run_gather(
        tmp_path,
        env_extra={"CODEX_HOME": f"{root_a},{root_b}"},
    )

    assert "codex_quota_windows" in state
    assert "codex_hook_roots" in state
    assert "codex_lifecycle_activity_24h" in state
    expected_windows = {
        stale_key: {
            "identity": {
                "source": "codex", "source_root_key": stale_key,
                "logical_limit_key": "secondary", "observed_slot": "secondary",
                "window_minutes": 60,
            },
            "latest_capture_at": "2026-05-13T14:07:30+00:00",
            "freshness_state": "stale",
            "age_seconds": 901,
            "stale_after_seconds": 900,
        },
        fresh_key: {
            "identity": {
                "source": "codex", "source_root_key": fresh_key,
                "logical_limit_key": "primary", "observed_slot": "primary",
                "window_minutes": 300,
            },
            "latest_capture_at": "2026-05-13T14:22:11+00:00",
            "freshness_state": "fresh",
            "age_seconds": 20,
            "stale_after_seconds": 1800,
        },
    }
    assert state["codex_quota_windows"] == [
        expected_windows[key] for key in sorted(expected_windows)
    ]
    # #719: with no `config.toml` in the fixture home there is no recorded
    # trust decision at all, which is `installed_untrusted`, not "cctally
    # cannot observe the record".
    expected_hooks = {
        stale_key: ("installed_untrusted", True,
                    "Review and trust the cctally handler in Codex /hooks."),
        fresh_key: ("absent", False,
                    "Run `cctally setup` to install the native Codex handler."),
    }
    assert state["codex_hook_roots"] == [
        {
            "source_root_key": key,
            "state": expected_hooks[key][0],
            "requires_review": expected_hooks[key][1],
            "remediation": expected_hooks[key][2],
        }
        for key in sorted(expected_hooks)
    ]
    assert state["codex_lifecycle_activity_24h"] == {
        stale_key: {
            "last_tick_at": "2026-05-13T14:22:01+00:00",
            "success_count_24h": 1,
            "error_count_24h": 0,
        },
        fresh_key: {
            "last_tick_at": "2026-05-12T14:22:30+00:00",
            "success_count_24h": 0,
            "error_count_24h": 0,
        },
    }


def test_doctor_rejects_canonical_plus_noncanonical_owned_handler(tmp_path):
    root = tmp_path / "codex-root"
    root.mkdir()
    _write_owned_hooks(root)
    document = json.loads(root.joinpath("hooks.json").read_text())
    for event in ("Stop", "SubagentStop"):
        canonical = document["hooks"][event][0]["hooks"][0]
        document["hooks"][event][0]["hooks"].append({
            **canonical,
            "timeout": 99,
        })
    root.joinpath("hooks.json").write_text(json.dumps(document))
    root_key = source_root_key(str(root.resolve()))

    state = _run_gather(
        tmp_path,
        env_extra={"CODEX_HOME": str(root)},
    )

    assert state["codex_hook_roots"] == [{
        "source_root_key": root_key,
        "state": "absent",
        "requires_review": False,
        "remediation": "Run `cctally setup` to install the native Codex handler.",
    }]


def test_gather_codex_activity_tracks_last_success_without_error_masking(tmp_path):
    root_a = tmp_path / "codex-a"
    root_b = tmp_path / "codex-b"
    root_a.mkdir()
    root_b.mkdir()
    _write_owned_hooks(root_a)
    _write_owned_hooks(root_b)
    key_a = source_root_key(str(root_a.resolve()))
    key_b = source_root_key(str(root_b.resolve()))
    log_dir = tmp_path / ".local" / "share" / "cctally" / "logs"
    log_dir.mkdir(parents=True)
    log_dir.joinpath("hook-tick.log").write_text(
        f"2026-05-13T14:22:01Z provider=codex source_root_key={key_a} "
        "event=Stop result=error\n"
        f"2026-05-12T13:00:00Z provider=codex source_root_key={key_b} "
        "event=Stop result=success\n"
        f"2026-05-13T14:22:15Z provider=codex source_root_key={key_b} "
        "event=Stop result=error\n"
    )

    state = _run_gather(
        tmp_path,
        env_extra={"CODEX_HOME": f"{root_a},{root_b}"},
    )
    assert state["codex_lifecycle_activity_24h"] == {
        key_a: {
            "last_tick_at": None,
            "success_count_24h": 0,
            "error_count_24h": 1,
        },
        key_b: {
            "last_tick_at": "2026-05-12T13:00:00+00:00",
            "success_count_24h": 0,
            "error_count_24h": 1,
        },
    }


def test_codex_lifecycle_emits_root_keyed_privacy_safe_observability_log(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    root = tmp_path / "codex-root"
    (root / "sessions").mkdir(parents=True)
    root_key = source_root_key(str(root.resolve()))
    monkeypatch.setenv("CODEX_HOME", str(root))
    record = sys.modules["_cctally_record"]
    monkeypatch.setattr(record, "_hook_tick_read_stdin_event", lambda: {
        "event": "Stop", "session_id": "private-session-id",
        "transcript_path": "/private/transcript.jsonl", "cwd": "/private/cwd",
    })

    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda _cache, *, lock_timeout, **_budget: SimpleNamespace(lock_contended=False),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **_kwargs: SimpleNamespace(
            blocks_upserted=2, milestones_upserted=3,
            blocks_orphaned=0, milestones_orphaned=0,
            alerts_dispatched=2,
        ),
    )
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda _saved, **kwargs: 1,
    )

    assert ns["cmd_hook_tick"](SimpleNamespace(source="codex")) == 0

    log_path = tmp_path / ".local" / "share" / "cctally" / "logs" / "hook-tick.log"
    assert log_path.is_file()
    line = log_path.read_text().strip()
    assert f"provider=codex source_root_key={root_key} event=Stop" in line
    assert "sync=ok" in line
    assert "blocks=2 milestones=3 alert_eligible_roots=1" in line
    assert "quota_alerts=2 budget_alerts=1" in line
    assert "dur_ms=" in line and "result=success" in line
    assert "private-session-id" not in line
    assert "/private/transcript.jsonl" not in line
    assert "/private/cwd" not in line


# ── the `_codex-quota-verify` worker's own doctor leg (public #5) ───────────

def _verify_state(activity):
    return SimpleNamespace(codex_quota_verify_activity=activity)


def test_a_silent_verify_worker_is_ok(tmp_path, monkeypatch):
    """An install with no Codex hooks never hands off, and every non-hook
    caller runs the pass inline — silence is the ordinary state, not a fault."""
    load_script()
    import _lib_doctor

    for activity in (None, {}, {"success_count_24h": 0, "error_count_24h": 0,
                               "spawn_failure_count_24h": 0}):
        result = _lib_doctor._check_data_codex_quota_verification(
            _verify_state(activity))
        assert result.severity == "ok"
    assert result.summary == "no hand-off in the last 24h"


def test_failures_with_no_completed_pass_warn(tmp_path, monkeypatch):
    """The condition the leg exists for.

    Every whole-history projection pass now runs off the blocking hook path, so
    a hook-only install depends entirely on this worker — and on the catch-all
    routes the hook does no projection work at all, leaving the projection
    MISSING until the worker lands. `data.codex_quota` cannot see that: it
    reports OBSERVATION freshness, which stays fresh while the projection
    derived from it is absent.
    """
    load_script()
    import _lib_doctor

    result = _lib_doctor._check_data_codex_quota_verification(_verify_state({
        "success_count_24h": 0, "error_count_24h": 3,
        "spawn_failure_count_24h": 2, "last_success_at": None,
    }))
    assert result.severity == "warn"
    assert "5 failed hand-off(s)" in result.summary
    assert "cache-sync --source codex" in (result.remediation or "")
    assert result.details["error_count_24h"] == 3
    assert result.details["spawn_failure_count_24h"] == 2


def test_one_failure_alongside_a_completed_pass_is_not_a_warning(tmp_path):
    """A contended spawn or a transient lock self-heals on the next throttle
    window; only a worker that has not landed once in a day is persistent."""
    load_script()
    import _lib_doctor

    result = _lib_doctor._check_data_codex_quota_verification(_verify_state({
        "success_count_24h": 1, "error_count_24h": 1,
        "spawn_failure_count_24h": 0, "last_success_at": None,
    }))
    assert result.severity == "ok"
    assert result.summary == "1 completed, 1 failed in 24h"


def test_the_verify_activity_parser_ignores_lifecycle_lines(tmp_path, monkeypatch):
    """The lifecycle parser cannot supply these counts — worker lines carry no
    `source_root_key`, so its root filter drops every one — and the reverse must
    hold too: a root-qualified lifecycle line is not a verification outcome."""
    import datetime as _dt

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    import _cctally_doctor

    now = _dt.datetime.now(_dt.timezone.utc)
    stamp = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    old = (now - _dt.timedelta(days=3)).replace(microsecond=0).isoformat(
        ).replace("+00:00", "Z")
    log = _cctally_core.HOOK_TICK_LOG_PATH
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("\n".join([
        f"{stamp} provider=codex source_root_key=rk event=Stop sync=ok "
        f"blocks=1 milestones=0 alert_eligible_roots=1 quota_alerts=0 "
        f"budget_alerts=0 backlog=0 dur_ms=3 result=success",
        f"{stamp} provider=codex op=quota-verify result=error dur_ms=9 "
        f"error=OperationalError: database is locked",
        f"{stamp} provider=codex op=quota-verify-spawn result=failed reason=spawn",
        f"{stamp} provider=codex op=replay-drain result=success files=2",
        f"{old} provider=codex op=quota-verify result=success blocks=608",
    ]) + "\n", encoding="utf-8")

    counts = _cctally_doctor._codex_quota_verify_activity_24h(now_utc=now)

    assert counts["error_count_24h"] == 1
    assert counts["spawn_failure_count_24h"] == 1
    assert counts["success_count_24h"] == 0, (
        "a success outside the 24h window, or the drain worker's line, was "
        "counted as a completed verification")


def test_contended_and_unavailable_verifications_count_as_failed_hand_offs(
    tmp_path, monkeypatch,
):
    """Detects a verification failure Doctor reports as healthy (#1069): a
    worker whose reconcile was contended or found the cache unreadable did
    not verify anything, so its line must be ``result=error`` with the
    projection status, which Doctor's unchanged parser counts as a failed
    hand-off; a day of only those warns."""
    import argparse
    import datetime as _dt

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_doctor
    import _cctally_quota
    import _lib_doctor

    for status in ("contended", "unavailable"):
        monkeypatch.setattr(
            _cctally_quota, "reconcile_codex_quota_projection",
            lambda _s=status, **_kwargs: _cctally_quota.QuotaProjectionResult(
                None, 0, 0, 0, 0, 0, 0, status=_s))
        assert _cctally_quota.cmd_codex_quota_verify_internal(
            argparse.Namespace()) == 0

    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    for status in ("contended", "unavailable"):
        assert f"result=error" in log and f"projection={status}" in log, log
    counts = _cctally_doctor._codex_quota_verify_activity_24h(
        now_utc=_dt.datetime.now(_dt.timezone.utc))
    assert counts["error_count_24h"] == 2, counts
    assert counts["success_count_24h"] == 0, counts
    result = _lib_doctor._check_data_codex_quota_verification(
        _verify_state(counts))
    assert result.severity == "warn", result


# ── #1070 T11: the activation worker's lines through Doctor (spec §5.6) ────

@pytest.mark.parametrize("outcome", [
    "success", "alert_lifecycle_contended", "alert_activation_failed"])
def test_activation_worker_lines_read_back_through_doctor(
    tmp_path, monkeypatch, outcome,
):
    """Detects an activation outcome Doctor misreads (Q16): the worker's one
    aggregate line is ``result=success`` only when the requested alert work
    completed, and a contended lifecycle lock or a failed activation is
    ``result=error`` with its fixed token, which Doctor's unchanged parser
    counts as a failed hand-off."""
    import argparse
    import datetime as _dt
    import fcntl
    import json as _json
    import os

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_core
    import _cctally_doctor
    import _cctally_quota
    import _cctally_record
    import _lib_doctor
    from _lib_codex_hooks import CodexHookRoot

    home = tmp_path / "codex-home"
    home.mkdir()
    root = CodexHookRoot("root-doctor", home, home / "hooks.json")
    monkeypatch.setattr(_cctally_record, "_codex_lifecycle_roots", lambda: [root])
    now = _dt.datetime.now(_dt.timezone.utc)
    config = _cctally_quota._quota_alert_config()
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    (_cctally_core.APP_DIR / _cctally_quota.CODEX_QUOTA_ALERT_OBLIGATIONS_NAME
     ).write_text(_json.dumps({"version": 1, "requests": [{
         "id": "req-1", "reason": "gate_enabled",
         "config_fingerprint": _cctally_quota._codex_alert_config_fingerprint(
             config),
         "roots": [], "cutoffs": {"root-doctor": now.isoformat()},
         "created_at": now.isoformat()}]}))

    def reconcile(**kwargs):
        if outcome == "alert_activation_failed":
            raise RuntimeError("activation boom")
        return _cctally_quota.QuotaProjectionResult(
            "gen", 4, 6, 0, 0, 1, 1, status="published")

    monkeypatch.setattr(
        _cctally_quota, "reconcile_codex_quota_projection", reconcile)
    held = None
    if outcome == "alert_lifecycle_contended":
        lock_dir = _cctally_core.APP_DIR / "codex-hook-tick"
        lock_dir.mkdir(parents=True, exist_ok=True)
        held = os.open(lock_dir / "root-doctor.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX)
    try:
        assert _cctally_quota.cmd_codex_quota_verify_internal(
            argparse.Namespace()) == 0
    finally:
        if held is not None:
            fcntl.flock(held, fcntl.LOCK_UN)
            os.close(held)

    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    [line] = [entry for entry in log.splitlines() if " op=quota-verify " in entry]
    counts = _cctally_doctor._codex_quota_verify_activity_24h(
        now_utc=_dt.datetime.now(_dt.timezone.utc))
    result = _lib_doctor._check_data_codex_quota_verification(
        _verify_state(counts))
    if outcome == "success":
        assert "result=success" in line and "mode=activation" in line, line
        assert counts["success_count_24h"] == 1, counts
        assert result.severity == "ok", result
    else:
        assert "result=error" in line and f"projection={outcome}" in line, line
        assert counts["error_count_24h"] == 1, counts
        assert result.severity == "warn", result


# ── #973 spec 5.9: unresolved quota disputes ───────────────────────────────

@pytest.mark.parametrize("conflicts", [0, 1, 3])
def test_quota_conflicts_add_one_clause_and_a_count_only_when_present(
        conflicts):
    """Detects (accuracy): a store without disputes rendering differently
    (the count key or clause appearing at zero), or a dispute changing the
    check's severity. Only the clause and `conflicting_reading_count` move."""
    load_script()
    import _lib_doctor
    import datetime as dt

    now = dt.datetime(2026, 5, 13, 15, 0, tzinfo=dt.timezone.utc)
    window = {
        "identity": {"source": "codex", "source_root_key": "root-a",
                     "logical_limit_key": "primary", "observed_slot": "primary",
                     "window_minutes": 300},
        "latest_capture_at": now, "freshness_state": "fresh",
        "age_seconds": 60, "stale_after_seconds": 3600,
    }
    base = _lib_doctor._check_data_codex_quota(SimpleNamespace(
        codex_quota_windows=[window], codex_quota_conflict_count=0))
    result = _lib_doctor._check_data_codex_quota(SimpleNamespace(
        codex_quota_windows=[window], codex_quota_conflict_count=conflicts))
    assert result.severity == base.severity == "ok"
    if conflicts == 0:
        assert result == base
        assert "conflicting_reading_count" not in result.details
        return
    noun = "reading" if conflicts == 1 else "readings"
    assert result.summary == (
        f"{base.summary}; {conflicts} conflicting {noun} kept uncounted")
    assert result.details == {**base.details,
                              "conflicting_reading_count": conflicts}


@pytest.mark.parametrize("unqualified", [0, 1, 2])
def test_unqualified_rollouts_add_one_clause_and_a_count_only_when_present(
        unqualified):
    """Detects (accuracy): a rollout whose quota history cannot be
    requalified (a permanently incomplete generation, #973 F2) going
    unreported once its debt stops re-reading the file, or a store without
    one rendering differently. Only the clause and `unqualified_rollout_count`
    move; the severity does not."""
    load_script()
    import _lib_doctor
    import datetime as dt

    now = dt.datetime(2026, 5, 13, 15, 0, tzinfo=dt.timezone.utc)
    window = {
        "identity": {"source": "codex", "source_root_key": "root-a",
                     "logical_limit_key": "primary", "observed_slot": "primary",
                     "window_minutes": 300},
        "latest_capture_at": now, "freshness_state": "fresh",
        "age_seconds": 60, "stale_after_seconds": 3600,
    }
    base = _lib_doctor._check_data_codex_quota(SimpleNamespace(
        codex_quota_windows=[window], codex_quota_conflict_count=0))
    result = _lib_doctor._check_data_codex_quota(SimpleNamespace(
        codex_quota_windows=[window], codex_quota_conflict_count=0,
        codex_quota_unqualified_rollout_count=unqualified))
    assert result.severity == base.severity == "ok"
    if unqualified == 0:
        assert result == base
        return
    noun = "rollout" if unqualified == 1 else "rollouts"
    assert result.summary == (
        f"{base.summary}; {unqualified} {noun} with unreadable quota lines")
    assert result.details == {**base.details,
                              "unqualified_rollout_count": unqualified}
