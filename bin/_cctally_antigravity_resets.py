"""Stored Antigravity quota resets: finding them in the live ingest, loading
them for the readers, and correcting them (#1260).

``bin/_lib_antigravity_resets.py`` decides what a reset is. This module feeds
it from ``stats.db``: it takes receipts and corrections one at a time in
journal order, so the resets it finds and the record at which it finds each
do not depend on how the journal was split into cycles. Only a live ingest
cycle finds resets (``evaluate_records``, ``evaluate_all``); a reader, a
rebuild and derivation completion never write one.
``docs/antigravity-gotchas.md`` has the rules around it.
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import heapq

import _lib_antigravity_quota as Q
import _lib_antigravity_resets as R
import _lib_journal

EVENT_KIND = _lib_journal.ANTIGRAVITY_RESET_KIND
CORRECTION_KIND = _lib_journal.ANTIGRAVITY_RESET_CORRECTION_KIND
#: The first cycle of a new index evaluates before every other position.
_FIRST = ("", -1)


def _text(when: "dt.datetime | None") -> "str | None":
    return None if when is None else Q.format_utc_ms(when)


def _instant(text: "str | None") -> "dt.datetime | None":
    return None if text is None else Q.parse_utc(text)


def reset_id(identity, first_receipt_id: str) -> str:
    """The id of the reset of ``identity`` whose first lower reading is that
    receipt's, found or recorded by hand."""
    return _lib_journal.evt_id("aqr", *identity, first_receipt_id)


# ── the stored resets of one identity ─────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class Correction:
    position: R.Position
    reset_id: str
    revision: int
    action: str
    facts: "R.Reset | None"  # of an ``add``


def stored(conn, identity) -> "tuple[dict[str, R.Reset], list[Correction]]":
    """What the index holds: every reset by id, as it was found, and every
    correction in journal order."""
    events = {}
    for row in conn.execute(
            "SELECT reset_id, reset_kind, effective_at_utc, resets_at_utc, "
            "previous_resets_at_utc, prior_receipt_id, prior_captured_at_utc, "
            "prior_percent, high_percent, first_receipt_id, first_percent, "
            "confirming_receipt_id, confirming_captured_at_utc, found_segment, "
            "found_offset FROM antigravity_quota_resets WHERE profile_key = ? "
            "AND account_key = ? AND bucket_id = ?", tuple(identity)):
        events[row[0]] = dataclasses.replace(
            _facts(row[:11]), confirming_receipt_id=row[11],
            confirmed_at=_instant(row[12]), found=(row[13], int(row[14])))
    corrections = []
    for row in conn.execute(
            "SELECT reset_id, reset_kind, effective_at_utc, resets_at_utc, "
            "previous_resets_at_utc, prior_receipt_id, prior_captured_at_utc, "
            "prior_percent, high_percent, first_receipt_id, first_percent, "
            "revision, action, journal_segment, journal_offset "
            "FROM antigravity_quota_reset_corrections WHERE profile_key = ? "
            "AND account_key = ? AND bucket_id = ? "
            "ORDER BY journal_segment, journal_offset", tuple(identity)):
        corrections.append(Correction(
            (row[13], int(row[14])), row[0], int(row[11]), row[12],
            _facts(row[:11]) if row[12] == "add" else None))
    return events, corrections


def _facts(row) -> R.Reset:
    return R.Reset(
        id=row[0], kind=row[1], effective_at=_instant(row[2]),
        resets_at=_instant(row[3]), previous_resets_at=_instant(row[4]),
        prior_receipt_id=row[5], prior_at=_instant(row[6]),
        prior_percent=float(row[7]), high_percent=float(row[8]),
        first_receipt_id=row[9], first_percent=float(row[10]),
        confirming_receipt_id=None, confirmed_at=None)


def _effective(events, corrections) -> "tuple[R.Reset, ...]":
    """The resets with their corrections, in ``(effective_at, id)`` order. An
    event's facts stand before those of an ``add``; a correction of a reset
    that neither proves says nothing."""
    newest: "dict[str, Correction]" = {}
    added: "dict[str, Correction]" = {}
    for correction in corrections:
        for table, wanted in ((newest, True), (added, correction.facts is not None)):
            old = table.get(correction.reset_id)
            if wanted and (old is None or old.revision < correction.revision):
                table[correction.reset_id] = correction
    out = []
    for rid in {*events, *added}:
        base = events[rid] if rid in events else added[rid].facts
        last = newest.get(rid)
        out.append(base if last is None else dataclasses.replace(
            base, added=rid in added, removed=last.action == "remove",
            revision=last.revision))
    return tuple(sorted(out, key=lambda r: (r.effective_at, r.id)))


def load_resets(conn, identity, *, through: "R.Position | None" = None,
                ) -> "tuple[R.Reset, ...]":
    """Every reset of ``identity``, the removed ones included. ``through``
    gives what the journal said up to and with that position."""
    events, corrections = stored(conn, identity)
    if through is not None:
        events = {rid: reset for rid, reset in events.items() if reset.found <= through}
        corrections = [c for c in corrections if c.position <= through]
    return _effective(events, corrections)


def resets_pending(conn) -> bool:
    """Whether receipts are stored and no cycle has looked for resets in all
    of them yet, so a view of them may still change."""
    return (conn.execute("SELECT 1 FROM antigravity_quota_reset_state").fetchone() is None
            and conn.execute("SELECT 1 FROM antigravity_quota_frames LIMIT 1").fetchone()
            is not None)


def ensure_evaluated(data_dir, *, no_sync: bool) -> None:
    """Before a view reads: one ingest when resets were not looked for yet.
    It needs no worker and no state folder. A lock that stays busy leaves the
    resets pending, which the view then says."""
    if no_sync or not data_dir.is_dir():
        return
    import _cctally_journal as jr
    import _cctally_store_access as store_access
    with store_access.command_session("stats") as session:
        pending = resets_pending(session.conn)
    if pending:
        try:
            jr.run_stats_ingest(mode="authoritative", timeout_s=2)
        except Exception as exc:  # noqa: BLE001 — the view withholds instead
            import _cctally_core as core
            core.eprint(f"[antigravity-quota] the check for resets failed: "
                        f"{type(exc).__name__}")


def correction_op(identity, reset: R.Reset, *, action: str, revision: int,
                  at: dt.datetime) -> dict:
    """The journal record that adds, removes or restores ``reset``."""
    profile_key, account_key, bucket_id = identity
    payload = {"kind": CORRECTION_KIND, "provider": "antigravity",
               "source": "antigravity", "profile_key": profile_key,
               "account_key": account_key, "bucket_id": bucket_id,
               "reset_id": reset.id, "revision": int(revision), "action": action}
    if action == "add":
        payload.update(_fact_columns(reset))
    return _lib_journal.make_op(at=_text(at), src="cctally", payload=payload)


def _fact_columns(reset: R.Reset) -> dict:
    """``ANTIGRAVITY_RESET_FACTS`` of the journal module, by name."""
    return {"reset_kind": reset.kind, "effective_at_utc": _text(reset.effective_at),
            "resets_at_utc": _text(reset.resets_at),
            "previous_resets_at_utc": _text(reset.previous_resets_at),
            "prior_receipt_id": reset.prior_receipt_id,
            "prior_captured_at_utc": _text(reset.prior_at),
            "first_receipt_id": reset.first_receipt_id,
            "prior_percent": reset.prior_percent, "high_percent": reset.high_percent,
            "first_percent": reset.first_percent}


# ── one identity, record by record ────────────────────────────────────────

class Window:
    """One window as far as the journal has told it: the readings whose reset
    times lie within the tolerance of each other, in stored order. ``turns``
    counts the readings that arrived out of that order."""

    __slots__ = ("lo", "hi", "readings", "turns", "cache")

    def __init__(self, reading):
        self.lo = self.hi = reading.raw_reset
        self.readings = [reading]
        self.turns = 0
        self.cache: dict = {}

    def add(self, reading) -> None:
        self.lo, self.hi = min(self.lo, reading.raw_reset), max(self.hi, reading.raw_reset)
        if _key(self.readings[-1]) <= _key(reading):
            self.readings.append(reading)
        else:
            bisect.insort(self.readings, reading, key=_key)
            self.turns += 1

    def join(self, other: "Window") -> None:
        self.lo, self.hi = min(self.lo, other.lo), max(self.hi, other.hi)
        self.readings = list(heapq.merge(self.readings, other.readings, key=_key))
        self.turns += 1

    def holds(self, reset_at: "dt.datetime | None") -> bool:
        return reset_at is not None and self.lo <= reset_at <= self.hi


def _joined(one: Window, other: Window, resets) -> bool:
    """Whether one of ``resets`` is a move between these two windows. Only a
    user records one to an earlier reset time."""
    return any(r.kind == R.MOVED and
               (one.holds(r.previous_resets_at) and other.holds(r.resets_at)
                or other.holds(r.previous_resets_at) and one.holds(r.resets_at))
               for r in resets)


def _key(reading) -> tuple:
    return (reading.captured_at, reading.receipt_id)


@dataclasses.dataclass(frozen=True)
class Scope:
    """How the stored resets divide one window: the ones inside it, the moves
    that opened and ended it, and the removed ones inside it."""

    inside: "tuple[R.Reset, ...]"
    opened_by: "R.Reset | None"
    ended_by: "R.Reset | None"
    removed: "tuple[R.Reset, ...]" = ()


class History:
    """The windows and resets of one identity as they were at a position of
    the journal, which only moves forward. ``at`` limits the resets to those
    a view of that instant counts; None keeps every one."""

    def __init__(self, identity, events, corrections, *, at: "dt.datetime | None" = None):
        self.identity = tuple(identity)
        self.minutes = Q.BUCKETS[self.identity[2]][1]
        self.windows: "list[Window]" = []
        self.resets: "tuple[R.Reset, ...]" = ()
        self.version = 0
        self.events = dict(events)
        self._at = at
        self._kept: tuple = ()
        self._visible: dict = {}
        self._corrections: list = []
        self._unread = list(heapq.merge(
            sorted(((r.found, r) for r in events.values()), key=lambda row: row[0]),
            ((c.position, c) for c in corrections), key=lambda row: row[0]))
        self._read = 0

    def advance(self, position: R.Position) -> None:
        """Take in the resets found and the corrections written up to and
        with it."""
        start = self._read
        while self._read < len(self._unread) and self._unread[self._read][0] <= position:
            item = self._unread[self._read][1]
            if isinstance(item, Correction):
                self._corrections.append(item)
            else:
                self._visible[item.id] = item
            self._read += 1
        if self._read != start:
            self._changed()

    def learn(self, reset: R.Reset) -> None:
        """A reset that this position proves counts from it on."""
        self._visible[reset.id] = reset
        self._changed()

    def _changed(self) -> None:
        self.resets = _effective(self._visible, self._corrections)
        self._kept = tuple(r for r in self.resets if not r.removed
                           and (self._at is None or r.counts(self._at)))
        self.version += 1

    def add(self, reading) -> Window:
        """Put one reading into its window; it can join two."""
        reset = reading.raw_reset
        index = bisect.bisect_right(self.windows, reset, key=lambda w: w.lo)
        before = self.windows[index - 1] if index else None
        after = self.windows[index] if index < len(self.windows) else None
        joins_before = before is not None and reset - before.hi <= R.RESET_TOLERANCE
        joins_after = after is not None and after.lo - reset <= R.RESET_TOLERANCE
        if joins_before:
            before.add(reading)
            if joins_after:
                before.join(after)
                del self.windows[index]
            return before
        if joins_after:
            after.add(reading)
            return after
        window = Window(reading)
        self.windows.insert(index, window)
        return window

    def scope(self, window: Window) -> Scope:
        key = (self.version, window.lo, window.hi)
        cached = window.cache.get("scope")
        if cached is None or cached[0] != key:
            inside, opened, ended = R.resets_of(self._kept, window.lo, window.hi)
            removed = [r for r in self.resets if r.removed]
            cached = window.cache["scope"] = (key, Scope(
                R.owned_resets(inside, opened, ended), opened, ended,
                R.resets_of(removed, window.lo, window.hi)[0]))
        return cached[1]

    def neighbours(self, window: Window) -> "tuple[Window | None, Window | None]":
        index = bisect.bisect_left(self.windows, window.lo, key=lambda w: w.lo)
        return (self.windows[index - 1] if index else None,
                self.windows[index + 1] if index + 1 < len(self.windows) else None)

    def credible(self, window: Window) -> bool:
        """The rule of the quota views: neither too wide nor too near to a
        neighbour, unless a move that counts explains those two."""
        if (window.hi - window.lo
                >= dt.timedelta(minutes=self.minutes) - R.RESET_TOLERANCE):
            return False
        before, after = self.neighbours(window)
        return not any(
            earlier is not None and later is not None
            and R.too_near(earlier.readings[0].raw_reset, later.readings[0].raw_reset,
                           self.minutes)
            and not _joined(earlier, later, self._kept)
            for earlier, later in ((before, window), (window, after)))

    def crossings(self, window: Window) -> "dict[tuple[str, int], R.Crossing]":
        """What the window's readings cross, by the id of the reset that
        opened the segment (empty without one) and percent."""
        scope = self.scope(window)
        basis = (window.turns, scope)
        cached = window.cache.get("crossings")
        if cached is None or cached[0] != basis:
            cached = (basis, R.Reader(scope.inside, scope.opened_by), 0)
        _basis, reader, fed = cached
        for reading in R.owned_readings(window.readings[fed:], scope.opened_by,
                                        scope.ended_by):
            reader.feed(reading)
        window.cache["crossings"] = (basis, reader, len(window.readings))
        return {("" if meter.reset is None else meter.reset.id, c.percent): c
                for meter in reader.meters for c in meter.crossings}


class _Search(History):
    """Finds the resets of one identity."""

    def found_in(self, window: Window) -> "tuple[R.Found, tuple[Window, ...]] | None":
        """The next reset that the journal so far proves in ``window`` or
        between it and a neighbour, and the windows it changes."""
        before, after = self.neighbours(window)
        for earlier, later in ((before, window), (window, after)):
            if earlier is not None and later is not None:
                found = self._moved(earlier, later)
                if found is not None:
                    return found, (earlier, later)
        found = self._in_place(window)
        return None if found is None else (found, (window,))

    def _in_place(self, window: Window) -> "R.Found | None":
        scope = self.scope(window)
        basis = (window.turns, scope)
        cached = window.cache.get("in_place")
        if cached is not None and cached[0] == basis:
            _basis, detector, fed = cached
            rest = window.readings[fed:]
        else:
            owned = R.owned_readings(window.readings, scope.opened_by, scope.ended_by)
            start = 0
            if scope.inside:
                last = scope.inside[-1]
                start = bisect.bisect_left(
                    owned, (last.effective_at, last.first_receipt_id), key=_key)
            detector = R.InPlaceDetector(self.minutes, owned[:start], scope.inside,
                                         scope.removed)
            rest = owned[start:]
        window.cache["in_place"] = (basis, detector, len(window.readings))
        for reading in R.owned_readings(rest, scope.opened_by, scope.ended_by):
            found = detector.feed(reading)
            if found is not None:
                del window.cache["in_place"]
                return found
        return None

    def _moved(self, earlier: Window, later: Window) -> "R.Found | None":
        first = later.readings[0]
        if (not R.too_near(earlier.readings[0].raw_reset, first.raw_reset, self.minutes)
                or _joined(earlier, later, self.resets)):
            return None
        scope = self.scope(earlier)
        basis = (id(earlier), earlier.turns, later.turns, scope)
        cached = later.cache.get("moved")
        if cached is not None and cached[0] == basis:
            _basis, detector, n_earlier, n_later, last = cached
            rest = self._between(earlier, later, n_earlier, n_later)
            if rest and _key(rest[0][0]) < last:
                cached = None  # the two windows' records crossed
        else:
            cached = None
        if cached is None:
            n_earlier = bisect.bisect_left(earlier.readings, _key(first), key=_key)
            detector = R.MovedDetector(
                R.owned_readings(earlier.readings[:n_earlier], None, scope.ended_by),
                first, scope.inside, scope.opened_by)
            last = _key(first)
            rest = self._between(earlier, later, n_earlier, 1)
        if rest:
            last = _key(rest[-1][0])
        later.cache["moved"] = (
            basis, detector, len(earlier.readings), len(later.readings), last)
        for reading, is_later in rest:
            found = detector.feed(reading, is_later)
            if found is not None:
                del later.cache["moved"]
                return found
        return None

    @staticmethod
    def _between(earlier: Window, later: Window, n_earlier: int, n_later: int) -> list:
        return list(heapq.merge(
            ((r, False) for r in earlier.readings[n_earlier:]),
            ((r, True) for r in later.readings[n_later:]),
            key=lambda row: _key(row[0])))


# ── the live ingest ───────────────────────────────────────────────────────

_READINGS_SQL = (
    "SELECT f.journal_segment, f.journal_offset, r.receipt_id, r.captured_at_utc, "
    "r.used_percent, r.resets_at_utc FROM antigravity_quota_readings r "
    "JOIN antigravity_quota_frames f ON f.receipt_id = r.receipt_id "
    "WHERE r.profile_key = ? AND r.account_key = ? AND r.bucket_id = ? "
    "AND r.state = 'usable' AND r.reset_ms BETWEEN ? AND ? "
    "ORDER BY f.journal_segment, f.journal_offset")


def journal_readings(conn, identity, lo_ms: int, hi_ms: int) -> "list[tuple]":
    """``(position, reading)`` of the readings with a reset time in the range,
    in journal order."""
    from _cctally_antigravity_quota import AntigravityReading
    return [((segment, int(offset)), AntigravityReading(
                rid, _instant(captured), float(used), _instant(reset)))
            for segment, offset, rid, captured, used, reset in conn.execute(
                _READINGS_SQL, (*identity, lo_ms, hi_ms))]


def around(conn, identity, lo_ms: int, hi_ms: int) -> "tuple[int, int]":
    """The range widened to the whole windows that it touches."""
    row = conn.execute(
        "SELECT MIN(lo_reset_ms), MAX(hi_reset_ms) FROM antigravity_quota_intervals "
        "WHERE profile_key = ? AND account_key = ? AND bucket_id = ? "
        "AND hi_reset_ms >= ? AND lo_reset_ms <= ?", (*identity, lo_ms, hi_ms)).fetchone()
    return ((lo_ms, hi_ms) if row[0] is None
            else (min(lo_ms, int(row[0])), max(hi_ms, int(row[1]))))


def _ms_of(when: dt.datetime) -> int:
    return (when - Q.ms_instant(0)) // dt.timedelta(milliseconds=1)


def evaluate_records(ctx, since: R.Position) -> int:
    """Look for resets at each receipt and correction from ``since`` on, as if
    each had come alone. The number of resets found."""
    conn = ctx.conn
    ranges: "dict[tuple, tuple[int, int]]" = {
        (row[0], row[1], row[2]): (int(row[3]), int(row[4])) for row in conn.execute(
            "SELECT r.profile_key, r.account_key, r.bucket_id, MIN(r.reset_ms), "
            "MAX(r.reset_ms) FROM antigravity_quota_frames f "
            "CROSS JOIN antigravity_quota_readings r ON r.receipt_id = f.receipt_id "
            "WHERE (f.journal_segment, f.journal_offset) >= (?, ?) "
            "AND r.state = 'usable' GROUP BY 1, 2, 3", since)}
    for row in conn.execute(
            "SELECT DISTINCT profile_key, account_key, bucket_id "
            "FROM antigravity_quota_reset_corrections "
            "WHERE (journal_segment, journal_offset) >= (?, ?)", since).fetchall():
        identity = tuple(row)
        events, corrections = stored(conn, identity)
        corrected = {c.reset_id for c in corrections if c.position >= since}
        times = [_ms_of(at) for reset in _effective(events, corrections)
                 if reset.id in corrected
                 for at in (reset.resets_at, reset.previous_resets_at) if at is not None]
        if times:
            lo, hi = ranges.get(identity, (times[0], times[0]))
            ranges[identity] = (min(lo, *times), max(hi, *times))
    found = 0
    for identity in sorted(ranges):
        if identity[2] not in Q.BUCKETS:
            continue
        lo, hi = around(conn, identity, *ranges[identity])
        limit = Q.BUCKETS[identity[2]][1] * 60_000
        found += _evaluate(ctx, identity, since,
                           *around(conn, identity, lo - limit, hi + limit))
    return found


def evaluate_all(ctx) -> int:
    """Look for resets at every stored receipt and correction in journal
    order, then say so in ``antigravity_quota_reset_state``."""
    import _cctally_core as core
    conn = ctx.conn
    if conn.execute("SELECT 1 FROM antigravity_quota_frames LIMIT 1").fetchone() is None:
        return 0
    found = 0
    for profile_key, account_key, bucket_id, lo, hi in conn.execute(
            "SELECT profile_key, account_key, bucket_id, MIN(lo_reset_ms), "
            "MAX(hi_reset_ms) FROM antigravity_quota_intervals "
            "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3").fetchall():
        if bucket_id in Q.BUCKETS:
            found += _evaluate(ctx, (profile_key, account_key, bucket_id), _FIRST,
                               int(lo), int(hi))
    conn.execute(
        "INSERT OR REPLACE INTO antigravity_quota_reset_state (id, evaluated_at_utc) "
        "VALUES (1, ?)", (core.now_utc_iso(),))
    return found


def _evaluate(ctx, identity, since: R.Position, lo_ms: int, hi_ms: int) -> int:
    """One identity's readings with a reset time in the range, which has to
    hold the windows that a record from ``since`` on can touch and their near
    neighbours. A reset that the index knows from a later position, as after
    a crash, is found again where it belongs and not written again."""
    events, corrections = stored(ctx.conn, identity)
    search = _Search(identity, events, corrections)
    records = heapq.merge(
        journal_readings(ctx.conn, identity, lo_ms, hi_ms),
        ((c.position, c) for c in corrections), key=lambda row: row[0])
    written = 0
    for position, record in records:
        if isinstance(record, Correction):
            if position < since:
                continue
            search.advance(position)
            touched = _corrected(search, record)
        else:
            window = search.add(record)
            if position < since:
                continue
            search.advance(position)
            touched = [window]
        while touched:
            found = search.found_in(touched[0])
            reset = None if found is None else _reset(identity, found[0], position)
            if reset is None or any(r.id == reset.id for r in search.resets):
                touched.pop(0)
                continue
            search.learn(search.events.get(reset.id, reset))
            if reset.id not in search.events:
                _emit(ctx, identity, reset)
                written += 1
            touched.extend(w for w in found[1] if w is not touched[0])
    return written


def _corrected(search: History, correction: Correction) -> "list[Window]":
    return [w for r in search.resets if r.id == correction.reset_id
            for w in search.windows if w.holds(r.resets_at) or w.holds(r.previous_resets_at)]


def _reset(identity, found: R.Found, position: R.Position) -> R.Reset:
    prior, first, confirming = found.prior, found.first, found.confirming
    return R.Reset(
        id=reset_id(identity, first.receipt_id), kind=found.kind,
        effective_at=first.captured_at, resets_at=first.raw_reset,
        previous_resets_at=found.previous_reset, prior_receipt_id=prior.receipt_id,
        prior_at=prior.captured_at, prior_percent=prior.used_percent,
        high_percent=found.high_percent, first_receipt_id=first.receipt_id,
        first_percent=first.used_percent, confirming_receipt_id=confirming.receipt_id,
        confirmed_at=confirming.captured_at, found=position)


def _emit(ctx, identity, reset: R.Reset) -> None:
    """Journal first, then the row, through the shared emitter."""
    import _cctally_journal as jr
    profile_key, account_key, bucket_id = identity
    confirmed = _text(reset.confirmed_at)
    jr.emit_model_a(
        ctx, kind=EVENT_KIND, evt_id=reset.id, table=None, at=confirmed,
        columns={"source": "antigravity", "profile_key": profile_key,
                 "account_key": account_key, "bucket_id": bucket_id,
                 **_fact_columns(reset),
                 "confirming_receipt_id": reset.confirming_receipt_id,
                 "confirming_captured_at_utc": confirmed,
                 "found_segment": reset.found[0], "found_offset": reset.found[1],
                 "rules_version": R.RULES_VERSION})
