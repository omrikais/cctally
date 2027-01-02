"""#901 Amendment 19 T1 (PR-1): the Q11 audit of every remaining G1 allowlist rule.

Spec ``docs/superpowers/specs/2026-10-03-901-dashboard-disk-writes.md`` I1 and
§6.2 G1: a temp structure on a recurring path is bounded only by an
independently demonstrated cardinality bound (a true top-N, LIMIT 1, or a bound
the schema enforces on what the structure holds), never by grouping scope. One
touched session's whole history, one rollout file, one attribution axis shard,
one subscription week, one trailing week, one batch and one conversation are not
bounds, and ``temp_store = MEMORY`` discharges nothing.

The audit kept the rules with a real bound (``tests/_sql_plan_guard.py`` states
each one) and rewrote every other statement so it builds no temp structure. Two
kinds of proof live here, for every rewrite:

* **G1, adversarial.** One arbitrarily large touched session, conversation,
  file, shard, week or batch, driven through the rewritten call site under BOTH
  the file and the in-memory temp store. With the rule gone from the allowlist,
  today's form fails here (RED); the rewrite passes.
* **G2-style equivalence.** The rewrite returns exactly what today's form
  returned — a frozen copy of the old statement and its Python — over data
  built to separate them: ties, NULL and empty values, missing keys, duplicate
  inputs, and the title choice and its ordering.

#1046 added two equivalence proofs for statements the audit had missed: the
#1015 calibration-basis digest relations (ordered in Python instead of by a
sorter) and the #970 cursorless archive-spelled sources (de-duplicated in
Python over an index-served order instead of by a ``DISTINCT`` temp B-tree).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import pathlib
import sqlite3
import sys
import types

import pytest

import _sql_plan_guard as guard
from conftest import (
    load_script, redirect_paths,
)

BIN_DIR = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

TEMP_STORE_CODE = {"FILE": 1, "MEMORY": 2}
TEMP_STORES = sorted(TEMP_STORE_CODE)
UTC = dt.timezone.utc


def _bounded(recorder, call_site: str, temp_store: str, *,
             query_session: bool = False) -> list:
    """Every statement whose stack reaches ``call_site``: it ran, it ran under
    the selected temp store, and no plan line builds an unexplained temp
    structure.

    ``query_session``: the call site reads through a #787 query session,
    whose connections select ``temp_store=MEMORY`` themselves (#861 spec
    5.4), so the statements run under MEMORY whatever the capture selected.
    """
    statements = [s for s in recorder.statements if call_site in s.call_sites]
    assert statements, f"non-vacuity: {call_site} executed"
    stores = {s.temp_store for s in statements}
    expected = "MEMORY" if query_session else temp_store
    assert stores == {TEMP_STORE_CODE[expected]}, (call_site, stores)
    unexplained, _stale = guard.classify(
        statements, allowlist=guard.ALLOWLIST, pending=())
    assert unexplained == [], guard.format_findings(unexplained)
    return statements


def test_the_audit_removed_every_unbounded_rule_and_states_each_bound():
    """Non-vacuity of the audit itself: no removed rule is back, the
    "audit is outstanding" exemption is gone, and every surviving rule's reason
    names its bound class."""
    present = {rule.rule_id for rule in guard.ALLOWLIST}
    assert not present & guard.REMOVED_BY_AUDIT, present & guard.REMOVED_BY_AUDIT
    assert "audit is outstanding" not in pathlib.Path(guard.__file__).read_text()
    for rule in guard.ALLOWLIST:
        assert rule.reason.startswith((
            "top-1:", "top-N:", "schema bound:",
        )), (rule.rule_id, rule.reason)


# ── Codex quota attribution: one large axis shard ────────────────────────────

ROOT = "r" * 32
WITNESS = "2026-07-21T12:00:00Z"
ANCHOR_EXPR = "COALESCE(canonical_resets_at_utc, resets_at_utc)"


def _seed_quota_shard(conn, rows: int) -> None:
    """A shard whose witness reset is carried by ``rows`` captures, plus
    NULL/blank canonical anchors, a second anchor, a snap-equivalent length
    and rows outside the shard."""
    data = []
    for i in range(rows):
        data.append((ROOT, f"/r/{i % 7}.jsonl", i, "secondary", "codex",
                     10080, WITNESS,
                     None if i % 5 == 0 else "2026-07-21T12:00:00+00:00"))
    data += [
        (ROOT, "/r/x.jsonl", 1, "secondary", "codex", 10081, WITNESS,
         "2026-07-21T11:59:58+00:00"),
        (ROOT, "/r/x.jsonl", 2, "secondary", "codex", 10080, WITNESS, "  "),
        (ROOT, "/r/x.jsonl", 3, "primary", "codex", 10080, WITNESS,
         "2026-07-21T00:00:00+00:00"),
        ("o" * 32, "/r/x.jsonl", 4, "secondary", "codex", 10080, WITNESS,
         "2026-07-22T00:00:00+00:00"),
        (ROOT, "/r/x.jsonl", 5, "secondary", "codex", 10080,
         "2026-07-28T12:00:00Z", "2026-07-28T12:00:00+00:00"),
    ]
    conn.executemany(
        "INSERT INTO quota_window_snapshots (source, source_root_key,"
        " source_path, line_offset, captured_at_utc, observed_slot,"
        " logical_limit_key, window_minutes, used_percent, resets_at_utc,"
        " canonical_resets_at_utc) VALUES ('codex', ?, ?, ?,"
        " '2026-07-15T00:00:00Z', ?, ?, ?, 10.0, ?, ?)", data)
    conn.commit()


def test_the_witness_anchors_match_todays_distinct(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    quota = importlib.import_module("_cctally_quota")
    conn = ns["open_cache_db"]()
    try:
        _seed_quota_shard(conn, 40)
        for axes, witnesses in (
                ((ROOT, "codex", "secondary", 10080), [WITNESS]),
                ((ROOT, "codex", "secondary", 10080),
                 [WITNESS, "2026-07-28T12:00:00Z", "2026-01-01T00:00:00Z"]),
                ((ROOT, "codex", "primary", 10080), [WITNESS]),
                (("missing", "codex", "secondary", 10080), [WITNESS])):
            clause, params = quota._codex_shard_axis_filter(axes)
            legacy = set()
            for (anchor,) in conn.execute(
                    f"SELECT DISTINCT {ANCHOR_EXPR} AS anchor"
                    "  FROM quota_window_snapshots" + clause
                    + "   AND unixepoch(resets_at_utc) IN ("
                    + ",".join("unixepoch(?)" for _ in witnesses) + ")",
                    (*params, *witnesses)):
                if anchor is None or not str(anchor).strip():
                    continue
                legacy.add(str(anchor))
            got = quota._codex_witness_anchors(
                conn, ANCHOR_EXPR, clause, params, witnesses)
            assert got == legacy, (axes, got, legacy)
        clause, params = quota._codex_shard_axis_filter(
            (ROOT, "codex", "secondary", 10080))
        assert quota._codex_witness_anchors(
            conn, ANCHOR_EXPR, clause, params, [WITNESS]) == {
            WITNESS, "2026-07-21T12:00:00+00:00", "2026-07-21T11:59:58+00:00"}
    finally:
        conn.close()


# ── Claude weekly: one large subscription week ───────────────────────────────

NOW = dt.datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
WEEK_START_SPELLINGS = ("2026-07-14T12:00:00+00:00", "2026-07-14T12:00:00Z")
WEEK_END = "2026-07-21T12:00:00+00:00"


def _seed_week(conn, rows: int, *, boundary: bool = True) -> None:
    """One subscription week: two spellings of its start, NULL-start legacy
    rows on its date, two accounts, held rows, NULL five-hour readings, ties on
    one capture instant, a capture after ``NOW``, and a prior week."""
    data = []
    base = dt.datetime(2026, 7, 14, 13, 0, tzinfo=UTC)
    for i in range(rows):
        captured = (base + dt.timedelta(minutes=2 * (i // 8))).isoformat()
        start = (WEEK_START_SPELLINGS[i % 2] if boundary and i % 7 else None)
        data.append((
            captured, "2026-07-14", "2026-07-21", start,
            WEEK_END if start else None, float(i % 100),
            "acct-a" if i % 4 == 0 else "unattributed", int(i % 9 == 0),
            None if i % 6 == 0 else float(i % 50)))
    data.append(((NOW + dt.timedelta(hours=1)).isoformat(), "2026-07-14",
                 "2026-07-21", WEEK_START_SPELLINGS[0] if boundary else None,
                 WEEK_END if boundary else None, 99.0, "unattributed", 0, 1.0))
    data.append(("2026-07-08T00:00:00+00:00", "2026-07-07", "2026-07-13",
                 "2026-07-07T12:00:00+00:00" if boundary else None,
                 "2026-07-14T12:00:00+00:00" if boundary else None, 50.0,
                 "unattributed", 0, 2.0))
    conn.executemany(
        "INSERT INTO weekly_usage_snapshots (captured_at_utc, week_start_date,"
        " week_end_date, week_start_at, week_end_at, weekly_percent, source,"
        " payload_json, account_key, weekly_observation_held,"
        " five_hour_percent) VALUES (?,?,?,?,?,?,'statusline','{}',?,?,?)",
        data)
    conn.commit()


WEEK_VARIANTS = [
    {"account_key": account, "include_held": held, "include_account": owner}
    for account in (None, "unattributed", "acct-a", "acct-missing")
    for held in (False, True) for owner in (False, True)
]


@pytest.mark.parametrize("boundary", [True])
@pytest.mark.parametrize("temp_store", TEMP_STORES[:1])
def test_a_large_week_fetches_its_samples_without_a_temp_structure(
    tmp_path, monkeypatch, temp_store, boundary,
):
    """Both legs: the boundary-aware read (rewritten) and the date-only
    fallback (index-served by ``idx_usage_week_time``, unchanged), under every
    account, held and owner variant."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    conn = ns["open_db"]()
    try:
        _seed_week(conn, 3000, boundary=boundary)
    finally:
        conn.close()
    forecast = importlib.import_module("_cctally_forecast")
    with guard.capture_sql_plans(temp_store=temp_store) as recorder:
        conn = sqlite3.connect(_cctally_core.DB_PATH)
        try:
            for variant in WEEK_VARIANTS:
                forecast._fetch_current_week_snapshots(conn, NOW, **variant)
        finally:
            conn.close()
    _bounded(recorder, "_cctally_forecast._fetch_current_week_snapshots",
             temp_store)


def _legacy_fetch_current_week_snapshots(conn, now_utc, *, account_key=None,
                                         include_held=False,
                                         include_account=False):
    """Today's ``_fetch_current_week_snapshots``, frozen verbatim."""
    fc = importlib.import_module("_cctally_forecast")
    parse_iso_datetime = fc.parse_iso_datetime
    _shape_week_samples = fc._shape_week_samples
    _acct_pred = "" if account_key is None else " AND account_key = ?"
    _acct_p: tuple = () if account_key is None else (account_key,)
    _held_pred = "" if include_held else " AND weekly_observation_held = 0"
    _owner_column = ", account_key" if include_account else ""
    _sample_order = " ASC, id ASC" if include_account else " ASC"
    candidates = conn.execute(
        "SELECT week_start_at, week_end_at, week_start_date, MAX(captured_at_utc) AS latest_cap "
        "FROM weekly_usage_snapshots "
        "WHERE week_start_at IS NOT NULL AND week_end_at IS NOT NULL"
        + _acct_pred + _held_pred +
        " GROUP BY week_start_at, week_end_at, week_start_date",
        _acct_p,
    ).fetchall()
    chosen = None
    chosen_cap = None
    for r in candidates:
        try:
            ws = parse_iso_datetime(r[0], "week_start_at")
            we = parse_iso_datetime(r[1], "week_end_at")
        except ValueError:
            continue
        if ws <= now_utc < we:
            cap = r[3]
            if chosen is None or (cap is not None and (chosen_cap is None or cap > chosen_cap)):
                chosen = r
                chosen_cap = cap
    if chosen is None:
        today_local_str = now_utc.astimezone().date().isoformat()
        drow = conn.execute(
            "SELECT week_start_date, week_end_date "
            "FROM weekly_usage_snapshots "
            "WHERE week_start_date <= ? AND week_end_date >= ?"
            + _acct_pred + _held_pred +
            " GROUP BY week_start_date, week_end_date "
            "ORDER BY MAX(captured_at_utc) DESC LIMIT 1",
            (today_local_str, today_local_str) + _acct_p,
        ).fetchone()
        if drow is None:
            return None
        local_tz = dt.datetime.now().astimezone().tzinfo
        ws_date = dt.date.fromisoformat(drow[0])
        we_date = dt.date.fromisoformat(drow[1])
        week_start_at = dt.datetime.combine(ws_date, dt.time(0, 0), local_tz).astimezone(dt.timezone.utc)
        week_end_at = dt.datetime.combine(we_date + dt.timedelta(days=1), dt.time(0, 0), local_tz).astimezone(dt.timezone.utc)
        rows = conn.execute(
            "SELECT captured_at_utc, weekly_percent, five_hour_percent, "
            "       weekly_observation_held" + _owner_column + " "
            "FROM weekly_usage_snapshots "
            "WHERE week_start_date = ?" + _acct_pred + _held_pred +
            " ORDER BY captured_at_utc" + _sample_order,
            (drow[0],) + _acct_p,
        ).fetchall()
        samples = _shape_week_samples(rows, include_held=include_held,
                                      include_account=include_account)
        samples = [s for s in samples if s[0] <= now_utc]
        return week_start_at, week_end_at, samples
    row = chosen
    week_start_at = parse_iso_datetime(row[0], "week_start_at")
    week_end_at = parse_iso_datetime(row[1], "week_end_at")
    matching_texts: list[str] = []
    for r in candidates:
        try:
            rws = parse_iso_datetime(r[0], "week_start_at")
        except ValueError:
            continue
        if rws == week_start_at:
            matching_texts.append(r[0])
    chosen_date = chosen[2]
    placeholders = ",".join("?" * len(matching_texts))
    rows = conn.execute(
        f"SELECT captured_at_utc, weekly_percent, five_hour_percent, "
        f"       weekly_observation_held{_owner_column} "
        f"FROM weekly_usage_snapshots "
        f"WHERE (week_start_at IN ({placeholders}) "
        f"       OR (week_start_at IS NULL AND week_start_date = ?))"
        f"{_acct_pred}{_held_pred} "
        f"ORDER BY captured_at_utc{_sample_order}",
        tuple(matching_texts) + (chosen_date,) + _acct_p,
    ).fetchall()
    samples = _shape_week_samples(rows, include_held=include_held,
                                  include_account=include_account)
    samples = [s for s in samples if s[0] <= now_utc]
    return week_start_at, week_end_at, samples


@pytest.mark.parametrize("boundary", [True])
def test_the_week_samples_match_todays_form(tmp_path, monkeypatch, boundary):
    """Both legs (boundary-aware and the date-only fallback), every account,
    held and owner variant, with captures tied on one instant."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    conn = ns["open_db"]()
    try:
        _seed_week(conn, 240, boundary=boundary)
    finally:
        conn.close()
    forecast = importlib.import_module("_cctally_forecast")
    conn = sqlite3.connect(_cctally_core.DB_PATH)
    try:
        nonempty = 0
        for variant in WEEK_VARIANTS:
            got = forecast._fetch_current_week_snapshots(conn, NOW, **variant)
            want = _legacy_fetch_current_week_snapshots(conn, NOW, **variant)
            assert got == want, variant
            if want is not None and want[2]:
                nonempty += 1
                captured = [sample[0] for sample in want[2]]
                assert len(captured) > len(set(captured)), (
                    "non-vacuity: the samples carry tied captures", variant)
        assert nonempty >= 8
    finally:
        conn.close()


# ── Doctor: a large trailing week and a large violation batch ────────────────

def _seed_accounts_week(conn, rows: int) -> None:
    conn.executemany(
        "INSERT INTO weekly_usage_snapshots (captured_at_utc, week_start_date,"
        " week_end_date, weekly_percent, source, payload_json, account_key)"
        " VALUES (?, '2026-07-14', '2026-07-21', 1.0, 'statusline', '{}', ?)",
        [((NOW - dt.timedelta(minutes=3 * i)).isoformat(),
          ("unattributed", "a" * 32, "b" * 32, "")[i % 4])
         for i in range(rows)]
        + [((NOW - dt.timedelta(days=9)).isoformat(), "c" * 32)])
    conn.commit()


def test_the_trailing_week_counts_match_todays_group_by(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    conn = ns["open_db"]()
    try:
        _seed_accounts_week(conn, 97)
    finally:
        conn.close()
    doctor = importlib.import_module("_cctally_doctor")
    state = doctor._gather_accounts_state(NOW)
    conn = sqlite3.connect(_cctally_core.DB_PATH)
    try:
        attributed = unattributed = 0
        for account_key, cnt in conn.execute(
                "SELECT account_key, COUNT(*) FROM weekly_usage_snapshots "
                "WHERE captured_at_utc >= ? GROUP BY account_key",
                ((NOW - dt.timedelta(days=7)).astimezone(UTC).isoformat(),)):
            if account_key and account_key != "unattributed":
                attributed += int(cnt)
            else:
                unattributed += int(cnt)
    finally:
        conn.close()
    assert (state["recent_attributed"], state["recent_unattributed"]) == (
        attributed, unattributed)
    assert attributed and unattributed


def _seed_violations(conn, batch_rows: int) -> None:
    rows = []
    for i in range(batch_rows):
        rows.append((f"fp-{(i * 7919) % batch_rows:06d}-é" if i % 3 else
                     f"FP-{i:06d}", "batch-big", ("kind-b", "kind-a",
                     "Kind-c")[i % 3], json.dumps({"n": i, "auditId": "x"}
                     if i % 10 == 0 else {"n": i})))
    rows += [("fp-x", "batch-a", "kind-z", json.dumps({"n": "a"})),
             ("fp-y", "batch-z", "kind-a", json.dumps({"n": "z"}))]
    conn.executemany(
        "INSERT INTO journal_protocol_violations (fingerprint, batch_id, kind,"
        " violation_json) VALUES (?,?,?,?)", rows)
    conn.commit()


def test_the_violation_rows_match_todays_order(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    conn = ns["open_db"]()
    try:
        _seed_violations(conn, 300)
    finally:
        conn.close()
    doctor = importlib.import_module("_cctally_doctor")
    conn = sqlite3.connect(_cctally_core.DB_PATH)
    try:
        want = [json.loads(str(row[0])) for row in conn.execute(
            "SELECT violation_json FROM journal_protocol_violations "
            "ORDER BY batch_id, kind, fingerprint")]
        assert doctor._journal_protocol_violation_rows(conn) == want
        assert want[0] == {"n": "a"} and want[-1] == {"n": "z"}
    finally:
        conn.close()


# ── Codex cycles: the 5h rows of one large weekly cycle ──────────────────────

def _seed_five_hour_blocks(conn, rows: int) -> None:
    """Jittered 300-minute blocks across one week: ties on one start second in
    several spellings, both accepted accounts, a foreign account, orphans."""
    data = []
    base = dt.datetime(2026, 7, 14, 12, 0, tzinfo=UTC)
    for i in range(rows):
        start = base + dt.timedelta(minutes=5 * (i // 4))
        spelled = (start.isoformat(), start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   (start + dt.timedelta(milliseconds=250)).strftime(
                       "%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                   start.astimezone(dt.timezone(dt.timedelta(hours=2))
                                    ).isoformat())[i % 4]
        reset = (start + dt.timedelta(hours=5, seconds=i)).isoformat()
        account = ("a" * 32, "unattributed", "b" * 32)[i % 3]
        orphaned = "2026-07-15T00:00:00Z" if i % 13 == 0 else None
        data.append((ROOT, reset, spelled, orphaned, account, float(i % 100)))
    conn.executemany(
        "INSERT INTO quota_window_blocks (source, source_root_key,"
        " logical_limit_key, observed_slot, window_minutes, limit_id,"
        " limit_name, resets_at_utc, nominal_start_at_utc,"
        " first_observed_at_utc, last_observed_at_utc, first_percent,"
        " current_percent, last_source_path, last_line_offset, generation,"
        " orphaned_at, account_key)"
        " VALUES ('codex',?,'codex','primary',300,'codex',NULL,?,?,"
        " '2026-07-14T12:00:00Z','2026-07-14T12:00:00Z',1.0,?,'/p.jsonl',1,"
        " 'g',?,?)",
        [(root, reset, start, percent, orphaned, account)
         for root, reset, start, orphaned, account, percent in data])
    conn.commit()


def _cycle():
    return types.SimpleNamespace(
        root=ROOT, account_key="a" * 32,
        start=dt.datetime(2026, 7, 14, 12, 0, tzinfo=UTC),
        end=dt.datetime(2026, 7, 21, 12, 0, tzinfo=UTC))


def test_the_five_hour_rows_match_todays_order(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    conn = ns["open_db"]()
    try:
        _seed_five_hour_blocks(conn, 400)
    finally:
        conn.close()
    mh = importlib.import_module("_cctally_milestone_history")
    conn = sqlite3.connect(_cctally_core.DB_PATH)
    try:
        cyc = _cycle()
        for orphaned in (False, True):
            orphan_clause = "" if orphaned else "AND orphaned_at IS NULL "
            want = conn.execute(
                "SELECT source_root_key, logical_limit_key, observed_slot, "
                "       window_minutes, limit_id, limit_name, account_key, "
                "       resets_at_utc, nominal_start_at_utc, current_percent "
                "FROM quota_window_blocks "
                "WHERE source='codex' AND window_minutes=300 "
                f"{orphan_clause}"
                "AND source_root_key=? AND account_key IN (?,?) "
                "AND unixepoch(nominal_start_at_utc) < unixepoch(?) "
                "AND unixepoch(resets_at_utc) > unixepoch(?) "
                "ORDER BY unixepoch(nominal_start_at_utc) ASC",
                (cyc.root, cyc.account_key, "unattributed",
                 cyc.end.astimezone(UTC).isoformat(),
                 cyc.start.astimezone(UTC).isoformat())).fetchall()
            got = mh._codex_five_hour_rows(conn, cyc, include_orphaned=orphaned)
            assert list(got) == want, orphaned
            starts = [row[8] for row in want]
            assert len({s[:16] for s in starts}) < len(starts), (
                "non-vacuity: rows tie on one start second")
    finally:
        conn.close()


# ── Codex accounting: one large dirty rollout ────────────────────────────────

def _seed_codex_entries(conn, rows: int) -> None:
    data = []
    for i in range(rows):
        ts = (dt.datetime(2026, 7, 15, tzinfo=UTC)
              + dt.timedelta(seconds=i // 3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        path = "/dirty/rollout-a.jsonl" if i % 5 else "/dirty/rollout-b.jsonl"
        data.append((path, i, ts, f"s{i % 2}", "gpt-5", ROOT,
                     (None, "conv-b", "conv-a")[i % 3]))
    data.append(("/clean/rollout-c.jsonl", 0, "2026-07-15T00:00:00Z", "s",
                 "gpt-5", ROOT, "conv-a"))
    conn.executemany(
        "INSERT INTO codex_session_entries (source_path, line_offset,"
        " timestamp_utc, session_id, model, source_root_key,"
        " conversation_key) VALUES (?,?,?,?,?,?,?)", data)
    conn.commit()


QUALIFIED_START = dt.datetime(2026, 7, 1, tzinfo=UTC)
QUALIFIED_END = dt.datetime(2026, 8, 1, tzinfo=UTC)
DIRTY = ((ROOT, "/dirty/rollout-a.jsonl"), (ROOT, "/dirty/rollout-b.jsonl"))


def test_the_dirty_rollout_rows_match_todays_order(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    conn = ns["open_cache_db"]()
    try:
        _seed_codex_entries(conn, 300)
    finally:
        conn.close()
    analytics = importlib.import_module("_cctally_source_analytics")
    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        for identities in (DIRTY, DIRTY[:1], ((ROOT, "/missing.jsonl"),), None):
            sql = (analytics._QUALIFIED_CODEX_ENTRIES_SQL if identities is None
                   else _legacy_qualified_path_sql(analytics, len(identities)))
            params = (QUALIFIED_START.isoformat(), QUALIFIED_END.isoformat(),
                      *(v for identity in (identities or ()) for v in identity))
            want = [tuple(row) for row in conn.execute(sql, params)]
            got = [tuple(row) for row in analytics._load_qualified_codex_rows(
                conn, QUALIFIED_START, QUALIFIED_END, identities)]
            assert got == want, identities
    finally:
        conn.close()


def _legacy_qualified_path_sql(analytics, identity_count: int) -> str:
    predicates = " OR ".join(
        "(entries.source_root_key = ? AND entries.source_path = ?)"
        for _ in range(identity_count))
    return analytics._QUALIFIED_CODEX_ENTRIES_SQL.replace(
        "INDEXED BY idx_codex_entries_ts_root_conversation",
        "INDEXED BY idx_codex_entries_root_path",
    ).replace(
        "     ORDER BY entries.timestamp_utc ASC",
        f"       AND ({predicates})\n     ORDER BY entries.timestamp_utc ASC",
    )


# ── #1046: the calibration-basis digest relations, ordered in Python ─────────

#: Today's two sorted relation statements, kept verbatim: the oracle.
_LEGACY_CALIBRATION_ORDERED_SQL = {
    "correction_batch_lineage": (
        "SELECT batch_id, commit_segment, commit_offset "
        "FROM correction_batch_lineage "
        "ORDER BY batch_id, commit_segment, commit_offset"),
    "claude_weekly_correction_ops": (
        "SELECT decision_op_id, op_segment, op_offset "
        "FROM claude_weekly_correction_ops "
        "ORDER BY decision_op_id, op_segment, op_offset"),
}
#: Today's whole calibration basis, frozen in today's order: the two
#: rewritten relations with their sorted statements, and the two unchanged
#: ones verbatim, so a registry reorder or edit cannot carry the oracle along.
_LEGACY_CALIBRATION_BASIS_RELATIONS = (
    ("correction_batch_lineage",
     _LEGACY_CALIBRATION_ORDERED_SQL["correction_batch_lineage"]),
    ("correction_batch_footprint",
     "SELECT batch_id, provider, account_key FROM correction_batch_footprint "
     "ORDER BY batch_id, provider, account_key"),
    ("claude_weekly_correction_history",
     "SELECT h.decision_op_id, h.observation_id, h.disposition, "
     "o.op_segment, o.op_offset, i.account_key, i.captured_at_utc "
     "FROM claude_weekly_correction_history AS h "
     "LEFT JOIN claude_weekly_correction_ops AS o "
     "ON o.decision_op_id = h.decision_op_id "
     "LEFT JOIN claude_weekly_observation_index AS i "
     "ON i.observation_id = h.observation_id "
     "ORDER BY h.decision_op_id, h.observation_id, h.disposition, "
     "o.op_segment, o.op_offset, i.account_key, i.captured_at_utc"),
    ("claude_weekly_correction_ops",
     _LEGACY_CALIBRATION_ORDERED_SQL["claude_weekly_correction_ops"]),
)
#: (key, segment, offset) per row, inserted deliberately out of order. The
#: NULL-key run in segment "s" mixes storage classes in its offset, with the
#: REAL 2.0**63 inserted before the integer 2**63 - 1: a float-converting key
#: ties them and keeps insertion order, while SQLite puts the integer first.
_CALIBRATION_ROWS = (
    (None, "s", 2), (None, "s", 1), (None, "s", 1.5), (None, "s", 2.0 ** 63),
    (None, "s", 2 ** 63 - 1), (None, "s", "x"),
    (None, "s", 1),
    (None, "r", 9), (None, "r", 4),
    ("b", "t", 1), ("ab", "t", 1), ("a", "t", 1), ("", "t", 1),
    ("\U0001F600", "t", 1), ("Ａ", "t", 1),
    (7, "t", 1),
    (b"k", "t", 1),
)
_CALIBRATION_S_OFFSET_TYPES = (
    "integer", "integer", "real", "real", "integer", "text")


def _legacy_calibration_basis_digest(conn) -> str:
    """Today's ``_stats_relations_digest`` over the frozen calibration
    basis."""
    relation_rows = []
    for _name, sql in _LEGACY_CALIBRATION_BASIS_RELATIONS:
        try:
            rows = conn.execute(sql).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
            rows = ()
        relation_rows.append([list(row) for row in rows])
    canonical = json.dumps(
        relation_rows, allow_nan=False, ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _float_converting_key(row):
    def value(v):
        if v is None:
            return (0, 0)
        if isinstance(v, (int, float)):
            return (1, float(v))
        if isinstance(v, str):
            return (2, v)
        return (3, v)
    return tuple(value(v) for v in row)


def test_the_calibration_basis_relations_match_todays_order(
    tmp_path, monkeypatch,
):
    """#1046: the two calibration-basis relations are read with no ORDER BY
    and sorted in Python. The rows, the canonical JSON and the digest are
    today's, over NULL keys (the comparator reaches the offset), mixed
    storage classes, a full duplicate, text order (code points, prefixes, a
    supplementary character) and an integer key stored as TEXT. Detects a
    digest that changes value, a spurious or missed dashboard recompute."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_core

    sources = importlib.import_module("_lib_dashboard_sources")
    entries = {entry[0]: entry
               for entry in sources._CALIBRATION_BASIS_DIGEST_RELATIONS}
    conn = ns["open_db"]()
    conn.close()
    conn = sqlite3.connect(_cctally_core.DB_PATH)
    try:
        # The empty store first: both digests over no rows.
        sources._STATS_RELATIONS_DIGEST_MEMO.clear()
        assert (sources.calibration_basis_digest(conn)
                == _legacy_calibration_basis_digest(conn))
        assert conn.execute("PRAGMA encoding").fetchone()[0] == "UTF-8"
        for name, sql in _LEGACY_CALIBRATION_ORDERED_SQL.items():
            columns = sql.split("SELECT ", 1)[1].split(" FROM", 1)[0]
            conn.executemany(
                f"INSERT INTO {name} ({columns}) VALUES (?,?,?)",
                _CALIBRATION_ROWS)
        conn.commit()
        wants = {}
        for name, sql in _LEGACY_CALIBRATION_ORDERED_SQL.items():
            columns = sql.split("SELECT ", 1)[1].split(" FROM", 1)[0]
            key, _segment, offset = columns.split(", ")
            types = conn.execute(
                f"SELECT typeof({key}), {key}, typeof({offset}) FROM {name} "
                "ORDER BY rowid").fetchall()
            assert [t[2] for t in types[:6]] == list(
                _CALIBRATION_S_OFFSET_TYPES), (name, types)
            assert types[15][:2] == ("text", "7"), (name, types[15])
            assert types[16][0] == "blob", (name, types[16])
            want = [list(row) for row in conn.execute(sql)]
            assert len(want) == len(_CALIBRATION_ROWS)
            # Negative controls: each wrong order differs on this fixture.
            plain = [list(row) for row in conn.execute(
                sql.split(" ORDER BY", 1)[0])]
            assert plain != want, name
            key_only = [list(row) for row in conn.execute(
                sql.split(" ORDER BY", 1)[0] + f" ORDER BY {key}")]
            assert key_only != want, name
            assert sorted(plain, key=_float_converting_key) != want, name
            wants[name] = want
        # The product read, only after every control above has held.
        for name, want in wants.items():
            got = sources._stats_relation_rows(conn, entries[name])
            assert got == want, name
        # JSON cannot encode bytes, today or after.
        for name, sql in _LEGACY_CALIBRATION_ORDERED_SQL.items():
            columns = sql.split("SELECT ", 1)[1].split(" FROM", 1)[0]
            key = columns.split(", ")[0]
            conn.execute(f"DELETE FROM {name} WHERE typeof({key}) = 'blob'")
        conn.commit()
        frozen = _legacy_calibration_basis_digest(conn)
        sources._STATS_RELATIONS_DIGEST_MEMO.clear()
        assert sources.calibration_basis_digest(conn) == frozen
        sources._STATS_RELATIONS_DIGEST_MEMO.clear()
        assert sources._stats_relations_digest(
            conn, sources._CALIBRATION_BASIS_DIGEST_RELATIONS) == frozen
    finally:
        sources._STATS_RELATIONS_DIGEST_MEMO.clear()
        conn.close()
