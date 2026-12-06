"""The pure ledger kernel: expansion, the loading unit, the composable signature.

Public issue omrikais/cctally#5, Task 7. Spec:
``docs/superpowers/specs/2026-07-31-codex-hook-incremental-quota-reconcile-design.md``
§1-§2.

Everything asserted here is a pure function of its inputs, which is the point:
the interpretation rules have exactly one implementation (the Python read path)
and this module is the small, testable bridge between the RAW coordinates a
SQLite trigger can record and the INTERPRETED identity the read path produces.
"""
from __future__ import annotations

import datetime as dt
import gc
import hashlib
import importlib
import json
import random
import tracemalloc

import pytest

import _fixture_builders
import _lib_jsonl
import _lib_quota_ledger as kernel
from conftest import load_script, redirect_paths
from helpers.quota_projection_dump import canonical_projection_dump


ROOT = "root-kernel"
SLOT = "primary"
RESET = "2026-07-31T15:00:00Z"
MOVED = "2026-08-01T15:00:00Z"
SPARK = "gpt-5.3-codex-spark"

WEEK_KEY = _lib_jsonl._codex_logical_limit_key(ROOT, "codex", SLOT, 10080)
JITTERED_KEY = _lib_jsonl._codex_logical_limit_key(ROOT, "codex", SLOT, 10081)
FIVE_HOUR_KEY = _lib_jsonl._codex_logical_limit_key(ROOT, "codex", SLOT, 300)
SPARK_KEY = _lib_jsonl._codex_logical_limit_key(
    ROOT, "codex", SLOT, 10080, SPARK)


def _row(op, *, old=None, new=None):
    """One ledger row in the shape ``SELECT *`` returns."""
    row = {"op": op}
    for prefix, side in (("old_", old), ("new_", new)):
        root, limit_key, slot, minutes, reset, anchor = (
            side if side is not None else (None,) * 6)
        row.update({
            prefix + "source_root_key": root,
            prefix + "logical_limit_key": limit_key,
            prefix + "observed_slot": slot,
            prefix + "window_minutes": minutes,
            prefix + "resets_at_utc": reset,
            prefix + "canonical_resets_at_utc": anchor,
        })
    return row


def _side(reset=RESET, anchor=None, *, key=FIVE_HOUR_KEY, minutes=300,
          root=ROOT, slot=SLOT):
    return (root, key, slot, minutes, reset, anchor)


# ── expansion ──────────────────────────────────────────────────────────────

def test_an_insert_contributes_only_its_new_side():
    groups = kernel.expand_dirty_groups([_row("insert", new=_side())])
    assert groups == frozenset({(ROOT, FIVE_HOUR_KEY, SLOT, 300, RESET)})


def test_a_delete_contributes_only_its_old_side():
    groups = kernel.expand_dirty_groups([_row("delete", old=_side())])
    assert groups == frozenset({(ROOT, FIVE_HOUR_KEY, SLOT, 300, RESET)})


def test_an_update_that_moves_a_row_dirties_both_groups():
    """The re-materialize/sweep pair.

    Without the OLD side, the vacated group keeps a block built from members it
    no longer has — and nothing would ever sweep it, because the pass only
    looks at groups it was told about.
    """
    groups = kernel.expand_dirty_groups([
        _row("update", old=_side(RESET), new=_side(MOVED)),
    ])
    assert groups == frozenset({
        (ROOT, FIVE_HOUR_KEY, SLOT, 300, RESET),
        (ROOT, FIVE_HOUR_KEY, SLOT, 300, MOVED),
    })


def test_an_update_that_moves_nothing_yields_one_group():
    groups = kernel.expand_dirty_groups([
        _row("update", old=_side(RESET), new=_side(RESET)),
    ])
    assert len(groups) == 1


def test_the_anchor_wins_over_the_raw_reset():
    """Every read path resolves the reset as
    ``COALESCE(canonical_resets_at_utc, resets_at_utc)``, so the group
    coordinate has to as well or a jittered row lands in its own group."""
    groups = kernel.expand_dirty_groups([
        _row("insert", new=_side("2026-07-31T15:00:07Z", anchor=RESET)),
    ])
    assert groups == frozenset({(ROOT, FIVE_HOUR_KEY, SLOT, 300, RESET)})


def test_a_null_anchor_falls_back_to_the_raw_reset():
    groups = kernel.expand_dirty_groups([
        _row("insert", new=_side(RESET, anchor=None)),
    ])
    assert groups == frozenset({(ROOT, FIVE_HOUR_KEY, SLOT, 300, RESET)})


@pytest.mark.parametrize("index", [0, 1, 2, 4])
def test_a_side_missing_a_coordinate_contributes_nothing(index):
    """The loader's required-text guard would drop such a row anyway, so there
    is no window for the projector to expand."""
    side = list(_side())
    side[index] = None
    groups = kernel.expand_dirty_groups([_row("insert", new=tuple(side))])
    assert groups == frozenset()


def test_rows_are_deduplicated():
    rows = [_row("insert", new=_side()) for _ in range(5)]
    assert len(kernel.expand_dirty_groups(rows)) == 1


def test_no_rows_means_no_dirty_groups():
    assert kernel.expand_dirty_groups([]) == frozenset()


# ── the snap closure ───────────────────────────────────────────────────────

def test_the_closure_reaches_the_jittered_spelling_of_a_weekly_window():
    """10081 is the provider's real weekly jitter, and it lives in BOTH the
    limit key and a column. Two raw groups therefore interpret into one window,
    and loading only one of them hands the fold a PARTIAL population — a wrong
    block, not a stale one."""
    widened = kernel.snap_equivalent_raw_groups([
        (ROOT, WEEK_KEY, SLOT, 10080, RESET),
    ])
    assert (ROOT, JITTERED_KEY, SLOT, 10081, RESET) in widened
    assert (ROOT, WEEK_KEY, SLOT, 10080, RESET) in widened


def test_the_closure_is_symmetric_from_the_jittered_side():
    from_native = kernel.snap_equivalent_raw_groups([
        (ROOT, WEEK_KEY, SLOT, 10080, RESET)])
    from_jitter = kernel.snap_equivalent_raw_groups([
        (ROOT, JITTERED_KEY, SLOT, 10081, RESET)])
    assert from_native == from_jitter


def test_a_non_snappable_group_closes_to_exactly_itself():
    group = (ROOT, "hand-written-key", SLOT, 4242, RESET)
    assert kernel.snap_equivalent_raw_groups([group]) == frozenset({group})


def test_the_closure_never_crosses_a_real_window_boundary():
    """300 and 10080 are different windows, not jitter of each other."""
    widened = kernel.snap_equivalent_raw_groups([
        (ROOT, FIVE_HOUR_KEY, SLOT, 300, RESET)])
    assert all(minutes in (299, 300, 301) for _, _, _, minutes, _ in widened)


# ── the loading unit ───────────────────────────────────────────────────────

def test_a_raw_group_and_its_interpreted_identity_agree_on_the_unit():
    """The bridge property the reverse map depends on.

    A ledger entry names the unit from RAW coordinates; a block stamps the same
    unit from the INTERPRETED identity it was materialized under. If those ever
    disagree, the sweep looks for a key nothing wrote and a stale block survives.
    """
    from_raw = kernel.loading_unit_from_raw(
        (ROOT, JITTERED_KEY, SLOT, 10081, RESET))
    from_identity = kernel.loading_unit_from_identity(
        source_root_key=ROOT,
        # what the read path produces for that row: snapped key, snapped length
        logical_limit_key=_lib_jsonl.snap_window_minutes(JITTERED_KEY),
        observed_slot=SLOT,
        window_minutes=10080,
        canonical_reset_iso=RESET,
    )
    assert from_raw == from_identity


def test_a_model_scoped_identity_maps_back_to_its_raw_unit():
    """A Spark row is stored under the ORDINARY limit key and only acquires its
    pool at read time, so its block must still stamp the unit the ledger will
    name."""
    from_raw = kernel.loading_unit_from_raw(
        (ROOT, WEEK_KEY, SLOT, 10080, RESET))
    from_identity = kernel.loading_unit_from_identity(
        source_root_key=ROOT, logical_limit_key=SPARK_KEY,
        observed_slot=SLOT, window_minutes=10080, canonical_reset_iso=RESET,
    )
    assert from_raw == from_identity


@pytest.mark.parametrize(
    ("stored_pool", "key_minutes", "column_minutes", "reset", "observed_model"),
    [
        (None, 10080, 10080, RESET, "gpt-5"),
        (None, 10079, 10080, "2026-07-31T15:00:00+00:00", SPARK),
        (SPARK, 10080, 10080, RESET, SPARK),
        (SPARK, 10079, 10080, RESET, SPARK),
        (SPARK, 10080, 10079, "2026-07-31T15:00:00+00:00", SPARK),
        (SPARK, 10079, 10079, "2026-07-31T17:00:00+02:00", SPARK),
    ],
    ids=["ordinary", "ordinary_key79_spark_model", "pool", "pool_key79",
         "pool_col79_offset", "pool_both79_zone"],
)
def test_raw_and_interpreted_units_agree_across_pool_and_snap_spellings(
    stored_pool, key_minutes, column_minutes, reset, observed_model,
):
    """Detects #1071's unit disagreement: a row STORED under the ``modelPool``
    key named a different loading unit from raw coordinates than the block it
    produced stamps, so a scoped pass loaded one pool, re-projected the unit
    over it and orphaned the sibling pool's block.

    Every stored spelling of one weekly window — with or without the pool
    member, either minute spelling in the key and in the column, either reset
    spelling — must name the unit its interpreted identity names.
    """
    stored_key = _lib_jsonl._codex_logical_limit_key(
        ROOT, "codex", SLOT, key_minutes, stored_pool)
    from_raw = kernel.loading_unit_from_raw(
        (ROOT, stored_key, SLOT, column_minutes, reset))
    # What the read path produces for that row: the key snapped, and the pool
    # member present whenever the stored key or the observed model carries it.
    interpreted_pool = (
        SPARK if stored_pool is not None or observed_model == SPARK else None)
    from_identity = kernel.loading_unit_from_identity(
        source_root_key=ROOT,
        logical_limit_key=_lib_jsonl._codex_logical_limit_key(
            ROOT, "codex", SLOT, 10080, interpreted_pool),
        observed_slot=SLOT,
        window_minutes=10080,
        canonical_reset_iso=RESET,
    )
    assert from_raw == from_identity


def test_stripping_the_pool_preserves_every_other_member():
    stripped = kernel.strip_model_pool(SPARK_KEY)
    assert json.loads(stripped) == json.loads(WEEK_KEY)
    assert "modelPool" not in stripped


def test_stripping_is_a_no_op_on_an_ordinary_key():
    assert kernel.strip_model_pool(WEEK_KEY) == WEEK_KEY


def test_stripping_fails_open_on_an_unparseable_key():
    assert kernel.strip_model_pool("not-json") == "not-json"


@pytest.mark.parametrize("spelling", [
    "2026-07-31T15:00:00Z",
    "2026-07-31T15:00:00+00:00",
    "2026-07-31T17:00:00+02:00",
])
def test_every_spelling_of_one_instant_yields_one_unit(spelling):
    """The unit key is TEXT compared with ``=``, so it has no ``unixepoch``
    escape.

    The cache retains whichever spelling the writer used: the ingest path writes
    ``Z``, the anchor resolver writes ``+00:00``. A ledger entry naming one and a
    block stamping the other would be two different units, the scoped sweep
    would look for a key nothing wrote, and a vanished window's block would
    survive — observed exactly once, before this was normalized.
    """
    canonical = kernel.physical_group_key_text(kernel.loading_unit_from_raw(
        (ROOT, FIVE_HOUR_KEY, SLOT, 300, RESET)))
    assert kernel.physical_group_key_text(kernel.loading_unit_from_raw(
        (ROOT, FIVE_HOUR_KEY, SLOT, 300, spelling))) == canonical


def test_an_unparseable_reset_still_compares_equal_to_itself():
    unit = kernel.loading_unit_from_raw((ROOT, FIVE_HOUR_KEY, SLOT, 300, "junk"))
    assert unit == kernel.loading_unit_from_raw(
        (ROOT, FIVE_HOUR_KEY, SLOT, 300, "junk"))


def test_the_serialized_key_separates_its_members_unambiguously():
    a = kernel.physical_group_key_text((ROOT, "a", "b", 1, "c"))
    b = kernel.physical_group_key_text((ROOT, "a\x1fb", "", 1, "c"))
    assert a != b


# ── the composable signature ───────────────────────────────────────────────

def _tuples(*percents):
    return [
        (ROOT, WEEK_KEY, f"2026-07-31T1{i}:00:00+00:00", "/p.jsonl", i, p, RESET)
        for i, p in enumerate(percents)
    ]


def test_a_group_digest_is_order_independent():
    forward = kernel.group_digest(_tuples(1.0, 2.0, 3.0))
    backward = kernel.group_digest(reversed(_tuples(1.0, 2.0, 3.0)))
    assert forward == backward


def test_a_group_digest_changes_when_any_observation_changes():
    assert kernel.group_digest(_tuples(1.0, 2.0)) != kernel.group_digest(
        _tuples(1.0, 2.5))


def test_the_root_signature_is_order_independent():
    pairs = [("g1", "d1"), ("g2", "d2"), ("g3", "d3")]
    assert kernel.compose_root_signature(pairs) == (
        kernel.compose_root_signature(reversed(pairs)))


def test_the_root_signature_changes_when_one_group_changes():
    """The whole point of the composition: a bounded pass recomputes ONE
    group's digest and the root value still moves."""
    before = kernel.compose_root_signature([("g1", "d1"), ("g2", "d2")])
    after = kernel.compose_root_signature([("g1", "d1"), ("g2", "CHANGED")])
    assert before != after


def test_the_root_signature_changes_when_a_group_disappears():
    """A swept-to-nothing group must not leave the root's value unchanged."""
    before = kernel.compose_root_signature([("g1", "d1"), ("g2", "d2")])
    after = kernel.compose_root_signature([("g1", "d1")])
    assert before != after


def test_a_duplicated_pair_does_not_change_the_root_signature():
    """One loading unit can hold several interpreted identities, so several
    blocks carry the SAME (key, digest). The composition has to collapse
    them or an account-scoped variant would move the root's value."""
    once = kernel.compose_root_signature([("g1", "d1")])
    twice = kernel.compose_root_signature([("g1", "d1"), ("g1", "d1")])
    assert once == twice


def test_an_empty_root_has_a_stable_signature():
    assert kernel.compose_root_signature([]) == kernel.compose_root_signature(())


# ── what the digest is taken OVER ──────────────────────────────────────────

def test_the_per_observation_signature_tuple_keeps_its_shape():
    """A silent narrowing of ``_signature_tuple`` fails nothing on its own.

    The digest, the root signature and the certificate all stay internally
    consistent whatever the tuple contains — they would simply stop noticing
    whichever field was dropped. Losing ``used_percent``, for instance, would
    leave every re-observation of a window certifying as unchanged, and the
    reconcile would short-circuit past real drift with a green suite. Pin the
    members so a narrowing has to be deliberate.
    """
    import datetime as dt

    import _cctally_quota as quota
    import _lib_quota

    captured = dt.datetime(2026, 7, 31, 14, 0, tzinfo=dt.timezone.utc)
    resets = dt.datetime(2026, 7, 31, 15, 0, tzinfo=dt.timezone.utc)
    identity = _lib_quota.QuotaWindowIdentity(
        source="codex", source_root_key=ROOT, logical_limit_key=FIVE_HOUR_KEY,
        observed_slot=SLOT, window_minutes=300,
    )
    observation = _lib_quota.QuotaObservation(
        identity=identity, captured_at=captured, used_percent=42.5,
        resets_at=resets, source_path="/codex/root/rollout.jsonl",
        line_offset=17,
    )

    assert quota._signature_tuple(observation) == (
        ROOT, FIVE_HOUR_KEY, "2026-07-31T14:00:00+00:00",
        "/codex/root/rollout.jsonl", 17, 42.5, "2026-07-31T15:00:00+00:00",
    )


if __name__ == "__main__":  # pragma: no cover - convenience
    raise SystemExit(pytest.main([__file__, "-v"]))


# ── through the scope and the sweep (#1071) ───────────────────────────────

UTC = dt.timezone.utc
STORE_ROOT = "root-kernel-store"
STORE_PATH = f"/codex/{STORE_ROOT}/rollout.jsonl"
STORE_BASE = dt.datetime(2026, 7, 1, 0, 0, tzinfo=UTC)


def _store_key(minutes, model=None):
    return _lib_jsonl._codex_logical_limit_key(
        STORE_ROOT, "codex", SLOT, minutes, model)


def _iso(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def store(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    quota = importlib.import_module("_cctally_quota")
    conn = ns["open_cache_db"]()
    _fixture_builders.seed_codex_source_root(
        conn, source_root_key=STORE_ROOT,
        canonical_root_path=f"/codex/{STORE_ROOT}")
    conn.commit()
    try:
        yield ns, quota, conn
    finally:
        conn.close()


def _seed_store_row(conn, *, offset, reset, minutes=300, model=None,
                    percent=5.0):
    _fixture_builders.seed_codex_quota_snapshot(
        conn, source_root_key=STORE_ROOT, source_path=STORE_PATH,
        line_offset=offset,
        captured_at_utc=_iso(reset - dt.timedelta(minutes=minutes // 2)),
        observed_slot=SLOT, logical_limit_key=_store_key(minutes, model),
        window_minutes=minutes, used_percent=percent, resets_at_utc=_iso(reset),
        observed_model=model or "gpt-5",
    )


def test_two_spellings_of_one_unit_count_once_against_the_ceiling(store):
    """Detects a spurious whole-history hand-off: one weekly window stored
    under both its ordinary and its ``modelPool`` key is ONE unit, so a burst
    exactly at the incremental ceiling must stay scoped rather than count that
    unit twice and fall back to a full pass."""
    ns, quota, conn = store
    ceiling = quota._MAX_INCREMENTAL_UNITS
    for index in range(ceiling - 1):
        _seed_store_row(
            conn, offset=index,
            reset=STORE_BASE + dt.timedelta(hours=5 * (index + 1)))
    week_reset = STORE_BASE + dt.timedelta(days=60)
    _seed_store_row(conn, offset=ceiling, reset=week_reset, minutes=10080)
    _seed_store_row(conn, offset=ceiling + 1, reset=week_reset, minutes=10080,
                    model=SPARK)
    conn.commit()
    high = quota._ledger_max_seq(conn)
    scope, target = quota._resolve_pass_scope(
        conn, force_full=False,
        ledger_state={
            "interpretation_version": quota._CODEX_QUOTA_INTERPRETATION_VERSION,
            "watermark": 0,
        },
        ledger_high=high, watermark=0, active_roots={STORE_ROOT},
        stale_reverse_map=False,
    )
    assert scope is not None, (
        f"{ceiling} distinct units were counted past the ceiling of {ceiling}: "
        f"the two stored spellings of one weekly window counted twice")
    assert len(scope["units"]) == ceiling
    assert target == high


def test_an_update_moving_rows_between_units_keeps_both_units_owed(store):
    """Detects a stranded block: an UPDATE that moves a ``modelPool``-keyed row
    from one weekly window to another must leave BOTH units in the scope and
    sweep the vacated one, exactly as ``force_full`` does."""
    ns, quota, conn = store
    old_reset = STORE_BASE + dt.timedelta(days=7)
    new_reset = STORE_BASE + dt.timedelta(days=14)
    _seed_store_row(conn, offset=0, reset=old_reset, minutes=10080,
                    model=SPARK, percent=10.0)
    _seed_store_row(conn, offset=1, reset=new_reset, minutes=10080,
                    model=SPARK, percent=20.0)
    _fixture_builders.bump_codex_physical_mutation_seq(conn)
    conn.commit()
    now = STORE_BASE + dt.timedelta(days=13)
    quota.reconcile_codex_quota_projection(now=now)  # prime, whole history

    conn.execute(
        "UPDATE quota_window_snapshots SET resets_at_utc=?, "
        "       canonical_resets_at_utc=? "
        " WHERE source_path=? AND line_offset=0",
        (_iso(new_reset), _iso(new_reset), STORE_PATH))
    _fixture_builders.bump_codex_physical_mutation_seq(conn)
    conn.commit()

    scopes = []
    original = quota._resolve_pass_scope

    def recording(*args, **kwargs):
        result = original(*args, **kwargs)
        scopes.append(result[0])
        return result

    quota._resolve_pass_scope = recording
    try:
        quota.reconcile_codex_quota_projection(now=now)  # the scoped pass
    finally:
        quota._resolve_pass_scope = original
    assert scopes and scopes[0] is not None, "the pass was not scoped"
    expected_units = {
        kernel.physical_group_key_text(kernel.loading_unit_from_raw(
            (STORE_ROOT, _store_key(10080, SPARK), SLOT, 10080, _iso(reset))))
        for reset in (old_reset, new_reset)
    }
    assert expected_units <= set(scopes[0]["units"]), scopes[0]["units"]

    stats = ns["open_db"]()
    try:
        scoped = canonical_projection_dump(stats)
    finally:
        stats.close()
    quota.reconcile_codex_quota_projection(now=now, force_full=True)
    stats = ns["open_db"]()
    try:
        oracle = canonical_projection_dump(stats)
        vacated = [tuple(row) for row in stats.execute(
            "SELECT orphaned_at IS NOT NULL FROM quota_window_blocks "
            " WHERE source='codex' AND unixepoch(resets_at_utc)=unixepoch(?)",
            (_iso(old_reset),))]
    finally:
        stats.close()
    assert vacated == [(1,)], "oracle premise: the vacated window is orphaned"
    assert scoped == oracle


# ── the digest's memory is one unit's, not the population's (#862/#788) ────

# BASE 5b9de471516ae94b5d0bde19e9fd856c8c0cf12d's `group_digest`
# (`bin/_lib_quota_ledger.py`) and `_group_digests` (`bin/_cctally_quota.py`),
# copied verbatim as the byte-identity oracle. Only their cross-module
# references are rebound: `_ledger.group_digest` to `_base_group_digest`, and
# `_observation_unit_text` / `_signature_tuple` to the live (unchanged) helpers.
def _base_group_digest(tuples):
    encoded = json.dumps(
        sorted([list(item) for item in tuples]),
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _base_group_digests(observations):
    import _cctally_quota as quota

    by_unit = {}
    for observation in observations:
        by_unit.setdefault(quota._observation_unit_text(observation), []).append(
            quota._signature_tuple(observation))
    return {
        unit: _base_group_digest(tuples) for unit, tuples in by_unit.items()
    }


# Strings the JSON encoder must escape or pass through raw (ensure_ascii=False).
_DIGEST_PATHS = (
    "/codex/root/rollout.jsonl",
    "/codex/רוט/rollout-ü-日本.jsonl",
    '/codex/q"uote\\back/slash.jsonl',
    "/codex/ctl\n\t\x1f\x7f/line sep\U0001f600.jsonl",
)
_DIGEST_PERCENTS = (0.0, -0.0, 42.5, 1e-7, 100, 33.333333333333336, 7)
_PLUS_0530 = dt.timezone(dt.timedelta(hours=5, minutes=30))


def _digest_population(units, per_unit, *, seed=None, varied=True):
    """``units`` loading units of ``per_unit`` observations each.

    ``varied`` mixes the escaped and non-ASCII paths, int/float/-0.0 percents,
    a non-UTC capture zone and a beyond-64-bit offset; ``seed`` interleaves the
    units so grouping and first-seen order are exercised.
    """
    import _lib_quota

    base = dt.datetime(2026, 7, 1, tzinfo=UTC)
    population = []
    for unit in range(units):
        weekly = unit % 2 == 1
        identity = _lib_quota.QuotaWindowIdentity(
            source="codex", source_root_key=ROOT,
            logical_limit_key=WEEK_KEY if weekly else FIVE_HOUR_KEY,
            observed_slot=SLOT, window_minutes=10080 if weekly else 300,
        )
        resets = base + dt.timedelta(hours=5 * (unit + 1))
        for index in range(per_unit):
            captured = resets - dt.timedelta(
                seconds=index + 1, microseconds=index % 997)
            if varied and index % 5 == 0:
                captured = captured.astimezone(_PLUS_0530)
            population.append(_lib_quota.QuotaObservation(
                identity=identity, captured_at=captured,
                used_percent=(
                    _DIGEST_PERCENTS[index % len(_DIGEST_PERCENTS)]
                    if varied else 12.5),
                resets_at=resets,
                source_path=(
                    _DIGEST_PATHS[index % len(_DIGEST_PATHS)]
                    if varied else _DIGEST_PATHS[0]),
                line_offset=(2 ** 70 + index) if varied and index % 7 == 3
                else index,
            ))
    if seed is not None:
        random.Random(seed).shuffle(population)
    return population


def _raw_tuples(count):
    return [
        (ROOT, WEEK_KEY, f"2026-07-31T{i % 24:02d}:{i % 60:02d}:00+00:00",
         _DIGEST_PATHS[i % len(_DIGEST_PATHS)], (count - i) % 13, float(i % 3),
         RESET)
        for i in range(count)
    ]


@pytest.mark.parametrize("make", [
    pytest.param(lambda: [], id="empty"),
    pytest.param(lambda: _raw_tuples(1), id="one"),
    pytest.param(lambda: _raw_tuples(2) * 3, id="duplicates"),
    pytest.param(lambda: reversed(_raw_tuples(5)), id="reversed-iterator"),
    pytest.param(lambda: (t for t in _raw_tuples(5)), id="generator"),
    pytest.param(lambda: [list(t) for t in _raw_tuples(4)], id="list-items"),
    pytest.param(
        lambda: [list(t) if i % 2 else t for i, t in enumerate(_raw_tuples(6))],
        id="mixed-list-and-tuple-items"),
    pytest.param(
        lambda: [(ROOT, "k", "a", "/p", 1, value, RESET) for value in (
            float("nan"), float("inf"), -float("inf"), -0.0, 2 ** 80, True)],
        id="non-finite-and-odd-scalars"),
    pytest.param(lambda: _raw_tuples(511), id="511"),
    pytest.param(lambda: _raw_tuples(512), id="512"),
    pytest.param(lambda: _raw_tuples(513), id="513"),
    pytest.param(lambda: _raw_tuples(1025), id="1025"),
])
def test_a_group_digest_is_byte_identical_to_the_base_encoding(make):
    """Preservation control. Detects a streamed encoding that hashes different
    bytes from ``json.dumps(sorted(lists))``: every stored
    ``physical_group_digest`` would stop matching a freshly computed one, the
    certificate would never short-circuit and every root would re-project."""
    assert kernel.group_digest(make()) == _base_group_digest(make())


def test_group_digests_are_byte_identical_to_the_base_per_unit():
    """Preservation control. Detects a per-unit rewrite that changes any
    unit's digest, drops or merges a unit, or reorders the returned mapping:
    stored block digests and root signatures would diverge from the ones a
    whole-history pass composes."""
    import _cctally_quota as quota

    population = _digest_population(12, 40, seed=862) + _digest_population(
        1, 1500, seed=788)
    got = quota._group_digests(population)
    expected = _base_group_digests(population)
    assert list(got.items()) == list(expected.items())
    assert len(got) == 12  # the large unit shares the first unit's key
    assert quota._group_digests(iter(population)) == expected


def _traced_peak(fn):
    gc.collect()
    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before, _ = tracemalloc.get_traced_memory()
        fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if started:
            tracemalloc.stop()
    return peak - before


def test_group_digests_memory_is_one_units_not_the_populations():
    """Detects a verify that holds every unit's tuples at once.

    `_codex-quota-verify` digests 372k observations in 632 units at full size;
    building the whole population's signature tuples and ISO strings before
    digesting any (plus the largest unit's whole JSON string) took the worker
    to 424 MB and the dashboard's process tree over R6's 1.5 GiB gate.

    Factor 8: after the change the only population-scaled allocation is the
    grouping's one 8-byte reference per observation, against roughly 300-400
    bytes per observation of one unit's tuples, strings and encoding batch,
    so 100 units cost about 1 + 100 * 8 / 350 = 3.3 single-unit peaks. A
    whole-population structure costs about 100 of them.
    """
    import _cctally_quota as quota

    units, per_unit = 100, 1000
    population = _digest_population(units, per_unit, varied=False)
    largest = population[:per_unit]  # every unit has `per_unit` observations
    single = _traced_peak(lambda: quota._group_digests(largest))
    full = _traced_peak(lambda: quota._group_digests(population))
    assert full <= 8 * single, (
        f"traced peak over {units} units was {full} B, "
        f"{full / single:.1f}x one unit's {single} B")
