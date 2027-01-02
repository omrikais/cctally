"""Claude sessions without a transcript: a cheap percent says why (#1279).

Claude Code can use quota without writing a transcript. cctally then shows a
percent that cost less than it did, and said nothing. Each test names the wrong
output a user would see.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import load_script, redirect_paths

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 26, 12, tzinfo=UTC)
WEEK = "2026-12-26"
OTHER = "0198aaaa-0000-4000-8000-0000000000ff"


def _id(number: int) -> str:
    return f"0198aaaa-0000-4000-8000-{number:012d}"


def _at(hours: float) -> dt.datetime:
    return T0 + dt.timedelta(hours=hours)


def _z(moment: dt.datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A Claude home whose folders can have any birth time on any system."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    module = ns["_cctally_unlogged_sessions"]
    times: dict[str, tuple] = {}
    monkeypatch.setattr(module, "_folder_times", lambda path: times[str(path)])
    root = tmp_path / ".claude"
    (root / "projects").mkdir(parents=True, exist_ok=True)

    def folder(number, born, changed, at=root):
        made = at / "session-env" / _id(number)
        made.mkdir(parents=True)
        times[str(made)] = tuple(
            None if moment is None else moment.timestamp()
            for moment in (born, changed))

    def transcript(stem, first_id, at=root, **stat):
        made = at / "projects" / "-work" / f"{stem}.jsonl"
        made.parent.mkdir(parents=True, exist_ok=True)
        made.write_text('{"type":"summary"}\n' + json.dumps(
            {"sessionId": first_id}) + "\n")
        if stat:
            os.utime(made, (stat["mtime"].timestamp(),) * 2)
        return str(made)

    def history(*entries, at=root):
        (at / "history.jsonl").write_text("".join(
            json.dumps({"display": text, "sessionId": _id(number)}) + "\n"
            for number, text in entries))

    return SimpleNamespace(
        ns=ns, module=module, root=root, path=tmp_path, folder=folder,
        transcript=transcript, history=history)


def _always(_interval):
    return True


def _unreadable_cache():
    raise sqlite3.DatabaseError("refused")


# --- who is a session without a transcript ------------------------------

def _second_root(home, monkeypatch):
    other = home.path / "second"
    (other / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", f"{home.root},{other}")
    home.transcript(_id(1), _id(1), at=other)


def _indexed_inner_id(home, _monkeypatch):
    return [("/gone/renamed.jsonl", _id(1))]


def _inner_id_not_indexed(home, _monkeypatch):
    home.transcript("renamed", _id(1), mtime=_at(-900))


def _stale_filename_fallback(home, _monkeypatch):
    path = home.transcript(OTHER, _id(1), mtime=_at(-900))
    return [(path, OTHER)]


def _filename_with_another_inner_id(home, _monkeypatch):
    home.transcript(_id(1), OTHER)


def _deleted_transcript(home, _monkeypatch):
    return [(f"/gone/{_id(1)}.jsonl", OTHER)]


def _only_slash_commands(home, _monkeypatch):
    home.history((1, "/clear"), (2, "a prompt"), (1, "/exit"))


@pytest.mark.parametrize("match", [
    _second_root, _indexed_inner_id, _inner_id_not_indexed,
    _stale_filename_fallback, _filename_with_another_inner_id,
    _deleted_transcript, _only_slash_commands,
], ids=lambda match: match.__name__.strip("_"))
def test_a_session_with_a_trace_is_no_false_alarm(home, monkeypatch, match):
    """A warning about a session whose cost cctally already counts, or that
    never had a prompt. Without the trace the same folder is counted."""
    home.folder(1, _at(0), _at(1))
    find = home.module.find_sessions_without_transcript
    bare = find(_always, lambda: [])
    assert (bare.complete, len(bare.sessions)) == (True, 1)
    stored = match(home, monkeypatch) or []
    matched = find(_always, lambda: stored)
    assert (matched.complete, matched.sessions) == (True, ())


def test_a_prompt_outweighs_slash_commands(home):
    """A missed session, because its user also typed a slash command."""
    home.folder(1, _at(0), _at(1))
    home.history((1, "/model"), (1, "write a test"))
    found = home.module.find_sessions_without_transcript(_always, lambda: [])
    assert len(found.sessions) == 1


def test_an_odd_history_line_is_skipped(home):
    """No table at all, because one line of the history has another shape."""
    home.folder(1, _at(0), _at(1))
    home.history((1, "/model"))
    with open(home.root / "history.jsonl", "a") as history:
        history.write(json.dumps(
            {"display": "x", "sessionId": {"sessionId": _id(1)}}) + "\n")
    found = home.module.find_sessions_without_transcript(_always, lambda: [])
    assert (found.complete, found.sessions) == (True, ())


# --- what cannot be checked ---------------------------------------------

def _loop(path: Path) -> None:
    """A path that exists and cannot be read, for every user."""
    if path.is_dir():
        path.rmdir()
    path.symlink_to(path.name)


@pytest.mark.parametrize("reason, damage", [
    ("session_env_unreadable", lambda h: _loop(
        h.path / ".config" / "claude" / "session-env")),
    ("cache_unreadable", lambda h: None),
    ("history_unreadable", lambda h: (h.root / "history.jsonl").mkdir()),
    ("transcripts_unreadable", lambda h: _loop(h.root / "projects")),
])
def test_an_unreadable_input_is_no_zero_and_no_count(home, reason, damage):
    """"No such sessions", or a count of sessions whose transcript could not be
    seen, from a check that did not work. When no folder is in the window,
    nothing else is needed, so the zero is real."""
    (home.path / ".config" / "claude").mkdir(parents=True)
    home.folder(1, _at(0), _at(1))
    damage(home)
    reader = (_unreadable_cache if reason == "cache_unreadable"
              else lambda: [])
    find = home.module.find_sessions_without_transcript
    needed = find(_always, reader)
    assert (needed.complete, needed.sessions, needed.reasons) == (
        False, (), (reason,))
    field = home.module.evidence_field(needed, "a", "b")
    assert (field.state, field.code, field.value) == (
        "withheld", "signal_unavailable", None)
    assert field.qualifications == ("session_inventory_incomplete", reason)

    idle = find(lambda _interval: False, reader)
    if reason == "session_env_unreadable":
        assert idle.reasons == (reason,)
    else:
        assert home.module.evidence_field(idle, "a", "b").value == 0


def test_a_transcript_that_cannot_be_opened_is_not_ignored(home):
    """A session counted although its transcript is there but not readable."""
    home.folder(1, _at(0), _at(1))
    os.chmod(home.transcript("renamed", _id(1)), 0)
    found = home.module.find_sessions_without_transcript(_always, lambda: [])
    assert found.reasons == ("transcripts_unreadable",)


# --- when it was active -------------------------------------------------

@pytest.mark.parametrize("born, changed, expected", [
    (0, 6, (0, 6, "birthtime")),
    (0, 6.01, (0, 0, "birthtime")),
    (None, 3, (3, 3, "mtime")),
    (5, 3, (3, 3, "mtime")),
], ids=["six hours", "longer", "no birth time", "a copy that kept its time"])
def test_the_span_of_a_folder(home, born, changed, expected):
    """A session reported on a day on which it did not run."""
    home.folder(1, None if born is None else _at(born), _at(changed))
    found = home.module.find_sessions_without_transcript(_always, lambda: [])
    ((span,),) = found.sessions
    assert (span.start, span.end, span.anchor) == (
        _at(expected[0]), _at(expected[1]), expected[2])
    marks = home.module.evidence_field(found, "a", "b").qualifications
    assert ("time_from_mtime" in marks) == (expected[2] == "mtime")
    assert marks[:2] == ("account_unknown", "cost_unknown")


@pytest.mark.parametrize("start, end, milestone, diagnosis", [
    (-2, -1, False, False), (-2, 0, False, True), (0, 0, False, True),
    (-1, 1, True, True), (10, 11, True, False), (10.5, 11, False, False),
])
def test_the_edges_of_both_windows(home, start, end, milestone, diagnosis):
    """A session counted in two percents, or in a window it did not touch."""
    span = home.module.Interval(_at(start), _at(end), "birthtime")
    assert home.module.in_window(span, _at(0), _at(10)) is milestone
    assert home.module.in_half_open(span, _at(0), _at(10)) is diagnosis


# --- which percent is marked --------------------------------------------

def _ladder(marginals, *, first=1, start=0.0, event=0, snapshot=100):
    """One crossing per hour. The n-th marginal belongs to the n-th row."""
    return [{"percent_threshold": first + i, "marginal_cost_usd": cost,
             "captured_at_utc": _z(_at(start + i)),
             "usage_snapshot_id": snapshot + i, "account_key": "unattributed",
             "week_start_date": WEEK, "reset_event_id": event}
            for i, cost in enumerate(marginals)]


STEADY = [None, 10.0, 10.1, 9.9, 10.2, 9.8, 10.0, 10.1, 5.0, 10.0]


def _sessions(module, *spans):
    return [(module.Interval(_at(a), _at(b), "birthtime"),) for a, b in spans]


def _catch_up(rows, *indexes):
    for index in indexes:
        for key in ("usage_snapshot_id", "captured_at_utc"):
            rows[index][key] = rows[indexes[0]][key]
    return rows


@pytest.mark.parametrize("rows, spans, index, count, flagged", [
    (_ladder(STEADY), [(7.5, 9)], 8, 1, True),
    (_ladder(STEADY), [(8.2, 8.5)], 9, 1, False),
    (_ladder(STEADY), [], 8, 0, False),
    (_ladder([None, 5.0] + STEADY[2:8]), [(0.5, 0.6)], 1, 1, False),
    (_catch_up(_ladder(STEADY), 8, 9), [(7.5, 7.6)], 8, 1, False),
    (_ladder(STEADY[:6] + [5.0]), [(5.5, 5.6)], 6, 1, False),
    (_ladder(STEADY[:7] + [5.0]), [(6.5, 6.6)], 7, 1, True),
    (_ladder([None, 10, 4, 16, 6, 14, 8, 12, 5.0]), [(7.5, 7.6)], 8, 1, False),
    (_ladder(STEADY[:8] + [None]), [(7.5, 7.6)], 8, 1, False),
], ids=["low", "normal cost", "no session", "first step of the ladder",
        "first row of a catch-up run", "four peers", "five peers",
        "a week that varies as much", "no cost"])
def test_which_step_is_marked(home, rows, spans, index, count, flagged):
    """A mark on a percent that is not low, or that is low for a reason the
    table already states; or no mark on the one that is."""
    signals = home.module.milestone_signals(
        rows, _sessions(home.module, *spans))
    assert (signals[index].count, signals[index].flagged) == (count, flagged)
    assert not any(signal.flagged for i, signal in enumerate(signals)
                   if i != index)


def test_a_session_across_a_catch_up_run_counts_once(home):
    """One session counted again for every percent recorded at one moment."""
    rows = _catch_up(_ladder(STEADY), 4, 5, 6)
    rows[7]["captured_at_utc"] = _z(_at(7))
    signals = home.module.milestone_signals(
        rows, _sessions(home.module, (3.5, 6.5)))
    assert [signal.count for signal in signals] == [
        0, 0, 0, 0, 1, 0, 0, 1, 0, 0]
    assert signals[4].continued == 1


def test_one_id_in_two_homes_is_not_active_in_between(home, monkeypatch):
    """A week of warnings from one session that was copied to another home."""
    other = home.path / "second"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", f"{home.root},{other}")
    home.folder(1, _at(-1), _at(0.5))
    home.folder(1, _at(8.5), _at(8.6), at=other)
    rows = _ladder(STEADY)
    found = home.module.find_sessions_without_transcript(_always, lambda: [])
    assert len(found.sessions) == 1
    signals = home.module.milestone_signals(rows, found.sessions)
    assert [i for i, signal in enumerate(signals) if signal.count] == [1, 9]


@pytest.mark.parametrize("span, active", [
    ((10, 10), lambda m: lambda i: m.in_half_open(i, _at(0), _at(10))),
    ((12, 13), lambda m: m.active_in_milestones(
        _ladder(STEADY) + _ladder(STEADY, start=20, event=1))),
], ids=["the excluded end", "between two ladders"])
def test_a_folder_outside_the_window_needs_no_other_input(home, span, active):
    """"Could not check" because of a folder that no shown figure needs."""
    home.folder(1, *map(_at, span))
    found = home.module.find_sessions_without_transcript(
        active(home.module), _unreadable_cache)
    assert (found.complete, found.examined, found.sessions) == (True, 0, ())


# --- what the commands say ----------------------------------------------

#: Percents 71 to 83, one crossing per hour. 81% is the tenth step.
INCIDENT = [57.27, 57.27, 57.9, 56.8, 57.1, 57.5, 56.9, 57.27, 57.27, 57.4,
            44.02, 57.0, 57.6]
LOW = 10


def _seed(ns, *ladders):
    """The week, its milestones and an empty cache, by the real openers."""
    week = (WEEK, "2027-01-02", "2026-12-26T00:00:00Z", "2027-01-02T00:00:00Z")
    conn = ns["open_db"]()
    try:
        conn.execute(
            "INSERT INTO weekly_usage_snapshots (captured_at_utc, "
            "week_start_date, week_end_date, week_start_at, week_end_at, "
            "weekly_percent, source, payload_json) "
            "VALUES (?,?,?,?,?,83.0,'test','{}')", (_z(_at(40)), *week))
        conn.execute(
            "INSERT INTO weekly_cost_snapshots (captured_at_utc, "
            "week_start_date, week_end_date, week_start_at, week_end_at, "
            "cost_usd, mode) VALUES (?,?,?,?,?,4700.0,'auto')",
            (_z(_at(40)), *week))
        for row in (row for ladder in ladders for row in ladder):
            conn.execute(
                "INSERT INTO percent_milestones (captured_at_utc, "
                "week_start_date, week_end_date, week_start_at, week_end_at, "
                "percent_threshold, cumulative_cost_usd, marginal_cost_usd, "
                "usage_snapshot_id, cost_snapshot_id, reset_event_id, "
                "account_key) VALUES (?,?,?,?,?,?,?,?,?,1,?,?)",
                (row["captured_at_utc"], *week, row["percent_threshold"],
                 57.0 * row["percent_threshold"], row["marginal_cost_usd"],
                 row["usage_snapshot_id"], row["reset_event_id"],
                 row["account_key"]))
        conn.commit()
    finally:
        conn.close()
    ns["open_cache_db"]().close()


def _ten_sessions(home):
    """Six ran before the 81% crossing. Four of ten went on after it."""
    for number in range(10):
        home.folder(number, _at(LOW - 0.5), _at(LOW - 0.2 if number < 6
                                                else LOW + 0.5))


@pytest.fixture
def incident(home, monkeypatch):
    monkeypatch.setenv("CCTALLY_AS_OF", _z(_at(48)))
    monkeypatch.setenv("TZ", "Etc/UTC")
    monkeypatch.setenv("CODEX_HOME", str(home.path / ".codex"))
    _seed(home.ns, _ladder(INCIDENT, first=71))
    return home


def _run(home, capsys, *argv):
    args = home.ns["build_parser"]().parse_args(list(argv))
    code = args.func(args)
    out = capsys.readouterr().out
    assert code == 0, out
    return out


def _claude(payload):
    for source in payload.get("sources", ()):
        if source["source"] == "claude":
            return source["data"]
    return payload


NOTE = (
    "Low cost at 81%: $44.02, against a median of $57.27 per 1% this week. "
    "10 Claude Code sessions that left no transcript seem to have been active "
    "before this crossing. If they used this quota, their cost is missing "
    "here. 4 of them seem to have continued after it, so the next percent can "
    "be low too.")


@pytest.mark.parametrize("argv", [
    ("percent-breakdown",), ("report", "--detail"),
    ("percent-breakdown", "--account", "unattributed"),
    ("report", "--detail", "--account", "unattributed"),
], ids=" ".join)
def test_a_cheap_percent_says_that_sessions_are_missing(
        incident, capsys, argv):
    """81% for $44.02 with no word about ten runs whose cost is missing."""
    _ten_sessions(incident)
    out = _run(incident, capsys, *argv)
    assert [line for line in out.splitlines() if line.startswith("Low cost")
            ] == [NOTE]
    assert out.index("Low cost") < out.index("Marginal Cost")


@pytest.mark.parametrize("argv", [
    ("percent-breakdown",), ("report", "--detail"),
    ("report", "--detail", "--source", "all"),
], ids=" ".join)
def test_the_json_names_the_sessions_of_each_percent(incident, capsys, argv):
    """A script that reads the cheap percent and gets no sign beside it."""
    _ten_sessions(incident)
    payload = _claude(json.loads(_run(incident, capsys, *argv, "--json")))
    keys = {row["percentThreshold"]: (
        row.get("sessionsWithoutTranscript"), row.get("marginalCostLowSignal"))
        for row in payload["milestones"]}
    assert keys.pop(81) == (10, "sessions_without_transcript")
    assert keys.pop(82) == (4, None)
    assert set(keys.values()) == {(None, None)}
    field = payload["sessionsWithoutTranscript"]
    assert (field["state"], field["value"]) == ("available", 10)
    assert field["qualifications"] == ["account_unknown", "cost_unknown"]
    assert field["population"]["supportUnits"] == 10
    assert (field["population"]["requestedStart"],
            field["population"]["requestedEnd"]) == (_z(_at(0)), _z(_at(12)))
    assert _id(1) not in json.dumps(payload)


@pytest.mark.parametrize("before, across, note", [
    (1, 0, "1 Claude Code session that left no transcript seems to have been "
           "active before this crossing. If it used this quota, its cost is "
           "missing here."),
    (0, 1, "If it used this quota, its cost is missing here. It seems to have "
           "continued after it, so the next percent can be low too."),
    (2, 1, "1 of them seems to have continued after it, so the next percent "
           "can be low too."),
])
def test_the_note_counts_one_session_in_plain_words(
        incident, capsys, before, across, note):
    """"1 sessions seem", or a warning about the next percent without cause."""
    for number in range(before + across):
        incident.folder(number, _at(LOW - 0.5),
                        _at(LOW - 0.2 if number < before else LOW + 0.5))
    assert _run(incident, capsys, "percent-breakdown").count(note + "\n") == 1


@pytest.mark.parametrize("argv", [
    ("percent-breakdown",), ("report", "--detail")], ids=" ".join)
def test_a_failed_check_is_one_line_and_not_an_error(incident, capsys, argv):
    """No table at all, or silence, because the cache could not be read."""
    import _cctally_core
    _ten_sessions(incident)
    os.chmod(_cctally_core.CACHE_DB_PATH, 0)
    try:
        out = _run(incident, capsys, *argv)
        payload = json.loads(_run(incident, capsys, *argv, "--json"))
    finally:
        os.chmod(_cctally_core.CACHE_DB_PATH, 0o600)
    assert "$44.02" in out and "Low cost" not in out
    assert out.count("Sessions without a transcript: could not check, because "
                     "the cctally cache is not readable.\n") == 1
    assert payload["sessionsWithoutTranscript"]["qualifications"] == [
        "session_inventory_incomplete", "cache_unreadable"]


def test_one_threshold_in_two_ladders_is_marked_once(home, capsys):
    """After a quota credit `report --detail` shows 9% twice. The mark must
    not land on the ladder in which nothing ran."""
    _seed(home.ns, _ladder(STEADY),
          _ladder(STEADY, start=20, event=1, snapshot=200))
    home.folder(1, _at(7.5), _at(7.6))
    rows = json.loads(_run(home, capsys, "report", "--detail", "--json"))[
        "milestones"]
    marked = [(number, row["percentThreshold"], row["capturedAt"])
              for number, row in enumerate(rows, start=1)
              if row.get("sessionsWithoutTranscript")]
    assert [row[1:] for row in marked] == [(9, _z(_at(8)))]
    text = _run(home, capsys, "report", "--detail")
    assert text.count("Low cost at 9%") == 1
    assert f"Low cost at 9% (row {marked[0][0]}): " in text


@pytest.mark.parametrize("argv", [
    ("report",), ("report", "--json"),
    ("report", "--detail", "--format", "md"),
    ("report", "--detail", "--source", "all"),
    ("report", "--detail", "--source", "all", "--format", "md"),
], ids=" ".join)
def test_a_report_without_milestones_searches_nothing(
        incident, capsys, monkeypatch, argv):
    """A slower report for an answer that it does not show."""
    def refuse(*_args):
        raise AssertionError("searched")
    monkeypatch.setattr(
        incident.module, "find_sessions_without_transcript", refuse)
    _run(incident, capsys, *argv)


# --- `explain` ----------------------------------------------------------

EXPLAIN = ("explain", "--start-at", _z(_at(0)), "--end-at", _z(_at(48)))


@pytest.mark.parametrize("sessions, source, line", [
    (10, "claude", "10 seem to have been active in this window. Whether they "
                   "used quota, how much, and on which account is unknown."),
    (1, "all", "1 seems to have been active in this window. Whether it used "
               "quota, how much, and on which account is unknown."),
    (0, "claude", None),
])
def test_explain_says_that_its_cost_may_not_be_all(
        incident, capsys, sessions, source, line):
    """An account of where the cost went that is silent about sessions whose
    cost it cannot know; or a line about them when there were none."""
    for number in range(sessions):
        incident.folder(number, _at(1), _at(2))
    incident.folder(99, _at(-3), _at(-2))
    out = _run(incident, capsys, *EXPLAIN, "--source", source).splitlines()
    shown = [i for i, one in enumerate(out)
             if one.startswith("Sessions without a transcript: ")]
    assert [out[i] for i in shown] == (
        [f"Sessions without a transcript: {line}"] if line else [])
    assert all(out[i - 1].startswith("Denominator ") for i in shown)
    results = json.loads(_run(
        incident, capsys, *EXPLAIN, "--source", source, "--json"))["results"]
    field = results[0]["sessionsWithoutTranscript"]
    assert (field["state"], field["value"]) == ("available", sessions)
    assert field["population"]["supportUnits"] == sessions
    assert "sessionInventory" in results[0]["generation"]
    for other in results[1:]:
        assert "sessionsWithoutTranscript" not in other
        assert "sessionInventory" not in (other["generation"] or {})


@pytest.mark.parametrize("argv", [
    ("percent-breakdown",), ("report", "--detail"), EXPLAIN,
], ids=lambda argv: argv[0])
def test_a_closed_config_folder_fails_no_command(
        incident, capsys, monkeypatch, argv):
    """Exit 1 and a path instead of the table, because `CLAUDE_CONFIG_DIR`
    names a folder below one that this user may not open."""
    closed = incident.path / "closed"
    (closed / "claude").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(closed / "claude"))
    closed.chmod(0)
    try:
        out = _run(incident, capsys, *argv)
    finally:
        closed.chmod(0o700)
    assert out.count("Sessions without a transcript: could not check, because "
                     "Claude Code's session-env folder is not readable.\n"
                     ) == 1
    assert str(closed) not in out


def test_explain_says_when_it_could_not_check(incident, capsys):
    """A silence that reads as "no such sessions"."""
    incident.folder(1, _at(1), _at(2))
    (incident.root / "history.jsonl").mkdir()
    assert ("Sessions without a transcript: could not check, because Claude "
            "Code's history.jsonl is not readable.\n") in _run(
                incident, capsys, *EXPLAIN)


@pytest.mark.parametrize("source, visible, code", [
    ("claude", True, "provider_unavailable"),
    ("claude", False, "transcripts_not_visible"),
    ("codex", True, None), ("antigravity", True, None),
])
def test_an_unreadable_provider_publishes_no_count(
        incident, source, visible, code):
    """A count, or a zero, beside a provider whose stores were not read; and a
    hint about folders to a caller who may not see transcripts."""
    sources = incident.ns["_load_sibling"]("_cctally_diagnosis_sources")
    scope = sources.DiagnosisScope(
        source=source, account_key=None, window_start=_at(0),
        window_end=_at(48), effective_speed=None, display_tz="UTC")
    result = sources._unavailable_provider_result(
        scope, transcripts_visible=visible)
    field = result.sessions_without_transcript
    assert (field and field.code) == code
    assert result.generation is None
    assert incident.module.diagnosis_line(field) is None


def _without_the_signal(value):
    """The published answer without the clock and the keys of this feature."""
    if isinstance(value, dict):
        return {key: _without_the_signal(one) for key, one in value.items()
                if key not in {"sessionsWithoutTranscript", "generatedAt",
                               "marginalCostLowSignal", "sessionInventory",
                               "generationId", "measuredAt"}}
    if isinstance(value, list):
        return [_without_the_signal(one) for one in value]
    return value


def _stored(home):
    data = home.path / ".local" / "share" / "cctally"
    rows = {}
    for name in ("stats.db", "cache.db"):
        conn = sqlite3.connect(f"file:{data / name}?mode=ro", uri=True)
        try:
            rows[name] = list(conn.iterdump())
        finally:
            conn.close()
    return rows, {path.name: path.read_bytes()
                  for path in sorted((data / "journal").glob("*"))
                  if path.is_file()}


def test_the_sign_changes_no_figure_and_no_store(incident, capsys):
    """Another cost, percent or verdict, or a guess that became history."""
    commands = [("percent-breakdown", "--json"),
                ("report", "--detail", "--json"), (*EXPLAIN, "--json")]
    before = [json.loads(_run(incident, capsys, *argv)) for argv in commands]
    stored = _stored(incident)
    _ten_sessions(incident)
    after = [json.loads(_run(incident, capsys, *argv)) for argv in commands]
    assert before != after
    assert (_without_the_signal(before) == _without_the_signal(after))
    assert _stored(incident) == stored
