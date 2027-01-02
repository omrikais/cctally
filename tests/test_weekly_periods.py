"""The pure kernel of the weekly reports (#1267): who owns a call in time.

Each test names the week a user would see with wrong bounds, or the usage that
would be counted twice or lost.
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys
from zoneinfo import ZoneInfo

import pytest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import _lib_weekly_periods as wp  # noqa: E402

UTC = dt.timezone.utc
WEEK = dt.timedelta(days=7)


def at(day: int, hour: int = 0, minute: int = 0) -> dt.datetime:
    """``day`` counts from 1 June 2026, so a week may run into July."""
    return dt.datetime(2026, 6, 1, hour, minute, tzinfo=UTC) + dt.timedelta(days=day - 1)


def known(start, end=None, **kw):
    return wp.KnownWeek(start=start, end=end or start + WEEK, **kw)


def periods(windows, *, start=at(1), end=at(60), oldest=None, anchor=None, fill=()):
    return wp.reset_periods(
        windows, range_start=start, range_end=end,
        oldest_usage=oldest, anchor=anchor, fill=fill)


def bounds(found):
    return [(p.start, p.end, p.source) for p in found.periods]


def test_an_early_reset_ends_the_week_where_the_next_one_starts():
    found = periods([known(at(8)), known(at(12))])
    assert bounds(found) == [
        (at(8), at(12), "reset"), (at(12), at(19), "reset")]


def test_a_week_ends_at_its_own_reset_and_leaves_the_gap_to_nobody():
    found = periods([known(at(1)), known(at(20))])
    assert bounds(found) == [
        (at(1), at(8), "reset"), (at(20), at(27), "reset")]


def test_a_cut_divides_only_the_time_its_window_owns():
    # The later window starts on day 5, so the cut of day 6 lies in time that
    # the first window no longer owns: it must not take that time back.
    found = periods([
        known(at(1), payload="a", cuts=((at(3), "a2"), (at(6), "a3"))),
        known(at(5), payload="b"),
    ])
    assert [(p.start, p.end, p.payload) for p in found.periods] == [
        (at(1), at(3), "a"), (at(3), at(5), "a2"), (at(5), at(12), "b")]


@pytest.mark.parametrize("cut", [at(1), at(8)])
def test_a_cut_on_a_bound_makes_no_empty_week(cut):
    found = periods([known(at(1), cuts=((cut, None),))])
    assert bounds(found) == [(at(1), at(8), "reset")]


def test_two_windows_with_one_start_give_one_week():
    found = periods([known(at(1), at(9)), known(at(1), at(8))])
    assert bounds(found) == [(at(1), at(9), "reset")]


def test_the_open_window_keeps_its_time_and_a_later_start_is_withheld():
    late = known(at(10), payload="late")
    found = periods([
        known(at(1)), late,
        known(at(7), payload="open", final=True, cuts=((at(11), "cut"),)),
    ])
    assert [(p.start, p.end, p.payload) for p in found.periods] == [
        (at(1), at(7), None), (at(7), at(11), "open"), (at(11), at(14), "cut")]
    assert found.withheld == ((late, "inside_current_window"),)


def test_an_unshown_window_claims_its_time_without_a_week():
    hidden = known(at(5), shown=False)
    found = periods([known(at(1)), hidden, known(at(20))])
    assert bounds(found) == [
        (at(1), at(5), "reset"), (at(20), at(27), "reset")]
    assert found.withheld == ((hidden, "ambiguous"),)


def test_steps_back_cover_the_oldest_usage_and_stop_there():
    found = periods([known(at(29))], start=at(-400), oldest=at(10))
    assert bounds(found) == [
        (at(8), at(15), "extrapolated"), (at(15), at(22), "extrapolated"),
        (at(22), at(29), "extrapolated"), (at(29), at(36), "reset")]


def test_the_range_bounds_the_steps_back_and_keeps_its_first_week_whole():
    found = periods([known(at(29))], start=at(17), oldest=at(2))
    assert [p.start for p in found.periods] == [at(15), at(22), at(29)]


def test_an_earlier_anchor_moves_the_steps_and_leaves_its_own_gap():
    found = periods([known(at(29))], oldest=at(9), anchor=at(20))
    assert bounds(found) == [
        (at(6), at(13), "extrapolated"), (at(13), at(20), "extrapolated"),
        (at(29), at(36), "reset")]


def test_an_anchor_alone_gives_steps_before_it_and_nothing_after():
    found = periods([], oldest=at(9), anchor=at(15))
    assert bounds(found) == [(at(8), at(15), "extrapolated")]


@pytest.mark.parametrize("windows, fill, expected", [
    # Before, between and after the recorded windows: a week of its own.
    ([at(20), at(40)], [at(8), at(30), at(50)], [
        (at(8), at(15), "f0"), (at(20), at(27), "k"), (at(30), at(37), "f1"),
        (at(40), at(47), "k"), (at(50), at(57), "f2")]),
    # Across the start and the end of a recorded window: only what is free.
    ([at(20)], [at(17), at(24)], [
        (at(17), at(20), "f0"), (at(20), at(27), "k"), (at(27), at(31), "f1")]),
    # Among themselves an early reset ends the earlier one.
    ([at(40)], [at(8), at(12)], [
        (at(8), at(12), "f0"), (at(12), at(19), "f1"), (at(40), at(47), "k")]),
    # 300 s from a recorded start: the same window, and the recorded one counts.
    ([at(20)], [at(19, 23, 55)], [(at(20), at(27), "k")]),
])
def test_a_lent_week_takes_only_time_that_no_recorded_week_owns(
    windows, fill, expected,
):
    found = periods(
        [known(start, payload="k") for start in windows],
        fill=[known(start, payload=f"f{i}") for i, start in enumerate(fill)])
    assert [(p.start, p.end, p.payload) for p in found.periods] == expected
    assert {p.source for p in found.periods} == {"reset"}


def test_a_lent_week_that_another_interrupts_keeps_both_parts_and_its_cut():
    # The recorded window owns day 10 to day 12; the cut of day 11 lies there.
    short = known(at(10), at(12), payload="k")
    found = periods([short], fill=[known(
        at(8), payload="f", cuts=((at(11), "f2"), (at(14), "f3")))])
    assert [(p.start, p.end, p.payload) for p in found.periods] == [
        (at(8), at(10), "f"), (at(10), at(12), "k"),
        (at(12), at(14), "f2"), (at(14), at(15), "f3")]


def test_the_open_week_ends_every_lent_week():
    found = periods(
        [known(at(20), payload="open", final=True)],
        fill=[known(at(18), payload="before"), known(at(22), payload="inside")])
    assert [(p.start, p.end, p.payload) for p in found.periods] == [
        (at(18), at(20), "before"), (at(20), at(27), "open")]


def test_steps_back_begin_before_the_earliest_lent_week():
    found = periods([known(at(40))], oldest=at(9), fill=[known(at(15))])
    assert bounds(found) == [
        (at(8), at(15), "extrapolated"), (at(15), at(22), "reset"),
        (at(40), at(47), "reset")]


def test_a_window_that_starts_after_the_cut_is_not_returned():
    found = periods([known(at(1)), known(at(8)), known(at(15))], end=at(8))
    assert [p.start for p in found.periods] == [at(1), at(8)]


@pytest.mark.parametrize("first_day, starts", [
    (0, [dt.date(2026, 3, 23), dt.date(2026, 3, 30)]),
    (6, [dt.date(2026, 3, 22), dt.date(2026, 3, 29), dt.date(2026, 4, 5)]),
])
def test_calendar_weeks_follow_the_civil_day_across_a_clock_change(first_day, starts):
    # Berlin moves to summer time on 29 March 2026.
    zone = ZoneInfo("Europe/Berlin")
    found = wp.calendar_periods(
        range_start=dt.datetime(2026, 3, 25, 12, tzinfo=UTC),
        range_end=dt.datetime(2026, 4, 5, 20, tzinfo=UTC),
        tz=zone, week_start_idx=first_day)
    local = [p.start.astimezone(zone) for p in found.periods]
    assert [value.date() for value in local] == starts
    assert {value.time() for value in local} == {dt.time(0)}
    assert all(a.end == b.start for a, b in zip(found.periods, found.periods[1:]))
    assert {p.source for p in found.periods} == {"calendar"}


def test_split_usage_places_each_call_once():
    found = periods([known(at(1), cuts=((at(3), None),)), known(at(20))])
    calls = [at(27), at(0), at(1), at(2, 23, 59), at(3), at(8), at(20)]
    owned, outside = wp.split_usage(found.periods, calls, at=lambda c: c)
    assert owned == [[at(1), at(2, 23, 59)], [at(3)], [at(20)]]
    assert outside == [at(0), at(8), at(27)]


def test_rows_are_the_weeks_with_usage_a_percent_or_the_present():
    # An unused old week is no row; the present week is one even at 0%.
    found = periods([known(at(1)), known(at(8)), known(at(15)), known(at(22))])
    assert wp.row_indexes(
        found.periods, used=[True, False, False, False],
        percents=[None, 0.0, 4.0, 0.0], instant=at(23)) == [0, 2, 3]
    assert wp.row_indexes(
        found.periods, used=[False] * 4, percents=[None] * 4,
        instant=at(40)) == []
