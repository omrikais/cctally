"""Issue #606: Daybreak Blue resolves through the current Sol rate card."""

from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN = ROOT / "bin"
MODEL = "gpt-daybreak-blue-latest"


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


def test_daybreak_blue_resolves_to_sol_without_legacy_fallback():
    resolved, is_fallback = pricing._resolve_codex_pricing(MODEL)

    assert pricing.CODEX_MODEL_ALIASES[MODEL] == "gpt-5.6-sol"
    assert resolved is pricing.CODEX_MODEL_PRICING["gpt-5.6-sol"]
    assert is_fallback is False
    assert pricing._is_codex_fallback(MODEL) is False
    assert pricing._codex_fast_multiplier(MODEL) == 2.0


@pytest.mark.parametrize(
    ("speed", "expected_cost"),
    [("standard", 0.62), ("fast", 1.24)],
)
def test_daybreak_blue_prices_standard_and_fast_without_warning(
    speed, expected_cost, capsys,
):
    pricing._unknown_codex_model_warnings.discard(MODEL)

    cost = pricing._calculate_codex_entry_cost(
        MODEL,
        100_000,
        40_000,
        10_000,
        2_000,
        speed=speed,
    )

    assert cost == pytest.approx(expected_cost)
    assert "unknown model" not in capsys.readouterr().err


def test_pricing_coverage_accepts_daybreak_but_keeps_unknown_actionable():
    gaps = pricing_check.classify_coverage(
        [
            ("codex", MODEL, 26, 123_456),
            ("codex", "gpt-hypothetical-99", 1, 1_000),
        ],
        lambda _model: None,
        pricing._is_codex_fallback,
    )

    assert [(gap.model, gap.kind) for gap in gaps] == [
        ("gpt-hypothetical-99", "fallback"),
    ]
