"""S3 CLI routing and nested Codex-budget config contracts.

The compatibility cases intentionally use subprocesses: they keep the four
historical Codex reports at their actual command boundary rather than merely
asserting against an in-process renderer.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

from conftest import load_script, redirect_paths
from _lib_quota import QuotaObservation, QuotaWindowIdentity  # noqa: E402


REPO_ROOT = Path(__file__).resolve().parents[1]
CCTALLY = REPO_ROOT / "bin" / "cctally"
CODEX_CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"


@pytest.fixture(autouse=True)
def _disable_detached_update_check(monkeypatch):
    """Keep this module's command-boundary tests from leaving a detached worker."""
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")


def _parser():
    ns = load_script()
    return ns["build_parser"]()


def _run_cli(tmp_path: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update({
        "CCTALLY_DATA_DIR": str(tmp_path / "data"),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "TZ": "Etc/UTC",
    })
    return subprocess.run(
        [sys.executable, str(CCTALLY), *argv],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


def _seed_real_codex_cli_data(tmp_path: Path, monkeypatch):
    """Build the live S1/S2 cache through its real fused-ingest path."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "provider"
    rollout = provider_root / "sessions" / "2026" / "07" / "15" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    shutil.copyfile(CODEX_CORPUS / "modern-full.jsonl", rollout)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T12:00:00Z")
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    return ns


def _codex_entry_root_keys(ns) -> set[str]:
    conn = ns["open_cache_db"]()
    try:
        return {key for (key,) in conn.execute(
            "SELECT DISTINCT source_root_key FROM codex_session_entries")}
    finally:
        conn.close()


def _relocated_codex_store(tmp_path: Path, monkeypatch, *, as_of: str,
                           corpus: str | None = None):
    """A real Codex home renamed after its ingest, with prune debt pending (#1108).

    The renamed home is re-ingested under its new root key while the old
    root's identities wait in `codex_prune_debt`; the detached drain a
    command's own sync requests is held off by the patched spawn. Returns
    ``(ns, old_key, new_key, drain)``: ``drain()`` runs the real prune drain
    and a projection reconcile, which is the drained oracle. A version before
    #945 left this state; today the moved rollout takes its old rows over.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    update = sys.modules["_cctally_update"]
    monkeypatch.setattr(update, "_spawn_detached", lambda command: True)
    monkeypatch.setattr(update, "_spawn_detached_with_pid",
                        lambda command, **_kw: os.getpid())
    cache = sys.modules["_cctally_cache"]
    monkeypatch.setattr(cache, "match_moved_rollout", lambda *_a, **_kw: None)
    old, new = tmp_path / "provider-old", tmp_path / "provider-new"
    rollout = old / "sessions" / "2026" / "07" / "14" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        corpus if corpus is not None
        else (CODEX_CORPUS / "modern-full.jsonl").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setenv("CCTALLY_AS_OF", as_of)
    now = dt.datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    keys = []
    for home in (old, new):
        if home is new:
            old.rename(new)
        monkeypatch.setenv("CODEX_HOME", str(home))
        (key,) = cache.codex_configured_root_keys()
        keys.append(key)
        conn = ns["open_cache_db"]()
        try:
            ns["sync_codex_cache"](conn, maintenance="caller")
        finally:
            conn.close()
    ns["reconcile_codex_quota_projection"](now=now)
    old_key, new_key = keys
    assert old_key != new_key
    assert _codex_entry_root_keys(ns) == {old_key, new_key}, (
        "non-vacuity: the relocation did not leave both roots' rows")

    def drain() -> None:
        cache.run_codex_prune_drain(wait_for_requests=False)
        assert _codex_entry_root_keys(ns) == {new_key}, (
            "non-vacuity: the drain did not remove the retired root")
        ns["reconcile_codex_quota_projection"](now=now)

    return ns, old_key, new_key, drain


def _seed_real_provider_cli_data(tmp_path: Path, monkeypatch):
    """Seed both providers through their real cache-ingest paths."""
    ns = _seed_real_codex_cli_data(tmp_path, monkeypatch)
    project = tmp_path / "data" / ".claude" / "projects" / "-workspace-demo"
    project.mkdir(parents=True)
    (project / "claude-session.jsonl").write_text(
        json.dumps({
            "type": "assistant",
            "timestamp": "2026-07-14T11:30:00Z",
            "sessionId": "claude-provider-aware-session",
            "cwd": "/workspace/demo",
            "message": {
                "id": "claude-provider-aware-message",
                "model": "claude-opus-4-5-20251101",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 25,
                    "cache_creation_input_tokens": 50,
                    "cache_read_input_tokens": 200,
                },
            },
        }) + "\n",
        encoding="utf-8",
    )
    conn = ns["open_cache_db"]()
    try:
        stats = ns["sync_cache"](conn)
    finally:
        conn.close()
    assert stats.rows_changed == 1
    return ns


def _seed_real_claude_report_data(ns) -> None:
    """Add one real weekly fact so the legacy report handler has a trend row."""
    week_start = dt.datetime(2026, 7, 13, tzinfo=dt.timezone.utc)
    week_end = week_start + dt.timedelta(days=7)
    captured = dt.datetime(2026, 7, 15, 11, tzinfo=dt.timezone.utc)
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO weekly_usage_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, week_start_at, "
            "week_end_at, weekly_percent, page_url, source, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                captured.isoformat().replace("+00:00", "Z"),
                week_start.date().isoformat(), (week_end - dt.timedelta(seconds=1)).date().isoformat(),
                week_start.isoformat().replace("+00:00", "Z"),
                week_end.isoformat().replace("+00:00", "Z"), 37.0,
                None, "fixture", json.dumps({"fixture": True}),
            ),
        )
        conn.execute(
            "INSERT INTO weekly_cost_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, cost_usd) "
            "VALUES (?, ?, ?, ?)",
            (
                captured.isoformat().replace("+00:00", "Z"),
                week_start.date().isoformat(), (week_end - dt.timedelta(seconds=1)).date().isoformat(), 1.25,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _provider_entries(ns):
    """Two project/date/model identities for real parser-to-handler tests."""
    entry = ns["QualifiedCodexEntry"]
    utc = dt.timezone.utc
    return (
        entry(
            timestamp=dt.datetime(2026, 7, 14, 10, tzinfo=utc),
            source_root_key="root-a", conversation_key="conversation-a",
            project_key="project:" + "a" * 24, project_label="alpha",
            model="gpt-5", input_tokens=100, cached_input_tokens=10,
            output_tokens=20, reasoning_output_tokens=0, total_tokens=120,
            cost_usd=1.0,
        ),
        entry(
            timestamp=dt.datetime(2026, 7, 15, 11, tzinfo=utc),
            source_root_key="root-b", conversation_key="conversation-b",
            project_key="project:" + "b" * 24, project_label="beta",
            model="gpt-5.5", input_tokens=100, cached_input_tokens=90,
            output_tokens=20, reasoning_output_tokens=5, total_tokens=125,
            cost_usd=3.0,
        ),
    )


def _diff_control_entries(ns):
    """Multi-row changes that make every source-aware diff control observable."""
    entry = ns["QualifiedCodexEntry"]
    utc = dt.timezone.utc

    def row(day, label, model, cost):
        return entry(
            timestamp=dt.datetime(2026, 7, day, 12, tzinfo=utc),
            source_root_key="root-a", conversation_key=f"conversation-{model}-{day}",
            project_key="project:" + (model.replace("gpt-", "") * 24)[:24],
            project_label=label, model=model, input_tokens=100,
            cached_input_tokens=20, output_tokens=30, reasoning_output_tokens=0,
            total_tokens=130, cost_usd=cost,
        )

    return (
        row(14, "tiny", "gpt-tiny", 100.0),
        row(15, "tiny", "gpt-tiny", 100.01),
        row(14, "small", "gpt-small", 100.0),
        row(15, "small", "gpt-small", 100.5),
        row(14, "alpha", "gpt-alpha", 8.0),
        row(15, "alpha", "gpt-alpha", 9.0),
        row(14, "zeta", "gpt-zeta", 5.0),
        row(15, "zeta", "gpt-zeta", 9.0),
        row(14, "dropped", "gpt-dropped", 3.0),
        row(15, "new", "gpt-new", 2.0),
    )


def _install_provider_entries(ns, monkeypatch, entries):
    """Keep the test at ``main`` while replacing only the cache-read seam."""
    adapter = ns["_cctally_source_analytics"]
    monkeypatch.setattr(
        adapter, "load_qualified_codex_entries",
        lambda *_args, **_kwargs: tuple(entries),
    )
    monkeypatch.setattr(
        adapter, "load_codex_accounting_entries",
        lambda *_args, **_kwargs: tuple(entries),
    )
    return adapter


def _provider_quota_observations(
    root_key: str = "root-a",
) -> tuple[QuotaObservation, ...]:
    """Two native points create detail rows for one selected Codex block."""
    utc = dt.timezone.utc
    identity = QuotaWindowIdentity(
        source="codex", source_root_key=root_key, logical_limit_key="primary",
        observed_slot="primary", window_minutes=7 * 24 * 60,
    )
    reset_at = dt.datetime(2026, 7, 21, tzinfo=utc)
    return (
        QuotaObservation(
            identity=identity, captured_at=dt.datetime(2026, 7, 14, 9, tzinfo=utc),
            used_percent=10.0, resets_at=reset_at,
            source_path="/synthetic/quota-a.jsonl", line_offset=1,
        ),
        QuotaObservation(
            identity=identity, captured_at=dt.datetime(2026, 7, 15, 12, tzinfo=utc),
            used_percent=20.0, resets_at=reset_at,
            source_path="/synthetic/quota-a.jsonl", line_offset=2,
        ),
    )


def test_no_parser_binds_a_share_destination_without_format():
    """No runnable command binds a share destination without ``--format``.

    ``main`` runs ``_share_validate_args`` for every subcommand, and it refuses
    a truthy ``output``/``copy``/``open_after_write`` whenever ``format`` is
    unset. Detects (#1178): a command whose own destination flag lands on one
    of those namespace attributes and is refused by the share validator before
    the command runs (as ``transcript export -o`` was). Destinations decide,
    not option strings, so ``db backup --output`` (``backup_output``) is fine;
    flags declared on an ancestor parser count for its runnable leaves.
    """
    share_dests = {"output", "copy", "open_after_write"}
    visited = []
    offenders = []
    share_leaves = []

    def walk(parser, path, dests, has_format):
        dests = dests | {a.dest for a in parser._actions}
        has_format = has_format or any(
            "--format" in a.option_strings and a.dest == "format"
            for a in parser._actions
        )
        subactions = [
            a for a in parser._actions
            if isinstance(a, argparse._SubParsersAction)
        ]
        if not subactions:
            visited.append(path)
            if has_format:
                share_leaves.append(path)
            offending = dests & share_dests
            if offending and not has_format:
                offenders.append((" ".join(path), sorted(offending)))
            return
        for sub in subactions:
            for name, child in sub.choices.items():
                walk(child, path + (name,), dests, has_format)

    walk(_parser(), (), set(), False)

    assert offenders == [], (
        f"commands bind a share destination without --format: {offenders}"
    )
    assert ("transcript", "export") in visited
    assert share_leaves, "the walk found no share-capable leaf"


@pytest.mark.parametrize(
    "argv",
    [
        ["diff", "--a", "last-7d", "--b", "prev-7d"],
        ["range-cost", "--start", "2026-07-14T00:00:00Z"],
        ["cache-report"],
    ],
)
def test_reveal_projects_invalid_share_combination_fails_before_io(monkeypatch, capsys, argv):
    """The newly exposed privacy flag reaches the shared pre-I/O validator."""
    ns = load_script()
    touched = []

    def forbidden(*_args, **_kwargs):
        touched.append("io")
        pytest.fail("share validation performed I/O")

    for name in (
        "load_config", "_load_claude_config_for_args", "get_entries",
        "get_codex_entries", "sync_cache", "sync_codex_cache",
        "_share_render_and_emit", "_resolve_destination", "_emit",
    ):
        monkeypatch.setitem(ns, name, forbidden)

    with pytest.raises(SystemExit) as raised:
        ns["main"]([*argv, "--reveal-projects", "--copy"])

    assert raised.value.code == 2
    assert "--copy requires --format" in capsys.readouterr().err
    assert touched == []


@pytest.mark.parametrize(
    "argv",
    [
        ["codex", "project", "--since", "2026-07-14", "--until", "2026-07-14", "--json"],
        ["codex", "cache-report", "--since", "2026-07-14", "--until", "2026-07-15", "--json"],
    ],
)
def test_raw_codex_provider_commands_execute_against_real_fused_cache(
    tmp_path, monkeypatch, capsys, argv,
):
    ns = _seed_real_codex_cli_data(tmp_path, monkeypatch)

    assert ns["main"](argv) == 0
    wire = json.loads(capsys.readouterr().out)

    assert wire["source"] == "codex"
    assert wire["status"] in {"ok", "empty", "partial"}
    assert "/synthetic/root-a" not in repr(wire)


@pytest.mark.parametrize(("skipped", "section"), [
    (True, "projects"),
])
def test_cache_only_diff_refuses_uncertified_codex_history(
    tmp_path, monkeypatch, capsys, skipped, section,
):
    """A skipped 060 or the gap before enrichment must never report Standard."""
    ns = _seed_real_codex_cli_data(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM schema_migrations WHERE name='060_codex_service_tier'")
        conn.execute("PRAGMA user_version=59")
        if skipped:
            conn.execute("INSERT INTO schema_migrations_skipped(name, skipped_at_utc) "
                         "VALUES ('060_codex_service_tier','2026-07-15T00:00:00Z')")
        conn.commit()
    finally:
        conn.close()
    args = ["codex", "diff", "--a", "last-7d", "--b", "prev-7d",
            "--only", section, "--all", "--json"]
    capsys.readouterr()
    assert ns["main"](args) == 3
    output = capsys.readouterr()
    assert not output.out
    assert ("060_codex_service_tier" if skipped else "cache-sync") in output.err
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 60
        if skipped:
            assert conn.execute("SELECT 1 FROM schema_migrations_skipped "
                                "WHERE name='060_codex_service_tier'").fetchone()
            return
        assert ns["sync_codex_cache"](conn).full_walk_complete
    finally:
        conn.close()
    assert ns["main"](args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["data"]["sections"][0]["data"]["rows"]


_RELOCATED_ANALYTICS_ARGV = [
    ["codex", "project", "--since", "2026-07-14", "--until", "2026-07-15", "--json"],
    ["codex", "cache-report", "--since", "2026-07-14", "--until", "2026-07-15", "--json"],
    ["codex", "diff", "--a", "2026-07-13..2026-07-13", "--b", "2026-07-14..2026-07-14", "--json"],
    ["codex", "report", "--weeks", "1", "--json"],
]


@pytest.mark.parametrize("argv", _RELOCATED_ANALYTICS_ARGV[:1])
def test_relocated_codex_root_counts_once_in_cli_analytics_while_debt_is_pending(
    tmp_path, monkeypatch, capsys, argv,
):
    """#1108 T7 (D3): the qualified analytics twin withholds retired roots.

    Failure it detects: after a Codex home's canonical path changes, its
    rollouts are re-ingested under the new root key while the old rows wait
    for the prune drain. `get_codex_entries` already withholds them, but the
    qualified reader behind `project`, `cache-report` and `diff`, and the
    quota observations behind `project` and `report`, read every retained
    root, so each figure counted twice until the drain ran.
    """
    ns, _old_key, _new_key, drain = _relocated_codex_store(
        tmp_path, monkeypatch, as_of="2026-07-15T12:00:00Z")

    assert ns["main"](argv) == 0
    pending = capsys.readouterr().out
    drain()
    assert ns["main"](argv) == 0
    drained = capsys.readouterr().out

    assert json.loads(drained)["status"] != "empty", (
        f"non-vacuity: the drained oracle carries no Codex data: {drained!r}")
    assert pending == drained


def test_real_codex_project_allocates_one_s2_logical_block_by_root_cost(
    tmp_path, monkeypatch, capsys,
):
    """The real project command reads S2 blocks rather than inventing a quota.

    Two separately qualified S1 conversations carry equal accounting cost inside
    the same native primary window.  The stale secondary window deliberately
    excludes both entries, so the provider result must preserve one unblended
    logical attribution and split its observed percent by cost.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "provider"
    first = provider_root / "sessions" / "2026" / "07" / "15" / "red.jsonl"
    second = provider_root / "sessions" / "2026" / "07" / "15" / "blue.jsonl"
    first.parent.mkdir(parents=True)
    corpus = (CODEX_CORPUS / "modern-full.jsonl").read_text(encoding="utf-8")
    first.write_text(corpus, encoding="utf-8")
    second.write_text(
        corpus.replace("root-thread-a", "root-thread-blue")
        .replace("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222")
        .replace("project-red", "project-blue"),
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T12:00:00Z")

    assert ns["main"]([
        "codex", "project", "--since", "2026-07-14", "--until", "2026-07-14", "--json",
    ]) == 0
    wire = json.loads(capsys.readouterr().out)
    rows = {row["displayLabel"]: row for row in wire["data"]["projects"]}

    assert set(rows) == {"project-red", "project-blue"}
    attributions = [rows[label]["quotaAttributions"] for label in sorted(rows)]
    assert all(len(value) == 1 for value in attributions)
    assert {value[0]["quotaKey"] for value in attributions}.__len__() == 1
    assert {value[0]["slot"] for value in attributions} == {"primary"}
    assert {value[0]["windowMinutes"] for value in attributions} == {330}
    assert {value[0]["usedPercent"] for value in attributions} == {12.5}
    assert [value[0]["attributedUsedPercent"] for value in attributions] == pytest.approx([6.25, 6.25])
    assert [value[0]["costPerPercent"] for value in attributions] == pytest.approx(
        [wire["data"]["totals"]["costUsd"] / 12.5] * 2,
    )

    adapter = ns["_cctally_source_analytics"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: ns["SourceResult"](
            "claude", "empty", {"projects": []},
        ),
    )
    assert ns["main"]([
        "project", "--source", "all", "--since", "2026-07-14",
        "--until", "2026-07-14", "--json",
    ]) == 0
    all_wire = json.loads(capsys.readouterr().out)
    all_rows = {row["displayLabel"]: row for row in all_wire["sources"][1]["data"]["projects"]}
    assert set(all_rows) == {"project-red", "project-blue"}
    all_attributions = [all_rows[label]["quotaAttributions"] for label in sorted(all_rows)]
    assert all(len(value) == 1 for value in all_attributions)
    assert {value[0]["quotaKey"] for value in all_attributions}.__len__() == 1
    assert [value[0]["attributedUsedPercent"] for value in all_attributions] == pytest.approx([6.25, 6.25])


def test_codex_project_keeps_accounting_when_s2_quota_state_is_unavailable(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _install_provider_entries(ns, monkeypatch, _provider_entries(ns))
    adapter = ns["_cctally_source_analytics"]
    monkeypatch.setattr(
        adapter, "load_codex_quota_observations",
        lambda **_bounds: (_ for _ in ()).throw(sqlite3.OperationalError("quota unavailable")),
    )

    assert ns["main"]([
        "project", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-16", "--json",
    ]) == 0
    wire = json.loads(capsys.readouterr().out)
    assert wire["status"] == "partial"
    assert wire["warnings"] == [{
        "code": "quota_state_unavailable",
        "message": "Codex quota state is unavailable.",
    }]
    assert wire["data"]["totals"]["costUsd"] == 4.0
    assert all(row["quotaAttributions"] == [{
        "quotaKey": None,
        "slot": None,
        "windowMinutes": None,
        "resetAt": None,
        "usedPercent": None,
        "attributedUsedPercent": None,
        "costPerPercent": None,
        "status": "unavailable",
    }] for row in wire["data"]["projects"])

    assert ns["main"]([
        "project", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-16",
    ]) == 0
    assert "Partial: Codex quota state is unavailable." in capsys.readouterr().out

    assert ns["main"]([
        "project", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-16", "--format", "md", "--output", "-",
    ]) == 0
    assert "Codex quota state is unavailable." in capsys.readouterr().out

    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: source_result("claude", "empty", {"projects": []}),
    )
    assert ns["main"]([
        "project", "--source", "all", "--since", "2026-07-14",
        "--until", "2026-07-16", "--json",
    ]) == 0
    all_wire = json.loads(capsys.readouterr().out)
    assert all_wire["sources"][1]["status"] == "partial"
    assert all_wire["sources"][1]["warnings"] == wire["warnings"]


def test_codex_report_quota_failure_keeps_the_as_of_envelope_and_source_block(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = _install_provider_entries(ns, monkeypatch, _provider_entries(ns))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-16T00:00:00Z")
    monkeypatch.setattr(
        adapter, "load_codex_quota_observations",
        lambda **_bounds: (_ for _ in ()).throw(sqlite3.OperationalError("quota unavailable")),
    )

    assert ns["main"](["report", "--source", "codex", "--json"]) == 0
    direct = json.loads(capsys.readouterr().out)
    assert direct["status"] == "partial"
    assert direct["data"]["asOf"] == "2026-07-16T00:00:00Z"
    assert direct["data"]["sections"] == [{
        "key": "quota-series",
        "status": "unavailable",
        "data": None,
        "warnings": [{
            "code": "quota_state_unavailable",
            "message": "Codex quota state is unavailable.",
        }],
    }]
    assert direct["warnings"] == direct["data"]["sections"][0]["warnings"]

    assert ns["main"](["report", "--source", "codex"]) == 0
    assert "Partial: Codex quota state is unavailable." in capsys.readouterr().out

    assert ns["main"]([
        "report", "--source", "codex", "--format", "md", "--output", "-",
    ]) == 0
    assert "Codex quota state is unavailable." in capsys.readouterr().out

    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: source_result("claude", "empty", {"current": None, "trend": []}),
    )
    assert ns["main"](["report", "--source", "all", "--json"]) == 0
    all_wire = json.loads(capsys.readouterr().out)
    assert all_wire["sources"][1]["status"] == "partial"
    assert all_wire["sources"][1]["data"] == direct["data"]

    assert ns["main"]([
        "report", "--source", "all", "--format", "md", "--output", "-",
    ]) == 0
    all_share = capsys.readouterr().out
    # D6 heading qualifier, not the retired per-section provider line.
    assert " — Claude\n" in all_share and " — Codex\n" in all_share
    assert "Codex quota state is unavailable." in all_share


def test_main_project_filters_keep_native_quota_denominator_for_project_model_and_all(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    entries = tuple(
        entry.__class__(**{
            **entry.__dict__,
            "cost_usd": 1.0,
            "source_root_key": "root-a",
        })
        for entry in _provider_entries(ns)
    )
    adapter = _install_provider_entries(ns, monkeypatch, entries)
    utc = dt.timezone.utc
    identity = QuotaWindowIdentity(
        source="codex", source_root_key="root-a", logical_limit_key="primary",
        observed_slot="primary", window_minutes=7 * 24 * 60,
    )
    observations = (
        QuotaObservation(
            identity=identity, captured_at=dt.datetime(2026, 7, 14, 9, tzinfo=utc),
            used_percent=5.0, resets_at=dt.datetime(2026, 7, 21, tzinfo=utc),
            source_path="/synthetic/quota.jsonl", line_offset=1,
        ),
        QuotaObservation(
            identity=identity, captured_at=dt.datetime(2026, 7, 15, 12, tzinfo=utc),
            used_percent=10.0, resets_at=dt.datetime(2026, 7, 21, tzinfo=utc),
            source_path="/synthetic/quota.jsonl", line_offset=2,
        ),
    )
    monkeypatch.setattr(adapter, "load_codex_quota_observations", lambda **_: observations)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T12:00:00Z")
    argv = ["project", "--source", "codex", "--since", "2026-07-14", "--until", "2026-07-15", "--json"]

    assert ns["main"](argv) == 0
    unfiltered = json.loads(capsys.readouterr().out)
    assert [row["quotaAttributions"][0]["attributedUsedPercent"] for row in unfiltered["data"]["projects"]] == pytest.approx([5.0, 5.0])

    assert ns["main"]([*argv, "--project", entries[0].project_key]) == 0
    selected = json.loads(capsys.readouterr().out)
    assert selected["data"]["projects"][0]["quotaAttributions"][0]["attributedUsedPercent"] == pytest.approx(5.0)

    assert ns["main"]([*argv, "--model", "gpt-5"]) == 0
    modeled = json.loads(capsys.readouterr().out)
    assert modeled["data"]["projects"][0]["quotaAttributions"][0]["attributedUsedPercent"] == pytest.approx(5.0)

    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: source_result("claude", "empty", {"projects": []}),
    )
    all_argv = [
        "project", "--source", "all", "--since", "2026-07-14", "--until", "2026-07-15",
        "--project", entries[0].project_key, "--json",
    ]
    assert ns["main"](all_argv) == 0
    all_wire = json.loads(capsys.readouterr().out)
    assert all_wire["sources"][1]["data"]["projects"][0]["quotaAttributions"][0]["attributedUsedPercent"] == pytest.approx(5.0)


@pytest.mark.parametrize(
    "argv",
    [
        ["project", "--source", "all", "--since", "2026-07-14", "--until", "2026-07-14", "--json"],
        ["cache-report", "--source", "all", "--since", "2026-07-14", "--until", "2026-07-15", "--json"],
    ],
)
def test_all_source_commands_compose_real_provider_blocks(
    tmp_path, monkeypatch, capsys, argv,
):
    ns = _seed_real_codex_cli_data(tmp_path, monkeypatch)

    assert ns["main"](argv) == 0
    wire = json.loads(capsys.readouterr().out)

    assert wire["source"] == "all"
    if argv[0] == "report":
        # `report --source all` stays two-legged (#1144 S1 §6.11.1).
        assert [block["source"] for block in wire["sources"]] == ["claude", "codex"]
        assert "combined" not in wire
    else:
        # #1144 S1 §6.11.1: an absent Antigravity leg is a third tagged
        # element and leaves the combined keys exactly as they were.
        assert [block["source"] for block in wire["sources"]] == [
            "claude", "codex", "antigravity"]
        absent = wire["sources"][2]
        assert absent["status"] == "empty"
        assert [w["code"] for w in absent["warnings"]] == ["antigravity_store_absent"]
        assert set(wire["combined"]) == {"costUsd", "totalTokens"} or set(wire["combined"]) == {"cost_usd", "total_tokens"}
    assert "/synthetic/root-a" not in repr(wire)


@pytest.mark.parametrize(
    ("argv", "claude_marker", "codex_marker"),
    [
        (
            # #503 S1 F4: a composed document now uses ONE alias namespace
            # across all its sections, so an alias is no longer numbered from
            # 1 inside each section. The Claude row is `project-2` and the
            # Codex row is `project-1` under the global cost ranking; the
            # markers still prove each provider's own row stays in its own
            # section, which is what this test is for.
            ["project", "--source", "all", "--since", "2026-07-14", "--until", "2026-07-15"],
            "project-2", "project-1",
        ),
    ],
)
def test_real_all_source_populated_share_keeps_provider_rows_separate_and_ordered(
    tmp_path, monkeypatch, capsys, argv, claude_marker, codex_marker,
):
    """Exercise the parser, real dual cache facts, and Claude-then-Codex composer."""
    ns = _seed_real_provider_cli_data(tmp_path, monkeypatch)
    _seed_real_claude_report_data(ns)
    adapter = ns["_cctally_source_analytics"]
    # The injected quota belongs to the configured provider root: an
    # unconfigured root beside a recognized one is a retired root, whose
    # observations a presentation read withholds (#1108).
    (provider_key,) = sys.modules["_cctally_cache"].codex_configured_root_keys()
    monkeypatch.setattr(
        adapter, "load_codex_quota_observations",
        lambda *_args, **_kwargs: _provider_quota_observations(provider_key))

    assert ns["main"]([*argv, "--format", "md", "--output", "-"]) == 0
    rendered = capsys.readouterr().out

    # #503 S2 D6: an all-source composition qualifies each section heading
    # by provider and drops the separate `**Claude**` / `**Codex**` line,
    # because both sections otherwise carry the SAME title and only that
    # small line distinguished them. The heading is now the marker.
    claude_at = rendered.index(" — Claude\n")
    codex_at = rendered.index(" — Codex\n")
    assert claude_at < codex_at
    assert claude_marker in rendered[claude_at:codex_at]
    assert codex_marker in rendered[codex_at:]


def test_main_codex_project_applies_exact_project_model_sort_and_breakdown(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _install_provider_entries(ns, monkeypatch, _provider_entries(ns))

    assert ns["main"]([
        "project", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-15", "--model", "gpt", "--sort", "cost",
        "--order", "asc", "--breakdown", "--json",
    ]) == 0
    wire = json.loads(capsys.readouterr().out)

    assert [row["displayLabel"] for row in wire["data"]["projects"]] == ["alpha", "beta"]
    assert wire["data"]["projects"][1]["models"][0]["model"] == "gpt-5.5"

    assert ns["main"]([
        "project", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-15", "--model", "gpt", "--sort", "cost",
        "--order", "desc", "--json",
    ]) == 0
    descending = json.loads(capsys.readouterr().out)
    assert [row["displayLabel"] for row in descending["data"]["projects"]] == ["beta", "alpha"]

    assert ns["main"]([
        "project", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-15", "--project", "beta", "--breakdown",
    ]) == 0
    assert "  - gpt-5.5:" in capsys.readouterr().out


def test_main_codex_rejects_malformed_opaque_project_before_cache_read(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = ns["_cctally_source_analytics"]
    monkeypatch.setattr(
        adapter, "load_qualified_codex_entries",
        lambda *_args, **_kwargs: pytest.fail("project syntax must fail before I/O"),
    )

    assert ns["main"]([
        "project", "--source", "codex", "--project", "project:not-opaque",
    ]) == 2
    captured = capsys.readouterr()
    assert "invalid opaque project key" in captured.err
    assert captured.out == ""


def test_main_codex_range_and_cache_project_filters_require_qualified_metadata(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = ns["_cctally_source_analytics"]

    def unavailable(*_args, **_kwargs):
        raise adapter.QualifiedMetadataUnavailable("unavailable")

    monkeypatch.setattr(adapter, "load_qualified_codex_entries", unavailable)
    monkeypatch.setattr(
        adapter, "load_codex_accounting_entries",
        lambda *_args, **_kwargs: pytest.fail("requested project must not fall back"),
    )

    bounds = ["--start", "2026-07-14T00:00:00Z", "--end", "2026-07-15T00:00:00Z"]
    assert ns["main"]([
        "range-cost", "--source", "codex", *bounds, "--project", "alpha", "--json",
    ]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"

    assert ns["main"]([
        "cache-report", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-15", "--project", "alpha", "--json",
    ]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"


def test_main_codex_cache_reuse_sort_and_diff_only_apply_to_real_result(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _install_provider_entries(ns, monkeypatch, _provider_entries(ns))

    assert ns["main"]([
        "cache-report", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-16", "--sort", "reuse", "--json",
    ]) == 0
    reuse_wire = json.loads(capsys.readouterr().out)
    rows = reuse_wire["data"]["sections"][0]["data"]["rows"]
    assert rows[0]["label"] == "2026-07-15"

    assert ns["main"]([
        "diff", "--source", "codex", "--a", "2026-07-14..2026-07-14",
        "--b", "2026-07-15..2026-07-15", "--only", "token-reuse", "--json",
    ]) == 0
    diff_wire = json.loads(capsys.readouterr().out)
    assert [section["key"] for section in diff_wire["data"]["sections"]] == ["token-reuse"]


def test_main_codex_cache_report_keeps_requested_bounds_with_sparse_and_empty_results(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _install_provider_entries(ns, monkeypatch, _provider_entries(ns))
    argv = [
        "cache-report", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-16", "--json",
    ]
    assert ns["main"](argv) == 0
    sparse = json.loads(capsys.readouterr().out)
    assert sparse["data"]["start"] == "2026-07-14T00:00:00Z"
    assert sparse["data"]["end"] == "2026-07-17T00:00:00Z"

    assert ns["main"]([
        "cache-report", "--source", "codex", "--since", "2026-07-18",
        "--until", "2026-07-19", "--json",
    ]) == 0
    empty = json.loads(capsys.readouterr().out)
    assert empty["status"] == "empty"
    assert empty["data"]["start"] == "2026-07-18T00:00:00Z"
    assert empty["data"]["end"] == "2026-07-20T00:00:00Z"


def test_main_codex_diff_allow_mismatch_normalizes_window_accounting(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    _install_provider_entries(ns, monkeypatch, _diff_control_entries(ns))

    assert ns["main"]([
        "diff", "--source", "codex", "--a", "2026-07-14..2026-07-14",
        "--b", "2026-07-15..2026-07-16", "--allow-mismatch", "--only", "overall", "--json",
    ]) == 0
    wire = json.loads(capsys.readouterr().out)
    assert wire["data"]["options"]["normalization"] == "per-day"
    assert wire["data"]["combined"]["cost_usd"]["b"] == pytest.approx(110.255)


def test_codex_leaf_reconcile_receives_full_budget_outside_config_lock(
    tmp_path, monkeypatch,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    config_module = ns["_cctally_config"]
    state = {"inside": False}
    calls: list[tuple[bool, dict]] = []

    @contextmanager
    def tracking_lock():
        state["inside"] = True
        try:
            yield
        finally:
            state["inside"] = False

    monkeypatch.setattr(config_module, "config_writer_lock", tracking_lock)
    # 6f writer reroute: the codex leaf reconcile now runs THROUGH the ingest
    # cycle, which passes `conn=ctx.conn`. Accept the kwarg; the assertion (it
    # runs OUTSIDE the config lock, receiving the full `{"codex": ...}` budget)
    # is unchanged — `reconcile_budget_config` is called after the `with
    # config_writer_lock()` block exits.
    monkeypatch.setitem(
        ns, "_reconcile_codex_budget_on_config_write",
        lambda budget, **_k: calls.append((state["inside"], budget)),
    )

    assert ns["cmd_config"](argparse.Namespace(
        action="set", key="budget.codex.amount_usd", value="200", emit_json=False,
    )) == 0
    assert calls == [(False, {
        "codex": {
            "amount_usd": 200.0,
            "period": "calendar-month",
            "alerts_enabled": False,
            "alert_thresholds": [90, 100],
            "projected_enabled": False,
        },
    })]


def test_main_codex_range_and_cache_apply_qualified_project_filter(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    entries = _provider_entries(ns)
    _install_provider_entries(ns, monkeypatch, entries)
    project_key = entries[1].project_key

    assert ns["main"]([
        "range-cost", "--source", "codex", "--start", "2026-07-14T00:00:00Z",
        "--end", "2026-07-16T00:00:00Z", "--project", project_key, "--breakdown", "--json",
    ]) == 0
    range_wire = json.loads(capsys.readouterr().out)
    assert range_wire["data"]["totals"]["costUsd"] == 3.0
    assert [row["model"] for row in range_wire["data"]["models"]] == ["gpt-5.5"]

    assert ns["main"]([
        "cache-report", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-16", "--project", project_key, "--json",
    ]) == 0
    cache_wire = json.loads(capsys.readouterr().out)
    rows = cache_wire["data"]["sections"][0]["data"]["rows"]
    assert [row["label"] for row in rows] == ["2026-07-15"]


def test_main_codex_project_rejects_ambiguous_display_label(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    entries = list(_provider_entries(ns))
    entries[1] = entries[1].__class__(
        **{**entries[1].__dict__, "project_label": "alpha"},
    )
    _install_provider_entries(ns, monkeypatch, entries)

    assert ns["main"]([
        "project", "--source", "codex", "--project", "alpha",
    ]) == 2
    captured = capsys.readouterr()
    assert "display label 'alpha' is ambiguous" in captured.err
    assert captured.out == ""


def test_main_codex_project_collision_labels_stay_distinct_in_terminal_and_share(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    entries = list(_provider_entries(ns))
    entries[1] = entries[1].__class__(
        **{**entries[1].__dict__, "project_label": "alpha"},
    )
    _install_provider_entries(ns, monkeypatch, entries)
    argv = [
        "project", "--source", "codex", "--since", "2026-07-14",
        "--until", "2026-07-16",
    ]
    assert ns["main"](argv) == 0
    terminal = capsys.readouterr().out
    assert "- alpha (1):" in terminal
    assert "- alpha (2):" in terminal

    assert ns["main"]([
        *argv, "--format", "md", "--output", "-", "--reveal-projects",
    ]) == 0
    share = capsys.readouterr().out
    assert "alpha (1)" in share
    assert "alpha (2)" in share
    assert "root-a" not in share and "root-b" not in share


def test_emitted_collision_label_round_trips_through_project_json_terminal_and_share(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    entries = list(_provider_entries(ns))
    entries[1] = entries[1].__class__(
        **{**entries[1].__dict__, "project_label": "alpha"},
    )
    _install_provider_entries(ns, monkeypatch, entries)
    base = ["project", "--source", "codex", "--since", "2026-07-14", "--until", "2026-07-16"]

    assert ns["main"]([*base, "--json"]) == 0
    initial = json.loads(capsys.readouterr().out)
    labels = [row["displayLabel"] for row in initial["data"]["projects"]]
    assert set(labels) == {"alpha (1)", "alpha (2)"}

    for label in labels:
        assert ns["main"]([*base, "--project", label, "--json"]) == 0
        selected = json.loads(capsys.readouterr().out)
        assert [row["displayLabel"] for row in selected["data"]["projects"]] == [label]

    assert ns["main"]([*base, "--project", labels[0]]) == 0
    terminal = capsys.readouterr().out
    assert f"- {labels[0]}:" in terminal
    assert f"- {labels[1]}:" not in terminal

    assert ns["main"]([
        *base, "--project", labels[1], "--format", "md", "--output", "-", "--reveal-projects",
    ]) == 0
    share = capsys.readouterr().out
    assert labels[1] in share
    assert labels[0] not in share


def test_codex_diff_collision_labels_round_trip_to_json_terminal_and_share(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    entries = list(_provider_entries(ns))
    entries[1] = entries[1].__class__(
        **{**entries[1].__dict__, "project_label": "alpha"},
    )
    _install_provider_entries(ns, monkeypatch, entries)
    base = [
        "diff", "--source", "codex", "--a", "2026-07-14..2026-07-14",
        "--b", "2026-07-15..2026-07-15", "--only", "projects", "--all",
    ]

    assert ns["main"]([*base, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    rows = payload["data"]["sections"][0]["data"]["rows"]
    assert {row["label"] for row in rows} == {"alpha (1)", "alpha (2)"}
    assert len({row["key"] for row in rows}) == 2
    assert {row["status"] for row in rows} == {"dropped", "new"}
    assert "root-a" not in repr(payload) and "root-b" not in repr(payload)

    assert ns["main"](base) == 0
    terminal = capsys.readouterr().out
    assert "alpha (1)" in terminal and "alpha (2)" in terminal
    assert "dropped" in terminal and "new" in terminal

    assert ns["main"]([*base, "--format", "md", "--output", "-"]) == 0
    scrubbed = capsys.readouterr().out
    assert "project-1" in scrubbed and "project-2" in scrubbed
    assert "alpha (1)" not in scrubbed and "alpha (2)" not in scrubbed
    assert "root-a" not in scrubbed and "root-b" not in scrubbed

    assert ns["main"]([*base, "--format", "md", "--output", "-", "--reveal-projects"]) == 0
    revealed = capsys.readouterr().out
    assert "alpha (1)" in revealed and "alpha (2)" in revealed
    assert "root-a" not in revealed and "root-b" not in revealed


def test_all_requested_project_preserves_claude_and_returns_three_when_codex_unavailable(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = ns["_cctally_source_analytics"]
    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: source_result(
            "claude", "empty", {"totalCostUSD": 0.0, "modelBreakdowns": []},
        ),
    )
    monkeypatch.setattr(
        adapter, "load_qualified_codex_entries",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            adapter.QualifiedMetadataUnavailable("unavailable"),
        ),
    )

    assert ns["main"]([
        "range-cost", "--source", "all", "--start", "2026-07-14T00:00:00Z",
        "--end", "2026-07-15T00:00:00Z", "--project", "alpha", "--json",
    ]) == 3
    wire = json.loads(capsys.readouterr().out)
    assert [(source["source"], source["status"]) for source in wire["sources"]] == [
        ("claude", "empty"), ("codex", "unavailable"), ("antigravity", "empty"),
    ]


def test_main_codex_report_sync_current_syncs_once_then_reconciles(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = ns["_cctally_source_analytics"]
    calls: list[str] = []

    class _Cache:
        def close(self):
            calls.append("close")

    monkeypatch.setitem(ns, "open_cache_db", lambda: _Cache())
    monkeypatch.setitem(ns, "sync_codex_cache", lambda cache: calls.append("sync"))
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **_kwargs: calls.append("reconcile"),
    )
    monkeypatch.setattr(adapter, "load_codex_quota_observations", lambda **_: ())

    assert ns["main"](["report", "--source", "codex", "--sync-current", "--json"]) == 0
    wire = json.loads(capsys.readouterr().out)
    assert wire["status"] == "empty"
    assert calls == ["sync", "close", "reconcile"]


def test_report_sync_current_contention_keeps_direct_jsonl_accounting_and_one_reconciliation(
    tmp_path, monkeypatch, capsys,
):
    """A contended cache may be partial, so report uses the canonical reader's direct leg."""
    ns = _seed_real_codex_cli_data(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        root_key = conn.execute(
            "SELECT source_root_key FROM codex_source_roots ORDER BY source_root_key LIMIT 1"
        ).fetchone()[0]
        conn.execute("DELETE FROM codex_session_entries")
        conn.commit()
    finally:
        conn.close()
    utc = dt.timezone.utc
    identity = QuotaWindowIdentity(
        source="codex", source_root_key=root_key, logical_limit_key="primary",
        observed_slot="primary", window_minutes=7 * 24 * 60,
    )
    observation = QuotaObservation(
        identity=identity, captured_at=dt.datetime(2026, 7, 15, 11, tzinfo=utc),
        used_percent=10.0, resets_at=dt.datetime(2026, 7, 21, tzinfo=utc),
        source_path="/synthetic/quota.jsonl", line_offset=1,
    )
    adapter = ns["_cctally_source_analytics"]
    monkeypatch.setattr(adapter, "load_codex_quota_observations", lambda **_: (observation,))
    calls: list[str] = []
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda _cache: calls.append("sync") or ns["CodexIngestStats"](lock_contended=True),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **_kwargs: calls.append("reconcile"),
    )
    direct = ns["_collect_codex_entries_direct"]
    monkeypatch.setitem(
        ns, "_collect_codex_entries_direct",
        lambda start, end: calls.append("direct") or direct(start, end),
    )

    assert ns["main"](["report", "--source", "codex", "--sync-current", "--json"]) == 0
    wire = json.loads(capsys.readouterr().out)
    row = wire["data"]["sections"][0]["data"]["series"][0]["rows"][0]
    assert row["costUsd"] > 0
    assert calls.count("sync") == 1
    assert calls.count("reconcile") == 1
    assert calls.count("direct") == 1


def test_main_all_diff_syncs_each_provider_once_at_the_command_boundary(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = ns["_cctally_source_analytics"]
    calls: list[tuple[str, bool]] = []
    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "load_qualified_codex_entries",
        lambda *_args, sync, **_kwargs: calls.append(("codex", sync)) or _provider_entries(ns),
    )
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda args, _command: (
            calls.append(("claude", args.sync))
            or source_result("claude", "empty", {"sections": []})
        ),
    )

    assert ns["main"]([
        "diff", "--source", "all", "--a", "2026-07-14..2026-07-14",
        "--b", "2026-07-15..2026-07-15", "--sync", "--json",
    ]) == 0
    capsys.readouterr()
    assert calls == [("claude", True), ("codex", True)]


def test_main_all_range_total_only_sums_each_physical_provider_once(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = _install_provider_entries(ns, monkeypatch, _provider_entries(ns))
    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: source_result(
            "claude", "ok", {"totalCostUSD": 2.5, "modelBreakdowns": []},
        ),
    )

    assert ns["main"]([
        "range-cost", "--source", "all", "--start", "2026-07-14T00:00:00Z",
        "--end", "2026-07-16T00:00:00Z", "--breakdown", "--total-only", "--json",
    ]) == 0
    assert capsys.readouterr().out == "6.500000000\n"


def test_main_codex_and_all_report_detail_stays_with_each_logical_limit_block(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-16T00:00:00Z")
    adapter = _install_provider_entries(ns, monkeypatch, _provider_entries(ns))
    monkeypatch.setattr(
        adapter, "load_codex_quota_observations",
        lambda **_: _provider_quota_observations())
    monkeypatch.setattr(
        adapter, "load_complete_codex_quota_blocks",
        lambda choose, *, at: choose(_provider_quota_observations()))

    assert ns["main"](["report", "--source", "codex", "--weeks", "1", "--detail", "--json"]) == 0
    codex = json.loads(capsys.readouterr().out)
    detail = codex["data"]["sections"][0]["data"]["series"][0]["rows"][0]["detail"]
    assert detail and detail[0]["percentThreshold"] == 11
    assert "combined" not in codex

    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: source_result("claude", "empty", {"current": None, "trend": []}),
    )
    assert ns["main"](["report", "--source", "all", "--weeks", "1", "--detail", "--json"]) == 0
    combined = json.loads(capsys.readouterr().out)
    assert "combined" not in combined
    assert combined["sources"][1]["data"]["sections"][0]["data"]["series"][0]["rows"][0]["detail"]


def test_main_all_report_offline_does_not_disable_the_codex_accounting_sync(
    tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-16T00:00:00Z")
    adapter = ns["_cctally_source_analytics"]
    reads: list[bool] = []
    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "load_codex_quota_observations",
        lambda **_: _provider_quota_observations())
    monkeypatch.setattr(
        adapter, "load_codex_accounting_entries",
        lambda *_args, sync, **_kwargs: reads.append(sync) or _provider_entries(ns),
    )
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda args, _command: (
            (args.offline is True)
            and source_result("claude", "empty", {"current": None, "trend": []})
        ),
    )

    assert ns["main"](["report", "--source", "all", "--offline", "--json"]) == 0
    capsys.readouterr()
    assert reads == [True]


@pytest.mark.parametrize("command", ["range-cost", "cache-report"])
def test_all_requested_project_degradation_keeps_sections_on_stdout_and_reason_on_stderr(
    command, tmp_path, monkeypatch, capsys,
):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    adapter = ns["_cctally_source_analytics"]
    source_result = ns["SourceResult"]
    monkeypatch.setattr(
        adapter, "_run_claude_json_adapter",
        lambda *_args, **_kwargs: source_result(
            "claude", "empty", {"totalCostUSD": 0.0, "modelBreakdowns": []},
        ),
    )
    monkeypatch.setattr(
        adapter, "load_qualified_codex_entries",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            adapter.QualifiedMetadataUnavailable("unavailable"),
        ),
    )
    argv = (
        ["range-cost", "--source", "all", "--start", "2026-07-14T00:00:00Z", "--end", "2026-07-15T00:00:00Z"]
        if command == "range-cost" else
        ["cache-report", "--source", "all", "--since", "2026-07-14", "--until", "2026-07-15"]
    )

    # The Claude leg is stubbed, so open the cache once first, as that leg
    # does in production; the Antigravity leg then opens an existing store.
    ns["open_cache_db"]().close()
    capsys.readouterr()
    assert ns["main"]([*argv, "--project", "alpha"]) == 3
    captured = capsys.readouterr()
    assert f"Claude {'Range Cost' if command == 'range-cost' else 'Token Reuse'} Report" in captured.out
    assert f"Codex {'Range Cost' if command == 'range-cost' else 'Token Reuse'} Report\nUnavailable." in captured.out
    assert captured.err == "cctally: Codex qualified project metadata is unavailable.\n"


def test_parser_flat_defaults_and_provider_subgroups_are_fixed_aliases():
    parser = _parser()

    flat = parser.parse_args(["project"])
    explicit = parser.parse_args(["project", "--source", "claude"])
    codex = parser.parse_args(["codex", "project"])
    claude = parser.parse_args(["claude", "project"])

    assert flat.source == explicit.source == claude.source == "claude"
    assert codex.source == "codex"
    assert flat.speed == "auto"
    with pytest.raises(SystemExit):
        parser.parse_args(["codex", "project", "--source", "claude"])


def test_parser_source_flag_matrix_preserves_existing_options_and_adds_reuse():
    parser = _parser()

    assert parser.parse_args([
        "cache-report", "--source", "codex", "--sort", "reuse", "--speed", "fast",
    ]).sort == "reuse"
    assert parser.parse_args([
        "report", "--source", "all", "--speed", "standard", "--detail",
    ]).source == "all"
    assert parser.parse_args([
        "range-cost", "--start", "2099-01-01T00:00:00Z",
        "--source", "claude", "--mode", "auto",
    ]).source == "claude"


def test_source_validation_rejects_claude_only_non_default_options_before_io():
    ns = load_script()
    parser = ns["build_parser"]()

    with pytest.raises(ValueError, match="--speed"):
        ns["_validate_source_args"](
            parser.parse_args(["project", "--source", "claude", "--speed", "fast"])
        )
    with pytest.raises(ValueError, match="--mode"):
        ns["_validate_source_args"](
            parser.parse_args([
                "range-cost", "--start", "2099-01-01T00:00:00Z",
                "--source", "codex", "--mode", "calculate",
            ])
        )


def test_source_report_nonpositive_weeks_keeps_claude_legacy_validation():
    ns = load_script()
    args = ns["build_parser"]().parse_args([
        "report", "--source", "claude", "--weeks", "0",
    ])

    ns["_validate_source_args"](args)


def test_source_validation_does_not_apply_to_legacy_codex_report_speed():
    ns = load_script()
    args = ns["build_parser"]().parse_args(["codex-daily", "--speed", "fast"])

    ns["_validate_source_args"](args)


def test_codex_leaf_refuses_corrupt_existing_block_without_mutation(tmp_path):
    config_path = tmp_path / "data" / "config.json"
    config_path.parent.mkdir(parents=True)
    original = '{"budget":{"codex":{"amount_usd":"bad"}}}\n'
    config_path.write_text(original, encoding="utf-8")

    result = _run_cli(tmp_path, "config", "set", "budget.codex.period", "calendar-week")

    assert result.returncode == 2
    assert config_path.read_text(encoding="utf-8") == original


# ── #1144 S1 F3: provider gating ────────────────────────────────────────────

#: Every provider value each source-aware command admits, and the bin/cctally
#: global that serves it. A later session adds `antigravity` to a command's row
#: in the same change that lands that command's Antigravity handler, so a value
#: admitted without a handler (or a handler without its value) fails here.
_PROVIDER_ROUTES = {
    ("project",): ("ANALYTICS_SOURCES", {
        "claude": "_cmd_project_claude", "codex": "cmd_source_project",
        "antigravity": "cmd_source_project", "all": "cmd_source_project"}),
    ("diff",): ("ANALYTICS_SOURCES", {
        "claude": "_cmd_diff_claude", "codex": "cmd_source_diff",
        "antigravity": "cmd_source_diff", "all": "cmd_source_diff"}),
    ("range-cost",): ("ANALYTICS_SOURCES", {
        "claude": "_cmd_range_cost_claude", "codex": "cmd_source_range_cost",
        "antigravity": "cmd_source_range_cost", "all": "cmd_source_range_cost"}),
    ("cache-report",): ("ANALYTICS_SOURCES", {
        "claude": "_cmd_cache_report_claude",
        "codex": "cmd_source_cache_report",
        "antigravity": "cmd_source_cache_report", "all": "cmd_source_cache_report"}),
    ("report",): ("REPORT_SOURCES", {
        "claude": "_cmd_report_claude", "codex": "cmd_source_report",
        "antigravity": "cmd_source_report", "all": "cmd_source_report"}),
    ("explain",): ("ANALYTICS_SOURCES", {
        "claude": "cmd_explain", "codex": "cmd_explain",
        "antigravity": "cmd_explain", "all": "cmd_explain"}),
    ("cache-sync",): ("CACHE_SYNC_SOURCES", {
        "claude": "cmd_cache_sync", "codex": "cmd_cache_sync",
        "antigravity": "cmd_cache_sync", "all": "cmd_cache_sync"}),
    ("transcript", "search"): ("TRANSCRIPT_SOURCES", {
        "claude": "cmd_transcript", "codex": "cmd_transcript"}),
    ("hook-tick",): ("HOOK_SOURCES", {
        "claude": "cmd_hook_tick", "codex": "cmd_hook_tick"}),
}

#: The analytics wrappers that route on `--source` through
#: `_dispatch_source_aware`.
_SOURCE_AWARE_WRAPPERS = {
    "project": "cmd_project", "diff": "cmd_diff", "range-cost": "cmd_range_cost",
    "cache-report": "cmd_cache_report", "report": "cmd_report",
}


def _source_choices(parser, argv) -> tuple:
    sub = parser
    for token in argv:
        action = next(a for a in sub._actions
                      if isinstance(a, argparse._SubParsersAction))
        sub = action.choices[token]
    action = next(a for a in sub._actions if "--source" in a.option_strings)
    return tuple(action.choices)


def test_antigravity_admitted_only_where_handled(monkeypatch):
    """F3: a provider value admitted by a command's parser without a handler
    falls through to another provider's accounting (Antigravity rows read as
    Codex or Claude). Each command's choices must be exactly its named source
    set, every admitted value must name a handler, and the real dispatch must
    send each provider to its own handler with its own value."""
    ns = load_script()
    parser_mod = sys.modules["_cctally_parser"]
    parser = ns["build_parser"]()
    for argv, (set_name, routes) in _PROVIDER_ROUTES.items():
        choices = _source_choices(parser, argv)
        assert choices == getattr(parser_mod, set_name), argv
        assert set(choices) == set(routes), argv
        for handler in routes.values():
            assert callable(ns[handler]), (argv, handler)
    for command, wrapper in _SOURCE_AWARE_WRAPPERS.items():
        _set_name, routes = _PROVIDER_ROUTES[(command,)]
        seen: list[tuple[str, str]] = []
        for handler in set(routes.values()):
            monkeypatch.setitem(
                ns, handler,
                lambda args, _h=handler: seen.append((_h, args.source)) or 0)
        for value in routes:
            assert ns[wrapper](argparse.Namespace(
                command=command, source=value)) == 0
        assert seen == [(routes[value], value) for value in routes], command


def _admit_antigravity(monkeypatch) -> None:
    """Reach the typed refusals before the session that admits each value:
    the refusal must precede every store open whether or not the parser has
    admitted Antigravity yet."""
    parser_mod = sys.modules["_cctally_parser"]
    for set_name in ("ANALYTICS_SOURCES", "CACHE_SYNC_SOURCES"):
        current = getattr(parser_mod, set_name)
        if "antigravity" not in current:
            physical = tuple(s for s in current if s != "all")
            monkeypatch.setattr(
                parser_mod, set_name, (*physical, "antigravity", "all"))


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["report", "--source", "antigravity", "--detail"],
         "report: --detail and --sync-current do not apply to --source antigravity."),
        (["cache-sync", "--source", "antigravity", "--prune-orphans"],
         "cache-sync: --prune-orphans does not apply to Antigravity; "
         "Antigravity history is never pruned."),
    ],
)
def test_unsupported_sources_refuse_typed_before_store_open(
    argv, message, tmp_path, monkeypatch, capsys,
):
    """F3: an unsupported Antigravity request that opens a store first creates
    and migrates a cache.db the user never asked for, and an untyped refusal
    escapes as exit 1 or a Codex-worded error. Every refusal must exit 2 with
    its Appendix C message (or argparse's own refusal, for a command whose set
    never admits Antigravity in S1) before any cache or conversations file
    exists in a fresh data directory."""
    ns = load_script()
    data = tmp_path / "data"
    redirect_paths(ns, monkeypatch, data)
    _admit_antigravity(monkeypatch)
    if message is None:
        with pytest.raises(SystemExit) as raised:
            ns["main"](argv)
        assert raised.value.code == 2
        assert "invalid choice: 'antigravity'" in capsys.readouterr().err
    else:
        assert ns["main"](argv) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == message + "\n"
    assert not (data / "cache.db").exists()
    assert not (data / "conversations.db").exists()
    # The account refusal is for real account refs only: `unattributed` is
    # Antigravity's one account and resolves without a registry lookup.
    ns["_validate_source_args"](ns["build_parser"]().parse_args(
        ["project", "--source", "antigravity", "--account", "unattributed"]))


def test_resolver_and_transcript_dispatch_refuse_antigravity(
    tmp_path, monkeypatch, capsys,
):
    """F3: S1 can mint Antigravity conversation keys, but no transcript
    surface reads them until S4. A key that resolves, routes to Claude or
    Codex, or opens a store would leak another provider's transcript or
    create one. The resolver, transcript export and search and the dashboard
    retry kernel must all refuse it, before any store is opened."""
    ns = load_script()
    data = tmp_path / "data"
    redirect_paths(ns, monkeypatch, data)
    identity = ns["_load_sibling"]("_lib_source_identity")
    dispatch = ns["_load_sibling"]("_lib_conversation_dispatch")
    retry = ns["_load_sibling"]("_lib_source_retry")
    key = identity.canonical_identity_from_root_key(
        "antigravity", "conversation", "a" * 32, "conv-1", None)

    assert dispatch.resolve_conversation_ref(key) is None
    assert ns["main"](["transcript", "export", key]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"transcript: no conversation found for key {key!r}\n"
    with pytest.raises(SystemExit) as raised:
        ns["main"](["transcript", "search", "q", "--source", "antigravity"])
    assert raised.value.code == 2
    capsys.readouterr()
    with pytest.raises(ValueError, match="provider must be one of"):
        retry.clear_partial_retry(None, provider="antigravity")
    assert not (data / "cache.db").exists()
    assert not (data / "conversations.db").exists()


# ── #1144 S1 I5: the `cctally antigravity` report leaves ──────────────────
#
# The world (redirected namespace, ``-P`` child argv) and the corpus oracle
# come from test_antigravity_accounting.py, so these nodes read the same
# synthetic stores the ledger nodes do. Expected totals are computed here
# from expected-population.json and literal §6.9.2 rates, never through the
# report kernel or the price table.

_AG_LEAVES = ("daily", "weekly", "monthly", "session")
#: The analytics leaves of every provider group, with their required options.
_ANALYTICS_LEAVES = {
    "project": [], "diff": ["--a", "last-week", "--b", "this-week"],
    "range-cost": ["--start", "2026-11-01T00:00:00Z"], "cache-report": [],
    "report": [], "explain": []}
#: gemini-3.6-flash on 2026-11-28 (§6.9.2 card [08-13T18:11:24Z, 12-31T10:00Z)),
#: in nano-USD per token: rate per 1M × 1000.
_AG_FLASH36_NANO = {"input_tokens": 750, "output_tokens": 3750, "cache_read_tokens": 75}
_AG_VERIFIED = {"gemini-3.6-flash"}


def _ag_world(tmp_path, monkeypatch, scenarios):
    import test_antigravity_accounting as acc
    world = acc.make_world(tmp_path / "world", monkeypatch)
    roots = []
    for scenario in scenarios:
        roots.extend(acc.roots_of(acc.stage(tmp_path, scenario)))
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", ",".join(map(str, roots)))
    return world, acc


def _ag_oracle(acc, scenarios):
    """Independent totals over the corpus attempts of ``scenarios``."""
    lanes = ("input_tokens", "output_tokens", "cache_creation_tokens",
             "cache_read_tokens")
    out = {"calls": 0, "total": 0, "nano": 0, "priced": 0, "unpriced": 0,
           "lanes": {lane: None for lane in lanes}}
    for scenario in scenarios:
        for attempt in acc.oracle_attempts(scenario):
            tokens = attempt["tokens"]
            out["calls"] += 1
            for lane in lanes:
                if tokens[lane] is not None:
                    out["lanes"][lane] = (out["lanes"][lane] or 0) + tokens[lane]
            verified = attempt["model"] in _AG_VERIFIED
            if verified:
                out["total"] += sum(tokens[lane] or 0 for lane in lanes)
            if verified and not tokens["cache_creation_tokens"]:
                out["priced"] += 1
                out["nano"] += sum(tokens[lane] * rate
                                   for lane, rate in _AG_FLASH36_NANO.items())
            else:
                out["unpriced"] += 1
    return out


def _ag_json(ns, capsys, *argv):
    assert ns["main"](["antigravity", *argv, "--json", "--tz", "utc"]) == 0
    captured = capsys.readouterr()
    return json.loads(captured.out)


def test_antigravity_refused_typed_when_059_unadmitted(tmp_path, monkeypatch, capsys):
    """F3: a leaf reading Antigravity while migration 059 is not admitted (a
    skipped or interrupted 059) would read a two-provider store as empty or
    crash; it must print the §3 Q5 line and exit 3, before any sync writes."""
    world, _acc = _ag_world(tmp_path, monkeypatch, ["app"])
    import _cctally_db
    world.rows("SELECT 1")  # the first open's migration notices
    capsys.readouterr()
    monkeypatch.setattr(_cctally_db, "accounting_admits_antigravity", lambda conn: False)
    for leaf, extra in (("daily", []), ("session", ["--json"])):
        assert world.ns["main"](["antigravity", leaf, *extra]) == 3
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == (
            f"antigravity {leaf}: Antigravity accounting is unavailable until migration"
            " 059_antigravity_accounting is applied (see `cctally db status`).\n")
    assert world.rows("SELECT COUNT(*) FROM antigravity_walks") == [(0,)]


def test_antigravity_report_leaves_match_independent_totals(tmp_path, monkeypatch, capsys):
    """F9: Antigravity leaf totals that drift from the retained calls (a lane
    summed twice, thinking added, an unpriced call costed, a third-party call
    in Total Tokens, a week cut at a subscription boundary) misreport usage;
    every leaf must agree with an independent oracle and with each other."""
    scenarios = ["app", "cli", "ide", "third-party"]
    world, acc = _ag_world(tmp_path, monkeypatch, scenarios)
    oracle = _ag_oracle(acc, scenarios)
    keys = {"daily": "daily", "weekly": "weekly", "monthly": "monthly",
            "session": "sessions"}
    seen = {}
    for leaf in _AG_LEAVES:
        calendar = ("--calendar-weeks",) if leaf == "weekly" else ()
        payload = _ag_json(world.ns, capsys, leaf, *calendar)
        assert payload["schemaVersion"] == 1
        totals = payload["totals"]
        assert totals["calls"] == oracle["calls"], leaf
        assert totals["totalTokens"] == oracle["total"], leaf
        assert totals["pricedCalls"] == oracle["priced"], leaf
        assert totals["unpricedCalls"] == oracle["unpriced"], leaf
        assert round(totals["costUSD"] * 1e9) == oracle["nano"], leaf
        assert totals["inputTokens"] == oracle["lanes"]["input_tokens"]
        assert totals["cacheCreationTokens"] == oracle["lanes"]["cache_creation_tokens"]
        assert totals["costComplete"] is False and totals["totalTokensComplete"] is False
        assert payload["coverage"]["priceBasis"] == "api-equivalent-list-price"
        rows = payload[keys[leaf]]
        assert sum(r["calls"] for r in rows) == oracle["calls"]
        assert sum(r["totalTokens"] or 0 for r in rows) == oracle["total"]
        seen[leaf] = rows
    # Every corpus call is at 2026-11-28 (a Saturday): one day, one month and
    # the calendar week starting Monday 2026-11-23 (collector.week_start).
    assert [r["date"] for r in seen["daily"]] == ["2026-11-28"]
    assert [r["week"] for r in seen["weekly"]] == ["2026-11-23"]
    assert [r["month"] for r in seen["monthly"]] == ["2026-11"]
    assert len(seen["session"]) == 5  # one row per conversation
    assert all(r["conversationKey"] for r in seen["session"])

    # Week and month straddles: Sun 23:30Z / Mon 00:30Z splits the week, and
    # Mon 30 Nov 23:30Z / Tue 1 Dec 00:30Z splits the month but not the week.
    root = tmp_path / "straddle" / ".gemini" / "antigravity"
    for idx, stamp in enumerate(("2026-11-29T23:30:00", "2026-11-30T00:30:00",
                                 "2026-11-30T23:30:00", "2026-12-01T00:30:00")):
        seconds = int(dt.datetime.fromisoformat(stamp + "+00:00").timestamp())
        acc.make_store(root / "conversations" / f"{acc.B.native_id(200 + idx)}.db",
                       [(10, acc.gen_blob(primary=acc.B.usage(f"straddle-{idx}",
                                                              tokens=(100, 20, 0, 10, 5, 15)),
                                          stamp=acc.ts(seconds)))])
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", str(root))
    weekly = _ag_json(world.ns, capsys, "weekly", "--calendar-weeks",
                      "--since", "20261129")
    assert [(r["week"], r["calls"]) for r in weekly["weekly"]] == [
        ("2026-11-23", 1), ("2026-11-30", 3)]
    monthly = _ag_json(world.ns, capsys, "monthly", "--since", "20261129")
    assert [(r["month"], r["calls"]) for r in monthly["monthly"]] == [
        ("2026-11", 3), ("2026-12", 1)]


def test_antigravity_subgroup_leaves_equal_flat_source(monkeypatch):
    """F9: an Antigravity leaf that drifts from its Codex counterpart's flags
    breaks drop-in scripts, and one routed to another engine reports another
    provider; each leaf mirrors the Codex leaf's flags (no --speed or Codex
    debug report) and dispatches to its own Antigravity command."""
    ns = load_script()
    parser = ns["build_parser"]()

    def leaf(group, name):
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        node = sub.choices[group]
        sub = next(a for a in node._actions if isinstance(a, argparse._SubParsersAction))
        return sub.choices[name]

    codex_only = {"--speed", "-d", "--debug", "--debug-samples", "--current-window",
                  "--account", "--limit-key", "--root-key"}
    # Both take `--account` on `weekly`; the limits have their own selectors.
    own = {"weekly": {"--account", "--bucket", "--profile"}}
    for name in _AG_LEAVES:
        mine = {o for a in leaf("antigravity", name)._actions for o in a.option_strings}
        theirs = {o for a in leaf("codex", name)._actions for o in a.option_strings}
        # #1278: `--no-sync` names what `--offline` does on these leaves only.
        expected = (theirs - codex_only) | own.get(name, set()) | {"--no-sync"}
        assert mine == expected, (name, mine ^ expected)
        assert "--speed" not in mine
        args = parser.parse_args(["antigravity", name])
        assert args.func is ns[f"cmd_antigravity_{name}"]
        assert args.antigravity_leaf is True
    # I6, #1278: the analytics leaves are the flat command pinned to
    # `--source antigravity`, without the options that Antigravity refuses or
    # ignores. An option left out keeps the value it has when it is not given.
    mode, anomaly = {"-m", "--mode"}, {
        "--anomaly-threshold-pp", "--anomaly-window-days", "--no-anomaly"}
    unusable = {
        "project": {"--account"}, "diff": {"--account"},
        "range-cost": {"--account", "--total-only", *mode},
        "cache-report": {"--account", *anomaly},
        "report": {"--detail", "--sync-current", "--mode", "--offline",
                   "--project", "--week-start-name"},
        "explain": {"--account"}}
    for name, wrapper in (("project", "cmd_project"), ("diff", "cmd_diff"),
                          ("range-cost", "cmd_range_cost"),
                          ("cache-report", "cmd_cache_report"),
                          ("report", "cmd_report"),
                          ("explain", "cmd_explain")):
        flat = next(a for a in parser._actions
                    if isinstance(a, argparse._SubParsersAction)).choices[name]
        mine = {o for a in leaf("antigravity", name)._actions for o in a.option_strings}
        theirs = {o for a in flat._actions for o in a.option_strings}
        assert mine == theirs - {"--source", "--speed"} - unusable[name], (
            name, mine ^ theirs)
        extra = _ANALYTICS_LEAVES[name]
        pinned = vars(parser.parse_args(["antigravity", name, *extra]))
        direct = vars(parser.parse_args([name, "--source", "antigravity", *extra]))
        assert pinned.pop("func") is direct.pop("func") is ns[wrapper]
        assert pinned.pop("antigravity_leaf") is True
        assert pinned.pop("antigravity_command") == f"antigravity {name}"
        assert pinned == direct, name
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    assert not [c for c in sub.choices if c.startswith("antigravity-")]


#: #1278: each option a fixed provider cannot use, per leaf.
_UNUSABLE_OPTIONS = [
    *(("claude", leaf, ["--speed", "auto"]) for leaf in _ANALYTICS_LEAVES),
    *(("antigravity", leaf, ["--speed", "auto"]) for leaf in _ANALYTICS_LEAVES),
    *(("codex", leaf, ["--account", "unattributed"])
      for leaf in _ANALYTICS_LEAVES if leaf != "explain"),
    *(("antigravity", leaf, ["--account", "unattributed"])
      for leaf in _ANALYTICS_LEAVES if leaf != "report"),
    ("codex", "range-cost", ["--mode", "auto"]),
    ("antigravity", "range-cost", ["--mode", "auto"]),
    ("antigravity", "range-cost", ["--total-only"]),
    *((provider, "cache-report", option) for provider in ("codex", "antigravity")
      for option in (["--anomaly-threshold-pp", "15"],
                     ["--anomaly-window-days", "14"], ["--no-anomaly"])),
]


@pytest.mark.parametrize("provider,leaf,option", _UNUSABLE_OPTIONS)
def test_fixed_provider_leaves_refuse_options_they_cannot_use(
        provider, leaf, option, capsys):
    """#1278: an option that is offered under a provider and then ignored lets
    a user believe that it took effect, for example `--no-anomaly` under
    `antigravity cache-report`. The flat command still takes each of them."""
    parser = _parser()
    window = _ANALYTICS_LEAVES[leaf]
    with pytest.raises(SystemExit) as raised:
        parser.parse_args([provider, leaf, *window, *option])
    assert raised.value.code == 2
    assert f"unrecognized arguments: {' '.join(option)}" in capsys.readouterr().err
    parser.parse_args([leaf, "--source", provider, *window, *option])


def test_antigravity_percent_breakdown_rejects_an_unknown_zone(capsys):
    """#1278: a mistyped zone must be named before the command reads quota.
    Without the check, a machine without quota history answers with "no
    history", and the user corrects the wrong thing."""
    with pytest.raises(SystemExit) as raised:
        _parser().parse_args(
            ["antigravity", "percent-breakdown", "--tz", "Invalid/Zone"])
    assert raised.value.code == 2
    assert ("argument --tz: invalid timezone 'Invalid/Zone'"
            in capsys.readouterr().err)


@pytest.mark.parametrize("provider,sort", [
    ("claude", "reuse"), ("codex", "anomaly"), ("antigravity", "cache")])
def test_fixed_provider_cache_report_offers_only_its_own_sorts(
        provider, sort, capsys):
    """#1278: `cache-report --help` of one provider must not list a sort that
    the same command then refuses."""
    with pytest.raises(SystemExit) as raised:
        _parser().parse_args([provider, "cache-report", "--sort", sort])
    assert raised.value.code == 2
    assert f"invalid choice: '{sort}'" in capsys.readouterr().err


def test_root_help_changes_only_data_flow_and_subgroup(monkeypatch):
    """F3 (U8(f)): admitting Antigravity into the analytics and (#1145 S2
    §9) report source sets must change the root help only in its data-flow
    sentence and the `antigravity` subgroup line; `report --help` gains
    exactly the `antigravity` choice."""
    ns = load_script()
    parser_mod = sys.modules["_cctally_parser"]
    current = ns["build_parser"]().format_help()
    assert ("Provider-aware project, diff, range-cost, and cache-report commands\n"
            "     accept --source {claude,codex,antigravity,all}; report accepts\n"
            "     --source {claude,codex,antigravity,all}.") in current
    assert re.search(r"^    antigravity +Antigravity-source reports", current, re.M)
    monkeypatch.setattr(parser_mod, "ANALYTICS_SOURCES", ("claude", "codex", "all"))
    monkeypatch.setattr(parser_mod, "REPORT_SOURCES", ("claude", "codex", "all"))
    monkeypatch.setattr(parser_mod, "_REGISTRATION", tuple(
        r for r in parser_mod._REGISTRATION if r.name != "antigravity"))
    legacy = ns["build_parser"]().format_help()
    delta = list(difflib.ndiff(legacy.splitlines(), current.splitlines()))
    added = [line[2:] for line in delta if line.startswith("+ ")]
    removed = [line[2:] for line in delta if line.startswith("- ")]
    assert removed == ["     accept --source {claude,codex,all}; report accepts",
                       "     --source {claude,codex,all}."], delta
    assert added[:2] == ["     accept --source {claude,codex,antigravity,all}; report accepts",
                         "     --source {claude,codex,antigravity,all}."], added
    assert added[2].lstrip().startswith("antigravity "), added
    assert len(added) in (3, 4), added  # the subgroup line may wrap once
    monkeypatch.undo()
    report = next(a for a in ns["build_parser"]()._actions
                  if isinstance(a, argparse._SubParsersAction)).choices["report"]
    report_help = report.format_help()
    assert "--source {claude,codex,antigravity,all}" in report_help


def test_antigravity_native_tokens_agree_across_surfaces(tmp_path, monkeypatch, capsys):
    """F7 (leaves): thinking added on top of output, an absent cache write
    rendered as 0, implicit zeros dropped from Total Tokens or a third-party
    vector counted would each misstate Antigravity tokens; the day and session
    tables and JSON must show the same native lanes."""
    world, acc = _ag_world(tmp_path, monkeypatch, ["app", "cli", "third-party"])
    by_model = {}
    for leaf, key in (("daily", "daily"), ("session", "sessions")):
        payload = _ag_json(world.ns, capsys, leaf)
        for row in payload[key]:
            for model, entry in row["models"].items():
                by_model.setdefault(model, []).append(entry)
        totals = payload["totals"]
        # App 120+30+40 (absent write = implicit 0) plus CLI 313+31+0+87;
        # thinking is inside output; third-party lanes are shown but excluded.
        assert totals["totalTokens"] == 190 + 431
        assert totals["thinkingTokens"] == 8 + 11 + 12 + 0
        assert totals["lanePresence"]["cacheCreationTokens"] == 3
    # The day row holds the CLI's measured 0; the App's own session row keeps
    # its absent lane as null, never a zero.
    app_cw = [e["cacheCreationTokens"] for e in by_model["gemini-3.6-flash"]]
    assert sorted(app_cw, key=repr) == [0, 0, None], app_cw
    # I6 F7 (Cache Report, §6.11.3): the cache-read share and lanes are over
    # VERIFIED attempts only (the third-party vector is excluded), an absent
    # write beside an explicit 0 is the measured 0, and Claude's hit-rate
    # vocabulary is not applicable.
    assert world.ns["main"](["antigravity", "cache-report", "--since", "2026-11-28",
                             "--until", "2026-11-29", "--json"]) == 0
    cache_wire = json.loads(capsys.readouterr().out)
    cache = cache_wire["data"]["totals"]
    assert cache["verifiedCalls"] == 2, cache_wire["data"]["totals"]
    assert (cache["inputTokens"], cache["cacheReadTokens"]) == (120 + 313, 40 + 87)
    assert cache["cacheCreationTokens"] == 0
    assert cache["cacheReadPercent"] == pytest.approx(100 * 127 / (433 + 127))
    assert cache["cacheReadSavingsPricedCalls"] == 2
    assert "cacheHitPercent" in cache["notApplicable"]
    assert all(e["unpricedReason"] == "third_party_token_relation_unverified"
               for model in ("claude-sonnet-5-5", "gpt-oss-120b") for e in by_model[model])
    # Terminal: the App's absent write renders `—`, the CLI's explicit 0 `0`.
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR",
                       ",".join(map(str, acc.roots_of(tmp_path / "homes" / "app-home"))))
    assert world.ns["main"](["antigravity", "daily", "--tz", "utc"]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if "Nov 28," in line)
    assert row.split("│")[5].strip() == "—", row
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR",
                       ",".join(map(str, acc.roots_of(tmp_path / "homes" / "cli-home"))))
    assert world.ns["main"](["antigravity", "daily", "--tz", "utc"]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if "Nov 28," in line)
    assert row.split("│")[5].strip() == "0", row
    assert out.rstrip().endswith(
        "Antigravity totals count only calls retained locally (a lower bound).")


def test_card_present_unverified_relation_is_unpriced_everywhere(
    tmp_path, monkeypatch, capsys,
):
    """F7: a model with a price card but no verified token relation, priced
    anyway, turns an unproven counter relation into a confident dollar
    figure; it must be unpriced and out of Total Tokens in every leaf, and
    an actionable pricing-check finding."""
    world, _acc = _ag_world(tmp_path, monkeypatch, ["app"])
    import _lib_antigravity_report as report
    monkeypatch.setattr(report, "ANTIGRAVITY_VERIFIED_RELATION_MODELS",
                        tuple(m for m in report.ANTIGRAVITY_VERIFIED_RELATION_MODELS
                              if m != "gemini-3.6-flash"))
    keys = {"daily": "daily", "weekly": "weekly", "monthly": "monthly",
            "session": "sessions"}
    for leaf in _AG_LEAVES:
        payload = _ag_json(world.ns, capsys, leaf)
        for agg in [payload["totals"], *payload[keys[leaf]]]:
            assert agg["unpricedByReason"] == {"token_relation_unverified": 1}, leaf
            assert agg["costUSD"] is None and agg["totalTokens"] is None, leaf
            assert agg["inputTokens"] == 120  # raw lanes stay visible
    assert world.ns["main"](["pricing-check", "--offline", "--json"]) == 1
    leg = json.loads(capsys.readouterr().out)["antigravity"]
    assert [(g["model"], g["reason"], g["actionable"]) for g in leg["coverage"]] == [
        ("gemini-3.6-flash", "token_relation_unverified", True)]


# ── #1144 S1 I6: analytics, All and share ───────────────────────────────────

def _ag_stage(tmp_path, monkeypatch, scenarios=(), *, extra_roots=()):
    """Stage corpus homes (private copies) and point discovery at them, or at
    a missing root when nothing is staged (the certified `absent` state)."""
    import importlib
    import test_antigravity_accounting as acc
    ingest = importlib.import_module("_cctally_antigravity_ingest")
    monkeypatch.setattr(ingest, "_CHILD_ARGV_OVERRIDE", acc.TEST_CHILD_ARGV)
    roots = [*extra_roots]
    for scenario in scenarios:
        home = tmp_path / "homes" / f"{scenario}-home"
        if not home.exists():
            acc.stage(tmp_path, scenario)
        roots.extend(acc.roots_of(home))
    if roots:
        monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", ",".join(map(str, roots)))
    else:  # default discovery under the redirected HOME: no Antigravity root
        monkeypatch.delenv("ANTIGRAVITY_DATA_DIR", raising=False)
    return acc


def _ag_conversation(acc, root, index, *, calls, start, meta=None,
                     tokens=(100, 20, 0, 10, 5, 15)):
    """One synthetic conversation store with ``calls`` priced, verified
    gemini-3.6-flash generations a minute apart from ``start`` (epoch s).
    ``meta`` is the raw trajectory blob (``None``: no workspace evidence)."""
    path = root / "conversations" / f"{acc.B.native_id(index)}.db"
    acc.make_store(path, [
        (i + 1, acc.gen_blob(primary=acc.B.usage(f"r{index}-{i}", tokens=tokens),
                             stamp=acc.ts(start + 60 * i)))
        for i in range(calls)], trajectory=False)
    if meta is not None:
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO trajectory_metadata_blob (data) VALUES (?)", (meta,))
    return path


def _ag_workspace(acc, folder=None, *, git_root=None, parent=None):
    if git_root is not None:  # metadata-only Git root: no folder, no field 7
        uri = f"file://{git_root}"
        return acc.B.message(1, acc.B.string(2, uri)) + acc.B.message(
            2, acc.B.timestamp(acc.B.BASE_TIME))
    return acc.B.trajectory_metadata(folder, parent)


_NOV28 = int(dt.datetime(2026, 11, 28, 9, tzinfo=dt.timezone.utc).timestamp())


def test_antigravity_projects_qualified_never_basename(tmp_path, monkeypatch, capsys):
    """F10: grouping Antigravity projects by basename merges two different
    repositories, a metadata-only Git root shown as unassigned loses its
    project, and a workspace-less call given a fabricated path invents one.
    Projects must be qualified (distinct keys and collision-safe labels for
    same-basename folders), fall back to the Git root, then `(unassigned)`,
    and an emitted label must select exactly its project again."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    root = tmp_path / "proj" / ".gemini" / "antigravity"
    acc = _ag_stage(tmp_path, monkeypatch, extra_roots=[root])
    _ag_conversation(acc, root, 301, calls=3, start=_NOV28,
                     meta=_ag_workspace(acc, "/w/alpha/repo"))
    _ag_conversation(acc, root, 302, calls=2, start=_NOV28,
                     meta=_ag_workspace(acc, "/w/beta/repo"))
    _ag_conversation(acc, root, 303, calls=1, start=_NOV28,
                     meta=_ag_workspace(acc, git_root="/w/gitonly"))
    _ag_conversation(acc, root, 304, calls=1, start=_NOV28)
    window = ["--since", "2026-11-28", "--until", "2026-11-28"]

    assert ns["main"](["antigravity", "project", *window, "--json"]) == 0
    projects = json.loads(capsys.readouterr().out)["data"]["projects"]
    by_calls = {p["tokens"]["calls"]: p for p in projects}
    assert sorted(by_calls) == [1, 1, 2, 3] or len(projects) == 4
    labels = [p["displayLabel"] for p in projects]
    assert len(set(labels)) == len(labels) == 4, labels
    assert len({p["projectKey"] for p in projects}) == 4
    repo = [p for p in projects if "repo" in p["displayLabel"]]
    assert len(repo) == 2 and repo[0]["displayLabel"] != repo[1]["displayLabel"]
    assert "(unassigned)" in labels
    assert any("gitonly" in label for label in labels)
    assert not any(label.startswith("/") for label in labels)
    # An emitted label and an emitted key select exactly that project again.
    for project in projects:
        for selector in (project["displayLabel"], project["projectKey"]):
            assert ns["main"](["antigravity", "range-cost", "--start",
                               "2026-11-28T00:00:00Z", "--end", "2026-11-29T00:00:00Z",
                               "--project", selector, "--json"]) == 0
            totals = json.loads(capsys.readouterr().out)["data"]["totals"]
            assert totals["calls"] == project["tokens"]["calls"], selector


def _ag_all_runs(ns, capsys, argv):
    assert ns["main"](argv) == 0, argv
    return json.loads(capsys.readouterr().out)


_AG_ALL_ARGVS = {
    "project": ["project", "--source", "all", "--since", "2026-07-14",
                "--until", "2026-11-30", "--json"],
    "diff": ["diff", "--source", "all", "--a", "2026-07-14..2026-07-14",
             "--b", "2026-11-28..2026-11-28", "--json"],
    "range-cost": ["range-cost", "--source", "all", "--start", "2026-07-14T00:00:00Z",
                   "--end", "2026-11-30T00:00:00Z", "--json"],
    "cache-report": ["cache-report", "--source", "all", "--since", "2026-07-14",
                     "--until", "2026-11-30", "--json"],
}


def test_source_all_three_legs_and_completeness(tmp_path, monkeypatch, capsys):
    """F12: an All run that drops or relabels the Antigravity leg, changes a
    legacy block, sums a partial leg as complete, or leaves its priced cost
    and verified tokens out of the combined block misstates mixed-provider
    usage. Against the same store with Antigravity absent, the legacy blocks
    are identical and the combined block grows by exactly the oracle's
    priced USD and verified tokens, flagged incomplete."""
    ns = _seed_real_provider_cli_data(tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-01T00:00:00Z")
    scenarios = ["app", "cli", "third-party"]
    acc = _ag_stage(tmp_path, monkeypatch, scenarios)
    oracle = _ag_oracle(acc, scenarios)
    for command, argv in _AG_ALL_ARGVS.items():
        _ag_stage(tmp_path, monkeypatch)
        absent = _ag_all_runs(ns, capsys, argv)
        _ag_stage(tmp_path, monkeypatch, scenarios)
        present = _ag_all_runs(ns, capsys, argv)
        assert [s["source"] for s in present["sources"]] == [
            "claude", "codex", "antigravity"], command
        assert present["sources"][:2] == absent["sources"][:2], command
        leg = present["sources"][2]
        assert leg["status"] == "ok" and absent["sources"][2]["status"] == "empty"
        if command == "diff":
            before, after = absent["combined"], present["combined"]
            assert after["cost_usd"]["a"] == before["cost_usd"]["a"]
            assert after["cost_usd"]["b"] - before["cost_usd"]["b"] == pytest.approx(
                oracle["nano"] / 1e9, abs=1e-9)
            assert after["total_tokens"]["b"] - before["total_tokens"]["b"] == oracle["total"]
            assert after["costComplete"]["b"] is False
            assert after["totalTokensComplete"]["delta"] is False
            assert after["deltaComparesPricedSubtotals"] is True
            assert "costComplete" not in before
        else:
            before, after = absent["combined"], present["combined"]
            assert after["costUsd"] - before["costUsd"] == pytest.approx(
                oracle["nano"] / 1e9, abs=1e-9), command
            assert after["totalTokens"] - before["totalTokens"] == oracle["total"]
            assert after["costComplete"] is False and after["totalTokensComplete"] is False
            assert set(before) == {"costUsd", "totalTokens"}


def test_source_all_leg_states(tmp_path, monkeypatch, capsys):
    """F12: an unreadable Antigravity leg shown as empty, an empty leg that
    clears completeness, or incomplete evidence (an unknown schema) beside
    priced rows shown as complete each misreport an
    All total. Unavailable keeps the legacy sums with both keys false; an
    empty leg keeps them complete; incomplete evidence (an unknown schema)
    clears both keys while the priced rows still count. A selection never
    walked (its read-path sync contended, F-1) whose root is on disk is
    never ``absent``: it is incomplete, within the 1 s read budget."""
    ns = _seed_real_provider_cli_data(tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-01T00:00:00Z")
    argv = _AG_ALL_ARGVS["project"]
    _ag_stage(tmp_path, monkeypatch)
    legacy = _ag_all_runs(ns, capsys, argv)["combined"]

    _ag_stage(tmp_path, monkeypatch, ["app", "unknown-schema"])
    unwalked, _out = _contended_all_range_cost(ns, monkeypatch, capsys)
    assert unwalked["sources"][2]["status"] == "empty"
    assert unwalked["sources"][2]["warnings"] == []  # neither absent nor unavailable
    assert unwalked["combined"]["costComplete"] is False
    assert unwalked["combined"]["totalTokensComplete"] is False
    mixed = _ag_all_runs(ns, capsys, argv)
    assert mixed["sources"][2]["status"] == "ok"
    assert mixed["combined"]["costUsd"] > legacy["costUsd"]
    assert mixed["combined"]["costComplete"] is False
    assert mixed["combined"]["totalTokensComplete"] is False

    # A clean, synced window with no Antigravity call: empty, still complete.
    _ag_stage(tmp_path, monkeypatch, ["app"])
    empty = _ag_all_runs(ns, capsys, ["project", "--source", "all", "--since",
                                      "2026-07-14", "--until", "2026-07-15", "--json"])
    assert empty["sources"][2]["status"] == "empty"
    assert "antigravity_store_absent" not in repr(empty["sources"][2]["warnings"])
    assert empty["combined"]["costComplete"] is True

    import _cctally_db
    monkeypatch.setattr(_cctally_db, "accounting_admits_antigravity", lambda conn: False)
    unavailable = _ag_all_runs(ns, capsys, argv)
    assert unavailable["sources"][2]["status"] == "unavailable"
    assert unavailable["combined"] == {**legacy, "costComplete": False,
                                       "totalTokensComplete": False}


def test_source_all_legacy_loader_failure_beside_antigravity(tmp_path, monkeypatch, capsys):
    """F12: a Codex history failure raised before the All emitter used to end
    the command with the legacy diagnostic and hide a contributing
    Antigravity leg. The diagnostic and exit 3 stay; the Claude and
    Antigravity sections still render; an absent leg re-raises unchanged."""
    ns = _seed_real_provider_cli_data(tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-01T00:00:00Z")
    adapter = ns["_cctally_source_analytics"]
    message = str(adapter.CodexHistoryUnavailable())

    def fail(*_args, **_kwargs):
        raise adapter.CodexHistoryUnavailable()

    monkeypatch.setattr(adapter, "_source_entries", fail)
    argv = _AG_ALL_ARGVS["range-cost"]
    _ag_stage(tmp_path, monkeypatch, ["app"])
    assert ns["main"](argv) == 3
    captured = capsys.readouterr()
    assert captured.err.splitlines()[-1] == message
    wire = json.loads(captured.out)
    assert [(s["source"], s["status"]) for s in wire["sources"]] == [
        ("claude", "ok"), ("codex", "unavailable"), ("antigravity", "ok")]
    assert ns["main"](argv[:-1]) == 3
    terminal = capsys.readouterr().out
    assert "Antigravity Range Cost Report" in terminal

    _ag_stage(tmp_path, monkeypatch)
    assert ns["main"](argv) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.splitlines()[-1] == message


@contextmanager
def _held_cache_lock():
    """``cache.db.lock`` held exclusively by another descriptor, as a
    concurrent writer holds it."""
    import fcntl
    lock = open(sys.modules["_cctally_core"].CACHE_LOCK_PATH, "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _plan_lock_waits(monkeypatch):
    """Seconds each Antigravity ``plan`` transaction waited before it was
    acquired or ended contended, in order."""
    import _cctally_antigravity_ingest as ingest
    waits: list = []
    started: dict = {}

    def hook(phase, event, t_ns):
        if phase != "plan":
            return
        if event == "acquire":
            started["t"] = t_ns
        elif event in ("acquired", "contended") and "t" in started:
            waits.append((event, (t_ns - started.pop("t")) / 1e9))
    monkeypatch.setattr(ingest, "LOCK_EVENT_HOOK", hook)
    return waits


def _contended_all_range_cost(ns, monkeypatch, capsys):
    """``(json, terminal)`` of an All range-cost read with ``cache.db.lock``
    held by another writer: each run returns well inside the old 15 s
    transaction timeout, its inline sync's plan ends contended within the
    1 s read-path budget (§6.7), and no walk (so no receipt) is written."""
    waits = _plan_lock_waits(monkeypatch)
    walks = _antigravity_walk_count(ns)
    argv = _AG_ALL_ARGVS["range-cost"]
    with _held_cache_lock():
        started = time.monotonic()
        assert ns["main"](argv) == 0
        elapsed = time.monotonic() - started
        wire = json.loads(capsys.readouterr().out)
        assert ns["main"]([a for a in argv if a != "--json"]) == 0
        out = capsys.readouterr().out
    assert elapsed < 3.0, elapsed
    assert [event for event, _s in waits] == ["contended", "contended"], waits
    assert all(seconds < 1.5 for _e, seconds in waits), waits
    assert _antigravity_walk_count(ns) == walks
    monkeypatch.setattr(sys.modules["_cctally_antigravity_ingest"], "LOCK_EVENT_HOOK", None)
    return wire, out


def _antigravity_walk_count(ns) -> int:
    conn = ns["open_cache_db"]()
    try:
        return conn.execute("SELECT COUNT(*) FROM antigravity_walks").fetchone()[0]
    finally:
        conn.close()


def _share_text(ns, capsys, argv, tmp_path, name):
    out = tmp_path / "share" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    code = ns["main"]([*argv, "--output", str(out)])
    capsys.readouterr()
    return code, (out.read_text(encoding="utf-8") if out.exists() else "")


def test_antigravity_share_artifacts_cli(tmp_path, monkeypatch, capsys):
    """F13: an Antigravity share artifact that leaks a workspace path, a
    response ID, a conversation key or an unknown model string, drops the
    lower-bound or unpriced notes, labels the leg Codex, or adds an
    Antigravity section to an All artifact on a machine without Antigravity
    publishes private data or wrong numbers. Every format of a report leaf,
    an analytics command and All carries the notes, hides the canaries by
    default, and an absent leg keeps the All artifact's bytes."""
    ns = _seed_real_provider_cli_data(tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-01T00:00:00Z")
    root = tmp_path / "canary" / ".gemini" / "antigravity"
    acc = _ag_stage(tmp_path, monkeypatch, ["app", "third-party"], extra_roots=[root])
    canary_dir = "/w/zz-canary-workspace/zz-canary-repo"
    _ag_conversation(acc, root, 401, calls=2, start=_NOV28,
                     meta=_ag_workspace(acc, canary_dir))
    path = _ag_conversation(acc, root, 402, calls=1, start=_NOV28,
                            meta=_ag_workspace(acc, canary_dir))
    with sqlite3.connect(path) as db:  # an unknown model string, unpriced
        db.execute("UPDATE gen_metadata SET data = ?", (acc.gen_blob(
            primary=acc.B.usage("zz-canary-response", model_id=77),
            stamp=acc.ts(_NOV28), model="zz-canary-model-x", model_id=77),))
    canaries = ("zz-canary-workspace", "zz-canary-repo", "zz-canary-response",
                "zz-canary-model-x", acc.B.native_id(401))
    window = ["--since", "2026-11-28", "--until", "2026-11-28"]
    cases = {
        "leaf": ["antigravity", "daily", *window],
        "project": ["project", "--source", "antigravity", *window],
        "all": ["project", "--source", "all", "--since", "2026-07-14",
                "--until", "2026-11-30"],
    }
    for name, argv in cases.items():
        for fmt in ("md", "html", "svg"):
            code, text = _share_text(ns, capsys, [*argv, "--format", fmt],
                                     tmp_path, f"{name}.{fmt}")
            assert code == 0, (name, fmt)
            assert "Antigravity" in text, (name, fmt)
            if name != "all":
                assert "Codex" not in text, (name, fmt)
            for canary in canaries:
                assert canary not in text, (name, fmt, canary)
            assert "lower bound" in text, (name, fmt)
            if fmt == "md":
                assert "could not be priced" in text, name
        code, text = _share_text(ns, capsys, [*argv, "--format", "md",
                                              "--no-branding"], tmp_path, f"{name}-nb.md")
        assert code == 0 and "lower bound" in text, name
    code, text = _share_text(ns, capsys, [*cases["project"], "--format", "md",
                                          "--reveal-projects"], tmp_path, "revealed.md")
    assert code == 0 and "zz-canary-repo" in text and canary_dir not in text
    assert "zz-canary-response" not in text and "zz-canary-model-x" not in text

    _code, all_text = _share_text(ns, capsys, [*cases["all"], "--format", "md"],
                                  tmp_path, "all-present.md")
    assert "Claude + Codex + Antigravity" in all_text

    # Unavailable and empty legs keep their artifacts and notes.
    code, text = _share_text(ns, capsys, ["project", "--source", "antigravity",
                                          "--since", "2026-07-14", "--until",
                                          "2026-07-14", "--format", "md"],
                             tmp_path, "empty.md")
    assert code == 0 and "lower bound" in text
    import _cctally_db
    with monkeypatch.context() as m:
        m.setattr(_cctally_db, "accounting_admits_antigravity", lambda conn: False)
        code, _text = _share_text(ns, capsys, [*cases["project"], "--format", "md"],
                                  tmp_path, "unavailable.md")
        assert code == 3

    # Absent: the All artifact is byte-identical to the pre-I6 artifact.
    _ag_stage(tmp_path, monkeypatch)
    adapter = ns["_cctally_source_analytics"]
    _code, absent_all = _share_text(ns, capsys, [*cases["all"], "--format", "md"],
                                    tmp_path, "all-absent.md")
    with monkeypatch.context() as m:
        m.setattr(adapter, "_attach_antigravity_leg",
                  lambda args, claude, *_a: setattr(args, "_claude_leg", claude))
        m.setattr(adapter, "_antigravity_leg", lambda args: None)
        _code, legacy_all = _share_text(ns, capsys, [*cases["all"], "--format", "md"],
                                        tmp_path, "all-legacy.md")
    assert "Antigravity" not in absent_all
    assert absent_all == legacy_all


# ── #1144 S1 I7: G1 legacy isolation ────────────────────────────────────────

def test_no_flat_antigravity_aliases():
    """G1 (§2, §6.1): a flat `antigravity-<leaf>` command or wrapper would
    be an unrequested public surface that scripts start depending on; the
    provider is reached only through `cctally antigravity <cmd>` and the
    `--source` flag, so the parser and bin/ register no such alias."""
    ns = load_script()
    sub = next(a for a in ns["build_parser"]()._actions
               if isinstance(a, argparse._SubParsersAction))
    assert "antigravity" in sub.choices
    assert [c for c in sub.choices if c.startswith("antigravity-")] == []
    assert sorted(p.name for p in (REPO_ROOT / "bin").glob("cctally-antigravity*")) == []
    with pytest.raises(SystemExit) as exc:
        ns["build_parser"]().parse_args(["antigravity-daily"])
    assert exc.value.code == 2


# ── #1145 S2 T7: `report --source antigravity` and the quota leaves (§6.10) ─

def _agr_main(ns, capsys, *argv):
    code = ns["main"](list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_antigravity_report_leaf_equals_flat_source(tmp_path, monkeypatch, capsys):
    """#1278: `antigravity report` must not be a second report. A user who
    gets another number, another reason or another exit code from it than from
    `report --source antigravity` cannot tell which one is right, with the
    spend readable and with it unavailable."""
    import test_antigravity_accounting as acc_mod
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    t0, reset = acc_mod.AGC_T0, acc_mod.AGC_R
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-12T10:35:00Z")
    ns = load_script()
    import _cctally_db
    import _cctally_journal as jr
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    root = tmp_path / "ag" / ".gemini" / "antigravity"
    acc = _ag_stage(tmp_path, monkeypatch, extra_roots=[root])
    _ag_conversation(acc, root, 401, calls=2, start=int(t0.timestamp()) - 3600)
    jr.append_record(acc_mod.agc_obs(
        captured=t0, resets={"gemini-weekly": reset + dt.timedelta(days=3)},
        used={"gemini-weekly": 12.0}, profile_root=acc_mod._agc_profile(1)[0]))
    jr.run_stats_ingest(mode="authoritative")

    def run(*argv):
        code, out, err = _agr_main(ns, capsys, *argv)
        # The one value that records the run itself.
        return code, re.sub(r'"lastSyncUtc":"[^"]+"', '"lastSyncUtc":"…"', out), err

    formats = ([], ["--json"], ["--format", "md", "--output", "-"])
    flat, leaf = ("report", "--source", "antigravity"), ("antigravity", "report")
    run(*flat)    # the first open's migration notices
    for extra in formats:
        direct = run(*flat, *extra)
        assert direct[0] == 0 and "Gemini" in direct[1], direct
        assert run(*leaf, *extra) == direct, extra
    monkeypatch.setattr(_cctally_db, "accounting_admits_antigravity", lambda conn: False)
    for extra in formats:
        direct = run(*flat, *extra)
        assert run(*leaf, *extra) == direct, extra
        if not extra:
            assert "report: Antigravity accounting is unavailable" in direct[1]


def test_1278_antigravity_report_shows_its_times_in_the_chosen_zone(
        tmp_path, monkeypatch, capsys):
    """Detects an Antigravity report whose `--tz` is accepted and ignored: a
    user in Tokyo reads the reset nine hours early, the shared artifact states
    another zone than its dates, or output changes that no zone was chosen
    for."""
    import test_antigravity_accounting as acc_mod
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()    # the computer's zone dates the footer, as before
    store = acc_mod.agr_reference_store(tmp_path, monkeypatch)
    import _cctally_antigravity_ingest as ingest
    # 03:00 UTC: 12 December in Tokyo and in UTC, the 11th in New York.
    monkeypatch.setattr(ingest, "witness_state", lambda *_args: ingest.LedgerLoss(
        "lost", 1, "2026-12-12T03:00:00Z"))

    def run(*argv):
        code, out, err = _agr_main(store.ns, capsys, *argv)
        assert code == 0, err
        return out

    def dated(text):
        (line,) = [row for row in text.splitlines() if "recorded before" in row]
        return re.search(r"before (\S+)", line)[1]

    report, zone = ("antigravity", "report"), ("--tz", "Asia/Tokyo")
    share = ("--format", "md", "--output", "-")
    plain = run(*report)
    assert dated(plain) == "2026-12-11"
    utc = run(*report, "--tz", "utc")
    assert dated(utc) == "2026-12-12"
    assert utc == plain.replace("before 2026-12-11", "before 2026-12-12")

    tokyo = run(*report, *zone)
    lines = tokyo.splitlines()
    assert dated(tokyo) == "2026-12-12"
    (weekly,) = [line for line in lines if line.startswith("Gemini weekly")]
    assert ("cycle 2026-12-06T06:20:00+09:00 → reset 2026-12-13T06:20:00+09:00 · "
            "5.8% at 2026-12-12T20:20:00+09:00") in weekly
    assert ("  segment 0 · 2026-12-06T06:20:00+09:00 → 2026-12-12T19:20:00+09:00"
            " · 29.0%") in lines
    (spend,) = [line for line in lines if line.startswith("All Antigravity spend")]
    assert spend.endswith("2026-12-06T06:20:00+09:00 → 2026-12-12T20:20:00+09:00")
    instant = acc_mod._AGR_INSTANT
    assert all(at.endswith("+09:00") for at in instant.findall(tokyo))
    assert all(at.endswith("Z") for at in instant.findall(plain))

    shared = run(*report, *zone, *share)
    assert "2026-12-06 → 2026-12-12 (Asia/Tokyo)" in shared and "Etc/UTC" not in shared
    assert "| 2026-12-06T06:20:00+09:00 → 2026-12-13T06:20:00+09:00 |" in shared
    assert "| 2026-12-06T06:20:00+09:00 → 2026-12-12T19:20:00+09:00 |" in shared
    assert dated(shared) == "2026-12-12"
    assert "2026-12-05 → 2026-12-12 (Etc/UTC)" in run(*report, *share)

    # An explicit setting chooses too, the flag wins over it, and the JSON
    # and the other sections of the combined report keep their instants.
    every = ("report", "--source", "all")
    others = run(*every).split("Antigravity Dollars-per-Percent Report")[0]
    combined = run(*every, *share)
    wire = json.loads(run(*report, "--json"))["data"]["rows"]
    store.core.CONFIG_PATH.write_text(json.dumps({"display": {"tz": "Asia/Tokyo"}}))
    assert run(*report) == tokyo and run(*report, "--tz", "utc") == utc
    assert json.loads(run(*report, "--json"))["data"]["rows"] == wire
    both = run(*every)
    assert both.split("Antigravity Dollars-per-Percent Report")[0] == others
    assert weekly in both.splitlines()
    # The combined artifact states UTC dates for every provider.
    assert run(*every, *share) == combined


def test_antigravity_quota_report_capability_states(tmp_path, monkeypatch, capsys):
    """#1145 S2 §8 F17 report (spec §6.9, §6.10, §6.1). Detects: a rising
    history (all four buckets, third-party weekly below 100 %) read back
    with a wrong used %, forecast, block or account-qualified breakdown; a
    `$ / 1%` computed instead of withheld, or a withheld reason missing; the
    spend context repeated per row, presented at an account scope, or
    disagreeing with S1's own subtotal measured before any quota capture;
    a Free/Plus 5h, missing, amount-only or disabled bucket, or an
    App/IDE-only machine, rendered as a usable reading; an Antigravity
    report falling through to the Codex renderer on any path (terminal,
    JSON, Markdown, HTML, SVG, direct or `--source all`); `--detail`,
    `--sync-current`, a bad `--weeks` or an `--account` under `all`
    accepted; and a report or a mutating setup writing into a data
    directory inside an Antigravity data directory (while the read-only
    setup preview and an outside data directory still run)."""
    import test_antigravity_accounting as acc_mod
    import _cctally_journal as jr
    import _lib_accounts as A
    import _lib_antigravity_quota as Q
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    t0, r5 = acc_mod.AGC_T0, acc_mod.AGC_R
    minute = dt.timedelta(minutes=1)
    as_of = t0 + 35 * minute
    monkeypatch.setenv("CCTALLY_AS_OF", as_of.strftime("%Y-%m-%dT%H:%M:%SZ"))
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    app_root = tmp_path / "ag" / ".gemini" / "antigravity"
    acc = _ag_stage(tmp_path, monkeypatch, extra_roots=[app_root])
    _ag_conversation(acc, app_root, 401, calls=3,
                     start=int((t0 - 60 * minute).timestamp()))
    resets = {"gemini-5h": r5, "gemini-weekly": r5 + dt.timedelta(days=3),
              "3p-5h": r5, "3p-weekly": r5 + dt.timedelta(days=4)}
    spend_start = min(resets["gemini-weekly"] - dt.timedelta(days=7),
                      resets["3p-weekly"] - dt.timedelta(days=7))

    def iso(when):
        return when.strftime("%Y-%m-%dT%H:%M:%SZ")

    # ── App/IDE-only: typed rows, no cycle, and S1's pre-capture oracle ─────
    code, out, err = _agr_main(ns, capsys, "antigravity", "range-cost", "--start",
                               iso(spend_start), "--end", iso(as_of), "--json")
    assert code == 0, err
    oracle = json.loads(out)["data"]["totals"]
    assert oracle["calls"] == 3 and oracle["costUsd"] > 0
    code, out, err = _agr_main(ns, capsys, "report", "--source", "antigravity", "--json")
    assert code == 0, err
    body = json.loads(out)
    assert body["source"] == "antigravity" and body["status"] == "empty"
    (row,) = body["data"]["rows"]
    assert row["state"] == "app_ide_only" and row["dollarPerPercent"] is None
    assert "quota_unavailable" in row["dollarPerPercentReasons"]
    assert body["data"]["spendContext"] == {
        "label": "spend context unavailable (no quota cycle)", "available": False}
    code, out, _err = _agr_main(ns, capsys, "report", "--source", "antigravity")
    assert "the App and IDE do not provide it" in out
    assert "spend context unavailable (no quota cycle)" in out
    code, out, _err = _agr_main(ns, capsys, "antigravity", "quota", "statusline",
                                "--no-sync")
    assert code == 0 and out.splitlines()[0] == "No Antigravity quota history."
    for argv, message in (
            (["--detail"], "--detail and --sync-current do not apply to --source antigravity."),
            (["--sync-current"], "--detail and --sync-current do not apply to --source antigravity."),
            (["--weeks", "0"], "report --weeks must be a positive integer")):
        code, out, err = _agr_main(ns, capsys, "report", "--source", "antigravity", *argv)
        assert code == 2 and out == "" and message in err, (argv, err)
    code, _out, err = _agr_main(ns, capsys, "report", "--source", "all",
                                "--account", "unattributed")
    assert code == 2 and "--account" in err

    # ── rising histories in all four buckets, through the journal fold ──────
    used = {"gemini-5h": (10, 20, 30, 40), "gemini-weekly": (5, 6, 7, 8),
            "3p-5h": (20, 30, 40, 50), "3p-weekly": (50, 60, 70, 80)}
    root1, p1 = acc_mod._agc_profile(1)
    key_a = A.account_key("antigravity", "alpha@example.invalid")
    nonce = iter(range(1, 1000))

    def receipt(root, captured, values, *, plan="Pro", extra=None, buckets=None):
        names = list(Q.BUCKET_IDS if buckets is None else buckets)
        jr.append_record(acc_mod.agc_obs(
            captured=captured, resets={b: resets[b] for b in names},
            used={b: values[b] for b in names}, plan=plan, extra=extra,
            nonce=next(nonce), profile_root=root))

    for step in range(4):
        receipt(root1, t0 + 10 * step * minute,
                {b: float(v[step]) for b, v in used.items()})
    jr.run_stats_ingest(mode="authoritative")

    code, out, err = _agr_main(ns, capsys, "antigravity", "quota", "forecast", "--json")
    assert code == 0, err
    forecasts = {f["bucketId"]: f for f in json.loads(out)["forecasts"]}
    for bucket, values in used.items():
        f = forecasts[bucket]
        minutes = Q.BUCKETS[bucket][1]
        start = resets[bucket] - dt.timedelta(minutes=minutes)
        elapsed_h = (as_of - start).total_seconds() / 3600
        remaining_h = (resets[bucket] - as_of).total_seconds() / 3600
        expect = min(100.0, values[-1] + values[-1] / elapsed_h * remaining_h)
        assert f["status"] == "ok" and f["ratePercentPerHour"] > 0, f
        assert f["currentPercent"] == pytest.approx(values[-1], abs=1e-6)
        assert f["projectedPercent"] == pytest.approx(expect, abs=1e-6), bucket
        assert f["projectedPercent"] > f["currentPercent"]
    code, out, _err = _agr_main(ns, capsys, "antigravity", "quota", "statusline")
    assert out.splitlines()[0].startswith("Gemini 5h · 40.0% · resets ")
    assert any(line.startswith("Third-party weekly · 80.0%") for line in out.splitlines())
    code, out, _err = _agr_main(ns, capsys, "antigravity", "quota", "blocks", "--json")
    blocks = json.loads(out)["blocks"]
    assert sorted((b["bucketId"], b["currentPercent"]) for b in blocks) == sorted(
        (b, pytest.approx(float(v[-1]), abs=1e-6)) for b, v in used.items())
    code, out, err = _agr_main(ns, capsys, "antigravity", "quota", "breakdown",
                               "--bucket", "gemini-5h", "--reset-at", iso(r5),
                               "--account", key_a[:12], "--json")
    assert code == 0, err
    crossings = {m["percent"]: m["capturedAt"] for m in json.loads(out)["milestones"]}
    assert sorted(crossings) == list(range(1, 41))
    assert crossings[20] == iso(t0 + 10 * minute) and crossings[21] == iso(t0 + 20 * minute)

    # ── the report: rows, withheld reasons, one spend context ──────────────
    code, out, err = _agr_main(ns, capsys, "report", "--source", "antigravity", "--json")
    assert code == 0, err
    body = json.loads(out)
    assert body["source"] == "antigravity" and body["status"] == "ok"
    rows = {r["bucketId"]: r for r in body["data"]["rows"]}
    base = ["spend_account_unattributed", "credit_overage_unknown"]
    for bucket, values in used.items():
        r = rows[bucket]
        assert r["usedPercent"] == pytest.approx(values[-1], abs=1e-6)
        assert r["dollarPerPercent"] is None and r["state"] == "usable"
        third = Q.BUCKETS[bucket][0] == "third-party"
        assert r["dollarPerPercentReasons"] == base + (
            ["third_party_price_unverified"] if third else [])
        assert "accountKey" not in r
    spend = body["data"]["spendContext"]
    assert spend["label"] == ("All Antigravity spend (App, CLI and IDE; not "
                              "attributed to an account)")
    assert spend["accountScope"] == "unattributed"
    assert spend["rangeStart"] == iso(spend_start) and spend["rangeEnd"] == iso(as_of)
    for key in ("calls", "costUsd", "totalTokens"):
        assert spend["totals"][key] == oracle[key], key
    code, out, _err = _agr_main(ns, capsys, "report", "--source", "antigravity")
    lines = out.splitlines()
    assert lines[0] == "Antigravity Dollars-per-Percent Report"
    assert sum("All Antigravity spend" in line for line in lines) == 1
    assert any(line.startswith("Third-party weekly") and "third-party pricing "
               "unverified" in line for line in lines)
    assert "Codex" not in out
    for fmt in ("md", "html", "svg"):
        code, out, err = _agr_main(ns, capsys, "report", "--source", "antigravity",
                                   "--format", fmt, "--output", "-")
        assert code == 0, (fmt, err)
        assert "Antigravity" in out and "Codex" not in out, fmt
        assert "spend not attributed to an account" in out, fmt
        assert p1 not in out and key_a not in out, fmt

    # ── --source all: an appended section on every renderer ────────────────
    code, out, err = _agr_main(ns, capsys, "report", "--source", "all", "--json")
    assert code == 0, err
    sources = json.loads(out)["sources"]
    assert [s["source"] for s in sources] == ["claude", "codex", "antigravity"]
    assert len(sources[2]["data"]["rows"]) == 4
    assert sources[2]["data"]["spendContext"]["totals"]["calls"] == 3
    code, out, err = _agr_main(ns, capsys, "report", "--source", "all", "--sync-current")
    assert code == 0, err
    assert "Antigravity Dollars-per-Percent Report" in out
    assert "--sync-current does not apply to the Antigravity section." in out
    for fmt in ("md", "html", "svg"):
        code, out, err = _agr_main(ns, capsys, "report", "--source", "all",
                                   "--format", fmt, "--output", "-")
        assert code == 0, (fmt, err)
        assert "Claude + Codex + Antigravity" in out, fmt
        assert "spend not attributed to an account" in out, fmt

    # ── capability states: Free 5h, missing, amount-only, disabled ─────────
    root2, _p2 = acc_mod._agc_profile(2)
    root3, _p3 = acc_mod._agc_profile(3)
    receipt(root2, t0 + 31 * minute, {"gemini-weekly": 9.0, "3p-weekly": 9.0},
            plan="Free", buckets=["gemini-weekly", "3p-weekly"])
    receipt(root3, t0 + 32 * minute, {"3p-weekly": 12.0}, buckets=["3p-weekly"],
            extra={"gemini-5h": {"remaining_amount": 5},
                   "gemini-weekly": {"disabled": True}})
    jr.run_stats_ingest(mode="authoritative")
    code, out, err = _agr_main(ns, capsys, "report", "--source", "antigravity", "--json")
    assert code == 0, err
    states = {(r["profileKey"], r["bucketId"]): (r["state"], r["reason"])
              for r in json.loads(out)["data"]["rows"]}
    p2, p3 = acc_mod._agc_profile(2)[1], acc_mod._agc_profile(3)[1]
    assert states[(p2, "gemini-5h")] == ("not_applicable", None)
    assert states[(p2, "3p-5h")] == ("not_applicable", None)
    assert states[(p2, "gemini-weekly")] == ("usable", None)
    assert states[(p3, "gemini-5h")] == ("unusable", "amount_only")
    assert states[(p3, "gemini-weekly")] == ("disabled", None)
    assert states[(p3, "3p-5h")] == ("absent", None)
    code, out, _err = _agr_main(ns, capsys, "antigravity", "quota", "statusline",
                                "--profile", p2[:10])
    assert "Gemini 5h · profile " in out
    assert "n/a — this plan has no 5-hour window" in out
    code, out, _err = _agr_main(ns, capsys, "report", "--source", "antigravity")
    assert "n/a — this plan has no 5-hour window" in out
    assert "latest reading unusable: amount_only" in out

    # ── amendment A1: `--weeks 1` still sees the neighbour it does not show ─
    root4, p4 = acc_mod._agc_profile(4)
    for n, reset in enumerate((r5 - 180 * minute, r5)):
        jr.append_record(acc_mod.agc_obs(
            captured=t0 + (33 + n) * minute, resets={"gemini-5h": reset},
            used={"gemini-5h": 15.0 + n}, nonce=next(nonce), profile_root=root4))
    jr.run_stats_ingest(mode="authoritative")
    code, out, err = _agr_main(ns, capsys, "report", "--source", "antigravity",
                               "--weeks", "1", "--json")
    assert code == 0, err
    shown = [(r["state"], r["reason"]) for r in json.loads(out)["data"]["rows"]
             if r["profileKey"] == p4 and r["bucketId"] == "gemini-5h"]
    assert shown == [("reset_ambiguous", "reset_ambiguous")], shown

    # ── §6.1: a data directory inside a protected root is refused ──────────
    inside = tmp_path / "guarded"
    redirect_paths(ns, monkeypatch, inside)
    data_dir = inside / ".local" / "share" / "cctally"
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", f"{app_root},{inside / '.local'}")
    before = sorted(p.name for p in data_dir.iterdir())
    for argv in (["report", "--source", "antigravity"],
                 ["antigravity", "report"],
                 ["report", "--source", "all"],
                 ["setup", "--antigravity", "--force-dev"],
                 ["setup", "--antigravity", "--uninstall", "--force-dev"]):
        code, out, err = _agr_main(ns, capsys, *argv)
        assert code == 2 and "inside an Antigravity data directory" in err, (argv, err)
        assert sorted(p.name for p in data_dir.iterdir()) == before, argv
    parsed = ns["build_parser"]().parse_args(["report", "--source", "antigravity"])
    assert ns["cmd_source_report"](parsed) == 2
    assert "inside an Antigravity data directory" in capsys.readouterr().err
    import _lib_antigravity_setup as setup_lib
    refused = setup_lib.antigravity_install(data_dir, inside, force_dev=True)
    assert refused.exit_code == 2 and refused.detail["reason"] == "protected_root"
    code, out, err = _agr_main(ns, capsys, "setup", "--antigravity", "--status")
    assert "inside an Antigravity data directory" not in out + err
    code, _out, err = _agr_main(ns, capsys, "report", "--source", "claude")
    assert "inside an Antigravity data directory" not in err
    # A data directory inside the CLI root its setup manifest registers is
    # not an S1 discovery overlap, and is still refused (§6.1).
    import _lib_antigravity_paths as paths
    registered = tmp_path / "registered"
    redirect_paths(ns, monkeypatch, registered)
    data_dir = registered / ".local" / "share" / "cctally"
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", str(app_root))
    manifest = paths.manifest_path(data_dir)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"cli_root": str(registered)}), encoding="utf-8")
    before = sorted(str(p.relative_to(data_dir)) for p in data_dir.rglob("*"))
    for argv in (["report", "--source", "all"],
                 ["setup", "--antigravity", "--force-dev"]):
        code, out, err = _agr_main(ns, capsys, *argv)
        assert code == 2 and "inside an Antigravity data directory" in err, (argv, err)
    parsed = ns["build_parser"]().parse_args(["report", "--source", "all"])
    assert ns["cmd_source_report"](parsed) == 2
    assert "inside an Antigravity data directory" in capsys.readouterr().err
    # The pre-parse screen refuses on its own, before the handler runs.
    with monkeypatch.context() as m:
        m.setattr(sys.modules["_cctally_source_analytics"],
                  "_refuse_protected_report", lambda _args: False)
        code, _out, err = _agr_main(ns, capsys, "report", "--source", "antigravity")
        assert code == 2 and "inside an Antigravity data directory" in err, err
    assert sorted(str(p.relative_to(data_dir)) for p in data_dir.rglob("*")) == before
    # the same commands outside a protected root are not refused
    outside = tmp_path / "free"
    redirect_paths(ns, monkeypatch, outside)
    monkeypatch.setenv("ANTIGRAVITY_DATA_DIR", str(app_root))
    for argv in (["report", "--source", "antigravity"],
                 ["setup", "--antigravity", "--force-dev"]):
        code, _out, err = _agr_main(ns, capsys, *argv)
        assert "inside an Antigravity data directory" not in err, (argv, err)
