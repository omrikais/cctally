"""Pure query kernel for the conversation viewer endpoints (Plan 2, spec §3).

Takes a sqlite3.Connection over a cache.db that already holds Plan 1's
conversation_messages (+ FTS) and session_entries. No clock, no network, no
global mutation — unit-tested against an in-memory cache.db seeded by
_apply_cache_schema. Three entry points back the three GET routes:
list_conversations (rail), get_conversation (reader), search_conversations.

Cost is joined ONCE per logical assistant turn (msg_id, req_id) to the single
deduped session_entries row (idx_entries_dedup), via the shared pricing helper
— never per physical fragment and never from cost_usd_raw (often NULL).
"""
from __future__ import annotations
import base64 as _base64
import json as _json
import os
import re
import dataclasses
import sqlite3
from datetime import datetime as _datetime, timezone as _timezone

# Public surface (Plan 2): shipped in the npm tarball + brew formula + public
# mirror — imported by the dashboard's conversation endpoints at runtime.

from _lib_pricing import _calculate_entry_cost, _chip_for_model, claude_usage_dict
# #178: the on-demand load-full re-read helper re-stringifies a raw tool_result
# content block the same way the parser does at ingest — reuse the parser's
# _stringify so the full (un-capped) result text matches the cached/capped one.
from _lib_conversation import _stringify
# #217 S1 / U5: the payload-clip helpers moved DOWN into the parser module (low
# in the dependency graph) so _bound_input's total-cap backstop and this module's
# full_payload share one bound-guaranteeing implementation. Imported here
# (query depends on the parser, never the reverse — verified at #217).
from _lib_conversation import _clip_payload_input, _shrink_largest_leaf
# #177 S4: the media-route reader walks a content array with the SAME ordinal
# generator the ingest placeholders used, so "media item N" addresses one item.
from _lib_conversation import iter_media_items
# #186: the marker predicate moved DOWN to the parser layer (the parser now
# classifies command-marker user rows as META at ingest). Re-export the names
# here for back-compat so existing `from _lib_conversation_query import
# _is_system_marker` importers (and the title-skip path below) keep resolving.
from _lib_conversation import _MARKER_TAGS, _MARKER_RE, _is_system_marker
# #188: the slash-command-with-args promotion helper. Used at read time to
# present a legacy/ingested command-marker row carrying a real <command-args>
# prompt as a "You" turn (text=args, command_name badge). Re-exported for the
# back-compat import surface + the consumer in _cctally_cache.py.
from _lib_conversation import _extract_command_invocation, _join_text_blocks
# #186: read-time ANSI strip for rows already indexed with raw SGR (no forced
# re-ingest). Scoped to prose/thinking/title/label — NEVER tool_result (Bash
# AnsiText boundary). Shares the parser's regex so ingest and read-time agree.
from _lib_conversation import _strip_ansi
# #191: harness-injected user-line discriminators — defined in the parser,
# re-exported here so ingest and read-time recovery share one classification.
from _lib_conversation import (
    _is_compaction_body, _is_notification_body, _is_bash_echo_body,
    _strip_remote_control_prefix,
)
# Backgrounded-MCP recovery (spec 2026-07-31): the placeholder/notification
# parsers AND the fail-closed selection rule. The finalize-stage join and
# find_payload's background_result mode both call select_background_joins
# so a card can never display one capped response and load a different full one.
import _lib_background_mcp as _bg

# ── Opt-in phase instrumentation (issue #276, Session C / M5) ────────────────
# This kernel is imported DIRECTLY by several tests (tests/test_conversation_*),
# NOT always through cctally._load_sibling, so it must NOT reach through
# sys.modules["cctally"]._load_sibling("_lib_perf") (Codex F1 — that becomes
# import-order dependent / KeyErrors when the kernel is loaded standalone). It
# instead resolves the SHARED _lib_perf instance so the assemble.* sub-tree
# nests under an endpoint / bench --trace root on the SAME thread-local stack:
# an `import _lib_perf` first (a hit in sys.modules — set by the dashboard's
# _perf_gate / bench pin / conftest — or resolvable via bin/ on sys.path), then
# a __file__-relative path-load registered under "_lib_perf" so later importers
# reuse it, then a no-op shim so a perf-import failure never breaks assembly.
import importlib.util as _importlib_util
import pathlib as _pathlib
import sys as _sys


class _PerfShim:
    """No-op _lib_perf stand-in: phase() returns a context-manager no-op so the
    kernel never hard-fails when the sibling is somehow unloadable."""

    class _NullPhase:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def set_count(self, *_a):
            pass

        def set_meta(self, **_kw):
            pass

    def phase(self, *_a, **_k):
        return self._NullPhase()


_PERF = None


def _perf():
    """Return the shared _lib_perf collector (near-noop when tracing is off)."""
    global _PERF
    if _PERF is None:
        try:
            import _lib_perf as _mod
            _PERF = _mod
        except Exception:
            try:
                _p = _pathlib.Path(__file__).with_name("_lib_perf.py")
                _spec = _importlib_util.spec_from_file_location("_lib_perf", _p)
                _mod = _importlib_util.module_from_spec(_spec)
                _sys.modules.setdefault("_lib_perf", _mod)
                _spec.loader.exec_module(_mod)
                _PERF = _mod
            except Exception:
                _PERF = _PerfShim()
    return _PERF


_TITLE_MAX = 120


def _title_from_text(text) -> str:
    """First non-blank LINE of `text`, trimmed, sliced to _TITLE_MAX with a
    trailing '…' ONLY when truncated (rstrip before the ellipsis). '' if none.
    Semantics IDENTICAL to the client deriveReaderTitle (#165 P2.5)."""
    for line in (text or "").split("\n"):
        s = _strip_ansi(line).strip()   # #186: strip SGR from pre-fix dirty rows
        if s:
            return (s[:_TITLE_MAX].rstrip() + "…") if len(s) > _TITLE_MAX else s
    return ""


# Every Claude Code skill body (Skill-tool-invoked AND SessionStart-injected)
# opens with this preamble line — the entry_type-independent skill discriminator.
_SKILL_PREAMBLE = "Base directory for this skill:"


def _first_nonblank_line(text) -> str:
    """First non-blank, stripped line of `text` ('' if none). Skill detection
    keys on this (NOT a strict body.startswith) so a leading blank text block
    can't hide the preamble (Codex P2.2)."""
    for line in (text or "").split("\n"):
        s = line.strip()
        if s:
            return s
    return ""


def _skill_name_from_preamble(first_line) -> "str | None":
    """`brainstorming` from `Base directory for this skill: …/skills/brainstorming`.
    Basename of the path after the first ':'; None on an empty/degenerate path
    (Codex P2.2) so the client renders a name-less 'Skill content' rather than a
    dangling separator."""
    _, _, rest = first_line.partition(":")
    path = rest.strip().rstrip("/")
    return os.path.basename(path) or None if path else None


def _meta_classify(item, allow_human_fallback):
    """Classify an injected item by its BODY, returning ``(meta_kind, skill_name,
    body)`` or ``None`` to leave it a genuine human turn.

    - skill: first non-blank line is the skill preamble. Fires for a true 'meta'
      row ALWAYS; for a 'human' row ONLY when ``allow_human_fallback`` is set (the
      pre-reingest window). After the reingest a 'human'
      row keeping the preamble is a real user prompt, so it stays a "You" turn
      rather than being hidden in a collapsed skill pill (Codex code-review P1).
    - command: a true 'meta' row ALWAYS, plus — the #186 read-time fallback — a
      'human' row whose body is command plumbing AND whose blocks are all text.
      The marker regex is self-identifying (no read-time-recovery hazard, unlike
      generic injected context), so command recovery for a pre-fix human row is
      ungated by ``allow_human_fallback``. The all-text guard mirrors the ingest
      branch (Codex P1b) so an attachment-bearing row is never folded.
    - context: ONLY for a true 'meta' row (the remaining injected-content case).
      A non-skill, non-command 'human' row stays human — generic injected context
      can't be recovered read-time without isMeta; it lands on the next
      sync-triggered reingest."""
    is_meta = item["kind"] == "meta"
    body = item.get("text") or _join_text_blocks(item.get("blocks"))
    first = _first_nonblank_line(body)
    if first.startswith(_SKILL_PREAMBLE) and (is_meta or allow_human_fallback):
        return ("skill", _skill_name_from_preamble(first), body)
    # Command plumbing: self-identifying, so safe to recover for a pre-fix human
    # row too — but only when ALL blocks are text (mirror the ingest all-text
    # guard so an attachment-bearing row is never folded). Runs ABOVE the
    # not-is_meta guard precisely so a stale entry_type='human' command echo
    # reclassifies read-time (#186).
    all_text = all(b.get("kind") == "text" for b in (item.get("blocks") or []))
    if _is_system_marker(body) and (is_meta or all_text):
        return ("command", None, body)
    if all_text and _is_compaction_body(body):
        return ("compaction", None, body)        # #191
    if all_text and _is_notification_body(body):
        return ("notification", None, body)      # #191
    if all_text and _is_bash_echo_body(body):
        return ("command", None, body)           # #191 (#5 -> System-marker pill)
    if not is_meta:
        return None
    return ("context", None, body)


def _classify_injected_item(it, allow_human_fallback):
    """Say what a `meta` or `human` item of the assembly is, in the item.

    #188: a slash-command invocation carrying a real prompt in <command-args>
    is a USER turn. Promote it BEFORE _meta_classify so it never folds into a
    command-marker pill. Run on the BLOCK-joined text (NOT it["text"]: '' for a
    legacy META row, args post-migration — neither is the raw marker the
    command_name parses from). When it yields non-empty args, present
    kind='human', text=args, and attach the command_name badge (derived from
    the blocks). Idempotent: a migrated entry_type='human' row re-derives the
    same badge. /clear & empty-args/stdout markers yield None and fall through
    to _meta_classify's command/skill/context fold unchanged."""
    inv = _extract_command_invocation(
        it.get("blocks"), _join_text_blocks(it.get("blocks")))
    if inv is not None:
        it["kind"] = "human"
        it["text"] = inv["args"]
        it["command_name"] = inv["name"] or None
        return
    cls = _meta_classify(it, allow_human_fallback)
    if cls is not None:
        meta_kind, skill_name, body = cls
        it["kind"] = "meta"
        it["meta_kind"] = meta_kind
        it["skill_name"] = skill_name
        it["text"] = body


def is_human_turn(entry_type, text, blocks):
    """Whether the assembly shows this `human` or `meta` record as something
    that a person wrote, and not as an empty turn."""
    item = {"kind": entry_type, "text": text, "blocks": blocks}
    _classify_injected_item(item, False)
    return item["kind"] == "human" and bool(
        (_strip_remote_control_prefix(item["text"]) or "").strip())


# #186 belt-and-suspenders, title-only: a deliberately-broader skip predicate
# that drops a title candidate wrapped entirely in `command-*` / `local-command-*`
# plumbing — a tag-name PREFIX shape, NOT the strict known-tag list. The \1
# backref forces each close tag to match its open tag; the unrolled-lazy body is
# linear-time (no ReDoS). Used ONLY in title selection, where being liberal is
# safe: the worst case is the title falls back to the next line or the project
# label — never hiding content (that fold-to-pill decision keeps strict
# `_is_system_marker`, where a false positive WOULD hide real user text). A
# future unrecognized `local-command-foo` tag thus degrades to "skip the title"
# rather than "poison the title."
_CMD_FAMILY_RE = re.compile(
    r"\s*(?:<((?:local-)?command-[a-z-]+)>(?:(?!</\1>)[\s\S])*</\1>\s*)+"
)


def _looks_like_command_plumbing(text) -> bool:
    """Title-only liberal skip: the whole text is one or more
    command-*/local-command-* wrappers (prefix shape). `fullmatch` anchors the
    whole string. See `_CMD_FAMILY_RE`."""
    return bool(text) and _CMD_FAMILY_RE.fullmatch(text) is not None


def _session_ai_titles_map(conn, session_ids):
    """{sid: ai_title} for sessions carrying a TRUTHY ``conversation_ai_titles``
    row (#193).

    Falsey (empty-string) titles are DROPPED — ``ai_title`` is ``NOT NULL`` but
    not non-empty-constrained, so this preserves the prior ``if at:`` guard
    (Codex P1-3) and never suppresses the first-prompt fallback. Tolerates the
    table being absent (pre-migration / :memory:) by returning {}."""
    if not session_ids:
        return {}
    out = {}
    try:
        ph = ",".join("?" for _ in session_ids)
        for sid, at in conn.execute(
            f"SELECT session_id, ai_title FROM conversation_ai_titles "
            f"WHERE session_id IN ({ph})", tuple(session_ids)
        ).fetchall():
            if at:
                out[sid] = at
    except sqlite3.OperationalError:
        pass  # table absent -> {} (caller falls back to the first-prompt title)
    return out


def first_prompt_title(text):
    """The title one main-session human row offers, or None."""
    if _is_system_marker(text) or _looks_like_command_plumbing(text):
        return None
    if (_is_compaction_body(text) or _is_notification_body(text)
            or _is_bash_echo_body(text)):     # #191: never a title
        return None
    return _title_from_text(_strip_remote_control_prefix(text)) or None   # #191: strip the stamp


def _session_rollup_titles_map(conn, session_ids):
    """{sid: title} from the STORED ``conversation_sessions.title`` rollup — the
    first-prompt title #302 materializes so the hot read paths never scan
    records for it. One PK lookup per id.

    Falsey titles are DROPPED (a rollup row exists for every indexed session,
    titled or not), so an untitled session is simply absent. Tolerates the table
    being absent (pre-migration / rebuilding store) by returning {}."""
    if not session_ids:
        return {}
    out = {}
    try:
        ph = ",".join("?" for _ in session_ids)
        for sid, title in conn.execute(
            f"SELECT session_id, title FROM conversation_sessions "
            f"WHERE session_id IN ({ph})", tuple(session_ids)
        ).fetchall():
            if title:
                out[sid] = title
    except sqlite3.OperationalError:
        pass  # table absent -> {} (caller degrades to no title)
    return out


def session_titles_indexed_map(conn, session_ids):
    """{sid: title} composed from INDEXED reads only — the truthy AI title wins,
    else the stored rollup title. It NEVER falls back to a scan of records.

    That bound is the contract: this is what a latency-sensitive, fail-soft
    caller (the dashboard Sessions panel, which reads the transcript store over
    a bounded read-only connection) may run per tick. A session missing from
    both indexes is simply absent — the caller renders its em-dash fallback and
    the next rollup recompute fills it in."""
    if not session_ids:
        return {}
    titles = dict(_session_ai_titles_map(conn, session_ids))
    for sid, t in _session_rollup_titles_map(conn, session_ids).items():
        titles.setdefault(sid, t)   # AI title (truthy) wins; else the rollup
    return titles


def _project_label(cwd) -> str:
    """Basename of the project cwd (dashboard label posture — no reveal). Falls
    back to the raw path for root-ish cwds, '' when absent."""
    if not cwd:
        return ""
    return os.path.basename(cwd.rstrip("/")) or cwd


def _subagent_key(source_path):
    """Privacy-safe subagent-thread identity for the reader. Each subagent (Task)
    invocation writes its own ``agent-<hash>.jsonl``; the main session is
    ``<session_id>.jsonl``. Returns the agent hash (``agent-`` prefix + ``.jsonl``
    suffix stripped; an ``acompact-`` middle is kept), or ``None`` for the main
    file / a non-agent path. We expose ONLY this derived key — never the raw
    absolute ``source_path`` (which leaks home dir / username / encoded project,
    and the conversation routes are LAN-exposable via dashboard.expose_transcripts)."""
    if not source_path:
        return None
    base = os.path.basename(source_path)
    if not base.startswith("agent-"):
        return None
    stem = base[len("agent-"):]
    if stem.endswith(".jsonl"):
        stem = stem[: -len(".jsonl")]
    return stem or None


# §4 1a / #217 S1 U6 — nested (grandchild) subagent result parse. The new Claude
# Code format emits a grandchild's spawn result as STRING content (no structured
# record-level toolUseResult.agentId), with a trailing `agentId: <hash> (use
# SendMessage …)` line and an OPTIONAL `<usage>` totals wrapper. The regex
# constants + the parse rule moved DOWN into the parser (_lib_conversation) so
# the INGEST stamp runs them over the FULL raw before the 16 KB clip (#217 S1
# U6); re-exported here for the read-time fallback over un-reingested rows.
from _lib_conversation import (
    _NESTED_AGENT_ID_RE, _NESTED_USAGE_RE, _nested_agent_stamp_from_text,
)
# #217 S5 F2 — the true per-edit +N/-M stat, recomputed at outline-build time for
# non-truncated edits (the stamped `block["edit_stat"]` only exists on truncated
# inputs, where the bounded copy can't be recounted; Codex P1-7).
from _lib_conversation import _edit_stat_for

# #217 S5 F2 — the files-touched aggregation is DELIBERATELY scoped to the three
# named edit tools, NOT `_lib_conversation._FILE_TOUCH_TOOLS` (which also includes
# NotebookEdit — rare; out of scope, Codex P2-4). Lower-cased for case-insensitive
# block-name matching.
_EXPORT_EDIT_TOOLS = {"edit", "multiedit", "write"}


def _collect_files(items):
    """Whole-session files-touched aggregation (#217 S5 F2, spec §2).

    For every Edit / MultiEdit / Write ``tool_call`` block (NOT NotebookEdit —
    the narrower set is deliberate, Codex P2-4) carrying a string ``file_path``,
    emit one ``touch`` per call and a per-path running ``+N/-M`` sum, preserving
    first-touch document order. The signed stat is the stamped ``edit_stat`` when
    present (truncated inputs), else a recompute via ``_edit_stat_for``; when
    NEITHER is available the touch is STILL listed with ``add``/``del`` = ``None``
    and the file total sums only the known values (``None`` only when every touch
    is unknown — Codex P1-7). Pure over the assembled ``items``.
    """
    order, agg = [], {}
    for it in items:
        anchor_uuid = it["anchor"]["uuid"]
        for b in it.get("blocks", []):
            if b.get("kind") not in ("tool_call", "tool_use"):
                continue
            nm = (b.get("name") or "").lower()
            if nm not in _EXPORT_EDIT_TOOLS:
                continue
            inp = b.get("input")
            path = inp.get("file_path") if isinstance(inp, dict) else None
            if not isinstance(path, str) or not path:
                continue
            st = b.get("edit_stat")
            if st is None:
                st = _edit_stat_for(b.get("name"), inp)
            add = st.get("add") if isinstance(st, dict) else None
            dele = st.get("del") if isinstance(st, dict) else None
            if path not in agg:
                agg[path] = {"path": path, "add": None, "del": None, "touches": []}
                order.append(path)
            entry = agg[path]
            entry["touches"].append({
                "uuid": anchor_uuid,
                "tool_use_id": b.get("tool_use_id") or b.get("id"),
                "op": nm,
                "add": add,
                "del": dele,
            })
            if add is not None:
                entry["add"] = (entry["add"] or 0) + add
            if dele is not None:
                entry["del"] = (entry["del"] or 0) + dele
    return [agg[p] for p in order]


def _task_completion(items):
    """Whole-session task-completion detection (#217 S5 F7, spec §3).

    Scan the assembled ``items`` in document order, MAIN THREAD ONLY
    (``subagent_key is None`` AND not ``is_sidechain`` — Codex P1-1, because
    ``_fold_task_runs`` keeps task state PER subagent thread, so a global
    last-snapshot could describe a subagent's checklist rather than the
    session's). Take the LAST main-thread block carrying a folded
    ``task_snapshot`` (the Task* family, stamped by ``_fold_task_runs``) or a
    legacy ``TodoWrite`` (``name == "TodoWrite"``, ``input.todos``). Returns
    ``{all_done, total, completed, anchor_uuid}`` or ``None`` when the
    main thread has no tasks. Pure over the assembled ``items``.
    """
    final = None
    final_uuid = None
    for it in items:
        if it.get("subagent_key") is not None or it.get("is_sidechain"):
            continue
        for b in it.get("blocks", []):
            if b.get("kind") not in ("tool_call", "tool_use"):
                continue
            snap = b.get("task_snapshot")
            if snap is None and b.get("name") == "TodoWrite":
                inp = b.get("input")
                snap = inp.get("todos") if isinstance(inp, dict) else None
            if isinstance(snap, list):
                final = snap
                final_uuid = it["anchor"]["uuid"]
    if not final:
        return None
    total = len(final)
    completed = sum(1 for t in final
                    if isinstance(t, dict) and t.get("status") == "completed")
    return {"all_done": total > 0 and completed == total,
            "total": total,
            "completed": completed,
            "anchor_uuid": final_uuid}


def _parse_nested_agent_result(text):
    """Read-time fallback for nested (grandchild) subagent results on rows that
    were ingested BEFORE the #217 S1 U6 structured stamp (un-reingested history).
    Delegates to the parser's single-source rule over the (already-clipped) block
    text — so a >16 KB result whose `agentId:` trailer was cut survives only via
    the ingest stamp + the migration-017 offset-0 reingest, never here. Returns
    (agent_id, meta) or None when no `agentId:` is present. Linking on `agentId`
    ALONE is sufficient (Codex P1-B)."""
    return _nested_agent_stamp_from_text(text)


def _iso_ms(ts):
    """Epoch milliseconds for an ISO-8601 timestamp string (tolerant of a
    trailing 'Z'); None on parse failure. Used by §4 1c derived-duration."""
    if not ts:
        return None
    try:
        dt = _datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def _entry_cost(
    model, inp, out, cc, cr, cost_usd_raw, *, cc_1h, speed, request_at
) -> float:
    """Cost for one session_entries row via the shared pricing helper. Tokens →
    the helper's usage dict. cost_usd_raw is passed as the optional override the
    helper already understands (it is often NULL — never the primary source).

    `cc_1h` (#195) is a REQUIRED keyword, inherited verbatim from
    `claude_usage_dict`: this is a thin shim over the builder, so a default here
    would re-open the exact hazard the builder's required keyword closes — a
    caller that forgets the split does not raise, it silently prices every
    1-hour cache write at the 5-minute rate. Pass an explicit None for a
    genuinely unknown split; that reads as a declaration at the call site.
    `request_at` (#1231), the row's `timestamp_utc`, is required for the same
    reason."""
    usage = claude_usage_dict(
        input_tokens=inp, output_tokens=out, cache_creation_tokens=cc,
        cache_read_tokens=cr, cache_1h_tokens=cc_1h, speed=speed)
    return _calculate_entry_cost(
        model or "", usage, cost_usd=cost_usd_raw, request_at=request_at)


# --- Cache-failure detection (spec §1) -------------------------------------
# A prompt-cache "failure" is an assistant turn that re-creates the bulk of its
# cached prefix instead of reading it: cache_read collapses while cache_creation
# balloons, re-billing those tokens at the higher cache-WRITE rate. We flag only
# clear mid-session prefix losses (the Conservative profile, ~1 per session).
#
# Thresholds (maintainer-tunable module constants, NOT user config). Rationale
# from a scan of 58 recent sessions (spec Evidence): a 0.5 running-max-collapse
# threshold sits in the wide empty gap between the worst healthy turn and the
# mildest failure, and the recreated-fraction guard (0.75) sits in the matching
# fraction gap (healthy max 0.723 < 0.75 <= failure min 0.759), both with margin.
_CACHE_FAILURE_COLLAPSE_FRACTION = 0.5   # cache_read must fall to <= half the prior running-max
_CACHE_FAILURE_RECREATE_FRACTION = 0.75  # >= 75% of THIS turn's context freshly created
_CACHE_FAILURE_CACHE_FLOOR = 20_000      # prior cache must be meaningful to "lose"
_CACHE_FAILURE_CREATE_FLOOR = 20_000     # the re-creation must be substantial / real cost


def _cache_failure_wasted_usd(model, lost, *, speed, prompt_tokens, request_at):
    """Marginal extra paid by re-creating `lost` previously-cached tokens at the
    cache-WRITE rate instead of reading them at the cache-READ rate. Reuses the
    pricing chokepoint `_calculate_entry_cost` (zero on unknown models — the
    helper emits its own one-shot stderr warning, never raises). NEVER summed into
    any cost-snapshot / budget / reconciled figure — a display-only estimate.
    The lost-prefix subset has no authoritative mapping to the source row's
    5m/1h write buckets, so this preserves the existing 5m estimate while
    applying the retained effective speed tier.

    `prompt_tokens` (REQUIRED, #929) is the SOURCE request's real prompt total
    (input + cache creation + cache read). Both synthetic calls pass it as
    `prompt_tokens_for_tier`, so a prompt-length-priced card (Claude Haiku 5.5,
    Claude Sonnet 4 and 4.5, Claude 4.6 until March 2026) bills the subset at
    the card the real request selected, never at the card the smaller subset
    would select on its own. `request_at` (REQUIRED, #1231) is the time of that
    request's accounting row, not of the message fragment the turn is anchored
    to, which can be earlier."""
    write = _calculate_entry_cost(
        model or "",
        claude_usage_dict(
            cache_1h_tokens=None, speed=speed, cache_creation_tokens=lost
        ),
        prompt_tokens_for_tier=prompt_tokens,
        request_at=request_at,
    )
    read = _calculate_entry_cost(
        model or "",
        claude_usage_dict(
            cache_1h_tokens=None, speed=speed, cache_read_tokens=lost
        ),
        prompt_tokens_for_tier=prompt_tokens,
        request_at=request_at,
    )
    return write - read


def _cache_read_saved_usd(
    model, cache_read, *, speed, prompt_tokens, request_at
):
    """Marginal USD the cache SAVED this turn: the `cache_read` prefix priced at
    the full input rate minus its actual cache-READ rate. Display-only (same
    caveat as `_cache_failure_wasted_usd`): NEVER summed into a cost-snapshot /
    budget / reconciled figure. `input_tokens` and `cache_read_input_tokens` are
    independent keys in the Claude `_calculate_entry_cost` (no subset
    subtraction), so passing each alone yields the two rates cleanly.

    `prompt_tokens` (REQUIRED, #929) is the source request's real prompt total,
    passed to both calls as `prompt_tokens_for_tier`, and `request_at`
    (REQUIRED, #1231) is its time, both exactly as in
    `_cache_failure_wasted_usd`."""
    full = _calculate_entry_cost(
        model or "",
        claude_usage_dict(
            cache_1h_tokens=None, speed=speed, input_tokens=cache_read
        ),
        prompt_tokens_for_tier=prompt_tokens,
        request_at=request_at,
    )
    read = _calculate_entry_cost(
        model or "",
        claude_usage_dict(
            cache_1h_tokens=None, speed=speed, cache_read_tokens=cache_read
        ),
        prompt_tokens_for_tier=prompt_tokens,
        request_at=request_at,
    )
    return full - read


# A normalized cache-failure event. ``compaction`` marks a context-compaction
# boundary (resets the running-max); otherwise it is an assistant-token event
# carrying its per-thread/per-model key + the cache_creation/cache_read signal.
# Both the full-assembly stamp path and the lightweight rebuild-count path build
# a document-ordered list of these and feed it to the ONE predicate below — the
# rule is implemented exactly once (U1, #217 S1).
class _CFEvent:
    __slots__ = ("compaction", "key", "cc", "cr", "model", "speed")

    def __init__(
        self, *, compaction=False, key=None, cc=0, cr=0, model=None, speed=None
    ):
        self.compaction = compaction
        self.key = key
        self.cc = cc
        self.cr = cr
        self.model = model
        self.speed = speed


def _iter_cache_failures(events):
    """The single cache-failure rule (spec §1), as a generator over a
    document-ordered ``_CFEvent`` stream. Yields ``(index, prev_cached, lost,
    model, speed)`` for each FLAGGED assistant event — ``index`` is the event's
    position in ``events`` so a caller can map a flag back to its source item.

    Maintains a running-max of ``cache_read`` keyed by the event's ``key``
    (``(subagent_key, model)`` — ``None`` subagent_key = main session). The key
    is per-thread AND per-model because Anthropic prompt caches are model-
    specific: a model switch within a thread legitimately starts a fresh cache
    (cr ~ 0) and must not read as a loss, and the compound key makes that the
    first event under its own key (no prior rm). The whole map is RESET on a
    compaction event, since compaction legitimately invalidates the prefix and
    the post-compaction re-prime is not a failure.

    For each assistant event — cc, cr, and rm (the running-max for this key
    BEFORE this event) — flag iff rm >= CACHE_FLOOR and cc >= CREATE_FLOOR and
    cr <= COLLAPSE_FRACTION*rm and cc/(cc+cr) >= RECREATE_FRACTION. The fourth
    term keeps the rule aligned with the Evidence: it requires that most of THIS
    event's context was freshly created, not merely that cache_read dipped. After
    the check, ``running_max[key] = max(rm, cr)`` (a failure's small cr never
    lowers the high-water mark; the next healthy event re-establishes it).

    ``lost`` is the lost-prefix basis (NOT raw cc, which over-counts when the
    turn also writes genuinely-new cacheable content): ``min(cc, max(0,
    rm - cr))``. Order-dependent by construction; run over document-ordered
    events."""
    running_max = {}   # (subagent_key, model) -> high-water cache_read
    for i, ev in enumerate(events):
        if ev.compaction:
            # Reset the whole map (compaction invalidates every thread's prefix
            # in this session view; a per-key reset would need a thread tag the
            # meta row does not reliably carry).
            running_max.clear()
            continue
        cc, cr = ev.cc, ev.cr
        rm = running_max.get(ev.key, 0)
        total = cc + cr
        if (rm >= _CACHE_FAILURE_CACHE_FLOOR
                and cc >= _CACHE_FAILURE_CREATE_FLOOR
                and cr <= _CACHE_FAILURE_COLLAPSE_FRACTION * rm
                and total > 0
                and cc / total >= _CACHE_FAILURE_RECREATE_FRACTION):
            lost = min(cc, max(0, rm - cr))
            yield (i, rm, lost, ev.model, ev.speed)
        running_max[ev.key] = max(rm, cr)


def _cache_failure_count_over_events(events) -> int:
    """Count of flagged events in a normalized ``_CFEvent`` stream (the pure
    predicate the lightweight rebuild-count path consumes). Single source of
    truth — shares ``_iter_cache_failures`` with the full-assembly stamp."""
    return sum(1 for _ in _iter_cache_failures(events))


def _cache_failure_events_from_items(items):
    """Build the document-ordered ``_CFEvent`` stream from assembled reader
    ``items`` plus a parallel ``sources`` list (the source item per event, for
    stamping). A compaction event per ``meta``/``compaction`` item; an assistant-
    token event per assistant item carrying a ``tokens`` dict. Items lacking a
    ``tokens`` dict (no session_entries row, or non-assistant non-compaction
    items) emit NOTHING and so neither flag nor move the running-max — exactly
    the pre-U1 skip behavior."""
    events = []
    sources = []   # parallel list: the source item per event (for stamping)
    for it in items:
        if it.get("kind") == "meta" and it.get("meta_kind") == "compaction":
            events.append(_CFEvent(compaction=True))
            sources.append(it)
            continue
        if it.get("kind") != "assistant":
            continue
        tok = it.get("tokens")
        if not isinstance(tok, dict):
            continue                      # no session_entries row -> skip
        events.append(_CFEvent(
            key=(it.get("subagent_key"), it.get("model")),
            cc=tok.get("cache_creation", 0) or 0,
            cr=tok.get("cache_read", 0) or 0,
            model=it.get("model"),
            speed=it.get("_speed")))
        sources.append(it)
    return events, sources


def _stamp_cache_failures(items):
    """Stamp ``item["cache_failure"]`` on each assistant turn that re-creates the
    bulk of its cached prefix instead of reading it (spec §1). Mutates `items` in
    place; healthy turns are left WITHOUT the key (absent, not zero — matching the
    ``tokens?`` "absent, not zero" convention).

    Builds a document-ordered ``_CFEvent`` stream from the items (a compaction
    event per compaction-meta, an assistant-token event per token-bearing
    assistant turn) and runs the SAME ``_iter_cache_failures`` rule the
    lightweight rebuild-count path uses (single source of truth — the rule lives
    in exactly one place; U1). The payload is computed here on the lost-prefix
    basis (NOT raw cc, which would over-count when the turn also writes
    genuinely-new cacheable content that was never cached):
        lost            = min(cc, max(0, rm - cr))
        tokens_recreated = lost
        prev_cached      = rm
        est_wasted_usd   = write(lost) - read(lost)
    """
    events, sources = _cache_failure_events_from_items(items)
    for idx, prev_cached, lost, model, speed in _iter_cache_failures(events):
        # #929, #1231: the flagged request's REAL prompt and time select the
        # pricing card, not the lost-prefix subset being priced.
        tok = sources[idx].get("tokens") or {}
        prompt_tokens = ((tok.get("input", 0) or 0)
                         + (tok.get("cache_creation", 0) or 0)
                         + (tok.get("cache_read", 0) or 0))
        sources[idx]["cache_failure"] = {
            "tokens_recreated": lost,
            "prev_cached": prev_cached,
            "est_wasted_usd": _cache_failure_wasted_usd(
                model, lost, speed=speed, prompt_tokens=prompt_tokens,
                request_at=sources[idx].get("_request_at"),
            ),
        }


def parse_blocks_json(blocks_json):
    """A normalized blocks list, or `[]` for anything that is not one.

    Ingest writes a JSON array of block objects, but nothing in the schema
    enforces the element shape. The shared text join skips malformed elements;
    stricter semantic consumers validate separately. A bare string can still
    make command-invocation normalization raise `AttributeError`, which the
    diagnosis contains as `calculation_failed` (#620 S3 R1).
    """
    try:
        parsed = _json.loads(blocks_json or "[]")
    except (ValueError, TypeError):
        return []
    return parsed if isinstance(parsed, list) else []


def is_compaction_blocks(text, parsed_blocks):
    """The ONE read-time compaction predicate, over parsed blocks.

    Compaction leaves exactly one retained signal and it is not the flag:
    `isCompactSummary` is consumed at ingest, sets `entry_type = META` and
    blanks `text`, and is never persisted. What survives is the summary body
    inside `blocks_json`, so detection is sentinel inference over the body
    reconstructed from it — mirroring the assembly meta-classify, which
    requires an all-text body that reads as a compaction summary and is not a
    slash-command invocation.

    The all-text guard is evaluated FIRST and rejects a malformed element,
    which is what keeps a bare string in the array from raising through
    `_join_text_blocks`.
    """
    blocks = parsed_blocks or []
    if not all(isinstance(b, dict) and b.get("kind") == "text" for b in blocks):
        return False
    body = text or _join_text_blocks(blocks)
    return bool(_is_compaction_body(body)
                and _extract_command_invocation(blocks, body) is None)


def is_compaction_row(text, blocks_json):
    """`is_compaction_blocks` over a raw `blocks_json` column value."""
    return is_compaction_blocks(text, parse_blocks_json(blocks_json))


def _cache_failure_turn_keys(rows):
    """The deduped assistant turn keys this stream will need tokens for.

    The same list ``fold_claude_cache_failure_events`` builds internally, in
    the same first-occurrence order, derived here so the wrapper can prefetch
    the usage map.
    """
    seen_uuid = set()
    seen_keys = set()
    keys = []
    for row in rows:
        u = row[1]
        if u in seen_uuid:
            continue
        seen_uuid.add(u)
        if row[2] == "assistant" and row[6] is not None:
            key = (row[6], row[7])
            if key not in seen_keys:
                seen_keys.add(key)
                keys.append(key)
    return keys


def fold_claude_cache_failure_events(rows, usage_map, *, with_sources=False,
                                     is_compaction=is_compaction_row):
    """Build the document-ordered ``_CFEvent`` stream WITHOUT a
    full ``_assemble_session`` (U1, #217 S1). Skips the expensive assembly work
    (no ``blocks_json`` body parse, no tool-result folding, no meta-classify /
    ANSI strip, no subagent correlation) but faithfully reproduces the canonical
    normalization the cache-failure predicate depends on:

      - UUID dedup: canonical row per ``(session_id, uuid)`` = first occurrence
        in (timestamp_utc, id) order (a replay carries the original uuid);
      - turn grouping by ``(msg_id, req_id)``: an assistant turn — possibly split
        across non-consecutive fragments interleaved by a tool_result — emits ONE
        event at the FIRST fragment's position, with cost-once-per-(msg_id,req_id)
        token attribution from the deduped session_entries row;
      - first-prose MODEL promotion: the turn's model is the FIRST prose-bearing
        fragment's model (the canonical anchor), matching ``_build_turn`` /
        ``_fold_fragment``; a turn with no prose keeps its seed fragment's model;
      - seed ``source_path -> subagent_key`` derivation (``_subagent_key``);
      - compaction-reset detection: an ``entry_type in ('meta','human')`` row
        whose all-text body is a compaction summary (``_is_compaction_body``)
        and which is NOT a slash-command invocation — mirroring the assembly
        meta-classify — emits a compaction event.

    The event ORDER is the turn's first-fragment document position, byte-for-byte
    the order ``_assemble_session`` walks (which emits each turn item at its first
    fragment, and each meta/human row at its own position). That preserves the
    running-max walk the predicate requires.
    """
    seen_uuid = set()
    logical = []
    for row in rows:
        u = row[1]
        if u in seen_uuid:
            continue            # UUID dedup: keep the first (canonical) occurrence
        seen_uuid.add(u)
        logical.append(row)

    # Group assistant turns by (msg_id, req_id) at the first-fragment position;
    # later same-key fragments fold their model (first-prose promotion) without
    # adding a second event. A `None`-msg_id assistant row carries no turn key and
    # no session_entries cost, so it never contributes a token event.
    events = []
    sources = []                # parallel: the turn key per assistant event
    turn_index = {}             # (msg_id, req_id) -> index into events
    turn_has_prose = {}         # (msg_id, req_id) -> bool (model promoted yet?)
    for (rid, u, etype, text, blocks, model, msg_id, req_id,
         source_path) in logical:
        if etype == "assistant" and msg_id is not None:
            key = (msg_id, req_id)
            frag_text = (text or "").strip()
            ev_idx = turn_index.get(key)
            if ev_idx is None:
                ev_idx = len(events)
                turn_index[key] = ev_idx
                ev = _CFEvent(key=(_subagent_key(source_path), model),
                              model=model)
                events.append(ev)
                sources.append(key)
                # The seed model holds until the first prose fragment promotes it.
                turn_has_prose[key] = bool(frag_text)
            else:
                ev = events[ev_idx]
                # First prose fragment promotes the turn's model anchor. The full
                # path (`_build_turn`) SEEDS subagent_key from the first fragment
                # and re-promotes ONLY the model; mirror that here by keeping the
                # seeded `ev.key[0]` and re-promoting just the model (#218 I-A.1).
                # subagent_key is per-file-invariant across a turn's fragments (one
                # (msg_id,req_id) = one file), so this matches in all real data and
                # is exact structural parity for the engineered cross-file split.
                if not turn_has_prose.get(key) and frag_text:
                    ev.key = (ev.key[0], model)
                    ev.model = model
                    turn_has_prose[key] = True
        elif etype in ("meta", "human"):
            # Mirror the assembly meta-classify's compaction branch: an all-text
            # body that is a compaction summary AND is not a slash-command
            # invocation. A command invocation (#188) is promoted to a human turn
            # BEFORE meta-classify, so a body carrying <command-args> never reads
            # as compaction; compaction bodies have no <command-args>, so in
            # practice the invocation check is a faithful belt-and-suspenders.
            if is_compaction(text, blocks):
                events.append(_CFEvent(compaction=True))
                sources.append(None)
        # tool_result rows and null-msg_id assistant rows carry no token event.

    # Cost-once token attribution: ONE deduped session_entries row per
    # (msg_id, req_id) — the same map the full path stamps from. An assistant
    # turn key absent from session_entries carries NO tokens, so its event is
    # dropped (neither flags nor moves the running-max) — parity with
    # _cache_failure_events_from_items's `tokens` skip.
    usage = usage_map
    filtered = []
    filtered_sources = []      # parallel: the turn key per emitted event
    si = 0
    for ev in events:
        if ev.compaction:
            filtered.append(ev)
            filtered_sources.append(None)
            si += 1
            continue
        key = sources[si]
        si += 1
        tok = usage.get(key)
        if tok is None:
            continue            # no session_entries row -> skip (don't move max)
        ev.cc = tok.get("cache_creation", 0) or 0
        ev.cr = tok.get("cache_read", 0) or 0
        filtered.append(ev)
        filtered_sources.append(key)
    # `with_sources` mirrors `_cache_failure_events_from_items`, which has always
    # returned `(events, sources)`. `_iter_cache_failures` yields the flagged
    # event's INDEX, so without the parallel list a caller cannot say which turn
    # was flagged — which is exactly what the diagnosis has to publish. Default
    # off, so every existing caller keeps the bare list it always received.
    if with_sources:
        return filtered, filtered_sources
    return filtered


def _turn_cost_rows_for_keys(conn, keys, *, accounts=None):
    """{(msg_id, req_id): (cost_usd, mutation_seq)} for the given turn keys,
    joined ONCE to the deduped session_entries row per (msg_id, req_id) (#217 S1
    / U7b — the SINGLE cost-attribution chokepoint ``_turn_cost_map`` and
    ``_turn_costs_for_keys`` share, so the cost-once-per-turn rule is never
    reimplemented).

    NULL-filters the keys, chunks the OR-of-pairs to stay well under SQLite's
    variable limit, and computes each cost via the shared pricing helper
    (honoring a vendor ``cost_usd_raw`` override). Keys absent from
    session_entries (e.g. ``<synthetic>`` walker-skipped rows) are simply not
    present in the result -> cost 0 by omission. ``mutation_seq`` (#1068 D2) is
    the row's accounting sequence stamp, None when the row carries none or the
    store predates the column. ``accounts`` is a set that gets the account of
    every row, None for a row without one."""
    rows = {}
    norm = [(m, r) for (m, r) in keys if m is not None and r is not None]
    if not norm:
        return rows
    base = ("SELECT msg_id, req_id, model, input_tokens, output_tokens, "
            "cache_create_tokens, cache_read_tokens, cost_usd_raw, "
            "cache_create_1h_tokens, speed, timestamp_utc, "
            + ("NULL" if accounts is None else "account_key"))
    with_seq = True
    for i in range(0, len(norm), 400):
        chunk = norm[i:i + 400]
        cond = " OR ".join("(msg_id=? AND req_id=?)" for _ in chunk)
        params = [v for pair in chunk for v in pair]
        if with_seq:
            try:
                cur = conn.execute(
                    base + ", mutation_seq FROM session_entries WHERE " + cond,
                    params)
            except sqlite3.OperationalError as exc:
                if "mutation_seq" not in str(exc):
                    raise
                with_seq = False
        if not with_seq:
            cur = conn.execute(
                base + ", NULL FROM session_entries WHERE " + cond, params)
        for (m, r, model, inp, out, cc, cr, raw, cc1h, speed, at, account,
             seq) in cur:
            if accounts is not None:
                accounts.add(account)
            rows[(m, r)] = (
                _entry_cost(model, inp, out, cc, cr, raw, cc_1h=cc1h,
                            speed=speed, request_at=at),
                seq,
            )
    return rows


def _turn_costs_for_keys(conn, keys):
    """{(msg_id, req_id): cost_usd} — the cost projection of
    ``_turn_cost_rows_for_keys``. Parity guard:
    ``test_session_and_turn_cost_map_share_helper_parity``."""
    return {key: row[0]
            for key, row in _turn_cost_rows_for_keys(conn, keys).items()}


def _models_main_first(rows):
    """Order distinct non-null models so MAIN-SESSION models sort first, then
    models that appear ONLY in subagent / sidechain threads; alphabetical within
    each group. ``rows`` is an iterable of ``(model, source_path, is_sidechain)``.

    A model is "main" iff it appears in at least one row that is neither a
    subagent file (``_subagent_key(source_path) is None``) nor a sidechain
    (``not is_sidechain``) — the exact negation of the subagent/sidechain
    predicate used elsewhere in this module. A model used in BOTH the main
    session AND a subagent counts as MAIN (it's a model the user actually drove
    the session with). This is what makes the reader header + browse-rail chip
    surface the real primary model (e.g. opus) first when the main session
    spawned haiku subagents, rather than the alphabetical-first model — pre-fix
    a plain ``sorted()`` ranked ``haiku`` ahead of ``opus`` (#243)."""
    main, sub = set(), set()
    for model, source_path, is_sidechain in rows:
        if not model:
            continue
        if _subagent_key(source_path) is None and not is_sidechain:
            main.add(model)
        else:
            sub.add(model)
    return sorted(main) + sorted(sub - main)


def _session_latest_cwd_map(conn, session_ids):
    """{session_id: cwd}: each listed conversation's latest folder, the one its
    project label comes from."""
    out = dict.fromkeys(session_ids)
    ids = list(out)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        out.update(conn.execute(
            "SELECT session_id, cwd FROM conversation_sessions "
            "WHERE session_id IN (%s)" % ",".join("?" for _ in chunk), chunk))
    return out


def session_source_paths(conn, session_id):
    """Distinct JSONL source files backing one session — the file-set the
    live-tail watch loop polls (spec §2.3). Reads ``conversation_messages``,
    the reader's own source of truth, NOT ``session_files`` (whose ``session_id``
    is lazy / filename-fallback). Returns a list of path strings; empty for an
    unknown or not-yet-ingested session.
    """
    rows = conn.execute(
        "SELECT DISTINCT source_path FROM conversation_messages "
        "WHERE session_id=? AND source_path IS NOT NULL",
        (session_id,)).fetchall()
    return [r[0] for r in rows]


# Rail sort keys, in the columns of ``conversation_sessions``.
_SORTS = {
    "recent": "last_activity_utc DESC, session_id DESC",
    "oldest": "started_utc ASC, session_id ASC",
    # #217 S4 / I-2.1: stored-column rollup sorts. Each tie-broken by
    # session_id for stable pagination. ``project`` uses an explicit CASE so a
    # NULL label (not-yet-filled row) or '' (the no-cwd _project_label(None)
    # sentinel) sorts LAST — a plain COLLATE NOCASE ASC would put them first.
    "cost": "cost_usd DESC, session_id DESC",
    "messages": "msg_count DESC, session_id DESC",
    "project": ("CASE WHEN project_label IS NULL OR project_label = '' "
                "THEN 1 ELSE 0 END, project_label COLLATE NOCASE ASC, "
                "session_id ASC"),
}


# --- Browse-list filter predicates (spec §2) ------------------------------
# Every axis is a value stored per conversation, so each is a parameterized WHERE
# pushed BEFORE LIMIT/OFFSET (pagination stays correct over the filtered set).
# The date predicate compares against the stored last_activity_utc string, so the
# caller MUST pass UTC-ISO bounds in the same format (...Z) — see
# bin/_lib_dashboard_dates.parse_filter_date_range.
_FILTER_KEYS = ("date_from", "date_to", "projects",
                "cost_min", "cost_max", "rebuild_min", "models")


# The distinct models stored per listed conversation. On an account-scoped
# connection the scope's own TEMP rows answer, so the model filter and the model
# facets agree on every connection and cost a scan of the conversations, not of
# their messages (#1073).
_SESSION_MODELS = (
    "FROM conversation_sessions AS s, json_each(s.models_json) AS j "
    "WHERE s.models_json IS NOT NULL"
)


def _model_clause(conn, families):
    """Resolve a model-family filter to a ``session_id`` predicate fragment
    (#278 Theme C). Returns ``(clause_sql, params)``:

      * ``families`` falsy (axis ABSENT)         -> ``("", [])``  (no restriction).
      * ``families`` present, resolves to ids    -> a ``session_id IN (subquery)``
        predicate over the models stored per conversation.
      * ``families`` present, resolves to NO ids -> a match-NOTHING predicate.

    The middle/last split is load-bearing: an axis that is PRESENT but matches no
    models (a family with no sessions, an 'other'/synthetic-only selection, a
    typo'd family in a hand-crafted URL) must restrict to ZERO rows, never widen
    to everything. Family classification goes through ``_chip_for_model`` — the
    SAME classifier ``list_conversation_facets`` uses — so a family's facet count
    equals the rows its chip yields, and 'any appearance' semantics + correct
    'other'-exclusion come for free. 'other' is never emitted by the client, but a
    hand-crafted models=other would collect unknown-family model ids
    (``_chip_for_model`` returns 'other' for unrecognized ids); it is simply not a
    normal selectable family."""
    if not families:
        return "", []
    wanted = set(families)
    ids = sorted(
        m for (m,) in conn.execute("SELECT DISTINCT j.value " + _SESSION_MODELS)
        if _chip_for_model(m) in wanted
    )
    if not ids:
        # Present-but-empty: match nothing (NOT ("", []) which would be unfiltered).
        return "0", []
    return (
        "session_id IN (SELECT s.session_id " + _SESSION_MODELS
        + " AND j.value IN (%s))" % ",".join("?" for _ in ids),
        ids,
    )


def _rollup_where(filters, model_clause=("", [])):
    """(sql_fragment, params) for the ROLLUP branch — all four axes are stored
    columns. Returns (" WHERE ...", [params]) or ("", []) when no axis is set.
    Project IN-list naturally excludes empty/NULL project_label (neither the ''
    no-cwd sentinel nor a NULL not-yet-filled row matches a real label).

    The date axis is HALF-OPEN: ``date_from`` is an inclusive start-of-day lower
    bound (``>=``) and ``date_to`` is the EXCLUSIVE start-of-next-day upper bound
    (``<``) emitted by ``_lib_dashboard_dates.parse_filter_date_range``. The
    strict ``<`` is load-bearing: it makes the lex compare against the stored
    mixed-precision ``last_activity_utc`` (whole-second AND millisecond ``...Z``)
    chronologically correct at the day edge (review Finding 1).

    ``model_clause`` (#278 Theme C) is the precomputed ``(clause_sql, params)``
    from ``_model_clause`` — resolved ONCE per request by the caller (which has
    ``conn``), so ``_rollup_where`` stays connection-free. The model predicate is
    a ``session_id IN (…)`` fragment that ANDs cleanly into the rollup WHERE."""
    clauses, params = [], []
    if filters["date_from"] is not None:
        clauses.append("last_activity_utc >= ?"); params.append(filters["date_from"])
    if filters["date_to"] is not None:
        clauses.append("last_activity_utc < ?"); params.append(filters["date_to"])
    if filters["projects"]:
        ph = ",".join("?" for _ in filters["projects"])
        clauses.append("project_label IN (%s)" % ph); params.extend(filters["projects"])
    if filters["cost_min"] is not None:
        clauses.append("cost_usd >= ?"); params.append(filters["cost_min"])
    if filters["cost_max"] is not None:
        clauses.append("cost_usd <= ?"); params.append(filters["cost_max"])
    if filters["rebuild_min"] is not None:
        clauses.append("cache_rebuild_count >= ?"); params.append(filters["rebuild_min"])
    mc_sql, mc_params = model_clause
    if mc_sql:
        clauses.append(mc_sql); params.extend(mc_params)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def _resolve_search_session_filter(conn, filters):
    """Resolve the filtered-search session-scope restriction (#217 S2 /
    Filtered-search). Returns ``(subquery_sql, params)`` where ``subquery_sql``
    is a complete ``"SELECT session_id FROM ... "`` the caller wraps as
    ``" AND <col> IN (<subquery_sql>)"``, or ``""`` (no restriction) when no axis
    is set. The restriction is the browse rail's own, ``_rollup_where``, so a
    session whose match is old but whose activity is in-window stays."""
    if not any(filters[k] is not None for k in _FILTER_KEYS):
        return "", []
    where, params = _rollup_where(
        filters, _model_clause(conn, filters["models"]))
    return "SELECT session_id FROM conversation_sessions" + where, params


_LIST_COLUMNS = (
    "session_id, msg_count, started_utc, last_activity_utc, cost_usd, "
    "project_label, git_branch, models_json, title")


def _browse_rows(reader, rows):
    """The browse rows of these ``_LIST_COLUMNS`` tuples. A conversation whose
    originals cannot all be read says so (``source_state``, ``incomplete``)."""
    ids = [row[0] for row in rows]
    ai = _session_ai_titles_map(reader, ids)
    states = reader.source_states(ids)
    return [
        {
            "session_id": sid,
            # The AI title is read live and wins over the stored first-prompt
            # title; an empty one of either is no title.
            "title": ai.get(sid) or title or project_label or sid,
            "project_label": project_label,
            "git_branch": git_branch,
            "started_utc": started,
            "last_activity_utc": last_activity,
            "msg_count": msg_count,
            "cost_usd": round(cost_usd or 0.0, 6),
            "models": _json.loads(models_json) if models_json else [],
            **(states[sid].fields() if sid in states else {}),
        }
        for (sid, msg_count, started, last_activity, cost_usd,
             project_label, git_branch, models_json, title) in rows
    ]


_MODEL_FAMILY_ORDER = ("opus", "sonnet", "haiku", "fable")  # display order; 'other' excluded


def list_conversation_facets(conn) -> dict:
    """Distinct projects (+ conversation counts) AND per-model-family session
    counts for the browse filter multi-selects (spec §2 + #278 Theme C).

    Empty/NULL project labels are dropped (a no-cwd session stores '' and a
    not-yet-derived one NULL — neither is a real selectable project). Sorted
    ascending by label so the popover renders a stable list.

    ``models`` folds the models stored per conversation to distinct
    ``(session_id, family)`` via ``_chip_for_model``, then counts sessions per
    family. Fold-then-count, NOT sum-of-per-model-distinct: a session that used
    two Opus point-releases counts ONCE under opus, and an Opus+Haiku session
    counts under BOTH. Families are emitted present-only, excluding ``other``, in
    a fixed display order so the popover list is stable — so a family's facet
    count equals the rows selecting its chip yields.

    Returns ``{"projects": [{"project_label", "count"}, ...],
                "models": [{"family", "count"}, ...]}``."""
    projects = [{"project_label": p, "count": n} for p, n in conn.execute(
        "SELECT project_label, COUNT(*) FROM conversation_sessions "
        "WHERE project_label IS NOT NULL AND project_label != '' "
        "GROUP BY project_label ORDER BY project_label"
    )]
    fam_sessions: dict = {}
    for sid, model in conn.execute(
            "SELECT s.session_id, j.value " + _SESSION_MODELS):
        fam = _chip_for_model(model)
        if fam == "other":
            continue
        fam_sessions.setdefault(fam, set()).add(sid)
    models = [
        {"family": fam, "count": len(fam_sessions[fam])}
        for fam in _MODEL_FAMILY_ORDER
        if fam in fam_sessions
    ]
    return {"projects": projects, "models": models}


def list_conversations(reader, *, sort="recent", limit=50, offset=0,
                       date_from=None, date_to=None, projects=None,
                       cost_min=None, cost_max=None, rebuild_min=None,
                       models=None, selected=None) -> dict:
    """All-history per-session browse rows (spec §3.1). NOT 365-day bounded.

    Everything comes from the values stored per conversation; no original is
    read. ``selected`` adds one conversation's row whatever the page holds."""
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    filters = {
        "date_from": date_from,
        "date_to": date_to,
        "projects": list(projects) if projects else None,
        "cost_min": cost_min,
        "cost_max": cost_max,
        "rebuild_min": rebuild_min,
        "models": list(models) if models else None,
    }
    where, params = _rollup_where(
        filters, _model_clause(reader, filters["models"]))
    rows = reader.execute(
        f"SELECT {_LIST_COLUMNS} FROM conversation_sessions" + where
        + " ORDER BY " + _SORTS.get(sort, _SORTS["recent"])
        + " LIMIT ? OFFSET ?",
        (*params, limit + 1, offset),
    ).fetchall()
    has_more = len(rows) > limit
    conversations = _browse_rows(reader, rows[:limit])
    result = {
        "conversations": conversations,
        "page": {
            "next_offset": offset + len(conversations) if has_more else None,
            "has_more": has_more,
        },
    }
    if selected is not None:
        row = reader.execute(
            f"SELECT {_LIST_COLUMNS} FROM conversation_sessions "
            "WHERE session_id=?", (selected,)).fetchone()
        if row is not None:
            result["selected"], = _browse_rows(reader, [row])
    return result


def _turn_cost_map(conn, turn_keys):
    """{(msg_id, req_id): cost_usd} for the given non-null turn keys, joined ONCE
    to the deduped session_entries row. Keys absent from session_entries (e.g.
    <synthetic> walker-skipped rows) are simply not present → cost 0 by omission.

    Thin wrapper over the shared ``_turn_costs_for_keys`` chokepoint (#217 S1 /
    U7b) — the search path's ``_attach_costs`` still consumes this name + its
    float-valued contract."""
    return _turn_costs_for_keys(conn, turn_keys)


def _turn_usage_map(conn, turn_keys):
    """{(msg_id, req_id): {tokens..., "speed", "request_at"}} for
    the given non-null turn keys, read from the SAME deduped session_entries row
    cost is computed from (#177). This is a SEPARATE sibling of _turn_cost_map —
    that one returns a float and is also consumed by the search path
    (_attach_costs), so its shape must NOT change. Tokens here come from the same
    source row as the cost, but they are NOT arithmetically equal to it: cost may
    be the vendor-provided cost_usd_raw override (token math bypassed), so the
    contract is "same source row," never cost == f(tokens). Keys absent from
    session_entries are simply not present (the turn omits ``tokens``)."""
    usage = {}
    keys = [(m, r) for (m, r) in turn_keys if m is not None and r is not None]
    if not keys:
        return usage
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        cond = " OR ".join("(msg_id=? AND req_id=?)" for _ in chunk)
        params = [v for pair in chunk for v in pair]
        sql = ("SELECT msg_id, req_id, input_tokens, output_tokens, "
               "cache_create_tokens, cache_read_tokens, speed, timestamp_utc "
               "FROM session_entries WHERE " + cond)
        for m, r, inp, out, cc, cr, speed, at in conn.execute(sql, params):
            usage[(m, r)] = {"input": inp or 0, "output": out or 0,
                             "cache_creation": cc or 0, "cache_read": cr or 0,
                             "speed": speed, "request_at": at}
    return usage


# #225: the two tool names that spawn a subagent. `Agent` = modern, `Task` =
# older. Exact-match (does NOT match the TaskCreate/TaskUpdate/TaskList checklist
# family). A spawn is identified by this name even when it carried no
# subagent_type (the default general-purpose dispatch).
_SPAWN_TOOL_NAMES = ("Agent", "Task")


def _claude_turn_keys(rows):
    """The deduped assistant turn keys, in first-occurrence document order.

    Exactly the list ``fold_claude_canonical`` builds internally as
    ``turn_index``, derived here so the wrapper can prefetch the cost and usage
    maps the fold consumes. Dedup by uuid comes first, because a replay carries
    the original uuid and its later occurrence is not canonical.
    """
    seen_uuid = set()
    seen_keys = set()
    keys = []
    for row in rows:
        u = row[1]
        if u in seen_uuid:
            continue
        seen_uuid.add(u)
        if row[3] == "assistant" and row[7] is not None:
            key = (row[7], row[8])
            if key not in seen_keys:
                seen_keys.add(key)
                keys.append(key)
    return keys


def _assemble_session(reader, session_id):
    """Shared assembly for get_conversation / get_conversation_outline (#177 S5).

    Runs the full dedup -> turn-grouping -> fold -> sweep -> meta-classify ->
    cost/usage-stamp pipeline over the WHOLE session and returns the
    pre-pagination state, so the outline's turns match the reader's items 1:1
    BY CONSTRUCTION (Codex F8 - one grouping pass, never two implementations).
    Returns None for an unknown session. A session whose text cannot be read now
    gives an assembly without items.

    The rows come from the originals, then the costs from one short store
    session, which is closed before the pure ``fold_claude_canonical`` runs.
    """
    # Opt-in phase instrumentation (issue #276 M5): an outer `assemble` root
    # wrapping the structural child seams. Near-noop when CCTALLY_PERF_TRACE is
    # off (sp.phase() -> the shared _NULL_PHASE).
    sp = _perf()
    with sp.phase("assemble"):
        with sp.phase("assemble.read") as _ph:
            rows = reader.claude_rows(session_id)
            if rows is None:
                return None
            _ph.set_count(len(rows))
        # `_turn_cost_map` and `_turn_usage_map` are SEPARATE maps over the same
        # deduped session_entries row: cost may be a vendor-provided override, so
        # the two are never arithmetically equal and neither can be derived from
        # the other.
        turn_keys = _claude_turn_keys(rows)
        # #620 S3 R5: a DISTINCT name, because the fold keeps its own
        # `assemble.cost` phase over the stamping it still does and two siblings
        # sharing one name would collide in every by-name view.
        with sp.phase("assemble.cost_read") as _ph:
            _chunks = (len(turn_keys) + 399) // 400 if turn_keys else 0
            _ph.set_meta(turn_keys=len(turn_keys), cost_chunks=_chunks,
                         usage_chunks=_chunks)
            _usage = _turn_usage_map(reader, turn_keys)
            _costs = _turn_cost_map(reader, turn_keys)
        reader.end_unit()
        return fold_claude_canonical(rows, _usage, _costs)


def dedupe_claude_uuid_rows(rows, uuid_of=None):
    """Keep the FIRST occurrence of each uuid, in the order given.

    One statement of the rule, shared by ``fold_claude_canonical`` and by the
    #620 S3 fan-out join. ``conversation_messages`` is unique on
    ``(source_path, byte_offset)`` only, the dedicated ``idx_conv_session_uuid``
    index exists precisely because the canonical reader dedupes on the logical
    identity, and a ``--resume``d session replays its rows into a second file
    carrying the ORIGINAL uuid. Callers pass ONE session's rows in
    ``(timestamp_utc, id)`` order, which makes this the ``(session_id, uuid)``
    deduplication the S3 spec names.

    ``uuid_of`` reads the uuid out of a caller's row shape; it defaults to the
    18-column physical tuple's index 1.
    """
    read = uuid_of if uuid_of is not None else (lambda row: row[1])
    seen = set()
    kept = []
    for row in rows:
        key = read(row)
        if key in seen:
            continue
        seen.add(key)
        kept.append(row)
    return kept


def fold_claude_canonical(rows, token_map, cost_map, *,
                          allow_human_fallback=False):
    """The pure canonical assembly, over prefetched facts (#620 S3 X1).

    THREE positional arguments, not two. ``_assemble_session`` consumes a
    separately priced cost map alongside the token map, so a fold taking only
    rows and tokens cannot reproduce it: cost may be the vendor-provided
    ``cost_usd_raw`` override with the token math bypassed, and the contract
    between the two maps is "same source row", never ``cost == f(tokens)``.

    ``rows`` is the 18-column physical stream in (timestamp_utc, id) order;
    ``token_map`` and ``cost_map`` are keyed by ``(msg_id, req_id)``;
    ``allow_human_fallback`` is the read-time 005-reingest gate. This function
    opens no database and returns the same dict ``_assemble_session`` has
    always returned.
    """
    sp = _perf()
    # #620 S3 R8: this fold opens CHILD phases, and `_assemble_session` is no
    # longer its only caller — the diagnosis calls it directly. With no root
    # open those children would be emitted into whatever phase happened to be
    # on the stack, so open the `assemble` root here when nothing else has.
    _own_root = None
    if not sp.in_phase():
        _own_root = sp.phase("assemble"); _own_root.__enter__()
    _ph = sp.phase("assemble.dedup"); _ph.__enter__()
    logical = dedupe_claude_uuid_rows(rows)   # canonical physical rows, in order
    _ph.set_count(len(logical)); _ph.__exit__(None, None, None)

    _ph = sp.phase("assemble.build"); _ph.__enter__()
    # Group assistant fragments sharing (msg_id, req_id) into one turn item over
    # the WHOLE logical list — NOT by adjacency. Real tool-using transcripts
    # interleave a tool_result (a `user`/tool_result item) between fragments of
    # the SAME turn, so the same key recurs non-consecutively. We keep a turn-key
    # → item-index map: first occurrence emits the turn item AT THIS POSITION;
    # later same-key fragments fold their blocks/prose/uuids into the existing
    # item. A turn → exactly ONE item → cost counted exactly once. Humans,
    # tool_results, and assistant rows with a null msg_id emit as simple items at
    # their own position.
    # ---- Phase 1: build items + index every assistant item's tool_use ids ----
    # A tool_result is NOT guaranteed to sort after its tool_use (a grounded
    # transcript scan found a matched result ordered BEFORE its use, plus orphan
    # results with no in-session use), so this is a build-and-index-ALL pass
    # FOLLOWED by a fold pass — never a single forward pass. None ids are never
    # indexed (the id-less degradation guard).
    items = []
    turn_index = {}                # (msg_id, req_id) -> index into items
    tooluse_index = {}             # tool_use id -> (item, block_dict)
    tool_result_items = []         # placeholder items deferred to Phase 2
    _bg_placeholder_claims_all = []  # canonical pre-fold claimant pairs

    def _index_tool_uses(item):
        # Index every tool_use id -> its (item, block). Idempotent: re-scanning
        # a turn's blocks re-maps the same id to the same (item, block). Anthropic
        # tool_use ids are unique within a session; a collision would be
        # last-writer-wins (a result then folds to one deterministic owner).
        for b in item["blocks"]:
            if b.get("kind") == "tool_use" and b.get("id") is not None:
                tooluse_index[b["id"]] = (item, b)

    for row in logical:
        (rid, u, ts, etype, text, blocks, model, msg_id, req_id,
         is_sc, cwd, branch, source_path, parent_uuid, source_tool_use_id,
         stop_reason, attr_skill, attr_plugin) = row
        if etype == "assistant" and msg_id is not None:
            key = (msg_id, req_id)
            idx = turn_index.get(key)
            if idx is None:
                turn_index[key] = len(items)
                it = _build_turn([row])
                items.append(it)
                _index_tool_uses(it)
            else:
                _extend_turn(items[idx], row)
                _index_tool_uses(items[idx])     # re-index the turn (idempotent; new fragment may add ids)
        elif etype == "tool_result":
            it = _build_simple(row)
            items.append(it)
            tool_result_items.append(it)
            _bg_placeholder_claims_all.extend(
                _bg_placeholder_claims(it["blocks"]))
        else:
            it = _build_simple(row)
            items.append(it)
            if etype == "assistant":             # null-msg_id assistant: index its uses too
                _index_tool_uses(it)
    _ph.set_count(len(items)); _ph.__exit__(None, None, None)

    _ph = sp.phase("assemble.correlate"); _ph.__enter__()
    # ---- Subagent-kind correlation (#166); MUST run before Phase 2 fold ----
    # Reads AND strips (pop) the parser-only keys in one pass, so the returned
    # tool_call/tool_result block shapes are unchanged — the only new output is
    # the top-level subagent_meta map (no undocumented block keys leak). Join is
    # spawn tool_use id <-> tool_result tool_use_id; agent_id == subagent_key.
    spawn_kind = {}     # tool_use id -> subagent_type (kind), only when declared
    spawn_ids = {}      # tool_use id -> None: ordered set of Agent/Task spawn ids
                        # (#225, typed OR untyped). spawn_kind ⊆ spawn_ids. Dict
                        # (NOT a set) so iteration stays document-ordered.
    spawn_desc = {}     # tool_use id -> spawning Agent/Task description (#193/#225)
    agent_link = {}     # tool_use id -> (agent_id, raw_meta)
    nested_candidates = []  # §4 1a: (tool_use_id, block) — string-content spawn
                            # results with no structured agent_id, resolved after
                            # the spawn maps are complete (text still present pre-fold)
    ask_link = {}       # tool_use id -> (answers, annotations)  (#177 S2)
    bash_link = {}      # tool_use id -> (stderr, interrupted)   (#177 S3)
    web_search_link = {}  # tool_use id -> web_search payload    (#177 S4)
    web_fetch_link = {}   # tool_use id -> web_fetch payload     (#177 S4)
    task_link = {}      # tool_use id -> {"task_id", "task_list"}  (Task* checklist)
    for it in items:
        for b in it["blocks"]:
            k = b.get("kind")
            if k == "tool_use":
                st = b.pop("subagent_type", None)
                _id = b.get("id")
                # #225: a spawn is an Agent/Task tool_use. Identify it by tool
                # NAME (so an untyped general-purpose spawn — no subagent_type —
                # still counts) OR by a recorded subagent_type. The name gate is
                # what keeps a Bash/Read `description` (and a coincidental
                # structured agent_id, #218 I-B.5) from ever being read as a
                # spawn.
                if _id is not None and (st or b.get("name") in _SPAWN_TOOL_NAMES):
                    spawn_ids[_id] = None
                    if st:
                        spawn_kind[_id] = st       # #166: declared kind
                    # #193/#225: harvest the spawn description from the bounded
                    # input for ANY spawn (typed or untyped); name-gated above.
                    _inp = b.get("input")
                    _d = _inp.get("description") if isinstance(_inp, dict) else None
                    if isinstance(_d, str) and _d.strip():
                        spawn_desc[_id] = _d
            elif k == "tool_result":
                aid = b.pop("agent_id", None)
                meta = b.pop("subagent_meta", None)
                if aid and b.get("tool_use_id") is not None:
                    agent_link[b["tool_use_id"]] = (aid, meta or {})
                elif b.get("tool_use_id") is not None:
                    # §4 1a candidate — a tool_result with no structured agentId.
                    # Resolved AFTER the spawn maps are complete (text still present,
                    # pre-Phase-2-fold). The block's `text` holds the result body.
                    nested_candidates.append((b["tool_use_id"], b))
                ans = b.pop("ask_answers", None)            # #177 S2
                anno = b.pop("ask_annotations", None)
                if ans is not None and b.get("tool_use_id") is not None:
                    ask_link[b["tool_use_id"]] = (ans, anno)
                bstderr = b.pop("bash_stderr", None)        # #177 S3
                bintr = b.pop("bash_interrupted", None)
                if b.get("tool_use_id") is not None and (bstderr is not None or bintr):
                    bash_link[b["tool_use_id"]] = (bstderr, bool(bintr))
                ws = b.pop("web_search", None)              # #177 S4
                if ws is not None and b.get("tool_use_id") is not None:
                    web_search_link[b["tool_use_id"]] = ws
                wf = b.pop("web_fetch", None)               # #177 S4
                if wf is not None and b.get("tool_use_id") is not None:
                    web_fetch_link[b["tool_use_id"]] = wf
                tid_ = b.pop("task_id", None)               # Task* checklist
                tlist_ = b.pop("task_list", None)
                if b.get("tool_use_id") is not None and (tid_ is not None or tlist_ is not None):
                    task_link[b["tool_use_id"]] = {"task_id": tid_, "task_list": tlist_}
    # §4 symmetry (#218 I-B.5 / #225): drop any agent_link entry whose owning
    # tool_use is NOT a spawn — an ordinary tool result that coincidentally
    # carries a structured agent_id (e.g. a Read). Gated on spawn_ids (every
    # Agent/Task spawn, typed OR untyped) rather than the old spawn_kind, which
    # wrongly excluded untyped general-purpose spawns. A structured agent_id on a
    # real spawn is authoritative; the heuristic nested text-parse below stays
    # spawn-gated all the same.
    agent_link = {t: v for t, v in agent_link.items() if t in spawn_ids}
    # §4 1a — nested grandchild results: gate the text-parse on the owning
    # tool_use being a spawn (in spawn_ids), so an ordinary tool result that
    # merely mentions "agentId" never matches.
    for _tuid, _block in nested_candidates:
        if _tuid in spawn_ids and _tuid not in agent_link:
            parsed = _parse_nested_agent_result(_block.get("text"))
            if parsed is not None:
                agent_link[_tuid] = parsed
    subagent_meta = {}
    for _tuid in spawn_ids:                 # document order (ordered dict)
        _link = agent_link.get(_tuid)
        if _link is None:
            continue                       # spawn with no (yet) result -> title-only
        _aid, _raw = _link
        # #225: kind defaults to "general-purpose" for an untyped Agent/Task
        # spawn (subagent_type omitted at dispatch ⟹ general-purpose; 0
        # counterexamples across 3085 real sidecars).
        _entry = {"kind": spawn_kind.get(_tuid, "general-purpose")}
        if spawn_desc.get(_tuid):          # #193/#225: spawn description
            _entry["description"] = spawn_desc[_tuid]
        for _f in ("total_tokens", "total_duration_ms", "total_tool_use_count", "status"):
            if _raw.get(_f) is not None:
                _entry[_f] = _raw[_f]
        subagent_meta[_aid] = _entry       # agent_id == subagent_key

    # §4 1b — parent linkage: the item HOLDING each linked spawn is the child's
    # parent thread + placement anchor. tooluse_index[spawn_id] = (item, block);
    # the item's subagent_key/anchor.uuid were set at build time (available now,
    # pre-Phase-3). Works for a main parent (subagent_key=None) AND a grandchild
    # whose parent is a child subagent. spawn_tool_use_id is required because one
    # assistant item can hold MORE than one spawn (Codex P1-C).
    for _tuid, (_aid, _raw) in agent_link.items():
        _entry = subagent_meta.get(_aid)
        if _entry is None:
            continue
        _hit = tooluse_index.get(_tuid)
        if _hit is None:
            continue
        _owner = _hit[0]
        _entry["parent_subagent_key"] = _owner["subagent_key"]
        _entry["spawn_uuid"] = _owner["anchor"]["uuid"]
        _entry["spawn_tool_use_id"] = _tuid
    _ph.set_meta(subagents=len(subagent_meta)); _ph.__exit__(None, None, None)

    _ph = sp.phase("assemble.fold"); _ph.__enter__()
    # ---- Phase 2: fold each tool_result item into its owning assistant item ----
    drop = set()                                 # id() of folded placeholder items
    for tr in tool_result_items:
        tr_blocks = [b for b in tr["blocks"] if b.get("kind") == "tool_result"]
        non_result = [b for b in tr["blocks"] if b.get("kind") != "tool_result"]
        owners = []
        resolved = []
        for b in tr_blocks:
            tid = b.get("tool_use_id")
            hit = tooluse_index.get(tid) if tid is not None else None
            if hit is None:
                owners = None                    # an unresolved block -> keep standalone
                break
            owners.append(hit[0])
            resolved.append((hit[1], b))
        # fold iff every result block resolved to exactly ONE owning item, no leftovers
        owner_ids = {id(o) for o in owners} if owners is not None else set()
        if owners and not non_result and len(owner_ids) == 1:
            owner = owners[0]
            for use_block, res_block in resolved:
                # #177: full_length (pre-clip char count) rides through the fold
                # for the "showing X of Y" affordance; None on pre-enrichment
                # rows that lack it (the .get default — never KeyErrors).
                use_block["result"] = {"text": res_block.get("text", ""),
                                       "truncated": bool(res_block.get("truncated")),
                                       "full_length": res_block.get("full_length"),
                                       "is_error": bool(res_block.get("is_error"))}
                res_media = res_block.get("media")    # #177 S4: public render-ready key
                if res_media:
                    use_block["result"]["media"] = res_media
            owner["member_uuids"].append(tr["anchor"]["uuid"])
            drop.add(id(tr))
        # else: leave tr standalone (orphan / multi-owner / mixed) — a folded
        # row's uuid then joins EXACTLY ONE item's member_uuids (the #160 anchor).

    if drop:
        items = [it for it in items if id(it) not in drop]

    # ---- Phase 3: sweep every assistant item's tool_use -> tool_call ----
    # Covers turn items AND _build_simple null-msg_id assistant items. Matched
    # requests already carry `result`; unmatched get `result: None`
    # (request-only). Post-migration the client never receives a bare tool_use.
    for it in items:
        if it["kind"] == "assistant":
            for b in it["blocks"]:
                if b.get("kind") == "tool_use":
                    b["kind"] = "tool_call"
                    b["tool_use_id"] = b.pop("id", None)
                    b.setdefault("result", None)
                    link = ask_link.get(b["tool_use_id"])   # #177 S2
                    if link is not None:
                        b["answers"] = link[0]
                        if link[1]:
                            b["annotations"] = link[1]
                    blink = bash_link.get(b["tool_use_id"])  # #177 S3
                    if blink is not None:
                        if blink[0] is not None:
                            b["stderr"] = blink[0]
                        if blink[1]:
                            b["interrupted"] = True
                    if b.get("name") == "WebSearch":         # #177 S4: name-keyed
                        wslink = web_search_link.get(b["tool_use_id"])
                        if wslink is not None:
                            b["web_search"] = wslink
                    if b.get("name") == "WebFetch":          # #177 S4: name-keyed
                        wflink = web_fetch_link.get(b["tool_use_id"])
                        if wflink is not None:
                            b["web_fetch"] = wflink

    # ---- Phase 3b: fold the Task* op stream into per-run checklist snapshots ----
    _fold_task_runs(items, task_link)
    _ph.__exit__(None, None, None)

    _ph = sp.phase("assemble.classify"); _ph.__enter__()
    # ---- Phase 4: classify injected meta items (skill / command / context) ----
    # `meta` rows (the parser's isMeta classification) AND — only while the 005
    # reingest is still pending — not-yet-reingested `human` rows whose body is a
    # skill preamble (the read-time fallback) become kind='meta' with a meta_kind
    # + skill_name, so the client renders a collapsed skill/system-marker/context
    # disclosure instead of a "YOU" prompt. `text` is set to the rendered body
    # (the DB text column stays '' for FTS); genuine human turns are untouched.
    for it in items:
        if it["kind"] in ("meta", "human"):
            _classify_injected_item(it, allow_human_fallback)

    # #191: strip a leading remote-control `Message sent at … UTC.` stamp from any
    # turn that remains a genuine human reply. Shared assembly -> covers BOTH the
    # reader and the outline. No-op on #188-promoted command turns (no stamp).
    for it in items:
        if it["kind"] == "human" and it.get("text"):
            it["text"] = _strip_remote_control_prefix(it["text"])

    # ---- Phase 4b: fold a Skill-invoked skill body into its Skill tool chip ----
    # A Skill invocation's injected body (now meta_kind='skill') links to its
    # Skill tool_use via source_tool_use_id (threaded as the internal
    # _source_tool_use_id). Resolve it against the SAME tooluse_index the Phase 2
    # tool_result fold uses (ids unique per session; last-writer-wins). The index
    # value is (item, block) holding the LIVE block dict — Phase 3 mutated that
    # same dict in place to a `tool_call`, so block["skill_body"]=… mutates the
    # live chip. On a hit: the body becomes the chip's expandable content
    # (skill_body/skill_name), the trivial "Launching skill" result is dropped
    # (result=None), the body uuid joins the owner's member_uuids (#160 jump
    # anchor), and the standalone item is removed. NO hit (SessionStart skills;
    # pre-006 NULL column; orphan id) -> the standalone pill stays. NULL-driven
    # and flag-INDEPENDENT. Runs before
    # pagination so a match never depends on page boundaries.
    _skill_drop = set()
    for it in items:
        if it.get("meta_kind") != "skill":
            continue
        stid = it.get("_source_tool_use_id")
        if not stid:
            continue
        hit = tooluse_index.get(stid)
        if hit is None:
            continue
        owner, block = hit
        block["skill_body"] = it["text"]
        block["skill_name"] = it.get("skill_name")
        block["result"] = None
        owner["member_uuids"].append(it["anchor"]["uuid"])
        _skill_drop.add(id(it))
    if _skill_drop:
        items = [it for it in items if id(it) not in _skill_drop]
    _ph.__exit__(None, None, None)

    _ph = sp.phase("assemble.cost"); _ph.__enter__()
    # DB-read shape (Codex F4): _turn_cost_map / _turn_usage_map each chunk their
    # session_entries reads at 400 keys, so a big session is many SELECTs in the
    # cost stage, not two. Record the key count + both chunk counts.
    _turn_keys = len(turn_index)
    _cost_chunks = (_turn_keys + 399) // 400 if _turn_keys else 0
    _ph.set_meta(turn_keys=_turn_keys, cost_chunks=_cost_chunks,
                 usage_chunks=_cost_chunks)
    costs = cost_map
    # #177: per-turn token usage from the SAME deduped session_entries row cost
    # uses (a separate map; _turn_cost_map is unchanged for the search path).
    usage = token_map
    # Stamp per-item cost first, then derive the header from the SUM of the
    # ROUNDED per-item assistant costs (M2) — so the §6.5 invariant
    # sum(items.cost_usd) == header cost_usd holds EXACTLY to 1e-9 by
    # construction OVER THE FULL ITEM LIST. 6dp is the deliberate JSON display
    # precision. NOTE: the header is the whole-session total; the returned
    # ``items`` is a page subset, so on page 2+ sum(page) < header by design.
    header_cost = 0.0
    for it in items:
        if it["kind"] == "assistant" and "_msg_id" in it:
            turn_cost = round(costs.get((it["_msg_id"], it["_req_id"]), 0.0), 6)
            it["cost_usd"] = turn_cost
            header_cost += turn_cost
            # #177: stamp tokens from the same source row; absent when the turn
            # key has no session_entries row (omitted, not zero-filled).
            tok = usage.get((it["_msg_id"], it["_req_id"]))
            if tok is not None:
                # `speed` and `request_at` are internal pricing inputs, not part
                # of the public token-count object. Keep them alongside the
                # assembled item for cache financials and strip them from reader
                # page copies. The time is the ACCOUNTING row's (#1231); `ts` is
                # the turn's first fragment's, which can be earlier.
                it["tokens"] = {k: v for k, v in tok.items()
                                if k not in ("speed", "request_at")}
                it["_speed"] = tok.get("speed")
                it["_request_at"] = tok.get("request_at")
            del it["_msg_id"]
            del it["_req_id"]
            it.pop("_has_prose", None)
    header_cost = round(header_cost, 6)
    _ph.__exit__(None, None, None)

    _ph = sp.phase("assemble.finalize"); _ph.__enter__()
    # §4 1c — async completion. A background subagent's launch result carries
    # status:"async_launched" and NO totals; completion arrives as a separate
    # <task-notification> meta row (text populated by Phase 4). Join it back, and
    # derive any totals Claude Code never provided from the child's own thread.
    _notif_status = {}                       # spawn tool_use_id -> status
    for it in items:
        if it["kind"] == "meta" and it.get("meta_kind") == "notification":
            body = it.get("text") or ""
            tu = re.search(r"<tool-use-id>([^<]+)</tool-use-id>", body)
            stx = re.search(r"<status>([^<]+)</status>", body)
            if tu and stx:
                _notif_status[tu.group(1).strip()] = stx.group(1).strip()
    for _tuid, _status in _notif_status.items():
        _link = agent_link.get(_tuid)
        if _link is not None and _link[0] in subagent_meta:
            subagent_meta[_link[0]]["status"] = _status   # upgrades async_launched -> completed

    # Backgrounded-MCP completion (spec 2026-07-31 §2). The sibling join above
    # handles shape A — a subagent/Monitor notification carrying <tool-use-id>.
    # Shape B (an MCP call Claude Code moved to the background after 120s)
    # carries <task-id> and NO <tool-use-id>, so the bridge is the PLACEHOLDER
    # tool_result, which names the task twice in two independently worded
    # places. Runs here, on the UNSLICED item list, so a match can never depend
    # on page boundaries (get_conversation slices downstream).
    # Read the canonical PRE-FOLD claims. Phase 2 can fold more than one physical
    # result into one tool call, and the visible result slot necessarily keeps
    # only one; collecting there would already have lost conflicting claimants.
    # The payload resolver independently reconstructs this same canonical-row
    # population, so capped display and full lookup feed identical claims into
    # the pure fail-closed selector. Collection rides the existing Phase-1
    # parse; this finalize stage never reparses the session.
    _ph_claims = _bg_placeholder_claims_all

    _notifs = []                  # BackgroundNotification, document order
    _notif_src = {}               # id(notification) -> (item, block)
    _notif_by_task = {}           # task_id -> [block, …] (status stamping only)
    for it in items:
        if it["kind"] != "meta":
            continue
        for b in it["blocks"]:
            # Shared extraction (exact header strip included) so the read-time
            # join and the full-payload resolver can never diverge.
            _n = _eligible_bg_notification(it["kind"], it.get("ts"), b)
            if _n is None:
                continue
            _notifs.append(_n)
            _notif_src[id(_n)] = (it, b)
            _notif_by_task.setdefault(_n.task_id, []).append(b)

    _joined = _bg.select_background_joins(_ph_claims, _notifs)
    _bg_drop = set()
    for _tuid, _n in _joined.items():
        _hit = tooluse_index.get(_tuid)
        if _hit is None:
            continue
        _owner, _block = _hit
        _src_item, _src_block = _notif_src[id(_n)]
        _block["result"] = {
            "text": _n.result_text,
            "truncated": bool(_src_block.get("result_truncated")),
            "full_length": _src_block.get("result_full_length"),
            "is_error": False,
        }
        _block["background_status"] = "completed"
        _block["background_completed_at"] = _src_item.get("ts")
        # The Phase-4b fold precedent: the folded row's uuid joins the owner's
        # member_uuids so jump/permalink ownership, outline mapping and
        # sidechain-parent lookup all keep resolving.
        _owner["member_uuids"].append(_src_item["anchor"]["uuid"])
        _bg_drop.add(id(_src_item))
    if _bg_drop:
        items = [it for it in items if id(it) not in _bg_drop]

    # Stamp the status on every call we did NOT recover, so the client renders an
    # in-flight state rather than a false "ok" (CodexCard reports '✓ ok' for any
    # non-null non-error result). These notifications stay VISIBLE — a
    # non-completed one is the only remaining evidence of what happened.
    _unambiguous_tasks = _bg.unambiguous_placeholder_tasks(_ph_claims)
    for _tuid in dict.fromkeys(tuid for tuid, _task in _ph_claims):
        if _tuid in _joined:
            continue
        _hit = tooluse_index.get(_tuid)
        if _hit is None:
            continue
        _task = _unambiguous_tasks.get(_tuid)
        if _task is None:
            # Conflicting task claims cannot choose a notification or status,
            # but this is still visibly a background placeholder. Keep the
            # client in its honest pending state instead of falling through to
            # the generic non-error "ok" rendering.
            _hit[1]["background_status"] = "running"
            continue
        _cands = _notif_by_task.get(_task) or []
        _statuses = {c.get("background_status") for c in _cands
                     if c.get("background_status")}
        _hit[1]["background_status"] = (
            _statuses.pop() if len(_statuses) == 1 else "running")

    # Derived totals: any child still missing a count gets it from its own
    # subagent_key bucket. tool-count = tool_call/tool_use blocks; duration =
    # (max_ts - min_ts) ms; tokens = sum of per-turn token totals (now stamped).
    # Authoritative values always win; only missing keys are filled.
    # Bucket items by subagent_key in ONE document-ordered pass so the loop
    # below indexes in O(1) instead of re-walking all items per child.
    _items_by_subagent_key: dict[str, list] = {}
    for it in items:
        _sk = it.get("subagent_key")
        if _sk is not None:
            _items_by_subagent_key.setdefault(_sk, []).append(it)
    for _aid, _entry in subagent_meta.items():
        if all(_entry.get(_f) is not None
               for _f in ("total_tokens", "total_duration_ms", "total_tool_use_count")):
            continue
        _bucket = _items_by_subagent_key.get(_aid)
        if not _bucket:
            continue
        _derived = False
        if _entry.get("total_tool_use_count") is None:
            _entry["total_tool_use_count"] = sum(
                1 for it in _bucket for b in it["blocks"]
                if b.get("kind") in ("tool_call", "tool_use"))
            _derived = True
        if _entry.get("total_duration_ms") is None:
            _ms = [m for m in (_iso_ms(it.get("ts")) for it in _bucket) if m is not None]
            if len(_ms) >= 2:
                _entry["total_duration_ms"] = max(_ms) - min(_ms)
                _derived = True
        if _entry.get("total_tokens") is None:
            _tok, _any = 0, False
            for it in _bucket:
                t = it.get("tokens")
                if t:
                    _any = True
                    _tok += (t.get("input", 0) + t.get("output", 0)
                             + t.get("cache_creation", 0) + t.get("cache_read", 0))
            if _any:
                _entry["total_tokens"] = _tok
                _derived = True
        if _derived:
            _entry["totals_derived"] = True

    # Stamp cache-failure markers (spec §1) AFTER tokens are on each item and
    # while `items` is still document-ordered (the running-max walk is
    # order-dependent). Healthy turns get no key (absent, not zero). Shared
    # assembly -> the flag reaches BOTH the reader detail and the outline.
    _stamp_cache_failures(items)
    _ph.set_count(len(items)); _ph.__exit__(None, None, None)

    # Strip the internal Phase-4b threading key from EVERY item (meta/human items
    # carry it too, not just assistant turns) so it never surfaces in the public
    # item JSON.
    for it in items:
        it.pop("_source_tool_use_id", None)

    if _own_root is not None:
        _own_root.__exit__(None, None, None)
    return {"items": items, "logical": logical,
            "subagent_meta": subagent_meta, "header_cost": header_cost}


# --- Assembly memo (issue #278 Theme B) ------------------------------------
# A tiny thread-safe LRU in FRONT of _assemble_session so the always-open reader
# stops re-running the full pipeline on every idle SSE tick. Keyed by the
# conversation_sessions watermark PLUS the #270 session_entries_mutation_seq
# (the latter catches id-stable cost/token finalization the watermark misses —
# Codex F1). An entry also carries the stat of every original it was read from,
# taken before the read, and is used only while none of them differs: a rewritten
# file must not go on showing its old text. Its bytes count against the one limit
# that the remembered records have too. Module-level + threading.Lock, following
# the _DOCTOR_MEMO precedent (the dashboard is a threading HTTP server).
import threading as _threading
import time as _time
from collections import OrderedDict as _OrderedDict
from types import MappingProxyType as _MappingProxyType
from _lib_retained_size import retained_size_bytes as _retained_size_bytes

_ASM_MEMO_LOCK = _threading.Lock()
_ASM_MEMO: "_OrderedDict" = _OrderedDict()   # key -> asm dict
_ASM_MEMO_CAP = 4                            # main reader + comparison pair + 1 switch
_ASM_MEMO_MAX_BYTES = 64 * 1024 * 1024
_ASM_MEMO_SIZES = {}
#: key -> ({original: its stat}, `TranscriptReader.met`, `good_until`)
_ASM_MEMO_PLACES = {}
_ASM_MEMO_BYTES = 0
_ASM_MEMO_EVICTIONS = 0
_ASM_MEMO_FALLBACKS = 0
_ASM_INFLIGHT = {}                           # key -> _AssemblyFlight
_ASM_MEMO_EPOCH = 0                          # clear cannot be undone by a producer


class _AssemblyFlight:
    """One missing-key producer and any number of lock-free waiters."""

    __slots__ = ("event", "result", "met", "error")

    def __init__(self):
        self.event = _threading.Event()
        self.result = None
        self.met = (None, None)     # `TranscriptReader.met`
        self.error = None


def _assemble_memo_clear() -> None:
    """Drop every memo entry (tests; and the non-authoritative bypass)."""
    global _ASM_MEMO_EPOCH
    global _ASM_MEMO_BYTES, _ASM_MEMO_EVICTIONS, _ASM_MEMO_FALLBACKS
    with _ASM_MEMO_LOCK:
        _ASM_MEMO.clear()
        _ASM_MEMO_SIZES.clear()
        _ASM_MEMO_PLACES.clear()
        _ASM_MEMO_BYTES = 0
        _reserve_memo(0)
        _ASM_MEMO_EVICTIONS = 0
        _ASM_MEMO_FALLBACKS = 0
        # A producer may already be outside the lock doing SQLite work.  Its
        # callers may finish their own pre-clear request, but it must not put
        # that old revision back into the completed LRU after this boundary.
        _ASM_MEMO_EPOCH += 1


def _reserve_memo(size) -> None:
    """Leave ``size`` of the common limit to the assemblies."""
    import _lib_transcript_sources
    _lib_transcript_sources.reserve_memo(size)


def _assemble_memo_drop(key) -> None:
    """Forget one entry. The caller holds the lock."""
    global _ASM_MEMO_BYTES
    if _ASM_MEMO.pop(key, None) is not None:
        _ASM_MEMO_BYTES -= _ASM_MEMO_SIZES.pop(key)
        del _ASM_MEMO_PLACES[key]


def conversation_assembly_cache_stats():
    """Retained-byte evidence for completed Claude reader assemblies."""
    with _ASM_MEMO_LOCK:
        return _MappingProxyType({
            "estimatedBytes": int(_ASM_MEMO_BYTES),
            "maxBytes": int(_ASM_MEMO_MAX_BYTES),
            "entryCount": len(_ASM_MEMO),
            "maxEntries": int(_ASM_MEMO_CAP),
            "evictionCount": int(_ASM_MEMO_EVICTIONS),
            "fallbackCount": int(_ASM_MEMO_FALLBACKS),
        })


def _assemble_memo_key(reader, session_id):
    """An index- and scope-qualified assembly revision, or ``None`` to bypass.

    The index file and the account scope are part of the key so equal watermarks
    can never reuse another store's or account's private transcript.
    ``input_fingerprint`` describes the row's current scoped inputs, so any
    change to a session's records or entries changes the key, including a delete
    that advances no counter (#1068 D7). The accounting watermark catches a cost
    that was finalized under an unchanged id.
    """
    try:
        row = reader.execute(
            "SELECT msg_count, last_activity_utc, render_revision, "
            "input_fingerprint FROM conversation_sessions "
            "WHERE session_id=?", (session_id,)).fetchone()
        if row is None:
            return None
        seq = reader.execute(
            "SELECT value FROM cache_db.cache_meta "
            "WHERE key='session_entries_mutation_seq'").fetchone()
    except sqlite3.OperationalError:
        return None
    return (reader.identity, reader.account, session_id, *row,
            int(seq[0]) if seq and seq[0] is not None else 0)


def _assemble_session_memoized(reader, session_id):
    """Memoized _assemble_session. Same return contract (dict or None)."""
    global _ASM_MEMO_BYTES, _ASM_MEMO_EVICTIONS, _ASM_MEMO_FALLBACKS
    key = _assemble_memo_key(reader, session_id)
    if key is None:
        return _assemble_session(reader, session_id)
    places = reader.places(session_id)
    # A store session must not wait for another request's assembly.
    reader.end_unit()
    with _ASM_MEMO_LOCK:
        hit = _ASM_MEMO.get(key)
        if hit is not None:
            then, met, until = _ASM_MEMO_PLACES[key]
            if then == places and _time.monotonic() < until:
                _ASM_MEMO.move_to_end(key)
                reader.take_over(session_id, met)
                return hit
            _assemble_memo_drop(key)
            _reserve_memo(_ASM_MEMO_BYTES)
        flight = _ASM_INFLIGHT.get(key)
        if flight is None:
            flight = _AssemblyFlight()
            _ASM_INFLIGHT[key] = flight
            producer = True
            producer_epoch = _ASM_MEMO_EPOCH
        else:
            producer = False

    if not producer:
        # Never hold the map/LRU lock while waiting.  A different session can
        # assemble concurrently, and the producer must reacquire the lock to
        # publish its terminal state.
        flight.event.wait()
        try:
            if flight.error is not None:
                raise flight.error
            reader.take_over(session_id, flight.met)
            return flight.result
        finally:
            # The raised error's traceback holds this frame. A frame that
            # still held the flight would close a cycle, which the dashboard
            # may never free (#1104), and everything the build had read
            # would stay with it.
            del flight

    try:
        asm = _assemble_session(reader, session_id)
    except BaseException as exc:  # wake every waiter before preserving failure
        with _ASM_MEMO_LOCK:
            flight.error = exc
            _ASM_INFLIGHT.pop(key, None)
            flight.event.set()
        del flight      # as the waiter above
        raise

    keep = asm is not None
    entry_bytes = (
        _retained_size_bytes((key, asm), stop_after=_ASM_MEMO_MAX_BYTES)
        if keep else 0)
    with _ASM_MEMO_LOCK:
        # Unknown-session negatives stay uncached, matching the old contract.
        # A clear that happened while the producer was outside the lock also
        # suppresses publication, so invalidation is a one-way boundary.
        if keep and producer_epoch == _ASM_MEMO_EPOCH:
            if entry_bytes > _ASM_MEMO_MAX_BYTES:
                _ASM_MEMO_FALLBACKS += 1
            else:
                while _ASM_MEMO and (
                    len(_ASM_MEMO) >= _ASM_MEMO_CAP
                    or _ASM_MEMO_BYTES + entry_bytes > _ASM_MEMO_MAX_BYTES
                ):
                    _assemble_memo_drop(next(iter(_ASM_MEMO)))
                    _ASM_MEMO_EVICTIONS += 1
                _ASM_MEMO[key] = asm
                _ASM_MEMO_SIZES[key] = entry_bytes
                _ASM_MEMO_PLACES[key] = (places, reader.met(session_id),
                                         reader.good_until(session_id))
                _ASM_MEMO_BYTES += entry_bytes
                _ASM_MEMO.move_to_end(key)
                _reserve_memo(_ASM_MEMO_BYTES)
        flight.result = asm
        flight.met = reader.met(session_id)
        _ASM_INFLIGHT.pop(key, None)
        flight.event.set()
    return asm


def _header_of(reader, session_id, asm):
    """``(header, project label)`` of an assembled session: the fields that
    say what it is, whichever page is asked for.

    A session whose text cannot be read now still has them, from the values
    stored for the list."""
    logical = asm["logical"]
    if logical:
        cwd = _latest(logical, 10)
        header = {
            "git_branch": _latest(logical, 11),
            "started_utc": logical[0][2],
            "last_activity_utc": logical[-1][2],
            "cost_usd": asm["header_cost"],
            # #243: main-session models first (r[6]=model, r[12]=source_path,
            # r[9]=is_sidechain) so opus outranks a haiku subagent, not sorted().
            "models": _models_main_first((r[6], r[12], r[9]) for r in logical),
        }
    else:
        row = reader.execute(
            "SELECT cwd, git_branch, started_utc, last_activity_utc, cost_usd, "
            "models_json FROM conversation_sessions WHERE session_id=?",
            (session_id,)).fetchone() or (None, None, None, None, 0.0, None)
        cwd = row[0]
        header = dict(zip(("git_branch", "started_utc", "last_activity_utc"),
                          row[1:4]), cost_usd=round(row[4] or 0.0, 6),
                      models=_json.loads(row[5]) if row[5] else [])
    # #193: the same fallback chain the rail/search rows use: ai-title -> first
    # human prompt -> project label -> session_id.
    label = _project_label(cwd)
    title = (session_titles_indexed_map(reader, [session_id]).get(session_id)
             or label or session_id)
    return {"title": title, "project_label": label, **header}


def get_conversation(reader, session_id, *, after=None, before=None, tail=False,
                     limit=500):
    """Reader payload for one session (spec §3.2). Returns None for an unknown
    session. Dedups logical messages by (session_id, uuid) (canonical = earliest
    timestamp), groups assistant fragments into turn items by (msg_id, req_id),
    joins cost once, anchors a turn on its prose-bearing fragment, and exposes
    every member fragment uuid for jump resolution. Cursor over (timestamp_utc,
    id); ~500 items/page.

    Three mutually-exclusive cursor modes over the fully-assembled ascending
    `items` list (#217 S2 / U4): `after=X` pages forward (existing), `before=X`
    pages backward (returns the `limit` items immediately before X), and
    `tail=1` opens at the bottom (returns the last page in one request). More
    than one supplied raises ValueError (the handler maps it to 400). The
    boundary keys are mode-uniform (`has_more = end < N`, `has_prev = start > 0`)
    so a short `before` head-page still reports `has_more` (P2-8); the existing
    `after`/no-cursor responses stay byte-stable except the two additive
    `prev_before`/`has_prev` keys (for them `start + limit < N == end < N`, under
    `end = min(start+limit, N)`)."""
    if sum(1 for x in (after is not None, before is not None, bool(tail)) if x) > 1:
        raise ValueError("after/before/tail are mutually exclusive")
    limit = max(1, min(int(limit), 1000))
    # Reader-path phases (#276 M5): an outer `conversation.detail` (cursor meta)
    # nesting the `assemble` sub-tree, plus a `conversation.paginate` child over
    # the page slice. Explicit __enter__/__exit__ so the multiple early returns
    # each close cleanly. Near-noop when tracing is off.
    _rp = _perf()
    _det = _rp.phase("conversation.detail"); _det.__enter__()
    _det.set_meta(cursor=("after" if after is not None else
                          "before" if before is not None else
                          "tail" if tail else "none"))
    asm = _assemble_session_memoized(reader, session_id)
    if asm is None:
        _det.__exit__(None, None, None)
        return None
    items = asm["items"]
    # Computed ONCE so BOTH return sites (the early empty/stale-cursor return and
    # the normal return) carry it.
    header = {"session_id": session_id, **_header_of(reader, session_id, asm)}
    state = reader.source_state(session_id).fields()

    # Jump-to-latest target (spec §3): the {session_id, uuid, id} of the
    # conversation's FINAL rendered turn, sourced from the tail of the
    # whole-session assembled item list (so it lands on a real grouped item, not
    # a folded fragment). Codex P2 #4: assembled anchors carry session_id=None
    # (only the returned PAGE's anchors are patched), so build it EXPLICITLY with
    # the request session_id rather than copying items[-1]["anchor"] verbatim.
    # None only while no text can be read. Computed on the unsliced list so it is
    # the SAME regardless of which page was requested.
    last_anchor = None
    if items:
        _la = items[-1]["anchor"]
        last_anchor = {"session_id": session_id, "uuid": _la["uuid"], "id": _la["id"]}

    # Cursor pagination over the item list (anchored to each item's canonical
    # id). Resolve `start`/`end` per mode, then `page = items[start:end]` and
    # compute the boundary keys UNIFORMLY (#217 S2 / U4 — P2-8). A non-None
    # `after`/`before` that matches no item's anchor (stale/deleted cursor)
    # yields an EMPTY page — never silently re-serves the head/tail (M1).
    N = len(items)

    def _idx(cur):
        for k, it in enumerate(items):
            if str(it["anchor"]["id"]) == str(cur):
                return k
        return None

    def _stale_empty_page():
        return {
            **header,
            "last_anchor": last_anchor,
            "items": [],
            "subagent_meta": asm["subagent_meta"],
            "page": {"next_after": None, "has_more": False,
                     "prev_before": None, "has_prev": False},
            **state,
        }

    if tail:
        end = N
        start = max(0, N - limit)
    elif before is not None:
        b = _idx(before)
        if b is None:                       # stale cursor → empty page (M1)
            _det.__exit__(None, None, None)
            return _stale_empty_page()
        end = b
        start = max(0, end - limit)
    elif after is not None:
        a = _idx(after)
        if a is None:                       # stale cursor → empty page (M1)
            _det.__exit__(None, None, None)
            return _stale_empty_page()
        start = a + 1
        end = min(start + limit, N)
    else:
        start = 0
        end = min(limit, N)

    _pg = _rp.phase("conversation.paginate"); _pg.__enter__()
    page = items[start:end]
    has_more = end < N
    has_prev = start > 0
    next_after = page[-1]["anchor"]["id"] if (page and has_more) else None
    prev_before = page[0]["anchor"]["id"] if (page and has_prev) else None

    # Stamp the session_id into each anchor (spec anchor is (session_id, uuid);
    # the dict literals are built session-agnostic, so fill it here where the
    # session id is known). NOT a no-op — the endpoint/clients rely on it.
    # #186: ALSO strip ANSI from the displayed prose/thinking text of each page
    # item before emit, so a pre-fix row already indexed with raw SGR renders
    # clean (the read-time half of the no-forced-reingest contract). tool_result
    # blocks are EXCLUDED — Bash AnsiText (#177 S3) renders their SGR colors.
    # #278: page items are shared out of the assembly memo, so build COPIES here
    # rather than mutating in place. Bounded to <=1000 page items; cheap next to a
    # full assemble, and it makes the memo provably safe.
    patched = []
    for it in page:
        nit = dict(it)
        nit.pop("_speed", None)
        nit.pop("_request_at", None)
        nit["anchor"] = {**it["anchor"], "session_id": session_id}
        if nit.get("text"):
            nit["text"] = _strip_ansi(nit["text"])
        new_blocks = []
        for b in it["blocks"]:
            if b.get("kind") in ("text", "thinking") and b.get("text"):
                nb = dict(b)
                nb["text"] = _strip_ansi(nb["text"])
                new_blocks.append(nb)
            else:
                new_blocks.append(b)
        nit["blocks"] = new_blocks
        patched.append(nit)
    page = patched
    _pg.set_count(len(page)); _pg.__exit__(None, None, None)

    _det.__exit__(None, None, None)
    return {
        **header,
        "last_anchor": last_anchor,
        "items": page,
        "subagent_meta": asm["subagent_meta"],
        "page": {"next_after": next_after, "has_more": has_more,
                 "prev_before": prev_before, "has_prev": has_prev},
        **state,
    }


_OUTLINE_LABEL_CAP = 120


def _outline_label(text):
    """First non-blank line, capped at _OUTLINE_LABEL_CAP chars ('' when none).
    Read-time ANSI strip (#186) so a pre-fix dirty row's label is clean."""
    for ln in (text or "").splitlines():
        s = _strip_ansi(ln).strip()
        if s:
            return s[:_OUTLINE_LABEL_CAP]
    return ""


def _parse_outline_ts(ts):
    if not ts:
        return None
    try:
        return _datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def get_conversation_outline(reader, session_id):
    """Full-session per-turn skeleton + aggregates (#177 S5, spec §1).

    No pagination — every grouped turn, but only skeleton fields (no inputs,
    no result bodies, no full prose). `ts` is NULLABLE (Codex F6); stats and
    every consumer tolerate it. Stats derive from the SAME assembled items the
    reader pages (Codex F8). Returns None for an unknown session.
    """
    asm = _assemble_session_memoized(reader, session_id)
    if asm is None:
        return None
    items, logical = asm["items"], asm["logical"]
    turns = []
    turn_counts = {"total": 0, "human": 0, "assistant": 0, "tool_result": 0, "meta": 0}
    tool_counts, models = {}, {}
    error_count = 0
    tokens = {"input": 0, "output": 0, "cache_creation": 0, "cache_read": 0}
    # Cache-failure aggregate (spec §2): count + summed lost-prefix tokens +
    # summed wasted-cost over the flagged turns. Emitted only when count > 0
    # (the per-turn "absent, not zero" convention; ~65% of sessions have zero).
    cf_count = 0
    cf_tokens = 0
    cf_wasted = 0.0
    cf_rebuilds = []      # per-rebuild list (worst-first), spec §1
    cache_saved = 0.0     # session cache-value-saved, spec §1
    # #217 S3 E6(a) — per-subagent cost, summed COST-ONCE over the assembled
    # items (each item already carries the cost-once-per-turn `cost_usd`, so a
    # plain per-subagent_key sum never double-counts across folded fragments —
    # the same discipline `cache_saved` above uses). DISPLAY-ONLY (never a
    # reconciled / budget / snapshot figure, like `cache_saved_usd`). Emitted as
    # a SEPARATE top-level `subagent_costs` map — NOT inside `subagent_meta` —
    # so the outline↔reader `subagent_meta` parity assert stays byte-for-byte
    # unchanged AND every bucket is covered, including a subagent whose
    # `subagent_meta` is absent (the s7 case: deriveOutline emits a row for it,
    # so its cost must be present to render). Every non-null subagent_key bucket
    # seeds at 0.0 so a zero-cost bucket still appears.
    subagent_costs = {}   # subagent_key -> cost (cost-once)
    for it in items:
        sk = it.get("subagent_key")
        if sk is not None:
            subagent_costs.setdefault(sk, 0.0)
            subagent_costs[sk] += it.get("cost_usd") or 0.0
    for it in items:
        kind = it["kind"]
        turn_counts["total"] += 1
        if kind in turn_counts:
            turn_counts[kind] += 1
        t = {"uuid": it["anchor"]["uuid"], "kind": kind, "ts": it["ts"],
             "label": _outline_label(it.get("text", "")),
             "member_uuids": list(it["member_uuids"]),
             "subagent_key": it["subagent_key"], "parent_uuid": it["parent_uuid"],
             "is_sidechain": it["is_sidechain"]}
        tools, thinking = [], []
        for b in it["blocks"]:
            bk = b.get("kind")
            if bk in ("tool_call", "tool_use"):
                res = b.get("result")
                err = bool(res and res.get("is_error"))
                tools.append({"name": b.get("name"), "is_error": err})
            elif bk == "tool_result":                  # orphan error channel (spec delta b)
                tools.append({"name": None, "is_error": bool(b.get("is_error"))})
            elif bk == "thinking":
                ln = _outline_label(b.get("text", ""))
                if ln:
                    thinking.append(ln)
        for tref in tools:
            if tref["is_error"]:
                error_count += 1
            if tref["name"]:
                tool_counts[tref["name"]] = tool_counts.get(tref["name"], 0) + 1
        if tools:
            t["tools"] = tools
        if thinking:
            t["thinking"] = thinking
        if kind == "assistant":
            if it.get("model"):
                t["model"] = it["model"]
                models[it["model"]] = models.get(it["model"], 0) + 1
            tok = it.get("tokens")
            if tok is not None:
                t["tokens"] = tok
                for k in tokens:
                    tokens[k] += tok.get(k, 0)
                cr_tokens = tok.get("cache_read", 0) or 0
                if cr_tokens > 0:
                    # #929, #1231: the turn's real prompt and time select the
                    # card.
                    cache_saved += _cache_read_saved_usd(
                        it.get("model"), cr_tokens, speed=it.get("_speed"),
                        prompt_tokens=((tok.get("input", 0) or 0)
                                       + (tok.get("cache_creation", 0) or 0)
                                       + cr_tokens),
                        request_at=it.get("_request_at"),
                    )
            # Copy the cache-failure marker onto the OutlineTurn exactly where
            # tokens is copied (assistant-only, rides the same source row) and
            # accumulate the session-level aggregate (spec §2).
            cf = it.get("cache_failure")
            if cf is not None:
                t["cache_failure"] = cf
                cf_count += 1
                cf_tokens += cf.get("tokens_recreated", 0)
                cf_wasted += cf.get("est_wasted_usd", 0.0)
                cf_rebuilds.append({
                    "uuid": t["uuid"],
                    "subagent_key": t["subagent_key"],
                    "ts": t["ts"],
                    "tokens_recreated": cf.get("tokens_recreated", 0),
                    "est_wasted_usd": cf.get("est_wasted_usd", 0.0),
                })
        if kind == "meta":
            t["meta_kind"] = it.get("meta_kind")
            t["skill_name"] = it.get("skill_name")
            if not t["label"]:
                t["label"] = _outline_label(it.get("skill_name") or "")
        turns.append(t)
    ts_vals = [r[2] for r in logical if r[2]]
    d0 = _parse_outline_ts(ts_vals[0] if ts_vals else None)
    d1 = _parse_outline_ts(ts_vals[-1] if ts_vals else None)
    duration = int((d1 - d0).total_seconds()) if d0 and d1 else None
    stats = {"turns": turn_counts, "tool_counts": tool_counts,
             "error_count": error_count, "models": models,
             "duration_seconds": duration, "tokens": tokens,
             "cost_usd": asm["header_cost"]}
    if cf_count:
        stats["cache_failures"] = {
            "count": cf_count,
            "tokens_recreated": cf_tokens,
            "est_wasted_usd": cf_wasted,
            "rebuilds": sorted(
                cf_rebuilds,
                key=lambda r: (-r["est_wasted_usd"], r["ts"] is None, r["ts"] or ""),
            ),
        }
    stats["cache_saved_usd"] = cache_saved
    return {"session_id": session_id,
            "subagent_meta": asm["subagent_meta"],
            # #217 S3 E6(a) — display-only per-subagent cost (cost-once). 6dp,
            # matching the per-item / header cost display precision.
            "subagent_costs": {k: round(v, 6) for k, v in subagent_costs.items()},
            "stats": stats,
            # #217 S5 F2 — whole-session files-touched aggregation (always
            # present, possibly []; additive — existing consumers are byte-stable).
            "files": _collect_files(items),
            # #217 S5 F7 — main-thread task-completion (always present; None when
            # the main thread has no tasks; additive — byte-stable for consumers).
            "task_completion": _task_completion(items),
            "turns": turns,
            **reader.source_state(session_id).fields()}


def get_conversation_prompts(reader, session_id):
    """``{session_id, prompts:[{uuid,text}]}`` — ordered main-thread human
    prompts with full text (#217 S7, F10 — the session-comparison spine).

    Reuses the SAME ``_assemble_session`` pass as ``get_conversation_outline``
    (one grouping/dedup pipeline, never a parallel one) and the SAME main-thread
    predicate as the recipe/prompts export (``extract_prompt_entries`` →
    ``_human_prompts``), so the spine aligns 1:1 with the outline's human turns
    and can never drift from the export. Returns ``None`` for an unknown session
    (the handler's 404 sentinel) — the same contract ``get_conversation_outline``
    uses (``asm is None``).
    """
    asm = _assemble_session_memoized(reader, session_id)
    if asm is None:
        return None
    from _lib_conversation_export import extract_prompt_entries
    return {"session_id": session_id,
            "prompts": extract_prompt_entries(asm["items"]),
            **reader.source_state(session_id).fields()}


@dataclasses.dataclass(frozen=True)
class ConversationExport:
    """A known session's Markdown, or None when no text of it can be read, and
    the fields that say what is missing."""
    markdown: "str | None"
    state: dict


def get_conversation_export(reader, session_id, scope):
    """Whole-session Markdown export for one scope (#217 S5, F1/F5).

    Runs the SAME full assembly the reader/outline use, then hands the assembled
    ``items`` (+ ``subagent_meta``) to the pure ``export_session_markdown``
    serializer (`_lib_conversation_export.py`), so the renderer stays I/O-free
    and golden-testable. Returns a ``ConversationExport``, or ``None`` for an
    unknown session (the handler's 404 sentinel). ``scope`` is pre-validated by
    the handler (an unknown scope never reaches here)."""
    from _lib_conversation_export import export_session_markdown, with_gap_note
    asm = _assemble_session_memoized(reader, session_id)
    if asm is None:
        return None
    state = reader.source_state(session_id).fields()
    if not asm["items"]:
        return ConversationExport(None, state)
    return ConversationExport(with_gap_note(export_session_markdown(
        asm["items"], scope, subagent_meta=asm["subagent_meta"],
        title=_header_of(reader, session_id, asm)["title"],
        session_id=session_id), state), state)


def conversation_exists(reader, session_id) -> bool:
    """Cheap existence probe (#281 S4), the sibling-parity 404 of the routes
    that assemble nothing."""
    return reader.exists(session_id)


class AnonNamesIncomplete(Exception):
    """The names an anonymized copy must hide are not all known yet: the originals
    are still being read for the first time. ``share`` is how much of them is."""

    def __init__(self, share):
        super().__init__(f"{share:.0%} of the transcripts are read")
        self.share = share


def _claude_anon_paths(reader) -> set:
    """Every directory a Claude message of the reader's account ever named, also
    one whose conversation expired since, and, without an account, every directory
    accounting knows. Raises ``AnonNamesIncomplete`` while the first index is
    filled: a name that is not known yet could not be hidden."""
    account = _anon_scope_account(reader)
    where, params = "", ()
    if account is not None:
        from _lib_accounts import UNATTRIBUTED
        where = " AND COALESCE(a.value, ?) = ?"
        params = (UNATTRIBUTED, account)
    paths = {path for path, in reader.execute(
        "SELECT DISTINCT d.value FROM main.scrub s "
        "JOIN main.word d ON d.id = s.dir_no "
        "LEFT JOIN main.word a ON a.id = s.account_no "
        "WHERE d.value != ''" + where, params)}
    # An account-scoped session shows no accounting directories: which account
    # used a whole file is not known.
    paths.update(path for path, in reader.execute(
        "SELECT DISTINCT project_path FROM session_files "
        "WHERE project_path IS NOT NULL AND project_path != ''"))
    return paths


def build_anon_plan_for_db(reader, *, home_dir):
    """Assemble an :class:`_lib_conversation_anon.AnonPlan` from the OBSERVED
    identity (#281 S4, spec §4). Thin I/O glue: ``_claude_anon_paths`` +
    ``_project_label`` + one ``build_anon_plan`` call — the ONE helper both the
    HTTP handlers and the CLI route through, so CLI↔HTTP byte-parity is structural.

    Labels derive per root via ``_project_label`` (observed CWDs — no git-root
    resolution in v1). Home-dir prefixes = the caller-supplied ``home_dir``
    (``os.path.expanduser('~')`` at the call site — the pure kernel never reads
    env) plus ``/Users/<x>`` / ``/home/<x>`` prefixes derived from observed CWDs;
    usernames are the basenames of those home dirs. Raises
    ``AnonNamesIncomplete``.
    """
    from _lib_conversation_anon import build_anon_plan
    cwds = _claude_anon_paths(reader)
    home_dirs, usernames = _anon_homes(home_dir, cwds)
    return build_anon_plan(
        project_roots={c: _project_label(c) for c in cwds},
        home_dirs=home_dirs, usernames=usernames)


def _anon_homes(home_dir, paths):
    """``(home directories, user names)`` to hide, sorted."""
    home_dirs: set = set()
    usernames: set = set()
    if home_dir:
        home_dirs.add(home_dir)
        u = os.path.basename(home_dir.rstrip("/"))
        if u:
            usernames.add(u)
    for path in paths:
        for prefix in ("/Users/", "/home/"):
            if path.startswith(prefix):
                user = path[len(prefix):].split("/", 1)[0]
                if user:
                    home_dirs.add(prefix + user)
                    usernames.add(user)
    return sorted(home_dirs), sorted(usernames)


#: The Codex leg's fail-closed count, read from the unscoped thread facts so a
#: scoped plan observes the same condition an unscoped one does.
_CODEX_UNDECODABLE_CWD_SQL = """
    SELECT CAST(cwd AS BLOB) AS cwd_blob
      FROM temp.codex_last_good_threads
"""


@dataclasses.dataclass(frozen=True)
class SourceAnonPlan:
    """A provider-aware :class:`AnonPlan` and the fail-closed count beside it.

    ``undecodable_cwd_rows`` counts Codex threads whose ``cwd`` bytes are not
    valid UTF-8. A path the store cannot supply as a scrub token can appear in
    any transcript, so a count above zero refuses EVERY anonymized export whose
    plan includes the Codex leg, rather than only the conversation that owns
    the bad row (#850 M5). ``--raw``, ``search`` and Claude-only plans are
    unaffected. ``ambiguous_cwd_rows`` counts scoped Codex thread/root paths
    whose account ownership is not proven by physical account-stamped events;
    scoped anonymized copies refuse when it is non-zero.
    """

    plan: object
    undecodable_cwd_rows: int
    ambiguous_cwd_rows: int = 0


def _anon_scope_account(conn) -> str | None:
    """The account of an anonymized export's names, or None for all of them.
    Raises ``AnonNamesIncomplete`` while the names are not all known."""
    # Whether an index is filled for the first time is known once it is open.
    conn.execute("SELECT 1").fetchone()
    if conn.indexing is not None:
        raise AnonNamesIncomplete(conn.indexing)
    return conn.account


def _scoped_codex_anon_paths(conn, account_key: str):
    """Prove scoped paths from account-stamped physical session_meta events,
    also those of conversations that expired since.

    The thread row and provider root are conversation/root metadata, not account
    facts. In particular, a shared thread's CWD can have been written before an
    account switch. A session_meta event's own account stamp is the narrowest
    retained proof for its payload CWD and source root. A path/root seen under
    another session_meta account is ambiguous and is never offered as a
    client-side token.

    Returns ``(owned, ambiguous, undecodable)``: ``owned`` maps each admitted
    path to the conversation keys whose raw thread ``cwd`` is exactly that
    path (#972 O6 + §5.8 rule 6: only those conversations' scoped rollup
    labels join the path's scrub vocabulary, because a rollup label derives
    from the thread cwd, not from whichever session_meta event this account
    stamped); a path no thread names maps to an empty set.
    """
    from _lib_codex_metadata import decode_codex_project_metadata

    observations: dict[str, set[str]] = {}
    owned_keys: dict[str, set[str]] = {}
    root_owners: dict[str, set[str]] = {}
    for source_root_key, path, owner in conn.execute(
        "SELECT root.value, dir.value, COALESCE(owner.value, 'unattributed') "
        "FROM main.scrub s LEFT JOIN main.word root ON root.id = s.source_root_no "
        "LEFT JOIN main.word dir ON dir.id = s.dir_no "
        "LEFT JOIN main.word owner ON owner.id = s.account_no "
        "WHERE s.origin = 'session_meta'"
    ):
        if source_root_key:
            root_owners.setdefault(source_root_key, set()).add(owner)
        if path and os.path.isabs(path):
            observations.setdefault(path, set()).add(owner)
    visible_keys = {
        key for (key,) in conn.execute(
            "SELECT DISTINCT conversation_key FROM codex_conversation_messages"
        ) if key
    }
    ambiguous = 0
    # The roots are read past the scope, which hides them; the provenance checks
    # below decide which of those paths this account may use.
    root_paths: dict[str, str] = {}
    for root_key, root_path in conn.execute(
        "SELECT source_root_key, canonical_root_path "
        "FROM cache_db.codex_source_roots"
    ):
        if isinstance(root_key, str) and isinstance(root_path, str):
            if root_path and os.path.isabs(root_path):
                root_paths[root_key] = root_path
    owned_roots = {
        root_key for root_key, owners in root_owners.items()
        if owners == {account_key}
    }
    # A string can be both a provider root and a different account's project
    # CWD. Merge evidence by path before admitting it; unioning individually
    # approved roots back into `owned` would leak the foreign CWD to anon-map.
    path_owners = {path: set(owners) for path, owners in observations.items()}
    for root_key, root_path in root_paths.items():
        path_owners.setdefault(root_path, set()).update(
            root_owners.get(root_key, ())
        )
    owned = {path for path, owners in path_owners.items()
             if owners == {account_key}}

    undecodable = 0
    for key, source_root_key, cwd_blob in conn.execute(
        "SELECT conversation_key, source_root_key, CAST(cwd AS BLOB) "
        "FROM temp.codex_last_good_threads"
    ):
        decoded = decode_codex_project_metadata(cwd_blob, None)
        if "cwd" in decoded.undecodable_fields:
            undecodable += 1
        if key not in visible_keys:
            continue
        cwd = decoded.cwd
        if isinstance(cwd, str) and cwd and os.path.isabs(cwd):
            if cwd not in owned:
                ambiguous += 1
            elif key:
                owned_keys.setdefault(cwd, set()).add(key)
        if source_root_key and source_root_key in root_paths:
            if (source_root_key not in owned_roots
                    or root_paths[source_root_key] not in owned):
                ambiguous += 1
    return ({path: frozenset(owned_keys.get(path, ())) for path in owned},
            ambiguous, undecodable)


def _count_undecodable_codex_cwd(conn) -> int:
    """Codex threads whose ``cwd`` cannot be decoded, read past a scoped view.

    A ``sqlite3.Error`` is a read the store could not perform, not the answer
    "nothing is undecodable", so it propagates. M5 is fail-closed: a locked or
    malformed cache.db must stop every anonymized export rather than let one
    proceed on a scrub vocabulary that was never established. The escaping
    error already lands on each caller's own error path — ``cctally transcript
    export`` reports it and exits non-zero without writing the transcript, and
    ``_run_conversation_query`` answers both dashboard routes with a typed JSON
    error on a 500, emitting neither markdown nor a token map.
    """
    from _lib_codex_metadata import decode_codex_project_metadata

    rows = conn.execute(_CODEX_UNDECODABLE_CWD_SQL)
    count = 0
    for (cwd_blob,) in rows:
        if "cwd" in decode_codex_project_metadata(cwd_blob, None).undecodable_fields:
            count += 1
    return count


def build_anon_plan_for_sources(conn, *, home_dir, sources):
    """Provider-aware :class:`AnonPlan` for QUALIFIED conversation surfaces
    (#294 S7, §3.6). A SEPARATE builder from :func:`build_anon_plan_for_db`, which
    stays byte-untouched together with every bare-Claude call site — unioning Codex
    roots into the legacy builder would renumber its ``project-N`` tokens and change
    bare-Claude anonymized bytes. This builder is used ONLY by ``v1.``-qualified
    requests (both providers), which are new and carry no byte-compat debt.

    ``sources`` selects the provider legs to include (e.g. ``{"codex"}`` or
    ``{"claude"}``); ``conn`` is that provider's ``TranscriptReader``. Raises
    ``AnonNamesIncomplete``. An unscoped Codex leg draws ONLY from the
    authoritative tables: provider root dirs from
    ``codex_source_roots.canonical_root_path``, observed project paths from
    validated ``codex_conversation_threads.cwd`` and from every ``session_meta``
    that was ever read (absolute paths only), and display labels from
    ``codex_conversation_rollups.project_label``. An account-scoped Codex leg
    instead accepts a path only after account-stamped physical events prove its
    ownership; the conversation-level thread/root metadata is then used only to
    detect an unproven path that requires refusal. ``git_json`` is NOT a path
    source (its fields are branch/repository metadata, not filesystem roots).
    The existing home-dir/username machinery and ``SECRET_PATTERNS`` apply
    unchanged; coverage stays best-effort-over-known-tokens and the per-token
    replacement stays fail-closed.

    Returns a :class:`SourceAnonPlan`: the plan, the number of Codex thread
    ``cwd`` values the store cannot decode, and (for an account-scoped request)
    the number of visible thread/root paths without physical ownership proof.
    The Codex leg decodes PER ROW, so a single undecodable value no longer costs
    the vocabulary every path after it — the loop's
    ``except sqlite3.OperationalError: pass`` swallowed that error
    mid-iteration and the plan came back silently short."""
    from _lib_codex_metadata import decode_codex_project_metadata
    from _lib_conversation_anon import build_anon_plan
    want = set(sources or ())
    scoped_account = _anon_scope_account(conn)
    # #972 O6: each root carries a SET of labels, accumulated across legs and
    # conversations, so the vocabulary does not depend on row order.
    project_roots: dict[str, set[str]] = {}
    paths: set = set()
    if "claude" in want:
        for c in _claude_anon_paths(conn):
            project_roots.setdefault(c, set()).add(_project_label(c))
            paths.add(c)
    undecodable_cwd_rows = 0
    ambiguous_cwd_rows = 0
    if "codex" in want:
        if scoped_account is not None:
            (
                owned,
                ambiguous_cwd_rows,
                undecodable_cwd_rows,
            ) = _scoped_codex_anon_paths(conn, scoped_account)
            # A scoped label is a bare word this account's view already shows:
            # the TEMP rollup copy, whose label the scope admitted for display.
            scoped_labels: dict = {}
            if owned:
                for ck, pl in conn.execute(
                        "SELECT conversation_key, project_label "
                        "FROM temp.codex_conversation_rollups "
                        "WHERE project_label IS NOT NULL AND project_label != ''"):
                    scoped_labels[ck] = pl
            for cwd, owning in owned.items():
                labels = project_roots.setdefault(cwd, set())
                labels.add(_project_label(cwd))
                labels.update(scoped_labels[ck] for ck in owning
                              if ck in scoped_labels)
                paths.add(cwd)
        else:
            labels: dict = dict(conn.execute(
                "SELECT conversation_key, project_label FROM codex_conversation_rollups "
                "WHERE project_label IS NOT NULL AND project_label != ''"))
            for ck, cwd_blob in conn.execute(
                    "SELECT conversation_key, CAST(cwd AS BLOB) AS cwd_blob "
                    "FROM codex_conversation_threads "
                    "WHERE cwd IS NOT NULL AND cwd != ''"):
                cwd = decode_codex_project_metadata(cwd_blob, None).cwd
                if isinstance(cwd, str) and cwd and os.path.isabs(cwd):
                    root_labels = project_roots.setdefault(cwd, set())
                    root_labels.add(_project_label(cwd))
                    if labels.get(ck):
                        root_labels.add(labels[ck])
                    paths.add(cwd)
            for (known,) in conn.execute(
                    "SELECT DISTINCT d.value FROM main.scrub s "
                    "JOIN main.word d ON d.id = s.dir_no "
                    "UNION ALL SELECT canonical_root_path FROM codex_source_roots "
                    "WHERE canonical_root_path IS NOT NULL"):
                if isinstance(known, str) and known and os.path.isabs(known):
                    project_roots.setdefault(known, {_project_label(known)})
                    paths.add(known)
            undecodable_cwd_rows = _count_undecodable_codex_cwd(conn)
    home_dirs, usernames = _anon_homes(home_dir, paths)
    return SourceAnonPlan(
        plan=build_anon_plan(
            project_roots=project_roots,
            home_dirs=home_dirs, usernames=usernames),
        undecodable_cwd_rows=undecodable_cwd_rows,
        ambiguous_cwd_rows=ambiguous_cwd_rows,
    )


_TASK_TRIO = ("TaskCreate", "TaskUpdate", "TaskList")


def _fold_task_runs(items, task_link):
    """Reconstruct the running to-do list from the chronological Task* op stream
    and stamp the resulting todos[] snapshot onto the FIRST tool_call of each
    Task* run. Key on the explicit task id (never reused). `deleted` drops a
    task; a TaskList result reseeds the whole snapshot.

    Scoped PER subagent thread (``subagent_key``): the main session (key None)
    and each subagent keep INDEPENDENT running checklists, so parallel subagents
    with disjoint task-id ranges never bleed into one another's cards. Within a
    thread, state still spans the whole session.

    Degradation guard: a thread's run is stamped only once that thread has
    recognized a real create/list (``seen``). A Task* run with no recognizable
    create — a future result shape we don't parse, or pre-fix legacy rows —
    leaves ``task_snapshot`` ABSENT, so the frontend falls back to generic chips
    instead of a misleading empty "0 / 0" card.

    Mirrors the ask_answers join: the parser stashed the record-level identity
    onto the tool_result block, the Phase-1 sweep popped it into ``task_link``
    keyed by tool_use_id, and this fold joins it back. The frontend stays a pure
    todos[] renderer — all running-list state lives here."""
    threads = {}      # subagent_key -> {"order": [...], "state": {...}, "seen": bool}

    def snapshot(th):
        st, order = th["state"], th["order"]
        return [dict(content=st[i]["content"], status=st[i]["status"],
                     **({"activeForm": st[i]["activeForm"]} if st[i].get("activeForm") else {}))
                for i in order if i in st]

    for it in items:
        if it.get("kind") != "assistant":
            continue
        th = threads.setdefault(it.get("subagent_key"),
                                {"order": [], "state": {}, "seen": False})
        first_task_call = None
        for b in it["blocks"]:
            if b.get("kind") != "tool_call" or b.get("name") not in _TASK_TRIO:
                continue
            if first_task_call is None:
                first_task_call = b
            link = task_link.get(b.get("tool_use_id")) or {}
            inp = b.get("input") if isinstance(b.get("input"), dict) else {}
            name = b["name"]
            if name == "TaskCreate":
                tid = link.get("task_id")
                if tid is not None:
                    th["seen"] = True
                    if tid not in th["state"]:
                        th["order"].append(tid)
                    th["state"][tid] = {"content": inp.get("subject") or "", "status": "pending",
                                        "activeForm": inp.get("activeForm") or ""}
            elif name == "TaskUpdate":
                tid = str(inp.get("taskId")) if inp.get("taskId") is not None else link.get("task_id")
                status = inp.get("status")
                if tid is not None:
                    if status == "deleted":
                        th["state"].pop(tid, None)
                    elif tid in th["state"] and status:
                        th["state"][tid]["status"] = status
            elif name == "TaskList":
                snap = link.get("task_list")
                if snap is not None:
                    th["seen"] = True
                    th["order"] = []
                    th["state"] = {}
                    for t in snap:
                        tid = t["id"]
                        th["order"].append(tid)
                        th["state"][tid] = {"content": t.get("subject") or "",
                                            "status": t.get("status") or "pending", "activeForm": ""}
        if first_task_call is not None and th["seen"]:
            first_task_call["task_snapshot"] = snapshot(th)


def _latest(logical, col):
    """Most-recent non-null value in a column across the session (project/branch
    show the latest, matching the dashboard's session posture)."""
    for row in reversed(logical):
        if row[col]:
            return row[col]
    return "" if col == 10 else None


def _build_turn(members):
    """Seed a turn item from its first fragment(s). Prose = joined non-empty
    fragment text; anchor/model = the prose-bearing fragment (empirically exactly
    one per turn); member_uuids = all fragment uuids. Fragments arriving later
    (possibly non-consecutive — interleaved with a tool_result) fold in via
    _extend_turn, which re-promotes the anchor/model once a prose fragment lands."""
    first = members[0]
    item = {
        "kind": "assistant",
        "anchor": {"session_id": None, "uuid": first[1], "id": first[0]},
        "member_uuids": [first[1]],
        "ts": first[2],
        "text": "",
        "blocks": [],
        "model": first[6],
        "is_sidechain": bool(first[9]),
        # subagent_key / parent_uuid are SEED-sourced (the first fragment, the
        # turn's entry point) and NOT re-promoted in _fold_fragment — the prose
        # anchor's parent_uuid is an intra-turn link, not the entry point (Codex
        # P1). subagent_key is uniform across a turn's fragments (one file).
        "subagent_key": _subagent_key(first[12]),
        "parent_uuid": first[13],
        "_msg_id": first[7],
        "_req_id": first[8],
        # Internal threading for the Phase 4b skill-body fold (analogous to
        # _msg_id/_req_id); consumed + del'd before items are returned, never in
        # the public JSON. Meaningful only on meta skill items, harmless here.
        "_source_tool_use_id": first[14],
        "_has_prose": False,
    }
    # #177: stop_reason / attribution_* (tail-appended cols 15/16/17) are seeded
    # by the _fold_fragment(item, first) call below — the same seed-then-fold path
    # model/text/is_sidechain already use. _fold_fragment applies the last-non-null
    # guard, so a single-fragment turn is covered there and omitted keys (never
    # None) preserve the absent-when-absent contract.
    _fold_fragment(item, first)
    for m in members[1:]:
        _extend_turn(item, m)
    return item


def _extend_turn(item, row):
    """Fold one more same-turn assistant fragment into an existing turn item:
    append its uuid + blocks + non-empty prose. The FIRST fragment carrying prose
    promotes the anchor/model to itself (the prose-bearing fragment is the
    canonical anchor); subsequent prose fragments only extend the joined text."""
    item["member_uuids"].append(row[1])
    _fold_fragment(item, row)


def _fold_fragment(item, row):
    blocks = item["blocks"]
    try:
        blocks.extend(_json.loads(row[5] or "[]"))
    except (ValueError, TypeError):
        pass
    frag_text = (row[4] or "").strip()
    if frag_text:
        if not item["_has_prose"]:
            # First prose fragment becomes the canonical anchor / model.
            item["anchor"]["uuid"] = row[1]
            item["anchor"]["id"] = row[0]
            item["model"] = row[6]
            item["is_sidechain"] = bool(row[9])
            item["_msg_id"] = row[7]
            item["_req_id"] = row[8]
            item["_has_prose"] = True
            item["text"] = frag_text
        else:
            item["text"] = item["text"] + "\n" + frag_text
    # #177: stop_reason = last-non-null fragment value (the terminal fragment
    # carries the real reason); attribution_* = last-non-null (turn-level
    # constant). A later null fragment must NOT blank an earlier value — hence
    # the `is not None` guard rather than an unconditional assign.
    if row[15] is not None:
        item["stop_reason"] = row[15]
    if row[16] is not None:
        item["attribution_skill"] = row[16]
    if row[17] is not None:
        item["attribution_plugin"] = row[17]


def _build_simple(row):
    """A human, tool_result, or assistant-with-null-msg_id item (no turn grouping,
    no cost). An assistant row routes here only when its msg_id is NULL (no turn
    key → no session_entries join); it carries an explicit cost_usd of 0.0 and NO
    internal _msg_id/_req_id keys, so the cost loop's KeyError path can never fire
    (I2). The model is preserved for assistant rows."""
    (rid, u, ts, etype, text, blocks, model, msg_id, req_id, is_sc, cwd, branch,
     source_path, parent_uuid, source_tool_use_id,
     stop_reason, attr_skill, attr_plugin) = row
    try:
        parsed = _json.loads(blocks or "[]")
    except (ValueError, TypeError):
        parsed = []
    item = {
        "kind": etype,
        "anchor": {"session_id": None, "uuid": u, "id": rid},
        "member_uuids": [u],
        "ts": ts,
        "text": text,
        "blocks": parsed,
        "is_sidechain": bool(is_sc),
        "subagent_key": _subagent_key(source_path),
        "parent_uuid": parent_uuid,
        # Internal threading for the Phase 4b skill-body fold (consumed + del'd
        # before return). Carried on every simple item; meaningful only on the
        # meta skill body row.
        "_source_tool_use_id": source_tool_use_id,
    }
    if etype == "assistant":
        item["model"] = model
        item["cost_usd"] = 0.0
        # #177: stop_reason / attribution are assistant-only — a null-msg_id
        # assistant turn still carries them. Omitted when null (absent-when-
        # absent). Human / tool_result simple items never get these keys.
        if stop_reason is not None:
            item["stop_reason"] = stop_reason
        if attr_skill is not None:
            item["attribution_skill"] = attr_skill
        if attr_plugin is not None:
            item["attribution_plugin"] = attr_plugin
    return item


def search_conversations(reader, query, *, limit=50, offset=0,
                         kind="all", fts_available=None,
                         date_from=None, date_to=None, projects=None,
                         cost_min=None, cost_max=None, rebuild_min=None,
                         models=None, continuation=None) -> dict:
    """Cross-session search (spec §3.3). The page comes from the search index
    (bm25 rank), the excerpts from the originals of that page. Hits deduped by
    (session_id, uuid); each carries the turn's cost.

    #177 S6: ``kind`` (one of ``_SEARCH_KINDS``) scopes the search to a column
    family — ``all`` is unfiltered, ``prompts``/``assistant`` filter the prose
    column + entry_type, ``tools``/``thinking`` filter the split index columns.
    #217 S2 / E7: ``title`` searches the external-content title FTS over
    conversation_ai_titles → one SESSION-level hit per matching session, anchored
    to that session's first turn, ``match_kinds:["title"]``, snippet = the matched
    title. #217 S2 / I-3: ``files`` searches ``conversation_file_touches`` (the
    write-class file-touch axis) → one hit per DISTINCT ``(session_id, file_path)``,
    anchored to that group's MOST-RECENT touch, ``match_kinds:["file"]``, snippet =
    the file path. Every hit gains ``match_kinds`` (sorted badges; prose never badges).
    An unknown ``kind`` raises ``ValueError`` (route → 400).

    #217 S2 / Filtered-search: the browse filters restrict the search to matching
    sessions, applied uniformly across EVERY kind as a session-scope
    ``session_id IN (...)`` predicate (``_resolve_search_session_filter``).

    A hit whose original cannot be read stays, without an excerpt and with its
    state. ``incomplete`` counts the conversations that could not be searched, or
    not in full; it is absent when there are none.

    Without FTS5 (``fts_available`` overrides the detection, a test seam) the
    originals are searched themselves, newest first. ``total`` then counts the hits
    so far, and ``partial`` says how far the search got and carries the
    ``continuation`` that goes on from there. A continuation of another search
    raises ``InvalidContinuation``."""
    if kind not in _SEARCH_KINDS:
        raise ValueError(f"unknown kind: {kind}")
    if continuation is not None and kind in ("title", "files"):
        from _lib_transcript_search import InvalidContinuation
        raise InvalidContinuation(f"a search of kind {kind} is not continued")
    q = (query or "").strip()
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    if fts_available is None:
        fts_available = reader.has_fts()
    # Resolved ONCE and reused by every kind; "" when no axis is set.
    filt_sql, filt_params = _resolve_search_session_filter(reader, {
        "date_from": date_from, "date_to": date_to,
        "projects": list(projects) if projects else None,
        "cost_min": cost_min, "cost_max": cost_max, "rebuild_min": rebuild_min,
        # #278 Theme C: the model-family axis, folded in like projects.
        "models": list(models) if models else None,
    })
    args = (reader, q, limit, offset)
    unread: frozenset = frozenset()
    if not q:
        out = {"query": q, "mode": "fts" if fts_available else "like",
               "hits": [], "total": 0}
    elif kind == "title":
        out = _search_title(*args, fts_available, filt_sql, filt_params)
    elif kind == "files":
        out = _search_files(*args, filt_sql, filt_params)
    elif fts_available and continuation is None:
        out = _search_fts(*args, kind, filt_sql, filt_params)
    else:
        out, unread = _search_scan(*args, kind, continuation, filt_sql,
                                   filt_params)
    out.update(kind=kind, search_depth="full")
    if q and kind != "title":
        unread |= reader.not_searchable(filt_sql, filt_params)
        if unread:
            out["incomplete"] = len(unread)
    return out


def _row_to_hit(uuid_, sid, ts, cwd, snippet, msg_id, req_id, match_kinds=None,
                snippet_parts=None):
    """Build one hit WITHOUT cost — cost is batched onto the FINAL page in
    _attach_costs (I1: no per-hit _turn_cost_map round-trip). The turn key rides
    on the private `_turn_key` field until the batch maps it to `cost_usd`.
    #177 S6: ``match_kinds`` (sorted non-prose badges) is attached per hit.
    #1036: ``snippet_parts`` is the structured excerpt the viewer renders; the
    FTS paths pass the parts their markers produced, every other path (LIKE,
    title LIKE, files) gets one unmatched part via ``plain_snippet_parts``."""
    return {
        "session_id": sid,
        "uuid": uuid_,
        "project_label": _project_label(cwd),
        "ts": ts,
        "snippet": snippet,
        "snippet_parts": (snippet_parts if snippet_parts is not None
                          else plain_snippet_parts(snippet)),
        "match_kinds": match_kinds or [],
        "_turn_key": (msg_id, req_id) if msg_id is not None and req_id is not None
                     else None,
    }


def _attach_costs(conn, page):
    """Compute turn cost for the FINAL page's hits in ONE _turn_cost_map call,
    then map it onto each hit and drop the private `_turn_key`. Off-page and
    duplicate hits never reach here, so we never compute cost for them (I1)."""
    keys = [h["_turn_key"] for h in page if h.get("_turn_key") is not None]
    costs = _turn_cost_map(conn, keys) if keys else {}
    for h in page:
        tk = h.pop("_turn_key", None)
        h["cost_usd"] = round(costs.get(tk, 0.0), 6) if tk is not None else 0.0
    return page


def _attach_titles(conn, page):
    """Stamp each final-page hit with its session's title — ONE batched read over
    the distinct page session_ids (parallel to _attach_costs). Fallback
    project_label → session_id, matching list_conversations (#165 Q4)."""
    titles = session_titles_indexed_map(
        conn, list({h["session_id"] for h in page}))
    for h in page:
        sid = h["session_id"]
        h["title"] = titles.get(sid) or h.get("project_label") or sid
    return page


def _session_filter_pred(col, filt_sql):
    """The session-scope filter fragment shared by the four ``_search_*``
    subroutines (#219 S2.2): ``" AND <col> IN (<filt_sql>)"`` when a browse filter
    is active, else ``""`` (the no-filter fast path). ``col`` is the caller's
    table-qualified session_id column (``cm.session_id`` / ``t.session_id`` /
    ``ft.session_id`` / bare ``session_id``)."""
    return f" AND {col} IN ({filt_sql})" if filt_sql else ""


def _attach_search_meta(reader, hits):
    """The shared search-hit enrichment tail (#219 S2.2): per-turn cost,
    per-session title/label, and the state of a session whose originals cannot
    all be read. While one of them has to be read again nothing of it is shown."""
    _attach_titles(reader, _attach_costs(reader, hits))
    states = {sid: reader.source_state(sid)
              for sid in {h["session_id"] for h in hits}}
    for h in hits:
        state = states[h["session_id"]]
        h.update(state.fields())
        if state.state == "changed" and not {"title", "file"} & set(
                h["match_kinds"]):
            h.update(snippet=None, snippet_parts=[])
    return hits


def _like_escape(q):
    """Escape the LIKE wildcards/escape-char in ``q`` (no surrounding ``%``),
    paired with ``ESCAPE '\\'``. The ESCAPE char (``\\``) is escaped FIRST, then
    the wildcards — otherwise a query containing a backslash (incl. a trailing
    one) mis-escapes any appended ``%`` and the LIKE silently matches nothing.

    Single source of the escape chain (#217 S2 / I-3 review Minor #3):
    ``_like_pattern`` (substring) and ``_search_files``'s substring pattern both
    build on this so the escaping is defined exactly once."""
    return q.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _like_pattern(q):
    """Build the SUBSTRING LIKE pattern for `q` — ``%`` + escaped(q) + ``%`` —
    paired with ``ESCAPE '\\'`` in the queries below. The escape chain is
    single-sourced in ``_like_escape``."""
    return "%" + _like_escape(q) + "%"


# #1036: structured search snippets. snippet() decorates matches with markers
# bound as parameters; a row's output is parsed only when its own source column
# contains neither marker (checked in the SAME statement, so the check sees the
# exact text snippet() decorated), else the row retries with the next candidate.
# The legacy bracket `snippet` (the CLI's form, frozen by O2) is rebuilt from
# the parts and equals snippet(…,'[',']',' … ',12) byte for byte: the markers
# change only the inserted decorations, never FTS5's fragment selection.
SNIPPET_MAX_CANDIDATES = 64
_SNIPPET_ELLIPSIS = " … "
_SNIPPET_TOKENS = 12
_SNIPPET_ID_CHUNK = 300   # rowids per IN-list, well under SQLite's variable cap
# FTS-column index → its column in the table the excerpts are cut from.
_CONVERSATION_FTS_SOURCE_COLS = ("text", "search_tool", "search_thinking")


def _snippet_markers(n: int) -> tuple:
    """(OPEN(n), CLOSE(n)): each holds U+E000 only at index 0, neither is a
    prefix of the other, and neither contains whitespace or the ellipsis — so
    an occurrence in snippet() output lies wholly inside copied source text or
    wholly inside one inserted marker."""
    return ("\ue000cctally:" + str(n) + ":open\ue001",
            "\ue000cctally:" + str(n) + ":close\ue001")


def _split_marked_snippet(text: str, open_m: str, close_m: str):
    """Split marker-decorated snippet() output into ``[{text, match}]`` parts.
    An unmatched part runs up to the next OPEN, a matched part from there to the
    next CLOSE. Empty unmatched parts are dropped; adjacent matched parts stay
    separate. A sequence that does not alternate OPEN … CLOSE returns None (the
    caller treats it as a collision)."""
    parts = []
    pos = 0
    while True:
        o = text.find(open_m, pos)
        c = text.find(close_m, pos)
        if o < 0:
            if c >= 0:
                return None              # a CLOSE with no OPEN
            if pos < len(text):
                parts.append({"text": text[pos:], "match": False})
            return parts
        if 0 <= c < o:
            return None                  # a CLOSE before the next OPEN
        if o > pos:
            parts.append({"text": text[pos:o], "match": False})
        start = o + len(open_m)
        end = text.find(close_m, start)
        if end < 0 or open_m in text[start:end]:
            return None                  # unterminated or nested OPEN
        parts.append({"text": text[start:end], "match": True})
        pos = end + len(close_m)


def _legacy_from_parts(parts: list) -> str:
    """The legacy bracket form: matched parts wrapped in ``[``/``]``."""
    return "".join("[" + p["text"] + "]" if p["match"] else p["text"]
                   for p in parts)


def plain_snippet_parts(text) -> list:
    """Parts for a snippet that carries no FTS markers (LIKE, title LIKE, file
    and every Codex hit): one unmatched part, or ``[]`` when empty or NULL."""
    return [{"text": text, "match": False}] if text else []


def _extract_fts_snippets(conn, *, fts_table: str, content_table: str,
                          content_rowid: str, source_col: str, col: int,
                          match_expr: str, rowids) -> dict:
    """{rowid: (legacy snippet, parts)} for the given rowids that ``match_expr``
    matches. Per candidate ``n`` one statement per rowid chunk selects
    snippet() decorated with OPEN(n)/CLOSE(n) and the row's collision flag;
    only collided (or non-alternating) rows retry at ``n + 1``. Rows still
    pending after the last candidate get SQLite's empty-marker excerpt as one
    unmatched part and the literal-bracket legacy string. Identifiers are
    module constants, never user input."""
    out = {}
    pending = list(dict.fromkeys(rowids))
    select_from = (
        f"FROM {fts_table} JOIN {content_table} src "
        f"ON src.{content_rowid} = {fts_table}.rowid "
        f"WHERE {fts_table} MATCH ? AND src.{content_rowid} IN ")
    for n in range(SNIPPET_MAX_CANDIDATES):
        if not pending:
            break
        open_m, close_m = _snippet_markers(n)
        retry = []
        for i in range(0, len(pending), _SNIPPET_ID_CHUNK):
            chunk = pending[i:i + _SNIPPET_ID_CHUNK]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT src.{content_rowid}, "
                f"snippet({fts_table}, {int(col)}, ?, ?, ?, {_SNIPPET_TOKENS}), "
                f"instr(src.{source_col}, ?) > 0 OR instr(src.{source_col}, ?) > 0 "
                f"{select_from}({ph})",
                (open_m, close_m, _SNIPPET_ELLIPSIS, open_m, close_m,
                 match_expr, *chunk),
            ).fetchall()
            for rid, snip, collided in rows:
                if collided:
                    retry.append(rid)
                    continue
                if snip is None:
                    out[rid] = (None, [])
                    continue
                parts = _split_marked_snippet(snip, open_m, close_m)
                if parts is None:
                    retry.append(rid)
                    continue
                out[rid] = (_legacy_from_parts(parts), parts)
        pending = retry
    for i in range(0, len(pending), _SNIPPET_ID_CHUNK):
        chunk = pending[i:i + _SNIPPET_ID_CHUNK]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT src.{content_rowid}, "
            f"snippet({fts_table}, {int(col)}, ?, ?, ?, {_SNIPPET_TOKENS}), "
            f"snippet({fts_table}, {int(col)}, ?, ?, ?, {_SNIPPET_TOKENS}) "
            f"{select_from}({ph})",
            ("", "", _SNIPPET_ELLIPSIS, "[", "]", _SNIPPET_ELLIPSIS,
             match_expr, *chunk),
        ).fetchall()
        for rid, plain, legacy in rows:
            out[rid] = (legacy, plain_snippet_parts(plain))
    return out


def _fts_snippets(conn, fts_q, ids, col=0):
    """{rowid: (legacy snippet, parts)} for these ids of the table that
    ``_lib_transcript_search.page_snippets`` made (#149). #177 S6: ``col``
    selects which FTS column the snippet is drawn from (0=text, 1=search_tool,
    2=search_thinking) so a tool/thinking hit shows its matching content."""
    if not ids:
        return {}
    return _extract_fts_snippets(
        conn, fts_table="fts", content_table="page", content_rowid="id",
        source_col=_CONVERSATION_FTS_SOURCE_COLS[int(col)], col=int(col),
        match_expr=fts_q, rowids=ids)


# #177 S6: FTS-column index → badge label (col 0 = prose = no badge).
_KIND_PROBE_COLUMNS = (("search_tool", "tool"), ("search_thinking", "thinking"))
_SNIPPET_COL_PREFERENCE = (("tool", 1), ("thinking", 2))   # prose (0) is default


def _match_kinds(conn, fts_q, rids_by_group):
    """{group -> sorted [badges]} via marker-based column probes (spec F3).

    A column "matched" iff a column-filtered sub-MATCH returns its rowid — NOT
    iff snippet() is non-empty (snippet returns the column's unmarked text for
    non-matching columns). Probes aggregate across ALL matched rowids of each
    page group's ``(session_id, uuid)``, so a multi-row hit badges completely.
    Prose (col 0) is never a badge. ``fts_q`` is the un-column-filtered term
    expression (the per-column wrapping is applied here)."""
    all_rids = sorted({r for rids in rids_by_group.values() for r in rids})
    hits_by_col = {
        label: _rowids_matching(conn, f"{{{col}}}: ({fts_q})", all_rids)
        for col, label in _KIND_PROBE_COLUMNS}
    return {grp: [lbl for (_c, lbl) in _KIND_PROBE_COLUMNS
                  if set(rids) & hits_by_col[lbl]]
            for grp, rids in rids_by_group.items()}


def _rowids_matching(conn, match_expr, rowids):
    """Which of these ids a MATCH over ``fts`` returns."""
    out = set()
    for i in range(0, len(rowids), _SNIPPET_ID_CHUNK):
        chunk = rowids[i:i + _SNIPPET_ID_CHUNK]
        out.update(rid for (rid,) in conn.execute(
            "SELECT rowid FROM fts WHERE fts MATCH ? AND rowid IN (%s)"
            % ",".join("?" for _ in chunk), (match_expr, *chunk)))
    return out


def _search_fts(reader, q, limit, offset, kind, filt_sql="", filt_params=()):
    """One page from the index, its excerpts from the originals.

    All of dedup + paging + total live in SQL (#149) so Python never holds more
    than one page of hits, regardless of corpus match count. The index keeps the
    postings of removed records, so every statement joins the records first:
    CROSS JOIN fixes that order."""
    import _lib_transcript_search as search
    from _lib_transcript_sources import ParsedRecord

    fts_q = _fts_query(q, prefix_last=True)
    match_expr = _kind_match_expr(kind, fts_q)
    entry_type = _KIND_ENTRY_TYPE.get(kind)
    matching = (
        "FROM fts CROSS JOIN conversation_messages cm ON cm.id = fts.rowid "
        "WHERE fts MATCH ?"
        + (" AND cm.entry_type = ?" if entry_type is not None else "")
        + _session_filter_pred("cm.session_id", filt_sql))
    args = (match_expr, *(() if entry_type is None else (entry_type,)),
            *filt_params)
    # Exact post-dedup logical total.
    total = reader.execute(
        "SELECT COUNT(*) FROM (SELECT DISTINCT cm.conversation_no, cm.uuid_key "
        + matching + ")", args).fetchone()[0]
    # One row per logical (session_id, uuid), the best by (bm25, ts DESC), then
    # by place, which is the same in every generation of the index.
    #
    # bm25 is materialized as a plain `rank` column in the inner `matched` CTE
    # before the window function runs: FTS5 auxiliary functions may only be used
    # directly against the MATCH query, NOT inside a window ORDER BY. Weights:
    # prose > tool > thinking.
    page = reader.execute(
        "WITH matched AS ("
        "  SELECT cm.id AS rid, cm.conversation_no AS cno, "
        "         cm.uuid_key AS ukey, cm.timestamp_utc AS ts, "
        "         cm.source_path AS path, cm.byte_offset AS at, "
        "         bm25(fts, 10.0, 3.0, 1.0) AS rank " + matching + "), "
        "ranked AS ("
        "  SELECT *, ROW_NUMBER() OVER (PARTITION BY cno, ukey "
        "             ORDER BY rank, ts DESC, path DESC, at DESC) AS rn, "
        "         group_concat(rid) OVER (PARTITION BY cno, ukey) AS rids "
        "  FROM matched), "
        "page AS ("
        "  SELECT * FROM ranked WHERE rn = 1 "
        "  ORDER BY rank, ts DESC, path DESC, at DESC LIMIT ? OFFSET ?) "
        "SELECT page.rid, cm.session_id, cm.uuid, cm.timestamp_utc, cm.cwd, "
        "       cm.msg_id, cm.req_id, page.rids "
        "FROM page CROSS JOIN conversation_messages cm ON cm.id = page.rid "
        "ORDER BY page.rank, page.ts DESC, page.path DESC, page.at DESC",
        (*args, limit, offset)).fetchall()
    badges = _match_kinds(reader, fts_q, {
        row[0]: [int(one) for one in str(row[7]).split(",")] for row in page})
    found = reader.records([row[0] for row in page], partial=True)
    snips = search.page_snippets(
        [(rid, one.row.text, one.row.search_tool, one.row.search_thinking)
         for rid, one in found.items() if isinstance(one, ParsedRecord)],
        match_expr, fts_q, badges)
    hits = []
    for (rid, sid, uuid, ts, cwd, mid, rqd, _rids) in page:
        # A selected row without an excerpt, because its original cannot be read
        # or not in time, keeps its position with a NULL
        # snippet; a hit is never dropped (page length and offset-based
        # pagination stay exact).
        snippet, parts = snips.get(rid, (None, []))
        hits.append(_row_to_hit(uuid, sid, ts, cwd, snippet, mid, rqd,
                                match_kinds=badges[rid], snippet_parts=parts))
    return {"query": q, "mode": "fts",
            "hits": _attach_search_meta(reader, hits),
            "total": total}


def _prefer_snippet_columns(conn, fts_q, badges, snips):
    """Replace a hit's prose snippet with its matched column's snippet when the
    prose column did NOT match (prose → tool → thinking preference). ``badges``
    is ``{rowid: badges}`` of the page; a hit without one keeps its prose
    snippet."""
    badged = [rid for rid, kinds in badges.items() if kinds]
    if not badged:
        return snips
    prose_hits = _rowids_matching(conn, f"{{text}}: ({fts_q})", badged)
    by_col = {}   # snippet column index -> [rids needing it]
    for rid in badged:
        if rid in prose_hits:
            continue   # prose matched the survivor → keep col 0
        for label, col in _SNIPPET_COL_PREFERENCE:
            if label in badges[rid]:
                by_col.setdefault(col, []).append(rid)
                break
    for col, rids in by_col.items():
        col_fts = _kind_match_expr(
            "tools" if col == 1 else "thinking", fts_q)
        # Update-only (#1036 R3-P2): the column-filtered MATCH can miss a
        # selected row whose badge came from a sibling row of its group; that
        # row keeps its primary (snippet, parts), never a NULL replacement.
        snips.update(_fts_snippets(conn, col_fts, rids, col=col))
    return snips


def _search_scan(reader, q, limit, offset, kind, continuation,
                 filt_sql="", filt_params=()):
    """``_search_fts`` without FTS5: ``(answer, conversations that could not be
    read)``. One substring, not separate words."""
    import _lib_transcript_search as search

    page = search.scan_without_fts(
        reader, q, kind=kind, limit=limit, continuation=continuation,
        skip=0 if continuation else offset, filter_sql=filt_sql,
        filter_params=filt_params)
    hits = [_row_to_hit(row[1], row[16], row[2], row[8],
                        _manual_snippet(hit.text, q), row[5], row[6],
                        match_kinds=sorted(hit.kinds))
            for hit in page.hits for row in (hit.row,)]
    out = {"query": q, "mode": "like",
           "hits": _attach_search_meta(reader, hits), "total": page.total}
    if page.continuation is not None:
        out["partial"] = {"searched_to_utc": page.searched_to_utc,
                          "next_cursor": page.continuation}
    return out, page.unread


def _search_title(conn, q, limit, offset, fts_available, filt_sql="", filt_params=()):
    """#217 S2 / E7: ``kind=title`` cross-session search over the per-session AI
    title (conversation_ai_titles). Emits ONE SESSION-level hit per matching
    session, anchored to that session's FIRST turn, ``match_kinds:["title"]``,
    snippet = the matched title.

    FTS5 available: ``MATCH ai_title`` over the external-content
    ``conversation_title_fts``; the snippet comes from FTS ``snippet()``. Else: a
    LIKE scan over ``conversation_ai_titles`` with the whole title as the snippet
    (degraded; no marked span).

    P2-9 (load-bearing): a session's title counts toward ``total`` and the page
    ONLY when the session is listed and has an anchorable first turn, so a title
    whose session has no surviving message is excluded from both — no lying count.
    The page is ordered by the start stored per conversation, and the first turn is
    looked up for the rows of the page only."""
    if fts_available:
        match = _fts_query(q, prefix_last=True)
        source = ("conversation_title_fts f CROSS JOIN conversation_ai_titles t "
                  "ON t.rowid = f.rowid")
        where, carry = "f.conversation_title_fts MATCH ?", "t.rowid"
    else:
        match = _like_pattern(q)
        source = "conversation_ai_titles t"
        where, carry = "t.ai_title LIKE ? ESCAPE '\\'", "t.ai_title"
    source += " JOIN conversation_sessions s ON s.session_id = t.session_id"
    where += (_session_filter_pred("t.session_id", filt_sql)
              + " AND EXISTS (SELECT 1 FROM conversation_messages cm "
                "WHERE cm.session_id = t.session_id)")
    args = (match, *filt_params)
    total = conn.execute(
        f"SELECT COUNT(*) FROM {source} WHERE {where}", args).fetchone()[0]
    rows = conn.execute(
        "WITH page AS MATERIALIZED ("
        f"  SELECT t.session_id AS sid, {carry} AS carry, "
        f"         s.started_utc AS ats FROM {source} WHERE {where} "
        "  ORDER BY s.started_utc DESC, t.session_id DESC LIMIT ? OFFSET ?), "
        "anchored AS MATERIALIZED ("
        "  SELECT *, (SELECT cm.id FROM conversation_messages cm "
        "    WHERE cm.session_id = sid ORDER BY cm.timestamp_utc, "
        "    cm.source_path, cm.byte_offset LIMIT 1) AS aid FROM page) "
        "SELECT a.sid, cm.uuid, cm.timestamp_utc, cm.cwd, cm.msg_id, "
        "       cm.req_id, a.carry "
        "FROM anchored a CROSS JOIN conversation_messages cm ON cm.id = a.aid "
        "ORDER BY a.ats DESC, a.sid DESC",
        (*args, limit, offset)).fetchall()
    snips = _extract_fts_snippets(
        conn, fts_table="conversation_title_fts",
        content_table="conversation_ai_titles", content_rowid="rowid",
        source_col="ai_title", col=0, match_expr=match,
        rowids=[r[6] for r in rows]) if fts_available and rows else {}
    hits = []
    for (sid, auuid, ats, acwd, amid, arqd, carried) in rows:
        snip, parts = (snips.get(carried, (None, [])) if fts_available
                       else (carried, None))
        hits.append(_row_to_hit(auuid, sid, ats, acwd, snip, amid, arqd,
                                match_kinds=["title"], snippet_parts=parts))
    return {"query": q, "mode": "fts" if fts_available else "like",
            "hits": _attach_search_meta(conn, hits),
            "total": total}


def _search_files(conn, q, limit, offset, filt_sql="", filt_params=()):
    """#217 S2 / I-3: ``kind=files`` cross-session search over the write-class
    file-touch axis (``conversation_file_touches``). Emits one hit per DISTINCT
    ``(session_id, file_path)``, anchored to that group's MOST-RECENT touch
    (its message's ``(uuid, ts, cwd, msg_id, req_id)``), ``match_kinds:["file"]``,
    snippet = the file path. ``total`` = the distinct ``(session_id, file_path)``
    count.

    Match shape (#223): the query binds a SUBSTRING pattern (``%`` + escaped(q)
    + ``%``) for EVERY query — a bare basename, a mid-path fragment, or a
    leading-separator path all match. ``LIKE`` stays case-insensitive (ASCII).

    P2-9 (#219 S2.1): the COUNT and the page join the SAME message rows, so a
    touch without one is excluded from BOTH."""
    groups = (
        "WITH touched AS ("
        "  SELECT ft.session_id AS sid, ft.file_path AS fp, cm.id AS aid, "
        "         ROW_NUMBER() OVER (PARTITION BY ft.session_id, ft.file_path "
        "           ORDER BY cm.timestamp_utc DESC, cm.source_path DESC, "
        "                    cm.byte_offset DESC) AS rn "
        "  FROM conversation_file_touches ft "
        "  CROSS JOIN conversation_messages cm ON cm.id = ft.message_id "
        "  WHERE ft.file_path LIKE ? ESCAPE '\\'"
        + _session_filter_pred("ft.session_id", filt_sql) + ") ")
    args = (_like_pattern(q), *filt_params)
    total = conn.execute(
        groups + "SELECT COUNT(*) FROM touched WHERE rn = 1",
        args).fetchone()[0]
    rows = conn.execute(
        groups + "SELECT t.sid, t.fp, cm.uuid, cm.timestamp_utc, cm.cwd, "
        "       cm.msg_id, cm.req_id "
        "FROM touched t CROSS JOIN conversation_messages cm ON cm.id = t.aid "
        "WHERE t.rn = 1 "
        "ORDER BY cm.timestamp_utc DESC, t.sid DESC, t.fp DESC "
        "LIMIT ? OFFSET ?",
        (*args, limit, offset)).fetchall()

    hits = [_row_to_hit(uuid_, sid, ts, cwd, fp, mid, rqd, match_kinds=["file"])
            for (sid, fp, uuid_, ts, cwd, mid, rqd) in rows]
    return {"query": q, "mode": "like",
            "hits": _attach_search_meta(conn, hits),
            "total": total}


# #177 S6: kind facets. `all` is the unfiltered MATCH; `prompts`/`assistant`
# filter the prose column AND the entry_type; `tools`/`thinking` filter the
# split index columns. #217 S2 / E7: `title` is a CROSS-SESSION-SEARCH-ONLY kind
# (external-content title FTS over conversation_ai_titles, session-level hits).
# Validated in search_conversations (an unknown kind raises ValueError → the
# route maps it to a 400).
#
# P1-1 (load-bearing kind-validation SPLIT): `_SEARCH_KINDS` (cross-session
# search) carries `title` (and is ready for `files` in I-3); `_FIND_KINDS` (the
# in-conversation /find route) does NOT — `find_in_conversation` indexes
# `_FIND_KIND_COLUMNS[kind]`, which has no entry for `title`/`files`, so accepting
# them there would KeyError → 500. Keeping the two enums distinct makes
# `/find?kind=title` a clean 400, never a 500.
_SEARCH_KINDS = ("all", "prompts", "assistant", "tools", "thinking", "title", "files")
_FIND_KINDS = ("all", "prompts", "assistant", "tools", "thinking")
_KIND_COLUMN = {"prompts": "text", "assistant": "text",
                "tools": "search_tool", "thinking": "search_thinking"}
_KIND_ENTRY_TYPE = {"prompts": "human", "assistant": "assistant"}


def _fts_query(q, prefix_last=False):
    """Quote each whitespace term as an FTS5 string literal so punctuation /
    operators in user input can't error the MATCH or inject FTS syntax. When
    ``prefix_last`` is set, the final term gets a trailing ``*`` (valid FTS5
    quoted-prefix syntax) so ``cache.d`` matches ``cache.db`` while typing — a
    ``*`` INSIDE the quotes is a literal char, so the prefix marker lives
    outside the closing quote (#177 S6)."""
    terms = [t for t in q.split() if t]
    if not terms:
        return '""'
    quoted = ['"' + t.replace('"', '""') + '"' for t in terms]
    if prefix_last:
        quoted[-1] += "*"
    return " ".join(quoted)


def _kind_match_expr(kind, fts_q):
    """Wrap the term expression in a column filter for the kind (#177 S6).
    ``all`` stays unfiltered; ``prompts``/``assistant`` filter the prose column
    (the entry_type split is a separate SQL predicate, applied by the caller)."""
    col = _KIND_COLUMN.get(kind)
    return f"{{{col}}}: ({fts_q})" if col else fts_q


# ===========================================================================
# #177 S6: in-conversation find — rendered-turn anchors (spec §2 find endpoint).
# ===========================================================================

_FIND_ANCHOR_CAP = 500

# #217 S4 / I-1.1: bound the regex/case Python-scan (Codex P2, ReDoS/perf).
# An over-long pattern/query is rejected outright (empty result, no scan); each
# scanned column value is also clipped before the predicate runs so a single
# huge tool result can't pin a catastrophic-backtracking regex. Best-effort —
# not a full ReDoS defense, but it bounds the worst case to a fixed budget.
_FIND_REGEX_MAX_LEN = 1000
_FIND_SCAN_TEXT_CAP = 200_000

# Which physical-row columns the find match probes per kind, and the badge label
# each non-prose column contributes. ``text`` maps to the synthetic ``prose``
# label so a prose-only match still anchors a turn but never badges.
_FIND_KIND_COLUMNS = {
    "all": (("text", "prose"), ("search_tool", "tool"),
            ("search_thinking", "thinking")),
    "prompts": (("text", "prose"),),
    "assistant": (("text", "prose"),),
    "tools": (("search_tool", "tool"),),
    "thinking": (("search_thinking", "thinking"),),
}


def find_in_conversation(reader, session_id, query, *, kind="all",
                         fts_available=None, cap=_FIND_ANCHOR_CAP,
                         regex=False, case=False):
    """Document-ordered rendered-turn anchors for in-conversation find (#177 S6).

    Anchor identity is rendered-turn identity (spec F1): the match for the session
    yields physical-row uuids, then the shared assembly (the S5 outline precedent —
    1:1 grouping parity by construction) maps each matched row onto its rendered
    item via ``member_uuids``. Matched rows folding into the same item (assistant
    fragments, owned tool results, skill bodies) collapse to ONE anchor whose
    ``match_kinds`` aggregates across its matched members; document order =
    assembly order (bm25 unused here). ``total`` counts rendered-turn anchors
    PRE-cap; the list caps at ``cap`` with ``anchors_truncated``. Returns None for
    an unknown session; an unknown ``kind`` raises ValueError (route → 400).
    Empty/whitespace query → empty.

    P1-1: validates against ``_FIND_KINDS`` (NOT ``_SEARCH_KINDS``), so the
    cross-session-only ``title``/``files`` kinds raise ValueError here (the route
    → 400) rather than reaching ``_FIND_KIND_COLUMNS[kind]`` and KeyError → 500.

    #217 S4 / I-1.1 — ``regex`` / ``case``, and an SQLite without FTS5, read the
    session's texts instead of the index. They look at the SAME columns, produce
    the SAME ``{uuid -> labels}`` map and feed the SAME assembly-to-anchor loop —
    only the matcher differs. ``case`` only → case-sensitive substring;
    ``regex`` → per-row ``re.search`` compiled once (``re.IGNORECASE`` unless
    ``case``). Their scan is bounded by ``_FIND_REGEX_MAX_LEN`` (query/pattern
    length) and ``_FIND_SCAN_TEXT_CAP`` (per-row scanned text)."""
    if kind not in _FIND_KINDS:
        raise ValueError(f"unknown kind: {kind}")
    # Cheap existence probe (one indexed SELECT) BEFORE the full assembly, so an
    # empty query opening the find bar pays nothing — yet the unknown-session →
    # None contract (the route's 404) is preserved.
    if not reader.exists(session_id):
        return None
    if fts_available is None:
        fts_available = reader.has_fts()
    q = (query or "").strip()
    scan = bool(regex or case)
    mode = ("regex" if regex else "like") if scan or not fts_available else "fts"

    def answer(anchors=()):
        # Asked last: only then it is known what could not be read.
        return {"total": len(anchors), "anchors": list(anchors[:cap]),
                "anchors_truncated": len(anchors) > cap,
                "search_depth": "full", "kind": kind, "mode": mode,
                **reader.source_state(session_id).fields()}

    # Bound the scan (Codex P2): reject an over-long pattern/query outright
    # rather than risk a catastrophic-backtracking regex over the corpus.
    if not q or (scan and len(q) > _FIND_REGEX_MAX_LEN):
        return answer()
    # U2 (#217 S1): the match probe runs BEFORE assembly so a query that matches
    # ZERO rows in this session skips the full assembly walk.
    matched = (_find_matched_fts(reader, session_id, q, kind)
               if mode == "fts" else
               _find_matched_scan(reader, session_id, q, kind, regex, case))
    if not matched:
        return answer()
    asm = _assemble_session_memoized(reader, session_id)
    if asm is None:
        return None
    return answer(_find_anchors_from_matched(asm, matched))


def _find_anchors_from_matched(asm, matched):
    """Map the ``{uuid -> set(labels)}`` match map onto document-ordered
    rendered-turn anchors (shared by the FTS/LIKE path and the regex/case scan,
    so the two can never diverge on ordering / member folding / match_kinds).
    ``matched`` labels are in ``{"prose", "tool", "thinking"}``; the synthetic
    ``prose`` label anchors a turn but never badges."""
    anchors = []
    for it in asm["items"]:
        hit_kinds = set()
        hit = False
        for mu in it["member_uuids"]:
            labels = matched.get(mu)
            if labels:
                hit = True
                hit_kinds |= labels
        if hit:
            anchors.append({
                "uuid": it["anchor"]["uuid"],
                "match_kinds": sorted(k for k in hit_kinds if k != "prose")})
    return anchors


def _find_matched_scan(reader, session_id, q, kind, regex, case):
    """({uuid -> {labels}}) from the texts of a session, for every match that is
    not the index's own. Reads the physical rows, NOT the rendered items, which
    drop the ``search_tool``/``search_thinking`` texts. For ``regex`` and
    ``case`` each scanned value is clipped to ``_FIND_SCAN_TEXT_CAP`` so one huge
    tool result can't pin the regex engine."""
    from _lib_transcript_search import COLUMNS, contains
    if regex:
        rx = re.compile(q, 0 if case else re.IGNORECASE)
        pred = lambda text: rx.search(  # noqa: E731
            text[:_FIND_SCAN_TEXT_CAP]) is not None
    elif case:
        pred = lambda text: q in text[:_FIND_SCAN_TEXT_CAP]  # noqa: E731
    else:
        pred = lambda text: contains(text, q)  # noqa: E731
    et = _KIND_ENTRY_TYPE.get(kind)
    out = {}
    for u, entry_type, *texts in reader.claude_texts(session_id):
        if et is not None and entry_type != et:
            continue
        for col, label in _FIND_KIND_COLUMNS[kind]:
            val = texts[COLUMNS.index(col)]
            if val and pred(val):
                out.setdefault(u, set()).add(label)
    return out


def _find_matched_fts(conn, session_id, q, kind):
    """({uuid -> {labels}}) for one session: a column-scoped MATCH per relevant
    column tags each matched row's uuid with that column's label."""
    fts_q = _fts_query(q, prefix_last=True)
    et = _KIND_ENTRY_TYPE.get(kind)
    et_pred = " AND cm.entry_type = ?" if et is not None else ""
    et_args = (et,) if et is not None else ()
    out = {}
    for col, label in _FIND_KIND_COLUMNS[kind]:
        for (u,) in conn.execute(
                "SELECT cm.uuid FROM fts "
                "CROSS JOIN conversation_messages cm ON cm.id = fts.rowid "
                f"WHERE fts MATCH ? AND cm.session_id = ?{et_pred}",
                (f"{{{col}}}: ({fts_q})", session_id, *et_args)):
            out.setdefault(u, set()).add(label)
    return out


def _manual_snippet(text, q, width=80):
    lo = text.lower().find(q.lower())
    if lo < 0:
        return text[:width]
    start = max(0, lo - width // 2)
    end = min(len(text), lo + len(q) + width // 2)
    s = text[start:end]
    return ("… " if start else "") + s + (" …" if end < len(text) else "")


# ---------------------------------------------------------------------------
# #178: on-demand "load full result/input" kernels. Back the dashboard's
# /api/conversation/<sid>/payload route. The assembled items carry only CAPPED tool
# text (result clipped to _TOOL_RESULT_CAP, input leaves clipped to
# _INPUT_LEAF_CAP); the full body comes from the same original line, which the
# reader hands out only when it has the digest it was indexed with.
# ---------------------------------------------------------------------------
_FULL_PAYLOAD_CEILING = 1_000_000   # serve up to ~1 MB; protects the HTTP server / browser


def _bg_notification_from_block(b):
    """``BackgroundNotification`` for a stored background-notification block,
    else ``None``.

    ONE extraction, shared by the finalize-stage join and the full-payload
    resolver — including the exact header strip: the stored text is
    ``header\\n\\nresult`` and ``result_offset`` is where the result begins, so
    the card always receives the bare ``{"threadId":…,"content":…}`` envelope its
    parser decodes."""
    if not isinstance(b, dict):
        return None
    task = b.get("task_id")
    if not task:
        return None
    off = b.get("result_offset")
    res = (b.get("text") or "")[off:] if isinstance(off, int) else None
    return _bg.BackgroundNotification(
        task, b.get("background_status") or "", b.get("summary") or "",
        res or None)


def _bg_placeholder_claims(blocks):
    """Every background placeholder claim in one canonical stored row."""
    out = []
    if not isinstance(blocks, list):
        return out
    for block in blocks:
        if not isinstance(block, dict) or block.get("kind") != "tool_result":
            continue
        task_id = _bg.parse_placeholder_task_id(block.get("text") or "")
        tool_use_id = block.get("tool_use_id")
        if task_id and tool_use_id is not None:
            out.append((tool_use_id, task_id))
    return out


def _eligible_bg_notification(item_kind, timestamp, block):
    """Assembly/payload shared eligibility for a stored notification row."""
    if item_kind != "meta" or not isinstance(timestamp, str) or not timestamp:
        return None
    return _bg_notification_from_block(block)


# What a line holds when it has one of the two block shapes the background scan
# cares about. Both are literal substrings of what must be present, so they can
# only over-select — a false negative would break the fail-closed guarantee by
# hiding a second claimant of the same task id.
_BG_PROBES = (b"is still running after ", b"task-notification")


def _background_claims(lines):
    """``(placeholders, notifications, {id(notification): line})`` over the lines
    of one session that hold a ``_BG_PROBES`` string.

    Reproduces the assembly's view rather than approximating it: only the first
    row of each uuid counts, exactly as in the assembly, so the full-payload path
    and the rendered card can never disagree about which notification won."""
    placeholders, notifications, line_of = [], [], {}
    for line in lines:
        if not line.is_first:
            continue
        blocks = _blocks_of_line(line.data)
        placeholders.extend(_bg_placeholder_claims(blocks))
        for b in blocks:
            if not isinstance(b, dict) or b.get("kind") == "tool_result":
                continue
            n = _eligible_bg_notification(line.entry_type, line.timestamp_utc, b)
            if n is not None:
                notifications.append(n)
                line_of[id(n)] = line.data
    return placeholders, notifications, line_of


def _blocks_of_line(data):
    """The normalized blocks of one original line, as the reader shows them."""
    from _lib_conversation import parse_message_row
    row = parse_message_row(_json.loads(data), 0)
    return parse_blocks_json(row.blocks_json) if row is not None else []


def find_payload(reader, session_id, tool_use_id, which):
    """``(status, payload)`` for a PUBLIC ``which`` of ``"input"`` or
    ``"result"``: "ok", or None with "not_found" (404) or "gone" (410: known, but
    its original cannot be read now).

    A duplicate physical row of one logical message is possible, so every line
    with the id is looked at, in the reader's order. The id is EXACT-matched on the
    block (``tool_use.id`` for input / ``tool_result.tool_use_id`` for result).

    A backgrounded-MCP result lives in an attachment record, not in the placeholder
    tool_result that holds the id: its completion notification is found by the SAME
    fail-closed rule the assembly applied — called, never re-derived — so a card
    showing the placeholder can't load somebody else's full response. A placeholder
    whose notification is deleted, still running or ambiguous is "gone", never the
    placeholder text."""
    probes = _BG_PROBES if which == "result" else ()
    lines = reader.lines(session_id, _needles(tool_use_id, probes))
    if lines is None:
        return "not_found", None
    if probes:
        placeholders, notifications, line_of = _background_claims(
            [line for line in lines if any(p in line.data for p in probes)])
        if any(tuid == tool_use_id for tuid, _task_id in placeholders):
            n = _bg.select_background_joins(
                placeholders, notifications).get(tool_use_id)
            payload = n and full_payload(
                line_of[id(n)], tool_use_id, "background_result",
                expected_task_id=n.task_id)
            return ("ok", payload) if payload else ("gone", None)
    for line in lines:
        payload = full_payload(line.data, tool_use_id, which)
        if payload is not None:
            return "ok", payload
    return _why_not_found(reader, session_id), None


def _needles(word, probes=()):
    """What an original line holds when it holds this id. An id that JSON may
    spell in several ways selects every line."""
    spelled = _json.dumps(word)[1:-1]
    return (spelled.encode(), *probes) if spelled == word else ()


def _why_not_found(reader, session_id):
    """"gone" when what was asked for may lie in an original that cannot be read
    now, else "not_found"."""
    state = reader.source_state(session_id)
    return "gone" if state.state != "present" or state.incomplete else "not_found"


def full_payload(line, tool_use_id, which, *, expected_task_id=None):
    """The FULL (un-capped) payload for ``tool_use_id`` in one original line:

    - ``which='input'`` -> ``{"which":"input", "tool_use_id", "input", "full_length",
      "truncated"}`` — the matching tool_use block's complete ``input`` dict, so the
      DiffCard can pull old/new strings straight into computeDiff.
    - ``which='result'`` -> ``{"which":"result", "tool_use_id", "text", "full_length",
      "truncated", "is_error", [stderr]}`` — the full ``_stringify(content)`` plus,
      for Bash, the full ``toolUseResult.stderr``.

    ``None`` when the line does not hold it.
    ``full_length``/``truncated`` describe the payload against ``_FULL_PAYLOAD_CEILING``
    — honoring #178's "un-capped" spirit for real payloads while bounding the
    degenerate multi-MB case.

    ``which="background_result"`` reads a background task's completion notification.
    That line carries no ``tool_use_id``, so the task id is the only identity it has:
    ``expected_task_id`` is REQUIRED there (its absence is a wiring mistake and
    raises ``TypeError``), and another task's notification gives ``None``."""
    if which == "background_result" and not expected_task_id:
        raise TypeError(
            "full_payload(which='background_result') requires a non-empty "
            "expected_task_id — the notification line has no tool_use_id to "
            "match on, so the task id is its only identity")
    obj = _json.loads(line)
    if not isinstance(obj, dict):
        return None
    if which == "background_result":
        # A backgrounded-MCP completion is an attachment record: it has NO
        # ``message.content``, which is exactly why the public which='result'
        # path could never serve it. Re-extract <result> from the raw wrapper.
        # ``tool_use_id`` is not present in this line at all — it is echoed back
        # only because the client keyed its request by it, so the TASK ID is the
        # only identity available and it is checked below.
        att = obj.get("attachment")
        if not isinstance(att, dict):
            return None
        n = _bg.parse_task_notification(att.get("prompt"))
        if n is None or not n.result_text:
            return None
        if n.task_id != expected_task_id:
            return None
        raw = n.result_text
        return {"which": "result", "tool_use_id": tool_use_id,
                "text": raw[:_FULL_PAYLOAD_CEILING], "full_length": len(raw),
                "truncated": len(raw) > _FULL_PAYLOAD_CEILING,
                "is_error": False}
    content = (obj.get("message") or {}).get("content")
    if not isinstance(content, list):
        return None
    if which == "input":
        for b in content:
            if (isinstance(b, dict) and b.get("type") == "tool_use"
                    and b.get("id") == tool_use_id):
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                full_length = len(_json.dumps(inp, ensure_ascii=False))
                clipped, truncated = _clip_payload_input(inp, _FULL_PAYLOAD_CEILING)
                return {"which": "input", "tool_use_id": tool_use_id,
                        "input": clipped, "full_length": full_length,
                        "truncated": truncated}
        return None
    for b in content:
        if (isinstance(b, dict) and b.get("type") == "tool_result"
                and b.get("tool_use_id") == tool_use_id):
            raw = _stringify(b.get("content"))
            # The bound is PER-STREAM by design: `text` and the Bash `stderr`
            # below are each clipped to _FULL_PAYLOAD_CEILING independently, so a
            # result carrying both can serialize to ~2× the ceiling. That is
            # intentional — they are distinct streams the DiffCard renders side by
            # side, and each is individually bounded against the HTTP/browser DoS.
            resp = {"which": "result", "tool_use_id": tool_use_id,
                    "text": raw[:_FULL_PAYLOAD_CEILING], "full_length": len(raw),
                    "truncated": len(raw) > _FULL_PAYLOAD_CEILING,
                    "is_error": bool(b.get("is_error"))}
            tur = obj.get("toolUseResult")
            if (isinstance(tur, dict) and isinstance(tur.get("stderr"), str)
                    and tur.get("stderr")):
                resp["stderr"] = tur["stderr"][:_FULL_PAYLOAD_CEILING]   # per-stream bound (see above)
                # #217 S1 / U5 (data-contract honesty): `truncated` describes ONLY
                # the `text` stream, but `stderr` is bounded INDEPENDENTLY against
                # the same ceiling — so the client cannot tell from `truncated`
                # alone whether stderr was clipped. Emit a dedicated per-stream
                # flag whenever stderr is present (mirrors `stderr` itself).
                resp["stderr_truncated"] = len(tur["stderr"]) > _FULL_PAYLOAD_CEILING
            return resp
    return None


# ---------------------------------------------------------------------------
# #177 S4: on-demand media kernel. The route reads the original line (the #178
# mechanism), decodes the base64 of the addressed media ordinal, and serves the
# raw bytes — nothing is ever stored.
# ---------------------------------------------------------------------------
_MEDIA_PAYLOAD_CEILING = 20 * 1024 * 1024  # decoded cap; enforced on ENCODED length
# Response Content-Type is the matched constant — never an echoed transcript string.
_MEDIA_TYPE_ALLOWLIST = {
    "image/png": "image/png", "image/jpeg": "image/jpeg",
    "image/gif": "image/gif", "image/webp": "image/webp",
    "application/pdf": "application/pdf",
}


def find_media(reader, session_id, *, tool_use_id=None, uuid=None, index=0):
    """``(status, media_type, raw_bytes)`` for media ordinal ``index`` of a tool
    result (``tool_use_id``) or of a user message (``uuid``): "ok", or None twice
    with "not_found" / "unsupported" (404), "too_large" (413) or "gone" (410)."""
    lines = reader.lines(
        session_id, _needles(tool_use_id) if tool_use_id is not None else (),
        uuid=uuid)
    for line in lines or ():
        found = media_of_line(line.data, tool_use_id=tool_use_id, index=index)
        if found is not None:
            return found
    return (("not_found" if lines is None
             else _why_not_found(reader, session_id)), None, None)


def media_of_line(line, *, tool_use_id=None, index=0):
    """``("ok", media_type, raw_bytes)`` for media ordinal ``index`` of one original
    line, ``("unsupported"|"too_large"|"gone", None, None)``, or None when the line
    has no such item. The decoded cap is enforced as an ENCODED-length precheck —
    never decode-then-measure (Codex F4); decode is strict (validate=True;
    binascii.Error subclasses ValueError). The media walk IS iter_media_items — the
    same generator the placeholders use, so ordinals cannot drift (spec §4.1
    chokepoint)."""
    obj = _json.loads(line)
    if not isinstance(obj, dict):
        return None
    content = (obj.get("message") or {}).get("content")
    if not isinstance(content, list):
        return None
    if tool_use_id is not None:
        target = None
        for b in content:
            if (isinstance(b, dict) and b.get("type") == "tool_result"
                    and b.get("tool_use_id") == tool_use_id):
                target = b.get("content")
                break
        if target is None:
            return None
    else:
        target = content
    item = None
    for idx, m in iter_media_items(target):
        if idx == index:
            item = m
            break
    if item is None:
        return None
    source = item.get("source")
    if not isinstance(source, dict):
        return ("gone", None, None)
    media_type = _MEDIA_TYPE_ALLOWLIST.get(source.get("media_type"))
    if media_type is None:
        return ("unsupported", None, None)
    data = source.get("data")
    if not isinstance(data, str):
        return ("gone", None, None)
    if len(data) > _MEDIA_PAYLOAD_CEILING * 4 // 3:
        return ("too_large", None, None)
    try:
        raw = _base64.b64decode(data, validate=True)
    except ValueError:
        return ("gone", None, None)
    return ("ok", media_type, raw)
