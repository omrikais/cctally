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


# ==========================================================================
# #1213 / #973 T3 — the shared recovery leg (spec 5.11, 8.2 B2-B7)
# ==========================================================================

def _window_assertion(jl, *, at="2026-07-15T12:30:00Z", account=ACCOUNT):
    return jl.make_codex_window_attribution(
        at=at, account_key=account, source_root_key="root-a",
        logical_limit_key="limit-primary", observed_slot="primary",
        window_minutes=10080, raw_resets_at_utc=[RESET],
        canonical_resets_at_utc=RESET)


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


@pytest.mark.parametrize("entry", ["ingest"])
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


@pytest.mark.parametrize("failure", ["transient"])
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
    "forecast": ((), "forecasts", 1),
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


@pytest.mark.parametrize("quota_rows", [True])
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


@pytest.mark.parametrize("order", ["walk-first"])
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


def _t4_rejected_line():
    line = _t4_quota_line(15.0, timestamp="2026-07-20T10:05:00.000Z")
    del line["payload"]["info"]["rate_limits"]["primary"]["used_percent"]
    return (json.dumps(line, separators=(",", ":")) + "\n").encode()


@pytest.mark.parametrize("case", ["torn-tail"])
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


@pytest.mark.parametrize("order", ["smaller-first"])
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


_I5_ONE = "/codex/root-a/one.jsonl"
_I5_TWO = "/codex/root-a/two.jsonl"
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


@pytest.mark.parametrize("route", ["rebuild"])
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


def _i5_remove_cache():
    """Lose cache.db and its sidecars, as a user deleting it does."""
    core = importlib.import_module("_cctally_core")
    base = pathlib.Path(core.CACHE_DB_PATH)
    for suffix in ("", "-wal", "-shm"):
        sibling = base.with_name(base.name + suffix)
        if sibling.exists():
            sibling.unlink()


@pytest.mark.parametrize("journal", ["codex-quota"])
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


def _a3b_arms(monkeypatch):
    cache = importlib.import_module("_cctally_cache")
    armed = []
    real_arm = cache.arm_codex_quota_obligation

    def recording(conn, reason, **kw):
        armed.append(reason)
        return real_arm(conn, reason, **kw)

    monkeypatch.setattr(cache, "arm_codex_quota_obligation", recording)
    return armed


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
    monkeypatch.setattr(wal, "RETRY_SECONDS", 0.0)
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


def _replay_checkpoint_probe(monkeypatch, wal, *, fail=()):
    """Record every checkpoint the policy runs: whether both cache writer
    flocks were free, and the row (attempt numbers in ``fail`` lose, as one
    does against another connection's checkpoint). Another process commits
    during each of them, so a complete one never lets the WAL start over."""
    import fcntl
    core = importlib.import_module("_cctally_core")
    real, seen = wal.run_passive_checkpoint, []

    def free(path):
        with open(path, "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def probe(conn):
        row = (1, -1, -1) if len(seen) + 1 in fail else real(conn)
        rival = sqlite3.connect(core.CACHE_DB_PATH, timeout=5)
        try:
            rival.execute("PRAGMA wal_autocheckpoint=0")
            rival.execute("INSERT OR REPLACE INTO cache_meta (key, value) "
                          "VALUES ('t1258_rival', ?)", (str(len(seen)),))
            rival.commit()
        finally:
            rival.close()
        seen.append((free(core.CACHE_LOCK_PATH)
                     and free(core.CACHE_LOCK_CODEX_PATH), row))
        return row

    monkeypatch.setattr(wal, "run_passive_checkpoint", probe)
    return seen


def test_1258_replay_chunks_checkpoint_outside_the_writer_locks(
    tmp_path, monkeypatch,
):
    """Detects (runaway disk use, a lock that shuts a user out): the bounded
    quota replay left its checkpoints to SQLite, which ran them inside each
    commit, under both writer locks, where the process's own timed attempt
    collides with them. The one it lost stopped every checkpoint for 60 s
    and the WAL grew to 802 MiB (#1258). Expected: each chunk reaches the
    process's checkpoint policy with both locks free, a lost attempt leaves
    no frames behind, and the restored rows are the same. Beside a
    process that keeps committing, every checkpoint is complete and the WAL
    still grew by every chunk (3.5 GiB on a full-size copy), so the WAL is
    also emptied once it is large."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    wal = importlib.import_module("_lib_wal_checkpoint")
    core = importlib.import_module("_cctally_core")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    _a2_boundary_journal(jr, jl)
    _clear_codex_derived_rows(ns)
    assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
    expected = _a2_quota_state(ns)
    _clear_codex_derived_rows(ns)

    wal.reset_policies()
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", 2)
    monkeypatch.setattr(wal, "SIZE_TRIGGER_BYTES", 1)
    monkeypatch.setattr(wal, "WAL_BOUND_BYTES", 1)
    monkeypatch.setattr(wal, "BATCH_RETRY_SECONDS", 0.0)
    left = pathlib.Path(f"{core.CACHE_DB_PATH}-wal")
    chunks = []
    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS",
                        lambda _n: chunks.append(left.stat().st_size))
    seen = _replay_checkpoint_probe(monkeypatch, wal, fail={2})
    try:
        assert jr.recover_quota_cache_from_journal(quiet=True)["complete"]
        assert len(chunks) > 3 and len(seen) >= len(chunks), (chunks, seen)
        assert all(unlocked for unlocked, _row in seen), seen
        assert seen[1][1] == (1, -1, -1)
        assert wal.checkpoint_complete(seen[2][1]), seen
        assert set(chunks) == {0}, f"the WAL kept the chunks' frames: {chunks}"
        assert _a2_quota_state(ns) == expected
    finally:
        wal.reset_policies()


def test_1258_a_stats_rebuild_drains_the_replay_wal_at_exit(
    tmp_path, monkeypatch, capsys,
):
    """Detects (runaway disk use): `db rebuild --db stats` replays the quota
    leg on connections whose automatic checkpoints are off, loses its last
    attempt and exits with the replay's frames left in the WAL. The finalizer
    of an ordinary exit must know the store and empty it."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    wal = importlib.import_module("_lib_wal_checkpoint")
    core = importlib.import_module("_cctally_core")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    _a2_boundary_journal(jr, jl)
    _clear_codex_derived_rows(ns)
    wal.reset_policies()
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", 2)
    monkeypatch.setattr(wal, "SIZE_TRIGGER_BYTES", 1)
    real = wal.run_passive_checkpoint
    lost = []
    monkeypatch.setattr(wal, "run_passive_checkpoint",
                        lambda conn: lost.append(1) or (1, -1, -1))
    left = pathlib.Path(f"{core.CACHE_DB_PATH}-wal")
    try:
        assert ns["main"](["db", "rebuild", "--db", "stats", "--json"]) == 0
        assert _coverage_state(ns, jr)[0], "the rebuild ran no quota replay"
        assert lost and left.stat().st_size > 0
        monkeypatch.setattr(wal, "run_passive_checkpoint", real)
        wal.finalize()
        assert not left.exists() or left.stat().st_size == 0
        assert len(_a2_quota_state(ns)) == 5
    finally:
        wal.reset_policies()


def test_1258_an_interrupted_chunk_ends_its_transaction_before_the_locks(
    tmp_path, monkeypatch,
):
    """Detects (a lock that shuts a user out): a chunk that an unexpected
    exception ends gives the writer locks back while its transaction is still
    open, so the next writer passes the locks and meets `database is
    locked`. The chunk's connection now outlives the locks (#1258)."""
    ns, jr, jl = _load(tmp_path, monkeypatch)
    locks = importlib.import_module("_lib_cache_writer_lock")
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    _a2_boundary_journal(jr, jl)
    _clear_codex_derived_rows(ns)

    class Unexpected(Exception):
        pass

    def broken(cache, *_args, **_kwargs):
        cache.execute("INSERT OR REPLACE INTO cache_meta (key, value) "
                      "VALUES ('t1258', 'half')")
        raise Unexpected

    real_release, begun = locks.release_cache_writer_flocks, []

    def release(held):
        rival = sqlite3.connect(
            importlib.import_module("_cctally_core").CACHE_DB_PATH, timeout=0)
        try:
            rival.execute("BEGIN IMMEDIATE")
            begun.append(True)
        except sqlite3.OperationalError:
            begun.append(False)
        finally:
            rival.close()
        real_release(held)

    monkeypatch.setattr(jr, "_apply_quota_records", broken)
    monkeypatch.setattr(jr, "_apply_deferred_quota_bounded", broken)
    monkeypatch.setattr(locks, "release_cache_writer_flocks", release)
    with pytest.raises(Unexpected):
        jr.recover_quota_cache_from_journal(quiet=True)
    assert begun and all(begun), begun
    conn = _raw_cache()
    try:
        assert conn.execute("SELECT 1 FROM cache_meta WHERE key = 't1258'"
                            ).fetchone() is None
    finally:
        conn.close()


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
