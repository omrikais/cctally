"""#416 Slice 3 — the Codex read model's account axis (spec sections 5.2-5.6).

Decision D2 says selecting a Codex account re-scopes the WHOLE Codex view, not
just which hero card renders. The server therefore emits the legacy merged
bucket unchanged as a PARENT and per-account CHILDREN beside it (section 5.3,
review F10): the aggregator accumulates in encounter order and preserves
first-seen model order plus merged `model_breakdowns`, so re-parenthesizing
floats per account can move a ULP and scalar summation cannot reconstruct
`models` / `model_breakdowns` at all. Weekly rows additionally carry
non-additive `used_pct` and `dollar_per_pct`. No aggregate is reconstructed in
JavaScript.

Everything here is R8-gated: the whole `account_scopes` surface is absent below
two REAL accounts, so a single-account install's envelope is byte-identical.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys
from collections.abc import Mapping
from types import SimpleNamespace

import pytest

from _cctally_dashboard_sources import DashboardReadContext
from _lib_quota import QuotaObservation, QuotaWindowIdentity

from test_dashboard_source_read_model import (  # noqa: E402
    NOW,
    START,
    _cache_root_key,
    _install_active_native_cycle,
    _seeded_context,
)
from test_dashboard_accounts_wire import (  # noqa: E402
    _ACCT_A,
    _ACCT_B,
    _seed_codex_accounts,
)

UTC = dt.timezone.utc
UNATTRIBUTED = "unattributed"


def _split_corpus_accounts(cache, keys=(_ACCT_A, _ACCT_B), *, clones=3):
    """Clone the synced corpus row, then stamp every row round-robin over `keys`.

    The clones deliberately REUSE the corpus row's `conversation_key` and
    `source_root_key`, so the thread join still succeeds and the source takes the
    QUALIFIED read path — the one the dashboard actually takes. Fresh orphan rows
    would flip it into its `metadata_incomplete` fallback and exercise a
    different reader (whose entry type already carries the account, which is
    exactly the gap this partition has to close on the main path).
    """
    template = cache.execute(
        "SELECT source_path, line_offset, timestamp_utc, session_id, model, "
        "input_tokens, cached_input_tokens, output_tokens, "
        "reasoning_output_tokens, total_tokens, source_root_key, "
        "conversation_key FROM codex_session_entries ORDER BY id LIMIT 1"
    ).fetchone()
    assert template is not None, "precondition: the corpus synced a row"
    for index in range(clones):
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            " input_tokens, cached_input_tokens, output_tokens, "
            " reasoning_output_tokens, total_tokens, source_root_key, "
            " conversation_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"/cached/clone-{index}.jsonl", 500_000 + index,
             (NOW - dt.timedelta(hours=index + 1)).isoformat(),
             f"clone-session-{index}", template[4], template[5], template[6],
             template[7], template[8], template[9], template[10], template[11]),
        )
    ids = [int(r[0]) for r in cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id")]
    assert len(ids) >= 2, "precondition: the corpus has rows to split"
    for position, row_id in enumerate(ids):
        cache.execute(
            "UPDATE codex_session_entries SET account_key=? WHERE id=?",
            (keys[position % len(keys)], row_id))
    cache.commit()
    return ids


def _observations(root, account_key, *, weekly_reset, used_weekly, used_5h):
    return (
        QuotaObservation(
            identity=QuotaWindowIdentity(
                source="codex", source_root_key=root, logical_limit_key="limit",
                observed_slot="primary", window_minutes=10_080,
                account_key=account_key,
            ),
            captured_at=NOW - dt.timedelta(minutes=10),
            used_percent=used_weekly, resets_at=weekly_reset,
            source_path=f"/private/{account_key[:4]}.jsonl", line_offset=1,
        ),
        QuotaObservation(
            identity=QuotaWindowIdentity(
                source="codex", source_root_key=root, logical_limit_key="limit",
                observed_slot="primary", window_minutes=300,
                account_key=account_key,
            ),
            captured_at=NOW - dt.timedelta(minutes=10),
            used_percent=used_5h, resets_at=NOW + dt.timedelta(hours=4),
            source_path=f"/private/{account_key[:4]}-5h.jsonl", line_offset=2,
        ),
    )


def _context(cache, stats):
    return DashboardReadContext(
        cache_conn=cache, stats_conn=stats, range_start=START,
        now_utc=NOW, display_tz_name="UTC",
    )


@pytest.fixture
def codex_env(tmp_path, monkeypatch):
    """A real synced Codex cache whose rows are split across two accounts."""
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    source_module = sys.modules["_cctally_dashboard_sources"]
    root = _cache_root_key(cache)
    _split_corpus_accounts(cache)
    observations = (
        *_observations(root, _ACCT_A, weekly_reset=NOW + dt.timedelta(days=2),
                       used_weekly=40.0, used_5h=12.0),
        *_observations(root, _ACCT_B, weekly_reset=NOW + dt.timedelta(days=3),
                       used_weekly=55.0, used_5h=30.0),
    )
    monkeypatch.setattr(
        source_module, "load_codex_quota_observations", lambda **_k: observations)
    try:
        yield ns, cache, stats, source_module, root
    finally:
        cache.close()
        stats.close()


def _build(source_module, cache, stats, *, version):
    return source_module.build_codex_source_state(
        _context(cache, stats), data_version=version)


def _decorate(stats):
    _seed_codex_accounts(stats, [
        dict(account_key=_ACCT_A, email="a@x.com", label="alice", plan_type="pro"),
        dict(account_key=_ACCT_B, email="b@x.com", label="bob", plan_type="team"),
    ])


# --------------------------------------------------------------------------
# Task 11 — the in-memory partition, parent + children.
# --------------------------------------------------------------------------

def _flatten(value, prefix=""):
    """Every leaf of a wire subtree as ``path -> scalar``, so a diff can say
    which keys were ADDED versus which values MOVED.

    `Mapping`/`Sequence`, not `dict`/`list`: the wire is frozen into
    `MappingProxyType` and tuples, and `MappingProxyType` is NOT a `dict`
    subclass — matching on `dict` silently collapses the whole subtree into one
    opaque leaf, which reports every real change as zero added keys.
    """
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for key in value:
            out.update(_flatten(value[key], f"{prefix}.{key}"))
        return out
    if isinstance(value, (list, tuple)):
        out = {}
        for index, item in enumerate(value):
            out.update(_flatten(item, f"{prefix}[{index}]"))
        return out
    return {prefix: value}


def test_an_undecorated_source_emits_no_account_scopes(codex_env):
    """R8. A <=1-real-account install adds NOTHING — the whole surface is
    absent, not present-and-empty."""
    _ns, cache, stats, source_module, _root = codex_env
    state = _build(source_module, cache, stats, version="undecorated-v1")
    assert "account_scopes" not in state.data


def test_children_sum_to_the_parent_totals(codex_env):
    """The children partition the parent — no row is dropped and none is
    double-counted. USD only: percentages and resets are NEVER summed (D6)."""
    _ns, cache, stats, source_module, _root = codex_env
    _decorate(stats)
    data = _build(source_module, cache, stats, version="v1").data
    scopes = data["account_scopes"]
    for period in ("daily", "monthly"):
        parent = data["periods"][period]
        assert parent["total_cost_usd"] > 0, "precondition: the parent has spend"
        assert sum(
            scope["periods"][period]["total_cost_usd"] for scope in scopes.values()
        ) == pytest.approx(parent["total_cost_usd"], abs=1e-9)
        assert sum(
            scope["periods"][period]["total_tokens"] for scope in scopes.values()
        ) == parent["total_tokens"]


def test_a_child_carries_only_its_own_accounts_rows(codex_env):
    """The whole point of D2: two accounts with disjoint rows must produce
    disjoint children, and a child must not equal the merged parent."""
    _ns, cache, stats, source_module, _root = codex_env
    _decorate(stats)
    data = _build(source_module, cache, stats, version="v1").data
    scopes = data["account_scopes"]
    a_sessions = {row["key"] for row in scopes[_ACCT_A]["sessions"]["rows"]}
    b_sessions = {row["key"] for row in scopes[_ACCT_B]["sessions"]["rows"]}
    parent_sessions = {row["key"] for row in data["sessions"]["rows"]}
    assert a_sessions and b_sessions
    assert a_sessions.isdisjoint(b_sessions)
    assert a_sessions | b_sessions == parent_sessions
    assert scopes[_ACCT_A]["periods"]["daily"]["total_cost_usd"] \
        != data["periods"]["daily"]["total_cost_usd"]


def test_an_account_with_no_rows_reports_empty_rather_than_the_parents_numbers(
        codex_env):
    """The literal reported symptom (acceptance criterion 2): selecting an
    account with no usage must not leave the previous account's numbers on
    screen."""
    _ns, cache, stats, source_module, _root = codex_env
    empty_key = "c" * 32
    _seed_codex_accounts(stats, [
        dict(account_key=_ACCT_A, email="a@x.com", label="alice", plan_type="pro"),
        dict(account_key=empty_key, email="c@x.com", label="carol", plan_type="pro"),
    ])
    data = _build(source_module, cache, stats, version="v1").data
    scope = data["account_scopes"][empty_key]
    assert scope["is_empty"] is True
    assert scope["periods"]["daily"]["rows"] == ()
    assert scope["periods"]["daily"]["total_cost_usd"] == 0.0
    assert scope["sessions"]["rows"] == ()
    assert scope["projects"]["rows"] == ()
    assert data["account_scopes"][_ACCT_A]["is_empty"] is False


# --------------------------------------------------------------------------
# Task 12 — account-scoped quota blocks and alerts (spec sections 5.2, 5.4).
#
# `_quota_wire` filtered blocks by `source_root_key` + time against a SINGLE
# `cycle` — which is `cycles_all[0]`, i.e. the FIRST account's — and never by
# account, so two accounts sharing one physical root saw each other's 5h blocks
# (and its physical dedup then collapsed the two into one). `_alerts_wire`'s
# three SELECTs neither selected nor emitted `account_key`, so removing the
# `alerts-unfiltered-note` disclaimer without this would expose cross-account
# alerts outright.
# --------------------------------------------------------------------------

def _seed_5h_block(stats, *, root, account_key, limit_key, start_at, resets_at,
                   percent=9.0):
    stats.execute(
        "INSERT INTO quota_window_blocks (source, source_root_key, "
        "logical_limit_key, observed_slot, window_minutes, limit_id, "
        "limit_name, resets_at_utc, nominal_start_at_utc, "
        "first_observed_at_utc, last_observed_at_utc, first_percent, "
        "current_percent, last_source_path, last_line_offset, generation, "
        "account_key) VALUES ('codex',?,?, 'primary', 300, 'codex', "
        "'5h limit', ?, ?, ?, ?, 1.0, ?, '/x.jsonl', 1, 'g1', ?)",
        (root, limit_key, resets_at.isoformat(), start_at.isoformat(),
         start_at.isoformat(), resets_at.isoformat(), percent, account_key),
    )
    stats.commit()


def _seed_quota_alert(stats, *, root, account_key, threshold, created_at):
    stats.execute(
        "INSERT INTO quota_threshold_events (source, source_root_key, "
        "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
        "threshold, qualifying_kind, qualifying_percent, projected_percent, "
        "severity, created_at_utc, disposition, alerted_at, account_key) "
        "VALUES ('codex',?, 'limit', 'primary', 10080, "
        "'2026-07-22T00:00:00+00:00', ?, 'actual', 92.5, NULL, 'warn', ?, "
        "'alerted', ?, ?)",
        (root, threshold, created_at, created_at, account_key),
    )
    stats.commit()


def _seed_vendor_wide_budget_alert(stats):
    stats.execute(
        "INSERT INTO budget_milestones (vendor, period_start_at, period, "
        "threshold, budget_usd, spent_usd, consumption_pct, crossed_at_utc, "
        "alerted_at, account_key) VALUES ('codex', '2026-07-01T00:00:00Z', "
        "'monthly', 90, 100.0, 92.0, 92.0, '2026-07-19T00:00:00Z', "
        "'2026-07-19T00:00:00Z', '*')")
    stats.commit()


def test_quota_blocks_are_scoped_to_the_block_identity_account(codex_env):
    """Two accounts sharing one physical root, one 5h window each. Each child
    must see only its own, and the two must be DIFFERENT blocks — the merged
    wire's physical dedup key previously collapsed them into one, so a focused
    account got the other account's block key with its own cost pasted in."""
    _ns, cache, stats, source_module, root = codex_env
    _decorate(stats)
    start_at = NOW - dt.timedelta(hours=4)
    resets_at = NOW + dt.timedelta(hours=1)
    _seed_5h_block(stats, root=root, account_key=_ACCT_A, limit_key="limit-a",
                   start_at=start_at, resets_at=resets_at)
    _seed_5h_block(stats, root=root, account_key=_ACCT_B, limit_key="limit-b",
                   start_at=start_at, resets_at=resets_at)
    scopes = _build(source_module, cache, stats, version="v1").data["account_scopes"]
    a_blocks = scopes[_ACCT_A]["quota"]["blocks"]
    b_blocks = scopes[_ACCT_B]["quota"]["blocks"]
    assert len(a_blocks) == 1 and len(b_blocks) == 1
    assert {block["account_key"] for block in a_blocks} == {_ACCT_A}
    assert {block["account_key"] for block in b_blocks} == {_ACCT_B}
    assert a_blocks[0]["key"] != b_blocks[0]["key"], (
        "both accounts resolved to ONE block — the physical dedup key still "
        "merges two accounts' windows")


#: Canonical-JSON order: the model pool's key sorts before the account's own.
_POOL_KEY = '{"limitId":"codex","modelPool":"gpt-5.3-codex-spark"}'
_ACCOUNT_KEY = '{"limitId":"codex","observedSlot":"primary"}'


def _spend_inside(source_module, cache, stats, account_key, rows):
    """An independent read of ``account_key``'s dollars inside ``rows``."""
    spans = [(dt.datetime.fromisoformat(row["start_at"]),
              dt.datetime.fromisoformat(row["end_at"])) for row in rows]
    return sum(
        entry.cost_usd
        for entry in source_module.load_cached_rooted_codex_accounting_entries(
            START, NOW + dt.timedelta(hours=1),
            speed=_context(cache, stats).speed, cache_conn=cache)
        if entry.account_key == account_key
        and any(start <= entry.timestamp < end for start, end in spans))


@pytest.mark.parametrize("order", (1,), ids=("a_first",))
def test_1074_two_accounts_on_one_window_keep_their_own_pools_and_cost(
    codex_env, order,
):
    """#1074. Detects one account's row borrowing the other's percentage,
    model pool or dollars, or the two folded into one row, when both sit on
    one physical window under one block key."""
    _ns, cache, stats, source_module, root = codex_env
    _decorate(stats)
    start_at, resets_at = NOW - dt.timedelta(hours=4), NOW + dt.timedelta(hours=1)
    expected = {_ACCT_A: (9.0, 36.0), _ACCT_B: (17.0, 50.0)}
    for account in list(expected)[::order]:
        for limit_key, percent in zip(
                (_ACCOUNT_KEY, _POOL_KEY), expected[account]):
            _seed_5h_block(
                stats, root=root, account_key=account, limit_key=limit_key,
                start_at=start_at, resets_at=resets_at, percent=percent)
    data = _build(source_module, cache, stats, version="v1").data
    merged = {row["account_key"]: row for row in data["quota"]["blocks"]}
    assert len(data["quota"]["blocks"]) == 2
    assert len({row["key"] for row in merged.values()}) == 1, (
        "precondition: both accounts publish one block key")
    costs = set()
    for account, (percent, pool_percent) in expected.items():
        (child,) = data["account_scopes"][account]["quota"]["blocks"]
        assert child == merged[account]
        assert "model_scoped" not in child
        assert child["current_percent"] == percent
        assert [dict(pool) for pool in child["model_pools"]] == [{
            "model_pool": "gpt-5.3-codex-spark",
            "current_percent": pool_percent}]
        assert child["cost_usd"] == pytest.approx(_spend_inside(
            source_module, cache, stats, account, [child]), abs=1e-9)
        costs.add(child["cost_usd"])
    assert len(costs) == 2 and all(costs), "non-vacuity: distinct spend"


def test_alerts_carry_the_account_and_vendor_wide_stays_visible(codex_env):
    _ns, cache, stats, source_module, root = codex_env
    _decorate(stats)
    _seed_quota_alert(stats, root=root, account_key=_ACCT_A, threshold=90,
                      created_at="2026-07-18T00:00:00+00:00")
    _seed_quota_alert(stats, root=root, account_key=_ACCT_B, threshold=95,
                      created_at="2026-07-18T01:00:00+00:00")
    _seed_vendor_wide_budget_alert(stats)
    rows = _build(source_module, cache, stats, version="v1").data["alerts"]["rows"]
    assert all("account_key" in row for row in rows)
    assert {row["account_key"] for row in rows} == {_ACCT_A, _ACCT_B, "*"}


# --------------------------------------------------------------------------
# Task 13 — share bodies must honour the focused account (spec section 5.6,
# review F16).
#
# This is a DISCLOSURE bug, not a missing feature: the handler already parses
# `account` and already stamps it on the digest, the response and the history
# metadata — it just never passes it to the snapshot builder. A focused user
# therefore exports an ALL-ACCOUNT body LABELLED with the focused account, which
# is worse than an unlabelled one.
# --------------------------------------------------------------------------

def _share_snapshot(source_module, cache, stats, *, panel, account, version="v1"):
    import _cctally_dashboard_share as share_mod
    from types import SimpleNamespace

    state = _build(source_module, cache, stats, version=version)
    data_snap = SimpleNamespace(
        source_bundle=SimpleNamespace(sources={"codex": state}))
    snaps, _states, _panel_data = share_mod._share_build_source_snapshots(
        ls=share_mod._share_load_lib(),
        template=None, template_id="codex-default", panel=panel,
        options={}, source="codex", source_explicit=True,
        data_snap=data_snap, account=account,
    )
    return snaps[0]


def _share_cost(snapshot):
    return sum(
        float(row.cells["cost"].usd) for row in snapshot.rows
        if "cost" in row.cells
    )


def test_a_focused_share_body_contains_only_that_accounts_rows(codex_env):
    """Acceptance criterion 9. The handler already stamped the focused account
    on the digest, the response and the history metadata — so an unscoped body
    is not merely incomplete, it is MISLABELLED as one account's."""
    _ns, cache, stats, source_module, _root = codex_env
    _decorate(stats)
    data = _build(source_module, cache, stats, version="v1").data
    scoped = data["account_scopes"][_ACCT_A]["sessions"]
    merged = data["sessions"]
    assert 0 < len(scoped["rows"]) < len(merged["rows"]), (
        "precondition: the focused account owns strictly fewer sessions than "
        "the merged view")

    snapshot = _share_snapshot(
        source_module, cache, stats, panel="sessions", account=_ACCT_A)
    assert len(snapshot.rows) == len(scoped["rows"]), (
        f"the share body carried {len(snapshot.rows)} sessions; the focused "
        f"account owns {len(scoped['rows'])} of {len(merged['rows'])} — "
        "another account's sessions leaked into a focused export")
    assert _share_cost(snapshot) == pytest.approx(
        scoped["total_cost_usd"], abs=1e-9)
    assert _share_cost(snapshot) != pytest.approx(
        merged["total_cost_usd"], abs=1e-9)


def test_a_focused_share_of_an_unknown_account_fails_closed(codex_env):
    """Never fall back to the merged body for an account the decorated source
    does not know — that fallback IS the leak."""
    _ns, cache, stats, source_module, _root = codex_env
    _decorate(stats)
    with pytest.raises(ValueError):
        _share_snapshot(
            source_module, cache, stats, panel="sessions", account="f" * 32)


# --------------------------------------------------------------------------
# Task 14 — the Slice 3A review's account-predicate class (B1-B4).
#
# One defect shape, four instances: a stats.db or cache.db read reachable from
# `_codex_account_scopes_wire` that filters by ROOT, TIME and SLOT but not by
# ACCOUNT. `quota_window_blocks` is `UNIQUE(source, source_root_key,
# account_key, logical_limit_key, observed_slot, window_minutes,
# resets_at_utc)`, so two accounts on ONE root genuinely produce two rows — and
# an unscoped read pools them. Pooling a percentage is the never-combine
# violation D6 forbids outright; pooling spend silently re-attributes money.
# --------------------------------------------------------------------------

_WEEK_MINUTES = 10_080


def _seed_weekly_block(stats, *, root, account_key, start_at, resets_at,
                       current_percent, limit_key="limit"):
    stats.execute(
        "INSERT INTO quota_window_blocks (source, source_root_key, "
        "logical_limit_key, observed_slot, window_minutes, limit_id, "
        "limit_name, resets_at_utc, nominal_start_at_utc, "
        "first_observed_at_utc, last_observed_at_utc, first_percent, "
        "current_percent, last_source_path, last_line_offset, generation, "
        "account_key) VALUES ('codex',?,?, 'primary', 10080, 'codex', "
        "'7-day limit', ?, ?, ?, ?, 0.0, ?, '/x.jsonl', 1, 'g1', ?)",
        (root, limit_key, resets_at.isoformat(), start_at.isoformat(),
         start_at.isoformat(), resets_at.isoformat(), current_percent,
         account_key),
    )
    stats.commit()


def _seed_weekly_milestone(stats, *, root, account_key, resets_at, threshold,
                           captured_at, source_path, line_offset,
                           limit_key="limit", window_minutes=_WEEK_MINUTES):
    stats.execute(
        "INSERT INTO quota_percent_milestones (source, source_root_key, "
        "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
        "percent_threshold, captured_at_utc, source_path, line_offset, "
        "high_water_percent, generation, account_key) "
        "VALUES ('codex',?,?, 'primary', ?, ?, ?, ?, ?, ?, ?, 'g1', ?)",
        (root, limit_key, window_minutes, resets_at.isoformat(), threshold,
         captured_at.isoformat(), source_path, line_offset, threshold,
         account_key),
    )
    stats.commit()


def _seed_quota_snapshot(cache, *, root, account_key, resets_at, captured_at,
                         source_path, line_offset, limit_key="limit",
                         window_minutes=_WEEK_MINUTES, used_percent=1.0):
    cache.execute(
        "INSERT INTO quota_window_snapshots (source, source_root_key, "
        "source_path, line_offset, captured_at_utc, observed_slot, "
        "logical_limit_key, limit_id, limit_name, window_minutes, "
        "used_percent, resets_at_utc, account_key) "
        "VALUES ('codex',?,?,?,?, 'primary', ?, 'codex', '7-day limit', "
        "?,?,?,?)",
        (root, source_path, line_offset, captured_at.isoformat(), limit_key,
         window_minutes, used_percent, resets_at.isoformat(), account_key),
    )
    cache.commit()


# -- B1: the durable weekly read ------------------------------------------

def test_a_child_weekly_period_carries_only_its_own_accounts_percentage(
        codex_env):
    """B1 (BLOCKING). `_codex_weekly_periods` selects `FROM
    quota_window_blocks WHERE source='codex' AND window_minutes=10080 AND
    source_root_key IN (...)` with NO account predicate, merges boundaries
    within `_FIVE_HOUR_JITTER_FLOOR_SECONDS`, pools their `current_percent`
    values and takes `max(...)`. Two accounts on one root whose weekly
    boundaries land 30s apart therefore hand the focused account the OTHER
    account's percentage — and `dollar_per_pct` becomes this account's spend
    divided by that account's percentage."""
    _ns, cache, stats, source_module, root = codex_env
    _decorate(stats)
    # A's live cycle is anchored at `resets_at - 7d`, so putting A's durable row
    # on that same instant makes the live boundary and the durable row ONE
    # period; B's row lands 30s later, inside the jitter floor, and merges too.
    a_reset = NOW + dt.timedelta(days=2)
    a_start = a_reset - dt.timedelta(minutes=_WEEK_MINUTES)
    _seed_weekly_block(stats, root=root, account_key=_ACCT_A,
                       start_at=a_start, resets_at=a_reset,
                       current_percent=40.0)
    _seed_weekly_block(stats, root=root, account_key=_ACCT_B,
                       start_at=a_start + dt.timedelta(seconds=30),
                       resets_at=NOW + dt.timedelta(days=3),
                       current_percent=97.0)
    # Non-vacuity: the RED must come from the durable weekly SQL, not from
    # `active_cycle`. Unscoped, that SQL sees BOTH rows and merges them into one
    # period whose pooled percentage is the max of the two.
    merged = source_module._codex_weekly_periods(
        stats, source_root_keys=(root,), active_cycle=None)
    assert len(merged) == 1 and merged[0].used_percent == 97.0, (
        "precondition: the unscoped weekly read must pool both accounts")

    scopes = _build(source_module, cache, stats, version="v1").data["account_scopes"]
    a_rows = scopes[_ACCT_A]["periods"]["weekly"]["rows"]
    assert a_rows, "precondition: account A owns weekly spend"
    assert {row.get("used_pct") for row in a_rows} <= {40.0}, (
        "account A's weekly used_pct carries account B's percentage")
    for row in a_rows:
        assert row.get("dollar_per_pct") == pytest.approx(
            row["cost_usd"] / 40.0, abs=1e-9), (
                "$/1% divides A's spend by another account's percentage")


def test_the_merged_weekly_period_discloses_every_account_in_a_jitter_blend(
        codex_env):
    """#424: a pooled percentage must carry every account that contributed."""
    _ns, cache, stats, source_module, root = codex_env
    a_reset = NOW + dt.timedelta(days=2)
    a_start = a_reset - dt.timedelta(minutes=_WEEK_MINUTES)
    _seed_weekly_block(stats, root=root, account_key=_ACCT_A,
                       start_at=a_start, resets_at=a_reset,
                       current_percent=40.0)
    _seed_weekly_block(stats, root=root, account_key=_ACCT_B,
                       start_at=a_start + dt.timedelta(seconds=30),
                       resets_at=NOW + dt.timedelta(days=3),
                       current_percent=97.0)
    periods = source_module._codex_weekly_periods(
        stats, source_root_keys=(root,), active_cycle=None)
    assert len(periods) == 1
    assert periods[0].used_percent == 97.0
    assert periods[0].start_at == a_start
    assert periods[0].account_keys == (_ACCT_A, _ACCT_B)

    undecorated = _build(
        source_module, cache, stats, version="undecorated-v1").data
    assert undecorated["periods"]["weekly"]["rows"]
    assert all(
        "account_keys" not in row
        for row in undecorated["periods"]["weekly"]["rows"]
    ), "R8: a <=1-real-account provider must keep the old wire shape"

    _decorate(stats)
    parent = _build(source_module, cache, stats, version="v1").data
    parent_rows = parent["periods"]["weekly"]["rows"]
    assert parent_rows, "precondition: the parent owns weekly spend"
    assert parent_rows[0]["account_keys"] == (_ACCT_A, _ACCT_B)
    assert parent_rows[0]["used_pct"] == 97.0

    # Focused children already carry one account's percentage and must not
    # redundantly label themselves with the pooled-parent account axis.
    child_rows = parent["account_scopes"][_ACCT_A]["periods"]["weekly"]["rows"]
    assert child_rows
    assert all("account_keys" not in row for row in child_rows)


# -- B2/F4: the 5h correlation and the milestone ladder --------------------

def _seed_weekly_breakdown_evidence(cache, stats, *, root, account_key,
                                    resets_at, threshold, tag):
    """Durable evidence that makes `codex_quota_breakdown` produce one row."""
    _seed_quota_snapshot(
        cache, root=root, account_key=account_key, resets_at=resets_at,
        captured_at=NOW - dt.timedelta(days=6),
        source_path=f"/private/{tag}.jsonl", line_offset=1)
    _seed_weekly_milestone(
        stats, root=root, account_key=account_key, resets_at=resets_at,
        threshold=threshold, captured_at=NOW - dt.timedelta(minutes=5),
        source_path=f"/private/{tag}.jsonl", line_offset=9)


def test_a_focused_milestone_ladder_excludes_another_accounts_spend(codex_env):
    """B2. `codex_quota_breakdown` reads `codex_session_entries WHERE
    source_root_key=? AND timestamp_utc BETWEEN ? AND ?` — root and time only —
    so a focused account's `cumulative_usd` / `marginal_usd` / token counts
    carry every account's spend on that root. The children must PARTITION the
    parent's ladder, never each repeat it."""
    _ns, cache, stats, source_module, root = codex_env
    _decorate(stats)
    a_reset = NOW + dt.timedelta(days=2)
    b_reset = NOW + dt.timedelta(days=3)
    _seed_weekly_breakdown_evidence(
        cache, stats, root=root, account_key=_ACCT_A, resets_at=a_reset,
        threshold=41, tag="aaaa")
    _seed_weekly_breakdown_evidence(
        cache, stats, root=root, account_key=_ACCT_B, resets_at=b_reset,
        threshold=56, tag="bbbb")
    data = _build(source_module, cache, stats, version="v1").data
    scopes = data["account_scopes"]

    def _one(rows, percent):
        hit = [row for row in rows if row["percent"] == percent]
        assert len(hit) == 1, f"expected exactly one milestone at {percent}%"
        return hit[0]

    parent = _one(data["quota"]["milestones"], 41)
    child_a = _one(scopes[_ACCT_A]["quota"]["milestones"], 41)
    child_b = _one(scopes[_ACCT_B]["quota"]["milestones"], 56)
    assert parent["cumulative_usd"] > 0, "precondition: the root has spend"
    assert child_a["cumulative_usd"] + child_b["cumulative_usd"] == \
        pytest.approx(parent["cumulative_usd"], abs=1e-9), (
            "the two children each repeat the whole root's spend instead of "
            "partitioning it")
    assert child_a["total_tokens"] + child_b["total_tokens"] == \
        parent["total_tokens"]


# -- B4: partition keys the registry does not know -------------------------

def test_an_account_key_absent_from_the_registry_still_gets_a_scope(codex_env):
    """B4. The scope set was built from the stats `accounts` registry cards
    while the partition keys off `codex_session_entries.account_key`. A key
    present in the data but not the registry — cache/stats drift after a stats
    rebuild — landed in a partition bucket with no scope, so the union of the
    children was silently LESS than the parent."""
    _ns, cache, stats, source_module, _root = codex_env
    ghost = "d" * 32
    cache.execute(
        "UPDATE codex_session_entries SET account_key=? WHERE id IN "
        "(SELECT id FROM codex_session_entries ORDER BY id LIMIT 1)", (ghost,))
    cache.commit()
    _decorate(stats)  # the registry knows A and B only
    data = _build(source_module, cache, stats, version="v1").data
    scopes = data["account_scopes"]
    assert ghost in scopes, (
        "a data-only account key was dropped: its rows are in no child")
    assert scopes[ghost]["periods"]["daily"]["total_cost_usd"] > 0, (
        "precondition: the ghost key owns real spend")
    assert scopes[ghost]["is_empty"] is False
    parent = data["periods"]["daily"]
    assert sum(scope["periods"]["daily"]["total_cost_usd"]
               for scope in scopes.values()) == pytest.approx(
        parent["total_cost_usd"], abs=1e-9)
    assert sum(scope["periods"]["daily"]["total_tokens"]
               for scope in scopes.values()) == parent["total_tokens"]


# --------------------------------------------------------------------------
# #556 S5 §3.5 — a per-account-only Codex budget must not destroy the provider.
# --------------------------------------------------------------------------


def test_codex_budget_compute_failure_degrades_locally_without_failing_provider(
    codex_env, monkeypatch,
):
    """The same explicit local contract Claude gets: a genuine computation error
    nulls the budget status, NAMES its reason, and does not take the provider
    down.

    The Unit 1 review found the original form of this test vacuous twice over.
    It ran on the per-account-ONLY fixture, where the parent status is ``None``
    before any failure, and it asserted only ``status is None`` — which the
    child would still satisfy if the ``status_unavailable`` sibling were
    deleted outright. So the fixture now carries a vendor-wide amount (making
    the parent's ``None`` a real consequence of the failure) and both scopes
    assert the named reason.
    """
    ns, cache, stats, source_module, _root = codex_env
    _decorate(stats)

    def _boom(**_kwargs):
        raise RuntimeError("budget kernel exploded")

    monkeypatch.setitem(ns, "budget_status_payload", _boom)
    context = _per_account_codex_context(cache, stats, ns)
    assert context.codex_budget["amount_usd"] == 100.0, (
        "precondition: a VENDOR-WIDE amount must be configured, or the parent "
        "status is None before the failure and this test proves nothing")
    state = source_module.build_codex_source_state(
        context, data_version="s5-codex-budget-boom-v1",
    )
    assert state.data is not None
    assert state.availability != "unavailable"
    assert not any(
        warning.code == "source_build_failed" for warning in state.warnings)

    for scope_label, domain in (
        ("vendor-wide", state.data["budget"]),
        ("account", state.data["account_scopes"][_ACCT_A]["budget"]),
    ):
        assert domain["status"] is None, scope_label
        unavailable = domain["status_unavailable"]
        assert unavailable["code"] == "budget_compute_failed", scope_label
        assert unavailable["provider"] == "codex", scope_label
        assert unavailable["message"].strip(), scope_label


# --------------------------------------------------------------------------
# #556 S5 §3.8 — focused child budget statuses reclock with their quota.
# --------------------------------------------------------------------------


def _per_account_codex_context(cache, stats, ns):
    """Both accounts carry their own Codex budget, at UNEQUAL amounts."""
    config = {
        "collector": {"week_start": "sunday"},
        "budget": {
            "codex": {
                "amount_usd": 100.0,
                "period": "calendar-month",
                "alert_thresholds": [90, 100],
                "accounts": {_ACCT_A: 25.0, _ACCT_B: 40.0},
            },
        },
    }
    return DashboardReadContext(
        cache_conn=cache, stats_conn=stats, range_start=START,
        now_utc=NOW, display_tz_name="UTC", week_start_idx=6,
        week_start_name="sunday",
        codex_budget=ns["_get_budget_config"](config)["codex"],
    )


def test_child_budget_reclock_uses_its_own_events_not_the_parent_tuple(codex_env):
    """Value-distinctness. The two accounts hold different spend, so a child
    reclocked from the vendor-wide event tuple would carry the PARENT's
    trailing-24h figure."""
    ns, cache, stats, source_module, _root = codex_env
    _decorate(stats)
    state = source_module.build_codex_source_state(
        _per_account_codex_context(cache, stats, ns),
        data_version="s5-child-events-v1",
    )
    later = NOW + dt.timedelta(hours=6)
    clocked = source_module.refresh_codex_source_clock(state, now_utc=later)
    parent = clocked.data["budget"]["status"]
    child = clocked.data["account_scopes"][_ACCT_A]["budget"]["status"]
    assert parent["recent_24h_usd"] != child["recent_24h_usd"], (
        "the child's trailing-24h spend must come from its OWN events")
    assert child["recent_24h_usd"] < parent["recent_24h_usd"]


# --------------------------------------------------------------------------
# #1179 — a caught Codex read names the panel it emptied, where it was made.
# --------------------------------------------------------------------------

class _FaultyStats:
    """The stats handle, with the statements ``fails(sql, params)`` names
    raising where SQLite would: every builder here catches its own error, so
    a fault placed any higher would not reach the code under test."""

    def __init__(self, conn, fails=lambda sql, params: False):
        self._conn = conn
        self.fails = fails
        self.failed = 0

    def execute(self, sql, params=()):
        if self.fails(sql, params):
            self.failed += 1
            raise sqlite3.OperationalError("1179 fault")
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _weekly_read(sql, _params):
    return ("FROM quota_window_blocks" in sql
            and "ORDER BY nominal_start_at_utc DESC" in sql)


def _blocks_read(sql, _params):
    return "FROM quota_window_blocks" in sql and "ORDER BY resets_at_utc" in sql


def _block_signature_read(sql, _params):
    return ("FROM quota_window_blocks" in sql and "ORDER BY" not in sql
            and "limit_id" in sql and "first_observed_at_utc" in sql)


def _milestone_read(sql, _params):
    return "SELECT percent_threshold" in sql \
        and "FROM quota_percent_milestones" in sql


def _cycle_index_read(sql, _params):
    return ("FROM quota_window_blocks" in sql
            and "ORDER BY unixepoch(resets_at_utc) DESC" in sql)


def _alert_read(sql, _params):
    return "FROM quota_threshold_events" in sql


def _block_accounts_read(sql, _params):
    return "SELECT DISTINCT account_key FROM quota_window_blocks" in sql


def _of(account_key, read):
    """``read`` only where it is bound to ``account_key``; None = unscoped."""
    if account_key is None:
        return lambda sql, params: read(sql, params) and not (
            {_ACCT_A, _ACCT_B, UNATTRIBUTED} & set(map(str, params)))
    return lambda sql, params: read(sql, params) and account_key in params


def _1179_seed(cache, stats, root):
    """Rows behind every read above, for both accounts: a past and a live
    week, a live five-hour block, a live crossing and an alert each."""
    for offset, (key, days) in enumerate(((_ACCT_A, 2), (_ACCT_B, 3))):
        live_reset = NOW + dt.timedelta(days=days)
        for reset, percent in ((live_reset, 40.0),
                               (live_reset - dt.timedelta(days=7), 70.0)):
            _seed_weekly_block(
                stats, root=root, account_key=key,
                start_at=reset - dt.timedelta(minutes=_WEEK_MINUTES),
                resets_at=reset, current_percent=percent)
        # A priced row inside the past week, on the qualified read path.
        cache.execute(
            "INSERT INTO codex_session_entries (source_path, line_offset, "
            "timestamp_utc, session_id, model, input_tokens, "
            "cached_input_tokens, output_tokens, reasoning_output_tokens, "
            "total_tokens, source_root_key, conversation_key, account_key) "
            "SELECT ?, 1, ?, ?, model, input_tokens, cached_input_tokens, "
            "output_tokens, reasoning_output_tokens, total_tokens, "
            "source_root_key, conversation_key, ? "
            "FROM codex_session_entries ORDER BY id LIMIT 1",
            (f"/cached/past-{offset}.jsonl",
             (live_reset - dt.timedelta(days=9)).isoformat(),
             f"past-{offset}", key))
        _seed_5h_block(
            stats, root=root, account_key=key, limit_key=f"five-{offset}",
            start_at=NOW - dt.timedelta(hours=2, minutes=offset),
            resets_at=NOW + dt.timedelta(hours=3, minutes=-offset))
        _seed_weekly_breakdown_evidence(
            cache, stats, root=root, account_key=key, resets_at=live_reset,
            threshold=30 + offset, tag=f"1179-{offset}")
        _seed_quota_alert(stats, root=root, account_key=key,
                          threshold=90 + offset,
                          created_at=f"2026-07-18T0{offset}:00:00+00:00")
    cache.commit()


def _1179_rows(data):
    """Each flaggable read's published rows in one payload."""
    return {
        "weekly": data["periods"]["weekly"]["rows"],
        "blocks": data["quota"]["blocks"],
        "milestones": data["quota"]["milestones"],
        "week-index": data["quota"]["cycle_index"],
        "alerts": data["alerts"]["rows"],
    }


#: (fault, provider IDs, account IDs). A crossing's rows are read by its own
#: account in the merged pass too, so one bad ladder fails both readers.
_1179_SITES = {
    "parent-weekly": (_of(None, _weekly_read), ("weekly",), ()),
    "child-weekly": (_of(_ACCT_A, _weekly_read), (), (("weekly",),)),
    "parent-blocks": (_of(None, _blocks_read), ("blocks",), ()),
    "child-blocks": (_of(_ACCT_A, _blocks_read), (), (("blocks",),)),
    "child-block-signature": (
        _of(_ACCT_A, _block_signature_read), (), (("blocks",),)),
    "block-accounts": (_block_accounts_read, ("blocks",), ()),
    "milestones": (
        _of(_ACCT_A, _milestone_read), ("milestones",), (("milestones",),)),
    "child-week-index": (
        _of(_ACCT_A, _cycle_index_read), (), (("week-index",),)),
    "alerts": (_alert_read, ("alerts",), ()),
}


@pytest.mark.parametrize("site", ['parent-blocks', 'child-weekly'])
def test_1179_a_failed_read_is_named_where_it_was_made(codex_env, site):
    """Detects an unreadable Codex table published as "nothing happened": the
    parent's failure blamed on a healthy account, one account's on its
    sibling, or a recovered store still served the failed build's rows."""
    fails, provider, account = _1179_SITES[site]
    accounts = tuple((_ACCT_A, ids) for ids in account)
    _ns, cache, conn, source_module, root = codex_env
    _decorate(conn)
    _1179_seed(cache, conn, root)
    stats = _FaultyStats(conn)

    healthy = _build(source_module, cache, stats, version="v1")
    assert healthy.panel_read_failures == ((), ())
    scopes = healthy.data["account_scopes"]
    for payload in (healthy.data, scopes[_ACCT_A], scopes[_ACCT_B]):
        for name, rows in _1179_rows(payload).items():
            # A decorated parent has no cycle history of its own.
            assert rows or (payload is healthy.data and name == "week-index")

    stats.fails = fails
    # An unchanged child is served from its memo without any read.
    source_module.reset_codex_source_caches()
    broken = _build(source_module, cache, stats, version="v1")
    assert stats.failed, "precondition: the injected read ran and failed"
    assert broken.panel_read_failures == (provider, accounts)
    assert broken.availability == healthy.availability
    wire = sys.modules["_cctally_dashboard_envelope"]._panel_read_failures(
        SimpleNamespace(source_bundle=SimpleNamespace(
            sources={"codex": broken})))
    assert wire == {"codex": {
        "retrying": False,
        **({"source": list(provider)} if provider else {}),
        **({"accounts": {key: list(ids) for key, ids in accounts}}
           if accounts else {}),
    }}

    # Only the named rows moved, and only where they were named.
    from _lib_dashboard_sources import source_read_failures
    named = {None: set(provider), _ACCT_A: set(), _ACCT_B: set()}
    named.update({key: set(ids) for key, ids in accounts})
    if "alerts" in provider:
        # The one read the children share.
        named = {key: ids | {"alerts"} for key, ids in named.items()}
    if named[_ACCT_A]:
        # The merged Blocks list is the union of the children's.
        named[None] |= named[_ACCT_A] & {"blocks"}
    for key, ids in named.items():
        before, after = (
            state.data if key is None else state.data["account_scopes"][key]
            for state in (healthy, broken))
        before, after = _1179_rows(before), _1179_rows(after)
        assert {name for name in before if after[name] != before[name]} <= ids
        focus = source_read_failures(broken, key)
        assert focus == ids

    stats.fails = lambda sql, params: False
    recovered = _build(source_module, cache, stats, version="v1")
    assert recovered.panel_read_failures == ((), ())
    assert _flatten(recovered.data) == _flatten(healthy.data)
