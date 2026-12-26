"""#968 spec 5.2: one logical identity per rollout, whatever its container."""
from __future__ import annotations

import os
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402
from _codex_zstd_fixtures import (  # noqa: E402
    compress_in_place, token_records, write_rollout)

from test_codex_prune_drain import _no_detached_drains  # noqa: F401,E402

import _lib_codex_rollout_container as rc  # noqa: E402

UUID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"
NAME = f"rollout-2026-07-20T10-00-00-{UUID}.jsonl"
ARCH_NAME = f"rollout-2026-07-20T11-30-00-{UUID[:-1]}9.jsonl"


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex-provider"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    return ns, provider, day


def _cc():
    """The cache module: these helpers are not re-exported on `cctally`, and
    `ns[...]` is a dict lookup that no module `__getattr__` reaches."""
    return sys.modules["_cctally_cache"]


def _entries(ns, path):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM codex_session_entries WHERE source_path=?",
            (str(path),)).fetchone()[0]
    finally:
        conn.close()


def test_compressed_only_rollout_is_discovered_under_its_logical_path(env):
    ns, _provider, day = env
    plain = day / NAME
    write_rollout(plain, token_records(3, session_id="s1"))
    compress_in_place(plain)
    found = _cc()._discover_codex_files_with_roots()
    # 92e06df85 globs only **/*.jsonl, so a compressed-only rollout is invisible.
    assert [str(d.source_path) for d in found] == [str(plain)]
    assert getattr(found[0], "container_kind", None) == rc.ZSTD


def test_identity_is_unchanged_by_compression(env):
    ns, _provider, day = env
    plain = day / NAME
    write_rollout(plain, token_records(3, session_id="s1"))
    before = [_cc().codex_file_identity(d)
              for d in _cc()._discover_codex_files_with_roots()]
    compress_in_place(plain)
    after = [_cc().codex_file_identity(d)
             for d in _cc()._discover_codex_files_with_roots()]
    assert len(before) == 1 and after == before


def test_both_forms_yield_one_entry_and_plain_wins(env):
    ns, _provider, day = env
    plain = day / NAME
    write_rollout(plain, token_records(3, session_id="s1"))
    twin = plain.with_name(plain.name + ".zst")
    twin.write_bytes(b"\x28\xb5\x2f\xfdnot-a-real-frame")
    found = _cc()._discover_codex_files_with_roots()
    assert [str(d.source_path) for d in found] == [str(plain)]
    assert getattr(found[0], "container_kind", "plain") == rc.PLAIN


def test_targeted_qualification_takes_either_spelling_and_refuses_escapes(
        env, tmp_path):
    ns, _provider, day = env
    plain = day / NAME
    write_rollout(plain, token_records(2, session_id="s1"))
    zst = compress_in_place(plain)
    outside = tmp_path / "elsewhere" / ("rollout-x-" + UUID + ".jsonl")
    write_rollout(outside, token_records(2, session_id="s2"))
    escaped = day / ("rollout-2026-07-20T11-00-00-" + UUID + ".jsonl.zst")
    os.symlink(compress_in_place(outside), escaped)
    qualified = _cc()._qualify_codex_targets({str(zst), str(escaped)})
    # 92e06df85 drops every non-`.jsonl` suffix, so the compressed target is lost.
    assert [str(d.source_path) for d in qualified] == [str(plain)]
    # #970 spec 5.8: an archive spelling is normalized to its dated logical
    # path; an archived link escaping the sessions/archive union is refused.
    archive = _provider / "archived_sessions"
    archived = archive / ARCH_NAME
    write_rollout(archived, token_records(2, session_id="s3"))
    archived_zst = compress_in_place(archived)
    escaping = archive / ("rollout-2026-07-20T12-00-00-" + UUID + ".jsonl.zst")
    escaping.symlink_to(outside.with_name(outside.name + ".zst"))
    qualified = _cc()._qualify_codex_targets({str(archived_zst), str(escaping)})
    assert [str(d.source_path) for d in qualified] == [str(day / ARCH_NAME)]
    assert qualified[0].container_location == rc.ARCHIVE


def test_filename_facts_are_identical_for_both_spellings(env):
    ns, provider, day = env
    import _lib_jsonl
    import _lib_aggregators
    zname = day / (NAME + ".zst")
    match = _lib_jsonl._CODEX_FILENAME_UUID_RE.search(zname.name)
    assert match is not None and match.group(1) == UUID
    roots = [provider / "sessions"]
    assert (_lib_aggregators._session_path_parts_for_roots(roots, str(zname))
            == _lib_aggregators._session_path_parts_for_roots(
                roots, str(day / NAME)))


def test_recognition_reads_compressed_records_and_no_decoder_is_no_evidence(
        env, monkeypatch):
    ns, _provider, day = env
    plain = day / NAME
    write_rollout(plain, token_records(2, session_id="s1"))
    zst = compress_in_place(plain)
    # 92e06df85 parses the raw zstd frame as JSON and never recognizes it.
    assert _cc()._codex_file_is_recognizable(zst) is True
    monkeypatch.setattr(rc, "resolve_zstd_backend", lambda: rc.UNAVAILABLE)
    assert _cc()._codex_file_is_recognizable(zst) is False


def test_compressed_only_history_is_retained_by_a_full_walk(env):
    """I2: a rollout Codex compressed keeps every cached row."""
    ns, _provider, day = env
    plain = day / NAME
    write_rollout(plain, token_records(4, session_id="s1"))
    keeper = day / ("rollout-2026-07-20T12-00-00-" + UUID[:-1] + "2.jsonl")
    write_rollout(keeper, token_records(1, session_id="s2"))
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    assert _entries(ns, plain) == 4
    compress_in_place(plain)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    # 92e06df85 no longer discovers the rollout and the ordinary prune deletes
    # its four rows. The plain keeper makes the prune scope eligible: it is the
    # newest file in discovery order, so the tail-first recognition probe
    # (`_codex_prune_scope`) reads it first.
    assert _entries(ns, plain) == 4


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("discovery", ["files", "fallback"])
def test_full_discovery_accepts_outside_file_links_and_ignores_archives(
        env, tmp_path, compressed, discovery):
    ns, provider, day = env
    outside = tmp_path / "outside.jsonl"
    write_rollout(outside, token_records(1, session_id="outside"))
    target = compress_in_place(outside) if compressed else outside
    walked = day / NAME
    link = walked.with_name(NAME + ".zst") if compressed else walked
    link.symlink_to(target)
    # Both walked aliases resolve to the same target; retain the first spelling.
    (day / ("z-alias.jsonl.zst" if compressed else "z-alias.jsonl")).symlink_to(target)
    archived = provider / "archived_sessions" / NAME
    write_rollout(archived, token_records(1, session_id="archive"))
    # #970 (SR-09): the same-basename archive stays suppressed (sessions wins),
    # while a distinct archived rollout is now included under its dated path.
    distinct = provider / "archived_sessions" / ARCH_NAME
    write_rollout(distinct, token_records(1, session_id="archive-distinct"))
    if discovery == "files":
        found = _cc()._discover_codex_files_with_roots()
        assert [f.source_path for f in found] == [walked, day / ARCH_NAME]
        assert found[1].container_path == distinct
        assert found[1].physical_path == day.resolve() / ARCH_NAME
        assert found[0].physical_path == outside.resolve()
        assert found[0].container_path == link
        assert found[0].container_kind == (rc.ZSTD if compressed else rc.PLAIN)
        from _lib_source_identity import codex_file_key
        assert _cc().codex_file_identity(found[0]) == codex_file_key(
            found[0].source_root_key, str(outside.resolve()))
    else:
        assert list(_cc()._iter_codex_jsonl_paths([provider / "sessions"])) == [walked]
        # #970 spec 5.9: the direct fallback sees the archive through the
        # provider locations, under the same dated identity.
        assert list(_cc()._iter_codex_jsonl_paths(
            _cc()._codex_home_locations())) == [walked, day / ARCH_NAME]
    assert _cc()._qualify_codex_targets({str(link)}) == []


@pytest.mark.parametrize("discovery", ["files", "fallback"])
def test_full_discovery_keeps_identity_fallback_but_targeted_refuses_escape(
        env, tmp_path, monkeypatch, discovery):
    ns, provider, day = env
    outside = tmp_path / "outside.jsonl"
    write_rollout(outside, token_records(1, session_id="outside"))
    walked = day / NAME
    walked.symlink_to(outside)

    def fail_resolve(self, *args, **kwargs):
        raise OSError("synthetic identity resolver failure")

    monkeypatch.setattr(pathlib.Path, "resolve", fail_resolve)
    if discovery == "files":
        found = _cc()._discover_codex_files_with_roots()
        assert [f.source_path for f in found] == [walked]
        assert found[0].physical_path == walked.absolute()
    else:
        assert list(_cc()._iter_codex_jsonl_paths([provider / "sessions"])) == [walked]
    assert _cc()._qualify_codex_targets({str(walked)}) == []


def test_archive_discovery_is_flat_and_skips_unmapped(env):
    """#970 G4: the archive directory is globbed flat; a nested file is never
    a rollout, and an unmappable name never mints an archive-path identity
    (which would count it under a wrong key) but is counted so the census
    can report partial coverage."""
    ns, provider, day = env
    archive = provider / "archived_sessions"
    write_rollout(archive / ARCH_NAME, token_records(1, session_id="flat"))
    write_rollout(archive / "nested" / NAME, token_records(1, session_id="nested"))
    write_rollout(archive / "not-a-rollout.jsonl", token_records(1, session_id="bad"))
    skipped = {}
    found = _cc()._discover_codex_files_with_roots(skipped=skipped)
    assert [f.source_path for f in found] == [day / ARCH_NAME]
    assert skipped == {"archive-unmapped": 1}


def test_direct_directory_root_gets_no_archive(tmp_path, monkeypatch):
    """#970 G1/A7: a configured directory with neither `sessions/` nor
    `archived_sessions/` keeps today's direct walk and identities, so a direct
    configuration is never re-keyed by archive support."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    logs = tmp_path / "logs"
    write_rollout(logs / NAME, token_records(1, session_id="direct"))
    monkeypatch.setenv("CODEX_HOME", str(logs))
    roots = _cc()._codex_provider_roots()
    assert [(r.walk_root, r.archive_root) for r in roots] == [(logs, None)]
    found = _cc()._discover_codex_files_with_roots()
    assert [f.source_path for f in found] == [logs / NAME]
    assert found[0].physical_path == (logs / NAME).resolve()


def test_cache_module_has_no_unwrapped_selection():
    """#970 review focus: every cache-side container selection must pass
    through the root-aware wrapper. A direct leaf call misses the archive
    location, so an archived rollout would be omitted from ingestion or read
    as absent and its history deleted. Static check of that safety seam."""
    import ast
    source = (REPO_ROOT / "bin" / "_cctally_cache.py").read_text()
    allowed = {"_select_codex_container", "_probe_codex_containers"}
    # #1216 §5.5: a selection is built only by the selector or by the pass
    # helper, which reproduces the selector's own observations; a
    # hand-built `SelectedContainer` or `ContainerFingerprint` elsewhere
    # would be a selection that skips the archive leg. The one other
    # fingerprint is the stored cursor's generation token, never a selection.
    builders = {"SelectedContainer", "ContainerFingerprint"}
    built_by = {"_CodexSelectionPass", "_codex_cursor_generation"}
    offenders, built = [], []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.ClassDef)):
                visit(child, child.name if owner is None else owner)
                continue
            if (isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and isinstance(child.func.value, ast.Name)
                    and child.func.value.id == "_rc"):
                if (child.func.attr in {"select_container", "probe_containers"}
                        and owner not in allowed):
                    offenders.append((owner, child.lineno))
                if child.func.attr in builders:
                    built.append((owner, child.func.attr))
                    if owner not in built_by:
                        offenders.append((owner, child.lineno))
            visit(child, owner)

    visit(ast.parse(source), None)
    assert offenders == []
    # Non-vacuity: the helper builds both, so the pin watches a live seam.
    assert {("_CodexSelectionPass", name) for name in builders} <= set(built)


# ── #862 Task B: one enumeration per directory, paced inside ────────────────

def _glob_reference(top, *, recursive):
    """The enumeration as it was before #862 Task B, kept as the oracle: one
    ``Path.glob`` per container spelling (6a7f852cb `_codex_root_logicals`)."""
    patterns = (("**/*.jsonl", "**/*.jsonl.zst") if recursive
                else ("*.jsonl", "*.jsonl.zst"))
    return [c for p in patterns for c in pathlib.Path(top).glob(p)]


def _pacer():
    return _cc()._lib_cpu_pacer


#: The current `os.scandir` audit observer (audit hooks cannot be removed, so
#: one process-wide hook forwards to it only while a test sets it).
_SCANDIR_AUDIT = [None]
sys.addaudithook(
    lambda event, args: _SCANDIR_AUDIT[0] and _SCANDIR_AUDIT[0](event, args))


def test_one_discovery_reads_each_directory_once(env):
    """Detects: a full walk that lists every Codex dated directory and the
    flat archive once per container spelling (two globs each), which doubled
    the enumeration inside the dashboard's 120 s certificate walk at full
    size (#862 Task B, Codex Q1)."""
    import collections
    _ns, provider, day = env
    plain = day / NAME
    write_rollout(plain, token_records(2, session_id="s1"))
    plain.with_name(plain.name + ".zst").write_bytes(b"\x28\xb5\x2f\xfdx")
    other = (provider / "sessions" / "2026" / "07" / "21"
             / f"rollout-2026-07-21T10-00-00-{UUID[:-1]}2.jsonl")
    write_rollout(other, token_records(1, session_id="s2"))
    compress_in_place(other)
    write_rollout(provider / "archived_sessions" / ARCH_NAME,
                  token_records(1, session_id="s3"))
    reads = collections.Counter()
    boundary = provider.resolve()

    def counting(event, args):
        # The audit event sees every `os.scandir`, including one a stdlib
        # glob bound at import (3.13's `_StringGlobber`).
        if event != "os.scandir" or not args:
            return
        path = args[0]
        if isinstance(path, (str, bytes, os.PathLike)):
            resolved = pathlib.Path(os.path.realpath(os.fsdecode(path)))
            if resolved == boundary or boundary in resolved.parents:
                reads[str(resolved)] += 1

    _SCANDIR_AUDIT[0] = counting
    try:
        found = _cc()._discover_codex_files_with_roots()
    finally:
        _SCANDIR_AUDIT[0] = None
    assert len(found) == 3
    assert reads and set(reads.values()) == {1}, dict(reads)


@pytest.mark.parametrize("layout", ["dated-tree", "flat-archive"])
def test_long_enumerations_reach_a_pacer_checkpoint(env, monkeypatch, layout):
    """Detects: a discovery whose directory listing runs to its end before
    its first CPU-pacer checkpoint. Both globs and the sort preceded the
    first per-rollout checkpoint, so a large tree or a large flat archive
    was one unpaceable burst inside the 120 s walk (#862 Task B, Codex Q1)."""
    _ns, provider, day = env
    if layout == "dated-tree":
        for index in range(140):
            (provider / "sessions" / "2025" / f"{index // 28 + 1:02d}"
             / f"{index % 28 + 1:02d}").mkdir(parents=True, exist_ok=True)
    else:
        archive = provider / "archived_sessions"
        archive.mkdir()
        for index in range(1200):
            (archive / f"not-a-rollout-{index}.jsonl").write_bytes(b"")
    (day / NAME).write_bytes(b"")
    events = []
    cache_mod = _cc()
    # #1216 §5.5: every logical's selection runs through the pass helper (a
    # dated plain file never reaches `_select_codex_container`).
    real_select = cache_mod._CodexSelectionPass.select_identify

    def select(*args, **kwargs):
        events.append("select")
        return real_select(*args, **kwargs)

    def checkpoint():
        events.append("checkpoint")
        return 0.0

    with monkeypatch.context() as m:
        m.setattr(cache_mod._CodexSelectionPass, "select_identify", select)
        m.setattr(_pacer(), "auto_pace", checkpoint)
        found = cache_mod._discover_codex_files_with_roots()
    assert [f.source_path for f in found] == [day / NAME]
    assert "select" in events
    first = events.index("select")
    assert "checkpoint" in events[:first], events[:8]


def _oracle_estate(provider, day, tmp_path):
    """Every discovery shape the enumeration must reproduce exactly."""
    sessions = provider / "sessions"
    both = day / NAME                                      # plain + twin
    write_rollout(both, token_records(2, session_id="both"))
    both.with_name(both.name + ".zst").write_bytes(b"\x28\xb5\x2f\xfdx")
    zonly = day / f"rollout-2026-07-20T10-05-00-{UUID[:-1]}5.jsonl"
    write_rollout(zonly, token_records(1, session_id="zonly"))
    compress_in_place(zonly)                               # compressed only
    outside = tmp_path / "outside" / "o.jsonl"
    write_rollout(outside, token_records(1, session_id="outside"))
    (day / "file-link.jsonl").symlink_to(outside)          # file symlink
    linked = tmp_path / "linked-dir"
    write_rollout(linked / "behind-link.jsonl", token_records(1, session_id="l"))
    (sessions / "2026" / "dir-link").symlink_to(linked)    # never descended
    write_rollout(day / ".hidden.jsonl", token_records(1, session_id="h"))
    (day / "UPPER.JSONL").write_bytes(b"{}\n")              # not a match
    (day / ".jsonl").write_bytes(b"")                       # empty prefix
    write_rollout(day / "dir.jsonl" / "inner.jsonl",       # dir named *.jsonl
                  token_records(1, session_id="inner"))
    (day / "broken.jsonl").symlink_to(tmp_path / "missing.jsonl")
    locked = sessions / "2026" / "08" / "01"
    write_rollout(locked / "rollout-2026-08-01T10-00-00-" f"{UUID}.jsonl",
                  token_records(1, session_id="locked"))
    archive = provider / "archived_sessions"
    write_rollout(archive / ARCH_NAME, token_records(1, session_id="arch"))
    zarch = archive / f"rollout-2026-07-20T12-30-00-{UUID[:-1]}7.jsonl"
    write_rollout(zarch, token_records(1, session_id="zarch"))
    compress_in_place(zarch)
    write_rollout(archive / NAME, token_records(1, session_id="shadowed"))
    write_rollout(archive / "nested" / NAME, token_records(1, session_id="n"))
    for index in range(1100):                              # crosses checkpoints
        (archive / f"junk-{index}.jsonl").write_bytes(b"")
    (archive / "junk.jsonl.zst").write_bytes(b"")
    (archive / "dirent.jsonl").mkdir()
    return locked


def test_a_listing_that_fails_midway_skips_its_directory_like_glob(
        env, tmp_path, monkeypatch):
    """Detects (#862 F11): an ``OSError`` raised while a directory's listing
    is read (an I/O error or a directory removed under the walk) escaping
    discovery and failing the whole walk, where the glob enumeration skips
    that directory whole: nothing it listed, and nothing under it."""
    import errno
    top = tmp_path / "tree"
    flaky = top / "flaky"
    for path in (top / "a.jsonl", flaky / "b.jsonl",
                 flaky / "deeper" / "c.jsonl", top / "other" / "d.jsonl.zst"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    real = os.scandir

    class Failing:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self._inner.close()

        def close(self):
            self._inner.close()

        def __iter__(self):
            yield from self._inner
            raise OSError(errno.EIO, "injected listing failure")

    def scandir(path="."):
        listing = real(path)
        return Failing(listing) if os.fspath(path) == str(flaky) else listing

    monkeypatch.setattr(os, "scandir", scandir)
    found = _cc()._codex_tree_containers(top, recursive=True)
    assert sorted(found) == [top / "a.jsonl", top / "other" / "d.jsonl.zst"]


@pytest.mark.parametrize("roots", ["one", "nested-second", "nested-first"])
def test_discovery_equals_the_glob_enumeration(env, tmp_path, monkeypatch,
                                               roots):
    """Detects: an enumeration that is cheaper but not the same, so a full
    walk would lose, add, re-own or re-select a rollout, or change the
    archive's unmapped count: every field of every discovered rollout, the
    skip counts, the direct fallback and each tree's raw listing must equal
    the glob enumeration's, across dated, compressed, archived, symlinked,
    hidden, unreadable and overlapping-root shapes (#862 Task B)."""
    _ns, provider, day = env
    locked = _oracle_estate(provider, day, tmp_path)
    nested = provider / "sessions" / "2026"
    if roots == "nested-second":
        monkeypatch.setenv("CODEX_HOME", f"{provider},{nested}")
    elif roots == "nested-first":
        monkeypatch.setenv("CODEX_HOME", f"{nested},{provider}")
    cache_mod = _cc()
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("the runner can read a mode-000 directory")

        def observe():
            skipped = {}
            found = cache_mod._discover_codex_files_with_roots(skipped=skipped)
            direct = list(cache_mod._iter_codex_jsonl_paths(
                cache_mod._codex_home_locations()))
            listings = {
                (str(top), recursive): sorted(
                    map(str, cache_mod._codex_tree_containers(
                        top, recursive=recursive)))
                for root in cache_mod._codex_provider_roots()
                for top, recursive in ((root.walk_root, True),
                                       (root.archive_root, False))
                if top is not None
            }
            return found, skipped, direct, listings

        candidate = observe()
        with monkeypatch.context() as m:
            m.setattr(cache_mod, "_codex_tree_containers", _glob_reference)
            reference = observe()
    finally:
        locked.chmod(0o700)
    assert candidate == reference
    found, skipped, _direct, listings = candidate
    assert skipped == {"archive-unmapped": 1102}
    assert len(found) >= 6 and listings


# ── #1216 §5.5: discovery selects without the objects, call for call ───────

def _replaced_discovery(cache, *, skipped=None, report=None):
    """`_discover_codex_files_with_roots` as it was before #1216 (2df73a473),
    kept as the oracle: one `_select_codex_container` and one
    `_codex_identity_path` per logical, in logical order."""
    discovered, seen, memo = [], set(), {}
    pacer = cache._lib_cpu_pacer
    with pacer.bounded(pacer.LOCKED_PAUSE_BUDGET_SECONDS):
        for root in cache._codex_provider_roots():
            logicals = cache._codex_root_logicals(root, skipped=skipped,
                                                  report=report)
            for index, logical in enumerate(
                    sorted(logicals, key=lambda path: str(path)), 1):
                if index % cache._DISCOVERY_PACE_DIRECTORIES == 0:
                    pacer.auto_pace()
                selected = cache._select_codex_container(logical, [root])
                if selected is None:
                    continue
                physical_path = cache._codex_identity_path(
                    selected, root, memo=memo)
                if physical_path in seen:
                    continue
                seen.add(physical_path)
                discovered.append(cache.CodexDiscoveredFile(
                    source_path=logical,
                    physical_path=physical_path,
                    provider_root=root.provider_root,
                    walk_root=root.walk_root,
                    source_root_key=root.source_root_key,
                    container_kind=selected.kind,
                    container_path=selected.path,
                    container_fingerprint=selected.fingerprint,
                    container_location=selected.location,
                ))
    return discovered


@pytest.fixture
def selection_estate(tmp_path, monkeypatch, request):
    from _codex_zstd_fixtures import SelectionEstate
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    estate = SelectionEstate(tmp_path / "estate", request.param)
    try:
        if estate.locked is not None and os.access(estate.locked, os.R_OK):
            pytest.skip("the runner can read a mode-000 directory")
        monkeypatch.setenv("CODEX_HOME", estate.codex_home)
        yield estate
    finally:
        estate.restore()


from _codex_zstd_fixtures import SELECTION_CASES  # noqa: E402


@pytest.mark.parametrize("selection_estate", SELECTION_CASES, indirect=True)
def test_discovery_equals_the_replaced_selection_loop(selection_estate,
                                                      monkeypatch):
    """Detects (#1216 §5.5): an ingest discovery that skips, re-identifies
    or mis-fingerprints a rollout, which re-reads or loses history. In every
    estate (each census shape, a FIFO and a directory at a rollout's name,
    and each deterministic interleaving with its injection reset per arm),
    the descriptors (types, values, order), the archive-unmapped count, the
    walk report, the work-counter deltas and the recorded system calls with
    their pacer checkpoints must equal the replaced loop's. The shared
    selection helper must actually run, and targeted qualification, which
    stays independent, must agree with every descriptor it admits."""
    from _lib_source_predicate import WalkReport
    estate = selection_estate
    cache = _cc()
    work = sys.modules["_lib_work_counters"]
    selections = []

    def observe_helper(m, calls):
        real = cache._CodexSelectionPass.select_identify

        def select_identify(self, *args, **kwargs):
            result = real(self, *args, **kwargs)
            selections.append(result)
            return result

        m.setattr(cache._CodexSelectionPass, "select_identify",
                  select_identify)

    def arm(run, on_call=None):
        skipped, report = {}, WalkReport()
        value, calls, delta, fired = estate.observe(
            monkeypatch, lambda: run(skipped=skipped, report=report),
            pacer=_pacer(), counters=work, on_call=on_call)
        return ((value, [type(item) for item in value], skipped, report,
                 dict(report.aliases)), calls, delta, fired)

    reference = arm(lambda **kw: _replaced_discovery(cache, **kw))
    candidate = arm(cache._discover_codex_files_with_roots, observe_helper)
    assert candidate[0] == reference[0]
    assert candidate[1] == reference[1]
    assert candidate[2] == reference[2]
    assert candidate[3] == reference[3] and all(reference[3])
    assert selections, "the selection helper never ran"
    assert reference[2].get(work.SOURCE_STATS, {}).get("codex", 0) > 0
    found = reference[0][0]
    if estate.case == "plain-only":
        assert ("pace",) in reference[1]
    if not estate.faults:
        qualified = cache._qualify_codex_targets(
            {str(item.source_path) for item in found})
        assert all(item in found for item in qualified)
        if estate.case in ("plain-only", "zst-only", "both-spellings",
                           "archive-shadowing", "archived-with-dated-dir"):
            assert qualified
