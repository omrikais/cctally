"""The shared, role-aware source predicate and walk (#789/#863 spec §5.3).

One definition of "a source" per root role, used by the ingest walks
(`_scan_jsonl_tree`, the Codex tree listing behind
`_discover_codex_files_with_roots`), targeted qualification
(`_qualify_codex_targets`) and, from Task B stage 2, the FSEvents producer's
event mapping and directory expansion, so they cannot disagree about what a
source is.

Roles:

- ``claude_projects``: a Claude ``projects/`` tree; any name ending in
  ``.jsonl`` at any depth (the walk's historical ``**/*.jsonl``);
- ``codex_sessions``: a native Codex home's ``sessions/`` tree, and
- ``codex_direct``: a directly walked Codex directory; both take either
  container spelling (``.jsonl``, ``.jsonl.zst``) at any depth;
- ``codex_archive``: a native home's flat ``archived_sessions/``; only a direct
  child whose name maps to a dated rollout (``rollout-YYYY-MM-DDT…``), the only
  archive names that ever mint an identity (#970).

`source_qualifies` is pure (names, containment, role rules; no I/O).
`iter_sources` walks one root and reports what makes the walk incomplete in
its own terms (`WalkReport`): an unreadable directory, a symlinked source (an
alias no file event can name) and a directory on another device (a child mount
a device-relative stream cannot see). Every ``scandir`` is counted in
`_lib_work_counters` (``dir_enumerations``, or the active ``counting_as``).
Higher-level rules stay with the callers: logical identity and container
selection, archive-to-dated mapping, root order and deduplication.
"""
from __future__ import annotations

import dataclasses
import os
import stat as _stat
from typing import Callable, Iterator

import _lib_codex_rollout_container as _rc
import _lib_work_counters as _wc

ROLE_CLAUDE_PROJECTS = "claude_projects"
ROLE_CODEX_SESSIONS = "codex_sessions"
ROLE_CODEX_ARCHIVE = "codex_archive"
ROLE_CODEX_DIRECT = "codex_direct"

#: The provider each role belongs to.
ROLE_PROVIDERS = {
    ROLE_CLAUDE_PROJECTS: "claude",
    ROLE_CODEX_SESSIONS: "codex",
    ROLE_CODEX_ARCHIVE: "codex",
    ROLE_CODEX_DIRECT: "codex",
}
ROLES = frozenset(ROLE_PROVIDERS)

_CLAUDE_SUFFIX = ".jsonl"
_CODEX_SUFFIXES = (_rc.PLAIN_SUFFIX, _rc.ZSTD_SUFFIX)


@dataclasses.dataclass(frozen=True)
class RootSpec:
    """One root and its role. ``path`` is the root's spelling: the realpath
    for the producer's root set (`discovery_root_specs`); a walk passes its own
    spelling, so the paths it yields keep the spelling they always had."""

    provider: str
    role: str
    path: str

    def __post_init__(self) -> None:
        if ROLE_PROVIDERS.get(self.role) != self.provider:
            raise ValueError(
                f"root role {self.role!r} does not belong to {self.provider!r}")


@dataclasses.dataclass
class WalkReport:
    """What made a walk incomplete in its own terms (spec §5.3). Flags only
    accumulate, so one report may span several roots of a provider.

    ``alias`` reports a symlinked source; ``aliases`` maps each symlinked
    source the ingest walk admits (one resolving to a regular file) to its
    target's ``(size, mtime_ns, ino)``, read before anything reads the
    file: the polled set a full walk's ack records (#789 fix4 R-ALIAS).
    It is not part of the report's equality."""

    unreadable: bool = False
    alias: bool = False
    child_mount: bool = False
    aliases: "dict[str, tuple[int, int, int]]" = dataclasses.field(
        default_factory=dict, compare=False)


def alias_target_stat(provider: str,
                      path: str) -> "tuple[int, int, int] | None":
    """``(size, mtime_ns, ino)`` of what ``path`` resolves to when that is a
    regular file, else ``None``; counted as one source stat."""
    _wc.bump(_wc.SOURCE_STATS, provider)
    try:
        st = _stat_backend.stat(path)
    except OSError:
        return None
    if not _stat.S_ISREG(st.st_mode):
        return None
    return (int(st.st_size), int(st.st_mtime_ns), int(st.st_ino))


def _relative_parts(spec: RootSpec, path: str) -> "list[str] | None":
    root = os.fspath(spec.path)
    prefix = root if root.endswith(os.sep) else root + os.sep
    path = os.fspath(path)
    if len(path) <= len(prefix) or not path.startswith(prefix):
        return None
    parts = path[len(prefix):].split(os.sep)
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _name_rule(role: str, name: str) -> bool:
    """The role's name rule alone (the walks' glob suffixes)."""
    if role == ROLE_CLAUDE_PROJECTS:
        return name.endswith(_CLAUDE_SUFFIX)
    if role in (ROLE_CODEX_SESSIONS, ROLE_CODEX_DIRECT, ROLE_CODEX_ARCHIVE):
        return name.endswith(_CODEX_SUFFIXES)
    raise ValueError(f"unknown root role {role!r}")


def source_qualifies(spec: RootSpec, path: str) -> bool:
    """Whether ``path`` names a source of ``spec``'s root under its role.

    Pure: the path must lie strictly below ``spec.path`` (component-wise, as
    spelled), with no empty, ``.`` or ``..`` component, and its name must pass
    the role's rule; an archive source must also be a direct child whose name
    maps to a dated rollout. The file's type is not examined here: the walk
    admits only regular files and reports symlinked sources as aliases."""
    parts = _relative_parts(spec, path)
    if parts is None:
        return False
    name = parts[-1]
    if not _name_rule(spec.role, name):
        return False
    if spec.role == ROLE_CODEX_ARCHIVE:
        return len(parts) == 1 and _rc.archive_name_date(name) is not None
    return True


class _OsStat:
    """The default stat backend."""

    stat = staticmethod(os.stat)
    lstat = staticmethod(os.lstat)


_stat_backend = _OsStat


def set_stat_backend(backend=None) -> None:
    """The test seam for device numbers: ``backend`` provides ``stat(path)``
    (the root, followed) and ``lstat(path)`` (each descended directory), each
    returning an object with ``st_dev`` and ``st_mode``. ``None`` restores
    ``os.stat`` / ``os.lstat``."""
    global _stat_backend
    _stat_backend = _OsStat if backend is None else backend


def _walk(spec: RootSpec, report: WalkReport,
          admit: "Callable[[os.DirEntry], str | None]", *,
          pace: "Callable[[], None] | None", pace_directories: int,
          pace_entries: int) -> "Iterator[str]":
    """One root's walk. A directory is listed whole before anything in it is
    yielded or descended: a listing that fails partway yields nothing from
    that directory (the Codex walk's long-standing rule). Directories are
    descended by ``is_dir(follow_symlinks=False)``, so a symlinked directory
    is never entered, while the root itself is followed; the flat archive
    role descends nothing.

    #789 fix11 (3): any failure to list a directory (or to type one of its
    entries) other than its absence sets ``report.unreadable``, an ``EIO``
    as much as a ``PermissionError``, and so does a listing that fails
    partway: the walk is incomplete, whatever the error. A root or
    directory that does not exist (``ENOENT``/``ENOTDIR``) is simply absent
    and does not."""
    recursive = spec.role != ROLE_CODEX_ARCHIVE
    pending = [os.fspath(spec.path)]
    root_dev: "int | None | bool" = False  # False: not read yet
    scanned = 0
    while pending:
        directory = pending.pop()
        _wc.bump(_wc.DIR_ENUMERATIONS, spec.provider)
        try:
            entries = os.scandir(directory)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            report.unreadable = True
            continue
        listed: "list[str]" = []
        below: "list[str]" = []
        try:
            with entries:
                for index, entry in enumerate(entries, 1):
                    if pace is not None and pace_entries and (
                            index % pace_entries == 0):
                        pace()
                    item = admit(entry)
                    if item is not None:
                        listed.append(item)
                    if recursive:
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except FileNotFoundError:
                            is_dir = False
                        except OSError:
                            report.unreadable = True
                            is_dir = False
                        if is_dir:
                            below.append(entry.path)
        except OSError:
            report.unreadable = True
            listed, below = [], []
        if below and not report.child_mount:
            if root_dev is False:
                try:
                    root_dev = _stat_backend.stat(os.fspath(spec.path)).st_dev
                except OSError:
                    root_dev = None
            if root_dev is not None:
                for sub in below:
                    try:
                        if _stat_backend.lstat(sub).st_dev != root_dev:
                            report.child_mount = True
                            break
                    except OSError:
                        continue
        yield from listed
        pending.extend(below)
        scanned += 1
        if pace is not None and scanned % pace_directories == 0:
            pace()


def iter_sources(spec: RootSpec, report: WalkReport, *,
                 include_aliases: bool = False,
                 pace: "Callable[[], None] | None" = None,
                 pace_directories: int = 64,
                 pace_entries: int = 0) -> "Iterator[str]":
    """Yield every source of ``spec``'s root: a regular file (by its
    directory entry's own type, which is ``lstat``'s) that passes
    `source_qualifies`.

    A directory entry that is a symbolic link and whose name passes the
    predicate, resolving or dangling, sets ``report.alias`` and is not
    yielded. ``include_aliases`` keeps today's ingest-walk behavior on top of
    that report: such a link is also yielded when it resolves to a regular
    file (the walks admitted links through ``is_file()``). A directory that
    cannot be listed (any error but its absence, #789 fix11) sets
    ``report.unreadable``; a descended directory on
    another device than the root sets ``report.child_mount`` and is still
    descended. ``pace`` is called every ``pace_directories`` directories and,
    when ``pace_entries`` is set, every ``pace_entries`` entries of one
    directory."""

    def admit(entry: "os.DirEntry") -> "str | None":
        if not source_qualifies(spec, entry.path):
            return None
        try:
            is_link = entry.is_symlink()
        except FileNotFoundError:
            return None
        except OSError:
            report.unreadable = True
            return None
        if is_link:
            report.alias = True
            if not include_aliases:
                return None
            target = alias_target_stat(spec.provider, entry.path)
            if target is None:
                return None
            report.aliases[entry.path] = target
            return entry.path
        try:
            regular = entry.is_file(follow_symlinks=False)
        except FileNotFoundError:
            regular = False
        except OSError:
            report.unreadable = True
            regular = False
        return entry.path if regular else None

    return _walk(spec, report, admit, pace=pace,
                 pace_directories=pace_directories, pace_entries=pace_entries)


def iter_candidates(spec: RootSpec, report: WalkReport, *,
                    pace: "Callable[[], None] | None" = None,
                    pace_directories: int = 64,
                    pace_entries: int = 0) -> "Iterator[str]":
    """Yield every entry whose name passes the role's container suffix rule,
    whatever its type: the raw listing the Codex container selection reads
    (the historical ``glob("**/*.jsonl")`` + ``glob("**/*.jsonl.zst")``, or
    the flat pair for the archive), which counts unmappable archive names and
    leaves type checks to the selection. Same walk, reports and counting as
    `iter_sources`; a symlinked entry that passes `source_qualifies` sets
    ``report.alias``."""

    def admit(entry: "os.DirEntry") -> "str | None":
        if not _name_rule(spec.role, entry.name):
            return None
        try:
            is_link = entry.is_symlink()
        except OSError:
            is_link = False
        if is_link and source_qualifies(spec, entry.path):
            report.alias = True
            target = alias_target_stat(spec.provider, entry.path)
            if target is not None:
                report.aliases[entry.path] = target
        return entry.path

    return _walk(spec, report, admit, pace=pace,
                 pace_directories=pace_directories, pace_entries=pace_entries)
