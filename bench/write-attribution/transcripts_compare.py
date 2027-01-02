"""#945 spec §13: what the transcript indexes hold, compared with an independent
reading of the originals, file by file and offset by offset.

Nothing here comes from the product but the way to open a kept copy
(`_lib_transcript_kept.read_copy` of the tested tree, whose bytes it checks by
their stored digest). The folders are walked, the lines are split, and which
line is a record is decided by rules written for this file; a rule that differs
from the product's shows as a missing or an additional offset.

A record may be missing only when its conversation is outside the retention
window by the times in the originals themselves. A record that no original has
is an error. A file that cannot be read, a file that is gone and a kept copy
are listed with their reasons, and no copy may have a readable original that
holds the same record.

`compare` returns counts and problems without a path; the paths are in the
separate list ``places`` of its result, which stays in the run folder.
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
from typing import Iterator, NamedTuple

PROVIDERS = ("claude", "codex")
_TASK = re.compile(r"<task-id>([^<]*)</task-id>")
_DATED = re.compile(
    r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-[0-9a-fA-F-]{36}\.jsonl")
#: Problems beyond this many are counted, not listed.
MAX_PROBLEMS = 200


class NoDecoder(Exception):
    """This machine cannot read a compressed rollout."""


class Line(NamedTuple):
    """One record of an original."""
    offset: int
    length: int
    digest: bytes
    #: Claude: the session. Codex: None, there the file decides.
    conversation: str | None
    time: str | None
    #: What a copy from an old store is recognized by.
    names: tuple


# --- the originals --------------------------------------------------------------

def _files_below(folder: str, suffixes: tuple[str, ...]) -> Iterator[str]:
    for place, folders, names in os.walk(folder):
        folders.sort()
        for name in sorted(names):
            path = os.path.join(place, name)
            if name.endswith(suffixes) and os.path.isfile(path):
                yield path


def originals(provider: str, roots: "list[str]") -> "dict[str, str]":
    """Every transcript file by its real path: the name of what it is a
    container of. Two files of the same rollout have the same name."""
    found: dict[str, str] = {}
    for root in roots:
        if provider == "claude":
            for path in _files_below(os.path.join(root, "projects"),
                                     (".jsonl",)):
                found[os.path.realpath(path)] = path
            continue
        sessions = os.path.join(root, "sessions")
        for path in _files_below(sessions if os.path.isdir(sessions) else root,
                                 (".jsonl", ".jsonl.zst")):
            found[os.path.realpath(path)] = _rollout(path)
        archive = os.path.join(root, "archived_sessions")
        with contextlib.suppress(FileNotFoundError):
            for name in sorted(os.listdir(archive)):
                path = os.path.join(archive, name)
                if _DATED.fullmatch(_rollout(name)) and os.path.isfile(path):
                    found[os.path.realpath(path)] = _rollout(path)
    return found


def _rollout(path: str) -> str:
    return os.path.basename(path).removesuffix(".zst")


@contextlib.contextmanager
def _opened(path: str):
    if not path.endswith(".zst"):
        with open(path, "rb") as fh:
            yield fh
        return
    program = shutil.which("zstd") or "/opt/homebrew/bin/zstd"
    if not os.path.exists(program):
        raise NoDecoder("no zstd program to read a compressed rollout with")
    with subprocess.Popen([program, "-dcq", path],
                          stdout=subprocess.PIPE) as child:
        try:
            yield child.stdout
        finally:
            for _ in child.stdout:
                pass
    if child.returncode:
        raise OSError(f"zstd ended with {child.returncode}")


def _finite(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError(text)
    return value


def _refuse(name: str):
    raise ValueError(name)


def _claude(line: bytes):
    """(session, time, names) when this line is a record, else None."""
    try:
        said = json.loads(line.decode("utf-8", "replace"))
    except ValueError:
        return None
    if not isinstance(said, dict):
        return None
    kind, session = said.get("type"), said.get("sessionId")
    if kind == "ai-title":
        title = said.get("aiTitle")
        if all(isinstance(one, str) and one.strip()
               for one in (session, title)):
            return session, said.get("timestamp"), (("title", session, title),)
        return None
    if not said.get("uuid"):
        return None
    if kind == "attachment":
        queued = said.get("attachment")
        if not isinstance(queued, dict) or (
                queued.get("type") != "queued_command"):
            return None
        prompt = queued.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        if queued.get("commandMode") == "task-notification":
            task = _TASK.search(prompt)
            if task is None or not 0 < len(task[1].strip()) <= 256:
                return None
        elif queued.get("commandMode") != "prompt":
            return None
    elif kind not in ("user", "assistant"):
        return None
    return session, said.get("timestamp"), (
        ("uuid", session, str(said["uuid"])),)


def _codex(line: bytes, rollout: str, with_names: bool):
    if not line.strip():
        return None
    try:
        said = json.loads(line.decode("utf-8"), parse_float=_finite,
                          parse_constant=_refuse)
    except ValueError:
        return None
    if not isinstance(said, dict):
        return None
    names = ()
    if with_names:
        names = (("line", rollout, _same_line(said)),)
    return None, said.get("timestamp"), names


def _same_line(said: dict) -> bytes:
    """An old store kept a Codex line with its keys sorted."""
    return hashlib.sha256(json.dumps(
        said, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8", "surrogatepass")).digest()


def records(provider: str, path: str, *,
            with_names: bool = False) -> Iterator[Line]:
    """The records of one original. A last line without its end is none."""
    at = 0
    rollout = _rollout(path)
    with _opened(path) as fh:
        for line in fh:
            if not line.endswith(b"\n"):
                return
            data = line[:-2] if line.endswith(b"\r\n") else line[:-1]
            found = (_claude(data) if provider == "claude"
                     else _codex(data, rollout, with_names))
            if found is not None:
                yield Line(at, len(data), hashlib.sha256(data).digest(),
                           *found)
            at += len(line)


# --- the kept copies ------------------------------------------------------------

def _kept_library(tree: pathlib.Path):
    folder = str(pathlib.Path(tree) / "bin")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import _lib_transcript_kept
    return _lib_transcript_kept


class Copies:
    """The records of the kept store, by what an original would show of them."""

    def __init__(self, path: pathlib.Path, tree: pathlib.Path):
        self.sources: list[dict] = []
        self.wanted: dict = collections.defaultdict(list)
        self.found: collections.Counter = collections.Counter()
        self.rollouts: set[str] = set()
        self.carried: list = []
        if not path.exists():
            return
        library = _kept_library(tree)
        with contextlib.closing(_read_only(path)) as conn:
            for copy in library.kept_sources(conn):
                number = len(self.sources)
                source = copy.source
                self.sources.append({
                    "provider": source.provider, "path": source.path,
                    "origin": source.origin, "records": copy.records,
                    "storedBytes": copy.stored_bytes, "covered": 0,
                    "lacks": list(source.cannot_supply)})
                for record in library.read_copy(conn, copy.source_id):
                    name, times = self._name(source, record)
                    self.wanted[name].append((number, times))
            self.carried = conn.execute(
                "SELECT provider, state, reason FROM carried_conversation"
            ).fetchall()

    def _name(self, source, record) -> "tuple[tuple, int]":
        """What an original shows of this record, and how often it has to show
        it: a rollout may hold equal lines, and the copy says which one it is."""
        if source.representation == "raw":
            return ("digest", hashlib.sha256(record.data).digest()), 1
        old = json.loads(record.data)
        if "title" in old:
            return ("title", old["session_id"], old["title"]), 1
        if "row" in old:
            return ("uuid", old["row"]["session_id"],
                    str(old["row"]["uuid"])), 1
        rollout = _rollout(source.path)
        self.rollouts.add(rollout)
        return ("line", rollout, _same_line(json.loads(old["line"]))), (
            old.get("number", 1))

    def see(self, line: Line) -> None:
        for name in (("digest", line.digest), *line.names):
            if name in self.wanted:
                self.found[name] += 1

    def judge(self) -> None:
        for name, copies in self.wanted.items():
            for number, times in copies:
                self.sources[number]["covered"] += self.found[name] >= times


# --- the comparison -------------------------------------------------------------

def _read_only(path: pathlib.Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)


def active_indexes(data: pathlib.Path) -> "dict[str, pathlib.Path]":
    pointer = json.loads((data / "transcripts-active.json").read_text())
    active = pointer.get("active", pointer)
    return {provider: data / f"transcripts-{provider}-{active[provider]}.db"
            for provider in PROVIDERS if provider in active}


class _Side:
    """One provider's originals against its index."""

    def __init__(self, provider: str, index: pathlib.Path, copies: Copies,
                 unreadable: "set[str]", cutoffs, result: dict):
        self.provider, self.copies = provider, copies
        self.unreadable, self.cutoffs = unreadable, cutoffs
        self.result = result
        self.counts = collections.Counter()
        self.newest: dict[str, str] = {}
        self.missing: list[tuple[str, dict, int]] = []
        self.contributes: dict[str, set] = {}
        self.conn = _read_only(index)
        self.rows = {os.path.realpath(row[2] or row[1]): row
                     for row in self.conn.execute(
                         "SELECT id, path, container_path, source_state, "
                         "unindexed, last_error FROM file "
                         "WHERE kept_source = 0")}

    def problem(self, what: str, path: str = "") -> None:
        self.counts["problems"] += 1
        if self.counts["problems"] <= MAX_PROBLEMS:
            self.result["problems"].append(f"{self.provider}: {what}")
            self.result["places"].append(path)

    def list(self, reason: str, path: str) -> None:
        self.result["listed"].append(
            {"provider": self.provider, "reason": reason})
        self.result["listedPlaces"].append(path)

    def run(self, roots: "list[str]", progress) -> None:
        here = originals(self.provider, roots)
        names_read = {here[real] for real in here if real in self.rows}
        for real, name in here.items():
            row = self.rows.get(real)
            if real in self.unreadable:
                self.counts["unreadable"] += 1
                self.list("it could not be opened during the run; the index "
                          f"says {row[3] if row else 'nothing'}"
                          f"{', ' + row[5] if row and row[5] else ''}", real)
                continue
            if row is None and self.provider == "codex" and name in names_read:
                self.counts["otherContainers"] += 1
                continue
            self._file(real, row)
            progress(os.path.getsize(real))
        for real, row in self.rows.items():
            if real in here or real in self.unreadable:
                continue
            self.counts["gone"] += 1
            self.list(f"no such original; the index says {row[3]}", real)
            if row[3] == "present":
                self.problem("a file is called present and is not there", real)
        self._judge()
        self.conn.close()

    def _file(self, real: str, row) -> None:
        self.counts["files"] += 1
        indexed = iter(()) if row is None else self.conn.execute(
            "SELECT offset, length, digest FROM record WHERE file_id = ? "
            "ORDER BY offset", (row[0],))
        seen: dict[str, str] = {}
        absent: collections.Counter = collections.Counter()
        there = next(indexed, None)
        matched = 0
        titles: dict[str, tuple[str, set]] = {}
        for line in records(self.provider, real, with_names=_rollout(real)
                            in self.copies.rollouts):
            self.copies.see(line)
            who = (line.conversation if self.provider == "claude" else real)
            if isinstance(line.time, str) and line.time > seen.get(who, ""):
                seen[who] = line.time
            seen.setdefault(who, "")
            if line.names and line.names[0][0] == "title":
                # The index keeps the last title of a session in this file.
                title, where = line.names[0][2], titles.get(who, ("", set()))
                titles[who] = title, {
                    line.offset, *(where[1] if title == where[0] else ())}
                continue
            while there is not None and there[0] < line.offset:
                self.problem(f"offset {there[0]} is indexed and is no record",
                             real)
                there = next(indexed, None)
            if there is None or there[0] != line.offset:
                absent[who] += 1
                continue
            if (there[1], bytes(there[2])) != (line.length, line.digest):
                self.problem(f"offset {line.offset} has other bytes", real)
            matched += 1
            there = next(indexed, None)
        while there is not None:
            self.problem(f"offset {there[0]} is indexed and is no record", real)
            there = next(indexed, None)
        stored = {} if row is None else {
            key: (title, offset) for key, title, offset in self.conn.execute(
                "SELECT c.key, t.ai_title, t.byte_offset FROM file_title t "
                "JOIN conversation c ON c.id = t.conversation_id "
                "WHERE t.file_id = ?", (row[0],))}
        for who, (title, where) in titles.items():
            has = stored.pop(who, None)
            if has is None:
                absent[who] += 1
            elif has[0] != title or has[1] not in where:
                self.problem("a session has another title", real)
        if stored:
            self.problem(f"{len(stored)} title(s) are indexed and are none",
                         real)
        self.counts["titles"] += len(titles)
        self.counts["records"] += matched
        self.counts["exactFiles"] += not absent
        for who, newest in seen.items():
            if newest > self.newest.get(who, ""):
                self.newest[who] = newest
            self.newest.setdefault(who, "")
        self.contributes[real] = set(seen)
        if absent:
            self.missing.append((real, absent, matched))
        if row is not None and row[3] not in ("present", "changed"):
            self.problem(f"a readable file is called {row[3]}", real)

    def _judge(self) -> None:
        first, last = self.cutoffs
        for real, absent, _ in self.missing:
            for who, count in absent.items():
                # Without a time nothing can say that it expired.
                newest = self.newest[who]
                if last is not None and newest and newest < last:
                    self.counts["expiredRecords"] += count
                else:
                    self.problem(f"{count} record(s) inside the window are "
                                 "not indexed", real)
        inside = {who for who, newest in self.newest.items()
                  if last is None or not newest or newest >= last}
        retained = [real for real, whose in self.contributes.items()
                    if whose & inside]
        self.counts["retainedFiles"] = len(retained)
        self.counts["retainedBytes"] = sum(
            os.path.getsize(real) for real in retained)
        for real in retained:
            row = self.rows.get(real)
            if row is None:
                continue
            all_of_them, shown = self.conn.execute(
                "SELECT count(*), coalesce(sum(1 - c.hidden), 0) FROM "
                "conversation_file t JOIN conversation c "
                "ON c.id = t.conversation_id WHERE t.file_id = ?",
                (row[0],)).fetchone()
            if all_of_them and not shown:
                self.problem("every conversation of a file inside the window "
                             "is hidden", real)


def compare(data: pathlib.Path, tree: pathlib.Path,
            roots: "dict[str, list[str]]", *, unreadable=(),
            cutoffs=(None, None), only=PROVIDERS,
            progress=lambda size: None) -> dict:
    """Compare the published indexes below ``data``. ``cutoffs`` are the ends
    of the retention window at the start and at the end of the run."""
    data = pathlib.Path(data)
    result = {"problems": [], "places": [], "listed": [], "listedPlaces": [],
              "providers": {}, "kept": []}
    copies = Copies(data / "transcripts-kept.db", tree)
    indexes = active_indexes(data)
    unreadable = {os.path.realpath(path) for path in unreadable}
    for provider in only:
        if provider not in indexes:
            result["problems"].append(f"{provider}: no index is published")
            continue
        side = _Side(provider, indexes[provider], copies, unreadable, cutoffs,
                     result)
        side.run(roots[provider], progress)
        result["providers"][provider] = {
            **side.counts, "indexBytes": _family_size(indexes[provider])}
    copies.judge()
    for source in copies.sources:
        if source["provider"] not in only:
            continue
        there = os.path.lexists(source["path"]) or os.path.lexists(
            source["path"] + ".zst")
        covered = source["covered"]
        result["kept"].append({
            **{key: value for key, value in source.items() if key != "path"},
            "originalThere": there})
        result["listedPlaces"].append(source["path"])
        if covered and source["origin"] != "archive":
            result["problems"].append(
                f"{source['provider']}: {covered} kept record(s) of "
                f"{source['origin']} have a readable original")
    result["carried"] = [
        {"provider": provider, "state": state, "reason": reason}
        for provider, state, reason in copies.carried if provider in only]
    result["store"] = store_size(data, indexes, result["kept"])
    return result


def _family_size(path: pathlib.Path) -> int:
    return sum(one.stat().st_size for one in (
        path, path.with_name(path.name + "-wal"),
        path.with_name(path.name + "-journal")) if one.exists())


def store_size(data: pathlib.Path, indexes, kept: "list[dict]") -> dict:
    """Spec §13: the active indexes and everything in the kept store without
    the archive and without copies whose original is gone; both reported."""
    file = data / "transcripts-kept.db"
    whole = _family_size(file) if file.exists() else 0
    archive = sum(one["storedBytes"] for one in kept
                  if one["origin"] == "archive")
    gone = sum(one["storedBytes"] for one in kept
               if one["origin"] != "archive" and not one["originalThere"])
    index = sum(map(_family_size, indexes.values()))
    files = [one.stat() for one in (file, *indexes.values()) if one.exists()]
    return {"indexBytes": index, "keptBytes": whole, "archiveBytes": archive,
            "copiesWithoutOriginalBytes": gone,
            "storeBytes": index + max(0, whole - archive - gone),
            # By how much the files take more of the disk than they are long.
            "unusedInBlocksBytes": sum(
                one.st_blocks * 512 - one.st_size for one in files),
            # The part of the kept records that nothing readable has.
            "unsuppliedBytes": round(sum(
                one["storedBytes"] * (1 - one["covered"] / one["records"])
                for one in kept if one["origin"] != "archive"
                and one["records"]))}
