"""Claude sessions that left no transcript (#1279).

Claude Code can use quota without writing a transcript, and cctally reads cost
from transcripts, so such a percent looks unusually cheap. Some of these
sessions leave a folder `<root>/session-env/<session id>/`. This module finds
the folders that no transcript explains and says when they were active. Only
`percent-breakdown`, `report --detail` and `explain` use it.

The folder is a sign and no proof: a session that was opened and never prompted
leaves one too, and a text-only run leaves none. So nothing here estimates a
cost, names an account or claims that a session used quota.

It reads and never writes. Session ids and prompt text never leave it, not even
in an error. The rules and what they were measured on are in
`docs/reporting-gotchas.md` § "Sessions without a transcript (#1279)".
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import statistics
import sys
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import _cctally_store_access as _store_access
import _lib_diagnosis as kernel
from _cctally_core import parse_iso_datetime
from _cctally_percent_breakdown import _continues_run, _milestone_value

UTC = dt.timezone.utc

SESSION_ENV_UNREADABLE = "session_env_unreadable"
TRANSCRIPTS_UNREADABLE = "transcripts_unreadable"
CACHE_UNREADABLE = "cache_unreadable"
HISTORY_UNREADABLE = "history_unreadable"

_REASON_WORDS = {
    SESSION_ENV_UNREADABLE: "Claude Code's session-env folder is not readable",
    TRANSCRIPTS_UNREADABLE: "some Claude transcripts are not readable",
    CACHE_UNREADABLE: "the cctally cache is not readable",
    HISTORY_UNREADABLE: "Claude Code's history.jsonl is not readable",
}

SESSION_FILES_SQL = "SELECT path, session_id FROM session_files"

#: The value of a marked row's `marginalCostLowSignal`.
LOW_COST_SIGNAL = "sessions_without_transcript"

#: The time from a folder's birth to its last change is the session's span up
#: to this length. A longer one is two moments and no proof of activity in
#: between: 2 of 369 real folders are over it.
_LONGEST_SPAN = dt.timedelta(hours=6)

#: When a step is low: below both limits, among at least `_MIN_PEERS` others.
#: 4.4478 is 3 standard deviations in units of the median absolute deviation.
#: On 42 real weeks (3,184 steps) this marked 3 steps, all of them real. The
#: 0.85 limit alone marked 20, mostly noise.
_LOW_RATIO = 0.85
_LOW_DEVIATIONS = 4.4478
_MIN_PEERS = 5

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_RECORDED_ID = re.compile(rb'"sessionId"\s*:\s*"([^"\\]+)"')


def _cctally():
    return sys.modules["cctally"]


@dataclass(frozen=True)
class Interval:
    """One span in which a session seems to have been active."""

    start: dt.datetime
    end: dt.datetime
    anchor: str                                     # "birthtime" | "mtime"


@dataclass(frozen=True)
class SessionSearch:
    """Every session that was active for the caller, or why that is unknown.

    ``sessions`` holds one tuple per session: its intervals that the caller's
    window test accepted. ``examined`` counts the sessions that were, before
    those with a transcript were dropped."""

    complete: bool
    examined: int
    sessions: tuple[tuple[Interval, ...], ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class RowSignal:
    """What one milestone row has to say about such sessions."""

    count: int = 0
    flagged: bool = False
    median: float | None = None
    continued: int = 0


# --- the search ---------------------------------------------------------

def _folder_times(path: str) -> tuple[float | None, float]:
    """(birth time, modification time). Linux has no birth time here."""
    found = os.lstat(path)
    return getattr(found, "st_birthtime", None), found.st_mtime


def _interval(born: float | None, changed: float) -> Interval:
    end = dt.datetime.fromtimestamp(changed, UTC)
    # A filesystem without birth times can answer 0 or -1.
    if born is None or born <= 0 or born > changed:
        return Interval(end, end, "mtime")
    start = dt.datetime.fromtimestamp(born, UTC)
    return Interval(start, end if end - start <= _LONGEST_SPAN else start,
                    "birthtime")


def _session_folders(root: Any) -> dict[str, Interval]:
    """Each session folder below one Claude root. Raises when one of them, or
    the list, cannot be read."""
    found: dict[str, Interval] = {}
    try:
        listing = os.scandir(root / "session-env")
    except (FileNotFoundError, NotADirectoryError):
        return found
    with listing:
        for entry in listing:
            if (_UUID.fullmatch(entry.name) is None
                    or not entry.is_dir(follow_symlinks=False)):
                continue
            try:
                found[entry.name] = _interval(*_folder_times(entry.path))
            except FileNotFoundError:
                continue
    return found


def _only_slash_commands(roots: Sequence[Any], wanted: set[str]) -> set[str]:
    """The wanted sessions whose recorded entries all start with `/`."""
    slash_only: dict[str, bool] = {}
    for root in roots:
        try:
            lines = open(root / "history.jsonl", "rb")
        except (FileNotFoundError, NotADirectoryError):
            continue
        with lines:
            for line in lines:
                if not any(found.decode("utf-8", "replace") in wanted
                           for found in _RECORDED_ID.findall(line)):
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                session = (entry.get("sessionId")
                           if isinstance(entry, dict) else None)
                if isinstance(session, str) and session in wanted:
                    slash_only[session] = (
                        slash_only.get(session, True)
                        and str(entry.get("display") or "").startswith("/"))
    return {session for session, only in slash_only.items() if only}


def _first_session_id(path: str) -> str | None:
    """The id a transcript names first, by the rule of `session_files`."""
    try:
        lines = open(path, "rb")
    except FileNotFoundError:
        return None
    with lines:
        for line in lines:
            if b'"sessionId"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            session = (entry.get("sessionId")
                       if isinstance(entry, dict) else None)
            if isinstance(session, str) and session:
                return session
    return None


def _stem(path: str) -> str:
    return os.path.splitext(os.path.basename(path))[0]


def read_session_files() -> list[tuple[str, str | None]]:
    """(path, session id) of every transcript that cctally has read, those
    deleted since included until `cache-sync --prune-orphans` drops them. It
    opens the cache as it is: no startup phase, so nothing is created, migrated
    or written."""
    with _store_access.statement_reader(
            "cache", startup=False, policy="diagnostic") as conn:
        return [tuple(row) for row in conn.execute(SESSION_FILES_SQL)]


def find_sessions_without_transcript(
        active: Callable[[Interval], bool],
        read_session_files: Callable[[], list[tuple[str, str | None]]],
) -> SessionSearch:
    """The sessions with an interval that `active` accepts and no transcript.

    The order matters. `active` comes first, so a folder that no shown figure
    needs causes no other read. Then the cheap inputs: the cache, the only one
    that can know a deleted transcript, and the prompt history. The walk over
    the transcripts runs last, and only while a folder is still unexplained. An
    input that is needed and cannot be read makes the whole answer unknown,
    because each folder left could then have a transcript."""
    cache = _cctally()._cctally_cache
    left: dict[str, tuple[Interval, ...]] = {}
    examined = 0

    def unknown(reason: str) -> SessionSearch:
        return SessionSearch(False, examined, (), (reason,))

    def drop(explained) -> None:
        for session in explained:
            left.pop(session, None)

    try:
        # Inside, because a home that this user may not open raises here
        # before Python 3.14.
        roots = cache._claude_projects_candidates()
        for root in roots:
            for session, interval in _session_folders(root).items():
                # Two homes give two intervals. Nothing says that the session
                # was active in between, so they are never joined.
                if active(interval):
                    left[session] = (*left.get(session, ()), interval)
    except (OSError, OverflowError, ValueError):
        return unknown(SESSION_ENV_UNREADABLE)
    examined = len(left)

    stored: dict[str, str | None] = {}
    if left:
        try:
            stored = dict(read_session_files())
        except (sqlite3.Error, OSError, kernel.EstablishmentFailure):
            return unknown(CACHE_UNREADABLE)
        drop(stored.values())
        drop(map(_stem, stored))
    if left:
        try:
            drop(_only_slash_commands(roots, set(left)))
        except OSError:
            return unknown(HISTORY_UNREADABLE)
    if left:
        report = cache._source_predicate.WalkReport()
        live = [path for root in roots
                for path in cache._scan_jsonl_tree(root / "projects", report)]
        if report.unreadable:
            return unknown(TRANSCRIPTS_UNREADABLE)
        # The name counts even when the first id inside is another session's:
        # a resumed session keeps its folder and its file name.
        drop(map(_stem, live))
        try:
            for path in live:
                if not left:
                    break
                # A stored id equal to the file name can be the fallback of a
                # file that had no id yet, so only the file itself can tell.
                if stored.get(path) in (None, _stem(path)):
                    drop((_first_session_id(path),))
        except OSError:
            return unknown(TRANSCRIPTS_UNREADABLE)
    return SessionSearch(True, examined, tuple(left.values()), ())


# --- windows ------------------------------------------------------------

def in_window(interval: Interval, start: dt.datetime, end: dt.datetime) -> bool:
    """Active in `(start, end]`, the window of a milestone."""
    return interval.start <= end and interval.end > start


def in_half_open(interval: Interval, start: dt.datetime,
                 end: dt.datetime) -> bool:
    """Active in `[start, end)`, the window of a diagnosis."""
    return interval.start < end and interval.end >= start


def _ladders(rows: Sequence[Any]) -> list[list[tuple[int, Any]]]:
    """The rows with their positions, one list per ladder, in its order. A
    position is used because `report --detail` can show one threshold twice."""
    groups: dict[tuple, list[tuple[int, Any]]] = {}
    for index, row in enumerate(rows):
        groups.setdefault((
            _milestone_value(row, "account_key", ""),
            _milestone_value(row, "week_start_date", ""),
            int(_milestone_value(row, "reset_event_id", 0) or 0),
        ), []).append((index, row))
    for members in groups.values():
        members.sort(key=lambda pair: int(pair[1]["percent_threshold"]))
    return list(groups.values())


def _crossing(row: Any) -> dt.datetime | None:
    captured = _milestone_value(row, "captured_at_utc")
    try:
        return parse_iso_datetime(
            captured, "milestone.captured_at").astimezone(UTC)
    except (AttributeError, ValueError):
        return None


def milestone_windows(
        rows: Sequence[Any],
) -> tuple[tuple[dt.datetime, dt.datetime] | None, ...]:
    """`(previous crossing, own crossing]` of each row, by position. None for
    the first row of a ladder and for a row recorded at the same moment as the
    one before it."""
    windows: list[tuple[dt.datetime, dt.datetime] | None] = [None] * len(rows)
    for members in _ladders(rows):
        for (_before_index, before), (index, row) in zip(members, members[1:]):
            start, end = _crossing(before), _crossing(row)
            if start is not None and end is not None and start < end:
                windows[index] = (start, end)
    return tuple(windows)


def active_in_milestones(rows: Sequence[Any]) -> Callable[[Interval], bool]:
    """Whether an interval is active in the window of at least one row."""
    windows = [window for window in milestone_windows(rows) if window]
    if not windows:
        return lambda _interval: False
    first = min(start for start, _end in windows)
    last = max(end for _start, end in windows)
    return lambda interval: in_window(interval, first, last) and any(
        in_window(interval, *window) for window in windows)


# --- the milestone signal -----------------------------------------------

def _eligible_steps(members: Sequence[tuple[int, Any]]) -> dict[int, float]:
    """The marginal cost of each step that can be compared, by row position.

    The second row of a ladder is the first step, and it is left out: it is
    low in 22 of 54 real ladders, because the ladder starts inside a percent.
    Every row of a catch-up run is left out: its cost covers several percents
    or none."""
    in_run = set()
    for position in range(1, len(members)):
        if _continues_run(members[position - 1][1], members[position][1]):
            in_run.update((position - 1, position))
    steps = {}
    for position in range(2, len(members)):
        index, row = members[position]
        marginal = _milestone_value(row, "marginal_cost_usd")
        if (position in in_run or marginal is None
                or int(row["percent_threshold"])
                != int(members[position - 1][1]["percent_threshold"]) + 1):
            continue
        steps[index] = float(marginal)
    return steps


def _low_median(steps: dict[int, float], index: int) -> float | None:
    """The median of the other steps when this step is low against them."""
    if index not in steps:
        return None
    others = [cost for other, cost in steps.items() if other != index]
    if len(others) < _MIN_PEERS:
        return None
    median = statistics.median(others)
    spread = statistics.median(abs(cost - median) for cost in others)
    low = median > 0 and steps[index] < min(
        _LOW_RATIO * median, median - _LOW_DEVIATIONS * spread)
    return median if low else None


def milestone_signals(
        rows: Sequence[Any],
        sessions: Sequence[Sequence[Interval]]) -> tuple[RowSignal, ...]:
    """Each row's signal, by position. Low cost alone marks nothing, and
    neither does a session alone."""
    signals = [RowSignal()] * len(rows)
    windows = milestone_windows(rows)
    for members in _ladders(rows):
        steps = _eligible_steps(members)
        for index, _row in members:
            window = windows[index]
            if window is None:
                continue
            counted = [session for session in sessions
                       if any(in_window(span, *window) for span in session)]
            if not counted:
                continue
            crossing = window[1]
            median = _low_median(steps, index)
            signals[index] = RowSignal(
                count=len(counted), flagged=median is not None, median=median,
                continued=sum(
                    any(span.start <= crossing < span.end for span in session)
                    for session in counted))
    return tuple(signals)


# --- what the surfaces publish ------------------------------------------

def withheld_field(code: str, start: str, end: str,
                   qualifications: Sequence[str] = ()) -> kernel.EvidenceField:
    """No count, and why. The number of sessions examined is not measured."""
    return kernel.withheld(code, kernel.PopulationCoverage(
        start, end, support_units=None), qualifications)


def evidence_field(search: SessionSearch, start: str,
                   end: str) -> kernel.EvidenceField:
    """The count over one window. Zero means that no such session was found, not
    that none ran."""
    if not search.complete:
        return withheld_field(
            kernel.WithheldCause.SIGNAL_UNAVAILABLE.value, start, end,
            ("session_inventory_incomplete", *search.reasons))
    qualifications = []
    if search.sessions:
        qualifications = ["account_unknown", "cost_unknown"]
        if any(span.anchor == "mtime"
               for session in search.sessions for span in session):
            qualifications.append("time_from_mtime")
    return kernel.available(
        len(search.sessions), kernel.PopulationCoverage(
            start, end, support_units=search.examined), qualifications)


def field_to_wire(field: kernel.EvidenceField) -> dict[str, Any]:
    return _cctally()._cctally_diagnosis._evidence_to_wire(field)


def field_digest(field: kernel.EvidenceField) -> str:
    """The published field and nothing else, so that two surfaces with one
    answer have one generation."""
    return hashlib.sha256(json.dumps(
        field_to_wire(field), sort_keys=True).encode()).hexdigest()


def incomplete_line(field: kernel.EvidenceField) -> str | None:
    """The line for a check that did not work. A field withheld for another
    cause says so elsewhere."""
    reasons = [_REASON_WORDS[mark] for mark in field.qualifications
               if mark in _REASON_WORDS]
    if field.value is not None or not reasons:
        return None
    return ("Sessions without a transcript: could not check, because "
            f"{' and '.join(reasons)}.")


def diagnosis_line(field: kernel.EvidenceField | None) -> str | None:
    """The line of `explain`, which is there only when it says something."""
    if field is None or field.value == 0:
        return None
    if field.value is None:
        return incomplete_line(field)
    seem, they = (("seems", "it") if field.value == 1 else ("seem", "they"))
    return (f"Sessions without a transcript: {field.value} {seem} to have been "
            f"active in this window. Whether {they} used quota, how much, and "
            "on which account is unknown.")


def _low_cost_note(row: Any, signal: RowSignal, where: str) -> str:
    money = _cctally()._fmt_usd_accounting
    one = signal.count == 1
    note = (
        f"Low cost at {int(row['percent_threshold'])}%{where}: "
        f"{money(float(row['marginal_cost_usd']), 2)}, against a median of "
        f"{money(signal.median, 2)} per 1% this week. {signal.count} Claude "
        f"Code {'session' if one else 'sessions'} that left no transcript "
        f"{'seems' if one else 'seem'} to have been active before this "
        f"crossing. If {'it' if one else 'they'} used this quota, "
        f"{'its' if one else 'their'} cost is missing here.")
    if signal.continued:
        who = ("It seems" if one else
               f"{signal.continued} of them "
               f"{'seems' if signal.continued == 1 else 'seem'}")
        note += (f" {who} to have continued after it, so the next percent can "
                 "be low too.")
    return note


@dataclass(frozen=True)
class MilestoneDisclosure:
    """What a milestone table says about such sessions, by row position."""

    signals: tuple[RowSignal, ...] = ()
    field: kernel.EvidenceField | None = None

    def row_keys(self, index: int) -> dict[str, Any]:
        """The keys to add to that row's JSON entry."""
        if not self.signals or not self.signals[index].count:
            return {}
        keys: dict[str, Any] = {
            "sessionsWithoutTranscript": self.signals[index].count}
        if self.signals[index].flagged:
            keys["marginalCostLowSignal"] = LOW_COST_SIGNAL
        return keys

    def payload_keys(self) -> dict[str, Any]:
        if self.field is None:
            return {}
        return {"sessionsWithoutTranscript": field_to_wire(self.field)}

    def notes(self, rows: Sequence[Any]) -> list[str]:
        """The lines above the table. A threshold that the table shows twice,
        as it can after a quota credit, is named with its row number."""
        if self.field is None:
            return []
        line = incomplete_line(self.field)
        shown = [int(row["percent_threshold"]) for row in rows]
        return ([line] if line else []) + [
            _low_cost_note(row, signal, f" (row {number})"
                           if shown.count(shown[number - 1]) > 1 else "")
            for number, (row, signal) in enumerate(
                zip(rows, self.signals), start=1) if signal.flagged]


def milestone_disclosure(rows: Sequence[Any]) -> MilestoneDisclosure:
    """The disclosure for exactly the rows a command is about to show."""
    windows = [window for window in milestone_windows(rows) if window]
    if not windows:
        return MilestoneDisclosure()
    search = find_sessions_without_transcript(
        active_in_milestones(rows), read_session_files)
    start, end = (moment.isoformat().replace("+00:00", "Z") for moment in (
        min(start for start, _end in windows),
        max(end for _start, end in windows)))
    return MilestoneDisclosure(
        milestone_signals(rows, search.sessions),
        evidence_field(search, start, end))
