"""Exact sums for incremental read models (#862 spec §5.3, §4.2 item 6).

Detects: an incremental money node that drifts from the cold build by a ULP
(a float accumulator instead of an exact one), a retraction that leaves a
residue or loses an infinity, an ``fsum`` node whose special-value precedence
differs from CPython's (``ValueError`` on both infinities even beside a NaN),
a left-fold node that raises instead of saturating, and an encoding that does
not round-trip the integers a long history accumulates.
"""
from __future__ import annotations

import math
import random
import struct

import pytest

from _lib_exact_sum import ExactSum, decode, encode

INF = math.inf
NAN = math.nan
TINY = 5e-324  # the smallest subnormal, 2**-1074
MAX = 1.7976931348623157e308


def _random_doubles(rng: random.Random, n: int) -> "list[float]":
    out = []
    for _ in range(n):
        kind = rng.random()
        if kind < 0.15:
            # Subnormals and values near them.
            out.append(rng.choice((1, -1)) * rng.randint(1, 1 << 52) * TINY)
        elif kind < 0.3:
            # Raw bit patterns over the whole finite range (well inside it so
            # partial sums stay finite for the fsum comparison).
            bits = rng.getrandbits(64)
            value = struct.unpack("<d", struct.pack("<Q", bits))[0]
            if math.isfinite(value) and abs(value) < 1e300:
                out.append(value)
            else:
                out.append(rng.uniform(-1e6, 1e6))
        elif kind < 0.6:
            out.append(rng.uniform(-1.0, 1.0) * 10 ** rng.randint(-12, 12))
        else:
            out.append(round(rng.uniform(0, 3), 8))
    # Cancellation: add a few exact negations.
    for value in list(out[: n // 5]):
        out.append(-value)
    rng.shuffle(out)
    return out


@pytest.mark.parametrize("seed", range(12))
def test_value_equals_fsum_for_in_range_members_in_both_orders(seed):
    rng = random.Random(seed)
    values = _random_doubles(rng, 400)
    forward = ExactSum.of(values)
    backward = ExactSum.of(reversed(values))
    assert forward == backward
    assert forward.value("fsum") == math.fsum(values)
    assert forward.value("ieee") == math.fsum(values)


@pytest.mark.parametrize("seed", range(6))
def test_incremental_plus_minus_equals_cold(seed):
    """Detects an incremental node that differs from the cold node after
    inserts and retractions in arbitrary order."""
    rng = random.Random(1000 + seed)
    kept = _random_doubles(rng, 200)
    removed = _random_doubles(rng, 100)
    acc = ExactSum()
    mixed = [(v, True) for v in kept] + [(v, False) for v in removed]
    rng.shuffle(mixed)
    for value, _ in mixed:
        acc = acc.plus(value)
    for value in removed:
        acc = acc.minus(value)
    assert acc == ExactSum.of(kept)
    assert acc.value("fsum") == math.fsum(kept)


def test_composition_operators():
    a = ExactSum.of([0.1, 0.2, INF])
    b = ExactSum.of([0.3, -INF])
    assert a + b == ExactSum.of([0.1, 0.2, INF, 0.3, -INF])
    assert (a + b) - b == a
    assert ExactSum() + ExactSum() == ExactSum()


@pytest.mark.parametrize(
    ("members", "expected"),
    [
        ([-1.0, -(2.0 ** -53), 1.0], -(2.0 ** -53)),  # left fold gives 0.0
        ([1e308, 1e308, -1e308, -1e308], 0.0),  # fsum raises intermediately
        ([0.1] * 10, 1.0),
        ([TINY, TINY, -TINY], TINY),
        ([], 0.0),
    ],
)
def test_correctly_rounded_finite_totals(members, expected):
    total = ExactSum.of(members)
    assert total.value("fsum") == expected
    assert total.value("ieee") == expected


def test_overflow_differs_by_semantics():
    total = ExactSum.of([MAX, MAX])
    with pytest.raises(OverflowError):
        total.value("fsum")
    assert total.value("ieee") == INF
    assert ExactSum.of([-MAX, -MAX]).value("ieee") == -INF


@pytest.mark.parametrize(
    ("members", "fsum_expect", "ieee_expect"),
    [
        ([1.0, INF], INF, INF),
        ([1.0, -INF], -INF, -INF),
        ([INF, INF, -1.0], INF, INF),
        ([INF, -INF], ValueError, "nan"),
        ([INF, -INF, NAN], ValueError, "nan"),
        ([NAN, 1.0], "nan", "nan"),
        ([NAN, INF], "nan", "nan"),
    ],
)
def test_special_precedence_matches_cpython(members, fsum_expect, ieee_expect):
    """The fsum leg mirrors math.fsum's precedence exactly."""
    total = ExactSum.of(members)
    if fsum_expect is ValueError:
        with pytest.raises(ValueError):
            math.fsum(members)
        with pytest.raises(ValueError):
            total.value("fsum")
    elif fsum_expect == "nan":
        assert math.isnan(math.fsum(members))
        assert math.isnan(total.value("fsum"))
    else:
        assert math.fsum(members) == fsum_expect
        assert total.value("fsum") == fsum_expect
    got = total.value("ieee")
    if ieee_expect == "nan":
        assert math.isnan(got)
    else:
        assert got == ieee_expect


def test_composite_with_nan_child_and_its_retraction():
    """A composite over published children: a day that evaluates to NaN is a
    represented, retractable child (spec §5.3's two-day tree)."""
    day1 = ExactSum.of([1.0, INF, -INF])  # a former left fold: NaN
    day2 = ExactSum.of([2.0, INF])
    day1_value = day1.value("ieee")
    assert math.isnan(day1_value)
    footer = ExactSum.of([day1_value, day2.value("ieee")])
    assert math.isnan(footer.value("fsum"))
    # Retract the -inf entry: day 1 returns to +inf, the footer follows.
    day1_after = day1.minus(-INF)
    assert day1_after.value("ieee") == INF
    footer = footer.minus(day1_value).plus(day1_after.value("ieee"))
    assert footer.nan == 0
    assert footer.value("fsum") == INF
    # Retract both infinities: finite again.
    day1_final = day1_after.minus(INF)
    footer = (footer.minus(day1_after.value("ieee"))
              .plus(day1_final.value("ieee")))
    footer = footer.minus(INF).plus(day2.minus(INF).value("ieee"))
    assert footer.value("fsum") == 3.0


def test_negative_class_count_is_refused_at_evaluation():
    with pytest.raises(ValueError):
        ExactSum().minus(INF).value("fsum")


@pytest.mark.parametrize(
    "total",
    [
        ExactSum(),
        ExactSum.of([1.0]),
        ExactSum.of([-1.0]),
        ExactSum.of([TINY]),
        ExactSum.of([-TINY, 3.5]),
        ExactSum.of([MAX] * 7),
        ExactSum.of([-MAX] * 3),
        ExactSum(n=(2 ** 62) << 1074),
        ExactSum(n=-((2 ** 62) * 3 + 1) << 1074),
        ExactSum(n=(2 ** 62 - 1)),
        ExactSum.of([1.0, INF, INF, -INF]),
        ExactSum(nan=3, pos_inf=1),
        ExactSum(n=5, nan=200, neg_inf=70000),
    ],
)
def test_encoding_round_trips(total):
    blob = encode(total)
    assert isinstance(blob, bytes)
    assert blob[0] == 1  # the encoding version byte
    assert decode(blob) == total


def test_encoding_normalizes_trailing_zeros():
    """A value scaled by a large power of two encodes into few magnitude bytes,
    and equal sums always encode to equal bytes."""
    one = encode(ExactSum.of([1.0]))
    assert len(one) <= 5
    assert encode(ExactSum.of([0.5, 0.5])) == one


@pytest.mark.parametrize(
    "blob", [b"", b"\x02\x00\x00\x00", b"\x01\x00", b"\x01\x05\x00\x00\x01"])
def test_decode_refuses_malformed_bytes(blob):
    with pytest.raises(ValueError):
        decode(blob)


def test_negative_counts_are_not_encoded():
    with pytest.raises(ValueError):
        encode(ExactSum(pos_inf=-1))


@pytest.mark.parametrize("how", ["copy", "deepcopy", "pickle2", "pickle5"])
def test_a_carried_value_keeps_its_exact_sum_through_copies(how):
    """#862 F12: a projected group's money (``ExactFloat``) is copied by the
    dashboard's range memo (``copy.deepcopy`` of the prior fold) and may be
    pickled. Detects: a copy that rounds it back to a plain float, so a later
    exact node adds the rounded value instead of the carried sum and drifts
    from the cold build by the rounding residue."""
    import copy
    import pickle
    from _lib_exact_sum import ExactFloat
    carried = ExactFloat(ExactSum.of([1.0, 1e-17]), "ieee")
    assert float(carried) == 1.0  # the residue is invisible in the float
    holder = {"cost": carried}
    if how == "copy":
        got = copy.copy(carried)
    elif how == "deepcopy":
        got = copy.deepcopy(holder)["cost"]
    else:
        protocol = int(how[-1])
        got = pickle.loads(pickle.dumps(holder, protocol=protocol))["cost"]
    assert type(got) is ExactFloat
    assert float(got) == float(carried)
    assert got.exact == carried.exact
    assert ExactSum.of([got, -1.0]).value("ieee") == 1e-17
