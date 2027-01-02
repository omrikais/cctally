"""#901 W1/W3a (spec §5.1, T1, G2): the loader reads the maintained summary,
streams its general populations, and no population changes.

Every equivalence assertion compares the summary path with the window path on
the same store. The window path is reached by reporting the summary as not
ready, which is exactly what a store without migration 047's objects does. The
plan assertions run the real loader under ``capture_sql_plans()``.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3

import pytest

import _sql_plan_guard as guard
from conftest import load_script, redirect_paths

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 7, 20, 12, tzinfo=UTC)
WEEK_RESET = NOW + dt.timedelta(days=3)
FIVE_HOUR_RESET = NOW + dt.timedelta(hours=2)
ROOT_LIVE = "a" * 32
ROOT_ANCIENT = "b" * 32
ROOT_RETIRED = "c" * 32
ACCOUNT_A = "1" * 32
ACCOUNT_B = "2" * 32
MIGRATION = "047_spill_free_read_paths"
LOADER_ROW_SITES = {
    "_cctally_quota._iter_shard_rows",
    "_cctally_quota._iter_recent_branch_rows",
    "_cctally_quota._codex_quota_latest_rows",
    "_cctally_quota._codex_quota_window_head_rows",
    "_cctally_quota.load_codex_quota_observations",
}


def _iso(value: dt.datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _observation(cache, *, root, limit, captured, resets, percent, line_offset,
                 window_minutes=10080, slot="primary", account_key=None,
                 observed_model=None, limit_name=None, canonical=None,
                 verb="INSERT", limit_id="codex", path=None):
    if root != ROOT_RETIRED:
        cache.execute(
            "INSERT OR IGNORE INTO codex_source_roots (source_root_key,"
            " canonical_root_path, first_seen_utc, last_seen_utc)"
            " VALUES (?,?,?,?)",
            (root, f"/synthetic/codex/{root[:4]}", captured, captured))
    cache.execute(
        f"{verb} INTO quota_window_snapshots (source, source_root_key,"
        " source_path, line_offset, captured_at_utc, observed_slot,"
        " logical_limit_key, limit_id, limit_name, window_minutes,"
        " used_percent, resets_at_utc, account_key, observed_model,"
        " canonical_resets_at_utc)"
        " VALUES ('codex', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (root, path or f"/synthetic/codex/{root[:4]}/rollout.jsonl",
         line_offset, captured, slot, limit, limit_id, limit_name,
         window_minutes, percent, resets, account_key, observed_model,
         canonical))


def _seed(cache, *, account_order=(ACCOUNT_A, ACCOUNT_B)):
    offset = 0

    def add(**kwargs):
        nonlocal offset
        offset += 1
        _observation(cache, line_offset=offset, **kwargs)

    for day in range(4):  # an identity whose whole history is a year old
        add(root=ROOT_ANCIENT, limit="weekly",
            captured=_iso(NOW - dt.timedelta(days=400 - day)),
            resets=_iso(NOW - dt.timedelta(days=393 - day)), percent=10.0 + day)
    for day in range(3):  # a root no longer in codex_source_roots
        add(root=ROOT_RETIRED, limit="weekly",
            captured=_iso(NOW - dt.timedelta(days=90 - day)),
            resets=_iso(NOW - dt.timedelta(days=83 - day)), percent=40.0 + day)
    for minute in range(6):
        add(root=ROOT_LIVE, limit="weekly",
            captured=_iso(NOW - dt.timedelta(minutes=30 - minute)),
            resets=_iso(WEEK_RESET), percent=50.0 + minute)
    tie = NOW - dt.timedelta(minutes=25)
    add(root=ROOT_LIVE, limit="weekly",
        captured=_iso(tie).replace("Z", ".400000Z"),
        resets=_iso(WEEK_RESET), percent=55.5)
    add(root=ROOT_LIVE, limit="weekly",
        captured=_iso(tie).replace("Z", "+00:00"),
        resets=_iso(WEEK_RESET), percent=55.7)
    for account in account_order:  # two accounts on one physical window
        for minute in range(3):
            add(root=ROOT_LIVE, limit="weekly",
                captured=_iso(NOW - dt.timedelta(minutes=20 - minute)),
                resets=_iso(WEEK_RESET), percent=51.0 + minute,
                account_key=account)
    for model, name in ((None, None), ("", None),
                        ("gpt-5.3-codex-spark", "GPT-5.3-Codex-Spark")):
        add(root=ROOT_LIVE, limit="weekly", slot="secondary",
            captured=_iso(NOW - dt.timedelta(minutes=10)),
            resets=_iso(WEEK_RESET), percent=30.0, observed_model=model,
            limit_name=name)
    for minute in range(4):
        add(root=ROOT_LIVE, limit="five_hour", window_minutes=300,
            captured=_iso(NOW - dt.timedelta(minutes=8 - minute)),
            resets=_iso(FIVE_HOUR_RESET), percent=20.0 + minute,
            account_key="" if minute % 2 else None)
    add(root=ROOT_LIVE, limit="weekly", slot=" ", captured=_iso(NOW),
        resets=_iso(WEEK_RESET), percent=99.0)  # refused: blank slot
    cache.commit()


@pytest.fixture
def store(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    try:
        _seed(cache)
    finally:
        cache.close()
    return ns


def _both_paths(quota, monkeypatch, **kwargs):
    summary = quota.load_codex_quota_observations(
        latest_per_identity=True, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(quota, "_codex_quota_latest_summary_ready",
                      lambda _objects: False)
        window = quota.load_codex_quota_observations(
            latest_per_identity=True, **kwargs)
    return summary, window


def _rebuild(cache):
    import _cctally_cache

    _cctally_cache._clear_codex_derived_rows(cache)
    # The rebuild's recovery completes before anything reads (#973 A2-4: a
    # held obligation withholds every quota read).
    _cctally_cache.clear_codex_quota_obligation(cache)
    cache.commit()
    _seed(cache)


SCENARIOS = {
    "base": None,
    "rebuild": _rebuild,
}


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_latest_population_is_identical_on_both_read_paths(
    store, monkeypatch, scenario,
):
    import _cctally_core
    import _cctally_quota as quota

    mutate = SCENARIOS[scenario]
    if mutate is not None:
        cache = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
        try:
            mutate(cache)
            cache.commit()
        finally:
            cache.close()
    summary, window = _both_paths(quota, monkeypatch)
    assert summary == window
    assert summary, "non-vacuity: the store holds latest observations"
    rooted = _both_paths(
        quota, monkeypatch, source_root_keys={ROOT_LIVE, ROOT_RETIRED})
    assert rooted[0] == rooted[1]
    assert {o.identity.source_root_key for o in rooted[0]} == {
        ROOT_LIVE, ROOT_RETIRED}


def test_two_accounts_read_identically_in_either_insertion_order(
    monkeypatch, tmp_path,
):
    observed = []
    for order in ((ACCOUNT_A, ACCOUNT_B), (ACCOUNT_B, ACCOUNT_A)):
        ns = load_script()
        redirect_paths(ns, monkeypatch, tmp_path / order[0][:1])
        import _cctally_quota as quota

        cache = ns["open_cache_db"]()
        try:
            _seed(cache, account_order=order)
        finally:
            cache.close()
        summary, window = _both_paths(quota, monkeypatch)
        assert summary == window
        observed.append({
            (o.identity, o.captured_at, o.used_percent) for o in summary})
    assert observed[0] == observed[1]


def test_reupgrade_after_an_older_binary_trim_reads_identically(
    store, monkeypatch,
):
    import _cctally_core
    import _cctally_quota as quota

    raw = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        raw.execute("DELETE FROM schema_migrations WHERE name=?", (MIGRATION,))
        raw.execute("PRAGMA user_version=46")
        _observation(raw, root=ROOT_LIVE, limit="weekly",
                     captured=_iso(NOW - dt.timedelta(minutes=1)),
                     resets=_iso(WEEK_RESET), percent=88.0, line_offset=900)
        raw.commit()
    finally:
        raw.close()
    store["open_cache_db"]().close()
    summary, window = _both_paths(quota, monkeypatch)
    assert summary == window
    assert any(o.used_percent == 88.0 for o in summary)


def test_doctor_quota_output_is_identical_on_both_read_paths(
    store, monkeypatch,
):
    import _cctally_doctor
    import _cctally_quota as quota
    import _lib_doctor

    def gather():
        monkeypatch.setattr(_cctally_doctor, "_QUOTA_OBSERVATION_MEMO", {})
        state = _cctally_doctor.doctor_gather_state(now_utc=NOW)
        check = _lib_doctor._check_data_codex_quota(state)
        return (state.codex_quota_windows,
                (check.severity, check.summary, check.details))

    summary_path = gather()
    with monkeypatch.context() as patch:
        patch.setattr(quota, "_codex_quota_latest_summary_ready",
                      lambda _objects: False)
        window_path = gather()
    assert summary_path == window_path
    assert summary_path[0], "non-vacuity: the probe reported windows"


def _loader_statements(**kwargs):
    import _cctally_core
    import _cctally_quota as quota

    with guard.capture_sql_plans() as recorder:
        conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
        try:
            tuple(quota.load_codex_quota_observations(cache_conn=conn, **kwargs))
        finally:
            conn.close()
    return [statement for statement in recorder.statements
            if "quota_window_snapshots" in statement.sql
            and statement.call_sites[0] in LOADER_ROW_SITES]


def _has_temp(statement) -> bool:
    return any(marker in detail for detail in statement.plan
               for marker in guard.TEMP_MARKERS)


def test_the_latest_read_scans_the_summary_and_seeks_the_partition_index(store):
    statements = _loader_statements(latest_per_identity=True)
    assert len(statements) == 1, [s.sql for s in statements]
    (statement,) = statements
    assert ("FROM codex_quota_partition_latest AS s CROSS JOIN "
            "quota_window_snapshots AS q") in statement.sql
    assert statement.plan[0] == "SCAN s", statement.plan
    assert statement.plan[1].startswith(
        "SEARCH q USING INDEX idx_qws_partition_capture (source=? AND <expr>=?"
    ), statement.plan
    assert not _has_temp(statement), statement.plan


GENERAL_LOADS = {
    "all-roots": {},
    "canonical-reset-range": {
        "source_root_keys": {ROOT_LIVE, ROOT_ANCIENT, ROOT_RETIRED},
        "canonical_resets_between": (NOW - dt.timedelta(days=7),
                                     NOW + dt.timedelta(days=7)),
    },
}


@pytest.mark.parametrize("label", sorted(GENERAL_LOADS))
def test_general_loads_stream_through_the_load_order_index(store, label):
    statements = _loader_statements(**GENERAL_LOADS[label])
    assert len(statements) == 1, [s.sql for s in statements]
    (statement,) = statements
    assert any("USING INDEX idx_qws_codex_load_order" in detail
               for detail in statement.plan), statement.plan
    assert not _has_temp(statement), statement.plan


def test_group_shards_stream_from_the_physical_group_index(store):
    """Q11 (901-PA-001 a): the shard seeks all five group members and reads
    them in the loader's order straight off the extended index. Before it, the
    shard sorted the group's whole history ("USE TEMP B-TREE FOR LAST 4 TERMS
    OF ORDER BY"), which one window group does not bound."""
    group = (ROOT_LIVE, "weekly", "primary", 10080, _iso(WEEK_RESET))
    statements = _loader_statements(physical_groups=[group])
    assert len(statements) == 1, [s.sql for s in statements]
    (statement,) = statements
    assert statement.plan[0].startswith(
        "SEARCH quota_window_snapshots USING INDEX idx_qws_physical_group "
        "(source_root_key=? AND logical_limit_key=? AND observed_slot=? AND "
        "window_minutes=? AND <expr>=?)"), statement.plan
    assert not _has_temp(statement), statement.plan
    unexplained, _stale = guard.classify(
        statements, allowlist=guard.ALLOWLIST, pending=())
    assert unexplained == [], guard.format_findings(unexplained)


# ── Q11 G2: the extended group index changes no loaded population ───────────

#: The pre-#901-Q11 definition: five equality members, no order columns.
LEGACY_GROUP_INDEX = (
    "CREATE INDEX idx_qws_physical_group ON quota_window_snapshots("
    "source_root_key, logical_limit_key, observed_slot, window_minutes,"
    " unixepoch(COALESCE(canonical_resets_at_utc, resets_at_utc)))"
    " WHERE source='codex'")
GROUP_ORDER_COLUMNS = (
    "source_root_key", "logical_limit_key", "observed_slot", "window_minutes",
    None, "captured_at_utc", "resets_at_utc", "source_path", "line_offset")
GROUP_MIGRATION = "048_codex_quota_physical_group_order"


def _group_index_columns(conn):
    return tuple(
        row[2] for row in conn.execute(
            "PRAGMA index_xinfo(idx_qws_physical_group)") if row[5])


def _install_legacy_group_index(conn):
    conn.execute("DROP INDEX idx_qws_physical_group")
    conn.execute(LEGACY_GROUP_INDEX)
    conn.commit()


def _reset_spellings(cache):
    """One weekly group whose members spell the same reset three ways, plus a
    same-second capture tie inside it, so the group's order reaches every
    column the index now carries."""
    spellings = (_iso(WEEK_RESET), _iso(WEEK_RESET).replace("Z", "+00:00"),
                 _iso(WEEK_RESET).replace("Z", ".000000Z"))
    tie = _iso(NOW - dt.timedelta(minutes=3))
    for offset, (resets, captured) in enumerate((
            (spellings[1], tie), (spellings[2], tie),
            (spellings[0], tie.replace("Z", "+00:00")),
            (spellings[1], _iso(NOW - dt.timedelta(minutes=2))))):
        _observation(cache, root=ROOT_LIVE, limit="weekly",
                     captured=captured, resets=resets, percent=60.0 + offset,
                     line_offset=500 + offset,
                     account_key=(ACCOUNT_B, ACCOUNT_A)[offset % 2])
    _observation(cache, root=ROOT_LIVE, limit="weekly", captured=tie,
                 resets=_iso(WEEK_RESET - dt.timedelta(minutes=4)),
                 percent=61.5, line_offset=520,
                 canonical=spellings[1])  # canonical anchor joins the group
    cache.commit()


def _physical_groups(conn):
    """One entry per physical group (the reset in one spelling, so no group
    is loaded twice)."""
    return sorted(
        (str(root), str(limit), str(slot), int(minutes),
         dt.datetime.fromisoformat(str(reset)).replace(
             tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        for root, limit, slot, minutes, reset in conn.execute(
            "SELECT DISTINCT source_root_key, logical_limit_key,"
            " observed_slot, window_minutes,"
            " datetime(unixepoch(COALESCE(canonical_resets_at_utc,"
            " resets_at_utc)), 'unixepoch')"
            " FROM quota_window_snapshots WHERE source='codex'"
            " AND trim(coalesce(observed_slot, '')) <> ''"))


def _group_loads(quota, conn):
    """Every group alone, then every group in one multi-shard load."""
    groups = _physical_groups(conn)
    assert len(groups) >= 6, groups
    loads = [
        tuple(quota.load_codex_quota_observations(
            cache_conn=conn, physical_groups=[group]))
        for group in groups
    ]
    loads.append(tuple(quota.load_codex_quota_observations(
        cache_conn=conn, physical_groups=groups)))
    loads.append(tuple(quota.load_codex_quota_observations(
        cache_conn=conn, source_root_keys={ROOT_LIVE},
        physical_groups=groups)))
    return loads


def _old_and_new(quota, path):
    """The loader's results and projections on the extended index, then on
    the legacy one, over the same rows."""
    import _lib_quota

    conn = sqlite3.connect(path)
    try:
        assert _group_index_columns(conn) == GROUP_ORDER_COLUMNS
        new = _group_loads(quota, conn)
        _install_legacy_group_index(conn)
        old = _group_loads(quota, conn)
    finally:
        conn.close()
    assert any(len(load) > 1 for load in new), "non-vacuity: groups with rows"
    projections = [(_lib_quota.build_blocks(n), _lib_quota.build_blocks(o))
                   for n, o in zip(new, old)]
    return new, old, projections


def _assert_identical(quota, path):
    new, old, projections = _old_and_new(quota, path)
    assert new == old
    for new_blocks, old_blocks in projections:
        assert new_blocks == old_blocks


def _fresh(ns, path):
    """A store created at head by the current binary."""


def _upgrade(ns, path):
    """A 047-head store (legacy index, no 048 marker) opened by the current
    binary: migration 048 replaces the index."""
    raw = sqlite3.connect(path)
    try:
        _install_legacy_group_index(raw)
        raw.execute("DELETE FROM schema_migrations WHERE name=?",
                    (GROUP_MIGRATION,))
        raw.execute("PRAGMA user_version=47")
        raw.commit()
    finally:
        raw.close()
    ns["open_cache_db"]().close()


def _rebuild_rows(ns, path):
    """Every Codex row cleared and re-ingested under the extended index."""
    import _cctally_cache

    cache = ns["open_cache_db"]()
    try:
        _cctally_cache._clear_codex_derived_rows(cache)
        cache.commit()
        cache.execute("DELETE FROM quota_window_snapshots")
        cache.commit()
        _seed(cache, account_order=(ACCOUNT_B, ACCOUNT_A))
        _reset_spellings(cache)
    finally:
        cache.close()


def _reupgrade(ns, path):
    """Upgrade, then an older binary trims the marker and leaves the legacy
    index while rows keep arriving; the current binary converges again."""
    _upgrade(ns, path)
    raw = sqlite3.connect(path)
    try:
        _install_legacy_group_index(raw)
        raw.execute("DELETE FROM schema_migrations WHERE name=?",
                    (GROUP_MIGRATION,))
        raw.execute("PRAGMA user_version=47")
        _observation(raw, root=ROOT_LIVE, limit="weekly",
                     captured=_iso(NOW - dt.timedelta(minutes=1)),
                     resets=_iso(WEEK_RESET).replace("Z", "+00:00"),
                     percent=88.0, line_offset=900, account_key=ACCOUNT_A)
        raw.commit()
    finally:
        raw.close()
    ns["open_cache_db"]().close()


GROUP_INDEX_DELIVERIES = {
    "fresh-install": _fresh,
    "upgrade": _upgrade,
    "rebuild": _rebuild_rows,
    "re-upgrade": _reupgrade,
}


@pytest.mark.parametrize("delivery", sorted(GROUP_INDEX_DELIVERIES)[:1])
@pytest.mark.parametrize("account_order", [(ACCOUNT_A, ACCOUNT_B)])
def test_group_shard_loads_are_identical_on_the_legacy_and_extended_index(
    monkeypatch, tmp_path, delivery, account_order,
):
    import _cctally_core

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_quota as quota

    cache = ns["open_cache_db"]()
    try:
        _seed(cache, account_order=account_order)
        _reset_spellings(cache)
    finally:
        cache.close()
    path = _cctally_core.CACHE_DB_PATH
    GROUP_INDEX_DELIVERIES[delivery](ns, path)
    if delivery in ("upgrade", "re-upgrade"):
        conn = sqlite3.connect(path)
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE name=?",
                (GROUP_MIGRATION,)).fetchone()[0] == 1
        finally:
            conn.close()
    _assert_identical(quota, path)


def test_the_legacy_index_is_what_sorted_each_shard(store):
    """Non-vacuity of the parity above: on the legacy index the same shard
    builds the sorter the extended index removes."""
    import _cctally_core

    raw = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        _install_legacy_group_index(raw)
    finally:
        raw.close()
    group = (ROOT_LIVE, "weekly", "primary", 10080, _iso(WEEK_RESET))
    statements = _loader_statements(physical_groups=[group])
    assert len(statements) == 1
    # SQLite 3.45 words the same partial sorter "RIGHT PART OF ORDER BY".
    assert any(
        re.fullmatch(
            r"USE TEMP B-TREE FOR (LAST 4 TERMS|RIGHT PART) OF ORDER BY", row)
        for row in statements[0].plan), statements[0].plan


def test_the_bounded_recent_read_keeps_only_its_limit_sorter(store):
    """#862 Task B item 3: each branch seeks its migration-056 index, so none
    filters the whole history, and only the LIMIT's sorter remains."""
    statements = _loader_statements(
        source_root_keys={ROOT_LIVE},
        captured_at_or_after=NOW - dt.timedelta(days=40),
        active_at=NOW, max_rows=50)
    assert len(statements) == 3, [s.sql for s in statements]
    for statement, index in zip(statements, (
            "idx_qws_codex_reset_epoch", "idx_qws_codex_capture_epoch",
            "idx_qws_codex_reset_epoch")):
        assert statement.sql.endswith("LIMIT ?")
        assert statement.plan[0].startswith(
            f"SEARCH quota_window_snapshots USING INDEX {index} (<expr>"
        ), statement.plan
    # The closed-row branch walks its index in the read's own (capture, reset)
    # order and sorts only each tied run by the remaining terms, so the walk
    # stops at the cap.
    assert any(
        re.fullmatch(
            r"USE TEMP B-TREE FOR (LAST 3 TERMS|RIGHT PART) OF ORDER BY", row)
        for row in statements[1].plan), statements[1].plan
    unexplained, _stale = guard.classify(
        statements, allowlist=guard.ALLOWLIST, pending=())
    assert unexplained == [], guard.format_findings(unexplained)


def test_a_store_without_the_summary_falls_back_to_the_window_query(store):
    import _cctally_core
    import _cctally_quota as quota

    before = quota.load_codex_quota_observations(latest_per_identity=True)
    raw = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        raw.execute("DROP TRIGGER trg_qws_latest_upd")
        raw.commit()
    finally:
        raw.close()
    statements = _loader_statements(latest_per_identity=True)
    assert any("OVER (PARTITION BY" in s.sql for s in statements), (
        "non-vacuity: with a trigger missing the summary must not be trusted")
    assert quota.load_codex_quota_observations(
        latest_per_identity=True) == before


# ── #862 Task B item 3: the dashboard's bounded recent read ──────────────────
#
# `source.quota` reads the current roots' observations active at `now` or
# captured in the last 35 days, ordered active-first and capped at 1,000. That
# read used to filter and sort the whole retained Codex quota history on every
# tick; these tests hold its replacement to the single statement it replaced
# (reached by hiding the replacement's indexes) and its work to the rows the
# bounds admit.

RECENT_DAYS = 35


def _bounded_row(cache, *, root, path, offset, captured, resets,
                 limit="weekly", slot="primary", percent=10.0,
                 window_minutes=10080):
    cache.execute(
        "INSERT INTO quota_window_snapshots (source, source_root_key,"
        " source_path, line_offset, captured_at_utc, observed_slot,"
        " logical_limit_key, limit_id, window_minutes, used_percent,"
        " resets_at_utc) VALUES ('codex', ?, ?, ?, ?, ?, ?, 'codex', ?, ?, ?)",
        (root, path, offset, captured, slot, limit, window_minutes, percent,
         resets))


def _seed_bounded(cache, *, history=0, recent_closed=0):
    """Every boundary the bounded read's order and bounds have."""
    cutoff = NOW - dt.timedelta(days=RECENT_DAYS)
    offset = 10_000

    def add(**kwargs):
        nonlocal offset
        offset += 1
        kwargs.setdefault("root", ROOT_LIVE)
        kwargs.setdefault("path", "/synthetic/codex/bounded/a.jsonl")
        _bounded_row(cache, offset=offset, **kwargs)

    # Closed windows captured inside the 35 days, newest last.
    for day in range(1, 30, 3):
        captured = NOW - dt.timedelta(days=day)
        add(captured=_iso(captured), resets=_iso(captured + dt.timedelta(
            hours=1)), percent=float(day))
    # Still active although captured before the cutoff.
    add(captured=_iso(cutoff - dt.timedelta(days=3)),
        resets=_iso(NOW + dt.timedelta(days=1)), percent=61.0)
    # The two exact boundaries: captured AT the cutoff, reset AT `now`.
    add(captured=_iso(cutoff), resets=_iso(cutoff + dt.timedelta(hours=2)),
        percent=62.0)
    add(captured=_iso(NOW - dt.timedelta(days=2)), resets=_iso(NOW),
        percent=63.0)
    # Spellings unixepoch reads but text order does not.
    add(captured=_iso(NOW - dt.timedelta(days=4)).replace("Z", ".900000Z"),
        resets=_iso(NOW - dt.timedelta(days=3)).replace("Z", "+00:00"),
        percent=64.0)
    add(captured=(NOW - dt.timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S"),
        resets=_iso(NOW + dt.timedelta(hours=5)), percent=65.0)
    # An unreadable reset (its active-first key is NULL, so it sorts last)
    # and an unreadable capture on an active window.
    add(captured=_iso(NOW - dt.timedelta(days=1)), resets="not-a-time",
        percent=66.0)
    add(captured="not-a-time", resets=_iso(NOW + dt.timedelta(days=2)),
        percent=67.0)
    # One line carrying two limits with the same instants: tied on every
    # ordered column but the limit key.
    tie = NOW - dt.timedelta(days=6)
    for limit in ("weekly", "weekly-b"):
        _bounded_row(cache, root=ROOT_LIVE,
                     path="/synthetic/codex/bounded/b.jsonl", offset=1,
                     captured=_iso(tie),
                     resets=_iso(tie + dt.timedelta(hours=3)), limit=limit,
                     percent=68.0)
    # Same instants on two paths and two offsets.
    for path, line in (("/synthetic/codex/bounded/c.jsonl", 7),
                       ("/synthetic/codex/bounded/c.jsonl", 8),
                       ("/synthetic/codex/bounded/d.jsonl", 7)):
        _bounded_row(cache, root=ROOT_LIVE, path=path, offset=line,
                     captured=_iso(tie), resets=_iso(tie), percent=69.0)
    # A retired root's recent and active rows (filtered by the root bound).
    add(root=ROOT_RETIRED, captured=_iso(NOW - dt.timedelta(days=1)),
        resets=_iso(NOW + dt.timedelta(days=1)), percent=70.0)
    add(root=ROOT_RETIRED, captured=_iso(NOW - dt.timedelta(days=2)),
        resets=_iso(NOW - dt.timedelta(days=1)), percent=71.0)
    # A closed window captured in the week after NOW, newest first by line.
    # One window, as rollouts repeat it, so the rows are one raw partition: a
    # partition of its own per row would measure the supplement of #1222.
    for index in range(recent_closed):
        captured = NOW + dt.timedelta(days=7) - dt.timedelta(minutes=index)
        _bounded_row(cache, root=ROOT_LIVE,
                     path=f"/synthetic/codex/recent/{index % 89}.jsonl",
                     offset=index, captured=_iso(captured),
                     resets=_iso(NOW + dt.timedelta(days=7, minutes=30)),
                     percent=float(index % 100))
    # Retained history no bound admits: captured before the cutoff, reset
    # long past.
    for index in range(history):
        captured = cutoff - dt.timedelta(days=1, minutes=7 * index)
        _bounded_row(cache, root=ROOT_LIVE,
                     path=f"/synthetic/codex/history/{index % 97}.jsonl",
                     offset=index, captured=_iso(captured),
                     resets=_iso(captured + dt.timedelta(days=7)),
                     percent=float(index % 100))
    cache.commit()


@pytest.fixture
def bounded_store(monkeypatch, tmp_path):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["open_cache_db"]()
    try:
        _seed(cache)
        _seed_bounded(cache)
    finally:
        cache.close()
    return ns


def _bounded_kwargs(clock, max_rows, roots):
    return {
        "captured_at_or_after": clock - dt.timedelta(days=RECENT_DAYS),
        "active_at": clock, "max_rows": max_rows, "source_root_keys": roots,
    }


def test_the_bounded_recent_read_equals_the_single_statement_query(
        bounded_store, monkeypatch):
    """Detects: the dashboard quota card, its cycle and the account it
    attributes being computed from a different top-N population than the
    single ordered query defines (a wrong or missing window on the card), and
    (#888 S2 L4g) a selection deadline that changes the population it
    describes or differs between the two plans."""
    import _cctally_core
    import _cctally_quota as quota

    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    real_objects = quota._codex_quota_read_objects

    def single_statement(**kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(quota, "_codex_quota_read_objects", lambda c: (
                real_objects(c) - frozenset(quota._CODEX_QUOTA_RECENT_INDEXES)
                if hasattr(quota, "_CODEX_QUOTA_RECENT_INDEXES")
                else real_objects(c)))
            return quota.load_codex_quota_observations(
                cache_conn=conn, **kwargs)

    clocks = (NOW, FIVE_HOUR_RESET, WEEK_RESET, NOW - dt.timedelta(days=30),
              NOW + dt.timedelta(days=400))
    seen = set()
    deadlines = set()
    try:
        for clock in clocks:
            for max_rows in (1, 3, 8, 1000):
                for roots in ({ROOT_LIVE}, {ROOT_LIVE, ROOT_RETIRED}, None):
                    kwargs = _bounded_kwargs(clock, max_rows, roots)
                    got = quota.load_codex_quota_observations(
                        cache_conn=conn, **kwargs)
                    want = single_statement(**kwargs)
                    assert got == want, (clock, max_rows, roots)
                    indexed_deadline = quota.QuotaSelectionDeadline()
                    single_deadline = quota.QuotaSelectionDeadline()
                    assert quota.load_codex_quota_observations(
                        cache_conn=conn, selection_deadline=indexed_deadline,
                        **kwargs) == got, (clock, max_rows, roots)
                    assert single_statement(
                        selection_deadline=single_deadline, **kwargs) == want
                    assert indexed_deadline.at == single_deadline.at, (
                        clock, max_rows, roots)
                    if indexed_deadline.at is not None:
                        assert indexed_deadline.at > clock
                        deadlines.add(max_rows)
                    for observation in got:
                        seen.add((
                            observation.resets_at > clock,
                            observation.captured_at >= clock - dt.timedelta(
                                days=RECENT_DAYS)))
    finally:
        conn.close()
    # Non-vacuity: active rows, recent closed rows and an active row captured
    # before the cutoff were all selected somewhere.
    assert {(True, True), (False, True), (True, False)} <= seen, seen
    # Positive control: saturated and unsaturated reads both dated a change.
    assert {1, 1000} <= deadlines, deadlines


@pytest.mark.parametrize("with_deadline", [True],
                         ids=["selection_deadline"])
@pytest.mark.parametrize("shape", ["history"])
def test_the_bounded_recent_read_does_not_grow_with_retained_history(
        monkeypatch, tmp_path, shape, with_deadline):
    """Detects: the dashboard re-reading all retained Codex quota history on
    every tick (idle and full-tick CPU that grows with the store), and a
    closed-window walk that does not stop at its cap ("recent": thousands of
    closed rows inside the 35 days, five taken). With the #888 S2 selection
    deadline (L4g), it also detects an accumulator that adds history work."""
    clock, max_rows = (NOW, 1000) if shape == "history" else (
        NOW + dt.timedelta(days=10), 5)
    work = {}
    results = {}
    deadlines = {}
    for history in (20, 4_000):
        root = tmp_path / str(history)
        root.mkdir()
        ns = load_script()
        redirect_paths(ns, monkeypatch, root)
        import _cctally_core
        import _cctally_quota as quota
        cache = ns["open_cache_db"]()
        try:
            _seed(cache)
            _seed_bounded(cache, **{
                "history" if shape == "history" else "recent_closed": history})
        finally:
            cache.close()
        conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
        steps = [0]

        def tick():
            steps[0] += 1
            return 0
        try:
            kwargs = _bounded_kwargs(clock, max_rows, {ROOT_LIVE})
            plain = quota.load_codex_quota_observations(
                cache_conn=conn, **kwargs)
            accumulator = None
            if with_deadline:
                accumulator = quota.QuotaSelectionDeadline()
                kwargs["selection_deadline"] = accumulator
            conn.set_progress_handler(tick, 10)
            results[history] = quota.load_codex_quota_observations(
                cache_conn=conn, **kwargs)
            conn.set_progress_handler(None, 0)
            assert results[history] == plain
            deadlines[history] = None if accumulator is None else accumulator.at
        finally:
            conn.close()
        work[history] = steps[0]
    if shape == "history":
        assert results[20] == results[4_000]
    else:
        assert len(results[20]) == len(results[4_000]) == max_rows
    assert results[20], "non-vacuity: the read selected rows"
    if with_deadline:
        # Positive control: the deadline-enabled read dated a change, the same
        # one whatever history lies outside its bounds.
        assert deadlines[20] is not None and deadlines[20] > clock, deadlines
        assert deadlines[20] == deadlines[4_000], deadlines
    # Less than one VM instruction per extra retained row.
    assert (work[4_000] - work[20]) * 10 < 4_000 - 20, work


# ── #1222: the supplement of a saturated bounded recent read ─────────────────

HIDDEN_CAP = 5
#: VM instructions the supplement's statements may spend per added item.
#: Measured on the runner: 0, 0, 4 and 43. The last two leave half again as
#: much, rounded up, for another SQLite's code generation.
SUPPLEMENT_BOUNDS = {
    "older": 1, "future": 1, "not_admitted": 6, "admitted": 65}


def _hidden_window_store(monkeypatch, tmp_path, *, grow=None, count=0):
    """Account A's one eligible reading (27%) behind a cap that account B's
    newer rows fill, plus ``count`` more rows of the ``grow`` kind."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    captured = NOW - dt.timedelta(hours=3)

    def a_row(line, at, percent, **changed):
        _observation(cache, **{
            "root": ROOT_LIVE, "limit": "weekly", "captured": _iso(at),
            "resets": _iso(WEEK_RESET), "percent": percent,
            "line_offset": line, "account_key": ACCOUNT_A, **changed})

    cache = ns["open_cache_db"]()
    try:
        a_row(1, captured, 27.0)
        for index in range(HIDDEN_CAP):
            a_row(10 + index, NOW - dt.timedelta(seconds=1 + index), 60.0,
                  account_key=ACCOUNT_B)
        for index in range(count):
            line = 1_000 + index
            if grow == "older":
                a_row(line, captured - dt.timedelta(seconds=1 + index), 20.0)
            elif grow == "future":
                a_row(line, NOW + dt.timedelta(seconds=1 + index), 90.0)
            else:
                # One closed window of its own per row.
                at = NOW - dt.timedelta(
                    days=40 if grow == "not_admitted" else 10, minutes=index)
                a_row(line, at, 10.0,
                      resets=_iso(at + dt.timedelta(seconds=30)))
        cache.commit()
    finally:
        cache.close()


def _hidden_reading(read):
    return [(o.used_percent, o.supplement) for o in read
            if o.identity.account_key == ACCOUNT_A and o.captured_at <= NOW]


def test_1222_the_supplement_seeks_one_partition_at_a_time(
        monkeypatch, tmp_path):
    """Detects: the dashboard's saturated read scanning or sorting retained
    Codex history to find a hidden account's newest reading."""
    # A future row makes A's newest second unusable, so all three supplement
    # statements run.
    _hidden_window_store(monkeypatch, tmp_path, grow="future", count=1)
    import _cctally_quota as quota

    # The query plan shows bounds and sorters. Check the actual scan
    # directions and key widths on the same connection with the same bindings.
    ranges = {}
    real = quota._iter_shard_rows

    def explained(conn, shards):
        for sql, params in shards:
            if "idx_qws_partition_capture" in sql:
                ranges[guard.normalize_sql(sql)] = [
                    (row[1], row[5]) for row in conn.execute("EXPLAIN " + sql, params)
                    if row[1] in {"SeekLE", "IdxLT", "SeekGE", "IdxGT", "Next", "Prev"}]
            yield from real(conn, ((sql, params),))

    monkeypatch.setattr(quota, "_iter_shard_rows", explained)
    statements = [
        statement for statement in _loader_statements(
            selection_deadline=quota.QuotaSelectionDeadline(),
            **_bounded_kwargs(NOW, HIDDEN_CAP, {ROOT_LIVE}))
        if "_cctally_quota._codex_quota_witnesses" in statement.call_sites]
    assert len(statements) == 3, [s.sql for s in statements]
    witness, older, later = statements
    key = "source=? AND " + "<expr>=? AND " * 9
    assert len(witness.plan) == 2, witness.plan
    assert witness.plan[0].startswith("SEARCH s USING PRIMARY KEY ("), (
        witness.plan)
    assert witness.plan[1] == (
        "SEARCH q USING INDEX idx_qws_partition_capture "
        f"({key}<expr>=?)"), witness.plan
    assert older.plan == ((
        "SEARCH q USING INDEX idx_qws_partition_capture "
        f"({key}<expr>>? AND <expr><?)"),)
    assert later.plan == ((
        "SEARCH q USING INDEX idx_qws_partition_capture "
        f"({key}<expr>>?)"),)
    # Ten members (source + nine expressions) fix the partition. The
    # eleventh bounds capture on both ends of the backward walk, and at
    # the start of the forward walk, which stops at the partition's end.
    assert ranges[older.sql] == [("SeekLE", "11"), ("IdxLT", "11"), ("Prev", None)]
    assert ranges[later.sql] == [("SeekGE", "11"), ("IdxGT", "10"), ("Next", None)]


@pytest.mark.parametrize("grow", sorted(SUPPLEMENT_BOUNDS))
def test_1222_the_supplement_does_not_grow_with_retained_history(
        monkeypatch, tmp_path, grow):
    """Detects: a dashboard tick whose cost grows with the readings of a
    window, with windows outside the 35 days, or with captures ahead of the
    clock, once one account fills the cap."""
    import _cctally_core
    import _cctally_quota as quota

    work = {}
    for count in (20, 2_020):
        root = tmp_path / str(count)
        root.mkdir()
        _hidden_window_store(monkeypatch, root, grow=grow, count=count)
        steps = [0]

        def tick():
            steps[0] += 1
            return 0

        real = quota._codex_quota_witnesses

        def counted(conn, **kwargs):
            conn.set_progress_handler(tick, 1)
            try:
                return real(conn, **kwargs)
            finally:
                conn.set_progress_handler(None, 0)

        conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(quota, "_codex_quota_witnesses", counted)
                read = quota.load_codex_quota_observations(
                    cache_conn=conn,
                    selection_deadline=quota.QuotaSelectionDeadline(),
                    **_bounded_kwargs(NOW, HIDDEN_CAP, {ROOT_LIVE}))
        finally:
            conn.close()
        assert _hidden_reading(read) == [(27.0, True)], count
        work[count] = steps[0]
    assert work[20], "non-vacuity: the supplement's statements were counted"
    per_item = (work[2_020] - work[20]) / 2_000
    assert per_item < SUPPLEMENT_BOUNDS[grow], work


# ── #862 I8t: the adoption unit's canonical-reset range ──────────────────────
#
# Window-spend adoption loads one root's windows whose canonical reset is in
# [first candidate, last candidate + 7 days]. The load-order walk it streams
# from used to visit every retained entry of the root to apply that range; it
# now starts and stops at the capture span of the admitted rows, which two
# scalar seeks of cache migration 057's anchor index find.


def test_the_canonical_reset_range_bounds_its_load_order_walk(store):
    """The walk is still the load-order index (so its order is unchanged), but
    bounded on the capture column by the two seeks, and nothing is sorted."""
    statements = _loader_statements(
        source_root_keys={ROOT_LIVE},
        canonical_resets_between=(NOW - dt.timedelta(days=7),
                                  NOW + dt.timedelta(days=7)))
    assert len(statements) == 1, [s.sql for s in statements]
    (statement,) = statements
    assert statement.plan[0] == (
        "SEARCH quota_window_snapshots USING INDEX idx_qws_codex_load_order "
        "(source_root_key=? AND captured_at_utc>? AND captured_at_utc<?)"
    ), statement.plan
    seeks = [detail for detail in statement.plan
             if "idx_qws_codex_anchor_capture" in detail]
    assert len(seeks) == 2, statement.plan
    # Covering on the runners' SQLite; older planners may still say INDEX.
    assert all(re.match(
        r"SEARCH quota_window_snapshots USING (COVERING )?INDEX "
        r"idx_qws_codex_anchor_capture \(source_root_key=\? AND "
        r"<expr>>\? AND <expr><\?\)", detail) for detail in seeks), statement.plan
    assert not _has_temp(statement), statement.plan
    unexplained, _stale = guard.classify(
        statements, allowlist=guard.ALLOWLIST, pending=())
    assert unexplained == [], guard.format_findings(unexplained)


# ── #1265 / #1266: each raw partition's newest rows ──────────────────────────
#
# `codex percent-breakdown` and `codex weekly --current-window` select their
# window from these rows instead of the whole history. A difference from the
# complete read is a wrong week, account or percent shown with confidence.

DAY = dt.timedelta(days=1)
SECOND = dt.timedelta(seconds=1)


def _native_key(minutes: int) -> str:
    return json.dumps({"limitId": "codex", "windowMinutes": minutes},
                      sort_keys=True, separators=(",", ":"))


def _seed_heads(cache, *, reverse: bool):
    """Every population the selection depends on; ``reverse`` inserts the
    rows in the opposite order."""
    rows = []

    def add(limit, at, resets, percent, **changed):
        rows.append({
            "root": ROOT_LIVE, "limit": limit, "captured": _iso(at),
            "resets": _iso(resets), "percent": percent,
            "line_offset": 1_000 + len(rows), **changed})

    # Two accounts on one window, with an unidentified reading newer than both.
    add("shared", NOW - dt.timedelta(hours=3), WEEK_RESET, 11.0,
        account_key=ACCOUNT_A)
    add("shared", NOW - dt.timedelta(hours=2), WEEK_RESET, 12.0,
        account_key=ACCOUNT_B)
    add("shared", NOW - dt.timedelta(hours=1), WEEK_RESET, 13.0)
    # An account known only from a reading nine days before the reset.
    add("adopted", WEEK_RESET - 9 * DAY, WEEK_RESET, 1.0, account_key=ACCOUNT_A)
    for hour in (30, 20, 10):
        add("adopted", NOW - dt.timedelta(hours=hour), WEEK_RESET, 40.0 - hour)
    # An operator's attribution of a window that identifies nobody.
    add("asserted", NOW - 2 * DAY, WEEK_RESET, 21.0)
    # A reset moved early; an old session still reports the retired week.
    add("superseded", NOW - 3 * DAY, NOW + DAY, 88.0)
    add("superseded", NOW - 5 * dt.timedelta(hours=1), WEEK_RESET, 2.0)
    add("superseded", NOW - dt.timedelta(minutes=30), NOW + DAY, 89.0)
    # The window's labels changed; a later reading changes them again.
    add("labels", NOW - 2 * DAY, WEEK_RESET, 5.0, limit_id="codex_old")
    add("labels", NOW - DAY, WEEK_RESET, 6.0, limit_id="codex_new",
        limit_name="Codex")
    add("labels", NOW + DAY, WEEK_RESET, 7.0, limit_id="codex_next")
    # A model pool.
    for hour in (9, 8):
        add("pool", NOW - dt.timedelta(hours=hour), WEEK_RESET, 60.0 - hour,
            limit_id="codex_bengalfox", limit_name="GPT-5.3-Codex-Spark",
            observed_model="gpt-5.3-codex-spark")
    # One second holds several readings, in two files.
    tied = _iso(NOW - dt.timedelta(hours=4))
    for fraction, path, percent in (
            (".200000Z", "/synthetic/b.jsonl", 31.0),
            (".800000Z", "/synthetic/a.jsonl", 32.0),
            (".800000Z", "/synthetic/b.jsonl", 33.0),
            (".300000Z", "/synthetic/a.jsonl", 34.0)):
        add("tied", NOW, WEEK_RESET, percent, path=path,
            captured=tied.replace("Z", fraction))
    # SQL admits a relative path and Python rejects it. The newest second of
    # "rejected" holds only such a row; the next one holds two valid readings.
    add("rejected", NOW - DAY, WEEK_RESET, 70.0)
    for fraction, percent in ((".600000Z", 72.0), (".100000Z", 71.0)):
        add("rejected", NOW, WEEK_RESET, percent,
            captured=_iso(NOW + dt.timedelta(hours=6)).replace("Z", fraction))
    add("rejected", NOW + dt.timedelta(hours=7), WEEK_RESET, 99.0,
        path="relative/rollout.jsonl")
    # 10,080 and 10,081 minutes are one window. Two raw spellings can tie on
    # path and offset; then the stored anchor and the row id decide.
    for name, anchors in (("plain", (None, None)),
                          ("anchored", (_iso(WEEK_RESET), None))):
        for minutes, anchor, percent in zip(
                (10_080, 10_081), anchors, (45.0, 46.0)):
            add(_native_key(minutes), NOW - dt.timedelta(hours=6), WEEK_RESET,
                percent, window_minutes=minutes, slot=name, canonical=anchor,
                path=f"/synthetic/{name}.jsonl", line_offset=7)
    # A closed week, and a week that has not begun.
    add("closed", NOW - 20 * DAY, NOW - 15 * DAY, 97.0)
    add("ahead", NOW - dt.timedelta(minutes=1), NOW + 8 * DAY, 0.0)
    for row in reversed(rows) if reverse else rows:
        _observation(cache, **row)
    cache.execute(
        "INSERT INTO codex_window_attributions (op_id, account_key,"
        " source_root_key, logical_limit_key, observed_slot, window_minutes,"
        " raw_resets_at_utc, canonical_resets_at_utc, asserted_at_utc,"
        " retracted_by_op_id) VALUES ('o:heads',?,?,'asserted','primary',"
        " 10080,?,?,'2026-07-19T00:00:00.000000Z',NULL)",
        (ACCOUNT_B, ROOT_LIVE, json.dumps([WEEK_RESET.isoformat()]),
         WEEK_RESET.isoformat()))
    cache.commit()


def _window_facts(observations, as_of):
    """What the two commands use, compared field by field: identity equality
    ignores the labels."""
    import _cctally_quota as quota
    from _lib_quota import build_blocks, build_history, select_baseline

    def reading(row):
        return row and (
            row.used_percent, row.captured_at, row.source_path,
            row.line_offset, row.canonical_resets_at,
            row.identity.limit_id, row.identity.limit_name)

    facts = {}
    for history in build_history(observations):
        identity = history.identity
        key = (identity.source_root_key, identity.logical_limit_key,
               identity.observed_slot, identity.window_minutes,
               identity.account_key)
        rows = history.physical_observations
        baseline = select_baseline(rows, as_of)
        facts[key] = (
            reading(baseline),
            quota.codex_history_is_model_scoped(history, baseline=baseline))
        for block in build_blocks(rows):
            readings = block.physical_observations
            captured = [r for r in readings if r.captured_at <= as_of]
            facts[(*key, block.resets_at)] = (
                block.nominal_start_at, reading((captured or readings)[-1]),
                bool(captured))
    return facts


def _heads_connection(ns, seed):
    import _cctally_core

    cache = ns["open_cache_db"]()
    try:
        seed(cache)
    finally:
        cache.close()
    return sqlite3.connect(_cctally_core.CACHE_DB_PATH)


@pytest.mark.parametrize("reverse", [False, True],
                         ids=["inserted-forward", "inserted-reverse"])
def test_1266_the_window_heads_select_what_the_complete_read_selects(
        monkeypatch, tmp_path, reverse):
    """Detects a wrong week, account or percent in `codex percent-breakdown`
    and `codex weekly --current-window`: at every instant around a reading or
    a reset, the partitions' newest rows and the whole history must give the
    same identities, windows, owners and winning readings."""
    import _cctally_quota as quota

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = _heads_connection(ns, lambda c: _seed_heads(c, reverse=reverse))
    try:
        complete = quota.load_codex_quota_observations(cache_conn=conn)
        edges = ({o.captured_at for o in complete}
                 | {o.canonical_resets_at for o in complete})
        instants = sorted(
            {edge + step for edge in edges for step in (
                -SECOND, -dt.timedelta(microseconds=1), dt.timedelta(0), SECOND)}
            | {NOW, WEEK_RESET - 7 * DAY})
        owners = {o.identity.account_key for o in complete}
        assert {ACCOUNT_A, ACCOUNT_B, "unattributed"} <= owners, owners
        for as_of in instants:
            heads = quota.load_codex_quota_observations(
                cache_conn=conn, window_heads_at=as_of)
            assert len(heads) < len(complete), "non-vacuity: a reduced read"
            assert _window_facts(heads, as_of) == _window_facts(
                complete, as_of), as_of
    finally:
        conn.close()


def _hidden_capture(conn):
    # Python reads this basic-format instant and SQLite does not.
    _observation(conn, root=ROOT_LIVE, limit="shared", percent=90.0,
                 captured="20260720T115900Z", resets=_iso(WEEK_RESET),
                 line_offset=1, account_key=ACCOUNT_A)


def _hidden_reset(conn):
    _observation(conn, root=ROOT_LIVE, limit="shared", percent=90.0,
                 captured=_iso(NOW), resets="20260724T120000Z", line_offset=1,
                 account_key=ACCOUNT_A)


def _empty_anchor(conn):
    # One raw partition that Python reads as two windows.
    for line, at, resets in ((1, NOW - DAY, NOW + 2 * DAY),
                             (2, NOW - SECOND, WEEK_RESET)):
        _observation(conn, root=ROOT_LIVE, limit="empty", percent=90.0,
                     captured=_iso(at), resets=_iso(resets), line_offset=line,
                     canonical="")


@pytest.mark.parametrize("damage", [
    _hidden_capture, _hidden_reset, _empty_anchor,
    "DROP INDEX idx_qws_codex_load_order", "DROP TRIGGER trg_qws_latest_del",
], ids=["unreadable-capture", "unreadable-reset", "empty-anchor",
        "no-load-order-index", "no-summary"])
def test_1266_a_store_the_heads_cannot_answer_reads_the_complete_history(
        monkeypatch, tmp_path, damage):
    """Detects a hand-repaired or old store on which the two commands miss a
    window or a newer reading that the complete read shows."""
    import _cctally_quota as quota

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = _heads_connection(ns, lambda c: _seed_heads(c, reverse=False))
    try:
        complete = quota.load_codex_quota_observations(cache_conn=conn)
        assert quota.load_codex_quota_observations(
            cache_conn=conn, window_heads_at=NOW) != complete, (
            "non-vacuity: the undamaged store reads the heads")
        if callable(damage):
            damage(conn)
        else:
            conn.execute(damage)
        conn.commit()
        complete = quota.load_codex_quota_observations(cache_conn=conn)
        assert quota.load_codex_quota_observations(
            cache_conn=conn, window_heads_at=NOW) == complete
        if callable(damage):
            monkeypatch.setattr(
                quota, "_codex_quota_heads_apply", lambda *_a: True)
            alone = quota.load_codex_quota_observations(
                cache_conn=conn, window_heads_at=NOW)
            assert _window_facts(alone, NOW) != _window_facts(complete, NOW), (
                "non-vacuity: the heads alone give the same answer")
    finally:
        conn.close()


def test_1266_a_capture_bounded_read_keeps_every_reading_inside_its_bounds(
        monkeypatch, tmp_path):
    """Detects a 5-hour percent missing from `codex percent-breakdown`
    because the read's date bounds, which let it seek instead of walking the
    root's history, dropped a reading written with a UTC offset."""
    import _cctally_quota as quota

    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    since = dt.datetime(2026, 7, 18, 0, 30, tzinfo=UTC)
    through = dt.datetime(2026, 7, 19, 23, 30, tzinfo=UTC)

    def seed(cache):
        line = 0
        for bound in (since, through):
            for offset in (14, 0, -12):
                zone = dt.timezone(dt.timedelta(hours=offset))
                for step in (-SECOND, dt.timedelta(0), SECOND):
                    line += 1
                    _observation(
                        cache, root=ROOT_LIVE, limit="weekly", percent=line,
                        captured=(bound + step).astimezone(zone).isoformat(),
                        resets=_iso(WEEK_RESET), line_offset=line)
        cache.commit()

    conn = _heads_connection(ns, seed)
    try:
        complete = quota.load_codex_quota_observations(cache_conn=conn)
        inside = [o.line_offset for o in complete
                  if since <= o.captured_at <= through]
        assert len(inside) == 12
        bounds = {"source_root_keys": {ROOT_LIVE}, "captured_at_or_after": since}
        read = quota.load_codex_quota_observations(
            cache_conn=conn, captured_through=through, **bounds)
        assert [o.line_offset for o in read] == inside
        open_ended = quota.load_codex_quota_observations(
            cache_conn=conn, **bounds)
        assert [o.line_offset for o in open_ended] == [
            o.line_offset for o in complete if o.captured_at >= since]
    finally:
        conn.close()
    (statement,) = _loader_statements(captured_through=through, **bounds)
    assert statement.plan[0] == (
        "SEARCH quota_window_snapshots USING INDEX idx_qws_codex_load_order "
        "(source_root_key=? AND captured_at_utc>? AND captured_at_utc<?)"
    ), statement.plan
    assert not _has_temp(statement), statement.plan


_HEADS = {"window_heads_at": NOW}
_THROUGH = {"captured_through": NOW, "captured_at_or_after": NOW - DAY}


@pytest.mark.parametrize("kwargs", [
    {**_HEADS, "captured_at_or_after": NOW}, {**_HEADS, "active_at": NOW},
    {**_HEADS, "max_rows": 5}, {**_HEADS, "physical_signatures": {}},
    {**_HEADS, "canonical_resets_between": (NOW, NOW)},
    {**_HEADS, "physical_groups": []}, {**_HEADS, "latest_per_identity": True},
    {**_HEADS, **_THROUGH}, {"window_heads_at": NOW.replace(tzinfo=None)},
    {"captured_through": NOW}, {**_THROUGH, "active_at": NOW},
    {**_THROUGH, "max_rows": 5}, {**_THROUGH, "physical_signatures": {}},
    {**_THROUGH, "canonical_resets_between": (NOW, NOW)},
    {**_THROUGH, "physical_groups": []},
], ids=lambda kwargs: "+".join(kwargs))
def test_1266_the_new_bounds_refuse_a_combination_they_cannot_honour(
        store, kwargs):
    """Detects a later caller that gets a silently narrowed quota history."""
    import _cctally_quota as quota

    with pytest.raises(ValueError):
        quota.load_codex_quota_observations(**kwargs)


def test_1266_the_heads_read_does_not_grow_with_a_window_s_readings(
        monkeypatch, tmp_path):
    """Detects the two commands reading all retained Codex quota history
    again, which cost several seconds on a real store. A reading ahead of the
    clock makes the partition's index walk run too."""
    import _cctally_core
    import _cctally_quota as quota

    work = {}
    for count in (20, 2_020):
        ns = load_script()
        redirect_paths(ns, monkeypatch, tmp_path / str(count))

        def seed(cache):
            for line in range(count):
                _observation(
                    cache, root=ROOT_LIVE, limit="weekly", percent=5.0,
                    captured=_iso(NOW - (count - line) * SECOND),
                    resets=_iso(WEEK_RESET), line_offset=line)
            _observation(
                cache, root=ROOT_LIVE, limit="weekly", percent=6.0,
                captured=_iso(NOW + SECOND), resets=_iso(WEEK_RESET),
                line_offset=count)
            cache.commit()

        conn = _heads_connection(ns, seed)
        steps = [0]

        def tick():
            steps[0] += 1
            return 0

        try:
            conn.set_progress_handler(tick, 1)
            read = quota.load_codex_quota_observations(
                cache_conn=conn, window_heads_at=NOW)
            conn.set_progress_handler(None, 0)
        finally:
            conn.close()
        assert [o.line_offset for o in read] == [count - 1, count]
        work[count] = steps[0]
    # Less than one instruction for each extra reading.
    assert work[2_020] - work[20] < 2_000, work
    newest, older = _loader_statements(window_heads_at=NOW)
    for statement in (newest, older):
        assert "USING INDEX idx_qws_partition_capture" in statement.plan[-1], (
            statement.plan)
        assert not _has_temp(statement), statement.plan
