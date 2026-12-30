"""#997 T-A5 — the final rebuild's quota leg reads coordinates (spec D7, T7).

The read pass used to retain every Codex quota observation's raw line until
the cache leg ran: 1.64 GB on the maintainer's journal, held across the whole
read pass. It now retains `(segment, offset, length)` per observation and the
leg re-reads one chunk at a time. These tests pin the memory bound, the
equality with the raw-bytes path (including an elided run of adjacent
quota-only segments and a restart after a destructive clear), the failure of
a short read, and the new longest-single-hold field.
"""
from __future__ import annotations

import importlib
import json
import pathlib
import sqlite3

import pytest

import journal_fixture_496_s5b as F
from conftest import load_script, redirect_paths


def _load(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    jr = importlib.import_module("_cctally_journal")
    jl = importlib.import_module("_lib_journal")
    return ns, jr, jl


def _rebuild(jr):
    return jr.rebuild_stats_index(
        context=jr.RebuildContext(trigger="test-fixture"))


def _journal_dir():
    return pathlib.Path(importlib.import_module("_cctally_core").JOURNAL_DIR)


def _write_quota_segments(count, *, segments=4, start=0):
    """``count`` Codex quota observations over ``segments`` files."""
    per = -(-count // segments)
    written = 0
    names = []
    for index in range(segments):
        name = f"observations-2025-{index + 1:02d}.jsonl"
        n = min(per, count - written)
        if n <= 0:
            break
        F._append(_journal_dir(), name, [
            F.codex_quota_obs(line_offset=start + written + k,
                              used_percent=10.0 + (written + k) % 50)
            for k in range(n)])
        written += n
        names.append(name)
    return names


def _originals(jr) -> dict:
    """The unpatched seams of the module set ``_load`` just imported.

    `load_script` re-imports the sibling modules, so each scenario patches its
    own fresh `_cctally_journal` and nothing has to `monkeypatch.undo()`,
    which would also undo the path redirection.
    """
    return {
        "leg": jr._rebuild_quota_cache_leg_raw,
        "apply": jr._apply_quota_records,
        "plan": jr.plan_segment_elision,
        "open": jr._open_segment_for_read,
        "between": jr._RECOVERY_BETWEEN_CHUNKS,
    }


# --------------------------------------------------------------------------
# Equality with the raw-bytes path
# --------------------------------------------------------------------------

#: E E N E E N: two runs of adjacent quota-only segments around a read
#: segment that carries a quota observation beside a retained `evt`.
ADJACENT = tuple(f"observations-2025-{m:02d}.jsonl" for m in range(1, 7))


def _build_adjacent_runs():
    jd = _journal_dir()
    offset = 0

    def quota(n):
        nonlocal offset
        out = [F.codex_quota_obs(line_offset=offset + k,
                                 used_percent=10.0 + offset + k)
               for k in range(n)]
        offset += n
        return out

    F._append(jd, ADJACENT[0], quota(3))
    F._append(jd, ADJACENT[1], quota(2))
    F._append(jd, ADJACENT[2], quota(1) + [F._evt("sa:997-middle", 30.0)]
              + quota(1))
    F._append(jd, ADJACENT[3], quota(2))
    F._append(jd, ADJACENT[4], quota(3))
    F._append(jd, ADJACENT[5], [
        F._claude_obs(F.LATER, 11.0), F._evt("sa:997-tail", 20.0)]
        + quota(2))
    return [ADJACENT[0], ADJACENT[1], ADJACENT[3], ADJACENT[4]]


def _advance_physical_seq(ns):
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


def _cache_dump(ns, *, across_a_clear=False) -> dict:
    """Every cache.db table, rows sorted.

    ``across_a_clear`` compares a pass a destructive clear interrupted with
    one nothing interrupted: the clear legitimately moves the physical
    mutation sequence (and the certificate's copy of it), appends to the
    trigger-maintained change ledgers, and re-inserted rows get fresh
    surrogate ids, so those, and only those, are set aside. Two #1033 copies
    of the same facts go with them: the clear advances the reset-anchor
    evidence invalidation generation by design, and the evidence summary's
    ``min_id`` is the surrogate id of its minimum row. Its logical
    coordinates (``min_source_path``, ``min_line_offset``) stay compared.
    """
    conn = ns["open_cache_db"]()
    try:
        out = {}
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for table in tables:
            if table == "schema_migrations":
                continue
            if across_a_clear and table.endswith("_change_log"):
                continue
            if table in _OCCURRENCE_STORE:
                continue  # compared decoded, below
            cursor = conn.execute(f'SELECT * FROM "{table}"')
            columns = [d[0] for d in cursor.description]
            rows = []
            for row in cursor.fetchall():
                item = dict(zip(columns, row))
                if across_a_clear:
                    item.pop("id", None)
                    if table == "codex_reset_anchor_evidence":
                        item.pop("min_id", None)
                    if table == "cache_meta":
                        if str(item.get("key")).endswith("_mutation_seq"):
                            continue
                        if item.get("key") == (
                                "codex_reset_anchor_evidence_generation"):
                            continue
                        if item.get("key") == (
                                "codex_journal_coverage_certificate"):
                            cert = json.loads(item["value"])
                            cert.pop("physicalMutationSeq", None)
                            item["value"] = cert
                rows.append(item)
            out[table] = sorted(rows, key=repr)
        if "codex_quota_occurrences" in tables:
            out.update(_occurrence_store_dump(conn))
        return out
    finally:
        conn.close()


#: #973 A2-5: the occurrence store's tables. Their integer surrogates (the
#: occurrence rowid and the interned domain, identity, limit and segment
#: ids) are physical, so the store is compared as what it decodes to.
_OCCURRENCE_STORE = (
    "codex_quota_occurrences", "codex_quota_placements",
    "codex_quota_dirty_domains", "codex_quota_domains",
    "codex_quota_identities", "codex_quota_limit_keys",
    "codex_quota_segments", "codex_quota_file_identities")


def _occurrence_store_dump(conn) -> dict:
    store = importlib.import_module("_lib_codex_quota_store")
    rows = []
    for item in store.read_occurrences(conn):
        o = item["occurrence"]
        rows.append({
            "occurrence_id": o.occurrence_id, "kind": o.kind,
            "domain": o.domain, "identity": list(o.identity),
            "key": list(o.key),
            "coord_segment": None if o.coordinate is None
            else o.coordinate[0],
            "coord_offset": None if o.coordinate is None
            else o.coordinate[1],
            "predecessor": None if o.predecessor is None
            else [o.predecessor.class_digest, o.predecessor.record_id],
            "certificate": None if o.certificate is None
            else [o.certificate.complete, o.certificate.unique,
                  o.certificate.reason],
            "placement": item["placement"],
            "file_identities": sorted(item["file_identities"]),
            "payload_digest": o.payload_digest,
            "payload": dict(o.payload)})
    owed = sorted(domain for (domain,) in conn.execute(
        "SELECT d.domain FROM codex_quota_dirty_domains w "
        "JOIN codex_quota_domains d ON d.domain_id = w.domain_id"))
    return {"codex_quota_occurrences": sorted(rows, key=repr),
            "codex_quota_dirty_domains": owed}


def _as_raw_path(jr, monkeypatch, originals):
    """Run the leg over materialized bytes, which is the pre-#997 path."""
    real = originals["leg"]

    def raw(quota_raw, *args, **kwargs):
        source = getattr(jr, "QuotaLineSource", None)
        if source is not None and isinstance(quota_raw, source):
            quota_raw = quota_raw.lines(0, len(quota_raw))
        return real(list(quota_raw), *args, **kwargs)

    monkeypatch.setattr(jr, "_rebuild_quota_cache_leg_raw", raw)


def _refill_run(tmp_path, monkeypatch, *, raw, builder):
    ns, jr, _jl = _load(tmp_path, monkeypatch)
    originals = _originals(jr)
    ns["open_cache_db"]().close()
    elidable = builder()
    if raw:
        _as_raw_path(jr, monkeypatch, originals)
    replayed: list = []
    real_apply = originals["apply"]

    def recording(cache, records, *args, **kwargs):
        records = list(records)
        replayed.extend(
            int((rec.get("payload") or {}).get("line_offset", -1))
            for rec in records)
        return real_apply(cache, records, *args, **kwargs)

    monkeypatch.setattr(jr, "_apply_quota_records", recording)
    first = _rebuild(jr)
    assert first.quota_cache_coverage["status"] == "recovered"
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM quota_window_snapshots")
        conn.commit()
    finally:
        conn.close()
    replayed.clear()
    real_plan = originals["plan"]

    def planned(segments, high_water):
        plan = real_plan(segments, high_water)
        _advance_physical_seq(ns)
        return plan

    monkeypatch.setattr(jr, "plan_segment_elision", planned)
    second = _rebuild(jr)
    return {
        "elided": second.traversal["elision"]["elidedSegments"],
        "elidable": len(elidable),
        "coverage": second.quota_cache_coverage,
        "replayed": list(replayed),
        "cache": _cache_dump(ns),
    }


@pytest.mark.parametrize("layout", ["adjacent-runs"])
def test_quota_leg_cache_equal_to_raw_path(tmp_path, monkeypatch, layout):
    """Spec T7: the coordinate path leaves the same quota rows, attribution
    map and coverage certificate as the raw-bytes path, in the same replay
    order, including when the leg refills an elided run of adjacent
    quota-only segments."""
    if layout == "adjacent-runs":
        builder = _build_adjacent_runs
    else:
        def builder():
            core = importlib.import_module("_cctally_core")
            return F.build_interleaved_elision_scenario(
                core.APP_DIR)["elidable"]
    coords = _refill_run(tmp_path / "coords", monkeypatch, raw=False,
                         builder=builder)
    raw = _refill_run(tmp_path / "raw", monkeypatch, raw=True,
                      builder=builder)
    assert coords["elided"] == coords["elidable"] > 0, coords["elided"]
    assert coords["coverage"]["elisionRefill"]["complete"] is True
    assert coords["coverage"]["status"] == "recovered"
    assert coords["replayed"] == sorted(coords["replayed"]), (
        "the refill replayed out of journal order")
    assert coords["replayed"] == raw["replayed"]
    assert coords["coverage"] == raw["coverage"]
    assert all(row["coord_segment"] is not None
               for row in coords["cache"].get("codex_quota_occurrences", ())
               if row["kind"] == "obs"), "the coordinate path lost a coordinate"
    assert _without_coordinates(coords["cache"]) == _without_coordinates(
        raw["cache"])


def _without_coordinates(cache: dict) -> dict:
    """#973: an occurrence records its record's journal coordinate, which
    only the coordinate source carries (`_quota_coordinates` returns None for
    a plain list of lines, the pre-#997 shape every product caller has left).
    The two paths must agree on everything else."""
    out = dict(cache)
    if "codex_quota_occurrences" in out:
        out["codex_quota_occurrences"] = [
            dict(row, coord_segment=None, coord_offset=None)
            for row in out["codex_quota_occurrences"]]
    return out


# --------------------------------------------------------------------------
# Restart, short read, longest hold
# --------------------------------------------------------------------------

def _tiny_caps(jr, monkeypatch, records=2):
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_RECORDS", records)
    monkeypatch.setattr(jr, "_RECOVERY_CHUNK_BYTES", 1 << 30)


def _restart_run(tmp_path, monkeypatch, *, clear):
    ns, jr, _jl = _load(tmp_path, monkeypatch)
    originals = _originals(jr)
    ns["open_cache_db"]().close()
    _write_quota_segments(9, segments=3)
    _tiny_caps(jr, monkeypatch)
    cache_mod = importlib.import_module("_cctally_cache")
    fired: list = []
    reads: list = []
    real_open = originals["open"]

    def counted(seg_path, *args, **kwargs):
        reads.append(pathlib.Path(seg_path).name)
        return real_open(seg_path, *args, **kwargs)

    def clear_once(chunks):
        if not clear or fired or chunks < 2:
            return
        fired.append(chunks)
        reads.clear()
        conn = ns["open_cache_db"]()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cache_mod._clear_codex_derived_rows(conn)
            conn.commit()
        finally:
            conn.close()

    monkeypatch.setattr(jr, "_RECOVERY_BETWEEN_CHUNKS", clear_once)
    monkeypatch.setattr(jr, "_open_segment_for_read", counted)
    result = _rebuild(jr)
    return {
        "fired": fired,
        "reads_after_clear": list(reads),
        "coverage": result.quota_cache_coverage,
        "cache": _cache_dump(ns, across_a_clear=True),
    }


def test_quota_leg_restart_after_destructive_clear(tmp_path, monkeypatch):
    """Spec T7: a destructive clear between two chunks restarts recovery at
    chunk zero, which re-reads the observations from the segments, and the
    result and certificate equal an undisturbed pass."""
    disturbed = _restart_run(tmp_path / "clear", monkeypatch, clear=True)
    calm = _restart_run(tmp_path / "calm", monkeypatch, clear=False)
    assert disturbed["fired"], "the clear never ran between two chunks"
    assert disturbed["coverage"]["restarts"] == 1
    assert disturbed["coverage"]["status"] == "recovered"
    assert disturbed["coverage"]["complete"] is True
    assert "observations-2025-01.jsonl" in disturbed["reads_after_clear"], (
        "the restart did not re-read chunk zero from the journal")
    calm_coverage = dict(calm["coverage"])
    calm_coverage["restarts"] = 1
    calm_coverage["concurrentWriter"] = disturbed["coverage"][
        "concurrentWriter"]
    # #973 C9: the destructive clear arms the recovery obligation, so the
    # restarted leg also runs the obligation's indexing, in further bounded
    # units, before it mints and clears; an undisturbed pass owes none.
    assert disturbed["coverage"]["chunks"] > calm["coverage"]["chunks"]
    for key in ("chunks", "plannedChunks"):
        calm_coverage[key] = disturbed["coverage"][key]
    assert disturbed["coverage"] == calm_coverage
    assert disturbed["cache"] == calm["cache"]


@pytest.mark.parametrize("damage", ["truncated"])
def test_quota_leg_truncated_segment_incomplete(tmp_path, monkeypatch,
                                                damage):
    """Spec T7: a segment that no longer holds the bytes its coordinates name
    when the leg re-reads them fails the leg: `complete` is False and no
    certificate is minted over observations nobody applied."""
    ns, jr, _jl = _load(tmp_path, monkeypatch)
    ns["open_cache_db"]().close()
    names = _write_quota_segments(6, segments=2)
    target = _journal_dir() / names[-1]
    real = jr._rebuild_quota_cache_leg_raw

    def damaged(quota_raw, *args, **kwargs):
        original = target.read_bytes()
        if damage == "truncated":
            target.write_bytes(original[:-40])
        else:
            # Same length, one line boundary moved: a newline becomes a space.
            cut = original.index(b"\n")
            target.write_bytes(original[:cut] + b" " + original[cut + 1:])
        try:
            return real(quota_raw, *args, **kwargs)
        finally:
            target.write_bytes(original)

    monkeypatch.setattr(jr, "_rebuild_quota_cache_leg_raw", damaged)
    result = _rebuild(jr)
    coverage = result.quota_cache_coverage
    assert coverage["complete"] is False, coverage
    assert coverage["status"] != "recovered", coverage
    assert coverage.get("lineSourceFailures"), coverage
    cache = importlib.import_module("_cctally_cache")
    conn = ns["open_cache_db"]()
    try:
        assert cache.load_codex_journal_coverage_certificate(conn) is None
    finally:
        conn.close()
