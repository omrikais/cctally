"""#973 / #1191 / #1213: how retained Codex quota history is recovered.

Each test reproduces one stored-data defect in the journal-to-cache recovery
of Codex quota observations:

  * a journaled value shadowing the raw rollout reading at the same natural
    key once the journal is replayed before the walk (#973);
  * a reading journaled at two drifted offsets of one rollout being stored
    twice by the stats rebuild's replay (#973, the pre-#970-F1 shape);
  * the post-rebuild replay/prune cycle over a relocated Codex home, where the
    prune drain deletes the rows a rebuild re-materialized and invalidates the
    coverage certificate, so every later rebuild replays them again (#1191);
  * the open-time quota recovery minting a coverage certificate over a journal
    prefix whose window attribution it never replayed (#1213).

Isolation follows tests/test_quota_journal.py and
tests/test_codex_compressed_ingest.py: ``load_script()`` reloads the siblings,
``redirect_paths`` points the data dir and journal at ``tmp_path``, and the
imported ``_no_detached_drains`` fixture keeps every Codex worker in-process.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import importlib
import json
import pathlib
import re
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402
from _codex_zstd_fixtures import token_records, write_rollout  # noqa: E402

from test_codex_prune_drain import _no_detached_drains  # noqa: F401,E402

ROLLOUT_NAME = (
    "rollout-2026-07-20T10-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff0973.jsonl")
RESET = "2026-07-15T15:00:00+00:00"
ACCOUNT = "a" * 32


def _load(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    jr = importlib.import_module("_cctally_journal")
    jl = importlib.import_module("_lib_journal")
    return ns, jr, jl


def _rebuild(jr):
    return jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"))


def _sync(ns):
    conn = ns["open_cache_db"]()
    try:
        return ns["sync_codex_cache"](conn)
    finally:
        conn.close()


def _coverage_certificate(ns):
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        return cache.load_codex_journal_coverage_certificate(conn)
    finally:
        conn.close()


def _clear_codex_derived_rows(ns):
    """Lose the cache's re-derivable Codex rows, as a cache rebuild does."""
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache._clear_codex_derived_rows(conn)
        conn.commit()
    finally:
        conn.close()


def _codex_quota_obs(jl, *, source_path, line_offset, used_percent=10.0,
                     captured_at_utc="2026-07-15T10:00:00+00:00",
                     source_root_key="root-a", logical_limit_key="limit-primary",
                     window_minutes=300, resets_at_utc=RESET, account=None):
    return jl.make_obs(
        at="2026-07-15T12:00:00Z", src="codex-quota", provider="codex",
        account=account,
        payload={
            "kind": "quota_window_snapshot",
            "source": "codex", "source_root_key": source_root_key,
            "source_path": source_path, "line_offset": line_offset,
            "captured_at_utc": captured_at_utc, "observed_slot": "primary",
            "logical_limit_key": logical_limit_key,
            "limit_id": "native-primary", "limit_name": "Primary",
            "window_minutes": window_minutes, "used_percent": used_percent,
            "resets_at_utc": resets_at_utc, "plan_type": "pro",
            "individual_limit_json": None, "reached_type": None,
            "observed_model": "gpt-5.3-codex",
        })


def _quota_rows_for_path(ns, source_path):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT line_offset, captured_at_utc, observed_slot, "
            "logical_limit_key, window_minutes, used_percent, resets_at_utc "
            "FROM quota_window_snapshots WHERE source='codex' "
            "AND source_path=? ORDER BY line_offset",
            (str(source_path),)).fetchall()
    finally:
        conn.close()


def _safe_hw(jr):
    hw = jr.journal_safe_high_water()
    return None if hw is None else (str(hw[0]), int(hw[1]))


def _coverage_state(ns, jr):
    """``(certificate valid, its covered high water, the window attribution
    cursor, the #973 recovery obligation)`` of the live cache, the
    certificate checked exactly as the rebuild's intact path checks it."""
    core = importlib.import_module("_cctally_core")
    kernel = importlib.import_module("_lib_cache_coverage")
    cache = importlib.import_module("_cctally_cache")
    snapshot = jr._read_coverage_snapshot(core.CACHE_DB_PATH)
    valid, covered = False, None
    if snapshot is not None:
        try:
            valid, _why = kernel.certificate_is_valid(
                snapshot.certificate, pinned_vector=jr.coverage_pinned_vector(),
                physical_seq=snapshot.physical_seq)
            if valid:
                raw = snapshot.certificate["coveredHighWater"]
                covered = (str(raw[0]), int(raw[1]))
        finally:
            jr._close_coverage_snapshot(snapshot)
    conn = ns["open_cache_db"]()
    try:
        cursor = cache.load_codex_window_attribution_cursor(conn)
        obligation = cache.read_codex_quota_obligation(conn)
    finally:
        conn.close()
    if cursor is not None:
        cursor = (str(cursor[0]), int(cursor[1]))
    return valid, covered, cursor, obligation


# ==========================================================================
# #973 — the raw reading at a natural key the journal already holds
# ==========================================================================

def test_973_journal_value_shadows_raw_reading_at_same_natural_key(
    tmp_path, monkeypatch,
):
    """#973: a journaled value shadows the raw rollout reading it disagrees with.

    Stored-data failure it detects: the stats rebuild replays the journal's
    quota observations into a cache that lost its Codex rows, and the rollout
    walk that follows writes its reading with `INSERT OR IGNORE` on the same
    natural key `(source, source_path, line_offset, logical_limit_key)`. When
    the journaled value differs from what the rollout line now reports, the
    journal value silently wins: the cache serves 14% for a capture instant
    whose retained rollout says 13%, and nothing ever corrects it.

    Reconstruction path: `db rebuild --db stats`'s quota replay into a cache
    without the row (its Codex rows cleared), then an ordinary `sync_codex_cache`
    walk of the plain `sessions/` rollout.
    """
    ns, jr, _jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    rollout = provider / "sessions" / "2026" / "07" / "20" / ROLLOUT_NAME
    monkeypatch.setenv("CODEX_HOME", str(provider))
    # Cut over the empty stats.db first, as production does before any Codex
    # sync, so the cutover's bootstrap carries no quota observation.
    ns["open_db"]().close()

    records = token_records(1, session_id="shadowed")
    records[2]["payload"]["info"]["rate_limits"] = {
        "limit_id": "codex", "limit_name": "codex",
        "primary": {"used_percent": 14.0, "window_minutes": 10080,
                    "resets_at": 1785150000}}
    ends = write_rollout(rollout, records)
    quota_line_offset = ends[1]
    _sync(ns)
    (journaled,) = _quota_rows_for_path(ns, rollout)
    assert journaled[0] == quota_line_offset and journaled[5] == 14.0, (
        f"setup: the first walk must journal 14% at the line's offset: {journaled}")

    # The rollout line at the same offset now reports 13% (same byte length,
    # so every offset is unchanged).
    data = rollout.read_bytes()
    assert data.count(b'"used_percent":14.0') == 1
    rollout.write_bytes(data.replace(b'"used_percent":14.0',
                                     b'"used_percent":13.0'))

    _clear_codex_derived_rows(ns)
    assert _quota_rows_for_path(ns, rollout) == []
    replay = _rebuild(jr).quota_cache_coverage
    assert replay["status"] == "recovered" and replay["replayedObservations"] >= 1, (
        f"setup: the rebuild must replay the journaled reading first: {replay}")
    _sync(ns)

    at_instant = [row for row in _quota_rows_for_path(ns, rollout)
                  if row[1] == journaled[1]]
    assert [row[5] for row in at_instant] == [13.0], (
        "the walk's raw reading must be the one stored for this capture "
        f"instant, once; the cache holds {at_instant}")


# ==========================================================================
# #973 — one reading journaled at two drifted offsets
# ==========================================================================

def test_973_drift_duplicate_reading_is_materialized_twice_by_replay(
    tmp_path, monkeypatch,
):
    """#973: a reading journaled under two offsets of one rollout is stored twice.

    Stored-data failure it detects: before #970 F1, a rollout Codex rewrote
    (offsets drifted) re-emitted every retained reading under a new offset, so
    the journal holds the same reading (captured_at, slot, limit, window,
    used_percent, resets_at) at two line offsets of one path. The rebuild's
    replay keys only on the natural key, which carries the offset, so both
    land in `quota_window_snapshots`: one physical reading counted twice in
    the Codex quota history of that identity, on every rebuild.
    """
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    source_path = "/codex/root-a/sessions/2026/07/15/rollout-drifted.jsonl"
    for line_offset in (180, 241):  # the pre-rewrite and drifted offsets
        jr.append_record(_codex_quota_obs(
            jl, source_path=source_path, line_offset=line_offset,
            used_percent=42.0))

    replay = _rebuild(jr).quota_cache_coverage
    assert replay["status"] == "recovered", (
        f"setup: the rebuild must replay the journal: {replay}")
    rows = _quota_rows_for_path(ns, source_path)
    readings = [row[1:] for row in rows]
    assert len(readings) == 1, (
        "one physical reading must be stored once for its identity; the "
        f"replay stored {rows}")


# ==========================================================================
# #1191 — the post-rebuild replay/prune cycle over a relocated root
# ==========================================================================

def test_1191_rebuild_drain_rebuild_repeats_replay(
        tmp_path, monkeypatch, capsys):
    """#1191: rebuild, prune drain, rebuild replays the same history again.

    Stored-data failure it detects: a Codex home moved (its old root no longer
    configured) leaves journaled quota observations under the old root key.
    Every stats rebuild re-materializes them; the next walk plans them as
    orphans and the prune drain deletes them again, invalidating the coverage
    certificate the rebuild minted. The next rebuild therefore finds no valid
    certificate and replays the whole retained population again, and the
    cycle repeats after every rebuild (536,141 rows for 3,052 paths, 4.1 GiB
    of writes, on the maintainer's store).
    """
    from test_source_aware_cli import _relocated_codex_store
    ns, old_key, new_key, drain = _relocated_codex_store(
        tmp_path, monkeypatch, as_of="2026-07-14T12:30:00Z")
    drain()  # the relocation's own orphans, drained long ago
    jr = sys.modules["_cctally_journal"]
    cache = sys.modules["_cctally_cache"]

    def root_rows(root_key):
        conn = ns["open_cache_db"]()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM quota_window_snapshots "
                "WHERE source='codex' AND source_root_key=?",
                (root_key,)).fetchone()[0]
        finally:
            conn.close()

    first = _rebuild(jr).quota_cache_coverage
    assert first["status"] == "recovered" and first["replayedObservations"] > 0, (
        f"setup: the first rebuild must replay the journal: {first}")
    cert_after_rebuild = _coverage_certificate(ns)
    old_rows_after_rebuild = root_rows(old_key)

    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn, maintenance="caller")
    finally:
        conn.close()
    drained = cache.run_codex_prune_drain(wait_for_requests=False)
    cert_after_drain = _coverage_certificate(ns)
    old_rows_after_drain = root_rows(old_key)

    # #973 Cycle (spec 7): rebuild -> walk -> drain -> rebuild -> rebuild.
    # Both later rebuilds are covered, replay nothing, keep the sequence and
    # write nothing to quota, occurrences, the anchor summary or the change
    # feed (counted by triggers, with a positive control below).
    _instrument_cycle_writes(ns)
    seq_before = _physical_seq(ns)
    for label in ("second", "third"):
        later = _rebuild(jr).quota_cache_coverage
        assert later["replayedObservations"] == 0, (
            f"the {label} rebuild must not replay what the first one already "
            f"materialized: {later}; certificate after rebuild "
            f"{'present' if cert_after_rebuild else 'absent'}, after drain "
            f"{'present' if cert_after_drain else 'absent'}; old-root quota rows "
            f"{old_rows_after_rebuild} after rebuild, {old_rows_after_drain} "
            f"after drain; drain={drained}; new-root rows={root_rows(new_key)}")
        assert later["status"] == "covered", later
    assert _physical_seq(ns) == seq_before
    assert _cycle_writes(ns) == 0, "a covered rebuild wrote quota state"
    _cycle_positive_control(ns)

    # The retired root's journal-only history is retained, withheld by
    # default and reachable with an explicit --root-key.
    assert root_rows(old_key) == old_rows_after_rebuild > 0
    code, out = ns["main"](["codex", "quota", "history", "--no-sync",
                            "--json"]), capsys.readouterr().out
    assert code == 0, out
    assert old_key not in {w["identity"]["sourceRootKey"]
                           for w in json.loads(out)["windows"]}
    code, out = ns["main"](["codex", "quota", "history", "--no-sync",
                            "--root-key", old_key, "--json"]), \
        capsys.readouterr().out
    assert code == 0, out
    assert {w["identity"]["sourceRootKey"]
            for w in json.loads(out)["windows"]} == {old_key}

    # Quota-only identities never make the destructive clear's preflight
    # refuse, and the clear's recovery restores the retired root's rows.
    conn = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](conn, rebuild=True, maintenance="caller")
    finally:
        conn.close()
    assert not getattr(stats, "rebuild_refused", None), stats
    assert not getattr(stats, "prune_refused", None), stats
    _rebuild(jr)
    assert root_rows(old_key) == old_rows_after_rebuild


#: #973 A2-5/A2-8: every table of the occurrence store counts, so a write
#: to its placements, owed domains or dictionaries is a write too.
_CYCLE_TABLES = ("quota_window_snapshots", "codex_quota_occurrences",
                 "codex_quota_placements", "codex_quota_dirty_domains",
                 "codex_quota_domains", "codex_quota_identities",
                 "codex_quota_limit_keys", "codex_quota_segments",
                 "codex_quota_file_identities",
                 "codex_reset_anchor_evidence", "quota_window_change_log")


def _instrument_cycle_writes(ns):
    conn = ns["open_cache_db"]()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t1191_writes "
                     "(id INTEGER PRIMARY KEY CHECK (id = 1), n INTEGER)")
        conn.execute("INSERT OR REPLACE INTO t1191_writes VALUES (1, 0)")
        for table in _CYCLE_TABLES:
            for event in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(
                    f"CREATE TRIGGER IF NOT EXISTS t1191_{table}_{event} "
                    f"AFTER {event} ON {table} BEGIN "
                    "UPDATE t1191_writes SET n = n + 1 WHERE id = 1; END")
        conn.commit()
    finally:
        conn.close()


def _cycle_writes(ns):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT n FROM t1191_writes WHERE id = 1").fetchone()[0]
    finally:
        conn.close()


def _cycle_positive_control(ns):
    """The triggers count: one UPDATE of a quota row is seen (with the change
    feed's own entry for it), then rolled back."""
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE quota_window_snapshots SET used_percent = "
                     "used_percent WHERE rowid = (SELECT MIN(rowid) FROM "
                     "quota_window_snapshots)")
        assert conn.execute(
            "SELECT n FROM t1191_writes WHERE id = 1").fetchone()[0] >= 1
        conn.rollback()
    finally:
        conn.close()


def _physical_seq(ns):
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute("SELECT value FROM cache_meta WHERE "
                           "key='codex_physical_mutation_seq'").fetchone()
        return None if row is None else int(row[0])
    finally:
        conn.close()


# ==========================================================================
# #1213 — open-time recovery and the window attributions
# ==========================================================================

def test_1213_open_time_recovery_replays_window_attributions(
    tmp_path, monkeypatch,
):
    """#1213: open-time quota recovery certifies attributions it never replayed.

    Stored-data failure it detects: `recover_quota_cache_from_journal` (the
    open-time reconciliation's cache recovery) collects only file-account ops
    and quota observations, never `codex_window_attribution` records, yet it
    mints the coverage certificate whose families include
    `codex_window_attributions`. The operator's durable assertion about which
    account owns a quota window is then missing from the cache while the
    certificate tells every later rebuild that the prefix is materialized, so
    the rebuild skips the replay that would restore it and the projection
    silently omits the attribution.
    """
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()  # a fresh cache: no attribution row
    jr.append_record(_codex_quota_obs(
        jl, source_path="/codex/root-a/rollout.jsonl", line_offset=10,
        used_percent=42.0, window_minutes=10080))
    assertion = jl.make_codex_window_attribution(
        at="2026-07-15T12:30:00Z", account_key=ACCOUNT,
        source_root_key="root-a", logical_limit_key="limit-primary",
        observed_slot="primary", window_minutes=10080,
        raw_resets_at_utc=[RESET], canonical_resets_at_utc=RESET)
    jr.append_record(assertion)

    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["replayedObservations"] >= 1, (
        f"setup: the recovery must replay the covered observation: {coverage}")

    conn = ns["open_cache_db"]()
    try:
        attributions = conn.execute(
            "SELECT op_id, account_key FROM codex_window_attributions "
            "WHERE retracted_by_op_id IS NULL").fetchall()
    finally:
        conn.close()
    # B1 (spec 8.2): the exact assertion, a valid certificate and the safe
    # cursor together; a missing certificate is no longer an acceptable way
    # out, because the recovery owes the attribution, not only honesty.
    assert attributions == [(assertion["id"], ACCOUNT)], (
        "the open-time recovery did not materialize the journaled window "
        f"attribution: attributions={attributions}, coverage={coverage}")
    valid, covered, cursor, _obligation = _coverage_state(ns, jr)
    assert valid and covered == _safe_hw(jr), (
        f"no valid certificate through the safe high water: covered={covered}")
    assert cursor == _safe_hw(jr), (
        f"the attribution cursor is not the safe high water: {cursor}")


# ==========================================================================
# #973 T2 — the occurrence store and the materializer
# ==========================================================================

DRIFTED = "/codex/root-a/sessions/2026/07/15/rollout-drifted.jsonl"


def _apply(ns, jr, records, coordinates=None):
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        jr._apply_quota_records(conn, records, quiet=True,
                                coordinates=coordinates)
        conn.commit()
    finally:
        conn.close()


def _stored(conn, *, path=None, kind=None, placement=None):
    """The decoded occurrence store (#973 A2-5: compact occurrences with
    their placements apart), each as a dict, optionally narrowed."""
    store = importlib.import_module("_lib_codex_quota_store")
    out = []
    for item in store.read_occurrences(conn):
        o = item["occurrence"]
        row = {"occurrence_id": o.occurrence_id, "kind": o.kind,
               "domain": o.domain, "source_root_key": o.identity[0],
               "source_path": o.identity[1], "line_offset": o.key[0],
               "logical_limit_key": o.key[1],
               "coord_segment": None if o.coordinate is None
               else o.coordinate[0],
               "coord_offset": None if o.coordinate is None
               else o.coordinate[1],
               "placement": item["placement"], "payload": dict(o.payload),
               "class_digest": o.cls.digest(),
               "file_identities": item["file_identities"]}
        if ((path is None or row["source_path"] == path)
                and (kind is None or row["kind"] == kind)
                and (placement is None or row["placement"] == placement)):
            out.append(row)
    return out


def _occurrences(ns, source_path):
    conn = ns["open_cache_db"]()
    try:
        return sorted(
            (r["occurrence_id"], r["kind"], r["line_offset"], r["placement"],
             r["coord_segment"]) for r in _stored(conn, path=source_path))
    finally:
        conn.close()


def _drifted_pair(jl):
    return [jl.prepare_record(_codex_quota_obs(
        jl, source_path=DRIFTED, line_offset=offset, used_percent=42.0))
        for offset in (180, 241)]


def test_973_drift_duplicate_is_placed_once_in_any_arrival_order(
    tmp_path, monkeypatch,
):
    """Detects (stored data): one physical reading journaled at two drifted
    offsets stored twice, or stored at a key that depends on which record
    arrived first, or changed by replaying the same records again, or left
    with another canonical reset label than the reading alone gets (P5).

    Both arrival orders end in one row at the smaller offset, the later
    offset is its alias, its label is the lone reading's, and a replay makes
    no change at all (no row write, no sequence bump)."""
    def _label_and_seq(ns):
        conn = ns["open_cache_db"]()
        try:
            label = conn.execute(
                "SELECT canonical_resets_at_utc FROM quota_window_snapshots "
                "WHERE source_path = ?", (DRIFTED,)).fetchall()
            seq = conn.execute(
                "SELECT value FROM cache_meta "
                "WHERE key = 'codex_physical_mutation_seq'").fetchone()
            return label, seq
        finally:
            conn.close()

    ns, jr, jl = _load(tmp_path / "alone", monkeypatch)
    ns["open_cache_db"]().close()
    _apply(ns, jr, [_drifted_pair(jl)[0]], [("2026-07.jsonl", 100)])
    alone_label, _seq = _label_and_seq(ns)
    assert alone_label and alone_label[0][0] is not None

    results = []
    for order in ((0, 1), (1, 0)):
        ns, jr, jl = _load(tmp_path / f"order-{order[0]}", monkeypatch)
        ns["open_cache_db"]().close()
        pair = _drifted_pair(jl)
        coordinates = [("2026-07.jsonl", 100), ("2026-07.jsonl", 900)]
        for index in order:
            _apply(ns, jr, [pair[index]], [coordinates[index]])
        rows = _quota_rows_for_path(ns, DRIFTED)
        placed = [(kind, offset, placement)
                  for _id, kind, offset, placement, _seg
                  in _occurrences(ns, DRIFTED)]
        label, seq = _label_and_seq(ns)
        assert label == alone_label, "dedupe moved the canonical reset label"
        conn = ns["open_cache_db"]()
        try:
            conn.execute("BEGIN IMMEDIATE")
            before = conn.total_changes
            jr._apply_quota_records(conn, pair, quiet=True,
                                    coordinates=coordinates)
            assert conn.total_changes == before, "a replay wrote rows"
            conn.commit()
        finally:
            conn.close()
        assert _label_and_seq(ns) == (label, seq)
        assert _quota_rows_for_path(ns, DRIFTED) == rows, "a replay changed rows"
        assert [(k, o, p) for _i, k, o, p, _s in _occurrences(ns, DRIFTED)] == placed
        results.append((rows, placed))
    assert results[0] == results[1]
    rows, placed = results[0]
    assert [row[0] for row in rows] == [180]
    assert placed == [("obs", 180, "counted"), ("obs", 241, "alias")]


def test_973_held_obligation_indexes_occurrences_without_materializing(
    tmp_path, monkeypatch,
):
    """Detects (install/upgrade): an upgraded store whose first journal
    application materializes placement over quota rows no occurrence explains
    yet. While the recovery obligation is held the occurrences are indexed and
    no quota row is written (C9). They are stored `unplaced`, which is how
    the obligation's indexing finds the domains it still owes (T3)."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache.arm_codex_quota_obligation(conn, "upgrade")
        conn.commit()
    finally:
        conn.close()
    _apply(ns, jr, _drifted_pair(jl))
    assert _quota_rows_for_path(ns, DRIFTED) == []
    assert [row[1:4] for row in _occurrences(ns, DRIFTED)] == [
        ("obs", 180, "unplaced"), ("obs", 241, "unplaced")]


@pytest.mark.parametrize("state", ["pending", "skipped"])
def test_973_placement_inactive_runs_the_pre_placement_path_untouched(
    tmp_path, monkeypatch, state,
):
    """Detects (install/upgrade): a store whose 062 is pending, failed or
    skipped reading or writing the occurrence tables (C12). Every statement
    the applier issues is traced; none names them, and the rows are main's
    first-arrival INSERT OR IGNORE result (both drifted offsets)."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        if state == "pending":
            conn.execute("DELETE FROM schema_migrations WHERE name = ?",
                         ("062_codex_quota_occurrences",))
        else:
            conn.execute(
                "INSERT INTO schema_migrations_skipped (name, skipped_at_utc, "
                "reason) VALUES (?, '2026-07-15T00:00:00Z', 'test')",
                ("062_codex_quota_occurrences",))
        conn.commit()
        statements = []
        conn.set_trace_callback(statements.append)
        conn.execute("BEGIN IMMEDIATE")
        jr._apply_quota_records(conn, _drifted_pair(jl), quiet=True)
        conn.commit()
        conn.set_trace_callback(None)
    finally:
        conn.close()
    table = re.compile(
        r"\b(?:FROM|INTO|UPDATE|JOIN)\s+codex_quota_(?:occurrences|reread_debt)\b",
        re.IGNORECASE)
    touched = [sql for sql in statements if table.search(sql)]
    assert statements and touched == []
    assert [row[0] for row in _quota_rows_for_path(ns, DRIFTED)] == [180, 241]


def test_973_sentinel_stamp_under_an_unattributed_decision_is_no_conflict(
    tmp_path, monkeypatch, capsys,
):
    """Detects (accuracy): an observation stamped with the `unattributed`
    sentinel reported as an attribution conflict against a decision that
    also says unattributed (spec 5.12), which trains users to ignore the
    real conflict line."""
    ns, _jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")

    class Unattributed:
        def resolve(self, _record):
            return True, None

    record = jl.prepare_record(jl.make_obs(
        at="2026-07-15T12:00:00Z", src="codex-quota", provider="codex",
        account="unattributed",
        payload=_codex_quota_obs(jl, source_path=DRIFTED,
                                 line_offset=180)["payload"]))
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        occ = store.occurrence_from_obs(
            record, ("2026-07.jsonl", 0), store.DomainResolver(conn))
        store.apply_occurrences(conn, [occ], decisions=Unattributed())
        conn.commit()
        account = conn.execute(
            "SELECT account_key FROM quota_window_snapshots "
            "WHERE source_path = ?", (DRIFTED,)).fetchall()
    finally:
        conn.close()
    assert account == [(None,)]
    assert "attribution conflict" not in capsys.readouterr().err


def test_973_a_new_class_sharing_an_instant_takes_the_fast_path(
    tmp_path, monkeypatch,
):
    """Detects (machine safety): a new reading class at a free key that only
    SHARES its instant key with other observations re-placing its whole
    domain. Spec 5.7 makes that arrival constant work; re-placing instead
    decodes every occurrence of the rollout per batch, so a rebuild's peak
    memory grew with the largest rollout (about a kilobyte per retained
    reading) and its work with the square of it. A transition on the instant
    still re-places, because its match reads the whole instant group."""
    ns, _jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    kernel = importlib.import_module("_lib_codex_quota_recovery")

    class Unattributed:
        def resolve(self, _record):
            return True, None

    placed = []
    real_place = kernel.place
    monkeypatch.setattr(kernel, "place", lambda domain, occs: (
        placed.append(domain), real_place(domain, occs))[1])
    conn = ns["open_cache_db"]()
    try:
        domains = store.DomainResolver(conn)
        for offset, used in ((180, 13.0), (241, 14.0), (302, 13.0)):
            record = jl.prepare_record(_codex_quota_obs(
                jl, source_path=DRIFTED, line_offset=offset,
                used_percent=used))
            conn.execute("BEGIN IMMEDIATE")
            store.apply_occurrences(
                conn, [store.occurrence_from_obs(
                    record, ("2026-07.jsonl", offset), domains)],
                decisions=Unattributed())
            conn.commit()
        stored = sorted((r["line_offset"], r["placement"])
                        for r in _stored(conn, path=DRIFTED))
    finally:
        conn.close()
    assert placed == []
    assert stored == [(180, "counted"), (241, "counted"), (302, "alias")]
    assert [row[0] for row in _quota_rows_for_path(ns, DRIFTED)] == [180, 241]


def test_973_a_deferral_that_cannot_fit_writes_nothing(
    tmp_path, monkeypatch,
):
    """#973 FR1 (F9). Detects (machine safety): a bounded writer whose
    remaining transaction budget cannot hold even the deferral of what it
    was handed storing every occurrence owed anyway, so the transaction
    changes several times its C8 budget. Expected: nothing is written and
    the writer is told to commit and continue with fewer."""
    ns, _jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    conn = ns["open_cache_db"]()
    raised = None
    try:
        domains = store.DomainResolver(conn)
        occs = [store.occurrence_from_obs(jl.prepare_record(_codex_quota_obs(
            jl, source_path=DRIFTED, line_offset=offset,
            used_percent=float(offset % 97))), ("2026-07.jsonl", offset), domains)
            for offset in range(180, 180 + 61 * 20, 61)]
        conn.execute("BEGIN IMMEDIATE")
        base = conn.total_changes
        try:
            store.apply_occurrences(conn, occs, decisions=None,
                                    defer_on_overflow=True, change_budget=10)
        except Exception as exc:  # noqa: BLE001 — the type is asserted
            raised = exc
        spent = conn.total_changes - base
        conn.rollback()
    finally:
        conn.close()
    assert spent <= 10, f"the deferral changed {spent} rows (budget 10)"
    assert type(raised).__name__ == "DeferralOverflow", raised


def test_973_deleting_one_spelling_reowes_its_shared_archive_domain(
    tmp_path, monkeypatch,
):
    """#973 FR1 (F10). Detects (stored data): a file reset deleting one
    spelling of a rollout whose archived and dated spellings share a domain
    without owing that domain's placement, so a reading the deleted
    spelling held counted stays uncounted (its surviving alias is never
    promoted) and the stored rows go stale. Expected: the domain is owed
    while it still holds occurrences."""
    ns, _jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    name = "rollout-2026-07-20T10-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001.jsonl"
    dated = f"/codex/home/sessions/2026/07/20/{name}"
    archived = f"/codex/home/archived_sessions/{name}"

    class Unattributed:
        def resolve(self, _record):
            return True, None

    conn = ns["open_cache_db"]()
    try:
        domains = store.DomainResolver(conn)
        occs = [store.occurrence_from_obs(jl.prepare_record(_codex_quota_obs(
            jl, source_path=path, source_root_key="home", line_offset=180,
            used_percent=12.0)), ("2026-07.jsonl", index), domains)
            for index, path in enumerate((archived, dated))]
        assert occs[0].domain == occs[1].domain
        conn.execute("BEGIN IMMEDIATE")
        store.apply_occurrences(conn, occs, decisions=Unattributed())
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_quota_dirty_domains").fetchone() == (0,)
        conn.execute("BEGIN IMMEDIATE")
        store.delete_path_occurrences(conn, archived)
        conn.commit()
        remaining, owed = conn.execute(
            "SELECT (SELECT COUNT(*) FROM codex_quota_occurrences), "
            "(SELECT COUNT(*) FROM codex_quota_dirty_domains)").fetchone()
    finally:
        conn.close()
    assert remaining == 1
    assert owed == 1, "the shared domain lost an occurrence and is not owed"


def test_973_busy_recovery_admission_yields_without_replay(
    tmp_path, monkeypatch,
):
    """#973 FR1 (F4). Detects (machine safety): a held recovery whose
    admission meets lock contention running a full journal replay anyway,
    uncounted and unthrottled, so a hook storm repeats the most expensive
    pass on every contended tick. Expected: the pass yields (`locksBusy`)
    and reads nothing; the next uncontended driver completes it."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_path="/codex/root-a/rollout.jsonl", line_offset=10))
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"] is True
    _clear_codex_derived_rows(ns)  # arms the obligation (destructive clear)
    assert _coverage_state(ns, jr)[3]["reason"] == "destructiveClear"
    real = jr._with_admission_flocks
    calls = []

    def contended(fn, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return jr._LOCKS_BUSY
        return real(fn, **kwargs)

    monkeypatch.setattr(jr, "_with_admission_flocks", contended)
    reads = _journal_reads(monkeypatch, jr)
    busy = jr.recover_quota_cache_from_journal(quiet=True)
    assert calls, "the contention injector never fired"
    assert (busy["complete"], (busy["remainder"] or {}).get("reason")) == (
        False, "locksBusy"), busy
    assert reads["lines"] == [] and reads["applied"] == [], (
        "a contended admission replayed the journal")
    assert _coverage_state(ns, jr)[3]["reason"] == "destructiveClear"
    done = jr.recover_quota_cache_from_journal(quiet=True)
    assert done["complete"] is True, done
    assert _coverage_state(ns, jr)[3] is None


def test_973_fold_catch_up_overflow_splits_and_never_arms(
    tmp_path, monkeypatch,
):
    """#973 FR1 (F2). Detects (machine safety): the fold catch-up answering
    a unit that does not fit its transaction by arming the store-wide
    recovery obligation, which withholds every root's quota and turns every
    later walk into reread debt. Expected: the unit is rolled back and
    retried smaller, nothing is armed, and the catch-up converges."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    cache = importlib.import_module("_cctally_cache")
    ns["open_cache_db"]().close()
    path = "/codex/root-a/rollout-catch-up.jsonl"
    jr.append_records([_codex_quota_obs(
        jl, source_path=path, line_offset=100 + index * 50,
        captured_at_utc=f"2026-07-15T10:{index:02d}:00+00:00",
        used_percent=float(index)) for index in range(3)])
    armed = _a3b_arms(monkeypatch)
    real_apply = jr._apply_quota_records
    fired = []

    def overflow_once(conn, records, **kwargs):
        if not fired and len(records) > 1:
            fired.append(len(records))
            raise store.PlacementOverflow("injected")
        return real_apply(conn, records, **kwargs)

    monkeypatch.setattr(jr, "_apply_quota_records", overflow_once)
    conn = ns["open_cache_db"]()
    try:
        outcome = cache.catch_up_codex_quota_fold(conn)
    finally:
        conn.close()
    assert fired, "the overflow injector never fired"
    assert armed == [], "a unit's size armed the store-wide obligation"
    assert outcome == "advanced", outcome
    assert [row[5] for row in _quota_rows_for_path(ns, path)] == [
        0.0, 1.0, 2.0]


@pytest.mark.parametrize("fence_moves", [False, True])
def test_973_change_ledger_prune_commits_in_bounded_batches(
    tmp_path, monkeypatch, fence_moves,
):
    """#973 FR1 (P-1). Detects (machine safety): the change-ledger prune
    deleting the whole consumed prefix in one transaction (1.8 million
    changes and a 453 MiB `cache.db-wal` on a production-scale store).
    Expected: ascending batches, each its own transaction within C8 under
    the same fences; the certificate is stored with the last batch, and a
    fence that moves part-way stops the prune with no certificate."""
    ns, _jr, _jl = _load(tmp_path, monkeypatch)
    quota = importlib.import_module("_cctally_quota")
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    core = importlib.import_module("_cctally_core")
    conn = ns["open_cache_db"]()
    try:
        conn.executemany(
            "INSERT INTO quota_window_change_log(op) VALUES ('insert')",
            [()] * 1000)
        conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) "
                     "VALUES ('codex_physical_mutation_seq', '1')")
        conn.commit()
        (high,) = conn.execute(
            "SELECT MAX(seq) FROM quota_window_change_log").fetchone()
    finally:
        conn.close()
    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", _A3B_MAX)
    txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    if fence_moves:
        real_seq = quota.codex_physical_mutation_seq
        reads = []

        def moving(c):
            reads.append(1)
            return real_seq(c) + (1 if len(reads) > 1 else 0)

        monkeypatch.setattr(quota, "codex_physical_mutation_seq", moving)
    outcome = quota._store_codex_quota_projection_certificate(
        sequence=1, signatures={}, prune_ledger_through=high,
        expected_ledger_high=high)
    conn = ns["open_cache_db"]()
    try:
        (left,) = conn.execute(
            "SELECT COUNT(*) FROM quota_window_change_log").fetchone()
        certificate = conn.execute(
            "SELECT 1 FROM cache_meta WHERE key = ?",
            (quota._DASHBOARD_PROJECTION_CERTIFICATE_KEY,)).fetchone()
    finally:
        conn.close()
    assert txn.deltas and max(txn.deltas) <= _A3B_MAX, (
        f"a prune transaction changed {max(txn.deltas)} rows (C8 {_A3B_MAX})")
    if fence_moves:
        assert outcome == "fenced"
        assert 0 < left < 1000, "the prune did not stop part-way"
        assert certificate is None
    else:
        assert outcome == "stored"
        assert left == 0 and certificate is not None


def test_973_walk_places_its_rows_as_journaled_occurrences(
    tmp_path, monkeypatch,
):
    """Detects (stored data): the rollout walk writing quota rows that no
    occurrence explains once placement is active, so a later placement could
    neither alias nor correct them (the interim walk bridge). Each walked row
    is the `obs` occurrence of the record the walk journaled, with its
    journal coordinate, and a second walk changes nothing."""
    ns, _jr, _jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    rollout = provider / "sessions" / "2026" / "07" / "20" / ROLLOUT_NAME
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    records = token_records(1, session_id="walked")
    records[2]["payload"]["info"]["rate_limits"] = {
        "limit_id": "codex", "limit_name": "codex",
        "primary": {"used_percent": 14.0, "window_minutes": 10080,
                    "resets_at": 1785150000}}
    write_rollout(rollout, records)
    _sync(ns)
    rows = _quota_rows_for_path(ns, rollout)
    occurrences = _occurrences(ns, str(rollout))
    assert len(rows) == 1 and [row[5] for row in rows] == [14.0]
    assert [(kind, placement) for _i, kind, _o, placement, _s in occurrences] == [
        ("obs", "counted")]
    assert occurrences[0][4] is not None, "the journal coordinate is retained"
    _sync(ns)
    assert _quota_rows_for_path(ns, rollout) == rows
    assert _occurrences(ns, str(rollout)) == occurrences


# ==========================================================================
# #1213 / #973 T3 — the shared recovery leg (spec 5.11, 8.2 B2-B7)
# ==========================================================================

def _window_assertion(jl, *, at="2026-07-15T12:30:00Z", account=ACCOUNT):
    return jl.make_codex_window_attribution(
        at=at, account_key=account, source_root_key="root-a",
        logical_limit_key="limit-primary", observed_slot="primary",
        window_minutes=10080, raw_resets_at_utc=[RESET],
        canonical_resets_at_utc=RESET)


def _window_retraction(jl, *, targets, at="2026-07-15T13:00:00Z"):
    return jl.make_codex_window_attribution_retract(
        at=at, account_key=ACCOUNT, source_root_key="root-a",
        logical_limit_key="limit-primary", observed_slot="primary",
        window_minutes=10080, raw_resets_at_utc=[RESET],
        canonical_resets_at_utc=RESET, retracted_assertion_ids=list(targets))


def _attributions(ns):
    conn = ns["open_cache_db"]()
    try:
        return sorted(conn.execute(
            "SELECT op_id, account_key, retracted_by_op_id "
            "FROM codex_window_attributions").fetchall())
    finally:
        conn.close()


def _append_raw(jr, payload: bytes):
    core = importlib.import_module("_cctally_core")
    segment = jr.list_segments()[-1]
    with open(core.JOURNAL_DIR / segment, "ab") as handle:
        handle.write(payload)
    return segment, (core.JOURNAL_DIR / segment).stat().st_size


def _occurrence_record(jl, *, line_offset=180, used_percent=13.0, version=None):
    quota = dict(_codex_quota_obs(
        jl, source_path="/codex/root-a/r.jsonl", line_offset=line_offset,
        used_percent=used_percent)["payload"])
    record = jl.make_codex_quota_occurrence(
        occurrence="evidence", domain='["root-a","/codex/root-a/r.jsonl"]',
        quota=quota, account=None,
        certificate={"complete": True, "unique": True, "reason": None,
                     "fingerprint": "fp-1"})
    if version is not None:
        record["payload"]["version"] = version
    return record


def test_1213_b2_assert_retract_reassert_lands_in_journal_order(
    tmp_path, monkeypatch,
):
    """B2. Detects (stored data): a recovery that drops a retraction or
    applies attribution records out of journal order, leaving a retracted
    assertion active (the operator's withdrawal silently undone) or a distinct
    reassertion swallowed by the earlier tombstone."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()  # a cold cache
    first = _window_assertion(jl)
    jr.append_record(first)
    retraction = _window_retraction(jl, targets=[first["id"]])
    jr.append_record(retraction)

    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    assert _attributions(ns) == [(first["id"], ACCOUNT, retraction["id"])]

    again = _window_assertion(jl, at="2026-07-15T14:00:00Z")
    assert again["id"] != first["id"]
    jr.append_record(again)
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    assert _attributions(ns) == sorted([
        (first["id"], ACCOUNT, retraction["id"]), (again["id"], ACCOUNT, None)])
    valid, covered, cursor, _ = _coverage_state(ns, jr)
    assert valid and covered == cursor == _safe_hw(jr)


def test_1213_b3_a_torn_tail_is_never_covered(tmp_path, monkeypatch):
    """B3. Detects (stored data): a certificate or cursor placed inside an
    unterminated suffix, so the record the next append's tail repair writes at
    that point is treated as consumed and never applied."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    first = _window_assertion(jl)
    jr.append_record(first)
    complete_end = tuple(jr.journal_high_water())
    torn = _append_raw(jr, b'{"t":"op","torn":')
    assert torn[1] > complete_end[1]
    assert _safe_hw(jr) == complete_end

    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    assert _attributions(ns) == [(first["id"], ACCOUNT, None)]
    valid, covered, cursor, _ = _coverage_state(ns, jr)
    assert (valid, covered, cursor) == (True, complete_end, complete_end), (
        "every coordinate must stop at the last complete line before the "
        f"torn suffix: covered={covered}, cursor={cursor}")

    second = _window_assertion(jl, at="2026-07-15T15:30:00Z")
    jr.append_record(second)  # repairs the torn tail, then appends
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    assert _attributions(ns) == sorted([
        (first["id"], ACCOUNT, None), (second["id"], ACCOUNT, None)])
    valid, covered, cursor, _ = _coverage_state(ns, jr)
    assert valid and covered == cursor == _safe_hw(jr)


def test_1213_b4_attribution_failure_keeps_both_obligations_until_a_retry(
    tmp_path, monkeypatch,
):
    """B4. Detects (stored data): an attribution write failure that still
    mints a certificate, advances the attribution cursor or clears either
    obligation, so the omitted attribution is never replayed; and a
    cache-skipping rebuild (`db rederive`, `db journal-repair`) clearing the
    stats flag of a recovery it never ran."""
    from test_quota_journal import _arm_reconciliation
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_path="/codex/root-a/rollout.jsonl", line_offset=10,
        window_minutes=10080))
    first = _window_assertion(jl)
    jr.append_record(first)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"] is True
    first_cursor = _coverage_state(ns, jr)[2]
    assert first_cursor == _safe_hw(jr)

    second = _window_assertion(jl, at="2026-07-15T14:00:00Z")
    jr.append_record(second)
    _clear_codex_derived_rows(ns)  # arms the obligation (destructive clear)
    assert _coverage_state(ns, jr)[3]["reason"] == "destructiveClear"

    real_apply = jr._apply_window_attribution_records
    fired = []

    def boom(*_args, **_kwargs):
        fired.append(1)
        raise jr.CodexWindowAttributionReplayFailed("injected")

    monkeypatch.setattr(jr, "_apply_window_attribution_records", boom)
    result = _rebuild(jr)
    assert fired, "the injector never fired"
    coverage = result.quota_cache_coverage
    assert (coverage["status"], coverage["complete"],
            coverage["remainder"]["reason"]) == (
        "failed", False, "attributionReplayFailed")
    assert result.stats_quota_projection_incomplete is True
    # #973 A2-3: the failure is deterministic, so the recovery parked; an
    # automatic retry reads nothing, and an explicit one fails the same way.
    parked = jr.recover_quota_cache_from_journal(quiet=True)
    assert (parked["status"], parked["remainder"]["reason"]) == (
        "incomplete", "recoveryParked")
    direct = jr.recover_quota_cache_from_journal(quiet=True, explicit=True)
    assert (direct["status"], direct["complete"],
            direct["remainder"]["reason"]) == (
        "failed", False, "attributionReplayFailed")
    valid, _covered, cursor, obligation = _coverage_state(ns, jr)
    assert not valid, "a certificate was minted over the failed prefix"
    assert cursor == first_cursor, "the attribution cursor advanced"
    assert obligation is not None and obligation["reason"] == "destructiveClear"
    assert _attributions(ns) == [(first["id"], ACCOUNT, None)], (
        "the prefix must be preserved and the failed record absent")

    # A cache-skipping rebuild carries both forward unchanged.
    state_before = _raw_projection_state()
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="rederive-apply"),
                           update_quota_cache=False)
    assert _raw_projection_state() == state_before and state_before[0] == 1
    assert _coverage_state(ns, jr)[3] == obligation

    # An armed retry succeeds: open-time recovery completes, mints, clears,
    # once the inputs it parked over are repaired (a changed binary).
    monkeypatch.setattr(jr, "_apply_window_attribution_records", real_apply)
    monkeypatch.setattr(cache, "codex_quota_recovery_inputs",
                        lambda: "repaired")
    _arm_reconciliation(monkeypatch)
    ns["open_db"]().close()
    valid, covered, cursor, obligation = _coverage_state(ns, jr)
    assert obligation is None
    assert valid and covered == cursor == _safe_hw(jr)
    assert _attributions(ns) == sorted([
        (first["id"], ACCOUNT, None), (second["id"], ACCOUNT, None)])
    assert _raw_projection_state()[0] == 0


def _raw_projection_state():
    import sqlite3
    core = importlib.import_module("_cctally_core")
    conn = sqlite3.connect(str(core.DB_PATH))
    try:
        return conn.execute(
            "SELECT incomplete, target_version, recovery_target_json "
            "FROM stats_quota_projection_state WHERE id = 1").fetchone()
    finally:
        conn.close()


@pytest.mark.parametrize("population", ["attribution", "occurrence"])
def test_1213_b5_absent_cache_owes_every_population(
    tmp_path, monkeypatch, population,
):
    """B5. Detects (stored data): a journal whose only cache-bound records
    are window attributions or occurrence records reported as a complete
    recovery while no cache exists, so the open-time reconciliation clears
    its flag and the records are never materialized."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    core = importlib.import_module("_cctally_core")
    if population == "attribution":
        jr.append_record(_window_assertion(jl))
    else:
        record = _occurrence_record(jl)
        occ, reason = store.occurrence_from_record(record, ("seg", 0))
        assert occ is not None and reason is None, "setup: admissible record"
        assert jr.append_record(record, dedupe_codex_quota=True)
    assert not core.CACHE_DB_PATH.exists()
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is False
    assert coverage["remainder"]["reason"] == "cacheAbsent"


def test_1213_b6_an_explicit_unsafe_high_water_is_normalized(
    tmp_path, monkeypatch,
):
    """B6. Detects (stored data): a pinned recovery that certifies a
    boundary inside the following record, so that record is later treated
    as covered and never applied."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    first = _window_assertion(jl)
    jr.append_record(first)
    first_end = tuple(jr.journal_high_water())
    second = _window_assertion(jl, at="2026-07-15T14:00:00Z")
    jr.append_record(second)
    inside = (first_end[0], first_end[1] + 5)
    assert inside[1] < jr.journal_high_water()[1]

    coverage = jr.recover_quota_cache_from_journal(inside, quiet=True)
    assert coverage["complete"] is True, coverage
    assert _attributions(ns) == [(first["id"], ACCOUNT, None)]
    valid, covered, cursor, _ = _coverage_state(ns, jr)
    assert (valid, covered, cursor) == (True, first_end, first_end)

    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"] is True
    assert _attributions(ns) == sorted([
        (first["id"], ACCOUNT, None), (second["id"], ACCOUNT, None)])
    valid, covered, cursor, _ = _coverage_state(ns, jr)
    assert valid and covered == cursor == _safe_hw(jr)


_MUTATION_TABLES = ("quota_window_snapshots", "codex_window_attributions",
                    "codex_quota_occurrences", "codex_quota_placements",
                    "codex_quota_dirty_domains", "codex_quota_domains",
                    "codex_quota_identities", "codex_quota_limit_keys",
                    "codex_quota_segments", "codex_quota_file_identities",
                    "codex_quota_reread_debt", "cache_meta")


def _instrument_mutations(ns, tables=None):
    """Count every row write to the recovery's families (or ``tables``) from
    now on."""
    conn = ns["open_cache_db"]()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t973_changes "
                     "(id INTEGER PRIMARY KEY CHECK (id = 1), n INTEGER)")
        conn.execute("INSERT OR REPLACE INTO t973_changes VALUES (1, 0)")
        for table in tables or _MUTATION_TABLES:
            for event in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(
                    f"CREATE TRIGGER IF NOT EXISTS t973_{table}_{event} "
                    f"AFTER {event} ON {table} BEGIN "
                    "UPDATE t973_changes SET n = n + 1 WHERE id = 1; END")
        conn.commit()
    finally:
        conn.close()


def _mutations(ns, *, reset=False):
    conn = ns["open_cache_db"]()
    try:
        (count,) = conn.execute(
            "SELECT n FROM t973_changes WHERE id = 1").fetchone()
        if reset:
            conn.execute("UPDATE t973_changes SET n = 0 WHERE id = 1")
            conn.commit()
        return count
    finally:
        conn.close()


def _ownership(ns):
    conn = ns["open_cache_db"]()
    try:
        return (
            conn.execute("SELECT source_path, line_offset, account_key "
                         "FROM quota_window_snapshots WHERE source='codex' "
                         "ORDER BY source_path, line_offset").fetchall(),
            conn.execute("SELECT op_id, account_key FROM "
                         "codex_window_attributions WHERE retracted_by_op_id "
                         "IS NULL ORDER BY op_id").fetchall())
    finally:
        conn.close()


def test_1213_b7_a_covered_rebuild_after_open_time_recovery_writes_nothing(
    tmp_path, monkeypatch,
):
    """B7. Detects (machine safety, stored data): a stats rebuild after an
    open-time recovery replaying the whole quota history again (the
    certificate did not cover what the recovery applied), or moving the
    window's sole owner."""
    from test_quota_journal import _arm_reconciliation
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_db"]().close()  # a current-epoch index, as on any live install
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_path="/codex/root-a/rollout.jsonl", line_offset=10,
        window_minutes=10080, account=ACCOUNT))
    owner = _window_assertion(jl)
    jr.append_record(owner)
    _clear_codex_derived_rows(ns)
    _arm_reconciliation(monkeypatch)
    ns["open_db"]().close()  # the open-time recovery
    rows, active = _ownership(ns)
    assert [row[2] for row in rows] == [ACCOUNT] and active == [
        (owner["id"], ACCOUNT)], "setup: the recovery restores the sole owner"
    assert _coverage_state(ns, jr)[3] is None

    _instrument_mutations(ns)
    coverage = _rebuild(jr).quota_cache_coverage
    assert coverage["status"] == "covered", coverage
    assert coverage["replayedObservations"] == 0
    assert _mutations(ns) == 0, "the covered rebuild wrote recovery rows"
    assert _ownership(ns) == (rows, active)
    # #973 FR1 (F12): the positive control. The counter must see a real
    # write to a counted family, or the zero above proves nothing.
    conn = ns["open_cache_db"]()
    try:
        conn.execute("UPDATE quota_window_snapshots SET used_percent = "
                     "used_percent WHERE source = 'codex'")
        conn.commit()
    finally:
        conn.close()
    assert _mutations(ns) >= 1, "the mutation counter observes no writes"


# ==========================================================================
# #973 T3 — the recovery obligation: lifecycle, overflow, upgrade (C8-C12)
# ==========================================================================

def test_973_unsupported_occurrence_version_leaves_recovery_incomplete(
    tmp_path, monkeypatch,
):
    """Detects (stored data): a `codex_quota_occurrence` of a version this
    binary cannot read being skipped while a certificate is minted over it,
    so a later binary that can read it never replays it (C7)."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_window_assertion(jl))
    record = _occurrence_record(jl, version=99)
    _append_raw(jr, (__import__("json").dumps(record) + "\n").encode())
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is False
    assert coverage["remainder"]["reason"] == "unsupportedQuotaRecord"
    assert not _coverage_state(ns, jr)[0]


def test_973_rebuild_interrupted_after_its_clear_keeps_the_obligation(
    tmp_path, monkeypatch,
):
    """Detects (stored data): `cache-sync --rebuild` interrupted between its
    clear and its recovery leaving cleared quota history with nothing owing
    it, so the journal-only readings are never restored; and a later recovery
    that restores them without minting or without clearing the obligation."""
    ns, jr, _jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    provider = tmp_path / "codex-provider"
    rollout = provider / "sessions" / "2026" / "07" / "20" / ROLLOUT_NAME
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    records = token_records(1, session_id="interrupted")
    records[2]["payload"]["info"]["rate_limits"] = {
        "limit_id": "codex", "limit_name": "codex",
        "primary": {"used_percent": 14.0, "window_minutes": 10080,
                    "resets_at": 1785150000}}
    write_rollout(rollout, records)
    _sync(ns)
    walked = _quota_rows_for_path(ns, rollout)
    assert len(walked) == 1

    class Interrupted(Exception):
        pass

    def interrupted(*_args, **_kwargs):
        raise Interrupted

    real_drive = cache.drive_codex_quota_obligation
    monkeypatch.setattr(cache, "drive_codex_quota_obligation", interrupted)
    conn = ns["open_cache_db"]()
    try:
        with pytest.raises(Interrupted):
            ns["sync_codex_cache"](conn, rebuild=True)
    finally:
        conn.close()
    valid, _covered, _cursor, obligation = _coverage_state(ns, jr)
    assert obligation is not None and obligation["reason"] == "destructiveClear"
    assert not valid and _quota_rows_for_path(ns, rollout) == []

    monkeypatch.setattr(cache, "drive_codex_quota_obligation", real_drive)
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    valid, covered, _cursor, obligation = _coverage_state(ns, jr)
    assert obligation is None and valid and covered == _safe_hw(jr)
    assert _quota_rows_for_path(ns, rollout) == walked


@pytest.mark.parametrize("trigger", ["rederive-apply",
                                     "journal-repair-acknowledge"])
def test_973_cache_skipping_rebuilds_carry_both_obligations(
    tmp_path, monkeypatch, trigger,
):
    """Detects (stored data): `db rederive` or `db journal-repair` clearing the
    stats projection gate, or touching the cache obligation, although neither
    runs the recovery (C10), so a projection is published complete over
    unplaced quota history."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    jr.append_record(_codex_quota_obs(
        jl, source_path="/codex/root-a/rollout.jsonl", line_offset=10))
    _clear_codex_derived_rows(ns)
    held = _coverage_state(ns, jr)[3]
    assert held is not None
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"),
                           update_quota_cache=False)
    gated = _raw_projection_state()
    assert gated[0] == 1, "an outstanding obligation must gate publication"
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger=trigger),
                           update_quota_cache=False)
    assert _raw_projection_state() == gated
    assert _coverage_state(ns, jr)[3] == held


@pytest.mark.parametrize("entry", ["ingest", "recovery"])
def test_973_placement_overflow_arms_the_obligation_and_completes(
    tmp_path, monkeypatch, entry,
):
    """Detects (machine safety, stored data): a placement larger than one
    transaction may change committed whole (an unbounded write), or rolled
    back with nothing owing it, so its readings are never placed (C8). The
    ingest applier (A3-2) stores the readings with their domain owed and
    arms nothing store-wide; the bounded placement drain completes them.
    The recovery pass, store-wide already, still arms.

    #973 FR1 (F1): on the ingest entry the batch is one domain's quota above
    C8, so the deferral alone used to overrun the transaction (a
    1,400-change commit under a 400-row C8). Every applier transaction now
    stays within C8, the read is withheld only while the domain is owed,
    and it converges to the journal's readings."""
    import functools
    ns, jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    cache = importlib.import_module("_cctally_cache")
    quota = importlib.import_module("_cctally_quota")
    core = importlib.import_module("_cctally_core")
    ns["open_cache_db"]().close()
    path = "/codex/root-a/rollout-overflow.jsonl"
    readings = 600 if entry == "ingest" else 30
    jr.append_records([_codex_quota_obs(
        jl, source_path=path, line_offset=100 + index * 50,
        captured_at_utc=(f"2026-07-15T{10 + index // 60:02d}:"
                         f"{index % 60:02d}:00+00:00"),
        used_percent=index / 8) for index in range(readings)])
    if entry == "ingest":
        monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", _A3B_MAX)
        txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    else:
        monkeypatch.setattr(store, "apply_occurrences", functools.partial(
            store.apply_occurrences, change_budget=10))
        monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", 24)
    armed = []
    real_arm = cache.arm_codex_quota_obligation

    def recording_arm(conn, reason, **kw):
        armed.append(reason)
        return real_arm(conn, reason, **kw)

    monkeypatch.setattr(cache, "arm_codex_quota_obligation", recording_arm)

    def withheld(root):
        conn = ns["open_cache_db"]()
        try:
            return quota.codex_quota_withheld_reason(
                conn, source_root_keys=[root])
        finally:
            conn.close()

    if entry == "ingest":
        jr.run_stats_ingest(mode="authoritative")
        assert armed == []
        assert _coverage_state(ns, jr)[3] is None
        assert _quota_rows_for_path(ns, path) == [], (
            "the deferred readings must not be inserted directly")
        assert withheld("root-a") == quota.QUOTA_PLACEMENT_PENDING
        assert withheld("root-b") is None
        held_before = _coverage_state(ns, jr)[0]
        conn = ns["open_cache_db"]()
        try:
            assert store.next_dirty_domain(conn, 0) is not None
            assert cache.drain_codex_quota_placement(conn) == "done"
        finally:
            conn.close()
        # The drain places what the store already holds: a certificate
        # stays as valid as it was (no recovery pass mints one here).
        assert _coverage_state(ns, jr)[0] == held_before
        assert _coverage_state(ns, jr)[3] is None
        assert withheld("root-a") is None
        assert txn.deltas and max(txn.deltas) <= _A3B_MAX, (
            f"a transaction changed {max(txn.deltas)} rows (C8 {_A3B_MAX})")
    else:
        coverage = jr.recover_quota_cache_from_journal(quiet=True)
        assert coverage["complete"] is True, coverage
        assert armed == ["placementOverflow"]
    if entry == "recovery":
        valid, covered, _cursor, obligation = _coverage_state(ns, jr)
        assert obligation is None and valid and covered == _safe_hw(jr)
    assert [row[5] for row in _quota_rows_for_path(ns, path)] == [
        index / 8 for index in range(readings)]
    conn = ns["open_cache_db"]()
    try:
        # A2-5: no owed domain and no occurrence without its placement.
        assert importlib.import_module(
            "_lib_codex_quota_store").outstanding_placement_work(conn) == 0
    finally:
        conn.close()


_A2_ROOT = "/codex/root-a/sessions/2026/07/15/"


def _a2_boundary_journal(jr, jl):
    """Three domains placed in this order: two keys of one class each, two
    more, then ONE key that twelve classes of one instant share (one is
    counted, eleven are disputes). Every group costs at least its row and
    its placement, so an odd unit budget ends one change short of a domain's
    first key, and the shared key exceeds any small unit on its own."""
    records = []
    for name, keys in (("a", 2), ("b", 2)):
        for index in range(keys):
            records.append(_codex_quota_obs(
                jl, source_path=f"{_A2_ROOT}rollout-{name}.jsonl",
                line_offset=100 + index * 50,
                captured_at_utc=f"2026-07-15T10:{index:02d}:00+00:00",
                used_percent=10.0 + index))
    for index in range(12):
        records.append(_codex_quota_obs(
            jl, source_path=f"{_A2_ROOT}rollout-c.jsonl", line_offset=100,
            used_percent=30.0 + index))
    jr.append_records(records)


def _a2_quota_state(ns):
    conn = _raw_cache()
    try:
        return conn.execute(
            "SELECT source_path, line_offset, logical_limit_key, "
            "captured_at_utc, used_percent, account_key "
            "FROM quota_window_snapshots WHERE source = 'codex' "
            "ORDER BY 1, 2, 3").fetchall()
    finally:
        conn.close()


def test_973_a2_recovery_converges_at_every_unit_budget_boundary(
    tmp_path, monkeypatch,
):
    """A2-1. Detects (stored data, machine safety): recovery that never
    converges. The obligation's placement handed each domain the unit's
    REMAINING budget but guarded the first group of a domain only by the
    changes already made in that domain, so a unit left one change short of
    a domain whose first key needs two threw `placementOverflow`, and threw
    it again on every retry (production: chunk 325 of 326, every time). A
    single key larger than a whole unit did the same. Expected, for every
    unit budget: each unit stays within its budget, the obligation clears,
    and the counted rows equal an unbounded recovery's."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    _a2_boundary_journal(jr, jl)
    _clear_codex_derived_rows(ns)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    expected = _a2_quota_state(ns)
    assert len(expected) == 5
    # Units of 9 to 15 rows leave 1 to 7 for placement after the reserve:
    # every boundary between the domains, and a shared key larger than all.
    # 13 comes first: domain a's two keys spend 4 of its 5, one change short
    # of domain b's first key. One record per replay chunk, so the replay's
    # own units stay inside the smallest budget too.
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", 1)
    for unit_rows in (13, 9, 10, 11, 12, 14, 15):
        _clear_codex_derived_rows(ns)
        monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", unit_rows)
        per_txn: list = []
        _count_rows_per_transaction(monkeypatch, jr, per_txn)
        coverage = jr.recover_quota_cache_from_journal(quiet=True)
        assert coverage["complete"] is True, (
            unit_rows, coverage["status"], coverage.get("remainder"))
        assert _coverage_state(ns, jr)[3] is None, unit_rows
        assert _a2_quota_state(ns) == expected, unit_rows
        assert max(per_txn) <= unit_rows, (unit_rows, per_txn)
        conn = _raw_cache()
        try:
            for table in _quota_family_tables(conn):
                for event in ("INSERT", "UPDATE", "DELETE"):
                    conn.execute(
                        f"DROP TRIGGER IF EXISTS t973_txn_{table}_{event}")
            conn.commit()
        finally:
            conn.close()


def _recovery_progress():
    """The cache's committed recovery progress record, or None."""
    kernel = importlib.import_module("_lib_cache_coverage")
    conn = _raw_cache()
    try:
        row = conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                           (kernel.PROGRESS_KEY,)).fetchone()
    finally:
        conn.close()
    return None if row is None else json.loads(row[0])


def _journal_reads(monkeypatch, jr):
    """Record every journal line a recovery reads (its coordinate) and every
    quota record it hands to the materializer (its coordinate), per
    invocation: ``reads["lines"]`` and ``reads["applied"]``."""
    reads = {"lines": [], "applied": []}
    real_iter = jr._iter_range_with_segments
    real_apply = jr._apply_quota_records

    def iterating(*args, **kwargs):
        for segment, offset, raw in real_iter(*args, **kwargs):
            reads["lines"].append((segment, offset))
            yield segment, offset, raw

    def applying(cache, records, **kwargs):
        coordinates = kwargs.get("coordinates")
        reads["applied"].extend(
            [tuple(c) for c in coordinates] if coordinates is not None
            else [None] * len(records))
        return real_apply(cache, records, **kwargs)

    monkeypatch.setattr(jr, "_iter_range_with_segments", iterating)
    monkeypatch.setattr(jr, "_apply_quota_records", applying)
    return reads


def test_973_a2_recovery_resumes_across_invocations_without_replaying(
    tmp_path, monkeypatch,
):
    """A2-2 and A2-7 (cross-invocation half). Detects (machine safety,
    stored data): a recovery that restarts from zero in every new process.
    On the operator's copied store each attempt re-read and re-applied the
    whole journal (2.27 M records; the first attempt wrote 55 GiB), so an
    interrupted or failed recovery never got closer to done. Expected: a
    fresh driver adopts the committed progress before it reads the journal,
    reads and applies only the records after the replay endpoint, goes
    straight to indexing once the replay is done, every unit stays within
    its budget (one change short of a domain whose first key needs two, and
    one key larger than any unit), nothing is published while the
    obligation is held, and the result equals an unbounded recovery's."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    quota = importlib.import_module("_cctally_quota")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    _a2_boundary_journal(jr, jl)
    _clear_codex_derived_rows(ns)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    expected = _a2_quota_state(ns)
    assert len(expected) == 5
    quota_lines = {
        (segment, offset)
        for segment, offset, raw in jr._iter_range_with_segments(
            None, _safe_hw(jr), jr.list_segments())
        if jr._is_codex_quota_record(jl.decode_line(raw) or {})}
    assert len(quota_lines) == 16

    # 13 rows a unit leave 5 for placement after the reserve: domain a's two
    # keys spend 4 of them, one change short of domain b's first key.
    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", 13)
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", 2)
    _clear_codex_derived_rows(ns)
    per_txn: list = []

    # 1. Interrupted midway through the replay.
    reads = _journal_reads(monkeypatch, jr)
    stop = _count_rows_per_transaction(monkeypatch, jr, per_txn, stop_after=3)
    with pytest.raises(stop):
        jr.recover_quota_cache_from_journal(quiet=True)
    first = set(reads["applied"])
    assert first and first < quota_lines

    # 2. A fresh driver reads and applies only what the first did not
    # commit, and is interrupted once the replay has finished.
    reads = _journal_reads(monkeypatch, jr)
    stop = _count_rows_per_transaction(
        monkeypatch, jr, per_txn,
        stop_when=lambda p: p is not None and p.get("phase") == "index")
    try:
        jr.recover_quota_cache_from_journal(quiet=True)
        interrupted = False
    except stop:
        interrupted = True
    assert not first & set(reads["lines"]), (
        "a committed observation was read again")
    assert not first & set(reads["applied"]), (
        "a committed observation was applied again")
    assert first | set(reads["applied"]) == quota_lines
    assert interrupted, "the replay's end was never recorded as progress"

    # 3. A fresh driver goes straight to indexing, without reading the
    # journal, and is interrupted midway through the placement.
    reads = _journal_reads(monkeypatch, jr)
    stop = _count_rows_per_transaction(monkeypatch, jr, per_txn, stop_after=1)
    with pytest.raises(stop):
        jr.recover_quota_cache_from_journal(quiet=True)
    assert reads["lines"] == [] and reads["applied"] == []
    partial = _a2_quota_state(ns)
    assert partial and partial != expected, partial

    # A2-4: nothing is published while the obligation is held, though some
    # domains' rows are already restored.
    assert quota.load_codex_quota_observations() == ()

    # 4. A fresh driver completes it, again without the journal.
    reads = _journal_reads(monkeypatch, jr)
    _count_rows_per_transaction(monkeypatch, jr, per_txn)
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    assert reads["lines"] == [] and reads["applied"] == []
    valid, covered, _cursor, obligation = _coverage_state(ns, jr)
    assert obligation is None and valid and covered == _safe_hw(jr)
    assert _a2_quota_state(ns) == expected
    assert max(per_txn) <= 13, per_txn
    conn = _raw_cache()
    try:
        assert importlib.import_module(
            "_lib_codex_quota_store").outstanding_placement_work(conn) == 0
    finally:
        conn.close()
    assert len(quota.load_codex_quota_observations()) == 5


def test_973_a2_held_obligation_withholds_quota_reads_and_projection(
    tmp_path, monkeypatch,
):
    """A2-4. Detects (accuracy): a partially restored quota set served as
    history while the recovery obligation is held. The direct reads
    (`codex quota`, the dashboard) and the projection preparation (which
    publishes blocks and evaluates alerts) read `quota_window_snapshots`
    directly, so mid-recovery they presented and projected whatever subset
    had been placed so far. Expected: both withhold on the read's own
    snapshot, and serve the history again once the obligation clears."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    quota = importlib.import_module("_cctally_quota")
    cache = importlib.import_module("_cctally_cache")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    path = "/codex/root-a/sessions/rollout-gate.jsonl"
    for index in range(3):
        jr.append_record(_codex_quota_obs(
            jl, source_path=path, line_offset=100 + index * 50,
            captured_at_utc=f"2026-07-15T10:{index:02d}:00+00:00",
            used_percent=10.0 + index))
    _clear_codex_derived_rows(ns)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    assert len(quota.load_codex_quota_observations()) == 3
    conn = _raw_cache()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache.arm_codex_quota_obligation(conn, "placementOverflow")
        conn.commit()
    finally:
        conn.close()
    assert len(_quota_rows_for_path(ns, path)) == 3
    assert quota.load_codex_quota_observations() == ()
    as_of = dt.datetime(2026, 7, 15, 12, 30, tzinfo=dt.timezone.utc)
    result = quota.reconcile_codex_quota_projection(now=as_of)
    assert result.status == quota.PROJECTION_UNAVAILABLE, result
    conn = ns["open_cache_db"]()
    try:
        assert cache.drive_codex_quota_obligation(
            conn, budget_s=None) == "clear"
    finally:
        conn.close()
    assert len(quota.load_codex_quota_observations()) == 3


@pytest.mark.parametrize("failure", ["transient", "deterministic"])
def test_973_a2_failing_recovery_parks_and_hook_ticks_never_retry_it(
    tmp_path, monkeypatch, failure,
):
    """A2-3. Detects (machine safety): a recovery that fails the same way
    on every attempt being retried without bound. In production every hook
    tick's verify worker, and the prune drain's verify handoff 86 s later,
    re-ran a recovery that failed identically at chunk 325 of 326, each
    attempt re-reading the whole journal; the verify worker then ran its
    projection pass over the partial history anyway. Expected: a failure
    without forward progress is retried automatically at most three times,
    10 then 20 minutes apart, then parks; a deterministic failure parks at
    once; a parked or backed-off recovery reads no journal on a hook tick or
    verify run, and the verify worker returns before its projection pass;
    only an explicit maintenance retry resumes it."""
    import sqlite3
    ns, jr, jl = _load(tmp_path, monkeypatch)
    quota = importlib.import_module("_cctally_quota")
    cache = importlib.import_module("_cctally_cache")
    store = importlib.import_module("_lib_codex_quota_store")
    ns["open_cache_db"]().close()
    path = "/codex/root-a/sessions/rollout-park.jsonl"
    for index in range(3):
        jr.append_record(_codex_quota_obs(
            jl, source_path=path, line_offset=100 + index * 50,
            captured_at_utc=f"2026-07-15T10:{index:02d}:00+00:00",
            used_percent=10.0 + index))
    _clear_codex_derived_rows(ns)
    assert _coverage_state(ns, jr)[3] is not None

    real_apply = jr._apply_quota_records
    real_index = jr.run_codex_quota_indexing
    if failure == "transient":
        def failing_apply(*_args, **_kwargs):
            raise sqlite3.OperationalError("disk I/O error")
        monkeypatch.setattr(jr, "_apply_quota_records", failing_apply)
    else:
        def failing_index(*_args, **_kwargs):
            raise store.PlacementOverflow("injected")
        monkeypatch.setattr(jr, "run_codex_quota_indexing", failing_index)
    now = [1_800_000_000.0]
    monkeypatch.setattr(cache, "_RECOVERY_CLOCK", lambda: now[0],
                        raising=False)
    scans = []
    real_iter = jr._iter_range_with_segments

    def scanning(*args, **kwargs):
        scans.append(args[0] if args else kwargs.get("cursor"))
        return real_iter(*args, **kwargs)

    monkeypatch.setattr(jr, "_iter_range_with_segments", scanning)
    projections = []
    monkeypatch.setattr(quota, "reconcile_codex_quota_projection",
                        lambda **kw: projections.append(kw))
    logged = []

    def verify_at(offset):
        """One automatic attempt at ``offset`` seconds: a verify run."""
        now[0] = 1_800_000_000.0 + offset
        before = len(scans)
        quota._cmd_codex_quota_verify_pass(
            lambda *a, **k: logged.append(a), lambda _r: "", [])
        return len(scans) - before

    if failure == "transient":
        schedule = [(0, 1), (300, 0), (600, 1), (600 + 1199, 0),
                    (1800, 1), (1800 + 600, 0), (1800 + 86_400, 0)]
    else:
        schedule = [(0, 1), (600, 0), (86_400, 0)]
    for offset, attempts in schedule:
        assert verify_at(offset) == attempts, (offset, scans)
        assert projections == [], (
            "the verify worker ran its projection over a held obligation")
    # Parked: a hook tick does not even request the worker, and Doctor says
    # so in its existing Codex quota section.
    assert jr._cache_quota_recovery_admitted() is False
    doctor = importlib.import_module("_cctally_doctor")
    assert doctor._load_codex_quota_recovery_parked_for_doctor()

    # The inputs are repaired, but the binary is the same: still parked.
    monkeypatch.setattr(jr, "_apply_quota_records", real_apply)
    monkeypatch.setattr(jr, "run_codex_quota_indexing", real_index)
    assert verify_at(2 * 86_400) == 0
    # Only an explicit maintenance retry resumes it.
    conn = ns["open_cache_db"]()
    try:
        assert cache.drive_codex_quota_obligation(
            conn, budget_s=None, explicit=True) == "clear"
    finally:
        conn.close()
    assert [row[5] for row in _quota_rows_for_path(ns, path)] == [
        10.0, 11.0, 12.0]
    assert _coverage_state(ns, jr)[3] is None


def test_973_a2_replay_chunks_count_every_change_against_the_bound(
    tmp_path, monkeypatch,
):
    """C8 (A2 refines it). Detects (machine safety): a replay chunk under
    the obligation exceeding the 20,000-row transaction bound. The chunk is
    capped at 20,000 RECORDS, but each record also writes its domain,
    identity, limit key and owed-domain rows, about four to five per record
    when every file is distinct, so one chunk could change ~100,000 rows.
    Expected: every change counts, a chunk closes early once the next record
    could exceed the bound, and recovery still converges."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    ns["open_cache_db"]().close()
    records = [
        _codex_quota_obs(
            jl, source_path=f"{_A2_ROOT}rollout-distinct-{index:03d}.jsonl",
            line_offset=100, used_percent=float(index))
        for index in range(40)]
    jr.append_records(records)
    _clear_codex_derived_rows(ns)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    expected = _a2_quota_state(ns)
    assert len(expected) == 40
    unit_rows = 40
    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", unit_rows)
    _clear_codex_derived_rows(ns)
    per_txn: list = []
    _count_rows_per_transaction(monkeypatch, jr, per_txn)
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    assert max(per_txn) <= unit_rows, per_txn
    assert _a2_quota_state(ns) == expected
    assert _coverage_state(ns, jr)[3] is None


#: A2-7's write-volume fixture, extended by A3-4: 24,576 distinct
#: occurrences over 48 domains, four of them active at a time.
_A2W_DOMAINS = 48
_A2W_PER_DOMAIN = 512
_A2W_ACTIVE = 4
_A2W_ROOT = "3f9c0e5d7a1b4c2e8f6a0d9b7c5e3a1f"


def _a2w_limit_key(slot, minutes):
    """A logical limit key as the parser mints one (`_codex_logical_limit_key`)."""
    return json.dumps({"limitId": "codex", "observedSlot": slot,
                       "source": "codex", "sourceRootKey": _A2W_ROOT,
                       "windowMinutes": minutes},
                      separators=(",", ":"), sort_keys=True)


def _a2w_path(d):
    return (f"/Users/operator/.codex/sessions/2026/07/{1 + d % 28:02d}/"
            f"rollout-2026-07-{1 + d % 28:02d}T10-{d:02d}-00-0199{d:04x}-"
            f"bbbb-7ccc-8ddd-eeeeffff{d:04x}.jsonl")


def _a2w_journal(jr, jl):
    """The journal of the write-volume test: realistic rollout paths and
    limit keys; rollouts active four at a time, as sessions are, each era's
    records shuffled deterministically across its rollouts, so the content
    ids and line offsets arrive in no order; every eighth reading repeats an
    earlier class at another key (an alias); every eighth record is under a
    cutover bootstrap id, and the first two eras' bootstrap records are
    exported a second time (a cutover re-run: the same ids for the same
    readings). Returns the distinct occurrences."""
    import random
    rng = random.Random(973)
    limits = (("primary", 300), ("secondary", 10080))
    per_domain = []
    for d in range(_A2W_DOMAINS):
        path = _a2w_path(d)
        offsets = [1_000 + 517 * i for i in range(_A2W_PER_DOMAIN)]
        records = []
        for i, offset in enumerate(offsets):
            slot, minutes = limits[i % 2]
            # An alias repeats the class two records back (same limit).
            source = i - 2 if i % 8 == 7 else i
            minute = source // 2
            records.append(_codex_quota_obs(
                jl, source_path=path, line_offset=offset,
                source_root_key=_A2W_ROOT,
                logical_limit_key=_a2w_limit_key(slot, minutes),
                window_minutes=minutes,
                captured_at_utc=(f"2026-07-{1 + d % 28:02d}T"
                                 f"{10 + minute // 60:02d}:{minute % 60:02d}"
                                 ":00+00:00"),
                used_percent=float(source % 97), account=ACCOUNT))
            if i % 8 == 3:
                records[-1]["id"] = jl.bootstrap_id(
                    "quota_window_snapshots", 10_000 + d * 1_000 + i)
        per_domain.append(records)
    journal, reexports = [], []
    for era in range(0, _A2W_DOMAINS, _A2W_ACTIVE):
        batch = [per_domain[d][i] for i in range(_A2W_PER_DOMAIN)
                 for d in range(era, era + _A2W_ACTIVE)]
        rng.shuffle(batch)
        journal.extend(batch)
        if era < 2 * _A2W_ACTIVE:
            reexports.extend(r for r in batch if r["id"].startswith("b:"))
    jr.append_records(journal + reexports)
    return _A2W_DOMAINS * _A2W_PER_DOMAIN


class _A2WalFrames:
    """WAL frames appended by every connection opened on one database while
    installed: each `sqlite3.connect` is wrapped so its connection reports
    `_lib_wal_checkpoint.take_frames` (the VFS-free `CACHE_WRITE` count) when
    it closes, and any connection still open is read at `total()`."""

    def __init__(self, monkeypatch, db_path):
        import sqlite3
        import weakref
        self._wal = importlib.import_module("_lib_wal_checkpoint")
        self._db = str(db_path)
        self.frames = 0
        self.connections = 0
        self._open = weakref.WeakSet()
        real_connect = sqlite3.connect
        outer = self

        class Counted(sqlite3.Connection):
            def close(self):
                outer._take(self)
                super().close()

        def connect(database, *args, **kwargs):
            if (kwargs.get("factory") is not None
                    or self._db not in str(database)):
                return real_connect(database, *args, **kwargs)
            conn = real_connect(database, *args, factory=Counted, **kwargs)
            outer.connections += 1
            outer._open.add(conn)
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)

    def _take(self, conn):
        try:
            count = self._wal.take_frames(conn)
        except Exception:
            count = None
        self.frames += int(count or 0)

    def total(self):
        for conn in list(self._open):
            self._take(conn)
        return self.frames


def _a2w_dbstat(conn):
    """`dbstat` bytes per object, largest first (diagnostic only)."""
    try:
        return conn.execute(
            "SELECT name, SUM(pgsize) FROM dbstat GROUP BY name "
            "HAVING name = 'quota_window_snapshots' OR name LIKE '%cq%' "
            "OR name LIKE '%codex_quota_%' ORDER BY 2 DESC").fetchall()
    except Exception as exc:  # dbstat is optional in a SQLite build
        return [("dbstat unavailable", str(exc))]


class _A3Checkpoints:
    """A3-4's deterministic checkpoint schedule. SQLite's automatic
    checkpoint is off on every connection the counter wraps, an idle holder
    connection keeps the WAL from being checkpointed at a close, and at each
    boundary the WAL's frames are read from the file (24-byte frame headers
    carrying the page number, salts matching the header's) before a
    TRUNCATE checkpoint ends the generation. Each generation's distinct
    16 KiB blocks (page number // 4 at 4 KiB pages) are the blocks its
    checkpoint writes into the database file. ``index_blocks`` counts the
    blocks whose pages belong, at the boundary, to an index of the
    occurrence table (whatever indexes the schema defines)."""

    def __init__(self, db_path):
        import sqlite3
        self.db = str(db_path)
        self.wal = pathlib.Path(self.db + "-wal")
        self.holder = sqlite3.connect(self.db, factory=sqlite3.Connection)
        # A connection holds the WAL open only once it has read.
        self.holder.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        self.frames = 0
        self.blocks = 0
        self.index_blocks = 0
        self.generations = 0

    def occurrence_index_pages(self):
        names = [n for (n,) in self.holder.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'codex_quota_occurrences'")]
        pages = set()
        for name in names:
            pages.update(p for (p,) in self.holder.execute(
                "SELECT pageno FROM dbstat WHERE name = ?", (name,)))
        return pages

    def boundary(self, *_args):
        import struct
        data = self.wal.read_bytes() if self.wal.exists() else b""
        pages = set()
        if len(data) >= 32:
            page = struct.unpack(">I", data[8:12])[0]
            salts = data[16:24]
            pos = 32
            while pos + 24 + page <= len(data):
                if data[pos + 8:pos + 16] != salts:
                    break
                pages.add(struct.unpack(">I", data[pos:pos + 4])[0])
                self.frames += 1
                pos += 24 + page
        index_pages = self.occurrence_index_pages() if pages else set()
        busy, _log, _done = self.holder.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert busy == 0, "the schedule's checkpoint was blocked"
        if pages:
            self.generations += 1
            self.blocks += len({number // 4 for number in pages})
            self.index_blocks += len(
                {number // 4 for number in pages & index_pages})

    def close(self):
        self.boundary()
        self.holder.close()


def test_973_a2_destructive_clear_recovery_write_volume_is_bounded(
    tmp_path, monkeypatch,
):
    """A2-7, extended by A3-4. Detects (machine safety: disk wear):
    recovery write amplification. On the operator's copied store a
    destructive-clear recovery wrote 54.95 GiB (main 7.31 GiB), about 82 %
    of its pages on the wide occurrence rows and their five indexes (A2);
    after A2 it still wrote 18.17 GiB, 45 % of it on the digest-ordered
    unique occurrence-id index, whose random keys put every arrival on a
    different page so each checkpoint generation rewrote most of it, 37x
    its final size (A3). Expected, over shuffled content ids, repeated
    bootstrap exports and a phase of local (`legacy`) ids, under a
    deterministic checkpoint schedule: the WAL page bytes of every
    connection stay within 4 KiB per distinct occurrence plus 512 KiB, the
    distinct 16 KiB blocks the checkpoints write stay within 6 KiB per
    distinct occurrence plus 1 MiB, those on the occurrence table's indexes
    stay within 24 times the indexes' final size in blocks, and the counters
    see a known write (positive control)."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    store = importlib.import_module("_lib_codex_quota_store")
    # The schedule is the test's: no W9 policy, keeper or timer checkpoint.
    monkeypatch.setenv("CCTALLY_TEST_W9_DISABLE", "1")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    distinct = _a2w_journal(jr, jl)
    assert distinct == _A2W_DOMAINS * _A2W_PER_DOMAIN == 24_576
    _clear_codex_derived_rows(ns)
    # Several replay units and several placement units. C8 counts every
    # change a unit really makes, its triggers included (A3-2: about nine
    # rows per placed reading), so 8,192 gives the placement units the real
    # work that 2,048 trigger-blind operations gave them before.
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", 512)
    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", 8_192)
    schedule = _A3Checkpoints(core.CACHE_DB_PATH)
    schedule.boundary()  # the setup's frames belong to no generation
    schedule.frames = schedule.blocks = schedule.generations = 0
    units: list = []

    def between(committed):
        units.append(committed)
        schedule.boundary()

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", between)
    counter = _A2WalFrames(monkeypatch, core.CACHE_DB_PATH)
    import sqlite3
    wrapped = sqlite3.connect

    def no_autocheckpoint(database, *args, **kwargs):
        conn = wrapped(database, *args, **kwargs)
        if counter._db in str(database) and kwargs.get("factory") is None:
            conn.execute("PRAGMA wal_autocheckpoint = 0")
        return conn

    monkeypatch.setattr(sqlite3, "connect", no_autocheckpoint)
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    assert len(units) >= 16 + 2, units
    # Local ids: a cache-only reading per rollout key beyond the journal's,
    # stored in units of 512 under the same schedule.
    conn = ns["open_cache_db"]()
    try:
        domains = store.DomainResolver(conn)
        local = []
        for d in range(_A2W_DOMAINS):
            for i in range(16):
                minutes = (300, 10080)[i % 2]
                row = dict(
                    source="codex", source_root_key=_A2W_ROOT,
                    source_path=_a2w_path(d),
                    line_offset=900_000 + 517 * i,
                    captured_at_utc=f"2026-07-{1 + d % 28:02d}T20:{i:02d}:00+00:00",
                    observed_slot=("primary", "secondary")[i % 2],
                    logical_limit_key=_a2w_limit_key(
                        ("primary", "secondary")[i % 2], minutes),
                    limit_id="codex", limit_name=None, window_minutes=minutes,
                    used_percent=float(50 + i), resets_at_utc=RESET,
                    plan_type="pro", individual_limit_json=None,
                    reached_type=None, observed_model="gpt-5.3-codex")
                local.append(store.occurrence_from_row(
                    tuple(row[c] for c in store.QUOTA_COLS) + (None,),
                    kind="legacy", domains=domains))
        import random
        random.Random(1973).shuffle(local)
        for start in range(0, len(local), 512):
            conn.execute("BEGIN IMMEDIATE")
            store.store_occurrences(conn, local[start:start + 512])
            conn.commit()
            schedule.boundary()
    finally:
        conn.close()
    distinct += len(local)
    frames = counter.total()
    schedule.close()
    conn = _raw_cache()
    try:
        page = int(conn.execute("PRAGMA page_size").fetchone()[0])
        counted = conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots WHERE source = "
            "'codex'").fetchone()[0]
        sizes = _a2w_dbstat(conn)
        index_size = sum(size for name, size in sizes if name in {
            n for (n,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND "
                "tbl_name = 'codex_quota_occurrences'")})
    finally:
        conn.close()
    assert page == 4096
    # Every eighth journal reading is an alias: 7/8 of them are counted.
    journaled = _A2W_DOMAINS * _A2W_PER_DOMAIN
    assert counted == journaled - journaled // 8
    written = frames * page
    limit = 4 * 1024 * distinct + 512 * 1024
    checkpointed = schedule.blocks * 16 * 1024
    checkpoint_limit = 6 * 1024 * distinct + 1024 * 1024
    print(f"A2-7/A3-4 write volume: {written} WAL bytes in {frames} frames "
          f"over {counter.connections} connections and {len(units)} units "
          f"(limit {limit}); {schedule.blocks} checkpoint blocks "
          f"({checkpointed} bytes, limit {checkpoint_limit}) over "
          f"{schedule.generations} generations, {schedule.index_blocks} of "
          f"them on the occurrence indexes ({index_size} bytes final); "
          f"dbstat {sizes}")
    # Every frame the counter saw reached the WAL the schedule reads (a
    # transaction rewrites a spilled page's frame in place, so the file can
    # hold fewer): no checkpoint ran outside the schedule.
    assert 0.9 * frames <= schedule.frames <= frames, (
        "a checkpoint ran outside the schedule", schedule.frames, frames)
    # Positive control: a connection opened through the same wrapper is
    # charged for pages it writes, and the schedule sees them.
    before = counter.total()
    blocks_before = schedule.blocks
    index_blocks = schedule.index_blocks
    schedule = _A3Checkpoints(core.CACHE_DB_PATH)
    control = sqlite3.connect(str(core.CACHE_DB_PATH))
    try:
        control.execute("CREATE TABLE t973_control (blob BLOB)")
        control.execute("INSERT INTO t973_control VALUES (?)",
                        (b"x" * (64 * page),))
        control.commit()
    finally:
        control.close()
    assert counter.total() - before >= 64, "the counter missed a known write"
    schedule.close()
    assert schedule.blocks >= 16, "the schedule missed a known write"
    # The identity index's own churn: at most 24 checkpoints' worth of its
    # final size (a digest-ordered index rewrote about 56; key locality 17).
    final_blocks = -(-index_size // (16 * 1024))
    assert index_blocks <= 24 * final_blocks, (
        f"checkpoints wrote {index_blocks} blocks of the occurrence indexes, "
        f"{final_blocks} blocks final (limit {24 * final_blocks})")
    assert written <= limit, (
        f"recovery wrote {written} WAL bytes for {distinct} occurrences "
        f"(limit {limit}); dbstat {sizes}")
    assert checkpointed <= checkpoint_limit, (
        f"checkpoints wrote {blocks_before} distinct 16 KiB blocks "
        f"({checkpointed} bytes) for {distinct} occurrences (limit "
        f"{checkpoint_limit}); dbstat {sizes}")


def test_973_a2_compact_store_round_trips_every_kind_exactly(
    tmp_path, monkeypatch,
):
    """A2-5. Detects (stored data): a compact occurrence store that loses or
    alters what placement ranks by or a counted row is written from: an id
    whose encoding does not decode to itself (a bootstrap occurrence's
    disambiguating digest, a predecessor reference, a literal fallback), a
    truncated digest, a dropped or invented account stamp, or a payload
    field that does not survive. Expected: every kind stores and reads back
    as the identical occurrence, its full-payload digest included, ids and
    digests are stored without truncation, and a re-store writes nothing."""
    ns, _jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    path = "/codex/root-a/sessions/2026/07/15/rollout-a2.jsonl"
    obs = _codex_quota_obs(jl, source_path=path, line_offset=180,
                           account=ACCOUNT)
    unstamped = _codex_quota_obs(jl, source_path=path, line_offset=241,
                                 used_percent=11.5)
    boot = dict(_codex_quota_obs(jl, source_path=path, line_offset=302,
                                 used_percent=12.25),
                id=jl.bootstrap_id("quota_window_snapshots", 7))
    quota = dict(obs["payload"], line_offset=363, used_percent=14.0)
    domain = kernel.domain_for("root-a", path, dated_counterpart=None)
    transition = jl.make_codex_quota_occurrence(
        occurrence="transition", domain=domain, quota=quota, account=ACCOUNT,
        certificate={"complete": True, "unique": False, "reason": "dup"},
        predecessor={"class_digest": "not-a-sha256", "record_id": obs["id"]})
    evidence = _occurrence_record(jl)
    conn = ns["open_cache_db"]()
    try:
        domains = store.DomainResolver(conn)
        row = tuple(dict(obs["payload"], line_offset=424).get(col)
                    for col in store.QUOTA_COLS)
        occs = [
            store.occurrence_from_obs(obs, ("2026-07.jsonl", 0), domains),
            store.occurrence_from_obs(unstamped, ("2026-07.jsonl", 9), domains),
            store.occurrence_from_obs(boot, None, domains),
            store.occurrence_from_record(transition, ("2026-08.jsonl", 4))[0],
            store.occurrence_from_record(evidence, ("2026-08.jsonl", 70))[0],
            store.occurrence_from_row(row + (ACCOUNT,), kind="legacy",
                                      domains=domains),
            store.occurrence_from_row(row + (None,), kind="cacheOnly",
                                      domains=domains),
        ]
        occs.append(dataclasses.replace(occs[0], occurrence_id="o:literal!"))
        assert {o.kind for o in occs} == {
            "obs", "transition", "evidence", "legacy", "cacheOnly"}
        assert occs[2].occurrence_id.startswith("b:quota_window_snapshots:7#")
        conn.execute("BEGIN IMMEDIATE")
        store.store_occurrences(conn, occs)
        conn.commit()
        back = {item["occurrence"].occurrence_id: item["occurrence"]
                for item in store.read_occurrences(conn)}
        for o in occs:
            got = back[o.occurrence_id]
            assert got == o, o.occurrence_id
            assert dict(got.payload) == dict(o.payload)
            assert ("account" in got.payload) is ("account" in o.payload)
            assert kernel.payload_digest(got.payload) == o.payload_digest
        stored = dict(conn.execute(
            "SELECT occurrence_id, payload_digest "
            "FROM codex_quota_occurrences").fetchall())
        assert all(len(digest) == 32 for digest in stored.values())
        assert {store.decode_occurrence_id(blob) for blob in stored} == {
            o.occurrence_id for o in occs}
        before = conn.total_changes
        conn.execute("BEGIN IMMEDIATE")
        store.store_occurrences(conn, occs)
        conn.commit()
        assert conn.total_changes == before, "a re-store wrote rows"
    finally:
        conn.close()


def test_973_a2_steady_state_writes_only_what_an_arrival_needs(
    tmp_path, monkeypatch,
):
    """A2-8. Detects (machine safety: disk wear): steady-state write
    amplification of the occurrence store. Expected, once a domain is
    known: a new observation at a free key inserts its occurrence, its final
    placement and its counted row and updates nothing (no insert-then-
    relabel); an alias inserts its occurrence and placement only; an
    idempotent re-arrival writes no row of the quota family."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    path = "/codex/root-a/sessions/2026/07/15/rollout-steady.jsonl"
    first = jl.prepare_record(_codex_quota_obs(
        jl, source_path=path, line_offset=180, used_percent=20.0))
    _apply(ns, jr, [first], coordinates=[("2026-07.jsonl", 0)])
    conn = ns["open_cache_db"]()
    try:
        tables = [name for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")
            if name in (*_STORE_TABLES, "quota_window_snapshots")]
        conn.execute("CREATE TABLE t973_steady (event TEXT PRIMARY KEY, "
                     "n INTEGER)")
        for event in ("INSERT", "UPDATE", "DELETE"):
            conn.execute("INSERT INTO t973_steady VALUES (?, 0)", (event,))
            for table in tables:
                conn.execute(
                    f"CREATE TRIGGER t973_steady_{table}_{event} AFTER "
                    f"{event} ON {table} BEGIN UPDATE t973_steady SET "
                    f"n = n + 1 WHERE event = '{event}'; END")
        conn.commit()
    finally:
        conn.close()

    def writes():
        conn = ns["open_cache_db"]()
        try:
            out = dict(conn.execute("SELECT event, n FROM t973_steady"))
            conn.execute("UPDATE t973_steady SET n = 0")
            conn.commit()
            return out
        finally:
            conn.close()

    fresh = jl.prepare_record(_codex_quota_obs(
        jl, source_path=path, line_offset=241, used_percent=21.0,
        captured_at_utc="2026-07-15T10:05:00+00:00"))
    _apply(ns, jr, [fresh], coordinates=[("2026-07.jsonl", 100)])
    assert writes() == {"INSERT": 3, "UPDATE": 0, "DELETE": 0}
    alias = jl.prepare_record(_codex_quota_obs(
        jl, source_path=path, line_offset=302, used_percent=21.0,
        captured_at_utc="2026-07-15T10:05:00+00:00"))
    _apply(ns, jr, [alias], coordinates=[("2026-07.jsonl", 200)])
    assert writes() == {"INSERT": 2, "UPDATE": 0, "DELETE": 0}
    _apply(ns, jr, [fresh, alias], coordinates=[
        ("2026-07.jsonl", 100), ("2026-07.jsonl", 200)])
    assert writes() == {"INSERT": 0, "UPDATE": 0, "DELETE": 0}
    assert [row[0] for row in _quota_rows_for_path(ns, path)] == [180, 241]


# ==========================================================================
# #973 Amendment A3 — key-local occurrence identity (A3-1) and the withheld
# presentation (A3-3)
# ==========================================================================

_A3_PATH = "/codex/root-a/sessions/2026/07/15/rollout-a3.jsonl"


@pytest.mark.parametrize("first", ["canonical", "reused"])
def test_973_a3_inconsistent_reuse_of_an_occurrence_id_is_never_certified(
    tmp_path, monkeypatch, first,
):
    """A3-1. Detects (stored data): an occurrence id the journal keeps for
    a record whose content no longer hashes to it (a content id carried over
    onto another reading) being taken as the occurrence the id names. Keyed
    by its id alone the second record was the first one's idempotent
    re-arrival, so recovery certified a prefix in which one reading was
    silently dropped; keyed by domain and key it would be a second
    occurrence of one id. Expected, in either arrival order: the later
    arrival is refused, exactly one occurrence holds the id, and recovery
    reports `inconsistentOccurrenceId` with no certificate minted."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    canonical = jl.prepare_record(_codex_quota_obs(
        jl, source_path=_A3_PATH, line_offset=180, used_percent=20.0))
    reused = json.loads(json.dumps(canonical))
    reused["payload"]["line_offset"] = 241
    reused["payload"]["used_percent"] = 31.0

    def verifies(record):
        return jl.content_id({k: v for k, v in record.items()
                              if k not in ("v", "id")}) == record["id"]

    assert verifies(canonical) and not verifies(reused)
    assert reused["id"] == canonical["id"]
    order = [canonical, reused] if first == "canonical" else [reused, canonical]
    jr.append_records(order)
    _clear_codex_derived_rows(ns)
    # One record per unit: each arrival is checked against the other's store.
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", 1)
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is False, coverage
    assert coverage["remainder"]["reason"] == "inconsistentOccurrenceId"
    assert not _coverage_state(ns, jr)[0]
    conn = _raw_cache()
    try:
        held = [r for r in _stored(conn)
                if r["occurrence_id"] == canonical["id"]]
        marker = store.inconsistent_occurrence(conn)
    finally:
        conn.close()
    assert [r["line_offset"] for r in held] == [
        180 if first == "canonical" else 241]
    assert marker is not None and marker["occurrenceId"] == canonical["id"]


def test_973_doctor_names_the_rebuild_that_clears_an_inconsistent_marker(
    tmp_path, monkeypatch, capsys,
):
    """#973 FR1 (F8). Detects (accuracy): Doctor telling a user whose quota
    recovery parked on `inconsistentOccurrenceId` to retry with `cache-sync
    --source codex`, which can never succeed: the marker that parks it is
    removed only with the store it describes. Expected: the remediation
    names `cache-sync --source codex --rebuild`, and that command clears
    the marker and the parked recovery; other reasons keep theirs."""
    from types import SimpleNamespace
    ns, jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    cache = importlib.import_module("_cctally_cache")
    doctor = importlib.import_module("_cctally_doctor")
    lib_doctor = importlib.import_module("_lib_doctor")
    provider = tmp_path / "codex-provider"
    (provider / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    path = "/codex/root-a/rollout-inconsistent.jsonl"
    jr.append_record(_codex_quota_obs(jl, source_path=path, line_offset=10))
    _clear_codex_derived_rows(ns)
    conn = _raw_cache()
    try:
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES (?, ?)",
            (store.INCONSISTENT_KEY, json.dumps({"occurrenceId": "x"})))
        conn.commit()
    finally:
        conn.close()
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["remainder"]["reason"] == "inconsistentOccurrenceId"
    parked = doctor._load_codex_quota_recovery_parked_for_doctor()
    assert parked == "inconsistentOccurrenceId"
    for reason, command in (
            (parked, "`cctally cache-sync --source codex --rebuild`"),
            ("attemptsExhausted", "`cctally cache-sync --source codex`")):
        remediation = lib_doctor._with_parked_recovery(
            SimpleNamespace(codex_quota_recovery_parked=reason),
            lib_doctor.CheckResult(
                id="data.codex_quota", title="Codex quota", severity="ok",
                summary="ok", remediation=None, details={})).remediation
        assert command in remediation, (reason, remediation)
    assert "--rebuild" not in remediation
    capsys.readouterr()
    assert ns["main"](["cache-sync", "--source", "codex", "--rebuild"]) == 0, (
        capsys.readouterr().err)
    conn = ns["open_cache_db"]()
    try:
        assert store.inconsistent_occurrence(conn) is None
        assert cache.codex_quota_recovery_parked(conn) is None
    finally:
        conn.close()
    assert doctor._load_codex_quota_recovery_parked_for_doctor() is None


def test_973_a3_ids_resolve_at_their_key_for_every_kind(
    tmp_path, monkeypatch,
):
    """A3-1. Detects (stored data): an occurrence identity that changes when
    its lookup moves from the global id index to the domain and key. A
    bootstrap id names a cache rowid that cutover re-exports reuse, and its
    table name no longer travels in the stored id; local `legacy` and
    `cacheOnly` ids carry no coordinate. Expected: two bootstrap exports of
    one reading under one id are one occurrence, the same rowid under
    another table or another rowid of the same table are distinct ones, the
    quota table's id is stored as its tag, digest and rowid only, every id
    decodes to itself, local and verified journal ids are canonical, a
    literal fallback is exceptional, and a re-store finds every occurrence
    present at its key."""
    ns, _jr, jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    reading = dict(source_path=_A3_PATH, line_offset=302, used_percent=12.25)
    exports = [
        dict(_codex_quota_obs(jl, **reading),
             id=jl.bootstrap_id("quota_window_snapshots", 7)),
        dict(_codex_quota_obs(jl, **reading),
             id=jl.bootstrap_id("quota_window_snapshots", 7)),
        dict(_codex_quota_obs(jl, **reading),
             id=jl.bootstrap_id("quota_window_snapshots", 8)),
        dict(_codex_quota_obs(jl, **reading),
             id=jl.bootstrap_id("weekly_usage_snapshots", 7)),
    ]
    obs = jl.prepare_record(_codex_quota_obs(
        jl, source_path=_A3_PATH, line_offset=180, account=ACCOUNT))
    row = tuple(dict(obs["payload"], line_offset=424).get(col)
                for col in store.QUOTA_COLS)
    conn = ns["open_cache_db"]()
    try:
        domains = store.DomainResolver(conn)
        boots = [store.occurrence_from_obs(r, None, domains) for r in exports]
        local = [store.occurrence_from_row(row + (ACCOUNT,), kind="legacy",
                                           domains=domains),
                 store.occurrence_from_row(row + (None,), kind="cacheOnly",
                                           domains=domains)]
        verified = store.occurrence_from_obs(obs, ("2026-07.jsonl", 0),
                                             domains)
        literal = dataclasses.replace(verified, occurrence_id="o:literal!")
        occs = [*boots, *local, verified, literal]
        assert boots[0].occurrence_id == boots[1].occurrence_id
        conn.execute("BEGIN IMMEDIATE")
        store.store_occurrences(conn, occs)
        conn.commit()
        stored = {store.decode_occurrence_id(blob): bytes(blob)
                  for (blob,) in conn.execute(
                      "SELECT occurrence_id FROM codex_quota_occurrences")}
        assert len(stored) == len(occs) - 1  # the re-export is one occurrence
        assert set(stored) == {o.occurrence_id for o in occs}
        assert len(stored[boots[0].occurrence_id]) == 1 + 8 + 8, stored
        exceptional = {store.decode_occurrence_id(blob) for (blob,) in
                       conn.execute("SELECT occurrence_id FROM "
                                    "codex_quota_occurrences "
                                    "WHERE exceptional = 1")}
        assert exceptional == {"o:literal!"}
        assert all(store.canonical_occurrence_id(o)
                   for o in (*boots, *local, verified))
        assert not store.canonical_occurrence_id(literal)
        before = conn.total_changes
        conn.execute("BEGIN IMMEDIATE")
        again = store.store_occurrences(conn, occs)
        conn.commit()
        assert conn.total_changes == before, "a re-store wrote rows"
        assert set(again.status.values()) == {"present"}
        assert all(store.stored_placement(conn, o) == store.UNPLACED
                   for o in occs)
    finally:
        conn.close()


def _a3_withheld_store(tmp_path, monkeypatch):
    """Three observations recovered and placed, as-of pinned."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-15T12:30:00Z")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    for index in range(3):
        jr.append_record(_codex_quota_obs(
            jl, source_path=_A3_PATH, line_offset=100 + index * 50,
            captured_at_utc=f"2026-07-15T10:{index:02d}:00+00:00",
            used_percent=10.0 + index))
    _clear_codex_derived_rows(ns)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    return ns, jr, jl


def _a3_quota(ns, capsys, leaf, *extra, as_json=True):
    argv = ["codex", "quota", leaf, *extra, "--no-sync"]
    if as_json:
        argv.append("--json")
    capsys.readouterr()
    code = ns["main"](argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


_A3_LEAVES = {
    "history": ((), "windows", 1),
    "statusline": ((), "windows", 1),
    "forecast": ((), "forecasts", 1),
    "blocks": ((), "blocks", 1),
    "breakdown": (("--root-key", "root-a", "--limit-key", "limit-primary",
                   "--reset-at", "2026-07-15T15:00:00Z", "--speed",
                   "standard"), "milestones", 2),
}


@pytest.mark.parametrize("leaf", sorted(_A3_LEAVES))
def test_973_a3_withheld_quota_reads_say_so_on_every_leaf(
    tmp_path, monkeypatch, capsys, leaf,
):
    """A3-3. Detects (accuracy): a quota read the recovery obligation
    withholds presented as genuinely empty history. On the operator's store
    withheld reads returned `windows: []` with no marker, the human output
    said there was no history, and `breakdown` reported a selector error
    for a block it never looked at. Expected: every leaf carries
    `withheldReason: quotaRecoveryPending` on its own schema version with an
    empty result, `breakdown` is a version-2 unavailable response without
    `identity` or `block` that exits 3, the human output says the quota is
    withheld and nothing else, an unparsable `--reset-at` is still a usage
    error, and once the obligation clears the read omits the field and is
    byte-identical to the read before it was armed."""
    ns, _jr, _jl = _a3_withheld_store(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    argv, result, version = _A3_LEAVES[leaf]
    available = (_a3_quota(ns, capsys, leaf, *argv)[:2],
                 _a3_quota(ns, capsys, leaf, *argv, as_json=False)[:2])
    assert available[0][0] == 0, available
    assert "withheldReason" not in json.loads(available[0][1])
    if leaf in ("history", "blocks"):
        assert json.loads(available[0][1])[result], "the store reads empty"
    conn = _raw_cache()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache.arm_codex_quota_obligation(conn, "placementOverflow")
        conn.commit()
    finally:
        conn.close()
    code, out, err = _a3_quota(ns, capsys, leaf, *argv)
    assert out, (code, err)
    payload = json.loads(out)
    assert code == (3 if leaf == "breakdown" else 0), out
    assert payload["schemaVersion"] == version
    assert payload["withheldReason"] == "quotaRecoveryPending"
    assert payload[result] == []
    assert payload["source"] == "codex"
    if leaf == "breakdown":
        assert "identity" not in payload and "block" not in payload
        assert payload["speed"] == "standard"
    code, text, _err = _a3_quota(ns, capsys, leaf, *argv, as_json=False)
    assert code == (3 if leaf == "breakdown" else 0)
    assert "withheld while quota recovery is pending" in text
    assert not re.search(r"No Codex|unavailable|candidates", text), text
    if leaf == "breakdown":
        bad = list(argv)
        bad[bad.index("--reset-at") + 1] = "2026-07-15"
        assert _a3_quota(ns, capsys, leaf, *bad)[0] == 2
    conn = ns["open_cache_db"]()
    try:
        assert cache.drive_codex_quota_obligation(
            conn, budget_s=None) == "clear"
    finally:
        conn.close()
    assert (_a3_quota(ns, capsys, leaf, *argv)[:2],
            _a3_quota(ns, capsys, leaf, *argv, as_json=False)[:2]) == available


_UPGRADE = "062_codex_quota_occurrences"
_BIG = "/codex/root-a/big.jsonl"
_LEGACY = "/codex/root-a/legacy.jsonl"
_RECIPROCAL = "/codex/root-a/reciprocal.jsonl"
_QUALIFY = "/codex/root-a/qualify.jsonl"
_BIG_ROWS = 45_000


def _raw_cache():
    import sqlite3
    core = importlib.import_module("_cctally_core")
    conn = sqlite3.connect(str(core.CACHE_DB_PATH), timeout=30.0)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


#: The occurrence store's tables (#973 A2-5).
_STORE_TABLES = ("codex_quota_occurrences", "codex_quota_placements",
                 "codex_quota_dirty_domains", "codex_quota_domains",
                 "codex_quota_identities", "codex_quota_limit_keys",
                 "codex_quota_segments", "codex_quota_file_identities")


def _downgrade_cache_to_061():
    """A genuine prior-schema store: the recipe of
    `build_per_migration_062_codex_quota_occurrences`."""
    conn = _raw_cache()
    try:
        for table in _STORE_TABLES:
            conn.execute(f"DROP TABLE {table}")
        conn.execute("DROP TABLE codex_quota_reread_debt")
        conn.execute("DELETE FROM schema_migrations WHERE name = ?", (_UPGRADE,))
        conn.execute("DELETE FROM cache_meta WHERE key = ?",
                     ("codex_quota_recovery_obligation",))
        conn.execute("PRAGMA user_version=61")
        conn.commit()
    finally:
        conn.close()


def _table_present(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name=?", (name,)).fetchone() is not None


def _prior_schema_store(ns, jr, jl):
    """Journal the aliased, reciprocal and 13/14 readings, downgrade the cache
    to 061, and give it main's rows: the journal's (first arrival wins), a
    45,000-row identity and one row no journal record explains."""
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    journaled = []
    for offset in (180, 241):  # aliases: one reading at two drifted offsets
        journaled.append(_codex_quota_obs(
            jl, source_path=DRIFTED, line_offset=offset, used_percent=42.0))
    x_at, y_at = "2026-07-15T10:01:00+00:00", "2026-07-15T10:02:00+00:00"
    for offset, captured in ((100, x_at), (200, y_at), (200, x_at),
                             (100, y_at)):  # a reciprocal pair
        journaled.append(_codex_quota_obs(
            jl, source_path=_RECIPROCAL, line_offset=offset,
            captured_at_utc=captured, used_percent=7.0))
    journaled.append(_codex_quota_obs(  # the 14% of the 13/14 pair
        jl, source_path=_QUALIFY, line_offset=300, used_percent=14.0))
    for record in journaled:
        jr.append_record(record)
    _downgrade_cache_to_061()
    conn = _raw_cache()
    try:
        assert not _table_present(conn, "codex_quota_occurrences")
        conn.execute("BEGIN IMMEDIATE")
        jr._apply_quota_records(
            conn, [jl.prepare_record(r) for r in journaled], quiet=True)
        columns = ("source, source_root_key, source_path, line_offset, "
                   "captured_at_utc, observed_slot, logical_limit_key, "
                   "limit_id, limit_name, window_minutes, used_percent, "
                   "resets_at_utc, plan_type, account_key")
        base = dt.datetime(2026, 7, 8, tzinfo=dt.timezone.utc)
        conn.executemany(
            f"INSERT INTO quota_window_snapshots ({columns}) VALUES "
            "('codex', 'root-a', ?, ?, ?, 'primary', 'limit-primary', "
            "'codex', 'codex', 10080, ?, ?, 'pro', NULL)",
            [(_BIG, 1_000 + index * 10,
              (base + dt.timedelta(seconds=index)).isoformat(),
              float(index % 100), RESET) for index in range(_BIG_ROWS)])
        conn.execute(
            f"INSERT INTO quota_window_snapshots ({columns}) VALUES "
            "('codex', 'root-a', ?, 50, '2026-07-14T09:00:00+00:00', "
            "'secondary', 'limit-legacy', 'legacy-id', 'Legacy', 300, 61.5, "
            "'2026-07-14T12:00:00+00:00', 'team', ?)", (_LEGACY, ACCOUNT))
        # A completed cursor for the 13/14 identity: it is present.
        conn.execute(
            "INSERT INTO codex_session_files (path, size_bytes, mtime_ns, "
            "last_byte_offset, last_ingested_at, source_root_key) VALUES "
            "(?, 400, 1, 400, '2026-07-15T12:00:00Z', 'root-a')", (_QUALIFY,))
        conn.commit()
    finally:
        conn.close()


def _legacy_row():
    conn = _raw_cache()
    try:
        return conn.execute(
            "SELECT line_offset, captured_at_utc, observed_slot, "
            "logical_limit_key, limit_id, limit_name, window_minutes, "
            "used_percent, resets_at_utc, plan_type, account_key "
            "FROM quota_window_snapshots WHERE source_path = ?",
            (_LEGACY,)).fetchall()
    finally:
        conn.close()


def _quota_family_tables(conn):
    """Every table the quota placement writes: the materialized rows and
    every `codex_quota_*` table, whatever the store's shape (#973 A2-1: C8
    counts every change in the transaction)."""
    return [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND (name = 'quota_window_snapshots' OR name LIKE 'codex_quota_%') "
        "ORDER BY name")]


def _count_rows_per_transaction(monkeypatch, jr, per_txn, *, stop_after=None,
                                stop_when=None):
    """Instrument every family placement writes and record, after each
    committed unit of the recovery leg, how many rows that unit changed.
    ``stop_after`` interrupts the leg after that many units; ``stop_when``
    after the first unit whose committed recovery progress record (a dict, or
    None) it accepts."""
    conn = _raw_cache()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t973_txn "
                     "(id INTEGER PRIMARY KEY CHECK (id = 1), n INTEGER)")
        conn.execute("INSERT OR REPLACE INTO t973_txn VALUES (1, 0)")
        for table in _quota_family_tables(conn):
            for event in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(
                    f"CREATE TRIGGER IF NOT EXISTS t973_txn_{table}_{event} "
                    f"AFTER {event} ON {table} BEGIN "
                    "UPDATE t973_txn SET n = n + 1 WHERE id = 1; END")
        conn.commit()
    finally:
        conn.close()

    class Interrupted(Exception):
        pass

    def between(_committed):
        conn = _raw_cache()
        try:
            (count,) = conn.execute("SELECT n FROM t973_txn").fetchone()
            conn.execute("UPDATE t973_txn SET n = 0")
            conn.commit()
        finally:
            conn.close()
        per_txn.append(count)
        if stop_after is not None and len(per_txn) >= stop_after:
            raise Interrupted
        if stop_when is not None and stop_when(_recovery_progress()):
            raise Interrupted
    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", between)
    return Interrupted


def test_973_upgrade_indexes_a_prior_schema_store_in_bounded_units(
    tmp_path, monkeypatch,
):
    """Detects (install/upgrade, machine safety, stored data): an upgrade
    that indexes the pre-#973 history in one unbounded transaction (45,000
    rows changed under the writer flocks), that loses a row no journal
    record explains or rewrites its payload, that keeps both drifted aliases
    or a reciprocal pair counted twice, that owes no requalification read to
    a present identity, that restarts from scratch after an interruption, or
    that a stats rebuild arriving before the migration, or a skipped 062,
    lets touch the new tables (C12). After it, a second covered rebuild
    writes nothing."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    db = importlib.import_module("_cctally_db")
    _prior_schema_store(ns, jr, jl)
    legacy_before = _legacy_row()
    assert len(legacy_before) == 1

    # A stats rebuild before the migration runs main's path (C12).
    _rebuild(jr)
    conn = _raw_cache()
    try:
        assert not _table_present(conn, "codex_quota_occurrences")
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE name = ?",
                            (_UPGRADE,)).fetchone() is None
    finally:
        conn.close()

    # `db skip`: main's behaviour and no obligation; `db unskip`: the
    # migration runs on the next open and arms the upgrade.
    import argparse
    assert db.cmd_db_skip(argparse.Namespace(name=_UPGRADE, reason="t")) == 0
    conn = ns["open_cache_db"]()
    try:
        assert not cache.codex_quota_placement_active(conn)
        assert cache.read_codex_quota_obligation(conn) is None
    finally:
        conn.close()
    assert db.cmd_db_unskip(argparse.Namespace(name=_UPGRADE)) == 0
    conn = ns["open_cache_db"]()
    try:
        assert cache.codex_quota_placement_active(conn)
        assert cache.read_codex_quota_obligation(conn)["reason"] == "upgrade"
        assert _stored(conn) == []
    finally:
        conn.close()

    # Interrupted mid-indexing, then resumed.
    per_txn: list = []
    interrupted = _count_rows_per_transaction(
        monkeypatch, jr, per_txn, stop_after=3)
    conn = ns["open_cache_db"]()
    try:
        with pytest.raises(interrupted):
            cache.drive_codex_quota_obligation(conn, budget_s=None)
        assert cache.read_codex_quota_obligation(conn) is not None
        assert conn.execute(
            "SELECT 1 FROM cache_meta WHERE key = "
            "'codex_quota_indexing_progress'").fetchone() is not None, (
            "the indexing position was not kept across the interruption")
        converted = len(_stored(conn, kind="legacy"))
        assert 0 < converted < _BIG_ROWS + 1
    finally:
        conn.close()
    _count_rows_per_transaction(monkeypatch, jr, per_txn)
    conn = ns["open_cache_db"]()
    try:
        assert cache.drive_codex_quota_obligation(
            conn, budget_s=None) == "clear"
    finally:
        conn.close()
    assert max(per_txn) <= 20_000, f"an unbounded transaction: {per_txn}"
    assert sum(1 for n in per_txn if n) >= 3, per_txn

    valid, covered, _cursor, obligation = _coverage_state(ns, jr)
    assert obligation is None and valid and covered == _safe_hw(jr)
    conn = _raw_cache()
    try:
        assert importlib.import_module(
            "_lib_codex_quota_store").outstanding_placement_work(conn) == 0
        assert len(_stored(conn, kind="legacy")) == _BIG_ROWS + 1
        assert conn.execute(
            "SELECT COUNT(*) FROM quota_window_snapshots WHERE source_path "
            "= ?", (_BIG,)).fetchone() == (_BIG_ROWS,)
        debt = conn.execute(
            "SELECT source_root_key, source_path, reason FROM "
            "codex_quota_reread_debt ORDER BY source_path").fetchall()
    finally:
        conn.close()
    assert _legacy_row() == legacy_before, "the legacy payload changed"
    assert [row[0] for row in _quota_rows_for_path(ns, DRIFTED)] == [180]
    assert sorted(row[1] for row in _quota_rows_for_path(ns, _RECIPROCAL)) == [
        "2026-07-15T10:01:00+00:00", "2026-07-15T10:02:00+00:00"]
    assert [row[5] for row in _quota_rows_for_path(ns, _QUALIFY)] == [14.0]
    assert debt == [("root-a", _QUALIFY, "upgradeQualification")]

    # Converged: two covered rebuilds write nothing to the quota rows, the
    # anchor summaries or the accounting change feed.
    conn = _raw_cache()
    try:
        conn.execute("CREATE TABLE t973_after (n INTEGER)")
        conn.execute("INSERT INTO t973_after VALUES (0)")
        for table in ("quota_window_snapshots", "codex_reset_anchor_evidence",
                      "codex_accounting_change_log", *_STORE_TABLES):
            for event in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(
                    f"CREATE TRIGGER t973_after_{table}_{event} AFTER {event} "
                    f"ON {table} BEGIN UPDATE t973_after SET n = n + 1; END")
        conn.commit()
    finally:
        conn.close()
    for _ in range(2):
        assert _rebuild(jr).quota_cache_coverage["status"] == "covered"
    conn = _raw_cache()
    try:
        assert conn.execute("SELECT n FROM t973_after").fetchone() == (0,)
    finally:
        conn.close()
    # The requalification read drains the upgrade's debt (spec 5.10 step 3):
    # the identity's rollout no longer exists, so its history is kept.
    _sync(ns)
    conn = _raw_cache()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_quota_reread_debt").fetchone() == (0,)
    finally:
        conn.close()
    assert [row[5] for row in _quota_rows_for_path(ns, _QUALIFY)] == [14.0]


@pytest.mark.parametrize("quota_rows", [True, False])
def test_973_quota_only_store_is_not_a_fresh_install(
    tmp_path, monkeypatch, quota_rows,
):
    """Detects (install/upgrade): a cache holding Codex quota rows and nothing
    else, with no `schema_migrations`, classified a fresh install, so 062 is
    stamped without arming the upgrade and those rows are never indexed."""
    ns, _jr, _jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    db = importlib.import_module("_cctally_db")
    cache = importlib.import_module("_cctally_cache")
    core.CACHE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = _raw_cache()
    try:
        db._apply_cache_schema(conn)
        conn.execute("DROP TABLE IF EXISTS schema_migrations")
        if quota_rows:
            conn.execute(
                "INSERT INTO quota_window_snapshots (source, source_root_key, "
                "source_path, line_offset, captured_at_utc, observed_slot, "
                "logical_limit_key, window_minutes, used_percent, "
                "resets_at_utc) VALUES ('codex', 'root-a', 'r.jsonl', 10, "
                "'2026-07-15T10:00:00+00:00', 'primary', 'limit-primary', "
                "300, 10.0, ?)", (RESET,))
        conn.execute("PRAGMA user_version=0")
        conn.commit()
    finally:
        conn.close()
    conn = ns["open_cache_db"]()
    try:
        obligation = cache.read_codex_quota_obligation(conn)
    finally:
        conn.close()
    if quota_rows:
        assert obligation is not None and obligation["reason"] == "upgrade"
    else:
        assert obligation is None


def test_973_verify_worker_drives_the_obligation_to_completion(
    tmp_path, monkeypatch,
):
    """Detects (stored data): the detached `_codex-quota-verify` worker the
    hook requests never driving the recovery obligation, so on a hook-only
    install the cleared quota history is never restored and the projection
    stays gated."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    quota = importlib.import_module("_cctally_quota")
    ns["open_cache_db"]().close()
    path = "/codex/root-a/rollout.jsonl"
    jr.append_record(_codex_quota_obs(jl, source_path=path, line_offset=10))
    _clear_codex_derived_rows(ns)
    assert _coverage_state(ns, jr)[3] is not None
    logged = []
    quota._drive_codex_quota_recovery_obligation(
        lambda *a, **k: logged.append(a))
    valid, covered, _cursor, obligation = _coverage_state(ns, jr)
    assert obligation is None and valid and covered == _safe_hw(jr)
    assert [row[0] for row in _quota_rows_for_path(ns, path)] == [10]
    assert logged == []


# ==========================================================================
# #973 T4 — the walk rule, the raw certificate and requalification (5.5, 5.6)
# ==========================================================================

_T4_LIMITS = {"limit_id": "codex", "limit_name": "codex"}


def _t4_quota_line(used_percent, *, timestamp="2026-07-20T10:02:00.000Z"):
    """A token_count line carrying one weekly reading, as Codex writes it."""
    return {
        "timestamp": timestamp, "type": "event_msg",
        "payload": {"type": "token_count", "info": {
            "last_token_usage": {
                "input_tokens": 60, "cached_input_tokens": 0,
                "output_tokens": 40, "reasoning_output_tokens": 0,
                "total_tokens": 100},
            "total_token_usage": {"total_tokens": 100},
            "rate_limits": dict(_T4_LIMITS, primary={
                "used_percent": used_percent, "window_minutes": 10080,
                "resets_at": 1785150000})}},
    }


def _t4_store(tmp_path, monkeypatch, *, used_percent=14.0):
    ns, jr, jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    rollout = provider / "sessions" / "2026" / "07" / "20" / ROLLOUT_NAME
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    records = token_records(0, session_id="t4") + [_t4_quota_line(used_percent)]
    write_rollout(rollout, records)
    return ns, jr, jl, rollout, records


def _t4_rewrite(rollout, records, *, tail: bytes = b""):
    """Codex rewriting the rollout: the same lines into a new file (a new
    inode), so the walk re-reads it from byte zero."""
    fresh = rollout.with_name(rollout.name + ".tmp")
    write_rollout(fresh, records)
    if tail:
        with open(fresh, "ab") as handle:
            handle.write(tail)
    fresh.replace(rollout)


def _t4_quota_journal(jr, jl):
    """``(occurrence kind, used_percent)`` of every Codex quota record of the
    journal, in journal order: ``obs`` or the occurrence kind."""
    core = importlib.import_module("_cctally_core")
    out = []
    for seg in jr.list_segments():
        for raw in (core.JOURNAL_DIR / seg).read_bytes().splitlines():
            rec = jl.decode_line(raw)
            if rec is None:
                continue
            body = rec.get("payload") or {}
            if body.get("kind") == "quota_window_snapshot" and rec["t"] == "obs":
                out.append(("obs", body["used_percent"]))
            elif body.get("kind") == "codex_quota_occurrence":
                out.append((body["occurrence"], body["quota"]["used_percent"]))
    return out


def _t4_row(ns, rollout):
    """The stored rows of the rollout, with their owner and canonical reset.
    The owner's two spellings of "no account" are one value (spec 5.12)."""
    conn = ns["open_cache_db"]()
    try:
        rows = conn.execute(
            "SELECT line_offset, captured_at_utc, resets_at_utc, "
            "canonical_resets_at_utc, account_key, used_percent "
            "FROM quota_window_snapshots WHERE source='codex' "
            "AND source_path=? ORDER BY line_offset", (str(rollout),)).fetchall()
    finally:
        conn.close()
    return [row[:4] + (None if row[4] == "unattributed" else row[4],) + row[5:]
            for row in rows]


def _t4_debt(ns):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT source_path, reason FROM codex_quota_reread_debt "
            "ORDER BY source_path").fetchall()
    finally:
        conn.close()


def _t4_set(records, used_percent):
    records[-1] = _t4_quota_line(used_percent,
                                 timestamp=records[-1]["timestamp"])


@pytest.mark.parametrize("order", ["walk-first", "rebuild-first"])
def test_973_correction_replaces_the_journal_value_once_in_either_order(
    tmp_path, monkeypatch, order,
):
    """Detects (stored data, accuracy): a rollout correcting a journaled
    reading in place (14% -> 13% at the same line) either never reaching the
    cache or being stored beside the old value. Through the walk-first order
    and the stats-rebuild order alike, the cache holds one 13% row with the
    same offset, capture, reset, canonical reset and owner; the journal gains
    exactly one transition; and the correction survives a destructive clear
    plus the rollout's removal, while a re-read appends nothing."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    _sync(ns)
    (before,) = _t4_row(ns, rollout)
    assert before[-1] == 14.0
    _t4_set(records, 13.0)
    _t4_rewrite(rollout, records)
    if order == "rebuild-first":
        _clear_codex_derived_rows(ns)
        _rebuild(jr)
    _sync(ns)
    assert _t4_row(ns, rollout) == [before[:-1] + (13.0,)]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0), ("transition", 13.0)]
    assert _t4_debt(ns) == []

    # A re-read of the same generation appends nothing.
    _t4_rewrite(rollout, records)
    _sync(ns)
    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0), ("transition", 13.0)]
    assert _t4_row(ns, rollout) == [before[:-1] + (13.0,)]

    # Journal-only history: the rollout is gone and the cache is cleared.
    rollout.unlink()
    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert [row[-1] for row in _t4_row(ns, rollout)] == [13.0]


def test_973_chain_of_corrections_reconstructs_every_generation(
    tmp_path, monkeypatch,
):
    """Detects (stored data): a correction chain 14 -> 13 -> 12 -> 14 -> 13
    at one line stopping, looping or reconstructing a different value than
    the walk stored. After each generation the walk and a clear-and-rebuild
    reconstruction agree on that generation's value (spec 5.5, Q18), and a
    return to an earlier value appends one transition, not a duplicate."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    _sync(ns)
    for value in (13.0, 12.0, 14.0, 13.0):
        _t4_set(records, value)
        _t4_rewrite(rollout, records)
        _sync(ns)
        assert [row[-1] for row in _t4_row(ns, rollout)] == [value]
        _clear_codex_derived_rows(ns)
        _rebuild(jr)
        _sync(ns)
        assert [row[-1] for row in _t4_row(ns, rollout)] == [value], value
    assert _t4_quota_journal(jr, jl) == [
        ("obs", 14.0), ("transition", 13.0), ("transition", 12.0),
        ("transition", 14.0), ("transition", 13.0)]


def _t4_rejected_line():
    line = _t4_quota_line(15.0, timestamp="2026-07-20T10:05:00.000Z")
    del line["payload"]["info"]["rate_limits"]["primary"]["used_percent"]
    return (json.dumps(line, separators=(",", ":")) + "\n").encode()


@pytest.mark.parametrize("case", [
    "torn-tail", "malformed-line", "rejected-candidate", "growing-file"])
def test_973_incomplete_generation_retains_evidence_and_never_corrects(
    tmp_path, monkeypatch, case,
):
    """Detects (accuracy, stored data): a correction applied from a read that
    cannot prove it saw the whole generation -- a torn trailing line, a
    malformed line, a quota candidate the parser rejected, or a file that
    grew while it was read (the container re-selected at commit differs).
    Such a read must keep the journal's 14% and retain the raw 13% as one
    evidence record, never a transition; re-reading the same incomplete
    generation appends nothing more (a persistent loser costs one record)."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    _sync(ns)
    _t4_set(records, 13.0)
    tail = {"torn-tail": b'{"timestamp":"2026-07-20T10:06:00.000Z","ty',
            "malformed-line": b"this is not json\n",
            "rejected-candidate": _t4_rejected_line(),
            "growing-file": b""}[case]
    _t4_rewrite(rollout, records, tail=tail)
    cache = importlib.import_module("_cctally_cache")
    if case == "growing-file":
        real = cache._codex_generation_for_read

        def growing(**kwargs):
            # Codex appends after the read finished, before the commit.
            with open(rollout, "ab") as handle:
                handle.write((json.dumps(token_records(
                    1, session_id="t4", start_minute=9)[-1],
                    separators=(",", ":")) + "\n").encode())
            return real(**kwargs)

        monkeypatch.setattr(cache, "_codex_generation_for_read", growing)
    _sync(ns)
    assert [row[-1] for row in _t4_row(ns, rollout)] == [14.0]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0), ("evidence", 13.0)]
    if case == "growing-file":
        # Once the file is quiet, a complete read of it corrects.
        monkeypatch.setattr(cache, "_codex_generation_for_read", real)
        records.append(token_records(1, session_id="t4", start_minute=9)[-1])
        _t4_rewrite(rollout, records)
        _sync(ns)
        assert [row[-1] for row in _t4_row(ns, rollout)] == [13.0]
        assert _t4_quota_journal(jr, jl) == [
            ("obs", 14.0), ("evidence", 13.0), ("transition", 13.0)]
        return
    _t4_rewrite(rollout, records, tail=tail)
    _sync(ns)
    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert [row[-1] for row in _t4_row(ns, rollout)] == [14.0]
    assert _t4_quota_journal(jr, jl).count(("evidence", 13.0)) == 1
    assert ("transition", 13.0) not in _t4_quota_journal(jr, jl)


def test_973_contradiction_after_a_correction_keeps_the_earlier_position(
    tmp_path, monkeypatch,
):
    """Detects (accuracy): after an A->B correction at K, a complete
    generation showing B at K and A again at a later line Y. Counting both,
    or counting B at K, would store a reading the rollout contradicts. The
    walk journals A at Y; the match then fails and the sweep re-places: A is
    counted at K (K precedes Y) and B, with no eligible key, is a conflict
    that is never counted (spec 5.5)."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    _sync(ns)
    (k_row,) = _t4_row(ns, rollout)
    original = records[-1]
    _t4_set(records, 13.0)
    _t4_rewrite(rollout, records)
    _sync(ns)
    assert [row[-1] for row in _t4_row(ns, rollout)] == [13.0]
    records.append(original)  # A again, at Y > K, same capture instant
    _t4_rewrite(rollout, records)
    _sync(ns)
    assert [(row[0], row[-1]) for row in _t4_row(ns, rollout)] == [
        (k_row[0], 14.0)]
    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert [(row[0], row[-1]) for row in _t4_row(ns, rollout)] == [
        (k_row[0], 14.0)]


def test_973_drifted_rewrite_is_an_alias_never_a_second_reading(
    tmp_path, monkeypatch,
):
    """Detects (accuracy): the walk-first alias order. Codex rewriting a
    rollout with a line inserted before the reading moves it to a new offset;
    the reading is counted at its first key already, so the walk appends
    nothing and stores it once, and a clear-and-rebuild still stores it once
    (spec 5.6: an ordinary relocation)."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    _sync(ns)
    rows = _t4_row(ns, rollout)
    records.insert(2, token_records(1, session_id="t4", start_minute=1)[-1])
    _t4_rewrite(rollout, records)
    _sync(ns)
    assert _t4_row(ns, rollout) == rows
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0)]
    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert [row[-1] for row in _t4_row(ns, rollout)] == [14.0]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0)]


def test_973_unexplained_dedupe_hit_owes_a_reread_and_keeps_the_reading(
    tmp_path, monkeypatch,
):
    """Detects (stored data): a walk whose `obs` append meets a journal record
    the fold lacks (the cache lost the row without arming the obligation, as
    an applier that lags does). The reading must stay stored and a reread be
    owed, not silently dropped as a dedupe; the requalification read keeps
    the debt until the journal record reaches the fold (the journal's natural
    key carries no value), and once recovery applied it the read retires the
    debt. The fold frontier stands past the record (a rebuild minted it),
    so the drain's fold catch-up (F5) has nothing to apply: only recovery
    explains the dedupe.

    #973 FR1 (F6). Also detects (machine safety): the kept debt being read
    again by every later drain while nothing it waits for changed (a full
    rollout read per hook tick). It is read again only once its backoff
    has passed, or as soon as the fold frontier moves."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    now = [1_800_000_000.0]
    monkeypatch.setattr(cache, "_CODEX_DEBT_WAIT_CLOCK", lambda: now[0],
                        raising=False)
    reads = []
    real_read = cache._codex_requalification_read

    def counting_read(conn, identity):
        reads.append(identity)
        return real_read(conn, identity)

    monkeypatch.setattr(cache, "_codex_requalification_read", counting_read)
    _sync(ns)
    _rebuild(jr)
    conn = ns["open_cache_db"]()
    try:
        for table, column in (("quota_window_snapshots", "source_path"),
                              ("codex_session_files", "path")):
            conn.execute(f"DELETE FROM {table} WHERE {column} = ?",
                         (str(rollout),))
        importlib.import_module(
            "_lib_codex_quota_store").delete_path_occurrences(
                conn, str(rollout))
        conn.commit()
    finally:
        conn.close()
    _sync(ns)
    assert [row[-1] for row in _t4_row(ns, rollout)] == [14.0]
    assert _t4_debt(ns) == [(str(rollout), "unexplainedDedupe")]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0)]
    # F6: the drain that kept the debt backs it off.
    del reads[:]
    for _ in range(3):
        _sync(ns)
    assert reads == [], f"a waiting debt was read {len(reads)} more times"
    now[0] += 3600
    _sync(ns)
    assert len(reads) == 1, "the debt was not retried after its backoff"
    assert _t4_debt(ns) == [(str(rollout), "unexplainedDedupe")]
    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert _t4_debt(ns) == []
    assert [row[-1] for row in _t4_row(ns, rollout)] == [14.0]


def test_973_held_obligation_defers_quota_with_debt_then_converges(
    tmp_path, monkeypatch,
):
    """Detects (stored data): a walk while the recovery obligation is held
    (a clear interrupted before recovery) either materializing quota against
    a fold it cannot trust or losing the bytes it read. Accounting still
    ingests, quota appends and stores nothing, and a reread is owed; recovery
    then clears the obligation, the debt drains and quota converges on the
    corrected value without a second transition. Spend adoption, which
    reads the quota windows, is deferred with its span still owed."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    _sync(ns)
    _t4_set(records, 13.0)
    _t4_rewrite(rollout, records)
    _clear_codex_derived_rows(ns)
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        assert cache.read_codex_quota_obligation(conn) is not None
    finally:
        conn.close()
    _sync(ns)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_session_entries WHERE source_path = ?",
            (str(rollout),)).fetchone()[0] >= 1
    finally:
        conn.close()
    assert _t4_row(ns, rollout) == []
    assert _t4_debt(ns) == [(str(rollout), "obligation")]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0)]
    conn = ns["open_cache_db"]()
    try:
        # Spend adoption reads the quota windows the clear removed: it waits,
        # its span still owed, instead of stamping one-way from no windows.
        assert cache.load_codex_finalization_debt(conn).first_item() is not None
    finally:
        conn.close()
    _rebuild(jr)
    _sync(ns)
    _sync(ns)  # settles the adoption the requalification's rows re-owed
    conn = ns["open_cache_db"]()
    try:
        assert cache.load_codex_finalization_debt(conn).empty
    finally:
        conn.close()
    assert _t4_debt(ns) == []
    assert [row[-1] for row in _t4_row(ns, rollout)] == [13.0]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0), ("transition", 13.0)]


def test_973_bounded_growth_replacement_growth_and_recovery_append_nothing(
    tmp_path, monkeypatch,
):
    """Detects (machine safety: unbounded journal growth): once a correction
    converged, a container replacement, unrelated growth and repeated
    recovery each re-read the reading and must append no quota record."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    _sync(ns)
    _t4_set(records, 13.0)
    _t4_rewrite(rollout, records)
    _sync(ns)
    settled = _t4_quota_journal(jr, jl)
    _t4_rewrite(rollout, records)              # replacement, same bytes
    _sync(ns)
    records.append(token_records(1, session_id="t4", start_minute=8)[-1])
    _t4_rewrite(rollout, records)              # unrelated growth
    _sync(ns)
    for _ in range(2):                          # repeated recovery
        _clear_codex_derived_rows(ns)
        _rebuild(jr)
        _sync(ns)
    assert _t4_quota_journal(jr, jl) == settled
    assert [row[-1] for row in _t4_row(ns, rollout)] == [13.0]
    assert _t4_debt(ns) == []


@pytest.mark.parametrize("info, reason", [
    ({"primary": {"window_minutes": 10080, "resets_at": 1785150000}},
     "used_percent"),
    ({"primary": {"used_percent": 3.0, "resets_at": 1785150000}},
     "window_minutes"),
    ({"primary": {"used_percent": 3.0, "window_minutes": 10080}},
     "resets_at"),
    ({"primary": {"used_percent": 0.0, "window_minutes": 0,
                  "resets_at": 1785150000}}, None),
])
def test_973_parser_reports_a_rejected_quota_candidate(info, reason):
    """Detects (accuracy): a rate-limit window the parser drops silently, so
    the walk's raw certificate would call a read complete while it skipped a
    reading. The rejected candidate is reported with its line offset and the
    missing field, and the valid output is unchanged (spec 5.5). A window
    Codex states as zero minutes long is no quota window at all (main never
    read one): it is skipped without a rejection, so it never makes a
    generation incomplete (F2)."""
    jsonl = importlib.import_module("_lib_jsonl")
    obj = {"timestamp": "2026-07-20T10:02:00.000Z"}
    payload = {"type": "token_count", "info": {"rate_limits": dict(info)}}
    rejected = []
    assert jsonl._codex_quota_observations(
        obj, payload, "/r.jsonl", 176, "root-a", None,
        rejected=rejected) == ()
    assert rejected == ([] if reason is None else [
        jsonl.QuotaCandidateRejected(176, reason)])
    assert jsonl._codex_quota_observations(
        obj, payload, "/r.jsonl", 176, "root-a", None) == ()


# ==========================================================================
# #973 I4 — carried acceptance: the account boundary (A5), the archive
# domain and the dropped-line alias in three orders (spec 7, 8.1)
# ==========================================================================

def _auth_json(account_id: str, email: str) -> str:
    import base64

    def b64(obj) -> str:
        return base64.urlsafe_b64encode(
            json.dumps(obj).encode("utf-8")).decode("ascii").rstrip("=")

    token = (f"{b64({'alg': 'RS256', 'typ': 'JWT'})}."
             f"{b64({'email': email, 'https://api.openai.com/auth': {'chatgpt_account_id': account_id, 'chatgpt_plan_type': 'pro'}})}.sig")
    return json.dumps({
        "OPENAI_API_KEY": None,
        "tokens": {"id_token": token, "access_token": "a",
                   "refresh_token": "r"},
        "last_refresh": "2026-07-20T00:00:00Z"})


def _account_key_for(account_id: str, email: str) -> str:
    accounts = importlib.import_module("_lib_accounts")
    return accounts.account_key("codex", account_id + "\0" + email)


def _session_file(ns, rollout):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT path, source_root_key FROM codex_session_files "
            "WHERE path = ?", (str(rollout),)).fetchone()
    finally:
        conn.close()


def _entry_owners(ns, path):
    conn = ns["open_cache_db"]()
    try:
        return sorted(conn.execute(
            "SELECT line_offset, account_key FROM codex_session_entries "
            "WHERE source_path = ?", (str(path),)).fetchall())
    finally:
        conn.close()


def _quota_owner_rows(ns, path):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT line_offset, used_percent, account_key, "
            "canonical_resets_at_utc FROM quota_window_snapshots "
            "WHERE source = 'codex' AND source_path = ? ORDER BY line_offset",
            (str(path),)).fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("order", ["smaller-first", "larger-first"])
def test_973_relocated_twin_across_an_account_boundary_counts_once_under_the_smaller_owner(
    tmp_path, monkeypatch, order,
):
    """A5, R7. Detects (stored data, accounting): one reading journaled at
    two positions of one rollout whose positions straddle a durable
    account-range boundary (two real Codex logins) counted twice, counted
    under the larger position's owner, or counted under an owner that depends
    on journal order; and the quota dedupe moving spend between the two
    accounts. Expected in both insertion orders, through the incremental
    applier and through clear-plus-recovery: one row at the smaller position,
    owned by the account whose range covers it, while every accounting entry
    keeps its own range's owner."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    rollout = provider / "sessions" / "2026" / "07" / "20" / ROLLOUT_NAME
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    key_a = _account_key_for("acct-alpha", "alpha@example.com")
    key_b = _account_key_for("acct-beta", "beta@example.com")
    records = token_records(4, session_id="boundary")
    head = write_rollout(rollout, records[:4])
    boundary = head[-1]
    (provider / "auth.json").write_text(
        _auth_json("acct-alpha", "alpha@example.com"))
    _sync(ns)
    # `codex login` as another account; the same rollout keeps growing.
    (provider / "auth.json").write_text(
        _auth_json("acct-beta", "beta@example.com"))
    with open(rollout, "ab") as handle:
        for record in records[4:]:
            handle.write(json.dumps(record, separators=(",", ":")).encode()
                         + b"\n")
    _sync(ns)
    path, root = _session_file(ns, rollout)
    owners = _entry_owners(ns, path)
    assert {a for o, a in owners if o < boundary} == {key_a}, owners
    assert {a for o, a in owners if o >= boundary} == {key_b}, owners

    smaller, larger = head[1], boundary  # two line starts, either side
    twins = [
        (smaller, key_a),  # the reading where it was first journaled
        (larger, key_b),   # the same reading re-emitted past the boundary
    ]
    if order == "larger-first":
        twins.reverse()
    for offset, stamp in twins:
        jr.append_record(_codex_quota_obs(
            jl, source_path=path, line_offset=offset, used_percent=42.0,
            source_root_key=root, account=stamp))
    coverage = jr.recover_quota_cache_from_journal(quiet=True)
    assert coverage["complete"] is True, coverage
    counted = _quota_owner_rows(ns, path)
    assert [(o, p, a) for o, p, a, _c in counted] == [(smaller, 42.0, key_a)]
    assert counted[0][3] is not None
    assert _entry_owners(ns, path) == owners, "the dedupe moved spend"

    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert _quota_owner_rows(ns, path) == counted
    assert _entry_owners(ns, path) == owners


def test_973_a_reset_under_a_new_login_keeps_the_journaled_owner(
    tmp_path, monkeypatch,
):
    """C1, C15, D1. Detects (stored data, accounting): a quota-retaining file
    reset (the rollout replaced by a new inode after `codex login` as another
    account) whose walk re-stamps the retained reading with the new login,
    so the walk and a replay of the journal, which holds the reading under
    the login that observed it, store different owners. Expected: the re-read
    of the same reading changes nothing; the counted row keeps its journaled
    owner (the file now holds two incarnations, so no range decision covers
    it), the accounting entries take the new login, and clear-plus-recovery
    stores the same rows."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    key_a = _account_key_for("acct-alpha", "alpha@example.com")
    key_b = _account_key_for("acct-beta", "beta@example.com")
    (provider / "auth.json").write_text(
        _auth_json("acct-alpha", "alpha@example.com"))
    _sync(ns)
    counted = _quota_owner_rows(ns, rollout)
    assert counted and {a for _o, _p, a, _c in counted} == {key_a}, counted
    (provider / "auth.json").write_text(
        _auth_json("acct-beta", "beta@example.com"))
    _t4_rewrite(rollout, records)
    _sync(ns)
    assert {a for _o, a in _entry_owners(ns, rollout)} == {key_b}
    assert _quota_owner_rows(ns, rollout) == counted
    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert _quota_owner_rows(ns, rollout) == counted


def test_973_a_transition_never_changes_the_counted_owner(
    tmp_path, monkeypatch,
):
    """A5. Detects (stored data, accounting): a verified correction moving a
    counted reading to the account stamped on the correction record instead
    of the established observation's owner (Q23). The position has no
    durable range decision, so the owner is the established stamp and the
    transition's other stamp must not reach the row; the percent does."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    recovery = importlib.import_module("_lib_codex_quota_recovery")
    store = importlib.import_module("_lib_codex_quota_store")
    ns["open_cache_db"]().close()
    key_a = _account_key_for("acct-alpha", "alpha@example.com")
    key_b = _account_key_for("acct-beta", "beta@example.com")
    path = "/codex/root-x/rollout-no-decision.jsonl"
    obs = jl.prepare_record(_codex_quota_obs(
        jl, source_path=path, line_offset=50, used_percent=14.0,
        source_root_key="root-x", account=key_b))
    _apply(ns, jr, [obs], [("2026-07.jsonl", 100)])
    assert [(o, p, a) for o, p, a, _c in _quota_owner_rows(ns, path)] == [
        (50, 14.0, key_b)]
    quota = dict(obs["payload"])
    corrected = dict(quota, used_percent=13.0)
    transition = jl.prepare_record(jl.make_codex_quota_occurrence(
        occurrence="transition",
        domain=recovery.domain_for("root-x", path, dated_counterpart=None),
        quota=corrected, account=key_a,
        certificate={"complete": True, "unique": True, "reason": None,
                     "fingerprint": "fp"},
        predecessor={
            "class_digest": recovery.reading_class(
                store.quota_payload(quota)).digest(),
            "record_id": obs["id"]}))
    _apply(ns, jr, [transition], [("2026-07.jsonl", 900)])
    assert [(o, p, a) for o, p, a, _c in _quota_owner_rows(ns, path)] == [
        (50, 13.0, key_b)]


def test_973_archive_domain_counts_each_class_once_and_keeps_archive_only_history(
    tmp_path, monkeypatch,
):
    """Spec 7 "Archive domain", C3, Q27. Detects (stored data): an
    archive-spelled identity whose exact dated counterpart exists counting a
    reading both identities journaled twice, losing a reading only the
    archive spelling journaled through a prune drain, a destructive clear
    or recovery, or an unmappable archive name being folded into another
    domain. The dated walk and the journal-only archive spelling share one
    class; the archive alone holds a second; an unmappable archive name
    holds the shared class again in its own domain."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    rollout = provider / "sessions" / "2026" / "07" / "20" / ROLLOUT_NAME
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    records = token_records(0, session_id="archive") + [_t4_quota_line(21.0)]
    ends = write_rollout(rollout, records)
    _sync(ns)
    path, root = _session_file(ns, rollout)
    (dated,) = _quota_rows_for_path(ns, path)
    core = importlib.import_module("_cctally_core")
    (walked,) = [
        rec for seg in jr.list_segments()
        for rec in map(jl.decode_line,
                       (core.JOURNAL_DIR / seg).read_bytes().splitlines())
        if rec and rec.get("t") == "obs"
        and (rec.get("payload") or {}).get("kind") == "quota_window_snapshot"]
    home = pathlib.Path(path).parents[4]
    archived = str(home / "archived_sessions" / pathlib.Path(path).name)
    unmappable = str(home / "archived_sessions" / "not-a-rollout.jsonl")
    archive_only_at = "2026-07-20T10:09:00+00:00"
    for source_path, offset, changes in (
            (archived, dated[0], {}),             # the dated reading again
            (archived, ends[-1] + 500,            # journal-only
             {"captured_at_utc": archive_only_at, "used_percent": 29.0}),
            (unmappable, dated[0], {})):          # its own domain
        jr.append_record(jl.make_obs(
            at="2026-07-21T00:00:00Z", src="codex-quota", provider="codex",
            account=walked.get("account"),
            payload=dict(walked["payload"], source_path=source_path,
                         line_offset=offset, **changes)))

    def readings():
        conn = ns["open_cache_db"]()
        try:
            rows = conn.execute(
                "SELECT source_path, captured_at_utc, used_percent "
                "FROM quota_window_snapshots WHERE source = 'codex' "
                "AND source_path IN (?, ?, ?)",
                (path, archived, unmappable)).fetchall()
        finally:
            conn.close()
        domain = sorted((c, p) for s, c, p in rows if s != unmappable)
        alone = sorted((c, p) for s, c, p in rows if s == unmappable)
        return domain, alone

    expected = (sorted([(dated[1], 21.0), (archive_only_at, 29.0)]),
                [(dated[1], 21.0)])
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"] is True
    assert readings() == expected

    # Prune debt a binary recorded for the archive-only identity is retired
    # without deleting its quota; the dated rollout's absence is drained.
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT INTO codex_prune_debt (source_path, source_root_key, "
            "recorded_at_utc) VALUES (?, ?, '2026-07-21T00:00:00Z')",
            (archived, root))
        conn.commit()
    finally:
        conn.close()
    rollout.unlink()
    _sync(ns)
    cache = importlib.import_module("_cctally_cache")
    cache.run_codex_prune_drain(wait_for_requests=False)
    _sync(ns)
    assert readings() == expected
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_prune_debt WHERE source_path = ?",
            (archived,)).fetchone() == (0,)
    finally:
        conn.close()

    _clear_codex_derived_rows(ns)
    _rebuild(jr)
    _sync(ns)
    assert readings() == expected


@pytest.mark.parametrize("order", ["walk-first", "replay-first", "upgrade"])
def test_973_dropped_line_alias_stays_at_its_journaled_position(
    tmp_path, monkeypatch, order,
):
    """Spec 7 "Alias", Q20. Detects (stored data, machine safety): a
    reading journaled at its original position and found raw at a SMALLER
    position after Codex dropped a line before it counted twice, re-counted
    at the smaller position, or journaled again there (one append per
    rewrite is unbounded growth). In the walk-first, replay-first and
    upgrade orders the cache holds one row at the journaled position and the
    journal still holds only the original observation."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    records.insert(2, {"timestamp": "2026-07-20T10:00:02.000Z",
                       "type": "turn_context",
                       "payload": {"model": "gpt-5"}})
    _t4_rewrite(rollout, records)
    _sync(ns)
    (original,) = _t4_row(ns, rollout)
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0)]
    del records[2]  # Codex rewrites the rollout without that line
    if order == "upgrade":
        _downgrade_cache_to_061()
        _t4_rewrite(rollout, records)
        conn = ns["open_cache_db"]()
        try:
            cache = importlib.import_module("_cctally_cache")
            assert cache.read_codex_quota_obligation(conn)["reason"] == "upgrade"
            assert cache.drive_codex_quota_obligation(
                conn, budget_s=None) == "clear"
        finally:
            conn.close()
    else:
        _t4_rewrite(rollout, records)
        if order == "replay-first":
            _clear_codex_derived_rows(ns)
            _rebuild(jr)
    _sync(ns)
    _sync(ns)
    assert _t4_row(ns, rollout) == [original]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0)]
    assert _t4_debt(ns) == []


# ==========================================================================
# #973 T5 — conflicts outside every counted population (spec 5.9, Q6)
# ==========================================================================

_T5_AS_OF = "2026-07-20T12:10:00Z"
_T5_RESET = 1785150000  # 2026-07-27T11:00:00Z, a weekly window live at as-of
_T5_OTHER_RESET = 1785153600  # one hour later: a distinct canonical window


def _t5_line(used_percent, timestamp, resets_at):
    line = _t4_quota_line(used_percent, timestamp=timestamp)
    line["payload"]["info"]["rate_limits"]["primary"]["resets_at"] = resets_at
    return line


def _t5_conflict_store(tmp_path, monkeypatch):
    """The journal reads A (40% at 12:02) at key K; the rollout is then
    rewritten so that K holds B (90% at 12:04, under a reset an hour later)
    and A appears nowhere in raw. A changed capture instant at one key is a
    conflict, never a correction (R5): A stays counted and B is flagged. A
    later reading C (41% at 12:06) gives the window a second counted row."""
    ns, jr, jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    monkeypatch.setenv("CCTALLY_AS_OF", _T5_AS_OF)
    records[-1] = _t5_line(40.0, "2026-07-20T12:02:00.000Z", _T5_RESET)
    write_rollout(rollout, records)
    _sync(ns)
    records[-1] = _t5_line(90.0, "2026-07-20T12:04:00.000Z", _T5_OTHER_RESET)
    records.append(_t5_line(41.0, "2026-07-20T12:06:00.000Z", _T5_RESET))
    _t4_rewrite(rollout, records)
    _sync(ns)
    return ns, jr, jl, rollout


def _t5_cli_json(ns, capsys, *argv):
    capsys.readouterr()
    code = ns["main"](["codex", "quota", *argv, "--no-sync", "--json"])
    out = capsys.readouterr().out
    assert code == 0, out
    return json.loads(out)


def test_973_a_conflict_stays_outside_every_counted_population(
    tmp_path, monkeypatch, capsys,
):
    """Detects (accuracy): a flagged conflict leaking into a counted
    population. B (90%, a reset an hour later) would raise the history, a
    block's percent, add a second canonical window, move the forecast, extend
    the milestone ladder past 40, cross the 80% alert and displace the oldest
    row of a saturated 1,000-row dashboard read; each population is checked
    for exactly that change. Doctor and `conflictCount` report the dispute
    once, attributed to the counted reading at its key."""
    from helpers.quota_projection_dump import enable_quota_alerts
    ns, jr, jl, rollout = _t5_conflict_store(tmp_path, monkeypatch)
    conn = ns["open_cache_db"]()
    try:
        occurrences = sorted(
            (r["placement"], r["payload"]["used_percent"])
            for r in _stored(conn))
        (root,) = {row[0] for row in conn.execute(
            "SELECT source_root_key FROM quota_window_snapshots")}
        anchors = conn.execute(
            "SELECT DISTINCT COALESCE(canonical_resets_at_utc, resets_at_utc) "
            "FROM quota_window_snapshots").fetchall()
    finally:
        conn.close()
    assert ("conflict", 90.0) in occurrences, occurrences
    assert ("counted", 40.0) in occurrences, occurrences
    assert [row[-1] for row in _t4_row(ns, rollout)] == [40.0, 41.0]
    assert len(anchors) == 1

    enable_quota_alerts(ns, actual=(30, 80))
    quota = sys.modules["_cctally_quota"]
    as_of = dt.datetime(2026, 7, 20, 12, 10, tzinfo=dt.timezone.utc)
    quota.reconcile_codex_quota_projection(
        now=as_of, alert_eligible_root_keys={root})
    stats = ns["open_db"]()
    try:
        blocks = stats.execute(
            "SELECT resets_at_utc, current_percent FROM quota_window_blocks "
            "WHERE source = 'codex'").fetchall()
        milestone_max = stats.execute(
            "SELECT MAX(percent_threshold) FROM quota_percent_milestones "
            "WHERE source = 'codex'").fetchone()[0]
        thresholds = {row[0] for row in stats.execute(
            "SELECT threshold FROM quota_threshold_events "
            "WHERE source = 'codex'")}
    finally:
        stats.close()
    assert [row[1] for row in blocks] == [41.0], blocks
    assert milestone_max == 41
    assert thresholds == {30}, (
        f"30 is the non-vacuity control, 80 only B could cross: {thresholds}")

    history = _t5_cli_json(ns, capsys, "history")
    (window,) = history["windows"]
    assert [o["usedPercent"] for o in window["observations"]] == [40.0, 41.0]
    assert window["conflictCount"] == 1
    blocks_json = _t5_cli_json(ns, capsys, "blocks")
    assert [(b["firstPercent"], b["currentPercent"])
            for b in blocks_json["blocks"]] == [(40.0, 41.0)]
    forecast = _t5_cli_json(ns, capsys, "forecast")
    assert [w["currentPercent"] for w in forecast["forecasts"]] == [41.0]

    doctor = sys.modules["_lib_doctor"] if "_lib_doctor" in sys.modules else (
        importlib.import_module("_lib_doctor"))
    state = ns["doctor_gather_state"](now_utc=as_of)
    (check,) = [c for cat in doctor.run_checks(state).categories
                for c in cat.checks if c.id == "data.codex_quota"]
    assert check.details["conflicting_reading_count"] == 1
    assert "1 conflicting reading kept uncounted" in check.summary

    # The dashboard's bounded read, saturated: 998 older readings of the same
    # window plus A and C. A leaked B, newer than every filler row, would
    # displace the oldest one.
    import _fixture_builders
    dashboard = importlib.import_module("_cctally_dashboard_sources")
    limit = dashboard.DASHBOARD_QUOTA_OBSERVATION_LIMIT
    conn = ns["open_cache_db"]()
    try:
        rows = conn.execute(
            "SELECT logical_limit_key, observed_slot, window_minutes, "
            "resets_at_utc, canonical_resets_at_utc, line_offset "
            "FROM quota_window_snapshots ORDER BY line_offset").fetchall()
        a_row = rows[0]
        filler = str(rollout.parent / "filler.jsonl")
        base = dt.datetime(2026, 7, 20, 11, 5, tzinfo=dt.timezone.utc)
        for i in range(limit - 2):
            _fixture_builders.seed_codex_quota_snapshot(
                conn, source_root_key=root, source_path=filler, line_offset=i,
                captured_at_utc=(base + dt.timedelta(seconds=i)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"),
                observed_slot=a_row[1], logical_limit_key=a_row[0],
                window_minutes=a_row[2], used_percent=10.0,
                resets_at_utc=a_row[3], canonical_resets_at_utc=a_row[4],
                plan_type="pro")
        conn.commit()
    finally:
        conn.close()
    loaded = quota.load_codex_quota_observations(
        captured_at_or_after=as_of - dt.timedelta(
            days=dashboard.DASHBOARD_QUOTA_RECENT_DAYS),
        active_at=as_of, max_rows=limit)
    assert len(loaded) == limit
    assert {(o.source_path, o.line_offset) for o in loaded} == (
        {(filler, i) for i in range(limit - 2)}
        | {(str(rollout), int(row[5])) for row in rows})
    assert 90.0 not in {o.used_percent for o in loaded}


def test_973_conflict_attribution_follows_the_member_s_filters(
    tmp_path, monkeypatch, capsys,
):
    """Detects (accuracy): `conflictCount` counted outside the member's
    selected observations. A `--since` after the counted reading A keeps the
    member (C is still shown) but not A, so the count must not appear."""
    ns, _jr, _jl, _rollout = _t5_conflict_store(tmp_path, monkeypatch)
    (window,) = _t5_cli_json(ns, capsys, "history")["windows"]
    assert window["conflictCount"] == 1
    (window,) = _t5_cli_json(
        ns, capsys, "history", "--since", "2026-07-20T12:03:00Z")["windows"]
    assert [o["usedPercent"] for o in window["observations"]] == [41.0]
    assert "conflictCount" not in window


def test_973_doctor_conflict_count_keys_on_the_conflict_revision(
    tmp_path, monkeypatch,
):
    """Detects (accuracy): Doctor serving a stale conflict count. The probe's
    memo keys on the conflict revision, so resolving a dispute (here by hand,
    with the revision bumped as the materializer does) is seen at once,
    while an unbumped change is not reread."""
    ns, _jr, _jl, _rollout = _t5_conflict_store(tmp_path, monkeypatch)
    doctor = importlib.import_module("_cctally_doctor")
    assert doctor._load_codex_quota_conflict_count_for_doctor() == 1
    conn = ns["open_cache_db"]()
    try:
        # Codes (A2-5): placement 4 is `conflict`, 3 `evidence`.
        conn.execute("UPDATE codex_quota_placements SET placement = 3 "
                     "WHERE placement = 4")
        conn.commit()
        assert doctor._load_codex_quota_conflict_count_for_doctor() == 1, (
            "non-vacuity: the memo serves an unchanged signal")
        conn.execute("UPDATE cache_meta SET value = value + 1 WHERE key = ?",
                     ("codex_quota_conflict_revision",))
        conn.commit()
    finally:
        conn.close()
    assert doctor._load_codex_quota_conflict_count_for_doctor() == 0


# ==========================================================================
# #973 I5 — the production-shaped verification's defects (A-D, E1)
# ==========================================================================

import sqlite3  # noqa: E402

#: The tables whose row counts reach millions on a production store.
_I5_BIG = ("quota_window_snapshots", "codex_quota_occurrences",
           "codex_quota_placements", "codex_session_files")
#: A search constrained by one of these touches one identity, domain, key,
#: file or row, never a population that grows with the whole table.
_I5_SELECTIVE = {
    "quota_window_snapshots": re.compile(r"\b(source_path|rowid|id)="),
    "codex_quota_occurrences": re.compile(
        r"\b(domain_id|occurrence_id|occurrence_rowid|rowid)="),
    "codex_quota_placements": re.compile(r"\b(domain_id)="),
    "codex_session_files": re.compile(r"\b(path|rowid)="),
}
#: Partial indexes: their size is the population they serve (an instant's
#: transitions, the flagged conflicts), not the table (A2-5).
_I5_PARTIAL = ("idx_cqp_transition", "idx_cqp_conflict")


class _I5Recording(sqlite3.Connection):
    """A cache connection that records every statement it executes."""

    statements: "list" = []

    def execute(self, sql, params=()):
        type(self).statements.append((sql, params))
        return super().execute(sql, params)


def _i5_recording_cache():
    core = importlib.import_module("_cctally_core")
    _I5Recording.statements = []
    conn = sqlite3.connect(str(core.CACHE_DB_PATH), timeout=30.0,
                           factory=_I5Recording)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _i5_unbounded_plans(statements):
    """Each recorded statement whose plan reads a production-sized table in
    full: a SCAN of it (outside a partial index), or a temporary sort over a
    search that is not confined to one identity, domain, key or row."""
    conn = _raw_cache()
    findings = []
    try:
        seen = set()
        for sql, params in statements:
            words = sql.split(None, 1)
            if (not words or words[0].upper() not in (
                    "SELECT", "INSERT", "UPDATE", "DELETE", "WITH")
                    or sql in seen):
                continue
            seen.add(sql)
            plan = [str(row[3]) for row in conn.execute(
                "EXPLAIN QUERY PLAN " + sql, params)]
            unbounded = False
            for detail in plan:
                match = re.match(r"(SCAN|SEARCH) (\w+)", detail)
                if not match or match.group(2) not in _I5_BIG:
                    continue
                if any(index in detail for index in _I5_PARTIAL):
                    continue
                if match.group(1) == "SCAN":
                    unbounded = True
                elif not _I5_SELECTIVE[match.group(2)].search(
                        detail.split("(", 1)[-1]):
                    # A range seek is bounded only by its LIMIT, and only
                    # while no sort has to read the whole range first.
                    if ("LIMIT" not in sql.upper()
                            or any("TEMP B-TREE" in d for d in plan)):
                        unbounded = True
            if unbounded:
                findings.append((" ".join(sql.split()), plan))
    finally:
        conn.close()
    return findings


def _i5_quota_row(conn, root, path, offset, used_percent=7.0):
    conn.execute(
        "INSERT INTO quota_window_snapshots (source, source_root_key, "
        "source_path, line_offset, captured_at_utc, observed_slot, "
        "logical_limit_key, limit_id, limit_name, window_minutes, "
        "used_percent, resets_at_utc, plan_type, account_key) VALUES "
        "('codex', ?, ?, ?, ?, 'primary', 'limit-primary', 'codex', "
        "'codex', 10080, ?, ?, 'pro', NULL)",
        (root, path, offset,
         (dt.datetime(2026, 7, 8, tzinfo=dt.timezone.utc)
          + dt.timedelta(seconds=offset)).isoformat(),
         used_percent, RESET))


def test_973_upgrade_indexing_reads_one_identity_at_a_time(
    tmp_path, monkeypatch,
):
    """Defect A. Detects (machine safety, install/upgrade): the upgrade
    sweep's per-identity enumeration sorting every Codex quota row on each
    call (`USE TEMP B-TREE FOR ORDER BY` over `source=?`, 0.33 s a call on a
    1.2 M-row store, so the sweep took about 9,000 s while quota appends and
    materialization stayed deferred), the place phase scanning the whole
    occurrence table for an unplaced domain, or the legacy probe scanning an
    identity's occurrences once per row. Also detects an identity the sweep
    skips: one logical path held by two roots is two identities."""
    ns, jr, _jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    ns["open_cache_db"]().close()
    shared = "/codex/shared/rollout.jsonl"
    layout = {("root-a", shared): (10, 30, 50), ("root-b", shared): (20, 40),
              ("root-a", "/codex/root-a/two.jsonl"): (60, 70, 80),
              ("root-b", "/codex/root-b/three.jsonl"): (90, 100)}
    conn = _raw_cache()
    try:
        for (root, path), offsets in layout.items():
            for offset in offsets:
                _i5_quota_row(conn, root, path, offset)
        conn.execute(
            "INSERT INTO codex_session_files (path, size_bytes, mtime_ns, "
            "last_byte_offset, last_ingested_at, source_root_key) VALUES "
            "('/codex/root-a/two.jsonl', 400, 1, 400, "
            "'2026-07-15T12:00:00Z', 'root-a')")
        cache.arm_codex_quota_obligation(conn, "upgrade")
        conn.commit()
    finally:
        conn.close()
    rec = _i5_recording_cache()
    try:
        rec.execute("BEGIN IMMEDIATE")
        for _unit in range(200):
            # A 4-row budget: every phase resumes mid-identity and between
            # identities, so the resume branch of each query is recorded.
            progress = jr.run_codex_quota_indexing(rec, unit_rows=12)
            if progress.complete:
                break
        assert progress.complete
        rec.commit()
    finally:
        rec.close()
    conn = _raw_cache()
    try:
        legacy: dict = {}
        for r in _stored(conn, kind="legacy"):
            name = f"{r['source_root_key']}|{r['source_path']}"
            legacy[name] = legacy.get(name, 0) + 1
        debt = conn.execute(
            "SELECT source_root_key, source_path FROM codex_quota_reread_debt"
        ).fetchall()
    finally:
        conn.close()
    assert legacy == {f"{root}|{path}": len(offsets)
                      for (root, path), offsets in layout.items()}
    assert debt == [("root-a", "/codex/root-a/two.jsonl")]
    statements = list(_I5Recording.statements)
    findings = _i5_unbounded_plans(statements)
    assert findings == [], "\n".join(
        f"{sql}\n    {plan}" for sql, plan in findings)
    # A2-5: the obs match reads its key through the compact (domain, K)
    # index; kind 0 is `obs`.
    probes = [sql for sql, _p in statements
              if "FROM codex_quota_occurrences" in sql and "kind = 0" in sql]
    assert probes, "non-vacuity: the legacy probe was recorded"
    conn = _raw_cache()
    try:
        for sql, params in [(s, p) for s, p in statements if s in probes][:1]:
            plan = " ".join(str(r[3]) for r in conn.execute(
                "EXPLAIN QUERY PLAN " + sql, params))
            assert "idx_cqo_domain_key_id" in plan and "line_offset=" in plan, (
                plan)
    finally:
        conn.close()


def test_973_conflict_surfaces_read_only_the_disputes(
    tmp_path, monkeypatch,
):
    """Doctor check. Detects (machine safety): `conflicting_reading_count`
    and the history `conflictCount` reading every occurrence row (a full
    scan of 1.66 M rows on a production store) instead of the flagged
    disputes, so their cost grows with history rather than with conflicts."""
    ns, _jr, _jl, _rollout = _t5_conflict_store(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    rec = _i5_recording_cache()
    try:
        assert store.conflict_count(rec) == 1
        assert sum(store.conflict_attributions(rec).values()) == 1
    finally:
        rec.close()
    statements = list(_I5Recording.statements)
    findings = _i5_unbounded_plans(statements)
    assert findings == [], "\n".join(
        f"{sql}\n    {plan}" for sql, plan in findings)
    conn = _raw_cache()
    try:
        # A2-5: the disputes are read from the placements' partial index
        # (placement 4 is `conflict`).
        (disputes_sql, params), = {
            (s, p) for s, p in statements if "p.placement = 4" in s}
        plan = " ".join(str(r[3]) for r in conn.execute(
            "EXPLAIN QUERY PLAN " + disputes_sql, params))
    finally:
        conn.close()
    assert "idx_cqp_conflict" in plan, plan


_I5_ONE = "/codex/root-a/one.jsonl"
_I5_TWO = "/codex/root-a/two.jsonl"
_I5_X = "c" * 32
_I5_Y = "d" * 32


def _i5_bootstrap_obs(jl, rowid, **kw):
    """A cutover-exported observation: its id is `b:<table>:<rowid>`, which a
    later bootstrap pass reuses for whatever reading then holds that rowid."""
    record = _codex_quota_obs(jl, **kw)
    record["id"] = jl.bootstrap_id("quota_window_snapshots", rowid)
    return record


def _i5_drive(jr, route):
    if route == "rebuild":
        _rebuild(jr)
    elif route == "recover":
        assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    else:
        jr.run_stats_ingest(mode="authoritative")


@pytest.mark.parametrize("route", ["rebuild", "recover", "ingest"])
def test_973_reused_bootstrap_id_keeps_every_reading(
    tmp_path, monkeypatch, route,
):
    """E1. Detects (stored data): two journal records that share one
    bootstrap id but carry different readings collapsing into one occurrence
    (its id is the primary key), so the second reading is dropped from the
    occurrence set and is never counted: across domains and within one
    domain, through every applier."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    for kw in (dict(source_path=_I5_ONE, line_offset=100, used_percent=21.0),
               dict(source_path=_I5_TWO, line_offset=100, used_percent=34.0),
               dict(source_path=_I5_ONE, line_offset=200, used_percent=46.0,
                    captured_at_utc="2026-07-15T10:05:00+00:00")):
        jr.append_record(_i5_bootstrap_obs(jl, 7, **kw))
    _i5_drive(jr, route)
    assert [(r[0], r[5]) for r in _quota_rows_for_path(ns, _I5_ONE)] == [
        (100, 21.0), (200, 46.0)]
    assert [(r[0], r[5]) for r in _quota_rows_for_path(ns, _I5_TWO)] == [
        (100, 34.0)]
    conn = _raw_cache()
    try:
        assert len(_stored(conn, kind="obs")) == 3
    finally:
        conn.close()


@pytest.mark.parametrize("order", ["colliding-first", "owner-first"])
def test_973_reused_bootstrap_id_keeps_the_first_stamp_owner(
    tmp_path, monkeypatch, order,
):
    """Defect D. Detects (stored data, accounting): a reading whose first
    journaled observation (a bootstrap record stamped X) lost its occurrence
    to another reading sharing its bootstrap id, so a later observation of
    the same reading stamped Y became the established one and the row took
    Y, although no durable decision covers its offset (the file's only range
    starts after it). Main and the independent oracle give X, the first
    stamp, in both journal orders."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    identity_of = importlib.import_module("_lib_source_identity").codex_file_key
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    rollout = tmp_path / "rollout-two.jsonl"
    rollout.write_text("{}\n")
    two = str(rollout)
    colliding = _i5_bootstrap_obs(
        jl, 11, source_path=_I5_ONE, line_offset=100, used_percent=21.0,
        account=_I5_X)
    owner = _i5_bootstrap_obs(
        jl, 11, source_path=two, line_offset=100, used_percent=34.0,
        account=_I5_X)
    first = [colliding, owner] if order == "colliding-first" else [
        owner, colliding]
    for record in first:
        jr.append_record(record)
    # The same reading of `two` re-journaled later under account Y, and the
    # file's durable decision for Y, from an offset past the reading.
    later = _codex_quota_obs(jl, source_path=two, line_offset=100,
                             used_percent=34.0, account=_I5_Y)
    jr.append_record(jl.make_obs(
        at="2026-07-16T12:00:00Z", src="codex-quota", provider="codex",
        account=_I5_Y, payload=later["payload"]))
    jr.append_record(jl.make_codex_file_account(
        at="2026-07-16T12:00:01Z", root_scope="root-a",
        file_identity=identity_of(
            "root-a", str(cache._canonical_codex_path(rollout))),
        incarnation=1, from_offset=500, account_key=_I5_Y))
    _i5_drive(jr, "recover")

    def owners(path):
        conn = _raw_cache()
        try:
            return conn.execute(
                "SELECT line_offset, used_percent, account_key "
                "FROM quota_window_snapshots WHERE source_path = ?",
                (path,)).fetchall()
        finally:
            conn.close()

    assert owners(two) == [(100, 34.0, _I5_X)]
    assert owners(_I5_ONE) == [(100, 21.0, _I5_X)]


def _i5_remove_cache():
    """Lose cache.db and its sidecars, as a user deleting it does."""
    core = importlib.import_module("_cctally_core")
    base = pathlib.Path(core.CACHE_DB_PATH)
    for suffix in ("", "-wal", "-shm"):
        sibling = base.with_name(base.name + suffix)
        if sibling.exists():
            sibling.unlink()


@pytest.mark.parametrize("journal", ["codex-quota", "no-quota"])
def test_973_cache_recreation_arms_the_obligation_only_with_journal_quota(
    tmp_path, monkeypatch, journal,
):
    """Defect C. Detects (stored data): a re-created cache.db whose journal
    holds Codex quota opening with no recovery obligation, so the retired
    root's journal-only history stays missing until someone runs a stats
    rebuild; and, the other way, a fresh store with no journal quota arming
    one (C12's fresh-install case). The probe runs in the creating
    transaction under the open's flocks, so it must make no decoding
    traversal of the journal (`iter_range`): a stall there is the one #500
    F4 removed from the rehydration."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    retired = "/codex/retired-root/rollout.jsonl"
    if journal == "codex-quota":
        for offset in (10, 60):
            jr.append_record(_codex_quota_obs(
                jl, source_path=retired, source_root_key="root-retired",
                line_offset=offset, used_percent=float(offset),
                captured_at_utc=f"2026-07-15T10:{offset:02d}:00+00:00"))
    else:
        jr.append_record(jl.make_codex_file_account(
            at="2026-07-16T12:00:01Z", root_scope="root-a",
            file_identity="fid-1", incarnation=1, from_offset=0,
            account_key=_I5_Y))
    _rebuild(jr)
    _i5_remove_cache()
    traversals = []
    real_iter_range = jr.iter_range

    def counting_iter_range(*args, **kwargs):
        traversals.append(args[:2])
        return real_iter_range(*args, **kwargs)

    monkeypatch.setattr(jr, "iter_range", counting_iter_range)
    conn = ns["open_cache_db"]()
    monkeypatch.setattr(jr, "iter_range", real_iter_range)
    assert traversals == [], "the re-creation probe traversed the journal"
    try:
        obligation = cache.read_codex_quota_obligation(conn)
        if journal == "no-quota":
            assert obligation is None
            return
        assert obligation is not None and (
            obligation["reason"] == "cacheRecreated"), obligation
        assert cache.drive_codex_quota_obligation(
            conn, budget_s=None) == "clear"
    finally:
        conn.close()
    assert [(r[0], r[5]) for r in _quota_rows_for_path(ns, retired)] == [
        (10, 10.0), (60, 60.0)]
    valid, covered, _cursor, obligation = _coverage_state(ns, jr)
    assert obligation is None and valid and covered == _safe_hw(jr)


def test_973_provenance_drain_overflow_arms_and_converges(
    tmp_path, monkeypatch, capsys,
):
    """Defect B, #973 FR1 (F3). Detects (machine safety, stored data): the
    history provenance drain applying an archive identity's journal quota
    whose placement exceeds one transaction's change budget, either raising
    `PlacementOverflow` out of `cache-sync --source codex` (exit 1 on every
    run), committing the identity in one transaction over C8, or arming the
    store-wide `placementOverflow` obligation, which withholds every root's
    quota. Expected on a fresh cache: the identity commits in units within
    C8, nothing is armed, it converges to the journal's readings, and a
    second run is a no-op. (The name keeps its history: it no longer arms.)
    """
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    core = importlib.import_module("_cctally_core")
    provider = tmp_path / "codex-provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    archived = provider / "archived_sessions" / ROLLOUT_NAME
    write_rollout(archived, token_records(2, session_id="overflow"))
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    (item,) = [i for i in cache._discover_codex_files_with_roots()
               if pathlib.Path(i.source_path).name == ROLLOUT_NAME]
    path, root = str(item.source_path), item.source_root_key
    readings = 600
    jr.append_records([_codex_quota_obs(
        jl, source_path=path, source_root_key=root,
        line_offset=100 + index * 50, used_percent=index / 8,
        captured_at_utc=(f"2026-07-15T{10 + index // 60:02d}:"
                         f"{index % 60:02d}:00+00:00"))
        for index in range(readings)])
    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", _A3B_MAX)
    armed = _a3b_arms(monkeypatch)
    txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)

    def cache_sync():
        capsys.readouterr()
        code = ns["main"](["cache-sync", "--source", "codex"])
        return code, capsys.readouterr().err

    code, err = cache_sync()
    assert code == 0, err
    assert armed == [], "an identity's size armed the store-wide obligation"
    assert txn.deltas and max(txn.deltas) <= _A3B_MAX, (
        f"a transaction changed {max(txn.deltas)} rows (C8 {_A3B_MAX})")
    assert [r[5] for r in _quota_rows_for_path(ns, path)] == [
        index / 8 for index in range(readings)]
    assert _coverage_state(ns, jr)[3] is None
    _instrument_mutations(ns, ("quota_window_snapshots", *_STORE_TABLES,
                               "codex_quota_reread_debt"))
    code, err = cache_sync()
    assert code == 0, err
    assert [r[5] for r in _quota_rows_for_path(ns, path)] == [
        index / 8 for index in range(readings)]
    assert _mutations(ns) == 0, "a second drain is not a no-op"


def _f1_owners(path):
    conn = _raw_cache()
    try:
        return conn.execute(
            "SELECT line_offset, used_percent, account_key "
            "FROM quota_window_snapshots WHERE source_path = ? "
            "ORDER BY line_offset", (path,)).fetchall()
    finally:
        conn.close()


def _f1_rematerialize(ns, jr, path):
    """Re-place the identity's domains once more, as any later applier does,
    and return how many stored rows that changed."""
    store = importlib.import_module("_lib_codex_quota_store")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        domains = sorted({r["domain"] for r in _stored(conn, path=path)})
        result = store.materialize_domains(
            conn, domains, decisions=jr._CodexAttributionOracle(conn),
            quiet=True)
        conn.commit()
    finally:
        conn.close()
    return result.changed_rows


@pytest.mark.parametrize("order", ["x-first", "y-first"])
def test_973_upgrade_owner_of_an_uncovered_row_matches_every_route(
    tmp_path, monkeypatch, order,
):
    """F1. Detects (stored data, accounting): the upgrade keeping a
    pre-upgrade row's stored owner (NULL, as the installed release's walk
    wrote it) where no durable decision covers the reading, while the
    rebuild, re-creation and oracle routes write the journal observation's
    stamp, so a reading's owner depends on the route that materialized it
    (53,713 readings in the production-shaped pass). Two real accounts: X
    stamps the reading at 100, Y the one at 200, and the file's only decision
    (Y) starts past both. Expected in both journal orders: X at 100 and Y at
    200 after the upgrade, the same after a clear plus recovery, and a second
    materialization that writes nothing."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    identity_of = importlib.import_module("_lib_source_identity").codex_file_key
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    rollout = tmp_path / "rollout-owners.jsonl"
    rollout.write_text("{}\n")
    path = str(rollout)
    readings = [
        _codex_quota_obs(jl, source_path=path, line_offset=100,
                         used_percent=21.0, account=_I5_X,
                         captured_at_utc="2026-07-15T10:01:00+00:00"),
        _codex_quota_obs(jl, source_path=path, line_offset=200,
                         used_percent=34.0, account=_I5_Y,
                         captured_at_utc="2026-07-15T10:02:00+00:00"),
    ]
    if order == "y-first":
        readings.reverse()
    for record in readings:
        jr.append_record(record)
    jr.append_record(jl.make_codex_file_account(
        at="2026-07-16T12:00:01Z", root_scope="root-a",
        file_identity=identity_of(
            "root-a", str(cache._canonical_codex_path(rollout))),
        incarnation=1, from_offset=500, account_key=_I5_Y))
    _downgrade_cache_to_061()
    _rebuild(jr)  # the installed release's materialization, at 061
    conn = _raw_cache()
    try:
        assert not _table_present(conn, "codex_quota_occurrences")
        conn.execute("UPDATE quota_window_snapshots SET account_key = NULL "
                     "WHERE source_path = ?", (path,))
        conn.commit()
    finally:
        conn.close()
    assert [r[2] for r in _f1_owners(path)] == [None, None]

    conn = ns["open_cache_db"]()
    try:
        assert cache.read_codex_quota_obligation(conn)["reason"] == "upgrade"
        assert cache.drive_codex_quota_obligation(
            conn, budget_s=None) == "clear"
    finally:
        conn.close()
    expected = [(100, 21.0, _I5_X), (200, 34.0, _I5_Y)]
    assert _f1_owners(path) == expected, "the upgrade kept the stored owner"
    assert _f1_rematerialize(ns, jr, path) == 0

    _clear_codex_derived_rows(ns)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    assert _f1_owners(path) == expected, "the rebuild route's owner differs"
    assert _f1_rematerialize(ns, jr, path) == 0


def _f2_zero_window_line():
    """A token_count line whose only window Codex states as zero minutes
    long, the production shape of pass 2's F2."""
    line = _t4_quota_line(0.0, timestamp="2026-07-20T10:05:00.000Z")
    line["payload"]["info"]["rate_limits"]["primary"]["window_minutes"] = 0
    return (json.dumps(line, separators=(",", ":")) + "\n").encode()


@pytest.mark.parametrize("case", ["zero-window", "rejected-candidate"])
def test_973_requalification_never_rereads_an_unchanged_incomplete_generation(
    tmp_path, monkeypatch, case,
):
    """F2. Detects (machine safety, accuracy): a requalification debt whose
    generation stays incomplete for good (a quota candidate the parser
    rejects) re-reading the whole rollout on every walk, forever, because the
    debt is kept and nothing remembers that this exact generation was already
    read; and a window Codex states as zero minutes long counting as such a
    candidate at all. Expected after the upgrade's debt and three walks: the
    zero-minute window qualifies on the first read and retires the debt; the
    rejected candidate is read once, keeps its debt and is reported by
    Doctor, and is read again only once the rollout changes."""
    ns, _jr, _jl, rollout, records = _t4_store(tmp_path, monkeypatch)
    tail = {"zero-window": _f2_zero_window_line(),
            "rejected-candidate": _t4_rejected_line()}[case]
    _t4_rewrite(rollout, records, tail=tail)
    _sync(ns)
    cache = importlib.import_module("_cctally_cache")
    doctor = importlib.import_module("_cctally_doctor")
    path, root = _session_file(ns, rollout)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache.record_codex_quota_reread_debt(
            conn, (root, path), "upgradeQualification",
            now="2026-07-20T12:00:00Z")
        conn.commit()
    finally:
        conn.close()
    reads = []
    real_read = cache._codex_requalification_read

    def counting_read(conn, identity):
        reads.append(identity)
        return real_read(conn, identity)

    monkeypatch.setattr(cache, "_codex_requalification_read", counting_read)
    for _ in range(3):
        _sync(ns)
    assert len(reads) == 1, f"re-read {len(reads)} times: {reads}"
    if case == "zero-window":
        assert _t4_debt(ns) == []
        assert doctor._load_codex_quota_unqualified_count_for_doctor() == 0
        return
    assert _t4_debt(ns) == [(path, "upgradeQualification")]
    assert doctor._load_codex_quota_unqualified_count_for_doctor() == 1
    assert [row[-1] for row in _t4_row(ns, rollout)] == [14.0]

    # The rollout changes: the next walk owes it a read again.
    records.append(token_records(1, session_id="t4", start_minute=9)[-1])
    _t4_rewrite(rollout, records, tail=tail)
    _sync(ns)
    _sync(ns)
    assert len(reads) == 2, reads
    assert _t4_debt(ns) == [(path, "upgradeQualification")]


#: A production journal's suffix past the fold's applied prefix reaches the
#: claim's 8 MiB bound within days of ordinary growth; the fixture scales
#: that bound down so eight unrelated records exceed it.
_F5_SUFFIX_BOUND = 2048


def _f5_rewrite_in_place(rollout, before, after):
    """Codex rewriting one line's percent in place: same length, same inode."""
    old = f'"used_percent":{before}'.encode()
    new = f'"used_percent":{after}'.encode()
    data = rollout.read_bytes()
    assert len(old) == len(new) and data.count(old) == 1
    with open(rollout, "r+b") as handle:
        handle.seek(data.index(old))
        handle.write(new)


def _f5_transitions(jr, jl):
    return [value for kind, value in _t4_quota_journal(jr, jl)
            if kind == "transition"]


@pytest.mark.parametrize("route", ["cache-sync", "hook"])
def test_973_verified_corrections_land_without_a_stats_rebuild(
    tmp_path, monkeypatch, capsys, route,
):
    """F5. Detects (stored data, accuracy): verified in-place corrections
    held as `appendConflict` reread debt until someone runs `db rebuild --db
    stats`. The walk's claim frontier was the coverage certificate's
    `appliedThrough`, which the first correction's file reset deletes (a new
    incarnation invalidates the certificate) and which nothing but a rebuild
    re-mints; the suffix past it then exceeds the claim's bound on every walk
    and every requalification read, forever. Expected through an explicit
    `cache-sync --source codex` (one run per generation) and through the
    hook's legs (the budgeted sync, the replay-drain worker it hands the
    file reset to, then the stats ingest; at most two ticks per generation): 14 -> 13 lands, the five-generation chain
    14 -> 13 -> 12 -> 14 -> 13 resolves to 13 with one transition each, and
    no debt is left."""
    import functools
    ns, jr, jl, rollout, _records = _t4_store(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(cache, "_request_codex_drain_worker",
                        lambda command: "spawned")
    _sync(ns)
    _rebuild(jr)  # the certificate, minted at the journal's end
    for index in range(8):  # ordinary growth past it, elsewhere
        jr.append_record(_codex_quota_obs(
            jl, source_path="/codex/root-a/elsewhere.jsonl",
            line_offset=100 + index * 50,
            captured_at_utc=f"2026-07-15T10:{index:02d}:00+00:00"))
    monkeypatch.setattr(jr, "append_records_if_clear", functools.partial(
        jr.append_records_if_clear, max_suffix_bytes=_F5_SUFFIX_BOUND))

    def tick():
        if route == "cache-sync":
            capsys.readouterr()
            code = ns["main"](["cache-sync", "--source", "codex"])
            assert code == 0, capsys.readouterr().err
            return
        conn = ns["open_cache_db"]()
        try:
            requested = ns["sync_codex_cache"](
                conn, budget_seconds=30.0).drain_requested
        finally:
            conn.close()
        # The detached worker the budgeted sync hands a file reset to.
        if cache.CODEX_REPLAY_DRAIN_COMMAND in requested:
            assert ns["main"]([cache.CODEX_REPLAY_DRAIN_COMMAND]) == 0
        jr.run_stats_ingest(mode="authoritative")

    chain = (14.0, 13.0, 12.0, 14.0, 13.0)
    for before, after in zip(chain, chain[1:]):
        _f5_rewrite_in_place(rollout, before, after)
        for _ in range(1 if route == "cache-sync" else 2):
            tick()
        assert [row[-1] for row in _t4_row(ns, rollout)] == [after], (
            f"{before} -> {after} did not land; debt {_t4_debt(ns)}")
    assert _f5_transitions(jr, jl) == list(chain[1:])
    assert _t4_debt(ns) == []


def test_973_a_correction_in_an_owed_domain_is_decided_after_placement(
    tmp_path, monkeypatch,
):
    """#973 FR1 (F7, I12(e)). Detects (stored data, accuracy): the walk
    deciding a verified in-place correction against a domain whose
    placement is still owed. The unplaced earlier reading is no counted
    predecessor, so the correction was appended as a second observation at
    its key and the placement made the pair a conflict, both readings kept
    uncounted. Expected (A3-2, spec 5.7): the walk finishes the owed
    placement first and decides against it, so the correction lands as a
    transition, the raw value is counted and no conflict or debt stands."""
    ns, jr, jl, rollout, _records = _t4_store(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    store = importlib.import_module("_lib_codex_quota_store")
    real_drain = cache.drain_codex_quota_placement
    # The first walk's placement is deferred and nothing drains it, so the
    # domain is still owed when the correction is walked.
    monkeypatch.setattr(cache, "_CODEX_WALK_PLACEMENT_ATTEMPT_ROWS", 0)
    monkeypatch.setattr(cache, "drain_codex_quota_placement",
                        lambda conn, **_kw: "pending")
    _sync(ns)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("SELECT COUNT(*) FROM codex_quota_dirty_domains"
                            ).fetchone() == (1,), "setup: the domain is owed"
    finally:
        conn.close()
    assert _t4_row(ns, rollout) == []
    monkeypatch.setattr(cache, "_CODEX_WALK_PLACEMENT_ATTEMPT_ROWS", None)
    monkeypatch.setattr(cache, "drain_codex_quota_placement", real_drain)
    _f5_rewrite_in_place(rollout, 14.0, 13.0)
    _sync(ns)
    conn = ns["open_cache_db"]()
    try:
        conflicts = store.any_conflict(conn)
    finally:
        conn.close()
    assert not conflicts, "the correction was decided as a conflict"
    assert [row[-1] for row in _t4_row(ns, rollout)] == [13.0]
    assert _f5_transitions(jr, jl) == [13.0]
    assert _t4_debt(ns) == []


def test_973_a_record_the_fold_already_holds_is_no_append_conflict(
    tmp_path, monkeypatch,
):
    """F5. Detects (machine safety, accuracy): the walk's claim calling a
    journal record at its key a conflict although the fold already holds it,
    because it compared the record's id with occurrence ids and a cutover
    (bootstrap) observation's occurrence id carries its payload digest. Every
    correction of a reading the cutover exported then owed an
    `appendConflict` reread that could never clear. Expected: the correction
    appends its transition and no `appendConflict` debt is ever recorded."""
    ns, jr, jl, rollout, _records = _t4_store(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    core = importlib.import_module("_cctally_core")
    _sync(ns)
    # The walked reading as the cutover exported it: the same line under a
    # bootstrap id, and the fold holding that occurrence instead.
    (segment,) = jr.list_segments()
    lines = (core.JOURNAL_DIR / segment).read_bytes().splitlines(keepends=True)
    (index, walked), = [
        (i, record) for i, record in enumerate(map(jl.decode_line, lines))
        if record and (record.get("payload") or {}).get("kind")
        == "quota_window_snapshot"]
    exported = dict(walked, id=jl.bootstrap_id("quota_window_snapshots", 1))
    lines[index] = jl.encode_line(exported)
    (core.JOURNAL_DIR / segment).write_bytes(b"".join(lines))
    conn = _raw_cache()
    try:
        store = importlib.import_module("_lib_codex_quota_store")
        (rowid,) = conn.execute(
            "SELECT occurrence_rowid FROM codex_quota_occurrences "
            "WHERE occurrence_id = ?",
            (store.encode_occurrence_id(walked["id"]),)).fetchone()
        conn.execute("DELETE FROM codex_quota_placements "
                     "WHERE occurrence_rowid = ?", (rowid,))
        conn.execute("DELETE FROM codex_quota_occurrences "
                     "WHERE occurrence_rowid = ?", (rowid,))
        conn.commit()
    finally:
        conn.close()
    _apply(ns, jr, [exported], coordinates=[
        (segment, sum(len(line) for line in lines[:index]))])
    owed = []
    real_record = cache.record_codex_quota_reread_debt

    def recording(conn, identity, reason, **kw):
        owed.append(reason)
        return real_record(conn, identity, reason, **kw)

    monkeypatch.setattr(cache, "record_codex_quota_reread_debt", recording)
    _f5_rewrite_in_place(rollout, 14.0, 13.0)
    _sync(ns)
    assert "appendConflict" not in owed, owed
    assert [row[-1] for row in _t4_row(ns, rollout)] == [13.0]
    assert _t4_quota_journal(jr, jl) == [("obs", 14.0), ("transition", 13.0)]


# ==========================================================================
# #973 A3-2 — the transaction-wide budget, local deferral, debt and the WAL
# ==========================================================================

#: C8 scaled for these fixtures (production 20,000): the kernel constant is
#: read at call time by every bounded writer.
_A3B_MAX = 400
_A3B_UUID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff{:04d}"


def _a3b_line(index, cumulative):
    """A token_count line carrying one distinct weekly reading."""
    minute = 2 + index
    stamp = f"2026-07-20T{10 + minute // 60:02d}:{minute % 60:02d}:00.000Z"
    return {
        "timestamp": stamp, "type": "event_msg",
        "payload": {"type": "token_count", "info": {
            "last_token_usage": {
                "input_tokens": 60, "cached_input_tokens": 0,
                "output_tokens": 40, "reasoning_output_tokens": 0,
                "total_tokens": 100},
            "total_token_usage": {"total_tokens": cumulative},
            "rate_limits": dict(_T4_LIMITS, primary={
                "used_percent": float(index % 97) + 0.5,
                "window_minutes": 10080, "resets_at": 1785150000})}},
    }


def _a3b_rollout(provider, number, readings):
    rollout = (provider / "sessions" / "2026" / "07" / "20"
               / f"rollout-2026-07-20T10-00-00-{_A3B_UUID.format(number)}.jsonl")
    records = token_records(0, session_id=f"a3b-{number}") + [
        _a3b_line(index, 100 * (index + 1)) for index in range(readings)]
    write_rollout(rollout, records)
    return rollout


def _a3b_store(tmp_path, monkeypatch, *, big=160, small=(3, 3, 3)):
    """One rollout with more new readings than a scaled transaction can
    place, among small ones, under a scaled C8."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    rollouts = [_a3b_rollout(provider, 1, small[0]),
                _a3b_rollout(provider, 2, big)]
    rollouts += [_a3b_rollout(provider, 3 + i, n)
                 for i, n in enumerate(small[1:])]
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", _A3B_MAX)
    store = importlib.import_module("_lib_codex_quota_store")
    import functools
    # Pre-A3-2 code bound the default at definition time; an explicit budget
    # passed by a caller still wins over this partial.
    monkeypatch.setattr(store, "apply_occurrences", functools.partial(
        store.apply_occurrences, change_budget=_A3B_MAX))
    return ns, jr, jl, rollouts[1], [r for i, r in enumerate(rollouts) if i != 1]


class _A3TxnChanges:
    """Every cache transaction's `total_changes` delta, BEGIN to COMMIT, on
    every connection opened on the cache while installed (a statement trace
    on each). Rolled-back work still counts: `total_changes` keeps it, so the
    measure is an upper bound. ``wal_peak`` samples the physical WAL file at
    every transaction boundary."""

    def __init__(self, monkeypatch, db_path):
        import sqlite3
        self._db = str(db_path)
        self._wal = pathlib.Path(self._db + "-wal")
        self.deltas: "list[int]" = []
        self.wal_peak = 0
        real_connect = sqlite3.connect
        outer = self

        def connect(database, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            if outer._db in str(database):
                outer._watch(conn)
            return conn

        monkeypatch.setattr(sqlite3, "connect", connect)

    def sample_wal(self):
        try:
            size = self._wal.stat().st_size
        except OSError:
            size = 0
        self.wal_peak = max(self.wal_peak, size)
        return size

    def _watch(self, conn):
        # A connection does not take weak references; the callback's cycle
        # is collected with the connection.
        state = {"base": None}

        def trace(statement):
            c = conn
            text = statement.lstrip().upper()
            if text.startswith("BEGIN"):
                self.sample_wal()
                state["base"] = c.total_changes
            elif text.startswith(("COMMIT", "END")):
                if state["base"] is not None:
                    self.deltas.append(c.total_changes - state["base"])
                state["base"] = None
            elif text.startswith("ROLLBACK") and " TO " not in text:
                state["base"] = None

        conn.set_trace_callback(trace)


def _a3b_state(ns, rollout):
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        return {
            "obligation": cache.read_codex_quota_obligation(conn),
            "debt": conn.execute(
                "SELECT source_path, reason FROM codex_quota_reread_debt "
                "ORDER BY source_path").fetchall(),
            "dirty": conn.execute(
                "SELECT COUNT(*) FROM codex_quota_dirty_domains").fetchone()[0],
            "rows": [r[0] for r in conn.execute(
                "SELECT used_percent FROM quota_window_snapshots "
                "WHERE source='codex' AND source_path=? ORDER BY line_offset",
                (str(rollout),))],
            "entries": conn.execute(
                "SELECT COUNT(*), COUNT(DISTINCT line_offset) "
                "FROM codex_session_entries WHERE source_path=?",
                (str(rollout),)).fetchone(),
            "complete": conn.execute(
                "SELECT ingest_complete FROM codex_session_files WHERE path=?",
                (str(rollout),)).fetchone(),
        }
    finally:
        conn.close()


def _a3b_oracle(readings):
    return [float(index % 97) + 0.5 for index in range(readings)]


def _a3b_run(ns, route, capsys=None):
    if route == "read":
        capsys.readouterr()
        assert ns["main"](["codex", "quota", "history", "--json"]) == 0
        return json.loads(capsys.readouterr().out)
    if route == "hook":
        # A budgeted walk never builds the quota natural-key index (#977
        # C5); the worker it requests does, as here.
        importlib.import_module("_cctally_journal").ensure_quota_index(
            budgeted=False)
    conn = ns["open_cache_db"]()
    try:
        if route == "hook":
            return ns["sync_codex_cache"](conn, budget_seconds=3600.0)
        return ns["sync_codex_cache"](conn)
    finally:
        conn.close()


def _a3b_arms(monkeypatch):
    cache = importlib.import_module("_cctally_cache")
    armed = []
    real_arm = cache.arm_codex_quota_obligation

    def recording(conn, reason, **kw):
        armed.append(reason)
        return real_arm(conn, reason, **kw)

    monkeypatch.setattr(cache, "arm_codex_quota_obligation", recording)
    return armed


def test_973_a3_an_undone_batch_file_recognises_its_own_records(
    tmp_path, monkeypatch,
):
    """#973 FR1 (F5). Detects (stored data, machine safety): a W11 batch file
    undone by the final C8 guard (or requeued after a lost race) being
    prepared again and taking the journal records its first preparation
    appended for someone else's: every reading became an `unexplainedDedupe`
    reread debt with a `cacheOnly` stand-in, so a clean file was read again
    on every later drain. Expected: the re-preparation recognises its own
    appended records, the file lands as placed observations, and no debt
    or `cacheOnly` reading is left."""
    ns, _jr, _jl = _load(tmp_path, monkeypatch)
    store = importlib.import_module("_lib_codex_quota_store")
    provider = tmp_path / "codex-provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    rollouts = [_a3b_rollout(provider, number, 3) for number in (1, 2, 3)]
    real_over = store.TransactionBudget.over
    guard_calls = []

    def over_once(self):
        if sys._getframe(1).f_code.co_name == "_w11_apply":
            guard_calls.append(1)
            if len(guard_calls) == 2:
                return True
        return real_over(self)

    monkeypatch.setattr(store.TransactionBudget, "over", over_once)
    cache = importlib.import_module("_cctally_cache")
    debts = []
    real_record = cache.record_codex_quota_reread_debt

    def recording(conn, identity, reason, **kw):
        debts.append(reason)
        return real_record(conn, identity, reason, **kw)

    monkeypatch.setattr(cache, "record_codex_quota_reread_debt", recording)
    _sync(ns)
    assert len(guard_calls) >= 2, "the final guard never undid a file"
    for rollout in rollouts:
        state = _a3b_state(ns, rollout)
        assert state["rows"] == _a3b_oracle(3), rollout.name
    assert debts == [], f"the undone file owed rereads: {debts}"
    assert _a3b_state(ns, rollouts[0])["debt"] == []
    conn = ns["open_cache_db"]()
    try:
        kinds = {o["occurrence"].kind for o in store.read_occurrences(conn)}
    finally:
        conn.close()
    assert "cacheOnly" not in kinds, kinds


def test_973_a3_committed_files_leave_the_walk_memo(tmp_path, monkeypatch):
    """#973 FR1b (i). Detects (machine safety): the walk's own-record memo
    (F5) keeping one entry per quota record the sync appended, for the whole
    sync, never pruned when a file's batch committed: on a large first sync
    that is hundreds of MB held in memory by a hook or an explicit sync.
    Only an uncommitted file (the final guard's undo, a lost race) is ever
    prepared again, so a committed file's records are never needed. Batches
    of one file commit each file before the next is prepared. Expected:
    every file's walk begins with no memo entry left from a committed file,
    nothing is left after the sync, and every reading lands once."""
    ns, _jr, _jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    rollouts = [_a3b_rollout(provider, number, 3) for number in (1, 2, 3, 4)]
    cache = importlib.import_module("_cctally_cache")
    monkeypatch.setattr(cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
    real_walk = cache._codex_walk_quota
    held: "list[int]" = []
    memos: list = []

    def walking(*args, **kwargs):
        own = kwargs.get("own")
        if own is not None:
            held.append(len(own))
            memos.append(own)
        return real_walk(*args, **kwargs)

    monkeypatch.setattr(cache, "_codex_walk_quota", walking)
    _sync(ns)
    assert len(held) == len(rollouts), held
    assert held == [0] * len(rollouts), (
        f"committed files' records stayed in the memo: {held}")
    assert len(memos[-1]) == 0, "the memo outlived every file's commit"
    for rollout in rollouts:
        state = _a3b_state(ns, rollout)
        assert state["rows"] == _a3b_oracle(3), rollout.name
        assert state["debt"] == []


def _fr1b_overflow_at(monkeypatch, caller, call):
    """`apply_occurrences` raising `DeferralOverflow` on the ``call``-th
    call from ``caller`` (1-based), as a deferral that does not fit what is
    left of the transaction would."""
    store = importlib.import_module("_lib_codex_quota_store")
    real_apply = store.apply_occurrences
    calls: "list[int]" = []

    def overflowing(conn, occs, *args, **kwargs):
        if sys._getframe(1).f_code.co_name == caller:
            calls.append(1)
            if len(calls) == call:
                raise store.DeferralOverflow("injected")
        return real_apply(conn, occs, *args, **kwargs)

    monkeypatch.setattr(store, "apply_occurrences", overflowing)
    return calls


@pytest.mark.parametrize("route,call", [
    ("sync", 1), ("sync", 2), ("hook", 1)])
def test_973_a3_walk_deferral_overflow_never_escapes_or_arms(
    tmp_path, monkeypatch, route, call,
):
    """#973 FR1b (iv). Detects (machine safety, stored data): a
    `DeferralOverflow` (F9) out of the walk's placement escaping the sync,
    which catches only database and OS errors, so a hook or an explicit
    sync crashed mid-walk; and its handling arming the store-wide
    obligation. Injected on the first file of a batch transaction (it ends
    as a continuation), on a later one (it is undone and prepared again in a
    fresh transaction), and on the budgeted hook walk. Expected: no raise,
    nothing armed, and the next syncs converge to one counted row per
    reading with no debt left."""
    ns, _jr, _jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    rollouts = [_a3b_rollout(provider, number, 3) for number in (1, 2, 3)]
    armed = _a3b_arms(monkeypatch)
    calls = _fr1b_overflow_at(monkeypatch, "_place_walk_quota_rows", call)
    _a3b_run(ns, route)
    assert len(calls) >= call, "the injected overflow never fired"
    assert armed == [], f"a deferral overflow armed: {armed}"
    for _attempt in range(6):
        states = [_a3b_state(ns, rollout) for rollout in rollouts]
        if all(s["rows"] == _a3b_oracle(3) and s["debt"] == []
               and s["dirty"] == 0 and s["entries"] == (3, 3)
               and s["complete"] == (1,) for s in states):
            break
        _a3b_run(ns, route)
    assert armed == []
    for rollout, state in zip(rollouts, states):
        assert state["obligation"] is None
        assert state["rows"] == _a3b_oracle(3), rollout.name
        assert state["debt"] == [], rollout.name
        assert state["entries"] == (3, 3), rollout.name
        assert state["complete"] == (1,), rollout.name


def test_973_a3_debt_drain_deferral_overflow_rolls_back_the_unit(
    tmp_path, monkeypatch,
):
    """#973 FR1b (iv). Detects (machine safety, stored data): a
    `DeferralOverflow` out of the reread-debt drain's placement escaping the
    drain (and the sync or worker running it) with the unit's transaction
    open, or arming the store-wide obligation. Expected: the drain returns,
    the unit is rolled back with its debt still owed, nothing is armed, and
    later drains converge to every reading counted once with no debt."""
    ns, jr, jl, rollouts = _a3b_obligation_debt(
        tmp_path, monkeypatch, files=2, readings=3)
    cache = importlib.import_module("_cctally_cache")
    armed = _a3b_arms(monkeypatch)
    calls = _fr1b_overflow_at(monkeypatch, "_place_walk_quota_rows", 1)

    def drain():
        conn = ns["open_cache_db"]()
        try:
            cache.drain_codex_quota_reread_debt(conn, budget_s=None,
                                                lock_timeout=10.0)
            assert not conn.in_transaction
        finally:
            conn.close()

    drain()
    assert calls, "the injected overflow never fired"
    assert armed == []
    assert any(_a3b_state(ns, rollout)["debt"] for rollout in rollouts), (
        "the overflowing unit's debt was not left owed")
    for _attempt in range(6):
        states = [_a3b_state(ns, rollout) for rollout in rollouts]
        if all(s["rows"] == _a3b_oracle(3) and s["debt"] == []
               for s in states):
            break
        _sync(ns)
        drain()
    assert armed == []
    for rollout, state in zip(rollouts, states):
        assert state["obligation"] is None
        assert state["rows"] == _a3b_oracle(3), rollout.name
        assert state["debt"] == [], rollout.name


@pytest.mark.parametrize("route", ["hook", "sync", "read"])
def test_973_a3_oversized_walk_stays_within_c8_and_never_arms(
    tmp_path, monkeypatch, capsys, route,
):
    """A3-2. Detects (machine safety, stored data): one rollout with more new
    readings than a transaction may place, walked among others, either
    committing a transaction over C8 (each placement used to get a fresh
    budget and the walk batch counted no rows) or arming the store-wide
    `placementOverflow` obligation, which turned every later file's quota
    into reread debt (F8: 6,900 files, a 21.4 GB drain). Expected on the
    hook, explicit-sync and sync-before-read routes: no transaction changes
    more than C8 rows, nothing is armed, no reread debt is owed, and the
    oversized file converges through its continuations to one counted row
    per distinct reading with no duplicated accounting. The walk counts the
    file once however many prefixes it commits (#1218): counted per prefix, a
    clean walk never matched its file total and withheld its completion."""
    big = 160
    ns, jr, jl, rollout, smalls = _a3b_store(tmp_path, monkeypatch, big=big)
    core = importlib.import_module("_cctally_core")
    ns["open_cache_db"]().close()
    txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    armed = _a3b_arms(monkeypatch)
    for _attempt in range(40):
        stats = _a3b_run(ns, route, capsys)
        state = _a3b_state(ns, rollout)
        assert armed == [], f"a file's size armed a store-wide obligation"
        assert state["obligation"] is None
        assert state["debt"] == [], "an oversized file made files owe rereads"
        if (state["complete"] == (1,) and state["dirty"] == 0
                and len(state["rows"]) == big):
            break
    assert txn.deltas and max(txn.deltas) <= _A3B_MAX, (
        f"a transaction changed {max(txn.deltas)} rows (C8 {_A3B_MAX})")
    assert state["rows"] == _a3b_oracle(big)
    assert state["entries"][0] == state["entries"][1] == big
    for small in smalls:
        assert len(_a3b_state(ns, small)["rows"]) == 3
    assert len(txn.deltas) > 1
    assert _a3b_walk_marker(ns) == "1"
    if route != "read":
        assert (stats.files_processed, stats.files_total) == (4, 4)
        assert stats.full_walk_complete


def _a3b_walk_marker(ns):
    """Whether the last whole-tree walk certified itself."""
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key="
            "'dashboard_codex_full_walk_complete'").fetchone()
    finally:
        conn.close()
    return row and row[0]


def test_1218_a_lost_transaction_recounts_a_split_file_once(
    tmp_path, monkeypatch,
):
    """Detects (stored data): a transaction SQLite ends after a split file's
    earlier prefixes committed leaving the walk's file count wrong, so a
    walk that recovered every file withholds its completion. Expected: the
    lost files are prepared again, and the walk counts each file once and
    certifies."""
    import sqlite3
    # Seven readings fill a prefix, so the last one holds a single reading
    # and leaves its transaction room for the next file.
    big = 22 * 7 + 1
    ns, _jr, _jl, rollout, _smalls = _a3b_store(tmp_path, monkeypatch, big=big)
    cache = importlib.import_module("_cctally_cache")
    real_write = cache._write_codex_file_batch
    writes = []

    def losing_write(conn, **kwargs):
        path = kwargs["path_str"]
        writes.append(path)
        # The first other file applied after the split file's last prefix, in
        # that prefix's own transaction.
        if ("lost" not in writes and path != str(rollout)
                and writes[-2:-1] == [str(rollout)]):
            writes.append("lost")
            conn.rollback()
            raise sqlite3.OperationalError("simulated transaction loss")
        return real_write(conn, **kwargs)

    monkeypatch.setattr(cache, "_write_codex_file_batch", losing_write)
    stats = _sync(ns)
    lost_at = writes.index("lost")
    assert writes[:lost_at].count(str(rollout)) > 1, "the file was not split"
    assert str(rollout) in writes[lost_at:], (
        "the lost transaction did not hold the split file's last prefix")
    state = _a3b_state(ns, rollout)
    assert state["complete"] == (1,) and state["entries"] == (big, big)
    assert (stats.files_processed, stats.files_total) == (4, 4)
    assert stats.full_walk_complete and _a3b_walk_marker(ns) == "1"


@pytest.mark.parametrize("walk", ["sync", "heal-piece"])
def test_1218_a_split_file_whose_continuation_fails_ends_the_walk_uncertified(
    tmp_path, monkeypatch, walk,
):
    """Detects (machine safety, stored data): a split file whose later prefix
    fails for good being queued again from the same cursor without end, with
    both cache writer locks held; and a heal piece reporting that half-read
    file as visited, so that a later piece skips it and certifies. Expected:
    the file fails once like any other, the piece neither visits it nor
    spends its ingest limit on it, and the next clean sync reads the rest."""
    import sqlite3
    big = 160
    ns, _jr, _jl, rollout, smalls = _a3b_store(tmp_path, monkeypatch, big=big)
    cache = importlib.import_module("_cctally_cache")
    real_write = cache._write_codex_file_batch
    writes = []

    def failing_write(conn, **kwargs):
        if kwargs["path_str"] == str(rollout):
            writes.append(kwargs["final_offset"])
            assert len(writes) < 20, "the failed prefix is retried without end"
            if len(writes) > 1:
                raise sqlite3.OperationalError("simulated write failure")
        return real_write(conn, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cache, "_write_codex_file_batch", failing_write)
        conn = ns["open_cache_db"]()
        try:
            stats = ns["sync_codex_cache"](conn, **(
                {"_ingest_limit": 2} if walk == "heal-piece" else {}))
        finally:
            conn.close()
    assert len(writes) == 3, "one committed prefix, then one retried failure"
    assert stats.files_failed == 1
    assert not stats.full_walk_complete and _a3b_walk_marker(ns) is None
    assert _a3b_state(ns, rollout)["complete"] == (0,)
    if walk == "heal-piece":
        assert len(stats.heal_examined) == 2
        assert stats.heal_examined <= {str(path) for path in smalls}
    stats = _sync(ns)
    state = _a3b_state(ns, rollout)
    assert state["complete"] == (1,) and state["entries"] == (big, big)
    assert stats.full_walk_complete and _a3b_walk_marker(ns) == "1"


def test_973_a3_deferred_placement_withholds_only_its_population(
    tmp_path, monkeypatch, capsys,
):
    """A3-2, A3-3. Detects (stored data, accuracy): a bounded prefix whose
    placement does not fit the transaction either falling through to direct
    snapshot insertion or arming the store-wide obligation, and a quota read
    presenting the partially placed history as complete. Expected: the
    prefix's occurrences are stored owed (a revisioned dirty domain), no
    snapshot row is written for them and nothing is armed; while that is
    pending a read of the affected root is withheld with
    `quotaPlacementPending`, a read scoped to another root is not, and once
    the bounded placement drain completes the read is available and equals
    the oracle."""
    big = 60
    ns, jr, jl, rollout, _smalls = _a3b_store(tmp_path, monkeypatch, big=big)
    cache = importlib.import_module("_cctally_cache")
    quota = importlib.import_module("_cctally_quota")
    armed = _a3b_arms(monkeypatch)
    # The placement attempt may change at most this many rows, so a prefix
    # whose placement needs more is deferred (the real trigger is a
    # recompute larger than what remains of the transaction).
    monkeypatch.setattr(cache, "_CODEX_WALK_PLACEMENT_ATTEMPT_ROWS", 20,
                        raising=False)
    real_drain = getattr(cache, "drain_codex_quota_placement", None)
    monkeypatch.setattr(cache, "drain_codex_quota_placement",
                        lambda *a, **k: "pending", raising=False)
    _sync(ns)
    state = _a3b_state(ns, rollout)
    assert armed == [] and state["obligation"] is None and state["debt"] == []
    assert state["dirty"] >= 1, "the oversized prefix was not deferred"
    assert len(state["rows"]) < big, "deferred readings were inserted directly"
    conn = ns["open_cache_db"]()
    try:
        assert quota.codex_quota_withheld_reason(conn) == "quotaPlacementPending"
        assert quota.codex_quota_withheld_reason(
            conn, source_root_keys=["another-root"]) is None
    finally:
        conn.close()
    code, out, _err = _a3_quota(ns, capsys, "history")
    assert json.loads(out).get("withheldReason") == "quotaPlacementPending"
    monkeypatch.setattr(cache, "drain_codex_quota_placement", real_drain)
    _sync(ns)
    state = _a3b_state(ns, rollout)
    assert state["dirty"] == 0
    assert state["rows"] == _a3b_oracle(big)
    code, out, _err = _a3_quota(ns, capsys, "history")
    payload = json.loads(out)
    assert payload.get("withheldReason") is None and payload["windows"], (
        payload.get("withheldReason"), _a3b_state(ns, rollout))
    assert armed == []


def test_973_a3_interrupted_continuation_resumes_without_double_counting(
    tmp_path, monkeypatch,
):
    """A3-2. Detects (stored data): a split file interrupted between two of
    its committed prefixes (a crash before the next prefix's commit) being
    counted twice, losing its unread suffix, or minting a later account at
    the resume offset. Expected: a fresh process finishes the file from the
    committed cursor; every distinct reading is counted once and every
    token line has one accounting row."""
    big = 120
    ns, jr, jl, rollout, _smalls = _a3b_store(
        tmp_path, monkeypatch, big=big, small=(2,))
    cache = importlib.import_module("_cctally_cache")
    core = importlib.import_module("_cctally_core")
    import sqlite3

    class Crash(Exception):
        pass

    def crash_on_second(*_args, **_kwargs):
        # Before the commit of the file's second prefix: its first one
        # already committed an incomplete cursor.
        probe = sqlite3.connect(f"file:{core.CACHE_DB_PATH}?mode=ro", uri=True)
        try:
            row = probe.execute(
                "SELECT ingest_complete FROM codex_session_files WHERE path=?",
                (str(rollout),)).fetchone()
        finally:
            probe.close()
        if row == (0,):
            raise Crash

    monkeypatch.setattr(cache, "_CODEX_BATCH_PRECOMMIT_HOOK", crash_on_second)
    with pytest.raises(Crash):
        _sync(ns)
    first = _a3b_state(ns, rollout)
    assert first["complete"] == (0,), "the first prefix did not commit alone"
    monkeypatch.setattr(cache, "_CODEX_BATCH_PRECOMMIT_HOOK", None)
    ns2 = load_script()
    redirect_paths(ns2, monkeypatch, tmp_path / "data")
    for _attempt in range(20):
        _sync(ns2)
        state = _a3b_state(ns2, rollout)
        if state["complete"] == (1,) and state["debt"] == [] \
                and state["dirty"] == 0:
            break
    assert state["rows"] == _a3b_oracle(big)
    assert state["entries"][0] == state["entries"][1] == big
    assert state["obligation"] is None


def _a3b_debt_rows(ns, rows, *, reason="obligation", root="root-a"):
    conn = ns["open_cache_db"]()
    try:
        conn.executemany(
            "INSERT INTO codex_quota_reread_debt(source_root_key, "
            "source_path, reason, armed_at_utc) VALUES (?, ?, ?, ?)",
            [(root, path, reason, "2026-07-20T00:00:00Z") for path in rows])
        conn.commit()
    finally:
        conn.close()


def test_973_a3_absent_source_debt_retires_in_bounded_pages(
    tmp_path, monkeypatch,
):
    """A3-2. Detects (machine safety): reread debt for thousands of absent
    sources retired one transaction per row (7,022 transactions in P5a), or
    one unbounded transaction, and a drain that cannot resume where an
    interruption left it. Expected: the retirements batch into a few
    transactions each within C8, selected in pages, and a drain stopped
    after its first unit leaves the rest owed for the next drain, which
    finishes them; nothing journaled or cached is deleted."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    cache = importlib.import_module("_cctally_cache")
    core = importlib.import_module("_cctally_core")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    rows = [f"/codex/gone/rollout-{index:05d}.jsonl" for index in range(2500)]
    _a3b_debt_rows(ns, rows)
    txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    units = []

    class Stop(Exception):
        pass

    def between(*_args, **_kwargs):
        units.append(1)
        if len(units) == 1:
            raise Stop

    monkeypatch.setattr(cache, "_CODEX_DRAIN_BETWEEN_UNITS", between,
                        raising=False)
    conn = ns["open_cache_db"]()
    try:
        try:
            cache.drain_codex_quota_reread_debt(conn, budget_s=None,
                                                lock_timeout=10.0)
        except Stop:
            pass
        if conn.in_transaction:
            conn.rollback()
        left = conn.execute(
            "SELECT COUNT(*) FROM codex_quota_reread_debt").fetchone()[0]
        assert 0 < left < len(rows), "the drain was neither paged nor bounded"
        monkeypatch.setattr(cache, "_CODEX_DRAIN_BETWEEN_UNITS", None,
                            raising=False)
        cache.drain_codex_quota_reread_debt(conn, budget_s=None,
                                            lock_timeout=10.0)
        assert conn.execute(
            "SELECT COUNT(*) FROM codex_quota_reread_debt").fetchone()[0] == 0
    finally:
        conn.close()
    assert max(txn.deltas) <= 20_000
    assert len(txn.deltas) <= 2 * (len(rows) // 128 + 2), (
        f"{len(txn.deltas)} transactions for {len(rows)} retirements")


def _a3b_obligation_debt(tmp_path, monkeypatch, *, files, readings):
    """F8's shape: rollouts walked while the obligation is held (each owes
    an `obligation` reread), then the obligation cleared, so a drain has
    every reading to journal and place."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    provider = tmp_path / "codex-provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cache.arm_codex_quota_obligation(conn, "destructiveClear")
        conn.commit()
    finally:
        conn.close()
    rollouts = [_a3b_rollout(provider, 100 + n, readings)
                for n in range(files)]
    _sync(ns)
    assert len(_a3b_state(ns, rollouts[0])["debt"]) == files
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    return ns, jr, jl, rollouts


def _a3b_scale_wal(monkeypatch, *, trigger, backpressure):
    """Scale the WAL thresholds through their test hooks: the W9 size
    trigger (16 MiB), the #297 shrink trigger (64 MiB), the drain's
    backpressure (128 MiB), C8 (so one unit's frames are small beside them)
    and the shrink's 60 s retry and failure cooldowns (no test waits)."""
    wal = importlib.import_module("_lib_wal_checkpoint")
    cache = importlib.import_module("_cctally_cache")
    kernel = importlib.import_module("_lib_codex_quota_recovery")
    monkeypatch.setattr(wal, "SIZE_TRIGGER_BYTES", trigger)
    monkeypatch.setattr(wal, "SHRINK_RETRY_SECONDS", 0.0)
    monkeypatch.setattr(wal, "TIMER_SECONDS", 0.0)
    monkeypatch.setattr(kernel, "MAX_CHANGED_ROWS_PER_TXN", 2000)
    monkeypatch.setattr(cache, "_CODEX_DRAIN_WAL_BACKPRESSURE_BYTES",
                        backpressure, raising=False)
    monkeypatch.setenv("CCTALLY_TEST_CACHE_WAL_TRIGGER_BYTES", str(trigger))
    return wal


def _a3b_armed_drain(ns, cache, wal, **kwargs):
    conn = ns["open_cache_db"]()
    try:
        assert wal.arm(conn), "the drain's connection must be W9-armed"
        policy = wal.policy_for(conn)
        before = policy.attempts
        cache.drain_codex_quota_reread_debt(
            conn, budget_s=None, lock_timeout=10.0, **kwargs)
        left = conn.execute(
            "SELECT COUNT(*) FROM codex_quota_reread_debt").fetchone()[0]
        return policy.attempts - before, left
    finally:
        conn.close()


def test_973_a3_debt_drain_checkpoints_and_keeps_the_wal_bounded(
    tmp_path, monkeypatch,
):
    """A3-2, A3-4. Detects (machine safety): the reread-debt drain committing
    on a W9-armed connection (automatic checkpoints off) without accounting
    its frames, so no checkpoint ever ran and the WAL grew in one generation
    (F8: 7.28 GB). Thresholds are scaled through the test hooks
    (`_a3b_scale_wal`: the 16 MiB size trigger and the 64 / 128 / 256 MiB
    shrink, backpressure and ceiling become 128 KiB / 128 KiB / 512 KiB /
    1 MiB, and C8 2,000). Expected: the drain's commits reach the
    checkpoint policy, and the physical WAL stays under the ceiling
    throughout."""
    ns, jr, jl, rollouts = _a3b_obligation_debt(
        tmp_path, monkeypatch, files=24, readings=60)
    cache = importlib.import_module("_cctally_cache")
    core = importlib.import_module("_cctally_core")
    wal = _a3b_scale_wal(monkeypatch, trigger=128 * 1024,
                         backpressure=512 * 1024)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    attempts, left = _a3b_armed_drain(ns, cache, wal)
    txn.sample_wal()
    assert (attempts, txn.wal_peak <= 1024 * 1024) == (attempts, True), (
        f"the drain's WAL reached {txn.wal_peak} bytes with {attempts} "
        f"W9 checkpoint attempts and {len(txn.deltas)} commits")
    assert attempts > 0, "the drain's commits never reached the W9 policy"
    assert left == 0
    for rollout in rollouts:
        assert _a3b_state(ns, rollout)["rows"] == _a3b_oracle(60)


def test_973_a3_a_pinned_reader_makes_the_drain_yield_and_resume(
    tmp_path, monkeypatch,
):
    """A3-2, A3-4. Detects (machine safety): a drain that keeps appending to
    a WAL an external reader pins (no checkpoint can reset it) and so grows
    it without bound. Expected: once the WAL reaches the backpressure
    threshold the drain yields with its remaining debt durably owed and the
    WAL bounded; after the reader is released the next drain finishes.

    #973 FR1 (I12 g). Also detects (machine safety): a drain that keeps
    yielding behind the pinned reader reported nowhere, so quota stays
    behind with no hint that a reader holds the WAL. Doctor's Codex quota
    check names it once the drain has yielded on consecutive backpressure
    checks, with the reader-closing remediation, and drops it once a drain
    no longer meets backpressure.

    #973 FR1b (iii). Also detects: the warning staying forever once the
    reader has closed and no drain runs to clear the yield record (no debt
    left). Expected: doctor reports it only while `cache.db-wal` is still at
    or over the threshold, and writes nothing."""
    import sqlite3
    doctor = importlib.import_module("_lib_doctor")

    def quota_check():
        state = ns["doctor_gather_state"]()
        (check,) = [c for cat in doctor.run_checks(state).categories
                    for c in cat.checks if c.id == "data.codex_quota"]
        return check

    ns, jr, jl, rollouts = _a3b_obligation_debt(
        tmp_path, monkeypatch, files=24, readings=60)
    cache = importlib.import_module("_cctally_cache")
    core = importlib.import_module("_cctally_core")
    wal = _a3b_scale_wal(monkeypatch, trigger=128 * 1024,
                         backpressure=512 * 1024)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    reader = sqlite3.connect(str(core.CACHE_DB_PATH))
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM codex_session_files").fetchone()
    txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    try:
        _attempts, left = _a3b_armed_drain(ns, cache, wal)
        txn.sample_wal()
        assert left > 0, "the drain did not yield to the pinned reader"
        assert txn.wal_peak <= 1024 * 1024, (
            f"the pinned WAL reached {txn.wal_peak} bytes")
        assert "drain_yielding" not in quota_check().details, (
            "one yield is not yet persistent")
        for _ in range(2):
            _attempts, more = _a3b_armed_drain(ns, cache, wal)
            assert more > 0
        pinned = quota_check()
        assert pinned.details["drain_yielding"]["yields"] >= 3
        assert pinned.severity in ("warn", "fail")
        assert "close" in (pinned.remediation or "").lower(), pinned
    finally:
        reader.rollback()
        reader.close()
    # FR1b (iii): the reader closed and the WAL was reset, but no drain has
    # run since, so the yield record is stale. Doctor checks the WAL it
    # names (read-only) and no longer reports a pinned drain.
    conn = ns["open_cache_db"]()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    assert cache._codex_drain_yield_path().exists(), "the record is not stale"
    stale = quota_check()
    assert "drain_yielding" not in stale.details, (
        "a stale yield record kept the warning after the WAL was reset")
    assert "quota drain paused" not in stale.summary
    assert cache._codex_drain_yield_path().exists(), "doctor wrote the record"
    _attempts, left = _a3b_armed_drain(ns, cache, wal)
    assert left == 0
    after = quota_check()
    assert "drain_yielding" not in after.details
    assert "quota drain paused" not in after.summary
    assert cache.codex_quota_drain_yielding() is None
    for rollout in rollouts:
        assert _a3b_state(ns, rollout)["rows"] == _a3b_oracle(60)


#: #973 I12(b) / R16: the largest quota-retaining rollout measured on the
#: operator's store, in readings, and the size this test resets on the
#: merge path. The reset transaction is one unsplit write, linear in the
#: file's readings, so its WAL is projected to the operator's size; the
#: full-size run (`CCTALLY_TEST_R16_READINGS=35226`, about 260 s on a
#: runner) is the recorded measurement (R16).
_R16_OPERATOR_READINGS = 35_226
_R16_READINGS = 2_000


def _r16_line(index):
    """`_a3b_line` with second-resolution stamps, so the operator-scale
    reading count stays within one day."""
    line = _a3b_line(index, 100 * (index + 1))
    second = 120 + index
    line["timestamp"] = (f"2026-07-20T{10 + second // 3600:02d}:"
                         f"{second // 60 % 60:02d}:{second % 60:02d}.000Z")
    return line


def test_973_resetting_the_largest_rollout_keeps_the_wal_under_the_ceiling(
    tmp_path, monkeypatch, capsys,
):
    """#973 FR1 (I12 b, residual R16). Detects (machine safety): a reset
    rollout's re-read being one unsplit transaction (A3-2's staged
    replacement was not built for resets) whose WAL, at the operator's
    largest file (35,226 readings), passes the 256 MiB ceiling of
    amendment 2 Q8 -- for instance when the per-reading cost of a reset
    grows. Expected, at production C8 and thresholds: the reset's physical
    WAL peak, projected linearly from the reset size to the operator's,
    stays at or under 256 MiB, and the file converges. The peak and the
    largest transaction's change count are printed for the record."""
    import os as _os
    readings = int(_os.environ.get("CCTALLY_TEST_R16_READINGS",
                                   _R16_READINGS))
    ns, _jr, _jl = _load(tmp_path, monkeypatch)
    core = importlib.import_module("_cctally_core")
    provider = tmp_path / "codex-provider"
    monkeypatch.setenv("CODEX_HOME", str(provider))
    ns["open_db"]().close()
    rollout = (provider / "sessions" / "2026" / "07" / "20"
               / f"rollout-2026-07-20T10-00-00-{_A3B_UUID.format(9973)}.jsonl")
    records = token_records(0, session_id="r16") + [
        _r16_line(index) for index in range(readings)]
    write_rollout(rollout, records)
    _sync(ns)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    txn = _A3TxnChanges(monkeypatch, core.CACHE_DB_PATH)
    _t4_rewrite(rollout, records)
    for _ in range(4):
        _sync(ns)
        txn.sample_wal()
        if not _a3b_state(ns, rollout)["debt"]:
            break
    state = _a3b_state(ns, rollout)
    projected = txn.wal_peak * max(1.0, _R16_OPERATOR_READINGS / readings)
    with capsys.disabled():
        print(f"\n[R16] readings={readings} wal_peak={txn.wal_peak} "
              f"projected={int(projected)} "
              f"max_txn_changes={max(txn.deltas, default=0)} "
              f"txns={len(txn.deltas)}")
    assert projected <= 256 * 1024 * 1024, (txn.wal_peak, projected)
    assert state["debt"] == [] and state["obligation"] is None, state
    assert state["rows"] == [float(i % 97) + 0.5 for i in range(readings)]


def test_1228_drain_keeps_debt_if_the_key_write_fails(tmp_path, monkeypatch):
    """Failing the second durable leg must leave the whole reread unit owed."""
    ns, jr, jl, (rollout,) = _a3b_obligation_debt(
        tmp_path, monkeypatch, files=1, readings=3)
    cache = importlib.import_module("_cctally_cache")
    jr.ensure_quota_index(budgeted=False)

    def fail(*_args):
        raise OSError("lost keys")

    def drain():
        conn = ns["open_cache_db"]()
        try:
            return cache.drain_codex_quota_reread_debt(
                conn, budget_s=None, lock_timeout=10.0)
        finally:
            conn.close()

    with monkeypatch.context() as patch:
        patch.setattr(jr, "_quota_commit_keys", fail)
        with pytest.raises(OSError, match="lost keys"):
            drain()
    failed = _a3b_state(ns, rollout)
    assert failed["debt"] and failed["rows"] == []
    assert drain() == 1
    assert drain() == 0
    assert _a3b_state(ns, rollout)["rows"] == _a3b_oracle(3)
    assert len(_t4_quota_journal(jr, jl)) == 3


@pytest.mark.parametrize("failure", ["segment-sync", "unavailable-index"])
def test_1228_review_reread_only_recovery(tmp_path, monkeypatch, failure):
    """Neither a repeated sync failure nor a missing worker may lose a debt."""
    import fcntl
    import os

    ns, jr, jl, (rollout,) = _a3b_obligation_debt(
        tmp_path, monkeypatch, files=1, readings=3)
    cache = importlib.import_module("_cctally_cache")
    core = importlib.import_module("_cctally_core")
    jr.ensure_quota_index(budgeted=False)

    def drain():
        conn = ns["open_cache_db"]()
        try:
            return cache.drain_codex_quota_reread_debt(
                conn, budget_s=60.0, lock_timeout=10.0)
        finally:
            conn.close()

    if failure == "segment-sync":
        sync = os.fsync

        def deny(fd):
            for name in jr.list_segments():
                if os.path.samestat((core.JOURNAL_DIR / name).stat(), os.fstat(fd)):
                    raise OSError("unsynced journal")
            sync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", deny)
            for _ in range(2):
                with pytest.raises(OSError, match="unsynced journal"):
                    drain()
                state = _a3b_state(ns, rollout)
                assert state["rows"] == [] and state["debt"]
                assert len(_t4_quota_journal(jr, jl)) == 3
    else:
        with (core.JOURNAL_DIR / jr._QUOTA_DEDUP_INDEX_NAME).open("ab") as stream:
            stream.write(b"broken-01234567890\n")
        launches = []

        def spawn(command):
            assert command == jr.QUOTA_INDEX_REBUILD_COMMAND
            for path in (core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH):
                with path.open("rb") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            launches.append(command)
            return jr.cmd_quota_index_rebuild_internal(None) == 0

        monkeypatch.setattr(importlib.import_module("_cctally_update"),
                            "_spawn_detached", spawn)
        assert drain() == 0
        assert launches and _a3b_state(ns, rollout)["debt"]
    assert drain() == 1
    assert drain() == 0
    assert _a3b_state(ns, rollout)["rows"] == _a3b_oracle(3)
    assert len(_t4_quota_journal(jr, jl)) == 3
