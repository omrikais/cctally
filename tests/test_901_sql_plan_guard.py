"""#901 G1: recurring paths sort, group or materialize nothing history-sized.

Spec ``docs/superpowers/specs/2026-10-03-901-dashboard-disk-writes.md`` I1, I3
and §6.2 G1. One test drives every recurring lifecycle the spec names — full and
idle dashboard builds with Codex active (each carrying the in-process doctor
gather), a CLI doctor gather, a conversation-sync pass, a retention visit, and
foreground Claude and Codex ``hook-tick``s — under ``capture_sql_plans()``, then
asserts that every W1-W3 call site executed and that every temp structure in
every captured plan is either bounded (``ALLOWLIST``) or on Part A's work list
(``PENDING``). The RED proof is this test on the unchanged baseline with an
empty ``PENDING``: it names the W1 window query and the W2 join/GROUP BY.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import importlib
import io
import json
import pathlib
import re
import shutil
import sqlite3
import sys

import pytest

import _sql_plan_guard as guard
from conftest import load_script, redirect_paths
from test_codex_publication_barrier import env as quota_heal_env  # noqa: F401
from test_codex_prune_drain import _no_detached_drains  # noqa: F401

REPO = pathlib.Path(__file__).resolve().parent.parent
CORPUS = REPO / "tests" / "fixtures" / "codex-parity" / "v1" / "rollouts"
CLAUDE_SEED = (REPO / "tests" / "fixtures" / "codex-parity" / "v1"
               / "claude-seed" / "11111111-1111-4111-8111-111111111111.jsonl")
NOW = dt.datetime(2026, 7, 20, tzinfo=dt.timezone.utc)
RETENTION_NOW = dt.datetime(2026, 9, 18, tzinfo=dt.timezone.utc)

DASHBOARD_PHASES = (
    "dashboard-full-cold", "dashboard-full-delta", "dashboard-idle")

#: (label, phases, call site that must be on the stack, SQL pattern).
REQUIRED_SITES = (
    ("W1 doctor latest-per-identity quota probe",
     DASHBOARD_PHASES + ("doctor-cli",),
     "_cctally_doctor._load_codex_quota_observations_for_doctor",
     r"quota_window_snapshots"),
    ("W2 Codex conversation metadata",
     DASHBOARD_PHASES,
     "_cctally_dashboard_sources._codex_conversation_metadata",
     r"codex_session_entries"),
    # The unit's read, not its writer: a sync whose writer hold passes its 50 ms
    # budget reads the unit before the transaction (#1187 6.7), so on a loaded
    # machine the writer's own frame is not on the stack.
    ("W3a spend adoption on the dashboard ingest",
     ("dashboard-full-cold", "dashboard-full-delta"),
     "_cctally_cache._codex_adoption_unit_read",
     r"FROM quota_window_snapshots"),
    ("W3a spend adoption on the foreground Codex hook (I3)",
     ("hook-codex",),
     "_cctally_cache._codex_adoption_unit_read",
     r"FROM quota_window_snapshots"),
    ("W3b quota breakdown evidence",
     DASHBOARD_PHASES,
     "_cctally_dashboard_sources._capture_quota_breakdown_evidence",
     r"FROM quota_window_snapshots"),
    ("W3b stats relations digest",
     DASHBOARD_PHASES,
     "_lib_dashboard_sources._stats_relations_digest",
     r"FROM quota_percent_milestones"),
    ("W3b current-week snapshots",
     DASHBOARD_PHASES,
     "_cctally_forecast._fetch_current_week_snapshots",
     r"FROM weekly_usage_snapshots"),
    ("W3b pricing observed models",
     DASHBOARD_PHASES + ("doctor-cli",),
     "_cctally_pricing_check._pricing_observed_models",
     # #1216 §5.4: doctor's 30-day window reads the per-model seeks.
     r"^WITH RECURSIVE m\(model\)"),
    ("#1046 calibration-basis relations read in Python order",
     ("dashboard-full-cold",),
     "_lib_dashboard_sources._stats_relation_rows",
     r"FROM correction_batch_lineage\b"),
    ("#1046 cursorless archive-spelled source pairs",
     ("conversation-sync",),
     "_cctally_cache._codex_archive_spelled_source_pairs",
     r"FROM codex_conversation_messages\b"),
    ("retention visit",
     ("conversation-sync", "retention-visit"),
     "_lib_conversation_retention._maybe_prune_conversation_retention",
     r"."),
)


def _hook_args(source: str) -> argparse.Namespace:
    return argparse.Namespace(
        explain=False, foreground=True, no_oauth=True, throttle_seconds=None,
        event=None, mock_oauth_response=None, source=source,
    )


def _native_limits(value):
    """Give the corpus's windows their native lengths (330 -> 300, 10020 -> 10080).

    The parity corpus spells the weekly window as 10,020 minutes, and the
    dashboard's breakdown-evidence read (a required W3b site) only runs for a
    live 10,080-minute block, so the copy normalizes both lengths exactly as
    ``bin/build-e2e-fixtures.py`` does for the same corpus.
    """
    if isinstance(value, dict):
        for key, item in tuple(value.items()):
            if key == "window_minutes" and item == 10_020:
                value[key] = 10_080
            elif key == "window_minutes" and item == 330:
                value[key] = 300
            else:
                _native_limits(item)
    elif isinstance(value, list):
        for item in value:
            _native_limits(item)
    return value


def _copy_rollout(
    provider: pathlib.Path, name: str, *, weekly_percent: float = 42.0,
    captured_at: str = "2026-07-14T12:02:00Z",
) -> None:
    """Copy the corpus rollout, its one quota capture at ``captured_at``."""
    target = provider / "sessions" / "2026" / "07" / "16" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    records = []
    for line in (CORPUS / "modern-full.jsonl").read_text().splitlines():
        if not line:
            continue
        record = _native_limits(json.loads(line))
        if record.get("payload", {}).get("type") == "token_count":
            record["timestamp"] = captured_at
            limits = record["payload"]["info"]["rate_limits"]
            limits["secondary"]["used_percent"] = weekly_percent
        records.append(json.dumps(record, separators=(",", ":")) + "\n")
    target.write_text("".join(records))


def _record_claude_reading(ns, monkeypatch) -> None:
    """One real Claude weekly reading in the week containing ``NOW``, so the
    Current Week card resolves a confirming-reading scope and every dashboard
    phase runs the #1018 twin selector."""
    captured = NOW - dt.timedelta(minutes=1)
    monkeypatch.setenv(
        "CCTALLY_AS_OF", captured.isoformat().replace("+00:00", "Z"))
    monkeypatch.setenv("CCTALLY_TEST_PIN_CAPTURE", "1")
    assert ns["cmd_record_usage"](argparse.Namespace(
        percent=21.0, resets_at=str(int(NOW.timestamp()) + 3 * 86400),
        five_hour_percent=5.0,
        five_hour_resets_at=str(int(NOW.timestamp()) + 3 * 3600),
        source="statusline"), nudge_dashboard=False) == 0
    monkeypatch.delenv("CCTALLY_AS_OF")


def _run_lifecycles(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "provider"
    # Two captures of the live weekly window (40% then 42%), so the setup's
    # projection records crossings and the breakdown-evidence read has
    # milestones to correlate; a lone first capture records none.
    _copy_rollout(provider, "rollout-0.jsonl", weekly_percent=40.0,
                  captured_at="2026-07-14T11:02:00Z")
    _copy_rollout(provider, "rollout-a.jsonl")
    monkeypatch.setenv("CODEX_HOME", str(provider))
    projects = tmp_path / "data" / ".claude" / "projects" / "-synthetic-g1"
    projects.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(CLAUDE_SEED, projects / CLAUDE_SEED.name)
    monkeypatch.setitem(
        ns, "_hook_tick_read_stdin_event",
        lambda: {"event": "Stop", "session_id": "g1",
                 "transcript_path": "", "cwd": ""},
    )
    quota = importlib.import_module("_cctally_quota")
    doctor = importlib.import_module("_cctally_doctor")
    dashboard = importlib.import_module("_cctally_dashboard")
    retention = importlib.import_module("_lib_conversation_retention")
    # The hook hands the daily whole-history pass to a detached worker; a test
    # must not spawn one, and the pass itself is not on the hook's own path.
    monkeypatch.setattr(
        quota, "_defer_codex_quota_verification", lambda: "throttled")
    monkeypatch.setattr(doctor, "_QUOTA_OBSERVATION_MEMO", {})
    # Setup, outside the capture: ingest the first two rollouts and project
    # their quota so the corpus's live weekly window (40% -> 42%, resetting
    # 2026-07-21T12Z) has milestones, which is what makes the breakdown-evidence
    # read run.
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    ns["reconcile_codex_quota_projection"](now=NOW)

    with guard.capture_sql_plans() as recorder:
        recorder.phase = "dashboard-full-cold"
        ns["_tui_build_snapshot"](
            now_utc=NOW, skip_sync=False, precompute_envelope=True,
            runtime_bind="127.0.0.1")
        _copy_rollout(provider, "rollout-b.jsonl")
        recorder.phase = "dashboard-full-delta"
        ns["_tui_build_snapshot"](
            now_utc=NOW, skip_sync=False, precompute_envelope=True,
            runtime_bind="127.0.0.1")
        recorder.phase = "dashboard-idle"
        ns["_tui_build_snapshot"](
            now_utc=NOW, skip_sync=False, precompute_envelope=True,
            runtime_bind="127.0.0.1")
        recorder.phase = "doctor-cli"
        with contextlib.redirect_stdout(io.StringIO()):
            ns["cmd_doctor"](
                argparse.Namespace(json=True, quiet=False, verbose=False))
        recorder.phase = "conversation-sync"
        dashboard._conversation_sync_pass()
        recorder.phase = "retention-visit"
        conn = ns["open_conversations_db"](attach_cache=False)
        try:
            retention._maybe_prune_conversation_retention(
                conn, now_utc=RETENTION_NOW, retention_days=30, force=True)
        finally:
            conn.close()
        recorder.phase = "hook-claude"
        ns["cmd_hook_tick"](_hook_args("claude"))
        _copy_rollout(provider, "rollout-c.jsonl")
        recorder.phase = "hook-codex"
        ns["cmd_hook_tick"](_hook_args("codex"))
    return recorder


def test_recurring_paths_build_no_history_sized_temp_structure(
    tmp_path, monkeypatch,
):
    recorder = _run_lifecycles(tmp_path, monkeypatch)
    statements = recorder.statements
    problems = []
    for label, phases, call_site, pattern in REQUIRED_SITES:
        if not any(
            statement.phase in phases
            and call_site in statement.call_sites
            and re.search(pattern, statement.sql)
            for statement in statements
        ):
            problems.append(
                f"required call site never executed: {label} "
                f"({call_site}) in phases {phases}")
    unexplained, stale = guard.classify(
        statements, allowlist=guard.ALLOWLIST, pending=guard.PENDING)
    if unexplained:
        problems.append(
            "temp structures with no ALLOWLIST bound and no PENDING owner:\n"
            + guard.format_findings(unexplained))
    if stale:
        problems.append(
            "PENDING rules that no longer match any finding (delete them in "
            "the task that removed the structure): " + ", ".join(stale))
    assert not problems, "\n\n".join(problems)


#: The physical-group shard's equality clause (`_cctally_quota`'s
#: ``group_filter`` branch): one shard per dirty window group.
GROUP_SHARD = re.compile(
    r"AND \(source_root_key=\? AND logical_limit_key=\? AND "
    r"observed_slot=\? AND window_minutes=\? AND unixepoch\(")
TEMP_STORE_CODE = {"FILE": 1, "MEMORY": 2}


def _sync_codex_without_reconcile(ns) -> None:
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache, quota_reconcile="defer")
    finally:
        cache.close()


@pytest.mark.parametrize("temp_store", sorted(TEMP_STORE_CODE))
def test_a_stale_cursor_reconciliation_streams_every_shard(
    tmp_path, monkeypatch, temp_store,
):
    """Q11 (901-PA-001 a, spec §5.3a): a reconciliation whose last full pass is
    older than 24 hours sorts nothing. On the hook's path (``defer``) it hands
    the whole-history pass to the worker and still runs its bounded pass, one
    ``idx_qws_physical_group`` shard per dirty window group; inline it runs the
    whole-history pass. A shard used to re-sort its group's whole history,
    because the index stopped at the canonical reset while the shard keeps the
    loader's full ORDER BY. One window group is a week of activity, not a
    bound. Judged under the file AND the in-memory temp store, since moving a
    sort into memory never satisfies I1."""
    import _cctally_core

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    store = importlib.import_module("_cctally_store")
    quota = importlib.import_module("_cctally_quota")
    monkeypatch.setattr(store, "WRITER_TEMP_STORE", temp_store)
    # #787 / #861: the loader's cache reads are query sessions, which apply
    # their own temp store at open; pin it to the selected one as well.
    monkeypatch.setattr(importlib.import_module("_cctally_store_access"),
                        "QUERY_TEMP_STORE", temp_store)
    deferred = []
    monkeypatch.setattr(quota, "_defer_codex_quota_verification",
                        lambda: deferred.append(1) or "throttled")
    provider = tmp_path / "provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    now = dt.datetime.now(dt.timezone.utc)
    _copy_rollout(provider, "rollout-0.jsonl", weekly_percent=40.0,
                  captured_at="2026-07-14T11:02:00Z")
    _sync_codex_without_reconcile(ns)
    ns["reconcile_codex_quota_projection"](now=now)
    # The cursor goes stale twice over: new evidence the ledger owes a bounded
    # pass, and a last full pass older than the 24-hour verification interval.
    for name, percent, captured in (
            ("rollout-a.jsonl", 42.0, "2026-07-14T12:02:00Z"),
            ("rollout-b.jsonl", 43.0, "2026-07-14T12:02:00+00:00"),
            ("rollout-c.jsonl", 44.0, "2026-07-14T13:02:00Z")):
        _copy_rollout(provider, name, weekly_percent=percent,
                      captured_at=captured)
    _sync_codex_without_reconcile(ns)
    stats = sqlite3.connect(_cctally_core.DB_PATH)
    try:
        assert stats.execute(
            "UPDATE quota_projection_ledger_state SET last_full_pass_at=?"
            " WHERE source='codex'",
            ((now - dt.timedelta(hours=25)).isoformat(),)).rowcount == 1
        stats.commit()
    finally:
        stats.close()

    with guard.capture_sql_plans(temp_store=temp_store) as recorder:
        recorder.phase = "stale-cursor-hook"
        ns["reconcile_codex_quota_projection"](now=now, full_pass="defer")
        recorder.phase = "stale-cursor-inline"
        ns["reconcile_codex_quota_projection"](now=now)
    def _consumer_sites(statement):
        # #787 / #861: a statement reader's own frames lead the stack; the
        # consumer is the first frame outside the query-session transport.
        sites = statement.call_sites
        while sites and sites[0].startswith("_cctally_store_access."):
            sites = sites[1:]
        return sites

    loads = [
        statement for statement in recorder.statements
        if _consumer_sites(statement)[:2] == (
            "_cctally_quota._iter_shard_rows",
            "_cctally_quota.load_codex_quota_observations")
        and "_cctally_quota.reconcile_codex_quota_projection"
        in statement.call_sites
    ]
    shards = [s for s in loads if GROUP_SHARD.search(s.sql)]
    whole = [s for s in loads if s.phase == "stale-cursor-inline"
             and not GROUP_SHARD.search(s.sql)]
    assert deferred, "non-vacuity: the verification was due and deferred"
    assert shards and {s.phase for s in shards} == {"stale-cursor-hook"}, (
        "non-vacuity: the hook's bounded pass loaded per-group shards",
        [s.sql for s in loads])
    assert whole, "non-vacuity: the inline whole-history pass ran"
    assert {s.temp_store for s in shards + whole} == {
        TEMP_STORE_CODE[temp_store]}, "judged under the selected temp store"
    problems = [
        (statement.phase, statement.plan, statement.sql)
        for statement in shards + whole
        if any(marker in detail for detail in statement.plan
               for marker in guard.TEMP_MARKERS)
    ]
    assert problems == [], "\n".join(map(repr, problems))
    assert all(any("USING INDEX idx_qws_physical_group" in detail
                   for detail in shard.plan) for shard in shards), (
        [shard.plan for shard in shards])


LONG_SESSION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
LONG_SESSION_MESSAGES = 3000
LATEST_META_SITE = "_lib_conversation_query._session_latest_meta_map"
LATEST_META_INDEXES = (
    "idx_conv_session_latest_cwd", "idx_conv_session_latest_git_branch")


def _long_session_lines(first: int, count: int) -> str:
    """A Claude session whose metadata is sparse: every message carries a cwd,
    and only every 700th carries a git branch."""
    lines = []
    for i in range(first, first + count):
        ts = (dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
              + dt.timedelta(seconds=7 * i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        role = "user" if i % 2 == 0 else "assistant"
        message = {"content": [{"text": f"long session turn {i}",
                                "type": "text"}], "role": role}
        record = {"cwd": f"/synthetic/long/{i // 1000}", "message": message,
                  "sessionId": LONG_SESSION, "timestamp": ts, "type": role,
                  "uuid": f"long-u{i}"}
        if i % 700 == 0:
            record["gitBranch"] = f"branch-{i}"
        if i % 2:
            message.update(id=f"long-m{i}", model="claude-opus-4-8", usage={
                "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                "input_tokens": 1, "output_tokens": 1})
            record.update(parentUuid=f"long-u{i - 1}", requestId=f"long-r{i}")
        lines.append(json.dumps(record) + "\n")
    return "".join(lines)


@pytest.mark.parametrize("temp_store", sorted(TEMP_STORE_CODE))
def test_a_long_lived_session_resolves_its_latest_metadata_without_a_sorter(
    tmp_path, monkeypatch, temp_store,
):
    """Q11 (901-PA-001 b, spec §5.3a): a conversation-sync pass that touches a
    session with thousands of messages resolves its latest cwd and git branch
    with two index-served LIMIT 1 lookups. The window query it replaces sorted
    the touched session's whole history (one session is not a bound), and its
    generated allowlist rule is gone. Judged under both temp stores."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    store = importlib.import_module("_cctally_store")
    monkeypatch.setattr(store, "WRITER_TEMP_STORE", temp_store)
    ns["CONFIG_PATH"].write_text('{"conversation":{"retention_days":0}}\n')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    transcript = (tmp_path / "data" / ".claude" / "projects" / "-g1-long"
                  / f"{LONG_SESSION}.jsonl")
    transcript.parent.mkdir(parents=True)
    transcript.write_text(_long_session_lines(0, LONG_SESSION_MESSAGES))
    conn = ns["open_conversations_db"]()
    try:
        ns["sync_claude_conversations"](conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE session_id=?",
            (LONG_SESSION,)).fetchone()[0] == LONG_SESSION_MESSAGES, (
            "non-vacuity: the session is long-lived")
    finally:
        conn.close()
    with transcript.open("a") as fh:
        fh.write(_long_session_lines(LONG_SESSION_MESSAGES, 20))
    dashboard = importlib.import_module("_cctally_dashboard")
    with guard.capture_sql_plans(temp_store=temp_store) as recorder:
        recorder.phase = "conversation-sync-long-session"
        assert dashboard._conversation_sync_pass() == "ok"
    lookups = [s for s in recorder.statements
               if LATEST_META_SITE in s.call_sites
               and "FROM conversation_messages" in s.sql]
    assert lookups, "non-vacuity: the pass resolved the touched session"
    assert {s.temp_store for s in lookups} == {TEMP_STORE_CODE[temp_store]}
    problems = [
        (statement.plan, statement.sql) for statement in lookups
        if any(marker in detail for detail in statement.plan
               for marker in guard.TEMP_MARKERS)
    ]
    assert problems == [], "\n".join(map(repr, problems))
    used = {index for s in lookups for detail in s.plan
            for index in LATEST_META_INDEXES if index in detail}
    assert used == set(LATEST_META_INDEXES), [s.plan for s in lookups]
    assert all(s.sql.endswith("LIMIT 1") for s in lookups), [
        s.sql for s in lookups]


def _probe_history_sort(conn: sqlite3.Connection) -> None:
    conn.execute("SELECT a FROM t ORDER BY b").fetchall()


def _probe_cursor_sort(conn: sqlite3.Connection) -> None:
    conn.cursor().execute("SELECT DISTINCT b FROM t").fetchall()


def test_the_classifier_flags_a_sort_and_honours_both_rule_lists(tmp_path):
    """Non-vacuity of the classifier itself, on a statement this module owns."""
    path = tmp_path / "probe.db"
    seed = sqlite3.connect(path)
    seed.execute("CREATE TABLE t(a, b)")
    seed.commit()
    seed.close()
    here = pathlib.Path(__file__).resolve().parent
    with guard.capture_sql_plans(roots=(here,)) as recorder:
        conn = sqlite3.connect(path)
        try:
            _probe_history_sort(conn)
            _probe_cursor_sort(conn)
        finally:
            conn.close()
    unexplained, stale = guard.classify(
        recorder.statements, allowlist=(), pending=())
    assert {finding.detail for finding in unexplained} == {
        "USE TEMP B-TREE FOR ORDER BY", "USE TEMP B-TREE FOR DISTINCT"}
    assert stale == []
    sort_rule = guard.TempStructureRule(
        rule_id="probe-sort",
        call_site="test_901_sql_plan_guard._probe_history_sort",
        sql_pattern=r"ORDER BY b$", detail_pattern=r"FOR ORDER BY",
        reason="probe")
    unexplained, stale = guard.classify(
        recorder.statements, allowlist=(sort_rule,), pending=())
    assert [finding.detail for finding in unexplained] == [
        "USE TEMP B-TREE FOR DISTINCT"]
    never = guard.TempStructureRule(
        rule_id="never-matches", call_site="nowhere.nothing",
        sql_pattern=r".", detail_pattern=r".", reason="probe")
    _unexplained, stale = guard.classify(
        recorder.statements, allowlist=(sort_rule,), pending=(never,))
    assert stale == ["never-matches"]


def _probe_partial_order_sort(conn: sqlite3.Connection) -> None:
    conn.execute("SELECT a FROM t INDEXED BY t_b ORDER BY b, a").fetchall()


def test_the_classifier_flags_a_partial_order_sorter(tmp_path):
    """Amendment 1c: a tie-run sorter ("USE TEMP B-TREE FOR LAST n TERMS OF
    ORDER BY") is a temp structure like any other. An index that satisfies
    only a prefix of the ORDER BY still sorts every tie run, and a tie run has
    no history-independent bound."""
    path = tmp_path / "probe.db"
    seed = sqlite3.connect(path)
    seed.execute("CREATE TABLE t(a, b)")
    seed.execute("CREATE INDEX t_b ON t(b)")
    seed.commit()
    seed.close()
    here = pathlib.Path(__file__).resolve().parent
    with guard.capture_sql_plans(roots=(here,)) as recorder:
        conn = sqlite3.connect(path)
        try:
            _probe_partial_order_sort(conn)
        finally:
            conn.close()
    unexplained, _stale = guard.classify(
        recorder.statements, allowlist=(), pending=())
    details = [finding.detail for finding in unexplained]
    assert len(details) == 1, details
    assert re.fullmatch(
        r"USE TEMP B-TREE FOR (LAST (TERM|\d+ TERMS)|RIGHT PART) OF ORDER BY",
        details[0]), details


CYCLE_ROOT_A, CYCLE_ROOT_B, CYCLE_ROOT_C = ("1" * 32, "2" * 32, "3" * 32)
CYCLE_ACCOUNTS = (None, "a" * 32, "b" * 32, "unattributed")


def _seed_weekly_blocks(conn: sqlite3.Connection) -> None:
    """Weekly blocks on three roots: accounts, orphaned and live rows, and
    rows tied on one reset second in several spellings."""
    rows = []
    for root in (CYCLE_ROOT_A, CYCLE_ROOT_B, CYCLE_ROOT_C):
        for account in CYCLE_ACCOUNTS[1:]:
            for week, reset in enumerate((
                    "2026-07-21T12:00:00Z", "2026-07-21T14:00:00+02:00",
                    "2026-07-21T12:00:00.250Z", "2026-07-14T12:00:00Z",
                    "2026-07-07T12:00:00Z")):
                for slot in ("primary", "secondary"):
                    orphaned = "2026-07-15T00:00:00Z" if week % 2 else None
                    rows.append((root, slot, reset, orphaned, account,
                                 float(week)))
    conn.executemany(
        "INSERT INTO quota_window_blocks (source, source_root_key,"
        " logical_limit_key, observed_slot, window_minutes, limit_id,"
        " limit_name, resets_at_utc, nominal_start_at_utc,"
        " first_observed_at_utc, last_observed_at_utc, first_percent,"
        " current_percent, last_source_path, last_line_offset, generation,"
        " orphaned_at, account_key)"
        " VALUES ('codex',?,'codex',?,10080,'codex',NULL,?,"
        " '2026-06-30T12:00:00Z','2026-06-30T12:00:00Z',"
        " '2026-06-30T12:00:00Z',1.0,?,'/p.jsonl',1,'g',?,?)",
        [(root, slot, reset, percent, orphaned, account)
         for root, slot, reset, orphaned, account, percent in rows])
    conn.commit()


def test_both_codex_cycle_ordering_branches_stream_without_a_sorter(
    tmp_path, monkeypatch,
):
    """Amendment 1c: ``_load_codex_cycles`` orders by one of two explicit tie
    orders, chosen by the NORMALIZED root count, each pinned to its own index.
    G1 drives both branches across root, account and orphan variants: every
    read uses its designated index and builds no temp structure at all."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    conn = ns["open_db"]()
    try:
        _seed_weekly_blocks(conn)
    finally:
        conn.close()
    mh = importlib.import_module("_cctally_milestone_history")
    variants = []
    with guard.capture_sql_plans() as recorder:
        conn = sqlite3.connect(_cctally_core.DB_PATH)
        conn.row_factory = sqlite3.Row
        try:
            for roots in ((CYCLE_ROOT_A,), (CYCLE_ROOT_B, "", CYCLE_ROOT_B),
                          (CYCLE_ROOT_A, CYCLE_ROOT_B),
                          (CYCLE_ROOT_C, CYCLE_ROOT_A, CYCLE_ROOT_B)):
                for account in CYCLE_ACCOUNTS:
                    for orphaned in (False, True):
                        recorder.phase = repr((roots, account, orphaned))
                        assert mh._load_codex_cycles(
                            conn, roots, include_orphaned=orphaned,
                            account_key=account, now_utc=NOW) is not None
                        single = len({root for root in roots if root}) == 1
                        variants.append((recorder.phase, single))
        finally:
            conn.close()
    reads = {
        statement.phase: statement for statement in recorder.statements
        if "_cctally_milestone_history._load_codex_cycles"
        in statement.call_sites and "FROM quota_window_blocks" in statement.sql
    }
    assert len(reads) == len(variants) == 32, sorted(reads)
    problems = []
    for phase, single in variants:
        statement = reads[phase]
        index = ("idx_quota_blocks_weekly_single_root_order" if single
                 else "idx_quota_blocks_weekly_reset_order")
        if f"INDEXED BY {index} " not in statement.sql or not any(
                index in detail for detail in statement.plan):
            problems.append((phase, "not on its designated index",
                             statement.sql, statement.plan))
    unexplained, _stale = guard.classify(
        list(reads.values()), allowlist=guard.ALLOWLIST, pending=())
    if unexplained:
        problems.append(guard.format_findings(unexplained))
    assert problems == [], "\n".join(map(repr, problems))


def test_capture_refuses_a_custom_connection_factory(tmp_path):
    """A factory the recorder cannot sit beneath is refused; a Connection
    subclass (a #787 query session's class) keeps its own overrides and its
    statements are still recorded."""
    with guard.capture_sql_plans():
        with pytest.raises(AssertionError, match="factory"):
            sqlite3.connect(tmp_path / "x.db", factory=lambda *a, **k: None)

    seen = []

    class Refusing(sqlite3.Connection):
        def execute(self, sql, *args):
            seen.append(sql)
            return super().execute(sql, *args)

    here = pathlib.Path(__file__).resolve().parent
    with guard.capture_sql_plans(roots=(here,)) as recorder:
        conn = sqlite3.connect(tmp_path / "y.db", factory=Refusing)
        try:
            assert isinstance(conn, Refusing)
            conn.execute("CREATE TABLE t (a)")
            conn.execute("SELECT a FROM t WHERE a = 1").fetchall()
        finally:
            conn.close()
    assert "SELECT a FROM t WHERE a = 1" in seen
    assert any("SELECT a FROM t" in s.sql for s in recorder.statements)


def test_no_pending_rule_remains():
    """Part A's work list is closed: every W1-W3 temp structure is gone.

    A new history-sized temp structure is an I1 violation to fix, not a rule to
    add here; a bounded one goes in ``ALLOWLIST`` with its bound.
    """
    assert guard.PENDING == ()


@pytest.mark.parametrize("temp_store", sorted(TEMP_STORE_CODE))
def test_historical_quota_natural_key_lookup_uses_its_complete_unique_index(
        quota_heal_env, monkeypatch, temp_store):
    """#968 AC7: capture the actual walk's lookup after journal restoration.

    A lookup missing its path predicate, a sorter, an automatic index, or a
    table scan must fail here. The production heal fixture supplies multiple files,
    two quota slots and multiple observations; no substitute SQL is explained.
    Since #970 F1 the lookup is ``_codex_retained_quota_readings``: the
    retained-reading dedup reads the reading-key columns too, so the seek on the
    natural UNIQUE index is no longer covering, and covering is not required.
    """
    from test_codex_publication_barrier import _seed_production_heal, _sync

    ns, provider, day, _spawned = quota_heal_env
    control, _ = _seed_production_heal(ns, provider, day, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    assert cache.run_codex_history_provenance_drain(
        wait_for_requests=False).outcome == "settled"
    store = importlib.import_module("_cctally_store")
    monkeypatch.setattr(store, "WRITER_TEMP_STORE", temp_store)
    with guard.capture_sql_plans(temp_store=temp_store) as recorder:
        recorder.phase = "historical-quota-heal"
        stats = _sync(ns, quota_reconcile="defer")
    assert stats.files_processed >= 3
    reads = [s for s in recorder.statements
             if s.call_sites
             and s.call_sites[0] == "_cctally_cache._codex_retained_quota_readings"
             and "FROM quota_window_snapshots " in s.sql]
    # One natural-index range seek per historical identity; not covering since
    # #970 F1 (the retained-reading dedup reads the reading-key columns).
    assert len(reads) == 3
    assert len(control["quota"]) == 4
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT COUNT(*) FROM quota_window_snapshots").fetchone()[0] == 4
        indexes = [row for row in conn.execute("PRAGMA index_list(quota_window_snapshots)")
                   if row[2]]
        natural_indexes = {row[1] for row in indexes if [col[2] for col in conn.execute(
            f"PRAGMA index_info({row[1]})")] == [
                "source", "source_path", "line_offset", "logical_limit_key"]}
    finally:
        conn.close()
    assert natural_indexes
    plan_shape = re.compile(
        r"^SEARCH quota_window_snapshots USING (COVERING )?INDEX (?:"
        + "|".join(re.escape(index) for index in sorted(natural_indexes))
        + r") \(source=\? AND source_path=\?\)$")
    for statement in reads:
        assert statement.sql == (
            "SELECT line_offset, logical_limit_key, captured_at_utc, "
            "observed_slot, window_minutes, used_percent, resets_at_utc "
            "FROM quota_window_snapshots "
            "WHERE source='codex' AND source_path=?")
        assert statement.temp_store == TEMP_STORE_CODE[temp_store]
        assert len(statement.plan) == 1
        assert plan_shape.fullmatch(statement.plan[0]), statement.plan[0]
    assert guard.classify(reads, allowlist=(), pending=()) == ([], [])
    print(json.dumps({"tempStore": temp_store, "population": len(control["quota"]),
                      "actualLookups": len(reads), "sql": reads[0].sql,
                      "plans": sorted({detail for s in reads for detail in s.plan})}))


#: #1018 twin spec 5.2: the current-week confirming-reading selector.
WEEKLY_READING_SITE = "_cctally_oauth_samples.latest_weekly_reading_at"
WEEKLY_READING_INDEX = "idx_claude_weekly_observation_index_freshness"


def _seed_weekly_reading_history(conn, history: int) -> None:
    """One eligible confirmation of the displayed value, behind ``history``
    newer ineligible rows of the same account, window and value (a held or
    post-reset suffix) and ``history`` rows each of unrelated history: other
    values in the window, other windows, another account, and eligible rows
    of the displayed value captured after now."""
    reset = "2026-09-14T05:00:00Z"
    base = dt.datetime(2026, 9, 10, tzinfo=dt.timezone.utc)

    def at(seconds: float) -> str:
        return (base + dt.timedelta(seconds=seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")

    rows = [("confirm", "acct-a", at(0), 51.0, reset, 1, 1)]
    for i in range(history):
        rows += [
            (f"held-{i}", "acct-a", at(1 + i), 51.0, reset, 1, 0),
            (f"value-{i}", "acct-a", at(1 + i), 52.0 + i, reset, 1, 1),
            (f"window-{i}", "acct-a", at(1 + i), 51.0,
             f"2026-08-{1 + i % 28:02d}T05:00:00Z", 1, 1),
            (f"account-{i}", f"acct-{i}", at(1 + i), 51.0, reset, 1, 1),
            (f"future-{i}", "acct-a", at(86_400 + i), 51.0, reset, 1, 1),
        ]
    conn.executemany(
        "INSERT INTO claude_weekly_observation_index (observation_id,"
        " account_key, captured_at_utc, weekly_percent, weekly_resets_at_utc,"
        " weekly_reading_genuine, weekly_freshness_eligible)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()


def test_the_weekly_reading_selector_reads_a_bounded_index_range(
    tmp_path, monkeypatch,
):
    """#1018 twin spec 8.6 (failure: the per-tick confirmation lookup scans
    or sorts the account's history, so every idle tick costs history-sized
    work). The production selector runs on its partial index with no temp
    structure, and the VM steps it takes do not grow with an ineligible
    suffix or with unrelated history."""
    ns = load_script()
    samples = importlib.import_module("_cctally_oauth_samples")
    scope = samples.WeeklyReadingScope(
        account_key="acct-a", weekly_resets_at_utc="2026-09-14T05:00:00Z",
        weekly_percent=51.0, lower_bound_utc="2026-09-07T05:00:00Z",
        upper_bound_utc="2026-09-14T05:00:00Z")
    now = dt.datetime(2026, 9, 10, 12, tzinfo=dt.timezone.utc)
    steps = {}
    for history in (10, 2000):
        redirect_paths(ns, monkeypatch, tmp_path / f"data-{history}")
        conn = ns["open_db"]()
        try:
            _seed_weekly_reading_history(conn, history)
        finally:
            conn.close()
        with guard.capture_sql_plans() as recorder:
            recorder.phase = f"selector-{history}"
            conn = ns["open_db"]()
            try:
                counter = [0]

                def tick(counter=counter):
                    counter[0] += 1
                    return 0

                conn.set_progress_handler(tick, 1)
                got = samples.latest_weekly_reading_at(conn, scope, now)
                conn.set_progress_handler(None, 0)
            finally:
                conn.close()
        assert got == dt.datetime(2026, 9, 10, tzinfo=dt.timezone.utc)
        lookups = [s for s in recorder.statements
                   if WEEKLY_READING_SITE in s.call_sites]
        assert lookups, "non-vacuity: the selector ran"
        for statement in lookups:
            assert any(WEEKLY_READING_INDEX in detail
                       for detail in statement.plan), statement.plan
            assert not any(marker in detail for detail in statement.plan
                           for marker in guard.TEMP_MARKERS), statement.plan
        steps[history] = counter[0]
    assert steps[2000] <= steps[10] + 8, (steps, [s.plan for s in lookups])


#: (phase, the builder frame that must be on the selector's stack). Matched
#: SEPARATELY per phase: one entry naming both would pass on either alone, and
#: a missing idle refresh is exactly the failure (spec 8.6).
WEEKLY_READING_PHASES = (
    ("dashboard-full-cold", "_cctally_tui._tui_build_current_week"),
    ("dashboard-idle", "_cctally_tui._tui_build_idle_snapshot"),
)


def test_the_weekly_reading_selector_runs_on_full_and_idle_ticks(
    tmp_path, monkeypatch,
):
    """#1018 twin spec 8.6 (failure: the idle tick never re-runs the
    confirming-reading lookup, so a flat stream freezes the published
    freshness; or either tick's lookup leaves its partial index or sorts).
    The G1 lifecycle above carries no Claude reading, so this one seeds a
    resolvable confirmation scope and judges only the selector's own plan."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _lib_snapshot_cache as sc
    sc.reset_dispatch_state()
    try:
        _record_claude_reading(ns, monkeypatch)
        with guard.capture_sql_plans() as recorder:
            for offset, (phase, _builder) in enumerate(WEEKLY_READING_PHASES):
                recorder.phase = phase
                snap = ns["_tui_build_snapshot"](
                    now_utc=NOW + dt.timedelta(seconds=15 * offset),
                    skip_sync=True, precompute_envelope=True,
                    runtime_bind="127.0.0.1")
                assert snap.current_week is not None
                assert snap.current_week.weekly_reading_scope is not None
    finally:
        sc.reset_dispatch_state()
    # #787 / #861: the build reads stats through per-statement query
    # sessions, so the session's own admission probe also runs beneath the
    # selector's frame; only the selector's statement is judged here.
    selector_sql = guard.normalize_sql(
        sys.modules["_cctally_oauth_samples"]._LATEST_WEEKLY_READING)
    for phase, builder in WEEKLY_READING_PHASES:
        lookups = [s for s in recorder.statements
                   if s.phase == phase and WEEKLY_READING_SITE in s.call_sites
                   and builder in s.call_sites and s.sql == selector_sql]
        assert lookups, f"the selector never ran under {builder} in {phase}"
        for statement in lookups:
            assert any(WEEKLY_READING_INDEX in detail
                       for detail in statement.plan), statement.plan
            assert not any(marker in detail for detail in statement.plan
                           for marker in guard.TEMP_MARKERS), statement.plan


# ── #1216 §5.3 / §5.4: the doctor's credited weeks and windowed pricing ──────


def _seed_credited_weeks(conn, weeks: int) -> None:
    conn.executemany(
        "INSERT INTO week_reset_events (detected_at_utc, old_week_end_at,"
        " new_week_end_at, effective_reset_at_utc) VALUES (?, ?, ?, ?)",
        [("2026-08-01T00:00:00Z", f"old-{w}", f"2026-08-{1 + w % 28:02d}"
          f"T{w % 24:02d}:00:00Z#{w}", "2026-08-01T00:00:00Z")
         for w in range(weeks)])
    conn.executemany(
        "INSERT INTO weekly_usage_snapshots (captured_at_utc,"
        " week_start_date, week_end_date, week_end_at, weekly_percent,"
        " payload_json) VALUES (?, ?, '2026-08-08', ?, ?, '{}')",
        [(f"2026-08-0{1 + n}T00:00:00Z", f"ws-{w}",
          f"2026-08-{1 + w % 28:02d}T{w % 24:02d}:00:00Z#{w}", float(n))
         for w in range(weeks) for n in range(3)])
    conn.commit()


@pytest.mark.parametrize("weeks", [3, 501])
def test_credited_weeks_read_one_snapshot_pass_per_chunk(
    tmp_path, monkeypatch, weeks,
):
    """#1216 §5.3 (failure: one snapshot-table scan per past-effective reset
    event on every doctor gather, because no index leads with
    `week_end_at`). The streamed lookup makes one pass per nonempty chunk of
    500 weeks, runs no per-event lookup and builds no sort."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    doctor = importlib.import_module("_cctally_doctor")
    conn = ns["open_db"]()
    try:
        _seed_credited_weeks(conn, weeks)
    finally:
        conn.close()
    with guard.capture_sql_plans() as recorder:
        conn = ns["open_db"]()
        try:
            rows = conn.execute(
                "SELECT id, new_week_end_at, effective_reset_at_utc"
                " FROM week_reset_events").fetchall()
            out: list = []
            doctor._collect_credited_weeks(conn, rows, out)
        finally:
            conn.close()
    assert len(out) == weeks
    lookups = [s for s in recorder.statements
               if "FROM weekly_usage_snapshots" in s.sql]
    assert len(lookups) == (weeks + 499) // 500, [s.sql for s in lookups]
    for statement in lookups:
        assert "week_end_at IN (" in statement.sql, statement.sql
        assert not guard.explain_failed(statement), statement.plan
        assert not any(marker in detail for detail in statement.plan
                       for marker in guard.TEMP_MARKERS), statement.plan


def test_the_windowed_pricing_scan_does_not_grow_with_history(
    tmp_path, monkeypatch,
):
    """#1216 §5.4 (failure: doctor's 30-day pricing scan reads every row of
    the covering index, so each refresh costs history-sized work). With the
    window's population fixed, the windowed statement's VM steps do not
    grow with the history before the window."""
    ns = load_script()
    pricing = importlib.import_module("_cctally_pricing_check")
    steps = {}
    for history in (10, 4000):
        redirect_paths(ns, monkeypatch, tmp_path / f"data-{history}")
        conn = ns["open_cache_db"]()
        try:
            conn.executemany(
                "INSERT INTO session_entries (source_path, line_offset,"
                " timestamp_utc, model, input_tokens) VALUES (?, ?, ?, ?, 1)",
                [("/p/recent.jsonl", i, "2026-09-09T00:00:00Z",
                  ("model-a", "model-b")[i % 2]) for i in range(20)]
                + [("/p/old.jsonl", i, "2025-01-01T00:00:00Z",
                    ("model-a", "model-b")[i % 2]) for i in range(history)])
            conn.commit()
            counter = [0]

            def tick(counter=counter):
                counter[0] += 1
                return 0

            conn.set_progress_handler(tick, 1)
            rows = conn.execute(pricing._WINDOWED_CLAUDE_MODELS_SQL,
                                ("2026-09-01T00:00:00Z",)).fetchall()
            conn.set_progress_handler(None, 0)
        finally:
            conn.close()
        assert rows == [("model-a", 10, 10), ("model-b", 10, 10)]
        steps[history] = counter[0]
    assert steps[4000] <= steps[10] + 8, steps
