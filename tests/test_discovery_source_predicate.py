"""#789/#863 Task B T1: the shared, role-aware source predicate and walk."""
from __future__ import annotations

import os
import pathlib
import sys
import threading
import types

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402


def _uuid(n: int) -> str:
    return f"0199aaaa-bbbb-7ccc-8ddd-{n:012d}"


def _rollout(day: int, hour: int, n: int, suffix: str = ".jsonl") -> str:
    return f"rollout-2026-07-{day:02d}T{hour:02d}-00-00-{_uuid(n)}{suffix}"


def _write(path: pathlib.Path, text: str = '{"type":"x"}\n') -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _build_estate(root: pathlib.Path) -> dict:
    """Every source spelling the walks know, plus the hard cases: hidden and
    directory-shaped names, resolving, dangling and directory symlinks, an
    unreadable directory and a nested-mount stand-in."""
    outside = root / "outside"
    _write(outside / "target.jsonl")
    _write(outside / "tree" / "t.jsonl")
    _write(outside / "codex-target.jsonl")
    _write(outside / "arch-target.jsonl")

    projects = root / "claude" / "projects"
    _write(projects / "p-a" / "s1.jsonl")
    _write(projects / "p-a" / "notes.txt")
    _write(projects / "p-a" / "sub" / "agent-1.jsonl")
    _write(projects / "p-a" / ".hidden.jsonl")
    _write(projects / "p-b" / "s2.jsonl")
    _write(projects / "p-b" / "dir.jsonl" / "inner.jsonl")
    os.symlink(outside / "target.jsonl", projects / "p-b" / "link-ok.jsonl")
    os.symlink(outside / "missing.jsonl",
               projects / "p-b" / "link-dangling.jsonl")
    os.symlink(outside / "tree", projects / "p-b" / "link-dir")
    os.symlink(outside / "tree", projects / "p-b" / "link-dir.jsonl")
    _write(projects / "locked" / "secret.jsonl")
    _write(projects / "mnt" / "m.jsonl")

    home = root / "codex"
    sessions = home / "sessions"
    day = sessions / "2026" / "07" / "20"
    _write(day / _rollout(20, 10, 1))
    _write(day / _rollout(20, 11, 2, ".jsonl.zst"), "zst")
    _write(day / _rollout(20, 12, 3))
    _write(day / _rollout(20, 12, 3, ".jsonl.zst"), "zst")
    _write(sessions / _rollout(18, 9, 4))
    _write(day / "notes.txt")
    os.symlink(outside / "codex-target.jsonl", day / _rollout(20, 13, 5))
    os.symlink(outside / "codex-missing.jsonl", day / _rollout(20, 14, 6))
    _write(sessions / "locked" / _rollout(20, 15, 7))
    _write(sessions / "mnt" / _rollout(20, 16, 8))
    archive = home / "archived_sessions"
    _write(archive / _rollout(19, 9, 9))
    _write(archive / _rollout(19, 10, 10, ".jsonl.zst"), "zst")
    _write(archive / "garbage.jsonl")
    _write(archive / "sub" / _rollout(19, 11, 11))
    os.symlink(outside / "arch-target.jsonl", archive / _rollout(19, 12, 12))

    direct = root / "direct"
    _write(direct / "a" / "b" / _rollout(21, 9, 13))
    _write(direct / "other.txt")
    return {
        "projects": projects, "home": home, "sessions": sessions, "day": day,
        "archive": archive, "direct": direct, "outside": outside,
        "locked": [projects / "locked", sessions / "locked"],
        "mounts": [projects / "mnt", sessions / "mnt"],
    }


@pytest.fixture
def estate(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    root = tmp_path / "estate"
    paths = _build_estate(root)
    monkeypatch.setenv("CODEX_HOME", f"{paths['home']},{paths['direct']}")
    for locked in paths["locked"]:
        locked.chmod(0)
    try:
        if any(os.access(p, os.R_OK) for p in paths["locked"]):
            pytest.skip("the runner can read a mode-000 directory")
        yield root, paths
    finally:
        for locked in paths["locked"]:
            locked.chmod(0o700)


def _norm(root: pathlib.Path):
    spellings = sorted({str(root), str(root.resolve())}, key=len, reverse=True)

    def norm(value):
        text = str(value)
        for spelling in spellings:
            text = text.replace(spelling, "<R>")
        return text
    return norm


def _cache():
    return sys.modules["_cctally_cache"]


def _qualify_inputs(paths: dict) -> "set[str]":
    day, archive = paths["day"], paths["archive"]
    return {
        str(day / _rollout(20, 10, 1)),
        str(day / _rollout(20, 11, 2, ".jsonl.zst")),
        str(day / _rollout(20, 11, 2)),
        str(archive / _rollout(19, 9, 9)),
        str(archive / "garbage.jsonl"),
        str(paths["outside"] / "target.jsonl"),
        str(day / "notes.txt"),
        str(day / _rollout(20, 13, 5)),
        str(day / _rollout(20, 14, 6)),
        str(paths["direct"] / "a" / "b" / _rollout(21, 9, 13)),
        str(day / _rollout(20, 17, 14)),
    }


def _discovered_view(items, norm):
    return [
        [norm(d.source_path), norm(d.physical_path), norm(d.walk_root),
         d.container_kind, d.container_location]
        for d in items
    ]


def _observe(root, paths):
    norm = _norm(root)
    cache = _cache()
    skipped: dict = {}
    discovered = cache._discover_codex_files_with_roots(skipped=skipped)
    listings = {}
    for provider_root in cache._codex_provider_roots():
        for top, recursive in ((provider_root.walk_root, True),
                               (provider_root.archive_root, False)):
            if top is not None:
                listings[f"{norm(top)}|{int(recursive)}"] = sorted(
                    norm(p) for p in cache._codex_tree_containers(
                        top, recursive=recursive))
    return {
        "claude": [norm(p) for p in cache._scan_jsonl_tree(
            str(paths["projects"]))],
        "codex": _discovered_view(discovered, norm),
        "skipped": skipped,
        "listings": listings,
        "qualified": _discovered_view(
            cache._qualify_codex_targets(_qualify_inputs(paths)), norm),
    }



def _r(rel: str) -> str:
    return f"<R>/{rel}"


_D19, _D20 = "codex/sessions/2026/07/19", "codex/sessions/2026/07/20"
_ARCH = "codex/archived_sessions"

#: Today's results on the estate, recorded once at base ce97f04da by the
#: pre-change walks (`_scan_jsonl_tree`, `_discover_codex_files_with_roots`,
#: `_codex_tree_containers`, `_qualify_codex_targets`) on the runner.
_BASE_EXPECTED = {
    "claude": [_r(p) for p in (
        "claude/projects/mnt/m.jsonl",
        "claude/projects/p-a/.hidden.jsonl",
        "claude/projects/p-a/s1.jsonl",
        "claude/projects/p-a/sub/agent-1.jsonl",
        "claude/projects/p-b/dir.jsonl/inner.jsonl",
        "claude/projects/p-b/link-ok.jsonl",
        "claude/projects/p-b/s2.jsonl")],
    "codex": [
        [_r(f"{_D19}/{_rollout(19, 9, 9)}"), _r(f"{_D19}/{_rollout(19, 9, 9)}"),
         _r("codex/sessions"), "plain", "archive"],
        [_r(f"{_D19}/{_rollout(19, 10, 10)}"),
         _r(f"{_D19}/{_rollout(19, 10, 10)}"),
         _r("codex/sessions"), "zstd", "archive"],
        [_r(f"{_D19}/{_rollout(19, 12, 12)}"), _r("outside/arch-target.jsonl"),
         _r("codex/sessions"), "plain", "archive"],
        [_r(f"{_D20}/{_rollout(20, 10, 1)}"), _r(f"{_D20}/{_rollout(20, 10, 1)}"),
         _r("codex/sessions"), "plain", "dated"],
        [_r(f"{_D20}/{_rollout(20, 11, 2)}"), _r(f"{_D20}/{_rollout(20, 11, 2)}"),
         _r("codex/sessions"), "zstd", "dated"],
        [_r(f"{_D20}/{_rollout(20, 12, 3)}"), _r(f"{_D20}/{_rollout(20, 12, 3)}"),
         _r("codex/sessions"), "plain", "dated"],
        [_r(f"{_D20}/{_rollout(20, 13, 5)}"), _r("outside/codex-target.jsonl"),
         _r("codex/sessions"), "plain", "dated"],
        [_r(f"codex/sessions/mnt/{_rollout(20, 16, 8)}"),
         _r(f"codex/sessions/mnt/{_rollout(20, 16, 8)}"),
         _r("codex/sessions"), "plain", "dated"],
        [_r(f"codex/sessions/{_rollout(18, 9, 4)}"),
         _r(f"codex/sessions/{_rollout(18, 9, 4)}"),
         _r("codex/sessions"), "plain", "dated"],
        [_r(f"direct/a/b/{_rollout(21, 9, 13)}"),
         _r(f"direct/a/b/{_rollout(21, 9, 13)}"),
         _r("direct"), "plain", "dated"],
    ],
    "listings": {
        f"{_r(_ARCH)}|0": [_r(f"{_ARCH}/{n}") for n in (
            "garbage.jsonl", _rollout(19, 9, 9),
            _rollout(19, 10, 10, ".jsonl.zst"), _rollout(19, 12, 12))],
        f"{_r('codex/sessions')}|1": [_r(p) for p in (
            f"{_D20}/{_rollout(20, 10, 1)}",
            f"{_D20}/{_rollout(20, 11, 2, '.jsonl.zst')}",
            f"{_D20}/{_rollout(20, 12, 3)}",
            f"{_D20}/{_rollout(20, 12, 3, '.jsonl.zst')}",
            f"{_D20}/{_rollout(20, 13, 5)}",
            f"{_D20}/{_rollout(20, 14, 6)}",
            f"codex/sessions/mnt/{_rollout(20, 16, 8)}",
            f"codex/sessions/{_rollout(18, 9, 4)}")],
        f"{_r('direct')}|1": [_r(f"direct/a/b/{_rollout(21, 9, 13)}")],
    },
    "qualified": [
        [_r(f"{_D19}/{_rollout(19, 9, 9)}"), _r(f"{_D19}/{_rollout(19, 9, 9)}"),
         _r("codex/sessions"), "plain", "archive"],
        [_r(f"{_D20}/{_rollout(20, 10, 1)}"), _r(f"{_D20}/{_rollout(20, 10, 1)}"),
         _r("codex/sessions"), "plain", "dated"],
        [_r(f"{_D20}/{_rollout(20, 11, 2)}"), _r(f"{_D20}/{_rollout(20, 11, 2)}"),
         _r("codex/sessions"), "zstd", "dated"],
        [_r(f"direct/a/b/{_rollout(21, 9, 13)}"),
         _r(f"direct/a/b/{_rollout(21, 9, 13)}"),
         _r("direct"), "plain", "dated"],
    ],
    "skipped": {"archive-unmapped": 1},
}


class _FakeMounts:
    """The stat seam: each listed directory reports another device, the
    nested-mount stand-in a test cannot mount for real."""

    def __init__(self, mounts):
        self._mounts = {str(m) for m in mounts}

    def stat(self, path):
        return os.stat(path)

    def lstat(self, path):
        st = os.lstat(path)
        if os.fspath(path) in self._mounts:
            return types.SimpleNamespace(st_dev=st.st_dev + 1,
                                         st_mode=st.st_mode)
        return st


@pytest.fixture
def fake_mounts():
    import _lib_source_predicate as sp

    def install(mounts):
        sp.set_stat_backend(_FakeMounts(mounts))
    yield install
    sp.set_stat_backend(None)


def test_walks_equal_todays_results(estate, fake_mounts):
    """Detects: a walk rebuilt on the shared predicate that loses, adds,
    re-owns or re-selects a source (Claude and Codex, every spelling,
    hidden, directory-shaped and symlinked names, an unreadable directory,
    a nested mount), or changes the archive's unmapped count or the raw
    listing the Codex selection reads."""
    root, paths = estate
    fake_mounts(paths["mounts"])
    assert _observe(root, paths) == _BASE_EXPECTED


def test_walks_report_unreadable_alias_and_child_mount(estate, fake_mounts):
    """Detects: a walk that skips an unreadable directory, admits a
    symlinked source or descends onto another device without saying so,
    which would let coverage certify a walk that is not complete in its own
    terms (spec 5.3)."""
    import _lib_source_predicate as sp
    root, paths = estate
    fake_mounts(paths["mounts"])
    cache = _cache()
    claude = sp.WalkReport()
    found = cache._scan_jsonl_tree(str(paths["projects"]), report=claude)
    assert [_norm(root)(p) for p in found] == _BASE_EXPECTED["claude"]
    assert claude == sp.WalkReport(unreadable=True, alias=True,
                                   child_mount=True)
    codex = sp.WalkReport()
    cache._discover_codex_files_with_roots(report=codex)
    assert codex == sp.WalkReport(unreadable=True, alias=True,
                                  child_mount=True)


def _small_tree(root: pathlib.Path, case: str) -> "tuple[str, list]":
    top = root / "top"
    _write(top / "a" / "s.jsonl")
    _write(top / "b" / "c" / "t.jsonl")
    mounts: list = []
    if case == "unreadable":
        _write(top / "locked" / "x.jsonl")
    elif case == "alias_resolving":
        os.symlink(top / "a" / "s.jsonl", top / "b" / "l.jsonl")
    elif case == "alias_dangling":
        os.symlink(root / "missing.jsonl", top / "b" / "l.jsonl")
    elif case == "child_mount":
        mounts.append(top / "b")
    elif case == "symlinked_directory":
        # Not descended and not a source name: no alias, as today.
        os.symlink(top / "a", top / "b" / "linkdir")
    return str(top), mounts


@pytest.mark.parametrize("case,expected", [
    ("clean", (False, False, False)),
    ("unreadable", (True, False, False)),
    ("alias_resolving", (False, True, False)),
    ("alias_dangling", (False, True, False)),
    ("child_mount", (False, False, True)),
    ("symlinked_directory", (False, False, False)),
])
def test_each_report_flag_is_set_exactly_when_expected(
        tmp_path, fake_mounts, case, expected):
    """Detects: a report flag raised by a harmless shape (a false alarm
    keeps a provider on the fallback forever) or missed by its own shape;
    and a yielded symlinked source, which no event could ever name."""
    import _lib_source_predicate as sp
    top, mounts = _small_tree(tmp_path, case)
    fake_mounts(mounts)
    locked = pathlib.Path(top) / "locked"
    if case == "unreadable":
        locked.chmod(0)
    try:
        if case == "unreadable" and os.access(locked, os.R_OK):
            pytest.skip("the runner can read a mode-000 directory")
        report = sp.WalkReport()
        spec = sp.RootSpec("claude", sp.ROLE_CLAUDE_PROJECTS, top)
        found = sorted(sp.iter_sources(spec, report))
    finally:
        if case == "unreadable":
            locked.chmod(0o700)
    assert found == [f"{top}/a/s.jsonl", f"{top}/b/c/t.jsonl"]
    assert (report.unreadable, report.alias, report.child_mount) == expected


_NAME = _rollout(20, 10, 1)


@pytest.mark.parametrize("role,rel,expected", [
    # Claude projects: any depth, any name ending in `.jsonl`.
    ("claude_projects", "p/s.jsonl", True),
    ("claude_projects", "s.jsonl", True),
    ("claude_projects", "p/sub/deep/x.jsonl", True),
    ("claude_projects", "p/.hidden.jsonl", True),
    ("claude_projects", "p/x.json", False),
    ("claude_projects", "p/x.jsonl.zst", False),
    ("claude_projects", "p/x.JSONL", False),
    # Codex sessions and direct roots: any depth, both container spellings.
    ("codex_sessions", f"2026/07/20/{_NAME}", True),
    ("codex_sessions", f"2026/07/20/{_NAME}.zst", True),
    ("codex_sessions", "notes.jsonl", True),
    ("codex_sessions", "2026/07/20/notes.txt", False),
    ("codex_direct", f"a/b/{_NAME}", True),
    ("codex_direct", f"a/b/{_NAME}.zst", True),
    ("codex_direct", "a/x.json", False),
    # Codex archive: flat, and only a name that maps to a dated rollout.
    ("codex_archive", _NAME, True),
    ("codex_archive", f"{_NAME}.zst", True),
    ("codex_archive", "garbage.jsonl", False),
    ("codex_archive", f"sub/{_NAME}", False),
    ("codex_archive", "rollout-2026-02-30T10-00-00-" + _uuid(1) + ".jsonl",
     False),
])
def test_source_qualifies_role_boundaries(role, rel, expected):
    """Detects: a predicate that disagrees with the walks about what a
    source is, so a producer would record changes no walk reads, or miss
    changes a walk would ingest (spec 5.3: one predicate for both)."""
    import _lib_source_predicate as sp
    provider = "claude" if role == "claude_projects" else "codex"
    spec = sp.RootSpec(provider, role, "/r/root")
    assert sp.source_qualifies(spec, f"/r/root/{rel}") is expected


@pytest.mark.parametrize("path", [
    "/r/root", "/r/root/", "/r/rootling/x.jsonl", "/r/x.jsonl", "/other/x.jsonl",
])
def test_source_qualifies_requires_strict_containment(path):
    """Detects: a root's sibling with a shared prefix, the root itself or a
    path outside it accepted as a source of that root."""
    import _lib_source_predicate as sp
    for role in sorted(sp.ROLES):
        provider = "claude" if role == "claude_projects" else "codex"
        assert not sp.source_qualifies(sp.RootSpec(provider, role, "/r/root"),
                                       path)


def _directories(top: pathlib.Path) -> int:
    return sum(1 for _ in os.walk(top))


def test_walk_counts_each_directory_once_and_counting_as_redirects(tmp_path):
    """Detects: an estate walk that escapes the work counters (A5's bound is
    proven from them), and a read-side scope walk counted as discovery or
    not counted at all; and a reset that leaves a count behind."""
    import _lib_source_predicate as sp
    import _lib_work_counters as wc
    top, _mounts = _small_tree(tmp_path, "clean")
    spec = sp.RootSpec("claude", sp.ROLE_CLAUDE_PROJECTS, top)
    expected = _directories(pathlib.Path(top))
    wc.reset()
    list(sp.iter_sources(spec, sp.WalkReport()))
    assert wc.snapshot()["dir_enumerations"] == {"claude": expected}
    assert wc.snapshot()["scope_enumerations"] == {}
    wc.reset()
    with wc.counting_as("scope_enumerations"):
        list(sp.iter_sources(spec, sp.WalkReport()))
        # Thread-local: another thread's walk still counts as discovery.
        worker = threading.Thread(
            target=lambda: list(sp.iter_sources(spec, sp.WalkReport())))
        worker.start()
        worker.join()
    snap = wc.snapshot()
    assert snap["scope_enumerations"] == {"claude": expected}
    assert snap["dir_enumerations"] == {"claude": expected}
    wc.reset()
    assert all(not bucket for bucket in wc.snapshot().values())


def test_codex_read_scope_walk_counts_as_scope_enumeration(estate):
    """Detects: a report's read-scope discovery (spec 5.8) counted as an
    ingest walk, which would make a covered report look like it walked."""
    import _lib_work_counters as wc
    cache = _cache()
    wc.reset()
    cache.codex_cli_read_scope(lambda _keys: ["not-a-configured-root"])
    snap = wc.snapshot()
    assert snap["scope_enumerations"].get("codex", 0) > 0
    assert "codex" not in snap["dir_enumerations"]
    wc.reset()
