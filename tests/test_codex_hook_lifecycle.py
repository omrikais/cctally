"""Codex Stop/SubagentStop lifecycle orchestration contracts for #294 S2."""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import multiprocessing as mp
import os
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import load_script, redirect_paths
from _codex_zstd_fixtures import token_records, write_rollout
from _lib_codex_hooks import (
    acquire_due_lifecycle_locks,
    codex_hook_roots,
    release_lifecycle_locks,
)
from _lib_source_identity import source_root_key

from tests._support_http import PRESENCE_BACKSTOP_SECONDS


def _hook_args(*, source: str = "codex") -> argparse.Namespace:
    return argparse.Namespace(
        explain=False,
        foreground=True,
        no_oauth=False,
        throttle_seconds=None,
        event=None,
        mock_oauth_response=None,
        source=source,
    )


def _root_key(path: Path) -> str:
    return source_root_key(str(path.resolve()))


def _hold_ingest_lock(lock_path: str, ready, release) -> None:
    """Model the quota verifier's locked projection apply in another process."""
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready.set()
        release.wait(PRESENCE_BACKSTOP_SECONDS)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    first = tmp_path / "codex-a"
    second = tmp_path / "codex-b"
    (first / "sessions").mkdir(parents=True)
    (second / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", f"{first},{second}")
    monkeypatch.setitem(
        ns,
        "_hook_tick_read_stdin_event",
        lambda: {
            "event": "Stop", "session_id": "codex-tick",
            "transcript_path": "", "cwd": "",
        },
    )
    return ns, first, second


def test_codex_foreground_tick_syncs_all_roots_but_alerts_only_due_root(
    runtime, monkeypatch, capsys,
):
    """One due root performs one all-root sync; a fresh root only reports."""
    ns, first, second = runtime
    first_key, second_key = _root_key(first), _root_key(second)
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    marker_dir.mkdir(parents=True)
    (marker_dir / f"{second_key}.last-success").touch()
    calls: list[tuple] = []

    class Cache:
        def close(self):
            calls.append(("cache-close",))

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns,
        "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: calls.append(("sync", lock_timeout))
        or SimpleNamespace(lock_contended=False),
    )
    monkeypatch.setitem(
        ns,
        "reconcile_codex_quota_projection",
        lambda *, source_root_keys, alert_eligible_root_keys, now=None,
        full_pass="inline": calls.append(
            ("reconcile", tuple(source_root_keys),
             tuple(alert_eligible_root_keys), full_pass)
        ) or SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0,
            blocks_orphaned=0, milestones_orphaned=0, alerts_dispatched=0,
        ),
    )
    monkeypatch.setitem(
        ns,
        "maybe_record_codex_budget_milestone",
        lambda saved, **kwargs: calls.append(("budget", saved)) or 0,
    )

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    assert calls[0] == ("sync", 0)
    reconcile = next(call for call in calls if call[0] == "reconcile")
    assert reconcile[1] == tuple(sorted((first_key, second_key)))
    assert reconcile[2] == (first_key,)
    assert reconcile[3] == "defer", (
        "the hook must hand EVERY whole-history quota pass to a detached "
        "worker rather than run one on the blocking path")
    assert [call[0] for call in calls].count("budget") == 1
    assert (marker_dir / f"{first_key}.last-success").is_file()
    assert (marker_dir / f"{second_key}.last-success").is_file()
    assert capsys.readouterr().out == capsys.readouterr().err == ""


def test_codex_tick_cache_contention_is_silent_and_touches_no_marker(
    runtime, monkeypatch, capsys,
):
    """A contended shared Codex cache lock is a successful no-op."""
    ns, first, second = runtime
    keys = {_root_key(first), _root_key(second)}
    calls: list[str] = []

    class Cache:
        def close(self):
            calls.append("cache-close")

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns,
        "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: calls.append("sync")
        or SimpleNamespace(lock_contended=True),
    )
    monkeypatch.setitem(
        ns,
        "reconcile_codex_quota_projection",
        lambda **kwargs: calls.append("reconcile"),
    )
    monkeypatch.setitem(
        ns,
        "maybe_record_codex_budget_milestone",
        lambda saved, **kwargs: calls.append("budget") or 0,
    )

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    assert calls == ["sync", "cache-close"]
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    assert not any((marker_dir / f"{key}.last-success").exists() for key in keys)
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_codex_tick_retries_budget_after_quota_worker_holds_ingest_lock(
    runtime, monkeypatch, capsys,
):
    """A verifier overlap must not acknowledge away the budget-alert retry.

    The detached quota verifier spends its observation load outside the ingest
    lock, then holds that lock while applying its projection.  A following hook
    tick can therefore reach the separate authoritative Codex-budget cycle
    while the verifier owns the lock.  The authoritative API reports that
    timeout as ``ran=False``; the hook must leave its lifecycle markers due so
    the first tick after the verifier commits evaluates the budget leg.
    """
    ns, _first, _second = runtime
    ns["open_db"]().close()
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-06-15T12:00:00Z")
    import _cctally_core
    _cctally_core.CONFIG_PATH.write_text(json.dumps({
        "display": {"tz": "utc"},
        "budget": {"codex": {
            "amount_usd": 100.0,
            "period": "calendar-month",
            "alerts_enabled": True,
            "alert_thresholds": [90],
        }},
    }) + "\n")
    monkeypatch.setitem(
        ns, "_sum_codex_cost_for_range",
        lambda start, end, *, speed="auto", pricing_provenance=None: 100.0,
    )
    monkeypatch.setitem(
        ns, "_dispatch_alert_notification",
        lambda payload, *, mode="real", **kwargs: "queued",
    )

    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: SimpleNamespace(
            lock_contended=False),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0,
            blocks_orphaned=0, milestones_orphaned=0,
            alerts_dispatched=0),
    )

    import _cctally_journal

    real_ingest = _cctally_journal.run_stats_ingest

    def short_authoritative_wait(*, mode="opportunistic", **kwargs):
        return real_ingest(mode=mode, timeout_s=0.05, **kwargs)

    monkeypatch.setattr(
        _cctally_journal, "run_stats_ingest", short_authoritative_wait)

    ctx = mp.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    holder = ctx.Process(
        target=_hold_ingest_lock,
        args=(str(_cctally_core.JOURNAL_INGEST_LOCK_PATH), ready, release),
    )
    holder.start()
    try:
        assert ready.wait(PRESENCE_BACKSTOP_SECONDS), "quota-worker lock holder never became ready"
        assert ns["cmd_hook_tick"](_hook_args()) == 0
        marker_dir = ns["APP_DIR"] / "codex-hook-tick"
        first_markers = tuple(marker_dir.glob("*.last-success"))
        first_log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
        conn = ns["open_db"]()
        try:
            first_budget_rows = conn.execute(
                "SELECT threshold FROM budget_milestones "
                "WHERE vendor='codex' ORDER BY threshold"
            ).fetchall()
        finally:
            conn.close()
    finally:
        release.set()
        # timing-budget: the lock-holding child has exited now that `release` is set, so `exitcode` can be read
        holder.join(timeout=PRESENCE_BACKSTOP_SECONDS)
        assert holder.exitcode == 0

    assert ns["cmd_hook_tick"](_hook_args()) == 0
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    final_markers = tuple(marker_dir.glob("*.last-success"))
    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    conn = ns["open_db"]()
    try:
        final_budget_rows = conn.execute(
            "SELECT threshold FROM budget_milestones "
            "WHERE vendor='codex' ORDER BY threshold"
        ).fetchall()
    finally:
        conn.close()

    assert first_markers == (), (
        "the contended tick acknowledged its lifecycle markers, so the next "
        "tick cannot retry the skipped Codex-budget evaluation")
    assert first_budget_rows == []
    assert "sync=contended" in first_log and "result=noop" in first_log
    assert len(final_markers) == 2, (
        "the first uncontended tick did not complete and acknowledge both roots")
    assert [row["threshold"] for row in final_budget_rows] == [90]
    assert "result=success" in log
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_codex_tick_hands_a_declined_byte_zero_replay_to_a_drain_worker(
    runtime, monkeypatch, capsys,
):
    """A budgeted tick cannot run the replay, and on a hook-only install
    nothing else ever will — no dashboard, no `codex quota`, no `cache-sync`.
    Before the hand-off, every tick from cache migration 035 onwards returned at
    the decline and Codex ingest froze permanently while the lifecycle line, the
    ingest-backlog leg and the dashboard envelope all reported a drained store.
    """
    ns, _first, _second = runtime
    calls: list[str] = []
    spawned: list[str] = []

    class Cache:
        def close(self):
            calls.append("cache-close")

    import _cctally_cache as cache_mod
    import _cctally_update
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: spawned.append(command) or True)
    # #997 D8: the rebuild workers spawn through the pid-returning seam.
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached_with_pid",
        lambda command, env=None: spawned.append(command) or os.getpid())
    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: calls.append("sync")
        or SimpleNamespace(
            lock_contended=False, deferred_reason="replay_pending",
            backlog_files=0),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: calls.append("reconcile") or SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0, alerts_dispatched=0),
    )
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone",
        lambda saved, **kwargs: calls.append("budget") or 0,
    )

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    assert spawned == [cache_mod.CODEX_REPLAY_DRAIN_COMMAND], (
        "the tick declined the replay and handed the drain to nobody — the "
        "install is frozen and every surface reports fine")
    line = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert "sync=deferred" in line
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_codex_tick_defers_a_pending_quota_index_and_leaves_markers_due(
    runtime, monkeypatch, capsys,
):
    """#977 C5: while the quota index is rebuilt off the hook, the budgeted
    sync stops before the quota-bearing file. Acknowledging that tick as a
    success would throttle the root for fifteen seconds and report a sync
    that journaled nothing as `result=success`."""
    ns, _first, _second = runtime
    calls: list[str] = []

    class Cache:
        def close(self):
            calls.append("cache-close")

    import _cctally_update
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached", lambda command: True)
    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: calls.append("sync")
        or SimpleNamespace(
            lock_contended=False, deferred_reason="quota_index_pending",
            backlog_files=3),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: calls.append("reconcile") or SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0, alerts_dispatched=0),
    )
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone",
        lambda saved, **kwargs: calls.append("budget") or 0,
    )

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    lines = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text().splitlines()
    assert len(lines) == 2  # one per due root
    for line in lines:
        fields = dict(
            token.split("=", 1) for token in line.split()[1:] if "=" in token)
        assert fields["sync"] == "deferred"
        assert fields["result"] == "noop"
        assert fields["reason"] == "quota_index_pending"
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    assert not list(marker_dir.glob("*.last-success")), (
        "a deferred tick acknowledged its roots")
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_codex_tick_records_what_the_blanket_except_swallowed(
    runtime, monkeypatch, capsys,
):
    """A `result=error` tick with nothing else recorded is undiagnosable.

    This already cost a debugging round: a changed keyword signature raised
    TypeError inside the hook's blanket except and presented as a silent error
    tick indistinguishable from a database failure. Class and message only — no
    traceback, and stdout/stderr stay contractually silent.
    """
    ns, _first, _second = runtime

    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())

    def _boom(conn, **kwargs):
        raise TypeError("sync_codex_cache() got an unexpected keyword 'nope'")

    monkeypatch.setitem(ns, "sync_codex_cache", _boom)

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert "result=error" in log
    assert "error=TypeError: sync_codex_cache() got an unexpected keyword" in log
    assert "Traceback" not in log
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_the_lifecycle_line_keeps_its_fixed_columns_parseable(runtime):
    """`error` is appended LAST and collapsed to one line, so a multi-line
    message cannot split the record or shift a fixed column."""
    import _cctally_record

    line = _cctally_record._codex_lifecycle_log_line(
        source_root_key="rk", event="Stop", sync="error", result="error",
        blocks=0, milestones=0, alert_eligible_roots=1, quota_alerts=0,
        budget_alerts=0, dur_ms=7, error="ValueError: one\ntwo\n  three")
    assert line.count("\n") == 0
    assert " result=error error=ValueError: one two three" in line
    assert line.index("dur_ms=") < line.index("error=")

    # Absent by default: the ordinary success line is byte-unchanged.
    plain = _cctally_record._codex_lifecycle_log_line(
        source_root_key="rk", event="Stop", sync="ok", result="success",
        blocks=0, milestones=0, alert_eligible_roots=1, quota_alerts=0,
        budget_alerts=0, dur_ms=7)
    assert plain.endswith("result=success")


def test_a_free_text_error_cannot_override_a_fixed_column(runtime):
    """Last position does not protect the fixed columns — it endangers them.

    The line's only real reader is a LAST-WINS dict comprehension over
    whitespace tokens (`_parse_codex_lifecycle_log`), so a `k=v` substring
    inside an exception message beats the real field, and being last on the
    line is exactly what makes it win.
    """
    import _cctally_core
    import _cctally_doctor
    import _cctally_record

    ns, _first, _second = runtime
    line = _cctally_record._codex_lifecycle_log_line(
        source_root_key="rk", event="Stop", sync="error", result="error",
        blocks=0, milestones=0, alert_eligible_roots=1, quota_alerts=0,
        budget_alerts=0, dur_ms=7,
        error="ValueError: expected result=success provider=claude dur_ms=0")
    assert "expected" in line, "the message was discarded rather than defused"

    log = _cctally_core.HOOK_TICK_LOG_PATH
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(line + "\n", encoding="utf-8")
    records = _cctally_doctor._codex_lifecycle_activity_24h(
        root_keys={"rk"}, now_utc=dt.datetime.now(dt.timezone.utc))

    assert "rk" in records, (
        "an exception message overrode the record's own `provider` field, so "
        "the errored tick vanished from doctor's Codex lifecycle view entirely")
    assert records["rk"]["error_count_24h"] == 1, (
        "an exception message overrode the record's own `result` field, so an "
        "errored tick is counted as a success")
    assert records["rk"]["success_count_24h"] == 0


def test_the_error_field_never_carries_a_filesystem_path(runtime):
    """The docstring promises "only the bounded event label, opaque source root
    key, aggregate counts and duration" — and the whole `OSError` family breaks
    that promise through `str(exc)`, which embeds `filename`. A single
    `PermissionError` on a rollout puts a username AND a conversation UUID into
    a durable log. A traceback was already rejected for carrying paths; this
    carries the same thing without one.
    """
    import _cctally_record

    exc = PermissionError(
        13, "Permission denied",
        "/Users/someone/.codex/sessions/2026/07/31/"
        "rollout-2026-07-31T09-00-00-0199aa11-bb22-cc33-dd44-ee55ff667788.jsonl")
    line = _cctally_record._codex_lifecycle_log_line(
        source_root_key="rk", event="Stop", sync="error", result="error",
        blocks=0, milestones=0, alert_eligible_roots=1, quota_alerts=0,
        budget_alerts=0, dur_ms=7,
        error=_cctally_record._hook_log_error_detail(exc))

    assert "someone" not in line
    assert "0199aa11" not in line
    assert "/Users/" not in line
    assert ".jsonl" not in line
    assert "PermissionError" in line, "the class must survive; it is the whole "\
        "reason the field exists"
    assert "Permission denied" in line


def test_a_conversation_id_is_redacted_outside_absolute_path_form(runtime):
    """The path rule alone does not make the promise true.

    It matches only an ABSOLUTE or `~`-relative root, because the negative
    lookbehind that keeps `Input/output error` intact also refuses every
    separator in a RELATIVE path — each one has a word character in front of it.
    The `OSError` narrowing hides that for the one family whose `filename` it
    drops, but these callers are blanket `except` blocks: any OTHER type quoting
    a rollout relatively, and a bare conversation key in one of our own
    `ValueError(f"… {key}")` messages, walked straight into the durable log.
    Widening the path rule to reach them is the same edit that starts eating
    prose, so the identifier gets its own rule: a canonical UUID cannot occur in
    prose.
    """
    import _cctally_record

    relative = _cctally_record._hook_log_error_detail(
        RuntimeError(
            "torn rollout .codex/sessions/2026/07/31/"
            "rollout-2026-07-31T09-00-00-0199aa11-bb22-cc33-dd44-ee55ff667788"
            ".jsonl"))
    assert "0199aa11" not in relative, (
        "a relative rollout path on a non-OSError type carried the "
        "conversation id into the log")

    bare = _cctally_record._hook_log_error_detail(
        ValueError("unknown conversation 0199aa11-bb22-cc33-dd44-ee55ff667788"))
    assert "0199aa11" not in bare, (
        "a bare conversation key carried the conversation id into the log")
    assert "unknown conversation" in bare, (
        "the diagnostic half was scrubbed along with the identifier")


def test_a_pathless_error_is_left_readable(runtime):
    """Defusing must not gut the diagnostic — the field exists because a bare
    `result=error` already cost a debugging round."""
    import _cctally_record

    detail = _cctally_record._hook_log_error_detail(
        TypeError("sync_codex_cache() got an unexpected keyword 'nope'"))
    assert detail == (
        "TypeError: sync_codex_cache() got an unexpected keyword 'nope'")
    # `I/O` is not a path, and scrubbing must not treat it as one.
    assert _cctally_record._hook_log_error_detail(
        OSError(5, "Input/output error")) == "OSError: [Errno 5] Input/output error"


def test_codex_tick_defers_a_pending_stats_epoch_rebuild(
    runtime, monkeypatch, capsys,
):
    """The one unbounded operation `defer` and the ingest budget cannot reach.

    An index-epoch bump makes the first `open_db()` after an upgrade replay the
    whole journal, and that happens before any of the hook's own bounding gets
    a say. Measured on a real 211K-observation / 1,859-rollout store the first
    post-bump tick cost 82.05s wall, 76.45s of it the rebuild — against Codex's
    30-second kill, after which nothing is committed and the next tick repeats
    it. The tick must hand the rebuild off and do nothing else.
    """
    ns, _first, _second = runtime
    calls: list[str] = []
    spawned: list[str] = []

    import _cctally_store as store
    import _cctally_update
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: spawned.append(command) or True)
    # #997 D8: the rebuild workers spawn through the pid-returning seam.
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached_with_pid",
        lambda command, env=None: spawned.append(command) or os.getpid())
    monkeypatch.setitem(
        ns, "open_cache_db", lambda: calls.append("open-cache") or None)
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, **kwargs: calls.append("sync") or SimpleNamespace(
            lock_contended=False),
    )
    import _cctally_record
    monkeypatch.setattr(
        _cctally_record, "_stats_epoch_rebuild_pending", lambda: True)

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    assert calls == [], (
        "the tick opened the cache and ran the sync behind a pending epoch "
        "rebuild, so `open_db()` was about to replay the whole journal inline")
    assert spawned == [store.STATS_EPOCH_REBUILD_COMMAND]
    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert "sync=deferred" in log and "result=noop" in log
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    assert not any(marker_dir.glob("*.last-success")), (
        "a deferred tick must not consume the lifecycle throttle — the next "
        "Codex turn has to re-check whether the rebuild landed")
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_the_epoch_probe_only_fires_on_a_readable_wrong_epoch_index(
    runtime, monkeypatch, tmp_path,
):
    """A missing index is a fresh install (cheap to build, and skipping it
    would leave the hook with nothing to do forever); an unreadable one belongs
    to the corruption auto-heal; a legacy one takes the migration route."""
    import sqlite3
    import _cctally_core
    import _cctally_record

    path = ns_path = tmp_path / "epoch-probe.db"
    monkeypatch.setattr(_cctally_core, "DB_PATH", ns_path)
    assert _cctally_record._stats_epoch_rebuild_pending() is False

    def _stamp(version: int) -> None:
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(f"PRAGMA user_version = {version}")
            conn.commit()
        finally:
            conn.close()

    _stamp(_cctally_core.STATS_INDEX_EPOCH)
    assert _cctally_record._stats_epoch_rebuild_pending() is False
    _stamp(_cctally_core.LEGACY_STATS_HEAD)
    assert _cctally_record._stats_epoch_rebuild_pending() is False
    _stamp(_cctally_core.STATS_INDEX_EPOCH - 1)
    assert _cctally_record._stats_epoch_rebuild_pending() is True
    path.write_bytes(b"not a database at all")
    assert _cctally_record._stats_epoch_rebuild_pending() is False


def test_codex_tick_excludes_a_contended_root_from_alerts_but_not_reporting(
    runtime, monkeypatch,
):
    """A per-root lifecycle lock narrows claims without narrowing the S1 sync."""
    ns, first, second = runtime
    first_key, second_key = _root_key(first), _root_key(second)
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    marker_dir.mkdir(parents=True)
    held_fd = os.open(marker_dir / f"{second_key}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    calls: list[tuple] = []

    class Cache:
        def close(self):
            calls.append(("cache-close",))

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: calls.append(("sync", lock_timeout))
        or SimpleNamespace(lock_contended=False),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda *, source_root_keys, alert_eligible_root_keys, now=None,
        full_pass="inline": calls.append(
            ("reconcile", tuple(source_root_keys),
             tuple(alert_eligible_root_keys), full_pass)
        ) or SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0,
            blocks_orphaned=0, milestones_orphaned=0, alerts_dispatched=0,
        ),
    )
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda saved, **kwargs: 0,
    )
    try:
        assert ns["cmd_hook_tick"](_hook_args()) == 0
    finally:
        fcntl.flock(held_fd, fcntl.LOCK_UN)
        os.close(held_fd)

    reconcile = next(call for call in calls if call[0] == "reconcile")
    assert reconcile[1] == tuple(sorted((first_key, second_key)))
    assert reconcile[2] == (first_key,)
    assert (marker_dir / f"{first_key}.last-success").is_file()
    assert not (marker_dir / f"{second_key}.last-success").exists()


def test_codex_tick_failure_leaves_every_due_marker_unmodified(runtime, monkeypatch):
    """Sync/projection/budget failure can never partially acknowledge a root."""
    ns, first, second = runtime

    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns,
        "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: SimpleNamespace(lock_contended=False),
    )

    def fail_projection(**_kwargs):
        raise RuntimeError("projection boom")

    monkeypatch.setitem(ns, "reconcile_codex_quota_projection", fail_projection)
    assert ns["cmd_hook_tick"](_hook_args()) == 0

    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    assert not (marker_dir / f"{_root_key(first)}.last-success").exists()
    assert not (marker_dir / f"{_root_key(second)}.last-success").exists()


def test_codex_tick_budget_evaluation_failure_leaves_markers_unmodified(
    runtime, monkeypatch,
):
    """The strict lifecycle observes budget-core failures before acknowledging."""
    ns, first, second = runtime

    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: SimpleNamespace(lock_contended=False),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0,
            blocks_orphaned=0, milestones_orphaned=0, alerts_dispatched=0,
        ),
    )
    ns["open_db"]().close()
    import _cctally_core
    _cctally_core.CONFIG_PATH.write_text(json.dumps({
        "display": {"tz": "utc"},
        "budget": {"codex": {
            "amount_usd": 100.0,
            "period": "calendar-month",
            "alerts_enabled": True,
            "alert_thresholds": [90],
        }},
    }) + "\n")

    def fail_budget_sum(*_args, **_kwargs):
        raise RuntimeError("budget boom")

    monkeypatch.setitem(ns, "_sum_codex_cost_for_range", fail_budget_sum)
    assert ns["cmd_hook_tick"](_hook_args()) == 0

    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    assert not (marker_dir / f"{_root_key(first)}.last-success").exists()
    assert not (marker_dir / f"{_root_key(second)}.last-success").exists()
    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert "result=error" in log
    assert "result=success" not in log


@pytest.mark.parametrize(
    ("quota_alerts", "budget_alerts"),
    [(0, 0), (2, 1)],
)
def test_codex_lifecycle_logs_alert_counts_separately_from_eligibility(
    runtime, monkeypatch, quota_alerts, budget_alerts,
):
    ns, first, second = runtime

    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: SimpleNamespace(lock_contended=False),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: SimpleNamespace(
            blocks_upserted=1, milestones_upserted=1,
            blocks_orphaned=0, milestones_orphaned=0,
            alerts_dispatched=quota_alerts,
        ),
    )
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone",
        lambda _saved, **kwargs: budget_alerts,
    )

    assert ns["cmd_hook_tick"](_hook_args()) == 0
    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert "alert_eligible_roots=2" in log
    assert f"quota_alerts={quota_alerts}" in log
    assert f"budget_alerts={budget_alerts}" in log


def test_codex_lifecycle_throttle_boundary_is_due_at_exactly_fifteen_seconds(runtime):
    """A 14.999s marker is fresh; the 15.0s boundary is eligible."""
    ns, first, _second = runtime
    root = codex_hook_roots([first])[0]
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    marker_dir.mkdir(parents=True)
    marker_path = marker_dir / f"{root.source_root_key}.last-success"
    marker_path.touch()
    now = 1_000_000.0

    os.utime(marker_path, (now - 14.999, now - 14.999))
    assert acquire_due_lifecycle_locks(ns["APP_DIR"], [root], now=now) == []

    os.utime(marker_path, (now - 15.0, now - 15.0))
    locks = acquire_due_lifecycle_locks(ns["APP_DIR"], [root], now=now)
    try:
        assert [lock.root.source_root_key for lock in locks] == [root.source_root_key]
    finally:
        release_lifecycle_locks(locks)


def test_hook_tick_source_parser_is_explicit_and_default_stays_claude(runtime):
    ns, _first, _second = runtime
    parser = ns["build_parser"]()
    assert parser.parse_args(["hook-tick", "--foreground", "--source", "codex"]).source == "codex"
    assert parser.parse_args(["hook-tick", "--foreground"]).source == "claude"
    with pytest.raises(SystemExit):
        parser.parse_args(["hook-tick", "--source", "not-a-provider"])


def test_codex_tick_drains_stdin_before_discovering_roots(runtime, monkeypatch):
    """The native handler's payload is consumed before any lifecycle work."""
    ns, _first, _second = runtime
    order: list[str] = []
    record = sys.modules["_cctally_record"]
    monkeypatch.setattr(record, "_hook_tick_read_stdin_event", lambda: order.append("stdin"))
    monkeypatch.setattr(record, "_codex_lifecycle_roots", lambda: order.append("roots") or [])

    assert ns["cmd_hook_tick"](_hook_args()) == 0
    # Two discoveries, and stdin precedes BOTH. #769 S6 made the ticket write
    # itself read the configured roots, because a Codex ticket now carries the
    # digest of the hook configuration it was written under; the lifecycle body
    # then reads them again for its own work.
    assert order == ["stdin", "roots", "roots"]


def test_codex_hook_records_dashboard_activity_before_lifecycle_work(
    runtime, monkeypatch,
):
    """The writer signal exists even when the lifecycle body later no-ops."""
    ns, first, _second = runtime
    transcript = first / "sessions" / "active.jsonl"
    transcript.write_text("{}\n")
    record = sys.modules["_cctally_record"]
    monkeypatch.setattr(
        record,
        "_hook_tick_read_stdin_event",
        lambda: {"event": "Stop", "transcript_path": str(transcript)},
    )
    monkeypatch.setattr(record, "_cmd_hook_tick_codex", lambda *a, **k: 0)

    assert ns["cmd_hook_tick"](_hook_args()) == 0
    import _lib_ingest_frontier as frontier
    rows = [
        json.loads(line)
        for line in frontier.activity_marker_path(ns["APP_DIR"]).read_text().splitlines()
    ]
    row = rows[-1]
    assert row["provider"] == "codex"
    assert row["path"] == str(transcript)
    # #769 S6: the ledger generation and sequence ride on every ticket.
    assert isinstance(row["epoch"], str) and row["epoch"]
    assert row["seq"] == 1


def test_claude_hook_parent_records_dashboard_activity_before_return(
    runtime, monkeypatch,
):
    """The detached Claude path tickets its transcript before the fork returns."""
    ns, first, _second = runtime
    transcript = first / "claude-active.jsonl"
    transcript.write_text("{}\n")
    record = sys.modules["_cctally_record"]
    monkeypatch.setattr(
        record,
        "_hook_tick_read_stdin_event",
        lambda: {"event": "Stop", "transcript_path": str(transcript)},
    )
    monkeypatch.setattr(record.os, "fork", lambda: 12345)
    args = _hook_args(source="claude")
    args.foreground = False

    assert ns["cmd_hook_tick"](args) == 0
    import _lib_ingest_frontier as frontier
    rows = [
        json.loads(line)
        for line in frontier.activity_marker_path(ns["APP_DIR"]).read_text().splitlines()
    ]
    row = rows[-1]
    assert row["provider"] == "claude"
    assert row["path"] == str(transcript)
    assert isinstance(row["epoch"], str) and row["epoch"]
    assert row["seq"] == 1
    # A Claude ticket carries no Codex configuration generation.
    assert "cfg" not in row


@pytest.mark.parametrize("source", ["claude", "codex"])
def test_hook_ticket_failure_invalidates_the_dashboard_frontier(
    runtime, monkeypatch, source,
):
    """A failed ticket write cannot leave a caught-up marker authoritative.

    The production regression this catches is discarding
    ``record_activity(False)`` at either hook entry point.  Removing the prior
    marker is the fail-closed signal consumed by the dashboard's next ordinary
    frontier plan; the hook itself remains a successful best-effort no-op.
    """
    ns, first, _second = runtime
    transcript = first / "sessions" / f"{source}-active.jsonl"
    transcript.write_text("{}\n")
    record = sys.modules["_cctally_record"]
    monkeypatch.setattr(
        record,
        "_hook_tick_read_stdin_event",
        lambda: {"event": "Stop", "transcript_path": str(transcript)},
    )
    frontier = ns["_load_sibling"]("_lib_ingest_frontier")
    marker = frontier.activity_marker_path(ns["APP_DIR"])
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps({"provider": source, "path": str(transcript)}) + "\n"
    )

    def fail_ticket_write(*_args, **_kwargs):
        raise OSError("forced activity-ticket write failure")

    real_record_activity = frontier.record_activity

    def record_with_failed_write(*args, **kwargs):
        real_write = frontier.os.write
        frontier.os.write = fail_ticket_write
        try:
            return real_record_activity(*args, **kwargs)
        finally:
            frontier.os.write = real_write

    monkeypatch.setattr(frontier, "record_activity", record_with_failed_write)

    args = _hook_args(source=source)
    if source == "codex":
        monkeypatch.setattr(record, "_cmd_hook_tick_codex", lambda *a, **k: 0)
    else:
        args.foreground = False
        monkeypatch.setattr(record.os, "fork", lambda: 12345)

    assert ns["cmd_hook_tick"](args) == 0
    assert not marker.exists()


@pytest.mark.parametrize("handler,expected", [
    ({"type": "command", "command": "/usr/local/bin/cctally hook-tick"}, True),
    ({"type": "prompt", "command": "/usr/local/bin/cctally hook-tick"}, False),
    ({"type": "command", "command":
      "/bin/false /usr/local/bin/cctally hook-tick"}, False),
    ({"type": "command", "command": "cctally hook-tick"}, False),
])
def test_dashboard_claude_trust_requires_exact_absolute_command(
    handler, expected,
):
    import _lib_ingest_frontier as frontier

    assert frontier.is_dashboard_activity_claude_hook_handler(handler) is expected


# --------------------------------------------------------------------------
# #341 Task 2 Step 7: throttle marker keys by (source_root_key, account_key).
# --------------------------------------------------------------------------

import base64  # noqa: E402
from _lib_codex_hooks import mark_lifecycle_success  # noqa: E402
import _lib_accounts as _accts  # noqa: E402


def _b64(obj) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(obj).encode("utf-8")).decode("ascii").rstrip("=")


def _codex_auth(account_id: str, email: str) -> str:
    id_token = (
        f"{_b64({'alg': 'RS256'})}."
        f"{_b64({'email': email, 'https://api.openai.com/auth': {'chatgpt_account_id': account_id}})}."
        "sig"
    )
    return json.dumps({"tokens": {"id_token": id_token}})


def test_codex_throttle_marker_keys_by_account_switch_bypasses(tmp_path, monkeypatch):
    """A mid-interval account switch bypasses the prior account's throttle: the
    marker keys by (source_root_key, account_key), so the new account's marker is
    absent and the first post-switch tick is due (spec §1)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    home = tmp_path / "codex-shared"
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    [root] = codex_hook_roots([home])
    app_dir = ns["_cctally_core"].APP_DIR
    now = 1000.0

    # Account A active -> due, marker carries A's key.
    (home / "auth.json").write_text(_codex_auth("acct-a", "a@x.com"))
    key_a = _accts.account_key("codex", "acct-a\0a@x.com")
    locks = acquire_due_lifecycle_locks(app_dir, [root], now=now)
    assert [lk.root.source_root_key for lk in locks] == [root.source_root_key]
    assert locks[0].marker_path.name == f"{root.source_root_key}.{key_a}.last-success"
    mark_lifecycle_success(locks)
    release_lifecycle_locks(locks)

    # Same account A within the throttle window -> suppressed.
    assert acquire_due_lifecycle_locks(app_dir, [root], now=now + 1.0) == []

    # Switch to account B within the same window -> NOT throttled (B's marker
    # is absent), so the first post-switch tick observes the new account.
    (home / "auth.json").write_text(_codex_auth("acct-b", "b@x.com"))
    key_b = _accts.account_key("codex", "acct-b\0b@x.com")
    locks_b = acquire_due_lifecycle_locks(app_dir, [root], now=now + 2.0)
    try:
        assert [lk.root.source_root_key for lk in locks_b] == [root.source_root_key]
        assert locks_b[0].marker_path.name == (
            f"{root.source_root_key}.{key_b}.last-success")
    finally:
        release_lifecycle_locks(locks_b)


def test_codex_throttle_marker_unattributed_keeps_legacy_name(tmp_path, monkeypatch):
    """No auth.json (api-key / no identity) keeps the byte-stable legacy marker
    name (no account suffix) — single-account / no-auth installs are unchanged."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    home = tmp_path / "codex-noauth"
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    [root] = codex_hook_roots([home])
    app_dir = ns["_cctally_core"].APP_DIR
    locks = acquire_due_lifecycle_locks(app_dir, [root], now=1000.0)
    try:
        assert locks[0].marker_path.name == f"{root.source_root_key}.last-success"
    finally:
        release_lifecycle_locks(locks)


# ── #719 §2.5: the account-suffix filter's REJECT path ────────────────────


def test_liveness_markers_reject_a_suffix_that_is_not_an_account_key(
    tmp_path, monkeypatch,
):
    """A bare `*` glob would admit backup-like siblings.

    The regression this pins is silent in both directions: a widened pattern
    inflates `marker_count` AND lets a stale root read `recent` off a file
    that no lifecycle tick ever wrote.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_doctor

    base = ns["_cctally_core"].APP_DIR / "codex-hook-tick"
    base.mkdir(parents=True)
    root_key = "root-a"
    account = "0123456789abcdef" * 2
    # 32 hex digits spelled in upper case. Its lower-case twin is deliberately
    # NOT `account`, so the marker cannot collide with the valid one on a
    # case-insensitive filesystem (APFS) and the glob-then-filter path is
    # exercised on both that and the case-sensitive Linux matrix.
    upper_account = "ABCDEF0123456789" * 2
    assert upper_account.lower() != account
    stale = 1_600_000_000.0
    fresh = stale + 30 * 24 * 3600

    for name, stamp in (
        (f"{root_key}.last-success", stale),
        (f"{root_key}.{account}.last-success", stale),
        # Rejected: not 32 LOWER-case hex characters.
        (f"{root_key}.bak.last-success", fresh),
        (f"{root_key}.{account}0.last-success", fresh),
        (f"{root_key}.{'g' * 32}.last-success", fresh),
        (f"{root_key}.{upper_account}.last-success", fresh),
        # Rejected: a different root's marker.
        (f"root-b.{account}.last-success", fresh),
    ):
        path = base / name
        path.write_text("", encoding="utf-8")
        os.utime(path, (stamp, stamp))

    records = _cctally_doctor._codex_hook_liveness_markers(root_keys={root_key})

    assert records[root_key]["marker_count"] == 2
    assert records[root_key]["last_success_at"] == dt.datetime.fromtimestamp(
        stale, dt.timezone.utc)
    assert records[root_key]["unavailable"] is False


def test_liveness_markers_report_never_when_only_rejected_suffixes_exist(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_doctor

    base = ns["_cctally_core"].APP_DIR / "codex-hook-tick"
    base.mkdir(parents=True)
    marker = base / "root-a.bak.last-success"
    marker.write_text("", encoding="utf-8")

    records = _cctally_doctor._codex_hook_liveness_markers(root_keys={"root-a"})

    assert records["root-a"] == {
        "last_success_at": None, "marker_count": 0, "unavailable": False,
    }


def test_deferral_liveness_doctor_reader_and_rollover(tmp_path, monkeypatch):
    """#981 T-A5 / P2 / P4. Repeated due hooks under continuing appends stay
    deferred while the snapshot cannot be proven complete (a declined
    byte-zero replay), doctor's lifecycle reader counts those ticks as
    neither success nor error, and a deferral spanning a period boundary
    drops only the prior period's pending crossing; the first eligible hook
    then evaluates. Detects: a deferral reported as a success or an error, a
    crossing fabricated for a period that ended unevaluated, and a hook that
    never resumes evaluation."""
    from test_968_gate_reader_contracts import BudgetHarness
    import _cctally_doctor as doctor
    h = BudgetHarness(tmp_path, monkeypatch, codex_budget={
        "amount_usd": 0.001, "period": "calendar-month",
        "alerts_enabled": True, "alert_thresholds": [50]})
    h.rollout("seed", 3)
    h.seed_sync()
    conn = h.cache_conn()
    conn.execute("INSERT OR REPLACE INTO cache_meta(key,value) VALUES(?, '1')",
                 (h.cache.CODEX_REPLAY_FROM_ZERO_KEY,))
    conn.commit()
    conn.close()

    def lifecycle():
        return doctor._codex_lifecycle_activity_24h(
            root_keys={h.root_key},
            now_utc=dt.datetime.now(dt.timezone.utc))

    for turns in (4, 5):  # the July spend already crosses 50% of $0.001
        h.rollout("seed", turns)
        h.hook()
        fields = h.log()[-1]
        assert (fields["sync"], fields["result"], fields.get("reason")) == (
            "deferred", "noop", "budget_replay_pending")
        assert not h.marker().exists()
        assert lifecycle() == {}, "a deferral counted as success or error"
    assert h.budget_rows() == [] and h.spend == []

    # The period ends while deferred; the replay drain then runs.
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-08-02T12:00:00Z")
    h.seed_sync()
    h.hook()

    fields = h.log()[-1]
    assert (fields["sync"], fields["result"]) == ("ok", "success"), fields
    assert h.marker().is_file()
    (start, account, total), = h.spend
    assert start == dt.datetime(2026, 8, 1, tzinfo=dt.timezone.utc)
    assert account is None and total == 0.0
    assert h.budget_rows() == [], (
        "the July crossing was fabricated after its period ended")
    row = lifecycle()[h.root_key]
    assert (row["success_count_24h"], row["error_count_24h"]) == (1, 0)
    assert row["last_tick_at"] is not None


# ── #1069: the hook acknowledges only an applied or current projection ──────

def _stub_hook_legs(ns, monkeypatch, projections, *, budget_calls=None):
    """Stub the sync and the reconcile; ``projections`` yields one result per
    tick. The budget leg stays real unless the caller replaces it."""
    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: SimpleNamespace(
            lock_contended=False))
    results = iter(projections)
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection", lambda **kwargs: next(results))
    if budget_calls is not None:
        monkeypatch.setitem(
            ns, "maybe_record_codex_budget_milestone",
            lambda saved, **kwargs: budget_calls.append(1) or 0)


def _projection(status, *, blocks=0, milestones=0):
    return SimpleNamespace(
        blocks_upserted=blocks, milestones_upserted=milestones,
        blocks_orphaned=0, milestones_orphaned=0, alerts_dispatched=0,
        status=status)


def _markers(ns, *roots):
    marker_dir = ns["APP_DIR"] / "codex-hook-tick"
    return [(marker_dir / f"{_root_key(root)}.last-success").exists()
            for root in roots]


@pytest.mark.parametrize("status", [
    "deferred_verify", "deferred_model", "contended", "unavailable"])
def test_an_unapplied_projection_leaves_the_hook_unacknowledged(
    runtime, monkeypatch, status,
):
    """Detects a deferred or contended projection acknowledged as done: the
    lifecycle success marker throttles the next turn for 15 s, so stamping it
    over a projection that applied nothing leaves the window stale until an
    unrelated tick. The budget leg still runs (it does not depend on the
    projection); the tick logs a ``noop`` naming the status."""
    ns, first, second = runtime
    budget: list = []
    _stub_hook_legs(ns, monkeypatch, [_projection(status)], budget_calls=budget)

    assert ns["cmd_hook_tick"](_hook_args()) == 0
    assert budget == [1], "the budget leg did not run"
    assert _markers(ns, first, second) == [False, False]
    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert "result=noop" in log and f"reason=projection_{status}" in log, log
    assert "result=success" not in log


def test_an_empty_store_tick_is_current_and_acknowledged(runtime, monkeypatch):
    """Detects a fresh install whose hook never acknowledges a root (#1069
    Q4): with no quota observation and no projected row the real pass owes
    nothing, so it is ``current`` and the tick marks lifecycle success instead
    of handing a whole-history pass of nothing to the verify worker."""
    ns, first, second = runtime
    import _cctally_quota
    import _cctally_update

    spawned: list = []
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: spawned.append(command) or True)

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert _markers(ns, first, second) == [True, True], log
    assert "result=success" in log, log
    assert _cctally_quota.CODEX_QUOTA_VERIFY_COMMAND not in spawned


def test_repeated_unapplied_hooks_converge_once_the_blocker_clears(
    runtime, monkeypatch,
):
    """Detects an unacknowledged hook that either spawns a worker per tick or
    never recovers: repeated deferred ticks stay unacknowledged while the
    verify hand-off's attempt throttle bounds the spawns to one, and the first
    tick after the blocker clears acknowledges."""
    ns, first, second = runtime
    import _cctally_quota
    import _cctally_update
    spawned: list = []
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: spawned.append(command) or True)

    def deferring():
        _cctally_quota._defer_codex_quota_verification()
        return _projection("deferred_verify")

    ticks = iter([deferring, deferring, lambda: _projection("published")])

    class Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, *, lock_timeout, **_budget: SimpleNamespace(
            lock_contended=False))
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: next(ticks)())
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda saved, **kw: 0)

    for _ in range(2):
        assert ns["cmd_hook_tick"](_hook_args()) == 0
        assert _markers(ns, first, second) == [False, False]
    assert spawned == [_cctally_quota.CODEX_QUOTA_VERIFY_COMMAND], spawned
    assert ns["cmd_hook_tick"](_hook_args()) == 0
    assert _markers(ns, first, second) == [True, True]


def test_a_budget_failure_after_a_publication_keeps_its_counts(
    runtime, monkeypatch,
):
    """Detects lost projection evidence: a budget-leg exception after a
    committed publication logged the error line with zero projection counts,
    hiding that the quota projection did land. No success marker either way."""
    ns, first, second = runtime
    _stub_hook_legs(ns, monkeypatch, [_projection(
        "published", blocks=3, milestones=5)])

    def fail_budget(saved, **kwargs):
        raise RuntimeError("budget boom")

    monkeypatch.setitem(ns, "maybe_record_codex_budget_milestone", fail_budget)
    assert ns["cmd_hook_tick"](_hook_args()) == 0
    assert _markers(ns, first, second) == [False, False]
    lines = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text().splitlines()
    errors = [line for line in lines if "result=error" in line]
    assert errors and all(
        " blocks=3 " in line and " milestones=5 " in line for line in errors), (
        lines)


# ── #1070 T11: a hook whose alert work is pending (spec §5.6, Q13, Q16) ────

def _lock_is_free(path: Path) -> bool:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def test_an_alert_work_pending_tick_stays_unacknowledged_and_requests_the_worker(
    runtime, monkeypatch,
):
    """Detects an activation the hook acknowledges, or a worker requested
    while the hook still holds the lifecycle locks the worker needs: a tick
    whose projection carries ``alert_work_pending`` runs its budget leg, logs
    ``result=noop reason=alert_work_pending`` with the committed projection's
    status and counts, stamps no success marker, and requests the verify
    worker only after releasing every lifecycle lock."""
    ns, first, second = runtime
    import _cctally_quota

    budget: list = []
    projection = _projection("published", blocks=3, milestones=5)
    projection.alert_work_pending = True
    _stub_hook_legs(ns, monkeypatch, [projection], budget_calls=budget)
    lock_dir = ns["APP_DIR"] / "codex-hook-tick"
    free_at_request: list = []

    def request():
        free_at_request.append([
            _lock_is_free(lock_dir / f"{_root_key(root)}.lock")
            for root in (first, second)])
        return "spawned"

    monkeypatch.setattr(_cctally_quota, "_defer_codex_quota_verification", request)
    assert ns["cmd_hook_tick"](_hook_args()) == 0
    assert budget == [1], "the budget leg did not run"
    assert _markers(ns, first, second) == [False, False]
    assert free_at_request == [[True, True]], free_at_request
    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    lines = [line for line in log.splitlines() if "source_root_key=" in line]
    assert lines and all(
        "result=noop" in line and "reason=alert_work_pending" in line
        and " blocks=3 " in line and " milestones=5 " in line
        and "projection=published" in line for line in lines), lines


@pytest.mark.parametrize("held", [True, False])
def test_a_held_quota_recovery_obligation_requests_the_worker(
    runtime, monkeypatch, held,
):
    """Detects (machine safety): a hook that runs the #973 recovery
    obligation's whole-history replay and indexing inline (minutes of work
    against Codex's 30-second hook timeout), or that never requests the
    worker that completes it, so the obligation is held forever on a
    hook-only install. The hook requests the verify worker, once, after
    releasing its locks, and leaves the obligation to it."""
    ns, _first, _second = runtime
    import _cctally_cache
    import _cctally_journal
    import _cctally_quota

    conn = ns["open_cache_db"]()
    try:
        if held:
            conn.execute("BEGIN IMMEDIATE")
            _cctally_cache.arm_codex_quota_obligation(conn, "upgrade")
            conn.commit()
    finally:
        conn.close()
    _stub_hook_legs(ns, monkeypatch, [_projection("published")])
    requests: list = []
    recoveries: list = []
    monkeypatch.setattr(_cctally_quota, "_defer_codex_quota_verification",
                        lambda: requests.append(1) or "spawned")
    monkeypatch.setattr(
        _cctally_journal, "recover_quota_cache_from_journal",
        lambda *a, **k: recoveries.append(1) or {"complete": True})
    assert ns["cmd_hook_tick"](_hook_args()) == 0
    assert recoveries == [], "the hook ran the recovery inline"
    assert requests == ([1] if held else [])
    # Read raw: the stubbed legs replace `open_cache_db`.
    conn = sqlite3.connect(str(ns["_cctally_core"].CACHE_DB_PATH))
    try:
        assert (_cctally_cache.read_codex_quota_obligation(conn)
                is not None) is held
    finally:
        conn.close()


def test_concurrent_hooks_reserve_one_verify_spawn(runtime, monkeypatch):
    """Detects a throttle defeated by concurrent hooks (Q16): every hook that
    observes pending alert work requests the worker, so the marker's check and
    stamp are serialized — a hook that loses the reservation is throttled and
    neither stamps nor spawns."""
    ns, _first, _second = runtime
    import _cctally_quota
    import _cctally_update

    spawned: list = []
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: spawned.append(command) or True)
    app_dir = ns["APP_DIR"]
    app_dir.mkdir(parents=True, exist_ok=True)
    reservation = app_dir / _cctally_quota.CODEX_QUOTA_VERIFY_RESERVATION_NAME
    marker = app_dir / _cctally_quota.CODEX_QUOTA_VERIFY_MARKER_NAME
    held = os.open(reservation, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert _cctally_quota._defer_codex_quota_verification() == "throttled"
        assert spawned == [] and not marker.exists()
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        os.close(held)
    assert _cctally_quota._defer_codex_quota_verification() == "spawned"
    assert _cctally_quota._defer_codex_quota_verification() == "throttled"
    assert spawned == [_cctally_quota.CODEX_QUOTA_VERIFY_COMMAND]


# ── #1034: the hook's execution core is shared with the drain settlement ────

def _lifecycle_lines(ns):
    path = ns["APP_DIR"] / "logs" / "hook-tick.log"
    if not path.exists():
        return []
    return [line for line in path.read_text().splitlines()
            if "source_root_key=" in line]


@pytest.mark.parametrize("failing", ["success_marker", "pending_alert_line"])
def test_a_failing_acknowledgement_is_an_error_line_not_an_escape(
    runtime, monkeypatch, capsys, failing,
):
    """Detects a hook that escapes or keeps its lifecycle locks when the
    acknowledgement fails (#1034 spec §5.1): a marker write's ``os.open`` or
    a log write can raise after the projection committed, and outside the
    wrapper's exception boundary that exception would reach Codex as a hook
    failure, leave the per-root locks to process exit, and drop the verify
    request a pending activation owes. The line keeps the projection's
    counts, and the error detail carries no filesystem path."""
    ns, first, second = runtime
    import _cctally_quota

    record = sys.modules["_cctally_record"]
    projection = _projection("published", blocks=3, milestones=5)
    if failing == "pending_alert_line":
        projection.alert_work_pending = True
    _stub_hook_legs(ns, monkeypatch, [projection])
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda saved, **kw: 0)
    failure = OSError("x", "y", "/Users/someone/p")
    if failing == "success_marker":
        def fail_marker(locks):
            raise failure
        monkeypatch.setattr(record, "mark_lifecycle_success", fail_marker)
    else:
        real_line = record._hook_tick_log_line
        calls = {"n": 0}

        def fail_first_line(line):
            calls["n"] += 1
            if calls["n"] == 1:
                raise failure
            return real_line(line)
        monkeypatch.setattr(record, "_hook_tick_log_line", fail_first_line)
    requested: list = []
    monkeypatch.setattr(_cctally_quota, "_defer_codex_quota_verification",
                        lambda: requested.append(1) or "spawned")

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    lines = _lifecycle_lines(ns)
    keys = sorted(_root_key(root) for root in (first, second))
    assert sorted(
        line.split("source_root_key=")[1].split()[0] for line in lines) == keys
    assert all("result=error" in line and " blocks=3 " in line
               and " milestones=5 " in line for line in lines), lines
    assert all("/Users" not in line and "someone" not in line
               for line in lines), lines
    roots = codex_hook_roots([first, second])
    again = acquire_due_lifecycle_locks(
        ns["APP_DIR"], roots, now=dt.datetime.now().timestamp(),
        throttle_seconds=0)
    try:
        assert len(again) == 2, "a lifecycle lock outlived the hook"
    finally:
        release_lifecycle_locks(again)
    assert requested == ([1] if failing == "pending_alert_line" else []), (
        requested)


def test_the_verify_request_follows_the_lock_release(runtime, monkeypatch):
    """Detects a verify worker requested while the hook still holds the
    lifecycle locks the worker's activation needs (#1070 Q13, kept by #1034's
    extraction): the worker would lose its throttle window to an
    ``alert_lifecycle_contended`` run."""
    ns, _first, _second = runtime
    import _cctally_quota

    record = sys.modules["_cctally_record"]
    projection = _projection("published", blocks=1)
    projection.alert_work_pending = True
    _stub_hook_legs(ns, monkeypatch, [projection])
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda saved, **kw: 0)
    order: list = []
    real_release = record.release_lifecycle_locks
    monkeypatch.setattr(
        record, "release_lifecycle_locks",
        lambda locks: order.append("release") or real_release(locks))
    monkeypatch.setattr(_cctally_quota, "_defer_codex_quota_verification",
                        lambda: order.append("verify") or "spawned")

    assert ns["cmd_hook_tick"](_hook_args()) == 0
    assert order == ["release", "verify"], order


# ── #1034: the settlement kind of the core (spec §5.1) ──────────────────────

def _run_core(ns, *, kind="settlement"):
    """Run the shared core over every configured root, holding every root's
    lifecycle lock the way the drain settlement does. Detached workers the
    core requests are recorded by the caller's patch, never spawned."""
    record = sys.modules["_cctally_record"]
    roots = record._codex_lifecycle_roots()
    locks = acquire_due_lifecycle_locks(
        ns["APP_DIR"], roots, now=time.time(), throttle_seconds=0)
    assert roots and len(locks) == len(roots), (roots, locks)
    try:
        return record._run_codex_lifecycle_core(
            locks, roots, transcript_path="", kind=kind)
    finally:
        release_lifecycle_locks(locks)


def _no_spawns(monkeypatch):
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)


def _quota_rollout(path, *, session, used, minute):
    """One rollout with spend and one weekly quota observation."""
    records = token_records(2, session_id=session)
    records.append({
        "timestamp": f"2026-07-20T11:{minute:02d}:00.000Z",
        "type": "event_msg", "payload": {"type": "token_count", "info": {
            "rate_limits": {"limit_id": "codex", "limit_name": "codex",
                            "primary": {"used_percent": used,
                                        "window_minutes": 10080,
                                        "resets_at": 1785150000}}}}})
    write_rollout(path, records)


def _sync_all(ns):
    """Ingest without the sync-internal reporting reconcile, which would
    consume the change ledger the case needs the core to own."""
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, quota_reconcile="defer")
    finally:
        conn.close()


def _eligible_reconcile(ns, **kwargs):
    record = sys.modules["_cctally_record"]
    keys = tuple(root.source_root_key
                 for root in record._codex_lifecycle_roots())
    return ns["reconcile_codex_quota_projection"](
        source_root_keys=keys, alert_eligible_root_keys=keys,
        now=dt.datetime.now(dt.timezone.utc), **kwargs)


def test_active_stop_commits_spend_and_delivers_both_crossings_once(
    runtime, monkeypatch,
):
    """A bounded Stop must neither lose an armed crossing nor replay it."""
    import _cctally_core as core
    import _cctally_journal as journal
    import _cctally_record as record

    ns, first, _ = runtime
    _no_spawns(monkeypatch)
    monkeypatch.setenv("CODEX_HOME", str(first))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-20T11:30:00Z")
    now = dt.datetime(2026, 7, 20, 11, 30, tzinfo=dt.timezone.utc)

    # The hook reads its own UTC clock for quota and the command clock for spend.
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    clock = SimpleNamespace(**vars(dt))
    clock.datetime = Clock
    monkeypatch.setattr(record, "dt", clock)
    core.CONFIG_PATH.write_text(json.dumps({
        "display": {"tz": "utc"},
        "alerts": {"enabled": True, "notifier": "none",
                   "quota": {"enabled": True, "actual_thresholds": [50],
                             "projected_thresholds": [], "rules": []}},
        "budget": {"codex": {"amount_usd": 1.0, "period": "calendar-month",
                             "alerts_enabled": True, "alert_thresholds": [90]}},
    }))
    delivered = []
    monkeypatch.setattr(journal, "ALERT_DISPATCHER", delivered.extend)
    path = first / "sessions" / "active.jsonl"
    monkeypatch.setattr(record, "_hook_tick_read_stdin_event", lambda: {
        "event": "Stop", "session_id": "active", "transcript_path": str(path)})
    _quota_rollout(path, session="active", used=10, minute=10)
    _sync_all(ns)
    root = _root_key(first)
    prime = ns["reconcile_codex_quota_projection"](
        source_root_keys=[root], alert_eligible_root_keys=[root],
        now=now - dt.timedelta(minutes=15))
    assert prime.status == "published" and not delivered, prime
    stats = ns["open_db"]()
    try:
        assert stats.execute("SELECT 1 FROM quota_alert_arming "
                             "WHERE source_root_key=?", (root,)).fetchone()
    finally:
        stats.close()

    # Priming can leave the journal's natural-key index unpublished. Bring
    # it current as the off-hook worker would, before appending the new turn.
    assert journal.rebuild_quota_index() in ("published", "already_valid")
    # Append both kinds of evidence to the active transcript, then let the
    # actual hook do all ingestion, accounting and delivery.
    usage = {"input_tokens": 100000, "output_tokens": 100000,
             "cached_input_tokens": 0, "total_tokens": 200000}
    event = {"timestamp": "2026-07-20T11:20:00Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {
                 "last_token_usage": usage,
                 "total_token_usage": {"total_tokens": 200200},
                 "rate_limits": {"limit_id": "codex", "limit_name": "codex",
                                 "primary": {"used_percent": 60,
                                             "window_minutes": 10080,
                                             "resets_at": 1785150000}}}}}
    with path.open("a") as stream:
        stream.write(json.dumps(event) + "\n")
    marker = ns["APP_DIR"] / "codex-hook-tick" / f"{root}.last-success"
    expected_cost = sum(ns["_calculate_codex_entry_cost"](
        "gpt-5", inputs, 0, outputs, 0, speed="standard")
        for inputs, outputs in [(60, 40), (60, 40), (100000, 100000)])
    assert expected_cost > 0.9
    for attempt in range(2):
        if attempt:
            os.utime(marker, (0, 0))
        assert ns["cmd_hook_tick"](_hook_args()) == 0
        line = _lifecycle_lines(ns)[-1]
        assert "event=Stop" in line and "result=success" in line, line
        assert "backlog=0" in line and marker.stat().st_mtime > 0, line
        assert sorted((p["axis"], p["threshold"]) for p in delivered) == [
            ("codex_budget", 90), ("quota", 50)]
        stats = ns["open_db"]()
        try:
            assert [tuple(row) for row in stats.execute(
                "SELECT threshold, disposition FROM quota_threshold_events "
                "WHERE source_root_key=?", (root,))] == [(50, "alerted")]
            [(spent,)] = stats.execute(
                "SELECT spent_usd FROM budget_milestones WHERE vendor='codex' "
                "AND threshold=90 AND alerted_at IS NOT NULL")
            assert spent == pytest.approx(expected_cost, abs=1e-9)
        finally:
            stats.close()


def _scoped_units(scopes):
    """The units a scoped pass loaded; a whole-history pass fails the caller."""
    assert all(scope is not None for _kwargs, scope in scopes), (
        "the pass was whole-history, so it proves nothing about the scope")
    return sum(int(scope["final_unit_count"]) for _kwargs, scope in scopes)


def _next_eligible_scope_units(ns):
    """The units the next eligible scoped reconcile (the hook's arguments)
    loads: zero when the ledger range it owes is empty."""
    import _cctally_quota as quota
    from helpers.quota_projection_dump import scope_recorder
    with scope_recorder(quota) as scopes:
        result = _eligible_reconcile(ns, full_pass="defer")
    assert result.status in ("published", "current"), result
    return _scoped_units(scopes)


def _hold_cache_writer_flocks():
    import _cctally_core as core
    fds = []
    for lock_path in (core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH):
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        fds.append(fd)
    return fds


def _release_fds(fds):
    for fd in reversed(fds):
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@pytest.mark.parametrize("kind", ["settlement", "hook"])
def test_a_settlement_contention_publishes_no_waiting_request(
    runtime, monkeypatch, kind,
):
    """Detects a settlement that feeds the drain admission gate a waiting
    request (#1034 R-b): it runs inside the drain process, so its own request
    would make the drain's continuation wait out the request's 60 s lifetime
    while no hook is waiting. The hook control keeps publishing its own."""
    ns, _first, _second = runtime
    _no_spawns(monkeypatch)
    import _lib_codex_drain_admission as drain_adm
    ns["open_cache_db"]().close()
    fds = _hold_cache_writer_flocks()
    try:
        outcome = _run_core(ns, kind=kind)
    finally:
        _release_fds(fds)
    assert outcome.result == "noop" and outcome.reconciled is False, outcome
    requests = drain_adm.fresh_requests(ns["APP_DIR"])
    if kind == "settlement":
        assert outcome.reason == "sync_contended", outcome
        assert outcome.drain_request == "" and not requests, requests
    else:
        assert outcome.drain_request == "published" and requests, outcome


def test_an_unusable_pin_consumes_no_observation(tmp_path, monkeypatch):
    """Detects a settlement that consumes journal observations on an unproven
    snapshot (#1034 Q1/Q4): the reconcile's journal pipeline runs a pending
    Claude observation's dollar axes, which read Codex spend; with prune debt
    pending the snapshot is not final, so a settlement that entered the
    reconcile would evaluate those axes on a partial total and advance the
    journal past the observation. The hook control consumes it."""
    import _cctally_journal as jr
    import _lib_journal as jl
    from test_968_gate_reader_contracts import BudgetHarness
    h = BudgetHarness(tmp_path, monkeypatch, codex_budget={
        "amount_usd": 1000.0, "period": "calendar-month",
        "alerts_enabled": True, "projected_enabled": True,
        "alert_thresholds": [90]}, claude={
        "weekly_usd": 1000.0, "period": "calendar-month",
        "alerts_enabled": True, "projected_enabled": True,
        "alert_thresholds": [90]})
    h.rollout("seed", 3)
    h.seed_sync()
    conn = h.cache_conn()
    try:
        conn.execute(
            "INSERT INTO codex_prune_debt (source_path, source_root_key, "
            "recorded_at_utc) VALUES (?, ?, '2026-07-20T00:00:00+00:00')",
            (str(h.root / "sessions" / "gone.jsonl"), h.root_key))
        conn.commit()
    finally:
        conn.close()
    record = sys.modules["_cctally_record"]
    reached: list = []
    real_axes = record._run_dollar_axes
    monkeypatch.setattr(record, "_run_dollar_axes",
                        lambda *a, **k: reached.append(1) or real_axes(*a, **k))
    reconciles: list = []
    real_reconcile = h.ns["reconcile_codex_quota_projection"]
    monkeypatch.setitem(
        h.ns, "reconcile_codex_quota_projection",
        lambda **kw: reconciles.append(1) or real_reconcile(**kw))
    jr.append_record(jl.make_obs(
        at="2026-07-25T11:59:00Z", src="record-usage", provider="claude",
        payload={"weekly_percent": 12.0, "source": "statusline",
                 "resets_at": int(dt.datetime(
                     2026, 7, 28, tzinfo=dt.timezone.utc).timestamp())},
        account=None))

    def cursor():
        stats = h.ns["open_db"]()
        try:
            return jr._read_cursor(stats)
        finally:
            stats.close()

    before = cursor()
    outcome = _run_core(h.ns, kind="settlement")
    assert (outcome.result, outcome.reason) == ("noop", "pin_prune_debt"), (
        outcome)
    assert outcome.reconciled is False and outcome.pinned is False
    assert reconciles == [] and reached == [], (reconciles, reached)
    assert cursor() == before, "the settlement consumed the observation"

    control = _run_core(h.ns, kind="hook")
    assert control.reconciled and reconciles == [1], control
    assert cursor() != before, (
        "the hook control did not consume the observation, so the settlement "
        "case proves nothing")


def test_a_budget_failure_after_publication_keeps_the_projection(
    runtime, monkeypatch,
):
    """Detects a settlement whose budget-leg failure hides or undoes its
    committed publication (#1034 §5.5): the outcome must stay ``error`` with
    the reconcile's own ``published`` status and counts, and the publication
    must stand, so the next hook owes none of the ledger the settlement
    consumed."""
    ns, first, _second = runtime
    _no_spawns(monkeypatch)
    import _cctally_quota as quota
    from helpers.quota_projection_dump import scope_recorder
    _quota_rollout(first / "sessions" / "a.jsonl", session="a", used=10,
                   minute=10)
    _sync_all(ns)
    assert _eligible_reconcile(ns).status == "published"
    _quota_rollout(first / "sessions" / "b.jsonl", session="b", used=20,
                   minute=20)
    _sync_all(ns)

    def fail_budget(saved, **kwargs):
        raise RuntimeError("budget boom")

    real_budget = ns["maybe_record_codex_budget_milestone"]
    monkeypatch.setitem(ns, "maybe_record_codex_budget_milestone", fail_budget)
    with scope_recorder(quota) as scopes:
        outcome = _run_core(ns, kind="settlement")
    assert outcome.result == "error" and "budget boom" in outcome.error, outcome
    assert outcome.reconciled is True and outcome.pinned is True, outcome
    assert outcome.projection.status == "published", outcome.projection
    assert outcome.projection.generation, outcome.projection
    assert _scoped_units(scopes) > 0, "the settlement owed no ledger range"
    monkeypatch.setitem(ns, "maybe_record_codex_budget_milestone", real_budget)
    assert _next_eligible_scope_units(ns) == 0


def _budget_deferring(ns, monkeypatch):
    def defer(saved, **kwargs):
        policy = sys.modules["_cctally_cache"]._active_hook_codex_read_policy()
        policy.record_deferral("codex_budget", "ingest_incomplete")
        return 0
    monkeypatch.setitem(ns, "maybe_record_codex_budget_milestone", defer)


def _budget_contended(ns, monkeypatch):
    monkeypatch.setattr(sys.modules["_cctally_journal"], "run_stats_ingest",
                        lambda **kwargs: SimpleNamespace(ran=False))


_POST_RECONCILE_CASES = {
    # case: (projection status, alert work pending, budget patch,
    #        expected budget_completed, expected request_verify)
    "budget_contended": ("published", False, _budget_contended, False, False),
    "budget_deferred": ("published", False, _budget_deferring, False, False),
    "alert_pending": ("published", True, None, True, True),
    "deferred_verify": ("deferred_verify", False, None, True, False),
    "deferred_model": ("deferred_model", False, None, True, False),
    "contended": ("contended", False, None, True, False),
    "unavailable": ("unavailable", False, None, True, False),
}


@pytest.mark.parametrize("case", sorted(_POST_RECONCILE_CASES))
def test_post_reconcile_noops_keep_their_own_token(runtime, monkeypatch, case):
    """Detects a post-reconcile ``noop`` confused with a decline before the
    reconcile (#1034 V1): the hook returns ``noop`` for budget contention, a
    budget deferral, pending alert work and every unapplied status alike, so
    without ``reconciled`` the settlement would report a committed
    publication as ``not_ready`` and lose its status and counts."""
    ns, _first, _second = runtime
    _no_spawns(monkeypatch)
    status, pending, patch, completed, verify = _POST_RECONCILE_CASES[case]
    projection = _projection(status, blocks=2, milestones=1)
    projection.alert_work_pending = pending
    monkeypatch.setitem(ns, "reconcile_codex_quota_projection",
                        lambda **kwargs: projection)
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda saved, **kw: 0)
    if patch is not None:
        patch(ns, monkeypatch)

    outcome = _run_core(ns, kind="settlement")

    assert outcome.result == "noop" and outcome.pinned is True, outcome
    assert outcome.reconciled is True, outcome
    assert outcome.projection is projection
    assert outcome.budget_completed is completed, outcome
    assert outcome.request_verify is verify, outcome


def _pinning_sync(stats):
    """A stubbed budgeted sync that pins the active read policy on ``stats``,
    as the real sync does after its last commit, and returns them."""
    import _cctally_core
    cache_mod = sys.modules["_cctally_cache"]

    def sync(conn, **kwargs):
        policy = cache_mod._active_hook_codex_read_policy()
        policy.pin(db_path=_cctally_core.CACHE_DB_PATH, stats=stats,
                   scope=None)
        return stats
    return sync


@pytest.mark.parametrize("kind", ["settlement", "hook"])
def test_a_settlement_replay_decline_still_requests_the_replay_drain(
    runtime, monkeypatch, kind,
):
    """Detects a byte-zero replay left to nobody (#1034 §5.1: the replay
    declines and the replay-drain request are identical for both kinds): a
    walk that deferred an armed replay before its refill started passes the
    settlement's early probe and fails its pin with ``pin_replay_pending``,
    and on a hook-only install no other caller ever requests the unbudgeted
    drain, so Codex ingest would freeze behind the settlement's decline. The
    hook control requests it after its reconcile."""
    ns, _first, _second = runtime
    cache_mod = sys.modules["_cctally_cache"]
    spawned: list = []
    update = sys.modules["_cctally_update"]
    monkeypatch.setattr(update, "_spawn_detached",
                        lambda command: spawned.append(command) or True)
    monkeypatch.setattr(
        update, "_spawn_detached_with_pid",
        lambda command, env=None: spawned.append(command) or os.getpid())
    ns["open_cache_db"]().close()
    stats = SimpleNamespace(lock_contended=False,
                            deferred_reason="replay_pending",
                            replay_refill=False, backlog_files=0)
    monkeypatch.setitem(ns, "sync_codex_cache", _pinning_sync(stats))
    monkeypatch.setitem(ns, "reconcile_codex_quota_projection",
                        lambda **kwargs: _projection("published"))
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda saved, **kw: 0)

    outcome = _run_core(ns, kind=kind)

    if kind == "settlement":
        assert (outcome.result, outcome.reason) == (
            "noop", "pin_replay_pending"), outcome
        assert outcome.reconciled is False, outcome
    else:
        assert outcome.reconciled is True, outcome
    assert spawned.count(cache_mod.CODEX_REPLAY_DRAIN_COMMAND) == 1, spawned


def test_a_settlement_pin_decline_names_a_policy_never_pinned(
    runtime, monkeypatch,
):
    """Detects a misleading decline reason on the drain line (#1034 F12): a
    sync that returned uncontended without pinning its read policy left the
    policy's ``sync_contended`` default, so the settlement reported a
    contention that never happened. A policy never pinned is ``not_pinned``."""
    ns, _first, _second = runtime
    _no_spawns(monkeypatch)
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, **kwargs: SimpleNamespace(lock_contended=False))
    outcome = _run_core(ns, kind="settlement")
    assert (outcome.result, outcome.reason) == ("noop", "pin_not_pinned"), (
        outcome)
    assert outcome.reconciled is False, outcome


def test_a_raising_epoch_hand_off_is_a_silent_error_line(
    runtime, monkeypatch, capsys,
):
    """Detects a non-silent hook exit that held the lifecycle locks until
    process exit (#1034 F4, an accepted contract change): the epoch-rebuild
    hand-off now runs inside the shared core's exception boundary, so a
    hand-off that raises must become one ``result=error`` lifecycle line per
    root with exit 0 and nothing on stdout or stderr, and the locks must be
    released before the hook returns."""
    ns, first, second = runtime
    record = sys.modules["_cctally_record"]
    monkeypatch.setattr(record, "_stats_epoch_rebuild_pending", lambda: True)

    def fail_hand_off():
        raise OSError(13, "Permission denied", "/Users/someone/p")
    monkeypatch.setattr(record, "_defer_stats_epoch_rebuild", fail_hand_off)

    assert ns["cmd_hook_tick"](_hook_args()) == 0

    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    lines = _lifecycle_lines(ns)
    keys = sorted(_root_key(root) for root in (first, second))
    assert sorted(
        line.split("source_root_key=")[1].split()[0] for line in lines) == keys
    assert all("result=error" in line and "sync=error" in line
               for line in lines), lines
    assert all("/Users" not in line for line in lines), lines
    roots = codex_hook_roots([first, second])
    again = acquire_due_lifecycle_locks(
        ns["APP_DIR"], roots, now=dt.datetime.now().timestamp(),
        throttle_seconds=0)
    try:
        assert len(again) == 2, "a lifecycle lock outlived the hook"
    finally:
        release_lifecycle_locks(again)
