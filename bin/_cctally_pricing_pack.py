"""The pricing pack's glue: who may update, which prices a process uses, and
the detached worker that fetches them (#1185).

An installed cctally prices from the newest of two complete sets: the tables
built into this version and the last good pack the worker stored. `adopt` puts
the choice to use once per process, before anything is priced. The rules of a
pack are in `_lib_pricing_pack`; the specification is
docs/superpowers/specs/2026-12-30-1185-pricing-pack-design.md (§4.3-§4.5).

Every process runs `select`, the status line included, so without a stored
pack it costs one `stat` and this module imports nothing it does not need yet.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, NamedTuple

import _cctally_core
import _lib_data_dir

PACK_URL = ("https://raw.githubusercontent.com/omrikais/cctally-pricing/"
            "main/v1/pack.json")
#: A loopback server for tests; any other host is refused.
TEST_URL_ENV = "CCTALLY_TEST_PRICING_PACK_URL"
DISABLE_ENV = "CCTALLY_DISABLE_PRICING_UPDATES"
CONFIG_KEY = "pricing.auto_update"
WORKER_COMMAND = "_pricing-update"
#: What a dashboard restarted for, handed to the process that replaces it.
RESTART_ENV = "CCTALLY_PRICING_RESTART"
USER_AGENT = "cctally-pricing-update"
FETCH_INTERVAL_SECONDS = 6 * 3600
FETCH_TIMEOUT_SECONDS = 10

#: ``(module, attribute)`` of every plain price value that a module copied
#: from `_lib_pricing` at import. Tables and lists are shared objects and need
#: no entry. `tests/test_pricing_pack_fetch.py` finds a copy that is missing.
COPIED_PLAIN_VALUES: "tuple[tuple[str, str], ...]" = (
    ("cctally", "PRICING_SNAPSHOT_DATE"),
    ("cctally", "CACHE_WRITE_1H_MULTIPLIER"),
    ("cctally", "CODEX_FAST_MULTIPLIER_FALLBACK"),
    ("_cctally_cache", "PRICING_SNAPSHOT_DATE"),
    ("_lib_cache_report", "CACHE_WRITE_1H_MULTIPLIER"),
)


class Selection(NamedTuple):
    """What a new process of this installation would price from.

    ``kind`` is ``"pack"``, or the reason for the embedded prices:
    ``"embedded"`` (no pack, a pack that is not newer, or updates off),
    ``"damaged"`` or ``"incompatible"`` (a pack for another version).
    """

    kind: str
    pack: Any = None
    payload: "str | None" = None
    file_identity: "tuple | None" = None


class RestartGoal(NamedTuple):
    """The prices a dashboard restart is for, and what they came from. A
    restart that missed its goal is not repeated while all of it is the same."""

    revision: str
    source: str
    digest: "str | None"
    file_identity: "tuple | None"
    updates_on: bool


class ActivePricing(NamedTuple):
    """The prices this process uses; ``source`` is ``"built-in"`` or
    ``"downloaded"``."""

    revision: Any
    source: str
    payload: "str | None"


_EMBEDDED = Selection("embedded")
#: The pack this process installed.
_adopted: "Selection | None" = None
_adopt_ran = False
#: The last file `_read_selection` judged. An unchanged file is not read again.
_judged: "Selection | None" = None
#: Where this installation keeps its prices, as the process started:
#: ``(entry command or None, stat identity)``. None in a checkout.
_start: "tuple[str | None, tuple | None] | None" = None
#: ``(stat identity, date)`` of the last `_lib_pricing.py` read from disk.
_disk_date: "tuple[tuple, str | None] | None" = None
#: The restart that brought this process up without the prices it was for.
_failed_restart: "RestartGoal | None" = None


def _cctally():
    return sys.modules["cctally"]


def _pack_lib():
    import _lib_pricing_pack
    return _lib_pricing_pack


def _pricing():
    import _lib_pricing
    return _lib_pricing


# ── Eligibility ───────────────────────────────────────────────────────────

def _raw_config() -> dict:
    """``config.json`` as it is. `load_config` would create the file."""
    try:
        loaded = json.loads(_cctally_core.CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def updates_state(config: "dict | None" = None) -> "tuple[bool, str | None]":
    """``(eligible, reason)``. Off means no fetch and embedded prices; the
    reason is ``"checkout"``, ``"env"`` or ``"config"``. Reads only.

    The checkout test is the raw one: the switch that makes a fixture look
    installed must not let it fetch (§4.3)."""
    if _cctally_core._has_git_checkout_marker():
        return False, "checkout"
    if _cctally_core._truthy_env(DISABLE_ENV):
        return False, "env"
    config = _raw_config() if config is None else config
    if not _cctally()._config_known_value(config, CONFIG_KEY):
        return False, "config"
    return True, None


# ── Selection and adoption ────────────────────────────────────────────────

def _identity(stat: os.stat_result) -> tuple:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _running_version() -> "str | None":
    found = _cctally()._release_read_latest_release_version()
    return found[0] if found else None


def _digest(payload: str) -> str:
    import hashlib
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_selection() -> Selection:
    """Judge the stored pack against the prices of this version."""
    lib = _pack_lib()
    try:
        with open(_cctally_core.PRICING_PACK_PATH, "rb") as handle:
            identity = _identity(os.fstat(handle.fileno()))
            # The payload is JSON inside a JSON string: quotes and line ends
            # take two bytes there.
            raw = handle.read(2 * lib.MAX_BYTES + 1024)
    except FileNotFoundError:
        return _EMBEDDED
    except OSError:
        return Selection("damaged")
    try:
        stored = json.loads(raw)
        payload = stored["payload"]
        intact = (stored["format"] == lib.FORMAT
                  and stored["sha256"] == _digest(payload))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        intact = False
    if not intact:
        return Selection("damaged", None, None, identity)
    embedded = lib.embedded_pack()
    try:
        pack = lib.decode_stored(payload, running_version=_running_version(),
                                 embedded=embedded)
    except lib.PackError as exc:
        kind = "incompatible" if exc.outcome == "needs_upgrade" else "damaged"
        return Selection(kind, None, payload, identity)
    if lib.compare(pack.revision, embedded.revision) != "newer":
        return Selection("embedded", None, payload, identity)
    try:
        lib.require_same_data_on_equal_dates(pack, embedded)
    except lib.PackError:
        # Intact, but this version has other prices for the same date.
        return Selection("incompatible", None, payload, identity)
    return Selection("pack", pack, payload, identity)


def select() -> Selection:
    """What a new process of this installation would price from now (§4.4).
    Stops at the first miss, so without a stored pack it is one `stat`."""
    global _judged
    if _cctally_core._has_git_checkout_marker():
        return _EMBEDDED
    try:
        identity = _identity(os.stat(_cctally_core.PRICING_PACK_PATH))
    except FileNotFoundError:
        return _EMBEDDED
    except OSError:
        identity = None
    if not updates_state()[0]:
        return _EMBEDDED
    judged = _judged
    if judged is None or identity is None or judged.file_identity != identity:
        judged = _judged = _read_selection()
    return judged


def _install(selection: Selection) -> None:
    global _adopted
    pricing = _pricing()
    pricing.install_pricing(selection.pack)
    for module, name in COPIED_PLAIN_VALUES:
        # A module that is not loaded yet copies the new value by itself.
        loaded = sys.modules.get(module)
        if loaded is not None:
            setattr(loaded, name, getattr(pricing, name))
    _adopted = selection


def adopt() -> None:
    """Price this process from `select`'s answer. Runs once, after the data
    folder is admitted and before any thread, child or price (§4.4). A problem
    with the pack leaves the embedded prices, without a message."""
    global _adopt_ran, _start
    if _adopt_ran:
        return
    _adopt_ran = True
    try:
        if not _cctally_core._has_git_checkout_marker():
            _start = _find_start()
        selection = select()
        if selection.kind == "pack":
            _install(selection)
    except Exception:  # noqa: BLE001 — prices built in are always usable
        pass


def active() -> ActivePricing:
    """The revision this process prices from."""
    if _adopted is not None:
        return ActivePricing(_adopted.pack.revision, "downloaded", _adopted.payload)
    return ActivePricing(_pack_lib().Revision(*_pricing().installed_revision()),
                         "built-in", None)


def adopted_payload() -> "str | None":
    """The pack this process uses, for a child that runs no `adopt`."""
    return None if _adopted is None else _adopted.payload


def adopt_payload(payload: "str | None") -> None:
    """Price this child from its parent's pack (D1). Without one, the child
    has the embedded prices it loaded, or the ones it inherited."""
    if payload is None or payload == adopted_payload():
        return
    lib = _pack_lib()
    try:
        pack = lib.decode_stored(payload, running_version=_running_version(),
                                 embedded=lib.embedded_pack())
    except lib.PackError:
        return
    _install(Selection("pack", pack, payload))


# ── What a new process would use now (§4.5) ───────────────────────────────

def _prices_beside(entry: "str | None") -> str:
    if entry is None:
        return _pricing().__file__
    return os.path.join(os.path.dirname(os.path.realpath(entry)), "_lib_pricing.py")


def _stat_identity(path: str) -> "tuple | None":
    try:
        return _identity(os.stat(path))
    except OSError:
        return None


def _find_start() -> "tuple[str | None, tuple | None]":
    """The command that started this process and the price file behind it. The
    command is resolved again later: Homebrew links it to a new keg. A program
    that only loaded this code follows the loaded file."""
    entry: "str | None" = os.path.abspath(sys.argv[0]) if sys.argv else None
    loaded = _stat_identity(_prices_beside(None))
    if entry is None or _stat_identity(_prices_beside(entry)) != loaded:
        entry = None
    return entry, loaded


def _date_on_disk(path: str, identity: tuple) -> "str | None":
    global _disk_date
    if _disk_date is None or _disk_date[0] != identity:
        import re
        try:
            with open(path, encoding="utf-8") as handle:
                found = re.search(
                    r'^PRICING_SNAPSHOT_DATE = "(\d{4}-\d{2}-\d{2})"$',
                    handle.read(), re.M)
        except (OSError, ValueError):
            found = None
        _disk_date = identity, found and found.group(1)
    return _disk_date[1]


def current_answer() -> str:
    """Whether a new process of this installation would price from a newer
    revision than this one: ``"newer"``, ``"unknown"`` (a file that answers it
    is damaged or cannot be read) or ``"not-newer"``.

    An upgrade on disk counts also while updates are off. In a checkout, whose
    code changes under a running process, the answer is ``"not-newer"``.
    """
    if _cctally_core._has_git_checkout_marker():
        return "not-newer"
    lib = _pack_lib()
    mine = active().revision
    unknown = False
    selection = select()
    if selection.kind == "pack":
        if lib.compare(selection.pack.revision, mine) == "newer":
            return "newer"
    elif selection.kind == "damaged":
        unknown = True
    if _start is not None:
        entry, before = _start
        path = _prices_beside(entry)
        now = _stat_identity(path)
        if now is None:
            unknown = True
        elif now != before:
            date = _date_on_disk(path, now)
            if date is None:
                unknown = True
            elif date > mine.claude_codex:
                return "newer"
    return "unknown" if unknown else "not-newer"


# ── The dashboard's restart and notice (§4.6) ─────────────────────────────

def _revision_text(revision) -> str:
    return f"{revision.claude_codex}/{revision.antigravity}"


def _goal(using: ActivePricing, updates_on: bool) -> RestartGoal:
    return RestartGoal(
        _revision_text(using.revision), using.source,
        None if using.payload is None else _digest(using.payload),
        _stat_identity(_cctally_core.PRICING_PACK_PATH), updates_on)


def wanted_restart() -> "RestartGoal | None":
    """What this process would get from a restart in place: a newer pack, or
    the built-in prices after updates were turned off. None when it already
    has the right prices, or when that restart was tried in vain."""
    global _failed_restart
    if _cctally_core._has_git_checkout_marker():
        return None
    selection = select()
    updates_on, why_off = updates_state()
    using = active()
    if selection.kind == "pack" and _pack_lib().compare(
            selection.pack.revision, using.revision) == "newer":
        goal = _goal(ActivePricing(
            selection.pack.revision, "downloaded", selection.payload), updates_on)
    elif using.source == "downloaded" and why_off == "config":
        goal = _goal(ActivePricing(
            _pack_lib().embedded_pack().revision, "built-in", None), updates_on)
    else:
        goal = None
    failed = _failed_restart
    if failed is not None and failed[3:] != (
            _stat_identity(_cctally_core.PRICING_PACK_PATH), updates_on):
        failed = _failed_restart = None
    return None if goal == failed else goal


def restart_env(goal: RestartGoal) -> str:
    return json.dumps(goal[:3])


def _check_restart(handed: "str | None") -> None:
    """Remember a restart that did not bring the prices it was for."""
    global _failed_restart
    if handed is None:
        return
    here = _goal(active(), updates_state()[0])
    try:
        revision, source, digest = json.loads(handed)
    except (ValueError, TypeError):
        return
    if (revision, source, digest) != here[:3]:
        _failed_restart = here._replace(
            revision=revision, source=source, digest=digest)


def _read_notice() -> "dict | None":
    try:
        stored = json.loads(
            _cctally_core.PRICING_NOTICE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return stored if isinstance(stored, dict) else None


def note_dashboard_start() -> None:
    """Settle what a restart was for, and make the notice pending when this
    dashboard is the first one with a newer revision. Runs once, at startup.
    A problem costs only the notice."""
    handed = os.environ.pop(RESTART_ENV, None)
    try:
        if not _cctally_core._has_git_checkout_marker():
            _check_restart(handed)
        if not updates_state()[0]:
            return
        lib = _pack_lib()
        stored = _read_notice() or {}
        try:
            baseline = lib.Revision(stored["highest"]["claudeCodex"],
                                    stored["highest"]["antigravity"])
            order = lib.compare(active().revision, baseline)
        except (KeyError, TypeError, ValueError):
            stored = {"pending": None}
            baseline = lib.embedded_pack().revision
            order = lib.compare(active().revision, baseline)
        pending = stored.get("pending")
        if order == "newer":
            baseline = active().revision
            pending = _revision_json(baseline)
        elif "highest" in stored:
            return
        _write_json(_cctally_core.PRICING_NOTICE_PATH, {
            "schemaVersion": 1, "highest": _revision_json(baseline),
            "pending": pending})
    except Exception:  # noqa: BLE001 — a dashboard starts without it
        pass


def pending_notice() -> "dict | None":
    """The notice to show, or None. Only for the prices in use: with a damaged
    pack the process went back to older ones. Reads only, and a problem costs
    only the notice."""
    try:
        if not updates_state()[0]:
            return None
        pending = (_read_notice() or {}).get("pending")
        revision = active().revision
        if pending is None or pending != _revision_json(revision):
            return None
    except Exception:  # noqa: BLE001 — the page is built without it
        return None
    return {"revision": _revision_text(revision),
            "date": max(revision.claude_codex, revision.antigravity)}


def dismiss_notice(revision: str) -> bool:
    """Clear the pending notice when it is the one for ``revision``."""
    notice = pending_notice()
    if notice is None or notice["revision"] != revision:
        return False
    _write_json(_cctally_core.PRICING_NOTICE_PATH,
                {**(_read_notice() or {}), "pending": None})
    return True


# ── Fetching ──────────────────────────────────────────────────────────────

def _due() -> bool:
    try:
        stamp = _cctally_core.PRICING_UPDATE_LAST_FETCH_PATH.stat().st_mtime
    except OSError:
        return True
    # A stamp from the future (a clock that was set back) does not count.
    return not 0 <= time.time() - stamp < FETCH_INTERVAL_SECONDS


def spawn_if_due() -> bool:
    """Start the detached worker when an update may be fetched and the last
    attempt is at least 6 hours old."""
    if _cctally_core._has_git_checkout_marker() or not _due():
        return False
    if not updates_state()[0]:
        return False
    import _cctally_update
    return _cctally_update._spawn_detached(WORKER_COMMAND)


class _FetchFailed(Exception):
    """The published file could not be read; ``str()`` says why."""


def _url() -> str:
    override = os.environ.get(TEST_URL_ENV)
    if not override:
        return PACK_URL
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(override)
        local = (parts.scheme in ("http", "https") and parts.hostname
                 in ("127.0.0.1", "::1", "localhost"))
    except ValueError:
        local = False
    if not local:
        raise _FetchFailed(f"{TEST_URL_ENV} does not name this computer")
    return override


def _fetch(etag: "str | None") -> "tuple[bytes | None, str | None]":
    """``(body, entity tag)``; the body is None when nothing changed.

    One plain GET. Nothing in it says who asks, which version runs or what was
    used (§4.3)."""
    import http.client
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    headers = {"User-Agent": USER_AGENT}
    if etag:
        headers["If-None-Match"] = etag
    limit = _pack_lib().MAX_BYTES
    deadline = time.monotonic() + FETCH_TIMEOUT_SECONDS
    try:
        with urllib.request.build_opener(NoRedirect).open(
                urllib.request.Request(_url(), headers=headers),
                timeout=FETCH_TIMEOUT_SECONDS) as response:
            body = bytearray()
            while len(body) <= limit:
                chunk = response.read1(65536)
                if not chunk:
                    break
                body += chunk
                if time.monotonic() > deadline:
                    raise _FetchFailed("the server took too long")
            if len(body) <= limit and response.length:
                raise _FetchFailed("the download ended early")
            # One byte over the limit is enough for the validation to refuse.
            return bytes(body[:limit + 1]), response.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 304 and etag:
            return None, etag
        if 300 <= exc.code < 400:
            raise _FetchFailed("the server sent a redirect") from None
        raise _FetchFailed(f"the server answered HTTP {exc.code}") from None
    except (OSError, ValueError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise _FetchFailed(str(reason) or type(exc).__name__) from None


def _today():
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).date()


def _now_text() -> str:
    import datetime as dt
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_state() -> dict:
    try:
        state = json.loads(
            _cctally_core.PRICING_UPDATE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_json(path, value: dict) -> None:
    import _lib_antigravity_paths
    _lib_data_dir.require_admitted()
    _lib_antigravity_paths.atomic_write_bytes(
        path, json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _revision_json(revision) -> dict:
    return {"claudeCodex": revision.claude_codex,
            "antigravity": revision.antigravity}


def _update(state: dict) -> "tuple[str, str | None]":
    """Fetch, judge and store one pack. ``(outcome, detail)``; ``state`` gets
    the entity tag and the revision that was seen."""
    lib = _pack_lib()
    stored = _read_selection()
    usable = stored.payload is not None and stored.kind != "damaged"
    if not usable:
        state["etag"] = None
    state["revisionSeen"] = None
    try:
        body, etag = _fetch(state.get("etag"))
    except _FetchFailed as exc:
        return "failed", str(exc)[:300]
    embedded = lib.embedded_pack()
    version = _running_version()
    try:
        if body is None:
            # The stored pack is the published one.
            pack = lib.decode_stored(stored.payload, running_version=version,
                                     embedded=embedded)
        else:
            pack = lib.decode(body, running_version=version, embedded=embedded,
                              today=_today())
        state["revisionSeen"] = _revision_json(pack.revision)
        lib.require_same_data_on_equal_dates(pack, embedded)
        if body is None:
            return "current", None
        newer = lib.compare(pack.revision, embedded.revision) == "newer"
        if usable and stored.kind != "incompatible":
            last = lib.decode_stored(stored.payload, running_version=version,
                                     embedded=embedded)
            lib.require_same_data_on_equal_dates(pack, last)
            newer = newer and lib.compare(pack.revision, last.revision) == "newer"
    except lib.PackError as exc:
        return exc.outcome, exc.detail[:300]
    payload = body.decode("utf-8")
    if not newer:
        if usable and payload == stored.payload:
            state["etag"] = etag
        return "current", None
    _write_json(_cctally_core.PRICING_PACK_PATH, {
        "format": lib.FORMAT, "sha256": _digest(payload), "payload": payload})
    state["etag"] = etag
    return "updated", None


def do_pricing_update() -> str:
    """Fetch the published prices when that is due and allowed.

    Returns the recorded outcome (``updated``, ``current``, ``rejected``,
    ``needs_upgrade`` or ``failed``), or ``skipped`` when this process had
    nothing to do. A failure changes nothing but the state file."""
    import fcntl
    _lib_data_dir.require_admitted()
    # Asked before the lock too: an installation that never fetches gets none
    # of these files.
    if not updates_state()[0] or not _due():
        return "skipped"
    _cctally_core.APP_DIR.mkdir(parents=True, exist_ok=True)
    lock = os.open(_cctally_core.PRICING_UPDATE_LOCK_PATH,
                   os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "skipped"
        if not updates_state()[0] or not _due():
            return "skipped"
        # The stamp comes first, so an attempt that dies still counts.
        _cctally_core.PRICING_UPDATE_LAST_FETCH_PATH.touch()
        before = _read_state()
        state = {"schemaVersion": 1, "lastAttemptAt": _now_text(),
                 "lastSuccessAt": before.get("lastSuccessAt"),
                 "etag": before.get("etag")}
        outcome, detail = _update(state)
        if outcome in ("updated", "current"):
            state["lastSuccessAt"] = state["lastAttemptAt"]
        # It can quote the file, and `doctor` prints it.
        state.update(outcome=outcome, detail=detail and "".join(
            char if char.isprintable() else "?" for char in detail))
        _write_json(_cctally_core.PRICING_UPDATE_STATE_PATH, state)
        return outcome
    finally:
        os.close(lock)


def cmd_pricing_update_internal(args) -> int:
    """Hidden ``_pricing-update`` worker. Always 0: nobody waits for it, and
    the state file holds the outcome."""
    try:
        do_pricing_update()
    except Exception:  # noqa: BLE001 — detached; its streams go nowhere
        pass
    return 0


# ── Diagnostics ───────────────────────────────────────────────────────────

def facts() -> "dict | None":
    """What `doctor` and `pricing-check` show, or None where updates are not
    eligible and both must stay as they were (§4.7). Reads only."""
    if not updates_state()[0]:
        return None
    using = active()
    state = _read_state()
    return {
        "revision": _revision_json(using.revision),
        "source": using.source,
        "lastFetch": {
            "attemptedAt": state.get("lastAttemptAt"),
            "outcome": state.get("outcome"),
            "detail": state.get("detail"),
            "succeededAt": state.get("lastSuccessAt"),
        } if state.get("outcome") else None,
    }
