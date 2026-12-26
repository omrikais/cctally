"""Shared #968 fixtures: deterministic Codex rollouts and their zstd twins.

Compression goes through the PRODUCTION resolver, so the suite exercises the
backend cctally itself selects. The authoritative toolchain pins
`backports.zstd`, so a missing backend is a broken toolchain, never a skip.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys

_BIN = pathlib.Path(__file__).resolve().parents[1] / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import _lib_codex_rollout_container as rc  # noqa: E402


def zstd_bytes(data: bytes) -> bytes:
    backend = rc.resolve_zstd_backend()
    assert isinstance(backend, rc.ZstdBackend), (
        "the authoritative toolchain must provide a zstd backend "
        "(tests/requirements-dev.txt pins backports.zstd)")
    return backend.module.compress(data)


def write_rollout(path: pathlib.Path, records) -> list[int]:
    """Write records one JSON object per line; return the offset AFTER each line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    offsets: list[int] = []
    with open(path, "wb") as fh:
        for record in records:
            fh.write(json.dumps(record, separators=(",", ":")).encode("utf-8") + b"\n")
            offsets.append(fh.tell())
    return offsets


def compress_in_place(plain_path: pathlib.Path) -> pathlib.Path:
    """Replace X.jsonl with X.jsonl.zst holding the identical decoded bytes."""
    data = plain_path.read_bytes()
    target = plain_path.with_name(plain_path.name + ".zst")
    target.write_bytes(zstd_bytes(data))
    os.unlink(plain_path)
    return target


def token_records(count: int, *, session_id: str, model: str = "gpt-5",
                  start_minute: int = 2, cwd: str | None = None) -> list[dict]:
    meta = {"id": session_id}
    if cwd is not None:
        meta["cwd"] = cwd
    out = [
        {"timestamp": "2026-07-20T10:00:00.000Z", "type": "session_meta",
         "payload": meta},
        {"timestamp": "2026-07-20T10:00:01.000Z", "type": "turn_context",
         "payload": {"model": model}},
    ]
    cumulative = 0
    for index in range(count):
        cumulative += 100
        minute = start_minute + index
        out.append({
            "timestamp": f"2026-07-20T{10 + minute // 60:02d}:{minute % 60:02d}:00.000Z",
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {
                "last_token_usage": {
                    "input_tokens": 60, "cached_input_tokens": 0,
                    "output_tokens": 40, "reasoning_output_tokens": 0,
                    "total_tokens": 100},
                "total_token_usage": {"total_tokens": cumulative}}},
        })
    return out


def snapshot_tables(conn: sqlite3.Connection, tables, *,
                    exclude_columns=()) -> dict[str, list[tuple]]:
    """Every row of every named table, in rowid order (a ``WITHOUT ROWID``
    table, such as #973's `codex_quota_placements`, in column order), minus
    excluded columns."""
    out: dict[str, list[tuple]] = {}
    excluded = set(exclude_columns)
    for table in tables:
        cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")
                if row[1] not in excluded and f"{table}.{row[1]}" not in excluded]
        if not cols:
            out[table] = []
            continue
        (without_rowid,) = conn.execute(
            "SELECT sql LIKE '%WITHOUT ROWID%' FROM sqlite_master "
            "WHERE type = 'table' AND name = ?", (table,)).fetchone()
        order = ", ".join(cols) if without_rowid else "rowid"
        out[table] = [tuple(r) for r in conn.execute(
            f"SELECT {', '.join(cols)} FROM {table} ORDER BY {order}")]
    return out


def conversation_records(count: int, *, session_id: str, label: str = "a",
                         cwd: str = "/tmp/proj-968",
                         model: str = "gpt-5") -> list[dict]:
    """A rollout that normalizes into conversation messages: session_meta,
    then ``count`` turns of user message, assistant message and token count."""
    base = dt.datetime(2026, 7, 20, 10, 0, tzinfo=dt.timezone.utc)

    def ts(seconds: int) -> str:
        return (base + dt.timedelta(seconds=seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z")

    out = [{"timestamp": ts(0), "type": "session_meta", "payload": {
        "id": session_id, "session_id": session_id, "cwd": cwd,
        "model": model, "source": "cli", "thread_source": "user"}}]
    cumulative = 0
    for index in range(count):
        start = 1 + index * 10
        cumulative += 100
        out.extend([
            {"timestamp": ts(start), "type": "turn_context", "payload": {
                "model": model, "turn_id": f"turn-{label}-{index:04d}"}},
            {"timestamp": ts(start + 1), "type": "response_item", "payload": {
                "type": "message", "role": "user", "phase": "input",
                "content": [{"type": "input_text",
                             "text": f"Prompt {label}{index}"}]}},
            {"timestamp": ts(start + 2), "type": "response_item", "payload": {
                "type": "message", "role": "assistant", "phase": "output",
                "content": [{"type": "output_text",
                             "text": f"Answer {label}{index}"}]}},
            {"timestamp": ts(start + 3), "type": "event_msg", "payload": {
                "type": "token_count", "info": {
                    "last_token_usage": {
                        "input_tokens": 60, "cached_input_tokens": 0,
                        "output_tokens": 40, "reasoning_output_tokens": 0,
                        "total_tokens": 100},
                    "total_token_usage": {"total_tokens": cumulative}}}},
        ])
    return out


# ── #1216 §5.5: selection estates, their observed system calls and faults ──
#
# The compressed census (`codex_census_compressed_containers`) and the ingest
# discovery (`_discover_codex_files_with_roots`) select and identify each
# logical rollout without the replaced code's intermediate objects. They are
# exact only if they make the replaced code's system calls, with the same
# arguments, in the same order. Each estate below is one tree shape; its
# faults are deterministic interleavings, fired by the recorder at a given
# occurrence of a given call and undone after each arm, so both arms of a
# differential observe the same tree with the same injection.

ESTATE_UUID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000"

#: Every estate the census and the discovery differentials run.
SELECTION_CASES = (
    "plain-only", "zst-only", "both-spellings", "archived-with-dated-dir",
    "archived-without-dated-dir", "archive-shadowing",
    "archive-aliases-walked-dir", "symlinked-dated-dir",
    "symlinked-candidate", "unreadable-dir", "two-locations",
    "compressed-mid-pass", "stat-fails-once", "archive-leg-reprobe",
    "final-component-swapped", "dir-resolution-fails",
    "mixed-spelling-alias", "fifo", "dir-at-rollout-name",
)


def estate_name(day: int, tail: int, *, zst: bool = False) -> str:
    """A complete rollout basename dated 2026-07-``day``; ``tail`` orders
    names of one day."""
    uuid = ESTATE_UUID[:-4] + f"{tail:04x}"
    name = f"rollout-2026-07-{day:02d}T10-00-00-{uuid}.jsonl"
    return name + ".zst" if zst else name


class _Fault:
    """Fire ``action`` at the ``nth`` (1-based; 0 = every) recorded ``op`` of
    ``path``. ``action`` is an exception to raise, or ``(do, undo)``."""

    def __init__(self, op, path, nth, action):
        self.op, self.path, self.nth, self.action = op, str(path), nth, action
        self.seen = 0
        self.fired = 0


class SelectionEstate:
    """One Codex tree for the #1216 §5.5 differentials.

    Every path lives under ``base`` (a resolved directory), and the configured
    home is spelled through the symlink ``base/alias -> base/real``, so a
    directory resolution that fails (and falls back to its absolute spelling)
    gives a visibly different identity from one that succeeds."""

    def __init__(self, base: pathlib.Path, case: str):
        self.base = pathlib.Path(os.path.realpath(base))
        self.case = case
        real = self.base / "real"
        real.mkdir(parents=True)
        (self.base / "alias").symlink_to(real)
        self.stash = self.base / "stash"
        self.stash.mkdir()
        self.outside = self.base / "outside"
        self.outside.mkdir()
        self.home = self.base / "alias" / "codex"
        self.sessions = self.home / "sessions"
        self.day = self.sessions / "2026" / "07" / "20"
        self.day.mkdir(parents=True)
        self.archive = self.home / "archived_sessions"
        self.homes = [self.home]
        self.faults: "list[_Fault]" = []
        self.locked: "pathlib.Path | None" = None
        getattr(self, "_" + case.replace("-", "_"))()

    # ── the trees ──
    @staticmethod
    def plain(path: pathlib.Path, body: bytes = b"{}\n") -> pathlib.Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return path

    @staticmethod
    def zst(path: pathlib.Path, body: bytes = b"{}\n") -> pathlib.Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zstd_bytes(body))
        return path

    def _plain_only(self):
        # More logicals than one pacing interval, so a pacer checkpoint
        # falls inside the selection loop.
        for tail in range(1, 140):
            self.plain(self.day / estate_name(20, tail))

    def _zst_only(self):
        self.zst(self.day / estate_name(20, 1, zst=True))

    def _both_spellings(self):
        self.plain(self.day / estate_name(20, 1))
        self.zst(self.day / estate_name(20, 1, zst=True))
        self.zst(self.day / estate_name(20, 2, zst=True))

    def _archived_with_dated_dir(self):
        self.plain(self.day / estate_name(20, 1))
        self.zst(self.archive / estate_name(20, 2, zst=True))
        self.plain(self.archive / estate_name(20, 3))

    def _archived_without_dated_dir(self):
        self.zst(self.archive / estate_name(25, 1, zst=True))
        self.plain(self.archive / estate_name(26, 2))
        self.plain(self.archive / "not-a-rollout.jsonl")

    def _archive_shadowing(self):
        self.plain(self.day / estate_name(20, 1))
        self.zst(self.archive / estate_name(20, 1, zst=True))
        self.zst(self.day / estate_name(20, 2, zst=True))
        self.plain(self.archive / estate_name(20, 2))

    def _archive_aliases_walked_dir(self):
        # Review F1: the archive directory IS a walked dated directory, so a
        # plain rollout there is identified under its name's date, and the
        # archive listing reaches the same file under another logical path.
        self.archive.symlink_to(self.day)
        self.plain(self.day / estate_name(21, 1))
        self.zst(self.day / estate_name(21, 2, zst=True))
        self.zst(self.day / estate_name(20, 3, zst=True))

    def _symlinked_dated_dir(self):
        elsewhere = self.base / "elsewhere"
        self.plain(elsewhere / estate_name(23, 1))
        self.zst(self.archive / estate_name(23, 1, zst=True))
        self.zst(self.archive / estate_name(23, 2, zst=True))
        (self.sessions / "2026" / "07" / "23").symlink_to(elsewhere)
        self.zst(self.day / estate_name(20, 3, zst=True))

    def _symlinked_candidate(self):
        target = self.zst(self.outside / "target.jsonl.zst")
        (self.day / estate_name(20, 1, zst=True)).symlink_to(target)
        (self.day / estate_name(20, 2)).symlink_to(
            self.plain(self.outside / "k.jsonl"))
        (self.day / estate_name(20, 3)).symlink_to(self.outside / "missing.jsonl")

    def _unreadable_dir(self):
        self.locked = self.sessions / "2026" / "08" / "01"
        self.zst(self.locked / "rollout-2026-08-01T10-00-00-"
                 f"{ESTATE_UUID}.jsonl.zst")
        self.zst(self.day / estate_name(20, 1, zst=True))
        self.locked.chmod(0)

    def _two_locations(self):
        second = self.base / "alias" / "codex2"
        second_day = second / "sessions" / "2026" / "07" / "20"
        first = self.zst(self.day / estate_name(20, 1, zst=True))
        self.zst(second_day / estate_name(20, 2, zst=True))
        # The second home's alias of the first home's rollout dedupes against
        # it across locations.
        (second_day / estate_name(20, 3, zst=True)).symlink_to(first)
        self.homes.append(second)

    def _compressed_mid_pass(self):
        # A plain file compressed between the listing and its selection.
        plain = self.plain(self.day / estate_name(20, 1))
        stashed = self.zst(self.stash / (plain.name + ".zst"))
        twin = plain.with_name(plain.name + ".zst")

        def do():
            os.rename(plain, self.stash / plain.name)
            os.rename(stashed, twin)

        def undo():
            os.rename(twin, stashed)
            os.rename(self.stash / plain.name, plain)

        self.faults.append(_Fault("stat", plain, 1, (do, undo)))

    def _stat_fails_once(self):
        plain = self.plain(self.day / estate_name(20, 1))
        self.zst(plain.with_name(plain.name + ".zst"))
        self.faults.append(_Fault("stat", plain, 1, FileNotFoundError(
            2, "injected transient absence", str(plain))))

    def _archive_leg_reprobe(self):
        # Review N1: the dated plain stat fails once while an archived `.zst`
        # exists; the archive leg probes the dated candidates again first.
        plain = self.plain(self.day / estate_name(20, 1))
        self.zst(self.archive / estate_name(20, 1, zst=True))
        self.faults.append(_Fault("stat", plain, 1, OSError(
            5, "injected transient I/O error", str(plain))))

    def _final_component_swapped(self):
        # Review N2: the selected plain file is replaced by a symlink between
        # its selection's stat and its identity's lstat; the link points at
        # a compressed rollout that a later logical selects.
        plain = self.plain(self.day / estate_name(20, 1))
        target = self.zst(self.day / estate_name(20, 2, zst=True))

        def do():
            os.rename(plain, self.stash / plain.name)
            plain.symlink_to(target)

        def undo():
            plain.unlink()
            os.rename(self.stash / plain.name, plain)

        self.faults.append(_Fault("lstat", plain, 1, (do, undo)))

    def _dir_resolution_fails(self):
        # Review N2: one directory's resolution fails while the root's
        # succeeds, so that directory keeps its absolute (alias) spelling.
        other = self.sessions / "2026" / "07" / "21"
        self.zst(other / estate_name(21, 1, zst=True))
        self.plain(other / estate_name(21, 2))
        self.zst(self.day / estate_name(20, 3, zst=True))
        self.faults.append(_Fault("resolve", other, 0, OSError(
            5, "injected resolution failure", str(other))))

    def _mixed_spelling_alias(self):
        # Review R6: a selected plain `a.jsonl` resolving through a symlink to
        # `b.jsonl.zst` has the identity `b.jsonl`, so the competing
        # compressed selection of `b` deduplicates against it.
        target = self.zst(self.day / estate_name(20, 2, zst=True))
        (self.day / estate_name(20, 1)).symlink_to(target.name)
        self.zst(self.day / estate_name(20, 3, zst=True))

    def _fifo(self):
        os.mkfifo(self.day / estate_name(20, 1))
        self.zst(self.day / estate_name(20, 1, zst=True))
        os.mkfifo(self.day / estate_name(20, 2))

    def _dir_at_rollout_name(self):
        inner = self.day / estate_name(20, 1)
        self.plain(inner / "inner.jsonl")
        self.zst(self.archive / estate_name(20, 1, zst=True))
        (self.day / estate_name(20, 2)).mkdir()

    # ── observation ──
    @property
    def codex_home(self) -> str:
        return ",".join(str(home) for home in self.homes)

    def restore(self):
        if self.locked is not None:
            self.locked.chmod(0o700)

    def covers(self, text: str) -> bool:
        base = str(self.base)
        return text == base or text.startswith(base + os.sep)

    def fire(self, op: str, text: str) -> None:
        for fault in self.faults:
            if fault.op != op or fault.path != text:
                continue
            fault.seen += 1
            if fault.nth and fault.seen != fault.nth:
                continue
            fault.fired += 1
            if isinstance(fault.action, BaseException):
                raise fault.action
            fault.action[0]()
            self._undo.append(fault.action[1])

    def observe(self, monkeypatch, run, *, pacer, counters, on_call=None):
        """Run ``run()`` once with every faults' state reset, recording each
        ``os.stat``, ``os.lstat``, ``os.readlink``, ``os.scandir``,
        ``os.path.realpath`` and ``Path.resolve`` under ``base`` and each
        pacer checkpoint, in order. Returns ``(value, calls, counter delta,
        fired)``; every injected change is undone before returning."""
        for fault in self.faults:
            fault.seen = fault.fired = 0
        self._undo = []
        calls: list = []

        def wrap(name, real):
            def call(path=".", *args, **kwargs):
                text = (os.fsdecode(path)
                        if isinstance(path, (str, bytes, os.PathLike)) else None)
                if text is not None and self.covers(text):
                    calls.append((name, text, tuple(sorted(kwargs.items()))))
                    self.fire(name, text)
                return real(path, *args, **kwargs)
            return call

        real_resolve = pathlib.Path.resolve

        def resolve(path_self, strict=False):
            text = str(path_self)
            if self.covers(text):
                calls.append(("resolve", text, strict))
                self.fire("resolve", text)
            return real_resolve(path_self, strict=strict)

        real_pace = pacer.auto_pace

        def pace(*args, **kwargs):
            calls.append(("pace",))
            return real_pace(*args, **kwargs)

        before = counters.snapshot()
        try:
            with monkeypatch.context() as m:
                for name in ("stat", "lstat", "readlink", "scandir"):
                    m.setattr(os, name, wrap(name, getattr(os, name)))
                m.setattr(os.path, "realpath",
                          wrap("realpath", os.path.realpath))
                m.setattr(pathlib.Path, "resolve", resolve)
                m.setattr(pacer, "auto_pace", pace)
                if on_call is not None:
                    on_call(m, calls)
                value = run()
        finally:
            for undo in reversed(self._undo):
                undo()
        after = counters.snapshot()
        delta = {}
        for name, bucket in after.items():
            moved = {key: count - before.get(name, {}).get(key, 0)
                     for key, count in bucket.items()
                     if count != before.get(name, {}).get(key, 0)}
            if moved:
                delta[name] = moved
        return value, calls, delta, [fault.fired for fault in self.faults]
