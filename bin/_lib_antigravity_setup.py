"""`cctally setup --antigravity`: agy's status-line registration (#1145 S2 §6.13).

Setup registers the status-line receiver (``_lib_antigravity_statusline.py``)
as agy's ``statusLine`` command in ``~/.gemini/antigravity-cli/settings.json``
— the only write cctally makes under ``~/.gemini`` — and removes it again so
that, without other edits, the file returns to its pre-image byte for byte.

* ``T`` is the realpath of that settings file and ``D_T`` its directory. Every
  mutating run holds a ``flock`` on an fd of ``D_T``, so every cctally data
  directory serializes on the physical target.
* ``<data dir>/antigravity-setup/manifest.json`` (``0600``, atomic replace)
  records the registration, the target, the managed command, the pre- and
  post-image identities and the splice. Its states are ``pending-install``,
  ``committed``, ``draining``, ``pending-uninstall`` and ``removed``. Only a
  mutating run resolves an unfinished state; status and the dry run classify.
* The install edits one top-level member through a byte splice and records it;
  uninstall first closes publication (exclusive ``publish.lock``, manifest
  ``draining``), drains the quota spool through the worker's quota leg, then
  reverses the splice — byte for byte when the file still equals the
  post-image, else separator-aware with a parsed-equality check.
* Ownership of the installed member (uninstall, committed status and the
  reinstall no-op) is one exact parsed-value match against the recorded
  value (amendment A2): agy re-serializes the whole file when it persists a
  setting (its trust prompt, say), which reformats the value without
  changing it.

This module never imports ``bin/cctally``; the quota leg is imported lazily for
the uninstall drain only.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import fcntl
import hashlib
import json
import os
import pathlib
import re
import secrets
import shlex
import sys
import time

import _lib_antigravity_paths as P
import _lib_antigravity_quota as Q


RECEIVER_MODULE = "_lib_antigravity_statusline.py"
SETTINGS_NAME = "settings.json"
MANIFEST_VERSION = 1
#: Exclusive ``publish.lock`` bound for closing publication (§6.13 step 1).
CLOSE_PUBLICATION_S = 5.0
#: Drain bound (§6.13 step 2).
DRAIN_S = 60.0
#: Writer-lock bound on ``D_T``.
WRITER_LOCK_S = 10.0
#: The settings file is small; anything larger is refused unread.
SETTINGS_LIMIT = 1 << 20
#: The indent used when the object has no member to copy one from.
DEFAULT_INDENT = "  "

STATUS_VALUES = ("not_installed", "installed", "installed_chaining", "managed_elsewhere",
                 "drifted", "pending", "unavailable", "receiver_missing")

# Appendix C wording.
HINT_LINE = ("agy found: run cctally setup --antigravity to record Antigravity quota "
             "from its status line.")
QUIESCENCE_NOTE = ("Close running agy sessions first: agy may rewrite its settings while "
                   "cctally edits them.")
DRIFT_MESSAGE = ("agy's status-line setting changed since cctally read it; close agy "
                 "sessions and re-run.")
FOREIGN_MESSAGE = ("agy's status line is already managed by cctally from another data "
                   "directory; uninstall it there first.")
RECEIVER_MISSING_MESSAGE = ("cctally's registered Antigravity status-line receiver no longer "
                            "exists; run cctally setup --antigravity --uninstall, then "
                            "cctally setup --antigravity.")
INVALID_SETTINGS_MESSAGE = ("agy's settings file is not one JSON object; cctally left it "
                            "unchanged (%s).")
TOO_LARGE_MESSAGE = ("agy's settings file is larger than 1 MiB; cctally left it "
                     "unchanged.")

#: Test seam for the recovery cases: called with a step name at each commit
#: point of a mutating run; a test sets it to raise there (a simulated crash).
_CRASH_HOOK = None


def _crash_point(step: str) -> None:
    if _CRASH_HOOK is not None:
        _CRASH_HOOK(step)


# ── results ───────────────────────────────────────────────────────────────

@dataclasses.dataclass
class Splice:
    """An install splice: the new document and the record that reverses it."""

    new_bytes: bytes
    record: dict


@dataclasses.dataclass
class Drifted:
    """The current document no longer carries what setup installed."""

    reason: str


@dataclasses.dataclass
class SetupStatus:
    status: str
    target: "str | None" = None
    manifest_state: "str | None" = None
    registration_id: "str | None" = None
    chaining: bool = False
    inferred: "str | None" = None
    reason: "str | None" = None

    def as_json(self) -> dict:
        return {"status": self.status, "target": self.target,
                "manifest_state": self.manifest_state,
                "registration_id": self.registration_id, "chaining": self.chaining,
                "inferred": self.inferred, "reason": self.reason}


@dataclasses.dataclass
class SetupPlan:
    status: SetupStatus
    action: str                     # install | none | refuse
    splice: "str | None" = None     # replace | insert | create
    chaining: bool = False
    command: "str | None" = None
    reason: "str | None" = None

    def as_json(self) -> dict:
        return dict(self.status.as_json(), action=self.action, splice=self.splice,
                    planned_chaining=self.chaining, command=self.command,
                    plan_reason=self.reason)


@dataclasses.dataclass
class SetupResult:
    exit_code: int
    status: str
    action: str
    lines: list
    detail: dict

    def as_json(self) -> dict:
        return dict(self.detail, status=self.status, action=self.action)


class _Refusal(Exception):
    def __init__(self, exit_code: int, status: str, message: str, reason: str):
        super().__init__(message)
        self.exit_code, self.status, self.message, self.reason = (
            exit_code, status, message, reason)


class SettingsTooLarge(ValueError):
    """agy's settings file is over ``SETTINGS_LIMIT``."""


# ── the JSON object tokenizer ─────────────────────────────────────────────

_WS = " \t\n\r"


@dataclasses.dataclass
class _Member:
    key: str
    key_start: int
    value_start: int
    value_end: int


@dataclasses.dataclass
class _Doc:
    text: str
    open_brace: int
    close_brace: int
    members: list
    obj: dict

    def member(self, key: str) -> "_Member | None":
        for m in self.members:
            if m.key == key:
                return m
        return None


def _skip_ws(text: str, i: int) -> int:
    while i < len(text) and text[i] in _WS:
        i += 1
    return i


def _tokenize(doc_bytes: bytes) -> _Doc:
    """One top-level JSON object with its members' character spans.

    Raises ValueError on invalid JSON, a non-object, or a duplicate
    top-level key."""
    text = doc_bytes.decode("utf-8")
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("not an object")
    decoder = json.JSONDecoder()
    i = _skip_ws(text, 0)
    if i >= len(text) or text[i] != "{":
        raise ValueError("not an object")
    open_brace = i
    i = _skip_ws(text, i + 1)
    members, seen = [], set()
    if text[i] == "}":
        close = i
    else:
        while True:
            if text[i] != '"':
                raise ValueError("expected a key")
            key_start = i
            key, i = json.decoder.scanstring(text, i + 1)
            i = _skip_ws(text, i)
            if text[i] != ":":
                raise ValueError("expected ':'")
            i = _skip_ws(text, i + 1)
            _value, end = decoder.raw_decode(text, i)
            if key in seen:
                raise ValueError("duplicate key %r" % key)
            seen.add(key)
            members.append(_Member(key, key_start, i, end))
            i = _skip_ws(text, end)
            if text[i] == ",":
                i = _skip_ws(text, i + 1)
                continue
            if text[i] == "}":
                close = i
                break
            raise ValueError("expected ',' or '}'")
    if _skip_ws(text, close + 1) != len(text):
        raise ValueError("trailing data")
    return _Doc(text, open_brace, close, members, obj)


def _line_indent(text: str, pos: int) -> "str | None":
    """The whitespace between the last newline before ``pos`` and ``pos``,
    or None when the member does not start its own line."""
    start = text.rfind("\n", 0, pos) + 1
    run = text[start:pos]
    return run if start > 0 and run.strip(" \t") == "" else None


# ── the exact parsed-value matcher (amendment A2) ─────────────────────────

INSTALLED_MISMATCH = "statusLine is not the value cctally installed"


def _unique_pairs(pairs) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key %r" % key)
        out[key] = value
    return out


def _refuse_constant(name: str):
    raise ValueError("non-standard constant %s" % name)


def _parse_exact(text: str):
    """One JSON value with every number a ``Decimal`` (no rounding), refusing
    duplicate keys at any depth and the non-standard constants."""
    return json.loads(text, object_pairs_hook=_unique_pairs, parse_float=decimal.Decimal,
                      parse_int=decimal.Decimal, parse_constant=_refuse_constant)


def _same_value(a, b) -> bool:
    """Exact equality of two ``_parse_exact`` values: key order is ignored,
    array order is kept, strings compare decoded, a boolean never equals a
    number, and numbers compare by exact value."""
    if isinstance(a, dict) or isinstance(b, dict):
        return (isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys()
                and all(_same_value(a[k], b[k]) for k in a))
    if isinstance(a, list) or isinstance(b, list):
        return (isinstance(a, list) and isinstance(b, list) and len(a) == len(b)
                and all(_same_value(x, y) for x, y in zip(a, b)))
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, decimal.Decimal) and isinstance(b, decimal.Decimal):
        return a == b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    return a is None and b is None


def _installed_mismatch(doc: "_Doc | None", manifest: dict) -> "str | None":
    """None when the document's top-level ``statusLine`` value is exactly the
    value setup recorded in ``manifest.splice.value``; else the reason."""
    member = doc.member("statusLine") if doc is not None else None
    if member is None:
        return "statusLine is missing"
    recorded = (manifest.get("splice") or {}).get("value")
    if not isinstance(recorded, str):
        return "the manifest records no installed statusLine value"
    try:
        current = _parse_exact(doc.text[member.value_start:member.value_end])
        installed = _parse_exact(recorded)
    except (ValueError, RecursionError) as exc:
        return "statusLine is not one exact JSON value (%s)" % exc
    return None if _same_value(current, installed) else INSTALLED_MISMATCH


# ── splices ───────────────────────────────────────────────────────────────

def splice_install(doc_bytes: "bytes | None", value_text: str) -> Splice:
    """Install ``value_text`` as the top-level ``statusLine`` value.

    ``doc_bytes`` None is an absent file. Raises ValueError on invalid JSON
    or duplicate top-level keys."""
    if doc_bytes is None:
        text = '{"statusLine": %s}\n' % value_text
        return Splice(text.encode("utf-8"),
                      {"kind": "create", "offset": 0, "original": None,
                       "inserted": text, "value": value_text})
    doc = _tokenize(doc_bytes)
    text = doc.text
    member = doc.member("statusLine")
    if member is not None:
        original = text[member.value_start:member.value_end]
        new = text[:member.value_start] + value_text + text[member.value_end:]
        record = {"kind": "replace", "offset": member.value_start,
                  "original": original, "inserted": value_text, "value": value_text}
    elif doc.members:
        last = doc.members[-1]
        indent = _line_indent(text, last.key_start)
        inserted = ",\n%s\"statusLine\": %s" % (DEFAULT_INDENT if indent is None else indent,
                                                value_text)
        new = text[:last.value_end] + inserted + text[last.value_end:]
        record = {"kind": "insert", "offset": last.value_end, "original": None,
                  "inserted": inserted, "value": value_text}
    else:
        inserted = "\n%s\"statusLine\": %s\n" % (DEFAULT_INDENT, value_text)
        new = text[:doc.open_brace + 1] + inserted + text[doc.open_brace + 1:]
        record = {"kind": "insert", "offset": doc.open_brace + 1, "original": None,
                  "inserted": inserted, "value": value_text}
    return Splice(new.encode("utf-8"), record)


def _sha(data: "bytes | None") -> "str | None":
    return None if data is None else hashlib.sha256(data).hexdigest()


def inverse_splice(doc_bytes: "bytes | None", manifest: dict) -> "bytes | None | Drifted":
    """The document with setup's ``statusLine`` edit reversed.

    Returns the restored bytes, None when the file should be removed (a file
    setup created that still equals its post-image), or ``Drifted``."""
    record = manifest.get("splice") or {}
    kind = record.get("kind")
    if doc_bytes is None:
        return Drifted("settings file is missing")
    try:
        text = doc_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return Drifted("settings file is not UTF-8")
    if _sha(doc_bytes) == manifest.get("post_sha256"):
        # Byte inverse of the recorded splice.
        if kind == "create":
            return None
        offset, inserted = int(record["offset"]), record["inserted"]
        if text[offset:offset + len(inserted)] != inserted:
            return Drifted("recorded splice not found")
        restored = record["original"] if kind == "replace" else ""
        return (text[:offset] + restored + text[offset + len(inserted):]).encode("utf-8")
    try:
        doc = _tokenize(doc_bytes)
    except (ValueError, UnicodeDecodeError) as exc:
        return Drifted("settings file is not one JSON object (%s)" % exc)
    mismatch = _installed_mismatch(doc, manifest)
    if mismatch is not None:
        return Drifted(mismatch)
    # The original value text goes back verbatim into the current value's
    # span (another program's layout around it is kept as it is).
    member = doc.member("statusLine")
    expected = dict(doc.obj)
    if kind == "replace":
        new = (text[:member.value_start] + record["original"] + text[member.value_end:])
        expected["statusLine"] = json.loads(record["original"])
    else:
        del expected["statusLine"]
        index = doc.members.index(member)
        if index > 0:
            # Not the first member: the comma before it, from the previous value.
            new = text[:doc.members[index - 1].value_end] + text[member.value_end:]
        elif index + 1 < len(doc.members):
            # First of several: the comma after it, up to the next key.
            new = text[:member.key_start] + text[doc.members[index + 1].key_start:]
        else:
            # The sole member: no comma; the object's interior goes with it.
            new = text[:doc.open_brace + 1] + text[doc.close_brace:]
    try:
        if json.loads(new) != expected:
            return Drifted("the reversed document does not parse to the expected object")
    except ValueError:
        return Drifted("the reversed document does not parse")
    return new.encode("utf-8")


# ── paths, the registered command and ownership ───────────────────────────

def _target(home) -> pathlib.Path:
    return pathlib.Path(os.path.realpath(os.path.join(P.cli_root(home), SETTINGS_NAME)))


def lib_dir() -> str:
    """The directory of the installed ``cctally``'s realpath, mapped from a
    versioned brew ``Cellar`` to its stable ``opt`` path when that resolves to
    the same directory (spec §6.1)."""
    here = os.path.dirname(os.path.realpath(__file__))
    match = re.match(r"^(.*)/Cellar/cctally/[^/]+/(libexec/bin)$", here)
    if match:
        candidate = os.path.join(match.group(1), "opt", "cctally", match.group(2))
        if os.path.realpath(candidate) == here:
            return candidate
    return here


def managed_command(*, interpreter: str, libdir: str, registration: str, data_dir: str,
                    chain: "str | None") -> str:
    parts = [shlex.quote(interpreter), shlex.quote(os.path.join(libdir, RECEIVER_MODULE)),
             "--registration", shlex.quote(registration), "--data-dir",
             shlex.quote(data_dir)]
    if chain is not None:
        parts += ["--chain", shlex.quote(chain)]
    return " ".join(parts)


def managed_registration(command) -> "str | None":
    """The registration of a cctally-managed command (it invokes the
    receiver with ``--registration``), else None."""
    if not isinstance(command, str):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not any(t.endswith("/" + RECEIVER_MODULE) or t == RECEIVER_MODULE for t in tokens):
        return None
    for index, token in enumerate(tokens):
        if token == "--registration" and index + 1 < len(tokens):
            return tokens[index + 1]
        if token.startswith("--registration="):
            return token.split("=", 1)[1]
    return None


def registered_data_dirs(home) -> "list[tuple[str, str]]":
    """``(setup flag, data folder)`` of every receiver that agy starts now. Agy
    starts it directly, so it keeps writing to the folder that setup saw (#1001).
    A settings file that cannot be read names none."""
    found = []

    def add(flag, command):
        if managed_registration(command) is None:
            return
        tokens = shlex.split(command)
        for index, token in enumerate(tokens):
            path = (tokens[index + 1] if token == "--data-dir" and index + 1 < len(tokens)
                    else token.split("=", 1)[1] if token.startswith("--data-dir=") else None)
            if path and (flag, path) not in found:
                found.append((flag, path))

    try:
        doc = json.loads(_read_target(_target(home)) or b"{}")
        add("--antigravity", (_status_line(doc) or {}).get("command"))
    except (OSError, ValueError, SettingsTooLarge):
        pass
    try:
        entry = _parse_hooks_doc(_read_target(_hooks_target(home))).get(HOOKS_ENTRY_NAME)
        for event in HOOKS_EVENTS:
            for handler in entry.get(event) or ():
                add("--antigravity-hooks", handler.get("command"))
    except (OSError, ValueError, AttributeError, TypeError, SettingsTooLarge):
        pass
    return found


def _status_line(obj) -> "dict | None":
    value = obj.get("statusLine") if isinstance(obj, dict) else None
    return value if isinstance(value, dict) else None


def _read_target(target: pathlib.Path) -> "bytes | None":
    """The settings bytes, or None when the file does not exist."""
    try:
        fd = os.open(target, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > SETTINGS_LIMIT:
                raise SettingsTooLarge("settings file larger than 1 MiB")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _manifest(data_dir) -> "dict | None":
    obj = P.read_json_file(P.manifest_path(data_dir))
    return obj if isinstance(obj, dict) else None


def _write_manifest(data_dir, manifest: dict) -> None:
    path = P.manifest_path(data_dir)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    P.atomic_write_json(path, manifest)


def _fsync_dir(directory) -> None:
    fd = os.open(os.fspath(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── status, read-only ─────────────────────────────────────────────────────

def _pending_outcome(manifest: dict, current: "bytes | None") -> str:
    state = manifest.get("state")
    if state == "draining":
        return "resume_drain"
    digest = _sha(current)
    if digest == manifest.get("post_sha256"):
        return "finish"
    if digest == manifest.get("pre_sha256"):
        return "abort"
    return "drifted"


def _receiver_exists(manifest: dict) -> bool:
    """Whether the registered interpreter and receiver module still exist."""
    return (os.path.exists(manifest.get("interpreter") or "")
            and os.path.exists(os.path.join(manifest.get("lib_dir") or "", RECEIVER_MODULE)))


def antigravity_setup_status(data_dir, home) -> SetupStatus:
    """Classify the registration; reads only, writes nothing anywhere."""
    root = P.cli_root(home)
    target = _target(home)
    if not os.path.isdir(root) or not os.path.isdir(target.parent):
        return SetupStatus("unavailable", reason="agy CLI root not found")
    manifest = _manifest(data_dir) or {}
    state = manifest.get("state")
    try:
        current = _read_target(target)
    except (OSError, ValueError) as exc:
        return SetupStatus("drifted", str(target), state, manifest.get("registration_id"),
                           reason="settings unreadable (%s)" % exc)
    base = SetupStatus("not_installed", str(target), state, manifest.get("registration_id"))
    if state in ("pending-install", "pending-uninstall", "draining"):
        base.status = "pending"
        base.inferred = _pending_outcome(manifest, current)
        return base
    try:
        doc = _tokenize(current) if current is not None else None
    except (ValueError, UnicodeDecodeError) as exc:
        doc = None
        if state == "committed":
            base.status, base.reason = "drifted", "settings not one JSON object (%s)" % exc
            return base
    line = _status_line(doc.obj) if doc is not None else None
    owner = managed_registration(line.get("command")) if line else None
    mine = manifest.get("registration_id") if state == "committed" else None
    if owner is not None and owner != mine:
        base.status = "managed_elsewhere"
        return base
    if state != "committed":
        return base
    mismatch = _installed_mismatch(doc, manifest)
    if mismatch is not None:
        base.status, base.reason = "drifted", mismatch
        return base
    if not _receiver_exists(manifest):
        base.status = "receiver_missing"
        return base
    base.chaining = manifest.get("chain") is not None
    base.status = "installed_chaining" if base.chaining else "installed"
    return base


def plain_setup_hint(data_dir, home) -> "str | None":
    """The hint for plain ``cctally setup``: agy's CLI root exists and its
    status line carries no cctally-managed entry."""
    if not os.path.isdir(P.cli_root(home)):
        return None
    try:
        current = _read_target(_target(home))
        obj = json.loads(current) if current is not None else {}
    except (OSError, ValueError, RecursionError):
        return None
    line = _status_line(obj)
    if line is not None and managed_registration(line.get("command")) is not None:
        return None
    return HINT_LINE


# ── planning ──────────────────────────────────────────────────────────────

def _plan_value(line, raw_member_present: bool, *, registration: str, data_dir: str,
                interpreter: str, libdir: str) -> "tuple[str, str | None]":
    """``(value_text, chain)`` for the install. Raises ``_Refusal`` for an
    enabled member setup cannot chain."""
    chain = None
    if raw_member_present and line is None:
        raise _Refusal(2, "not_installed",
                       "agy's statusLine is not a command entry; cctally left it unchanged.",
                       "unsupported_statusline")
    enabled = line is not None and line.get("enabled", True) is not False
    if enabled:
        command = line.get("command")
        if line.get("type") != "command" or not isinstance(command, str) or not command:
            raise _Refusal(2, "not_installed",
                           "agy's statusLine is not a command entry; cctally left it "
                           "unchanged.", "unsupported_statusline")
        chain = command
    managed = managed_command(interpreter=interpreter, libdir=libdir,
                              registration=registration, data_dir=data_dir, chain=chain)
    value = {"type": "command", "command": managed}
    if chain is not None:
        for key in ("padding", "stack_with_default"):
            if key in line:
                value[key] = line[key]
    else:
        value["stack_with_default"] = True
    return json.dumps(value), chain


def antigravity_setup_plan(data_dir, home) -> SetupPlan:
    """The dry run: what an install would do. Reads only."""
    status = antigravity_setup_status(data_dir, home)
    if status.status in ("installed", "installed_chaining"):
        return SetupPlan(status, "none")
    if status.status in ("unavailable", "managed_elsewhere", "drifted", "receiver_missing"):
        return SetupPlan(status, "refuse", reason=status.status)
    if status.status == "pending":
        return SetupPlan(status, "install", reason="resolve %s first" % status.inferred)
    target = _target(home)
    try:
        current = _read_target(target)
        doc = _tokenize(current) if current is not None else None
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return SetupPlan(status, "refuse", reason="invalid settings (%s)" % exc)
    raw = doc.obj.get("statusLine") if doc is not None else None
    try:
        value, chain = _plan_value(
            _status_line(doc.obj) if doc is not None else None,
            doc is not None and "statusLine" in doc.obj,
            registration="<new>", data_dir=os.fspath(data_dir),
            interpreter=sys.executable, libdir=lib_dir())
    except _Refusal as exc:
        return SetupPlan(status, "refuse", reason=exc.reason)
    kind = ("create" if doc is None else "replace" if raw is not None or
            "statusLine" in doc.obj else "insert")
    return SetupPlan(status, "install", splice=kind, chaining=chain is not None,
                     command=json.loads(value)["command"])


# ── mutating runs ─────────────────────────────────────────────────────────

class _WriterLock:
    """``flock`` on an fd of ``D_T``, so every data directory serializes on
    the physical target."""

    def __init__(self, directory: pathlib.Path):
        self.fd = os.open(directory, os.O_RDONLY | os.O_CLOEXEC)

    def acquire(self, timeout_s: float) -> bool:
        return P.flock_wait(self.fd, exclusive=True, timeout_s=timeout_s)

    def close(self) -> None:
        os.close(self.fd)


def _replace_target(target: pathlib.Path, new: "bytes | None", expected: "bytes | None",
                    mode: "int | None") -> None:
    """Steps 2–4 of the install sequence: temp file in ``D_T`` and fsync,
    re-read and compare with the expected pre-image (``_Refusal`` drifted),
    then ``os.replace`` (or unlink for None) and fsync ``D_T``."""
    directory = target.parent
    tmp = None
    if new is not None:
        tmp = directory / (".%s.cctally-%d-%s.tmp" % (target.name, os.getpid(),
                                                     secrets.token_hex(4)))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                     0o600 if mode is None else (mode & 0o7777))
        try:
            if mode is not None:
                os.fchmod(fd, mode & 0o7777)
            view = memoryview(new)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
    try:
        if (os.path.realpath(target) != os.fspath(target)
                or _read_target(target) != expected):
            raise _Refusal(2, "drifted", DRIFT_MESSAGE, "changed_during_write")
        if new is None:
            os.unlink(target)
        else:
            os.replace(tmp, target)
            tmp = None
        _fsync_dir(directory)
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _backup(data_dir, current: bytes) -> str:
    directory = P.manifest_path(data_dir).parent
    directory.mkdir(mode=0o700, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / ("settings.json.%s.bak" % stamp)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(current)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return str(path)


def _resolve_pending(data_dir, target: pathlib.Path, manifest: dict) -> dict:
    """Resolve ``pending-install`` / ``pending-uninstall`` by hashes: the
    post-image finishes, the pre-image aborts, anything else is drifted."""
    outcome = _pending_outcome(manifest, _read_target(target))
    state = manifest["state"]
    if outcome == "drifted":
        raise _Refusal(2, "drifted", DRIFT_MESSAGE, "pending_drifted")
    if state == "pending-install":
        if outcome == "finish":
            manifest = dict(manifest, state="committed", updated_at=_now())
        else:
            manifest = dict(manifest, state="removed", updated_at=_now())
    else:
        if outcome == "finish":
            manifest = dict(manifest, state="removed", updated_at=_now())
        else:
            # Restore the install's identity: the uninstall resumes.
            manifest = dict(manifest, state="draining", updated_at=_now(),
                            pre_sha256=manifest.get("install_pre_sha256"),
                            post_sha256=manifest.get("install_post_sha256"))
    _write_manifest(data_dir, manifest)
    return manifest


def _close_publication(data_dir, manifest: dict) -> dict:
    """Uninstall step 1: ``draining`` under exclusive ``publish.lock``."""
    base = P.ensure_state_dir(data_dir)
    fd = P.open_lock(base / P.PUBLISH_LOCK)
    try:
        if not P.flock_wait(fd, exclusive=True, timeout_s=CLOSE_PUBLICATION_S):
            raise _Refusal(3, "pending", "A status-line publication is still running; "
                           "re-run cctally setup --antigravity --uninstall.",
                           "publication_busy")
        manifest = dict(manifest, state="draining", updated_at=_now())
        _write_manifest(data_dir, manifest)
    finally:
        os.close(fd)
    _crash_point("uninstall:after_draining")
    return manifest


def _receipt_files(directory: pathlib.Path) -> "list[str]":
    try:
        return sorted(n for n in os.listdir(directory)
                      if n.endswith(".json") and not n.startswith("."))
    except OSError:
        return []


def _drain(data_dir, *, budget_s: float = DRAIN_S) -> "tuple[bool, int]":
    """Uninstall step 2: repeat the quota leg under ``quota.lease`` until
    ``spool/`` and ``spool/appended/`` are empty and the fold covers
    ``appended_through``. Returns ``(done, backlog)``."""
    import _cctally_antigravity_quota as AQ
    base = P.state_dir(data_dir)
    deadline = time.monotonic() + budget_s

    def backlog() -> int:
        return len(_receipt_files(base / P.SPOOL)) + len(_receipt_files(base / P.APPENDED))

    if not base.is_dir():
        return True, 0
    while time.monotonic() < deadline:
        lease = P.open_lock(base / P.QUOTA_LEASE)
        try:
            if not P.flock_wait(lease, exclusive=True,
                                timeout_s=max(0.0, deadline - time.monotonic())):
                break
            result = AQ.quota_leg(data_dir, deadline_mono=deadline, settle=True)
        finally:
            os.close(lease)
        appended = P.coordinate(P.read_state(data_dir).get("appended_through"))
        covered = appended is None or (result.applied_through is not None
                                       and result.applied_through >= appended)
        if backlog() == 0 and covered:
            return True, 0
        if not result.progressed:
            time.sleep(0.2)
    return False, backlog()


def _uninstall_locked(data_dir, home, target: pathlib.Path, manifest: dict) -> SetupResult:
    """Steps 1–4 of uninstall, holding the writer lock."""
    if manifest.get("state") == "committed":
        manifest = _close_publication(data_dir, manifest)
    done, backlog = _drain(data_dir)
    if not done:
        raise _Refusal(3, "pending",
                       "Could not finish recording %d pending Antigravity quota receipt(s) "
                       "within %d s; re-run cctally setup --antigravity --uninstall."
                       % (backlog, int(DRAIN_S)), "drain_incomplete")
    current = _read_target(target)
    restored = inverse_splice(current, manifest)
    if isinstance(restored, Drifted):
        raise _Refusal(2, "drifted", DRIFT_MESSAGE, restored.reason)
    record = manifest.get("splice") or {}
    if restored is None and not manifest.get("created_file"):
        raise _Refusal(2, "drifted", DRIFT_MESSAGE, "unexpected_removal")
    mode = None
    if current is not None:
        mode = os.stat(target).st_mode
    manifest = dict(manifest, state="pending-uninstall", updated_at=_now(),
                    install_pre_sha256=manifest.get("pre_sha256"),
                    install_post_sha256=manifest.get("post_sha256"),
                    pre_sha256=_sha(current), post_sha256=_sha(restored))
    _write_manifest(data_dir, manifest)
    _crash_point("uninstall:after_pending")
    _replace_target(target, restored, current, mode)
    _crash_point("uninstall:after_replace")
    manifest = dict(manifest, state="removed", updated_at=_now())
    _write_manifest(data_dir, manifest)
    action = "removed_file" if restored is None else (
        "restored" if record.get("kind") == "replace" else "removed")
    return SetupResult(0, "not_installed", action,
                       ["Removed cctally's Antigravity status line from %s." % target],
                       {"target": str(target), "registration_id":
                        manifest.get("registration_id")})


def _install_locked(data_dir, home, target: pathlib.Path, manifest: "dict | None"
                    ) -> SetupResult:
    current = _read_target(target)
    try:
        doc = _tokenize(current) if current is not None else None
    except (ValueError, UnicodeDecodeError) as exc:
        raise _Refusal(2, "not_installed", INVALID_SETTINGS_MESSAGE % exc,
                       "invalid_settings")
    line = _status_line(doc.obj) if doc is not None else None
    owner = managed_registration(line.get("command")) if line else None
    mine = (manifest or {}).get("registration_id") \
        if (manifest or {}).get("state") == "committed" else None
    if owner is not None and owner != mine:
        raise _Refusal(2, "managed_elsewhere", FOREIGN_MESSAGE, "managed_elsewhere")
    if mine is not None:
        if _installed_mismatch(doc, manifest) is None:
            if not _receiver_exists(manifest):
                # Re-running install cannot repoint an owned entry: it would
                # report success while agy runs a command that is gone.
                raise _Refusal(2, "receiver_missing", RECEIVER_MISSING_MESSAGE,
                               "receiver_missing")
            chaining = manifest.get("chain") is not None
            return SetupResult(0, "installed_chaining" if chaining else "installed", "none",
                               ["Antigravity status line already installed."],
                               {"target": str(target), "registration_id": mine})
        raise _Refusal(2, "drifted", DRIFT_MESSAGE, "committed_drifted")
    registration = "agy-" + secrets.token_hex(8)
    assert Q.REGISTRATION_RE.fullmatch(registration)
    interpreter, libdir = sys.executable, lib_dir()
    value, chain = _plan_value(line, doc is not None and "statusLine" in doc.obj,
                               registration=registration, data_dir=os.fspath(data_dir),
                               interpreter=interpreter, libdir=libdir)
    splice = splice_install(current, value)
    mode = os.stat(target).st_mode if current is not None else None
    backup = _backup(data_dir, current) if current is not None else None
    previous = P.manifest_path(data_dir)
    previous_bytes = previous.read_bytes() if previous.exists() else None
    new_manifest = {
        "version": MANIFEST_VERSION, "state": "pending-install",
        "registration_id": registration, "cli_root": P.cli_root(home),
        "target": str(target), "interpreter": interpreter, "lib_dir": libdir,
        "data_dir": os.fspath(data_dir), "command": json.loads(value)["command"],
        "chain": chain, "pre_sha256": _sha(current),
        "pre_size": None if current is None else len(current),
        "pre_mode": None if mode is None else mode & 0o7777,
        "post_sha256": _sha(splice.new_bytes), "post_size": len(splice.new_bytes),
        "splice": splice.record, "created_file": current is None, "backup": backup,
        "updated_at": _now()}
    _write_manifest(data_dir, new_manifest)
    _crash_point("install:after_pending")
    try:
        _replace_target(target, splice.new_bytes, current, mode)
    except _Refusal:
        # Nothing changed: put the manifest back as it was.
        if previous_bytes is None:
            os.unlink(previous)
        else:
            P.atomic_write_bytes(previous, previous_bytes)
        raise
    _crash_point("install:after_replace")
    _write_manifest(data_dir, dict(new_manifest, state="committed", updated_at=_now()))
    lines = ["Installed cctally's Antigravity status line in %s." % target]
    if chain is not None:
        lines.append("Your existing agy status line keeps running and printing as before; "
                     "cctally records the quota agy passes to it.")
    return SetupResult(0, "installed_chaining" if chain is not None else "installed",
                       "installed", lines,
                       {"target": str(target), "registration_id": registration})


def _mutating(data_dir, home, *, force_dev: bool, uninstall: bool) -> SetupResult:
    del force_dev  # the dev-checkout refusal runs in `cmd_setup`, before any I/O
    # §6.1: a data directory inside a protected root is refused before any
    # write (the manifest, the state directory and agy's settings alike).
    if P.writer_refused(data_dir, os.environ, home):
        raise _Refusal(2, "refused", "Refusing: " + P.PROTECTED_DATA_DIR_MESSAGE,
                       "protected_root")
    target = _target(home)
    if not os.path.isdir(P.cli_root(home)) or not os.path.isdir(target.parent):
        if uninstall and (_manifest(data_dir) or {}).get("state") in (None, "removed"):
            return SetupResult(0, "unavailable", "none",
                               ["agy is not installed; nothing to remove."], {})
        return SetupResult(1, "unavailable", "none",
                           ["agy's CLI settings directory (~/.gemini/antigravity-cli) "
                            "was not found."], {})
    # A first `cctally setup --antigravity` on a fresh install runs before
    # any command has created the data directory; the manifest, its backups
    # and the state directory live under it. Created only after the guard
    # above, mode 0700 as `ensure_dirs` makes it.
    if not os.path.isdir(data_dir):
        os.makedirs(data_dir, 0o700, exist_ok=True)
    writer = _WriterLock(target.parent)
    try:
        if not writer.acquire(WRITER_LOCK_S):
            raise _Refusal(3, "pending", "Another cctally setup is editing agy's settings; "
                           "re-run when it finishes.", "writer_busy")
        manifest = _manifest(data_dir)
        state = (manifest or {}).get("state")
        if state in ("pending-install", "pending-uninstall"):
            manifest = _resolve_pending(data_dir, target, manifest)
            state = manifest["state"]
        if uninstall:
            if state in (None, "removed"):
                current = _read_target(target)
                try:
                    obj = json.loads(current) if current is not None else {}
                except (ValueError, RecursionError) as exc:
                    raise _Refusal(2, "not_installed", INVALID_SETTINGS_MESSAGE % exc,
                                   "invalid_settings") from exc
                line = _status_line(obj)
                if line is not None and managed_registration(line.get("command")):
                    raise _Refusal(2, "managed_elsewhere", FOREIGN_MESSAGE,
                                   "managed_elsewhere")
                return SetupResult(0, "not_installed", "none",
                                   ["cctally's Antigravity status line is not installed."],
                                   {"target": str(target)})
            return _uninstall_locked(data_dir, home, target, manifest)
        if state == "draining":
            # An unfinished uninstall: finish it before installing again.
            _uninstall_locked(data_dir, home, target, manifest)
            manifest = _manifest(data_dir)
        return _install_locked(data_dir, home, target, manifest)
    finally:
        writer.close()


def _run(data_dir, home, *, force_dev: bool, uninstall: bool) -> SetupResult:
    try:
        return _mutating(data_dir, home, force_dev=force_dev, uninstall=uninstall)
    except _Refusal as exc:
        return SetupResult(exc.exit_code, exc.status, "refused", [exc.message],
                           {"reason": exc.reason, "target": str(_target(home))})
    except SettingsTooLarge:
        # Raised by a read of agy's settings, which are then left unchanged
        # (an uninstall that had closed publication resumes on the next
        # run); the status is what `--status` reports.
        status = antigravity_setup_status(data_dir, home).status
        return SetupResult(2, status, "refused", [TOO_LARGE_MESSAGE],
                           {"reason": "settings_too_large", "target": str(_target(home))})


def antigravity_install(data_dir, home, *, force_dev: bool) -> SetupResult:
    return _run(data_dir, home, force_dev=force_dev, uninstall=False)


def antigravity_uninstall(data_dir, home, *, force_dev: bool) -> SetupResult:
    return _run(data_dir, home, force_dev=force_dev, uninstall=True)


# ── global Antigravity lifecycle hooks (`~/.gemini/config/hooks.json`) ────

HOOKS_ENTRY_NAME = "cctally-quota"
HOOKS_EVENTS = ("PostInvocation", "Stop")
HOOKS_FILE_NAME = "hooks.json"
HOOKS_TIMEOUT_S = 5

HOOKS_DRIFT_MESSAGE = (
    "~/.gemini/config/hooks.json already contains a non-cctally "
    f"'{HOOKS_ENTRY_NAME}' hook; cctally left it unchanged."
)
HOOKS_FOREIGN_MESSAGE = (
    f"'{HOOKS_ENTRY_NAME}' in ~/.gemini/config/hooks.json is already managed "
    "by cctally from another data directory; uninstall it there first."
)
HOOKS_INVALID_MESSAGE = (
    "~/.gemini/config/hooks.json is not one JSON object; cctally left it "
    "unchanged (%s)."
)


def _hooks_target(home) -> pathlib.Path:
    return pathlib.Path(os.path.realpath(os.path.join(
        os.fspath(home), ".gemini", "config"))) / HOOKS_FILE_NAME


def _hooks_manifest(data_dir) -> "dict | None":
    raw = P.read_json_file(P.hooks_manifest_path(data_dir))
    return raw if isinstance(raw, dict) else None


def _write_hooks_manifest(data_dir, body: dict) -> None:
    path = P.hooks_manifest_path(data_dir)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    P.atomic_write_bytes(
        path, (json.dumps(body, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _hooks_backup(data_dir, current: bytes) -> str:
    directory = P.hooks_manifest_path(data_dir).parent
    directory.mkdir(mode=0o700, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / ("hooks.json.%s.bak" % stamp)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(current)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    return str(path)


def _hooks_command(*, interpreter: str, libdir: str, registration: str,
                   data_dir: str) -> str:
    receiver = os.path.join(libdir, RECEIVER_MODULE)
    parts = [interpreter, receiver, "--hook", "--registration", registration,
             "--data-dir", data_dir]
    return " ".join(shlex.quote(p) for p in parts)


def _hooks_entry(command: str) -> dict:
    handler = {"type": "command", "command": command, "timeout": HOOKS_TIMEOUT_S}
    return {
        "enabled": True,
        "PostInvocation": [dict(handler)],
        "Stop": [dict(handler)],
    }


def _managed_hook_registration(entry) -> "str | None":
    """Extract our registration ID from a ``cctally-quota`` hook object, or None."""
    if not isinstance(entry, dict):
        return None
    found = set()
    for event in HOOKS_EVENTS:
        handlers = entry.get(event)
        if not isinstance(handlers, list) or not handlers:
            return None
        for h in handlers:
            if not isinstance(h, dict):
                return None
            cmd = h.get("command")
            reg = managed_registration(cmd) if isinstance(cmd, str) else None
            if reg is None or "--hook" not in shlex.split(cmd):
                return None
            found.add(reg)
    return next(iter(found)) if len(found) == 1 else None


def _parse_hooks_doc(raw: "bytes | None") -> dict:
    if raw is None:
        return {}
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("not an object")
    return obj


def _hooks_receiver_exists(manifest: dict) -> bool:
    return _receiver_exists(manifest)


def antigravity_hooks_status(data_dir, home) -> SetupStatus:
    """Read-only status of the global Antigravity App/IDE quota hook."""
    target = _hooks_target(home)
    manifest = _hooks_manifest(data_dir)
    mine = (manifest or {}).get("registration_id") \
        if (manifest or {}).get("state") == "committed" else None
    try:
        raw = _read_target(target)
    except SettingsTooLarge:
        return SetupStatus("drifted", str(target),
                           (manifest or {}).get("state"), mine,
                           reason="hooks_too_large")
    try:
        doc = _parse_hooks_doc(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return SetupStatus("drifted", str(target),
                           (manifest or {}).get("state"), mine,
                           reason="invalid_hooks")
    entry = doc.get(HOOKS_ENTRY_NAME)
    owner = _managed_hook_registration(entry) if entry is not None else None
    if owner is not None and owner != mine:
        return SetupStatus("managed_elsewhere", str(target),
                           (manifest or {}).get("state"), mine,
                           reason="managed_elsewhere")
    if mine is not None:
        if entry is None:
            return SetupStatus("drifted", str(target), "committed", mine,
                               reason="entry_removed")
        if owner != mine:
            return SetupStatus("drifted", str(target), "committed", mine,
                               reason="entry_modified")
        if not _hooks_receiver_exists(manifest):
            return SetupStatus("receiver_missing", str(target), "committed", mine,
                               reason="receiver_missing")
        return SetupStatus("installed", str(target), "committed", mine)
    if entry is not None:
        return SetupStatus("drifted", str(target), None, None,
                           reason="foreign_entry")
    return SetupStatus("not_installed", str(target))


def antigravity_hooks_plan(data_dir, home) -> SetupPlan:
    status = antigravity_hooks_status(data_dir, home)
    if P.writer_refused(data_dir, os.environ, home):
        return SetupPlan(status, "refuse", reason="protected_root")
    if status.status == "installed":
        return SetupPlan(status, "none")
    if status.status in ("managed_elsewhere", "drifted", "receiver_missing"):
        return SetupPlan(status, "refuse", reason=status.reason or status.status)
    exists = _hooks_target(home).exists()
    cmd = _hooks_command(
        interpreter=sys.executable, libdir=lib_dir(),
        registration="aghook-<generated>", data_dir=os.fspath(data_dir))
    return SetupPlan(status, "install", splice="update" if exists else "create",
                     command=cmd)


def antigravity_hooks_install(data_dir, home, *, force_dev: bool) -> SetupResult:
    del force_dev
    if P.writer_refused(data_dir, os.environ, home):
        return SetupResult(2, "refused", "refused",
                           ["Refusing: " + P.PROTECTED_DATA_DIR_MESSAGE],
                           {"reason": "protected_root"})
    target = _hooks_target(home)
    try:
        current = _read_target(target)
    except SettingsTooLarge:
        return SetupResult(2, "drifted", "refused",
                           ["~/.gemini/config/hooks.json is larger than 1 MiB; "
                            "cctally left it unchanged."],
                           {"reason": "hooks_too_large", "target": str(target)})
    try:
        doc = _parse_hooks_doc(current)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        return SetupResult(2, "not_installed", "refused",
                           [HOOKS_INVALID_MESSAGE % exc],
                           {"reason": "invalid_hooks", "target": str(target)})
    manifest = _hooks_manifest(data_dir)
    mine = (manifest or {}).get("registration_id") \
        if (manifest or {}).get("state") == "committed" else None
    entry = doc.get(HOOKS_ENTRY_NAME)
    owner = _managed_hook_registration(entry) if entry is not None else None
    if owner is not None and owner != mine:
        return SetupResult(2, "managed_elsewhere", "refused",
                           [HOOKS_FOREIGN_MESSAGE],
                           {"reason": "managed_elsewhere", "target": str(target)})
    if mine is not None:
        if owner == mine:
            if not _hooks_receiver_exists(manifest):
                return SetupResult(2, "receiver_missing", "refused",
                                   ["cctally's Antigravity hook receiver no longer "
                                    "exists; run cctally setup --antigravity-hooks "
                                    "--uninstall, then re-install."],
                                   {"reason": "receiver_missing", "target": str(target)})
            return SetupResult(0, "installed", "none",
                               ["Antigravity App/IDE quota hook already installed."],
                               {"target": str(target), "registration_id": mine})
        if entry is not None:
            return SetupResult(2, "drifted", "refused", [HOOKS_DRIFT_MESSAGE],
                               {"reason": "entry_modified", "target": str(target)})
    elif entry is not None:
        return SetupResult(2, "drifted", "refused", [HOOKS_DRIFT_MESSAGE],
                           {"reason": "foreign_entry", "target": str(target)})

    if not os.path.isdir(data_dir):
        os.makedirs(data_dir, 0o700, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    registration = "aghook-" + secrets.token_hex(8)
    assert Q.REGISTRATION_RE.fullmatch(registration)
    interpreter, libdir = sys.executable, lib_dir()
    command = _hooks_command(
        interpreter=interpreter, libdir=libdir, registration=registration,
        data_dir=os.fspath(data_dir))
    updated = dict(doc)
    updated[HOOKS_ENTRY_NAME] = _hooks_entry(command)
    new_bytes = (json.dumps(updated, indent=2) + "\n").encode("utf-8")
    backup = _hooks_backup(data_dir, current) if current is not None else None
    mode = os.stat(target).st_mode if current is not None else None
    _replace_target(target, new_bytes, current, mode)
    _write_hooks_manifest(data_dir, {
        "version": MANIFEST_VERSION,
        "state": "committed",
        "registration_id": registration,
        "target": str(target),
        "interpreter": interpreter,
        "lib_dir": libdir,
        "data_dir": os.fspath(data_dir),
        "command": command,
        "created_file": current is None,
        "backup": backup,
        "updated_at": _now(),
    })
    return SetupResult(
        0, "installed", "installed",
        [f"Installed cctally's Antigravity App/IDE quota hook in {target}.",
         "PostInvocation and Stop hooks will capture quota via "
         "`agy usage --json` in the background (throttled every 60s)."],
        {"target": str(target), "registration_id": registration})


def antigravity_hooks_uninstall(data_dir, home, *, force_dev: bool) -> SetupResult:
    del force_dev
    if P.writer_refused(data_dir, os.environ, home):
        return SetupResult(2, "refused", "refused",
                           ["Refusing: " + P.PROTECTED_DATA_DIR_MESSAGE],
                           {"reason": "protected_root"})
    target = _hooks_target(home)
    manifest = _hooks_manifest(data_dir)
    state = (manifest or {}).get("state")
    try:
        current = _read_target(target)
    except SettingsTooLarge:
        return SetupResult(2, "drifted", "refused",
                           ["~/.gemini/config/hooks.json is larger than 1 MiB; "
                            "cctally left it unchanged."],
                           {"reason": "hooks_too_large", "target": str(target)})
    try:
        doc = _parse_hooks_doc(current)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        return SetupResult(2, "not_installed", "refused",
                           [HOOKS_INVALID_MESSAGE % exc],
                           {"reason": "invalid_hooks", "target": str(target)})
    mine = (manifest or {}).get("registration_id") if state == "committed" else None
    entry = doc.get(HOOKS_ENTRY_NAME)
    owner = _managed_hook_registration(entry) if entry is not None else None
    if owner is not None and owner != mine:
        return SetupResult(2, "managed_elsewhere", "refused",
                           [HOOKS_FOREIGN_MESSAGE],
                           {"reason": "managed_elsewhere", "target": str(target)})
    if state in (None, "removed"):
        return SetupResult(0, "not_installed", "none",
                           ["cctally's Antigravity App/IDE quota hook is not installed."],
                           {"target": str(target)})
    if entry is not None and owner != mine:
        return SetupResult(2, "drifted", "refused", [HOOKS_DRIFT_MESSAGE],
                           {"reason": "entry_modified", "target": str(target)})
    action = "removed"
    if entry is not None:
        updated = {k: v for k, v in doc.items() if k != HOOKS_ENTRY_NAME}
        mode = os.stat(target).st_mode if current is not None else None
        if not updated and manifest.get("created_file"):
            _replace_target(target, None, current, mode)
            action = "removed_file"
        else:
            new_bytes = (json.dumps(updated, indent=2) + "\n").encode("utf-8")
            _replace_target(target, new_bytes, current, mode)
    _write_hooks_manifest(data_dir, dict(manifest, state="removed", updated_at=_now()))
    return SetupResult(
        0, "not_installed", action,
        [f"Removed cctally's Antigravity App/IDE quota hook from {target}."],
        {"target": str(target), "registration_id": mine})
