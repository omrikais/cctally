"""Durable evidence for cost facts whose model lacked a direct rate card."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math


def _pricing():
    """The pricing kernel the cost engine prices with, resolved per call.

    A module-top binding pins whichever `_lib_pricing` object existed when this
    module first loaded. A test loader that replaces that entry would then
    leave this evidence describing a different rate table from the one the
    cost it annotates was computed with.
    """
    import _lib_pricing
    return _lib_pricing


def codex_cost_with_provenance(entries, *, end, speed):
    """Price one retained Codex population and fingerprint its exact inputs."""
    _lib_pricing = _pricing()
    total = 0.0
    fallback_cost = 0.0
    model_costs = {}
    source = []
    fallback = set()
    for entry in entries:
        if entry.timestamp >= end:  # budgets use a half-open period
            continue
        item = [
            entry.timestamp.isoformat(), entry.source_path, entry.session_id,
            entry.model, entry.input_tokens, entry.cached_input_tokens,
            entry.output_tokens, entry.reasoning_output_tokens,
        ]
        service_tier = getattr(entry, "service_tier", None)
        if speed == "auto":
            # A comparable sentinel keeps otherwise identical rows sortable.
            item.append(service_tier or "")
        source.append(item)
        used_fallback = (
            entry.input_tokens or entry.output_tokens
        ) and _lib_pricing._is_codex_fallback(entry.model)
        if used_fallback:
            fallback.add(entry.model)
        cost = _lib_pricing._calculate_codex_entry_cost(
            entry.model, entry.input_tokens, entry.cached_input_tokens,
            entry.output_tokens, entry.reasoning_output_tokens,
            speed=_lib_pricing.codex_entry_speed(speed, service_tier),
        )
        total += cost
        model_costs[entry.model] = model_costs.get(entry.model, 0.0) + cost
        if used_fallback:
            fallback_cost += cost
    encoded = json.dumps(
        sorted(source), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    evidence = {
        "version": 2 if speed == "auto" else 1,
        "pricingDate": _lib_pricing.current_pricing_snapshot().snapshot_date,
        "fallbackModels": sorted(fallback),
        "sourceHash": "sha256:" + hashlib.sha256(encoded).hexdigest(),
        "entryCount": len(source),
        "speed": speed,
        "directCostUsd": total - fallback_cost,
        "modelCostsUsd": model_costs,
    }
    return total, evidence


# ---------------------------------------------------------------------------
# Historical Claude five-hour closes (#869)
# ---------------------------------------------------------------------------

#: The ``basis`` of a close whose missing card was proven AFTER it closed, from
#: its retained entries, rather than recorded while its cost was computed. The
#: marker freezes the corrected close against every later card revision.
HISTORICAL_CLOSE_BASIS = "historical-zero-cost-inference"

#: The ``basis`` of a close corrected from the missing-card state its own cost
#: computation recorded. Without it the corrected marker is indistinguishable
#: from a close that was priced all along, and the plan could not freeze the
#: corrected close's five-hour milestones with it.
RECORDED_CLOSE_CORRECTION_BASIS = "computation-time-missing-card"

_BLOCK_TOKEN_KEYS = (
    "input_tokens", "output_tokens", "cache_create_tokens", "cache_read_tokens",
)
_CLAUDE_BASE_RATES = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_creation_input_token_cost",
    "cache_read_input_token_cost",
)


def _positive_rate(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _zero_amount(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == 0
    )


def claude_card_rate_violations(snapshot) -> list:
    """Every ``(model, rate)`` a zero-cost inference would silently rely on.

    A closed amount of exactly $0 proves a missing card only while no Claude
    card prices a used token class at zero. Base rates, the derived 1-hour
    cache-write rate and any Fast multiplier must all be positive; an empty
    list is that invariant. A whole-request (prompt-length) declaration must
    also be complete, positive and well formed (#929, #930).
    """
    _lib_pricing = _pricing()
    out = []
    multiplier = snapshot.cache_write_1h_multiplier
    fast = snapshot.fast_multipliers.get("claude") or {}
    for model, card in sorted(snapshot.claude_pricing.items()):
        for field in _CLAUDE_BASE_RATES:
            if not _positive_rate(card.get(field)):
                out.append((model, field))
        if not (_positive_rate(multiplier)
                and _positive_rate(card.get("input_cost_per_token"))):
            out.append((model, "cache_write_1h"))
        if _lib_pricing._is_whole_request_card(card):
            out.extend(_whole_request_violations(
                _lib_pricing, model, card, multiplier))
        stripped = _lib_pricing._strip_anthropic_model_prefix(model)
        if stripped in fast and not _positive_rate(fast[stripped]):
            out.append((model, "fast_multiplier"))
    return out


def _whole_request_violations(_lib_pricing, model, card, multiplier) -> list:
    """The whole-request (prompt-length) tier's share of the invariant (#929).

    Every premium rate of the declared tier must be present and positive, the
    marker must name a tier, the card must not mix in another tier's rates, the
    derived premium 1-hour write rate (premium input x multiplier) must be
    positive, the card must carry no unrecognised `_above_` field, and the
    tier's end, when it has one, must be readable (#1231). The selector and
    `check_table_shapes` refuse the same cards.
    """
    out = []
    tier = _lib_pricing._declared_whole_request_tier(card)
    suffix, fields = (_lib_pricing.CLAUDE_WHOLE_REQUEST_TIERS[tier]
                      if tier is not None else (None, ()))
    for _base, premium in fields:
        if not _positive_rate(card.get(premium)):
            out.append((model, premium))
    if _lib_pricing._whole_request_marker_tier(card) is None:
        out.append((model, _lib_pricing.CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY))
    if _lib_pricing._mixed_whole_request_fields(card, tier):
        out.append((model, "whole_request_mixed_tiers"))
    if tier is not None and not (
            _positive_rate(multiplier)
            and _positive_rate(card.get(f"input_cost_per_token{suffix}"))):
        out.append((model, f"cache_write_1h{suffix}"))
    for field in _lib_pricing._unrecognised_whole_request_fields(card):
        out.append((model, field))
    if _lib_pricing._whole_request_end_problem(card, tier):
        out.append((model, _lib_pricing.CLAUDE_WHOLE_REQUEST_ENDS_KEY))
    return out


def claude_entry_rates_positive(card, entry, snapshot) -> bool:
    """True iff every rate that prices one of ``entry``'s tokens is positive.

    Mirrors `_lib_pricing._calculate_entry_cost` term by term: the card is
    first resolved to the one the entry's prompt, time and speed select (#929,
    #930, #1231), then each used token class is priced at that card's rate, and
    a known 1-hour cache-write split prices its share at the derived
    input-times-multiplier rate.
    """
    if card is None:
        return False
    _lib_pricing = _pricing()
    flat = int(entry.cache_creation_tokens or 0)
    # A malformed declaration prices nothing reliably: refuse it, for a short
    # entry too.
    try:
        card = _lib_pricing._select_claude_request_card(
            card,
            input_tokens=int(entry.input_tokens or 0),
            cache_creation_tokens=flat,
            cache_read_tokens=int(entry.cache_read_tokens or 0),
            request_at=entry.timestamp,
            speed=getattr(entry, "speed", None),
        )
    except ValueError:
        return False

    used = []
    if int(entry.input_tokens or 0) > 0:
        used.append(card.get("input_cost_per_token"))
    if int(entry.output_tokens or 0) > 0:
        used.append(card.get("output_cost_per_token"))
    if int(entry.cache_read_tokens or 0) > 0:
        used.append(card.get("cache_read_input_token_cost"))
    if flat > 0:
        raw_1h = getattr(entry, "cache_1h_tokens", None)
        hour = 0 if raw_1h is None else max(0, min(int(raw_1h), flat))
        if hour:
            used += (snapshot.cache_write_1h_multiplier,
                     card.get("input_cost_per_token"))
        if flat - hour:
            used.append(card.get("cache_creation_input_token_cost"))
    if getattr(entry, "speed", None) == "fast":
        used.append((snapshot.fast_multipliers.get("claude") or {}).get(
            _lib_pricing._strip_anthropic_model_prefix(entry.model), 1.0))
    return all(_positive_rate(rate) for rate in used)


def historical_close_marker(close_payload, owned_entries, *, unattributed):
    """The correction marker for an unmarked zero-cost close, or None.

    The close must carry no computation-time marker, total exactly $0, and have
    every positive-token model child at exactly $0; one priced model makes the
    whole close unprovable, because its project children have no model axis.
    ``owned_entries`` are the retained entries the current ownership rule
    assigns to this close. Each one must belong to the close's account, a
    positive-token model's entries must carry no provider cost, and today's
    card for that model must price every token class the entry used at a
    positive rate. The caller still compares the replayed child populations.
    """
    if (
        close_payload.get("_pricing")
        or close_payload.get("pricing_provenance_json") is not None
        or close_payload.get("is_closed") != 1
        or not _zero_amount(close_payload.get("total_cost_usd"))
        or owned_entries is None
    ):
        return None
    inferred = set()
    for child in close_payload.get("_models") or []:
        if any(int(child.get(key) or 0) > 0 for key in _BLOCK_TOKEN_KEYS):
            model = child.get("model")
            if not isinstance(model, str) or not model:
                return None
            if not _zero_amount(child.get("cost_usd")):
                return None
            inferred.add(model)
    if not inferred or any(
        not _zero_amount(child.get("cost_usd"))
        for child in close_payload.get("_projects") or []
    ):
        return None
    account = close_payload.get("account_key") or unattributed
    _lib_pricing = _pricing()
    snapshot = _lib_pricing.current_pricing_snapshot()
    source = []
    priced_models = set()
    for entry in owned_entries:
        offset = getattr(entry, "source_line_offset", None)
        if (getattr(entry, "source_account_key", None) or unattributed) != account:
            return None
        if offset is None:
            return None
        positive = any((
            entry.input_tokens, entry.output_tokens,
            entry.cache_creation_tokens, entry.cache_read_tokens,
        ))
        if entry.model in inferred:
            if entry.cost_usd is not None:
                return None
            if positive and not claude_entry_rates_positive(
                _lib_pricing._resolve_model_pricing(entry.model, warn=False),
                entry, snapshot,
            ):
                return None
            if positive:
                priced_models.add(entry.model)
        elif positive:
            return None
        source.append([
            entry.timestamp.astimezone(dt.timezone.utc).isoformat(),
            entry.source_path, int(offset), entry.model,
            int(entry.input_tokens or 0), int(entry.output_tokens or 0),
            int(entry.cache_creation_tokens or 0),
            getattr(entry, "cache_1h_tokens", None),
            int(entry.cache_read_tokens or 0),
            getattr(entry, "speed", None),
        ])
    if priced_models != inferred:
        return None
    encoded = json.dumps(
        sorted(source, key=lambda item: json.dumps(item)),
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return {
        "version": 1,
        "basis": HISTORICAL_CLOSE_BASIS,
        "inferredModels": sorted(inferred),
        "pricingDate": snapshot.snapshot_date,
        "sourceHash": "sha256:" + hashlib.sha256(encoded).hexdigest(),
        "entryCount": len(source),
        "unpricedModels": [],
    }
