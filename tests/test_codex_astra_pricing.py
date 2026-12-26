"""GPT-6 models use OpenAI's published rate cards without fallback."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
MODEL = "gpt-6-astra"
SOL = "gpt-6-sol"
SOL_61 = "gpt-6.1-sol"

ASTRA_CARD = {
    "input_cost_per_token": 1e-05,
    "cache_read_input_token_cost": 1e-06,
    "output_cost_per_token": 5e-05,
    "input_cost_per_token_above_272k_tokens": 2e-05,
    "cache_read_input_token_cost_above_272k_tokens": 2e-06,
    "output_cost_per_token_above_272k_tokens": 7.5e-05,
}
SOL_CARD = {
    "input_cost_per_token": 2e-06,
    "cache_read_input_token_cost": 2e-07,
    "output_cost_per_token": 1e-05,
    "input_cost_per_token_above_272k_tokens": 4e-06,
    "cache_read_input_token_cost_above_272k_tokens": 4e-07,
    "output_cost_per_token_above_272k_tokens": 1.5e-05,
}


def _load(module_name: str):
    spec = importlib.util.spec_from_file_location(
        module_name, BIN / f"{module_name}.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


pricing = _load("_lib_pricing")
pricing_check = _load("_lib_pricing_check")


def test_astra_has_the_complete_vendor_rate_card_without_fallback(capsys):
    pricing._unknown_codex_model_warnings.discard(MODEL)

    resolved, is_fallback = pricing._resolve_codex_pricing(MODEL)

    assert pricing.CODEX_MODEL_PRICING[MODEL] == ASTRA_CARD
    assert resolved is pricing.CODEX_MODEL_PRICING[MODEL]
    assert is_fallback is False
    assert pricing._is_codex_fallback(MODEL) is False
    assert pricing._codex_fast_multiplier(MODEL) == 2.0
    assert "unknown model" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("speed", "expected_cost"),
    [("standard", 1.14), ("fast", 2.28)],
)
def test_astra_prices_standard_cached_output_and_fast_tokens(
    speed, expected_cost, capsys,
):
    pricing._unknown_codex_model_warnings.discard(MODEL)

    cost = pricing._calculate_codex_entry_cost(
        MODEL,
        input_tokens=100_000,
        cached_input_tokens=40_000,
        output_tokens=10_000,
        reasoning_output_tokens=2_000,
        speed=speed,
    )

    assert cost == pytest.approx(expected_cost)
    assert "unknown model" not in capsys.readouterr().err


def test_astra_prices_the_above_272k_card():
    # Inclusive prompt size qualifies the entire request for the long card.
    cost = pricing._calculate_codex_entry_cost(
        MODEL,
        input_tokens=400_000,
        cached_input_tokens=100_000,
        output_tokens=20_000,
        reasoning_output_tokens=5_000,
    )

    expected = 300_000 * 2e-05 + 100_000 * 2e-06 + 20_000 * 7.5e-05
    assert cost == pytest.approx(expected)


def test_pricing_coverage_accepts_astra_as_directly_priced():
    gaps = pricing_check.classify_coverage(
        [("codex", MODEL, 3, 123_456)],
        lambda _model: None,
        pricing._is_codex_fallback,
    )

    assert gaps == []


def test_litellm_scope_keeps_astra_for_future_drift_detection():
    scoped = pricing_check.scope_litellm({
        MODEL: {
            "litellm_provider": "openai",
            "input_cost_per_token": 1e-05,
        },
        SOL: {
            "litellm_provider": "openai",
            "input_cost_per_token": 2e-06,
        },
        "gpt-4o": {
            "litellm_provider": "openai",
            "input_cost_per_token": 2.5e-06,
        },
    })

    assert set(scoped) == {MODEL, SOL}


def test_sol_has_the_standard_vendor_card_without_fallback(capsys):
    pricing._unknown_codex_model_warnings.discard(SOL)

    resolved, is_fallback = pricing._resolve_codex_pricing(SOL)

    assert pricing.CODEX_MODEL_PRICING[SOL] == SOL_CARD
    assert resolved is pricing.CODEX_MODEL_PRICING[SOL]
    assert is_fallback is False
    assert pricing._is_codex_fallback(SOL) is False
    assert pricing._codex_fast_multiplier(SOL) == 2.0
    assert "unknown model" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("speed", "expected_cost"),
    [("standard", 0.228), ("fast", 0.456)],
)
def test_sol_prices_standard_cached_output_and_fast_tokens(
    speed, expected_cost, capsys,
):
    pricing._unknown_codex_model_warnings.discard(SOL)

    cost = pricing._calculate_codex_entry_cost(
        SOL,
        input_tokens=100_000,
        cached_input_tokens=40_000,
        output_tokens=10_000,
        reasoning_output_tokens=2_000,
        speed=speed,
    )

    assert cost == pytest.approx(expected_cost)
    assert "unknown model" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("speed", "expected_cost"),
    [("standard", 1.54), ("fast", 3.08)],
)
def test_sol_prices_the_above_272k_card_at_each_speed(speed, expected_cost):
    cost = pricing._calculate_codex_entry_cost(
        SOL,
        input_tokens=400_000,
        cached_input_tokens=100_000,
        output_tokens=20_000,
        reasoning_output_tokens=5_000,
        speed=speed,
    )

    assert cost == pytest.approx(expected_cost)


def test_pricing_coverage_accepts_sol_as_directly_priced():
    gaps = pricing_check.classify_coverage(
        [("codex", SOL, 3, 123_456)],
        lambda _model: None,
        pricing._is_codex_fallback,
    )

    assert gaps == []


@pytest.mark.parametrize(
    ("input_tokens", "cached_tokens", "output_tokens", "speed", "expected"),
    [
        (100_000, 40_000, 10_000, "standard", 0.224),
        (100_000, 40_000, 10_000, "fast", 0.448),
        (400_000, 100_000, 20_000, "standard", 1.52),
        (400_000, 100_000, 20_000, "fast", 3.04),
        (272_000, 272_000, 10_000, "standard", 0.1272),
        (272_001, 272_001, 10_000, "standard", 0.2044002),
    ],
)
def test_sol_61_prices_its_five_percent_cache_rate_and_context_boundary(
    input_tokens, cached_tokens, output_tokens, speed, expected, capsys,
):
    # OpenAI's 6.1 card halves cached-input rates, retaining the 6.0 input
    # and output rates. Reasoning tokens are already included in output.
    pricing._unknown_codex_model_warnings.discard(SOL_61)
    cost = pricing._calculate_codex_entry_cost(
        SOL_61, input_tokens, cached_tokens, output_tokens, 2_000, speed=speed,
    )

    assert cost == pytest.approx(expected)
    assert pricing._is_codex_fallback(SOL_61) is False
    assert "unknown model" not in capsys.readouterr().err


def test_pricing_coverage_and_drift_scope_accept_sol_61_as_directly_priced():
    gaps = pricing_check.classify_coverage(
        [("codex", SOL_61, 3, 123_456)],
        lambda _model: None,
        pricing._is_codex_fallback,
    )
    assert gaps == []
    assert SOL_61 in pricing_check.scope_litellm({
        SOL_61: {"litellm_provider": "openai", "input_cost_per_token": 2e-06},
    })


# ── #989: GPT-6.1 Terra, GPT-6 Rosalind and GPT-6 Astra for Law ─────────────
# Each card is written from OpenAI's published per-MTok rates on
# https://developers.openai.com/api/docs/pricing (read 2026-11-05), not copied
# from the table, so a mistyped card fails here. Without a card each model
# priced at the `gpt-5` fallback ($0.18 for the standard vector below) with
# isFallback=true, under-reporting Rosalind about ninefold.
TERRA_61 = "gpt-6.1-terra"
ROSALIND = "gpt-6-rosalind"
ASTRA_LAW = "gpt-6-astra-law"
# #1118: each was a live `missing_from_us` finding on 2026-11-17 and priced at
# the `gpt-5` fallback ($0.18 for the standard vector below) with
# isFallback=true. Cards written from OpenAI's model and pricing pages (read
# 2026-11-17), cross-checked against LiteLLM's openai-provider rows.
ASTRA_62 = "gpt-6.2-astra"
SOL_62 = "gpt-6.2-sol"
ASTRA_LAW_62 = "gpt-6.2-astra-law"
CYBER_6 = "gpt-6-cyber"
# 2026-12-12: OpenAI released GPT-6.3 Astra; without a card it priced at the
# `gpt-5` fallback with isFallback=true, under-reporting it about fivefold.
# Card written from OpenAI's model and pricing pages (read 2026-12-12),
# cross-checked against LiteLLM's openai-provider row.
ASTRA_63 = "gpt-6.3-astra"
_MTOK = 1e6

NEW_GPT6_CARDS = {
    TERRA_61: {
        "input_cost_per_token": 1.00 / _MTOK,
        "cache_read_input_token_cost": 0.05 / _MTOK,
        "output_cost_per_token": 5.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 2.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 0.10 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 7.50 / _MTOK,
    },
    # OpenAI's specialized Standard table, 2026-12-26. Rosalind's new
    # promotional rate also applies to retained requests on recalculation.
    ROSALIND: {
        "input_cost_per_token": 10.00 / _MTOK,
        "cache_read_input_token_cost": 1.00 / _MTOK,
        "output_cost_per_token": 50.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 20.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 2.00 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 75.00 / _MTOK,
    },
    # Promotional "at least through December 31, 2026". The long-context tier
    # ($20 / $2 / $75) was published on 2026-11-17 (#1118); at #989's
    # 2026-11-05 capture only the base rates were listed.
    ASTRA_LAW: {
        "input_cost_per_token": 10.00 / _MTOK,
        "cache_read_input_token_cost": 1.00 / _MTOK,
        "output_cost_per_token": 50.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 20.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 2.00 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 75.00 / _MTOK,
    },
    # Standard $8 / $0.40 / $40; above 272K input, 2x input/cache and 1.5x
    # output for the full request. Fast is 2x (vendor-published).
    ASTRA_62: {
        "input_cost_per_token": 8.00 / _MTOK,
        "cache_read_input_token_cost": 0.40 / _MTOK,
        "output_cost_per_token": 40.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 16.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 0.80 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 60.00 / _MTOK,
    },
    SOL_62: {
        "input_cost_per_token": 2.00 / _MTOK,
        "cache_read_input_token_cost": 0.10 / _MTOK,
        "output_cost_per_token": 10.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 4.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 0.20 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 15.00 / _MTOK,
    },
    # Promotional "at least through December 31, 2026", the only published
    # Standard rate; identical to GPT-6.2 Astra.
    ASTRA_LAW_62: {
        "input_cost_per_token": 8.00 / _MTOK,
        "cache_read_input_token_cost": 0.40 / _MTOK,
        "output_cost_per_token": 40.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 16.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 0.80 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 60.00 / _MTOK,
    },
    # Standard $8 / $0.40 / $40 (cache writes unpriced); above 272K input
    # $16 / $0.80 / $60 for the full request. Fast is 2x (vendor-published).
    ASTRA_63: {
        "input_cost_per_token": 8.00 / _MTOK,
        "cache_read_input_token_cost": 0.40 / _MTOK,
        "output_cost_per_token": 40.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 16.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 0.80 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 60.00 / _MTOK,
    },
    # Input, cached input and output per million tokens, short then long.
    **{
        model: {
            "input_cost_per_token": uncached / _MTOK,
            "cache_read_input_token_cost": cached / _MTOK,
            "output_cost_per_token": output / _MTOK,
            "input_cost_per_token_above_272k_tokens": long_in / _MTOK,
            "cache_read_input_token_cost_above_272k_tokens": long_cached / _MTOK,
            "output_cost_per_token_above_272k_tokens": long_out / _MTOK,
        }
        for model, uncached, cached, output, long_in, long_cached, long_out in [
            ("gpt-6.2-cyber", 40, 2, 200, 80, 4, 300),
            ("gpt-6.3-astra-law", 8, 0.40, 40, 16, 0.80, 60),
            ("gpt-6.3-astra-healthcare", 8, 0.40, 40, 16, 0.80, 60),
            ("gpt-6.2-astra-healthcare", 8, 0.40, 40, 16, 0.80, 60),
            ("gpt-6.2-sol-healthcare", 2, 0.10, 10, 4, 0.20, 15),
            ("gpt-6-astra-healthcare", 10, 1, 50, 20, 2, 75),
            ("gpt-6.1-sol-healthcare", 2, 0.10, 10, 4, 0.20, 15),
            ("gpt-6.1-terra-healthcare", 1, 0.05, 5, 2, 0.10, 7.50),
            ("gpt-6-luna-healthcare", 0.10, 0.01, 0.50, 0.20, 0.02, 0.75),
        ]
    },
    # Daybreak Red access; above 272K input $40 / $4 / $150.
    CYBER_6: {
        "input_cost_per_token": 20.00 / _MTOK,
        "cache_read_input_token_cost": 2.00 / _MTOK,
        "output_cost_per_token": 100.00 / _MTOK,
        "input_cost_per_token_above_272k_tokens": 40.00 / _MTOK,
        "cache_read_input_token_cost_above_272k_tokens": 4.00 / _MTOK,
        "output_cost_per_token_above_272k_tokens": 150.00 / _MTOK,
    },
}


@pytest.mark.parametrize("model", sorted(NEW_GPT6_CARDS))
def test_new_gpt6_cards_are_direct_vendor_cards(model, capsys):
    pricing._unknown_codex_model_warnings.discard(model)

    resolved, is_fallback = pricing._resolve_codex_pricing(model)

    card = pricing.CODEX_MODEL_PRICING[model]
    assert card.keys() == NEW_GPT6_CARDS[model].keys()
    for field, rate in NEW_GPT6_CARDS[model].items():
        # Per-token rates are ~1e-7, so a relative-only default would accept
        # nothing tighter than the rate's own rounding; pin it absolutely.
        assert card[field] == pytest.approx(rate, abs=1e-15), field
    assert resolved is card
    assert is_fallback is False
    assert pricing._is_codex_fallback(model) is False
    assert pricing._codex_fast_multiplier(model) == 2.0
    assert "unknown model" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("model", "speed", "expected"),
    [
        # 60,000 noncached input + 40,000 cached + 10,000 output (reasoning is
        # a subset of output, billed once).
        (TERRA_61, "standard", 0.112),
        (TERRA_61, "fast", 0.224),       # vendor: Fast is 2x Standard
        (ROSALIND, "standard", 1.14),
        (ROSALIND, "fast", 2.28),        # fallback-contract: no vendor fast tier
        (ASTRA_LAW, "standard", 1.14),
        (ASTRA_LAW, "fast", 2.28),       # fallback-contract: no vendor fast tier
        # #1118: 60,000 x rate + 40,000 x cached rate + 10,000 x output rate,
        # each from the vendor's per-MTok literal.
        (ASTRA_62, "standard",
         (60_000 * 8.00 + 40_000 * 0.40 + 10_000 * 40.00) / _MTOK),   # 0.896
        (ASTRA_62, "fast", 2 * 0.896),   # vendor: Fast is 2x Standard
        (SOL_62, "standard",
         (60_000 * 2.00 + 40_000 * 0.10 + 10_000 * 10.00) / _MTOK),   # 0.224
        (SOL_62, "fast", 2 * 0.224),     # vendor: Fast is 2x Standard
        (ASTRA_LAW_62, "standard",
         (60_000 * 8.00 + 40_000 * 0.40 + 10_000 * 40.00) / _MTOK),   # 0.896
        (ASTRA_LAW_62, "fast", 2 * 0.896),  # compatibility: no vendor fast tier
        (CYBER_6, "standard",
         (60_000 * 20.00 + 40_000 * 2.00 + 10_000 * 100.00) / _MTOK),  # 2.28
        (CYBER_6, "fast", 2 * 2.28),     # compatibility: no vendor fast tier
        (ASTRA_63, "standard",
         (60_000 * 8.00 + 40_000 * 0.40 + 10_000 * 40.00) / _MTOK),   # 0.896
        ("gpt-6-luna-healthcare", "fast", 0.0228),
        (ASTRA_63, "fast", 2 * 0.896),   # vendor: Fast is 2x Standard
    ],
)
def test_new_gpt6_standard_and_fast_costs(model, speed, expected, capsys):
    # The warning is emitted by the cost function, once per name, so the set
    # is cleared and the cost function itself is called (#1118).
    pricing._unknown_codex_model_warnings.discard(model)

    cost = pricing._calculate_codex_entry_cost(
        model, 100_000, 40_000, 10_000, 2_000, speed=speed,
    )

    assert cost == pytest.approx(expected, abs=1e-9)
    assert pricing._is_codex_fallback(model) is False
    assert "unknown model" not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("model", "input_tokens", "cached_tokens", "output_tokens", "expected"),
    [
        # Exactly 272,000 inclusive input keeps the short card; one more token
        # reprices the whole request, output included.
        (TERRA_61, 272_000, 0, 10_000, 0.322),
        (TERRA_61, 272_001, 0, 10_000, 0.619002),
        (ROSALIND, 272_000, 0, 10_000, 3.22),
        (ROSALIND, 272_001, 0, 10_000, 6.19002),
        # Long-context tier published 2026-11-17 (#1118): 300,000 x $20 +
        # 100,000 x $2 + 20,000 x $75 per MTok. Before it, $4.10 at base.
        (ASTRA_LAW, 400_000, 100_000, 20_000,
         (300_000 * 20.00 + 100_000 * 2.00 + 20_000 * 75.00) / _MTOK),  # 7.70
        # Terra's cached input is 5% of input, not the usual 10% (0.01).
        (TERRA_61, 100_000, 100_000, 0, 0.005),
        # #1118: the one-token step past 272,000 inclusive input reprices the
        # whole request, output included.
        (ASTRA_62, 272_000, 40_000, 10_000,
         (232_000 * 8.00 + 40_000 * 0.40 + 10_000 * 40.00) / _MTOK),   # 2.272
        (ASTRA_62, 272_001, 40_000, 10_000,
         (232_001 * 16.00 + 40_000 * 0.80 + 10_000 * 60.00) / _MTOK),  # 4.344016
        (ASTRA_LAW_62, 272_000, 40_000, 10_000,
         (232_000 * 8.00 + 40_000 * 0.40 + 10_000 * 40.00) / _MTOK),   # 2.272
        (ASTRA_LAW_62, 272_001, 40_000, 10_000,
         (232_001 * 16.00 + 40_000 * 0.80 + 10_000 * 60.00) / _MTOK),  # 4.344016
        (SOL_62, 272_000, 40_000, 10_000,
         (232_000 * 2.00 + 40_000 * 0.10 + 10_000 * 10.00) / _MTOK),   # 0.568
        (SOL_62, 272_001, 40_000, 10_000,
         (232_001 * 4.00 + 40_000 * 0.20 + 10_000 * 15.00) / _MTOK),   # 1.086004
        (CYBER_6, 272_001, 40_000, 10_000,
         (232_001 * 40.00 + 40_000 * 4.00 + 10_000 * 150.00) / _MTOK),  # 10.94004
        ("gpt-6.2-cyber", 272_001, 40_000, 10_000, 21.72008),
        (ASTRA_63, 272_000, 40_000, 10_000,
         (232_000 * 8.00 + 40_000 * 0.40 + 10_000 * 40.00) / _MTOK),   # 2.272
        (ASTRA_63, 272_001, 40_000, 10_000,
         (232_001 * 16.00 + 40_000 * 0.80 + 10_000 * 60.00) / _MTOK),  # 4.344016
    ],
)
def test_new_gpt6_long_context_and_cached_rates(
    model, input_tokens, cached_tokens, output_tokens, expected,
):
    cost = pricing._calculate_codex_entry_cost(
        model, input_tokens, cached_tokens, output_tokens, 0,
    )

    assert cost == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("model", [ASTRA_62, SOL_62, ASTRA_LAW_62, ASTRA_63])
@pytest.mark.parametrize("input_tokens", [272_000, 272_001])
def test_gpt62_fast_doubles_each_side_of_the_context_boundary(
    model, input_tokens,
):
    # #1118: Fast is applied once, to the tier the inclusive input selects.
    standard = pricing._calculate_codex_entry_cost(
        model, input_tokens, 40_000, 10_000, 0,
    )
    fast = pricing._calculate_codex_entry_cost(
        model, input_tokens, 40_000, 10_000, 0, speed="fast",
    )

    assert standard > 0.5
    assert fast == pytest.approx(2 * standard, abs=1e-9)


def test_coverage_and_drift_scope_accept_the_new_gpt6_cards():
    gaps = pricing_check.classify_coverage(
        [("codex", model, 3, 123_456) for model in NEW_GPT6_CARDS],
        lambda _model: None,
        pricing._is_codex_fallback,
    )

    assert gaps == []
    # The drift check cannot catch a rate that vanishes from the fixture.
    fixture = ROOT / "tests" / "fixtures" / "pricing" / "litellm_scoped.json"
    scoped = pricing_check.scope_litellm(json.loads(fixture.read_text()))
    assert NEW_GPT6_CARDS.keys() <= scoped.keys()
