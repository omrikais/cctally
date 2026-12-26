"""#973 T6: the production-shaped verification tooling is not vacuous.

Design record: ``docs/superpowers/specs/2026-12-19-973-codex-quota-history-recovery-design.md``
§8.3. The oracle (``tests/helpers/quota_recovery_oracle.py``) and the capture
helper (``tests/helpers/quota_recovery_capture.py``) import no product code;
this module builds a small real store with the product so the oracle has a
real route to compare, then proves:

- an unperturbed walk route and a clear-and-rebuild route both equal the
  oracle's expected state;
- each §8.3 perturbation control fails ``compare`` in its own class, with a
  difference the unperturbed route did not already have;
- a capture of a synthetic live directory is faithful, writes nothing live,
  and raises ``CaptureMoved`` when a witness changes mid-capture.

The imported ``_no_detached_drains`` fixture keeps every Codex worker
in-process.
"""
from __future__ import annotations

import importlib
import json
import pathlib
import shutil
import sqlite3
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from conftest import load_script, redirect_paths  # noqa: E402
from _codex_zstd_fixtures import token_records, write_rollout  # noqa: E402
from helpers import quota_recovery_capture as qc  # noqa: E402
from helpers import quota_recovery_oracle as qo  # noqa: E402
from test_codex_prune_drain import _no_detached_drains  # noqa: F401,E402

ROLLOUT_REL = ("sessions/2026/07/20/rollout-2026-07-20T10-00-00-"
               "0199aaaa-bbbb-7ccc-8ddd-eeeeffff6973.jsonl")
#: The drop seed's own rollout: a drift moves every later reading of its
#: file, so it must not move another seed's conflict onto a free key.
DRIFT_REL = ("sessions/2026/07/20/rollout-2026-07-20T11-00-00-"
             "0199aaaa-bbbb-7ccc-8ddd-eeeeffff7973.jsonl")
_LIMITS = {"limit_id": "codex", "limit_name": "codex"}
_RESET = 1785150000
#: (minute, used percent) of each quota line, after four preamble lines.
_READINGS = ((2, 14.0), (4, 20.0), (6, 25.0), (8, 30.0), (10, 35.0),
             (12, 40.0))
_FIRST_QUOTA_LINE = 4
#: A short preamble line, the one the drop seed removes: shorter than any
#: quota line, so every reading drifts to an offset inside the line before
#: it rather than onto another reading's key.
_FILLER = {"timestamp": "2026-07-20T10:01:30.000Z", "type": "event_msg",
           "payload": {"type": "agent_message", "message": "x"}}


def _quota_line(minute, used_percent):
    return {
        "timestamp": f"2026-07-20T10:{minute:02d}:00.000Z",
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {
            "last_token_usage": {
                "input_tokens": 60, "cached_input_tokens": 0,
                "output_tokens": 40, "reasoning_output_tokens": 0,
                "total_tokens": 100},
            "total_token_usage": {"total_tokens": 100},
            "rate_limits": dict(_LIMITS, primary={
                "used_percent": used_percent, "window_minutes": 10080,
                "resets_at": _RESET})}},
    }


def _line(n):
    return _FIRST_QUOTA_LINE + n


def _sync(ns):
    conn = ns["open_cache_db"]()
    try:
        return ns["sync_codex_cache"](conn)
    finally:
        conn.close()


def _backup(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    target = sqlite3.connect(str(dst))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _route(core, dst: pathlib.Path) -> dict:
    """A frozen copy of the store's two databases: one route's result."""
    paths = {"cache": dst / "cache.db", "stats": dst / "stats.db"}
    _backup(pathlib.Path(core.CACHE_DB_PATH), paths["cache"])
    _backup(pathlib.Path(core.DB_PATH), paths["stats"])
    return paths


@pytest.fixture
def arm_s(tmp_path, monkeypatch):
    """Arm M's first walk, then every arm-S seed kind, walked one generation
    at a time, then a stats rebuild. Yields the oracle's inputs."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    jr = importlib.import_module("_cctally_journal")
    core = importlib.import_module("_cctally_core")
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    ns["open_db"]().close()
    rollout = home / ROLLOUT_REL
    records = token_records(1, session_id="t6") + [_FILLER] + [
        _quota_line(minute, pct) for minute, pct in _READINGS]
    write_rollout(rollout, records)
    drift = home / DRIFT_REL
    write_rollout(drift, token_records(1, session_id="t6-drift") + [_FILLER] + [
        _quota_line(minute, pct) for minute, pct in ((14, 45.0), (16, 50.0))])

    raw_history = {str(rollout): [], str(drift): []}

    def walk():
        for path in (rollout, drift):
            raw_history[str(path)].extend(qo.raw_readings(path))
        _sync(ns)

    walk()
    journal_dir = pathlib.Path(core.JOURNAL_DIR)
    frozen = qo.journal_sizes(journal_dir)
    plan = [
        qc.Seed("chain", ROLLOUT_REL, _line(0), values=(13.0, 12.0, 14.0, 13.0)),
        qc.Seed("capture", ROLLOUT_REL, _line(1)),
        qc.Seed("cooccupy", ROLLOUT_REL, _line(2), source_line=_line(3)),
        qc.Seed("contradiction", ROLLOUT_REL, _line(4), source_line=_line(5),
                values=(34.0,)),
        qc.Seed("drop", DRIFT_REL, _line(1), drop_line=_FIRST_QUOTA_LINE - 1),
    ]
    report = qc.seed_arm_s(home, plan, walk=walk,
                           cache_db=core.CACHE_DB_PATH)
    for path in (rollout, drift):
        raw_history[str(path)].extend(qo.raw_readings(path))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    return {
        "ns": ns, "jr": jr, "core": core, "tmp": tmp_path, "report": report,
        "journal_dir": journal_dir, "frozen": frozen,
        "raw": raw_history,
    }


def _expected(arm, reference_paths):
    frozen = qo.read_journal(arm["journal_dir"], end_sizes=arm["frozen"])
    appends = qo.read_journal(arm["journal_dir"], start_sizes=arm["frozen"])
    return qo.expected_state(
        frozen, appends, arm["raw"],
        cache_local=qo.cache_local_occurrences(reference_paths["cache"]),
        reference=qo.actual_state(reference_paths))


def test_973_oracle_passes_the_walk_route_and_a_rebuild_route(arm_s):
    """Detects (accuracy): an oracle that cannot reproduce the product's
    placement from the journal alone, or a recovery route that ends in a
    different interpreted state than the walk. Every seed is read by the walk
    and lands its intended outcome; the walk route and a clear, stats rebuild
    and re-walk route both equal the oracle's expected state, which holds a
    five-generation chain and a conflict."""
    report = arm_s["report"]
    assert report.ok, [(o.seed.kind, o.detail) for o in report.failures()]
    walk_route = _route(arm_s["core"], arm_s["tmp"] / "route-walk")
    expected = _expected(arm_s, walk_route)
    chain = [oid for oid, kind in expected.occurrences.items()
             if kind[0] == "transition"]
    assert len(chain) >= 4 and expected.conflicts
    assert not expected.unexpected_appends
    found = qo.compare(walk_route, expected)
    assert not found, found.by_class

    cache = importlib.import_module("_cctally_cache")
    conn = arm_s["ns"]["open_cache_db"]()
    try:
        cache._clear_codex_derived_rows(conn)
        conn.commit()
    finally:
        conn.close()
    jr = arm_s["jr"]
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    _sync(arm_s["ns"])
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    rebuild_route = _route(arm_s["core"], arm_s["tmp"] / "route-rebuild")
    found = qo.compare(rebuild_route, expected)
    assert not found, found.by_class


def test_973_each_perturbation_fails_compare_in_its_own_class(arm_s):
    """Detects (accuracy of the acceptance gate itself): a comparison class
    that cannot see the defect it exists for, so a route that drops, doubles,
    misattributes, re-anchors, skips a transition or reorders a chain would
    pass §8.3. Each control, applied to a copy of a passing route, makes
    ``compare`` report its own class; a missing table is refused."""
    walk_route = _route(arm_s["core"], arm_s["tmp"] / "route-walk")
    expected = _expected(arm_s, walk_route)
    baseline = qo.compare(walk_route, expected)
    assert not baseline
    missed = {}
    for kind in qo.PERTURBATIONS:
        copy = arm_s["tmp"] / f"perturbed-{kind}"
        shutil.copytree(walk_route["cache"].parent, copy)
        paths = {"cache": copy / "cache.db", "stats": copy / "stats.db"}
        qo.perturb(paths["cache"], kind)
        found = qo.compare(paths, expected)
        if not qo.perturbation_detected(kind, found, baseline):
            missed[kind] = sorted(found.classes)
    assert not missed

    conn = sqlite3.connect(str(walk_route["cache"]))
    try:
        conn.execute("DROP TABLE codex_quota_reread_debt")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(qo.MissingTable):
        qo.compare(walk_route, expected)


def test_973_wrong_owner_control_is_not_masked_by_an_owner_difference(arm_s):
    """F7. Detects (accuracy of the acceptance gate itself): the
    `wrong_owner` control counting as detected only because the route
    already differed from the oracle in `owners`, so a route with an owner
    defect passed the control whatever the control did. Here the route's
    owner already differs at the very row the control perturbs: an
    unperturbed copy is not a detection, and the control still is."""
    walk_route = _route(arm_s["core"], arm_s["tmp"] / "route-walk")
    expected = _expected(arm_s, walk_route)
    skewed = arm_s["tmp"] / "route-skewed"
    shutil.copytree(walk_route["cache"].parent, skewed)
    conn = sqlite3.connect(str(skewed / "cache.db"))
    try:
        conn.execute(
            "UPDATE quota_window_snapshots SET account_key = 'route-owner' "
            "WHERE id = (SELECT MIN(id) FROM quota_window_snapshots "
            "WHERE source = 'codex')")
        conn.commit()
    finally:
        conn.close()
    baseline = qo.compare(
        {"cache": skewed / "cache.db", "stats": skewed / "stats.db"},
        expected)
    assert "owners" in baseline.classes, "non-vacuity: the masking state"
    assert not qo.perturbation_detected("wrong_owner", baseline, baseline)
    copy = arm_s["tmp"] / "route-skewed-perturbed"
    shutil.copytree(skewed, copy)
    paths = {"cache": copy / "cache.db", "stats": copy / "stats.db"}
    qo.perturb(paths["cache"], "wrong_owner")
    assert qo.perturbation_detected(
        "wrong_owner", qo.compare(paths, expected), baseline)


def _live_dir(tmp_path):
    """A synthetic live data dir and Codex home: two journal segments (one
    with a torn tail), a WAL cache with a physical sequence, a stats db, and
    two rollouts."""
    data, home = tmp_path / "live-data", tmp_path / "live-codex"
    (data / "journal").mkdir(parents=True)
    (data / "journal" / "bootstrap-0001.jsonl").write_bytes(
        b'{"t":"op","id":"b1"}\n')
    (data / "journal" / "observations-2026-07.jsonl").write_bytes(
        b'{"t":"obs","id":"o1"}\n{"t":"obs","id":"o2"}\n{"t":"ob')
    cache = sqlite3.connect(str(data / "cache.db"))
    cache.execute("PRAGMA journal_mode=WAL")
    cache.execute("PRAGMA user_version=62")
    cache.execute("CREATE TABLE cache_meta(key TEXT PRIMARY KEY, value)")
    cache.execute("INSERT INTO cache_meta VALUES "
                  "('codex_physical_mutation_seq', '7')")
    cache.commit()
    stats = sqlite3.connect(str(data / "stats.db"))
    stats.execute("CREATE TABLE t(x)")
    stats.execute("INSERT INTO t VALUES (1)")
    stats.commit()
    stats.close()
    for rel in ("sessions/2026/07/20/rollout-a.jsonl",
                "archived_sessions/rollout-b.jsonl"):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_bytes(b'{"type":"session_meta"}\n')
    (home / "auth.json").write_text("{}")
    return data, home, cache


def _append(path: pathlib.Path, line: bytes) -> None:
    with open(path, "ab") as handle:
        handle.write(line)


def _tree(root: pathlib.Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()
            and not p.name.endswith(("-shm", "-wal"))}


def test_973_capture_is_faithful_and_refuses_a_moved_witness(tmp_path):
    """Detects (machine safety, accuracy): a capture that writes into the
    live directory (a lock file, a journal byte), copies a torn journal line
    or an uncommitted database, or returns a copy whose witnesses moved while
    it was taken. A witness changed mid-capture raises ``CaptureMoved``."""
    data, home, cache = _live_dir(tmp_path)
    try:
        before = (_tree(data), _tree(home))
        manifest = qc.capture(data, home, tmp_path / "capture-1")
        assert (_tree(data), _tree(home)) == before
        assert not list(data.glob("**/*.lock"))
        seg = manifest.data_dir / "journal" / "observations-2026-07.jsonl"
        assert seg.read_bytes() == (
            b'{"t":"obs","id":"o1"}\n{"t":"obs","id":"o2"}\n')
        assert manifest.segments["observations-2026-07.jsonl"] == len(
            b'{"t":"obs","id":"o1"}\n{"t":"obs","id":"o2"}\n{"t":"ob')
        copied = sqlite3.connect(str(manifest.data_dir / "cache.db"))
        try:
            assert copied.execute(
                "SELECT value FROM cache_meta").fetchone() == ("7",)
        finally:
            copied.close()
        assert manifest.databases["cache.db"][1:] == (62, 7)
        assert sorted(manifest.rollouts) == [
            "archived_sessions/rollout-b.jsonl",
            "sessions/2026/07/20/rollout-a.jsonl"]
        assert (manifest.codex_home / "auth.json").is_file()

        for name, move in (
            ("database", lambda: (cache.execute(
                "UPDATE cache_meta SET value = '8'"), cache.commit())),
            ("journal", lambda: _append(
                data / "journal" / "bootstrap-0001.jsonl",
                b'{"t":"op","id":"b2"}\n')),
            ("rollout", lambda: (home / "sessions/2026/07/20/rollout-a.jsonl"
                                 ).write_bytes(b'{"type":"x"}\n')),
        ):
            with pytest.raises(qc.CaptureMoved):
                qc.capture(data, home, tmp_path / f"capture-{name}",
                           between=move)
    finally:
        cache.close()


def test_973_sandbox_profile_denies_both_live_paths(tmp_path):
    """Detects (machine safety): a replay route reaching the live Codex home
    or data directory. The profile denies reads and writes under both, by
    the given and the resolved spelling, and allows everything else."""
    live = tmp_path / "live"
    (live / "data").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(live / "data")
    profile = qc.sandbox_profile([link, live / "codex"])
    assert profile.startswith("(version 1)\n(allow default)\n")
    assert "(deny file-read* file-write*" in profile
    for spelling in (str(link), str((live / "data").resolve()),
                     str(live / "codex")):
        assert f'(subpath {json.dumps(spelling)})' in profile
    with pytest.raises(ValueError):
        qc.sandbox_profile([])


_KEY_A = "a" * 32
_KEY_B = "b" * 32


def _journal_quota(jl, *, path, offset, used, captured, account=None,
                   at="2026-07-20T12:00:00Z"):
    return jl.make_obs(
        at=at, src="codex-quota", provider="codex", account=account,
        payload={
            "kind": "quota_window_snapshot", "source": "codex",
            "source_root_key": "root-a", "source_path": path,
            "line_offset": offset, "captured_at_utc": captured,
            "observed_slot": "primary", "logical_limit_key": "limit-primary",
            "limit_id": "native-primary", "limit_name": "Primary",
            "window_minutes": 300, "used_percent": used,
            "resets_at_utc": "2026-07-20T15:00:00+00:00", "plan_type": "pro",
            "individual_limit_json": None, "reached_type": None,
            "observed_model": "gpt-5.3-codex"})


def test_973_oracle_keys_reused_bootstrap_ids_and_reads_product_decisions(
    tmp_path, monkeypatch,
):
    """E1, E2. Detects (accuracy of the acceptance gate): an oracle whose
    occurrence maps are keyed by record id alone, so a bootstrap id a later
    cutover pass reused for another reading (across domains and within one)
    overwrites the earlier reading and reports false placement, chain and
    retained differences; and a decisions reader that names a column the
    product schema lacks (`codex_session_files.file_identity`), so it raised
    on every product-built store. The store is built by product code: a
    journal with reused bootstrap ids and two accounts' range decisions,
    recovered by a stats rebuild."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    jr = importlib.import_module("_cctally_journal")
    jl = importlib.import_module("_lib_journal")
    core = importlib.import_module("_cctally_core")
    cache = importlib.import_module("_cctally_cache")
    file_key = importlib.import_module("_lib_source_identity").codex_file_key
    ns["open_db"]().close()
    ns["open_cache_db"]().close()
    one, two = tmp_path / "rollout-one.jsonl", tmp_path / "rollout-two.jsonl"
    for rollout in (one, two):
        rollout.write_text("{}\n")
    reused = jl.bootstrap_id("quota_window_snapshots", 7)
    for path, offset, used, minute in ((one, 100, 21.0, 1), (two, 100, 34.0, 2),
                                       (one, 300, 46.0, 3)):
        record = _journal_quota(
            jl, path=str(path), offset=offset, used=used,
            captured=f"2026-07-20T10:{minute:02d}:00+00:00")
        record["id"] = reused
        jr.append_record(record)
    jr.append_record(_journal_quota(
        jl, path=str(one), offset=400, used=50.0,
        captured="2026-07-20T10:04:00+00:00", account=_KEY_B))
    for rollout, from_offset, key in ((one, 250, _KEY_A), (two, 0, _KEY_B)):
        jr.append_record(jl.make_codex_file_account(
            at="2026-07-20T12:00:01Z", root_scope="root-a",
            file_identity=file_key(
                "root-a", str(cache._canonical_codex_path(rollout))),
            incarnation=1, from_offset=from_offset, account_key=key))
    jr.rebuild_stats_index(context=jr.RebuildContext(trigger="test-fixture"))
    route = {"cache": pathlib.Path(core.CACHE_DB_PATH),
             "stats": pathlib.Path(core.DB_PATH)}
    journal = qo.read_journal(pathlib.Path(core.JOURNAL_DIR))

    stamps_only = qo.expected_state(journal, [], None)
    assert sum(stamps_only.counted.values()) == 4
    found = qo.compare(route, stamps_only)
    assert not set(found.classes) & {
        "counted", "occurrences", "placements", "chains", "retained"}, (
        found.by_class)

    decided = qo.expected_state(journal, [], None,
                                decisions=qo.decisions_from_cache(
                                    route["cache"]))
    assert sorted(decided.owners.values(), key=repr) == sorted(
        [None, _KEY_A, _KEY_A, _KEY_B], key=repr)
    found = qo.compare(route, decided)
    assert not found, found.by_class
