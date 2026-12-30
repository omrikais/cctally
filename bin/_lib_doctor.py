"""Pure-function kernel for `cctally doctor`.

Module boundary: bin/cctally imports _lib_doctor — never the reverse.
Per the spec (docs/superpowers/specs/2026-05-13-doctor-design.md §7.1),
all I/O happens in `doctor_gather_state()` in bin/cctally; this
module operates on already-gathered DoctorState dataclasses and is
deterministic given its input.

User-facing reference: docs/commands/doctor.md.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import math
import pathlib
import shlex
import sys
from typing import Optional


@dataclasses.dataclass
class DoctorState:
    """All on-disk / in-DB inputs needed to run checks. Built by
    `doctor_gather_state()` in bin/cctally. Each field is independently
    optional so a failed read in one corner degrades the dependent
    check(s) without killing the rest of the report."""
    # Install
    symlink_state: Optional[list[tuple[str, str]]]
    path_includes_local_bin: Optional[bool]
    legacy_snippet: Optional[tuple[pathlib.Path, list[int]]]
    legacy_bespoke: Optional[dict]
    # Hooks
    # claude_settings is populated by doctor_gather_state() (Task 13) via
    # `_load_claude_settings()`; spec §7.1 includes it in the contract.
    # The kernel does not currently consume it — it feeds verbose render
    # and a future evaluator that walks the parsed settings tree.
    claude_settings: Optional[dict]
    hook_counts: Optional[dict[str, int]]
    log_activity_24h: Optional[dict]
    # Auth
    oauth_token_present: Optional[bool]
    # DB
    stats_db_status: Optional[dict]
    cache_db_status: Optional[dict]
    # Data
    latest_snapshot_at: Optional[dt.datetime]
    cache_entries_count: Optional[int]
    cache_last_entry_at: Optional[dt.datetime]
    claude_jsonl_present: bool
    # Forked-bucket invariant counts (data.forked_buckets check).
    # Keys: "usage", "cost", "milestones" — each maps to the count of
    # rows in the respective table where ``week_start_at IS NOT NULL``
    # AND ``week_start_date != substr(week_start_at, 1, 10)``. None
    # means the stats.db couldn't be opened to check; the migration
    # ``004_heal_forked_week_start_date_buckets`` auto-merges any
    # detected rows on the next ``open_db()``, so a non-zero count
    # here indicates either (a) the migration is gated as
    # skipped/failed/pending or (b) a buggy writer slipped through
    # after the migration ran.
    forked_bucket_counts: Optional[dict]
    # v1.7.2 credited-week tracking. Each entry is a dict with:
    #   * ``week_start_date``   — the credited week's bucket key
    #   * ``latest_weekly_percent`` — most recent weekly_percent for that
    #     week (used to gate the WARN — a credit + 0% means the user
    #     hasn't started the new segment yet, which is the EXPECTED
    #     state and shouldn't warn)
    #   * ``post_credit_milestone_count`` — count of percent_milestones
    #     rows with ``reset_event_id`` matching the credit event for
    #     this week
    # None means the stats.db couldn't be opened to gather; check
    # degrades to OK rather than FAIL (consistent with the rest of
    # the doctor kernel's degradation posture).
    credited_weeks: Optional[list[dict]]
    codex_entries_count: Optional[int]
    codex_last_entry_at: Optional[dt.datetime]
    codex_jsonl_present: bool
    # Safety
    dashboard_bind_stored: str
    runtime_bind: Optional[str]
    config_json_error: Optional[str]
    update_state: Optional[dict]
    update_state_error: Optional[str]
    update_suppress: Optional[dict]
    update_suppress_error: Optional[str]
    # Precomputed by `doctor_gather_state` via the same predicate that
    # gates the update banner (`_compute_effective_update_available`).
    # Keeps the kernel free of release-version knowledge while staying
    # in lockstep with the banner: doctor must never warn about an
    # update the user has skipped or deferred.
    effective_update_available: Optional[bool]
    effective_update_reason: Optional[str]
    # Meta
    now_utc: dt.datetime
    cctally_version: str
    # Dev-instance isolation (2026-05-26): which data dir this process
    # resolved, and whether it was via dev-checkout auto-detect.
    # `is_dev_checkout` is the binary-location fact (running from a git
    # checkout), independent of `dev_mode` (which is False when an explicit
    # CCTALLY_DATA_DIR override won at step 1). The override-on-checkout case
    # is `is_dev_checkout=True, dev_mode=False` — distinct from installed.
    dev_mode: bool
    app_dir: str
    is_dev_checkout: bool = False
    # Issue #119: availability-aware install checks. Both precomputed by
    # `doctor_gather_state` (the I/O layer) so the kernel stays pure —
    # `shutil.which` and the on-disk legacy-link probe never run here.
    # Defaulted (and placed last, after `is_dev_checkout`) so existing
    # constructors that don't pass them still work and the dataclass's
    # non-default-then-default field ordering stays valid.
    #   * cctally_reachable_on_path — `shutil.which("cctally") is not None`;
    #     channel-agnostic (brew `<prefix>/bin`, npm prefix, source
    #     `~/.local/bin` all satisfy it). Lets `_check_install_path` pass
    #     whenever the command is reachable, not only when `~/.local/bin`
    #     is on PATH.
    #   * symlinks_path_pinned — true iff cctally is reachable ONLY through
    #     a legacy `~/.local/bin` link to a retired/foreign (e.g. Homebrew
    #     keg) install (a live retired link with no `reachable_elsewhere`
    #     fallback). The kernel can't tell this `wrong`-mode apart from an
    #     ordinary occupied slot from `(name, state)` alone, so it's
    #     precomputed; drives the PATH-fix remediation in
    #     `_check_install_symlinks`.
    #   * install_is_brew — true iff this cctally runs from a Homebrew keg
    #     (`_setup_is_brew_install(repo_root)`). Channel knowledge the
    #     kernel can't derive from `repo_root` (it does no I/O); drives the
    #     channel-aware `_check_install_path` WARN remediation so a brew
    #     install isn't told to fix a `~/.local/bin` it deliberately
    #     doesn't use (#119 made brew `~/.local/bin`-free).
    cctally_reachable_on_path: Optional[bool] = None
    symlinks_path_pinned: bool = False
    install_is_brew: bool = False
    # Pricing coverage (spec §5.1): the list[CoverageGap] of unpriced (Claude
    # $0) / fallback (Codex gpt-5) models observed in the trailing 30-day
    # window, populated by `doctor_gather_state` via `_pricing_observed_models`
    # + `classify_coverage`. None means the cache could not be read (or the
    # classification raised) — the check degrades to OK ("no cached usage to
    # assess"), consistent with the kernel's degradation posture. Each element
    # is a `_lib_pricing_check.CoverageGap` (provider/model/kind/entry_count/
    # token_total); the kernel only reads `.kind`/`.model`/`.entry_count`/
    # `.token_total`, so any duck-typed equivalent works for tests.
    pricing_coverage: Optional[list] = None
    # #661 S2 §7. The `quota` category's whole input, gathered through the
    # §1.1 NON-MUTATING reader rather than `load_calibrations`, which renames
    # a malformed or version-ahead file aside through `_quarantine` and would
    # make a documented read-only command a writer.
    #
    # `quota_calibration` is `{"rejection": str | None, "status": str | None,
    # "present": bool}`; `None` means the gather could not run at all (an
    # import failure or a hand-built state), which reads as OK-with-detail
    # exactly as `pricing_coverage is None` does.
    #
    # `quota_rate_change` is `{"active": bool, "effective_from": str | None,
    # "previous_units_per_point": float | None,
    # "new_units_per_point": float | None}` — §6.6's DERIVED marker
    # predicate, which is "the active open regime has a confirmed
    # predecessor" and requires no new durable state.
    #
    # #1038: with several real Claude accounts each is `{"accounts": [...]}`,
    # one such dict per account plus its `account_key` and `account_label`.
    quota_calibration: Optional[dict] = None
    quota_rate_change: Optional[dict] = None
    # Conversation viewer (Plan 2, spec §5): the resolved
    # `dashboard.expose_transcripts` opt-in. Only consequential when the bind
    # is LAN — `_check_safety_dashboard_bind` then surfaces an extra
    # "transcripts exposed on LAN" detail on top of the existing LAN-bind
    # WARN. Defaulted False (placed last after the other defaulted fields) so
    # existing constructors stay valid and a loopback bind is byte-identical
    # whether or not expose is set.
    expose_transcripts: bool = False
    # Conversation-sessions rollup consistency (#217 S1 / U9). The browse-rail
    # rollup table `conversation_sessions` should carry one row per distinct
    # `conversation_messages.session_id`; a quiescent mismatch indicates the
    # rollup drifted from its source. `conv_sessions_rollup_count` =
    # COUNT(*) conversation_sessions; `conv_messages_distinct_sessions` =
    # COUNT(DISTINCT session_id) conversation_messages WHERE session_id IS NOT
    # NULL. Either is None when cache.db can't be opened / the table is absent
    # (pre-rollup) — the check degrades to OK. `conv_rollup_sync_in_progress`
    # is True when a writer holds the cache.db.lock (non-blocking probe) OR any
    # pending reingest/split/backfill `cache_meta` flag is present — sync_cache
    # commits `conversation_messages` per file BEFORE the rollup recompute, so a
    # mid-sync read transiently mismatches and must NOT WARN (Codex P2). All
    # defaulted (placed last) so existing constructors stay valid.
    conv_sessions_rollup_count: Optional[int] = None
    conv_messages_distinct_sessions: Optional[int] = None
    conv_rollup_sync_in_progress: bool = False
    # Preview channel (CCTALLY_CHANNEL=preview): "preview" when the binary runs
    # under the preview channel, else "prod". Populated by `doctor_gather_state`
    # from the env; surfaced in the install.mode check. Defaulted (placed last)
    # so existing constructors stay valid and the prod path is unchanged.
    channel: str = "prod"
    # Anonymous install-count telemetry (spec 2026-07-07): the resolved opt-out
    # state + precedence reason from `resolve_telemetry_state`, computed by
    # `doctor_gather_state` WITHOUT minting an install_id (read-only H1). Drives
    # the always-OK `telemetry.state` check — a diagnostic surface, never a
    # health failure. Defaulted (placed last) so existing constructors stay
    # valid and default to the enabled (opt-out) posture.
    telemetry_enabled: bool = True
    telemetry_reason: str = "enabled"
    # #279 S2 (F5a): rolling ingest parse-health records read from
    # cache_meta keys parse_health_claude / parse_health_codex (JSON
    # dicts; see _cctally_cache._update_parse_health_meta). None = key
    # absent (pre-first-sync) or cache unreadable — check degrades OK.
    parse_health_claude: Optional[dict] = None
    parse_health_codex: Optional[dict] = None
    # #416 review B4: `{"files": N, "at": iso}` written by a whole-tree Codex
    # sync that deferred files because a `<root>/auth.json` read torn, deleted
    # by the next whole-tree sync that defers none. None = key absent (the
    # normal state) or cache unreadable — the check degrades OK.
    codex_torn_deferred: Optional[dict] = None
    # public #5 spec §5: what the hook's BUDGETED ingest leg has left to read.
    # Mirrors the `codex_ingest_backlog` cache_meta record — `{files, bytes,
    # since}` — or None when the backlog is empty (the record is deleted, never
    # zeroed). A non-zero backlog is NORMAL right after a heavy burst, so the
    # leg distinguishes draining from stuck on the `since` stamp rather than on
    # the counts.
    codex_ingest_backlog: Optional[dict] = None
    # The byte-zero Codex replay's stall signal. `codex_replay_pending` mirrors
    # the `codex_replay_from_zero_pending` cache_meta marker; `codex_replay_blocked`
    # is `{"at": iso, "files_failed": N, "files_deferred_torn": N}`, written by a
    # whole-tree Codex sync that RAN and still could not consume it, and deleted
    # by the next clean whole-tree sync. Both None = key absent (the normal
    # state) or cache unreadable — the check degrades OK.
    codex_replay_pending: Optional[bool] = None
    codex_replay_blocked: Optional[dict] = None
    # `codex_replay_deferred` is `{"since": iso, "at": iso}`, written when a
    # BUDGETED tick (the Codex hook) declined the replay outright. A hook-only
    # install produces this and nothing else — the decline returns before the
    # walk, so `files_failed`/`files_deferred_torn` are both zero, no `blocked`
    # record is ever written, and the ingest-backlog leg reads a drained store.
    codex_replay_deferred: Optional[dict] = None
    # #485: privacy-safe durable records written when cache.db and/or
    # conversations.db refused to treat an invalid Codex root as deletion
    # evidence. None is the normal state; each record contains counts/reasons
    # but never configured paths or provider identifiers.
    codex_prune_refusals: Optional[list[dict]] = None
    codex_compressed_census: Optional[dict] = None
    codex_decoder_capability: Optional[str] = None
    codex_container_status: Optional[dict] = None
    codex_maintenance_debt: Optional[dict] = None
    # #705: the conversations store's refused-pricing-write record, read
    # verbatim from cache_meta. None means no refusal is recorded. A record
    # that exists but cannot be parsed arrives as {"__malformed__": True}
    # rather than None, because its existence is still evidence the guard
    # fired and must not read as "no refusal".
    conversation_rollup_pricing_refusal: Optional[dict] = None
    # #705: the rollup's stored pricing fingerprint
    # (``conversation_sessions_pricing_fp``), read verbatim. None/"" means a
    # store that has never recorded one. It is gathered separately from the
    # refusal record because it is what distinguishes an ordinary refusal (an
    # older process against a newer store, which a restart fixes) from a value
    # no version can parse (which nothing but clearing the row fixes).
    conversation_rollup_pricing_fp: Optional[str] = None
    # #705: the SAME two values read from cache.db. The ordered-write guard is
    # not conversations-only: `sync_cache` runs
    # `_arm_rollup_backfill_on_pricing_change` and
    # `_recompute_conversation_sessions` on the cache.db connection, so cache.db
    # carries its own `conversation_sessions_pricing_fp`, its own refusal record
    # and its own backfill flag. A refusal latched by a process that never opens
    # conversations.db — `hook-tick`, `statusline`, `daily`, `report` — exists
    # only here, and reading the conversations store alone reported OK for every
    # one of them.
    cache_rollup_pricing_refusal: Optional[dict] = None
    cache_rollup_pricing_fp: Optional[str] = None
    # #728: the four-state `_lib_pricing.PricingFingerprintObservation` of each
    # store's fingerprint READ, one per store. The two `_fp` fields above carry
    # a value and therefore cannot say whether the read happened at all: a
    # `sqlite3.OperationalError` collapsed to None, which is also what a store
    # that recorded nothing produces, so a locked or schema-less store reported
    # "no refused pricing write recorded" and doctor exited OK over a store it
    # had no evidence about. Typed loosely so this kernel keeps no import of
    # the pricing leaf at module scope; the check reads `.state` and
    # `.error_kind`. None means the gather did not produce one.
    conversation_rollup_pricing_observation: Optional[object] = None
    cache_rollup_pricing_observation: Optional[object] = None
    # #279 S2 (F5b): PRAGMA quick_check(1) results, gathered ONLY under
    # doctor_gather_state(deep=True) (CLI cmd_doctor) — the dashboard
    # rebuild loop calls the gather every rebuild and quick_check on a
    # large cache.db costs seconds. "ok" | first error line |
    # "open failed: ..." | None = not run.
    stats_db_quick_check: Optional[str] = None
    cache_db_quick_check: Optional[str] = None
    conversations_db_quick_check: Optional[str] = None
    # #1063: the deep gather opened conversations.db but left its full scan
    # to `cctally doctor --deep`, so the result above is None. False when the
    # store was scanned, is absent, or already has another result.
    conversations_db_scan_skipped: bool = False
    # #787 / #861 AD20/AD22: the stores ("stats.db", "cache.db",
    # "conversations.db") whose deep quick_check the diagnostic session
    # refused as unavailable (never corruption): their result above is None,
    # and the integrity check reports them as unread, not as checked.
    db_quick_check_unavailable: tuple = ()
    # #787 / #861 AD25: the gather's read-only conversations admission was
    # refused as unavailable (e.g. its maintenance lock is missing), so the
    # checks that read conversations.db report it as unreadable.
    conversations_db_refused: bool = False
    # #279 S2 (F5c): non-blocking flock probes on the two sync lock files
    # (name -> True held / False free / None unreadable). Probe never
    # creates files (doctor never changes your data). None = probe errored.
    locks_held: Optional[dict] = None
    # #297: size in bytes of cache.db-wal, gathered read-only in
    # doctor_gather_state (getsize, OSError/absent -> None). Warns above
    # DOCTOR_WAL_WARN_BYTES (2x the WAL cap) — only when the journal_size_limit
    # + forced-checkpoint machinery has genuinely failed to contain the WAL.
    cache_db_wal_bytes: Optional[int] = None
    # #583 S4 (F39): size in bytes of conversations.db-wal, gathered the same
    # read-only way as cache_db_wal_bytes above (absent -> 0, OSError -> None).
    # STORE_POLICY gives conversations.db the same 128 MiB journal_size_limit,
    # so it warns above the SAME DOCTOR_WAL_WARN_BYTES threshold.
    conversations_db_wal_bytes: Optional[int] = None
    # #496 S5b: the durable incomplete-quota-projection flag carried inside the
    # published stats generation. True = every quota-projection read is refused
    # until a reconciliation runs; False = the generation is complete; None =
    # there is no epoch-1009 index to ask (absent file, pre-1009 index, or an
    # unreadable DB), which the check reports as not applicable.
    stats_quota_projection_incomplete: Optional[bool] = None
    # #315: read-only PRAGMA page_count/freelist_count evidence. The pure
    # db.reclaimable check warns when free pages reach 25% of cache.db and
    # points at the already-guarded explicit vacuum command. None means the
    # cache was absent or unreadable; the check degrades to OK.
    cache_db_page_count: Optional[int] = None
    cache_db_freelist_count: Optional[int] = None
    # #320: the independently large transcript store needs the same reclaim
    # visibility, with remediation targeted at its own VACUUM surface.
    conversations_db_page_count: Optional[int] = None
    conversations_db_freelist_count: Optional[int] = None
    #: #780 — the durable reclaim backlog record, or None when nothing is
    #: pending. Absent on every store that has never fallen behind, which is
    #: why the check below adds nothing to its output in that case.
    conversations_reclaim_pending: Optional[dict] = None
    # #294 S2: root-qualified physical Codex quota freshness, per-root native
    # hook state, and lifecycle activity are gathered by _cctally_doctor.
    codex_quota_windows: Optional[list[dict]] = None
    # #973 spec 5.9: unresolved quota disputes, by distinct (domain, K,
    # class). Reported only when non-zero; never changes the severity.
    codex_quota_conflict_count: int = 0
    # #973 F2: requalification debts parked on a permanently incomplete
    # generation (rollouts whose quota lines cannot all be read).
    codex_quota_unqualified_rollout_count: int = 0
    # #973 A2-3: the reason the quota history recovery is parked, or None.
    codex_quota_recovery_parked: Optional[str] = None
    # #973 FR1 (I12 g): the quota drain's consecutive WAL-backpressure
    # yields once persistent (`codex_quota_drain_yielding`), or None.
    codex_quota_drain_yielding: Optional[dict] = None
    codex_hook_roots: Optional[list[dict]] = None
    # #719 §2.5: normalized Codex hook success-marker evidence, enumerated in
    # `doctor_gather_state`. The kernel must stay filesystem-free.
    codex_hook_liveness: Optional[dict] = None
    codex_lifecycle_activity_24h: Optional[dict] = None
    # public #5: 24h outcome counts for the detached `_codex-quota-verify`
    # worker, parsed from the same bounded log. The lifecycle parser above
    # cannot supply these — worker lines carry no `source_root_key`, so its
    # root filter drops every one. Shape:
    # {"success_count_24h", "error_count_24h", "spawn_failure_count_24h",
    #  "last_success_at"}. None/absent degrades the check to OK.
    codex_quota_verify_activity: Optional[dict] = None
    # #311: precomputed five-state classification of settings.json's
    # statusLine.refreshInterval (unavailable/absent/foreign/present/missing),
    # computed by doctor_gather_state via the setup I/O-layer classifier so the
    # kernel stays I/O-free (it never imports bin/_cctally_setup). Defaulted
    # (placed last after the other defaulted tail fields) so existing
    # constructors stay valid; the default "unavailable" is the always-OK,
    # never-WARN posture (the hooks.installed / settings warnings already
    # surface a genuinely-unreadable settings.json — no double-WARN here).
    statusline_refresh_state: str = "unavailable"
    # #318: read-only evidence for the per-session statusline candidate
    # arbitration pipeline.  None means the gather could not inspect it;
    # absent transport/tombstones are normal when Claude is closed.
    statusline_pipeline: Optional[dict] = None
    # #312: all-history, root-qualified Codex accounting metadata partition.
    # The I/O layer reports an explicit error instead of silently converting a
    # failed health query into zero rows, so doctor can distinguish an empty
    # retained corpus from unreadable metadata.
    codex_project_metadata_health: Optional[dict] = None
    codex_project_metadata_error: Optional[str] = None
    # #825/#832 (spec section 8, F9): the account-bound legacy-writer evidence.
    # `{"available": bool, "cutoverId", "excludedCount", "coordinateDigest",
    # "evidence": <sidecar document or None>}` from the validated admission
    # summary (a deep run substitutes its own whole-journal recomputation).
    # None / available=False is reported as unavailable, never as zero.
    legacy_writer: Optional[dict] = None
    # #948 (spec 7.1): the per-account, per-limit outcome quarantine, read
    # from the validated index. `{"available": bool, "triggered": bool,
    # "generation", "cause", "inventoryEpisode", "inventoryPath"?, "accounts":
    # [{"account", "accountLabel", "cause", "paused", "axes": {axis: {"state",
    # "waitingFor", "notBefore", "since", "recoveredAt", "revocation"}}}]}`.
    # None / available=False is reported as unavailable, never as OK.
    outcome_quarantine: Optional[dict] = None
    # Beta-channel (spec 2026-07-21 §3): the configured RELEASE channel
    # (stable|beta) that `cctally update` tracks — DISTINCT from the preview
    # `channel` (prod|preview) above. Populated by doctor_gather_state from a
    # raw config read (fail-soft to "stable"). Drives the `install.update_channel`
    # check (WARN on beta+brew, else OK). Defaulted (placed last) so existing
    # constructors stay valid and default to the stable posture.
    update_channel: str = "stable"
    # DB journal redesign §9: the append-only journal legs. All gathered by
    # `doctor_gather_state` (read-only), defaulted (tail) so existing
    # constructors stay valid and a pre-cutover install (no journal dir) reads
    # the always-OK "no journal" posture.
    #   * journal_present — the journal/ dir exists (a cut-over install has one;
    #     a legacy pre-cutover install does NOT — that is INFO, never FAIL).
    #   * journal_appendable — the dir is writable (os.access W_OK); None when
    #     absent or the probe errored.
    #   * journal_segment_count — number of segments (bootstrap + monthly).
    #   * journal_has_bytes — at least one canonical segment retains bytes.
    #     A merely-created journal/ directory (or wholly empty segment set)
    #     cannot rebuild a disposable stats index; an empty newest segment does
    #     not hide replayable bytes in older immutable segments.
    #   * journal_malformed_count / journal_torn_tail_count — mid-file malformed
    #     lines (external damage → WARN) and torn final lines (a known crash
    #     artifact healed by the next append → INFO). None = not scanned (the
    #     scan is `deep`-gated, like the quick_check legs, so the dashboard's
    #     per-rebuild gather never reads the whole journal).
    #   * journal_cursor_lag_bytes — unconsumed bytes between the stats index
    #     cursor and the journal high-water. None when there is no journal /
    #     cursor / the DB could not be read.
    #   * journal_hw_segment / journal_cursor_segment — the high-water segment
    #     and the cursor's segment, for the verbose detail.
    #   * journal_heal_incidents — most-recent-first list of the auto-heal
    #     artifacts (quarantine/ dirs + logs/<db>-corruption-forensics-*.json);
    #     each dict carries {kind, name, age_s, shape}. `shape` is the
    #     incident manifest's `damage.preserved.shapeToken` and is None for a
    #     bundle. None = the dirs were unreadable.
    #   * journal_heal_detections (#496 S6 §7.2) — the durable heal-ring
    #     entries, each {heal_id, age_s}. A DETECTION is a ring entry keyed by
    #     `healId`; an INCIDENT is a quarantine directory and nothing else; a
    #     forensics bundle is linked evidence and is neither.
    journal_present: bool = False
    journal_appendable: Optional[bool] = None
    journal_segment_count: int = 0
    journal_has_bytes: bool = False
    journal_malformed_count: Optional[int] = None
    journal_torn_tail_count: Optional[int] = None
    journal_cursor_lag_bytes: Optional[int] = None
    journal_hw_segment: Optional[str] = None
    journal_cursor_segment: Optional[str] = None
    #   * journal_cursor_invalid (#946) — the applied cursor names no safe
    #     endpoint: past its segment's size, or inside a line. The lag beside
    #     it is then not a measure of anything consumed, so it is never
    #     reported as caught up.
    journal_cursor_invalid: bool = False
    # #1244: even an exact newline can belong to replacement content.
    journal_prefix_unverified: bool = False
    journal_heal_incidents: Optional[list] = None
    journal_heal_detections: Optional[list] = None
    #   * retained_artifacts (#496 S6 §7.3) — the read-only retention scan
    #     and plan: policy status, retained/reclaimable/protected bytes,
    #     free disk, the partial-scan flag, the unsatisfied bounds, what
    #     the damage-shape floor kept, and any stuck reclaim record. None =
    #     the scan could not run, which DEGRADES rather than failing.
    retained_artifacts: Optional[dict] = None
    #   * journal_writer_guard (#386) — the stats sole-writer guard's log
    #     (logs/stats-writer-guard.log). `None` = the log is absent (the normal
    #     state, and NOT an error); otherwise
    #     {entries, newest_age_s, path, sample} where `sample` is the most
    #     recent line. On an installed build the authorizer LOGS instead of
    #     raising, so this leg is the only surface a field violation reaches.
    journal_writer_guard: Optional[dict] = None
    #   * journal_conflicts (#374) — the quarantined same-revision groups the
    #     SHARED selector reports, each an `EventConflict.to_dict()`. `None` =
    #     not scanned (shallow gather, no journal, or the selector raised);
    #     `[]` = selection completed cleanly. Deep-gated, like the malformed
    #     scan, because it decodes every line and normalizes account stamps
    #     exactly as `rebuild_stats_index` does — raw `(id, rev)` grouping would
    #     report superseded revisions and false account conflicts.
    #   * journal_protocol_violations (#402) — completed selector results for
    #     whole tainted correction batches. `[]` means a clean deep scan;
    #     `None` means not scanned or the selector failed.
    #   * journal_protocol_error (#374) — an out-of-scope fatal
    #     `JournalProtocolError` raised by that same selector. Mutually
    #     exclusive with conflicts/violations because selection did not finish.
    journal_conflicts: Optional[list] = None
    journal_protocol_violations: Optional[list] = None
    journal_protocol_acknowledged: Optional[list] = None
    journal_protocol_error: Optional[str] = None
    #   * journal_listing_error (#825/#832 fix round K11, K9K10-R6) — why the
    #     segment listing failed. An unlistable journal is never an empty one.
    #   * journal_scan_error (K9K10-R6/R11) — why the deep scan could not
    #     complete: an unreadable segment, a raising admission-boundary lookup
    #     or an unreadable excluded population. The scan's checks are then
    #     unavailable — never zero excluded records, never an unfiltered
    #     conflict scan.
    journal_listing_error: Optional[str] = None
    journal_scan_error: Optional[str] = None
    # Multi-account attribution (#341). A dict (None when unavailable) with:
    #   * claude_identity_status — "identified" | "stably_absent" | "torn"
    #   * claude_email — the active Claude email (or None)
    #   * real_account_count — # real accounts across providers (excludes the
    #     unattributed sentinel); by_provider — {provider: count}
    #   * missing_provider — # registry rows lacking a provider (corrupt)
    #   * freshest_last_seen_age_s — age of the newest last_seen_utc (or None)
    #   * recent_attributed / recent_unattributed — last-7-day Claude usage
    #     snapshot counts stamped to a real account vs the sentinel.
    accounts_state: Optional[dict] = None
    # Issue #344 Task B: read-only repair-owner classification for
    # cache.db.repairing. {exists, live, reason}; None only when gather itself
    # could not inspect the marker. Doctor never reclaims or deletes it.
    cache_repair_marker: Optional[dict] = None
    # #411: read-only, fail-soft classification of whether APP_DIR is inside a
    # known file-level backup/sync root. Only provider/status are retained so
    # reports never expose the machine-specific data path.
    backup_sync_state: Optional[dict] = None
    # #901: transcript-store page size, so `db.conversations_reclaimable`
    # judges the paced-reclaim thresholds on observed bytes.
    conversations_db_page_size: Optional[int] = None
    # #901 §5.6: running dashboards' write telemetry, gathered read-only —
    # the local instance's own snapshot in the dashboard process, or
    # descriptor discovery plus one bounded loopback probe per live
    # instance elsewhere. {"mode", "instances": [...]}; None = not gathered.
    dashboard_disk_writes: Optional[dict] = None
    # #997 D10: per detached rebuild worker ("epoch", "heal"), the read-only
    # snapshot `_cctally_store.rebuild_worker_snapshot` gathered (run state,
    # launch ledger, process identities probed before a re-read, pending
    # marker). None = not gathered; the check then reads both as never run.
    rebuild_workers: Optional[dict] = None
    # #1018: the newest admitted Claude weekly reading (the observation
    # index), no later than `now_utc`. `latest_snapshot_at` keeps its
    # held-inclusive materialized meaning; `data.latest_snapshot_age` takes
    # the newer of the two.
    latest_reading_at: Optional[dt.datetime] = None
    # #1018 C6: why freshness evidence could not be read — None,
    # "stats_maintenance" or "stats_unreadable".
    freshness_unavailable_reason: Optional[str] = None
    # #1145 S2 §6.14 (F21): whether Claude Code is on this machine —
    # "present", "history_only", "absent" or "unreadable" — and, when it is
    # not "present", what the probes found (a failed probe's path, a capped
    # scan). The default keeps a hand-built state Claude-present.
    claude_presence: str = "present"
    claude_presence_details: Optional[dict] = None
    # #1145 S2 §6.14: the Antigravity facts behind the three Antigravity legs
    # (setup status, spool and worker state, the latest quota frames, the
    # fold diagnostics and S1's per-source store-probe outcomes), gathered
    # read-only. None = not gathered: every Antigravity leg is then OK
    # "not applicable".
    antigravity: Optional[dict] = None
    # #1001: the data folder's location (`_gather_data_dir`). None reports the
    # resolved ``app_dir`` alone.
    data_dir: Optional[dict] = None
    # #1185: `_cctally_pricing_pack.facts()`: the prices in use and the last
    # update check. None where price updates are off or do not apply; the
    # `pricing.revision` check is then left out.
    pricing_facts: Optional[dict] = None


@dataclasses.dataclass(frozen=True)
class CheckResult:
    id: str
    title: str
    severity: str            # "ok" | "warn" | "fail"
    summary: str
    remediation: Optional[str]
    details: dict
    # An OK result's remediation is a text-only hint unless the check opts in
    # here: #948's seven-day recovered note must also reach `--json` and the
    # dashboard modal (spec 7.2), while every other OK hint stays text-only.
    remediation_on_ok: bool = False


@dataclasses.dataclass(frozen=True)
class CategoryResult:
    id: str
    title: str
    severity: str
    checks: tuple[CheckResult, ...]


@dataclasses.dataclass(frozen=True)
class DoctorReport:
    schema_version: int
    generated_at: dt.datetime
    cctally_version: str
    overall_severity: str
    counts: dict[str, int]
    categories: tuple[CategoryResult, ...]


SCHEMA_VERSION = 1
SEVERITY_ORDER = ("ok", "warn", "fail")


def _max_severity(severities: list[str]) -> str:
    """Return the highest severity in the list per SEVERITY_ORDER ordering."""
    if not severities:
        return "ok"
    return max(severities, key=SEVERITY_ORDER.index)


def _check_install_symlinks(s: DoctorState) -> CheckResult:
    # Issue #119: the symlink state grew a fourth value, `stale` — a
    # retired/foreign (e.g. Homebrew keg) link whose command IS still
    # reachable elsewhere, so the link is safely-cleanable cruft, not a
    # broken slot. Count `available = ok + stale` (both ⟹ reachable);
    # `bad = wrong + missing` is what is genuinely actionable.
    if s.symlink_state is None:
        return CheckResult(
            id="install.symlinks", title="Symlinks",
            severity="fail", summary="state unavailable",
            remediation="See logs", details={"reason": "gather returned None"},
        )
    total = len(s.symlink_state)
    stale = [n for n, st in s.symlink_state if st == "stale"]
    bad = [n for n, st in s.symlink_state if st in ("wrong", "missing")]
    available = total - len(bad)            # available = ok + stale
    # "missing" carries the full `bad` list (wrong + missing); the key name is
    # kept for JSON-schema stability even though it now spans both states.
    details = {"present": available, "total": total,
               "missing": bad, "stale": stale}
    if not bad and not stale:
        return CheckResult(
            id="install.symlinks", title="Symlinks",
            severity="ok", summary=f"{available}/{total} available",
            remediation=None, details=details,
        )
    if not bad:   # stale only
        return CheckResult(
            id="install.symlinks", title="Symlinks",
            severity="warn",
            summary=f"{available}/{total} available; {len(stale)} stale link(s) to clean",
            remediation="Run `cctally setup` to clean stale links",
            details=details,
        )
    # bad present
    if s.symlinks_path_pinned:
        # Pinned-only-path (finding #2/#10): cctally runs ONLY through a
        # legacy ~/.local/bin link to a keg, so its slot classes `wrong`
        # but the command works. `cctally setup` deliberately won't remove
        # the only reachable copy — the actionable fix is a PATH change.
        # Keep this message in sync with the pinned guidance in _setup_install
        # (bin/_cctally_setup.py).
        remediation = (
            "cctally is reachable only through a legacy ~/.local/bin link to a "
            "Homebrew keg. Put <prefix>/bin on your PATH (e.g. `eval \"$(brew shellenv)\"`), "
            "then run `cctally setup` to remove the legacy link."
        )
    else:
        remediation = "Run `cctally setup`"
    summary = f"{available}/{total} available; missing/broken {', '.join(bad)}"
    if stale:
        summary += f"; {len(stale)} stale"
    return CheckResult(
        id="install.symlinks", title="Symlinks",
        severity="warn", summary=summary, remediation=remediation, details=details,
    )


def _check_install_path(s: DoctorState) -> CheckResult:
    # Issue #119: availability-aware. OK iff cctally is ACTUALLY reachable
    # on $PATH via ANY channel — brew `<prefix>/bin`, npm prefix, or source
    # `~/.local/bin` (`shutil.which`, precomputed in the I/O layer). Mere
    # `~/.local/bin` membership is NOT sufficient: doctor can be launched by
    # absolute path or from another UI with `~/.local/bin` on $PATH yet no
    # `cctally` installed there (the brew-only #119 case), which must WARN.
    # `path_includes_local_bin` is only a fail-soft fallback for when the
    # reachability probe could not run (None), so a gather failure never
    # hard-WARNs an otherwise-working install.
    reachable = s.cctally_reachable_on_path
    if reachable is None:
        reachable = bool(s.path_includes_local_bin)
    if reachable:
        return CheckResult(
            id="install.path", title="PATH",
            severity="ok", summary="cctally reachable on $PATH",
            remediation=None, details={},
        )
    # Channel-aware remediation: a Homebrew keg keeps cctally on
    # `<prefix>/bin` and deliberately owns no `~/.local/bin` symlinks
    # (#119), so the `~/.local/bin` / `cctally setup` hint would be wrong
    # for it — point brew users at `brew shellenv` instead (matching the
    # pinned-only-path remediation in `_check_install_symlinks`). Source /
    # npm installs keep the `~/.local/bin` + `cctally setup` guidance.
    if s.install_is_brew:
        remediation = (
            "Put `<prefix>/bin` on your PATH (e.g. `eval \"$(brew shellenv)\"`)"
        )
    else:
        remediation = (
            "Append `export PATH=\"$HOME/.local/bin:$PATH\"` to your shell rc, "
            "or run `cctally setup`"
        )
    return CheckResult(
        id="install.path", title="PATH",
        severity="warn", summary="cctally not reachable on $PATH",
        remediation=remediation,
        details={},
    )


def _check_install_legacy_snippet(s: DoctorState) -> CheckResult:
    if s.legacy_snippet is None:
        return CheckResult(
            id="install.legacy_snippet", title="Legacy status-line snippet",
            severity="ok", summary="not detected",
            remediation=None, details={},
        )
    path, lines = s.legacy_snippet
    location = f"{path}:{lines[0]}" if lines else str(path)
    return CheckResult(
        id="install.legacy_snippet", title="Legacy status-line snippet",
        severity="warn", summary=f"detected at {location}",
        remediation=f"Edit {path} to remove the cctally status-line snippet",
        details={"path": str(path), "line_numbers": list(lines)},
    )


def _check_install_legacy_bespoke(s: DoctorState) -> CheckResult:
    info = s.legacy_bespoke or {"detected": False, "settings_entries": [], "files": []}
    if not info.get("detected"):
        return CheckResult(
            id="install.legacy_bespoke_hooks", title="Legacy bespoke hooks",
            severity="ok", summary="not detected",
            remediation=None, details={},
        )
    n_entries = len(info.get("settings_entries") or [])
    n_files = len(info.get("files") or [])
    return CheckResult(
        id="install.legacy_bespoke_hooks", title="Legacy bespoke hooks",
        severity="warn",
        summary=f"detected ({n_entries} entries, {n_files} files)",
        remediation="Run `cctally setup --migrate-legacy-hooks`",
        details={"entries": n_entries, "files": n_files},
    )


def _check_install_dev_mode(s: DoctorState) -> CheckResult:
    """Always-present, always-ok: reports the resolved data dir and whether
    this process is a dev-checkout or the installed binary.
    Dev-instance isolation (§4, P3).

    Three states, not two — `dev_mode` alone collapses the override case:
      - dev_mode                       → auto-detected checkout (cctally-dev)
      - is_dev_checkout, not dev_mode  → checkout + CCTALLY_DATA_DIR override
      - neither                        → installed (prod)
    Reporting the override case as "installed" was misleading exactly when a
    user runs the per-branch hatch and wants to confirm which instance they
    are on (the binary IS a checkout; setup still refuses it as one)."""
    if s.dev_mode:
        summary = "DEV (auto-detected git checkout)"
    elif s.is_dev_checkout:
        summary = "DEV (git checkout, custom data dir via CCTALLY_DATA_DIR)"
    else:
        summary = "installed"
    # Preview channel (CCTALLY_CHANNEL=preview): note the channel in the
    # summary. Gated → prod (channel="prod") summary is unchanged.
    if s.channel == "preview":
        summary += " · channel: preview"
    return CheckResult(
        id="install.mode", title="Mode",
        severity="ok", summary=summary, remediation=None,
        details={
            "dev_mode": s.dev_mode,
            "is_dev_checkout": s.is_dev_checkout,
            "app_dir": s.app_dir,
            "channel": s.channel,
        },
    )


def _check_install_data_dir(s: DoctorState) -> CheckResult:
    """Where the data folder is, how it was selected, and what a move left
    behind (#1001 §4.10)."""
    facts = s.data_dir or {
        "folder": s.app_dir, "defaultPath": s.app_dir, "source": "default",
        "state": "default"}
    source, folder = facts["source"], facts.get("folder")
    retained = facts.get("retainedCopies") or []
    leftovers = facts.get("leftovers") or []
    move = facts.get("unfinishedMove")
    unsealed = [entry["path"] for entry in retained if not entry["sealed"]]
    severity, summary, remediation = "ok", f"{folder} ({source})", None
    if facts.get("problem"):
        severity, summary = "fail", facts["problem"]
        remediation = ("The checks that read the data folder are left out until this is "
                       f"solved. {facts['nextStep']}")
    elif move:
        severity = "warn"
        summary += f"; a move from {move['from']} to {move['to']} is not finished"
        remediation = f"Finish it: `{facts['finishCommand']}`"
    elif leftovers:
        severity = "warn"
        summary += f"; an interrupted move left {leftovers[0]['path']}"
        size = leftovers[0].get("bytes")
        if size is not None:
            summary += f" ({_format_leftover_bytes(size)})"
        remediation = "Nothing uses it. Remove it: " + ", ".join(
            f"`rm -rf {shlex.quote(entry['path'])}`" for entry in leftovers)
    elif unsealed:
        severity = "warn"
        summary += f"; the replaced copy {unsealed[0]} is not write-protected yet"
        remediation = (f"Connect its disk, then finish that: `{facts['finishCommand']}`")
    elif facts.get("besideData"):
        severity = "warn"
        summary += f"; there is other cctally data in {facts['besideData']}"
        remediation = ("CCTALLY_DATA_DIR selects this folder. Unset it to use the "
                       "other data; the two are never merged.")
    return CheckResult(
        id="install.data_dir", title="Data folder", severity=severity,
        summary=summary, remediation=remediation,
        details={
            "folder": folder,
            "defaultPath": facts["defaultPath"],
            "source": source,
            "state": facts["state"],
            "retainedCopies": retained,
            "leftovers": leftovers,
            "unfinishedMove": move,
        },
    )


def _format_leftover_bytes(size: int) -> str:
    return f"{size / 1e9:.1f} GB" if size >= 1e8 else f"{size / 1e6:.1f} MB"


def _name_effective_folder(result: CheckResult, s: DoctorState) -> CheckResult:
    """Every instruction names the folder in use (#1001 §4.10). The texts are
    written for the default path."""
    facts = s.data_dir
    if (not facts or facts["source"] == "default" or not facts.get("folder")
            or "~/.local/share/cctally/" not in (result.remediation or "")):
        return result
    return dataclasses.replace(result, remediation=result.remediation.replace(
        "~/.local/share/cctally/", shlex.quote(facts["folder"]) + "/"))


def _check_install_update_channel(s: DoctorState) -> CheckResult:
    """Report the configured update (release) channel alongside the install
    method (beta-channel, spec 2026-07-21 §3).

    DISTINCT from the preview `channel` in install.mode: this reports the
    `update.channel` config leaf (stable|beta) that `cctally update` tracks.
    WARN on the brew+beta mismatch — Homebrew IS the stable channel (Q2), so
    a beta opt-in on brew silently resolves stable; the WARN makes that
    explicit and actionable. Otherwise always OK (a diagnostic surface, never
    a hard failure — doctor exits 2 only on FAIL)."""
    channel = s.update_channel or "stable"
    if channel == "beta" and s.install_is_brew:
        return CheckResult(
            id="install.update_channel", title="Update channel",
            severity="warn",
            summary="beta (unavailable on Homebrew — installs track stable)",
            remediation=(
                "Homebrew tracks stable only. Install via npm or source to "
                "receive beta releases, or run "
                "`cctally config set update.channel stable`."
            ),
            details={"channel": channel, "method": "brew"},
        )
    return CheckResult(
        id="install.update_channel", title="Update channel",
        severity="ok", summary=channel, remediation=None,
        details={"channel": channel},
    )


_REQUIRED_HOOK_EVENTS = ("PostToolBatch", "Stop", "SubagentStop")


def _check_hooks_installed(s: DoctorState) -> CheckResult:
    counts = s.hook_counts or {}
    missing = [ev for ev in _REQUIRED_HOOK_EVENTS if counts.get(ev, 0) < 1]
    if not missing:
        return CheckResult(
            id="hooks.installed", title="Hook entries installed",
            severity="ok",
            summary=", ".join(_REQUIRED_HOOK_EVENTS),
            remediation=None,
            details={"counts": {ev: counts.get(ev, 0) for ev in _REQUIRED_HOOK_EVENTS}},
        )
    return CheckResult(
        id="hooks.installed", title="Hook entries installed",
        severity="warn",
        summary=f"missing {', '.join(missing)}",
        remediation="Run `cctally setup`",
        details={
            "counts": {ev: counts.get(ev, 0) for ev in _REQUIRED_HOOK_EVENTS},
            "missing": missing,
        },
    )


_STATUSLINE_REFRESH_SUMMARIES = {
    "present": "set",
    "missing": "not set on a cctally statusLine",
    "absent": "no statusLine configured",
    "foreign": "n/a (custom statusLine command)",
    "unavailable": "settings.json unreadable",
}


def _check_statusline_refresh_interval(s: DoctorState) -> CheckResult:
    """WARN only when a recognized cctally ``statusLine`` command lacks a
    ``refreshInterval`` (#311): without it, statusline-fed usage persistence
    goes quiet while a parent session waits on a long subagent. Every other
    state is OK with its own STABLE summary — the not-applicable states
    (absent/foreign) say so, and `unavailable` says settings were unreadable
    (the hooks.installed / settings warnings already surface that failure, so
    no double-WARN). The kernel reads only the precomputed scalar; the setup
    classifier's I/O happens in doctor_gather_state."""
    state = s.statusline_refresh_state
    summary = _STATUSLINE_REFRESH_SUMMARIES.get(state, _STATUSLINE_REFRESH_SUMMARIES["unavailable"])
    if state == "missing":
        return CheckResult(
            id="hooks.statusline_refresh_interval",
            title="statusLine refreshInterval", severity="warn",
            summary=summary,
            remediation=(
                "Run `cctally setup` to add statusLine.refreshInterval, or set "
                "it manually — see docs/commands/statusline.md"
            ),
            details={"state": state},
        )
    return CheckResult(
        id="hooks.statusline_refresh_interval",
        title="statusLine refreshInterval", severity="ok",
        summary=summary, remediation=None, details={"state": state},
    )


def _check_hooks_recent_activity_24h(s: DoctorState) -> CheckResult:
    act = s.log_activity_24h or {"fires": 0, "errors": 0,
                                  "by_event": {}, "last_fire_ago_s": None,
                                  "oauth_ok": 0, "throttled": 0}
    fires = act.get("fires") or 0
    errors = act.get("errors") or 0
    if fires == 0:
        return CheckResult(
            id="hooks.recent_activity_24h", title="Recent activity (24h)",
            severity="warn", summary="0 fires",
            remediation="No hook fired in last 24h. Restart Claude Code, or run `cctally setup`.",
            details={"fires": 0, "errors": errors, "by_event": act.get("by_event") or {},
                     "last_fire_age_s": act.get("last_fire_ago_s")},
        )
    ratio = errors / fires if fires else 0.0
    if ratio >= 0.5:
        return CheckResult(
            id="hooks.recent_activity_24h", title="Recent activity (24h)",
            severity="warn",
            summary=f"high error ratio ({errors}/{fires})",
            remediation="Check ~/.local/share/cctally/logs/hook-tick.log",
            details={"fires": fires, "errors": errors, "ratio": ratio,
                     "by_event": act.get("by_event") or {}},
        )
    return CheckResult(
        id="hooks.recent_activity_24h", title="Recent activity (24h)",
        severity="ok",
        summary=f"{fires} fires, {errors} errors",
        remediation=None,
        details={"fires": fires, "errors": errors,
                 "by_event": act.get("by_event") or {},
                 "last_fire_age_s": act.get("last_fire_ago_s")},
    )


def _check_hooks_last_fire_age(s: DoctorState) -> CheckResult:
    act = s.log_activity_24h or {}
    age = act.get("last_fire_ago_s")
    if age is None:
        return CheckResult(
            id="hooks.last_fire_age", title="Last hook fire",
            severity="warn", summary="never",
            remediation="No hook has fired yet. Restart Claude Code.",
            details={"last_fire_age_s": None},
        )
    if age > 3600:
        return CheckResult(
            id="hooks.last_fire_age", title="Last hook fire",
            severity="warn", summary=f"{int(age)}s ago",
            remediation="No hook fired in >1h. Claude Code may not be running.",
            details={"last_fire_age_s": int(age)},
        )
    return CheckResult(
        id="hooks.last_fire_age", title="Last hook fire",
        severity="ok", summary=f"{int(age)}s ago",
        remediation=None,
        details={"last_fire_age_s": int(age)},
    )


def _check_oauth_token_present(s: DoctorState) -> CheckResult:
    if s.oauth_token_present:
        return CheckResult(
            id="oauth.token_present", title="OAuth token",
            severity="ok", summary="present",
            remediation=None, details={},
        )
    return CheckResult(
        id="oauth.token_present", title="OAuth token",
        severity="fail", summary="missing",
        remediation="Log into Claude Code to populate the OAuth token",
        details={},
    )


def _db_file_check(label_id: str, label_title: str, status: Optional[dict],
                   rebuild_hint: str) -> CheckResult:
    if status is None:
        return CheckResult(
            id=label_id, title=label_title,
            severity="fail", summary="state unavailable",
            remediation="Re-run; see stderr",
            details={"reason": "gather returned None"},
        )
    interrupted = status.get("_interrupted_rebuild")
    if interrupted and interrupted.get("live") is True:
        return CheckResult(
            id=label_id,
            title=label_title,
            severity="warn",
            summary="stats.db rebuild is in progress",
            remediation="Wait for the active rebuild to finish, then re-run Doctor.",
            details={
                "path": status["path"],
                "interrupted_rebuild": interrupted,
            },
        )
    # #1053 §6.5: confirmed maintenance, only on explicit metadata (the
    # file-status read's own outcome). A refused open reports here; an
    # absent file with a maintenance kind reports after the non-live
    # interrupted rebuild, as absence does. #1220 §6.5: evidence that blocks
    # stats.db reports here for an absent file too, because the recovery
    # that the interrupted-rebuild row promises cannot run past it.
    reads = status.get("_reads") if isinstance(status.get("_reads"), dict) else {}
    maintenance_kind = _maintenance_kind(reads.get("file_status"))
    if maintenance_kind not in _STATS_MAINTENANCE_FILE_ROWS:
        maintenance_kind = None
    absent_maintenance = (maintenance_kind is not None
                          and maintenance_kind not in _STATS_BLOCKED_KINDS
                          and status.get("_file_exists") is False
                          and not status.get("_open_error"))
    if maintenance_kind is not None and not absent_maintenance:
        return _db_file_maintenance_result(label_id, label_title, status,
                                           maintenance_kind)
    if status.get("_open_error") and status.get("_open_refused"):
        # #787 / #861 AD20/AD22: the diagnostic session refused the store as
        # unavailable (a WAL-header stats.db the next owner open converts, a
        # data directory not established as private, a missing maintenance
        # lock). Not an open failure: no FAIL and no restore remediation.
        return CheckResult(
            id=label_id, title=label_title,
            severity="warn",
            summary=f"unavailable ({label_title} could not be read)",
            remediation=None,
            details=_open_error_details(status),
        )
    if status.get("_open_error"):
        return CheckResult(
            id=label_id, title=label_title,
            severity="fail", summary=f"could not open: {status['_open_error']}",
            remediation=rebuild_hint,
            details=_open_error_details(status),
        )
    if interrupted and interrupted.get("live") is False:
        return CheckResult(
            id=label_id,
            title=label_title,
            severity="warn",
            summary="interrupted rebuild detected; next guarded open will recover",
            remediation=(
                "Run `cctally report` or restart `cctally dashboard` to retry "
                "automatic recovery. If recovery fails, run "
                "`cctally db rebuild --db stats`."
            ),
            details={
                "path": status["path"],
                "interrupted_rebuild": interrupted,
            },
        )
    if absent_maintenance:
        return _db_file_maintenance_result(label_id, label_title, status,
                                           maintenance_kind)
    if status.get("_file_exists") is False:
        return CheckResult(
            id=label_id, title=label_title,
            severity="warn", summary="absent (fresh install)",
            remediation=None,
            details={"path": status["path"]},
        )
    return CheckResult(
        id=label_id, title=label_title,
        severity="ok",
        summary=f"version {status['user_version']} / {status['registry_size']} known",
        remediation=None,
        details={"path": status["path"],
                 "user_version": status["user_version"],
                 "registry_size": status["registry_size"]},
    )


def _db_file_maintenance_result(label_id: str, label_title: str,
                                status: dict, kind: str,
                                rows: Optional[dict] = None) -> CheckResult:
    """#1053 §6.5: the file check's WARN under confirmed maintenance, with
    the typed refusal when an exception occurred (never a fabricated one
    for an absent file). ``rows`` is the store's wording table (§6.9:
    `_CACHE_MAINTENANCE_FILE_ROWS` for cache.db). #1220 §6.5: evidence that
    blocks stats.db until the user acts is a FAIL, without that refusal."""
    summary, remediation = (rows or _STATS_MAINTENANCE_FILE_ROWS)[kind]
    details = (_open_error_details(status) if status.get("_open_error")
               else {"path": status["path"]})
    blocked = kind in _STATS_BLOCKED_KINDS
    if blocked:
        # The store layer calls every refusal by a control maintenance.
        details.pop("refusal", None)
    else:
        details["maintenance"] = True
    details.update(_maintenance_details(kind))
    return CheckResult(
        id=label_id, title=label_title,
        severity="fail" if blocked else "warn", summary=summary,
        remediation=remediation, details=details,
    )


def _check_db_stats_file(s: DoctorState) -> CheckResult:
    return _db_file_check("db.stats.file", "stats.db", s.stats_db_status,
                          "Restore from backup, or `cctally setup --uninstall --purge` + re-record")


def _check_db_cache_file(s: DoctorState) -> CheckResult:
    marker = s.cache_repair_marker
    if marker and marker.get("exists"):
        if marker.get("live") is True:
            return CheckResult(
                id="db.cache.file",
                title="cache.db",
                severity="warn",
                summary="repair in progress",
                remediation="Wait for the active cache repair to finish.",
                details={"repair_marker": marker},
            )
        return CheckResult(
            id="db.cache.file",
            title="cache.db",
            severity="warn",
            summary="stale repair owner",
            remediation="Run `cctally cache-sync --rebuild`",
            details={"repair_marker": marker},
        )
    # #1053 §6.9: proven contention on the cache maintenance lock (the
    # gather records it only then, and never beside a marker or a pending
    # quarantine) is maintenance in progress, not an open failure.
    status = s.cache_db_status
    kind = status.get("_maintenance_kind") if isinstance(status, dict) else None
    if kind in _CACHE_MAINTENANCE_FILE_ROWS:
        return _db_file_maintenance_result("db.cache.file", "cache.db",
                                           status, kind,
                                           _CACHE_MAINTENANCE_FILE_ROWS)
    return _db_file_check("db.cache.file", "cache.db", s.cache_db_status,
                          "Run `cctally cache-sync --rebuild`")


def _migrations_by_status(status: Optional[dict]) -> dict[str, list[str]]:
    if not status:
        return {"applied": [], "skipped": [], "pending": [], "failed": []}
    out = {"applied": [], "skipped": [], "pending": [], "failed": []}
    for m in status.get("migrations") or []:
        out.setdefault(m["status"], []).append(m["name"])
    return out


def _check_db_migrations_applied(s: DoctorState) -> CheckResult:
    # #1053 §6.4: beside stats maintenance the cache.db half decides first.
    kind = _stats_file_maintenance_kind(s)
    refused = (_refused_dependency(s, "cache.db") if kind is not None
               else _refused_dependency(s, "stats.db", "cache.db",
                                        stats_read="file_status"))
    if refused is not None:
        return _refused_dependency_result(
            "db.migrations.applied", "Migrations", refused)
    both = {}
    for db_label, st in (("stats.db", s.stats_db_status), ("cache.db", s.cache_db_status)):
        both[db_label] = (_stats_unavailable_half(kind)
                          if db_label == "stats.db" and kind is not None
                          else _migrations_by_status(st))
    any_failed = any(both[d].get("failed") for d in both)
    any_skipped = any(both[d].get("skipped") for d in both)
    if any_failed:
        failed = [(d, n) for d, info in both.items()
                  for n in info.get("failed", ())]
        return CheckResult(
            id="db.migrations.applied", title="Migrations",
            severity="fail",
            summary=f"{len(failed)} failed",
            remediation="Run `cctally db status`; see ~/.local/share/cctally/logs/migration-errors.log",
            details={"failed": failed, "by_db": both},
        )
    if any_skipped:
        skipped = [(d, n) for d, info in both.items()
                   for n in info.get("skipped", ())]
        return CheckResult(
            id="db.migrations.applied", title="Migrations",
            severity="warn",
            summary=f"{len(skipped)} skipped",
            remediation="Run `cctally db unskip <name>` if you want to retry",
            details={"skipped": skipped, "by_db": both},
        )
    if kind is not None:
        return _refused_dependency_result(
            "db.migrations.applied", "Migrations",
            _stats_maintenance(s, kind))
    total_applied = sum(len(both[d]["applied"]) for d in both)
    total_registered = ((s.stats_db_status or {}).get("registry_size", 0)
                        + (s.cache_db_status or {}).get("registry_size", 0))
    return CheckResult(
        id="db.migrations.applied", title="Migrations",
        severity="ok",
        summary=f"{total_applied}/{total_registered} applied",
        remediation=None,
        details={"by_db": both},
    )


def _check_db_migrations_pending(s: DoctorState) -> CheckResult:
    # #1053 §6.4: beside stats maintenance only cache.db's rows are read;
    # the synthetic pending rows of a maintenance-absent stats.db are not.
    kind = _stats_file_maintenance_kind(s)
    both = {db: _migrations_by_status(st)
            for db, st in (("stats.db", s.stats_db_status),
                           ("cache.db", s.cache_db_status))
            if not (db == "stats.db" and kind is not None)}
    pending = [(d, n) for d, info in both.items() for n in info["pending"]]
    if not pending:
        refused = (_refused_dependency(s, "cache.db") if kind is not None
                   else _refused_dependency(s, "stats.db", "cache.db",
                                            stats_read="file_status"))
        if refused is not None:
            return _refused_dependency_result(
                "db.migrations.pending", "Pending migrations", refused)
        if kind is not None:
            return _refused_dependency_result(
                "db.migrations.pending", "Pending migrations",
                _stats_maintenance(s, kind))
        return CheckResult(
            id="db.migrations.pending", title="Pending migrations",
            severity="ok", summary="none pending",
            remediation=None, details={},
        )
    return CheckResult(
        id="db.migrations.pending", title="Pending migrations",
        severity="warn",
        summary=f"{len(pending)} pending",
        remediation="Run any cctally command — opens the DB and applies pending migrations",
        details={"pending": pending},
    )


def _check_db_version_ahead(s: DoctorState) -> CheckResult:
    """Classify each DB's ``user_version`` versus what this binary expects.

    stats.db follows the EPOCH model (DB journal redesign §7.1): it is a
    DISPOSABLE index stamped at ``STATS_INDEX_EPOCH`` (injected as ``epoch``
    into ``stats_db_status`` by the gather layer), NOT a versioned migration
    target. Classification:
      * ``uv == epoch`` (a cut-over install)      → HEALTHY (steady state)
      * ``uv <= legacy_head`` (pre-cutover, ≤13)  → HEALTHY (cuts over on open)
      * ``uv > legacy_head`` AND ``!= epoch``      → §7.1 index MISMATCH: WARN.
        With retained journal bytes it self-heals by journal REBUILD on the next
        open; without them it fails closed and asks the operator to restore the
        durable source. The remediation never points at the retired
        `db recover --db stats`.

    cache.db is unchanged (issue #145): a ``user_version`` past the cache
    registry head auto-heals on the next open → WARN. doctor reads raw
    ``user_version`` (no dispatcher), so it reports without healing/bricking.
    """
    def _eval_stats(status):
        if not status:
            return None
        uv = status.get("user_version", 0) or 0
        legacy_head = status.get("registry_size", 0) or 0  # frozen stats head (13)
        epoch = status.get("epoch")
        if epoch is None:
            # Fallback kept in lockstep with _cctally_core.STATS_INDEX_EPOCH; the
            # gather layer injects the real constant, so this only guards a hand-
            # built DoctorState that omitted it. It sat at 1000 against a current
            # constant of 1008 for eight epochs, which made this guard report a
            # current index as a mismatch; keep this in lockstep with core
            # (#496 S5b §6.1). It stays a literal because this kernel is pure and
            # must not import `_cctally_core`.
            epoch = 1026
        mismatch = uv > legacy_head and uv != epoch
        return {"user_version": uv, "legacy_head": legacy_head, "epoch": epoch,
                "mismatch": mismatch}

    def _eval_cache(status):
        if not status:
            return None
        uv = status.get("user_version", 0) or 0
        rs = status.get("registry_size", 0) or 0
        return {"user_version": uv, "registry_size": rs, "ahead": uv > rs}

    # #1053 §6.4: beside stats maintenance the unread stats half is marked
    # unavailable; a cache version ahead keeps its result.
    kind = _stats_file_maintenance_kind(s)
    stats = None if kind is not None else _eval_stats(s.stats_db_status)
    cache = _eval_cache(s.cache_db_status)
    stats_mismatch = bool(stats and stats["mismatch"])
    cache_ahead = bool(cache and cache["ahead"])
    if stats_mismatch:
        stats["journal_present"] = bool(s.journal_present)
        stats["journal_has_bytes"] = bool(s.journal_has_bytes)
    details = {"stats.db": (_stats_unavailable_half(kind) if kind is not None
                            else stats),
               "cache.db": cache}

    if stats_mismatch:
        if not s.journal_has_bytes:
            return CheckResult(
                id="db.version_ahead", title="Version ahead", severity="warn",
                summary=(
                    f"stats.db index mismatch (v{stats['user_version']} ≠ epoch "
                    f"v{stats['epoch']}) — no journal data available"
                ),
                remediation=(
                    "Restore the journal/ directory from backup, then run "
                    "`cctally db rebuild --db stats`"
                ),
                details=details,
            )
        return CheckResult(
            id="db.version_ahead", title="Version ahead", severity="warn",
            summary=(f"stats.db index mismatch (v{stats['user_version']} ≠ epoch "
                     f"v{stats['epoch']}) — rebuilds from journal"),
            remediation=("Auto-heals by journal rebuild on next command; if it "
                         "persists, run `cctally db rebuild --db stats`"),
            details=details,
        )
    if cache_ahead:
        return CheckResult(
            id="db.version_ahead", title="Version ahead", severity="warn",
            summary=f"cache.db ahead (v{cache['user_version']} > known v{cache['registry_size']}) — auto-heals",
            remediation="Auto-heals on next command, or run `cctally db recover --db cache`",
            details=details,
        )
    refused = (_refused_dependency(s, "cache.db") if kind is not None
               else _refused_dependency(s, "stats.db", "cache.db",
                                        stats_read="file_status"))
    if refused is None and kind is not None:
        refused = _stats_maintenance(s, kind)
    if refused is not None:
        return _refused_dependency_result(
            "db.version_ahead", "Version ahead", refused)
    return CheckResult(
        id="db.version_ahead", title="Version ahead", severity="ok",
        summary="none ahead", remediation=None, details=details,
    )


# --- #997 D10: the detached rebuild workers -------------------------------
#
# `rebuild_workers` is gathered read-only by `doctor_gather_state` through
# `_cctally_store.rebuild_worker_snapshot` (no worker or admission flock is
# ever taken): per worker the run state, the launch ledger, the process
# identities probed BEFORE a re-read of both files, and the pending marker.
# The kernel classifies it with `_lib_worker_launches` (read-only) — a death is
# never inferred from elapsed time.

#: No progress write for this long reads as "no progress" (spec D10).
REBUILD_STALL_SECONDS = 600
#: A marker pending this long with no worker running warns.
REBUILD_PENDING_SECONDS = 600
#: Recovered deaths this recent are listed in `details`.
REBUILD_RECENT_DEATH_SECONDS = 7 * 86400
#: §5.2's resident-memory bound.
REBUILD_MEMORY_BOUND_BYTES = 2 * 1024 ** 3

_REBUILD_NOUN = {"epoch": "stats.db upgrade rebuild",
                 "heal": "stats.db auto-heal"}
_REBUILD_CLEAN = {
    "epoch": frozenset({"success", "current"}),
    "heal": frozenset({"success", "no-request", "declined-readable"}),
}
_REBUILD_RETRYABLE = {
    "epoch": frozenset(),
    "heal": frozenset({"maintenance-busy", "ingest-busy"}),
}


def rebuild_outcome_class(worker: str, outcome, *, decline_reason=None,
                          finalization=None) -> str:
    """``clean`` | ``retryable`` | ``failing`` (spec D10 outcome classes).

    ``declined-unconfirmed`` is clean only when the store re-probed healthy
    (``integrity_check_ok``). A pending finalization never lowers the primary
    class: it turns a clean outcome retryable and leaves a failing one
    failing. Any outcome not listed is failing until it is added.
    """
    if worker == "heal" and outcome == "declined-unconfirmed":
        primary = ("clean" if decline_reason == "integrity_check_ok"
                   else "failing")
    elif outcome in _REBUILD_CLEAN.get(worker, ()):
        primary = "clean"
    elif outcome in _REBUILD_RETRYABLE.get(worker, ()):
        primary = "retryable"
    else:
        primary = "failing"
    if primary == "clean" and finalization == "pending":
        return "retryable"
    return primary


def _rebuild_parse_iso(value) -> "dt.datetime | None":
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def _rebuild_age_seconds(now: dt.datetime, value) -> "float | None":
    parsed = _rebuild_parse_iso(value)
    if parsed is None:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    return max(0.0, (now - parsed).total_seconds())


def _rebuild_minutes(seconds) -> int:
    return int((seconds or 0) // 60)


def _rebuild_ledger_summary(ledger: dict) -> dict:
    import _lib_worker_launches as wl
    return {
        "unresolved": [dict(e) for e in wl.unresolved(ledger)],
        "counts": dict(ledger.get("counts") or {}),
        "lastDeathAt": ledger.get("lastDeathAt"),
        "newest": dict(wl.newest(ledger) or {}) or None,
    }


def assess_rebuild_worker(worker: str, snapshot, now_utc) -> dict:
    """One worker's D10 classification from its read-only snapshot.

    Returns ``{"severity", "warnings": [sentence, ...], "summary", "row",
    "details"}``: ``warnings`` holds every warn sentence in table order and
    ``summary`` the single sentence that describes the worker.
    """
    import _lib_worker_launches as wl

    noun = _REBUILD_NOUN[worker]
    snapshot = snapshot or {}
    state = snapshot.get("state")
    run = state.get("run") if isinstance(state, dict) else None
    run = run if isinstance(run, dict) else None
    identities = snapshot.get("identities") or {}
    ledger = snapshot.get("ledger") or wl.empty_ledger()
    # Read-only: settlements the evidence supports, never written back.
    classified = wl.classify(ledger, state, identities)["ledger"]
    pending = snapshot.get("pending") or {}
    if worker == "epoch" and (pending.get("journalTail")
                              or (run or {}).get("journalTail")):
        noun = "stats.db journal tail recovery"
    warnings: list = []
    rows: list = []
    details: dict = {
        "state": state,
        "stateUnreadable": bool(snapshot.get("stateUnreadable")),
        "ledgerUnreadable": bool(snapshot.get("ledgerUnreadable")),
        "ledger": _rebuild_ledger_summary(classified),
        "liveness": None,
        "pending": pending,
        "recoveredDeaths": [],
    }
    if snapshot.get("gatherError"):
        details["gatherError"] = snapshot["gatherError"]

    if snapshot.get("stateUnreadable"):
        rows.append("unreadable")
        warnings.append(f"the {noun} state is unreadable")

    running = run is not None and run.get("status") == "running"
    running_alive = False
    if running:
        live = wl.liveness(run, identities)
        details["liveness"] = live
        if live != "gone":
            running_alive = True
            n = _rebuild_minutes(_rebuild_age_seconds(now_utc,
                                                      run.get("startedAt")))
            idle = _rebuild_age_seconds(
                now_utc, run.get("progressAt") or run.get("startedAt"))
            if idle is not None and idle >= REBUILD_STALL_SECONDS:
                rows.append("stalled")
                warnings.append(
                    f"a {noun} has been running for {n} minutes with no "
                    f"progress for {_rebuild_minutes(idle)} minutes")
            else:
                rows.append("running")
                warnings.append(f"a {noun} has been running for {n} minutes")

    # The last decisive launch, in ledger (launch) order: a launch not yet
    # started (unacknowledged, unresolved) and a `busy` loser decide nothing.
    decisive = None
    for entry in reversed(classified.get("entries") or []):
        outcome = entry.get("outcome")
        if outcome == "busy":
            continue
        if not outcome and not (isinstance(entry.get("ack"), dict)
                                and entry["ack"].get("kind") == "started"):
            continue
        decisive = entry
        break
    finished_run = run if run is not None and run.get("status") == "finished" \
        else None
    ok_summary = None
    if not running_alive:
        # A state still `running` whose process is confirmed gone is a death:
        # any newer run would have replaced the slot when it started.
        died = bool(decisive and decisive.get("outcome") in wl.DEATHS) \
            or running
        if died:
            rows.append("died")
            warnings.append(f"the last {noun} died without finishing")
            details["preStart"] = bool(
                decisive and decisive.get("outcome") == "died-pre-start")
            details["launchId"] = (decisive or run or {}).get("launchId")
        elif decisive is not None and decisive.get("outcome") == "spawn-failed":
            rows.append("spawn-failed")
            warnings.append(f"the last {noun} failed (spawn-failed)")
        else:
            outcome = decline = finalization = peak = None
            if finished_run is not None and (
                    decisive is None
                    or decisive.get("launchId") == finished_run.get("launchId")):
                outcome = finished_run.get("outcome")
                decline = finished_run.get("declineReason")
                finalization = finished_run.get("finalization")
                peak = finished_run.get("peakResidentBytes")
            elif decisive is not None and str(
                    decisive.get("outcome") or "").startswith("finished:"):
                outcome = decisive["outcome"][len("finished:"):]
            if outcome is not None:
                cls = rebuild_outcome_class(
                    worker, outcome, decline_reason=decline,
                    finalization=finalization)
                details["outcomeClass"] = cls
                if cls == "failing":
                    rows.append("failed")
                    warnings.append(f"the last {noun} failed ({outcome})")
                if isinstance(peak, (int, float)) and \
                        peak > REBUILD_MEMORY_BOUND_BYTES:
                    rows.append("memory")
                    warnings.append(
                        f"the last {noun} used {peak / 1024 ** 3:.1f} GiB of "
                        f"memory, above its 2 GiB bound")
                ok_summary = f"the last {noun} finished ({outcome})"
        if (pending.get("present") and pending.get("indexPending") is not False):
            age = _rebuild_age_seconds(now_utc, pending.get("since"))
            if age is not None and age >= REBUILD_PENDING_SECONDS:
                rows.append("pending")
                warnings.append(
                    f"a {noun} has been pending for {_rebuild_minutes(age)} "
                    f"minutes with no worker running")
                if not wl.has_launch_capacity(classified):
                    # The spawner withholds launches at capacity; the
                    # pending row says why, with no new sentence.
                    details["admission"] = "launch-capacity"
                    details["unresolvedCount"] = len(
                        wl.unresolved(classified))
    for death in (state or {}).get("deaths") or []:
        age = _rebuild_age_seconds(now_utc, death.get("detectedAt"))
        if age is not None and age <= REBUILD_RECENT_DEATH_SECONDS:
            details["recoveredDeaths"].append(dict(death))
    if ok_summary is None:
        ok_summary = f"no {noun} has run"
    severity = "warn" if warnings else "ok"
    details["rows"] = rows
    return {
        "severity": severity,
        "warnings": warnings,
        "summary": warnings[0] if warnings else ok_summary,
        "row": rows[0] if rows else ("idle" if state is None else "ok"),
        "details": details,
    }


def _check_db_rebuild_worker(s: DoctorState) -> CheckResult:
    """`db.rebuild_worker` (#997 D10): running, stalled, dead, failed or
    pending stats.db upgrade rebuilds and auto-heals."""
    return rebuild_worker_check(s.rebuild_workers, s.now_utc)


def rebuild_worker_check(rebuild_workers, now_utc) -> CheckResult:
    """The `db.rebuild_worker` result from the gathered worker snapshots
    alone. The doctor check and the dashboard's deferred frames
    (`rebuild_worker_envelope_value`) both build it here, so their wording
    and precedence cannot drift apart."""
    snapshots = rebuild_workers or {}
    assessed = {
        worker: assess_rebuild_worker(worker, snapshots.get(worker),
                                      now_utc)
        for worker in ("epoch", "heal")
    }
    warnings = [w for worker in ("epoch", "heal")
                for w in assessed[worker]["warnings"]]
    severity = _max_severity([a["severity"] for a in assessed.values()])
    summary = "; ".join(warnings) if warnings else "; ".join(
        assessed[worker]["summary"] for worker in ("epoch", "heal"))
    return CheckResult(
        id="db.rebuild_worker", title="Rebuild worker", severity=severity,
        summary=summary, remediation=None,
        details={worker: assessed[worker]["details"]
                 for worker in ("epoch", "heal")},
    )


_FRESHNESS_UNAVAILABLE = {
    "stats_maintenance": (
        "unavailable (stats.db maintenance in progress)",
        "Retry after the stats.db maintenance finishes.",
    ),
    "stats_unreadable": (
        "unavailable (stats.db could not be read)",
        "See the stats.db check.",
    ),
}


def _check_data_latest_snapshot_age(s: DoctorState) -> CheckResult:
    """Is the usage write path alive? (#1018, spec 5.4.)

    The evidence is the newer of the held-inclusive materialized snapshot and
    the newest admitted reading, each counted only when no later than now.
    Fresh positive evidence decides even when a source failed; stale or absent
    evidence with a failed source is "unavailable", never silence.
    """
    now = s.now_utc

    def _valid(moment):
        return moment if moment is not None and moment <= now else None

    def _age(moment):
        return int((now - moment).total_seconds())

    snapshot = _valid(s.latest_snapshot_at)
    reading = _valid(s.latest_reading_at)
    valid = [moment for moment in (snapshot, reading) if moment is not None]
    candidate = max(valid) if valid else None
    cand_age = _age(candidate) if candidate is not None else None
    reason = s.freshness_unavailable_reason
    reads = _stats_reads(s)
    # #1053 §6.4: a freshness read that recorded nothing falls back to the
    # file status's confirmed maintenance.
    maintenance_kind = _maintenance_kind(reads.get("freshness"))
    if maintenance_kind is None and "freshness" not in reads:
        maintenance_kind = _maintenance_kind(reads.get("file_status"))
        if reason is None and maintenance_kind is not None:
            reason = ("stats_unreadable"
                      if maintenance_kind in _STATS_BLOCKED_KINDS
                      else "stats_maintenance")

    effective = candidate
    blocked: dict = {}
    if candidate is not None and cand_age <= 300:
        sev, summary, rem = "ok", f"{cand_age}s ago", None
    elif reason:
        sev = "warn"
        summary, rem = _FRESHNESS_UNAVAILABLE.get(
            reason, _FRESHNESS_UNAVAILABLE["stats_unreadable"])
        if (reason == "stats_maintenance"
                and maintenance_kind in ("pending_quarantine", "transient")):
            # #1053 §6.5: waiting is not the remedy for these two kinds.
            summary, rem = _STATS_MAINTENANCE_DEPENDENT_ROWS[maintenance_kind]
        elif maintenance_kind in _STATS_BLOCKED_KINDS:
            # #1220 §6.5: the reason stays `stats_unreadable`.
            summary, rem = _stats_dependent_row(s, maintenance_kind)
            blocked = {"refused_store": "stats.db",
                       **_maintenance_details(maintenance_kind)}
        effective = None
    elif candidate is not None and cand_age <= 3600:
        sev, summary = "warn", f"{cand_age}s ago"
        rem = "Recent but not current. Check Claude Code session is active."
    elif candidate is not None:
        sev, summary = "fail", f"{cand_age}s ago"
        rem = "No snapshot in >1h. Hooks may be broken — check `cctally setup --status`."
    else:
        sev, summary = "fail", "never"
        rem = "Check hooks are installed and Claude Code is running"

    details: dict = {
        "latest_snapshot_at": (
            s.latest_snapshot_at.isoformat()
            if s.latest_snapshot_at is not None else None
        ),
    }
    if s.latest_snapshot_at is not None:
        details["latest_snapshot_age_s"] = (
            _age(snapshot) if snapshot is not None else None
        )
    details.update({
        "latest_reading_at": (
            s.latest_reading_at.isoformat()
            if s.latest_reading_at is not None else None
        ),
        "latest_reading_age_s": _age(reading) if reading is not None else None,
        "effective_freshness_at": (
            effective.isoformat() if effective is not None else None
        ),
        "effective_freshness_age_s": (
            _age(effective) if effective is not None else None
        ),
        "freshness_unavailable_reason": reason,
        **blocked,
    })
    return CheckResult(
        id="data.latest_snapshot_age", title="Latest snapshot",
        severity=sev, summary=summary, remediation=rem, details=details,
    )


def _check_statusline_pipeline(s: DoctorState) -> CheckResult:
    """Report transport, selected, control, and authority health separately."""
    pipeline = s.statusline_pipeline if isinstance(s.statusline_pipeline, dict) else {}
    tombstones = pipeline.get("tombstones")
    tombstones = tombstones if isinstance(tombstones, dict) else {}
    details = {
        "transport_age_seconds": pipeline.get("transport_age_seconds"),
        "selected_age_seconds": pipeline.get("selected_age_seconds"),
        "active_candidate_count": pipeline.get("active_candidate_count", 0),
        "control_db_agrees": pipeline.get("control_db_agrees"),
        "tombstones": tombstones,
    }
    if any(value in {"invalid", "inflight"} for value in tombstones.values()):
        return CheckResult(
            id="data.statusline_pipeline", title="Statusline pipeline",
            severity="warn", summary="authoritative state needs repair",
            remediation="Run `cctally refresh-usage`", details=details,
        )
    if pipeline.get("control_db_agrees") is False:
        return CheckResult(
            id="data.statusline_pipeline", title="Statusline pipeline",
            severity="warn", summary="selected control disagrees with database",
            remediation="Run `cctally refresh-usage`, then inspect active sessions",
            details=details,
        )
    transport_age = pipeline.get("transport_age_seconds")
    selected_age = pipeline.get("selected_age_seconds")
    transport_age = (
        float(transport_age)
        if isinstance(transport_age, (int, float)) and not isinstance(transport_age, bool)
        else math.inf
    )
    selected_age = (
        float(selected_age)
        if isinstance(selected_age, (int, float)) and not isinstance(selected_age, bool)
        else math.inf
    )
    if transport_age < 90 and selected_age >= 300:
        return CheckResult(
            id="data.statusline_pipeline", title="Statusline pipeline",
            severity="warn", summary="timer active; selected usage stale",
            remediation="Run `cctally refresh-usage`, then inspect active sessions",
            details=details,
        )
    if transport_age >= 90:
        summary = "no recent regular-pool timer observed"
    elif selected_age < 300:
        summary = "timer and selected usage fresh"
    else:
        summary = "selected usage awaiting next active timer"
    return CheckResult(
        id="data.statusline_pipeline", title="Statusline pipeline",
        severity="ok", summary=summary, remediation=None, details=details,
    )


def _check_data_cache_sync_state(s: DoctorState) -> CheckResult:
    refused = _refused_dependency(s, "cache.db")
    if refused is not None:
        return _refused_dependency_result(
            "data.cache_sync_state", "Claude cache", refused)
    count = s.cache_entries_count or 0
    if count == 0:
        if s.claude_jsonl_present:
            return CheckResult(
                id="data.cache_sync_state", title="Claude cache",
                severity="warn",
                summary="0 entries despite JSONL files present",
                remediation="Run `cctally cache-sync --rebuild`",
                details={"entries": 0, "claude_jsonl_present": True},
            )
        return CheckResult(
            id="data.cache_sync_state", title="Claude cache",
            severity="ok", summary="0 entries (no JSONL corpus)",
            remediation=None,
            details={"entries": 0, "claude_jsonl_present": False},
        )
    if s.cache_last_entry_at is None:
        age_s = None
    else:
        age_s = int((s.now_utc - s.cache_last_entry_at).total_seconds())
    if age_s is not None and age_s > 24 * 3600:
        return CheckResult(
            id="data.cache_sync_state", title="Claude cache",
            severity="warn",
            summary=f"{count:,} entries; last sync {age_s}s ago (>24h)",
            remediation="Run `cctally cache-sync --rebuild`",
            details={"entries": count, "cache_last_entry_age_s": age_s},
        )
    return CheckResult(
        id="data.cache_sync_state", title="Claude cache",
        severity="ok",
        summary=f"{count:,} entries; last sync {age_s}s ago" if age_s is not None
                else f"{count:,} entries",
        remediation=None,
        details={"entries": count, "cache_last_entry_age_s": age_s},
    )


def _check_data_codex_cache(s: DoctorState) -> CheckResult:
    count = s.codex_entries_count or 0
    if count == 0:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "data.codex_cache", "Codex cache", refused)
    if count == 0 and not s.codex_jsonl_present:
        return CheckResult(
            id="data.codex_cache", title="Codex cache",
            severity="ok", summary="none (no Codex session JSONL found)",
            remediation=None,
            details={"entries": 0, "codex_jsonl_present": False},
        )
    if count == 0 and s.codex_jsonl_present:
        return CheckResult(
            id="data.codex_cache", title="Codex cache",
            severity="warn",
            summary="0 entries despite Codex JSONL files present",
            remediation="Run `cctally cache-sync --source codex --rebuild`",
            details={"entries": 0, "codex_jsonl_present": True},
        )
    if s.codex_last_entry_at is None:
        age_s = None
    else:
        age_s = int((s.now_utc - s.codex_last_entry_at).total_seconds())
    if age_s is not None and age_s > 24 * 3600:
        return CheckResult(
            id="data.codex_cache", title="Codex cache",
            severity="warn",
            summary=f"{count:,} entries; last sync {age_s}s ago (>24h)",
            remediation="Run `cctally cache-sync --source codex --rebuild`",
            details={"entries": count, "codex_last_entry_age_s": age_s},
        )
    return CheckResult(
        id="data.codex_cache", title="Codex cache",
        severity="ok",
        summary=f"{count:,} entries; last sync {age_s}s ago" if age_s is not None
                else f"{count:,} entries",
        remediation=None,
        details={"entries": count, "codex_last_entry_age_s": age_s},
    )


def _utc_day_label(stamp: object) -> str:
    """One ISO stamp as its UTC calendar day, or `""` when unusable.

    A text slice is not this: `"2026-08-25T23:00:00+02:00"[:10]` is
    `2026-08-25` where the UTC day is the 25th only by luck of the offset,
    and the store holds mixed offset spellings.
    """
    if not stamp:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")


def _age_seconds(stamp: object, now_utc: dt.datetime) -> Optional[int]:
    """Seconds between an ISO-8601 UTC stamp and ``now_utc``; None if unusable."""
    if not stamp:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return int((now_utc - parsed.astimezone(dt.timezone.utc)).total_seconds())


#: How long a budgeted decline may stand before it stops being self-healing.
#: The hook hands the drain to a detached worker on every decline (throttled
#: hourly), so a deferral older than this means the hand-off is not landing.
#: Same hour as `CODEX_INGEST_BACKLOG_STUCK_SECONDS`, for the same reason.
CODEX_REPLAY_DEFERRED_WARN_SECONDS = 3600

#: The torn-`auth.json` remedy, shared by `accounts.codex_identity` and the
#: torn-only blocked replay so the two cannot drift apart.
CODEX_AUTH_TORN_REMEDIATION = (
    "Check the Codex auth.json (re-run `codex login` if it is truncated), "
    "then `cctally cache-sync --source codex`")


def _codex_replay_positive_count(value: object) -> int | None:
    """`value` when it is a positive int (never a bool), else None.

    The blocked record is passed through the gather unvalidated, so an old or
    damaged record can carry a missing, `None`, string or negative counter;
    none of those is evidence of its cause.
    """
    if type(value) is int and value > 0:
        return value
    return None


def _codex_replay_blocked_remediation(blocked: dict) -> str:
    """The blocked replay's remedy, chosen by the cause its record carries.

    `files_failed` counts rollouts that could not be read or stored;
    `files_deferred_torn` counts rollouts deferred on a torn `auth.json`. Each
    counter is classified on its own, so valid evidence in one is used even
    when the other is missing or malformed (#1058).
    """
    failed = _codex_replay_positive_count(blocked.get("files_failed"))
    torn = _codex_replay_positive_count(blocked.get("files_deferred_torn"))
    if failed is not None and torn is not None:
        return (f"{failed} Codex rollout file(s) could not be read or stored "
                f"and {torn} were deferred on a torn Codex auth.json — run "
                "`cctally cache-sync --source codex`, resolve any errors it "
                "reports and check the Codex auth.json (re-run `codex login` "
                "if it is truncated), then run it again")
    if failed is not None:
        return (f"{failed} Codex rollout file(s) could not be read or stored "
                "— run `cctally cache-sync --source codex`, resolve any "
                "errors it reports, then run it again")
    if torn is not None:
        return CODEX_AUTH_TORN_REMEDIATION
    return ("Run `cctally cache-sync --source codex` and resolve what it "
            "reports — a Codex rollout that could not be read or stored, or a "
            "torn Codex auth.json (re-run `codex login` if it is truncated) — "
            "then run it again")


def _check_data_codex_replay(s: DoctorState) -> CheckResult:
    """WARN while a byte-zero Codex replay is STALLED rather than merely pending.

    `sync_codex_conversations` defers on the cache-side replay marker, so as long
    as that marker stands no Codex transcript is ingested at all. The deferral is
    protective — running ahead of the replayed thread rows stamps a materialized
    `"(unassigned)"` project the read path then prefers permanently — so the fix
    is never to drop it. But a whole-tree sync that runs and still cannot consume
    the marker (a persistently torn `auth.json`, a repeated per-file DB error)
    holds that deferral open indefinitely, and the stall does not itself change
    `cache-sync`'s exit status (#1058). This leg is the only standing signal
    that Codex transcript ingest has stopped.

    A marker that is merely pending is NOT reported: it is the ordinary state
    between the migration and the next sync, and it clears on its own. The WARN
    needs the durable `blocked` record, which only a completed-but-unsuccessful
    whole-tree walk writes.

    The `deferred` record is the second stall shape (public #5). A BUDGETED tick
    cannot perform the replay at all, so the Codex hook declines it — and on a
    hook-only install no unbudgeted caller exists, which froze every Codex sync
    while `files_failed` and `files_deferred_torn` both stayed zero and no
    `blocked` record was ever written. The hook now hands the drain to a
    detached worker, so a RECENT deferral is the ordinary self-healing state and
    stays `ok`; one that has stood for over an hour means the hand-off is not
    landing and is the only signal that the install is frozen.
    """
    if (not s.codex_replay_pending and not s.codex_replay_blocked
            and not s.codex_replay_deferred):
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "data.codex_replay", "Codex transcript replay", refused)
    blocked = s.codex_replay_blocked or {}
    deferred = s.codex_replay_deferred or {}
    at = blocked.get("at")
    deferred_since = deferred.get("since")
    details = {
        "pending": bool(s.codex_replay_pending),
        "blocked_at": at,
        "files_failed": blocked.get("files_failed"),
        "files_deferred_torn": blocked.get("files_deferred_torn"),
        "deferred_since": deferred_since,
        "deferred_at": deferred.get("at"),
    }
    if s.codex_replay_pending and isinstance(at, str) and at:
        return CheckResult(
            id="data.codex_replay", title="Codex transcript replay",
            severity="warn",
            summary=(f"stalled since {at} — Codex transcript ingest is "
                     "deferred until it completes"),
            remediation=_codex_replay_blocked_remediation(blocked),
            details=details,
        )
    if s.codex_replay_pending and isinstance(deferred_since, str) and deferred_since:
        age_s = _age_seconds(deferred_since, s.now_utc)
        if age_s is not None and age_s > CODEX_REPLAY_DEFERRED_WARN_SECONDS:
            return CheckResult(
                id="data.codex_replay", title="Codex transcript replay",
                severity="warn",
                summary=(f"the Codex hook has deferred it since "
                         f"{deferred_since} — a budgeted tick cannot run the "
                         "replay, and all Codex ingest is frozen until an "
                         "unbudgeted sync does"),
                remediation="Run `cctally cache-sync --source codex`",
                details=details,
            )
        return CheckResult(
            id="data.codex_replay", title="Codex transcript replay",
            severity="ok",
            summary=(f"pending; the Codex hook deferred it at "
                     f"{deferred.get('at') or deferred_since} and handed the "
                     "drain to a background worker"),
            remediation=None, details=details,
        )
    return CheckResult(
        id="data.codex_replay", title="Codex transcript replay",
        severity="ok",
        # NOT "clears on the next Codex sync": a budgeted tick — the Codex
        # hook — declines the replay rather than running it, so on a hook-only
        # install the next sync is precisely what does not clear it.
        summary="pending (clears on the next unbudgeted Codex sync)"
                if s.codex_replay_pending else "none pending",
        remediation=None, details=details,
    )


def _check_data_codex_compressed_rollouts(s: DoctorState) -> CheckResult:
    """#968 5.6 with operator clarifications D2, D3 and D6.

    `warn` when any of three conditions holds: compressed rollouts exist and
    no decoder is available; a verification ended `unverified` (D3, at once,
    never debt); verification, reading or deletion work has been pending for
    more than 24 hours (D2, D6). The summary states each true condition's
    sentence once, joined by a single space, in that order. Otherwise pending
    work is `ok` "continuing", and the all-clear sentence is used only when
    no compressed rollout is unread, pending or unverified. Never FAIL: a
    missing optional decoder is an environment limitation.
    """
    refused = (s.codex_container_status or {}).get("refused_store")
    if refused:
        # #787 / #861 AD25, O12: the census's cache.db read was refused, so
        # nothing it would count was read.
        return _refused_dependency_result(
            "data.codex_compressed_rollouts", "Compressed Codex rollouts",
            refused)
    if s.codex_compressed_census is None:
        # #1053 §6.9: proven cache maintenance left the census unread.
        maintenance = _cache_maintenance(s)
        if maintenance is not None:
            return _refused_dependency_result(
                "data.codex_compressed_rollouts",
                "Compressed Codex rollouts", maintenance)
        return CheckResult(
            id="data.codex_compressed_rollouts", title="Compressed Codex rollouts",
            severity="warn", summary="unavailable (compressed Codex rollout census)",
            remediation=None, details={"available": False})
    census = s.codex_compressed_census
    compressed = int(census.get("compressedOnly", 0) or 0)
    never = int(census.get("neverIngested", 0) or 0)
    incomplete = int(census.get("retainedIncomplete", 0) or 0)
    unverified = int(census.get("unverified", 0) or 0)
    debt = s.codex_maintenance_debt or {}
    maintenance_partial = (s.codex_maintenance_debt is None
                           or debt.get("coverage") == "partial")
    verifications = int(debt.get("verifications", 0) or 0)
    deletions = int(debt.get("deletions", 0) or 0)
    no_decoder = s.codex_decoder_capability == "unavailable"
    # D6: with a decoder, an unread or partly read compressed rollout is
    # pending reading work; without one it is the no-decoder condition.
    reads = 0 if no_decoder else never + incomplete
    details = {
        "compressedOnly": compressed,
        "retainedComplete": int(census.get("retainedComplete", 0) or 0),
        "retainedIncomplete": incomplete,
        "neverIngested": never,
        "unverified": unverified,
        "verificationDebt": verifications,
        "readDebt": reads,
        "pruneDebt": deletions,
    }
    if maintenance_partial:
        details["maintenanceCoverage"] = "partial"
        if s.codex_maintenance_debt is None:
            details["verificationDebt"] = None
            details["pruneDebt"] = None
    status = s.codex_container_status or {}
    if status.get("census") == "partial":
        details["census"] = "partial"
        details["observedAt"] = status.get("observedAt")
    if compressed:
        details["decoderAvailable"] = not no_decoder
    pending = bool(verifications or reads or deletions)
    sentences = []
    if compressed and no_decoder:
        sentences.append(
            f"{compressed} compressed Codex rollouts can't be read on this "
            f"Python ({never} never ingested). Cached history was kept. "
            "Install `backports.zstd` or use Python 3.14+.")
    if unverified:
        sentences.append(
            f"{unverified} compressed Codex rollouts kept their cached history "
            "but couldn't be verified against it.")
    if pending and debt.get("olderThan24h"):
        sentences.append(
            "Codex history maintenance has been pending for more than 24 hours "
            f"({verifications} verifications, {reads} reads, {deletions} "
            "deletions).")
    if sentences:
        severity, summary = "warn", " ".join(sentences)
    elif pending:
        severity = "ok"
        summary = "Codex history maintenance is continuing in the background."
    elif maintenance_partial and debt.get("refused_store"):
        # AD25, O12: the transcript store's debt was refused, not contended.
        return _refused_dependency_result(
            "data.codex_compressed_rollouts", "Compressed Codex rollouts",
            debt["refused_store"])
    elif maintenance_partial:
        severity = "warn"
        summary = "unavailable (compressed Codex rollout census)"
    else:
        severity = "ok"
        summary = "All compressed Codex rollouts are readable and verified."
    return CheckResult(
        id="data.codex_compressed_rollouts",
        title="Compressed Codex rollouts",
        severity=severity,
        summary=summary,
        remediation=None,
        details=details,
    )


def _check_data_codex_prune_safety(s: DoctorState) -> CheckResult:
    """Surface a fail-closed orphan-prune decision instead of silent loss."""
    records = [
        record for record in (s.codex_prune_refusals or [])
        if isinstance(record, dict)
    ]
    if not records:
        refused = _refused_dependency(s, "cache.db", "conversations.db")
        if refused is not None:
            return _refused_dependency_result(
                "data.codex_prune_safety", "Codex orphan pruning", refused)
        return CheckResult(
            id="data.codex_prune_safety",
            title="Codex orphan pruning",
            severity="ok",
            summary="no refused prune",
            remediation=None,
            details={"refusalCount": 0, "stores": []},
        )
    stores = sorted({
        str(record.get("store"))
        for record in records
        if record.get("store") in {"cache", "conversations"}
    })
    preserved_files = max(
        (int(record.get("preservedFileCount") or 0) for record in records),
        default=0,
    )
    since_values = sorted({
        str(record["since"])
        for record in records
        if isinstance(record.get("since"), str) and record["since"]
    })
    reasons = sorted({
        str(reason)
        for record in records
        for reason in (
            record.get("reasons") if isinstance(record.get("reasons"), list) else []
        )
        if isinstance(reason, str)
    })
    return CheckResult(
        id="data.codex_prune_safety",
        title="Codex orphan pruning",
        severity="warn",
        summary=(
            f"refused unsafe prune; preserved {preserved_files} tracked file(s)"
        ),
        remediation=(
            "Check that every $CODEX_HOME root is mounted and contains Codex "
            "rollout JSONL, then run `cctally cache-sync --source codex`"
        ),
        details={
            "refusalCount": len(records),
            "stores": stores,
            "since": since_values[0] if since_values else None,
            "reasons": reasons,
            "preservedFileCount": preserved_files,
        },
    )


def _check_data_codex_quota_verification(s: DoctorState) -> CheckResult:
    """WARN when the detached Codex quota verification is not landing.

    Public #5 moved every whole-history projection pass off the blocking hook
    path, so on a hook-only install ALL of it now depends on the
    `_codex-quota-verify` worker. Two of its routes make that dependency sharp
    rather than cosmetic: the catch-all (a rebuilt stats index, an
    interpretation bump, a reset ledger, a ledgerless cache) performs no
    projection work at all, which leaves the projection transiently MISSING —
    no blocks, no milestones, no alerts — until the worker converges it.
    Nothing else observes that. `data.codex_quota` is a different question
    entirely: it reports the freshness of the local rollout OBSERVATIONS, which
    stay perfectly fresh while the projection derived from them is absent.

    The worker's own streams are `/dev/null` and its exit code is observed by
    nobody, so it writes its outcome to `hook-tick.log` for exactly this leg to
    read. The predicate is "failures with no success in 24h": one failed
    hand-off is ordinary (a contended spawn, a transient lock) and self-heals on
    the next throttle window, while a worker that has not landed once in a day
    is the persistent condition — and because the deadline only moves when a
    pass COMMITS, such a worker re-spawns forever with nothing to show for it.

    Silence is OK, not a failure: an install with no Codex hooks never hands off
    at all, and every non-hook caller runs the pass inline.
    """
    activity = s.codex_quota_verify_activity or {}
    successes = int(activity.get("success_count_24h") or 0)
    errors = int(activity.get("error_count_24h") or 0)
    spawn_failures = int(activity.get("spawn_failure_count_24h") or 0)
    last_success = activity.get("last_success_at")
    details = {
        "success_count_24h": successes,
        "error_count_24h": errors,
        "spawn_failure_count_24h": spawn_failures,
        "last_success_at": (
            _iso_z(last_success) if isinstance(last_success, dt.datetime)
            else (last_success if isinstance(last_success, str) else None)
        ),
    }
    failures = errors + spawn_failures
    if failures and not successes:
        return CheckResult(
            id="data.codex_quota_verification",
            title="Codex quota verification",
            severity="warn",
            summary=(
                f"{failures} failed hand-off(s) and no completed pass in 24h — "
                "the Codex quota projection is not being verified"),
            remediation=(
                "Run `cctally cache-sync --source codex` (every non-hook caller "
                "runs the pass inline), then check hook-tick.log for "
                "`op=quota-verify`"),
            details=details,
        )
    return CheckResult(
        id="data.codex_quota_verification",
        title="Codex quota verification",
        severity="ok",
        summary=(
            f"{successes} completed, {failures} failed in 24h"
            if successes or failures else "no hand-off in the last 24h"),
        remediation=None,
        details=details,
    )


def _open_error_details(status: dict) -> dict:
    """The file check's details for an open error; a query-layer refusal's
    reason and detail ride along as the additive ``refusal`` key (#787 /
    #861 Q-W1: the specific reason reaches only `--json`)."""
    details = {"exception": status["_open_error"], "path": status["path"]}
    if status.get("_open_refusal"):
        details["refusal"] = dict(status["_open_refusal"])
    return details


def _store_refused(status: Optional[dict]) -> bool:
    """#787 / #861 AD20/AD22: the gather's diagnostic open of this store was
    refused as unavailable (``_open_refused``), so a check that could not
    read it reports that as a WARN with its existing text, never a FAIL."""
    return bool(status and status.get("_open_refused"))


# ── #1220: stranded stats.db recovery evidence (spec §6.6) ───────────────

#: The one definition of what clears a stranded stats.db control file. The
#: command errors (`_cctally_db.stats_control_message`) print these too.
STATS_UNBLOCK_COMMAND = "cctally db unblock --db stats"
STATS_UNBLOCK_ADVICE = (
    f"Run `{STATS_UNBLOCK_COMMAND}`. It moves the leftover file aside "
    "without deleting anything, leaves a stats.db that has data as it is, "
    "and rebuilds a missing one from the journal.")


def stats_control_unreadable_advice(file_name: str) -> str:
    """What to do about a control file that could not be read."""
    return (f"Check the permissions of {file_name} in the cctally data "
            "folder, then re-run Doctor.")


#: §6.5: the evidence that blocks stats.db until the user acts, by kind, as
#: the additive details a check reports beside it. The kinds travel like
#: #1053's maintenance kinds, ``("maintenance", kind)``, and take the same
#: places; no detail calls them maintenance.
_STATS_BLOCKED_KINDS = {
    "stranded_marker": {
        "stranded": True, "stranded_evidence": "repair_marker",
        "recovery_command": STATS_UNBLOCK_COMMAND},
    "stranded_pending_invalid": {
        "stranded": True, "stranded_evidence": "pending_quarantine",
        "recovery_command": STATS_UNBLOCK_COMMAND,
        "pending_reason": "invalid"},
    "stranded_pending_unresumable": {
        "stranded": True, "stranded_evidence": "pending_quarantine",
        "recovery_command": STATS_UNBLOCK_COMMAND,
        "pending_reason": "unresumable"},
    "unverifiable_marker": {"unverifiable_evidence": "repair_marker"},
    "unverifiable_pending": {"unverifiable_evidence": "pending_quarantine"},
}
_STRANDED_RECOVERY_ROWS = (
    ("blocked by an interrupted stats.db recovery that cannot resume",
     STATS_UNBLOCK_ADVICE),
    ("unavailable (blocked by an interrupted stats.db recovery)",
     STATS_UNBLOCK_ADVICE))


def _unverifiable_rows(file_name: str) -> tuple:
    advice = stats_control_unreadable_advice(file_name)
    return (("a stats.db recovery file could not be read", advice),
            ("unavailable (a stats.db recovery file could not be read)",
             advice))


#: §6.6: the file check's row and a dependent check's row, by kind. A
#: dependent check points at the file check instead when that check shows
#: the same block (`_stats_dependent_row`).
_STATS_BLOCKED_ROWS = {
    "stranded_marker": (
        ("blocked by an interrupted stats.db repair", STATS_UNBLOCK_ADVICE),
        ("unavailable (blocked by an interrupted stats.db repair)",
         STATS_UNBLOCK_ADVICE)),
    "stranded_pending_invalid": _STRANDED_RECOVERY_ROWS,
    "stranded_pending_unresumable": _STRANDED_RECOVERY_ROWS,
    "unverifiable_marker": _unverifiable_rows("stats.db.repairing"),
    "unverifiable_pending": _unverifiable_rows(
        "stats.db.quarantine-pending.json"),
}


# ── #1053: confirmed stats.db maintenance (spec §6.4–§6.6) ───────────────

_STATS_MAINTENANCE_WAIT = "Wait for maintenance to finish, then re-run Doctor."
_STATS_PENDING_REMEDIATION = (
    "Start or restart `cctally dashboard` to retry it, then re-run Doctor.")
_STATS_REBUILD_WAIT = (
    "Wait for the active rebuild to finish, then re-run Doctor.")
#: §6.5: `db.stats.file` under confirmed maintenance, by kind. A live
#: interrupted rebuild keeps its own, earlier branch.
_STATS_MAINTENANCE_FILE_ROWS = {
    "lock": ("stats.db maintenance is in progress", _STATS_MAINTENANCE_WAIT),
    "live_repair": ("stats.db maintenance is in progress",
                    _STATS_MAINTENANCE_WAIT),
    "pending_quarantine": ("an interrupted stats.db recovery is pending",
                           _STATS_PENDING_REMEDIATION),
    "transient": ("the stats.db maintenance state changed while Doctor was "
                  "reading it", "Re-run Doctor."),
    **{kind: row[0] for kind, row in _STATS_BLOCKED_ROWS.items()},
}
#: §6.9: `db.cache.file` under proven cache maintenance-lock contention.
_CACHE_MAINTENANCE_FILE_ROWS = {
    "lock": ("cache.db maintenance is in progress", _STATS_MAINTENANCE_WAIT),
}
#: §6.9: a check whose cache.db read that contention skipped. Like the stats
#: rows below, each is self-contained and claims nothing it did not read.
_CACHE_MAINTENANCE_DEPENDENT_ROWS = {
    "lock": ("unavailable (cache.db maintenance in progress)",
             _STATS_MAINTENANCE_WAIT),
}
#: §6.5: a check whose own stats read met confirmed maintenance. Each row is
#: self-contained: `db.stats.file` can be OK (a later read was refused) and
#: `--quiet` hides it.
_STATS_MAINTENANCE_DEPENDENT_ROWS = {
    "lock": ("unavailable (stats.db maintenance in progress)",
             _STATS_MAINTENANCE_WAIT),
    "live_repair": ("unavailable (stats.db maintenance in progress)",
                    _STATS_MAINTENANCE_WAIT),
    "live_rebuild": ("unavailable (stats.db rebuild in progress)",
                     _STATS_REBUILD_WAIT),
    "pending_quarantine": ("unavailable (stats.db recovery is pending)",
                           _STATS_PENDING_REMEDIATION),
    "transient": ("unavailable (stats.db maintenance state changed while "
                  "Doctor read it)", "Re-run Doctor."),
    **{kind: row[1] for kind, row in _STATS_BLOCKED_ROWS.items()},
}


class _StoreMaintenance(str):
    """`_refused_dependency`'s answer for a read that met confirmed
    maintenance: the store label, carrying the kind and the row a dependent
    check shows (#1053 §6.5 for stats.db, §6.9 for cache.db)."""

    kind: str
    row: tuple

    def __new__(cls, kind: str, store: str, row: tuple) -> "_StoreMaintenance":
        label = super().__new__(cls, store)
        label.kind = kind
        label.row = row
        return label


def _cache_maintenance(s: DoctorState) -> Optional[_StoreMaintenance]:
    """#1053 §6.9: the cache.db label when the gather proved cache
    maintenance-lock contention (``_maintenance_kind``, recorded only then,
    never beside a repair marker, a pending quarantine, a missing or
    unopenable lock file or a signal-only expiry), else None."""
    status = getattr(s, "cache_db_status", None)
    kind = status.get("_maintenance_kind") if isinstance(status, dict) else None
    if kind in _CACHE_MAINTENANCE_DEPENDENT_ROWS:
        return _StoreMaintenance(kind, "cache.db",
                                 _CACHE_MAINTENANCE_DEPENDENT_ROWS[kind])
    return None


def _stats_reads(s: DoctorState) -> dict:
    """The gather's per-read stats outcomes (`stats_db_status["_reads"]`,
    #1053 §6.3); empty for a hand-built state that recorded none."""
    status = getattr(s, "stats_db_status", None)
    if not isinstance(status, dict):
        return {}
    reads = status.get("_reads")
    return reads if isinstance(reads, dict) else {}


def _maintenance_kind(outcome) -> Optional[str]:
    """The kind of a ``("maintenance", kind)`` outcome, else None."""
    if (isinstance(outcome, tuple) and len(outcome) == 2
            and outcome[0] == "maintenance"
            and outcome[1] in _STATS_MAINTENANCE_DEPENDENT_ROWS):
        return outcome[1]
    return None


def _maintenance_details(kind: str) -> dict:
    """What a check's details say about ``kind``: its maintenance kind, or
    the evidence that blocks stats.db (#1220 §6.5)."""
    return dict(_STATS_BLOCKED_KINDS.get(kind) or {"maintenance_kind": kind})


def _stats_dependent_row(s: DoctorState, kind: str) -> tuple:
    """The ``(summary, remediation)`` of a check whose own stats read met
    ``kind``. #1220 §6.6: beside a file check that shows the same block, the
    remedy is stated once, there; a check that alone met it states it."""
    summary, remediation = _STATS_MAINTENANCE_DEPENDENT_ROWS[kind]
    if (kind in _STATS_BLOCKED_KINDS
            and _maintenance_kind(_stats_reads(s).get("file_status")) == kind):
        remediation = "See the stats.db check."
    return summary, remediation


def _stats_maintenance(s: DoctorState, kind: str) -> _StoreMaintenance:
    """The stats.db label for a read that met ``kind``."""
    return _StoreMaintenance(kind, "stats.db", _stats_dependent_row(s, kind))


def _stats_read_resolution(s: DoctorState, op: str) -> tuple:
    """Which observation owns the result of a check whose stats data the
    read ``op`` supplies (#1053 spec §6.4): ``("maintenance", kind)``,
    ``("refused", None)`` (today's AD25 row) or ``("today", None)`` (the
    check evaluates as it does today).

    **A read's own observation owns the checks it supplies; the file-status
    read owns only its own checks and is a fallback for a read that recorded
    nothing — except that an ordinary file-status refusal keeps today's
    store-wide AD25 result for every check whose own read was not refused by
    confirmed maintenance (rule 2).** For a check that calls
    `_refused_dependency` today, with supplying read `op`, the first matching
    rule decides:

    1. Own outcome `("maintenance", k)` → the maintenance result for `k`.
    2. File-status outcome `"refused"` → today's AD25 result (`unavailable
       (stats.db could not be read)`), unchanged: ordinary refusal semantics
       stay store-wide.
    3. Own outcome `"ok"` → today's evaluation of the data it read;
       maintenance seen by any other read never overrides it.
    4. Own outcome `"refused"` → today's AD25 result.
    5. Own outcome `"error"`, `"absent"` or `"absent_unreadable"` → today's
       result: a genuine failure keeps its FAIL, an absent file today's
       absent handling.
    6. Nothing recorded (the read was never attempted, e.g. a gate skipped it)
       → file-status outcome `("maintenance", k)` → the maintenance result;
       otherwise today's result.

    **Evidence that blocks stats.db (#1220 §6.5)** is a kind of its own
    (`_STATS_BLOCKED_KINDS`): a leftover that no process owns, or a control
    file that could not be read. It resolves and is placed exactly like a
    maintenance kind; only its rows, its severity on `db.stats.file` (FAIL,
    before a non-live interrupted rebuild, for an absent file too) and its
    details differ, and freshness keeps the reason `stats_unreadable`.

    **Placement.** A rule-1 or rule-6 maintenance result, and a rule-2 or
    rule-4 refusal, is applied where the check calls `_refused_dependency`
    today, with that call's existing precedence against independently
    established findings (the deep journal scan and the durable sidecar
    precede it in `journal.protocol` and `journal.legacy_writer`,
    `bin/_lib_doctor.py:4443–4479,4764–4808`). Three exceptions keep an
    independent finding visible under a stats maintenance result:

    - `db.migrations.applied`, `db.migrations.pending`, `db.version_ahead`:
      the cache.db half is evaluated first — an ordinary cache refusal keeps
      today's result; a failed, skipped or pending cache migration and a cache
      version ahead keep their existing result; only then the stats
      maintenance result. The synthetic pending rows `_db_status_absent`
      manufactures for a maintenance-absent stats.db are never reported as
      pending, in summaries or details. Wherever one of these checks keeps a
      cache result beside stats maintenance (for example a cache version
      ahead), the stats half of its details is `{"unavailable": "maintenance",
      "maintenance_kind": k}`, never the manufactured or refused status's
      `user_version: 0` or empty migration list presented as measured.
    - `accounts.claude_cost_attribution`: stats is consulted only when a
      real-account fallback exists (unchanged); a stalled export (cache
      evidence) outranks stats maintenance and keeps its WARN and remediation,
      without the decoration-dependent fallback sentence.
    - `data.antigravity_quota`: the applicability gate is unchanged (`not
      applicable (status line not installed)` first). Under a maintenance
      result, independently measured spool backlog, stalled-recording and
      rejection findings are appended to the maintenance summary (`; `-joined,
      the maintenance remediation kept), and no quota-derived claim (no
      reading since setup, waiting for the first reading, stale or unusable
      readings) is made. An ordinary refusal keeps today's placement.

    **Special evaluators** use their own read's outcome directly (rule 2 does
    not apply to them):

    | Outcome of the check's own read | `db.stats.file` (`file_status`) | `data.latest_snapshot_age` (`freshness`; fresh positive evidence decides first, C6) | `db.integrity` (`integrity`) |
    |---|---|---|---|
    | `("maintenance", k)` | the §6.5 row for `k` (`live_rebuild` keeps today's branch) | reason `stats_maintenance`, §6.5 wording for `k` | the stats part of the unavailable row, §6.5 dependent wording for `k` |
    | `"refused"` | today's `_open_refused` row | today's `stats_unreadable` | today's unavailable row |
    | `"error"` | today's `_open_error` FAIL | today's `stats_unreadable` | today's FAIL |
    | `"absent_unreadable"` | today's non-live interrupted-rebuild or absent WARN (never a manufactured open failure) | today's `stats_unreadable` | today's (the missing file is skipped) |
    | `"absent"` | today's absent row | today's absent handling | today's |
    | `"ok"` | today's | today's | today's |
    | nothing recorded | — | file-status maintenance → `stats_maintenance`; otherwise today's | fast gather: today's `not checked (fast gather …)`; otherwise file-status maintenance → unavailable row, else today's |

    `data.forked_buckets` keeps counts-first; with counts missing it applies
    the generic rules (today's FAIL only when they yield today's result).
    `data.post_credit_milestones` applies them before its `no data` result.
    """
    reads = _stats_reads(s)
    own = reads.get(op)
    kind = _maintenance_kind(own)
    if kind is not None:
        return ("maintenance", kind)                              # rule 1
    if _store_refused(getattr(s, "stats_db_status", None)):
        return ("refused", None)                                  # rule 2
    if own == "refused":
        return ("refused", None)                                  # rule 4
    if own is not None:
        return ("today", None)                                    # rules 3, 5
    kind = _maintenance_kind(reads.get("file_status"))
    if kind is not None:
        return ("maintenance", kind)                              # rule 6
    return ("today", None)


def _stats_file_maintenance_kind(s: DoctorState) -> Optional[str]:
    """The kind when the file-status read (the migration checks' own read)
    met confirmed maintenance, else None."""
    verdict, kind = _stats_read_resolution(s, "file_status")
    return kind if verdict == "maintenance" else None


def _stats_unavailable_half(kind: str) -> dict:
    """§6.4: the stats half of a migration check's details beside stats
    maintenance — never an unread `user_version` presented as measured."""
    return {"unavailable": ("blocked" if kind in _STATS_BLOCKED_KINDS
                            else "maintenance"), **_maintenance_details(kind)}


def _refused_dependency(s: DoctorState, *stores: str,
                        stats_read: Optional[str] = None) -> Optional[str]:
    """#787 / #861 AD25: the first of ``stores`` (``stats.db``, ``cache.db``,
    ``conversations.db``) whose diagnostic open was refused, or None. A
    hand-built state that omits a store's status (a kernel test's minimal
    namespace) refused nothing.

    #1053: ``stats_read`` names the stats read that supplies the check
    (spec §6.3); stats.db then resolves by `_stats_read_resolution`, and a
    confirmed maintenance answer is a `_StoreMaintenance` label carrying
    its kind. Without it, stats.db keeps the file-status refusal alone.
    §6.9: cache.db under proven maintenance-lock contention answers a
    cache.db `_StoreMaintenance` label the same way."""
    for label in stores:
        if label == "stats.db" and stats_read is not None:
            verdict, kind = _stats_read_resolution(s, stats_read)
            if verdict == "maintenance":
                return _stats_maintenance(s, kind)
            if verdict == "refused":
                return label
            continue
        if label == "stats.db" and _store_refused(
                getattr(s, "stats_db_status", None)):
            return label
        if label == "cache.db":
            maintenance = _cache_maintenance(s)
            if maintenance is not None:
                return maintenance
            if _store_refused(getattr(s, "cache_db_status", None)):
                return label
        if label == "conversations.db" and getattr(
                s, "conversations_db_refused", False):
            return label
    return None


def _refused_dependency_result(check_id: str, title: str,
                               store: str) -> CheckResult:
    """AD25: a check whose store was refused shows the existing unreadable
    sentence as a warning, never a count or a lifecycle claim about data it
    never read. #1053 §6.5 / §6.9: a read that met confirmed maintenance
    shows its store's and kind's self-contained row instead."""
    kind = getattr(store, "kind", None)
    if kind is not None:
        summary, remediation = store.row
        return CheckResult(
            id=check_id, title=title, severity="warn", summary=summary,
            remediation=remediation,
            details={"refused_store": str(store),
                     **_maintenance_details(kind)},
        )
    return CheckResult(
        id=check_id, title=title, severity="warn",
        summary=f"unavailable ({store} could not be read)",
        remediation=None, details={"refused_store": store},
    )


def _check_data_codex_project_metadata(s: DoctorState) -> CheckResult:
    """Report the identity-safe all-history Codex metadata partition."""
    # #1053 §6.9: under proven cache maintenance the partition was not read,
    # so its empty health is no evidence of a qualified store.
    maintenance = _cache_maintenance(s)
    if maintenance is not None:
        return _refused_dependency_result(
            "data.codex_project_metadata", "Codex project metadata",
            maintenance)
    if s.codex_project_metadata_error is not None:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "data.codex_project_metadata", "Codex project metadata",
                refused)
        return CheckResult(
            id="data.codex_project_metadata", title="Codex project metadata",
            severity=("warn" if _store_refused(s.cache_db_status)
                      else "fail"),
            summary="metadata health could not be read",
            remediation="Run `cctally doctor --verbose` after checking cache.db.",
            details={"error": s.codex_project_metadata_error},
        )

    health = s.codex_project_metadata_health or {}
    total_rows = int(health.get("total_rows", 0))
    qualified_rows = int(health.get("qualified_rows", 0))
    missing_key_rows = int(health.get("missing_conversation_key_rows", 0))
    missing_join_rows = int(health.get("missing_thread_join_rows", 0))
    # #845 §4.3: a third reason, counted all-history like the other two. The
    # key is additive, so an older consumer reading this JSON keeps working.
    undecodable_rows = int(health.get("undecodable_metadata_rows", 0))
    malformed_accounting_rows = int(
        health.get("malformed_accounting_rows", 0))
    incomplete_rows = (
        missing_key_rows + missing_join_rows + undecodable_rows
        + malformed_accounting_rows)
    details = {
        "total_rows": total_rows,
        "qualified_rows": qualified_rows,
        "missing_conversation_key_rows": missing_key_rows,
        "missing_thread_join_rows": missing_join_rows,
        "undecodable_metadata_rows": undecodable_rows,
        "incomplete_rows": incomplete_rows,
    }
    if malformed_accounting_rows:
        details["malformed_accounting_rows"] = malformed_accounting_rows
    if incomplete_rows:
        return CheckResult(
            id="data.codex_project_metadata", title="Codex project metadata",
            severity="warn",
            summary=(
                f"{incomplete_rows} accounting row(s) need repair"
                if malformed_accounting_rows else
                f"{incomplete_rows} accounting row(s) need metadata repair"
            ),
            remediation="Run `cctally cache-sync --source codex --rebuild`.",
            details=details,
        )
    return CheckResult(
        id="data.codex_project_metadata", title="Codex project metadata",
        severity="ok", summary="qualified", remediation=None, details=details,
    )


def _with_quota_conflicts(s: DoctorState, result: CheckResult) -> CheckResult:
    """#973 spec 5.9: one summary clause and `conflicting_reading_count`,
    only when disputes stand, so a store without them is byte-identical."""
    conflicts = int(s.codex_quota_conflict_count or 0)
    if conflicts <= 0:
        return result
    return dataclasses.replace(
        result,
        summary=(f"{result.summary}; {conflicts} conflicting "
                 f"reading{'s' if conflicts != 1 else ''} kept uncounted"),
        details={**result.details, "conflicting_reading_count": conflicts})


def _with_unqualified_rollouts(s: DoctorState,
                               result: CheckResult) -> CheckResult:
    """#973 F2: one summary clause and `unqualified_rollout_count`, only when
    a requalification debt is parked on a generation that cannot be read
    whole, so a store without one is byte-identical. Severity unchanged:
    the journal's history of those rollouts is kept as it is."""
    unqualified = int(getattr(s, "codex_quota_unqualified_rollout_count", 0)
                      or 0)
    if unqualified <= 0:
        return result
    return dataclasses.replace(
        result,
        summary=(f"{result.summary}; {unqualified} "
                 f"rollout{'s' if unqualified != 1 else ''} "
                 "with unreadable quota lines"),
        details={**result.details, "unqualified_rollout_count": unqualified})


def _with_parked_recovery(s: DoctorState,
                          result: CheckResult) -> CheckResult:
    """#973 A2-3: one summary clause and `recovery_parked` (the reason),
    only when the quota history recovery stopped retrying on its own, so a
    store without one is byte-identical. Quota history stays withheld until
    it completes, so an `ok` result becomes `warn`, with the explicit retry
    as its remediation."""
    parked = getattr(s, "codex_quota_recovery_parked", None)
    if not parked:
        return result
    return dataclasses.replace(
        result,
        severity="warn" if result.severity == "ok" else result.severity,
        summary=(f"{result.summary}; quota history recovery paused after "
                 "repeated failures"),
        remediation=(result.remediation
                     or _PARKED_RECOVERY_REMEDIATIONS.get(str(parked))
                     or "Run `cctally cache-sync --source codex` to retry "
                        "the quota history recovery."),
        details={**result.details, "recovery_parked": str(parked)})


#: #973 FR1 (F8): a parked reason a retry cannot clear. The
#: `inconsistentOccurrenceId` marker is removed only with the store it
#: describes, so only the rebuild resumes the recovery.
_PARKED_RECOVERY_REMEDIATIONS = {
    "inconsistentOccurrenceId": (
        "Run `cctally cache-sync --source codex --rebuild` to rebuild the "
        "Codex quota history from the journal."),
}


def _with_yielding_drain(s: DoctorState,
                         result: CheckResult) -> CheckResult:
    """#973 FR1 (I12 g): one summary clause and `drain_yielding`, only when
    the quota drain has yielded to WAL backpressure on consecutive runs (a
    reader holding an old snapshot keeps `cache.db-wal` from being reset),
    so a store without it is byte-identical. Quota history stays behind
    until the reader closes, so an `ok` result becomes `warn`."""
    yielding = getattr(s, "codex_quota_drain_yielding", None)
    if not yielding:
        return result
    return dataclasses.replace(
        result,
        severity="warn" if result.severity == "ok" else result.severity,
        summary=(f"{result.summary}; quota drain paused behind a reader "
                 "holding cache.db open"),
        # The reader-closing action comes first: nothing else the check
        # suggests can move the quota history until the reader closes.
        remediation=" ".join(filter(None, (
            "Close the program holding cache.db open (a long-running "
            "`cctally dashboard`, `cctally tui` or another reader), then "
            "run `cctally db checkpoint --db cache`.",
            result.remediation))),
        details={**result.details, "drain_yielding": {
            "yields": int(yielding.get("yields", 0) or 0),
            "since": yielding.get("since"),
            "wal_bytes": int(yielding.get("walBytes", 0) or 0)}})


def _check_data_codex_quota(s: DoctorState) -> CheckResult:
    """Report local physical Codex quota evidence without fabricating a window."""
    return _with_yielding_drain(s, _with_parked_recovery(
        s, _with_unqualified_rollouts(
            s, _with_quota_conflicts(s, _check_data_codex_quota_windows(s)))))


def _check_data_codex_quota_windows(s: DoctorState) -> CheckResult:
    raw_windows = s.codex_quota_windows or []
    if not raw_windows:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "data.codex_quota", "Codex quota", refused)
        has_unsafe_corpus = bool(s.codex_jsonl_present)
        return CheckResult(
            id="data.codex_quota", title="Codex quota",
            severity="warn" if has_unsafe_corpus else "ok",
            summary=("no safely interpreted windows" if has_unsafe_corpus
                     else "not applicable"),
            remediation=("Run `cctally cache-sync --source codex --rebuild`"
                         if has_unsafe_corpus else None),
            details={
                "window_count": 0,
                "latest_capture_at": None,
                "freshness_state": "unavailable",
                "age_seconds": None,
                "stale_after_seconds": None,
                "responsible_identity": None,
                "windows": [],
            },
        )

    def identity_key(row: dict) -> tuple[str, str, str, str, int]:
        identity = row.get("identity") or {}
        return (
            str(identity.get("source") or ""),
            str(identity.get("source_root_key") or ""),
            str(identity.get("logical_limit_key") or ""),
            str(identity.get("observed_slot") or ""),
            int(identity.get("window_minutes") or 0),
        )

    freshness_order = {"future": 0, "stale": 1, "unavailable": 2, "fresh": 3}
    windows: list[dict] = []
    for row in sorted(raw_windows, key=identity_key):
        captured_at = row.get("latest_capture_at")
        windows.append({
            "identity": row.get("identity"),
            "latest_capture_at": (_iso_z(captured_at)
                                  if isinstance(captured_at, dt.datetime)
                                  else captured_at),
            "freshness_state": row.get("freshness_state") or "unavailable",
            "age_seconds": row.get("age_seconds"),
            "stale_after_seconds": row.get("stale_after_seconds"),
        })
    worst_rank = min(freshness_order.get(row["freshness_state"], 2) for row in windows)
    responsible = next(
        row for row in windows
        if freshness_order.get(row["freshness_state"], 2) == worst_rank
    )
    captures = [
        row.get("latest_capture_at") for row in raw_windows
        if isinstance(row.get("latest_capture_at"), dt.datetime)
    ]
    latest_capture_at = _iso_z(max(captures)) if captures else None
    state = responsible["freshness_state"]
    return CheckResult(
        id="data.codex_quota", title="Codex quota",
        severity="ok" if state == "fresh" else "warn",
        summary=f"{len(windows)} window(s); {state}",
        remediation=(None if state == "fresh"
                     else "Run `cctally cache-sync --source codex` after Codex activity."),
        details={
            "window_count": len(windows),
            "latest_capture_at": latest_capture_at,
            "freshness_state": state,
            "age_seconds": responsible["age_seconds"],
            "stale_after_seconds": responsible["stale_after_seconds"],
            "responsible_identity": responsible["identity"],
            "windows": windows,
        },
    )


# #719 §2.1: the severity each classified Codex hook state carries. A hook
# proven dead (`installed_disabled`) or never approved (`installed_untrusted`)
# FAILs, because the month-long silence on the reported incident was a
# severity choice rather than a missing check.
CODEX_HOOK_STATE_SEVERITY = {
    "installed_enabled": "ok",
    "installed_unverified": "warn",
    "installed_disabled": "fail",
    "installed_untrusted": "fail",
    "installed_trust_unobservable": "warn",
    "absent": "warn",
    "malformed": "warn",
    "feature_disabled": "warn",
}
_CODEX_INSTALLED_STATES = frozenset({
    "installed_enabled", "installed_unverified", "installed_disabled",
    "installed_untrusted", "installed_trust_unobservable",
})
_SEVERITY_RANK = {"fail": 0, "warn": 1, "ok": 2}
CODEX_HOOK_LIVENESS_WINDOW_SECONDS = 7 * 24 * 3600


def _check_hooks_codex_installed(s: DoctorState) -> CheckResult:
    """Summarize every configured Codex root without masking a bad sibling."""
    rows = sorted(
        (row for row in (s.codex_hook_roots or []) if isinstance(row, dict)),
        key=lambda row: str(row.get("source_root_key") or ""),
    )
    states = [
        {"source_root_key": row.get("source_root_key"), "state": row.get("state")}
        for row in rows
    ]
    installed = [row for row in rows if row.get("state") in _CODEX_INSTALLED_STATES]
    enabled = [row for row in rows if row.get("state") == "installed_enabled"]
    reviews = [row.get("requires_review") for row in rows]
    requires_review = (
        True if any(value is True for value in reviews)
        else None if any(value is None for value in reviews)
        else False
    )
    trust_state = (
        "not-applicable" if not rows
        else "review-required" if requires_review is True
        else "unobservable" if requires_review is None
        else "enabled" if enabled and len(enabled) == len(rows)
        else "not-installed" if not installed
        else "partial"
    )
    severity = "ok"
    responsible = None
    for row in rows:
        row_severity = CODEX_HOOK_STATE_SEVERITY.get(row.get("state"), "warn")
        if _SEVERITY_RANK[row_severity] < _SEVERITY_RANK[severity]:
            severity = row_severity
            responsible = row.get("source_root_key")
        elif responsible is None and row_severity == severity != "ok":
            responsible = row.get("source_root_key")
    worst_state = next(
        (row.get("state") for row in rows
         if CODEX_HOOK_STATE_SEVERITY.get(row.get("state"), "warn") == severity
         and severity != "ok"),
        None,
    )
    remediation = None
    if severity != "ok":
        remediation = next(
            (row.get("remediation") for row in rows
             if row.get("state") == worst_state and row.get("remediation")),
            "Run `cctally setup`, then review the handler in Codex /hooks.",
        )
    summary = "not applicable"
    if rows:
        summary = f"{len(enabled)}/{len(rows)} root(s) enabled"
        if len(installed) > len(enabled):
            # An `installed_untrusted` or `installed_unverified` handler IS
            # installed and may still be firing. The ratio alone reads as
            # "nothing is installed" to anyone who does not expand the details
            # block, which is the whole modal row for most readers.
            summary += f", {len(installed)} installed"
    return CheckResult(
        id="hooks.codex_installed", title="Codex hooks installed",
        severity=severity,
        summary=summary,
        remediation=remediation,
        details={
            "root_count": len(rows),
            "installed_root_count": len(installed),
            "enabled_root_count": len(enabled),
            "states": states,
            "requires_review": requires_review,
            "trust_state": trust_state,
            "worst_state": worst_state,
            "responsible_root_key": responsible,
        },
    )


def _check_hooks_codex_liveness_7d(s: DoctorState) -> CheckResult:
    """FAIL when an enabled Codex hook has not succeeded inside seven days.

    Sibling to the 24-hour `hooks.codex_recent_activity`, over different
    evidence: that check reads the lifecycle log, this one reads the success
    markers, which survive log rotation. Against the reported incident a
    marker last written on 2026-07-31 would have failed on 2026-08-07.
    """
    enabled_keys = sorted(
        str(row.get("source_root_key"))
        for row in (s.codex_hook_roots or [])
        if isinstance(row, dict) and row.get("state") == "installed_enabled"
        and row.get("source_root_key")
    )
    window = CODEX_HOOK_LIVENESS_WINDOW_SECONDS
    if not enabled_keys:
        return CheckResult(
            id="hooks.codex_liveness_7d", title="Codex hook liveness (7d)",
            severity="ok", summary="not applicable", remediation=None,
            details={
                "liveness_state": "not-applicable",
                "window_seconds": window,
                "last_success_at": None,
                "age_seconds": None,
                "marker_count": 0,
                "responsible_root_key": None,
                "roots": [],
            },
        )
    evidence = s.codex_hook_liveness or {}
    roots: list[dict] = []
    for key in enabled_keys:
        row = evidence.get(key) if isinstance(evidence, dict) else None
        row = row if isinstance(row, dict) else {}
        # The reduction is the NEWEST readable mtime across this root's
        # accounts. That is the right question at root level: a dormant
        # historical account must not fail a root that is firing under a
        # current one. It is deliberately not proof of per-account coverage.
        last_success = row.get("last_success_at")
        marker_count = int(row.get("marker_count") or 0)
        if row.get("unavailable"):
            state = "unavailable"
            age_seconds = None
            wire = None
        elif isinstance(last_success, dt.datetime):
            age_seconds = max(0, int((s.now_utc - last_success).total_seconds()))
            wire = _iso_z(last_success)
            state = "recent" if age_seconds <= window else "stale"
        else:
            state = "never"
            age_seconds = None
            wire = None
        roots.append({
            "source_root_key": key,
            "liveness_state": state,
            "last_success_at": wire,
            "age_seconds": age_seconds,
            "marker_count": marker_count,
        })
    order = {"never": 0, "stale": 1, "unavailable": 2, "recent": 3}
    worst_rank = min(order[row["liveness_state"]] for row in roots)
    responsible = next(
        row for row in roots if order[row["liveness_state"]] == worst_rank
    )
    severity = {
        "never": "fail", "stale": "fail", "unavailable": "warn", "recent": "ok",
    }[responsible["liveness_state"]]
    remediation = None
    if responsible["liveness_state"] in ("never", "stale"):
        remediation = (
            "The Codex hook has not succeeded in 7 days. Check the handler in "
            "Codex /hooks, then run `cctally cache-sync --source codex`."
        )
    elif responsible["liveness_state"] == "unavailable":
        remediation = "cctally could not read the Codex hook success markers."
    return CheckResult(
        id="hooks.codex_liveness_7d", title="Codex hook liveness (7d)",
        severity=severity,
        summary=f"{len(roots)} enabled root(s); {responsible['liveness_state']}",
        remediation=remediation,
        details={
            "liveness_state": responsible["liveness_state"],
            "window_seconds": window,
            "last_success_at": responsible["last_success_at"],
            "age_seconds": responsible["age_seconds"],
            "marker_count": responsible["marker_count"],
            "responsible_root_key": responsible["source_root_key"],
            "roots": roots,
        },
    )


def _check_hooks_codex_recent_activity(s: DoctorState) -> CheckResult:
    """Aggregate 24-hour lifecycle records only for enabled root handlers."""
    enabled_states = {"installed_enabled"}
    enabled_keys = sorted(
        str(row.get("source_root_key"))
        for row in (s.codex_hook_roots or [])
        if isinstance(row, dict) and row.get("state") in enabled_states
        and row.get("source_root_key")
    )
    if not enabled_keys:
        return CheckResult(
            id="hooks.codex_recent_activity", title="Codex recent activity",
            severity="ok", summary="not applicable",
            remediation=None,
            details={
                "activity_state": "not-applicable",
                "last_tick_at": None,
                "age_seconds": None,
                "success_count_24h": 0,
                "error_count_24h": 0,
                "responsible_root_key": None,
                "roots": [],
            },
        )

    activity = s.codex_lifecycle_activity_24h or {}
    roots: list[dict] = []
    for key in enabled_keys:
        row = activity.get(key) if isinstance(activity, dict) else None
        row = row if isinstance(row, dict) else {}
        last_tick_at = row.get("last_tick_at")
        if isinstance(last_tick_at, dt.datetime):
            age_seconds = max(0, int((s.now_utc - last_tick_at).total_seconds()))
            tick_wire = _iso_z(last_tick_at)
        else:
            age_seconds = None
            tick_wire = None
        if tick_wire is None:
            state = "never"
        elif age_seconds is not None and age_seconds > 24 * 3600:
            state = "stale"
        else:
            state = "recent"
        roots.append({
            "source_root_key": key,
            "activity_state": state,
            "last_tick_at": tick_wire,
            "age_seconds": age_seconds,
            "success_count_24h": int(row.get("success_count_24h") or 0),
            "error_count_24h": int(row.get("error_count_24h") or 0),
        })
    worst_order = {"never": 0, "stale": 1, "recent": 2}
    worst_rank = min(worst_order[row["activity_state"]] for row in roots)
    responsible = next(
        row for row in roots if worst_order[row["activity_state"]] == worst_rank
    )
    return CheckResult(
        id="hooks.codex_recent_activity", title="Codex recent activity",
        severity="ok" if responsible["activity_state"] == "recent" else "warn",
        summary=f"{len(roots)} enabled root(s); {responsible['activity_state']}",
        remediation=(None if responsible["activity_state"] == "recent"
                     else "Trigger Codex activity, then verify `cctally setup` hooks."),
        details={
            "activity_state": responsible["activity_state"],
            "last_tick_at": responsible["last_tick_at"],
            "age_seconds": responsible["age_seconds"],
            "success_count_24h": responsible["success_count_24h"],
            "error_count_24h": responsible["error_count_24h"],
            "responsible_root_key": responsible["source_root_key"],
            "roots": roots,
        },
    )


def _check_data_forked_buckets(s: DoctorState) -> CheckResult:
    """Invariant: for every row with ``week_start_at IS NOT NULL``,
    ``week_start_date == substr(week_start_at, 1, 10)``.

    Pair with migration ``004_heal_forked_week_start_date_buckets``,
    which auto-merges any detected rows on the next ``open_db()``. A
    non-zero count here means either (a) the migration is gated as
    skipped/failed/pending or (b) a buggy writer slipped through
    after the migration ran. Either way the user has a fork that
    needs attention.
    """
    counts = s.forked_bucket_counts
    if counts is None and _stats_index_never_built(s):
        # #1145 S2 §6.14: a machine without Claude Code that has not yet run
        # a command creating the index has nothing to fork.
        return CheckResult(
            id="data.forked_buckets", title="Forked week buckets",
            severity="ok", summary=_NO_STATS_INDEX, remediation=None,
            details={"claude_presence": s.claude_presence},
        )
    if counts is None:
        refused = _refused_dependency(s, "stats.db",
                                      stats_read="freshness")
        if refused is not None:
            return _refused_dependency_result(
                "data.forked_buckets", "Forked week buckets", refused)
        return CheckResult(
            id="data.forked_buckets", title="Forked week buckets",
            severity=("warn" if _store_refused(s.stats_db_status)
                      else "fail"),
            summary="state unavailable",
            remediation="Check stats.db opens (`cctally db status`)",
            details={"reason": "gather returned None"},
        )
    total = sum(int(counts.get(k, 0)) for k in ("usage", "cost", "milestones"))
    if total == 0:
        return CheckResult(
            id="data.forked_buckets", title="Forked week buckets",
            severity="ok", summary="none",
            remediation=None,
            details=dict(counts),
        )
    parts = [
        f"{counts.get(k, 0)} {k}"
        for k in ("usage", "cost", "milestones")
        if counts.get(k, 0)
    ]
    return CheckResult(
        id="data.forked_buckets", title="Forked week buckets",
        severity="fail",
        summary=f"{total} forked row(s): {', '.join(parts)}",
        remediation=(
            "Run any cctally command to trigger the auto-heal migration "
            "(`004_heal_forked_week_start_date_buckets`); if it's already "
            "applied, see `cctally db status`."
        ),
        details=dict(counts),
    )



def _check_data_post_credit_milestones(s: DoctorState) -> CheckResult:
    """Invariant: for every week with a ``week_reset_events`` row whose
    ``effective_reset_at_utc`` is in the past AND latest_weekly_percent
    >= 1.0, the percent_milestones ledger should have at least one row
    in the credit's segment.

    Pre-v1.7.2 the milestone writer didn't know about segments, so a
    credited week could have a non-empty pre-credit ledger but zero
    post-credit rows even after the user's usage climbed past 1%. This
    check surfaces that drift as a WARN (informational; no remediation
    — the next ``record-usage`` tick at >=1% will self-heal via the
    segment-aware probe).

    OK (silent) when:
      * No credited weeks exist (state.credited_weeks is empty/None).
      * Every credited week has at least one post-credit milestone row
        OR latest_weekly_percent < 1.0 (= "new segment not started yet,
        which is expected on a fresh credit").
    """
    refused = _refused_dependency(s, "stats.db",
                                  stats_read="freshness")
    if refused is not None:
        return _refused_dependency_result(
            "data.post_credit_milestones", "Post-credit milestones", refused)
    weeks = s.credited_weeks
    if weeks is None:
        # Gather failed (stats.db open error). Don't double-warn; the
        # db.stats.file check already covers DB-open issues.
        return CheckResult(
            id="data.post_credit_milestones",
            title="Post-credit milestones",
            severity="ok",
            summary="no data",
            remediation=None,
            details={"reason": "credited_weeks gather returned None"},
        )
    stuck = [
        w for w in weeks
        if float(w.get("latest_weekly_percent") or 0.0) >= 1.0
        and int(w.get("post_credit_milestone_count") or 0) == 0
    ]
    if not stuck:
        return CheckResult(
            id="data.post_credit_milestones",
            title="Post-credit milestones",
            severity="ok",
            summary=(
                f"{len(weeks)} credited week(s); all tracked"
                if weeks else "no credited weeks"
            ),
            remediation=None,
            details={"credited_weeks": len(weeks)},
        )
    starts = ", ".join(sorted(w["week_start_date"] for w in stuck))
    return CheckResult(
        id="data.post_credit_milestones",
        title="Post-credit milestones",
        severity="warn",
        summary=(
            f"{len(stuck)} credited week(s) with no post-credit milestone "
            f"crossings yet: {starts}"
        ),
        remediation=None,
        details={
            "stuck_week_count": len(stuck),
            "stuck_week_starts": [w["week_start_date"] for w in stuck],
        },
    )


def _check_data_conversation_sessions_rollup(s: DoctorState) -> CheckResult:
    """Invariant: the browse-rail rollup ``conversation_sessions`` carries one
    row per distinct ``conversation_messages.session_id`` (#217 S1 / U9).

    OK when the two counts are equal, when either is ``None`` (pre-rollup or an
    unreadable conversations.db — consistent with the kernel's graceful-degrade
    posture),
    OR when a sync/reingest/backfill is in progress. WARN ONLY on a mismatch
    observed in a QUIESCENT cache.

    False-WARN avoidance (Codex P2): ``sync_claude_conversations`` commits
    ``conversation_messages`` per file *before* the ``conversation_sessions``
    recompute, and resumable reingest commits per file before its rollup
    completes — so an unsynchronized read can transiently mismatch. The
    in-progress signal (``conv_rollup_sync_in_progress``) is set by
    ``doctor_gather_state`` from a NON-BLOCKING ``conversations.db.lock`` flock probe
    (lock held ⇒ a writer is mid-flight) AND the presence of any pending
    ``cache_meta`` reingest/split/backfill flag; if either says in-progress, this
    stays OK. Doctor never changes your data and never blocks on the lock.

    Informational only (no remediation): the next conversation sync re-derives
    the rollup via its incremental DELETE+INSERT.
    """
    refused = _refused_dependency(s, "conversations.db")
    if refused is not None:
        return _refused_dependency_result(
            "data.conversation_sessions_rollup", "Conversation rollup", refused)
    rollup = s.conv_sessions_rollup_count
    distinct = s.conv_messages_distinct_sessions
    if rollup is None or distinct is None:
        return CheckResult(
            id="data.conversation_sessions_rollup",
            title="Conversation rollup",
            severity="ok",
            summary="no data",
            remediation=None,
            details={"rollup_count": rollup,
                     "messages_distinct_sessions": distinct},
        )
    if s.conv_rollup_sync_in_progress or rollup == distinct:
        return CheckResult(
            id="data.conversation_sessions_rollup",
            title="Conversation rollup",
            severity="ok",
            summary=(
                "sync in progress"
                if (s.conv_rollup_sync_in_progress and rollup != distinct)
                else f"{rollup} session(s) tracked"
            ),
            remediation=None,
            details={"rollup_count": rollup,
                     "messages_distinct_sessions": distinct,
                     "sync_in_progress": s.conv_rollup_sync_in_progress},
        )
    return CheckResult(
        id="data.conversation_sessions_rollup",
        title="Conversation rollup",
        severity="warn",
        summary=(
            f"rollup has {rollup} session(s); messages span {distinct} "
            f"(quiescent mismatch)"
        ),
        remediation=(
            "Run any cctally command (or `cctally cache-sync --rebuild`) to "
            "re-derive the conversation_sessions rollup."
        ),
        details={"rollup_count": rollup,
                 "messages_distinct_sessions": distinct,
                 "sync_in_progress": False},
    )


#: Remediation for an ordinary refusal: this process's pricing table is older
#: than the store's, and running a current process clears it. Kept as a module
#: constant so `docs/commands/doctor.md` can be pinned against it verbatim.
ROLLUP_WRITER_REFUSAL_REMEDIATION = (
    "Restart or upgrade the process that is writing to this store — most "
    "often a `cctally dashboard` left running across an upgrade. A process "
    "whose pricing table is not older than the store's clears this record "
    "the next time it recomputes the rollup: on its next tick when the "
    "refusal also armed the rollup backfill, and "
    "otherwise on the next sync that touches a session. While the backfill is "
    "armed the conversation list falls back to live aggregation, so every "
    "session stays visible, but cost sorting and project filtering are "
    "degraded, the browse filter's project list omits sessions the rollup "
    "has not indexed, and each row's cost is recomputed from the reading "
    "process's own pricing table. A refusal `cctally cache-sync --rebuild` "
    "takes before it clears anything arms no backfill, because the rollup it "
    "declined to touch is intact — that store keeps reading it."
)

#: Remediation for a stored fingerprint that is not an ISO date. The ordinary
#: remediation above is USELESS here: `_pricing_write_authorized` fails closed
#: on an unparseable value, so every version refuses, `cache-sync --rebuild` is
#: refused too, and no upgrade or restart reaches it. Only clearing the stored
#: value does.
ROLLUP_WRITER_UNPARSEABLE_FP_REMEDIATION = (
    "The pricing fingerprint recorded in the rollup "
    "(`conversation_sessions_pricing_fp` in the `cache_meta` table of the "
    "store this check's `store` detail names — `conversations.db` or "
    "`cache.db`) is not an ISO date, so cctally cannot tell whether "
    "its own pricing table is older or newer and refuses the write. Every "
    "version refuses it, including `cctally cache-sync --rebuild`, so "
    "restarting or upgrading cctally does not clear this one. Delete that "
    "single `cache_meta` row with `sqlite3`, then run `cctally cache-sync "
    "--rebuild` to re-derive the rollup and record a fresh fingerprint. "
    "Until then the conversation list falls back to live aggregation, so "
    "every session stays visible, but cost sorting and project filtering "
    "are degraded."
)

#: The `--db` value `cctally db checkpoint` takes for each store this check
#: reports. The check always knows which store it is talking about, so the
#: remediation names that one rather than naming a fixed store and being wrong
#: half the time.
_ROLLUP_WRITER_STORE_DB_FLAG = {
    "conversations.db": "conversations",
    "cache.db": "cache",
}


def _rollup_writer_store_db_flag(store: str) -> str:
    """The `db checkpoint --db` value for a store name, defaulting to
    `conversations` for an unrecognised one so the text stays a whole
    sentence."""
    return _ROLLUP_WRITER_STORE_DB_FLAG.get(store, "conversations")


#: Remediation for a fingerprint READ that did not happen (#728). Neither of
#: the two remediations above applies: there is no unparseable row to delete,
#: and no refusal has been latched, because the process that would latch one is
#: equally unable to read the store. The step is to release whatever is holding
#: it and look again.
_ROLLUP_WRITER_DEGRADED_READ_REMEDIATION_TEMPLATE = (
    "cctally could not read the pricing fingerprint recorded in the rollup "
    "(`conversation_sessions_pricing_fp` in the `cache_meta` table of "
    "`{store}`), so it cannot say whether that store's materialized cost is "
    "protected. This is usually a store held by another process: check for a "
    "`cctally dashboard` or a long ingest running against this installation, "
    "and run `cctally db checkpoint --db {db}` if the WAL has grown. "
    "Run `cctally doctor` again once the store is quiet. While the read keeps "
    "failing every rollup writer refuses rather than assuming the store had "
    "nothing to protect, so cost sorting and project filtering may be "
    "degraded, but no session is hidden."
)

#: Remediation for a refusal that was LATCHED by a failed read, reported once
#: the store reads cleanly again (#769 S3, Tranche 1 review). Distinct from
#: both neighbours: there is no unparseable row to delete, and the version-skew
#: remedy above is advice about a pricing table when the refusal was never
#: about one. A refusal records the store date its read produced, and a failed
#: read produces none, so a null `store_snapshot_date` identifies this case
#: exactly — an ABSENT fingerprint is authorized and latches no record at all.
_ROLLUP_WRITER_REFUSED_DEGRADED_READ_REMEDIATION_TEMPLATE = (
    "A rollup write to `{store}` was refused because cctally could not read "
    "that store's recorded pricing fingerprint "
    "(`conversation_sessions_pricing_fp` in its `cache_meta` table) at the "
    "time, so it had no evidence about what the store's materialized cost "
    "needed protecting from. The store reads cleanly now, so there is no "
    "unparseable value to delete and no version difference to resolve — "
    "restarting or upgrading the writing process is not the step here. The "
    "next authorized sync that recomputes the rollup clears this record: on "
    "its next tick when the refusal also armed the rollup backfill, and "
    "otherwise on the next sync that touches a session. If it keeps coming "
    "back, the store is intermittently unreadable — check for another process "
    "holding it, and run `cctally db checkpoint --db {db}` if the WAL has "
    "grown. While the backfill is armed the conversation list falls back to "
    "live aggregation, so every session stays visible, but cost sorting and "
    "project filtering are degraded."
)


def rollup_writer_degraded_read_remediation(store: str) -> str:
    """The failed-read remediation, naming the store it is about (#769 S3)."""
    return _ROLLUP_WRITER_DEGRADED_READ_REMEDIATION_TEMPLATE.format(
        store=store, db=_rollup_writer_store_db_flag(store))


def rollup_writer_refused_degraded_read_remediation(store: str) -> str:
    """The remediation for a refusal a failed read latched (#769 S3)."""
    return _ROLLUP_WRITER_REFUSED_DEGRADED_READ_REMEDIATION_TEMPLATE.format(
        store=store, db=_rollup_writer_store_db_flag(store))


def _refusal_latched_by_a_failed_read(record) -> bool:
    """Whether a refusal record describes a read that failed (#769 S3).

    `_record_pricing_write_refusal` stores whatever the observation's raw value
    was, and a DEGRADED observation carries None. Every other refusal state
    names a value: MALFORMED records the unparseable text and a store-is-newer
    refusal records the newer date. An ABSENT fingerprint is authorized, so it
    never reaches the record at all. A null `store_snapshot_date` is therefore
    a positive discriminator rather than a missing field.
    """
    return isinstance(record, dict) and record.get("store_snapshot_date") is None


def _degraded_pricing_read(observation) -> bool:
    """Whether a store's fingerprint read failed (#728).

    Reads the observation defensively: a `DoctorState` assembled before this
    field existed, or by a gather that could not build one, carries None, and
    that must report as "no evidence of a failed read" rather than raise.
    """
    return getattr(observation, "state", None) == "degraded"


def _check_pricing_conversation_rollup_writer(s: DoctorState) -> CheckResult:
    """WARN when a process holding older pricing was refused a write to the
    conversation rollup (#705).

    The record's presence proves that such a write was refused. It does NOT
    prove that such a process is running now, so the wording is past and
    conditional rather than present. The rollup is non-authoritative as a
    CONSEQUENCE of a refusal arming ``conversation_sessions_backfill_pending``
    — which every refusal does except the ``cache-sync --rebuild`` pre-clear,
    which refuses before it destroys anything and so leaves an intact rollup —
    not as an inference from this record. The record is a diagnostic, the flag
    is the mechanism, and this check reports the record.

    TWO STORES, not one. The ordered-write guard runs on the cache.db
    connection in ``sync_cache`` and on the conversations.db connection in
    ``sync_claude_conversations``, so each file carries its own fingerprint and
    its own refusal record. Reading conversations.db alone reported OK for
    every refusal latched by a process that runs ``sync_cache`` and never opens
    the conversation store — ``hook-tick``, ``statusline``, ``daily``,
    ``report``.

    Reporting either store is correct rather than noisy. A refusal in either
    file has the same diagnosis and the same remedy: a process holding older
    pricing is running against this installation. That is true whether or not
    that store's own rollup holds rows, so it is not a false alarm. And the
    tempting alternative — deleting the cache.db rollup block as dead code — is
    wrong: ``bin/build-conversation-fixtures.py`` deliberately seeds
    ``conversation_messages`` into cache.db and recomputes the rollup there, so
    those tables are not universally empty.

    ``details`` names the store the report came from, because the
    unparseable-fingerprint remediation tells the operator which file's
    ``cache_meta`` row to delete. Both stores are classified before either
    record is reported, so the state with no ordinary exit outranks an ordinary
    refusal in the other store; within each pass conversations.db is reported
    first, because it is the store the browse rail actually reads.

    A stored fingerprint that no version can PARSE is reported separately, with
    its own remediation. The ordinary remedy — run a current process — is
    useless there: `_pricing_write_authorized` fails closed on an unparseable
    value, so every version refuses, `cache-sync --rebuild` included, and the
    rail stays on live aggregation until the stored row is cleared. It is
    reported whether or not a refusal record exists yet, because the store is
    already unwritable at that point and waiting for the record would only
    delay the one diagnosis that leads anywhere. It still merges in the
    refusal record's dates when one parses: those say WHICH process is refusing
    and how long it has been, and a `--json` consumer has no other source.

    The comparability decision is `_lib_pricing.pricing_fingerprint_is_comparable`
    — the same parse `_pricing_write_authorized` acts on, not a second one that
    mirrors it.

    Never FAIL: a refusal means the safety mechanism worked and ingestion
    continues, so the store is degraded but usable — the posture
    `pricing.coverage` and `data.parse_health` already take, and the reason
    doctor's exit code is unaffected."""
    import _lib_pricing  # noqa: PLC0415 — lazy sibling, like _lib_artifact_retention

    stores = (
        ("conversations.db", s.conversation_rollup_pricing_fp,
         s.conversation_rollup_pricing_refusal,
         s.conversation_rollup_pricing_observation),
        ("cache.db", s.cache_rollup_pricing_fp,
         s.cache_rollup_pricing_refusal,
         s.cache_rollup_pricing_observation),
    )
    for store, stored_fp, record, _obs in stores:
        if _lib_pricing.pricing_fingerprint_is_comparable(stored_fp):
            continue
        details = {"store": store, "stored_fingerprint": stored_fp}
        if isinstance(record, dict) and not record.get("__malformed__"):
            details.update({
                "process_snapshot_date": record.get("process_snapshot_date"),
                "store_snapshot_date": record.get("store_snapshot_date"),
                "first_refused_at_utc": record.get("first_refused_at_utc"),
            })
        return CheckResult(
            id="pricing.conversation_rollup_writer", title="Rollup writer",
            severity="warn",
            summary=(
                "the rollup's stored pricing fingerprint is not a date any "
                "version of cctally can compare"
            ),
            remediation=ROLLUP_WRITER_UNPARSEABLE_FP_REMEDIATION,
            details=details,
        )
    # #728: a fingerprint read that FAILED, reported between the unparseable
    # value and the recorded refusals. Below the unparseable pass because that
    # is a diagnosed permanent state with a known step out of it, while this
    # one is undiagnosed and often transient. Above the record passes because a
    # store doctor could not read has no verdict at all, and hiding it behind
    # the other store's recorded refusal is how the collapsed read reported OK.
    for store, _stored_fp, _record, observation in stores:
        if not _degraded_pricing_read(observation):
            continue
        return CheckResult(
            id="pricing.conversation_rollup_writer", title="Rollup writer",
            severity="warn",
            summary=(
                "the rollup's stored pricing fingerprint could not be read, "
                "so this store's materialized cost is unverified"
            ),
            remediation=rollup_writer_degraded_read_remediation(store),
            details={
                "store": store,
                "read_error_kind": getattr(observation, "error_kind", None),
            },
        )
    for store, _stored_fp, record, _obs in stores:
        # #729: ACTIVE episodes only. The record now survives convergence as a
        # tombstone carrying `active: false`, so a store that diverged and then
        # recovered is healthy and must not warn forever — that permanent warn
        # is why the record used to be deleted instead of settled. A record
        # written before the field existed carries no `active` key and is read
        # as active, because that older record was latched only on refusal and
        # deleted on convergence, so its presence alone means an open episode.
        if not record or record.get("active") is False:
            continue
        if record.get("__malformed__"):
            return CheckResult(
                id="pricing.conversation_rollup_writer", title="Rollup writer",
                severity="warn",
                summary="a refused pricing write is recorded but cannot be read",
                remediation=ROLLUP_WRITER_REFUSAL_REMEDIATION,
                details={"store": store},
            )
        if _refusal_latched_by_a_failed_read(record):
            # #769 S3: the refusal came from a read that failed, and the store
            # reads cleanly now — the DEGRADED pass above did not claim it.
            # Rendering it under the version-skew wording printed the absent
            # store date verbatim ("refused a write over stored None") and
            # attached a remedy about pricing versions, which is not what
            # happened.
            return CheckResult(
                id="pricing.conversation_rollup_writer", title="Rollup writer",
                severity="warn",
                summary=(
                    "a rollup write was refused because this store's pricing "
                    "fingerprint could not be read at the time"
                ),
                remediation=rollup_writer_refused_degraded_read_remediation(
                    store),
                details={
                    "store": store,
                    "process_snapshot_date": record.get("process_snapshot_date"),
                    "store_snapshot_date": record.get("store_snapshot_date"),
                    "first_refused_at_utc": record.get("first_refused_at_utc"),
                },
            )
        return CheckResult(
            id="pricing.conversation_rollup_writer", title="Rollup writer",
            severity="warn",
            summary=(
                f"a process holding {record.get('process_snapshot_date')} pricing "
                f"was refused a write over stored "
                f"{record.get('store_snapshot_date')}"
            ),
            remediation=ROLLUP_WRITER_REFUSAL_REMEDIATION,
            details={
                "store": store,
                "process_snapshot_date": record.get("process_snapshot_date"),
                "store_snapshot_date": record.get("store_snapshot_date"),
                "first_refused_at_utc": record.get("first_refused_at_utc"),
            },
        )
    refused = _refused_dependency(s, "conversations.db", "cache.db")
    if refused is not None:
        return _refused_dependency_result(
            "pricing.conversation_rollup_writer", "Rollup writer", refused)
    return CheckResult(
        id="pricing.conversation_rollup_writer", title="Rollup writer",
        severity="ok",
        summary="no refused pricing write recorded",
        remediation=None, details={},
    )


def _check_pricing_coverage(s: DoctorState) -> CheckResult:
    """WARN when recent (30-day) session data contains a model cctally cannot
    price exactly (spec §5.1).

    Two gap kinds (classified upstream in `_lib_pricing_check.classify_coverage`,
    populated by `doctor_gather_state`):
      * ``unpriced`` — a Claude model `_resolve_model_pricing` returns None for;
        it silently contributes $0 (the serious undercount failure mode).
      * ``fallback`` — a Codex model approximated via `gpt-5` pricing.

    ``s.pricing_coverage is None`` means the cache could not be read (or the
    classification raised) → OK ("no cached usage to assess"), matching the
    rest of the kernel's degradation posture. An empty list → OK. Any gap →
    WARN (a data-quality signal, deliberately NOT FAIL — doctor FAIL exits 2;
    consistent with the other WARN-family Data checks).

    ``details`` is a structured dict (sibling-check convention): two lists of
    ``{model, entry_count, token_total}`` keyed by gap kind, so a `--json`
    consumer can machine-read each gap. The human summary + remediation point
    at `cctally pricing-check` and the pricing tables.
    """
    gaps = s.pricing_coverage
    if not gaps:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "pricing.coverage", "Coverage", refused)
        return CheckResult(
            id="pricing.coverage", title="Coverage",
            severity="ok",
            summary="all observed models priced",
            remediation=None,
            details={"unpriced": [], "fallback": []},
        )

    def _row(g) -> dict:
        return {
            "model": g.model,
            "entry_count": g.entry_count,
            "token_total": g.token_total,
        }

    unpriced = [_row(g) for g in gaps if g.kind == "unpriced"]
    fallback = [_row(g) for g in gaps if g.kind == "fallback"]

    parts: list[str] = []
    if unpriced:
        parts.append(f"{len(unpriced)} unpriced (Claude $0)")
    if fallback:
        parts.append(f"{len(fallback)} fallback (Codex gpt-5)")
    # Defensive: a gap whose kind is neither (shouldn't happen) still WARNs.
    summary = "; ".join(parts) if parts else f"{len(gaps)} coverage gaps"

    return CheckResult(
        id="pricing.coverage", title="Coverage",
        severity="warn",
        summary=summary,
        remediation=(
            "Run `cctally pricing-check`, then update CLAUDE_MODEL_PRICING / "
            "CODEX_MODEL_PRICING in bin/_lib_pricing.py"
        ),
        details={"unpriced": unpriced, "fallback": fallback},
    )


_PRICING_UPDATE_OUTCOMES = {
    "updated": "stored new prices",
    "current": "already up to date",
    "rejected": "the published prices were refused",
    "needs_upgrade": "newer prices need a newer cctally",
    "failed": "failed",
}


def _check_pricing_revision(s: DoctorState) -> CheckResult:
    """Which prices are in use, and how the last update check ended (#1185).

    Always OK: whatever a check found, the prices in use are complete."""
    facts = s.pricing_facts
    revision = facts["revision"]
    source = ("downloaded" if facts["source"] == "downloaded"
              else "built into this version")
    summary = (f"Claude and Codex {revision['claudeCodex']}, "
               f"Antigravity {revision['antigravity']} ({source}); ")
    last = facts["lastFetch"]
    remediation = None
    if last is None:
        summary += "updates not checked yet"
    else:
        try:
            at = dt.datetime.fromisoformat(
                str(last["attemptedAt"]).replace("Z", "+00:00"))
            age = _relative_age(max((s.now_utc - at).total_seconds(), 0))
        except (TypeError, ValueError):
            age = _relative_age(None)
        outcome = last["outcome"]
        summary += (f"last update check {age}: "
                    f"{_PRICING_UPDATE_OUTCOMES.get(outcome, outcome)}")
        if outcome in ("rejected", "failed") and last["detail"]:
            summary += f" ({last['detail']})"
        if outcome == "needs_upgrade":
            remediation = "Run `cctally update`"
    return CheckResult(
        id="pricing.revision", title="Prices in use",
        severity="ok", summary=summary, remediation=remediation,
        details=facts, remediation_on_ok=True,
    )


_LOOPBACK_HOSTS = frozenset({"loopback", "127.0.0.1", "::1", "localhost"})


def _check_safety_dashboard_bind(s: DoctorState) -> CheckResult:
    stored_ok = s.dashboard_bind_stored in _LOOPBACK_HOSTS
    runtime_ok = (s.runtime_bind is None) or (s.runtime_bind in _LOOPBACK_HOSTS)
    if stored_ok and runtime_ok:
        suffix = f"; running: {s.runtime_bind}" if s.runtime_bind else ""
        return CheckResult(
            id="safety.dashboard_bind", title="Dashboard bind",
            severity="ok",
            summary=f"config: {s.dashboard_bind_stored}{suffix}",
            remediation=None,
            details={"config": s.dashboard_bind_stored,
                     "runtime_bind": s.runtime_bind},
        )
    notes = []
    if not stored_ok:
        notes.append(f"config: {s.dashboard_bind_stored}")
    if not runtime_ok:
        notes.append(f"running: {s.runtime_bind}")
    rem = "Run `cctally config set dashboard.bind loopback`"
    if not runtime_ok:
        rem += "; restart the dashboard process if it was launched with `--host`"
    rem += "."
    note = ("A separate running dashboard process may have overridden via --host; "
            "the CLI sees config only.") if s.runtime_bind is None else None
    # Conversation viewer (Plan 2, spec §5): a LAN bind WITH the
    # `dashboard.expose_transcripts` opt-in serves raw conversation prose to
    # the LAN. Surface that ONLY here (the bind already WARNs and is
    # non-loopback by construction), additively — a loopback bind never
    # reaches this branch, so the loopback report stays byte-identical
    # regardless of the expose flag.
    extra = {}
    if s.expose_transcripts:
        notes.append("transcripts exposed on LAN")
        extra["transcripts_exposed_on_lan"] = True
    return CheckResult(
        id="safety.dashboard_bind", title="Dashboard bind",
        severity="warn", summary="; ".join(notes),
        remediation=rem,
        details={"config": s.dashboard_bind_stored,
                 "runtime_bind": s.runtime_bind,
                 **({"note": note} if note else {}),
                 **extra},
    )


def _check_safety_backup_sync(s: DoctorState) -> CheckResult:
    state = (
        s.backup_sync_state
        if isinstance(s.backup_sync_state, dict)
        else {"status": "unavailable", "provider": None}
    )
    status = state.get("status")
    provider = state.get("provider")
    details = {"status": status, "provider": provider}
    if status == "included" and provider:
        return CheckResult(
            id="safety.backup_sync", title="Backup/sync",
            severity="warn",
            summary=f"cctally data is inside {provider}",
            remediation=(
                "Exclude the cctally data directory from file-level backup/sync "
                "and use `cctally db backup --db stats` or `--db cache` for "
                "consistent SQLite snapshots"
            ),
            details=details,
        )
    summaries = {
        "absent": "no configured file-level backup/sync detected",
        "excluded": f"cctally data excluded from {provider or 'backup/sync'}",
        "unsupported": "backup/sync probe unsupported on this platform",
        "unavailable": "backup/sync probe unavailable",
    }
    return CheckResult(
        id="safety.backup_sync", title="Backup/sync",
        severity="ok",
        summary=summaries.get(status, "backup/sync state unavailable"),
        remediation=None,
        details=details,
    )


def _check_safety_config_json_valid(s: DoctorState) -> CheckResult:
    if s.config_json_error is None:
        return CheckResult(
            id="safety.config_json_valid", title="config.json",
            severity="ok", summary="absent or parses cleanly",
            remediation=None, details={},
        )
    return CheckResult(
        id="safety.config_json_valid", title="config.json",
        severity="fail",
        summary=f"unreadable: {s.config_json_error}",
        remediation="Fix or remove ~/.local/share/cctally/config.json",
        details={"exception": s.config_json_error},
    )


# Required keys per spec §3.6 + the producer code at bin/cctally:9663-9695
# (_load_update_state). `_schema` is set on every write; `current_version` and
# `latest_version` are the two semantically-meaningful fields the banner predicate
# and the doctor summary line consume.
_UPDATE_STATE_REQUIRED_KEYS = ("current_version", "latest_version")

# Required shape per spec §3.6 + bin/cctally:9725-9753 (_load_update_suppress)
# default record: {"_schema": 1, "skipped_versions": [], "remind_after": None}.
# `remind_after` is allowed to be None per the default — only its presence and
# the type when non-None are validated.
_UPDATE_SUPPRESS_REQUIRED_KEYS = ("skipped_versions", "remind_after")


def _check_safety_update_state(s: DoctorState) -> CheckResult:
    if s.update_state_error is not None:
        return CheckResult(
            id="safety.update_state", title="update-state.json",
            severity="fail", summary=f"unreadable: {s.update_state_error}",
            remediation="`rm ~/.local/share/cctally/update-state.json` (will be regenerated)",
            details={"exception": s.update_state_error},
        )
    if s.update_state is None:
        return CheckResult(
            id="safety.update_state", title="update-state.json",
            severity="warn", summary="absent (first run)",
            remediation="Run `cctally update --check` to populate",
            details={},
        )
    # Spec §3.6: WARN when known fields are missing. Both keys are needed
    # for the version-comparison banner predicate; without them the file
    # exists but is semantically unusable.
    missing = [k for k in _UPDATE_STATE_REQUIRED_KEYS if k not in s.update_state]
    if missing:
        return CheckResult(
            id="safety.update_state", title="update-state.json",
            severity="warn",
            summary=f"missing fields: {', '.join(missing)}",
            remediation="Run `cctally update --check` to refresh",
            details={"missing_keys": missing,
                     "current_version": s.update_state.get("current_version"),
                     "latest_version": s.update_state.get("latest_version")},
        )
    return CheckResult(
        id="safety.update_state", title="update-state.json",
        severity="ok",
        summary=f"v{s.update_state.get('current_version', '?')}",
        remediation=None,
        details={"current_version": s.update_state.get("current_version"),
                 "latest_version": s.update_state.get("latest_version")},
    )


def _check_safety_update_suppress(s: DoctorState) -> CheckResult:
    if s.update_suppress_error is not None:
        return CheckResult(
            id="safety.update_suppress", title="update-suppress.json",
            severity="fail", summary=f"unreadable: {s.update_suppress_error}",
            remediation="`rm ~/.local/share/cctally/update-suppress.json`",
            details={"exception": s.update_suppress_error},
        )
    if s.update_suppress is None:
        return CheckResult(
            id="safety.update_suppress", title="update-suppress.json",
            severity="ok", summary="absent (no deferrals)",
            remediation=None, details={},
        )
    # Spec §3.6: WARN on "known fields missing or unexpected types". The
    # producer's default record (bin/cctally:9731) defines the canonical
    # shape: {"skipped_versions": [], "remind_after": None}. Anything else
    # — a partial dict, wrong types — means a hand-edit or older binary
    # corrupted the file.
    missing = [k for k in _UPDATE_SUPPRESS_REQUIRED_KEYS if k not in s.update_suppress]
    bad_types: list[str] = []
    if "skipped_versions" in s.update_suppress:
        if not isinstance(s.update_suppress["skipped_versions"], list):
            bad_types.append("skipped_versions")
    if "remind_after" in s.update_suppress:
        v = s.update_suppress["remind_after"]
        # The producer (bin/cctally `_do_update_remind_later`) writes
        # `remind_after` as a dict `{"version", "until_utc"}`; the
        # banner predicate consumes that shape. Accept it here so a
        # legitimate deferral doesn't render as "bad types: remind_after".
        # `None` (default record) and the legacy scalar form (older
        # binaries persisted a bare until-string) both stay valid.
        if v is not None and not isinstance(v, (str, int, float, dict)):
            bad_types.append("remind_after")
    if missing or bad_types:
        bits = []
        if missing:
            bits.append(f"missing: {', '.join(missing)}")
        if bad_types:
            bits.append(f"bad types: {', '.join(bad_types)}")
        return CheckResult(
            id="safety.update_suppress", title="update-suppress.json",
            severity="warn",
            summary="; ".join(bits),
            remediation="`rm ~/.local/share/cctally/update-suppress.json` (will be regenerated)",
            details={"missing_keys": missing, "bad_types": bad_types},
        )
    return CheckResult(
        id="safety.update_suppress", title="update-suppress.json",
        severity="ok", summary="parses cleanly",
        remediation=None,
        details={"skipped_versions": s.update_suppress.get("skipped_versions") or [],
                 "remind_after": s.update_suppress.get("remind_after")},
    )


def _check_safety_update_available(s: DoctorState) -> CheckResult:
    st = s.update_state or {}
    cur = st.get("current_version")
    lat = st.get("latest_version")
    # `effective_update_available` is precomputed by the I/O layer via
    # the same predicate the update banner uses (semver + skipped +
    # remind_after). If the user has skipped or deferred a newer
    # version, the banner stays silent — doctor must do the same.
    if not s.effective_update_available:
        details = {"current_version": cur, "latest_version": lat}
        reason = s.effective_update_reason
        # Surface the suppression reason only when it matters — i.e.
        # there *is* a newer version, but the user has opted out.
        # Preserves the byte-stable details shape for the common case
        # (no probe yet / no newer version) while informing verbose
        # readers when a real update is being held back.
        if reason in ("skipped", "reminded"):
            details["suppressed"] = True
            details["suppression_reason"] = reason
        return CheckResult(
            id="safety.update_available", title="Update available",
            severity="ok", summary="no",
            remediation=None,
            details=details,
        )
    return CheckResult(
        id="safety.update_available", title="Update available",
        severity="warn",
        summary=f"v{lat} (you are on v{cur})",
        remediation="Run `cctally update`",
        details={"current_version": cur, "latest_version": lat},
    )


def _check_telemetry(s: DoctorState) -> CheckResult:
    """Anonymous install-count telemetry opt-out state (spec 2026-07-07).

    A read-only DIAGNOSTIC surface — "is telemetry on, and if off, why" — that
    is ALWAYS ``ok``, never WARN/FAIL. Being disabled (env kill switch,
    DO_NOT_TRACK, a dev checkout, or ``telemetry.enabled = false``) is a valid
    user choice, not a health problem, so this check must never change doctor's
    severity counts or exit code. The gather layer resolves `enabled`/`reason`
    via `resolve_telemetry_state` WITHOUT minting an install_id.
    """
    enabled = bool(s.telemetry_enabled)
    reason = s.telemetry_reason
    return CheckResult(
        id="telemetry.state", title="State",
        severity="ok",
        summary=f"{'enabled' if enabled else 'disabled'} ({reason})",
        remediation=None,
        details={"enabled": enabled, "reason": reason},
    )


_PARSE_HEALTH_RECENCY_DAYS = 7


def _check_data_parse_health(s: DoctorState) -> CheckResult:
    refused = _refused_dependency(s, "cache.db")
    if refused is not None:
        return _refused_dependency_result(
            "data.parse_health", "Ingest parse health", refused)
    details = {"claude": s.parse_health_claude, "codex": s.parse_health_codex}
    recent, historical_total = [], 0
    for label, ph in (("claude", s.parse_health_claude),
                      ("codex", s.parse_health_codex)):
        if not isinstance(ph, dict):
            continue
        malformed = int(ph.get("lines_malformed", 0) or 0)
        skipped = int(ph.get("lines_skipped", 0) or 0)
        historical_total += malformed + skipped
        last_anomaly = ph.get("last_anomaly_at")
        if not last_anomaly or (malformed + skipped) == 0:
            continue
        try:
            at = dt.datetime.fromisoformat(
                str(last_anomaly).replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        if (s.now_utc - at).total_seconds() <= \
                _PARSE_HEALTH_RECENCY_DAYS * 86400.0:
            reasons = ph.get("reasons") \
                if isinstance(ph.get("reasons"), dict) else {}
            top = max(reasons.items(), key=lambda kv: kv[1])[0] \
                if reasons else None
            recent.append((label, malformed, skipped, top))
    if recent:
        parts = []
        for label, malformed, skipped, top in recent:
            frag = f"{label}: {malformed} malformed / {skipped} drift-skipped"
            if top:
                frag += f" (top reason: {top})"
            parts.append(frag)
        return CheckResult(
            id="data.parse_health", title="Ingest parse health",
            severity="warn",
            summary="; ".join(parts)
                    + f" within {_PARSE_HEALTH_RECENCY_DAYS}d",
            remediation=(
                "JSONL lines are failing to parse — a Claude Code / Codex "
                "update may have changed the session format. Check for a "
                "cctally update or file an issue; `cctally cache-sync "
                "--rebuild` re-baselines the counters."),
            details=details,
        )
    if s.parse_health_claude is None and s.parse_health_codex is None:
        summary = "no parse-health data yet (pre-first-sync)"
    elif historical_total:
        summary = (f"no recent anomalies ({historical_total} historical; "
                   f"see details)")
    else:
        summary = "no parse anomalies"
    return CheckResult(
        id="data.parse_health", title="Ingest parse health",
        severity="ok", summary=summary, remediation=None, details=details,
    )


_CONVERSATIONS_NOT_SCANNED = (
    "conversations.db not scanned (run `cctally doctor --deep`)")


def _check_db_integrity(s: DoctorState) -> CheckResult:
    """The stores' quick_check results. #1063: a conversations.db left
    unscanned is named on every severity, so no result reads as covering it;
    the skip alone never changes the severity or the remediation."""
    result = _db_integrity_result(s)
    if not s.conversations_db_scan_skipped:
        return result
    checked = [label for label, value in (
        ("stats.db", s.stats_db_quick_check),
        ("cache.db", s.cache_db_quick_check)) if value is not None]
    if result.severity != "ok":
        summary = f"{result.summary}; {_CONVERSATIONS_NOT_SCANNED}"
    elif checked:
        summary = (f"quick_check ok ({' and '.join(checked)}); "
                   f"{_CONVERSATIONS_NOT_SCANNED}")
    else:
        summary = _CONVERSATIONS_NOT_SCANNED
    return dataclasses.replace(
        result, summary=summary,
        details={**result.details, "skipped_stores": ["conversations.db"]})


def _db_integrity_result(s: DoctorState) -> CheckResult:
    """`db.integrity` over the stores that were checked."""
    details = {"stats_quick_check": s.stats_db_quick_check,
               "cache_quick_check": s.cache_db_quick_check,
               "conversations_quick_check":
                   s.conversations_db_quick_check}
    if s.stats_db_quick_check is not None and s.stats_db_quick_check != "ok":
        return CheckResult(
            id="db.integrity", title="Integrity", severity="fail",
            summary=f"stats.db quick_check: {s.stats_db_quick_check}",
            remediation=(
                "stats.db reports corruption. With retained journal data it is "
                "a disposable index: run `cctally db rebuild --db stats` to "
                "rebuild it from the journal, which loses nothing. On a "
                "pre-cutover install with no retained journal data it may be "
                "the only copy of your recorded history — stop the dashboard "
                "and other cctally processes, then run `cctally db repair --db "
                "stats --yes`, which preserves a backup of the corrupt original "
                "before replacing anything. Do not copy, restore, move, or "
                "delete the live DB by hand."),
            details=details,
        )
    if s.cache_db_quick_check is not None and s.cache_db_quick_check != "ok":
        return CheckResult(
            id="db.integrity", title="Integrity", severity="warn",
            summary=f"cache.db quick_check: {s.cache_db_quick_check}",
            remediation=("cache.db is re-derivable (except Antigravity calls"
                         " whose source Antigravity has deleted) — run "
                         "`cctally cache-sync --rebuild`."),
            details=details,
        )
    if (
        s.conversations_db_quick_check is not None
        and s.conversations_db_quick_check != "ok"
    ):
        return CheckResult(
            id="db.integrity", title="Integrity", severity="warn",
            summary=(
                "conversations.db quick_check: "
                f"{s.conversations_db_quick_check}"
            ),
            remediation=(
                "conversations.db is re-derivable — run "
                "`cctally cache-sync --rebuild`."
            ),
            details=details,
        )
    unread = [label for label in ("stats.db", "cache.db", "conversations.db")
              if label in (s.db_quick_check_unavailable or ())]
    if unread:
        # #787 / #861 AD22: a store the diagnostic session refused was never
        # checked, so neither "quick_check ok" nor the fast-gather note is
        # true; the first such store is named, as the freshness leg does.
        kind = (_maintenance_kind(_stats_reads(s).get("integrity"))
                if unread[0] == "stats.db" else None)
        if kind is not None:
            # #1053 §6.6: maintenance left the store unread, not corrupt.
            summary, remediation = _stats_dependent_row(s, kind)
            return CheckResult(
                id="db.integrity", title="Integrity", severity="warn",
                summary=summary, remediation=remediation,
                details={**details, **_maintenance_details(kind),
                         **({"refused_store": "stats.db"}
                            if kind in _STATS_BLOCKED_KINDS else {})},
            )
        maintenance = (_cache_maintenance(s) if unread[0] == "cache.db"
                       else None)
        if maintenance is not None:
            # #1053 §6.9: proven cache maintenance left cache.db unchecked.
            summary, remediation = maintenance.row
            return CheckResult(
                id="db.integrity", title="Integrity", severity="warn",
                summary=summary, remediation=remediation,
                details={**details, "refused_store": "cache.db",
                         "maintenance_kind": maintenance.kind},
            )
        return CheckResult(
            id="db.integrity", title="Integrity", severity="warn",
            summary=f"unavailable ({unread[0]} could not be read)",
            # Only stats.db and cache.db have a file check to point at.
            remediation=(f"See the {unread[0]} check."
                         if unread[0] != "conversations.db" else None),
            details=details,
        )
    if (
        s.stats_db_quick_check is None
        and s.cache_db_quick_check is None
        and s.conversations_db_quick_check is None
    ):
        return CheckResult(
            id="db.integrity", title="Integrity", severity="ok",
            summary="not checked (fast gather — run `cctally doctor`)",
            remediation=None, details=details,
        )
    return CheckResult(
        id="db.integrity", title="Integrity", severity="ok",
        summary="quick_check ok", remediation=None, details=details,
    )


def _check_db_lock_state(s: DoctorState) -> CheckResult:
    locks = s.locks_held if isinstance(s.locks_held, dict) else {}
    held = sorted(k for k, v in locks.items() if v is True)
    details = {"locks": s.locks_held}
    if held:
        return CheckResult(
            id="db.lock_state", title="Locks", severity="ok",
            summary=(", ".join(held) + " held — an active sync or "
                     "dashboard is running; a hold persisting across "
                     "repeated doctor runs may indicate a wedged process"),
            remediation=None, details=details,
        )
    return CheckResult(
        id="db.lock_state", title="Locks", severity="ok",
        summary="free" if locks else "no lock files present",
        remediation=None, details=details,
    )


# #297: WARN when cache.db-wal exceeds 2x the Section 1 cap (128 MiB), so this
# only fires when the journal_size_limit + forced-checkpoint machinery has
# genuinely failed to contain the WAL — never in normal operation.
DOCTOR_WAL_WARN_BYTES = 256 * 1024 * 1024  # 268435456


def _check_db_wal_size(s: DoctorState) -> CheckResult:
    """Read-only backstop that makes a genuine cache.db WAL wedge visible and
    points at `cctally db checkpoint` (#297).

    The exact byte count lives ONLY in the (fingerprint-excluded) details block;
    the summary stays a stable string so a below-threshold byte count that
    drifts tick-to-tick does not flip the doctor fingerprint — only an OK<->WARN
    crossing does.
    """
    wal = s.cache_db_wal_bytes
    details = {"cache_db_wal_bytes": wal}
    if isinstance(wal, int) and wal > DOCTOR_WAL_WARN_BYTES:
        return CheckResult(
            id="db.wal_size", title="cache.db WAL size", severity="warn",
            summary="oversized — cache.db WAL far above its cap",
            remediation="Run `cctally db checkpoint` to drain the WAL.",
            details=details,
        )
    return CheckResult(
        id="db.wal_size", title="cache.db WAL size", severity="ok",
        summary="within limit", remediation=None, details=details,
    )


def _check_db_conversations_wal_size(s: DoctorState) -> CheckResult:
    """Read-only backstop for the transcript store's WAL (#583 S4 / F39).

    Sibling of `_check_db_wal_size`, sharing DOCTOR_WAL_WARN_BYTES because
    STORE_POLICY gives conversations.db the same 128 MiB journal_size_limit as
    cache.db — so the same "only fires when containment has genuinely failed"
    reasoning applies. Same fingerprint discipline: the exact byte count lives
    ONLY in the excluded details block and the summary is a stable string, so
    below-threshold drift cannot flip the fingerprint while an OK<->WARN
    crossing does.
    """
    wal = s.conversations_db_wal_bytes
    details = {"conversations_db_wal_bytes": wal}
    if isinstance(wal, int) and wal > DOCTOR_WAL_WARN_BYTES:
        return CheckResult(
            id="db.conversations_wal_size",
            title="conversations.db WAL size", severity="warn",
            summary="oversized — conversations.db WAL far above its cap",
            remediation=(
                "Run `cctally db checkpoint --db conversations` "
                "to drain the WAL."
            ),
            details=details,
        )
    return CheckResult(
        id="db.conversations_wal_size",
        title="conversations.db WAL size", severity="ok",
        summary="within limit", remediation=None, details=details,
    )


# #315: conservative advisory threshold. A quarter of cache.db being free is
# large enough to make an explicit, guarded VACUUM useful without nagging for
# ordinary page churn. This is a ratio, so it remains page-size independent.
DOCTOR_RECLAIMABLE_WARN_RATIO = 0.25


def _check_db_reclaimable(s: DoctorState) -> CheckResult:
    """Surface cache free pages without mutating or auto-vacuuming the DB."""
    page_count = s.cache_db_page_count
    freelist_count = s.cache_db_freelist_count
    ratio = None
    if (
        isinstance(page_count, int)
        and not isinstance(page_count, bool)
        and page_count > 0
        and isinstance(freelist_count, int)
        and not isinstance(freelist_count, bool)
        and 0 <= freelist_count <= page_count
    ):
        ratio = freelist_count / page_count
    details = {
        "cache_db_page_count": page_count,
        "cache_db_freelist_count": freelist_count,
        "cache_db_free_ratio": ratio,
        "warn_ratio": DOCTOR_RECLAIMABLE_WARN_RATIO,
    }
    if ratio is None:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "db.reclaimable", "Reclaimable cache space", refused)
    if ratio is not None and ratio >= DOCTOR_RECLAIMABLE_WARN_RATIO:
        return CheckResult(
            id="db.reclaimable", title="Reclaimable cache space",
            severity="warn",
            summary=f"high — {ratio * 100:.1f}% of cache.db pages are free",
            remediation=(
                "Run `cctally db vacuum --db cache` to reclaim disk space."
            ),
            details=details,
        )
    return CheckResult(
        id="db.reclaimable", title="Reclaimable cache space", severity="ok",
        summary="below threshold", remediation=None, details=details,
    )


def _check_db_conversations_reclaimable(s: DoctorState) -> CheckResult:
    """Transcript free space against the paced-reclaim policy (#320, #780,
    #901). Read-only; judged on the OBSERVED freelist, never on a record.

    OK for retained slack below the reclaim start threshold — reusable pages
    kept on purpose (operator decision Q2). WARN for an eligible backlog being
    paced, including one whose attempts are failing (`reclaim_failure`); a
    scheduled wait is not "stuck". FAIL at the hard ceiling, where transcript
    rebuilds are refused."""
    import _lib_conversation_retention as _conv_retention

    page_count = s.conversations_db_page_count
    freelist_count = s.conversations_db_freelist_count
    page_size = s.conversations_db_page_size
    measured = (
        all(isinstance(v, int) and not isinstance(v, bool)
            for v in (page_count, freelist_count, page_size))
        and page_count > 0 and page_size > 0
        and 0 <= freelist_count <= page_count
    )
    geometry = (
        _conv_retention.StoreGeometry(page_count, freelist_count, page_size)
        if measured else None)
    if geometry is None:
        refused = _refused_dependency(s, "conversations.db")
        if refused is not None:
            return _refused_dependency_result(
                "db.conversations_reclaimable",
                "Reclaimable transcript space", refused)
    record = (s.conversations_reclaim_pending
              if isinstance(s.conversations_reclaim_pending, dict) else None)
    episode = bool(record and record.get("eligible") is True)
    failure = record.get("last_failure") if record else None
    if not isinstance(failure, dict):
        failure = None
    free_bytes = geometry.free_bytes if geometry is not None else None
    details = {
        "conversations_db_page_count": page_count,
        "conversations_db_freelist_count": freelist_count,
        "conversations_db_page_size": page_size,
        "conversations_db_free_ratio": (
            freelist_count / page_count if geometry is not None else None),
        "reclaimable_bytes": free_bytes,
        "reclaim_start_bytes": _conv_retention.RECLAIM_START_BYTES,
        "reclaim_start_ratio": _conv_retention.RECLAIM_START_RATIO,
        "reclaim_stop_bytes": _conv_retention.RECLAIM_STOP_BYTES,
        "reclaim_stop_ratio": _conv_retention.RECLAIM_STOP_RATIO,
        "reclaim_ceiling_bytes": _conv_retention.RECLAIM_CEILING_BYTES,
        "reclaim_episode_active": episode if record is not None else None,
        "reclaim_failure": failure,
    }
    title = "Reclaimable transcript space"
    if _conv_retention.backlog_over_ceiling(free_bytes):
        return CheckResult(
            id="db.conversations_reclaimable", title=title, severity="fail",
            summary=(
                f"reclaim backlog {_gib_text(free_bytes)} is at or over the "
                f"{_gib_text(_conv_retention.RECLAIM_CEILING_BYTES)} "
                "ceiling; transcript rebuilds are refused"
            ),
            remediation=(
                "Run `cctally db vacuum --db conversations` to drain the "
                "backlog, then `cctally db checkpoint --db conversations`."
            ),
            details=details,
        )
    if _conv_retention.reclaim_episode_active(geometry, episode):
        # Q9: a paced wait is not a refused attempt. A planner refusal is an
        # in-memory pass record of the running dashboard (it writes nothing
        # durable), read from `writeIo.reclaimRefusal`; a connection-settings
        # or SQLite failure stays the durable `reclaim_failure`, as before.
        refusal = _latest_reclaim_refusal(s.dashboard_disk_writes)
        wait = ("refused" if refusal is not None
                else "failing" if failure is not None else "paced")
        remediation = (
            "No action is required unless it keeps growing; "
            "`cctally db vacuum --db conversations` drains it now.")
        if refusal is not None:
            remediation = (
                "Reclaim attempts are being refused "
                f"({refusal['reason'].replace('_', ' ')}); "
                "`cctally db vacuum --db conversations` reclaims the space "
                "at once.")
        return CheckResult(
            id="db.conversations_reclaimable", title=title, severity="warn",
            summary=(
                f"Reclaiming {_gib_text(free_bytes)} of free transcript "
                "space at a paced rate."
            ),
            remediation=remediation,
            details={**details, "reclaim_wait": wait,
                     "reclaim_refusal": refusal},
        )
    return CheckResult(
        id="db.conversations_reclaimable", title=title, severity="ok",
        summary="below threshold", remediation=None, details=details,
    )


def _latest_reclaim_refusal(gathered) -> "dict | None":
    """The newest planner refusal any running dashboard reports in its
    `writeIo.reclaimRefusal`, with that dashboard's port; None when none
    does (or no dashboard runs)."""
    latest = None
    entries = gathered.get("instances") if isinstance(gathered, dict) else None
    for entry in entries or ():
        if not isinstance(entry, dict) or entry.get("probe") != "ok":
            continue
        refusal = (entry.get("write_io") or {}).get("reclaimRefusal")
        if (not isinstance(refusal, dict)
                or not isinstance(refusal.get("reason"), str)
                or not isinstance(refusal.get("at"), str)):
            continue
        candidate = {"reason": refusal["reason"], "at": refusal["at"],
                     "port": entry.get("port")}
        if latest is None or candidate["at"] > latest["at"]:
            latest = candidate
    return latest


#: A stuck reclaim entry has persisted past this, so no pass will clear it.
_RECLAIM_STUCK_AFTER_SECONDS = 24 * 3600


def _gib_text(value) -> str:
    """One decimal, through the retention kernel's single formatter."""
    import _lib_artifact_retention

    return _lib_artifact_retention.format_disk_bytes(value, digits=1)


def _int_or_none(value) -> "Optional[int]":
    """`int(value)` when the gather measured it, `None` when it did not.

    Coercing an unmeasured figure to zero is worse than leaving it out: a
    consumer reading `details.retainedBytes` would report nothing retained on
    an install holding gigabytes.
    """
    return None if value is None else int(value)


def _bound_phrase(rule: str, state: dict) -> str:
    """Name one unsatisfied retention bound the way an operator sets it.

    The FAIL summary used to render the byte budget for EVERY member of
    `unsatisfied_rules`, so a corpus blocked on the 30-day age bound printed
    "holds it over the 4096 MiB budget" while sitting well inside that budget.
    Each bound therefore names its own configured value, and degrades to a
    value-free phrase when the gather could not read it.
    """
    if rule == "max_age_seconds":
        seconds = state.get("max_age_seconds")
        days = None if seconds is None else max(int(seconds) // 86400, 0)
        return f"the {days}-day age bound" if days else "its age bound"
    if rule == "max_count_per_family":
        count = state.get("max_count_per_family")
        return (
            f"the {int(count)} per family count bound" if count
            else "its per-family count bound"
        )
    if rule == "max_total_bytes":
        budget = state.get("max_total_bytes")
        return (
            f"the {int(budget) // (1024 ** 2)} MiB budget" if budget
            else "its size budget"
        )
    if rule == "min_free_bytes":
        floor = state.get("min_free_bytes")
        return (
            f"the {int(floor) // (1024 ** 2)} MiB free-disk floor" if floor
            else "its free-disk floor"
        )
    return rule


def _bound_phrases(rules, state: dict) -> str:
    phrases = [_bound_phrase(rule, state) for rule in rules]
    if not phrases:
        return "its retention policy"
    if len(phrases) == 1:
        return phrases[0]
    return ", ".join(phrases[:-1]) + f" and {phrases[-1]}"


def _check_db_retained_artifacts(s: DoctorState) -> CheckResult:
    """Retained corruption evidence against the retention policy (#496 S6 §7.3).

    Owns retained bytes across quarantine, logs and the backup families;
    reclaimable bytes; protected bytes; free disk; the stuck-reclaim condition;
    and the malformed-policy condition.

    **The damage-shape floor is information, not a failure.** §3.6 excuses it
    from `unsatisfied_rules` precisely so this leg cannot FAIL over it: two of
    the maintainer's four damage shapes have exactly one example, so once those
    age past the bound a floor-driven FAIL would be permanent and no action
    would clear it. A FAIL an operator cannot resolve trains them to ignore
    doctor, which defeats F14 — the finding this leg exists to fix.

    **An unavailable scan WARNs; a `deep`-gated skip does not.** §7.5 already
    degrades a partial scan to `warn`, and a scan that produced nothing at all
    is strictly worse than one that produced part of the corpus, so it cannot
    be quieter. At `ok` the leg is skipped by `render_text` under `--quiet` and
    `doctor` exits 0, which removes the only visibility into the retained
    corpus and into a stuck reclaim record. A shallow gather is different: it
    did not try, and it says so, exactly as `db.integrity` does when
    `quick_check` did not run.
    """
    state = s.retained_artifacts or {"policy_status": "not-scanned"}
    if state.get("policy_status") == "unavailable":
        # ATTEMPTED and failed, which is what earns the WARN. An ABSENT field
        # is a state nothing populated — a shallow gather, or a DoctorState
        # assembled for one other leg — and it falls through to the
        # "not scanned" branch below instead, the same way `db.integrity`
        # reads an absent `quick_check`.
        reason = state.get("scan_error")
        return CheckResult(
            id="db.retained_artifacts", title="Retained evidence",
            severity="warn",
            summary=(
                f"retention scan unavailable ({reason})" if reason
                else "retention scan unavailable"
            ),
            remediation=(
                "Nothing is reporting the retained corpus while this persists. "
                "Run `cctally db prune` to scan it directly."
            ),
            details={"available": False, "scanned": False, "scanError": reason},
        )

    scanned = state.get("policy_status") not in ("not-scanned", "malformed")
    retained = _int_or_none(state.get("retained_bytes"))
    reclaimable = _int_or_none(state.get("reclaimable_bytes"))
    protected = _int_or_none(state.get("protected_bytes"))
    unsatisfied = list(state.get("unsatisfied_rules") or [])
    stuck = [
        record for record in (state.get("stuck_records") or [])
        if record.get("stuck")
    ]
    details = {
        "policyStatus": state.get("policy_status"),
        "policyReason": state.get("policy_reason"),
        "scanned": scanned,
        "retainedBytes": retained,
        "reclaimableBytes": reclaimable,
        "protectedBytes": protected,
        "protectedRoots": _int_or_none(state.get("protected_roots")),
        "roots": _int_or_none(state.get("roots")),
        "freeDiskBytes": state.get("free_disk_bytes"),
        "partialScan": bool(state.get("partial_scan")),
        "unsatisfiedRules": unsatisfied,
        "floorRetainedRoots": _int_or_none(state.get("floor_retained_roots")),
        "floorRetainedBytes": _int_or_none(state.get("floor_retained_bytes")),
        "stuckRecords": stuck,
    }

    if state.get("policy_status") == "malformed":
        return CheckResult(
            id="db.retained_artifacts", title="Retained evidence",
            severity="fail",
            summary=(
                "retention policy in config.json is malformed — automatic "
                "reclaim is off"
            ),
            remediation=(
                "Fix or remove the storage.artifact_retention block: "
                + str(state.get("policy_reason") or "see `cctally db prune`")
            ),
            details=details,
        )
    if unsatisfied:
        return CheckResult(
            id="db.retained_artifacts", title="Retained evidence",
            severity="fail",
            summary=(
                f"{_gib_text(retained)} retained; {_gib_text(protected)} "
                f"protected leaves {_bound_phrases(unsatisfied, state)} "
                "unsatisfied"
            ),
            remediation=(
                "Run `cctally db prune` to see which groups are protected and "
                "why; evidence cctally cannot classify is never deleted"
            ),
            details=details,
        )
    if stuck:
        record = stuck[0]
        members = ", ".join(record.get("memberIds") or []) or "an unnamed member"
        return CheckResult(
            id="db.retained_artifacts", title="Retained evidence",
            severity="warn",
            summary=(
                f"reclaim plan {record.get('planId')} has been stuck for "
                f"{_relative_age(record.get('ageSeconds')).replace(' ago', '')}"
                f" on {members}"
            ),
            remediation=(
                "No reclamation pass can decide this entry. Inspect the named "
                "member, then remove .reclaim-pending-"
                f"{record.get('planId')}.json from "
                "~/.local/share/cctally/ once nothing is pending on it"
            ),
            details=details,
        )
    if not scanned:
        # The `deep` gate (§7.5). The dashboard and TUI reach this gather every
        # rebuild, so the walk and the planner run only for the CLI. The two
        # conditions an operator must act on — a malformed policy and a stuck
        # reclaim record — are cheap and were decided above, so nothing
        # actionable is hidden by the skip.
        return CheckResult(
            id="db.retained_artifacts", title="Retained evidence",
            severity="ok",
            summary="not scanned (fast gather — run `cctally doctor`)",
            remediation=None, details=details,
        )
    if state.get("partial_scan"):
        return CheckResult(
            id="db.retained_artifacts", title="Retained evidence",
            severity="warn",
            summary=(
                f"{_gib_text(retained)} retained, from a partial scan — the "
                "walk stopped at its entry cap"
            ),
            remediation=(
                "Run `cctally db prune` to see the corpus; the figures here "
                "cover only part of it"
            ),
            details=details,
        )
    if reclaimable > 0:
        return CheckResult(
            id="db.retained_artifacts", title="Retained evidence",
            severity="warn",
            summary=(
                f"{_gib_text(retained)} retained, {_gib_text(reclaimable)} "
                f"reclaimable — over "
                f"{_bound_phrases(state.get('driving_rules') or (), state)}"
            ),
            remediation="Run `cctally db prune` to preview, `--yes` to apply.",
            details=details,
        )
    return CheckResult(
        id="db.retained_artifacts", title="Retained evidence", severity="ok",
        summary=f"{_gib_text(retained)} retained, within policy",
        remediation=None, details=details,
    )


# ── DB journal redesign §9 — append-only journal legs ────────────────────
# A monthly segment is MB-scale (§4.5), so a multi-MB unconsumed cursor gap
# means no ingest cycle has run for a long stretch. An auto-heal incident within
# a week is worth surfacing loudly (the DB corrupted and self-healed).
_JOURNAL_CURSOR_LAG_WARN_BYTES = 4 * 1024 * 1024
_JOURNAL_HEAL_RECENT_SECONDS = 7 * 24 * 3600


def _journal_unreadable_remediation(s: DoctorState) -> str:
    """K9K10-R6: the remediation for a journal doctor could not read. Fix
    round K12 (K11R-12): it names the resolved data directory (a dev
    checkout or `CCTALLY_DATA_DIR` is not the default path)."""
    journal = f"{str(s.app_dir or '').rstrip('/')}/journal/"
    return (f"Check the permissions of {journal} and the disk, then run "
            "`cctally doctor` again")


def _journal_scan_unavailable(check_id: str, title: str, s: DoctorState,
                              details: dict) -> CheckResult:
    """A deep-scan check the scan could not complete (K9K10-R6): WARN,
    unavailable, with the cause."""
    return CheckResult(
        id=check_id, title=title, severity="warn",
        summary=f"unavailable ({s.journal_scan_error})",
        remediation=_journal_unreadable_remediation(s),
        details={**details, "scanned": True, "available": False,
                 "error": s.journal_scan_error},
    )


def _check_journal_presence(s: DoctorState) -> CheckResult:
    """The journal directory exists and is appendable. A pre-cutover (legacy)
    install has NO journal yet — that is INFO (OK), never a FAIL."""
    if not s.journal_present:
        return CheckResult(
            id="journal.presence", title="Journal", severity="ok",
            summary="no journal (pre-cutover install)", remediation=None,
            details={"present": False},
        )
    details = {"present": True, "appendable": s.journal_appendable,
               "segments": s.journal_segment_count}
    if s.journal_listing_error:
        return CheckResult(
            id="journal.presence", title="Journal", severity="warn",
            summary=(f"segment listing unavailable "
                     f"({s.journal_listing_error})"),
            remediation=_journal_unreadable_remediation(s),
            details={**details, "segments": None,
                     "listingError": s.journal_listing_error},
        )
    if s.journal_appendable is False:
        return CheckResult(
            id="journal.presence", title="Journal", severity="warn",
            summary="journal directory not writable",
            remediation="Fix permissions on ~/.local/share/cctally/journal/",
            details=details,
        )
    return CheckResult(
        id="journal.presence", title="Journal", severity="ok",
        summary=f"{s.journal_segment_count} segment(s), writable",
        remediation=None, details=details,
    )


def _check_journal_integrity(s: DoctorState) -> CheckResult:
    """Mid-file malformed lines are external damage (WARN); a torn final line is
    a known crash artifact healed by the next append (INFO). The scan is
    deep-gated — a None count means "not scanned", always OK."""
    if not s.journal_present:
        return CheckResult(
            id="journal.integrity", title="Journal integrity", severity="ok",
            summary="no journal", remediation=None, details={"present": False},
        )
    if s.journal_scan_error:
        return _journal_scan_unavailable(
            "journal.integrity", "Journal integrity", s, {})
    if s.journal_malformed_count is None:
        return CheckResult(
            id="journal.integrity", title="Journal integrity", severity="ok",
            summary="not scanned", remediation=None, details={"scanned": False},
        )
    torn = s.journal_torn_tail_count or 0
    details = {"malformed": s.journal_malformed_count, "torn_tail": torn}
    if s.journal_malformed_count > 0:
        return CheckResult(
            id="journal.integrity", title="Journal integrity", severity="warn",
            summary=f"{s.journal_malformed_count} malformed line(s)",
            remediation=("External damage to a journal segment — inspect "
                         "~/.local/share/cctally/journal/ (every other line stays "
                         "parseable; the ingester skips + counts the bad ones)"),
            details=details,
        )
    if torn > 0:
        return CheckResult(
            id="journal.integrity", title="Journal integrity", severity="ok",
            summary=f"{torn} torn tail (heals on next append)",
            remediation=None, details=details,
        )
    return CheckResult(
        id="journal.integrity", title="Journal integrity", severity="ok",
        summary="no malformed lines", remediation=None, details=details,
    )


def _check_journal_index_freshness(s: DoctorState) -> CheckResult:
    """The stats index cursor vs. the journal high-water. A large unconsumed gap
    → WARN; a small gap or caught-up cursor → OK (with the gap shown)."""
    refused = _refused_dependency(s, "stats.db",
                                  stats_read="journal_cursor")
    if refused is not None:
        return _refused_dependency_result(
            "journal.index_freshness", "Journal index", refused)
    if s.journal_prefix_unverified and not s.journal_cursor_invalid:
        return CheckResult(
            id="journal.index_freshness", title="Journal index", severity="warn",
            summary="the indexed journal prefix could not be verified",
            remediation=("Retry after the next usage recording triggers automatic "
                         "recovery. If the warning persists, check the journal files."),
            details={"lag_bytes": s.journal_cursor_lag_bytes,
                     "hw_segment": s.journal_hw_segment,
                     "cursor_segment": s.journal_cursor_segment,
                     "prefix_unverified": True},
        )
    if not s.journal_present or s.journal_cursor_lag_bytes is None:
        return CheckResult(
            id="journal.index_freshness", title="Journal index", severity="ok",
            summary="no cursor yet", remediation=None,
            details={"lag_bytes": None},
        )
    lag = s.journal_cursor_lag_bytes
    details = {"lag_bytes": lag, "hw_segment": s.journal_hw_segment,
               "cursor_segment": s.journal_cursor_segment,
               "warn_bytes": _JOURNAL_CURSOR_LAG_WARN_BYTES}
    if s.journal_cursor_invalid:
        # #946: lag is computed from the safe applied cursor, and this one is
        # not safe, so no amount of lag here means "caught up".
        details["cursor_invalid"] = True
        return CheckResult(
            id="journal.index_freshness", title="Journal index", severity="warn",
            summary="index cursor is not at a journal line boundary",
            remediation=("Retry after the next usage recording triggers automatic "
                         "recovery." if s.journal_prefix_unverified
                         else "Run `cctally db rebuild --db stats`"),
            details=details,
        )
    if lag == 0:
        return CheckResult(
            id="journal.index_freshness", title="Journal index", severity="ok",
            summary="index caught up", remediation=None, details=details,
        )
    if lag > _JOURNAL_CURSOR_LAG_WARN_BYTES:
        return CheckResult(
            id="journal.index_freshness", title="Journal index", severity="warn",
            summary=f"index {lag:,} bytes behind journal",
            remediation=("Run any cctally command (or `cctally db rebuild --db "
                         "stats`) — the ingester consumes the backlog"),
            details=details,
        )
    return CheckResult(
        id="journal.index_freshness", title="Journal index", severity="ok",
        summary=f"index {lag:,} bytes behind (within threshold)",
        remediation=None, details=details,
    )


#: A damage token of the literal `none` is not a shape (§3.4), so two of them
#: are not a recurrence. Eleven of the 29 tokens on the maintainer's store
#: carry this value, which is why the exclusion is load-bearing rather than
#: defensive.
_NON_SHAPE_TOKEN = "none"

#: Three detections inside the window, the same threshold
#: `stats_heal_recurrence` already escalates on
#: (`bin/_cctally_store.py:2275-2276`).
_JOURNAL_HEAL_RECURRENCE_THRESHOLD = 3


def _relative_age(age_s) -> str:
    """`45m ago` / `3h ago` / `2d ago`.

    `age_s // 86400` rendered every sub-day incident as "0d ago", which is the
    exact wording an operator reads as "nothing happened today".
    """
    if age_s is None:
        return "age unknown"
    age_s = int(age_s)
    if age_s < 3600:
        return f"{max(age_s // 60, 0)}m ago"
    if age_s < 86400:
        return f"{age_s // 3600}h ago"
    return f"{age_s // 86400}d ago"


def _check_journal_auto_heal(s: DoctorState) -> CheckResult:
    """Auto-heal incidents and their recurrence (#496 S6 §7.2).

    Identity rules, because the gather enumerates two different artifacts: an
    INCIDENT is a quarantine directory and nothing else, a DETECTION is a
    heal-ring entry keyed by `healId`, and a forensics bundle is linked
    evidence that is neither. Without the join rule a directory and the bundle
    written moments before it would count as two incidents.

    `ok` when there is no incident and no detection; `warn` for a single
    historical incident or non-recurring detections; `fail` on at least three
    detections in seven days, or the same non-`none` damage shape in two
    distinct incidents within seven days.
    """
    raw_incidents = s.journal_heal_incidents or []
    incidents = [
        item for item in raw_incidents if item.get("kind") == "quarantine"
    ]
    detections = {
        item.get("heal_id"): item for item in (s.journal_heal_detections or [])
    }
    recent_detections = [
        item for item in detections.values()
        if item.get("age_s") is not None
        and item["age_s"] <= _JOURNAL_HEAL_RECENT_SECONDS
    ]

    shape_counts: "dict[str, int]" = {}
    for incident in incidents:
        shape = incident.get("shape")
        if not isinstance(shape, str) or not shape or shape == _NON_SHAPE_TOKEN:
            continue
        age_s = incident.get("age_s")
        if age_s is None or age_s > _JOURNAL_HEAL_RECENT_SECONDS:
            continue
        shape_counts[shape] = shape_counts.get(shape, 0) + 1
    repeated = sorted(
        (shape for shape, count in shape_counts.items() if count >= 2),
        key=lambda shape: (-shape_counts[shape], shape),
    )

    window_days = int(_JOURNAL_HEAL_RECENT_SECONDS // 86400)
    latest = incidents[0] if incidents else None
    details = {
        "incidents": len(incidents),
        "detections": len(detections),
        "recentDetections": len(recent_detections),
        "windowDays": window_days,
        "repeatedShapes": repeated,
        "latest": latest,
    }

    if not incidents and not detections:
        return CheckResult(
            id="journal.auto_heal", title="Auto-heal", severity="ok",
            summary="no auto-heal incidents", remediation=None,
            details=details,
        )

    count = (
        f"{len(incidents)} incident{'' if len(incidents) == 1 else 's'}"
        if incidents else
        f"{len(detections)} detection{'' if len(detections) == 1 else 's'}"
    )
    when = _relative_age(latest.get("age_s")) if latest else None
    head = f"{count}, {when}" if when else count

    if len(recent_detections) >= _JOURNAL_HEAL_RECURRENCE_THRESHOLD:
        return CheckResult(
            id="journal.auto_heal", title="Auto-heal", severity="fail",
            summary=(
                f"{len(recent_detections)} heals in {window_days}d — recurring"
                + (
                    f"; shape {repeated[0]} seen {shape_counts[repeated[0]]}x"
                    if repeated else ""
                )
            ),
            remediation=(
                "A DB has corrupted repeatedly — report the bundles in "
                "~/.local/share/cctally/logs/ and the events in "
                "logs/stats-heal-events.json"
            ),
            details=details,
        )
    if repeated:
        return CheckResult(
            id="journal.auto_heal", title="Auto-heal", severity="fail",
            summary=(
                f"{head}; the same damage shape {repeated[0]} appears in "
                f"{shape_counts[repeated[0]]} incidents within {window_days}d"
            ),
            remediation=(
                "The same damage is recurring — report the manifests in "
                "~/.local/share/cctally/quarantine/"
            ),
            details=details,
        )
    return CheckResult(
        id="journal.auto_heal", title="Auto-heal", severity="warn",
        summary=f"{head}; no recurrence in {window_days}d",
        remediation=(
            "A DB corrupted and self-healed — inspect the forensics bundle in "
            "~/.local/share/cctally/logs/"
        ),
        details=details,
    )


#: A guard entry inside this window is actionable; older ones are history.
_WRITER_GUARD_RECENT_SECONDS = 7 * 24 * 3600


def _check_journal_writer_guard(s: DoctorState) -> CheckResult:
    """Unsanctioned stats.db writes recorded by the #386 authorizer (spec §6.4).

    On a dev checkout the guard RAISES, so a violation is loud at the call site.
    On an installed build it appends one throttled line to
    `logs/stats-writer-guard.log` and lets the write through — deliberately, so
    the guard can never break a user's command. This leg is therefore the ONLY
    surface such a violation reaches in the field.

    INFO when the log is absent or empty (the normal state — an absent log is
    not a failure), WARN when it holds entries newer than 7 days.
    """
    guard = s.journal_writer_guard
    if not guard or not guard.get("entries"):
        return CheckResult(
            id="journal.writer_guard", title="Stats writer guard", severity="ok",
            summary="no unsanctioned stats.db writes recorded", remediation=None,
            details={"entries": 0},
        )
    entries = int(guard.get("entries") or 0)
    age_s = guard.get("newest_age_s")
    path = guard.get("path")
    details = {
        "entries": entries,
        "newestAgeS": age_s,
        "path": path,
        "sample": guard.get("sample"),
    }
    if age_s is not None and age_s <= _WRITER_GUARD_RECENT_SECONDS:
        return CheckResult(
            id="journal.writer_guard", title="Stats writer guard", severity="warn",
            summary=(
                f"{entries} unsanctioned stats.db write(s) recorded, newest "
                f"{age_s // 3600}h ago"
            ),
            remediation=(
                "A code path wrote stats.db outside the ingest cycle and outside "
                f"the maintenance lock (#386). Inspect {path} and report it — "
                "the write was allowed through, so no data was lost."
            ),
            details=details,
        )
    return CheckResult(
        id="journal.writer_guard", title="Stats writer guard", severity="ok",
        summary=f"{entries} unsanctioned write(s), none recent", remediation=None,
        details=details,
    )


# #374: the families `db rederive` owns. A quarantined group outside this set
# (a retained `qaa:` state stream, or an unknown prefix from a newer binary) is
# still reported, but `db rederive` is the WRONG remedy for it and the leg must
# not promise one it cannot deliver.
_REDERIVABLE_CONFLICT_PREFIXES = (
    "sa:", "wcs:", "wce:", "wr:", "fhc:", "fhbc:", "pm:", "fhm:",
    "bm:", "bm2:", "pjm:", "pjm2:", "pbm:", "pbm2:",
)


def _check_journal_conflicts(s: DoctorState) -> CheckResult:
    """Divergent same-revision EVENT groups quarantined behind a provisional
    winner (#374). WARN — never FAIL: the index is complete and usable, we
    simply refuse to assert that a guessed winner is authoritative.

    Emitted only when selection COMPLETES. When the shared selector raised a
    structural violation there is no conflicts result to report, so this leg
    reports itself unavailable and `journal.protocol` carries the FAIL."""
    if s.journal_protocol_error:
        return CheckResult(
            id="journal.conflicts", title="Journal conflicts", severity="ok",
            summary="unavailable (structural protocol violation)",
            remediation=None,
            details={"scanned": True, "available": False, "conflicts": None},
        )
    if s.journal_scan_error:
        return _journal_scan_unavailable(
            "journal.conflicts", "Journal conflicts", s, {"conflicts": None})
    if s.journal_conflicts is None:
        return CheckResult(
            id="journal.conflicts", title="Journal conflicts", severity="ok",
            summary="not scanned", remediation=None,
            details={"scanned": False, "available": None, "conflicts": None},
        )
    conflicts = list(s.journal_conflicts)
    if not conflicts:
        return CheckResult(
            id="journal.conflicts", title="Journal conflicts", severity="ok",
            summary="no quarantined events", remediation=None,
            details={"scanned": True, "available": True, "conflicts": []},
        )
    details = {"scanned": True, "available": True, "conflicts": conflicts}
    rederivable = [
        c for c in conflicts
        if str(c.get("eventId") or "").startswith(_REDERIVABLE_CONFLICT_PREFIXES)
    ]
    if rederivable:
        remediation = (
            "Run `cctally db rederive --family claude-usage` to supersede the "
            "quarantined group(s) at the next revision; until then the index "
            "uses the first-written variant"
        )
    else:
        remediation = (
            "These groups are outside the claude-usage rederive family — the "
            "index uses the first-written variant; report the event ids if the "
            "affected data looks wrong"
        )
    return CheckResult(
        id="journal.conflicts", title="Journal conflicts", severity="warn",
        summary=(f"{len(conflicts)} quarantined same-revision group(s) "
                 "behind a provisional winner"),
        remediation=remediation, details=details,
    )


def _check_journal_legacy_writer(s: DoctorState) -> CheckResult:
    """#825/#832 (spec section 8, F9, operator Q4): records an older cctally
    process wrote after the account-bound cutover are excluded from current
    accounting. WARN while the latest excluded population was first observed
    under seven days ago; OK with a historical note after seven quiet days.
    Never asserts that an old writer is alive, and never reports a missing
    summary as zero. An incomplete legacy spool inventory is also a WARN,
    independently of the excluded-record count (spec revision 5, section
    8; `_with_legacy_spool_inventory`)."""
    result = _legacy_writer_count_result(s)
    inventory = (s.legacy_writer or {}).get("legacySpoolInventory")
    if not inventory or inventory.get("available", False):
        return result
    return _with_legacy_spool_inventory(result, inventory)


def _with_legacy_spool_inventory(result: CheckResult,
                                 inventory: dict) -> CheckResult:
    """Spec revision 5 (section 8): an incomplete legacy spool inventory is a
    WARN independently of the excluded-record count. It names the path, the
    failed operation and the error, never claims an old writer exists, and
    says detection is paused only when the validated index holds the
    durable `inventory-incomplete` marker. An inventory that failed for any
    other reason (fix round K12, K11R-13) names no file: it is reported
    unavailable with its cause."""
    if inventory.get("unavailableCause") and not inventory.get("path"):
        return _with_unavailable_spool_inventory(
            result, inventory, inventory["unavailableCause"])
    text = LEGACY_SPOOL_INVENTORY_TEXT.format(
        path=inventory.get("path"), operation=inventory.get("operation"),
        error=inventory.get("error"))
    if inventory.get("paused"):
        text += " " + LEGACY_SPOOL_INVENTORY_PAUSED_TEXT
    note = "legacy status-line inventory unavailable"
    if result.severity == "warn":
        summary = f"{result.summary}; {note}"
        remediation = (f"{result.remediation} {text}" if result.remediation
                       else text)
    else:
        summary = (f"{note} ({inventory.get('operation')} "
                   f"{inventory.get('path')}: {inventory.get('error')})")
        remediation = text
    return CheckResult(
        id=result.id, title=result.title, severity="warn", summary=summary,
        remediation=remediation,
        details={**(result.details or {}),
                 "legacySpoolInventory": dict(inventory)},
    )


def _with_unavailable_spool_inventory(result: CheckResult, inventory: dict,
                                      cause: str) -> CheckResult:
    """`_with_legacy_spool_inventory` for an inventory that names no file:
    a WARN, "legacy status-line inventory unavailable ({cause})", which keeps
    the excluded-record half's own summary and remediation."""
    note = f"legacy status-line inventory unavailable ({cause})"
    if result.severity == "warn":
        summary, remediation = f"{result.summary}; {note}", result.remediation
    else:
        summary, remediation = note, None
    return CheckResult(
        id=result.id, title=result.title, severity="warn", summary=summary,
        remediation=remediation,
        details={**(result.details or {}),
                 "legacySpoolInventory": dict(inventory)},
    )


def _legacy_writer_count_result(s: DoctorState) -> CheckResult:
    """The excluded-record half of `journal.legacy_writer`."""
    import _lib_legacy_writer_evidence as _lw

    data = s.legacy_writer
    if data and data.get("unavailableCause"):
        # K9K10-R6/R11: the deep recomputation could not complete. The count
        # is unavailable — never zero, never the stale summary.
        return CheckResult(
            id="journal.legacy_writer", title="Legacy writer",
            severity="warn",
            summary=f"unavailable ({data['unavailableCause']})",
            remediation=_journal_unreadable_remediation(s),
            details={"available": False,
                     "unavailableCause": data["unavailableCause"]},
        )
    if not data or not data.get("available"):
        # No current summary (for example an older process republished its
        # own epoch). The durable sidecar alone still proves an excluded
        # population and when it was first observed, so it decides the leg;
        # without one the leg is unavailable, never zero.
        sidecar = _lw.from_document((data or {}).get("evidence"))
        if sidecar is None or sidecar.excluded_count <= 0:
            refused = _refused_dependency(s, "stats.db",
                                          stats_read="legacy_writer")
            if refused is not None:
                return _refused_dependency_result(
                    "journal.legacy_writer", "Legacy writer", refused)
            return CheckResult(
                id="journal.legacy_writer", title="Legacy writer",
                severity="ok",
                summary="unavailable (no current admission summary)",
                remediation=None,
                details={"available": False},
            )
        verdict = _lw.classify(sidecar, excluded_count=sidecar.excluded_count,
                               now=s.now_utc)
        return _legacy_writer_verdict_result(
            verdict, count=sidecar.excluded_count,
            details={"available": False, "source": "evidence-sidecar",
                     "cutoverId": sidecar.cutover_id,
                     "excludedCount": sidecar.excluded_count,
                     "state": verdict.state,
                     "lastSeenAt": verdict.last_seen_at})
    cutover_id = data.get("cutoverId")
    count = int(data.get("excludedCount") or 0)
    if cutover_id is None:
        return CheckResult(
            id="journal.legacy_writer", title="Legacy writer", severity="ok",
            summary="no account-bound cutover yet", remediation=None,
            details={"available": True, "cutoverId": None,
                     "excludedCount": count, "state": "none",
                     "lastSeenAt": None},
        )
    # A missing or stale sidecar reads as "first observed now", which can only
    # lengthen a warning (spec section 8).
    evidence = _lw.observe(
        _lw.from_document(data.get("evidence")), cutover_id=cutover_id,
        excluded_count=count, coordinate_digest=data.get("coordinateDigest"),
        now=s.now_utc)
    verdict = _lw.classify(evidence, excluded_count=count, now=s.now_utc)
    details = {"available": True, "cutoverId": cutover_id,
               "excludedCount": count, "state": verdict.state,
               "lastSeenAt": verdict.last_seen_at}
    if verdict.state == "none":
        return CheckResult(
            id="journal.legacy_writer", title="Legacy writer", severity="ok",
            summary="no legacy writes since the account-bound cutover",
            remediation=None, details=details,
        )
    return _legacy_writer_verdict_result(verdict, count=count, details=details)


def _legacy_writer_verdict_result(verdict, *, count: int,
                                  details: dict) -> CheckResult:
    """The WARN (recent) or historical OK (quiet) result in the approved
    spec-section-8 content: the count, the last-seen time and the remedy."""
    import _lib_legacy_writer_evidence as _lw

    if verdict.state == "recent":
        return CheckResult(
            id="journal.legacy_writer", title="Legacy writer", severity="warn",
            summary=(f"{count} record(s) an older cctally process wrote after "
                     "the upgrade were excluded from accounting (last seen "
                     f"{verdict.last_seen_at})"),
            remediation=_lw.REMEDY, details=details,
        )
    return CheckResult(
        id="journal.legacy_writer", title="Legacy writer", severity="ok",
        summary=(f"no legacy writes in the last {_lw.QUIET_DAYS} days "
                 f"({count} excluded in total, last seen "
                 f"{verdict.last_seen_at})"),
        remediation=None, details=details,
    )


#: Spec revision 5 (section 8), operator-owned wording, verbatim: an
#: incomplete legacy spool inventory. #948 (spec 7.3, operator-approved
#: 2026-11-01): the sentence added while the validated index shows the
#: inventory episode open.
LEGACY_SPOOL_INVENTORY_TEXT = (
    "cctally cannot read {path} ({operation}: {error}), one of the "
    "status-line files an older cctally release used. Until it can, cctally "
    "cannot tell whether an older process changed it. Check the file's "
    "permissions and the disk.")
LEGACY_SPOOL_INVENTORY_PAUSED_TEXT = (
    "Automatic credit and reset detection is paused because of this. Once "
    "the file is readable again it resumes on its own (see "
    "`accounting.outcome_quarantine`); usage recording continues.")


#: #948 (spec 7.3; operator decision D6, 2026-11-01: "Per-limit detail",
#: "Note for 7 days"), verbatim. One paused account: the sentence, with the
#: cause clause of its trigger, then one line per limit.
OUTCOME_QUARANTINE_PAUSED_TEXT = (
    "Automatic credit, early-reset and status-line drop detection is paused "
    "for {account} since {time} because {reason}. It resumes on its own, "
    "separately for each limit. Usage recording continues; no command is "
    "needed. If your usage was reset in place meanwhile, you can record it "
    "with `cctally record-credit`.")
OUTCOME_QUARANTINE_PAUSE_REASONS = {
    "legacy-spool-activity": (
        "an older cctally process wrote status-line data after the upgrade"),
    "inventory-incomplete": (
        "cctally could not read the status-line files an older cctally "
        "release used"),
    "excluded-write": "an older cctally process wrote data after the upgrade",
}
#: The OK note for seven days after an account's last limit recovered.
OUTCOME_QUARANTINE_RECOVERED_TEXT = (
    "Automatic detection resumed for {account} on {time} after a pause "
    "{reason}.")
OUTCOME_QUARANTINE_RECOVERED_REASONS = {
    "inventory-incomplete": (
        "while cctally could not read the status-line files an older cctally "
        "release used"),
}
OUTCOME_QUARANTINE_RECOVERED_REASON = "caused by an older cctally process"
#: The per-limit lines: limit name, then its state.
OUTCOME_QUARANTINE_LIMITS = (("fiveHour", "five-hour"), ("sevenDay", "weekly"))
OUTCOME_QUARANTINE_RESUMED_LINE = "{limit}: resumed {time}"
OUTCOME_QUARANTINE_WAITING_LINES = {
    "inventory": "{limit}: paused - waiting until cctally can read {path}",
    "expiry": "{limit}: paused - waiting for an automatic usage refresh",
    "usage-refresh": "{limit}: paused - waiting for an automatic usage refresh",
}
OUTCOME_QUARANTINE_FRESH_PERIOD_LINES = {
    "fiveHour": "{limit}: paused - waiting for the next five-hour window",
    "sevenDay": "{limit}: paused - waiting for the next weekly period",
}
OUTCOME_QUARANTINE_NOT_BEFORE = {
    "fiveHour": " (not before {time})",
    "sevenDay": " (not before {date})",
}
#: How long an account's recovered note stays on the OK result (spec 7.2).
OUTCOME_QUARANTINE_NOTE_DAYS = 7


def _quarantine_instant(text) -> "Optional[dt.datetime]":
    if not text:
        return None
    try:
        value = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _quarantine_time(text) -> str:
    value = _quarantine_instant(text)
    return _iso_z(value) if value is not None else "an unknown time"


def _outcome_quarantine_limit_line(axis: str, limit: str, doc: dict, *,
                                   now: dt.datetime,
                                   inventory_path: "Optional[str]") -> str:
    if doc.get("state") != "paused":
        return OUTCOME_QUARANTINE_RESUMED_LINE.format(
            limit=limit, time=_quarantine_time(doc.get("recoveredAt")))
    waiting = doc.get("waitingFor")
    if waiting in OUTCOME_QUARANTINE_WAITING_LINES:
        return OUTCOME_QUARANTINE_WAITING_LINES[waiting].format(
            limit=limit, path=inventory_path or "the status-line files")
    line = OUTCOME_QUARANTINE_FRESH_PERIOD_LINES[axis].format(limit=limit)
    bound = _quarantine_instant(doc.get("notBefore"))
    if bound is not None and bound > now:
        # Spec 7.1: never an estimate, omitted when null or already past.
        line += OUTCOME_QUARANTINE_NOT_BEFORE[axis].format(
            time=_iso_z(bound), date=bound.astimezone(dt.timezone.utc).date().isoformat())
    return line


def _outcome_quarantine_paused(row: dict) -> bool:
    return any((row.get("axes") or {}).get(axis, {}).get("state") == "paused"
               for axis, _limit in OUTCOME_QUARANTINE_LIMITS)


def _outcome_quarantine_recovered_at(row: dict) -> "Optional[dt.datetime]":
    """When the account's last limit recovered, or None while one is paused
    or none recovered."""
    if _outcome_quarantine_paused(row):
        return None
    instants = [_quarantine_instant(doc.get("recoveredAt"))
                for doc in (row.get("axes") or {}).values()]
    instants = [value for value in instants if value is not None]
    return max(instants) if instants else None


def _outcome_quarantine_message(row: dict, *, now: dt.datetime,
                                inventory_path: "Optional[str]" = None
                                ) -> "Optional[str]":
    """One account's operator-approved text (spec 7.3): the paused sentence
    and its per-limit lines while any limit is paused; the recovered note
    for seven days after its last limit recovered; else None."""
    label = row.get("accountLabel") or row.get("account")
    cause = row.get("cause")
    axes = row.get("axes") or {}
    if _outcome_quarantine_paused(row):
        since = [doc.get("since") for doc in axes.values()
                 if doc.get("state") == "paused" and doc.get("since")]
        since_at = min((v for v in (_quarantine_instant(t) for t in since)
                        if v is not None), default=None)
        text = OUTCOME_QUARANTINE_PAUSED_TEXT.format(
            account=label,
            time=_iso_z(since_at) if since_at is not None else "an unknown time",
            reason=OUTCOME_QUARANTINE_PAUSE_REASONS.get(
                cause, OUTCOME_QUARANTINE_PAUSE_REASONS["legacy-spool-activity"]))
        lines = [_outcome_quarantine_limit_line(
                     axis, limit, axes.get(axis) or {}, now=now,
                     inventory_path=inventory_path)
                 for axis, limit in OUTCOME_QUARANTINE_LIMITS]
        return "\n".join([text] + lines)
    recovered = _outcome_quarantine_recovered_at(row)
    if recovered is None or now - recovered >= dt.timedelta(
            days=OUTCOME_QUARANTINE_NOTE_DAYS):
        return None
    return OUTCOME_QUARANTINE_RECOVERED_TEXT.format(
        account=label, time=_iso_z(recovered),
        reason=OUTCOME_QUARANTINE_RECOVERED_REASONS.get(
            cause, OUTCOME_QUARANTINE_RECOVERED_REASON))


#: #948 review F7: doctor lists an outcome-quarantine account only when it
#: was seen in use (a reading or a registry observation) within this many
#: days (operator decision 2026-11-02).
_OUTCOME_QUARANTINE_ACTIVE_DAYS = 7


def _parse_iso_utc(text: "str | None") -> "dt.datetime | None":
    if not text:
        return None
    try:
        moment = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)


def _check_accounting_outcome_quarantine(s: DoctorState) -> CheckResult:
    """#948 (spec 7): automatic outcomes and status-line drop detection are
    paused per account and per limit after a post-upgrade legacy write, a
    legacy spool change or an unreadable legacy spool, and each limit
    resumes on its own. WARN while any limit of any account is paused,
    naming per limit what it waits for; OK otherwise, carrying the recovered
    note for seven days after an account's last limit recovered; unavailable
    — WARN, never OK — on an unavailable or unvalidated index. Separate from
    `journal.legacy_writer`. Never estimates when recovery will happen: a
    "not before" bound is a guaranteed lower bound, omitted when null or
    past. ``details.inventoryEpisode`` names the latest inventory episode.
    An account idle for seven days is not listed (operator decision F7)."""
    data = s.outcome_quarantine
    title = "Outcome quarantine"
    if not data or not data.get("available"):
        refused = _refused_dependency(s, "stats.db",
                                      stats_read="outcome_quarantine")
        if refused is not None:
            return _refused_dependency_result(
                "accounting.outcome_quarantine", title, refused)
        return CheckResult(
            id="accounting.outcome_quarantine", title=title, severity="warn",
            summary="unavailable (no validated stats index)",
            remediation=("Run any cctally command to bring the stats index "
                         "up to date, then run `cctally doctor` again."),
            details={"available": False, "accounts": []},
        )
    now = s.now_utc or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    # Operator decision F7 (2026-11-02, "Hide after 7 idle days"): an account
    # not seen in use in the last seven days is left out. Its limits stay
    # paused and resume on their own once it is used again, when it is
    # listed again; leaving it in would keep this leg WARN indefinitely.
    active_since = now - dt.timedelta(days=_OUTCOME_QUARANTINE_ACTIVE_DAYS)
    rows = []
    for row in data.get("accounts") or []:
        last_seen = _parse_iso_utc(row.get("lastSeenAt"))
        if last_seen is None or last_seen < active_since:
            continue
        rows.append({**row, "message": _outcome_quarantine_message(
            row, now=now, inventory_path=data.get("inventoryPath"))})
    details = {"available": True, "triggered": bool(data.get("triggered")),
               "accounts": rows}
    if details["triggered"]:
        # Spec 7.1: the trigger's cause and the latest inventory episode
        # (`inventoryEpisode` replaces `unresolvedSpoolMarkers`).
        details.update(cause=data.get("cause"),
                       inventoryEpisode=data.get("inventoryEpisode"))
    paused = [row for row in rows if _outcome_quarantine_paused(row)]
    if paused:
        return CheckResult(
            id="accounting.outcome_quarantine", title=title, severity="warn",
            summary=f"automatic outcomes paused for {len(paused)} account(s)",
            remediation="\n".join(row["message"] for row in paused),
            details=details,
        )
    notes = [row["message"] for row in rows if row.get("message")]
    if notes:
        summary = f"automatic detection resumed for {len(notes)} account(s)"
    elif data.get("triggered"):
        summary = "no account is quarantined"
    else:
        summary = "no legacy write or spool change since the upgrade"
    return CheckResult(
        id="accounting.outcome_quarantine", title=title, severity="ok",
        summary=summary, remediation="\n".join(notes) or None,
        details=details, remediation_on_ok=True,
    )


def _check_journal_protocol(s: DoctorState) -> CheckResult:
    """Report selector failure or whole-batch tainting without false health."""
    if (
        not s.journal_protocol_error
        and s.journal_protocol_violations is None
        and s.journal_protocol_acknowledged is None
    ):
        refused = _refused_dependency(s, "stats.db",
                                      stats_read="journal_protocol")
        if refused is not None:
            return _refused_dependency_result(
                "journal.protocol", "Journal protocol", refused)
        return CheckResult(
            id="journal.protocol", title="Journal protocol", severity="ok",
            summary="not scanned", remediation=None,
            details={
                "scanned": False,
                "error": None,
                "violations": None,
            },
        )
    violations = list(s.journal_protocol_violations or [])
    acknowledged = list(s.journal_protocol_acknowledged or [])
    if not s.journal_protocol_error and not violations and not acknowledged:
        return CheckResult(
            id="journal.protocol", title="Journal protocol", severity="ok",
            summary="no protocol violations", remediation=None,
            details={
                "scanned": True,
                "error": None,
                "violations": [],
            },
        )
    if violations:
        batch_kinds = [
            f"{item.get('batchId')}: {item.get('kind')}"
            for item in violations[:10]
        ]
        selected = violations[:10]
        apply_command = "cctally db journal-repair " + " ".join(
            f"--violation {item.get('fingerprint')}"
            for item in selected
        ) + " --yes"
        return CheckResult(
            id="journal.protocol", title="Journal protocol", severity="fail",
            summary=(
                f"{len(violations)} structural violation(s); index rebuilt "
                "with tainted correction batches omitted"
            ),
            remediation=(
                "The index is usable, but the named correction batches were "
                "omitted. Preview with `cctally db journal-repair`, then apply "
                f"the exact current selection with `{apply_command}`. Do not "
                "edit journal segments by hand"
            ),
            details={
                "scanned": True,
                "error": None,
                "violations": violations,
                "sample": batch_kinds,
                "previewCommand": "cctally db journal-repair",
                "applyCommand": apply_command,
                **(
                    {"acknowledgedViolations": acknowledged}
                    if acknowledged else {}
                ),
            },
        )
    if acknowledged:
        return CheckResult(
            id="journal.protocol", title="Journal protocol", severity="warn",
            summary=(
                f"{len(acknowledged)} acknowledged structural violation(s); "
                "tainted correction batches remain omitted"
            ),
            remediation=(
                "The operator audit is durable and the index is usable. The "
                "named correction batches remain omitted; inspect the audit "
                "details before relying on the affected history"
            ),
            details={
                "scanned": True,
                "error": None,
                "violations": [],
                "acknowledgedViolations": acknowledged,
                "sample": [
                    f"{item.get('batchId')}: {item.get('kind')}"
                    for item in acknowledged[:10]
                ],
                "previewCommand": "cctally db journal-repair",
                "applyCommand": None,
            },
        )
    return CheckResult(
        id="journal.protocol", title="Journal protocol", severity="fail",
        summary="journal selector failed before rebuild",
        remediation=(
            "A journal record is invalid outside the recoverable structural "
            "batch classes. Capture the journal segments and open an issue"
        ),
        details={
            "scanned": True,
            "error": str(s.journal_protocol_error),
            "violations": None,
        },
    )


def _check_journal_quota_projection(s: DoctorState) -> CheckResult:
    """Report a published stats generation whose quota projection is incomplete
    (#496 S5b §4.7).

    The flag is set by a rebuild whose Codex quota cache recovery stopped short,
    and only two things clear it: a reconciliation armed by `cctally cache-sync`
    or the dashboard server, or a later rebuild whose coverage came back
    complete. No ingest path clears it, so it can stay set indefinitely while
    every quota-projection read is refused — and every consumer surface renders
    that refusal as absent or stale data. Nothing else reported it, which is why
    this leg exists.

    WARN rather than FAIL: the index is valid, the remedy is one ordinary
    command, and no data is lost. This check is read-only and never reconciles.
    """
    incomplete = s.stats_quota_projection_incomplete
    details = {"incomplete": incomplete}
    if incomplete is True:
        return CheckResult(
            id="journal.quota_projection", title="Quota projection",
            severity="warn",
            summary="incomplete — quota projection reads are refused",
            remediation=(
                "Run `cctally cache-sync` to reconcile the quota projection "
                "against the journal"
            ),
            details=details,
        )
    if incomplete is False:
        return CheckResult(
            id="journal.quota_projection", title="Quota projection",
            severity="ok", summary="complete", remediation=None,
            details=details,
        )
    refused = _refused_dependency(s, "stats.db",
                                  stats_read="quota_projection")
    if refused is not None:
        return _refused_dependency_result(
            "journal.quota_projection", "Quota projection", refused)
    return CheckResult(
        id="journal.quota_projection", title="Quota projection",
        severity="ok", summary="not applicable", remediation=None,
        details=details,
    )


# Each entry is (category_id, category_title, ((check_id, evaluator_fn_name), ...)).
# The dotted check_id is the stable JSON-contract ID (spec §5.2) AND the
# fingerprint identity-slice key (spec §5.5). When an evaluator raises,
# `_evaluate_one` uses this id — not the function name — so the synthesized
# FAIL CheckResult retains the contract id and fingerprint stays stable across
# success-vs-raise transitions.
def _check_accounts_identity(s: DoctorState) -> CheckResult:
    """Is the active-account identity source (`~/.claude.json`) readable? A torn
    mid-write read WARNs (transient); identified / stably-absent are OK (a legacy
    / non-Claude-Code install has no file — that is a resolved state, not a
    fault)."""
    st = s.accounts_state or {}
    status = st.get("claude_identity_status")
    if status == "torn":
        return CheckResult(
            id="accounts.identity", title="Account identity source",
            severity="warn",
            summary="~/.claude.json is being rewritten (torn read); attribution deferred",
            remediation="Transient — re-run once Claude Code finishes writing",
            details={"claude_identity_status": status},
        )
    if status == "identified":
        summary = f"active Claude account readable ({st.get('claude_email') or 'no email'})"
    else:
        summary = "no active Claude identity on disk (single-account / api-key mode)"
    return CheckResult(
        id="accounts.identity", title="Account identity source",
        severity="ok", summary=summary, remediation=None,
        details={"claude_identity_status": status},
    )


def _check_accounts_registry(s: DoctorState) -> CheckResult:
    """Is the accounts registry consistent? A row lacking a provider is corrupt
    (WARN → rebuild)."""
    # AD25: the registry fields are stats.db's; a refused read leaves them at
    # the gather's empty shape, which is not "no accounts".
    refused = _refused_dependency(s, "stats.db",
                                  stats_read="accounts")
    if refused is not None:
        return _refused_dependency_result(
            "accounts.registry", "Account registry", refused)
    st = s.accounts_state
    if st is None:
        return CheckResult(
            id="accounts.registry", title="Account registry",
            severity="ok", summary="no registry (fresh install)",
            remediation=None, details={},
        )
    missing = int(st.get("missing_provider") or 0)
    count = int(st.get("real_account_count") or 0)
    by_provider = st.get("by_provider") or {}
    details = {"real_account_count": count, "by_provider": by_provider,
               "missing_provider": missing}
    if missing:
        return CheckResult(
            id="accounts.registry", title="Account registry",
            severity="warn",
            summary=f"{missing} account row(s) missing a provider",
            remediation="Run `cctally db rebuild --db stats` to re-derive the registry",
            details=details,
        )
    return CheckResult(
        id="accounts.registry", title="Account registry",
        severity="ok",
        summary=(f"{count} account(s) known" if count
                 else "no accounts observed yet"),
        remediation=None, details=details,
    )


def _check_accounts_freshness(s: DoctorState) -> CheckResult:
    """Attribution freshness — how recently any account was last seen. Purely
    informational (always OK); a stale value just reports the age."""
    refused = _refused_dependency(s, "stats.db",
                                  stats_read="accounts")
    if refused is not None:
        return _refused_dependency_result(
            "accounts.freshness", "Account attribution freshness", refused)
    st = s.accounts_state or {}
    age = st.get("freshest_last_seen_age_s")
    if age is None:
        summary = "no attribution activity recorded"
    else:
        a = int(age)
        if a >= 86400:
            human = f"{a // 86400}d"
        elif a >= 3600:
            human = f"{a // 3600}h"
        elif a >= 60:
            human = f"{a // 60}m"
        else:
            human = f"{a}s"
        summary = f"most recent account activity {human} ago"
    return CheckResult(
        id="accounts.freshness", title="Account attribution freshness",
        severity="ok", summary=summary, remediation=None,
        details={"freshest_last_seen_age_s": age},
    )


def _check_accounts_codex_identity(s: DoctorState) -> CheckResult:
    """WARN while a torn `<codex root>/auth.json` is deferring Codex ingest.

    The defer is correct — spec §3.6's stable-read protocol never guesses an
    account — but since #416 a growing ALREADY-DECIDED rollout also consults
    `auth.json`, so a persistently torn file (truncated, half-written, replaced
    by a directory) halts every rollout under that root, not just the
    never-decided ones. `cache-sync` still exits 0, so this leg is the only
    standing signal that Codex spend and quota have stopped moving.

    Not R8-gated: it names no account and adds no per-account column, so it
    reports at any account count (docs/accounts-gotchas.md).
    """
    st = s.codex_torn_deferred or {}
    try:
        files = int(st.get("files") or 0)
    except (TypeError, ValueError):
        files = 0
    details = {"files": files, "at": st.get("at")}
    if files <= 0:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "accounts.codex_identity", "Codex account identity", refused)
    if files > 0:
        return CheckResult(
            id="accounts.codex_identity", title="Codex account identity",
            severity="warn",
            summary=(f"{files} Codex rollout(s) deferred — auth.json read torn; "
                     "no usage attributed from them"),
            remediation=CODEX_AUTH_TORN_REMEDIATION,
            details=details,
        )
    return CheckResult(
        id="accounts.codex_identity", title="Codex account identity",
        severity="ok", summary="no deferred Codex ingest",
        remediation=None, details=details,
    )


#: A backlog younger than this is draining, not stuck. A heavy Codex burst
#: legitimately leaves work for the next few ticks; only a backlog that has
#: stayed non-zero CONTINUOUSLY past this is worth an operator's attention.
CODEX_INGEST_BACKLOG_STUCK_SECONDS = 3600


def _check_data_codex_ingest_backlog(s: DoctorState) -> CheckResult:
    """WARN when the hook's budgeted Codex ingest has been behind for over an hour.

    The hook's ingest leg is bounded in wall clock (public #5 spec §4), so it
    can legitimately leave a backlog — that is the mechanism working, not a
    fault. What is worth reporting is a backlog that never drains: a store
    whose per-tick budget is smaller than its per-tick growth, or a walk that
    has stopped making progress.

    Per the CLI contract a WARN alone does not change `doctor`'s exit code.
    """
    record = s.codex_ingest_backlog or {}
    try:
        files = int(record.get("files") or 0)
    except (TypeError, ValueError):
        files = 0
    try:
        pending_bytes = int(record.get("bytes") or 0)
    except (TypeError, ValueError):
        pending_bytes = 0
    since_text = record.get("since")
    age_s = _age_seconds(since_text, s.now_utc)
    details = {"files": files, "bytes": pending_bytes, "since": since_text,
               "age_s": age_s}
    if files <= 0:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "data.codex_ingest_backlog", "Codex ingest backlog", refused)
        return CheckResult(
            id="data.codex_ingest_backlog", title="Codex ingest backlog",
            severity="ok", summary="no Codex ingest backlog",
            remediation=None, details=details,
        )
    if age_s is not None and age_s > CODEX_INGEST_BACKLOG_STUCK_SECONDS:
        return CheckResult(
            id="data.codex_ingest_backlog", title="Codex ingest backlog",
            severity="warn",
            summary=(f"{files} Codex rollout(s) / {pending_bytes} byte(s) still "
                     f"unread after {age_s // 3600}h — the hook's budget is not "
                     "draining them"),
            remediation="Run `cctally cache-sync --source codex`",
            details=details,
        )
    return CheckResult(
        id="data.codex_ingest_backlog", title="Codex ingest backlog",
        severity="ok",
        summary=(f"{files} Codex rollout(s) / {pending_bytes} byte(s) queued — "
                 "draining"),
        remediation=None, details=details,
    )


def _check_accounts_attribution(s: DoctorState) -> CheckResult:
    """WARN when Claude usage is flowing but landing in `unattributed` despite a
    resolved active account (the stamping pipeline is broken), or while the
    identity is torn. This is the runtime complement to the structural
    writer-audit backstop for the account_key DEFAULT."""
    refused = _refused_dependency(s, "stats.db",
                                  stats_read="accounts")
    if refused is not None:
        return _refused_dependency_result(
            "accounts.attribution", "Account attribution", refused)
    st = s.accounts_state or {}
    recent_unattr = int(st.get("recent_unattributed") or 0)
    recent_attr = int(st.get("recent_attributed") or 0)
    status = st.get("claude_identity_status")
    details = {"recent_attributed": recent_attr,
               "recent_unattributed": recent_unattr,
               "claude_identity_status": status}
    # A real active account, recent usage, yet all of it unattributed -> the
    # write-path stamp is not landing.
    if status == "identified" and recent_unattr > 0 and recent_attr == 0:
        return CheckResult(
            id="accounts.attribution", title="Account attribution",
            severity="warn",
            summary="recent Claude usage is landing in 'unattributed' despite an active account",
            remediation="Run `cctally db rebuild --db stats`; if it persists, file an issue",
            details=details,
        )
    if status == "torn" and recent_unattr > 0:
        return CheckResult(
            id="accounts.attribution", title="Account attribution",
            severity="warn",
            summary="recent usage attributed to 'unattributed' while identity is torn",
            remediation="Transient — the next clean read re-attributes new usage",
            details=details,
        )
    return CheckResult(
        id="accounts.attribution", title="Account attribution",
        severity="ok",
        summary="usage attribution healthy",
        remediation=None, details=details,
    )


_CLAUDE_COST_ATTRIBUTION_REMEDIATION = (
    "Keep the cctally status line or hooks installed so the active account "
    "is recorded as Claude writes. cctally cache-sync --rebuild keeps these "
    "decisions; it does not change them.")
_CLAUDE_COST_EXPORT_REMEDIATION = (
    "Check that the cctally journal directory is writable; the export "
    "retries on the next cctally command.")


def _check_accounts_claude_cost_attribution(s: DoctorState) -> CheckResult:
    """#944 spec 5.9 (U2, U3, U4'): how the Claude cost decided in the last 7
    days was attributed, and the one-time export of existing stamps. WARN
    when the export is stalled, or when a decorated Claude provider (more
    than one real account, R8) had a recent fallback that picked a real
    account; otherwise OK with the fallback count stated."""
    st = s.accounts_state or {}
    d = dict(st.get("claude_cost_attribution") or {})
    m = int(d.get("totalRows") or 0)
    n = int(d.get("fallbackRows") or 0)
    real = int(d.get("fallbackRealAccountRows") or 0)
    # AD25: the counts come from cache.db, and whether a real-account
    # fallback warns comes from the stats.db registry (R8 decoration).
    refused = st.get("claude_cost_attribution_refused_store")
    if not refused:
        # #1053 §6.9: under proven cache maintenance the counts were not read.
        refused = _cache_maintenance(s)
    if not refused and real > 0:
        refused = _refused_dependency(s, "stats.db", stats_read="accounts")
    pres = d.get("preservation") or {}
    state = pres.get("state")
    # #1053 §6.4: a stalled export (cache.db evidence) outranks stats
    # maintenance; the decoration the unread registry decides is not
    # claimed.
    maintenance_kind = getattr(refused, "kind", None)
    stalled_beside_maintenance = (maintenance_kind is not None
                                  and refused == "stats.db"
                                  and state == "stalled")
    if refused and not stalled_beside_maintenance:
        return _refused_dependency_result(
            "accounts.claude_cost_attribution", "Claude cost attribution",
            refused)
    saved = int(pres.get("saved") or 0)
    total = int(pres.get("total") or 0)
    sentences = []
    if state == "stalled":
        sentences.append(
            "Recording existing Claude cost attribution is stalled at "
            f"{saved} of {total} rows: the journal could not be written")
    elif state == "running":
        sentences.append(
            "Recording existing Claude cost attribution "
            f"({saved} of {total} rows saved)")
    if n:
        sentences.append(
            f"{n} of {m} Claude cost rows decided in the last 7 days had no "
            "write-time account evidence and took the account active at "
            "ingest; this does not mean they are wrong")
    else:
        sentences.append(
            "Claude cost decided in the last 7 days was attributed from "
            f"write-time account evidence ({m} rows)")
    decorated = (not stalled_beside_maintenance
                 and int((st.get("by_provider") or {}).get("claude") or 0) > 1)
    stalled = state == "stalled"
    if stalled_beside_maintenance:
        d.update(_maintenance_details(maintenance_kind),
                 refused_store="stats.db")
    fallback_warn = decorated and real > 0
    remediation = [text for text, fired in (
        (_CLAUDE_COST_EXPORT_REMEDIATION, stalled),
        (_CLAUDE_COST_ATTRIBUTION_REMEDIATION, fallback_warn)) if fired]
    return CheckResult(
        id="accounts.claude_cost_attribution",
        title="Claude cost attribution",
        severity="warn" if remediation else "ok",
        summary="; ".join(sentences),
        remediation=" ".join(remediation) if remediation else None,
        details=d,
    )


def _check_accounts_codex_reset_anchors(s: DoctorState) -> CheckResult:
    """Surface Codex quota rows that landed after migration 032 with no anchor."""
    st = s.accounts_state or {}
    try:
        null_rows = int(st.get("codex_null_reset_anchors") or 0)
    except (TypeError, ValueError):
        null_rows = 0
    details = {"null_anchor_rows": null_rows}
    if null_rows == 0:
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(
                "accounts.codex_reset_anchors", "Codex reset anchors", refused)
    if null_rows > 0:
        return CheckResult(
            id="accounts.codex_reset_anchors",
            title="Codex reset anchors",
            severity="warn",
            summary=f"{null_rows} Codex quota observation(s) lack a canonical reset anchor",
            remediation="Run `cctally cache-sync --source codex --rebuild`",
            details=details,
        )
    return CheckResult(
        id="accounts.codex_reset_anchors",
        title="Codex reset anchors",
        severity="ok",
        summary="Codex reset anchors complete",
        remediation=None,
        details=details,
    )


#: The `accounts.codex_window_attribution` conditions, in the order the summary
#: names them. Each is resolved by retracting or re-asserting, which is why the
#: leg is WARN in every case rather than FAIL: none of them is a broken install.
_WINDOW_ATTRIBUTION_CONDITIONS: tuple[tuple[str, str], ...] = (
    ("cursor_behind", "the derived index is behind the journal"),
    ("dormant", "dormant assertion(s) matching no current window group"),
    ("split", "assertion(s) matching more than one group after a split"),
    ("conflicting", "assertion(s) in conflict with native evidence or each other"),
    ("model_scoped", "assertion(s) over a window that is not account weekly quota"),
    ("unrecoverable_baselines",
     "rollout file(s) whose per-file decision cannot be recovered"),
)


def _check_accounts_codex_window_attribution(s: DoctorState) -> CheckResult:
    """Operator attribution of recorded Codex windows (#500 §9).

    WARN in every case. The four spec conditions are a stale derived cursor
    (attribution is being UNDER-applied), a dormant assertion, a split
    assertion, and an assertion in conflict; the fifth and sixth are a
    model-scoped window an assertion can never file as account weekly quota, and
    a rollout file whose per-file baseline cannot be recovered — which matters
    because a retraction restores spend to that baseline, so an unrecoverable
    one is silently indistinguishable from "no decision was ever made".
    """
    st = (s.accounts_state or {}).get("codex_window_attribution")
    if isinstance(st, dict) and st.get("refused_store"):
        return _refused_dependency_result(
            "accounts.codex_window_attribution", "Codex window attribution",
            st["refused_store"])
    if not isinstance(st, dict):
        # #1053 §6.9: a probe proven cache maintenance declined read nothing.
        maintenance = _cache_maintenance(s)
        if maintenance is not None:
            return _refused_dependency_result(
                "accounts.codex_window_attribution",
                "Codex window attribution", maintenance)
        # No cache.db, a cache too old to carry the derived table, or a probe
        # this run declined. Nothing to under-apply, so nothing to report.
        return CheckResult(
            id="accounts.codex_window_attribution",
            title="Codex window attribution", severity="ok",
            summary="no operator window attribution recorded",
            remediation=None, details={"active": 0, "retracted": 0},
        )
    details = dict(st)
    findings = []
    for name, phrase in _WINDOW_ATTRIBUTION_CONDITIONS:
        value = st.get(name)
        if name == "cursor_behind":
            if value:
                findings.append(phrase)
            continue
        try:
            count = int(value or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            findings.append(f"{count} {phrase}")
    if not findings:
        return CheckResult(
            id="accounts.codex_window_attribution",
            title="Codex window attribution", severity="ok",
            summary=(f"{int(st.get('active') or 0)} active window "
                     "attribution(s), all applying cleanly"),
            remediation=None, details=details,
        )
    return CheckResult(
        id="accounts.codex_window_attribution",
        title="Codex window attribution", severity="warn",
        summary="; ".join(findings),
        remediation=(
            "Run `cctally account attribute <ref> --since <iso> --retract` to "
            "clear an assertion that no longer applies, or re-assert it over "
            "the group it should name"),
        details=details,
    )


# ── #1145 S2 §6.14: Claude presence and the Antigravity legs ──────────────

#: The eight Claude-only legs (spec §6.14). Without Claude Code each is OK
#: "not applicable"; under `present` or `unreadable` each behaves as before.
CLAUDE_GATED_CHECKS = frozenset({
    "oauth.token_present", "data.latest_snapshot_age", "hooks.installed",
    "hooks.recent_activity_24h", "hooks.last_fire_age",
    "hooks.statusline_refresh_interval", "data.statusline_pipeline",
    "accounts.identity",
})
#: The retained-evidence legs (cache, fork, credit, attribution) a
#: `history_only` machine still assesses, described as historical.
CLAUDE_HISTORICAL_CHECKS = frozenset({
    "data.cache_sync_state", "data.forked_buckets",
    "data.post_credit_milestones", "accounts.attribution",
})
CLAUDE_NOT_APPLICABLE = "not applicable (no Claude Code install)"
_NO_STATS_INDEX = "not applicable (no stats index yet)"
_HISTORICAL_SUFFIX = " (historical)"


def _stats_index_never_built(s: DoctorState) -> bool:
    """stats.db does not exist (ENOENT) on a machine without Claude Code.

    An existing but unreadable stats.db, an interrupted rebuild or held
    maintenance keeps today's result: only a plain absence is "no index
    yet"."""
    if s.claude_presence not in ("absent", "history_only"):
        return False
    status = s.stats_db_status if isinstance(s.stats_db_status, dict) else None
    return bool(
        status is not None
        and status.get("_file_exists") is False
        and not status.get("_open_error")
        and not status.get("_interrupted_rebuild")
        and not status.get("_interrupted_inspection_error")
        and s.freshness_unavailable_reason is None)


def _apply_claude_presence(check_id: str, result: CheckResult,
                           s: DoctorState) -> CheckResult:
    """The presence gate of spec §6.14, applied to one evaluated leg."""
    presence = s.claude_presence
    if presence == "present":
        return result
    if check_id in CLAUDE_GATED_CHECKS:
        if presence in ("absent", "history_only"):
            return dataclasses.replace(
                result, severity="ok", summary=CLAUDE_NOT_APPLICABLE,
                remediation=None, details={"claude_presence": presence},
                remediation_on_ok=False)
        # `unreadable` behaves as `present`; the failed probe is recorded so
        # a real install's missing credentials are never hidden.
        details = dict(result.details or {})
        details["claude_presence"] = dict(
            s.claude_presence_details or {}, state=presence)
        return dataclasses.replace(result, details=details)
    if (presence == "history_only" and check_id in CLAUDE_HISTORICAL_CHECKS
            and not result.summary.startswith("not applicable")):
        details = dict(result.details or {})
        details["claude_presence"] = presence
        return dataclasses.replace(
            result, summary=result.summary + _HISTORICAL_SUFFIX,
            details=details)
    return result


def _ag(s: DoctorState) -> dict:
    return s.antigravity if isinstance(s.antigravity, dict) else {}


_AG_SETUP_ID = "hooks.antigravity_statusline"
_AG_SETUP_TITLE = "Antigravity status line"
_AG_QUOTA_ID = "data.antigravity_quota"
_AG_QUOTA_TITLE = "Antigravity quota"
_AG_STORE_ID = "data.antigravity_store_revision"
_AG_STORE_TITLE = "Antigravity store formats"
_AG_NO_ANTIGRAVITY = "not applicable (no Antigravity)"
_AG_INSTALLED = frozenset({"installed", "installed_chaining"})
#: Setup states that mean a registration exists or existed here, so quota
#: readings are expected.
_AG_REGISTERED = frozenset({"installed", "installed_chaining", "pending",
                            "receiver_missing", "drifted"})
_AG_SPOOL_BACKLOG_WARN = 100
_AG_NO_READING_WARN_SECONDS = 24 * 3600
_AG_DIAGNOSTIC_RECENT_SECONDS = 7 * 24 * 3600
_AG_DIAGNOSTIC_TEXT = {
    "receipt_invalid": "{n} invalid receipt(s) refused",
    "excluded_contradictory": "{n} contradictory receipt(s) excluded",
}
_AG_UNSUPPORTED = ("unsupported_revision", "unsupported_schema",
                   "unsupported_legacy_pb")


def _ag_setup_warning(setup: dict) -> "tuple[str, str] | None":
    status = setup.get("status")
    reason = setup.get("reason") or ""
    if status == "drifted":
        if reason.startswith("settings unreadable"):
            return ("agy's settings could not be read",
                    "Check ~/.gemini/antigravity-cli/settings.json, then run "
                    "`cctally setup --antigravity --status`.")
        manifest = setup.get("manifest") or "<data dir>/antigravity-setup/manifest.json"
        return ("agy's status-line setting changed since cctally installed it",
                "Close running agy sessions. To keep the registration, put back "
                f"the statusLine value recorded as splice.value in {manifest}; if "
                "agy's status line no longer runs cctally's receiver, delete that "
                "manifest instead (the settings backups beside it stay). Then run "
                "`cctally setup --antigravity`.")
    if status == "pending":
        return ("an Antigravity setup step was interrupted "
                f"({setup.get('manifest_state')}; "
                f"next: {setup.get('inferred') or 'unknown'})",
                "Run `cctally setup --antigravity` (or `--uninstall`) again "
                "to finish it.")
    if status == "managed_elsewhere":
        return ("agy's status line is managed by cctally from another data "
                "directory",
                "Uninstall it there first: `cctally setup --antigravity "
                "--uninstall`.")
    if status == "receiver_missing":
        return ("the registered status-line receiver is missing",
                "Run `cctally setup --antigravity --uninstall`, then "
                "`cctally setup --antigravity`.")
    return None


def _check_hooks_antigravity_statusline(s: DoctorState) -> CheckResult:
    """Spec §6.14: the agy status-line registration (§6.13's status), and
    a hand-edited budget block the worker refuses."""
    ag = _ag(s)
    setup = ag.get("setup") if isinstance(ag.get("setup"), dict) else {}
    status = setup.get("status")
    roles = list(ag.get("roles") or ())
    details = {"status": status, "manifest_state": setup.get("manifest_state"),
               "inferred": setup.get("inferred"), "roles": roles,
               "budget_refused": ag.get("budget_error")}
    warnings, remediations = [], []
    if setup.get("error"):
        warnings.append("setup state could not be read")
        remediations.append("Run `cctally setup --antigravity --status`.")
        details["error"] = setup.get("error")
    warning = _ag_setup_warning(setup)
    if warning is not None:
        warnings.append(warning[0])
        remediations.append(warning[1])
    if ag.get("budget_error"):
        warnings.append("the budget.antigravity block in config.json is "
                        f"refused ({ag['budget_error']})")
        remediations.append("Correct it with `cctally budget set --vendor "
                            "antigravity …`, or remove it with `cctally "
                            "budget unset --vendor antigravity`.")
    if warnings:
        return CheckResult(
            id=_AG_SETUP_ID, title=_AG_SETUP_TITLE, severity="warn",
            summary="; ".join(warnings), remediation=" ".join(remediations),
            details=details)
    if status == "installed":
        summary = "installed"
    elif status == "installed_chaining":
        summary = "installed (your own status line keeps running)"
    elif status == "not_installed":
        summary = ("not installed (optional: `cctally setup --antigravity` "
                   "records quota)")
    elif {"app", "ide"} & set(roles):
        summary = "not applicable (App/IDE only; quota needs the agy CLI)"
    else:
        summary = _AG_NO_ANTIGRAVITY
    return CheckResult(id=_AG_SETUP_ID, title=_AG_SETUP_TITLE, severity="ok",
                       summary=summary, remediation=None, details=details)


def _ag_age_text(age_s) -> str:
    if age_s is None:
        return "at an unknown time"
    age_s = max(int(age_s), 0)
    if age_s < 3600:
        return f"{age_s // 60}m ago"
    if age_s < 86400:
        return f"{age_s // 3600}h ago"
    return f"{age_s // 86400}d ago"


def _check_data_antigravity_quota(s: DoctorState) -> CheckResult:
    """Spec §6.14: is the agy status line being recorded?"""
    ag = _ag(s)
    setup = ag.get("setup") if isinstance(ag.get("setup"), dict) else {}
    status = setup.get("status")
    quota = ag.get("quota") if isinstance(ag.get("quota"), dict) else None
    spool = ag.get("spool_backlog")
    stalled = ag.get("stalled") if isinstance(ag.get("stalled"), dict) else None
    rejected = int(ag.get("rejected_recent") or 0)
    identities = list((quota or {}).get("identities") or ())
    # Applicability comes from the setup status alone: Antigravity history
    # is never pruned, so retained readings after an uninstall (or with
    # agy's CLI directory gone) must not keep this check warning.
    registered = status in _AG_REGISTERED
    details = {
        "setup_status": status,
        "identity_count": len(identities),
        "latest_capture_age_s": (quota or {}).get("latest_capture_age_s"),
        "spool_backlog": spool,
        "stalled": stalled,
        "rejected_last_24h": rejected,
        "diagnostics": (quota or {}).get("diagnostics") or {},
        "identities": identities,
    }
    if not registered and not spool and stalled is None:
        return CheckResult(
            id=_AG_QUOTA_ID, title=_AG_QUOTA_TITLE, severity="ok",
            summary="not applicable (status line not installed)",
            remediation=None, details=details)
    verdict, maintenance_kind = _stats_read_resolution(s, "antigravity_quota")
    if verdict == "maintenance":
        # #1053 §6.4: the readings were never read, so no quota-derived
        # claim; the independently measured findings stay visible.
        summary, remediation = _stats_dependent_row(s, maintenance_kind)
        findings = [summary]
        if isinstance(spool, int) and spool > _AG_SPOOL_BACKLOG_WARN:
            findings.append(f"{spool} readings waiting to be recorded")
        if stalled is not None:
            findings.append("recording stalled (blocked by "
                            f"{stalled.get('blocked_by') or 'unknown'})")
        if registered and rejected:
            findings.append(f"{rejected} status-line payload(s) rejected in "
                            "the last 24 h")
        return CheckResult(
            id=_AG_QUOTA_ID, title=_AG_QUOTA_TITLE, severity="warn",
            summary="; ".join(findings), remediation=remediation,
            details={**details, "refused_store": "stats.db",
                     **_maintenance_details(maintenance_kind)})
    if quota is None or quota.get("error"):
        refused = _refused_dependency(s, "stats.db",
                                      stats_read="antigravity_quota")
        if refused is not None:
            return _refused_dependency_result(_AG_QUOTA_ID, _AG_QUOTA_TITLE,
                                              refused)
    warnings = []
    # Not registered, the check only runs for leftover work (a spool or a
    # stalled record): retained readings, rejections and diagnostics are
    # history of a receiver that is no longer installed.
    if registered and quota is not None and quota.get("error"):
        warnings.append("quota readings could not be read")
    installed_age = ag.get("installed_age_s")
    if (not identities and status in _AG_INSTALLED
            and isinstance(installed_age, (int, float))
            and installed_age > _AG_NO_READING_WARN_SECONDS):
        warnings.append("no reading recorded in the "
                        f"{int(installed_age) // 3600} h since setup")
    for identity in (identities if registered else ()):
        frame_state = identity.get("frame_state")
        if frame_state not in (None, "ok"):
            warnings.append(f"latest reading unusable: {frame_state}")
            continue
        for bucket in identity.get("buckets") or ():
            if bucket.get("state") == "unusable":
                warnings.append("latest reading unusable: "
                                f"{bucket.get('reason') or 'malformed_bucket'}")
            elif bucket.get("stale"):
                warnings.append(f"Last reading {_ag_age_text(bucket.get('age_s'))}")
    if isinstance(spool, int) and spool > _AG_SPOOL_BACKLOG_WARN:
        warnings.append(f"{spool} readings waiting to be recorded")
    if stalled is not None:
        warnings.append("recording stalled (blocked by "
                        f"{stalled.get('blocked_by') or 'unknown'})")
    if registered and rejected:
        warnings.append(f"{rejected} status-line payload(s) rejected in the "
                        "last 24 h")
    for kind, text in (_AG_DIAGNOSTIC_TEXT.items() if registered else ()):
        record = ((quota or {}).get("diagnostics") or {}).get(kind) or {}
        count = int(record.get("count") or 0)
        age = record.get("age_s")
        if count and (age is None
                      or age <= _AG_DIAGNOSTIC_RECENT_SECONDS):
            warnings.append(text.format(n=count))
    # One line per distinct problem, in first-seen order.
    warnings = list(dict.fromkeys(warnings))
    if warnings:
        return CheckResult(
            id=_AG_QUOTA_ID, title=_AG_QUOTA_TITLE, severity="warn",
            summary="; ".join(warnings),
            remediation=("Use agy, then run `cctally antigravity quota "
                         "statusline` to record pending readings; see "
                         "`cctally setup --antigravity --status`."),
            details=details)
    if not registered:
        summary = "not applicable (status line not installed)"
    elif not identities:
        summary = "Waiting for the first agy status-line reading."
    else:
        summary = ("current (last reading "
                   f"{_ag_age_text(details['latest_capture_age_s'])})")
    return CheckResult(id=_AG_QUOTA_ID, title=_AG_QUOTA_TITLE, severity="ok",
                       summary=summary, remediation=None, details=details)


def _check_data_antigravity_store_revision(s: DoctorState) -> CheckResult:
    """Spec §6.14: S1's retained per-source store-probe outcomes, reported
    per source before they are aggregated, so a recognized source never
    masks a refused sibling."""
    ag = _ag(s)
    stores = ag.get("stores") if isinstance(ag.get("stores"), dict) else None
    if stores is None or stores.get("error"):
        refused = _refused_dependency(s, "cache.db")
        if refused is not None:
            return _refused_dependency_result(_AG_STORE_ID, _AG_STORE_TITLE,
                                              refused)
    if stores is None:
        return CheckResult(
            id=_AG_STORE_ID, title=_AG_STORE_TITLE, severity="ok",
            summary=_AG_NO_ANTIGRAVITY, remediation=None,
            details={"sources": [], "not_examined_roots": 0})
    sources = list(stores.get("sources") or ())
    unexamined_roots = int(stores.get("not_examined_roots") or 0)
    details = {"sources": sources, "not_examined_roots": unexamined_roots}
    if stores.get("error"):
        details["error"] = stores.get("error")
        return CheckResult(
            id=_AG_STORE_ID, title=_AG_STORE_TITLE, severity="warn",
            summary="store outcomes could not be read",
            remediation="Run `cctally cache-sync --source antigravity`.",
            details=details)
    if not sources and not unexamined_roots:
        return CheckResult(
            id=_AG_STORE_ID, title=_AG_STORE_TITLE, severity="ok",
            summary=_AG_NO_ANTIGRAVITY, remediation=None, details=details)
    by_class: dict = {}
    for source in sources:
        by_class.setdefault(source.get("class"), []).append(source)
    unsupported = by_class.get("unsupported") or []
    parts = []
    recognized = len(by_class.get("recognized") or ())
    if recognized:
        parts.append(f"{recognized} store(s) recognized")
    if unsupported:
        outcomes: dict = {}
        for source in unsupported:
            outcomes[source.get("outcome")] = outcomes.get(
                source.get("outcome"), 0) + 1
        parts.append("{} in an unsupported format ({})".format(
            len(unsupported), ", ".join(
                f"{name} ×{outcomes[name]}" for name in _AG_UNSUPPORTED
                if name in outcomes)))
    undecodable = len(by_class.get("undecodable") or ())
    if undecodable:
        parts.append(f"{undecodable} with undecodable records")
    unreadable = len(by_class.get("unreadable") or ())
    if unreadable:
        parts.append(f"{unreadable} could not be read last time")
    not_examined = len(by_class.get("not_examined") or ()) + unexamined_roots
    if not_examined:
        parts.append(f"{not_examined} not examined yet")
    summary = "; ".join(parts)
    if unsupported:
        return CheckResult(
            id=_AG_STORE_ID, title=_AG_STORE_TITLE, severity="warn",
            summary=summary,
            remediation=("This Antigravity version writes a store format "
                         "cctally does not read yet; update cctally."),
            details=details)
    return CheckResult(id=_AG_STORE_ID, title=_AG_STORE_TITLE, severity="ok",
                       summary=summary, remediation=None, details=details)


_CATEGORY_DEFINITIONS: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    ("install", "Install", (
        ("install.mode", "_check_install_dev_mode"),
        ("install.data_dir", "_check_install_data_dir"),
        ("install.update_channel", "_check_install_update_channel"),
        ("install.symlinks", "_check_install_symlinks"),
        ("install.path", "_check_install_path"),
        ("install.legacy_snippet", "_check_install_legacy_snippet"),
        ("install.legacy_bespoke_hooks", "_check_install_legacy_bespoke"),
    )),
    ("hooks", "Hooks", (
        ("hooks.installed", "_check_hooks_installed"),
        ("hooks.statusline_refresh_interval", "_check_statusline_refresh_interval"),
        ("hooks.recent_activity_24h", "_check_hooks_recent_activity_24h"),
        ("hooks.last_fire_age", "_check_hooks_last_fire_age"),
        ("hooks.codex_installed", "_check_hooks_codex_installed"),
        ("hooks.codex_recent_activity", "_check_hooks_codex_recent_activity"),
        ("hooks.codex_liveness_7d", "_check_hooks_codex_liveness_7d"),
        # #1145 S2 §6.14: last, so every existing check keeps its order.
        ("hooks.antigravity_statusline", "_check_hooks_antigravity_statusline"),
    )),
    ("auth", "Auth", (
        ("oauth.token_present", "_check_oauth_token_present"),
    )),
    ("db", "Database", (
        ("db.stats.file", "_check_db_stats_file"),
        ("db.cache.file", "_check_db_cache_file"),
        ("db.integrity", "_check_db_integrity"),
        ("db.version_ahead", "_check_db_version_ahead"),
        ("db.rebuild_worker", "_check_db_rebuild_worker"),
        ("db.migrations.applied", "_check_db_migrations_applied"),
        ("db.migrations.pending", "_check_db_migrations_pending"),
        ("db.lock_state", "_check_db_lock_state"),
        ("db.wal_size", "_check_db_wal_size"),
        ("db.conversations_wal_size", "_check_db_conversations_wal_size"),
        ("db.reclaimable", "_check_db_reclaimable"),
        ("db.conversations_reclaimable", "_check_db_conversations_reclaimable"),
        ("db.retained_artifacts", "_check_db_retained_artifacts"),
    )),
    ("journal", "Journal", (
        ("journal.presence", "_check_journal_presence"),
        ("journal.integrity", "_check_journal_integrity"),
        ("journal.index_freshness", "_check_journal_index_freshness"),
        ("journal.auto_heal", "_check_journal_auto_heal"),
        ("journal.writer_guard", "_check_journal_writer_guard"),
        ("journal.conflicts", "_check_journal_conflicts"),
        ("journal.protocol", "_check_journal_protocol"),
        ("journal.legacy_writer", "_check_journal_legacy_writer"),
        ("journal.quota_projection", "_check_journal_quota_projection"),
    )),
    ("data", "Data", (
        ("data.latest_snapshot_age", "_check_data_latest_snapshot_age"),
        ("data.statusline_pipeline", "_check_statusline_pipeline"),
        ("data.cache_sync_state", "_check_data_cache_sync_state"),
        ("data.codex_cache", "_check_data_codex_cache"),
        # `data.codex_project_metadata` must stay IMMEDIATELY after
        # `data.codex_cache` (pinned by
        # tests/test_doctor_codex_project_metadata.py), so the replay leg goes
        # after the pair rather than between them.
        ("data.codex_project_metadata", "_check_data_codex_project_metadata"),
        ("data.codex_prune_safety", "_check_data_codex_prune_safety"),
        ("data.codex_compressed_rollouts", "_check_data_codex_compressed_rollouts"),
        ("data.codex_replay", "_check_data_codex_replay"),
        ("data.codex_ingest_backlog", "_check_data_codex_ingest_backlog"),
        ("data.codex_quota", "_check_data_codex_quota"),
        ("data.codex_quota_verification",
         "_check_data_codex_quota_verification"),
        ("data.parse_health", "_check_data_parse_health"),
        ("data.forked_buckets", "_check_data_forked_buckets"),
        ("data.post_credit_milestones", "_check_data_post_credit_milestones"),
        ("data.conversation_sessions_rollup",
         "_check_data_conversation_sessions_rollup"),
        # #1145 S2 §6.14: last, so every existing check keeps its order.
        ("data.antigravity_quota", "_check_data_antigravity_quota"),
        ("data.antigravity_store_revision",
         "_check_data_antigravity_store_revision"),
    )),
    ("accounts", "Accounts", (
        ("accounts.identity", "_check_accounts_identity"),
        ("accounts.codex_identity", "_check_accounts_codex_identity"),
        ("accounts.registry", "_check_accounts_registry"),
        ("accounts.freshness", "_check_accounts_freshness"),
        ("accounts.attribution", "_check_accounts_attribution"),
        ("accounts.claude_cost_attribution",
         "_check_accounts_claude_cost_attribution"),
        ("accounts.codex_reset_anchors", "_check_accounts_codex_reset_anchors"),
        ("accounts.codex_window_attribution",
         "_check_accounts_codex_window_attribution"),
    )),
    # #825/#832 spec section 8: reported separately from the seven-day
    # `journal.legacy_writer` recency, because quiet time never decides
    # recovery.
    ("accounting", "Accounting", (
        ("accounting.outcome_quarantine", "_check_accounting_outcome_quarantine"),
    )),
    ("pricing", "Pricing", (
        ("pricing.coverage", "_check_pricing_coverage"),
        # #705. Cannot FAIL, so `doctor`'s exit code is unaffected — the same
        # posture `pricing.coverage` and `data.parse_health` take. A refusal
        # means the ordered-write guard WORKED and ingestion continues, so the
        # store is degraded but usable.
        ("pricing.conversation_rollup_writer",
         "_check_pricing_conversation_rollup_writer"),
        # #1185. Left out while price updates are off (`run_checks`).
        ("pricing.revision", "_check_pricing_revision"),
    )),
    # #661 S2 §7. NEITHER check can FAIL, so `doctor`'s exit code is
    # unaffected — the same posture `pricing.coverage` and
    # `data.parse_health` take. A metering-rate change is the provider's
    # behaviour, not a cctally malfunction, and an absent calibration is the
    # ordinary state of an install that has never run `cctally quota`.
    ("quota", "Quota", (
        ("quota.meter_drift", "_check_quota_meter_drift"),
        ("quota.calibration", "_check_quota_calibration"),
    )),
    ("safety", "Safety", (
        ("safety.dashboard_bind", "_check_safety_dashboard_bind"),
        ("safety.backup_sync", "_check_safety_backup_sync"),
        ("safety.config_json_valid", "_check_safety_config_json_valid"),
        ("safety.update_state", "_check_safety_update_state"),
        ("safety.update_suppress", "_check_safety_update_suppress"),
        ("safety.update_available", "_check_safety_update_available"),
    )),
    ("telemetry", "Telemetry", (
        ("telemetry.state", "_check_telemetry"),
    )),
    # #901 §5.6. Never FAILs, so `doctor`'s exit code is unaffected. Last, so
    # every existing check keeps its order.
    ("performance", "Performance", (
        ("performance.dashboard_disk_writes",
         "_check_performance_dashboard_disk_writes"),
    )),
)


#: Which `RegimeRejection` values are a WARNing rather than an ordinary
#: state. §7: stale means a fingerprint or algorithm-revision mismatch, NOT
#: calendar age — S1 defines no age — so a calibration fitted in January under
#: the current constants is healthy and one fitted yesterday under other
#: constants is not.
_QUOTA_CALIBRATION_WARN: dict = {
    "calibration-schema-version":
        "the stored calibration is from a newer cctally",
    "calibration-fingerprint-mismatch":
        "the stored calibration was fitted under other constants",
    "calibration-revision-mismatch":
        "the stored calibration was fitted by an earlier algorithm",
    "calibration-malformed": "the stored calibration could not be parsed",
    "calibration-unreadable": "the stored calibration could not be read",
    # #1015 spec 5.4 (U3): a correction changed the fit's inputs.
    "recalibration-needed":
        "the stored calibration was fitted before a correction to its inputs",
}

#: The rejections that are ordinary rather than a problem. An
#: already-quarantined file is reported simply as a missing primary: the
#: reader cannot tell it from an absent one without scanning sidecars, and it
#: does not scan them.
_QUOTA_CALIBRATION_OK: dict = {
    "calibration-absent": "no calibration fitted yet",
    "calibration-detection-only":
        "a metering-rate change is fitted but not yet predictive",
    # #1015: transient (a maintenance owner holds the index, or it is not
    # published yet); the calibration is withheld, not reported broken.
    "calibration-lineage-unavailable":
        "the calibration's correction lineage could not be verified",
}


def _quota_result_by_account(rows, check_one, rank) -> CheckResult:
    """One quota check over each account's own calibration, on an install with
    several real Claude accounts (#1038).

    ``check_one`` judges one row exactly as it judges a single-account
    install. The summary names every account, or says once what holds for all
    of them. The result that ``rank`` puts first sets the severity and the
    top-level details, which name its account; ``details.accounts`` carries
    every account's."""
    results = [(row, check_one(row)) for row in rows]
    owner, first = min(results, key=lambda pair: rank(pair[1]))

    def named(row, details):
        return {"account_key": row["account_key"],
                "account_label": row["account_label"], **details}

    def lines(texts):
        return [f"{row['account_label']}: {text}"
                for (row, _result), text in zip(results, texts) if text]

    summaries = [result.summary for _row, result in results]
    remedies = [result.remediation for _row, result in results]
    return dataclasses.replace(
        first,
        summary=(f"All accounts: {summaries[0]}" if len(set(summaries)) == 1
                 else "; ".join(lines(summaries))),
        remediation=(remedies[0] if len(set(remedies)) == 1
                     else "\n".join(lines(remedies))),
        details={**named(owner, first.details),
                 "accounts": [named(row, result.details)
                              for row, result in results]},
    )


def _check_quota_calibration(s: DoctorState) -> CheckResult:
    """WARN on an unreadable, version-ahead or fingerprint-mismatched
    calibration; OK on an absent one or one with insufficient history.

    It cannot FAIL. Every state it reports is either normal or self-correcting
    on the next `cctally quota` run, and `doctor` FAIL exits 2.
    """
    state = s.quota_calibration
    if state and state.get("accounts"):
        return _quota_result_by_account(
            state["accounts"], _quota_calibration_result,
            lambda r: (r.severity == "ok", r.details["rejection"] is None))
    return _quota_calibration_result(state)


def _quota_calibration_result(state) -> CheckResult:
    """`_check_quota_calibration` for one calibration bucket."""
    if not state:
        return CheckResult(
            id="quota.calibration", title="Calibration",
            severity="ok", summary="not assessed",
            remediation=None,
            details={"rejection": None, "status": None, "present": False},
        )
    rejection = state.get("rejection")
    details = {
        "rejection": rejection,
        "status": state.get("status"),
        "present": bool(state.get("present")),
    }
    if rejection is None:
        return CheckResult(
            id="quota.calibration", title="Calibration",
            severity="ok", summary="fitted and usable",
            remediation=None, details=details,
        )
    warn = _QUOTA_CALIBRATION_WARN.get(str(rejection))
    if warn is not None:
        return CheckResult(
            id="quota.calibration", title="Calibration",
            severity="warn", summary=warn,
            remediation="Run `cctally quota` to refit it.",
            details=details,
        )
    return CheckResult(
        id="quota.calibration", title="Calibration",
        severity="ok",
        summary=_QUOTA_CALIBRATION_OK.get(
            str(rejection), "no usable calibration"),
        remediation=None, details=details,
    )


def _quota_meter_not_assessed() -> CheckResult:
    """No regime pair was examined, so neither transition claim is available.

    Distinct from `no change detected`, which is a finding over regimes that
    exist (#688).
    """
    return CheckResult(
        id="quota.meter_drift", title="Metering rate",
        severity="ok", summary="not assessed",
        remediation="Run `cctally quota` for the current assessment.",
        # The regime fields are NULLED, never dropped: this is a published
        # JSON surface, and a consumer reading `effective_from` should find
        # it absent-valued rather than absent. `calibration_status` joins
        # them under the same rule (#688).
        details={"active": False, "assessed": False, "effective_from": None,
                 "previous_units_per_point": None,
                 "new_units_per_point": None,
                 "calibration_status": None},
    )


def _check_quota_meter_drift(s: DoctorState) -> CheckResult:
    """OK-with-detail, stating whether §6.6's marker predicate holds.

    The predicate is DERIVED, never stored: the active open regime has a
    confirmed predecessor, and the marker shows for the whole of that
    successor regime. A rate change is the provider's behaviour rather than a
    cctally malfunction, so this check states it and never warns.

    The NEGATIVE finding alone is fail-closed behind `assessed` (#688). "No
    regime was fitted" and "the fitted regimes hold no transition between
    them" are different claims, and `docs/commands/quota.md` forbids
    reporting the first as the second. A state must therefore say it examined
    a regime pair before this check reports `no change detected` on its
    behalf; a state that merely omits the claim is not assessed, because that
    omission is how a confirmed rate change reached a user as a green
    all-clear.

    The gate is deliberately asymmetric, because the harmful direction is not
    the same on both branches. An ACTIVE transition is itself proof that the
    regime pair was examined, so gating it on a second, separate claim buys
    nothing and risks suppressing a real change — the worse of the two
    failures. Only the claim that asserts something about ABSENT evidence has
    to earn it.

    The REMEDIATION branches on the successor regime's own calibration
    status (#688). A successor that is not prediction-ready has no fitted
    budget, so the older single remediation sent that user to a command that
    would refuse. That was already wrong for an `insufficient-history`
    successor before #688 made `unsupported-model-mix` reachable here too.
    The status is forwarded by `active_rate_change` rather than read from the
    regimes here, because this kernel does not read regimes and the glue
    already owns that conversion.
    """
    state = s.quota_rate_change
    if state and state.get("accounts"):
        return _quota_result_by_account(
            state["accounts"], _quota_meter_drift_result,
            lambda r: (not r.details["active"], r.details["assessed"]))
    return _quota_meter_drift_result(state)


def _quota_meter_drift_result(state) -> CheckResult:
    """`_check_quota_meter_drift` for one calibration bucket."""
    if not state:
        return _quota_meter_not_assessed()
    active = bool(state.get("active"))
    if not active and not state.get("assessed"):
        return _quota_meter_not_assessed()
    calibration_status = state.get("calibration_status")
    details = {
        "active": active,
        "assessed": True,
        "effective_from": state.get("effective_from"),
        "previous_units_per_point": state.get("previous_units_per_point"),
        "new_units_per_point": state.get("new_units_per_point"),
        "calibration_status": calibration_status,
    }
    if not active:
        return CheckResult(
            id="quota.meter_drift", title="Metering rate",
            severity="ok", summary="no change detected",
            remediation=None, details=details,
        )
    # The stamp is a clock INSTANT, so a bare `YYYY-MM-DD` slice of its text
    # names the UTC calendar day while reading as the user's own (#661 S2
    # Stage C review, F8). This kernel has no display-timezone plumbing —
    # every other datetime it emits is UTC through `_iso_z` — so the day is
    # parsed rather than sliced, normalized to UTC, and LABELLED as UTC.
    effective = _utc_day_label(details["effective_from"])
    summary = (f"rate changed {effective} UTC" if effective
               else "rate changed")
    if calibration_status == "ok":
        remediation = "Run `cctally quota` for the fitted budget."
    elif calibration_status:
        remediation = (f"No fitted budget is available "
                       f"({calibration_status}). Run `cctally quota` for the "
                       f"evidence.")
    else:
        remediation = "Run `cctally quota` for the evidence."
    return CheckResult(
        id="quota.meter_drift", title="Metering rate",
        severity="ok", summary=summary,
        remediation=remediation,
        details=details,
    )


_DISK_WRITES_ID = "performance.dashboard_disk_writes"
_DISK_WRITES_TITLE = "Dashboard disk writes"
_DISK_WRITES_REMEDIATION = (
    "Run `cctally dashboard-perf` for the breakdown, and report it if it "
    "persists."
)


def _words(reason) -> str:
    return str(reason or "unavailable").replace("_", " ")


#: PR-9: probe failures doctor cannot overcome from here (it sends no token
#: and probes over loopback only), each with its sentence fragment.
_NOT_MEASURABLE_FROM_HERE = {
    "authentication_required": "needs its access token",
    "not_loopback_reachable": "is not reachable over loopback",
}


def _check_performance_dashboard_disk_writes(s: DoctorState) -> CheckResult:
    """Running dashboards' disk writes against the write budget, and
    transcript maintenance against its allowance (#901 §5.6, §5.7).

    WARN when a measured running dashboard is over budget, when a live
    instance cannot supply valid telemetry, or when the durable maintenance
    ledger is over its allowance (so that leg needs no running dashboard).
    OK otherwise: none running, within budget, a statistic that has no
    verdict yet (named by its reason), a dashboard doctor cannot measure from
    here (a token-mode or non-loopback bind), a `--no-sync` dashboard, or a
    platform with no counter.
    Never FAIL."""
    import _lib_write_budget as wb

    gathered = (s.dashboard_disk_writes
                if isinstance(s.dashboard_disk_writes, dict)
                else {"mode": "error", "instances": []})
    record = (s.conversations_reclaim_pending
              if isinstance(s.conversations_reclaim_pending, dict) else {})
    maintenance = wb.maintenance_statistic(record.get("ledger"), s.now_utc)
    rows, over, cannot, within, warming, platform = [], [], [], [], [], []
    unmeasured, frozen = [], []
    for entry in gathered.get("instances") or ():
        if not isinstance(entry, dict):
            continue
        port = entry.get("port")
        write_io = entry.get("write_io") if entry.get("probe") == "ok" else None
        budget = (write_io or {}).get("budget") or {}
        if write_io is None:
            verdict, reason = "unavailable", entry.get("reason") or "unreachable"
            if reason in _NOT_MEASURABLE_FROM_HERE:
                # PR-9: doctor sends no token and probes over loopback only,
                # so these never answer it: a note, not a warning.
                unmeasured.append((port, reason))
            else:
                cannot.append((port, reason))
        elif write_io.get("status") != "ok":
            verdict = "unavailable"
            reason = write_io.get("reason") or "counter_error"
            if reason == "unsupported_platform":
                platform.append((port, reason))
            else:
                cannot.append((port, reason))
        else:
            verdict, reason = budget.get("verdict"), None
            if verdict == "over":
                over.append((port, write_io, budget))
            elif verdict == "ok":
                within.append((port, write_io))
            else:
                verdict = "insufficient"
                reason = (budget.get("reasons") or ["warming_up"])[0]
                (frozen if reason == wb.SYNC_DISABLED else warming).append(
                    (port, reason))
        rows.append({
            "instance_id": entry.get("instance_id"),
            "port": port,
            "pid": entry.get("pid"),
            "verdict": verdict,
            "reason": reason,
            "bytes_per_minute": (write_io or {}).get("bytesPerMinute"),
            "mean_bytes_per_publication": (write_io or {}).get(
                "meanBytesPerTick"),
            "bytes_per_minute_limit": budget.get("bytesPerMinuteLimit"),
            "mean_bytes_per_publication_limit": budget.get(
                "meanBytesPerTickLimit"),
        })
    rows.sort(key=lambda row: (row["port"] is None, row["port"] or 0))
    details = {
        "policy_version": wb.POLICY_VERSION,
        "mode": gathered.get("mode"),
        "instances": rows,
        "maintenance": maintenance.as_details(),
    }
    warn = []
    for port, write_io, budget in sorted(over, key=lambda item: item[0] or 0):
        reasons = budget.get("reasons") or []
        if ("publication_over_limit" in reasons
                and "rate_over_limit" not in reasons):
            warn.append(
                f"The running dashboard (port {port}) is writing "
                f"{wb.format_mib(write_io.get('meanBytesPerTick') or 0)} per "
                f"publication, over its "
                f"{wb.format_mib(budget.get('meanBytesPerTickLimit') or 0)} "
                f"per publication budget.")
        else:
            warn.append(
                f"The running dashboard (port {port}) is writing "
                f"{wb.format_mib(write_io.get('bytesPerMinute') or 0)}/min, "
                f"over its "
                f"{wb.format_mib(budget.get('bytesPerMinuteLimit') or 0)}/min "
                f"budget.")
    for port, reason in sorted(cannot, key=lambda item: item[0] or 0):
        warn.append(f"The running dashboard (port {port}) cannot report its "
                    f"disk writes ({_words(reason)}).")
    if maintenance.verdict == "over":
        warn.append(
            f"Transcript maintenance was charged "
            f"{wb.format_size(maintenance.charged_bytes)} over the last "
            f"{wb.format_window_hm(maintenance.window_minutes)}, over its "
            f"{wb.format_size(maintenance.allowance_bytes)} allowance.")
    if warn:
        return CheckResult(
            id=_DISK_WRITES_ID, title=_DISK_WRITES_TITLE, severity="warn",
            summary=" ".join(warn), remediation=_DISK_WRITES_REMEDIATION,
            details=details)
    if within:
        port, write_io = sorted(within, key=lambda item: item[0] or 0)[0]
        summary = (f"Within budget: "
                   f"{wb.format_mib(write_io.get('bytesPerMinute') or 0)}/min "
                   f"over the last 5 minutes.")
    elif warming:
        # PR-8: the first instance's own reason; only `warming_up` is
        # "no samples yet".
        _port, reason = sorted(warming, key=lambda item: item[0] or 0)[0]
        summary = f"Disk writes: {wb.statistic_reason_phrase(reason)}."
    elif unmeasured:
        port, reason = sorted(unmeasured, key=lambda item: item[0] or 0)[0]
        summary = (f"Disk writes: the dashboard on port {port} "
                   f"{_NOT_MEASURABLE_FROM_HERE[reason]}, so it is not "
                   "measured from here.")
    elif frozen:
        # #938: after every dashboard that syncs, because the row names no
        # port here.
        summary = f"Disk writes: {wb.statistic_reason_phrase(frozen[0][1])}."
    elif platform:
        summary = f"Disk writes: unavailable ({_words(platform[0][1])})."
    elif gathered.get("mode") == "error":
        summary = "Disk writes: unavailable (gather failed)."
    elif gathered.get("mode") == "not_probed":
        summary = ("Disk writes: not measured here; run `cctally doctor` to "
                   "check running dashboards.")
    else:
        summary = "No dashboard is running."
    return CheckResult(
        id=_DISK_WRITES_ID, title=_DISK_WRITES_TITLE, severity="ok",
        summary=summary, remediation=None, details=details)


def _evaluate_one(check_id: str, check_fn_name: str,
                  state: DoctorState) -> CheckResult:
    """Invoke a single check evaluator by name, catching any exception so
    one bad check does not crash the whole report. Spec §7.1, §5.4.

    On exception, the synthesized FAIL CheckResult uses the canonical
    dotted ``check_id`` (NOT the function name) so the JSON contract
    (spec §5.2) and fingerprint identity slice (spec §5.5) stay stable
    across success-vs-raise transitions.
    """
    mod = sys.modules[__name__]
    fn = getattr(mod, check_fn_name, None)
    if fn is None:
        return CheckResult(
            id=check_id, title=check_id,
            severity="fail",
            summary=f"evaluator not found: {check_fn_name}",
            remediation="Internal error; see bin/_lib_doctor.py",
            details={"exception": f"NameError: {check_fn_name}"},
        )
    try:
        return fn(state)
    except Exception as exc:  # noqa: BLE001 — deliberate broad catch per spec §7.1
        return CheckResult(
            id=check_id, title=check_id,
            severity="fail",
            summary=f"{type(exc).__name__}: {exc}",
            remediation="See details.exception",
            details={"exception": f"{type(exc).__name__}: {exc}"},
        )


def run_checks(state: DoctorState, *, only=None) -> DoctorReport:
    """Evaluate every check, or only the ids in ``only``."""
    categories: list[CategoryResult] = []
    counts = {"ok": 0, "warn": 0, "fail": 0}
    for cat_id, cat_title, check_specs in _CATEGORY_DEFINITIONS:
        results: list[CheckResult] = []
        for check_id, fn_name in check_specs:
            if only is not None and check_id not in only:
                continue
            if check_id == "pricing.revision" and state.pricing_facts is None:
                continue
            r = _apply_claude_presence(
                check_id, _evaluate_one(check_id, fn_name, state), state)
            r = _name_effective_folder(r, state)
            results.append(r)
            counts[r.severity] = counts.get(r.severity, 0) + 1
        if not results:
            continue
        cat_sev = _max_severity([r.severity for r in results])
        categories.append(CategoryResult(
            id=cat_id, title=cat_title,
            severity=cat_sev,
            checks=tuple(results),
        ))
    overall = _max_severity([c.severity for c in categories])
    return DoctorReport(
        schema_version=SCHEMA_VERSION,
        generated_at=state.now_utc,
        cctally_version=state.cctally_version,
        overall_severity=overall,
        counts=counts,
        categories=tuple(categories),
    )


def _iso_z(d: dt.datetime) -> str:
    """Render a UTC datetime as ISO 8601 with trailing 'Z' (share-v2 convention).

    DELIBERATELY DIVERGES from the canonical ``_lib_json_envelope._iso_z``
    (#279 S6 W4) on two axes and therefore KEEPS this local name (gate F11):
    (1) a NAIVE datetime is treated as UTC via ``replace(tzinfo=utc)`` — the
    canonical's ``astimezone(utc)`` would reinterpret it as host-local; and
    (2) microseconds are preserved via ``isoformat()`` — the canonical floors
    to whole seconds via ``%S``. Renaming this to the canonical would silently
    degrade the doctor block for the cross-module consumers that resolve it by
    name through the sibling loader (``_cctally_tui`` and
    ``_cctally_dashboard_envelope``'s doctor-envelope builders, whose
    try/except swallows a rename). Divergence pinned by
    ``tests/test_lib_doctor.py::test_doctor_iso_z_naive_means_utc_and_keeps_microseconds``.
    """
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    s = d.astimezone(dt.timezone.utc).isoformat()
    return s.replace("+00:00", "Z")


def _serialize_check(c: CheckResult) -> dict:
    out = {
        "id": c.id,
        "title": c.title,
        "severity": c.severity,
        "summary": c.summary,
        "details": c.details,
    }
    if c.remediation and (c.severity != "ok" or c.remediation_on_ok):
        out["remediation"] = c.remediation
    return out


def serialize_json(report: DoctorReport) -> dict:
    """Produce the stable JSON payload per spec §5.1-§5.2.

    Top-level fields are contract; the per-check `details` block is
    unstable (consumers MUST tolerate unknown keys). schema_version
    bumps only on a breaking change to the stable fields.
    """
    return {
        "schema_version": report.schema_version,
        "generated_at": _iso_z(report.generated_at),
        "cctally_version": report.cctally_version,
        "overall": {
            "severity": report.overall_severity,
            "counts": dict(report.counts),
        },
        "categories": [
            {
                "id": cat.id,
                "title": cat.title,
                "severity": cat.severity,
                "checks": [_serialize_check(c) for c in cat.checks],
            }
            for cat in report.categories
        ],
    }


def _identity_slice(report: DoctorReport) -> dict:
    """The fields the fingerprint hashes over. Excludes generated_at,
    cctally_version, summary text, remediation, and the entire details
    block — those carry volatile values that change tick-to-tick even
    when severity doesn't flip. See spec §5.5."""
    return {
        "schema_version": report.schema_version,
        "overall_severity": report.overall_severity,
        "counts": dict(report.counts),
        "checks": [
            [c.id, c.severity]
            for cat in report.categories
            for c in cat.checks
        ],
    }


def fingerprint(report: DoctorReport) -> str:
    """Stable SHA1 over the identity slice. Same identity slice → same
    fingerprint, even when ages and rendered summaries change."""
    payload = json.dumps(_identity_slice(report), sort_keys=True, separators=(",", ":"))
    h = hashlib.sha1(payload.encode("utf-8")).hexdigest()
    return f"sha1:{h}"


def rebuild_worker_aggregate(checks) -> "dict | None":
    """#997 D10: the dashboard aggregate's ``rebuild_worker`` value —
    ``{severity, summary}`` from the ``db.rebuild_worker`` result when it is
    not ok, else ``None`` (also when the check is absent)."""
    for c in checks:
        if c.id == "db.rebuild_worker":
            if c.severity == "ok":
                return None
            return {"severity": c.severity, "summary": c.summary}
    return None


def rebuild_worker_envelope_value(rebuild_workers, now_utc) -> "dict | None":
    """#997 D10: exactly the ``rebuild_worker`` value `envelope_block` would
    carry for these worker snapshots, without the rest of doctor. The
    dashboard's deferred frames use it while every stats open defers."""
    return rebuild_worker_aggregate(
        (rebuild_worker_check(rebuild_workers, now_utc),))


def envelope_block(report: DoctorReport) -> dict:
    """The dashboard envelope's small doctor block for ``report``; the TUI
    precompute and the envelope's inline path both build it here, so the
    two producers stay byte-identical."""
    return {
        "severity": report.overall_severity,
        "counts": dict(report.counts),
        "generated_at": _iso_z(report.generated_at),
        "fingerprint": fingerprint(report),
        "rebuild_worker": rebuild_worker_aggregate(
            c for cat in report.categories for c in cat.checks),
    }


_GLYPH = {"ok": "✓", "warn": "⚠", "fail": "✗"}


def render_text(report: DoctorReport, *, quiet: bool = False, verbose: bool = False) -> str:
    if quiet and verbose:
        raise ValueError("render_text: --quiet and --verbose are mutually exclusive")
    lines: list[str] = []
    ts = _iso_z(report.generated_at).replace("T", " ").replace("Z", " UTC")
    lines.append(f"cctally doctor — {ts}")
    lines.append("")
    for cat in report.categories:
        lines.append(cat.title)
        for c in cat.checks:
            if quiet and c.severity == "ok":
                continue
            glyph = _GLYPH.get(c.severity, "?")
            lines.append(f"  {glyph} {c.title:<24s} {c.summary}")
            if c.remediation:
                # A multi-line remediation (#948: one line per limit) keeps
                # its continuation lines under the arrow.
                lines.append("      → " + c.remediation.replace("\n", "\n        "))
            if verbose and c.details:
                lines.append("      details:")
                for k, v in c.details.items():
                    lines.append(f"        {k}: {v}")
    lines.append("")
    counts = report.counts
    lines.append(
        f"Summary: {counts.get('ok', 0)} OK · "
        f"{counts.get('warn', 0)} WARN · "
        f"{counts.get('fail', 0)} FAIL"
    )
    return "\n".join(lines) + "\n"
