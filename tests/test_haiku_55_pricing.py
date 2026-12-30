"""#929 S1, #930: Claude cards priced by prompt length (whole-request tier).

A request whose prompt (input + FLAT cache creation + cache read) exceeds
100,000 tokens bills EVERY class of that request — output included — at the
``*_above_100k_tokens`` card; at or under 100,000 it bills the base card. The
1-hour cache write is always the SELECTED input rate x 2.0. The four Claude
Sonnet 4/4.5 identifiers follow the same rule at 200,000 tokens and their
``*_above_200k_tokens`` rates (#930), and the three Claude 4.6 identifiers did
until the premium ended on 13 March 2026 (#1231). Every expected
value here is independently written vendor arithmetic; none is computed by
calling the kernel.

Acceptance rows: A1, A2, A3, A5, A10, A11, A13, A14 of
docs/superpowers/specs/2026-10-07-929-s1-haiku-55-pricing.md; A1, A2, A3,
A6 and A8 of
docs/superpowers/specs/2026-12-22-930-sonnet-200k-whole-request-design.md; and
A1, A2, A3, A6, A7u and A8 of
docs/superpowers/specs/2026-12-29-1231-dated-claude-46-long-context-design.md.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_BIN = _ROOT / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import _lib_cache_report as crk  # noqa: E402
import _lib_pricing as pricing  # noqa: E402
import _lib_pricing_check as pc  # noqa: E402

HAIKU = "claude-haiku-5-5"
MARKER = "whole_request_prompt_threshold_tokens"
BASE = dict(i=1e-07, o=5e-07, w5=1.25e-07, r=1e-08)
HIGH = dict(i=5e-07, o=2.5e-06, w5=6.25e-07, r=5e-08)
TIER_KEYS = (
    "input_cost_per_token_above_100k_tokens",
    "output_cost_per_token_above_100k_tokens",
    "cache_creation_input_token_cost_above_100k_tokens",
    "cache_read_input_token_cost_above_100k_tokens",
)


def vendor(card, *, inp=0, out=0, cc=0, h=0, cr=0):
    return (inp * card["i"] + out * card["o"] + (cc - h) * card["w5"]
            + h * (card["i"] * 2.0) + cr * card["r"])


def cost(model=HAIKU, prompt_tokens_for_tier=None, request_at=None, **kw):
    usage = pricing.claude_usage_dict(
        cache_1h_tokens=kw.pop("h", None), speed=kw.pop("speed", None), **kw)
    return pricing._calculate_entry_cost(
        model, usage, mode="calculate",
        prompt_tokens_for_tier=prompt_tokens_for_tier, request_at=request_at)


def select(card, *, request_at=None, speed=None, **kw):
    return pricing._select_claude_request_card(
        card, request_at=request_at, speed=speed, **kw)


def _stored_card():
    return pricing.CLAUDE_MODEL_PRICING[HAIKU]


def _drop(key):
    def mutate(card):
        del card[key]
    return mutate


def _set(key, value):
    def mutate(card):
        card[key] = value
    return mutate


def _drop_all_tiers(card):
    for key in TIER_KEYS:
        del card[key]


READ_TIER = "cache_read_input_token_cost_above_100k_tokens"
STRAY = "cache_creation_input_token_cost_above_1hr_above_100k_tokens"
_THRESHOLD_PROBLEM = (f"{MARKER} must be the integer 100000 the "
                      "_above_100k_tokens fields name (got {!r})")

# (label, mutation of a deep copy of the stored card, the EXACT list
# `claude_whole_request_declaration_problems` returns for it, in order)
MALFORMED = [
    ("three of four tier rates", _drop(READ_TIER), [f"missing {READ_TIER}"]),
    ("orphan tier rates without the marker", _drop(MARKER),
     [f"missing {MARKER}"]),
    ("marker without tier rates", _drop_all_tiers,
     [f"missing {k}" for k in TIER_KEYS]),
    # The marker names the other tier, so that tier's rates are the missing
    # ones and the stored 100K rates are the mixed-in ones (#930).
    ("threshold 200_000", _set(MARKER, 200_000),
     [f"missing {k.replace('100k', '200k')}" for k in TIER_KEYS]
     + ["mixes whole-request tiers: " + ", ".join(sorted(TIER_KEYS))]),
    ("threshold True", _set(MARKER, True), [_THRESHOLD_PROBLEM.format(True)]),
    ("threshold 100000.0", _set(MARKER, 100000.0),
     [_THRESHOLD_PROBLEM.format(100000.0)]),
    ("tier rate 0.0", _set(READ_TIER, 0.0),
     [f"{READ_TIER} not a finite positive number (0.0)"]),
    ("tier rate negative", _set(READ_TIER, -1e-07),
     [f"{READ_TIER} not a finite positive number (-1e-07)"]),
    ("tier rate nan", _set(READ_TIER, float("nan")),
     [f"{READ_TIER} not a finite positive number (nan)"]),
    ("tier rate inf", _set(READ_TIER, float("inf")),
     [f"{READ_TIER} not a finite positive number (inf)"]),
    ("tier rate True", _set(READ_TIER, True),
     [f"{READ_TIER} not a finite positive number (True)"]),
    ("mixed with a 200K tier rate",
     _set("input_cost_per_token_above_200k_tokens", 6e-07),
     ["mixes whole-request tiers: "
      "input_cost_per_token_above_200k_tokens"]),
    ("unrecognised 100K field", _set(STRAY, 1e-06),
     [f"unrecognised tier fields: {STRAY}"]),
]

# Problems `check_table_shapes`' generic field check adds BEFORE the
# declaration problems for the same card.
SHAPE_EXTRA = {
    "tier rate negative":
        [f"field {READ_TIER} not a non-negative number (-1e-07)"],
}


def _malformed(mutate):
    card = copy.deepcopy(_stored_card())
    mutate(card)
    return card


# --- A1 ---------------------------------------------------------------------

def test_card_pins_vendor_rates_and_marker(capsys, monkeypatch):
    card = _stored_card()
    assert (card["input_cost_per_token"], card["output_cost_per_token"],
            card["cache_creation_input_token_cost"],
            card["cache_read_input_token_cost"]) == (1e-07, 5e-07, 1.25e-07, 1e-08)
    assert tuple(card[k] for k in TIER_KEYS) == (5e-07, 2.5e-06, 6.25e-07, 5e-08)
    assert card[MARKER] == 100_000
    assert type(card[MARKER]) is int
    # No stored 1h, batch or fast field: the 1h write is derived.
    assert not [k for k in card if "1h" in k or "1hr" in k or "batch" in k]
    assert HAIKU not in pricing.CLAUDE_FAST_MULTIPLIER_OVERRIDES

    # A fresh, test-local warning set: never clear the process-wide one.
    monkeypatch.setattr(pricing, "_unknown_model_warnings", set())
    capsys.readouterr()
    for name in (HAIKU, "anthropic/" + HAIKU, "anthropic." + HAIKU):
        assert pricing._resolve_model_pricing(name) is card, name
    assert "unknown model" not in capsys.readouterr().err

    short = cost(input_tokens=50_000, output_tokens=1_000)
    assert abs(short - vendor(BASE, inp=50_000, out=1_000)) < 1e-12
    assert abs(short - 0.0055) < 1e-12
    assert "unknown model" not in capsys.readouterr().err


# --- A2 ---------------------------------------------------------------------

def test_boundary_whole_request():
    at = cost(input_tokens=40_000, cache_creation_tokens=40_000, h=20_000,
              cache_read_tokens=20_000, output_tokens=1_000)
    assert abs(at - 0.0112) < 1e-12
    assert abs(at - vendor(BASE, inp=40_000, out=1_000, cc=40_000, h=20_000,
                           cr=20_000)) < 1e-12
    over = cost(input_tokens=40_001, cache_creation_tokens=40_000, h=20_000,
                cache_read_tokens=20_000, output_tokens=1_000)
    assert abs(over - 0.0560005) < 1e-12
    assert abs(over - vendor(HIGH, inp=40_001, out=1_000, cc=40_000, h=20_000,
                             cr=20_000)) < 1e-12

    # Output never counts toward the prompt.
    assert abs(cost(input_tokens=99_000, output_tokens=5_000)
               - vendor(BASE, inp=99_000, out=5_000)) < 1e-12
    # The 1h sub-split is part of the flat creation total; never counted twice.
    assert abs(cost(input_tokens=60_000, cache_creation_tokens=30_000,
                    h=30_000, cache_read_tokens=10_000)
               - vendor(BASE, inp=60_000, cc=30_000, h=30_000,
                        cr=10_000)) < 1e-12


# --- A3 ---------------------------------------------------------------------

def test_each_class_and_output_only():
    assert abs(cost(input_tokens=100_001)
               - vendor(HIGH, inp=100_001)) < 1e-12
    assert abs(cost(cache_read_tokens=100_001)
               - vendor(HIGH, cr=100_001)) < 1e-12
    assert abs(cost(cache_creation_tokens=100_001, h=0)
               - vendor(HIGH, cc=100_001)) < 1e-12
    assert abs(cost(output_tokens=200_000)
               - vendor(BASE, out=200_000)) < 1e-12
    assert abs(cost(input_tokens=50_000, cache_creation_tokens=60_000,
                    h=10_000, cache_read_tokens=40_000, output_tokens=3_000)
               - vendor(HIGH, inp=50_000, cc=60_000, h=10_000, cr=40_000,
                        out=3_000)) < 1e-12
    # Exactly at the threshold stays on the base card.
    assert abs(cost(input_tokens=100_000)
               - vendor(BASE, inp=100_000)) < 1e-12


# --- A5 ---------------------------------------------------------------------

# The last microsecond of the Claude 4.6 long-context premium, and its end.
BEFORE_END = "2026-03-13T17:19:00.999999Z"
AT_END = "2026-03-13T17:19:01Z"


# The Claude 4.6 rows are #1231 A8: a request that would take the dated premium
# keeps its recorded amount.
@pytest.mark.parametrize("model", [HAIKU, "claude-sonnet-4-5",
                                   "claude-opus-4-6", "claude-sonnet-4-6"])
def test_recorded_cost_bypasses_selection(monkeypatch, model):
    def boom(*_a, **_k):
        raise AssertionError("selection must not run for a recorded cost")

    # raising=False: on the pre-#929 tree the selector does not exist yet, and
    # this row is a preservation guard that must pass there too (spec §7).
    monkeypatch.setattr(pricing, "_select_claude_request_card", boom,
                        raising=False)
    monkeypatch.setattr(pricing, "_resolve_model_pricing", boom)
    long_usage = pricing.claude_usage_dict(
        cache_1h_tokens=20_000, speed=None, input_tokens=240_001,
        cache_creation_tokens=40_000, cache_read_tokens=20_000,
        output_tokens=1_000)
    calc = pricing._calculate_entry_cost
    at = BEFORE_END
    assert calc(model, long_usage, mode="auto", cost_usd=1.25,
                request_at=at) == 1.25
    assert calc(model, long_usage, mode="auto", cost_usd=0.0,
                request_at=at) == 0.0
    assert calc(model, long_usage, mode="display", cost_usd=0.75,
                request_at=at) == 0.75
    assert calc(model, long_usage, mode="display", request_at=at) == 0.0


# --- A13 --------------------------------------------------------------------

def test_selector_purity_and_malformed_matrix():
    stored = _stored_card()
    stored_before = copy.deepcopy(stored)
    snap_card = pricing.current_pricing_snapshot().claude_pricing[HAIKU]
    snap_before = copy.deepcopy(snap_card)

    long_kw = dict(input_tokens=40_001, cache_creation_tokens=40_000,
                   h=20_000, cache_read_tokens=20_000, output_tokens=1_000)
    first = cost(**dict(long_kw))
    short = cost(input_tokens=50_000, output_tokens=1_000)
    second = cost(**dict(long_kw))
    assert abs(first - 0.0560005) < 1e-12
    assert abs(short - 0.0055) < 1e-12
    assert abs(second - 0.0560005) < 1e-12
    assert stored == stored_before
    assert snap_card == snap_before

    sel = select
    high = sel(stored, input_tokens=100_001, cache_creation_tokens=0,
               cache_read_tokens=0)
    assert high is not stored
    assert MARKER not in high
    assert not [k for k in high if "_above_" in k]
    assert (high["input_cost_per_token"], high["output_cost_per_token"],
            high["cache_creation_input_token_cost"],
            high["cache_read_input_token_cost"]) == (5e-07, 2.5e-06, 6.25e-07, 5e-08)
    assert stored == stored_before
    assert sel(stored, input_tokens=100_000, cache_creation_tokens=0,
               cache_read_tokens=0) is stored
    # The override replaces the computed prompt in both directions.
    assert sel(stored, input_tokens=10, cache_creation_tokens=0,
               cache_read_tokens=0, prompt_tokens_for_tier=100_001) is not stored
    assert sel(stored, input_tokens=200_000, cache_creation_tokens=0,
               cache_read_tokens=0, prompt_tokens_for_tier=100_000) is stored

    legacy = pricing.CLAUDE_MODEL_PRICING["claude-sonnet-5-5"]
    assert sel(legacy, input_tokens=900_000, cache_creation_tokens=0,
               cache_read_tokens=0) is legacy

    for label, mutate, expected in MALFORMED:
        bad = _malformed(mutate)
        with pytest.raises(ValueError) as raised:
            sel(bad, input_tokens=1, cache_creation_tokens=0,
                cache_read_tokens=0)
        assert str(raised.value) == (
            "malformed whole-request pricing declaration: "
            + "; ".join(expected)), label


def test_selected_card_carries_no_tier_field():
    sel = select
    high = sel(_stored_card(), input_tokens=100_001, cache_creation_tokens=0,
               cache_read_tokens=0)
    assert [k for k in high
            if k == MARKER or k.endswith("_above_100k_tokens")] == []


# --- A14 --------------------------------------------------------------------

def test_mixed_ttl_direct_expression_witness():
    usage = pricing.claude_usage_dict(
        cache_1h_tokens=123_456, speed=None, cache_creation_tokens=555_205)
    got = pricing._calculate_entry_cost(HAIKU, usage, mode="calculate",
        request_at=None)
    assert got.hex() == "0x1.92bd017dae819p-2"


# --- A10 --------------------------------------------------------------------

def _scoped_fixture():
    raw = json.loads((_ROOT / "tests" / "fixtures" / "pricing"
                      / "litellm_scoped.json").read_text())
    return pc.scope_litellm(raw)


def test_drift_agrees_and_detects_mutation():
    scoped = _scoped_fixture()
    assert HAIKU in scoped
    res = pc.diff_pricing(pricing.CLAUDE_MODEL_PRICING,
                          pricing.CODEX_MODEL_PRICING, scoped,
                          pricing.PRICING_DRIFT_ALLOWLIST)
    assert not [r for r in res.value_drift if r.model == HAIKU]
    assert HAIKU not in res.missing_from_us

    ours = copy.deepcopy(pricing.CLAUDE_MODEL_PRICING)
    ours[HAIKU]["cache_read_input_token_cost_above_100k_tokens"] = 1e-07
    res = pc.diff_pricing(ours, pricing.CODEX_MODEL_PRICING, scoped,
                          pricing.PRICING_DRIFT_ALLOWLIST)
    rows = [(r.model, r.field) for r in res.value_drift if r.model == HAIKU]
    assert rows == [(HAIKU, "cache_read_input_token_cost_above_100k_tokens")]


# --- A11 --------------------------------------------------------------------

def test_shape_check_whole_request_completeness():
    assert pc.check_table_shapes(
        pricing.CLAUDE_MODEL_PRICING, pricing.CODEX_MODEL_PRICING,
        zero_sentinels={"gpt-5.3-codex-spark"}) == []
    for label, mutate, expected in MALFORMED:
        problems = pc.check_table_shapes({HAIKU: _malformed(mutate)}, {}, set())
        assert problems == [f"{HAIKU}: {p}"
                            for p in SHAPE_EXTRA.get(label, []) + expected], label


def test_shape_check_refuses_a_100k_field_on_a_card_without_the_marker():
    # A card carrying only an unrecognised `_above_100k_tokens` field (here
    # LiteLLM's 1h-write spelling) declares a whole-request tier the cost
    # engine does not recognise; it must not pass as a legacy card.
    legacy = "claude-haiku-4-5"
    card = copy.deepcopy(pricing.CLAUDE_MODEL_PRICING[legacy])
    card[STRAY] = 1e-06
    problems = pc.check_table_shapes({legacy: card}, {}, set())
    assert problems == (
        [f"{legacy}: missing {MARKER}"]
        + [f"{legacy}: missing {k}" for k in TIER_KEYS]
        + [f"{legacy}: unrecognised tier fields: {STRAY}"])


# --- #930: Claude Sonnet 4/4.5, whole request over 200,000 prompt tokens -----

SONNETS = ("claude-sonnet-4-20250514", "claude-4-sonnet-20250514",
           "claude-sonnet-4-5", "claude-sonnet-4-5-20250929")
SONNET = "claude-sonnet-4-5"
SONNET_BASE = dict(i=3e-06, o=1.5e-05, w5=3.75e-06, r=3e-07)
SONNET_HIGH = dict(i=6e-06, o=2.25e-05, w5=7.5e-06, r=6e-07)
# The vendor card in stored form, written out so that no malformed row below
# depends on the card under test.
SONNET_FLAT = {
    "input_cost_per_token": 3e-06,
    "output_cost_per_token": 1.5e-05,
    "cache_creation_input_token_cost": 3.75e-06,
    "cache_read_input_token_cost": 3e-07,
}
SONNET_TIER = {
    "input_cost_per_token_above_200k_tokens": 6e-06,
    "output_cost_per_token_above_200k_tokens": 2.25e-05,
    "cache_creation_input_token_cost_above_200k_tokens": 7.5e-06,
    "cache_read_input_token_cost_above_200k_tokens": 6e-07,
}
SONNET_CARD = {**SONNET_FLAT, **SONNET_TIER, MARKER: 200_000}
ENDS_AT = "whole_request_premium_ends_at"


@pytest.mark.parametrize("model", SONNETS)
def test_sonnet_bills_the_whole_request_from_its_prompt(model):
    """Detects the retired per-class split, which billed every row below at
    base because no single token class passes 200,000 (#930 A1, A2)."""
    for inp, card, usd in ((99_999, SONNET_BASE, 0.596997),
                           (100_000, SONNET_BASE, 0.597),
                           (100_001, SONNET_HIGH, 1.186506)):
        got = cost(model, input_tokens=inp, cache_creation_tokens=60_000,
                   h=20_000, cache_read_tokens=40_000, output_tokens=1_000)
        assert abs(got - usd) < 1e-12, inp
        assert abs(got - vendor(card, inp=inp, out=1_000, cc=60_000, h=20_000,
                                cr=40_000)) < 1e-12, inp
    # The operator's decided example: $0.63 before the correction.
    assert abs(cost(model, input_tokens=150_000, cache_read_tokens=100_000,
                    output_tokens=10_000) - 1.185) < 1e-12
    stored = pricing.CLAUDE_MODEL_PRICING[model]
    assert stored == SONNET_CARD
    assert type(stored[MARKER]) is int


def test_sonnet_output_never_reaches_the_premium_card_alone():
    """Detects output over 200,000 taking the premium rate while the prompt is
    under the threshold, as the per-class split did (#930 A3)."""
    got = cost(SONNET, input_tokens=150_000, output_tokens=250_000)
    assert abs(got - 4.20) < 1e-12
    assert abs(got - vendor(SONNET_BASE, inp=150_000, out=250_000)) < 1e-12


def test_sonnet_selector_contract():
    """Detects a selection that writes the shared card, leaves a tier field on
    the card it returns, or prices a synthetic subset at the subset's own size
    instead of its source request's."""
    stored = pricing.CLAUDE_MODEL_PRICING[SONNET]
    before = copy.deepcopy(stored)
    sel = select
    at = dict(input_tokens=100_000, cache_creation_tokens=60_000,
              cache_read_tokens=40_000)
    assert sel(stored, **at) is stored
    high = sel(stored, **{**at, "input_tokens": 100_001})
    assert high == {base: SONNET_TIER[f"{base}_above_200k_tokens"]
                    for base in SONNET_FLAT}
    assert stored == before

    subset = cost(SONNET, cache_read_tokens=10_000,
                  prompt_tokens_for_tier=200_001)
    assert abs(subset - vendor(SONNET_HIGH, cr=10_000)) < 1e-12
    subset = cost(SONNET, input_tokens=250_000,
                  prompt_tokens_for_tier=200_000)
    assert abs(subset - vendor(SONNET_BASE, inp=250_000)) < 1e-12


def _without(card, *keys):
    return {k: v for k, v in card.items() if k not in keys}


READ_200K = "cache_read_input_token_cost_above_200k_tokens"
STRAY_200K = "cache_creation_input_token_cost_above_1hr_above_200k_tokens"

# (label, card, the fields its problems must name)
SONNET_MALFORMED = [
    ("complete rates without the marker", _without(SONNET_CARD, MARKER),
     [MARKER]),
    ("one orphan rate", {**SONNET_FLAT, READ_200K: 6e-07},
     [MARKER, *_without(SONNET_TIER, READ_200K)]),
    ("three of four rates", _without(SONNET_CARD, READ_200K), [READ_200K]),
    ("mixed with a 100K rate", {**SONNET_CARD, READ_TIER: 6e-07},
     [READ_TIER]),
    ("marker of the other tier", {**SONNET_CARD, MARKER: 100_000},
     [*TIER_KEYS, *SONNET_TIER]),
    ("marker True", {**SONNET_CARD, MARKER: True}, [MARKER]),
    ("marker 200000.0", {**SONNET_CARD, MARKER: 200000.0}, [MARKER]),
    ("marker of no tier", {**SONNET_FLAT, MARKER: 300_000}, [MARKER]),
    ("missing base rate", _without(SONNET_CARD, "output_cost_per_token"),
     ["output_cost_per_token"]),
    ("only an unrecognised 200K field", {**SONNET_FLAT, STRAY_200K: 6e-06},
     [MARKER, *SONNET_TIER, STRAY_200K]),
    ("only a field of no tier",
     {**SONNET_FLAT, "input_cost_per_token_above_300k_tokens": 6e-06},
     [MARKER, "input_cost_per_token_above_300k_tokens"]),
    # #1231: the end of a tier that no longer applies.
    ("end without a tier", {**SONNET_FLAT, ENDS_AT: AT_END},
     [MARKER, ENDS_AT]),
    ("end with three of four rates",
     {**_without(SONNET_CARD, READ_200K), ENDS_AT: AT_END}, [READ_200K]),
    ("end an integer", {**SONNET_CARD, ENDS_AT: 1773422341}, [ENDS_AT]),
    ("end without an offset",
     {**SONNET_CARD, ENDS_AT: "2026-03-13T17:19:01"}, [ENDS_AT]),
    ("end not a time", {**SONNET_CARD, ENDS_AT: "not-a-time"}, [ENDS_AT]),
]


@pytest.mark.parametrize("card, named", [row[1:] for row in SONNET_MALFORMED],
                         ids=[row[0] for row in SONNET_MALFORMED])
def test_malformed_sonnet_declaration_is_refused_everywhere(
        monkeypatch, card, named):
    """Detects a half-declared 200K tier that prices silently at its base card
    in the cost kernel or the cache report, or that the shape check lets into
    the table (#930 A6). The request is short, so nothing but the declaration
    can refuse it. The dated rows detect an end that no comparison could use,
    which would decide a month of Claude 4.6 amounts by accident (#1231 A6)."""
    problems = pricing.claude_whole_request_declaration_problems(card)
    words = set(" ".join(problems).replace(",", " ").split())
    assert not set(named) - words, problems
    assert set(problems) <= {
        p.partition(": ")[2]
        for p in pc.check_table_shapes({SONNET: card}, {}, set())}

    with pytest.raises(ValueError, match="malformed whole-request"):
        select(card, input_tokens=1, cache_creation_tokens=0,
               cache_read_tokens=0)
    monkeypatch.setitem(pricing.CLAUDE_MODEL_PRICING, SONNET, card)
    with pytest.raises(ValueError, match="malformed whole-request"):
        cost(SONNET, input_tokens=1)
    with pytest.raises(ValueError, match="malformed whole-request"):
        crk._compute_entry_cache_dollars(
            SONNET, 0, 1, input_tokens=1, pricing={SONNET: card},
            request_at=None)


def test_zero_base_rate_is_not_a_declaration_problem():
    """Detects a zero base rate refused as malformed, which would crash the
    pricing of every request on the card; provenance judges it per entry."""
    card = {**SONNET_CARD, "cache_read_input_token_cost": 0.0}
    assert pricing.claude_whole_request_declaration_problems(card) == []
    # Without a tier, a missing base rate is the shape check's, not this one's.
    assert pricing.claude_whole_request_declaration_problems(
        _without(SONNET_FLAT, "output_cost_per_token")) == []


# --- #1231: Claude 4.6, whole request over 200,000 until 13 March 2026 -------

OPUS_46 = dict(i=5e-06, o=2.5e-05, w5=6.25e-06, r=5e-07)
OPUS_46_LONG = dict(i=1e-05, o=3.75e-05, w5=1.25e-05, r=1e-06)
CLAUDE_46 = {
    "claude-opus-4-6": (OPUS_46, OPUS_46_LONG),
    "claude-opus-4-6-20260205": (OPUS_46, OPUS_46_LONG),
    "claude-sonnet-4-6": (SONNET_BASE, SONNET_HIGH),
}


@pytest.mark.parametrize("model", CLAUDE_46)
def test_claude_46_bills_the_long_context_card_until_it_ended(model):
    """Detects a Claude 4.6 request of early 2026 reported at about half of
    what it cost, a later one charged the retired premium, and a request of
    exactly 200,000 tokens charged it (#1231 A1)."""
    base, long = CLAUDE_46[model]
    for inp, at, card in ((100_000, BEFORE_END, base),
                          (100_001, BEFORE_END, long),
                          (100_000, AT_END, base), (100_001, AT_END, base)):
        got = cost(model, request_at=at, input_tokens=inp,
                   cache_creation_tokens=60_000, h=20_000,
                   cache_read_tokens=40_000, output_tokens=1_000)
        assert abs(got - vendor(card, inp=inp, out=1_000, cc=60_000, h=20_000,
                                cr=40_000)) < 1e-12, (inp, at)


@pytest.mark.parametrize("model, before, after, fast", [
    ("claude-opus-4-6", 1.975, 1.05, 6.30),
    ("claude-sonnet-4-6", 1.185, 0.63, None)])
def test_claude_46_worked_example(model, before, after, fast):
    """Detects a 250,000-token request priced per token class, and fast Opus
    billed for long context as well: Anthropic excluded one from the other
    (#1231 A2, A3)."""
    usage = dict(input_tokens=150_000, cache_read_tokens=100_000,
                 output_tokens=10_000)
    assert abs(cost(model, request_at=BEFORE_END, **usage) - before) < 1e-12
    assert abs(cost(model, request_at=AT_END, **usage) - after) < 1e-12
    if fast is not None:
        for at in (BEFORE_END, AT_END):
            assert abs(cost(model, request_at=at, speed="fast", **usage)
                       - fast) < 1e-12, at


def test_claude_46_request_times_that_select_the_card():
    """Detects a timestamp form the stores and callers really use choosing the
    wrong card or raising: an offset, a `datetime`, a naive one (UTC), and a
    time that is missing or unreadable, which keeps the standard card
    (#1231 A7u). The returned premium card carries only rates."""
    stored = pricing.CLAUDE_MODEL_PRICING["claude-opus-4-6"]
    before = copy.deepcopy(stored)
    long_kw = dict(input_tokens=200_001, cache_creation_tokens=0,
                   cache_read_tokens=0)
    end = dt.datetime(2026, 3, 13, 17, 19, 1)
    tick = dt.timedelta(microseconds=1)
    east = dt.timezone(dt.timedelta(hours=2))
    for at in (None, "", "not-a-time", AT_END, "2026-03-13T17:19:01+00:00",
               "2026-03-13T19:19:01+02:00", end,
               end.replace(tzinfo=dt.timezone.utc),
               end.replace(tzinfo=dt.timezone.utc).astimezone(east)):
        assert select(stored, request_at=at, **long_kw) is stored, at
    for at in (BEFORE_END, "2026-03-13T19:19:00.999999+02:00", end - tick,
               (end - tick).replace(tzinfo=dt.timezone.utc),
               (end - tick).replace(tzinfo=dt.timezone.utc).astimezone(east)):
        assert select(stored, request_at=at, **long_kw) == {
            "input_cost_per_token": 1e-05,
            "output_cost_per_token": 3.75e-05,
            "cache_creation_input_token_cost": 1.25e-05,
            "cache_read_input_token_cost": 1e-06,
        }, at
    assert select(stored, request_at=BEFORE_END, speed="fast",
                  **long_kw) is stored
    assert stored == before
    # A card with no end keeps its tier at every time and speed.
    sonnet_45 = pricing.CLAUDE_MODEL_PRICING[SONNET]
    for at, speed in ((AT_END, None), (None, None), (AT_END, "fast")):
        assert select(sonnet_45, request_at=at, speed=speed,
                      **long_kw)["input_cost_per_token"] == 6e-06


def test_dated_tier_is_declared_on_the_three_claude_46_cards_only():
    """Detects the premium reaching a model Anthropic never charged it on, or
    one of the two Opus 4.6 names left at the flat card (#1231 §3)."""
    dated = {m: c[ENDS_AT] for m, c in pricing.CLAUDE_MODEL_PRICING.items()
             if ENDS_AT in c}
    assert dated == dict.fromkeys(CLAUDE_46, AT_END)
