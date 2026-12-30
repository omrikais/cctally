"""The R-DEDUP1..5 corpus contract and the strict-mode validator (#529 S4 F12).

Before this module existed, ``bin/cctally-reconcile-test``'s ``dedup_invariants``
block read the maintainer's real ``~/.local/share/cctally`` and every JSONL under
``~/.claude/projects``, and every one of the five invariants carried a skip arm
that still let the block print ``OK``. Two runs of the identical tree on the two
LAN runners on 2026-08-11 disagreed about which invariants ran and both reported
the same ``passed: 76``.

The corpus this module builds is therefore INPUT-ONLY. ``bin/_fixture_builders``
offers ``create_cache_db`` / ``create_stats_db`` plus direct row seeders, and a
corpus written that way would compare a seeded value against a recomputation over
seeded values: all five invariants would execute, all five would pass, all five
mutation tests would still fail exactly the right invariant, and no production
dedup, writer or migration code would have run. So the builder writes raw JSONL
and deliberately WRONG stats rows, and the real ingest plus migrations 008/009/010
produce every value an invariant reads.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILDER = REPO_ROOT / "bin" / "build-dedup-fixtures.py"
BIN = REPO_ROOT / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import _lib_dedup_invariants as dedup  # noqa: E402

AS_OF = "2026-04-27T12:00:00Z"


def _build_corpus(out: Path) -> None:
    """Run the builder into ``out``, failing loudly with its stderr."""
    proc = subprocess.run(
        [sys.executable, str(BUILDER), "--out", str(out)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert proc.returncode == 0, (
        f"build-dedup-fixtures.py failed ({proc.returncode}):\n"
        f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
    )


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    out = tmp_path_factory.mktemp("dedup-corpus") / "corpus"
    _build_corpus(out)
    return out


# --------------------------------------------------------------------------
# Task 12 — the shared validator in strict mode
# --------------------------------------------------------------------------


@pytest.fixture
def scratch_corpus(corpus, tmp_path):
    """A writable copy of the module-scoped corpus, for the negative cases and
    the mutation matrix. The corpus itself is never mutated in place."""
    dest = tmp_path / "corpus"
    shutil.copytree(corpus, dest,
                    ignore=shutil.ignore_patterns("*.db-shm", "*.db-wal"))
    return dest


def _stats(root):
    return sqlite3.connect(root / ".local/share/cctally/stats.db")


def _cache(root):
    return sqlite3.connect(root / ".local/share/cctally/cache.db")


def test_strict_mode_fails_on_a_missing_database(scratch_corpus):
    (scratch_corpus / ".local/share/cctally/stats.db").unlink()
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    assert result.skips == [], f"strict mode skipped instead of failing: {result.skips}"
    assert any("stats.db" in f for f in result.failures), result.failures
    assert result.executed() < set(dedup.INVARIANT_NAMES)

    # The paired live-mode arm is what makes the assertion above about STRICT
    # rather than about the condition. Without it the test would pass against a
    # validator that failed in both modes, and the two-mode split would be
    # untested.
    live = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert live.failures == [], live.failures
    assert any("stats.db" in s for s in live.skips), live.skips


def test_strict_mode_fails_on_an_unopenable_database(scratch_corpus):
    """A `mode=ro` connect against a directory raises the same
    `OperationalError` a concurrent writer produces, which live mode treats as
    a skip and strict mode must not."""
    path = scratch_corpus / ".local/share/cctally/cache.db"
    path.unlink()
    path.mkdir()
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    assert result.skips == [], f"strict mode skipped instead of failing: {result.skips}"
    assert result.failures, "an unopenable cache.db produced no failure"

    live = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert live.failures == [], live.failures
    assert live.skips, "live mode neither failed nor skipped"


def test_strict_mode_fails_when_an_invariant_has_no_eligible_row(scratch_corpus):
    conn = _stats(scratch_corpus)
    try:
        conn.execute("DELETE FROM percent_milestones")
        conn.commit()
    finally:
        conn.close()
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    assert result.skips == [], result.skips
    assert any("R-DEDUP5" in f for f in result.failures), result.failures
    assert result.checked["R-DEDUP5"] == 0

    live = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert live.failures == [], live.failures
    assert any("R-DEDUP5" in s for s in live.skips), live.skips


def test_live_replay_fidelity_rejects_a_self_consistent_reprice(scratch_corpus):
    """A durable fact and today's cache can be changed to agree with each
    other while both disagree with the selected journal event.

    The old stored-versus-live check accepts this shape.  Replay fidelity must
    reject it: changing current pricing inputs cannot rewrite a retained fact.
    """
    cache = _cache(scratch_corpus)
    try:
        changed = cache.execute(
            "UPDATE session_entries SET cost_usd_raw = 123.0 "
            "WHERE msg_id = 'msg_a1'").rowcount
        cache.commit()
    finally:
        cache.close()
    assert changed == 1

    stats = _stats(scratch_corpus)
    cache = _cache(scratch_corpus)
    try:
        rows = stats.execute(
            "SELECT id, range_start_iso, range_end_iso "
            "FROM weekly_cost_snapshots "
            "WHERE mode='auto' AND project IS NULL").fetchall()
        assert rows
        ctx = dedup._Context(scratch_corpus, AS_OF, strict=False)
        for rowid, start, end in rows:
            recomputed, _ = ctx.recompute(
                cache, dedup._utc(start), dedup._utc(end))
            stats.execute(
                "UPDATE weekly_cost_snapshots SET cost_usd=? WHERE id=?",
                (recomputed, rowid),
            )
        stats.commit()
    finally:
        stats.close()
        cache.close()

    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert any(f.startswith("R-DEDUP2") for f in result.failures), (
        f"R-DEDUP2 accepted a materialized value that disagrees with its "
        f"selected journal event: {result.failures}")


def test_live_replay_fidelity_fails_closed_on_missing_selector_row(
    scratch_corpus,
):
    stats = _stats(scratch_corpus)
    try:
        journal_id = stats.execute(
            "SELECT journal_id FROM weekly_cost_snapshots "
            "WHERE mode='auto' AND project IS NULL LIMIT 1"
        ).fetchone()[0]
        removed = stats.execute(
            "DELETE FROM journal_effective_events WHERE event_id=?",
            (journal_id,),
        ).rowcount
        stats.commit()
    finally:
        stats.close()
    assert removed == 1

    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert any(
        f.startswith("R-DEDUP2") and "selected retained event" in f
        for f in result.failures
    ), result.failures


def test_live_r_dedup5_uses_the_reset_segment_journal_fact(scratch_corpus):
    """A post-reset milestone is a retained segment fact, not a recomputation
    from the week's original lower bound.

    Give an existing milestone a nonzero reset identity and a segment-local
    durable cost.  The selected event is authoritative even though a live
    week-start recomputation intentionally returns a different number.
    """
    stats = _stats(scratch_corpus)
    try:
        row = stats.execute(
            "SELECT id, journal_id FROM percent_milestones "
            "WHERE percent_threshold=20").fetchone()
        assert row is not None
        milestone_id, _old_journal_id = row

        reset_journal_id = "test:week-reset:segment"
        cur = stats.execute(
            "INSERT INTO week_reset_events "
            "(detected_at_utc,old_week_end_at,new_week_end_at,"
            " effective_reset_at_utc,account_key,journal_id) "
            "VALUES (?,?,?,?,?,?)",
            ("2026-04-22T11:00:00Z", "2026-04-27T00:00:00Z",
             "2026-05-04T00:00:00Z", "2026-04-22T11:00:00Z",
             "unattributed", reset_journal_id),
        )
        reset_id = cur.lastrowid
        new_journal_id = "test:percent-milestone:segment"
        segment_cost = 0.123456789
        stats.execute(
            "UPDATE percent_milestones "
            "SET reset_event_id=?, cumulative_cost_usd=?, journal_id=? "
            "WHERE id=?",
            (reset_id, segment_cost, new_journal_id, milestone_id),
        )

        event = {
            "v": 1,
            "t": "evt",
            "id": new_journal_id,
            "rev": 0,
            "at": "2026-04-22T12:00:00Z",
            "payload": {
                "kind": "percent_milestone",
                "cumulative_cost_usd": segment_cost,
                "reset_event_ref": reset_journal_id,
            },
        }
        stats.execute(
            "INSERT INTO journal_effective_events "
            "(event_id,rev,status,content_hash,event_json) "
            "VALUES (?,0,'active','test-segment',?)",
            (new_journal_id, json.dumps(event, sort_keys=True)),
        )
        stats.commit()
    finally:
        stats.close()

    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert not any(f.startswith("R-DEDUP5") for f in result.failures), (
        f"R-DEDUP5 recomputed across the reset boundary instead of checking "
        f"the selected segment fact: {result.failures}")
    assert result.checked["R-DEDUP5"] > 0


def test_live_r_dedup5_rejects_the_wrong_reset_segment_ref(scratch_corpus):
    stats = _stats(scratch_corpus)
    try:
        row = stats.execute(
            "SELECT journal_id, captured_at_utc, cumulative_cost_usd "
            "FROM percent_milestones WHERE percent_threshold=20"
        ).fetchone()
        assert row is not None
        journal_id, captured_at, cost = row
        event = {
            "v": 1,
            "t": "evt",
            "id": journal_id,
            "rev": 0,
            "at": captured_at,
            "payload": {
                "kind": "percent_milestone",
                "cumulative_cost_usd": cost,
                "reset_event_ref": "test:wrong-reset",
            },
        }
        changed = stats.execute(
            "UPDATE journal_effective_events "
            "SET content_hash='test-wrong-reset', event_json=? "
            "WHERE event_id=?",
            (json.dumps(event, sort_keys=True), journal_id),
        ).rowcount
        assert changed == 1
        stats.commit()
    finally:
        stats.close()

    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert any(
        f.startswith("R-DEDUP5") and "reset segment" in f
        for f in result.failures
    ), result.failures


def test_live_r_dedup3_refuses_a_closed_time_eligible_block(scratch_corpus):
    stats = _stats(scratch_corpus)
    try:
        changed = stats.execute(
            "UPDATE five_hour_blocks SET is_closed=1 WHERE is_closed=0"
        ).rowcount
        stats.commit()
    finally:
        stats.close()
    assert changed == 1

    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert result.checked["R-DEDUP3"] == 0
    assert any(
        s.startswith("R-DEDUP3") and "open 5h block" in s
        for s in result.skips
    ), result.skips


def open_block_beside(case, monkeypatch, home):
    """A healthy production store whose open block leaves out usage of its
    own window (#876 spec 4.7), under a HOME-shaped root. Returns the root and
    the block's last reading."""
    import test_five_hour_backfill_rebuild as blocks

    work = home / "work"
    work.mkdir(parents=True)
    app, r, key = blocks._start(
        blocks.load_script(), monkeypatch, work, offsets=())
    at = 0
    if case == "held-request":
        blocks._spend(app, key, ("moves", -10, 5000))
        r.bound("last", 0, 40, 30, blocks._CLOSE)
        r.bound("close", blocks._SETTLED, 41, 5, blocks._SUCCESSOR)
        at = blocks._SETTLED + 60
        blocks._spend(app, key, ("moves", blocks._END + 60, 8000),
                      ("own", blocks._END + 90, 10))
        r.bound("now", at, 41, 6, blocks._SUCCESSOR)
    else:
        other = (None if case == "no-account"
                 else blocks.m19._identity("A"))
        blocks.m19._identity("B")
        blocks._spend(app, other, ("other", -10, 5000))
        blocks._spend(app, key, ("own", -10, 10))
        r.bound("now", 0, 40, 30, blocks._CLOSE)
    share = home / ".local/share/cctally"
    share.mkdir(parents=True)
    core = app._cctally_core
    for source, name in ((core.DB_PATH, "stats.db"),
                         (core.CACHE_DB_PATH, "cache.db")):
        live, copy = sqlite3.connect(source), sqlite3.connect(share / name)
        with live, copy:
            live.backup(copy)
        live.close()
        copy.close()
    return home, blocks.m19._iso(blocks._NOW + at)


@pytest.mark.parametrize("case", [
    "second-account"])
def test_live_r_dedup3_recomputes_what_an_open_block_counts(
        case, monkeypatch, tmp_path):
    """Detects the audit reporting a healthy store as corrupt: since #876 an open block counts only its own account's usage, without a request
    a closed block of the account already counted. A stored total that is
    really wrong still fails, by that same recomputation."""
    root, as_of = open_block_beside(case, monkeypatch, tmp_path)

    result = dedup.check(root, as_of=as_of, strict=False)
    assert [f for f in result.failures if f.startswith("R-DEDUP3")] == []
    assert (result.checked["R-DEDUP3"], result.source_counts["R-DEDUP3"]) == (
        1, 1), "non-vacuity: the block's one own request was priced"

    _mutate_r_dedup3(root)
    result = dedup.check(root, as_of=as_of, strict=False)
    assert any(f.startswith("R-DEDUP3: active block")
               for f in result.failures), result.failures


def test_strict_mode_fails_on_an_unapplied_migration(scratch_corpus):
    conn = _stats(scratch_corpus)
    try:
        conn.execute(
            "DELETE FROM schema_migrations WHERE name = ?",
            ("009_recompute_five_hour_blocks_dedup_fix",))
        conn.commit()
    finally:
        conn.close()
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    assert result.skips == [], result.skips
    assert any("009_recompute_five_hour_blocks_dedup_fix" in f
               for f in result.failures), result.failures

    live = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert live.failures == [], live.failures
    assert any("009_recompute_five_hour_blocks_dedup_fix" in s
               for s in live.skips), live.skips


def test_strict_mode_requires_a_pinned_as_of(corpus):
    with pytest.raises(ValueError):
        dedup.check(corpus, as_of=None, strict=True)


def test_strict_mode_reads_only_the_root_it_is_given(corpus, monkeypatch):
    """The whole point of F12: no HOME, no password database, no ambient
    `CCTALLY_DATA_DIR`. A validator that consulted any of them would put the
    maintainer's real store back inside the suite."""
    monkeypatch.setenv("HOME", "/nonexistent-home-for-this-test")
    monkeypatch.setenv("CCTALLY_DATA_DIR", "/nonexistent-data-dir")
    result = dedup.check(corpus, as_of=AS_OF, strict=True)
    assert result.failures == [], result.failures
    assert result.executed() == set(dedup.INVARIANT_NAMES)


def test_strict_mode_fails_a_check_that_inspected_no_source_row(scratch_corpus):
    """A checked count above zero is not evidence. A window holding no
    `session_entries` recomputes to zero, a stored zero matches it exactly, and
    the invariant reports a healthy check over nothing."""
    conn = _stats(scratch_corpus)
    try:
        conn.execute(
            "DELETE FROM weekly_cost_snapshots "
            "WHERE mode = 'auto' AND project IS NULL")
        conn.execute(
            "INSERT INTO weekly_cost_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, "
            " range_start_iso, range_end_iso, cost_usd, mode, project) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("2026-04-27T00:05:00Z", "2026-01-05", "2026-01-12",
             "2026-01-05T00:00:00+00:00", "2026-01-12T00:00:00+00:00",
             0.0, "auto", None))
        conn.commit()
    finally:
        conn.close()
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    assert result.checked["R-DEDUP2"] > 0, (
        "the empty window did not even reach the comparison, so this case "
        "cannot observe the guard it exists for")
    assert result.source_counts["R-DEDUP2"] == 0
    assert any("R-DEDUP2" in f and "zero source rows" in f
               for f in result.failures), result.failures


def test_strict_mode_fails_a_check_that_recomputed_to_zero(scratch_corpus):
    """The third non-vacuity condition, which the case above cannot reach.

    `test_strict_mode_fails_a_check_that_inspected_no_source_row` trips the
    SECOND condition, and `_enforce_non_vacuity` `continue`s there, so without
    this case the `recomputed_magnitude <= 0.0` arm is never executed by the
    suite and would survive deletion. Here the window keeps its source rows, so
    the second condition passes, and every one of those rows prices to zero —
    which the stored zero matches exactly, and which is precisely the shape a
    checked count cannot distinguish from a healthy check.
    """
    conn = _cache(scratch_corpus)
    try:
        # `cost_usd_raw` has to go too: `mode="auto"` prefers a recorded cost
        # over the computed one, so a surviving recorded value would keep the
        # magnitude positive and this case would not reach the third condition.
        conn.execute(
            "UPDATE session_entries SET input_tokens = 0, output_tokens = 0, "
            "cache_create_tokens = 0, cache_read_tokens = 0, "
            "cost_usd_raw = NULL")
        conn.commit()
    finally:
        conn.close()
    conn = _stats(scratch_corpus)
    try:
        changed = conn.execute(
            "UPDATE weekly_cost_snapshots SET cost_usd = 0.0 "
            "WHERE mode = 'auto' AND project IS NULL").rowcount
        conn.commit()
    finally:
        conn.close()
    assert changed == 2, f"expected the two in-scope rows, matched {changed}"

    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    assert result.checked["R-DEDUP2"] > 0, (
        "the zeroed window never reached the comparison, so this case cannot "
        "observe the guard it exists for")
    assert result.source_counts["R-DEDUP2"] > 0, (
        "the second condition fires first, so this case would not reach the "
        "third")
    assert result.recomputed_magnitude["R-DEDUP2"] == 0.0
    assert any("R-DEDUP2" in f and "vacuously" in f
               for f in result.failures), result.failures


def test_live_mode_rejects_an_unjournaled_durable_row(scratch_corpus):
    """A durable family row with no selected event cannot be replay-faithful."""
    conn = _stats(scratch_corpus)
    try:
        conn.execute(
            "DELETE FROM weekly_cost_snapshots "
            "WHERE mode = 'auto' AND project IS NULL")
        conn.execute(
            "INSERT INTO weekly_cost_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, "
            " range_start_iso, range_end_iso, cost_usd, mode, project) "
            "VALUES (?,?,?,?,?,?,?,?)",
            ("2026-01-12T00:05:00Z", "2026-01-05", "2026-01-12",
             "2026-01-05T00:00:00+00:00", "2026-01-12T00:00:00+00:00",
             0.0, "auto", None))
        conn.commit()
    finally:
        conn.close()
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=False)
    assert any(
        f.startswith("R-DEDUP2") and "journal_id" in f
        for f in result.failures
    ), result.failures


# --------------------------------------------------------------------------
# Task 14 — the mutation matrix
# --------------------------------------------------------------------------
#
# Each mutation corrupts ONE invariant's discriminator in the output a
# production path produced, never a value the builder wrote. A mutation applied
# to a builder-authored expectation would test the comparison operator and
# nothing else; the same mutation applied to what the ingest or a migration
# produced tests the path that produced it.
#
# Both halves of each case are required. Asserting only that the named invariant
# fails proves that something broke; asserting that the other four do not is
# what proves the five are separate instruments rather than one guard wearing
# five names.


def _mutate_r_dedup1(root):
    """The deduped token total for the one key no cost window covers.

    `session_entries.output_tokens` is written by `sync_cache`, and lowering it
    below the maximum raw emission is exactly the `_should_replace` regression
    R-DEDUP1 exists to catch. The row chosen is the 2026-04-19 pair, which sits
    before the subscription week, before every block and before every milestone,
    so no cost recomputation reads it.
    """
    conn = _cache(root)
    try:
        changed = conn.execute(
            "UPDATE session_entries SET output_tokens = output_tokens - 1 "
            "WHERE msg_id = 'msg_d1'").rowcount
        conn.commit()
    finally:
        conn.close()
    assert changed == 1, f"the R-DEDUP1 mutation matched {changed} rows"


def _mutate_r_dedup2(root):
    """`weekly_cost_snapshots.cost_usd`, written by migration 008."""
    conn = _stats(root)
    try:
        changed = conn.execute(
            "UPDATE weekly_cost_snapshots SET cost_usd = cost_usd + 0.01 "
            "WHERE mode = 'auto' AND project IS NULL "
            "  AND range_end_iso = '2026-04-27T00:00:00+00:00'").rowcount
        conn.commit()
    finally:
        conn.close()
    assert changed == 1, f"the R-DEDUP2 mutation matched {changed} rows"


def _mutate_r_dedup3(root):
    """The ACTIVE block's `total_cost_usd`, written by migration 009.

    R-DEDUP4 selects `is_closed = 1`, so it cannot see this row.
    """
    conn = _stats(root)
    try:
        changed = conn.execute(
            "UPDATE five_hour_blocks "
            "SET total_cost_usd = total_cost_usd + 0.01 "
            "WHERE is_closed = 0").rowcount
        conn.commit()
    finally:
        conn.close()
    assert changed == 1, f"the R-DEDUP3 mutation matched {changed} rows"


def _mutate_r_dedup4(root):
    """A CLOSED block's `total_cost_usd`, written by migration 009.

    R-DEDUP3 only ever looks at the block that is active at `as_of`, so it
    cannot see this row.
    """
    conn = _stats(root)
    try:
        changed = conn.execute(
            "UPDATE five_hour_blocks "
            "SET total_cost_usd = total_cost_usd + 0.01 "
            "WHERE is_closed = 1 "
            "  AND block_start_at = '2026-04-21T09:00:00+00:00'").rowcount
        conn.commit()
    finally:
        conn.close()
    assert changed == 1, f"the R-DEDUP4 mutation matched {changed} rows"


def _mutate_r_dedup5(root):
    """`percent_milestones.cumulative_cost_usd`, written by migration 010."""
    conn = _stats(root)
    try:
        changed = conn.execute(
            "UPDATE percent_milestones "
            "SET cumulative_cost_usd = cumulative_cost_usd + 0.01 "
            "WHERE percent_threshold = 20").rowcount
        conn.commit()
    finally:
        conn.close()
    assert changed == 1, f"the R-DEDUP5 mutation matched {changed} rows"


MUTATIONS = {
    "R-DEDUP1": _mutate_r_dedup1,
    "R-DEDUP2": _mutate_r_dedup2,
    "R-DEDUP3": _mutate_r_dedup3,
    "R-DEDUP4": _mutate_r_dedup4,
    "R-DEDUP5": _mutate_r_dedup5,
}


def _failed_names(result):
    return {
        name for name in dedup.INVARIANT_NAMES
        if any(f.startswith(name) for f in result.failures)
    }


@pytest.mark.parametrize("target", dedup.INVARIANT_NAMES)
def test_each_invariant_observes_its_own_discriminator(target, scratch_corpus):
    MUTATIONS[target](scratch_corpus)
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    failed = _failed_names(result)
    assert target in failed, (
        f"{target} did not observe a mutation of its own discriminator; "
        f"failures were {result.failures}")
    assert failed == {target}, (
        f"mutating {target}'s discriminator also reddened "
        f"{sorted(failed - {target})}, so the invariants are not independent; "
        f"failures were {result.failures}")


def test_the_unmutated_corpus_fails_nothing(scratch_corpus):
    """The control the five cases above are read against. Without it, a
    validator that failed everything unconditionally would satisfy the first
    half of every mutation case."""
    result = dedup.check(scratch_corpus, as_of=AS_OF, strict=True)
    assert _failed_names(result) == set(), result.failures
