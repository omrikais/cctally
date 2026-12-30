"""#929 S1 A8, #930 A5: cost provenance covers the whole-request pricing tiers.

A closed amount of exactly $0 proves a missing card only while no card prices
a used token class at zero. For Claude Haiku 5.5 that rule must cover the four
``*_above_100k_tokens`` rates, the threshold marker and the derived higher
1-hour write rate, and a malformed or mixed declaration must count as a
violation. The per-entry predicate must judge the card the entry was actually
priced with (the selected one), and refuse a malformed declaration. The four
Claude Sonnet 4/4.5 cards declare the same tier at 200,000 tokens, and the
three Claude 4.6 cards declared it until 13 March 2026 (#1231), so an entry's
time decides which of their rates it is judged against.
"""
from __future__ import annotations

import copy
import math
import pathlib
import sys
from types import SimpleNamespace

_BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import pytest

import _lib_cost_provenance as prov  # noqa: E402
import _lib_pricing as pricing  # noqa: E402

HAIKU = "claude-haiku-5-5"
MARKER = "whole_request_prompt_threshold_tokens"
READ_TIER = "cache_read_input_token_cost_above_100k_tokens"
INPUT_TIER = "input_cost_per_token_above_100k_tokens"
# LiteLLM carries this field; cctally derives the 1h write, so it is not one of
# the four recognised whole-request fields (#929 S1 review 929-CD-001).
STRAY = "cache_creation_input_token_cost_above_1hr_above_100k_tokens"
TIER_KEYS = (
    "input_cost_per_token_above_100k_tokens",
    "output_cost_per_token_above_100k_tokens",
    "cache_creation_input_token_cost_above_100k_tokens",
    "cache_read_input_token_cost_above_100k_tokens",
)


def _card(**changes):
    card = copy.deepcopy(pricing.CLAUDE_MODEL_PRICING[HAIKU])
    for key, value in changes.items():
        if value is _DROP:
            del card[key]
        else:
            card[key] = value
    return card


_DROP = object()


def _snapshot(card, model=HAIKU):
    present = pricing.current_pricing_snapshot()
    cards = dict(present.claude_pricing)
    cards[model] = card
    return pricing.PricingSnapshot(
        snapshot_date=present.snapshot_date,
        claude_pricing=cards,
        codex_pricing=present.codex_pricing,
        aliases=present.aliases,
        tier_thresholds=present.tier_thresholds,
        fallback_model=present.fallback_model,
        cache_write_1h_multiplier=present.cache_write_1h_multiplier,
        fast_multipliers=present.fast_multipliers,
    )


def _haiku_violations(card):
    return [v for v in prov.claude_card_rate_violations(_snapshot(card))
            if v[0] == HAIKU]


def _entry(**kw):
    base = dict(model=HAIKU, input_tokens=40_001, output_tokens=1_000,
                cache_creation_tokens=40_000, cache_read_tokens=20_000,
                cache_1h_tokens=20_000, speed=None, timestamp=None)
    base.update(kw)
    return SimpleNamespace(**base)


LONG = _entry()                                     # prompt 100,001
SHORT = _entry(input_tokens=40_000)                 # prompt 100,000

MALFORMED = [
    _card(**{READ_TIER: _DROP}),
    _card(**{MARKER: _DROP}),
    _card(**{k: _DROP for k in TIER_KEYS}),
    _card(**{MARKER: 200_000}),
    _card(**{MARKER: True}),
    _card(**{MARKER: 100000.0}),
    _card(**{READ_TIER: 0.0}),
    _card(**{READ_TIER: -1e-07}),
    _card(**{READ_TIER: math.nan}),
    _card(**{READ_TIER: math.inf}),
    _card(**{READ_TIER: True}),
    _card(input_cost_per_token_above_200k_tokens=6e-07),
    _card(**{STRAY: 1e-06}),
]


def test_live_snapshot_has_no_haiku_violation():
    live = prov.claude_card_rate_violations(pricing.current_pricing_snapshot())
    assert HAIKU in pricing.current_pricing_snapshot().claude_pricing
    assert [v for v in live if v[0] == HAIKU] == []


DERIVED_1H = "cache_write_1h_above_100k_tokens"


def test_each_nonpositive_higher_rate_is_reported():
    for bad in (0.0, -1e-07, math.nan, math.inf, True):
        assert _haiku_violations(_card(**{READ_TIER: bad})) == [
            (HAIKU, READ_TIER)], bad


def test_missing_tier_field_is_reported():
    for key in TIER_KEYS:
        expected = [(HAIKU, key)]
        if key == INPUT_TIER:
            # The derived higher 1h write is the higher input rate x 2.
            expected.append((HAIKU, DERIVED_1H))
        assert _haiku_violations(_card(**{key: _DROP})) == expected, key


def test_marker_problems_are_reported():
    for value in (_DROP, True, 100000.0):
        assert _haiku_violations(_card(**{MARKER: value})) == [
            (HAIKU, MARKER)], value
    # The marker names the other tier: that tier's rates are missing and the
    # stored ones are mixed in (#930).
    assert _haiku_violations(_card(**{MARKER: 200_000})) == (
        [(HAIKU, key.replace("100k", "200k")) for key in TIER_KEYS]
        + [(HAIKU, "whole_request_mixed_tiers"),
           (HAIKU, "cache_write_1h_above_200k_tokens")])
    # Marker without any higher rate: every missing rate is a violation.
    assert _haiku_violations(_card(**{k: _DROP for k in TIER_KEYS})) == (
        [(HAIKU, key) for key in TIER_KEYS] + [(HAIKU, DERIVED_1H)])


def test_mixed_tiers_are_reported():
    got = _haiku_violations(_card(input_cost_per_token_above_200k_tokens=6e-07))
    assert got == [(HAIKU, "whole_request_mixed_tiers")]


def test_unrecognised_tier_field_on_a_whole_request_card_is_reported():
    # The selector and check_table_shapes refuse this card; the card-wide
    # provenance invariant must agree with them (929-CD-001).
    assert _haiku_violations(_card(**{STRAY: 1e-06})) == [(HAIKU, STRAY)]


def test_unrecognised_tier_field_on_a_legacy_card_is_reported():
    # No marker and none of the four recognised fields: the card still
    # half-declares a whole-request tier, so it is malformed, not legacy.
    legacy = "claude-haiku-4-5"
    present = pricing.current_pricing_snapshot()
    cards = dict(present.claude_pricing)
    card = dict(cards[legacy])
    card[STRAY] = 1e-06
    cards[legacy] = card
    snapshot = pricing.PricingSnapshot(
        snapshot_date=present.snapshot_date,
        claude_pricing=cards,
        codex_pricing=present.codex_pricing,
        aliases=present.aliases,
        tier_thresholds=present.tier_thresholds,
        fallback_model=present.fallback_model,
        cache_write_1h_multiplier=present.cache_write_1h_multiplier,
        fast_multipliers=present.fast_multipliers,
    )
    got = [v for v in prov.claude_card_rate_violations(snapshot)
           if v[0] == legacy]
    assert got == ([(legacy, key) for key in TIER_KEYS]
                   + [(legacy, MARKER), (legacy, DERIVED_1H), (legacy, STRAY)])


def test_zero_higher_input_also_breaks_the_derived_higher_1h_rate():
    got = _haiku_violations(_card(**{INPUT_TIER: 0.0}))
    assert got == [(HAIKU, INPUT_TIER), (HAIKU, DERIVED_1H)]


def test_entry_predicate_judges_the_selected_card():
    live = pricing.current_pricing_snapshot()
    card = live.claude_pricing[HAIKU]
    assert prov.claude_entry_rates_positive(card, LONG, live)
    assert prov.claude_entry_rates_positive(card, SHORT, live)

    # Only the higher input rate is zero. That declaration is malformed (every
    # whole-request rate must be positive), so the selector raises and the
    # predicate refuses the card for EVERY entry, the short one included —
    # not just the long entry that would select the zero rate.
    zero_high_input = _card(**{INPUT_TIER: 0.0})
    assert not prov.claude_entry_rates_positive(zero_high_input, LONG, live)
    assert not prov.claude_entry_rates_positive(zero_high_input, SHORT, live)

    for bad in MALFORMED:
        assert not prov.claude_entry_rates_positive(bad, LONG, live), bad
        assert not prov.claude_entry_rates_positive(bad, SHORT, live), bad


# --- #930: Claude Sonnet 4/4.5 at 200,000 prompt tokens ----------------------

SONNETS = ("claude-sonnet-4-20250514", "claude-4-sonnet-20250514",
           "claude-sonnet-4-5", "claude-sonnet-4-5-20250929")
SONNET = "claude-sonnet-4-5"
SONNET_FLAT = {
    "input_cost_per_token": 3e-06,
    "output_cost_per_token": 1.5e-05,
    "cache_creation_input_token_cost": 3.75e-06,
    "cache_read_input_token_cost": 3e-07,
}
SONNET_TIER_KEYS = tuple(k.replace("100k", "200k") for k in TIER_KEYS)
SONNET_CARD = {**SONNET_FLAT,
               **dict(zip(SONNET_TIER_KEYS, (6e-06, 2.25e-05, 7.5e-06, 6e-07))),
               MARKER: 200_000}
READ_200K = READ_TIER.replace("100k", "200k")
STRAY_200K = STRAY.replace("100k", "200k")
DERIVED_1H_200K = "cache_write_1h_above_200k_tokens"
ENDS_AT = "whole_request_premium_ends_at"
BEFORE_END = "2026-03-13T17:19:00.999999Z"
AT_END = "2026-03-13T17:19:01Z"


def _sonnet_card(drop=(), **changes):
    return {**{k: v for k, v in SONNET_CARD.items() if k not in drop},
            **changes}


def test_live_sonnet_cards_are_accepted_long_and_short():
    """Detects a correction that makes the zero-cost inference refuse retained
    Sonnet closes it accepted before."""
    live = pricing.current_pricing_snapshot()
    violations = prov.claude_card_rate_violations(live)
    for model in SONNETS:
        card = live.claude_pricing[model]
        assert card == SONNET_CARD
        assert [v for v in violations if v[0] == model] == []
        for tokens in (40_000, 140_001):
            assert prov.claude_entry_rates_positive(
                card, _entry(model=model, input_tokens=tokens), live)


@pytest.mark.parametrize("card, expected", [
    (_sonnet_card(drop=(MARKER,)), [MARKER]),
    ({**SONNET_FLAT, READ_200K: 6e-07},
     [*(k for k in SONNET_TIER_KEYS if k != READ_200K), MARKER,
      DERIVED_1H_200K]),
    (_sonnet_card(drop=(READ_200K,)), [READ_200K]),
    (_sonnet_card(**{READ_TIER: 6e-07}), ["whole_request_mixed_tiers"]),
    (_sonnet_card(**{MARKER: True}), [MARKER]),
    (_sonnet_card(**{MARKER: 200000.0}), [MARKER]),
    ({**SONNET_FLAT, MARKER: 300_000}, [MARKER]),
    (_sonnet_card(drop=("output_cost_per_token",)),
     ["output_cost_per_token"]),
    ({**SONNET_FLAT, STRAY_200K: 6e-06},
     [*SONNET_TIER_KEYS, MARKER, DERIVED_1H_200K, STRAY_200K]),
    ({**SONNET_FLAT, "input_cost_per_token_above_300k_tokens": 6e-06},
     [MARKER, "input_cost_per_token_above_300k_tokens"]),
    # #1231 A6: the end of a tier that no longer applies.
    ({**SONNET_FLAT, ENDS_AT: AT_END}, [MARKER, ENDS_AT]),
    (_sonnet_card(drop=(READ_200K,), **{ENDS_AT: AT_END}), [READ_200K]),
    (_sonnet_card(**{ENDS_AT: 1773422341}), [ENDS_AT]),
    (_sonnet_card(**{ENDS_AT: "2026-03-13T17:19:01"}), [ENDS_AT]),
    (_sonnet_card(**{ENDS_AT: "not-a-time"}), [ENDS_AT]),
], ids=["no marker", "one orphan rate", "three of four rates", "mixed tiers",
        "marker True", "marker float", "marker of no tier",
        "missing base rate", "only an unrecognised 200K field",
        "only a field of no tier", "end without a tier",
        "end with three of four rates", "end an integer",
        "end without an offset", "end not a time"])
def test_malformed_sonnet_declaration_is_reported_and_refused(card, expected):
    """Detects a malformed 200K declaration that provenance accepts, so that a
    genuine $0 close reads as proof of a missing card."""
    snapshot = _snapshot(card, SONNET)
    assert [v for v in prov.claude_card_rate_violations(snapshot)
            if v[0] == SONNET] == [(SONNET, name) for name in expected]
    short = _entry(model=SONNET, input_tokens=1, output_tokens=0,
                   cache_creation_tokens=0, cache_read_tokens=0)
    assert not prov.claude_entry_rates_positive(card, short, snapshot)


def test_sonnet_entry_is_judged_at_the_card_its_prompt_selects():
    """Detects the read count alone choosing the band: 100,000 cache reads in a
    250,000-token request are priced at the premium read rate, so a zero BASE
    read rate says nothing about them. A zero PREMIUM rate is malformed and
    refuses both."""
    live = pricing.current_pricing_snapshot()
    short = _entry(model=SONNET, input_tokens=1_000, output_tokens=0,
                   cache_creation_tokens=0, cache_read_tokens=1_000)
    long = _entry(model=SONNET, input_tokens=150_000, output_tokens=0,
                  cache_creation_tokens=0, cache_read_tokens=100_000)
    zero_base = _sonnet_card(cache_read_input_token_cost=0.0)
    assert not prov.claude_entry_rates_positive(zero_base, short, live)
    assert prov.claude_entry_rates_positive(zero_base, long, live)
    zero_premium = _sonnet_card(**{READ_200K: 0.0})
    assert not prov.claude_entry_rates_positive(zero_premium, short, live)
    assert not prov.claude_entry_rates_positive(zero_premium, long, live)


@pytest.mark.parametrize("model", ("claude-opus-4-6", "claude-sonnet-4-6"))
def test_claude_46_entry_is_judged_at_the_card_its_time_selects(model):
    """Detects a retained Claude 4.6 close of early 2026 judged at rates that
    did not price it: with a zero STANDARD read rate, a 250,000-token request
    was read at the premium rate before the premium ended and at the zero rate
    from then on, and a fast request always at the zero rate (#1231 A5)."""
    live = pricing.current_pricing_snapshot()
    assert [v for v in prov.claude_card_rate_violations(live)
            if v[0] == model] == []
    card = {**live.claude_pricing[model], "cache_read_input_token_cost": 0.0}
    usage = dict(model=model, input_tokens=150_000, output_tokens=10_000,
                 cache_creation_tokens=0, cache_read_tokens=100_000)

    def accepted(**kw):
        return prov.claude_entry_rates_positive(
            card, _entry(**usage, **kw), live)

    assert accepted(timestamp=BEFORE_END)
    assert not accepted(timestamp=AT_END)
    assert not accepted(timestamp=BEFORE_END, speed="fast")
