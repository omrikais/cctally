"""The pricing pack's pure layer (#1185): encode, validate, compare, install.

A pack replaces the embedded prices of an installed cctally. Each test names
the failure a user would meet: a wrong or lost price, a model that costs 0, or
an update that takes a working price away.
"""
import copy
import dataclasses
import datetime as dt
import importlib
import json
import sys
from types import SimpleNamespace

import pytest

import _lib_pricing

VERSION = "1.128.3"


def _day(text, days):
    return (dt.date.fromisoformat(text) + dt.timedelta(days=days)).isoformat()


# Relative to this version's own dates, so a pricing sync moves no test.
CC_DATE, AG_DATE = _lib_pricing.installed_revision()
CC_NEXT, AG_NEXT = _day(CC_DATE, 1), _day(AG_DATE, 1)
TODAY = dt.date.fromisoformat(max(CC_NEXT, AG_NEXT))
AG_CUTOFF = _day(AG_NEXT, 45)
_MODULES = ("_lib_pricing", "_lib_pricing_check", "_lib_antigravity_report",
            "_lib_pricing_pack")


@pytest.fixture
def k(monkeypatch):
    """The four pure modules, loaded fresh: an install changes tables in
    place, and nothing here may leak into another test."""
    for name in _MODULES:
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    return SimpleNamespace(
        pricing=importlib.import_module("_lib_pricing"),
        report=importlib.import_module("_lib_antigravity_report"),
        pack=importlib.import_module("_lib_pricing_pack"))


def document(k, *, claude_codex=CC_NEXT, antigravity=None):
    """The embedded prices as a published document, one revision later."""
    doc = json.loads(k.pack.encode(k.pack.embedded_pack()))
    doc["revision"]["claudeCodex"] = claude_codex
    if antigravity is not None:
        doc["revision"]["antigravity"] = antigravity
    return doc


def decode(k, doc, *, version=VERSION, today=TODAY):
    raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return k.pack.decode(raw, running_version=version,
                         embedded=k.pack.embedded_pack(), today=today)


CLAUDE_CARD = {"input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05,
               "cache_creation_input_token_cost": 3.75e-06,
               "cache_read_input_token_cost": 3e-07}
CODEX_CARD = {"input_cost_per_token": 2e-06, "output_cost_per_token": 1e-05,
              "cache_read_input_token_cost": 2e-07}


def ag_card(**changes):
    card = {"from": "2026-12-29T12:00:00Z", "until": None, "input": "1.50",
            "output": "7.50", "cacheRead": "0.075", "cacheWrite": None,
            "tierThreshold": None, "tier": None, "source": "test"}
    return {**card, **changes}


def ag_redirect(target, **changes):
    return {"from": "2026-12-29T12:00:00Z", "until": None, "redirect": target,
            "source": "test", **changes}


ATTEMPT = {"model": "gemini-3.1-pro-preview-high",
           "timestamp_utc": "2026-12-20T10:00:00Z", "input_tokens": 250_000,
           "output_tokens": 1_000, "cache_read_tokens": 4_000,
           "cache_write_tokens": 0, "lane_conflict": 0, "decoder_revision": 1}


# ── Round trip and install ────────────────────────────────────────────────

def test_a_published_copy_of_the_embedded_prices_loses_nothing(k):
    """Fails when a price field is lost between the publisher and the reader,
    which would silently change a cost after an update."""
    p = k.pricing

    def state():
        return (p.pricing_revision_identity(p.current_pricing_snapshot(),
                                            include_antigravity=True),
                p.antigravity_accounting_identity(),
                p.live_pricing_revision_identity(), p.live_codex_pricing_identity(),
                p.ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF,
                p.price_antigravity_attempt(ATTEMPT), p.installed_revision(),
                list(k.report.ANTIGRAVITY_VERIFIED_RELATION_MODELS),
                copy.deepcopy(p.PRICING_DRIFT_ALLOWLIST))

    before = state()
    assert before[5].nano_usd
    raw = k.pack.encode(k.pack.embedded_pack()).encode()
    pack = k.pack.decode(raw, running_version=VERSION, today=TODAY,
                         embedded=k.pack.embedded_pack())
    assert k.pack.encode(pack).encode() == raw
    p.install_pricing(pack)
    assert state() == before


def test_installing_changes_every_price_and_the_embedded_set_comes_back(k):
    """Fails when a part of a pack is not used, or when the prices built into
    this version are lost once a pack was installed."""
    p = k.pricing
    embedded = k.pack.embedded_pack()
    claude_order = list(p.CLAUDE_MODEL_PRICING)
    identity = p.live_pricing_revision_identity()
    warm = p.live_codex_pricing_identity()
    assert p._resolve_model_pricing("claude-new-9", warn=True) is None

    doc = document(k, antigravity=AG_NEXT)
    cc, ag = doc["claudeCodex"], doc["antigravity"]
    cc["claudeModels"]["claude-new-9"] = CLAUDE_CARD
    cc["codexModels"]["gpt-9"] = CODEX_CARD
    cc["codexAliases"]["gpt-9-latest"] = "gpt-9"
    cc["claudeFastMultipliers"]["claude-new-9"] = 3.0
    cc["codexFastFallbackMultiplier"] = 2.25
    cc["cacheWrite1hMultiplier"] = 4.0
    ag["effortSuffixes"].append("-ultra")
    ag["models"]["gemini-new"] = [ag_card()]
    ag["verifiedRelationModels"].append("gemini-new")
    p.install_pricing(decode(k, doc))

    assert p.installed_revision() == (CC_NEXT, AG_NEXT)
    assert p._resolve_model_pricing("claude-new-9") == CLAUDE_CARD
    assert "claude-new-9" not in p._unknown_model_warnings
    assert p._resolve_codex_pricing("gpt-9-latest") == (CODEX_CARD, False)
    assert p._claude_fast_multiplier("claude-new-9") == 3.0
    assert p._codex_fast_multiplier("gpt-9") == 2.25
    assert p.live_pricing_revision_identity() != identity
    assert p.live_codex_pricing_identity() != warm
    # 1M input and nothing cached, then 1M one-hour cache writes at 4x input.
    usage = p.claude_usage_dict(cache_1h_tokens=1_000_000, speed=None,
                                cache_creation_tokens=1_000_000)
    assert p._calculate_entry_cost(
        "claude-new-9", usage, request_at="2026-12-30T00:00:00Z") == pytest.approx(12.0)
    price = p.price_antigravity_attempt(
        {**ATTEMPT, "model": "gemini-new-ultra",
         "timestamp_utc": "2026-12-30T00:00:00Z"})
    assert price.nano_usd == 250_000 * 1500 + 1_000 * 7500 + 4_000 * 75
    # The cutoff follows the pack's own date: that date plus 45 days.
    late = {**ATTEMPT, "model": "gemini-new",
            "timestamp_utc": f"{_day(AG_CUTOFF, -1)}T12:00Z"}
    assert p.price_antigravity_attempt(late).nano_usd
    late["timestamp_utc"] = f"{AG_CUTOFF}T00:00Z"
    assert p.price_antigravity_attempt(late).detail == "stale_table"

    assert k.pack.embedded_pack() == embedded
    p.install_pricing(k.pack.embedded_pack())
    assert p.live_pricing_revision_identity() == identity
    assert list(p.CLAUDE_MODEL_PRICING) == claude_order
    assert "gemini-new" not in k.report.ANTIGRAVITY_VERIFIED_RELATION_MODELS


# ── Refusals ──────────────────────────────────────────────────────────────

def _set(path, value):
    def change(doc):
        node = doc
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return change


def _drop(path):
    def change(doc):
        node = doc
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    return change


def _all(*changes):
    def change(doc):
        for one in changes:
            one(doc)
    return change


CC, AG = "claudeCodex", "antigravity"


def _ag_model(name, *cards):
    """A new Antigravity model that the pack also verifies."""
    def change(doc):
        doc["revision"][AG] = AG_NEXT
        doc[AG]["models"][name] = list(cards)
        doc[AG]["verifiedRelationModels"].append(name)
    return change


REJECTED = {
    "unknown key": _set(("extra",), 1),
    "missing key": _drop((CC, "codexAliases")),
    "unknown card key": _set((CC, "claudeModels", "claude-opus-5", "x"), 1e-6),
    "missing card key": _drop((CC, "codexModels", "gpt-5", "output_cost_per_token")),
    "boolean as a number": _set((CC, "claudeModels", "claude-opus-5",
                                 "input_cost_per_token"), True),
    "text as a number": _set((CC, "cacheWrite1hMultiplier"), "2"),
    "too deep": _set((CC, "claudeModels", "claude-opus-5", "x"),
                     [[[[[1]]]]]),
    "too many models": lambda doc: doc[CC]["claudeModels"].update(
        {f"claude-x-{n}": CLAUDE_CARD for n in range(1000)}),
    "model name": _set((CC, "claudeModels", "Claude New"), CLAUDE_CARD),
    "long text": _set(("driftAllowlist", 0, "reason"), "x" * 1001),
    "not a date": _set(("revision", CC), "2026-13-01"),
    "compact date": _set(("revision", CC), "20261231"),
    "future date": _set(("revision", CC), _day(TODAY.isoformat(), 3)),
    "negative rate": _set((CC, "codexModels", "gpt-5", "input_cost_per_token"), -1e-6),
    "rate above the bound": _set((CC, "claudeModels", "claude-opus-5",
                                  "output_cost_per_token"), 0.0101),
    "zero rate": _set((CC, "claudeModels", "claude-opus-5",
                       "cache_read_input_token_cost"), 0.0),
    "zero card of a new model": _set((CC, "codexModels", "gpt-9"),
                                     dict.fromkeys(CODEX_CARD, 0.0)),
    "multiplier of zero": _set((CC, "codexFastFallbackMultiplier"), 0),
    "multiplier above the bound": _set((CC, "claudeFastMultipliers",
                                        "claude-opus-5"), 100.5),
    "half a prompt-length tier": _set((CC, "claudeModels", "claude-opus-5",
                                       "output_cost_per_token_above_200k_tokens"), 1e-5),
    "alias without a card": _set((CC, "codexAliases", "gpt-9-latest"), "gpt-9"),
    "dropped Claude model": _drop((CC, "claudeModels", "claude-opus-5")),
    "dropped alias": _drop((CC, "codexAliases", "codex-auto-review")),
    "dropped Antigravity model": _all(
        _set(("revision", AG), AG_NEXT),
        _drop((AG, "models", "gemini-4-neon"))),
    "Antigravity rate above the bound": _ag_model("gemini-new", ag_card(output="10000.5")),
    "Antigravity rate with four decimals": _ag_model("gemini-new", ag_card(input="0.0751")),
    "Antigravity zero rate": _ag_model("gemini-new", ag_card(input="0")),
    "Antigravity rate as a number": _ag_model("gemini-new", ag_card(input=1.5)),
    "local time": _ag_model("gemini-new", ag_card(**{"from": "2026-12-29T12:00:00+02:00"})),
    "unverified Antigravity model": _all(
        _set(("revision", AG), AG_NEXT),
        _set((AG, "models", "gemini-new"), [ag_card()])),
    "overlapping cards": _ag_model("gemini-new", ag_card(), ag_card(
        **{"from": "2026-12-30T12:00:00Z"})),
    # Covers the running cutoff but not the pack's, which is a day later.
    "redirect target that ends before the pack's cutoff": _all(
        _ag_model("gemini-new", ag_card(
            until=f"{_day(AG_CUTOFF, -1)}T12:00:00Z")),
        _ag_model("gemini-new-id", ag_redirect("gemini-new"))),
    "five redirect steps": _all(
        _ag_model("gemini-r0", ag_card()),
        *(_ag_model(f"gemini-r{n}", ag_redirect(f"gemini-r{n - 1}"))
          for n in range(1, 6))),
    "redirect circle": _all(_ag_model("gemini-a", ag_redirect("gemini-b")),
                            _ag_model("gemini-b", ag_redirect("gemini-a"))),
}


@pytest.mark.parametrize("name", REJECTED)
def test_a_damaged_or_extreme_pack_is_refused_whole(k, name):
    """Fails when a broken pack reaches a user's costs."""
    doc = document(k)
    decode(k, doc)
    REJECTED[name](doc)
    with pytest.raises(k.pack.PackError) as err:
        decode(k, doc)
    assert err.value.outcome == "rejected" and err.value.detail


@pytest.mark.parametrize("raw", [
    b"", b"\xff\xfe", b"[]", b"{", b"[" * 200_000,
    b'{"format": 1, "format": 1}', b'{"format": NaN}',
    b'{"format": true}', b" " * (1024 * 1024 + 1)],
    ids=["empty", "not UTF-8", "a list", "cut off", "nested without end",
         "duplicate key", "not a number", "boolean format", "too large"])
def test_bytes_that_are_no_pack_are_refused(k, raw):
    """Fails when an error page or a cut-off download crashes the worker."""
    with pytest.raises(k.pack.PackError) as err:
        decode(k, raw)
    assert err.value.outcome == "rejected"


def test_an_infinite_rate_is_refused(k):
    """`1e999` is valid JSON and reads as infinity: every cost would be too."""
    raw = json.dumps(document(k)).replace('"cacheWrite1hMultiplier": 2.0',
                                          '"cacheWrite1hMultiplier": 1e999')
    with pytest.raises(k.pack.PackError):
        decode(k, raw.encode())


@pytest.mark.parametrize("change, version", [
    (_all(_set(("format",), 2), _set(("newPart",), {})), VERSION),
    (_set(("mechanism", "codexFallbackModel"), "gpt-9"), VERSION),
    (_set(("mechanism", "claudeWholeRequestTiers"), [100_000, 200_000, 400_000]), VERSION),
    (_set(("minCctallyVersion",), "1.129.0"), VERSION),
    (lambda doc: None, "1.128.2"),
    (lambda doc: None, None),
    (lambda doc: None, "unknown"),
], ids=["format", "fallback model", "tier sizes", "minimum version",
        "older cctally", "no version", "unreadable version"])
def test_a_pack_for_another_version_asks_for_an_upgrade(k, change, version):
    """Fails when an old version misprices with rules it does not have, or
    calls a good pack broken instead of naming the upgrade."""
    doc = document(k)
    change(doc)
    with pytest.raises(k.pack.PackError) as err:
        decode(k, doc, version=version)
    assert err.value.outcome == "needs_upgrade"
    with pytest.raises(k.pack.PackError) as err:
        k.pack.decode_stored(json.dumps(doc), running_version=version,
                             embedded=k.pack.embedded_pack())
    assert err.value.outcome == "needs_upgrade"


def test_dates_two_days_ahead_and_four_redirect_steps_are_accepted(k):
    """Fails when a bound refuses a correct pack, so new prices never come."""
    doc = document(k, claude_codex=_day(TODAY.isoformat(), 2))
    _ag_model("gemini-r0", ag_card())(doc)
    for n in range(1, 5):
        _ag_model(f"gemini-r{n}", ag_redirect(f"gemini-r{n - 1}"))(doc)
    k.pricing.install_pricing(decode(k, doc))
    assert k.pricing.price_antigravity_attempt(
        {**ATTEMPT, "model": "gemini-r4", "timestamp_utc": "2026-12-30T00:00Z"}).nano_usd


def test_a_pack_older_than_this_version_is_read_and_not_called_broken(k):
    """After an upgrade the published pack can be the older one and lack this
    version's newest model. That is no fault of the pack."""
    doc = document(k, claude_codex=_day(CC_DATE, -5))
    del doc[CC]["claudeModels"]["claude-opus-5-6"]
    pack = decode(k, doc)
    embedded = k.pack.embedded_pack()
    assert k.pack.compare(pack.revision, embedded.revision) == "older"
    assert k.pack.dropped_names(pack, embedded) == ["claude-opus-5-6"]
    assert k.pack.dropped_names(embedded, pack) == []


# ── Order ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("a, b, expected", [
    (("2026-12-29", "2026-12-28"), ("2026-12-29", "2026-12-28"), "equal"),
    (("2026-12-30", "2026-12-28"), ("2026-12-29", "2026-12-28"), "newer"),
    (("2026-12-29", "2026-12-30"), ("2026-12-29", "2026-12-28"), "newer"),
    (("2026-12-29", "2026-12-27"), ("2026-12-29", "2026-12-28"), "older"),
    (("2026-12-30", "2026-12-27"), ("2026-12-29", "2026-12-28"), "incomparable"),
])
def test_revision_order(k, a, b, expected):
    """Fails when an older set of prices replaces a newer one."""
    assert k.pack.compare(k.pack.Revision(*a), k.pack.Revision(*b)) == expected


def test_equal_dates_need_equal_prices(k):
    """Fails when one date can mean two prices, so two installs disagree
    about a cost and the stores cannot order their writes."""
    embedded = k.pack.embedded_pack()
    new = decode(k, document(k))
    k.pack.require_same_data_on_equal_dates(new, embedded)
    k.pack.require_same_data_on_equal_dates(
        dataclasses.replace(new, drift_allowlist=()), embedded)
    for changed in (
            dataclasses.replace(new, effort_suffixes=("-low",)),
            dataclasses.replace(new, revision=embedded.revision,
                                codex_fast_fallback=3.0)):
        with pytest.raises(k.pack.PackError) as err:
            k.pack.require_same_data_on_equal_dates(changed, embedded)
        assert err.value.outcome == "rejected"


def test_an_older_pack_with_a_free_model_stays_readable(k):
    """Fails when a model that was free gets a price in a new version: the
    stored older pack would count as damaged, and the costs of a running
    dashboard as unknown, until the next publication."""
    embedded = k.pack.embedded_pack()
    free = json.loads(k.pack.encode(embedded))
    free["revision"][CC] = _day(CC_DATE, -5)
    card = free[CC]["codexModels"]["gpt-5"]
    card.update(dict.fromkeys(card, 0))
    free["revision"][AG] = _day(AG_DATE, -5)
    free[AG]["models"]["gemini-helium"][0].update(
        input="0", output="0", cacheRead="0")
    pack = k.pack.decode_stored(
        json.dumps(free), running_version=VERSION, embedded=embedded)
    assert k.pack.compare(pack.revision, embedded.revision) == "older"
