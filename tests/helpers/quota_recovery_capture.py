"""Bracketed read-only capture, arm-S seeding and the sandbox profile for
#973's production-shaped verification (spec 8.3).

Design record: ``docs/superpowers/specs/2026-12-19-973-codex-quota-history-recovery-design.md``
§8.3. Imports NO ``bin/`` product module.

``capture(live_data_dir, live_codex_home, out_dir) -> CaptureManifest``
    One bracketed capture. On the same read-only connections it records the
    witnesses (journal segment names and sizes; each database's
    ``data_version``, ``user_version`` and Codex physical sequence; the
    rollout manifest of path, size, mtime and SHA-256), copies the segments up
    to their last complete line, each database through the backup API and the
    rollouts, then re-reads every witness and raises ``CaptureMoved`` if any
    changed. It never calls ``journal_high_water()`` (which creates
    ``journal.lock``), opens no file for writing under a live path and takes
    no lock. Opening a WAL database read-only may still create its ``-shm``
    companion when no live process holds one: SQLite needs it to read a WAL
    database, and ``immutable=1`` would skip the WAL and copy stale pages.
``seed_arm_s(scratch_codex_home, plan, *, walk, cache_db) -> SeedReport``
    Arm S's recorded rewrites of current-root rollout lines, one seed at a
    time, each followed by ``walk()`` (the caller's sandboxed
    ``cctally cache-sync --source codex``), each verified to have been read by
    the walk and to have produced its intended outcome.
``sandbox_profile(live_paths) -> str``
    A ``sandbox-exec`` profile that allows everything except reading or
    writing the live Codex home and the live data directory.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
from typing import Callable, Iterable, Mapping, Sequence

try:  # package import under pytest (`tests/helpers` is a package)
    from .quota_recovery_oracle import stored_occurrences
except ImportError:  # pragma: no cover — run as a script
    from quota_recovery_oracle import stored_occurrences  # type: ignore

DATABASES = ("cache.db", "stats.db", "conversations.db")
ROLLOUT_DIRS = ("sessions", "archived_sessions")
ACCOUNT_INPUTS = ("auth.json", "config.toml")
DATA_INPUTS = ("config.json",)
_PHYSICAL_SEQ_KEY = "codex_physical_mutation_seq"


class CaptureMoved(RuntimeError):
    """A witness changed between the bracket's two reads: retake the capture."""

    def __init__(self, changed: Sequence[str]):
        super().__init__("capture moved: " + ", ".join(changed))
        self.changed = tuple(changed)


@dataclasses.dataclass(frozen=True)
class CaptureManifest:
    out_dir: pathlib.Path
    data_dir: pathlib.Path          # the copy: journal/ and the databases
    codex_home: pathlib.Path        # the copy: sessions/, archived_sessions/
    segments: Mapping[str, int]     # live size witnessed
    copied_segments: Mapping[str, int]   # bytes copied (last complete line)
    databases: Mapping[str, tuple]  # name -> (data_version, user_version, seq)
    rollouts: Mapping[str, tuple]   # relpath -> (size, mtime_ns, sha256)

    def to_json(self) -> str:
        return json.dumps({
            "out_dir": str(self.out_dir), "data_dir": str(self.data_dir),
            "codex_home": str(self.codex_home),
            "segments": dict(self.segments),
            "copied_segments": dict(self.copied_segments),
            "databases": {k: list(v) for k, v in self.databases.items()},
            "rollouts": {k: list(v) for k, v in self.rollouts.items()},
        }, indent=2, sort_keys=True)


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _segments(journal_dir: pathlib.Path) -> "dict[str, int]":
    if not journal_dir.is_dir():
        return {}
    return {entry.name: entry.stat().st_size
            for entry in os.scandir(journal_dir)
            if entry.name.endswith(".jsonl") and entry.is_file()
            and entry.name.startswith(("bootstrap-", "observations-"))}


def _rollouts(codex_home: pathlib.Path) -> "dict[str, tuple]":
    out = {}
    for top in ROLLOUT_DIRS:
        base = codex_home / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and (path.name.endswith(".jsonl")
                                   or path.name.endswith(".jsonl.zst")):
                st = path.stat()
                out[str(path.relative_to(codex_home))] = (
                    st.st_size, st.st_mtime_ns, _sha256(path))
    return out


def _db_witness(conn: sqlite3.Connection) -> tuple:
    data_version = conn.execute("PRAGMA data_version").fetchone()[0]
    user_version = conn.execute("PRAGMA user_version").fetchone()[0]
    try:
        row = conn.execute("SELECT value FROM cache_meta WHERE key = ?",
                           (_PHYSICAL_SEQ_KEY,)).fetchone()
        seq = None if row is None else int(row[0])
    except sqlite3.Error:
        seq = None
    return (int(data_version), int(user_version), seq)


def _copy_complete_lines(src: pathlib.Path, dst: pathlib.Path,
                         size: int) -> int:
    with open(src, "rb") as handle:
        data = handle.read(size)
    end = data.rfind(b"\n") + 1
    dst.write_bytes(data[:end])
    return end


def capture(live_data_dir, live_codex_home, out_dir, *,
            between: "Callable[[], None] | None" = None,
            account_inputs: bool = True) -> CaptureManifest:
    """One bracketed read-only capture (spec 8.3 Capture). ``between`` runs
    after the copies and before the witnesses are re-read: the test hook that
    moves a witness mid-capture. ``out_dir`` must be empty or absent and lie
    outside both live paths."""
    live_data = pathlib.Path(live_data_dir).resolve()
    live_home = pathlib.Path(live_codex_home).resolve()
    out = pathlib.Path(out_dir).resolve()
    for live in (live_data, live_home):
        if out == live or live in out.parents or out in live.parents:
            raise ValueError(f"capture target {out} overlaps live {live}")
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"capture target {out} is not empty")
    data_copy, home_copy = out / "data", out / "codex-home"
    (data_copy / "journal").mkdir(parents=True, exist_ok=True)
    home_copy.mkdir(parents=True, exist_ok=True)

    conns: "dict[str, sqlite3.Connection]" = {}
    try:
        for name in DATABASES:
            path = live_data / name
            if path.is_file():
                conns[name] = sqlite3.connect(
                    f"file:{path}?mode=ro", uri=True)
        # Witnesses first: each database's on the connection the copy uses.
        # A read transaction pins one snapshot across witness and backup.
        for conn in conns.values():
            conn.execute("BEGIN")
        databases = {name: _db_witness(conn) for name, conn in conns.items()}
        segments = _segments(live_data / "journal")
        rollouts = _rollouts(live_home)

        copied = {}
        for name, size in segments.items():
            copied[name] = _copy_complete_lines(
                live_data / "journal" / name, data_copy / "journal" / name,
                size)
        for name, conn in conns.items():
            target = sqlite3.connect(str(data_copy / name))
            try:
                conn.backup(target)
            finally:
                target.close()
        for rel in rollouts:
            dst = home_copy / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(live_home / rel, dst)
            shutil.copystat(live_home / rel, dst)
        names = list(DATA_INPUTS)
        for name in names:
            if (live_data / name).is_file():
                shutil.copyfile(live_data / name, data_copy / name)
        if account_inputs:
            for name in ACCOUNT_INPUTS:
                if (live_home / name).is_file():
                    shutil.copyfile(live_home / name, home_copy / name)
        for conn in conns.values():
            conn.execute("COMMIT")

        if between is not None:
            between()

        changed = []
        for name, conn in conns.items():
            if _db_witness(conn) != databases[name]:
                changed.append(f"database {name}")
        if set(_db_names(live_data)) != set(conns):
            changed.append("database set")
        if _segments(live_data / "journal") != segments:
            changed.append("journal segments")
        if _rollouts(live_home) != rollouts:
            changed.append("rollout manifest")
        for rel, (_size, _mtime, sha) in rollouts.items():
            if _sha256(home_copy / rel) != sha:
                changed.append(f"rollout copy {rel}")
        if changed:
            raise CaptureMoved(changed)
    finally:
        for conn in conns.values():
            conn.close()
    manifest = CaptureManifest(
        out_dir=out, data_dir=data_copy, codex_home=home_copy,
        segments=segments, copied_segments=copied, databases=databases,
        rollouts=rollouts)
    (out / "capture-manifest.json").write_text(manifest.to_json())
    return manifest


def _db_names(data_dir: pathlib.Path) -> "list[str]":
    return [name for name in DATABASES if (data_dir / name).is_file()]


# --------------------------------------------------------------------------
# arm S
# --------------------------------------------------------------------------

#: Seed kinds. Each rewrites lines of one rollout in place of the file (a new
#: inode, as Codex rewrites), keeping every rewritten line's byte length,
#: except ``drop``, whose purpose is the offset drift it computes.
SEED_KINDS = ("percent", "chain", "capture", "drop", "cooccupy",
              "contradiction")


@dataclasses.dataclass(frozen=True)
class Seed:
    kind: str
    rollout: str            # path relative to the scratch Codex home
    line: int               # 0-based index of the quota line seeded
    values: tuple = ()      # percent(s) for percent/chain
    source_line: "int | None" = None   # cooccupy/contradiction: another line
    drop_line: "int | None" = None     # drop: the line removed
    capture_shift_seconds: int = 1     # capture: the instant's change


@dataclasses.dataclass
class SeedOutcome:
    seed: Seed
    offsets: "dict[str, int]"   # the seeded line's offsets (before / after)
    read_by_walk: bool
    intended: bool
    detail: str


@dataclasses.dataclass
class SeedReport:
    outcomes: "list[SeedOutcome]"

    @property
    def ok(self) -> bool:
        return all(o.read_by_walk and o.intended for o in self.outcomes)

    def failures(self) -> "list[SeedOutcome]":
        return [o for o in self.outcomes if not (o.read_by_walk and o.intended)]


def _lines(path: pathlib.Path) -> "list[bytes]":
    data = path.read_bytes()
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    return lines


def _offsets(lines: "Sequence[bytes]") -> "list[int]":
    out, offset = [], 0
    for line in lines:
        out.append(offset)
        offset += len(line) + 1
    return out


def _same_length(original: bytes, obj: dict) -> bytes:
    """``obj`` serialized compactly and padded with trailing spaces (JSON
    whitespace) to ``original``'s length; refuses a longer rewrite."""
    new = json.dumps(obj, separators=(",", ":")).encode()
    if len(new) > len(original):
        raise ValueError("a same-length rewrite cannot hold this change")
    return new + b" " * (len(original) - len(new))


def _rewrite(path: pathlib.Path, lines: "Sequence[bytes]") -> None:
    fresh = path.with_name(path.name + ".seed-tmp")
    fresh.write_bytes(b"".join(line + b"\n" for line in lines))
    os.replace(fresh, path)


def _limits(obj: dict) -> dict:
    payload = obj.get("payload") or {}
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    limits = info.get("rate_limits") or payload.get("rate_limits")
    if not isinstance(limits, dict) or not isinstance(
            limits.get("primary"), dict):
        raise ValueError("the seeded line carries no primary quota reading")
    return limits


def _shift(timestamp: str, seconds: int) -> str:
    import datetime as dt
    parsed = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    shifted = (parsed + dt.timedelta(seconds=seconds)).astimezone(
        dt.timezone.utc)
    text = shifted.strftime("%Y-%m-%dT%H:%M:%S")
    if "." in timestamp:
        text += "." + timestamp.split(".", 1)[1].rstrip("Z")[:3]
    return text + "Z"


def _rows(cache_db, path: str) -> "list[tuple]":
    conn = sqlite3.connect(f"file:{cache_db}?mode=ro", uri=True)
    try:
        return conn.execute(
            "SELECT line_offset, used_percent, captured_at_utc "
            "FROM quota_window_snapshots WHERE source = 'codex' "
            "AND source_path = ? AND observed_slot = 'primary' "
            "ORDER BY line_offset", (path,)).fetchall()
    finally:
        conn.close()


def _occurrences(cache_db, path: str) -> "list[tuple]":
    conn = sqlite3.connect(f"file:{cache_db}?mode=ro", uri=True)
    try:
        return sorted(
            ((o["key"][0], o["kind"], o["placement"], o["payload"],
              o["occurrence_id"])
             for o in stored_occurrences(conn) if o["identity"][1] == path),
            key=lambda row: (row[0], row[4]))
    finally:
        conn.close()


def _walked(cache_db, path: pathlib.Path) -> bool:
    """The walk consumed the rewritten file to its end."""
    conn = sqlite3.connect(f"file:{cache_db}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT size_bytes, last_byte_offset FROM codex_session_files "
            "WHERE path = ?", (str(path),)).fetchone()
    finally:
        conn.close()
    size = path.stat().st_size
    return row is not None and int(row[0]) == size and int(row[1]) >= size


def _placed(occurrences, offset, percent, capture=None) -> "set[str]":
    out = set()
    for line_offset, _kind, placement, payload, _oid in occurrences:
        if (line_offset == offset
                and float(payload.get("used_percent")) == float(percent)
                and (capture is None
                     or str(payload.get("captured_at_utc")) == capture)):
            out.add(placement)
    return out


def _iso(timestamp: str) -> str:
    return timestamp.replace("Z", "+00:00")


def seed_arm_s(scratch_codex_home, plan: "Iterable[Seed]", *,
               walk: "Callable[[], object]", cache_db) -> SeedReport:
    """Apply arm S's seeds in order, walking after each generation, and
    verify each one (spec 8.3 Arms). ``walk`` runs the walk over the scratch
    home (never the live one); ``cache_db`` is the store it writes. The
    scratch home must already have been walked once (arm M's first walk)."""
    home = pathlib.Path(scratch_codex_home)
    outcomes = []
    for seed in plan:
        if seed.kind not in SEED_KINDS:
            raise ValueError(f"unknown seed kind {seed.kind!r}")
        path = home / seed.rollout
        lines = _lines(path)
        offsets = _offsets(lines)
        key_offset = offsets[seed.line]
        original = json.loads(lines[seed.line])
        before = _rows(cache_db, str(path))
        walked, intended, detail = True, True, ""
        moved = {"before": key_offset, "after": key_offset}

        def generation(new_obj, *, at=seed.line, base=None):
            nonlocal walked
            current = list(base if base is not None else _lines(path))
            current[at] = _same_length(current[at], new_obj)
            _rewrite(path, current)
            walk()
            walked = walked and _walked(cache_db, path)

        if seed.kind in ("percent", "chain"):
            values = seed.values if seed.kind == "chain" else seed.values[:1]
            if seed.kind == "chain" and len(values) < 4:
                raise ValueError("a five-generation chain names four "
                                 "corrections after the original")
            for value in values:
                obj = json.loads(json.dumps(original))
                _limits(obj)["primary"]["used_percent"] = value
                generation(obj)
                rows = [r for r in _rows(cache_db, str(path))
                        if r[0] == key_offset]
                if [float(r[1]) for r in rows] != [float(value)]:
                    intended = False
                    detail += f"generation {value}: rows {rows}; "
        elif seed.kind == "capture":
            obj = json.loads(json.dumps(original))
            obj["timestamp"] = _shift(original["timestamp"],
                                      seed.capture_shift_seconds)
            generation(obj)
            percent = _limits(obj)["primary"]["used_percent"]
            placed = _placed(_occurrences(cache_db, str(path)), key_offset,
                             percent)
            after = _rows(cache_db, str(path))
            intended = "conflict" in placed and after == before
            detail = f"placements {sorted(placed)}"
        elif seed.kind == "drop":
            if seed.drop_line is None or seed.drop_line >= seed.line:
                raise ValueError("drop removes a line before the reading")
            removed = len(lines[seed.drop_line]) + 1
            moved["after"] = key_offset - removed
            current = [ln for i, ln in enumerate(lines) if i != seed.drop_line]
            _rewrite(path, current)
            walk()
            walked = _walked(cache_db, path)
            after = _rows(cache_db, str(path))
            intended = ([(float(r[1]), r[2]) for r in after]
                        == [(float(r[1]), r[2]) for r in before]
                        and moved["after"] not in {r[0] for r in after})
            detail = (f"reading moved {key_offset} -> {moved['after']}; "
                      f"rows {before} -> {after}")
        elif seed.kind == "cooccupy":
            if seed.source_line is None:
                raise ValueError("cooccupy copies another line's reading")
            donor = json.loads(lines[seed.source_line])
            obj = json.loads(json.dumps(original))
            obj["timestamp"] = donor["timestamp"]
            _limits(obj)["primary"] = dict(_limits(donor)["primary"])
            generation(obj)
            after = _rows(cache_db, str(path))
            at_key = [r for r in after if r[0] == key_offset]
            at_key_before = [r for r in before if r[0] == key_offset]
            intended = at_key == at_key_before and len(after) == len(before)
            detail = f"rows at key {at_key}"
        elif seed.kind == "contradiction":
            if seed.source_line is None or seed.source_line <= seed.line:
                raise ValueError("contradiction rewrites a later line")
            value = seed.values[0]
            corrected = json.loads(json.dumps(original))
            _limits(corrected)["primary"]["used_percent"] = value
            generation(corrected)
            # The original reading again, at the later line Y.
            current = _lines(path)
            later = json.loads(json.dumps(original))
            generation(later, at=seed.source_line, base=current)
            rows = [r for r in _rows(cache_db, str(path))
                    if r[0] == key_offset]
            original_pct = _limits(original)["primary"]["used_percent"]
            placed = _placed(_occurrences(cache_db, str(path)), key_offset,
                             value)
            intended = ([float(r[1]) for r in rows] == [float(original_pct)]
                        and "conflict" in placed)
            detail = f"rows at key {rows}; corrected {sorted(placed)}"
        outcomes.append(SeedOutcome(seed, moved, walked, intended, detail))
    return SeedReport(outcomes)


# --------------------------------------------------------------------------
# sandbox
# --------------------------------------------------------------------------

def _sb_string(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sandbox_profile(live_paths: "Iterable[os.PathLike | str]") -> str:
    """A ``sandbox-exec`` profile denying every read and write under each
    live path (both the given spelling and its resolved one). Run a route as
    ``sandbox-exec -p "$(profile)" <command>``; a denied access fails it."""
    spellings = []
    for raw in live_paths:
        for spelling in {os.path.abspath(str(raw)),
                         os.path.realpath(str(raw))}:
            if spelling not in spellings:
                spellings.append(spelling)
    if not spellings:
        raise ValueError("a sandbox profile needs the live paths it denies")
    rules = "\n".join(
        f"  (subpath {_sb_string(s)})" for s in spellings)
    return ("(version 1)\n(allow default)\n"
            f"(deny file-read* file-write*\n{rules})\n")
