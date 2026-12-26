"""The `data.codex_replay` doctor leg — visibility for a STALLED byte-zero
Codex replay.

`sync_codex_conversations` returns early on any pending cache-side replay
marker, so while that marker stands no Codex transcript is ingested. The
deferral is protective (running ahead of the replayed thread rows stamps a
materialized `"(unassigned)"` project the read path then prefers permanently),
so it stays — but a whole-tree sync that runs and still cannot consume the
marker holds the deferral open indefinitely without itself changing
`cache-sync`'s exit status, the dashboard discards the stats, and nothing else
says a word.

Covers the pure check, the cache-side write that feeds it, and the gather that
carries it across.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import shutil
import sys
import types

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

from conftest import load_script, redirect_paths  # noqa: E402

ROLLOUTS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"


@pytest.fixture(scope="module")
def D():
    load_script()
    import _lib_doctor
    return _lib_doctor


NOW = dt.datetime(2026, 7, 31, 12, 0, tzinfo=dt.timezone.utc)


def _s(pending=None, blocked=None, deferred=None, now=NOW):
    return types.SimpleNamespace(
        codex_replay_pending=pending, codex_replay_blocked=blocked,
        codex_replay_deferred=deferred, now_utc=now)


# ── the pure check ───────────────────────────────────────────────────────────


def test_ok_on_a_store_with_no_replay(D):
    r = D._check_data_codex_replay(_s())
    assert r.severity == "ok"
    assert r.summary == "none pending"


def test_ok_while_the_marker_is_merely_pending(D):
    """The ordinary state between the migration and the next sync. It clears on
    its own, so reporting it would nag every upgrade."""
    r = D._check_data_codex_replay(_s(pending=True))
    assert r.severity == "ok"
    assert "pending" in r.summary


def test_warns_once_a_completed_walk_could_not_consume_the_marker(D):
    r = D._check_data_codex_replay(_s(pending=True, blocked={
        "at": "2026-07-31T00:00:00Z", "files_failed": 0,
        "files_deferred_torn": 4,
    }))
    assert r.severity == "warn"
    assert "2026-07-31T00:00:00Z" in r.summary
    assert "transcript ingest is deferred" in r.summary
    assert r.remediation and "cache-sync --source codex" in r.remediation
    assert r.details["files_deferred_torn"] == 4


_MISSING = object()
_FAILED = ("could not be read or stored", "cache-sync --source codex")
_TORN = ("auth.json", "codex login")
# Text only a counted cause produces; a cause-neutral remedy has neither.
_COUNTED = ("file(s)", "were deferred")


@pytest.mark.parametrize("files_failed, files_deferred_torn, present, absent", [
    # failed only: the user has an unreadable rollout, never a torn auth.json.
    (1, 0, ("1 Codex rollout file(s) could not be read or stored",
            *_FAILED), _TORN),
    # torn only: the auth.json remedy stands.
    (0, 4, _TORN, ("could not be read or stored",)),
    # both causes, both counts.
    (2, 3, ("2 Codex rollout file(s) could not be read or stored",
            "3 were deferred", *_TORN), ()),
    # neither counter positive (an old or damaged record): name both.
    (0, 0, (*_FAILED, *_TORN), _COUNTED),
    (_MISSING, _MISSING, (*_FAILED, *_TORN), _COUNTED),
    (None, None, (*_FAILED, *_TORN), _COUNTED),
    ("1", "1", (*_FAILED, *_TORN), _COUNTED),
    (True, True, (*_FAILED, *_TORN), _COUNTED),
    (-1, -1, (*_FAILED, *_TORN), _COUNTED),
    # one valid positive counter beside an invalid one: use the valid cause.
    (1, "x", ("1 Codex rollout file(s) could not be read or stored",
              *_FAILED), _TORN),
    (None, 2, _TORN, ("could not be read or stored",)),
], ids=["failed-only", "torn-only", "both", "zero-zero", "missing", "none",
        "string", "bool", "negative", "failed-beside-invalid",
        "torn-beside-invalid"])
def test_the_blocked_remediation_follows_the_recorded_cause(
    D, files_failed, files_deferred_torn, present, absent,
):
    """Detects a user whose replay is blocked by a rollout that could not be
    read or stored being sent to `codex login` for a torn auth.json they do
    not have (#1058), and a damaged record's counters being trusted."""
    at = "2026-07-31T00:00:00Z"
    blocked = {"at": at}
    if files_failed is not _MISSING:
        blocked["files_failed"] = files_failed
    if files_deferred_torn is not _MISSING:
        blocked["files_deferred_torn"] = files_deferred_torn
    r = D._check_data_codex_replay(_s(pending=True, blocked=blocked))
    assert r.severity == "warn"
    assert at in r.summary
    assert "transcript ingest is deferred" in r.summary
    for text in present:
        assert text in r.remediation, (text, r.remediation)
    for text in absent:
        assert text not in r.remediation, (text, r.remediation)
    assert r.details == {
        "pending": True,
        "blocked_at": at,
        "files_failed": blocked.get("files_failed"),
        "files_deferred_torn": blocked.get("files_deferred_torn"),
        "deferred_since": None,
        "deferred_at": None,
    }


def test_a_stale_blocked_record_without_the_marker_stays_ok(D):
    """The marker is the gate. If it cleared, the stall is over regardless of a
    leftover record."""
    assert D._check_data_codex_replay(
        _s(blocked={"at": "2026-07-31T00:00:00Z"})).severity == "ok"


def test_a_malformed_blocked_record_degrades_ok(D):
    for bad in ({}, {"at": None}, {"at": ""}, {"at": 7}):
        assert D._check_data_codex_replay(
            _s(pending=True, blocked=bad)).severity == "ok", bad


def test_a_merely_pending_marker_no_longer_promises_the_next_sync_clears_it(D):
    """A budgeted tick — the Codex hook — DECLINES the replay rather than
    running it, so on a hook-only install "the next Codex sync" is precisely
    the caller that does not clear it. Saying otherwise sends the one user who
    is frozen away reassured."""
    summary = D._check_data_codex_replay(_s(pending=True)).summary
    assert "unbudgeted" in summary
    assert summary != "pending (clears on the next Codex sync)"


def test_a_recent_budgeted_deferral_is_reported_but_stays_ok(D):
    """The hook hands the drain to a detached worker on every decline, so a
    fresh deferral is the mechanism self-healing, not a fault."""
    r = D._check_data_codex_replay(_s(pending=True, deferred={
        "since": "2026-07-31T11:45:00Z", "at": "2026-07-31T11:59:00Z",
    }))
    assert r.severity == "ok"
    assert "deferred it at 2026-07-31T11:59:00Z" in r.summary
    assert r.details["deferred_since"] == "2026-07-31T11:45:00Z"


def test_a_deferral_older_than_an_hour_warns(D):
    """The blocker's visible half. Nothing else can report it: the decline
    returns before the walk, so `files_failed` and `files_deferred_torn` are
    both zero, no `blocked` record is ever written, and `codex.ingest_backlog`
    reads a drained store."""
    r = D._check_data_codex_replay(_s(pending=True, deferred={
        "since": "2026-07-31T09:00:00Z", "at": "2026-07-31T11:59:00Z",
    }))
    assert r.severity == "warn"
    assert "2026-07-31T09:00:00Z" in r.summary
    assert "frozen" in r.summary
    assert r.remediation and "cache-sync --source codex" in r.remediation


def test_a_stalled_walk_still_outranks_a_deferral(D):
    """`blocked` names a concrete root cause (a torn auth.json); the deferral
    only says nobody unbudgeted has run yet. Report the actionable one."""
    r = D._check_data_codex_replay(_s(
        pending=True,
        blocked={"at": "2026-07-31T00:00:00Z", "files_deferred_torn": 1},
        deferred={"since": "2026-07-31T09:00:00Z", "at": "2026-07-31T11:00:00Z"},
    ))
    assert r.severity == "warn"
    assert "stalled since 2026-07-31T00:00:00Z" in r.summary


def test_a_deferral_without_the_marker_stays_ok(D):
    """The marker is the gate here too — a leftover record is not a stall."""
    assert D._check_data_codex_replay(_s(deferred={
        "since": "2026-07-01T00:00:00Z", "at": "2026-07-01T00:00:00Z",
    })).severity == "ok"


def test_a_malformed_deferred_record_degrades_ok(D):
    for bad in ({}, {"since": None}, {"since": ""}, {"since": "not-a-time"}):
        assert D._check_data_codex_replay(
            _s(pending=True, deferred=bad)).severity == "ok", bad


def test_the_leg_is_registered(D):
    ids = [cid for _key, _title, checks in D._CATEGORY_DEFINITIONS
           for cid, _fn in checks]
    assert "data.codex_replay" in ids


# ── the write path + the gather ──────────────────────────────────────────────


def _stage(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "provider"
    rollout = (
        provider_root / "sessions" / "2026" / "07" / "16" / "rollout.jsonl")
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(ROLLOUTS / "thread-source-absent-mcp.jsonl", rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    return ns, provider_root, rollout


def _meta(conn, key):
    row = conn.execute(
        "SELECT value FROM cache_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def test_a_torn_auth_json_records_the_stall_and_doctor_reports_it(
    tmp_path, monkeypatch,
):
    """End to end: the deferral holds (unchanged), and it is now VISIBLE."""
    import _cctally_cache
    import _cctally_doctor

    ns, provider_root, _rollout = _stage(tmp_path, monkeypatch)
    blocked_key = _cctally_cache.CODEX_REPLAY_BLOCKED_KEY
    pending_key = _cctally_cache.CODEX_REPLAY_FROM_ZERO_KEY

    # A truncated auth.json: the stable-read protocol defers rather than guessing
    # an account, and the marker therefore cannot be consumed.
    (provider_root / "auth.json").write_text('{"tokens": {"id_toke')

    conn = ns["open_cache_db"]()
    try:
        _cctally_cache._set_cache_meta(conn, pending_key, "1")
        conn.commit()
        stats = ns["sync_codex_cache"](conn)
        assert stats.files_deferred_torn == 1, (
            "precondition: the torn auth.json must defer the rollout")
        assert _meta(conn, pending_key) == "1", (
            "the marker must survive so the repair retries")
        record = json.loads(_meta(conn, blocked_key))
        assert record["files_deferred_torn"] == 1
        assert record["at"].endswith("Z")
    finally:
        conn.close()

    state = _cctally_doctor.doctor_gather_state()
    assert state.codex_replay_pending is True
    assert state.codex_replay_blocked["files_deferred_torn"] == 1

    import _lib_doctor
    result = _lib_doctor._check_data_codex_replay(state)
    assert result.severity == "warn"

    # Fix the root cause: the next clean walk consumes both records.
    (provider_root / "auth.json").unlink()
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        assert _meta(conn, pending_key) is None
        assert _meta(conn, blocked_key) is None
    finally:
        conn.close()

    state = _cctally_doctor.doctor_gather_state()
    assert _lib_doctor._check_data_codex_replay(state).severity == "ok"


def test_an_unreadable_rollout_records_the_stall_and_doctor_names_it(
    tmp_path, monkeypatch,
):
    """Detects the failed-rollout count not reaching Doctor's remediation
    through the real write and gather path, so a user with an unreadable
    rollout is sent to `codex login` (#1058)."""
    import _cctally_cache
    import _cctally_doctor
    import _lib_doctor

    ns, _provider_root, rollout = _stage(tmp_path, monkeypatch)
    blocked_key = _cctally_cache.CODEX_REPLAY_BLOCKED_KEY
    pending_key = _cctally_cache.CODEX_REPLAY_FROM_ZERO_KEY

    rollout.chmod(0)
    try:
        if os.access(rollout, os.R_OK):
            pytest.skip("this OS reads a mode-000 file (root)")
        conn = ns["open_cache_db"]()
        try:
            _cctally_cache._set_cache_meta(conn, pending_key, "1")
            conn.commit()
            stats = ns["sync_codex_cache"](conn)
            assert stats.files_failed == 1, (
                "precondition: the unreadable rollout must fail")
            assert _meta(conn, pending_key) == "1"
            record = json.loads(_meta(conn, blocked_key))
            assert record["files_failed"] == 1
            assert record["files_deferred_torn"] == 0
        finally:
            conn.close()

        state = _cctally_doctor.doctor_gather_state()
        result = _lib_doctor._check_data_codex_replay(state)
        assert result.severity == "warn"
        assert ("1 Codex rollout file(s) could not be read or stored"
                in result.remediation)
        assert "codex login" not in result.remediation
    finally:
        rollout.chmod(0o644)

    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        assert _meta(conn, pending_key) is None
        assert _meta(conn, blocked_key) is None
    finally:
        conn.close()

    state = _cctally_doctor.doctor_gather_state()
    assert _lib_doctor._check_data_codex_replay(state).severity == "ok"


def test_a_clean_walk_with_no_marker_writes_no_stall_record(
    tmp_path, monkeypatch,
):
    import _cctally_cache

    ns, _provider_root, _rollout = _stage(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        assert _meta(conn, _cctally_cache.CODEX_REPLAY_BLOCKED_KEY) is None
    finally:
        conn.close()
