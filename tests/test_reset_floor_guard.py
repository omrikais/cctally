"""The week-segment boundary source of the forecast's realized movement
(#290, #661 S2 spec 4.1): both recorded tables count, and dropping either
loses exactly its own boundary. A reducer reading only one of them would
report a credited or reset week as one continuous week.
"""
from __future__ import annotations

import datetime as dt
import sqlite3

from conftest import load_script


def _boundary_conn():
    """A store carrying one recorded reset and one recorded credit inside a
    single subscription week, at two DIFFERENT instants."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE week_reset_events "
                 "(effective_reset_at_utc TEXT)")
    conn.execute("CREATE TABLE weekly_credit_floors "
                 "(week_start_date TEXT, effective_at_utc TEXT)")
    conn.execute("INSERT INTO week_reset_events VALUES (?)",
                 (RESET_AT.isoformat(),))
    conn.execute("INSERT INTO weekly_credit_floors VALUES (?, ?)",
                 ("2026-06-01", CREDIT_AT.isoformat()))
    return conn


UTC = dt.timezone.utc
WEEK_START = dt.datetime(2026, 6, 1, tzinfo=UTC)
WEEK_END = WEEK_START + dt.timedelta(days=7)
RESET_AT = WEEK_START + dt.timedelta(hours=48)
CREDIT_AT = WEEK_START + dt.timedelta(hours=96)


def test_the_boundary_reducer_reads_both_recorded_tables():
    """`_week_segment_boundaries` is the reducer's only boundary source, so
    it must read BOTH `week_reset_events` and `weekly_credit_floors`. Spec
    §4.1 names both, and a reducer reading only one would silently miss every
    boundary of the other kind.

    Asserted by OBSERVING the boundaries the function returns, not by
    checking that both table names appear as string constants inside it: the
    string form passes even when one of the two queries has become dead code
    behind a condition that is never true.
    """
    forecast = load_script()["_cctally_forecast"]
    conn = _boundary_conn()
    try:
        found = forecast._week_segment_boundaries(
            conn, WEEK_START, WEEK_END, "2026-06-01")
    finally:
        conn.close()
    assert [at for at, _kind in found] == [RESET_AT, CREDIT_AT], found
    assert {kind for _at, kind in found} == {"reset", "credit"}, found


def test_dropping_either_recorded_table_loses_exactly_its_own_boundary():
    """The discriminating twin: each leg contributes an instant the other
    cannot supply, so a dead query is visible as a missing boundary."""
    forecast = load_script()["_cctally_forecast"]
    for table, survivor in (("week_reset_events", CREDIT_AT),
                            ("weekly_credit_floors", RESET_AT)):
        conn = _boundary_conn()
        try:
            conn.execute(f"DROP TABLE {table}")
            found = forecast._week_segment_boundaries(
                conn, WEEK_START, WEEK_END, "2026-06-01")
        finally:
            conn.close()
        assert [at for at, _kind in found] == [survivor], (table, found)
