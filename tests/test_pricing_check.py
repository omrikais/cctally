import importlib.util, pathlib, sys
import datetime as dt

import pytest

_BIN = pathlib.Path(__file__).resolve().parents[1] / "bin"


def _load(modname):
    spec = importlib.util.spec_from_file_location(modname, _BIN / f"{modname}.py")
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclasses.dataclass can resolve cls.__module__
    # (matches the repo's other spec_from_file_location loaders).
    sys.modules[modname] = mod
    spec.loader.exec_module(mod)
    return mod


pricing = _load("_lib_pricing")


def test_pricing_constants_present_and_wellformed():
    assert isinstance(pricing.PRICING_SNAPSHOT_DATE, str)
    # parses as ISO date
    dt.date.fromisoformat(pricing.PRICING_SNAPSHOT_DATE)
    assert isinstance(pricing.PRICING_STALENESS_DAYS, int) and pricing.PRICING_STALENESS_DAYS == 60
    assert pricing.LITELLM_PRICES_URL.startswith("https://")
    assert isinstance(pricing.PRICING_DRIFT_ALLOWLIST, list)
    for e in pricing.PRICING_DRIFT_ALLOWLIST:
        assert set(e) <= {"model", "field", "reason", "expires"}
        assert e["model"] and e["reason"]
        # Optional `expires` (#279 S7 W7) must parse as an ISO date.
        if "expires" in e:
            dt.date.fromisoformat(e["expires"])


def test_no_suppression_expires_before_the_pricing_snapshot_date():
    """The floor that both pinned clocks stand on, stated generically.

    `bin/cctally-pricing-check-test` and the CLI tests in this module pin their
    analytic clock to PRICING_SNAPSHOT_DATE. An entry authored with an `expires`
    earlier than that date is already expired at the pin, which would make those
    goldens report a lapse the operator never let happen — and it is a defect in
    its own right, because the snapshot date is the date of the latest
    pricing sync, and a suppression already lapsed by then should have been
    re-verified in that sync. This guard is deliberately model-agnostic
    so it outlives whichever suppressions currently carry a date.
    """
    early = [e for e in pricing.PRICING_DRIFT_ALLOWLIST
             if "expires" in e and e["expires"] < pricing.PRICING_SNAPSHOT_DATE]
    assert early == [], (
        f"suppression expires before PRICING_SNAPSHOT_DATE "
        f"({pricing.PRICING_SNAPSHOT_DATE}): {early}. Either remove the lapsed "
        f"entries and adopt the upstream value, or re-verify them against the "
        f"vendor and carry a later expires forward with the snapshot bump."
    )


# Vendor-verified per-MTok rates for the current Claude generation, as
# (input, output, 5-minute cache write, cache read) per-token costs, taken from
# platform.claude.com/docs/en/about-claude/pricing at each card's own sync (see
# the CLAUDE_MODEL_PRICING header log), not necessarily at PRICING_SNAPSHOT_DATE.
# The two WRITE multipliers are uniform and derived (5-minute write 1.25x base
# input, 1-hour write 2x). Cache READS are model-specific and are therefore
# stored per model: the Fable/Mythos 5.1 and 5.2 releases read at 0.025x base
# input and Opus/Sonnet 5.5 and 5.6 at 0.05x; other current models use 0.1x.
# Pinning that column
# is the only thing that stops a later edit normalizing it back. Mythos Preview
# retains its historical
# Project Glasswing rate even though Mythos 5 succeeded it. Haiku 5.5 is the
# one current model with a whole-request 100K prompt-length card (#929): these
# are its base rates, and its four higher `_above_100k_tokens` rates and the
# threshold marker are pinned in tests/test_haiku_55_pricing.py. Extend this map
# when Anthropic ships a model.
_CURRENT_GENERATION_RATES = {
    "claude-fable-5":   (1e-05,  5e-05,   1.25e-05, 1e-06),
    "claude-fable-5-1": (1e-05,  5e-05,   1.25e-05, 2.5e-07),
    # #1118: $8 / $40 / $10 5m write / $0.20 read per MTok (0.025x base input).
    "claude-fable-5-2": (8e-06,  4e-05,   1e-05,    2e-07),
    "claude-haiku-4-5": (1e-06,  5e-06,   1.25e-06, 1e-07),
    "claude-haiku-5-5": (1e-07,  5e-07,   1.25e-07, 1e-08),
    "claude-mythos-5":  (1e-05,  5e-05,   1.25e-05, 1e-06),
    "claude-mythos-5-1": (1e-05, 5e-05,   1.25e-05, 2.5e-07),
    "claude-mythos-5-2": (8e-06, 4e-05,   1e-05,    2e-07),
    "claude-opus-4-8":  (5e-06,  2.5e-05, 6.25e-06, 5e-07),
    "claude-opus-5":    (5e-06,  2.5e-05, 6.25e-06, 5e-07),
    "claude-opus-5-5":  (4e-06,  2e-05,   5e-06,    2e-07),
    "claude-opus-5-6":  (4e-06,  2e-05,   5e-06,    2e-07),
    "claude-sonnet-5":  (2e-06,  1e-05,   2.5e-06,  2e-07),
    "claude-sonnet-5-5": (2e-06, 1e-05,   2.5e-06,  1e-07),
    "claude-sonnet-5-6": (2e-06, 1e-05,   2.5e-06,  1e-07),
}

_HISTORICAL_GENERATION_RATES = {
    "claude-mythos-preview": (2.5e-05, 1.25e-04, 3.125e-05, 2.5e-06),
}


@pytest.mark.parametrize("model,rates", sorted(_CURRENT_GENERATION_RATES.items()))
def test_current_generation_models_priced_at_vendor_rates(model, rates):
    """A shipped model absent from the table costs $0 on every surface.

    `_resolve_model_pricing` returns None for an unknown id and
    `_calculate_entry_cost` then yields 0.0 — so a missing entry silently
    undercounts real spend instead of failing loudly. This is the day-0
    backstop the offline coverage leg can only catch *after* usage lands.
    """
    got = pricing._resolve_model_pricing(model, warn=False)
    assert got is not None, f"{model} is unpriced — every cost surface reads $0"
    assert (
        got["input_cost_per_token"],
        got["output_cost_per_token"],
        got["cache_creation_input_token_cost"],
        got["cache_read_input_token_cost"],
    ) == rates
    # Claude 4.6 and later carry the full 1M window at standard pricing, so
    # these entries must NOT gain a >200K premium tier (unlike sonnet-4-5).
    assert not [k for k in got if k.endswith("_above_200k_tokens")]


_FLAT_CLAUDE_CARD_KEYS = {
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_creation_input_token_cost",
    "cache_read_input_token_cost",
}


@pytest.mark.parametrize("model", [
    "claude-fable-5-2", "claude-mythos-5-2",
    "claude-opus-5-6", "claude-sonnet-5-6",
])
def test_1m_window_cards_are_flat_four_field_cards(model):
    """#1118: the full 1M window bills at standard rates, so a stray
    `_above_200k` / `_above_100k` field or a prompt threshold would reprice
    long requests that Anthropic bills flat, and a stored 1h write field would
    shadow the derived 2x rate."""
    assert set(pricing.CLAUDE_MODEL_PRICING[model]) == _FLAT_CLAUDE_CARD_KEYS


@pytest.mark.parametrize("model,rates", sorted(_HISTORICAL_GENERATION_RATES.items()))
def test_historical_models_retain_vendor_rates(model, rates):
    got = pricing._resolve_model_pricing(model, warn=False)
    assert got is not None, f"{model} is unpriced — retained usage reads $0"
    assert (
        got["input_cost_per_token"],
        got["output_cost_per_token"],
        got["cache_creation_input_token_cost"],
        got["cache_read_input_token_cost"],
    ) == rates
    assert not [k for k in got if k.endswith("_above_200k_tokens")]


@pytest.mark.parametrize("model,expected", [
    ("claude-opus-5-5", 37.20),
    ("claude-sonnet-5", 18.70),
    ("claude-sonnet-5-5", 18.60),
    # 2026-12-21: $4 + $20 + $5 5m write + $8 1h write + $0.20 read, and half
    # of each for Sonnet. An unpriced model reads $0.
    ("claude-opus-5-6", 4.00 + 20.00 + 5.00 + 8.00 + 0.20),   # 37.20
    ("claude-sonnet-5-6", 2.00 + 10.00 + 2.50 + 4.00 + 0.10),  # 18.60
    ("claude-mythos-5", 93.50),
    ("claude-mythos-preview", 233.75),
    # #1118: $8 input + $40 output + 1M 5m write x $10 + 1M 1h write x $16
    # (derived 2x input) + $0.20 read. An unpriced model reads $0.
    ("claude-fable-5-2", 8.00 + 40.00 + 10.00 + 16.00 + 0.20),   # 74.20
    ("claude-mythos-5-2", 8.00 + 40.00 + 10.00 + 16.00 + 0.20),  # 74.20
])
def test_refreshed_models_price_every_cache_tier(model, expected):
    cost = pricing._calculate_entry_cost(
        model,
        {
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_creation_input_tokens": 2_000_000,
            "cache_creation_1h_input_tokens": 1_000_000,
            "cache_read_input_tokens": 1_000_000,
        },
        request_at=None,
    )
    assert cost == pytest.approx(expected, abs=1e-9)


def test_sonnet_5_permanent_rate_needs_no_drift_suppression():
    assert not [
        row for row in pricing.PRICING_DRIFT_ALLOWLIST
        if row["model"] == "claude-sonnet-5"
    ]


def test_opus_5_entry_cost_is_computed_not_zeroed():
    """End-to-end non-vacuity companion: the table entry actually prices a
    real usage block (1 MTok on each of the four axes)."""
    cost = pricing._calculate_entry_cost(
        "claude-opus-5",
        {
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "cache_creation_input_tokens": 1_000_000,
            "cache_read_input_tokens": 1_000_000,
        },
        request_at=None,
    )
    # $5 in + $25 out + $6.25 5m-cache-write + $0.50 cache-read.
    assert cost == pytest.approx(36.75)


pc = _load("_lib_pricing_check")

# Fakes mirroring the real predicates' contracts.
_CLAUDE_PRICED = {"claude-known"}


def _resolve_claude(m):  # returns dict|None
    return {"input_cost_per_token": 1e-6} if m in _CLAUDE_PRICED else None


_CODEX_PRICED = {"gpt-5", "gpt-5.3-codex"}


def _is_codex_fallback(m):  # True iff unknown
    return m not in _CODEX_PRICED


def test_classify_coverage_flags_unpriced_claude_and_codex_fallback():
    observed = [
        ("claude", "claude-known", 10, 1000),     # priced -> no gap
        ("claude", "claude-mystery", 3, 5000),     # unpriced -> gap
        ("codex", "gpt-5.3-codex", 4, 400),        # priced -> no gap
        ("codex", "gpt-7-brandnew", 2, 9000),      # fallback -> gap
    ]
    gaps = pc.classify_coverage(observed, _resolve_claude, _is_codex_fallback)
    by_model = {g.model: g for g in gaps}
    assert set(by_model) == {"claude-mystery", "gpt-7-brandnew"}
    assert by_model["claude-mystery"].kind == "unpriced"
    assert by_model["claude-mystery"].entry_count == 3
    assert by_model["claude-mystery"].token_total == 5000
    assert by_model["gpt-7-brandnew"].kind == "fallback"
    assert by_model["gpt-7-brandnew"].provider == "codex"


def test_classify_coverage_empty_when_all_priced():
    observed = [("claude", "claude-known", 1, 1), ("codex", "gpt-5", 1, 1)]
    assert pc.classify_coverage(observed, _resolve_claude, _is_codex_fallback) == []


def test_classify_coverage_ignores_codex_unattributed_model_sentinel():
    observed = [("codex", "unknown", 53, 2_485_412)]
    assert pc.classify_coverage(observed, _resolve_claude, _is_codex_fallback) == []


def test_scope_litellm_keeps_only_claude_and_codex_set():
    litellm = {
        "claude-3-5-haiku-latest": {"litellm_provider": "anthropic", "input_cost_per_token": 1e-6},
        "claude-opus-4-8":         {"litellm_provider": "anthropic", "input_cost_per_token": 5e-6},
        "gpt-5.4":                 {"litellm_provider": "openai",    "input_cost_per_token": 2.5e-6},
        "gpt-4o":                  {"litellm_provider": "openai",    "input_cost_per_token": 2.5e-6},  # decoy: not codex
        "gemini-2.0":              {"litellm_provider": "vertex_ai", "input_cost_per_token": 1e-6},     # decoy
        "sample_spec":             {"max_tokens": 1},  # decoy: no provider
    }
    scoped = pc.scope_litellm(litellm)
    assert "claude-3-5-haiku-latest" in scoped
    assert "claude-opus-4-8" in scoped
    assert "gpt-5.4" in scoped
    assert "gpt-4o" not in scoped       # openai but not a codex/gpt-5 model we track
    assert "gemini-2.0" not in scoped
    assert "sample_spec" not in scoped


def test_diff_pricing_categories_and_allowlist():
    claude = {
        "claude-a": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6},  # matches
        "claude-b": {"input_cost_per_token": 2e-6},                                  # value drift
        "claude-lead": {"input_cost_per_token": 9e-6},                               # ahead of litellm
    }
    codex = {}
    litellm = {
        "claude-a": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6},
        "claude-b": {"input_cost_per_token": 3e-6},        # theirs != ours -> drift
        "claude-new": {"input_cost_per_token": 7e-6},      # missing from us
    }
    res = pc.diff_pricing(claude, codex, litellm, allowlist=[])
    assert [r.model for r in res.value_drift] == ["claude-b"]
    drow = res.value_drift[0]
    assert drow.field == "input_cost_per_token" and drow.ours == 2e-6 and drow.theirs == 3e-6
    assert res.missing_from_us == ["claude-new"]
    assert res.ahead_of_litellm == ["claude-lead"]   # informational only


def test_diff_pricing_allowlist_suppresses_value_and_missing():
    claude = {"claude-b": {"input_cost_per_token": 2e-6}}
    litellm = {
        "claude-b": {"input_cost_per_token": 3e-6},
        "claude-new": {"input_cost_per_token": 7e-6},
    }
    allow = [
        {"model": "claude-b", "field": "input_cost_per_token", "reason": "deliberate"},
        {"model": "claude-new", "reason": "intentionally omitted"},
    ]
    res = pc.diff_pricing(claude, {}, litellm, allowlist=allow)
    assert res.value_drift == []
    assert res.missing_from_us == []


def test_stale_allowlist_entries_flags_resolved_divergence():
    claude = {"claude-b": {"input_cost_per_token": 3e-6}}  # now MATCHES litellm
    litellm = {"claude-b": {"input_cost_per_token": 3e-6}}
    allow = [{"model": "claude-b", "field": "input_cost_per_token", "reason": "was deliberate"}]
    stale = pc.stale_allowlist_entries(allow, claude, {}, litellm)
    assert len(stale) == 1 and stale[0]["model"] == "claude-b"


def test_expired_allowlist_entries_strict_cutover():
    # #279 S7 W7: an entry expiring ON 2030-01-31 is valid THROUGH that date and
    # only flagged the day AFTER; a no-`expires` entry never expires.
    allow = [
        {"model": "claude-example-promo", "field": "input_cost_per_token",
         "reason": "temporary rate", "expires": "2030-01-31"},
        {"model": "claude-durable", "field": "output_cost_per_token",
         "reason": "no cutover"},
    ]
    assert pc.expired_allowlist_entries(allow, "2029-12-01") == []
    assert pc.expired_allowlist_entries(allow, "2030-01-31") == []  # valid THROUGH
    got = pc.expired_allowlist_entries(allow, "2030-02-01")
    assert len(got) == 1 and got[0]["model"] == "claude-example-promo"
    # Accepts a full ISO datetime / date object too (uses the date prefix).
    assert pc.expired_allowlist_entries(allow, "2030-02-01T12:00:00Z")[0]["model"] == "claude-example-promo"
    assert pc.expired_allowlist_entries([], "2030-02-01") == []


def test_stale_allowlist_entries_empty_when_divergence_real():
    claude = {"claude-b": {"input_cost_per_token": 2e-6}}  # still differs
    litellm = {"claude-b": {"input_cost_per_token": 3e-6}}
    allow = [{"model": "claude-b", "field": "input_cost_per_token", "reason": "deliberate"}]
    assert pc.stale_allowlist_entries(allow, claude, {}, litellm) == []


def test_check_table_shapes_provider_specific_and_sentinel_aware():
    claude_ok = {"c": {"input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
                       "cache_creation_input_token_cost": 1e-6, "cache_read_input_token_cost": 1e-7}}
    codex_ok = {"gpt-5": {"input_cost_per_token": 1.25e-6, "cache_read_input_token_cost": 1.25e-7,
                          "output_cost_per_token": 1e-5}}
    problems = pc.check_table_shapes(claude_ok, codex_ok, zero_sentinels=set())
    assert problems == []

    # Codex sentinel all-zero is allowed only when whitelisted
    codex_sentinel = {"gpt-x-spark": {"input_cost_per_token": 0.0,
                      "cache_read_input_token_cost": 0.0, "output_cost_per_token": 0.0}}
    assert pc.check_table_shapes({}, codex_sentinel, zero_sentinels={"gpt-x-spark"}) == []
    assert pc.check_table_shapes({}, codex_sentinel, zero_sentinels=set()) != []

    # Claude missing a required field is a problem
    claude_bad = {"c": {"input_cost_per_token": 1e-6}}
    assert pc.check_table_shapes(claude_bad, {}, zero_sentinels=set()) != []

    # Negative cost is always a problem
    codex_neg = {"gpt-5": {"input_cost_per_token": -1e-6,
                 "cache_read_input_token_cost": 1e-7, "output_cost_per_token": 1e-5}}
    assert pc.check_table_shapes({}, codex_neg, zero_sentinels=set()) != []


def test_allowlist_is_non_vacuous_against_committed_snapshot():
    import json
    snap = json.loads((pathlib.Path(__file__).resolve().parent
                       / "fixtures" / "pricing" / "litellm_scoped.json").read_text())
    scoped = pc.scope_litellm(snap)
    stale = pc.stale_allowlist_entries(
        pricing.PRICING_DRIFT_ALLOWLIST,
        pricing.CLAUDE_MODEL_PRICING, pricing.CODEX_MODEL_PRICING, scoped)
    assert stale == [], f"stale allowlist entries (divergence resolved upstream): {stale}"


def test_committed_snapshot_matches_live_tables():
    # The committed fixture must carry every model we price at its current
    # value, so a real PRICING_DRIFT_ALLOWLIST entry is required to diverge.
    import json
    snap = json.loads((pathlib.Path(__file__).resolve().parent
                       / "fixtures" / "pricing" / "litellm_scoped.json").read_text())
    scoped = pc.scope_litellm(snap)
    res = pc.diff_pricing(
        pricing.CLAUDE_MODEL_PRICING, pricing.CODEX_MODEL_PRICING,
        scoped, pricing.PRICING_DRIFT_ALLOWLIST)
    assert res.value_drift == [], res.value_drift
    assert res.missing_from_us == [], res.missing_from_us


def test_committed_snapshot_carries_the_989_identifiers():
    # The two snapshot tests above only see the rows the fixture carries, so
    # they would pass vacuously if these upstream rows were dropped. Each one
    # was a live `missing_from_us` finding on 2026-11-05 (#989).
    import json
    snap = json.loads((pathlib.Path(__file__).resolve().parent
                       / "fixtures" / "pricing" / "litellm_scoped.json").read_text())
    scoped = pc.scope_litellm(snap)
    for model in ("gpt-5.5-cyber-preview", "gpt-6.1-terra",
                  "gpt-6-rosalind", "gpt-6-astra-law"):
        assert model in scoped, model
        assert scoped[model]["litellm_provider"] == "openai", model


_M = 1e6
# #1118: each was a live `missing_from_us` finding on 2026-11-17, at LiteLLM's
# values (which agree with the vendor pages). Without these rows the snapshot
# tests above pass vacuously over the new cards.
_SCOPED_1118_ROWS = {
    "gpt-6.2-astra": ("openai", {
        "input_cost_per_token": 8.00 / _M,
        "cache_read_input_token_cost": 0.40 / _M,
        "output_cost_per_token": 40.00 / _M,
        "input_cost_per_token_above_272k_tokens": 16.00 / _M,
        "cache_read_input_token_cost_above_272k_tokens": 0.80 / _M,
        "output_cost_per_token_above_272k_tokens": 60.00 / _M,
    }),
    "gpt-6.2-sol": ("openai", {
        "input_cost_per_token": 2.00 / _M,
        "cache_read_input_token_cost": 0.10 / _M,
        "output_cost_per_token": 10.00 / _M,
        "input_cost_per_token_above_272k_tokens": 4.00 / _M,
        "cache_read_input_token_cost_above_272k_tokens": 0.20 / _M,
        "output_cost_per_token_above_272k_tokens": 15.00 / _M,
    }),
    "gpt-6.2-astra-law": ("openai", {
        "input_cost_per_token": 8.00 / _M,
        "cache_read_input_token_cost": 0.40 / _M,
        "output_cost_per_token": 40.00 / _M,
        "input_cost_per_token_above_272k_tokens": 16.00 / _M,
        "cache_read_input_token_cost_above_272k_tokens": 0.80 / _M,
        "output_cost_per_token_above_272k_tokens": 60.00 / _M,
    }),
    "gpt-6-cyber": ("openai", {
        "input_cost_per_token": 20.00 / _M,
        "cache_read_input_token_cost": 2.00 / _M,
        "output_cost_per_token": 100.00 / _M,
        "input_cost_per_token_above_272k_tokens": 40.00 / _M,
        "cache_read_input_token_cost_above_272k_tokens": 4.00 / _M,
        "output_cost_per_token_above_272k_tokens": 150.00 / _M,
    }),
    "claude-fable-5-2": ("anthropic", {
        "input_cost_per_token": 8.00 / _M,
        "output_cost_per_token": 40.00 / _M,
        "cache_creation_input_token_cost": 10.00 / _M,
        "cache_read_input_token_cost": 0.20 / _M,
    }),
    "claude-mythos-5-2": ("anthropic", {
        "input_cost_per_token": 8.00 / _M,
        "output_cost_per_token": 40.00 / _M,
        "cache_creation_input_token_cost": 10.00 / _M,
        "cache_read_input_token_cost": 0.20 / _M,
    }),
    # 2026-12-21: Claude Opus 5.6 and Sonnet 5.6, released that day; LiteLLM's
    # anthropic-provider rows agree with Anthropic's pricing page.
    "claude-opus-5-6": ("anthropic", {
        "input_cost_per_token": 4.00 / _M,
        "output_cost_per_token": 20.00 / _M,
        "cache_creation_input_token_cost": 5.00 / _M,
        "cache_read_input_token_cost": 0.20 / _M,
    }),
    "claude-sonnet-5-6": ("anthropic", {
        "input_cost_per_token": 2.00 / _M,
        "output_cost_per_token": 10.00 / _M,
        "cache_creation_input_token_cost": 2.50 / _M,
        "cache_read_input_token_cost": 0.10 / _M,
    }),
    # 2026-12-12: GPT-6.3 Astra, released that day; LiteLLM's openai-provider
    # row agrees with OpenAI's model and pricing pages.
    "gpt-6.3-astra": ("openai", {
        "input_cost_per_token": 8.00 / _M,
        "cache_read_input_token_cost": 0.40 / _M,
        "output_cost_per_token": 40.00 / _M,
        "input_cost_per_token_above_272k_tokens": 16.00 / _M,
        "cache_read_input_token_cost_above_272k_tokens": 0.80 / _M,
        "output_cost_per_token_above_272k_tokens": 60.00 / _M,
    }),
    # The long-context tier LiteLLM and OpenAI published by 2026-11-17; the
    # base fields are #989's.
    "gpt-6-astra-law": ("openai", {
        "input_cost_per_token_above_272k_tokens": 20.00 / _M,
        "cache_read_input_token_cost_above_272k_tokens": 2.00 / _M,
        "output_cost_per_token_above_272k_tokens": 75.00 / _M,
    }),
}


@pytest.mark.parametrize("model", sorted(_SCOPED_1118_ROWS))
def test_committed_snapshot_carries_the_1118_rows(model):
    import json
    snap = json.loads((pathlib.Path(__file__).resolve().parent
                       / "fixtures" / "pricing" / "litellm_scoped.json").read_text())
    scoped = pc.scope_litellm(snap)
    provider, fields = _SCOPED_1118_ROWS[model]
    assert model in scoped, model
    assert scoped[model]["litellm_provider"] == provider
    for field, value in fields.items():
        assert scoped[model].get(field) == pytest.approx(value, abs=1e-15), field


def test_offline_coverage_accepts_every_1118_identifier_with_real_predicates():
    """#1118: positively observed rows of each new ID are not coverage gaps
    under the shipped resolvers (base: four `fallback`, two `unpriced`)."""
    observed = [
        ("claude" if model.startswith("claude-") else "codex", model, 3, 9_000)
        for model in _SCOPED_1118_ROWS
    ]
    gaps = pc.classify_coverage(
        observed,
        lambda m: pricing._resolve_model_pricing(m, warn=False),
        pricing._is_codex_fallback,
    )
    assert gaps == []


def test_table_shapes_clean_on_live_tables():
    # gpt-5.3-codex-spark is the one documented all-zero sentinel.
    problems = pc.check_table_shapes(
        pricing.CLAUDE_MODEL_PRICING, pricing.CODEX_MODEL_PRICING,
        zero_sentinels={"gpt-5.3-codex-spark"})
    assert problems == [], problems


# ── Phase B: doctor pricing.coverage (read-only scan + check fn + wiring) ──

import os
import subprocess
import json as _json

_CCTALLY = pathlib.Path(__file__).resolve().parents[1] / "bin" / "cctally"

# Pinned analytic clock for every `pricing-check` invocation below. The command
# derives `expiredSuppressions` from each PRICING_DRIFT_ALLOWLIST entry's
# `expires` against the `_command_as_of()` seam — offline too — and that array
# feeds the actionability predicate, so an unpinned run is a test scheduled to
# change verdict on a calendar date rather than on a code change: from the day
# after Sol's cutover (#643) every clean run here goes exit 0 -> 1 untouched.
# The pin is PRICING_SNAPSHOT_DATE, the date of the latest pricing sync (a
# targeted sync re-verifies only the cards it names); it matches PINNED_AS_OF in
# bin/cctally-pricing-check-test, and
# test_no_suppression_expires_before_the_pricing_snapshot_date holds the floor
# both depend on. Tests that exercise a cutover pass their own date instead.
_PINNED_AS_OF = f"{pricing.PRICING_SNAPSHOT_DATE}T00:00:00Z"


def _run_cctally(args, home, extra_env=None):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["TZ"] = "Etc/UTC"
    # Force prod data-dir layout under the fake HOME (never touch the dev
    # checkout's own data dir) — mirrors the harness's _lib-harness-env.sh.
    env["CCTALLY_DISABLE_DEV_AUTODETECT"] = "1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(_CCTALLY), *args],
        capture_output=True, text=True, env=env,
    )


def _seed_cache_with_models(home, claude_models=(), codex_models=(), age_days=1,
                            as_of=None):
    """Create a minimal cache.db under <home>/.local/share/cctally with the
    SAME schema + WAL the app uses, seeded with one entry per model at
    `age_days` before `as_of` (default: now). `claude_models` / `codex_models`
    are iterables of (model, input_tokens) tuples (token total drives the WARN
    detail).

    Pass `as_of` whenever the command under test runs at a pinned clock AND the
    assertion depends on the entry's age. Leaving the seed on the wall clock
    while the command is pinned decouples the two, and the gap between them
    moves every day until an age-sensitive assertion silently stops
    discriminating — it fails GREEN, on a calendar date, with nothing to say so.
    """
    import sqlite3
    cache_path = home / ".local" / "share" / "cctally" / "cache.db"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    # #787: an owner-established (0700) data dir, as on every install.
    cache_path.parent.chmod(0o700)
    cache_path.with_name("cache.db.maintenance.lock").touch()
    anchor = (dt.datetime.now(dt.timezone.utc) if as_of is None
              else dt.datetime.fromisoformat(str(as_of).replace("Z", "+00:00")))
    ts = (anchor - dt.timedelta(days=age_days))
    ts_iso = ts.isoformat().replace("+00:00", "Z")
    conn = sqlite3.connect(str(cache_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        # Columns mirror bin/_cctally_db.py's _apply_cache_schema exactly.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS session_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_path TEXT NOT NULL,
                line_offset INTEGER NOT NULL,
                timestamp_utc TEXT NOT NULL,
                model TEXT NOT NULL,
                msg_id TEXT, req_id TEXT,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_create_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                usage_extra_json TEXT, cost_usd_raw REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS codex_session_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_path TEXT NOT NULL,
                line_offset INTEGER NOT NULL,
                timestamp_utc TEXT NOT NULL,
                session_id TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0
            )
        """)
        for i, (model, toks) in enumerate(claude_models):
            conn.execute(
                "INSERT INTO session_entries(source_path, line_offset, "
                "timestamp_utc, model, input_tokens) VALUES (?, ?, ?, ?, ?)",
                (f"/fake/{model}.jsonl", i, ts_iso, model, int(toks)),
            )
        for i, (model, toks) in enumerate(codex_models):
            conn.execute(
                "INSERT INTO codex_session_entries(source_path, line_offset, "
                "timestamp_utc, session_id, model, input_tokens, total_tokens) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"/fake/{model}.jsonl", i, ts_iso, "s1", model,
                 int(toks), int(toks)),
            )
        conn.commit()
    finally:
        conn.close()


doctor = _load("_lib_doctor")


def _mk_state(**over):
    import dataclasses as dc
    # Minimal DoctorState: every field None (with the handful of
    # non-Optional bools defaulted False), then override.
    fields = {}
    for f in dc.fields(doctor.DoctorState):
        if f.default is not dc.MISSING or f.default_factory is not dc.MISSING:  # type: ignore[attr-defined]
            continue  # has a default — let the dataclass supply it
        fields[f.name] = None
    fields["claude_jsonl_present"] = False
    fields["codex_jsonl_present"] = False
    fields["dashboard_bind_stored"] = "loopback"
    fields["dev_mode"] = False
    fields["app_dir"] = "/tmp/cctally"
    fields["now_utc"] = dt.datetime(2026, 5, 29, tzinfo=dt.timezone.utc)
    fields["cctally_version"] = "test"
    fields.update(over)
    return doctor.DoctorState(**fields)


def test_check_pricing_coverage_warns_on_unpriced_claude():
    gaps = [pc.CoverageGap("claude", "claude-mystery", "unpriced", 3, 5000)]
    res = doctor._check_pricing_coverage(_mk_state(pricing_coverage=gaps))
    assert res.severity == "warn"
    assert res.id == "pricing.coverage"
    # details is a structured dict (sibling-check convention), not a string.
    assert isinstance(res.details, dict)
    assert "claude-mystery" in [g["model"] for g in res.details["unpriced"]]
    assert res.details["unpriced"][0]["entry_count"] == 3
    assert res.details["unpriced"][0]["token_total"] == 5000
    # The human-facing summary still names the gap kind.
    assert "unpriced" in res.summary


def test_check_pricing_coverage_warns_on_codex_fallback():
    gaps = [pc.CoverageGap("codex", "gpt-7-new", "fallback", 2, 900)]
    res = doctor._check_pricing_coverage(_mk_state(pricing_coverage=gaps))
    assert res.severity == "warn"
    assert "gpt-7-new" in [g["model"] for g in res.details["fallback"]]
    assert "fallback" in res.summary


def test_check_pricing_coverage_ok_when_empty():
    res = doctor._check_pricing_coverage(_mk_state(pricing_coverage=[]))
    assert res.severity == "ok"


def test_check_pricing_coverage_ok_when_none():  # cache absent / unreadable
    res = doctor._check_pricing_coverage(_mk_state(pricing_coverage=None))
    assert res.severity == "ok"


def test_pricing_category_registered():
    # Adding the category must surface "pricing" in every doctor report.
    cat_ids = {c[0] for c in doctor._CATEGORY_DEFINITIONS}
    assert "pricing" in cat_ids
    pricing_cat = next(c for c in doctor._CATEGORY_DEFINITIONS if c[0] == "pricing")
    check_ids = {cid for cid, _fn in pricing_cat[2]}
    assert "pricing.coverage" in check_ids


def _doctor_check(payload, check_id):
    for cat in payload["categories"]:
        for c in cat["checks"]:
            if c["id"] == check_id:
                return c
    raise AssertionError(f"check {check_id!r} not in doctor --json")


def test_doctor_warns_with_seeded_unpriced_model(tmp_path):
    # Seed a cache.db with an UNPRICED Claude model in-window, then doctor
    # --json must include pricing.coverage WARN naming that model.
    _seed_cache_with_models(
        tmp_path,
        claude_models=[("claude-totally-made-up-9000", 12345)],
        age_days=1,
    )
    r = _run_cctally(["doctor", "--json"], home=tmp_path)
    assert r.returncode in (0, 2), r.stderr
    payload = _json.loads(r.stdout)
    c = _doctor_check(payload, "pricing.coverage")
    assert c["severity"] == "warn", c
    models = [g["model"] for g in c["details"]["unpriced"]]
    assert "claude-totally-made-up-9000" in models
    assert c["details"]["unpriced"][0]["token_total"] == 12345
    # The same payload carries the Claude cache freshness read
    # (`SELECT COUNT(*), MAX(timestamp_utc) FROM session_entries`), whose
    # OperationalError is swallowed as "table missing — treat as zero". A broken
    # query would render this populated cache as `0 entries`, a wrong-but-OK
    # freshness verdict; this is the only end-to-end detector of that read now
    # that the 18-pricing-unpriced-model golden is gone (protection map §12).
    sync = _doctor_check(payload, "data.cache_sync_state")
    assert sync["details"]["entries"] == 1, sync
    # The entry was seeded one day before the wall clock doctor reads, so the
    # age is a day plus this test's own runtime (bounded well under 10 minutes).
    age_s = sync["details"]["cache_last_entry_age_s"]
    assert isinstance(age_s, int) and 86_400 <= age_s < 86_400 + 600, sync


def test_doctor_pricing_ignores_out_of_window_models(tmp_path):
    # An unpriced model OLDER than the 30-day window must NOT WARN.
    _seed_cache_with_models(
        tmp_path,
        claude_models=[("claude-old-unpriced", 999)],
        age_days=45,
    )
    r = _run_cctally(["doctor", "--json"], home=tmp_path)
    payload = _json.loads(r.stdout)
    c = _doctor_check(payload, "pricing.coverage")
    assert c["severity"] == "ok", c


# ==========================================================================
# Phase C — `cctally pricing-check` subcommand (C1/C2 integration via
# subprocess; the golden harness `bin/cctally-pricing-check-test` covers the
# byte-stable JSON, this pins the load-bearing exit-code + degraded contracts).
# ==========================================================================


def test_pricing_check_offline_clean_exit0(tmp_path):
    # Fresh HOME, no cache: offline coverage is empty -> nothing actionable.
    r = _run_cctally(["pricing-check", "--offline", "--json"], home=tmp_path,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    assert r.returncode == 0, r.stderr
    doc = _json.loads(r.stdout)
    assert doc["schemaVersion"] == 1
    assert doc["coverage"] == []
    assert doc["status"] in ("ok", "degraded")
    # --offline must not even attempt the network legs.
    assert doc["existence"]["status"] == "skipped"


@pytest.mark.parametrize("cache_state", ["corrupt"])
def test_pricing_check_offline_reports_an_unreadable_cache_as_degraded(
        tmp_path, cache_state):
    """Accuracy (#787 / #861): a cache.db that exists but cannot be read must
    not be reported as "all observed models priced"; the coverage leg is
    unavailable and the check is degraded, with the exit code unchanged. An
    absent cache has no usage to assess and stays a clean run."""
    if cache_state == "corrupt":
        app_dir = tmp_path / ".local" / "share" / "cctally"
        app_dir.mkdir(parents=True)
        for d in (tmp_path / ".local", tmp_path / ".local" / "share", app_dir):
            d.chmod(0o700)
        (app_dir / "cache.db").write_bytes(b"not a database " * 512)
    env = {"CCTALLY_AS_OF": _PINNED_AS_OF}
    js = _run_cctally(["pricing-check", "--offline", "--json"], home=tmp_path,
                      extra_env=env)
    txt = _run_cctally(["pricing-check", "--offline"], home=tmp_path,
                       extra_env=env)
    assert (js.returncode, txt.returncode) == (0, 0), (js.stderr, txt.stderr)
    doc = _json.loads(js.stdout)
    assert doc["coverage"] == []
    if cache_state == "corrupt":
        assert doc["status"] == "degraded", doc
        assert doc["degraded_components"] == ["cache"], doc
        assert ("status: degraded \u2014 incomplete check (cache unavailable)"
                in txt.stdout), txt.stdout
        assert ("Coverage: unavailable (cache.db could not be read)."
                in txt.stdout), txt.stdout
        assert "all observed models priced" not in txt.stdout
    else:
        assert doc["status"] == "ok", doc
        assert doc["degraded_components"] == [], doc
        assert "Coverage: all observed models priced." in txt.stdout


def test_pricing_check_offline_does_not_mutate_fresh_home(tmp_path):
    # Read-only contract (spec §5.1/§5.2): a virgin HOME must not create APP_DIR.
    r = _run_cctally(["pricing-check", "--offline", "--json"], home=tmp_path,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    assert r.returncode == 0, r.stderr
    app_dir = tmp_path / ".local" / "share" / "cctally"
    assert not app_dir.exists(), (
        f"pricing-check mutated APP_DIR: {sorted(p.name for p in app_dir.rglob('*'))}"
    )


def test_pricing_check_offline_finding_exit1(tmp_path):
    # Seed an UNPRICED Claude model -> offline coverage gap -> exit 1.
    _seed_cache_with_models(
        tmp_path,
        claude_models=[("claude-totally-made-up-9000", 12345)],
        age_days=1,
    )
    r = _run_cctally(["pricing-check", "--offline", "--json"], home=tmp_path,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    assert r.returncode == 1, (r.returncode, r.stderr)
    doc = _json.loads(r.stdout)
    assert any(g["kind"] == "unpriced" and g["model"] == "claude-totally-made-up-9000"
               for g in doc["coverage"]), doc


def test_pricing_check_offline_at_the_snapshot_date_has_no_suppressions(tmp_path):
    # staleSuppressions is SKIPPED offline (no network), and no shipped
    # suppression is expired at PRICING_SNAPSHOT_DATE
    # (test_no_suppression_expires_before_the_pricing_snapshot_date holds that
    # floor), so both additive keys are empty and exit 0. The clock is pinned
    # because that second clause is date-dependent: a dated suppression would
    # turn this assertion false on the day after its cutover with no code
    # change.
    r = _run_cctally(["pricing-check", "--offline", "--json"], home=tmp_path,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    assert r.returncode == 0, r.stderr
    doc = _json.loads(r.stdout)
    assert doc["staleSuppressions"] == []
    assert doc["expiredSuppressions"] == []
    # staleSuppressions is network-derived → skipped offline, NOT a degradation.
    assert "litellm" not in doc["degraded_components"]


@pytest.mark.parametrize(
    ("as_of", "expired"),
    [
        # `expired_allowlist_entries` compares strictly: an entry is valid
        # THROUGH its `expires` and actionable from the following day.
        ("2026-12-01T00:00:00Z", False),
        ("2026-12-02T00:00:00Z", True),
    ],
)
def test_pricing_check_offline_expired_suppression_exit1(
    tmp_path, monkeypatch, capsys, as_of, expired,
):
    """The CLI's expiry wiring, end to end: payload array AND exit code.

    Detects a lapsed dated suppression that `pricing-check` stops reporting,
    which would keep a deliberately held rate hidden after the vendor's
    promotion ends (accuracy). Every golden and every other CLI test here
    asserts an EMPTY `expiredSuppressions`, so without this test replacing the
    command's `expired_allowlist_entries` call with a hardcoded `[]` would
    leave the whole estate green. #643's dated Sol suppressions carried this
    test until OpenAI's promotion ended on 2026-11-30 and they were removed
    (2026-12-12); no shipped entry is dated now, so the command runs in-process
    over one injected entry. Offline, the allowlist feeds only the date leg,
    so exactly that entry decides the exit code.
    """
    import argparse
    from conftest import load_script, redirect_paths
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TZ", "Etc/UTC")
    monkeypatch.setenv("CCTALLY_DISABLE_DEV_AUTODETECT", "1")
    monkeypatch.setenv("CCTALLY_AS_OF", as_of)
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    dated = {
        "model": "gpt-6.2-sol",
        "field": "input_cost_per_token",
        "expires": "2026-12-01",
        "reason": "synthetic dated suppression",
    }
    monkeypatch.setitem(ns, "PRICING_DRIFT_ALLOWLIST", [dated])
    import _cctally_pricing_check as cmd

    rc = cmd.cmd_pricing_check(argparse.Namespace(offline=True, json=True))

    doc = _json.loads(capsys.readouterr().out)
    assert doc["expiredSuppressions"] == ([dated] if expired else [])
    assert rc == (1 if expired else 0)
    # Nothing else can be producing the exit code.
    assert doc["coverage"] == []
    assert doc["drift"]["value_drift"] == []
    assert doc["drift"]["missing_from_us"] == []
    assert doc["staleSuppressions"] == []


@pytest.mark.parametrize("source", ["built-in", "downloaded", None])
def test_pricing_check_names_the_prices_it_judged(tmp_path, monkeypatch, capsys, source):
    """#1185. Fails when a report about the downloaded prices reads as one
    about the built-in tables, or when an installation with updates off gets
    a changed output."""
    import argparse
    from conftest import load_script, redirect_paths
    monkeypatch.setenv("CCTALLY_AS_OF", _PINNED_AS_OF)
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    facts = source and {
        "revision": {"claudeCodex": "2026-12-31", "antigravity": "2026-12-28"},
        "source": source, "lastFetch": None}
    monkeypatch.setattr(ns["_cctally_pricing_pack"], "facts", lambda: facts)
    import _cctally_pricing_check as cmd

    cmd.cmd_pricing_check(argparse.Namespace(offline=True, json=True))
    doc = _json.loads(capsys.readouterr().out)
    assert doc.get("revision") == facts and ("revision" in doc) is bool(facts)

    cmd.cmd_pricing_check(argparse.Namespace(offline=True, json=False))
    text = capsys.readouterr().out
    assert ("downloaded" in text and "2026-12-31" in text) is (source == "downloaded")


def test_pricing_summary_findings_present_stale_expired():
    # The cron reports a stale OR expired suppression as an actionable
    # finding, independent of value_drift / missing_from_us.
    mod = _load_summary_script()
    empty = {"drift": {"value_drift": [], "missing_from_us": []},
             "staleSuppressions": [], "expiredSuppressions": []}
    assert mod._findings_present(empty) is False
    assert mod._findings_present({**empty, "staleSuppressions": [{"model": "x"}]}) is True
    assert mod._findings_present({**empty, "expiredSuppressions": [{"model": "y"}]}) is True


def test_pricing_check_offline_all_history_ignores_window(tmp_path):
    # The subcommand's coverage is ALL-HISTORY (vs doctor's 30-day). An
    # unpriced model 45 days old (out of doctor's window) STILL trips it.
    # The seed is anchored to the SAME pinned clock the command runs at: this
    # is the one test whose discrimination depends on the distance between the
    # two, so seeding from the wall clock against a pinned command would let
    # the entry drift inside a 30-day window and stop proving anything.
    _seed_cache_with_models(
        tmp_path,
        claude_models=[("claude-ancient-unpriced", 777)],
        age_days=45,
        as_of=_PINNED_AS_OF,
    )
    r = _run_cctally(["pricing-check", "--offline", "--json"], home=tmp_path,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    assert r.returncode == 1, (r.returncode, r.stderr)
    doc = _json.loads(r.stdout)
    assert any(g["model"] == "claude-ancient-unpriced" for g in doc["coverage"]), doc


def _write_litellm(tmp_path, body):
    f = tmp_path / "ll.json"
    f.write_text(_json.dumps(body))
    return f


_MYTHOS_PREVIEW_LITELLM = {
    "litellm_provider": "anthropic",
    "input_cost_per_token": 1e-05,
    "output_cost_per_token": 5e-05,
    "cache_creation_input_token_cost": 1.25e-05,
    "cache_read_input_token_cost": 1e-06,
}

# LiteLLM's gpt-5.6 Sol row. Since OpenAI's promotion ended on 2026-11-30 it
# carries the $5/$30 card our table holds, so Sol is not a divergence. The bare
# `gpt-5.6` identifier carries the same values upstream and is suppressed as
# an intentional omission, because we alias it to Sol instead of duplicating
# the card (#643); that model-only suppression needs the row.
_GPT_56_SOL_LITELLM = {
    "litellm_provider": "openai",
    "input_cost_per_token": 5e-06,
    "cache_read_input_token_cost": 5e-07,
    "output_cost_per_token": 3e-05,
    "input_cost_per_token_above_272k_tokens": 1e-05,
    "cache_read_input_token_cost_above_272k_tokens": 1e-06,
    "output_cost_per_token_above_272k_tokens": 4.5e-05,
}


# LiteLLM's openai-provider row for the preview identifier we alias to
# gpt-5.5-cyber instead of pricing directly (#989): its model-only suppression
# is stale in any snapshot that lacks the row.
_GPT_55_CYBER_PREVIEW_LITELLM = {
    "litellm_provider": "openai",
    "input_cost_per_token": 1.25e-05,
    "cache_read_input_token_cost": 1.25e-06,
    "output_cost_per_token": 7.5e-05,
}


def _litellm_with_allowlisted_preview(body=None):
    """A sparse LiteLLM fake that still carries every allowlisted divergence.

    Each suppression must map to a real divergence in whatever snapshot the
    run sees, or `stale_allowlist_entries` reports it and the scenario exits 1
    for a reason the scenario is not testing.
    """
    snap = {
        "claude-mythos-preview": dict(_MYTHOS_PREVIEW_LITELLM),
        "gpt-5.6": dict(_GPT_56_SOL_LITELLM),
        "gpt-5.6-sol": dict(_GPT_56_SOL_LITELLM),
        "gpt-5.5-cyber-preview": dict(_GPT_55_CYBER_PREVIEW_LITELLM),
    }
    snap.update(body or {})
    return snap


def _models_file(tmp_path, ids, name="models.json"):
    f = tmp_path / name
    f.write_text(_json.dumps({"data": [{"id": i} for i in ids]}))
    return f


def test_pricing_check_drift_via_injected_litellm_exit1(tmp_path):
    # Inject a LiteLLM snapshot that diverges from our table on one value.
    snap = _litellm_with_allowlisted_preview({
        "claude-3-5-haiku-20241022": {"litellm_provider": "anthropic",
            "input_cost_per_token": 9.99e-07},  # embedded is 8e-07
    })
    f = _write_litellm(tmp_path, snap)
    env = dict(os.environ, HOME=str(tmp_path), TZ="Etc/UTC",
               CCTALLY_AS_OF=_PINNED_AS_OF,
               CCTALLY_DISABLE_DEV_AUTODETECT="1",
               CCTALLY_PRICING_LITELLM_FILE=str(f),
               # Inject an empty (but valid) /v1/models response so the
               # existence leg succeeds and only the drift triggers exit 1.
               CCTALLY_PRICING_MODELS_FILE=str(_models_file(tmp_path, [])))
    r = subprocess.run([sys.executable, str(_CCTALLY), "pricing-check", "--json"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 1, (r.returncode, r.stderr)
    doc = _json.loads(r.stdout)
    assert doc["status"] == "ok"  # both legs succeeded
    assert any(d["model"] == "claude-3-5-haiku-20241022"
               and d["field"] == "input_cost_per_token"
               for d in doc["drift"]["value_drift"]), doc
    assert doc["staleSuppressions"] == []


def test_pricing_check_finding_while_degraded_exit1(tmp_path):
    # PRECEDENCE: a real drift on the LiteLLM leg + the /v1/models leg
    # degraded -> exit 1 (finding wins) but status stays degraded.
    snap = _litellm_with_allowlisted_preview({
        "claude-3-5-haiku-20241022": {"litellm_provider": "anthropic",
            "input_cost_per_token": 9.99e-07},
    })
    f = _write_litellm(tmp_path, snap)
    env = dict(os.environ, HOME=str(tmp_path), TZ="Etc/UTC",
               CCTALLY_AS_OF=_PINNED_AS_OF,
               CCTALLY_DISABLE_DEV_AUTODETECT="1",
               CCTALLY_PRICING_LITELLM_FILE=str(f),
               CCTALLY_PRICING_MODELS_FILE="/nonexistent")  # forces degraded
    r = subprocess.run([sys.executable, str(_CCTALLY), "pricing-check", "--json"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 1, (r.returncode, r.stderr)  # finding wins
    doc = _json.loads(r.stdout)
    assert doc["status"] == "degraded"  # models_api leg degraded
    assert "models_api" in doc["degraded_components"]
    assert any(d["model"] == "claude-3-5-haiku-20241022"
               for d in doc["drift"]["value_drift"]), doc
    assert doc["staleSuppressions"] == []


def test_pricing_check_existence_gap_is_actionable_exit1(tmp_path):
    # The /v1/models leg surfaces a vendor model we don't price -> actionable.
    env = dict(os.environ, HOME=str(tmp_path), TZ="Etc/UTC",
               CCTALLY_AS_OF=_PINNED_AS_OF,
               CCTALLY_DISABLE_DEV_AUTODETECT="1",
               # LiteLLM clean except for the intentional Preview mismatch.
               CCTALLY_PRICING_LITELLM_FILE=str(_write_litellm(
                   tmp_path, _litellm_with_allowlisted_preview())),
               # #1118: the two 5.2 IDs Anthropic lists must not be gaps.
               CCTALLY_PRICING_MODELS_FILE=str(
                   _models_file(tmp_path, ["claude-brand-new-vendor-model",
                                           "claude-fable-5-2",
                                           "claude-mythos-5-2"])))
    r = subprocess.run([sys.executable, str(_CCTALLY), "pricing-check", "--json"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 1, (r.returncode, r.stderr)
    doc = _json.loads(r.stdout)
    assert doc["status"] == "ok"
    assert doc["existence"]["unpriced_vendor_models"] == [
        "claude-brand-new-vendor-model"]
    assert doc["staleSuppressions"] == []


# --- Summary script glue (.github/scripts/pricing_summary.py) -------------
# The weekly cron renders the payload into its step summary and writes no
# GitHub issue (test regime reset, Task 3.6). These cover the script's glue:
# the findings predicate, the rendered summary and its exit codes.

_SUMMARY_SCRIPT = (pathlib.Path(__file__).resolve().parents[1]
                   / ".github" / "scripts" / "pricing_summary.py")


def _load_summary_script():
    spec = importlib.util.spec_from_file_location("pricing_summary", _SUMMARY_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pricing_summary"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_summary_script_findings_present_predicate():
    ps = _load_summary_script()
    assert ps._findings_present({"drift": {"value_drift": [{"model": "x"}],
                                        "missing_from_us": []}}) is True
    assert ps._findings_present({"drift": {"value_drift": [],
                                        "missing_from_us": ["claude-new"]}}) is True
    # ahead_of_litellm is informational only — never drift (invariant #2).
    assert ps._findings_present({"drift": {"value_drift": [], "missing_from_us": [],
                                        "ahead_of_litellm": ["claude-lead"]}}) is False
    assert ps._findings_present({"drift": {"value_drift": [], "missing_from_us": []}}) is False
    assert ps._findings_present({}) is False


def test_summary_script_renders_findings_without_an_issue_marker():
    ps = _load_summary_script()
    summary = ps._build_summary({
        "snapshotDate": "2026-05-04", "litellmSource": "ll", "status": "ok",
        "degraded_components": [],
        "drift": {"value_drift": [{"model": "claude-a", "field": "input_cost_per_token",
                                   "ours": 1e-6, "theirs": 2e-6}],
                  "missing_from_us": ["claude-new"], "ahead_of_litellm": []},
    })
    assert "claude-a" in summary and "input_cost_per_token" in summary
    assert "claude-new" in summary
    assert "Remediation checklist" in summary
    assert "PRICING_SNAPSHOT_DATE" in summary
    assert "<!--" not in summary and "issue" not in summary.lower()
    clean = ps._build_summary({"drift": {"value_drift": [], "missing_from_us": []}})
    assert "No actionable pricing drift" in clean and "Remediation checklist" not in clean


import subprocess as _sp  # noqa: E402


@pytest.mark.parametrize("payload,warned", [
    ({"drift": {"value_drift": [{"model": "x"}], "missing_from_us": []}}, True),
    ({"drift": {"value_drift": [], "missing_from_us": []}}, False),
])
def test_summary_script_writes_the_step_summary_and_warns_only_on_findings(tmp_path, payload, warned):
    f = tmp_path / "p.json"
    f.write_text(_json.dumps(payload))
    summary = tmp_path / "summary.md"
    env = {"PATH": "/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(summary)}
    r = _sp.run([sys.executable, str(_SUMMARY_SCRIPT), str(f)],
                capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    assert summary.read_text().startswith("## Pricing freshness")
    assert ("::warning title=Pricing drift::" in r.stdout) is warned, r.stdout
    assert f"findings={'yes' if warned else 'no'}" in r.stdout


def test_summary_script_bad_payload_exit2(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text("not json")
    r = _sp.run([sys.executable, str(_SUMMARY_SCRIPT), str(f)],
                capture_output=True, text=True, timeout=30)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)


# ---- _chip_for_model family bucketing (#244) -------------------------------

@pytest.mark.parametrize("model,chip", [
    ("claude-opus-5", "opus"),            # dateless id — family token still matches
    ("claude-opus-4-8", "opus"),
    ("claude-sonnet-4-6", "sonnet"),
    ("claude-haiku-4-5-20251001", "haiku"),
    ("claude-fable-5", "fable"),          # #244 — dedicated family, not 'other'
    ("CLAUDE-FABLE-5", "fable"),          # case-insensitive
])
def test_chip_for_model_known_families(model, chip):
    assert pricing._chip_for_model(model) == chip


@pytest.mark.parametrize("model", ["gpt-5", "<synthetic>", "", None, "mystery-9000"])
def test_chip_for_model_unknown_is_other_not_sonnet(model):
    # The regression guard mirroring the frontend modelChipClass: an
    # unrecognized id must bucket to the neutral 'other', never 'sonnet'.
    assert pricing._chip_for_model(model) == "other"


# ── #1144 S1 F8: Antigravity dated cards (spec §6.9) ──────────────────────
#
# Every expected price below is transcribed from spec §6.9.2 as a literal
# (USD per 1M tokens) and computed here in integer nano-USD; nothing reads
# ANTIGRAVITY_MODEL_PRICING, so a wrong card in the table cannot agree with
# its own oracle.

_AG_TOKENS = {"input_tokens": 1_000_000, "output_tokens": 100_000,
              "cache_read_tokens": 10_000}


def _ag_attempt(model, when, overrides=None, **lanes):
    row = {"model": model, "timestamp_utc": when, "vector_state": "supported",
           "lane_conflict": 0, "lane_presence": 0b1011, "cache_write_tokens": None,
           "thinking_tokens": None, "visible_output_tokens": None, **_AG_TOKENS}
    row.update(lanes)
    row.update(overrides or {})
    return row


def _ag_nano(rates, tokens=None):
    """Literal oracle: Σ tokens × (rate per 1M × 1000) nano-USD."""
    tokens = tokens or _AG_TOKENS
    rin, rout, rcr = (int(round(float(r) * 1000)) for r in rates)
    return (tokens["input_tokens"] * rin + tokens["output_tokens"] * rout
            + tokens["cache_read_tokens"] * rcr)


def _ag_price(model, when, overrides=None, **lanes):
    return pricing.price_antigravity_attempt(_ag_attempt(model, when, overrides, **lanes))


def _ag_unpriced(model, when, detail, **lanes):
    got = _ag_price(model, when, **lanes)
    assert (got.nano_usd, got.reason, got.detail) == (None, "no_dated_price", detail), (
        model, when, got)


_AG_AMBIGUOUS = [
    ("gemini-4-hydrogen", "2026-11-11T10:00:00.000000Z"),
    ("gemini-4-hydrogen", "2026-11-12T11:59:59.999999Z"),
    ("gemini-4-hydrogen-tiered", "2026-11-11T10:00:00.000000Z"),
    ("gemini-4-hydrogen-tiered", "2026-11-12T11:59:59.999999Z"),
    ("gemini-helium", "2026-12-17T10:00:00.000000Z"),
    ("gemini-helium", "2026-12-18T11:59:59.999999Z"),
    ("gemini-4-helium", "2026-12-17T10:00:00.000000Z"),
    ("gemini-4-helium", "2026-12-18T11:59:59.999999Z"),
    ("gemini-helium-tiered", "2026-12-17T10:00:00.000000Z"),
    ("gemini-helium-tiered", "2026-12-18T11:59:59.999999Z"),
    ("gemini-4-neon", "2026-11-17T10:00:00.000000Z"),
    ("gemini-4-carbon", "2026-11-09T10:00:00.000000Z"),
    ("gemini-4-carbon", "2026-11-30T10:00:00.000000Z"),
    ("gemini-4-carbon", "2026-12-01T05:31:22.999999Z"),
    ("gemini-4-argon", "2026-10-12T10:00:00.000000Z"),
    ("gemini-4-argon", "2026-12-01T11:59:59.999999Z"),
    ("gemini-3.6-flash", "2026-07-20T10:00:00.000000Z"),
    ("gemini-3.6-flash", "2026-08-12T04:23:35.000001Z"),
    ("gemini-3.6-flash", "2026-08-13T18:11:23.999999Z"),
    ("gemini-3.6-flash", "2026-12-31T10:00:00.000000Z"),
    ("gemini-3.6-flash", "2027-01-01T11:59:59.999999Z"),
    ("gemini-3.7-flash", "2026-08-12T10:00:00.000000Z"),
    ("gemini-3.7-flash", "2026-10-07T10:00:00.000000Z"),
    ("gemini-3.8-flash", "2026-09-01T10:00:00.000000Z"),
    ("gemini-3.1-pro-preview", "2026-02-18T10:00:00.000000Z"),
]


@pytest.mark.parametrize("model, when, rates", [
    # Boundary instants: the first priced microsecond after a date-only
    # ambiguity window [D-1 10:00Z, D 12:00Z).
    ("gemini-4-hydrogen", "2026-11-12T12:00:00.000000Z", ("1.50", "7.50", "0.075")),
    ("gemini-4-hydrogen-tiered", "2026-11-12T12:00:00.000000Z", ("1.50", "7.50", "0.075")),
    ("gemini-helium", "2026-12-18T12:00:00.000000Z", ("1.50", "7.50", "0.075")),
    ("gemini-4-helium", "2026-12-18T12:00:00.000000Z", ("1.50", "7.50", "0.075")),
    ("gemini-helium-tiered", "2026-12-18T12:00:00.000000Z", ("1.50", "7.50", "0.075")),
    ("gemini-4-neon", "2026-11-18T12:00:00.000000Z", ("3.00", "15.00", "0.15")),
    ("gemini-4-carbon", "2026-11-10T12:00:00.000000Z", ("2.00", "10.00", "0.10")),
    ("gemini-4-carbon", "2026-11-30T09:59:59.999999Z", ("2.00", "10.00", "0.10")),
    # Evidence instant: carbon's second card begins at the snapshot second.
    ("gemini-4-carbon", "2026-12-01T05:31:23.000000Z", ("4.00", "20.00", "0.20")),
    ("gemini-4-argon", "2026-10-13T12:00:00.000000Z", ("2.00", "10.00", "0.10")),
    ("gemini-4-argon", "2026-12-01T12:00:00.000000Z", ("4.00", "20.00", "0.20")),
    ("gemini-4-argon", "2026-12-14T09:59:59.999999Z", ("4.00", "20.00", "0.20")),
    # 3.6 Flash: a bracketed change keeps each evidence instant on its card.
    ("gemini-3.6-flash", "2026-07-21T12:00:00.000000Z", ("1.50", "7.50", "0.15")),
    ("gemini-3.6-flash", "2026-08-12T04:23:35.000000Z", ("1.50", "7.50", "0.15")),
    ("gemini-3.6-flash", "2026-08-13T18:11:24.000000Z", ("0.75", "3.75", "0.075")),
    ("gemini-3.6-flash", "2026-12-31T09:59:59.999999Z", ("0.75", "3.75", "0.075")),
    # Expiry instants: the dated price change on 2027-01-01.
    ("gemini-3.6-flash", "2027-01-01T12:00:00.000000Z", ("1.50", "7.50", "0.15")),
    ("gemini-3.8-flash", "2026-09-02T12:00:00.000000Z", ("0.75", "3.75", "0.075")),
    ("gemini-3.8-flash", "2027-01-01T12:00:00.000000Z", ("1.50", "7.50", "0.15")),
    ("gemini-3.7-flash", "2026-08-13T12:00:00.000000Z", ("0.75", "3.75", "0.075")),
    ("gemini-3.7-flash", "2026-10-07T09:59:59.999999Z", ("0.75", "3.75", "0.075")),
    # Normalization: `models/`, case and one effort suffix on a card model.
    ("models/Gemini-4-Neon-HIGH", "2026-11-20T00:00:00Z", ("3.00", "15.00", "0.15")),
    ("gemini-4-hydrogen-minimal", "2026-11-20T00:00:00Z", ("1.50", "7.50", "0.075")),
    ("gemini-4-hydrogen-tiered-high", "2026-12-30T07:20:42Z", ("1.50", "7.50", "0.075")),
    ("models/Gemini-4-Hydrogen-Tiered-LOW", "2026-12-30T07:20:42Z", ("1.50", "7.50", "0.075")),
    ("gemini-4-hydrogen-tiered-xhigh", "2026-12-30T07:20:42Z", ("1.50", "7.50", "0.075")),
    ("models/Gemini-Helium-XHIGH", "2026-12-28T07:48:23Z", ("1.50", "7.50", "0.075")),
    ("gemini-4-helium-high", "2026-12-28T07:48:23Z", ("1.50", "7.50", "0.075")),
    ("gemini-helium-tiered-xhigh", "2026-12-31T21:55:56Z", ("1.50", "7.50", "0.075")),
    ("models/Gemini-Helium-Tiered-LOW", "2026-12-31T21:55:56Z", ("1.50", "7.50", "0.075")),
    ("gemini-helium-tiered-high", "2026-12-31T21:55:56Z", ("1.50", "7.50", "0.075")),
] + [(model, when, None) for model, when in _AG_AMBIGUOUS])
def test_antigravity_dated_cards_and_ambiguity(model, when, rates):
    """Detects a wrong card at a boundary, evidence or expiry instant, or a
    date-only boundary priced under an assumed time zone instead of unpriced
    inside its ambiguity window: each misprices Antigravity calls (accuracy)."""
    if rates is None:
        _ag_unpriced(model, when, "ambiguous_effective_time")
        return
    got = _ag_price(model, when)
    assert got.reason is None, got
    assert got.nano_usd == _ag_nano(rates), (model, when, got)



def test_antigravity_redirect_edges_and_target_ambiguity():
    """Detects a redirect priced as its own model, a redirect edge off by one,
    or a redirect that ignores its target's ambiguity window (accuracy)."""
    carbon = ("4.00", "20.00", "0.20")
    # Argon routes to Carbon from 2026-12-15T12:00Z, priced at Carbon's card.
    assert _ag_price("gemini-4-argon", "2026-12-15T12:00:00Z").nano_usd == _ag_nano(carbon)
    _ag_unpriced("gemini-4-argon", "2026-12-15T11:59:59.999999Z", "ambiguous_effective_time")
    _ag_unpriced("gemini-4-argon", "2026-12-14T10:00:00Z", "ambiguous_effective_time")
    # 3.7 Flash routes to 3.8 Flash from 2026-10-08T12:00Z, at 3.8's card.
    flash38 = ("0.75", "3.75", "0.075")
    assert _ag_price("gemini-3.7-flash", "2026-10-08T12:00:00Z").nano_usd == _ag_nano(flash38)
    _ag_unpriced("gemini-3.7-flash", "2026-10-08T11:59:59.999999Z", "ambiguous_effective_time")
    assert _ag_price("gemini-3.7-flash", "2026-12-31T09:59:59.999999Z"
                     ).nano_usd == _ag_nano(flash38)
    # The target's own 2027-01-01 window applies to the redirect too.
    _ag_unpriced("gemini-3.7-flash", "2026-12-31T10:00:00Z", "ambiguous_effective_time")
    _ag_unpriced("gemini-3.7-flash", "2027-01-01T11:59:59.999999Z", "ambiguous_effective_time")
    assert _ag_price("gemini-3.7-flash", "2027-01-01T12:00:00Z"
                     ).nano_usd == _ag_nano(("1.50", "7.50", "0.15"))
    # The redirect resolves to the target's card id.
    assert _ag_price("gemini-4-argon", "2026-12-16T00:00:00Z"
                     ).card_id.startswith("gemini-4-carbon@")
    # Antigravity wire ID `gemini-4-helium` redirects to `gemini-helium`.
    helium_res = _ag_price("gemini-4-helium", "2026-12-28T07:48:23Z")
    assert helium_res.nano_usd == _ag_nano(("1.50", "7.50", "0.075"))
    assert helium_res.card_id.startswith("gemini-helium@")
    # Antigravity wire ID `gemini-helium-tiered-xhigh` normalizes to
    # `gemini-helium-tiered` and redirects to `gemini-helium`.
    helium_tiered_res = _ag_price("gemini-helium-tiered-xhigh", "2026-12-31T21:55:56Z")
    assert helium_tiered_res.nano_usd == _ag_nano(("1.50", "7.50", "0.075"))
    assert helium_tiered_res.card_id.startswith("gemini-helium@")
    # Antigravity wire ID `gemini-4-hydrogen-tiered-high` normalizes to
    # `gemini-4-hydrogen-tiered` and redirects to `gemini-4-hydrogen`.
    tiered_res = _ag_price("gemini-4-hydrogen-tiered-high", "2026-12-30T07:20:42Z")
    assert tiered_res.nano_usd == _ag_nano(("1.50", "7.50", "0.075"))
    assert tiered_res.card_id.startswith("gemini-4-hydrogen@")
    # All Helium IDs and tiered Hydrogen are verified for token-relation totals.
    import _lib_antigravity_report as report
    for m in ("gemini-helium", "gemini-4-helium"):
        meas = report.attempt_measures(_ag_attempt(m, "2026-12-28T07:48:23Z"))
        assert meas.verified and meas.total_tokens == 1_110_000, (m, meas)
    for m in ("gemini-helium-tiered", "gemini-helium-tiered-xhigh"):
        meas = report.attempt_measures(_ag_attempt(m, "2026-12-31T21:55:56Z"))
        assert meas.verified and meas.total_tokens == 1_110_000, (m, meas)
        assert meas.display_model == m
    for m in ("gemini-4-hydrogen-tiered", "gemini-4-hydrogen-tiered-high"):
        meas = report.attempt_measures(_ag_attempt(m, "2026-12-30T07:20:42Z"))
        assert meas.verified and meas.total_tokens == 1_110_000, (m, meas)
        assert meas.display_model == m


def test_antigravity_evidence_gap_and_open_card_cutoff():
    """Detects the 3.1 Pro evidence gap priced from a neighbouring card, and an
    open-ended card trusted past its cutoff, both silent misprices (accuracy)."""
    pro = ("2.00", "12.00", "0.20")
    # Below the 200k whole-request tier, so the base card applies.
    small = {"input_tokens": 100_000, "output_tokens": 10_000, "cache_read_tokens": 1_000}

    def pro_at(when):
        return _ag_price("gemini-3.1-pro-preview", when, **small).nano_usd

    assert pro_at("2026-02-19T12:00:00Z") == _ag_nano(pro, small)
    assert pro_at("2026-02-20T11:10:02.000000Z") == _ag_nano(pro, small)
    _ag_unpriced("gemini-3.1-pro-preview", "2026-02-20T11:10:02.000001Z", "unevidenced_gap")
    _ag_unpriced("gemini-3.1-pro-preview", "2026-11-20T10:32:59.999999Z", "unevidenced_gap")
    assert pro_at("2026-11-20T10:33:00Z") == _ag_nano(pro, small)
    # The open-card cutoff: 2027-02-14T00:00:00Z (2026-12-31 + 45d) is exclusive.
    for model, rates in (("gemini-4-hydrogen", ("1.50", "7.50", "0.075")),
                         ("gemini-4-hydrogen-tiered", ("1.50", "7.50", "0.075")),
                         ("gemini-4-hydrogen-tiered-high", ("1.50", "7.50", "0.075")),
                         ("gemini-helium", ("1.50", "7.50", "0.075")),
                         ("gemini-4-helium", ("1.50", "7.50", "0.075")),
                         ("gemini-helium-tiered", ("1.50", "7.50", "0.075")),
                         ("gemini-helium-tiered-xhigh", ("1.50", "7.50", "0.075")),
                         ("gemini-3.1-pro-preview", pro)):
        assert _ag_price(model, "2027-02-13T23:59:59.999999Z", **small
                         ).nano_usd == _ag_nano(rates, small)
        _ag_unpriced(model, "2027-02-14T00:00:00Z", "stale_table")
    # Before any card: no dated price, never a neighbouring card.
    got = _ag_price("gemini-4-hydrogen", "2026-11-01T00:00:00Z")
    assert (got.nano_usd, got.reason) == (None, "no_dated_price"), got
    got_ht = _ag_price("gemini-4-hydrogen-tiered-high", "2026-11-01T00:00:00Z")
    assert (got_ht.nano_usd, got_ht.reason, got_ht.detail) == (
        None, "no_dated_price", "no_card"), got_ht
    got_he = _ag_price("gemini-helium", "2026-12-17T09:59:59.999999Z")
    assert (got_he.nano_usd, got_he.reason, got_he.detail) == (
        None, "no_dated_price", "no_card"), got_he
    got_het = _ag_price("gemini-helium-tiered-xhigh", "2026-12-17T09:59:59.999999Z")
    assert (got_het.nano_usd, got_het.reason, got_het.detail) == (
        None, "no_dated_price", "no_card"), got_het


def test_antigravity_whole_request_tier_boundary():
    """Detects a tier off by one or applied per lane instead of per request:
    a 200k-token request priced at the wrong rate (accuracy)."""
    base, tier = ("2.00", "12.00", "0.20"), ("4.00", "18.00", "0.40")
    when = "2026-11-25T00:00:00Z"
    at = {"input_tokens": 150_000, "output_tokens": 1_000, "cache_read_tokens": 50_000}
    above = {"input_tokens": 150_001, "output_tokens": 1_000, "cache_read_tokens": 50_000}
    assert _ag_price("gemini-3.1-pro-preview", when, **at).nano_usd == _ag_nano(base, at)
    # 200,001: every lane, output and cache read included, uses the tier.
    assert _ag_price("gemini-3.1-pro-preview", when, **above).nano_usd == _ag_nano(tier, above)
    # Output alone never crosses the tier.
    big_out = {"input_tokens": 100, "output_tokens": 900_000, "cache_read_tokens": 0}
    assert _ag_price("gemini-3.1-pro-preview", when, **big_out).nano_usd == _ag_nano(base, big_out)
    # Thinking is inside output and is charged once (not added).
    thinking = _ag_price("gemini-3.1-pro-preview", when, thinking_tokens=500, **at)
    assert thinking.nano_usd == _ag_nano(base, at)


@pytest.mark.parametrize("overrides, reason", [
    ({"model": None}, "unresolved_model"),
    ({"model": "claude-sonnet-4-6"}, "third_party_token_relation_unverified"),
    ({"model": "gpt-oss-120b"}, "third_party_token_relation_unverified"),
    ({"model": "gemini-9-unknown"}, "unknown_model"),
    ({"model": "gemini-4-neon-ultra"}, "unknown_model"),
    ({"timestamp_utc": None}, "no_dated_price"),
    ({"vector_state": "incompatible"}, "incomplete_usage"),
    ({"lane_conflict": 0b10}, "incomplete_usage"),
    ({"cache_write_tokens": 5}, "cache_write_price_unavailable"),
])
def test_antigravity_unpriced_reasons_survive_all_and_share(overrides, reason):
    """Detects an unpriced call silently costed at $0 or losing its reason, so
    a report would understate cost without saying why (accuracy)."""
    got = _ag_price("gemini-4-neon", "2026-11-20T00:00:00Z", overrides)
    assert (got.nano_usd, got.reason) == (None, reason), got
    # The same reason reaches every report surface through the one footnote.
    import _lib_antigravity_report as report
    measured = report.measure_attempts([{
        **_ag_attempt("gemini-4-neon", "2026-11-20T00:00:00Z", overrides),
        "conversation_key": "k", "native_conversation_id": "n"}])
    agg = report.Aggregate(key="Total")
    for row, measures, price in measured:
        agg.add(row, measures, price)
    assert agg.unpriced_by_reason == {reason: 1}
    assert report.cost_cell(agg) == "—"
    assert report.UNPRICED_REASON_LABELS[reason] in report.unpriced_line(agg)
    # A zero cache write is a measured zero, never a missing price.
    if reason == "cache_write_price_unavailable":
        zero = _ag_price("gemini-4-neon", "2026-11-20T00:00:00Z", cache_write_tokens=0)
        assert zero.reason is None


def test_antigravity_lane_bits_and_shapes_agree_with_wire():
    """Detects a pricing lane mask that drifts from the wire lane order, so a
    withheld counter would be priced as zero (accuracy)."""
    import _lib_antigravity_wire as wire
    priced = sum(wire.LANE_BITS[lane] for lane in (
        "input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens"))
    assert pricing._AG_PRICED_LANE_BITS == priced
    assert pricing.check_antigravity_table_shapes() == []


def _ag_seed_home(home, attempts):
    """A scratch install whose cache.db is the pricing-check builder's
    Antigravity-admitted fixture holding ``attempts``."""
    spec = importlib.util.spec_from_file_location(
        "build_pricing_check_fixtures_for_test", _BIN / "build-pricing-check-fixtures.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    data = home / ".local" / "share" / "cctally"
    data.mkdir(parents=True, exist_ok=True)
    data.chmod(0o700)
    (data / "cache.db.maintenance.lock").touch()
    builder._seed_antigravity_cache(data / "cache.db", [
        builder._ag_attempt(rid, model) for rid, model in attempts])
    return builder


def test_pricing_check_antigravity_coverage_drift_shape(tmp_path):
    """Detects an Antigravity model pricing-check cannot price reported as
    clean, drift missed on the dated card, a Vertex or historical rate
    compared, or a malformed card table passing: each lets Antigravity cost
    go silently wrong (accuracy)."""
    import _cctally_pricing_check as cmd
    # Drift: only the card active on the check date, only gemini/ entries
    # with litellm_provider gemini, per token.
    litellm = {
        "gemini/gemini-4-neon": {"litellm_provider": "gemini",
                                 "input_cost_per_token": 3.5e-06,
                                 "output_cost_per_token": 1.5e-05,
                                 "cache_read_input_token_cost": 1.5e-07},
        "gemini/gemini-4-carbon": {"litellm_provider": "gemini",
                                   "input_cost_per_token": 2e-06},
        "vertex_ai/gemini-4-hydrogen": {"litellm_provider": "vertex_ai-language-models",
                                        "input_cost_per_token": 9e-06},
    }
    on = dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)
    rows = cmd._antigravity_drift(litellm, on)
    # Neon's input differs; Carbon's active card is 4.00/1M, so the 2.00
    # upstream value drifts too, but never against Carbon's historical card.
    assert {(r["model"], r["field"]) for r in rows} == {
        ("gemini-4-neon", "input"), ("gemini-4-carbon", "input")}
    neon = next(r for r in rows if r["model"] == "gemini-4-neon")
    assert neon["ours"] == pytest.approx(3e-06) and neon["theirs"] == 3.5e-06
    # Before Carbon's second card, the upstream 2.00 matches its first card.
    early = cmd._antigravity_drift(litellm, dt.datetime(2026, 11, 20, tzinfo=dt.timezone.utc))
    assert {(r["model"], r["field"]) for r in early} == {("gemini-4-neon", "input")}
    # Tier fields compare only on a matching upstream threshold.
    pro = {"gemini/gemini-3.1-pro-preview": {
        "litellm_provider": "gemini", "input_cost_per_token": 2e-06,
        "output_cost_per_token": 1.2e-05, "cache_read_input_token_cost": 2e-07,
        "input_cost_per_token_above_200k_tokens": 5e-06}}
    assert [(r["field"]) for r in cmd._antigravity_drift(pro, on)] == [
        "input_above_200k_tokens"]
    # Helium matches LiteLLM at $1.50/$7.50/$0.075 on 2026-12-28 and flags drift
    # if upstream diverges; the gemini-4-helium redirect is excluded from drift
    # even if an upstream entry carries a conflicting rate.
    on_dec28 = dt.datetime(2026, 12, 28, tzinfo=dt.timezone.utc)
    he_clean = {
        "gemini/gemini-helium": {
            "litellm_provider": "gemini", "input_cost_per_token": 1.5e-06,
            "output_cost_per_token": 7.5e-06, "cache_read_input_token_cost": 7.5e-08},
        "gemini/gemini-4-helium": {
            "litellm_provider": "gemini", "input_cost_per_token": 9.9e-06,
            "output_cost_per_token": 9.9e-05, "cache_read_input_token_cost": 9.9e-07},
    }
    assert cmd._antigravity_drift(he_clean, on_dec28) == []
    he_drift = {"gemini/gemini-helium": {
        "litellm_provider": "gemini", "input_cost_per_token": 2e-06,
        "output_cost_per_token": 7.5e-06, "cache_read_input_token_cost": 7.5e-08}}
    assert [(r["model"], r["field"]) for r in cmd._antigravity_drift(he_drift, on_dec28)] == [
        ("gemini-helium", "input")]
    # The gemini-helium-tiered redirect is excluded from drift even if an
    # upstream entry carries a conflicting rate, while gemini-helium itself
    # stays drift-checked.
    on_dec31 = dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc)
    het_clean = {
        "gemini/gemini-helium": {
            "litellm_provider": "gemini", "input_cost_per_token": 1.5e-06,
            "output_cost_per_token": 7.5e-06, "cache_read_input_token_cost": 7.5e-08},
        "gemini/gemini-helium-tiered": {
            "litellm_provider": "gemini", "input_cost_per_token": 9.9e-06,
            "output_cost_per_token": 9.9e-05, "cache_read_input_token_cost": 9.9e-07},
    }
    assert cmd._antigravity_drift(het_clean, on_dec31) == []
    # The gemini-4-hydrogen-tiered redirect is excluded from drift even if an
    # upstream entry carries a conflicting rate, while gemini-4-hydrogen itself
    # stays drift-checked.
    on_dec30 = dt.datetime(2026, 12, 30, tzinfo=dt.timezone.utc)
    ht_clean = {
        "gemini/gemini-4-hydrogen": {
            "litellm_provider": "gemini", "input_cost_per_token": 1.5e-06,
            "output_cost_per_token": 7.5e-06, "cache_read_input_token_cost": 7.5e-08},
        "gemini/gemini-4-hydrogen-tiered": {
            "litellm_provider": "gemini", "input_cost_per_token": 9.9e-06,
            "output_cost_per_token": 9.9e-05, "cache_read_input_token_cost": 9.9e-07},
    }
    assert cmd._antigravity_drift(ht_clean, on_dec30) == []
    # Actionability: a declared window or gap is informational.
    assert cmd._antigravity_actionable("no_dated_price", "stale_table")
    assert cmd._antigravity_actionable("no_dated_price", "no_card")
    assert not cmd._antigravity_actionable("no_dated_price", "ambiguous_effective_time")
    assert not cmd._antigravity_actionable("no_dated_price", "unevidenced_gap")
    assert not cmd._antigravity_actionable("third_party_token_relation_unverified", None)
    # Shape: a broken table is reported (overlap, decimals, empty source,
    # missing redirect target, a card model outside the verified list).
    good = pricing.ANTIGRAVITY_MODEL_PRICING
    card = good["gemini-4-neon"][0]
    broken = {
        "gemini-4-neon": (card._replace(input=pricing.Decimal("3.0001"), source=" "),),
        "gemini-4-argon": (card._replace(redirect="gemini-9", input=None, output=None,
                                         cache_read=None),),
    }
    problems = pricing.check_antigravity_table_shapes(
        broken, {"gemini-4-neon": pricing.ANTIGRAVITY_PRICING_AMBIGUITY["gemini-4-neon"]
                 + ((card.effective_from, card.effective_from + dt.timedelta(hours=1),
                     "ambiguous_effective_time"),)},
        verified={"gemini-4-argon"})
    text = " | ".join(f"{p.model}: {p.problem}" for p in problems)
    for needle in ("three decimals", "empty source", "has no cards",
                   "missing from ANTIGRAVITY_VERIFIED_RELATION_MODELS", "overlaps"):
        assert needle in text, text
    assert pricing.check_antigravity_table_shapes() == []

    # Coverage end to end: grouped by (model, reason), actionable flagged,
    # the exit precedence joined, and the cache never written.
    home = tmp_path / "home"
    _ag_seed_home(home, [("neon-1", "gemini-4-neon"), ("u-1", "gemini-9-unpriced"),
                         ("u-2", "gemini-9-unpriced"), ("x-1", None),
                         ("c-1", "claude-sonnet-5-5")])
    cache = home / ".local" / "share" / "cctally" / "cache.db"
    before = (cache.read_bytes(), cache.stat().st_mtime_ns)
    r = _run_cctally(["pricing-check", "--offline", "--json"], home=home,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    payload = _json.loads(r.stdout)
    leg = payload["antigravity"]
    assert leg["status"] == "ok" and leg["snapshotDate"] == "2026-12-31"
    assert leg["coverageComplete"] is False  # no walk receipt vouches for it
    assert [(g["model"], g["reason"], g["actionable"], g["calls"]) for g in leg["coverage"]] == [
        ("(unresolved)", "unresolved_model", False, 1),
        ("claude-sonnet-5-5", "third_party_token_relation_unverified", False, 1),
        ("gemini-9-unpriced", "unknown_model", True, 2),
    ]
    assert leg["coverage"][2]["tokenTotal"] == 2 * (1000 + 200 + 100)
    assert leg["drift"] == [] and leg["shape"] == []
    assert r.returncode == 1, r.stderr
    assert (cache.read_bytes(), cache.stat().st_mtime_ns) == before
    text = _run_cctally(["pricing-check", "--offline"], home=home,
                        extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF}).stdout
    assert "gemini-9-unpriced: 2 calls / 2600 tokens — unpriced (excluded from Cost)" in text
    assert ("review ANTIGRAVITY_MODEL_PRICING; bump ANTIGRAVITY_PRICING_SNAPSHOT_DATE"
            " on sync.") in text
    # Informational rows only: exit 0 and no Antigravity section in the text.
    quiet = tmp_path / "quiet"
    _ag_seed_home(quiet, [("x-1", None), ("c-1", "claude-sonnet-5-5")])
    q = _run_cctally(["pricing-check", "--offline"], home=quiet,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    assert q.returncode == 0 and "Antigravity" not in q.stdout, q.stdout
    # An unreadable cache makes the leg unavailable and the check degraded.
    broken_home = tmp_path / "broken"
    data = broken_home / ".local" / "share" / "cctally"
    data.mkdir(parents=True)
    data.chmod(0o700)
    (data / "cache.db").write_bytes(b"not a sqlite database\n" * 64)
    (data / "cache.db.maintenance.lock").touch()
    b = _run_cctally(["pricing-check", "--offline", "--json"], home=broken_home,
                     extra_env={"CCTALLY_AS_OF": _PINNED_AS_OF})
    bad = _json.loads(b.stdout)
    assert bad["antigravity"]["status"] == "unavailable"
    assert bad["status"] == "degraded" and bad["degraded_components"] == ["cache"]
