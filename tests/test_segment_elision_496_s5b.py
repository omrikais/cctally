"""#496 S5b Stage 4 — segment elision (F12's read side).

A rebuild reads every journal byte on every pass, including the roughly 1.64 GB
of Codex quota observations that six of the maintainer's seven bootstrap
segments hold and that contribute no distinct effective event. Stage 3's
coverage certificate is what makes those bytes provably redundant: it says the
cache already holds every cache-relevant record in the covered prefix. Stage 4
stops re-reading them.

The three properties these tests establish, in the order the spec argues them:

- **Identity** (spec 5.5). A segment is elidable only when it is not
  canonically last, its summary matches the file on disk, its complete-line
  offset equals both its summarized size and this pass's pinned raw extent, it
  holds zero retained records, the certificate covers it, and no
  protocol-resolution operation has been met. Every failure reads the segment.
- **Sequence parity** (spec 5.4). `resolve_effective_events` numbers candidates
  with `enumerate(records)`, three of the seven structural violation kinds put
  that number inside `ProtocolViolation.evidence`, and the fingerprint hashes
  it. That fingerprint is durable — stored in `journal_protocol_violations` and
  referenced BY NAME from a `journal_protocol_resolution` op that
  `bin/_cctally_journal_repair.py` mints from the UNFILTERED record list — so
  renumbering makes a previously acknowledged violation unresolvable and raises
  on every later rebuild. An elided segment contributes its exact
  `decoded`-entry count of placeholders in its stead.
- **Hash non-composition** (spec 5.1). `PrefixHashAccumulator` absorbs
  completed segments into one sequential `sha256` and `hashlib` cannot restore
  midstate, so `journal_prefix_hash` cannot be computed over an elided prefix.
  Elision is optimistic with a re-read fallback: a `journal_protocol_resolution`
  op re-reads from the start for the exact hash.

Every assertion counts a structural fact — physical opens through
`_open_segment_for_read`, stored row sets, digests — never an elapsed time. A
wall-clock ceiling at fixture scale cannot fail.
"""
from __future__ import annotations

import argparse
import importlib
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "bin"))

import _cctally_core
import _lib_journal_router
import _lib_segment_summary as ss

import journal_fixture_496_s5b as F
from conftest import load_script, redirect_paths
# The cache-writer-flock instrumentation Stage 3 already uses, reused here so
# the "outside both flocks" half of spec §8 criterion 4b is OBSERVED rather than
# argued from the order of two statements. Its own test builds a fresh journal
# and rebuilds once, so nothing elides there and the refill never runs.


def _journal():
    return importlib.import_module("_cctally_journal")


@pytest.fixture
def elision_fixture(tmp_path, monkeypatch):
    """A journal of two quota-only segments and one holding retained records."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = importlib.import_module("_cctally_core")
    ns["open_cache_db"]().close()
    shape = F.build_elision_scenario(core.APP_DIR)
    shape["ns"] = ns
    return shape


@pytest.fixture
def opened(monkeypatch, elision_fixture):
    """Every segment opened for reading, by basename, in the order opened.

    Physical opens, not lines or bytes: a per-pass counter stays correct while
    an implementation reopens a segment behind it, which is precisely the hidden
    re-read this stage removes.

    `_open_segment_for_read` is the chokepoint for reading segment CONTENT, and
    it is the one this stage is about. It is not the only `open` a rebuild makes
    of a segment file: `_complete_line_offset` probes each segment's last byte
    through a plain `open(path, "rb")` to build the certificate's pinned extent
    vector, and that probe is invisible here. So an elided segment is opened
    once for a one-byte tail read and never read for content — which is where
    the roughly 1.64 GB this stage stops re-reading lives.
    """
    jr = _journal()
    real = jr._open_segment_for_read
    seen: list = []

    def record(seg_path):
        seen.append(pathlib.Path(seg_path).name)
        return real(seg_path)

    monkeypatch.setattr(jr, "_open_segment_for_read", record)
    return seen


def _rebuild(jr, **kwargs):
    return jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"), **kwargs)


def _complete_summary(**overrides):
    """A summary of a complete, quota-only, 100-byte segment."""
    fields = {
        "segment_name": "observations-2026-07.jsonl",
        "st_dev": 1,
        "st_ino": 2,
        "summarized_size": 100,
        "complete_line_covered_offset": 100,
        "lines": 4,
        "bytes": 100,
        "decodes": 4,
        "malformed": 0,
        "quota_only": True,
        "decoded_entry_count": 4,
    }
    fields.update(overrides)
    return ss.SegmentSummary(**fields)


# --------------------------------------------------------------------------
# Task 17 — the pure predicate and the sidecar
# --------------------------------------------------------------------------

def test_a_torn_segment_is_never_elidable():
    """Raw size 120, last newline at 100.

    Storing only the boundary would collapse all three operands to 100 and let
    this pass, which is why the summary carries `summarized_size` AND
    `complete_line_covered_offset` and the pinned vector carries the raw size.
    """
    summary = _complete_summary(
        summarized_size=120, complete_line_covered_offset=100)
    ok, why = ss.summary_is_elidable(
        summary, pinned_raw_extent=120, is_last=False,
        certificate_covers=True, resolution_seen=False)
    assert not ok and "extent" in why


def test_a_permanently_torn_segment_is_also_refused():
    """Not only one repaired back to the same size.

    Fixing #511 stops a non-last segment being MUTATED later; it does not make
    an already-torn segment complete.
    """
    summary = _complete_summary(
        summarized_size=120, complete_line_covered_offset=100)
    assert not ss.summary_is_elidable(
        summary, pinned_raw_extent=120, is_last=False,
        certificate_covers=True, resolution_seen=False)[0]


def test_a_segment_that_grew_since_its_summary_is_refused():
    """The pinned raw extent is the third operand and it is not redundant."""
    ok, why = ss.summary_is_elidable(
        _complete_summary(), pinned_raw_extent=140, is_last=False,
        certificate_covers=True, resolution_seen=False)
    assert not ok and "extent" in why


def test_the_canonically_last_segment_is_never_elidable():
    ok, why = ss.summary_is_elidable(
        _complete_summary(), pinned_raw_extent=100, is_last=True,
        certificate_covers=True, resolution_seen=False)
    assert not ok and "last" in why


def test_a_segment_holding_one_retained_record_is_refused():
    ok, why = ss.summary_is_elidable(
        _complete_summary(quota_only=False), pinned_raw_extent=100,
        is_last=False, certificate_covers=True, resolution_seen=False)
    assert not ok and "retained" in why


def test_a_segment_the_certificate_does_not_cover_is_refused():
    ok, why = ss.summary_is_elidable(
        _complete_summary(), pinned_raw_extent=100, is_last=False,
        certificate_covers=False, resolution_seen=False)
    assert not ok and why == ss.REASON_UNCOVERED


def test_a_resolution_operation_refuses_every_segment():
    """Optimistic elision, re-read fallback — see spec 5.1."""
    ok, why = ss.summary_is_elidable(
        _complete_summary(), pinned_raw_extent=100, is_last=False,
        certificate_covers=True, resolution_seen=True)
    assert not ok and "resolution" in why


def test_a_summary_of_a_different_inode_is_refused():
    """`st_dev`/`st_ino` are part of the identity, per spec 5.5 item 2."""
    ok, why = ss.summary_is_elidable(
        _complete_summary(), pinned_raw_extent=100, is_last=False,
        certificate_covers=True, resolution_seen=False,
        stat_identity=(1, 999))
    assert not ok and "identity" in why


def test_a_complete_covered_quota_only_segment_is_elidable():
    """The positive case, so every refusal above is a real discrimination
    rather than a predicate that answers False for everything."""
    ok, why = ss.summary_is_elidable(
        _complete_summary(), pinned_raw_extent=100, is_last=False,
        certificate_covers=True, resolution_seen=False, stat_identity=(1, 2))
    assert ok and why == ss.REASON_OK


def test_a_summary_without_a_decoded_entry_count_is_refused():
    """Spec 5.5 item 7. Without the count the pass cannot contribute the
    placeholders, and contributing none would renumber every later sequence."""
    ok, why = ss.summary_is_elidable(
        _complete_summary(decoded_entry_count=None), pinned_raw_extent=100,
        is_last=False, certificate_covers=True, resolution_seen=False)
    assert not ok and "decoded" in why


def test_a_torn_sidecar_is_discarded_not_repaired(tmp_path):
    path = tmp_path / ".segment-summaries"
    ss.write_sidecar(path, [_complete_summary()])
    assert ss.read_sidecar(path) is not None
    path.write_bytes(path.read_bytes()[:-4])
    assert ss.read_sidecar(path) is None


def test_a_sidecar_whose_checksum_does_not_match_is_discarded(tmp_path):
    """Self-validating, because the sidecar is a pure cache: any content the
    checksum does not authenticate is dropped and the pass reads normally."""
    path = tmp_path / ".segment-summaries"
    ss.write_sidecar(path, [_complete_summary()])
    body = path.read_text(encoding="utf-8")
    path.write_text(body.replace('"lines": 4', '"lines": 5'), encoding="utf-8")
    assert ss.read_sidecar(path) is None


def test_a_sidecar_from_another_version_is_discarded(tmp_path):
    path = tmp_path / ".segment-summaries"
    ss.write_sidecar(path, [_complete_summary()])
    payload = ss.read_sidecar(path)
    assert payload is not None
    raw = path.read_text(encoding="utf-8")
    replaced = raw.replace(
        f'"version": "{ss.summary_version()}"', '"version": "not-this-one"')
    assert replaced != raw, "the version token is not where this test edits it"
    path.write_text(replaced, encoding="utf-8")
    assert ss.read_sidecar(path) is None


def test_adding_a_retained_record_type_invalidates_existing_summaries(
    tmp_path, monkeypatch,
):
    """`quota_only` is derived from `RETAINED_RECORD_TYPES` at WRITE time.

    If a record type joins that set later, a summary written before the change
    still reports `quota_only=True` for a segment that now holds a retained
    record. The segment is then elided and its retained records are replaced by
    placeholders — a wrong selection, with no fallback and nothing on stderr.
    Nothing else catches it: the coverage certificate's `interpretationVersion`
    tracks cache materialization, not the stats selector.

    So the version token is derived from the set rather than hand-written, and
    the guard cannot be forgotten.
    """
    path = tmp_path / ".segment-summaries"
    ss.write_sidecar(path, [_complete_summary()])
    assert ss.read_sidecar(path) is not None

    monkeypatch.setattr(
        _lib_journal_router, "RETAINED_RECORD_TYPES",
        frozenset(_lib_journal_router.RETAINED_RECORD_TYPES | {"obs"}))
    assert ss.read_sidecar(path) is None


def test_a_stats_epoch_bump_invalidates_existing_summaries(
    tmp_path, monkeypatch,
):
    """`STATS_INDEX_EPOCH` is this repository's marker for "what a rebuild
    derives from the journal changed", and every counter a summary stores is
    part of that derivation."""
    path = tmp_path / ".segment-summaries"
    ss.write_sidecar(path, [_complete_summary()])
    assert ss.read_sidecar(path) is not None

    monkeypatch.setattr(
        _cctally_core, "STATS_INDEX_EPOCH",
        _cctally_core.STATS_INDEX_EPOCH + 1)
    assert ss.read_sidecar(path) is None


def test_an_absent_sidecar_reads_as_none(tmp_path):
    assert ss.read_sidecar(tmp_path / "nothing-here") is None


def test_a_written_sidecar_round_trips_every_field(tmp_path):
    path = tmp_path / ".segment-summaries"
    summary = _complete_summary(
        malformed=2, decodes=6, decoded_entry_count=6,
        last_seen_stamped={"acct-a": "2026-07-27T06:00:00Z"},
        last_seen_legacy_claude_at="2026-07-27T05:00:00Z",
        last_seen_legacy_codex_at=None,
    )
    ss.write_sidecar(path, [summary])
    read = ss.read_sidecar(path)
    assert read == {summary.segment_name: summary}


# --------------------------------------------------------------------------
# Task 17 — the summaries the streaming pass records
# --------------------------------------------------------------------------

def test_a_rebuild_records_a_summary_for_every_segment_it_read(elision_fixture):
    """The sidecar is journal-side, so it survives an absent `stats.db` — which
    is precisely when a rebuild runs."""
    jr = _journal()
    _rebuild(jr)

    summaries = jr.read_segment_summaries()
    assert set(summaries) == set(elision_fixture["segments"])
    for name, summary in summaries.items():
        path = jr._cctally_core.JOURNAL_DIR / name
        stat = path.stat()
        assert summary.st_dev == stat.st_dev
        assert summary.st_ino == stat.st_ino
        assert summary.summarized_size == stat.st_size
        assert summary.complete_line_covered_offset == stat.st_size


# --------------------------------------------------------------------------
# Task 18 — the planner, and what it refuses
# --------------------------------------------------------------------------

def _prime(jr):
    """One full pass, so a sidecar and a coverage certificate both exist.

    This is the production sequence: the first rebuild reads everything, writes
    the summaries and mints the certificate from the observations it replayed;
    only the SECOND rebuild has both inputs the planner needs.
    """
    first = _rebuild(jr)
    assert first.quota_cache_coverage["status"] == "recovered", (
        "the priming rebuild must have replayed, or its certificate proves "
        "nothing about the cache"
    )
    return first


#: Per-publication columns of the quota projection: the publication's
#: generation identity and its pass's wall-clock stamps.
_PUBLICATION_COLUMNS = {
    "quota_window_blocks": ("generation",),
    "quota_percent_milestones": ("generation",),
    "quota_projection_state": ("generation", "completed_at_utc"),
    "quota_projection_ledger_state": ("last_full_pass_at",),
}


def _dump(path):
    """Every row of every table in one index, for the oracle comparison."""
    import sqlite3
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "ORDER BY name")
        ]
        result = {}
        for table in tables:
            # Written from the wall clock, so two passes never agree on it and
            # it says nothing about the journal either pass read.
            if table == "stats_publication_stamp":
                continue
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            if table == "journal_selector_state":
                # The generation identity names the publication, which every
                # pass writes afresh (#949: replace publications too).
                rows = [(row[0], None, None, *row[3:]) for row in rows]
            if table == "schema_migrations":
                # Rebuilds stamp the same migration set at their own wall-clock
                # second.  Keep every migration name in the comparison while
                # discarding only that non-content timestamp.
                rows = [(name, "<applied-at>") for name, _applied_at in rows]
            masked = _PUBLICATION_COLUMNS.get(table)
            if masked:
                # #973 C16: the rebuild now projects a root that holds counted
                # quota rows even when no configured root names it, as this
                # fixture's `root-elide`. A projection names its publication
                # (`generation`) and stamps its wall-clock pass, which every
                # pass writes afresh, like the selector's generation above.
                names = [col[1] for col in conn.execute(
                    f"PRAGMA table_info({table})")]
                drop = {names.index(name) for name in masked if name in names}
                rows = [tuple(None if i in drop else value
                              for i, value in enumerate(row)) for row in rows]
            result[table] = rows
        return result
    finally:
        conn.close()


def test_the_oracle_dump_ignores_only_the_migration_wall_clock(tmp_path):
    """Migration identity is content; its rebuild timestamp is not."""
    import sqlite3

    left = tmp_path / "left.sqlite"
    right = tmp_path / "right.sqlite"
    for path, applied_at in (
        (left, "2026-08-08T07:47:02Z"),
        (right, "2026-08-08T07:47:03Z"),
    ):
        with sqlite3.connect(path) as conn:
            conn.execute(
                "CREATE TABLE schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at_utc TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO schema_migrations VALUES (?, ?)",
                ("001_fixture", applied_at),
            )

    assert _dump(left) == _dump(right)

    with sqlite3.connect(right) as conn:
        conn.execute(
            "INSERT INTO schema_migrations VALUES (?, ?)",
            ("002_different_migration", "2026-08-08T07:47:03Z"),
        )
    assert _dump(left) != _dump(right)


def test_the_result_byte_matches_a_never_eliding_oracle(
    elision_fixture, tmp_path,
):
    """The oracle is the same journal rebuilt with the sidecar removed, which
    is the one input that decides whether anything elides."""
    jr = _journal()
    _prime(jr)
    eliding = tmp_path / "eliding.sqlite"
    _rebuild(jr, target_path=str(eliding))
    assert jr.read_segment_summaries(), "the sidecar vanished"

    # #532 instrument. The issue proposes that this unlink reaches a journal
    # sidecar SHARED with another xdist worker. Assert the precondition at the
    # moment of the unlink rather than the outcome afterwards: this runs on
    # every execution of the test, so a green run is evidence that the path was
    # private, which "it did not fail" on its own would not be.
    #
    # It also discriminates the leading alternative hypothesis. If process-global
    # module state had leaked from an earlier test on this worker, the sidecar
    # would resolve under THAT test's tmp_path, and this assertion is what
    # notices. Nothing else in the file would.
    #
    # WHAT IT DOES NOT OBSERVE. This is an assertion about the resolved PATH, so
    # a green run supports "does not reproduce" only for the family of causes
    # that would move that path: a shared journal root, or leaked path state from
    # an earlier test. It says nothing about a cause internal to `_rebuild` --
    # nondeterministic segment ordering, say -- which would produce the same
    # intermittent byte mismatch with a perfectly private sidecar. #532 stays
    # open partly for that reason.
    sidecar = jr.segment_summary_sidecar_path()
    assert tmp_path in sidecar.parents, (
        f"#532: the sidecar about to be unlinked ({sidecar}) is not inside this "
        f"test's own tmp_path ({tmp_path}), so another worker could reach it"
    )
    sidecar.unlink()
    oracle = tmp_path / "oracle.sqlite"
    result = _rebuild(jr, target_path=str(oracle))
    assert result.traversal["elision"]["elidedSegments"] == 0, (
        "the oracle elided, so it is not an oracle"
    )
    assert _dump(eliding) == _dump(oracle)


def test_the_elision_fixture_pins_the_journal_directory(elision_fixture, tmp_path):
    """#532 proposed giving this file's tests their own journal root. They
    already have one, and this records that so the refuted cause cannot be
    re-proposed.

    `elision_fixture` calls `load_script()` and then
    `redirect_paths(ns, monkeypatch, tmp_path)`, which pins `JOURNAL_DIR` to the
    per-test directory. Separate xdist workers are separate processes with
    separate `tmp_path` values and cannot reach each other's journal, so "the
    test manipulates shared on-disk journal state" is not what happens.
    """
    core = importlib.import_module("_cctally_core")
    assert tmp_path in pathlib.Path(core.JOURNAL_DIR).parents


def test_the_original_journal_bytes_are_unchanged(elision_fixture):
    """Acceptance criterion 4's last clause. The journal is append-only and
    elision is a READ optimization; nothing about it may rewrite a segment."""
    jr = _journal()
    core = importlib.import_module("_cctally_core")
    before = {
        name: (core.JOURNAL_DIR / name).read_bytes()
        for name in elision_fixture["segments"]
    }
    _prime(jr)
    _rebuild(jr)
    after = {
        name: (core.JOURNAL_DIR / name).read_bytes()
        for name in elision_fixture["segments"]
    }
    assert before == after


def _stale_certificate(jr, ns, shape):
    """Advance the physical mutation sequence, which no certificate survives."""
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT INTO cache_meta (key, value) "
            "VALUES ('codex_physical_mutation_seq', '99999') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("mutation", [_stale_certificate], ids=["stale-certificate"])
def test_elision_refuses_and_reopens(mutation, elision_fixture, opened):
    jr = _journal()
    _prime(jr)
    mutation(jr, elision_fixture["ns"], elision_fixture)
    opened.clear()
    _rebuild(jr)
    for name in elision_fixture["elidable"]:
        assert name in opened, (
            f"{name} was elided under {mutation.__name__}"
        )


def test_a_same_size_torn_tail_repair_refuses_elision(
    elision_fixture, opened,
):
    """Spec §7 case 3's second half and §8 criterion 13b, at integration level.

    Those are the two it satisfies. It is NOT criterion 5, which the commit that
    added it named: criterion 5 enumerates the stale-certificate, inserted-
    bootstrap, canonically-last, retained-record and protocol-resolution
    refusals, and `test_elision_refuses_and_reopens` and
    `test_a_resolution_op_forces_a_re_read_and_an_identical_hash` are what cover
    those. A same-size torn-tail repair is criterion 13b's second clause.

    `_repair_torn_tail` truncates a partial trailing line before appending, so a
    segment's raw size can land back on EXACTLY its previous value while its
    bytes changed. Here the summary is written while the segment carries a torn
    tail — raw size S+L, last newline at S — and the repair then replaces that
    torn tail with a complete line of the same length, so the raw size is S+L
    again.

    Both size operands therefore AGREE, which is the whole point: a predicate
    comparing only the summary's size against the pinned raw extent elides this
    segment. The three-way equality refuses it, because the summary's own
    covered offset is short of the size it summarized.

    TWO independent mechanisms refuse this at integration level, and the test
    separates them rather than letting either stand in for the other. The
    repair moves the segment's complete-line offset, which is part of the pinned
    extent vector, so the certificate's identity root moves with it and the
    certificate stops covering anything. That guard alone would make the
    reopen assertion pass against a predicate with the extent check REMOVED. So
    the test also asserts the refusal REASON, which the predicate decides before
    coverage is consulted, and re-runs the predicate directly against the stored
    summary with `certificate_covers=True` — the arrangement in which the
    certificate cannot be what refused it.
    """
    jr = _journal()
    core = importlib.import_module("_cctally_core")
    target = elision_fixture["elidable"][0]
    path = core.JOURNAL_DIR / target

    body = path.read_bytes()
    complete_size = len(body)
    last_line = body[body[:-1].rfind(b"\n") + 1:]
    # A torn tail of EXACTLY one line's length: the same bytes with the trailing
    # newline replaced, so nothing after it decodes and the raw size is S + L.
    torn_tail = last_line[:-1] + b"X"
    path.write_bytes(body + torn_tail)
    torn_size = path.stat().st_size

    _prime(jr)
    summary = jr.read_segment_summaries()[target]
    assert summary.summarized_size == torn_size
    assert summary.complete_line_covered_offset == complete_size

    # The repair: drop the torn tail, append a COMPLETE line of the same length.
    path.write_bytes(body + last_line)
    assert path.stat().st_size == torn_size, (
        "the repair did not land back on the summarized size, so a plain size "
        "comparison would already have refused and the test proves nothing"
    )
    assert path.read_bytes()[complete_size:] != torn_tail, (
        "the repair changed no bytes, so nothing distinguishes it from the "
        "state the summary described"
    )

    opened.clear()
    result = _rebuild(jr)
    assert target in opened, "a same-size torn-tail repair was elided"
    assert result.traversal["elision"]["refusals"][target] == ss.REASON_EXTENT

    stat = (core.JOURNAL_DIR / target).stat()
    ok, why = ss.summary_is_elidable(
        summary, pinned_raw_extent=stat.st_size, is_last=False,
        certificate_covers=True, resolution_seen=False,
        stat_identity=(stat.st_dev, stat.st_ino))
    assert (ok, why) == (False, ss.REASON_EXTENT), (
        "the stored summary would have been elided under a certificate that "
        "covered it, so only the certificate was refusing this segment"
    )


# --------------------------------------------------------------------------
# The refill: a certificate that stops being valid between the plan and the leg
# --------------------------------------------------------------------------

def _advance_physical_seq(ns):
    """Move `codex_physical_mutation_seq`, which no stored certificate survives.

    Monotonic rather than a fixed literal, so a second call inside one test
    invalidates a certificate minted after the first.
    """
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT INTO cache_meta (key, value) "
            "VALUES ('codex_physical_mutation_seq', '1000') "
            "ON CONFLICT(key) DO UPDATE SET "
            "value = CAST(cache_meta.value AS INTEGER) + 1000")
        conn.commit()
    finally:
        conn.close()


def _record_replay_order(jr, monkeypatch) -> list:
    """The `line_offset` of every record the recovery hands to the applier.

    ORDER, not membership. `_QUOTA_SNAPSHOT_INSERT` is `INSERT OR IGNORE` and
    resolves first-wins on the natural key, and `CodexResetAnchorResolver`
    decides per record in stream order — so a set comparison would pass against
    a stream replayed backwards.
    """
    real = jr._apply_quota_records
    seen: list = []

    def recording(cache, records, *args, **kwargs):
        seen.extend(
            int((rec.get("payload") or {}).get("line_offset", -1))
            for rec in records)
        return real(cache, records, *args, **kwargs)

    monkeypatch.setattr(jr, "_apply_quota_records", recording)
    return seen


def _invalidate_between_the_plan_and_the_leg(jr, ns, monkeypatch):
    """Advance the physical sequence AFTER the planner read the certificate.

    That is the race the refill exists for, reproduced exactly. The planner has
    to consult the certificate before the first segment is reached, and holding
    a `cache.db` read transaction open across a whole traversal would block WAL
    checkpointing for the length of the rebuild (#297) — so it takes a
    short-lived snapshot and the leg re-resolves coverage under its own. An
    ordinary Codex batch landing in between moves the verdict, and this seam is
    that batch.
    """
    real = jr.plan_segment_elision

    def planned(segments, high_water):
        plan = real(segments, high_water)
        _advance_physical_seq(ns)
        return plan

    monkeypatch.setattr(jr, "plan_segment_elision", planned)


def _stored_line_offsets(ns) -> list:
    conn = ns["open_cache_db"]()
    try:
        return [row[0] for row in conn.execute(
            "SELECT line_offset FROM quota_window_snapshots "
            "ORDER BY line_offset")]
    finally:
        conn.close()


def test_a_refill_after_a_mid_pass_invalidation_replays_in_journal_order(
    elision_fixture, monkeypatch,
):
    """The refill must reproduce journal order, not merely journal membership.

    An elided segment appends nothing to `quota_raw`, so every segment of a
    contiguous elided run records the SAME insertion index. Splicing each one at
    that shared index walks the run backwards. The maintainer's journal opens
    with six adjacent quota-only bootstrap segments, so on that journal the
    whole run reverses.

    The fixture's two elidable segments are adjacent and both precede every
    retained record, which is that shape at the smallest size that can show it.
    """
    jr = _journal()
    ns = elision_fixture["ns"]
    _prime(jr)

    replayed = _record_replay_order(jr, monkeypatch)

    # The order a pass that never elides hands to the applier: the journal's.
    jr.segment_summary_sidecar_path().unlink()
    _advance_physical_seq(ns)
    reference = _rebuild(jr)
    assert reference.traversal["elision"]["elidedSegments"] == 0, (
        "the reference pass elided, so it is not a reference"
    )
    journal_order = list(replayed)
    assert journal_order, "the reference replayed nothing; the comparison is vacuous"
    assert journal_order == sorted(journal_order), (
        "the fixture's own line offsets do not ascend with journal order, so "
        "this comparison cannot detect a reversal"
    )

    # Now the eliding pass, with the certificate invalidated mid-pass. Wiping
    # the materialized rows first — WITHOUT touching the physical sequence, so
    # the certificate the planner reads is still valid — is what makes the
    # materialization half of this test able to fail.
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM quota_window_snapshots")
        conn.commit()
    finally:
        conn.close()
    assert _stored_line_offsets(ns) == []

    replayed.clear()
    _invalidate_between_the_plan_and_the_leg(jr, ns, monkeypatch)
    result = _rebuild(jr)

    assert result.traversal["elision"]["elidedSegments"] == 2, (
        "nothing was elided, so the refill never ran"
    )
    coverage = result.quota_cache_coverage
    assert coverage["status"] == "recovered"
    assert coverage["elisionRefill"]["observations"] == len(journal_order)
    assert coverage["elisionRefill"]["complete"] is True
    assert coverage["elisionRefill"]["failures"] == []
    assert replayed == journal_order
    assert _stored_line_offsets(ns) == sorted(journal_order), (
        "an elided observation was never materialized, under a certificate the "
        "pass then minted over it"
    )


def _stored_certificate(jr, core):
    """The certificate `cache.db` holds, through the rebuild's own read path.

    `_read_coverage_snapshot` leaves its transaction OPEN by design, so this
    closes it. Reading through that function rather than through a fresh SELECT
    is deliberate: it is the path every coverage decision goes through, so a
    certificate it cannot see is one no decision can rest on either.
    """
    snapshot = jr._read_coverage_snapshot(core.CACHE_DB_PATH)
    if snapshot is None:
        return None
    try:
        return snapshot.certificate
    finally:
        jr._close_coverage_snapshot(snapshot)


def test_a_refill_read_failure_establishes_no_coverage(
    elision_fixture, monkeypatch, capsys,
):
    """A refill that cannot re-read an elided segment must mint nothing.

    A VANISHED segment self-heals: the pinned vector no longer matches the
    journal, so the certificate is invalid the moment it is read. A transient
    read error on an unchanged file does not — the vector still matches, so a
    certificate minted over the shortened stream would be valid and would claim
    observations nobody applied. That is the one direction the certificate
    design exists to prevent, so the pass drops its covered boundary and takes
    the `noCoverageEstablished` path instead.

    The reported `coveredHighWater` is the pass's own account of itself. This
    also reads the STORED certificate back, because "minted nothing" is a claim
    about `cache.db` rather than about the rebuild record: the pass must leave
    the priming certificate exactly as it found it, and that certificate must
    not validate against the journal and sequence the pass ran over.
    """
    jr = _journal()
    core = importlib.import_module("_cctally_core")
    coverage_kernel = importlib.import_module("_lib_cache_coverage")
    ns = elision_fixture["ns"]
    targets = {
        elision_fixture["elidable"][0]: OSError,
        elision_fixture["elidable"][1]: TypeError,
    }
    _prime(jr)
    before = _stored_certificate(jr, core)
    assert before is not None, (
        "priming minted no certificate, so an absence assertion afterwards "
        "would hold against a pass that never mints anything"
    )
    _invalidate_between_the_plan_and_the_leg(jr, ns, monkeypatch)

    real_lines = jr._iter_segment_lines

    def failing(seg_path, lo, hi, **kwargs):
        name = pathlib.Path(seg_path).name
        if name in targets:
            raise targets[name]("injected refill read failure")
        return real_lines(seg_path, lo, hi, **kwargs)

    monkeypatch.setattr(jr, "_iter_segment_lines", failing)
    capsys.readouterr()
    assert ns["cmd_db_rebuild"](
        argparse.Namespace(db="stats", json=True)) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["segmentElision"]["elidedSegments"] == 2, (
        "nothing was elided, so no refill was attempted"
    )
    coverage = payload["quotaCacheCoverage"]
    assert coverage["elisionRefill"]["complete"] is False
    assert coverage["elisionRefill"]["failures"] == [
        {"segment": name, "error": error.__name__}
        for name, error in targets.items()
    ]
    assert coverage["complete"] is False
    assert coverage["coveredHighWater"] is None
    assert coverage["remainder"]["reason"] == "noCoverageEstablished"

    after = _stored_certificate(jr, core)
    assert after == before, (
        "the pass wrote a certificate over a stream it could not complete"
    )
    snapshot = jr._read_coverage_snapshot(core.CACHE_DB_PATH)
    assert snapshot is not None
    try:
        valid, _why = coverage_kernel.certificate_is_valid(
            snapshot.certificate,
            pinned_vector=jr.coverage_pinned_vector(),
            physical_seq=snapshot.physical_seq,
        )
    finally:
        jr._close_coverage_snapshot(snapshot)
    assert valid is False, (
        "a stored certificate still validates over this journal, so something "
        "claims coverage of the observations the refill could not read"
    )


# --------------------------------------------------------------------------
# The refill's ORDER, over layouts the shipped fixture cannot express
# --------------------------------------------------------------------------
#
# `build_elision_scenario`'s two elidable segments are its only quota-bearing
# ones, so `quota_raw` is EMPTY when the refill runs over it and every ordering
# of the recovered lines produces the same stream. The layouts below put
# observations in segments the pass READ, which is the only arrangement in which
# a misplaced splice is observable at all.


def _offsets(raw_lines):
    """The `line_offset` of each raw line, which ascends with journal order."""
    import _lib_journal as jl

    out = []
    for raw in raw_lines:
        record = jl.decode_line(raw)
        assert record is not None, raw
        out.append(int((record.get("payload") or {})["line_offset"]))
    return out


@pytest.mark.parametrize("layout", [
    "EEN", "NEE", "NEEN", "EENEE", "EEEEEENN",
], ids=[
    "run-at-the-start", "run-at-the-end", "run-in-the-middle",
    "two-runs-separated-by-a-read-segment", "production-six-adjacent",
])
def test_the_refill_reproduces_journal_order_for_every_run_layout(
    layout, tmp_path, monkeypatch,
):
    """`E` marks a segment the pass elided, `N` one it read.

    An elided segment appends nothing to `quota_raw`, so every segment of a
    contiguous elided run records the SAME insertion index. Two families of
    wrong implementation survive a fixture whose read segments carry no
    observations: one that appends every recovered line before `quota_raw`, and
    one that sweeps the gaps in ascending order without advancing its cursor.
    The layouts here separate both from the correct answer — `run-at-the-end`,
    `run-in-the-middle` and `two-runs-separated-by-a-read-segment` each place a
    gap at a non-zero index, which is what neither wrong form can reproduce.

    `production-six-adjacent` is the maintainer's own shape — six adjacent
    quota-only bootstrap segments followed by segments that hold retained
    records — and it is carried for coverage rather than for discrimination:
    with every gap at index 0 it cannot separate the three implementations.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = importlib.import_module("_cctally_core")
    jr = _journal()
    shape = F.build_refill_layout(core.JOURNAL_DIR, layout)

    assert shape["gaps"], "the layout elides nothing"
    if "N" in layout:
        assert shape["quota_raw"], (
            "no read segment contributed an observation, so the recovered "
            "lines have nothing to be ordered against"
        )
    expected = _offsets(shape["journal_order"])
    assert expected == sorted(expected), (
        "the layout's own offsets do not ascend with journal order, so the "
        "comparison below cannot detect a reordering"
    )

    out, complete = jr._refill_elided_quota_raw(
        shape["quota_raw"], shape["gaps"])

    assert complete is True
    assert _offsets(out) == expected
    assert out == shape["journal_order"]


def test_a_short_read_during_the_refill_reports_incomplete(
    tmp_path, monkeypatch,
):
    """`_iter_segment_lines` stops SILENTLY at EOF.

    It reads until its own `read()` returns nothing, so a segment that yields
    fewer lines than it held produces a shorter stream and no exception. The
    refill therefore cannot learn about a short read from the `except` clause;
    it has to compare what it read against the line count the summary recorded.
    Without that comparison the pass replays a stream missing observations and
    then mints a certificate claiming coverage over them.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = importlib.import_module("_cctally_core")
    jr = _journal()
    shape = F.build_refill_layout(core.JOURNAL_DIR, "EN", per_segment=3)
    target = shape["gaps"][0][0]

    intact, complete = jr._refill_elided_quota_raw(
        shape["quota_raw"], shape["gaps"])
    assert (complete, intact) == (True, shape["journal_order"]), (
        "the layout does not refill cleanly to begin with, so a shortfall "
        "afterwards would prove nothing"
    )

    real_lines = jr._iter_segment_lines

    def truncated(seg_path, lo, hi, **kwargs):
        stream = real_lines(seg_path, lo, hi, **kwargs)
        if pathlib.Path(seg_path).name != target:
            yield from stream
            return
        # Exactly what the real reader does when the file ends early: it yields
        # what it has and returns, with nothing raised.
        for index, item in enumerate(stream):
            if index >= 1:
                return
            yield item

    monkeypatch.setattr(jr, "_iter_segment_lines", truncated)
    out, complete = jr._refill_elided_quota_raw(
        shape["quota_raw"], shape["gaps"])

    assert complete is False, (
        "a short read reported a complete refill, so the leg would keep its "
        "covered boundary and certify observations nobody replayed"
    )
    assert len(out) < len(shape["journal_order"]), (
        "the injection changed nothing, so the assertion above is vacuous"
    )


def test_a_mixed_elidable_segment_counts_every_line_not_only_quota_lines(
    tmp_path, monkeypatch,
):
    """A Claude observation is non-retained but not a quota replay record.

    Comparing the number of recovered quota observations with the summary's
    decoded-line count reports a false short read for this valid segment. The
    refill must count all three lines while returning only the two quota ones.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = importlib.import_module("_cctally_core")
    jr = _journal()
    shape = F.build_mixed_elidable_refill(core.JOURNAL_DIR)

    assert shape["gaps"][0][3] == 3, (
        "the segment does not contain the non-quota line that distinguishes "
        "decoded-line count from recovered-observation count"
    )
    out, complete = jr._refill_elided_quota_raw([], shape["gaps"])

    assert (complete, len(out)) == (True, 2)
    assert out == shape["expected"]


def test_a_non_oserror_during_the_refill_falls_back_instead_of_raising(
    tmp_path, monkeypatch,
):
    """Spec §6.3 makes every degraded state a silent full-replay fallback.

    Neither the call site nor its caller catches anything, so an exception the
    refill lets escape aborts the whole rebuild — which is the one outcome the
    taxonomy rules out for a re-derivable optimization.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    core = importlib.import_module("_cctally_core")
    jr = _journal()
    shape = F.build_refill_layout(core.JOURNAL_DIR, "NEN")
    target = shape["gaps"][0][0]

    real_lines = jr._iter_segment_lines

    def exploding(seg_path, lo, hi, **kwargs):
        if pathlib.Path(seg_path).name == target:
            raise ValueError("injected non-OSError refill failure")
        return real_lines(seg_path, lo, hi, **kwargs)

    monkeypatch.setattr(jr, "_iter_segment_lines", exploding)
    out, complete = jr._refill_elided_quota_raw(
        shape["quota_raw"], shape["gaps"])

    assert complete is False
    assert out == shape["quota_raw"], (
        "the failing segment contributed lines it could not read"
    )


# --------------------------------------------------------------------------
# Task 19 — sequence parity and the prefix-hash fallback
# --------------------------------------------------------------------------

def test_a_resolution_op_forces_a_re_read_and_an_identical_hash(
    elision_fixture, opened, tmp_path,
):
    """`journal_prefix_hash` absorbs completed segments into ONE sequential
    sha256 and `hashlib` cannot restore midstate, so it cannot be computed over
    an elided prefix. Optimistic elision, re-read fallback. Production holds
    zero resolution ops, which is exactly why this needs a test.
    """
    jr = _journal()
    core = importlib.import_module("_cctally_core")
    shape = F.add_elision_resolution_op(core.APP_DIR, elision_fixture)
    _prime(jr)

    opened.clear()
    result = _rebuild(jr, target_path=str(tmp_path / "resolved.sqlite"))
    assert result.traversal["elision"]["elidedSegments"] > 0, (
        "nothing was elided, so the fallback was never exercised"
    )
    assert result.acknowledged_protocol_violations, (
        "the resolution op acknowledged nothing — its digest was rejected, "
        "which is the failure this test exists to catch"
    )
    for name in shape["elidable"]:
        assert name in opened, (
            f"{name} was elided but never re-read for the prefix digest"
        )


# --------------------------------------------------------------------------
# #834 S2 (#827) — the inode decides elision; the device corroborates
# --------------------------------------------------------------------------
#
# `summary_is_elidable` compared `(st_dev, st_ino)` as a PAIR, so a volume
# remount refused a summary that was still valid for the same physical file.
# `st_dev` is assigned when a volume is mounted rather than when a file is
# created, so a journal on an external or network volume presented every
# segment at a new device number with no file changed at all.
#
# The verdict is now `_lib_ingest_frontier.source_identity_replaced`, the single
# point of truth the Codex walks already use. A device-only change additionally
# requires a byte-identity proof of the current complete prefix, because
# `SegmentSummary` carries device, inode, size and a complete-line offset but
# nothing that distinguishes two files sharing all four. Inode numbers are
# unique only WITHIN a device, so without that proof a same-inode file on
# another volume at the same size and pinned extent would be accepted as
# unchanged and its segment skipped — a silent omission of retained data rather
# than a recomputation.

PREFIX_DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64


def _elidable(summary, **over):
    kwargs = dict(pinned_raw_extent=100, is_last=False,
                  certificate_covers=True, resolution_seen=False)
    kwargs.update(over)
    return ss.summary_is_elidable(summary, **kwargs)


def test_827_device_only_change_with_matching_prefix_reuses():
    """A remount must not discard a summary of the same physical file."""
    summary = _complete_summary(complete_prefix_sha256=PREFIX_DIGEST)
    ok, why = _elidable(
        summary, stat_identity=(99, 2), prefix_proof=lambda: PREFIX_DIGEST)
    assert ok and why == ss.REASON_OK


def test_827_device_only_change_with_differing_prefix_refuses():
    """The counterexample: identical inode, size and pinned extent, other bytes.

    Nothing in `SegmentSummary` separates this case from the one above except
    the digest, which is why the digest exists.
    """
    summary = _complete_summary(complete_prefix_sha256=PREFIX_DIGEST)
    ok, why = _elidable(
        summary, stat_identity=(99, 2), prefix_proof=lambda: OTHER_DIGEST)
    assert not ok and why == ss.REASON_IDENTITY


def test_827_device_only_change_without_a_proof_refuses():
    """No proof is not a proof. A summary written before the digest field, or a
    caller that cannot supply one, refuses rather than reusing optimistically."""
    for summary, proof in (
            (_complete_summary(complete_prefix_sha256=None),
             lambda: PREFIX_DIGEST),
            (_complete_summary(complete_prefix_sha256=PREFIX_DIGEST), None)):
        ok, why = _elidable(summary, stat_identity=(99, 2),
                            prefix_proof=proof)
        assert not ok and why == ss.REASON_IDENTITY


def test_827_inode_change_still_refuses():
    """The inode is the decision, so a changed one refuses on the same device
    and a matching prefix digest does not rescue it."""
    summary = _complete_summary(complete_prefix_sha256=PREFIX_DIGEST)
    ok, why = _elidable(
        summary, stat_identity=(1, 999), prefix_proof=lambda: PREFIX_DIGEST)
    assert not ok and why == ss.REASON_IDENTITY


def test_827_an_unchanged_identity_needs_no_proof():
    """The common path stays free: same device, same inode, no prefix read."""
    calls = []

    def _proof():
        calls.append(1)
        return PREFIX_DIGEST

    summary = _complete_summary(complete_prefix_sha256=PREFIX_DIGEST)
    ok, why = _elidable(summary, stat_identity=(1, 2), prefix_proof=_proof)
    assert ok and why == ss.REASON_OK
    assert calls == [], (
        "the prefix proof was evaluated on an unchanged identity; it must be "
        "reached only by a device-only change, or elision reads every segment "
        "it was built to skip")


def test_827_a_truncated_segment_still_refuses_on_extent():
    """A device-only change does not let a torn segment through: the extent
    check still runs, and its reason is still the one reported."""
    summary = _complete_summary(
        summarized_size=120, complete_line_covered_offset=100,
        complete_prefix_sha256=PREFIX_DIGEST)
    ok, why = _elidable(
        summary, pinned_raw_extent=120, stat_identity=(99, 2),
        prefix_proof=lambda: PREFIX_DIGEST)
    assert not ok and why == ss.REASON_EXTENT


def test_827_every_existing_refusal_reason_is_unchanged():
    """The order of the remaining checks is preserved, and each still reports
    its own reason. The module docstring records that reordering the coverage
    and extent checks is a behaviour change rather than a cleanup."""
    base = dict(stat_identity=(1, 2))
    cases = [
        (ss.REASON_RESOLUTION, _complete_summary(), dict(resolution_seen=True)),
        (ss.REASON_LAST, _complete_summary(), dict(is_last=True)),
        (ss.REASON_EXTENT, _complete_summary(summarized_size=120,
                                             complete_line_covered_offset=100),
         dict(pinned_raw_extent=120)),
        (ss.REASON_RETAINED, _complete_summary(quota_only=False), {}),
        (ss.REASON_UNCOVERED, _complete_summary(),
         dict(certificate_covers=False)),
        (ss.REASON_NO_DECODED_COUNT,
         _complete_summary(decoded_entry_count=None), {}),
    ]
    for expected, summary, over in cases:
        kwargs = dict(base)
        kwargs.update(over)
        ok, why = _elidable(summary, **kwargs)
        assert not ok and why == expected, (
            f"expected {expected}, got {why}")


def test_827_a_prefix_shorter_than_the_summary_is_not_a_proof(elision_fixture):
    """A short read raises, which the predicate treats as no proof."""
    jr = _journal()
    _rebuild(jr)
    summaries = jr.read_segment_summaries()
    name, summary = next(iter(summaries.items()))
    with pytest.raises(OSError):
        jr._complete_prefix_digest(
            name, int(summary.complete_line_covered_offset) + 4096)
