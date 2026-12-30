"""Pure read-model kernel: time keys, slots, windows, contributions (#862).

Detects: a time key that orders stored timestamp text instead of instants
(``12:00:00Z`` sorts after ``12:00:00.5Z`` as text), a display day that does
not fall on slot boundaries (so a whole day would be read from base rows), a
window decomposition that drops or double-counts a row exactly at an edge, a
moving edge that admits or removes the wrong endpoint for its convention, a
Codex cache split that is not normalized per entry, and a contribution whose
money lanes differ from the product's own per-entry pricing kernels.
"""
from __future__ import annotations

import datetime as dt
import math
from zoneinfo import ZoneInfo

import pytest

import _lib_read_models as rm
from _lib_exact_sum import ExactSum

UTC = dt.timezone.utc
S = rm.SLOT_SECONDS * 1_000_000


def _us(text: str) -> int:
    return rm.parse_ts_us(text)


def test_constants():
    assert rm.SLOT_SECONDS == 900
    assert rm.PROJECTION_FORMAT >= 1 and rm.KERNEL_VERSION >= 1


@pytest.mark.parametrize(
    "spellings",
    [
        ("2026-03-01T12:00:00Z", "2026-03-01T12:00:00+00:00",
         "2026-03-01T12:00:00.000000Z", "2026-03-01T14:00:00+02:00"),
        ("2026-03-01T12:00:00.5Z", "2026-03-01T12:00:00.500000+00:00"),
    ],
)
def test_ts_us_is_spelling_independent(spellings):
    assert len({_us(s) for s in spellings}) == 1


def test_ts_us_orders_instants_not_text():
    whole, fractional = "2026-03-01T12:00:00Z", "2026-03-01T12:00:00.5Z"
    assert whole > fractional  # text order is wrong
    assert _us(whole) < _us(fractional)
    assert _us(fractional) - _us(whole) == 500_000
    assert _us("1970-01-01T00:00:00Z") == 0
    assert _us("1969-12-31T23:59:59.999999Z") == -1


def test_slot_of_floors():
    assert rm.slot_of(0) == 0
    assert rm.slot_of(S - 1) == 0
    assert rm.slot_of(S) == 1
    assert rm.slot_of(-1) == -1
    assert rm.slot_of(_us("2026-03-01T12:14:59.999999Z")) == rm.slot_of(
        _us("2026-03-01T12:00:00Z"))


@pytest.mark.parametrize(
    ("zone", "day"),
    [
        ("America/New_York", dt.date(2026, 3, 8)),   # spring forward
        ("America/New_York", dt.date(2026, 11, 1)),  # fall back
        ("Europe/London", dt.date(2026, 3, 29)),
        ("Australia/Lord_Howe", dt.date(2026, 4, 5)),  # 30-minute DST
        ("Asia/Kathmandu", dt.date(2026, 6, 1)),  # +05:45
        ("Pacific/Chatham", dt.date(2026, 4, 5)),  # +13:45 -> +12:45
    ],
)
def test_display_days_fall_on_slot_boundaries(zone, day):
    """A display day, DST transition days included, is whole slots only."""
    tz = ZoneInfo(zone)
    start = dt.datetime.combine(day, dt.time.min, tzinfo=tz).astimezone(UTC)
    end = dt.datetime.combine(
        day + dt.timedelta(days=1), dt.time.min, tzinfo=tz).astimezone(UTC)
    start_us = _us(start.isoformat())
    end_us = _us(end.isoformat())
    assert start_us % S == 0 and end_us % S == 0
    plan = rm.decompose_window(start_us, end_us, start_incl=True,
                               end_incl=False)
    assert plan.edges == ()
    assert len(plan.complete_slots) * S == end_us - start_us


def _members(plan: "rm.WindowPlan", points):
    """Which of ``points`` the plan admits, each counted once."""
    seen = []
    for p in points:
        hits = (1 if rm.slot_of(p) in plan.complete_slots else 0) + sum(
            1 for e in plan.edges if e.contains(p))
        assert hits <= 1, f"{p} admitted twice"
        if hits:
            seen.append(p)
    return seen


@pytest.mark.parametrize("start_incl", [True, False])
@pytest.mark.parametrize("end_incl", [True, False])
@pytest.mark.parametrize(
    ("start", "end"),
    [
        (3 * S + 7, 9 * S - 5),  # partial slots at both ends
        (3 * S, 9 * S),  # exactly on boundaries
        (3 * S + 1, 3 * S + 99),  # inside one slot
        (3 * S - 1, 3 * S + 1),  # straddling one boundary
        (5 * S, 5 * S),  # a single instant
    ],
)
def test_decompose_window_admits_exactly_the_interval(start, end, start_incl,
                                                       end_incl):
    plan = rm.decompose_window(start, end, start_incl=start_incl,
                               end_incl=end_incl)
    points = sorted({start - 1, start, start + 1, end - 1, end, end + 1,
                     *range(start - S, end + S + 1, S // 4),
                     *(k * S for k in range(2, 11)),
                     *(k * S - 1 for k in range(2, 11))})

    def inside(p):
        lo = p >= start if start_incl else p > start
        hi = p <= end if end_incl else p < end
        return lo and hi

    assert _members(plan, points) == [p for p in points if inside(p)]
    for e in plan.edges:  # an edge never spans a whole slot
        assert e.hi_us - e.lo_us <= S


def test_decompose_empty_window():
    plan = rm.decompose_window(10, 10, start_incl=False, end_incl=True)
    assert plan.complete_slots == range(0) or len(plan.complete_slots) == 0
    assert plan.edges == ()
    assert rm.decompose_window(20, 10, start_incl=True,
                               end_incl=True).edges == ()


@pytest.mark.parametrize(
    ("end", "inclusive", "expected"),
    [
        # inclusive end (<= now) admits (t0, t1]
        (True, True, rm.EdgeRange(100, 200, False, True)),
        # exclusive end (< now) admits [t0, t1)
        (True, False, rm.EdgeRange(100, 200, True, False)),
        # inclusive start (>= s) removes [s0, s1)
        (False, True, rm.EdgeRange(100, 200, True, False)),
        # exclusive start (> s) removes (s0, s1]
        (False, False, rm.EdgeRange(100, 200, False, True)),
    ],
)
def test_edge_advance_conventions(end, inclusive, expected):
    got = rm.edge_advance(100, 200, end=end, inclusive=inclusive)
    assert got == expected
    # Rows exactly at both instants: each lands on exactly one side.
    assert got.contains(100) is expected.lo_incl
    assert got.contains(200) is expected.hi_incl
    assert got.contains(150)
    # The crossed set equals the window difference, row by row.
    for row in (99, 100, 101, 199, 200, 201):
        if end:
            before = row <= 100 if inclusive else row < 100
            after = row <= 200 if inclusive else row < 200
        else:
            before = row >= 100 if inclusive else row > 100
            after = row >= 200 if inclusive else row > 200
        assert got.contains(row) is (before != after), row


def test_edge_advance_no_move_and_backwards():
    assert rm.edge_advance(5, 5, end=True, inclusive=True) is None
    with pytest.raises(ValueError):
        rm.edge_advance(5, 4, end=True, inclusive=True)


def test_outward_text_bounds_cover_every_spelling():
    lo_us = _us("2026-03-01T12:00:00.250000Z")
    hi_us = _us("2026-03-01T12:30:00Z")
    lo_text, hi_text = rm.outward_text_bounds(lo_us, hi_us)
    for spelling in ("2026-03-01T12:00:00.250000Z",
                     "2026-03-01T12:00:00.25+00:00",
                     "2026-03-01T12:30:00Z", "2026-03-01T12:30:00+00:00",
                     "2026-03-01T12:30:00.000000Z"):
        assert lo_text <= spelling <= hi_text, spelling


class _FakePricing:
    """Records each call so the test proves lanes come from the kernels."""

    def __init__(self):
        self.calls = []

    def claude_cost(self, model, usage, mode, cost_usd, *, request_at):
        self.calls.append(("claude", mode))
        if mode == "display":
            return cost_usd if cost_usd is not None else 0.0
        if mode == "auto" and cost_usd is not None:
            return cost_usd
        return usage["input_tokens"] * 1e-6 + usage["output_tokens"] * 2e-6

    def claude_is_priced(self, model):
        return model != "mystery"

    def claude_cache_dollars(self, model, create, read, *, input_tokens,
                             cache_1h_tokens, speed, request_at):
        return (read * 1e-7, create * 3e-8, read * 1e-7 - create * 3e-8)

    def codex_cost(self, model, input_tokens, cached, output, reasoning,
                   speed):
        base = max(0, input_tokens - cached) * 1e-6 + output * 4e-6
        return base * (2.0 if speed == "fast" else 1.0)

    def codex_is_fallback(self, model):
        return model == "gpt-unknown"


CLAUDE_ROW = {
    "id": 41, "source_path": "/p/a.jsonl", "line_offset": 9,
    "timestamp_utc": "2026-03-01T12:07:00.5Z", "msg_id": "m", "req_id": "r",
    "model": "claude-x", "account_key": None, "input_tokens": 10,
    "output_tokens": 20, "cache_read_tokens": 30, "cache_create_tokens": 40,
    "cache_create_5m_tokens": 15, "cache_create_1h_tokens": 25,
    "speed": None, "cost_usd_raw": None,
}


def test_claude_contrib_key_and_measures():
    pricing = _FakePricing()
    key, m = rm.claude_contrib(CLAUDE_ROW, pricing)
    ts = _us(CLAUDE_ROW["timestamp_utc"])
    assert key == rm.ClaudeContribKey(
        provider="claude", root_key=rm.NOT_APPLICABLE, path_absolute=1,
        source_path="/p/a.jsonl", conversation_key=rm.NOT_APPLICABLE,
        slot=rm.slot_of(ts), account_key=rm.UNKNOWN, model="claude-x",
        speed=rm.UNKNOWN)
    assert m.count == 1
    assert m.first == m.last == (ts, 41)
    assert m.tokens == {"input": 10, "output": 20, "cache_read": 30,
                        "cache_create": 40, "cache_create_5m": 15,
                        "cache_create_1h": 25}
    assert m.raw_cost_count == 0 and m.fallback_priced == 0
    calc = 10 * 1e-6 + 20 * 2e-6
    assert m.money["calculate"] == ExactSum.of([calc])
    assert m.money["auto"] == ExactSum.of([calc])
    assert m.money["display"] == ExactSum.of([0.0])
    assert m.money["cache_saved"] == ExactSum.of([30 * 1e-7])
    assert m.money["cache_wasted"] == ExactSum.of([40 * 3e-8])
    assert m.money["cache_net"] == ExactSum.of([30 * 1e-7 - 40 * 3e-8])


@pytest.mark.parametrize("raw", [0.25, math.inf, -0.5])
def test_claude_retained_raw_cost_wins_in_auto(raw):
    row = dict(CLAUDE_ROW, cost_usd_raw=raw, model="mystery", speed="fast",
               account_key="acct")
    key, m = rm.claude_contrib(row, _FakePricing())
    assert key.account_key == "acct" and key.speed == "fast"
    assert m.raw_cost_count == 1 and m.fallback_priced == 1
    assert m.money["auto"] == ExactSum.of([raw])
    assert m.money["display"] == ExactSum.of([raw])


CODEX_ROW = {
    "id": 7, "source_root_key": "root-a", "service_tier": None, "source_path": "rel/x.jsonl",
    "line_offset": 3, "conversation_key": "conv-1", "session_id": "s",
    "account_key": "acct", "timestamp_utc": "2026-03-01T00:00:00+00:00",
    "model": "gpt-5", "input_tokens": 100, "cached_input_tokens": 150,
    "output_tokens": 5, "reasoning_output_tokens": 2, "total_tokens": 105,
}


@pytest.mark.parametrize(
    ("cached", "clamped", "uncached"), [(150, 100, 0), (0, 0, 100)])
def test_codex_cache_split_is_per_entry(cached, clamped, uncached):
    row = dict(CODEX_ROW, cached_input_tokens=cached)
    key, m = rm.codex_contrib(row, _FakePricing())
    assert m.tokens["cached_clamped"] == clamped
    assert m.tokens["uncached"] == uncached
    assert m.tokens["cached_input"] == cached
    assert m.tokens["reported_total"] == 105


def test_mixed_tiers_share_one_group_but_save_and_spend_at_each_request_rate():
    pricing = rm.default_pricing()
    row = dict(CODEX_ROW, input_tokens=100000, cached_input_tokens=40000,
               output_tokens=20000, total_tokens=120000)
    key, first = rm.codex_contrib(dict(row, service_tier="standard"), pricing)
    other, last = rm.codex_contrib(dict(row, id=8, service_tier="fast"), pricing)
    assert key == other
    amounts = first.plus(last).money
    for lane, scale in (("standard", 2), ("auto", 3), ("fast", 4)):
        assert amounts[lane].value("fsum") == pytest.approx(0.28 * scale)
        assert amounts[f"cache_saved_{lane}"].value("fsum") == pytest.approx(0.045 * scale)


def test_codex_contrib_key_and_lanes():
    pricing = _FakePricing()
    key, m = rm.codex_contrib(
        dict(CODEX_ROW, source_root_key=None, conversation_key=None,
             model="gpt-unknown"), pricing)
    assert key == rm.CodexContribKey(
        provider="codex", root_key=rm.UNKNOWN, path_absolute=0,
        source_path="rel/x.jsonl", conversation_key=rm.UNKNOWN,
        slot=rm.slot_of(_us(CODEX_ROW["timestamp_utc"])), account_key="acct",
        model="gpt-unknown", speed=rm.NOT_APPLICABLE)
    assert m.fallback_priced == 1
    assert m.money["standard"] == ExactSum.of([5 * 4e-6])
    assert m.money["fast"] == ExactSum.of([2 * 5 * 4e-6])


def test_measures_plus_merges_lanes_and_witnesses():
    pricing = _FakePricing()
    _, a = rm.claude_contrib(CLAUDE_ROW, pricing)
    _, b = rm.claude_contrib(
        dict(CLAUDE_ROW, id=40, timestamp_utc="2026-03-01T12:01:00Z"),
        pricing)
    merged = a.plus(b)
    assert merged.count == 2
    assert merged.first == (_us("2026-03-01T12:01:00Z"), 40)
    assert merged.last == a.last
    assert merged.tokens["input"] == 20
    assert merged.money["calculate"] == a.money["calculate"] + b.money[
        "calculate"]


def test_default_pricing_lanes_equal_the_product_kernels():
    """The production binding reuses the product's per-entry kernels."""
    import _lib_pricing as pr
    pricing = rm.default_pricing()
    row = dict(CLAUDE_ROW, model="claude-sonnet-4-5")
    _, m = rm.claude_contrib(row, pricing)
    usage = pr.claude_usage_dict(
        cache_1h_tokens=25, speed=None, input_tokens=10, output_tokens=20,
        cache_creation_tokens=40, cache_read_tokens=30)
    expected = pr._calculate_entry_cost(
        row["model"], usage, "calculate", None, request_at=None)
    assert m.money["calculate"].value("fsum") == expected
    _, c = rm.codex_contrib(CODEX_ROW, pricing)
    assert c.money["fast"].value("fsum") == pr._calculate_codex_entry_cost(
        "gpt-5", 100, 150, 5, 2, "fast")


_IN_ERA = "2026-08-04T12:07:00.5Z"     # inside the `opus-5` era
_PRE_ERA = "2026-03-01T12:07:00.5Z"    # before every coefficient era


@pytest.mark.parametrize(("create", "one_hour", "passes"), [
    (40, None, False),   # split unknown: 1-hour NULL with a positive total
    (40, 41, False),     # malformed: 1-hour part above the whole total
    (40, 40, True),      # the whole total is 1-hour writes
    (0, None, True),     # no cache writes: a NULL 1-hour part is zero
    (40, 25, True),
], ids=["null-1h", "1h-above-total", "1h-equals-total", "total-0",
        "split"])
@pytest.mark.parametrize("stamp", [_IN_ERA, _PRE_ERA],
                         ids=["in-era", "pre-era"])
def test_claude_calibration_lanes_follow_the_per_entry_split_filter(
        create, one_hour, passes, stamp):
    """#862 T9 calibration lanes hold only entries the calibration's own
    per-entry filter (`token_class_units`) keeps, with its class quantities
    and, under the entry's covering era, its weighted units. Detects: a lane
    that sums an entry the calibration withholds (a summed-lane filter
    cannot drop it later), a class quantity or weighted unit that differs
    from the product's kernel, or units weighted outside the covering era."""
    import _lib_quota_model as qm
    row = dict(CLAUDE_ROW, timestamp_utc=stamp, cache_create_tokens=create,
               cache_create_1h_tokens=one_hour)
    _, m = rm.claude_contrib(row, _FakePricing())
    lanes = {name: value for name, value in m.money.items()
             if rm.is_calibration_lane(name)}
    if not passes:
        assert lanes == {}
        return
    record = qm.EntryRecord(
        at=dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")),
        model="claude-x", fresh=10, output=20, cache_create_total=create,
        cache_1h=one_hour, cache_read=30)
    classes = qm.token_class_units(record)
    expected = {rm.CALIBRATION_COUNT_LANE: ExactSum.of([1.0])}
    expected.update({rm.calibration_class_lane(name): ExactSum.of([qty])
                     for name, qty in classes.items()})
    era = qm.era_for_instant(record.at)
    if era is not None:
        expected[rm.calibration_units_lane(era.id)] = ExactSum.of(
            [qm.weighted_units(record, era)])
    assert lanes == expected


def test_lane_map_encoding_round_trips():
    lanes = {"auto": ExactSum.of([0.1, 0.2]), "calculate": ExactSum(),
             "display": ExactSum.of([math.inf])}
    blob = rm.encode_lanes(lanes)
    assert rm.decode_lanes(blob) == lanes
    assert rm.encode_lanes(dict(reversed(list(lanes.items())))) == blob
