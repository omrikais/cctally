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
import contextlib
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
# read_full_payload share one bound-guaranteeing implementation. Imported here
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
# locate_tool_payload's background_result mode both call select_background_joins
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


def _reingest_pending(conn) -> bool:
    """True iff migration 005's ``conversation_reingest_pending`` flag is still
    set — i.e. existing history has NOT yet been re-ingested under the meta-aware
    parser. While pending, a stale ``human`` row may actually be an injected
    skill body, so the read-time skill fallback (rendering + title-skip) is
    active. Once sync consumes the flag (skill bodies become true ``meta`` rows),
    the fallback turns OFF — so a genuine human prompt that merely *starts with*
    the skill preamble is never misclassified as a collapsed skill pill (Codex
    code-review P1). Missing table / degraded DB -> treated as not pending."""
    try:
        return conn.execute(
            "SELECT 1 FROM cache_meta WHERE key='conversation_reingest_pending'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _meta_classify(item, allow_human_fallback):
    """Classify an injected item by its BODY, returning ``(meta_kind, skill_name,
    body)`` or ``None`` to leave it a genuine human turn.

    - skill: first non-blank line is the skill preamble. Fires for a true 'meta'
      row ALWAYS; for a 'human' row ONLY when ``allow_human_fallback`` is set (the
      pre-reingest window — see _reingest_pending). After the reingest a 'human'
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
    row (#193). The indexed lookup that was ``_session_titles_map``'s first step,
    extracted so the fill (first-prompt only) and the rail's live overlay share
    ONE source (#302 Q2-B, so stored-vs-live can never drift).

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


def _session_first_prompt_titles_map(conn, session_ids):
    """{sid: title} from the first non-marker, non-blank MAIN-session human line
    per session — the expensive windowed ``conversation_messages`` scan #302
    materializes onto the rollup. Windowed to the earliest 12 human rows/session
    (rides idx_conv_session_ts); Python skips system markers / command plumbing /
    compaction / notification / bash-echo / (while reingest is pending) skill
    preamble, then strips the remote-control stamp. A session whose first 12
    human rows are all markers/blank is simply absent (caller falls back).

    Keeps its OWN first-wins guard (``if sid in titles: continue``, re-localized
    to this helper's result dict): once a sid resolves a first-prompt title, later
    rows in its 12-row window do not overwrite it (Codex P1-3).

    #901 Amendment 19 T1 (spec I1): one index-served ``LIMIT 12`` lookup per
    session, walking ``idx_conv_session_ts`` in ``(timestamp_utc, id)`` order —
    a true top-12 with no sorter. The ``ROW_NUMBER()`` window it replaces
    ranked the session's WHOLE human partition through a temp b-tree before
    keeping twelve, and one session's history is not a bound. Same rows in the
    same order: sessions in ascending id order (the window's
    ``ORDER BY session_id``), each one's earliest twelve candidates by
    ``(timestamp_utc, id)`` with NULL timestamps first. Honors
    ``_reingest_pending(conn)``'s skip_skill_titles gate: while 005's reingest
    is pending a stale ``human`` row may actually be an injected skill body, so
    skip those as title candidates (gated on the flag so a genuine
    post-reingest human prompt starting with the preamble stays a normal title
    — Codex code-review P2)."""
    if not session_ids:
        return {}
    titles = {}
    skip_skill_titles = _reingest_pending(conn)
    rows = []
    for sid in sorted({s for s in session_ids if s is not None}, key=str):
        rows.extend(conn.execute(
            "SELECT session_id, text FROM conversation_messages "
            "WHERE session_id = ? AND entry_type='human' "
            "  AND is_sidechain=0 AND COALESCE(text,'') <> '' "
            "ORDER BY timestamp_utc, id LIMIT 12",
            (sid,),
        ).fetchall())
    for sid, text in rows:
        if sid in titles:
            continue                 # first-wins: already resolved a title
        if _is_system_marker(text) or _looks_like_command_plumbing(text):
            continue
        if (_is_compaction_body(text) or _is_notification_body(text)
                or _is_bash_echo_body(text)):     # #191: never a title
            continue
        if skip_skill_titles and _first_nonblank_line(text).startswith(_SKILL_PREAMBLE):
            continue
        t = _title_from_text(_strip_remote_control_prefix(text))   # #191: strip the stamp
        if t:
            titles[sid] = t
    return titles


def _session_rollup_titles_map(conn, session_ids):
    """{sid: title} from the STORED ``conversation_sessions.title`` rollup — the
    first-prompt title #302 materializes so the hot read paths never re-run
    ``_session_first_prompt_titles_map``'s windowed ``conversation_messages``
    scan. One PK lookup per id.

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
    else the stored rollup title. Same precedence as ``_session_titles_map``,
    and identical values whenever the rollup is current (#302: the stored title
    IS the first-prompt title), but it NEVER falls back to the windowed
    ``conversation_messages`` scan.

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


def _session_titles_map(conn, session_ids):
    """{sid: title} — the TRUTHY AI title wins, else the first-prompt title.
    Contract UNCHANGED (the live/degraded rail branch still calls this as-is); now
    single-sources the two seams (``_session_ai_titles_map`` +
    ``_session_first_prompt_titles_map``) so the fill (first-prompt only) and the
    rail overlay (AI live) cannot drift (#302). #193: the AI title wins when
    present; the first-prompt scan fills only sessions WITHOUT one."""
    if not session_ids:
        return {}
    titles = dict(_session_ai_titles_map(conn, session_ids))
    for sid, t in _session_first_prompt_titles_map(conn, session_ids).items():
        titles.setdefault(sid, t)   # AI title (truthy) wins; else first-prompt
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


def _cache_failure_rows(conn, session_id):
    """The narrow physical read the cache-churn stream is built from.

    Enough to dedup, group turns, derive the subagent_key, detect compaction
    and join the token row. No ``blocks_json`` body parse beyond the all-text
    compaction guard. Returns None for an unknown session.
    """
    exists = conn.execute(
        "SELECT 1 FROM conversation_messages WHERE session_id=? LIMIT 1",
        (session_id,)).fetchone()
    if exists is None:
        return None
    return conn.execute(
        "SELECT id, uuid, entry_type, text, blocks_json, model, "
        "       msg_id, req_id, source_path "
        "FROM conversation_messages WHERE session_id=? "
        "ORDER BY timestamp_utc, id", (session_id,)).fetchall()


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


def _lightweight_rebuild_events(conn, session_id):
    """The document-ordered ``_CFEvent`` stream for one session (U1, #217 S1).

    Since #620 S3 this is a thin wrapper over the pure
    ``fold_claude_cache_failure_events``; it performs the two reads and
    delegates. Its signature, return shape and every caller are unchanged.
    """
    rows = _cache_failure_rows(conn, session_id)
    if rows is None:
        return []
    return fold_claude_cache_failure_events(
        rows, _turn_usage_map(conn, _cache_failure_turn_keys(rows)))


def fold_claude_cache_failure_events(rows, usage_map, *, with_sources=False):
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
            if is_compaction_row(text, blocks):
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


def session_cache_rebuild_count(conn, session_id) -> int:
    """Per-session count of cache-rebuild (cache-failure) turns.

    Single source of truth: builds a document-ordered cache-failure event stream
    via the LIGHTWEIGHT builder (``_lightweight_rebuild_events`` — no full
    ``_assemble_session``, so this stays cheap on the flock-held rollup path; U1,
    #217 S1) and runs it through the SAME ``_cache_failure_count_over_events``
    predicate the reader's full assembly stamps with. The light builder
    reproduces the canonical normalization (UUID dedup, turn grouping, first-prose
    model promotion, seed subagent_key, cost-once token attribution, compaction
    reset), so the count is byte-identical to the full-assembly count (guarded by
    ``test_session_cache_rebuild_count_lightweight_matches_full_assembly``).

    /outline omits stats.cache_failures when the count is 0, so "no flagged
    items" -> 0 (byte-identical to outline). Stored on the conversation_sessions
    rollup by _recompute_conversation_sessions; filtered by
    list_conversations(rebuild_min=...).
    """
    return _cache_failure_count_over_events(
        _lightweight_rebuild_events(conn, session_id))


def _turn_cost_rows_for_keys(conn, keys):
    """{(msg_id, req_id): (cost_usd, mutation_seq)} for the given turn keys,
    joined ONCE to the deduped session_entries row per (msg_id, req_id) (#217 S1
    / U7b — the SINGLE cost-attribution chokepoint ``_turn_cost_map``,
    ``_turn_costs_for_keys`` and ``_session_cost_and_accounting_map`` share, so
    the cost-once-per-turn rule is never reimplemented).

    NULL-filters the keys, chunks the OR-of-pairs to stay well under SQLite's
    variable limit, and computes each cost via the shared pricing helper
    (honoring a vendor ``cost_usd_raw`` override). Keys absent from
    session_entries (e.g. ``<synthetic>`` walker-skipped rows) are simply not
    present in the result -> cost 0 by omission. ``mutation_seq`` (#1068 D2) is
    the row's accounting sequence stamp, None when the row carries none or the
    store predates the column."""
    rows = {}
    norm = [(m, r) for (m, r) in keys if m is not None and r is not None]
    if not norm:
        return rows
    base = ("SELECT msg_id, req_id, model, input_tokens, output_tokens, "
            "cache_create_tokens, cache_read_tokens, cost_usd_raw, "
            "cache_create_1h_tokens, speed, timestamp_utc")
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
        for m, r, model, inp, out, cc, cr, raw, cc1h, speed, at, seq in cur:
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


def _uuid_id_order(row):
    """Sort key for one physical message row ``(uuid, id, ...)``: NULL uuids
    first, then uuid, then id — the encounter order of
    ``idx_conv_session_uuid (session_id, uuid)`` (``id`` is the rowid)."""
    return (row[0] is not None, row[0] if row[0] is not None else "", row[1])


def _session_cost_and_accounting_map(conn, session_ids):
    """{session_id: (total_cost_usd, entries, max_seq)} for the given sessions.

    Cost: each session's distinct (msg_id, req_id) turn keys are attributed via
    the shared ``_turn_cost_rows_for_keys`` helper (cost-once per deduped
    session_entries row), summing into the owning session. A key shared by two
    sessions counts once in each.

    #1068 D5: the summation order is PINNED. Each session's physical rows are
    sorted by ``(uuid, id)``, NULL uuids first, before each turn key keeps its
    first occurrence, so the float sum is the one the ``idx_conv_session_uuid``
    traversal produced whatever plan the statement gets (a scoped view may read
    through another index). The sort runs in Python over the streamed rows, so
    no SQL sorter (and no temp b-tree, #901 Amendment 19 T1) is involved.

    ``entries`` is how many of the session's distinct turn keys have a
    session_entries row (a NULL ``mutation_seq`` still counts) and ``max_seq``
    the largest non-NULL ``mutation_seq`` among them, None when there is none:
    the accounting half of the rollup's input fingerprint (D2)."""
    out = {sid: (0.0, 0, None) for sid in session_ids}
    if not session_ids:
        return out
    placeholders = ",".join("?" for _ in session_ids)
    physical: dict = {}
    for sid, m, r, uuid, rid in conn.execute(
        "SELECT session_id, msg_id, req_id, uuid, id "
        "FROM conversation_messages "
        "WHERE session_id IN (%s) AND msg_id IS NOT NULL AND req_id IS NOT NULL"
        % placeholders,
        list(session_ids),
    ):
        physical.setdefault(sid, []).append((uuid, rid, m, r))
    if not physical:
        return out
    ordered_keys = {}
    all_keys: dict = {}
    for sid, rows in physical.items():
        rows.sort(key=_uuid_id_order)
        keys = list(dict.fromkeys((m, r) for _u, _i, m, r in rows))
        ordered_keys[sid] = keys
        all_keys.update(dict.fromkeys(keys))
    key_rows = _turn_cost_rows_for_keys(conn, list(all_keys))
    for sid, keys in ordered_keys.items():
        cost, entries, max_seq = out.get(sid, (0.0, 0, None))
        for key in keys:
            row = key_rows.get(key)
            if row is None:
                cost = cost + 0.0
                continue
            cost = cost + row[0]
            entries += 1
            seq = row[1]
            if seq is not None and (max_seq is None or seq > max_seq):
                max_seq = seq
        out[sid] = (cost, entries, max_seq)
    return out


def _session_cost_map(conn, session_ids):
    """{session_id: total_cost_usd} for the given sessions — the cost
    projection of ``_session_cost_and_accounting_map`` (D5's pinned order)."""
    return {sid: row[0] for sid, row in
            _session_cost_and_accounting_map(conn, session_ids).items()}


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


def _session_models_map(conn, session_ids):
    """{session_id: models ordered MAIN-session-first (subagent/sidechain-only
    models last), alphabetical within each group — see _models_main_first}.

    #901 Amendment 19 T1 (spec I1): the de-duplication runs in Python over the
    streamed rows (one entry per distinct tuple), where a ``SELECT DISTINCT``
    built a temp b-tree over every touched session's whole history.
    ``_models_main_first`` reads its input as sets, so the result is the same."""
    out = {sid: [] for sid in session_ids}
    if not session_ids:
        return out
    placeholders = ",".join("?" for _ in session_ids)
    sql = (
        "SELECT session_id, model, source_path, is_sidechain "
        "FROM conversation_messages "
        "WHERE session_id IN (%s) AND model IS NOT NULL AND model != ''"
        % placeholders
    )
    per_session = {}
    for sid, model, source_path, is_sidechain in dict.fromkeys(
            conn.execute(sql, list(session_ids))):
        per_session.setdefault(sid, []).append(
            (model, source_path, is_sidechain))
    for sid, rows in per_session.items():
        out[sid] = _models_main_first(rows)
    return out


def _session_latest_meta_map(conn, session_ids):
    """{session_id: (cwd, git_branch)} using the most-recent NON-NULL value per
    column — the SAME posture as get_conversation's _latest, so the rail and the
    reader agree on a session whose cwd/branch changed over its lifetime (a plain
    MAX() picks the lexical max, not the latest). The latest non-null cwd and the
    latest non-null git_branch may land on DIFFERENT rows (the newest row can
    carry one but not the other), so each is resolved independently.

    #901 Q11 (spec §5.3a, 901-PA-001 b): two ``LIMIT 1`` lookups per session,
    one per column, each ``WHERE <col> IS NOT NULL ORDER BY timestamp_utc DESC,
    id DESC`` and served by its partial index on ``(session_id, timestamp_utc,
    id)`` (conversations migration 011): one seek, however long the session.
    The #217 S1 window query this replaces (two ``FIRST_VALUE`` windows over
    each touched session) sorted the session's whole history through temp
    b-trees on every conversation-sync pass, and one session is not a bound.
    The semantics are unchanged: an empty string is a value, NULL timestamps
    order below every real one, ties fall to the larger ``id``, an all-NULL
    column or a missing session gives ``None``. Guarded by
    ``test_session_latest_meta_map_parity_*`` and
    ``tests/test_901_session_latest_meta.py`` (a Python reference and the
    frozen window query, over sparse metadata in long histories)."""
    meta = {sid: (None, None) for sid in session_ids}
    for sid in meta:
        cwd = conn.execute(
            "SELECT cwd FROM conversation_messages "
            "WHERE session_id = ? AND cwd IS NOT NULL "
            "ORDER BY timestamp_utc DESC, id DESC LIMIT 1", (sid,)).fetchone()
        branch = conn.execute(
            "SELECT git_branch FROM conversation_messages "
            "WHERE session_id = ? AND git_branch IS NOT NULL "
            "ORDER BY timestamp_utc DESC, id DESC LIMIT 1", (sid,)).fetchone()
        meta[sid] = (cwd[0] if cwd is not None else None,
                     branch[0] if branch is not None else None)
    return meta


def _session_latest_cwd_map(conn, session_ids):
    """{session_id: cwd}: the ``cwd`` half of `_session_latest_meta_map`, for a
    caller that never reads the branch (the qualified Claude browse, #862
    I8g). The same seek on the same partial index, so the same value."""
    out = {}
    for sid in dict.fromkeys(session_ids):
        cwd = conn.execute(
            "SELECT cwd FROM conversation_messages "
            "WHERE session_id = ? AND cwd IS NOT NULL "
            "ORDER BY timestamp_utc DESC, id DESC LIMIT 1", (sid,)).fetchone()
        out[sid] = cwd[0] if cwd is not None else None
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


# Rail sort keys, in the rollup table's STRUCTURAL columns (Task A). ``recent``
# rides idx_conv_sessions_recent(last_activity_utc DESC, session_id DESC) and
# early-terminates at LIMIT with no temp B-tree; ``oldest`` scan-sorts the few
# thousand rollup rows (microseconds). The live fallback re-expresses the SAME
# orderings over conversation_messages aggregates via _SORTS_LIVE below.
# When adding a sort key, add it to BOTH _SORTS and _SORTS_LIVE and exercise it
# in test_conversation_rail_rollup_reconcile.py (its _dump asserts the test's
# sort list covers exactly _SORTS.keys(), so a one-sided add fails loud).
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

# The matching ORDER BY for the live GROUP BY fallback: the rollup's
# last_activity_utc IS MAX(timestamp_utc) and started_utc IS MIN(timestamp_utc),
# so the two branches paginate in byte-identical order (the load-bearing
# invariant). Keep this table in lockstep with _SORTS.
#
# ``messages`` has FULL live parity (COUNT(*) DESC over the raw messages == the
# rollup's stored msg_count). ``cost`` and ``project`` have NO raw-message
# column, so they are INTENTIONALLY ABSENT here — list_conversations resolves
# them to the ``recent`` live ordering and flags page.sort_degraded (a brief,
# self-correcting non-authoritative window). #217 S4 / I-2.1.
_SORTS_LIVE = {
    "recent": "MAX(timestamp_utc) DESC, session_id DESC",
    "oldest": "MIN(timestamp_utc) ASC, session_id ASC",
    "messages": "COUNT(*) DESC, session_id DESC",
}
# The rollup-only sorts — expressible on the rollup branch but NOT in the live
# GROUP BY fallback. A request for one of these under the live branch falls back
# to the recent ordering AND sets page.sort_degraded (keyed to the REQUESTED
# sort, never the effective order — an unknown sort also falls back to recent
# but must stay byte-stable, so it is excluded here).
_DEGRADABLE_SORTS = frozenset(("cost", "project"))


def _rollup_authoritative(conn) -> bool:
    """True when the conversation_sessions rollup is authoritative — i.e. the
    durable ``conversation_sessions_backfill_pending`` flag is NOT set, so the
    rollup has been fully recomputed and the fast read is safe.

    FAILS CLOSED on a read it could not perform (#769 S3, the read side of
    #728). It used to `except sqlite3.OperationalError: return True`, so a
    locked or otherwise unreadable store reported the rollup as authoritative
    and the rail served a rollup nothing had verified. That is the same failure
    class the writer sites had, in the more dangerous direction: a refused
    write costs a stale rollup, while a wrongly-authoritative read costs a
    wrong answer. A read that did not happen now reports "not authoritative",
    which costs live aggregation.

    The one carve-out is structural and matches
    `_cctally_cache._read_pricing_fingerprint_observation` exactly: a store
    whose ``sqlite_master`` probe positively shows no ``cache_meta`` table
    determinately holds no pending flag, so it stays authoritative. That keeps
    every bare / in-memory / schema-not-applied connection on the fast path,
    which is the case the old blanket True was actually protecting. The probe
    itself fails closed: a lock that defeats the flag SELECT defeats the probe
    too, so an unanswerable probe is a failed read, not an absent table."""
    try:
        pending = conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='conversation_sessions_backfill_pending'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return not _cache_meta_table_present(conn)
    return not pending


def _cache_meta_table_present(conn) -> bool:
    """Whether ``cache_meta`` exists, answering False only on a probe that
    succeeded and found nothing. An unanswerable probe reports True, so its
    caller treats the store as one it failed to read rather than one that has
    nowhere to record state."""
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='cache_meta'"
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return True


# --- Browse-list filter predicates (spec §2) ------------------------------
# The rail filters on four axes (date / project / cost / cache-rebuilds). All
# four are STORED columns on the conversation_sessions rollup, so the rollup
# fast path expresses every axis as a parameterized WHERE pushed BEFORE
# LIMIT/OFFSET (pagination stays correct over the filtered set). The live
# GROUP BY fallback has no cost/project/rebuild columns, so it expresses ONLY
# the date axis (via HAVING over MAX(timestamp_utc)) — the rollup-only axes
# degrade in that brief, self-correcting non-authoritative window (spec §1
# dual-branch parity). The date predicate compares against the stored
# last_activity_utc string, so the caller MUST pass UTC-ISO bounds in the same
# format (...Z) — see bin/_lib_dashboard_dates.parse_filter_date_range.
_FILTER_KEYS = ("date_from", "date_to", "projects",
                "cost_min", "cost_max", "rebuild_min", "models")
# The rollup-only axes — the ones the live fallback cannot express. Used to set
# the page's filter_degraded flag when one is requested under the live branch.
# NOTE (#278 Theme C): "models" is deliberately NOT here. The model axis is a
# session_id IN (…) restriction (unscoped: live conversation_messages.model;
# account-scoped: the scope's TEMP rollup snapshot, #1073) that applies on
# BOTH branches, so a model-only filter under a pending rollup still applies and
# must NEVER set filter_degraded.
_ROLLUP_ONLY_FILTER_KEYS = ("projects", "cost_min", "cost_max", "rebuild_min")


def _empty_filters() -> dict:
    """A no-op filter dict (every axis None) — the unfiltered default and the
    shape the row-source helpers expect."""
    return {k: None for k in _FILTER_KEYS}


# #1073: the per-session model pairs of an account-scoped connection. The
# scoper (``scope_conversations_db_to_account``) shadows conversation_messages
# with a TEMP view, and SQLite cannot apply ``INDEXED BY`` to a view, so the
# unscoped clause below raises ``no such index`` there. The scope's TEMP
# conversation_sessions rollup already holds, per in-scope session, the
# distinct non-empty models of its in-scope messages (or NULL), built from the
# setup snapshot; the scoped model filter and the scoped model facets both read
# it, so they agree on one connection and cost a scan of the account's
# sessions, not its messages.
_SCOPED_SESSION_MODELS = (
    "FROM temp.conversation_sessions AS s, json_each(s.models_json) AS j "
    "WHERE s.models_json IS NOT NULL"
)


def _model_clause(conn, families):
    """Resolve a model-family filter to a ``session_id`` predicate fragment
    (#278 Theme C). Returns ``(clause_sql, params)``:

      * ``families`` falsy (axis ABSENT)         -> ``("", [])``  (no restriction —
        the byte-stable unfiltered path).
      * ``families`` present, resolves to ids    -> a ``session_id IN (subquery)``
        predicate over ``conversation_messages.model``.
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
    normal selectable family.

    The fragment ANDs into any WHERE that has a ``session_id`` column, so the
    IDENTICAL string composes into both the ``conversation_sessions`` rollup and
    the ``conversation_messages`` live branch verbatim (spec §1).

    #1073: on an account-scoped connection both steps read the scope's TEMP
    rollup (``_SCOPED_SESSION_MODELS``) instead, so membership is "sessions
    with an in-scope message of a chosen family" from the setup snapshot —
    the same set the scoped facets count. The unscoped SQL below is unchanged."""
    if not families:
        return "", []
    wanted = set(families)
    if _anon_scope_account(conn) is not None:
        ids = sorted(
            m for (m,) in conn.execute(
                "SELECT DISTINCT j.value " + _SCOPED_SESSION_MODELS)
            if _chip_for_model(m) in wanted
        )
        if not ids:
            return "session_id IN (SELECT session_id FROM conversation_messages WHERE 0)", []
        return (
            "session_id IN (SELECT s.session_id " + _SCOPED_SESSION_MODELS
            + " AND j.value IN (%s))" % ",".join("?" for _ in ids),
            ids,
        )
    ids = [
        m for (m,) in conn.execute(
            "SELECT DISTINCT model FROM conversation_messages "
            "WHERE model IS NOT NULL AND model != ''"
        )
        if _chip_for_model(m) in wanted
    ]
    if not ids:
        # Present-but-empty: match nothing (NOT ("", []) which would be unfiltered).
        return "session_id IN (SELECT session_id FROM conversation_messages WHERE 0)", []
    ph = ",".join("?" for _ in ids)
    # #301: pin the partial covering index idx_conversation_messages_model_session so
    # this ?models= filter is an index-only model seek, never a heap-walk. The explicit
    # `model IS NOT NULL AND model != ''` makes the partial index eligible (SQLite won't
    # infer it from `model IN (...)`) — a no-op since ids are all non-null/non-empty.
    # DISTINCT dropped: this is the RHS of `session_id IN (...)`, where duplicates don't
    # affect membership, so dropping it is output-identical and removes a temp b-tree.
    # INDEXED BY makes the covering plan deterministic even if the DB has been ANALYZEd.
    return (
        "session_id IN (SELECT session_id FROM conversation_messages "
        "INDEXED BY idx_conversation_messages_model_session "
        "WHERE session_id IS NOT NULL AND model IS NOT NULL AND model != '' "
        "AND model IN (%s))" % ph,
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


def _live_having(filters):
    """(sql_fragment, params) for the LIVE fallback — only the DATE axis is
    expressible (no cost/project/rebuild columns exist on the raw messages).
    The rollup's last_activity_utc IS MAX(timestamp_utc), so the date predicate
    is the same HALF-OPEN bound applied via HAVING over the aggregate: inclusive
    ``>=`` lower, EXCLUSIVE strict-``<`` upper — kept byte-for-byte in lockstep
    with ``_rollup_where``'s date axis so both branches agree at the day edge
    over mixed-precision timestamps (review Finding 1)."""
    having, params = [], []
    if filters["date_from"] is not None:
        having.append("MAX(timestamp_utc) >= ?"); params.append(filters["date_from"])
    if filters["date_to"] is not None:
        having.append("MAX(timestamp_utc) < ?"); params.append(filters["date_to"])
    return (" HAVING " + " AND ".join(having)) if having else "", params


def _resolve_search_session_filter(conn, filters):
    """Resolve the filtered-search session-scope restriction (#217 S2 /
    Filtered-search). Returns ``(subquery_sql, params, degraded)`` where
    ``subquery_sql`` is a complete ``"SELECT session_id FROM ... "`` the caller
    wraps as ``" AND <col> IN (<subquery_sql>)"``, or ``""`` (no restriction) when
    no axis is set.

    Mirrors the browse dual-branch parity (``list_conversations``):

      * Rollup AUTHORITATIVE (``conversation_sessions_backfill_pending`` clear):
        every axis is a stored column on the rollup, so restrict to
        ``SELECT session_id FROM conversation_sessions <_rollup_where(filters)>``
        (the SAME ``_rollup_where`` the browse rail uses, verbatim). ``degraded``
        is False.
      * Rollup PENDING (live fallback) AND a rollup-only axis
        (project/cost/rebuild) is requested (P1-5): drop the rollup-only axes,
        set ``degraded`` True, and express ONLY the date axis via a LIVE session
        prefilter over ``conversation_messages`` keyed on
        ``MAX(timestamp_utc)`` — the SAME session-activity semantics as
        ``_live_having``/``_list_session_rows_live``. We restrict by session
        ACTIVITY, never by a matched row's own timestamp (a session whose match is
        old but whose activity is in-window must stay).
      * Rollup pending but ONLY date axis requested: the rollup is not needed
        (date is expressible live), so use the live prefilter and ``degraded``
        stays False (no rollup-only axis was dropped — byte-stable with browse).
    """
    any_axis = any(filters[k] is not None for k in _FILTER_KEYS)
    if not any_axis:
        return "", [], False
    # #278 Theme C: resolve the model-family clause once and AND it onto whatever
    # session-scope restriction this returns — including the model-only case
    # (where the model clause BECOMES the restriction). It applies on BOTH
    # branches and never degrades (model is not a rollup-only axis).
    model_clause = _model_clause(conn, filters["models"])
    mc_sql, mc_params = model_clause
    if _rollup_authoritative(conn):
        where, params = _rollup_where(filters, model_clause)   # model folded in
        return "SELECT session_id FROM conversation_sessions" + where, params, False
    # Live fallback: only the date axis + the (live-expressible) model axis apply
    # over raw messages; the rollup-only axes drop and degrade.
    degraded = any(filters[k] is not None for k in _ROLLUP_ONLY_FILTER_KEYS)
    having, hparams = _live_having(filters)
    where_extra = (" AND " + mc_sql) if mc_sql else ""
    sub = (
        "SELECT session_id FROM conversation_messages "
        "WHERE session_id IS NOT NULL" + where_extra +
        " GROUP BY session_id" + having)
    return sub, [*mc_params, *hparams], degraded


def _list_session_rows_rollup(conn, order, limit, offset, filters=None,
                              model_clause=("", [])):
    """FAST path: read the pre-aggregated rail rows straight from the
    conversation_sessions rollup (spec §3). No GROUP BY, no temp B-tree for the
    ``recent`` sort. Returns (session_id, msg_count, started, last_activity,
    cost_usd, project_label, git_branch, models_json, title) tuples — the 4
    structural columns PLUS the #302 materialized enrichment the rail displays,
    riding along on rows already fetched (same WHERE/ORDER BY/LIMIT/OFFSET). The
    live aggregate yields only the 4 structural columns, so list_conversations
    unpacks per branch. The optional ``filters`` dict pushes the four-axis browse
    predicate (date/project/cost/rebuild — all stored columns) into the WHERE
    BEFORE LIMIT/OFFSET, so ``has_more``/``next_offset`` stay correct over the
    filtered set. ``model_clause`` (#278 Theme C) is the precomputed model
    predicate folded into the same WHERE."""
    where, params = _rollup_where(filters or _empty_filters(), model_clause)
    return conn.execute(
        "SELECT session_id, msg_count, "
        "       started_utc AS started, last_activity_utc AS last_activity, "
        "       cost_usd, project_label, git_branch, models_json, title "
        "FROM conversation_sessions"
        + where +
        " ORDER BY " + order + " LIMIT ? OFFSET ?",
        (*params, limit + 1, offset),
    ).fetchall()


def _list_session_rows_live(conn, order, limit, offset, filters=None,
                            model_clause=("", [])):
    """RETAINED fallback (Codex gate BLOCKER 2): the original live GROUP BY over
    conversation_messages, used while the rollup is not authoritative (the flag
    is set — e.g. an existing install before its first sync, or permanently
    under ``--no-sync``). Byte-identical output to the rollup branch by
    construction; ``order`` here is the _SORTS_LIVE aggregate expression. The
    optional ``filters`` dict applies ONLY the date axis (via HAVING over
    MAX(timestamp_utc)); the rollup-only axes (project/cost/rebuild) cannot be
    expressed here and are dropped — the caller flags filter_degraded.

    ``model_clause`` (#278 Theme C) IS expressible here (the model lives on
    ``conversation_messages``), so it folds into the WHERE (before GROUP BY) and
    the axis never degrades. The existing ``session_id IS NOT NULL`` guard ANDs
    cleanly with the model predicate; ``mc_params`` precede ``hparams`` because
    the model clause precedes the HAVING in the SQL text."""
    having, hparams = _live_having(filters or _empty_filters())
    mc_sql, mc_params = model_clause
    where_extra = (" AND " + mc_sql) if mc_sql else ""
    return conn.execute(
        "SELECT session_id, COUNT(*) AS msg_count, "
        "       MIN(timestamp_utc) AS started, MAX(timestamp_utc) AS last_activity "
        "FROM conversation_messages "
        "WHERE session_id IS NOT NULL" + where_extra + " "
        "GROUP BY session_id"
        + having +
        " ORDER BY " + order + " LIMIT ? OFFSET ?",
        (*mc_params, *hparams, limit + 1, offset),
    ).fetchall()


_MODEL_FAMILY_ORDER = ("opus", "sonnet", "haiku", "fable")  # display order; 'other' excluded


def list_conversation_facets(conn) -> dict:
    """Distinct projects (+ conversation counts) AND per-model-family session
    counts for the browse filter multi-selects (spec §2 + #278 Theme C).

    ``projects`` reads the ``conversation_sessions`` rollup; a cheap GROUP BY over
    the stored ``project_label`` column. Empty/NULL project labels are dropped (a
    no-cwd session stores '' and a not-yet-filled row stores NULL — neither is a
    real selectable project). Sorted ascending by label so the popover renders a
    stable list.

    ``models``, by contrast, does NOT touch the rollup — it scans
    ``conversation_messages`` directly. It folds distinct ``(session_id, model)``
    pairs (where ``session_id IS NOT NULL AND model IS NOT NULL AND model != ''`` —
    matching the browse/live row sources, so a null-session row can't inflate a
    count above the filterable sessions) to distinct ``(session_id, family)`` via
    ``_chip_for_model``, then counts sessions per family. Since #301 that DISTINCT
    is an index-only walk of the partial covering index
    ``idx_conversation_messages_model_session`` on
    ``conversation_messages(model, session_id)`` (a full index->heap walk of the
    whole table — ~22s cold on a large cache — before the index existed). Fold-then-count, NOT
    sum-of-per-model-distinct: a session that used two Opus point-releases counts
    ONCE under opus, and an Opus+Haiku session counts under BOTH. Families are
    emitted present-only, excluding ``other``, in a fixed display order so the
    popover list is stable — so a family's facet count equals the rows selecting
    its chip yields (self-consistent with the §1 filter semantics).

    #1073: on an account-scoped connection ``models`` folds the scope's TEMP
    rollup pairs (``_SCOPED_SESSION_MODELS``) through the same classifier
    instead, matching the scoped ``_model_clause``; that TEMP table is built
    whatever ``main``'s backfill flag says.

    Returns ``{"projects": [{"project_label", "count"}, ...],
                "models": [{"family", "count"}, ...]}``."""
    # #717. `projects` is read from the rollup, so while the rollup is being
    # rebuilt this list is empty for a reason no client can infer from an
    # empty array — and "no projects" and "the projects are not indexed yet"
    # are different facts that call for different words in the popover.
    #
    # The authority is `_rollup_authoritative` — the absence of
    # `conversation_sessions_backfill_pending` — and explicitly NOT the
    # pricing refusal latch: a rebuild pre-clear refusal coexists with an
    # intact authoritative rollup and arms no backfill flag, so keying on it
    # would degrade a rail that is perfectly correct.
    degraded = not _rollup_authoritative(conn)
    if degraded:
        projects: list = []
    else:
        rows = conn.execute(
            "SELECT project_label, COUNT(*) FROM conversation_sessions "
            "WHERE project_label IS NOT NULL AND project_label != '' "
            "GROUP BY project_label ORDER BY project_label"
        ).fetchall()
        projects = [{"project_label": p, "count": n} for p, n in rows]

    fam_sessions: dict = {}
    if _anon_scope_account(conn) is not None:
        # #1073 D3: on an account-scoped connection the model facets read the
        # same TEMP rollup pairs as the scoped ``_model_clause``, so a facet
        # count and the rows its chip yields come from one setup snapshot.
        pairs_sql = "SELECT s.session_id, j.value " + _SCOPED_SESSION_MODELS
    else:
        pairs_sql = (
            "SELECT DISTINCT session_id, model FROM conversation_messages "
            "WHERE session_id IS NOT NULL AND model IS NOT NULL AND model != ''"
        )
    for sid, model in conn.execute(pairs_sql):
        fam = _chip_for_model(model)
        if fam == "other":
            continue
        fam_sessions.setdefault(fam, set()).add(sid)
    models = [
        {"family": fam, "count": len(fam_sessions[fam])}
        for fam in _MODEL_FAMILY_ORDER
        if fam in fam_sessions
    ]
    # `models` keeps its counts in both states: unscoped it folds
    # `conversation_messages` directly and never touches the persistent rollup,
    # and account-scoped it folds the scope's TEMP rollup, which the scoper
    # builds whatever the backfill flag says (#1073), so a pending backfill
    # does not make it wrong. The flag is OMITTED on the
    # authoritative path, so the ordinary envelope is byte-identical to what
    # every existing consumer already parses.
    facets = {"projects": projects, "models": models}
    if degraded:
        facets["filter_degraded"] = True
    return facets


def _selected_conversation_summary(conn, session_id):
    """One exact browse-row projection, independent of the current page.

    Mirrors ``list_conversations``' authoritative/live shaping so #501 can pin
    the selected conversation without paging an unbounded corpus.
    """
    if _rollup_authoritative(conn):
        row = conn.execute(
            "SELECT session_id, msg_count, started_utc, last_activity_utc, "
            "cost_usd, project_label, git_branch, models_json, title "
            "FROM conversation_sessions WHERE session_id=?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        (sid, msg_count, started, last_activity, cost_usd, project_label,
         git_branch, models_json, rollup_title) = row
        ai = _session_ai_titles_map(conn, [sid])
        return {
            "session_id": sid,
            "title": ai.get(sid) or rollup_title or project_label or sid,
            "project_label": project_label,
            "git_branch": git_branch,
            "started_utc": started,
            "last_activity_utc": last_activity,
            "msg_count": msg_count,
            "cost_usd": round(cost_usd or 0.0, 6),
            "models": _json.loads(models_json) if models_json else [],
        }
    row = conn.execute(
        "SELECT session_id, COUNT(*), MIN(timestamp_utc), MAX(timestamp_utc) "
        "FROM conversation_messages WHERE session_id=? GROUP BY session_id",
        (session_id,),
    ).fetchone()
    if row is None:
        return None
    sid, msg_count, started, last_activity = row
    costs = _session_cost_map(conn, [sid])
    models = _session_models_map(conn, [sid])
    meta = _session_latest_meta_map(conn, [sid])
    titles = _session_titles_map(conn, [sid])
    project_label = _project_label(meta.get(sid, (None, None))[0])
    return {
        "session_id": sid,
        "title": titles.get(sid) or project_label or sid,
        "project_label": project_label,
        "git_branch": meta.get(sid, (None, None))[1],
        "started_utc": started,
        "last_activity_utc": last_activity,
        "msg_count": msg_count,
        "cost_usd": round(costs.get(sid, 0.0), 6),
        "models": models.get(sid, []),
    }


def list_conversations(conn, *, sort="recent", limit=50, offset=0,
                       date_from=None, date_to=None, projects=None,
                       cost_min=None, cost_max=None, rebuild_min=None,
                       models=None, selected=None) -> dict:
    """All-history per-session browse rows (spec §3.1). NOT 365-day bounded.

    Reads the conversation_sessions rollup (Task A) when it is authoritative —
    i.e. the durable ``conversation_sessions_backfill_pending`` flag is clear —
    which lets the ``recent`` sort early-terminate on idx_conv_sessions_recent
    with no full-table aggregate. While the flag is set (an existing install
    before its first sync consumes the backfill, or permanently under
    ``--no-sync``), it falls back to the RETAINED live GROUP BY over
    conversation_messages — correct, possibly slower, never an empty rail.

    The two branches are byte-identical for every (sort, limit, offset): the
    rollup recomputes the same COUNT/MIN/MAX over the same rows, and the
    fallback IS the old aggregate (pinned by the reconcile test over both
    branches). Staleness bound: at most one sync tick (~5s) if a session gains
    messages on the exact tick the rail reads — cosmetic only, and the rail
    revalidates every visible tick anyway."""
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    # Browse-list filters (spec §2). The rollup branch expresses all four axes
    # as column predicates; the live fallback only the date axis, so when a
    # rollup-only axis is requested under the live branch we flag the page
    # filter_degraded (a brief, self-correcting non-authoritative window).
    filters = {
        "date_from": date_from,
        "date_to": date_to,
        "projects": list(projects) if projects else None,
        "cost_min": cost_min,
        "cost_max": cost_max,
        "rebuild_min": rebuild_min,
        "models": list(models) if models else None,
    }
    # Resolve the model-family clause ONCE (needs conn; the WHERE builders stay
    # connection-free). It applies on BOTH branches and never degrades — model is
    # NOT a rollup-only axis (#278 Theme C).
    model_clause = _model_clause(conn, filters["models"])
    degraded = False
    sort_degraded = False
    # Compute the authoritative decision ONCE and reuse it for BOTH the row
    # source and the enrichment split — the same predicate must key both, or a
    # race between them could unpack a rollup 9-tuple as a live 4-tuple.
    authoritative = _rollup_authoritative(conn)
    if authoritative:
        order = _SORTS.get(sort, _SORTS["recent"])
        rows = _list_session_rows_rollup(conn, order, limit, offset, filters,
                                         model_clause)
    else:
        order = _SORTS_LIVE.get(sort, _SORTS_LIVE["recent"])
        degraded = any(
            filters[k] is not None for k in _ROLLUP_ONLY_FILTER_KEYS)
        # sort_degraded is keyed to the REQUESTED sort, not the effective order:
        # an unknown sort ALSO falls back to recent here (via _SORTS_LIVE.get),
        # but must stay byte-stable, so only the known rollup-only sorts flag it.
        sort_degraded = sort in _DEGRADABLE_SORTS
        rows = _list_session_rows_live(conn, order, limit, offset, filters,
                                       model_clause)
    has_more = len(rows) > limit
    rows = rows[:limit]
    session_ids = [r[0] for r in rows]
    if authoritative:
        # FAST PATH (#302): cost/project/git_branch/models are materialized on
        # the rollup rows, and title is the stored STABLE first-prompt title. The
        # ONLY per-page read besides the rollup rows is the cheap indexed
        # conversation_ai_titles overlay — NO _session_cost_map /
        # _session_models_map / _session_latest_meta_map /
        # _session_first_prompt_titles_map (each an O(messages-on-page)
        # conversation_messages re-read). By `or`-associativity the emitted dict
        # is byte-identical to the live branch below: rollup_title is the stored
        # first-prompt title and project_label is the stored _project_label(cwd),
        # so `ai or rollup_title or project_label or sid` == the live
        # `titles.get(sid) or _project_label(cwd) or sid` (AI title wins live too).
        ai = _session_ai_titles_map(conn, session_ids)
        conversations = [
            {
                "session_id": sid,
                "title": ai.get(sid) or rollup_title or project_label or sid,
                "project_label": project_label,
                "git_branch": git_branch,
                "started_utc": started,
                "last_activity_utc": last_activity,
                "msg_count": msg_count,
                # cost_usd is already 6dp-rounded at fill; keep the round for safety.
                "cost_usd": round(cost_usd or 0.0, 6),
                "models": _json.loads(models_json) if models_json else [],
            }
            for (sid, msg_count, started, last_activity, cost_usd,
                 project_label, git_branch, models_json, rollup_title) in rows
        ]
    else:
        # LIVE/DEGRADED branch (backfill pending / --no-sync): UNCHANGED — recompute
        # enrichment at request time via the four retained maps over
        # conversation_messages. Correct, possibly slower, never an empty rail.
        costs = _session_cost_map(conn, session_ids)
        models = _session_models_map(conn, session_ids)
        # cwd/git_branch as the latest non-null (reader posture), NOT a lexical MAX().
        meta = _session_latest_meta_map(conn, session_ids)
        titles = _session_titles_map(conn, session_ids)
        conversations = [
            {
                "session_id": sid,
                "title": titles.get(sid) or _project_label(meta.get(sid, (None, None))[0]) or sid,
                "project_label": _project_label(meta.get(sid, (None, None))[0]),
                "git_branch": meta.get(sid, (None, None))[1],
                "started_utc": started,
                "last_activity_utc": last_activity,
                "msg_count": msg_count,
                "cost_usd": round(costs.get(sid, 0.0), 6),
                "models": models.get(sid, []),
            }
            for (sid, msg_count, started, last_activity) in rows
        ]
    page = {
        "next_offset": offset + len(conversations) if has_more else None,
        "has_more": has_more,
    }
    if degraded:
        # The rail surfaces this: project/cost/rebuild filters apply once the
        # rollup finishes indexing; only the date axis held this page.
        page["filter_degraded"] = True
    if sort_degraded:
        # The rail surfaces this: cost/project ordering becomes available once
        # the rollup finishes indexing; this page fell back to recent order.
        page["sort_degraded"] = True
    result = {
        "conversations": conversations,
        "page": page,
    }
    if selected is not None:
        selected_row = _selected_conversation_summary(conn, selected)
        if selected_row is not None:
            result["selected"] = selected_row
    return result


def _turn_cost_map(conn, turn_keys):
    """{(msg_id, req_id): cost_usd} for the given non-null turn keys, joined ONCE
    to the deduped session_entries row. Keys absent from session_entries (e.g.
    <synthetic> walker-skipped rows) are simply not present → cost 0 by omission.

    Thin wrapper over the shared ``_turn_costs_for_keys`` chokepoint (#217 S1 /
    U7b) — the search path's ``_attach_costs`` still consumes this name + its
    float-valued contract, so the public signature is unchanged while the body
    is single-sourced with ``_session_cost_map``."""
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


def _claude_canonical_rows(conn, session_id):
    """The 18-column physical read a canonical assembly runs over.

    Returns None for an unknown session. Split out of ``_assemble_session``
    (#620 S3 X1) so the assembly fold can be pure over prefetched rows while
    the wrapper keeps performing exactly the reads it always did.

    #177: stop_reason / attribution_* are TAIL-APPENDED (indices 15/16/17)
    AFTER source_tool_use_id so the existing positional reads (incl.
    ``_latest(logical, 10/11)`` for cwd/git_branch, ``r[6]`` for model, ``[2]``
    for ts) are all unchanged. Every unpacker downstream extends its tail in
    lockstep.
    """
    exists = conn.execute(
        "SELECT 1 FROM conversation_messages WHERE session_id=? LIMIT 1",
        (session_id,)).fetchone()
    if exists is None:
        return None
    return conn.execute(
        "SELECT id, uuid, timestamp_utc, entry_type, text, blocks_json, model, "
        "       msg_id, req_id, is_sidechain, cwd, git_branch, source_path, parent_uuid, "
        "       source_tool_use_id, stop_reason, attribution_skill, attribution_plugin "
        "FROM conversation_messages WHERE session_id=? "
        "ORDER BY timestamp_utc, id", (session_id,)).fetchall()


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


def _assemble_session(conn, session_id):
    """Shared assembly for get_conversation / get_conversation_outline (#177 S5).

    Runs the full dedup -> turn-grouping -> fold -> sweep -> meta-classify ->
    cost/usage-stamp pipeline over the WHOLE session and returns the
    pre-pagination state, so the outline's turns match the reader's items 1:1
    BY CONSTRUCTION (Codex F8 - one grouping pass, never two implementations).
    Returns None for an unknown session.

    Since #620 S3 this is a thin wrapper: it performs the three reads and
    delegates to the pure ``fold_claude_canonical``. Its signature, return
    shape and every caller are unchanged.
    """
    # Opt-in phase instrumentation (issue #276 M5): an outer `assemble` root
    # wrapping eight structural child seams. Explicit __enter__/__exit__ (not a
    # `with` re-indent) so the existing body stays byte-for-byte unchanged; each
    # stage is closed before the next opens, and the identity-aware Phase.__exit__
    # makes the outer close survive the unknown-session early return. Near-noop
    # when CCTALLY_PERF_TRACE is off (sp.phase() -> the shared _NULL_PHASE).
    sp = _perf()
    _root = sp.phase("assemble"); _root.__enter__()
    _ph = sp.phase("assemble.read"); _ph.__enter__()
    rows = _claude_canonical_rows(conn, session_id)
    if rows is None:
        _ph.__exit__(None, None, None)
        _root.__exit__(None, None, None)
        return None
    _ph.set_count(len(rows)); _ph.__exit__(None, None, None)

    # The three reads the fold would otherwise perform, hoisted here.
    # `_turn_cost_map` and `_turn_usage_map` are SEPARATE maps over the same
    # deduped session_entries row: cost may be a vendor-provided override, so
    # the two are never arithmetically equal and neither can be derived from
    # the other.
    turn_keys = _claude_turn_keys(rows)
    # #620 S3 R5: the two chunked `session_entries` reads are the database work
    # `assemble.cost` was created to measure, and hoisting them out of the fold
    # left that time attributed to the untraced remainder of the root. They get
    # their own phase here, carrying the same chunking meta, so
    # `dashboard-perf --trace on` still sees them. A DISTINCT name, because the
    # fold keeps its own `assemble.cost` phase over the stamping it still does
    # and two siblings sharing one name would collide in every by-name view.
    _ph = sp.phase("assemble.cost_read"); _ph.__enter__()
    _chunks = (len(turn_keys) + 399) // 400 if turn_keys else 0
    _ph.set_meta(turn_keys=len(turn_keys), cost_chunks=_chunks,
                 usage_chunks=_chunks)
    _usage = _turn_usage_map(conn, turn_keys)
    _costs = _turn_cost_map(conn, turn_keys)
    _ph.__exit__(None, None, None)
    result = fold_claude_canonical(
        rows, _usage, _costs,
        allow_human_fallback=_reingest_pending(conn),
    )
    _root.__exit__(None, None, None)
    return result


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
            # #188: a slash-command invocation carrying a real prompt in
            # <command-args> is a USER turn. Promote it BEFORE _meta_classify so
            # it never folds into a command-marker pill. Run on the BLOCK-joined
            # text (NOT it["text"]: '' for a legacy META row, args post-migration
            # — neither is the raw marker the command_name parses from). When it
            # yields non-empty args, present kind='human', text=args, and attach
            # the command_name badge (derived from the blocks). Idempotent: a
            # migrated entry_type='human' row re-derives the same badge. /clear &
            # empty-args/stdout markers yield None and fall through to
            # _meta_classify's command/skill/context fold unchanged.
            inv = _extract_command_invocation(
                it.get("blocks"), _join_text_blocks(it.get("blocks")))
            if inv is not None:
                it["kind"] = "human"
                it["text"] = inv["args"]
                it["command_name"] = inv["name"] or None
                continue
            cls = _meta_classify(it, allow_human_fallback)
            if cls is not None:
                meta_kind, skill_name, body = cls
                it["kind"] = "meta"
                it["meta_kind"] = meta_kind
                it["skill_name"] = skill_name
                it["text"] = body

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
    # and flag-INDEPENDENT (it does NOT key on _reingest_pending). Runs before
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
# Codex F1). Bypassed (and cleared) when the rollup is non-authoritative so a
# destructive reingest can never serve a stale entry under an unchanged
# watermark (Codex F2). Module-level + threading.Lock, following the
# _DOCTOR_MEMO precedent (the dashboard is a threading HTTP server).
import threading as _threading
from collections import OrderedDict as _OrderedDict
from types import MappingProxyType as _MappingProxyType
from _lib_retained_size import retained_size_bytes as _retained_size_bytes

_ASM_MEMO_LOCK = _threading.Lock()
_ASM_MEMO: "_OrderedDict" = _OrderedDict()   # key -> asm dict
_ASM_MEMO_CAP = 4                            # main reader + comparison pair + 1 switch
_ASM_MEMO_MAX_BYTES = 64 * 1024 * 1024
_ASM_MEMO_SIZES = {}
_ASM_MEMO_BYTES = 0
_ASM_MEMO_EVICTIONS = 0
_ASM_MEMO_FALLBACKS = 0
_ASM_INFLIGHT = {}                           # key -> _AssemblyFlight
_ASM_MEMO_EPOCH = 0                          # clear cannot be undone by a producer


class _AssemblyFlight:
    """One missing-key producer and any number of lock-free waiters."""

    __slots__ = ("event", "result", "error")

    def __init__(self):
        self.event = _threading.Event()
        self.result = None
        self.error = None


def _assemble_memo_clear() -> None:
    """Drop every memo entry (tests; and the non-authoritative bypass)."""
    global _ASM_MEMO_EPOCH
    global _ASM_MEMO_BYTES, _ASM_MEMO_EVICTIONS, _ASM_MEMO_FALLBACKS
    with _ASM_MEMO_LOCK:
        _ASM_MEMO.clear()
        _ASM_MEMO_SIZES.clear()
        _ASM_MEMO_BYTES = 0
        _ASM_MEMO_EVICTIONS = 0
        _ASM_MEMO_FALLBACKS = 0
        # A producer may already be outside the lock doing SQLite work.  Its
        # callers may finish their own pre-clear request, but it must not put
        # that old revision back into the completed LRU after this boundary.
        _ASM_MEMO_EPOCH += 1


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


def _assemble_memo_key(conn, session_id):
    """Return a store/scope-qualified assembly revision, or ``None`` to bypass.

    Split-store connections read the accounting watermark from the read-only
    ``cache_db`` attachment; legacy/bare test connections retain the
    main-schema fallback. Database and TEMP account-scope identity are part of
    the key so equal rollup watermarks can never reuse another store's or
    account's private transcript. The caller has already confirmed the rollup
    is authoritative.

    #1068 D7: the row's ``input_fingerprint`` joins the key. A TEMP row's
    fingerprint always describes its current scoped inputs (a reused row's
    equals the scoped computation, a fresh row's is computed by the fill), so
    any change to a session's scoped messages or entries changes the key,
    including a delete that advances no counter. A store without the column
    keeps the earlier key.
    """
    try:
        row = conn.execute(
            "SELECT msg_count, last_activity_utc, render_revision, "
            "input_fingerprint FROM conversation_sessions "
            "WHERE session_id=?", (session_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "input_fingerprint" not in str(exc):
            return None
        try:
            row = conn.execute(
                "SELECT msg_count, last_activity_utc, render_revision "
                "FROM conversation_sessions "
                "WHERE session_id=?", (session_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
    if row is None:
        return None
    rollup = tuple(row)
    try:
        schemas = {row[1] for row in conn.execute("PRAGMA database_list")}
        meta_schema = "cache_db" if "cache_db" in schemas else "main"
        seq_row = conn.execute(
            f"SELECT value FROM {meta_schema}.cache_meta "
            "WHERE key='session_entries_mutation_seq'"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    seq = int(seq_row[0]) if seq_row and seq_row[0] is not None else 0

    database_row = conn.execute(
        "SELECT file FROM pragma_database_list WHERE name='main'"
    ).fetchone()
    database_path = database_row[0] if database_row else ""
    if database_path:
        try:
            database_stat = os.stat(database_path)
            database_identity = (
                os.path.realpath(database_path),
                int(database_stat.st_dev),
                int(database_stat.st_ino),
            )
        except OSError:
            # A path that disappeared between SQLite's connection open and the
            # memo probe is not safe to share with a later incarnation.
            database_identity = (database_path, "missing", id(conn))
    else:
        database_identity = (":memory:", id(conn))

    try:
        scope_row = conn.execute(
            "SELECT account_key FROM temp._conversation_account_scope"
        ).fetchone()
    except sqlite3.OperationalError:
        scope_row = None
    account_scope = scope_row[0] if scope_row else None

    return (
        database_identity,
        account_scope,
        session_id,
        *rollup,
        seq,
    )


def _assemble_session_memoized(conn, session_id):
    """Memoized _assemble_session. Same return contract (dict or None)."""
    if not _rollup_authoritative(conn):
        _assemble_memo_clear()               # Codex F2: no pre-reingest survivors
        return _assemble_session(conn, session_id)
    key = _assemble_memo_key(conn, session_id)
    if key is None:
        return _assemble_session(conn, session_id)
    with _ASM_MEMO_LOCK:
        hit = _ASM_MEMO.get(key)
        if hit is not None:
            _ASM_MEMO.move_to_end(key)
            return hit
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
            return flight.result
        finally:
            # The raised error's traceback holds this frame. A frame that
            # still held the flight would close a cycle, which the dashboard
            # may never free (#1104), and everything the build had read
            # would stay with it.
            del flight

    try:
        asm = _assemble_session(conn, session_id)
    except BaseException as exc:  # wake every waiter before preserving failure
        with _ASM_MEMO_LOCK:
            flight.error = exc
            _ASM_INFLIGHT.pop(key, None)
            flight.event.set()
        del flight      # as the waiter above
        raise

    entry_bytes = (
        0 if asm is None else _retained_size_bytes(
            (key, asm), stop_after=_ASM_MEMO_MAX_BYTES)
    )
    global _ASM_MEMO_BYTES, _ASM_MEMO_EVICTIONS, _ASM_MEMO_FALLBACKS
    with _ASM_MEMO_LOCK:
        # Unknown-session negatives stay uncached, matching the old contract.
        # A clear that happened while the producer was outside the lock also
        # suppresses publication, so rebuild/non-authoritative invalidation is
        # a one-way boundary.
        if asm is not None and producer_epoch == _ASM_MEMO_EPOCH:
            if entry_bytes > _ASM_MEMO_MAX_BYTES:
                _ASM_MEMO_FALLBACKS += 1
            else:
                while _ASM_MEMO and (
                    len(_ASM_MEMO) >= _ASM_MEMO_CAP
                    or _ASM_MEMO_BYTES + entry_bytes > _ASM_MEMO_MAX_BYTES
                ):
                    old_key, _old_value = _ASM_MEMO.popitem(last=False)
                    _ASM_MEMO_BYTES -= _ASM_MEMO_SIZES.pop(old_key)
                    _ASM_MEMO_EVICTIONS += 1
                _ASM_MEMO[key] = asm
                _ASM_MEMO_SIZES[key] = entry_bytes
                _ASM_MEMO_BYTES += entry_bytes
                _ASM_MEMO.move_to_end(key)
        flight.result = asm
        _ASM_INFLIGHT.pop(key, None)
        flight.event.set()
    return asm


def get_conversation(conn, session_id, *, after=None, before=None, tail=False,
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
    asm = _assemble_session_memoized(conn, session_id)
    if asm is None:
        _det.__exit__(None, None, None)
        return None
    items = asm["items"]
    logical = asm["logical"]
    subagent_meta = asm["subagent_meta"]
    header_cost = asm["header_cost"]

    # #193: compute the reader header title ONCE so BOTH return sites (the early
    # empty/stale-cursor return and the normal return) carry it. Same fallback
    # chain the rail/search rows use: ai-title -> first human prompt -> project
    # label -> session_id (matching the list's `titles.get(sid) or pl or sid`).
    _pl = _project_label(_latest(logical, 10))
    _title = _session_titles_map(conn, [session_id]).get(session_id) or _pl or session_id

    # Jump-to-latest target (spec §3): the {session_id, uuid, id} of the
    # conversation's FINAL rendered turn, sourced from the tail of the
    # whole-session assembled item list (so it lands on a real grouped item, not
    # a folded fragment). Codex P2 #4: assembled anchors carry session_id=None
    # (only the returned PAGE's anchors are patched), so build it EXPLICITLY with
    # the request session_id rather than copying items[-1]["anchor"] verbatim.
    # None only for a genuinely empty conversation (an existing session always
    # has >=1 item, so this stays non-None for any non-None return). Computed on
    # the unsliced list so it is the SAME regardless of which page was requested.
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
            "session_id": session_id,
            "title": _title,
            "project_label": _pl,
            "git_branch": _latest(logical, 11),
            "started_utc": logical[0][2],
            "last_activity_utc": logical[-1][2],
            "cost_usd": header_cost,
            # #243: main-session models first (r[6]=model, r[12]=source_path,
            # r[9]=is_sidechain) so opus outranks a haiku subagent, not sorted().
            "models": _models_main_first((r[6], r[12], r[9]) for r in logical),
            "last_anchor": last_anchor,
            "items": [],
            "subagent_meta": subagent_meta,
            "page": {"next_after": None, "has_more": False,
                     "prev_before": None, "has_prev": False},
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

    first = logical[0]
    last = logical[-1]
    # #243: main-session models first (r[6]=model, r[12]=source_path,
    # r[9]=is_sidechain) so opus outranks a haiku subagent, not sorted().
    models = _models_main_first((r[6], r[12], r[9]) for r in logical)
    _det.__exit__(None, None, None)
    return {
        "session_id": session_id,
        "title": _title,
        "project_label": _pl,
        "git_branch": _latest(logical, 11),
        "started_utc": first[2],
        "last_activity_utc": last[2],
        "cost_usd": header_cost,
        "models": models,
        "last_anchor": last_anchor,
        "items": page,
        "subagent_meta": subagent_meta,
        "page": {"next_after": next_after, "has_more": has_more,
                 "prev_before": prev_before, "has_prev": has_prev},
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


def get_conversation_outline(conn, session_id):
    """Full-session per-turn skeleton + aggregates (#177 S5, spec §1).

    No pagination — every grouped turn, but only skeleton fields (no inputs,
    no result bodies, no full prose). `ts` is NULLABLE (Codex F6); stats and
    every consumer tolerate it. Stats derive from the SAME assembled items the
    reader pages (Codex F8). Returns None for an unknown session.
    """
    asm = _assemble_session_memoized(conn, session_id)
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
            "turns": turns}


def get_conversation_prompts(conn, session_id):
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
    asm = _assemble_session_memoized(conn, session_id)
    if asm is None:
        return None
    from _lib_conversation_export import extract_prompt_entries
    return {"session_id": session_id,
            "prompts": extract_prompt_entries(asm["items"])}


def get_conversation_export(conn, session_id, scope):
    """Whole-session Markdown export for one scope (#217 S5, F1/F5).

    Runs the SAME full ``_assemble_session`` the reader/outline use, then hands
    the assembled ``items`` (+ ``subagent_meta``) to the pure
    ``export_session_markdown`` serializer (`_lib_conversation_export.py`), so
    the renderer stays I/O-free and golden-testable. Returns the Markdown string,
    or ``None`` for an unknown session (the handler's 404 sentinel). ``scope`` is
    pre-validated by the handler (an unknown scope never reaches here)."""
    from _lib_conversation_export import export_session_markdown
    asm = _assemble_session_memoized(conn, session_id)
    if asm is None:
        return None
    items = asm["items"]
    subagent_meta = asm["subagent_meta"]
    logical = asm["logical"]
    # Title via the SAME fallback chain the reader header uses (#193):
    # ai-title → first human prompt → project label → session_id.
    _pl = _project_label(_latest(logical, 10))
    title = (_session_titles_map(conn, [session_id]).get(session_id)
             or _pl or session_id)
    return export_session_markdown(items, scope, subagent_meta=subagent_meta,
                                   title=title, session_id=session_id)


def conversation_exists(conn, session_id) -> bool:
    """Cheap existence probe (#281 S4) — True iff any ``conversation_messages``
    row carries ``session_id``. Mirrors ``_assemble_session``'s own existence
    check; the ``/anon-map`` route uses it for the sibling-parity 404 on an
    unknown id. An ``OperationalError`` (no table) reads as absent."""
    try:
        row = conn.execute(
            "SELECT 1 FROM conversation_messages WHERE session_id=? LIMIT 1",
            (session_id,)).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def build_anon_plan_for_db(conn, *, home_dir):
    """Assemble an :class:`_lib_conversation_anon.AnonPlan` from the DB's OBSERVED
    identity (#281 S4, spec §4). Thin I/O glue: SELECTs + ``_project_label`` +
    one ``build_anon_plan`` call — the ONE helper both the HTTP handlers and the
    CLI route through, so CLI↔HTTP byte-parity is structural.

    Sources: distinct non-empty ``conversation_messages.cwd`` (the conversation
    layer's source of truth) UNION ``session_files.project_path`` (legacy/lossy
    fallback only). Labels derive per root via ``_project_label`` (observed CWDs
    — no git-root resolution in v1). Home-dir prefixes = the caller-supplied
    ``home_dir`` (``os.path.expanduser('~')`` at the call site — the pure kernel
    never reads env) plus ``/Users/<x>`` / ``/home/<x>`` prefixes derived from
    observed CWDs; usernames are the basenames of those home dirs.
    """
    from _lib_conversation_anon import build_anon_plan
    cwds: set = set()
    try:
        for (cwd,) in conn.execute(
                "SELECT DISTINCT cwd FROM conversation_messages "
                "WHERE cwd IS NOT NULL AND cwd != ''"):
            if cwd:
                cwds.add(cwd)
    except sqlite3.OperationalError:
        pass
    try:
        for (pp,) in conn.execute(
                "SELECT DISTINCT project_path FROM session_files "
                "WHERE project_path IS NOT NULL AND project_path != ''"):
            if pp:
                cwds.add(pp)
    except sqlite3.OperationalError:
        pass
    project_roots = {c: _project_label(c) for c in cwds}
    home_dirs: set = set()
    usernames: set = set()
    if home_dir:
        home_dirs.add(home_dir)
        u = os.path.basename(home_dir.rstrip("/"))
        if u:
            usernames.add(u)
    for c in cwds:
        for prefix in ("/Users/", "/home/"):
            if c.startswith(prefix):
                user = c[len(prefix):].split("/", 1)[0]
                if user:
                    home_dirs.add(prefix + user)
                    usernames.add(user)
    return build_anon_plan(
        project_roots=project_roots,
        home_dirs=sorted(home_dirs), usernames=sorted(usernames))


#: The Codex leg's fail-closed count, read from the RAW threads table so a
#: scoped plan observes the same condition an unscoped one does. The vocabulary
#: statements below keep their unqualified names for the legacy/unscoped path;
#: account-scoped requests use physical event provenance before reading the
#: same raw table.
_CODEX_UNDECODABLE_CWD_SQL = """
    SELECT CAST(cwd AS BLOB) AS cwd_blob
      FROM {threads}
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
    """Return the active read scope without confusing it with an empty store."""
    scoped = conn.execute(
        "SELECT 1 FROM sqlite_temp_master "
        "WHERE type='table' AND name='_conversation_account_scope'"
    ).fetchone()
    if scoped is None:
        return None
    row = conn.execute(
        "SELECT account_key FROM temp._conversation_account_scope"
    ).fetchone()
    if row is None:
        raise RuntimeError("conversation account scope has no account key")
    return row[0]


def _scoped_codex_anon_paths(conn, account_key: str):
    """Prove scoped paths from account-stamped physical session_meta events.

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
    from _lib_codex_metadata import (
        decode_codex_project_metadata, resolve_codex_threads_table,
    )

    observations: dict[str, set[str]] = {}
    owned_keys: dict[str, set[str]] = {}
    root_owners: dict[str, set[str]] = {}
    # Only session_meta carries the CWD/root provenance needed here. Keep this
    # read narrow: selecting and decoding every response/tool event made each
    # account-scoped copy proportional to the entire physical event store.
    # A read-only opener that predates the schema ensure must refuse the
    # vocabulary rather than silently reintroduce the old full-table scan.
    # The raw thread pass below will turn every visible path into an ambiguity
    # refusal while still preserving the independent undecodable count.
    provenance_index = conn.execute(
        "SELECT 1 FROM main.sqlite_master "
        "WHERE type='index' AND name='idx_codex_events_session_meta_provenance'"
    ).fetchone() is not None
    if provenance_index:
        for source_root_key, payload_json, owner in conn.execute(
            "SELECT source_root_key, payload_json, "
            "COALESCE(account_key,'unattributed') "
            "FROM main.codex_conversation_events "
            "WHERE record_type='session_meta'"
        ):
            if source_root_key:
                root_owners.setdefault(source_root_key, set()).add(owner)
            try:
                obj = _json.loads(payload_json)
            except (TypeError, ValueError):
                continue
            payload = obj.get("payload") if isinstance(obj, dict) else None
            path = payload.get("cwd") if isinstance(payload, dict) else None
            if isinstance(path, str) and path and os.path.isabs(path):
                observations.setdefault(path, set()).add(owner)
    visible_keys = {
        key for (key,) in conn.execute(
            "SELECT DISTINCT conversation_key FROM codex_conversation_messages"
        ) if key
    }
    try:
        threads = resolve_codex_threads_table(conn)
    except RuntimeError:
        if visible_keys:
            # Messages without their raw thread metadata leave project-path
            # coverage unknown. Refuse rather than offer a partial scrub plan.
            raise RuntimeError("Codex raw threads table missing for scoped anonymization")
        return {}, 0, 0
    ambiguous = 0
    # Threads can live in the last-good TEMP view, whose schema says nothing
    # about the physical accounting roots. Resolve roots independently and
    # bypass account-scope TEMP shadows; the provenance checks below still
    # decide which of those paths this account may use. A missing/unreadable
    # physical roots table propagates as a refusal, never a partial vocabulary.
    roots_table = (
        "main.codex_source_roots" if conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' "
            "AND name='codex_source_roots'").fetchone() is not None
        else "cache_db.codex_source_roots")
    root_paths: dict[str, str] = {}
    for root_key, root_path in conn.execute(
        "SELECT source_root_key, canonical_root_path FROM " + roots_table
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
        "FROM " + threads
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

    A store with no Codex threads table has no undecodable row, so it answers
    zero rather than refusing an export that would otherwise have worked. That
    absent-table case reaches here as ``resolve_codex_threads_table``'s
    ``RuntimeError``, and it is the ONLY failure this answers with zero.

    A ``sqlite3.Error`` is a read the store could not perform, not the answer
    "nothing is undecodable", so it propagates. M5 is fail-closed: a locked or
    malformed cache.db must stop every anonymized export rather than let one
    proceed on a scrub vocabulary that was never established. The escaping
    error already lands on each caller's own error path — ``cctally transcript
    export`` reports it and exits non-zero without writing the transcript, and
    ``_run_conversation_query`` answers both dashboard routes with a typed JSON
    error on a 500, emitting neither markdown nor a token map.
    """
    from _lib_codex_metadata import (
        decode_codex_project_metadata, resolve_codex_threads_table,
    )

    try:
        threads = resolve_codex_threads_table(conn)
    except RuntimeError:
        return 0
    rows = conn.execute(_CODEX_UNDECODABLE_CWD_SQL.format(threads=threads))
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
    ``{"claude"}`). An unscoped Codex leg draws ONLY from the authoritative
    tables: provider root dirs from ``codex_source_roots.canonical_root_path``,
    observed project paths from validated ``codex_conversation_threads.cwd``
    (absolute paths only), and display labels from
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
        cwds: set = set()
        try:
            for (cwd,) in conn.execute(
                    "SELECT DISTINCT cwd FROM conversation_messages "
                    "WHERE cwd IS NOT NULL AND cwd != ''"):
                if cwd:
                    cwds.add(cwd)
        except sqlite3.OperationalError:
            pass
        try:
            for (pp,) in conn.execute(
                    "SELECT DISTINCT project_path FROM session_files "
                    "WHERE project_path IS NOT NULL AND project_path != ''"):
                if pp:
                    cwds.add(pp)
        except sqlite3.OperationalError:
            pass
        for c in cwds:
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
            labels: dict = {}
            try:
                for ck, pl in conn.execute(
                        "SELECT conversation_key, project_label FROM codex_conversation_rollups "
                        "WHERE project_label IS NOT NULL AND project_label != ''"):
                    labels[ck] = pl
            except sqlite3.OperationalError:
                pass
            try:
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
            except sqlite3.OperationalError:
                pass
        if scoped_account is None:
            undecodable_cwd_rows = _count_undecodable_codex_cwd(conn)
            try:
                for (root_path,) in conn.execute(
                        "SELECT canonical_root_path FROM codex_source_roots "
                        "WHERE canonical_root_path IS NOT NULL AND canonical_root_path != ''"):
                    if isinstance(root_path, str) and root_path and os.path.isabs(root_path):
                        project_roots.setdefault(
                            root_path, {_project_label(root_path)})
                        paths.add(root_path)
            except sqlite3.OperationalError:
                pass
    home_dirs: set = set()
    usernames: set = set()
    if home_dir:
        home_dirs.add(home_dir)
        u = os.path.basename(home_dir.rstrip("/"))
        if u:
            usernames.add(u)
    for p in paths:
        for prefix in ("/Users/", "/home/"):
            if p.startswith(prefix):
                user = p[len(prefix):].split("/", 1)[0]
                if user:
                    home_dirs.add(prefix + user)
                    usernames.add(user)
    return SourceAnonPlan(
        plan=build_anon_plan(
            project_roots=project_roots,
            home_dirs=sorted(home_dirs), usernames=sorted(usernames)),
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


def _fts_flag_unavailable(conn) -> bool:
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key='fts5_unavailable'").fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row and row[0])


def _search_depth(conn) -> str:
    """'prose-only' while migration 010's column split is pending, else 'full'
    (#177 S6). Mirrors ``_cctally_db.conversation_search_depth`` but reads the
    flag inline (the kernel never imports the db sibling — same pattern as
    ``_fts_flag_unavailable``). An OperationalError (no cache_meta) → 'full'."""
    try:
        pending = conn.execute(
            "SELECT 1 FROM cache_meta "
            "WHERE key='conversation_search_split_pending'").fetchone()
    except sqlite3.OperationalError:
        return "full"
    return "prose-only" if pending else "full"


def search_conversations(conn, query, *, limit=50, offset=0,
                         kind="all", fts_available=None,
                         date_from=None, date_to=None, projects=None,
                         cost_min=None, cost_max=None, rebuild_min=None,
                         models=None) -> dict:
    """Cross-session search (spec §3.3). Uses FTS5 when available (bm25 rank +
    snippet); else a LIKE scan with a manual snippet. Hits deduped by
    (session_id, uuid); each carries the turn's cost. `fts_available` overrides
    detection (test seam / explicit LIKE).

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
    The response carries additive ``kind`` + ``search_depth`` so the client can
    degrade the Tools/Thinking facets during the one-time column split
    (``search_depth == 'prose-only'`` short-circuits those two kinds to empty).
    An unknown ``kind`` raises ``ValueError`` (route → 400).

    #217 S2 / Filtered-search: the browse filters (``date_from``/``date_to``/
    ``projects``/``cost_min``/``cost_max``/``rebuild_min``) restrict the search to
    matching sessions, applied uniformly across EVERY kind as a session-scope
    ``session_id IN (...)`` predicate (``_resolve_search_session_filter`` reuses
    ``_rollup_where`` verbatim). When the rollup backfill is pending and a
    rollup-only axis is requested, only the date axis applies (via a live
    ``MAX(timestamp_utc)`` prefilter, P1-5) and the response carries additive
    ``filter_degraded: True`` — exactly mirroring browse. A no-filter request
    produces byte-stable existing output (no ``filter_degraded`` key)."""
    if kind not in _SEARCH_KINDS:
        raise ValueError(f"unknown kind: {kind}")
    q = (query or "").strip()
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    if fts_available is None:
        fts_available = not _fts_flag_unavailable(conn)
    depth = _search_depth(conn)
    mode = "fts" if fts_available else "like"
    base = {"query": q, "mode": mode, "hits": [], "total": 0,
            "kind": kind, "search_depth": depth}
    # Resolve the filtered-search session-scope restriction ONCE (reused by every
    # kind). ``filt_sql`` is "" when no axis is set, so the no-filter path stays
    # byte-stable; ``degraded`` flags the dropped rollup-only axes (P1-5).
    filters = {
        "date_from": date_from, "date_to": date_to,
        "projects": list(projects) if projects else None,
        "cost_min": cost_min, "cost_max": cost_max, "rebuild_min": rebuild_min,
        # #278 Theme C: the model-family axis, folded in verbatim like projects.
        # Applies to EVERY search kind via _resolve_search_session_filter, on
        # both the rollup and live branches, and never degrades.
        "models": list(models) if models else None,
    }
    filt_sql, filt_params, degraded = _resolve_search_session_filter(conn, filters)
    if degraded:
        base["filter_degraded"] = True

    def _finish(out):
        # Stamp the additive degraded flag onto whatever the search path returns,
        # without disturbing the no-filter byte-stable shape.
        if degraded:
            out["filter_degraded"] = True
        return out

    # Prose-only interim: the split columns are not yet indexed, so tools /
    # thinking can't match — short-circuit them to empty (spec §1 interim).
    if not q or (depth == "prose-only" and kind in ("tools", "thinking")):
        return base
    if kind == "title":
        if fts_available:
            try:
                out = _search_title(conn, q, limit, offset, True,
                                    filt_sql, filt_params)
                out.update(kind="title", search_depth=depth)
                return _finish(out)
            except sqlite3.OperationalError:
                pass   # title FTS missing/corrupt at query time (the flag is
                       # derived from fts5_unavailable, not a per-table probe) →
                       # fall through to the title LIKE scan, mirroring the
                       # message-FTS path's resilience
        out = _search_title(conn, q, limit, offset, False,
                            filt_sql, filt_params)
        out.update(kind="title", search_depth=depth)
        return _finish(out)
    if kind == "files":
        out = _search_files(conn, q, limit, offset, filt_sql, filt_params)
        out.update(kind="files", search_depth=depth)
        return _finish(out)
    if fts_available:
        try:
            out = _search_fts(conn, q, limit, offset, kind, depth,
                             filt_sql, filt_params)
            out.update(kind=kind, search_depth=depth)
            return _finish(out)
        except sqlite3.OperationalError:
            pass   # corrupt/missing FTS at query time → fall through to LIKE
    out = _search_like(conn, q, limit, offset, kind, depth, filt_sql, filt_params)
    out.update(kind=kind, mode="like", search_depth=depth)
    return _finish(out)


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
    """Stamp each final-page hit with its session's derived title — ONE batched
    _session_titles_map over the distinct page session_ids (parallel to
    _attach_costs). Fallback project_label → session_id, matching
    list_conversations (#165 Q4)."""
    sids = list({h["session_id"] for h in page})
    titles = _session_titles_map(conn, sids)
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


def _attach_search_meta(conn, hits):
    """The shared search-hit enrichment tail (#219 S2.2): per-turn cost then
    per-session title/label. Every ``_search_*`` subroutine returns
    ``_attach_titles(conn, _attach_costs(conn, hits))`` — centralized here so the
    two-step order has one definition."""
    return _attach_titles(conn, _attach_costs(conn, hits))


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
# FTS-column index → external-content source column of conversation_fts.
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


@contextlib.contextmanager
def _read_snapshot(conn):
    """One read snapshot for a search's page selection and its extraction
    (#1036). Begins a DEFERRED transaction only when the connection holds none,
    and ends only the transaction it began: COMMIT on success (TEMP objects the
    caller created stay), ROLLBACK if an exception escapes. A caller-held
    transaction already pins one snapshot, so it is left untouched. Valid on the
    dashboard's read-only reader (``mode=ro``, default isolation level)."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    if conn.in_transaction:
        conn.execute("COMMIT")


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
    """{rowid: (legacy snippet, parts)} for the page rowids ONLY (#149).
    snippet() needs an active MATCH, so it can't be deferred to an outer query
    over the page CTE; a second bounded MATCH restricted to the page rowids
    generates snippets for at most one page of hits instead of every corpus
    match. #177 S6: ``col`` selects which FTS column the snippet is drawn from
    (0=text, 1=search_tool, 2=search_thinking) so a tool/thinking hit shows its
    matching content. #1036: extraction runs through the collision-checked
    marker helper; the legacy single-column (prose-only) table is column 0."""
    if not ids:
        return {}
    return _extract_fts_snippets(
        conn, fts_table="conversation_fts", content_table="conversation_messages",
        content_rowid="id", source_col=_CONVERSATION_FTS_SOURCE_COLS[int(col)],
        col=int(col), match_expr=fts_q, rowids=ids)


def _texts_for_ids(conn, ids):
    """{rowid: text} for the page rowids ONLY (#149) — the LIKE page query omits
    `text` so we never pull every matched row's body into Python; this fetches
    it for just the page so `_manual_snippet` runs at most `limit` times."""
    if not ids:
        return {}
    # #1068 D1: drive from the id list (CROSS JOIN fixes the loop order) so
    # each id is one primary-key probe of the scoped view. With a sargable
    # scope predicate and no sqlite_stat1, a plain ``id IN (...)`` lets the
    # planner walk the account's whole idx_conv_messages_account_session
    # range instead. The scope still filters every returned row.
    out = {}
    for i in range(0, len(ids), 500):
        chunk = list(ids[i:i + 500])
        values = ",".join("(?)" for _ in chunk)
        rows = conn.execute(
            f"WITH page_ids(id) AS (VALUES {values}) "
            "SELECT cm.id, cm.text FROM page_ids "
            "CROSS JOIN conversation_messages cm ON cm.id = page_ids.id",
            tuple(chunk),
        ).fetchall()
        out.update({r[0]: r[1] for r in rows})
    return out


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
    if not all_rids:
        return {grp: [] for grp in rids_by_group}
    ph = ",".join("?" for _ in all_rids)
    hits_by_col = {}
    for col, label in _KIND_PROBE_COLUMNS:
        got = conn.execute(
            "SELECT conversation_fts.rowid FROM conversation_fts "
            f"WHERE conversation_fts MATCH ? AND conversation_fts.rowid IN ({ph})",
            (f"{{{col}}}: ({fts_q})", *all_rids),
        ).fetchall()
        hits_by_col[label] = {r[0] for r in got}
    return {grp: [lbl for (_c, lbl) in _KIND_PROBE_COLUMNS
                  if set(rids) & hits_by_col[lbl]]
            for grp, rids in rids_by_group.items()}


def _search_fts(conn, q, limit, offset, kind, depth,
                filt_sql="", filt_params=()):
    # All of dedup + paging + total live in SQL (#149) so Python never holds
    # more than one page of hits/snippets, regardless of corpus match count.
    #
    # #177 S6: prose-only interim runs the LEGACY single-column shape (the split
    # columns are not yet indexed) — no column filter, no badge/snippet probes
    # against search_tool/search_thinking (those columns aren't in the legacy
    # FTS table). Full mode applies the kind column filter + entry_type predicate
    # and the marker-based badges.
    legacy = depth == "prose-only"
    fts_q = _fts_query(q, prefix_last=True)
    # legacy single-column MATCH (prose), no column filter; full mode applies
    # the kind column filter.
    match_expr = fts_q if legacy else _kind_match_expr(kind, fts_q)
    entry_type = _KIND_ENTRY_TYPE.get(kind)
    et_pred = " AND cm.entry_type = ?" if entry_type is not None else ""
    et_args = (entry_type,) if entry_type is not None else ()
    # #217 S2 / Filtered-search: session-scope restriction (empty when no filter,
    # so the no-filter path stays byte-stable). cm.session_id is the FTS join's
    # message column.
    fpred = _session_filter_pred("cm.session_id", filt_sql)
    fargs = tuple(filt_params)
    # #1036: the count, the page selection, the badges and every snippet
    # statement share one read snapshot, so extraction sees exactly the rows the
    # page selected (a concurrent rewrite or delete cannot drop or change a hit).
    with _read_snapshot(conn):
        total, page, badges, snips = _search_fts_snapshot(
            conn, fts_q, match_expr, legacy, et_pred, et_args, fpred, fargs,
            limit, offset)
    hits = []
    for (rid, sid, uuid, ts, cwd, mid, rqd) in page:
        # A selected row primary extraction did not return keeps its position
        # with a NULL snippet; a hit is never dropped (page length and
        # offset-based pagination stay exact).
        snippet, parts = snips.get(rid, (None, []))
        hits.append(_row_to_hit(uuid, sid, ts, cwd, snippet, mid, rqd,
                                match_kinds=badges.get((sid, uuid), []),
                                snippet_parts=parts))
    return {"query": q, "mode": "fts",
            "hits": _attach_search_meta(conn, hits),
            "total": total}


def _search_fts_snapshot(conn, fts_q, match_expr, legacy, et_pred, et_args,
                         fpred, fargs, limit, offset):
    """The snapshot-bound half of ``_search_fts``: (total, page, badges,
    {rowid: (legacy snippet, parts)})."""
    # Exact post-dedup logical total — counted in C with no snippet generation
    # and no Python row materialization.
    total = conn.execute(
        "SELECT COUNT(*) FROM ("
        "  SELECT DISTINCT cm.session_id, cm.uuid "
        "  FROM conversation_fts "
        "  JOIN conversation_messages cm ON cm.id = conversation_fts.rowid "
        f"  WHERE conversation_fts MATCH ?{et_pred}{fpred})",
        (match_expr, *et_args, *fargs),
    ).fetchone()[0]
    # One row per logical (session_id, uuid): ROW_NUMBER()=1 keeps the SAME row
    # the old Python dedup kept as its FIRST occurrence (order: bm25, ts DESC,
    # id DESC — cm.id is the final deterministic tiebreaker), so the surviving
    # snippet/cost and the page boundary stay byte-stable. bm25 still ranks
    # across all matches (inherent to relevance ordering).
    #
    # bm25 is materialized as a plain `rank` column in the inner `matched` CTE
    # before the window function runs: FTS5 auxiliary functions (bm25/snippet)
    # may only be used directly against the MATCH query, NOT inside a window
    # ORDER BY ("unable to use function bm25 in the requested context"). Weights
    # (prose > tool > thinking) only apply to the multi-column (full) shape;
    # the legacy single-column table takes the plain bm25.
    bm25_expr = ("bm25(conversation_fts)" if legacy
                 else "bm25(conversation_fts, 10.0, 3.0, 1.0)")
    page = conn.execute(
        "WITH matched AS ("
        "  SELECT cm.id AS rid, cm.session_id AS sid, cm.uuid AS uuid, "
        "         cm.timestamp_utc AS ts, cm.cwd AS cwd, "
        "         cm.msg_id AS mid, cm.req_id AS rqd, "
        f"         {bm25_expr} AS rank "
        "  FROM conversation_fts "
        "  JOIN conversation_messages cm ON cm.id = conversation_fts.rowid "
        f"  WHERE conversation_fts MATCH ?{et_pred}{fpred}), "
        "ranked AS ("
        "  SELECT *, ROW_NUMBER() OVER ("
        "             PARTITION BY sid, uuid ORDER BY rank, ts DESC, rid DESC"
        "           ) AS rn "
        "  FROM matched) "
        "SELECT rid, sid, uuid, ts, cwd, mid, rqd FROM ranked WHERE rn = 1 "
        "ORDER BY rank, ts DESC, rid DESC LIMIT ? OFFSET ?",
        (match_expr, *et_args, *fargs, limit, offset),
    ).fetchall()
    page_groups = {(sid, uuid): rid for (rid, sid, uuid, ts, cwd, mid, rqd) in page}
    if legacy:
        badges = {grp: [] for grp in page_groups}
    else:
        rids_by_group = _all_matched_rids_by_group(
            conn, et_pred, et_args, list(page_groups))
        badges = _match_kinds(conn, fts_q, rids_by_group)
    # Primary extraction: the page's own MATCH re-matches every selected rowid
    # in this snapshot.
    snips = _fts_snippets(conn, match_expr, [r[0] for r in page], col=0)
    # For hits badged tool/thinking but with no prose match, draw the snippet
    # from the matched column instead (prose → tool → thinking preference).
    if not legacy:
        snips = _prefer_snippet_columns(conn, fts_q, page, page_groups, badges, snips)
    return total, page, badges, snips


def _all_matched_rids_by_group(conn, et_pred, et_args, groups):
    """{(sid, uuid) -> [rids]} for the page groups: ALL physical rows of each
    page group (a SUPERSET of the FTS-matched subset), so badges aggregate
    completely. ``_match_kinds`` re-runs a per-column MATCH restricted to these
    rids, so returning every physical row of the ≤200 page groups stays correct
    for the column facets (the per-column MATCH filters).

    U3 (#217 S1): a BOUNDED base-table lookup of the page groups' rows — NOT a
    third full-corpus ``conversation_fts MATCH``. We stop scanning the corpus a
    third time per request. The term expression is carried by the per-column
    MATCH in ``_match_kinds``, so this lookup needs no match expression — the
    formerly-vestigial ``match_expr`` param was dropped (#218 I-A.2).

    Facet-scope fix (Codex P2): carry the SAME ``et_pred``/``et_args`` the page
    query used (``kind=prompts``/``assistant`` filter ``cm.entry_type``), so a
    same-group physical row OUTSIDE the facet can never contribute a badge. The
    ``(session_id, uuid)`` match is NULL-safe (``IS``), since a pre-006 row may
    carry a NULL uuid that a plain ``IN`` row-value would silently drop."""
    if not groups:
        return {}
    rids_by_group = {g: [] for g in groups}
    # Chunk the OR-of-pairs to stay well under SQLite's variable limit (≤200
    # page groups, 2 params each → one or two chunks in practice).
    for i in range(0, len(groups), 300):
        chunk = groups[i:i + 300]
        # #1068 D1: the group keys select base rows through
        # idx_conv_session_uuid (``p``, an unscoped read that only yields row
        # ids), and the scoped view is joined by primary key, so the scope
        # still filters every returned row. Querying the scoped view directly
        # lets the planner (no sqlite_stat1) prefer the sargable account
        # predicate's idx_conv_messages_account_session and walk the whole
        # account (measured ~1 s per content search on a 1.6M-message account).
        cond = " OR ".join(
            "(p.session_id IS ? AND p.uuid IS ?)" for _ in chunk)
        params = [v for g in chunk for v in g]
        rows = conn.execute(
            "SELECT cm.id, cm.session_id, cm.uuid "
            "FROM main.conversation_messages p "
            "CROSS JOIN conversation_messages cm ON cm.id = p.id "
            f"WHERE ({cond}){et_pred}",
            (*params, *et_args),
        ).fetchall()
        for rid, sid, uuid in rows:
            g = (sid, uuid)
            if g in rids_by_group:
                rids_by_group[g].append(rid)
    return rids_by_group


def _prefer_snippet_columns(conn, fts_q, page, page_groups, badges, snips):
    """Replace a hit's prose snippet with its matched column's snippet when the
    prose column did NOT match (prose → tool → thinking preference). Probes which
    of the badged survivors match prose, then re-snippets the non-prose ones from
    their preferred column.

    U3 (#217 S1): the per-hit ``rowid = ?`` prose probe (one query per badged
    page hit, up to ~200 at limit=200) is collapsed into ONE bounded
    ``rowid IN (…) AND MATCH text:(…)`` returning the prose-matching set;
    subtracting gives the non-prose survivors routed to the already-batched
    tool/thinking snippet calls."""
    # The badged survivors are the only candidates (a hit with no badges keeps
    # its col-0 prose snippet). Collect their survivor rowids.
    badged = [(rid, sid, uuid)
              for (rid, sid, uuid, ts, cwd, mid, rqd) in page
              if badges.get((sid, uuid))]
    if not badged:
        return snips
    badged_rids = [rid for (rid, _s, _u) in badged]
    # ONE bounded probe: which badged survivors ALSO match prose? Keep their
    # col-0 snippet; the rest fall through to their preferred column.
    prose_hits = set()
    for i in range(0, len(badged_rids), 300):
        chunk = badged_rids[i:i + 300]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            "SELECT conversation_fts.rowid FROM conversation_fts "
            f"WHERE conversation_fts MATCH ? AND conversation_fts.rowid IN ({ph})",
            (f"{{text}}: ({fts_q})", *chunk)).fetchall()
        prose_hits.update(r[0] for r in rows)
    by_col = {}   # snippet column index -> [rids needing it]
    for (rid, sid, uuid) in badged:
        if rid in prose_hits:
            continue   # prose matched the survivor → keep col 0
        for label, col in _SNIPPET_COL_PREFERENCE:
            if label in badges.get((sid, uuid), []):
                by_col.setdefault(col, []).append(rid)
                break
    for col, rids in by_col.items():
        col_fts = _kind_match_expr(
            "tools" if col == 1 else "thinking", fts_q)
        # Update-only (#1036 R3-P2): the column-filtered MATCH can miss a
        # selected row whose badge came from a sibling row of its group; that
        # row keeps its primary (snippet, parts), never a NULL replacement.
        alt = _fts_snippets(conn, col_fts, rids, col=col)
        snips.update(alt)
    return snips


def _search_like(conn, q, limit, offset, kind, depth,
                 filt_sql="", filt_params=()):
    # SQL-bounded mirror of _search_fts for the no-FTS5 fallback (#149); the
    # COUNT + page each scan the table once (the degraded path already lacks an
    # index for the substring match). #177 S6: kind → column list (single-
    # substring semantics preserved — a documented degraded divergence from FTS
    # term-wise AND); badges from per-column LIKE probes on the page rows.
    legacy = depth == "prose-only"
    like = _like_pattern(q)
    if legacy:
        cols = ["text"]
    else:
        cols = ({"prompts": ["text"], "assistant": ["text"],
                 "tools": ["search_tool"], "thinking": ["search_thinking"]}
                .get(kind, ["text", "search_tool", "search_thinking"]))
    col_pred = "(" + " OR ".join(
        f"{c} LIKE ? ESCAPE '\\' AND {c} != ''" for c in cols) + ")"
    like_args = tuple(like for _ in cols)
    entry_type = _KIND_ENTRY_TYPE.get(kind)
    et_pred = " AND entry_type = ?" if entry_type is not None else ""
    et_args = (entry_type,) if entry_type is not None else ()
    # #217 S2 / Filtered-search: session-scope restriction (empty when no filter).
    fpred = _session_filter_pred("session_id", filt_sql)
    fargs = tuple(filt_params)
    total = conn.execute(
        "SELECT COUNT(*) FROM ("
        "  SELECT DISTINCT session_id, uuid FROM conversation_messages "
        f"  WHERE {col_pred}{et_pred}{fpred})",
        (*like_args, *et_args, *fargs),
    ).fetchone()[0]
    page = conn.execute(
        "WITH ranked AS ("
        "  SELECT id AS rid, session_id AS sid, uuid AS uuid, "
        "         timestamp_utc AS ts, cwd AS cwd, msg_id AS mid, req_id AS rqd, "
        "         ROW_NUMBER() OVER ("
        "           PARTITION BY session_id, uuid "
        "           ORDER BY timestamp_utc DESC, id DESC"
        "         ) AS rn "
        "  FROM conversation_messages "
        f"  WHERE {col_pred}{et_pred}{fpred}) "
        "SELECT rid, sid, uuid, ts, cwd, mid, rqd FROM ranked WHERE rn = 1 "
        "ORDER BY ts DESC, rid DESC LIMIT ? OFFSET ?",
        (*like_args, *et_args, *fargs, limit, offset),
    ).fetchall()
    texts = _texts_for_ids(conn, [r[0] for r in page])
    if legacy:
        badges = {(sid, uuid): [] for (rid, sid, uuid, *_r) in page}
    else:
        badges = _like_badges(conn, like, list(
            {(sid, uuid) for (rid, sid, uuid, *_r) in page}))
    hits = [_row_to_hit(uuid, sid, ts, cwd,
                        _manual_snippet(texts.get(rid, ""), q), mid, rqd,
                        match_kinds=badges.get((sid, uuid), []))
            for (rid, sid, uuid, ts, cwd, mid, rqd) in page]
    return {"query": q, "mode": "like",
            "hits": _attach_search_meta(conn, hits),
            "total": total}


def _search_title(conn, q, limit, offset, fts_available, filt_sql="", filt_params=()):
    """#217 S2 / E7: ``kind=title`` cross-session search over the per-session AI
    title (conversation_ai_titles). Emits ONE SESSION-level hit per matching
    session, anchored to that session's FIRST turn (the earliest
    ``(timestamp_utc, id)`` conversation_messages row, NULL timestamps first),
    ``match_kinds:["title"]``, snippet = the matched title.

    FTS5 available: ``MATCH ai_title`` over the external-content
    ``conversation_title_fts``, mapping each hit rowid →
    ``conversation_ai_titles.session_id``; the snippet comes from FTS ``snippet()``.
    Else: a LIKE scan over ``conversation_ai_titles`` with the whole title as the
    snippet (degraded; no marked span).

    #1093: the anchor is resolved only for the matched titles. A MATERIALIZED
    matched-title CTE carries two correlated ``ORDER BY timestamp_utc, id LIMIT
    1`` lookups per matched session (its anchor id and timestamp, the same
    order, so both describe one row), each a per-session index seek
    (``idx_conv_session_ts`` unscoped; on a real-account scope the planner
    may seek ``idx_conv_messages_account_session`` instead); the page is cut
    over that set and the anchor row's wide columns are read by primary key
    for the page rows only. The old form ranked every message
    row with ``ROW_NUMBER()`` in both statements, so a search matching a handful
    of titles read the whole transcript corpus. Every lookup reads the
    unqualified ``conversation_messages`` (the scoped TEMP view on an
    account-scoped connection).

    P2-9 (load-bearing): a session's title counts toward ``total`` and the page
    ONLY when it has an anchorable first turn. The COUNT tests the session's
    existence in ``conversation_messages`` and the page drops titles with no
    anchor id (``aid IS NOT NULL``, never ``ats``: a NULL-timestamp anchor is
    valid), so a title row whose session has no surviving message rows is
    excluded from both — no lying count.

    Snapshots: the FTS count, page and snippet extraction share one read
    snapshot (#1036), and so do the LIKE count and page (#1093); a caller-held
    transaction is left untouched. The enrichment tail runs after it.

    Filtered-search: the ``filt_sql`` session-scope restriction (over
    conversation_ai_titles.session_id) applies the same as the message kinds.
    """
    fpred = _session_filter_pred("t.session_id", filt_sql)
    fargs = tuple(filt_params)
    # First-turn anchor of one matched session: its earliest (timestamp_utc,
    # id) row. Both lookups use the identical order so aid and ats are one row.
    anchor_cols = (
        "(SELECT cm.id FROM conversation_messages cm "
        "  WHERE cm.session_id = t.session_id "
        "  ORDER BY cm.timestamp_utc, cm.id LIMIT 1) AS aid, "
        "(SELECT cm.timestamp_utc FROM conversation_messages cm "
        "  WHERE cm.session_id = t.session_id "
        "  ORDER BY cm.timestamp_utc, cm.id LIMIT 1) AS ats")
    anchorable = (" AND EXISTS (SELECT 1 FROM conversation_messages cm "
                  "WHERE cm.session_id = t.session_id)")

    def page_sql(source, where, carry):
        # ``carry`` is the title rowid (FTS) or the title itself (LIKE).
        return (
            "WITH matched AS MATERIALIZED ("
            f"  SELECT t.session_id AS sid, {carry} AS carry, {anchor_cols} "
            f"  FROM {source} WHERE {where}), "
            "page AS ("
            "  SELECT sid, carry, aid, ats FROM matched WHERE aid IS NOT NULL "
            "  ORDER BY ats DESC, sid DESC LIMIT ? OFFSET ?) "
            "SELECT page.sid, cm.uuid, page.ats, cm.cwd, cm.msg_id, cm.req_id, "
            "       page.carry "
            "FROM page CROSS JOIN conversation_messages cm ON cm.id = page.aid "
            "ORDER BY page.ats DESC, page.sid DESC")

    if fts_available:
        # matched titles: rowid → session_id; only anchorable sessions survive
        # (P2-9). #1036: the page selects the title rowid and the snippet comes
        # from the collision-checked extraction, inside the same read snapshot
        # as the count and the page.
        fts_q = _fts_query(q, prefix_last=True)
        source = ("conversation_title_fts f "
                  "JOIN conversation_ai_titles t ON t.rowid = f.rowid")
        where = f"f.conversation_title_fts MATCH ?{fpred}"
        with _read_snapshot(conn):
            total = conn.execute(
                f"SELECT COUNT(*) FROM {source} WHERE {where}{anchorable}",
                (fts_q, *fargs)).fetchone()[0]
            page = conn.execute(
                page_sql(source, where, "t.rowid"),
                (fts_q, *fargs, limit, offset)).fetchall()
            snips = (_extract_fts_snippets(
                conn, fts_table="conversation_title_fts",
                content_table="conversation_ai_titles", content_rowid="rowid",
                source_col="ai_title", col=0, match_expr=fts_q,
                rowids=[r[6] for r in page]) if page else {})
        hits = []
        for (sid, auuid, ats, acwd, amid, arqd, trid) in page:
            snip, parts = snips.get(trid, (None, []))
            hits.append(_row_to_hit(auuid, sid, ats, acwd, snip, amid, arqd,
                                    match_kinds=["title"], snippet_parts=parts))
        return {"query": q, "mode": "fts",
                "hits": _attach_search_meta(conn, hits),
                "total": total}
    like = _like_pattern(q)
    source = "conversation_ai_titles t"
    where = f"t.ai_title LIKE ? ESCAPE '\\'{fpred}"
    # #1093: the count and the page describe one state of the store.
    with _read_snapshot(conn):
        total = conn.execute(
            f"SELECT COUNT(*) FROM {source} WHERE {where}{anchorable}",
            (like, *fargs)).fetchone()[0]
        rows = conn.execute(
            page_sql(source, where, "t.ai_title"),
            (like, *fargs, limit, offset)).fetchall()

    hits = [_row_to_hit(auuid, sid, ats, acwd, snip, amid, arqd,
                        match_kinds=["title"])
            for (sid, auuid, ats, acwd, amid, arqd, snip) in rows]
    return {"query": q, "mode": "like",
            "hits": _attach_search_meta(conn, hits),
            "total": total}


def _search_files(conn, q, limit, offset, filt_sql="", filt_params=()):
    """#217 S2 / I-3: ``kind=files`` cross-session search over the write-class
    file-touch axis (``conversation_file_touches``). Emits one hit per DISTINCT
    ``(session_id, file_path)``, anchored to that group's MOST-RECENT touch
    (``MAX(message_id)`` → that message's ``(uuid, ts, cwd, msg_id, req_id)``),
    ``match_kinds:["file"]``, snippet = the file path. ``total`` = the distinct
    ``(session_id, file_path)`` count.

    Match shape (#223): the query binds a SUBSTRING pattern (``%`` + escaped(q)
    + ``%``) into ``file_path LIKE ? ESCAPE '\\'`` for EVERY query — a bare
    basename, a mid-path fragment, or a leading-separator path all match. This
    is a deliberate full SCAN over the modest ``conversation_file_touches``
    table (a leading wildcard can never use ``idx_file_touches_path``),
    consistent with how the content facets match; it replaces the former
    prefix/separator special-case so a basename like ``package.json`` is
    findable. ``LIKE`` stays case-insensitive (ASCII), matching the NOCASE path
    index collation even though the index no longer drives a prefix probe.

    Filtered-search: the ``filt_sql`` session-scope restriction is a post-match
    ``ft.session_id IN (<subquery>)`` (the same as the message kinds) — there is NO
    dedicated session index (the filter is a small IN over the already-narrowed
    match set, so a ``session_id`` btree earned nothing; dropped per review Minor #2).
    """
    pat = _like_pattern(q)
    fpred = _session_filter_pred("ft.session_id", filt_sql)
    fargs = tuple(filt_params)

    # The anchor per (session_id, file_path) group is its MAX(message_id). Compute
    # the groups (filtered + matched), then join to conversation_messages on the
    # anchor id for the turn's render/cost metadata.
    #
    # P2-9 (#219 S2.1): the COUNT INNER-JOINs the SAME anchor the page joins, so a
    # group whose MAX(message_id) anchor is absent from conversation_messages is
    # excluded from BOTH (never a lying count where total > page-reachable). Inert
    # in a quiescent cache (touches are deleted with their message), but it keeps
    # `total` provably equal to the page-reachable set — matching `_search_title`.
    total = conn.execute(
        "WITH g AS ("
        "  SELECT ft.session_id AS sid, ft.file_path AS fp, "
        "         MAX(ft.message_id) AS aid "
        "  FROM conversation_file_touches ft "
        f"  WHERE ft.file_path LIKE ? ESCAPE '\\'{fpred} "
        "  GROUP BY ft.session_id, ft.file_path) "
        "SELECT COUNT(*) FROM g JOIN conversation_messages cm ON cm.id = g.aid",
        (pat, *fargs)).fetchone()[0]
    rows = conn.execute(
        "WITH g AS ("
        "  SELECT ft.session_id AS sid, ft.file_path AS fp, "
        "         MAX(ft.message_id) AS aid "
        "  FROM conversation_file_touches ft "
        f"  WHERE ft.file_path LIKE ? ESCAPE '\\'{fpred} "
        "  GROUP BY ft.session_id, ft.file_path) "
        "SELECT g.sid, g.fp, cm.uuid, cm.timestamp_utc, cm.cwd, "
        "       cm.msg_id, cm.req_id "
        "FROM g JOIN conversation_messages cm ON cm.id = g.aid "
        "ORDER BY cm.timestamp_utc DESC, g.sid DESC, g.fp DESC "
        "LIMIT ? OFFSET ?",
        (pat, *fargs, limit, offset)).fetchall()

    hits = [_row_to_hit(uuid_, sid, ts, cwd, fp, mid, rqd, match_kinds=["file"])
            for (sid, fp, uuid_, ts, cwd, mid, rqd) in rows]
    return {"query": q, "mode": "like",
            "hits": _attach_search_meta(conn, hits),
            "total": total}


def _like_badges(conn, like, groups):
    """{(sid, uuid) -> sorted [badges]} via per-column LIKE probes across all
    physical rows of each page group (LIKE degraded mode; spec F7)."""
    if not groups:
        return {}
    out = {g: [] for g in groups}
    # #1068 D1: key the groups on the unscoped base rows (``p``, ids only)
    # and join the scoped view by primary key, as _all_matched_rids_by_group
    # does; on the scoped view itself the planner walks the account's whole
    # idx_conv_messages_account_session range (measured 142 s per column on a
    # 1.6M-message account).
    ph = " OR ".join("(p.session_id=? AND p.uuid=?)" for _ in groups)
    flat = [v for g in groups for v in g]
    for col, label in _KIND_PROBE_COLUMNS:
        rows = conn.execute(
            "SELECT DISTINCT cm.session_id, cm.uuid "
            "FROM main.conversation_messages p "
            "CROSS JOIN conversation_messages cm ON cm.id = p.id "
            f"WHERE cm.{col} LIKE ? ESCAPE '\\' AND cm.{col} != '' AND ({ph})",
            (like, *flat)).fetchall()
        for sid, uuid in rows:
            if (sid, uuid) in out:
                out[(sid, uuid)].append(label)
    return {g: sorted(v) for g, v in out.items()}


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


def find_in_conversation(conn, session_id, query, *, kind="all",
                         fts_available=None, cap=_FIND_ANCHOR_CAP,
                         regex=False, case=False):
    """Document-ordered rendered-turn anchors for in-conversation find (#177 S6).

    Anchor identity is rendered-turn identity (spec F1): the FTS/LIKE match for
    the session yields physical-row uuids, then ``_assemble_session`` (the S5
    outline precedent — 1:1 grouping parity by construction) maps each matched
    row onto its rendered item via ``member_uuids``. Matched rows folding into
    the same item (assistant fragments, owned tool results, skill bodies)
    collapse to ONE anchor whose ``match_kinds`` aggregates across its matched
    members; document order = assembly order (bm25 unused here). ``total`` counts
    rendered-turn anchors PRE-cap; the list caps at ``cap`` with
    ``anchors_truncated``. Returns None for an unknown session; an unknown
    ``kind`` raises ValueError (route → 400). Empty/whitespace query → empty;
    prose-only depth + tools/thinking kinds → empty (the split index is pending).

    P1-1: validates against ``_FIND_KINDS`` (NOT ``_SEARCH_KINDS``), so the
    cross-session-only ``title``/``files`` kinds raise ValueError here (the route
    → 400) rather than reaching ``_FIND_KIND_COLUMNS[kind]`` and KeyError → 500.

    #217 S4 / I-1.1 — ``regex`` / ``case``: when either is set the FTS/LIKE fast
    path is bypassed for a **physical-row Python scan** of ``conversation_messages``
    (Codex P0 — *not* the rendered ``_assemble_session`` items, which drop the
    ``search_tool``/``search_thinking`` corpus). The scan reuses the SAME column
    derivation the FTS path matches on (``_find_kind_columns(kind, "full")`` +
    ``_KIND_ENTRY_TYPE``) and produces the SAME ``{uuid -> labels}`` map, then
    feeds the SAME assembly-to-anchor loop, so anchors / ordering / member_uuids /
    match_kinds / the cap are byte-identical to the FTS path — only the matcher
    differs. ``case`` only → case-sensitive substring (``mode == "like"``);
    ``regex`` → per-row ``re.search`` compiled once (``re.IGNORECASE`` unless
    ``case``; ``mode == "regex"``). Because the scan reads the full corpus
    columns, ``search_depth == "full"`` — regex/case is NOT gated by the
    prose-only split-index window. The scan is bounded by ``_FIND_REGEX_MAX_LEN``
    (query/pattern length) and ``_FIND_SCAN_TEXT_CAP`` (per-row scanned text).
    Default ``regex=False, case=False`` leaves every existing response
    byte-stable (the ``_find_matched_rows`` path is untouched)."""
    if kind not in _FIND_KINDS:
        raise ValueError(f"unknown kind: {kind}")
    # Cheap existence probe (one indexed SELECT) BEFORE the full assembly, so an
    # empty/prose-only-blocked query opening the find bar pays nothing — yet the
    # unknown-session → None contract (the route's 404) is preserved, including
    # for an empty query (assembly used to run first and gave the same answer).
    if conn.execute(
            "SELECT 1 FROM conversation_messages WHERE session_id=? LIMIT 1",
            (session_id,)).fetchone() is None:
        return None
    depth = _search_depth(conn)
    if fts_available is None:
        fts_available = not _fts_flag_unavailable(conn)
    q = (query or "").strip()
    # #217 S4 / I-1.1: a regex/case request scans the full corpus columns, so it
    # reports search_depth "full" regardless of the prose-only split-index state,
    # and is never blocked by it (the scan reads the base table, not the FTS).
    scan = bool(regex or case)
    eff_depth = "full" if scan else depth
    base = {"total": 0, "anchors": [], "anchors_truncated": False,
            "search_depth": eff_depth, "kind": kind,
            "mode": ("regex" if regex else "like") if scan
                    else ("fts" if fts_available else "like")}
    if not q:
        return base
    if scan:
        # Bound the scan (Codex P2): reject an over-long pattern/query outright
        # rather than risk a catastrophic-backtracking regex over the corpus.
        if len(q) > _FIND_REGEX_MAX_LEN:
            return base
        mode = "regex" if regex else "like"
        matched = _find_matched_scan(conn, session_id, q, kind, regex, case)
    else:
        if depth == "prose-only" and kind in ("tools", "thinking"):
            return base
        # U2 (#217 S1): run the match probe BEFORE assembly so a non-empty query
        # that matches ZERO rows in this session returns early — skipping the full
        # `_assemble_session` walk a no-result find used to pay. The two functions
        # are independent (neither consumes the other's output); a non-empty match
        # still assembles, since the uuid → member_uuids anchor mapping needs the
        # items. `mode` is taken from the match probe (it may fall through to LIKE
        # on an FTS error) so the empty-match base carries the actually-used mode,
        # not the `fts_available` default — byte-identical to the prior
        # post-assembly answer.
        mode, matched = _find_matched_rows(
            conn, session_id, q, kind, depth, fts_available)
    if not matched:
        return {**base, "mode": mode}
    asm = _assemble_session_memoized(conn, session_id)
    if asm is None:
        return None
    anchors = _find_anchors_from_matched(asm, matched)
    total = len(anchors)
    return {**base, "mode": mode, "total": total,
            "anchors": anchors[:cap], "anchors_truncated": total > cap}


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


def _find_matched_scan(conn, session_id, q, kind, regex, case):
    """({uuid -> {labels}}) for a regex/case PHYSICAL-ROW scan (Codex P0). Reads
    the same corpus columns the FTS path matches on (``_find_kind_columns(kind,
    "full")``) over the base ``conversation_messages`` rows — NOT the rendered
    ``_assemble_session`` items, which drop the ``search_tool``/``search_thinking``
    columns. Honors ``_KIND_ENTRY_TYPE`` exactly like ``_find_matched_like``.
    Each scanned value is clipped to ``_FIND_SCAN_TEXT_CAP`` before the predicate
    so one huge tool result can't pin the regex engine.

    Precondition: ``regex or case``. ``find_in_conversation`` only enters the
    physical-row scan when ``scan = bool(regex or case)`` (#217 S4 / I-1.1), so a
    plain case-insensitive-substring scan is never requested here — the FTS/LIKE
    path (``_find_matched_rows``) owns that case. The two regex/case predicates
    below are therefore exhaustive; the assert documents (and enforces) that
    rather than carrying an unreachable third branch."""
    assert regex or case, "_find_matched_scan requires regex or case"
    cols = _find_kind_columns(kind, "full")
    if not cols:
        return {}
    et = _KIND_ENTRY_TYPE.get(kind)
    et_pred = " AND entry_type = ?" if et is not None else ""
    et_args = (et,) if et is not None else ()
    if regex:
        rx = re.compile(q, 0 if case else re.IGNORECASE)
        pred = lambda text: rx.search(text) is not None
    else:  # case-sensitive substring (case=True, regex=False)
        pred = lambda text: q in text
    out = {}
    col_list = ", ".join(c for c, _ in cols)
    rows = conn.execute(
        f"SELECT uuid, {col_list} FROM conversation_messages "
        f"WHERE session_id = ?{et_pred}",
        (session_id, *et_args)).fetchall()
    for row in rows:
        u = row[0]
        for idx, (_col, label) in enumerate(cols):
            val = row[idx + 1]
            if not val:
                continue
            if pred(val[:_FIND_SCAN_TEXT_CAP]):
                out.setdefault(u, set()).add(label)
    return out


def _find_matched_rows(conn, session_id, q, kind, depth, fts_available):
    """({mode}, {uuid -> {labels}}) for one session. Runs a column-scoped MATCH
    (or LIKE) per relevant column and tags each matched row's uuid with that
    column's label. Prose-only depth uses the legacy single-column FTS (the
    split columns aren't indexed yet) for prose-bearing kinds."""
    if fts_available:
        try:
            return "fts", _find_matched_fts(conn, session_id, q, kind, depth)
        except sqlite3.OperationalError:
            pass   # corrupt/missing FTS → fall through to LIKE
    return "like", _find_matched_like(conn, session_id, q, kind, depth)


def _find_kind_columns(kind, depth):
    """The (column, label) probes the find match runs for this (kind, depth).
    Prose-only depth has only the legacy prose column indexed, so the split
    tool/thinking columns drop out (a prose-bearing kind keeps its prose probe;
    tools/thinking yield nothing). Shared by _find_matched_fts / _find_matched_like
    so the two paths can never disagree on which columns a kind probes."""
    if depth == "prose-only":
        return (("text", "prose"),) if kind in ("all", "prompts", "assistant") else ()
    return _FIND_KIND_COLUMNS[kind]


def _find_matched_fts(conn, session_id, q, kind, depth):
    fts_q = _fts_query(q, prefix_last=True)
    # entry_type predicate + the prose-only legacy MATCH shape are loop-invariant
    # — compute once. Legacy single-column FTS indexes prose only, so it MATCHes
    # the bare term (no column filter); full mode wraps each column.
    et = _KIND_ENTRY_TYPE.get(kind)
    et_pred = " AND cm.entry_type = ?" if et is not None else ""
    et_args = (et,) if et is not None else ()
    legacy = depth == "prose-only"
    out = {}
    for col, label in _find_kind_columns(kind, depth):
        match_expr = fts_q if legacy else f"{{{col}}}: ({fts_q})"
        rows = conn.execute(
            "SELECT cm.uuid FROM conversation_fts "
            "JOIN conversation_messages cm ON cm.id = conversation_fts.rowid "
            f"WHERE conversation_fts MATCH ? AND cm.session_id = ?{et_pred}",
            (match_expr, session_id, *et_args)).fetchall()
        for (u,) in rows:
            out.setdefault(u, set()).add(label)
    return out


def _find_matched_like(conn, session_id, q, kind, depth):
    like = _like_pattern(q)
    et = _KIND_ENTRY_TYPE.get(kind)
    et_pred = " AND entry_type = ?" if et is not None else ""
    et_args = (et,) if et is not None else ()
    out = {}
    for col, label in _find_kind_columns(kind, depth):
        rows = conn.execute(
            f"SELECT uuid FROM conversation_messages "
            f"WHERE session_id = ? AND {col} LIKE ? ESCAPE '\\' "
            f"AND {col} != ''{et_pred}",
            (session_id, like, *et_args)).fetchall()
        for (u,) in rows:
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
# /api/conversation/<sid>/payload route. The cache stores only CAPPED tool text
# (result clipped to _TOOL_RESULT_CAP, input leaves clipped to _INPUT_LEAF_CAP),
# so the full body is re-derived from the source JSONL line here — the cache at
# rest never grows. Pure (sqlite3.Connection + filesystem); no clock/network.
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


# Cheap SQL prefilters for the two block shapes the background scan cares about.
# Both are literal substrings of what must be present, so they can only
# over-select — a false negative would break the fail-closed guarantee by hiding
# a second claimant of the same task id.
_BG_PLACEHOLDER_PROBE = "is still running after "
_BG_TASK_ID_PROBE = '"task_id":'


def _scan_background_session(conn, session_id):
    """``(placeholders, notifications, {id(notification): (source_path, offset)})``
    over one session's LOGICAL messages.

    Reproduces ``_assemble_session``'s view rather than approximating it: the
    physical rows are deduped by uuid keeping the earliest ``(timestamp_utc,
    id)``, exactly as assembly does, so the full-payload path and the rendered
    card can never disagree about which notification won. The canonical-row
    decision is made over the WHOLE session (an id/uuid-only read) before the
    content prefilter is applied — deciding it inside the prefiltered set would
    let a later physical row become canonical for a uuid whose earliest row
    assembly actually chose."""
    canonical = {}
    for rid, uuid in conn.execute(
        "SELECT id, uuid FROM conversation_messages WHERE session_id=? "
        "ORDER BY timestamp_utc, id", (session_id,)
    ):
        if uuid not in canonical:
            canonical[uuid] = rid
    keep = set(canonical.values())

    placeholders, notifications, loc_by_notif = [], [], {}
    for rid, source_path, byte_offset, entry_type, timestamp, blocks_json in conn.execute(
        "SELECT id, source_path, byte_offset, entry_type, timestamp_utc, blocks_json "
        "FROM conversation_messages WHERE session_id=? "
        "AND (instr(blocks_json, ?) > 0 OR instr(blocks_json, ?) > 0) "
        "ORDER BY timestamp_utc, id",
        (session_id, _BG_PLACEHOLDER_PROBE, _BG_TASK_ID_PROBE)
    ):
        if rid not in keep:
            continue
        try:
            blocks = _json.loads(blocks_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(blocks, list):
            continue
        placeholders.extend(_bg_placeholder_claims(blocks))
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("kind") == "tool_result":
                continue
            n = _eligible_bg_notification(entry_type, timestamp, b)
            if n is not None:
                notifications.append(n)
                loc_by_notif[id(n)] = (source_path, byte_offset)
    return placeholders, notifications, loc_by_notif


def locate_result_payload(conn, session_id, tool_use_id):
    """``(mode, location)`` for a PUBLIC ``which='result'`` request.

    ``mode`` is one of:

    - ``'result'`` — an ordinary tool_result; ``location`` is
      ``locate_tool_payload(..., 'result')`` (``None`` for an unknown id -> 404).
    - ``'background_result'`` — the id is a backgrounded-MCP placeholder whose
      completion notification resolves unambiguously; ``location`` is a THREE
      -tuple ``(source_path, byte_offset, task_id)`` addressing the
      NOTIFICATION's JSONL line. The task id rides along because the re-read at
      that offset must prove it landed on THIS task's notification.
    - ``'background_gone'`` — a KNOWN background placeholder whose notification
      cannot be resolved (deleted, rotated, still running, or ambiguous). The
      handler maps this to 410, distinct from the 404 an unknown id returns.

    ``background_result`` is INTERNAL: the response ``read_full_payload`` builds
    keeps the public ``which: "result"`` discriminant, so neither the client
    contract nor the endpoint's accepted input surface changes."""
    has_background_placeholder = conn.execute(
        "SELECT 1 FROM conversation_messages WHERE session_id=? "
        "AND instr(blocks_json, ?) > 0 LIMIT 1",
        (session_id, _BG_PLACEHOLDER_PROBE),
    ).fetchone()
    if has_background_placeholder is None:
        return ("result", locate_tool_payload(conn, session_id, tool_use_id,
                                              "result"))
    placeholders, notifications, loc_by_notif = _scan_background_session(
        conn, session_id)
    if not any(tuid == tool_use_id for tuid, _task_id in placeholders):
        return ("result", locate_tool_payload(conn, session_id, tool_use_id,
                                              "result"))
    # The SAME fail-closed rule assembly applied — called, never re-derived — so
    # a card showing the placeholder can't load somebody else's full response.
    n = _bg.select_background_joins(placeholders, notifications).get(tool_use_id)
    if n is None:
        return ("background_gone", None)
    return ("background_result", loc_by_notif[id(n)] + (n.task_id,))


def read_located_payload(loc, tool_use_id, which):
    """``read_full_payload`` for a location a locator produced.

    The ``background_result`` location is a 3-tuple whose third element is the
    task id the re-read line must carry; every other mode is a plain
    ``(source_path, byte_offset)``. Unpacking lives here so both payload routes
    stay one call and neither can forget the identity check."""
    return read_full_payload(
        loc[0], loc[1], tool_use_id, which,
        expected_task_id=(loc[2] if len(loc) > 2 else None))


def locate_tool_payload(conn, session_id, tool_use_id, which):
    """``(source_path, byte_offset)`` for the JSONL line holding the tool_use
    (``which='input'``) or tool_result (``which='result'``) carrying this
    ``tool_use_id`` in this session, else ``None``.

    ``which='background_result'`` is the internal backgrounded-MCP mode: it
    resolves the placeholder for ``tool_use_id``, reads its task id, and
    addresses the winning NOTIFICATION row instead — returning the 3-tuple
    ``(source_path, byte_offset, task_id)`` that mode carries (see
    ``locate_result_payload``).

    The prefilter uses ``instr(blocks_json, ?) > 0`` — NOT ``LIKE`` (Codex P1.4):
    tool_use_ids contain ``_`` (e.g. ``toolu_01SEQ…``), which ``LIKE`` treats as a
    single-char wildcard, so a near-miss id would false-match. ``instr`` is a
    literal substring test. It is also NOT a ``≤2 rows`` situation — the DB holds
    duplicate physical rows for one logical message (``get_conversation`` dedups
    by uuid) — so every candidate is parsed and EXACT-matched on the block id
    (``tool_use.id`` for input / ``tool_result.tool_use_id`` for result), under the
    same deterministic ``ORDER BY timestamp_utc, id`` as ``get_conversation``. The
    SELECT runs here (not via ``get_conversation``) because that reader omits
    ``byte_offset`` (Codex P2.5)."""
    if which == "background_result":
        mode, loc = locate_result_payload(conn, session_id, tool_use_id)
        return loc if mode == "background_result" else None
    rows = conn.execute(
        "SELECT source_path, byte_offset, blocks_json FROM conversation_messages "
        "WHERE session_id=? AND instr(blocks_json, ?) > 0 "
        "ORDER BY timestamp_utc, id", (session_id, tool_use_id)).fetchall()
    for source_path, byte_offset, blocks_json in rows:
        try:
            blocks = _json.loads(blocks_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(blocks, list):
            continue
        for b in blocks:
            if not isinstance(b, dict):
                continue
            k = b.get("kind")
            if which == "input" and k == "tool_use" and b.get("id") == tool_use_id:
                return source_path, byte_offset
            if which == "result" and k == "tool_result" and b.get("tool_use_id") == tool_use_id:
                return source_path, byte_offset
    return None


def read_full_payload(source_path, byte_offset, tool_use_id, which, *,
                      expected_task_id=None):
    """Re-read the raw JSONL line at ``(source_path, byte_offset)`` and return the
    FULL (un-capped) payload for ``tool_use_id``:

    - ``which='input'`` -> ``{"which":"input", "tool_use_id", "input", "full_length",
      "truncated"}`` — the matching tool_use block's complete ``input`` dict, so the
      DiffCard can pull old/new strings straight into computeDiff.
    - ``which='result'`` -> ``{"which":"result", "tool_use_id", "text", "full_length",
      "truncated", "is_error", [stderr]}`` — the full ``_stringify(content)`` plus,
      for Bash, the full ``toolUseResult.stderr``.

    ``None`` when the source is gone / the line is unparseable (rotated or deleted
    JSONL — the documented 410 path) or the id is no longer present in that line.
    ``full_length``/``truncated`` describe the payload against ``_FULL_PAYLOAD_CEILING``
    — honoring #178's "un-capped" spirit for real payloads while bounding the
    degenerate multi-MB case.

    ``expected_task_id`` is REQUIRED by ``which='background_result'`` and ignored
    otherwise. That line carries no ``tool_use_id`` to match on, so the task id is
    the only identity it has: without the check, a rotated file whose stored
    offset now lands on a DIFFERENT task-notification would serve a foreign
    result under this call's id. A MISMATCH -> ``None`` (the 410 path), the same
    fail-closed shape the ``result``/``input`` branches get from their exact id
    match. An ABSENT one is different in kind: it is a wiring mistake, not a
    rotation, and it would fail closed for EVERY recovered background result
    while being indistinguishable in a log from the genuine article — so it
    raises ``TypeError`` instead of degrading silently."""
    if which == "background_result" and not expected_task_id:
        raise TypeError(
            "read_full_payload(which='background_result') requires a non-empty "
            "expected_task_id — the notification line has no tool_use_id to "
            "match on, so the task id is its only identity")
    try:
        with open(source_path, "rb") as fh:
            fh.seek(byte_offset)
            line = fh.readline()
        obj = _json.loads(line)
    except (OSError, ValueError):
        return None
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
            return None      # rotated onto a non-notification line -> 410
        if n.task_id != expected_task_id:
            # Rotated onto a DIFFERENT task's notification: well-formed, with a
            # well-formed <result>, and NOT ours. Serving it would attach a
            # foreign response to this call. (An absent id never reaches here —
            # it raised at the top as the wiring bug it is.)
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
# #177 S4: on-demand media kernel. The route re-reads the source JSONL line by
# byte_offset (the #178 mechanism), decodes the base64 of the addressed media
# ordinal, and serves the raw bytes — nothing is ever written to cache.db.
# ---------------------------------------------------------------------------
_MEDIA_LINE_CEILING = 64 * 1024 * 1024     # raw line read cap (pathological guard)
_MEDIA_PAYLOAD_CEILING = 20 * 1024 * 1024  # decoded cap; enforced on ENCODED length
# Response Content-Type is the matched constant — never an echoed transcript string.
_MEDIA_TYPE_ALLOWLIST = {
    "image/png": "image/png", "image/jpeg": "image/jpeg",
    "image/gif": "image/gif", "image/webp": "image/webp",
    "application/pdf": "application/pdf",
}


def locate_media(conn, session_id, *, tool_use_id=None, uuid=None, index=0):
    """``(source_path, byte_offset)`` for the row whose stored placeholder
    carries media ordinal ``index`` — tool_use_id mode reads tool_result
    ``media[]``; uuid mode reads user-content image/document blocks. Mirrors
    locate_tool_payload: instr() prefilter (never LIKE — ids contain ``_``),
    candidates parsed + exact-matched, deterministic ORDER BY matching
    get_conversation. ``None`` -> 404. Pre-reingest rows have no placeholder
    and correctly 404 (the client renders the badge for them anyway)."""
    if tool_use_id is not None:
        rows = conn.execute(
            "SELECT source_path, byte_offset, blocks_json FROM conversation_messages "
            "WHERE session_id=? AND instr(blocks_json, ?) > 0 "
            "ORDER BY timestamp_utc, id", (session_id, tool_use_id)).fetchall()
    else:
        rows = conn.execute(
            "SELECT source_path, byte_offset, blocks_json FROM conversation_messages "
            "WHERE session_id=? AND uuid=? ORDER BY timestamp_utc, id",
            (session_id, uuid)).fetchall()
    for source_path, byte_offset, blocks_json in rows:
        try:
            blocks = _json.loads(blocks_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(blocks, list):
            continue
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if tool_use_id is not None:
                if (b.get("kind") == "tool_result"
                        and b.get("tool_use_id") == tool_use_id):
                    for m in b.get("media") or []:
                        if isinstance(m, dict) and m.get("index") == index:
                            return source_path, byte_offset
            elif (b.get("kind") in ("image", "document")
                    and b.get("index") == index):
                return source_path, byte_offset
    return None


def read_media_bytes(source_path, byte_offset, *, tool_use_id=None, uuid=None,
                     index=0):
    """Re-read the source line and return ``("ok", media_type, raw_bytes)`` for
    media ordinal ``index``, else ``("unsupported"|"too_large"|"gone", None,
    None)`` (-> 404 / 413 / 410). The decoded cap is enforced as an
    ENCODED-length precheck — never decode-then-measure (Codex F4); decode is
    strict (validate=True; binascii.Error subclasses ValueError). The media
    walk IS iter_media_items — the same generator the ingest placeholders used,
    so ordinals cannot drift (spec §4.1 chokepoint)."""
    try:
        with open(source_path, "rb") as fh:
            fh.seek(byte_offset)
            line = fh.readline(_MEDIA_LINE_CEILING + 1)
        if len(line) > _MEDIA_LINE_CEILING:
            return ("too_large", None, None)
        obj = _json.loads(line)
    except (OSError, ValueError):
        return ("gone", None, None)
    if not isinstance(obj, dict):
        return ("gone", None, None)
    content = (obj.get("message") or {}).get("content")
    if not isinstance(content, list):
        return ("gone", None, None)
    if tool_use_id is not None:
        target = None
        for b in content:
            if (isinstance(b, dict) and b.get("type") == "tool_result"
                    and b.get("tool_use_id") == tool_use_id):
                target = b.get("content")
                break
        if target is None:
            return ("gone", None, None)
    else:
        target = content
    item = None
    for idx, m in iter_media_items(target):
        if idx == index:
            item = m
            break
    if item is None:
        return ("gone", None, None)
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
