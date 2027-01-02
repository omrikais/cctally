"""End-to-end contracts for the canonical nested Codex quota CLI."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import load_script, redirect_paths


UTC = dt.timezone.utc
REPO = Path(__file__).resolve().parents[1]
BIN = REPO / "bin" / "cctally"
RESET = "2026-07-15T15:00:00Z"


def _iso(hour: int, minute: int = 0) -> str:
    return dt.datetime(2026, 7, 15, hour, minute, tzinfo=UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _seed_quota(conn: sqlite3.Connection, *, root_key: str, source_path: str,
                captures: list[tuple[str, int, float]],
                limit_key: str = "limit-primary", slot: str = "primary",
                window_minutes: int = 330, reset_at: str = RESET) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO codex_source_roots
           (source_root_key, canonical_root_path, first_seen_utc, last_seen_utc)
           VALUES (?, ?, ?, ?)""",
        (root_key, f"/codex/{root_key}", _iso(9), _iso(12)),
    )
    conn.executemany(
        """INSERT INTO quota_window_snapshots
           (source, source_root_key, source_path, line_offset,
            captured_at_utc, observed_slot, logical_limit_key, limit_id,
            limit_name, window_minutes, used_percent, resets_at_utc,
            plan_type, individual_limit_json, reached_type)
           VALUES ('codex', ?, ?, ?, ?, ?, ?, 'native-primary', 'Primary',
                   ?, ?, ?, 'pro', NULL, NULL)""",
        [
            (root_key, source_path, offset, captured, slot, limit_key,
             window_minutes, used_percent, reset_at)
            for captured, offset, used_percent in captures
        ],
    )


@pytest.fixture
def quota_home(tmp_path, monkeypatch):
    """Seed two same-looking roots plus current/future physical captures."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    try:
        _seed_quota(
            cache, root_key="root-a", source_path="/codex/root-a/rollout.jsonl",
            captures=[(_iso(9), 10, 10.0), (_iso(10), 20, 12.4), (_iso(11), 30, 16.1)],
        )
        _seed_quota(
            cache, root_key="root-b", source_path="/codex/root-b/rollout.jsonl",
            captures=[(_iso(9), 10, 10.0), (_iso(10), 20, 12.4)],
        )
        # A second logical window makes exact (not prefix) selector behavior
        # observable without ever combining independent percentages.
        _seed_quota(
            cache, root_key="root-a", source_path="/codex/root-a/rollout.jsonl",
            captures=[(_iso(9), 40, 40.0), (_iso(10), 50, 41.0)],
            limit_key="limit-secondary", slot="secondary", window_minutes=60,
        )
        cache.executemany(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key)
               VALUES (?, ?, ?, 'session', 'gpt-5', ?, ?, ?, ?, ?, ?)""",
            [
                ("/codex/root-a/rollout.jsonl", 20, _iso(10), 1000, 0, 100, 0, 1100, "root-a"),
                ("/codex/root-a/rollout.jsonl", 30, _iso(11), 2000, 0, 200, 0, 2200, "root-a"),
            ],
        )
        cache.commit()
    finally:
        cache.close()
    config = tmp_path / ".local" / "share" / "cctally" / "config.json"
    config.write_text(json.dumps({"display": {"tz": "America/New_York"}}))
    return tmp_path


def _run(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(home),
        "TZ": "Etc/UTC",
        "PATH": "/usr/bin:/bin",
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF": "1",
        "CCTALLY_DISABLE_UPDATE_CHECK": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
    }
    return subprocess.run(
        [sys.executable, str(BIN), "codex", "quota", *args],
        text=True, capture_output=True, env=env,
    )


def _json(home: Path, *args: str) -> dict:
    result = _run(home, *args, "--json")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _run_percent_breakdown(
    home: Path, source: str, *args: str,
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(BIN)]
    if source == "codex":
        command.extend(("codex", "percent-breakdown"))
    else:
        command.append("percent-breakdown")
    env = {
        "HOME": str(home),
        "TZ": "Etc/UTC",
        "PATH": "/usr/bin:/bin",
        "NO_COLOR": "1",
        "CCTALLY_AS_OF": _iso(12),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF": "1",
        "CCTALLY_DISABLE_UPDATE_CHECK": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
    }
    return subprocess.run(command + list(args), text=True, capture_output=True, env=env)


@pytest.fixture
def percent_breakdown_home(tmp_path, monkeypatch):
    """Seed one native 7-day cycle plus its correlated five-hour evidence."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    try:
        _seed_quota(
            cache,
            root_key="root-weekly",
            source_path="/codex/root-weekly/weekly.jsonl",
            captures=[(_iso(9), 10, 10.0), (_iso(10), 20, 12.4), (_iso(11), 30, 16.1)],
            limit_key="limit-weekly",
            slot="primary",
            window_minutes=10_080,
        )
        # The provider's reset timestamp can jitter by seconds across captures
        # of one physical cycle.  The current-cycle convenience command must
        # follow the latest fresh baseline (as the dashboard hero does), not
        # treat every still-future jitter block as a separate active cycle.
        _seed_quota(
            cache,
            root_key="root-weekly",
            source_path="/codex/root-weekly/weekly-jitter.jsonl",
            captures=[(_iso(8), 5, 9.0), (_iso(9, 30), 15, 10.0)],
            limit_key="limit-weekly",
            slot="primary",
            window_minutes=10_080,
            reset_at="2026-07-15T15:00:01Z",
        )
        _seed_quota(
            cache,
            root_key="root-weekly",
            source_path="/codex/root-weekly/five-hour.jsonl",
            captures=[(_iso(9), 110, 20.0), (_iso(10), 120, 25.0), (_iso(11), 130, 30.0)],
            limit_key="limit-five-hour",
            slot="primary",
            window_minutes=300,
        )
        _seed_quota(
            cache,
            root_key="root-inactive",
            source_path="/codex/root-inactive/weekly.jsonl",
            captures=[(_iso(9), 10, 5.0), (_iso(10), 20, 6.0)],
            limit_key="limit-inactive",
            slot="primary",
            window_minutes=10_080,
            reset_at=_iso(11, 30),
        )
        cache.executemany(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key)
               VALUES (?, ?, ?, 'session', 'gpt-5', ?, ?, ?, ?, ?, ?)""",
            [
                ("/codex/root-weekly/weekly.jsonl", 20, _iso(10),
                 1000, 0, 100, 0, 1100, "root-weekly"),
                ("/codex/root-weekly/weekly.jsonl", 30, _iso(11),
                 2000, 0, 200, 0, 2200, "root-weekly"),
            ],
        )
        cache.commit()
    finally:
        cache.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC),
    )
    config = tmp_path / ".local" / "share" / "cctally" / "config.json"
    config.write_text(json.dumps({"display": {"tz": "utc"}}))
    return tmp_path


def test_codex_percent_breakdown_auto_selects_the_only_active_weekly_identity(
    percent_breakdown_home,
):
    result = _run_percent_breakdown(
        percent_breakdown_home, "codex", "--speed", "standard", "--json",
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["identity"]["sourceRootKey"] == "root-weekly"
    assert payload["identity"]["logicalLimitKey"] == "limit-weekly"


def test_all_five_canonical_nested_leaves_parse_and_stamp_json(quota_home):
    commands = {
        "history": ("--no-sync", "--since", "2026-07-15"),
        "statusline": ("--no-sync", "--as-of", _iso(12)),
        "forecast": ("--no-sync", "--as-of", _iso(12)),
        "blocks": ("--no-sync", "--since", "2026-07-15"),
        "breakdown": (
            "--no-sync", "--root-key", "root-a", "--limit-key", "limit-primary",
            "--reset-at", "2026-07-15T15:00:00+00:00", "--speed", "standard",
        ),
    }
    for command, flags in commands.items():
        payload = _json(quota_home, command, *flags)
        assert list(payload)[0] == "schemaVersion"
        assert payload["schemaVersion"] == (2 if command == "breakdown" else 1)
        assert payload["source"] == "codex"
        assert payload["freshnessSource"] == "local-rollout"


def test_statusline_future_semantics_distinguish_prior_and_clock_skew(quota_home):
    cache_path = quota_home / ".local" / "share" / "cctally" / "cache.db"
    with sqlite3.connect(cache_path) as cache:
        _seed_quota(
            cache, root_key="prior-future", source_path="/codex/prior-future/rollout.jsonl",
            captures=[(_iso(11), 10, 20.0), (_iso(12, 10), 20, 25.0)],
        )
        _seed_quota(
            cache, root_key="skew-only", source_path="/codex/skew-only/rollout.jsonl",
            captures=[(_iso(12, 5), 10, 30.0)],
        )
        cache.commit()

    prior = _json(
        quota_home, "statusline", "--no-sync", "--root-key", "prior-future",
        "--as-of", _iso(12),
    )["windows"][0]
    assert prior["freshness"]["state"] == "future"
    assert prior["status"] == "future"
    assert prior["current"]["usedPercent"] == 20.0
    prior_text = _run(
        quota_home, "statusline", "--no-sync", "--root-key", "prior-future",
        "--as-of", _iso(12),
    )
    assert "20.0%" in prior_text.stdout and "FUTURE DATA" in prior_text.stdout

    skew = _json(
        quota_home, "statusline", "--no-sync", "--root-key", "skew-only",
        "--as-of", _iso(12),
    )["windows"][0]
    assert skew["freshness"]["state"] == "fresh"
    assert skew["status"] == "unavailable"
    assert skew["current"] is None
    skew_text = _run(
        quota_home, "statusline", "--no-sync", "--root-key", "skew-only",
        "--as-of", _iso(12),
    )
    assert "unavailable" in skew_text.stdout
    assert "FUTURE DATA" not in skew_text.stdout


def test_timezone_ranges_are_non_vacuous_and_until_is_exclusive(quota_home):
    cache_path = quota_home / ".local" / "share" / "cctally" / "cache.db"
    with sqlite3.connect(cache_path) as cache:
        _seed_quota(
            cache, root_key="boundary-root", source_path="/codex/boundary/rollout.jsonl",
            limit_key="limit-boundary", captures=[
                ("2026-07-15T03:59:00Z", 10, 1.0),
                ("2026-07-15T04:00:00Z", 20, 2.0),
                ("2026-07-16T03:59:00Z", 30, 3.0),
                ("2026-07-16T04:00:00Z", 40, 4.0),
            ],
        )
        cache.commit()

    flags = (
        "history", "--no-sync", "--root-key", "boundary-root",
        "--limit-key", "limit-boundary", "--since", "2026-07-15",
        "--until", "2026-07-16",
    )
    ny = _json(quota_home, *flags)["windows"][0]["observations"]
    assert [row["capturedAt"] for row in ny] == [
        "2026-07-15T04:00:00Z", "2026-07-16T03:59:00Z",
    ]

    config = quota_home / ".local" / "share" / "cctally" / "config.json"
    config.write_text(json.dumps({"display": {"tz": "utc"}}))
    utc = _json(quota_home, *flags)["windows"][0]["observations"]
    assert [row["capturedAt"] for row in utc] == [
        "2026-07-15T03:59:00Z", "2026-07-15T04:00:00Z",
    ]


def test_fixture_harness_asserts_expected_exit_statuses():
    harness = (REPO / "bin" / "cctally-codex-quota-test").read_text()
    assert "expected_exit" in harness
    assert "actual_exit" in harness
    assert "golden-$leaf-$mode.exit" in harness


# ── #1108 T9: quota presentation while a relocated root's debt is pending ──

RELOCATED_AS_OF = "2026-07-14T12:30:00Z"
def _relocated_quota_store(tmp_path, monkeypatch):
    """The #1108 relocation store, with the corpus's long window made weekly."""
    from test_source_aware_cli import CODEX_CORPUS, _relocated_codex_store

    corpus = (CODEX_CORPUS / "modern-full.jsonl").read_text(encoding="utf-8")
    assert '"window_minutes":10020' in corpus
    return _relocated_codex_store(
        tmp_path, monkeypatch, as_of=RELOCATED_AS_OF,
        corpus=corpus.replace('"window_minutes":10020', '"window_minutes":10080'),
    )


def _main_out(ns, capsys, *argv: str) -> tuple[int, str]:
    code = ns["main"](list(argv))
    return code, capsys.readouterr().out


@pytest.mark.parametrize("argv", [("codex", "quota", "history", "--json")])
def test_relocated_codex_root_counts_once_in_quota_presentation(
    tmp_path, monkeypatch, capsys, argv,
):
    """#1108 T9 (D4): quota presentation reads the configured roots first.

    Failure it detects: while a relocated root's identities wait for the
    prune drain, `codex quota history` listed every quota window twice (once
    per root key) and the default `codex percent-breakdown` found two fresh
    weekly cycles and exited 2 as ambiguous, until the drain ran.
    """
    ns, old_key, new_key, drain = _relocated_quota_store(tmp_path, monkeypatch)

    pending_code, pending = _main_out(ns, capsys, *argv)
    drain()
    drained_code, drained = _main_out(ns, capsys, *argv)

    assert drained_code == 0
    assert new_key in drained and old_key not in drained, (
        f"non-vacuity: the drained oracle does not name the current root: {drained!r}")
    assert (pending_code, pending) == (drained_code, drained)


def _seed_codex_root_accounts(ns, *, old_key: str, new_key: str) -> dict[str, str]:
    """Two real Codex accounts, each owning one root's quota windows."""
    import _cctally_journal as jr
    import _lib_accounts
    import _lib_journal as lj

    keys = {}
    for label, root in (("carol", old_key), ("dave", new_key)):
        natural = f"acct-{label}\x00{label}@x.com"
        keys[label] = _lib_accounts.account_key("codex", natural)
        jr.append_record(lj.make_account_observe(
            at="2026-07-01T00:00:00Z", account_key=keys[label], provider="codex",
            natural_id=natural, email=f"{label}@x.com", plan_type="plus",
            label=label, label_source="auto"))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    conn = ns["open_cache_db"]()
    try:
        for label, root in (("carol", old_key), ("dave", new_key)):
            conn.execute(
                "UPDATE quota_window_snapshots SET account_key = ? "
                "WHERE source_root_key = ?", (keys[label], root))
        conn.commit()
    finally:
        conn.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime.fromisoformat(RELOCATED_AS_OF.replace("Z", "+00:00")))
    return keys


@pytest.mark.parametrize("label", ["carol"])
def test_percent_breakdown_account_selects_that_account_s_cycle(
    tmp_path, monkeypatch, capsys, label,
):
    """#1108 F4: `codex percent-breakdown --account` scopes the cycle.

    Failure it detects: the flag was parsed and ignored, so current-root-first
    narrowing rendered the CURRENT root's cycle (dave's) for `--account carol`,
    whose only cycle is on the retired root. The account filter applies before
    the default narrowing, keeps the current-first-then-retained fallback, and
    decorates the payload exactly as the other `--account` quota commands do.
    """
    ns, old_key, new_key, _drain = _relocated_quota_store(tmp_path, monkeypatch)
    keys = _seed_codex_root_accounts(ns, old_key=old_key, new_key=new_key)
    code, out = _main_out(
        ns, capsys, "codex", "percent-breakdown", "--account", label,
        "--speed", "standard", "--json")
    assert code == 0, out
    payload = json.loads(out)
    assert payload["identity"]["sourceRootKey"] == (
        old_key if label == "carol" else new_key)
    assert payload["accountKey"] == keys[label]
    assert payload["accountLabel"] == label
    code, out = _main_out(
        ns, capsys, "codex", "percent-breakdown", "--speed", "standard", "--json")
    assert code == 0 and "accountKey" not in json.loads(out), (
        "R8: no decoration without an explicit --account")


def _seed_shared_root_accounts(tmp_path, monkeypatch):
    """One root and one weekly reset held by two real accounts, carol and
    dave, with distinct spending and distinct five-hour percents. Dave's
    five-hour captures are the newer ones before each of carol's crossings,
    and dave spends far more on the same root."""
    import _cctally_journal as jr
    import _lib_accounts
    import _lib_journal as lj

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_AS_OF", _iso(12))
    keys = {}
    for label in ("carol", "dave"):
        natural = f"acct-{label}\x00{label}@x.com"
        keys[label] = _lib_accounts.account_key("codex", natural)
        jr.append_record(lj.make_account_observe(
            at="2026-07-01T00:00:00Z", account_key=keys[label], provider="codex",
            natural_id=natural, email=f"{label}@x.com", plan_type="plus",
            label=label, label_source="auto"))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    captures = {
        # (weekly captures, five-hour captures, accounting rows)
        "carol": ([(_iso(9), 10, 10.0), (_iso(10), 20, 12.4), (_iso(11), 30, 16.1)],
                  [(_iso(8), 110, 25.0), (_iso(9), 120, 30.0)],
                  [(20, _iso(10), 1000, 100), (30, _iso(11), 2000, 200)]),
        "dave": ([(_iso(9), 10, 40.0), (_iso(10), 20, 42.5), (_iso(11), 30, 45.2)],
                 [(_iso(9, 30), 110, 70.0), (_iso(10, 30), 120, 80.0)],
                 [(20, _iso(10), 50_000, 9_000), (30, _iso(11), 90_000, 9_000)]),
    }
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "INSERT INTO codex_source_roots (source_root_key, canonical_root_path,"
            " first_seen_utc, last_seen_utc) VALUES ('root-shared',"
            " '/codex/root-shared', ?, ?)", (_iso(8), _iso(12)))
        for label, (weekly, five_hour, accounting) in captures.items():
            for path, limit_key, window, reset, rows in (
                (f"/codex/root-shared/{label}-weekly.jsonl", "limit-weekly",
                 10_080, RESET, weekly),
                (f"/codex/root-shared/{label}-five-hour.jsonl", "limit-five-hour",
                 300, "2026-07-15T13:00:00Z", five_hour),
            ):
                cache.executemany(
                    """INSERT INTO quota_window_snapshots
                       (source, source_root_key, source_path, line_offset,
                        captured_at_utc, observed_slot, logical_limit_key,
                        limit_id, limit_name, window_minutes, used_percent,
                        resets_at_utc, plan_type, individual_limit_json,
                        reached_type, account_key)
                       VALUES ('codex', 'root-shared', ?, ?, ?, 'primary', ?,
                               'native-primary', 'Primary', ?, ?, ?, 'pro',
                               NULL, NULL, ?)""",
                    [(path, offset, captured, limit_key, window, used, reset,
                      keys[label]) for captured, offset, used in rows])
            cache.executemany(
                """INSERT INTO codex_session_entries
                   (source_path, line_offset, timestamp_utc, session_id, model,
                    input_tokens, cached_input_tokens, output_tokens,
                    reasoning_output_tokens, total_tokens, source_root_key,
                    account_key)
                   VALUES (?, ?, ?, ?, 'gpt-5', ?, 0, ?, 0, ?, 'root-shared', ?)""",
                [(f"/codex/root-shared/{label}-weekly.jsonl", offset, stamp,
                  f"session-{label}", tokens_in, tokens_out,
                  tokens_in + tokens_out, keys[label])
                 for offset, stamp, tokens_in, tokens_out in accounting])
        cache.commit()
    finally:
        cache.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC))
    return ns, keys


def test_percent_breakdown_account_scopes_its_cost_and_five_hour_reads(
    tmp_path, monkeypatch, capsys,
):
    """#1108 V2: `codex percent-breakdown --account` on a root and reset two
    accounts share. Failure it detects: the cycle was carol's but the
    accounting read and the five-hour correlation stayed merged, so carol's
    ladder priced dave's spend and showed dave's newer five-hour percent."""
    ns, keys = _seed_shared_root_accounts(tmp_path, monkeypatch)
    argv = ("codex", "percent-breakdown", "--account", "carol",
            "--reset-at", RESET, "--speed", "standard", "--json")
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    payload = json.loads(out)
    assert payload["accountKey"] == keys["carol"]
    milestones = payload["milestones"]
    assert [row["percentThreshold"] for row in milestones] == list(range(11, 17)), (
        "non-vacuity: carol's ladder")
    # Carol's own cost: the same ladder once dave's spend is gone.
    conn = ns["open_cache_db"]()
    try:
        removed = conn.execute(
            "DELETE FROM codex_session_entries WHERE account_key = ?",
            (keys["dave"],)).rowcount
        conn.commit()
    finally:
        conn.close()
    assert removed == 2, "non-vacuity: dave's spend was not seeded"
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    alone = json.loads(out)["milestones"]
    assert [row["cumulativeCostUSD"] for row in milestones] == [
        row["cumulativeCostUSD"] for row in alone], (
        "carol's ladder priced another account's spend")
    assert {row["fiveHourPercentAtCrossing"] for row in milestones} == {30.0}, (
        "carol's crossings show another account's five-hour percent")


def test_quota_breakdown_account_scopes_its_cost(tmp_path, monkeypatch, capsys):
    """#1108, the twin of V2: `codex quota breakdown --account` on a root and
    reset two accounts share. Failure it detects: the identity was carol's
    but the accounting read stayed merged, so carol's milestones priced
    dave's spend."""
    ns, keys = _seed_shared_root_accounts(tmp_path, monkeypatch)
    argv = ("codex", "quota", "breakdown", "--account", "carol",
            "--limit-key", "limit-weekly", "--reset-at", RESET,
            "--speed", "standard", "--json")
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    payload = json.loads(out)
    assert payload["accountKey"] == keys["carol"]
    milestones = payload["milestones"]
    assert milestones, "non-vacuity: carol's milestones"
    conn = ns["open_cache_db"]()
    try:
        removed = conn.execute(
            "DELETE FROM codex_session_entries WHERE account_key = ?",
            (keys["dave"],)).rowcount
        conn.commit()
    finally:
        conn.close()
    assert removed == 2, "non-vacuity: dave's spend was not seeded"
    code, out = _main_out(ns, capsys, *argv)
    assert code == 0, out
    alone = json.loads(out)["milestones"]
    assert [row["costUSD"] for row in milestones] == [
        row["costUSD"] for row in alone], (
        "carol's milestones priced another account's spend")


# ── codex weekly --current-window T7: percent-breakdown stays byte-identical ──

# ── codex weekly --current-window (spec 2026-12-04, T1–T6) ──────────────────
#
# Real path: synthetic rollouts under a real CODEX_HOME, ingested by the real
# sync, then the command through the parsed dispatch (`main`), whose own sync
# pins and certifies the snapshot it reads.

CW_AS_OF = "2026-07-15T12:00:00.250Z"
CW_RESET = "2026-07-20T09:00:00Z"          # nominal start 2026-07-13T09:00Z
CW_W2 = ("cctally codex weekly: more than one Codex 7-day quota window is "
         "active. Choose one with --account, --root-key or --limit-key:")
def _cw_epoch(iso: str) -> int:
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


class _CwRollout:
    """One synthetic Codex rollout: usage lines carry a rising cumulative
    total (duplicates are deduplicated), quota lines carry rate limits only."""

    def __init__(self, session: str, *, at: str = "2026-07-01T00:00:00Z",
                 model: str = "gpt-5") -> None:
        self.lines = [
            {"timestamp": at, "type": "session_meta",
             "payload": {"id": session, "cwd": "/w", "source": "cli"}},
        ]
        self.total = 0
        self.model(at, model)

    def model(self, at: str, model: str) -> "_CwRollout":
        self.lines.append({"timestamp": at, "type": "turn_context",
                           "payload": {"model": model, "turn_id": f"t{len(self.lines)}"}})
        return self

    def usage(self, at: str, input_tokens: int) -> "_CwRollout":
        self.total += input_tokens
        self.lines.append({"timestamp": at, "type": "event_msg", "payload": {
            "type": "token_count", "info": {
                "last_token_usage": {
                    "input_tokens": input_tokens, "cached_input_tokens": 0,
                    "output_tokens": 0, "reasoning_output_tokens": 0,
                    "total_tokens": input_tokens},
                "total_token_usage": {"total_tokens": self.total}}}})
        return self

    def quota(self, at: str, reset: str, used: float, *, slot: str = "secondary",
              limit_id: str = "codex", limit_name: "str | None" = None,
              extra_slot: "str | None" = None) -> "_CwRollout":
        window = {"resets_at": _cw_epoch(reset), "used_percent": used,
                  "window_minutes": 10_080}
        limits = {"limit_id": limit_id, "limit_name": limit_name, slot: window}
        if extra_slot is not None:
            limits[extra_slot] = dict(window)
        self.lines.append({"timestamp": at, "type": "event_msg",
                           "payload": {"rate_limits": limits}})
        return self

    def text(self) -> str:
        return "".join(json.dumps(line) + "\n" for line in self.lines)


def _cw_home(tmp_path, monkeypatch, homes: "dict[str, list[_CwRollout]]", *,
             as_of: str = CW_AS_OF):
    """Write each home's rollouts, point CODEX_HOME at all of them, and run
    one real sync. Returns ``(ns, {home name: source root key})``."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    update = sys.modules["_cctally_update"]
    monkeypatch.setattr(update, "_spawn_detached", lambda command: True)
    monkeypatch.setattr(update, "_spawn_detached_with_pid",
                        lambda command, **_kw: os.getpid())
    paths = []
    for name, rollouts in homes.items():
        home = tmp_path / name
        for index, rollout in enumerate(rollouts):
            target = home / "sessions" / "2026" / "07" / "14" / f"rollout-{index}.jsonl"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rollout.text(), encoding="utf-8")
        paths.append(str(home))
    monkeypatch.setenv("CODEX_HOME", ",".join(paths))
    monkeypatch.setenv("CCTALLY_AS_OF", as_of)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, maintenance="caller")
        roots = {
            name: key
            for key, path in conn.execute(
                "SELECT source_root_key, canonical_root_path FROM codex_source_roots")
            for name in homes if path.endswith("/" + name)
        }
    finally:
        conn.close()
    assert set(roots) == set(homes), roots
    return ns, roots


def _cw_run(ns, capsys, *argv: str) -> "tuple[int, str, str]":
    capsys.readouterr()
    code = ns["main"](["codex", "weekly", "--current-window", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _cw_json(ns, capsys, *argv: str) -> dict:
    code, out, err = _cw_run(ns, capsys, "--json", "--speed", "standard", *argv)
    assert code == 0, err
    return json.loads(out)


def _cw_cache_exec(ns, sql: str, params=()) -> int:
    conn = ns["open_cache_db"]()
    try:
        changed = conn.execute(sql, params).rowcount
        conn.commit()
    finally:
        conn.close()
    return changed


@pytest.mark.parametrize("case", ["winner-nine-days-old"])
def test_current_window_reads_the_complete_quota_population(
    tmp_path, monkeypatch, capsys, case,
):
    """T1 population controls (R2). Failures they detect: a bounded
    observation load. (i) A winning capture nine days before as_of whose
    reset is still ahead must still select its window. (ii) A recent
    unattributed capture is attributed by the continuity fold to the account
    of an identified capture nine days old; only that account's spend may
    count, so dropping the old capture would change the owner and the spend."""
    rollout = _CwRollout("cw-population").quota(
        "2026-07-06T12:00:00Z", CW_RESET, 5.0)
    if case == "fold-adopted-account":
        rollout.quota("2026-07-15T11:00:00Z", CW_RESET, 33.0)
    rollout.usage("2026-07-14T10:00:00Z", 700).usage("2026-07-14T11:00:00Z", 9_000)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    expected_tokens, captured = 9_700, "2026-07-06T12:00:00Z"
    if case == "fold-adopted-account":
        import _lib_accounts
        owner = _lib_accounts.account_key("codex", "acct-owner")
        other = _lib_accounts.account_key("codex", "acct-other")
        assert _cw_cache_exec(
            ns, "UPDATE quota_window_snapshots SET account_key = ?"
                " WHERE captured_at_utc = '2026-07-06T12:00:00Z'", (owner,)) == 1
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = 700", (owner,)) == 1
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = 9000", (other,)) == 1
        expected_tokens, captured = 700, "2026-07-15T11:00:00Z"
    payload = _cw_json(ns, capsys)
    assert payload["window"]["resetsAt"] == CW_RESET
    assert payload["window"]["capturedAt"] == captured
    assert payload["totals"]["inputTokens"] == expected_tokens


def test_1241_current_week_survives_the_retired_windows_expiry(
    tmp_path, monkeypatch, capsys,
):
    """A stale 99% report cannot hide the new week after the old reset."""
    rollout = _CwRollout("cw-expired").usage("2026-07-15T09:00:00Z", 50)
    rollout.quota("2026-07-14T10:00:00Z", CW_RESET, 10.0)
    rollout.quota("2026-07-15T11:00:00Z", "2026-07-15T11:30:00Z", 99.0)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    window = _cw_json(ns, capsys)["window"]
    assert (window["resetsAt"], window["usedPercent"]) == (CW_RESET, 10.0)

def _cw_simple_rollout(session: str = "cw-simple", *, reset: str = CW_RESET,
                       used: float = 41.0, tokens: "tuple[int, ...]" = (300,),
                       model: str = "gpt-5") -> _CwRollout:
    rollout = _CwRollout(session, model=model).quota(
        "2026-07-15T10:00:00Z", reset, used)
    for index, count in enumerate(tokens):
        rollout.usage(f"2026-07-15T10:{10 + index:02d}:00Z", count)
    return rollout


@pytest.mark.parametrize("case", ["contended"])
def test_current_window_refuses_an_untrustworthy_store_with_exit_3(
    tmp_path, monkeypatch, capsys, case,
):
    """T3. Failures they detect: a store or ingest failure masquerading as
    "no window" or rendering a partial or zero row — an accounting read that
    raises after a good open, a contended sync that never pinned, an
    incomplete walk (an orphan prune the walk refused), and persisted account
    finalization debt on the pinned snapshot."""
    homes = {"home-a": [_cw_simple_rollout()]}
    if case == "incomplete-walk":
        homes["home-b"] = [_cw_simple_rollout("cw-b")]
    ns, _roots = _cw_home(tmp_path, monkeypatch, homes)
    cache = sys.modules["_cctally_cache"]
    if case == "read-failure":
        analytics = sys.modules["_cctally_source_analytics"]

        def unreadable(*_a, **_k):
            raise analytics.QualifiedMetadataUnavailable("accounting unreadable")
        monkeypatch.setattr(
            analytics, "load_cached_rooted_codex_accounting_entries", unreadable)
        expected = "cctally codex weekly: Codex data could not be read: accounting unreadable"
    elif case == "contended":
        import _lib_cache_writer_lock
        monkeypatch.setattr(_lib_cache_writer_lock, "acquire_cache_writer_flocks",
                            lambda *_a, **_k: None)
        expected = "account attribution unavailable (cache required): concurrent ingest"
    elif case == "incomplete-walk":
        # home-b stays configured and recognizable, but the directory that
        # held its tracked rollout is gone: no deletion witness, so the walk
        # refuses the orphan prune and is not certified.
        import shutil
        shutil.rmtree(tmp_path / "home-b" / "sessions" / "2026" / "07" / "14")
        expected = "account attribution unavailable (cache required): ingest incomplete"
    else:
        real_pin = cache._CodexSnapshotPin.pin

        def pin_after_debt(self, **kwargs):
            # Inside the sync's flocks, after its last commit: debt the
            # snapshot must observe.
            conn = sqlite3.connect(kwargs["db_path"])
            try:
                cache.add_codex_finalization_debt(conn, attribution=True)
                conn.commit()
            finally:
                conn.close()
            return real_pin(self, **kwargs)
        monkeypatch.setattr(cache._CodexSnapshotPin, "pin", pin_after_debt)
        expected = ("account attribution unavailable (cache required): "
                    "account finalization pending")
    code, out, err = _cw_run(ns, capsys, "--json")
    assert (code, out) == (3, ""), err
    assert expected in err, err


def _cw_wrap_sync(ns, monkeypatch, after):
    """Wrap the sync the command calls; ``after(call_number)`` runs once the
    real sync returned (its pin taken, its writer flocks released)."""
    real = ns["sync_codex_cache"]
    calls = {"n": 0}

    def wrapped(conn, **kwargs):
        stats = real(conn, **kwargs)
        calls["n"] += 1
        after(calls["n"], kwargs)
        return stats
    monkeypatch.setitem(ns, "sync_codex_cache", wrapped)
    monkeypatch.setattr(sys.modules["cctally"], "sync_codex_cache", wrapped,
                        raising=False)
    return calls


def test_current_window_reads_the_snapshot_its_own_sync_pinned(
    tmp_path, monkeypatch, capsys,
):
    """T3b(a). Failure it detects: certification and reads done on a later
    generation than the one this command's sync completed — a writer that
    commits an in-window row, prune debt and account finalization debt after
    the sync released its locks must change neither the totals nor the
    certification (finalization debt on the read generation refuses, T3)."""
    ns, roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_cw_simple_rollout()]})
    cache = sys.modules["_cctally_cache"]
    cache_path = tmp_path / "data" / ".local" / "share" / "cctally" / "cache.db"

    def second_writer(_call, kwargs):
        assert kwargs.get("snapshot_pin") is not None
        assert kwargs["snapshot_pin"].snapshot is not None, "premise: pinned"
        with contextlib.closing(sqlite3.connect(cache_path)) as conn:
            conn.execute(
                """INSERT INTO codex_session_entries
                   (source_path, line_offset, timestamp_utc, session_id, model,
                    input_tokens, cached_input_tokens, output_tokens,
                    reasoning_output_tokens, total_tokens, source_root_key)
                   VALUES ('/late/rollout.jsonl', 1, '2026-07-15T10:30:00+00:00',
                           'late', 'gpt-5', 777, 0, 0, 0, 777, ?)""",
                (roots["home-a"],))
            conn.execute(
                "INSERT INTO codex_prune_debt (source_path, source_root_key,"
                " recorded_at_utc) VALUES ('/late/rollout.jsonl', ?, ?)",
                (roots["home-a"], "2026-07-15T10:30:00Z"))
            cache.add_codex_finalization_debt(conn, attribution=True)
            conn.commit()
        sync_pins.append(kwargs["snapshot_pin"])
    sync_pins: list = []
    _cw_wrap_sync(ns, monkeypatch, second_writer)
    # The sync must go through the discovery adapter (#789/#863 D12) in the
    # same role plain `codex weekly` uses, and still carry this command's
    # pin. Failure it detects: a refactor that drops the pin while routing
    # through the adapter would certify an unpinned (later-generation) read.
    adapter_calls: list = []
    real_discovery_sync = cache.discovery_sync

    def recording_discovery_sync(conn, provider, consumer, **kwargs):
        adapter_calls.append((provider, consumer, kwargs.get("role"),
                              kwargs.get("snapshot_pin")))
        return real_discovery_sync(conn, provider, consumer, **kwargs)
    monkeypatch.setattr(cache, "discovery_sync", recording_discovery_sync)
    quota = sys.modules["_cctally_quota"]
    certified_pins: list = []
    real_certify = quota._certify_current_window_snapshot

    def recording_certify(cache_mod, pin, stats):
        certified_pins.append(pin)
        return real_certify(cache_mod, pin, stats)
    monkeypatch.setattr(quota, "_certify_current_window_snapshot",
                        recording_certify)
    code, out, err = _cw_run(ns, capsys, "--json", "--speed", "standard")
    assert code == 0, err
    assert json.loads(out)["totals"]["inputTokens"] == 300
    assert len(certified_pins) == 1, certified_pins
    command_pin = certified_pins[0]
    assert adapter_calls == [("codex", "accounting", "one_shot", command_pin)]
    assert sync_pins == [command_pin]
    with contextlib.closing(sqlite3.connect(cache_path)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_session_entries WHERE input_tokens = 777"
        ).fetchone()[0] == 1, "non-vacuity: the late row was not committed"
        assert not cache.load_codex_finalization_debt(conn).empty, (
            "non-vacuity: the late finalization debt was not committed")


def test_snapshot_pin_repin_closes_the_earlier_snapshot(tmp_path):
    """Failure it detects: a second ``pin`` (a recovery re-run, or a
    multi-pass adapter sync if Codex discovery is ever engaged) leaving the
    first snapshot open — it would hold an old WAL read mark the command no
    longer reads, and a recovery would wait on it. Only the last pass's
    snapshot may survive."""
    load_script()
    cache = sys.modules["_cctally_cache"]
    db_path = tmp_path / "cache.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE cache_meta (key TEXT)")
        conn.commit()
    pin = cache._CodexSnapshotPin()
    pin.pin(db_path=db_path, stats=None, scope=None)
    first = pin.snapshot
    assert first is not None, "premise: the first pin opened"
    pin.pin(db_path=db_path, stats=None, scope=None)
    second = pin.snapshot
    assert second is not None and second is not first
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")
    assert second.execute("SELECT 1").fetchone() == (1,)
    pin.discard()
    assert pin.snapshot is None


def _cw_selector_lines(err: str) -> "list[str]":
    lines = err.splitlines()
    assert CW_W2 in lines, err
    return lines[lines.index(CW_W2) + 1:]


def _cw_selector_argv(line: str) -> "list[str]":
    import shlex
    return shlex.split(line.split("  # ", 1)[0])


def test_current_window_two_roots_are_ambiguous_and_root_key_selects_exactly(
    tmp_path, monkeypatch, capsys,
):
    """T4(a). Failures it detects: two roots' windows silently summed or one
    chosen arbitrarily; W2 lines that are identical or cannot be pasted back;
    cross-root spend leaking into the selected root's row."""
    import shlex
    ns, roots = _cw_home(tmp_path, monkeypatch, {
        "home-a": [_cw_simple_rollout("cw-a", tokens=(300,))],
        "home-b": [_cw_simple_rollout("cw-b", tokens=(5_000,))],
    })
    code, out, err = _cw_run(ns, capsys)
    assert (code, out) == (2, "")

    def key(root):
        return json.dumps({"limitId": "codex", "observedSlot": "secondary",
                           "source": "codex", "sourceRootKey": root,
                           "windowMinutes": 10080}, separators=(",", ":"))
    assert _cw_selector_lines(err) == [
        f"  --root-key {root} --limit-key {shlex.quote(key(root))}"
        f"  # resets {CW_RESET}"
        for root in sorted(roots.values())
    ]
    totals = {roots["home-a"]: 300, roots["home-b"]: 5_000}
    for line in _cw_selector_lines(err):
        argv = _cw_selector_argv(line)
        payload = _cw_json(ns, capsys, *argv)
        assert payload["totals"]["inputTokens"] == totals[argv[1]]
    payload = _cw_json(ns, capsys, "--root-key", roots["home-b"])
    assert payload["window"]["identity"]["sourceRootKey"] == roots["home-b"]
    assert payload["totals"]["inputTokens"] == 5_000


def _cw_register_accounts(ns, labels: "dict[str, str]") -> "dict[str, str]":
    """Real Codex accounts in the registry; ``labels`` maps a natural id to
    its label. Returns natural id -> account key."""
    import _cctally_journal as jr
    import _lib_accounts
    import _lib_journal as lj
    keys = {}
    for natural, label in labels.items():
        keys[natural] = _lib_accounts.account_key("codex", natural)
        jr.append_record(lj.make_account_observe(
            at="2026-07-01T00:00:00Z", account_key=keys[natural], provider="codex",
            natural_id=natural, email=f"{natural}@x.com", plan_type="plus",
            label=label, label_source="auto"))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    return keys


def _cw_account_store(tmp_path, monkeypatch, *, second_window: bool,
                      labels: "dict[str, str]"):
    """Register ``labels`` (natural id -> label), then one root. Window A (reset CW_RESET) is account A's; with
    ``second_window`` an unattributed window (a later reset) is active too.
    Spend: A 300 standard + 60 000 Spark, B 5 000, unattributed 40."""
    import _lib_accounts
    rollout = _CwRollout("cw-acct").quota("2026-07-15T09:00:00Z", CW_RESET, 41.0)
    if second_window:
        rollout.quota("2026-07-15T09:05:00Z", "2026-07-21T09:00:00Z", 12.0,
                      slot="primary")
    (rollout.usage("2026-07-15T10:00:00Z", 300)
            .usage("2026-07-15T10:01:00Z", 5_000)
            .usage("2026-07-15T10:02:00Z", 40)
            .model("2026-07-15T10:03:00Z", "gpt-5.3-codex-spark")
            .usage("2026-07-15T10:04:00Z", 60_000))
    ns, roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    _cw_register_accounts(ns, labels)
    account_a = _lib_accounts.account_key("codex", "acct-a")
    account_b = _lib_accounts.account_key("codex", "acct-b")
    assert _cw_cache_exec(
        ns, "UPDATE quota_window_snapshots SET account_key = ?"
            " WHERE resets_at_utc = ?", (account_a, CW_RESET)) == 1
    for tokens, account in ((300, account_a), (60_000, account_a), (5_000, account_b)):
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = ?", (account, tokens)) == 1
    return ns, roots, account_a, account_b


@pytest.mark.parametrize("registered", [2], ids=["two-real-accounts"])
def test_current_window_unique_account_window_counts_only_that_account(
    tmp_path, monkeypatch, capsys, registered,
):
    """T4(d, g). Failures they detect: a uniquely selected real-account
    window (no `--account`) counting foreign-account or unattributed spend;
    R8 decoration (`identity.accountKey`) appearing at one real account."""
    ns, _roots, account_a, _account_b = _cw_account_store(
        tmp_path, monkeypatch, second_window=False,
        labels={"acct-a": "carol", "acct-b": "dave"}
        if registered == 2 else {"acct-a": "carol"})
    payload = _cw_json(ns, capsys)
    assert payload["totals"]["inputTokens"] == 300
    identity = payload["window"]["identity"]
    assert identity.get("accountKey") == (account_a if registered == 2 else None)
    assert ("accountKey" in identity) == (registered == 2)


@pytest.mark.parametrize("keyed", [True], ids=["keyed"])
def test_current_window_model_pool_window_counts_only_its_pool(
    tmp_path, monkeypatch, capsys, keyed,
):
    """T4(e). Failure it detects: standard spend counted in a model-pool
    (Spark) window, for a window identified only by its `limit_name` label
    (no `modelPool` key) and for a keyed one. No standard window is active,
    so the model-pool window is the sole candidate."""
    rollout = (_CwRollout("cw-pool")
               .usage("2026-07-15T09:00:00Z", 300))
    if not keyed:
        rollout.quota("2026-07-15T09:10:00Z", CW_RESET, 7.0, slot="primary",
                      limit_id="codex_bengalfox", limit_name="GPT-5.3-Codex-Spark")
    rollout.model("2026-07-15T09:20:00Z", "gpt-5.3-codex-spark")
    rollout.usage("2026-07-15T09:30:00Z", 20)
    if keyed:
        rollout.quota("2026-07-15T09:40:00Z", CW_RESET, 7.0, slot="primary",
                      limit_id="codex_bengalfox")
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    payload = _cw_json(ns, capsys)
    identity = payload["window"]["identity"]
    assert ('"modelPool"' in identity["logicalLimitKey"]) == keyed
    assert payload["totals"]["inputTokens"] == 20
    assert list(payload["weekly"][0]["models"]) == ["gpt-5.3-codex-spark"]


def test_current_window_same_root_slots_differ_by_limit_key(
    tmp_path, monkeypatch, capsys,
):
    """T4(f). Failure it detects: two same-root windows with the same limit id
    and reset but different slots listed with indistinguishable selectors."""
    rollout = _CwRollout("cw-slots").quota(
        "2026-07-15T10:00:00Z", CW_RESET, 41.0, slot="primary",
        extra_slot="secondary").usage("2026-07-15T10:05:00Z", 300)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    code, out, err = _cw_run(ns, capsys)
    assert (code, out) == (2, "")
    lines = _cw_selector_lines(err)
    limit_keys = {_cw_selector_argv(line)[3] for line in lines}
    assert len(lines) == 2 and len(limit_keys) == 2
    assert {json.loads(key)["observedSlot"] for key in limit_keys} == {
        "primary", "secondary"}
    for line in lines:
        assert _cw_json(ns, capsys, *_cw_selector_argv(line))[
            "totals"]["inputTokens"] == 300


def test_current_window_prefers_the_standard_window_over_a_model_pool_window(
    tmp_path, monkeypatch, capsys,
):
    """Failure it detects: a standard and a model-pool (Spark) 7-day window
    active on one root reported as ambiguous, the pool window selected, or
    the standard row counting the pool's spend."""
    rollout = (_CwRollout("cw-both")
               .quota("2026-07-15T09:00:00Z", CW_RESET, 41.0)
               .quota("2026-07-15T09:01:00Z", CW_RESET, 7.0, slot="primary",
                      limit_id="codex_bengalfox",
                      limit_name="GPT-5.3-Codex-Spark")
               .usage("2026-07-15T09:10:00Z", 300)
               .model("2026-07-15T09:20:00Z", "gpt-5.3-codex-spark")
               .usage("2026-07-15T09:30:00Z", 20))
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    payload = _cw_json(ns, capsys)
    identity = payload["window"]["identity"]
    assert identity["limitId"] == "codex", identity
    assert '"modelPool"' not in identity["logicalLimitKey"], identity
    assert payload["window"]["usedPercent"] == 41.0
    assert payload["totals"]["inputTokens"] == 300
    assert list(payload["weekly"][0]["models"]) == ["gpt-5"]


def test_current_window_rejects_an_unknown_zone_before_any_sync(
    tmp_path, monkeypatch, capsys,
):
    """Failure it detects: an invalid `--timezone` with `--current-window`
    rendering in another zone, crashing, or reaching the sync instead of the
    exit-1 zone refusal."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)

    def no_sync(*_a, **_k):
        raise AssertionError("the sync ran")
    monkeypatch.setitem(ns, "sync_codex_cache", no_sync)
    monkeypatch.setattr(sys.modules["cctally"], "sync_codex_cache", no_sync,
                        raising=False)
    code, out, err = _cw_run(ns, capsys, "-z", "Not/AZone")
    assert (code, out) == (1, "")
    assert ("Error: --timezone must be a valid IANA zone, got 'Not/AZone'"
            in err.splitlines()), err


def test_current_window_breakdown_prices_each_model_from_its_entries(
    tmp_path, monkeypatch, capsys,
):
    """Failure it detects: `--current-window --breakdown` showing a model's
    USD that is not the sum of its own entries priced at that model's rate
    (one model's rate applied to another, or spend moved between models)."""
    import re
    usage = {"gpt-5": (1_000_000, 2_000_000), "gpt-5-mini": (4_000_000,)}
    rollout = _CwRollout("cw-breakdown").quota(
        "2026-07-15T09:00:00Z", CW_RESET, 41.0)
    minute = 10
    for model, counts in usage.items():
        rollout.model(f"2026-07-15T09:{minute:02d}:00Z", model)
        for count in counts:
            minute += 1
            rollout.usage(f"2026-07-15T09:{minute:02d}:00Z", count)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    code, out, err = _cw_run(ns, capsys, "--breakdown", "--speed", "standard",
                             "-z", "Etc/UTC")
    assert code == 0, err
    expected = {
        model: sum(ns["_calculate_codex_entry_cost"](
            model, count, 0, 0, 0, speed="standard") for count in counts)
        for model, counts in usage.items()
    }
    assert len({f"{cost:.2f}" for cost in expected.values()}) == 2, (
        "premise: the two models' USD differ", expected)
    # A breakdown row is told apart by its token total (the wide table may
    # ellipsize a long model name).
    assert len({sum(counts) for counts in usage.values()}) == 2, "premise"
    for model, cost in expected.items():
        tokens = f" {sum(usage[model]):,} "
        lines = [line for line in out.splitlines()
                 if re.search(r"(\u2514\u2500|\|_)", line) and tokens in line]
        if len(lines) != 1:
            pytest.fail(f"{model}: no single breakdown row\n{out}")
        assert model[:5] in lines[0], (model, lines[0])
        assert f"${cost:.2f}" in lines[0], (model, lines[0])


# ── #1265 / #1266: which week `codex percent-breakdown` shows ───────────────

PB = "cctally codex percent-breakdown: "
PB_RESET = "2026-07-17T09:00:00Z"          # nominal start 2026-07-10T09:00Z
PB_LAST_RESET = "2026-07-10T08:00:00Z"
PB_OPEN = PB + ("more than one Codex 7-day quota window is open. Run this "
                "again with one of these:")
PB_AGAIN = " If you have used Codex since then, run this again with --sync."
PB_USE = " Use Codex, then run this again with --sync."


def _july(at: str) -> str:
    return f"2026-07-{at}:00Z"


def _pb_week(readings, *, limit="limit-weekly", reset=PB_RESET, account=None,
             root="root-a", minutes=10_080, model=None, limit_id="codex",
             limit_name=None, path=None) -> "list[dict]":
    """One window's readings, ``(day and time, percent)`` or with a limit id
    of their own. A weekly reading after the first follows $1.25 of use."""
    rows = []
    for reading in readings:
        at, percent = reading[:2]
        rows.append({
            "root": root, "limit": limit, "reset": reset, "account": account,
            "minutes": minutes, "model": model, "limit_name": limit_name,
            "path": path or f"/codex/{root}/{limit}-{account}.jsonl",
            "limit_id": reading[2] if len(reading) > 2 else limit_id,
            "captured": at if at.endswith("Z") else _july(at),
            "percent": percent})
    return rows


def _pb_store(tmp_path, monkeypatch, rows, *, labels=None):
    """A store holding ``rows``, projected once, and its registered accounts
    (natural id -> key). ``account`` in a row is such an id."""
    import _lib_accounts

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    keys = _cw_register_accounts(ns, labels) if labels else {}
    conn = ns["open_cache_db"]()
    try:
        seen = set()
        for offset, row in enumerate(rows, start=1):
            account = row["account"] and _lib_accounts.account_key(
                "codex", row["account"])
            window = (row["root"], row["limit"], row["account"])
            conn.execute(
                "INSERT OR IGNORE INTO codex_source_roots (source_root_key,"
                " canonical_root_path, first_seen_utc, last_seen_utc)"
                " VALUES (?, ?, ?, ?)",
                (row["root"], f"/codex/{row['root']}", row["captured"],
                 row["captured"]))
            if row["minutes"] == 10_080 and window in seen:
                conn.execute(
                    """INSERT INTO codex_session_entries
                       (source_path, line_offset, timestamp_utc, session_id,
                        model, input_tokens, cached_input_tokens,
                        output_tokens, reasoning_output_tokens, total_tokens,
                        source_root_key, account_key)
                       VALUES (?, ?, ?, 'session', 'gpt-5', 1000000, 0, 0, 0,
                               1000000, ?, ?)""",
                    (row["path"], offset * 10 - 5, row["captured"],
                     row["root"], account))
            seen.add(window)
            conn.execute(
                """INSERT INTO quota_window_snapshots
                   (source, source_root_key, source_path, line_offset,
                    captured_at_utc, observed_slot, logical_limit_key,
                    limit_id, limit_name, window_minutes, used_percent,
                    resets_at_utc, observed_model, account_key)
                   VALUES ('codex', ?, ?, ?, ?, 'primary', ?, ?, ?, ?, ?, ?,
                           ?, ?)""",
                (row["root"], row["path"], offset * 10, row["captured"],
                 row["limit"], row["limit_id"], row["limit_name"],
                 row["minutes"], row["percent"], row["reset"], row["model"],
                 account))
        conn.commit()
    finally:
        conn.close()
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 31, tzinfo=UTC))
    return ns, keys


def _pb_run(ns, monkeypatch, capsys, as_of: str, *argv: str):
    monkeypatch.setenv(
        "CCTALLY_AS_OF", as_of if as_of.endswith("Z") else _july(as_of))
    capsys.readouterr()
    code = ns["main"](["codex", "percent-breakdown", "--speed", "standard",
                       *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _pb_json(ns, monkeypatch, capsys, as_of: str, *argv: str) -> dict:
    code, out, err = _pb_run(ns, monkeypatch, capsys, as_of, "--json", *argv)
    assert code == 0, err
    return json.loads(out)


def _percents(payload: dict) -> "list[int]":
    return [row["percentThreshold"] for row in payload["milestones"]]


def _pb_selector_lines(err: str, header: str) -> "list[str]":
    """The argument lines below ``header``. Each follows its candidate's
    description, on a line of its own because an interactive zsh reads a
    pasted ``#`` as an argument."""
    lines = err.splitlines()
    assert header in lines, err
    listed = [line for line in lines[lines.index(header) + 1:]
              if line.startswith("  ")]
    assert all(line.startswith("  # resets ") for line in listed[::2]), err
    assert not any("#" in line for line in listed[1::2]), err
    return listed[1::2]


def _pb_paste(ns, monkeypatch, capsys, as_of, err, header) -> "list[list[int]]":
    """Paste each printed argument line back; the week each one shows."""
    import shlex
    return [
        _percents(_pb_json(ns, monkeypatch, capsys, as_of, *shlex.split(line)))
        for line in _pb_selector_lines(err, header)]


@pytest.mark.parametrize("sync", [(), ("--sync",)], ids=["read", "sync"])
def test_1265_the_open_week_is_shown_however_long_codex_was_idle(
    tmp_path, monkeypatch, capsys, sync,
):
    """Detects `codex percent-breakdown` saying that no week is open an hour
    after the last Codex request, and showing an old percent without its age.
    """
    rollout = (_CwRollout("pb-idle")
               .quota(_july("15T09:00"), CW_RESET, 10.0)
               .usage(_july("15T09:30"), 1_000_000)
               .quota(_july("15T10:00"), CW_RESET, 12.0)
               .usage(_july("15T10:30"), 2_000_000)
               .quota(_july("15T11:00"), CW_RESET, 13.0))
    ns, roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC))
    if not sync:
        def no_reconcile(*_a, **_k):
            raise AssertionError("a read without --sync reconciled")
        monkeypatch.setattr(sys.modules["_cctally_quota"],
                            "reconcile_codex_quota_projection", no_reconcile)
    for as_of, age, shown in (
            ("15T11:05", 300, None),
            ("15T12:05", 3_900, "1h 5m ago"),
            ("15T17:00", 21_600, "6h 0m ago"),
            ("16T14:10", 97_800, "1d 3h ago")):
        payload = _pb_json(ns, monkeypatch, capsys, as_of, *sync)
        assert payload["identity"]["sourceRootKey"] == roots["home-a"]
        assert payload["weekEndAt"] == CW_RESET, as_of
        assert [(row["percentThreshold"], row["cumulativeCostUSD"])
                for row in payload["milestones"]] == [
                    (11, 1.25), (12, 1.25), (13, 3.75)], as_of
        assert payload["schemaVersion"] == 1
        assert payload["freshness"] == {
            "state": "stale" if shown else "fresh", "source": "local-rollout",
            "capturedAt": _july("15T11:00"), "ageSeconds": age,
            "staleAfterSeconds": 3_600}
        code, out, err = _pb_run(
            ns, monkeypatch, capsys, as_of, "--tz", "utc", *sync)
        assert code == 0, err
        lines = out.splitlines()
        assert lines[0].startswith("Week: 2026-07-13 09:00 UTC"), lines[0]
        assert lines[1] == (
            f"Last quota reading: 2026-07-15 11:00 UTC ({shown})" if shown
            else "Percent breakdown:"), as_of
    # After --sync the advice to sync would be empty.
    code, out, err = _pb_run(ns, monkeypatch, capsys, "21T00:00", *sync)
    assert (code, out, err) == (2, "", (
        PB + "no Codex 7-day quota window is known to be open. The last one "
        f"reset at {CW_RESET}; add --reset-at {CW_RESET} to show it."
        + ("" if sync else PB_AGAIN) + "\n"))


def test_1265_an_expired_week_is_named_with_the_way_to_show_it(
    tmp_path, monkeypatch, capsys,
):
    """Detects advice that shows no week, or another one: the named reset is
    the latest past one of the selection, and the printed option shows it."""
    ns, _keys = _pb_store(tmp_path, monkeypatch, [
        *_pb_week([("04T10:00", 30.0), ("05T10:00", 31.0)],
                  reset=PB_LAST_RESET),
        *_pb_week([("11T10:00", 10.0), ("12T10:00", 12.0)]),
        *_pb_week([("11T10:00", 50.0), ("12T10:00", 51.0)],
                  limit="limit-other", reset="2026-07-16T09:00:00Z"),
        *_pb_week([("12T10:00", 5.0)], limit="limit-five", minutes=300,
                  reset="2026-07-12T12:00:00Z")])

    def message(selection, reset):
        return (PB + "no Codex 7-day quota window is known to be open"
                f"{selection}. The last one reset at {reset}; add --reset-at "
                f"{reset} to show it.{PB_AGAIN}\n")

    assert _pb_run(ns, monkeypatch, capsys, "18T00:00") == (
        2, "", message("", PB_RESET))
    assert _pb_run(ns, monkeypatch, capsys, "18T00:00", "--limit-key",
                   "limit-other") == (
        2, "", message(" for this selection", "2026-07-16T09:00:00Z"))
    closed = _pb_json(ns, monkeypatch, capsys, "18T00:00", "--reset-at",
                      PB_RESET)
    assert _percents(closed) == [11, 12]
    assert "freshness" not in closed, "a closed week has no current reading"
    # No 7-day reading at all.
    assert _pb_run(ns, monkeypatch, capsys, "18T00:00", "--limit-key",
                   "limit-five") == (2, "", (
        PB + "no Codex 7-day quota window is recorded for this selection."
        + PB_USE + "\n"))
    # An exact selector or reset that matches nothing keeps its message, now
    # over everything that is retained.
    code, _out, err = _pb_run(ns, monkeypatch, capsys, "18T00:00",
                              "--reset-at", "2026-07-01T00:00:00Z")
    assert code == 2 and err.splitlines() == [
        PB + "percent-breakdown matches no unique native 7-day quota cycle; "
        "use exact selectors or --reset-at for retained history; candidates:",
        "  root-key=root-a limit-key=limit-other",
        "  root-key=root-a limit-key=limit-weekly"]


def test_1265_a_week_known_only_from_later_readings_is_not_called_expired(
    tmp_path, monkeypatch, capsys,
):
    """Detects an error that names a past reset no week has, and a store
    without one week reported as an expired week."""
    ns, _keys = _pb_store(tmp_path, monkeypatch, _pb_week(
        [("15T10:00", 10.0), ("15T11:00", 12.0)]))
    known = PB + "no Codex 7-day quota window is known to be open."
    assert _pb_run(ns, monkeypatch, capsys, "15T09:00") == (
        2, "", known + PB_USE + "\n")
    later = _pb_json(ns, monkeypatch, capsys, "15T09:00", "--reset-at", PB_RESET)
    assert _percents(later) == [11, 12] and "freshness" not in later
    _cw_cache_exec(ns, "DELETE FROM quota_window_snapshots")
    assert _pb_run(ns, monkeypatch, capsys, "15T12:00") == (
        2, "", PB + "no Codex 7-day quota window is recorded." + PB_USE + "\n")


def test_1265_weeks_that_share_a_reset_are_listed_with_working_selectors(
    tmp_path, monkeypatch, capsys,
):
    """Detects a printed selector that cannot be pasted back, selects the
    newer week instead of the expired one, or names the wrong reset."""
    ns, keys = _pb_store(tmp_path, monkeypatch, [
        *_pb_week([("04T10:00", 30.0), ("05T10:00", 31.0)],
                  reset=PB_LAST_RESET, account="acct-a"),
        *_pb_week([("11T10:00", 10.0), ("12T10:00", 12.0)], account="acct-a"),
        *_pb_week([("11T10:00", 20.0), ("12T10:00", 21.0)], account="acct-b"),
    ], labels={"acct-a": "carol", "acct-b": "dave"})
    ordered = sorted(keys, key=keys.get)
    weeks = {"acct-a": [11, 12], "acct-b": [21]}
    names = {"acct-a": "carol", "acct-b": "dave"}

    def lines(reset_option):
        return [line for natural in ordered for line in (
            f"  # resets {PB_RESET}, {names[natural]}",
            f"  {reset_option}--root-key root-a --limit-key limit-weekly"
            f" --account {keys[natural]}")]

    expected = [weeks[natural] for natural in ordered]
    header = (PB + "no Codex 7-day quota window is known to be open. The last "
              f"ones reset at {PB_RESET}. To show one, run this again with:")
    code, out, err = _pb_run(ns, monkeypatch, capsys, "18T00:00")
    assert (code, out) == (2, "")
    assert err.splitlines() == [
        header, *lines(f"--reset-at {PB_RESET} "), PB_AGAIN.strip()]
    assert _pb_paste(ns, monkeypatch, capsys, "18T00:00", err, header) == expected
    # Both still open and idle: the default asks, without a reset.
    code, out, err = _pb_run(ns, monkeypatch, capsys, "15T00:00")
    assert (code, out) == (2, "")
    assert err.splitlines() == [PB_OPEN, *lines("")]
    assert _pb_paste(ns, monkeypatch, capsys, "15T00:00", err, PB_OPEN) == expected
    # `--reset-at` names the reset the user asked for, not the past one.
    header = (PB + "more than one Codex 7-day quota window has the reset time "
              f"{PB_RESET}. Run this again with one of these:")
    code, out, err = _pb_run(ns, monkeypatch, capsys, "15T00:00",
                             "--reset-at", PB_RESET)
    assert (code, out) == (2, "")
    assert err.splitlines() == [header, *lines(f"--reset-at {PB_RESET} ")]
    assert _pb_paste(ns, monkeypatch, capsys, "15T00:00", err, header) == expected


def test_1265_a_selector_line_keeps_the_account_that_was_asked_for(
    tmp_path, monkeypatch, capsys,
):
    """Detects a line printed for one account that, pasted on its own, shows
    another account's week of the same root and limit."""
    ns, keys = _pb_store(tmp_path, monkeypatch, [
        *_pb_week([("11T10:00", 10.0), ("12T10:00", 11.0)], account="acct-a"),
        *_pb_week([("11T10:00", 20.0), ("12T10:00", 21.0)], account="acct-a",
                  limit="limit-other"),
        *_pb_week([("14T10:00", 40.0), ("14T23:30", 41.0)], account="acct-b"),
    ], labels={"acct-a": "carol", "acct-b": "dave"})
    code, out, err = _pb_run(
        ns, monkeypatch, capsys, "15T00:00", "--account", "carol")
    assert (code, out) == (2, "")
    assert _pb_selector_lines(err, PB_OPEN) == [
        f"  --root-key root-a --limit-key {limit} --account {keys['acct-a']}"
        for limit in ("limit-other", "limit-weekly")]
    assert _pb_paste(
        ns, monkeypatch, capsys, "15T00:00", err, PB_OPEN) == [[21], [11]]


def test_1265_withheld_history_is_reported_as_withheld(
    tmp_path, monkeypatch, capsys,
):
    """Detects "no Codex week" (exit 2), or a breakdown without its 5-hour
    percents, while cctally is still restoring the history."""
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_CwRollout(
        "pb-withheld").quota(_july("15T10:00"), CW_RESET, 10.0)
        .quota(_july("15T11:00"), CW_RESET, 12.0)]})
    ns["reconcile_codex_quota_projection"](
        now=dt.datetime(2026, 7, 15, 12, tzinfo=UTC))
    quota = sys.modules["_cctally_quota"]
    sentence = "Codex quota is withheld while quota recovery is pending.\n"
    answers = [None]
    monkeypatch.setattr(
        quota, "codex_quota_withheld_reason",
        lambda *_a, **_k: answers.pop(0) if answers
        else quota.QUOTA_RECOVERY_PENDING)
    # The week was selected; only its 5-hour evidence is withheld.
    assert _pb_run(ns, monkeypatch, capsys, "15T12:00") == (3, "", PB + sentence)
    for argv in ((), ("--reset-at", CW_RESET), ("--account", "nobody")):
        assert _pb_run(ns, monkeypatch, capsys, "15T12:00", *argv) == (
            3, "", PB + sentence)
    code, out, err = _pb_run(ns, monkeypatch, capsys, "15T12:00",
                             "--reset-at", "2026-07-20")
    assert (code, out) == (2, "") and "--reset-at rejects date-only" in err
    code, out, err = _cw_run(ns, capsys, "--json")
    assert (code, out) == (3, "")
    assert err.endswith("Codex data could not be read: " + sentence), err


_FRESH = [("15T09:00", 10.0), ("15T11:30", 12.0)]     # at 15T12:00
_IDLE = [("14T09:00", 20.0), ("14T11:30", 21.0)]
_IDLE_PAIR = [("14T09:00", 30.0), ("14T11:31", 31.0)]
#: case -> (rows, the week the default shows at 15T12:00 or None: it asks)
_PB_DEFAULTS = {
    "the one week in use": (
        [*_pb_week(_FRESH, account="acct-a"),
         *_pb_week(_IDLE, account="acct-b")], [11, 12]),
    "no week in use": (
        [*_pb_week(_IDLE, account="acct-a"),
         *_pb_week(_IDLE_PAIR, account="acct-b")], None),
    # A session that began before an early reset still reports the old week.
    "the week that started last": (
        [*_pb_week([("12T09:00", 60.0), ("15T11:50", 61.0)],
                   reset="2026-07-16T09:00:00Z", path="/codex/old.jsonl"),
         *_pb_week(_IDLE)], [21]),
    "an account known from an older reading": (
        [*_pb_week([("11T09:00", 9.0)], account="acct-a"),
         *_pb_week(_FRESH)], [10, 11, 12]),
    "an unidentified reading of a shared week": (
        [*_pb_week(_FRESH, account="acct-a"),
         *_pb_week(_IDLE, account="acct-b"),
         *_pb_week([("15T11:40", 13.0)])], None),
    "a reading ahead of the clock": (
        [*_pb_week([*_FRESH, ("15T12:05", 12.0)])], [11, 12]),
    # A clock a few seconds slow makes a new week look like a coming one.
    "a week about to begin": (
        [*_pb_week([("15T11:58", 0.0), ("15T11:59", 1.0)],
                   reset="2026-07-22T12:00:20Z")], [1]),
    "a begun week beside one about to begin": (
        [*_pb_week([("15T11:58", 0.0), ("15T11:59", 1.0)],
                   limit="limit-next", reset="2026-07-22T12:00:20Z"),
         *_pb_week(_IDLE)], [21]),
}


@pytest.mark.parametrize("case", sorted(_PB_DEFAULTS))
def test_1265_the_default_shows_the_week_the_user_is_in(
    tmp_path, monkeypatch, capsys, case,
):
    """Detects another account's, a retired or a coming week shown as the
    current one, and a question where one week is plainly in use."""
    rows, expected = _PB_DEFAULTS[case]
    ns, _keys = _pb_store(tmp_path, monkeypatch, rows)
    if expected is None:
        code, out, err = _pb_run(ns, monkeypatch, capsys, "15T12:00")
        assert (code, out) == (2, "")
        weeks = _pb_paste(ns, monkeypatch, capsys, "15T12:00", err, PB_OPEN)
        assert len(weeks) == len({(r["limit"], r["account"]) for r in rows})
        return
    payload = _pb_json(ns, monkeypatch, capsys, "15T12:00")
    assert _percents(payload) == expected
    assert ("freshness" in payload) == (case != "a week about to begin")
    if case == "the week that started last":
        # The replaced week is over although its reset is still ahead.
        payload = _pb_json(ns, monkeypatch, capsys, "15T12:00",
                           "--reset-at", "2026-07-16T09:00:00Z")
        assert _percents(payload) == [61] and "freshness" not in payload


def test_1265_the_current_codex_home_goes_before_a_retired_one(
    tmp_path, monkeypatch, capsys,
):
    """Detects the week of a Codex home the user moved away from shown as the
    current one because its reading is newer, and a last reset that is not
    the last one retained."""
    ns, _keys = _pb_store(tmp_path, monkeypatch, [
        *_pb_week(_IDLE),
        *_pb_week(_FRESH, root="root-old", reset="2026-07-18T09:00:00Z")])
    monkeypatch.setattr(sys.modules["_cctally_cache"], "codex_root_withheld",
                        lambda _scope, root: root == "root-old")
    assert _percents(_pb_json(ns, monkeypatch, capsys, "15T12:00")) == [21]
    code, _out, err = _pb_run(ns, monkeypatch, capsys, "19T00:00")
    assert code == 2 and "add --reset-at 2026-07-18T09:00:00Z to" in err, err
    assert _percents(_pb_json(ns, monkeypatch, capsys, "19T00:00", "--reset-at",
                              "2026-07-18T09:00:00Z")) == [11, 12]


def test_1265_an_exact_account_key_wins_over_an_equal_label(
    tmp_path, monkeypatch, capsys,
):
    """Detects dave's week shown for carol's full key, because dave's label
    spells that key and `--root-key` leaves carol's week out."""
    import _lib_accounts
    carol = _lib_accounts.account_key("codex", "acct-a")
    ns, _keys = _pb_store(tmp_path, monkeypatch, [
        *_pb_week(_FRESH, account="acct-a"),
        *_pb_week(_IDLE, account="acct-b", root="root-b"),
    ], labels={"acct-a": "carol", "acct-b": carol})
    payload = _pb_json(ns, monkeypatch, capsys, "15T12:00", "--account", carol)
    assert (_percents(payload), payload["accountKey"]) == ([11, 12], carol)
    assert _pb_run(ns, monkeypatch, capsys, "15T12:00", "--root-key", "root-b",
                   "--account", carol) == (2, "", (
        PB + "no Codex 7-day quota window is recorded for this selection."
        + PB_USE + "\n"))


def _pb_five_hour(readings, **changed):
    return _pb_week(readings, **{
        "limit": "limit-five", "minutes": 300,
        "reset": "2026-07-11T12:00:00Z", **changed})


#: case -> (weekly rows, five-hour rows, argv, five-hour percent by threshold)
_PB_FIVE_HOUR = {
    "an old week, with later readings": (
        _pb_week([("11T08:00", 10.0), ("11T10:00", 11.0), ("11T11:00", 12.0)]),
        [*_pb_five_hour([("11T09:00", 25.0), ("11T10:30", 40.0)]),
         *_pb_five_hour([("11T11:01", 55.0), ("15T11:00", 90.0)],
                        limit="limit-five-later")],
        (), {11: 25.0, 12: 40.0}),
    # Only a reading after the last crossing names the five-hour account.
    "an account named later": (
        _pb_week([("11T08:00", 10.0), ("11T10:00", 11.0)], account="acct-a"),
        [*_pb_five_hour([("11T09:00", 25.0)]),
         *_pb_five_hour([("11T11:30", 60.0)], account="acct-a")],
        ("--account", "carol"), {11: 25.0}),
    # The week's newest label names its pool, not the first one retained.
    "a changed label": (
        _pb_week([("11T08:00", 10.0, "codex_old"),
                  ("11T10:00", 11.0, "codex_new")]),
        [*_pb_five_hour([("11T09:00", 25.0)], limit_id="codex_new"),
         *_pb_five_hour([("11T09:30", 70.0)], limit="limit-five-old",
                        limit_id="codex_old")],
        (), {11: 25.0}),
    # The maintained summary does not hold a reset SQLite cannot read.
    "a reading the summary cannot name": (
        _pb_week([("11T08:00", 10.0), ("11T10:00", 11.0)]),
        _pb_five_hour([("11T09:00", 25.0)], reset="20260711T120000Z"),
        (), {11: 25.0}),
}


@pytest.mark.parametrize("case", sorted(_PB_FIVE_HOUR))
def test_1266_each_crossing_shows_its_own_five_hour_percent(
    tmp_path, monkeypatch, capsys, case,
):
    """Detects a wrong or missing 5-hour percent in the breakdown of an old
    week, now that its evidence is no longer read to the end of history."""
    weekly, five_hour, argv, expected = _PB_FIVE_HOUR[case]
    ns, _keys = _pb_store(tmp_path, monkeypatch, [*weekly, *five_hour],
                          labels={"acct-a": "carol"})
    quota = sys.modules["_cctally_quota"]
    reads = []
    real = quota.load_codex_quota_observations

    def recorded(**kwargs):
        reads.append(real(**kwargs))
        return reads[-1]

    monkeypatch.setattr(quota, "load_codex_quota_observations", recorded)
    payload = _pb_json(ns, monkeypatch, capsys, "15T12:00", "--reset-at",
                       PB_RESET, *argv)
    assert {row["percentThreshold"]: row["fiveHourPercentAtCrossing"]
            for row in payload["milestones"]} == expected
    assert payload["identity"]["limitId"] == weekly[-1]["limit_id"]
    if case == "an old week, with later readings":
        assert [o.used_percent for o in reads[-1]
                if o.identity.window_minutes == 300] == [25.0, 40.0], (
            "the five-hour read went past the last crossing")


def test_1266_a_hook_s_commit_does_not_mix_two_states_of_the_evidence(
    tmp_path, monkeypatch, capsys,
):
    """Detects a 5-hour percent taken from half-placed evidence, because a
    hook committed between the withholding decision and the readings."""
    ns, _keys = _pb_store(tmp_path, monkeypatch, [
        *_pb_week([("11T08:00", 10.0), ("11T10:00", 11.0)]),
        *_pb_five_hour([("11T09:00", 25.0)])])
    quota = sys.modules["_cctally_quota"]
    real = quota.codex_quota_withheld_reason
    commits = []

    def then_a_hook_commits(conn, **kwargs):
        answer = real(conn, **kwargs)
        with contextlib.closing(sqlite3.connect(
                sys.modules["_cctally_core"].CACHE_DB_PATH)) as hook:
            commits.append(hook.execute(
                "UPDATE quota_window_snapshots SET used_percent ="
                " used_percent + 1 WHERE window_minutes = 300").rowcount)
            hook.commit()
        return answer

    monkeypatch.setattr(
        quota, "codex_quota_withheld_reason", then_a_hook_commits)
    shown = [_pb_json(ns, monkeypatch, capsys, "15T12:00")["milestones"][0][
        "fiveHourPercentAtCrossing"] for _ in range(2)]
    # Two decisions a run, one commit after each: the second one's readings
    # are the state that decision saw.
    assert commits == [1, 1, 1, 1]
    assert shown == [26.0, 28.0]


# ── #1195 T8: a Codex command meeting a Claude busy through a replay ────────

_T8_TOTALS = "Codex totals are unavailable because cache.db stayed busy; try again."
_T8_QUOTA_ROUTES = {
    # The automatic post-unlock reconciliation of the report's Codex sync.
    "codex-daily": (["codex-daily", "--json"], _T8_TOTALS),
    # The explicit reconciliation alone (no Codex sync).
    "quota-history": (["codex", "quota", "history", "--no-sync", "--json"],
                      None),
}


class _T8KeepsClaudeCost:
    """The #1076 fixture's monkeypatch, minus its stubbed Claude cost read:
    the replayed Claude cost sync must really read (and sync) cache.db."""

    def __init__(self, monkeypatch) -> None:
        self._mp = monkeypatch

    def setitem(self, mapping, name, value):
        if name != "_sum_cost_for_range":
            self._mp.setitem(mapping, name, value)

    def __getattr__(self, name):
        return getattr(self._mp, name)


def _t8_replay_store(tmp_path, monkeypatch, pending: str):
    """The #1076 armed quota store with a stale quota certificate (so a
    reconciliation applies a pass) and one pending Claude record: a
    `sync_week` operation, or an observation crossing weekly milestones.
    New Claude transcript lines give the replay's Claude sync a walk.
    Returns ``(ns, cache, jr, now)``."""
    import _lib_journal as jl
    from test_codex_quota_alert_axes import _off_hook_store
    from helpers.quota_projection_dump import (
        append_one_observation_to_live_window)
    from test_901_sync_transactions import _claude_line

    fx = _off_hook_store(tmp_path, _T8KeepsClaudeCost(monkeypatch),
                         obligation=False,
                         uncertified_row=False, full_codex_budget=False)
    ns, cache, jr, now = fx["ns"], fx["cache"], fx["jr"], fx["now"]
    monkeypatch.setenv("CCTALLY_AS_OF", now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    # Drain the fixture's own Claude observation, then stale the quota
    # certificate so the command's reconciliation applies a pass.
    assert jr.run_stats_ingest(mode="opportunistic").ran
    append_one_observation_to_live_window(ns)
    if pending == "sync-week-op":
        jr.append_record(jl.make_op(
            at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), src="sync-week",
            payload={"kind": "sync_week", "week_start": None,
                     "week_end": None, "week_start_name": None,
                     "mode": "auto", "offline": False, "project": None}))
    else:
        resets = int((now - dt.timedelta(minutes=1)
                      + dt.timedelta(days=3)).timestamp())
        jr.append_record(jl.make_obs(
            at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), src="record-usage",
            provider="claude",
            payload={"weekly_percent": 43.5, "source": "statusline",
                     "resets_at": resets}))
    config = tmp_path / "claude-config"
    projects = config / "projects" / "-synthetic-1195"
    projects.mkdir(parents=True)
    with (projects / "t8.jsonl").open("w", encoding="utf-8") as fh:
        for number in range(1, 3):
            fh.write(_claude_line("t8", number, f"t8 line {number}"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return ns, cache, jr, now


def _t8_hold_at_replay(monkeypatch, ns, writer) -> list:
    """The competitor takes cache.db as a replayed Claude cost sync begins
    (the `sync_week` fold or the milestone cost sync, each re-entering
    `cmd_sync_week` with the cycle connection). Records each replay's
    exception type name (None on success)."""
    replays: list = []
    real_sync_week = ns["cmd_sync_week"]

    def replayed_claude_sync(*args, **kwargs):
        if kwargs.get("conn") is None:
            return real_sync_week(*args, **kwargs)
        writer.hold()
        try:
            result = real_sync_week(*args, **kwargs)
        except BaseException as exc:
            replays.append(type(exc).__name__)
            raise
        replays.append(None)
        return result

    monkeypatch.setitem(ns, "cmd_sync_week", replayed_claude_sync)
    return replays


@pytest.mark.timeout(240)
@pytest.mark.parametrize("mode", ["whole_call"])
@pytest.mark.parametrize("pending", ["sync-week-op"])
@pytest.mark.parametrize("route", ['codex-daily'])
def test_1195_t8_a_codex_command_refuses_a_claude_busy_in_its_replay(
    tmp_path, monkeypatch, capsys, route, pending, mode,
):
    """#1195 T8 (A9, R-c). The Codex command's reconciliation takes its
    applying path (a stale quota certificate) and replays a pending Claude
    `sync_week` operation, or a Claude observation crossing a weekly
    milestone, whose Claude sync meets a competitor holding cache.db.
    Detects: that Claude busy escaping the Codex boundary as `Error: database
    is locked` (rc 1); the milestone cost sync swallowing it so the command
    renders totals after the competitor lets go; and the Codex boundary's
    report-owned mark leaking past the command."""
    from test_901_sync_transactions import (
        _1195_spy_cache_connections, _busy_cache_policy, _CacheWriter,
        _StatementSpy)
    import _cctally_core

    ns, cache, _jr, _now = _t8_replay_store(tmp_path, monkeypatch, pending)
    spy = _StatementSpy()
    _1195_spy_cache_connections(monkeypatch, spy)
    _busy_cache_policy(monkeypatch, 300)
    writer = _CacheWriter(_cctally_core.CACHE_DB_PATH)
    if mode == "release_at_first_busy":
        spy.on_busy = writer.release
    replays = _t8_hold_at_replay(monkeypatch, ns, writer)
    argv, sentence = _T8_QUOTA_ROUTES[route]
    if sentence is None:
        sentence = cache.CODEX_QUOTA_BUSY_MESSAGE
    capsys.readouterr()
    try:
        code = ns["main"](argv)
        captured = capsys.readouterr()
    finally:
        writer.close()
    assert replays, "premise: the reconciliation replayed no Claude sync"
    assert replays[0] == "ClaudeCacheBusy", replays
    assert (code, captured.out) == (3, ""), (code, captured.out, captured.err)
    assert captured.err.strip().splitlines()[-1] == sentence, captured.err
    assert cache.is_report_owned() is False
    assert cache._active_codex_read_policy() is None


# ── #1195 T10 (Codex routes): a busy inside the correction-recovery retry ──


# ── #1267: `codex weekly` by quota week ─────────────────────────────────────

def _wk_readings(series, *, start="2026-07-13T09:00:00Z"):
    """Readings of one identity and reset, ``(minutes after start, percent)``,
    in stored order: equal minutes keep their position in ``series``."""
    import _lib_quota as q
    base = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
    identity = q.QuotaWindowIdentity(
        source="codex", source_root_key="root", logical_limit_key="limit",
        observed_slot="primary", window_minutes=10_080)
    return [q.QuotaObservation(
        identity=identity, captured_at=base + dt.timedelta(minutes=minute),
        used_percent=float(percent), resets_at=base + dt.timedelta(days=7),
        source_path="/r.jsonl", line_offset=offset)
        for offset, (minute, percent) in enumerate(series)]


#: The fall 100 → 0 at minute 10, confirmed at minute 45.
_WK_FALL = [(0, 100), (10, 0), (20, 1), (30, 2), (45, 3)]
_WK_IN_PLACE = {
    # 12 May 2026: 18 minutes of low readings, then the old percent again.
    "a-short-return-is-no-reset": (
        [(0, 93), (10, 0), (16, 8), (22, 16), (28, 12), (40, 97)], []),
    # 30 May 2026: the percent stays low for the rest of the week.
    "a-lasting-fall-is-a-reset": (
        [(0, 97), (10, 0)] + [(20 + 20 * i, 1 + i) for i in range(11)], [10]),
    # 11 July 2026: two later readings prove nothing.
    "two-later-readings-are-not-enough": (
        [(0, 18), (10, 0), (60, 1), (120, 2)], []),
    # 13 July 2026: heavy use after the reset climbs back step by step.
    "a-real-climb-keeps-the-reset": (
        [(0, 100), (10, 0), (25, 5), (40, 15), (60, 30), (80, 45), (100, 60),
         (120, 80), (154, 99)], [10]),
    "a-stale-return-then-a-real-reset": (
        [(0, 8), (10, 0), (20, 90), (30, 0), (45, 6), (55, 7), (70, 8)], [30]),
    "two-resets-in-one-window": (
        [(0, 80), (10, 0), (20, 10), (30, 20), (45, 30), (60, 0), (70, 3),
         (80, 4), (100, 5)], [10, 60]),
    "thirty-minutes-are-needed": (
        [(0, 50), (10, 0), (15, 1), (20, 2), (39, 3)], []),
    "equal-capture-times-count-once": (
        [(0, 50), (10, 0), (20, 1), (20, 2), (20, 3), (45, 4)], []),
    "a-fall-inside-one-capture-time": (
        [(10, 50), (10, 0), (20, 1), (30, 2), (45, 3)], [10]),
    "a-small-fall-is-no-reset": (
        [(0, 5), (10, 1), (20, 1), (30, 1), (45, 1)], []),
    "a-jump-over-a-quarter-withdraws": (_WK_FALL + [(60, 97)], []),
    "a-jump-over-a-half-withdraws": (_WK_FALL + [(60, 30), (80, 90)], []),
    "a-reset-after-a-withdrawal": (
        _WK_FALL + [(60, 97), (70, 0), (80, 1), (90, 2), (110, 3)], [70]),
    # The second reset settles the first; the jump undoes only the second.
    "a-later-jump-undoes-only-the-latest": (
        _WK_FALL + [(50, 20), (60, 0), (70, 1), (80, 2), (95, 3), (120, 80)],
        [10]),
}


@pytest.mark.parametrize("case", sorted(_WK_IN_PLACE))
def test_1267_which_falls_divide_a_week(case):
    """A false reset row, or a real in-place reset that gets none."""
    import _cctally_codex_weeks as weeks
    series, expected = _WK_IN_PLACE[case]
    readings = _wk_readings(series)
    start = readings[0].captured_at - dt.timedelta(minutes=series[0][0])
    cuts = weeks.in_place_cuts(readings)
    assert [(instant - start) // dt.timedelta(minutes=1)
            for instant, _reading in cuts] == expected
    assert all(reading.captured_at == instant and reading.used_percent <= 1
               for instant, reading in cuts)


def _wk(at: str) -> str:
    """``06-12T09:00`` as the instant of 2026 that the command writes."""
    return f"2026-{at}:00Z"


def _wk_rollout(session: str, *, quota=(), usage=(), model="gpt-5") -> _CwRollout:
    """``quota``: ``(at, reset, percent[, keywords])``. ``usage``: ``(at, n)``
    uses ``2**n`` tokens, so a total names the calls it holds."""
    events = [(_wk(row[0]), "quota", row) for row in quota]
    events += [(_wk(row[0]), "usage", row) for row in usage]
    rollout = _CwRollout(session, at="2026-01-01T00:00:00Z", model=model)
    for at, kind, row in sorted(events, key=lambda event: event[0]):
        if kind == "usage":
            rollout.usage(at, 2 ** row[1])
        else:
            rollout.quota(at, _wk(row[1]), row[2], **(row[3] if row[3:] else {}))
    return rollout


def _wk_calls(figures) -> "set[int]":
    tokens = figures["inputTokens"] if figures else 0
    return {bit for bit in range(tokens.bit_length()) if tokens >> bit & 1}


def _wk_run(ns, capsys, *argv: str) -> "tuple[int, str, str]":
    capsys.readouterr()
    code = ns["main"](["codex", "weekly", "--speed", "standard", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _wk_json(ns, capsys, *argv: str) -> dict:
    code, out, err = _wk_run(ns, capsys, "--json", *argv)
    assert code == 0, err
    return json.loads(out)


def _wk_rows(payload: dict, section: "str | None" = None) -> "list[tuple]":
    return [
        (row["weekStartAt"], row["weekEndAt"], row["weekSource"],
         _wk_calls(row), row["usedPct"])
        for row in payload["weekly"] if section in (None, row["section"])]


def _wk_cost(ns, calls) -> float:
    return sum(ns["_calculate_codex_entry_cost"](
        "gpt-5", 2 ** bit, 0, 0, 0, speed="standard") for bit in calls)


_WK_SECONDARY = {"slot": "secondary", "limit_id": None}
_WK_PRIMARY = {"slot": "primary"}


def _wk_main_store(tmp_path, monkeypatch, **kw):
    """One limit through an early reset with a move to another slot, a gap, an
    in-place reset, a second gap and the present week."""
    return _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-main",
        quota=[
            ("06-09T10:00", "06-15T09:00", 40, _WK_SECONDARY),
            ("06-11T10:00", "06-15T09:00", 55, _WK_SECONDARY),
            ("06-12T10:00", "06-19T09:00", 5, _WK_PRIMARY),
            ("06-18T10:00", "06-19T09:00", 80, _WK_PRIMARY),
            ("06-24T10:00", "06-29T09:00", 97, _WK_PRIMARY),
            ("06-25T10:00", "06-29T09:00", 0, _WK_PRIMARY),
            ("06-25T10:20", "06-29T09:00", 1, _WK_PRIMARY),
            ("06-25T10:40", "06-29T09:00", 2, _WK_PRIMARY),
            ("06-27T10:00", "06-29T09:00", 6, _WK_PRIMARY),
            ("07-15T10:00", "07-20T09:00", 41, _WK_PRIMARY),
        ],
        usage=[
            ("06-01T00:00", 0), ("06-03T00:00", 1), ("06-10T00:00", 2),
            ("06-12T09:00", 3), ("06-14T00:00", 4), ("06-20T00:00", 5),
            ("06-23T00:00", 6), ("06-25T10:00", 7), ("06-28T00:00", 8),
            ("07-01T00:00", 9), ("07-14T00:00", 10),
        ])]}, **kw)


_WK_MAIN_ROWS = [
    (_wk("05-25T09:00"), _wk("06-01T09:00"), "extrapolated", {0}, None),
    (_wk("06-01T09:00"), _wk("06-08T09:00"), "extrapolated", {1}, None),
    (_wk("06-08T09:00"), _wk("06-12T09:00"), "reset", {2}, 55.0),
    (_wk("06-12T09:00"), _wk("06-19T09:00"), "reset", {3, 4}, 80.0),
    (_wk("06-22T09:00"), _wk("06-25T10:00"), "reset", {6}, 97.0),
    (_wk("06-25T10:00"), _wk("06-29T09:00"), "reset", {7, 8}, 6.0),
    (_wk("07-13T09:00"), _wk("07-20T09:00"), "reset", {10}, 41.0),
]


def test_1267_every_call_is_in_its_quota_week_or_outside(
    tmp_path, monkeypatch, capsys,
):
    """Usage counted twice, lost or given to the wrong week around an early
    reset, an in-place reset, a slot move and the gaps between weeks."""
    ns, roots = _wk_main_store(tmp_path, monkeypatch)
    payload = _wk_json(ns, capsys)
    assert (payload["schemaVersion"], payload["weekBasis"]) == (2, "reset")
    assert _wk_rows(payload) == _WK_MAIN_ROWS
    (section,) = payload["sections"]
    assert section["state"] == "ok"
    assert section["sourceRootKey"] == roots["home-a"]
    assert {row["section"] for row in payload["weekly"]} == {section["key"]}
    assert _wk_calls(section["outside"]) == {5, 9}
    assert _wk_calls(payload["totals"]) == set(range(11))
    assert section["totals"] == payload["totals"]
    assert payload["totals"]["costUSD"] == pytest.approx(
        _wk_cost(ns, range(11)), abs=1e-9)
    for row in payload["weekly"]:
        cost, percent = _wk_cost(ns, _wk_calls(row)), row["usedPct"]
        assert row["costUSD"] == pytest.approx(cost, abs=1e-9)
        assert row["dollarsPerPercent"] == (
            pytest.approx(cost / percent, abs=1e-9) if percent else None)
        assert row["dollarsPerPercentWithheldReason"] is None
    assert [row["resetsAt"] for row in payload["weekly"]] == [
        None, None, _wk("06-15T09:00"), _wk("06-19T09:00"),
        _wk("06-29T09:00"), _wk("06-29T09:00"), CW_RESET]
    assert _wk_rows(_wk_json(ns, capsys, "--order", "desc")) == _WK_MAIN_ROWS[::-1]


def test_1267_calendar_weeks_hold_the_same_calls(tmp_path, monkeypatch, capsys):
    """`--calendar-weeks` counting other calls than the default, or a script
    that gets version 2 where it asked for the weeks it always had."""
    ns, _roots = _wk_main_store(tmp_path, monkeypatch)
    by_quota = _wk_json(ns, capsys)
    calendar = _wk_json(ns, capsys, "--calendar-weeks")
    assert list(calendar) == [
        "schemaVersion", "weekly", "totals", "weekBasis", "weekStartDay"]
    assert (calendar["schemaVersion"], calendar["weekBasis"],
            calendar["weekStartDay"]) == (1, "calendar", "monday")
    assert calendar["weekly"][0]["week"] == "Jun 01, 2026"
    assert set(calendar["weekly"][0]) == {
        "week", "inputTokens", "cachedInputTokens", "outputTokens",
        "reasoningOutputTokens", "totalTokens", "costUSD", "models"}
    assert _wk_calls(calendar["totals"]) == _wk_calls(by_quota["totals"])
    # The days of one range hold the same calls in both modes.
    since = _wk_json(ns, capsys, "--since", "2026-06-22", "--until", "2026-06-28",
                     "--calendar-weeks")
    assert _wk_calls(since["totals"]) == {6, 7, 8}


def test_1267_a_date_range_keeps_its_first_week_whole_and_stops_at_its_end(
    tmp_path, monkeypatch, capsys,
):
    """A first week cut short under a full week's percent, or a last week that
    shows a percent or a reset from after `--until`."""
    ns, _roots = _wk_main_store(tmp_path, monkeypatch)
    payload = _wk_json(ns, capsys, "--since", "2026-06-15", "--until", "2026-06-24")
    assert _wk_rows(payload) == [
        _WK_MAIN_ROWS[3],
        (_wk("06-22T09:00"), _wk("06-29T09:00"), "reset", {6}, 97.0)]
    assert _wk_calls(payload["sections"][0]["outside"]) == {5}
    # Recorded only after the end: its bounds are known, its percent is not.
    early = _wk_json(ns, capsys, "--since", "2026-06-22", "--until", "2026-06-23")
    assert _wk_rows(early) == [
        (_wk("06-22T09:00"), _wk("06-29T09:00"), "reset", {6}, None)]
    # Steps back keep their first week whole too.
    back = _wk_json(ns, capsys, "--since", "2026-06-04", "--until", "2026-06-07")
    assert _wk_rows(back) == [_WK_MAIN_ROWS[1]]


def _wk_sections(payload: dict) -> "dict[str, dict]":
    return {section["label"]: section for section in payload["sections"]}


def _wk_mixed_store(tmp_path, monkeypatch):
    """Two accounts, a model pool, and usage without an account or a root:
    ``(ns, root key, carol's key, dave's key)``."""
    import _lib_accounts
    spark = {"slot": "primary", "limit_id": "codex_bengalfox",
             "limit_name": "GPT-5.3-Codex-Spark"}
    main = _wk_rollout("wk-acct", quota=[
        ("07-14T10:00", "07-20T09:00", 41, _WK_PRIMARY),
        ("07-14T11:00", "07-20T09:05", 12, _WK_SECONDARY),
        # The pool moves from one slot to the other at its early reset.
        ("07-02T10:00", "07-08T09:00", 30, spark),
        ("07-06T10:00", "07-12T09:00", 7, {**spark, "slot": "secondary"}),
    ], usage=[("07-14T12:00", 0), ("07-14T12:01", 1), ("07-14T12:02", 2),
              ("07-14T12:03", 3), ("07-01T12:00", 4)])
    pool = _wk_rollout("wk-pool", model="gpt-5.3-codex-spark", usage=[
        ("07-03T00:00", 5), ("07-06T00:00", 6)])
    ns, roots = _cw_home(tmp_path, monkeypatch, {"home-a": [main, pool]})
    _cw_register_accounts(ns, {"acct-a": "carol", "acct-b": "dave"})
    carol, dave = (_lib_accounts.account_key("codex", name)
                   for name in ("acct-a", "acct-b"))
    for at, account in (("07-14T10:00", carol), ("07-14T11:00", dave),
                        ("07-02T10:00", carol), ("07-06T10:00", carol)):
        assert _cw_cache_exec(
            ns, "UPDATE quota_window_snapshots SET account_key = ?"
                " WHERE captured_at_utc = ?", (account, _wk(at))) == 1
    for bit, account in ((0, carol), (1, dave), (4, carol), (5, carol), (6, carol)):
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = ?", (account, 2 ** bit)) == 1
    assert _cw_cache_exec(
        ns, "UPDATE codex_session_entries SET source_root_key = NULL"
            " WHERE input_tokens = 8") == 1
    return ns, roots["home-a"], carol, dave


def test_1267_accounts_roots_and_pools_keep_their_own_weeks(
    tmp_path, monkeypatch, capsys,
):
    """One account's usage under another's percent, a pool's usage in the
    account's week, and usage without an account, a root or a window that
    disappears."""
    import _lib_accounts
    ns, root, carol, dave = _wk_mixed_store(tmp_path, monkeypatch)
    payload = _wk_json(ns, capsys)
    found = {
        (section["sourceRootKey"], section["accountKey"], section["pool"]): (
            section["state"], _wk_rows(payload, section["key"]),
            _wk_calls(section["outside"]))
        for section in payload["sections"]}
    none = _lib_accounts.UNATTRIBUTED
    monday = (_wk("07-13T00:00"), _wk("07-20T00:00"), "calendar")
    carol_first = (_wk("06-29T09:00"), _wk("07-06T09:00"), "extrapolated", {4}, None)
    assert found == {
        (root, carol, None): ("ok", [
            carol_first,
            (_wk("07-13T09:00"), _wk("07-20T09:00"), "reset", {0}, 41.0)], set()),
        (root, dave, None): ("ok", [
            (_wk("07-13T09:05"), _wk("07-20T09:05"), "reset", {1}, 12.0)], set()),
        (root, carol, "gpt-5.3-codex-spark"): ("ok", [
            (_wk("07-01T09:00"), _wk("07-05T09:00"), "reset", {5}, 30.0),
            (_wk("07-05T09:00"), _wk("07-12T09:00"), "reset", {6}, 7.0)], set()),
        (root, none, None): ("no_history", [(*monday, {2}, None)], set()),
        (None, none, None): ("no_history", [(*monday, {3}, None)], set()),
    }
    assert _wk_calls(payload["totals"]) == set(range(7))
    # A selector takes sections; it never moves a call to another owner.
    for argv, expected in (
        (("--account", "carol"), {0, 4, 5, 6}),
        (("--account", dave), {1}),
        (("--account", "unattributed"), {2, 3}),
        (("--root-key", root), {0, 1, 2, 4, 5, 6}),
    ):
        assert _wk_calls(_wk_json(ns, capsys, *argv)["totals"]) == expected, argv
    # Printed names: accounts by label, and what has none says so.
    _code, out, _err = _wk_run(ns, capsys)
    for name in ("carol", "dave", "no recorded account", "gpt-5.3-codex-spark"):
        assert name in out, out


def test_1267_usage_without_an_account_stays_visible_beside_one_account(
    tmp_path, monkeypatch, capsys,
):
    """Usage without an account that joins the one known account or vanishes,
    and account keys that appear on an installation with a single account."""
    ns, _roots, account_a, _b = _cw_account_store(
        tmp_path, monkeypatch, second_window=False, labels={"acct-a": "carol"})
    assert _cw_cache_exec(
        ns, "UPDATE codex_session_entries SET account_key = ?"
            " WHERE input_tokens = 5000", (account_a,)) == 1
    payload = _wk_json(ns, capsys)
    assert account_a not in json.dumps(payload)
    assert [(section["pool"], section["totals"]["inputTokens"])
            for section in payload["sections"]] == [
        (None, 5_300), ("gpt-5.3-codex-spark", 60_000), (None, 40)]
    assert payload["sections"][-1]["label"] == "no recorded account"


def _wk_lent_store(tmp_path, monkeypatch, *, quota=(), own=()):
    """One account whose older windows, and one that overlaps the present week,
    were recorded without it: ``(ns, its key)``. ``own`` and ``quota`` add
    readings with and without the account."""
    import _lib_accounts
    named = [("06-24T10:00", "06-29T09:00", 20),
             ("07-15T10:00", "07-20T09:00", 41), *own]
    nameless = [
        ("06-02T10:00", "06-08T09:00", 40),
        ("06-16T10:00", "06-22T09:00", 97), ("06-17T10:00", "06-22T09:00", 0),
        ("06-17T10:20", "06-22T09:00", 1), ("06-17T10:40", "06-22T09:00", 2),
        ("06-20T10:00", "06-22T09:00", 6), ("07-12T10:00", "07-18T09:00", 30)]
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-lent", quota=[*named, *nameless, *quota], usage=[
            ("05-28T00:00", 0), ("06-03T00:00", 1), ("06-14T00:00", 2),
            ("06-16T00:00", 3), ("06-18T00:00", 4), ("06-25T00:00", 5),
            ("07-12T00:00", 6), ("07-14T00:00", 7)])]})
    _cw_register_accounts(ns, {"acct-a": "carol"})
    carol = _lib_accounts.account_key("codex", "acct-a")
    for at, _reset, _used in named:
        assert _cw_cache_exec(
            ns, "UPDATE quota_window_snapshots SET account_key = ?"
                " WHERE captured_at_utc = ?", (carol, _wk(at))) == 1
    _cw_cache_exec(ns, "UPDATE codex_session_entries SET account_key = ?", (carol,))
    return ns, carol


_WK_LENT_ROWS = [
    (_wk("05-25T09:00"), _wk("06-01T09:00"), "extrapolated", {0}, None),
    (_wk("06-01T09:00"), _wk("06-08T09:00"), "reset", {1}, None),
    (_wk("06-15T09:00"), _wk("06-17T10:00"), "reset", {3}, None),
    (_wk("06-17T10:00"), _wk("06-22T09:00"), "reset", {4}, None),
    (_wk("06-22T09:00"), _wk("06-29T09:00"), "reset", {5}, 20.0),
    (_wk("07-11T09:00"), _wk("07-13T09:00"), "reset", {6}, None),
    (_wk("07-13T09:00"), _wk("07-20T09:00"), "reset", {7}, 41.0),
]


def test_1267_a_week_recorded_without_an_account_holds_its_usage(
    tmp_path, monkeypatch, capsys,
):
    """Months of usage outside every week because their windows name no account,
    a percent that may be another account's, or a selector or a date range that
    gives the same usage another week."""
    ns, carol = _wk_lent_store(tmp_path, monkeypatch)
    payload = _wk_json(ns, capsys)
    mine, nameless = payload["sections"]
    assert _wk_rows(payload, mine["key"]) == _WK_LENT_ROWS
    assert _wk_calls(mine["outside"]) == {2}
    assert [row["dollarsPerPercentWithheldReason"] for row in payload["weekly"]] == [
        None, *["unattributed_window"] * 3, None, "unattributed_window", None]
    assert _wk_rows(payload, nameless["key"]) == []
    assert [(w["startAt"], w["usedPercent"], w["reason"])
            for w in nameless["withheld"]] == [
        (_wk(start), percent, "bounds_used_by_account") for start, percent in (
            ("06-01T09:00", 40.0), ("06-15T09:00", 6.0), ("07-11T09:00", 30.0))]
    assert _wk_calls(payload["totals"]) == set(range(8))
    _code, out, _err = _wk_run(ns, capsys)
    assert "names no account" in out

    alone = _wk_json(ns, capsys, "--account", carol)
    assert _wk_rows(alone) == _WK_LENT_ROWS
    # Without usage of its own, a shared report is about the weeks it names.
    _code, shared, _err = _wk_run(ns, capsys, "--account", "unattributed",
                                  "--format", "md", "--output", "-", "--tz", "utc")
    assert "period: 2026-06-01T09:00:00Z..2026-07-15T12:00:00Z" in shared, shared
    # The week of 1 June ends before the range and still ends the steps back.
    late = _wk_json(ns, capsys, "--since", "2026-06-13")
    assert _wk_rows(late) == _WK_LENT_ROWS[2:]
    assert _wk_calls(late["sections"][0]["outside"]) == {2}
    inside = _wk_json(ns, capsys, "--since", "2026-06-18", "--until", "2026-06-25")
    assert [row[:4] for row in _wk_rows(inside)] == [
        row[:4] for row in _WK_LENT_ROWS[3:5]]


@pytest.mark.parametrize("other, its_calls", [("acct-b", set()), (None, {3})])
def test_1267_a_week_that_several_used_stays_without_an_account(
    tmp_path, monkeypatch, capsys, other, its_calls,
):
    """A week of two accounts, or one with usage of nobody, that is given to
    one of them; or `$0.000` per 1% where the usage was somebody else's."""
    import _lib_accounts
    ns, _carol = _wk_lent_store(tmp_path, monkeypatch)
    key = other and _lib_accounts.account_key("codex", other)
    assert _cw_cache_exec(
        ns, "UPDATE codex_session_entries SET account_key = ?"
            " WHERE input_tokens = 8", (key,)) == 1
    payload = _wk_json(ns, capsys)
    nameless = _wk_sections(payload)["no recorded account"]
    assert [row[2:] for row in _wk_rows(payload, nameless["key"])] == [
        ("reset", its_calls, 97.0), ("reset", set(), 6.0)]
    assert [(row["dollarsPerPercent"] is None, row["dollarsPerPercentWithheldReason"])
            for row in payload["weekly"] if row["section"] == nameless["key"]] == [
        (not its_calls, None), (True, None)]
    assert len(nameless["withheld"]) == 2
    mine = payload["sections"][0]
    assert _wk_rows(payload, mine["key"]) == [
        row for row in _WK_LENT_ROWS if row[0][5:10] not in ("06-15", "06-17")]
    assert _wk_calls(mine["outside"]) == {2, 4}


@pytest.mark.parametrize("own, nameless, blanked", [
    ([], ("06-23T10:00", "06-25T09:00", 50), {"06-22T09:00": 20.0}),
    ([("06-27T10:00", "07-03T09:00", 10), ("06-27T12:00", "06-29T09:00", 30)],
     ("06-24T21:00", "07-01T20:00", 5),
     {"06-22T09:00": 30.0, "06-26T09:00": 10.0}),
], ids=["a-lent-one", "two-known-ones-with-a-lent-one-between"])
def test_1267_a_known_week_that_ran_beside_another_has_no_rate(
    tmp_path, monkeypatch, capsys, own, nameless, blanked,
):
    """A `$/1%` from usage that a week without an account was measuring too, or
    that two weeks of the account were, with such a week between them."""
    ns, _carol = _wk_lent_store(tmp_path, monkeypatch, quota=[nameless], own=own)
    assert {row["weekStartAt"]: row["usedPct"]
            for row in _wk_json(ns, capsys)["weekly"]
            if row["dollarsPerPercentWithheldReason"] == "overlapping_windows"} == {
        _wk(start): percent for start, percent in blanked.items()}


def test_1267_the_weeks_of_many_years_match_the_stored_blocks(
    tmp_path, monkeypatch, capsys,
):
    """A bounded quota read that leaves out old weeks or their percents."""
    first = dt.datetime(2021, 7, 5, 9, tzinfo=UTC)
    rollout = _CwRollout("wk-years", at="2021-07-01T00:00:00Z")
    for index in range(261):
        start = first + index * dt.timedelta(days=7)
        seen = (start + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rollout.quota(seen, (start + dt.timedelta(days=7)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"), 1 + index % 90)
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [rollout]})
    ns["reconcile_codex_quota_projection"](now=dt.datetime(2026, 7, 15, tzinfo=UTC))
    with contextlib.closing(ns["open_db"]()) as conn:
        stored = [
            (dt.datetime.fromisoformat(reset), percent)
            for reset, percent in conn.execute(
                "SELECT resets_at_utc, current_percent FROM quota_window_blocks"
                " WHERE window_minutes = 10080 ORDER BY resets_at_utc")]
    assert len(stored) == 261
    rows = _wk_json(ns, capsys)["weekly"]
    assert [(dt.datetime.fromisoformat(row["resetsAt"].replace("Z", "+00:00")),
             row["usedPct"]) for row in rows] == stored


# The open week, in the default and in `--current-window`.
_WK_OPEN = {
    "one-window": [("07-15T10:00", "07-20T09:00", 41, _WK_PRIMARY)],
    # Two standard slots 120 s apart; the earlier one has expired.
    "a-slot-that-just-expired": [
        ("07-09T10:00", "07-15T11:59", 90, _WK_SECONDARY),
        ("07-09T11:00", "07-15T12:01", 30, _WK_PRIMARY)],
    # The standard limit has expired; the live window has another limit ID.
    "another-limit-is-the-live-one": [
        ("07-07T10:00", "07-13T09:00", 66, _WK_PRIMARY),
        ("07-15T10:00", "07-20T09:00", 41,
         {"slot": "primary", "limit_id": "codex_other"})],
}


@pytest.mark.parametrize("case", sorted(_WK_OPEN))
def test_1267_the_open_week_is_the_current_window(
    tmp_path, monkeypatch, capsys, case,
):
    """The default and `--current-window` disagree about the week a user is
    in: its start, its reset, its percent or its cost."""
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-open", quota=_WK_OPEN[case],
        usage=[("07-08T11:58", 0), ("07-08T12:00", 1), ("07-08T12:02", 2),
               ("07-14T00:00", 3), ("07-15T11:00", 4)])]})
    current = _cw_json(ns, capsys)
    row = _wk_json(ns, capsys)["weekly"][-1]
    window = current["window"]
    assert (row["weekStartAt"], row["weekEndAt"], row["resetsAt"],
            row["usedPct"]) == (
        window["startAt"], window["resetsAt"], window["resetsAt"],
        window["usedPercent"])
    assert row["inputTokens"] == current["totals"]["inputTokens"]
    assert row["costUSD"] == pytest.approx(current["totals"]["costUSD"], abs=1e-9)


def test_1267_the_standard_limit_keeps_its_earlier_weeks(
    tmp_path, monkeypatch, capsys,
):
    """The week before a live window under another limit ID loses its usage or
    its percent to that window."""
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-before", quota=_WK_OPEN["another-limit-is-the-live-one"],
        usage=[("07-08T00:00", 0), ("07-14T00:00", 1)])]})
    assert _wk_rows(_wk_json(ns, capsys)) == [
        (_wk("07-06T09:00"), _wk("07-13T09:00"), "reset", {0}, 66.0),
        (_wk("07-13T09:00"), _wk("07-20T09:00"), "reset", {1}, 41.0)]


def test_1267_another_weekly_limit_is_named_with_the_way_to_show_it(
    tmp_path, monkeypatch, capsys,
):
    """A second weekly limit beside the standard one that is hidden without a
    word, takes the account's usage, or is named with arguments that fail."""
    import shlex
    other = {"slot": "secondary", "limit_id": "codex_other"}
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-other", quota=[
            ("07-15T10:00", "07-20T09:00", 41, _WK_PRIMARY),
            ("07-15T10:05", "07-18T09:00", 77, other)],
        usage=[("07-12T00:00", 0), ("07-14T00:00", 1)])]})
    payload = _wk_json(ns, capsys)
    assert [row[4] for row in _wk_rows(payload)] == [None, 41.0]
    (named,) = payload["sections"][0]["otherLimits"]
    assert (named["limitId"], named["resetsAt"]) == (
        "codex_other", _wk("07-18T09:00"))
    _code, out, _err = _wk_run(ns, capsys)
    (line,) = [line for line in out.splitlines() if "--limit-key" in line]
    argv = shlex.split(line[line.index("--root-key"):])
    shown = _wk_json(ns, capsys, *argv)
    assert _wk_rows(shown) == [
        (_wk("07-11T09:00"), _wk("07-18T09:00"), "reset", {0, 1}, 77.0)]
    assert shown["sections"][0]["otherLimits"] == []


@pytest.mark.parametrize("quota, expected", [
    # A late repeat of a few minutes, then a real overlap.
    ([("06-02T10:00", "06-08T09:00", 20, _WK_PRIMARY),
      ("06-05T09:09", "06-08T09:00", 30, _WK_PRIMARY),
      ("06-05T10:00", "06-12T09:00", 10, _WK_SECONDARY),
      ("06-11T10:00", "06-12T09:00", 50, _WK_SECONDARY),
      ("06-10T10:00", "06-17T09:00", 9, _WK_PRIMARY)],
     [(30.0, False), (50.0, True), (9.0, True)]),
    # The first week outlives the second and still runs beside the third.
    ([("06-02T10:00", "06-08T09:00", 20, _WK_PRIMARY),
      ("06-07T10:00", "06-08T09:00", 30, _WK_PRIMARY),
      ("06-05T10:00", "06-12T09:00", 10, _WK_SECONDARY),
      ("06-12T10:00", "06-13T09:00", 50, _WK_SECONDARY)],
     [(30.0, True), (10.0, True), (50.0, True)]),
], ids=["the-next-one", "the-one-after-it"])
def test_1267_weeks_that_ran_at_once_have_no_rate(
    tmp_path, monkeypatch, capsys, quota, expected,
):
    """A `$/1%` computed from usage that two weeks were measuring at once; a
    late repeat of a few minutes is no such overlap."""
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-overlap", quota=quota,
        usage=[("06-02T00:00", 0), ("06-06T00:00", 1), ("06-11T00:00", 2)])]})
    rows = _wk_json(ns, capsys)["weekly"]
    assert [(row["usedPct"], row["dollarsPerPercent"] is None,
             row["dollarsPerPercentWithheldReason"]) for row in rows] == [
        (percent, blank, "overlapping_windows" if blank else None)
        for percent, blank in expected]


def _wk_divided_open_store(tmp_path, monkeypatch):
    """The present week, reset in place on 14 July at 12:00."""
    readings = [("07-14T10:00", 88), ("07-14T12:00", 0), ("07-14T12:20", 1),
                ("07-14T12:40", 2), ("07-15T10:00", 7)]
    return _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-divided",
        quota=[(at, "07-20T09:00", used, _WK_PRIMARY) for at, used in readings],
        usage=[("07-13T10:00", 0), ("07-14T13:00", 1), ("07-15T00:00", 2)])]})


def test_1267_a_divided_open_week_also_states_the_whole_window(
    tmp_path, monkeypatch, capsys,
):
    """The two parts of the present week disagree with `--current-window`, or
    a report that ends before the reset was confirmed already shows it."""
    ns, _roots = _wk_divided_open_store(tmp_path, monkeypatch)
    payload = _wk_json(ns, capsys)
    assert _wk_rows(payload) == [
        (_wk("07-13T09:00"), _wk("07-14T12:00"), "reset", {0}, 88.0),
        (_wk("07-14T12:00"), _wk("07-20T09:00"), "reset", {1, 2}, 7.0)]
    current = _cw_json(ns, capsys)
    whole = payload["sections"][0]["currentWindow"]
    assert (whole["startAt"], whole["resetsAt"], whole["usedPercent"],
            whole["inputTokens"]) == (
        current["window"]["startAt"], current["window"]["resetsAt"],
        current["window"]["usedPercent"], current["totals"]["inputTokens"])
    assert whole["costUSD"] == pytest.approx(
        sum(row["costUSD"] for row in payload["weekly"]), abs=1e-9)
    # A later start keeps only the last part; the line still says the whole.
    late = _wk_json(ns, capsys, "--since", "2026-07-15")
    assert [row[3] for row in _wk_rows(late)] == [{1, 2}]
    assert late["sections"][0]["currentWindow"]["inputTokens"] == 7
    # The week was still whole when this period ended.
    past = _wk_json(ns, capsys, "--until", "2026-07-13")
    assert _wk_rows(past) == [
        (_wk("07-13T09:00"), _wk("07-20T09:00"), "reset", {0}, None)]
    assert past["sections"][0]["currentWindow"] is None


def test_1267_a_reset_stored_under_two_accounts_is_found(
    tmp_path, monkeypatch, capsys,
):
    """An in-place reset that is missed because the high and the low readings
    were stored with and without an account."""
    import _lib_accounts
    ns, _roots = _wk_divided_open_store(tmp_path, monkeypatch)
    _cw_register_accounts(ns, {"acct-a": "carol"})
    carol = _lib_accounts.account_key("codex", "acct-a")
    assert _cw_cache_exec(
        ns, "UPDATE quota_window_snapshots SET account_key = ?"
            " WHERE used_percent = 88", (carol,)) == 1
    _cw_cache_exec(ns, "UPDATE codex_session_entries SET account_key = ?", (carol,))
    assert [(row[0], row[4]) for row in _wk_rows(_wk_json(ns, capsys))] == [
        (_wk("07-13T09:00"), 88.0), (_wk("07-14T12:00"), 7.0)]


def test_1267_two_slots_that_reset_together_give_one_cut(
    tmp_path, monkeypatch, capsys,
):
    """An extra week of a few minutes, or a percent from before the reset,
    when two slots of one limit report the same in-place reset."""
    quota = []
    for slot, delay in ((_WK_PRIMARY, 0), (_WK_SECONDARY, 5)):
        quota += [(f"06-{day}:{minute + delay:02d}", "06-29T09:00", used, slot)
                  for day, minute, used in (
                      ("24T10", 0, 97), ("25T10", 0, 0), ("25T10", 20, 1),
                      ("25T10", 40, 2), ("27T10", 0, 6 + delay))]
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-two-slots", quota=quota,
        usage=[("06-23T00:00", 0), ("06-26T00:00", 1)])]})
    assert _wk_rows(_wk_json(ns, capsys)) == [
        (_wk("06-22T09:00"), _wk("06-25T10:00"), "reset", {0}, 97.0),
        (_wk("06-25T10:00"), _wk("06-29T09:00"), "reset", {1}, 11.0)]


@pytest.mark.parametrize("refusal, said", [
    (None, "account attribution unavailable (cache required): concurrent ingest"),
    (lambda ns: ns["StatsDbBusyError"](), "stats.db is busy"),
    (lambda ns: ns["StatsRebuildDeferred"]("started", "a rebuild is running"),
     "a rebuild is running"),
], ids=["cache", "stats-busy", "stats-rebuilding"])
def test_1267_an_uncertified_store_is_refused_with_a_way_out(
    tmp_path, monkeypatch, capsys, refusal, said,
):
    """Totals from an incomplete cache, or a refusal that leaves the user
    without the calendar weeks that need no quota history."""
    import _lib_cache_writer_lock
    ns, _roots = _wk_main_store(tmp_path, monkeypatch)
    import _cctally_account  # the copy that the store above loaded
    if refusal is None:
        monkeypatch.setattr(_lib_cache_writer_lock, "acquire_cache_writer_flocks",
                            lambda *_a, **_k: None)
    else:
        def refuse(*_args):
            raise refusal(ns)
        monkeypatch.setattr(_cctally_account, "provider_is_decorated", refuse)
    code, out, err = _wk_run(ns, capsys)
    assert (code, out) == (3, ""), err
    assert said in err
    assert "--calendar-weeks" in err
    if refusal is not None:
        assert _wk_run(ns, capsys, "--calendar-weeks")[0] == 0


def test_1267_another_command_that_is_reading_usage_is_waited_for(
    tmp_path, monkeypatch, capsys,
):
    """`codex weekly` that fails because a hook or a second command reads new
    usage at that moment."""
    import fcntl
    import time
    ns, _roots = _wk_main_store(tmp_path, monkeypatch)
    other = open(ns["CACHE_LOCK_PATH"], "a")
    fcntl.flock(other, fcntl.LOCK_EX)
    waits: list = []

    def other_finishes(seconds):
        waits.append(seconds)
        other.close()
    monkeypatch.setattr(time, "sleep", other_finishes)
    code, out, err = _wk_run(ns, capsys)
    assert (code, bool(out), bool(waits)) == (0, True, True), err


@pytest.mark.parametrize("argv", [
    ("--current-window",), ("--account", "x"), ("--root-key", "x"),
    ("--limit-key", "x")], ids=lambda argv: argv[0])
def test_1267_calendar_weeks_refuse_what_they_cannot_show(
    tmp_path, monkeypatch, capsys, argv,
):
    """A selector that is silently ignored in calendar weeks."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    code, out, err = _wk_run(ns, capsys, "--calendar-weeks", *argv)
    assert (code, out) == (2, "") and "--calendar-weeks" in err


def test_1267_selectors_that_match_nothing_are_refused(
    tmp_path, monkeypatch, capsys,
):
    """An empty report for a mistyped key reads as no usage."""
    ns, _roots = _wk_main_store(tmp_path, monkeypatch)
    for argv in (("--root-key", "nope"), ("--limit-key", "nope"),
                 ("--account", "nope")):
        code, out, _err = _wk_run(ns, capsys, *argv)
        assert (code, out) == (2, ""), argv


def test_1267_an_empty_store_says_what_it_always_said(
    tmp_path, monkeypatch, capsys,
):
    """A new installation that gets an error or an empty table."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    (tmp_path / "home-a" / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home-a"))
    monkeypatch.setenv("CCTALLY_AS_OF", CW_AS_OF)
    assert _wk_run(ns, capsys)[:2] == (0, "No Codex usage data found.\n")
    assert _wk_run(ns, capsys, "--since", "2026-07-01")[:2] == (
        0, "No Codex usage data found for provided filters.\n")
    assert _wk_json(ns, capsys) == {
        "schemaVersion": 2, "weekly": [], "totals": None,
        "weekBasis": "reset", "sections": []}
    assert _wk_json(ns, capsys, "--calendar-weeks") == {
        "schemaVersion": 1, "weekly": [], "totals": None,
        "weekBasis": "calendar", "weekStartDay": "monday"}


def test_1267_the_table_shows_percent_rate_and_usage_outside(
    tmp_path, monkeypatch, capsys,
):
    """A table whose total holds usage that no row shows, two weeks with one
    date that cannot be told apart, or a hidden whole-window percent."""
    ns, _roots = _wk_divided_open_store(tmp_path, monkeypatch)
    _code, out, _err = _wk_run(ns, capsys, "--tz", "utc")
    assert "$/1%" in out and "88.0%" in out and "7.0%" in out
    assert "7% used" in out, "the whole window is not stated"
    ns, _roots = _wk_main_store(tmp_path / "main", monkeypatch)
    _code, out, _err = _wk_run(ns, capsys, "--tz", "utc", "--order", "desc")
    lines = [line.split("│")[1].strip() for line in out.splitlines()
             if line.count("│") > 5]
    labels = [line for line in lines if line]
    assert labels[-2:] == ["No week", "Total"]
    assert labels.index("Jul 13,") < labels.index("May 25,")


def test_1267_two_weeks_that_start_on_one_day_show_their_times(
    tmp_path, monkeypatch, capsys,
):
    """Two rows of one day that cannot be told apart."""
    readings = [("09:30", 88), ("12:00", 0), ("12:20", 1), ("12:40", 2), ("13:00", 3)]
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-day",
        quota=[(f"07-13T{at}", "07-20T09:00", used, _WK_PRIMARY)
               for at, used in readings],
        usage=[("07-13T10:00", 24), ("07-13T13:00", 25)])]})
    _code, out, _err = _wk_run(ns, capsys, "--tz", "utc")
    assert "2026 09:00" in out and "2026 12:00" in out, out
    # $20.97 at 88%, $41.94 at 3%.
    assert " 0.238 " in out and " 13.981 " in out


def test_1267_a_later_start_inside_the_open_week_is_withheld(
    tmp_path, monkeypatch, capsys,
):
    """A window that starts later today shortens the present week, or is left
    out without a word."""
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-late", quota=[
            ("07-15T10:00", "07-20T09:00", 41, _WK_PRIMARY),
            ("07-15T11:00", "07-22T15:00", 3, _WK_SECONDARY)],
        usage=[("07-14T00:00", 0)])]})
    today = ("--until", "2026-07-15", "--tz", "utc")
    payload = _wk_json(ns, capsys, *today)
    assert _wk_rows(payload) == [
        (_wk("07-13T09:00"), _wk("07-20T09:00"), "reset", {0}, 41.0)]
    assert payload["sections"][0]["withheld"] == [{
        "startAt": _wk("07-15T15:00"), "resetsAt": _wk("07-22T15:00"),
        "reason": "inside_current_window", "usedPercent": 3.0}]
    _code, out, _err = _wk_run(ns, capsys, *today)
    assert "Jul 15 15:00 → Jul 22 15:00" in out


def test_1267_shared_weeks_name_no_account_root_or_limit(
    tmp_path, monkeypatch, capsys,
):
    """A shared report that names an account or carries a key, sections that
    cannot be told apart, or a period that leaves out a week it shows."""
    ns, root, carol, dave = _wk_mixed_store(tmp_path, monkeypatch)
    limit_keys = {section["logicalLimitKey"]
                  for section in _wk_json(ns, capsys)["sections"]} - {None}
    assert limit_keys
    for fmt in ("md", "html", "svg"):
        code, out, err = _wk_run(
            ns, capsys, "--format", fmt, "--output", "-", "--tz", "utc")
        assert code == 0, err
        for private in ("carol", "dave", "home-a", root, carol, dave, *limit_keys):
            assert private not in out, (fmt, private)
        for shown in ("Account 1", "Account 2", "No recorded account",
                      "No recorded root", "gpt-5.3-codex-spark", "41.0%", "All sections: 127 tokens"):
            assert shown in out, (fmt, shown)


def test_1267_a_shared_week_states_its_real_period_and_outside_usage(
    tmp_path, monkeypatch, capsys,
):
    """A shared report whose total holds usage no row shows, or that states a
    civil day where its first week starts at nine."""
    ns, _roots = _wk_main_store(tmp_path, monkeypatch)
    for argv, period, cells in (
        ((), "2026-05-25T09:00:00Z..2026-07-15T12:00:00Z",
         ("No week", "55.0%", "97.0%")),
        # Only usage in no week: the period starts at the first such call.
        (("--since", "2026-06-20", "--until", "2026-06-21"),
         "2026-06-20T00:00:00Z..2026-06-21T23:59:59", ("No week",)),
    ):
        code, out, err = _wk_run(
            ns, capsys, "--format", "md", "--output", "-", "--tz", "utc", *argv)
        assert code == 0, err
        assert f"period: {period}" in out, out
        for cell in cells:
            assert cell in out, cell


def test_1267_a_limit_that_was_not_used_is_left_out(
    tmp_path, monkeypatch, capsys,
):
    """An empty table for a limit nobody used, in every report; or a shared
    report that fails when nothing else is left."""
    spark = {"slot": "primary", "limit_id": "codex_bengalfox",
             "limit_name": "GPT-5.3-Codex-Spark"}
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [_wk_rollout(
        "wk-unused", quota=[
            ("07-02T10:00", "07-08T09:00", 0, spark),
            ("07-15T10:00", "07-20T09:00", 41, _WK_PRIMARY)],
        usage=[("07-14T00:00", 0)])]})
    share = ("--format", "md", "--output", "-")
    payload = _wk_json(ns, capsys)
    assert [(section["pool"], _wk_rows(payload, section["key"]))
            for section in payload["sections"]] == [
        (None, [(_wk("07-13T09:00"), _wk("07-20T09:00"), "reset", {0}, 41.0)])]
    for argv in ((), share):
        code, out, err = _wk_run(ns, capsys, *argv)
        assert code == 0, err
        assert "41.0%" in out and "spark" not in out.lower()
    earlier = ("--until", "2026-07-05", "--tz", "utc")
    assert _wk_json(ns, capsys, *earlier)["sections"] == []
    for argv in ((), share):
        assert _wk_run(ns, capsys, *earlier, *argv)[0] == 0


# ── #1278: the zone of the native quota views ──────────────────────────────

_TZ_LABEL = "primary · 168h · root=root-a · limit=limit-weekly"


def _tz_store(tmp_path, monkeypatch):
    """One week of two readings, its computer in New York, and a settings
    file that chooses New York too."""
    import time
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    ns, _keys = _pb_store(tmp_path, monkeypatch, _pb_week(
        [("10T20:00", 10.0), ("11T02:00", 12.0)]))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-11T03:00:00Z")
    config = tmp_path / "zone.json"
    config.write_text(json.dumps({"display": {"tz": "America/New_York"}}))
    return ns, ("--config", str(config))


def _tz_run(ns, capsys, leaf: str, *argv: str) -> str:
    capsys.readouterr()
    code = ns["main"](["codex", "quota", leaf, "--no-sync", *argv])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    return captured.out


@pytest.mark.parametrize("leaf,argv,utc,tokyo,new_york", [
    ("history", (),
     ("  2026-07-10T20:00:00Z  10.0%  reset 2026-07-17T09:00:00Z  path ",
      "  2026-07-11T02:00:00Z  12.0%  reset 2026-07-17T09:00:00Z  path "),
     ("  2026-07-11T05:00:00+09:00  10.0%  reset 2026-07-17T18:00:00+09:00  path ",
      "  2026-07-11T11:00:00+09:00  12.0%  reset 2026-07-17T18:00:00+09:00  path "),
     ("  2026-07-10T16:00:00-04:00  10.0%  reset 2026-07-17T05:00:00-04:00  path ",
      "  2026-07-10T22:00:00-04:00  12.0%  reset 2026-07-17T05:00:00-04:00  path ")),
    ("statusline", (),
     (f"{_TZ_LABEL} · 12.0% · resets 2026-07-17T09:00:00Z\n",),
     (f"{_TZ_LABEL} · 12.0% · resets 2026-07-17T18:00:00+09:00\n",),
     (f"{_TZ_LABEL} · 12.0% · resets 2026-07-17T05:00:00-04:00\n",)),
    # In UTC the forecast prints no time, as before.
    ("forecast", (), ("%\n",), ("% · resets 2026-07-17T18:00:00+09:00\n",),
     ("% · resets 2026-07-17T05:00:00-04:00\n",)),
    ("blocks", (), (" · 10.0% → 12.0% · reset 2026-07-17T09:00:00Z\n",),
     (" · 10.0% → 12.0% · reset 2026-07-17T18:00:00+09:00\n",),
     (" · 10.0% → 12.0% · reset 2026-07-17T05:00:00-04:00\n",)),
    ("breakdown", ("--reset-at", PB_RESET),
     ("\nreset 2026-07-17T09:00:00Z · speed ",),
     ("\nreset 2026-07-17T18:00:00+09:00 · speed ",),
     ("\nreset 2026-07-17T05:00:00-04:00 · speed ",)),
])
def test_1278_quota_views_print_their_times_in_the_chosen_zone(
        leaf, argv, utc, tokyo, new_york, tmp_path, monkeypatch, capsys):
    """A user in another zone reads a UTC reset as local time and plans
    around the wrong hour, or a script that reads the UTC text, or the JSON,
    gets other bytes because the computer is in another zone."""
    ns, config = _tz_store(tmp_path, monkeypatch)
    plain = _tz_run(ns, capsys, leaf, *argv)
    assert all(plain.count(text) == 1 for text in utc), plain

    def moved(texts):
        out = plain
        for old, new in zip(utc, texts):
            out = out.replace(old, new)
        return out

    tz = ("--tz", "Asia/Tokyo")
    assert _tz_run(ns, capsys, leaf, *argv, *tz) == moved(tokyo)
    assert _tz_run(ns, capsys, leaf, *argv, *config) == moved(new_york)
    assert _tz_run(ns, capsys, leaf, *argv, *config, *tz) == moved(tokyo)
    assert _tz_run(ns, capsys, leaf, *argv, "--tz", "local") == moved(new_york)
    for zone in ("utc", "Etc/UTC"):
        assert _tz_run(ns, capsys, leaf, *argv, *config, "--tz", zone) == plain
    wire = _tz_run(ns, capsys, leaf, *argv, "--json")
    for flags in (tz, config):
        assert _tz_run(ns, capsys, leaf, *argv, "--json", *flags) == wire


def test_1278_a_localized_block_reset_selects_its_window(
        tmp_path, monkeypatch, capsys):
    """A user copies the reset that `quota blocks` shows into `quota
    breakdown` and is told that no such window exists, because the text lost
    the fraction of a second that the window's own reset has."""
    ns, _config = _tz_store(tmp_path, monkeypatch)
    _cw_cache_exec(
        ns, "UPDATE quota_window_snapshots SET"
        " resets_at_utc = CASE used_percent WHEN 10.0"
        "  THEN '2026-07-17T09:00:00.500000Z' ELSE '2026-07-17T09:00:02Z' END,"
        " canonical_resets_at_utc = '2026-07-17T09:00:00.500000Z'")
    zone = ("--tz", "Asia/Tokyo")
    shown = _tz_run(ns, capsys, "blocks", *zone).splitlines()
    assert shown[1:] == [f"{_TZ_LABEL} · 10.0% → 12.0% · reset "
                         "2026-07-17T18:00:00.500000+09:00"]
    reset = shown[1].rpartition(" ")[2]
    lines = _tz_run(ns, capsys, "breakdown", "--reset-at", reset, *zone,
                    "--speed", "standard").splitlines()
    assert lines[1] == f"reset {reset} · speed standard"
    assert [line.split("%")[0].strip() for line in lines[2:]] == ["11", "12"]


def test_1278_a_date_bound_is_read_in_the_chosen_zone(
        tmp_path, monkeypatch, capsys):
    """`--since 2026-07-11 --tz Asia/Tokyo` must start at Tokyo's midnight:
    read in another zone it drops readings of the day that was asked for."""
    ns, _config = _tz_store(tmp_path, monkeypatch)

    def percents(*argv):
        windows = json.loads(_tz_run(
            ns, capsys, "history", "--json", *argv))["windows"]
        return [row["usedPercent"] for window in windows
                for row in window["observations"]]

    since = ("--since", "2026-07-11")
    assert percents(*since, "--tz", "Asia/Tokyo") == [10.0, 12.0]
    assert percents(*since, "--tz", "utc") == [12.0]
    # Without the flag the date is read in the display zone, as before.
    assert percents(*since) == []


def test_1278_quota_breakdown_counts_windows_back_from_the_newest(
        tmp_path, monkeypatch, capsys):
    """A user who asks for the last week gets another one, one of a Codex
    home that is no longer used, or none at all because its reset has a
    fraction of a second that the UTC text does not show."""
    newest = "2026-07-17T09:00:00.500000Z"
    ns, _keys = _pb_store(tmp_path, monkeypatch, [
        *_pb_week([("05T09:00", 30.0), ("06T09:00", 32.0)],
                  reset=PB_LAST_RESET),
        *_pb_week(_FRESH, reset=newest),
        *_pb_week(_IDLE, root="root-old", reset="2026-07-18T09:00:00Z")])
    monkeypatch.setattr(sys.modules["_cctally_cache"], "codex_root_withheld",
                        lambda _scope, root: root == "root-old")
    monkeypatch.setenv("CCTALLY_AS_OF", _july("15T12:00"))

    def run(*argv, code=0):
        capsys.readouterr()
        command = ["codex", "quota", "breakdown", "--no-sync", *argv]
        try:
            got = ns["main"](command)
        except SystemExit as exited:
            got = exited.code
        captured = capsys.readouterr()
        assert got == code, captured.err
        return captured.err if code else captured.out

    for ago, reset in (("0", newest), ("1", PB_LAST_RESET)):
        for output in ((), ("--json",)):
            assert run("--ago", ago, *output) == run("--reset-at", reset, *output)
    percents = [row["percent"] for row in json.loads(
        run("--ago", "1", "--json"))["milestones"]]
    assert percents == [31, 32]
    assert "--ago 2 does not exist; this limit has 2 windows" in run(
        "--ago", "2", code=2)
    # Exactly one selector, checked before anything is read.
    assert "not allowed with argument" in run(
        "--ago", "0", "--reset-at", newest, code=2)
    assert "--reset-at --ago is required" in run(code=2)
    assert "--ago: must be" in run("--ago", "-1", code=2)

    # A withheld read answers before any window is counted.
    quota = sys.modules["_cctally_quota"]
    monkeypatch.setattr(quota, "codex_quota_withheld_reason",
                        lambda *_a, **_k: quota.QUOTA_RECOVERY_PENDING)
    answers = []
    for selector in (("--reset-at", newest), ("--ago", "0"), ("--ago", "99")):
        capsys.readouterr()
        assert ns["main"](["codex", "quota", "breakdown", "--no-sync", "--json",
                           *selector]) == 3
        answers.append(json.loads(capsys.readouterr().out))
    assert answers[0] == answers[1] == answers[2]
    assert answers[0]["schemaVersion"] == 2 and "block" not in answers[0]
    assert "date-only" in run("--reset-at", "2026-07-17", code=2)
