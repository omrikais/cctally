"""Exact sums of binary64 values for incremental read models (#862 §5.3).

Pure layer: no I/O, no imports from the product. A finite binary64 value is
``m * 2**e`` with ``e >= -1074``, so every finite sum is one Python integer
``n`` scaled by ``2**-1074`` and stays exact at any magnitude. A node is
rounded once, when it is published, by ``ExactSum.value``; an incremental
node equals the cold node because both hold the same integer.

Class counts make specials retractable: a leaf lane counts its ``+inf`` and
``-inf`` members, and a composite node (a sum over published, already rounded
child values) also counts the children that evaluated to NaN. A raw NaN never
reaches a leaf (SQLite stores NaN as NULL, which ``auto`` prices from tokens).

Two evaluation semantics, chosen per node by what the node is today:

* ``"fsum"`` reproduces CPython ``math.fsum`` precedence: both infinities ->
  ``ValueError`` (even beside a NaN); else a NaN -> NaN; else the infinity;
  else the correctly rounded total, and a total beyond the largest finite
  double raises ``OverflowError``. The one divergence (spec §4.2 item 6):
  ``fsum`` raises on an order-dependent *intermediate* overflow, while the
  exact sum returns the correctly rounded total in every order.
* ``"ieee"`` follows IEEE addition for a former left fold or builtin ``sum``:
  a NaN or both infinities -> NaN; one infinity -> it; a finite overflow
  rounds to the signed infinity.

A total of zero evaluates to ``+0.0``; a sign of zero is not tracked.

Encoding (``encode``/``decode``), version 1:

    byte 0      version (1)
    byte 1      flags: bit 0 = negative, bit 1 = class counts follow
    bytes 2-3   big-endian exponent: the trailing zero bits removed from |n|
    [counts]    when flag bit 1 is set: pos_inf, neg_inf, nan as unsigned
                LEB128 varints, in that order
    rest        big-endian magnitude |n| >> exponent (empty for zero)

Equal sums encode to equal bytes: the exponent is always the full trailing
zero count, zero is ``(flags 0, exponent 0, empty magnitude)``, and the count
block is present exactly when a count is nonzero.
"""
from __future__ import annotations

import contextvars
import math
from dataclasses import dataclass
from typing import Any, Iterable, Literal

ENCODING_VERSION = 1
SCALE_BITS = 1074

_FLAG_NEGATIVE = 0x01
_FLAG_COUNTS = 0x02
_MAX_EXPONENT = 0xFFFF


def _scaled(x: float) -> int:
    """The finite ``x`` as an exact integer multiple of ``2**-1074``."""
    numerator, denominator = x.as_integer_ratio()
    # The denominator is a power of two no larger than 2**1074.
    return numerator << (SCALE_BITS - (denominator.bit_length() - 1))


@dataclass(frozen=True)
class ExactSum:
    """An exact sum: finite total ``n * 2**-1074`` plus class counts."""

    n: int = 0
    pos_inf: int = 0
    neg_inf: int = 0
    nan: int = 0

    @classmethod
    def of(cls, values: Iterable[float]) -> "ExactSum":
        n = pos_inf = neg_inf = nan = 0
        for x in values:
            if type(x) is ExactFloat:
                exact = x.exact
                n += exact.n
                pos_inf += exact.pos_inf
                neg_inf += exact.neg_inf
                nan += exact.nan
                continue
            x = float(x)
            if math.isfinite(x):
                n += _scaled(x)
            elif math.isnan(x):
                nan += 1
            elif x > 0:
                pos_inf += 1
            else:
                neg_inf += 1
        return cls(n, pos_inf, neg_inf, nan)

    def _step(self, x: float, sign: int) -> "ExactSum":
        if type(x) is ExactFloat:
            return self + x.exact if sign > 0 else self - x.exact
        x = float(x)
        if math.isfinite(x):
            return ExactSum(self.n + sign * _scaled(x), self.pos_inf,
                            self.neg_inf, self.nan)
        if math.isnan(x):
            return ExactSum(self.n, self.pos_inf, self.neg_inf,
                            self.nan + sign)
        if x > 0:
            return ExactSum(self.n, self.pos_inf + sign, self.neg_inf,
                            self.nan)
        return ExactSum(self.n, self.pos_inf, self.neg_inf + sign, self.nan)

    def plus(self, x: float) -> "ExactSum":
        return self._step(x, 1)

    def minus(self, x: float) -> "ExactSum":
        return self._step(x, -1)

    def __add__(self, other: "ExactSum") -> "ExactSum":
        if not isinstance(other, ExactSum):
            return NotImplemented
        return ExactSum(self.n + other.n, self.pos_inf + other.pos_inf,
                        self.neg_inf + other.neg_inf, self.nan + other.nan)

    def __sub__(self, other: "ExactSum") -> "ExactSum":
        if not isinstance(other, ExactSum):
            return NotImplemented
        return ExactSum(self.n - other.n, self.pos_inf - other.pos_inf,
                        self.neg_inf - other.neg_inf, self.nan - other.nan)

    def value(self, semantics: Literal["fsum", "ieee"]) -> float:
        """The node's published value, rounded once under ``semantics``."""
        if semantics not in ("fsum", "ieee"):
            raise ValueError(f"unknown exact-sum semantics {semantics!r}")
        if self.pos_inf < 0 or self.neg_inf < 0 or self.nan < 0:
            raise ValueError("exact sum has a negative class count")
        both = self.pos_inf > 0 and self.neg_inf > 0
        if semantics == "fsum":
            if both:
                raise ValueError("-inf + inf in exact sum")
            if self.nan:
                return math.nan
        elif both or self.nan:
            return math.nan
        if self.pos_inf:
            return math.inf
        if self.neg_inf:
            return -math.inf
        try:
            # int / int true division is correctly rounded.
            return self.n / (1 << SCALE_BITS)
        except OverflowError:
            if semantics == "fsum":
                raise
            return math.inf if self.n > 0 else -math.inf


def _write_varint(out: bytearray, value: int) -> None:
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return


def _read_varint(blob: bytes, pos: int) -> "tuple[int, int]":
    value = shift = 0
    while True:
        if pos >= len(blob):
            raise ValueError("truncated exact-sum count")
        byte = blob[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def encode(s: ExactSum) -> bytes:
    """Serialize ``s`` (spec §5.3 encoding, version 1)."""
    if s.pos_inf < 0 or s.neg_inf < 0 or s.nan < 0:
        raise ValueError("cannot encode a negative class count")
    magnitude = abs(s.n)
    exponent = (magnitude & -magnitude).bit_length() - 1 if magnitude else 0
    if exponent > _MAX_EXPONENT:
        raise OverflowError("exact-sum exponent exceeds the encoding")
    magnitude >>= exponent
    flags = _FLAG_NEGATIVE if s.n < 0 else 0
    has_counts = bool(s.pos_inf or s.neg_inf or s.nan)
    if has_counts:
        flags |= _FLAG_COUNTS
    out = bytearray((ENCODING_VERSION, flags, exponent >> 8, exponent & 0xFF))
    if has_counts:
        for count in (s.pos_inf, s.neg_inf, s.nan):
            _write_varint(out, count)
    out += magnitude.to_bytes((magnitude.bit_length() + 7) // 8, "big")
    return bytes(out)


def decode(b: bytes) -> ExactSum:
    """Parse ``encode``'s bytes; malformed input raises ``ValueError``."""
    blob = bytes(b)
    if len(blob) < 4:
        raise ValueError("exact-sum encoding is too short")
    if blob[0] != ENCODING_VERSION:
        raise ValueError(f"unknown exact-sum encoding version {blob[0]}")
    flags = blob[1]
    if flags & ~(_FLAG_NEGATIVE | _FLAG_COUNTS):
        raise ValueError(f"unknown exact-sum flags {flags:#x}")
    exponent = (blob[2] << 8) | blob[3]
    pos = 4
    pos_inf = neg_inf = nan = 0
    if flags & _FLAG_COUNTS:
        pos_inf, pos = _read_varint(blob, pos)
        neg_inf, pos = _read_varint(blob, pos)
        nan, pos = _read_varint(blob, pos)
    magnitude = int.from_bytes(blob[pos:], "big") << exponent
    if flags & _FLAG_NEGATIVE:
        if not magnitude:
            raise ValueError("negative zero exact sum")
        magnitude = -magnitude
    return ExactSum(magnitude, pos_inf, neg_inf, nan)


# ── the dashboard's money arithmetic (spec §4.2 item 1, §5.3a) ─────────────
#
# A dashboard or TUI build publishes every former left-fold, builtin-`sum`
# and `fsum` money node as the exact sum of the node's members rounded once,
# with the tree's shape kept: a node rounded today is rounded at the same
# place and its parent sums the rounded children. The CLI kernels a build
# shares keep their own arithmetic byte for byte, so the choice is the
# caller's context, not the kernel's: `_cctally_read_model_query` turns it on
# for the whole of a build (with or without a matching cut, so the cold
# builder and the projection path round the same nodes), and every other
# caller (each CLI command, writers, the hook) keeps the default.

_EXACT_MONEY: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "cctally_exact_money", default=False)


def exact_money() -> bool:
    """True inside a dashboard/TUI build: money nodes are exact sums."""
    return _EXACT_MONEY.get()


def set_exact_money(on: bool = True):
    """Turn the exact money arithmetic on (or off) for the caller's context;
    returns the token ``reset_exact_money`` takes."""
    return _EXACT_MONEY.set(bool(on))


def reset_exact_money(token) -> None:
    _EXACT_MONEY.reset(token)


class ExactFloat(float):
    """A published value that still carries the exact sum it was rounded
    from: a projected contribution group standing as one entry (#862 T10).

    It is the float everywhere (comparison, arithmetic, JSON, ``float()``),
    so a consumer that does not know it sees exactly the rounded value; an
    exact money node (``money_add``, ``ExactSum.of``, ``money_fsum``) adds
    the carried sum instead, so a node over projected groups equals the
    same node over the groups' member entries bit for bit."""

    __slots__ = ("exact",)

    def __new__(cls, exact: ExactSum,
                semantics: Literal["fsum", "ieee"] = "ieee") -> "ExactFloat":
        self = super().__new__(cls, exact.value(semantics))
        self.exact = exact
        return self

    def __reduce__(self):
        # A copy or a pickle keeps the carried sum (#862 F12): the range
        # memo deep-copies prior folds that hold these, and a plain float
        # there would make the next exact node add the rounded value.
        return (_restore_exact_float, (float(self), self.exact))


def _restore_exact_float(value: float, exact: ExactSum) -> ExactFloat:
    """``ExactFloat.__reduce__``'s constructor: the published float as it
    was (never re-rounded) with its exact sum."""
    self = float.__new__(ExactFloat, value)
    self.exact = exact
    return self


def carried_float(x: object) -> float:
    """``float(x)``, except that a value carrying its exact sum keeps it
    (``ExactFloat``), so an adapter between entry shapes does not round a
    projected group's money back to a plain float before an exact node."""
    if type(x) is ExactFloat:
        return x
    return float(x)


def money_zero() -> "float | ExactSum":
    """A node's empty accumulator: an ``ExactSum`` in exact arithmetic, else
    the ``0.0`` today's left fold starts from."""
    return ExactSum() if _EXACT_MONEY.get() else 0.0


def money_add(acc: "Any", x: float) -> "Any":
    """``acc + x``: the exact step for an ``ExactSum`` accumulator, the float
    addition (today's ``+=``) otherwise. The accumulator's type, fixed when
    it was created, decides, so a node never mixes the two."""
    if type(acc) is ExactSum:
        return acc.plus(x)
    return acc + x


def money_value(acc: "Any", semantics: Literal["fsum", "ieee"] = "ieee"
                ) -> float:
    """The node's published value: an ``ExactSum`` rounded once under
    ``semantics`` (``"ieee"`` for a former left fold or builtin ``sum``),
    a float accumulator as it is."""
    if type(acc) is ExactSum:
        return acc.value(semantics)
    return acc


def money_fsum(values: Iterable[float]) -> float:
    """An ``fsum`` node in exact arithmetic: ``math.fsum``'s value and
    exceptions, except that an order-dependent *intermediate* overflow
    yields the correctly rounded total (spec §4.2 item 6)."""
    members = list(values)
    if any(type(x) is ExactFloat for x in members):
        return ExactSum.of(members).value("fsum")
    try:
        return math.fsum(members)
    except OverflowError:
        return ExactSum.of(members).value("fsum")


def node_fsum(values: Iterable[float]) -> float:
    """An ``fsum`` node: ``money_fsum`` inside a dashboard/TUI build,
    ``math.fsum`` everywhere else."""
    if _EXACT_MONEY.get():
        return money_fsum(values)
    return math.fsum(values)
