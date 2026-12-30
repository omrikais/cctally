"""Model pricing tables and cost-computation primitives.

Pure-fn layer (no I/O at import time): holds the embedded Anthropic
(`CLAUDE_MODEL_PRICING`) and OpenAI Codex (`CODEX_MODEL_PRICING`) pricing
snapshots plus the helpers that consume them — model-name normalization,
chip palette, per-entry cost calculation for both providers.

`bin/cctally` re-exports every symbol below so internal call sites resolve
unchanged. Tests reach into this layer via the re-exported names on the
`cctally` module; no direct import of `_lib_pricing` is expected from tests.

A private `_eprint` duplicates `bin/cctally:eprint` (two-line stderr helper)
so this pure layer carries zero back-imports per the split design's
Section 5.3 contract.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md
"""
from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import datetime as dt
import math
import re
import sys
from typing import Any


def _eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)


# The band edge of the compatibility cache-creation form (`_cache_create_cost`)
# and an input of the pricing identities below. It selects no rate (#930): a
# card's long-context tier is its whole-request declaration.
TIERED_THRESHOLD = 200_000

# #929 / #930: some Claude cards are priced by prompt length. A card that
# declares `whole_request_prompt_threshold_tokens` selects ONE card per request
# from its prompt (input + flat cache creation + cache read): over the
# threshold every class of that request, output included, bills at the premium
# rates. The threshold names the one field suffix that carries those rates, and
# the card must hold all four of them and no field of the other tier. A flat
# card holds only the four base rates.
CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY = "whole_request_prompt_threshold_tokens"
# #1231: a tier the vendor has ended also declares when, as ISO text with an
# offset. Only a request made strictly before that instant can bill at the
# premium rates; a card without this field has a tier that still applies.
CLAUDE_WHOLE_REQUEST_ENDS_KEY = "whole_request_premium_ends_at"
# The end of the 200K premium of Claude Opus 4.6 and Sonnet 4.6. Anthropic's
# announcement gives the date 13 March 2026 and no time of day. This is the
# earliest time the announcement is known to have been public, and the operator
# chose it as the cutover (#1231, comment 8176181532). LIMITATION: a request
# sent between 04:52Z and 17:19Z that day could be priced wrongly, because the
# change may have applied earlier.
CLAUDE_46_LONG_CONTEXT_PREMIUM_ENDS_AT = "2026-03-13T17:19:01Z"
_CLAUDE_BASE_RATE_FIELDS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_creation_input_token_cost",
    "cache_read_input_token_cost",
)
CLAUDE_FLAT_CARD_FIELDS = frozenset(_CLAUDE_BASE_RATE_FIELDS)
# threshold -> (field suffix, ((base field, premium field), ...))
CLAUDE_WHOLE_REQUEST_TIERS: dict[int, tuple[str, tuple[tuple[str, str], ...]]] = {
    threshold: (suffix, tuple(
        (base, base + suffix) for base in _CLAUDE_BASE_RATE_FIELDS))
    for threshold, suffix in (
        (100_000, "_above_100k_tokens"),    # Claude Haiku 5.5
        # Claude Sonnet 4 and 4.5; Opus 4.6 and Sonnet 4.6 until March 2026
        (200_000, "_above_200k_tokens"),
    )
}
_CLAUDE_TIER_FIELD_MARK = "_above_"
_CLAUDE_PREMIUM_RATE_FIELDS = frozenset(
    premium for _suffix, fields in CLAUDE_WHOLE_REQUEST_TIERS.values()
    for _base, premium in fields)
# The tier whose cards price cache creation with the direct form at their BASE
# rates too; see `_calculate_entry_cost`.
_CLAUDE_DIRECT_BASE_CREATION_THRESHOLD = 100_000


def _chip_for_model(name: str) -> str:
    """Bucket a canonical model id into a small chip palette.

    Returns one of 'opus' | 'sonnet' | 'haiku' | 'fable' | 'other'. Used by the
    dashboard's Weekly / Monthly panels and modals so per-model
    coloring stays consistent across the UI. #244 — `fable` is a dedicated
    family (Fable is a current first-class model); it must NOT fall through to
    the neutral 'other' bucket, mirroring the frontend `modelChipClass`.
    """
    n = (name or "").lower()
    if "opus" in n:
        return "opus"
    if "sonnet" in n:
        return "sonnet"
    if "haiku" in n:
        return "haiku"
    if "fable" in n:
        return "fable"
    return "other"


# Date of the latest pricing sync of the embedded tables below. Bump whenever
# CLAUDE_MODEL_PRICING / CODEX_MODEL_PRICING is synced. A targeted sync
# re-verifies only the cards it names (each table's header log says which);
# it does not re-verify every card. Read by `pricing-check` + the release
# pre-flight staleness nudge.
#
# CONTRACT (#705): a pricing revision must always ADVANCE this date. A second
# revision within one UTC day therefore takes the NEXT day's date rather than
# repeating one. The reason is the ordered-write guard in
# `_cctally_cache._pricing_write_authorized`, which compares this value to the
# fingerprint a store recorded and refuses a write from an older process. That
# comparison is day-granular by construction, so two revisions sharing a date
# compare equal and the older process is authorized to write.
#
PRICING_SNAPSHOT_DATE = "2026-12-29"
PRICING_STALENESS_DAYS = 60  # release pre-flight WARNs past this age


def parse_pricing_fingerprint(value):
    """Parse a recorded pricing fingerprint into a ``datetime.date``, or return
    None when it cannot be ordered against PRICING_SNAPSHOT_DATE (#705).

    THE single parse of that contract. It has two callers that must never
    disagree: `_cctally_cache._pricing_write_authorized`, which refuses a write
    it cannot order, and `_lib_doctor._check_pricing_conversation_rollup_writer`,
    which reports which of the two refusal states a store is in. They were two
    separate `date.fromisoformat` calls, and they had already diverged — the
    doctor one coerced with `str()`, so on Python 3.11+ an integer fingerprint
    parsed there as a basic-format ISO date and raised TypeError in the guard.
    Doctor then printed the ordinary "restart or upgrade the writing process"
    remedy for a store no version can write.

    A non-string is therefore NOT coerced. The value is passed to
    `date.fromisoformat` exactly as the store returned it.
    """
    try:
        return dt.date.fromisoformat(value)
    except (ValueError, TypeError):
        return None


def pricing_fingerprint_is_comparable(value) -> bool:
    """Whether a stored fingerprint is one the ordered-write guard can order.

    Absent and empty are comparable: the guard treats both as older than
    anything, which is the ordinary state of a store that has never recorded a
    fingerprint, not a corrupt one.
    """
    if not value:
        return True
    return parse_pricing_fingerprint(value) is not None


class PricingFingerprintObservation:
    """ONE read of a store's recorded pricing fingerprint, in four states
    (#728).

    ``absent``    — the read succeeded and no value is recorded.
    ``present``   — read and parsed; ``parsed_date`` is orderable.
    ``malformed`` — read successfully, but the value is not an ISO date.
    ``degraded``  — the read ITSELF failed; nothing is known about the store.

    Four rather than three, because ``present(parsed_date, raw)`` cannot also
    carry an unparseable value: a ``present`` observation whose ``parsed_date``
    is None would either raise on the comparison or be silently read as
    absent. And ``degraded`` is separate from ``absent`` because the whole
    defect this replaces was a failed ``SELECT`` degrading to None and then
    reading as "a fresh store with nothing to protect", which authorized every
    writer over a store it had not managed to read.

    Frozen, so a consumer cannot downgrade a degraded read to an absent one by
    assignment.

    Written by hand rather than with ``@dataclasses.dataclass(frozen=True)``,
    and that is load-bearing for this module rather than a style choice. This
    file declares ``from __future__ import annotations``, so every field
    annotation is a string, and `dataclasses` resolves a string annotation via
    ``sys.modules.get(cls.__module__).__dict__`` while building the class. This
    module is deliberately a pure stdlib leaf that several callers load by
    executing the file under a private name that is never registered in
    ``sys.modules`` — `tests/test_claude_fast_pricing.py` is one — and for
    those the lookup returns None and the class body raises ``AttributeError``
    at import. A hand-rolled frozen class has no such dependency.
    """

    __slots__ = ("state", "parsed_date", "raw", "error_kind")

    def __init__(self, state, parsed_date=None, raw=None, error_kind=None):
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "parsed_date", parsed_date)
        object.__setattr__(self, "raw", raw)
        object.__setattr__(self, "error_kind", error_kind)

    def __setattr__(self, name, value):
        raise dataclasses.FrozenInstanceError(f"cannot assign to field {name!r}")

    def __delattr__(self, name):
        raise dataclasses.FrozenInstanceError(f"cannot delete field {name!r}")

    def __copy__(self):
        # An immutable value shares rather than duplicates. Required as well as
        # correct: `__slots__` plus a refusing `__setattr__` means the generic
        # `copy._reconstruct` path re-assigns each slot and raises, which
        # `dataclasses.asdict` hits the moment one of these becomes a field of
        # a dataclass — `DoctorState` carries two.
        return self

    def __deepcopy__(self, memo):
        return self

    def __reduce__(self):
        return (self.__class__, self._key())

    def _key(self):
        return (self.state, self.parsed_date, self.raw, self.error_kind)

    def __eq__(self, other):
        if not isinstance(other, PricingFingerprintObservation):
            return NotImplemented
        return self._key() == other._key()

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return (
            "PricingFingerprintObservation("
            f"state={self.state!r}, parsed_date={self.parsed_date!r}, "
            f"raw={self.raw!r}, error_kind={self.error_kind!r})"
        )


def classify_pricing_fingerprint(
    *, found: bool, raw: Any, error_kind: "str | None",
) -> PricingFingerprintObservation:
    """Interpret ONE fingerprint read. Pure: the caller performs the SELECT and
    reports what happened; this decides what it means.

    ``error_kind`` set means the read itself failed, which is NOT the same as a
    store with nothing recorded — it wins over any value the partial read
    returned, because a torn observation is not evidence about the store.

    ``parse_pricing_fingerprint`` stays the sole date parser: the guard, doctor
    and this classifier must never disagree about which values are orderable,
    and two parses of that one contract have already drifted apart once.
    """
    if error_kind is not None:
        return PricingFingerprintObservation("degraded", None, raw, error_kind)
    if not found or not raw:
        return PricingFingerprintObservation("absent")
    parsed = parse_pricing_fingerprint(raw)
    if parsed is None:
        return PricingFingerprintObservation("malformed", None, raw)
    return PricingFingerprintObservation("present", parsed, raw)


def _coerce_process_date(process_date: Any) -> "dt.date | None":
    """The writing process's own snapshot date as an orderable ``date``.

    Accepts the date directly or the recorded string form, and returns None for
    anything that cannot be ordered — which every predicate below refuses, so
    the guard fails closed on BOTH sides rather than only on the stored one.
    """
    if isinstance(process_date, dt.datetime):
        return process_date.date()
    if isinstance(process_date, dt.date):
        return process_date
    return parse_pricing_fingerprint(process_date)


def _ordered_ok(
    obs: PricingFingerprintObservation, process_date: Any,
) -> bool:
    """Day-granular ordering: absent is older than anything, present compares,
    and neither malformed nor degraded is orderable at all."""
    if obs.state == "absent":
        return True
    if obs.state != "present":
        return False
    resolved = _coerce_process_date(process_date)
    if resolved is None or obs.parsed_date is None:
        return False
    return obs.parsed_date <= resolved


def may_write_materialized_cost(
    obs: PricingFingerprintObservation, process_date: Any,
) -> bool:
    """Whether this process may materialize cost over the observed store.

    A refused write costs a stale rollup, so ``absent`` still fails open: a
    store that genuinely recorded nothing has nothing to protect.
    """
    return _ordered_ok(obs, process_date)


def may_reset_rebuild_target(
    obs: PricingFingerprintObservation, process_date: Any,
) -> bool:
    """Whether this process may CLEAR a rebuild target before replacing it.

    Same ordering, and this is the path that must fail closed: a refused clear
    costs nothing, while a clear performed on the strength of a read that never
    happened destroys a rollup this process may then be refused permission to
    re-derive.
    """
    return _ordered_ok(obs, process_date)

# Canonical machine-readable pricing source (Claude values + Codex values).
LITELLM_PRICES_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/"
    "model_prices_and_context_window.json"
)

# Deliberate divergences from LiteLLM the drift check must NOT flag. Each
# entry suppresses either a specific value mismatch ({"model","field","reason"})
# or an intentionally-omitted in-scope model ({"model","reason"} — no field).
# Guarded by `stale_allowlist_entries` (tests/test_pricing_check.py): an entry
# that no longer corresponds to a real divergence fails the suite.
#
# claude-mythos-preview (#560): Anthropic's Project Glasswing launch priced the
# historical Preview at $25/$125 per MTok after its credit period. LiteLLM
# currently mirrors successor Mythos 5's lower $10/$50 rate onto the Preview
# identifier. Retained Preview rows therefore keep the explicit historical
# rate rather than being rewritten to the successor's rate.
#
# gpt-5.6-sol (#643, removed 2026-12-12): six dated entries held Sol at its
# pre-promotional $5/$30 per MTok card while OpenAI ran a $4/$20 promotion,
# last stated as "available until November 30, 2026" (#1118). The promotion
# ended on that date: on 2026-12-12 OpenAI's pricing page and LiteLLM's
# openai-provider row both list $5/$30 again (above 272K $10/$45, cached
# $0.50/$1.00), the card this table always carried, so the divergence is gone
# and the entries, stale and expired, were removed. They are the worked
# example of a dated suppression: `expires` made the end surface on its own,
# as an `expiredSuppressions` finding from 2026-12-01.
#
# gpt-5.6 (#643): a model-only entry, which suppresses `missing_from_us` rather
# than a value drift. OpenAI lists `gpt-5.6` as an alias of `gpt-5.6-sol`, so
# CODEX_MODEL_ALIASES resolves it instead of duplicating the rate card.
# `diff_pricing` keys on raw table membership and is deliberately NOT
# alias-aware, so the omission needs this entry. It is self-policing: it goes
# stale automatically if upstream drops `gpt-5.6` or we restore a direct card.
#
# gpt-5.5-cyber-preview (#989): also model-only. OpenAI publishes no row, model
# page or alias statement for this identifier, which third-party press ties
# to GPT-5.5-Cyber's May 2026 limited preview. LiteLLM prices it with cost
# fields identical to
# `gpt-5.5-cyber`, whose card OpenAI's pricing page does list, so
# CODEX_MODEL_ALIASES maps it there as an INFERRED pricing equivalence rather
# than a vendor-declared alias. This entry polices membership only: it goes
# stale if upstream drops the identifier or a direct card is added, but a
# preview-specific repricing upstream would NOT surface here.
PRICING_DRIFT_ALLOWLIST: list[dict] = [
    {
        "model": "claude-mythos-preview",
        "field": field,
        "reason": (
            "Anthropic priced historical Claude Mythos Preview at $25/$125 "
            "per MTok after its Project Glasswing credit period; LiteLLM "
            "currently mirrors successor Mythos 5's $10/$50 rate onto the "
            "Preview identifier (#560)."
        ),
    }
    for field in (
        "input_cost_per_token",
        "output_cost_per_token",
        "cache_creation_input_token_cost",
        "cache_read_input_token_cost",
    )
] + [
    {
        "model": "gpt-5.6",
        "reason": (
            "OpenAI lists gpt-5.6 as an alias of gpt-5.6-sol, so "
            "CODEX_MODEL_ALIASES resolves it to Sol's card and this table "
            "carries no duplicate entry. `diff_pricing` is deliberately not "
            "alias-aware, so the intentional omission is suppressed here "
            "(#643)."
        ),
    },
    {
        "model": "gpt-5.5-cyber-preview",
        "reason": (
            "OpenAI publishes no price or alias for gpt-5.5-cyber-preview. "
            "LiteLLM's cost fields for it equal gpt-5.5-cyber's (observed "
            "2026-11-05), whose card OpenAI lists, so CODEX_MODEL_ALIASES "
            "maps it there as an inferred equivalence and this table carries "
            "no duplicate card. This entry polices membership only; a "
            "preview-specific repricing upstream would not surface (#989)."
        ),
    },
]

# Anthropic API pricing snapshot:
# - Source: https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json
# - Captured/verified: 2026-08-13 against LiteLLM plus Anthropic's current
#   pricing page and model launch pages.
# - Vendor sources: https://platform.claude.com/docs/en/about-claude/pricing,
#   https://www.anthropic.com/news/claude-sonnet-5,
#   https://www.anthropic.com/news/claude-fable-5-mythos-5, and
#   https://www.anthropic.com/glasswing. Update in changes touching this table.
#   2026-06-10: added claude-fable-5 ($10/$50 per MTok; 1M context, no
#   long-context premium) — issue #172.
#   2026-07-01 (#274, superseded by #560): initially added claude-sonnet-5 at
#   the then-announced future $3/$15 standard rate, preferring it over the
#   launch promotion because this table is date-blind. LiteLLM's $2/$10 row was
#   temporarily suppressed on all four fields. Anthropic later cancelled that
#   transition; the 2026-08-13 entry below records the replacement decision.
#   2026-07-24: added claude-opus-5 ($5/$25 per MTok — identical to Opus
#   4.5/4.6/4.7/4.8; $6.25 5-minute cache write and $0.50 cache read at the
#   standard 1.25x/0.1x multipliers). 1M context at standard pricing, so NO
#   above-200k tier. Dateless pinned id with no dated twin (matches Anthropic's
#   published ID/alias table). LiteLLM has no opus-5 entry yet, so this table is
#   simply ahead of it — `ahead_of_litellm` is never a drift finding, so no
#   PRICING_DRIFT_ALLOWLIST entry is needed.
#   2026-07-25 (#195): no VALUES changed. The snapshot date is bumped because
#   cache WRITES are now priced by TTL — the 1-hour rate is DERIVED as
#   `input_cost_per_token * CACHE_WRITE_1H_MULTIPLIER` (2.0) rather than stored
#   per-model, so it is automatically correct for any model added later and
#   cannot be silently missed the way an explicit field can be. The stored
#   `cache_creation_input_token_cost` remains the 5-minute (1.25x) rate. The
#   bump is also the deliberate fingerprint bust that re-arms the conversation
#   rollup's materialized cost (`_arm_rollup_backfill_on_pricing_change`).
#   2026-07-28 (#413): modelled Claude fast mode from the authoritative retained
#   `message.usage.speed` value. Current Opus 5/4.8 fast rows are $10/$50 per
#   MTok (2x standard). Historical effective-fast Opus 4.6/4.7 rows retain
#   their documented $30/$150 rate (6x standard). Current Opus 4.6 fallback
#   reports `speed="standard"` and is therefore never premium-priced. Prompt
#   cache multipliers stack on the fast base rate. This snapshot bump is the
#   pricing-fingerprint bust for safe conversation-rollup rederivation; durable
#   journaled milestones and weekly snapshots are not rewritten.
#   2026-08-13 (#560): Sonnet 5's $2/$10 launch pricing is now permanent, so
#   replaced the cancelled $3/$15 rate and removed its four temporary drift
#   suppressions. Added Mythos 5 at $10/$50 from Anthropic's launch/current
#   pricing pages and historical Mythos Preview at the explicit $25/$125
#   Project Glasswing rate. The snapshot bump re-arms the existing conversation
#   rollup pricing fingerprint; immutable journaled/stored facts stay unchanged.
#   2026-09-02: added claude-fable-5-1 and claude-mythos-5-1 at $10/$50 per
#   MTok with a $12.50 5-minute cache write, matching Fable 5 and Mythos 5.
#   Their cache READ is $0.25 per MTok, which is 0.025x base input rather than
#   the standard 0.1x. Anthropic's pricing page documents that rate for these
#   two models in a footnote as their standard price, not as an introductory
#   one, so the value is adopted here rather than suppressed in
#   PRICING_DRIFT_ALLOWLIST. Verified against LiteLLM and the vendor pricing
#   page on 2026-09-02. Anthropic's /v1/models lists claude-fable-5-1, so
#   until now real Fable 5.1 usage was priced at zero with only a warning. 1M
#   context at standard pricing, so NO above-200k tier.
#   2026-09-22: added claude-opus-5-5 at Anthropic's published $4/$20 per
#   MTok, $5 five-minute cache write, $0.20 cache read, and 2x fast rate.
#   Its 1M context uses standard rates throughout. The pricing fingerprint
#   advances to 2026-09-23 because another revision already used 2026-09-22.
#   2026-09-29: added claude-sonnet-5-5 at Anthropic's published $2/$10 per
#   MTok, $2.50 five-minute cache write and $0.20 cache read, the same card
#   as Sonnet 5 and the standard 0.1x read multiplier. 1M context at standard
#   pricing, so NO above-200k tier, and no fast mode, so no fast multiplier.
#   Verified against LiteLLM's anthropic-provider row on 2026-09-29.
#   2026-11-17 (#1118): added claude-fable-5-2 and claude-mythos-5-2 at
#   Anthropic's published $8/$40 per MTok, $10 five-minute cache write and
#   $0.20 cache read (0.025x base input, as for 5.1); the 1h write stays
#   derived ($16). Both run the full 1M window at standard pricing, so NO
#   above-200k tier, and both offer fast mode at 2x ($16/$80). Both were
#   `pricing-check` missing_from_us and unpriced vendor models, pricing at $0.
#   Verified against the vendor pricing and model pages and LiteLLM's
#   anthropic-provider rows on 2026-11-17.
#   2026-12-21: added claude-opus-5-6 at Anthropic's published $4/$20 per
#   MTok, $5 five-minute cache write and $0.20 cache read, and
#   claude-sonnet-5-6 at $2/$10, $2.50 and $0.10 (reads 0.05x base input):
#   the Opus 5.5 and Sonnet 5.5 cards unchanged. The 1h writes stay derived
#   ($8 and $4). Both run the full 1M window at standard pricing, so NO
#   above-200k tier. Opus 5.6 has a published 2x fast rate ($8/$40); Sonnet
#   5.6 has none. Verified against the vendor pricing and models pages and
#   LiteLLM's anthropic-provider rows on 2026-12-21, their release day.
#   2026-12-22 (#930): no rate changed. claude-sonnet-4-20250514,
#   claude-4-sonnet-20250514, claude-sonnet-4-5 and
#   claude-sonnet-4-5-20250929 now declare the 200K whole-request threshold:
#   Anthropic billed the WHOLE request at the stored premium card ($6/$22.50
#   per MTok, $7.50 five-minute cache write, $0.60 cache read, derived $12 1h
#   write) once its prompt passed 200,000 tokens, where each token class used
#   to be split at 200,000 on its own.
#   2026-12-29 (#1231): no current rate changed. claude-opus-4-6,
#   claude-opus-4-6-20260205 and claude-sonnet-4-6 now declare the 200K
#   whole-request tier Anthropic charged them until 13 March 2026: Opus
#   $10/$37.50 per MTok, $12.50 five-minute cache write, $1 cache read; Sonnet
#   $6/$22.50, $7.50 and $0.60; derived 1h writes $20 and $12. The tier ends at
#   CLAUDE_46_LONG_CONTEXT_PREMIUM_ENDS_AT and never applied to fast mode, so
#   every later, shorter or fast request keeps its amount.
# Anthropic prices a cache WRITE by TTL: 1.25x base input for a 5-minute write,
# 2x for a 1-hour write. Both WRITE multipliers are documented as applying
# consistently across all supported models, so the 1h rate is DERIVED from
# input_cost_per_token rather than stored per-model — a model added later
# cannot silently miss it (#195). Cache READS are NOT uniform and are NOT
# derived: they are 0.1x base input on most models but 0.025x on Claude Fable
# 5.1 / 5.2 and Claude Mythos 5.1 / 5.2 and 0.05x on Claude Opus 5.5 / 5.6
# and Claude Sonnet 5.5 / 5.6, so the read rate stays stored per-model in
# `cache_read_input_token_cost`, which represents a model-specific rate.
CACHE_WRITE_1H_MULTIPLIER = 2.0

CLAUDE_MODEL_PRICING: dict[str, dict[str, Any]] = {
    "claude-3-5-haiku-20241022": {
        "input_cost_per_token": 8e-07,
        "output_cost_per_token": 4e-06,
        "cache_creation_input_token_cost": 1e-06,
        "cache_read_input_token_cost": 8e-08,
    },
    "claude-3-5-haiku-latest": {
        "input_cost_per_token": 1e-06,
        "output_cost_per_token": 5e-06,
        "cache_creation_input_token_cost": 1.25e-06,
        "cache_read_input_token_cost": 1e-07,
    },
    "claude-3-5-sonnet-20240620": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
    },
    "claude-3-5-sonnet-20241022": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
    },
    "claude-3-5-sonnet-latest": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
    },
    "claude-3-7-sonnet-20250219": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
    },
    "claude-3-7-sonnet-latest": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
    },
    "claude-3-haiku-20240307": {
        "input_cost_per_token": 2.5e-07,
        "output_cost_per_token": 1.25e-06,
        "cache_creation_input_token_cost": 3e-07,
        "cache_read_input_token_cost": 3e-08,
    },
    "claude-3-opus-20240229": {
        "input_cost_per_token": 1.5e-05,
        "output_cost_per_token": 7.5e-05,
        "cache_creation_input_token_cost": 1.875e-05,
        "cache_read_input_token_cost": 1.5e-06,
    },
    "claude-3-opus-latest": {
        "input_cost_per_token": 1.5e-05,
        "output_cost_per_token": 7.5e-05,
        "cache_creation_input_token_cost": 1.875e-05,
        "cache_read_input_token_cost": 1.5e-06,
    },
    "claude-4-opus-20250514": {
        "input_cost_per_token": 1.5e-05,
        "output_cost_per_token": 7.5e-05,
        "cache_creation_input_token_cost": 1.875e-05,
        "cache_read_input_token_cost": 1.5e-06,
    },
    "claude-4-sonnet-20250514": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
        "input_cost_per_token_above_200k_tokens": 6e-06,
        "output_cost_per_token_above_200k_tokens": 2.25e-05,
        "cache_creation_input_token_cost_above_200k_tokens": 7.5e-06,
        "cache_read_input_token_cost_above_200k_tokens": 6e-07,
        "whole_request_prompt_threshold_tokens": 200_000,
    },
    "claude-fable-5": {
        "input_cost_per_token": 1e-05,
        "output_cost_per_token": 5e-05,
        "cache_creation_input_token_cost": 1.25e-05,
        "cache_read_input_token_cost": 1e-06,
    },
    "claude-fable-5-1": {
        "input_cost_per_token": 1e-05,
        "output_cost_per_token": 5e-05,
        "cache_creation_input_token_cost": 1.25e-05,
        # 0.025x base input, not the standard 0.1x — see the 2026-09-02 note.
        "cache_read_input_token_cost": 2.5e-07,
    },
    "claude-fable-5-2": {
        # Source: https://platform.claude.com/docs/en/about-claude/pricing and
        # /docs/en/models/fable-5-2/overview (2026-11-17, #1118).
        "input_cost_per_token": 8e-06,
        "output_cost_per_token": 4e-05,
        "cache_creation_input_token_cost": 1e-05,
        # 0.025x base input, as for 5.1 — see the 2026-11-17 note.
        "cache_read_input_token_cost": 2e-07,
    },
    "claude-haiku-4-5": {
        "input_cost_per_token": 1e-06,
        "output_cost_per_token": 5e-06,
        "cache_creation_input_token_cost": 1.25e-06,
        "cache_read_input_token_cost": 1e-07,
    },
    "claude-haiku-4-5-20251001": {
        "input_cost_per_token": 1e-06,
        "output_cost_per_token": 5e-06,
        "cache_creation_input_token_cost": 1.25e-06,
        "cache_read_input_token_cost": 1e-07,
    },
    "claude-haiku-5-5": {
        # Source: https://platform.claude.com/docs/en/models/haiku-5-5/overview
        # Priced by prompt length (#929): over 100,000 prompt tokens the WHOLE
        # request bills at the _above_100k_tokens card. The 1h write stays
        # derived (selected input x CACHE_WRITE_1H_MULTIPLIER).
        "input_cost_per_token": 1e-07,
        "output_cost_per_token": 5e-07,
        "cache_creation_input_token_cost": 1.25e-07,
        "cache_read_input_token_cost": 1e-08,
        "input_cost_per_token_above_100k_tokens": 5e-07,
        "output_cost_per_token_above_100k_tokens": 2.5e-06,
        "cache_creation_input_token_cost_above_100k_tokens": 6.25e-07,
        "cache_read_input_token_cost_above_100k_tokens": 5e-08,
        "whole_request_prompt_threshold_tokens": 100_000,
    },
    "claude-mythos-5": {
        "input_cost_per_token": 1e-05,
        "output_cost_per_token": 5e-05,
        "cache_creation_input_token_cost": 1.25e-05,
        "cache_read_input_token_cost": 1e-06,
    },
    "claude-mythos-5-1": {
        "input_cost_per_token": 1e-05,
        "output_cost_per_token": 5e-05,
        "cache_creation_input_token_cost": 1.25e-05,
        # 0.025x base input, not the standard 0.1x — see the 2026-09-02 note.
        "cache_read_input_token_cost": 2.5e-07,
    },
    "claude-mythos-5-2": {
        # Source: https://platform.claude.com/docs/en/about-claude/pricing and
        # /docs/en/models/mythos-5-2/overview (2026-11-17, #1118).
        "input_cost_per_token": 8e-06,
        "output_cost_per_token": 4e-05,
        "cache_creation_input_token_cost": 1e-05,
        # 0.025x base input, as for 5.1 — see the 2026-11-17 note.
        "cache_read_input_token_cost": 2e-07,
    },
    "claude-mythos-preview": {
        "input_cost_per_token": 2.5e-05,
        "output_cost_per_token": 1.25e-04,
        "cache_creation_input_token_cost": 3.125e-05,
        "cache_read_input_token_cost": 2.5e-06,
    },
    "claude-opus-4-1": {
        "input_cost_per_token": 1.5e-05,
        "output_cost_per_token": 7.5e-05,
        "cache_creation_input_token_cost": 1.875e-05,
        "cache_read_input_token_cost": 1.5e-06,
    },
    "claude-opus-4-1-20250805": {
        "input_cost_per_token": 1.5e-05,
        "output_cost_per_token": 7.5e-05,
        "cache_creation_input_token_cost": 1.875e-05,
        "cache_read_input_token_cost": 1.5e-06,
    },
    "claude-opus-4-20250514": {
        "input_cost_per_token": 1.5e-05,
        "output_cost_per_token": 7.5e-05,
        "cache_creation_input_token_cost": 1.875e-05,
        "cache_read_input_token_cost": 1.5e-06,
    },
    "claude-opus-4-5": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
    },
    "claude-opus-4-5-20251101": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
    },
    "claude-opus-4-6": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
        "input_cost_per_token_above_200k_tokens": 1e-05,
        "output_cost_per_token_above_200k_tokens": 3.75e-05,
        "cache_creation_input_token_cost_above_200k_tokens": 1.25e-05,
        "cache_read_input_token_cost_above_200k_tokens": 1e-06,
        "whole_request_prompt_threshold_tokens": 200_000,
        "whole_request_premium_ends_at": CLAUDE_46_LONG_CONTEXT_PREMIUM_ENDS_AT,
    },
    "claude-opus-4-6-20260205": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
        "input_cost_per_token_above_200k_tokens": 1e-05,
        "output_cost_per_token_above_200k_tokens": 3.75e-05,
        "cache_creation_input_token_cost_above_200k_tokens": 1.25e-05,
        "cache_read_input_token_cost_above_200k_tokens": 1e-06,
        "whole_request_prompt_threshold_tokens": 200_000,
        "whole_request_premium_ends_at": CLAUDE_46_LONG_CONTEXT_PREMIUM_ENDS_AT,
    },
    "claude-opus-4-7": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
    },
    "claude-opus-4-7-20260416": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
    },
    "claude-opus-4-8": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
    },
    "claude-opus-5": {
        "input_cost_per_token": 5e-06,
        "output_cost_per_token": 2.5e-05,
        "cache_creation_input_token_cost": 6.25e-06,
        "cache_read_input_token_cost": 5e-07,
    },
    "claude-opus-5-5": {
        # Source: https://platform.claude.com/docs/en/models/opus-5-5/overview
        "input_cost_per_token": 4e-06,
        "output_cost_per_token": 2e-05,
        "cache_creation_input_token_cost": 5e-06,
        "cache_read_input_token_cost": 2e-07,
    },
    "claude-opus-5-6": {
        # Source: https://platform.claude.com/docs/en/models/opus-5-6/overview
        "input_cost_per_token": 4e-06,
        "output_cost_per_token": 2e-05,
        "cache_creation_input_token_cost": 5e-06,
        "cache_read_input_token_cost": 2e-07,
    },
    "claude-sonnet-4-20250514": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
        "input_cost_per_token_above_200k_tokens": 6e-06,
        "output_cost_per_token_above_200k_tokens": 2.25e-05,
        "cache_creation_input_token_cost_above_200k_tokens": 7.5e-06,
        "cache_read_input_token_cost_above_200k_tokens": 6e-07,
        "whole_request_prompt_threshold_tokens": 200_000,
    },
    "claude-sonnet-4-5": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
        "input_cost_per_token_above_200k_tokens": 6e-06,
        "output_cost_per_token_above_200k_tokens": 2.25e-05,
        "cache_creation_input_token_cost_above_200k_tokens": 7.5e-06,
        "cache_read_input_token_cost_above_200k_tokens": 6e-07,
        "whole_request_prompt_threshold_tokens": 200_000,
    },
    "claude-sonnet-4-5-20250929": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
        "input_cost_per_token_above_200k_tokens": 6e-06,
        "output_cost_per_token_above_200k_tokens": 2.25e-05,
        "cache_creation_input_token_cost_above_200k_tokens": 7.5e-06,
        "cache_read_input_token_cost_above_200k_tokens": 6e-07,
        "whole_request_prompt_threshold_tokens": 200_000,
    },
    "claude-sonnet-4-6": {
        "input_cost_per_token": 3e-06,
        "output_cost_per_token": 1.5e-05,
        "cache_creation_input_token_cost": 3.75e-06,
        "cache_read_input_token_cost": 3e-07,
        "input_cost_per_token_above_200k_tokens": 6e-06,
        "output_cost_per_token_above_200k_tokens": 2.25e-05,
        "cache_creation_input_token_cost_above_200k_tokens": 7.5e-06,
        "cache_read_input_token_cost_above_200k_tokens": 6e-07,
        "whole_request_prompt_threshold_tokens": 200_000,
        "whole_request_premium_ends_at": CLAUDE_46_LONG_CONTEXT_PREMIUM_ENDS_AT,
    },
    "claude-sonnet-5": {
        "input_cost_per_token": 2e-06,
        "output_cost_per_token": 1e-05,
        "cache_creation_input_token_cost": 2.5e-06,
        "cache_read_input_token_cost": 2e-07,
    },
    "claude-sonnet-5-5": {
        # Source: https://platform.claude.com/docs/en/models/sonnet-5-5/overview
        "input_cost_per_token": 2e-06,
        "output_cost_per_token": 1e-05,
        "cache_creation_input_token_cost": 2.5e-06,
        "cache_read_input_token_cost": 1e-07,
    },
    "claude-sonnet-5-6": {
        # Source: https://platform.claude.com/docs/en/models/sonnet-5-6/overview
        "input_cost_per_token": 2e-06,
        "output_cost_per_token": 1e-05,
        "cache_creation_input_token_cost": 2.5e-06,
        "cache_read_input_token_cost": 1e-07,
    },
}

# Anthropic fast-mode pricing is genuinely model-specific. Unsupported models
# deliberately have no fallback multiplier: only a retained authoritative
# `usage.speed == "fast"` row on one of these exact model IDs is premium-priced.
# The 4.6/4.7 entries are historical retention rules; current new fast requests
# are supported only on Opus 5.6, Opus 5.5, Opus 5, Opus 4.8, Fable 5.2 and
# Mythos 5.2 (#1118).
CLAUDE_FAST_MULTIPLIER_OVERRIDES: dict[str, float] = {
    "claude-opus-4-6": 6.0,
    "claude-opus-4-6-20260205": 6.0,
    "claude-opus-4-7": 6.0,
    "claude-opus-4-7-20260416": 6.0,
    "claude-opus-4-8": 2.0,
    "claude-opus-5": 2.0,
    "claude-opus-5-5": 2.0,
    "claude-opus-5-6": 2.0,
    "claude-fable-5-2": 2.0,
    "claude-mythos-5-2": 2.0,
}


def _strip_anthropic_model_prefix(model: str) -> str:
    """Return the pricing-table model ID behind supported provider aliases."""
    for prefix in ("anthropic/", "anthropic."):
        if model.startswith(prefix):
            return model[len(prefix):]
    return model


def _claude_fast_multiplier(model: str) -> float:
    """Fast-tier multiplier for a retained Claude model (standard = 1.0)."""
    return current_pricing_snapshot().fast_multipliers["claude"].get(
        _strip_anthropic_model_prefix(model), 1.0
    )

_unknown_model_warnings: set[str] = set()

# ---------------------------------------------------------------------------
# Codex / OpenAI pricing table
# ---------------------------------------------------------------------------
#
# Codex (OpenAI) API pricing snapshot:
# - Source: https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json
# - Captured: 2026-07-19 — the last FULL Codex sync. PRICING_SNAPSHOT_DATE has
#   since moved for many targeted syncs, Claude-side ones included (the git
#   history of the constant is authoritative). The Codex-side ones are logged
#   below: 2026-07-31 (gpt-5.6-terra/-luna correction), 2026-08-25
#   (gpt-5.6-cyber), 2026-09-05 (gpt-6-astra), 2026-09-22 (gpt-6-sol,
#   gpt-6-luna), 2026-09-23 (gpt-5.5-cyber), 2026-09-30 (gpt-6.1-sol) and
#   2026-11-05 (gpt-6.1-terra / gpt-6-rosalind / gpt-6-astra-law and the
#   gpt-5.5-cyber-preview alias) and 2026-11-17 (gpt-6.2-astra / gpt-6.2-sol /
#   gpt-6.2-astra-law / gpt-6-cyber, the gpt-6-astra-law long-context tier and
#   the gpt-5.6-sol suppression expiry), 2026-12-12 (gpt-6.3-astra) and 2026-12-26
#   (specialized Standard cards and the Rosalind promotion). Codex
#   values outside the cards each of those syncs names were NOT re-verified on
#   those days.
# - As of the 2026-07-19 sync this carries every openai-provider
#   gpt-5* model the LiteLLM snapshot lists, so `pricing-check`'s scope finds
#   nothing missing. Models absent from this table still fall back to `gpt-5`
#   pricing with isFallback=true (matches upstream's LEGACY_FALLBACK_MODEL
#   behavior); a one-shot stderr warning is emitted per unknown model name.
#   2026-07-10: added the gpt-5.6 family (gpt-5.6, gpt-5.6-sol, gpt-5.6-terra,
#   gpt-5.6-luna) that LiteLLM published since the last sync — flagged by
#   `pricing-check` as missing_from_us (gpt-5.6-sol had real usage falling back
#   to gpt-5). Exact model_prices_and_context_window.json values, each with the
#   above-272k tier (max_input_tokens 1050000).
#   2026-07-19: verified all tracked values and the complete openai-provider
#   gpt-5* model set against the live LiteLLM snapshot; no named table entries
#   were missing. Official OpenAI model pages were used as the vendor cross-check.
#   2026-07-31 (#441): OpenAI repriced two gpt-5.6 variants on 2026-07-30 —
#   gpt-5.6-terra $2.50/$15 -> $2.00/$12 per MTok, and gpt-5.6-luna $1.00/$6 ->
#   $0.20/$1.20 (an 80% cut) — which left our 2026-07-10 values stale on all six
#   cost fields each. Adopted the vendor's post-cut rates from
#   developers.openai.com/api/docs/pricing (standard + long-context tiers, all
#   twelve fields), which match the live LiteLLM snapshot exactly. This is NOT
#   the introductory-rate pattern PRICING_DRIFT_ALLOWLIST exists to suppress:
#   the vendor lists these as standard ongoing prices with no promotional or
#   expiring annotation, so the durable rate is the cut rate. gpt-5.6 and
#   gpt-5.6-sol were not repriced and are unchanged.
#   2026-08-25 (#643): added gpt-5.6-cyber at OpenAI's published $12.50 input /
#   $1.25 cached input / $75.00 output per MTok, with LiteLLM's above-272k tier
#   ($25.00 / $2.50 / $112.50 per MTok). The vendor page shows dashes in the
#   long-context columns, but max_input_tokens is 400,000, so a turn above the
#   272,000 threshold is reachable and pricing it at the base rate would be
#   knowingly wrong; LiteLLM's tier ratios match every other gpt-5.6 member.
#   Removed the duplicated gpt-5.6 card and aliased that identifier to
#   gpt-5.6-sol, which OpenAI lists it as an alias of. gpt-5.6-sol's own values
#   are UNCHANGED: LiteLLM now carries OpenAI's promotional $4/$20 per MTok
#   rate, which the vendor guarantees only "at least through November 21, 2026"
#   and publishes no successor for. That promotion is suppressed in
#   PRICING_DRIFT_ALLOWLIST with expires 2026-11-21 instead of being written
#   into this date-blind table, because roughly half the retained Sol rows
#   predate it. The accepted cost is that while the promotion runs, Sol
#   reporting is high by 25% on input and 50% on output. (2026-11-17, #1118:
#   OpenAI now says the promotion runs "until November 30, 2026", so the
#   suppressions expire 2026-11-30. 2026-12-12: it ended; OpenAI and LiteLLM
#   list $5/$30 again, and the suppressions are removed.)
#   2026-09-05 (#767): added gpt-6-astra at OpenAI's published $10.00 input /
#   $1.00 cached input / $50.00 output per MTok. Prompts above 272,000 input
#   tokens use the published $20.00 / $2.00 / $75.00 long-context card, and
#   Fast mode is 2x the applicable rates. Verified against OpenAI's model page
#   and the live LiteLLM snapshot; max_input_tokens is 922,000.
#   2026-09-22: added gpt-6-sol at OpenAI's published Standard $2.00 input /
#   $0.20 cached input / $10.00 output per MTok. Prompts above 272,000 input
#   tokens use $4.00 / $0.40 / $15.00; Fast mode is 2x the applicable rates.
#   Verified against OpenAI's model and pricing pages and the live LiteLLM
#   openai-provider card; max_input_tokens is 922,000.
#   2026-09-22: added gpt-6-luna at OpenAI's published Standard $0.10 input /
#   $0.01 cached input / $0.50 output per MTok; above 272K, $0.20 / $0.02 /
#   $0.75. Fast mode is 2x. OpenAI documents the Daybreak Red alias as the
#   existing gpt-5.6-cyber card.
#   2026-09-23: adopted LiteLLM's historical gpt-5.5-cyber OpenAI-provider
#   card at $12.50 input / $1.25 cached input / $75.00 output per MTok.
#   At that capture the OpenAI table listed only its 5.6 successor. LiteLLM
#   does not publish an above-272K rate for 5.5 Cyber, so do not infer that
#   tier. (2026-11-05: OpenAI's pricing page now lists gpt-5.5-cyber at the
#   same $12.50 / $1.25 / $75.00 with dashes in the long-context columns, so
#   the card is vendor-confirmed; values unchanged.)
#   2026-09-29: added gpt-6.1-sol from OpenAI's model and pricing pages:
#   Standard $2.00 input / $0.10 cached input / $10.00 output per MTok;
#   above 272K, $4.00 / $0.20 / $15.00. Fast mode is 2x. LiteLLM does not
#   yet carry this identifier. The snapshot date advances to 2026-09-30
#   because the Sonnet 5.5 sync already used 2026-09-29 (#705).
#   2026-11-05 (#989): `pricing-check` reported four OpenAI-provider
#   identifiers missing; each was checked against OpenAI's pricing page
#   (https://developers.openai.com/api/docs/pricing) and LiteLLM, which agree.
#   Added gpt-6.1-terra (Standard $1.00 input / $0.05 cached / $5.00 output
#   from the pricing page; its model page states the above-272K rule, 2x
#   input/cache and 1.5x output for the full request, giving $2.00 / $0.10 /
#   $7.50, and 2x for Fast),
#   gpt-6-rosalind (trusted-access life-sciences model, $15.00 / $1.50 /
#   $75.00; above 272K $30.00 / $3.00 / $112.50) and gpt-6-astra-law ($10.00
#   / $1.00 / $50.00, no long-context column at that capture; OpenAI marks this rate
#   promotional "at least through December 31, 2026" and publishes no
#   successor, so the only published rate is adopted and a later LiteLLM
#   change will surface as value drift). gpt-5.5-cyber-preview has no vendor
#   row and is aliased to gpt-5.5-cyber (see CODEX_MODEL_ALIASES). The fast
#   multiplier of all three resolves to CODEX_FAST_MULTIPLIER_FALLBACK; the
#   vendor publishes no Fast tier for Rosalind or Astra for Law.
#   2026-11-17 (#1118): `pricing-check` reported four more OpenAI-provider
#   identifiers missing; each card is from OpenAI's model and pricing pages,
#   which agree with LiteLLM. Added gpt-6.2-astra (Standard $8.00 input /
#   $0.40 cached / $40.00 output; above 272K $16.00 / $0.80 / $60.00) and
#   gpt-6.2-sol ($2.00 / $0.10 / $10.00; above 272K $4.00 / $0.20 / $15.00),
#   both with the published 2x Fast; gpt-6.2-astra-law at the same card as
#   gpt-6.2-astra, which OpenAI marks promotional "at least through December
#   31, 2026" with no successor, adopted as the only published Standard rate
#   (no `expires`, no suppression; December 31 is a recheck date); and
#   gpt-6-cyber ($20.00 / $2.00 / $100.00; above 272K $40.00 / $4.00 /
#   $150.00), which requires Daybreak Red access and publishes no Fast tier.
#   Fast for all four resolves to CODEX_FAST_MULTIPLIER_FALLBACK (2.0); for
#   Astra for Law and Cyber that is compatibility behaviour, not a vendor
#   rate. gpt-6-astra-law gains the long-context tier OpenAI and LiteLLM now
#   publish ($20.00 / $2.00 / $75.00). Ultrafast, background discounts,
#   Batch and Codex cache writes stay unpriced (docs/pricing-gotchas.md
#   "Tiers cctally does not price"). gpt-5.6-sol's six suppressions now
#   expire 2026-11-30, the date OpenAI now gives for the promotion's end.
#   2026-12-12: added gpt-6.3-astra, released that day, from OpenAI's model
#   and pricing pages, which agree with LiteLLM's openai-provider row:
#   Standard $8.00 input / $0.40 cached / $40.00 output; above 272K $16.00 /
#   $0.80 / $60.00 for the full request; Fast is the published 2x and
#   resolves to CODEX_FAST_MULTIPLIER_FALLBACK. The card is identical to
#   gpt-6.2-astra's. Audio input ($8.00 / $0.40) is not broken out in Codex
#   rollouts, so it prices as text input; Ultrafast is not offered for 6.3.
#   The same day: gpt-5.6-sol's promotion ended on 2026-11-30 and OpenAI and
#   LiteLLM list the $5/$30 card this table held throughout, so its six
#   PRICING_DRIFT_ALLOWLIST suppressions are removed; no rate changes.
#
# Billing rules:
# - reasoning_output_tokens is billed at the *output* rate (matches
#   LiteLLM / upstream).
# - If cache_read_input_token_cost is absent for a model, we fall back to
#   input_cost_per_token / 4 (matches LiteLLM's documented fallback).
# - Above-272k tiered rates are applied per-turn (row), mirroring the Claude
#   pattern via a dedicated CODEX_TIERED_THRESHOLD.
CODEX_TIERED_THRESHOLD = 272_000

CODEX_MODEL_PRICING: dict[str, dict[str, Any]] = {
    "gpt-5": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5-codex": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5.1-codex": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5.1-codex-max": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5.1-codex-mini": {
        "input_cost_per_token": 2.5e-07,
        "cache_read_input_token_cost": 2.5e-08,
        "output_cost_per_token": 2e-06,
    },
    "gpt-5.2": {
        "input_cost_per_token": 1.75e-06,
        "cache_read_input_token_cost": 1.75e-07,
        "output_cost_per_token": 1.4e-05,
    },
    "gpt-5.2-codex": {
        "input_cost_per_token": 1.75e-06,
        "cache_read_input_token_cost": 1.75e-07,
        "output_cost_per_token": 1.4e-05,
    },
    "gpt-5.3-codex": {
        "input_cost_per_token": 1.75e-06,
        "cache_read_input_token_cost": 1.75e-07,
        "output_cost_per_token": 1.4e-05,
    },
    "gpt-5.3-codex-spark": {
        # Not in LiteLLM snapshot. Upstream emits isFallback: false with $0
        # billing contribution, so we mirror with an all-zero pricing entry
        # rather than the unknown-model warn-path.
        "input_cost_per_token": 0.0,
        "cache_read_input_token_cost": 0.0,
        "output_cost_per_token": 0.0,
    },
    "gpt-5.4": {
        # Source: LiteLLM model_prices_and_context_window.json (openai provider entry
        # for "gpt-5.4"). Also matches OpenAI's published /api/docs/pricing page
        # (input $2.50/M, cached $0.25/M, output $15.00/M; above-272k tier doubles
        # input/cache and 1.5x's output).
        "input_cost_per_token": 2.5e-06,
        "cache_read_input_token_cost": 2.5e-07,
        "output_cost_per_token": 1.5e-05,
        "input_cost_per_token_above_272k_tokens": 5e-06,
        "cache_read_input_token_cost_above_272k_tokens": 5e-07,
        "output_cost_per_token_above_272k_tokens": 2.25e-05,
    },
    "gpt-5.4-mini": {
        # Source: LiteLLM model_prices_and_context_window.json (openai provider
        # entry for "gpt-5.4-mini"). Matches OpenAI published pricing: input
        # $0.75/M, cached $0.075/M, output $4.50/M. No above-272k tier
        # (max_input_tokens in LiteLLM is 272000 — the ceiling, not a tier break).
        "input_cost_per_token": 7.5e-07,
        "cache_read_input_token_cost": 7.5e-08,
        "output_cost_per_token": 4.5e-06,
    },
    "gpt-5.5": {
        # Source: LiteLLM model_prices_and_context_window.json (announced
        # 2026-04-23). Input $5.00/M, cached $0.50/M, output $30.00/M. The
        # above-272k tier ($10.00/M / $1.00/M / $45.00/M) was published in the
        # 2026-05-30 sync (issue #123) and matches the dated alias below.
        "input_cost_per_token": 5e-06,
        "cache_read_input_token_cost": 5e-07,
        "output_cost_per_token": 3e-05,
        "input_cost_per_token_above_272k_tokens": 1e-05,
        "cache_read_input_token_cost_above_272k_tokens": 1e-06,
        "output_cost_per_token_above_272k_tokens": 4.5e-05,
    },
    # ── gpt-5.6 family (LiteLLM openai-provider entries) ──
    # Every member carries the above-272k tier, but the context windows differ:
    # -sol, -terra and -luna are max_input_tokens 922,000 and -cyber is 400,000.
    # gpt-5.6-sol keeps gpt-5.5's rate card from the 2026-07-10 sync. It was
    # deliberately HELD there through OpenAI's $4/$20 promotion (#643), which
    # ended on 2026-11-30; OpenAI and LiteLLM list this card again. -terra and -luna
    # carry OpenAI's 2026-07-30 post-cut rates (#441) and no longer track
    # gpt-5.4's card or any other model's. -cyber carries its own launch rates.
    # The bare `gpt-5.6` identifier is OpenAI's alias of -sol and has NO card
    # here; CODEX_MODEL_ALIASES resolves it.
    "gpt-5.6-sol": {
        "input_cost_per_token": 5e-06,
        "cache_read_input_token_cost": 5e-07,
        "output_cost_per_token": 3e-05,
        "input_cost_per_token_above_272k_tokens": 1e-05,
        "cache_read_input_token_cost_above_272k_tokens": 1e-06,
        "output_cost_per_token_above_272k_tokens": 4.5e-05,
    },
    "gpt-5.6-terra": {
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 2e-07,
        "output_cost_per_token": 1.2e-05,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "cache_read_input_token_cost_above_272k_tokens": 4e-07,
        "output_cost_per_token_above_272k_tokens": 1.8e-05,
    },
    "gpt-5.6-luna": {
        "input_cost_per_token": 2e-07,
        "cache_read_input_token_cost": 2e-08,
        "output_cost_per_token": 1.2e-06,
        "input_cost_per_token_above_272k_tokens": 4e-07,
        "cache_read_input_token_cost_above_272k_tokens": 4e-08,
        "output_cost_per_token_above_272k_tokens": 1.8e-06,
    },
    # No cache_creation field: the Codex cost kernel never reads one, so
    # carrying LiteLLM's would only give `diff_pricing` a value to compare.
    "gpt-5.5-cyber": {
        # Adopted from LiteLLM's OpenAI-provider card; since confirmed by
        # OpenAI's pricing page (2026-11-05, #989). Neither source publishes
        # long-context rates for this ID, unlike LiteLLM's 5.6 successor card
        # (OpenAI's page shows dashes for both).
        "input_cost_per_token": 1.25e-05,
        "cache_read_input_token_cost": 1.25e-06,
        "output_cost_per_token": 7.5e-05,
    },
    "gpt-5.6-cyber": {
        "input_cost_per_token": 1.25e-05,
        "cache_read_input_token_cost": 1.25e-06,
        "output_cost_per_token": 7.5e-05,
        "input_cost_per_token_above_272k_tokens": 2.5e-05,
        "cache_read_input_token_cost_above_272k_tokens": 2.5e-06,
        "output_cost_per_token_above_272k_tokens": 1.125e-04,
    },
    "gpt-6-astra": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6-astra
        # Standard $10.00/M input, $1.00/M cached input, $50.00/M output;
        # above 272K input, rates are 2x input/cache and 1.5x output.
        "input_cost_per_token": 1e-05,
        "cache_read_input_token_cost": 1e-06,
        "output_cost_per_token": 5e-05,
        "input_cost_per_token_above_272k_tokens": 2e-05,
        "cache_read_input_token_cost_above_272k_tokens": 2e-06,
        "output_cost_per_token_above_272k_tokens": 7.5e-05,
    },
    "gpt-6-sol": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6-sol
        # Standard $2.00/M input, $0.20/M cached input, $10.00/M output;
        # above 272K input, rates are 2x input/cache and 1.5x output.
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 2e-07,
        "output_cost_per_token": 1e-05,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "cache_read_input_token_cost_above_272k_tokens": 4e-07,
        "output_cost_per_token_above_272k_tokens": 1.5e-05,
    },
    "gpt-6.1-sol": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6.1-sol
        # Standard $2.00/M input, $0.10/M cached input, $10.00/M output;
        # above 272K input, rates are 2x input/cache and 1.5x output.
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 1e-05,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "cache_read_input_token_cost_above_272k_tokens": 2e-07,
        "output_cost_per_token_above_272k_tokens": 1.5e-05,
    },
    "gpt-6-luna": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6-luna
        "input_cost_per_token": 1e-07,
        "cache_read_input_token_cost": 1e-08,
        "output_cost_per_token": 5e-07,
        "input_cost_per_token_above_272k_tokens": 2e-07,
        "cache_read_input_token_cost_above_272k_tokens": 2e-08,
        "output_cost_per_token_above_272k_tokens": 7.5e-07,
    },
    "gpt-6.1-terra": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6.1-terra
        # and /api/docs/pricing (#989). Standard $1.00/M input, $0.05/M cached
        # input (5% of input), $5.00/M output; above 272K input, 2x
        # input/cache and 1.5x output for the full request.
        "input_cost_per_token": 1e-06,
        "cache_read_input_token_cost": 5e-08,
        "output_cost_per_token": 5e-06,
        "input_cost_per_token_above_272k_tokens": 2e-06,
        "cache_read_input_token_cost_above_272k_tokens": 1e-07,
        "output_cost_per_token_above_272k_tokens": 7.5e-06,
    },
    # OpenAI's specialized Standard rates (2026-12-26). Rosalind's
    # promotion runs at least through December 31, 2026.
    "gpt-6-rosalind": {
        "input_cost_per_token": 1e-05,
        "cache_read_input_token_cost": 1e-06,
        "output_cost_per_token": 5e-05,
        "input_cost_per_token_above_272k_tokens": 2e-05,
        "cache_read_input_token_cost_above_272k_tokens": 2e-06,
        "output_cost_per_token_above_272k_tokens": 7.5e-05,
    },
    "gpt-6-astra-law": {
        # Source: https://developers.openai.com/api/docs/pricing (#989), the
        # legal table: $10.00/M input, $1.00/M cached input, $50.00/M output,
        # marked promotional "at least through December 31, 2026" with no
        # successor published. The long-context tier ($20.00 / $2.00 / $75.00
        # above 272K input) was published by 2026-11-17 (#1118) in both the
        # vendor table and LiteLLM; at #989's 2026-11-05 capture neither
        # carried it.
        "input_cost_per_token": 1e-05,
        "cache_read_input_token_cost": 1e-06,
        "output_cost_per_token": 5e-05,
        "input_cost_per_token_above_272k_tokens": 2e-05,
        "cache_read_input_token_cost_above_272k_tokens": 2e-06,
        "output_cost_per_token_above_272k_tokens": 7.5e-05,
    },
    "gpt-6.2-astra": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6.2-astra
        # and /api/docs/pricing (2026-11-17, #1118). Standard $8.00/M input,
        # $0.40/M cached input (5% of input), $40.00/M output; above 272K
        # input, 2x input/cache and 1.5x output for the full request. Fast is
        # 2x the Standard rate for the same context length.
        "input_cost_per_token": 8e-06,
        "cache_read_input_token_cost": 4e-07,
        "output_cost_per_token": 4e-05,
        "input_cost_per_token_above_272k_tokens": 1.6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 8e-07,
        "output_cost_per_token_above_272k_tokens": 6e-05,
    },
    "gpt-6.2-sol": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6.2-sol
        # and /api/docs/pricing (2026-11-17, #1118). Standard $2.00/M input,
        # $0.10/M cached input (5% of input), $10.00/M output; above 272K
        # input, $4.00 / $0.20 / $15.00 for the full request. Fast is 2x.
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 1e-05,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "cache_read_input_token_cost_above_272k_tokens": 2e-07,
        "output_cost_per_token_above_272k_tokens": 1.5e-05,
    },
    "gpt-6.2-astra-law": {
        # Source: https://developers.openai.com/api/docs/pricing (2026-11-17,
        # #1118), the specialized table's Standard tab, the only tier listed:
        # $8.00 / $0.40 / $40.00; above 272K $16.00 / $0.80 / $60.00. OpenAI
        # says promotional pricing "is available at least through December
        # 31, 2026" and publishes no successor, so the only published rate is
        # adopted with no expiry or suppression; a later upstream change
        # surfaces as value drift. Forced fast at 2x is compatibility only.
        "input_cost_per_token": 8e-06,
        "cache_read_input_token_cost": 4e-07,
        "output_cost_per_token": 4e-05,
        "input_cost_per_token_above_272k_tokens": 1.6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 8e-07,
        "output_cost_per_token_above_272k_tokens": 6e-05,
    },
    "gpt-6-cyber": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6-cyber
        # and /api/docs/pricing (2026-11-17, #1118): $20.00/M input, $2.00/M
        # cached input, $100.00/M output; above 272K input $40.00 / $4.00 /
        # $150.00. Requires Daybreak Red access. No Fast tier is published,
        # so forced fast at 2x is compatibility behaviour. The
        # gpt-daybreak-red-latest alias stays on gpt-5.6-cyber.
        "input_cost_per_token": 2e-05,
        "cache_read_input_token_cost": 2e-06,
        "output_cost_per_token": 1e-04,
        "input_cost_per_token_above_272k_tokens": 4e-05,
        "cache_read_input_token_cost_above_272k_tokens": 4e-06,
        "output_cost_per_token_above_272k_tokens": 1.5e-04,
    },
    "gpt-6.3-astra": {
        # Source: https://developers.openai.com/api/docs/models/gpt-6.3-astra
        # and /api/docs/pricing (2026-12-12). Standard $8.00/M input, $0.40/M
        # cached input (5% of input), $40.00/M output; above 272K input,
        # $16.00 / $0.80 / $60.00 for the full request. Fast is 2x the
        # Standard rate for the same context length.
        "input_cost_per_token": 8e-06,
        "cache_read_input_token_cost": 4e-07,
        "output_cost_per_token": 4e-05,
        "input_cost_per_token_above_272k_tokens": 1.6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 8e-07,
        "output_cost_per_token_above_272k_tokens": 6e-05,
    },
    # https://developers.openai.com/api/docs/pricing (2026-12-26).
    # Specialized Standard cards are independent even where rates match.
    # Healthcare publishes Fast at 2x. Cyber and Law use the compatibility
    # multiplier only. Law is promotional through 2027-03-31 and Healthcare
    # at least through 2026-12-31. No successor rates were published.
    "gpt-6.2-cyber": {
        "input_cost_per_token": 4e-05,
        "cache_read_input_token_cost": 2e-06,
        "output_cost_per_token": 0.0002,
        "input_cost_per_token_above_272k_tokens": 8e-05,
        "cache_read_input_token_cost_above_272k_tokens": 4e-06,
        "output_cost_per_token_above_272k_tokens": 0.0003,
    },
    "gpt-6.3-astra-law": {
        "input_cost_per_token": 8e-06,
        "cache_read_input_token_cost": 4e-07,
        "output_cost_per_token": 4e-05,
        "input_cost_per_token_above_272k_tokens": 1.6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 8e-07,
        "output_cost_per_token_above_272k_tokens": 6e-05,
    },
    "gpt-6.3-astra-healthcare": {
        "input_cost_per_token": 8e-06,
        "cache_read_input_token_cost": 4e-07,
        "output_cost_per_token": 4e-05,
        "input_cost_per_token_above_272k_tokens": 1.6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 8e-07,
        "output_cost_per_token_above_272k_tokens": 6e-05,
    },
    "gpt-6.2-astra-healthcare": {
        "input_cost_per_token": 8e-06,
        "cache_read_input_token_cost": 4e-07,
        "output_cost_per_token": 4e-05,
        "input_cost_per_token_above_272k_tokens": 1.6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 8e-07,
        "output_cost_per_token_above_272k_tokens": 6e-05,
    },
    "gpt-6.2-sol-healthcare": {
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 1e-05,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "cache_read_input_token_cost_above_272k_tokens": 2e-07,
        "output_cost_per_token_above_272k_tokens": 1.5e-05,
    },
    "gpt-6-astra-healthcare": {
        "input_cost_per_token": 1e-05,
        "cache_read_input_token_cost": 1e-06,
        "output_cost_per_token": 5e-05,
        "input_cost_per_token_above_272k_tokens": 2e-05,
        "cache_read_input_token_cost_above_272k_tokens": 2e-06,
        "output_cost_per_token_above_272k_tokens": 7.5e-05,
    },
    "gpt-6.1-sol-healthcare": {
        "input_cost_per_token": 2e-06,
        "cache_read_input_token_cost": 1e-07,
        "output_cost_per_token": 1e-05,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "cache_read_input_token_cost_above_272k_tokens": 2e-07,
        "output_cost_per_token_above_272k_tokens": 1.5e-05,
    },
    "gpt-6.1-terra-healthcare": {
        "input_cost_per_token": 1e-06,
        "cache_read_input_token_cost": 5e-08,
        "output_cost_per_token": 5e-06,
        "input_cost_per_token_above_272k_tokens": 2e-06,
        "cache_read_input_token_cost_above_272k_tokens": 1e-07,
        "output_cost_per_token_above_272k_tokens": 7.5e-06,
    },
    "gpt-6-luna-healthcare": {
        "input_cost_per_token": 1e-07,
        "cache_read_input_token_cost": 1e-08,
        "output_cost_per_token": 5e-07,
        "input_cost_per_token_above_272k_tokens": 2e-07,
        "cache_read_input_token_cost_above_272k_tokens": 2e-08,
        "output_cost_per_token_above_272k_tokens": 7.5e-07,
    },
    # ── Issue #123: full gpt-5.x LiteLLM sync (2026-05-30 snapshot) ──
    # Exact model_prices_and_context_window.json values for every
    # openai-provider gpt-5* model `pricing-check`'s scope flags but the
    # curated set above didn't carry (bare/dated/-chat/-pro/-mini/-nano/
    # -search variants). The four *-pro models omit cache_read upstream; we
    # set it to input_cost_per_token / 4 (the documented LiteLLM cache
    # fallback) so the table stays well-formed and cached-input turns price.
    "gpt-5-2025-08-07": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5-chat": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5-chat-latest": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5-mini": {
        "input_cost_per_token": 2.5e-07,
        "cache_read_input_token_cost": 2.5e-08,
        "output_cost_per_token": 2e-06,
    },
    "gpt-5-mini-2025-08-07": {
        "input_cost_per_token": 2.5e-07,
        "cache_read_input_token_cost": 2.5e-08,
        "output_cost_per_token": 2e-06,
    },
    "gpt-5-nano": {
        "input_cost_per_token": 5e-08,
        "cache_read_input_token_cost": 5e-09,
        "output_cost_per_token": 4e-07,
    },
    "gpt-5-nano-2025-08-07": {
        "input_cost_per_token": 5e-08,
        "cache_read_input_token_cost": 5e-09,
        "output_cost_per_token": 4e-07,
    },
    "gpt-5-pro": {
        # *-pro: LiteLLM omits cache_read; input/4 documented fallback.
        "input_cost_per_token": 1.5e-05,
        "cache_read_input_token_cost": 3.75e-06,
        "output_cost_per_token": 0.00012,
    },
    "gpt-5-pro-2025-10-06": {
        # *-pro: LiteLLM omits cache_read; input/4 documented fallback.
        "input_cost_per_token": 1.5e-05,
        "cache_read_input_token_cost": 3.75e-06,
        "output_cost_per_token": 0.00012,
    },
    "gpt-5-search-api": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5-search-api-2025-10-14": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5.1": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5.1-2025-11-13": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5.1-chat-latest": {
        "input_cost_per_token": 1.25e-06,
        "cache_read_input_token_cost": 1.25e-07,
        "output_cost_per_token": 1e-05,
    },
    "gpt-5.2-2025-12-11": {
        "input_cost_per_token": 1.75e-06,
        "cache_read_input_token_cost": 1.75e-07,
        "output_cost_per_token": 1.4e-05,
    },
    "gpt-5.2-chat-latest": {
        "input_cost_per_token": 1.75e-06,
        "cache_read_input_token_cost": 1.75e-07,
        "output_cost_per_token": 1.4e-05,
    },
    "gpt-5.2-pro": {
        # *-pro: LiteLLM omits cache_read; input/4 documented fallback.
        "input_cost_per_token": 2.1e-05,
        "cache_read_input_token_cost": 5.25e-06,
        "output_cost_per_token": 0.000168,
    },
    "gpt-5.2-pro-2025-12-11": {
        # *-pro: LiteLLM omits cache_read; input/4 documented fallback.
        "input_cost_per_token": 2.1e-05,
        "cache_read_input_token_cost": 5.25e-06,
        "output_cost_per_token": 0.000168,
    },
    "gpt-5.3-chat-latest": {
        "input_cost_per_token": 1.75e-06,
        "cache_read_input_token_cost": 1.75e-07,
        "output_cost_per_token": 1.4e-05,
    },
    "gpt-5.4-2026-03-05": {
        "input_cost_per_token": 2.5e-06,
        "cache_read_input_token_cost": 2.5e-07,
        "output_cost_per_token": 1.5e-05,
        "input_cost_per_token_above_272k_tokens": 5e-06,
        "cache_read_input_token_cost_above_272k_tokens": 5e-07,
        "output_cost_per_token_above_272k_tokens": 2.25e-05,
    },
    "gpt-5.4-mini-2026-03-17": {
        "input_cost_per_token": 7.5e-07,
        "cache_read_input_token_cost": 7.5e-08,
        "output_cost_per_token": 4.5e-06,
    },
    "gpt-5.4-nano": {
        "input_cost_per_token": 2e-07,
        "cache_read_input_token_cost": 2e-08,
        "output_cost_per_token": 1.25e-06,
    },
    "gpt-5.4-nano-2026-03-17": {
        "input_cost_per_token": 2e-07,
        "cache_read_input_token_cost": 2e-08,
        "output_cost_per_token": 1.25e-06,
    },
    "gpt-5.4-pro": {
        "input_cost_per_token": 3e-05,
        "cache_read_input_token_cost": 3e-06,
        "output_cost_per_token": 0.00018,
        "input_cost_per_token_above_272k_tokens": 6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 6e-06,
        "output_cost_per_token_above_272k_tokens": 0.00027,
    },
    "gpt-5.4-pro-2026-03-05": {
        "input_cost_per_token": 3e-05,
        "cache_read_input_token_cost": 3e-06,
        "output_cost_per_token": 0.00018,
        "input_cost_per_token_above_272k_tokens": 6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 6e-06,
        "output_cost_per_token_above_272k_tokens": 0.00027,
    },
    "gpt-5.5-2026-04-23": {
        "input_cost_per_token": 5e-06,
        "cache_read_input_token_cost": 5e-07,
        "output_cost_per_token": 3e-05,
        "input_cost_per_token_above_272k_tokens": 1e-05,
        "cache_read_input_token_cost_above_272k_tokens": 1e-06,
        "output_cost_per_token_above_272k_tokens": 4.5e-05,
    },
    "gpt-5.5-pro": {
        "input_cost_per_token": 3e-05,
        "cache_read_input_token_cost": 3e-06,
        "output_cost_per_token": 0.00018,
        "input_cost_per_token_above_272k_tokens": 6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 6e-06,
        "output_cost_per_token_above_272k_tokens": 0.00027,
    },
    "gpt-5.5-pro-2026-04-23": {
        "input_cost_per_token": 3e-05,
        "cache_read_input_token_cost": 3e-06,
        "output_cost_per_token": 0.00018,
        "input_cost_per_token_above_272k_tokens": 6e-05,
        "cache_read_input_token_cost_above_272k_tokens": 6e-06,
        "output_cost_per_token_above_272k_tokens": 0.00027,
    },
}

_unknown_codex_model_warnings: set[str] = set()

# Upstream ccusage-codex maps unknown Codex model names to `gpt-5` pricing
# and marks them isFallback: true. We mirror that behavior so cost figures
# match what a user would see with `ccusage-codex` on the same JSONL data.
# Behavior matches LEGACY_FALLBACK_MODEL in upstream ccusage-codex — both
# tools fall back to gpt-5 pricing for unknown model names so output remains
# directly comparable.
CODEX_LEGACY_FALLBACK_MODEL = "gpt-5"

# Runtime identifiers without their own rate card normalize here so pricing
# drift retains one source of truth per card. OpenAI's live pricing page states
# that ``daybreak-blue-latest`` currently points to ``gpt-5.6-sol`` and inherits
# the underlying model's pricing; Codex emits the prefixed runtime identifier
# retained below. OpenAI's models page lists the bare ``gpt-5.6`` identifier as
# an alias of ``gpt-5.6-sol`` too, so it resolves here rather than duplicating
# Sol's rates (#643) — its intentional absence from CODEX_MODEL_PRICING is
# covered by a model-only PRICING_DRIFT_ALLOWLIST entry.
# ``codex-auto-review`` is the hidden Guardian model and maps to the model
# current when it appeared, covering every retained event observed for issue
# #535. ``gpt-5.5-cyber-preview`` (#989) is an INFERRED pricing equivalence,
# not a vendor-declared alias: OpenAI publishes nothing for the identifier
# (third-party press ties it to GPT-5.5-Cyber's limited preview), LiteLLM
# prices it with cost fields
# identical to ``gpt-5.5-cyber`` (observed 2026-11-05), and OpenAI lists that
# card. Its model-only PRICING_DRIFT_ALLOWLIST entry covers the omission.
CODEX_MODEL_ALIASES: dict[str, str] = {
    "codex-auto-review": "gpt-5.5",
    "gpt-5.5-cyber-preview": "gpt-5.5-cyber",
    "gpt-5.6": "gpt-5.6-sol",
    "gpt-daybreak-blue-latest": "gpt-5.6-sol",
    "gpt-daybreak-red-latest": "gpt-5.6-cyber",
}

# Per-model fast-tier price multipliers, ported from ryoppippi/ccusage
# fast-multiplier-overrides.json ("exact" map — Codex/gpt entries only; the
# upstream claude-opus-* entries are for ccusage's Claude adapter and never
# price Codex models). Any fast-tier model NOT listed falls back to
# CODEX_FAST_MULTIPLIER_FALLBACK — upstream's `fast_multiplier == 1.0 → 2.0`
# rule in adapter/codex/report.rs:calculate_codex_model_cost.
CODEX_FAST_MULTIPLIER_OVERRIDES: dict[str, float] = {
    "gpt-5.5": 2.5,
    "gpt-5.4": 2.0,
    "gpt-5.3-codex": 2.0,
}
CODEX_FAST_MULTIPLIER_FALLBACK = 2.0


def _codex_fast_multiplier(model: str) -> float:
    """Fast-tier price multiplier for a Codex model (standard tier = 1.0)."""
    snapshot = current_pricing_snapshot()
    return snapshot.fast_multipliers["codex"].get(
        _canonical_codex_model(model),
        snapshot.fast_multipliers["codex_fallback"],
    )


def _canonical_codex_model(model: str) -> str:
    """Return the priced model name for a known Codex runtime alias."""
    return current_pricing_snapshot().aliases.get(model, model)


def codex_entry_speed(selector: str, service_tier: str | None) -> str:
    """Resolve a report selector against this request's normalized evidence."""
    if selector == "auto":
        return "fast" if service_tier == "fast" else "standard"
    if selector not in ("standard", "fast"):
        raise ValueError(f"invalid Codex speed selector {selector!r}")
    return selector


def _require_codex_speed(speed: str) -> None:
    if speed not in ("standard", "fast"):
        raise ValueError("Codex pricing requires a resolved standard or fast speed")


def _resolve_codex_pricing(model: str) -> tuple[dict[str, Any] | None, bool]:
    """Return (pricing_dict, is_fallback).

    Returns (entry, False) when the model has a direct pricing entry or a known
    canonical alias. Returns (gpt-5-entry, True) when the model is unknown —
    matches upstream's LEGACY_FALLBACK_MODEL semantics. Returns (None, True)
    only if the fallback model itself is missing from the pricing dict
    (programming error; warn once).
    """
    snapshot = current_pricing_snapshot()
    direct = snapshot.codex_pricing.get(_canonical_codex_model(model))
    if direct is not None:
        return direct, False
    fallback = snapshot.codex_pricing.get(snapshot.fallback_model)
    return fallback, True


def _is_codex_fallback(model: str) -> bool:
    """True iff `model` would resolve via the LEGACY_FALLBACK_MODEL path."""
    return (_canonical_codex_model(model)
            not in current_pricing_snapshot().codex_pricing)


def _resolve_model_pricing(model: str, warn: bool = True) -> dict[str, Any] | None:
    """Look up pricing for a model name. Returns None if unknown.

    `warn=True` (default) emits a one-shot `[cost] unknown model` stderr warning
    on a miss — correct for cost computation. Detection-only callers (e.g. the
    doctor pricing-coverage scan, whose whole job is to find unpriced models)
    pass `warn=False` so they don't fire the cost-engine warning as a side
    effect, and don't poison `_unknown_model_warnings` (which would suppress a
    later genuine cost-path warning for the same model).
    """
    table = current_pricing_snapshot().claude_pricing
    pricing = table.get(model)
    if pricing is not None:
        return pricing
    stripped = _strip_anthropic_model_prefix(model)
    if stripped != model:
        pricing = table.get(stripped)
        if pricing is not None:
            return pricing
    if warn and model not in _unknown_model_warnings:
        _unknown_model_warnings.add(model)
        _eprint(f"[cost] unknown model, treating cost as $0: {model}")
    return None


def claude_usage_dict(*, cache_1h_tokens, speed, input_tokens=0, output_tokens=0,
                      cache_creation_tokens=0, cache_read_tokens=0, **extra) -> dict:
    """Canonical usage dict for `_calculate_entry_cost` (#195).

    `cache_1h_tokens` and `speed` are REQUIRED keywords: a site that forgets
    either raises
    TypeError instead of silently pricing every 1-hour cache write at the
    5-minute rate. Pass an explicit None for a genuinely unknown or synthetic
    split — that reads as a deliberate declaration at the call site.

    None OMITS the key entirely, which is the exact sentinel
    `_calculate_entry_cost` branches on for "price as before #195".
    """
    usage = {
        "input_tokens": input_tokens or 0,
        "output_tokens": output_tokens or 0,
        "cache_creation_input_tokens": cache_creation_tokens or 0,
        "cache_read_input_tokens": cache_read_tokens or 0,
    }
    if cache_1h_tokens is not None:
        usage["cache_creation_1h_input_tokens"] = int(cache_1h_tokens)
    if speed is not None:
        usage["speed"] = speed
    usage.update(extra)
    return usage


def _finite_positive_rate(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _utc_instant(value) -> "dt.datetime | None":
    """The instant of a request time: a ``datetime`` or the ISO text the stores
    hold, naive meaning UTC. None when it is missing or cannot be read."""
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, dt.datetime):
        return None
    if value.utcoffset() is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


@functools.lru_cache(maxsize=8)
def _parse_premium_end(text: str) -> "dt.datetime | None":
    """The instant a card's end names, or None when it is not a time with an
    offset. Cached: this is on the pricing path of every request on a dated
    card."""
    try:
        end = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if end.utcoffset() is None else end


def _whole_request_end_problem(card, tier) -> "str | None":
    """Why the card's end is malformed, or None: it must be ISO text with an
    offset, and it must end a tier (#1231)."""
    key = CLAUDE_WHOLE_REQUEST_ENDS_KEY
    if key not in card:
        return None
    end = card[key]
    if not isinstance(end, str) or _parse_premium_end(end) is None:
        return f"{key} must be an ISO time with an offset (got {end!r})"
    if tier is None:
        return f"{key} needs a whole-request tier to end"
    return None


def _is_whole_request_card(card) -> bool:
    """True when ``card`` declares (or half-declares) a whole-request tier: it
    carries the marker, an end or any ``_above_`` field, recognised or not.
    This is on every Claude request's pricing path, so a flat card costs one
    set operation and only a card that fails it is scanned."""
    if CLAUDE_FLAT_CARD_FIELDS.issuperset(card):
        return False
    return (CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY in card
            or CLAUDE_WHOLE_REQUEST_ENDS_KEY in card
            or any(_CLAUDE_TIER_FIELD_MARK in k for k in card))


def _whole_request_marker_tier(card) -> "int | None":
    """The tier the card's marker names, or None when it names none."""
    marker = card.get(CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY)
    if (isinstance(marker, int) and not isinstance(marker, bool)
            and marker in CLAUDE_WHOLE_REQUEST_TIERS):
        return marker
    return None


def _unrecognised_whole_request_fields(card) -> list:
    return sorted(k for k in card if _CLAUDE_TIER_FIELD_MARK in k
                  and k not in _CLAUDE_PREMIUM_RATE_FIELDS)


def _declared_whole_request_tier(card) -> "int | None":
    """The tier a (possibly malformed) declaration is judged against.

    The marker's when it names one; otherwise the lowest tier one of whose
    premium rates is present; otherwise the tier whose suffix an unrecognised
    field ends with; otherwise None.
    """
    tier = _whole_request_marker_tier(card)
    if tier is not None:
        return tier
    for threshold, (_suffix, fields) in sorted(
            CLAUDE_WHOLE_REQUEST_TIERS.items()):
        if any(premium in card for _base, premium in fields):
            return threshold
    unrecognised = _unrecognised_whole_request_fields(card)
    for threshold, (suffix, _fields) in sorted(
            CLAUDE_WHOLE_REQUEST_TIERS.items()):
        if any(k.endswith(suffix) for k in unrecognised):
            return threshold
    return None


def _mixed_whole_request_fields(card, tier) -> list:
    """The premium rates ``card`` carries that belong to another tier."""
    own = ({premium for _base, premium in CLAUDE_WHOLE_REQUEST_TIERS[tier][1]}
           if tier is not None else set())
    return sorted(k for k in card
                  if k in _CLAUDE_PREMIUM_RATE_FIELDS and k not in own)


def claude_whole_request_declaration_problems(card) -> list:
    """Every reason ``card``'s whole-request declaration is malformed (#929).

    ``[]`` for a flat card (`_is_whole_request_card` is false) and for a
    well-formed declaration. Shared by the selector and
    ``check_table_shapes`` so the two can never disagree about what is well
    formed: an integer marker that names a tier, the four base rates, that
    tier's four premium rates, each finite and positive, no other ``_above_``
    field, and, when the tier has an end, a readable one (#1231). A base rate
    that is present but zero is not a problem
    here; provenance judges it per entry.
    """
    if not _is_whole_request_card(card):
        return []
    problems = []
    key = CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY
    tier = _declared_whole_request_tier(card)
    if key not in card:
        problems.append(f"missing {key}")
    elif _whole_request_marker_tier(card) is None:
        if tier is None:
            wanted = "one of " + ", ".join(
                str(t) for t in sorted(CLAUDE_WHOLE_REQUEST_TIERS))
        else:
            wanted = (f"the integer {tier} the "
                      f"{CLAUDE_WHOLE_REQUEST_TIERS[tier][0]} fields name")
        problems.append(f"{key} must be {wanted} (got {card[key]!r})")
    for base in _CLAUDE_BASE_RATE_FIELDS:
        if base not in card:
            problems.append(f"missing {base}")
    if tier is not None:
        for _base, premium in CLAUDE_WHOLE_REQUEST_TIERS[tier][1]:
            if premium not in card:
                problems.append(f"missing {premium}")
            elif not _finite_positive_rate(card[premium]):
                problems.append(
                    f"{premium} not a finite positive number "
                    f"({card[premium]!r})")
    mixed = _mixed_whole_request_fields(card, tier)
    if mixed:
        problems.append("mixes whole-request tiers: " + ", ".join(mixed))
    unrecognised = _unrecognised_whole_request_fields(card)
    if unrecognised:
        problems.append("unrecognised tier fields: "
                        + ", ".join(unrecognised))
    end_problem = _whole_request_end_problem(card, tier)
    if end_problem:
        problems.append(end_problem)
    return problems


def _select_claude_request_card(card, *, input_tokens, cache_creation_tokens,
                                cache_read_tokens, prompt_tokens_for_tier=None,
                                request_at, speed):
    """The card that prices ONE request (#929). Pure: never writes ``card``.

    A flat card (`_is_whole_request_card` is false) is returned unchanged (the
    same object) without reading a count. Any other card must be a well-formed
    declaration, or this raises ``ValueError``. Its prompt is
    ``prompt_tokens_for_tier`` when given (a caller pricing a synthetic subset
    of a real request), else input + FLAT cache creation + cache read; output
    and the 1h sub-split never count. At or under the threshold the stored card
    itself is returned; over it, a NEW dict whose four base slots hold the
    premium rates and which carries neither the marker, an end nor any tier
    field.

    A tier with an end (Claude 4.6, #1231) applies only to a request made
    strictly before it, and never to fast mode, which had no long-context
    premium; any other long request gets the stored card. ``request_at`` is the
    accounting row's own time, a ``datetime`` or ISO text, or None for a time
    that is unknown, which selects the stored card. It is required, so that a
    caller cannot forget it silently. A card without an end ignores both.
    """
    if not _is_whole_request_card(card):
        return card
    problems = claude_whole_request_declaration_problems(card)
    if problems:
        raise ValueError("malformed whole-request pricing declaration: "
                         + "; ".join(problems))
    if prompt_tokens_for_tier is None:
        prompt = ((input_tokens or 0) + (cache_creation_tokens or 0)
                  + (cache_read_tokens or 0))
    else:
        prompt = prompt_tokens_for_tier
    threshold = card[CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY]
    if prompt <= threshold:
        return card
    ends_at = card.get(CLAUDE_WHOLE_REQUEST_ENDS_KEY)
    if ends_at is not None:
        at = None if speed == "fast" else _utc_instant(request_at)
        if at is None or at >= _parse_premium_end(ends_at):
            return card
    selected = {k: v for k, v in card.items()
                if k not in (CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY,
                             CLAUDE_WHOLE_REQUEST_ENDS_KEY)
                and _CLAUDE_TIER_FIELD_MARK not in k}
    for base, premium in CLAUDE_WHOLE_REQUEST_TIERS[threshold][1]:
        selected[base] = card[premium]
    return selected


def _whole_request_cache_create_cost(card, flat, h_raw) -> float:
    """Cache-creation USD by the direct form: flat arithmetic on the selected
    card (#929 spec §5), never the band partition of `_cache_create_cost`,
    which is not float-identical to it."""
    if flat <= 0:
        return 0.0
    rate_5m = card.get("cache_creation_input_token_cost", 0.0)
    h = 0 if h_raw is None else max(0, min(int(h_raw), flat))
    if h == 0:
        return flat * rate_5m
    rate_1h = (card.get("input_cost_per_token", 0.0)
               * current_pricing_snapshot().cache_write_1h_multiplier)
    return (flat - h) * rate_5m + h * rate_1h


def _cache_create_cost(pricing: dict, flat: int, h_raw) -> float:
    """USD for one entry's cache-CREATION tokens, priced by TTL (#195): the
    compatibility form, for a request billed at its card's base rates.

    `flat` is the authoritative total (`cache_creation_input_tokens`); `h_raw`
    is the 1-hour portion or None when the split is unknown. The 5-minute
    quantity is the REMAINDER (flat - h), never the stored 5m column, so
    priced tokens always equal `cache_create_tokens` and a breakdown that
    disagrees with the flat total cannot bill tokens at $0.

    Both sides of the band edge price at the same rate (#930). The partition
    stays only because it is not float-identical to the direct form, and every
    amount already reported from a flat card came from it.
    """
    if flat <= 0:
        return 0.0
    r5m = pricing.get("cache_creation_input_token_cost", 0.0)
    h = 0 if h_raw is None else max(0, min(int(h_raw), flat))
    if h == 0:
        # Split unknown (pre-#195 row / no breakdown) OR genuinely all-5m.
        # This early return is the byte-stability guarantee, not an
        # optimization: the proportional form below is NOT float-identical to
        # the single multiplication (#195 gate P1-2).
        return flat * r5m

    snapshot = current_pricing_snapshot()
    threshold = snapshot.tier_thresholds["claude"]
    below = min(flat, threshold)
    above = max(0, flat - threshold)
    frac = h / flat
    r1h = (pricing.get("input_cost_per_token", 0.0)
           * snapshot.cache_write_1h_multiplier)
    return ((below * frac) * r1h + (above * frac) * r1h
            + (below * (1 - frac)) * r5m + (above * (1 - frac)) * r5m)


def _calculate_entry_cost(
    model: str,
    usage: dict[str, Any],
    mode: str = "auto",
    cost_usd: float | None = None,
    *,
    prompt_tokens_for_tier: int | None = None,
    request_at: "dt.datetime | str | None",
) -> float:
    """Calculate USD cost for a single API call entry.

    ``prompt_tokens_for_tier`` only feeds whole-request card selection (#929):
    a caller pricing a synthetic subset of a real request passes that
    request's real prompt total so the subset bills at the request's card.

    ``request_at`` is REQUIRED (#1231): the time of the accounting row being
    priced, which decides whether a retired Claude 4.6 tier applied. It is a
    keyword of its own, never a key of ``usage``, which `--debug` prints. An
    explicit None declares the time unknown and prices at the stored card.
    """
    if mode == "display":
        return cost_usd if cost_usd is not None else 0.0
    if mode == "auto" and cost_usd is not None:
        return cost_usd

    pricing = _resolve_model_pricing(model)
    if pricing is None:
        return 0.0
    # #929 / #930: a whole-request card selects ONE card for this request, and
    # every class below bills at that card's rates. A flat card skips selection
    # (the selector would return it unchanged anyway).
    direct_creation = False
    if _is_whole_request_card(pricing):
        stored = pricing
        pricing = _select_claude_request_card(
            stored,
            input_tokens=usage.get("input_tokens", 0),
            cache_creation_tokens=usage.get("cache_creation_input_tokens", 0),
            cache_read_tokens=usage.get("cache_read_input_tokens", 0),
            prompt_tokens_for_tier=prompt_tokens_for_tier,
            request_at=request_at,
            speed=usage.get("speed"),
        )
        # The two cache-creation forms can differ by an ULP or two. A premium
        # card and Haiku 5.5's base card take the direct one; a request on the
        # base card of a 200K tier (Sonnet 4/4.5, Claude 4.6) keeps the form its
        # reported amounts came from.
        direct_creation = (
            pricing is not stored
            or stored[CLAUDE_WHOLE_REQUEST_THRESHOLD_KEY]
            == _CLAUDE_DIRECT_BASE_CREATION_THRESHOLD)

    def _priced(tokens: int, rate_key: str) -> float:
        if tokens <= 0:
            return 0.0
        return tokens * pricing.get(rate_key, 0.0)

    input_cost = _priced(usage.get("input_tokens", 0), "input_cost_per_token")
    output_cost = _priced(
        usage.get("output_tokens", 0), "output_cost_per_token")
    # The flat count is passed RAW, as the pre-#195 code passed it. Coercing it
    # here would be an unflagged behavior change in both directions: `int()`
    # truncates a fractional count, and it would newly ACCEPT a numeric string
    # that the `<= 0` guard used to reject. Neither form needs it — every use
    # of `flat` is arithmetic or comparison, and the `h_raw` side does its own
    # `int()` inside the clamp (which IS load-bearing there:
    # `min(int(h_raw), flat)` is what pins the 1h portion to whole tokens).
    create_cost = (_whole_request_cache_create_cost if direct_creation
                   else _cache_create_cost)
    cache_create_cost = create_cost(
        pricing,
        usage.get("cache_creation_input_tokens", 0),
        usage.get("cache_creation_1h_input_tokens"),
    )
    cache_read_cost = _priced(
        usage.get("cache_read_input_tokens", 0), "cache_read_input_token_cost")
    total = input_cost + output_cost + cache_create_cost + cache_read_cost
    if usage.get("speed") == "fast":
        multiplier = _claude_fast_multiplier(model)
        if multiplier != 1.0:
            return total * multiplier
    return total


def _warn_unknown_codex_model(model: str) -> None:
    """One-shot stderr warning for a Codex model absent from the pricing dict."""
    if model in _unknown_codex_model_warnings:
        return
    _unknown_codex_model_warnings.add(model)
    _eprint(f"[codex] unknown model, using gpt-5 fallback pricing (isFallback=true): {model}")


def _calculate_codex_entry_cost(
    model: str,
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
    reasoning_output_tokens: int,
    speed: str = "standard",
) -> float:
    """Compute USD cost for one Codex `token_count` event.

    Token-field semantics (LiteLLM convention, matched by upstream ccusage-codex):
      - input_tokens INCLUDES cached_input_tokens (cached is a subset).
      - output_tokens INCLUDES reasoning_output_tokens (reasoning is a subset).
    Cost formula:
      non_cached_input = max(0, input_tokens - cached_input_tokens)
      cost = non_cached_input * input_cost_per_token
           + cached_input_tokens * cache_read_input_token_cost
           + output_tokens * output_cost_per_token
    The reasoning_output_tokens parameter is accepted for API stability but
    not used directly — its contribution is already billed inside output_tokens.

    A request with more than 272k inclusive input tokens uses the long-context
    rates for its entire request, including cached input and output. The
    corresponding _above_272k_tokens key must be present in the pricing entry.
    """
    _require_codex_speed(speed)
    del reasoning_output_tokens  # already billed inside output_tokens
    pricing, is_fallback = _resolve_codex_pricing(model)
    if pricing is None:
        # Only possible if CODEX_LEGACY_FALLBACK_MODEL itself is missing — treat as
        # $0 to avoid crashing; a programming error we want to notice.
        _warn_unknown_codex_model(model)
        return 0.0
    if is_fallback:
        _warn_unknown_codex_model(model)  # one-shot per unique model name

    long_context = input_tokens > current_pricing_snapshot().tier_thresholds["codex"]

    def _tiered(tokens: int, base_key: str, tiered_key: str) -> float:
        if tokens <= 0:
            return 0.0
        base_rate = pricing.get(base_key, 0.0)
        if not base_rate:
            return 0.0
        tiered_rate = pricing.get(tiered_key)
        rate = tiered_rate if long_context and tiered_rate is not None else base_rate
        return tokens * rate

    non_cached_input = max(0, input_tokens - cached_input_tokens)

    input_cost = _tiered(
        non_cached_input,
        "input_cost_per_token",
        "input_cost_per_token_above_272k_tokens",
    )
    cached_input_cost = _tiered(
        cached_input_tokens,
        "cache_read_input_token_cost",
        "cache_read_input_token_cost_above_272k_tokens",
    )
    output_cost = _tiered(
        output_tokens,
        "output_cost_per_token",
        "output_cost_per_token_above_272k_tokens",
    )
    base = input_cost + cached_input_cost + output_cost
    if speed == "fast":
        base *= _codex_fast_multiplier(model)
    return base


def codex_cache_saved_usd(
    model: str, input_tokens: int, cached_input_tokens: int, speed: str,
) -> float:
    """The dashboard cache report's saving for one Codex event (#862 T10).

    Codex input is cache-inclusive, so the cached part is clamped to the
    input, and OpenAI charges no cache-write premium: the saving is the
    uncached-versus-cached input price difference of the cached tokens, on the
    whole request's (long-context) tier, times the fast multiplier at the
    fast speed. The one implementation the cold report and the read-model
    projector's per-entry kernel share; ``model`` is the report's spelling
    (``"unknown"`` for an empty model).
    """
    _require_codex_speed(speed)
    cached_tokens = min(input_tokens, cached_input_tokens)
    long_context = input_tokens > int(CODEX_TIERED_THRESHOLD)
    pricing, _is_fallback = _resolve_codex_pricing(model)
    pricing = pricing or {}

    def _tiered(tokens: int, base: str, above: str) -> float:
        if tokens <= 0:
            return 0.0
        base_rate = float(pricing.get(base, 0.0) or 0.0)
        above_rate = pricing.get(above)
        rate = (float(above_rate) if long_context and above_rate is not None
                else base_rate)
        return tokens * rate

    uncached_counterfactual = _tiered(
        cached_tokens, "input_cost_per_token",
        "input_cost_per_token_above_272k_tokens")
    cached_actual = _tiered(
        cached_tokens, "cache_read_input_token_cost",
        "cache_read_input_token_cost_above_272k_tokens")
    multiplier = _codex_fast_multiplier(model) if speed == "fast" else 1.0
    return max(0.0, uncached_counterfactual - cached_actual) * multiplier


def _short_model_name(model: str) -> str:
    """Shorten model name for display: 'claude-opus-4-6' -> 'opus-4-6'."""
    name = model
    # Strip 'claude-' prefix
    if name.startswith("claude-"):
        name = name[len("claude-"):]
    # Strip date suffixes like '-20251001'
    if re.match(r".*-\d{8}$", name):
        name = name[:-9]
    return name


# ---------------------------------------------------------------------------
# Antigravity (#1144 S1, spec §6.9): dated API-equivalent cards.
#
# Antigravity cost is a dated API-equivalent LIST price, never a subscription
# charge. Every card is an immutable, time-bounded rate set in USD per 1M
# tokens, held as an exact ``Decimal`` with at most three decimals, so a
# call's cost is the exact integer nano-USD sum Σ tokens × (rate × 1000).
#
# Boundaries are UTC instants. A boundary the evidence states only as a
# calendar date D (no time zone) becomes the ambiguity window
# [D−1 10:00Z, D 12:00Z): every instant at which D begins in SOME civil
# zone, UTC+14 to UTC−12. No zone is assumed; a call inside a window is
# unpriced (``no_dated_price``, detail ``ambiguous_effective_time``). A
# change bracketed only by two snapshots keeps each evidence instant on its
# own card. The table is transcribed from spec §6.9.2; its tests transcribe
# the same literal values independently and never import this table.
#
# `price_antigravity_attempt` is the ONLY pricing path: reports, analytics,
# share, Cache Report, explain, the projector and `pricing-check` all call
# it, and none normalizes a model or checks a relation itself.

from decimal import Decimal
from typing import NamedTuple

ANTIGRAVITY_PRICING_SNAPSHOT_DATE = "2026-12-30"
#: Open-ended cards are admitted strictly before this instant:
#: ANTIGRAVITY_PRICING_SNAPSHOT_DATE at 00:00Z plus 45 days (§6.9.1).
ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF = dt.datetime(
    2027, 2, 13, tzinfo=dt.timezone.utc)
#: One trailing effort suffix is stripped only when the remainder is a card
#: model (§6.9.1 step 2).
ANTIGRAVITY_EFFORT_SUFFIXES = ("-minimal", "-low", "-medium", "-high", "-xhigh")
#: Models whose native token relation (output = thinking + visible; input
#: exclusive of cache read) is verified (§6.8). An explicit name list,
#: independent of the price table: adding or expiring a card never changes
#: verification, and no ``gemini-`` prefix test decides it. It lives here
#: because a pricing pack carries it (#1185); `_lib_antigravity_report` names
#: the same list object, which `install_pricing` changes in place.
ANTIGRAVITY_VERIFIED_RELATION_MODELS = [
    "gemini-helium",
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-4-hydrogen-tiered",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-3.1-pro-preview",
]

AG_REASON_UNRESOLVED = "unresolved_model"
AG_REASON_THIRD_PARTY = "third_party_token_relation_unverified"
AG_REASON_UNKNOWN = "unknown_model"
AG_REASON_UNVERIFIED = "token_relation_unverified"
AG_REASON_NO_DATED_PRICE = "no_dated_price"
AG_REASON_INCOMPLETE = "incomplete_usage"
AG_REASON_CACHE_WRITE = "cache_write_price_unavailable"
#: Every unpriced reason, in the order the Q1 footnote names them.
ANTIGRAVITY_UNPRICED_REASONS = (
    AG_REASON_UNKNOWN, AG_REASON_NO_DATED_PRICE, AG_REASON_UNRESOLVED,
    AG_REASON_THIRD_PARTY, AG_REASON_UNVERIFIED, AG_REASON_INCOMPLETE,
    AG_REASON_CACHE_WRITE,
)
AG_DETAIL_AMBIGUOUS = "ambiguous_effective_time"
AG_DETAIL_GAP = "unevidenced_gap"
AG_DETAIL_STALE = "stale_table"
AG_DETAIL_NO_CARD = "no_card"
AG_DETAIL_NO_TIME = "missing_timestamp"

# Lane bits of a persisted ``lane_presence`` / ``lane_conflict`` mask, in
# `_lib_antigravity_wire.LANES` order (input, output, cache write, cache
# read, thinking, visible). Kept literal so this pure layer imports no
# sibling; tests/test_pricing_check.py pins the agreement.
_AG_PRICED_LANE_BITS = 0b1111  # input | output | cache write | cache read


class AntigravityCard(NamedTuple):
    """One immutable Antigravity price card (§6.9.1).

    A rate card carries ``input``/``output``/``cache_read`` (and optionally
    ``cache_write``); a redirect card carries only ``redirect``, the target
    model priced at the same instant. ``tier`` is the whole-request card used
    when input + cache read exceeds ``tier_threshold`` strictly.
    ``effective_until`` is exclusive; ``None`` is open-ended.
    """

    effective_from: dt.datetime
    effective_until: "dt.datetime | None"
    input: "Decimal | None"
    output: "Decimal | None"
    cache_read: "Decimal | None"
    cache_write: "Decimal | None"
    tier_threshold: "int | None"
    tier: "AntigravityCard | None"
    redirect: "str | None"
    source: str


class AntigravityPrice(NamedTuple):
    """One attempt's price: ``nano_usd`` when priced, else ``reason``.
    ``detail`` carries finer evidence through JSON (such as
    ``ambiguous_effective_time`` or ``stale_table``)."""

    nano_usd: "int | None"
    reason: "str | None"
    detail: "str | None"
    card_id: "str | None"


class ShapeFinding(NamedTuple):
    """One `check_antigravity_table_shapes` violation."""

    model: str
    problem: str


def _ag_utc(text: str) -> dt.datetime:
    value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value.astimezone(dt.timezone.utc)


def _ag_card(start, until, rates, source, *, tier=None, threshold=None):
    i, o, cr = (Decimal(r) for r in rates)
    tier_card = None
    if tier is not None:
        ti, to, tcr = (Decimal(r) for r in tier)
        tier_card = AntigravityCard(
            _ag_utc(start), None if until is None else _ag_utc(until),
            ti, to, tcr, None, None, None, None, source)
    return AntigravityCard(
        _ag_utc(start), None if until is None else _ag_utc(until),
        i, o, cr, None, threshold, tier_card, None, source)


def _ag_redirect(start, until, target, source):
    return AntigravityCard(
        _ag_utc(start), None if until is None else _ag_utc(until),
        None, None, None, None, None, None, target, source)


_AG_CHANGELOG = "aistudio.google.com/docs/changelog snapshot 20261206173217"
_AG_PRO_TIER = ("4.00", "18.00", "0.40")

#: Spec §6.9.2, card by card, synced 2026-12-30 against
#: ai.google.dev/gemini-api/docs/{pricing,changelog}.md.txt and LiteLLM.
#: Rates are input / output / cache read in USD per 1M tokens; no
#: card has a cache-write rate (Google announced 1.25x Gemini 4 cache writes
#: starting 2027-01-12, kept fail-closed via `cache_write=None` until nonzero
#: Antigravity wire cache-write counters and their token relation are observed).
ANTIGRAVITY_MODEL_PRICING: dict = {
    "gemini-helium": (
        _ag_card("2026-12-18T12:00Z", None, ("1.50", "7.50", "0.075"),
                 "ai.google.dev/gemini-api/docs/changelog (2026-12-18 GA); "
                 "pricing page 2026-12-28; LiteLLM f64e6ff320 / 14420b96bf"),
    ),
    "gemini-4-helium": (
        _ag_redirect("2026-12-18T12:00Z", None, "gemini-helium",
                     "Antigravity wire response-model ID for Gemini Helium "
                     "(observed 2026-12-28); routes to gemini-helium"),
    ),
    "gemini-4-hydrogen": (
        _ag_card("2026-11-12T12:00Z", None, ("1.50", "7.50", "0.075"),
                 f"{_AG_CHANGELOG} (2026-11-12 GA); pricing snapshots "
                 "20261114101224, 20261118203248, 20261205115020; LiteLLM 8ba416ab2e"),
    ),
    "gemini-4-hydrogen-tiered": (
        _ag_redirect("2026-11-12T12:00Z", None, "gemini-4-hydrogen",
                     "Antigravity wire response-model ID for tiered Gemini 4 "
                     "Hydrogen (observed 2026-12-30 as "
                     "gemini-4-hydrogen-tiered-high); routes to "
                     "gemini-4-hydrogen"),
    ),
    "gemini-4-neon": (
        _ag_card("2026-11-18T12:00Z", None, ("3.00", "15.00", "0.15"),
                 f"{_AG_CHANGELOG} (2026-11-18 GA); pricing snapshots "
                 "20261118203248 through 20261205115020; LiteLLM bfeaf183ab"),
    ),
    "gemini-4-carbon": (
        _ag_card("2026-11-10T12:00Z", "2026-11-30T10:00Z", ("2.00", "10.00", "0.10"),
                 f"{_AG_CHANGELOG} (2026-11-10 introductory through 2026-11-30); "
                 "pricing snapshots 20261111103953 to 20261126130246; LiteLLM a6b61a2c3b"),
        _ag_card("2026-12-01T05:31:23Z", None, ("4.00", "20.00", "0.20"),
                 f"{_AG_CHANGELOG} (2026-12-01); pricing snapshot 20261201053123; "
                 "LiteLLM 33ed295bd6"),
    ),
    "gemini-4-argon": (
        _ag_card("2026-10-13T12:00Z", "2026-11-30T10:00Z", ("2.00", "10.00", "0.10"),
                 f"{_AG_CHANGELOG} (2026-10-13 GA); pricing snapshots "
                 "20261013161636 to 20261126130246; LiteLLM 9dc6d9a3ee"),
        _ag_card("2026-12-01T12:00Z", "2026-12-14T10:00Z", ("4.00", "20.00", "0.20"),
                 f"{_AG_CHANGELOG} (2026-12-01); pricing snapshot 20261205115020; "
                 "LiteLLM 33ed295bd6"),
        _ag_redirect("2026-12-15T12:00Z", None, "gemini-4-carbon",
                     f"{_AG_CHANGELOG} (2026-12-01: effective 2026-12-15 routes to "
                     "gemini-4-carbon)"),
    ),
    "gemini-3.6-flash": (
        _ag_card("2026-07-21T12:00Z", "2026-08-12T04:23:35.000001Z",
                 ("1.50", "7.50", "0.15"),
                 f"{_AG_CHANGELOG} (2026-07-21 GA); pricing snapshots "
                 "20260722024041 to 20260812042335"),
        _ag_card("2026-08-13T18:11:24Z", "2026-12-31T10:00Z",
                 ("0.75", "3.75", "0.075"),
                 "pricing snapshot 20260813181124 ($0.75 through 2026-12-31), "
                 "20260902163710 onward; LiteLLM main 2026-12-06"),
        _ag_card("2027-01-01T12:00Z", None, ("1.50", "7.50", "0.15"),
                 "pricing snapshot 20260813181124 ($1.50 starting 2027-01-01)"),
    ),
    "gemini-3.7-flash": (
        _ag_card("2026-08-13T12:00Z", "2026-10-07T10:00Z", ("0.75", "3.75", "0.075"),
                 f"{_AG_CHANGELOG} (2026-08-13 GA); pricing snapshot 20260813181124"),
        _ag_redirect("2026-10-08T12:00Z", "2026-12-31T10:00Z", "gemini-3.8-flash",
                     f"{_AG_CHANGELOG} (2026-10-08: routed to gemini-3.8-flash)"),
        _ag_redirect("2027-01-01T12:00Z", None, "gemini-3.8-flash",
                     f"{_AG_CHANGELOG} (2026-10-08: routed to gemini-3.8-flash)"),
    ),
    "gemini-3.8-flash": (
        _ag_card("2026-09-02T12:00Z", "2026-12-31T10:00Z", ("0.75", "3.75", "0.075"),
                 f"{_AG_CHANGELOG} (2026-09-02 GA); pricing snapshot 20260902163710 onward"),
        _ag_card("2027-01-01T12:00Z", None, ("1.50", "7.50", "0.15"),
                 "pricing snapshot 20260902163710 onward ($1.50 starting 2027-01-01)"),
    ),
    "gemini-3.1-pro-preview": (
        _ag_card("2026-02-19T12:00Z", "2026-02-20T11:10:02.000001Z",
                 ("2.00", "12.00", "0.20"),
                 f"{_AG_CHANGELOG} (2026-02-19 release); pricing snapshot 20260220111002",
                 tier=_AG_PRO_TIER, threshold=200_000),
        _ag_card("2026-11-20T10:33:00Z", None, ("2.00", "12.00", "0.20"),
                 "aistudio pricing snapshot 20261120103300",
                 tier=_AG_PRO_TIER, threshold=200_000),
    ),
}


def _ag_amb(start, until, reason=AG_DETAIL_AMBIGUOUS):
    return (_ag_utc(start), _ag_utc(until), reason)


#: Spec §6.9.2's ambiguity intervals ``(from, until, detail)``, ``[from,
#: until)`` in UTC. A call inside one is ``no_dated_price``.
ANTIGRAVITY_PRICING_AMBIGUITY: dict = {
    "gemini-helium": (_ag_amb("2026-12-17T10:00Z", "2026-12-18T12:00Z"),),
    "gemini-4-helium": (_ag_amb("2026-12-17T10:00Z", "2026-12-18T12:00Z"),),
    "gemini-4-hydrogen": (_ag_amb("2026-11-11T10:00Z", "2026-11-12T12:00Z"),),
    "gemini-4-hydrogen-tiered": (_ag_amb("2026-11-11T10:00Z", "2026-11-12T12:00Z"),),
    "gemini-4-neon": (_ag_amb("2026-11-17T10:00Z", "2026-11-18T12:00Z"),),
    "gemini-4-carbon": (
        _ag_amb("2026-11-09T10:00Z", "2026-11-10T12:00Z"),
        _ag_amb("2026-11-30T10:00Z", "2026-12-01T05:31:23Z"),
    ),
    "gemini-4-argon": (
        _ag_amb("2026-10-12T10:00Z", "2026-10-13T12:00Z"),
        _ag_amb("2026-11-30T10:00Z", "2026-12-01T12:00Z"),
        _ag_amb("2026-12-14T10:00Z", "2026-12-15T12:00Z"),
    ),
    "gemini-3.6-flash": (
        _ag_amb("2026-07-20T10:00Z", "2026-07-21T12:00Z"),
        _ag_amb("2026-08-12T04:23:35.000001Z", "2026-08-13T18:11:24Z"),
        _ag_amb("2026-12-31T10:00Z", "2027-01-01T12:00Z"),
    ),
    "gemini-3.7-flash": (
        _ag_amb("2026-08-12T10:00Z", "2026-08-13T12:00Z"),
        _ag_amb("2026-10-07T10:00Z", "2026-10-08T12:00Z"),
        # The target's (gemini-3.8-flash) own window: the redirect spans are
        # split at it, so the call gets the target's no_dated_price.
        _ag_amb("2026-12-31T10:00Z", "2027-01-01T12:00Z"),
    ),
    "gemini-3.8-flash": (
        _ag_amb("2026-09-01T10:00Z", "2026-09-02T12:00Z"),
        _ag_amb("2026-12-31T10:00Z", "2027-01-01T12:00Z"),
    ),
    "gemini-3.1-pro-preview": (
        _ag_amb("2026-02-18T10:00Z", "2026-02-19T12:00Z"),
        _ag_amb("2026-02-20T11:10:02.000001Z", "2026-11-20T10:33:00Z", AG_DETAIL_GAP),
    ),
}


def _ag_verified_models() -> "frozenset[str]":
    # Read under its `_lib_antigravity_report` name (spec §6.8), the seam the
    # reports share; imported lazily so the two pure layers carry no
    # import-time cycle.
    import _lib_antigravity_report
    return frozenset(_lib_antigravity_report.ANTIGRAVITY_VERIFIED_RELATION_MODELS)


def normalize_antigravity_model(model, *, pricing=None) -> "str | None":
    """§6.9.1 step 2: lowercase, strip a leading ``models/``, and strip one
    trailing effort suffix only when the remainder is a card model. ``None``
    for no model string."""
    if model is None:
        return None
    text = str(model).strip().lower()
    if not text:
        return None
    if text.startswith("models/"):
        text = text[len("models/"):]
    table = ANTIGRAVITY_MODEL_PRICING if pricing is None else pricing
    for suffix in ANTIGRAVITY_EFFORT_SUFFIXES:
        if text.endswith(suffix) and text[:-len(suffix)] in table:
            return text[:-len(suffix)]
    return text


def is_antigravity_third_party(model: "str | None") -> bool:
    """§6.9.1 step 3: ``claude-*`` and ``gpt-oss*`` are third-party models."""
    return bool(model) and (model.startswith("claude-") or model.startswith("gpt-oss"))


def _ag_attr(attempt, name, default=None):
    if isinstance(attempt, dict):
        return attempt.get(name, default)
    return getattr(attempt, name, default)


def _ag_instant(value) -> "dt.datetime | None":
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return (value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
                ).astimezone(dt.timezone.utc)
    return _ag_utc(str(value))


def _ag_card_id(model: str, card: AntigravityCard) -> str:
    return f"{model}@{card.effective_from.strftime('%Y-%m-%dT%H:%M:%S.%fZ')}"


def _ag_resolve_card(model, when, pricing, ambiguity, depth=0):
    """``(model, card, None)`` for the rate card pricing ``model`` at
    ``when`` (redirects followed), or ``(None, None, detail)``."""
    for start, until, detail in ambiguity.get(model, ()):
        if start <= when < until:
            return None, None, detail
    for card in pricing.get(model, ()):
        if card.effective_from <= when and (
                card.effective_until is None or when < card.effective_until):
            if card.redirect is not None:
                if depth >= 4:
                    return None, None, AG_DETAIL_NO_CARD
                return _ag_resolve_card(card.redirect, when, pricing, ambiguity,
                                        depth + 1)
            if (card.effective_until is None
                    and when >= ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF):
                return None, None, AG_DETAIL_STALE
            return model, card, None
    return None, None, AG_DETAIL_NO_CARD


def _ag_nano(tokens: int, rate: "Decimal | None") -> int:
    if not tokens:
        return 0
    return int(tokens) * int(rate * 1000)


def price_antigravity_attempt(attempt, *, pricing=None, ambiguity=None,
                              verified=None) -> AntigravityPrice:
    """Price one Antigravity attempt (spec §6.9.1, steps 1–11).

    ``attempt`` is an attempt row (``AttemptRow``) or a mapping with its
    fields: ``model``, ``timestamp_utc``, the four priced counters,
    ``lane_conflict`` and ``vector_state``. Absent lanes count as 0 (§6.8
    implicit presence); output is charged once and includes thinking. The
    keyword overrides exist for the shape and table tests only.
    """
    return _ag_price(attempt, pricing=pricing, ambiguity=ambiguity,
                     verified=verified)[0]


def antigravity_cache_read_savings_nano(attempt, *, pricing=None, ambiguity=None,
                                        verified=None) -> "int | None":
    """The §6.11.3 cache-read saving of one attempt in exact nano-USD:
    ``cache_read × (input rate − cache-read rate)`` under the card and tier
    ``price_antigravity_attempt`` charged it, or ``None`` when the attempt is
    unpriced (it has no saving to report). #1144 S1 §6.12 projects it as the
    ``read_savings_nano`` lane; the Cache Report reads the same kernel."""
    price, rates = _ag_price(attempt, pricing=pricing, ambiguity=ambiguity,
                             verified=verified)
    if price.nano_usd is None:
        return None
    tokens_cr = int(_ag_attr(attempt, "cache_read_tokens") or 0)
    if not tokens_cr:
        return 0
    return tokens_cr * (int(rates.input * 1000) - int(rates.cache_read * 1000))


def _ag_price(attempt, *, pricing=None, ambiguity=None, verified=None):
    """``(AntigravityPrice, rates)``: the price and, for a priced attempt,
    the card or tier rates it was charged at (``None`` otherwise)."""
    pricing = ANTIGRAVITY_MODEL_PRICING if pricing is None else pricing
    ambiguity = ANTIGRAVITY_PRICING_AMBIGUITY if ambiguity is None else ambiguity
    verified = _ag_verified_models() if verified is None else verified
    # 1. No accepted response-model string. The numeric enum is evidence only.
    model = normalize_antigravity_model(_ag_attr(attempt, "model"), pricing=pricing)
    if model is None:
        return AntigravityPrice(None, AG_REASON_UNRESOLVED, None, None), None
    # 3. Third-party models carry an unverified token relation.
    if is_antigravity_third_party(model):
        return AntigravityPrice(None, AG_REASON_THIRD_PARTY, None, None), None
    # 4. No card at all.
    if model not in pricing:
        return AntigravityPrice(None, AG_REASON_UNKNOWN, None, None), None
    # 5. A card alone never makes a call priceable.
    revision = _ag_attr(attempt, "decoder_revision", 1)
    if model not in verified or (revision is not None and int(revision) != 1):
        return AntigravityPrice(None, AG_REASON_UNVERIFIED, None, None), None
    # 6–7. A dated card at the call's instant, redirects followed.
    when = _ag_instant(_ag_attr(attempt, "timestamp_utc"))
    if when is None:
        return AntigravityPrice(None, AG_REASON_NO_DATED_PRICE, AG_DETAIL_NO_TIME, None), None
    priced_model, card, detail = _ag_resolve_card(model, when, pricing, ambiguity)
    if card is None:
        return AntigravityPrice(None, AG_REASON_NO_DATED_PRICE, detail, None), None
    # 8. A withheld priced lane or an incompatible vector.
    conflict = int(_ag_attr(attempt, "lane_conflict", 0) or 0)
    if (conflict & _AG_PRICED_LANE_BITS
            or _ag_attr(attempt, "vector_state") == "incompatible"):
        return AntigravityPrice(None, AG_REASON_INCOMPLETE, None, None), None
    tokens_in = int(_ag_attr(attempt, "input_tokens") or 0)
    tokens_out = int(_ag_attr(attempt, "output_tokens") or 0)
    tokens_cr = int(_ag_attr(attempt, "cache_read_tokens") or 0)
    tokens_cw = int(_ag_attr(attempt, "cache_write_tokens") or 0)
    # 10. The whole-request tier (strictly above the threshold).
    rates = card
    if card.tier_threshold is not None and tokens_in + tokens_cr > card.tier_threshold:
        rates = card.tier
    # 9. A non-zero cache write needs a write price.
    if tokens_cw and rates.cache_write is None:
        return AntigravityPrice(None, AG_REASON_CACHE_WRITE, None,
                                _ag_card_id(priced_model, card)), None
    # 11. Exact integer nano-USD.
    nano = (_ag_nano(tokens_in, rates.input) + _ag_nano(tokens_out, rates.output)
            + _ag_nano(tokens_cr, rates.cache_read))
    if tokens_cw:
        nano += _ag_nano(tokens_cw, rates.cache_write)
    return AntigravityPrice(nano, None, None, _ag_card_id(priced_model, card)), rates


def antigravity_ambiguity_detail(model, when, *, pricing=None, ambiguity=None):
    """The ambiguity detail covering ``model`` at ``when`` (after the same
    normalization and redirects as pricing), or ``None``: `pricing-check`
    uses it to tell a declared window or gap from a missing card."""
    pricing = ANTIGRAVITY_MODEL_PRICING if pricing is None else pricing
    ambiguity = ANTIGRAVITY_PRICING_AMBIGUITY if ambiguity is None else ambiguity
    when = _ag_instant(when)
    if model is None or when is None:
        return None
    _model, _card, detail = _ag_resolve_card(model, when, pricing, ambiguity)
    return detail if detail in (AG_DETAIL_AMBIGUOUS, AG_DETAIL_GAP) else None


def antigravity_active_card(model: str, when, *, pricing=None):
    """The non-redirect card of ``model`` whose span contains ``when`` (no
    ambiguity or cutoff test), or ``None``: the drift leg's card."""
    pricing = ANTIGRAVITY_MODEL_PRICING if pricing is None else pricing
    when = _ag_instant(when)
    for card in pricing.get(model, ()):
        if card.effective_from <= when and (
                card.effective_until is None or when < card.effective_until):
            return None if card.redirect is not None else card
    return None


def _ag_rate_ok(value) -> bool:
    if value is None or not isinstance(value, Decimal) or not value.is_finite():
        return False
    return value >= 0 and value.as_tuple().exponent >= -3


def _ag_spans_cover(cards, start, until) -> bool:
    """Whether the rate-or-redirect spans of ``cards`` cover [start, until)."""
    cursor = start
    for card in sorted(cards, key=lambda c: c.effective_from):
        if card.effective_from > cursor:
            break
        end = card.effective_until
        if end is None or end > cursor:
            cursor = end if end is not None else None
        if cursor is None or cursor >= until:
            return True
    return cursor is None or cursor >= until


def check_antigravity_table_shapes(pricing=None, ambiguity=None, verified=None,
                                   cutoff=None) -> "list[ShapeFinding]":
    """The Antigravity table's shape check (§6.9.3), called by
    `pricing-check` and, with a pack's own verified models and ``cutoff``, by
    `_lib_pricing_pack` (#1185). Empty when the table is well formed."""
    pricing = ANTIGRAVITY_MODEL_PRICING if pricing is None else pricing
    ambiguity = ANTIGRAVITY_PRICING_AMBIGUITY if ambiguity is None else ambiguity
    verified = _ag_verified_models() if verified is None else verified
    cutoff = ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF if cutoff is None else cutoff
    out: "list[ShapeFinding]" = []

    def bad(model, problem):
        out.append(ShapeFinding(model, problem))

    for model in sorted(set(pricing) | set(ambiguity)):
        cards = tuple(pricing.get(model, ()))
        windows = tuple(ambiguity.get(model, ()))
        if cards and model not in verified:
            bad(model, "card model missing from ANTIGRAVITY_VERIFIED_RELATION_MODELS")
        spans = []
        for card in cards:
            if not isinstance(card.source, str) or not card.source.strip():
                bad(model, "card has an empty source")
            if card.effective_until is not None and card.effective_until <= card.effective_from:
                bad(model, "card ends at or before it starts")
            if card.redirect is not None:
                if any(v is not None for v in (card.input, card.output,
                                               card.cache_read, card.cache_write)):
                    bad(model, "redirect card carries rates")
            else:
                for name in ("input", "output", "cache_read"):
                    if not _ag_rate_ok(getattr(card, name)):
                        bad(model, f"card {name} rate is missing, negative or has"
                                   " more than three decimals")
                if card.cache_write is not None and not _ag_rate_ok(card.cache_write):
                    bad(model, "card cache_write rate is negative or has more than"
                               " three decimals")
                if (card.tier_threshold is None) != (card.tier is None):
                    bad(model, "incomplete tier declaration")
                elif card.tier is not None:
                    for name in ("input", "output", "cache_read"):
                        if not _ag_rate_ok(getattr(card.tier, name)):
                            bad(model, f"tier {name} rate is missing, negative or has"
                                       " more than three decimals")
            spans.append((card.effective_from, card.effective_until, "card"))
        for start, until, detail in windows:
            if until <= start:
                bad(model, "ambiguity interval ends at or before it starts")
            if detail not in (AG_DETAIL_AMBIGUOUS, AG_DETAIL_GAP):
                bad(model, f"unknown ambiguity detail {detail!r}")
            spans.append((start, until, "ambiguity"))
        ordered = sorted(spans, key=lambda s: s[0])
        if [c.effective_from for c in cards] != sorted(c.effective_from for c in cards):
            bad(model, "cards are not in time order")
        for (s1, u1, k1), (s2, _u2, k2) in zip(ordered, ordered[1:]):
            if u1 is None or u1 > s2:
                bad(model, f"{k1} overlaps a following {k2}")
        # Redirects: an existing target that covers the whole span, with no
        # target ambiguity boundary inside the span (it must be split there).
        for card in cards:
            if card.redirect is None:
                continue
            target = card.redirect
            if target not in pricing:
                bad(model, f"redirect target {target} has no cards")
                continue
            span_end = card.effective_until or max(cutoff, card.effective_from)
            if not _ag_spans_cover(pricing[target], card.effective_from, span_end):
                bad(model, f"redirect target {target} does not cover the redirect span")
            for start, until, _detail in ambiguity.get(target, ()):
                if start < span_end and until > card.effective_from:
                    bad(model, f"redirect span is not split at {target}'s ambiguity"
                               " boundaries")
    return out


# ---------------------------------------------------------------------------
# The pricing snapshot every cost kernel reads.
#
# Built at import from the module globals above. `install_pricing` rebuilds it
# at most once, at process start, before anything is priced (#1185). A
# long-lived dashboard does not reload pricing in process: for a newer version
# (#868) or a newer pricing pack it restarts itself, and after a manual install
# it keeps these tables until the user restarts it.


class PricingSnapshot:
    """One complete, immutable pricing revision.

    Every pricing-affecting value lives here — not only the two tables: both
    tier thresholds, the Codex fallback model, the aliases, the cache-write
    multiplier and the fast multipliers.

    Hand-written frozen rather than ``@dataclasses.dataclass(frozen=True)``,
    for the reason `PricingFingerprintObservation` above states at length:
    this file declares ``from __future__ import annotations``, `dataclasses`
    resolves a string annotation through
    ``sys.modules.get(cls.__module__).__dict__``, and several callers load
    this module by executing the file under a private name that is never
    registered in ``sys.modules``. For those the lookup returns None and the
    class body raises ``AttributeError`` at import.
    """

    __slots__ = ("snapshot_date", "claude_pricing", "codex_pricing",
                 "aliases", "tier_thresholds", "fallback_model",
                 "cache_write_1h_multiplier", "fast_multipliers",
                 "antigravity_pricing", "antigravity_ambiguity",
                 "antigravity_snapshot_date", "antigravity_effort_suffixes")

    def __init__(self, *, snapshot_date, claude_pricing, codex_pricing,
                 aliases, tier_thresholds, fallback_model,
                 cache_write_1h_multiplier, fast_multipliers,
                 antigravity_pricing=None, antigravity_ambiguity=None,
                 antigravity_snapshot_date=None,
                 antigravity_effort_suffixes=None):
        # The four Antigravity slots (#1144 S1 §6.9.1) default to the live
        # tables, so a Claude/Codex snapshot built by keyword elsewhere keeps
        # its meaning and still carries a complete revision.
        for name, value in (
            ("snapshot_date", snapshot_date),
            ("claude_pricing", claude_pricing),
            ("codex_pricing", codex_pricing),
            ("aliases", aliases),
            ("tier_thresholds", tier_thresholds),
            ("fallback_model", fallback_model),
            ("cache_write_1h_multiplier", cache_write_1h_multiplier),
            ("fast_multipliers", fast_multipliers),
            ("antigravity_pricing", ANTIGRAVITY_MODEL_PRICING
             if antigravity_pricing is None else antigravity_pricing),
            ("antigravity_ambiguity", ANTIGRAVITY_PRICING_AMBIGUITY
             if antigravity_ambiguity is None else antigravity_ambiguity),
            ("antigravity_snapshot_date", ANTIGRAVITY_PRICING_SNAPSHOT_DATE
             if antigravity_snapshot_date is None else antigravity_snapshot_date),
            ("antigravity_effort_suffixes", ANTIGRAVITY_EFFORT_SUFFIXES
             if antigravity_effort_suffixes is None
             else antigravity_effort_suffixes),
        ):
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        raise dataclasses.FrozenInstanceError(
            f"cannot assign to field {name!r}")

    def __delattr__(self, name):
        raise dataclasses.FrozenInstanceError(
            f"cannot delete field {name!r}")

    def __repr__(self):
        return (f"PricingSnapshot(snapshot_date={self.snapshot_date!r}, "
                f"claude_models={len(self.claude_pricing)}, "
                f"codex_models={len(self.codex_pricing)})")


def _snapshot_from_module_globals() -> PricingSnapshot:
    return PricingSnapshot(
        snapshot_date=PRICING_SNAPSHOT_DATE,
        claude_pricing=CLAUDE_MODEL_PRICING,
        codex_pricing=CODEX_MODEL_PRICING,
        aliases=CODEX_MODEL_ALIASES,
        tier_thresholds={"claude": TIERED_THRESHOLD,
                         "codex": CODEX_TIERED_THRESHOLD},
        fallback_model=CODEX_LEGACY_FALLBACK_MODEL,
        cache_write_1h_multiplier=CACHE_WRITE_1H_MULTIPLIER,
        fast_multipliers={
            "claude": CLAUDE_FAST_MULTIPLIER_OVERRIDES,
            "codex": CODEX_FAST_MULTIPLIER_OVERRIDES,
            "codex_fallback": CODEX_FAST_MULTIPLIER_FALLBACK,
        },
    )


_LIVE_PRICING_SNAPSHOT = _snapshot_from_module_globals()


def current_pricing_snapshot() -> PricingSnapshot:
    """The snapshot every cost kernel prices from; it never changes once the
    process has started its work (see `install_pricing`)."""
    return _LIVE_PRICING_SNAPSHOT


# ---------------------------------------------------------------------------
# Prices as data (#1185). A pricing pack replaces every value above that is
# data; the thresholds, the Codex fallback model and the whole-request tiers
# are mechanism and stay. This layer does no I/O: `_lib_pricing_pack` encodes
# and validates a pack, `_cctally_pricing_pack` chooses one, and a program that
# loads only this module prices from the embedded tables.

#: Open-ended Antigravity cards are admitted for this long after their sync.
ANTIGRAVITY_OPEN_CARD_DAYS = 45
#: field name -> the table object that holds it, replaced in place so every
#: module that imported the table by name sees the change.
_PRICING_TABLE_FIELDS = {
    "claude": CLAUDE_MODEL_PRICING,
    "codex": CODEX_MODEL_PRICING,
    "codex_aliases": CODEX_MODEL_ALIASES,
    "claude_fast": CLAUDE_FAST_MULTIPLIER_OVERRIDES,
    "codex_fast": CODEX_FAST_MULTIPLIER_OVERRIDES,
    "antigravity": ANTIGRAVITY_MODEL_PRICING,
    "antigravity_ambiguity": ANTIGRAVITY_PRICING_AMBIGUITY,
}
_PRICING_LIST_FIELDS = {
    "verified_relation_models": ANTIGRAVITY_VERIFIED_RELATION_MODELS,
    "drift_allowlist": PRICING_DRIFT_ALLOWLIST,
}
#: The built-in values, kept by the first `install_pricing`.
_EMBEDDED_PRICING: "dict[str, Any] | None" = None


def antigravity_open_card_cutoff(snapshot_date: str) -> dt.datetime:
    """The open-card cutoff of a sync date: that date at 00:00Z plus 45 days."""
    return (dt.datetime.fromisoformat(snapshot_date).replace(
        tzinfo=dt.timezone.utc) + dt.timedelta(days=ANTIGRAVITY_OPEN_CARD_DAYS))


def _live_pricing_values() -> dict[str, Any]:
    # New containers around shared cards: installing replaces a table's
    # contents and never changes a card.
    values: dict[str, Any] = {
        name: dict(table) for name, table in _PRICING_TABLE_FIELDS.items()}
    values.update(
        (name, tuple(items)) for name, items in _PRICING_LIST_FIELDS.items())
    values.update(
        claude_codex_date=PRICING_SNAPSHOT_DATE,
        antigravity_date=ANTIGRAVITY_PRICING_SNAPSHOT_DATE,
        codex_fast_fallback=CODEX_FAST_MULTIPLIER_FALLBACK,
        cache_write_1h_multiplier=CACHE_WRITE_1H_MULTIPLIER,
        effort_suffixes=tuple(ANTIGRAVITY_EFFORT_SUFFIXES),
    )
    return values


def embedded_pricing() -> dict[str, Any]:
    """The prices built into this version, also after another set was
    installed. The containers are the caller's own."""
    if _EMBEDDED_PRICING is None:
        return _live_pricing_values()
    return {name: dict(value) if isinstance(value, dict) else value
            for name, value in _EMBEDDED_PRICING.items()}


def installed_revision() -> tuple[str, str]:
    """``(Claude and Codex date, Antigravity date)`` of the prices in use."""
    return PRICING_SNAPSHOT_DATE, ANTIGRAVITY_PRICING_SNAPSHOT_DATE


def install_pricing(pack) -> None:
    """Price from ``pack``, any object with the field names of
    `embedded_pricing` as attributes, already validated.

    Call it before the process starts a thread or prices anything. A plain
    value that another module copied at import is that caller's to refresh.
    """
    global _EMBEDDED_PRICING, _LIVE_PRICING_SNAPSHOT
    global _LIVE_CODEX_PRICING_IDENTITY, _LIVE_PRICING_REVISION_IDENTITY
    global PRICING_SNAPSHOT_DATE, ANTIGRAVITY_PRICING_SNAPSHOT_DATE
    global ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF, ANTIGRAVITY_EFFORT_SUFFIXES
    global CODEX_FAST_MULTIPLIER_FALLBACK, CACHE_WRITE_1H_MULTIPLIER
    if _EMBEDDED_PRICING is None:
        _EMBEDDED_PRICING = _live_pricing_values()
    for name, table in _PRICING_TABLE_FIELDS.items():
        contents = dict(getattr(pack, name))
        table.clear()
        table.update(contents)
    for name, items in _PRICING_LIST_FIELDS.items():
        items[:] = getattr(pack, name)
    PRICING_SNAPSHOT_DATE = pack.claude_codex_date
    ANTIGRAVITY_PRICING_SNAPSHOT_DATE = pack.antigravity_date
    ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF = antigravity_open_card_cutoff(
        pack.antigravity_date)
    ANTIGRAVITY_EFFORT_SUFFIXES = tuple(pack.effort_suffixes)
    CODEX_FAST_MULTIPLIER_FALLBACK = pack.codex_fast_fallback
    CACHE_WRITE_1H_MULTIPLIER = pack.cache_write_1h_multiplier
    _LIVE_PRICING_SNAPSHOT = _snapshot_from_module_globals()
    _LIVE_CODEX_PRICING_IDENTITY = None
    _LIVE_PRICING_REVISION_IDENTITY = None
    _parse_premium_end.cache_clear()
    _unknown_model_warnings.clear()
    _unknown_codex_model_warnings.clear()


def codex_pricing_identity(snapshot: PricingSnapshot) -> str:
    """A hash of every Codex pricing semantic in ``snapshot`` (#1050 spec 4.7).

    The Codex cycle-detail stamp carries it, because the detail prices each
    milestone at read time: the rate table alone is not every input — an alias
    re-points a runtime name at another card, the fallback model prices every
    unknown name, the tier threshold switches a row onto the long-context
    rates, and the fast multipliers scale the whole row. Claude's semantics are
    excluded so a Claude-only pricing edit leaves every Codex stamp alone.

    Canonical JSON (sorted keys, no NaN): equal semantics hash equally whatever
    the dict insertion order.
    """
    payload = {
        "codex_pricing": snapshot.codex_pricing,
        "aliases": snapshot.aliases,
        "fallback_model": snapshot.fallback_model,
        "tier_threshold": snapshot.tier_thresholds.get("codex"),
        "fast_multipliers": {
            "codex": snapshot.fast_multipliers.get("codex"),
            "codex_fallback": snapshot.fast_multipliers.get("codex_fallback"),
        },
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()[:16]


_LIVE_CODEX_PRICING_IDENTITY: "str | None" = None


def live_codex_pricing_identity() -> str:
    """``codex_pricing_identity`` of the live snapshot, computed once per
    process: `install_pricing` clears it, and a newer binary or pricing pack is
    a new process (#868, #1185)."""
    global _LIVE_CODEX_PRICING_IDENTITY
    if _LIVE_CODEX_PRICING_IDENTITY is None:
        _LIVE_CODEX_PRICING_IDENTITY = codex_pricing_identity(
            current_pricing_snapshot())
    return _LIVE_CODEX_PRICING_IDENTITY


def pricing_revision_identity(snapshot: PricingSnapshot, *,
                              include_antigravity: bool = False) -> str:
    """A short hash of every pricing input a served cost reads (#1118 D7).

    The dashboard appends it to the wire ``data_version`` so an open detail
    revalidates after an upgrade restart (#868) that changed only pricing: the
    store, and so the DB-signature version, is the same across the two
    binaries. It covers the snapshot date, the Codex identity above, and the
    Claude cards, tier threshold, 1-hour cache-write multiplier and fast map.

    Canonical JSON, as in ``codex_pricing_identity``.
    """
    payload = {
        "snapshot_date": snapshot.snapshot_date,
        "codex": codex_pricing_identity(snapshot),
        "claude_pricing": snapshot.claude_pricing,
        "claude_tier_threshold": snapshot.tier_thresholds.get("claude"),
        "cache_write_1h_multiplier": snapshot.cache_write_1h_multiplier,
        "claude_fast_multipliers": snapshot.fast_multipliers.get("claude"),
    }
    # The default bytes feed the dashboard `data_version` and are unchanged
    # (#1144 S1 §6.9.1); S3 opts into the Antigravity revision explicitly.
    if include_antigravity:
        payload["antigravity"] = antigravity_pricing_identity(snapshot)
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()[:12]


_LIVE_PRICING_REVISION_IDENTITY: "str | None" = None


def live_pricing_revision_identity() -> str:
    """``pricing_revision_identity`` of the live snapshot, computed once per
    process for the reason ``live_codex_pricing_identity`` states."""
    global _LIVE_PRICING_REVISION_IDENTITY
    if _LIVE_PRICING_REVISION_IDENTITY is None:
        _LIVE_PRICING_REVISION_IDENTITY = pricing_revision_identity(
            current_pricing_snapshot())
    return _LIVE_PRICING_REVISION_IDENTITY


def _ag_card_payload(card) -> "dict | None":
    if card is None:
        return None
    return {
        "from": card.effective_from.isoformat(),
        "until": None if card.effective_until is None else card.effective_until.isoformat(),
        "input": None if card.input is None else str(card.input),
        "output": None if card.output is None else str(card.output),
        "cache_read": None if card.cache_read is None else str(card.cache_read),
        "cache_write": None if card.cache_write is None else str(card.cache_write),
        "tier_threshold": card.tier_threshold,
        "tier": _ag_card_payload(card.tier),
        "redirect": card.redirect,
    }


def antigravity_pricing_identity(snapshot: "PricingSnapshot | None" = None) -> str:
    """A hash of every Antigravity pricing semantic (#1144 S1 §6.9.1): the
    cards, the ambiguity intervals, the snapshot date (and with it the open
    card cutoff) and the effort-suffix set. Canonical JSON, as in
    ``codex_pricing_identity``; a card's provenance text is not a pricing
    semantic and is excluded."""
    snapshot = current_pricing_snapshot() if snapshot is None else snapshot
    payload = {
        "cards": {model: [_ag_card_payload(c) for c in cards]
                  for model, cards in snapshot.antigravity_pricing.items()},
        "ambiguity": {model: [[s.isoformat(), u.isoformat(), d] for s, u, d in spans]
                      for model, spans in snapshot.antigravity_ambiguity.items()},
        "snapshot_date": snapshot.antigravity_snapshot_date,
        "open_card_cutoff": ANTIGRAVITY_PRICING_OPEN_CARD_CUTOFF.isoformat(),
        "effort_suffixes": list(snapshot.antigravity_effort_suffixes),
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()[:16]


def antigravity_accounting_identity(snapshot: "PricingSnapshot | None" = None) -> str:
    """``pricing_digest('antigravity')`` (#1144 S1 §6.9.1, §6.12): the
    pricing identity plus the verified-relation allowlist and the
    supported-vector rule revision, each of which changes an accounted
    Total Tokens or cost without touching a card."""
    import _lib_antigravity_report
    payload = {
        "pricing": antigravity_pricing_identity(snapshot),
        "verified_relation_models": sorted(
            _lib_antigravity_report.ANTIGRAVITY_VERIFIED_RELATION_MODELS),
        "supported_vector_rule_revision":
            _lib_antigravity_report.SUPPORTED_VECTOR_RULE_REVISION,
    }
    return hashlib.sha256(json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")).hexdigest()[:16]
