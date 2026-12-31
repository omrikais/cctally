"""Immutable, privacy-safe source dashboard contracts for #294 S4."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal, Mapping


PhysicalSource = Literal["claude", "codex", "antigravity"]
DashboardSelection = Literal["claude", "codex", "antigravity", "all"]
Availability = Literal["ok", "empty", "partial", "unavailable"]
Freshness = Literal["fresh", "stale"]

#: #1179 spec §5.2: the panel reads made from the Claude current week. They
#: are empty when that read fails, without a failed leg of their own.
CURRENT_WEEK_DEPENDENT_READS = (
    "blocks", "five-hour-milestones", "milestones", "week-index",
)
FreshnessDomain = Literal["hero", "quota", "sessions"]
CapabilityStatus = Literal[
    "supported", "derived", "unavailable", "deferred", "not_applicable",
]

# #429 §3.2 — bumped to 2 because `active[].captured_at` changed MEANING (the
# newest physical observation, not the interpreted baseline). The in-place
# update flow `execvp`s the server while the already-loaded client reconnects
# over its existing EventSource without reloading its JS
# (`UpdateRunningModal.tsx`, `store/sse.ts`), so an old client demonstrably
# does meet a new server; `docs/cli-contract.md` calls changing a value's
# meaning breaking. Version-aware client reaction is deliberately deferred.
# 2 -> 3 (public #5): the Codex source gained the additive `ingest_backlog`
# field. Additive and omitted-when-zero, so the normal payload is byte-identical
# — but the same `execvp` transition applies, so the bump ships as the signal it
# has always been rather than as a mechanism the client branches on.
# 3 -> 4 (#465): the Codex cache report retired its transitional
# `cache_hit_percent` alias and changed structurally inapplicable figures from
# numeric placeholders to null.
# 4 -> 5 (#556 S1): Claude's `hero.cost_usd` / `hero.total_tokens` changed
# MEANING — they were a thirty-day accounting rollup and are now current-cycle
# actuals, matching what the same-named Codex fields have always meant. The All
# source's `data.combined` also gained a required `legs` object and the optional
# `qualifications` / `combined_unavailable` companions, which supersedes normal-
# payload byte identity for this version (spec §3.5). No client branches on this
# number; after an in-place `execvp` update a still-loaded old client renders the
# new figure under old copy until it reloads, and that one-reconnect transient is
# accepted, consistent with the 2 -> 3 precedent above.
# 5 -> 6 (#556 S2): the All source gained a required `aggregates` object —
# one `range` describing the shared absolute interval every cross-provider
# ranking covers, plus a typed `available`/`withheld` outcome for Projects and
# for Daily. Two rows-only siblings appeared beside it on the Claude provider
# domain, `projects.aggregate` and `periods.daily_aggregate`, whose rows are
# folded over that same interval. Because those fields are REQUIRED on a v6
# payload, this supersedes normal-payload byte identity for this version,
# exactly as S1's `legs` object did for v5; the additive-omission discipline
# continues to govern every genuinely optional field. Nothing existing changed
# shape: `projects.current_week`, `projects.trend`, the flat route-lookup
# `projects.rows` and `periods.daily` are untouched. No client branches on this
# number — the bump ships as the signal it has always been, which is exactly
# why the wire change is additive: after an in-place `execvp` update a
# still-loaded old client renders precisely what it renders today until it
# reloads, and no forced page reload is required.
# 6 -> 7 (#556 S3): every Codex alert row gained `alerted_at`, the canonical
# firing instant, and `created_at` became an equal-valued compatibility alias
# for it rather than the crossing instant it used to carry. The All source's
# alert union is ordered by that instant across both providers instead of by a
# field only one of them wrote. `alerted_at` is additive and `created_at`
# remains present, so a pre-v7 client reading `created_at` keeps working — but
# the VALUE it reads changed on two of the three Codex legs, which is why this
# is a version bump and not a silent addition.
# 7 -> 8 (#556 S5): the Claude provider's `capabilities.budget` detail changed
# MEANING. It said `subscription-week` unconditionally, as a constant, while
# Codex advertised `calendar-period`; it now names the CONFIGURED period, so on
# an install with `budget.period = calendar-month` the same field reads
# `calendar-month`. `docs/cli-contract.md:58` says an optional additive key
# alone does not bump but a changed value or meaning does, which is exactly how
# S1, S2 and S3 justified theirs. The Claude source also gained an optional
# `data.budget.status` — the same object Codex publishes — plus its
# `status_unavailable` / `not_configured` siblings, and the Codex budget domain
# gained the same optional `status_unavailable` sibling. Those are additive and
# omitted when inapplicable, so an install with no budget configured publishes
# byte-identical bytes and the bump rests on the capability detail alone.
# `sources.all.capabilities.budget` is a DIFFERENT field and is unchanged at
# `not_applicable` / `provider-native`: rendering two provider-native child
# budgets side by side does not create an All-level budget quantity.
# 8 -> 9 (#564): on a decorated Codex provider, a card whose totals do not come
# from a live weekly cycle — a real account whose boundary is not live, and the
# unattributed sentinel — now covers one native cycle width ending at `now`
# instead of the whole ~30-day accounting range. `accounts[].spendUsd`, its five
# token siblings, and the decorated `hero.cost_usd` / `hero.total_tokens` summed
# from them therefore changed VALUE without changing shape, which is the same
# class of change the 4 -> 5 entry records. Those cards additionally publish the
# optional `spendWindow` bounds, which a cycle-bounded card omits. No client
# branches on this number; after an in-place `execvp` update a still-loaded old
# client renders the new figures under old copy until it reloads.
# 9 -> 10 (#583 S3): `sources.all.data.providers` no longer carries the two
# provider data objects. They are published once, on the physical
# `sources.claude` / `sources.codex` entries, which is where every production
# consumer already falls back to. The key itself is RETAINED with both members
# null so a still-loaded v9 bundle does not throw — this is the first
# DESTRUCTIVE entry in this ledger rather than an additive one, and the null
# stub is what makes it survivable across an in-place `execvp` update. Removing
# the stub needs a separate change once no v9 bundle can be live.
# 10 -> 11 (#565): decorated providers now contribute certified per-account
# cycle legs to `sources.all.data.combined` instead of forcing
# `multi_account_unsupported`. Combined and leg `total_tokens` may be null when
# spend is certified but an equivalent account-scoped token operand is not;
# each leg gains `scope`, and account-cycle legs publish their exact account
# contribution periods. These fields change both shape and meaning, so the
# version moves even though undecorated arithmetic remains unchanged.
# 11 -> 12 (#834 S2, #828/#829): the MEANING of Codex metadata availability
# changed. It used to be one frozen boolean, and a partial detail said the
# same thing whether a row was deterministically unqualifiable or the health
# read itself had failed — so a reader met by a transient SQLite error was
# told to rebuild the cache. Every source state now publishes a typed
# `metadata_health` beside `data`, with three states and an explicit
# `retryable` flag, and the two partial causes render different explanations.
# The field is null on a provider that has none, which is exactly what an
# older server's payload looks like to a newer client — so the client
# normalizes an absent object to UNKNOWN and never to healthy. The dashboard
# `execvp`s itself on an in-place update while an already-loaded client
# reconnects over its existing EventSource, so an old client demonstrably does
# meet a new server, and `docs/cli-contract.md` calls a changed meaning
# breaking. That is why this is a bump and not a silent addition.
# 12 -> 13 (#1018 twin): the MEANING of the Claude current-week freshness
# changed. `hero.current_week.freshness` and `quota.current_week.freshness`
# (and the legacy `current_week.freshness` they copy) used to age from the
# stored weekly row, which a flat stream of equal readings never replaces;
# `captured_at` now names the newest genuine reading that confirms the
# displayed weekly value, and the member is null when no reading confirms it.
# `last_snapshot_age_sec` keeps the stored row's age. Same shape, new value,
# which `docs/cli-contract.md` counts as a changed meaning.
# 13 -> 14 (#1074): the MEANING of a Codex 5-hour block's money changed. Each
# row of `sources.codex.data.quota.blocks` counted every entry inside its
# interval, so two limits holding one window, or overlapping ones, each counted
# the same spend. `cost_usd` and `model_breakdowns` now hold only the entries
# that row's window owns, and the rows add up to the real spend; a decorated
# "All accounts" row no longer includes another account's. Same shape, new
# value. One row now speaks for each window, and the optional `model_scoped`,
# `model_pool` and `model_pools` name the model limits involved; those alone
# would not have moved the number. No client branches on it.
# 14 -> 15 (#1146): a fourth source, `antigravity`, and `default_source` may be
# any physical provider. While Antigravity takes part in All,
# `sources.all.data.composed` holds the three-provider outcome and the older
# keys tell a client that cannot read it to reload.
SOURCE_SCHEMA_VERSION = 15
DEFAULT_SOURCE = "claude"
SOURCE_ORDER = ("claude", "codex", "antigravity", "all")
SOURCE_FRESHNESS_DOMAINS = ("hero", "quota", "sessions")

_PHYSICAL_SOURCES = frozenset(("claude", "codex", "antigravity"))
_SELECTIONS = _PHYSICAL_SOURCES | {"all"}
_AVAILABILITY = frozenset(("ok", "empty", "partial", "unavailable"))
_FRESHNESS = frozenset(("fresh", "stale"))
_CAPABILITY_STATUSES = frozenset((
    "supported", "derived", "unavailable", "deferred", "not_applicable",
))
_RESOURCE_RE = re.compile(r"[a-z][a-z0-9_]*\Z")

# === #834 S2 (#828, #829) — the typed Codex metadata-health result =========
#
# One boolean cannot distinguish a row that is deterministically unqualifiable
# from a read that failed and may succeed on the next refresh, and the tree
# published the same partial explanation for both. These three states are the
# complete taxonomy and the factory below is their only constructor.
METADATA_HEALTH_STATES: tuple[str, ...] = (
    "healthy", "malformed_row_partial", "transient_read_failure",
)
MetadataHealthState = Literal[
    "healthy", "malformed_row_partial", "transient_read_failure",
]
_METADATA_HEALTH_KEYS = frozenset(("state", "incomplete_rows", "retryable"))


def build_metadata_health(
    state: object, *, incomplete_rows: object = None,
) -> Mapping[str, object]:
    """Return one frozen metadata-health result, or raise on a contradiction.

    ``transient_read_failure`` carries a null count and ``retryable: true``: a
    read that failed learned nothing, and reporting zero would be
    indistinguishable from a healthy probe, which is the exact confusion this
    result exists to end. ``malformed_row_partial`` carries the positive row
    count it measured and is NOT retryable, because rebuilding the cache
    clears it and refreshing the dashboard does not.
    """
    if state not in METADATA_HEALTH_STATES:
        raise ValueError(
            f"metadata health state must be one of {list(METADATA_HEALTH_STATES)}"
        )
    if state == "transient_read_failure":
        if incomplete_rows is not None:
            raise ValueError("a transient read failure counts no rows")
        return MappingProxyType({
            "state": state, "incomplete_rows": None, "retryable": True,
        })
    if isinstance(incomplete_rows, bool) or not isinstance(
        incomplete_rows, (int, type(None))
    ):
        raise ValueError("incomplete_rows must be an integer or None")
    rows = 0 if incomplete_rows is None else int(incomplete_rows)
    if rows < 0:
        raise ValueError("incomplete_rows must not be negative")
    if state == "healthy" and rows:
        raise ValueError("a healthy probe cannot carry incomplete rows")
    if state == "malformed_row_partial" and rows <= 0:
        raise ValueError("a malformed-row partial must count at least one row")
    return MappingProxyType({
        "state": state, "incomplete_rows": rows, "retryable": False,
    })


def _validated_metadata_health(value: object) -> Mapping[str, object]:
    """Re-derive the carrier through its factory so no builder can bypass it."""
    if not isinstance(value, Mapping):
        raise ValueError("metadata_health must be a mapping")
    if set(value) != _METADATA_HEALTH_KEYS:
        raise ValueError(
            "metadata_health must carry exactly state, incomplete_rows and "
            "retryable"
        )
    rebuilt = build_metadata_health(
        value.get("state"), incomplete_rows=value.get("incomplete_rows"),
    )
    if dict(rebuilt) != dict(value):
        raise ValueError("metadata_health contradicts its own state")
    return rebuilt


def _nonempty_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def validate_physical_source(source: object) -> PhysicalSource:
    """Validate one storage provider; ``all`` never reaches physical layers."""
    if source not in _PHYSICAL_SOURCES:
        raise ValueError(
            "source must be one of ['antigravity', 'claude', 'codex']")
    return source  # type: ignore[return-value]


def validate_dashboard_selection(source: object) -> DashboardSelection:
    """Validate a dashboard presentation selection, including ``all``."""
    if source not in _SELECTIONS:
        raise ValueError(
            "source must be one of ['all', 'antigravity', 'claude', 'codex']")
    return source  # type: ignore[return-value]


def _freeze(value: object) -> object:
    """Recursively freeze the published, request-thread-readable value tree."""
    if type(value) is MappingProxyType:
        return value
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze(item) for item in value)
    return value


@dataclass(frozen=True)
class SourceDashboardWarning:
    """A stable, public-safe provider degradation diagnostic."""

    code: str
    message: str
    domain: str | None = None

    def __post_init__(self) -> None:
        _nonempty_string(self.code, "code")
        _nonempty_string(self.message, "message")
        if self.domain is not None:
            _nonempty_string(self.domain, "domain")


@dataclass(frozen=True)
class CapabilityRecord:
    """Descriptive support state, deliberately not an ambiguous boolean."""

    status: CapabilityStatus
    semantics: str | None = None

    def __post_init__(self) -> None:
        if self.status not in _CAPABILITY_STATUSES:
            raise ValueError("unsupported capability status")
        if self.semantics is not None:
            _nonempty_string(self.semantics, "semantics")


@dataclass(frozen=True)
class SourceDashboardState:
    """One atomically-published source read model."""

    source: DashboardSelection
    availability: Availability
    freshness: Freshness
    warnings: tuple[SourceDashboardWarning, ...]
    data_version: str
    last_success_at: dt.datetime | None
    capabilities: Mapping[str, CapabilityRecord]
    data: Mapping[str, object] | None
    # Domain freshness is orthogonal to provider-generation coherence. Legacy
    # constructors may omit it; they deterministically inherit the provider
    # value for every known domain.
    domain_freshness: Mapping[str, Freshness] | None = None
    # Immutable, server-only facts used to advance an idle presentation clock.
    # They are deliberately separate from ``data`` so no internal accounting
    # evidence becomes part of the public source-envelope contract.
    clock_data: Mapping[str, object] | None = None
    # #556 S1 §3.8 — the provider's authoritative REAL account count, resolved
    # by the builder and carried here so `compose_all_state` can apply the
    # single-account gate. Server-only, in the same class as `clock_data`:
    # deliberately outside `data`, so no account cardinality enters the public
    # source envelope. Shape: ``{"real_account_count": int}``.
    #
    # ``None`` means UNRESOLVED and must fail closed (withhold the combined
    # figure), never "undecorated". Inferring decoration from the published
    # `data.accounts` is forbidden for exactly this reason: a builder that
    # swallowed a decoration-read failure would fall back to the undecorated
    # shape, so a two-account install whose account read failed would present
    # as single-account and publish the one number §3.2 forbids, on precisely
    # the install where it is wrong. #819 ended that silence on the Codex side
    # — the read failure is now a named `codex_account_scope_unresolved`
    # warning over a `partial` source — so the sentence is stated as the rule
    # it always was rather than as a description of both builders.
    account_scope: Mapping[str, object] | None = None
    # Server-only evidence used to compose decorated providers without
    # re-deriving account truth from the public card shape. The carrier travels
    # with the exact generation whose card operands it certifies.
    combined_accounting: Mapping[str, object] | None = None
    # Request-gated transcript content. This mapping is frozen with the source
    # generation but is deliberately outside ``data``: source serialization
    # publishes only ``data``, then the HTTP/SSE envelope layer injects a label
    # into its request-local copies when that request's transcript gate is open.
    private_session_labels: Mapping[str, str] | None = None
    # #556 S2 §3.6 — the per-aggregate carrier. Server-only, in the same class
    # as ``clock_data`` and ``account_scope``: the resolved shared range never
    # enters a provider ``data`` domain, because composition embeds each
    # provider's ``data`` under the All source and a range inside it would be
    # published three times over. Shape:
    #
    #   {"range": {"kind", "label", "start_at", "end_at"},
    #    "projects": {"state": "ok"} | {"state": "failed", "code": ...},
    #    "daily":    {"state": "ok"} | {"state": "failed", "code": ...}}
    #
    # ``account_scope`` is the right precedent for STORAGE CLASS and the wrong
    # one for LIFECYCLE. Account scope is deliberately reattached from the
    # current tick after every build, reuse and degrade branch; doing that here
    # would overwrite the range that describes RETAINED rows with the range of a
    # tick that produced none. This carrier therefore travels with the rows it
    # describes and is never re-derived on a reuse or degrade path. Explicit
    # constructors must copy it.
    aggregate_scope: Mapping[str, object] | None = None
    # #769 S6 / #753 — the last COHERENT Codex hero, retained across a
    # transient projection gap. Server-only, in the same class as
    # ``clock_data`` and ``account_scope``: it never enters the public source
    # envelope, and the build reads from it to decide what ``data.hero``
    # publishes rather than shipping it as a second hero.
    #
    # It carries the provider hero's accounting operands, the named per-account
    # hero operands, and a validity key. It deliberately does NOT carry whole
    # ``account_scopes``, which also hold sessions and projects that have
    # nothing to do with hero coherence and would age independently, and it
    # MUST NOT carry ``private_session_labels``: request privacy is applied
    # after state publication, so a retained private map would outlive the
    # request that was allowed to see it.
    #
    # Shape:
    #
    #   {"hero": {"cost_usd", "input_tokens", "cached_input_tokens",
    #             "output_tokens", "reasoning_output_tokens", "total_tokens",
    #             "cycle"},
    #    "accounts": {<account_key>: {"spendUsd", "inputTokens",
    #                                 "cachedInputTokens", "outputTokens",
    #                                 "reasoningOutputTokens", "totalTokens"}},
    #    "validity": {"accounts_digest", "cycle_vector", "cache_identity",
    #                 "stats_identity"}}
    #
    # Retention is process-local publication state. After a restart whose first
    # build is incoherent the hero renders Pending (D5); once a process has
    # published one coherent cohort it retains it through transient gaps until
    # its validity key changes. Every explicit constructor must copy it — a
    # field omitted from one is dropped without error.
    hero_cohort: Mapping[str, object] | None = None
    # #834 S2 (#828, #829) — the typed Codex metadata-health result for THIS
    # generation. Unlike the server-only carriers above, this one is PUBLISHED:
    # `_source_state_to_wire` serializes it from here and nowhere else, so the
    # value the detail routes decide from and the value the client normalizes
    # are the same object.
    #
    # ``None`` means the generation describes no Codex metadata at all — an
    # unavailable state, the hydrating seed, the Claude provider, or the
    # composed All source. It must NEVER be read as healthy: absence is no
    # evidence, and an older server's payload looks exactly like it to a newer
    # client, which is why the client normalizes an absent object to unknown.
    #
    # Every explicit constructor must pass it or be declared exempt; the gate
    # is `tests/test_829_health_states.py::
    # test_829_every_state_constructor_decides_the_carrier`, which walks the
    # `bin/` AST rather than trusting this comment.
    metadata_health: Mapping[str, object] | None = None
    # #1179: the panel reads whose failure left ``data`` without their rows:
    # ``(own IDs, ((account key, IDs), ...))``, each sorted. A read made for
    # one account child is recorded under that account only, any other under
    # the provider. It describes ``data`` and travels with it, so every
    # constructor that republishes prior ``data`` must copy it. Published
    # through the envelope's ``panel_read_failures``, never inside ``data``.
    panel_read_failures: tuple = ((), ())
    # #1146: how the Antigravity source takes part in All (``neutral``,
    # ``unread`` or ``participating``). Server-only, and ``None`` on every
    # other source.
    participation: str | None = None
    # #1146: the result of the newest manual Antigravity check this state's
    # own read confirms, ``{"finished_id", "status", "warnings"}``. Published
    # beside ``data``, because it is true of a state that has none.
    sync: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        validate_dashboard_selection(self.source)
        if self.participation not in (None, "neutral", "unread", "participating"):
            raise ValueError("unsupported participation")
        if self.availability not in _AVAILABILITY:
            raise ValueError("unsupported availability")
        if self.freshness not in _FRESHNESS:
            raise ValueError("unsupported freshness")
        domain_freshness = (
            {domain: self.freshness for domain in SOURCE_FRESHNESS_DOMAINS}
            if self.domain_freshness is None else dict(self.domain_freshness)
        )
        if set(domain_freshness) != set(SOURCE_FRESHNESS_DOMAINS):
            raise ValueError(
                "domain freshness must contain exactly hero, quota, and sessions"
            )
        if any(value not in _FRESHNESS for value in domain_freshness.values()):
            raise ValueError("unsupported domain freshness")
        if not isinstance(self.data_version, str):
            raise ValueError("data_version must be a string")
        if self.availability != "unavailable":
            _nonempty_string(self.data_version, "data_version")
        if self.last_success_at is not None:
            if self.last_success_at.tzinfo is None or self.last_success_at.utcoffset() is None:
                raise ValueError("last_success_at must be timezone-aware")
            object.__setattr__(
                self, "last_success_at", self.last_success_at.astimezone(dt.timezone.utc),
            )
        warnings = tuple(self.warnings)
        if not all(isinstance(item, SourceDashboardWarning) for item in warnings):
            raise ValueError("warnings must contain SourceDashboardWarning values")
        capabilities = {
            _nonempty_string(name, "capability name"): value
            for name, value in self.capabilities.items()
        }
        if not all(isinstance(value, CapabilityRecord) for value in capabilities.values()):
            raise ValueError("capabilities must contain CapabilityRecord values")
        object.__setattr__(self, "warnings", warnings)
        object.__setattr__(self, "capabilities", _freeze(capabilities))
        object.__setattr__(self, "domain_freshness", _freeze(domain_freshness))
        if self.data is not None:
            object.__setattr__(self, "data", _freeze(self.data))
        if self.clock_data is not None:
            object.__setattr__(self, "clock_data", _freeze(self.clock_data))
        if self.sync is not None:
            object.__setattr__(self, "sync", _freeze(self.sync))
        if self.account_scope is not None:
            object.__setattr__(self, "account_scope", _freeze(self.account_scope))
        if self.combined_accounting is not None:
            object.__setattr__(
                self, "combined_accounting", _freeze(self.combined_accounting),
            )
        if self.aggregate_scope is not None:
            object.__setattr__(
                self, "aggregate_scope", _freeze(self.aggregate_scope),
            )
        if self.private_session_labels is not None:
            private_session_labels = {
                _nonempty_string(key, "private session label key"):
                _nonempty_string(value, "private session label")
                for key, value in self.private_session_labels.items()
            }
            object.__setattr__(
                self, "private_session_labels", _freeze(private_session_labels),
            )
        if self.hero_cohort is not None:
            # #769 S6 / #753. Refused rather than dropped, because a cohort
            # carrying transcript-derived titles would be a disclosure surface
            # the request privacy gate never sees, and silently stripping the
            # key would let the wrong construction ship unnoticed.
            #
            # The check is a positive whitelist rather than a list of the two
            # names known to be harmful. A denylist admits every key nobody
            # thought of, which is the wrong default for a published surface;
            # the cohort's shape is fixed at exactly these three members, so
            # naming them is both stricter and easier to keep true. It
            # constrains the TOP LEVEL only, because the operand vocabulary
            # inside `accounts` is the builder's and importing it here would
            # invert this module's dependency direction.
            unexpected = sorted(
                set(self.hero_cohort) - {"hero", "accounts", "validity"}
            )
            if unexpected:
                raise ValueError(
                    "hero_cohort must carry only hero, accounts and validity, "
                    f"not {', '.join(unexpected)}"
                )
            object.__setattr__(self, "hero_cohort", _freeze(self.hero_cohort))
        if self.metadata_health is not None:
            object.__setattr__(
                self, "metadata_health",
                _validated_metadata_health(self.metadata_health),
            )


@dataclass(frozen=True)
class SourceDashboardBundle:
    """The complete source state published once with a dashboard snapshot."""

    source_schema_version: int
    default_source: DashboardSelection
    source_order: tuple[DashboardSelection, ...]
    sources: Mapping[DashboardSelection, SourceDashboardState]
    #: #862 §5.10: the ``(claude, codex)`` source-deletion counts the bundle
    #: was built at (server-private, never serialized). The next build reuses
    #: or retains a provider's prior state only at an equal count.
    retractions: tuple[int, int] = (0, 0)
    #: #1146: ``default_source`` is not decided yet (`default_source`).
    default_source_pending: bool = False

    def __post_init__(self) -> None:
        if self.source_schema_version != SOURCE_SCHEMA_VERSION:
            raise ValueError("unsupported source schema version")
        if self.default_source not in _PHYSICAL_SOURCES:
            raise ValueError("default source must be a physical provider")
        if tuple(self.source_order) != SOURCE_ORDER:
            raise ValueError(f"source order must be {SOURCE_ORDER!r}")
        sources = dict(self.sources)
        if set(sources) != set(SOURCE_ORDER):
            raise ValueError(
                "sources must contain exactly " + ", ".join(SOURCE_ORDER))
        for source, state in sources.items():
            validate_dashboard_selection(source)
            if not isinstance(state, SourceDashboardState) or state.source != source:
                raise ValueError("source state must match its source key")
        object.__setattr__(self, "sources", _freeze(sources))


def _typed_identity_part(value: object) -> object:
    """Return an unambiguous, canonical JSON-safe identity fragment."""
    if value is None:
        return ["null", None]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["int", value]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("identity float must be finite")
        return ["float", value.hex()]
    if isinstance(value, str):
        return ["str", _nonempty_string(value, "identity part")]
    if isinstance(value, (tuple, list)):
        return ["sequence", [_typed_identity_part(item) for item in value]]
    raise ValueError("identity parts must be typed JSON scalar or sequence values")


def dashboard_resource_key(resource: object, source: object, *identity_parts: object) -> str:
    """Build a non-reversible, provider-qualified resource identifier.

    The digest covers typed values, so e.g. ``1`` cannot collide with ``"1"``.
    Raw roots, native IDs, and compound identity values are never encoded in
    the returned key.
    """
    kind = _nonempty_string(resource, "resource")
    if not _RESOURCE_RE.fullmatch(kind):
        raise ValueError("resource must use lowercase snake-case")
    provider = validate_physical_source(source)
    if not identity_parts:
        raise ValueError("at least one identity part is required")
    canonical = json.dumps(
        {
            "identity": [_typed_identity_part(part) for part in identity_parts],
            "resource": kind,
            "source": provider,
            "version": 1,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    digest = hashlib.sha256(b"cctally-dashboard-resource-v1\0" + canonical).digest()
    token = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{kind}:{token}"


def degrade_source_state(
    prior: SourceDashboardState,
    warning: SourceDashboardWarning,
) -> SourceDashboardState:
    """Retain one complete prior source generation during a transient failure."""
    if not isinstance(prior, SourceDashboardState):
        raise ValueError("prior must be a SourceDashboardState")
    if not isinstance(warning, SourceDashboardWarning):
        raise ValueError("warning must be a SourceDashboardWarning")
    # There must be a coherent prior generation to retain. An unavailable prior
    # carries no data and an empty ``data_version``; degrading it to ``partial``
    # would build an invalid state (the non-empty-data_version invariant only
    # exempts ``unavailable``) and raise. Stay unavailable, carrying the new
    # warning — this is the 2nd+ consecutive failing sync of a degraded provider.
    if prior.availability == "unavailable" or not prior.data_version:
        return unavailable_source_state(prior.source, warning)
    return SourceDashboardState(
        source=prior.source,
        availability="partial",
        freshness="stale",
        warnings=(warning,),
        data_version=prior.data_version,
        last_success_at=prior.last_success_at,
        capabilities=prior.capabilities,
        data=prior.data,
        domain_freshness={
            domain: "stale" for domain in SOURCE_FRESHNESS_DOMAINS
        },
        clock_data=prior.clock_data,
        # #556 S1 §3.8: a degraded generation must not LOSE the count. Dropping
        # it here would turn a transient provider failure into
        # `account_scope_unresolved` on an install whose count read fine.
        account_scope=prior.account_scope,
        combined_accounting=prior.combined_accounting,
        private_session_labels=prior.private_session_labels,
        # #556 S2 §3.6: the carrier travels with the rows it describes. A
        # degraded generation retains `prior.data`, so it must retain the range
        # that bounded those rows — re-deriving it from the current tick would
        # publish a range the retained rows do not cover.
        aggregate_scope=prior.aggregate_scope,
        # #769 S6 / #753: a degraded generation republishes `prior.data`, so it
        # must keep the cohort that certifies the hero inside it. Dropping it
        # here would send the next incoherent tick to Pending on a process that
        # HAD published a coherent hero.
        hero_cohort=prior.hero_cohort,
        # #834 S2 (#828, #829): a degraded generation republishes `prior.data`,
        # so it must republish what that generation knew about its own Codex
        # metadata. Dropping it here would turn a transient ingest failure into
        # an unknown metadata health on an install whose probe read fine.
        metadata_health=prior.metadata_health,
        # #1179: so also which of those rows are missing.
        panel_read_failures=prior.panel_read_failures,
    )


def source_read_failures(
    state: SourceDashboardState, account_key: str | None = None,
) -> frozenset[str]:
    """The failed panel reads behind what ``state`` shows (#1179 spec §5.4).

    With ``account_key`` (an account that has a published child) that child's
    own, plus the provider's ``alerts``, the one read the children share;
    otherwise the provider's, plus ``blocks`` when any child's failed, because
    the merged Blocks list is the union of the children's."""
    own, accounts = state.panel_read_failures
    by_account = dict(accounts)
    if account_key is not None:
        return frozenset(by_account.get(account_key, ())) | (
            frozenset(own) & {"alerts"})
    return frozenset(own) | {
        read for reads in by_account.values() for read in reads
        if read == "blocks"}


def unavailable_source_state(
    source: PhysicalSource,
    warning: SourceDashboardWarning,
) -> SourceDashboardState:
    """Return a safe failure state when no coherent generation exists yet."""
    validate_physical_source(source)
    if not isinstance(warning, SourceDashboardWarning):
        raise ValueError("warning must be a SourceDashboardWarning")
    return SourceDashboardState(
        source=source,
        availability="unavailable",
        freshness="stale",
        warnings=(warning,),
        data_version="",
        last_success_at=None,
        capabilities={},
        data=None,
        domain_freshness={
            domain: "stale" for domain in SOURCE_FRESHNESS_DOMAINS
        },
    )


def source_domain_freshness(
    state: SourceDashboardState,
    domain: FreshnessDomain,
) -> Freshness:
    """Return one domain value with the frozen legacy-provider fallback."""
    if domain not in SOURCE_FRESHNESS_DOMAINS:
        raise ValueError("unsupported freshness domain")
    mapping = getattr(state, "domain_freshness", None)
    if isinstance(mapping, Mapping):
        value = mapping.get(domain)
        if value in _FRESHNESS:
            return value
    provider = getattr(state, "freshness", "stale")
    return provider if provider in _FRESHNESS else "stale"


def _coherent_provider(state: SourceDashboardState) -> bool:
    """Whether a generation's data may be COMPOSED into the All source.

    #834 S2 (#830): this predicate deliberately still admits ``partial``, and
    it is not the one that decides reuse. The two questions are different. A
    fresh partial provider's data is real — an incomplete Codex project
    attribution withholds Projects and nothing else — and #556 S2 §3.7 settled
    that withholding a whole cross-provider ranking over it would discard that
    real data. Narrowing this predicate would also turn the precise
    ``account_scope_unresolved`` combined cause into the blunt
    ``provider_incoherent`` on every install whose registry read failed, which
    is the opposite of what #819 established.

    Reuse asks whether the SAME OBJECT may be published again unexamined, and
    is answered by ``_reusable_provider`` below.
    """
    return (
        state.availability in ("ok", "empty", "partial")
        and state.freshness == "fresh"
        and bool(state.data_version)
        and state.data is not None
    )


def _reusable_provider(state: SourceDashboardState) -> bool:
    """Whether the exact prior object may be republished without rebuilding.

    #834 S2 (#830): ``partial`` is NOT reusable. The docstring on the function
    this serves has always said a degraded generation does not qualify;
    admitting ``partial`` is what let a provider that reports
    ``freshness="fresh"`` hand the same degraded object back for the life of
    the process, because the reuse version is an identity digest that a
    transient read failure does not move.

    A RETRYABLE metadata-health result is refused for the same reason, and
    refusing it needs its own clause because ``availability`` does not carry
    it. That field is ``partial`` only when the accounting capture counted
    incomplete rows, a hero projection failed or the account registry could
    not be read; a detail-probe read failure sets none of those, so the
    generation stays ``ok`` and the clause above admitted it. The result was
    the exact defect this function was written to end, one state later: a
    ``transient_read_failure`` republished unexamined for the life of the
    process, while the note on screen promised it would retry on the next
    refresh and the payload said ``retryable: true``. Both were false.

    ``retryable`` is the right predicate rather than a state name, because the
    factory derives it: only ``transient_read_failure`` carries it, and a
    ``malformed_row_partial`` deliberately does not, since rebuilding the
    cache clears that one and refreshing the dashboard does not.

    Throttling a REPEATED structural cause is ``_lib_source_retry``'s job, not
    this predicate's: this stays a pure statement about reuse eligibility. A
    transient cause is never throttled there, so refusing it here means the
    next tick genuinely re-reads, which is what makes the promise true.
    """
    health = state.metadata_health
    if health is not None and bool(health.get("retryable")):
        return False
    return _coherent_provider(state) and state.availability != "partial"


def reuse_coherent_source_state(
    prior: SourceDashboardState | None,
    *,
    data_version: str,
) -> SourceDashboardState | None:
    """Return the exact prior object only for an unchanged coherent source.

    A stale/partial object deliberately does not qualify: the next coherent
    rebuild must construct a replacement so it clears the transient warning
    rather than preserving an old degraded generation indefinitely.
    """
    if prior is None:
        return None
    if not isinstance(prior, SourceDashboardState):
        raise ValueError("prior must be a SourceDashboardState or None")
    return prior if _reusable_provider(prior) and prior.data_version == data_version else None


#: The complete warning-code set of a settled cycle-unavailable generation.
SETTLED_CODEX_CYCLE_WARNING_CODES = frozenset(("codex_cycle_unavailable",))


def settled_codex_cycle_unavailable(state: object) -> bool:
    """Whether a Codex generation is the SETTLED cycle-unavailable state (#857).

    The one Codex-only predicate both TUI retention legs consult. It names the
    everyday state of an install that has not used Codex since its last weekly
    reset: the build SUCCEEDED, every domain it publishes is current, and the
    only thing withheld is the hero, because no native weekly boundary contains
    ``now``. That is ``partial`` and ``fresh`` with data present and exactly one
    warning code, ``codex_cycle_unavailable``.

    It is deliberately narrower than "partial for a known cause". Every
    neighbour still rebuilds: a composite with an incoherent projection (the
    certificate-recovery case), an unresolved account scope (#819), incomplete
    metadata (the retry kernel's own business), an unknown code, stale or
    missing data, a failed aggregate fold, and a RETRYABLE metadata carrier,
    which no reuse or retention gate may admit (#846). The cause is NOT added to
    ``_lib_source_retry.RETAINABLE_PARTIAL_CAUSES``: that allowlist also decides
    composite keys, and this state is not a throttled retry but a generation
    with nothing left to retry.

    This predicate states only the SHAPE. Whether the shape may be republished
    this tick is the caller's question — its captured input identity must still
    be current and its decision deadline must not have passed — because only
    the caller holds the current identity and the clock.
    """
    if not isinstance(state, SourceDashboardState) or state.source != "codex":
        return False
    if (
        state.availability != "partial"
        or state.freshness != "fresh"
        or state.data is None
        or not state.data_version
    ):
        return False
    if frozenset(
        warning.code for warning in state.warnings
    ) != SETTLED_CODEX_CYCLE_WARNING_CODES:
        return False
    health = state.metadata_health
    if health is not None and bool(health.get("retryable")):
        return False
    return not aggregate_scope_failed(state)


# === #556 S1 — the typed combined outcome (spec §3.5, §3.7) =================
#
# `combined` is the sum, over both providers, of that provider's accounting
# actuals within its OWN current cycle: Claude's subscription week and Codex's
# native 7-day cycle. The two legs are deliberately not one shared range — the
# property bought is that each leg reconciles with its provider tab, and each
# leg therefore names the cycle it covers.

_PROVIDER_LABELS: Mapping[str, str] = MappingProxyType(
    {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"},
)
_LEG_PERIOD_KINDS: Mapping[str, tuple[str, str, str, str]] = MappingProxyType({
    # provider -> (kind, label, hero container key, (start key, end key))
    "claude": ("subscription_week", "Claude subscription week",
               "current_week", "week_start_at|reset_at_utc"),
    "codex": ("native_7_day_cycle", "Codex native 7-day cycle",
              "cycle", "start_at|resets_at"),
    "antigravity": ("calendar_week", "Antigravity calendar week",
                    "period", "start_at|end_at"),
})


@dataclass(frozen=True)
class _CombinedCause:
    """One reason the combined figure is withheld, with its precedence rank."""

    precedence: int
    provider: PhysicalSource
    code: str
    detail: Mapping[str, object] | None = None


def _cause_message(cause: _CombinedCause) -> str:
    """Public-safe prose for one cause. Never echoes a rejected value."""
    provider = _PROVIDER_LABELS.get(cause.provider, cause.provider)
    detail = cause.detail or {}
    if cause.code in _ANTIGRAVITY_QUALIFICATIONS:
        return _ANTIGRAVITY_QUALIFICATIONS[cause.code]
    if cause.code == "provider_incoherent":
        return (
            f"{provider} data is not current, so a combined total is withheld."
        )
    if cause.code == "account_scope_unresolved":
        return (
            f"{provider}'s account count could not be read, so a combined "
            "total is withheld."
        )
    if cause.code == "account_cost_unresolved":
        return f"{provider} account spend could not be certified."
    if cause.code == "account_cycle_unresolved":
        return f"{provider} account cycle bounds could not be certified."
    if cause.code == "account_reconciliation_failed":
        return f"{provider} account cards did not reconcile with accounting."
    if cause.code == "claude_cycle_unresolved":
        return "Claude's current subscription week could not be resolved."
    if cause.code == "codex_projection_incoherent":
        return "Codex quota projection is unavailable."
    if cause.code == "codex_cycle_unavailable":
        return "Codex native reset cycle is unavailable."
    if cause.code == "invalid_counter":
        return (
            f"{provider} reported an unusable {detail.get('field')} counter "
            f"({detail.get('reason')})."
        )
    return f"{provider} data cannot contribute to a combined total."


def _combined_hero(state: SourceDashboardState) -> Mapping[str, object] | None:
    data = state.data
    if not isinstance(data, Mapping):
        return None
    hero = data.get("hero")
    return hero if isinstance(hero, Mapping) else None


def _real_account_count(state: SourceDashboardState) -> int | None:
    """The provider's authoritative REAL account count, or ``None``.

    ``None`` is UNRESOLVED and fails closed (§3.8). Decoration is never
    inferred from published data, because both physical builders swallow a
    decoration-read failure and fall back to the undecorated shape.
    """
    scope = getattr(state, "account_scope", None)
    if not isinstance(scope, Mapping):
        return None
    count = scope.get("real_account_count")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    return count


def _counter_reason(value: object, *, integral: bool) -> str | None:
    """Return why ``value`` is unusable as a counter, or ``None`` if it is fine.

    Booleans are rejected: ``True`` is an ``int`` in Python, and a flag that
    leaked into a counter slot would otherwise be summed as 1.
    """
    if value is None:
        return "missing"
    if isinstance(value, bool):
        return "non_integer"
    if integral:
        if not isinstance(value, int):
            return "non_integer"
    else:
        if not isinstance(value, (int, float)):
            return "non_integer"
        if not math.isfinite(value):
            return "non_finite"
    return "negative" if value < 0 else None


def _period_instant(value: object) -> str | None:
    """One canonical UTC spelling for a published period bound.

    The two providers reach this with different spellings of the same
    convention — Claude's bounds arrive from the legacy envelope's `_iso_z`
    (`...Z`) and Codex's from `datetime.isoformat()` (`...+00:00`). Publishing
    both would make every client parse two forms of one field for no reason.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _aware_period_instant(value: object) -> str | None:
    """Canonicalize an explicitly aware bound; naive values fail closed."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


_ACCOUNT_PERIOD_KINDS: Mapping[PhysicalSource, frozenset[str]] = MappingProxyType({
    "claude": frozenset({"subscription_week"}),
    "codex": frozenset({"native_7_day_cycle", "trailing_7_day_cycle"}),
})


def _decorated_combined_leg(
    state: SourceDashboardState,
    provider: PhysicalSource,
) -> tuple[Mapping[str, object] | None, tuple[_CombinedCause, ...]]:
    """Validate a decorated provider's frozen card certificate at composition."""
    carrier = state.combined_accounting
    if not isinstance(carrier, Mapping):
        return None, (_CombinedCause(
            5, provider, "account_reconciliation_failed"),)
    if carrier.get("scope") != "account_cycles":
        return None, (_CombinedCause(
            5, provider, "account_reconciliation_failed"),)
    status = carrier.get("status")
    if status == "unresolved":
        cause = carrier.get("cause")
        if cause == "account_cost_unresolved":
            return None, (_CombinedCause(3, provider, cause),)
        if cause == "account_cycle_unresolved":
            return None, (_CombinedCause(4, provider, cause),)
        return None, (_CombinedCause(
            5, provider, "account_reconciliation_failed"),)
    if status != "certified":
        return None, (_CombinedCause(
            5, provider, "account_reconciliation_failed"),)

    data = state.data
    cards = data.get("accounts") if isinstance(data, Mapping) else None
    contributions = carrier.get("contributions")
    if not isinstance(cards, (tuple, list)) or not isinstance(
        contributions, (tuple, list)
    ):
        return None, (_CombinedCause(
            5, provider, "account_reconciliation_failed"),)

    card_rows: list[tuple[str, float]] = []
    for card in cards:
        if not isinstance(card, Mapping):
            return None, (_CombinedCause(
                5, provider, "account_reconciliation_failed"),)
        key = card.get("accountKey")
        cost = card.get("spendUsd")
        if (
            not isinstance(key, str) or not key
            or _counter_reason(cost, integral=False) is not None
        ):
            return None, (_CombinedCause(
                5, provider, "account_reconciliation_failed"),)
        card_rows.append((key, float(cost)))
    card_keys = [key for key, _cost in card_rows]
    if len(card_keys) != len(set(card_keys)):
        return None, (_CombinedCause(
            5, provider, "account_reconciliation_failed"),)

    public_rows: list[dict[str, object]] = []
    contribution_keys: list[str] = []
    for index, contribution in enumerate(contributions):
        if not isinstance(contribution, Mapping):
            return None, (_CombinedCause(
                5, provider, "account_reconciliation_failed"),)
        key = contribution.get("account_key")
        cost = contribution.get("cost_usd")
        if (
            not isinstance(key, str) or not key
            or _counter_reason(cost, integral=False) is not None
        ):
            return None, (_CombinedCause(
                5, provider, "account_reconciliation_failed"),)
        contribution_keys.append(key)
        period = contribution.get("period")
        if not isinstance(period, Mapping):
            return None, (_CombinedCause(4, provider, "account_cycle_unresolved"),)
        kind = period.get("kind")
        start_at = _aware_period_instant(period.get("start_at"))
        end_at = _aware_period_instant(period.get("end_at"))
        start_instant = (
            dt.datetime.fromisoformat(start_at.replace("Z", "+00:00"))
            if start_at is not None else None
        )
        end_instant = (
            dt.datetime.fromisoformat(end_at.replace("Z", "+00:00"))
            if end_at is not None else None
        )
        if (
            kind not in _ACCOUNT_PERIOD_KINDS[provider]
            or start_instant is None or end_instant is None
            or start_instant >= end_instant
        ):
            return None, (_CombinedCause(4, provider, "account_cycle_unresolved"),)
        if index >= len(card_rows):
            return None, (_CombinedCause(
                5, provider, "account_reconciliation_failed"),)
        card_key, card_cost = card_rows[index]
        if key != card_key or abs(float(cost) - card_cost) > 1e-9:
            return None, (_CombinedCause(
                5, provider, "account_reconciliation_failed"),)
        public_rows.append({
            "account_key": key,
            "cost_usd": card_cost,
            "period": {
                "kind": kind, "start_at": start_at, "end_at": end_at,
            },
        })
    if contribution_keys != card_keys:
        return None, (_CombinedCause(
            5, provider, "account_reconciliation_failed"),)

    total = math.fsum(cost for _key, cost in card_rows)
    # The cards and their certified contributions above (keys, order, costs
    # within 1e-9, periods) are what certify the leg, and the headline is their
    # sum. A decorated Codex hero IS that sum (`build_codex_source_state`), so
    # it must still agree. A decorated Claude hero is not: under #836's U3 it is
    # the DISPLAYED account's own spend, by design one card rather than all of
    # them, so requiring equality would withhold the combined headline on every
    # multi-account Claude install.
    if provider != "claude":
        hero = _combined_hero(state)
        hero_cost = hero.get("cost_usd") if hero is not None else None
        if (
            _counter_reason(hero_cost, integral=False) is not None
            or abs(float(hero_cost) - total) > 1e-9
        ):
            return None, (_CombinedCause(
                5, provider, "account_reconciliation_failed"),)
    return {
        "state": "current",
        "scope": "account_cycles",
        "cost_usd": total,
        "total_tokens": None,
        "accounts": tuple(public_rows),
    }, ()


def _parse_alerted_at(value: object) -> dt.datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"alerted_at must be a non-empty ISO-8601 string, got {value!r}")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"unparseable alerted_at {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"naive alerted_at {value!r}; an aware instant is required")
    return parsed.astimezone(dt.timezone.utc)


def canonical_alerted_at(value: object) -> str:
    """Normalize an aware ISO-8601 firing instant to one UTC ``Z`` spelling.

    #556 S3 §2.2. The union sorted on a field one writer never wrote, so a
    missing or malformed value must raise here rather than degrade to a
    sentinel that sorts silently. A whole-second instant keeps its historical
    ``…SSZ`` spelling. #869 F14: a Codex budget crossing records the exact
    microsecond cutoff its spend scan used, so a sub-second instant keeps its
    six-digit fraction instead of being truncated into a tie with a Claude
    alert from the same second. This value is for publication; ordering uses
    :func:`alerted_at_order_key`, because two widths do not sort as text.
    """
    parsed = _parse_alerted_at(value)
    if parsed.microsecond:
        return parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def alerted_at_order_key(value: object) -> str:
    """The full firing instant as fixed-width UTC text: ``…SS.ffffffZ``.

    #869 F14. Every truncation and union across vendors compares firing
    instants, and a whole-second Claude alert must sort before a Codex alert
    fired later in the same second. Fixed width makes text order equal instant
    order, and :func:`alerted_at_order_key_sql` produces the same string in
    SQLite. Raises exactly as :func:`canonical_alerted_at` does.
    """
    return _parse_alerted_at(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _alerted_at_fraction_digits_sql(column: str) -> str:
    """Every digit after the seconds' ``.``, up to the zone designator."""
    tail = f"substr({column}, 21)"
    return (
        f"substr({tail}, 1, CASE "
        f"WHEN instr({tail}, 'Z') > 0 THEN instr({tail}, 'Z') - 1 "
        f"WHEN instr({tail}, '+') > 0 THEN instr({tail}, '+') - 1 "
        f"WHEN instr({tail}, '-') > 0 THEN instr({tail}, '-') - 1 "
        f"ELSE length({tail}) END)"
    )


def _alerted_at_fraction_sql(column: str) -> str:
    """The six-digit sub-second fraction of an ISO-8601 value, in SQLite.

    SQLite's date functions keep only milliseconds, so the fraction is read
    from the text itself. A UTC offset is a whole number of minutes, so the
    source fraction is also the UTC instant's fraction.
    """
    digits = _alerted_at_fraction_digits_sql(column)
    return (
        f"(CASE WHEN substr({column}, 20, 1) = '.' "
        f"THEN substr({digits} || '000000', 1, 6) ELSE '000000' END)"
    )


def _alerted_at_whole_second_sql(column: str) -> str:
    """The value with its sub-second fraction removed, zone kept.

    SQLite before 3.46 rounds a parsed fraction to the nearest millisecond, so
    ``…00.999999`` formats as second ``01`` there and as ``00`` on later
    versions. The seconds part must come from the whole second alone; the
    fraction is supplied from the text by :func:`_alerted_at_fraction_sql`.
    """
    digits = _alerted_at_fraction_digits_sql(column)
    return (
        f"(CASE WHEN substr({column}, 20, 1) = '.' "
        f"THEN substr({column}, 1, 19) || "
        f"substr({column}, 21 + length({digits})) ELSE {column} END)"
    )


def _alerted_at_malformed_fraction_sql(column: str) -> str:
    """True when the value has a ``.`` fraction that is not all digits.

    :func:`_alerted_at_whole_second_sql` cuts the fraction out before
    ``strftime`` parses the rest, so ``strftime`` alone no longer rejects
    ``…00.abcZ``; this guard keeps such a value ``NULL``, as Python rejects it.
    """
    digits = _alerted_at_fraction_digits_sql(column)
    return (
        f"(substr({column}, 20, 1) = '.' AND {digits} GLOB '*[^0-9]*')"
    )


def alerted_at_order_key_sql(column: str = "alerted_at") -> str:
    """The SQL twin of :func:`alerted_at_order_key`, for ``ORDER BY … LIMIT``.

    #556 S3 §2.3 / #869 F14. Every per-axis ``LIMIT`` decides MEMBERSHIP, not
    merely order, so it must compare the full instant: two rows fired in the
    same second are otherwise tie-broken by an unrelated column and the newer
    one can be dropped before any later projection sees it. SQLite parses the
    offset for the seconds part and the text supplies the fraction, so for
    every aware spelling this returns the Python helper's string —
    ``tests/test_556_s3_alert_ordering.py`` pins that agreement. A naive value
    is read as UTC here where the Python helper raises; an unparseable value
    yields ``NULL``, which sorts last under ``DESC``. The two disagree on
    spellings Python 3.11+ also accepts (``+05``, ``+0500``, a ``,`` fraction),
    but every ``alerted_at`` writer stores Python ``isoformat()`` UTC text
    (``…SS[.ffffff]Z`` or ``…SS[.ffffff]+00:00``), on which they agree. The
    expression names ``column`` several times, so a bound parameter must be
    numbered (``?1``).
    """
    whole = _alerted_at_whole_second_sql(column)
    return (
        f"(CASE WHEN {_alerted_at_malformed_fraction_sql(column)} THEN NULL "
        f"ELSE strftime('%Y-%m-%dT%H:%M:%S', {whole}) || '.' || "
        f"{_alerted_at_fraction_sql(column)} || 'Z' END)"
    )


#: Every table with stored alert times, in the order its findings are named:
#: what one row alerts about, and the column that says whose it is.
_ALERT_TIME_TABLES = (
    ("percent_milestones", "weekly", None),
    ("five_hour_milestones", "5-hour", None),
    ("budget_milestones", "budget", "vendor"),
    ("projected_milestones", "projected", "metric"),
    ("project_budget_milestones", "project budget", None),
    ("quota_threshold_events", "quota", "source"),
)
_PROVIDER_NAMES = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}


@dataclass(frozen=True)
class AlertTimeFinding:
    """One stored alert whose time cannot be read (#575). ``label`` names it
    to the user, as in ``Claude weekly``."""

    provider: str
    table: str
    row_id: int
    column: str
    label: str


def unreadable_alert_times(conn: sqlite3.Connection) -> "tuple[AlertTimeFinding, ...]":
    """Every stored alert that no list can place in time (#575).

    A time is readable when Python parses it as an aware instant and gets the
    same key as the SQL that ranks the rows before a ``LIMIT``; on any other
    value the two orders can disagree about which alerts exist. A row without
    a time was never alerted. A table that the store lacks has no rows."""
    found = []
    key = alerted_at_order_key_sql()
    for table, axis, owner in _ALERT_TIME_TABLES:
        try:
            rows = conn.execute(
                f"SELECT rowid, alerted_at, {key}, {owner or 'NULL'} FROM {table} "
                "WHERE alerted_at IS NOT NULL").fetchall()
        except sqlite3.OperationalError as exc:
            if not str(exc).startswith("no such "):
                raise
            continue
        for row_id, value, ranked, whose in sorted(rows, key=lambda row: row[0]):
            try:
                if alerted_at_order_key(value) == ranked:
                    continue
            except (ValueError, OverflowError):
                pass
            if owner == "metric":
                provider = "codex" if whose == "codex_budget_usd" else "claude"
            else:
                provider = str(whose or "claude")
            found.append(AlertTimeFinding(
                provider, table, int(row_id), "alerted_at",
                f"{_PROVIDER_NAMES.get(provider, provider)} {axis}"))
    return tuple(found)


def exclude_unreadable(findings, table: str, alias: str = "") -> str:
    """The ``AND`` clause that keeps ``table``'s unreadable rows out of a list
    before its own limit; empty when it has none."""
    rows = ", ".join(str(f.row_id) for f in findings if f.table == table)
    prefix = f"{alias}." if alias else ""
    return f" AND {prefix}rowid NOT IN ({rows})" if rows else ""


def canonical_alerted_at_sql(column: str = "alerted_at") -> str:
    """The SQL twin of :func:`canonical_alerted_at`, for the same spelling.

    #556 S3 §2.3 / #869 F14. It agrees with the Python helper for every aware
    spelling, including a sub-second one, and is kept so a writer emitting a
    spelling only one side understands surfaces in the agreement test. It is
    variable-width, so it never orders a ``LIMIT``; that is
    :func:`alerted_at_order_key_sql`'s job.
    """
    fraction = _alerted_at_fraction_sql(column)
    whole = _alerted_at_whole_second_sql(column)
    return (
        f"(CASE WHEN {_alerted_at_malformed_fraction_sql(column)} THEN NULL "
        f"WHEN {fraction} = '000000' "
        f"THEN strftime('%Y-%m-%dT%H:%M:%SZ', {whole}) "
        f"ELSE strftime('%Y-%m-%dT%H:%M:%S', {whole}) || '.' || {fraction} "
        f"|| 'Z' END)"
    )


def _leg_period(
    provider: PhysicalSource, hero: Mapping[str, object] | None,
) -> Mapping[str, object] | None:
    """The named cycle a `current` leg covers, or ``None`` when unresolvable."""
    kind, label, container_key, bound_keys = _LEG_PERIOD_KINDS[provider]
    container = hero.get(container_key) if isinstance(hero, Mapping) else None
    if not isinstance(container, Mapping):
        return None
    start_key, end_key = bound_keys.split("|")
    start_at = _period_instant(container.get(start_key))
    end_at = _period_instant(container.get(end_key))
    if start_at is None or end_at is None:
        return None
    return {
        "kind": kind, "label": label, "start_at": start_at, "end_at": end_at,
    }


_CODEX_HERO_FAILURE_ORDER: tuple[str, ...] = (
    "codex_projection_incoherent", "codex_cycle_unavailable",
)


def _codex_hero_failure_codes(state: SourceDashboardState) -> tuple[str, ...]:
    """EVERY Codex hero failure present, in the order §3.7 fixes.

    Codex computes projection coherence and cycle resolution independently and
    emits BOTH warnings, so §3.5 lists both as causes and §3.7 fixes their
    order: an incoherent projection certificate invalidates the evidence the
    cycle resolution rests on, and is therefore the earlier cause. The first
    element is the winner, so the top-level `code` is unchanged by listing the
    rest.
    """
    codes = {warning.code for warning in state.warnings}
    found = tuple(code for code in _CODEX_HERO_FAILURE_ORDER if code in codes)
    if found:
        return found
    # No warning names the failure — fall back to the hero capability's own
    # semantics, which can only describe one of the two.
    capability = state.capabilities.get("hero")
    semantics = capability.semantics if capability is not None else None
    if semantics == "projection-incoherent":
        return ("codex_projection_incoherent",)
    return ("codex_cycle_unavailable",)


def _combined_leg(
    state: SourceDashboardState, provider: PhysicalSource,
) -> tuple[Mapping[str, object] | None, tuple[_CombinedCause, ...]]:
    """Build one leg, or the causes that stop it contributing.

    A leg is `empty` when the provider reports no accounting AND no cycle:
    `availability == "empty"` and no period resolves. Both halves are needed.
    `availability` alone is not the fact, because it is computed over the
    dashboard's VISIBLE range while Codex's hero is a separate cycle-bounded
    read — a Codex provider can be `empty` in the visible range while its
    current cycle holds real spend. An unresolved period alone is not the fact
    either, because for Claude that is a FAILURE when accounting exists
    (§3.7, "empty versus unresolved").
    """
    hero = _combined_hero(state)
    capability = state.capabilities.get("hero")
    if capability is None or capability.status not in {"supported", "derived"}:
        codes = (
            _codex_hero_failure_codes(state) if provider == "codex"
            else ("claude_cycle_unresolved",)
        )
        return None, tuple(
            _CombinedCause(6, provider, code) for code in codes
        )
    cost = hero.get("cost_usd") if hero is not None else None
    tokens = hero.get("total_tokens") if hero is not None else None
    period = _leg_period(provider, hero)
    if period is None and state.availability == "empty":
        if provider == "claude" and not source_read_failures(
                state).isdisjoint(("current-week", "daily")):
            # #1179: `empty` here says only that a read failed; nothing
            # established that the provider has no spend.
            return None, (
                _CombinedCause(6, provider, "claude_cycle_unresolved"),)
        # Numeric zeros and no period, so nothing presents `$0` as observed
        # spend inside a named cycle.
        return {
            "state": "empty", "scope": "provider_cycle",
            "cost_usd": 0.0, "total_tokens": 0,
        }, ()
    if provider == "claude" and cost is None and tokens is None:
        # Accounting exists but no subscription week resolved. Claude's hero
        # capability stays `supported` in that state, so this is its own
        # detection rather than the capability branch above.
        return None, (_CombinedCause(6, provider, "claude_cycle_unresolved"),)
    causes = tuple(
        _CombinedCause(
            7, provider, "invalid_counter", {"field": field, "reason": reason},
        )
        for field, reason in (
            ("cost_usd", _counter_reason(cost, integral=False)),
            ("total_tokens", _counter_reason(tokens, integral=True)),
        )
        if reason is not None
    )
    if causes:
        return None, causes
    return {
        "state": "current",
        "scope": "provider_cycle",
        "cost_usd": float(cost),
        "total_tokens": int(tokens),
        **({"period": period} if period is not None else {}),
    }, ()


def _combined_qualifications(
    legs: Mapping[str, Mapping[str, object]],
    claude: SourceDashboardState,
    codex: SourceDashboardState,
) -> tuple[Mapping[str, object], ...]:
    """Notes that qualify a PUBLISHED figure (§4.3). Empty means omit the key."""
    qualifications: list[Mapping[str, object]] = []
    for provider in ("claude", "codex"):
        if legs[provider].get("state") == "empty":
            label = _PROVIDER_LABELS[provider]
            qualifications.append({
                "code": "provider_empty",
                "message": f"{label} has no accounting in its current cycle.",
                "provider": provider,
            })
    # public #5: the Codex ingest backlog is LIFTED here rather than read from
    # the provider field by the All surfaces, so the figure and its disclosure
    # cannot disagree. The provider field stays published for the Codex tab.
    data = codex.data
    backlog = data.get("ingest_backlog") if isinstance(data, Mapping) else None
    if isinstance(backlog, Mapping) and backlog:
        qualifications.append({
            "code": "codex_ingest_backlog",
            "message": (
                "Codex has pending accounting to ingest, so its cycle total "
                "may be incomplete."
            ),
            "provider": "codex",
        })
    return tuple(qualifications)


# === #1146 — Antigravity in All (spec §6.7, §6.9) ===========================

#: What qualifies a published All figure or aggregate for Antigravity, and
#: (the two ``_unavailable`` codes) what withholds one.
_ANTIGRAVITY_QUALIFICATIONS: Mapping[str, str] = MappingProxyType({
    "antigravity_local_lower_bound": (
        "Antigravity counts only local history, so its share is a lower bound."),
    "antigravity_priced_subset": (
        "Some Antigravity calls have no price and are not in the total."),
    "antigravity_cost_unavailable": (
        "No Antigravity call in this period could be priced, so a combined "
        "total is withheld."),
    "antigravity_verified_subset": (
        "Antigravity's own token count covers only its verified calls."),
    "antigravity_tokens_unavailable": (
        "Some Antigravity calls have unverified token counts, so a combined "
        "token total is withheld."),
    "antigravity_coverage_incomplete": (
        "Some local Antigravity data could not be counted."),
    "antigravity_not_read": (
        "Antigravity data has not been read yet and is not in the total."),
})


def _antigravity_note(code: str) -> dict[str, object]:
    return {"code": code, "message": _ANTIGRAVITY_QUALIFICATIONS[code],
            "provider": "antigravity"}


def _antigravity_accounting(state: SourceDashboardState) -> str:
    """Where the state's accounting came from (`current`, `held`, `pending`
    or `not_read`), as its builder decided it."""
    carrier = state.combined_accounting
    return str(carrier.get("accounting")) if isinstance(carrier, Mapping) else "pending"


def _antigravity_counted(state: SourceDashboardState) -> bool:
    """Whether All waits for this source's accounting. A store that was never
    read qualifies All instead of withholding it."""
    return _antigravity_accounting(state) != "not_read"


def _antigravity_window_codes(
    figures: Mapping[str, object], coverage: Mapping[str, object],
) -> tuple[str, ...]:
    """The §6.7 rows one window's figures meet."""
    if not figures.get("calls"):
        return () if coverage.get("complete") else (
            "antigravity_coverage_incomplete",)
    codes = ["antigravity_local_lower_bound"]
    if not figures.get("priced_calls"):
        codes.append("antigravity_cost_unavailable")
    elif figures.get("unpriced_calls"):
        codes.append("antigravity_priced_subset")
    if figures.get("unverified_calls"):
        codes.append("antigravity_tokens_unavailable")
        if figures.get("total_tokens") is not None:
            codes.append("antigravity_verified_subset")
    if not coverage.get("complete"):
        codes.append("antigravity_coverage_incomplete")
    return tuple(codes)


def _antigravity_leg(
    state: SourceDashboardState,
) -> tuple[Mapping[str, object] | None, tuple[_CombinedCause, ...],
           tuple[str, ...]]:
    """``(leg, causes, qualification codes)`` for a coherent or unread state.

    Only a ``current`` leg contributes. ``empty`` (no activity), ``not_counted``
    (unknown activity) and ``not_read`` say so without a figure, because an
    amount nobody could count is not zero."""
    leg: dict[str, object] = {
        "state": "not_read", "scope": "calendar_week",
        "cost_usd": None, "total_tokens": None,
    }
    if not _antigravity_counted(state):
        return leg, (), ("antigravity_not_read",)
    hero = _combined_hero(state)
    coverage = hero.get("coverage") if hero is not None else None
    period = _leg_period("antigravity", hero)
    if not isinstance(coverage, Mapping) or period is None:
        return None, (_CombinedCause(1, "antigravity", "provider_incoherent"),), ()
    codes = _antigravity_window_codes(hero, coverage)
    leg["period"] = period
    if not hero.get("calls"):
        leg["state"] = "not_counted" if codes else "empty"
        return leg, (), codes
    if "antigravity_cost_unavailable" in codes:
        return None, tuple(
            _CombinedCause(6, "antigravity", code) for code in codes
            if code in ("antigravity_cost_unavailable",
                        "antigravity_tokens_unavailable")), ()
    leg.update(state="current", cost_usd=hero.get("cost_usd"),
               total_tokens=hero.get("total_tokens"))
    causes = tuple(
        _CombinedCause(7, "antigravity", "invalid_counter",
                       {"field": field, "reason": reason})
        for field, reason in (
            ("cost_usd", _counter_reason(leg["cost_usd"], integral=False)),
            ("total_tokens", None if leg["total_tokens"] is None
             else _counter_reason(leg["total_tokens"], integral=True)))
        if reason is not None)
    return (None if causes else leg), causes, () if causes else codes


_PROVIDER_RANK: Mapping[str, int] = MappingProxyType(
    {"claude": 0, "codex": 1, "antigravity": 2})


def _combined_outcome(
    claude: SourceDashboardState,
    codex: SourceDashboardState,
    antigravity: SourceDashboardState | None = None,
) -> tuple[Mapping[str, object] | None, Mapping[str, object] | None]:
    """Return ``(combined, combined_unavailable)`` — exactly one is not None.

    Cause precedence (§6.5), first match wins, Claude before Codex before
    Antigravity at equal precedence: provider incoherence, unresolved account
    scope, unresolved account spend, unresolved account periods,
    reconciliation, provider-cycle capability, then invalid counters.

    ``antigravity`` (#1146) is a participating Antigravity state, or ``None``
    for the two-provider outcome.
    """
    pairs: tuple[tuple[PhysicalSource, SourceDashboardState], ...] = (
        ("claude", claude), ("codex", codex),
    )
    causes: list[_CombinedCause] = []
    for provider, state in pairs:
        if not _coherent_provider(state):
            causes.append(_CombinedCause(1, provider, "provider_incoherent"))
    for provider, state in pairs:
        count = _real_account_count(state)
        if count is None:
            causes.append(
                _CombinedCause(2, provider, "account_scope_unresolved"))
    legs: dict[str, Mapping[str, object]] = {}
    for provider, state in pairs:
        if not _coherent_provider(state):
            # An incoherent generation's data cannot be trusted to yield a leg
            # OR a leg-level cause; precedence 1 already withholds the figure.
            continue
        count = _real_account_count(state)
        leg, leg_causes = (
            _decorated_combined_leg(state, provider)
            if count is not None and count > 1
            else _combined_leg(state, provider)
        )
        causes.extend(leg_causes)
        if leg is not None:
            legs[provider] = leg
    antigravity_codes: tuple[str, ...] = ()
    if antigravity is not None:
        if _antigravity_counted(antigravity) and not _coherent_provider(antigravity):
            causes.append(
                _CombinedCause(1, "antigravity", "provider_incoherent"))
        else:
            leg, leg_causes, antigravity_codes = _antigravity_leg(antigravity)
            causes.extend(leg_causes)
            if leg is not None:
                legs["antigravity"] = leg
    if not causes and antigravity_codes and not any(
            leg.get("state") == "current" for leg in legs.values()):
        # Nothing known was spent, and something could not be counted: a
        # combined $0 would claim there was nothing.
        causes.append(_CombinedCause(6, "antigravity", antigravity_codes[0]))
    if causes:
        ordered = sorted(
            causes,
            key=lambda cause: (
                cause.precedence, _PROVIDER_RANK[cause.provider],
            ),
        )
        return None, {
            "code": ordered[0].code,
            "message": _cause_message(ordered[0]),
            "causes": tuple(
                {
                    "provider": cause.provider,
                    "code": cause.code,
                    **({"detail": cause.detail} if cause.detail else {}),
                }
                for cause in ordered
            ),
        }
    qualifications = _combined_qualifications(legs, claude, codex) + tuple(
        _antigravity_note(code) for code in antigravity_codes)
    counted = ("claude", "codex") + (
        ("antigravity",)
        if legs.get("antigravity", {}).get("state") == "current" else ())
    token_values = tuple(
        None if provider == "antigravity"
        and "antigravity_tokens_unavailable" in antigravity_codes
        else legs[provider]["total_tokens"] for provider in counted)
    return {
        "cost_usd": math.fsum(
            float(legs[provider]["cost_usd"]) for provider in counted
        ),
        "total_tokens": (
            None if any(value is None for value in token_values)
            else sum(int(value) for value in token_values)
        ),
        "legs": legs,
        **({"qualifications": qualifications} if qualifications else {}),
    }, None


# === #556 S2 — the shared cross-provider aggregates (spec §3.5.1, §3.7) =====
#
# Two range rules coexist. A combined TOTAL sums provider-native cycles (S1,
# above). A cross-provider RANKING uses one shared absolute calendar range, and
# that is what these aggregates publish. Both are deliberate.
#
# Withholding is a typed outcome rather than an empty list, because an empty
# list renders as honest emptiness and a range problem is not emptiness.

AGGREGATE_NAMES: tuple[str, ...] = ("projects", "daily")
AGGREGATE_RANGE_KIND = "absolute_range"
AGGREGATE_RANGE_LABEL = "Shared range"

# Precedence is TOTAL and follows the declared code order (§3.5.1). The first
# two are ordered so the predicates stay mutually exclusive: `_coherent_provider`
# already subsumes unavailability, so testing incoherence first would make
# `provider_unavailable` unreachable.
_AGGREGATE_CAUSE_RANK: Mapping[str, int] = MappingProxyType({
    "range_unresolved": 1,
    "provider_unavailable": 2,
    "provider_incoherent": 3,
    "claude_fold_failed": 4,
    "retained_range_mismatch": 5,
})

# One server warning maps to one published qualification. The figure stays
# AVAILABLE: the server already publishes a qualified Codex projects subset in
# this state, and withholding the whole ranking over it would discard real data.
_AGGREGATE_QUALIFYING_WARNINGS: Mapping[str, tuple[str, str]] = MappingProxyType({
    # warning code -> (published qualification code, aggregate it qualifies)
    "codex_metadata_incomplete": ("codex_project_metadata_partial", "projects"),
})


def aggregate_range(start_at: object, end_at: object) -> dict | None:
    """Canonicalise one resolved absolute range, or ``None`` if it does not."""
    start = _period_instant(start_at)
    end = _period_instant(end_at)
    if start is None or end is None:
        return None
    return {
        "kind": AGGREGATE_RANGE_KIND,
        "label": AGGREGATE_RANGE_LABEL,
        "start_at": start,
        "end_at": end,
    }


def build_aggregate_scope(
    published_range: Mapping[str, object] | None,
    outcomes: Mapping[str, object] | None = None,
) -> dict:
    """The server-only carrier a freshly built provider generation gets."""
    scope: dict = {"range": dict(published_range) if published_range else None}
    for name in AGGREGATE_NAMES:
        entry = (outcomes or {}).get(name)
        scope[name] = dict(entry) if isinstance(entry, Mapping) else {"state": "ok"}
    return scope


def aggregate_scope_failed(value: object) -> bool:
    """Whether a provider generation records a failed aggregate fold.

    Accepts either a ``SourceDashboardState`` or a raw carrier mapping, because
    both gates need the predicate and one of them runs before the state exists.

    A failure must not become permanent. A locally caught fold failure leaves an
    otherwise `ok` and `fresh` provider, and that bundle would qualify for idle
    reuse while exact-version provider reuse returns the prior object unchanged
    — so one transient failure would withhold the aggregate for the life of the
    process. This predicate is read at BOTH gates.
    """
    scope = (
        value if isinstance(value, Mapping)
        else getattr(value, "aggregate_scope", None)
    )
    if not isinstance(scope, Mapping):
        return False
    for name in AGGREGATE_NAMES:
        entry = scope.get(name)
        if isinstance(entry, Mapping) and entry.get("state") != "ok":
            return True
    return False


def aggregate_scope_identity(scope: object) -> str:
    """The version fragment a provider's aggregate carrier contributes.

    Carries the resolved range START and the per-aggregate outcome, so a failed
    and a successful fold over the same database signature can never publish
    different rows under one ``data_version``.

    ``end_at`` is deliberately EXCLUDED. It is ``now_utc``, which advances on
    every tick by construction, so folding it in would make every provider
    version unique per tick and defeat `reuse_coherent_source_state` on every
    path — including the reuse §3.6 itself reasons about. The START is the bound
    that can actually move (a display-day rollover), and it is folded into BOTH
    providers' versions so they rebuild in lockstep and a coherent pair can
    never disagree about it.

    The start participates as the EXACT canonical instant, at the same
    granularity `compose_all_aggregates` compares it. That is the point: the
    composition publishes a range only when every coherent provider's canonical
    ``start_at`` is the same string, and this identity is what forces the two
    providers to rebuild in lockstep so they can be. A coarser identity would
    make a difference the composition rejects invisible to the gate that is
    supposed to resolve it — an unchanged provider would keep reusing the old
    carrier while a rebuilt one recorded the new instant, and both aggregates
    would be withheld as ``retained_range_mismatch`` on every subsequent tick.
    That is the original defect, and one value read at two granularities is its
    structural shape.

    An earlier revision folded the start at DAY granularity to protect against
    a ``now_utc - 30 days`` fallback that advanced on every tick. That fallback
    is gone: every producer of this bound now floors to display-timezone
    midnight — `resolve_shared_range` on both its branches, and
    `_tui_build_source_bundle`'s own fallback, which resolves through the same
    helper. So the exact instant changes at most once per display day, which is
    a tick that must rebuild anyway because the daily panel rolled over.

    ``end_at`` is the only value still excluded, for the reason above.
    """
    if not isinstance(scope, Mapping):
        return "none"
    published = scope.get("range")
    start = (
        published.get("start_at") if isinstance(published, Mapping) else None
    )
    parts = [str(start or "")]
    for name in AGGREGATE_NAMES:
        entry = scope.get(name)
        state = entry.get("state") if isinstance(entry, Mapping) else None
        code = entry.get("code") if isinstance(entry, Mapping) else None
        parts.append(f"{name}:{state or 'unknown'}" + (f":{code}" if code else ""))
    return "|".join(parts)


def combined_accounting_version(
    base_version: str, carrier: Mapping[str, object] | None,
) -> str:
    """Bind a decorated source version to its frozen account certificate."""
    if carrier is None:
        return base_version

    def _plain(value: object) -> object:
        if isinstance(value, Mapping):
            return {str(key): _plain(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [_plain(item) for item in value]
        return value

    material = json.dumps(
        _plain(carrier), sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return f"{base_version}:c{hashlib.sha256(material).hexdigest()[:16]}"


def _aggregate_scope_range(state: SourceDashboardState) -> dict | None:
    scope = getattr(state, "aggregate_scope", None)
    if not isinstance(scope, Mapping):
        return None
    published = scope.get("range")
    if not isinstance(published, Mapping):
        return None
    return aggregate_range(published.get("start_at"), published.get("end_at"))


def _aggregate_fold_failed(state: SourceDashboardState, name: str) -> bool:
    scope = getattr(state, "aggregate_scope", None)
    if not isinstance(scope, Mapping):
        return False
    entry = scope.get(name)
    return isinstance(entry, Mapping) and entry.get("state") != "ok"


def _aggregate_qualifications(
    claude: SourceDashboardState, codex: SourceDashboardState, name: str,
) -> list[dict]:
    """Notes that qualify a PUBLISHED aggregate. Empty means omit the key."""
    qualifications: list[dict] = []
    for provider, state in (("claude", claude), ("codex", codex)):
        for warning in state.warnings:
            mapped = _AGGREGATE_QUALIFYING_WARNINGS.get(warning.code)
            if mapped is not None and mapped[1] == name:
                qualifications.append(
                    {"code": mapped[0], "provider": provider},
                )
    return qualifications


def _antigravity_range_notes(state: SourceDashboardState) -> list[dict]:
    """What qualifies the shared-range aggregates for Antigravity. A call
    without a price leaves its row's cost unknown there; it withholds
    nothing."""
    if not _antigravity_counted(state):
        return [{"code": "antigravity_not_read", "provider": "antigravity"}]
    data = state.data if isinstance(state.data, Mapping) else {}
    sessions, coverage = data.get("sessions"), data.get("coverage")
    if not isinstance(sessions, Mapping) or not isinstance(coverage, Mapping):
        return []
    return [{"code": code, "provider": "antigravity"}
            for code in _antigravity_window_codes(sessions["totals"], coverage)]


def compose_all_aggregates(
    claude: SourceDashboardState, codex: SourceDashboardState,
    antigravity: SourceDashboardState | None = None,
) -> dict:
    """The single public ``sources.all.data.aggregates`` object (§3.5.1).

    The outcome carries STATE AND REASON only; the rows live on the provider
    domains and the client composes them. That is what keeps exactly one public
    copy of the range and one public copy of the rows.

    Every cause is evaluated per aggregate, so a Projects fold failure cannot
    withhold Daily. ``antigravity`` as in `_combined_outcome`.
    """
    pairs: tuple[tuple[PhysicalSource, SourceDashboardState], ...] = (
        ("claude", claude), ("codex", codex),
    )
    notes: list[dict] = []
    if antigravity is not None:
        notes = _antigravity_range_notes(antigravity)
        if _antigravity_counted(antigravity):
            pairs += (("antigravity", antigravity),)
    coherent = [
        (provider, state) for provider, state in pairs
        if _coherent_provider(state)
    ]
    ranges = {
        provider: _aggregate_scope_range(state) for provider, state in coherent
    }
    resolved = [value for value in ranges.values() if value is not None]
    starts = {value["start_at"] for value in resolved}

    shared: list[tuple[int, int, str, PhysicalSource | None]] = []
    if coherent and len(resolved) != len(coherent):
        # A coherent provider whose rows are not bounded by a known range.
        shared.append((_AGGREGATE_CAUSE_RANK["range_unresolved"], 0,
                       "range_unresolved", None))
    for rank_provider, (provider, state) in enumerate(pairs):
        if state.availability == "unavailable":
            shared.append((_AGGREGATE_CAUSE_RANK["provider_unavailable"],
                           rank_provider, "provider_unavailable", provider))
    for rank_provider, (provider, state) in enumerate(pairs):
        if state.availability != "unavailable" and not _coherent_provider(state):
            shared.append((_AGGREGATE_CAUSE_RANK["provider_incoherent"],
                           rank_provider, "provider_incoherent", provider))
    if len(starts) > 1:
        shared.append((_AGGREGATE_CAUSE_RANK["retained_range_mismatch"], 0,
                       "retained_range_mismatch", None))

    published_range: dict | None = None
    if coherent and len(resolved) == len(coherent) and len(starts) == 1:
        # Published only when EVERY coherent provider supplied a range and they
        # agree. Publishing one leg's range while the other's is unresolved or
        # different would state a span the composed rows do not cover.
        #
        # A reused provider provably has no new accounting rows — its physical
        # signature is part of the version that made the reuse legal — so the
        # later of the two ends is the instant BOTH legs are complete to.
        published_range = {
            **resolved[0],
            "end_at": max(value["end_at"] for value in resolved),
        }

    aggregates: dict = {"range": published_range}
    for name in AGGREGATE_NAMES:
        causes = list(shared)
        if _aggregate_fold_failed(claude, name):
            causes.append((_AGGREGATE_CAUSE_RANK["claude_fold_failed"], 0,
                           "claude_fold_failed", "claude"))
        if causes:
            _rank, _provider_rank, code, provider = min(
                causes, key=lambda cause: (cause[0], cause[1]),
            )
            aggregates[name] = {
                "state": "withheld",
                "code": code,
                **({"provider": provider} if provider is not None else {}),
            }
            continue
        qualifications = [*_aggregate_qualifications(claude, codex, name), *notes]
        aggregates[name] = {
            "state": "available",
            **({"qualifications": qualifications} if qualifications else {}),
        }
    return aggregates


def _combined_alert_rows(
    *states: SourceDashboardState,
) -> tuple[Mapping[str, object], ...]:
    """Merge only provider-owned public alert rows with stable tie breaking."""
    ordered: list[Mapping[str, object]] = []
    for state in states:
        source = state.source
        if not isinstance(state.data, Mapping):
            continue
        alerts = state.data.get("alerts")
        rows = alerts.get("rows") if isinstance(alerts, Mapping) else None
        if not isinstance(rows, (tuple, list)):
            continue
        for row in rows:
            if not isinstance(row, Mapping) or row.get("source") != source:
                continue
            ordered.append(row)

    def _instant(row: Mapping[str, object]) -> str:
        try:
            return alerted_at_order_key(row.get("alerted_at"))
        except ValueError as exc:
            identity = row.get("id") if row.get("id") is not None else row.get("key")
            raise ValueError(
                f"{row.get('source')!r} alert row {identity!r}: {exc}"
            ) from exc

    # #556 S3 §2.5: composition is the chokepoint. The previous sort keyed on
    # `created_at`, which the Claude projection never wrote, so every Claude
    # row collapsed to "" and sorted last. Validating here means a future leg,
    # axis or provider that omits the canonical instant fails visibly instead.
    # Python's stable sort preserves declared source order, then each source's
    # native order, when firing instants tie.
    return tuple(sorted(ordered, key=_instant, reverse=True))


def compose_all_state(
    claude: SourceDashboardState,
    codex: SourceDashboardState,
) -> SourceDashboardState:
    """Compose provider-labeled sections without inventing blended semantics."""
    if claude.source != "claude" or codex.source != "codex":
        raise ValueError("all composition requires Claude and Codex provider states")
    combined, combined_unavailable = _combined_outcome(claude, codex)
    aggregates = compose_all_aggregates(claude, codex)
    # Computed ONCE: the same ordered union is hashed into the version below
    # and published in `data` further down, so the identity and the rows can
    # never describe different orderings.
    combined_alerts = _combined_alert_rows(claude, codex)
    providers_coherent = _coherent_provider(claude) and _coherent_provider(codex)
    if providers_coherent:
        availability: Availability = (
            "partial"
            if combined is None or "partial" in (claude.availability, codex.availability)
            else (
                "empty"
                if claude.availability == "empty" and codex.availability == "empty"
                else "ok"
            )
        )
        freshness: Freshness = "fresh"
    else:
        availability = "partial"
        freshness = "stale"
    version_material = json.dumps(
        [
            claude.data_version, claude.availability, claude.freshness,
            [
                source_domain_freshness(claude, domain)
                for domain in SOURCE_FRESHNESS_DOMAINS
            ],
            codex.data_version, codex.availability, codex.freshness,
            [
                source_domain_freshness(codex, domain)
                for domain in SOURCE_FRESHNESS_DOMAINS
            ],
            # #556 S1: the WHOLE outcome, not merely whether one exists. The
            # legs, their periods, the qualifications and the withheld cause
            # are all published, and the account scope and hero counters that
            # produce them are not otherwise in this material — so hashing only
            # `combined is not None` would leave materially different All
            # states sharing one `data_version` (invariant 6).
            combined, combined_unavailable,
            # #556 S2 §3.6: the COMPLETE `AllAggregates` value, not merely the
            # range. A failed and a successful fold over the same database
            # signature and the same bounds publish different rows, so hashing
            # only the range would leave them sharing one `data_version`.
            aggregates,
            # #556 S3 §2.9: the ordered alert union's identity. Without it the
            # version material omitted alerts entirely, so two materially
            # different unions — a different order, a different membership, a
            # newly fired alert — collided on one `data_version`.
            [
                (str(row.get("source")), str(row.get("id") or row.get("key")),
                 canonical_alerted_at(row.get("alerted_at")))
                for row in combined_alerts
            ],
        ],
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    data_version = "all:" + hashlib.sha256(version_material).hexdigest()[:24]
    successes = (claude.last_success_at, codex.last_success_at)
    # §4.6: `None` unless BOTH providers have one, otherwise the older.
    # Filtering `None` before `min` let one provider's success masquerade as
    # All's while the client keys "no successful snapshot yet" on null.
    last_success_at = None if None in successes else min(successes)
    return SourceDashboardState(
        source="all",
        availability=availability,
        freshness=freshness,
        # §4.2: the All-local `combined_totals_stale` warning is retired. The
        # combined figure's own disclosure now travels in `data.combined`
        # (`qualifications`) and `data.combined_unavailable`, which is typed and
        # has provenance — All flattens both providers' warnings into one tuple
        # with no provenance field, so warning order could never carry it.
        warnings=tuple((*claude.warnings, *codex.warnings)),
        data_version=data_version,
        last_success_at=last_success_at,
        capabilities={
            "hero": CapabilityRecord("derived", "compatible-provider-totals"),
            "quota": CapabilityRecord("not_applicable", "provider-native"),
            "budget": CapabilityRecord("not_applicable", "provider-native"),
            "alerts": CapabilityRecord("derived", "provider-native-union"),
        },
        data={
            "combined": combined,
            # Emitted iff the figure is withheld; omitted-when-inapplicable.
            **({"combined_unavailable": combined_unavailable}
               if combined is None else {}),
            "alerts": {"rows": combined_alerts},
            # #556 S2 §3.5.1: the ONE public copy of the shared range and of
            # both aggregate outcomes. The rows stay on the provider domains,
            # published on the physical `sources.claude` / `sources.codex`
            # entries since #583 S3, so nothing is published twice.
            "aggregates": aggregates,
            # #583 S3 §4: the provider data is published ONCE, on the physical
            # `sources.claude` / `sources.codex` entries. This mirror duplicated
            # about 1.56 MB of a 3.25 MB envelope by reference.
            #
            # The key is RETAINED with null members rather than removed.
            # `dashboard/web/src/lib/dashboardPresentation.ts` reads
            # `data?.providers.claude` — the optional chain guards `data`, not
            # `providers` — so an absent key throws a TypeError inside a render
            # for any tab still running the v9 bundle when `cctally update`
            # `execvp`s the server underneath it. Both members are declared
            # nullable in `types/envelope.ts`, so null is a legal v9 value and
            # every v9 consumer's `?? sources.<p>.data` fallback resolves.
            # Retiring the stub is filed as a residual, not done here.
            "providers": {"claude": None, "codex": None},
        },
        domain_freshness={
            domain: (
                "fresh"
                if all(
                    source_domain_freshness(state, domain) == "fresh"
                    for state in (claude, codex)
                )
                else "stale"
            )
            for domain in SOURCE_FRESHNESS_DOMAINS
        },
    )


#: What a tab loaded before schema 15 shows in place of a total it would
#: otherwise present without Antigravity.
_CLIENT_RELOAD_REQUIRED: Mapping[str, object] = MappingProxyType({
    "code": "client_reload_required",
    "message": "Reload this page to include Antigravity.",
    "causes": (),
})


def _qualified_unread(base: SourceDashboardState) -> SourceDashboardState:
    """The two-provider All with one addition: what it shows leaves out an
    Antigravity store nobody has read yet."""
    data = dict(base.data)
    combined, aggregates = data["combined"], dict(data["aggregates"])
    changed = False
    if combined is not None:
        note = _antigravity_note("antigravity_not_read")
        if any(leg.get("state") == "current" for leg in combined["legs"].values()):
            data["combined"] = {**combined, "qualifications": (
                *combined.get("qualifications", ()), note)}
        else:
            data["combined"] = None
            data["combined_unavailable"] = {
                "code": note["code"], "message": note["message"],
                "causes": ({"provider": "antigravity", "code": note["code"]},)}
        changed = True
    for name in AGGREGATE_NAMES:
        entry = aggregates[name]
        if entry.get("state") == "available":
            aggregates[name] = {**entry, "qualifications": (
                *entry.get("qualifications", ()),
                {"code": "antigravity_not_read", "provider": "antigravity"})}
            changed = True
    if not changed:
        return base
    data["aggregates"] = aggregates
    return replace(
        base, data=data,
        availability="partial" if data["combined"] is None else base.availability,
        data_version="all:" + hashlib.sha256(
            f"{base.data_version}|antigravity_not_read".encode()).hexdigest()[:24])


def compose_all_sources(
    claude: SourceDashboardState,
    codex: SourceDashboardState,
    antigravity: SourceDashboardState,
) -> SourceDashboardState:
    """Compose All from every provider (#1146 §6.9): the one composer the
    dashboard calls.

    A neutral Antigravity leaves `compose_all_state`'s own result, and an
    unread one adds its qualification to it. A participating one is composed
    under ``data.composed``; the older keys then stop a tab that cannot read
    it from presenting a total without Antigravity.
    """
    if antigravity.source != "antigravity":
        raise ValueError("all composition requires an Antigravity provider state")
    base = compose_all_state(claude, codex)
    if antigravity.participation == "neutral":
        return base
    if antigravity.participation == "unread":
        return _qualified_unread(base)
    combined, combined_unavailable = _combined_outcome(claude, codex, antigravity)
    alerts = _combined_alert_rows(claude, codex, antigravity)
    composed = {
        "combined": combined,
        **({"combined_unavailable": combined_unavailable}
           if combined is None else {}),
        "aggregates": compose_all_aggregates(claude, codex, antigravity),
        "alerts": {"rows": alerts},
    }
    counted = _antigravity_counted(antigravity)
    # A source that is not counted is named by its qualification; its missing
    # accounting makes nothing else stale.
    waited = (claude, codex, antigravity) if counted else (claude, codex)
    availabilities = {state.availability for state in (claude, codex, antigravity)}
    coherent = all(_coherent_provider(state) for state in waited)
    successes = [state.last_success_at for state in waited]

    def domain_fresh(state: SourceDashboardState, domain: str) -> bool:
        return (source_domain_freshness(state, domain) == "fresh"
                or (state is antigravity and not counted and domain != "quota"))

    material = json.dumps(
        [base.data_version, antigravity.data_version, antigravity.availability,
         antigravity.freshness, _thaw(composed)],
        separators=(",", ":"), sort_keys=True).encode("utf-8")
    data = dict(base.data)
    data.pop("aggregates")
    return replace(
        base,
        availability=(
            "partial" if not coherent or combined is None
            or "partial" in availabilities
            else "empty" if availabilities == {"empty"} else "ok"),
        freshness="fresh" if coherent else "stale",
        # That nothing is installed is information for its own tab only.
        warnings=(*base.warnings, *(
            warning for warning in antigravity.warnings
            if warning.code != "antigravity_store_absent")),
        data_version="all:" + hashlib.sha256(material).hexdigest()[:24],
        last_success_at=None if None in successes else min(successes),
        data={**data, "combined": None,
              "combined_unavailable": _CLIENT_RELOAD_REQUIRED,
              "composed": composed},
        domain_freshness={
            domain: "fresh" if all(domain_fresh(state, domain) for state in (
                claude, codex, antigravity)) else "stale"
            for domain in SOURCE_FRESHNESS_DOMAINS},
    )


def _thaw(value: object) -> object:
    """A frozen tree as plain JSON values."""
    if isinstance(value, Mapping):
        return {str(key): _thaw(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw(item) for item in value]
    return value


def default_source(
    *, claude: bool | None, codex: bool | None, antigravity: bool | None,
) -> tuple[PhysicalSource, bool]:
    """``(source, pending)``: the tab a first visit opens on (#1146 §6.9).

    Each argument says whether that provider has retained data, ``None``
    while that is not known. The first provider with data decides, and one
    still unknown before it leaves the answer pending; with no data at all
    it is Claude."""
    for source, has_data in (("claude", claude), ("codex", codex),
                             ("antigravity", antigravity)):
        if has_data is None:
            return DEFAULT_SOURCE, True
        if has_data:
            return source, False
    return DEFAULT_SOURCE, False


@dataclass(frozen=True)
class ProjectionCoherence:
    """Typed result for a Codex physical-to-projection coherence check."""

    coherent: bool
    reason: str | None = None


# #769 S6 / #765. `meter_rate_change_events` is published in the alert
# envelope, but no numeric leg of the dispatch signature moves when a
# rate-change row is written: the stats legs are `MAX(id)` over the two weekly
# snapshot tables plus the reset-event change signal, and neither registry
# below listed the table. A write therefore left the idle short-circuit
# serving the previous envelope.
#
# The projection is exactly the twelve columns
# `_cctally_dashboard_envelope._alert_meter_rate_change_rows` publishes, in
# that order. `id` is a surrogate and `notified_at` is not published, so
# neither enters the digest — arming a notification is not a republication
# reason, and folding it in would rebuild the whole envelope on every notifier
# pass. Because the digest hashes the complete canonical row population,
# insert, semantic update and delete all move it.
#
# One relation per registry, provider-filtered, so a Codex rate change does
# not rebuild the Claude source and the reverse.
_METER_RATE_CHANGE_COLUMNS = (
    "provider, account_key, effective_from, previous_units_per_point, "
    "new_units_per_point, severity, detected_at_utc, created_at_utc, "
    "withholding_status, detector_input_causes, composition_provenance, "
    "baseline_withheld_days"
)


def _meter_rate_change_relation(provider: str) -> tuple[str, str]:
    return (
        "meter_rate_change_events",
        f"SELECT {_METER_RATE_CHANGE_COLUMNS} FROM meter_rate_change_events "
        f"WHERE provider='{provider}' "
        f"ORDER BY {_METER_RATE_CHANGE_COLUMNS}",
    )


# #1015 spec 5.4/5.7. A supersession relabels a published rate-change row
# ("superseded by a correction") without touching `meter_rate_change_events`,
# so the explicit `meter_rate_change_supersession` event needs its own relation
# beside the events one: otherwise it moved neither provider digest, and
# `data_version` and the provider reuse identity stayed put. Every column is
# selected because the table is exactly the projection of that event; the
# derived (not yet journalled) supersession is covered by the dispatch key's
# `calibration_dependency` instead, which digests the correction lineage.
_METER_RATE_CHANGE_SUPERSESSION_COLUMNS = (
    "provider, account_key, effective_from, reason, corrections, "
    "superseded_at_utc, created_at_utc"
)


def _meter_rate_change_supersession_relation(provider: str) -> tuple[str, str]:
    return (
        "meter_rate_change_supersessions",
        f"SELECT {_METER_RATE_CHANGE_SUPERSESSION_COLUMNS} "
        f"FROM meter_rate_change_supersessions WHERE provider='{provider}' "
        f"ORDER BY {_METER_RATE_CHANGE_SUPERSESSION_COLUMNS}",
    )


# The column order is the approved cross-database identity contract.  Keep the
# relation sequence and tuples fixed: neither SQLite insertion order nor
# surrogate/provenance/reconciliation-only fields may perturb the digest.
_CODEX_STATS_DIGEST_RELATIONS: tuple[tuple[str, str], ...] = (
    (
        "quota_projection_state",
        "SELECT source_root_key, physical_signature "
        "FROM quota_projection_state "
        "ORDER BY source_root_key, physical_signature",
    ),
    (
        "quota_window_blocks",
        "SELECT source, source_root_key, logical_limit_key, observed_slot, "
        "window_minutes, limit_id, limit_name, resets_at_utc, nominal_start_at_utc, "
        "first_observed_at_utc, last_observed_at_utc, first_percent, current_percent, "
        "orphaned_at FROM quota_window_blocks WHERE source='codex' "
        "ORDER BY source, source_root_key, logical_limit_key, observed_slot, "
        "window_minutes, limit_id, limit_name, resets_at_utc, nominal_start_at_utc, "
        "first_observed_at_utc, last_observed_at_utc, first_percent, current_percent, orphaned_at",
    ),
    (
        "quota_percent_milestones",
        "SELECT source, source_root_key, logical_limit_key, observed_slot, "
        "window_minutes, resets_at_utc, percent_threshold, captured_at_utc, "
        "high_water_percent, orphaned_at FROM quota_percent_milestones "
        "WHERE source='codex' ORDER BY source, source_root_key, logical_limit_key, "
        "observed_slot, window_minutes, resets_at_utc, percent_threshold, captured_at_utc, "
        "high_water_percent, orphaned_at",
    ),
    (
        "quota_threshold_events",
        "SELECT source, source_root_key, logical_limit_key, observed_slot, "
        "window_minutes, resets_at_utc, threshold, qualifying_kind, qualifying_percent, "
        "projected_percent, severity, created_at_utc, disposition, alerted_at, suppressed_at, "
        "orphaned_at FROM quota_threshold_events WHERE source='codex' "
        "ORDER BY source, source_root_key, logical_limit_key, observed_slot, window_minutes, "
        "resets_at_utc, threshold, qualifying_kind, qualifying_percent, projected_percent, "
        "severity, created_at_utc, disposition, alerted_at, suppressed_at, orphaned_at",
    ),
    (
        "budget_milestones",
        "SELECT vendor, period_start_at, period, threshold, budget_usd, spent_usd, "
        "consumption_pct, crossed_at_utc, alerted_at FROM budget_milestones "
        "WHERE vendor='codex' ORDER BY vendor, period_start_at, period, threshold, "
        "budget_usd, spent_usd, consumption_pct, crossed_at_utc, alerted_at",
    ),
    (
        "projected_milestones",
        "SELECT week_start_at, period, metric, threshold, projected_value, denominator, "
        "crossed_at_utc, alerted_at FROM projected_milestones "
        "WHERE metric='codex_budget_usd' ORDER BY week_start_at, period, metric, threshold, "
        "projected_value, denominator, crossed_at_utc, alerted_at",
    ),
    _meter_rate_change_relation("codex"),
    _meter_rate_change_supersession_relation("codex"),
    # #1050 spec 4.7 (G3): the complete canonical tuple of every row the Codex
    # cycle detail reads, each bound to its account. The two relations above
    # for these tables omit `account_key` (and the milestones' physical
    # `source_path`/`line_offset`), so a boundary-only rewrite, an account-only
    # rewrite or two accounts' values swapped in place moved neither the
    # digest nor `codex_version`, and `_codex_quota_reuse_identity` reused the
    # old read. Appended, so the relations above keep their bytes; each is the
    # account-qualified unique key followed by every other column the helper
    # reads, ordered by the UNIQUE autoindex's own column order, which is total
    # over NOT NULL columns and streams from that index with no sorter.
    (
        "quota_percent_milestones",
        "SELECT source, source_root_key, account_key, logical_limit_key, "
        "observed_slot, window_minutes, resets_at_utc, percent_threshold, "
        "captured_at_utc, source_path, line_offset, high_water_percent, "
        "orphaned_at FROM quota_percent_milestones WHERE source='codex' "
        "ORDER BY source, source_root_key, account_key, logical_limit_key, "
        "observed_slot, window_minutes, resets_at_utc, percent_threshold",
    ),
    (
        "quota_window_blocks",
        "SELECT source, source_root_key, account_key, logical_limit_key, "
        "observed_slot, window_minutes, resets_at_utc, limit_id, limit_name, "
        "nominal_start_at_utc, current_percent, orphaned_at "
        "FROM quota_window_blocks WHERE source='codex' "
        "ORDER BY source, source_root_key, account_key, logical_limit_key, "
        "observed_slot, window_minutes, resets_at_utc",
    ),
)


# #556 S3 §2.9. The Claude twin of the relation table above, over the five
# alert tables the Claude projection reads. `codex_stats_digest` already covers
# Codex's alert rows; Claude's were covered by nothing, and the dispatch
# signature's stats legs are `MAX(id)` over the two weekly snapshot tables plus
# the reset-event change signal — none of which a milestone INSERT or an
# `alerted_at` arming UPDATE touches. A fired Claude alert could therefore
# leave the idle path short-circuiting on a retained prior bundle. Measured
# before the leg was added: inserting a `budget_milestones` row with
# `vendor='claude'` left every existing leg byte-identical.
#
# Only the alert-bearing columns are selected, for the same reason the Codex
# table selects a fixed list: the digest is an identity over what the surface
# publishes, not a checksum of the table file.
_CLAUDE_STATS_DIGEST_RELATIONS: tuple[tuple[str, str], ...] = (
    (
        "percent_milestones",
        "SELECT week_start_date, percent_threshold, captured_at_utc, "
        "cumulative_cost_usd, reset_event_id, account_key, alerted_at "
        "FROM percent_milestones WHERE alerted_at IS NOT NULL "
        "ORDER BY week_start_date, percent_threshold, reset_event_id, account_key, "
        "captured_at_utc, cumulative_cost_usd, alerted_at",
    ),
    (
        "five_hour_milestones",
        "SELECT five_hour_window_key, percent_threshold, captured_at_utc, "
        "block_cost_usd, reset_event_id, account_key, alerted_at "
        "FROM five_hour_milestones WHERE alerted_at IS NOT NULL "
        "ORDER BY five_hour_window_key, percent_threshold, reset_event_id, account_key, "
        "captured_at_utc, block_cost_usd, alerted_at",
    ),
    (
        "budget_milestones",
        "SELECT vendor, period_start_at, period, threshold, budget_usd, spent_usd, "
        "consumption_pct, crossed_at_utc, account_key, alerted_at "
        "FROM budget_milestones WHERE vendor = 'claude' AND alerted_at IS NOT NULL "
        "ORDER BY vendor, period_start_at, period, threshold, account_key, "
        "budget_usd, spent_usd, consumption_pct, crossed_at_utc, alerted_at",
    ),
    (
        "projected_milestones",
        "SELECT week_start_at, period, metric, threshold, projected_value, denominator, "
        "crossed_at_utc, account_key, alerted_at FROM projected_milestones "
        "WHERE metric <> 'codex_budget_usd' AND alerted_at IS NOT NULL "
        "ORDER BY week_start_at, period, metric, threshold, account_key, "
        "projected_value, denominator, crossed_at_utc, alerted_at",
    ),
    (
        "project_budget_milestones",
        "SELECT week_start_at, project_key, threshold, budget_usd, spent_usd, "
        "consumption_pct, crossed_at_utc, account_key, alerted_at "
        "FROM project_budget_milestones WHERE alerted_at IS NOT NULL "
        "ORDER BY week_start_at, project_key, threshold, account_key, "
        "budget_usd, spent_usd, consumption_pct, crossed_at_utc, alerted_at",
    ),
    _meter_rate_change_relation("claude"),
    _meter_rate_change_supersession_relation("claude"),
)


_STATS_RELATIONS_DIGEST_MEMO: "dict[tuple, str]" = {}

# A file timestamp is only as fine as its filesystem: nanoseconds on APFS, a
# kernel tick on ext4, one second on HFS+, two on FAT. Two commits inside one
# tick can leave identical timestamps, so no digest is memoized until the
# file's newest timestamp is at least this old. Any later commit then carries a
# strictly newer timestamp, whatever the granularity up to this bound.
# #888 S2 §5.7: a whole-second key never reaches the file memo at all
# (`_stats_stamps_are_whole_second`), because a wall clock that steps back can
# land a same-size commit inside the memoized second whatever the settle
# window; this whole-window bound is kept for any key it would still see.
_STATS_DIGEST_MEMO_SETTLE_SECONDS = 2.0
# #862: a stamp with sub-second digits comes from a filesystem that stores
# them, whose resolution is a kernel tick at the coarsest (Linux HZ=100 gives
# 10 ms; NTFS updates write times every 15.6 ms) or finer (APFS: nanoseconds).
# Waiting this bound, above every such resolution, gives the next commit a
# strictly newer stamp. The dashboard's activity tick writes stats in its own
# ingest just before it builds, so the full window left every digest of that
# build on the cold path (three Codex rescans, ~0.9 s at full size).
_STATS_DIGEST_MEMO_FINE_SETTLE_SECONDS = 0.025


def _stats_memo_now() -> float:
    """The wall clock the settle window is measured on (a test seam)."""
    return time.time()


def _stats_file_stat(path: str):
    """``os.stat`` of the stats file (a test seam for coarse timestamps)."""
    return os.stat(path)


def _stats_stamps_are_whole_second(mtime_ns: int, ctime_ns: int) -> bool:
    """Whether both stamps carry no sub-second digits (#888 S2 §5.7).

    Such a file sits on a filesystem that cannot tell two commits inside one
    second apart (HFS+, FAT, ext3), or showed whole seconds by negligible
    chance on a fine one (APFS, ext4: nanoseconds). Either way the file key
    is refused, before lookup and before storage, in every namespace: after
    a wall-clock step back a same-size commit can reproduce both stamps, and
    no settle window rules that out. The Codex page-content key is unaffected.
    """
    return mtime_ns % 1_000_000_000 == 0 and ctime_ns % 1_000_000_000 == 0


def _stats_digest_settle_seconds(signal: tuple) -> float:
    """The settle window for the stamps in ``signal``: the fine bound when
    either stamp carries sub-second digits, the whole window otherwise."""
    if signal[4] % 1_000_000_000 or signal[5] % 1_000_000_000:
        return _STATS_DIGEST_MEMO_FINE_SETTLE_SECONDS
    return _STATS_DIGEST_MEMO_SETTLE_SECONDS


def _stats_relations_digest_signal(
    stats_conn: sqlite3.Connection,
) -> "tuple | None":
    """Return the stats file's write identity, or no cache key.

    The journal cursor cannot serve as this identity. ``_run_cycle`` runs the
    Codex projection leg and the budget-config reconcile on a cycle that
    consumed no journal bytes and rewrites the cursor to the same high-water
    mark, and the own-connection reconcile branches, the incomplete-projection
    reconciliation and every administrative writer never touch it at all.

    Every committed SQLite write in rollback-journal mode rewrites pages of the
    main file, which moves its mtime and ctime, so the file's ``stat`` covers
    all of those writers, in every process, without enumerating them. SQLite
    skips an overwrite whose bytes are unchanged, so an idle cycle that
    rewrites the cursor and selector rows to identical values leaves the file,
    and this key, untouched. ``(st_dev, st_ino)`` covers a rebuilt or replaced
    index, and ``st_size`` rides along for free.

    The file is only ever ``stat``-ed, never opened: closing a second
    descriptor on a database file releases every POSIX lock this process's
    SQLite connections hold on it.

    A connection inside a transaction may be reading its own uncommitted
    writes, which the file does not show yet, so it stays on the cold path, as
    does an in-memory or temporary store.
    """
    if stats_conn.in_transaction:
        return None
    try:
        rows = stats_conn.execute("PRAGMA database_list").fetchall()
        path = next(
            str(row[2]) for row in rows
            if len(row) > 2 and str(row[1]) == "main" and row[2]
        )
        stat = _stats_file_stat(path)
    except (OSError, StopIteration, sqlite3.Error, TypeError, ValueError):
        return None
    return (
        path, stat.st_dev, stat.st_ino, stat.st_size,
        stat.st_mtime_ns, stat.st_ctime_ns,
    )


def _stats_relations_digest_memoizable(
    stats_conn: sqlite3.Connection,
    signal: tuple,
    observed_at: float,
) -> bool:
    """May a digest computed under ``signal`` be served to a later read?

    Only when the file did not move while the relations were read, the file had
    settled before they were, and the store is not in WAL mode. A WAL commit
    lands in the ``-wal`` file and leaves the main file's timestamps alone, so
    the key could not see it. The mode is read here, after the relation reads,
    because a connection reports ``wal`` only once it has read the file. A later
    switch into WAL is itself a write to the main file, so a stored entry never
    has to be re-checked.
    """
    newest = max(signal[4], signal[5]) / 1e9
    if observed_at - newest < _stats_digest_settle_seconds(signal):
        return False
    try:
        if stats_conn.in_transaction:
            return False
        mode = stats_conn.execute("PRAGMA journal_mode").fetchone()
        if mode is None or str(mode[0]).lower() == "wal":
            return False
        stat = _stats_file_stat(signal[0])
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return False
    return signal[1:] == (
        stat.st_dev, stat.st_ino, stat.st_size,
        stat.st_mtime_ns, stat.st_ctime_ns,
    )


def _sqlite_order_row_key(row) -> tuple:
    """Sort key giving SQLite's ``ORDER BY`` over every column of ``row``
    (#1046 spec 5.1): NULL, then numbers by exact value (an ``int`` against a
    ``float`` compares exactly in Python, as in SQLite, so neither is ever
    converted), then TEXT in code-point order (BINARY collation of a UTF-8
    store), then BLOB by bytes."""
    key = []
    for value in row:
        if value is None:
            key.append((0, 0))
        elif isinstance(value, (int, float)):
            key.append((1, value))
        elif isinstance(value, str):
            key.append((2, value))
        else:
            key.append((3, value))
    return tuple(key)


def _stats_relation_rows(
    stats_conn: sqlite3.Connection,
    entry: tuple,
) -> list[list[object]]:
    """One digest relation's rows: ``entry`` is ``(name, sql)`` or
    ``(name, sql, row_key)``. A missing table is an empty relation; other
    SQLite failures propagate. With a row key the statement carries no
    ``ORDER BY`` and the rows are sorted here, so no history-sized sorter is
    built on the recurring dashboard path (#1046)."""
    query = entry[1]
    row_key = entry[2] if len(entry) > 2 else None
    try:
        rows = stats_conn.execute(query).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        rows = []
    if row_key is not None:
        rows = sorted(rows, key=row_key)
    return [list(row) for row in rows]


def _stats_relations_digest_cold(
    stats_conn: sqlite3.Connection,
    relations: tuple[tuple, ...],
) -> str:
    """The digest itself: SHA-256 of the canonical JSON of every relation's
    rows, read now."""
    relation_rows: list[list[list[object]]] = [
        _stats_relation_rows(stats_conn, entry) for entry in relations
    ]
    canonical = json.dumps(
        relation_rows,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# #862 Task B: the content-addressed key. The file key above misses on every
# commit to the stats file, and during Codex activity the hook commits to it
# every tick while the digest relations stay unchanged (M2 route W: the Codex
# digest was identical across the whole active window), so each activity tick
# rescanned them cold: two 47K-row milestone reads and ~41 MB of canonical
# JSON, ~300 ms of CPU at full size. This key is the bytes of every b-tree page
# of the relations' tables, read from the main file inside the read
# transaction the relations are then read in.
#
# It is exact. In rollback-journal mode a reader's SHARED lock keeps every
# writer out of the main file, so the pages read are the snapshot the
# statements read. Equal schema (each table's root page and SQL) and equal
# bytes in every page of the stored page set mean equal tables: the pages
# reachable from a root are found by following pointers inside those very
# bytes (interior children, overflow chains), so the reachable set is the
# stored set again, and a table's rows are fully encoded in it. Any insert,
# update or delete rewrites a page of that set (or its root, a member), so the
# key moves; free-space residue may move it with no row change, which only
# costs a cold read. The page set comes from SQLite's own `dbstat`; a build
# without it, a WAL store, a table shadowed by another schema, a view, or a
# header that disagrees with the connection's view all take the cold path.
#
# The file is read through a descriptor the key borrows and never owns
# (#862 FIX6a3). The key runs inside the stats session's read transaction,
# so this process already holds a descriptor on the stats.db inode: the
# session connection's own. The key finds one of this process's descriptors
# on that inode, reads pages through it with `os.pread`, and never closes
# it. A descriptor of the key's own would be a stats handle: held past its
# digest, the drain check that gates every physical replacement (the
# dashboard's own heal, the detached heal worker's cutover in another
# process, `db rebuild --db stats`) saw a dashboard that had built once as
# still holding the family, and refused; closed, it would drop every POSIX
# lock this process holds on the file, including another connection's
# SHARED or EXCLUSIVE lock; and opened at all under a query scope, it is a
# connection outside the session factory (spec 5.4 / X16). Borrowing changes
# no SQLite state: `pread` takes no lock, moves no file offset and writes
# nothing, and the descriptor is never closed or seeked. The descriptor is
# `fstat`ed again after the reads; when it is no longer on the inode it was
# closed and its number reused during them, and the pages are discarded.
# When the process holds no descriptor on the inode (a stats file replaced
# under the path, or a descriptor table that cannot be listed) the key takes
# the cold path; it never opens one.
#
# #862 I8v: the key is kept per table, and the digest is reused when every
# relation is proven unchanged. Each dashboard certificate walk runs a full
# Codex sync whose quota reconcile restamps `quota_projection_state`'s
# `generation` and `completed_at_utc`, columns no relation reads, so a key
# over all the tables' pages at once missed on every walk and rescanned the
# 56K-row milestones twice (0.40-0.57 s of the walk tick's CPU at full size)
# for an identical digest. A table whose stored pages kept their bytes holds
# the same rows, by the argument above, applied table by table; each relation
# over a changed table is read again in the same snapshot and compared by the
# SHA-256 of its canonical JSON. When every relation's bytes are the stored
# ones the canonical JSON is the stored one, so the stored digest is the cold
# digest; any difference recomputes the whole digest cold.
#
# The build's own stats reader (`StatementReader`) reads each statement in a
# session of its own, so outside a unit the key and the relations could read
# two snapshots; its explicit BEGIN opens one session whose own read
# transaction every bracketed statement reads (AD21), which is the snapshot
# the key needs, and it says so with `brackets_read_snapshot`.
_STATS_CONTENT_MEMO_NAMESPACES = frozenset({"codex"})
#: Contiguous pages read per `pread` (1 MiB at 4 KiB pages).
_STATS_PAGE_READ_RUN = 256
#: The descriptor tables this process lists to find a descriptor to borrow,
#: in order: the first that can be listed is used.
_STATS_FD_DIRS = ("/dev/fd", "/proc/self/fd")


def _stats_borrowed_fd(path: str) -> "tuple[tuple[int, int], int] | None":
    """``(inode, fd)``: one of this process's open descriptors on the file at
    ``path`` now, to read through and never close; None for the cold path."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    inode = (stat.st_dev, stat.st_ino)
    for table in _STATS_FD_DIRS:
        try:
            names = os.listdir(table)
        except OSError:
            continue
        for name in sorted(names, key=lambda n: (len(n), n)):
            try:
                fd = int(name)
                found = os.fstat(fd)
            except (ValueError, OSError):
                continue
            if (found.st_dev, found.st_ino) == inode:
                return inode, fd
        return None
    return None


def _stats_fd_on_inode(fd: int, inode: "tuple[int, int]") -> bool:
    """Whether ``fd`` still reads ``inode``: the read is trusted only when
    the descriptor it went through is still the file's after it."""
    try:
        stat = os.fstat(fd)
    except OSError:
        return False
    return (stat.st_dev, stat.st_ino) == inode


def _stats_pages_hash(fd: int, page_size: int, pages: "tuple[int, ...]"):
    """SHA-256 of the pages' bytes, in page order, or None on a short read."""
    digest = hashlib.sha256()
    index = 0
    count = len(pages)
    while index < count:
        first = pages[index]
        run = 1
        while (index + run < count and run < _STATS_PAGE_READ_RUN
               and pages[index + run] == first + run):
            run += 1
        size = run * page_size
        data = os.pread(fd, size, (first - 1) * page_size)
        if len(data) != size:
            return None
        digest.update(data)
        index += run
    return digest.digest()


def _stats_content_identity(conn, tables: "tuple[str, ...]"):
    """``(identity, fd, page_size)`` for the relations' tables in the open
    read transaction, or None when the content key cannot be trusted. ``fd``
    is borrowed (`_stats_borrowed_fd`): it is read and never closed."""
    marks = ",".join("?" * len(tables))
    path = None
    for row in conn.execute("PRAGMA database_list").fetchall():
        name = str(row[1])
        if name == "main":
            path = row[2]
            continue
        quoted = '"' + name.replace('"', '""') + '"'
        if conn.execute(
            f"SELECT 1 FROM {quoted}.sqlite_schema WHERE name IN ({marks}) "
            "LIMIT 1", tables,
        ).fetchone() is not None:
            return None             # an unqualified read could resolve there
    if not path:
        return None
    # Sorted here, not by an ORDER BY: `sqlite_schema` has no index, and the
    # recurring build path builds no sorter (#901 plan guard).
    schema = tuple(sorted(
        tuple(row) for row in conn.execute(
            "SELECT name, type, rootpage, sql FROM main.sqlite_schema "
            f"WHERE name IN ({marks})", tables)
    ))
    if any(row[1] != "table" for row in schema):
        return None
    mode = conn.execute("PRAGMA main.journal_mode").fetchone()
    if mode is None or str(mode[0]).lower() == "wal":
        return None
    page_size = int(conn.execute("PRAGMA main.page_size").fetchone()[0])
    page_count = int(conn.execute("PRAGMA main.page_count").fetchone()[0])
    freelist = int(conn.execute("PRAGMA main.freelist_count").fetchone()[0])
    cookie = int(conn.execute("PRAGMA main.schema_version").fetchone()[0])
    borrowed = _stats_borrowed_fd(str(path))
    if borrowed is None:
        return None
    inode, fd = borrowed
    found = _stats_page_identity(
        fd, (str(path), inode, page_size, cookie, schema),
        page_count, freelist)
    if found is None:
        return None
    return found, fd, page_size


def _stats_page_identity(fd: int, identity: tuple, page_count: int,
                         freelist: int) -> "tuple | None":
    """``identity`` when the header read through ``fd`` is the file the
    connection reads, as it reads it; None otherwise."""
    _path, _inode, page_size, cookie, _schema = identity
    header = os.pread(fd, 100, 0)
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        return None
    header_page_size = int.from_bytes(header[16:18], "big")
    if header_page_size == 1:
        header_page_size = 65536
    # The file must be the one the connection reads, as it reads it: the
    # header's page count is valid only when its version-valid-for number
    # equals its change counter.
    if header[24:28] != header[92:96] or (
        header_page_size,
        int.from_bytes(header[28:32], "big"),
        int.from_bytes(header[36:40], "big"),
        int.from_bytes(header[40:44], "big"),
    ) != (page_size, page_count, freelist, cookie):
        return None
    return identity


def _stats_relation_encoding(stats_conn, entry: tuple) -> bytes:
    """One relation's canonical JSON, exactly as it appears inside the
    digest's canonical JSON."""
    return json.dumps(
        _stats_relation_rows(stats_conn, entry),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _stats_relations_digest_parts(
    stats_conn, relations: tuple[tuple, ...],
) -> "tuple[str, tuple[bytes, ...]]":
    """``(digest, per-relation SHA-256)``: the cold digest computed relation
    by relation. With no indent and these separators, the canonical JSON of
    the list of relations is ``[`` + each relation's canonical JSON joined by
    ``,`` + ``]``, so the streamed hash is `_stats_relations_digest_cold`'s
    bit for bit."""
    digest = hashlib.sha256(b"[")
    parts = []
    for index, entry in enumerate(relations):
        encoded = _stats_relation_encoding(stats_conn, entry)
        if index:
            digest.update(b",")
        digest.update(encoded)
        parts.append(hashlib.sha256(encoded).digest())
    digest.update(b"]")
    return digest.hexdigest(), tuple(parts)


def _stats_table_pages(conn, tables: "tuple[str, ...]") -> dict:
    """Each table's b-tree and overflow pages, from SQLite's `dbstat`."""
    pages: "dict[str, list[int]]" = {table: [] for table in tables}
    for row in conn.execute(
            "SELECT name, pageno FROM dbstat('main') WHERE name IN "
            f"({','.join('?' * len(tables))})", tables):
        pages[str(row[0])].append(int(row[1]))
    return {table: tuple(sorted(found)) for table, found in pages.items()}


def _stats_content_digest(
    stats_conn, relations: tuple[tuple, ...], namespace: str,
) -> "str | None":
    """The digest through the content key, or None for the caller's cold
    path. Reads the key, and on a miss the relations, inside one read
    transaction, so the stored digest is the one those pages encode."""
    reader = not isinstance(stats_conn, sqlite3.Connection)
    if reader and getattr(
            type(stats_conn), "brackets_read_snapshot", False) is not True:
        return None                 # a per-statement session wrapper
    began = False
    if stats_conn.in_transaction:
        # Only a query session's snapshot (mode=ro under the authorizer):
        # any other open transaction may hold its own uncommitted writes,
        # which the file does not show. A reader's open unit is its
        # caller's, so it is left alone.
        if reader or not getattr(stats_conn, "query_session_snapshot", False):
            return None
    else:
        try:
            stats_conn.execute("BEGIN")
        except sqlite3.Error:
            return None
        began = True
    try:
        tables = tuple(sorted({str(entry[0]) for entry in relations}))
        memo_key = (f"{namespace}:content",)
        prior = _STATS_RELATIONS_DIGEST_MEMO.get(memo_key)
        try:
            found = _stats_content_identity(stats_conn, tables)
            if found is None:
                return None
            identity, fd, page_size = found
            inode = identity[1]
            if prior is not None and (
                    prior[0] != identity or prior[1] != relations):
                prior = None
            changed = tables
            if prior is not None:
                changed = tuple(
                    table for table in tables
                    if _stats_pages_hash(fd, page_size, prior[2][table][0])
                    != prior[2][table][1])
                if not changed:
                    if not _stats_fd_on_inode(fd, inode):
                        return None
                    return prior[4]
            fresh = _stats_table_pages(stats_conn, changed)
            table_pages = dict(prior[2]) if prior is not None else {}
            for table in changed:
                pages_hash = _stats_pages_hash(fd, page_size, fresh[table])
                if pages_hash is None:
                    return None
                table_pages[table] = (fresh[table], pages_hash)
            if not _stats_fd_on_inode(fd, inode):
                return None
        except (OSError, sqlite3.Error, TypeError, ValueError):
            return None
        digest = None
        parts = None
        if prior is not None:
            parts = prior[3]
            if all(
                hashlib.sha256(
                    _stats_relation_encoding(stats_conn, entry)).digest()
                == parts[index]
                for index, entry in enumerate(relations)
                if str(entry[0]) in changed
            ):
                digest = prior[4]
        if digest is None:
            digest, parts = _stats_relations_digest_parts(
                stats_conn, relations)
        _STATS_RELATIONS_DIGEST_MEMO[memo_key] = (
            identity, relations, table_pages, parts, digest)
        return digest
    finally:
        if began and stats_conn.in_transaction:
            try:
                stats_conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def _stats_relations_digest(
    stats_conn: sqlite3.Connection,
    relations: tuple[tuple, ...],
    *,
    memo_namespace: "str | None" = None,
) -> str:
    signal = None
    observed_at = 0.0
    if memo_namespace is not None:
        # The clock is read BEFORE the file, so the settle test compares the
        # file against an instant no later than the relation reads.
        observed_at = _stats_memo_now()
        signal = _stats_relations_digest_signal(stats_conn)
    key = (memo_namespace, signal) if signal is not None else None
    if key is not None and _stats_stamps_are_whole_second(
            signal[4], signal[5]):
        # #888 S2 §5.7: a whole-second key is refused for lookup and storage.
        key = None
    if key is not None:
        cached = _STATS_RELATIONS_DIGEST_MEMO.get(key)
        if cached is not None:
            return cached
    digest = None
    if memo_namespace in _STATS_CONTENT_MEMO_NAMESPACES:
        digest = _stats_content_digest(stats_conn, relations, memo_namespace)
    if digest is None:
        digest = _stats_relations_digest_cold(stats_conn, relations)
    if key is not None and _stats_relations_digest_memoizable(
        stats_conn, signal, observed_at,
    ):
        for prior in tuple(_STATS_RELATIONS_DIGEST_MEMO):
            if prior[0] == memo_namespace:
                _STATS_RELATIONS_DIGEST_MEMO.pop(prior, None)
        _STATS_RELATIONS_DIGEST_MEMO[key] = digest
    return digest


def claude_stats_digest(stats_conn: sqlite3.Connection) -> str:
    """Hash the Claude-owned alert relations, canonically ordered.

    A missing table is an empty relation, so an older or fresh stats database
    still has a stable digest — the same posture ``codex_stats_digest`` takes.
    """
    return _stats_relations_digest(
        stats_conn,
        _CLAUDE_STATS_DIGEST_RELATIONS,
        memo_namespace="claude",
    )


def codex_stats_digest(stats_conn: sqlite3.Connection) -> str:
    """Hash exact, canonically ordered Codex-derived stats relations.

    A missing table is an empty relation so an older/fresh stats database has a
    stable digest. Other SQLite failures remain visible to the builder, which
    then follows the source all-or-prior failure matrix instead of publishing a
    guessed identity.
    """
    return _stats_relations_digest(
        stats_conn,
        _CODEX_STATS_DIGEST_RELATIONS,
        memo_namespace="codex",
    )


# #1146 §6.4: what the Antigravity source reads from stats.db. Frames and
# readings are only ever inserted, so the newest rowid of each stands for the
# whole history; the pairs, the resets, the alerts and the account labels are
# few. A reset never changes once it is stored; a correction is a row of its own.
_ANTIGRAVITY_STATS_DIGEST_RELATIONS: tuple[tuple, ...] = (
    (
        "antigravity_quota_pairs",
        "SELECT profile_key, account_key, first_captured_at_utc, "
        "last_captured_at_utc FROM antigravity_quota_pairs "
        "ORDER BY profile_key, account_key",
    ),
    (
        "antigravity_quota_frames",
        "SELECT MAX(rowid) FROM antigravity_quota_frames",
    ),
    (
        "antigravity_quota_readings",
        "SELECT MAX(rowid) FROM antigravity_quota_readings",
    ),
    (
        "antigravity_quota_resets",
        "SELECT reset_id FROM antigravity_quota_resets ORDER BY reset_id",
    ),
    (
        "antigravity_quota_reset_corrections",
        "SELECT reset_id, revision, action FROM antigravity_quota_reset_corrections "
        "ORDER BY reset_id, revision",
    ),
    (
        "antigravity_quota_reset_state",
        "SELECT id FROM antigravity_quota_reset_state",
    ),
    (
        "quota_threshold_events",
        "SELECT source_root_key, account_key, observed_slot, resets_at_utc, threshold, "
        "segment_key, qualifying_percent, severity, disposition, alerted_at, orphaned_at "
        "FROM quota_threshold_events WHERE source='antigravity'",
        _sqlite_order_row_key,
    ),
    (
        "budget_milestones",
        "SELECT period_start_at, period, threshold, budget_usd, spent_usd, "
        "consumption_pct, crossed_at_utc, alerted_at FROM budget_milestones "
        "WHERE vendor='antigravity'",
        _sqlite_order_row_key,
    ),
    (
        "accounts",
        "SELECT first_seen_utc, account_key, email, label, label_source, "
        "plan_type FROM accounts WHERE provider='antigravity'",
        _sqlite_order_row_key,
    ),
)


def antigravity_stats_digest(stats_conn: sqlite3.Connection) -> str:
    """Hash the stats relations the Antigravity source is built from, with
    the posture of ``codex_stats_digest``."""
    return _stats_relations_digest(
        stats_conn,
        _ANTIGRAVITY_STATS_DIGEST_RELATIONS,
        memo_namespace="antigravity",
    )


# #836 spec 5.7 item 1: the Claude weekly REJECTION state. A weekly credit's
# retry can retire a stale replica in place with no new snapshot and a
# deduplicated reset, and a suppression replacement or a convergence can
# restore one; a DELETE of a referenced snapshot rewrites the milestone's FK to
# the `0` sentinel without moving any `MAX(id)`. None of those moves another
# signature leg, so this one digests the two relations they change:
#
#   * the suppression-retired snapshots (held, without the held-write payload
#     marker), which the card's sample selection depends on;
#   * the five-hour milestones whose effective weekly join is unavailable
#     (absent snapshot, the `0` sentinel, or retired), which every published
#     `effective_seven_day_pct_at_crossing` depends on.
#
# The predicates are `_cctally_five_hour.effective_weekly_value_sql` /
# `weekly_join_unavailable_sql`'s, spelled here because this kernel may not
# import the glue. Ids only, rowid-ordered (no sorter); both relations are
# empty on a store that never retired a row, and the wrapper maps that state to
# "" so `data_version` and the Claude source version keep their bytes.
_WEEKLY_RETIRED_PREDICATE = (
    "{a}weekly_observation_held = 1 AND "
    "json_extract({a}payload_json, '$.weeklyObservationHeld') IS NOT 1"
)


def _claude_weekly_retired_relations(
    stats_conn: sqlite3.Connection,
) -> tuple[tuple[str, str], ...]:
    try:
        cols = {str(row[1]) for row in stats_conn.execute(
            "PRAGMA table_info(weekly_usage_snapshots)")}
    except sqlite3.Error:
        cols = set()
    if "weekly_observation_held" in cols:
        retired = _WEEKLY_RETIRED_PREDICATE.format(a="")
        unavailable = ("s.id IS NULL OR ("
                       + _WEEKLY_RETIRED_PREDICATE.format(a="s.") + ")")
    else:
        # A store without the column cannot hold a held row
        # (`_cctally_core.weekly_held_exclusion`).
        retired = "0"
        unavailable = "s.id IS NULL"
    return (
        (
            "weekly_usage_snapshots_retired",
            f"SELECT id FROM weekly_usage_snapshots WHERE {retired} "
            "ORDER BY id",
        ),
        (
            "five_hour_milestones_unavailable_join",
            "SELECT m.id FROM five_hour_milestones AS m "
            "LEFT JOIN weekly_usage_snapshots AS s ON s.id = m.usage_snapshot_id "
            f"WHERE {unavailable} ORDER BY m.id",
        ),
    )


#: `_stats_relations_digest` over two EMPTY relations: the no-rejection state.
_EMPTY_TWO_RELATION_DIGEST = hashlib.sha256(b"[[],[]]").hexdigest()


def claude_weekly_retired_digest(stats_conn: sqlite3.Connection) -> str:
    """One digest over the Claude weekly rejection state (#836, spec 5.7
    item 1), or ``""`` when no snapshot is retired and no five-hour
    milestone's join is unavailable.

    Read through `_stats_relations_digest` under its own memo namespace,
    statement-scoped and outside any stats transaction (as
    `_tui_compute_dispatch_signature` reads every stats leg), so a settled
    rollback-journal index costs no scan on an idle tick.
    """
    digest = _stats_relations_digest(
        stats_conn,
        _claude_weekly_retired_relations(stats_conn),
        memo_namespace="claude_weekly_retired",
    )
    return "" if digest == _EMPTY_TWO_RELATION_DIGEST else digest


# #1015 spec 5.4: the two relation digests of the dashboard dispatch key's
# `calibration_dependency` component. Neither is a `SnapshotSignature` leg, so
# the published `data_version` contract is unchanged; both ride the dispatch
# KEY, as `codex_dependency` does, and each memoizes under its own namespace so
# an unchanged, settled stats file costs no relation scan on an idle tick.
#
# The basis digest covers every input `read_correction_facts` reads: the
# completed batches with their commit coordinates and footprints, and each
# reviewed decision row with its op coordinate and the index row it resolves
# to. The index is joined rather than scanned whole: it grows with every Claude
# weekly reading, and only the rows a decision references (or a reference that
# later resolves) can change an assessment.
#
# #1046: the lineage and ops relations carry a third element, a row key, and no
# `ORDER BY`. Each key admits NULL, so its autoindex serves only the first
# term of the all-column order and SQLite sorted the rest of the whole history
# in a temp B-tree on every cold dashboard build. `_stats_relation_rows` sorts
# the rows the digest already materializes, in SQLite's own order, so the
# digest bytes are unchanged.
_CALIBRATION_BASIS_DIGEST_RELATIONS: tuple[tuple, ...] = (
    (
        "correction_batch_lineage",
        "SELECT batch_id, commit_segment, commit_offset "
        "FROM correction_batch_lineage",
        _sqlite_order_row_key,
    ),
    (
        "correction_batch_footprint",
        "SELECT batch_id, provider, account_key FROM correction_batch_footprint "
        "ORDER BY batch_id, provider, account_key",
    ),
    (
        "claude_weekly_correction_history",
        "SELECT h.decision_op_id, h.observation_id, h.disposition, "
        "o.op_segment, o.op_offset, i.account_key, i.captured_at_utc "
        "FROM claude_weekly_correction_history AS h "
        "LEFT JOIN claude_weekly_correction_ops AS o "
        "ON o.decision_op_id = h.decision_op_id "
        "LEFT JOIN claude_weekly_observation_index AS i "
        "ON i.observation_id = h.observation_id "
        "ORDER BY h.decision_op_id, h.observation_id, h.disposition, "
        "o.op_segment, o.op_offset, i.account_key, i.captured_at_utc",
    ),
    (
        "claude_weekly_correction_ops",
        "SELECT decision_op_id, op_segment, op_offset "
        "FROM claude_weekly_correction_ops",
        _sqlite_order_row_key,
    ),
)

# The supersession digest: the explicit rows (every provider) and each
# transition's frozen lineage, the other input of a derived supersession.
_CALIBRATION_SUPERSESSION_DIGEST_RELATIONS: tuple[tuple[str, str], ...] = (
    (
        "meter_rate_change_supersessions",
        f"SELECT {_METER_RATE_CHANGE_SUPERSESSION_COLUMNS} "
        "FROM meter_rate_change_supersessions "
        f"ORDER BY {_METER_RATE_CHANGE_SUPERSESSION_COLUMNS}",
    ),
    (
        "meter_rate_change_events",
        "SELECT provider, account_key, effective_from, detected_at_utc, "
        "fit_lineage FROM meter_rate_change_events "
        "ORDER BY provider, account_key, effective_from, detected_at_utc, "
        "fit_lineage",
    ),
)


def calibration_basis_digest(stats_conn: sqlite3.Connection) -> str:
    """Hash the correction lineage relations (#1015 spec 5.4).

    A missing table is an empty relation, so a store older than epoch 1022
    has a stable digest; other SQLite failures propagate, like the two
    provider digests.
    """
    return _stats_relations_digest(
        stats_conn,
        _CALIBRATION_BASIS_DIGEST_RELATIONS,
        memo_namespace="calibration_basis",
    )


def calibration_supersession_digest(stats_conn: sqlite3.Connection) -> str:
    """Hash the supersession rows and the transitions' frozen lineage."""
    return _stats_relations_digest(
        stats_conn,
        _CALIBRATION_SUPERSESSION_DIGEST_RELATIONS,
        memo_namespace="calibration_supersession",
    )


def assess_codex_projection_coherence(
    *,
    active_root_keys: tuple[str, ...] | list[str] | set[str],
    physical_signatures: Mapping[str, str],
    projection_signatures: Mapping[str, str],
) -> ProjectionCoherence:
    """Require a complete, exact physical-signature match for every root."""
    for root_key in sorted(active_root_keys):
        physical = physical_signatures.get(root_key)
        if physical is None:
            return ProjectionCoherence(False, "missing_physical_signature")
        projection = projection_signatures.get(root_key)
        if projection is None:
            return ProjectionCoherence(False, "missing_projection_state")
        if physical != projection:
            return ProjectionCoherence(False, "physical_signature_mismatch")
    return ProjectionCoherence(True)
