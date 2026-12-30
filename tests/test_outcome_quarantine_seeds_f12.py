"""#825/#832 Task 3.8 — the quarantine seed set, case F12 (i)-(xv) (spec 5.6).

Every trace is a review-round counterexample to a window-local taint: after the
first post-cutover legacy write, every automatic outcome is withheld for every
account until a certified recovery, and none of these traces contains a
recovery witness. Unless stated: account A, source `api`, distinct observation
ids, and the legacy recorder paused after its real append and before its
ingest. Each trace is continued across a real rebuild, a real rederive and one
further reading after each. Outcomes are compared by logical identity, payload
and multiplicity; outcomes minted BEFORE the trigger are compared separately,
so withholding cannot hide a lost earlier outcome.
"""
import pytest

import _outcome_quarantine_trace as T

E0 = "2026-10-12T12:00:00Z"
E1 = "2026-10-13T12:00:00Z"
E2 = "2026-10-14T12:00:00Z"
F14 = "2026-10-09T14:00:00Z"


def C(at, weekly, *, end=E0, five=None, five_end=F14, account="A", **extra):
    values = dict(at=f"2026-10-09T{at}:00Z" if len(at) == 5 else at,
                  weekly=weekly, week_end=end, account=account, **extra)
    if five is not None:
        values.update(five=five, five_end=five_end)
    return ("current", values)


def L(at, weekly, *, end=E0, five=None, five_end=F14, account=None, **extra):
    kind, values = C(at, weekly, end=end, five=five, five_end=five_end,
                     account=account, **extra)
    return ("legacy", values)


def _five(seq, *, weekly=5, start_minute=0, five_end=F14, hour=10):
    """Readings at ten-minute intervals from ``hour``:``start_minute``."""
    steps = []
    for index, item in enumerate(seq):
        minute = start_minute + 10 * index
        at = f"{hour + minute // 60:02d}:{minute % 60:02d}"
        kind, value = item
        maker = C if kind == "c" else L
        steps.append(maker(at, weekly, five=value, five_end=five_end))
    return steps


#: (id, pre-trigger steps, post-trigger steps (the first is the trigger), the
#: further readings after rebuild and rederive)
SEEDS = {
    # (iii) a credit confirmed BEFORE the trigger in the same window, kept;
    # then a second descent after the trigger is withheld.
    "iii": (_five([("c", 70), ("c", 20), ("c", 20)]),
            _five([("l", 70), ("c", 60), ("c", 10), ("c", 10)], start_minute=30),
            (C("11:20", 5, five=10), C("11:30", 5, five=10))),
    # (vi) a second account B with a live window at the trigger that wrote
    # nothing at the time; nothing is minted for B.
    "vi": ([C("10:00", 5, five=70), C("10:05", 9, five=70, account="B")],
           [L("10:10", 5, five=70), C("10:20", 9, five=20, account="B"),
            C("10:30", 9, five=20, account="B")],
           (C("10:40", 9, five=20, account="B"),
            C("10:50", 9, five=20, account="B"))),
    # (viii) consecutive week-end moves, the middle one excluded: (A, E0, E2)
    # must never exist.
    "viii": ([C("10:00", 70, end=E0)],
             [L("10:10", 40, end=E1), C("10:20", 10, end=E2)],
             (C("10:30", 10, end=E2), C("10:40", 10, end=E2))),
}


@pytest.fixture
def app(monkeypatch, tmp_path):
    return T.make_app(monkeypatch, tmp_path)


@pytest.mark.parametrize("seed", sorted(SEEDS))
def test_f12_seed_withholds_every_outcome_after_the_trigger(app, monkeypatch, seed):
    pre, post, further = SEEDS[seed]
    for name in ("A", "B", "unattributed"):
        T.retain_session_input(app, name)
    T.run_steps(app, monkeypatch, pre)
    before = T.outcomes(app)
    if seed == "iii":
        # The credit confirmed before the trigger exists...
        assert len(before["five_hour"]) == 1, before
    T.run_steps(app, monkeypatch, post)
    # ...and survives with identical identity and payload, while nothing is
    # minted after the trigger, for any account, in any phase.
    assert T.outcomes(app) == before, ("live", T.outcomes(app), before)
    result = T.continue_through_maintenance(app, monkeypatch, further=further)
    for phase in ("rebuilt", "after_rebuild", "after_rederive"):
        assert result[phase] == before, (phase, result[phase], before)
    assert result["live_state"]["triggers"], "the legacy write is a trigger"
    for name in ("A", "B", "unattributed"):
        assert T.account_quarantined(app, name), name
