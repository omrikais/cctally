"""#556 S3 — the canonical firing instant and the ordered provider union."""
from __future__ import annotations

import pytest

import _lib_dashboard_sources as sources


@pytest.mark.parametrize("raw,expected", [
    ("2026-08-10T13:58:00Z", "2026-08-10T13:58:00Z"),
    ("2026-08-10T13:58:00+00:00", "2026-08-10T13:58:00Z"),
    ("2026-08-10T15:58:00+02:00", "2026-08-10T13:58:00Z"),
    ("2026-08-10T08:58:00-05:00", "2026-08-10T13:58:00Z"),
])
def test_canonical_alerted_at_normalizes_every_spelling_to_one(raw, expected):
    assert sources.canonical_alerted_at(raw) == expected


@pytest.mark.parametrize("bad", [None, "", "2026-08-10T13:58:00", "not-a-time", 17])
def test_canonical_alerted_at_rejects_rather_than_degrading(bad):
    # A bad value must raise. Degrading to "" is what let E1 sort silently.
    with pytest.raises(ValueError):
        sources.canonical_alerted_at(bad)


@pytest.mark.parametrize("raw,expected", [
    ("2026-08-10T13:58:00.500000Z", "2026-08-10T13:58:00.500000Z"),
    ("2026-08-10T13:58:00.500000+00:00", "2026-08-10T13:58:00.500000Z"),
    ("2026-08-10T15:58:00.250000+02:00", "2026-08-10T13:58:00.250000Z"),
])
def test_canonical_alerted_at_keeps_the_subsecond_instant(raw, expected):
    """#869 F14. A Codex budget crossing records its exact scan cutoff, so the
    canonical instant keeps the fraction a whole-second spelling never had."""
    assert sources.canonical_alerted_at(raw) == expected


def _state(source, rows):
    return sources.SourceDashboardState(
        source=source,
        availability="ok",
        freshness="fresh",
        warnings=(),
        data_version="v",
        last_success_at=None,
        capabilities={},
        data={"alerts": {"rows": tuple(rows)}},
    )


def test_union_interleaves_providers_by_firing_instant():
    # Claude rows carry alerted_at and NO created_at — the production shape.
    claude = [
        {"source": "claude", "id": "c1", "alerted_at": "2026-08-10T13:59:00Z"},
        {"source": "claude", "id": "c2", "alerted_at": "2026-08-10T13:57:00Z"},
    ]
    # Codex rows carry `created_at` too, as the equal-valued compatibility
    # alias the wire publishes. Keeping it here means a regression back to
    # sorting on `created_at` fails this test rather than passing it.
    # One Codex row is offset-spelled: 15:58+02:00 IS 13:58Z, and sorts FIRST
    # under a lexicographic compare while belonging second.
    codex = [
        {"source": "codex", "key": "x1", "alerted_at": "2026-08-10T15:58:00+02:00",
         "created_at": "2026-08-10T15:58:00+02:00"},
        {"source": "codex", "key": "x2", "alerted_at": "2026-08-10T13:56:00Z",
         "created_at": "2026-08-10T13:56:00Z"},
    ]
    rows = sources._combined_alert_rows(_state("claude", claude), _state("codex", codex))
    assert [r.get("id") or r.get("key") for r in rows] == ["c1", "x1", "c2", "x2"]


def test_union_ties_break_claude_before_codex_preserving_native_order():
    same = "2026-08-10T13:00:00Z"
    claude = [{"source": "claude", "id": "c1", "alerted_at": same},
              {"source": "claude", "id": "c2", "alerted_at": same}]
    codex = [{"source": "codex", "key": "x1", "alerted_at": "2026-08-10T15:00:00+02:00"}]
    rows = sources._combined_alert_rows(_state("claude", claude), _state("codex", codex))
    assert [r.get("id") or r.get("key") for r in rows] == ["c1", "c2", "x1"]


def test_union_orders_same_second_alerts_by_full_instant():
    """#869 F14. A Codex crossing half a second after a Claude one is newer;
    truncating both to the second tied them and kept the Claude row first."""
    claude = [{"source": "claude", "id": "c1", "alerted_at": "2026-08-10T13:58:00Z"}]
    codex = [
        {"source": "codex", "key": "x1",
         "alerted_at": "2026-08-10T13:58:00.500000Z"},
        {"source": "codex", "key": "x0",
         "alerted_at": "2026-08-10T15:57:59.900000+02:00"},
    ]
    rows = sources._combined_alert_rows(_state("claude", claude), _state("codex", codex))
    assert [r.get("id") or r.get("key") for r in rows] == ["x1", "c1", "x0"]


def test_union_raises_on_a_row_with_no_firing_instant():
    claude = [{"source": "claude", "id": "c1"}]
    with pytest.raises(ValueError):
        sources._combined_alert_rows(_state("claude", claude), _state("codex", []))


# ── Task 2: instant-aware ordering before every truncation (§2.3) ──────────
#
# `load_script` is imported here rather than at module scope because the tests
# above are pure-kernel and must not pay for a namespace load.
from conftest import load_script, redirect_paths  # noqa: E402


@pytest.fixture
def ns(monkeypatch, tmp_path):
    namespace = load_script()
    redirect_paths(namespace, monkeypatch, tmp_path)
    return namespace


def _seed_budget_alert(
    conn, *, vendor, threshold, period_start_at, crossed_at, alerted_at,
):
    conn.execute(
        "INSERT INTO budget_milestones "
        "(vendor, period_start_at, period, threshold, budget_usd, spent_usd, "
        " consumption_pct, crossed_at_utc, alerted_at, account_key) "
        "VALUES (?, ?, 'subscription-week', ?, 100.0, 50.0, 50.0, ?, ?, '*')",
        (vendor, period_start_at, threshold, crossed_at, alerted_at),
    )


def test_per_axis_truncation_keeps_the_newest_rows_across_spellings(ns):
    """A LIMIT decides MEMBERSHIP, so it must compare instants, not spellings.

    The offset-spelled row is the OLDEST of the three, yet its text sorts above
    both `Z`-spelled rows. Under a textual `ORDER BY … LIMIT 2` it displaces the
    genuinely-second row, which no later projection or composition can recover.
    """
    conn = ns["open_db"]()
    try:
        _seed_budget_alert(
            conn, vendor="claude", threshold=50,
            period_start_at="2026-08-03T00:00:00Z",
            crossed_at="2026-08-10T13:40:00Z",
            alerted_at="2026-08-10T13:59:00Z",
        )
        _seed_budget_alert(
            conn, vendor="claude", threshold=75,
            period_start_at="2026-08-04T00:00:00Z",
            crossed_at="2026-08-10T13:45:00Z",
            # 15:56+02:00 IS 13:56Z — the oldest row, spelled so it sorts first.
            alerted_at="2026-08-10T15:56:00+02:00",
        )
        _seed_budget_alert(
            conn, vendor="claude", threshold=90,
            period_start_at="2026-08-05T00:00:00Z",
            crossed_at="2026-08-10T13:50:00Z",
            alerted_at="2026-08-10T13:57:00Z",
        )
        conn.commit()
        rows = ns["_cctally_dashboard"]._build_alerts_envelope_array(conn, limit=2)
    finally:
        conn.close()
    assert [row["threshold"] for row in rows] == [50, 90]


def test_the_cross_axis_union_resort_is_instant_aware_too(ns):
    """The cut after the union re-sort is a truncation as well."""
    conn = ns["open_db"]()
    try:
        _seed_budget_alert(
            conn, vendor="claude", threshold=50,
            period_start_at="2026-08-03T00:00:00Z",
            crossed_at="2026-08-10T13:40:00Z",
            alerted_at="2026-08-10T15:56:00+02:00",  # 13:56Z — the older row
        )
        conn.execute(
            "INSERT INTO projected_milestones "
            "(week_start_at, period, metric, threshold, projected_value, "
            " denominator, crossed_at_utc, alerted_at, account_key) "
            "VALUES ('2026-08-03T00:00:00Z', 'subscription-week', 'weekly_pct', "
            "        100, 104.0, 100.0, ?, ?, '*')",
            ("2026-08-10T13:50:00Z", "2026-08-10T13:58:00Z"),
        )
        conn.commit()
        rows = ns["_cctally_dashboard"]._build_alerts_envelope_array(conn)
    finally:
        conn.close()
    assert [row["axis"] for row in rows] == ["projected", "budget"]


def test_codex_alert_wire_publishes_the_firing_instant_not_the_crossing_one(ns):
    """§2.4. The wire filtered on `alerted_at` and published `crossed_at_utc`."""
    import _cctally_dashboard_sources as ds

    conn = ns["open_db"]()
    try:
        _seed_budget_alert(
            conn, vendor="codex", threshold=50,
            period_start_at="2026-08-01T00:00:00Z",
            crossed_at="2026-08-10T13:40:00Z",
            alerted_at="2026-08-10T13:58:00Z",
        )
        conn.commit()
        [row] = ds._alerts_wire(conn)
    finally:
        conn.close()
    assert row["alerted_at"] == "2026-08-10T13:58:00Z"
    assert row["created_at"] == "2026-08-10T13:58:00Z"


def test_codex_alert_wire_truncates_by_firing_instant_not_crossing_instant(ns):
    """The wire's own LIMIT decided membership by the CROSSING instant.

    A row that fired most recently but crossed longest ago was dropped at the
    boundary, so the newest alert was missing from the Codex projection.
    """
    import _cctally_dashboard_sources as ds

    monkey_limit = 3
    conn = ns["open_db"]()
    try:
        for index in range(monkey_limit):
            _seed_budget_alert(
                conn, vendor="codex", threshold=10 + index,
                period_start_at=f"2026-08-0{index + 1}T00:00:00Z",
                crossed_at=f"2026-08-10T13:5{index}:00Z",
                alerted_at=f"2026-08-09T10:0{index}:00Z",
            )
        _seed_budget_alert(
            conn, vendor="codex", threshold=99,
            period_start_at="2026-08-06T00:00:00Z",
            crossed_at="2026-07-01T00:00:00Z",      # the OLDEST crossing
            alerted_at="2026-08-11T12:00:00Z",      # the NEWEST firing
        )
        conn.commit()
        original = ds.SOURCE_HISTORY_LIMIT
        ds.SOURCE_HISTORY_LIMIT = monkey_limit
        try:
            rows = ds._alerts_wire(conn)
        finally:
            ds.SOURCE_HISTORY_LIMIT = original
    finally:
        conn.close()
    assert [row["threshold"] for row in rows][0] == 99
    assert 99 in [row["threshold"] for row in rows]


def test_same_second_codex_alerts_survive_the_per_axis_limit_by_full_instant(ns):
    """#869 F14. The LIMIT decides membership, so it must see the fraction."""
    import _cctally_dashboard_sources as ds

    conn = ns["open_db"]()
    try:
        _seed_budget_alert(
            conn, vendor="codex", threshold=90,
            period_start_at="2026-08-01T00:00:00Z",
            crossed_at="2026-08-10T13:58:00.100000Z",
            alerted_at="2026-08-10T13:58:00.100000Z",
        )
        _seed_budget_alert(
            conn, vendor="codex", threshold=50,
            period_start_at="2026-08-02T00:00:00Z",
            crossed_at="2026-08-10T13:58:00.900000Z",
            alerted_at="2026-08-10T13:58:00.900000Z",
        )
        _seed_budget_alert(
            conn, vendor="claude", threshold=75,
            period_start_at="2026-08-03T00:00:00Z",
            crossed_at="2026-08-10T13:58:00Z",
            alerted_at="2026-08-10T13:58:00Z",
        )
        conn.commit()
        original = ds.SOURCE_HISTORY_LIMIT
        ds.SOURCE_HISTORY_LIMIT = 1
        try:
            wire = ds._alerts_wire(conn)
        finally:
            ds.SOURCE_HISTORY_LIMIT = original
        envelope = ns["_cctally_dashboard"]._build_alerts_envelope_array(
            conn, limit=1)
        full = ns["_cctally_dashboard"]._build_alerts_envelope_array(conn)
    finally:
        conn.close()
    assert [(row["threshold"], row["alerted_at"]) for row in wire] == [
        (50, "2026-08-10T13:58:00.900000Z")]
    assert [(row["axis"], row["threshold"]) for row in envelope] == [
        ("codex_budget", 50), ("budget", 75)]  # #878: one of each provider
    assert [(row["axis"], row["threshold"]) for row in full] == [
        ("codex_budget", 50), ("codex_budget", 90), ("budget", 75)]


def test_the_sql_order_key_agrees_with_the_python_order_key():
    """#869 F14. The fixed-width order key sorts every spelling by instant."""
    import sqlite3

    values = [
        "2026-08-10T13:58:00Z",
        "2026-08-10T13:58:00+00:00",
        "2026-08-10T13:58:00.5Z",
        "2026-08-10T13:58:00.500000Z",
        "2026-08-10T13:58:00.123456+00:00",
        "2026-08-10T15:58:00.250000+02:00",
        "2026-08-10T08:13:00.000001+05:45",
        "2026-08-10T08:58:00.999999-05:00",
        # SQLite before 3.46 rounds a fraction to the millisecond, which once
        # carried these into the next second, minute and year.
        "2026-08-10T13:58:59.9996Z",
        "2026-12-31T23:59:59.999600Z",
    ]
    conn = sqlite3.connect(":memory:")
    try:
        for value in values:
            (sql_key,) = conn.execute(
                f"SELECT {sources.alerted_at_order_key_sql('?1')}", (value,),
            ).fetchone()
            assert sql_key == sources.alerted_at_order_key(value), value
            (sql_canonical,) = conn.execute(
                f"SELECT {sources.canonical_alerted_at_sql('?1')}", (value,),
            ).fetchone()
            assert sql_canonical == sources.canonical_alerted_at(value), value
        # A value Python cannot parse must yield NULL in SQL, so it sorts last
        # under DESC and never wins a LIMIT's membership.
        for value in (
            "2026-08-10T13:58:00.abcZ",
            "2026-08-10T13:58:00.5x5Z",
            "2026-08-10T13:58:00.5 Z",
            "garbage",
        ):
            with pytest.raises(ValueError):
                sources.alerted_at_order_key(value)
            for build in (
                sources.alerted_at_order_key_sql,
                sources.canonical_alerted_at_sql,
            ):
                (sql_value,) = conn.execute(
                    f"SELECT {build('?1')}", (value,),
                ).fetchone()
                assert sql_value is None, (build.__name__, value, sql_value)
    finally:
        conn.close()
    ordered = sorted(values, key=sources.alerted_at_order_key)
    instants = [
        sources.dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        for value in ordered
    ]
    assert instants == sorted(instants)


def test_the_sql_ordering_expression_agrees_with_the_python_helper():
    """§2.3's assumption, pinned over the committed estate.

    SQL decides every truncation and `canonical_alerted_at` decides every
    composition. A spelling the two disagree on would truncate one set of rows
    and order another, silently. This is where a future writer emitting a
    spelling only one of them understands surfaces.
    """
    import glob
    import json
    import pathlib
    import sqlite3

    values: set[str] = set()

    def _collect(node):
        if isinstance(node, dict):
            for key, item in node.items():
                if key == "alerted_at" and isinstance(item, str) and item:
                    values.add(item)
                _collect(item)
        elif isinstance(node, list):
            for item in node:
                _collect(item)

    root = pathlib.Path(__file__).resolve().parent
    for path in sorted(glob.glob(str(root / "fixtures/dashboard/*/golden-data.json"))):
        with open(path, encoding="utf-8") as handle:
            _collect(json.load(handle))
    assert values, "no alerted_at values in the dashboard goldens to check"

    # The goldens hold eight `Z` spellings and one `+02:00`. They do NOT hold a
    # `+00:00`, which is exactly what `_utc_iso` emits, so a scan of the estate
    # alone leaves one of the two real production spellings unchecked. These are
    # named rather than left to a future fixture to cover by accident.
    values.update({
        "2026-08-10T13:58:00+00:00",
        "2026-08-10T13:58:00Z",
        "2026-08-10T15:58:00+02:00",
        "2026-08-10T08:13:00+05:45",
    })

    conn = sqlite3.connect(":memory:")
    try:
        for value in sorted(values):
            (sql_canonical,) = conn.execute(
                f"SELECT {sources.canonical_alerted_at_sql('?1')}", (value,),
            ).fetchone()
            assert sql_canonical == sources.canonical_alerted_at(value), value
    finally:
        conn.close()


# ── Task 4: schema version, state identity, Claude alert mutation ─────────

CLAUDE_ROWS = (
    {"source": "claude", "id": "c1", "alerted_at": "2026-08-10T13:59:00Z"},
    {"source": "claude", "id": "c2", "alerted_at": "2026-08-10T13:57:00Z"},
)
CLAUDE_ROWS_NEWER = (
    {"source": "claude", "id": "c1", "alerted_at": "2026-08-10T13:59:00Z"},
    {"source": "claude", "id": "c2", "alerted_at": "2026-08-10T13:55:00Z"},
)
CODEX_ROWS = (
    {"source": "codex", "key": "x1", "alerted_at": "2026-08-10T13:58:00Z",
     "created_at": "2026-08-10T13:58:00Z"},
    {"source": "codex", "key": "x2", "alerted_at": "2026-08-10T13:56:00Z",
     "created_at": "2026-08-10T13:56:00Z"},
)


def _all_state(claude_rows, codex_rows):
    return sources.compose_all_state(
        _state("claude", claude_rows), _state("codex", codex_rows),
    )


def test_reordering_the_alert_union_moves_the_all_data_version():
    """§2.9. The version material omitted alerts entirely, so two materially
    different unions shared one `data_version`."""
    a = _all_state(CLAUDE_ROWS, CODEX_ROWS)
    b = _all_state(CLAUDE_ROWS_NEWER, CODEX_ROWS)
    assert a.data_version != b.data_version


def test_shifting_every_instant_moves_the_version_though_the_order_does_not():
    """The case above changes the union's ORDER as well as its instants, so a
    version material hashing only `(source, id)` in list order would still pass
    it. Here every row moves by the same hour, the order is identical, and only
    the instants differ — which is what pins the instant into the material."""
    def shift(rows):
        return tuple(
            dict(row, alerted_at=row["alerted_at"].replace("T13:", "T14:"))
            for row in rows
        )

    a = _all_state(CLAUDE_ROWS, CODEX_ROWS)
    b = _all_state(shift(CLAUDE_ROWS), shift(CODEX_ROWS))

    def order(state):
        return [row.get("id") or row.get("key") for row in state.data["alerts"]["rows"]]

    assert order(a) == order(b) == ["c1", "x1", "c2", "x2"]
    assert a.data_version != b.data_version


def test_the_all_state_publishes_the_union_it_hashed():
    a = _all_state(CLAUDE_ROWS, CODEX_ROWS)
    assert [row.get("id") or row.get("key") for row in a.data["alerts"]["rows"]] == [
        "c1", "x1", "c2", "x2",
    ]


def test_a_claude_alert_mutation_advances_the_dispatch_signature(
    ns, monkeypatch, tmp_path,
):
    """§2.9. `codex_stats_digest` covers the Codex alert tables; nothing
    covered Claude's, so a fired Claude alert could leave the idle path
    short-circuiting on a retained prior bundle."""
    import _lib_snapshot_cache as sc

    stats = ns["open_db"]()
    cache = ns["open_cache_db"]()
    try:
        before = sc.compute_signature(
            cache, stats, generation=0,
            claude_stats_digest=sources.claude_stats_digest(stats),
        )
        _seed_budget_alert(
            stats, vendor="claude", threshold=90,
            period_start_at="2026-08-03T00:00:00Z",
            crossed_at="2026-08-10T13:40:00Z",
            alerted_at="2026-08-10T13:59:00Z",
        )
        stats.commit()
        after = sc.compute_signature(
            cache, stats, generation=0,
            claude_stats_digest=sources.claude_stats_digest(stats),
        )
    finally:
        cache.close()
        stats.close()
    assert before != after


def test_arming_an_existing_claude_alert_advances_the_signature_too(ns):
    """Arming is an in-place UPDATE that adds no row anywhere."""
    import _lib_snapshot_cache as sc

    stats = ns["open_db"]()
    cache = ns["open_cache_db"]()
    try:
        _seed_budget_alert(
            stats, vendor="claude", threshold=90,
            period_start_at="2026-08-03T00:00:00Z",
            crossed_at="2026-08-10T13:40:00Z",
            alerted_at=None,
        )
        stats.commit()
        before = sc.compute_signature(
            cache, stats, generation=0,
            claude_stats_digest=sources.claude_stats_digest(stats),
        )
        stats.execute(
            "UPDATE budget_milestones SET alerted_at = '2026-08-10T13:59:00Z' "
            "WHERE vendor = 'claude'"
        )
        stats.commit()
        after = sc.compute_signature(
            cache, stats, generation=0,
            claude_stats_digest=sources.claude_stats_digest(stats),
        )
    finally:
        cache.close()
        stats.close()
    assert before != after


# ── Task 5: the both-provider alert fixture ───────────────────────────────

def test_the_committed_golden_lists_both_providers_alerts_in_firing_order():
    """§5.3. The interleave means any source-grouped ordering fails here."""
    import json
    import pathlib

    golden = json.loads(
        (pathlib.Path(__file__).resolve().parent / "fixtures" / "dashboard"
         / "all-combined" / "golden-data.json").read_text()
    )
    rows = golden["sources"]["all"]["data"]["alerts"]["rows"]
    assert [(row["source"], row["axis"], row["threshold"]) for row in rows] == [
        ("claude", "budget", 50),        # 13:59Z
        ("codex", "codex_budget", 60),   # 15:58+02:00 IS 13:58Z
        ("claude", "budget", 75),        # 13:57Z
        ("codex", "codex_budget", 80),   # 13:56Z
    ]
    # The published instants are canonical, and they are the FIRING instants —
    # the crossings are a different permutation, so a regression to sorting on
    # `crossed_at` would reorder these.
    assert [row["alerted_at"] for row in rows] == [
        "2026-04-16T13:59:00Z", "2026-04-16T13:58:00Z",
        "2026-04-16T13:57:00Z", "2026-04-16T13:56:00Z",
    ]


# ── #575: an alert time that cannot be read ───────────────────────────────

#: Every stored alert: table, provider, the words of its diagnostic, and the
#: columns that say whose it is.
_ALERT_KINDS = [
    ("percent_milestones", "claude", "Claude weekly", {}),
    ("five_hour_milestones", "claude", "Claude 5-hour", {}),
    ("budget_milestones", "claude", "Claude budget", {"vendor": "claude"}),
    ("budget_milestones", "codex", "Codex budget", {"vendor": "codex"}),
    ("budget_milestones", "antigravity", "Antigravity budget", {"vendor": "antigravity"}),
    ("projected_milestones", "claude", "Claude projected", {"metric": "weekly_pct"}),
    ("projected_milestones", "codex", "Codex projected", {"metric": "codex_budget_usd"}),
    ("project_budget_milestones", "claude", "Claude project budget", {}),
    ("quota_threshold_events", "codex", "Codex quota", {"source": "codex"}),
    ("quota_threshold_events", "antigravity", "Antigravity quota",
     {"source": "antigravity"}),
]
_CROSSED = "2026-12-30T00:00:00Z"
_ALERT_COLUMNS = {
    "percent_milestones": {
        "captured_at_utc": _CROSSED, "week_end_date": "2027-01-03",
        "percent_threshold": 50, "cumulative_cost_usd": 1.0, "usage_snapshot_id": 1,
        "cost_snapshot_id": 1},
    "five_hour_milestones": {
        "block_id": 1, "percent_threshold": 50, "captured_at_utc": _CROSSED,
        "usage_snapshot_id": 1},
    "budget_milestones": {
        "period": "calendar-month", "threshold": 50, "budget_usd": 100.0,
        "spent_usd": 50.0, "consumption_pct": 50.0, "crossed_at_utc": _CROSSED},
    "projected_milestones": {
        "period": "calendar-month", "threshold": 50, "projected_value": 104.0,
        "denominator": 100.0, "crossed_at_utc": _CROSSED},
    "project_budget_milestones": {
        "project_key": "/p", "threshold": 50, "budget_usd": 100.0, "spent_usd": 50.0,
        "consumption_pct": 50.0, "crossed_at_utc": _CROSSED},
    "quota_threshold_events": {
        "source_root_key": "root", "logical_limit_key": "limit", "observed_slot": "slot",
        "window_minutes": 300, "threshold": 50, "qualifying_kind": "actual",
        "severity": "warn", "created_at_utc": _CROSSED, "disposition": "alerted"},
}
_ALERT_PERIOD = {  # the column that keeps two rows of one kind apart
    "percent_milestones": "week_start_date", "five_hour_milestones": "five_hour_window_key",
    "budget_milestones": "period_start_at", "projected_milestones": "week_start_at",
    "project_budget_milestones": "week_start_at",
    "quota_threshold_events": "resets_at_utc"}


def _plant_alert(conn, table, owner, number, alerted_at) -> int:
    period = number if table == "five_hour_milestones" else (
        f"2026-{number // 28 + 1:02d}-{number % 28 + 1:02d}")
    values = {**_ALERT_COLUMNS[table], **owner, _ALERT_PERIOD[table]: period,
              "alerted_at": alerted_at}
    return conn.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES "
        f"({', '.join('?' * len(values))})", tuple(values.values())).lastrowid


def _every_alert_list(ns, monkeypatch, conn, limit):
    import _cctally_dashboard_antigravity as antigravity
    import _cctally_dashboard_sources as ds
    with monkeypatch.context() as patch:
        patch.setattr(ds, "SOURCE_HISTORY_LIMIT", limit)
        return (ns["_cctally_dashboard"]._build_alerts_envelope_array(conn, limit=limit),
                ds._alerts_wire(conn),
                antigravity.antigravity_alert_rows(conn, limit=limit))


@pytest.mark.parametrize("bad", [
    "not-a-time", "2026-12-31T10:00:00", "2026-02-30T00:00:00Z",
    "2026-12-31T10:00:00+05"])
def test_an_unreadable_alert_time_is_named_and_never_ranked(ns, monkeypatch, bad):
    """#575. Detects an alert that vanishes without a word because its stored
    time cannot be read, one that takes the place of a readable alert in a
    full list, and a list that is empty because of one such row."""
    conn = ns["open_db"]()
    try:
        number = 0
        for table, _provider, _label, owner in _ALERT_KINDS:
            for alerted in ("2026-12-29T10:00:00Z", "2026-12-29T12:00:00+02:00",
                            "2026-12-29T10:00:00.250000+00:00", "2026-12-29T09:00:00Z"):
                number += 1
                _plant_alert(conn, table, owner, number, alerted)
        assert sources.unreadable_alert_times(conn) == ()
        lists = {limit: _every_alert_list(ns, monkeypatch, conn, limit)
                 for limit in (2, 500)}
        # the shared list keeps two of Claude and two of Codex (#878)
        assert [len(rows) for rows in lists[2]] == [4, 2, 2]
        assert [len(rows) for rows in lists[500]] == [28, 12, 8]

        expected = set()
        planted = []
        for table, provider, label, owner in _ALERT_KINDS:
            number += 1
            row_id = _plant_alert(conn, table, owner, number, bad)
            planted.append((table, row_id))
            expected.add((provider, table, row_id, "alerted_at", label))
        found = sources.unreadable_alert_times(conn)
        # one each, a Codex row that two lists read included
        assert len(found) == len(_ALERT_KINDS)
        assert {(f.provider, f.table, f.row_id, f.column, f.label) for f in found} == expected
        for limit, before in lists.items():
            assert _every_alert_list(ns, monkeypatch, conn, limit) == before, limit

        for table, row_id in planted:
            conn.execute(f"UPDATE {table} SET alerted_at = '2026-12-31T10:00:00Z' "
                         "WHERE id = ?", (row_id,))
        assert sources.unreadable_alert_times(conn) == ()
        after = _every_alert_list(ns, monkeypatch, conn, 500)
        assert [len(rows) for rows in after] == [35, 15, 10]
    finally:
        conn.close()


_PROVIDER_ALERTS = {  # where each provider's alerts of the two shared tables are kept
    "claude": {"budget": ("budget_milestones", ({"vendor": "claude"},)),
               "projected": ("projected_milestones",
                             ({"metric": "weekly_pct"}, {"metric": "budget_usd"}))},
    "codex": {"budget": ("budget_milestones", ({"vendor": "codex"},)),
              "projected": ("projected_milestones", ({"metric": "codex_budget_usd"},))},
}


@pytest.mark.parametrize("kinds", [("budget",), ("projected",), ("budget", "projected")])
@pytest.mark.parametrize("flood,other", [("codex", "claude"), ("claude", "codex")])
def test_newer_alerts_of_one_provider_hide_none_of_the_other(ns, flood, other, kinds):
    """#878. Detects a provider whose own newest 100 alerts are missing from
    Recent Alerts because more than 100 newer ones of the other arrived,
    projected alerts included, and a list that is no longer newest first."""
    import datetime as dt

    import _cctally_tui as tui

    planted = {}
    conn = ns["open_db"]()
    try:
        number = 0
        for provider, count, day in ((other, 105, 1), (flood, 120, 2)):
            first = dt.datetime(2026, 12, day, tzinfo=dt.timezone.utc)
            planted[provider] = []
            for index in range(count):
                table, owners = _PROVIDER_ALERTS[provider][kinds[index % len(kinds)]]
                fired = (first + dt.timedelta(seconds=index)).isoformat()
                _plant_alert(conn, table, owners[index // 2 % len(owners)], number, fired)
                planted[provider].append(fired)
                number += 1
        conn.commit()
        rows = ns["_cctally_dashboard"]._build_alerts_envelope_array(conn)
    finally:
        conn.close()
    kept = {provider: times[::-1][:100] for provider, times in planted.items()}
    assert [row["alerted_at"] for row in rows] == kept[flood] + kept[other]
    # what the Claude view shows is filtered out of that list afterwards
    shown = tui._tui_project_claude_source_data({"alerts": rows})["alerts"]["rows"]
    assert [row["alerted_at"] for row in shown] == kept["claude"]


@pytest.mark.parametrize("first,second", [
    ("weekly_pct", "codex_budget_usd"), ("codex_budget_usd", "weekly_pct")])
def test_projected_alerts_of_one_instant_keep_their_stored_order(ns, first, second):
    """#878. Detects equal-time projected alerts that change places, or a
    full list that keeps a later one of them instead of an earlier one. The
    later weeks are stored first, so the order of an index does not pass."""
    conn = ns["open_db"]()
    try:
        for number in (3, 2, 1):
            for metric in (first, second):
                _plant_alert(conn, "projected_milestones", {"metric": metric}, number,
                             "2026-12-29T10:00:00.123456Z")
        conn.commit()
        build = ns["_cctally_dashboard"]._build_alerts_envelope_array
        found = {limit: [(row["metric"], row["context"]["week_start_at"])
                         for row in build(conn, limit=limit)] for limit in (2, 100)}
    finally:
        conn.close()
    stored = [(metric, f"2026-01-{number + 1:02d}")
              for number in (3, 2, 1) for metric in (first, second)]
    assert found == {2: stored[:4], 100: stored}


def test_the_page_names_an_unreadable_alert_until_it_is_repaired(ns, monkeypatch):
    """#575. Detects a diagnostic that never reaches the page, that hides a
    real sync failure or is taken for one, and one that stays after the row
    was repaired although nothing else changed."""
    import dataclasses
    import datetime as dt

    import _lib_snapshot_cache as sc

    for name in ("dispatch", "group_a", "session_cache"):
        getattr(sc, f"reset_{name}_state")()
    sc.reset_doctor_memo()
    now = dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.timezone.utc)

    def build(seconds):
        return ns["_tui_build_snapshot"](
            now_utc=now + dt.timedelta(seconds=seconds), skip_sync=True,
            precompute_envelope=True, runtime_bind="127.0.0.1")

    def failure(snap):
        return ns["snapshot_to_envelope"](snap, now_utc=now)["sync_failure"]

    conn = ns["open_db"]()
    try:
        # no list and no change signal of the page reads an orphaned row
        first = _plant_alert(conn, "quota_threshold_events", {
            "source": "antigravity", "orphaned_at": _CROSSED}, 1, "not-a-time")
        conn.commit()
        snap = build(0)
        assert snap.last_sync_error is None and snap.sync_failures == ()
        assert failure(snap) == {
            "kind": "alert_time_unreadable",
            "label": "⚠ alert time unreadable",
            "detail": (f"Antigravity quota alert, row {first}: alerted_at cannot be "
                       "read. The alert is not listed."),
            "action": None}
        second = _plant_alert(conn, "budget_milestones", {"vendor": "claude"}, 2,
                              "2026-12-31T10:00:00")
        conn.commit()
        snap = build(5)
        assert failure(snap)["detail"] == (
            f"Claude budget alert, row {second}: alerted_at cannot be read. "
            "The alert is not listed. 1 more.")
        assert failure(dataclasses.replace(
            snap, last_sync_error="disk I/O error"))["kind"] != "alert_time_unreadable"
        conn.execute("UPDATE budget_milestones SET alerted_at = '2026-12-31T10:00:00Z'")
        conn.commit()
        assert failure(build(10))["detail"].startswith("Antigravity quota alert")
        conn.execute("UPDATE quota_threshold_events SET alerted_at = '2026-12-31T10:00:00Z'")
        conn.commit()
        assert failure(build(15)) is None
    finally:
        conn.close()
