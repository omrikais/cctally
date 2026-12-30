"""Update subsystem for cctally (subcommand + dashboard worker).

Eager I/O sibling: bin/cctally loads this at startup. Owns the
``cctally update`` user-facing surface and the hidden
``_update-check`` background worker, plus the dashboard's update
worker / polling thread:

- ``cmd_update`` — ``cctally update`` entry point. Routes by mode
  flag (``--check`` / ``--skip`` / ``--remind-later`` / install).
  Mode flags are mutually exclusive; ``--version`` is install-mode
  only. Argparse-enforced for the user-facing surface; the
  dispatcher's redundant check is defense in depth for programmatic
  callers and a clearer error message.
- ``cmd_update_check_internal`` — hidden ``_update-check``
  subcommand (``argparse.SUPPRESS``ed). The detached-refresh
  worker — not user-facing. Logs lifecycle events to
  ``update.log`` and rotates if needed. Always returns 0 (any
  error is logged but the process exits cleanly so the parent
  spawn-and-forget contract holds).
- ``UpdateError`` + 6 subclasses — typed exception hierarchy
  consumed at the command boundary (``cmd_update``,
  ``cmd_update_check_internal``) AND by dashboard ``/api/update*``
  handlers in bin/cctally. ``UpdateValidationError`` (rc=2),
  ``UpdateInProgressError`` (carries prior PID), and the four
  ``UpdateCheck*`` types (network / rate-limited / HTTP / parse).
  Because the classes are defined here, ``raise`` in moved code
  and ``except`` in moved code both resolve to the SAME class
  object; the eager re-export means dashboard catch sites in
  bin/cctally also see the same object — no class-identity
  mismatch under ``isinstance``/``except``.
- State/lock/log primitives: ``_load_update_state``,
  ``_save_update_state``, ``_load_update_suppress``,
  ``_save_update_suppress``, ``_read_lock_pid``,
  ``_acquire_update_lock``, ``_release_update_lock``,
  ``_rotate_update_log_if_needed``, ``_log_update_event``.
  Atomic write idiom (PID-suffixed tmp + ``os.replace``) +
  schema-versioned-JSON contract per spec §1; mirrors
  ``save_config``'s idiom. ``_acquire_update_lock`` uses
  kernel-authoritative ``kill(pid, 0)`` for stale-lock reclaim.
- Install-method detection (spec §2): ``InstallMethod``
  (``@dataclass(frozen=True)``), ``_resolve_npm_prefix`` (three-tier
  $env → state-file → ``npm prefix -g`` resolution),
  ``_detect_install_method`` (path heuristic over
  ``realpath(sys.argv[0])``), ``_persist_npm_prefix_to_state``,
  ``_persist_install_method_to_state``,
  ``_stamp_install_success_to_state`` (post-install state stamp so
  the banner + dashboard auto-close fire immediately),
  ``_self_heal_current_version`` (reconciles ``current_version``
  with running binary CHANGELOG; closes the
  ``update-state.json lies after manual upgrade`` memory gotcha;
  dev-clone guard via ``.git/`` parent check per issue #42).
- Version-check pipeline (spec §3): ``_update_user_agent``,
  ``_fetch_url`` (typed-exception urllib wrapper),
  ``_check_npm_latest_version``, ``_check_brew_latest_version``
  (priority regex chain ``_BREW_VERSION_RE_LIST``),
  ``_is_update_check_due`` (TTL gate),
  ``_do_update_check`` (the single chokepoint — touches the
  throttle marker FIRST for crash safety),
  ``_spawn_background_update_check`` (detached worker spawner),
  ``cmd_update_check_internal``.
- ``--check`` rendering (spec §4.4): ``_format_update_command``,
  ``_prerelease_note``, ``_format_update_check_json``,
  ``_format_update_check_human``, plus the
  ``_UPDATE_METHOD_HUMAN_LABEL`` map and
  ``_UPDATE_CHECK_JSON_UNAVAILABLE_ENVELOPE`` for the
  state-unavailable fallback.
- User-facing flows: ``_do_update_skip`` /
  ``_do_update_remind_later`` (suppress mutations),
  ``_do_update_check_user`` (user-mode --check that bypasses TTL
  when ``--force``).
- Install execution (spec §5): ``_preflight_install`` (ordered
  gates: method≠unknown, semver-valid, brew+version reject,
  npm-prefix-writable), ``_build_update_steps`` (brew is two steps
  for diagnostic clarity per §5.2; npm is one), ``_run_streaming``
  (two-thread pump → callbacks + log lines),
  ``_do_update_install`` (acquire lock → run steps → release →
  rotate log; dry-run path skips lock + subprocesses),
  ``_resolve_execvp_target`` (spec §5.7; npm execs Python directly
  since #868) and ``_execvp_target_problem`` (target validity).
- Install evidence (#868): ``install-success.json`` via
  ``_write_install_success_record`` / ``_read_install_success_record``,
  ``_update_lock_is_held``, ``_install_root_for_entrypoint``,
  ``_read_changelog_version_at``, ``_install_layout``.
- Dashboard surface: ``UpdateWorker`` (single-slot orchestrator,
  spec §5.6; idempotent-release contract per §5.6.1),
  ``_DashboardUpdateCheckThread`` (poll cadence ≠ network-call
  frequency; self-heal + TTL probe + SSE republish).
- Update banner (spec §4.2): ``_args_emit_json`` /
  ``_args_emit_machine_stdout`` (the two predicate primitives
  ``_should_show_update_banner`` delegates to so a new --json dest
  variant or status-line flag inherits suppression automatically —
  codex finding #8 invariant), ``_semver_gt``,
  ``_compute_effective_update_available`` (single source of truth
  for "is there a *real* pending update?" shared by the banner
  predicate AND ``cctally doctor``'s ``safety.update_available``
  check), ``_should_show_update_banner``, ``_format_update_banner``,
  and the ``_UPDATE_BANNER_EXTRA_SUPPRESSED`` set. These were
  specifically called out in Appendix A row #16 as
  over-extracted-then-restored during the _cctally_db split; they
  move with the update vertical here.
- Update config validators: ``_normalize_update_check_enabled_value``
  / ``_validate_update_check_ttl_hours_value`` +
  ``_UPDATE_CHECK_TTL_HOURS_MIN`` / ``_UPDATE_CHECK_TTL_HOURS_MAX``.
  Consumed by ``_cctally_config`` (CLI ``config get/set/unset``
  + dashboard ``POST /api/settings``) via the
  ``c = _cctally(); c._validate_update_check_ttl_hours_value``
  accessor; eager re-export from this sibling means the cctally
  namespace exposes them unchanged.

What lives in bin/_cctally_core (promoted 2026-05-22, #84):
- All ``UPDATE_*`` path constants: ``UPDATE_STATE_PATH``,
  ``UPDATE_SUPPRESS_PATH``, ``UPDATE_LOCK_PATH``, ``UPDATE_LOG_PATH``,
  ``UPDATE_LOG_ROTATED_PATH``, ``UPDATE_CHECK_LAST_FETCH_PATH``.
  Moved bodies in this sibling read them via call-time
  ``_cctally_core.UPDATE_STATE_PATH`` etc. Tests patch via
  ``monkeypatch.setattr(_cctally_core, "UPDATE_STATE_PATH", tmp)`` —
  the conftest helper ``redirect_paths()`` covers this for the full
  set, ``tests/test_update.py:update_paths`` covers it for the
  UPDATE_* subset. The legacy ``setitem(ns, …)`` pattern is forbidden
  by ``test_no_old_style_test_patches_for_promoted_globals``.

What stays in bin/cctally:
- ``ORIGINAL_SYS_ARGV`` / ``ORIGINAL_ENTRYPOINT`` /
  ``_UPDATE_WORKER`` — module-level globals written by
  ``cmd_dashboard`` at boot (``global`` statement at L23205);
  read by moved ``_resolve_execvp_target`` and dashboard's
  ``/api/update*`` handlers. Stays in cctally so the existing
  write surface in cmd_dashboard works unchanged; moved code
  reads via ``c.X``.
- ``eprint``, ``_now_utc`` (used by moved code via shim/accessor),
  ``_release_read_latest_release_version`` (impl moved to
  ``_lib_changelog._read_latest_changelog_version``; cctally
  re-exports the historical name. The shim below routes through
  ``sys.modules['cctally']`` so test ``monkeypatch.setitem(ns, ...)``
  on the historical name still overrides the 5 internal callers
  here),
  ``_release_parse_semver`` / ``_release_semver_sort_key`` (lives
  in ``_lib_semver``; shims below route directly to that module —
  the cctally re-exports were removed in the release-command split
  privatization),
  ``load_config`` (lives in ``_cctally_config``; re-exported),
  ``_BANNER_SUPPRESSED_COMMANDS`` (lives in ``_cctally_db``;
  re-exported by cctally — composed with the update-only
  ``_UPDATE_BANNER_EXTRA_SUPPRESSED`` inside
  ``_should_show_update_banner``),
  ``CHANGELOG_PATH``, ``PUBLIC_REPO`` (cctally module-level
  constants used in moved code via ``c.X``),
  ``_normalize_alerts_enabled_value`` (alerts vertical helper
  reused by update.check.enabled normalizer; stays in cctally per
  task brief).
- ``SSEHub`` / ``_SnapshotRef`` types referenced only in
  ``_DashboardUpdateCheckThread.__init__`` annotations as
  string-typed forward refs — not resolved at runtime, no
  ``import cctally`` needed.

§5.6 audit on this extraction's monkeypatch surface
(``tests/test_update.py`` is the primary site; 21 distinct
``ns["X"]`` symbol-access points + 21 ``monkeypatch.setitem(ns, "X", …)``
mutation points). Forces the **eager re-export** carve-out
per spec §4.8 (same precedent as Phase E #19/#20):

- ``ns["X"]`` reads on dataclass / function objects propagate
  via eager re-export; PEP 562 ``__getattr__`` does NOT fire on
  ``ns["X"]`` dict-key access because ``ns`` is the module's
  ``__dict__``, not the module proxy. Re-export at module-load
  time means cctally's ``__dict__`` carries the same object the
  sibling defines.
- ``monkeypatch.setitem(ns, "X", mock)`` mutates cctally's
  namespace. For a moved symbol that is ALSO called bare-name by
  another moved body (e.g. ``_DashboardUpdateCheckThread.run`` →
  ``_do_update_check`` / ``_is_update_check_due`` /
  ``_self_heal_current_version`` / ``_load_update_state``;
  ``cmd_update_check_internal`` → ``_do_update_check``;
  ``_acquire_update_lock`` → ``_read_lock_pid``; etc.), the
  internal bare-name lookup resolves in this sibling's
  ``__dict__``, NOT cctally's — so the mock would not propagate.
  Pattern matches Phase D #17/#18: every cross-call from one
  moved function to another moved function that's also a
  monkeypatch target routes through ``c.X`` (alias for
  ``sys.modules['cctally'].X``) at call time. The accessor
  resolves at every call so the latest binding wins; mocks
  propagate without sibling-side patches.

Spec: docs/superpowers/specs/2026-05-13-bin-cctally-split-design.md §7.2
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import functools
import json
import math
import os
import pathlib
import queue
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable


def _cctally():
    """Resolve the current ``cctally`` module at call-time (spec §5.5)."""
    return sys.modules["cctally"]


# === Honest imports from extracted homes ===================================
# Spec 2026-05-17-cctally-core-kernel-extraction.md §3.3.
import _cctally_core
import _lib_data_dir
from _cctally_core import eprint, _now_utc
from _cctally_config import save_config


# === Module-level back-ref shims for helpers that STAY in bin/cctally ======
# Each shim resolves ``sys.modules['cctally'].X`` at CALL TIME (not bind
# time), so monkeypatches on cctally's namespace propagate into the moved
# code unchanged. `load_config` STAYS as a shim even though its natural
# home is _cctally_config — tests monkeypatch it via `ns["load_config"]`
# (16 sites, audited 2026-05-17); direct import would silently bypass.
# See spec §3.5 (carve-out) and §3.7 (stays-on-shim allowlist).
def load_config(*args, **kwargs):
    return sys.modules["cctally"].load_config(*args, **kwargs)


def _release_read_latest_release_version(*args, **kwargs):
    """Back-compat shim. The implementation now lives in
    ``bin/_lib_changelog._read_latest_changelog_version``; ``bin/cctally``
    re-exports it under the historical name. This shim routes through
    the ``cctally`` namespace (not directly to ``_lib_changelog``) so
    that ``monkeypatch.setitem(ns, "_release_read_latest_release_version", ...)``
    in tests/test_update.py + tests/test_release_internals.py overrides
    the 5+ internal callers in this module. New code should call
    ``_lib_changelog._read_latest_changelog_version`` directly.
    """
    return sys.modules["cctally"]._release_read_latest_release_version(
        *args, **kwargs
    )


# The semver shims now resolve via ``_lib_semver`` directly — the
# cctally re-exports (``_release_parse_semver`` / ``_release_semver_sort_key``)
# were removed in the release-command split privatization. Kept as
# call-time shims (vs. module-top ``from _lib_semver import ...``) so
# tests can still ``monkeypatch.setitem(ns, "_release_parse_semver", ...)``
# on this module's namespace if needed; the bare-name lookup inside this
# module resolves here, not at the import site.
def _release_parse_semver(*args, **kwargs):
    import _lib_semver
    return _lib_semver._release_parse_semver(*args, **kwargs)


def _release_semver_sort_key(*args, **kwargs):
    import _lib_semver
    return _lib_semver._release_semver_sort_key(*args, **kwargs)


def _normalize_alerts_enabled_value(*args, **kwargs):
    return sys.modules["cctally"]._normalize_alerts_enabled_value(
        *args, **kwargs
    )


# === Exception hierarchy (spec §1) ========================================


class UpdateError(Exception):
    """User-facing error from the update subcommand. Caught at command boundary.

    Default rc when caught at the boundary is 1 (runtime / environment
    failure: unknown install method, npm prefix not writable, etc.).
    Validation errors (invalid --version syntax, --version+brew combo)
    use the :class:`UpdateValidationError` subclass so the boundary can
    map them to rc=2 — preserving the rc=1-vs-rc=2 distinction the
    Task-4 inline gates exposed.
    """


class UpdateValidationError(UpdateError):
    """Subclass of UpdateError marking input-validation failures (rc=2).

    Two cases per spec §5.1: invalid --version syntax (must match
    _SEMVER_RE), and --version with method=brew (no versioned formulae).
    Carved out of UpdateError so cmd_update's try/except can branch on
    type rather than message — the inline gates that Task 4 used both
    returned rc=2; preserving that contract is the test invariant.
    """


class UpdateInProgressError(UpdateError):
    """Another update is already running. Carries the prior PID for the operator
    message ("Another update is in progress (PID 12345)."). Raised by
    _acquire_update_lock when a live PID still holds update.lock.

    ``prior_pid`` is ``None`` when the lock body was unparseable (no
    ``PID=`` line, or non-integer value) — rendered as
    "(PID unknown)" rather than a sentinel like ``0`` (which is a real
    PID in POSIX semantics: the kernel scheduler on Linux)."""

    def __init__(self, prior_pid: int | None):
        if prior_pid is None:
            super().__init__("Another update is in progress (PID unknown).")
        else:
            super().__init__(f"Another update is in progress (PID {prior_pid}).")
        self.prior_pid = prior_pid


class UpdateCheckNetworkError(UpdateError):
    """DNS / connection / non-rate-limit HTTP failure during version check."""


class UpdateCheckRateLimited(UpdateError):
    """HTTP 429 from npm registry or GitHub raw-content host. Treated as
    non-error (last-known `latest_version` preserved); banner predicate is
    still evaluated against the cached value."""


class UpdateCheckHTTPError(UpdateError):
    """Non-200, non-429 HTTP status from a version-check endpoint.

    Carries the numeric ``status_code`` (when known) so the channel-aware
    dist-tag fetch can distinguish an exact 404 (dist-tag absent →
    transition-window fallback) from any other HTTP failure (which fails
    the whole resolution, preserving last-known-good)."""

    def __init__(self, message: str, *, status_code: "int | None" = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class UpdateCheckParseError(UpdateError):
    """Endpoint returned a body we couldn't parse (npm JSON missing
    `version` field, formula ruby missing `version "X.Y.Z"` line)."""


# === update.check config validators ========================================
# Bounds: 1 hour minimum (avoids accidental DDOS of the registry on a tight
# loop), 720 hour (= 30 days) maximum. Out-of-range returns ValueError so
# callers in both the CLI (``_cmd_config_set`` in ``_cctally_config``) and
# the dashboard (``_handle_post_settings``) can map to their own exit-code /
# HTTP-status semantics.
_UPDATE_CHECK_TTL_HOURS_MIN = 1
_UPDATE_CHECK_TTL_HOURS_MAX = 720


def _normalize_update_check_enabled_value(raw: str) -> bool:
    """Normalize the CLI string for update.check.enabled. Reuses the
    alerts.enabled string vocabulary so users don't have to remember a
    second set of valid words.
    """
    try:
        return _normalize_alerts_enabled_value(raw)
    except ValueError:
        # Re-raise with the right key name in the message so the user
        # sees `update.check.enabled` not `alerts.enabled`.
        raise ValueError(
            f"invalid boolean value for update.check.enabled: {raw!r} "
            "(expected true|false|yes|no|1|0|on|off)"
        )


def _validate_update_check_ttl_hours_value(raw) -> int:
    """Validate update.check.ttl_hours (int hours). Accepts an int or a
    string of digits; rejects bools (Python ``True`` is an int subclass
    so callers pre-validating JSON shapes must NOT pass a bool through
    here). Range bound: ``[_UPDATE_CHECK_TTL_HOURS_MIN, _MAX]``.
    """
    if isinstance(raw, bool):
        raise ValueError(
            "invalid value for update.check.ttl_hours: "
            f"{raw!r} (expected integer in "
            f"[{_UPDATE_CHECK_TTL_HOURS_MIN}, {_UPDATE_CHECK_TTL_HOURS_MAX}])"
        )
    if isinstance(raw, int):
        n = raw
    elif isinstance(raw, str):
        s = raw.strip()
        try:
            n = int(s, 10)
        except ValueError:
            raise ValueError(
                f"invalid integer for update.check.ttl_hours: {raw!r}"
            )
    else:
        raise ValueError(
            "invalid value for update.check.ttl_hours: "
            f"{raw!r} (expected integer in "
            f"[{_UPDATE_CHECK_TTL_HOURS_MIN}, {_UPDATE_CHECK_TTL_HOURS_MAX}])"
        )
    if n < _UPDATE_CHECK_TTL_HOURS_MIN or n > _UPDATE_CHECK_TTL_HOURS_MAX:
        raise ValueError(
            "update.check.ttl_hours out of range: "
            f"{n} (must be in [{_UPDATE_CHECK_TTL_HOURS_MIN}, "
            f"{_UPDATE_CHECK_TTL_HOURS_MAX}])"
        )
    return n


# === update.channel config (beta-channel opt-in, spec 2026-07-21 §3) ======
# Distinct from the preview `channel` (prod|preview) in doctor / install.mode:
# this is the RELEASE channel the client tracks (stable|latest dist-tag vs the
# beta dist-tag). Internal name is `update_channel`; the config leaf is
# `update.channel`; API/SSE payloads expose `configured_channel`.
UPDATE_CHANNELS = ("stable", "beta")
UPDATE_CHANNEL_DEFAULT = "stable"


def _validate_update_channel_value(raw) -> str:
    """Validate the `update.channel` config value.

    Accepts a string (whitespace-trimmed, case-insensitive) in
    :data:`UPDATE_CHANNELS`; returns the canonical lower-case form. Any
    other value raises :class:`ValueError` so the CLI (`_cmd_config_set`)
    and the dashboard (`_handle_post_settings`) can map it to their own
    exit-code / HTTP-status semantics — mirrors the update.check
    validators above.
    """
    if isinstance(raw, str):
        v = raw.strip().lower()
        if v in UPDATE_CHANNELS:
            return v
    raise ValueError(
        f"invalid update.channel: {raw!r} "
        f"(expected {'|'.join(UPDATE_CHANNELS)})"
    )


def resolve_update_channel(config: dict) -> str:
    """Return the configured release channel from `config`, defaulting to
    ``"stable"``.

    Fail-soft: a missing/non-dict `update` block, an absent `channel`
    leaf, or a hand-edited junk value all surface the default (mirrors
    the `dashboard.bind` / `update.check.*` read posture in
    `_config_known_value`). The single source of truth for "which channel
    is configured" across the check pipeline, install path, banner,
    doctor, and the dashboard envelope.
    """
    block = config.get("update") if isinstance(config, dict) else None
    if not isinstance(block, dict):
        return UPDATE_CHANNEL_DEFAULT
    stored = block.get("channel")
    if stored is None:
        return UPDATE_CHANNEL_DEFAULT
    try:
        return _validate_update_channel_value(stored)
    except ValueError:
        return UPDATE_CHANNEL_DEFAULT


# === update-subcommand state-file / lock / log helpers (spec §1) =========
# These live next to load_config / save_config because they share the
# atomic-write idiom (PID-suffixed tmp + os.replace) and the schema-
# versioned-JSON contract. Kept stdlib-only per the project's zero-dep
# ethos.

_UPDATE_STATE_SCHEMA_MAX = 1
_UPDATE_SUPPRESS_SCHEMA_MAX = 1


def _load_update_state() -> dict[str, Any] | None:
    """Read ``update-state.json``. Returns None when the file is absent
    so callers can distinguish "never checked" from "checked, no update."

    Raises :class:`UpdateError` when ``_schema`` exceeds the highest
    version this binary knows about — forward-compat invariant from
    spec §1.7. An older cctally must NOT silently drop fields that a
    newer cctally wrote (that would invert the suppress-versions list,
    miss new check_status enum values, etc.).

    JSON-decode errors also raise :class:`UpdateError`; the writer's
    atomic os.replace guarantees readers never see partial bytes, so a
    parse failure means the file was already corrupt before our read.
    """
    c = _cctally()
    try:
        text = _cctally_core.UPDATE_STATE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise UpdateError(f"update-state.json is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise UpdateError(
            f"update-state.json must be a JSON object, got {type(data).__name__}"
        )
    schema = data.get("_schema", 0)
    if not isinstance(schema, int) or schema > _UPDATE_STATE_SCHEMA_MAX:
        raise UpdateError(
            f"update-state.json has _schema={schema!r}; this cctally is older "
            f"than the state file. Upgrade cctally."
        )
    return data


def _save_update_state(state: dict[str, Any]) -> None:
    """Persist ``update-state.json`` atomically.

    Mirrors :func:`save_config`: PID-suffixed tmp sibling, fsync the
    bytes, then ``os.replace`` onto the final path. POSIX rename(2) is
    atomic on the same filesystem, so concurrent readers see either the
    pre-rename or post-rename contents but never partial bytes.
    Concurrent writers don't race the bytes themselves but may stomp
    each other's logical updates — the update subcommand serializes
    writers via ``UPDATE_LOCK_PATH`` (spec §5.3).
    """
    c = _cctally()
    _lib_data_dir.require_admitted()
    _cctally_core.UPDATE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(state, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    tmp = _cctally_core.UPDATE_STATE_PATH.with_name(
        f"{_cctally_core.UPDATE_STATE_PATH.name}.tmp.{os.getpid()}"
    )
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(_cctally_core.UPDATE_STATE_PATH))


def _load_update_suppress() -> dict[str, Any]:
    """Read ``update-suppress.json``. Returns a default empty record when
    the file is absent (spec §1.3) so the banner predicate doesn't have
    to None-guard every read. Same forward-compat schema check as
    :func:`_load_update_state`.
    """
    c = _cctally()
    default = {"_schema": 1, "skipped_versions": [], "remind_after": None}
    try:
        text = _cctally_core.UPDATE_SUPPRESS_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise UpdateError(
            f"update-suppress.json is not valid JSON: {e}"
        ) from e
    if not isinstance(data, dict):
        raise UpdateError(
            f"update-suppress.json must be a JSON object, got "
            f"{type(data).__name__}"
        )
    schema = data.get("_schema", 0)
    if not isinstance(schema, int) or schema > _UPDATE_SUPPRESS_SCHEMA_MAX:
        raise UpdateError(
            f"update-suppress.json has _schema={schema!r}; this cctally is "
            f"older than the suppress file. Upgrade cctally."
        )
    return data


def _save_update_suppress(suppress: dict[str, Any]) -> None:
    """Persist ``update-suppress.json`` atomically. Same idiom as
    :func:`_save_update_state`."""
    c = _cctally()
    _lib_data_dir.require_admitted()
    _cctally_core.UPDATE_SUPPRESS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(suppress, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    tmp = _cctally_core.UPDATE_SUPPRESS_PATH.with_name(
        f"{_cctally_core.UPDATE_SUPPRESS_PATH.name}.tmp.{os.getpid()}"
    )
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(_cctally_core.UPDATE_SUPPRESS_PATH))


def _read_lock_pid(fd: int) -> int | None:
    """Parse ``PID=<n>`` out of an open update.lock fd. Returns None on
    any failure (file empty, missing PID line, non-integer value) — the
    caller treats "unknown holder" the same as a stale lock and
    attempts a second LOCK_NB acquire."""
    try:
        os.lseek(fd, 0, 0)
        body = os.read(fd, 1024).decode("utf-8")
    except OSError:
        return None
    for line in body.splitlines():
        if line.startswith("PID="):
            try:
                return int(line[4:])
            except ValueError:
                return None
    return None


def _acquire_update_lock() -> int:
    """Acquire the singleton update.lock under spec §5.3 contract.

    Returns the open fd on success. Caller MUST pass the fd to
    :func:`_release_update_lock` to drop the flock + unlink the file.

    Raises :class:`UpdateInProgressError` when a *live* PID still holds
    the lock. Stale locks (writer crashed without releasing) are
    silently reclaimed: ``kill(pid, 0)`` raising ``ProcessLookupError``
    is the only signal we trust for reclaim — kernel-authoritative,
    free of read-the-file-then-stat races.

    Body format (text, line-oriented for ``cat update.lock``)::

        PID=12345
        STARTED_AT_UTC=2026-05-10T13:05:23+00:00
        COMMAND=cctally update
    """
    c = _cctally()
    _lib_data_dir.require_admitted()
    _cctally_core.UPDATE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        str(_cctally_core.UPDATE_LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o644
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        # _read_lock_pid is module-local (no monkeypatch surface — its
        # contract is pure file-read on the supplied fd), so the bare
        # name is fine here.
        prior = _read_lock_pid(fd)
        if prior is not None:
            try:
                os.kill(prior, 0)
            except ProcessLookupError:
                pass  # stale → fall through to reclaim attempt
            else:
                # Live PID still holds the lock — refuse.
                os.close(fd)
                raise UpdateInProgressError(prior)
        # Stale (or unparseable PID): retry the non-blocking acquire.
        # If it still fails, another process raced us into the same
        # reclaim path; surface it as in-progress with the best PID
        # we observed (or 0 if we couldn't read one).
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise UpdateInProgressError(prior)
    os.ftruncate(fd, 0)
    body = (
        f"PID={os.getpid()}\n"
        f"STARTED_AT_UTC={_now_utc().isoformat()}\n"
        f"COMMAND=cctally update\n"
    ).encode("utf-8")
    os.write(fd, body)
    return fd


def _release_update_lock(fd: int) -> None:
    """Drop the flock and close the fd. The lock file persists.

    Defensive on every step: a double-release (or a release after the
    fd has been closed by an earlier error path) must not raise.

    The file at ``UPDATE_LOCK_PATH`` is deliberately NOT unlinked.
    ``flock`` locks the inode behind the fd, not the path: unlinking
    after release lets a peer that ``O_CREAT``ed a new inode at the
    same path hold a "lock" on a different inode from a peer that
    still references the old one — concurrent updates. Leaving the
    file in place pins all acquires to a single inode; the kernel's
    flock state is the sole synchronization primitive. ``_acquire_..``
    handles the persistent-file case (O_CREAT + ftruncate + rewrite
    on every acquire).
    """
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


_INSTALL_SUCCESS_RECORD_SCHEMA = 1


@dataclass(frozen=True)
class InstallSuccessRecord:
    """One install event from ``install-success.json`` (#868)."""

    version: str
    at_utc: str
    token: str


def _write_install_success_record(version: str) -> None:
    """Atomically replace the install-only success record (#868).

    ``_do_update_check`` loads ``update-state.json`` before its network fetch
    and saves that object afterward, so an install that stamps success during
    the fetch loses its fields there. Only the install paths write this file,
    so no update check can erase an install event. Every write mints a fresh
    random token: a running dashboard compares tokens, never times, so a clock
    step can neither hide a new install nor revive an old one.
    """
    path = _cctally_core.INSTALL_SUCCESS_RECORD_PATH
    _lib_data_dir.require_admitted()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps({
        "_schema": _INSTALL_SUCCESS_RECORD_SCHEMA,
        "version": version,
        "at_utc": _now_utc().isoformat(),
        "token": secrets.token_hex(16),
    }, sort_keys=True) + "\n").encode("utf-8")
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


def _read_install_success_record() -> "InstallSuccessRecord | None":
    """The current install-success record, or None when absent or malformed."""
    try:
        raw = json.loads(
            _cctally_core.INSTALL_SUCCESS_RECORD_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("_schema") != _INSTALL_SUCCESS_RECORD_SCHEMA:
        return None
    fields = (raw.get("version"), raw.get("at_utc"), raw.get("token"))
    if not all(isinstance(v, str) and v for v in fields):
        return None
    try:
        _release_parse_semver(fields[0])
    except ValueError:
        return None
    return InstallSuccessRecord(*fields)


def _update_lock_is_held() -> bool:
    """True unless ``update.lock`` is provably free; never creates the file.

    A shared non-blocking probe conflicts with the updater's exclusive lock. A
    lock file left behind by a finished or crashed updater carries no lock, so
    it reads as free. The probe holds its shared lock for an instant, so an
    updater whose own non-blocking attempt lands in that instant takes its
    contention path. Any other error proves nothing about the updater and
    reads as held.
    """
    try:
        fd = os.open(str(_cctally_core.UPDATE_LOCK_PATH), os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _open_update_log():
    """Open ``update.log`` for appending. The folder is checked first (#1001
    §4.4): an install can outlast a disk, and what then has the path is not
    ours."""
    _lib_data_dir.require_admitted()
    _cctally_core.UPDATE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    return open(_cctally_core.UPDATE_LOG_PATH, "a", encoding="utf-8")


def _rotate_update_log_if_needed() -> None:
    """Rotate ``update.log`` → ``update.log.1`` when the live log
    crosses :data:`UPDATE_LOG_ROTATE_BYTES` (1 MB, spec §1.5).

    Single rotation slot: a second rotation overwrites the first.
    Failed-install logs are preserved on disk only until the next
    successful run grows the live log past 1 MB — operators chasing a
    historical failure should grab ``update.log.1`` while it's still
    around.

    No-op when the file is absent or below threshold.
    """
    c = _cctally()
    _lib_data_dir.require_admitted()
    try:
        size = _cctally_core.UPDATE_LOG_PATH.stat().st_size
    except FileNotFoundError:
        return
    if size < c.UPDATE_LOG_ROTATE_BYTES:
        return
    try:
        _cctally_core.UPDATE_LOG_ROTATED_PATH.unlink()
    except FileNotFoundError:
        pass
    _cctally_core.UPDATE_LOG_PATH.rename(_cctally_core.UPDATE_LOG_ROTATED_PATH)


def _log_update_event(log_fd, event: str, **kv: Any) -> None:
    """Append one event line to ``update.log``.

    Format: ``<iso-utc> <EVENT> k=v k=v ...``. Strings containing
    spaces are wrapped with ``repr`` so the log stays grep-friendly;
    integers are emitted bare so size/elapsed columns can be
    arithmetic-parsed. ``log_fd`` is any text-mode writable file-like
    (``open(UPDATE_LOG_PATH, "a", encoding="utf-8")`` is the production
    caller from Task 5).
    """
    parts = [_now_utc().isoformat(), event]
    for k, v in kv.items():
        if isinstance(v, str) and " " in v:
            parts.append(f"{k}={v!r}")
        else:
            parts.append(f"{k}={v}")
    log_fd.write(" ".join(parts) + "\n")
    log_fd.flush()


# === Update subcommand: install-method detection (spec §2) =================
# Path-based heuristic over `realpath(sys.argv[0])`:
#   - "/Cellar/cctally/" substring → method="brew" (Apple Silicon, Intel,
#     and Linuxbrew all funnel through `<root>/Cellar/cctally/`).
#   - "<npm-prefix>/lib/node_modules/cctally/" prefix → method="npm".
#   - Anything else (source install, pnpm/yarn-global/volta, dev symlink)
#     → method="unknown" → manual-fallback bucket per spec §2.4.
# `mutate=False` is the dry-run contract (§5.5): every tier still
# computes, but tier-C cache writes to update-state.json are skipped.


@dataclass(frozen=True)
class InstallMethod:
    """Resolved install method for the running cctally binary (spec §2.1).

    ``method`` is one of ``"brew"``, ``"npm"``, ``"unknown"``;
    ``realpath`` is ``os.path.realpath(sys.argv[0])`` (the resolved
    target of any symlinks on $PATH); ``npm_prefix`` is populated only
    when ``method == "npm"`` so callers don't have to special-case it.
    """

    method: str
    realpath: str
    npm_prefix: str | None


def _resolve_npm_prefix(*, mutate: bool = True) -> str | None:
    """Three-tier ``npm prefix -g`` resolution (spec §2.2).

    Tier A: ``$npm_config_prefix`` env var (rarely set; free).
    Tier B: cached ``install.npm_prefix`` from update-state.json,
        7-day TTL (one ``os.stat`` via ``_load_update_state``).
    Tier C: ``subprocess.run(["npm", "prefix", "-g"], timeout=2.0)``
        (200–300 ms cold). Tier-C success populates tier-B only when
        ``mutate=True``; failure (npm not on PATH, timeout, non-zero
        exit) returns ``None`` regardless of ``mutate``.
    """
    c = _cctally()
    # Tier A — env var short-circuit.
    env_pref = os.environ.get("npm_config_prefix")
    if env_pref and pathlib.Path(env_pref).is_dir():
        return env_pref
    # Tier B — cached state-file value within 7-day TTL.
    # `_load_update_state` routed through cctally so a
    # `monkeypatch.setitem(ns, "_load_update_state", mock)` propagates.
    state = c._load_update_state()
    if state and isinstance(state.get("install"), dict):
        cached = state["install"].get("npm_prefix")
        detected_iso = state["install"].get("detected_at_utc")
        if cached and detected_iso:
            try:
                detected = dt.datetime.fromisoformat(detected_iso)
                age = (_now_utc() - detected).total_seconds()
                if age < c.UPDATE_NPM_PREFIX_TTL_DAYS * 86400:
                    return cached
            except (ValueError, TypeError):
                # Malformed timestamp → fall through to tier C.
                pass
    # Tier C — subprocess. Treat any failure as "unknown npm prefix"
    # rather than raising; the caller maps None → method="unknown".
    try:
        result = subprocess.run(
            ["npm", "prefix", "-g"],
            timeout=c.UPDATE_NPM_PREFIX_TIMEOUT_S,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    prefix = result.stdout.strip()
    if not prefix:
        return None
    if mutate:
        c._persist_npm_prefix_to_state(prefix)
    return prefix


def _persist_npm_prefix_to_state(prefix: str) -> None:
    """Write ``install.npm_prefix`` + ``install.detected_at_utc`` to
    update-state.json, preserving every other field. Used only by
    tier-C of :func:`_resolve_npm_prefix` when ``mutate=True``.
    """
    c = _cctally()
    state = c._load_update_state() or {"_schema": 1}
    state.setdefault("install", {})
    state["install"]["npm_prefix"] = prefix
    state["install"]["detected_at_utc"] = _now_utc().isoformat()
    c._save_update_state(state)


def _detect_install_method(*, mutate: bool = True) -> InstallMethod:
    """Detect how the running cctally was installed (spec §2.1).

    Path-based heuristic — see module-level comment above
    :class:`InstallMethod` for the algorithm. ``mutate=False`` honours
    the ``--dry-run`` "touch nothing" contract: detection still runs,
    but neither the npm-prefix tier-B cache nor the install block is
    persisted to update-state.json.
    """
    c = _cctally()
    real = os.path.realpath(sys.argv[0])
    if "/Cellar/cctally/" in real:
        method = InstallMethod(method="brew", realpath=real, npm_prefix=None)
    else:
        prefix = c._resolve_npm_prefix(mutate=mutate)
        if prefix:
            nm_root = os.path.join(prefix, "lib", "node_modules", "cctally")
            if real == nm_root or real.startswith(nm_root + os.sep):
                method = InstallMethod(
                    method="npm", realpath=real, npm_prefix=prefix
                )
            else:
                method = InstallMethod(
                    method="unknown", realpath=real, npm_prefix=None
                )
        else:
            method = InstallMethod(
                method="unknown", realpath=real, npm_prefix=None
            )
    if mutate:
        c._persist_install_method_to_state(method)
    return method


def _persist_install_method_to_state(method: InstallMethod) -> None:
    """Replace the ``install`` block in update-state.json with a fresh
    detection result, preserving every other field (e.g. ``latest_version``
    written by the version-check pipeline in Task 3). ``current_version``
    is also re-stamped from the CHANGELOG so the running binary's
    self-version stays in sync with the install block.
    """
    c = _cctally()
    state = c._load_update_state() or {"_schema": 1}
    state["install"] = {
        "method": method.method,
        "realpath": method.realpath,
        "npm_prefix": method.npm_prefix,
        "detected_at_utc": _now_utc().isoformat(),
    }
    cur = _release_read_latest_release_version()
    if cur:
        state["current_version"] = cur[0]
    c._save_update_state(state)


def _stamp_install_success_to_state(
    installed_version: str | None,
    method: "InstallMethod | None" = None,
) -> None:
    """Stamp ``update-state.json`` with the just-installed version so the
    post-install banner predicate + dashboard auto-close fire immediately.

    Without this, both surfaces are stuck for up to ``ttl_hours`` (24h
    default): ``_do_update_check`` touched the throttle marker before
    install began, so ``_is_update_check_due`` returns False on every
    subsequent boot until the TTL expires; ``current_version`` would
    keep its pre-install value, and ``_semver_gt(latest, current)``
    stays True. Banner re-fires on every CLI command; dashboard's
    ``refreshUpdateState`` auto-close (``current === latest``) never
    matches.

    Resolution order:
      1. ``installed_version`` — caller passed an explicit ``--version``.
      2. For brew (when ``method.method == "brew"`` and no explicit
         version), ``state.latest_version`` — the freshly-probed value
         that drove the install. The running process's ``CHANGELOG_PATH``
         resolved to the OLD Cellar at boot, so a CHANGELOG read here
         returns the pre-upgrade version and would stamp the wrong
         ``current_version`` until the next dashboard self-heal (up to
         30 min) or the next CLI invocation. The stale-probe regression
         that pushed CHANGELOG ahead of ``latest_version`` (1.6.0-after-
         installing-1.6.3) does not apply on the brew path: brew's
         install probe ran inside the user's just-issued
         ``cctally update``, so ``latest_version`` is current.
      3. Freshly-installed CHANGELOG (``_release_read_latest_release_version``).
         For npm the install overwrites ``CHANGELOG.md`` in place, so
         this read inside the same Python process returns the just-
         installed version. Skipped on brew for the reason above.
      4. ``state.latest_version`` — last resort, also covers the npm
         path when CHANGELOG is unreadable.

    The same version is also written to ``install-success.json`` (#868),
    which a running dashboard reads to decide whether to restart itself.
    """
    c = _cctally()
    state = c._load_update_state() or {"_schema": 1}
    cur = installed_version
    if cur is None and method is not None and method.method == "brew":
        # Brew: prefer the cached probe (just observed by `cctally
        # update`) over CHANGELOG, which reads from the OLD Cellar.
        cur = state.get("latest_version")
    if cur is None:
        fresh = _release_read_latest_release_version()
        if fresh:
            cur = fresh[0]
    if cur is None:
        cur = state.get("latest_version")
    if cur:
        state["current_version"] = cur
        state["last_install_success_at_utc"] = _now_utc().isoformat()
        c._save_update_state(state)
        try:
            c._write_install_success_record(cur)
        except OSError as exc:
            # The install itself succeeded; only a running dashboard's
            # automatic restart loses its evidence.
            eprint(f"cctally: could not write "
                   f"{_cctally_core.INSTALL_SUCCESS_RECORD_PATH.name} ({exc}); "
                   "a running dashboard will not restart itself for this "
                   "install")


def _self_heal_current_version() -> None:
    """Reconcile ``update-state.json``'s ``current_version`` with the
    running binary's CHANGELOG when they disagree.

    Closes the documented gap (memory:
    ``gotcha_update_state_cache_lies_after_version_bump``) where a user
    upgrades via ``npm install -g cctally@latest`` (or any out-of-band
    path that bypasses ``cctally update``) and ``current_version``
    stays frozen on the pre-upgrade value until the next TTL probe
    fires (24h default). The dashboard's brand-version label and the
    CLI banner predicate both read ``current_version``, so users see
    a stale "you're on <old>" indefinitely.

    Best-effort: any failure — state missing/corrupt, CHANGELOG
    unreadable, save fails — is silently swallowed. The caller is in
    a post-command hook and must never break the parent command.

    Why not bootstrap when state is missing: a ``None`` state means no
    update probe has ever run, so we have no ``latest_version`` /
    ``install`` block to seed alongside ``current_version``. Writing a
    partial state would mask the missing-probe condition that
    ``_check_safety_update_state`` and the doctor report rely on; the
    next ``_do_update_check`` creates the file fully.

    Dev-clone guard (issue #42): when ``CHANGELOG_PATH``'s parent
    contains a ``.git/`` directory, the running binary is a development
    checkout, not the globally-installed one. The CHANGELOG describes
    the working tree (e.g. a release-cut Phase 1 stamp), so stamping
    the global state from it would corrupt ``current_version`` to a
    version that is NOT what is installed. Production tarballs (npm
    tar, brew archive) never ship ``.git/``, so this heuristic only
    ever skips dev clones; legitimate out-of-band upgrades on npm/brew
    still self-heal as before.
    """
    c = _cctally()
    try:
        if (_cctally_core.CHANGELOG_PATH.parent / ".git").exists():
            return
        fresh = _release_read_latest_release_version()
        if fresh is None:
            return
        running = fresh[0]
        state = c._load_update_state()
        if state is None:
            return
        if state.get("current_version") == running:
            return
        state["current_version"] = running
        c._save_update_state(state)
    except Exception:
        pass


# === Update subcommand: version-check pipeline (spec §3) ====================
# Per-vector parsers, TTL gate, and the chokepoint `_do_update_check` that
# touches the throttle marker FIRST (crash safety) before attempting any
# remote fetch. Failures preserve the prior state's `latest_version` so the
# banner predicate can still fire on the last-known-good value.

# Priority regex chain for `_check_brew_latest_version`. First match wins:
#   1. Explicit `version "X.Y.Z"` line (homebrew's preferred form).
#   2. Archive URL `/vX.Y.Z[-prerelease.N].tar` (auto-archive form).
#   3. Tag form `tag: "[v]X.Y.Z"` (occasionally seen in head/url blocks).
_BREW_VERSION_RE_LIST = (
    re.compile(r'^\s*version\s+"([^"]+)"\s*$', re.MULTILINE),
    re.compile(
        r'url\s+"[^"]*/v(\d+\.\d+\.\d+(?:-[a-zA-Z][a-zA-Z0-9-]*\.\d+)?)\.tar',
        re.MULTILINE,
    ),
    re.compile(
        r'tag:\s*"v?(\d+\.\d+\.\d+(?:-[a-zA-Z][a-zA-Z0-9-]*\.\d+)?)"',
        re.MULTILINE,
    ),
)


def _update_user_agent() -> str:
    """User-Agent for `_fetch_url` HTTP requests.

    Format: ``cctally-update-check/<version>``. Sources the version from
    the CHANGELOG (same chokepoint as every other "what version am I"
    callsite); falls back to ``"dev"`` for pre-release / unstamped trees.
    """
    cur = _release_read_latest_release_version()
    ver = cur[0] if cur else "dev"
    return f"cctally-update-check/{ver}"


def _fetch_url(url: str, *, timeout: float | None = None) -> tuple[int, bytes]:
    """Stdlib urllib HTTP GET. Raises typed exceptions on failure.

    Returns ``(status_code, body_bytes)`` on success. Maps urllib failures
    to the four `UpdateCheck*` exception types so callers can distinguish
    "rate-limited (try again later)" from "HTTP fetch failed (treat as
    last-known-good)" from "DNS / network down".
    """
    c = _cctally()
    if timeout is None:
        timeout = c.UPDATE_NETWORK_TIMEOUT_S
    req = urllib.request.Request(url, headers={
        "User-Agent": _update_user_agent(),
        "Accept": "*/*",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (resp.status, resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise UpdateCheckRateLimited(str(e))
        raise UpdateCheckHTTPError(f"HTTP {e.code}: {e}", status_code=e.code)
    except (urllib.error.URLError, TimeoutError) as e:
        # URLError covers connection-setup failures; TimeoutError
        # (socket.timeout's alias since 3.10) covers stalls during
        # resp.read() — that path raises directly through http.client
        # without urllib wrapping. Both must funnel to
        # UpdateCheckNetworkError so _do_update_check translates them
        # into check_status="fetch_failed" instead of letting a slow
        # registry crash --check with an uncaught traceback.
        raise UpdateCheckNetworkError(str(e))


def _check_npm_latest_version() -> str:
    """Fetch the npm-registry `latest` JSON and return its `version` field.

    Endpoint: :data:`UPDATE_NPM_REGISTRY_URL` (env-overridable via
    ``CCTALLY_TEST_UPDATE_NPM_URL`` for fixture testing). JSON decode
    errors and missing-key errors raise :class:`UpdateCheckParseError`.
    """
    c = _cctally()
    status, body = c._fetch_url(c.UPDATE_NPM_REGISTRY_URL)
    try:
        data = json.loads(body.decode("utf-8"))
        return data["version"]
    except (json.JSONDecodeError, KeyError, UnicodeDecodeError) as e:
        raise UpdateCheckParseError(f"npm registry parse failed: {e}")


def _fetch_npm_dist_tag_version(tag: str) -> "str | None":
    """Fetch the version bound to an npm dist-tag (`latest`/`beta`).

    Returns the manifest's ``version`` field, or ``None`` **iff** the
    registry returns an exact HTTP 404 for the tag — i.e. the dist-tag
    does not exist (the beta-channel transition window). Any OTHER failure
    (5xx, 429, timeout, network, malformed JSON, missing `version`) raises
    the matching ``UpdateCheck*`` exception so the caller preserves the
    prior cached `latest_version` (last-known-good).

    Endpoints: `latest` → :data:`UPDATE_NPM_REGISTRY_URL`; any other tag →
    :data:`UPDATE_NPM_BETA_REGISTRY_URL`. The per-tag env hook
    ``CCTALLY_TEST_UPDATE_NPM_<TAG>_STATUS`` (e.g. ``..._BETA_STATUS=404``)
    simulates a bare HTTP status for the golden harness, which serves
    `file://` fixtures and therefore cannot emit a genuine 404/5xx —
    mirrors the ``CCTALLY_TEST_UPDATE_NPM_URL`` fixture-URL hook.
    """
    c = _cctally()
    forced = os.environ.get(f"CCTALLY_TEST_UPDATE_NPM_{tag.upper()}_STATUS")
    if forced:
        try:
            code = int(forced.strip())
        except ValueError:
            code = 500
        if code == 404:
            return None
        if code == 429:
            raise UpdateCheckRateLimited(f"HTTP 429 (forced): dist-tag {tag}")
        raise UpdateCheckHTTPError(
            f"HTTP {code} (forced): dist-tag {tag}", status_code=code
        )
    url = (
        c.UPDATE_NPM_REGISTRY_URL if tag == "latest"
        else c.UPDATE_NPM_BETA_REGISTRY_URL
    )
    try:
        status, body = c._fetch_url(url)
    except UpdateCheckHTTPError as e:
        if getattr(e, "status_code", None) == 404:
            return None
        raise
    try:
        data = json.loads(body.decode("utf-8"))
        return data["version"]
    except (json.JSONDecodeError, KeyError, UnicodeDecodeError) as e:
        raise UpdateCheckParseError(f"npm dist-tag {tag} parse failed: {e}")


def _resolve_npm_channel_target(channel: str) -> "tuple[str, str]":
    """Resolve the npm install target for ``channel`` → ``(version, dist_tag)``.

    Stable: the `latest` dist-tag verbatim (byte-identical to today).
    Beta: **SemVer-max(dist-tags.beta, dist-tags.latest)** — an absent
    `beta` tag (exact 404) falls back to `latest` (transition window);
    any other beta-leg failure propagates and fails the whole resolution.
    Both legs are SemVer-validated before the max so a malformed/non-SemVer
    payload raises :class:`UpdateCheckParseError` (preserving last-known-
    good), never a silent bad target. ``dist_tag`` is which tag actually
    produced the returned version (`beta` only when beta strictly wins).
    """
    c = _cctally()
    latest = c._fetch_npm_dist_tag_version("latest")
    if latest is None:
        # `latest` should always exist; a 404 here is a real failure.
        raise UpdateCheckHTTPError(
            "npm dist-tag latest returned 404", status_code=404
        )
    c._semver_or_parse_error(latest)
    if channel != "beta":
        return (latest, "latest")
    beta = c._fetch_npm_dist_tag_version("beta")
    if beta is None:
        # Transition window: beta dist-tag not yet published → track latest.
        return (latest, "latest")
    c._semver_or_parse_error(beta)
    if c._semver_gt(beta, latest):
        return (beta, "beta")
    return (latest, "latest")


def _semver_or_parse_error(version: str) -> str:
    """Validate ``version`` as SemVer, mapping a parse failure to
    :class:`UpdateCheckParseError` so it flows through the check
    pipeline's last-known-good preservation instead of escaping as a bare
    ``ValueError``."""
    try:
        _release_parse_semver(version)
    except ValueError:
        raise UpdateCheckParseError(f"non-SemVer version from npm: {version!r}")
    return version


def _check_brew_latest_version() -> str:
    """Fetch the brew formula raw blob and extract the version.

    Endpoint: :data:`UPDATE_BREW_FORMULA_URL`. Applies
    :data:`_BREW_VERSION_RE_LIST` in priority order; first match wins.
    No regex matches → :class:`UpdateCheckParseError`.
    """
    c = _cctally()
    status, body = c._fetch_url(c.UPDATE_BREW_FORMULA_URL)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as e:
        raise UpdateCheckParseError(f"brew formula decode failed: {e}")
    for pattern in _BREW_VERSION_RE_LIST:
        m = pattern.search(text)
        if m:
            return m.group(1)
    raise UpdateCheckParseError("brew formula version not found")


def _is_update_check_due(config: dict) -> bool:
    """TTL gate (spec §3.4).

    Reads ``update.check.enabled`` (default True) and
    ``update.check.ttl_hours`` (default :data:`UPDATE_DEFAULT_TTL_HOURS`)
    from the config. Returns False if disabled. Returns True if the
    throttle marker (:data:`UPDATE_CHECK_LAST_FETCH_PATH`) is missing.
    Otherwise: ``(now - mtime) >= ttl * 3600``.
    """
    c = _cctally()
    check_cfg = (config.get("update", {}) or {}).get("check", {}) or {}
    enabled = check_cfg.get("enabled", True)
    if not enabled:
        return False
    # Channel-flip invalidation (beta-channel, spec 2026-07-21 §3): a
    # configured channel that differs from the last-attempted channel means
    # the cached `latest_version` was resolved for the wrong channel — treat
    # the TTL as expired and refresh immediately. `last_attempt_channel` is
    # stamped from config BEFORE the marker touch in `_do_update_check`, so
    # after one refresh it matches config again — no retry storm. Absent
    # field defaults to "stable" (back-compat with pre-feature state files).
    try:
        configured_channel = c.resolve_update_channel(config)
        prior_state = c._load_update_state()
        last_attempt = (prior_state or {}).get(
            "last_attempt_channel", "stable"
        )
        if configured_channel != last_attempt:
            return True
    except Exception:
        # Never let a state-read hiccup turn the TTL gate into a hard error;
        # fall through to the marker check.
        pass
    ttl_hours = check_cfg.get("ttl_hours", c.UPDATE_DEFAULT_TTL_HOURS)
    try:
        mtime = _cctally_core.UPDATE_CHECK_LAST_FETCH_PATH.stat().st_mtime
    except FileNotFoundError:
        return True
    return (time.time() - mtime) >= ttl_hours * 3600


def _do_update_check() -> None:
    """Single chokepoint for a version-check fetch (spec §3.5).

    Touches the throttle marker FIRST (crash-safety: if the process
    dies mid-fetch, we still won't refetch for the full TTL window —
    avoids hammering the registry on a flapping host). Then resolves
    install method, ensures `current_version` is stamped from CHANGELOG,
    preserves prior `latest_version` if any, and dispatches to the
    per-vector check by `method.method`. On success: write
    `check_status="ok"` + `latest_version_url`. On failure: map the
    typed exception to a `check_status` enum (`rate_limited` /
    `fetch_failed` / `parse_failed`); never lose the prior
    `latest_version`. State is saved unconditionally on the way out.

    Channel-aware (beta-channel, spec 2026-07-21 §3): reads the configured
    release channel and stamps ``last_attempt_channel`` from config BEFORE
    the marker touch + fetch (so a failed channel-switch fetch neither
    retry-storms — marker-first holds — nor mis-attributes stale data). On
    the npm vector, ``channel="beta"`` resolves SemVer-max(beta, latest);
    on a successful complete resolution ``latest_version_channel`` +
    ``resolved_dist_tag`` record what produced ``latest_version``. Brew is
    always stable (Q2). The stable-npm path is byte-identical to before.
    """
    c = _cctally()
    config = load_config()
    channel = c.resolve_update_channel(config)

    # Stamp `last_attempt_channel` from config and PERSIST it BEFORE the
    # marker touch + network fetch. Even if the fetch then crashes, the
    # attempted channel is on disk, so `_is_update_check_due`'s channel-flip
    # bypass sees config==last_attempt and defers to the (now-touched)
    # marker — no retry storm; `latest_version_channel` (written only on
    # success) still names the OLD producer, so no mis-attribution.
    state = c._load_update_state() or {"_schema": 1}
    state["last_attempt_channel"] = channel
    c._save_update_state(state)

    # Touch marker FIRST — crash safety: a dead process mid-fetch must
    # not trigger another fetch within the TTL window.
    _lib_data_dir.require_admitted()
    _cctally_core.UPDATE_CHECK_LAST_FETCH_PATH.parent.mkdir(parents=True, exist_ok=True)
    _cctally_core.UPDATE_CHECK_LAST_FETCH_PATH.touch()

    method = c._detect_install_method(mutate=True)

    state = c._load_update_state() or {"_schema": 1}
    # Belt-and-suspenders: detection preserves other fields, but keep the
    # attempted channel authoritative on the object we save at the end.
    state["last_attempt_channel"] = channel
    cur = _release_read_latest_release_version()
    if cur:
        state["current_version"] = cur[0]
    # Preserve prior `latest_version`; default to current_version if
    # nothing was ever recorded (so banner predicate has a comparable).
    state.setdefault("latest_version", state.get("current_version"))
    state["checked_at_utc"] = _now_utc().isoformat()
    state["check_error"] = None

    try:
        if method.method == "npm":
            if channel == "beta":
                latest, dist_tag = c._resolve_npm_channel_target("beta")
                state["latest_version"] = latest
                state["latest_version_channel"] = "beta"
                state["resolved_dist_tag"] = dist_tag
            else:
                latest = c._check_npm_latest_version()
                state["latest_version"] = latest
                state["latest_version_channel"] = "stable"
                state["resolved_dist_tag"] = "latest"
            state["source"] = "npm-registry"
        elif method.method == "brew":
            # Brew tracks stable only (Q2) — no dist-tag concept. The
            # beta+brew advisory rides on the CLI --check / doctor surfaces,
            # not here.
            latest = c._check_brew_latest_version()
            state["latest_version"] = latest
            state["latest_version_channel"] = "stable"
            state["resolved_dist_tag"] = None
            state["source"] = "github-formula"
        else:
            # Unknown install method — no remote check possible
            # (manual-fallback bucket per §2.4). Reset `latest_version`
            # to `current_version` so the banner predicate's
            # `_semver_gt(lat, cur)` returns False; preserving a prior
            # npm/brew latest here would advertise an update that
            # `cctally update` cannot apply (install method is now
            # unknown). The setdefault above is insufficient because
            # state may already carry a `latest_version` from an
            # earlier npm/brew install before the user switched to a
            # source checkout. Same suppression flows to the dashboard
            # amber badge, which reads `latest_version` directly.
            state["latest_version"] = state.get("current_version")
            state["check_status"] = "unavailable"
            c._save_update_state(state)
            return
        # Success: build the public-mirror release tag URL.
        state["latest_version_url"] = (
            f"https://github.com/{c.PUBLIC_REPO}/releases/tag/v{state['latest_version']}"
        )
        state["check_status"] = "ok"
    except UpdateCheckRateLimited as e:
        state["check_status"] = "rate_limited"
        state["check_error"] = str(e)[:200]
    except (UpdateCheckNetworkError, UpdateCheckHTTPError) as e:
        state["check_status"] = "fetch_failed"
        state["check_error"] = str(e)[:200]
    except UpdateCheckParseError as e:
        state["check_status"] = "parse_failed"
        state["check_error"] = str(e)[:200]
    finally:
        c._save_update_state(state)


#: The environment the next `_spawn_detached` call on this thread merges into
#: its child's (#939 D5): the detached Codex workers' attempt id travels this
#: way, so the spawn sites keep calling `_spawn_detached(command)` and every
#: one-argument test double of it keeps working.
_DETACHED_ENV = threading.local()


class detached_env:
    """Scope ``mapping`` onto every `_spawn_detached` call this thread makes
    inside the ``with`` block (#939 D5)."""

    def __init__(self, mapping):
        self.mapping = dict(mapping or {})
        self.previous = None

    def __enter__(self):
        self.previous = getattr(_DETACHED_ENV, "mapping", None)
        _DETACHED_ENV.mapping = {**(self.previous or {}), **self.mapping}
        return self.mapping

    def __exit__(self, *_exc):
        _DETACHED_ENV.mapping = self.previous
        return False


def detached_env_current() -> dict:
    """The mapping `_spawn_detached` would merge on this thread right now."""
    return dict(getattr(_DETACHED_ENV, "mapping", None) or {})


def take_detached_pid() -> "int | None":
    """The pid of the child the last `_spawn_detached` call on this thread
    launched, cleared as it is read (#939 D5: the Codex worker spawner records
    it as the attempt's ``spawnPid``). ``None`` after a failed spawn, or when
    a test double replaced `_spawn_detached`."""
    pid = getattr(_DETACHED_ENV, "pid", None)
    _DETACHED_ENV.pid = None
    return pid


# #862 FIX5 item 2: every detached child this process launched, until it is
# reaped. A detached worker is its own session leader but still this
# process's child, so one that exits stays a zombie until this process waits
# for it; D-R6 listed an exited prune drain as a zombie of the dashboard for
# 749 s. `reap_detached_children` waits for every exited one (non-blocking
# `Popen.poll`, `waitpid(WNOHANG)` on its pid), which the dashboard runs once
# per sync iteration (#862 §1 F2.4(e)). Every spawn also reaps and drops the
# children that already exited (`_remember_detached_child`, FIX14 item 3), so
# a process that never runs the dashboard's reap (the TUI, any long-lived
# spawner of Codex workers, update checks or telemetry) keeps no zombie past
# its next spawn and the list stays bounded, as subprocess's own cleanup did
# for an unreferenced handle before FIX5. A drain that execs into its verify
# keeps its pid, so its handle reaps the verify.
_DETACHED_CHILDREN: "list[tuple[subprocess.Popen, str]]" = []
_DETACHED_CHILDREN_LOCK = threading.Lock()


def _reap_detached_children_locked() -> list:
    """Under ``_DETACHED_CHILDREN_LOCK``: wait for every exited child, drop
    it, and return ``(pid, command)`` of each."""
    reaped: list = []
    kept: list = []
    for proc, command in _DETACHED_CHILDREN:
        try:
            finished = proc.poll() is not None
        except Exception:  # noqa: BLE001 — a lost child is not ours to keep
            finished = True
        if finished:
            reaped.append((int(proc.pid), command))
        else:
            kept.append((proc, command))
    _DETACHED_CHILDREN[:] = kept
    return reaped


def _remember_detached_child(proc, command: str) -> None:
    with _DETACHED_CHILDREN_LOCK:
        _reap_detached_children_locked()
        _DETACHED_CHILDREN.append((proc, str(command)))


def reap_detached_children() -> "tuple[tuple[int, str], ...]":
    """Wait for every exited detached child; ``(pid, command)`` of each."""
    with _DETACHED_CHILDREN_LOCK:
        return tuple(_reap_detached_children_locked())


def _spawn_detached_pid(command: str, *, env: "dict | None" = None) -> "int | None":
    """`_spawn_detached`'s launch with its environment merge, returning the
    child's pid (``None`` when the spawn raised)."""
    extra = {**detached_env_current(), **(env or {})}
    _detached_spawn_trap(command)
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.realpath(sys.argv[0]), command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=({**os.environ, **extra} if extra else None),
        )
    except Exception:
        # Fire-and-forget: never let a spawn failure propagate.
        return None
    _remember_detached_child(proc, command)
    _admit_detached_child(proc)
    try:
        # #939 R8-04: keep the handle, so a worker-liveness probe can see
        # that this child exited without `os.waitid` (macOS Python < 3.13).
        import _lib_codex_worker_lifecycle as lifecycle
        lifecycle.remember_launch(proc, attempt=extra.get(lifecycle.ATTEMPT_ENV))
    except Exception:  # noqa: BLE001 — bookkeeping never fails a spawn
        pass
    return proc.pid


def _spawn_detached(command: str, *, env: "dict | None" = None) -> bool:
    """Fire-and-forget a hidden self-subcommand as a detached worker.

    Returns whether the spawn was issued. The two update/telemetry callers
    ignore it — they have no alternative to fall back on — but the deferred
    Codex quota verification needs to distinguish "handed off" from "could not
    hand off", because the operation it is deferring is one it must NOT then
    run inline.

    Detached `subprocess.Popen` with `start_new_session=True` so a parent
    exit (the user closes the shell) doesn't propagate SIGHUP to the child;
    stdin/stdout/stderr all `/dev/null` so the child can't pollute the
    parent's terminal; exceptions swallowed so a failed spawn can't break
    the parent command. Shared launch boilerplate for both dedicated
    background workers below — `_update-check` and `_telemetry-beat` stay
    deliberately separate spawns (spec review finding #1) and share only
    this Popen shape.

    ``env`` (and any `detached_env` scope on this thread) is merged into a copy
    of this process's environment; with neither, the child inherits it as
    before (#939 D5). The child's pid is kept for `take_detached_pid`, so the
    spawn sites keep calling this one-argument form and its test doubles keep
    working.
    """
    pid = _spawn_detached_pid(command, env=env)
    _DETACHED_ENV.pid = pid
    return pid is not None


def _spawn_detached_with_pid(
    command: str, *, env: "dict | None" = None,
) -> "int | None":
    """`_spawn_detached`'s launch shape, returning the child's pid.

    The detached stats rebuild workers (#997 D8) record each launch's pid and
    start identity and hand the child its launch id through ``env``, so they
    need the pid that `_spawn_detached`'s bool contract (kept for its other
    callers) does not carry. ``None`` when the spawn raised.
    """
    _detached_spawn_trap(command)
    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.realpath(sys.argv[0]), command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    except Exception:
        return None
    _remember_detached_child(proc, command)
    _admit_detached_child(proc)
    return proc.pid


def _exec_after_bulk_fence(exec_fn, entrypoint, argv, before_exec=None) -> None:
    """#1157 §3.3: replace this process's image only after its bulk
    children are ended and reaped (`shutdown_fence`), so none outlives the
    image as an orphan holding store locks. The Antigravity reader ends too
    (#1146): its child holds the data folder, and its copies of conversations
    stay while this process lives. A failed exec reopens the coordinator and
    starts the reader again: the dashboard keeps serving. ``before_exec`` runs
    last, and what it raises counts as a failed exec (#1185)."""
    import _lib_bulk_pass
    antigravity = sys.modules.get("_cctally_dashboard_antigravity")
    reader = antigravity.active_worker() if antigravity is not None else None
    _lib_bulk_pass.shutdown_fence()
    if reader is not None:
        reader.stop()
    try:
        if before_exec is not None:
            before_exec()
        exec_fn(entrypoint, argv)
    except BaseException:
        _lib_bulk_pass.reopen_after_fence()
        if reader is not None:
            reader.start()
        raise


def _detached_spawn_trap(command: str) -> None:
    """#1157 §3.3: a `_bulk-pass` child never spawns detached; every
    launcher it can reach captures its launch first, so one that gets here
    escaped capture (and its worker would overlap the admission point)."""
    import _lib_bulk_pass
    _lib_bulk_pass.assert_spawn_allowed(command)


def _admit_detached_child(proc) -> None:
    """#1157 §3.5: hand the child to the admission reservation the launcher
    bound on this thread, which holds the slot until the child is reaped."""
    try:
        import _lib_child_admission
        _lib_child_admission.attach_current(proc)
    except Exception:  # noqa: BLE001 — bookkeeping never fails a spawn
        pass


def _spawn_background_update_check() -> None:
    """Fire-and-forget the hidden ``_update-check`` worker (spec §3.6)."""
    _spawn_detached("_update-check")


def cmd_update_check_internal(args) -> int:
    """Hidden ``_update-check`` subcommand handler (spec §3.6).

    The detached-refresh worker — not user-facing. Logs lifecycle
    events to ``update.log`` and rotates if needed. Returns 0 also after an
    error, which is logged. The parent never reads the exit code, which is 3
    when the data folder leaves during the check (#1001).
    """
    c = _cctally()
    try:
        with _open_update_log() as log_fd:
            _log_update_event(log_fd, "CHECK_START")
            c._do_update_check()
            _log_update_event(log_fd, "CHECK_EXIT", rc=0)
    except Exception as e:
        try:
            with _open_update_log() as log_fd:
                _log_update_event(log_fd, "CHECK_EXIT", rc=1, error=str(e)[:200])
        except Exception:
            pass
    c._rotate_update_log_if_needed()
    return 0


def _spawn_background_telemetry_beat() -> None:
    """Fire-and-forget the hidden ``_telemetry-beat`` worker.

    A DEDICATED detached worker, deliberately separate from
    ``_update-check`` (spec review finding #1): the anonymous install-count
    beat must never share a process, throttle marker, or failure mode with
    the update check. Only the launch boilerplate is shared, via
    ``_spawn_detached``."""
    _spawn_detached("_telemetry-beat")


def cmd_telemetry_beat_internal(args) -> int:
    """Hidden ``_telemetry-beat`` subcommand handler.

    The detached anonymous-install-count worker. It does the beat and
    NOTHING else — critically it must NOT read or write any update-check
    state (spec review finding #1: a dedicated worker fully decoupled
    from ``_update-check``). Always returns 0 so the parent's
    spawn-and-forget contract holds. The try/except wraps both the
    ``load_config`` read and ``do_telemetry_beat`` (which only guarantees
    the network POST is swallowed, not that pure helper defects can't
    raise), and its return value is unused."""
    c = _cctally()
    try:
        config = c.load_config()
        c.do_telemetry_beat(config)
    except Exception:
        pass
    return 0


# === User-facing `cctally update` (spec §4) ===
# `cmd_update` routes by mode flag. Mode flags are mutually exclusive
# (argparse enforces it; the dispatcher's redundant check is defense in
# depth for programmatic callers and a clearer error message). The
# install path is staged across two tasks: Task 4 lands the validation
# gates and the user-mode `--check` rendering, then raises
# NotImplementedError for actual execution. Task 5 fills in execvp +
# streaming.

# Sentinel for `--skip` with no positional argument — argparse `const`
# doesn't accept `None` (collides with the absent-flag default). At
# dispatch time the sentinel is replaced with `state.latest_version`.
SKIP_USE_STATE_LATEST = "_USE_STATE_LATEST"


def _format_update_command(method: str, version: str | None) -> str:
    """One-line shell recipe used by both --check renderers and the
    install-path manual fallback. Brew has no versioned formulae, so
    the version arg is ignored there (callers gate it earlier)."""
    if method == "brew":
        return "brew update --quiet && brew upgrade cctally"
    if method == "npm":
        v = version if version else "latest"
        return f"npm install -g cctally@{v}"
    return ""


# Advisory shown on the beta channel for a brew install: brew IS the stable
# channel (Q2), so a beta opt-in on brew resolves stable + this line.
BREW_BETA_ADVISORY = (
    "beta channel unavailable for brew installs — use npm or source"
)


def _resolved_install_target(state: dict, channel: str) -> "str | None":
    """The exact version a bare (unpinned) beta-channel npm install targets.

    On the beta channel, npm installs the EXACT resolved version
    (`npm install -g cctally@X.Y.Z`), never bare `@beta` — whose registry
    target can disagree with the advertised SemVer-max(beta, latest) and
    which doesn't exist in the transition window. Returns the cached
    `latest_version` (the resolved max, written by the check pipeline) for
    an npm beta channel, else ``None`` (stable → `@latest`; brew has no
    versioned formulae). Callers pass the explicit `--version` pin ahead of
    this — the pin always wins.
    """
    method = (state.get("install") or {}).get("method", "unknown")
    if method == "npm" and channel == "beta":
        return state.get("latest_version")
    return None


def _beta_refresh_fallback_message(state: dict) -> str:
    """Actionable diagnostic for an install-time beta refresh failure."""
    cached = state.get("latest_version")
    status = state.get("check_status") or "fetch_failed"
    detail = state.get("check_error")
    reason = f"{status}: {detail}" if detail else str(status)
    if cached:
        return (
            f"could not refresh beta update target ({reason}); using cached "
            f"{cached}. Check npm registry access or rerun with "
            "`cctally update --version X.Y.Z`."
        )
    return (
        f"could not refresh beta update target ({reason}); no cached target "
        "is available. Check npm registry access or rerun with "
        "`cctally update --version X.Y.Z`."
    )


def _resolve_install_operation_target(
    method: InstallMethod,
    state: dict,
    channel: str,
    *,
    explicit_version: "str | None",
    persist_refresh: bool,
) -> "tuple[str | None, dict, str | None]":
    """Resolve one user-initiated install's truthful target.

    Explicit pins and every non-beta-npm path are byte-preserving pass-throughs.
    An unpinned npm beta operation resolves the live SemVer-max(beta, latest)
    before no-op/downgrade decisions. Real installs reuse the canonical check
    pipeline (including marker-first and last-known-good persistence); dry-runs
    perform the same registry resolution against an in-memory state copy so
    their no-mutation contract remains exact.

    Returns ``(target, effective_state, warning)``. A failed refresh falls back
    to the cached target when one exists and supplies an actionable warning.
    """
    c = _cctally()
    if explicit_version is not None:
        return (explicit_version, state, None)
    if method.method != "npm" or channel != "beta":
        return (c._resolved_install_target(state, channel), state, None)

    effective = dict(state)
    prior_cached_target = state.get("latest_version")
    warning = None
    if persist_refresh:
        c._do_update_check()
        effective = c._load_update_state() or effective
        if effective.get("check_status") != "ok":
            warning = _beta_refresh_fallback_message(effective)
    else:
        try:
            latest, dist_tag = c._resolve_npm_channel_target("beta")
            effective["latest_version"] = latest
            effective["latest_version_channel"] = "beta"
            effective["resolved_dist_tag"] = dist_tag
        except UpdateCheckRateLimited as e:
            effective["check_status"] = "rate_limited"
            effective["check_error"] = str(e)[:200]
        except (UpdateCheckNetworkError, UpdateCheckHTTPError) as e:
            effective["check_status"] = "fetch_failed"
            effective["check_error"] = str(e)[:200]
        except UpdateCheckParseError as e:
            effective["check_status"] = "parse_failed"
            effective["check_error"] = str(e)[:200]
        else:
            effective["check_status"] = "ok"
            effective["check_error"] = None
        if effective.get("check_status") != "ok":
            warning = _beta_refresh_fallback_message(effective)

    # `_do_update_check` defaults a never-seen `latest_version` to the running
    # version so banner formatting remains comparable. That synthetic value is
    # not a last-known-good registry target and must not turn a failed first
    # install-time refresh into a misleading successful no-op.
    target = prior_cached_target if warning else effective.get("latest_version")
    if target is None:
        missing_cache_state = dict(effective)
        missing_cache_state.pop("latest_version", None)
        raise UpdateError(
            _beta_refresh_fallback_message(missing_cache_state)
        )
    return (target, effective, warning)


def _resolved_update_command(state: dict, config: "dict | None") -> str:
    """Channel-aware install command for the `--check` renderers / envelope.

    Stable and brew are byte-identical to `_format_update_command(method,
    None)`. On an npm beta channel it pins the exact resolved version
    (`cctally@X.Y.Z`) so every surface — CLI `--check`, `--json`, dashboard
    badge/modal — advertises the same target and command.
    """
    c = _cctally()
    method = (state.get("install") or {}).get("method", "unknown")
    channel = c.resolve_update_channel(config or {})
    target = _resolved_install_target(state, channel)
    if target:
        return c._format_update_command(method, target)
    return c._format_update_command(method, None)


def _prerelease_note(current: str) -> str | None:
    """Spec §1.8 — prerelease users get a one-shot informational note in
    `--check` output. Returns the canned two-line message verbatim per
    spec when `current` looks like a prerelease (`X.Y.Z-id.N` form), else
    None. Wording is exact-string contract — tests pin it."""
    if "-" not in current:
        return None
    return (
        f"You're on prerelease {current}; this banner suggests stable.\n"
        "To track prereleases, manage manually: npm install -g cctally@next"
    )


def _format_update_check_json(
    state: dict[str, Any], suppress: dict[str, Any],
    config: "dict | None" = None,
) -> dict[str, Any]:
    """JSON shape for `cctally update --check --json` (spec §4.4).

    ``config`` is optional and defaults to stable — passing ``None`` keeps
    the stable envelope byte-identical to before. On an npm beta channel,
    ``update_command`` pins the exact resolved version (spec 2026-07-21 §3).
    """
    c = _cctally()
    cur = state.get("current_version")
    lat = state.get("latest_version")
    method = (state.get("install") or {}).get("method", "unknown")
    skipped = lat in suppress.get("skipped_versions", []) if lat else False
    in_remind_window = False
    remind = suppress.get("remind_after")
    if remind is not None and lat is not None:
        try:
            if not c._semver_gt(lat, remind["version"]):
                until = dt.datetime.fromisoformat(remind["until_utc"])
                if _now_utc() < until:
                    in_remind_window = True
        except (KeyError, ValueError):
            pass
    available = False
    if cur and lat:
        try:
            available = (
                c._semver_gt(lat, cur)
                and not skipped
                and not in_remind_window
            )
        except ValueError:
            available = False
    return {
        "_schema": 1,
        "current_version": cur,
        "latest_version": lat,
        "available": available,
        "method": method,
        "update_command": c._resolved_update_command(state, config),
        "release_notes_url": state.get("latest_version_url"),
        "check_status": state.get("check_status"),
        "check_error": state.get("check_error"),
        "checked_at_utc": state.get("checked_at_utc"),
        "suppress": {
            "skipped": skipped,
            "remind_after_utc": (
                remind.get("until_utc") if isinstance(remind, dict) else None
            ),
        },
        "prerelease_note": c._prerelease_note(cur) if cur else None,
    }


_UPDATE_METHOD_HUMAN_LABEL = {
    "brew": "Homebrew",
    "npm": "npm",
    "unknown": "unknown",
}


def _format_update_check_human(
    state: dict[str, Any], suppress: dict[str, Any],
    config: "dict | None" = None,
) -> str:
    """Multi-line plaintext block for `cctally update --check` (spec §4.4).

    Two-space-column table layout: every label left-padded to width 10
    (`Will run` is the longest at 8 chars + 2-space gutter). Method row
    appends `  (auto-detected)` per spec example. Up-to-date / unknown
    variants append a fallback line below the table.

    ``config`` is optional and defaults to stable — passing ``None`` keeps
    the stable output byte-identical. On an npm beta channel the `Will run`
    line pins the exact resolved version; a beta opt-in on brew appends the
    ``BREW_BETA_ADVISORY`` line (brew tracks stable only, Q2).
    """
    c = _cctally()
    channel = c.resolve_update_channel(config or {})
    cur = state.get("current_version") or "unknown"
    lat = state.get("latest_version") or "unknown"
    method = (state.get("install") or {}).get("method", "unknown")
    url = state.get("latest_version_url")
    status = state.get("check_status")
    err = state.get("check_error")
    cooked_available = False
    if state.get("current_version") and state.get("latest_version"):
        try:
            cooked_available = c._semver_gt(lat, cur) and \
                lat not in suppress.get("skipped_versions", [])
        except ValueError:
            cooked_available = False

    method_label = _UPDATE_METHOD_HUMAN_LABEL.get(method, method)
    lines = [
        f"{'Current':<10}{cur}",
        f"{'Latest':<10}{lat}",
        f"{'Method':<10}{method_label}  (auto-detected)",
    ]
    will_run = c._resolved_update_command(state, config)
    if will_run:
        lines.append(f"{'Will run':<10}{will_run}")
    if url:
        lines.append(f"{'Notes':<10}{url}")
    if status and status != "ok":
        status_value = status + (f" ({err})" if err else "")
        lines.append(f"{'Status':<10}{status_value}")
    if channel == "beta" and method == "brew":
        # Brew IS the stable channel (Q2). Surface the advisory so a beta
        # opt-in on brew explains why it resolves stable.
        lines.append(f"{'Channel':<10}{c.BREW_BETA_ADVISORY}")
    lines.append("")
    if method == "unknown":
        # No remote check is possible for source / dev installs; render
        # the manual fallback rather than the "you're up to date" lie.
        lines.append(
            "Automatic update unavailable for this install. Visit "
            f"{url or 'https://github.com/' + c.PUBLIC_REPO + '/releases'} "
            "to install manually."
        )
    elif cooked_available:
        lines.append("Run `cctally update` to install.")
    else:
        lines.append("You're up to date.")
    note = c._prerelease_note(cur)
    if note:
        lines.append("")
        lines.append(note)
    return "\n".join(lines)


def _do_update_skip(version_arg: str) -> int:
    """`cctally update --skip [VERSION]` — record a skipped version."""
    c = _cctally()
    if version_arg == SKIP_USE_STATE_LATEST:
        state = c._load_update_state()
        if state is None or not state.get("latest_version"):
            print(
                "cctally update: no version in cache to skip; run "
                "`cctally update --check` first",
                file=sys.stderr,
            )
            return 1
        version = state["latest_version"]
    else:
        if not c._SEMVER_RE.match(version_arg):
            print(
                f"cctally update: invalid version {version_arg!r} "
                "(expected X.Y.Z[-id.N])",
                file=sys.stderr,
            )
            return 2
        version = version_arg
    suppress = c._load_update_suppress()
    skipped = list(suppress.get("skipped_versions", []))
    if version not in skipped:
        skipped.append(version)
    suppress["skipped_versions"] = skipped
    suppress.setdefault("_schema", 1)
    c._save_update_suppress(suppress)
    print(
        f"Skipped cctally {version}. You won't be reminded about this version."
    )
    return 0


def _do_update_remind_later(days: int) -> int:
    """`cctally update --remind-later [DAYS]` — defer banner for N days."""
    c = _cctally()
    if not (1 <= days <= 365):
        print(
            f"cctally update: --remind-later must be 1..365 (got {days})",
            file=sys.stderr,
        )
        return 2
    state = c._load_update_state()
    if state is None or not state.get("latest_version"):
        print(
            "cctally update: no version in cache to defer; run "
            "`cctally update --check` first",
            file=sys.stderr,
        )
        return 1
    until = (_now_utc() + dt.timedelta(days=days)).isoformat()
    suppress = c._load_update_suppress()
    suppress["remind_after"] = {
        "version": state["latest_version"],
        "until_utc": until,
    }
    suppress.setdefault("_schema", 1)
    c._save_update_suppress(suppress)
    print(
        f"Will remind in {days} day{'s' if days != 1 else ''} "
        "(or sooner if a newer version drops)."
    )
    return 0


_UPDATE_CHECK_JSON_UNAVAILABLE_ENVELOPE = {
    "_schema": 1,
    "current_version": None,
    "latest_version": None,
    "available": False,
    "method": "unknown",
    "update_command": None,
    "release_notes_url": None,
    "check_status": "unavailable",
    "check_error": "state unavailable",
    "checked_at_utc": None,
    "suppress": {"skipped": False, "remind_after_utc": None},
    "prerelease_note": None,
}


def _do_update_check_user(*, force: bool, output_json: bool) -> int:
    """`cctally update --check` — user-facing version-check render.

    `_do_update_check()` translates known failure modes (network,
    parse, rate-limit) into `check_status` fields on the state file
    via its own internal try/except (Task 3, spec §3.5); any unexpected
    exception that escapes is a real bug and is left to surface in the
    outer error log. The post-command banner hook in `main()` already
    isolates banner failures.

    Refresh gate matches the user-facing docs (`docs/commands/update.md`):
    `--check` refreshes when TTL has elapsed; `--force` bypasses the TTL
    gate to refresh even on a fresh cache. Synchronous refresh here also
    pre-empts the post-command background spawn — `_do_update_check`
    touches `update-check.last-fetch` first, so `_is_update_check_due`
    returns False by the time the hook runs.
    """
    c = _cctally()
    config = load_config()
    if force or c._is_update_check_due(config):
        c._do_update_check()
    state = c._load_update_state()
    if state is None:
        # Still nothing on disk — try once even with a fresh TTL marker
        # so the first invocation isn't a content-free "state unavailable".
        c._do_update_check()
        state = c._load_update_state()
    if state is None:
        if output_json:
            # Emit a parseable minimal envelope so JSON consumers always
            # get a payload; rc stays 0 (best-effort, matches the
            # `cmd_refresh_usage` precedent that network failures are
            # not user-actionable errors). Spec §4.4.
            print(
                json.dumps(_UPDATE_CHECK_JSON_UNAVAILABLE_ENVELOPE, indent=2)
            )
            return 0
        print("cctally update: state unavailable", file=sys.stderr)
        return 0
    suppress = c._load_update_suppress()
    if output_json:
        print(json.dumps(
            c._format_update_check_json(state, suppress, config), indent=2
        ))
    else:
        print(c._format_update_check_human(state, suppress, config))
    return 0


def _preflight_install(method: InstallMethod, version: str | None) -> None:
    """Validate the install plan before any subprocess runs (spec §5.1).

    Ordered checks (each raises and short-circuits the rest):
      1. method != "unknown" — manual-fallback bucket per §2.4.
      2. version (if not None) matches `_SEMVER_RE` — `X.Y.Z` or
         `X.Y.Z-prerelease`.
      3. (method, version) compatibility — brew has no versioned
         formulae; pinned-version installs must be done manually.
      4. npm-only: the `<prefix>/bin` directory must be writable; if
         not, surface the sudo / `npm config set prefix` recipes
         instead of letting npm fail with EACCES inside the run.

    Raises :class:`UpdateValidationError` for input-validation failures
    (rc=2 at the boundary): invalid --version syntax, --version+brew
    combo. Raises :class:`UpdateError` for environment / runtime
    failures (rc=1 at the boundary): unknown install method, npm
    prefix not writable.

    Brew preflight is intentionally a no-op beyond the version-combo
    check (codex review #2): homebrew installs into ``libexec/bin/``,
    so ``realpath`` lands inside the keg, not the brew bin prefix; brew
    has its own permission model and ``brew doctor`` is the diagnostic
    users already know.
    """
    c = _cctally()
    if method.method == "unknown":
        raise UpdateError(
            "Install method is 'unknown' — automatic update unavailable.\n"
            "If you installed from source: cd <your cctally repo> && git pull && bin/symlink"
        )
    if version is not None and not c._SEMVER_RE.match(version):
        raise UpdateValidationError(
            f"Invalid version: {version!r} (expected X.Y.Z or X.Y.Z-id.N)"
        )
    if method.method == "brew" and version is not None:
        raise UpdateValidationError(
            "Pinned-version install is not supported on Homebrew "
            "(no versioned formulae).\n"
            "To install a specific version manually:\n"
            f"  brew uninstall cctally\n"
            f"  brew install https://github.com/{c.PUBLIC_REPO}/releases/download/v{version}/cctally-{version}.tar.gz"
        )
    if method.method == "npm":
        prefix_bin = os.path.join(method.npm_prefix, "bin")
        if not os.access(prefix_bin, os.W_OK):
            raise UpdateError(
                f"npm prefix '{prefix_bin}' is not writable.\n"
                f"Run with sudo: sudo npm install -g cctally@{version or 'latest'}\n"
                "Or relocate: npm config set prefix ~/.npm-global"
            )
    # brew: NO preflight beyond the --version combo check above
    # (codex review #2 amendment to spec §5.1).


def _build_update_steps(
    method: InstallMethod, version: str | None
) -> list[tuple[str, list[str]]]:
    """Build the ordered list of subprocess steps for an install plan.

    Each step is ``(human_name, argv)`` where ``human_name`` is the
    label rendered in dry-run output and the dashboard live-stream
    modal, and ``argv`` is the list passed to ``subprocess.Popen`` (no
    shell). Brew is two steps (``brew update`` then ``brew upgrade
    cctally``) per spec §5.2 + Q6a — splitting them gives diagnostic
    clarity (a stale tap manifesting as a hung ``brew update`` is
    distinguishable from an ``upgrade`` failure). npm is one step.
    """
    if method.method == "brew":
        return [
            ("brew update", ["brew", "update", "--quiet"]),
            ("brew upgrade cctally", ["brew", "upgrade", "cctally"]),
        ]
    if method.method == "npm":
        target = f"cctally@{version}" if version else "cctally@latest"
        return [("npm install -g", ["npm", "install", "-g", target])]
    raise AssertionError(
        f"step builder called with method={method.method!r} "
        "(should have been rejected by _preflight_install)"
    )


def _run_streaming(
    cmd: list[str],
    *,
    on_stdout: Callable[[str], None],
    on_stderr: Callable[[str], None],
    log_fd,
) -> int:
    """Run ``cmd``, line-buffer stdout/stderr to callbacks, append to log.

    Two-thread pump (one per stream) → callbacks + log lines. Each log
    line is ``<iso-utc> <STREAM> <raw-line>`` so a grep for the stream
    label still recovers the chronological order even when stdout and
    stderr interleave at sub-line resolution. ``proc.wait()`` is the
    synchronization point; the pump threads are daemons so a crash in
    the parent doesn't leave them lingering.

    Used by:
      - the CLI install path (Task 5; this file) where ``on_stdout`` /
        ``on_stderr`` print to the parent's stdout/stderr;
      - the dashboard ``UpdateWorker`` thread (Task 6) where the
        callbacks push lines into a per-stream ring buffer for SSE.

    Stdin is inherited from the parent — the wrapped commands
    (``brew update``, ``npm install -g``) take no input; piping
    ``DEVNULL`` would just add a syscall.
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1,
        text=True,
    )

    def pump(stream, cb, label):
        for line in stream:
            cb(line.rstrip("\n"))
            if log_fd is not None:
                log_fd.write(f"{_now_utc().isoformat()} {label} {line}")
                log_fd.flush()
        stream.close()

    t_out = threading.Thread(
        target=pump, args=(proc.stdout, on_stdout, "STDOUT"), daemon=True
    )
    t_err = threading.Thread(
        target=pump, args=(proc.stderr, on_stderr, "STDERR"), daemon=True
    )
    t_out.start()
    t_err.start()
    proc.wait()
    t_out.join()
    t_err.join()
    return proc.returncode


def _do_update_install(
    *, version: str | None, dry_run: bool, output_json: bool
) -> int:
    """`cctally update` (no mode flag) — install execution (spec §5).

    Task-4 inline gates moved into :func:`_preflight_install`. Real
    install: acquire lock → log INSTALL_START → run each step (logging
    STEP_START/STEP_EXIT), bail on the first non-zero rc → log
    INSTALL_SUCCESS → release lock + rotate log in finally.

    Dry-run path passes ``mutate=False`` to detection (codex review
    fix #4), prints "Would run: ..." (or one JSON-line per step) for
    each planned step, and exits 0 without touching the lock or
    running any subprocesses.

    Raises :class:`UpdateError` (rc=1 at boundary) for unknown method
    / write-perm-denied; :class:`UpdateValidationError` (rc=2) for
    invalid --version / --version+brew. The boundary distinction is
    enforced by :func:`cmd_update`'s try/except below.

    Channel-aware (beta-channel, spec 2026-07-21 §3): a bare (unpinned)
    npm install on the beta channel targets the EXACT resolved version
    (`cctally@X.Y.Z`), never bare `@beta`; a bare install (either channel)
    refuses as a no-op (exit 0) when the resolved target is not SemVer-newer
    than the installed version — this makes a beta→stable flip-back safe
    (no silent downgrade to `@latest`). An explicit `--version` pin always
    overrides both. Brew tracks stable only (Q2): a beta opt-in on brew
    prints the advisory and proceeds as a stable upgrade.
    """
    c = _cctally()
    method = c._detect_install_method(mutate=not dry_run)
    config = load_config()
    channel = c.resolve_update_channel(config)
    state = c._load_update_state() or {}

    # A user-initiated bare beta operation refreshes before exact-target
    # selection and before the no-op/downgrade guard. Dry-run resolves the same
    # live target without writing state or the throttle marker.
    resolved_version, state, refresh_warning = (
        _resolve_install_operation_target(
            method,
            state,
            channel,
            explicit_version=version,
            persist_refresh=not dry_run,
        )
    )
    if refresh_warning:
        print(f"Warning: {refresh_warning}", file=sys.stderr)

    # Downgrade refusal for a BARE (unpinned) install: no-op + exit 0 when
    # the resolved target is not SemVer-newer than the installed version.
    if version is None and method.method in ("npm", "brew"):
        target = resolved_version or state.get("latest_version")
        current = state.get("current_version")
        if target and current:
            try:
                newer = c._semver_gt(target, current)
            except ValueError:
                newer = True  # can't compare → don't block a real upgrade
            if not newer:
                print(
                    f"cctally is already up to date on the {channel} channel "
                    f"(installed {current}, latest {target}). Nothing to do.\n"
                    "To install a specific version anyway, run "
                    "`cctally update --version X.Y.Z`."
                )
                return 0

    # Brew tracks stable only (Q2): surface the advisory, then proceed as a
    # normal (stable) brew upgrade.
    if channel == "beta" and method.method == "brew":
        print(f"Note: {c.BREW_BETA_ADVISORY}.")

    c._preflight_install(method, resolved_version)
    steps = c._build_update_steps(method, resolved_version)
    if dry_run:
        for name, cmd in steps:
            if output_json:
                print(json.dumps({"step": name, "would_run": cmd}))
            else:
                quoted = " ".join(shlex.quote(c2) for c2 in cmd)
                print(f"Would run: {quoted}")
        return 0
    lock_fd = c._acquire_update_lock()
    try:
        with _open_update_log() as log_fd:
            _log_update_event(log_fd, "INSTALL_START", method=method.method)
            for step_name, cmd in steps:
                _log_update_event(log_fd, "STEP_START", name=step_name)
                rc = c._run_streaming(
                    cmd,
                    on_stdout=lambda line: print(line, file=sys.stdout, flush=True),
                    on_stderr=lambda line: print(line, file=sys.stderr, flush=True),
                    log_fd=log_fd,
                )
                _log_update_event(log_fd, "STEP_EXIT", name=step_name, rc=rc)
                if rc != 0:
                    return 1
            _log_update_event(log_fd, "INSTALL_SUCCESS")
            # Stamp the EXACT installed version (the beta-resolved target
            # when unpinned on beta; else the pin / fresh-CHANGELOG fallback).
            c._stamp_install_success_to_state(resolved_version, method)
            return 0
    finally:
        c._release_update_lock(lock_fd)
        c._rotate_update_log_if_needed()


# === Dashboard execvp re-entry (spec §5.7; #868) ===
# ORIGINAL_SYS_ARGV / ORIGINAL_ENTRYPOINT are captured at dashboard
# server boot in cmd_dashboard (in bin/cctally, written via
# ``global ORIGINAL_SYS_ARGV, ORIGINAL_ENTRYPOINT`` so the running
# binary's view of argv survives the in-place execvp). They stay
# defined in bin/cctally so cmd_dashboard's write site is unchanged
# and tests that ``monkeypatch.setitem(ns, "ORIGINAL_SYS_ARGV", …)``
# propagate to this read site.
#
# _resolve_execvp_target uses them to return (entrypoint, exec_argv)
# for os.execvp:
#   - npm: the interpreter the Node shim would use (CCTALLY_PYTHON, else
#     python3 on PATH) on the install's bin/cctally. Re-entering the shim
#     would add a Node process per restart, because the shim starts Python
#     with spawnSync and waits for it (#868).
#   - brew: entrypoint = <brew>/bin/cctally → symlink into the
#     post-upgrade Python script with its rewritten shebang.
#   - Fallback when shutil.which("cctally") returned None: use
#     sys.argv[0] directly.
# The install watcher (#868) and UpdateWorker both refuse a target that
# _execvp_target_problem rejects.


def _install_root_for_entrypoint(entrypoint: "str | None") -> "pathlib.Path | None":
    """Install root behind a user-facing entrypoint, resolved afresh (#868).

    npm: ``<prefix>/bin/cctally`` → ``…/node_modules/cctally/bin/cctally-npm-shim.js``
    → ``…/node_modules/cctally``. Homebrew: ``<prefix>/bin/cctally`` →
    ``Cellar/cctally/<v>/libexec/bin/cctally`` → ``…/libexec``, where the
    formula installs ``CHANGELOG.md``. The process's own ``CHANGELOG_PATH`` is
    never used for this: it stays inside the install the process booted from.
    """
    if not entrypoint:
        return None
    try:
        real = pathlib.Path(os.path.realpath(entrypoint))
    except (OSError, ValueError):
        return None
    if real.parent.name != "bin":
        return None
    return real.parent.parent


def _read_changelog_version_at(root) -> "str | None":
    """Latest stamped version in ``<root>/CHANGELOG.md``, or None."""
    try:
        text = (pathlib.Path(root) / "CHANGELOG.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = _cctally().RELEASE_HEADER_RE.search(text)
    return m.group(1) if m else None


def _install_layout(root) -> str:
    """``"npm"``, ``"brew"`` or ``"other"`` for an install root."""
    root = pathlib.Path(root)
    if ((root / "bin" / "cctally-npm-shim.js").is_file()
            and (root / "package.json").is_file()):
        return "npm"
    parts = root.parts
    if (root.name == "libexec" and len(parts) >= 4
            and parts[-4] == "Cellar" and parts[-3] == "cctally"):
        return "brew"
    return "other"


def _resolve_execvp_target() -> tuple[str, list[str]]:
    """Return (entrypoint, exec_argv) for the in-place restart.

    npm installs exec the interpreter the shim would use (``CCTALLY_PYTHON``,
    else ``python3`` on ``PATH``) on the install's ``bin/cctally`` directly, so
    the serving Python process keeps its PID and the original shim stays its
    only Node parent (#868). Homebrew re-enters the captured entrypoint, which
    resolves into the newly linked keg. Falls back to ``sys.argv[0]`` only when
    ``shutil.which`` returned ``None`` at dashboard boot.
    """
    c = _cctally()
    if c.ORIGINAL_ENTRYPOINT is not None:
        root = _install_root_for_entrypoint(c.ORIGINAL_ENTRYPOINT)
        if root is not None and _install_layout(root) == "npm":
            python = os.environ.get("CCTALLY_PYTHON") or "python3"
            if os.path.sep not in python:
                python = shutil.which(python) or python
            return (python,
                    [python, str(root / "bin" / "cctally"),
                     *c.ORIGINAL_SYS_ARGV[1:]])
        return (
            c.ORIGINAL_ENTRYPOINT,
            [c.ORIGINAL_ENTRYPOINT, *c.ORIGINAL_SYS_ARGV[1:]],
        )
    return (c.ORIGINAL_SYS_ARGV[0], list(c.ORIGINAL_SYS_ARGV))


def _execvp_target_problem(entrypoint: str, argv: "list[str]") -> "str | None":
    """Why ``os.execvp(entrypoint, argv)`` cannot start cctally, or None.

    The executable must resolve to an executable file. When ``argv[1]`` is an
    install's ``bin/cctally`` (the npm target), that script must exist and be
    readable, the same file the npm shim checks before it starts Python.
    """
    path = entrypoint if os.path.sep in entrypoint else shutil.which(entrypoint)
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return f"restart target {entrypoint!r} is not an executable file"
    if (len(argv) >= 2 and os.path.isabs(argv[1])
            and pathlib.Path(argv[1]).parts[-2:] == ("bin", "cctally")):
        if not (os.path.isfile(argv[1]) and os.access(argv[1], os.R_OK)):
            return f"restart script {argv[1]!r} is missing or unreadable"
    return None


class AutomaticRestartInProgress(Exception):
    """``UpdateWorker.start`` refused: the install watcher holds the restart
    claim (#868, maintainer decision 6). ``reason`` is a
    `RestartCandidate.reason`."""

    def __init__(self, version: str, reason: str = "install") -> None:
        self.version = version
        self.reason = reason
        purpose = ("use new model prices" if reason == "pricing"
                   else f"load v{version}")
        super().__init__(
            f"The dashboard is restarting to {purpose}. "
            "Try again in a moment.")


class UpdateWorker:
    """Single-slot dashboard-side update orchestrator (spec §5.6).

    A single instance lives on the dashboard server (created in
    cmd_dashboard, exposed as the module-level ``_UPDATE_WORKER``).
    ``start()`` returns ``(True, run_id)`` on accept and
    ``(False, current_run_id)`` when a run is already in progress —
    serializes concurrent button clicks without taking the install lock
    on the rejected path. ``_run`` runs preflight → lock → streamed
    steps → execvp on success / error_event on failure / done on
    non-zero subprocess exit. The ``released`` flag enforces the
    idempotent-release contract from spec §5.6.1: success path releases
    pre-execvp and skips the finally release; pre-execvp failure path
    releases in finally.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current_id: "str | None" = None
        # run_id -> queue.Queue of event dicts. Each subscriber drains
        # via ``stream(run_id)``; the worker thread enqueues via
        # ``_emit``. A single subscriber per run is the dashboard
        # contract; multi-subscriber broadcast is out of scope. The
        # producer (``_run``) intentionally does NOT pop its entry —
        # that would race a late consumer (#32): the worker thread can
        # complete its finally before the consumer enters ``stream()``,
        # leaving the consumer to look up a missing key. Cleanup
        # ownership now belongs to ``stream()``'s finally; if no
        # consumer ever subscribes, ``start()`` reaps stale entries on
        # the next run.
        self._streams: dict[str, "queue.Queue"] = {}
        # The install watcher's restart claim (#868): the candidate version
        # while held, else None. Guarded by ``_lock`` together with
        # ``_current_id``, so a claim and an admitted run exclude each other.
        self._auto_restart_version: "str | None" = None
        self._auto_restart_reason = "install"

    def start(self, version: "str | None") -> tuple[bool, str]:
        """Begin a run. Returns (accepted, run_id).

        ``accepted=False`` when another run is in progress; the
        returned ``run_id`` is the in-progress one (so the caller can
        surface it as ``run_id_in_progress`` to the client). Raises
        :class:`AutomaticRestartInProgress` while the install watcher holds
        the restart claim (#868).
        """
        with self._lock:
            if self._auto_restart_version is not None:
                raise AutomaticRestartInProgress(
                    self._auto_restart_version, self._auto_restart_reason)
            if self._current_id is not None:
                return (False, self._current_id)
            # Reap any stale entries from prior no-consumer runs. Safe
            # under the lock: ``_current_id is None`` here, so no live
            # stream() generator holds a reference into the dict by
            # run_id (only by local-variable q ref, which survives the
            # pop).
            self._streams.clear()
            run_id = secrets.token_hex(8)
            self._current_id = run_id
            self._streams[run_id] = queue.Queue()
        threading.Thread(
            target=self._run, args=(run_id, version), daemon=True,
            name="cctally-update-worker",
        ).start()
        return (True, run_id)

    def status(self) -> dict:
        """Return ``{"current_run_id": <run_id|None>}`` for /api/update/status."""
        with self._lock:
            return {"current_run_id": self._current_id}

    def claim_automatic_restart(self, version: str,
                                reason: str = "install") -> bool:
        """Claim the in-place restart for the install watcher (#868).

        Fails while an update run is admitted, because that run owns its own
        stamp, flush, lock release and exec. The claim is not an update run:
        it has no run id, stream or event, so ``status()`` still reports no
        run and a client that clicks Update meanwhile gets
        :class:`AutomaticRestartInProgress` from ``start``.
        """
        with self._lock:
            if (self._current_id is not None
                    or self._auto_restart_version is not None):
                return False
            self._auto_restart_version = version
            self._auto_restart_reason = reason
            return True

    def release_automatic_restart(self) -> None:
        with self._lock:
            self._auto_restart_version = None

    def _emit(self, run_id: str, event: dict) -> None:
        q = self._streams.get(run_id)
        if q is not None:
            q.put(event)

    def stream(self, run_id: str):
        """Generator yielding events for the given run_id.

        Yields a ``{"type": "heartbeat"}`` event every 15 s of idle so
        the SSE proxy / EventSource keep-alive stays warm. Closes
        (returns) on the terminal events: ``execvp`` (success path),
        ``error_event`` (preflight or other UpdateError), ``done``
        (non-zero subprocess exit). Yields nothing and returns
        immediately for unknown run_ids — the HTTP handler then closes
        the SSE connection.
        """
        q = self._streams.get(run_id)
        if q is None:
            return
        try:
            while True:
                try:
                    ev = q.get(timeout=15)
                except queue.Empty:
                    yield {"type": "heartbeat"}
                    continue
                yield ev
                if ev["type"] in ("execvp", "error_event", "done"):
                    return
        finally:
            # Only reap when the worker is no longer the active producer
            # for this run_id. A mid-run modal close unwinds this
            # generator while ``_current_id == run_id`` and ``_run`` is
            # still emitting — popping here would silently drop those
            # events, and a modal reopen (slice.runId is preserved per
            # spec §6) would re-subscribe against a missing queue.
            # Cleanup still happens on the first ``stream()`` exit AFTER
            # the worker terminates (its finally clears _current_id), or
            # via ``start()``'s reap on the next run.
            with self._lock:
                if self._current_id != run_id:
                    self._streams.pop(run_id, None)

    def _run(self, run_id: str, version: "str | None") -> None:
        c = _cctally()
        lock_fd = None
        released = False  # idempotent-release guard per §5.6.1
        log_fd = None
        try:
            method = c._detect_install_method(mutate=True)
            config = c.load_config()
            channel = c.resolve_update_channel(config)
            state = c._load_update_state() or {}
            resolved_version, _state, refresh_warning = (
                _resolve_install_operation_target(
                    method,
                    state,
                    channel,
                    explicit_version=version,
                    persist_refresh=True,
                )
            )
            if refresh_warning:
                self._emit(
                    run_id,
                    {"type": "stderr", "data": f"Warning: {refresh_warning}"},
                )
            if resolved_version is not None:
                self._emit(
                    run_id,
                    {
                        "type": "target",
                        "version": resolved_version,
                        "command": c._format_update_command(
                            method.method, resolved_version
                        ),
                    },
                )
            c._preflight_install(method, resolved_version)
            lock_fd = c._acquire_update_lock()
            log_fd = _open_update_log()
            _log_update_event(log_fd, "INSTALL_START", method=method.method)
            for step_name, cmd in c._build_update_steps(method, resolved_version):
                self._emit(run_id, {"type": "step", "name": step_name})
                _log_update_event(log_fd, "STEP_START", name=step_name)
                rc = c._run_streaming(
                    cmd,
                    on_stdout=lambda line, rid=run_id: self._emit(
                        rid, {"type": "stdout", "data": line}
                    ),
                    on_stderr=lambda line, rid=run_id: self._emit(
                        rid, {"type": "stderr", "data": line}
                    ),
                    log_fd=log_fd,
                )
                _log_update_event(log_fd, "STEP_EXIT", name=step_name, rc=rc)
                self._emit(run_id, {"type": "exit", "rc": rc, "step": step_name})
                if rc != 0:
                    self._emit(run_id, {"type": "done", "success": False})
                    return
            _log_update_event(log_fd, "INSTALL_SUCCESS")
            c._stamp_install_success_to_state(resolved_version, method)
            entrypoint, exec_argv = c._resolve_execvp_target()
            problem = c._execvp_target_problem(entrypoint, exec_argv)
            if problem is not None:
                raise UpdateError(problem)
            self._emit(run_id, {"type": "execvp", "argv": exec_argv})
            try:
                log_fd.close()
            finally:
                log_fd = None
            # 0.5 s breathing room so the SSE pump flushes the final
            # ``execvp`` event to the browser before we hand the
            # process over to the new image. If the browser misses it
            # the polling fallback (/api/update/status) covers reentry.
            time.sleep(0.5)
            c._release_update_lock(lock_fd)
            released = True
            _exec_after_bulk_fence(os.execvp, entrypoint, exec_argv)
        except UpdateError as e:
            self._emit(run_id, {"type": "error_event", "message": str(e)})
        except Exception as e:
            self._emit(
                run_id, {"type": "error_event", "message": f"unexpected: {e!r}"}
            )
        finally:
            if log_fd is not None:
                try:
                    log_fd.close()
                except Exception:
                    pass
            if lock_fd is not None and not released:
                try:
                    c._release_update_lock(lock_fd)
                except Exception:
                    pass
            with self._lock:
                self._current_id = None
                # _streams[run_id] intentionally retained — see class
                # docstring. Cleanup is owned by stream()'s finally;
                # start() sweeps stale entries on the next run.


# === Install watch (#868) =================================================
# A running dashboard restarts itself in place when a proven install puts a
# strictly newer cctally under it. Spec:
# docs/superpowers/specs/2026-09-23-868-dashboard-restart-on-install-design.md

_INSTALL_WATCH_INTERVAL_S = 60.0
_INSTALL_RESTART_RETRY_DELAYS_S = (60.0, 300.0, 900.0)
_INSTALL_RESTART_FLUSH_S = 0.5


@dataclass(frozen=True)
class InstallBootState:
    """What the dashboard process booted from. Later polls compare against it,
    never against wall-clock time, so a restarted process cannot qualify on the
    install it booted from."""

    version: "str | None"
    root: "pathlib.Path | None"
    record_token: "str | None"
    # #1185: where this process runs from, whatever is first on PATH, and the
    # files of its `bin/`. None when they could not be read.
    running_root: "pathlib.Path | None" = None
    running_files: "dict[str, tuple] | None" = None


def _running_root() -> pathlib.Path:
    return pathlib.Path(os.path.realpath(__file__)).parent.parent


def _program_files(root) -> "dict[str, tuple] | None":
    """Name to size, modification time and inode of every file in
    ``<root>/bin``."""
    try:
        with os.scandir(root / "bin") as entries:
            found = {}
            for entry in entries:
                if entry.is_file():
                    stat = entry.stat()
                    found[entry.name] = (
                        stat.st_size, stat.st_mtime_ns, stat.st_ino)
            return found
    except OSError:
        return None


def installation_intact(boot: InstallBootState) -> bool:
    """Whether the program this process runs is still the one on disk (#1185).
    An installer that replaces files in place, such as a manual npm install,
    gives no sign when it is done, so any change says no."""
    return (boot.running_root is not None and boot.running_files is not None
            and _program_files(boot.running_root) == boot.running_files)


def capture_install_boot_state() -> InstallBootState:
    c = _cctally()
    latest = c._release_read_latest_release_version()
    record = _read_install_success_record()
    return InstallBootState(
        version=latest[0] if latest else None,
        root=_install_root_for_entrypoint(c.ORIGINAL_ENTRYPOINT),
        record_token=record.token if record else None,
        running_root=_running_root(),
        running_files=_program_files(_running_root()),
    )


@dataclass(frozen=True)
class RestartCandidate:
    """A proven newer install (``reason`` is ``"install"``), or other model
    prices for this one (``"pricing"``, #1185; ``version`` is then their
    revision). ``identity`` keys the retry budget: the version with the record
    token (updater) or the resolved install root (Homebrew), or the
    `_cctally_pricing_pack.RestartGoal`."""

    version: str
    evidence: str
    identity: tuple
    reason: str = "install"

    def announcement(self, boot_version) -> str:
        if self.reason == "install":
            return (f"[update] restarting dashboard: v{boot_version} "
                    f"-> v{self.version} ({self.evidence} install)")
        return f"[pricing] restarting dashboard to use {self.evidence}"

    def failure(self, exc) -> str:
        if self.reason == "install":
            return f"[update] automatic restart to v{self.version} failed: {exc}"
        return (f"[pricing] automatic restart to use {self.evidence} "
                f"failed: {exc}")


def _restart_target_root(entrypoint: str, argv: "list[str]"):
    """The install root `_resolve_execvp_target`'s answer starts."""
    script = (argv[1] if len(argv) >= 2 and pathlib.Path(argv[1]).parts[-2:]
              == ("bin", "cctally") else entrypoint)
    return _install_root_for_entrypoint(script)


class InstallWatch:
    """Restart the dashboard in place after a proven newer install (#868).

    Proven means cctally's updater wrote a new install-success record, or
    Homebrew switched the entrypoint into a newer keg. A manual npm install
    rewrites files in place with no completion signal, so it never qualifies.

    The restart meets the Update-button safety bar and no more: nothing is
    stopped before the exec, and an in-flight write is interrupted as in a
    crash. The claim on ``UpdateWorker`` keeps an admitted update run as the
    sole owner of its own restart.

    It also restarts the same installation when a new process would use other
    model prices (#1185). Such a restart must start exactly the files this
    process runs, so it checks them once more under the update lock, right
    before the exec.
    """

    def __init__(self, boot, *, worker_fn, exec_fn=os.execvp,
                 sleep_fn=time.sleep, monotonic_fn=time.monotonic,
                 log_fn=None, interval_s=_INSTALL_WATCH_INTERVAL_S,
                 retry_delays=_INSTALL_RESTART_RETRY_DELAYS_S,
                 flush_s=_INSTALL_RESTART_FLUSH_S):
        self._boot = boot
        self._worker_fn = worker_fn
        self._exec = exec_fn
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._log = log_fn or eprint
        self.interval_s = interval_s
        self._retry_delays = tuple(retry_delays)
        self._flush_s = flush_s
        # identity -> (failed attempts, monotonic time of the next attempt)
        self._attempts: dict = {}
        # The pricing restart the log already called impossible.
        self._told: "tuple | None" = None
        self._update_lock: "int | None" = None
        self._stop = threading.Event()
        self._thread: "threading.Thread | None" = None

    def _say(self, msg: str) -> None:
        # A lost log line, e.g. stderr on a closed pipe, must not count as a
        # failed restart attempt or end the watch thread.
        try:
            self._log(msg)
        except Exception:  # noqa: BLE001
            pass

    def find_candidate(self) -> "RestartCandidate | None":
        candidate = self._find_install()
        if candidate is None and not _update_lock_is_held():
            candidate = self._find_prices()
        return candidate

    def _find_prices(self) -> "RestartCandidate | None":
        import _cctally_pricing_pack
        goal = _cctally_pricing_pack.wanted_restart()
        if goal is None or not installation_intact(self._boot):
            return None
        what = ("the built-in model prices" if goal.source == "built-in"
                else f"the model prices of {max(goal.revision.split('/'))}")
        if _restart_target_root(
                *_cctally()._resolve_execvp_target()) != self._boot.running_root:
            if self._told != goal:
                self._told = goal
                self._say(f"[pricing] {what} apply at the next dashboard start: "
                          "the cctally command now starts another installation")
            return None
        return RestartCandidate(goal.revision, what, goal, "pricing")

    def _last_look(self, candidate, target) -> None:
        """#1185: nothing may have changed since the checks before the bulk
        fence, which can take a while. The update lock stays held until the
        exec closes it, so no updater replaces the files under it."""
        import _cctally_pricing_pack
        self._update_lock = _cctally()._acquire_update_lock()
        again = self._find_prices()
        if (again is None or again.identity != candidate.identity
                or _cctally()._resolve_execvp_target() != target):
            raise UpdateError("the installation or its prices changed")
        os.environ[_cctally_pricing_pack.RESTART_ENV] = (
            _cctally_pricing_pack.restart_env(candidate.identity))

    def _undo_last_look(self) -> None:
        import _cctally_pricing_pack
        os.environ.pop(_cctally_pricing_pack.RESTART_ENV, None)
        lock, self._update_lock = self._update_lock, None
        if lock is not None:
            _cctally()._release_update_lock(lock)

    def _find_install(self) -> "RestartCandidate | None":
        boot = self._boot
        if boot.version is None:
            return None
        root = _install_root_for_entrypoint(_cctally().ORIGINAL_ENTRYPOINT)
        if root is None:
            return None
        record = _read_install_success_record()
        if (record is not None and record.token != boot.record_token
                and _semver_gt(record.version, boot.version)
                and not _update_lock_is_held()
                and _read_changelog_version_at(root) == record.version):
            return RestartCandidate(record.version, "updater",
                                    (record.version, "updater", record.token))
        # Homebrew links the new keg only after installing it completely, so
        # the switch itself is the completion event.
        if root != boot.root and _install_layout(root) == "brew":
            version = _read_changelog_version_at(root)
            if version and _semver_gt(version, boot.version):
                return RestartCandidate(version, "brew",
                                        (version, "brew", str(root)))
        return None

    def poll_once(self) -> str:
        """One check. Returns ``"idle"``, ``"backoff"``, ``"exhausted"``,
        ``"deferred"``, ``"stopped"``, ``"failed"`` or ``"exec"``."""
        candidate = self.find_candidate()
        if candidate is None:
            return "idle"
        now = self._monotonic()
        prior = self._attempts.get(candidate.identity)
        if prior is not None:
            failures, next_at = prior
            if failures > len(self._retry_delays):
                return "exhausted"
            if now < next_at:
                return "backoff"
        worker = self._worker_fn()
        if worker is None:
            return "deferred"
        c = _cctally()
        claimed = False
        try:
            entrypoint, argv = c._resolve_execvp_target()
            problem = c._execvp_target_problem(entrypoint, argv)
            if problem is None:
                again = self.find_candidate()
                if again is None or again.identity != candidate.identity:
                    problem = "the install changed before the restart"
            if problem is not None:
                raise UpdateError(problem)
            if not worker.claim_automatic_restart(
                    candidate.version, candidate.reason):
                return "deferred"
            claimed = True
            self._say(candidate.announcement(self._boot.version))
            # Lets a POST /api/update already refused under the claim finish
            # writing its 503 before the process image is replaced.
            self._sleep(self._flush_s)
            if self._stop.is_set():
                worker.release_automatic_restart()
                return "stopped"
            if candidate.reason == "install":
                _exec_after_bulk_fence(self._exec, entrypoint, argv)
            else:
                try:
                    _exec_after_bulk_fence(
                        self._exec, entrypoint, argv,
                        before_exec=functools.partial(
                            self._last_look, candidate, (entrypoint, argv)))
                finally:
                    self._undo_last_look()
        except Exception as exc:  # noqa: BLE001 — a failed attempt keeps serving
            if claimed:
                worker.release_automatic_restart()
            failures = (prior[0] if prior else 0) + 1
            delay = (self._retry_delays[failures - 1]
                     if failures <= len(self._retry_delays) else math.inf)
            self._attempts[candidate.identity] = (failures, now + delay)
            self._say(candidate.failure(exc))
            return "failed"
        return "exec"

    def run(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 — the watch must not die
                self._say(f"[update] install watch poll failed: {exc!r}")

    def start(self) -> "threading.Thread":
        thread = threading.Thread(target=self.run, name="cctally-install-watch",
                                  daemon=True)
        thread.start()
        self._thread = thread
        return thread

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)


class _DashboardUpdateCheckThread(threading.Thread):
    """Dedicated update-check polling thread (spec §3.5).

    It also starts the detached worker that fetches model prices when that is
    due (#1185).

    Independent of the data-sync thread so it runs even under
    ``--no-sync`` (codex review fix #5). Wakes once per
    :data:`UPDATE_DASHBOARD_CHECK_POLL_S` (30 min), consults
    :func:`_is_update_check_due`, runs :func:`_do_update_check` if so.
    The poll cadence is NOT the network-call frequency — actual TTL
    gate (default 24 h) lives in ``_is_update_check_due``. Disabling
    via ``update.check.enabled = false`` is honoured inside the gate
    so the thread becomes a no-op without needing teardown.

    After a successful check (or an out-of-band ``current_version``
    self-heal), republishes the current snapshot via the SSE hub so
    long-open dashboard tabs in ``--no-sync`` mode pick up the fresh
    ``latest_version`` / ``current_version`` written to
    ``update-state.json``. Since M4 (#268) the SSE envelope reads
    update-state / update-suppress off the snapshot's
    ``envelope_precompute`` rather than re-reading the state file per
    envelope build, so a BARE publish of the held snapshot would surface
    the stale precompute. The republish therefore rebuilds
    ``envelope_precompute`` and the doctor summary on a fresh
    ``dataclasses.replace`` snapshot before publishing, and persists it to
    the snapshot ref so the held snapshot stays current. The doctor refresh
    matters because ``safety.update_state`` reads the file this thread just
    changed; retaining the old payload made ``/api/data`` disagree with the
    live ``/api/doctor`` endpoint until a later data rebuild.
    Under ``--no-sync`` this thread is the ONLY refresher of that
    precompute (the data-sync thread that otherwise rebuilds it is
    disabled).
    """

    daemon = True

    def __init__(
        self,
        stop_event: "threading.Event",
        *,
        hub: "SSEHub | None" = None,
        snapshot_ref: "_SnapshotRef | None" = None,
        runtime_bind: "str | None" = None,
        sync_lock: "threading.Lock | None" = None,
        codex_owner: "Callable[[], object | None] | None" = None,
    ) -> None:
        super().__init__(name="cctally-update-check")
        self._stop_event = stop_event
        self._hub = hub
        self._ref = snapshot_ref
        self._runtime_bind = runtime_bind
        # #932 §4.2: the dashboard's publisher lock, so this republish cannot
        # land after (and supersede) a newer locked publish. ``None`` keeps
        # the unserialized behaviour for callers that publish nothing else.
        self._sync_lock = sync_lock
        # #789 fix round 1: the dashboard sync loop's read-scope owner (a
        # callable, since the owner exists only after its first build), whose
        # memoized Codex listing this republish's Doctor census reads without
        # writing (it runs outside the owner's lock).
        self._codex_owner = codex_owner

    def run(self) -> None:
        # #787 / #861 spec 5.1: a dashboard owner thread establishes
        # `process` at its target entry (a new thread has no authority).
        with _cctally_core.establish_authority("process"):
            self._run_loop()

    def _run_loop(self) -> None:
        c = _cctally()
        while not self._stop_event.is_set():
            try:
                import _cctally_pricing_pack
                _cctally_pricing_pack.spawn_if_due()
                # Self-heal runs every tick (every 30 min by default),
                # NOT gated by `_is_update_check_due`'s 24h TTL. Catches
                # the case where the user upgrades the npm package
                # out-of-band (no `cctally update` invocation) — the
                # dashboard's brand-version label needs to reflect the
                # new binary without waiting up to 24h for the next
                # TTL probe. Re-publish the snapshot after a self-heal
                # write so live SSE subscribers pick up the corrected
                # `current_version` on their next envelope.
                healed_before = c._load_update_state()
                c._self_heal_current_version()
                healed_after = c._load_update_state()
                if (
                    healed_before != healed_after
                    and self._hub is not None
                    and self._ref is not None
                ):
                    self._republish_with_fresh_envelope()
                config = load_config()
                if c._is_update_check_due(config):
                    c._do_update_check()
                    if self._hub is not None and self._ref is not None:
                        self._republish_with_fresh_envelope()
            except (Exception, _cctally_core.QueryAuthorityViolation) as e:
                # Log but never propagate — this thread must keep
                # ticking so a transient registry hiccup doesn't
                # silently disable the polling cadence for the rest
                # of the dashboard's lifetime.
                try:
                    with _open_update_log() as log_fd:
                        _log_update_event(
                            log_fd, "CHECK_FAILED", error=str(e)[:200]
                        )
                except Exception:
                    pass
            self._stop_event.wait(c.UPDATE_DASHBOARD_CHECK_POLL_S)

    def _republish_with_fresh_envelope(self) -> None:
        """Patch the latest snapshot with fresh config and doctor precomputes.

        Since M4 (#268) the SSE envelope reads update-state / update-suppress
        off ``snap.envelope_precompute`` rather than re-reading the JSON files
        per client. ``_do_update_check`` / ``_self_heal_current_version`` write
        ``update-state.json`` OUT OF BAND (advancing no DB signature and no
        config render key), so a bare re-publish of the HELD snapshot would
        surface the stale precompute — freezing the version banner on a
        ``--no-sync`` dashboard whose data-sync thread (the only other
        precompute refresher) is disabled.

        ``_tui_precompute_envelope_config`` reads only the config / update-state
        / update-suppress files and mutates NO module cache. The doctor memo is
        invalidated deliberately before recomputation: the update-state write
        changed an input to ``safety.update_state``, so the ordinary 30-second
        memo would otherwise hand this republish the stale summary again.
        ``_SnapshotRef.replace_fields`` applies only these three narrow fields
        to the latest held object under its lock. That atomic patch matters
        because a full sync can publish while the precomputes above are being
        gathered; writing a whole snapshot read before that sync would regress
        every data field and can restore a partial hydration seed.

        #932 §4.2: the precomputes stay outside ``sync_lock``; the patch and
        its publish run inside it (blocking), so they are serialized with every
        snapshot publisher. The hub's latest delivery is what ``/api/data`` and
        new subscribers read, and without the lock a republish of an older
        deferred object could land after the settle publish that replaced it.
        """
        import contextlib
        c = _cctally()
        tui = c._cctally_tui
        c._load_sibling("_lib_snapshot_cache").reset_doctor_memo()
        owner = self._codex_owner() if self._codex_owner is not None else None
        with (c._load_sibling("_cctally_cache").codex_census_owner(
                owner, writable=False)
              if owner is not None else contextlib.nullcontext()):
            doctor_payload = tui._tui_precompute_doctor_payload(
                _now_utc(), self._runtime_bind,
            )
        envelope_precompute = tui._tui_precompute_envelope_config(load_config())
        lock = (self._sync_lock if self._sync_lock is not None
                else contextlib.nullcontext())
        with lock:
            held = self._ref.get()
            fresh = self._ref.replace_fields(
                envelope_precompute=envelope_precompute,
                doctor_payload=doctor_payload,
                # #278 §1.4.1: a version-banner refresh republishes complete
                # data; force the hydration latch clear so a republish that
                # happens to carry a prior hydrating seed/partial doesn't
                # freeze the client's loading skeletons. #932 §4.2: except
                # over a frame that still awaits stats.db (an explicit
                # deferral, a refused read), which is still loading.
                hydrating=(held.hydrating
                           if tui._tui_snapshot_awaits_stats(held)
                           else False),
            )
            self._hub.publish(fresh)


def cmd_update(args) -> int:
    """`cctally update` entry point — routes by mode flag (spec §4.1)."""
    c = _cctally()
    skip_arg = getattr(args, "skip", None)
    remind_arg = getattr(args, "remind_later", None)
    check_arg = getattr(args, "check", False)
    # NOTE: `args.install_version`, not `args.version` — the subparser's
    # `--version X.Y.Z` is `dest="install_version"` to avoid colliding
    # with the top-level `--version` flag handled in `main()`.
    version_arg = getattr(args, "install_version", None)
    modes = sum(bool(x) for x in [
        check_arg,
        skip_arg is not None,
        remind_arg is not None,
    ])
    if modes > 1:
        print(
            "cctally update: --check / --skip / --remind-later are "
            "mutually exclusive",
            file=sys.stderr,
        )
        return 2
    if version_arg is not None and (
        check_arg or skip_arg is not None or remind_arg is not None
    ):
        print(
            "cctally update: --version is install-mode only",
            file=sys.stderr,
        )
        return 2
    if skip_arg is not None:
        return c._do_update_skip(skip_arg)
    if remind_arg is not None:
        return c._do_update_remind_later(remind_arg)
    if check_arg:
        return c._do_update_check_user(
            force=getattr(args, "force", False),
            output_json=getattr(args, "json", False),
        )
    try:
        return c._do_update_install(
            version=version_arg,
            dry_run=getattr(args, "dry_run", False),
            output_json=getattr(args, "json", False),
        )
    except UpdateValidationError as e:
        # Input validation failure (invalid --version syntax,
        # --version+brew combo). rc=2 preserves the Task-4 contract.
        print(f"cctally update: {e}", file=sys.stderr)
        return 2
    except UpdateError as e:
        # Runtime / environment failure (unknown install method, npm
        # prefix not writable, lock contention). rc=1.
        print(f"cctally update: {e}", file=sys.stderr)
        return 1


# === Update banner (spec §4.2) =============================================


def _args_emit_json(args: argparse.Namespace) -> bool:
    """True if this command's STDOUT will be JSON.

    Subcommands declare --json with inconsistent dest names: most use
    dest="json" (default), but `diff` uses dest="emit_json". This helper
    centralizes the detection so banner routing doesn't accidentally
    corrupt JSON envelopes by missing a dest variant.

    If you add a new subcommand with a non-default --json dest, add it
    here AND consider whether the convention should be normalized.
    """
    return bool(
        getattr(args, "json", False)
        or getattr(args, "emit_json", False)
    )


def _args_emit_machine_stdout(args: argparse.Namespace) -> bool:
    """True if STDOUT is consumed programmatically (JSON, status-line, etc).

    Commands matching this predicate must NOT have any banner injected
    into their STDOUT, and stderr-routing isn't viable either (status-line
    integration is `$(cmd 2>/dev/null)` — stderr is discarded). The banner
    is suppressed entirely for these.

    Currently: status_line only — extend here if new single-line scripted
    modes are added (e.g. a future --script or --raw flag).

    JSON callers are NOT in this set — they get the banner on stderr
    (Q2 default), which scripts can grep without contaminating JSON.
    """
    return bool(getattr(args, "status_line", False))


# Update-banner suppression set — parallel to ``_BANNER_SUPPRESSED_COMMANDS``
# (migration banner) but with its own membership. ``update`` itself shouldn't
# advertise an update; ``_update-check`` is the detached-refresh worker
# (silent by contract). Other suppressions (record-usage, hook-tick, sync-week,
# cache-sync, refresh-usage, tui, db) ride the existing migration set so
# the two banners stay aligned for those commands.
_UPDATE_BANNER_EXTRA_SUPPRESSED = frozenset({"_update-check", "update"})


def _semver_gt(a: str, b: str) -> bool:
    """SemVer comparison via :func:`_release_parse_semver` + the
    SemVer-§11.4-aware sort key. ``a > b`` returns True when ``a`` is
    a strictly higher version. Raises :class:`ValueError` on either
    input being malformed (callers wrap in try/except)."""
    return _release_semver_sort_key(_release_parse_semver(a)) > \
           _release_semver_sort_key(_release_parse_semver(b))


def _compute_effective_update_available(
    state: dict[str, Any] | None,
    suppress: dict[str, Any] | None,
    now_utc: "dt.datetime",
) -> "tuple[bool, str | None]":
    """Shared core of "is there a *real* pending update?"

    Returns ``(available, reason)`` where ``reason`` is:
      - ``"missing_state"`` — current/latest unknown (no probe yet)
      - ``"no_newer"`` — latest is not strictly greater than current
      - ``"skipped"`` — user has skipped the latest version
      - ``"reminded"`` — user has deferred and the window is still active
      - ``None`` — available (warn-worthy)

    Single source of truth for both ``_should_show_update_banner`` and
    ``cctally doctor``'s ``safety.update_available`` check. Keeping this
    shared avoids the bug where doctor would advertise an update the
    banner suppresses (see review finding "Respect skipped/reminded
    updates"). Malformed ``remind_after`` fails open — matches the
    banner's pre-extraction posture: better to show a real reminder
    than to silently drop one because of a corrupt suppress file.
    """
    c = _cctally()
    if state is None:
        return False, "missing_state"
    cur = state.get("current_version")
    lat = state.get("latest_version")
    if not cur or not lat:
        return False, "missing_state"
    try:
        if not c._semver_gt(lat, cur):
            return False, "no_newer"
    except ValueError:
        return False, "no_newer"
    sup = suppress or {}
    if lat in sup.get("skipped_versions", []):
        return False, "skipped"
    remind = sup.get("remind_after")
    if remind is not None:
        try:
            # Hide while the deferral is active AND the user-pinned version
            # is still the latest. A newer drop overrides the deferral.
            if not c._semver_gt(lat, remind["version"]):
                until = dt.datetime.fromisoformat(remind["until_utc"])
                if now_utc < until:
                    return False, "reminded"
        except (KeyError, ValueError):
            # Malformed remind_after: fail-open. Better to surface a
            # real update than to silently drop it.
            pass
    return True, None


def _should_show_update_banner(
    command: str | None,
    args: argparse.Namespace,
    state: dict[str, Any] | None,
    suppress: dict[str, Any],
    config: dict[str, Any],
) -> bool:
    """Return True iff a one-line update banner should land on stderr
    after this command's output (spec §4.2).

    Composition is the key invariant: the predicate **must** delegate
    machine-mode detection to the existing helpers
    (:func:`_args_emit_json`, :func:`_args_emit_machine_stdout`) so a
    new ``--json`` dest variant or status-line flag added to any
    subcommand inherits the suppression automatically. Adding a parallel
    list here would silently regress that invariant — the spec
    amendment for Codex finding #8 codifies this.

    Semver + skipped + remind logic is delegated to
    :func:`_compute_effective_update_available` so ``cctally doctor``
    stays in lockstep with this predicate.
    """
    c = _cctally()
    if command in c._BANNER_SUPPRESSED_COMMANDS or command in _UPDATE_BANNER_EXTRA_SUPPRESSED:
        return False
    if c._args_emit_json(args):
        return False
    if c._args_emit_machine_stdout(args):
        return False
    if getattr(args, "format", None) is not None:
        return False
    if not sys.stderr.isatty():
        return False
    if not config.get("update", {}).get("check", {}).get("enabled", True):
        return False
    available, _ = c._compute_effective_update_available(state, suppress, _now_utc())
    return available


def _format_update_banner(state: dict[str, Any]) -> str:
    """One-line stderr banner. Spec §4.2.

    Includes the dismissal recipe inline so the user never has to
    consult docs to silence it.

    Channel marker (beta-channel, spec 2026-07-21 §3): a ``(beta)`` marker
    lands after the version when the last-attempted channel was beta —
    ``↑ cctally 1.77.0 (beta) available…``. Gating stays in
    ``_should_show_update_banner`` (unchanged); this formatter only adds the
    marker, so the stable banner is byte-identical.
    """
    cur = state["current_version"]
    lat = state["latest_version"]
    marker = " (beta)" if state.get("last_attempt_channel") == "beta" else ""
    return (
        f"↑ cctally {lat}{marker} available (you're on {cur}). "
        f"Run `cctally update`. Skip: cctally update --skip {lat}"
    )
