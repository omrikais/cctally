"""Pure kernel of the incremental accounting read models (#862 §5.2-§5.4).

No I/O and no SQLite: time keys, slots, contribution keys and measures,
interval decomposition and moving-edge deltas. The owner (projection
maintenance) and the query module (assembly) share these so the cold build
and the incremental path compute every key and lane the same way.

* **Time keys.** Stored timestamp text mixes ``Z``, ``+00:00`` and optional
  fractions and has no chronological byte order (``12:00:00Z`` sorts after
  ``12:00:00.500000Z``). ``parse_ts_us`` parses once with the product's
  canonical parser (``_cctally_core.parse_iso_datetime``) into integer
  microseconds since the epoch, the only time key a projection stores.
* **Slots.** ``slot = floor(epoch_seconds / 900)``. Every modern display-zone
  offset is a multiple of 15 minutes, so local days and months (DST
  included) fall on slot boundaries.
* **Windows.** A window is complete slots plus at most two partial-slot edges,
  each read from base rows through ``outward_text_bounds`` (a text candidate
  range wide enough for every stored spelling) and then the exact
  ``EdgeRange.contains`` test on the parsed ``ts_us``.
* **Contributions.** ``claude_contrib``/``codex_contrib`` map one base row to
  its ``accounting_contrib`` key and its measures. Money lanes are exact sums
  of the product's own per-entry kernels (``PricingKernels``), so the
  published rounding happens once per node (§5.3a).

* **Calibration lanes** (kernel 2). The calibration drops an entry whose
  cache-write split is unknown or malformed (``token_class_units``: a NULL
  1-hour part with a positive total, or a 1-hour part above the total), so a
  summed token lane cannot reproduce it. Each Claude contribution therefore
  also carries, over the entries that filter keeps only, their count
  (``cal_n``), their raw token-class quantities (``cal_<class>``) and their
  weighted units under the entry's covering coefficient era
  (``cal_units@<era>``, absent before the first era). Era boundaries are UTC
  midnights, so no slot straddles two eras. They are exact lanes of the
  ``money`` lane map (§5.2), so no projection column carries them.

``KERNEL_VERSION`` covers keys, lanes and arithmetic; a change to any of them
is a new kernel, which re-enrols every consumer into a fresh generation.
Kernel 3 (#862 T10) adds the Codex cache-report saving, one exact lane per
speed (``cache_saved_standard``, ``cache_saved_fast``), priced by the kernel
the cold report shares (``_lib_pricing.codex_cache_saved_usd``): the saving
is not linear in a group's summed counters (each entry clamps its cached
input and picks its own long-context tier), so it is summed per entry.
Kernel 4 (#862 T10 I5e) admits a Codex row exactly when the cold readers'
own parsers accept it (``codex_row_usable``): an empty token, which kernel 3
priced as zero, and a timestamp without an offset, which it read as
host-local, contribute nothing, as a non-integer token does.
Kernel 5 (#862 FR-B) counts the refused Codex rows per identity and per hour
of their stored timestamp text (``CODEX_REFUSED_BUCKET_KIND``), so the
health partitions read counts instead of one row per refused entry, and
records in ``claude_path_state.has_file`` whether a Claude file row carries
a session id (2 when it does not), the Projects walk's session identity.
Kernel 6 (#862 F3, Amendment R5a) bounds the Claude publication reads by
their published inputs: a per raw-project slot rollup
(``CLAUDE_PROJECT_ROLLUP`` rows of ``accounting_rollup``, non-synthetic, the
project in ``root_key``), the project session membership keyed as the
Projects walk counts a session (its id, else the full path) over sortable
slot scopes (``slot_scope``), and the per UTC day account presence
(``CLAUDE_ACCOUNT_DAY_KIND``) a merged read seeks instead of enumerating
every account of the generation.
Kernel 7 (#862 F2, Amendment R5a) keeps each project rollup row's
witnesses as members (``CLAUDE_PROJECT_WITNESS_KIND``): every non-synthetic
contribution group's first and last witness under its project rollup key,
so a removed witness is re-sought with one seek of that key's members
instead of a walk over every other project's contributions in the same
Claude rollup key.

Kernel 8 (#862 F3, FR-D2) adds the same per UTC day account presence for
Codex (``CODEX_ACCOUNT_DAY_KIND``), so the merged Codex reads (the window
totals, the projected populations and the crossing intervals) seek only
the accounts with entries on the days they cover.

Kernel 9 (#1144 S1 §6.12) adds the Antigravity contribution
(``antigravity_contrib``): one ``antigravity_attempts`` row keyed by its
lineage root (``root_key``), conversation, slot and accepted model, with the
four priced lanes and thinking as raw token lanes and, as exact count lanes of
the ``money`` map, the visible-output sum, the six presence counts, the
verified attempts and their Total Tokens, and the unpriced, incompatible and
conflicting attempts, beside the priced and cache-read-savings nano-USD
lanes (``ExactSum(n = nano << SCALE_BITS)``). Its entry order is the
``ANTIGRAVITY_ENTRY_ORDER_KIND`` membership and its per UTC day account
presence ``ANTIGRAVITY_ACCOUNT_DAY_KIND``. Every Antigravity row carries every
one of those lanes, zero when it does not apply, so an incremental group and
a fresh one always hold the same lane set.

Kernel 10 (#1201) carries automatic cost and saving alongside the two
whole-tier comparisons. Each request selects its lanes before aggregation.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Callable, Mapping, NamedTuple

from _cctally_core import parse_iso_datetime
from _lib_exact_sum import SCALE_BITS, ExactSum, decode, encode
from _lib_pricing import codex_entry_speed

PROJECTION_FORMAT: int = 1
KERNEL_VERSION: int = 10
SLOT_SECONDS = 900

_US_PER_SECOND = 1_000_000
_SLOT_US = SLOT_SECONDS * _US_PER_SECOND
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
_ONE_US = dt.timedelta(microseconds=1)

#: Key sentinels. A key column of a ``WITHOUT ROWID`` primary key cannot be
#: NULL, so an unknown value is this explicit sentinel; a column that has no
#: meaning for a provider (Claude's root and conversation, Codex's speed) is
#: the other. Both start with the ASCII unit separator, which no stored path,
#: key, model or speed carries.
UNKNOWN = "\x1f?"
NOT_APPLICABLE = "\x1f-"


# ── time keys and slots ─────────────────────────────────────────────────────

def parse_ts_us(text: str) -> int:
    """Integer microseconds since the epoch of a stored timestamp."""
    parsed = parse_iso_datetime(str(text), "timestamp_utc")
    return (parsed - _EPOCH) // _ONE_US


def try_parse_ts_us(text: Any) -> "int | None":
    """``parse_ts_us``, or None for a timestamp the product cannot parse.

    The cold readers select entries by ``timestamp_utc`` text range and parse
    afterwards, so an empty or non-date timestamp is outside every range they
    query and the row contributes nothing; the projections exclude such a row
    the same way instead of failing on it (#862 P1-2). A digit-led invalid
    value inside a queried range (``2026-13-45T99:00:00Z``) is the one
    difference: the cold readers raise on it while the projections exclude
    it. Claude ingest parses every timestamp before storing it
    (``_lib_jsonl``'s ``bad-timestamp`` gate), so no such Claude row reaches
    the store."""
    if text is None:
        return None
    try:
        return parse_ts_us(text)
    except (TypeError, ValueError, OverflowError):
        return None


#: The ``accounting_membership`` kind of the Codex rows the cold readers
#: refuse (``codex_row_usable``): scope = the stored ``timestamp_utc`` text,
#: member = the entry id, so a window's refused rows are one range seek over
#: the scope under the cold health partitions' own text predicate.
CODEX_REFUSED_KIND = "codex_refused_entry"


#: The ``accounting_membership`` kind counting the refused Codex rows per
#: identity and per hour of their stored timestamp text (kernel 5): scope =
#: ``refused_bucket(timestamp_utc)``, member = ``refused_identity(root,
#: conversation, path)``, ``n`` = the rows. A window's refused rows are the
#: counts of the buckets it covers whole plus the ``CODEX_REFUSED_KIND`` rows
#: of at most two partial buckets, never one read per refused row.
CODEX_REFUSED_BUCKET_KIND = "codex_refused_bucket"
#: ``YYYY-MM-DDTHH``: a bucket holds every stored text starting with it; a
#: shorter text is a bucket of its own.
REFUSED_BUCKET_CHARS = 13


def refused_bucket(stamp: str) -> str:
    """The refused-row bucket of a stored ``timestamp_utc`` text."""
    return stamp[:REFUSED_BUCKET_CHARS]


def refused_bucket_upper(bucket: str) -> "str | None":
    """The least text above every text that starts with ``bucket`` (None
    when there is none)."""
    for i in range(len(bucket) - 1, -1, -1):
        code = ord(bucket[i])
        if code < 0x10FFFF:
            return bucket[:i] + chr(code + 1)
    return None


def refused_identity(root: Any, conversation: Any, path: Any) -> str:
    """The refused-row bucket member: the row's accounting identity, the
    stored values themselves (NULL as null), as compact JSON."""
    import json
    return json.dumps([root, conversation, path], ensure_ascii=False,
                      separators=(",", ":"))


def refused_identity_parts(member: str) -> "tuple[Any, Any, Any]":
    import json
    root, conversation, path = json.loads(member)
    return root, conversation, path


#: The ``accounting_membership`` kind naming, per ``<root>\x1f<session id>``
#: scope, every source path holding an entry of that session or a file alias
#: whose last session it is (``n`` = those entries plus that file row): the
#: accounting-session lookup of a session row's metadata fallback.
CODEX_SESSION_PATH_KIND = "codex_session_path"


def codex_row_usable(row: Mapping[str, Any]) -> bool:
    """Whether the cold Codex readers count ``row`` (a ``codex_session_entries``
    image by column name): their own timestamp and integer parsers
    (``_codex_accounting_row_usable``) accept its timestamp and its five
    token operands (#862 T10 I5e). A refused row contributes nothing to any
    cold figure and is counted as a malformed accounting row by the health
    partitions whose text range holds its timestamp; ``codex_contrib`` is
    only ever given a usable row, so a non-integer token never raises in the
    projector."""
    from _cctally_source_analytics import _codex_accounting_row_usable
    return bool(_codex_accounting_row_usable(
        row.get("timestamp_utc"), row.get("input_tokens"),
        row.get("cached_input_tokens"), row.get("output_tokens"),
        row.get("reasoning_output_tokens"), row.get("total_tokens")))


#: The ``accounting_rollup`` provider of the Claude per raw-project slot
#: rollup (kernel 6): the Claude rollup key with the path's raw
#: ``session_files.project_path`` (``UNKNOWN`` without one) in ``root_key``,
#: over non-synthetic entries only. The Projects readers and the cache
#: report's project partials read it instead of regrouping per-path
#: contributions; no reader of provider ``claude`` ever sees its rows.
CLAUDE_PROJECT_ROLLUP = "claude_project"
#: The ``accounting_membership`` kind of the Claude sessions per raw project
#: and slot: scope ``<project>\x1f<slot_scope(slot)>``, member the session
#: identity the Projects walk counts (``session_files.session_id`` when the
#: file row carries one, else the full source path, so two orphans sharing a
#: filename stay two sessions), ``n`` = its non-synthetic entries there.
CLAUDE_PROJECT_SESSION_KIND = "claude_project_session"
#: The ``accounting_membership`` kind of the accounts present per UTC day
#: (kernel 6): scope ``day_scope(day)``, member the entry's account key,
#: ``n`` = its Claude entries that day (``<synthetic>`` included).
CLAUDE_ACCOUNT_DAY_KIND = "claude_account_day"
#: The ``accounting_membership`` kind of the project rollup witnesses
#: (kernel 7): scope ``project_witness_scope`` (the project rollup key),
#: members ``project_witness_member`` of each non-synthetic contribution
#: group under it, its first witness (``F``) and its last (``L``), ``n = 1``.
#: The least ``F`` member is the row's first witness and the greatest ``L``
#: member its last.
CLAUDE_PROJECT_WITNESS_KIND = "claude_project_witness"

#: The ``accounting_membership`` kind of the Codex accounts present per UTC
#: day (kernel 8): scope ``day_scope(day)``, member the entry's projected
#: account key (the rollup's), ``n`` = its counted Codex entries that day.
CODEX_ACCOUNT_DAY_KIND = "codex_account_day"
#: The ``accounting_membership`` kind of the Antigravity accounts present per
#: UTC day (kernel 9): scope ``day_scope(day)``, member the account key
#: (``unattributed``), ``n`` = its counted attempts that day.
ANTIGRAVITY_ACCOUNT_DAY_KIND = "antigravity_account_day"
#: The ``accounting_membership`` kind holding the Antigravity entry order
#: (kernel 9): scope ``antigravity_order_scope`` (one contribution key),
#: member ``antigravity_order_member`` of each counted attempt in it, ``n = 1``.
#: A contribution's first witness is its least member and its last its
#: greatest, so a removed witness is re-sought with one seek. It is a
#: membership rather than a third ``*_entry_order`` table so a store without
#: Antigravity keeps the 054 table inventory byte for byte.
ANTIGRAVITY_ENTRY_ORDER_KIND = "antigravity_entry_order"
SLOTS_PER_DAY = 86_400 // SLOT_SECONDS
#: Scope keys hold slots and days as fixed-width offset decimals, so their
#: text order is their numeric order for every value above ``-_SCOPE_OFFSET``.
_SCOPE_OFFSET = 10 ** 15


def slot_scope(slot: int) -> str:
    """A slot as a sortable scope-key suffix."""
    return f"{int(slot) + _SCOPE_OFFSET:016d}"


def scope_slot(text: str) -> int:
    return int(text) - _SCOPE_OFFSET


def day_scope(day: int) -> str:
    """A UTC day number (``ts_us // DAY_US``) as a sortable scope key."""
    return f"{int(day) + _SCOPE_OFFSET:016d}"


#: Witness members hold ``ts_us`` and the entry id as fixed-width offset
#: decimals, so their text order is their ``(ts_us, id)`` order.
_WITNESS_OFFSET = 10 ** 18
_WITNESS_TAGS = {"first": "F", "last": "L"}


def project_witness_scope(account: str, slot: int, model: str, speed: str,
                          project: str, path_absolute: int) -> str:
    """The ``CLAUDE_PROJECT_WITNESS_KIND`` scope of one project rollup key
    (``project`` is the raw project, ``UNKNOWN`` without one)."""
    return "\x1f".join((str(account), slot_scope(slot), str(model),
                         str(speed), str(int(path_absolute)), str(project)))


def project_witness_member(which: str, witness: "tuple[int, int]",
                           path: str) -> str:
    """A contribution group's ``first`` or ``last`` witness as a member:
    the tag, then ``(ts_us, id)`` sortably, then the group's path."""
    ts_us, entry_id = witness
    return (f"{_WITNESS_TAGS[which]}{int(ts_us) + _WITNESS_OFFSET:020d}"
            f"\x1f{int(entry_id):020d}\x1f{path}")


def project_witness(member: str) -> "tuple[int, int]":
    """The ``(ts_us, id)`` a witness member holds."""
    ts_text, id_text, _path = member[1:].split("\x1f", 2)
    return int(ts_text) - _WITNESS_OFFSET, int(id_text)


def antigravity_order_scope(key: "AntigravityContribKey") -> str:
    """The ``ANTIGRAVITY_ENTRY_ORDER_KIND`` scope of one contribution key."""
    return "\x1f".join((str(key.root_key), str(key.conversation_key),
                         slot_scope(key.slot), str(key.account_key),
                         str(key.model), str(key.speed)))


def antigravity_order_member(witness: "tuple[int, int]") -> str:
    """An attempt's ``(ts_us, id)`` as a sortable order member."""
    ts_us, entry_id = witness
    return f"{int(ts_us) + _WITNESS_OFFSET:020d}\x1f{int(entry_id):020d}"


def antigravity_order_witness(member: str) -> "tuple[int, int]":
    ts_text, id_text = member.split("\x1f", 1)
    return int(ts_text) - _WITNESS_OFFSET, int(id_text)


def slot_of(ts_us: int) -> int:
    """The 15-minute slot holding ``ts_us`` (floor division)."""
    return ts_us // _SLOT_US


def slot_start_us(slot: int) -> int:
    return slot * _SLOT_US


def ts_from_us(ts_us: int) -> dt.datetime:
    """The aware UTC instant of ``ts_us``."""
    return _EPOCH + dt.timedelta(microseconds=ts_us)


def outward_text_bounds(lo_us: int, hi_us: int) -> "tuple[str, str]":
    """Whole-second SQL text bounds widened outward by one second.

    The candidate set ``timestamp_utc >= lo AND timestamp_utc <= hi`` is then
    a strict superset of the instants in ``[lo_us, hi_us]`` however a stored
    timestamp spells its offset or fraction (the dashboard's shared range
    contract); the exact comparison on ``parse_ts_us`` decides membership.
    """
    low = ts_from_us(lo_us).replace(microsecond=0) - dt.timedelta(seconds=1)
    high = ts_from_us(hi_us).replace(microsecond=0) + dt.timedelta(seconds=1)
    return low.isoformat(), high.isoformat()


# ── windows ─────────────────────────────────────────────────────────────────

class EdgeRange(NamedTuple):
    """An interval of ``ts_us`` with explicit endpoint inclusion."""

    lo_us: int
    hi_us: int
    lo_incl: bool
    hi_incl: bool

    def contains(self, ts_us: int) -> bool:
        lo = ts_us >= self.lo_us if self.lo_incl else ts_us > self.lo_us
        hi = ts_us <= self.hi_us if self.hi_incl else ts_us < self.hi_us
        return lo and hi

    def text_bounds(self) -> "tuple[str, str]":
        return outward_text_bounds(self.lo_us, self.hi_us)


class WindowPlan(NamedTuple):
    """Complete slots served by projections, edges read from base rows."""

    complete_slots: range
    edges: "tuple[EdgeRange, ...]"


def decompose_window(start_us: int, end_us: int, *, start_incl: bool,
                     end_incl: bool) -> WindowPlan:
    """Split a window into complete slots and at most two partial edges.

    Every instant of the window is admitted by exactly one part: a complete
    slot, or an edge, never both. An empty window has no part.
    """
    first = start_us if start_incl else start_us + 1
    last = end_us if end_incl else end_us - 1
    if first > last:
        return WindowPlan(range(0), ())
    k0 = -((-first) // _SLOT_US)  # first slot boundary at or after `first`
    k1 = (last + 1) // _SLOT_US  # last slot boundary at or before `last + 1`
    if k0 > k1:  # no slot boundary inside: one partial slot
        return WindowPlan(range(0), (
            EdgeRange(start_us, end_us, start_incl, end_incl),))
    edges = []
    if first < k0 * _SLOT_US:
        edges.append(EdgeRange(start_us, k0 * _SLOT_US, start_incl, False))
    if k1 * _SLOT_US <= last:
        edges.append(EdgeRange(k1 * _SLOT_US, end_us, True, end_incl))
    return WindowPlan(range(k0, k1), tuple(edges))


def edge_advance(old_us: int, new_us: int, *, end: bool,
                 inclusive: bool) -> "EdgeRange | None":
    """The rows a moving endpoint crosses (§5.4's four conventions).

    An inclusive end (``<= now``) advancing ``t0 -> t1`` admits ``(t0, t1]``;
    an exclusive end (``< now``) admits ``[t0, t1)``; an inclusive start
    (``>= s``) moving ``s0 -> s1`` removes ``[s0, s1)``; an exclusive start
    removes ``(s0, s1]``. ``None`` when the endpoint did not move. A backward
    move raises ``ValueError``: the caller recomputes the affected partial
    slot from base rows instead.
    """
    if new_us == old_us:
        return None
    if new_us < old_us:
        raise ValueError("a window endpoint moved backwards")
    if end:
        return EdgeRange(old_us, new_us, not inclusive, inclusive)
    return EdgeRange(old_us, new_us, inclusive, not inclusive)


# ── contributions ───────────────────────────────────────────────────────────

class ClaudeContribKey(NamedTuple):
    """``accounting_contrib`` key columns after ``generation`` (§5.2)."""

    provider: str
    root_key: str
    path_absolute: int
    source_path: str
    conversation_key: str
    slot: int
    account_key: str
    model: str
    speed: str


class CodexContribKey(NamedTuple):
    """``accounting_contrib`` key columns after ``generation`` (§5.2)."""

    provider: str
    root_key: str
    path_absolute: int
    source_path: str
    conversation_key: str
    slot: int
    account_key: str
    model: str
    speed: str


class AntigravityContribKey(NamedTuple):
    """``accounting_contrib`` key columns after ``generation`` (§5.2; #1144
    S1 §6.12 stored mapping)."""

    provider: str
    root_key: str
    path_absolute: int
    source_path: str
    conversation_key: str
    slot: int
    account_key: str
    model: str
    speed: str


CLAUDE_TOKEN_LANES = ("input", "output", "cache_read", "cache_create",
                      "cache_create_5m", "cache_create_1h")
CODEX_TOKEN_LANES = ("input", "cached_input", "output", "reasoning_output",
                     "reported_total", "cached_clamped", "uncached")
CLAUDE_MONEY_LANES = ("calculate", "auto", "display", "cache_saved",
                      "cache_wasted", "cache_net")
_CODEX_EFFECTIVE_SPEEDS = ("standard", "fast")
CODEX_MONEY_LANES = ("auto", *_CODEX_EFFECTIVE_SPEEDS)
#: The Codex cache-report saving per speed lane (kernel 3), extra lanes of the
#: ``money`` map beside ``CODEX_MONEY_LANES``.
CODEX_CACHE_SAVED_LANES = {speed: f"cache_saved_{speed}" for speed in CODEX_MONEY_LANES}

#: Antigravity raw token lanes (kernel 9): the four priced counters and
#: thinking, each summed over the attempts that report it (§6.8 presence).
ANTIGRAVITY_TOKEN_LANES = ("input", "output", "cache_create", "cache_read",
                           "thinking")
#: Antigravity exact count lanes of the ``money`` map (kernel 9, §6.12).
ANTIGRAVITY_VISIBLE_LANE = "visible_output"
ANTIGRAVITY_PRESENCE_LANES = ("present_input", "present_output",
                              "present_cache_create", "present_cache_read",
                              "present_thinking", "present_visible_output")
ANTIGRAVITY_COUNT_LANES = ("verified_attempts", "verified_total_tokens",
                           "unpriced_attempts", "incompatible_attempts",
                           "conflict_attempts")
#: Antigravity money lanes: exact integer nano-USD.
ANTIGRAVITY_PRICED_LANE = "priced_nano"
ANTIGRAVITY_READ_SAVINGS_LANE = "read_savings_nano"
ANTIGRAVITY_ACCOUNT = "unattributed"
ANTIGRAVITY_SPEED = "standard"


def exact_int(value: int) -> ExactSum:
    """An integer as an exact lane (``n = value << SCALE_BITS``)."""
    return ExactSum(n=int(value) << SCALE_BITS)


def exact_int_value(lane: ExactSum) -> int:
    """The integer an ``exact_int`` lane sum holds (exact: every addend is a
    whole multiple of ``2**SCALE_BITS``)."""
    n = int(lane.n)
    if n % (1 << SCALE_BITS):
        raise ValueError("lane does not hold an integer")
    return n >> SCALE_BITS


#: Calibration lanes (kernel 2): the count of entries the calibration's
#: per-entry split filter keeps, their raw token-class quantities and their
#: weighted units under the covering coefficient era.
CALIBRATION_PREFIX = "cal_"
CALIBRATION_COUNT_LANE = "cal_n"


def calibration_class_lane(token_class: str) -> str:
    """The lane of one raw token-class quantity (``_lib_quota_model``)."""
    return f"{CALIBRATION_PREFIX}{token_class}"


def calibration_units_lane(era_id: str) -> str:
    """The lane of the weighted units of entries covered by ``era_id``."""
    return f"{CALIBRATION_PREFIX}units@{era_id}"


def is_calibration_lane(name: str) -> bool:
    return name.startswith(CALIBRATION_PREFIX)


def calibration_lanes(ts_us: int, model: str, *, input_tokens: int,
                      output_tokens: int, cache_create: int,
                      cache_create_1h: Any, cache_read: int,
                      ) -> "dict[str, ExactSum]":
    """One entry's calibration lanes, or none when the calibration withholds
    it. The entry is the same ``EntryRecord`` ``_week_entry_records`` builds
    (the 1-hour part stays NULL when stored NULL), filtered and weighted by
    the quota kernel's own ``token_class_units`` and ``class_units``."""
    import _lib_quota_model as qm
    record = qm.EntryRecord(
        at=ts_from_us(ts_us), model=model, fresh=input_tokens,
        output=output_tokens, cache_create_total=cache_create,
        cache_1h=cache_create_1h, cache_read=cache_read)
    classes = qm.token_class_units(record)
    if classes is None:
        return {}
    lanes = {CALIBRATION_COUNT_LANE: ExactSum.of([1.0])}
    for name in qm.TOKEN_CLASSES:
        lanes[calibration_class_lane(name)] = ExactSum.of([classes[name]])
    era = qm.era_for_instant(record.at)
    if era is not None:
        lanes[calibration_units_lane(era.id)] = ExactSum.of(
            [qm.class_units(classes, era)])
    return lanes


@dataclass(frozen=True)
class Measures:
    """One contribution group's measures (§5.2 "Measures per contribution row").

    ``first``/``last`` are ``(ts_us, id)`` witnesses; ``tokens`` are integer
    lanes; ``money`` are exact lanes; ``raw_cost_count`` counts entries with a
    retained raw cost (Claude) and ``fallback_priced`` entries priced by a
    fallback (a Codex fallback card, or an unpriced Claude model).
    """

    count: int
    first: "tuple[int, int]"
    last: "tuple[int, int]"
    tokens: Mapping[str, int]
    money: Mapping[str, ExactSum]
    raw_cost_count: int = 0
    fallback_priced: int = 0

    def plus(self, other: "Measures") -> "Measures":
        """The group's measures with ``other``'s members added."""
        return Measures(
            count=self.count + other.count,
            first=min(self.first, other.first),
            last=max(self.last, other.last),
            tokens={k: self.tokens.get(k, 0) + other.tokens.get(k, 0)
                    for k in (*self.tokens, *(
                        k for k in other.tokens if k not in self.tokens))},
            money={k: self.money.get(k, ExactSum())
                   + other.money.get(k, ExactSum())
                   for k in (*self.money, *(
                       k for k in other.money if k not in self.money))},
            raw_cost_count=self.raw_cost_count + other.raw_cost_count,
            fallback_priced=self.fallback_priced + other.fallback_priced,
        )


@dataclass(frozen=True)
class PricingKernels:
    """The per-entry kernels a generation prices with (pinned per digest).

    ``default_pricing()`` binds the product's own kernels; tests inject
    recording doubles.
    """

    claude_cost: Callable[..., float]
    claude_is_priced: Callable[[str], bool]
    claude_cache_dollars: Callable[..., "tuple[float, float, float]"]
    codex_cost: Callable[..., float]
    codex_is_fallback: Callable[[str], bool]
    #: ``(model, input, cached, speed) -> float`` (kernel 3); ``None`` keeps
    #: the saving lanes out of a test's injected kernels.
    codex_cache_saved: "Callable[..., float] | None" = None
    #: ``(attempt) -> AntigravityPrice`` and ``(attempt) -> int | None``
    #: (kernel 9); ``None`` binds the production kernels
    #: (``_lib_pricing.price_antigravity_attempt`` and
    #: ``antigravity_cache_read_savings_nano``).
    antigravity_cost: "Callable[..., Any] | None" = None
    antigravity_read_savings: "Callable[..., Any] | None" = None


def default_pricing() -> PricingKernels:
    """The production kernels: ``_lib_pricing`` and ``_lib_cache_report``."""
    import _lib_cache_report as crk
    import _lib_pricing as pr

    def claude_cost(model, usage, mode, cost_usd, *, request_at):
        return pr._calculate_entry_cost(
            model, usage, mode, cost_usd, request_at=request_at)

    def claude_is_priced(model):
        return pr._resolve_model_pricing(model, warn=False) is not None

    def claude_cache_dollars(model, create, read, *, input_tokens,
                             cache_1h_tokens, speed, request_at):
        return crk._compute_entry_cache_dollars(
            model, create, read, input_tokens=input_tokens,
            pricing=pr.CLAUDE_MODEL_PRICING, cache_1h_tokens=cache_1h_tokens,
            speed=speed, request_at=request_at)

    def codex_cost(model, input_tokens, cached, output, reasoning, speed):
        return pr._calculate_codex_entry_cost(
            model, input_tokens, cached, output, reasoning, speed)

    def codex_cache_saved(model, input_tokens, cached, speed):
        return pr.codex_cache_saved_usd(model, input_tokens, cached, speed)

    return PricingKernels(
        claude_cost=claude_cost, claude_is_priced=claude_is_priced,
        claude_cache_dollars=claude_cache_dollars, codex_cost=codex_cost,
        codex_is_fallback=pr._is_codex_fallback,
        codex_cache_saved=codex_cache_saved)


def _key_text(value: Any) -> str:
    return UNKNOWN if value is None else str(value)


def _int(value: Any) -> int:
    return int(value or 0)


def path_absolute(source_path: Any) -> int:
    """``substr(CAST(source_path AS TEXT), 1, 1) = '/'`` (the root scope test)."""
    return 1 if source_path is not None and str(source_path)[:1] == "/" else 0


def claude_contrib(row: Mapping[str, Any], pricing: PricingKernels,
                   ) -> "tuple[ClaudeContribKey, Measures]":
    """The contribution of one ``session_entries`` row.

    ``row`` carries the §5.1 operand columns by name. Pricing follows
    ``iter_entries``: the usage dict is ``claude_usage_dict`` over the flat
    cache-creation count with the stored 1-hour split and speed, and ``auto``
    lets a retained ``cost_usd_raw`` win. The row's own time reaches each
    Claude kernel, because it can select the pricing card (#1231).
    """
    import _lib_pricing as pr

    request_at = row["timestamp_utc"]
    ts_us = parse_ts_us(request_at)
    model = str(row["model"])
    speed = row["speed"]
    raw = row["cost_usd_raw"]
    raw = None if raw is None else float(raw)
    create = _int(row["cache_create_tokens"])
    read = _int(row["cache_read_tokens"])
    input_tokens = _int(row["input_tokens"])
    h1 = row["cache_create_1h_tokens"]
    usage = pr.claude_usage_dict(
        cache_1h_tokens=h1, speed=speed, input_tokens=input_tokens,
        output_tokens=_int(row["output_tokens"]),
        cache_creation_tokens=create, cache_read_tokens=read)
    saved, wasted, net = pricing.claude_cache_dollars(
        model, create, read, input_tokens=input_tokens,
        cache_1h_tokens=h1, speed=speed, request_at=request_at)
    key = ClaudeContribKey(
        provider="claude", root_key=NOT_APPLICABLE,
        path_absolute=path_absolute(row["source_path"]),
        source_path=str(row["source_path"]),
        conversation_key=NOT_APPLICABLE, slot=slot_of(ts_us),
        account_key=_key_text(row["account_key"]), model=model,
        speed=_key_text(speed))
    witness = (ts_us, int(row["id"]))
    measures = Measures(
        count=1, first=witness, last=witness,
        tokens={
            "input": input_tokens,
            "output": _int(row["output_tokens"]),
            "cache_read": read,
            "cache_create": create,
            "cache_create_5m": _int(row["cache_create_5m_tokens"]),
            "cache_create_1h": _int(h1),
        },
        money={
            "calculate": ExactSum.of(
                [pricing.claude_cost(model, usage, "calculate", raw,
                                     request_at=request_at)]),
            "auto": ExactSum.of(
                [pricing.claude_cost(model, usage, "auto", raw,
                                     request_at=request_at)]),
            "display": ExactSum.of(
                [pricing.claude_cost(model, usage, "display", raw,
                                     request_at=request_at)]),
            "cache_saved": ExactSum.of([saved]),
            "cache_wasted": ExactSum.of([wasted]),
            "cache_net": ExactSum.of([net]),
            **calibration_lanes(
                ts_us, model, input_tokens=input_tokens,
                output_tokens=_int(row["output_tokens"]),
                cache_create=create, cache_create_1h=h1, cache_read=read),
        },
        raw_cost_count=0 if raw is None else 1,
        fallback_priced=0 if pricing.claude_is_priced(model) else 1,
    )
    return key, measures


def codex_contrib(row: Mapping[str, Any], pricing: PricingKernels,
                  ) -> "tuple[CodexContribKey, Measures]":
    """The contribution of one ``codex_session_entries`` row.

    Codex ``input_tokens`` is cache-inclusive, so the cache report's per-entry
    split is normalized here once: ``cached_clamped = min(input, cached)`` and
    ``uncached = max(0, input - cached_clamped)``. The mixed-tier lanes
    select the exact value of this request's effective tier.
    """
    ts_us = parse_ts_us(row["timestamp_utc"])
    model = row["model"]
    model_text = "" if model is None else str(model)
    input_tokens = _int(row["input_tokens"])
    cached = _int(row["cached_input_tokens"])
    output = _int(row["output_tokens"])
    reasoning = _int(row["reasoning_output_tokens"])
    clamped = min(input_tokens, cached)
    key = CodexContribKey(
        provider="codex", root_key=_key_text(row["source_root_key"]),
        path_absolute=path_absolute(row["source_path"]),
        source_path=str(row["source_path"]),
        conversation_key=_key_text(row["conversation_key"]),
        slot=slot_of(ts_us), account_key=_key_text(row["account_key"]),
        model=_key_text(model), speed=NOT_APPLICABLE)
    witness = (ts_us, int(row["id"]))
    money = {
        speed: ExactSum.of([pricing.codex_cost(
            model_text, input_tokens, cached, output, reasoning, speed)])
        for speed in _CODEX_EFFECTIVE_SPEEDS
    }
    effective = codex_entry_speed("auto", row["service_tier"])
    money["auto"] = money[effective]
    saved_kernel = getattr(pricing, "codex_cache_saved", None)
    if saved_kernel is not None:
        # The cold report's spelling of the model (an empty model reads as
        # ``unknown`` there).
        report_model = model_text or "unknown"
        for speed in _CODEX_EFFECTIVE_SPEEDS:
            money[CODEX_CACHE_SAVED_LANES[speed]] = ExactSum.of([saved_kernel(
                report_model, input_tokens, cached, speed)])
        money["cache_saved_auto"] = money[CODEX_CACHE_SAVED_LANES[effective]]
    measures = Measures(
        count=1, first=witness, last=witness,
        tokens={
            "input": input_tokens,
            "cached_input": cached,
            "output": output,
            "reasoning_output": reasoning,
            "reported_total": _int(row["total_tokens"]),
            "cached_clamped": clamped,
            "uncached": max(0, input_tokens - clamped),
        },
        money=money,
        fallback_priced=1 if pricing.codex_is_fallback(model_text) else 0,
    )
    return key, measures


def antigravity_contrib(row: Mapping[str, Any], pricing: PricingKernels,
                        ) -> "tuple[AntigravityContribKey, Measures]":
    """The contribution of one ``antigravity_attempts`` row (kernel 9).

    ``row`` carries the 15 feed operands by name plus ``id``. Its measures
    come from the report's own token kernel (``attempt_measures``) and
    pricer, so a projected total equals the direct accounting over the same
    attempts: a raw lane sums only the attempts that report it, Total Tokens
    sums verified attempts only, and money is exact nano-USD."""
    import _lib_antigravity_report as report
    import _lib_pricing as pr
    ts_us = parse_ts_us(row["timestamp_utc"])
    measured = report.attempt_measures(row)
    cost = pricing.antigravity_cost or pr.price_antigravity_attempt
    savings = (pricing.antigravity_read_savings
               or pr.antigravity_cache_read_savings_nano)
    price = cost(row)
    saved = savings(row) if price.nano_usd is not None else None
    lanes = [int(value or 0) if measured.present(index) else 0
             for index, value in enumerate(measured.lanes)]
    model = row["model"]
    key = AntigravityContribKey(
        provider="antigravity", root_key=_key_text(row["lineage_root_key"]),
        path_absolute=0, source_path="",
        conversation_key=_key_text(row["conversation_key"]),
        slot=slot_of(ts_us), account_key=ANTIGRAVITY_ACCOUNT,
        model="" if model is None else str(model), speed=ANTIGRAVITY_SPEED)
    witness = (ts_us, int(row["id"]))
    money = {
        ANTIGRAVITY_VISIBLE_LANE: exact_int(lanes[5]),
        "verified_attempts": exact_int(1 if measured.verified else 0),
        "verified_total_tokens": exact_int(measured.total_tokens or 0),
        "unpriced_attempts": exact_int(1 if price.nano_usd is None else 0),
        "incompatible_attempts": exact_int(
            1 if row["vector_state"] == "incompatible" else 0),
        "conflict_attempts": exact_int(1 if _int(row["conflict"]) else 0),
        ANTIGRAVITY_PRICED_LANE: exact_int(price.nano_usd or 0),
        ANTIGRAVITY_READ_SAVINGS_LANE: exact_int(saved or 0),
    }
    for index, lane in enumerate(ANTIGRAVITY_PRESENCE_LANES):
        money[lane] = exact_int(1 if measured.present(index) else 0)
    measures = Measures(
        count=1, first=witness, last=witness,
        tokens={"input": lanes[0], "output": lanes[1],
                "cache_create": lanes[2], "cache_read": lanes[3],
                "thinking": lanes[4]},
        money=money)
    return key, measures


# ── Codex quota crossings (§5.4 H9) ─────────────────────────────────────────

#: The merged partition of a crossing block (every account's entries).
MERGED_PARTITION = "*"
#: The crossing key of a block's opening row (sorts before every percent).
CROSSING_OPENING = "\x1fopen"
#: The longest canonical quota block (10,080 minutes) in microseconds: no
#: crossing of a block ends later than this after the block's opening tuple,
#: and a block opened longer ago than this before ``now`` is no longer current.
CROSSING_BLOCK_SPAN_US = 10_080 * 60 * _US_PER_SECOND
#: The product's unattributed account sentinel (``_lib_accounts``).
UNATTRIBUTED_ACCOUNT = "unattributed"

#: A physical tuple ``(ts_us, source_path, line_offset)``.
PhysicalTuple = "tuple[int, str, int]"


class CrossingBlock(NamedTuple):
    """One canonical quota block's ladder as the product selects it.

    ``block_key`` starts with ``<root>\\x1f``; ``opening`` is the block's
    opening physical tuple (``_first_block_physical_tuple``); ``crossings``
    are ``(crossing_key, end tuple)`` in percent order. Each crossing's
    marginal covers ``(previous end, end]`` (the opening for the first)."""

    block_key: str
    root_key: str
    opening: "tuple[int, str, int]"
    crossings: "tuple[tuple[str, tuple[int, str, int]], ...]"


def crossing_key(percent: int) -> str:
    """The stored key of a crossing at an integer percent: zero-padded, so
    the key order of crossings sharing one end tuple is the percent order
    (the earliest percent takes the interval, later ones are empty)."""
    value = int(percent)
    if not 0 <= value < 100_000:
        raise ValueError(f"crossing percent out of range: {percent!r}")
    return f"{value:05d}"


def crossing_representable(block: CrossingBlock) -> bool:
    """Whether the stored model (marginals sorted by ``(end, key)``) gives
    exactly the product's intervals: every end at or after its predecessor
    (the opening first), the keys strictly increasing and the last end
    within one block span of the opening (the entry side's seek bound). A
    ladder that breaks one is answered by the cold path instead."""
    opening = tuple(block.opening)
    previous, previous_key = opening, ""
    for key, end in block.crossings:
        if tuple(end) < previous or key <= previous_key:
            return False
        previous, previous_key = tuple(end), key
    return previous[0] <= opening[0] + CROSSING_BLOCK_SPAN_US


def crossing_partition(account_key: Any) -> str:
    """The account partition of an entry whose projection account key is
    ``account_key``: a NULL stamp (the unknown sentinel) and the literal
    sentinel both belong to ``unattributed``, as the product's strict cost
    predicate files them (``_codex_cache_account_predicate``)."""
    if account_key is None or account_key == UNKNOWN \
            or account_key == UNATTRIBUTED_ACCOUNT:
        return UNATTRIBUTED_ACCOUNT
    return str(account_key)


def crossing_partition_accounts(partition: str) -> "tuple[str, ...] | None":
    """The projection account keys a partition reads (None: every one)."""
    if partition == MERGED_PARTITION:
        return None
    if partition == UNATTRIBUTED_ACCOUNT:
        return (UNKNOWN, UNATTRIBUTED_ACCOUNT)
    return (str(partition),)


def crossing_partition_admits(partition: str, account_key: Any) -> bool:
    """Whether an entry with stored ``account_key`` (NULL allowed) is in the
    partition."""
    return partition == MERGED_PARTITION or crossing_partition(
        UNKNOWN if account_key is None else account_key) == partition


# ── lane maps ───────────────────────────────────────────────────────────────

_LANES_VERSION = 1


def encode_lanes(lanes: Mapping[str, ExactSum]) -> bytes:
    """One BLOB for a row's money lanes, sorted by name (deterministic).

    Version byte, then per lane: a 1-byte name length, the UTF-8 name, a
    4-byte big-endian length and ``_lib_exact_sum.encode`` of the lane.
    """
    out = bytearray((_LANES_VERSION,))
    for name in sorted(lanes):
        raw_name = name.encode("utf-8")
        if not 0 < len(raw_name) < 256:
            raise ValueError(f"bad lane name {name!r}")
        body = encode(lanes[name])
        out.append(len(raw_name))
        out += raw_name
        out += len(body).to_bytes(4, "big")
        out += body
    return bytes(out)


def decode_lanes(blob: bytes) -> "dict[str, ExactSum]":
    data = bytes(blob)
    if not data or data[0] != _LANES_VERSION:
        raise ValueError("unknown lane-map encoding")
    pos, lanes = 1, {}
    while pos < len(data):
        n = data[pos]
        name = data[pos + 1:pos + 1 + n].decode("utf-8")
        pos += 1 + n
        if pos + 4 > len(data):
            raise ValueError("truncated lane map")
        size = int.from_bytes(data[pos:pos + 4], "big")
        pos += 4
        if pos + size > len(data):
            raise ValueError("truncated lane map")
        lanes[name] = decode(data[pos:pos + size])
        pos += size
    return lanes
