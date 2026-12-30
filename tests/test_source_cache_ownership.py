"""The retained-byte ownership graph for the Codex source caches.

#769 S6 T2a, #716 Task B. The retained-size oracle counts a shared object
identity ONCE across everything it walks. A sum of per-cache charges only
agrees with that if each shared payload has exactly one cache carrying its
charge, and the source caches share three payload classes: accounting rows,
adapted `CodexEntry` values, and the labelled row copies the project label
cache produces. The graph in `bin/_cctally_dashboard_sources.py` names the one
owner of each, and these tests are what hold it to that claim.

Both directions are asserted, because only one of them is bounded.

UPWARD. A payload charged twice inflates the running total, and the total is
what admission compares against its budget, so a double charge evicts a cache
that was never over budget. No owner's charge may exceed one walk of its own
cache, and the sum may not exceed one walk of the whole graph.

DOWNWARD. FOUR owners are charged in CLOSED FORM and deliberately understate,
and nothing in the product bounds by how much — so a budget compared against
the sum is a heuristic over declared charges and NOT a cap on memory. An
`incremental <= whole_graph` assertion alone permits an owner that charges
zero, which is why the fidelity test below holds every WALKED owner to a stated
lower bound as well, and pins the closed-form set to exactly the four named in
`CODEX_SOURCE_CHARGE_FIDELITY`. A fifth owner going closed-form without saying
so is what that test exists to catch.
"""
from __future__ import annotations

import sys
from dataclasses import replace

import pytest

from _lib_retained_size import retained_size_bytes  # noqa: E402
import _cctally_dashboard_sources as sources  # noqa: E402

from test_dashboard_source_read_model import (  # noqa: E402
    NOW,
    START,
    _seeded_context,
)
from test_snapshot_bounded_work import (  # noqa: E402
    _broaden_corpus,
    _widen_corpus,
)


@pytest.fixture
def built(tmp_path, monkeypatch):
    """One real Codex source build over a population with several of everything.

    `_widen_corpus` alone clones one template row twelve times, so every
    partition this graph reasons about has exactly one bucket and the
    double-charge residual is one string counted thirteen times — far inside
    any bound this file could state. `_broaden_corpus` adds several accounts,
    projects, sessions and models, and two projects that collide on their
    label, so the shared payloads really are shared between distinct owners.
    """
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    _widen_corpus(cache)
    shape = _broaden_corpus(cache)
    assert shape["accounts"] > 1 and shape["conversations"] > 1, shape
    module = sys.modules["_cctally_dashboard_sources"]
    module.reset_codex_source_caches()
    context = module.DashboardReadContext(
        cache_conn=cache, stats_conn=stats, range_start=START, now_utc=NOW,
        display_tz_name="UTC",
    )
    module.build_codex_source_state(context, data_version="ownership")
    try:
        yield module
    finally:
        module.reset_codex_source_caches()
        cache.close()
        stats.close()


# ── the graph describes the set the build checkpoints ─────────────────────

def test_the_graph_names_every_checkpointed_cache_in_order():
    """Drift here is a desynchronised total, not a cosmetic mismatch.

    `_codex_source_caches` is the one definition of what a build checkpoints
    and what a cold reference discards. An owner list that has drifted from it
    either charges a cache nothing or charges a cache that is not there.
    """
    caches = sources._codex_source_caches()
    owners = sources._CODEX_SOURCE_CACHE_OWNERS
    assert tuple(owner.cache for owner in owners) == caches
    assert len({owner.name for owner in owners}) == len(owners)
    for owner in owners:
        assert owner.owns and owner.borrows, owner.name
        assert (owner.charge is None) != (owner.reader is None), (
            f"{owner.name} must be charged per entry or self-reported, not "
            "both and not neither")


def test_every_declared_charge_is_bound_to_its_cache():
    for owner in sources._CODEX_SOURCE_CACHE_OWNERS:
        assert owner.cache._cache_owner_name == owner.name
        assert owner.cache._cache_owner_charge is owner.charge


# ── the borrowed and opaque seams the graph is built on ───────────────────

def test_a_borrowed_referent_is_charged_nothing_and_not_descended_into():
    payload = ["borrowed"] * 64
    owned = (1, 2, 3)
    container = {"own": owned, "shared": payload}
    lent = retained_size_bytes(container, borrowed=lambda obj: obj is payload)
    assert lent < retained_size_bytes(container)
    # Exactly the container, its two keys and the half it still owns.
    assert lent == (
        sys.getsizeof(container) + sys.getsizeof("own")
        + sys.getsizeof("shared") + retained_size_bytes(owned))


def test_the_borrowed_predicate_is_never_applied_to_the_value_itself():
    """Asking for the size of something you call borrowed is contradictory."""
    payload = ("a", "b")
    assert retained_size_bytes(payload, borrowed=lambda _obj: True) == (
        sys.getsizeof(payload))


def test_an_opaque_container_is_charged_its_shell_and_not_descended():
    rows = tuple(object() for _ in range(32))
    holder = {"rows": rows}
    shallow = retained_size_bytes(holder, opaque=lambda obj: obj is rows)
    assert shallow == (
        sys.getsizeof(holder) + sys.getsizeof("rows") + sys.getsizeof(rows))
    assert shallow < retained_size_bytes(holder)


# ── no double charging, against the existing oracle ───────────────────────

def test_no_payload_is_charged_twice_on_a_built_population(built):
    """The sum of declared charges never exceeds one walk of the whole graph.

    The comparison is deliberately against the UNRESTRICTED oracle over the
    same containers the removed background worker walked. That number counts
    every shared identity once and is therefore an upper bound on any honest
    partition of it. A sum above it is proof that some payload is being paid
    for by more than one owner.
    """
    module = built
    caches = module._codex_source_caches()
    whole_graph = retained_size_bytes(tuple(dict(cache) for cache in caches))
    incremental = module.codex_source_retained_bytes()
    assert incremental > 0, (
        "non-vacuity: a completed build must retain something to charge")
    breakdown = "\n".join(
        f"  {owner.name}: charged {owner.retained_bytes()} against "
        f"{retained_size_bytes(dict(owner.cache))} reachable"
        for owner in module._CODEX_SOURCE_CACHE_OWNERS
    )
    assert incremental <= whole_graph, (
        f"double charging: {incremental} charged against {whole_graph} "
        f"reachable bytes\n{breakdown}")
    for owner in module._CODEX_SOURCE_CACHE_OWNERS:
        reachable = retained_size_bytes(dict(owner.cache))
        assert owner.retained_bytes() <= reachable, (
            f"{owner.name} charges {owner.retained_bytes()} for {reachable} "
            "reachable bytes, so it is paying for one payload more than once")


def test_the_charge_fidelity_declaration_covers_every_owner():
    """Every owner is either walked or a declared closed-form under-charge."""
    fidelity = sources.CODEX_SOURCE_CHARGE_FIDELITY
    names = tuple(owner.name for owner in sources._CODEX_SOURCE_CACHE_OWNERS)
    assert tuple(sorted(fidelity)) == tuple(sorted(names))
    closed = {
        name for name, value in fidelity.items() if value != "walked"}
    assert closed == {
        "entry_adapters", "visible_population", "project_labels"}, (
        "a fourth owner became a closed-form under-charge without the "
        "declaration saying so, and the budget is compared against a sum that "
        "includes it")
    for name in closed:
        assert fidelity[name].startswith("closed-form: "), name
        assert len(fidelity[name]) > 60, (
            f"{name} must state WHY it understates, not merely that it does")


def test_the_label_cache_owns_its_copies_without_recharging_their_rows():
    """A labelled copy shares every field but one with the row it replaces."""
    module = sources
    row = _sample_row()
    labelled = replace(row, display_label="alpha")
    value = {
        "pairs": frozenset({(str(row.project_key), str(row.project_label))}),
        "labels": {str(row.project_key): "alpha"},
        "entries": {int(row.cache_entry_id): (row, labelled)},
    }
    charged = module._charge_project_label_entry("key", value)
    assert charged > 0
    assert charged < retained_size_bytes(value), (
        "charging the raw row here would duplicate the accounting carrier")
    assert charged >= sys.getsizeof(labelled)


def test_the_project_wire_entry_charges_its_signature_and_wire():
    """#872: the entry is `(signature, wire)`; a larger wire costs more."""
    module = sources
    small = (("signature",), {"rows": ()})
    large = (("signature",), {"rows": tuple({"key": f"k{i}"} for i in range(64))})
    assert module._charge_project_wire_entry("k", large) > (
        module._charge_project_wire_entry("k", small))
    assert module._charge_project_wire_entry("k", small) >= sys.getsizeof(small)


def _sample_row(index: int = 1):
    import datetime as dt

    from _lib_source_analytics import QualifiedCodexEntry

    return QualifiedCodexEntry(
        timestamp=dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc),
        session_id=f"session-{index}",
        model="gpt-5",
        input_tokens=1,
        cached_input_tokens=0,
        output_tokens=1,
        reasoning_output_tokens=0,
        total_tokens=2,
        source_path=f"/rollouts/{index}.jsonl",
        cost_usd=0.5,
        project_key=f"project-{index}",
        project_label=f"label-{index}",
        display_label=f"label-{index}",
        source_root_key="root",
        conversation_key=f"conversation-{index}",
        cache_entry_id=index,
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
