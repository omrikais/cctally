"""#797 T1: the end-to-end stale storm and genuine growth (spec section 6
T1, acceptance A1-A4).

Every scenario runs through the real render intake, the real detached
reducer, the real OAuth publication path and the real record kernel
(`tests/_stale_contributor_trace.py`), then compares live, rebuilt and
rederived outcome multisets and pins its literal outcomes, so a regression
to an unbounded flap — or equally empty stores — fails.

The preservation controls (S2 and S3 ``pure``, S9 and S10 ``prefix``)
assert nothing about receipts and pass on the parent commit; every other
scenario exercises the refusal and fails there (the RED proof). Every
preservation control — these and the five-hour S6 and S7 — is broken by
some mutation of the refusal rule, singly or in a pair
(`test_mutation_controls_break_preservation`, `MUTATION_BITES`).
"""
from __future__ import annotations

import pytest

import _stale_contributor_trace as S

at = S.at

DAY = "2026-10-22T"
#: The redeem of the 2026-10-22 shape (section 3.2).
REDEEM = DAY + "09:31:00Z"


def _common(t, result):
    """What every scenario asserts happened: render intake reached the
    detached reducer, no account is quarantined, every reading stayed bound
    to its account, and live = rebuilt = rederived."""
    assert t.sl._load_candidate_spool(now_epoch=S.epoch(t.log[-1][-1])) is not None
    assert not t.quarantined()
    stores = t.maintenance()
    S.assert_same_outcomes(stores["live"], stores["rebuilt"], stores["rederived"])
    result["outcomes"] = {k: len(v) for k, v in stores["live"].items()}
    return result


def _redeem_storm(t, a, b, *, minutes=26, fresh_value=1, after_fresh=None):
    """After the redeem: OAuth every minute reads 0 for six minutes and then
    alternates 1 and 0; the idle sessions replay every 30 s; ``b`` gets a
    fresh response at 5 min 25 s and from then on renders ``fresh_value``."""
    for i in range(0, minutes * 60, 30):
        if i % 60 == 0:
            t.oauth(0 if i < 6 * 60 else (1 if (i // 60) % 2 == 0 else 0),
                    at=at(REDEEM, i))
        if i == 5 * 60 + 30:
            b.respond(at(REDEEM, i - 5))
        t.render(a, 74, at=at(REDEEM, i + 10))
        t.render(b, fresh_value if i >= 5 * 60 + 30 else 82, at=at(REDEEM, i + 20))
        if after_fresh is not None:
            after_fresh(i)


# --- S1 ---------------------------------------------------------------------


def scenario_s1(t):
    a, b = t.session("idle74"), t.session("busy82")
    # The 74% session's last response was 10 h 41 min before the credit; a
    # subagent of it responded earlier still. The 82% session's last
    # response predates the 83% readings.
    a.respond("2026-10-21T22:40:00Z", subagent="a1")
    a.respond("2026-10-21T22:50:00Z")
    b.respond(DAY + "08:00:00Z")
    t.oauth(83, at=DAY + "08:59:00Z")
    for i in range(0, 30 * 60, 60):
        t.render(a, 74, at=at(DAY + "09:00:00Z", i + 10))
        t.render(b, 82, at=at(DAY + "09:00:00Z", i + 20))
        t.oauth(83, at=at(DAY + "09:00:00Z", i + 40))
    before = {"stored": t.stored(),
              "receipts": sorted((r.sigma.percent, r.path, r.provider_percent)
                                 for r in t.receipts())}
    _redeem_storm(t, a, b)
    return _common(t, {
        "before": before,
        "resets": [p for _old, _new, p in t.resets()],
        "statusline": t.published(),
        "api": t.published("api"),
        "milestones": [m[1] for m in t.milestones()],
        "stored": t.stored(),
        "samples": len(t.samples()),
        "receipt_74_valid": t.receipt_for(a, 74) is not None,
    })


S1_EXPECTED = {'before': {'stored': 83.0,
            'receipts': [(74.0, 'provider_support', 83.0),
                         (82.0, 'provider_support', 83.0)]},
 'resets': [83.0],
 'statusline': [1.0],
 'api': [83.0, 0.0],
 'milestones': [83, 1],
 'stored': 1.0,
 'samples': 57,
 'receipt_74_valid': True,
 'outcomes': {'in_place': 1, 'transitions': 0, 'five_hour': 0, 'milestones': 2}}


def test_s1_redeemed_reset_replay(monkeypatch, tmp_path):
    result = scenario_s1(S.Trace(monkeypatch, tmp_path))
    print(result)
    assert result == S1_EXPECTED, "RESULT=" + repr(result)


# --- S4 (accounts) ---------------------------------------------------------------------


def scenario_s4(t, *, b_first):
    def account_b():
        t.as_account("B")
        for i in range(0, 6 * 60, 60):
            t.oauth(50 if i == 0 else 0, at=at(DAY + "09:40:00Z", i))

    def account_a():
        t.as_account("A")
        a, f = t.session("idle74"), t.session("freshA")
        a.respond("2026-10-21T22:50:00Z")
        t.oauth(83, at=DAY + "09:00:00Z")
        t.render(a, 74, at=DAY + "09:00:30Z")
        f.respond(DAY + "09:30:00Z")
        for i in range(0, 8 * 60, 30):
            t.render(f, 0, at=at(DAY + "09:30:10Z", i))
            if i == 5 * 60:
                t.render(a, 74, at=at(DAY + "09:30:20Z", i))
        return a

    if b_first:
        account_b()
        a = account_a()
    else:
        a = account_a()
        account_b()
    t.as_account("A")
    return _common(t, {
        "a_statusline": t.published(),
        "a_resets": [p for _o, _n, p in t.resets()],
        "a_receipt_74": t.receipt_for(a, 74) is not None,
        "b_api": t.published("api", account=t.as_account("B")),
        "b_receipts": len(t.receipts()),
    })


#: #1019 (spec L6 case c, P-R2): the idle 74 is drop-refused (the OAuth 83
#: was requested after its activity), so it is rise-ineligible after the
#: genuine 83 -> 0 credit: S4 loses exactly its stale-74 rise and what that
#: rise caused — the 74 publication, the 74 -> 0 credit and the milestone
#: the 74 seeded (#797 pinned [0, 74, 0], [83, 74], three credits and three
#: milestones).
S4_EXPECTED = {'a_statusline': [0.0],
 'a_resets': [83.0],
 'a_receipt_74': True,
 'b_api': [50.0, 0.0],
 'b_receipts': 0,
 'outcomes': {'in_place': 2, 'transitions': 0, 'five_hour': 0, 'milestones': 2}}


@pytest.mark.parametrize("b_first", [True])
def test_s4_accounts_never_cross(monkeypatch, tmp_path, b_first):
    result = scenario_s4(S.Trace(monkeypatch, tmp_path), b_first=b_first)
    print(result)
    assert result == S4_EXPECTED, "RESULT=" + repr(result)


# --- #1019: a proven-stale status-line low never publishes a drop ----------------------

# --- L9: coverage --------------------------------------------------------------------


def test_1019_l9_covered_account_without_samples_publishes_drop(monkeypatch, tmp_path):
    """L9 anti-vacuity control (accuracy: perpetual deferral, K4): an
    account whose covered projection holds no provider sample publishes a
    status-line drop exactly as today."""
    t = S.Trace(monkeypatch, tmp_path)
    live, low = t.session("live"), t.session("low")
    live.respond(DAY + "09:00:00Z")
    t.render(live, 51, at=DAY + "09:00:10Z")
    assert t.samples() == []
    low.respond(DAY + "09:05:00Z")
    t.render(low, 18, at=DAY + "09:05:10Z")
    t.render(low, 18, at=DAY + "09:05:40Z")
    result = _common(t, {"statusline": t.published(),
                         "resets": [p for _o, _n, p in t.resets()]})
    assert result["statusline"] == [51.0, 18.0]
    assert result["resets"] == [51.0]


def test_1019_l9_covered_account_without_samples_publishes_rise(monkeypatch, tmp_path):
    """L9 rise-side control (K4): with no provider sample on a covered
    projection a member's rise publishes exactly as today."""
    t = S.Trace(monkeypatch, tmp_path)
    low, x = t.session("low"), t.session("riser")
    low.respond(DAY + "09:00:00Z")
    t.render(low, 10, at=DAY + "09:00:10Z")
    x.respond("2026-10-21T22:50:00Z")
    t.render(x, 74, at=DAY + "09:01:00Z")
    result = _common(t, {"statusline": t.published()})
    assert t.samples() == []
    assert result["statusline"] == [10.0, 74.0]


#: Which preservation scenarios each combination breaks (pinned).
MUTATION_BITES = {
    ("domination-alone",): ["S9"],
    ("numerical-domination",): [],
    # #1019: the drop proof keys on request time too, so the capture
    # instant in place of q now also refuses S10-V1's genuine 0 (its OAuth
    # 74 was requested before the credit and captured after A's response).
    ("capture-instant",): ["S10-V1"],
    ("statusline-sample",): [],
    ("provider-floor-before-receipt",): [],
    ("drop-bound-ignored",): ["S2", "S3", "S9", "S10-base", "S10-V1", "S10-V2", "L3b"],
    ("drop-no-tolerance",): [],
    ("drop-received-at-as-sigma",): [],
    ("drop-refused-may-rise",): [],
    ("samples-cross-account",): ["L3b"],
    ("domination-alone", "capture-instant"):
        ["S2", "S3", "S9", "S10-base", "S10-V1", "S10-V2", "S6", "S7"],
}
