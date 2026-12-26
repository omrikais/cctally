"""Account-scoped Codex quota identity, continuity fold, and per-account hero cycles (#341 Task 2).

Covers:
  * ``QuotaWindowIdentity.account_key`` participating in eq/hash — two accounts
    sharing one physical window key never merge (Step 3, spec §2 never-combine).
  * The window-account continuity fold ``adopt_unidentified_observations`` —
    identified observations authoritative/never-reassigned; unidentified adopted
    iff exactly one identified account; zero/ambiguous stay unattributed (Step 4,
    spec §2 rev 4 + acceptance 4).
  * ``(source_root_key, account_key)`` projection state / arming / qaa-id
    rebuild-verbatim determinism (Step 3).
  * ``_resolve_codex_weekly_cycle`` per-account list — three simultaneous
    account cycles no longer degrade to ``CodexCycleUnavailable("conflicting")``;
    single-account byte-stable (Step 6, spec §4).
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _lib_accounts as accts  # noqa: E402
import _lib_quota as quota  # noqa: E402
from conftest import load_script, redirect_paths  # noqa: E402


UTC = dt.timezone.utc
NOW = dt.datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
RESET = dt.datetime(2026, 7, 15, 15, 0, tzinfo=UTC)
ACCOUNT_A = accts.account_key("codex", "acct-a\0a@example.com")
ACCOUNT_B = accts.account_key("codex", "acct-b\0b@example.com")


# ---------------------------------------------------------------------------
# pure-kernel identity + continuity fold (Steps 3 & 4)
# ---------------------------------------------------------------------------

def _identity(*, account_key=accts.UNATTRIBUTED, root="root-a", limit="limit-primary",
              slot="primary", window_minutes=300):
    return quota.QuotaWindowIdentity(
        source="codex", source_root_key=root, account_key=account_key,
        logical_limit_key=limit, observed_slot=slot, window_minutes=window_minutes,
        limit_id="native-primary", limit_name="Primary",
    )


def _obs(identity, *, used=10.0, captured=None, resets=RESET, path="/codex/root-a/r.jsonl",
         offset=0):
    return quota.QuotaObservation(
        identity=identity,
        captured_at=captured or (NOW - dt.timedelta(minutes=30)),
        used_percent=used, resets_at=resets, source_path=path, line_offset=offset,
    )


def test_identity_account_key_participates_in_eq_and_hash():
    a = _identity(account_key=ACCOUNT_A)
    b = _identity(account_key=ACCOUNT_B)
    assert a != b
    assert hash(a) != hash(b) or a != b  # distinct identities never collapse
    assert len({a, b}) == 2


def test_identity_rejects_empty_account_key():
    with pytest.raises(ValueError):
        _identity(account_key="")


def test_adopt_leaves_two_identified_accounts_separate():
    # never-combine: two identified accounts share one physical window key.
    a = _obs(_identity(account_key=ACCOUNT_A), path="/codex/root-a/a.jsonl")
    b = _obs(_identity(account_key=ACCOUNT_B), path="/codex/root-a/b.jsonl")
    folded = quota.adopt_unidentified_observations([a, b])
    keys = sorted({o.identity.account_key for o in folded})
    assert keys == sorted([ACCOUNT_A, ACCOUNT_B])


def test_adopt_unidentified_when_exactly_one_identified():
    identified = _obs(_identity(account_key=ACCOUNT_A), path="/codex/root-a/live.jsonl",
                      captured=NOW - dt.timedelta(minutes=10))
    legacy = _obs(_identity(account_key=accts.UNATTRIBUTED), path="/codex/root-a/legacy.jsonl",
                  captured=NOW - dt.timedelta(minutes=50))
    folded = quota.adopt_unidentified_observations([identified, legacy])
    assert all(o.identity.account_key == ACCOUNT_A for o in folded)


def test_adopt_zero_identified_stays_unattributed():
    x = _obs(_identity(account_key=accts.UNATTRIBUTED), path="/codex/root-a/x.jsonl")
    y = _obs(_identity(account_key=accts.UNATTRIBUTED), path="/codex/root-a/y.jsonl", offset=1)
    folded = quota.adopt_unidentified_observations([x, y])
    assert all(o.identity.account_key == accts.UNATTRIBUTED for o in folded)


def test_adopt_ambiguous_two_identified_leaves_unattributed():
    a = _obs(_identity(account_key=ACCOUNT_A), path="/codex/root-a/a.jsonl")
    b = _obs(_identity(account_key=ACCOUNT_B), path="/codex/root-a/b.jsonl")
    legacy = _obs(_identity(account_key=accts.UNATTRIBUTED), path="/codex/root-a/legacy.jsonl")
    folded = quota.adopt_unidentified_observations([a, b, legacy])
    legacy_after = [o for o in folded if o.source_path.endswith("legacy.jsonl")]
    assert legacy_after and all(o.identity.account_key == accts.UNATTRIBUTED for o in legacy_after)
    # the identified accounts are untouched.
    assert {o.identity.account_key for o in folded} == {ACCOUNT_A, ACCOUNT_B, accts.UNATTRIBUTED}


def test_adopt_only_within_same_physical_window():
    # a distinct resets_at is a distinct physical window -> no cross adoption.
    identified = _obs(_identity(account_key=ACCOUNT_A), resets=RESET,
                      path="/codex/root-a/a.jsonl")
    other_window = _obs(_identity(account_key=accts.UNATTRIBUTED),
                        resets=RESET + dt.timedelta(days=7), path="/codex/root-a/o.jsonl")
    folded = quota.adopt_unidentified_observations([identified, other_window])
    other_after = [o for o in folded if o.source_path.endswith("o.jsonl")]
    assert other_after[0].identity.account_key == accts.UNATTRIBUTED


# ---------------------------------------------------------------------------
# DB integration: reconcile projection is account-scoped (Steps 3 & 4)
# ---------------------------------------------------------------------------

def _load(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    quota_mod = importlib.import_module("_cctally_quota")
    return ns, quota_mod


def _seed_root(ns, root_key):
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            """INSERT INTO codex_source_roots
               (source_root_key, canonical_root_path, first_seen_utc, last_seen_utc)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(source_root_key) DO UPDATE SET last_seen_utc=excluded.last_seen_utc""",
            (root_key, f"/codex/{root_key}", NOW.isoformat(), NOW.isoformat()),
        )
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES ('codex_physical_mutation_seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1"
        )
        conn.commit()
    finally:
        conn.close()


def _seed_quota_obs(ns, *, root_key, source_path, account_key, observations,
                    logical_limit_key="limit-primary", observed_slot="primary",
                    window_minutes=300, resets_at=RESET):
    conn = ns["open_cache_db"]()
    try:
        conn.executemany(
            """INSERT INTO quota_window_snapshots
               (source, source_root_key, source_path, line_offset, captured_at_utc,
                observed_slot, logical_limit_key, limit_id, limit_name, window_minutes,
                used_percent, resets_at_utc, plan_type, individual_limit_json,
                reached_type, observed_model, account_key)
               VALUES ('codex', ?, ?, ?, ?, ?, ?, 'native-primary', 'Primary', ?, ?, ?,
                       'pro', NULL, NULL, NULL, ?)""",
            [
                (root_key, source_path, offset, captured, observed_slot,
                 logical_limit_key, window_minutes, used, resets_at.isoformat(),
                 account_key)
                for captured, offset, used in observations
            ],
        )
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES ('codex_physical_mutation_seq', '1') "
            "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1"
        )
        conn.commit()
    finally:
        conn.close()


def _iso(hour, minute=0):
    return dt.datetime(2026, 7, 15, hour, minute, tzinfo=UTC).isoformat()


def test_two_accounts_one_root_produce_separate_blocks(tmp_path, monkeypatch):
    ns, quota_mod = _load(tmp_path, monkeypatch)
    _seed_root(ns, "root-a")
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/a.jsonl",
                    account_key=ACCOUNT_A, observations=[(_iso(9), 0, 20.0), (_iso(11), 1, 62.0)])
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/b.jsonl",
                    account_key=ACCOUNT_B, observations=[(_iso(9), 0, 10.0), (_iso(11), 1, 55.0)])
    quota_mod.reconcile_codex_quota_projection(now=NOW)
    conn = ns["open_db"]()
    try:
        blocks = conn.execute(
            "SELECT account_key FROM quota_window_blocks ORDER BY account_key"
        ).fetchall()
    finally:
        conn.close()
    accounts = sorted({str(r[0]) for r in blocks})
    assert accounts == sorted([ACCOUNT_A, ACCOUNT_B]), (
        f"two accounts on one physical window must not merge: got {accounts}"
    )


def test_two_accounts_distinct_percent_milestones(tmp_path, monkeypatch):
    ns, quota_mod = _load(tmp_path, monkeypatch)
    _seed_root(ns, "root-a")
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/a.jsonl",
                    account_key=ACCOUNT_A, observations=[(_iso(9), 0, 40.0), (_iso(11), 1, 61.0)])
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/b.jsonl",
                    account_key=ACCOUNT_B, observations=[(_iso(9), 0, 40.0), (_iso(11), 1, 61.0)])
    quota_mod.reconcile_codex_quota_projection(now=NOW)
    conn = ns["open_db"]()
    try:
        rows = conn.execute(
            "SELECT account_key, percent_threshold FROM quota_percent_milestones "
            "WHERE percent_threshold=61 ORDER BY account_key"
        ).fetchall()
    finally:
        conn.close()
    accounts = sorted({str(r[0]) for r in rows})
    assert accounts == sorted([ACCOUNT_A, ACCOUNT_B])


def test_projection_state_keyed_per_account(tmp_path, monkeypatch):
    ns, quota_mod = _load(tmp_path, monkeypatch)
    _seed_root(ns, "root-a")
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/a.jsonl",
                    account_key=ACCOUNT_A, observations=[(_iso(11), 1, 62.0)])
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/b.jsonl",
                    account_key=ACCOUNT_B, observations=[(_iso(11), 1, 55.0)])
    quota_mod.reconcile_codex_quota_projection(now=NOW)
    conn = ns["open_db"]()
    try:
        rows = conn.execute(
            "SELECT source_root_key, account_key FROM quota_projection_state "
            "ORDER BY account_key"
        ).fetchall()
    finally:
        conn.close()
    pairs = sorted({(str(r[0]), str(r[1])) for r in rows})
    assert pairs == sorted([("root-a", ACCOUNT_A), ("root-a", ACCOUNT_B)])


def test_cutover_straddling_window_adopts_live_account(tmp_path, monkeypatch):
    # A window still open at cutover: pre-cutover unidentified obs + post-cutover
    # identified obs share one resets_at -> all fold under the live account.
    ns, quota_mod = _load(tmp_path, monkeypatch)
    _seed_root(ns, "root-a")
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/legacy.jsonl",
                    account_key=None, observations=[(_iso(9), 0, 20.0)])
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/live.jsonl",
                    account_key=ACCOUNT_A, observations=[(_iso(11), 1, 62.0)])
    quota_mod.reconcile_codex_quota_projection(now=NOW)
    conn = ns["open_db"]()
    try:
        blocks = conn.execute(
            "SELECT DISTINCT account_key FROM quota_window_blocks"
        ).fetchall()
    finally:
        conn.close()
    accounts = sorted({str(r[0]) for r in blocks})
    assert accounts == [ACCOUNT_A], f"straddling window must adopt the live account: {accounts}"


# ---------------------------------------------------------------------------
# qaa arming id + rebuild-verbatim determinism (Step 3)
# ---------------------------------------------------------------------------

def _write_quota_config(ns, *, actual):
    import json as _json
    core = importlib.import_module("_cctally_core")
    core.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    core.CONFIG_PATH.write_text(_json.dumps({"alerts": {
        "enabled": True,
        "quota": {
            "enabled": True,
            "actual_thresholds": list(actual),
            "projected_thresholds": [],
            "rules": [],
        },
    }}) + "\n")


def test_qaa_arming_id_and_row_are_account_qualified(tmp_path, monkeypatch):
    ns, quota_mod = _load(tmp_path, monkeypatch)
    import _cctally_journal as jr
    import _lib_journal as jl
    _seed_root(ns, "root-a")
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/a.jsonl",
                    account_key=ACCOUNT_A, observations=[(_iso(11), 1, 95.0)])
    _write_quota_config(ns, actual=(90,))
    quota_mod.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, alert_eligible_root_keys={"root-a"}, now=NOW)
    # (a) the journaled qaa id carries the account after the root.
    lines = _journal_lines(jr, jl)
    arming = [l for l in lines if l.get("t") == "evt"
              and (l.get("payload") or {}).get("kind") == "quota_alert_arming"]
    assert len(arming) == 1
    assert arming[0]["id"].startswith(
        f"qaa:codex:root-a:{ACCOUNT_A}:limit-primary:primary:300:"
    )
    assert arming[0]["payload"]["account_key"] == ACCOUNT_A
    assert arming[0]["payload"]["journal_identity_version"] == 2
    # (b) the arming row is stamped with the account.
    conn = ns["open_db"]()
    try:
        live = conn.execute(
            "SELECT account_key, rule_fingerprint, activated_at_utc FROM quota_alert_arming"
        ).fetchall()
    finally:
        conn.close()
    assert len(live) == 1 and str(live[0][0]) == ACCOUNT_A


def test_qaa_arming_survives_rebuild_verbatim(tmp_path, monkeypatch):
    ns, quota_mod = _load(tmp_path, monkeypatch)
    import _cctally_journal as jr
    _seed_root(ns, "root-a")
    _seed_quota_obs(ns, root_key="root-a", source_path="/codex/root-a/a.jsonl",
                    account_key=ACCOUNT_A, observations=[(_iso(11), 1, 95.0)])
    _write_quota_config(ns, actual=(90,))
    quota_mod.reconcile_codex_quota_projection(
        source_root_keys={"root-a"}, alert_eligible_root_keys={"root-a"}, now=NOW)
    conn = ns["open_db"]()
    try:
        live = conn.execute(
            "SELECT source, source_root_key, account_key, logical_limit_key, observed_slot, "
            "window_minutes, rule_fingerprint, activated_at_utc FROM quota_alert_arming"
        ).fetchall()
    finally:
        conn.close()
    # Rebuild the stats index from the journal and compare the arming row verbatim.
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    conn = ns["open_db"]()
    try:
        rebuilt = conn.execute(
            "SELECT source, source_root_key, account_key, logical_limit_key, observed_slot, "
            "window_minutes, rule_fingerprint, activated_at_utc FROM quota_alert_arming"
        ).fetchall()
    finally:
        conn.close()
    assert rebuilt == live, "rebuild must reproduce the account-qualified arming row verbatim"
    assert str(live[0][2]) == ACCOUNT_A


def _journal_lines(jr, jl):
    core = importlib.import_module("_cctally_core")
    out = []
    for seg in jr.list_segments():
        for raw in (core.JOURNAL_DIR / seg).read_bytes().splitlines():
            rec = jl.decode_line(raw)
            if rec is not None:
                out.append(rec)
    return out


# ---------------------------------------------------------------------------
# per-account hero cycles (Step 6)
# ---------------------------------------------------------------------------

def _weekly_obs(account_key, *, root, resets_at, used=30.0):
    identity = quota.QuotaWindowIdentity(
        source="codex", source_root_key=root, account_key=account_key,
        logical_limit_key="weekly", observed_slot="primary", window_minutes=10_080,
        limit_id="native-weekly", limit_name="Weekly",
    )
    return quota.QuotaObservation(
        identity=identity, captured_at=NOW - dt.timedelta(minutes=30), used_percent=used,
        resets_at=resets_at, source_path=f"/codex/{root}/{account_key}.jsonl", line_offset=0,
    )


def test_resolve_weekly_cycle_returns_one_per_account():
    ds = importlib.import_module("_cctally_dashboard_sources")
    observations = [
        _weekly_obs(ACCOUNT_A, root="root-a", resets_at=NOW + dt.timedelta(days=2)),
        _weekly_obs(ACCOUNT_B, root="root-a", resets_at=NOW + dt.timedelta(days=4)),
    ]
    cycles = ds._resolve_codex_weekly_cycle(observations, NOW)
    assert isinstance(cycles, list)
    accounts = sorted({c.quota_identity.account_key for c in cycles})
    assert accounts == sorted([ACCOUNT_A, ACCOUNT_B])


def test_resolve_weekly_cycle_single_account_one_element():
    ds = importlib.import_module("_cctally_dashboard_sources")
    observations = [_weekly_obs(accts.UNATTRIBUTED, root="root-a",
                                resets_at=NOW + dt.timedelta(days=2))]
    cycles = ds._resolve_codex_weekly_cycle(observations, NOW)
    assert isinstance(cycles, list) and len(cycles) == 1
    assert cycles[0].quota_identity.account_key == accts.UNATTRIBUTED


# ── #1145 S2 F20: Antigravity accounts (spec §6.8) ─────────────────────────

def _ag_all_buckets(reset_5h, reset_wk, used):
    return {"gemini-5h": (reset_5h, used), "gemini-weekly": (reset_wk, used),
            "3p-5h": (reset_5h, used), "3p-weekly": (reset_wk, used)}


def _ag_main(ns, capsys, *argv):
    code = ns["main"](list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _ag_dump(conn):
    tables = {t: sorted(tuple(r) for r in conn.execute(
        "SELECT * FROM " + t)) for t in (
        "antigravity_quota_frames", "antigravity_quota_readings")}
    tables["registry"] = sorted(tuple(r) for r in conn.execute(
        "SELECT account_key, provider, natural_id, email, first_seen_utc, "
        "last_seen_utc FROM accounts WHERE provider = 'antigravity'"))
    return tables


def test_antigravity_account_switch_and_r8(tmp_path, monkeypatch, capsys):
    """#1145 S2 §8 F20 (spec §6.8). Detects: two Antigravity accounts with
    equal resets merging into one row (in either order, or after a
    switch-back inside one slot); decoration missing with two real accounts
    or shown with one real account plus `unattributed`; a printed next
    command that does not select its own row; a reference spanning
    providers resolved to the wrong provider; Claude's or Codex's account
    counts moved by Antigravity rows; an Antigravity account shown as
    active or with Claude's counters; and stamps or registry rows lost by a
    real `db rebuild --db stats`, including a cold rebuild whose only
    Antigravity input is the first receipt (the worker killed after it).
    Then (#1145 S2 §6.12) two accounts crossing on one profile and an equal
    reset: a claim merged across accounts, an alert without its account in
    the `alerts.log` account field, or a printed next command that selects
    another account's row."""
    import re
    import shlex
    import test_antigravity_accounting as acc
    monkeypatch.setenv("CCTALLY_TEST_NO_ACCOUNT_BOUND_CUTOVER", "1")
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-12-12T10:30:00Z")
    ns = load_script()
    import _cctally_account as CA
    import _cctally_antigravity_quota as AQ
    import _cctally_dashboard_sources as DS
    import _cctally_journal as jr
    import _lib_antigravity_quota as Q
    t0, r5 = acc.AGC_T0, acc.AGC_R
    rwk = r5 + dt.timedelta(days=3)
    minute = dt.timedelta(minutes=1)
    root1, p1 = acc._agc_profile(1)
    root2, p2 = acc._agc_profile(2)
    key_a = accts.account_key("antigravity", "alpha@example.invalid")
    key_b = accts.account_key("antigravity", "beta@example.invalid")
    nonce = iter(range(1, 1000))

    def append(root, captured, used, email):
        obs = acc.agc_obs(
            captured=captured,
            resets={b: r for b, (r, _u) in _ag_all_buckets(r5, rwk, used).items()},
            used={b: u for b, (_r, u) in _ag_all_buckets(r5, rwk, used).items()},
            email=email, nonce=next(nonce), profile_root=root)
        jr.append_record(obs)
        return obs["payload"]

    # ── one real account plus `unattributed`; the worker killed after the
    #    first receipt (journal only), then a cold real rebuild ────────────
    redirect_paths(ns, monkeypatch, tmp_path / "solo")
    first = append(root1, t0, 10.0, "alpha@example.invalid")
    assert first["account_key"] == key_a
    assert _ag_main(ns, capsys, "db", "rebuild", "--db", "stats")[0] == 0
    conn = ns["open_db"]()
    try:
        assert [tuple(r) for r in conn.execute(
            "SELECT provider, natural_id, email FROM accounts WHERE account_key = ?",
            (key_a,))] == [("antigravity", None, None)]
        assert {r[0] for r in conn.execute(
            "SELECT account_key FROM antigravity_quota_readings")} == {key_a}
    finally:
        conn.close()
    append(root1, t0 + minute, 20.0, None)
    jr.run_stats_ingest(mode="authoritative")
    code, out, err = _ag_main(ns, capsys, "antigravity", "quota", "statusline",
                              "--no-sync", "--json")
    assert code == 0, err
    windows = json.loads(out)["windows"]
    assert len(windows) == 8  # both identities, four buckets each
    assert {w["bucketId"] for w in windows} == set(Q.BUCKET_IDS)
    assert not any("accountKey" in w for w in windows), "R8: undecorated"
    code, out, _err = _ag_main(ns, capsys, "antigravity", "quota", "blocks",
                               "--no-sync", "--json")
    commands = [b["breakdownCommand"] for b in json.loads(out)["blocks"]]
    assert len(commands) == 8
    assert sum("--account unattributed" in c for c in commands) == 4
    for command in commands:
        argv = shlex.split(command)[1:]
        code, out, err = _ag_main(ns, capsys, *argv, "--no-sync", "--json")
        assert code == 0, (command, err)
        body = json.loads(out)
        want = Q.UNATTRIBUTED if "unattributed" in command else key_a
        assert body["accountKey"] == want, command

    # ── two real accounts in both orders, equal resets, a switch-back ──────
    redirect_paths(ns, monkeypatch, tmp_path / "pair")
    conn = ns["open_db"]()
    try:
        # A Codex account sharing the alpha email and a key prefix with the
        # Antigravity account (the same-local-identifier control), and one
        # Claude account.
        codex_key = key_a[:6] + ("0" * 26 if key_a[6] != "0" else "1" * 26)
        conn.execute(
            "INSERT INTO accounts (account_key, provider, email, label_source, "
            "first_seen_utc, last_seen_utc) VALUES (?, 'codex', ?, 'auto', "
            "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
            (codex_key, "alpha@example.invalid"))
        conn.execute(
            "INSERT INTO accounts (account_key, provider, email, label_source, "
            "first_seen_utc, last_seen_utc) VALUES ('c1aude0000000000000000000000000a',"
            " 'claude', 'gamma@example.invalid', 'auto', '2026-12-01T00:00:00Z',"
            " '2026-12-01T00:00:00Z')")
        conn.commit()
        legacy_counts = (CA.real_account_count(conn, "claude"),
                         CA.real_account_count(conn, "codex"))
        legacy_digest = DS.accounts_identity_digest(conn)
    finally:
        conn.close()
    assert legacy_counts == (1, 1)
    receipts = [append(root1, t0, 10.0, "alpha@example.invalid"),
                append(root1, t0 + minute, 50.0, "beta@example.invalid"),
                append(root1, t0 + 2 * minute, 12.0, "alpha@example.invalid"),
                append(root2, t0, 30.0, "beta@example.invalid"),
                append(root2, t0 + minute, 5.0, "alpha@example.invalid")]
    jr.run_stats_ingest(mode="authoritative")
    as_of = t0 + 5 * minute
    conn = ns["open_db"]()
    try:
        assert (CA.real_account_count(conn, "claude"),
                CA.real_account_count(conn, "codex")) == legacy_counts
        assert not CA.provider_is_decorated(conn, "codex")
        # Antigravity accounts never invalidate a Claude or Codex snapshot
        assert legacy_digest and DS.accounts_identity_digest(conn) == legacy_digest
        assert CA.real_account_count(conn, "antigravity") == 2
        population = AQ.quota_population(conn, as_of)
        identities = AQ.quota_identities(population)
        cycles_of = {i.identity: AQ.antigravity_cycles(conn, i.identity, as_of)
                     for i in identities}
        latest_of = {i.identity: AQ.latest_reading(conn, i.identity, as_of)
                     for i in identities}
        before_rebuild = _ag_dump(conn)
    finally:
        conn.close()
    assert len(cycles_of) == 16
    for bucket in Q.BUCKET_IDS:
        (a1,), (b1,) = (cycles_of[(p1, k, bucket)] for k in (key_a, key_b))
        assert [round(r.used_percent, 6) for r in a1.readings] == [10.0, 12.0]
        assert [round(r.used_percent, 6) for r in b1.readings] == [50.0]
        assert a1.anchor == b1.anchor  # equal resets, separate rows
        assert round(latest_of[(p1, key_a, bucket)].used_percent, 6) == 12.0
        (a2,), (b2,) = (cycles_of[(p2, k, bucket)] for k in (key_a, key_b))
        assert [round(r.used_percent, 6) for r in a2.readings] == [5.0]
        assert [round(r.used_percent, 6) for r in b2.readings] == [30.0]
    stamps = {(r["receipt_id"], r["account_key"]) for r in receipts}
    assert {(f[0], f[5]) for f in before_rebuild["antigravity_quota_frames"]} == stamps

    # decoration with two real accounts, `--account`, and next commands
    code, out, _err = _ag_main(ns, capsys, "antigravity", "quota", "statusline",
                               "--no-sync", "--json")
    windows = json.loads(out)["windows"]
    assert {w["accountKey"] for w in windows} == {key_a, key_b}
    assert all(w["accountLabel"] for w in windows)
    code, out, _err = _ag_main(ns, capsys, "antigravity", "quota", "statusline",
                               "--no-sync")
    assert key_a[:8] in out and key_b[:8] in out
    code, out, _err = _ag_main(ns, capsys, "antigravity", "quota", "statusline",
                               "--no-sync", "--json", "--account", key_b[:12])
    body = json.loads(out)
    assert body["accountKey"] == key_b
    assert {w["accountKey"] for w in body["windows"]} == {key_b}
    code, out, _err = _ag_main(ns, capsys, "antigravity", "quota", "blocks",
                               "--no-sync", "--json")
    commands = [b["breakdownCommand"] for b in json.loads(out)["blocks"]]
    assert len(commands) == 16
    assert all("--profile" in c and "--account" in c for c in commands)
    for command in commands[:4]:
        code, out, err = _ag_main(ns, capsys, *shlex.split(command)[1:],
                                  "--no-sync", "--json")
        assert code == 0, (command, err)
    # a reference spanning providers is ambiguous; a longer prefix is not;
    # an email never matches an Antigravity account
    code, _out, err = _ag_main(ns, capsys, "antigravity", "quota", "statusline",
                               "--no-sync", "--account", key_a[:6])
    assert code == 2 and codex_key[:8] in err and key_a[:8] in err
    code, _out, _err = _ag_main(ns, capsys, "antigravity", "quota", "statusline",
                                "--no-sync", "--account", "alpha@example.invalid")
    assert code == 2
    code, _out, _err = _ag_main(ns, capsys, "antigravity", "quota", "statusline",
                                "--no-sync", "--account", key_a[:7])
    assert code == 0

    # account list/show: last observed, never active, no Claude counters
    code, out, _err = _ag_main(ns, capsys, "account", "list", "--json")
    rows = {a["accountKey"]: a for a in json.loads(out)["accounts"]}
    assert rows[key_a]["active"] is False and rows[key_a]["lastObservedUtc"]
    assert "lastObservedUtc" not in rows[codex_key]
    code, out, _err = _ag_main(ns, capsys, "account", "list")
    line = next(ln for ln in out.splitlines() if ln.startswith("antigravity"))
    assert "last observed" in line
    code, out, _err = _ag_main(ns, capsys, "account", "show", key_a[:12], "--json")
    shown = json.loads(out)
    assert shown["attribution"] == {"quotaFrames": 3} and shown["active"] is False
    code, out, _err = _ag_main(ns, capsys, "account", "show", key_a[:12])
    assert "Last observed:" in out and "Active:" not in out
    assert "usage snapshot" not in out

    # every stamp and registry row survives a real rebuild
    assert _ag_main(ns, capsys, "db", "rebuild", "--db", "stats")[0] == 0
    conn = ns["open_db"]()
    try:
        assert _ag_dump(conn) == before_rebuild
    finally:
        conn.close()

    # ── claims, labels and next commands per account (§6.12): two real
    #    accounts crossing 90 % on one profile and an equal reset ─────────
    redirect_paths(ns, monkeypatch, tmp_path / "alerts")
    import _cctally_core as core
    import _lib_antigravity_paths as P
    data_dir = core.APP_DIR
    out_file = tmp_path / "notified.jsonl"
    capture = tmp_path / "notify_capture.py"
    capture.write_text(acc._AGW_NOTIFY_CAPTURE, encoding="utf-8")
    config = {"alerts": {"enabled": True, "notifier": "command",
                         "command_template": [sys.executable, str(capture),
                                              str(out_file), "{title}", "{body}",
                                              "{axis}", "{threshold}"],
                         "quota": {"enabled": True}}}
    (data_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    P.ensure_state_dir(data_dir)
    gates_on = dict(alert_gates=Q.alert_gates(config),
                    alert_rules=Q.extract_alert_rules(config))

    def crossing(captured, used, email):
        resets = {"gemini-5h": r5, "gemini-weekly": rwk}
        obs = acc.agc_obs(captured=captured, resets=resets,
                          used={"gemini-5h": used, "gemini-weekly": 1.0},
                          email=email, nonce=next(nonce), profile_root=root1,
                          **gates_on)
        jr.append_record(obs)
        return obs["payload"]["receipt_id"]

    ids = [crossing(t0, 50.0, "alpha@example.invalid"),
           crossing(t0 + minute, 50.0, "beta@example.invalid"),
           crossing(t0 + 2 * minute, 92.0, "alpha@example.invalid"),
           crossing(t0 + 3 * minute, 93.0, "beta@example.invalid")]
    jr.run_stats_ingest(mode="authoritative")
    conn = ns["open_db"]()
    try:
        settled = AQ.settle_quota(conn, data_dir, ids, now=t0 + 4 * minute)
        assert settled.blocked_by is None, settled
        terminals = sorted((r[0], r[1], r[2]) for r in conn.execute(
            "SELECT account_key, threshold, disposition FROM quota_threshold_events "
            "WHERE source = 'antigravity'"))
    finally:
        conn.close()
    assert terminals == sorted([(key_a, 90, "alerted"), (key_b, 90, "alerted")])
    notified = acc._agw_notified(out_file, expect=2)
    # two real accounts: each title carries its own account label
    assert sorted(n[0] for n in notified) == sorted(
        f"[{k[:8]}] Antigravity Gemini 5h quota 90%" for k in (key_a, key_b))
    log = [ln.split("\t") for ln in (core.LOG_DIR / "alerts.log").read_text(
        encoding="utf-8").splitlines() if "antigravity:gemini-5h@" in ln]
    assert sorted(f[7] for f in log) == sorted([key_a, key_b]), log
    for row in notified:
        command = re.search(r"`(cctally [^`]*)`", row[1]).group(1)
        assert "--account" in command and "--profile" not in command, command
        code, out, err = _ag_main(ns, capsys, *shlex.split(command)[1:],
                                  "--no-sync", "--json")
        assert code == 0, (command, err)
        selected = json.loads(out)["accountKey"]
        assert row[0].startswith(f"[{selected[:8]}] "), (row[0], command)
        assert any(f[7] == selected for f in log)
    selections = {re.search(r"--account (\S+)", n[1]).group(1) for n in notified}
    assert len(selections) == 2, selections
