"""`--account <ref>` render filter wiring (#341 Task 3 slice C, spec §3).

The stamped-entry analytics family (daily/monthly/session/project/diff/
range-cost/cache-report) accepts `--account`, resolves it through the landed
`resolve_account_filter` chokepoint, threads the key into the entry reads, and
decorates the JSON (R8, under an explicit account-aware invocation). Source-aware
commands reject `--account` with `--source {codex,all}` (exit 2); the whole
family fails closed (exit 3) when the entry cache is unavailable.
"""
from __future__ import annotations

import json
import sys

import pytest

import _cctally_core
from conftest import load_script, redirect_paths


@pytest.fixture
def app(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    # main() fires the detached update-check / telemetry-beat workers post-command;
    # disable both so the CLI-driving tests don't spawn subprocesses (ResourceWarnings
    # that could leak into a later test's capsys).
    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    return sys.modules["cctally"]


def _key(uuid):
    import _lib_accounts
    return _lib_accounts.account_key("claude", uuid)


def _seed_registry(observes):
    import _cctally_journal as jr
    import _lib_journal as lj
    for kw in observes:
        jr.append_record(lj.make_account_observe(**kw))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))


def _two_accounts():
    ka, kb = _key("uuid-A"), _key("uuid-B")
    _seed_registry([
        dict(at="2026-07-01T00:00:00Z", account_key=ka, provider="claude",
             natural_id="uuid-A", email="alice@x.com", plan_type="max",
             label="alice", label_source="auto"),
        dict(at="2026-07-02T00:00:00Z", account_key=kb, provider="claude",
             natural_id="uuid-B", email="bob@x.com", plan_type="pro",
             label="bob", label_source="auto"),
    ])
    return ka, kb


def _seed_entries(app, rows):
    """rows = [(msg_id, cost_usd_raw, account_key)] at a fixed in-range time."""
    conn = app.open_cache_db()
    try:
        for msg_id, cost, account_key in rows:
            conn.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, msg_id, req_id, "
                " input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, cost_usd_raw, account_key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"/p/{msg_id}.jsonl", 0, "2026-05-22T12:00:00Z",
                 "claude-opus-4-7", msg_id, "r-" + msg_id,
                 10, 20, 0, 0, cost, account_key),
            )
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------
# parser presence
# --------------------------------------------------------------------------

def test_all_stamped_entry_commands_accept_account(app):
    p = app.build_parser()
    for argv in (
        ["daily", "--account", "alice"],
        ["monthly", "--account", "alice"],
        ["session", "--account", "alice"],
        ["project", "--account", "alice"],
        ["range-cost", "--start", "2026-05-22", "--account", "alice"],
        ["cache-report", "--account", "alice"],
        ["diff", "--a", "today", "--b", "yesterday", "--account", "alice"],
    ):
        ns = p.parse_args(argv)
        assert ns.account == "alice", argv
    # Flat and subgroup forms carry the same flag.
    assert p.parse_args(["claude", "daily", "--account", "alice"]).account == "alice"


def test_stats_family_commands_accept_account(app):
    """#341 slice D — the Claude usage/milestone stats family gains `--account`."""
    p = app.build_parser()
    for argv in (
        ["report", "--account", "alice"],
        ["forecast", "--account", "alice"],
        ["weekly", "--account", "alice"],
        ["percent-breakdown", "--account", "alice"],
        ["five-hour-blocks", "--account", "alice"],
        ["five-hour-breakdown", "--account", "alice"],
    ):
        ns = p.parse_args(argv)
        assert ns.account == "alice", argv
    # Flat and subgroup forms carry the same flag (build-once, register-twice).
    assert p.parse_args(
        ["claude", "weekly", "--account", "alice"]).account == "alice"


def test_codex_quota_views_accept_account(app):
    """#341 slice D — all 5 `codex quota` leaves gain `--account` (provider=codex)."""
    p = app.build_parser()
    for leaf, extra in (
        ("history", []),
        ("statusline", []),
        ("forecast", []),
        ("blocks", []),
        ("breakdown", ["--reset-at", "2026-05-22T12:00:00Z"]),
    ):
        ns = p.parse_args(["codex", "quota", leaf, "--account", "alice"] + extra)
        assert ns.account == "alice", leaf


# --------------------------------------------------------------------------
# resolve_account_filter chokepoint
# --------------------------------------------------------------------------

def test_bad_ref_exits_2(app, capsys):
    _two_accounts()
    import argparse
    args = argparse.Namespace(account="nope-nobody")
    key, code = app.resolve_account_filter(args, "claude", needs_cache=True)
    assert key is None and code == 2
    assert "ambiguous or unknown" in capsys.readouterr().err


def test_needs_cache_unavailable_exits_3(app, monkeypatch, capsys):
    ka, _kb = _two_accounts()
    import argparse
    import _cctally_cache

    def boom():
        raise OSError("cache gone")
    monkeypatch.setattr(_cctally_cache, "open_cache_db", boom)
    args = argparse.Namespace(account="alice")
    key, code = app.resolve_account_filter(args, "claude", needs_cache=True)
    assert key is None and code == 3
    assert "cache required" in capsys.readouterr().err


# --------------------------------------------------------------------------
# end-to-end filter (range-cost --json) + R8 decoration
# --------------------------------------------------------------------------

def test_range_cost_account_filter_scopes_cost(app, capsys):
    ka, kb = _two_accounts()
    _seed_entries(app, [("mA", 1.0, ka), ("mB", 2.0, kb)])

    # Merged: A+B = $3.
    rc = app.main(["range-cost", "--start", "2026-05-22", "--end", "2026-05-23",
                   "--json"])
    assert rc == 0
    merged = json.loads(capsys.readouterr().out)
    assert abs(merged["totalCostUSD"] - 3.0) < 1e-9
    assert "accountKey" not in merged  # R8: no decoration without --account

    # Scoped to alice: A only = $1, with R8 decoration.
    rc = app.main(["range-cost", "--start", "2026-05-22", "--end", "2026-05-23",
                   "--json", "--account", "alice"])
    assert rc == 0
    scoped = json.loads(capsys.readouterr().out)
    assert abs(scoped["totalCostUSD"] - 1.0) < 1e-9
    assert scoped["accountKey"] == ka
    assert scoped["accountLabel"] == "alice"


def test_source_codex_with_account_rejected(app, capsys):
    _two_accounts()
    rc = app.main(["range-cost", "--start", "2026-05-22", "--source", "codex",
                   "--account", "alice"])
    assert rc == 2
    assert "--account is only valid with --source claude" in capsys.readouterr().err


# --------------------------------------------------------------------------
# fail-closed on a QUERY-TIME cache degrade under --account (slice D, item 4)
# --------------------------------------------------------------------------

def test_lock_contended_under_account_fails_closed(app, monkeypatch, capsys):
    """A query-time ingest-lock contention makes ``get_entries`` fall back to a
    direct-JSONL parse that carries NO account identity. Under ``--account`` that
    would silently return unfiltered/merged (or empty) data mislabeled as the
    selected account — so it must FAIL CLOSED (exit 3), never degrade. (The
    cache-OPEN failure case is covered by resolve_account_filter's needs_cache
    gate; this is the distinct AFTER-the-gate contention window.)"""
    from types import SimpleNamespace
    ka, kb = _two_accounts()
    _seed_entries(app, [("mA", 1.0, ka), ("mB", 2.0, kb)])
    import _cctally_cache
    # Force the query-time contention branch inside get_entries / sync_cache.
    monkeypatch.setattr(_cctally_cache, "sync_cache",
                        lambda conn: SimpleNamespace(lock_contended=True))
    rc = app.main(["range-cost", "--start", "2026-05-22", "--end", "2026-05-23",
                   "--account", "alice", "--json"])
    assert rc == 3, rc
    assert "attribution unavailable" in capsys.readouterr().err


def test_lock_contended_without_account_still_degrades(app, monkeypatch, capsys):
    """Non-vacuity companion: WITHOUT --account the same contention keeps its
    existing correctness-degrade (direct-JSONL parse, exit 0) — the fail-closed
    is exclusive to the account-scoped read, so a merged read stays byte-stable."""
    from types import SimpleNamespace
    _two_accounts()
    import _cctally_cache
    monkeypatch.setattr(_cctally_cache, "sync_cache",
                        lambda conn: SimpleNamespace(lock_contended=True))
    rc = app.main(["range-cost", "--start", "2026-05-22", "--end", "2026-05-23",
                   "--json"])
    assert rc == 0, rc


# --------------------------------------------------------------------------
# Codex fail-closed symmetry (#341 Task 4, P2 load-bearing). `get_codex_entries`
# must raise ``AccountAttributionUnavailable`` on a cache degrade when the caller
# passed a real ``account_key`` — exactly like its Claude siblings
# (``get_entries`` / ``get_claude_session_entries``). The only account-scoped
# caller is ``_sum_codex_cost_for_range`` -> the Codex budget eval; a silent
# degrade there returns ALL Codex entries (the identity-less direct-JSONL parse)
# mislabeled as the selected account's spend.
# --------------------------------------------------------------------------

def _codex_range():
    import datetime as dt
    return (dt.datetime(2026, 5, 22, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 5, 23, tzinfo=dt.timezone.utc))


def test_codex_get_entries_cache_open_fail_under_account_fails_closed(app, monkeypatch):
    import sqlite3
    import _cctally_cache

    def _boom():
        raise sqlite3.DatabaseError("boom")

    monkeypatch.setattr(_cctally_cache, "open_cache_db", _boom)
    start, end = _codex_range()
    with pytest.raises(_cctally_cache.AccountAttributionUnavailable):
        _cctally_cache.get_codex_entries(start, end, account_key="acct-key")


def test_codex_get_entries_lock_contended_under_account_fails_closed(app, monkeypatch):
    from types import SimpleNamespace
    import _cctally_cache
    monkeypatch.setattr(_cctally_cache, "sync_codex_cache",
                        lambda conn: SimpleNamespace(lock_contended=True))
    start, end = _codex_range()
    with pytest.raises(_cctally_cache.AccountAttributionUnavailable):
        _cctally_cache.get_codex_entries(start, end, account_key="acct-key")


def test_codex_get_entries_cache_degrade_without_account_still_degrades(app, monkeypatch):
    """Non-vacuity: WITHOUT an ``account_key`` the same cache-open failure keeps
    the correctness-degrade (direct-JSONL parse) — the fail-closed is exclusive to
    the account-scoped read, so a merged Codex read stays byte-stable."""
    import sqlite3
    import _cctally_cache

    def _boom():
        raise sqlite3.DatabaseError("boom")

    monkeypatch.setattr(_cctally_cache, "open_cache_db", _boom)
    monkeypatch.setattr(_cctally_cache, "_collect_codex_entries_direct",
                        lambda s, e: ["SENTINEL"])
    start, end = _codex_range()
    assert _cctally_cache.get_codex_entries(start, end) == ["SENTINEL"]


# --------------------------------------------------------------------------
# codex quota --account (provider="codex") — the account filter is a pure
# history-subset over the loaded quota identities. A harness golden would need a
# codex-account registry + quota_window_snapshots + a freshness-vs-now projection
# reconcile (timestamp-fragile); this exercises the actual wiring deterministically.
# --------------------------------------------------------------------------

def _codex_key(pair):
    import _lib_accounts
    return _lib_accounts.account_key("codex", pair)


def _seed_codex_accounts():
    ka = _codex_key("acct-carol\x00carol@x.com")
    kb = _codex_key("acct-dave\x00dave@x.com")
    _seed_registry([
        dict(at="2026-07-01T00:00:00Z", account_key=ka, provider="codex",
             natural_id="acct-carol\x00carol@x.com", email="carol@x.com",
             plan_type="plus", label="carol", label_source="auto"),
        dict(at="2026-07-02T00:00:00Z", account_key=kb, provider="codex",
             natural_id="acct-dave\x00dave@x.com", email="dave@x.com",
             plan_type="pro", label="dave", label_source="auto"),
    ])
    return ka, kb


def test_codex_quota_account_ref_resolves_provider_codex(app, capsys):
    """`--account carol` on `codex quota` resolves against the CODEX registry
    (provider-scoped), not Claude."""
    import argparse
    ka, _kb = _seed_codex_accounts()
    key, code = app.resolve_account_filter(
        argparse.Namespace(account="carol"), "codex", needs_cache=False)
    assert code is None
    assert key == ka


def test_codex_quota_resolve_and_scope_filters_histories(app, capsys):
    """`_resolve_account_and_scope` keeps only the selected account's quota
    identities and reports the resolved key; a bad ref exits 2; no flag merges."""
    from types import SimpleNamespace
    import argparse
    import _cctally_quota as q
    ka, kb = _seed_codex_accounts()
    histories = (
        SimpleNamespace(identity=SimpleNamespace(account_key=ka)),
        SimpleNamespace(identity=SimpleNamespace(account_key=kb)),
    )
    # Resolved ref → only carol's identity survives, key returned.
    key, code, scoped = q._resolve_account_and_scope(
        argparse.Namespace(account="carol"), histories)
    assert code is None and key == ka
    assert [h.identity.account_key for h in scoped] == [ka]
    # No flag → merged (both identities, key None).
    key, code, scoped = q._resolve_account_and_scope(
        argparse.Namespace(account=None), histories)
    assert code is None and key is None
    assert len(scoped) == 2
    # Bad ref → exit 2, histories untouched.
    key, code, scoped = q._resolve_account_and_scope(
        argparse.Namespace(account="nobody-xyz"), histories)
    assert code == 2 and key is None
    assert "ambiguous or unknown" in capsys.readouterr().err


def test_codex_quota_r8_decoration_only_under_account(app):
    """R8: a payload is decorated with accountKey/accountLabel only when a real
    account is selected; the merged (None) path stays byte-identical."""
    import _cctally_quota as q
    ka, _kb = _seed_codex_accounts()
    assert q._decorate_account({"source": "codex"}, None) == {"source": "codex"}
    decorated = q._decorate_account({"source": "codex"}, ka)
    assert decorated["accountKey"] == ka
    assert decorated["accountLabel"] == "carol"


def test_account_filter_reads_through_session(app, monkeypatch):
    """#787 / #861 (X6, D7): `--account` resolution read the registry
    through the full stats owner opener (`open_db`), so a read command could
    migrate, recover or launch from its reference lookup. It now resolves in
    a `query(command)` stats session after the startup phase, and the cache
    attribution leg stays the existing owner open."""
    ka, _kb = _two_accounts()
    import _lib_accounts
    import argparse
    seen = []
    real = _lib_accounts.resolve_account_ref

    def spy(conn, ref, provider):
        a = _cctally_core.current_authority()
        seen.append((type(conn).__name__, a.kind if a else None))
        return real(conn, ref, provider)

    monkeypatch.setattr(_lib_accounts, "resolve_account_ref", spy)
    with _cctally_core.establish_authority("process"):
        key, rc = app.resolve_account_filter(
            argparse.Namespace(account="alice"), "claude", needs_cache=True)
    assert (key, rc) == (ka, None)
    assert seen == [("_QueryConnection", "query")]


# --------------------------------------------------------------------------
# codex daily / monthly / session --account (#1278)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("leaf,rows", [
    ("daily", "daily"), ("monthly", "monthly"), ("session", "sessions")])
def test_1278_codex_reports_count_one_account(
        leaf, rows, tmp_path, monkeypatch, capsys):
    """A user with two Codex logins asks for one of them and gets the cost of
    both, or of the other one whose label happens to equal the key, or, when
    the stored attribution cannot be read, of both without a word."""
    import sqlite3
    from test_codex_quota_cli import (
        _cw_cache_exec, _cw_home, _cw_register_accounts, _CwRollout)
    work, other = _codex_key("acct-a"), _codex_key("acct-b")
    ns, _roots = _cw_home(tmp_path, monkeypatch, {"home-a": [
        _CwRollout("one").usage("2026-07-15T10:00:00Z", 300),
        _CwRollout("two").usage("2026-07-15T10:01:00Z", 5_000)]})
    # The second account's label is the first one's key.
    _cw_register_accounts(ns, {"acct-a": "work", "acct-b": work})
    for tokens, key in ((300, work), (5_000, other)):
        assert _cw_cache_exec(
            ns, "UPDATE codex_session_entries SET account_key = ?"
                " WHERE input_tokens = ?", (key, tokens)) == 1

    def run(*argv, code=0):
        sys.modules["cctally"]._DEBUG_REPORT_EMITTED = False
        capsys.readouterr()
        try:
            got = ns["main"](["codex", leaf, *argv])
        except SystemExit as exited:
            got = exited.code
        shown = capsys.readouterr()
        assert got == code, shown.err
        return shown

    both = json.loads(run("--json").out)
    assert both["totals"]["inputTokens"] == 5_300 and "accountKey" not in both
    for ref in ("work", work, work[:10]):
        shown = run("--json", "--debug", "--account", ref)
        one = json.loads(shown.out)
        assert one["totals"]["inputTokens"] == 300, ref
        assert (one["accountKey"], one["accountLabel"]) == (work, "work")
        assert "Total entries processed: 1\n" in shown.err
    assert " 300 " in run("--account", "work").out
    empty = json.loads(run("--json", "--account", "work",
                           "--until", "2026-06-01", "--since", "2026-05-01").out)
    assert (empty[rows], empty["totals"], empty["accountKey"]) == ([], None, work)
    assert "ambiguous or unknown" in run("--account", "nobody", code=2).err

    def unreadable(*_args, **_kwargs):
        raise sqlite3.DatabaseError("unreadable")
    monkeypatch.setattr(sys.modules["_cctally_cache"], "open_cache_db", unreadable)
    assert run("--json", "--account", "work", code=3).out == ""
