"""The pricing pack: one published, complete set of model prices (#1185).

Pure layer, no I/O. The publisher encodes a pack from a commit's embedded
tables, and an installed cctally decodes it with the same validation before it
prices anything from it. `_cctally_pricing_pack` fetches, stores and selects;
`_lib_pricing.install_pricing` puts a decoded pack to use.

The rules are in the specification
(docs/superpowers/specs/2026-12-30-1185-pricing-pack-design.md, §4.2). A pack
is accepted or refused as a whole.

`_lib_pricing` is resolved per call, never bound at module scope, for the
reason `_lib_pricing_check` states.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
from decimal import Decimal
from typing import Any

import _lib_semver

FORMAT = 1
#: One constant per format: it does not move inside a format (§4.2).
MIN_CCTALLY_VERSION = "1.128.3"
MAX_BYTES = 1024 * 1024
MAX_DEPTH = 8
MAX_ITEMS = 1000
MAX_TEXT = 1000
MAX_DAYS_AHEAD = 2
MAX_RATE = 0.01               # USD per token, Claude and Codex
MAX_ANTIGRAVITY_RATE = 10_000  # USD per million tokens
MAX_MULTIPLIER = 100
#: `_lib_pricing._ag_resolve_card` follows this many redirects.
MAX_REDIRECT_STEPS = 4

_NAME = re.compile(r"[a-z0-9][a-z0-9._:@/-]{0,127}")
_SUFFIX = re.compile(r"-[a-z0-9][a-z0-9-]{0,30}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{6})?Z")
_DECIMAL = re.compile(r"(0|[1-9]\d{0,4})(\.\d{1,3})?")

_RATE_KEYS = (("input", "input"), ("output", "output"),
              ("cacheRead", "cache_read"), ("cacheWrite", "cache_write"))
_CODEX_RATE_FIELDS = frozenset(
    base + suffix
    for base in ("input_cost_per_token", "output_cost_per_token",
                 "cache_read_input_token_cost")
    for suffix in ("", "_above_272k_tokens"))


class PackError(ValueError):
    """A pack this process must not use. ``outcome`` is ``"rejected"`` for a
    faulty pack and ``"needs_upgrade"`` for one meant for another version."""

    def __init__(self, detail: str, outcome: str = "rejected"):
        super().__init__(detail)
        self.outcome = outcome
        self.detail = detail


@dataclasses.dataclass(frozen=True)
class Revision:
    """The sync dates of a set of prices, as ISO dates."""

    claude_codex: str
    antigravity: str


@dataclasses.dataclass(frozen=True)
class PricingPack:
    """One complete set of prices, in the types `_lib_pricing` holds."""

    revision: Revision
    claude: dict
    codex: dict
    codex_aliases: dict
    claude_fast: dict
    codex_fast: dict
    codex_fast_fallback: float
    cache_write_1h_multiplier: float
    antigravity: dict
    antigravity_ambiguity: dict
    effort_suffixes: tuple
    verified_relation_models: tuple
    drift_allowlist: tuple

    @property
    def claude_codex_date(self) -> str:
        return self.revision.claude_codex

    @property
    def antigravity_date(self) -> str:
        return self.revision.antigravity


def _pricing():
    import _lib_pricing
    return _lib_pricing


def embedded_pack() -> PricingPack:
    """The prices built into this version."""
    values = _pricing().embedded_pricing()
    return PricingPack(
        revision=Revision(values.pop("claude_codex_date"),
                          values.pop("antigravity_date")), **values)


def compare(a: Revision, b: Revision) -> str:
    """``a`` against ``b``: ``"newer"``, ``"equal"``, ``"older"``, or
    ``"incomparable"`` when each is later in one component."""
    later = a.claude_codex > b.claude_codex or a.antigravity > b.antigravity
    earlier = a.claude_codex < b.claude_codex or a.antigravity < b.antigravity
    if later and earlier:
        return "incomparable"
    return "newer" if later else "older" if earlier else "equal"


# ── Encoding ──────────────────────────────────────────────────────────────

def _mechanism() -> dict:
    """What the code, not the data, decides. A pack repeats it so that a
    reader with other rules refuses instead of mispricing."""
    p = _pricing()
    return {
        "claudeTierThreshold": p.TIERED_THRESHOLD,
        "codexTierThreshold": p.CODEX_TIERED_THRESHOLD,
        "codexFallbackModel": p.CODEX_LEGACY_FALLBACK_MODEL,
        "claudeWholeRequestTiers": sorted(p.CLAUDE_WHOLE_REQUEST_TIERS),
    }


def _time_text(value: "dt.datetime | None") -> "str | None":
    return None if value is None else (
        value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"))


def _rates_document(card) -> dict:
    return {key: None if getattr(card, field) is None else str(getattr(card, field))
            for key, field in _RATE_KEYS}


def _card_document(card) -> dict:
    out = {"from": _time_text(card.effective_from),
           "until": _time_text(card.effective_until), "source": card.source}
    if card.redirect is not None:
        return {**out, "redirect": card.redirect}
    return {**out, **_rates_document(card), "tierThreshold": card.tier_threshold,
            "tier": None if card.tier is None else _rates_document(card.tier)}


def _claude_codex_document(pack: PricingPack) -> dict:
    return {
        "claudeModels": pack.claude,
        "codexModels": pack.codex,
        "codexAliases": pack.codex_aliases,
        "claudeFastMultipliers": pack.claude_fast,
        "codexFastMultipliers": pack.codex_fast,
        "codexFastFallbackMultiplier": pack.codex_fast_fallback,
        "cacheWrite1hMultiplier": pack.cache_write_1h_multiplier,
    }


def _antigravity_document(pack: PricingPack) -> dict:
    return {
        "models": {model: [_card_document(card) for card in cards]
                   for model, cards in pack.antigravity.items()},
        "ambiguity": {
            model: [{"from": _time_text(start), "until": _time_text(until),
                     "detail": detail} for start, until, detail in windows]
            for model, windows in pack.antigravity_ambiguity.items()},
        "effortSuffixes": list(pack.effort_suffixes),
        "verifiedRelationModels": list(pack.verified_relation_models),
    }


def encode(pack: PricingPack) -> str:
    """The published text of ``pack``: equal packs give equal bytes."""
    return json.dumps({
        "format": FORMAT,
        "minCctallyVersion": MIN_CCTALLY_VERSION,
        "revision": {"claudeCodex": pack.revision.claude_codex,
                     "antigravity": pack.revision.antigravity},
        "mechanism": _mechanism(),
        "claudeCodex": _claude_codex_document(pack),
        "antigravity": _antigravity_document(pack),
        "driftAllowlist": list(pack.drift_allowlist),
    }, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


# ── Decoding ──────────────────────────────────────────────────────────────

def _parse(raw) -> Any:
    def unique(pairs):
        out = dict(pairs)
        if len(out) != len(pairs):
            raise PackError("the pack repeats a key")
        return out

    def constant(name):
        raise PackError(f"the pack holds {name}, which is not a number")

    if len(raw) > MAX_BYTES:
        raise PackError("the pack is larger than 1 MiB")
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        value = json.loads(text, object_pairs_hook=unique, parse_constant=constant)
    except PackError:
        raise
    except (ValueError, RecursionError):
        raise PackError("the pack is not readable JSON") from None
    level = [value]
    for _ in range(MAX_DEPTH):
        level = [child for node in level if isinstance(node, (dict, list))
                 for child in (node.values() if isinstance(node, dict) else node)]
    if any(isinstance(node, (dict, list)) for node in level):
        raise PackError(f"the pack is nested deeper than {MAX_DEPTH} levels")
    return value


def _object(value, keys, where) -> dict:
    if not isinstance(value, dict):
        raise PackError(f"{where} is not an object")
    if set(value) != set(keys):
        odd = sorted(set(value) ^ set(keys))[0]
        raise PackError(f"{where} has an unknown or missing key: {odd[:MAX_TEXT]}")
    return value


def _text(value, where) -> str:
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise PackError(f"{where} is not a text of at most {MAX_TEXT} characters")
    return value


def _match(pattern, value, where) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise PackError(f"{where} is not valid: {str(value)[:80]!r}")
    return value


def _table(value, where) -> dict:
    if not isinstance(value, dict) or len(value) > MAX_ITEMS:
        raise PackError(f"{where} is not a table of at most {MAX_ITEMS} models")
    for name in value:
        _match(_NAME, name, f"a model name in {where}")
    return value


def _list(value, where) -> list:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise PackError(f"{where} is not a list of at most {MAX_ITEMS} items")
    return value


def _number(value, where, *, high, zero) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 <= value <= high
            or (value == 0 and not zero)):
        raise PackError(f"{where} is not a number in range: {str(value)[:80]}")
    return value


def _date(value, where) -> str:
    _match(_DATE, value, where)
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        raise PackError(f"{where} is not a date: {value}") from None
    return value


def _time(value, where) -> dt.datetime:
    _match(_TIME, value, where)
    try:
        return _pricing()._ag_utc(value)
    except ValueError:
        raise PackError(f"{where} is not a time: {value}") from None


def _version_key(text) -> "tuple | None":
    try:
        return _lib_semver._release_semver_sort_key(
            _lib_semver._release_parse_semver(text))
    except (TypeError, ValueError):
        return None


def _check_usable(doc, running_version) -> None:
    """Refuse a pack for another version before its schema is judged: a later
    format may hold keys this reader has never seen."""
    if not isinstance(doc, dict):
        raise PackError("the pack is not an object")
    fmt = doc.get("format")
    if isinstance(fmt, bool) or not isinstance(fmt, int):
        raise PackError("the pack names no format")
    if fmt != FORMAT:
        raise PackError(f"the pack has format {fmt}", "needs_upgrade")
    needed = _version_key(doc.get("minCctallyVersion"))
    if needed is None:
        raise PackError("the pack names no minimum cctally version")
    running = _version_key(running_version)
    if running is None:
        raise PackError("the version of this cctally is unknown", "needs_upgrade")
    if running < needed:
        raise PackError("the pack needs cctally "
                        f"{doc['minCctallyVersion']} or later", "needs_upgrade")
    if doc.get("mechanism") != _mechanism():
        if not isinstance(doc.get("mechanism"), dict):
            raise PackError("the pack names no pricing rules")
        raise PackError("the pack uses pricing rules this cctally does not have",
                        "needs_upgrade")


def _cards(value, where, allowed, extra, all_zero) -> dict:
    """Claude or Codex cards; ``extra`` checks a key that is not a rate."""
    for model, card in _table(value, where).items():
        if not isinstance(card, dict):
            raise PackError(f"{where}: {model} is not a card")
        for key, item in card.items():
            if key in allowed:
                _number(item, f"{model} {key}", high=MAX_RATE,
                        zero=model in all_zero)
            elif key in extra:
                extra[key](item, f"{model} {key}")
            else:
                raise PackError(f"{model} has an unknown price field: {key[:80]}")
    return value


def _multipliers(value, where) -> dict:
    for model, item in _table(value, where).items():
        _number(item, f"{where}: {model}", high=MAX_MULTIPLIER, zero=False)
    return value


def _antigravity_rates(value, where, zero) -> dict:
    out = {}
    for key, field in _RATE_KEYS:
        item = value[key]
        if item is None and key == "cacheWrite":
            out[field] = None
            continue
        rate = Decimal(_match(_DECIMAL, item, f"{where} {key}"))
        _number(float(rate), f"{where} {key}", high=MAX_ANTIGRAVITY_RATE, zero=zero)
        out[field] = rate
    return out


_AG_COMMON = ("from", "until", "source")
_AG_RATES = tuple(key for key, _field in _RATE_KEYS)


def _antigravity_card(value, where, zero):
    p = _pricing()
    redirect = isinstance(value, dict) and "redirect" in value
    _object(value, _AG_COMMON + (("redirect",) if redirect
                                 else _AG_RATES + ("tierThreshold", "tier")), where)
    common = dict(
        effective_from=_time(value["from"], f"{where} from"),
        effective_until=(None if value["until"] is None
                         else _time(value["until"], f"{where} until")),
        source=_text(value["source"], f"{where} source"))
    empty = dict.fromkeys(("tier_threshold", "tier", "redirect"))
    if redirect:
        return p.AntigravityCard(
            **common, **dict.fromkeys(field for _key, field in _RATE_KEYS),
            **{**empty, "redirect": _match(_NAME, value["redirect"],
                                           f"{where} redirect")})
    threshold, tier = value["tierThreshold"], value["tier"]
    if threshold is not None:
        _number(threshold, f"{where} tierThreshold", high=10 ** 9, zero=False)
        if not isinstance(threshold, int):
            raise PackError(f"{where} tierThreshold is not a whole number")
    if tier is not None:
        _object(tier, _AG_RATES, f"{where} tier")
        tier = p.AntigravityCard(
            **common, **_antigravity_rates(tier, f"{where} tier", zero), **empty)
    return p.AntigravityCard(
        **common, **_antigravity_rates(value, where, zero),
        **{**empty, "tier_threshold": threshold, "tier": tier})


def _redirect_steps(model, start, until, cards, depth=0) -> int:
    """The most redirects any call to ``model`` in [start, until) follows.
    Stops one past the limit, so a circle ends too."""
    most = depth
    if depth > MAX_REDIRECT_STEPS:
        return depth
    for card in cards.get(model, ()):
        if card.redirect is None:
            continue
        low = max(start, card.effective_from)
        high = until if card.effective_until is None else (
            card.effective_until if until is None
            else min(until, card.effective_until))
        if high is None or low < high:
            most = max(most, _redirect_steps(card.redirect, low, high, cards,
                                             depth + 1))
    return most


def _allowlist_entry(value, index) -> dict:
    where = f"drift allowlist entry {index}"
    if not isinstance(value, dict):
        raise PackError(f"{where} is not an object")
    _object(value, {"model", "reason"} | (set(value) & {"field", "expires"}), where)
    _match(_NAME, value["model"], f"{where} model")
    _text(value["reason"], f"{where} reason")
    if "field" in value:
        _text(value["field"], f"{where} field")
    if "expires" in value:
        _date(value["expires"], f"{where} expires")
    return value


def _all_zero_models(pack: PricingPack) -> "tuple[set, set]":
    """``(Claude and Codex, Antigravity)`` models whose card is wholly zero:
    the only ones that may stay free."""
    p = _pricing()
    token = {model for table in (pack.claude, pack.codex)
             for model, card in table.items()
             if not any(value for key, value in card.items() if "cost" in key)}
    antigravity = {
        model for model, cards in pack.antigravity.items()
        if any(card.redirect is None for card in cards)
        and not any(getattr(card, field) for card in cards
                    if isinstance(card, p.AntigravityCard)
                    for _key, field in _RATE_KEYS)}
    return token, antigravity


def _whole_request_threshold(value, where):
    if isinstance(value, bool) or not isinstance(value, int):
        raise PackError(f"{where} is not a whole number")


def _decode(raw, *, running_version, embedded: PricingPack,
            today: "dt.date | None") -> PricingPack:
    p = _pricing()
    doc = _parse(raw)
    _check_usable(doc, running_version)
    _object(doc, ("format", "minCctallyVersion", "revision", "mechanism",
                  "claudeCodex", "antigravity", "driftAllowlist"), "the pack")
    dates = _object(doc["revision"], ("claudeCodex", "antigravity"), "revision")
    revision = Revision(_date(dates["claudeCodex"], "the Claude and Codex date"),
                        _date(dates["antigravity"], "the Antigravity date"))
    if today is not None:
        last = (today + dt.timedelta(days=MAX_DAYS_AHEAD)).isoformat()
        if max(revision.claude_codex, revision.antigravity) > last:
            raise PackError("the pack is dated more than two days ahead")
    # Only a pack that would replace the embedded prices has to cover them and
    # keep them from becoming free. An older one, published before this version,
    # may lack its newest model or hold a model from its free days.
    newer = compare(revision, embedded.revision) == "newer"
    token_zero, ag_zero = _all_zero_models(embedded)

    cc = _object(doc["claudeCodex"], (
        "claudeModels", "codexModels", "codexAliases", "claudeFastMultipliers",
        "codexFastMultipliers", "codexFastFallbackMultiplier",
        "cacheWrite1hMultiplier"), "claudeCodex")
    if not newer:
        token_zero = {*_table(cc["claudeModels"], "claudeModels"),
                      *_table(cc["codexModels"], "codexModels")}
    claude = _cards(
        cc["claudeModels"], "claudeModels",
        p.CLAUDE_FLAT_CARD_FIELDS | p._CLAUDE_PREMIUM_RATE_FIELDS,
        {p.CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY: _whole_request_threshold,
         p.CLAUDE_WHOLE_REQUEST_ENDS_KEY: _text}, token_zero)
    codex = _cards(cc["codexModels"], "codexModels", _CODEX_RATE_FIELDS, {},
                   token_zero)
    import _lib_pricing_check
    problems = _lib_pricing_check.check_table_shapes(claude, codex, token_zero)
    if problems:
        raise PackError(problems[0])
    aliases = _table(cc["codexAliases"], "codexAliases")
    for name, target in aliases.items():
        if not isinstance(target, str) or target not in codex:
            raise PackError(f"the alias {name} points at a model without a price")

    ag = _object(doc["antigravity"], (
        "models", "ambiguity", "effortSuffixes", "verifiedRelationModels"),
        "antigravity")
    cards = {
        model: tuple(_antigravity_card(card, model,
                                       not newer or model in ag_zero)
                     for card in _list(items, model))
        for model, items in _table(ag["models"], "Antigravity models").items()}
    ambiguity = {}
    for model, windows in _table(ag["ambiguity"], "Antigravity ambiguity").items():
        spans = []
        for item in _list(windows, model):
            _object(item, ("from", "until", "detail"), f"{model} ambiguity")
            spans.append((_time(item["from"], f"{model} from"),
                          _time(item["until"], f"{model} until"),
                          _text(item["detail"], f"{model} detail")))
        ambiguity[model] = tuple(spans)
    suffixes = tuple(_match(_SUFFIX, item, "an effort suffix")
                     for item in _list(ag["effortSuffixes"], "effortSuffixes"))
    verified = tuple(_match(_NAME, item, "a verified model") for item in
                     _list(ag["verifiedRelationModels"], "verifiedRelationModels"))
    findings = p.check_antigravity_table_shapes(
        cards, ambiguity, frozenset(verified),
        p.antigravity_open_card_cutoff(revision.antigravity))
    if findings:
        raise PackError(f"{findings[0].model}: {findings[0].problem}")
    for model, items in cards.items():
        if not items:
            raise PackError(f"{model} has no card")
        if _redirect_steps(model, items[0].effective_from, None,
                           cards) > MAX_REDIRECT_STEPS:
            raise PackError(f"{model} needs more than {MAX_REDIRECT_STEPS} redirects")

    pack = PricingPack(
        revision=revision, claude=claude, codex=codex, codex_aliases=aliases,
        claude_fast=_multipliers(cc["claudeFastMultipliers"], "claudeFastMultipliers"),
        codex_fast=_multipliers(cc["codexFastMultipliers"], "codexFastMultipliers"),
        codex_fast_fallback=_number(
            cc["codexFastFallbackMultiplier"], "codexFastFallbackMultiplier",
            high=MAX_MULTIPLIER, zero=False),
        cache_write_1h_multiplier=_number(
            cc["cacheWrite1hMultiplier"], "cacheWrite1hMultiplier",
            high=MAX_MULTIPLIER, zero=False),
        antigravity=cards, antigravity_ambiguity=ambiguity,
        effort_suffixes=suffixes, verified_relation_models=verified,
        drift_allowlist=tuple(
            _allowlist_entry(item, index) for index, item in
            enumerate(_list(doc["driftAllowlist"], "driftAllowlist"))))
    if newer:
        gone = dropped_names(pack, embedded)
        if gone:
            raise PackError(f"the pack has no price for {gone[0]}")
    return pack


def decode(raw: bytes, *, running_version: "str | None", embedded: PricingPack,
           today: dt.date) -> PricingPack:
    """Validate a published pack in full, or raise `PackError`."""
    return _decode(raw, running_version=running_version, embedded=embedded,
                   today=today)


def decode_stored(payload: str, *, running_version: "str | None",
                  embedded: PricingPack) -> PricingPack:
    """Validate the stored copy of a pack that `decode` once accepted. The
    clock is not asked again: a date does not become wrong with time."""
    return _decode(payload, running_version=running_version, embedded=embedded,
                   today=None)


# ── Relations between two packs ───────────────────────────────────────────

def require_same_data_on_equal_dates(new: PricingPack, other: PricingPack) -> None:
    """One date must never name two sets of prices: the stores order their
    writes by date. The drift allowlist prices nothing and is left out."""
    for name, date, document in (
            ("Claude and Codex", "claude_codex", _claude_codex_document),
            ("Antigravity", "antigravity", _antigravity_document)):
        if getattr(new.revision, date) != getattr(other.revision, date):
            continue
        if (json.dumps(document(new), sort_keys=True)
                != json.dumps(document(other), sort_keys=True)):
            raise PackError(f"the {name} prices differ without a later date")


def dropped_names(new: PricingPack, old: PricingPack) -> "list[str]":
    """Models and aliases that ``old`` prices and ``new`` does not."""
    return sorted(
        (set(old.claude) - set(new.claude))
        | ((set(old.codex) | set(old.codex_aliases))
           - set(new.codex) - set(new.codex_aliases))
        | (set(old.antigravity) - set(new.antigravity)))
