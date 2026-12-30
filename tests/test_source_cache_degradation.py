"""Segmented LRU degradation instead of clearing every Codex source cache.

#769 S6 T2a, #716 Task B. Both source caps cleared everything when exceeded, so
a population permanently above a cap rebuilt and discarded on every generation.
That is not a hypothetical: on the sealed #786 v3 `current` corpus the 768 MiB
accelerator ceiling fired once during a single run and evicted 222,932 entries
at a stroke, and the background verifier that produced the verdict never
completed a generation, so the caches were admitted against a byte figure that
stayed at zero until the clear.

Eviction is now byte-weighted and least-recently-used over the entries the
caches already key by stable semantic units — account, parent, project, session
and physical row id. Cold buckets go until the total is within budget, and
everything else stays resident, so an above-cap steady state rebuilds only what
was evicted.

Eviction affects ACCELERATION ONLY. Every miss rebuilds from the current
immutable accounting generation, so privacy, attribution, ordering, envelope
bytes and latest-wins output are unaffected, and the last test here is what
holds that claim to a byte comparison rather than to an argument.
"""
from __future__ import annotations

import sys

import pytest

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
def env(tmp_path, monkeypatch):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    _widen_corpus(cache)
    shape = _broaden_corpus(cache)
    assert shape["rows"] >= 40 and shape["accounts"] > 1, shape
    module = sys.modules["_cctally_dashboard_sources"]
    module.reset_codex_source_caches()
    try:
        yield ns, cache, stats, module
    finally:
        module.reset_codex_source_caches()
        cache.close()
        stats.close()


def _context(module, cache, stats):
    return module.DashboardReadContext(
        cache_conn=cache, stats_conn=stats, range_start=START, now_utc=NOW,
        display_tz_name="UTC",
    )


def _resident(module):
    return sum(len(cache) for cache in module._codex_source_caches())


# ── a cap evicts what does not fit, not everything ────────────────────────

def test_an_above_cap_population_keeps_everything_that_fits(env, monkeypatch):
    _ns, _cache, _stats, module = env
    module.reset_codex_source_caches()
    for index in range(12):
        module._CODEX_PERIOD_VIEW_CACHE[f"bucket-{index}"] = ("payload",) * 8
    total = module.codex_source_retained_bytes()
    assert total > 0

    # A budget that fits roughly half of them.
    monkeypatch.setattr(
        module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", total // 2)
    module.enforce_codex_source_accelerator_bounds()

    remaining = _resident(module)
    assert 0 < remaining < 12, (
        f"{remaining} of 12 buckets survived; a cap must evict what does not "
        "fit rather than discarding the whole cache")
    assert module.codex_source_retained_bytes() <= total // 2


def test_eviction_takes_the_least_recently_used_bucket_first(env, monkeypatch):
    _ns, _cache, _stats, module = env
    module.reset_codex_source_caches()
    module._CODEX_PERIOD_VIEW_CACHE["oldest"] = ("payload",) * 8
    module._CODEX_PERIOD_VIEW_CACHE["newest"] = ("payload",) * 8
    # Reading the older bucket makes it the recently used one.
    module._CODEX_PERIOD_VIEW_CACHE.touch("oldest")

    total = module.codex_source_retained_bytes()
    monkeypatch.setattr(
        module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", total // 2)
    module.enforce_codex_source_accelerator_bounds()

    assert "oldest" in module._CODEX_PERIOD_VIEW_CACHE
    assert "newest" not in module._CODEX_PERIOD_VIEW_CACHE


def test_a_large_population_is_evicted_past_the_budget_to_the_low_water_mark(
    env, monkeypatch,
):
    """The low-water margin, executed rather than only declared.

    `_CODEX_SOURCE_ACCELERATOR_LOW_WATER` applies only above
    `_CODEX_SOURCE_ACCELERATOR_LOW_WATER_MIN_ENTRIES` residents, and every
    other test in this file holds two orders of magnitude fewer entries than
    that, so the branch credited with the measured 98.5 ms to 64.1 ms
    improvement was executed by nothing in the estate. This crosses the gate.
    """
    _ns, _cache, _stats, module = env
    module.reset_codex_source_caches()
    residents = int(module._CODEX_SOURCE_ACCELERATOR_LOW_WATER_MIN_ENTRIES) + 64
    for index in range(residents):
        module._CODEX_PERIOD_VIEW_CACHE[f"bucket-{index:05d}"] = ("payload",)
    assert _resident(module) >= int(
        module._CODEX_SOURCE_ACCELERATOR_LOW_WATER_MIN_ENTRIES), (
        "non-vacuity: the margin applies only above the entry floor")
    total = module.codex_source_retained_bytes()
    budget = int(total * 0.98)
    monkeypatch.setattr(module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", budget)

    module.enforce_codex_source_accelerator_bounds()

    after = module.codex_source_retained_bytes()
    low_water = int(budget * module._CODEX_SOURCE_ACCELERATOR_LOW_WATER)
    assert after <= low_water, (
        f"{after} bytes retained against a {budget}-byte budget with a "
        f"{low_water}-byte low-water mark; the pass stopped at the budget, so "
        "the next build is one entry over it again and pays a full candidate "
        "pass over every resident key")
    # A margin, not a clear: the point of evicting past the budget is that the
    # NEXT several passes take the early return, not that the cache empties.
    assert len(module._CODEX_PERIOD_VIEW_CACHE) > residents // 2, (
        "the low-water margin must free headroom, not the whole cache")


def test_a_steady_state_above_the_cap_rebuilds_only_what_was_evicted(
    env, monkeypatch,
):
    """The defect: a permanently above-cap population rebuilt everything."""
    _ns, _cache, _stats, module = env
    module.reset_codex_source_caches()
    for index in range(10):
        module._CODEX_PERIOD_VIEW_CACHE[f"bucket-{index}"] = ("payload",) * 8
    total = module.codex_source_retained_bytes()
    monkeypatch.setattr(
        module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", int(total * 0.6))

    module.enforce_codex_source_accelerator_bounds()
    survivors = set(module._CODEX_PERIOD_VIEW_CACHE)
    assert survivors

    # The next generation touches the survivors, as a build reading them does,
    # and admission leaves them alone because the total is inside the budget.
    for key in survivors:
        module._CODEX_PERIOD_VIEW_CACHE.touch(key)
    module.enforce_codex_source_accelerator_bounds()
    assert survivors <= set(module._CODEX_PERIOD_VIEW_CACHE), (
        "a second admission pass evicted buckets that were already within "
        "budget")


# ── eviction changes acceleration only ────────────────────────────────────

def _plain(value):
    """Mappings and sequences as plain containers, IN THE SAME ORDER.

    The source state carries `MappingProxyType`, which the outbound encoder
    does not descend into. Rebuilding it as `dict`/`list` preserves insertion
    order, which is precisely what the byte comparison below is for.
    """
    from types import MappingProxyType

    if isinstance(value, (dict, MappingProxyType)):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _describe_difference(left: bytes, right: bytes) -> str:
    """A readable window around the first differing byte."""
    if left == right:
        return "identical"
    index = next(
        (i for i, (a, b) in enumerate(zip(left, right)) if a != b),
        min(len(left), len(right)))
    lo = max(0, index - 90)
    return (
        f"first difference at byte {index}\n"
        f"  left : ...{left[lo:index + 90]!r}\n"
        f"  right: ...{right[lo:index + 90]!r}")


def _envelope_bytes(state):
    """The published envelope, encoded by the PRODUCTION encoder.

    `degraded.data == warm.data` was the wrong assertion. Mapping equality
    ignores insertion order and JSON serialisation does not, and Task 12 step 1
    names ordering explicitly — so a reordering that changed every published
    byte would have passed. This encodes what the dashboard actually sends.
    """
    from _lib_dashboard_json import encode_dashboard_json_bytes

    return encode_dashboard_json_bytes(_plain({
        "data": state.data,
        "availability": state.availability,
        "freshness": state.freshness,
        "warnings": [
            {"code": w.code, "domain": w.domain} for w in state.warnings],
        "capabilities": {
            name: {"status": cap.status, "semantics": cap.semantics}
            for name, cap in state.capabilities.items()
        },
    }), default=str)


def test_a_partially_evicted_cache_publishes_identical_envelope_bytes(
    env, monkeypatch,
):
    """The new steady state: some buckets gone, most still resident.

    Nothing previously built a published envelope from a PARTIALLY evicted
    cache. The old test monkeypatched the cap to 1 and enforced once after the
    fold, which is a warm build followed by a total wipe, so it proved
    `warm == cold` and never touched the mixed state eviction actually leaves.
    """
    _ns, cache, stats, module = env
    context = _context(module, cache, stats)

    module.reset_codex_source_caches()
    warm = _envelope_bytes(
        module.build_codex_source_state(context, data_version="reference"))

    resident_before = _resident(module)
    assert resident_before > 2, resident_before
    real_budget = module._CODEX_SOURCE_ACCELERATOR_MAX_BYTES
    total = module.codex_source_retained_bytes()
    monkeypatch.setattr(
        module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", int(total * 0.6))
    module.enforce_codex_source_accelerator_bounds()
    survivors = _resident(module)
    assert 0 < survivors < resident_before, (
        f"non-vacuity: {survivors} of {resident_before} survived, so the "
        "cache was not PARTIALLY evicted")

    # Restore the real budget by SETTING it, never `monkeypatch.undo()`: the
    # `env` fixture shares this monkeypatch instance, so undoing here would also
    # undo the data-directory redirection and the `CODEX_HOME` the corpus lives
    # under, and the next build would read a different store.
    monkeypatch.setattr(
        module, "_CODEX_SOURCE_ACCELERATOR_MAX_BYTES", real_budget)
    partial = _envelope_bytes(
        module.build_codex_source_state(context, data_version="reference"))
    assert partial == warm, (
        "a build over a partially evicted cache published different bytes\n"
        + _describe_difference(warm, partial))


def test_a_population_signature_miss_publishes_identical_envelope_bytes(env):
    """An unnecessary miss is acceptable; different bytes are not.

    The miss is forced the way production forces one — by regressing the
    accounting ledger head, which is what a rebuilt store looks like and what
    `build_cached_codex_accounting` answers with a cold reconstruction. A cold
    result names no base (#872), so the fold's G1 discards every derived cache
    and they rebuild from the full population; the bytes must still match.
    """
    _ns, cache, stats, module = env

    context = _context(module, cache, stats)
    module.reset_codex_source_caches()
    warm = _envelope_bytes(
        module.build_codex_source_state(context, data_version="reference"))
    signature = module._codex_project_population_signature()
    assert signature is not None, (
        "non-vacuity: the build must publish a population signature")

    cache.execute(
        "UPDATE cache_meta SET value='0' "
        "WHERE key='codex_accounting_mutation_seq'")
    cache.commit()
    missed = _envelope_bytes(
        module.build_codex_source_state(context, data_version="reference"))
    assert module._codex_project_population_signature() != signature, (
        "non-vacuity: the forced reconstruction must move the population name")
    assert missed == warm, (
        "a signature miss rebuilt a different population\n"
        + _describe_difference(warm, missed))


# ── the cap that is deliberately still all-or-nothing ─────────────────────

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
