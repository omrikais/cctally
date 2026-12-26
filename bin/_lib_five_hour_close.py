"""How a five-hour block closes at its window's end (#876), as pure functions.

A block closes `FIVE_HOUR_SETTLEMENT_SECONDS` after its reset with every
request its account's window owns, and the close carries a digest of each
request it counted, so no other block counts that request again.

Stdlib only; no I/O.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
from bisect import bisect_left
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

#: How long after a window's reset its block closes. Not the ten-minute key
#: jitter and not the alert settlement: it only bounds late finals.
FIVE_HOUR_SETTLEMENT_SECONDS = 600

#: A raw Claude usage observation's payload key. The journal's first
#: observation that carries it, whatever its value, dates the rule change.
CLOSE_POLICY_KEY = "five_hour_close_policy"
#: The same marker on a frozen status-line plan, inside `provenance.sevenDay`
#: so a previous release's strict plan validator still accepts the plan.
PLAN_CLOSE_POLICY_KEY = "fiveHourClosePolicy"
CLOSE_POLICY = 1

#: `costBasis` of a close whose totals run through the window's end.
COST_BASIS_WINDOW_END = "windowEnd"

_DOMAIN = b"cctally/five-hour-member/v1\0"
_MAX_WIDTH = 8
_MIN_WIDTH = 5


@dataclass(frozen=True)
class MemberSet:
    """The keyed requests one close counted: ``count`` of them, and the
    sorted digests of the newest that fitted, ``width`` bytes each."""

    width: int
    count: int
    digests: tuple[bytes, ...]

    @property
    def complete(self) -> bool:
        return len(self.digests) == self.count

    def holds(self, digest: bytes) -> bool:
        wanted = digest[:self.width]
        at = bisect_left(self.digests, wanted)
        return at < len(self.digests) and self.digests[at] == wanted


def member_digest(msg_id, req_id) -> bytes | None:
    """The full-width digest of a keyed request, or None for an unkeyed one
    (the cache never replaces an unkeyed entry, so it needs no digest)."""
    if msg_id is None or req_id is None:
        return None
    return hashlib.sha256(
        _DOMAIN + str(msg_id).encode() + b"\0" + str(req_id).encode()
    ).digest()[:_MAX_WIDTH]


def encode_members(members: MemberSet) -> dict:
    return {
        "width": members.width, "count": members.count,
        "digests": base64.b64encode(b"".join(members.digests)).decode("ascii")}


def split_digests(width: int, packed: bytes) -> tuple[bytes, ...]:
    return tuple(sorted(
        packed[at:at + width] for at in range(0, len(packed), width)))


def decode_members(value: object) -> MemberSet | None:
    """The membership a close carries, or None when it is missing or
    malformed; a damaged one is never read as a smaller one."""
    if not isinstance(value, dict):
        return None
    width, count, text = (
        value.get("width"), value.get("count"), value.get("digests"))
    if (type(width) is not int or not _MIN_WIDTH <= width <= _MAX_WIDTH
            or type(count) is not int or not isinstance(text, str)):
        return None
    try:
        packed = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(packed) % width or len(packed) // width > count:
        return None
    return MemberSet(width, count, split_digests(width, packed))


def fit_members(newest_first: Sequence[bytes],
                fits: Callable[[dict], bool]) -> dict | None:
    """The encoded membership ``fits`` accepts: all requests at the widest
    digest that fits, else the newest requests at the narrowest. None when not
    even an empty one fits."""
    count = len(newest_first)

    def encoded(width: int, kept: int) -> dict:
        return encode_members(MemberSet(width, count, tuple(sorted(
            digest[:width] for digest in newest_first[:kept]))))

    for width in range(_MAX_WIDTH, _MIN_WIDTH - 1, -1):
        document = encoded(width, count)
        if fits(document):
            return document
    low, high = 0, count
    if not fits(encoded(_MIN_WIDTH, 0)):
        return None
    while high - low > 1:
        middle = (low + high) // 2
        if fits(encoded(_MIN_WIDTH, middle)):
            low = middle
        else:
            high = middle
    return encoded(_MIN_WIDTH, low)


def is_due(resets_epoch: int, captured_epoch: int) -> bool:
    return captured_epoch - resets_epoch >= FIVE_HOUR_SETTLEMENT_SECONDS


def is_window_end_close(payload) -> bool:
    """Whether a journaled close's payload was made under the window-end
    rule."""
    pricing = payload.get("_pricing")
    return (payload.get("kind") == "five_hour_block_close"
            and payload.get("is_closed") == 1 and isinstance(pricing, dict)
            and pricing.get("costBasis") == COST_BASIS_WINDOW_END)


def cost_basis(is_closed: bool, pricing_provenance_json: str | None) -> str | None:
    """What a block's totals cover: a disclosure value, or None for a basis
    this version does not know."""
    if not is_closed:
        return "openLastObservation"
    if pricing_provenance_json is None:
        return "lastObservation"
    try:
        provenance = json.loads(pricing_provenance_json)
    except ValueError:
        return None
    if not isinstance(provenance, dict):
        return None
    if "costBasis" not in provenance:
        return "lastObservation"
    basis = provenance["costBasis"]
    return basis if basis == COST_BASIS_WINDOW_END else None


def partial_cost(basis: str | None, *, last_reading: str, reset: str,
                 active: bool) -> str | None:
    """Why a block's cost is not its window's whole cost: ``"cutoff"`` when it
    stops at a last reading before the reset, ``"pending"`` when the block is
    open but not the active one (its reset has passed, or a new window
    replaced it before the reset), else None."""
    if basis == "openLastObservation":
        return None if active else "pending"
    if basis == "lastObservation" and (
            dt.datetime.fromisoformat(last_reading.replace("Z", "+00:00"))
            < dt.datetime.fromisoformat(reset.replace("Z", "+00:00"))):
        return "cutoff"
    return None


def partial_cost_note(states: Iterable[str | None]) -> str | None:
    """The one note of a shared artifact that includes blocks in these
    `partial_cost` states."""
    states = set(states)
    said = [text for state, text in (
        ("cutoff", "count usage only up to the last usage reading"),
        ("pending", "are not settled yet")) if state in states]
    return f"Some block costs {' or '.join(said)}." if said else None
