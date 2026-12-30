"""The accounting population signature and the project caches built on it.

#769 S6 T2a, #716 Task B. `_cached_project_labeled_entries` proved a hit by
building a `frozenset` of every entry's `(project_key, project_label)` pair and
comparing it, and `_cached_projects_wire` did the same before it could reuse
anything. The nominal reuse path was therefore proportional to the whole
population, every tick, whether or not one row had changed — 891,584 pairs
visited across one run on the sealed 222,888-row measurement corpus.

`build_cached_codex_accounting` now returns an exact `population_signature`,
and the project caches compare that instead of scanning. A clean hit visits
zero accounting rows.

The direction of the guarantee is deliberate and asymmetric. An unnecessary
MISS is acceptable — it costs a rebuild. A stale HIT is not, because it serves
a population that no longer exists. Every assertion below is written in that
direction: each thing that can change the population must move the signature,
and no test asserts that anything fails to move it.
"""
from __future__ import annotations

import datetime as dt
import sys

import pytest

import _lib_snapshot_cache as snapshot  # noqa: E402  (bin/ on sys.path)

from test_dashboard_source_read_model import (  # noqa: E402
    NOW,
    START,
    _seeded_context,
)
from test_snapshot_bounded_work import (  # noqa: E402
    _broaden_corpus,
    _widen_corpus,
)


class _CountingTuple(tuple):
    """A population that reports every scan of itself.

    `len()` and indexing do not iterate; a `frozenset(... for entry in
    entries)` comprehension does. Counting `__iter__` is therefore exactly the
    question "did this code path visit the accounting rows?".
    """

    scans = 0

    def __iter__(self):
        type(self).scans += 1
        return super().__iter__()


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns, cache, stats = _seeded_context(tmp_path, monkeypatch)
    _widen_corpus(cache)
    shape = _broaden_corpus(cache)
    assert shape["conversations"] > 1 and shape["sessions"] > 1, shape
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


def _accounting(cache, *, range_end=None, extra=("speed", ("root",)),
                range_start=START):
    """One `build_cached_codex_accounting` round over the seeded corpus."""
    from _cctally_source_analytics import load_cached_rooted_codex_accounting_entries

    end = range_end or (NOW + dt.timedelta(microseconds=1))

    def load_all():
        return load_cached_rooted_codex_accounting_entries(
            range_start, end, speed="auto", cache_conn=cache)

    def load_paths(identities):
        return tuple(
            entry for entry in load_all()
            if (str(entry.source_root_key), str(entry.source_path)) in set(
                identities)
        )

    return snapshot.build_cached_codex_accounting(
        cache_conn=cache,
        range_start=range_start,
        range_end=end,
        extra_signature=extra,
        load_all=load_all,
        load_paths=load_paths,
        path_of=lambda e: (str(e.source_root_key), str(e.source_path)),
        account_of=lambda e: str(e.account_key),
        order_key=lambda e: (
            e.timestamp, str(e.source_root_key), str(e.source_path),
            str(e.session_id),
        ),
        identity_of=lambda e: (
            e.timestamp, str(e.source_path), str(e.session_id)),
    )


# ── the signature exists and is exact ──────────────────────────────────────

def test_the_result_carries_a_population_signature(env):
    _ns, cache, _stats, _module = env
    snapshot.reset_codex_accounting_cache_state()
    result = _accounting(cache)
    assert result.cold is True
    assert result.population_signature is not None
    assert isinstance(result.population_signature, tuple)


def test_an_insert_moves_the_signature(env):
    _ns, cache, _stats, _module = env
    snapshot.reset_codex_accounting_cache_state()
    before = _accounting(cache).population_signature
    _widen_corpus(cache, files=1, per_file=1, prefix="inserted",
                  offset_base=90_000)
    assert _accounting(cache).population_signature != before


def test_an_update_moves_the_signature_and_misses(env):
    """Task 11 step 1 names insert, update AND delete. Only insert was covered."""
    _ns, cache, _stats, _module = env
    snapshot.reset_codex_accounting_cache_state()
    before = _accounting(cache)
    assert before.population_signature is not None

    row_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    cache.execute(
        "UPDATE codex_session_entries SET account_key = ? WHERE id = ?",
        ("acct-restamped", row_id))
    cache.commit()

    after = _accounting(cache)
    assert after.population_signature != before.population_signature, (
        "an in-place attribution restamp changes which account every "
        "downstream domain files the row under, so it must move the name")
    assert any(
        str(getattr(entry, "account_key", "")) == "acct-restamped"
        for entry in after.entries), (
        "non-vacuity: the update must be visible in the reloaded population")


def test_a_delete_moves_the_signature_and_misses(env):
    _ns, cache, _stats, _module = env
    snapshot.reset_codex_accounting_cache_state()
    before = _accounting(cache)
    count_before = len(before.entries)
    assert count_before > 1

    row_id = cache.execute(
        "SELECT id FROM codex_session_entries ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    cache.execute("DELETE FROM codex_session_entries WHERE id = ?", (row_id,))
    cache.commit()

    after = _accounting(cache)
    assert after.population_signature != before.population_signature
    assert len(after.entries) == count_before - 1, (
        "non-vacuity: the delete must have left the population")


def test_a_sequence_gap_forces_cold_reconstruction(env):
    """The gap predicate `changes[0][0] > last_seq + 1` was untested.

    A gap means the change log no longer explains how the population got from
    the memo's sequence to the store's, so an incremental delta would apply an
    incomplete set of paths. The only safe answer is a cold rebuild.
    """
    _ns, cache, _stats, _module = env
    snapshot.reset_codex_accounting_cache_state()
    first = _accounting(cache)
    assert first.cold is True
    assert _accounting(cache).cold is False, (
        "non-vacuity: a clean second round must be warm, or `cold` below "
        "proves nothing")

    # Advance the head past the log, which is exactly a missing sequence.
    head = int(cache.execute(
        "SELECT value FROM cache_meta "
        "WHERE key='codex_accounting_mutation_seq'").fetchone()[0])
    cache.execute(
        "UPDATE cache_meta SET value=? "
        "WHERE key='codex_accounting_mutation_seq'", (str(head + 5),))
    cache.commit()

    assert _accounting(cache).cold is True, (
        "a sequence gap must force cold construction rather than applying a "
        "delta the change log cannot account for")


# ── the project caches reuse by signature, not by scanning ────────────────

def test_an_absent_signature_never_serves_a_hit(env):
    """No signature is "cannot establish identity", and that is a cold read."""
    _ns, cache, stats, module = env
    context = _context(module, cache, stats)
    module.build_codex_source_state(context, data_version="one")
    rows = module._CODEX_VISIBLE_POPULATION_CACHE.get("rows_by_id") or {}
    population = _CountingTuple(
        sorted(rows.values(), key=module._codex_population_order_key))
    signature = module._codex_project_population_signature()
    module._cached_project_labeled_entries(
        population, ("account", "probe"), population_signature=signature)
    _CountingTuple.scans = 0
    module._cached_project_labeled_entries(
        population, ("account", "probe"), population_signature=None)
    assert _CountingTuple.scans > 0, (
        "without a signature the cache must prove its hit the old way")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
