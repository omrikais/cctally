"""Leaf-of-the-graph kernel for cctally.

Contains primitives that every sibling and bin/cctally itself depend on:
logging (eprint), datetime helpers, week-name/bounds, time-of-day,
alerts-config validation, open_db, WeekRef + make_week_ref,
get_latest_usage_for_week.

Path constants (APP_DIR, DB_PATH, LOG_DIR, etc.) live in this module as
of 2026-05-22 (issue #84); `_cctally_core` is the single source of truth
and the only legal monkeypatch target for the 23 promoted globals listed
below. See docs/superpowers/specs/2026-05-22-cctally-core-data-globals.md.
"""
from __future__ import annotations
import contextlib
import contextvars
import datetime as dt
import errno
import math
import os
import pathlib
import re
import sqlite3
import stat
import sys
import traceback
from dataclasses import dataclass
from typing import Any

# A loader that finds this file by path need not have bin/ on sys.path.
if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _lib_data_dir


def _cctally():
    return sys.modules["cctally"]


# === Path constants ==================================================
#
# Promoted from bin/cctally per docs/superpowers/specs/2026-05-22-cctally-core-data-globals.md.
# After this promotion `_cctally_core` is the single source of truth and
# the only legal monkeypatch target. `bin/cctally` keeps eager re-exports
# for ad-hoc REPL / scripts; tests MUST target this module directly.
#
# Path-constant initialization is wrapped in `_init_paths_from_env()` so
# `tests/conftest.py:load_script()` can re-derive them from the current
# HOME env var without re-importing this module (which would invalidate
# tests' module-top `import _cctally_core` references). The bare module
# attributes below are populated by the call to _init_paths_from_env()
# at import time; subsequent load_script calls invoke it again.


def _init_paths_from_env() -> None:
    """(Re)bind the 23 in-scope path globals from the current process env.

    22 of the 23 resolve under ``Path.home()`` (i.e. the ``HOME`` env var).
    The 23rd, ``CHANGELOG_PATH``, resolves from ``CCTALLY_TEST_CHANGELOG_PATH``
    when set, else from ``__file__`` (``<repo>/CHANGELOG.md`` relative to
    this kernel module's location) — independent of ``HOME``. Tests that
    redirect the changelog (e.g. ``tests/test_release_internals.py``) drive
    that override and rely on this re-init.

    Called once at module import to populate the defaults, then again
    by `tests/conftest.py:load_script()` after each `setenv("HOME", …)`
    or `setenv("CCTALLY_TEST_CHANGELOG_PATH", …)` so the test sees a fresh
    path set without the cost of re-importing `_cctally_core` (which would
    break tests that cached the module object via a top-level
    `import _cctally_core`).
    """
    global APP_DIR, LEGACY_APP_DIR, LOG_DIR, DEV_MODE
    global DB_PATH, CACHE_DB_PATH, CONVERSATIONS_DB_PATH
    global CACHE_LOCK_PATH, CACHE_LOCK_CODEX_PATH, CACHE_LOCK_MAINTENANCE_PATH
    global CACHE_LOCK_ANTIGRAVITY_PATH
    global CONVERSATIONS_LOCK_PATH, CONVERSATIONS_LOCK_CODEX_PATH
    global CONVERSATIONS_LOCK_MAINTENANCE_PATH
    global STATS_LOCK_MAINTENANCE_PATH
    global JOURNAL_DIR, JOURNAL_LOCK_PATH, JOURNAL_INGEST_LOCK_PATH
    global ARTIFACT_RETENTION_LOCK_PATH
    global CONFIG_LOCK_PATH
    global CONFIG_PATH, MIGRATION_ERROR_LOG_PATH, CHANGELOG_PATH
    global HOOK_TICK_LOG_DIR, HOOK_TICK_LOG_PATH, HOOK_TICK_LOG_ROTATED_PATH
    global HOOK_TICK_THROTTLE_PATH, HOOK_TICK_THROTTLE_LOCK_PATH
    global STATUSLINE_OBSERVE_MARKER_PATH, STATUSLINE_PERSIST_LOCK_PATH
    global STATUSLINE_CANDIDATE_DIR, STATUSLINE_SELECTED_PATH
    global STATUSLINE_TRANSPORT_MARKER_PATH
    global STATUSLINE_AUTHORITATIVE_7D_PATH, STATUSLINE_AUTHORITATIVE_5H_PATH
    global STATUSLINE_ACCOUNT_BOUND_DIR, LEGACY_SPOOL_BASELINE_PATH
    global ACCOUNT_BOUND_CUTOVER_CACHE_PATH, LEGACY_WRITER_EVIDENCE_PATH
    global STATUSLINE_ACCOUNT_BOUND_V1_DIR, ACCOUNT_BOUND_REVISION_CACHE_PATH
    global STATUSLINE_ACCOUNT_BOUND_V2_DIR, ACCOUNT_BOUND_REVISION3_CACHE_PATH
    global OAUTH_BACKOFF_MARKER_PATH, OAUTH_BACKOFF_COUNT_PATH
    global UPDATE_STATE_PATH, UPDATE_SUPPRESS_PATH
    global UPDATE_LOCK_PATH, UPDATE_LOG_PATH, UPDATE_LOG_ROTATED_PATH
    global UPDATE_CHECK_LAST_FETCH_PATH, CLAUDE_SETTINGS_PATH
    global INSTALL_SUCCESS_RECORD_PATH
    global CLAUDE_PROJECTS_DIR, CLAUDE_JSON_PATH
    global TELEMETRY_INSTALL_ID_PATH, TELEMETRY_LAST_BEAT_PATH
    global TELEMETRY_NOTICE_SHOWN_PATH, TELEMETRY_FIRST_SEEN_PATH
    global PRICING_PACK_PATH, PRICING_UPDATE_STATE_PATH
    global PRICING_UPDATE_LAST_FETCH_PATH, PRICING_UPDATE_LOCK_PATH
    global PRICING_NOTICE_PATH

    home = pathlib.Path.home()

    # Dev-instance isolation (docs/superpowers/specs/2026-05-26-dev-instance-
    # isolation-design.md). Resolve the APP_DIR base first; all other path
    # constants derive from it. First match wins:
    #   1. explicit CCTALLY_DATA_DIR override (also the test/harness pin). One
    #      that names the default path or the recorded folder becomes the
    #      default path, so a disk that is gone is never recreated (#1001)
    #   2. auto-detected dev checkout -> cctally-dev (sets DEV_MODE)
    #   3. prod default (byte-identical to pre-feature behavior)
    _data_dir_override = os.environ.get("CCTALLY_DATA_DIR", "").strip()
    if _data_dir_override:
        APP_DIR = pathlib.Path(
            _lib_data_dir.normalize_override(home, _data_dir_override))
        DEV_MODE = False
    elif _is_dev_checkout():
        APP_DIR = home / ".local" / "share" / "cctally-dev"
        DEV_MODE = True
    else:
        APP_DIR = home / ".local" / "share" / "cctally"
        DEV_MODE = False
    LEGACY_APP_DIR = home / ".local" / "share" / "ccusage-subscription"
    LOG_DIR = APP_DIR / "logs"

    DB_PATH = APP_DIR / "stats.db"
    CACHE_DB_PATH = APP_DIR / "cache.db"
    CONVERSATIONS_DB_PATH = APP_DIR / "conversations.db"

    CACHE_LOCK_PATH = APP_DIR / "cache.db.lock"
    CACHE_LOCK_CODEX_PATH = APP_DIR / "cache.db.codex.lock"
    # #1144 S1 spec §6.7: the Antigravity provider flock, after the global
    # writer flock (an Antigravity writer skips the Codex slot).
    CACHE_LOCK_ANTIGRAVITY_PATH = APP_DIR / "cache.db.antigravity.lock"
    # #313 P3 (F7): dedicated maintenance flock serializing the transcript
    # retention prune across processes, held ABOVE the two provider flocks so a
    # rebuild/reingest cannot land between candidate selection and deletion.
    CACHE_LOCK_MAINTENANCE_PATH = APP_DIR / "cache.db.maintenance.lock"
    # #320: transcript ingest and maintenance are physically independent from
    # the latency-sensitive token/quota cache.  Never reuse the cache.db flock
    # namespace for conversations.db writes.
    CONVERSATIONS_LOCK_PATH = APP_DIR / "conversations.db.lock"
    CONVERSATIONS_LOCK_CODEX_PATH = APP_DIR / "conversations.db.codex.lock"
    CONVERSATIONS_LOCK_MAINTENANCE_PATH = (
        APP_DIR / "conversations.db.maintenance.lock"
    )
    # Stats index maintenance flock (2026-07-22 DB journal redesign, spec §6.3 /
    # §6.4). Held at the TOP of the lock-order law (maintenance → ingest →
    # provider flocks → txn → journal.lock) by the classifier-gated corruption
    # auto-heal and the `db rebuild --db stats` operator command, so a rebuild
    # never races a concurrent healer/vacuum and only one process quarantines +
    # recreates stats.db at a time. cache.db already has its own maintenance
    # flock above; stats gets the symmetric one now that it, too, auto-heals.
    STATS_LOCK_MAINTENANCE_PATH = APP_DIR / "stats.db.maintenance.lock"
    # Append-only observation journal (2026-07-22 DB journal redesign, spec
    # docs/superpowers/specs/2026-07-22-db-journal-redesign-design.md §4).
    # JOURNAL_DIR holds the monthly observations-YYYY-MM.jsonl segments plus
    # the one-time bootstrap-<ts>.jsonl export; the two lock files sit
    # alongside the DBs in APP_DIR. journal.lock is the µs-scale, blocking,
    # LEAF append lock (spec §4.3 — no other lock is ever taken while it is
    # held); journal.ingest.lock admits at most one stats.db writer (spec
    # §5.1). All three are APP_DIR-derived so dev/data-dir redirection carries
    # them along, exactly like the cache/conversations locks above.
    JOURNAL_DIR = APP_DIR / "journal"
    JOURNAL_LOCK_PATH = APP_DIR / "journal.lock"
    JOURNAL_INGEST_LOCK_PATH = APP_DIR / "journal.ingest.lock"
    # Retained-evidence reclamation flock (#496 S6, spec §5.3). It enters the
    # lock-order law AFTER the conversation provider flocks and BEFORE SQLite
    # transactions, which keeps `journal.lock` the leaf. Every producer of
    # retained evidence — corruption forensics, quarantine manifests, rebuild
    # records, the backups `db repair` writes — holds it SHARED across the span
    # in which its evidence is being published; the reclamation worker takes it
    # EXCLUSIVE holding nothing earlier, marks, releases, and only then deletes.
    ARTIFACT_RETENTION_LOCK_PATH = APP_DIR / "artifact-retention.lock"
    CONFIG_LOCK_PATH = APP_DIR / "config.json.lock"

    CONFIG_PATH = APP_DIR / "config.json"

    MIGRATION_ERROR_LOG_PATH = LOG_DIR / "migration-errors.log"

    # CHANGELOG_PATH: honor CCTALLY_TEST_CHANGELOG_PATH env override; otherwise
    # resolves to <repo>/CHANGELOG.md based on bin/_cctally_core.py's
    # location (alongside bin/cctally, so the parent chain is the same).
    override = os.environ.get("CCTALLY_TEST_CHANGELOG_PATH")
    if override:
        CHANGELOG_PATH = pathlib.Path(override)
    else:
        CHANGELOG_PATH = pathlib.Path(__file__).resolve().parent.parent / "CHANGELOG.md"

    HOOK_TICK_LOG_DIR = APP_DIR / "logs"
    HOOK_TICK_LOG_PATH = HOOK_TICK_LOG_DIR / "hook-tick.log"
    HOOK_TICK_LOG_ROTATED_PATH = HOOK_TICK_LOG_DIR / "hook-tick.log.1"
    HOOK_TICK_THROTTLE_PATH = APP_DIR / "hook-tick.last-fetch"
    HOOK_TICK_THROTTLE_LOCK_PATH = APP_DIR / "hook-tick.last-fetch.lock"

    # Statusline candidate arbitration (#318). The spool and derived selected
    # state are entirely APP_DIR-derived so dev/data-dir redirection remains
    # complete. The observation marker now means selected/authoritative
    # freshness; transport liveness has its own marker.
    STATUSLINE_OBSERVE_MARKER_PATH = APP_DIR / "statusline-observe.last"
    STATUSLINE_PERSIST_LOCK_PATH = APP_DIR / "statusline-persist.lock"
    STATUSLINE_CANDIDATE_DIR = APP_DIR / "statusline-candidates"
    STATUSLINE_SELECTED_PATH = APP_DIR / "statusline-selected.json"
    STATUSLINE_TRANSPORT_MARKER_PATH = APP_DIR / "statusline-transport.last"
    STATUSLINE_AUTHORITATIVE_7D_PATH = APP_DIR / "statusline-authoritative-7d.json"
    STATUSLINE_AUTHORITATIVE_5H_PATH = APP_DIR / "statusline-authoritative-5h.json"
    # #825/#832 account-bound protocol (spec section 7). Every current
    # coordination file lives under its own sibling root; the legacy paths
    # above are never read as authority after the cutover, only compared with
    # the journal-anchored legacy spool baseline. The coordinate cache only
    # accelerates locating the cutover op and never confers authority; the
    # legacy-writer evidence sidecar is diagnostic only (spec section 8).
    #
    # #797/#823/#840 (spec 4.6 B4): revision 2 of the fence moves every
    # current coordination file — candidates, intake, evaluations, control,
    # pending and retry state, acknowledgements, tombstones, frozen plans,
    # locks, transition and recovery metadata, and the protocol files below
    # — to the v2 root. No v1 state is imported. The v1 root is retired: its
    # `accounts/` tree and `transport.last` join the legacy spool inventory
    # (`_cctally_journal._legacy_spool_paths`), and this binary never writes,
    # prunes or deletes anything under it.
    #
    # #1019/#1014 (spec 4.7 C4): revision 3 moves every current coordination
    # file again, to the v3 root, for the same reason; no v2 state is
    # imported, the v2 root's `accounts/` tree and `transport.last` join the
    # legacy spool inventory, and this binary never writes, prunes or deletes
    # anything under v2 (or v1).
    STATUSLINE_ACCOUNT_BOUND_V1_DIR = APP_DIR / "statusline-account-bound-v1"
    STATUSLINE_ACCOUNT_BOUND_V2_DIR = APP_DIR / "statusline-account-bound-v2"
    STATUSLINE_ACCOUNT_BOUND_DIR = APP_DIR / "statusline-account-bound-v3"
    LEGACY_SPOOL_BASELINE_PATH = (
        STATUSLINE_ACCOUNT_BOUND_DIR / "legacy-spool-baseline.json")
    ACCOUNT_BOUND_CUTOVER_CACHE_PATH = (
        STATUSLINE_ACCOUNT_BOUND_DIR / "cutover-coordinate.json")
    #: The revision boundary's coordinate cache; like the cutover's, it only
    #: accelerates the lookup and never confers authority.
    ACCOUNT_BOUND_REVISION_CACHE_PATH = (
        STATUSLINE_ACCOUNT_BOUND_DIR / "revision-coordinate.json")
    #: The revision-3 boundary's coordinate cache (#1019/#1014), likewise an
    #: accelerator only.
    ACCOUNT_BOUND_REVISION3_CACHE_PATH = (
        STATUSLINE_ACCOUNT_BOUND_DIR / "revision3-coordinate.json")
    LEGACY_WRITER_EVIDENCE_PATH = (
        STATUSLINE_ACCOUNT_BOUND_DIR / "legacy-writer-evidence.json")
    OAUTH_BACKOFF_MARKER_PATH = APP_DIR / "oauth-backoff.until"
    # Consecutive-429 counter (text int) driving the headerless exponential
    # backoff (base * 2**count). Separate from the deadline marker so the
    # deadline file stays a single parseable float.
    OAUTH_BACKOFF_COUNT_PATH = APP_DIR / "oauth-backoff.count"

    UPDATE_STATE_PATH = APP_DIR / "update-state.json"
    UPDATE_SUPPRESS_PATH = APP_DIR / "update-suppress.json"
    UPDATE_LOCK_PATH = APP_DIR / "update.lock"
    UPDATE_LOG_PATH = APP_DIR / "update.log"
    UPDATE_LOG_ROTATED_PATH = APP_DIR / "update.log.1"
    UPDATE_CHECK_LAST_FETCH_PATH = APP_DIR / "update-check.last-fetch"
    # Written only by the install paths (#868), never by an update check.
    INSTALL_SUCCESS_RECORD_PATH = APP_DIR / "install-success.json"

    # Anonymous install-count telemetry markers (see spec 2026-07-07).
    # All four derive from APP_DIR and are re-bound here so a redirected
    # APP_DIR (tests, dev-instance isolation) carries them along.
    TELEMETRY_INSTALL_ID_PATH = APP_DIR / "install_id"
    TELEMETRY_LAST_BEAT_PATH = APP_DIR / "telemetry.last-beat"
    TELEMETRY_NOTICE_SHOWN_PATH = APP_DIR / "telemetry.notice-shown"
    TELEMETRY_FIRST_SEEN_PATH = APP_DIR / "telemetry.first-seen"

    # Fetched model prices (#1185). An installation that never fetches has
    # none of these files.
    PRICING_PACK_PATH = APP_DIR / "pricing-pack-v1.json"
    PRICING_UPDATE_STATE_PATH = APP_DIR / "pricing-update-state.json"
    PRICING_UPDATE_LAST_FETCH_PATH = APP_DIR / "pricing-update.last-fetch"
    PRICING_UPDATE_LOCK_PATH = APP_DIR / "pricing-update.lock"
    PRICING_NOTICE_PATH = APP_DIR / "pricing-notice.json"

    CLAUDE_SETTINGS_PATH = home / ".claude" / "settings.json"

    # Claude's own identity file (#341): `~/.claude.json` carries the
    # `oauthAccount` block (accountUuid / emailAddress / plan) maintained by
    # Claude Code. cctally reads it READ-ONLY for account attribution; never
    # written. Module constant so tests can `monkeypatch.setattr(_cctally_core,
    # "CLAUDE_JSON_PATH", ...)`. Rewritten in place by Claude Code, so every read
    # goes through the stat-read-stat stable-read protocol.
    CLAUDE_JSON_PATH = home / ".claude.json"

    # Claude session JSONL root. Production path is `~/.claude/projects`;
    # exposed as a module-level constant so cross-DB migrations (e.g.
    # stats migration 008) and the dispatcher's empty-disk fallback can
    # honor a fixture override via tests' `monkeypatch.setattr(
    # _cctally_core, "CLAUDE_PROJECTS_DIR", tmp_path / "...")`. The
    # `_get_claude_data_dirs()` helper in bin/cctally remains the
    # authoritative resolver for ad-hoc reads (multi-root + env-aware);
    # this constant is the single-rooted production default that 99% of
    # callers want. For multi-root, env-aware resolution (mirroring
    # `_get_claude_data_dirs`), use `_resolve_claude_projects_dirs()`.
    CLAUDE_PROJECTS_DIR = home / ".claude" / "projects"


# The statusline OAuth cache is HOST-GLOBAL and shared with the real Claude
# Code statusline, so /tmp stays the production location -- relocating it would
# change behaviour for real users. It lives here, as a module constant rather
# than inside _init_paths_from_env(), because it is deliberately NOT derived
# from APP_DIR or HOME; putting it here is what lets redirect_paths pin it and
# lets _bust_statusline_cache resolve it at CALL time instead of binding it as
# a default argument at import (#529 S4, spec section 5.4).
STATUSLINE_OAUTH_CACHE_PATH = "/tmp/claude-statusline-usage-cache.json"


def _truthy_env(name: str) -> bool:
    """A ``1``/``true``/``yes``/any-other-non-empty env value is truthy;
    unset, empty, ``0``, ``false``, ``no`` are falsey (case-insensitive,
    whitespace-stripped).

    Canonical home for boolean env-flag parsing (#279 S1 F1) — presence-only
    ``os.environ.get(...)`` checks made ``FLAG=0`` mean *enabled*, which for
    ``CCTALLY_ALLOW_PROD_MIGRATION`` / ``CCTALLY_DISABLE_DEV_AUTODETECT`` was
    the exact opposite of intent. ``_cctally_telemetry._truthy_env`` delegates
    here."""
    v = os.environ.get(name)
    return v is not None and v.strip().lower() not in ("", "0", "false", "no")


def _repo_root() -> pathlib.Path:
    """Repo root when running from a source checkout: this file lives at
    ``<repo>/bin/_cctally_core.py``, so the root is two parents up. Factored
    out as the single monkeypatch seam for the dev-mode tests."""
    return pathlib.Path(__file__).resolve().parent.parent


def _has_git_checkout_marker() -> bool:
    """True iff the running code has a ``.git`` entry at its root (#965 5.1).

    A main checkout has a ``.git`` directory and a linked worktree a ``.git``
    file; both count. Eligibility follows the code's resolved location
    (``_repo_root()``), never the current directory, and is evaluated on every
    call. No suppressor (``CCTALLY_DISABLE_DEV_AUTODETECT``,
    ``CCTALLY_ALLOW_PROD_MIGRATION``) affects it. npm and Homebrew installs
    ship without ``.git``, so they never read True."""
    return (_repo_root() / ".git").exists()


def _is_dev_checkout() -> bool:
    """True iff running from a git checkout (a ``.git`` entry at the repo
    root — a directory for a main checkout, a file for a worktree) AND the
    test/harness suppressor ``CCTALLY_DISABLE_DEV_AUTODETECT`` is unset.

    Deliberately INDEPENDENT of ``CCTALLY_DATA_DIR``: this predicate gates
    the ``setup`` guard (which protects WHICH BINARY gets wired into
    ~/.claude/settings.json), not the data-dir relocation. The npm/brew
    install copies ship without ``.git`` so they never read True."""
    if _truthy_env("CCTALLY_DISABLE_DEV_AUTODETECT"):
        return False
    return _has_git_checkout_marker()


def is_preview_channel() -> bool:
    """True when running under the maintainer-local preview channel
    (the `cctally-preview` wrapper sets CCTALLY_CHANNEL=preview). Single
    source of truth for every preview-marker surface (dashboard port +
    envelope, TUI header, --version, doctor) so the gate can't drift."""
    return os.environ.get("CCTALLY_CHANNEL") == "preview"


def _real_prod_data_dir() -> pathlib.Path:
    """The REAL user's prod data dir (~/.local/share/cctally), resolved from
    the password database rather than $HOME so it is immune to a faked HOME.

    The prod-migration guard (bin/_cctally_db.py, issue #142) compares the
    connection's DB directory against this to tell a fake-HOME test 'prod'
    (e.g. a golden harness's /tmp/scratch/.local/share/cctally) apart from
    the actual prod dir. Monkeypatchable seam: tests point it at a tmp dir to
    exercise the guard's fire path without touching real prod. Falls back to
    Path.home() only if `pwd` is unavailable (cctally targets Unix only)."""
    try:
        import pwd
        home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        home = pathlib.Path.home()
    return home / ".local" / "share" / "cctally"


def production_home() -> "pathlib.Path | None":
    """The home folder whose installation `_real_prod_data_dir` names, or None
    where a test pointed that seam at some other folder."""
    prod = _real_prod_data_dir()
    if len(prod.parents) < 3:
        return None
    home = prod.parents[2]
    return home if prod == _lib_data_dir.default_data_dir(home) else None


def _production_record() -> "tuple[dict | None, bool]":
    """The production installation's location record, and whether one exists
    that cannot be read."""
    home = production_home()
    if home is None:
        return None, False
    try:
        return _lib_data_dir.read_record(home), False
    except _lib_data_dir.RecordInvalid:
        return None, True


def _recorded_entries(record: "dict | None") -> "list[dict]":
    if not record:
        return []
    move = record["move"] or {}
    entries = [record["active"], move.get("from"), move.get("to"), *record["retained"]]
    return [entry for entry in entries if entry]


def protected_data_dirs() -> "tuple[pathlib.Path, ...]":
    """Every folder that holds, or held, the production data (#1001 §4.10): the
    default path, the folder it leads to, and the recorded ones, which stay
    protected when their link is lost or their disk is away."""
    found = [_real_prod_data_dir()]
    home = production_home()
    if home is not None:
        location = _lib_data_dir.classify(home, scan=False)
        found += [location.folder, *(e["path"] for e in location.inactive)]
        found += [e["path"] for e in _recorded_entries(_production_record()[0])]
    return tuple(dict.fromkeys(pathlib.Path(path) for path in found if path))


def is_protected_data_dir(path) -> bool:
    """Whether a development binary has to leave ``path`` alone (#1001 §4.10).

    By file identity, so any spelling counts, and by the folder's own marker, so
    a copy that the user renamed counts too. A record that cannot be read could
    name any folder: then only the development and preview folders are free."""
    if any(_lib_data_dir.same_place(path, known) for known in protected_data_dirs()):
        return True
    record, unreadable = _production_record()
    if unreadable:
        return (os.path.isdir(path)
                and not _lib_data_dir.is_sibling(production_home(), path))
    known = {entry["folderId"] for entry in _recorded_entries(record)}
    if not known:
        return False
    try:
        marker = _lib_data_dir.read_marker(path)
    except OSError:
        return False
    return bool(marker) and marker.get("folderId") in known


# === Statusline-persist / OAuth-backfill tunables ==========================
# Internal (no config UI — YAGNI, spec §Out of scope); test injection only.
# Spec 2026-07-17-usage-statusline-fallback-design.
#
# STATUSLINE_OAUTH_POLL_SECONDS: the account-wide authoritative confirmation
#   cadence driven by Claude Code's 30-second statusline timer. Keep it below
#   the timer so scheduling jitter does not skip every other tick.
# OAUTH_BACKFILL_STALE_SECONDS: the matching selected-freshness gate shared by
#   statusline-driven and hook-driven automatic OAuth refreshes.
# OAUTH_BACKOFF_BASE_SECONDS / OAUTH_BACKOFF_CAP_SECONDS: the headerless
#   exponential 429 backoff (base * 2**consecutive_429, capped).
STATUSLINE_CANDIDATE_TTL_SECONDS = 90
STATUSLINE_CANDIDATE_FUTURE_SKEW_SECONDS = 5
STATUSLINE_CANDIDATE_DOCUMENT_MAX_BYTES = 4 * 1024
STATUSLINE_SELECTED_DOCUMENT_MAX_BYTES = 1024 * 1024
STATUSLINE_TOMBSTONE_DOCUMENT_MAX_BYTES = 1024
# STATUSLINE_REFRESH_INTERVAL_DEFAULT (#311): the value `cctally setup`
# writes into Claude Code's settings.json `statusLine.refreshInterval` when a
# recognized cctally statusLine block lacks one. Claude Code re-runs the
# statusline command on this fixed timer "in addition to the event-driven
# updates", which keeps the usage-persistence feeder ticking while a parent
# session waits on a long subagent (event-driven updates go quiet then). MUST
# Add-when-absent only; a user-set value is never mutated.
STATUSLINE_REFRESH_INTERVAL_DEFAULT = 30
STATUSLINE_OAUTH_POLL_SECONDS = 25.0
OAUTH_BACKFILL_STALE_SECONDS = STATUSLINE_OAUTH_POLL_SECONDS
OAUTH_BACKOFF_BASE_SECONDS = 60.0
OAUTH_BACKOFF_CAP_SECONDS = 3600.0


_init_paths_from_env()


# === stats.db epoch-rebuild versioning (DB journal redesign §7.1/§8) ==
#
# stats.db is no longer a versioned migration target — it is a DISPOSABLE index
# materialized from the append-only journal. A single ``STATS_INDEX_EPOCH``
# integer (stamped via ``PRAGMA user_version``, safely above the legacy 0–13
# range) versions the index; ANY mismatch resolves by journal rebuild, and
# ``DowngradeDetected``-bricking ceases for stats. ``LEGACY_STATS_HEAD`` is the
# frozen legacy migration head (``len(_STATS_MIGRATIONS)``): a stats.db whose
# ``user_version`` is still in the legacy range (<= 13) is a pre-journal install
# that ``open_db`` cuts over to the epoch on first open (spec §8). Schema change
# = bump ``STATS_INDEX_EPOCH`` (never a new stats migration — the registry is
# frozen).
#
# 1000 -> 1001 (#341, multi-account): the stats index gains the account
# dimension (account_key on every derived table + the accounts registry). An
# existing epoch-1000 index resolves the mismatch through the account
# epoch-transition coordinator (``_cctally_journal.run_epoch_transition``):
# resolve the cutover identity, append the canonical cutover op, then rebuild
# account-scoped. See docs/superpowers/specs/2026-07-23-multi-account-design.md §2.
# 1001 -> 1002 (#372 Task A): the disposable index gains the effective-event
# revision summary consumed by correction planning/live replay. Rebuild selects
# the highest completed revision before folding; the legacy migration registry
# remains frozen.
# 1002 -> 1003 (#402 Task A): persist the selector's bounded structural
# correction-batch violations in the disposable index so shallow Dashboard/TUI
# Doctor gathers cannot report false health without rescanning the whole journal.
# 1003 -> 1004 (#410 Task B): pair the public journal cursor with the exact
# prefix atomically applied to the materialized index. A cursor-only hand edit
# can no longer skip an already-durable event and make its natural key look new.
# 1004 -> 1005 (public #5): the incremental Codex quota projection. Adds the
# reverse map + composable per-group digest on `quota_window_blocks` and the
# `quota_projection_ledger_state` row (change-ledger watermark, interpretation
# version, and the two alert axes that are not functions of window dirtiness).
# It is an epoch bump and NOT a stats migration because the registry is frozen
# AND because an epoch-current open returns before any schema work — an
# `add_column_if_missing` would never run on an upgraded install, so the column
# would simply never appear. Every upgrading install therefore rebuilds stats.db
# from the journal on first open; that is the documented resolution for an epoch
# mismatch and a real one-time cost, not a free change.
# 1005 -> 1006 (public #5, I2 review): the periodic verification. Adds
# `quota_projection_ledger_state.last_full_pass_at`, the deadline a time-based
# full pass is measured against. Same mechanical reason as 1005 — an
# epoch-current open returns before any schema work — so it is a second bump
# rather than an amendment to the first.
# 1006 -> 1007 (#460): scheduled quota-alert ownership. Adds the per-root
# future-capture schedule that lets a matured boundary widen to its owning root
# instead of deferring forever on a quiet hook-only install.
# 1007 -> 1008 (#496 S3): in-place transactional publication. Adds
# `stats_publication_stamp`, the publication identity written inside the
# publication transaction. It replaces the marker's `scratchPath` crash
# discriminator, which an in-place publish inverts because it attaches the
# scratch read-only and leaves it on disk whether the transaction committed or
# rolled back. A stats schema change is an epoch bump and never a migration;
# the 13-migration registry stays frozen. Each install pays one rebuild on
# upgrade, deferred to the background worker by #453.
# 1008 -> 1009 (#496 S5b): durable replay selection. Adds the three
# `journal_selector_*` tables reproducing `resolve_effective_events`' six
# accumulators, `stats_quota_projection_state` (reserved by Stage 1, set by
# Stage 3), plus `journal_effective_events.winning_sequence` /
# `.conflict_hashes_json` and `journal_protocol_violations.available_after`.
# Same mechanical reason as every bump since 1005: an epoch-current open returns
# before any schema work, so an `add_column_if_missing` would never run on an
# upgraded install and the column would simply never appear. The registry stays
# frozen at 13 and an epoch mismatch resolves by rebuild.
# 1009 -> 1010 (#538 Task A): retire WAL for the disposable stats index. Every
# stats connection now uses DELETE/FULL rollback journaling, structurally
# removing the shared-memory WAL page map implicated by the retained corruption
# bundles. The one-time rebuild is the mode transition; no stats migration is
# added and cache/conversations remain WAL/NORMAL.
# 1010 -> 1011 (#661 S2 §6.4): the meter-rate-change event family. Adds
# `meter_rate_change_events`, a durable forward-only record that one provider
# metering-rate transition was observed, keyed
# `(provider, account_key, effective_from)`. It is an epoch bump and NOT a
# stats migration for the two reasons every bump since 1005 carries: the
# 13-entry registry is frozen, AND an epoch-current open returns before any
# schema work, so a `@stats_migration` handler would never run on an upgraded
# install and the table would simply never appear. `quota_alert_arming` is the
# precedent the family follows — a journaled STATE record whose boundary
# survives a rebuild, so history cannot re-fire.
# 1011 -> 1012 (#750 S2 §3.6): the rate-change disclosure evidence. Adds four
# NULLABLE columns to `meter_rate_change_events` — `withholding_status`,
# `detector_input_causes`, `composition_provenance` and
# `baseline_withheld_days` — so a transition admitted by #688's
# detection-keyed path carries the analysis's own stamp on the ROW rather than
# only on the notification that may never have been delivered. It is an epoch
# bump for the same two reasons every bump since 1005 carries: the 13-entry
# registry is frozen, AND an epoch-current open returns before any schema
# work, so neither a `@stats_migration` handler nor an
# `add_column_if_missing` would ever run on an upgraded install and the
# columns would simply never appear.
# 1012 -> 1013 (#750 S3 §1.6): reset-event origin identity plus transactional
# debounce state. Adds `week_reset_events.origin_observation_id` (the raw
# journal id of the observation that caused the reset) and the two PARTIAL
# unique indexes that carry the dual-shaped identity — a row with an origin is
# unique on `(account_key, origin_observation_id)`, a legacy origin-null row
# keeps the old `(account_key, old_week_end_at, new_week_end_at)` tuple, and
# the table-level UNIQUE is retired because a single index cannot express
# both. Also adds `weekly_reset_debounce_state`, which replaces the filesystem
# reset-to-zero marker so an ARM or a CONFIRM commits in the same stats
# transaction as the journal cursor and the reset event. The identity change
# is what lets two genuinely distinct resets share one boundary tuple while
# one physical reset detected twice stays one event. The mechanical reason it
# is a bump and not a migration is unchanged: the registry is frozen at 13,
# and an epoch-current open returns before any schema work, so a handler or an
# `add_column_if_missing` would never run on an upgraded install.
# 1013 -> 1014 (#769 S2 §3): source-local five-hour credit confirmation state.
# Adds `five_hour_credit_confirmation_state`, keyed
# `(account_key, five_hour_window_key, source)`. Five-hour credit detection
# used to compare an incoming reading against the latest accepted snapshot
# whatever contributor produced it, so one stale `source=statusline` sample
# below an `source=api` baseline fabricated a credit with no confirmation from
# any source (the 2026-09-04 incident, #751). The state carries each
# contributor's own pre-drop baseline and its pending descent, so a descent
# observed by one source can only be confirmed by a later, distinct
# observation from that same source. It is disposable operational state rather
# than journal truth — the rebuild does not reproduce it and must not count it
# — and the cold-start consequence of losing it is stated at the helpers in
# `bin/_cctally_record.py`. The mechanical reason this is a bump and not a
# migration is unchanged: the registry is frozen at 13, and an epoch-current
# open returns before any schema work, so a handler or an
# `add_column_if_missing` would never run on an upgraded install.
# 1014 -> 1015 (#769 S11, issue #824): weekly_usage_snapshots gains
# `weekly_observation_held`, which separates a weekly value that was genuinely
# observed on this tick from one carried forward so a weekly-clamped tick can
# still persist its five-hour evidence. Before it, a tick whose weekly percent
# clamped against the stored high-water mark wrote no row at all, so the same
# tick's genuine five-hour reading was discarded — unclamped and unpersisted.
# A held row (`weekly_observation_held = 1`) carries the tick's own capture
# time, source and five-hour fields, while its weekly value and boundary are
# copied from the latest non-held basis. Weekly readers exclude held rows;
# five-hour readers include them. The mechanical reason this is a bump and not
# a migration is unchanged: the registry is frozen at 13, and an epoch-current
# open returns before any schema work, so a handler or an
# `add_column_if_missing` would never run on an upgraded install.
# 1015 -> 1016 (#869): an open five-hour block records the pricing evidence
# used to compute its current cost. Closing a different block on a successor
# tick must carry that earlier evidence into the journal, even after this
# binary learns a new model card. A pre-existing open projection that was
# rebuilt without the marker remains unproven until a new tick recomputes it.
# 1016 -> 1017 (#901 §5.3, T3): read indexes only. Every stats digest relation
# (`_lib_dashboard_sources._CODEX_STATS_DIGEST_RELATIONS` and
# `_CLAUDE_STATS_DIGEST_RELATIONS`) sorted its whole relation through a temp
# b-tree on every dashboard build, and `_fetch_current_week_snapshots` grouped
# every boundary-aware and legacy-date snapshot the same way; each now streams
# through an index in its own order (`_STATS_READ_INDEX_DDL`). No table or
# column changes and no digest byte moves. The same epoch carries Amendment 1's
# history-read indexes (items 2-7 and 9, `c901-design-2`, with item 2's second
# single-root index from Amendment 1c, `c901-design-3`): every full dashboard
# build enumerated weekly blocks, milestone weeks, root keys, group pairs,
# reset events and subscription anchors through temp b-trees. The mechanical
# reason this is a bump and not a migration is unchanged: the registry is
# frozen at 13, and an epoch-current open returns before any schema work, so a
# schema helper alone would never run on an upgraded install.
# 1017 -> 1018 (#825/#832 spec section 6): the same journal now has a different
# authoritative interpretation — the account-bound admission predicate excludes
# unstamped post-cutover records before any derivation — so an index
# materialized under the old interpretation is not current even though its
# schema is usable. The epoch also carries the disposable
# `journal_admission_summary` table, whose presence is the protocol marker
# `_cctally_store.validated_read_snapshot` checks inside each decision
# scope's own snapshot. An epoch transition, not a numbered migration: the
# registry stays frozen at 13.
# 1018 -> 1019 (#797/#823/#840 spec 4.6 B6): revision 2 of the fence changes
# the authoritative interpretation of retained journal records again — after
# the `account_bound_revision` boundary a Claude-scoped record without
# `wpr == 2` is excluded — so an index, a derivation-completeness proof or a
# selector continuation produced under revision 1 is not current. The #825
# section 6 precedent; still no numbered migration and no accounting column.
# The same epoch carries the provider-sample index state of stage 1 (#797
# Task 2, spec 4.3 D8 and D11), so 1019 is introduced once: the
# `claude_oauth_samples` projection of raw api observations carrying
# `oauth_request_started_at`, the `claude_weekly_observation_decisions`
# projection of reviewed weekly decision ops that resolves a sample's weekly
# eligibility at read time, and four NULLABLE identity columns on
# `five_hour_credit_confirmation_state` (`baseline_observation_id`,
# `baseline_generation`, `pending_generation`, `pending_position`) that the
# five-hour credit generation (Task 5) writes. Both projections are rebuilt
# from the journal; the confirmation state stays disposable.
# 1019 -> 1020 (#1019/#1014 spec 4.7 C6): revision 3 of the fence changes the
# authoritative interpretation once more — after the
# `account_bound_revision_v3` boundary a Claude-scoped record without
# `wpx == 3` is excluded — so an index, a derivation-completeness proof or a
# selector continuation produced under revision 2 is not current. No
# numbered migration and no accounting column; the rebuild runs under #997's
# bounded profile.
# 1020 -> 1021 (#943/#956 spec 4.7): a five-hour credit's exact boundary.
# `five_hour_credit_confirmation_state` gains `pending_captured_at_utc` (the
# arming observation's capture second, recorded by both detectors) and the
# new harvest family `five_hour_credit_boundaries` (`fhcb`, order 29) retains
# that second beside the credit, whose floored slot stays its identity. Every
# post-credit read compares against the resolved boundary, so an index
# materialized under the floored band is not current. No numbered migration;
# `DERIVATION_FRONTIER_EPOCH` is unchanged.
# The same epoch also covers #956 class 2 (spec 4.6): every five-hour block
# creation retains an opening fact in `five_hour_block_openings` (`fhbo`,
# order 35), whose fold materializes the open block, and open-block end
# columns come from one capture-order projection.
# 1021 -> 1022 (#1015 spec 5.1, 5.7): correction-to-fit lineage. New
# journal-truth projections `claude_weekly_observation_index`,
# `claude_weekly_correction_history`, `claude_weekly_correction_ops`,
# `correction_batch_lineage` and `correction_batch_footprint`, the
# `meter_rate_change_supersessions` table and the NULLABLE
# `meter_rate_change_events.fit_lineage` column, so an index built without
# them is not current. No numbered migration; `DERIVATION_FRONTIER_EPOCH` is
# unchanged.
# 1022 -> 1023 (#948 spec 6.11): per-axis automatic recovery from the
# outcome quarantine. `outcome_quarantine_envelope` and
# `outcome_quarantine_certificates` are replaced by
# `outcome_quarantine_episodes`, `outcome_quarantine_bounds` and
# `outcome_quarantine_axis_state`, so an index built without them is not
# current. No numbered migration; `DERIVATION_FRONTIER_EPOCH` is unchanged.
# 1023 -> 1024 (#1018 twin spec 5.1): current-week freshness from confirming
# weekly readings. `claude_weekly_observation_index` gains `weekly_percent`,
# `weekly_resets_at_utc`, `weekly_reading_genuine` and
# `weekly_freshness_eligible`, and the partial covering index
# `idx_claude_weekly_observation_index_freshness` serves the confirmation
# lookup, so an index built without them is not current. The index
# population and `captured_at_utc` are unchanged. No numbered migration;
# `DERIVATION_FRONTIER_EPOCH` is unchanged.
# 1024 -> 1025 (#1145 S2 spec 6.6): the Antigravity quota fold. New
# journal-truth projections `antigravity_quota_frames`,
# `antigravity_quota_readings` and `antigravity_quota_fold_diagnostics`
# with their three indexes, and the Claude budget digest's partial index
# `idx_budget_milestones_alert_digest` now selects `vendor = 'claude'`, so an
# index built without them holds no folded receipt. No numbered migration;
# `DERIVATION_FRONTIER_EPOCH` is unchanged.
# Amendment A1 (same unreleased epoch, no bump): `reset_ms` on the readings,
# their two indexes partial on usable readings, the frame coordinate index,
# and the derived cache `antigravity_quota_pairs` /
# `antigravity_quota_intervals` with `idx_antigravity_quota_intervals_end`.
# A development store stamped 1025 before the amendment is rebuilt from its
# journal (`cctally db rebuild --db stats`).
# 1025 -> 1026 (#876 spec 4.1, 4.5): a five-hour block closes at its window's
# end. New journal-truth projections `five_hour_close_rule` (the observation
# that dates the rule change) and `five_hour_block_members` (the requests each
# close counted), so an index built without them would close by the old rule
# or count a request twice. No numbered migration;
# `DERIVATION_FRONTIER_EPOCH` is unchanged.
# 1026 -> 1027 (#1260 spec 1): resets of an Antigravity quota window. New
# journal-truth projections `antigravity_quota_resets` and
# `antigravity_quota_reset_corrections` with their identity indexes, the
# marker `antigravity_quota_reset_state` (every receipt of this index was
# evaluated; never journaled, absent after a rebuild), and `segment_key` last
# in the unique key of `quota_threshold_events`, so a threshold can alert once
# per segment. No numbered migration; `DERIVATION_FRONTIER_EPOCH` is unchanged.
# Bump checklist (partners, regenerate commands, tripwires): tests/test_stats_index_epoch_pin.py.
STATS_INDEX_EPOCH = 1027
LEGACY_STATS_HEAD = 13
#: The first epoch whose unique keys name the account (v1.81.0).
FIRST_ACCOUNT_STATS_EPOCH = 1001
#: #1270: what a store with older keys is stamped once its history is in the
#: journal. No release used it, so every open hands it to the epoch rebuild.
PRE_ACCOUNT_STATS_EPOCH = 999


#: #496 S1 F1. A NEW branch, for a state that cannot occur before the
#: publication transaction exists: a replacement index was published and then
#: failed validation on a fresh connection. The existing corrupt-stats text
#: says the database "is never auto-recreated", which would be false here, so
#: this path gets its own wording. It does not alter the heal message or any
#: other corruption path.
STATS_PUBLICATION_FAILED_MSG = (
    "stats.db published a rebuilt index that then FAILED validation, so the "
    "live index is known bad and cctally refuses to use it. path: {path}. "
    "The rebuild record naming the failing check is at {record}. The damaged "
    "predecessor was preserved under quarantine/ with a forensics bundle in "
    "logs/. Recovery: run `cctally db rebuild --db stats`."
)

#: #496 S3. The text above describes PHYSICAL replacement, which is now the
#: fallback. In-place publication drops the live generation and installs the
#: scratch's inside one transaction, so it preserves nothing and allocates no
#: quarantine directory — and the sentence about a preserved predecessor would
#: send a user whose index is already known bad to a directory that does not
#: exist. Selected by the mechanism the publication marker records.
STATS_PUBLICATION_FAILED_IN_PLACE_MSG = (
    "stats.db published a rebuilt index that then FAILED validation, so the "
    "live index is known bad and cctally refuses to use it. path: {path}. "
    "The rebuild record naming the failing check is at {record}. This index "
    "was published in place, so no copy of the previous index was kept; every "
    "row it holds is derived from the append-only journal, which the "
    "publication did not touch. Recovery: run `cctally db rebuild --db stats`."
)


# === Telemetry constants (non-path; see spec 2026-07-07) =============
#
# These are static (not APP_DIR-derived) so they live outside
# `_init_paths_from_env()`. The kernel `bin/_cctally_telemetry.py` reads
# them at call time via its `_core()` accessor.
#
# Public, non-secret domain-separation constant folded into the monthly
# rotating token (SHA-256, truncated to 32 hex). It only namespaces
# cctally's token from any other consumer of the same install_id — it is
# NOT a secret and leaking it discloses nothing about the install.
TELEMETRY_PEPPER = "cctally-install-count-v1"
# Default beat endpoint; overridable for tests via CCTALLY_TELEMETRY_ENDPOINT.
TELEMETRY_ENDPOINT_DEFAULT = "https://cctally-telemetry.cctally.workers.dev/beat"
# Send at most one beat per this many seconds (mtime-gated on the beat marker).
TELEMETRY_BEAT_THROTTLE_SECONDS = 24 * 3600
# Wait this long after first eligibility before sending the first beat.
TELEMETRY_FIRST_BEAT_GRACE_SECONDS = 24 * 3600


def _resolve_claude_projects_dirs() -> list[pathlib.Path]:
    """Return Claude Code projects dirs that exist on disk, env-aware.

    Mirrors `_get_claude_data_dirs()` in bin/cctally but returns the
    `projects/` subdir directly (since cross-DB migrations only care
    about the JSONL root, not the parent Claude data dir). Honors
    ``CLAUDE_CONFIG_DIR`` (comma-separated multi-root) and falls back
    to ``~/.config/claude`` then ``~/.claude``.

    Used by stats migration 008's gate helper to avoid falsely
    short-circuiting Layer C's empty-disk fallback when the user has
    ``CLAUDE_CONFIG_DIR=/other/path`` set AND no ``~/.claude/projects``
    dir on disk: the gate would otherwise see zero JSONL files at the
    hardcoded ``CLAUDE_PROJECTS_DIR`` and "pass" the gate, then run the
    recompute as a no-op against an empty cache.

    Tests can also feed an explicit list to the gate helper directly,
    skipping this resolver.
    """
    env_val = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if env_val:
        candidates = [pathlib.Path(p.strip()) for p in env_val.split(",") if p.strip()]
        result = [
            d / "projects"
            for d in candidates
            if d.is_dir() and (d / "projects").is_dir()
        ]
        if result:
            return result

    home = pathlib.Path.home()
    defaults = [
        home / ".config" / "claude",
        home / ".claude",
    ]
    return [d / "projects" for d in defaults if d.is_dir() and (d / "projects").is_dir()]


# === Logging =========================================================


def eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)


# === Datetime helpers ================================================


def now_utc_iso(now_utc: dt.datetime | None = None) -> str:
    """Return a UTC-ISO 'Z'-suffixed timestamp with seconds precision.

    When ``now_utc`` is omitted (the default), reads wall-clock — existing
    behavior, preserved byte-for-byte for all existing callers. When a
    tz-aware UTC datetime is supplied (typically via ``_command_as_of()``),
    it is used verbatim so callers that honor ``CCTALLY_AS_OF`` get a
    stable, caller-pinned timestamp.
    """
    value = now_utc if now_utc is not None else dt.datetime.now(dt.timezone.utc)
    return (
        value.astimezone(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _iso_to_epoch(s: str) -> int:
    """Parse an ISO-8601 timestamp and return Unix epoch seconds.

    Naive ISO strings (no timezone) are treated as UTC, matching the
    statusline-command.sh ``_iso_to_epoch`` helper. ``Z`` suffix is
    handled by mapping to ``+00:00`` since ``datetime.fromisoformat``
    accepts ``Z`` natively from Python 3.11.
    """
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int(parsed.timestamp())


def _format_short_duration(seconds: int) -> str:
    """Format a duration as a short top-two-units string.

    Examples: ``6d 4h``, ``2h 15m``, ``2h``, ``45m``, ``30s``, ``0s``.
    Mirrors the shape used by ``~/.claude/statusline-command.sh``'s
    format_duration helper. Negative inputs clamp to ``0s``.
    """
    s = max(0, int(seconds))
    if s >= 86400:
        days = s // 86400
        hours = (s % 86400) // 3600
        return f"{days}d {hours}h" if hours else f"{days}d"
    if s >= 3600:
        hours = s // 3600
        minutes = (s % 3600) // 60
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    if s >= 60:
        return f"{s // 60}m"
    return f"{s}s"


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_date_str(value: str, label: str) -> dt.date:
    s = value.strip()
    if not _DATE_RE.match(s):
        raise ValueError(f"{label} must be YYYY-MM-DD")
    return dt.date.fromisoformat(s)


def parse_iso_datetime(value: str, label: str) -> dt.datetime:
    s = value.strip()
    if not s:
        raise ValueError(f"{label} must be a non-empty ISO datetime")
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be ISO datetime") from exc

    if parsed.tzinfo is None:
        # internal fallback: host-local intentional
        local_tz = dt.datetime.now().astimezone().tzinfo
        parsed = parsed.replace(tzinfo=local_tz)
    # internal fallback: host-local intentional
    return parsed.astimezone()


def format_local_iso(d: dt.date, end_of_day: bool) -> str:
    t = dt.time(23, 59, 59) if end_of_day else dt.time(0, 0, 0)
    # internal fallback: host-local intentional
    local_dt = dt.datetime.combine(d, t).astimezone()
    return local_dt.isoformat(timespec="seconds")


def _normalize_week_boundary_dt(value: dt.datetime) -> dt.datetime:
    """
    Normalize known Anthropic boundary jitter.

    Anthropic resets are always on hour boundaries. Relative reset text
    ("in XX hr YY min") produces minute-level drift on every capture, and
    the UI occasionally alternates between HH:00 and HH-1:59 for the same
    logical reset.

    Canonicalization: round to the nearest hour.
    - minutes 0..29 -> HH:00
    - minutes 30..59 -> (HH+1):00
    """
    normalized = value.replace(second=0, microsecond=0)
    if normalized.minute >= 30:
        normalized = (normalized + dt.timedelta(hours=1)).replace(
            minute=0,
            second=0,
            microsecond=0,
        )
    elif normalized.minute > 0:
        normalized = normalized.replace(
            minute=0,
            second=0,
            microsecond=0,
        )
    return normalized


# === Time-of-day (CCTALLY_AS_OF hooks) ==============================


def _command_as_of() -> dt.datetime:
    """Testing hook: CCTALLY_AS_OF env var overrides wall-clock `now` for
    time-dependent commands. Shared by cmd_project, cmd_weekly,
    cmd_cache_report, cmd_codex_weekly, cmd_diff (and any future
    time-dependent command). Format: ISO-8601 with Z or explicit tz offset.
    """
    override = os.environ.get("CCTALLY_AS_OF")
    if override:
        override = override.strip()
        if override.endswith("Z"):
            override = override[:-1] + "+00:00"
        return dt.datetime.fromisoformat(override).astimezone(dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc)


def _as_of_or_command(as_of: "str | None") -> dt.datetime:
    """Capture-time reference datetime for the derivation chokepoints (DB
    journal redesign spec §5.2.3). When the ingester injects a record's ``at``
    as ``as_of`` (ISO-8601 with ``Z`` / explicit offset), parse it to UTC so
    derivation is replay-deterministic; otherwise fall back to the legacy
    ``_command_as_of()`` wall clock (honoring the ``CCTALLY_AS_OF`` test hook).
    Passing ``None`` keeps today's behavior bit-identical for legacy callers.
    """
    if as_of:
        s = as_of.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(s)
        # I3 gate pickup: reject a naive capture time. `.astimezone()` on a
        # naive datetime silently assumes HOST-LOCAL, which would make
        # capture-time-pure derivation non-deterministic across hosts (the very
        # thing §5.2.3 injection exists to prevent). A journal `at` is always
        # UTC ISO-Z / explicit-offset by construction, so a naive value here is
        # a caller bug — fail loud instead of guessing the offset.
        if parsed.tzinfo is None:
            raise ValueError(
                f"_as_of_or_command: naive capture time {as_of!r} "
                "(expected ISO-8601 with 'Z' or an explicit offset)"
            )
        return parsed.astimezone(dt.timezone.utc)
    return _command_as_of()


def _now_utc() -> dt.datetime:
    """UTC now, with CCTALLY_AS_OF env override for fixture-stability.

    Single time source for the `update` subcommand and its supporting
    state machine (TTL gates, ``remind_after.until_utc`` comparisons,
    log timestamps, install-method detection cache). Mirrors the
    documented CCTALLY_AS_OF precedent (see CLAUDE.md — `project` has
    a hidden `CCTALLY_AS_OF` env hook, and `_command_as_of` /
    `_share_now_utc` reuse it for `weekly`/`forecast`/share-render).
    Accepts ISO-8601 with `Z` or explicit offset; result is always
    tz-aware UTC.

    Raises ValueError on malformed CCTALLY_AS_OF — deliberate fail-loud
    for the dev hook so fixture authors notice typos immediately rather
    than silently falling back to wall-clock time.
    """
    override = os.environ.get("CCTALLY_AS_OF")
    if override:
        override = override.strip()
        if override.endswith("Z"):
            override = override[:-1] + "+00:00"
        return dt.datetime.fromisoformat(override).astimezone(dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc)


# === Week-name + bounds =============================================


DEFAULT_WEEK_START = "monday"

WEEKDAY_MAP = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


def get_week_start_name(config: dict[str, Any], override: str | None = None) -> str:
    if override:
        name = override.strip().lower()
    else:
        name = str(config.get("collector", {}).get("week_start", DEFAULT_WEEK_START)).strip().lower()
    if name not in WEEKDAY_MAP:
        raise ValueError(
            f"Invalid week start '{name}'. Allowed: {', '.join(WEEKDAY_MAP.keys())}"
        )
    return name


def compute_week_bounds(anchor_dt: dt.datetime, week_start_name: str) -> tuple[dt.date, dt.date]:
    start_idx = WEEKDAY_MAP[week_start_name]
    # internal fallback: host-local intentional
    local_anchor = anchor_dt.astimezone()
    local_date = local_anchor.date()
    diff = (local_date.weekday() - start_idx) % 7
    start = local_date - dt.timedelta(days=diff)
    end = start + dt.timedelta(days=6)
    return start, end


# === Path primitive =================================================


def _is_private_owned_dir(target) -> bool:
    """True when one following ``os.stat`` shows ``target`` is a directory
    with mode exactly 0700 (no special bit) owned by the effective user.
    #1216 §5.8: `open_cache_db`'s `_path_mode_state` rule; it follows
    symlinks as ``mkdir`` and ``chmod`` do, so a symlinked data directory is
    judged by its target. A stat failure is False."""
    try:
        st = os.stat(target)
    except OSError:
        return False
    return (stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700
            and st.st_uid == os.geteuid())


def data_dir_request() -> dict:
    """How this process selected ``APP_DIR``, as `_lib_data_dir.classify`
    takes it (#1001). A path that is not the default one counts as an override,
    also when a test set ``APP_DIR`` directly."""
    home = pathlib.Path.home()
    if DEV_MODE:
        return {"development": True}
    if APP_DIR == _lib_data_dir.default_data_dir(home):
        return {}
    return {"override": str(APP_DIR), "preview": is_preview_channel()}


def data_dir_location(**options) -> "_lib_data_dir.Location":
    """The classifier's answer for this process. Reads only."""
    return _lib_data_dir.for_report(_lib_data_dir.classify(
        pathlib.Path.home(), **{**data_dir_request(), **options}))


def data_dir_shown(location: "_lib_data_dir.Location") -> str:
    """The path that reports name: the folder that a link leads to, and
    otherwise the path as it was given."""
    if location.source in ("link", "recorded") and location.folder:
        return location.folder
    return str(APP_DIR)


def ensure_dirs() -> None:
    # #1001 §4.4: the folder may have been replaced since this process was
    # admitted, and one that is created here is locked at once.
    _lib_data_dir.require_admitted()
    # #1216 §5.8: `load_config()` reaches here on every sync tick. When both
    # directories are already private and the user's, nothing is created or
    # hardened; the only AD20 duty left is retiring a stale access record,
    # which a private directory never carries. It never re-stats and mints
    # a record: a record follows only an actual chmod attempt (revision 20).
    # Every other state (a stat failure, a special bit, a non-directory, a
    # foreign owner) takes the path below unchanged.
    if _is_private_owned_dir(APP_DIR) and _is_private_owned_dir(LOG_DIR):
        _retire_data_dir_access_record()
        return
    APP_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _lib_data_dir.require_admitted()
    # cache.db holds plaintext conversation prose at rest (Plan 2, spec §5), so
    # the data dir must be 0700. Hardening it here in the shared primitive means
    # a stats-first cold start — open_db() materializing APP_DIR before any
    # cache.db open (e.g. record-usage) — is covered, not only the
    # open_cache_db backstop (which keeps its own chmod). Best-effort and
    # idempotent: swallow OSError + continue (issue #150).
    try:
        os.chmod(APP_DIR, 0o700)
    except OSError as exc:
        eprint(f"[core] could not chmod data dir 0700 ({exc}); continuing")
        _record_data_dir_access_after_chmod(exc)
    else:
        _record_data_dir_access_after_chmod(None)
    # #496 S6 §9.4: LOG_DIR was created at the umask and was drwxr-xr-x, the
    # same class of defect as the 0644 stats family. It holds corruption
    # forensics bundles and rebuild records, which name paths and carry damage
    # detail, so it gets the data directory's mode rather than the umask's.
    try:
        os.chmod(LOG_DIR, 0o700)
    except OSError as exc:
        eprint(f"[core] could not chmod log dir 0700 ({exc}); continuing")


#: AD20 (#787 / #861 spec revision 16): the owner's record that this data
#: directory's filesystem did not take the 0700 mode (exFAT, FAT, SMB).
DATA_DIR_ACCESS_RECORD_NAME = "data-dir-access.json"
_DATA_DIR_ACCESS_FIELDS = ("st_dev", "st_ino", "st_mode", "st_uid")
#: The ``chmod`` errnos by which a filesystem refuses modes outright (AD20
#: revision 20); ENOTSUP and EOPNOTSUPP are one value on Linux, two on macOS.
_DATA_DIR_MODE_REFUSED_ERRNOS = frozenset(
    getattr(errno, name) for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP")
    if hasattr(errno, name))


def data_dir_access_record_path() -> pathlib.Path:
    return APP_DIR / DATA_DIR_ACCESS_RECORD_NAME


def _record_data_dir_access_after_chmod(chmod_error: "OSError | None") -> None:
    """The AD20 minting rule (revision 20) for an owner that just tried
    ``chmod(APP_DIR, 0o700)``: ``chmod_error`` is what it raised, or ``None``.

    Linux ``vfat``/``exfat`` mounted without ``quiet`` refuse mode changes
    with ``EPERM``/``ENOTSUP``/``EOPNOTSUPP``, which on a user-owned
    directory shows the filesystem does not enforce modes (on an enforcing
    one the owner gets ``EPERM`` only from an immutable flag or a sandbox,
    neither of which lets another user loosen it), so the record is decided
    as after a successful ``chmod``. Any other ``OSError`` (``EIO``,
    ``EACCES``, ...) is an ordinary hardening failure: nothing is minted or
    removed, so query sessions keep refusing the directory."""
    if chmod_error is None or chmod_error.errno in _DATA_DIR_MODE_REFUSED_ERRNOS:
        _record_data_dir_access()


def _retire_data_dir_access_record() -> None:
    """Remove a stale `data-dir-access.json` from a private data directory
    (AD20); best-effort like the chmod that precedes it."""
    record = data_dir_access_record_path()
    try:
        record.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        eprint(f"[core] could not remove {record.name} ({exc}); continuing")


def _record_data_dir_access() -> None:
    """The owner half of the AD20 access policy, run by `ensure_dirs()` after
    its ``chmod(0o700)`` returned success or raised ``EPERM``, ``ENOTSUP`` or
    ``EOPNOTSUPP`` (any other ``chmod`` error mints nothing).

    It re-stats the data directory. A user-owned directory that still
    carries group or other bits after that ``chmod`` is on a filesystem
    that ignores or refuses modes, so the owner records the directory's ``st_dev``, ``st_ino``,
    ``st_mode`` and ``st_uid`` in `data-dir-access.json` (user-owned, 0600,
    atomic replace); query sessions accept that directory only while the
    record still matches it. A directory whose mode took gets any such
    record removed. Best-effort like the chmod: an OSError is reported and
    the owner continues (a missing record only makes queries refuse, and the
    next owner start retries)."""
    import json

    record = data_dir_access_record_path()
    try:
        st = os.stat(APP_DIR)
    except OSError:
        return
    if st.st_uid != os.geteuid():
        return
    if (st.st_mode & 0o077) == 0:
        _retire_data_dir_access_record()
        return
    payload = {name: getattr(st, name) for name in _DATA_DIR_ACCESS_FIELDS}
    try:
        with open(record, "rb") as fh:
            if json.loads(fh.read(4096)) == payload:
                return
    except (OSError, ValueError):
        pass
    tmp = record.with_name(f".{record.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                     | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            os.write(fd, json.dumps(payload, sort_keys=True).encode())
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        finally:
            os.close(fd)
        os.replace(tmp, record)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        eprint(f"[core] could not record data dir access ({exc}); "
               "continuing")


def data_dir_access_ok() -> bool:
    """The query half of AD20 (spec 5.4): whether a reader-created sidecar
    is acceptable in the data directory. Accepted when the directory is
    user-owned with no group or other bits, or user-owned with a user-owned
    `data-dir-access.json` whose ``st_dev``, ``st_ino`` and ``st_mode``
    equal the directory's now. The record is judged through its opened
    descriptor (``O_RDONLY | O_NOFOLLOW``, then ``fstat`` on that
    descriptor: a user-owned regular file), so a symlink or a file swapped
    in after a path check is never trusted. Effect-free: ``os.stat`` calls
    and one small read, no chmod and no write."""
    import json
    import stat as _stat

    try:
        st = os.stat(APP_DIR)
    except OSError:
        return False
    if not _stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        return False
    if (st.st_mode & 0o077) == 0:
        return True
    record = data_dir_access_record_path()
    try:
        # O_NONBLOCK: a FIFO planted at the path must not hang the check
        # (it has no effect on the regular file the check accepts).
        fd = os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                     | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return False
    try:
        rst = os.fstat(fd)
        if not _stat.S_ISREG(rst.st_mode) or rst.st_uid != os.geteuid():
            return False
        data = json.loads(os.read(fd, 4096))
    except (OSError, ValueError):
        return False
    finally:
        os.close(fd)
    if not isinstance(data, dict):
        return False
    return all(data.get(name) == getattr(st, name)
               for name in ("st_dev", "st_ino", "st_mode"))


# === stats.db maintenance-hold tracking (#386) ======================
#
# `flock` conflicts are per open-file-DESCRIPTION and apply WITHIN a process:
# holding LOCK_EX on one fd and then requesting LOCK_SH on a second fd of the
# same file blocks forever. That matters because `_cctally_store`'s #386 opener
# protocol takes `stats.db.maintenance.lock` SHARED around every live stats
# open, while `run_stats_ingest`'s legacy/fresh branch already holds it
# EXCLUSIVE when it calls `open_db()` (bin/_cctally_journal.py:2788). Without a
# re-entrancy signal that is an unconditional self-deadlock on first open of a
# pre-cutover install.
#
# A ContextVar, not a module global, and deliberately so: the suppressor must
# fire only for the execution context that actually owns the lock. A dashboard
# thread that does NOT own it and requests SHARED while another thread holds
# EXCLUSIVE is correctly made to WAIT — that is the protocol working, not a
# deadlock — and a process-global flag would wrongly wave it straight through
# into a family being replaced underneath it.
#
# Every acquisition of STATS_LOCK_MAINTENANCE_PATH in bin/ that is HELD ACROSS
# other work pairs with these (a site that takes the flock and releases it
# before returning does not, and must not — see `stats_open_guarded`):
#   bin/_cctally_journal.py  _acquire_maintenance_{shared,exclusive} / _release
#   bin/_cctally_store.py    _heal_flock_blocking, reached through
#                            _acquire_stats_maintenance_reentrant by the epoch
#                            resolver
#   bin/_cctally_store.py    detached corruption-heal worker maintenance acquire
#                            (the detector itself never acquires it; #530)
#   bin/_cctally_db.py       cmd_db_rebuild, _acquire_db_admin_writer_flocks
#                            (db skip / db unskip), _cmd_db_repair_exclusive,
#                            _vacuum_one_db
#   bin/_cctally_rederive.py _rederive_locks
#   bin/_cctally_store.py    stats_open_guarded's interrupted-rebuild-recovery
#                            branch, which upgrades to EXCLUSIVE and then calls
#                            rebuild_stats_index (#496 S3)
# Adding another acquisition site without noting it here reintroduces the hang.
#
# The opener (`_cctally_store.stats_open_guarded`) takes the lock SHARED around
# an ordinary open and releases it before handing the connection back, so that
# acquire deliberately does NOT note a hold — but it DOES consult
# `holds_stats_maintenance()` to skip the acquire entirely when this context
# already owns the exclusive side. Its interrupted-rebuild-recovery branch is
# the exception: that one upgrades to EXCLUSIVE and holds it across a rebuild,
# whose in-place publisher opens the destination through `stats_open_guarded`
# again, so it notes the hold like every other exclusive site.

_STATS_MAINTENANCE_HELD = contextvars.ContextVar(
    "cctally_stats_maintenance_held", default=0
)


def holds_stats_maintenance() -> bool:
    """True when THIS execution context already holds stats.db.maintenance.lock."""
    return _STATS_MAINTENANCE_HELD.get() > 0


# === #496 S5b §4.7 open-time quota-projection reconciliation (opt-in) ======
#
# A rebuild that published a valid index over a cache with an uncovered
# remainder durably marks its quota projection incomplete, and some later open
# has to resume that recovery or the gate never lifts. `open_db` is where that
# resumption lives, but it is NOT something every open may pay: `open_db` runs
# on `cctally statusline` and on every hook tick, and the resumption reads the
# journal from zero to the current high water — the 1.64 GB working set the S4
# measurements describe — before it can apply anything.
#
# So the trigger is armed per process rather than unconditional. A maintenance
# command that is already doing journal-scale work arms it; the interactive
# render paths never do, and pay only the one indexed flag SELECT that was
# already there. A process global rather than a ContextVar deliberately: this
# is a property of the COMMAND that is running, not of one thread inside it,
# and the dashboard arms it once for the whole server.
QUOTA_PROJECTION_RECONCILE_ENABLED = False

#: #1157 §3.3: a `_bulk-pass` child opens its stores with recovery disabled.
#: It holds each dependency's admission lock SHARED from before its identity
#: check until its connections are open, so an opener that upgraded to
#: EXCLUSIVE to resume a quarantine or reclaim a stale marker would wait on
#: its own process; and recovery is the owning dashboard thread's, through
#: its existing plan. A process global: it is a property of the whole child.
RECOVERY_DISABLED = False


class RecoveryPendingRefusal(RuntimeError):
    """A store needs recovery (a pending quarantine, a stale repair marker,
    an interrupted rebuild) that this process must not perform: a bulk
    child, which reports ``recovery_pending`` to its parent."""


def disable_recovery() -> None:
    """Disable store recovery for the rest of this process (bulk child)."""
    global RECOVERY_DISABLED
    RECOVERY_DISABLED = True


def refuse_recovery(store: str, what: str) -> None:
    """Raise `RecoveryPendingRefusal` when recovery is disabled here."""
    if RECOVERY_DISABLED:
        raise RecoveryPendingRefusal(f"{store}: {what} needs recovery")


def enable_quota_projection_reconciliation() -> None:
    """Arm the open-time quota-projection reconciliation for this process.

    A PROCESS global, deliberately, and not a ContextVar or a thread-local: the
    two armers are `cmd_cache_sync` and `cmd_dashboard`, and the dashboard has
    no dedicated maintenance thread to hang a thread-local on. So in the
    dashboard whichever thread reaches `open_db` first runs the attempt, and one
    attempt can stall that thread while it holds the maintenance flock. That is
    accepted rather than overlooked: the attempt takes every lock
    non-blocking and returns immediately when any is busy, the throttle bounds
    the repeat to one per interval, and the alternative — routing this through a
    worker the dashboard does not currently have — is a larger change than the
    contention it would avoid.
    """
    global QUOTA_PROJECTION_RECONCILE_ENABLED
    QUOTA_PROJECTION_RECONCILE_ENABLED = True


# === stats.db sanctioned-write scope (#386) =========================
#
# The state behind `_cctally_store.stats_write_scope` / `in_stats_write_scope`
# / `holds_ingest_lock`. It lives HERE, beside the maintenance tracker, rather
# than in `_cctally_store` for one concrete reason: `tests/conftest.py`'s
# `load_script()` drops every cached `_cctally_*` sibling from `sys.modules`
# (deliberately — see its docstring) but KEEPS `_cctally_core`. A ContextVar
# owned by `_cctally_store` would therefore be silently replaced by a fresh,
# empty one halfway through a test, so a scope entered before the reload would
# stop counting and an authorized write would be denied. `_cctally_core` is the
# kernel and is never reloaded, so the sanction survives.
#
# ContextVars, NOT module globals: the dashboard is threaded and a global would
# let one sanctioned thread authorize another (spec section 6.1).

_STATS_WRITE_SCOPE = contextvars.ContextVar(
    "cctally_stats_write_scope", default=0
)
_STATS_INGEST_LOCK_HELD = contextvars.ContextVar(
    "cctally_stats_ingest_held", default=0
)
_STATS_INTERRUPTED_RECOVERY_SUPPRESSED = contextvars.ContextVar(
    "cctally_stats_interrupted_recovery_suppressed", default=0
)
#: #1005: the active diagnostic maintenance-wait allowance, or None outside a
#: `_cctally_store.bounded_diagnostic_waits` scope. The value is a mutable
#: record shared by every nested scope: `remaining_s`, and Doctor's separate
#: `cache_gate_remaining_s` (#1219), which no stats wait reads. Both are
#: charged by `_cctally_store.diagnostic_flock`. Kept here for the same reason
#: as the two above: a store-owned ContextVar would be replaced by an empty one
#: when `load_script()` reloads the siblings, and a scope entered before the
#: reload would silently stop bounding.
_STATS_DIAGNOSTIC_WAIT_ALLOWANCE = contextvars.ContextVar(
    "cctally_stats_diagnostic_wait_allowance", default=None
)


def note_stats_maintenance_acquired() -> None:
    """Record that this context now holds stats.db.maintenance.lock."""
    _STATS_MAINTENANCE_HELD.set(_STATS_MAINTENANCE_HELD.get() + 1)


def note_stats_maintenance_released() -> None:
    """Record that this context released stats.db.maintenance.lock.

    Clamped at zero rather than asserting: an unbalanced release is a bug, but
    turning it into an exception inside a ``finally`` would mask the original
    failure that got us there.
    """
    _STATS_MAINTENANCE_HELD.set(max(0, _STATS_MAINTENANCE_HELD.get() - 1))


# === #500 §8.1 ordered-partial-release apply lock set =====================
#
# `_cctally_rederive.codex_attribution_apply_locks` takes the two cache writer
# flocks INSIDE the stats maintenance and ingest locks, and the repository
# lock-order law requires every cache write to be committed and unlocked before
# the stats transaction opens. The ordered partial release is what satisfies
# that law; this counter is what MAKES it a law rather than a convention, by
# letting `_run_stats_ingest_once(locks_held=True)` refuse while they are still
# held instead of quietly running the stats transaction underneath them.
#
# A ContextVar like the two above, but NOT for their reason, and the difference
# is worth stating because copying their rationale here inverts it. Those two
# are AUTHORIZATION counters: a global would let one sanctioned context
# authorize an unsanctioned one, so per-context isolation is what fails safe.
# This one is a REFUSAL guard, and for a refusal per-context isolation fails
# OPEN — a context that cannot see the hold does not refuse.
#
# What the ContextVar buys is therefore narrower and still worth having: the
# guard reports the state of the context that is about to open the stats
# transaction, so it can never be silenced by an unrelated dashboard thread that
# happens to hold the cache flocks for its own read, and it can never be left
# armed by one. It is a guard against the apply sequence's own steps running out
# of order, not a process-wide interlock.
#
# The cost of that choice: the guard is ADVISORY across a context boundary. A
# bare `os.fork()` inherits the value by copy and a thread spawned inside the
# `with` block starts from a copy of the spawning context, so neither child sees
# a later release, and a thread created BEFORE the acquisition never sees the
# hold at all. `codex_attribution_apply_locks` therefore forbids both inside its
# block; the flocks themselves remain the real mutual exclusion.

_ATTRIBUTION_APPLY_CACHE_FLOCKS_HELD = contextvars.ContextVar(
    "cctally_attribution_apply_cache_flocks_held", default=0
)


def holds_attribution_apply_cache_flocks() -> bool:
    """True while this context still holds the #500 apply set's cache flocks."""
    return _ATTRIBUTION_APPLY_CACHE_FLOCKS_HELD.get() > 0


def note_attribution_apply_cache_flocks_acquired() -> None:
    _ATTRIBUTION_APPLY_CACHE_FLOCKS_HELD.set(
        _ATTRIBUTION_APPLY_CACHE_FLOCKS_HELD.get() + 1)


def note_attribution_apply_cache_flocks_released() -> None:
    """Clamped at zero, for the reason the maintenance twin above states."""
    _ATTRIBUTION_APPLY_CACHE_FLOCKS_HELD.set(
        max(0, _ATTRIBUTION_APPLY_CACHE_FLOCKS_HELD.get() - 1))


# === #787 / #861 store authority (spec 5.1–5.5) ===========================
#
# Query, writer, startup and maintenance authority over stats.db, cache.db
# and conversations.db are separated by a capability check at every owner
# entry point (`require_capability`) and by a composed authorizer on every
# query connection (`_cctally_store_access`). The state lives HERE, in the
# kernel, for the reason the #386 sanction above states: `load_script()`
# reloads every sibling but never this module, so a scope entered before a
# reload keeps its authority.
#
# An authority is bound to the process id AND the thread ident that
# established it (spec 5.1, AD16, plan D1). A new thread or a forked child
# therefore sees no authority even where contexts are inherited
# (`Thread(context=…)`, free-threaded builds, a fork without exec), and an
# at-fork handler additionally clears all three ContextVars in the child.

CAPABILITIES = frozenset({
    "READ", "METADATA", "INGEST_CURRENT", "WRITE", "STARTUP",
    "MAINTENANCE", "LAUNCH",
})

#: The 5.1 table. `writer`, `startup` and `maintenance` stay defined as
#: narrowing scopes, but nothing narrows to them in this work: a full
#: opener's branches need several capabilities at once.
AUTHORITY_CAPABILITIES = {
    "query": frozenset({"READ"}),
    "diagnostic": frozenset({"READ", "METADATA"}),
    "request_writer": frozenset({"READ", "INGEST_CURRENT"}),
    "writer": frozenset({"READ", "INGEST_CURRENT", "WRITE"}),
    "startup": frozenset({"READ", "STARTUP"}),
    "maintenance": frozenset({"READ", "MAINTENANCE", "LAUNCH"}),
    "process": CAPABILITIES,
}

#: AD7 / O5: a user command's owner-side cache/conversations maintenance
#: admission is bounded per open by this many seconds. The dispatcher's
#: classification and the guarded openers' use of it land in part 2.
_CLI_OWNER_MAINTENANCE_WAIT_S = 5.0

#: Unspecified authority (`None`) was permitted through landing parts 1–2 and
#: raises from landing part 3 (spec 5.1, AD5): a thread or process that has
#: established no authority can reach no owner entry and open no query
#: session. Read at call time.
UNSPECIFIED_AUTHORITY_RAISES = True

#: Plan D2: guard-event observers. Empty in production; the Task C recorder
#: and tests append. Each is called before the decision; an observer's own
#: exception is swallowed (and reported once) so it never changes it.
CAPABILITY_OBSERVERS: list = []

#: Admission budgets per policy, in seconds (spec 5.3). Diagnostic uses an
#: active `bounded_diagnostic_waits` allowance when one is open, else #1005's
#: 0.5 s Doctor allowance.
_QUERY_ADMISSION_BUDGET_S = {
    "interactive": 0.5,
    "command": 5.0,
    "diagnostic": 0.5,
}

STORE_REASONS = (
    "absent", "maintenance", "schema_behind", "schema_ahead",
    "recovery_pending", "corrupt", "busy", "unavailable",
)

#: The refusal reasons today's full opener resolved inline (spec 5.11): an
#: absent store, a schema behind or ahead or a pending recovery. They are the owner's: a query caller tells it (`notify_owner`), a
#: publisher keeps its last coherent frame and a detail route answers the
#: retryable 503. Every other reason is one a facade raised before the query
#: layer (`_cctally_cache._QUERY_READER_FALLBACK_REASONS`), which keeps its
#: exception path; the two sets partition `STORE_REASONS`.
OWNER_RESOLVED_REASONS = frozenset({
    "absent", "schema_behind", "schema_ahead", "recovery_pending",
})

READINESS_OBLIGATIONS = frozenset({
    "quota_projection_incomplete", "content_revision_missing",
    "legacy_migration_pending", "migration_error_sentinel",
    "codex_maintenance_debt",
})


@dataclass(frozen=True)
class Authority:
    kind: str
    capabilities: frozenset
    policy: "str | None"
    pid: int
    thread_ident: int
    owner_wait_s: "float | None" = None   # AD7: None = unbounded


@dataclass(frozen=True)
class CapabilityEvent:
    entry: str
    capability: str
    authority: "str | None"
    permitted: bool


class StoreUnavailable(sqlite3.DatabaseError):
    """A typed refusal of a store (spec 5.5).

    A `sqlite3.DatabaseError`, so every existing handler and the CLI's
    uncaught-DatabaseError exit keep catching it. The class-level defaults
    let subclasses (the conversations reader family) keep their one-argument
    constructors.
    """

    store: str = "unknown"
    reason: str = "unavailable"
    #: #1199: a read-only stats.db handle met a hot journal, which only an
    #: owner's read-write open rolls back.
    rollback_required: bool = False

    def __init__(self, message: str = "", *, store: "str | None" = None,
                 reason: "str | None" = None):
        super().__init__(message)
        if store is not None:
            self.store = store
        if reason is not None:
            self.reason = reason


def store_refusal_text(exc: BaseException) -> str:
    """How a human-readable surface names a store refusal (#787 / #861
    Q-W1): a refusal the query layer minted renders only the existing
    sentence ``<store>.db could not be read``. Corruption keeps its text
    (SQLite's own), maintenance keeps its existing sentence, and a refusal
    that carries SQLite's own text (``sqlite_text``) keeps it. Every other
    exception renders as before (``str(exc)``). The specific reason and
    detail go to the debug log here, and to ``--json`` through
    `store_refusal_record`."""
    if (isinstance(exc, StoreUnavailable)
            and getattr(exc, "query_refusal", False)
            and exc.reason not in ("corrupt", "maintenance")
            and not getattr(exc, "sqlite_text", False)):
        try:
            import _lib_log
            if _lib_log.debug_enabled():
                _lib_log.get_logger("store").debug(
                    "%s.db refused (%s): %s", exc.store, exc.reason, exc)
        except Exception:  # noqa: BLE001 — logging never changes the text
            pass
        return f"{exc.store}.db could not be read"
    return str(exc)


def store_refusal_record(exc: BaseException) -> "dict | None":
    """The additive ``--json`` record of a query-layer refusal (Q-W1):
    ``{"store", "reason", "detail"}``, or None for any other exception."""
    if (isinstance(exc, StoreUnavailable)
            and getattr(exc, "query_refusal", False)):
        return {"store": exc.store, "reason": exc.reason, "detail": str(exc)}
    return None


def without_tracebacks(exc):
    """``exc``, fit to be kept after its ``except`` block ends (#1104).

    A traceback holds every frame up to the thread's root, and one of those
    frames usually holds the kept error, so the error and all those frames
    keep each other alive. The dashboard keeps such a cycle once a full
    collection has met it. The errors ``exc`` was raised from hold their own
    tracebacks, so they lose them too. An error raised again gets a new one:
    raise a copy of a kept error, not the error itself."""
    links, seen = [exc], set()
    while links:
        link = links.pop()
        if link is not None and id(link) not in seen:
            seen.add(id(link))
            link.__traceback__ = None
            links += (link.__cause__, link.__context__)
    return exc


class QueryAuthorityViolation(BaseException):
    """An owner operation reached without the capability it needs (AD4).

    A BaseException, like `StatsEpochRebuildDeferred`, so an `except
    Exception` around a facade can never turn it into an empty success.
    """

    def __init__(self, entry: str, capability: str,
                 authority: "str | None"):
        super().__init__(
            f"{entry} requires {capability}; current authority is "
            f"{authority or 'unspecified'}")
        self.entry = entry
        self.capability = capability
        self.authority = authority


class StatsReadInterrupted(BaseException):
    """A snapshot build's stats.db read was refused (#1199): the build ends.

    ``refusal`` is the typed `StoreUnavailable`. A BaseException, like
    `QueryAuthorityViolation`, because build readers catch `sqlite3.Error`
    and answer as if a table were absent: a refusal they swallowed would
    publish a frame that mixes fresh panels with emptied ones. Raised only
    inside `_cctally_store_access.stats_beside_writer` with an allowance."""

    def __init__(self, refusal: "StoreUnavailable"):
        super().__init__(str(refusal))
        self.refusal = refusal


@dataclass(frozen=True)
class Readiness:
    store: str
    readable: bool
    reason: "str | None"          # a STORE_REASONS value when not readable
    obligations: frozenset        # owner work outstanding on a readable store


class ViolationLatch:
    """One operation's record of capability refusals and authorizer denials.

    A nested boundary forwards every record to its enclosing latch, so a
    publication around a nested unit (an HTTP response around a snapshot
    build) still refuses.
    """

    __slots__ = ("name", "_events", "_parent", "_lock")

    def __init__(self, name: str, parent: "ViolationLatch | None" = None):
        import threading as _threading
        self.name = name
        self._events: list = []
        self._parent = parent
        self._lock = _threading.Lock()

    @property
    def violated(self) -> bool:
        return bool(self._events)

    @property
    def events(self) -> tuple:
        with self._lock:
            return tuple(self._events)

    def record(self, event: CapabilityEvent) -> None:
        with self._lock:
            self._events.append(event)
        if self._parent is not None:
            self._parent.record(event)


_STORE_AUTHORITY = contextvars.ContextVar("cctally_store_authority",
                                          default=None)
_STORE_DEADLINE = contextvars.ContextVar("cctally_store_deadline",
                                         default=None)
_VIOLATION_LATCH = contextvars.ContextVar("cctally_violation_latch",
                                          default=None)
#: The current read unit's admission budget (5.3, AD29), an
#: `AdmissionBudget` owned by the thread and process that created it.
_ADMISSION_BUDGET = contextvars.ContextVar("cctally_admission_budget",
                                           default=None)
#: The admission running in this context (AD29), an `_ActiveAdmission`: a
#: nested admission on its owning thread uses its absolute deadline and
#: debits nothing.
_ADMISSION_ACTIVE = contextvars.ContextVar("cctally_admission_active",
                                           default=None)


_REQUEST_INGEST = contextvars.ContextVar("cctally_request_ingest",
                                         default=None)


#: Scope exits whose token was made in another context (F5), newest last:
#: the variable's name. Bounded; read by tests and diagnostics.
CROSS_CONTEXT_RESETS: list = []
_CROSS_CONTEXT_RESETS_MAX = 64


def _reset_scope_var(var: "contextvars.ContextVar", token) -> None:
    """Restore `var` on a scope's exit. A token made in another context (a
    scope entered inside a copied context, or on another thread, and exited
    here) cannot be reset in this one; writing None would clear a value this
    scope never set (another scope's authority, latch, deadline or request
    scope). The current value is left as it is and the event is recorded."""
    try:
        var.reset(token)
    except ValueError:
        if len(CROSS_CONTEXT_RESETS) >= _CROSS_CONTEXT_RESETS_MAX:
            del CROSS_CONTEXT_RESETS[0]
        CROSS_CONTEXT_RESETS.append(var.name)
        try:
            import _lib_log
            if _lib_log.debug_enabled():
                _lib_log.get_logger("store").debug(
                    "%s: scope exited outside the context it was entered "
                    "in; value left unchanged", var.name)
        except Exception:  # noqa: BLE001 — recording never changes the exit
            pass


def _clear_store_context() -> None:
    """At-fork child handler (AD16, AD29): a forked child starts with no
    authority, no deadline, no admission budget, no latch and no
    request-ingest scope."""
    _STORE_AUTHORITY.set(None)
    _STORE_DEADLINE.set(None)
    _ADMISSION_BUDGET.set(None)
    _ADMISSION_ACTIVE.set(None)
    _VIOLATION_LATCH.set(None)
    _REQUEST_INGEST.set(None)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_clear_store_context)


def current_authority() -> "Authority | None":
    """The authority this thread of this process established, or None (D1)."""
    import threading as _threading
    a = _STORE_AUTHORITY.get()
    if a is None:
        return None
    if a.pid != os.getpid() or a.thread_ident != _threading.get_ident():
        return None
    return a


def _record_violation(event: CapabilityEvent) -> None:
    latch = _VIOLATION_LATCH.get()
    if latch is not None:
        latch.record(event)


def record_authorizer_denial(session_tag: str, action: str) -> None:
    """Record a query-authorizer denial in the operation's latch (5.2).

    Called from inside the SQLite authorizer callback, before SQLite turns the
    denial into `sqlite3.DatabaseError: not authorized`.
    """
    a = current_authority()
    _record_violation(CapabilityEvent(
        entry=session_tag, capability="WRITE",
        authority=a.kind if a is not None else None, permitted=False))


_OBSERVER_FAILURE_REPORTED = False


def _notify_capability_observers(event: CapabilityEvent) -> None:
    global _OBSERVER_FAILURE_REPORTED
    for observer in list(CAPABILITY_OBSERVERS):
        try:
            observer(event)
        except Exception as exc:
            if not _OBSERVER_FAILURE_REPORTED:
                _OBSERVER_FAILURE_REPORTED = True
                try:
                    print(f"cctally: capability observer failed: {exc}",
                          file=sys.stderr)
                except Exception:
                    pass


def require_capability(capability: str, *, entry: str) -> None:
    """Refuse `entry` before any side effect unless the current authority
    holds `capability` (spec 5.1, 5.2).

    Called in the entry point's own frame. With no authority established it
    permits while `UNSPECIFIED_AUTHORITY_RAISES` is False (landing parts 1–2).
    A refusal is recorded in the operation's violation latch before raising.
    """
    if capability not in CAPABILITIES:
        raise ValueError(f"unknown store capability {capability!r}")
    a = current_authority()
    if a is None:
        permitted = not UNSPECIFIED_AUTHORITY_RAISES
    else:
        permitted = capability in a.capabilities
    event = CapabilityEvent(entry=entry, capability=capability,
                            authority=a.kind if a is not None else None,
                            permitted=permitted)
    _notify_capability_observers(event)
    if not permitted:
        _record_violation(event)
        raise QueryAuthorityViolation(entry, capability, event.authority)


def has_capability(capability: str) -> bool:
    """Effect-free predicate twin of `require_capability`: no observer call,
    no latch record. For branch classification before a guarded branch."""
    a = current_authority()
    if a is None:
        return not UNSPECIFIED_AUTHORITY_RAISES
    return capability in a.capabilities


def _tighter_wait(outer: "float | None", inner: "float | None"):
    if outer is None:
        return inner
    if inner is None:
        return outer
    return min(outer, inner)


class _AuthorityScope:
    """Context manager behind `establish_authority` / `authority_scope`."""

    def __init__(self, kind, policy, owner_wait_s, establish):
        if kind not in AUTHORITY_CAPABILITIES:
            raise ValueError(f"unknown store authority {kind!r}")
        self._kind = kind
        self._policy = policy
        self._owner_wait_s = owner_wait_s
        self._establish = establish
        self._token = None

    def __enter__(self) -> Authority:
        import threading as _threading
        caps = AUTHORITY_CAPABILITIES[self._kind]
        cur = current_authority()
        wait = self._owner_wait_s
        if cur is not None:
            base = cur.capabilities
            wait = _tighter_wait(cur.owner_wait_s, self._owner_wait_s)
        elif self._establish or not UNSPECIFIED_AUTHORITY_RAISES:
            base = CAPABILITIES
        else:
            base = frozenset()
        if not caps <= base:
            missing = sorted(caps - base)[0]
            event = CapabilityEvent(
                entry=f"authority_scope({self._kind})", capability=missing,
                authority=cur.kind if cur is not None else None,
                permitted=False)
            _record_violation(event)
            raise QueryAuthorityViolation(event.entry, missing,
                                          event.authority)
        authority = Authority(
            kind=self._kind, capabilities=caps, policy=self._policy,
            pid=os.getpid(), thread_ident=_threading.get_ident(),
            owner_wait_s=wait)
        self._token = _STORE_AUTHORITY.set(authority)
        return authority

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _reset_scope_var(_STORE_AUTHORITY, self._token)
            self._token = None
        return False


def establish_authority(kind: str, *, policy: "str | None" = None,
                        owner_wait_s: "float | None" = None):
    """Establish `kind` at a thread or process entry (spec 5.1).

    On a thread that already holds an authority it behaves exactly as
    `authority_scope` (narrowing only)."""
    return _AuthorityScope(kind, policy, owner_wait_s, establish=True)


def establish_script_owner() -> None:
    """A maintainer script (a fixture builder, a bench, a measurement tool)
    that path-loads ``bin/cctally`` and calls its functions in-process is a
    process owner, exactly like the CLI main thread (spec 5.1): establish
    ``process`` on the calling thread for the rest of its life. A thread that
    already holds an authority (a test under the D5 fixture) is left as it
    is."""
    if current_authority() is None:
        establish_authority("process").__enter__()


def authority_handoff() -> "tuple[str, str | None, float | None] | None":
    """The current authority as a picklable ``(kind, policy, owner_wait_s)``
    for a thread or child process that works on this one's behalf (spec 5.1
    "New threads and forked children start empty"), or ``None``."""
    a = current_authority()
    return None if a is None else (a.kind, a.policy, a.owner_wait_s)


def establish_handoff(handoff):
    """Establish, at a helper thread's or child process's entry, the
    authority `authority_handoff()` captured on the thread it works for:
    the same kind, never a wider one. ``None`` establishes nothing, so the
    helper stays unspecified exactly like its originator."""
    if handoff is None:
        return contextlib.nullcontext()
    kind, policy, owner_wait_s = handoff
    return establish_authority(kind, policy=policy, owner_wait_s=owner_wait_s)


def authority_scope(kind: str, *, policy: "str | None" = None,
                    owner_wait_s: "float | None" = None):
    """Narrow to `kind` and restore the enclosing authority on exit.

    A widening raises `QueryAuthorityViolation`. `owner_wait_s` may tighten
    the AD7 bound (None is unbounded), never loosen it."""
    return _AuthorityScope(kind, policy, owner_wait_s, establish=False)


class _OperationBoundary:
    def __init__(self, name: str):
        self._name = name
        self._token = None

    def __enter__(self) -> ViolationLatch:
        latch = ViolationLatch(self._name, parent=_VIOLATION_LATCH.get())
        self._token = _VIOLATION_LATCH.set(latch)
        return latch

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _reset_scope_var(_VIOLATION_LATCH, self._token)
            self._token = None
        return False


def operation_boundary(name: str):
    """Bind a fresh `ViolationLatch` for one operation (an HTTP request, a
    snapshot build, a CLI phase, a live-tail cycle, a worker unit)."""
    return _OperationBoundary(name)


def check_publishable() -> None:
    """Refuse publication when the current operation recorded a violation.

    Called by the HTTP response writer, snapshot publication, share rendering
    and the CLI dispatcher before exit 0 (spec 5.2)."""
    latch = _VIOLATION_LATCH.get()
    if latch is None or not latch.violated:
        return
    first = latch.events[0]
    raise QueryAuthorityViolation(
        f"publication after {first.entry}", first.capability,
        first.authority)


def _policy_admission_s(policy: str) -> float:
    """A policy's whole admission allowance (5.3): the table's value, or for
    diagnostic an open `bounded_diagnostic_waits` allowance's remainder."""
    if policy not in _QUERY_ADMISSION_BUDGET_S:
        raise ValueError(f"unknown admission policy {policy!r}")
    if policy == "diagnostic":
        allowance = _STATS_DIAGNOSTIC_WAIT_ALLOWANCE.get()
        if allowance is not None:
            return max(0.0, float(allowance.remaining_s))
    return _QUERY_ADMISSION_BUDGET_S[policy]


class _OperationDeadline:
    """An absolute caller deadline (5.3: a tighter caller deadline wins)."""

    def __init__(self, policy: str):
        if policy not in _QUERY_ADMISSION_BUDGET_S:
            raise ValueError(f"unknown admission policy {policy!r}")
        self._policy = policy
        self._token = None

    def __enter__(self) -> float:
        import time as _time
        mine = _time.monotonic() + _policy_admission_s(self._policy)
        cur = _STORE_DEADLINE.get()
        if cur is not None and cur <= mine:
            return cur              # nested: never extended
        self._token = _STORE_DEADLINE.set(mine)
        return mine                 # outermost, or a tighter caller deadline

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _reset_scope_var(_STORE_DEADLINE, self._token)
            self._token = None
        return False


def operation_deadline(policy: str):
    """An absolute `time.monotonic()` caller deadline over admission (5.3).

    The outermost entry starts it; a nested entry reuses it and never extends
    it, and a tighter nested budget wins. Every admission inside it fixes its
    own deadline no later than this one (AD29)."""
    return _OperationDeadline(policy)


def _owned_here(owner, pid) -> bool:
    import threading as _threading
    return pid == os.getpid() and owner is _threading.current_thread()


class AdmissionBudget:
    """One read unit's admission budget (5.3, AD29): the seconds its
    admissions may still spend. Only admission debits it; statements and the
    caller's computation never do. It belongs to the thread (and process)
    that created it: another thread, a context copied onto one, or a forked
    child that finds it treats it as absent and starts its own."""

    __slots__ = ("policy", "total_s", "_spent_s", "_owner", "_pid")

    def __init__(self, policy: str, total_s: float):
        import threading as _threading
        self.policy = policy
        self.total_s = float(total_s)
        self._spent_s = 0.0
        self._owner = _threading.current_thread()
        self._pid = os.getpid()

    def owned(self) -> bool:
        return _owned_here(self._owner, self._pid)

    @property
    def spent_s(self) -> float:
        return self._spent_s

    @property
    def remaining_s(self) -> float:
        return max(0.0, self.total_s - self._spent_s)

    def debit(self, seconds: float) -> None:
        self._spent_s += max(0.0, float(seconds))


def _owned_budget() -> "AdmissionBudget | None":
    cur = _ADMISSION_BUDGET.get()
    if isinstance(cur, AdmissionBudget) and cur.owned():
        return cur
    return None


class _OperationBudget:
    def __init__(self, policy: str):
        if policy not in _QUERY_ADMISSION_BUDGET_S:
            raise ValueError(f"unknown admission policy {policy!r}")
        self._policy = policy
        self._token = None

    def __enter__(self) -> AdmissionBudget:
        cur = _owned_budget()
        if cur is not None:
            return cur              # inside a read unit: drawn on, not reset
        budget = AdmissionBudget(self._policy,
                                 _policy_admission_s(self._policy))
        self._token = _ADMISSION_BUDGET.set(budget)
        return budget

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _reset_scope_var(_ADMISSION_BUDGET, self._token)
            self._token = None
        return False


def operation_budget(policy: str):
    """The read unit's admission budget (5.3, AD29). The outermost query
    session entered with no budget of its own thread creates one (500 ms
    interactive, 5 s command, #1005's allowance for diagnostic) and disposes
    of it at its exit; a session or per-statement reader opened inside the
    unit draws on it and never resets or extends it. Sequential units each
    create their own."""
    return _OperationBudget(policy)


def admission_budget() -> "AdmissionBudget | None":
    """This thread's current read-unit admission budget, or None."""
    return _owned_budget()


class _ActiveAdmission:
    __slots__ = ("deadline", "_owner", "_pid")

    def __init__(self, deadline: float):
        import threading as _threading
        self.deadline = deadline
        self._owner = _threading.current_thread()
        self._pid = os.getpid()

    def owned(self) -> bool:
        return _owned_here(self._owner, self._pid)


class _AdmissionScope:
    def __init__(self, policy: str):
        if policy not in _QUERY_ADMISSION_BUDGET_S:
            raise ValueError(f"unknown admission policy {policy!r}")
        self._policy = policy
        self._nested = False
        self._started = None
        self._budget = None
        self._active_token = None

    def __enter__(self) -> float:
        import time as _time
        active = _ADMISSION_ACTIVE.get()
        if isinstance(active, _ActiveAdmission) and active.owned():
            # Inside another admission of this thread (a session opened
            # while one admits): its absolute deadline, and no debit.
            self._nested = True
            return active.deadline
        now = _time.monotonic()
        budget = _owned_budget()
        allowance = _policy_admission_s(self._policy)
        if budget is not None:
            allowance = min(allowance, budget.remaining_s)
        deadline = now + allowance
        caller = _STORE_DEADLINE.get()
        if caller is not None and caller < deadline:
            deadline = caller       # a tighter caller deadline wins
        self._budget = budget
        self._started = now
        self._active_token = _ADMISSION_ACTIVE.set(_ActiveAdmission(deadline))
        return deadline

    def __exit__(self, *exc) -> bool:
        import time as _time
        if self._nested:
            return False
        try:
            if self._budget is not None and self._started is not None:
                self._budget.debit(_time.monotonic() - self._started)
        finally:
            if self._active_token is not None:
                _reset_scope_var(_ADMISSION_ACTIVE, self._active_token)
                self._active_token = None
        return False


def admission_scope(policy: str):
    """One admission (5.3, AD29). Its effective absolute deadline is fixed at
    entry as the earlier of now plus the read unit's remaining budget and
    any tighter caller deadline (`operation_deadline`), and every lock
    attempt, retry sleep, connect, readiness read, AD19 probe and AD23
    journal wait inside it reads that deadline. Its elapsed time is debited
    once, at exit, to the budget captured at entry, whether it succeeded or
    failed. An admission nested inside another on the same thread uses the
    enclosing deadline and debits nothing."""
    return _AdmissionScope(policy)


def admission_deadline() -> "float | None":
    """The absolute `time.monotonic()` deadline every wait reads (5.3, AD29):
    the effective deadline of the admission this thread is running, or
    outside one an absolute caller deadline (`operation_deadline`), or None.
    A caller deadline entered inside a running admission tightens it, never
    loosens it: the earlier of the two is returned. A foreign admission (one
    a copied context carried from another thread or a parent process) is no
    admission here."""
    caller = _STORE_DEADLINE.get()
    active = _ADMISSION_ACTIVE.get()
    if isinstance(active, _ActiveAdmission) and active.owned():
        if caller is not None and caller < active.deadline:
            return caller
        return active.deadline
    return caller


def remaining_deadline() -> "float | None":
    """Seconds left on `admission_deadline()`, or None when there is none."""
    import time as _time
    d = admission_deadline()
    if d is None:
        return None
    return max(0.0, d - _time.monotonic())


#: #862 I8h: the last ``ok`` verdict per probed path, with the main file's
#: identity when it was read. See ``_immutable_header_probe``.
_HEADER_PROBE_MEMO: "dict[str, tuple[tuple, tuple[str, int | None]]]" = {}


def _main_file_identity(p: pathlib.Path) -> "tuple | None":
    try:
        st = os.stat(p)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _immutable_header_probe(path) -> "tuple[str, int | None]":
    """``("absent" | "invalid" | "ok", user_version)`` of a store's main file.

    Read through an ``immutable=1`` SQLite connection, never a raw descriptor:
    the unix VFS defers closing its descriptor while another connection of
    this process holds a lock on the same inode, so the probe releases no
    POSIX lock, and an immutable open creates no sidecar.

    #862 I8h: the verdict is a function of the main file's bytes alone (an
    immutable open reads no WAL), so an ``ok`` verdict is reused while the
    file's identity (device, inode, size, modification and change times) is
    the one stat'ed before AND after the read that produced it. Every write to
    the main file (a checkpoint, a migration, a truncate) moves its times, and
    a replacement moves its inode, so a changed file is always read again.
    ``invalid`` is never reused. On a full-size cache.db the read parses the
    whole schema, about 18 ms of every idle dashboard tick."""
    p = pathlib.Path(path)
    try:
        if not p.exists():
            return ("absent", None)
    except OSError:
        return ("invalid", None)
    key = str(p)
    identity = _main_file_identity(p)
    if identity is not None:
        memo = _HEADER_PROBE_MEMO.get(key)
        if memo is not None and memo[0] == identity:
            return memo[1]
    verdict = _immutable_header_probe_read(p)
    if verdict[0] == "ok" and identity is not None \
            and _main_file_identity(p) == identity:
        _HEADER_PROBE_MEMO[key] = (identity, verdict)
    else:
        _HEADER_PROBE_MEMO.pop(key, None)
    return verdict


def _immutable_header_probe_read(p: pathlib.Path) -> "tuple[str, int | None]":
    try:
        probe = sqlite3.connect(p.resolve().as_uri() + "?mode=ro&immutable=1",
                                uri=True)
    except sqlite3.Error:
        return ("invalid", None)
    try:
        version = int(probe.execute("PRAGMA user_version").fetchone()[0])
        probe.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return ("ok", version)
    except (sqlite3.Error, TypeError, ValueError):
        return ("invalid", None)
    finally:
        probe.close()


def full_open_branch_capability(store: str, path, *, head: int,
                                recovery_paths=()) -> "str | None":
    # ``recovery_paths`` may be a zero-argument callable, evaluated only when
    # an authority is established, so the unauthorized hot path lists nothing.
    """The capability a full opener's branch will need, decided effect-free
    BEFORE the opener's first file effect (spec 5.1, Task 1).

    Returns None when no authority is established and unspecified authority
    is permitted, so landing parts 1–2 pay no probe and behave byte for byte
    as before. Otherwise: an absent store or one behind/ahead of head is a
    STARTUP branch, a repair/recovery artifact or an unreadable header a
    MAINTENANCE branch, a post-legacy non-current stats epoch the LAUNCH
    (epoch deferral) branch, and a current store the WRITE steady state. The
    opener re-checks in-branch, so a race only ever narrows to a refusal."""
    if current_authority() is None and not UNSPECIFIED_AUTHORITY_RAISES:
        return None
    if callable(recovery_paths):
        recovery_paths = recovery_paths()
    for candidate in recovery_paths:
        try:
            if pathlib.Path(candidate).exists():
                return "MAINTENANCE"
        except OSError:
            return "MAINTENANCE"
    state, version = _immutable_header_probe(path)
    if state == "absent":
        return "STARTUP"
    if state == "invalid":
        return "MAINTENANCE"
    if store == "stats":
        if version == STATS_INDEX_EPOCH:
            return "WRITE"
        if version > LEGACY_STATS_HEAD:
            return "LAUNCH"
        return "STARTUP"
    return "WRITE" if version == head else "STARTUP"


class RequestIngestState:
    """One request entry's scope (spec 5.9): the full sync it delegates to
    checks INGEST_CURRENT instead of WRITE, and every owner duty that sync
    would otherwise perform (a worker request, a retention prune after a
    from-zero replay, the quota-index rebuild request) is recorded here as a
    pending reason for the owner instead."""

    __slots__ = ("entry", "pending")

    def __init__(self, entry: str):
        self.entry = entry
        self.pending: set = set()


class _RequestIngestScope:
    def __init__(self, entry: str):
        self._entry = entry
        self._token = None

    def __enter__(self) -> RequestIngestState:
        state = RequestIngestState(self._entry)
        self._token = _REQUEST_INGEST.set(state)
        return state

    def __exit__(self, *exc) -> bool:
        if self._token is not None:
            _reset_scope_var(_REQUEST_INGEST, self._token)
            self._token = None
        return False


def request_ingest_scope(entry: str):
    """Entered only by a request entry point after its own INGEST_CURRENT
    check; `entry` names the full sync it delegates to."""
    return _RequestIngestScope(entry)


def current_request_ingest(entry: str) -> "RequestIngestState | None":
    """The active request scope delegating to `entry`, or None."""
    state = _REQUEST_INGEST.get()
    if state is None or state.entry != entry:
        return None
    return state


def sync_capability(entry: str) -> str:
    """WRITE for a full sync; INGEST_CURRENT when `entry` runs as the
    restricted body of a request entry point (spec 5.9)."""
    return "INGEST_CURRENT" if current_request_ingest(entry) else "WRITE"


# Owner attention (plan D3, spec 5.5 Notification). In-memory only: the
# dashboard registers its wake callbacks; CLI, TUI and hooks register none,
# so `notify_owner` is a no-op there (their own startup/refresh drains).
_OWNER_ATTENTION_CALLBACKS: list = []
_OWNER_ATTENTION_LAST: dict = {}
_OWNER_ATTENTION_COALESCE_S = 0.25


def register_owner_attention(cb) -> "Any":
    """Register `cb(store, readiness)`; returns an unregister function."""
    _OWNER_ATTENTION_CALLBACKS.append(cb)

    def unregister() -> None:
        try:
            _OWNER_ATTENTION_CALLBACKS.remove(cb)
        except ValueError:
            pass
    return unregister


#: AD28 (#787 / #861 spec rev 25): the Doctor-only owner obligation. Not a
#: store obligation (no store's readiness ever carries it): the envelope's
#: backstop reports it under this pseudo-store when it meets a snapshot with
#: no Doctor block outside an owner, and the dashboard's owners recompute
#: the block (the next build; under `--no-sync`, the obligation thread).
DOCTOR_OWNER_STORE = "doctor"
DOCTOR_OWNER_OBLIGATION = "doctor_payload_pending"


def notify_owner(store: str, readiness: Readiness) -> None:
    """Bounded, coalesced, in-memory owner notification (spec 5.5).

    Never raises into the caller: a query that reports a not-readable state
    must not fail because a callback did. Identical notifications inside the
    coalescing window are dropped; every callback is idempotent anyway."""
    import time as _time
    if not _OWNER_ATTENTION_CALLBACKS:
        return
    key = (store, readiness.readable, readiness.reason,
           readiness.obligations)
    now = _time.monotonic()
    last = _OWNER_ATTENTION_LAST.get(key)
    if last is not None and now - last < _OWNER_ATTENTION_COALESCE_S:
        return
    _OWNER_ATTENTION_LAST[key] = now
    for cb in list(_OWNER_ATTENTION_CALLBACKS):
        try:
            cb(store, readiness)
        except Exception as exc:
            try:
                print(f"cctally: owner attention callback failed: {exc}",
                      file=sys.stderr)
            except Exception:
                pass


# === Alerts validation cluster ======================================


class _AlertsConfigError(ValueError):
    """Raised by _get_alerts_config on invalid alerts block.

    ``field`` carries the offending dotted config path (e.g.
    ``"alerts.notifier"``) so ``POST /api/settings`` can answer
    ``{error, field}`` on every rejection. It is set explicitly at each
    raise site and never inferred from the message text, because inferring
    it would let a reworded message silently move a machine-readable
    pointer. Keyword-only with a ``None`` default, so every existing CLI
    caller keeps working unchanged.
    """

    def __init__(self, message: str, *, field: "str | None" = None) -> None:
        super().__init__(message)
        self.field = field


_ALERTS_CONFIG_VALID_KEYS = {
    "enabled",
    "weekly_thresholds",
    "five_hour_thresholds",
    "projected_enabled",
    # #661 S2 §6.2. The metering-rate-change family's PUSH toggle, and only
    # its push toggle: events are recorded from the first upgrade whatever
    # this says, so every pull surface shows the state with no configuration.
    # It defaults OFF like every other alert toggle, so an upgrade never
    # produces a surprise notification.
    "rate_change_enabled",
    "notifier",
    "command_template",
}

# Dispatch backends (Phase B). "auto" picks a platform default; "command"
# routes through alerts.command_template (which it then requires).
_ALERTS_VALID_NOTIFIERS = ("auto", "osascript", "notify-send", "command", "none")


def _validate_threshold_list(name: str, value: object) -> "list[int]":
    """Validate one of the alerts threshold lists.

    Rules: non-empty list of plain ints (NOT bools — `bool` is an `int`
    subclass), each in [1, 100], strictly increasing (no duplicates).
    Error messages mention `alerts.<name>` so users can locate the
    offending key in their config.json.
    """
    field = f"alerts.{name}"
    if not isinstance(value, list):
        raise _AlertsConfigError(
            f"alerts.{name} must be a list of integers", field=field
        )
    if len(value) == 0:
        raise _AlertsConfigError(
            f"alerts.{name} must not be empty (disable alerts via alerts.enabled=false)",
            field=field,
        )
    out: "list[int]" = []
    prev = -1
    seen: "set[int]" = set()
    for item in value:
        if not isinstance(item, int) or isinstance(item, bool):
            raise _AlertsConfigError(
                f"alerts.{name} items must be integers, got {type(item).__name__}: {item!r}",
                field=field,
            )
        if item < 1 or item > 100:
            raise _AlertsConfigError(
                f"alerts.{name} items must be in [1, 100], got {item}",
                field=field,
            )
        if item in seen:
            raise _AlertsConfigError(
                f"alerts.{name} contains duplicate value {item}",
                field=field,
            )
        if item <= prev:
            raise _AlertsConfigError(
                f"alerts.{name} must be strictly increasing, got {prev} then {item}",
                field=field,
            )
        seen.add(item)
        prev = item
        out.append(item)
    return out


def _get_alerts_config(cfg: "dict | None") -> dict:
    """Return the validated alerts block. Raises _AlertsConfigError on failure.

    Defaults applied at read time so future default-tuning takes effect
    for users who never customized. Unknown sub-keys under `alerts.*`
    emit a one-line warn-and-ignore (mirrors the `display.tz` posture
    for forward compatibility).
    """
    block = (cfg or {}).get("alerts", {}) or {}
    if not isinstance(block, dict):
        raise _AlertsConfigError("alerts must be an object", field="alerts")
    # warn-and-ignore unknown keys (forward compat; matches display.tz posture)
    for k in block.keys():
        if k not in _ALERTS_CONFIG_VALID_KEYS:
            print(
                f"warning: ignoring unknown alerts config key: {k}",
                file=sys.stderr,
            )
    enabled = block.get("enabled", False)
    if not isinstance(enabled, bool):
        raise _AlertsConfigError(
            f"alerts.enabled must be a JSON boolean, got {type(enabled).__name__}: {enabled!r}",
            field="alerts.enabled",
        )
    weekly = _validate_threshold_list(
        "weekly_thresholds", block.get("weekly_thresholds", [90, 95])
    )
    five_hour = _validate_threshold_list(
        "five_hour_thresholds", block.get("five_hour_thresholds", [90, 95])
    )
    # projected-pace opt-in (#121); default OFF so upgrades fire no surprise
    # notifications. Bool-validated (NOT coerced) so a non-bool is a config
    # error, not silently truthy.
    projected_enabled = block.get("projected_enabled", False)
    if not isinstance(projected_enabled, bool):
        raise _AlertsConfigError(
            f"alerts.projected_enabled must be a JSON boolean, got "
            f"{type(projected_enabled).__name__}: {projected_enabled!r}",
            field="alerts.projected_enabled",
        )
    # #661 S2 §6.2: the rate-change PUSH toggle, default OFF. Recording is
    # unconditional and does not consult this — the split is what lets a user
    # learn that the rate changed without opting in while nothing arrives
    # unbidden. Bool-validated rather than coerced, like `projected_enabled`.
    rate_change_enabled = block.get("rate_change_enabled", False)
    if not isinstance(rate_change_enabled, bool):
        raise _AlertsConfigError(
            f"alerts.rate_change_enabled must be a JSON boolean, got "
            f"{type(rate_change_enabled).__name__}: {rate_change_enabled!r}",
            field="alerts.rate_change_enabled",
        )
    # Dispatch-global keys (Phase B). `notifier` selects the backend;
    # `command_template` is an argv list for the `command` backend (and may be
    # set ahead of switching the backend). The cross-field constraint
    # (notifier='command' requires a template) is enforced last.
    notifier = block.get("notifier", "auto")
    if notifier not in _ALERTS_VALID_NOTIFIERS:
        raise _AlertsConfigError(
            f"alerts.notifier must be one of {list(_ALERTS_VALID_NOTIFIERS)}, "
            f"got {notifier!r}",
            field="alerts.notifier",
        )
    command_template = block.get("command_template", None)
    if command_template is not None:
        if not isinstance(command_template, list) or not command_template:
            raise _AlertsConfigError(
                "alerts.command_template must be null or a non-empty list of strings",
                field="alerts.command_template",
            )
        for el in command_template:
            if not isinstance(el, str):
                raise _AlertsConfigError(
                    f"alerts.command_template elements must be strings, "
                    f"got {type(el).__name__}: {el!r}",
                    field="alerts.command_template",
                )
            if "\x00" in el:
                raise _AlertsConfigError(
                    "alerts.command_template elements must not contain a NUL byte",
                    field="alerts.command_template",
                )
        if not command_template[0].strip():
            raise _AlertsConfigError(
                "alerts.command_template[0] (the program) must not be empty/whitespace",
                field="alerts.command_template",
            )
    if notifier == "command" and command_template is None:
        # Cross-field: point at the leaf the caller just set, not at the
        # absent one, so a dashboard save highlights the field it sent.
        raise _AlertsConfigError(
            "alerts.notifier='command' requires alerts.command_template to be set",
            field="alerts.notifier",
        )
    return {
        "enabled": enabled,
        "weekly_thresholds": weekly,
        "five_hour_thresholds": five_hour,
        "projected_enabled": projected_enabled,
        "rate_change_enabled": rate_change_enabled,
        "notifier": notifier,
        "command_template": command_template,
    }


# === Budget validation cluster ======================================


class _BudgetConfigError(ValueError):
    """Raised by _get_budget_config on an invalid budget block.

    ``field`` follows the same contract as ``_AlertsConfigError.field``:
    the offending dotted path (e.g. ``"budget.codex.alerts_enabled"``),
    set explicitly at the raise site, keyword-only, defaulting to ``None``.
    """

    def __init__(self, message: str, *, field: "str | None" = None) -> None:
        super().__init__(message)
        self.field = field


def _validate_positive_budget_amount(v: object, label: str) -> float:
    """Validate a budget *amount* value: a non-bool finite number > 0.

    Single-sources the rule shared by ``budget.weekly_usd``,
    ``budget.codex.amount_usd``, and each ``budget.projects`` value (code-review
    #5). ``bool`` is an ``int`` subclass, so it's rejected explicitly. ``label``
    is the human field name used in the raised message (e.g.
    ``"budget.weekly_usd"``). Null handling stays at the call site — this helper
    only validates a value the caller has already decided must be a number.
    """
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise _BudgetConfigError(f"{label} must be a number", field=label)
    if not math.isfinite(float(v)) or float(v) <= 0:
        raise _BudgetConfigError(
            f"{label} must be a finite number > 0", field=label
        )
    return float(v)


# Per-vendor budget period enums (calendar-period + Codex budgets feature).
# Claude budgets may use any of the three (default subscription-week, the
# existing reset-aware behavior); Codex budgets may NOT use subscription-week
# (it's an Anthropic-only concept), so Codex defaults to calendar-month. These
# are reused by the parser (`--period` choices) and the config layer.
BUDGET_PERIODS = ("subscription-week", "calendar-week", "calendar-month")
CODEX_BUDGET_PERIODS = ("calendar-week", "calendar-month")
CODEX_BUDGET_LEAVES = (
    "amount_usd", "period", "alerts_enabled", "alert_thresholds",
    "projected_enabled", "accounts",
)
_BUDGET_DEFAULTS = {
    "weekly_usd": None,            # None = no budget (default)
    "alerts_enabled": True,        # "on when set"
    "alert_thresholds": [90, 100],
    "projected_enabled": False,    # projected-pace opt-in (#121); default OFF
    "period": "subscription-week",  # Claude period; default = existing behavior
    "projects": {},               # per-project weekly $ budgets, keyed by git-root
    "project_alerts_enabled": False,  # per-project alerts opt-in (#19/#121); default OFF
    "accounts": {},               # per-account weekly $ budgets, keyed by account_key (#341)
    "codex": None,                # None = no Codex budget (nested block when set)
}
_BUDGET_CONFIG_VALID_KEYS = {
    "weekly_usd",
    "alerts_enabled",
    "alert_thresholds",
    "projected_enabled",
    "period",
    "projects",
    "project_alerts_enabled",
    "accounts",
    "codex",
    # #1145 S2 §6.11: validated on its own by `_get_antigravity_budget_config`
    # (containment: a malformed Antigravity block never fails the Claude and
    # Codex legs) and never added to this block's defaults-filled output.
    "antigravity",
}


def _validate_account_budget_map(v: object, label: str) -> "dict[str, float]":
    """Validate a per-account ``{account_key: usd}`` budget map (#341, spec §6).

    Mirrors the ``budget.projects`` value rule: keys are strings (immutable
    account keys — refs are normalized to keys at ``config set`` write time),
    each value a non-bool finite number > 0. Returns a cleaned copy."""
    if not isinstance(v, dict):
        raise _BudgetConfigError(
            f"{label} must be an object, got {type(v).__name__}", field=label
        )
    cleaned: "dict[str, float]" = {}
    for acc_key, acc_val in v.items():
        if not isinstance(acc_key, str) or not acc_key:
            raise _BudgetConfigError(
                f"{label} keys must be non-empty strings (account keys)",
                field=label,
            )
        if isinstance(acc_val, bool) or not isinstance(acc_val, (int, float)):
            raise _BudgetConfigError(
                f"{label} values must be numbers, "
                f"got {type(acc_val).__name__} for key {acc_key!r}",
                field=label,
            )
        if not math.isfinite(float(acc_val)) or float(acc_val) <= 0:
            raise _BudgetConfigError(
                f"{label} values must be finite numbers > 0, "
                f"got {acc_val!r} for key {acc_key!r}",
                field=label,
            )
        cleaned[acc_key] = float(acc_val)
    return cleaned


def _get_budget_config(cfg: dict) -> dict:
    """Return the validated, defaults-filled budget block.

    Raises _BudgetConfigError on invalid values. Unknown sub-keys emit a
    one-line warn-and-ignore (mirrors _get_alerts_config / the display.tz
    posture for forward compatibility).
    """
    out = dict(_BUDGET_DEFAULTS)
    out["alert_thresholds"] = list(_BUDGET_DEFAULTS["alert_thresholds"])
    out["projects"] = dict(_BUDGET_DEFAULTS["projects"])
    block = cfg.get("budget") if isinstance(cfg, dict) else None
    if block is None:
        return out
    if not isinstance(block, dict):
        raise _BudgetConfigError(
            f"budget must be an object, got {type(block).__name__}",
            field="budget",
        )
    # warn-and-ignore unknown keys (forward compat; matches _get_alerts_config)
    for k in block.keys():
        if k not in _BUDGET_CONFIG_VALID_KEYS:
            print(
                f"warning: ignoring unknown budget config key: {k}",
                file=sys.stderr,
            )

    if "weekly_usd" in block:
        v = block["weekly_usd"]
        if v is None:
            out["weekly_usd"] = None
        elif isinstance(v, bool) or not isinstance(v, (int, float)):
            raise _BudgetConfigError(
                "budget.weekly_usd must be a number or null",
                field="budget.weekly_usd",
            )
        elif not math.isfinite(float(v)) or float(v) <= 0:
            raise _BudgetConfigError(
                "budget.weekly_usd must be a finite number > 0",
                field="budget.weekly_usd",
            )
        else:
            out["weekly_usd"] = float(v)

    if "alerts_enabled" in block:
        v = block["alerts_enabled"]
        if not isinstance(v, bool):
            raise _BudgetConfigError(
                "budget.alerts_enabled must be a boolean",
                field="budget.alerts_enabled",
            )
        out["alerts_enabled"] = v

    if "alert_thresholds" in block:
        out["alert_thresholds"] = _validate_budget_thresholds(
            block["alert_thresholds"], "budget.alert_thresholds"
        )

    if "period" in block:
        v = block["period"]
        if not isinstance(v, str) or v not in BUDGET_PERIODS:
            raise _BudgetConfigError(
                "budget.period must be one of "
                f"{', '.join(BUDGET_PERIODS)}, got {v!r}",
                field="budget.period",
            )
        out["period"] = v

    if "projected_enabled" in block:
        v = block["projected_enabled"]
        if not isinstance(v, bool):
            raise _BudgetConfigError(
                "budget.projected_enabled must be a boolean",
                field="budget.projected_enabled",
            )
        out["projected_enabled"] = v

    if "projects" in block:
        v = block["projects"]
        if not isinstance(v, dict):
            raise _BudgetConfigError(
                f"budget.projects must be an object, got {type(v).__name__}",
                field="budget.projects",
            )
        cleaned: "dict[str, float]" = {}
        for proj_key, proj_val in v.items():
            if not isinstance(proj_key, str):
                raise _BudgetConfigError(
                    "budget.projects keys must be strings (canonical git-root paths)",
                    field="budget.projects",
                )
            # Reuse the weekly_usd numeric rule per value: a non-bool finite
            # number > 0 (bool is an int subclass, so reject it explicitly).
            if isinstance(proj_val, bool) or not isinstance(proj_val, (int, float)):
                raise _BudgetConfigError(
                    f"budget.projects values must be numbers, "
                    f"got {type(proj_val).__name__} for key {proj_key!r}",
                    field="budget.projects",
                )
            if not math.isfinite(float(proj_val)) or float(proj_val) <= 0:
                raise _BudgetConfigError(
                    f"budget.projects values must be finite numbers > 0, "
                    f"got {proj_val!r} for key {proj_key!r}",
                    field="budget.projects",
                )
            cleaned[proj_key] = float(proj_val)
        out["projects"] = cleaned

    if "project_alerts_enabled" in block:
        v = block["project_alerts_enabled"]
        if not isinstance(v, bool):
            raise _BudgetConfigError(
                "budget.project_alerts_enabled must be a boolean",
                field="budget.project_alerts_enabled",
            )
        out["project_alerts_enabled"] = v

    if "accounts" in block:
        out["accounts"] = _validate_account_budget_map(
            block["accounts"], "budget.accounts"
        )

    if "codex" in block:
        out["codex"] = _validate_codex_budget_block(block["codex"])

    return out


def _validate_budget_thresholds(v: object, label: str) -> "list[int]":
    """Validate + canonicalize a budget alert-thresholds list.

    Shared by the top-level ``budget.alert_thresholds`` and the nested
    ``budget.codex.alert_thresholds`` leaves. Entries must be ints in [1, 100]
    (bool is an int subclass and is rejected). Returns a sorted, deduped list;
    an empty list is allowed (alerts silenced).
    """
    if not isinstance(v, list):
        raise _BudgetConfigError(f"{label} must be a list of ints", field=label)
    cleaned: "list[int]" = []
    for t in v:
        if isinstance(t, bool) or not isinstance(t, int):
            raise _BudgetConfigError(
                f"{label} entries must be integers", field=label
            )
        if t < 1 or t > 100:
            raise _BudgetConfigError(
                f"{label} entries must be in [1, 100]", field=label
            )
        cleaned.append(t)
    return sorted(set(cleaned))  # empty list allowed (silenced)


def _validate_codex_budget_block(v: object) -> "dict | None":
    """Validate the nested ``budget.codex`` block (Codex per-vendor budget).

    ``None`` is the no-Codex-budget sentinel. When set, it's an object with a
    finite ``amount_usd`` > 0, a ``period`` in CODEX_BUDGET_PERIODS (NOT
    subscription-week — Anthropic-only), ``alerts_enabled`` bool (default
    False — opt-in, like every alert axis), ``alert_thresholds`` validated like
    the top-level budget thresholds (default [90, 100]), and
    ``projected_enabled`` bool (default False). Returns a defaults-filled copy.
    """
    if v is None:
        return None
    if not isinstance(v, dict):
        raise _BudgetConfigError(
            f"budget.codex must be an object or null, got {type(v).__name__}",
            field="budget.codex",
        )
    # warn-and-ignore unknown sub-keys (forward compat, like the parent block)
    for k in v.keys():
        if k not in CODEX_BUDGET_LEAVES:
            print(
                f"warning: ignoring unknown budget.codex config key: {k}",
                file=sys.stderr,
            )
    out: "dict" = {
        "amount_usd": None,
        "period": "calendar-month",     # Codex default (NO subscription-week)
        "alerts_enabled": False,        # opt-in, like every alert axis
        "alert_thresholds": [90, 100],
        "projected_enabled": False,
    }
    # amount_usd — the vendor-wide Codex budget, finite > 0. Required UNLESS a
    # non-empty per-account map (`accounts`, #341) is present: a Codex block may
    # be per-account-only (no vendor-wide amount), in which case amount_usd stays
    # None. Shares the positive-amount rule with weekly_usd / projects.
    _codex_accounts_raw = v.get("accounts")
    _has_codex_accounts = (
        isinstance(_codex_accounts_raw, dict) and len(_codex_accounts_raw) > 0
    )
    if "amount_usd" in v and v["amount_usd"] is not None:
        out["amount_usd"] = _validate_positive_budget_amount(
            v["amount_usd"], "budget.codex.amount_usd"
        )
    elif not _has_codex_accounts:
        raise _BudgetConfigError(
            "budget.codex.amount_usd is required (or set a per-account "
            "budget.codex.accounts map)",
            field="budget.codex.amount_usd",
        )

    if "period" in v:
        p = v["period"]
        if not isinstance(p, str) or p not in CODEX_BUDGET_PERIODS:
            raise _BudgetConfigError(
                "budget.codex.period must be one of "
                f"{', '.join(CODEX_BUDGET_PERIODS)} (NOT subscription-week), "
                f"got {p!r}",
                field="budget.codex.period",
            )
        out["period"] = p

    if "alerts_enabled" in v:
        ae = v["alerts_enabled"]
        if not isinstance(ae, bool):
            raise _BudgetConfigError(
                "budget.codex.alerts_enabled must be a boolean",
                field="budget.codex.alerts_enabled",
            )
        out["alerts_enabled"] = ae

    if "alert_thresholds" in v:
        out["alert_thresholds"] = _validate_budget_thresholds(
            v["alert_thresholds"], "budget.codex.alert_thresholds"
        )

    if "projected_enabled" in v:
        pe = v["projected_enabled"]
        if not isinstance(pe, bool):
            raise _BudgetConfigError(
                "budget.codex.projected_enabled must be a boolean",
                field="budget.codex.projected_enabled",
            )
        out["projected_enabled"] = pe

    # Per-account Codex budgets (#341, spec §6). Conditionally present so an
    # existing codex block (no accounts) validates byte-identically.
    if "accounts" in v:
        out["accounts"] = _validate_account_budget_map(
            v["accounts"], "budget.codex.accounts"
        )

    return out


#: `budget.antigravity` (#1145 S2 §6.11): its leaves, its periods (the
#: calendar periods, reusing Codex's validator values) and P4's defaults.
ANTIGRAVITY_BUDGET_LEAVES = ("amount_usd", "period", "alerts_enabled",
                             "alert_thresholds")
ANTIGRAVITY_BUDGET_REFUSED_LEAVES = ("accounts", "projected_enabled")
ANTIGRAVITY_BUDGET_VENDOR_WIDE = (
    "Antigravity budgets are vendor-wide: Antigravity spend has no account evidence."
)


def _validate_antigravity_budget_block(v: object) -> "dict | None":
    """Validate ``budget.antigravity`` (#1145 S2 §6.11).

    ``None`` is the no-budget sentinel. When set: a finite ``amount_usd`` > 0
    (required), a calendar ``period`` (default ``calendar-month``),
    ``alerts_enabled`` (default ``true``, P4) and ``alert_thresholds``
    (default ``[90, 100]``). ``accounts`` and ``projected_enabled`` are
    refused: Antigravity spend carries no account evidence and the budget
    has no projection. Unknown keys warn and are ignored, as for Codex."""
    if v is None:
        return None
    if not isinstance(v, dict):
        raise _BudgetConfigError(
            f"budget.antigravity must be an object or null, got {type(v).__name__}",
            field="budget.antigravity",
        )
    for refused in ANTIGRAVITY_BUDGET_REFUSED_LEAVES:
        if refused in v:
            raise _BudgetConfigError(
                ANTIGRAVITY_BUDGET_VENDOR_WIDE, field=f"budget.antigravity.{refused}")
    for k in v.keys():
        if k not in ANTIGRAVITY_BUDGET_LEAVES:
            print(
                f"warning: ignoring unknown budget.antigravity config key: {k}",
                file=sys.stderr,
            )
    if v.get("amount_usd") is None:
        raise _BudgetConfigError(
            "budget.antigravity.amount_usd is required",
            field="budget.antigravity.amount_usd",
        )
    out: "dict" = {
        "amount_usd": _validate_positive_budget_amount(
            v["amount_usd"], "budget.antigravity.amount_usd"),
        "period": "calendar-month",
        "alerts_enabled": True,
        "alert_thresholds": [90, 100],
    }
    if "period" in v:
        p = v["period"]
        if not isinstance(p, str) or p not in CODEX_BUDGET_PERIODS:
            raise _BudgetConfigError(
                "budget.antigravity.period must be one of "
                f"{', '.join(CODEX_BUDGET_PERIODS)}, got {p!r}",
                field="budget.antigravity.period",
            )
        out["period"] = p
    if "alerts_enabled" in v:
        ae = v["alerts_enabled"]
        if not isinstance(ae, bool):
            raise _BudgetConfigError(
                "budget.antigravity.alerts_enabled must be a boolean",
                field="budget.antigravity.alerts_enabled",
            )
        out["alerts_enabled"] = ae
    if "alert_thresholds" in v:
        out["alert_thresholds"] = _validate_budget_thresholds(
            v["alert_thresholds"], "budget.antigravity.alert_thresholds"
        )
    return out


def _get_antigravity_budget_config(cfg: object) -> "dict | None":
    """The validated ``budget.antigravity`` block, or ``None`` when no
    Antigravity budget is configured. Raises ``_BudgetConfigError`` for a
    malformed block — the Antigravity reader's error only, never the Claude
    and Codex legs'."""
    block = cfg.get("budget") if isinstance(cfg, dict) else None
    if not isinstance(block, dict):
        return None
    return _validate_antigravity_budget_block(block.get("antigravity"))


def _budget_alerts_active(budget_cfg: dict) -> bool:
    """True iff a budget is set AND alerts are enabled."""
    return budget_cfg.get("weekly_usd") is not None and bool(
        budget_cfg.get("alerts_enabled")
    )


# === DB primitive ===================================================


#: The table and its active index, for a new index and for the in-place
#: cutover alike: `sqlite_schema` keeps this text and
#: `_REBUILD_SCHEMA_FINGERPRINT` hashes it.
_QUOTA_THRESHOLD_EVENTS_TABLE_SQL = """CREATE TABLE IF NOT EXISTS quota_threshold_events (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            source                TEXT    NOT NULL,
            source_root_key       TEXT    NOT NULL,
            logical_limit_key     TEXT    NOT NULL,
            observed_slot         TEXT    NOT NULL,
            window_minutes        INTEGER NOT NULL CHECK(window_minutes > 0),
            resets_at_utc         TEXT    NOT NULL,
            threshold             INTEGER NOT NULL CHECK(threshold BETWEEN 1 AND 100),
            qualifying_kind       TEXT    NOT NULL CHECK(qualifying_kind IN ('actual','projected')),
            qualifying_percent    REAL,
            projected_percent     REAL,
            severity              TEXT    NOT NULL,
            created_at_utc        TEXT    NOT NULL,
            disposition           TEXT    NOT NULL CHECK(disposition IN ('alerted','suppressed_backfill')),
            alerted_at             TEXT,
            suppressed_at          TEXT,
            orphaned_at            TEXT,
            account_key           TEXT    NOT NULL DEFAULT 'unattributed',
            segment_key           TEXT    NOT NULL DEFAULT '',
            CHECK((disposition = 'alerted' AND alerted_at IS NOT NULL AND suppressed_at IS NULL)
               OR (disposition = 'suppressed_backfill' AND suppressed_at IS NOT NULL AND alerted_at IS NULL)),
            UNIQUE(source, source_root_key, account_key, logical_limit_key,
                   observed_slot, window_minutes, resets_at_utc, threshold,
                   segment_key)
        )"""
_QUOTA_THRESHOLD_EVENTS_INDEX_SQL = """CREATE INDEX IF NOT EXISTS idx_quota_threshold_events_active
            ON quota_threshold_events(source, source_root_key, account_key, orphaned_at,
                                      logical_limit_key, observed_slot,
                                      window_minutes, resets_at_utc, threshold)"""
_QUOTA_THRESHOLD_EVENTS_SQL = (
    f"{_QUOTA_THRESHOLD_EVENTS_TABLE_SQL};\n{_QUOTA_THRESHOLD_EVENTS_INDEX_SQL};\n")


def _rekey_quota_threshold_events(conn) -> None:
    """Recreate a `quota_threshold_events` from before `segment_key` (#1260)
    with its rows: a unique key cannot be changed in place. One savepoint, so
    a crash leaves the old table with every settled threshold in it."""
    columns = [str(row[1]) for row in conn.execute(
        "PRAGMA table_info(quota_threshold_events)")]
    if "segment_key" in columns:
        return
    names = ", ".join(columns)
    conn.execute("SAVEPOINT quota_threshold_events_rekey")
    try:
        rows = [tuple(row) for row in conn.execute(
            f"SELECT {names} FROM quota_threshold_events")]
        conn.execute("DROP TABLE quota_threshold_events")
        conn.execute(_QUOTA_THRESHOLD_EVENTS_TABLE_SQL)
        conn.executemany(
            f"INSERT INTO quota_threshold_events ({names}) "
            f"VALUES ({', '.join('?' * len(columns))})", rows)
        conn.execute(_QUOTA_THRESHOLD_EVENTS_INDEX_SQL)
    except BaseException:
        conn.execute("ROLLBACK TO quota_threshold_events_rekey")
        conn.execute("RELEASE quota_threshold_events_rekey")
        raise
    conn.execute("RELEASE quota_threshold_events_rekey")


def _apply_quota_projection_schema(conn: sqlite3.Connection) -> None:
    """Create the current durable provider-neutral quota projection schema.

    The physical observations remain in cache.db.  These tables are the
    idempotent interpreted index consumed by the Codex quota adapter; migration
    013 calls this same helper for old databases while ``open_db`` calls it for
    fresh installs before the migration dispatcher stamps the migration.
    """
    # account_key (#341 Task 2): every quota identity is (source_root_key,
    # account_key)-qualified — the UNIQUEs/PK are extended so two accounts on one
    # physical window never merge, and each carries `DEFAULT 'unattributed'` so a
    # NULL/single-account cache renders byte-identically (spec §2). No new epoch
    # bump: this rides Task 1's STATS_INDEX_EPOCH 1000->1001 rebuild.
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS quota_window_blocks (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            source                TEXT    NOT NULL,
            source_root_key       TEXT    NOT NULL,
            logical_limit_key     TEXT    NOT NULL,
            observed_slot         TEXT    NOT NULL,
            window_minutes        INTEGER NOT NULL CHECK(window_minutes > 0),
            limit_id              TEXT,
            limit_name            TEXT,
            resets_at_utc         TEXT    NOT NULL,
            nominal_start_at_utc  TEXT    NOT NULL,
            first_observed_at_utc TEXT    NOT NULL,
            last_observed_at_utc  TEXT    NOT NULL,
            first_percent         REAL    NOT NULL,
            current_percent       REAL    NOT NULL,
            last_source_path      TEXT    NOT NULL,
            last_line_offset      INTEGER NOT NULL,
            generation            TEXT    NOT NULL,
            orphaned_at           TEXT,
            account_key           TEXT    NOT NULL DEFAULT 'unattributed',
            -- public #5: the REVERSE MAP. `physical_group_key` records the
            -- physical window this block was materialized from, so the
            -- generation sweep can be scoped to the groups a bounded pass
            -- actually re-materialized instead of to whole roots.
            -- `physical_group_digest` is that group's contribution to its
            -- root's physical signature: the root value is a digest over the
            -- root's sorted (group key, group digest) pairs, which makes it
            -- ASSOCIATIVE. A bounded pass recomputes only the dirty groups'
            -- digests and re-derives the root value from the stored set —
            -- O(groups), 608 on the real store, against O(observations) at
            -- 211K. Hanging it off the blocks is what makes it self-maintaining:
            -- a group swept to nothing loses its blocks and drops out of the
            -- composition with them.
            physical_group_key    TEXT,
            physical_group_digest TEXT,
            UNIQUE(source, source_root_key, account_key, logical_limit_key,
                   observed_slot, window_minutes, resets_at_utc)
        );
        CREATE INDEX IF NOT EXISTS idx_quota_blocks_active
            ON quota_window_blocks(source, source_root_key, account_key, orphaned_at,
                                   logical_limit_key, observed_slot,
                                   window_minutes, resets_at_utc);

        CREATE TABLE IF NOT EXISTS quota_percent_milestones (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            source                TEXT    NOT NULL,
            source_root_key       TEXT    NOT NULL,
            logical_limit_key     TEXT    NOT NULL,
            observed_slot         TEXT    NOT NULL,
            window_minutes        INTEGER NOT NULL CHECK(window_minutes > 0),
            resets_at_utc         TEXT    NOT NULL,
            percent_threshold     INTEGER NOT NULL CHECK(percent_threshold BETWEEN 1 AND 100),
            captured_at_utc       TEXT    NOT NULL,
            source_path           TEXT    NOT NULL,
            line_offset           INTEGER NOT NULL,
            high_water_percent    INTEGER NOT NULL CHECK(high_water_percent BETWEEN 1 AND 100),
            generation            TEXT    NOT NULL,
            orphaned_at           TEXT,
            account_key           TEXT    NOT NULL DEFAULT 'unattributed',
            UNIQUE(source, source_root_key, account_key, logical_limit_key,
                   observed_slot, window_minutes, resets_at_utc, percent_threshold)
        );
        CREATE INDEX IF NOT EXISTS idx_quota_milestones_active
            ON quota_percent_milestones(source, source_root_key, account_key, orphaned_at,
                                        logical_limit_key, observed_slot,
                                        window_minutes, resets_at_utc,
                                        percent_threshold);

""" + _QUOTA_THRESHOLD_EVENTS_SQL + """
        CREATE TABLE IF NOT EXISTS quota_projection_state (
            source_root_key    TEXT NOT NULL,
            account_key        TEXT NOT NULL DEFAULT 'unattributed',
            generation         TEXT NOT NULL,
            physical_signature TEXT NOT NULL,
            completed_at_utc   TEXT NOT NULL,
            PRIMARY KEY(source_root_key, account_key)
        );

        -- public #5: everything the incremental projector needs to know about
        -- its own last pass, keyed by provider source. One row, read once per
        -- reconcile.
        --
        -- `watermark_seq` is the highest `quota_window_change_log.seq` this
        -- index has consumed. It is written INSIDE the same stats transaction
        -- as the projection it describes, so the two commit or roll back
        -- together; a crash therefore replays a ledger range rather than
        -- skipping one, which is safe because re-materializing a group is
        -- idempotent. (Writing it after the commit would need a second stats
        -- transaction, and `run_stats_ingest` is the sole stats writer.)
        --
        -- `interpretation_version` invalidates the mechanism itself: a
        -- classification change alters interpreted keys with no row mutation
        -- for the ledger to observe, so a bump queues one complete pass.
        --
        -- `alerts_enabled` / `next_evaluation_at_utc` are the two alert axes
        -- that are not functions of window dirtiness — a delivery-gate
        -- transition, and a future-clocked observation that becomes eligible
        -- when wall time passes it with no row mutation at all.
        -- `next_evaluation_by_root_json` owns that scalar minimum: one earliest
        -- future capture per root, so a due hook tick can reconcile only the
        -- roots whose instants matured.
        --
        -- `last_full_pass_at` is the periodic verification's deadline. Two
        -- cases a scoped sweep structurally cannot see — a block whose physical
        -- group is absent from the cache entirely, and a milestone on a historic
        -- root no longer active — are otherwise repairable only by an
        -- interpretation bump, a rebuild or a burst overflow, none of which
        -- happen on a normal install. Every full pass stamps it, whatever
        -- triggered it, so the deadline is satisfied by whichever caller reaches
        -- it first and the bound on staleness is one interval rather than
        -- forever. NULL means "never verified", which reads as due.
        CREATE TABLE IF NOT EXISTS quota_projection_ledger_state (
            source                 TEXT NOT NULL,
            watermark_seq          INTEGER NOT NULL DEFAULT 0,
            interpretation_version INTEGER NOT NULL DEFAULT 0,
            alerts_enabled         INTEGER,
            next_evaluation_at_utc TEXT,
            last_full_pass_at      TEXT,
            next_evaluation_by_root_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(source)
        );

        -- #661 S2 §6: a provider metering-rate transition, recorded from the
        -- first upgrade whether or not notification is enabled (§6.2). The
        -- row is the durable forward-only latch: its presence is what stops
        -- the same transition alerting twice, and it survives a stats.db
        -- rebuild because the journal event that created it carries a
        -- self-sufficient payload (§6.5).
        --
        -- The identity is `(provider, account_key, effective_from)` and the
        -- promise is stated at exactly that precision — once per exact key,
        -- not "once per provider regime". `reduce_state` closes and
        -- re-creates regimes on a fingerprint change and a revised detector
        -- can select a different `effective_from` for the same underlying
        -- transition; separately, R8 can turn a formerly merged identity into
        -- a real account key. Both produce a new key for a transition a human
        -- would call the same one. The FINGERPRINT stays out of the key
        -- deliberately: including it would re-alert on our own algorithm
        -- revisions.
        -- #690 / #692 (epoch 1012) adds the last four columns: the disclosure
        -- evidence captured at DETECTION time, stored as four independent
        -- facts rather than one merged status taxonomy. Folding the baseline
        -- count into `withholding_status` would make an otherwise healthy
        -- successor read as currently withheld.
        --
        -- NULL, an empty array and 0 are THREE distinct states and every
        -- consumer must preserve the distinction: NULL means legacy or
        -- unrecoverable evidence, an empty typed set means assessed with no
        -- such origin, 0 means a clean baseline, and a positive count means
        -- thin baseline evidence. The #689 regime-recovery route sees stored
        -- calibration regimes and no `QuotaAnalysis` at all, and all four
        -- values are analysis-derived, so on that route all four are NULL by
        -- construction — which is why every one of them is nullable.
        --
        -- `detector_input_causes` and `composition_provenance` hold canonical
        -- JSON arrays of enum VALUES, never their `repr`, so a sixth
        -- `CompositionProvenance` origin added later cannot silently alias
        -- onto an existing one. `baseline_withheld_days` carries
        -- `baseline_fit.population["withheld"]` — the count of fenced
        -- observations carrying a cause that fall strictly BEFORE
        -- `window_start` — as a count rather than a boolean, so zero, one and
        -- many stay distinguishable and honest copy stays possible.
        --
        -- These comments sit OUTSIDE the statement deliberately: SQLite
        -- stores the CREATE TABLE text verbatim, so a comment written inside
        -- it lands in `sqlite_schema.sql`, in every `iterdump()` golden and
        -- in `_REBUILD_SCHEMA_FINGERPRINT`.
        CREATE TABLE IF NOT EXISTS meter_rate_change_events (
            id                       INTEGER PRIMARY KEY AUTOINCREMENT,
            provider                 TEXT    NOT NULL,
            account_key              TEXT    NOT NULL DEFAULT 'unattributed',
            effective_from           TEXT    NOT NULL,
            previous_units_per_point REAL    NOT NULL,
            new_units_per_point      REAL    NOT NULL,
            severity                 TEXT    NOT NULL,
            detected_at_utc          TEXT    NOT NULL,
            created_at_utc           TEXT    NOT NULL,
            notified_at              TEXT,
            withholding_status       TEXT,
            detector_input_causes    TEXT,
            composition_provenance   TEXT,
            baseline_withheld_days   INTEGER,
            fit_lineage              TEXT,
            UNIQUE(provider, account_key, effective_from)
        );
        CREATE INDEX IF NOT EXISTS idx_meter_rate_change_events_key
            ON meter_rate_change_events(provider, account_key, effective_from);

        -- #1015 epoch 1022 (spec 5.7). `fit_lineage` above is the canonical
        -- JSON lineage of the fits a transition compared, NULL on a row
        -- detected before #1015. `meter_rate_change_supersessions` is the
        -- terminal, idempotent projection of the journalled
        -- `meter_rate_change_supersession` event: one row per superseded
        -- transition identity, `corrections` the canonical JSON op ids.
        CREATE TABLE IF NOT EXISTS meter_rate_change_supersessions (
            provider          TEXT NOT NULL,
            account_key       TEXT NOT NULL,
            effective_from    TEXT NOT NULL,
            reason            TEXT NOT NULL,
            corrections       TEXT NOT NULL,
            superseded_at_utc TEXT NOT NULL,
            created_at_utc    TEXT NOT NULL,
            PRIMARY KEY (provider, account_key, effective_from)
        );

        CREATE TABLE IF NOT EXISTS quota_alert_arming (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            source            TEXT NOT NULL,
            source_root_key   TEXT NOT NULL,
            logical_limit_key TEXT NOT NULL,
            observed_slot     TEXT NOT NULL,
            window_minutes    INTEGER NOT NULL CHECK(window_minutes > 0),
            rule_fingerprint  TEXT NOT NULL,
            activated_at_utc  TEXT NOT NULL,
            account_key       TEXT NOT NULL DEFAULT 'unattributed',
            UNIQUE(source, source_root_key, account_key, logical_limit_key,
                   observed_slot, window_minutes)
        );
        """
    )
    # account_key backstops (#341): idempotent no-ops on the fresh CREATEs above
    # (which already carry the column), but they keep an already-1001 stats.db
    # that predates the column consistent. quota_projection_state widened its
    # PRIMARY KEY to (source_root_key, account_key) — a PK cannot be added by
    # ALTER, so a pre-#341-quota shape (disposable, re-derivable coherence index)
    # is DROP+recreated rather than back-filled.
    _c = sys.modules.get("cctally")
    add_column_if_missing = _c.add_column_if_missing if _c is not None else None
    _proj_cols = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(quota_projection_state)")
    }
    if "account_key" not in _proj_cols:
        conn.execute("DROP TABLE quota_projection_state")
        # SQLite stores `sqlite_schema.sql` verbatim apart from stripping
        # `IF NOT EXISTS`, and `_stats_schema_fingerprint` hashes that text, so
        # this body must stay character-for-character equal to the fresh-path
        # definition above (#496 S1 F18).
        conn.execute(
            "CREATE TABLE quota_projection_state (\n"
            "            source_root_key    TEXT NOT NULL,\n"
            "            account_key        TEXT NOT NULL DEFAULT 'unattributed',\n"
            "            generation         TEXT NOT NULL,\n"
            "            physical_signature TEXT NOT NULL,\n"
            "            completed_at_utc   TEXT NOT NULL,\n"
            "            PRIMARY KEY(source_root_key, account_key)\n"
            "        )"
        )
    if add_column_if_missing is not None:
        for _tbl in ("quota_window_blocks", "quota_percent_milestones",
                     "quota_threshold_events", "quota_alert_arming"):
            add_column_if_missing(
                conn, _tbl, "account_key", "TEXT NOT NULL DEFAULT 'unattributed'")
        # public #5 backstop, and NOT redundant with the CREATE above. An
        # epoch-MISMATCHED index resolves by rebuild and gets the fresh CREATE;
        # a LEGACY index (`user_version <= LEGACY_STATS_HEAD`) takes the
        # in-place cutover, where `CREATE TABLE IF NOT EXISTS` is a no-op over
        # the table it already has — so the reverse map would never appear and
        # every reconcile after the cutover would fail on `no such column`.
        for _col in ("physical_group_key", "physical_group_digest"):
            add_column_if_missing(conn, "quota_window_blocks", _col, "TEXT")
        # Same seam, epoch 1006: a LEGACY index that already took the epoch-1005
        # cutover carries `quota_projection_ledger_state` WITHOUT the periodic
        # verification's deadline, and `CREATE TABLE IF NOT EXISTS` above is a
        # no-op over the table it already has.
        add_column_if_missing(
            conn, "quota_projection_ledger_state", "last_full_pass_at", "TEXT")
        # Epoch 1007 / #460: same legacy-cutover seam. Current-epoch indexes
        # rebuild; a legacy index cuts over in place and needs the column added.
        add_column_if_missing(
            conn, "quota_projection_ledger_state",
            "next_evaluation_by_root_json", "TEXT NOT NULL DEFAULT '{}'")
        _rekey_quota_threshold_events(conn)


#: #901 §5.3 (T3), epoch 1017: (table, columns the index reads, DDL). Each
#: index's leading columns are the statement's equality filter (when it has
#: one) followed by its ORDER BY / GROUP BY list, so the statement streams off
#: the index with no sorter; the digest indexes are covering, because every
#: digest relation selects exactly its ordering columns. SQLite stores each
#: statement verbatim in `sqlite_schema`, which `_REBUILD_SCHEMA_FINGERPRINT`
#: hashes: change the text and the fingerprint must move with it.
_STATS_READ_INDEX_DDL: "tuple[tuple[str, tuple[str, ...], str], ...]" = (
    ("quota_projection_state", ("source_root_key", "physical_signature"),
     "CREATE INDEX IF NOT EXISTS idx_quota_projection_state_digest "
     "ON quota_projection_state(source_root_key, physical_signature)"),
    ("quota_window_blocks",
     ("source", "source_root_key", "logical_limit_key", "observed_slot",
      "window_minutes", "limit_id", "limit_name", "resets_at_utc",
      "nominal_start_at_utc", "first_observed_at_utc", "last_observed_at_utc",
      "first_percent", "current_percent", "orphaned_at"),
     "CREATE INDEX IF NOT EXISTS idx_quota_blocks_digest "
     "ON quota_window_blocks(source, source_root_key, logical_limit_key, "
     "observed_slot, window_minutes, limit_id, limit_name, resets_at_utc, "
     "nominal_start_at_utc, first_observed_at_utc, last_observed_at_utc, "
     "first_percent, current_percent, orphaned_at) WHERE source='codex'"),
    ("quota_percent_milestones",
     ("source", "source_root_key", "logical_limit_key", "observed_slot",
      "window_minutes", "resets_at_utc", "percent_threshold",
      "captured_at_utc", "high_water_percent", "orphaned_at"),
     "CREATE INDEX IF NOT EXISTS idx_quota_milestones_digest "
     "ON quota_percent_milestones(source, source_root_key, logical_limit_key, "
     "observed_slot, window_minutes, resets_at_utc, percent_threshold, "
     "captured_at_utc, high_water_percent, orphaned_at) WHERE source='codex'"),
    ("quota_threshold_events",
     ("source", "source_root_key", "logical_limit_key", "observed_slot",
      "window_minutes", "resets_at_utc", "threshold", "qualifying_kind",
      "qualifying_percent", "projected_percent", "severity", "created_at_utc",
      "disposition", "alerted_at", "suppressed_at", "orphaned_at"),
     "CREATE INDEX IF NOT EXISTS idx_quota_threshold_events_digest "
     "ON quota_threshold_events(source, source_root_key, logical_limit_key, "
     "observed_slot, window_minutes, resets_at_utc, threshold, "
     "qualifying_kind, qualifying_percent, projected_percent, severity, "
     "created_at_utc, disposition, alerted_at, suppressed_at, orphaned_at) "
     "WHERE source='codex'"),
    ("budget_milestones",
     ("vendor", "period_start_at", "period", "threshold", "budget_usd",
      "spent_usd", "consumption_pct", "crossed_at_utc", "alerted_at"),
     "CREATE INDEX IF NOT EXISTS idx_budget_milestones_codex_digest "
     "ON budget_milestones(vendor, period_start_at, period, threshold, "
     "budget_usd, spent_usd, consumption_pct, crossed_at_utc, alerted_at) "
     "WHERE vendor='codex'"),
    ("projected_milestones",
     ("metric", "week_start_at", "period", "threshold", "projected_value",
      "denominator", "crossed_at_utc", "alerted_at"),
     "CREATE INDEX IF NOT EXISTS idx_projected_milestones_codex_digest "
     "ON projected_milestones(metric, week_start_at, period, threshold, "
     "projected_value, denominator, crossed_at_utc, alerted_at) "
     "WHERE metric='codex_budget_usd'"),
    ("percent_milestones",
     ("week_start_date", "percent_threshold", "reset_event_id", "account_key",
      "captured_at_utc", "cumulative_cost_usd", "alerted_at"),
     "CREATE INDEX IF NOT EXISTS idx_percent_milestones_alert_digest "
     "ON percent_milestones(week_start_date, percent_threshold, "
     "reset_event_id, account_key, captured_at_utc, cumulative_cost_usd, "
     "alerted_at) WHERE alerted_at IS NOT NULL"),
    ("five_hour_milestones",
     ("five_hour_window_key", "percent_threshold", "reset_event_id",
      "account_key", "captured_at_utc", "block_cost_usd", "alerted_at"),
     "CREATE INDEX IF NOT EXISTS idx_five_hour_milestones_alert_digest "
     "ON five_hour_milestones(five_hour_window_key, percent_threshold, "
     "reset_event_id, account_key, captured_at_utc, block_cost_usd, "
     "alerted_at) WHERE alerted_at IS NOT NULL"),
    ("budget_milestones",
     ("vendor", "period_start_at", "period", "threshold", "account_key",
      "budget_usd", "spent_usd", "consumption_pct", "crossed_at_utc",
      "alerted_at"),
     "CREATE INDEX IF NOT EXISTS idx_budget_milestones_alert_digest "
     "ON budget_milestones(vendor, period_start_at, period, threshold, "
     "account_key, budget_usd, spent_usd, consumption_pct, crossed_at_utc, "
     "alerted_at) WHERE vendor = 'claude' AND alerted_at IS NOT NULL"),
    ("projected_milestones",
     ("week_start_at", "period", "metric", "threshold", "account_key",
      "projected_value", "denominator", "crossed_at_utc", "alerted_at"),
     "CREATE INDEX IF NOT EXISTS idx_projected_milestones_alert_digest "
     "ON projected_milestones(week_start_at, period, metric, threshold, "
     "account_key, projected_value, denominator, crossed_at_utc, alerted_at) "
     "WHERE metric <> 'codex_budget_usd' AND alerted_at IS NOT NULL"),
    ("project_budget_milestones",
     ("week_start_at", "project_key", "threshold", "account_key",
      "budget_usd", "spent_usd", "consumption_pct", "crossed_at_utc",
      "alerted_at"),
     "CREATE INDEX IF NOT EXISTS idx_project_budget_milestones_alert_digest "
     "ON project_budget_milestones(week_start_at, project_key, threshold, "
     "account_key, budget_usd, spent_usd, consumption_pct, crossed_at_utc, "
     "alerted_at) WHERE alerted_at IS NOT NULL"),
    ("weekly_usage_snapshots",
     ("week_start_at", "week_end_at", "week_start_date", "account_key",
      "weekly_observation_held", "captured_at_utc"),
     "CREATE INDEX IF NOT EXISTS idx_usage_week_boundary_group "
     "ON weekly_usage_snapshots(week_start_at, week_end_at, week_start_date, "
     "account_key, weekly_observation_held, captured_at_utc) "
     "WHERE week_start_at IS NOT NULL AND week_end_at IS NOT NULL"),
    ("weekly_usage_snapshots",
     ("week_start_date", "week_end_date", "account_key",
      "weekly_observation_held", "captured_at_utc"),
     "CREATE INDEX IF NOT EXISTS idx_usage_week_date_group "
     "ON weekly_usage_snapshots(week_start_date, week_end_date, account_key, "
     "weekly_observation_held, captured_at_utc)"),
    # Amendment 1 (binding Codex answer `c901-design-2`): the recurring history
    # reads the #901 plan guard escalated. Item 2: `_load_codex_cycles` orders
    # every weekly block of the active roots by reset; the partial predicate
    # deliberately keeps orphaned rows so `include_orphaned=True` streams too.
    # Amendment 1b widened it past the reset second: `_canonicalize_codex_
    # cluster` keeps the first maximal member, so the order of rows tied on one
    # second is observable, and the trailing columns make it explicit. The
    # table's UNIQUE constraint makes them unique within the population.
    # Amendment 1c (`c901-design-3`): the legacy plan fed its sorter in two
    # different orders. A read of two or more roots scanned
    # `idx_quota_blocks_active` (ties by root, account, orphaned_at, limit,
    # slot, reset spelling); a read of exactly one root seeked the UNIQUE
    # autoindex (the same order without orphaned_at). The first index below
    # serves the multi-root read, the second the single-root read, each in its
    # legacy tie order.
    ("quota_window_blocks",
     ("source", "window_minutes", "resets_at_utc", "source_root_key",
      "account_key", "orphaned_at", "logical_limit_key", "observed_slot"),
     "CREATE INDEX IF NOT EXISTS idx_quota_blocks_weekly_reset_order "
     "ON quota_window_blocks(unixepoch(resets_at_utc) DESC, "
     "source_root_key ASC, account_key ASC, orphaned_at ASC, "
     "logical_limit_key ASC, observed_slot ASC, resets_at_utc ASC) "
     "WHERE source='codex' AND window_minutes=10080"),
    ("quota_window_blocks",
     ("source", "window_minutes", "resets_at_utc", "source_root_key",
      "account_key", "logical_limit_key", "observed_slot"),
     "CREATE INDEX IF NOT EXISTS idx_quota_blocks_weekly_single_root_order "
     "ON quota_window_blocks(unixepoch(resets_at_utc) DESC, "
     "source_root_key ASC, account_key ASC, "
     "logical_limit_key ASC, observed_slot ASC, resets_at_utc ASC) "
     "WHERE source='codex' AND window_minutes=10080"),
    # Item 3: `_navigable_claude_refs` de-duplicates every milestone week; a
    # full index, because the alert digest index cannot see unalerted rows.
    ("percent_milestones", ("week_start_date",),
     "CREATE INDEX IF NOT EXISTS idx_percent_milestones_week_date "
     "ON percent_milestones(week_start_date ASC)"),
    # Item 4: built when `_historic_root_keys` read the complete relations;
    # since #1245 it seeks one root at a time.
    ("quota_percent_milestones", ("source_root_key",),
     "CREATE INDEX IF NOT EXISTS idx_quota_milestones_root "
     "ON quota_percent_milestones(source_root_key ASC)"),
    ("quota_threshold_events", ("source_root_key",),
     "CREATE INDEX IF NOT EXISTS idx_quota_threshold_events_root "
     "ON quota_threshold_events(source_root_key ASC)"),
    # Item 5 (and item 4's quota_window_blocks leg): one root's distinct
    # (group key, group digest) pairs stream after three equality columns.
    ("quota_window_blocks",
     ("source_root_key", "source", "orphaned_at", "physical_group_key",
      "physical_group_digest"),
     "CREATE INDEX IF NOT EXISTS idx_quota_blocks_root_group_pairs "
     "ON quota_window_blocks(source_root_key ASC, source ASC, orphaned_at ASC, "
     "physical_group_key ASC, physical_group_digest ASC)"),
    # Items 6 and 7: the WeekRef reset-event applier and
    # `in_place_cut_instants` read every event in the chokepoint's order.
    ("week_reset_events", ("effective_reset_at_utc", "id"),
     "CREATE INDEX IF NOT EXISTS idx_week_reset_events_effective_order "
     "ON week_reset_events(unixepoch(effective_reset_at_utc) DESC, id DESC)"),
    # Item 9: `_compute_subscription_weeks` scans representative rows in
    # (minimum start, date) order and picks and aggregates each date's
    # qualifying population. The order index's predicate omits the answer's
    # `week_start_date IS NOT NULL`: the column is NOT NULL, so SQLite drops
    # that term from the outer scan's WHERE and then cannot prove the partial
    # index usable ("no query solution" under INDEXED BY, measured). The
    # indexed population is identical. The pick index keeps the term, because
    # every lookup through it carries a date equality that implies it.
    ("weekly_usage_snapshots",
     ("week_start_at", "week_end_at", "week_start_date"),
     "CREATE INDEX IF NOT EXISTS idx_usage_subscription_anchor_order "
     "ON weekly_usage_snapshots(week_start_at ASC, week_start_date ASC) "
     "WHERE week_start_at IS NOT NULL AND week_end_at IS NOT NULL"),
    ("weekly_usage_snapshots",
     ("week_start_date", "week_start_at", "week_end_at", "id"),
     "CREATE INDEX IF NOT EXISTS idx_usage_subscription_anchor_pick "
     "ON weekly_usage_snapshots(week_start_date ASC, week_start_at ASC, id ASC) "
     "WHERE week_start_at IS NOT NULL AND week_end_at IS NOT NULL "
     "AND week_start_date IS NOT NULL"),
)


def _apply_stats_read_indexes(conn: sqlite3.Connection) -> None:
    """Create each #901 read index whose table and columns exist (epoch 1017).

    ``open_db`` calls this twice: beside the quota projection schema, and
    again after the stats migration dispatcher, because a legacy store being
    cut over gains one indexed column (``reset_event_id``, migration 005) only
    from the dispatcher. Every statement is IF NOT EXISTS, so the second call
    creates exactly what the first had to skip, and an index is never attempted
    over a column that is not there yet.
    """
    for table, required, statement in _STATS_READ_INDEX_DDL:
        columns = {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM pragma_table_info(?)", (table,))
        }
        if set(required) <= columns:
            conn.execute(statement)


class _OldStatsEpoch(Exception):
    """`open_db` found the live store at another epoch and closed it (#1270)."""


def open_db(*, _target_path=None) -> sqlite3.Connection:
    # ``_target_path`` (internal, keyword-only) builds/opens the stats index at
    # an ALTERNATE path instead of the module-global ``DB_PATH`` — the seam
    # ``rebuild_stats_index`` uses to materialize a FRESH schema'd index at a
    # scratch/target path without rebinding the global (thread-safe: no other
    # caller's ``open_db()`` is affected). Every existing call passes nothing and
    # is byte-identical (spec §5.4 rebuild / §6.3 heal). ``None`` -> ``DB_PATH``.
    db_path = pathlib.Path(_target_path) if _target_path is not None else DB_PATH
    c = _cctally()
    # Spec §2.6 carve-out: open_db reaches the migration framework
    # (lives in _cctally_db + bin/cctally). Direct imports would
    # create a cycle (_cctally_db imports kernel from this module).
    # Local-binding via the call-time accessor preserves byte-stable
    # behavior with the reach list explicit at the top of the function.
    # Enforced by tests/test_kernel_extraction_invariants.py
    # test_core_accessor_use_is_bounded (lands in I2).
    add_column_if_missing = c.add_column_if_missing
    _canonical_5h_window_key = c._canonical_5h_window_key
    _backfill_week_reset_events = c._backfill_week_reset_events
    _backfill_five_hour_blocks = c._backfill_five_hour_blocks
    _run_pending_migrations = c._run_pending_migrations
    _STATS_MIGRATIONS = c._STATS_MIGRATIONS
    _log_migration_error = c._log_migration_error
    _clear_migration_error_log_entries = c._clear_migration_error_log_entries
    _reconcile_durable_applied_migration_errors = (
        c._reconcile_durable_applied_migration_errors
    )
    _is_sqlite_busy_error = c._is_sqlite_busy_error
    StatsDbBusyError = c.StatsDbBusyError

    def _raise_if_busy(_conn, _exc):
        """#1199: a lock another connection outlasted this open's wait with is
        not corruption: no heal and no repair advice. Closes ``_conn``."""
        if _is_sqlite_busy_error(_exc):
            _conn.close()
            raise StatsDbBusyError() from _exc

    @contextlib.contextmanager
    def _live_busy_boundary(_conn):
        """`_raise_if_busy` over the live open's epoch read and
        reconciliation, which run after the corruption probe."""
        try:
            yield
        except sqlite3.OperationalError as _exc:
            if _target_path is None:
                _raise_if_busy(_conn, _exc)
            raise

    @contextlib.contextmanager
    def _deferring_old_epoch():
        """Hand a store that turned out to be at another epoch to the rebuild
        worker, with the open-time guard released (#1270)."""
        try:
            yield
        except _OldStatsEpoch:
            require_capability("LAUNCH", entry="open_db")
            outcome = _cctally_store.defer_stats_epoch_rebuild()
            raise c.StatsEpochRebuildDeferred(outcome) from None

    def _reconcile_incomplete_quota_projection(_conn):
        """#496 S5b §4.7's open-time gate, reached only on the steady-state path.

        A rebuild that published a valid index over a cache with an uncovered
        remainder durably marks its quota projection incomplete, and every
        projection read is then gated. Some open has to be able to resume that
        recovery, or the gate never lifts. Everything past the flag probe lives
        in `_cctally_journal`, which owns the recovery leg and the lock order;
        the reach is call-time for the same reason the opener policy's is.

        ARMED PROCESSES ONLY. The resumption reads the whole journal, and this
        function is reached by `cctally statusline` and by every hook tick. An
        unarmed process returns here, before the `_cctally_journal` import — so
        an interactive render pays neither the import nor the read. See
        `enable_quota_projection_reconciliation`.

        Any failure is swallowed. This runs on the hot open path, and a
        reconciliation that cannot proceed must leave the flag set — the
        fail-closed direction — rather than fail an unrelated command.
        """
        if not QUOTA_PROJECTION_RECONCILE_ENABLED:
            return
        try:
            import importlib as _il
            _il.import_module(
                "_cctally_journal").reconcile_incomplete_quota_projection(_conn)
        except Exception:
            return
    # Unified opener policy (spec §6.1). Call-time import so the shared PRAGMA
    # policy applies without a module-load cycle (_cctally_store imports this
    # module). Routed through importlib.import_module rather than a bare
    # `import _cctally_store` statement so core stays a static IMPORT leaf
    # (tests/test_kernel_extraction_invariants.py::test_core_imports_no_siblings):
    # the leaf rule guards against module-LOAD cycles, and a call-time reach
    # inside open_db() creates none — but the guard's regex matches any
    # `import _cctally_*` statement, so the deliberate call-time reach uses the
    # importlib form (still a recognized runtime-loader edge for the package
    # closure test). stats keeps its own schema-apply until Task 9 flips it to
    # the epoch gate — this task only routes the PRAGMAs through the shared table.
    import importlib
    _cctally_store = importlib.import_module("_cctally_store")

    # #787 spec 5.1: the full opener checks its capability per branch. The
    # branch is classified effect-free here, before `ensure_dirs()` or any
    # connect, so a refused open leaves no file effect; each branch below
    # re-checks in this frame. With no authority established (landing parts
    # 1-2) the classification is skipped and nothing changes.
    _branch_cap = full_open_branch_capability(
        "stats", db_path, head=STATS_INDEX_EPOCH,
        recovery_paths=lambda: (
            _cctally_store._stats_repair_marker(db_path),
            importlib.import_module("_cctally_db")._quarantine_pending_path(
                db_path),
            _cctally_store._stats_publication_marker(db_path),
            *_cctally_store._stats_rebuild_artifact_bases(db_path),
        ),
    )
    if _branch_cap is not None:
        require_capability(_branch_cap, entry="open_db")

    # Alternate targets are private scratch indexes. A rederive preview may
    # open one while the live data directory has never had a logs/ directory;
    # creating that directory would violate the preview's zero-write contract.
    if _target_path is None:
        ensure_dirs()
    # #453: probe the live index before the maintenance-shared opener. During
    # a large detached rebuild that opener can wait for its bounded 5-second
    # guard; a statusline arriving mid-replay would otherwise pay that delay
    # (and can reach more than one stats opener in a single render). The probe
    # reads only the fixed user_version field in the main-file header, through
    # a transient `immutable=1` connection outside the maintenance opener fence
    # (no lock, no journal read, no sidecar) and, only for a file SQLite
    # rejects, a 64-byte AD19 child; it never raw-opens stats.db in-process,
    # which would drop this process's SQLite locks (#1100). Missing, invalid-
    # header and legacy indexes retain their established guarded-open paths.
    # The post-open epoch gate below remains a race-closing defense if the
    # version changes after this probe.
    if (
        _target_path is None
        and _cctally_store.stats_epoch_enabled()
        and _cctally_store.stats_epoch_rebuild_pending(db_path)
    ):
        require_capability("LAUNCH", entry="open_db")
        # #1220: a repair marker or a pending record blocks the worker too,
        # so a deferral beside one would never end.
        importlib.import_module("_cctally_db").refuse_active_stats_controls(
            db_path)
        outcome = _cctally_store.defer_stats_epoch_rebuild()
        raise c.StatsEpochRebuildDeferred(outcome)
    # #386: the opener half of the physical-replacement protocol. This replaces
    # three bare `repair_marker.exists()` checks around an unguarded connect —
    # which observed no quarantine-pending record and held no maintenance lock,
    # so a destructive maintenance path could publish its record, scan for
    # handles, and still be raced by an opener arriving before the first rename.
    # The guarded opener holds maintenance-SHARED across the marker/pending
    # checks AND the connect. Scratch (`_target_path`) opens keep the old
    # marker-only behaviour; see `_cctally_store.stats_open_guarded`.
    conn = _cctally_store.stats_open_guarded(db_path)
    conn.row_factory = sqlite3.Row
    # #279 S1 F4: probe connect + initial PRAGMAs so a corrupt stats.db
    # surfaces as a one-line diagnosis + staged exit 3 instead of a raw
    # traceback. With retained journal data stats.db is a disposable index and
    # the heal hook below rebuilds it; the guided error is for the pre-cutover
    # install with no retained journal data, whose stats.db may be the only
    # copy of its recorded history and is therefore never auto-recreated.
    # The catch boundary is DELIBERATELY narrow — ONLY the
    # connect/PRAGMA/probe below. The DDL + `_run_pending_migrations` region
    # further down is NOT wrapped: migration-handler failures have their own
    # logging/suppression contract and must not be mislabeled as corruption
    # (corruption that only surfaces mid-DDL stays a raw error; the probe
    # catches the common case).
    try:
        # §6.1 PRAGMA policy via the shared table (stats: DELETE / FULL /
        # busy_timeout 15000 / journal_size_limit 16 MiB / auto_vacuum unset).
        # #297: busy_timeout 15000 lets a writer wait out a slow-but-normal sync
        # (>5 s) instead of erroring "database is locked". The corruption probe
        # (SELECT 1) stays here inside the narrow
        # StatsDbCorruptError boundary.
        _cctally_store.apply_policy(conn, "stats")
        conn.execute("SELECT 1").fetchone()
        # §9.2 (#496 S6 F23). AFTER `apply_policy`, so any rollback journal
        # materialized during the transition is included in family hardening.
        _cctally_store._harden_stats_family(db_path)
    except sqlite3.DatabaseError as exc:
        _raise_if_busy(conn, exc)
        try:
            conn.close()
        except Exception:
            pass
        # Classifier-gated corruption auto-heal (spec §6.3, Task 8). On a
        # POSITIVELY classified corruption of the REAL stats index (never a
        # ``_target_path`` rebuild build — that path is disarmed to avoid
        # recursion), hand off to the store's HEAL_HOOK: it re-checks under the
        # maintenance lock, writes the forensics bundle FIRST, builds and
        # validates a fresh index while the damaged family remains in place,
        # then preserves that family and atomically publishes the replacement.
        # A single retry of the connect+probe then runs against the fresh index;
        # a second failure surfaces loudly. HEAL returns False (declined) for a
        # non-corruption ``DatabaseError`` (disk-full, permissions), the
        # dev-checkout-on-prod guard, or when a concurrent healer already fixed
        # it — all of which fall through to the original guided
        # StatsDbCorruptError so the manual path still applies.
        heal = getattr(_cctally_store, "HEAL_HOOK", None)
        heal_enabled = (
            os.environ.get("CCTALLY_TEST_DISABLE_STATS_AUTO_HEAL") != "1"
        )
        if _target_path is None and heal is not None and heal_enabled:
            require_capability("MAINTENANCE", entry="open_db")
        if (
            _target_path is None
            and heal is not None
            and heal_enabled
            and heal("stats", exc)
        ):
            # #386: the post-heal retry is an opener too. The heal released the
            # maintenance lock before returning, so another maintenance path can
            # legitimately own the family by now.
            conn = _cctally_store.stats_open_guarded(db_path)
            conn.row_factory = sqlite3.Row
            try:
                _cctally_store.apply_policy(conn, "stats")
                conn.execute("SELECT 1").fetchone()
                _cctally_store._harden_stats_family(db_path)
            except sqlite3.DatabaseError as exc2:
                _raise_if_busy(conn, exc2)
                try:
                    conn.close()
                except Exception:
                    pass
                raise c.StatsDbCorruptError(
                    f"stats.db is still unreadable after an auto-heal rebuild "
                    f"({exc2}). path: {db_path}. The damaged original was "
                    "quarantined under quarantine/ with a forensics bundle in "
                    "logs/. This is not expected — please report it."
                ) from exc2
        else:
            raise c.StatsDbCorruptError(
                f"stats.db appears corrupt or unreadable ({exc}). path: {db_path}. "
                "When journal data is retained for this install, stats.db is a "
                "disposable index and `cctally db rebuild --db stats` rebuilds "
                "it from the journal, losing nothing. On a pre-cutover install "
                "with no retained journal data it may be the only copy of your "
                "recorded history, so it is never auto-recreated: run `cctally "
                "db repair --db stats --yes`, which preserves the corrupt "
                "original before replacing anything. Do not copy, restore, or "
                "move the live DB by hand."
            ) from exc

    # ── stats.db epoch gate / in-place cutover (DB journal redesign §7.1/§8) ──
    # The epoch machinery engages ONLY against the FROZEN production stats
    # registry (len(_STATS_MIGRATIONS) == LEGACY_STATS_HEAD); under
    # CCTALLY_MIGRATION_TEST_MODE the injected 14th stats migration lifts the
    # count and disables it, so the migration-framework harness keeps exercising
    # the legacy dispatcher path with no cutover.
    _epoch_engaged = _cctally_store.stats_epoch_enabled()
    if _epoch_engaged:
        with _live_busy_boundary(conn):
            _uv = conn.execute("PRAGMA user_version").fetchone()[0]
        if _uv == STATS_INDEX_EPOCH:
            # STEADY STATE — zero schema work (spec §6.2/§7.1). Applies to a
            # ``_target_path`` open too: a rebuilt/scratch index is stamped at the
            # epoch, so opening it must be a pure connect + PRAGMA + version read.
            # Only the live path owns the live migration-error sentinel: a
            # scratch rebuild must not clear it before validated publication.
            with _deferring_old_epoch(), _live_busy_boundary(conn):
                # #1270: releases before this one converted a store from
                # before accounts in place, under the current epoch.
                if (_target_path is None and
                        _cctally_store.stats_index_predates_accounts(conn)):
                    try:
                        answer = _cctally_store.retire_pre_account_index()
                    except BaseException:
                        conn.close()
                        raise
                    if answer == "retired":
                        conn.close()
                        raise _OldStatsEpoch
                if _target_path is None:
                    _reconcile_durable_applied_migration_errors(
                        conn, _STATS_MIGRATIONS, "stats.db"
                    )
                    _reconcile_incomplete_quota_projection(conn)
                # #1050 §4.3: a `current` store costs two reads and no lock;
                # an index published by an older binary (or never installed)
                # gets its content-revision objects here, without an epoch
                # bump.
                _ensure_stats_content_revision(
                    conn, live=_target_path is None)
            require_capability("WRITE", entry="open_db")
            return conn
        if _target_path is None:
            if _uv > LEGACY_STATS_HEAD:
                # Neither legacy (<=13) nor the current epoch — a future epoch or
                # a stray value. Ordinary live callers must not pay whole-journal
                # replay inline or read the schema-incompatible old index. Hand
                # the existing synchronous resolver to its dedicated worker and
                # fail promptly; explicit maintenance and the worker itself call
                # that resolver directly. Corruption/legacy paths stay disjoint.
                conn.close()
                require_capability("LAUNCH", entry="open_db")
                outcome = _cctally_store.defer_stats_epoch_rebuild()
                raise c.StatsEpochRebuildDeferred(outcome)
            # _uv <= LEGACY_STATS_HEAD → a pre-journal install: cut over below. A
            # dev/worktree binary must REFUSE to cut over a DB in the real prod
            # dir (mirrors #146 — the epoch stamp would brick the installed
            # release via DowngradeDetected). Leave the DB untouched; exit like
            # ProdMigrationRefused.
            if _cctally_store.would_block_prod_stats_cutover(db_path):
                conn.close()
                raise c.ProdMigrationRefused("stats.db", "cutover→epoch")
        # else: a ``_target_path`` build below LEGACY_STATS_HEAD (a fresh scratch
        # index) — fall through to the schema apply; the final block stamps the
        # epoch directly (no cutover export).

    # §6.2 one-shot backfill gate (Task 8). Read the ``stats_open_fixups`` marker
    # ONCE, right after the corruption probe. When True (the marker is stamped at
    # the binary's current fixup version) the three self-extinguishing open-time
    # backfills below — five_hour_window_key backfill, quota-projection schema,
    # historical five_hour_blocks rollup — plus their probe SELECTs are skipped
    # entirely, so the steady-state open does ZERO backfill work. Fresh / pre-gate
    # DBs read False, run all three once, and re-stamp the marker at the end. The
    # surrounding schema apply (CREATE TABLE IF NOT EXISTS / add_column_if_missing
    # / dispatcher) still runs every open — Task 9 folds THAT under the
    # STATS_INDEX_EPOCH gate; this task only removes the recurring backfill cost.
    # ── #386: the OPEN-TIME MUTATION REGIME (spec §3.1 second clause) ──
    # Everything below mutates stats.db: the full schema DDL, the quota
    # projection schema, the migration dispatcher, two backfills, the fixups
    # marker and the in-place cutover. Before #386 it ran under NO lock,
    # reachable from any of the 57 production `open_db` call sites — so two
    # commands racing a first open, an upgrade or a cutover both ran DDL on
    # the same file. The guard takes `stats.db.maintenance.lock` EXCLUSIVE
    # (re-entrant: the common case arrives from a caller that already holds
    # it) and enters the sanctioned write scope the authorizer checks.
    #
    # It is BELOW the epoch gate deliberately: the steady-state open returns
    # at `_uv == STATS_INDEX_EPOCH` above and never reaches here, so the hot
    # path takes no exclusive lock at all.
    require_capability("STARTUP", entry="open_db")
    with _deferring_old_epoch(), _cctally_store.stats_open_time_guard(
            live=_target_path is None):
        # Another opener can win the exclusive guard after this connection's
        # pre-lock epoch read, initialize/cut over the index, and stamp the
        # current epoch while this opener waits. Recheck under the guard before
        # acting on that stale legacy/fresh decision; otherwise the loser enters
        # the frozen migration dispatcher with user_version=1006 and reports a
        # false downgrade against legacy head 13.
        # #1199: the winner's writer may hold the index this recheck meets.
        if _epoch_engaged:
            with _live_busy_boundary(conn):
                _uv = conn.execute("PRAGMA user_version").fetchone()[0]
                # #1270: the winner converted a store from before accounts.
                if _target_path is None and _uv > LEGACY_STATS_HEAD \
                        and _uv != STATS_INDEX_EPOCH:
                    conn.close()
                    raise _OldStatsEpoch
                if _uv == STATS_INDEX_EPOCH:
                    if _target_path is None:
                        _reconcile_durable_applied_migration_errors(
                            conn, _STATS_MIGRATIONS, "stats.db"
                        )
                    _ensure_stats_content_revision(
                        conn, live=_target_path is None)
                    return conn
        # PR-3: everything below is pending schema, migration or cutover work;
        # it sorts under FILE, and the writer temp store is selected again
        # before the connection is returned.
        _cctally_store.apply_schema_work_temp_store(conn)
        _fixups_current = _cctally_store.stats_open_fixups_current(conn)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_usage_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at_utc TEXT NOT NULL,
                week_start_date TEXT NOT NULL,
                week_end_date TEXT NOT NULL,
                week_start_at TEXT,
                week_end_at TEXT,
                weekly_percent REAL NOT NULL,
                page_url TEXT,
                source TEXT NOT NULL DEFAULT 'userscript',
                payload_json TEXT NOT NULL,
                account_key TEXT NOT NULL DEFAULT 'unattributed',
                weekly_observation_held INTEGER NOT NULL DEFAULT 0
                    CHECK (weekly_observation_held IN (0, 1))
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_usage_week_time
            ON weekly_usage_snapshots(week_start_date, captured_at_utc DESC, id DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_cost_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at_utc TEXT NOT NULL,
                week_start_date TEXT NOT NULL,
                week_end_date TEXT NOT NULL,
                week_start_at TEXT,
                week_end_at TEXT,
                range_start_iso TEXT,
                range_end_iso TEXT,
                cost_usd REAL NOT NULL,
                source TEXT NOT NULL DEFAULT 'cctally-range-cost',
                mode TEXT NOT NULL DEFAULT 'auto',
                project TEXT,
                account_key TEXT NOT NULL DEFAULT 'unattributed'
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_cost_week_time
            ON weekly_cost_snapshots(week_start_date, captured_at_utc DESC, id DESC)
            """
        )

        add_column_if_missing(conn, "weekly_usage_snapshots", "week_start_at", "TEXT")
        add_column_if_missing(conn, "weekly_usage_snapshots", "week_end_at", "TEXT")
        # account_key (#341): the account dimension rides the STATS_INDEX_EPOCH bump
        # (a fresh rebuild carries it via the CREATE TABLE above); this backstop keeps
        # an already-1001 DB that predates the column consistent. DEFAULT
        # 'unattributed' — every production writer passes the key explicitly (rev 4.1
        # defensive-backstop rule), enforced by the structural writer-audit test.
        add_column_if_missing(
            conn, "weekly_usage_snapshots", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")
        # weekly_observation_held (#769 S11, issue #824): the provenance flag
        # rides the STATS_INDEX_EPOCH 1015 bump, so a fresh rebuild carries it
        # via the CREATE TABLE above. This backstop keeps an already-1015 index
        # that predates the column consistent, and covers the interval between
        # a new binary's first open of an epoch-1014 store and the background
        # rebuild that resolves the mismatch. Every production writer passes the
        # flag explicitly; the DEFAULT 0 is the rev-4.1 defensive backstop and
        # is also the correct value for every row written before the column
        # existed, because those rows are all genuine weekly observations.
        add_column_if_missing(
            conn, "weekly_usage_snapshots", "weekly_observation_held",
            "INTEGER NOT NULL DEFAULT 0 "
            "CHECK (weekly_observation_held IN (0, 1))")
        add_column_if_missing(conn, "weekly_usage_snapshots", "five_hour_percent", "REAL")
        add_column_if_missing(conn, "weekly_usage_snapshots", "five_hour_resets_at", "TEXT")
        # five_hour_window_key — canonical (10-min-floored epoch) key for
        # jitter-tolerant equality. Anthropic's status-line API jitters
        # rate_limits.5h.resets_at by ~seconds within the same physical 5h
        # window; joining on the raw ISO string treats each jittered fetch as
        # a new window, escaping the monotonic clamp at cmd_record_usage.
        # Backfill is RESUMABLE: Python's sqlite3 auto-commits DDL,
        # so a process killed mid-loop would leave the column added with NULL
        # keys for unprocessed rows. The gating below detects that partial
        # state on the next open_db() call (`five_hour_resets_at IS NOT NULL
        # AND five_hour_window_key IS NULL`) and completes the backfill, so
        # the original Bug B can't silently re-emerge for half-migrated rows.
        needs_5h_key_backfill = add_column_if_missing(
            conn, "weekly_usage_snapshots", "five_hour_window_key", "INTEGER"
        )
        # §6.2 backfill gate (Task 8): the resumable-partial probe + the backfill
        # loop are open-time backfill work — skipped once the fixups marker is
        # stamped. (The `add_column_if_missing` above is schema apply, Task 9's.)
        if not _fixups_current:
            if not needs_5h_key_backfill and conn.execute(
                "SELECT 1 FROM weekly_usage_snapshots "
                "WHERE five_hour_resets_at IS NOT NULL "
                "  AND five_hour_window_key IS NULL "
                "LIMIT 1"
            ).fetchone() is not None:
                needs_5h_key_backfill = True
        else:
            needs_5h_key_backfill = False

        if needs_5h_key_backfill:
            backfill_rows = conn.execute(
                "SELECT id, five_hour_resets_at FROM weekly_usage_snapshots "
                "WHERE five_hour_resets_at IS NOT NULL "
                "  AND five_hour_window_key IS NULL"
            ).fetchall()
            for row in backfill_rows:
                try:
                    iso = row[1]
                    d = parse_iso_datetime(iso, "five_hour_resets_at backfill")
                    epoch = int(d.timestamp())
                    key = _canonical_5h_window_key(epoch)
                    conn.execute(
                        "UPDATE weekly_usage_snapshots "
                        "SET five_hour_window_key = ? WHERE id = ?",
                        (key, row[0]),
                    )
                except (ValueError, TypeError) as exc:
                    eprint(f"[migration] skipped row {row[0]}: {exc}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_weekly_usage_snapshots_5h_window_key "
                "ON weekly_usage_snapshots(five_hour_window_key)"
            )
            conn.commit()

        add_column_if_missing(conn, "weekly_cost_snapshots", "week_start_at", "TEXT")
        add_column_if_missing(conn, "weekly_cost_snapshots", "week_end_at", "TEXT")
        add_column_if_missing(conn, "weekly_cost_snapshots", "range_start_iso", "TEXT")
        add_column_if_missing(conn, "weekly_cost_snapshots", "range_end_iso", "TEXT")
        add_column_if_missing(
            conn, "weekly_cost_snapshots", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_usage_week_start_at_time
            ON weekly_usage_snapshots(week_start_at, captured_at_utc DESC, id DESC)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_cost_week_start_at_time
            ON weekly_cost_snapshots(week_start_at, captured_at_utc DESC, id DESC)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS percent_milestones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                captured_at_utc TEXT NOT NULL,
                week_start_date TEXT NOT NULL,
                week_end_date TEXT NOT NULL,
                week_start_at TEXT,
                week_end_at TEXT,
                percent_threshold INTEGER NOT NULL,
                cumulative_cost_usd REAL NOT NULL,
                marginal_cost_usd REAL,
                usage_snapshot_id INTEGER NOT NULL,
                cost_snapshot_id INTEGER NOT NULL,
                reset_event_id INTEGER NOT NULL DEFAULT 0,
                account_key TEXT NOT NULL DEFAULT 'unattributed',
                UNIQUE(account_key, week_start_date, percent_threshold, reset_event_id)
            )
            """
        )

        add_column_if_missing(conn, "percent_milestones", "five_hour_percent_at_crossing", "REAL")
        add_column_if_missing(
            conn, "percent_milestones", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")
        # reset_event_id: segment column added by migration 005. Fresh-install
        # DBs get it via the live CREATE TABLE above + the dispatcher
        # fast-stamps the migration. Existing pre-005 DBs trip the migration's
        # rename-recreate-copy idiom (handler in _cctally_db.py); the handler's
        # fast-path probe stamps the marker when the column is already present
        # (covers the corner case where a partially-upgraded DB has the column
        # but not the new UNIQUE — re-run is safe).

        # alerted_at: populated by the alert-dispatch path when a milestone-INSERT
        # row's threshold matches the user's configured alerts.weekly_thresholds /
        # alerts.five_hour_thresholds (and alerts.enabled is true). NULL means
        # "alerts were disabled at the moment of crossing OR the threshold wasn't
        # in the configured list" — never "alert delivery failed" (dispatch is
        # best-effort and write-once forward-only). The matching ALTER for
        # `five_hour_milestones` lives right after that table's CREATE block
        # below, since the table doesn't exist yet at this point in `open_db()`.
        add_column_if_missing(conn, "percent_milestones", "alerted_at", "TEXT")

        # Mid-week reset events: when Anthropic advances `rate_limits.seven_day.
        # resets_at` before the previously-declared reset actually fires (i.e.,
        # gives the user a fresh weekly window before the old one naturally
        # expired), we record one row here so display + cost layers can treat
        # the effective reset moment as the old week's end AND the new week's
        # start — preventing the API's -7d-derived new week from overlapping
        # the old week. Inserted by cmd_record_usage on detection; read by
        # _apply_reset_events_to_weekrefs and the cost live-recompute path.
        # #750 S3 §1.1: identity is DUAL-SHAPED, carried by the two partial
        # unique indexes below rather than by a table-level UNIQUE. A row that
        # names its originating observation is unique on
        # `(account_key, origin_observation_id)`; a legacy row with no origin
        # keeps the old `(account_key, old_week_end_at, new_week_end_at)`
        # tuple. One index cannot express both, and a single index over the
        # tuple would refuse a second genuine reset that happens to share a
        # boundary pair with the first.
        # `observed_pre_credit_pct` is a RETAINED NON-INPUT (#761 residual 4,
        # decision D2). The STORED COLUMN records what the pre-credit reading
        # was and arms nothing: no read path branches on it, and the clamp floor
        # that does arm behaviour lives in `weekly_credit_floors`. It is kept,
        # with its journal payload field, because removing either would break
        # journal compatibility for no gain, and because it is the only record
        # of the baseline a historical reset was measured against.
        #
        # Do not confuse it with the LIVE FUNCTION ARGUMENT of the same name.
        # `_fire_in_place_credit(..., observed_pre_credit_pct=...)` is a real
        # input: it is the band the stale-replica DELETE and its two doomed
        # captures select on (`_stale_replica_band_sql`). The argument decides
        # which rows are removed; the column decides nothing.
        #
        # This note stays OUTSIDE the SQL. SQLite retains a `CREATE TABLE`
        # statement verbatim in `sqlite_master.sql`, and `_REBUILD_SCHEMA_
        # FINGERPRINT` digests that text, so an inline `--` comment here fails
        # every rebuild with a schema definition mismatch.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS week_reset_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                detected_at_utc        TEXT NOT NULL,
                old_week_end_at        TEXT NOT NULL,
                new_week_end_at        TEXT NOT NULL,
                effective_reset_at_utc TEXT NOT NULL,
                observed_pre_credit_pct REAL,
                account_key TEXT NOT NULL DEFAULT 'unattributed',
                origin_observation_id TEXT
            )
            """
        )
        add_column_if_missing(
            conn, "week_reset_events", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")
        add_column_if_missing(
            conn, "week_reset_events", "origin_observation_id", "TEXT")
        # #750 S3 §1.7. A pre-journal store's `week_reset_events` was created
        # with a table-level UNIQUE that epoch 1013 retires, and
        # `CREATE TABLE IF NOT EXISTS` cannot change an existing table. Left in
        # place it survives the cutover and keeps refusing a legitimate second
        # in-place credit — the very refusal this session removes. Rebuild the
        # one table into the current shape, preserving row ids, BEFORE the two
        # partial indexes are created (a DROP TABLE takes its indexes with it)
        # and before the backfill runs.
        _rebuild_retired_week_reset_uniqueness(conn)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_week_reset_events_origin "
            "ON week_reset_events(account_key, origin_observation_id) "
            "WHERE origin_observation_id IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_week_reset_events_legacy_tuple "
            "ON week_reset_events(account_key, old_week_end_at, "
            "new_week_end_at) WHERE origin_observation_id IS NULL"
        )
        # #750 S3 §1.3: the transactional replacement for the filesystem
        # reset-to-zero marker. ARM upserts the row, CONFIRM / CLEAR /
        # FIRE_IMMEDIATE delete it, and every mutation commits in the same
        # stats transaction as the journal cursor and the reset event, which is
        # what closes both crash windows the filesystem marker left open. It is
        # disposable operational state rather than journal truth, so an epoch
        # rebuild legitimately loses it: a real reset simply re-arms and
        # confirms one tick later.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_reset_debounce_state (
                account_key               TEXT PRIMARY KEY,
                week_start_date           TEXT NOT NULL,
                week_end_at               TEXT NOT NULL,
                baseline_pct              REAL NOT NULL,
                first_zero_at_utc         TEXT NOT NULL,
                first_zero_observation_id TEXT
            )
            """
        )
        # #769 S2 §3 epoch 1014: source-local five-hour credit confirmation
        # state. One row per `(account_key, five_hour_window_key, source)`.
        #
        # `baseline_pct` is that contributor's own running maximum inside the
        # window, held raw — never read back from `weekly_usage_snapshots`,
        # whose five-hour percent is MAX-clamped at write time and therefore
        # sits downstream of the defect this table exists to remove.
        #
        # The four `pending_*` columns are the armed descent, and they are
        # nullable together: `pending_low_pct IS NOT NULL` is the armed
        # predicate. `pending_observation_id` is the arming observation's raw
        # journal id, so a byte-identical replay of that line cannot confirm
        # itself; `pending_at_utc` is the arming tick's detection clock, which
        # becomes the credit's effective instant on confirm.
        #
        # Disposable operational state, like `weekly_reset_debounce_state`
        # above: a rebuild legitimately loses it, and the cold-start
        # consequence is stated at `_read_five_hour_source_state` in
        # `bin/_cctally_record.py`.
        #
        # #797/#823/#840 epoch 1019 (spec 4.9 D11): the four identity columns
        # the five-hour credit generation writes, all NULL until it does.
        # `baseline_observation_id` names the observation that set the
        # baseline; `baseline_generation` / `pending_generation` are the
        # effective five-hour credit generation the baseline and the armed
        # descent were observed under, encoded `"<event_id>@<revision>"` with
        # the no-credit sentinel `"none"`; `pending_position` is the arming
        # observation's logical position. Columns of the CREATE, not an
        # `add_column_if_missing`: an epoch-current open returns before any
        # schema work, so only the epoch's fresh CREATE can carry them.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_credit_confirmation_state (
                account_key             TEXT NOT NULL,
                five_hour_window_key    INTEGER NOT NULL,
                source                  TEXT NOT NULL,
                baseline_pct            REAL NOT NULL,
                pending_low_pct         REAL,
                pending_at_utc          TEXT,
                pending_observation_id  TEXT,
                baseline_observation_id TEXT,
                baseline_generation     TEXT,
                pending_generation      TEXT,
                pending_position        TEXT,
                pending_captured_at_utc TEXT,
                PRIMARY KEY (account_key, five_hour_window_key, source)
            )
            """
        )
        # #797/#823/#840 epoch 1019 (spec 4.3 D8, D9): provider samples. One
        # row per ADMITTED Claude api observation carrying a valid
        # `oauth_request_started_at` (`requested_at_utc`, canonical
        # full-precision UTC, so text order is time order), projected from
        # the RAW record by `_cctally_oauth_samples.project_sample` on every
        # derivation path, independently of the snapshot fold, the five-hour
        # adjustment and credit suppression or retirement. Values are the raw
        # readings, never the MAX-clamped stored ones; `weekly_resets_at_utc`
        # is nearest-hour normalized and `five_hour_window_key` is the
        # authoritative canonical key. Journal truth (rebuilt, never pruned),
        # indexed by account, axis window and `q` for the exact-window read.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS claude_oauth_samples (
                account_key             TEXT NOT NULL,
                observation_id          TEXT NOT NULL,
                requested_at_utc        TEXT NOT NULL,
                captured_at_utc         TEXT NOT NULL,
                weekly_percent          REAL,
                weekly_resets_at_utc    TEXT,
                five_hour_percent       REAL,
                five_hour_resets_at_utc TEXT,
                five_hour_window_key    INTEGER,
                PRIMARY KEY (account_key, observation_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_claude_oauth_samples_weekly "
            "ON claude_oauth_samples "
            "(account_key, weekly_resets_at_utc, requested_at_utc)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_claude_oauth_samples_five_hour "
            "ON claude_oauth_samples "
            "(account_key, five_hour_window_key, requested_at_utc)"
        )
        # The effective reviewed weekly decision per observation (latest
        # `claude_weekly_observation_decision[_v2]` op wins, journal order),
        # projected by that op's fold applier so a sample's weekly
        # eligibility is resolved at read time: `hold` excludes the weekly
        # sample only, a later `accept` restores it.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS claude_weekly_observation_decisions (
                observation_id TEXT PRIMARY KEY,
                disposition    TEXT NOT NULL,
                decision_op_id TEXT NOT NULL
            )
            """
        )
        # #1015 epoch 1022 (spec 5.1): correction-to-fit lineage facts, all
        # journal-truth projections filled identically by live ingest, the
        # scratch replays and both apply-only rebuilds.
        #
        # `claude_weekly_observation_index`: one row per admitted Claude usage
        # observation carrying a weekly reading, projected before snapshot
        # deduplication, the five-hour adjustment, weekly suppression and
        # credit detection, never pruned. `account_key` is the account live
        # ingest reads after the cutover-aware legacy normalization;
        # `captured_at_utc` is canonical full-precision UTC.
        #
        # #1018 twin epoch 1024 (spec 5.1): the record's raw weekly value, its
        # nearest-hour normalized reset (the second-precision spelling of
        # `claude_oauth_samples.weekly_resets_at_utc`, used only for
        # equality), whether it is a genuine weekly reading for this row's
        # account, and whether it may confirm a displayed weekly value
        # (genuine, both values present, captured strictly before the reset,
        # not held by the effective reviewed decision). The partial index
        # covers the one confirmation lookup.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS claude_weekly_observation_index (
                observation_id            TEXT PRIMARY KEY,
                account_key               TEXT NOT NULL,
                captured_at_utc           TEXT NOT NULL,
                weekly_percent            REAL,
                weekly_resets_at_utc      TEXT,
                weekly_reading_genuine    INTEGER NOT NULL DEFAULT 0,
                weekly_freshness_eligible INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_claude_weekly_observation_index_window "
            "ON claude_weekly_observation_index (account_key, captured_at_utc)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS "
            "idx_claude_weekly_observation_index_freshness "
            "ON claude_weekly_observation_index "
            "(account_key, weekly_resets_at_utc, weekly_percent, "
            "captured_at_utc DESC) WHERE weekly_freshness_eligible = 1"
        )
        # Every decision of every reviewed weekly op (not only the latest),
        # with the DECODED disposition: a `weekly_axis_retractions` member is
        # `retract`. Idempotent under the primary key.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS claude_weekly_correction_history (
                decision_op_id TEXT NOT NULL,
                observation_id TEXT NOT NULL,
                disposition    TEXT NOT NULL CHECK(disposition IN ('hold','retract','accept')),
                PRIMARY KEY (decision_op_id, observation_id)
            )
            """
        )
        # Where each reviewed op sits in the journal: the END coordinate of
        # its line, comparable through `journal_coordinate_key`. Scratch
        # replays never write it.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS claude_weekly_correction_ops (
                decision_op_id TEXT PRIMARY KEY,
                op_segment     TEXT NOT NULL,
                op_offset      INTEGER NOT NULL
            )
            """
        )
        # Completed correction batches (a row means completed), at the END
        # coordinate of the commit marker, and the `(provider, account_key)`
        # pairs each one touched (`_lib_quota_lineage.batch_footprint`); an
        # empty batch has no footprint rows, `('*', '*')` only when ownership
        # is genuinely unknowable. Owned by lineage, never by the selector.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS correction_batch_lineage (
                batch_id       TEXT PRIMARY KEY,
                commit_segment TEXT NOT NULL,
                commit_offset  INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS correction_batch_footprint (
                batch_id    TEXT NOT NULL,
                provider    TEXT NOT NULL,
                account_key TEXT NOT NULL,
                PRIMARY KEY (batch_id, provider, account_key)
            )
            """
        )
        _backfill_week_reset_events(conn)

        # ── five_hour_reset_events (Anthropic-issued in-place 5h credits) ──
        # Parallel concept to ``week_reset_events`` for the 5h dimension; lives
        # adjacent in ``_apply_schema`` because the two carry the same kind of
        # signal at different cadences. Diverges from weekly in that the payload
        # is the *percent values* (prior + post) rather than boundary keys,
        # because the 5h variant has a stable ``five_hour_window_key`` and only
        # the percent moves. See spec
        # docs/superpowers/specs/2026-05-16-5h-in-place-credit-detection.md §3.1
        # for rationale.
        #
        # UNIQUE(five_hour_window_key, effective_reset_at_utc) — supports stacked
        # credits across DISTINCT 10-min slots inside one block (see spec §2.3
        # "Bounded stacked-credit resolution" for the cap statement: ~30 distinct
        # slots per 5h block when floor matches ``_canonical_5h_window_key``'s
        # 600-second floor; same-slot collisions silently absorbed by
        # INSERT OR IGNORE — an intentional cap, not a bug).
        #
        # No FK per CLAUDE.md gotcha: FKs in this codebase are documentation-only
        # (``PRAGMA foreign_keys`` not enabled). ``five_hour_window_key`` provides
        # the join key without a formal FK.
        #
        # No ``_backfill_five_hour_reset_events`` call follows (forward-only ship
        # per spec Q5; historical backfill deferred to a future issue).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_reset_events (
                id                     INTEGER PRIMARY KEY AUTOINCREMENT,
                detected_at_utc        TEXT NOT NULL,
                five_hour_window_key   INTEGER NOT NULL,
                prior_percent          REAL NOT NULL,
                post_percent           REAL NOT NULL,
                effective_reset_at_utc TEXT NOT NULL,
                account_key            TEXT NOT NULL DEFAULT 'unattributed',
                UNIQUE(account_key, five_hour_window_key, effective_reset_at_utc)
            )
            """
        )
        add_column_if_missing(
            conn, "five_hour_reset_events", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")

        # ── five_hour_credit_boundaries (#943 spec 4.2.2, epoch 1021) ──
        # The exact boundary of one five-hour credit: the arming
        # observation's capture second. A companion of the credit keyed by
        # its natural key (`effective_reset_at_utc` is the credit's floored
        # slot, a link without a formal FK) and bound to its content through
        # `credit_revision`; the boundary resolver
        # (`_cctally_record.resolve_five_hour_reset_event`) uses it only when
        # that revision matches the credit row's. Harvested as
        # `five_hour_credit_boundary` (`fhcb`, order 29), before its credit.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_credit_boundaries (
                id                     INTEGER PRIMARY KEY,
                account_key            TEXT    NOT NULL,
                five_hour_window_key   INTEGER NOT NULL,
                effective_reset_at_utc TEXT    NOT NULL,
                boundary_at_utc        TEXT    NOT NULL,
                arming_observation_id  TEXT    NOT NULL,
                credit_revision        TEXT    NOT NULL,
                detected_at_utc        TEXT    NOT NULL,
                journal_id             TEXT,
                UNIQUE(account_key, five_hour_window_key, effective_reset_at_utc)
            )
            """
        )

        # ── five_hour_block_openings (#956 spec 4.6.1, epoch 1021) ──
        # The opening fact of one five-hour block: the values the creating
        # upsert wrote (start columns, the fold-effective opening five-hour and
        # weekly readings with their held provenance, `created_at_utc` as
        # written) and the journal id of the observation or op that created
        # it. One row per block, inserted only by the live writer at creation
        # (`_cctally_record.maybe_update_five_hour_block`) and immutable.
        # Harvested as `five_hour_block_open` (`fhbo`, order 35); its fold
        # materializes the open block, so an apply-only replay reproduces a
        # block no surviving snapshot names.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_block_openings (
                id                            INTEGER PRIMARY KEY,
                account_key                   TEXT    NOT NULL,
                five_hour_window_key          INTEGER NOT NULL,
                five_hour_resets_at           TEXT    NOT NULL,
                block_start_at                TEXT    NOT NULL,
                first_observed_at_utc         TEXT    NOT NULL,
                created_at_utc                TEXT    NOT NULL,
                opening_record_id             TEXT    NOT NULL,
                creation_kind                 TEXT    NOT NULL,
                five_hour_percent             REAL    NOT NULL,
                seven_day_pct_at_block_start  REAL,
                weekly_observation_held       INTEGER NOT NULL DEFAULT 0,
                weekly_basis_captured_at_utc  TEXT,
                journal_id                    TEXT,
                UNIQUE(account_key, five_hour_window_key)
            )
            """
        )

        # ── five_hour_close_rule (#876 spec 4.1, epoch 1026) ──
        # One row: the journal's first observation marked with the window-end
        # close policy. The new rule applies from it on.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_close_rule (
                id              INTEGER PRIMARY KEY CHECK (id = 1),
                observation_id  TEXT    NOT NULL
            )
            """
        )

        # ── five_hour_block_members (#876 spec 4.5, epoch 1026) ──
        # The requests a window-end close counted, decoded from the close's
        # own `_pricing.members`: `requests` is the sorted digests, `width`
        # bytes each; `count` is how many keyed requests the close counted.
        # `fingerprint` names `requests`, so a reader knows a membership it
        # has read before without reading it again.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_block_members (
                block_id     INTEGER PRIMARY KEY,
                width        INTEGER NOT NULL,
                count        INTEGER NOT NULL,
                fingerprint  BLOB    NOT NULL,
                requests     BLOB    NOT NULL
            )
            """
        )

        # ── five_hour_blocks (rollup, one row per API-anchored 5h block) ──
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_blocks (
                id                            INTEGER PRIMARY KEY AUTOINCREMENT,
                five_hour_window_key          INTEGER NOT NULL,
                five_hour_resets_at           TEXT    NOT NULL,
                block_start_at                TEXT    NOT NULL,
                first_observed_at_utc         TEXT    NOT NULL,
                last_observed_at_utc          TEXT    NOT NULL,
                final_five_hour_percent       REAL    NOT NULL,
                seven_day_pct_at_block_start  REAL,
                seven_day_pct_at_block_end    REAL,
                crossed_seven_day_reset       INTEGER NOT NULL DEFAULT 0,
                total_input_tokens            INTEGER NOT NULL DEFAULT 0,
                total_output_tokens           INTEGER NOT NULL DEFAULT 0,
                total_cache_create_tokens     INTEGER NOT NULL DEFAULT 0,
                total_cache_read_tokens       INTEGER NOT NULL DEFAULT 0,
                total_cost_usd                REAL    NOT NULL DEFAULT 0,
                pricing_provenance_json       TEXT,
                is_closed                     INTEGER NOT NULL DEFAULT 0,
                created_at_utc                TEXT    NOT NULL,
                last_updated_at_utc           TEXT    NOT NULL,
                account_key                   TEXT    NOT NULL DEFAULT 'unattributed',
                UNIQUE(account_key, five_hour_window_key)
            )
            """
        )
        add_column_if_missing(
            conn, "five_hour_blocks", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")
        add_column_if_missing(
            conn, "five_hour_blocks", "pricing_provenance_json", "TEXT")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_five_hour_blocks_block_start
            ON five_hour_blocks(block_start_at DESC)
            """
        )

        # ── five_hour_milestones (per-percent crossings inside a 5h block) ──
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_milestones (
                id                          INTEGER PRIMARY KEY AUTOINCREMENT,
                block_id                    INTEGER NOT NULL,
                five_hour_window_key        INTEGER NOT NULL,
                percent_threshold           INTEGER NOT NULL,
                captured_at_utc             TEXT    NOT NULL,
                usage_snapshot_id           INTEGER NOT NULL,
                block_input_tokens          INTEGER NOT NULL DEFAULT 0,
                block_output_tokens         INTEGER NOT NULL DEFAULT 0,
                block_cache_create_tokens   INTEGER NOT NULL DEFAULT 0,
                block_cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
                block_cost_usd              REAL    NOT NULL DEFAULT 0,
                marginal_cost_usd           REAL,
                seven_day_pct_at_crossing   REAL,
                reset_event_id              INTEGER NOT NULL DEFAULT 0,
                account_key                 TEXT    NOT NULL DEFAULT 'unattributed',
                UNIQUE(account_key, five_hour_window_key, percent_threshold, reset_event_id),
                FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_five_hour_milestones_block
            ON five_hour_milestones(block_id)
            """
        )

        # alerted_at: see the matching ALTER on `percent_milestones` above for
        # rationale. Same write-once forward-only semantics: the alert-dispatch
        # path stamps this column on milestone-INSERT rows whose threshold
        # matches the user's configured `alerts.five_hour_thresholds`. NULL =
        # "alerts disabled at moment of crossing OR threshold not configured"
        # — never "delivery failed".
        add_column_if_missing(conn, "five_hour_milestones", "alerted_at", "TEXT")
        add_column_if_missing(
            conn, "five_hour_milestones", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")

        # reset_event_id: segment column added by migration 006. Fresh-install
        # DBs get it via the live CREATE TABLE above + the dispatcher fast-stamps
        # the migration marker (the live DDL must carry the column AND the 3-col
        # UNIQUE for fast-stamp to be safe — see spec §3.2). Existing pre-006
        # DBs trip the migration's rename-recreate-copy idiom (handler in
        # bin/_cctally_db.py); the handler's fast-path probe stamps the marker
        # when the column is already present (covers the corner case where a
        # partially-upgraded DB has the column but not the new UNIQUE — re-run
        # is safe). Mirrors weekly migration 005 / `percent_milestones`.

        # ── five_hour_block_models (per-(block, model) rollup-child) ──
        # MUST be created BEFORE the parent-backfill gate below, because
        # _backfill_five_hour_blocks writes into this table on the fresh-install
        # path. UNIQUE keyed on (five_hour_window_key, model) — durable across
        # parent rebuilds. Live writes use DELETE WHERE five_hour_window_key = ?.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_block_models (
                id                          INTEGER PRIMARY KEY AUTOINCREMENT,
                block_id                    INTEGER NOT NULL,
                five_hour_window_key        INTEGER NOT NULL,
                model                       TEXT    NOT NULL,
                input_tokens                INTEGER NOT NULL DEFAULT 0,
                output_tokens               INTEGER NOT NULL DEFAULT 0,
                cache_create_tokens         INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens           INTEGER NOT NULL DEFAULT 0,
                cost_usd                    REAL    NOT NULL DEFAULT 0,
                entry_count                 INTEGER NOT NULL DEFAULT 0,
                account_key                 TEXT    NOT NULL DEFAULT 'unattributed',
                UNIQUE(account_key, five_hour_window_key, model),
                FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id)
            )
            """
        )
        add_column_if_missing(
            conn, "five_hour_block_models", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_five_hour_block_models_block
            ON five_hour_block_models(block_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_five_hour_block_models_window
            ON five_hour_block_models(five_hour_window_key)
            """
        )

        # ── five_hour_block_projects (per-(block, project_path) rollup-child) ──
        # NULL session_files.project_path → '(unknown)' sentinel at write time,
        # keeping reconcile invariant SUM(child.cost) == parent.total intact.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS five_hour_block_projects (
                id                          INTEGER PRIMARY KEY AUTOINCREMENT,
                block_id                    INTEGER NOT NULL,
                five_hour_window_key        INTEGER NOT NULL,
                project_path                TEXT    NOT NULL,
                input_tokens                INTEGER NOT NULL DEFAULT 0,
                output_tokens               INTEGER NOT NULL DEFAULT 0,
                cache_create_tokens         INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens           INTEGER NOT NULL DEFAULT 0,
                cost_usd                    REAL    NOT NULL DEFAULT 0,
                entry_count                 INTEGER NOT NULL DEFAULT 0,
                account_key                 TEXT    NOT NULL DEFAULT 'unattributed',
                UNIQUE(account_key, five_hour_window_key, project_path),
                FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id)
            )
            """
        )
        add_column_if_missing(
            conn, "five_hour_block_projects", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_five_hour_block_projects_block
            ON five_hour_block_projects(block_id)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_five_hour_block_projects_window
            ON five_hour_block_projects(five_hour_window_key)
            """
        )

        # ── budget_milestones (equiv-$ budget threshold crossings — issue #19) ──
        # Write-once, forward-only (the exact posture of `five_hour_milestones`). A
        # mid-week quota reset re-anchors `week_start_at` (see
        # `_resolve_current_budget_window`), so the new window naturally gets
        # fresh rows under UNIQUE(week_start_at, period, threshold) — no
        # `reset_event_id` segment column needed (unlike the percent/5h tables).
        # `week_start_at` stores the effective/re-anchored ISO string from the
        # resolver (`isoformat(timespec="seconds")`); the resolver's
        # `parse_iso_datetime` returns a HOST-LOCAL tz-aware datetime, so this
        # dedup key carries the host's UTC offset (e.g. `…T07:00:00-07:00`) —
        # host-consistent, NOT portable across hosts, same posture as
        # `five_hour_blocks.block_start_at`. Firing + reconcile + the dashboard
        # envelope all read/write the identical string on a given host, so the
        # UNIQUE dedup is exact. `alerted_at` is stamped BEFORE the osascript Popen
        # (set-then-dispatch invariant); NULL = "recorded without dispatch" (the
        # forward-only-from-set reconcile path) OR "not yet dispatched", never
        # "delivery failed".
        # Unified vendor-tagged table (#143): one row per (vendor, period_start_at,
        # period, threshold). `vendor` ∈ 'claude'|'codex'. `period_start_at` is the
        # resolved period-window start instant (subscription-week OR calendar
        # period-start). `period` is the configured period at crossing; NULL = pre-012
        # unknown. Owned by migration 012_unify_budget_milestones_vendor (merge of the
        # former budget_milestones + codex_budget_milestones). The Codex table is NO
        # LONGER live-created here — migration 012 drops it and this CREATE must not
        # resurrect it; migration 011 is hardened to skip it when absent (#143).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS budget_milestones (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                vendor          TEXT    NOT NULL,
                period_start_at TEXT    NOT NULL,
                period          TEXT,
                threshold       INTEGER NOT NULL,
                budget_usd      REAL    NOT NULL,
                spent_usd       REAL    NOT NULL,
                consumption_pct REAL    NOT NULL,
                crossed_at_utc  TEXT    NOT NULL,
                alerted_at      TEXT,
                account_key     TEXT    NOT NULL DEFAULT '*',
                UNIQUE(vendor, account_key, period_start_at, period, threshold)
            )
            """
        )
        add_column_if_missing(
            conn, "budget_milestones", "account_key", "TEXT NOT NULL DEFAULT '*'")

        # ── projected_milestones (week-average-pace projection crossings — #121) ──
        # Write-once, forward-only — same posture as `budget_milestones` (no
        # `reset_event_id` segment column). Two metrics share the table, keyed by
        # `metric` ('weekly_pct' | 'budget_usd'); a level fires once the
        # WEEK-AVERAGE projection (not the displayed high-end verdict) crosses
        # `threshold`. `denominator` snapshots the target AT crossing (target_usd
        # for budget_usd, 100.0 for weekly_pct) so the dashboard envelope renders
        # context "$312 of $300" / "102% of cap" from the ROW, not from live config
        # that may have changed since (Codex P0-4). A mid-week reset re-anchors
        # `week_start_at` (new window → fresh rows under the UNIQUE key), the
        # budget-pattern reset handling — hence NO `reset_event_id` column.
        # `alerted_at` is stamped BEFORE the osascript Popen (set-then-dispatch).
        # Schema owned by migration 011_budget_milestone_period_keys (the `period`
        # column + the period-inclusive UNIQUE; see _cctally_db.py). `period` is
        # NULL for pre-011 rows.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS projected_milestones (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start_at   TEXT    NOT NULL,   -- period-start instant (subscription-week OR calendar period-start; back-compat name)
                period          TEXT,               -- configured period at crossing; NULL = pre-011 unknown (migration 011)
                metric          TEXT    NOT NULL,   -- 'weekly_pct' | 'budget_usd' | 'codex_budget_usd'
                threshold       INTEGER NOT NULL,   -- 90 | 100
                projected_value REAL    NOT NULL,
                denominator     REAL    NOT NULL,   -- target_usd (budget / codex_budget) | 100.0 (weekly)
                crossed_at_utc  TEXT    NOT NULL,
                alerted_at      TEXT,
                account_key     TEXT    NOT NULL DEFAULT '*',  -- '*' for vendor-budget metrics; real account for weekly_pct (Task 3)
                UNIQUE(account_key, week_start_at, period, metric, threshold)
            )
            """
        )
        add_column_if_missing(
            conn, "projected_milestones", "account_key", "TEXT NOT NULL DEFAULT '*'")

        # ── project_budget_milestones (per-project equiv-$ budget crossings) ──────
        # Plain CREATE TABLE IF NOT EXISTS, NO migration handler / backfill — the
        # same posture as `budget_milestones` / `projected_milestones` (write-once,
        # forward-only, framework-untracked). `project_key` is the NEW dimension in
        # the UNIQUE key: each project crosses each threshold once per week,
        # independently of every other project (issue #19 / #121, spec §5.1). It
        # stores the canonical git-root (`ProjectKey.bucket_path`), matched by string
        # equality against each session entry's resolved git-root. `budget_usd`
        # snapshots the project's target AT crossing time so the dashboard renders
        # "$26 of $25" from the ROW, not from live config that may have changed since
        # (the Codex P0-4 lesson, already baked into `budget_milestones` /
        # `projected_milestones`). A mid-week quota reset re-anchors `week_start_at`
        # (new window → fresh rows under the UNIQUE key) — budget-pattern reset
        # handling, hence NO `reset_event_id` segment column. `alerted_at` is stamped
        # BEFORE dispatch (set-then-dispatch invariant); NULL = "recorded without
        # dispatch" (forward-only-from-set reconcile) OR "not yet dispatched", never
        # "delivery failed". Lives BEFORE the migration dispatcher: a plain CREATE on
        # a framework-untracked table never touches `schema_migrations`, so the
        # dispatcher's fresh-install snapshot is unaffected.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS project_budget_milestones (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start_at   TEXT    NOT NULL,
                project_key     TEXT    NOT NULL,   -- canonical git-root (bucket_path)
                threshold       INTEGER NOT NULL,
                budget_usd      REAL    NOT NULL,   -- project's target snapshotted AT crossing
                spent_usd       REAL    NOT NULL,
                consumption_pct REAL    NOT NULL,
                crossed_at_utc  TEXT    NOT NULL,
                alerted_at      TEXT,
                account_key     TEXT    NOT NULL DEFAULT '*',  -- account-blind this epic (spec §6): always '*'
                UNIQUE(account_key, week_start_at, project_key, threshold)
            )
            """
        )
        add_column_if_missing(
            conn, "project_budget_milestones", "account_key",
            "TEXT NOT NULL DEFAULT '*'")

        # In-place weekly partial-credit floor (issue #209, record-credit M2).
        # Plain CREATE TABLE IF NOT EXISTS, NO migration handler / NO user_version
        # bump — the same framework-untracked posture as `project_budget_milestones`
        # above. A `record-credit` invocation records a weekly credit (e.g.
        # 46% -> 31%) WITHOUT writing a `week_reset_events` row: a credit lowers the
        # current-7d clamp floor only and must NOT re-anchor the week window (the
        # `week_reset_events`-driven window-resolution code would otherwise show a
        # spurious "new week" and corrupt the forecast rate). `_reset_aware_floor`
        # (below) unions this table with `week_reset_events` so the four MAX-clamp
        # sites floor the current % to the post-credit value while the window stays
        # put. `effective_at_utc` is `floor_to_hour(at)` in UTC; `applied_at_utc` is
        # audit-only (kept out of goldens). Lives BEFORE the migration dispatcher: a
        # plain CREATE on a framework-untracked table never touches
        # `schema_migrations`, so the dispatcher's fresh-install snapshot is
        # unaffected. See docs/superpowers/specs/2026-06-19-record-credit-weekly-design.md §2/§4a.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_credit_floors (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                week_start_date         TEXT    NOT NULL,
                effective_at_utc        TEXT    NOT NULL,
                observed_pre_credit_pct REAL    NOT NULL,
                applied_at_utc          TEXT    NOT NULL,
                account_key             TEXT    NOT NULL DEFAULT 'unattributed',
                UNIQUE(account_key, week_start_date, effective_at_utc)
            )
            """
        )
        add_column_if_missing(
            conn, "weekly_credit_floors", "account_key",
            "TEXT NOT NULL DEFAULT 'unattributed'")

        # ── accounts registry (multi-account epic #341, spec §1/§2) ───────────────
        # Derived from the journal like all stats.db state: `account_observe` op
        # lines fold into rows here (via _apply_op_account_observe), `account_label`
        # ops set the user label. Framework-untracked (plain CREATE TABLE IF NOT
        # EXISTS, no migration / no user_version bump — same posture as
        # weekly_credit_floors above), so it never touches `schema_migrations` and
        # the stats-schema change rides the STATS_INDEX_EPOCH bump + rebuild, not a
        # new stats migration (the frozen-registry rule). `last_seen_utc` is derived
        # at fold time from the max `at` of any account-stamped line, NOT carried by
        # the observe record. `label_source` records provenance for the
        # user > switcher > auto precedence rule. A new empty table is byte-invisible
        # to every existing render, preserving the R8 byte-stability contract.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account_key    TEXT PRIMARY KEY,
                provider       TEXT NOT NULL,
                natural_id     TEXT,
                email          TEXT,
                label          TEXT,
                plan_type      TEXT,
                label_source   TEXT NOT NULL DEFAULT 'auto',
                first_seen_utc TEXT,
                last_seen_utc  TEXT
            )
            """
        )

        # Stats migration 013 owns durable quota interpretation.  Keep the current
        # schema in the fresh-install path before the dispatcher, exactly like the
        # existing live CREATE tables; its handler calls this same idempotent helper
        # for an older stats.db and the dispatcher central-stamps on clean return.
        # §6.2 backfill gate (Task 8): the quota-projection schema apply is one of
        # the three open-time backfills — skipped once the fixups marker is stamped
        # (the marker is set only AFTER this ran, so marker-present ⇒ tables present).
        # Fresh installs read False and apply it here (the dispatcher fast-stamps 013
        # without running its handler, so this open-time call is the sole creator).
        if not _fixups_current:
            _apply_quota_projection_schema(conn)
        _apply_stats_read_indexes(conn)

        # Migration framework dispatcher. Replaces the prior inline gate stack
        # (has_blocks + _migration_done) with the framework's _run_pending_-
        # migrations entry point. See spec §2.3, §5.2 + the migration handlers
        # decorated with @stats_migration further down in this file.
        #
        # MUST run BEFORE any DDL or write that touches `schema_migrations`
        # (Codex P1 #1 fix on c3625ee + e7fdcc8): the dispatcher's fresh-install
        # detection snapshots `schema_migrations`'s existence in sqlite_master
        # BEFORE its own CREATE TABLE IF NOT EXISTS. Pre-creating the table
        # earlier in open_db() (or letting `_backfill_five_hour_blocks` insert
        # markers first) flips that snapshot to True on a brand-new DB and
        # dead-codes the stamp-only fast path. The dispatcher is now the sole
        # creator of `schema_migrations` + `schema_migrations_skipped`.
        _run_pending_migrations(
            conn, registry=_STATS_MIGRATIONS, db_label="stats.db",
        )
        _apply_stats_read_indexes(conn)

        # One-time historical backfill of five_hour_blocks (rollup only;
        # milestones are forward-only per spec §4.3 / [Write-once milestones]).
        # Idempotent via UNIQUE(five_hour_window_key) + INSERT OR IGNORE.
        # Runs AFTER the dispatcher so `schema_migrations` exists for the
        # marker INSERTs inside the backfill body, and so any fresh-install
        # stamp-only path the dispatcher took above is already committed.
        # §6.2 backfill gate (Task 8): the two probe SELECTs + the backfill + its
        # migration-003 re-invocation are open-time backfill work — skipped once the
        # fixups marker is stamped. Dead in the journal world (the ingest cycle writes
        # blocks with their snapshots), so it fires only on a pre-journal upgrade DB's
        # first open; after that the marker gates it out permanently.
        if not _fixups_current:
            existing = conn.execute(
                "SELECT 1 FROM five_hour_blocks LIMIT 1"
            ).fetchone()
            has_snapshots = conn.execute(
                "SELECT 1 FROM weekly_usage_snapshots "
                "WHERE five_hour_window_key IS NOT NULL "
                "  AND five_hour_percent     IS NOT NULL "
                "LIMIT 1"
            ).fetchone()
            if not existing and has_snapshots:
                inserted = _backfill_five_hour_blocks(conn)
                # Re-run the 5h dedup migration AFTER backfill creates parents.
                # The dispatcher above ran while five_hour_blocks was empty, so
                # the dedup handler no-op'd and stamped its marker. Snapshot
                # keys can carry jitter beyond the 600s canonical floor (the
                # 003_* migration handles up to 1800s grouping), so the
                # backfill's `DISTINCT five_hour_window_key` over those keys
                # can produce duplicate parent rows for one physical 5h
                # window. Without this re-invocation those duplicates persist
                # forever — the marker says it ran. Handler owns its own
                # BEGIN/COMMIT and is idempotent (no groups → no-op).
                #
                # Honor `db skip` here as well: if the operator marked 003 as
                # skipped (e.g., poison pill on their machine), we must NOT
                # back-door run the handler. Duplicates introduced by the
                # backfill will persist until they `db unskip` — which is the
                # explicit choice the skip records. Failure path mirrors the
                # dispatcher's contract: route through _log_migration_error so
                # the next interactive command renders the banner, and clear
                # the log entry on success so the banner auto-dismisses.
                if inserted > 0:
                    target_name = "003_merge_5h_block_duplicates_v1"
                    try:
                        skipped = {
                            row[0] for row in conn.execute(
                                "SELECT name FROM schema_migrations_skipped"
                            ).fetchall()
                        }
                    except sqlite3.OperationalError:
                        skipped = set()
                    if target_name not in skipped:
                        for _m in _STATS_MIGRATIONS:
                            if _m.name == target_name:
                                qualified = f"stats.db:{target_name}"
                                try:
                                    _m.handler(conn)
                                    _clear_migration_error_log_entries(qualified)
                                except Exception as exc:
                                    _log_migration_error(
                                        name=qualified,
                                        exc=exc,
                                        tb=traceback.format_exc(),
                                    )
                                    eprint(f"[migration {qualified}] failed: {exc}")
                                break

        # ── Append-only journal replay-identity columns + ingest cursor ──
        # (2026-07-22 DB journal redesign, spec §4.2 / §5.2). Every row a
        # journal fold materializes carries the originating line's stable `id`
        # in `journal_id`, with a partial UNIQUE index so the ingester's
        # INSERT OR IGNORE fold is idempotent under replay/re-ingest. Runs AFTER
        # the migration dispatcher so the columns land on the final (migrated)
        # table shape — migrations 005/006 recreate percent/5h milestone tables
        # and must not drop the column. All additive (add_column_if_missing /
        # CREATE ... IF NOT EXISTS), framework-untracked — same posture as
        # weekly_credit_floors / project_budget_milestones. Task 9 folds this
        # under the STATS_INDEX_EPOCH version gate; until then it is idempotent
        # per open (add_column_if_missing / IF NOT EXISTS no-op once present).
        for _jtable in (
            "weekly_usage_snapshots", "weekly_cost_snapshots", "week_reset_events",
            "five_hour_reset_events", "five_hour_blocks", "weekly_credit_floors",
            "percent_milestones", "five_hour_milestones", "budget_milestones",
            "projected_milestones", "project_budget_milestones",
            "five_hour_credit_boundaries", "five_hour_block_openings",
        ):
            add_column_if_missing(conn, _jtable, "journal_id", "TEXT")
            conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{_jtable}_journal_id "
                f"ON {_jtable}(journal_id) WHERE journal_id IS NOT NULL"
            )
        # Companion partial index (spec §5.3 harvest / Task 6 gate P2): the ingest
        # cycle's harvest scans every natural-keyed family for rows the pipeline
        # inserted this cycle (`WHERE journal_id IS NULL`). A partial index over
        # exactly those un-stamped rows keeps that scan O(this-cycle inserts), not
        # O(table) — at the 10x envelope the stamped rows are ~all of the table, so
        # a full scan would be pathological. Only the 10 HARVEST families need it
        # (the Model-A / op-fold tables — weekly_usage_snapshots, weekly_cost_
        # snapshots, weekly_credit_floors — are never harvest-scanned).
        for _htable in (
            "week_reset_events", "five_hour_reset_events", "five_hour_blocks",
            "percent_milestones", "five_hour_milestones", "budget_milestones",
            "projected_milestones", "project_budget_milestones",
            "five_hour_credit_boundaries", "five_hour_block_openings",
        ):
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{_htable}_journal_id_null "
                f"ON {_htable}(id) WHERE journal_id IS NULL"
            )
        # Single-row segment+offset consumption watermark (spec §5.2). The
        # applied_* pair is written atomically with the materialized rows and
        # acts as the trusted prefix when a cursor-only hand edit advances the
        # public pair without applying the skipped journal bytes (#410 Task B).
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_cursor ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "segment TEXT NOT NULL, "
            "offset INTEGER NOT NULL, "
            "applied_segment TEXT, "
            "applied_offset INTEGER)"
        )
        add_column_if_missing(
            conn, "journal_cursor", "applied_segment", "TEXT"
        )
        add_column_if_missing(
            conn, "journal_cursor", "applied_offset", "INTEGER"
        )
        # Schema-apply compatibility for legacy/test-mode paths that reach this
        # DDL with a pre-pair cursor row. A released epoch-1003 index does NOT
        # use this as an upgrade shortcut: the epoch mismatch rebuilds it into
        # the complete current-epoch schema first.
        conn.execute(
            "UPDATE journal_cursor "
            "SET applied_segment = segment, applied_offset = offset "
            "WHERE applied_segment IS NULL AND applied_offset IS NULL"
        )
        # Disposable effective-event summary (#372 Task A). Durable truth remains
        # the append-only journal; rebuild repopulates this table from the shared
        # pure selector. The table lets live replay detect completed corrections
        # without inventing family-specific inverse operations.
        # `winning_sequence` and `conflict_hashes_json` (#496 S5b §3.2) complete
        # this table into the selector's whole per-event accumulator, which is
        # why S5b adds NO per-candidate table: same-revision containment needs
        # only the winning revision, the lowest-sequence winner and the set of
        # distinct content hashes observed at that revision, and this table is
        # already keyed one row per event id. The columns are declared HERE
        # rather than added by `add_column_if_missing`, because this is an epoch
        # bump: an epoch-current open returns before any schema work, so a
        # conditional column addition would never run on an upgraded install.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_effective_events ("
            "event_id TEXT PRIMARY KEY, "
            "rev INTEGER NOT NULL CHECK (rev >= 0), "
            "status TEXT NOT NULL CHECK (status IN ('active','tombstone')), "
            "content_hash TEXT NOT NULL, "
            "batch_id TEXT, "
            "event_json TEXT, "
            "winning_sequence INTEGER, "
            "conflict_hashes_json TEXT)"
        )
        # Disposable selector diagnostics (#402 Task A). The append-only journal
        # remains authoritative; rebuild/live preflight replace this bounded
        # summary after a complete correction-prefix selection.
        #
        # `available_after` (#496 S5b §3.2) is the selector's per-fingerprint
        # minimum sequence: a `journal_protocol_resolution` op that precedes it
        # is fatal, so an incremental pass that cannot re-derive it cannot
        # decide whether a resolution is legitimate.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_protocol_violations ("
            "fingerprint TEXT PRIMARY KEY, "
            "batch_id TEXT NOT NULL, "
            "kind TEXT NOT NULL, "
            "violation_json TEXT NOT NULL, "
            "available_after INTEGER)"
        )
        # The primary key is the fingerprint, but every scoped selector read
        # filters `WHERE batch_id IN (...)` — on the status-line path, once per
        # merge tick. Without this index that is a full table scan, and the
        # rows-read guard in `tests/test_live_selection_496_s5b.py` cannot see
        # it: that proxy counts rows RETURNED, not rows scanned.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_journal_protocol_violations_batch "
            "ON journal_protocol_violations(batch_id)"
        )
        # ── Durable selector state (#496 S5b §3.2) ──────────────────────────
        # `resolve_effective_events` accumulates six things over the record
        # stream and returns only a summary, so every live tick that meets a
        # correction record re-derives them from the whole journal prefix. These
        # three tables reproduce those six accumulators and nothing more, which
        # is what lets a validated generation seed incrementally instead.
        #
        # They are OPERATIONALLY AUTHORITATIVE only inside a validated current
        # generation. The journal remains ultimate truth: every rebuild, every
        # stale-generation fallback, Model-A versus harvest emission, bootstrap
        # handling and correction-batch application still derive from journal
        # records. Durable selector state may ACCELERATE a validated generation
        # and may never SUPERSEDE retained truth.
        #
        # One row, enforced structurally — unlike `stats_publication_stamp`,
        # whose duplicate row is a state that must resolve INDETERMINATE and
        # therefore may not be made impossible.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_selector_state ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "generation_record_path TEXT, "
            "generation_stamped_at_utc TEXT, "
            "covered_segment TEXT, "
            "covered_offset INTEGER, "
            "next_sequence INTEGER NOT NULL DEFAULT 0, "
            "selector_version INTEGER NOT NULL, "
            # `cutover_seen` distinguishes "no cutover op exists" from "the op
            # exists and recorded no account". A plain NULL cannot carry both
            # answers, and conflating them re-runs the whole-journal cutover
            # scan F20 exists to remove.
            "cutover_seen INTEGER NOT NULL DEFAULT 0, "
            "cutover_account_key TEXT)"
        )
        # #825/#832 epoch 1018 (spec section 8): the bounded, disposable
        # summary of the complete journal records the admission predicate
        # EXCLUDED (post-cutover records without the current writer
        # generation). Ingest extends it inside its cycle transaction and a
        # rebuild reproduces it from the pinned prefix; `complete_through` is
        # NULL when the row was started mid-journal (it then describes only
        # what it saw). Coordinates are JSON `{"segment", "offset"}` text, and
        # `coordinate_digest` is the order-independent population digest of
        # every excluded coordinate (`_lib_account_protocol`).
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_admission_summary ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "cutover_id TEXT, "
            "scanned_high_water TEXT, "
            "excluded_total INTEGER NOT NULL DEFAULT 0, "
            "family_counts_json TEXT NOT NULL DEFAULT '{}', "
            "first_excluded_coordinate TEXT, "
            "latest_excluded_coordinate TEXT, "
            "coordinate_digest TEXT, "
            "complete_through TEXT, "
            # The boundary payload this summary classified against, so the
            # live ingest path resolves admission without scanning the journal.
            "boundary_json TEXT)"
        )
        # #825/#832 fix round A (Codex fix-round-1 Q1): the derivation
        # frontier. Every admitted derivable input at or before this journal
        # coordinate has had its decisions journaled by a current binary. Live
        # ingest advances it with the cursor only while the two are equal; a
        # rebuild carries it from a trusted predecessor index or sets it after
        # the shared completion step proved the window. Absent means unknown,
        # which the completion step reads as "replay from the cutover".
        # Fix round C (P1-1): the frontier counts CONSUMED INPUTS, and the
        # decisions a cycle derives from them land beyond it, so the row also
        # names the output end — the coordinate through which every decision
        # derived from an input at or before the frontier is journaled, with
        # nothing between the two derived from a later input. NULL means
        # nothing is owed beyond the frontier.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_derivation_frontier ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "segment TEXT NOT NULL, "
            "offset INTEGER NOT NULL, "
            "output_segment TEXT, "
            "output_offset INTEGER)"
        )
        # An index an earlier build of this epoch created lacks the two
        # columns; additive, so it keeps its frontier row.
        add_column_if_missing(
            conn, "journal_derivation_frontier", "output_segment", "TEXT")
        add_column_if_missing(
            conn, "journal_derivation_frontier", "output_offset", "INTEGER")
        # Revision 2 (#946, Codex design-fix-round-3 Q5): the proof
        # generation. A row written under the old traversal rule (NULL here)
        # may name a valid endpoint past an input nothing derived, so only
        # `_cctally_journal.DERIVATION_PROOF_GENERATION` is trusted.
        add_column_if_missing(
            conn, "journal_derivation_frontier", "proof_generation", "INTEGER")
        # #825/#832 fix round A (Codex fix-round-1 Q2): the physical revision
        # inventory of every EXCLUDED event or correction action the index has
        # consumed, by logical id. Admission hides these from effective
        # selection, so without it a current writer would classify the id NEW
        # and append a revision-0 twin the previous release reads as a
        # same-revision conflict.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_excluded_event_revisions ("
            "event_id TEXT PRIMARY KEY, "
            "max_rev INTEGER NOT NULL)"
        )
        # #825/#832 epoch 1018 (spec 5.6 item 9): the outcome quarantine. A
        # deterministic function of journal order that ingest extends inside
        # its cycle transaction and a rebuild reproduces from the pinned
        # prefix: one row per uncertainty trigger (an excluded record or a
        # current `legacy_spool_activity` op, at its physical coordinate), the
        # whole-prefix envelope per scope ("excluded" applies to every
        # account), and each account's accounting and control certificates
        # with the trigger sequence they were granted against. A certificate
        # granted against an older sequence is void; a missing or
        # unverifiable row reads as quarantined.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS outcome_quarantine_triggers ("
            "seq INTEGER PRIMARY KEY, "
            "segment TEXT, "
            "byte_offset INTEGER, "
            "kind TEXT NOT NULL, "
            "reason TEXT NOT NULL, "
            "at TEXT)"
        )
        # #948 epoch 1023 (spec 6.11): the per-axis recovery barrier replaces
        # the envelope and the certificates. Incomplete-inventory episodes by
        # the coordinate of their opener; the per-scope, per-axis bounds
        # summaries (plus the generation's cohort and expiry under scope "*",
        # axis "meta", and each account's latest control witness under axis
        # "control"); and each (generation, account, axis)'s recovery state.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS outcome_quarantine_episodes ("
            "opener_segment TEXT, "
            "opener_offset INTEGER, "
            "opened_at TEXT, "
            "closer_segment TEXT, "
            "closer_offset INTEGER, "
            "closed_at TEXT, "
            "PRIMARY KEY (opener_segment, opener_offset))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS outcome_quarantine_bounds ("
            "scope TEXT NOT NULL, "
            "axis TEXT NOT NULL, "
            "bounds_json TEXT NOT NULL, "
            "PRIMARY KEY (scope, axis))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS outcome_quarantine_axis_state ("
            "generation INTEGER NOT NULL, "
            "account_key TEXT NOT NULL, "
            "axis TEXT NOT NULL, "
            "state TEXT NOT NULL, "
            "waiting_for TEXT, "
            "coverage_id TEXT, "
            "witness_id TEXT, "
            "release_id TEXT, "
            "revocation TEXT, "
            "since TEXT, "
            "recovered_at TEXT, "
            "not_before INTEGER, "
            "witness_key TEXT, "
            "PRIMARY KEY (generation, account_key, axis))"
        )
        # #1145 S2 epoch 1025 (spec 6.6): the Antigravity quota fold. One
        # frame per journaled `antigravity_quota_receipt` (the first physical
        # coordinate wins), its four bucket readings, and the per-kind count
        # of receipts the fold refused (`receipt_invalid`) or the semantic
        # admission check excluded (`excluded_contradictory`). Journal-derived
        # and rebuilt from the journal; never Claude content, so no
        # content-revision trigger tracks them.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_frames ("
            "receipt_id TEXT PRIMARY KEY, "
            "journal_segment TEXT NOT NULL, "
            "journal_offset INTEGER NOT NULL, "
            "captured_at_utc TEXT NOT NULL, "
            "profile_key TEXT NOT NULL, "
            "account_key TEXT NOT NULL, "
            "plan TEXT NOT NULL, "
            "alert_gates TEXT NOT NULL, "
            "alert_rules TEXT, "
            "agy_version TEXT, "
            "frame_state TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_antigravity_quota_frames_identity "
            "ON antigravity_quota_frames "
            "(profile_key, account_key, captured_at_utc)"
        )
        # #1145 S2 amendment A1: settlement seeks `[settled_through,
        # applied_through)` by journal coordinate.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_antigravity_quota_frames_coordinate "
            "ON antigravity_quota_frames (journal_segment, journal_offset)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_readings ("
            "receipt_id TEXT NOT NULL, "
            "bucket_id TEXT NOT NULL, "
            "profile_key TEXT NOT NULL, "
            "account_key TEXT NOT NULL, "
            "pool_id TEXT NOT NULL, "
            "window_minutes INTEGER NOT NULL, "
            "state TEXT NOT NULL, "
            "reason TEXT, "
            "used_percent REAL, "
            "reset_raw TEXT, "
            "resets_at_utc TEXT, "
            "captured_at_utc TEXT NOT NULL, "
            "reset_ms INTEGER, "
            "PRIMARY KEY (receipt_id, bucket_id))"
        )
        # #1145 S2 amendment A1: both reading indexes are partial on usable
        # readings, the only ones a cycle or a freshness read consults.
        # `reset_ms` is `resets_at_utc` in integer UTC milliseconds (NULL
        # unless usable): the reset key of a component's members.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_antigravity_quota_readings_reset "
            "ON antigravity_quota_readings "
            "(profile_key, account_key, bucket_id, reset_ms, captured_at_utc) "
            "WHERE state = 'usable'"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_antigravity_quota_readings_latest "
            "ON antigravity_quota_readings "
            "(profile_key, account_key, bucket_id, captured_at_utc, receipt_id) "
            "WHERE state = 'usable'"
        )
        # #1145 S2 amendment A1: the derived quota cache, maintained by
        # `fold_antigravity_receipt` in the frame's own transaction (live
        # ingest and rebuild alike) and checked by the recovery shortcut.
        # One pair row per (profile, account) with the earliest and newest
        # capture over every frame; one interval row per tolerance-connected
        # component of an identity's usable raw resets over ALL folded
        # evidence. Reset geometry is integer UTC milliseconds. The anchor's
        # winning (captured_at, receipt_id) is the interval's first physical
        # key; `diff_*` is the last physical key whose percent differs from
        # the final physical value (NULL when none does). Never Claude
        # content, so no content-revision trigger tracks either.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_pairs ("
            "profile_key TEXT NOT NULL, "
            "account_key TEXT NOT NULL, "
            "first_captured_at_utc TEXT NOT NULL, "
            "last_captured_at_utc TEXT NOT NULL, "
            "PRIMARY KEY (profile_key, account_key))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_intervals ("
            "profile_key TEXT NOT NULL, "
            "account_key TEXT NOT NULL, "
            "bucket_id TEXT NOT NULL, "
            "lo_reset_ms INTEGER NOT NULL, "
            "hi_reset_ms INTEGER NOT NULL, "
            "anchor_reset_ms INTEGER NOT NULL, "
            "first_captured_at_utc TEXT NOT NULL, "
            "first_receipt_id TEXT NOT NULL, "
            "first_used_percent REAL NOT NULL, "
            "last_captured_at_utc TEXT NOT NULL, "
            "last_receipt_id TEXT NOT NULL, "
            "last_used_percent REAL NOT NULL, "
            "max_used_percent REAL NOT NULL, "
            "diff_captured_at_utc TEXT, "
            "diff_receipt_id TEXT, "
            "PRIMARY KEY (profile_key, account_key, bucket_id, lo_reset_ms))"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_antigravity_quota_intervals_end "
            "ON antigravity_quota_intervals "
            "(profile_key, account_key, bucket_id, hi_reset_ms)"
        )
        # #1260 epoch 1027: where a window's percent started again. A reset is
        # the journaled `antigravity_quota_reset` event, written once by the
        # live ingest; `found_*` is the receipt or correction after which it
        # was first found. A correction is the journaled
        # `antigravity_quota_reset_correction` op; its fact columns are filled
        # for `add`, whose reset no event has to describe. The state row says
        # that every receipt of this index was evaluated: it is not journaled,
        # and a rebuild leaves it out.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_resets ("
            "reset_id TEXT PRIMARY KEY, "
            "profile_key TEXT NOT NULL, "
            "account_key TEXT NOT NULL, "
            "bucket_id TEXT NOT NULL, "
            "reset_kind TEXT NOT NULL, "
            "effective_at_utc TEXT NOT NULL, "
            "resets_at_utc TEXT NOT NULL, "
            "previous_resets_at_utc TEXT, "
            "prior_receipt_id TEXT NOT NULL, "
            "prior_captured_at_utc TEXT NOT NULL, "
            "first_receipt_id TEXT NOT NULL, "
            "confirming_receipt_id TEXT NOT NULL, "
            "confirming_captured_at_utc TEXT NOT NULL, "
            "prior_percent REAL NOT NULL, "
            "high_percent REAL NOT NULL, "
            "first_percent REAL NOT NULL, "
            "found_segment TEXT NOT NULL, "
            "found_offset INTEGER NOT NULL, "
            "rules_version INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_antigravity_quota_resets_identity "
            "ON antigravity_quota_resets "
            "(profile_key, account_key, bucket_id, effective_at_utc)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_reset_corrections ("
            "reset_id TEXT NOT NULL, "
            "revision INTEGER NOT NULL, "
            "action TEXT NOT NULL, "
            "at_utc TEXT NOT NULL, "
            "journal_segment TEXT NOT NULL, "
            "journal_offset INTEGER NOT NULL, "
            "profile_key TEXT NOT NULL, "
            "account_key TEXT NOT NULL, "
            "bucket_id TEXT NOT NULL, "
            "reset_kind TEXT, "
            "effective_at_utc TEXT, "
            "resets_at_utc TEXT, "
            "previous_resets_at_utc TEXT, "
            "prior_receipt_id TEXT, "
            "prior_captured_at_utc TEXT, "
            "first_receipt_id TEXT, "
            "prior_percent REAL, "
            "high_percent REAL, "
            "first_percent REAL, "
            "PRIMARY KEY (reset_id, revision))"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_antigravity_quota_reset_corrections_identity "
            "ON antigravity_quota_reset_corrections "
            "(profile_key, account_key, bucket_id, effective_at_utc)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_reset_state ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "evaluated_at_utc TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS antigravity_quota_fold_diagnostics ("
            "kind TEXT PRIMARY KEY, "
            "count INTEGER NOT NULL, "
            "last_at_utc TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_selector_batches ("
            "batch_id TEXT PRIMARY KEY, "
            "status TEXT NOT NULL "
            "  CHECK (status IN ('begin_only','completed','tainted')), "
            "action_count INTEGER, "
            "action_set_hash TEXT, "
            "begin_segment TEXT, begin_offset INTEGER, "
            "earliest_commit_segment TEXT, earliest_commit_offset INTEGER)"
        )
        # One row per marker and per action. A digest alone is not enough: when
        # a batch completes, the selector rebuilds every action's canonical core
        # to derive `actual_actions_hash`, and a split cycle — begin and actions
        # in an earlier generation, commit in this tick — decides completion NOW
        # from cores captured THEN. `action_core_json` is therefore retained
        # while the batch is `begin_only` OR `tainted`, and dropped only on
        # `completed`; an early taint does not end a batch's record stream.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS journal_selector_batch_records ("
            "batch_id TEXT NOT NULL, "
            "kind TEXT NOT NULL CHECK (kind IN ('marker','action')), "
            "key TEXT NOT NULL, "
            "record_digest TEXT NOT NULL, "
            "identity_digest TEXT, "
            "sequence INTEGER NOT NULL, "
            "action_core_json TEXT, "
            "PRIMARY KEY (batch_id, kind, key))"
        )
        # Set only by Stage 3, reserved here so no stage depends on a table a
        # later stage creates (#496 S5b §4.7). The stats quota projection is
        # materialized FROM cache.db, so a partial cache recovery publishes a
        # semantically partial projection inside the generation; the flag is the
        # per-transaction gate that keeps that projection from being served. The
        # target is VERSIONED, not a bare coordinate, so a target written by one
        # binary is never misread by another.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS stats_quota_projection_state ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "incomplete INTEGER NOT NULL DEFAULT 0, "
            "target_version INTEGER NOT NULL DEFAULT 0, "
            "recovery_target_json TEXT)"
        )
        # In-place publication identity (#496 S3 §5). An in-place publish
        # attaches the scratch read-only and detaches it, so the scratch
        # survives commit and rollback identically and the publication marker's
        # `scratchPath` proxy inverts. This row is written INSIDE the
        # publication transaction, so it commits atomically with the content
        # and the `user_version` it describes and a crash before the commit
        # rolls it back. The opener compares it against the marker's
        # `recordPath` and knows without inference whether that publication
        # committed. Holds at most one row; single-row-ness is deliberately not
        # enforced structurally, because a duplicated row is one of the states
        # that must resolve INDETERMINATE rather than be made impossible.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS stats_publication_stamp ("
            "record_path TEXT NOT NULL, "
            "started_at_utc TEXT NOT NULL, "
            "stamped_at_utc TEXT NOT NULL)"
        )
        # #825/#832 Task 4.0 (epoch 1018): a milestone whose snapshot a
        # credit's stale-replica removal deleted. The removal's band starts at
        # floor10 of the arming tick, so it also reaches the GENUINE pre-credit
        # peak tick when that tick shares the arming tick's ten-minute slot —
        # and that tick is the one that crossed the last weekly and five-hour
        # milestones. A rebuild folds the suppression (order 30) before the
        # milestones (order 60), so their journaled `usage_snapshot_ref` named
        # a row that no longer existed and the NOT NULL row was silently
        # dropped; the next tick then re-recorded the highest weekly milestone
        # and its conflict convergence raised on every cycle.
        #
        # The tombstone records every journaled snapshot the index deleted —
        # the live stale-replica removals and the suppression appliers alike,
        # because a trigger sees every DELETE — so the fold's ONE resolver
        # (`_cctally_journal._resolve_fold_ref`) can tell "a suppression
        # removed it" from a genuinely unresolvable reference. The trigger's
        # second half points every milestone that referenced the deleted row at
        # the 0 "no snapshot row" sentinel, which is what the rebuild resolves
        # such a reference to, so the live index and a rebuild agree. Both
        # milestone readers already treat 0 as "no row": the five-hour
        # milestone read LEFT JOINs (and so publishes the effective weekly
        # value as unavailable, as it already did for the dangling rowid), and
        # the observation-gap classifier never continues a run through 0.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS usage_snapshot_suppressions ("
            "journal_id TEXT PRIMARY KEY)"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_usage_snapshot_suppression "
            "AFTER DELETE ON weekly_usage_snapshots "
            "BEGIN "
            "INSERT OR IGNORE INTO usage_snapshot_suppressions (journal_id) "
            "SELECT OLD.journal_id WHERE OLD.journal_id IS NOT NULL; "
            "UPDATE percent_milestones SET usage_snapshot_id = 0 "
            "WHERE usage_snapshot_id = OLD.id; "
            "UPDATE five_hour_milestones SET usage_snapshot_id = 0 "
            "WHERE usage_snapshot_id = OLD.id; "
            "END"
        )

        # §6.2 backfill gate (Task 8): stamp the one-shot marker AFTER the three
        # open-time backfills ran, so the next open skips them (and their probes)
        # entirely. The marker table DDL runs ONLY on this "fixups ran" path, never
        # on the steady-state open. A crash before this commit leaves the marker
        # unset and everything re-runs idempotently next open (invariant).
        if not _fixups_current:
            _cctally_store.mark_stats_open_fixups_done(conn)

        conn.commit()

        # ── Epoch stamp / in-place cutover (DB journal redesign §7.1/§8) ──
        # The full schema is now applied (head 13 + journal_id columns + cursor). A
        # ``_target_path`` build (rebuild scratch) stamps the epoch DIRECTLY (no
        # export — the rebuild folds the journal itself). A real legacy install runs
        # the cutover: export history to a bootstrap segment, stamp ``journal_id`` on
        # every row, advance the cursor, and stamp the epoch — all atomic (spec §8).
        # Under test mode (epoch disabled) neither runs, so the DB stays at
        # len(registry) for the migration-framework harness.
        if _epoch_engaged:
            if _target_path is not None:
                conn.execute(f"PRAGMA user_version = {STATS_INDEX_EPOCH}")
                conn.commit()
            elif conn.execute("PRAGMA user_version").fetchone()[0] == LEGACY_STATS_HEAD:
                # Cut over ONLY once the legacy dispatcher reached the export baseline
                # (head 13). A DEFERRED migration (MigrationGateNotMet — e.g. the
                # 008/009/010 recompute gate) leaves user_version < 13; skip the
                # cutover so the next open retries the dispatcher first, then cuts over
                # (spec §8 step 1: "run any pending legacy stats migrations, reaching
                # the export baseline"). Never journal a pre-recompute stats shape.
                try:
                    importlib.import_module("_cctally_journal").run_cutover(conn)
                except BaseException:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise
                if conn.execute("PRAGMA user_version").fetchone()[0] \
                        == PRE_ACCOUNT_STATS_EPOCH:
                    conn.close()
                    raise _OldStatsEpoch
            # #1050 §4.3: the fresh, scratch and cutover schema apply install
            # the content-revision objects once the store is at the epoch, so
            # a scratch replay is tracked from its first row and is published
            # with them. After the cutover rather than before it: the
            # cutover's `journal_id` stamping is bookkeeping, and tracking it
            # would only cost one trigger per legacy row. A legacy store that
            # a deferred migration keeps below the epoch is not installed.
            if conn.execute(
                "PRAGMA user_version"
            ).fetchone()[0] == STATS_INDEX_EPOCH:
                _ensure_stats_content_revision(
                    conn, live=_target_path is None)
        _cctally_store.apply_writer_temp_store(conn)
        return conn


def _ensure_stats_content_revision(conn, *, live: bool) -> str:
    """#1050: install or repair stats.db's content-revision objects (the pure
    kernel `_lib_stats_content_revision`, a proven leaf). A `current` store is
    two reads; contention leaves the store as it is for the next open."""
    # #787 spec 5.1: owner entry, guarded in its own frame.
    require_capability("STARTUP", entry="_ensure_stats_content_revision")
    import _lib_stats_content_revision
    return _lib_stats_content_revision.ensure_stats_content_revision(
        conn, live=live)


# === WeekRef cluster ================================================


#: The epoch-1013 column set of `week_reset_events`, in declaration order.
#: `_rebuild_retired_week_reset_uniqueness` copies the intersection of this and
#: whatever the existing table has, so a column added later in the schema apply
#: (`journal_id`) is simply re-added afterwards by its own guarded ALTER.
_WEEK_RESET_EVENT_COLUMNS = (
    "id", "detected_at_utc", "old_week_end_at", "new_week_end_at",
    "effective_reset_at_utc", "observed_pre_credit_pct", "account_key",
    "origin_observation_id",
)


def _rebuild_retired_week_reset_uniqueness(conn) -> bool:
    """Rebuild `week_reset_events` without its retired table-level UNIQUE.

    #750 S3 §1.7. Epoch 1013 moved identity onto the originating observation
    and expresses it as two PARTIAL unique indexes, which one table-level
    constraint cannot represent. A table created by an older binary still
    carries `UNIQUE(account_key, old_week_end_at, new_week_end_at)`, and
    `CREATE TABLE IF NOT EXISTS` is a no-op against it, so the constraint would
    survive the cutover and keep refusing a second genuine in-place credit.

    Idempotent by construction: the trigger is the presence of a UNIQUE
    CONSTRAINT index (`PRAGMA index_list` origin `'u'`), which only a
    table-level UNIQUE creates and which the rebuilt shape does not have, so a
    second call is a no-op. Row ids are preserved, because the cutover stamps
    `journal_id = b:week_reset_events:<rowid>` from them and a renumbering
    would give the same physical facts new logical identities.

    Returns True when it rebuilt.
    """
    try:
        columns = [str(row[1]) for row in
                   conn.execute("PRAGMA table_info(week_reset_events)")]
        if not columns:
            return False
        constrained = any(
            str(row[3]) == "u"
            for row in conn.execute("PRAGMA index_list(week_reset_events)")
        )
    except sqlite3.DatabaseError:
        return False
    if not constrained:
        return False
    carried = [name for name in _WEEK_RESET_EVENT_COLUMNS if name in columns]
    column_list = ", ".join(carried)
    conn.execute(
        """
        CREATE TABLE week_reset_events__rebuild_1013 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at_utc        TEXT NOT NULL,
            old_week_end_at        TEXT NOT NULL,
            new_week_end_at        TEXT NOT NULL,
            effective_reset_at_utc TEXT NOT NULL,
            observed_pre_credit_pct REAL,
            account_key TEXT NOT NULL DEFAULT 'unattributed',
            origin_observation_id TEXT
        )
        """
    )
    conn.execute(
        f"INSERT INTO week_reset_events__rebuild_1013 ({column_list}) "
        f"SELECT {column_list} FROM week_reset_events"
    )
    conn.execute("DROP TABLE week_reset_events")
    conn.execute(
        "ALTER TABLE week_reset_events__rebuild_1013 "
        "RENAME TO week_reset_events"
    )
    return True


def _canonicalize_optional_iso(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    s = value.strip()
    if s == "":
        return None
    normalized = _normalize_week_boundary_dt(parse_iso_datetime(s, label)).astimezone(dt.timezone.utc)
    return normalized.isoformat(timespec="seconds")


@dataclass(frozen=True)
class WeekRef:
    week_start: dt.date
    week_end: dt.date | None
    week_start_at: str | None
    week_end_at: str | None
    key: str


def make_week_ref(
    week_start_date: str,
    week_end_date: str | None,
    week_start_at: str | None = None,
    week_end_at: str | None = None,
) -> WeekRef:
    week_start = dt.date.fromisoformat(week_start_date)
    week_end = dt.date.fromisoformat(week_end_date) if week_end_date else None
    start_at = _canonicalize_optional_iso(week_start_at, "weekStartAt")
    end_at = _canonicalize_optional_iso(week_end_at, "weekEndAt")

    return WeekRef(
        week_start=week_start,
        week_end=week_end,
        week_start_at=start_at,
        week_end_at=end_at,
        key=week_start.isoformat(),
    )


# === Usage lookup ===================================================


def _get_latest_row_for_week(
    conn: sqlite3.Connection,
    table_name: str,
    week_ref: WeekRef,
    as_of_utc: str | None = None,
    *,
    account_key: str | None = None,
    since_utc: str | None = None,
    before_utc: str | None = None,
    exclude_held: bool = False,
) -> sqlite3.Row | None:
    """Latest week row from a weekly snapshot table.

    ``exclude_held`` (#769 S11, #824) drops `weekly_observation_held = 1` rows.
    It is bound to the CALLER rather than applied unconditionally because this
    primitive serves two tables: `weekly_usage_snapshots` has the column and
    `weekly_cost_snapshots` does not, so an unconditional predicate would make
    every cost lookup raise. `get_latest_usage_for_week` passes it; the cost
    wrapper in `bin/_cctally_milestones.py` does not.

    ``account_key`` (#341): ``None`` = the account-blind merged read (today's
    behavior, byte-stable); a real key scopes to that account's rows — the
    ``--account`` render consumers and the write-path milestone-cost read (P2-1)
    pass it explicitly.

    ``since_utc`` / ``before_utc`` (#750 S4 spec §1.2) bound the read to ONE
    billing cycle of a credited week: ``since_utc`` is INCLUSIVE and
    ``before_utc`` is EXCLUSIVE, which is `_aggregate_weekly`'s
    ``[start_ts, end_ts)`` convention, so a snapshot captured exactly at a
    credit instant lands in the same segment as an entry stamped there.

    ``as_of_utc`` keeps its inclusive ``<=`` unchanged. It is a different
    quantity — the caller's global freshness bound — and other callers reach
    this primitive with it and no segment bounds
    (`bin/_cctally_sync_week.py`, and `get_latest_cost_for_week` in
    `bin/_cctally_milestones.py`, which reaches it for the cost table).
    Redefining it would move them."""
    preds = ["week_start_date = ?"]
    params: list = [week_ref.week_start.isoformat()]
    if as_of_utc is not None:
        # `unixepoch(...)` here too, for the reason the `since_utc` comment
        # below gives: a lexical compare disagrees with an instant compare on
        # two spellings of one moment, and the two consumers of this table
        # would then read different rows. `captured_at_utc` is stamped at
        # seconds precision (`now_utc_iso`), so the conversion loses nothing.
        preds.append("unixepoch(captured_at_utc) <= unixepoch(?)")
        params.append(as_of_utc)
        # One consequence, stated because a sibling reader of this table
        # disagrees with it on purpose: `unixepoch()` is NULL on an
        # unparseable `captured_at_utc`, so such a row fails this predicate
        # and sorts LAST under the DESC below. It is excluded here, and
        # `latest_usage_by_segment` excludes it too, because both answer which
        # single row a cycle owns and a row whose instant is unknown cannot be
        # placed in one. `_floored_week_max` RETAINS it, because it answers a
        # week's maximum and dropping a row would understate that. Neither is
        # a bug; the reasons are recorded at both sites.
    if since_utc is not None:
        # INCLUSIVE lower: the cut instant belongs to the segment that STARTS
        # there (spec §1.2). Without it a credited tail with no post-cut
        # capture returns the latest PRE-cut reading — a percent from the
        # previous cycle — instead of being reported as missing.
        #
        # `unixepoch(...)`, never a lexical compare. `captured_at_utc` is
        # written in more than one offset spelling across the tree, and
        # `'…+00:00' < '…Z'` is TRUE for one instant written two ways: a
        # capture stamped exactly at a credit would then fall in the
        # PREDECESSOR, which is precisely the ownership rule §1.2 fixes. The
        # same defence `_reset_aware_floor` and `_latest_reset_event_for_end`
        # already document.
        preds.append("unixepoch(captured_at_utc) >= unixepoch(?)")
        params.append(since_utc)
    if before_utc is not None:
        # EXCLUSIVE upper: mirrors `_aggregate_weekly`'s [start, end).
        preds.append("unixepoch(captured_at_utc) < unixepoch(?)")
        params.append(before_utc)
    if account_key is not None:
        preds.append("account_key = ?")
        params.append(account_key)
    if exclude_held:
        preds.append("weekly_observation_held = 0")
    # Ordered by the PARSED instant, matching how `latest_usage_by_segment`
    # ranks the same rows. A lexical `captured_at_utc DESC` and an instant
    # ranking disagree on two spellings of one moment, so the two consumers of
    # `weekly_usage_snapshots` could pick different rows for one segment. `id`
    # stays the deterministic tie-breaker, which it already was.
    return conn.execute(
        f"SELECT * FROM {table_name} WHERE " + " AND ".join(preds)
        + " ORDER BY unixepoch(captured_at_utc) DESC, id DESC LIMIT 1",
        tuple(params),
    ).fetchone()


def _latest_reset_event_for_end(
    conn: sqlite3.Connection,
    new_week_end_at: str,
    *,
    account_key: str | None,
    as_of_utc: "str | None" = None,
) -> "sqlite3.Row | None":
    """The ACTIVE segment's `week_reset_events` row for a week end, or None.

    #750 S3 B3. One chokepoint for the read sites that ask "which segment
    of this week is the live one", because they disagreed with each other and
    all were wrong in the same direction.

    The order is `unixepoch(effective_reset_at_utc) DESC, id DESC`. The
    instant is the semantic cycle boundary, so it is what decides; `id` is
    only a deterministic tie-breaker for two rows recording the same instant,
    and ordering on it ALONE answers "whichever row was written last", which
    a backfill can make the older reset. `unixepoch(...)`, never a lexical
    compare: the column carries mixed offset spellings and a textual ORDER BY
    mis-orders them on a non-UTC host, the same defence
    `_reset_aware_floor` documents.

    ``account_key`` scopes the read; ``None`` is the explicit merged read and
    is byte-stable on a single-account install. It matters because the match
    is on the end instant alone, and two accounts hold weeks that share one.

    ``as_of_utc`` restricts the answer to segments already in effect at that
    capture instant, which is what the milestone WRITER asks (#750 S3, Unit B
    review): a crossing belongs to the segment that was live when it was
    observed, not to one credited afterwards. It narrows the question rather
    than changing it, so the ordering is the same ordering — the writer kept
    its own `ORDER BY id DESC` copy of this query and therefore stamped
    `percent_milestones.reset_event_id` with a segment
    `cmd_percent_breakdown` does not filter on, and the milestone rendered
    nowhere.
    """
    acct_pred = "" if account_key is None else " AND account_key = ?"
    acct_params: tuple = () if account_key is None else (account_key,)
    as_of_pred = ""
    as_of_params: tuple = ()
    if as_of_utc is not None:
        as_of_pred = " AND unixepoch(effective_reset_at_utc) <= unixepoch(?)"
        as_of_params = (as_of_utc,)
    # The columns are NAMED rather than taken with `SELECT *`. `week_reset_
    # events` is an epoch-versioned table that has already gained and lost
    # columns (epoch 1013 added `origin_observation_id` and retired a
    # constraint), and under `*` a column that goes away fails at whichever
    # consumer happens to read it, one call frame away from the query. Named,
    # it fails here. This is the read set: `id` is the segment identity
    # `percent-breakdown` filters milestones on, `effective_reset_at_utc` is
    # the boundary `_diff_resolve_anchor` moves the window start to, and the
    # remaining three are the row's own identity for a caller that needs it.
    return conn.execute(
        f"""
        SELECT id, account_key, old_week_end_at, new_week_end_at,
               effective_reset_at_utc
        FROM week_reset_events
        WHERE new_week_end_at = ?{acct_pred}{as_of_pred}
        ORDER BY unixepoch(effective_reset_at_utc) DESC, id DESC
        LIMIT 1
        """,
        (new_week_end_at,) + acct_params + as_of_params,
    ).fetchone()


def _ordered_in_place_cuts(
    cuts: "list[tuple[dt.datetime, str]] | None",
    week_start_at: str | None,
    week_end_dt: dt.datetime,
) -> "list[tuple[dt.datetime, str]]":
    """The week's in-place cuts, strictly inside it, deduplicated and ascending.

    #750 S3 B2. Deduplication is on the parsed INSTANT rather than on the
    stored text, because two rows can spell one instant in different offsets.
    A cut on either boundary would emit a zero-width segment, which is not a
    billing cycle, so both bounds are strict.

    The two bounds degrade INDEPENDENTLY (#750 S3, Unit B review). When the
    week's own start is absent or unparseable the lower bound cannot be
    tested, and the cut is admitted, as it was before this filter existed.
    The upper bound is a different quantity and the caller always has it, so
    it still applies: skipping it alongside the lower one admitted a cut at or
    after the week's end, and the tail `[cn, end)` it produced was inverted or
    zero-width. That asymmetry was inherited from the two per-applier copies
    rather than chosen.

    ``week_start_at`` is the week's EFFECTIVE start — the caller passes the
    boundary shift when the week carries one, so a cut that predates the shift
    falls outside this week and is rejected rather than producing a head
    segment that runs backwards. It is a raw ISO string rather than a `WeekRef`
    or a `SubWeek`, because BOTH appliers apply this same bound and they had
    two identical copies of it, neither with a test, until the Unit B review.
    It lives here, beside `_latest_reset_event_for_end`, because the two
    together are the whole of "which reset bounds this segment".
    """
    if not cuts:
        return []
    start_dt = None
    if week_start_at:
        try:
            start_dt = parse_iso_datetime(week_start_at, "week_start_at")
        except ValueError:
            start_dt = None
    ordered: list[tuple[dt.datetime, str]] = []
    seen: set = set()
    for cut_dt, cut_raw in sorted(cuts, key=lambda c: c[0]):
        if cut_dt in seen:
            continue
        if cut_dt >= week_end_dt:
            continue
        if start_dt is not None and cut_dt <= start_dt:
            continue
        seen.add(cut_dt)
        ordered.append((cut_dt, cut_raw))
    return ordered


def in_place_cut_instants(
    conn: sqlite3.Connection, *, account_key: "str | None",
) -> "frozenset[dt.datetime]":
    """This account's admitted in-place cut instants, UTC-aware.

    #750 S4 spec §1.1. The consumer-side twin of what both appliers decide
    internally, so `build_weekly_view` and `build_trend_view` cannot drift
    apart from each other or from the appliers (invariant 1). Five details
    make it equivalent to them, and each one decides a real case:

    * the in-place TEST is RAW string equality on the unparsed columns,
      matching `_apply_reset_events_to_subweeks`
      (bin/_lib_subscription_weeks.py) and `_apply_reset_events_to_weekrefs`
      (bin/_cctally_weekrefs.py). NOT `unixepoch()`, and NOT
      `_LEGACY_IN_PLACE_SHAPE` — that predicate is for legacy-row detection
      and additionally admits the pre-v1.7.2 `(cur_end, cur_end)` shape,
      which the appliers do not split. A canonicalizing test would bound
      segments neither applier cut, on rows whose two columns spell one
      instant in two offsets;
    * the per-week grouping parses `new_week_end_at`, because that column
      carries mixed offset spellings, and it is what bounds each cut against
      its own week's end;
    * the read is account-scoped, exactly as both appliers scope theirs;
    * cut instants are deduplicated BY INSTANT and kept unrounded;
    * a cut at or after its week's end, or at or before a boundary shift
      that moved that week's start, is rejected through the same
      `_ordered_in_place_cuts` both appliers call.

    The rows are ordered the way `_latest_reset_event_for_end` orders, and
    the boundary-shift lower bound is taken with `setdefault`, because that
    is how both appliers pick the single row that moves a week's start.

    The RESULT is flat rather than keyed by week, because no consumer can
    reliably name a week's end: `_apply_overlap_clamp_to_subweeks` and a
    boundary-shift event both move a tail's end away from
    `new_week_end_at` after the appliers have run. `credited_segment_cuts`
    is what binds these instants to one week's segments, and it also supplies
    the remaining lower bound — the week's own start on an unshifted week,
    which `week_reset_events` does not record.

    An absent `week_reset_events` table yields an empty set: a render-path
    consumer of an optional table degrades to "this install recorded no
    credit" rather than raising.
    """
    have_table = conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type IN ('table','view') AND name = 'week_reset_events'"
    ).fetchone()
    if have_table is None:
        return frozenset()
    acct_pred = "" if account_key is None else " WHERE account_key = ?"
    acct_params: tuple = () if account_key is None else (account_key,)
    try:
        rows = conn.execute(
            "SELECT old_week_end_at, new_week_end_at, effective_reset_at_utc "
            "FROM week_reset_events" + acct_pred
            + " ORDER BY unixepoch(effective_reset_at_utc) DESC, id DESC",
            acct_params,
        ).fetchall()
    except sqlite3.OperationalError:
        # A stats.db predating the `account_key` column (#620 S1): an install
        # whose migrations have not run, or a dev binary that refused the prod
        # forward-migration (#142). Withholding is the degradation, exactly as
        # `_projects_week_grid` withholds on the same predicate — never a
        # retry without the scope, which would let one account's credit bound
        # another account's segment.
        return frozenset()
    # `post_map` is the boundary shift that moves a week's START; it is the
    # lower bound every cut of that week must fall after. Only a NON-in-place
    # row plays that role, which is the same split both appliers make.
    post_map: dict[dt.datetime, str] = {}
    cuts_raw: dict[dt.datetime, list[tuple[dt.datetime, str]]] = {}
    for r in rows:
        raw_eff = r["effective_reset_at_utc"]
        try:
            new_dt = parse_iso_datetime(r["new_week_end_at"], "evt.new_end")
        except (TypeError, ValueError):
            continue
        if r["old_week_end_at"] == raw_eff:
            try:
                eff_dt = parse_iso_datetime(raw_eff, "evt.eff")
            except (TypeError, ValueError):
                continue
            cuts_raw.setdefault(new_dt, []).append((eff_dt, raw_eff))
        else:
            post_map.setdefault(new_dt, raw_eff)
    out: set[dt.datetime] = set()
    for end_dt, cuts in cuts_raw.items():
        for cut_dt, _raw in _ordered_in_place_cuts(
                cuts, post_map.get(end_dt), end_dt):
            out.add(cut_dt.astimezone(dt.timezone.utc))
    return frozenset(out)


def credited_segment_cuts(
    segment_starts, cut_instants,
) -> "frozenset[dt.datetime]":
    """The cut instants that bound ONE week's emitted segments (#750 S4 §1.1).

    ``segment_starts`` are the post-applier start instants of every segment
    sharing one week identity — `SubWeek.start_date` for the subweeks
    consumers, `WeekRef.key` for the trend one. ``cut_instants`` is
    `in_place_cut_instants`. The result is empty for an uncredited week, so
    ``bool(...)`` is the credited predicate and membership is the per-segment
    bounded predicate.

    A week's segments are matched to their cuts by their STARTS, never by the
    week's end. Both appliers emit ``[start, c1)``, each ``[ci, ci+1)`` and
    ``[cn, end)``, so every cut is verbatim the start of the segment that
    follows it, while the LAST segment's end is the week end — and two
    ordinary mechanisms move that end away from the `new_week_end_at` the
    events table records. `_apply_overlap_clamp_to_subweeks` runs after the
    reset applier and pulls a tail's end back to the successor's anchor when
    that anchor drifted earlier, and a boundary-shift event whose
    `old_week_end_at` is this week's end rewrites the end to the shift
    instant. Keyed on the week end, the lookup then matched nothing, the week
    read as uncredited, and BOTH cycles resolved to the week's latest
    observation — the post-credit reading on the pre-credit cycle, which is
    #731 / #736 back in full, and silently.

    The EARLIEST start is excluded, which is not a formality: it is the
    week's own effective start, and both appliers reject a cut at or before
    it (`_ordered_in_place_cuts`, called with the boundary shift when the
    week carries one and with the week's own start when it does not). The
    helper cannot apply that lower bound itself, because `week_reset_events`
    records no week start; here the segments supply it, so the rule holds on
    a shifted and an unshifted week alike.
    """
    ordered = sorted({s for s in segment_starts if s is not None})
    return frozenset(s for s in ordered[1:] if s in cut_instants)


def canonical_capture_bound(value_dt: "dt.datetime") -> str:
    """A segment bound spelled the way ``captured_at_utc`` is stored.

    UTC, whole seconds, ``Z``. SQLite compares those lexicographically, so a
    bound written in another offset would order wrongly against the stored
    column. One definition, shared by every consumer that bounds a segment.
    """
    return (
        value_dt.astimezone(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _segment_instant(value: "str | None") -> "dt.datetime | None":
    if not value:
        return None
    try:
        return parse_iso_datetime(
            value, "subweek.bound").astimezone(dt.timezone.utc)
    except (TypeError, ValueError):
        return None


_SEGMENT_BOUNDS_MEMO: dict = {}


def reset_segment_bounds_memo() -> None:
    _SEGMENT_BOUNDS_MEMO.clear()


def segment_capture_bounds(
    conn: sqlite3.Connection, subweeks, *, account_key: "str | None",
    memo_legs: "tuple | None" = None, store: "str | None" = None,
) -> "dict[str, tuple[str | None, str | None]]":
    """``_segment_capture_bounds``, reused while ``memo_legs`` hold (#862).

    The bounds read only ``week_reset_events`` and ``weekly_credit_floors``,
    which the dispatch signature's reset signal (inserts and deletes of both)
    and Claude content revision (in-place rewrites) certify; ``memo_legs`` are
    those legs as the build read them, ``None`` (no reuse) otherwise. Keyed
    also by the store, the account and every segment's identity and bounds.
    ``store`` is the main file of ``conn`` when the caller already read it
    (#1218); a reuse then reads nothing.
    """
    segments = list(subweeks)
    if memo_legs is None:
        return _segment_capture_bounds(conn, segments,
                                       account_key=account_key)
    if not store:
        try:
            store = next((str(row[2]) for row in conn.execute(
                "PRAGMA database_list") if row[1] == "main"), None)
        except sqlite3.Error:
            store = None
    if not store:
        return _segment_capture_bounds(conn, segments,
                                       account_key=account_key)
    key = (memo_legs, store, account_key, tuple(
        (sw.segment_key, sw.start_ts, sw.end_ts, sw.start_date.isoformat())
        for sw in segments))
    held = _SEGMENT_BOUNDS_MEMO.get("bounds")
    if held is not None and held[0] == key:
        return dict(held[1])
    value = _segment_capture_bounds(conn, segments, account_key=account_key)
    _SEGMENT_BOUNDS_MEMO["bounds"] = (key, dict(value))
    return value


def _segment_capture_bounds(
    conn: sqlite3.Connection, subweeks, *, account_key: "str | None",
) -> "dict[str, tuple[str | None, str | None]]":
    """``{SubWeek.segment_key -> (since_utc, before_utc)}`` (#750 S4 §2.1).

    ``since_utc`` is INCLUSIVE and ``before_utc`` EXCLUSIVE, which is
    `_aggregate_weekly`'s ``[start, end)``, so an observation captured exactly
    at a credit instant lands in the same cycle as an entry stamped there.

    Only a segment whose END is an in-place cut carries an upper bound. The
    lower bound is the LATER of two things, and is ``None`` when neither
    applies:

    * the segment's own start, when its week was credited. That is §1.2's
      rule, and on the tail it is what makes a cycle with no post-cut
      observation report as MISSING instead of resolving to the previous
      cycle's reading;
    * the latest `week_reset_events` / `weekly_credit_floors` instant lying
      inside this segment's own interval. That is `_reset_aware_floor`, the
      chokepoint every other clamp site consults, called per SEGMENT rather
      than per week. Scoped to the week, its
      automatic leg discarded pre-credit captures for BOTH segments and so
      erased the very pre-credit reading it was meant to preserve; scoped to
      the segment it lands on the tail alone, where it agrees with the first
      clause. On a boundary-shifted week it still floors at the shift, and a
      manual `record-credit` floor — written under the same-window model,
      which re-anchors nothing and creates no segment — still raises the
      bound of the segment it falls in.

    A segment of a plain uncredited week therefore has NO lower bound, which
    is what `weekly` does. Imposing one would discard an observation captured
    a little BEFORE its week's anchor — the mirror of the post-boundary
    capture jitter the weekly surfaces already tolerate, and a real shape in
    the fixtures.
    """
    segments = list(subweeks)
    if not segments:
        return {}
    cut_instants = in_place_cut_instants(conn, account_key=account_key)
    by_date: dict = {}
    for sw in segments:
        by_date.setdefault(sw.start_date.isoformat(), []).append(sw)

    out: dict = {}
    for _date_key, group in by_date.items():
        # Matched by the segments' own STARTS — a cut is verbatim the start
        # of the segment that follows it, while a tail's END can be moved
        # after the appliers run by the overlap clamp or a boundary shift.
        week_cuts = credited_segment_cuts(
            (_segment_instant(sw.start_ts) for sw in group), cut_instants)
        credited = bool(week_cuts)
        for sw in group:
            start_dt = _segment_instant(sw.start_ts)
            end_dt = _segment_instant(sw.end_ts)
            lower = start_dt if (credited and start_dt is not None) else None
            # The floor comes from the SAME chokepoint every other clamp site
            # consults, called with this SEGMENT's bounds rather than the
            # week's. Scoped to the week, its reset leg discarded pre-credit
            # captures for both cycles; scoped to the segment it lands on the
            # tail alone. The returned instant is re-checked against the
            # segment interval because the manual `weekly_credit_floors` leg
            # is keyed on the week's date and carries no interval bound of
            # its own.
            try:
                floor_dt = _segment_instant(_reset_aware_floor(
                    conn, sw.start_date.isoformat(), sw.start_ts, sw.end_ts,
                    account_key=account_key,
                ))
            except sqlite3.OperationalError:
                # A store with neither floor table: an install whose
                # migrations have not run, or a unit fixture holding only the
                # snapshot table. The leg is absent, not wrong.
                floor_dt = None
            if floor_dt is not None:
                inside = (
                    (start_dt is None or floor_dt >= start_dt)
                    and (end_dt is None or floor_dt < end_dt)
                )
                if inside and (lower is None or floor_dt > lower):
                    lower = floor_dt
            before = (
                canonical_capture_bound(end_dt)
                if (end_dt is not None and end_dt in week_cuts) else None
            )
            out[sw.segment_key] = (
                canonical_capture_bound(lower) if lower is not None else None,
                before,
            )
    return out


def weekly_held_exclusion(conn, *, prefix: str = " AND ") -> str:
    """``AND weekly_observation_held = 0``, or empty on a store without it.

    Omitting the predicate where the column is absent is not a compromise: the
    column arrived with epoch 1015, and a store that does not carry it cannot
    contain a held row, so the filtered and unfiltered populations are
    identical. Production never takes that branch — `open_db` raises
    `StatsEpochRebuildDeferred` on an epoch-mismatched store before any read,
    and a legacy store gains the column at the schema apply — but several
    hand-built fixture stores stop short of the current schema, and the readers
    that use this already tolerate an older shape by design.
    """
    try:
        cols = {str(row[1]) for row in
                conn.execute("PRAGMA table_info(weekly_usage_snapshots)")}
    except sqlite3.Error:
        return ""
    if "weekly_observation_held" not in cols:
        return ""
    return f"{prefix}weekly_observation_held = 0"


def latest_usage_by_segment(
    conn: sqlite3.Connection, subweeks, *,
    account_key: "str | None" = None,
    as_of_utc: "str | None" = None,
    rows=None,
    bounds: "dict[str, tuple[str | None, str | None]] | None" = None,
) -> "dict[str, float | None]":
    """``{SubWeek.segment_key -> the latest weekly_percent in that cycle}``.

    #750 S4 §2.1. One value per SEGMENT identity, never per calendar date:
    `_load_week_snapshots` returned ``{week_start_utc -> max(weekly_percent)}``
    keyed on `weekly_usage_snapshots.week_start_at`, so on a credited week the
    post-credit segment matched nothing and the pre-credit one received the
    post-credit reading (#731). A segment with no observation inside its own
    interval maps to ``None`` rather than borrowing a neighbour's.

    LATEST, not MAX. "weekly_percent is monotonic within a week" is true of a
    billing CYCLE and false of a credited week, which is why the dashboard
    projects query already reads the latest row. Taking the maximum would lock
    a credited week's attribution to the pre-credit high-water mark forever.
    Inside one cycle the two agree.

    It takes the CALLER's connection: `_load_week_snapshots` opened its own
    while the dashboard already holds a transaction, and a reducer that opened
    its own would give the dashboard a second, possibly inconsistent read.

    ``rows`` lets a caller that has already fetched and resolved its own rows
    hand them over as ``(segment_key, captured_at_utc, row_id,
    weekly_percent)`` tuples; the bound and latest-wins decisions still happen
    here, so the two consumers share them rather than each reimplementing.
    ``bounds`` (#1218) is ``segment_capture_bounds`` for these segments and
    this account when the caller already read it; ``None`` reads it here.
    """
    segments = list(subweeks)
    if not segments:
        return {}
    if bounds is None:
        bounds = segment_capture_bounds(
            conn, segments, account_key=account_key)
    by_date: dict = {}
    for sw in segments:
        by_date.setdefault(sw.start_date.isoformat(), []).append(sw)

    if rows is None:
        placeholders = ",".join("?" for _ in by_date)
        acct_pred = "" if account_key is None else " AND account_key = ?"
        acct_params: tuple = () if account_key is None else (account_key,)
        try:
            fetched = conn.execute(
                # Held rows are excluded because this is a weekly read.
                # `_get_latest_row_for_week` and `_floored_week_max` exclude
                # them for the same stated reason — the three answer which
                # single row a cycle owns, so they must agree, and two of them
                # excluding held rows while this one admitted them is what
                # review finding F1 caught (#769 S11, #824). A store predating
                # the column raises OperationalError and takes the fallback
                # below, exactly as it does for `account_key`.
                "SELECT week_start_date, captured_at_utc, id, weekly_percent "
                "FROM weekly_usage_snapshots "
                f"WHERE week_start_date IN ({placeholders}) "
                f"AND weekly_percent IS NOT NULL"
                f"{weekly_held_exclusion(conn)}{acct_pred}",
                tuple(by_date) + acct_params,
            ).fetchall()
        except sqlite3.OperationalError:
            # No table, or a stats.db predating `account_key` (#620 S1).
            # Withholding is the degradation: retrying unscoped would sum
            # another account's percentage into an account-filtered total.
            return {sw.segment_key: None for sw in segments}
        candidates = []
        for wsd, captured, row_id, pct in fetched:
            for sw in by_date.get(str(wsd), ()):
                candidates.append((sw.segment_key, captured, row_id, pct))
    else:
        candidates = list(rows)

    # Bounds are compared as INSTANTS, never as strings. `captured_at_utc` is
    # written in more than one offset spelling across the tree, and
    # `'…+00:00' < '…Z'` is TRUE for one instant written two ways — a capture
    # stamped exactly at a credit would land in the PREDECESSOR, inverting
    # §1.2's ownership rule. `tests/fixtures/project/credited-week` is written
    # in the `+00:00` spelling and is where this surfaced.
    bound_instants = {
        key: (_segment_instant(since), _segment_instant(before))
        for key, (since, before) in bounds.items()
    }
    as_of_dt = _segment_instant(as_of_utc)
    best: dict = {}
    for segment_key, captured, row_id, pct in candidates:
        if pct is None or not captured:
            continue
        captured_dt = _segment_instant(captured)
        if captured_dt is None:
            continue
        since, before = bound_instants.get(segment_key, (None, None))
        if as_of_dt is not None and captured_dt > as_of_dt:
            continue
        if since is not None and captured_dt < since:
            continue
        if before is not None and captured_dt >= before:
            continue
        rank = (captured_dt, row_id if row_id is not None else -1)
        current = best.get(segment_key)
        if current is None or rank > current[0]:
            best[segment_key] = (rank, float(pct))
    return {
        sw.segment_key: (best[sw.segment_key][1]
                         if sw.segment_key in best else None)
        for sw in segments
    }


def _reset_aware_floor(
    conn: sqlite3.Connection,
    week_start_date: str,
    week_start_at: str,
    week_end_at: str,
    *,
    account_key: str | None,
) -> str | None:
    """Return the latest in-week clamp floor (an ISO timestamp) across BOTH
    `week_reset_events` and `weekly_credit_floors`, or None when neither has a
    row for this week.

    ``account_key`` (#341, review finding 11): MANDATORY account context — no
    silent global fallback. A real key scopes both legs to that account's
    reset/credit rows (so one account's mid-week credit never clamps another's
    week); ``None`` is the explicit "all accounts" (merged) read used by the
    analytics floor path, byte-identical to today on a single-account install.

    This is the single chokepoint the four clamp sites consult to floor the
    current 7d % to the most-recent in-place credit / reset effective moment
    (record-credit M2, issue #209, spec §4a). The first three take a MAX:
      - statusline `_hwm_clamp` 7d (bin/_cctally_statusline.py)
      - the record-usage write-site monotonic clamp (bin/_cctally_record.py)
      - `_resolve_reset_aware_hwm` (the --from default helper)

    The fourth is `project`, and #750 S4 §2.1 changed how it consults this
    function. It used to reach here through `_load_week_snapshots`'s per-week
    MAX; that helper (bin/_cctally_project.py) is now a thin wrapper taking no
    maximum at all, and the floor is resolved per SEGMENT from
    `segment_capture_bounds` (bin/_cctally_core.py) with that segment's own
    bounds rather than the week's. The floor still decides which captures a
    cycle may read; it no longer decides a per-week maximum.

    A `week_reset_events` row counts iff its `effective_reset_at_utc` falls in
    `[week_start_at, week_end_at)`; a `weekly_credit_floors` row counts iff its
    `week_start_date` matches (record-credit always stamps `effective_at_utc`
    inside the week, validated at plan-build time).

    The latest floor wins via `ORDER BY unixepoch(floor_at) DESC LIMIT 1` —
    `unixepoch()`, NOT a textual `MAX(...)`: the two legs carry mixed offset
    spellings (`Z` / `+00:00`), and a lexical MAX would silently mis-order them
    on a non-UTC host (the same gotcha as the statusline clamp / 5h-block
    cross-reset flag; see the comment at bin/_cctally_statusline.py)."""
    acct_pred = "" if account_key is None else " AND account_key = ?"
    reset_params: tuple = (week_start_at, week_end_at) + (
        () if account_key is None else (account_key,))
    floor_params: tuple = (week_start_date,) + (
        () if account_key is None else (account_key,))
    row = conn.execute(
        f"""
        SELECT floor_at FROM (
            SELECT effective_reset_at_utc AS floor_at
              FROM week_reset_events
             WHERE unixepoch(effective_reset_at_utc) >= unixepoch(?)
               AND unixepoch(effective_reset_at_utc) <  unixepoch(?){acct_pred}
            UNION ALL
            SELECT effective_at_utc AS floor_at
              FROM weekly_credit_floors
             WHERE week_start_date = ?{acct_pred}
        )
        ORDER BY unixepoch(floor_at) DESC
        LIMIT 1
        """,
        reset_params + floor_params,
    ).fetchone()
    return row[0] if row and row[0] else None


def _floored_week_max(conn, rows, *, account_key=None):
    """Return {week_key -> per-week reset-aware-floored maximum weekly_percent}.

    ``rows`` is an iterable of
      (week_key, week_start_date, week_start_at, week_end_at,
       captured_at_utc, weekly_percent).

    Two-pass so floor resolution is independent of row order (#290): pass 1
    buckets rows per ``week_key`` and canonicalizes each week's first non-NULL
    (week_start_at, week_end_at) + its week_start_date; pass 2 resolves
    ``_reset_aware_floor`` once per week (keyed on week_start_date) and drops
    captures earlier than that floor before taking the week's maximum
    ``weekly_percent``. ``week_key`` is the caller's aggregation key (1:1 with a
    week); floor identity is week_start_date, so a NULL-bound legacy row cannot
    suppress the reset-event leg for a later anchored row of the same week.

    A NULL ``weekly_percent`` row is skipped. An unparseable ``captured_at_utc``
    under an active floor is RETAINED here (epoch unknown), and that is a
    DELIBERATE divergence from the two segment-scoped readers of the same
    table: `_get_latest_row_for_week` compares and orders with `unixepoch()`,
    which is NULL on an unparseable value, so such a row fails every bound
    predicate and sorts last under DESC; `latest_usage_by_segment` parses in
    Python and skips what will not parse. Those two answer "which single row
    does this cycle own?", where admitting a row whose instant is unknown would
    attribute it to an arbitrary cycle. This function answers "what is this
    week's maximum?", where dropping a row would silently lower the answer, and
    it is the pre-S4 behaviour of every MAX-clamp consumer. The claim that this
    matches ``_cctally_project._load_week_snapshots`` is no longer true: that
    helper now delegates to `latest_usage_by_segment` and therefore skips.
    All-NULL bounds resolve credit-floor-leg-only (the reset leg is inert:
    unixepoch(NULL) is NULL).
    A week whose every in-scope row is pre-floor is absent from the result.
    """
    # Pass 1: bucket + canonicalize bounds.
    buckets: dict = {}
    for wk, wsd, ws_at, we_at, cap, pct in rows:
        if pct is None:
            continue
        b = buckets.get(wk)
        if b is None:
            buckets[wk] = {
                "wsd": wsd, "ws_at": ws_at, "we_at": we_at,
                "rows": [(cap, float(pct))],
            }
            continue
        if b["wsd"] is None and wsd is not None:
            b["wsd"] = wsd
        if b["ws_at"] is None and ws_at is not None:
            b["ws_at"] = ws_at
        if b["we_at"] is None and we_at is not None:
            b["we_at"] = we_at
        b["rows"].append((cap, float(pct)))

    # Pass 2: resolve floor once per week, drop pre-floor captures, take max.
    result: dict = {}
    for wk, b in buckets.items():
        # Analytics floor path: ``account_key=None`` merges across accounts —
        # byte-identical to today on a single-account install (#341); a real key
        # scopes the floor to that account (the ``forecast --account`` dpp read).
        floor_iso = _reset_aware_floor(
            conn, b["wsd"], b["ws_at"], b["we_at"], account_key=account_key)
        floor_epoch = None
        if floor_iso:
            try:
                floor_epoch = int(
                    parse_iso_datetime(
                        floor_iso, "floored_week_max.floor"
                    ).timestamp()
                )
            except ValueError:
                floor_epoch = None
        best = None
        for cap, pct in b["rows"]:
            if floor_epoch is not None and cap is not None:
                try:
                    cap_epoch = int(
                        parse_iso_datetime(
                            str(cap), "floored_week_max.cap"
                        ).timestamp()
                    )
                except ValueError:
                    cap_epoch = None
                if cap_epoch is not None and cap_epoch < floor_epoch:
                    continue
            if best is None or pct > best:
                best = pct
        if best is not None:
            result[wk] = best
    return result


# --------------------------------------------------------------------------
# Active Claude account resolution (#341, spec §1 observe-and-stamp) — the
# identity source for record-usage / statusline / hook-tick obs stamping. A
# stat-read-stat over ``~/.claude.json`` (rewritten in place by Claude Code),
# mtime-cached so a hot status-line loop reads it at most once per file change.
# --------------------------------------------------------------------------

_ACTIVE_CLAUDE_ACCOUNT_CACHE: dict = {"sig": None, "identity": None}


def _resolve_active_claude_identity() -> dict:
    """Resolve the active Claude identity from ``~/.claude.json`` via the
    stable-read protocol, mtime-cached. Returns a dict
    ``{account_key, natural_id, email, plan_type}`` — ``account_key`` is the
    reserved ``unattributed`` sentinel and the rest ``None`` when stably-absent /
    api-key mode / torn mid-write. Never raises; never invents a guess."""
    import json as _json
    import _lib_accounts

    path = str(CLAUDE_JSON_PATH)
    try:
        st = os.stat(path)
        sig = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        sig = None
    cache = _ACTIVE_CLAUDE_ACCOUNT_CACHE
    if sig is not None and cache.get("sig") == sig:
        return cache["identity"]

    def _reader(data: bytes):
        try:
            obj = _json.loads(data)
        except (ValueError, TypeError):
            raise _lib_accounts.TornRead()
        if not isinstance(obj, dict):
            raise _lib_accounts.TornRead()
        oauth = obj.get("oauthAccount")
        nat = _lib_accounts.claude_natural_id(oauth)
        if nat is None:
            return None
        return {
            "natural_id": nat,
            "email": _lib_accounts.claude_email(oauth),
            "plan_type": (oauth.get("plan") if isinstance(oauth, dict) else None),
        }

    result = _lib_accounts.stable_read_identity(path, _reader)
    if result.status == "identified":
        info = result.value
        identity = {
            "account_key": _lib_accounts.account_key("claude", info["natural_id"]),
            "natural_id": info["natural_id"],
            "email": info.get("email"),
            "plan_type": info.get("plan_type"),
            # The three-valued read status (spec §1). ``account_key`` collapses
            # torn+stably_absent to the sentinel; consumers that must tell a
            # RESOLVED absence (single-account / api-key -> unattributed) from a
            # TRANSIENT torn read (defer / exit 2 for record-credit) read this.
            "status": "identified",
        }
    else:
        identity = {"account_key": _lib_accounts.UNATTRIBUTED,
                    "natural_id": None, "email": None, "plan_type": None,
                    "status": result.status}
    if sig is not None:
        cache["sig"] = sig
        cache["identity"] = identity
    return identity


def _resolve_active_claude_account() -> str:
    """The active Claude ``account_key`` (or ``unattributed``). Thin key-only
    accessor over :func:`_resolve_active_claude_identity` (mtime-cached)."""
    return _resolve_active_claude_identity()["account_key"]


def get_latest_usage_for_week(
    conn: sqlite3.Connection,
    week_ref: WeekRef,
    as_of_utc: str | None = None,
    *,
    account_key: str | None = None,
    since_utc: str | None = None,
    before_utc: str | None = None,
) -> sqlite3.Row | None:
    """The week's latest GENUINELY OBSERVED usage row.

    `exclude_held` (#769 S11, #824): every caller of this helper reads the
    weekly axis — `report`'s table, the TUI and dashboard trend rows, the
    milestone cost read and `sync-week` — taking both the percentage and the
    per-row freshness stamp from the returned row. A `weekly_observation_held`
    row carries an older row's weekly value under the writing tick's capture
    instant, so returning one would report a stale percentage as freshly
    observed. Its five-hour fields are fresh, but nothing reached through here
    reads them.
    """
    return _get_latest_row_for_week(
        conn, "weekly_usage_snapshots", week_ref, as_of_utc=as_of_utc,
        account_key=account_key, since_utc=since_utc, before_utc=before_utc,
        exclude_held=True,
    )
