"""#294 S6 — Codex conversation query kernels (detail, outline, browse, search).

Builds on the pure normalization kernel ``_lib_codex_conversation`` (mirror
pairing, canonical item grouping, title derivation) to assemble the read-side
neutral envelopes S7 wires to routes. Every public function returns a complete
``status``-tagged envelope per the §5.6 per-kernel status matrix.

Reads only (no ingest, no config reads). ``effective_speed`` is an explicit
kernel parameter — pricing edits and the fast-tier multiplier are resolved by
the caller at its I/O boundary, never here (§5.4).

Public names imported verbatim by the S7 dispatch layer — do not rename:
``codex_item_key``,
``get_codex_conversation``, ``get_codex_conversation_outline``,
``list_codex_conversations``, ``list_codex_conversation_facets``,
``search_codex_conversations``,
``CODEX_SEARCH_KINDS``.
"""
from __future__ import annotations

import base64
import binascii
import collections
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from collections import deque
from types import MappingProxyType
from typing import Any, NamedTuple

import _lib_codex_conversation as kern
import _lib_codex_rollout_container as _rc
import _lib_codex_landmarks as landmarks
import _lib_codex_segments as segkern
from _lib_codex_find_text import (
    CODEX_FIND_TEXT_VERSION,
    ProjectedLeaf,
    RenderLeaf,
    iter_literal_ranges,
    iter_regex_ranges,
    literal_ranges,
    project_context,
    project_markdown,
    project_plain,
    regex_ranges,
    slice_range_to_leaves,
)
from _lib_codex_metadata import (
    codex_metadata_is_malformed,
    decode_codex_project_metadata,
    derive_codex_git_branch,
)
from _lib_codex_title_clean import clean_codex_title
from _lib_conversation import _strip_ansi
from _lib_conversation_query import (
    _FULL_PAYLOAD_CEILING, _first_nonblank_line, _parse_outline_ts,
    plain_snippet_parts)
from _lib_pricing import (
    _calculate_codex_entry_cost,
    codex_entry_speed,
    codex_pricing_identity,
    current_pricing_snapshot,
)
from _lib_retained_size import retained_size_bytes

# ── constants ────────────────────────────────────────────────────────────────


# Domain separations for the opaque item-key encoding (§5.2). The source-path
# fingerprint is a domain-separated hash, NEVER a raw path (privacy-safe).
CODEX_ITEM_KEY_DOMAIN = b"cctally-codex-item-key-v1\0"
CODEX_ITEM_PATH_DOMAIN = b"cctally-codex-item-path-v1\0"
# S7 §3.4: opaque payload-block anchor over a tool_call row's row-class identity.
# Same domain-separated hash family as codex_item_key's row class, distinct domain.
CODEX_BLOCK_KEY_DOMAIN = b"cctally-codex-block-key-v1\0"

CODEX_SEARCH_KINDS = ("all", "prompts", "assistant", "tools", "thinking", "title", "files")

# In-conversation find taxonomy (S7 §3.1) — byte-equal to the Claude _FIND_KINDS
# tuple (no title/files: those are cross-conversation search axes only).
CODEX_FIND_KINDS = ("all", "prompts", "assistant", "tools", "thinking")

_SEARCH_BADGE = {
    "user": "prompt",
    "assistant": "assistant",
    "reasoning": "thinking",
    "tool_call": "tools",
    "tool_output": "tools",
    "event": "event",
    "meta": "context",
}

_META_LABEL_TEXT = {
    "agents": "Project instructions",
    "context_bundle": "Session context",
    "delegation": "Delegation context",
    "environment": "Environment context",
    "heartbeat": "Harness heartbeat",
    "instructions": "User instructions",
    "memory": "Memory context",
    "mode": "Agent mode",
    "model_switch": "Model switch",
    "permissions": "Permissions",
    "plugins": "Available plugins",
    "role": "Harness role",
    "skill": "Skill context",
}


# ── authority probe (§3.5) ────────────────────────────────────────────────────


# ── item key (§5.2) ───────────────────────────────────────────────────────────


def _source_path_fingerprint(source_path: str | None) -> str:
    """Domain-separated hash of a source path — never the raw path (§5.2)."""
    return hashlib.sha256(
        CODEX_ITEM_PATH_DOMAIN + (source_path or "").encode("utf-8")
    ).hexdigest()[:16]


def codex_item_key(
    conversation_key: str,
    *,
    klass: str,
    turn_id: str | None,
    source_path: str | None,
    line_offset: int | None,
    content_digest: str | None,
) -> str:
    """Opaque, qualified, ordinal-free item anchor (§5.2).

    Response items key on durable native-turn identity ``(conversation_key,
    "turn", turn_id)`` — same-turn content replacement keeps the key. Prompt /
    event / unturned items key on the canonical member's stable physical
    identity + content: ``(conversation_key, "row", fingerprint(source_path),
    line_offset, content_digest)`` — no population-relative ordinals, so
    deleting an earlier duplicate or an out-of-order multi-file append never
    moves an existing key, and a same-offset content replacement changes it.

    Segments 1..N of a split turn use a third shape, ``(conversation_key, "seg",
    fingerprint(source_path), line_offset, content_digest)``, computed from the
    segment's anchor row (#463 S1). ``turn_id`` is deliberately NOT an input:
    hashing the row alone is ordinal-free, so the key never changes while that
    row's content stays at the same offset. Segment 0 does NOT take this shape —
    it inherits its turn's ``"response"`` key unchanged, which is why every deep
    link, permalink, bookmark, reading position and outline entry issued before
    segmentation still resolves to the head of its turn by construction, with no
    alias table and no migration.

    The ``"seg"`` domain separator is what keeps a segment key from colliding
    with the ``"row"`` key of the same anchor row.
    """
    if klass == "response":
        parts = ("turn", conversation_key or "", turn_id or "")
    elif klass == "segment":
        parts = (
            "seg",
            conversation_key or "",
            _source_path_fingerprint(source_path),
            "" if line_offset is None else str(line_offset),
            content_digest or "",
        )
    else:
        parts = (
            "row",
            conversation_key or "",
            _source_path_fingerprint(source_path),
            "" if line_offset is None else str(line_offset),
            content_digest or "",
        )
    raw = "\x00".join(parts).encode("utf-8")
    return "civ1_" + hashlib.sha256(CODEX_ITEM_KEY_DOMAIN + raw).hexdigest()[:40]


def _item_key_for_item(conversation_key: str, item: dict) -> str:
    if item["klass"] == "response":
        return codex_item_key(
            conversation_key, klass="response", turn_id=item["turn_id"],
            source_path=None, line_offset=None, content_digest=None)
    anchor = item["anchor_row"]
    return codex_item_key(
        conversation_key, klass=item["klass"], turn_id=item["turn_id"],
        source_path=anchor.source_path, line_offset=anchor.line_offset,
        content_digest=anchor.content_digest)


def _member_item_keys(conversation_key: str, item: dict) -> list[str]:
    """Durable aliases for logical items folded by a later contract version."""
    return [
        _item_key_for_item(conversation_key, folded)
        for folded in item.get("folded_items", [])
    ]


def codex_block_key(
    conversation_key: str,
    *,
    source_path: str | None,
    line_offset: int | None,
    content_digest: str | None,
) -> str:
    """Opaque, ordinal-free anchor over a physical row's row-class identity (§3.4).

    Carried by EVERY row-backed block since #463 S2. Stable identity and
    payload-capability are DIFFERENT properties: a prose block has a key and no
    retained payload, so a consumer must never infer payload availability from
    the presence of a key. Payload readback is unchanged and gains no surface —
    ``_locate_payload_block`` still resolves only tool_call rows and the marker
    and lifecycle event families, and refuses everything else.

    Same domain-separated hash family as ``codex_item_key``'s row class —
    ``(conversation_key, fingerprint(source_path), line_offset,
    content_digest)`` — with a DISTINCT domain, so a block key never collides
    with an item key. Stable per block, unique per physical row: a same-offset
    content replacement changes it (content_digest moves), an out-of-order
    append elsewhere leaves it (no population-relative ordinals). Segment
    boundaries never affect it, because nothing in the inputs is
    population-relative.
    """
    parts = (
        conversation_key or "",
        _source_path_fingerprint(source_path),
        "" if line_offset is None else str(line_offset),
        content_digest or "",
    )
    raw = "\x00".join(parts).encode("utf-8")
    return "cbk1_" + hashlib.sha256(CODEX_BLOCK_KEY_DOMAIN + raw).hexdigest()[:40]


def _block_key_for_row(row) -> str:
    return codex_block_key(
        row.conversation_key, source_path=row.source_path,
        line_offset=row.line_offset, content_digest=row.content_digest)


# ── row loading + display helpers ─────────────────────────────────────────────


class _Content(NamedTuple):
    """What an original says at one place."""
    row: Any
    record_type: "str | None"
    payload: "dict | None"


#: What a tool was given or gave back. It stays cut at ``CODEX_TEXT_CAP``, and
#: ``detail.truncated`` says so. Every other text is shown whole.
_TOOL_KINDS = frozenset({"tool_call", "tool_output"})


def _whole_message(parsed, ceiling: "int | None" = None):
    """The message of a record, with what ``CODEX_TEXT_CAP`` took off its text.

    Only the index needs that cap, and the record is at hand here (#1272). A
    text longer than ``ceiling`` is cut there: it keeps ``truncated``, and
    ``full_length`` says how long it is."""
    row = parsed.message
    if (row is None or parsed.event is None or row.kind in _TOOL_KINDS
            or max(len(_row_display(row)), len(row.detail_json or ""))
            < kern.CODEX_TEXT_CAP):
        return row
    detail = _parse_detail(row.detail_json)
    payload = _decode_retained_payload(parsed.event.payload_json)
    lifecycle = detail.get("lifecycle") if isinstance(detail, dict) else None
    told = {} if not isinstance(lifecycle, dict) else {
        name: kern._stringify((payload or {}).get(key)) for name, key in (
            ("message", "last_agent_message"), ("error", "error"))
        if name in lifecycle}
    if payload is None or not isinstance(detail, dict) or not (
            told or detail.get("truncated")):
        return row
    extracted = kern._extract(parsed.event.record_type, payload)
    if extracted is None:
        return row
    text = extracted.content_text
    # A lifecycle text is its message behind the name of the event.
    name_len = len(text) - len(told["message"]) if "message" in told else 0
    detail.pop("truncated", None)
    longest = max(map(len, told.values()), default=len(text))
    if ceiling is not None:
        text = text[:name_len + ceiling]
        if longest > ceiling:
            detail.update(truncated=True, full_length=longest)
    if told:
        lifecycle.update(
            (name, value[:ceiling]) for name, value in told.items())
    column = next(name for name in ("text", "search_thinking", "search_tool")
                  if getattr(row, name))
    return dataclasses.replace(
        row, **{column: text},
        detail_json=kern._canonical_json(detail) if detail else None)


def _content_of(parsed) -> _Content:
    record_type, payload = None, None
    if parsed.event is not None:
        record_type = parsed.event.record_type
        payload = _decode_retained_payload(parsed.event.payload_json)
    return _Content(_whole_message(parsed, _FULL_PAYLOAD_CEILING),
                    record_type, payload)


def _content_for_export(parsed) -> _Content:
    """An export shows the text of the message, whatever its length. Only where
    a marker was cut out of it does it need the record."""
    row = _whole_message(parsed)
    detail = _parse_detail(row.detail_json)
    if isinstance(detail, dict) and detail.get("markers"):
        return _content_of(parsed)._replace(row=row)
    return _Content(row, None, None)


def _payloads_of(content: dict) -> dict:
    return {place: (one.record_type, one.payload)
            for place, one in content.items() if one.payload is not None}


def _readable(indexed, content) -> list:
    """The indexed rows whose text could be read. A record that cannot be read
    is left out of what is shown; the response says so by its state."""
    return [row for row in indexed.rows
            if (row.source_path, row.line_offset) in content]


def _row_payload(row, payloads: dict) -> tuple[str | None, dict] | None:
    return payloads.get((row.source_path, row.line_offset))


def _decode_retained_payload(payload_json: str | None) -> dict | None:
    try:
        obj = json.loads(payload_json or "{}")
    except (json.JSONDecodeError, TypeError):
        return None
    payload = obj.get("payload") if isinstance(obj, dict) else None
    return payload if isinstance(payload, dict) else None


# The three lifecycle events that carry an outcome the §6.4 classification reads.
# A `tool_output` row is the fourth source and is selected by `kind`, not by
# event type, because it is a response item rather than an event.
_S4_OUTCOME_EVENTS = frozenset(
    {"patch_apply_end", "web_search_end", "mcp_tool_call_end"})


class _OutlineFacts(NamedTuple):
    """What the outline says about one message. The rest of a long
    conversation's text is dropped while it is read."""
    first_line: str
    detail: "str | None"        # of a harness message
    name: Any                   # of a tool call
    failed: "bool | None"
    patch_files: "list | None"
    headings: "tuple | None"


def _outline_facts(parsed) -> _OutlineFacts:
    """The facts come from the record, not from the stored card, which carries
    none of a tool's failures and counts a large diff too low."""
    row = parsed.message
    failed = files = headings = None
    is_outcome = row.kind == "tool_output" or (
        row.kind == "event" and row.event_type in _S4_OUTCOME_EVENTS)
    detail = _parse_detail(row.detail_json)
    # The same stored-detail gate `_reasoning_headings` applies, so the
    # outline's headings are the ones the reader route publishes.
    has_headings = row.kind == "reasoning" and isinstance(
        detail, dict) and isinstance(detail.get("reasoning"), dict)
    payload = (_decode_retained_payload(parsed.event.payload_json)
               if is_outcome or has_headings else None)
    if payload is None:
        pass
    elif row.kind == "tool_output":
        decoded = kern.decode_tool_output_card(payload, for_storage=False)
        if decoded is not None:
            failed = landmarks.classify_tool_failure(
                {"terminal_output": decoded[0]})
    elif row.event_type == "patch_apply_end":
        card = kern.decode_patch_event_card(payload, for_storage=False)
        if card is not None:
            failed = landmarks.classify_tool_failure({"patch": card})
        # Counted from the UNBOUNDED raw `changes`, not off the card above,
        # whose shared 16,000-character budget silently undercounts a large
        # diff (§4.5).
        files = landmarks.patch_file_touches(payload)
    elif is_outcome:
        card = kern.decode_secondary_event_card(payload)
        if card is not None:
            family = "web" if row.event_type == "web_search_end" else "mcp"
            failed = landmarks.classify_tool_failure(
                {family: {"completion": card}})
    else:
        headings = tuple(landmarks.reasoning_heading_texts(payload) or ())
    return _OutlineFacts(
        _first_nonblank_line(_strip_ansi(_row_display(row))),
        row.detail_json if row.kind == "meta" else None,
        detail.get("name") if row.kind == "tool_call" and isinstance(
            detail, dict) else None, failed, files, headings)


def _outline_row(row, facts: _OutlineFacts):
    """The indexed row with what the outline shows of its text."""
    detail = facts.detail or row.detail_json
    if facts.name:
        detail = json.dumps({**json.loads(detail or "{}"),
                             "name": facts.name})
    return dataclasses.replace(row, text=facts.first_line, detail_json=detail)


def _outline_derivation(content: dict) -> landmarks.EventDerivation:
    derivation = landmarks.EventDerivation()
    for place, facts in content.items():
        if facts.failed is not None:
            derivation.errors_by_position[place] = facts.failed
        if facts.patch_files is not None:
            derivation.patch_files_by_position[place] = facts.patch_files
        if facts.headings:
            derivation.headings_by_position[place] = facts.headings
    return derivation


def _row_display(row) -> str:
    """The row's display/search text from whichever column carries it."""
    return row.text or row.search_thinking or row.search_tool or ""


def _parse_detail(detail_json: str | None):
    if not detail_json:
        return None
    try:
        return json.loads(detail_json)
    except (json.JSONDecodeError, TypeError):
        return None


def _public_detail(detail):
    if not isinstance(detail, dict):
        return detail
    return {key: value for key, value in detail.items() if not key.startswith("_")}


def _item_kind(item: dict) -> str:
    klass = item["klass"]
    if klass == "prompt":
        return "user"
    if klass == "response":
        return "assistant"
    if klass == "event":
        return "event"
    if klass == "meta":
        return "meta"
    return item["anchor_row"].kind  # unturned: the row's own provider kind


def _item_model(item: dict) -> str | None:
    """The model a canonical tier-1 item states, or ``None`` (§4.2).

    The anchor row first, then the item's own rows in order. Reading the anchor
    row ALONE under-reported Codex model usage about sixfold: most Codex
    response items anchor on a ``reasoning`` row, which carries no model, so a
    conversation with 13 outline turns holding assistant rows and 82 assistant
    rows in total rendered ``gpt-5.6-sol x2``, and 182 of 200 Codex
    conversations in the production store reported a model total under a third
    of their turn count. §4.2 defines the counting unit as the canonical tier-1
    assistant TURN, mirroring the Claude side, whose histogram sums to exactly
    ``stats.turns.assistant``; the anchor row is one row of that turn.
    """
    anchor = item["anchor_row"].model
    if anchor:
        return anchor
    for row in item["rows"]:
        if row.model:
            return row.model
    return None


def _outline_outcome_positions(rows: list) -> set:
    """Every position whose row could carry an outcome verdict this request."""
    return {(row.source_path, row.line_offset) for row in rows
            if row.kind == "tool_output"
            or (row.kind == "event" and row.event_type in _S4_OUTCOME_EVENTS)}


def _outline_failing_calls(derivation, outcome_positions: set,
                           call_by_position: dict) -> set:
    """The calls this request found failing, charged to the call they fold into.

    Intersected with ``outcome_positions`` because ``errors_by_position`` is
    CACHED: the derivation is retained per conversation and EXTENDED on a
    growth push, so the map can hold verdicts for positions the current request
    never read, while every other consumer indexes it by a current position.
    Defensive rather than a reproduction of an observed miscount.
    """
    return {call_by_position.get(position, position)
            for position in derivation.failing_positions()
            if position in outcome_positions}


def _item_meta(item: dict) -> dict | None:
    if item["klass"] != "meta":
        return None
    detail = _parse_detail(item["anchor_row"].detail_json)
    if not isinstance(detail, dict):
        return {"meta_kind": "context", "meta_label": "role", "skill_name": None}
    meta = {
        "meta_kind": detail.get("meta_kind") or "context",
        "meta_label": detail.get("meta_label") or "role",
        "skill_name": detail.get("skill_name"),
    }
    sections = detail.get("meta_sections")
    if isinstance(sections, list) and all(isinstance(value, str) for value in sections):
        meta["meta_sections"] = sections
    return meta


def _turn_scoped_call_owner_count(rows: list) -> dict[str, int]:
    """How many ``tool_call`` rows own each call id, counted over the WHOLE turn.

    This must stay turn-scoped (#463 S1, spec section 1). Recomputing it over a
    page-local segment would make a call id that appears twice in a turn but once
    in the page look uniquely owned, and a ``tool_output`` would then fold into
    the wrong call.
    """
    counts: dict[str, int] = {}
    for row in rows:
        if row.kind == "tool_call" and row.call_id:
            counts[row.call_id] = counts.get(row.call_id, 0) + 1
    return counts


def _reasoning_headings(detail, payload, block_key: str):
    """The additive ``headings`` array for one reasoning block, or ``None``.

    #463 S2 §2.3/§2.5. Read-time decomposition of the retained payload's
    ``summary`` entries into the individual authored headings, each addressed by
    ``<block_key>#<zero-based ordinal>``. The stored projection is NOT consulted
    and NOT modified: it feeds ``_row_is_reasoning_title``, which is a
    segmentation-boundary input.

    Headings come from ``payload["summary"]`` ONLY. ``payload["content"]`` is the
    body, which stays disclosure content and is never decomposed.

    All-or-nothing. When the payload is absent, unreadable or malformed, this
    returns ``None`` and the caller omits the field entirely, so the client falls
    back to today's ``title``/``summary`` rendering. Decomposition never fails the
    request and never partially populates.

    #463 S4 — the summary parse itself moved to
    ``_lib_codex_landmarks.reasoning_heading_texts``, so the reader route here
    and the outline's landmark derivation decompose by ONE rule. This function
    keeps the two things the outline does not want: the stored-detail gate, and
    the ``<block_key>#<ordinal>`` identity, which the outline mints from its own
    block keys rather than from the reader's.
    """
    if not isinstance(detail, dict) or not isinstance(detail.get("reasoning"), dict):
        return None
    headings = landmarks.reasoning_heading_texts(payload)
    if not headings:
        return None
    return [{"key": f"{block_key}#{ordinal}", "text": text}
            for ordinal, text in enumerate(headings)]


# ── the conversation-level session index (#463 S3, spec section 3.2) ─────────
#
# Page-local adaptation cannot decide whether a session label is unique across
# the conversation or whether an opener exists, because later pages adapt
# independently and live-tail can append. So the server publishes a bounded
# conversation-scoped index and the client never computes either fact itself.
#
# 870 sessions across 223 conversations, roughly four per conversation, so this
# cap is generous. A conversation past it publishes what fits and marks itself
# truncated rather than publishing a partial map that looks complete.
_SESSION_INDEX_MAX = 64


def _build_session_index(rows) -> tuple[dict, dict[str, str]]:
    """``(envelope, ordinal_by_provider_session_id)`` over the WHOLE conversation.

    Ordinals are assigned in first-appearance order over the conversation's
    physical row order, so they are stable across pages and live-tail appends and
    no client-side uniqueness decision is made from a partial window.

    The envelope's `sessions` map is keyed by the ordinal in decimal, which is
    exactly what a `session_ref` card's `ref` carries, so the client's lookup is
    direct. Nothing in the envelope is derived from the provider's own session
    id — that token is removed rather than scrubbed (spec section 4.3).
    """
    owners: dict[str, list] = {}
    for row in rows:
        if row.kind == "tool_call" and row.call_id:
            owners.setdefault(row.call_id, []).append(row)
    ordinals: dict[str, int] = {}
    openers: dict[str, str | None] = {}
    truncated = False
    for row in rows:
        session = None
        opener_row = None
        if row.kind in ("tool_call", "tool_output") and row.detail_json:
            session = json.loads(row.detail_json).get("session")
            if session is not None and row.kind == "tool_output":
                # The opener is the CALL that owns the announcing output, not the
                # output row: a uniquely-owned output folds into its call and has
                # no block of its own, so its key would name nothing on the page.
                owning = owners.get(row.call_id or "", [])
                opener_row = owning[0] if len(owning) == 1 else row
        if session is None:
            continue
        if session not in ordinals:
            if len(ordinals) >= _SESSION_INDEX_MAX:
                truncated = True
                continue
            ordinals[session] = len(ordinals) + 1
            openers[session] = None
        if opener_row is not None and openers.get(session) is None:
            openers[session] = _block_key_for_row(opener_row)
    envelope = {
        "sessions": {
            str(ordinal): {"ordinal": ordinal,
                           "opener_block_key": openers.get(session)}
            for session, ordinal in ordinals.items()
        },
        "truncated": truncated,
    }
    return envelope, {session: str(ordinal) for session, ordinal in ordinals.items()}


def _apply_session_ordinals(card, ordinals: dict[str, str]) -> None:
    """Replace every SHELL session reference with its conversation-local ordinal.

    Fails closed: a reference the index does not know becomes ``None`` rather
    than falling back to the provider's id. `cell` scope is left alone — a cell
    id is a small per-conversation sandbox ordinal that identifies nothing
    outside the sandbox, and it is never presented as a shell session.
    """
    if not isinstance(card, dict):
        return
    if card.get("type") == "session_ref" and card.get("scope") == "shell":
        card["ref"] = ordinals.get(card.get("ref"))
        return
    if card.get("type") == "program":
        for entry in card.get("invocations") or []:
            if (isinstance(entry, dict) and entry.get("kind") == "session"
                    and entry.get("scope") == "shell"):
                entry["ref"] = ordinals.get(entry.get("ref"))


def _item_blocks_with_rows(
    item: dict, payloads: dict | None = None, *, preserve_marker_text: bool = False,
    call_owner_count: dict | None = None, decompose_headings: bool = False,
    session_ordinals: dict[str, str] | None = None,
) -> list[list]:
    """Assemble an item's blocks (the historical ``_build_item_blocks`` behaviour)
    AND expose each block's underlying rows, so the detail renderer and the payload
    locator (§3.4) share ONE folding rule. Each entry is a 3-list
    ``[block_dict, primary_row, output_row_or_None]``: a ``tool_output`` folds into
    a preceding ``tool_call`` block only when its ``call_id`` is non-empty, owned by
    exactly one tool_call, and that call was already seen (call precedes output).
    Physical order within the item is preserved.

    EVERY block backed by a physical row carries an opaque ``block_key`` (§3.4)
    since #463 S2 §1; before it, only ``tool_call`` and a few event families did.
    The far smaller payload-readable set is marked separately by
    ``payload_which``, because a stable anchor and a retained payload are
    different properties (§1.1).

    ``decompose_headings`` adds the additive ``detail.reasoning.headings`` array
    (#463 S2 §2.5). It is OFF by default and off on the export path, because
    ``legacy_export`` loads only marker-bearing payloads and populating the field
    there would force a whole-conversation payload read to fill something the
    exporter never reads."""
    payloads = payloads or {}

    def build_block(row):
        retained = _row_payload(row, payloads)
        return _build_item_row_block(
            row, retained, preserve_marker_text=preserve_marker_text,
            decompose_headings=decompose_headings, session_ordinals=session_ordinals,
        )

    return _assemble_item_blocks(
        item, build_block, call_owner_count=call_owner_count,
        payloads=payloads, attach_output=True,
    )


def _build_item_row_block(
    r, retained, *, preserve_marker_text=False, decompose_headings=False,
    session_ordinals=None,
):
    text = _row_display(r)
    stored_detail = _parse_detail(r.detail_json)
    detail = _public_detail(stored_detail)
    payload = retained[1] if retained is not None else None
    if (preserve_marker_text and isinstance(stored_detail, dict)
            and stored_detail.get("markers") and isinstance(payload, dict)):
        if retained[0] == "response_item":
            text = kern._join_content_texts(payload.get("content"))
        elif retained[0] == "event_msg":
            text = kern._stringify(payload.get("message"))
    if r.kind == "assistant":
        # #463 S3 section 5.5. Read-time detection over the row's own stored
        # text, so it reaches every historical marker with no payload load.
        # It is written to `external_call` and never to `markers`, which
        # selects export payload hydration.
        external = kern._external_call_from_text(
            text, text_cap=_FULL_PAYLOAD_CEILING)
        # Fail closed on the span: it is published as offsets into the very
        # string served as `block["text"]`, and a span that does not resolve
        # would make the client hide the wrong run of prose. `text` is the
        # same object the block below carries, including the
        # `preserve_marker_text` replacement, so the check is against what is
        # actually served rather than against what was read.
        if external is not None and kern.external_call_span_resolves(
                text, external):
            detail = dict(detail) if isinstance(detail, dict) else {}
            detail["external_call"] = external
    if r.kind == "tool_call" and isinstance(payload, dict):
        card = kern.decode_tool_call_card(payload)
        if card is None:
            card = kern.decode_secondary_tool_call_card(payload)
        if card is not None:
            _apply_session_ordinals(card, session_ordinals or {})
            detail = dict(detail) if isinstance(detail, dict) else {}
            detail["card"] = card
    output_card = (kern.decode_tool_output_card(payload)
                   if r.kind == "tool_output" and isinstance(payload, dict)
                   else None)
    if output_card is not None:
        card, text = output_card
        detail = dict(detail) if isinstance(detail, dict) else {}
        detail["card"] = card
    if r.kind == "event" and isinstance(payload, dict):
        card = kern.decode_patch_event_card(payload)
        if card is None:
            card = kern.decode_secondary_event_card(payload)
        if card is not None:
            detail = dict(detail) if isinstance(detail, dict) else {}
            detail["card"] = card
    block_key = _block_key_for_row(r)
    if decompose_headings and r.kind == "reasoning":
        headings = _reasoning_headings(detail, payload, block_key)
        if headings is not None:
            detail = dict(detail)
            detail["reasoning"] = dict(detail["reasoning"])
            detail["reasoning"]["headings"] = headings
    block = {
        "kind": r.kind, "text": text, "detail": detail,
        "call_id": r.call_id, "timestamp_utc": r.timestamp_utc,
        # #463 S2 §1 — EVERY row-backed block carries the anchor, not only
        # tool_call. `payload_which` below still marks the far smaller set
        # that is payload-readable, because those are different properties.
        "block_key": block_key,
    }
    if (r.kind == "event" and r.event_type in {
            "web_search_end", "mcp_tool_call_end", "task_started", "task_complete"}
            or isinstance(stored_detail, dict) and stored_detail.get("markers")):
        block["payload_which"] = "event"
    return block, payload


def _attach_item_output(owner, block, payload):
    detail = block["detail"]
    if isinstance(detail, dict) and isinstance(detail.get("card"), dict):
        call_card = (owner.get("detail") or {}).get("card")
        if (detail["card"].get("status") == "unknown"
                and isinstance(call_card, dict)
                and isinstance(call_card.get("status"), str)):
            detail["card"]["status"] = call_card["status"]
            detail["card"]["is_error"] = call_card["status"] in {"failed", "error"}
    owner["output"] = {"text": block["text"], "detail": detail}
    owner_card = (owner.get("detail") or {}).get("card")
    if (isinstance(owner_card, dict) and owner_card.get("type") in {"plan", "agent"}
            and isinstance(payload, dict)):
        result = kern.decode_secondary_tool_result(payload)
        if result is not None:
            owner_card["result"] = result


def _assemble_item_blocks(
    item, build_block, *, call_owner_count=None, payloads=None, attach_output=False,
):
    """Shared output and completion ownership for detail and find."""
    rows = item["rows"]
    lifecycle_positions = {
        (row.source_path, row.line_offset) for row in item.get("lifecycle_rows", [])
    }
    row_order = {(row.source_path, row.line_offset): index
                 for index, row in enumerate(rows)}
    # Turn-scoped when the caller supplies it (#463 S1 Phase C); otherwise
    # computed over this item's own rows, which is the same thing for an
    # unsegmented item.
    if call_owner_count is None:
        call_owner_count = _turn_scoped_call_owner_count(rows)
    entries: list[list] = []
    tool_entry_by_call: dict[str, int] = {}
    for r in rows:
        if (r.source_path, r.line_offset) in lifecycle_positions:
            continue
        block, payload = build_block(r)
        if (r.kind == "tool_output" and r.call_id
                and call_owner_count.get(r.call_id, 0) == 1
                and r.call_id in tool_entry_by_call):
            owner = entries[tool_entry_by_call[r.call_id]]
            if attach_output:
                _attach_item_output(owner[0], block, payload)
            owner[2] = r
            continue
        if r.kind == "tool_call":
            if r.call_id and call_owner_count.get(r.call_id, 0) == 1:
                tool_entry_by_call[r.call_id] = len(entries)
        entries.append([block, r, None])

    # A native patch completion may carry an inner call id distinct from the
    # outer custom-tool call. Correlate only on unique same-id ownership, or on
    # one strictly bracketed single-patch call (call < event < its output).
    # Anything ambiguous remains its own event card.
    patch_calls = [
        (index, call_owner_count.get(entry[1].call_id, 0))
        for index, entry in enumerate(entries)
        if entry[1].kind == "tool_call"
        and isinstance((entry[0].get("detail") or {}).get("card"), dict)
        and entry[0]["detail"]["card"].get("type") == "patch"
    ]
    matched_calls: set[int] = set()
    suppress_events: set[int] = set()
    for event_index, event_entry in enumerate(entries):
        event_block, event_row, _unused = event_entry
        event_card = (event_block.get("detail") or {}).get("card")
        if not (event_row.kind == "event" and isinstance(event_card, dict)
                and event_card.get("source") == "patch_apply_end"):
            continue
        event_key = event_block["block_key"]
        event_block["payload_which"] = "event"
        same_id = [
            index for index, owner_count in patch_calls
            if index not in matched_calls and event_row.call_id
            and owner_count == 1
            and entries[index][1].call_id == event_row.call_id
        ]
        candidates = same_id if len(same_id) == 1 else []
        if not candidates:
            event_pos = row_order[(event_row.source_path, event_row.line_offset)]
            candidates = []
            for index, _owner_count in patch_calls:
                if index in matched_calls:
                    continue
                _call_block, call_row, output_row = entries[index]
                call_pos = row_order[(call_row.source_path, call_row.line_offset)]
                output_pos = (row_order.get((output_row.source_path, output_row.line_offset))
                              if output_row is not None else None)
                if (call_row.source_path == event_row.source_path
                        and output_row is not None
                        and output_row.source_path == event_row.source_path
                        and call_pos < event_pos and output_pos is not None
                        and event_pos < output_pos):
                    candidates.append(index)
        if len(candidates) != 1:
            continue
        owner_index = candidates[0]
        owner_card = entries[owner_index][0]["detail"]["card"]
        completion = dict(event_card)
        completion["event_block_key"] = event_key
        owner_card["completion"] = completion
        matched_calls.add(owner_index)
        suppress_events.add(event_index)
    if suppress_events:
        entries = [entry for index, entry in enumerate(entries)
                   if index not in suppress_events]

    # Web/MCP completion events fold only by one exact same-turn call id. The
    # kernel already uses this proof for logical item count; repeat it here to
    # produce the additive card body while preserving payload selectors.
    calls_by_id: dict[str, list[int]] = {}
    for index, entry in enumerate(entries):
        row = entry[1]
        if row.kind == "tool_call" and row.call_id:
            calls_by_id.setdefault(row.call_id, []).append(index)
    suppress_secondary: set[int] = set()
    matched_secondary: set[int] = set()
    for event_index, event_entry in enumerate(entries):
        event_block, event_row, _unused = event_entry
        event_card = (event_block.get("detail") or {}).get("card")
        if not (event_row.kind == "event" and event_row.call_id
                and isinstance(event_card, dict)
                and event_card.get("type") in {
                    "web_search_completion", "mcp_completion"}):
            continue
        candidates = [
            index for index in calls_by_id.get(event_row.call_id, [])
            if index not in matched_secondary
            and entries[index][1].turn_id == event_row.turn_id
        ]
        if event_card.get("type") == "web_search_completion":
            candidates = [
                index for index in candidates
                if ((entries[index][0].get("detail") or {}).get("name")
                    == "web_search_call")
            ]
        if len(candidates) != 1:
            event_block["payload_which"] = "event"
            continue
        owner_index = candidates[0]
        owner_block = entries[owner_index][0]
        owner_detail = owner_block.get("detail")
        if not isinstance(owner_detail, dict):
            owner_detail = {}
            owner_block["detail"] = owner_detail
        owner_card = owner_detail.get("card")
        if event_card.get("type") == "mcp_completion":
            if not isinstance(owner_card, dict) or owner_card.get("type") != "mcp":
                owner_card = {
                    "schema_version": kern.CODEX_CARD_SCHEMA_VERSION,
                    "type": "mcp", "source": "function_call",
                    "call_status": "requested",
                    "name": owner_detail.get("name"),
                }
                owner_retained = (_row_payload(entries[owner_index][1], payloads)
                                  if payloads is not None else None)
                owner_payload = owner_retained[1] if owner_retained is not None else None
                if isinstance(owner_payload, dict) and isinstance(
                        owner_payload.get("status"), str):
                    owner_card["call_status"] = owner_payload["status"]
                owner_detail["card"] = owner_card
        if not isinstance(owner_card, dict):
            event_block["payload_which"] = "event"
            continue
        owner_card["completion"] = {
            key: value for key, value in event_card.items()
            if key not in {"schema_version", "type", "source"}
        }
        owner_card["completion"]["event_block_key"] = event_block["block_key"]
        matched_secondary.add(owner_index)
        suppress_secondary.add(event_index)
    if suppress_secondary:
        entries = [entry for index, entry in enumerate(entries)
                   if index not in suppress_secondary]
    return entries


def _build_item_blocks(
    item: dict, payloads: dict | None = None, *, preserve_marker_text: bool = False,
    call_owner_count: dict | None = None, decompose_headings: bool = False,
    session_ordinals: dict[str, str] | None = None,
) -> list[dict]:
    """Assemble an item's blocks, folding each ``tool_output`` into its
    ``tool_call`` block via ``call_id`` when that call_id has exactly one owner
    (§5.2). Physical order within the item is preserved. Thin projection of
    ``_item_blocks_with_rows`` — the single source of truth for the folding rule."""
    return [entry[0] for entry in _item_blocks_with_rows(
        item, payloads, preserve_marker_text=preserve_marker_text,
        call_owner_count=call_owner_count,
        decompose_headings=decompose_headings,
        session_ordinals=session_ordinals)]


def _full_lifecycle(rows: list) -> dict | None:
    """`_item_lifecycle` of these lifecycle rows, which have their text."""
    if not rows:
        return None
    return _item_lifecycle({"lifecycle_rows": rows, "lifecycle":
                            kern.folded_lifecycle([_parse_detail(row.detail_json)
                                                   for row in rows])})


def _item_lifecycle(item: dict) -> dict | None:
    lifecycle = item.get("lifecycle")
    if not isinstance(lifecycle, dict):
        return None
    result = {
        key: (dict(value) if isinstance(value, dict) else value)
        for key, value in lifecycle.items()
    }
    result["events"] = [
        {
            "event": (_parse_detail(row.detail_json) or {}).get(
                "lifecycle", {}).get("event"),
            "payload_which": "event",
            "block_key": _block_key_for_row(row),
        }
        for row in item.get("lifecycle_rows", [])
    ]
    return result


# ── tokens union (§5.6) ───────────────────────────────────────────────────────


def _zero_tokens() -> dict:
    return {"input": 0, "output": 0, "cached_input": 0, "reasoning_output": 0}


def _add_tokens(acc: dict, inp: int, out: int, cin: int, rout: int) -> None:
    acc["input"] += inp or 0
    acc["output"] += out or 0
    acc["cached_input"] += cin or 0
    acc["reasoning_output"] += rout or 0


def _tokens_union(tokens: dict) -> dict:
    """Source-tagged provider union — native Codex fields only, never Claude
    cache vocabulary (§5.6 / S0)."""
    return {
        "source": "codex",
        "input": tokens["input"],
        "output": tokens["output"],
        "cached_input": tokens["cached_input"],
        "reasoning_output": tokens["reasoning_output"],
    }


# ── cost attribution (§5.4) ───────────────────────────────────────────────────


def _require_pricing(conn: sqlite3.Connection, speed: str) -> None:
    """Check cache.db in this snapshot before reusing even a memoized cost."""
    import _cctally_cache
    attached = any(row[1] == "cache_db" for row in conn.execute("PRAGMA database_list"))
    _cctally_cache._require_codex_service_tier(
        conn, schema="cache_db" if attached else "main", speed=speed)


def _attribute_costs(conn: sqlite3.Connection, conversation_key: str, effective_speed: str):
    """Attribute each ``codex_session_entries`` row (selected by
    ``conversation_key``) to the turn the index found for it, priced unrounded under
    ``effective_speed`` (§5.4). Rows preceding any turn land in the explicit
    unattributed bucket. Returns
    ``(turn_cost, turn_tokens, unattributed_cost, unattributed_tokens, total, conv_tokens)``.
    """
    entries = conn.execute(
        "SELECT source_path, line_offset, model, input_tokens, cached_input_tokens, "
        "output_tokens, reasoning_output_tokens, service_tier FROM codex_session_entries "
        "WHERE conversation_key = ? ORDER BY source_path, line_offset",
        (conversation_key,),
    ).fetchall()
    turns = conn.codex_turns(e[0] for e in entries)
    turn_cost: dict[str, float] = {}
    turn_tokens: dict[str, dict] = {}
    unattr_cost = 0.0
    unattr_tokens = _zero_tokens()
    total = 0.0
    conv_tokens = _zero_tokens()
    for source_path, offset, model, inp, cin, out, rout, tier in entries:
        priced = _calculate_codex_entry_cost(
            model or "", inp or 0, cin or 0, out or 0, rout or 0,
            speed=codex_entry_speed(effective_speed, tier))
        total += priced
        _add_tokens(conv_tokens, inp, out, cin, rout)
        turn = turns.get((source_path, offset))
        if turn is not None:
            turn_cost[turn] = turn_cost.get(turn, 0.0) + priced
            _add_tokens(turn_tokens.setdefault(turn, _zero_tokens()), inp, out, cin, rout)
        else:
            unattr_cost += priced
            _add_tokens(unattr_tokens, inp, out, cin, rout)
    return turn_cost, turn_tokens, unattr_cost, unattr_tokens, total, conv_tokens


def _conversation_totals(
    conn: sqlite3.Connection, conversation_key: str, effective_speed: str,
) -> tuple[float, dict]:
    """Lean priced and token totals over one conversation's accounting rows.

    Unlike ``_attribute_costs``, this does not reconstruct the event-to-turn map:
    callers that need only conversation totals (outline, browse, child summaries)
    can sum the compact accounting rows directly.  The row order and pricing
    primitive stay identical to the detail envelope's whole-conversation pass.
    """
    total = 0.0
    tokens = _zero_tokens()
    for model, inp, cin, out, rout, tier in conn.execute(
        "SELECT model, input_tokens, cached_input_tokens, output_tokens, "
        "reasoning_output_tokens, service_tier FROM codex_session_entries WHERE conversation_key = ? "
        "ORDER BY source_path, line_offset",
        (conversation_key,),
    ):
        total += _calculate_codex_entry_cost(
            model or "", inp or 0, cin or 0, out or 0, rout or 0,
            speed=codex_entry_speed(effective_speed, tier))
        _add_tokens(tokens, inp, out, cin, rout)
    return total, _tokens_union(tokens)


def _conversation_total_cost(conn: sqlite3.Connection, conversation_key: str, effective_speed: str) -> float:
    """Lean priced total for browse rows and child summaries (§5.4)."""
    total = 0.0
    for model, inp, cin, out, rout, tier in conn.execute(
        "SELECT model, input_tokens, cached_input_tokens, output_tokens, "
        "reasoning_output_tokens, service_tier FROM codex_session_entries WHERE conversation_key = ?",
        (conversation_key,),
    ):
        total += _calculate_codex_entry_cost(
            model or "", inp or 0, cin or 0, out or 0, rout or 0,
            speed=codex_entry_speed(effective_speed, tier))
    return total


# ── rollup fields (dual-branch: stored fast path vs live recompute) ───────────


#: The request-scoped set of conversations whose project metadata cannot be
#: read. It is read from the unscoped thread facts, past any account-scoped TEMP
#: view, and exposes nothing but key membership; attribution values keep coming
#: from the scoped rollup.
_UNDECODABLE_THREAD_KEYS_SQL = """
    SELECT conversation_key,
           CAST(cwd AS BLOB) AS cwd_blob,
           CAST(git_json AS BLOB) AS git_json_blob
      FROM temp.codex_last_good_threads
"""

#: `_thread_facts` keeps the UNQUALIFIED table name on purpose: it is a reader
#: that must honor account scoping, so an account-scoped request sees the empty
#: TEMP view exactly as it does today. Only the two columns change, to BLOBs.
_THREAD_FACTS_SQL = (
    "SELECT native_thread_id, root_thread_id, parent_thread_id, source_root_key, "
    "CAST(cwd AS BLOB) AS cwd_blob, CAST(git_json AS BLOB) AS git_json_blob "
    "FROM codex_conversation_threads WHERE conversation_key = ?"
)


def undecodable_codex_conversation_keys(
    conn: sqlite3.Connection,
) -> "frozenset[str]":
    """Conversations whose project metadata the store cannot read (§4.9).

    ONE frozen set per viewer request, materialized at the entry point and
    threaded through the whole call graph; no reader performs its own check.
    Membership is ``codex_metadata_is_malformed(direct, None)`` over the
    thread's own two fields — an undecodable ``cwd``, or an absent or empty
    ``cwd`` beside an undecodable ``git_json``. A valid ``cwd`` beside an
    undecodable ``git_json`` is NOT a member, because the viewer's attribution
    is direct-only through ``_codex_conversation_project_attribution``, which
    stops at a usable ``cwd``; the rollup writer, the stored path, the live
    path and this set therefore share one predicate.

    The read goes to the unscoped last-good facts, so an account-scoped request
    observes the same membership as an unscoped one, while attribution values
    keep coming from the scoped rollup.

    A ``sqlite3.Error`` is a read the store could not perform, not the answer
    "nothing is undecodable", so it propagates. Answering the empty set for one
    would republish each conversation's PRE-CORRUPTION stored attribution on
    every viewer surface, which is exactly the stale answer this set exists to
    withhold.
    """
    rows = conn.execute(_UNDECODABLE_THREAD_KEYS_SQL)
    keys = set()
    for conversation_key, cwd_blob, git_json_blob in rows:
        if not conversation_key:
            continue
        # #862 I8o: a present ``cwd`` decides the row alone (E1, or the
        # resolver stopping at a usable ``cwd``), so the full two-field decode
        # runs only for an absent one. Every request scans every thread, and
        # the full decode of each row was most of a Codex detail request.
        if type(cwd_blob) is bytes and cwd_blob:
            try:
                cwd_blob.decode("utf-8")
            except UnicodeDecodeError:
                keys.add(str(conversation_key))
            continue
        direct = decode_codex_project_metadata(cwd_blob, git_json_blob)
        if codex_metadata_is_malformed(direct, None):
            keys.add(str(conversation_key))
    return frozenset(keys)


def _thread_facts(conn: sqlite3.Connection, conversation_key: str):
    """``(native, root, parent, source_root_key, cwd, git_json, malformed)``
    for a conversation's thread, or ``None`` (no thread row / not-yet-linked).

    The two metadata columns arrive as BLOBs and are decoded FIELD BY FIELD, so
    one undecodable byte no longer raises ``OperationalError`` for the whole
    statement and the three identity-only callers — the spawn-child link, the
    live-tail file set and the discovery frontier's walk root — keep working on
    a corrupted conversation. An undecodable field reads as ``None`` and the
    seventh member carries the direct-only malformed predicate, which is the
    same verdict ``_recompute_codex_rollups`` persists NULL attribution for.
    """
    row = conn.execute(_THREAD_FACTS_SQL, (conversation_key,)).fetchone()
    if row is None:
        return None
    native, root, parent, source_root_key, cwd_blob, git_json_blob = row
    direct = decode_codex_project_metadata(cwd_blob, git_json_blob)
    return (
        native, root, parent, source_root_key, direct.cwd, direct.git_json,
        codex_metadata_is_malformed(direct, None),
    )


def _rollup_fields(
    conn, conversation_key: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
):
    """What the list shows of a conversation, or ``None`` while its values are
    not derived yet.

    ``undecodable_keys`` is the request's set (§4.9). A member's attribution is
    nulled here, without a query of its own. The thread-update
    trigger advances only the accounting mutation ledger, so a rollup
    materialized before a later corruption would otherwise keep that stale
    attribution on every viewer surface with no write to repair it.
    """
    stored = conn.execute(
        "SELECT item_count, started_utc, last_activity_utc, project_key, project_label, "
        "models_json, title, parent_thread_id, source_root_key "
        "FROM codex_conversation_rollups WHERE conversation_key = ?",
        (conversation_key,),
    ).fetchone()
    if stored is None:
        return None
    thread = _thread_facts(conn, conversation_key)
    item_count, started, last, project_key, project_label, models_json, title, parent, srk = stored
    if conversation_key in undecodable_keys:
        project_key = project_label = None
    return {
        "item_count": item_count, "started": started, "last": last,
        "project_key": project_key, "project_label": project_label,
        "models": json.loads(models_json) if models_json else [],
        "title": title, "parent_thread_id": parent,
        "source_root_key": srk, "native_thread_id": thread[0] if thread else None,
    }


def _short_native(native: str | None) -> str:
    return (native or "")[:8]


def _display_chain(fields: dict) -> str:
    """Read-time display fallback (§4.3): stored title → project_label → short
    native-thread-id prefix.

    #463 S4 §5 — the stored title is cleaned of recognized harness markup here.
    This is ONE of three read paths that need it, not the universal chokepoint
    the first draft assumed: the outline turn label is built independently from
    anchor-row text and the `kind=title` search path reads rollup titles
    directly, so both clean through the same helper rather than through this
    call. A construct that strips to nothing falls through the chain below on
    its own, which is what makes `strip` expressible at read time at all.
    """
    return (clean_codex_title(fields.get("title"))
            or fields.get("project_label")
            or _short_native(fields.get("native_thread_id")) or "")


def _conversation_header_fields(
    conn, conversation_key: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> "tuple[str, str | None]":
    """``(display title, project_label)`` from ONE ``_rollup_fields`` resolution
    (#1037): the project label is the value the rail shows, under the request's
    undecodable-key exclusion."""
    fields = _rollup_fields(
        conn, conversation_key, undecodable_keys=undecodable_keys)
    if fields is None:
        return "", None
    return _display_chain(fields), fields.get("project_label")


def _conversation_display_title(
    conn, conversation_key: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> str:
    return _conversation_header_fields(
        conn, conversation_key, undecodable_keys=undecodable_keys)[0]


def _conversation_branch(
    conn: sqlite3.Connection, conversation_key: str,
) -> "tuple[str | None, str]":
    """``(git_branch, git_branch_status)`` from the conversation's own thread row
    in the request's thread view (scoped, last-good), decoded field by field.
    Independent of the project attribution exclusion (#1037 R-P1)."""
    row = conn.execute(_THREAD_FACTS_SQL, (conversation_key,)).fetchone()
    if row is None:
        return derive_codex_git_branch(None)
    return derive_codex_git_branch(decode_codex_project_metadata(row[4], row[5]))


def _conversation_hit_fields(
    conn: sqlite3.Connection, conversation_key: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
):
    """``(title, last_activity_utc, project_label)`` for a search hit's conversation
    (§3.7). ONE ``_rollup_fields`` resolution, so the neutral search hit carries
    the conversation-level
    last-activity time (explicitly NOT the matched row's own timestamp) and a
    nullable project label without a per-row lookup."""
    fields = _rollup_fields(
        conn, conversation_key, undecodable_keys=undecodable_keys)
    if fields is None:
        return "", None, None
    return _display_chain(fields), fields.get("last"), fields.get("project_label")


# ── threading (§5.5) ──────────────────────────────────────────────────────────


def _child_summary(
    conn: sqlite3.Connection, conversation_key: str, effective_speed: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> dict:
    fields = _rollup_fields(
        conn, conversation_key, undecodable_keys=undecodable_keys)
    return {
        "conversation_key": conversation_key,
        "title": _display_chain(fields) if fields else "",
        "started_utc": fields["started"] if fields else None,
        "last_activity_utc": fields["last"] if fields else None,
        "item_count": fields["item_count"] if fields else 0,
        "cost_usd": _conversation_total_cost(conn, conversation_key, effective_speed),
    }


def _children_of(
    conn: sqlite3.Connection, conversation_key: str, effective_speed: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> list[dict]:
    """Same-root threads whose ``parent_thread_id`` equals this thread's native
    id (§5.5). Never a filename inference — metadata only."""
    thread = _thread_facts(conn, conversation_key)
    if thread is None:
        return []
    native, _root, _parent, source_root_key, _cwd, _git, _malformed = thread
    children = [
        _child_summary(conn, child_ck, effective_speed,
                       undecodable_keys=undecodable_keys)
        for (child_ck,) in conn.execute(
            "SELECT conversation_key FROM codex_conversation_threads "
            "WHERE source_root_key = ? AND parent_thread_id = ? AND conversation_key != ?",
            (source_root_key, native, conversation_key),
        )
    ]
    children.sort(key=lambda c: (c["last_activity_utc"] or "", c["conversation_key"]))
    return children


def _parent_of(
    conn: sqlite3.Connection, conversation_key: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
):
    """Parent pointer (§5.5): the same-root thread whose native id equals this
    thread's ``parent_thread_id``. A root (parent == self, or absent) has none;
    a fork whose parent is not ingested also returns ``None`` (no key to point
    at)."""
    thread = _thread_facts(conn, conversation_key)
    if thread is None:
        return None
    native, _root, parent, source_root_key, _cwd, _git, _malformed = thread
    if not parent or parent == native:
        return None
    prow = conn.execute(
        "SELECT conversation_key FROM codex_conversation_threads "
        "WHERE source_root_key = ? AND native_thread_id = ? AND conversation_key != ?",
        (source_root_key, parent, conversation_key),
    ).fetchone()
    if prow is None:
        return None
    parent_ck = prow[0]
    return {
        "conversation_key": parent_ck,
        "title": _conversation_display_title(
            conn, parent_ck, undecodable_keys=undecodable_keys),
    }


def _safe_agent_label(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    if not value or len(value) > 120 or "/" in value or "\\" in value:
        return None
    return value


def _spawned_agents(reader, conversation_key: str) -> dict[str, list[tuple]]:
    """``{agent path: [(child conversation, its facts)]}`` of the agents this
    conversation started, in its own root. The index knows which records name
    it as the parent; only those are read."""
    thread = _thread_facts(reader, conversation_key)
    if thread is None:
        return {}
    native, _root, _parent, source_root_key, _cwd, _git, _malformed = thread
    if not native or not source_root_key:
        return {}
    children = dict(reader.execute(
        "SELECT e.id, e.conversation_key FROM main.turn t "
        "JOIN main.record r ON r.file_id = t.file_id AND r.offset = t.offset "
        "JOIN codex_conversation_events e ON e.id = r.id "
        "WHERE t.fact = 'spawned' "
        "AND t.turn_no = (SELECT id FROM main.word WHERE value = ?) "
        "AND e.source_root_key = ? AND e.conversation_key IS NOT NULL "
        "AND e.conversation_key != ?",
        (native, source_root_key, conversation_key)))
    children = {number: key for number, key in children.items()
                if codex_conversation_exists(reader, key)}
    found: dict[str, list[tuple]] = {}
    for number, content in reader.records(
            list(children), view="codex_conversation_events",
            shape=_content_of).items():
        facts = (kern.agent_session_meta(content.payload)
                 if isinstance(content, _Content) and content.payload else None)
        if facts and facts["parent_thread_id"] == native:
            found.setdefault(facts["agent_path"], []).append(
                (children[number], facts))
    return found


def _spawn_child_link(found: list[tuple]) -> dict | None:
    """One opaque child, only when the retained records name no other."""
    if len({key for key, _facts in found}) != 1:
        return None
    link = {"conversation_key": found[0][0]}
    for field in ("role", "nickname"):
        labels = {_safe_agent_label(facts.get(field)) for _key, facts in found}
        labels.discard(None)
        if len(labels) == 1:
            link[field] = next(iter(labels))
    return link


def _attach_spawn_child_links(
    reader, conversation_key: str, items: list[dict],
) -> None:
    agents = None
    for item in items:
        for block in item.get("blocks", []):
            detail = block.get("detail")
            card = detail.get("card") if isinstance(detail, dict) else None
            if not (isinstance(card, dict) and card.get("type") == "agent"
                    and card.get("operation") == "spawn_agent"):
                continue
            result = card.get("result")
            value = result.get("value") if isinstance(result, dict) else None
            task_name = value.get("task_name") if isinstance(value, dict) else None
            if not isinstance(task_name, str) or not task_name:
                continue
            if agents is None:
                agents = _spawned_agents(reader, conversation_key)
            link = _spawn_child_link(agents.get(task_name, []))
            if link is not None:
                card["child_conversation"] = link


def codex_conversation_exists(conn: sqlite3.Connection, conversation_key: str) -> bool:
    """Cheap existence probe (spec §5.2) — True iff any normalized
    ``codex_conversation_messages`` row carries ``conversation_key``. Used by the
    live-tail SSE preflight for the neutral existence decision."""
    return conn.execute(
        "SELECT 1 FROM codex_conversation_messages "
        "WHERE conversation_key = ? LIMIT 1",
        (conversation_key,),
    ).fetchone() is not None


def codex_publication_pending(
    conn: sqlite3.Connection, conversation_key: str,
) -> bool:
    """A barrier-population conversation with no publication yet (#968 5.11).

    Such a conversation stays in the existing pending-state handling until it
    has an eligible publication: it answers ``normalization_pending``, never
    ``not_found``. Asked for a conversation that has no message.
    """
    return conn.execute(
        "SELECT 1 FROM cache_db.codex_barrier_population p "
        "WHERE p.conversation_key = ? AND NOT EXISTS ("
        "SELECT 1 FROM main.conversation c WHERE c.key = p.conversation_key "
        "AND c.published_revision > 0)", (conversation_key,)
        ).fetchone() is not None


def _absent(reader, conversation_key: str, **empty) -> dict:
    """The answer about a conversation the index has no message of."""
    if codex_publication_pending(reader, conversation_key):
        return {"status": "normalization_pending",
                "conversation_key": conversation_key, **empty}
    return {"status": "not_found", "conversation_key": conversation_key}


def _state_of(reader, conversation_key: str) -> dict:
    """What a response says about originals that cannot be read."""
    return reader.source_state(conversation_key).fields()


def codex_conversation_source_paths(
    conn: sqlite3.Connection, conversation_key: str
) -> list[str]:
    """Distinct ``source_path``s backing one Codex conversation (spec §5.3): its
    OWN normalized rows plus its CURRENT children's (children resolved via
    ``codex_conversation_threads`` parent links — same-root threads whose
    ``parent_thread_id`` equals this thread's native id, never a filename
    inference). This is the file set the live-tail watch loop polls; it widens as
    a child thread is ingested. Empty for an unknown / not-yet-normalized
    conversation."""
    keys = [conversation_key]
    thread = _thread_facts(conn, conversation_key)
    if thread is not None:
        native, _root, _parent, source_root_key, _cwd, _git, _malformed = thread
        if native is not None:
            keys.extend(
                child_ck
                for (child_ck,) in conn.execute(
                    "SELECT conversation_key FROM codex_conversation_threads "
                    "WHERE source_root_key = ? AND parent_thread_id = ? "
                    "AND conversation_key != ?",
                    (source_root_key, native, conversation_key),
                )
            )
    placeholders = ",".join("?" for _ in keys)
    return [path for path, in conn.execute(
        "SELECT DISTINCT source_path FROM codex_conversation_messages "
        f"WHERE conversation_key IN ({placeholders})", keys)]


# ── detail assembly (§5.2 / §5.4 / §5.6) ──────────────────────────────────────


def _stale_codex_page(total: int) -> dict:
    """The page a cursor resolving to nothing returns (#463 S1 / F4).

    Mirrors the Claude kernel's ``_stale_empty_page`` contract: a stale or
    deleted cursor yields an EMPTY page, never a silent re-serve of the head or
    the tail. The old Codex kernel left the bound at the edge of the list, which
    is the second path by which ``before`` returned the wrong window.
    """
    return {"total": total, "returned": 0, "before": None, "after": None,
            "has_before": False, "has_after": False}


def _paginate_items(items: list[dict], *, after, before, tail: bool, limit: int,
                    block_budget: int | None = None,
                    byte_budget: int | None = None):
    """Cut one page from the assembled item list (#463 S1 / F4).

    ``tail`` is the flag the HTTP layer parses out of ``?tail=1`` — which page
    of ``limit`` to cut, never how many items to return.

    The four cursor branches mirror the Claude kernel's structure
    (``_lib_conversation_query.py`` :2372-2391) so the two can be read against
    each other, which is what stops them diverging again. TWO deliberate
    Codex-only differences, both pinned by ``tests/test_codex_pagination.py``:

      * ``limit == 0`` means UNBOUNDED, and the export path depends on that
        sentinel (``get_codex_conversation_export`` passes ``limit=0``). Claude's
        default branch computes ``end = min(limit, N)``, which for zero yields an
        empty page — ported literally, every Codex export would contain no
        conversation items. The unbounded case is therefore explicit, ahead of
        the four branches.
      * Cursor resolution covers BOTH primary item keys and ``member_item_keys``
        aliases, so a cursor naming an item folded by a later contract version
        still resolves. Claude's ``_idx`` checks only its primary anchor id, and
        taking its resolver along with its branch arithmetic would make every
        folded-item cursor stale. The branch arithmetic is what is ported; the
        resolver is not.

    The prior implementation computed ``lo``/``hi`` and then sliced, so a
    ``before`` request returned ``items[0:hi][:limit]`` — the conversation's
    OPENING items — with ``has_before`` False.

    TWO per-page budgets apply alongside ``limit``, and the first of them to be
    reached closes the page (spec section 2). They bound different costs and
    neither substitutes for the other:

      * ``block_budget`` bounds DOM construction cost, which the F2 profile
        shows dominates mounting.
      * ``byte_budget`` bounds transfer and parse cost, which is a byte cost a
        block count does not express, because a Codex block is far heavier than
        a Claude block.

    Neither is optional in production. The profiled response was
    ``total: 78, returned: 78, has_after: false`` — 13.3 MB served in one page,
    because 78 is fewer than the requested 500 — so a change that capped items
    alone would not have bounded that conversation at all. And after
    segmentation that same conversation serves 1,713 blocks, BELOW
    ``PAGE_BLOCK_BUDGET``, so the block bound never fires on it either and the
    response is still 13.24 MB: the byte budget is what actually closes it.

    Both are deliberately NOT applied to the unbounded ``limit == 0`` export
    case, which must stay whole. The trim comes off whichever end is not
    anchored to the cursor, so a reverse page still ends where the caller asked
    it to, and a page never shrinks below one item however large that item is.
    """
    index_by_key: dict[str, int] = {}
    for index, item in enumerate(items):
        index_by_key.setdefault(item["item_key"], index)
    for index, item in enumerate(items):
        for alias in item.get("member_item_keys", []):
            index_by_key.setdefault(alias, index)

    n = len(items)

    if not limit:
        start, end = 0, n
    elif tail:
        end = n
        start = max(0, n - limit)
    elif before is not None:
        b = index_by_key.get(before)
        if b is None:
            return [], _stale_codex_page(n)
        end = b
        start = max(0, end - limit)
    elif after is not None:
        a = index_by_key.get(after)
        if a is None:
            return [], _stale_codex_page(n)
        start = a + 1
        end = min(start + limit, n)
    else:
        start = 0
        end = min(limit, n)

    if limit and end > start and (block_budget or byte_budget):
        blocks = sum(item.get("block_count", 0) for item in items[start:end])
        source = sum(item.get("source_bytes", 0) for item in items[start:end])

        def _over() -> bool:
            return ((bool(block_budget) and blocks > block_budget)
                    or (bool(byte_budget) and source > byte_budget))

        anchored_at_end = tail or before is not None
        while end - start > 1 and _over():
            drop = items[start] if anchored_at_end else items[end - 1]
            blocks -= drop.get("block_count", 0)
            source -= drop.get("source_bytes", 0)
            if anchored_at_end:
                start += 1
            else:
                end -= 1

    window = items[start:end]
    has_before = start > 0
    has_after = end < n
    page = {
        "total": n, "returned": len(window),
        "before": window[0]["item_key"] if (window and has_before) else None,
        "after": window[-1]["item_key"] if (window and has_after) else None,
        "has_before": has_before, "has_after": has_after,
    }
    return window, page


def _row_source_bytes(row, detail_bytes: dict) -> int:
    """One row's source size: its content length plus its stored detail's BYTES.

    Source bytes deliberately overstate wire bytes. The server clips block
    payloads, so the measured ratio is roughly six to eight times — a
    conversation holding 14.6 MB of ``content_len`` serves 1.8 MB, and one
    holding 84.6 MB serves 13.3 MB. Any byte threshold must therefore be stated
    in source bytes and derived from a wire target through that ratio; S1
    computes the figure and exposes it, and gates only on block count.
    """
    return (row.content_len or 0) + detail_bytes.get(
        (row.source_path, row.line_offset), 0)


_UNSET = object()


def _row_is_reasoning_title(row, detail=_UNSET) -> bool:
    """True when this row's stored reasoning projection produces a ``title``.

    The first of the two semantic boundaries. Read from ``detail_json``, because
    ``search_thinking`` stores ``summary + "\\n" + body`` for a response item and
    so cannot tell ``summary="**T**", body="x"`` (a title) from
    ``summary="**T**\\nx", body=""`` (not one).

    ``detail`` lets a caller that has already parsed the row's ``detail_json``
    pass it in. Phase A runs over every row of the conversation, so parsing the
    same JSON twice per row is worth avoiding.
    """
    if row.kind != "reasoning":
        return False
    if detail is _UNSET:
        detail = _parse_detail(row.detail_json)
    reasoning = detail.get("reasoning") if isinstance(detail, dict) else None
    return isinstance(reasoning, dict) and bool(reasoning.get("title"))


def _fold_groups_for_item(item: dict, call_owner_count: dict,
                          detail_bytes: dict) -> list:
    """Derive one item's atomic fold groups (#463 S1, spec section 1).

    A group is a row together with every later row in the item that could fold
    into it. Membership is decided from ``call_id`` and the STORED card in
    ``detail_json``, deliberately without reading the retained event payloads —
    Phase A must not touch them. That makes the grouping a conservative SUPERSET
    of what the block builder will actually fold: a completion event whose card
    turns out not to fold stays grouped with its call anyway. A superset is the
    safe direction, because the only thing a group guarantees is that no boundary
    is drawn between a call and something that might fold into it.

    ``_item_blocks_with_rows`` performs THREE folds, not one, and grouping covers
    all three:

      * the id-matched fold — a ``tool_output`` or completion event whose
        ``call_id`` is owned by exactly one ``tool_call`` in the turn;
      * the bracketed native patch completion — a patch completion event may
        carry an INNER call id distinct from the outer custom-tool call, which
        the block builder folds by positional bracketing
        (``call_pos < event_pos < output_pos``) rather than by id. This is the
        common shape: 3,441 of the production corpus's 4,690 patch completion
        events carry a call id no ``tool_call`` in their turn owns. Such an event
        joins the most recent patch call whose output has not yet arrived;
      * the ``web_search_completion`` narrowing — that path filters its
        candidates by ``detail.name == "web_search_call"`` BEFORE requiring a
        unique candidate, and it bounds nothing about how many calls share the
        id, so it folds at ANY owner count. The registration below therefore
        imposes no owner ceiling either: it registers the web-search arm at
        ``owners >= 1``. Naming a fixed count leaves the pair ungrouped at every
        other count — an ``== 1`` gate never covers a two-owner id, and an
        ``== 2`` gate never covers a call id owned by three calls of which one
        is the web search.

    A boundary that split any of the three would make the page-local builder emit
    a standalone event card where the whole-turn builder emits a folded
    ``completion`` — the structural divergence spec section 1 forbids.

    Block counts are overestimated for the same reason. A ``tool_output`` whose
    call id is uniquely owned provably folds and contributes nothing; every other
    grouped row is counted as its own block even though it may fold. Over-
    counting shrinks segments slightly, which keeps the budget an upper bound.

    Each group also carries ``first_pos``/``last_pos``, its physical row range
    inside the item, which ``plan_segments`` uses to keep a segment contiguous.

    Lifecycle rows are excluded entirely: they never produce a block, and they
    are carried on segment 0 instead, where ``_item_lifecycle`` renders them from
    the narrow row alone.
    """
    lifecycle_positions = {
        (row.source_path, row.line_offset) for row in item.get("lifecycle_rows", [])
    }
    groups: list[dict] = []
    open_group_by_call: dict[str, dict] = {}
    open_patch_groups: list[dict] = []
    previous_kind = None
    position = 0
    for row in item["rows"]:
        if (row.source_path, row.line_offset) in lifecycle_positions:
            continue
        detail = _parse_detail(row.detail_json)
        card = detail.get("card") if isinstance(detail, dict) else None
        if not isinstance(card, dict):
            card = None
        owner = (open_group_by_call.get(row.call_id)
                 if row.call_id and row.kind in {"tool_output", "event"} else None)
        if (owner is None and row.kind == "event" and card is not None
                and card.get("source") == "patch_apply_end" and open_patch_groups):
            # The most RECENT still-open patch call is the one the block
            # builder's bracket resolves to in the single-patch case; taking an
            # older one would leave the true owner ungrouped.
            owner = open_patch_groups.pop()
        if owner is not None:
            owner["rows"].append(row)
            owner["last_pos"] = position
            owner["source_bytes"] += _row_source_bytes(row, detail_bytes)
            folds = (row.kind == "tool_output"
                     and call_owner_count.get(row.call_id, 0) == 1)
            if not folds:
                owner["block_count"] += 1
            # Identity, not equality. ``in`` and ``list.remove`` compare with
            # ``==``, so they would match — and delete — the FIRST group whose
            # dict merely compares equal to this one. That is correct today only
            # because two distinct groups can never hold equal contents, which is
            # an accident of the data rather than a property of this loop.
            if row.kind == "tool_output" and any(g is owner for g in open_patch_groups):
                open_patch_groups[:] = [g for g in open_patch_groups if g is not owner]
            position += 1
            continue
        group = {
            "rows": [row],
            "block_count": 1,
            "source_bytes": _row_source_bytes(row, detail_bytes),
            "is_title_boundary": _row_is_reasoning_title(row, detail),
            "is_tool_transition": (row.kind == "tool_call"
                                   and previous_kind in {"assistant", "reasoning"}),
            "first_pos": position,
            "last_pos": position,
        }
        groups.append(group)
        if row.kind == "tool_call" and row.call_id:
            owners = call_owner_count.get(row.call_id, 0)
            name = detail.get("name") if isinstance(detail, dict) else None
            # The web-search arm must not impose an owner ceiling the block
            # builder does not. `_pair_web_search_completions` filters the
            # candidates by `detail.name == "web_search_call"` and then requires a
            # unique survivor, with no bound on how many calls share the id — so a
            # call id owned by three calls of which exactly one is a web search
            # folds there while `owners == 2` refused to group it here, and a
            # segment boundary could fall between the call and its completion.
            # `owners >= 1` matches the builder and stays a conservative superset:
            # grouping only ever keeps rows together that the builder folds.
            if owners == 1 or (owners >= 1 and name == "web_search_call"):
                open_group_by_call.setdefault(row.call_id, group)
        if row.kind == "tool_call" and card is not None and card.get("type") == "patch":
            open_patch_groups.append(group)
        previous_kind = row.kind
        position += 1
    return [
        segkern.FoldGroup(
            rows=group["rows"], block_count=group["block_count"],
            source_bytes=group["source_bytes"],
            is_title_boundary=group["is_title_boundary"],
            is_tool_transition=group["is_tool_transition"],
            first_pos=group["first_pos"], last_pos=group["last_pos"])
        for group in groups
    ]


def _build_segment_index(
    conversation_key: str, items: list[dict], detail_bytes: dict, *,
    segmented: bool, block_budget: int | None = None,
    fold_groups: bool = False,
) -> list[dict]:
    """Phase A's output: an ordered index of segments, with no block content.

    Each entry carries its keys, turn membership, ordinal, the physical rows it
    covers, its sizes, and the two structural facts Phase C requires and cannot
    recompute correctly on its own — the fold-group membership that makes a
    boundary legal, and the TURN-scoped ``call_owner_count``.

    ``segmented=False`` gives each item exactly one segment holding all of its
    groups, which is what the export path uses so its item grouping stays
    byte-identical.

    ``block_budget`` resolves to ``segkern.SEGMENT_BLOCK_BUDGET`` at CALL time
    when omitted, never as a default argument value: a default argument binds
    once at import, so a test that lowered the budget would silently keep the
    imported figure and pass vacuously.

    ``fold_groups`` publishes the fold-group membership as ``_fold_groups``. Only
    the outline reads it (#463 S4 — a ``tool_error`` landmark anchors on the call
    a failure folds into); the detail route S1 bounded and the search position
    map do not, and building it for them costs a tuple per row per request for a
    value nobody reads.
    """
    index: list[dict] = []
    for item_index, item in enumerate(items):
        turn_key = _item_key_for_item(conversation_key, item)
        call_owner_count = _turn_scoped_call_owner_count(item["rows"])
        segments = _plan_item_segments(
            item, call_owner_count, detail_bytes, segmented=segmented,
            block_budget=block_budget)
        for segment in segments:
            head = segment.ordinal == 0
            anchor = item["anchor_row"] if head else segment.anchor_row
            # PHYSICAL order, not group-flatten order. A folded row is appended
            # to an earlier group, so flattening the groups would move it next to
            # its call — and the patch-completion fold decides ambiguous cases by
            # positional bracketing (call < event < its output) over the item's
            # row order, which that reordering silently breaks.
            member = {(row.source_path, row.line_offset)
                      for group in segment.groups for row in group.rows}
            segment_rows = [row for row in item["rows"]
                            if (row.source_path, row.line_offset) in member]
            entry = {
                "item_key": _segment_item_key(conversation_key, item, segment, turn_key),
                "member_item_keys": (
                    _member_item_keys(conversation_key, item) if head else []),
                "turn_item_key": turn_key,
                "segment_ordinal": segment.ordinal,
                "kind": _item_kind(item),
                "timestamp_utc": anchor.timestamp_utc,
                "model": anchor.model,
                "block_count": segment.block_count,
                "source_bytes": segment.source_bytes,
                # Phase C inputs — never serialized.
                "_item_index": item_index,
                "_klass": item["klass"],
                "_turn_id": item["turn_id"],
                "_anchor_row": anchor,
                "_rows": segment_rows,
                # #463 S4 — the fold-group membership, as physical positions.
                # `_fold_groups_for_item` computes it payload-free and this
                # index discarded it, so nothing downstream could say WHICH
                # `tool_call` a failing `tool_output` belongs to — only that the
                # segment contained one. A `tool_error` landmark anchors on the
                # call, so the membership has to survive Phase A.
                "_fold_groups": [
                    [(row.source_path, row.line_offset) for row in group.rows]
                    for group in segment.groups
                ] if fold_groups else (),
                "_call_owner_count": call_owner_count,
                "_lifecycle_rows": item.get("lifecycle_rows", []) if head else [],
            }
            index.append(entry)
    return index


def _plan_item_segments(item, call_owner_count, detail_bytes, *, segmented,
                        block_budget=None):
    groups = _fold_groups_for_item(item, call_owner_count, detail_bytes)
    if not groups:
        return [segkern.Segment(
            ordinal=0, groups=[], block_count=0, source_bytes=0,
            anchor_row=item["anchor_row"])]
    if segmented and item["klass"] == "response":
        return segkern.plan_segments(groups, block_budget=block_budget)
    return [segkern.Segment(
        ordinal=0, groups=groups,
        block_count=sum(group.block_count for group in groups),
        source_bytes=sum(group.source_bytes for group in groups),
        anchor_row=groups[0].rows[0])]


def _segment_item_key(conversation_key, item, segment, turn_key):
    if segment.ordinal == 0:
        return turn_key
    anchor = segment.anchor_row
    return codex_item_key(
        conversation_key, klass="segment", turn_id=item["turn_id"],
        source_path=anchor.source_path, line_offset=anchor.line_offset,
        content_digest=anchor.content_digest)


class _Page(NamedTuple):
    """One page of a conversation, decided without its text."""
    items: list
    entries: list
    page: dict
    session_index: dict
    session_ordinals: dict
    places: set


def _cut_page(conversation_key: str, rows: list, detail_bytes: dict, *,
              after, before, tail, limit, legacy_export) -> _Page:
    kept, _suppressed = kern.pair_mirrors(rows, **kern.MARKED_REASONING)
    items = kern.canonical_items(
        kept, fold_patch_completions=not legacy_export)
    # Segmentation is disabled under legacy_export, so item grouping there stays
    # byte-identical to what the export golden already pins.
    index = _build_segment_index(
        conversation_key, items, detail_bytes, segmented=not legacy_export)
    # Whole-conversation, because ordinals and opener presence are global facts
    # a page cannot decide.
    session_index, session_ordinals = _build_session_index(rows)
    entries, page = _paginate_items(
        index, after=after, before=before, tail=tail, limit=limit,
        block_budget=None if legacy_export else segkern.PAGE_BLOCK_BUDGET,
        byte_budget=None if legacy_export else segkern.PAGE_SOURCE_BYTE_BUDGET)
    return _Page(items, entries, page, session_index, session_ordinals, {
        (row.source_path, row.line_offset) for entry in entries
        for row in (*entry["_rows"], *entry["_lifecycle_rows"])})


def get_codex_conversation(
    reader,
    conversation_key: str,
    *,
    effective_speed: str,
    after: str | None = None,
    before: str | None = None,
    tail: bool = False,
    limit: int = 200,
    legacy_export: bool = False,
) -> dict:
    """Detail envelope (§5.6): status ``ok`` | ``normalization_pending`` |
    ``not_found``. ``ok`` carries canonical items (mirror-paired, tool-folded),
    per-turn cost with an explicit unattributed bucket, threading, and a page
    over ``item_key``.

    Pairing, grouping, segment boundaries and the page are decided from the
    index, over the whole conversation, because boundaries and the
    ``has_before``/``has_after`` flags are global facts. Only the messages of
    the page are read from the originals, and blocks are built from those. When
    one of them cannot be read, every message is tried, and the page is cut
    again from the ones that can be.

    Cost attribution deliberately stays whole-conversation: ``_attribute_costs``
    reconciles per-turn costs against an unattributed bucket and the envelope
    reports conversation-level totals, so scoping it to a page would change the
    reported total.

    ``page.total`` is a count of SEGMENTS rather than of items.
    """
    indexed = reader.codex_indexed(conversation_key)
    if indexed is None:
        return _absent(reader, conversation_key, items=[], children=[])
    undecodable_keys = undecodable_codex_conversation_keys(reader)
    _require_pricing(reader, effective_speed)
    turn_cost, turn_tokens, unattr_cost, unattr_tokens, total, conv_tokens = _attribute_costs(
        reader, conversation_key, effective_speed)
    title, project_label = _conversation_header_fields(
        reader, conversation_key, undecodable_keys=undecodable_keys)
    git_branch, git_branch_status = _conversation_branch(reader, conversation_key)
    children = _children_of(
        reader, conversation_key, effective_speed,
        undecodable_keys=undecodable_keys)
    parent = _parent_of(
        reader, conversation_key, undecodable_keys=undecodable_keys)

    # Export deliberately renders a tool's byte-frozen stored text, detail uses
    # the card display projection of the record.
    shape = _content_for_export if legacy_export else _content_of
    options = dict(after=after, before=before, tail=tail, limit=limit,
                   legacy_export=legacy_export)
    cut = _cut_page(conversation_key, indexed.rows, indexed.detail_bytes,
                    **options)
    content = reader.codex_content(conversation_key, cut.places, shape)
    if len(content) < len(cut.places):
        readable = reader.codex_content(
            conversation_key, shape=lambda _parsed: True)
        cut = _cut_page(conversation_key, _readable(indexed, readable),
                        indexed.detail_bytes, **options)
        content = reader.codex_content(conversation_key, cut.places, shape)
        if len(content) < len(cut.places):
            from _lib_transcript_reader import TranscriptChanged
            raise TranscriptChanged("a rollout changes while it is read")
    payloads = _payloads_of(content)

    # Carrier item per turn: prefer the response item, else the first item of the
    # turn — so every priced turn's cost lands on exactly one item (§5.4 reconcile).
    # Segmentation must not move the carrier, so the selection stays keyed on the
    # ITEM index and the cost lands on that item's segment 0. Every other segment
    # carries null rather than zero, because a zero is indistinguishable from a
    # genuinely free turn.
    carriers: dict[str, int] = {}
    for idx, it in enumerate(cut.items):
        if it["klass"] == "response" and it["turn_id"] is not None and it["turn_id"] not in carriers:
            carriers[it["turn_id"]] = idx
    for idx, it in enumerate(cut.items):
        if it["turn_id"] is not None and it["turn_id"] not in carriers:
            carriers[it["turn_id"]] = idx
    # Turns with cost but no carrier item fold into the unattributed bucket.
    leftover_cost = 0.0
    for turn, cost in turn_cost.items():
        if turn not in carriers:
            leftover_cost += cost
    unattributed_cost = unattr_cost + leftover_cost

    def full(rows: list) -> list:
        return [content[row.source_path, row.line_offset].row for row in rows]

    built: list[dict] = []
    for entry in cut.entries:
        page_item = {
            "klass": entry["_klass"], "rows": full(entry["_rows"]),
            "turn_id": entry["_turn_id"],
            "anchor_row": full([entry["_anchor_row"]])[0],
        }
        head = entry["segment_ordinal"] == 0
        turn = entry["_turn_id"]
        cost = tokens = None
        if (head and turn is not None and turn in turn_cost
                and carriers.get(turn) == entry["_item_index"]):
            cost = turn_cost[turn]
            tokens = _tokens_union(turn_tokens[turn])
        item = {
            "item_key": entry["item_key"],
            "member_item_keys": entry["member_item_keys"],
            "turn_item_key": entry["turn_item_key"],
            "segment_ordinal": entry["segment_ordinal"],
            "kind": entry["kind"],
            "timestamp_utc": entry["timestamp_utc"],
            "model": entry["model"],
            "blocks": _build_item_blocks(
                page_item, payloads, preserve_marker_text=legacy_export,
                call_owner_count=entry["_call_owner_count"],
                # #463 S2 §2.5 — never under legacy_export: the exporter never
                # reads the field.
                decompose_headings=not legacy_export,
                session_ordinals=cut.session_ordinals),
            "cost_usd": cost,
            "tokens": tokens,
        }
        meta = _item_meta(page_item) if head else None
        if meta is not None:
            item.update(meta)
        lifecycle = _full_lifecycle(full(entry["_lifecycle_rows"]))
        if lifecycle is not None:
            item["lifecycle"] = lifecycle
        built.append(item)
    _attach_spawn_child_links(reader, conversation_key, built)
    return {
        "status": "ok",
        "conversation_key": conversation_key,
        "title": title,
        # #1037: the reader header's project slot (the rail's label) and branch
        # slot (the thread's own retained git_json, with its status).
        "project_label": project_label,
        "git_branch": git_branch,
        "git_branch_status": git_branch_status,
        "items": built,
        "page": cut.page,
        "session_index": cut.session_index,
        "children": children,
        "parent": parent,
        "total_cost_usd": total,
        "unattributed_cost_usd": unattributed_cost,
        "tokens": _tokens_union(conv_tokens),
        **_state_of(reader, conversation_key),
    }


# ── outline assembly (§5.6) ───────────────────────────────────────────────────


def _tool_call_name(row) -> str | None:
    """The tool a ``tool_call`` row invoked, from its STORED detail.

    Ingest writes ``{"name": payload["name"] or <record type>, …}`` for every
    tool call, so this needs no payload and stays outside the scoped pass.
    """
    detail = _parse_detail(row.detail_json)
    name = detail.get("name") if isinstance(detail, dict) else None
    return name if isinstance(name, str) and name else None


def _conversation_duration_seconds(rows) -> int | None:
    """Wall span of the conversation, as MIN to MAX over row timestamps (§4.2).

    Never last minus first. §3.4 records that ``timestamp_utc`` is monotone
    within a turn only — item and segment emission is physical order, not
    timestamp order — and Task 1 found five decreases across turns in the
    corpus, on which the naive form returns a negative duration.

    The outline's own caller cannot exhibit that today, because
    ``_load_conversation_rows`` reads ``ORDER BY timestamp_utc, source_path,
    line_offset`` and the two forms therefore coincide on the rows it passes.
    The rule is stated for the next caller, which is much more likely to hand
    over an item-anchor list.
    """
    stamps = [row.timestamp_utc for row in rows if row.timestamp_utc]
    if not stamps:
        return None
    first = _parse_outline_ts(min(stamps))
    last = _parse_outline_ts(max(stamps))
    if first is None or last is None:
        return None
    return int((last - first).total_seconds())


def _outline_error_count(
    failed_calls: set, outcome_positions: set,
    derivation: landmarks.EventDerivation,
) -> int | None:
    """How many calls failed, or ``None`` when that cannot be answered (D3).

    Three states, because 0 and null are different claims. A conversation with
    no outcome-bearing row at all reports 0: nothing failed because nothing ran,
    and that is determinable. A conversation whose outcome rows produced no
    verdict at all — every retained payload gone, unparseable, or of a shape no
    decoder recognises — reports null, because the stored projection answers
    nothing here (Task 1 measured stored ``is_error`` true for 0 of 63,150
    production ``tool_output`` rows) and 0 would assert an absence nobody proved.

    A PARTIAL read reports what it found rather than declining. The alternative
    would suppress real failures the pass did see because of one unreadable
    neighbour, which is the worse error of the two.
    """
    if not outcome_positions:
        return 0
    if not (outcome_positions & set(derivation.errors_by_position)):
        return None
    return len(failed_calls)


# The Codex tool names that open the `plan` landmark family. Codex's decoded
# plan card is named `update_plan`, and both existing CLIENT plan predicates
# recognise only Claude's `ExitPlanMode` and `AskUserQuestion` — so publishing
# raw Codex tool names into tier-1 `tools` would NOT have made the plan jump
# work, it would have been a silent no-op (§3.2). The mapping is explicit here
# and the outline target derivation reads landmark KINDS rather than inferring
# from names.
_S4_PLAN_TOOLS = frozenset({"update_plan"})


def _landmark_label(row) -> str:
    """What a landmark row says. Never a raw provider identifier (§8).

    §3.6 enumerates exactly TWO sources for a landmark label — reasoning heading
    text, or a tool name — and rests the decision not to scrub these labels on
    that enumeration. So a row that is neither a named ``tool_call`` nor a typed
    ``event`` falls back to its own KIND, which is normalizer vocabulary, and
    never to the row's stored text.

    That branch is reachable: a failing ``tool_output`` whose ``call_id`` is
    owned by two or more ``tool_call`` rows in its turn does not fold, becomes
    its own group head, and enters ``failed_calls`` directly. Its ``text`` column
    is the harness preamble that ``decode_tool_output_card(for_storage=False)``
    exists to remove, and ``test_s3_no_raw_session_id_reaches_any_served_route``
    documents that preamble as carrying the provider ``session_id``.
    """
    if row.kind == "tool_call":
        name = _tool_call_name(row)
        if name is not None:
            return name
    elif row.kind == "event" and row.event_type:
        return row.event_type
    return row.kind or ""


def _clean_outline_label(text: str) -> str:
    """An outline turn label, cleaned, and never cleaned away to nothing (§5.1).

    Unlike ``_display_chain``, which §5.3 leans on as "already a fallback chain"
    when it justifies the ``strip`` disposition, this path has no chain: it
    cleans the anchor row's first non-blank line and publishes the result. Two
    allowlisted grammars can consume the whole string — ``<recommended_plugins>``
    (6 of the census's 438 titles) and ``<command-name>`` with no sibling tag —
    and the client's ``cleanQualifiedTitle(turn.label) ?? turn.label`` passes an
    empty string straight through, so the reader would get a row with no text at
    all. The uncleaned line is the pre-S4 label, which is legible.
    """
    cleaned = clean_codex_title(text)
    return cleaned if cleaned.strip() else text


def _build_landmarks(
    index: list[dict], derivation: landmarks.EventDerivation,
    failed_calls: set,
) -> list[dict]:
    """Tier 2 — the landmarks a jump can reach (§3.2).

    Three kinds and deliberately NOT one entry per tool call: a 523-call turn
    would contribute 523 rows, which is noise rather than navigation.

    Emission is PHYSICAL order — the segment index in order, and each segment's
    rows in order — because §3.4 records that ``timestamp_utc`` is monotone
    within a turn only and no consumer sorts by it.

    ``landmark_key`` is always COMPOUND — ``<block_key>#<discriminator>`` — and
    unique across every kind. A reasoning heading discriminates by its zero-based
    ordinal, which is the identity the reader route already mints for the same
    heading, because one block yields several headings and ``block_key`` alone
    would collide. Every other kind discriminates by the kind itself.

    That is what lets one ``tool_call`` block carry BOTH a ``tool_error`` and a
    ``plan`` landmark. It has to: §3.2 gives the plan kind one entry per plan
    call, and a failed plan call is one, so filing it only as the error made the
    jump cluster's plan family report zero — asserting no plan activity in a
    conversation that has some, which is the claim the spec's own "0 is a claim,
    hiding is not" rule forbids. The error is emitted first, because it is the
    more urgent of the two claims about the same call.

    A block carrying ``detail.external_call`` produces no landmark of any kind
    (§3.2). That holds by construction rather than by a filter here: the marker
    is published on ``assistant`` blocks only, and no kind below comes from an
    assistant row. ``test_external_call_block_produces_no_landmark`` pins it.
    """
    out: list[dict] = []
    for entry in index:
        for row in entry["_rows"]:
            position = (row.source_path, row.line_offset)
            block_key = _block_key_for_row(row)
            common = {
                "block_key": block_key,
                "item_key": entry["item_key"],
                "parent_item_key": entry["turn_item_key"],
                "timestamp_utc": row.timestamp_utc,
            }
            if row.kind == "reasoning":
                for ordinal, text in enumerate(
                        derivation.headings_by_position.get(position, ())):
                    out.append({"landmark_key": f"{block_key}#{ordinal}",
                                "kind": "reasoning", "label": text, **common})
                continue
            if position in failed_calls:
                out.append({"landmark_key": f"{block_key}#tool_error",
                            "kind": "tool_error",
                            "label": _landmark_label(row), **common})
            if (row.kind == "tool_call"
                    and _tool_call_name(row) in _S4_PLAN_TOOLS):
                out.append({"landmark_key": f"{block_key}#plan", "kind": "plan",
                            "label": _landmark_label(row), **common})
    return out


# The literal ingest writes into `codex_conversation_file_touches.tool`, kept so
# the outline wire field and the file-search projection mean the same thing.
# Every touch S4 derives comes from a `patch_apply_end`, which is the completion
# of an `apply_patch` call.
_PATCH_TOUCH_TOOL = "apply_patch"


def _conversation_files(
    segment_index: list[dict], derivation: landmarks.EventDerivation,
) -> list[dict]:
    """The whole-conversation file list, DERIVED read-time (§1.2, §4.3).

    The stored ``codex_conversation_file_touches`` table is the source for
    cross-conversation ``kind=files`` search after #489 repaired dict-shaped
    ingest and backfilled retained history. It is deliberately not the outline
    source: this payload pass has the richer evidence the outline contract needs.

    Deriving it instead buys three things the table could not have supplied: a
    real segment anchor per touch, so a file row jumps to its change rather than
    to the top of a turn; the true per-file count; and first-touch DOCUMENT
    order, which is what ``OutlineFile`` has always promised while the SQL
    ordered alphabetically by path.

    ``added``/``removed`` are summed over the touches, and go ``None`` as soon as
    ONE touch of that file cannot be counted. Summing only the countable touches
    would publish a number for a file that changed more — a file edited once with
    a real diff and then moved by a count-free ``update`` would report the first
    figure — and nothing in ``touches[]`` marks such a total as partial. §4.5 is
    explicit that an undeterminable count is null and the badge renders nothing
    rather than an understated number; that rule has to reach the aggregate, not
    only the individual touch. The per-touch counts themselves come from the
    UNBOUNDED raw ``changes`` entry (§4.5) — see ``landmarks.patch_file_touches``.
    """
    files: dict[str, dict] = {}
    undetermined: dict[str, set[str]] = {}
    for entry in segment_index:
        for row in entry["_rows"]:
            position = (row.source_path, row.line_offset)
            for touch in derivation.patch_files_by_position.get(position, ()):
                record = files.get(touch["path"])
                if record is None:
                    record = files[touch["path"]] = {
                        "file_path": touch["path"], "tool": _PATCH_TOUCH_TOOL,
                        "count": 0, "touches": [],
                        "added": None, "removed": None}
                record["count"] += 1
                record["touches"].append({
                    "item_key": entry["item_key"],
                    "timestamp_utc": row.timestamp_utc,
                    # The raw change KIND — `add`/`delete`/`update` from the dict
                    # shape, `modified` from the list one — never the tool name.
                    "op": touch["op"],
                })
                for field in ("added", "removed"):
                    if touch[field] is None:
                        undetermined.setdefault(touch["path"], set()).add(field)
                    else:
                        record[field] = (record[field] or 0) + touch[field]
    for path, fields in undetermined.items():
        for field in fields:
            files[path][field] = None
    return list(files.values())


# ── what is kept of a conversation between requests ─────────────────────────────
#
# The outline of a conversation and the text that find looks at take its whole
# text, and the browser asks for them again while the reader is open. An entry
# is used only for the index, the account and the revision it was made for, and
# only while the stat of every original is the one before it was read.
_CODEX_MEMO_LOCK = threading.Lock()
#: key -> (value, places, met, size, `TranscriptReader.good_until`)
_CODEX_MEMO = collections.OrderedDict()
_CODEX_MEMO_CAP = 4
_CODEX_MEMO_MAX_BYTES = 64 * 1024 * 1024
_CODEX_MEMO_BYTES = 0
_CODEX_MEMO_EVICTIONS = 0
_CODEX_MEMO_FALLBACKS = 0
_CODEX_INFLIGHT = {}
_CODEX_MEMO_EPOCH = 0


class _CodexFlight:
    __slots__ = ("event", "result", "met", "error")

    def __init__(self):
        self.event = threading.Event()
        self.result = None
        self.met = (None, None)
        self.error = None


def reset_codex_conversation_caches() -> None:
    """Forget what was built from conversations, for tests and measurement
    runs. A build that is still running keeps its answer to itself."""
    global _CODEX_MEMO_EPOCH, _CODEX_MEMO_BYTES
    global _CODEX_MEMO_EVICTIONS, _CODEX_MEMO_FALLBACKS
    with _CODEX_MEMO_LOCK:
        _CODEX_MEMO.clear()
        _CODEX_MEMO_BYTES = 0
        _CODEX_MEMO_EVICTIONS = 0
        _CODEX_MEMO_FALLBACKS = 0
        _CODEX_MEMO_EPOCH += 1


def _codex_memo_drop(key) -> None:
    """Forget one entry. The caller holds the lock."""
    global _CODEX_MEMO_BYTES
    entry = _CODEX_MEMO.pop(key, None)
    if entry is not None:
        _CODEX_MEMO_BYTES -= entry[3]


def codex_conversation_cache_stats():
    """Retained-byte evidence for Codex conversation reuse."""
    with _CODEX_MEMO_LOCK:
        return MappingProxyType({
            "outlineEstimatedBytes": int(_CODEX_MEMO_BYTES),
            "outlineMaxBytes": int(_CODEX_MEMO_MAX_BYTES),
            "outlineEntryCount": len(_CODEX_MEMO),
            "outlineMaxEntries": int(_CODEX_MEMO_CAP),
            "outlineEvictionCount": int(_CODEX_MEMO_EVICTIONS),
            "outlineFallbackCount": int(_CODEX_MEMO_FALLBACKS),
        })


def _codex_revision(reader, conversation_key) -> tuple | None:
    """What the text of a conversation is kept under, or None when it cannot
    be told. The newest record is part of it: an account's list has no revision
    of its own, and a conversation that waits for its derivation has its old
    one."""
    row = reader.execute(
        "SELECT render_revision FROM codex_conversation_rollups "
        "WHERE conversation_key = ?", (conversation_key,)).fetchone()
    if row is None:
        return None
    events = reader.execute(
        "SELECT COUNT(*), MAX(id) FROM codex_conversation_events "
        "WHERE conversation_key = ?", (conversation_key,)).fetchone()
    return (reader.identity, reader.account, conversation_key, *row, *events)


def _codex_memoized(reader, conversation_key: str, key: tuple | None, build):
    """``build()``, or what it gave for the same key before."""
    global _CODEX_MEMO_BYTES, _CODEX_MEMO_EVICTIONS, _CODEX_MEMO_FALLBACKS
    if key is None:
        return build()
    places = reader.places(conversation_key)
    # A store session must not wait for another request's read.
    reader.end_unit()
    with _CODEX_MEMO_LOCK:
        hit = _CODEX_MEMO.get(key)
        if hit is not None:
            if hit[1] == places and time.monotonic() < hit[4]:
                _CODEX_MEMO.move_to_end(key)
                reader.take_over(conversation_key, hit[2])
                return hit[0]
            _codex_memo_drop(key)
        flight = _CODEX_INFLIGHT.get(key)
        producer = flight is None
        if producer:
            flight = _CODEX_INFLIGHT[key] = _CodexFlight()
            epoch = _CODEX_MEMO_EPOCH
    if not producer:
        flight.event.wait()
        try:
            if flight.error is not None:
                raise flight.error
            reader.take_over(conversation_key, flight.met)
            return flight.result
        finally:
            # The raised error's traceback holds this frame. A frame that
            # still held the flight would close a cycle, which the dashboard
            # may never free (#1104), and everything the build had read
            # would stay with it.
            del flight
    try:
        value = build()
    except BaseException as exc:
        with _CODEX_MEMO_LOCK:
            flight.error = exc
            _CODEX_INFLIGHT.pop(key, None)
            flight.event.set()
        del flight      # as the waiter above
        raise
    size = retained_size_bytes((key, value), stop_after=_CODEX_MEMO_MAX_BYTES)
    with _CODEX_MEMO_LOCK:
        flight.result, flight.met = value, reader.met(conversation_key)
        if epoch == _CODEX_MEMO_EPOCH:
            if size > _CODEX_MEMO_MAX_BYTES:
                _CODEX_MEMO_FALLBACKS += 1
            else:
                while _CODEX_MEMO and (
                        len(_CODEX_MEMO) >= _CODEX_MEMO_CAP
                        or _CODEX_MEMO_BYTES + size > _CODEX_MEMO_MAX_BYTES):
                    _codex_memo_drop(next(iter(_CODEX_MEMO)))
                    _CODEX_MEMO_EVICTIONS += 1
                _CODEX_MEMO[key] = (value, places, flight.met, size,
                                    reader.good_until(conversation_key))
                _CODEX_MEMO_BYTES += size
        _CODEX_INFLIGHT.pop(key, None)
        flight.event.set()
    return value


def get_codex_conversation_outline(
    reader, conversation_key: str, *, effective_speed: str
) -> dict:
    """Outline envelope (§5.6): one ``turns[]`` entry per canonical item (label
    via the shared first-non-blank-line helper), plus stats, file touches, and
    child summaries.

    The outline stays TURN-granular: ``turns[].item_key`` remains a turn key,
    which is still valid because it is segment 0's key.

    Turn-granular keys alone are not sufficient, though (#463 S1). On a cold
    jump ``loadToTarget`` resolves the target through the outline and does
    nothing when the identifier is absent, and outline membership carried only
    folded-item aliases — no segment keys at all — so a deep link into any
    segment but a turn's first would silently fail to navigate. Each turn
    therefore also carries ``segment_item_keys``, where entry ``i`` is the key of
    segment ``i``.

    That channel is deliberately DISTINCT from ``member_item_keys``. Putting
    segment keys there would make ``loadToTarget``'s "is it already loaded" test
    report true for a segment that has not been fetched, so the drain would never
    run and the jump would land nowhere. Membership for navigation and membership
    for "this item subsumes that key" are different relations.
    """
    undecodable_keys = undecodable_codex_conversation_keys(reader)
    _require_pricing(reader, effective_speed)
    revision = _codex_revision(reader, conversation_key)
    seq = reader.execute(
        "SELECT value FROM cache_db.cache_meta "
        "WHERE key='codex_accounting_mutation_seq'").fetchone()
    # #850 §4.9. The counters are writer-owned, and the thread-update trigger
    # advances the accounting one only for a thread with an accounting or alias
    # path — so a message-only child's later corruption, or its repair, would
    # leave a warm key unchanged. The request's set is what makes both miss.
    key = revision and ("outline", *revision, int(seq[0]) if seq else 0,
                        effective_speed,
                        codex_pricing_identity(current_pricing_snapshot()),
                        undecodable_keys)
    body = _codex_memoized(
        reader, conversation_key, key, lambda: _outline_envelope(
            reader, conversation_key, effective_speed=effective_speed,
            undecodable_keys=undecodable_keys))
    if body["status"] != "ok":
        return body
    return {**body, **_state_of(reader, conversation_key)}


def _outline_envelope(
    reader, conversation_key: str, *, effective_speed: str,
    undecodable_keys: "frozenset[str]" = frozenset(),
) -> dict:
    indexed = reader.codex_indexed(conversation_key)
    if indexed is None:
        return _absent(reader, conversation_key, turns=[], files=[],
                       children=[])
    total_cost, tokens = _conversation_totals(
        reader, conversation_key, effective_speed)
    children = _children_of(
        reader, conversation_key, effective_speed,
        undecodable_keys=undecodable_keys)
    content = reader.codex_content(conversation_key, shape=_outline_facts)
    rows = [_outline_row(row, content[row.source_path, row.line_offset])
            for row in _readable(indexed, content)]
    detail_bytes = indexed.detail_bytes
    derivation = _outline_derivation(content)
    kept, _suppressed = kern.pair_mirrors(rows, **kern.MARKED_REASONING)
    items = kern.canonical_items(kept)
    segment_keys: dict[int, list[str]] = {}
    fold_groups: list[list[tuple[str, int]]] = []
    segment_index = _build_segment_index(
        conversation_key, items, detail_bytes, segmented=True, fold_groups=True)
    for entry in segment_index:
        segment_keys.setdefault(entry["_item_index"], []).append(entry["item_key"])
        fold_groups.extend(entry["_fold_groups"])
    call_by_position = landmarks.fold_owner_by_position(fold_groups)
    outcome_positions = _outline_outcome_positions(rows)
    # A failing outcome row is charged to the `tool_call` it folds into, so the
    # same failure cannot be counted twice when a call and its output both carry
    # one, and so a turn's `tools` entry can say WHICH call failed.
    failed_calls = _outline_failing_calls(
        derivation, outcome_positions, call_by_position)
    turns: list[dict] = []
    kind_totals: dict[str, int] = {}
    tool_counts: dict[str, int] = {}
    models: dict[str, int] = {}
    # Keyed on the ITEM index, which is what _build_segment_index records. Using
    # ``len(turns)`` would be correct only for as long as this loop appends a
    # turn for every item without exception; a later ``continue`` would misalign
    # every subsequent turn's segment keys, and the plausible-looking
    # ``[item_key]`` fallback would hide it by returning a well-formed answer.
    for index, it in enumerate(items):
        meta = _item_meta(it)
        anchor_text = _row_display(it["anchor_row"])
        if meta is not None:
            label = _META_LABEL_TEXT.get(meta["meta_label"], "Harness context")
        else:
            # Built from anchor-row TEXT, which is why it does not reach
            # `_display_chain` and has to clean through the shared helper here
            # (§5.1). A label with no recognized markup passes through byte for
            # byte, so this cannot move an ordinary prose label.
            label = _clean_outline_label(
                _first_nonblank_line(_strip_ansi(anchor_text))) if anchor_text else ""
        kinds: dict[str, int] = {}
        tools: list[dict] = []
        tool_slot: dict[str | None, int] = {}
        tool_call_count = 0
        first_failure_name: str | None = None
        thinking: list[str] = []
        for r in it["rows"]:
            kinds[r.kind] = kinds.get(r.kind, 0) + 1
            kind_totals[r.kind] = kind_totals.get(r.kind, 0) + 1
            position = (r.source_path, r.line_offset)
            if r.kind == "tool_call":
                tool_call_count += 1
                name = _tool_call_name(r)
                failed = position in failed_calls
                if failed and first_failure_name is None:
                    first_failure_name = name
                if name is not None:
                    tool_counts[name] = tool_counts.get(name, 0) + 1
                slot = tool_slot.get(name)
                if slot is None:
                    tool_slot[name] = len(tools)
                    tools.append({"name": name, "is_error": failed})
                elif failed:
                    tools[slot]["is_error"] = True
            elif r.kind == "reasoning":
                thinking.extend(derivation.headings_by_position.get(position, ()))
        item_key = _item_key_for_item(conversation_key, it)
        turn = {
            "item_key": item_key,
            "member_item_keys": _member_item_keys(conversation_key, it),
            "segment_item_keys": segment_keys.get(index, [item_key]),
            "label": label,
            "timestamp_utc": it["anchor_row"].timestamp_utc,
            "kinds": kinds,
        }
        # Additive, and only where there is something to say: a turn with no
        # calls publishes neither an empty array nor a zero count, matching how
        # the Claude outline omits `tools` and `thinking`.
        if tools:
            turn["tools"] = tools
            turn["tool_call_count"] = tool_call_count
            turn["first_failure_name"] = first_failure_name
        if thinking:
            turn["thinking"] = thinking
        item_model = _item_model(it) if _item_kind(it) == "assistant" else None
        if item_model:
            turn["model"] = item_model
            models[item_model] = models.get(item_model, 0) + 1
        if meta is not None:
            turn.update(meta)
        turns.append(turn)
    return {
        "status": "ok",
        "conversation_key": conversation_key,
        "turns": turns,
        # Tier 2, deliberately a SEPARATE array (§3.3): `adaptQualifiedOutline`
        # derives `stats.turns.{human,assistant,tool_result,meta}` by filtering
        # `turns[]` on kind, so putting landmarks there would inflate counts
        # meant to describe the conversation's structure.
        "landmarks": _build_landmarks(
            segment_index, derivation, failed_calls),
        "stats": {
            "items": len(items), "kinds": kind_totals,
            "cost_usd": total_cost, "tokens": tokens,
            "tool_counts": tool_counts, "models": models,
            "duration_seconds": _conversation_duration_seconds(rows),
            "error_count": _outline_error_count(
                failed_calls, outcome_positions, derivation),
        },
        "files": _conversation_files(segment_index, derivation),
        "children": children,
    }


# ── browse (§6.1) ─────────────────────────────────────────────────────────────


def _is_fork(fields: dict) -> bool:
    parent = fields.get("parent_thread_id")
    return bool(parent) and parent != fields.get("native_thread_id")


def _browse_row(
    conn, conversation_key: str, effective_speed: str,
    fields: dict, *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> dict:
    return _browse_row_from_fields(
        conversation_key, fields,
        cost_usd=_conversation_total_cost(conn, conversation_key, effective_speed),
        parent=_parent_of(
            conn, conversation_key, undecodable_keys=undecodable_keys),
    )


def _browse_row_from_fields(
    conversation_key: str, fields: dict, *, cost_usd: float, parent,
) -> dict:
    return {
        "conversation_key": conversation_key,
        "title": _display_chain(fields),
        "project_key": fields["project_key"],
        "project_label": fields["project_label"],
        "started_utc": fields["started"],
        "last_activity_utc": fields["last"],
        "count": fields["item_count"],
        "cost_usd": cost_usd,
        "models": list(fields["models"]),
        "parent": parent,
        "is_fork": _is_fork(fields),
    }


def _browse_facets(rows: list[dict]) -> dict:
    """Projects grouped by opaque ``project_key`` (S3 collision-safe — same-label
    distinct roots never merge), models by native model name (§6.1)."""
    projects: dict[str, list] = {}
    models: dict[str, int] = {}
    for row in rows:
        pkey = row["project_key"]
        if pkey:
            entry = projects.setdefault(pkey, [row["project_label"], 0])
            entry[1] += 1
        for model in row["models"] or []:
            models[model] = models.get(model, 0) + 1
    project_facets = [
        {"project_key": pkey, "project_label": label, "count": count}
        for pkey, (label, count) in sorted(
            projects.items(), key=lambda kv: ((kv[1][0] or ""), kv[0]))
    ]
    model_facets = [
        {"model": model, "count": count} for model, count in sorted(models.items())
    ]
    return {"projects": project_facets, "models": model_facets}


def _recent_sort_key(row: dict):
    return (row["last_activity_utc"] or "", row["conversation_key"])


def _paginate_rows(rows: list[dict], *, cursor: str | None, limit: int):
    lo = 0
    if cursor is not None:
        keys = [r["conversation_key"] for r in rows]
        if cursor in keys:
            lo = keys.index(cursor) + 1
    window = rows[lo:lo + limit] if limit else rows[lo:]
    has_more = (lo + len(window)) < len(rows)
    next_cursor = window[-1]["conversation_key"] if (window and has_more) else None
    page = {"total": len(rows), "returned": len(window), "cursor": next_cursor}
    return window, page


def _facets_from_fields(fields_rows: list[tuple[str, dict]]) -> dict:
    return _browse_facets([
        {
            "project_key": fields["project_key"],
            "project_label": fields["project_label"],
            "models": list(fields["models"]),
        }
        for _conversation_key, fields in fields_rows
    ])


def _stored_browse_facets(
    conn: sqlite3.Connection,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> dict:
    """Project and model facets from the persisted rollups.

    A conversation in the request's set contributes no project facet: its
    stored attribution predates the corruption and no write repairs it, so
    counting it would publish a project membership the detail route no longer
    shows. Its models still count, because the model list is not derived from
    the thread's metadata.
    """
    fields_rows = []
    # #862 I8o: a retained store repeats a handful of model lists across
    # thousands of rollups, and parsing each row's copy was a tenth of a
    # browse request. A parse is pure and the fold only reads the list, so one
    # parse per distinct value within the request is the same answer.
    parsed_models: dict = {}
    for conversation_key, project_key, project_label, models_json in conn.execute(
        "SELECT conversation_key, project_key, project_label, models_json "
        "FROM codex_conversation_rollups"
    ):
        if conversation_key in undecodable_keys:
            project_key = project_label = None
        if not models_json:
            models = []
        else:
            models = parsed_models.get(models_json)
            if models is None:
                try:
                    parsed = json.loads(models_json)
                    models = parsed if isinstance(parsed, list) else []
                except (TypeError, json.JSONDecodeError):
                    models = []
                parsed_models[models_json] = models
        fields_rows.append((conversation_key, {
            "project_key": project_key,
            "project_label": project_label,
            "models": models,
        }))
    return _facets_from_fields(fields_rows)


def _stored_filter_sql(
    alias: str, project_key: str | None, model: str | None,
    undecodable_keys: "frozenset[str]" = frozenset(),
):
    """The stored page's WHERE clause, and its exclusion of the request's set.

    The exclusion rides on the PROJECT filter only. Under an active project
    filter a member must be neither counted under its stale project, nor
    returned by that filter, nor used as that filter's cursor row; an
    unfiltered page still lists it, with NULL attribution.
    """
    clauses = []
    params = []
    if project_key is not None:
        clauses.append(f"{alias}.project_key = ?")
        params.append(project_key)
        if undecodable_keys:
            clauses.append(
                f"cctally_codex_undecodable({alias}.conversation_key) = 0")
    if model is not None:
        # models_json is the writer's canonical JSON array.  Searching for the
        # complete JSON string literal is exact and does not require JSON1.
        clauses.append(f"instr(COALESCE({alias}.models_json, ''), ?) > 0")
        params.append(json.dumps(model))
    return (" AND ".join(clauses) if clauses else "1"), params


# ── #862 I8o: exact reuse of browse page costs ────────────────────────────────
#
# The browser re-requests page 1 of the Codex rail after every change signal,
# and each request priced every accounting row of its page: 17,444 rows, 65% of
# the request's 58.9 ms of CPU at full size, although a change touches one
# conversation. A page cost is now retained per conversation and served again
# only while #582's accounting ledger PROVES its rows unchanged:
#
# - The basis is the accounting table's physical store (path, device, inode,
#   schema cookie, incarnation id), the pricing kernel and snapshot (by
#   identity, plus the Codex pricing hash for an in-place edit) and the speed
#   selector. Any difference drops everything.
# - The retained state names the ledger head it is valid at. A newer head is
#   consumed only when its rows are contiguous from that head and carry no
#   ``full`` marker; a gap (a pruned prefix), a ``full`` row, a regression or
#   more than ``_PAGE_COST_MAX_DIRTY_PATHS`` dirty paths drops everything.
# - A dirty (root, path) invalidates every retained conversation that had a
#   row there (a deletion, or a row moved away) and every conversation that
#   has one there now (an append, or a row moved in). Every row change of a
#   semantic column, ``conversation_key`` and ``account_key`` among them,
#   writes its path to the ledger in the writer's own transaction.
# - An account-scoped connection shadows the table with a TEMP view; it is
#   never served and never fills the retention, and neither is any connection
#   whose table or ledger cannot be named exactly.
#
# A miss prices only the missing conversations, each in the cold read's own
# row order (``conversation_key, id``), so every float sum is bit-identical.
#
# Memory: at most ``_PAGE_COST_MAX_ENTRIES`` conversations and
# ``_PAGE_COST_MAX_BYTES`` retained bytes, least recently used first out; a
# conversation whose entry would exceed ``_PAGE_COST_MAX_ENTRY_BYTES`` is
# priced but not retained.
_PAGE_COST_LOCK = threading.Lock()
_PAGE_COST_ENTRIES: "collections.OrderedDict[str, tuple[float, frozenset]]" = (
    collections.OrderedDict())
_PAGE_COST_SIZES: dict[str, int] = {}
_PAGE_COST_STATE: dict = {"basis": None, "seq": None}
_PAGE_COST_BYTES = 0
_PAGE_COST_EVICTIONS = 0
_PAGE_COST_FALLBACKS = 0
_PAGE_COST_MAX_ENTRIES = 2048
_PAGE_COST_MAX_BYTES = 4 * 1024 * 1024
_PAGE_COST_MAX_ENTRY_BYTES = 64 * 1024
_PAGE_COST_MAX_DIRTY_PATHS = 512
_PAGE_COST_MAX_LEDGER_ROWS = 5_000
#: The longest ledger span the reuse reads (#862 F4). A prune of the path log,
#: even a batched one that stops partway through a sequence, never touches a
#: sequence newer than its head minus its retained tail
#: (``_cctally_cache.CODEX_CHANGE_LOG_RETAIN_SEQUENCES``, which this must not
#: exceed; tested), so within this span the first sequence is complete.
_PAGE_COST_MAX_SEQUENCE_SPAN = 5_000


def _page_cost_reset_locked(basis, seq) -> None:
    global _PAGE_COST_BYTES
    _PAGE_COST_ENTRIES.clear()
    _PAGE_COST_SIZES.clear()
    _PAGE_COST_BYTES = 0
    _PAGE_COST_STATE["basis"] = basis
    _PAGE_COST_STATE["seq"] = seq


def _page_cost_note_fallback() -> None:
    global _PAGE_COST_FALLBACKS
    with _PAGE_COST_LOCK:
        _PAGE_COST_FALLBACKS += 1


def page_cost_cache_stats() -> dict:
    """Retained-byte evidence for the browse page-cost reuse."""
    with _PAGE_COST_LOCK:
        return {
            "pageCostEstimatedBytes": int(_PAGE_COST_BYTES),
            "pageCostMaxBytes": int(_PAGE_COST_MAX_BYTES),
            "pageCostEntryCount": len(_PAGE_COST_ENTRIES),
            "pageCostMaxEntries": int(_PAGE_COST_MAX_ENTRIES),
            "pageCostEvictionCount": int(_PAGE_COST_EVICTIONS),
            "pageCostFallbackCount": int(_PAGE_COST_FALLBACKS),
        }


#: The revision probe and the ledger read, one literal statement per schema
#: that can hold the accounting table: a bare cache connection holds it in
#: ``main``, a conversations connection reaches it as ``cache_db``.
_PAGE_COST_REVISION_SQL = {
    "main": (
        "SELECT (SELECT COUNT(*) FROM sqlite_temp_master "
        "        WHERE name='codex_session_entries'), "
        "(SELECT COUNT(*) FROM main.sqlite_master "
        " WHERE name='codex_session_entries'), "
        "(SELECT COUNT(*) FROM main.sqlite_master "
        " WHERE type='table' AND name='codex_session_entries'), "
        "(SELECT COUNT(*) FROM main.sqlite_master "
        " WHERE type='table' AND name='codex_accounting_change_log'), "
        "(SELECT value FROM main.cache_meta "
        " WHERE key='codex_accounting_mutation_seq'), "
        "(SELECT value FROM main.cache_meta "
        " WHERE key='cache_incarnation_id')"),
    "cache_db": (
        "SELECT (SELECT COUNT(*) FROM sqlite_temp_master "
        "        WHERE name='codex_session_entries'), "
        "(SELECT COUNT(*) FROM main.sqlite_master "
        " WHERE name='codex_session_entries'), "
        "(SELECT COUNT(*) FROM cache_db.sqlite_master "
        " WHERE type='table' AND name='codex_session_entries'), "
        "(SELECT COUNT(*) FROM cache_db.sqlite_master "
        " WHERE type='table' AND name='codex_accounting_change_log'), "
        "(SELECT value FROM cache_db.cache_meta "
        " WHERE key='codex_accounting_mutation_seq'), "
        "(SELECT value FROM cache_db.cache_meta "
        " WHERE key='cache_incarnation_id')"),
}
_PAGE_COST_CHANGES_SQL = {
    "main": (
        "SELECT mutation_seq, change_kind, source_root_key, source_path "
        "FROM main.codex_accounting_change_log "
        "WHERE mutation_seq > ? ORDER BY mutation_seq, seq LIMIT ?"),
    "cache_db": (
        "SELECT mutation_seq, change_kind, source_root_key, source_path "
        "FROM cache_db.codex_accounting_change_log "
        "WHERE mutation_seq > ? ORDER BY mutation_seq, seq LIMIT ?"),
}


def _page_cost_revision(conn: sqlite3.Connection, effective_speed: str):
    """``(schema, basis, ledger head)`` of the accounting rows ``conn`` reads,
    or ``None`` when no retained cost may be trusted for it."""
    try:
        files = {row[1]: row[2] for row in conn.execute("PRAGMA database_list")}
        schema = "cache_db" if "cache_db" in files else "main"
        (shadowed, in_main, in_schema, ledger, seq,
         incarnation) = conn.execute(_PAGE_COST_REVISION_SQL[schema]).fetchone()
        if (shadowed or not in_schema or not ledger or seq is None
                or (schema != "main" and in_main)):
            return None
        cookie = int(conn.execute(
            f"PRAGMA {schema}.schema_version").fetchone()[0])
        path = files.get(schema) or ""
        if not path:
            return None
        st = os.stat(path)
        # The snapshot the pricing kernel reads, through the kernel's own
        # module: a second load of the pricing module under another name
        # must not make this compare a snapshot the kernel never consults.
        kernel = _calculate_codex_entry_cost
        snapshot = kernel.__globals__.get(
            "current_pricing_snapshot", current_pricing_snapshot)()
        basis = (
            os.path.realpath(path), int(st.st_dev), int(st.st_ino), cookie,
            incarnation, kernel, snapshot, codex_pricing_identity(snapshot),
            effective_speed,
        )
        return schema, basis, int(seq)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return None


def _page_cost_dirty_paths(conn, schema: str, last_seq: int, seq: int):
    """The (root, path) pairs the ledger dirtied in ``(last_seq, seq]``, or
    ``None`` when the ledger cannot prove that set complete."""
    if seq - last_seq > _PAGE_COST_MAX_SEQUENCE_SPAN:
        return None
    changes = conn.execute(
        _PAGE_COST_CHANGES_SQL[schema],
        (last_seq, _PAGE_COST_MAX_LEDGER_ROWS + 1),
    ).fetchall()
    if (not changes or len(changes) > _PAGE_COST_MAX_LEDGER_ROWS
            or int(changes[0][0]) != last_seq + 1
            or int(changes[-1][0]) != seq
            or any(row[1] != "path" for row in changes)):
        return None
    dirty = {(str(root or ""), str(path)) for _s, _k, root, path in changes
             if path}
    if len(dirty) > _PAGE_COST_MAX_DIRTY_PATHS:
        return None
    return dirty


def _page_cost_conversations_in(conn, dirty) -> set:
    """Conversations that hold a row in a dirty (root, path) now."""
    keys = set()
    paths = sorted({path for _root, path in dirty})
    for start in range(0, len(paths), 256):
        chunk = paths[start:start + 256]
        placeholders = ",".join("?" for _ in chunk)
        for key, root, path in conn.execute(
            "SELECT DISTINCT conversation_key, COALESCE(source_root_key, ''), "
            "source_path FROM codex_session_entries "
            f"WHERE source_path IN ({placeholders})", chunk,
        ):
            if key is not None and (root, path) in dirty:
                keys.add(key)
    return keys


def _priced_page_costs(conn, conversation_keys, effective_speed):
    """The cold page read: each conversation's rows priced in
    ``conversation_key, id`` order, with the (root, path) set they came from."""
    placeholders = ",".join("?" for _ in conversation_keys)
    totals = {key: 0.0 for key in conversation_keys}
    paths: dict[str, set] = {key: set() for key in conversation_keys}
    for ck, model, inp, cin, out, rout, tier, root, path in conn.execute(
        "SELECT conversation_key, model, input_tokens, cached_input_tokens, "
        "output_tokens, reasoning_output_tokens, service_tier, "
        "COALESCE(source_root_key, ''), source_path FROM codex_session_entries "
        f"WHERE conversation_key IN ({placeholders}) "
        "ORDER BY conversation_key, id",
        conversation_keys,
    ):
        totals[ck] += _calculate_codex_entry_cost(
            model or "", inp or 0, cin or 0, out or 0, rout or 0,
            speed=codex_entry_speed(effective_speed, tier))
        paths[ck].add((root, path))
    return totals, paths


def _page_cost_advance(conn, revision) -> bool:
    """Bring the retained state to ``revision``; False when this request must
    neither read nor fill it (another request moved it meanwhile)."""
    schema, basis, seq = revision
    with _PAGE_COST_LOCK:
        state_basis = _PAGE_COST_STATE["basis"]
        state_seq = _PAGE_COST_STATE["seq"]
        if state_basis != basis or state_seq is None or seq < state_seq:
            _page_cost_reset_locked(basis, seq)
            return True
        if seq == state_seq:
            return True
    try:
        dirty = _page_cost_dirty_paths(conn, schema, state_seq, seq)
        current = (set() if dirty is None
                   else _page_cost_conversations_in(conn, dirty))
    except sqlite3.Error:
        dirty = None
    with _PAGE_COST_LOCK:
        if (_PAGE_COST_STATE["basis"] != basis
                or _PAGE_COST_STATE["seq"] != state_seq):
            return (_PAGE_COST_STATE["basis"] == basis
                    and _PAGE_COST_STATE["seq"] == seq)
        if dirty is None:
            _page_cost_reset_locked(basis, seq)
            return True
        stale = current | {
            key for key, (_cost, held) in _PAGE_COST_ENTRIES.items()
            if not held.isdisjoint(dirty)}
        for key in stale:
            _page_cost_drop_locked(key)
        _PAGE_COST_STATE["seq"] = seq
        return True


def _page_cost_drop_locked(key: str) -> None:
    global _PAGE_COST_BYTES
    if _PAGE_COST_ENTRIES.pop(key, None) is not None:
        _PAGE_COST_BYTES -= _PAGE_COST_SIZES.pop(key, 0)


def _page_cost_store_locked(key: str, cost: float, held: frozenset) -> None:
    global _PAGE_COST_BYTES, _PAGE_COST_EVICTIONS
    entry = (cost, held)
    size = retained_size_bytes(entry, stop_after=_PAGE_COST_MAX_ENTRY_BYTES)
    if size > _PAGE_COST_MAX_ENTRY_BYTES:
        return
    _page_cost_drop_locked(key)
    _PAGE_COST_ENTRIES[key] = entry
    _PAGE_COST_SIZES[key] = size
    _PAGE_COST_BYTES += size
    while _PAGE_COST_ENTRIES and (
            len(_PAGE_COST_ENTRIES) > _PAGE_COST_MAX_ENTRIES
            or _PAGE_COST_BYTES > _PAGE_COST_MAX_BYTES):
        oldest = next(iter(_PAGE_COST_ENTRIES))
        _page_cost_drop_locked(oldest)
        _PAGE_COST_EVICTIONS += 1


def _page_costs(
    conn: sqlite3.Connection, conversation_keys: list[str], effective_speed: str,
) -> dict[str, float]:
    if not conversation_keys:
        return {}
    revision = _page_cost_revision(conn, effective_speed)
    if revision is None or not _page_cost_advance(conn, revision):
        _page_cost_note_fallback()
        return _priced_page_costs(conn, conversation_keys, effective_speed)[0]
    _schema, basis, seq = revision
    found: dict[str, float] = {}
    with _PAGE_COST_LOCK:
        if (_PAGE_COST_STATE["basis"] == basis
                and _PAGE_COST_STATE["seq"] == seq):
            for key in conversation_keys:
                entry = _PAGE_COST_ENTRIES.get(key)
                if entry is not None:
                    _PAGE_COST_ENTRIES.move_to_end(key)
                    found[key] = entry[0]
    missing = [key for key in conversation_keys if key not in found]
    if missing:
        priced, paths = _priced_page_costs(conn, missing, effective_speed)
        with _PAGE_COST_LOCK:
            if (_PAGE_COST_STATE["basis"] == basis
                    and _PAGE_COST_STATE["seq"] == seq):
                for key in missing:
                    _page_cost_store_locked(
                        key, priced[key], frozenset(paths[key]))
        found.update(priced)
    return {key: found[key] for key in conversation_keys}


@contextlib.contextmanager
def _stored_undecodable_membership(
    conn: sqlite3.Connection, undecodable_keys: "frozenset[str]",
):
    """Install the stored page's request-bounded membership predicate.

    Only one membership bit crosses the SQL boundary; the raw unscoped read's
    attribution values never do. Key cardinality consumes no host parameters,
    registration executes no SQL, and cleanup prevents a later request from
    seeing this request's frozen set.
    """
    if not undecodable_keys:
        yield
        return
    frozen = frozenset(undecodable_keys)
    conn.create_function(
        "cctally_codex_undecodable", 1,
        lambda conversation_key: int(conversation_key in frozen),
        deterministic=True,
    )
    try:
        yield
    finally:
        conn.create_function("cctally_codex_undecodable", 1, None)


def _stored_browse_page(
    conn: sqlite3.Connection, *, effective_speed: str,
    project_key: str | None, model: str | None, limit: int,
    cursor: str | None, undecodable_keys: "frozenset[str]" = frozenset(),
):
    membership = undecodable_keys if project_key is not None else frozenset()
    with _stored_undecodable_membership(conn, membership):
        return _stored_browse_page_queries(
            conn, effective_speed=effective_speed, project_key=project_key,
            model=model, limit=limit, cursor=cursor,
            undecodable_keys=undecodable_keys)


def _stored_browse_page_queries(
    conn: sqlite3.Connection, *, effective_speed: str,
    project_key: str | None, model: str | None, limit: int,
    cursor: str | None, undecodable_keys: "frozenset[str]" = frozenset(),
):
    where_sql, filter_params = _stored_filter_sql(
        "r", project_key, model, undecodable_keys)
    total = conn.execute(
        f"SELECT COUNT(*) FROM codex_conversation_rollups r WHERE {where_sql}",
        filter_params,
    ).fetchone()[0]

    cursor_row = None
    if cursor is not None:
        cursor_where, cursor_params = _stored_filter_sql(
            "c", project_key, model, undecodable_keys)
        cursor_row = conn.execute(
            "SELECT COALESCE(c.last_activity_utc, ''), c.conversation_key "
            "FROM codex_conversation_rollups c "
            f"WHERE c.conversation_key = ? AND {cursor_where}",
            [cursor, *cursor_params],
        ).fetchone()

    page_where = [where_sql]
    page_params = list(filter_params)
    if cursor_row is not None:
        cursor_last, cursor_key = cursor_row
        page_where.append(
            "(COALESCE(r.last_activity_utc, '') < ? OR "
            "(COALESCE(r.last_activity_utc, '') = ? AND r.conversation_key < ?))")
        page_params.extend((cursor_last, cursor_last, cursor_key))

    # Keep native/parent enrichment inside the page statement. A LEFT JOIN
    # against the compound last-good view materializes retained history;
    # correlated probes push these predicates into its indexed branches.
    # The scalar parent lookup follows the detail reader's same-root lookup.
    parent_key_sql = (
        "(SELECT pt.conversation_key FROM codex_conversation_threads pt "
        "WHERE pt.source_root_key = r.source_root_key "
        "AND pt.native_thread_id = r.parent_thread_id "
        "AND pt.conversation_key != r.conversation_key LIMIT 1)"
    )
    # #862 I8g: the page is chosen first, from the rollup rows alone, and only
    # its rows are enriched. With the ORDER BY on the enriched statement,
    # SQLite evaluated the three correlated probes of the compound views for
    # EVERY retained conversation before sorting and keeping 51 of them:
    # 764 ms of the 808 ms a browse request cost at full size (2,780
    # conversations). The derived table is a LIMIT subquery on the left of a
    # join, so it is never flattened; its order key is the outer order key and
    # `conversation_key` is unique, so the same rows come back in the same
    # order. `pr` matches at most one row (its key is the primary key).
    order_sql = ("COALESCE(r.last_activity_utc, '') DESC, "
                 "r.conversation_key DESC")
    page_sql = (
        "SELECT r.* FROM codex_conversation_rollups r "
        f"WHERE {' AND '.join(page_where)} ORDER BY {order_sql}"
    )
    if limit:
        page_sql += " LIMIT ?"
        page_params.append(limit + 1)
    sql = (
        "SELECT r.conversation_key, r.item_count, r.started_utc, "
        "r.last_activity_utc, r.project_key, r.project_label, r.models_json, "
        "r.title, r.parent_thread_id, r.source_root_key, "
        "(SELECT t.native_thread_id FROM codex_conversation_threads t "
        "WHERE t.conversation_key = r.conversation_key), "
        f"{parent_key_sql}, pr.title, pr.project_label, r.parent_thread_id "
        f"FROM ({page_sql}) AS r "
        "LEFT JOIN codex_conversation_rollups pr "
        f"ON pr.conversation_key = {parent_key_sql} "
        f"ORDER BY {order_sql}"
    )
    raw_rows = list(conn.execute(sql, page_params))
    has_more = bool(limit and len(raw_rows) > limit)
    if has_more:
        raw_rows = raw_rows[:limit]

    keys = [row[0] for row in raw_rows]
    costs = _page_costs(conn, keys, effective_speed)
    rows = []
    for row in raw_rows:
        (conversation_key, item_count, started, last, row_project_key,
         project_label, models_json, title, parent_thread_id, source_root_key,
         native_thread_id, parent_key, parent_title, parent_project_label,
         parent_native_thread_id) = row
        try:
            parsed = json.loads(models_json) if models_json else []
            models = parsed if isinstance(parsed, list) else []
        except (TypeError, json.JSONDecodeError):
            models = []
        if conversation_key in undecodable_keys:
            row_project_key = project_label = None
        fields = {
            "item_count": item_count,
            "started": started,
            "last": last,
            "project_key": row_project_key,
            "project_label": project_label,
            "models": models,
            "title": title,
            "parent_thread_id": parent_thread_id,
            "source_root_key": source_root_key,
            "native_thread_id": native_thread_id,
        }
        parent = None
        if parent_key is not None:
            if parent_key in undecodable_keys:
                parent_project_label = None
            parent = {
                "conversation_key": parent_key,
                "title": _display_chain({
                    "title": parent_title,
                    "project_label": parent_project_label,
                    "native_thread_id": parent_native_thread_id,
                }),
            }
        rows.append(_browse_row_from_fields(
            conversation_key, fields, cost_usd=costs.get(conversation_key, 0.0),
            parent=parent))
    next_cursor = rows[-1]["conversation_key"] if (rows and has_more) else None
    return rows, {"total": total, "returned": len(rows), "cursor": next_cursor}


def list_codex_conversation_facets(reader) -> dict:
    """Facet-only browse projection; never builds or prices a discarded page."""
    return {"status": "ok", "facets": _stored_browse_facets(
        reader, undecodable_keys=undecodable_codex_conversation_keys(reader))}


def list_codex_conversations(
    reader,
    *,
    effective_speed: str,
    project_key: str | None = None,
    model: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    selected: str | None = None,
) -> dict:
    """Browse envelope (§5.6 / §6.1): a page of conversation rows ordered by last
    activity, with project/model facets. Everything comes from the values stored
    per conversation; no original is read. Facets are computed over the full set
    (before filtering) so filter options stay available."""
    with reader.unit() as conn:
        _require_pricing(conn, effective_speed)
        undecodable_keys = undecodable_codex_conversation_keys(conn)
        facets = _stored_browse_facets(conn, undecodable_keys=undecodable_keys)
        rows, page = _stored_browse_page(
            conn, effective_speed=effective_speed, project_key=project_key,
            model=model, limit=limit, cursor=cursor,
            undecodable_keys=undecodable_keys)
        fields = None if selected is None else _rollup_fields(
            conn, selected, undecodable_keys=undecodable_keys)
        one = None if fields is None else _browse_row(
            conn, selected, effective_speed, fields,
            undecodable_keys=undecodable_keys)
    shown = rows + ([one] if one is not None else [])
    states = reader.source_states([row["conversation_key"] for row in shown])
    for row in shown:
        state = states.get(row["conversation_key"])
        if state is not None:
            row.update(state.fields())
    result = {"status": "ok", "rows": rows, "facets": facets, "page": page}
    if one is not None:
        result["selected"] = one
    return result


# ── search (§6.2) ─────────────────────────────────────────────────────────────


def _search_mode(reader) -> str:
    """``fts``, or ``like`` where this SQLite has no FTS5: then the originals
    are searched themselves (§3.4 / §6.2)."""
    return "fts" if reader.has_fts() else "like"


def _pos_to_item_key_and_order(indexed) -> tuple[dict, list[str]]:
    """``_pos_to_item_key``'s map, plus the segment keys in detail document order.

    Any caller that turns matched POSITIONS back into an ordered anchor list needs
    both halves, and it must take the order from the SAME segment index the map
    came from. Rebuilding the order from ``kern.canonical_items`` instead yields
    turn keys, which agree with the map only for segment 0 — so every hit past the
    first segment of a turn silently disappears.

    Suppressed mirror members fold to their canonical partner's key, so both
    members of a pair share one key and can never double-count.

    Resolving to the turn rather than to the segment is the defect that most
    nearly shipped: search and find derive their anchors here, so a find hit
    would jump to the head of a turn instead of to the matching content.

    ``indexed`` is what the index knows (``CodexIndexed``): the map needs
    positions and keys, not text.
    """
    rows, detail_bytes = indexed.rows, indexed.detail_bytes
    if not rows:
        return {}, []
    conversation_key = rows[0].conversation_key
    partners = kern.pair_mirror_partners(rows, **kern.MARKED_REASONING)
    gone = set(partners)
    items = kern.canonical_items(
        [row for index, row in enumerate(rows) if index not in gone])
    pos_map: dict[tuple, str] = {}
    order: list[str] = []
    for entry in _build_segment_index(
            conversation_key, items, detail_bytes, segmented=True):
        order.append(entry["item_key"])
        for r in entry["_rows"]:
            pos_map[(r.source_path, r.line_offset)] = entry["item_key"]
        # Lifecycle rows produce no block and so belong to no fold group, but
        # they are still physical rows a search hit can name. They resolve to
        # their turn's head segment.
        for r in entry["_lifecycle_rows"]:
            pos_map.setdefault((r.source_path, r.line_offset), entry["item_key"])
    for sup_idx, canon_idx in partners.items():
        sup = rows[sup_idx]
        canon = rows[canon_idx]
        canon_key = pos_map.get((canon.source_path, canon.line_offset))
        if canon_key is not None:
            pos_map[(sup.source_path, sup.line_offset)] = canon_key
    return pos_map, order


def _pos_to_item_key(reader, conversation_key: str) -> dict:
    """Map every physical row ``(source_path, line_offset)`` of a conversation to
    the ``item_key`` of the SEGMENT that contains it (§6.2, #463 S1)."""
    indexed = reader.codex_indexed(conversation_key)
    return {} if indexed is None else _pos_to_item_key_and_order(indexed)[0]


# ── #482 visible render-leaf projection ─────────────────────────────────────

_COMPLETION_EVENT_TYPES = {
    "patch_apply_end",
    "web_search_end",
    "mcp_tool_call_end",
}


def _find_surface(row) -> str | None:
    if row.kind in {"user", "assistant", "reasoning", "meta"}:
        return "body"
    if row.kind == "tool_call":
        return "call"
    if row.kind == "tool_output":
        return "output"
    if row.kind == "event" and row.event_type in _COMPLETION_EVENT_TYPES:
        return "completion"
    return None


def _project_plain_leaves(leaves: list[RenderLeaf]):
    """Project structured-card leaves with a non-searchable visual boundary.

    Native card fields render in separate block/inline containers.  A newline
    between fields prevents a match from crossing that visual boundary while
    keeping each leaf's offsets local to the exact string its React component
    receives.
    """
    text_parts: list[str] = []
    projected: list[ProjectedLeaf] = []
    cursor = 0
    for leaf in leaves:
        if not leaf.text:
            continue
        if text_parts:
            text_parts.append("\n")
            cursor += 1
        start = cursor
        text_parts.append(leaf.text)
        cursor += len(leaf.text)
        projected.append(ProjectedLeaf(leaf.key, start, cursor))
    return "".join(text_parts), tuple(projected)


def _project_markdown_fields(fields: list[tuple[str, str]]):
    text_parts: list[str] = []
    leaves: list[ProjectedLeaf] = []
    cursor = 0
    for field, source in fields:
        if not source:
            continue
        if text_parts:
            text_parts.append("\n")
            cursor += 1
        projected_text, projected_leaves = project_markdown(source)
        text_parts.append(projected_text)
        leaves.extend(
            ProjectedLeaf(f"{field}/{leaf.key}", cursor + leaf.start, cursor + leaf.end)
            for leaf in projected_leaves
        )
        cursor += len(projected_text)
    return "".join(text_parts), tuple(leaves)


def _patch_diff_leaves(files) -> list[RenderLeaf]:
    leaves: list[RenderLeaf] = []
    for file_index, file in enumerate(files or []):
        if not isinstance(file, dict):
            continue
        for field in ("path", "move_path"):
            value = file.get(field)
            if isinstance(value, str) and value:
                leaves.append(RenderLeaf(f"files.{file_index}.{field}", value))
        diff = file.get("unified_diff")
        if not isinstance(diff, str):
            continue
        hunk_index = -1
        row_index = 0
        for line in diff.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            if line.startswith("@@"):
                hunk_index += 1
                row_index = 0
                continue
            if hunk_index < 0 or not line or line.startswith(("--- ", "+++ ", "\\")):
                continue
            if line[0] not in {"+", "-", " "}:
                continue
            leaves.append(RenderLeaf(
                f"files.{file_index}.diff.{hunk_index}.{row_index}", line[1:]))
            row_index += 1
    return leaves


def _json_card_text(value) -> str:
    return value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, indent=2, separators=(",", ": "))


def _project_completion_payload(payload: dict):
    patch = kern.decode_patch_event_card(payload)
    if patch is not None:
        leaves = _patch_diff_leaves(patch.get("files"))
        for field in ("stdout", "stderr"):
            value = patch.get(field)
            if isinstance(value, str) and value:
                leaves.append(RenderLeaf(field, _strip_ansi(value)))
        return _project_plain_leaves(leaves) if leaves else None

    completion = kern.decode_secondary_event_card(payload)
    if completion is None:
        return None
    if completion.get("type") == "web_search_completion":
        leaves: list[RenderLeaf] = []
        for index, result in enumerate(completion.get("results") or []):
            if not isinstance(result, dict):
                continue
            for field in ("title", "domain", "snippet", "ref_id"):
                value = result.get(field)
                if isinstance(value, str) and value:
                    leaves.append(RenderLeaf(f"results.{index}.{field}", value))
        error = completion.get("error")
        if error is not None:
            leaves.append(RenderLeaf("error", _json_card_text(error)))
        return _project_plain_leaves(leaves) if leaves else None
    if completion.get("type") == "mcp_completion":
        leaves = [
            RenderLeaf("arguments", _json_card_text(completion.get("arguments"))),
            RenderLeaf("result", _json_card_text(completion.get("result"))),
        ]
        return _project_plain_leaves(leaves)
    return None


def _project_find_row(row, *, payload: dict | None = None, block: dict | None = None):
    if row.kind == "event" and row.event_type in _COMPLETION_EVENT_TYPES and payload:
        completion = _project_completion_payload(payload)
        if completion is not None:
            return completion
    text = _row_display(row)
    if not text:
        return None
    if row.kind == "meta":
        try:
            detail = json.loads(row.detail_json or "{}")
        except (TypeError, json.JSONDecodeError):
            detail = {}
        meta_kind = detail.get("meta_kind") if isinstance(detail, dict) else None
        if meta_kind == "command":
            return project_plain((RenderLeaf("t0", text),))
        if meta_kind == "context":
            return project_context(text)
        return project_markdown(text)
    if row.kind == "reasoning" and isinstance(block, dict):
        detail = block.get("detail")
        reasoning = detail.get("reasoning") if isinstance(detail, dict) else None
        if isinstance(reasoning, dict):
            visible_headings = block.get("_find_visible_headings")
            if isinstance(visible_headings, list):
                leaves = [
                    RenderLeaf(leaf_key, text)
                    for leaf_key, text in visible_headings
                    if isinstance(leaf_key, str) and isinstance(text, str) and text
                ]
                if leaves:
                    return _project_plain_leaves(leaves)
                if reasoning.get("body") is None:
                    return None
            fields = [
                (field, reasoning[field])
                for field in ("title", "summary", "body")
                if isinstance(reasoning.get(field), str) and reasoning[field]
            ]
            if fields:
                return _project_markdown_fields(fields)
    if row.kind in {"user", "assistant", "reasoning"}:
        return project_markdown(text)
    if row.kind == "tool_output" and isinstance(block, dict):
        detail = block.get("detail")
        card = detail.get("card") if isinstance(detail, dict) else None
        if isinstance(card, dict) and card.get("type") == "terminal":
            output = card.get("output")
            parts = output.get("parts") if isinstance(output, dict) else None
            if isinstance(parts, list):
                stdout = "".join(
                    part.get("text", "") for part in parts
                    if isinstance(part, dict) and part.get("type") == "text"
                    and part.get("stream") != "stderr"
                )
                stderr = "".join(
                    part.get("text", "") for part in parts
                    if isinstance(part, dict) and part.get("type") == "text"
                    and part.get("stream") == "stderr"
                )
                leaves = []
                if stdout:
                    leaves.append(RenderLeaf("stdout", _strip_ansi(stdout)))
                if stderr:
                    leaves.append(RenderLeaf("stderr", _strip_ansi(stderr)))
                leaves.extend(
                    RenderLeaf(f"raw.{index}", part["text"])
                    for index, part in enumerate(parts)
                    if isinstance(part, dict) and part.get("type") == "raw"
                    and isinstance(part.get("text"), str) and part["text"]
                )
                if leaves:
                    return _project_plain_leaves(leaves)
    if row.kind == "tool_call" and isinstance(block, dict):
        detail = block.get("detail")
        detail = detail if isinstance(detail, dict) else {}
        card = detail.get("card")
        if isinstance(card, dict):
            if card.get("type") == "patch":
                return None
            if card.get("type") == "web_search" and isinstance(card.get("query"), str):
                return project_plain((RenderLeaf("query", card["query"]),))
            if card.get("type") == "mcp":
                return None
            if card.get("type") == "terminal":
                commands = [
                    RenderLeaf(f"commands.{index}", entry["command"])
                    for index, entry in enumerate(card.get("commands") or [])
                    if isinstance(entry, dict) and isinstance(entry.get("command"), str)
                ]
                if commands:
                    return _project_plain_leaves(commands)
        args = detail.get("args")
        if isinstance(args, str) and args:
            return project_plain((RenderLeaf("t0", args),))
    return project_plain((RenderLeaf("t0", text),))


# Find reads a conversation through one of two sources: the old store, which
# keeps its projection until that store goes, or the originals.


class _FindText(NamedTuple):
    text: str
    detail_json: "str | None"
    payload_json: "str | None"


def _find_text(parsed) -> _FindText:
    row = _whole_message(parsed, _FULL_PAYLOAD_CEILING)
    return _FindText(_row_display(row), row.detail_json,
                     parsed.event.payload_json if parsed.event is not None
                     and row.kind in {"reasoning", "tool_call", "event",
                                      "tool_output"} else None)


class _ReadFindSource:
    """The readable messages of a conversation, with their text."""

    def __init__(self, indexed, content: dict):
        self._content = content
        self.rows = _readable(indexed, content)
        self.detail_bytes = indexed.detail_bytes
        #: A place in the file: the same in every generation of the index.
        self.ids = {place: place[1] for place in content}

    def kept(self) -> list:
        return kern.pair_mirrors(self.rows, **kern.MARKED_REASONING)[0]

    def payload(self, row):
        return _decode_retained_payload(self._of(row).payload_json)

    def fold_block(self, row):
        if row.kind not in {"tool_call", "event"}:
            return {}, None
        return _fold_block_of(self.display(row), self.payload(row))

    def display(self, row):
        text = self._of(row)
        return dataclasses.replace(row, text=text.text,
                                   detail_json=text.detail_json)

    def _of(self, row) -> _FindText:
        return self._content[row.source_path, row.line_offset]


def _fold_block_of(row, payload):
    """Keep only the fields that the shared item fold reads."""
    block, _ = _build_item_row_block(row, (None, payload))
    detail = block.get("detail")
    if not isinstance(detail, dict):
        return {"block_key": block["block_key"]}, None
    card = detail.get("card")
    # Completion ownership checks this one literal. The name of an arbitrary
    # tool can be as wide as its payload and belongs only on the hydrated row.
    fold_detail = {}
    if detail.get("name") == "web_search_call":
        fold_detail["name"] = "web_search_call"
    if isinstance(card, dict):
        fold_card = {"type": card.get("type"), "source": card.get("source")}
        completion = card.get("completion")
        if isinstance(completion, dict):
            fold_card["completion"] = {"event_block_key": completion.get("event_block_key")}
        fold_detail["card"] = fold_card
    return {"block_key": block["block_key"], "detail": fold_detail}, None


_FIND_TEXT_BUDGET = 2 * 1024 * 1024


class _FindTextIdentities:
    """Exact heading/mirror identities with a disk-backed overflow store.

    Most conversations need only the small in-memory dictionary. A giant turn
    can contain arbitrarily many distinct headings and reasoning fragments.
    An explicit SQLite file indexes an auto-deleting scratch file. This keeps
    text off the heap even on memory-only SQLite temp builds, without leaving
    transcript text in the named index if the worker is killed.
    """

    def __init__(self):
        self._ids = {}
        self._bytes = 0
        self._next = 1
        self._scratch = None
        self._contents = None
        self._resources = contextlib.ExitStack()

    def close(self):
        self._resources.close()

    @staticmethod
    def _encoded_key(scope: str, text: str) -> bytes:
        scope_bytes = scope.encode("utf-8", "surrogatepass")
        return (len(scope_bytes).to_bytes(8, "big") + scope_bytes
                + text.encode("utf-8", "surrogatepass"))

    def _write_key(self, key: bytes, number: int) -> None:
        offset = self._contents.seek(0, os.SEEK_END)
        self._contents.write(key)
        self._scratch.execute("INSERT INTO seen VALUES(?,?,?,?)",
                              (hash(key), len(key), number, offset))

    def _spill(self):
        directory = self._resources.enter_context(
            tempfile.TemporaryDirectory(prefix="cctally-find-"))
        self._contents = self._resources.enter_context(tempfile.TemporaryFile(dir=directory))
        self._scratch = self._resources.enter_context(contextlib.closing(
            sqlite3.connect(os.path.join(directory, "index.sqlite"))))
        self._scratch.execute("PRAGMA cache_size=-1024")
        self._scratch.execute("PRAGMA journal_mode=OFF")
        self._scratch.execute(
            "CREATE TABLE seen(bucket INTEGER, size INTEGER, id INTEGER, offset INTEGER, "
            "PRIMARY KEY(bucket,size,id)) WITHOUT ROWID")
        for (scope, text), number in self._ids.items():
            self._write_key(self._encoded_key(scope, text), number)
        self._ids.clear()

    def identify(self, scope: str, text: str) -> tuple[int, bool]:
        """Return the stable identity and whether this is its first occurrence."""
        key = (scope, text)
        if self._scratch is None:
            previous = self._ids.get(key)
            if previous is not None:
                return previous, False
            self._bytes += sys.getsizeof(text) + 128
            if self._bytes <= _FIND_TEXT_BUDGET:
                number = self._next
                self._next += 1
                self._ids[key] = number
                return number, True
            self._spill()
        key_bytes = self._encoded_key(scope, text)
        # The hash locates candidates. Only byte equality establishes identity.
        for number, offset in self._scratch.execute(
            "SELECT id,offset FROM seen WHERE bucket=? AND size=?",
            (hash(key_bytes), len(key_bytes)),
        ):
            self._contents.seek(offset)
            if self._contents.read(len(key_bytes)) == key_bytes:
                return number, False
        number = self._next
        self._next += 1
        self._write_key(key_bytes, number)
        return number, True


def _project_find_item(source, item, seen_headings, call_owner_count):
    """Yield text-bearing surfaces in canonical order, keeping one block live."""
    entries = _assemble_item_blocks(
        item, source.fold_block, call_owner_count=call_owner_count)
    completion_owner = {}
    for candidate, primary, _ in entries:
        detail = candidate.get("detail")
        card = detail.get("card") if isinstance(detail, dict) else None
        completion = card.get("completion") if isinstance(card, dict) else None
        event_key = completion.get("event_block_key") if isinstance(completion, dict) else None
        if isinstance(event_key, str):
            completion_owner[event_key] = candidate["block_key"]

    def project(row, container, block=None, payload=None):
        surface = _find_surface(row)
        if surface is None:
            return None
        projected = _project_find_row(row, payload=payload, block=block)
        if projected is None or not projected[0]:
            return None
        return row, container, surface, projected

    seen = set()
    for fold_block, primary, output in entries:
        physical_key = fold_block.get("block_key") or _block_key_for_row(primary)
        container = completion_owner.get(physical_key, physical_key)
        surface = _find_surface(primary)
        block = None
        if surface is not None:
            position = (primary.source_path, primary.line_offset)
            row = source.display(primary)
            payload = None
            if row.kind in {"reasoning", "tool_call", "event"}:
                payload = source.payload(row)
            if row.kind == "tool_output":
                # The decoder can only replace a stored terminal card with
                # `terminal_output`, which find presents as normalized text.
                stored = _parse_detail(row.detail_json)
                card = stored.get("card") if isinstance(stored, dict) else None
                if isinstance(card, dict) and card.get("type") == "terminal":
                    payload = source.payload(row)
                    block, _ = _build_item_row_block(row, (None, payload))
            elif row.kind in {"reasoning", "tool_call"}:
                block, _ = _build_item_row_block(
                    row, (None, payload), decompose_headings=True)
                detail = block.get("detail")
                if row.kind == "reasoning":
                    reasoning = detail.get("reasoning") if isinstance(detail, dict) else None
                    headings = reasoning.get("headings") if isinstance(reasoning, dict) else None
                    if isinstance(headings, list):
                        turn = row.turn_id or item.get("turn_id") or ""
                        visible = []
                        for index, heading in enumerate(headings):
                            text = heading.get("text") if isinstance(heading, dict) else None
                            if isinstance(text, str) and seen_headings.identify(turn, text)[1]:
                                visible.append((f"headings.{index}", text))
                        block["_find_visible_headings"] = visible
                else:
                    folded_detail = fold_block.get("detail") or {}
                    folded_card = folded_detail.get("card")
                    if isinstance(folded_card, dict) and folded_card.get("type") == "mcp":
                        # A native MCP end event can promote an uncarded call.
                        # Find hides MCP call surfaces and uses the end event.
                        if not isinstance(detail, dict):
                            detail = {}
                            block["detail"] = detail
                        detail["card"] = {"type": "mcp"}
            projected = project(row, container, block, payload)
            if projected is not None:
                seen.add(position)
                yield projected
            del row, payload, projected
        if output is not None:
            position = (output.source_path, output.line_offset)
            row = source.display(output)
            projected = project(row, container, block)
            if projected is not None:
                seen.add(position)
                yield projected
            del row, projected
    # A folded completion has no standalone block. It keeps its physical
    # surface at the end of the item, with the call as its disclosure owner.
    for event in item["rows"]:
        if event.event_type not in _COMPLETION_EVENT_TYPES:
            continue
        position = (event.source_path, event.line_offset)
        if position in seen or _find_surface(event) is None:
            continue
        row = source.display(event)
        physical_key = _block_key_for_row(row)
        projected = project(row, completion_owner.get(physical_key, physical_key),
                            payload=source.payload(row))
        if projected is not None:
            yield projected


def _iter_find_texts(source, conversation_key, seen_headings):
    detail_bytes, message_ids = source.detail_bytes, source.ids
    items = kern.canonical_items(source.kept())
    render_order = 0
    for item in items:
        call_owner_count = _turn_scoped_call_owner_count(item["rows"])
        turn_key = _item_key_for_item(conversation_key, item)
        item_keys = {(row.source_path, row.line_offset): turn_key
                     for row in item.get("lifecycle_rows", ())}
        # Each group already carries the segment's physical members. Only the
        # reader needs to sort them back into render order for display.
        for segment in _plan_item_segments(
                item, call_owner_count, detail_bytes, segmented=True):
            key = _segment_item_key(conversation_key, item, segment, turn_key)
            for group in segment.groups:
                for row in group.rows:
                    item_keys[(row.source_path, row.line_offset)] = key
        for row, container, surface, (text, leaves) in _project_find_item(
                source, item, seen_headings, call_owner_count):
            position = (row.source_path, row.line_offset)
            item_key = item_keys.get(position)
            if item_key is None:
                continue
            disclosure = ([container] if row.kind in {"reasoning", "meta"}
                          or surface != "body" else [])
            yield (
                message_ids[position], conversation_key, item_key, _block_key_for_row(row),
                container, surface, render_order, text,
                json.dumps(
                    [{"key": leaf.key, "start": leaf.start, "end": leaf.end} for leaf in leaves],
                    sort_keys=True, separators=(",", ":"),
                ),
                json.dumps(disclosure, separators=(",", ":")),
                CODEX_FIND_TEXT_VERSION,
            )
            render_order += 1


def _fts_query(query: str, column: str | None) -> str:
    """A safe FTS5 query: each whitespace term becomes a quoted phrase, joined by
    implicit AND (term-wise AND — the documented divergence from LIKE's single
    contiguous substring, §6.2). Each term is optionally scoped to one column."""
    terms = [t for t in query.split() if t]
    if not terms:
        return '""'
    def _term(t: str) -> str:
        phrase = '"' + t.replace('"', '""') + '"'
        return f'{column} : {phrase}' if column else phrase
    return " ".join(_term(t) for t in terms)


_FTS_COLUMN_BY_KIND = {
    "all": None, "prompts": "text", "assistant": "text",
    "tools": "search_tool", "thinking": "search_thinking",
}


_SEARCH_ROWKIND = {"prompts": "user", "assistant": "assistant"}


class _Match(NamedTuple):
    record_id: int
    conversation_key: str
    source_path: str
    line_offset: int
    kind: str


def _matched_messages(reader, query: str, kind: str) -> list:
    """The messages the search index has these words of, in the order of their
    places. The index keeps the postings of removed records, so it is joined
    with the messages."""
    rowkind = _SEARCH_ROWKIND.get(kind)
    found = reader.execute(
        "SELECT m.id, m.conversation_key, m.source_path, m.line_offset, m.kind "
        "FROM fts CROSS JOIN codex_conversation_messages m ON m.id = fts.rowid "
        "WHERE fts MATCH ?" + (" AND m.kind = ?" if rowkind else ""),
        (_fts_query(query, _FTS_COLUMN_BY_KIND[kind]),
         *((rowkind,) if rowkind else ()))).fetchall()
    return sorted((_Match(*row) for row in found),
                  key=lambda match: match[1:4])


def _badge_for_kind(kind: str) -> str:
    return _SEARCH_BADGE.get(kind, kind)


def _excerpt(text: str | None) -> str:
    if not text:
        return ""
    collapsed = " ".join(str(text).split())
    return collapsed[:200]


def _search_display_text(text: str | None) -> str:
    """Readable search projection for retained structured content arrays.

    Tool outputs must retain their provider JSON in ``search_tool`` so every
    leaf stays searchable.  The rail, however, needs the same ordered text
    leaves a reader sees—not the serialized wrapper.  Unknown JSON and future
    shapes fall back byte-for-byte to the retained string.
    """
    if not text:
        return ""
    raw = str(text)
    if not raw.lstrip().startswith("["):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        # Search columns are capped.  A large content array can therefore end
        # mid-string and cease to be valid JSON even though one or more leading
        # text parts are complete.  `_canonical_json` sorts object keys, so a
        # text-bearing part starts as `{\"text\":...}`. Decode only those
        # complete JSON string literals; never regex-unescape provider bytes.
        parts = []
        for match in re.finditer(r'(?:\A\[\{|,\{)"text":', raw):
            try:
                value, _end = json.JSONDecoder().raw_decode(raw, match.end())
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(value, str) and value:
                parts.append(value)
        return "\n".join(parts) + ("\n…" if parts else "") or raw
    joined = kern._join_content_texts(parsed)
    return joined if joined else raw


def _search_excerpt(text: str | None, query: str, width: int = 200) -> str:
    """Whitespace-collapsed, match-centred excerpt from readable search text."""
    collapsed = " ".join(_search_display_text(text).split())
    if not collapsed:
        return ""
    needle = " ".join(query.split())
    found = collapsed.casefold().find(needle.casefold()) if needle else -1
    if found < 0 or len(collapsed) <= width:
        return collapsed[:width]
    start = max(0, found - (width // 3))
    end = min(len(collapsed), start + width)
    start = max(0, end - width)
    excerpt = collapsed[start:end]
    return (("… " if start else "") + excerpt
            + (" …" if end < len(collapsed) else ""))


def _collapse_message_hits(
    reader, matches: list,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> list[dict]:
    """Collapse matched messages to canonical ``item_key`` BEFORE totals /
    badges (§6.2) — both members of a mirror pair map to one item_key, so mirror
    rows never double-count (turned or unturned). ``_match`` is the message a
    hit's excerpt comes from."""
    by_conv: dict[str, list] = {}
    for match in matches:
        by_conv.setdefault(match.conversation_key, []).append(match)
    collapsed: dict[tuple, dict] = {}
    for ck, found in by_conv.items():
        pos_map = _pos_to_item_key(reader, ck)
        title, last_act, project_label = _conversation_hit_fields(
            reader, ck, undecodable_keys=undecodable_keys)
        for match in found:
            item_key = pos_map.get((match.source_path, match.line_offset))
            if item_key is None:
                continue
            hit = collapsed.setdefault(
                (ck, item_key),
                {"conversation_key": ck, "item_key": item_key, "title": title,
                 "snippet": None, "snippet_parts": [], "badges": set(),
                 "last_activity_utc": last_act, "project_label": project_label,
                 "_match": match})
            hit["badges"].add(_badge_for_kind(match.kind))
    return [{**hit, "badges": sorted(hit["badges"])}
            for hit in collapsed.values()]


def _add_excerpts(reader, hits: list[dict], query: str) -> None:
    """Read the messages of this page from the originals. A hit whose original
    cannot be read, or not in time, stays without an excerpt."""
    from _lib_transcript_sources import RecordGap
    texts = reader.records(
        [hit["_match"].record_id for hit in hits], partial=True,
        shape=lambda parsed: _search_excerpt(
            _row_display(parsed.message), query))
    for hit in hits:
        excerpt = texts.get(hit.pop("_match").record_id)
        if excerpt is not None and not isinstance(excerpt, RecordGap):
            hit.update(snippet=excerpt,
                       snippet_parts=plain_snippet_parts(excerpt))


def _scan_message_hits(
    reader, query: str, kind: str, *, limit: int, continuation: "str | None",
    undecodable_keys: "frozenset[str]" = frozenset(),
):
    """The page without FTS5: ``(hits, what the scan says of itself)``."""
    import _lib_transcript_search as search

    def item_of(key: str):
        items = _pos_to_item_key(reader, key)
        return lambda row: items.get((row[10], row[18])) or row[0]

    page = search.scan_without_fts(
        reader, query, kind=kind, limit=limit, continuation=continuation,
        item_of=item_of)
    hits = _collapse_message_hits(
        reader, [_Match(hit.row[0], hit.row[16], hit.row[10], hit.row[18],
                        hit.row[3]) for hit in page.hits],
        undecodable_keys=undecodable_keys)
    texts = {hit.row[0]: hit.text or hit.aside for hit in page.hits}
    for hit in hits:
        excerpt = _search_excerpt(texts[hit.pop("_match").record_id], query)
        hit.update(snippet=excerpt, snippet_parts=plain_snippet_parts(excerpt))
    return hits, page


def _search_title(
    conn: sqlite3.Connection, query: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> list[dict]:
    """Title search over the rollup table — identical LIKE semantics in both FTS
    and LIKE modes (§6.2). Conversation-level hits (no item anchor).

    #463 S4 §5.1 — the third read path that needs cleaning, and the one that is
    user-facing on the CLI: `cctally transcript search --source codex
    --kind title` prints this `snippet` and emits this `title` in its JSON. The
    MATCH still runs against the stored value, so a query that names markup
    still finds its conversation; only what is shown is cleaned.
    """
    like = f"%{query}%"
    hits = []
    for ck, title, last_act, project_label in conn.execute(
            "SELECT conversation_key, title, last_activity_utc, project_label "
            "FROM codex_conversation_rollups WHERE title LIKE ?", (like,)):
        cleaned = clean_codex_title(title)
        snippet = _excerpt(cleaned)
        hits.append(
            {"conversation_key": ck, "item_key": None, "title": cleaned,
             "snippet": snippet, "snippet_parts": plain_snippet_parts(snippet),
             "badges": ["title"],
             "last_activity_utc": last_act,
             "project_label": (
                 None if ck in undecodable_keys else project_label)})
    return hits


def _search_files(
    conn: sqlite3.Connection, query: str,
    *, undecodable_keys: "frozenset[str]" = frozenset(),
) -> list[dict]:
    """File-touch search — matches file paths, collapsed to the owning message's
    canonical item_key (§6.2)."""
    like = f"%{query}%"
    pos_cache: dict[str, dict] = {}
    fields_cache: dict[str, tuple] = {}
    collapsed: dict[tuple, dict] = {}
    for ck, *member, file_path in conn.execute(
        "SELECT m.conversation_key, m.source_path, m.line_offset, t.file_path "
        "FROM codex_conversation_file_touches t "
        "JOIN codex_conversation_messages m ON m.id = t.message_id "
        "WHERE t.file_path LIKE ? ORDER BY m.conversation_key, m.source_path, "
        "m.line_offset, t.file_path", (like,),
    ).fetchall():
        if ck not in pos_cache:
            pos_cache[ck] = _pos_to_item_key(conn, ck)
            fields_cache[ck] = _conversation_hit_fields(
                conn, ck, undecodable_keys=undecodable_keys)
        item_key = pos_cache[ck].get((member[0], member[1]))
        title, last_act, project_label = fields_cache[ck]
        snippet = _excerpt(file_path)
        hit = collapsed.setdefault(
            (ck, item_key),
            {"conversation_key": ck, "item_key": item_key, "title": title,
             "snippet": snippet, "snippet_parts": plain_snippet_parts(snippet),
             "badges": ["files"],
             "last_activity_utc": last_act, "project_label": project_label})
    return list(collapsed.values())


def _paginate_hits(hits: list[dict], *, cursor: str | None, limit: int):
    lo = 0
    if cursor is not None:
        cursor_keys = [f'{h["conversation_key"]}\x00{h["item_key"] or ""}' for h in hits]
        if cursor in cursor_keys:
            lo = cursor_keys.index(cursor) + 1
    window = hits[lo:lo + limit] if limit else hits[lo:]
    has_more = (lo + len(window)) < len(hits)
    next_cursor = None
    if window and has_more:
        last = window[-1]
        next_cursor = f'{last["conversation_key"]}\x00{last["item_key"] or ""}'
    return window, {"returned": len(window), "cursor": next_cursor}


def search_codex_conversations(
    reader,
    query: str,
    *,
    kind: str = "all",
    effective_speed: str,
    limit: int = 20,
    cursor: str | None = None,
) -> dict:
    """Search envelope (§5.6 / §6.2). The page comes from the search index
    (term-wise MATCH, scoped to the kind's column), its excerpts from the
    originals of that page. Matches collapse to ``item_key`` before
    totals/badges/pagination, so mirror rows never double-count. ``mode`` is
    honest (``fts``/``like``); ``query`` is echoed verbatim.

    A hit whose original cannot be read stays, without an excerpt and with its
    state. ``incomplete`` counts the conversations that could not be searched, or
    not in full; it is absent when there are none.

    Without FTS5 the originals are searched themselves, newest first. ``total``
    then counts the hits so far, and ``partial`` says how far the search got and
    where it goes on.

    ``effective_speed`` is accepted for signature parity across the kernels;
    search does not price (results are navigation, not cost).
    """
    from _lib_transcript_search import InvalidContinuation, is_continuation
    del effective_speed  # search does not price
    if kind not in CODEX_SEARCH_KINDS:
        kind = "all"
    mode = _search_mode(reader)
    undecodable_keys = undecodable_codex_conversation_keys(reader)
    out: dict = {"status": "ok", "query": query}
    unread: set = set()
    partial = None
    if mode == "like" and kind not in ("title", "files"):
        if cursor is not None and not is_continuation(cursor):
            raise InvalidContinuation("not a continuation of a search")
        page_hits, scan = _scan_message_hits(
            reader, query, kind, limit=limit, continuation=cursor,
            undecodable_keys=undecodable_keys) if query else ([], None)
        total = scan.total if scan is not None else 0
        page = {"returned": len(page_hits), "cursor": None}
        if scan is not None:
            unread |= scan.unread
            page["cursor"] = scan.continuation
            if scan.continuation is not None:
                partial = {"searched_to_utc": scan.searched_to_utc,
                           "next_cursor": scan.continuation}
    else:
        if kind == "title":
            hits = _search_title(reader, query, undecodable_keys=undecodable_keys)
        elif kind == "files":
            hits = _search_files(reader, query, undecodable_keys=undecodable_keys)
        else:
            hits = _collapse_message_hits(
                reader, _matched_messages(reader, query, kind),
                undecodable_keys=undecodable_keys)
        hits.sort(key=lambda h: (h["conversation_key"], h["item_key"] or ""))
        total = len(hits)
        page_hits, page = _paginate_hits(hits, cursor=cursor, limit=limit)
        if kind not in ("title", "files"):
            _add_excerpts(reader, page_hits, query)
    states = {key: _state_of(reader, key) for key in
              dict.fromkeys(hit["conversation_key"] for hit in page_hits)}
    for hit in page_hits:
        state = states[hit["conversation_key"]]
        hit.update(state)
        if state.get("source_state") == "changed" and kind not in (
                "title", "files"):
            # Until it was read again nothing of it is shown.
            hit.update(snippet=None, snippet_parts=[])
    if kind != "title":
        unread |= reader.not_searchable()
    out.update(hits=page_hits, total=total, mode=mode, depth="full", page=page)
    if unread:
        out["incomplete"] = len(unread)
    if partial is not None:
        out["partial"] = partial
    return out


# ── in-conversation find (§3.1) ───────────────────────────────────────────────

_CODEX_EXACT_FIND_SCHEMA_VERSION = 2
_CODEX_EXACT_FIND_DEFAULT_LIMIT = 100
_CODEX_EXACT_FIND_MAX_LIMIT = 200
_CODEX_EXACT_FIND_CURSOR_PREFIX = "ofc1."
_CODEX_EXACT_FIND_QUERY_DOMAIN = b"cctally-codex-find-query-v1\0"
_CODEX_EXACT_FIND_OCCURRENCE_DOMAIN = b"cctally-codex-find-occurrence-v1\0"


class InvalidFindCursor(ValueError):
    """The external exact-find cursor is malformed."""


class StaleFindCursor(ValueError):
    """The exact-find cursor belongs to another query or projection generation."""


def _exact_find_query_id(
    query: str, *, regex: bool, case_sensitive: bool, kind: str
) -> str:
    payload = json.dumps(
        {
            "case": case_sensitive,
            "kind": kind,
            "projection": CODEX_FIND_TEXT_VERSION,
            "query": query,
            "regex": regex,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(_CODEX_EXACT_FIND_QUERY_DOMAIN + payload).hexdigest()


def _exact_find_occurrence_id(
    query_id: str,
    *,
    block_key: str,
    surface: str,
    ordinal: int,
    start: int,
    end: int,
) -> str:
    payload = json.dumps(
        [
            CODEX_FIND_TEXT_VERSION,
            query_id,
            block_key,
            surface,
            ordinal,
            start,
            end,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(_CODEX_EXACT_FIND_OCCURRENCE_DOMAIN + payload).digest()
    return "o1." + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _encode_exact_find_cursor(
    *,
    query_id: str,
    generation: int,
    start_index: int,
    direction: str,
    boundary: tuple[int, int, str, int],
) -> str:
    payload = json.dumps(
        {
            "b": list(boundary),
            "d": direction,
            "g": generation,
            "i": start_index,
            "q": query_id,
            "v": CODEX_FIND_TEXT_VERSION,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _CODEX_EXACT_FIND_CURSOR_PREFIX + base64.urlsafe_b64encode(
        payload
    ).decode("ascii").rstrip("=")


def _decode_exact_find_cursor(cursor: str) -> dict[str, object]:
    if not isinstance(cursor, str) or not cursor.startswith(
        _CODEX_EXACT_FIND_CURSOR_PREFIX
    ):
        raise InvalidFindCursor(cursor)
    encoded = cursor[len(_CODEX_EXACT_FIND_CURSOR_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        canonical = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        if canonical != encoded:
            raise InvalidFindCursor(cursor)
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        raise InvalidFindCursor(cursor) from None
    if not isinstance(payload, dict) or set(payload) != {"b", "d", "g", "i", "q", "v"}:
        raise InvalidFindCursor(cursor)
    boundary = payload.get("b")
    if (
        payload.get("d") not in {"next", "previous"}
        or type(payload.get("g")) is not int
        or type(payload.get("i")) is not int
        or payload["i"] < 0
        or not isinstance(payload.get("q"), str)
        or payload.get("v") != CODEX_FIND_TEXT_VERSION
        or not isinstance(boundary, list)
        or len(boundary) != 4
        or type(boundary[0]) is not int
        or type(boundary[1]) is not int
        or not isinstance(boundary[2], str)
        or type(boundary[3]) is not int
    ):
        raise InvalidFindCursor(cursor)
    return payload


def _exact_find_base(
    query_id: str,
    *,
    status: str,
    regex: bool,
    kind: str,
) -> dict[str, object]:
    return {
        "schema_version": _CODEX_EXACT_FIND_SCHEMA_VERSION,
        "semantics": "occurrence",
        "status": status,
        "query_id": query_id,
        "selection_stale": False,
        "mode": "regex" if regex else "literal",
        "kind": kind,
        "search_depth": "full",
    }


class _FindSurface(NamedTuple):
    """One text of a conversation as the reader sees it."""
    kind: str
    item_key: str
    block_key: str
    container_block_key: str
    surface: str
    render_order: int
    offset: int
    text: str
    leaves: list
    disclosure: list


def _find_surfaces(reader, conversation_key: str, indexed) -> list:
    """The searchable texts of a conversation, in the order they are shown."""
    def build():
        source = _ReadFindSource(indexed, reader.codex_content(
            conversation_key, shape=_find_text))
        kinds = {_block_key_for_row(row): row.kind for row in source.rows}
        with contextlib.closing(_FindTextIdentities()) as seen_headings:
            return [
                _FindSurface(kinds[block_key], item_key, block_key, container,
                             surface, order, offset, text,
                             json.loads(leaves), json.loads(disclosure))
                for (offset, _key, item_key, block_key, container, surface,
                     order, text, leaves, disclosure, _version)
                in _iter_find_texts(
                    source, conversation_key, seen_headings)]

    revision = _codex_revision(reader, conversation_key)
    return _codex_memoized(reader, conversation_key,
                           revision and ("find", *revision), build)


def _find_generation(indexed) -> int:
    """One number for the messages a cursor was made over: the same in every
    generation of the index, another one after any append."""
    state = hashlib.sha256()
    for row in indexed.rows:
        state.update(f"{row.source_path}\0{row.line_offset}\0"
                     f"{row.content_digest}\n".encode())
    return int.from_bytes(state.digest()[:6], "big")


def find_occurrences_in_codex_conversation(
    reader,
    conversation_key: str,
    query: str,
    *,
    regex: bool,
    case_sensitive: bool,
    kind: str,
    limit: int = _CODEX_EXACT_FIND_DEFAULT_LIMIT,
    cursor: str | None = None,
    direction: str = "next",
    around: str | None = None,
) -> dict[str, object]:
    """Return occurrence-exact matches over the texts that the reader shows.

    Matching never crosses a physical projection surface. Coordinates are
    Unicode-scalar offsets into stable render leaves, while paging cursors are
    bound to both query semantics and the messages they were made over.
    """
    if kind not in CODEX_FIND_KINDS:
        raise ValueError(f"unknown kind: {kind}")
    if not isinstance(limit, int) or not 1 <= limit <= _CODEX_EXACT_FIND_MAX_LIMIT:
        raise ValueError("find limit must be between 1 and 200")
    if direction not in {"next", "previous"}:
        raise ValueError("find direction must be next or previous")
    if cursor is not None and around is not None:
        raise ValueError("find cursor and around are mutually exclusive")
    q = (query or "").strip()
    query_id = _exact_find_query_id(
        q, regex=regex, case_sensitive=case_sensitive, kind=kind
    )
    indexed = reader.codex_indexed(conversation_key)
    if indexed is None:
        return {"status": "not_found", "conversation_key": conversation_key}
    base = _exact_find_base(query_id, status="ready", regex=regex, kind=kind)
    empty_page = {
        "start_index": 0,
        "previous_cursor": None,
        "next_cursor": None,
        "occurrences": [],
    }
    generation = _find_generation(indexed)

    decoded_cursor = None
    if cursor is not None:
        decoded_cursor = _decode_exact_find_cursor(cursor)
        if (
            decoded_cursor["q"] != query_id
            or decoded_cursor["g"] != generation
            or decoded_cursor["d"] != direction
        ):
            raise StaleFindCursor(cursor)

    if not q or (regex and len(q) > _CODEX_FIND_REGEX_MAX_LEN):
        return {**base, "total": 0, "page": empty_page,
                **_state_of(reader, conversation_key)}
    pattern = re.compile(q, 0 if case_sensitive else re.IGNORECASE) if regex else None
    wanted = {
        "all": lambda one: True,
        "prompts": lambda one: one.kind == "user",
        "assistant": lambda one: one.kind == "assistant",
        "tools": lambda one: one.surface in ("call", "output", "completion"),
        "thinking": lambda one: one.kind == "reasoning",
    }[kind]
    requested: list[tuple[dict[str, object], tuple[int, int, str, int]]] = []
    around_page: list[tuple[dict[str, object], tuple[int, int, str, int]]] = []
    head: list[tuple[dict[str, object], tuple[int, int, str, int]]] = []
    tail: deque[tuple[dict[str, object], tuple[int, int, str, int]]] = deque(
        maxlen=limit
    )
    head_next = None
    requested_next = None
    around_next = None
    around_index = None
    cursor_valid = decoded_cursor is None
    cursor_index = int(decoded_cursor["i"]) if decoded_cursor is not None else None
    requested_start = None
    requested_end = None
    if decoded_cursor is not None:
        if direction == "previous":
            requested_end = cursor_index
            requested_start = max(0, cursor_index - limit)
        else:
            requested_start = cursor_index
            requested_end = cursor_index + limit
    total = 0
    for one in _find_surfaces(reader, conversation_key, indexed):
        if not wanted(one):
            continue
        text, surface, disclosure = one.text, one.surface, one.disclosure
        leaves = tuple(ProjectedLeaf(**leaf) for leaf in one.leaves)
        ranges = (
            iter_regex_ranges(text, pattern)
            if pattern is not None
            else iter_literal_ranges(text, q, case_sensitive=case_sensitive)
        )
        for ordinal, match in enumerate(ranges):
            fragments = slice_range_to_leaves(match, leaves)
            if not fragments:
                continue
            occurrence_id = _exact_find_occurrence_id(
                query_id,
                block_key=one.block_key,
                surface=surface,
                ordinal=ordinal,
                start=match.start,
                end=match.end,
            )
            match_kinds = []
            if surface != "body":
                match_kinds.append("tool")
            if one.kind == "reasoning":
                match_kinds.append("thinking")
            occurrence = {
                    "occurrence_id": occurrence_id,
                    "item_key": one.item_key,
                    "block_key": one.block_key,
                    "container_block_key": one.container_block_key,
                    "surface": surface,
                    "match_kinds": match_kinds,
                    "disclosure": disclosure,
                    "fragments": [
                        {
                            "leaf_key": fragment.leaf_key,
                            "start": fragment.start,
                            "end": fragment.end,
                        }
                        for fragment in fragments
                    ],
                }
            boundary = (one.render_order, one.offset, surface, ordinal)
            pair = (occurrence, boundary)
            index = total
            if len(head) < limit:
                head.append(pair)
            elif index == limit:
                head_next = pair
            tail.append(pair)
            if cursor_index == index:
                if tuple(decoded_cursor["b"]) != boundary:
                    raise StaleFindCursor(cursor)
                cursor_valid = True
            if (
                requested_start is not None
                and requested_end is not None
                and requested_start <= index < requested_end
            ):
                requested.append(pair)
            elif requested_end is not None and index == requested_end:
                requested_next = pair
            if around is not None and around_index is None:
                if occurrence["occurrence_id"] == around:
                    around_index = index
                    around_page.append(pair)
            elif around_index is not None:
                if len(around_page) < limit:
                    around_page.append(pair)
                elif index == around_index + limit:
                    around_next = pair
            total += 1

    if not cursor_valid:
        raise StaleFindCursor(cursor)
    selection_stale = around is not None and around_index is None
    next_pair = None
    if around is not None and around_index is not None:
        start_index = around_index
        page_pairs = around_page
        next_pair = around_next
    elif around is not None:
        start_index = 0
        page_pairs = head
        next_pair = head_next
    elif decoded_cursor is not None:
        start_index = min(requested_start or 0, total)
        page_pairs = requested
        next_pair = requested_next
    elif direction == "previous":
        page_pairs = list(tail)
        start_index = max(0, total - len(page_pairs))
    else:
        start_index = 0
        page_pairs = head
        next_pair = head_next
    page_occurrences = [occurrence for occurrence, _boundary in page_pairs]

    def cursor_for(
        index: int,
        cursor_direction: str,
        pair: tuple[dict[str, object], tuple[int, int, str, int]] | None,
    ) -> str | None:
        if not 0 <= index < total or pair is None:
            return None
        return _encode_exact_find_cursor(
            query_id=query_id,
            generation=generation,
            start_index=index,
            direction=cursor_direction,
            boundary=pair[1],
        )

    previous_cursor = (
        cursor_for(start_index, "previous", page_pairs[0])
        if start_index > 0 and page_pairs else None
    )
    next_index = start_index + len(page_occurrences)
    next_cursor = cursor_for(next_index, "next", next_pair)
    return {
        **base,
        "total": total,
        "selection_stale": selection_stale,
        "page": {
            "start_index": start_index,
            "previous_cursor": previous_cursor,
            "next_cursor": next_cursor,
            "occurrences": page_occurrences,
        },
        **_state_of(reader, conversation_key),
    }


# Bound the regex/case Python scan (ReDoS/perf), mirroring the Claude find guard.
_CODEX_FIND_REGEX_MAX_LEN = 1000


# ── prompts spine (§3.2) ──────────────────────────────────────────────────────


def codex_conversation_prompts(reader, conversation_key: str) -> dict:
    """Prompt-class canonical items → ``{conversation_key, prompts:[{item_key,
    text}]}`` (§3.2) — ``item_key`` where Claude has ``uuid``. Prompt class = the
    same predicate ``derive_title`` uses (a ``prompt`` item, or an un-turned ``user``
    item). Status-tagged: ``ok`` | ``normalization_pending`` | ``not_found``."""
    indexed = reader.codex_indexed(conversation_key)
    if indexed is None:
        return _absent(reader, conversation_key, prompts=[])
    kept, _suppressed = kern.pair_mirrors(
        indexed.rows, **kern.MARKED_REASONING)
    asked = {(row.source_path, row.line_offset): it
             for it in kern.canonical_items(kept)
             for row in (it["anchor_row"],) if row.kind == "user"
             and it["klass"] in ("prompt", "unturned")}
    texts = reader.codex_content(
        conversation_key, asked, lambda parsed: _whole_message(parsed).text or "")
    return {"status": "ok", "conversation_key": conversation_key, "prompts": [
        {"item_key": _item_key_for_item(conversation_key, it),
         "text": texts[place]} for place, it in asked.items() if place in texts],
        **_state_of(reader, conversation_key)}


# ── payload locate + full re-read (§3.4) ──────────────────────────────────────


def _codex_source_root_path(conn: sqlite3.Connection, source_root_key: str | None):
    """``canonical_root_path`` for a source-root key, or ``None`` when unknown."""
    if not source_root_key:
        return None
    row = conn.execute(
        "SELECT canonical_root_path FROM codex_source_roots WHERE source_root_key = ?",
        (source_root_key,)).fetchone()
    return row[0] if row else None


def _within_root(source_path: str | None, root_path: str | None) -> bool:
    """True iff the ``realpath``-resolved ``source_path`` stays strictly inside the
    ``realpath``-resolved ``root_path`` (§3.4 containment guard). A symlink escaping
    the canonical root resolves outside and fails; a miss is a 404, never a read."""
    if not source_path or not root_path:
        return False
    try:
        real_file = os.path.realpath(source_path)
        real_root = os.path.realpath(root_path)
        return os.path.commonpath([real_file, real_root]) == real_root
    except (OSError, ValueError):
        return False


class CodexContainerReadError(RuntimeError):
    """A present rollout failed to read; the query envelope reports HTTP 500."""

    def __init__(self, category: str, logical: str) -> None:
        super().__init__(f"Codex rollout could not be read ({category})")
        self.category = category
        self.logical = logical


def _full_content(line: bytes):
    """``(full content, truncated, card, markers)`` of the side a record's row
    shows, or ``None``. It is derived again from the record through the SAME ``_extract``
    the normalizer uses, which is how a payload goes beyond ``CODEX_TEXT_CAP``.
    ``_FULL_PAYLOAD_CEILING`` (1,000,000 characters) is the ceiling the Claude
    payload path uses."""
    obj = json.loads(line)
    record_type = obj.get("type") or obj.get("record_type")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    extracted = kern._extract(record_type, payload)
    if extracted is None:
        return None
    card = None
    if record_type == "event_msg" and payload.get("type") in _PAYLOAD_EVENTS:
        content = kern._canonical_json(payload)
        card = (kern.decode_patch_event_card(
            payload, text_cap=_FULL_PAYLOAD_CEILING)
            or kern.decode_secondary_event_card(
                payload, text_cap=_FULL_PAYLOAD_CEILING))
    else:
        content = (extracted.identity_text if extracted.identity_text is not None
                   else extracted.content_text or "")
        if record_type == "response_item" and payload.get("type") in kern._RESPONSE_TOOL_CALLS:
            card = (kern.decode_tool_call_card(
                payload, text_cap=_FULL_PAYLOAD_CEILING)
                or kern.decode_secondary_tool_call_card(
                    payload, text_cap=_FULL_PAYLOAD_CEILING))
        elif record_type == "response_item" and payload.get("type") in kern._RESPONSE_TOOL_OUTPUTS:
            shaped = kern.decode_tool_output_card(
                payload, text_cap=_FULL_PAYLOAD_CEILING)
            card = shaped[0] if shaped is not None else None
    truncated = len(content) > _FULL_PAYLOAD_CEILING
    markers = isinstance(extracted.detail, dict) and extracted.detail.get("markers")
    return content[:_FULL_PAYLOAD_CEILING], truncated, card, bool(markers)


_PAYLOAD_EVENTS = frozenset({
    "patch_apply_end", "web_search_end", "mcp_tool_call_end",
    "task_started", "task_complete"})


def _output_row_of(rows: list, call_row):
    """The output that folds into this call, or ``None``: EXACTLY the folding
    rule of the detail's blocks (same canonical item, unique nonempty
    ``call_id``, call precedes output)."""
    kept, _suppressed = kern.pair_mirrors(rows, **kern.MARKED_REASONING)
    for item in kern.canonical_items(kept):
        if not any(row is call_row for row in item["rows"]):
            continue
        for _block, row, output in _assemble_item_blocks(
                item, lambda row: ({"block_key": _block_key_for_row(row),
                                    "detail": _parse_detail(row.detail_json)},
                                   None)):
            if row is call_row:
                return output
    return None


def read_codex_payload(
    reader, conversation_key: str, block_key: str, which: str
) -> dict:
    """Locate + full read for a Codex detail payload block (§3.4).

    Selector: ``block_key`` (required) + ``which ∈ {call, output, event}``. A call-id-less
    (or unpaired) call is call-only — ``which=output`` for it → ``not_found`` (no
    adjacency pairing is introduced). Success envelope (pinned):
    ``{"status":"ok","block_key","which","content","truncated"}`` where ``content``
    is the selected side's full text, patch events add a full bounded ``card``, and
    ``truncated`` reflects ``_FULL_PAYLOAD_CEILING``.
    ``gone`` (→ HTTP 410) means the record cannot be found as it was indexed;
    ``not_found`` (→ 404) means no such block, no output partner, or a containment
    miss (a read is never attempted outside the root). A rollout that is there and
    cannot be read raises CodexContainerReadError through the existing query-error
    envelope."""
    miss = {"status": "not_found", "block_key": block_key, "which": which}
    indexed = reader.codex_indexed(conversation_key)
    if which not in ("call", "output", "event") or indexed is None:
        return miss
    # Event/marker payload keys are row-scoped and remain addressable even when
    # their bounded presentation folds into a proven owning interaction.
    target = next((row for row in indexed.rows
                   if _block_key_for_row(row) == block_key), None)
    if target is not None and which == "output":
        target = (_output_row_of(indexed.rows, target)
                  if target.kind == "tool_call" else None)
    elif target is not None and which == "call" and target.kind != "tool_call":
        target = None
    if target is None:
        return miss
    # Containment guard (Codex-only; the Claude path has no equivalent) BEFORE any
    # read: a symlink/traversal escaping the canonical root is a 404, never a read.
    # The physical container is checked as well as the logical path.
    root_path = _codex_source_root_path(reader, target.source_root_key)
    places = {target.source_path}.union(*reader.execute(
        "SELECT container_path FROM main.file WHERE path = ? "
        "AND container_path IS NOT NULL", (target.source_path,)))
    if not all(_within_root(place, root_path) for place in places):
        return miss
    place = (target.source_path, target.line_offset)
    line = reader.codex_line(conversation_key, place)
    if line is None:
        gap = reader.gap(conversation_key)
        if gap is not None and gap.state == "unavailable":
            raise CodexContainerReadError(
                gap.reason if gap.reason in _rc.ContainerError.CATEGORIES
                else "read-error", target.source_path)
        return {"status": "gone", "block_key": block_key, "which": which}
    found = _full_content(line)
    if found is None:
        return {"status": "gone", "block_key": block_key, "which": which}
    full, truncated, card, markers = found
    if which == "event" and not markers and not (
            target.kind == "event" and target.event_type in _PAYLOAD_EVENTS):
        return miss
    response = {"status": "ok", "block_key": block_key, "which": which,
                "content": full, "truncated": truncated}
    if card is not None:
        # The SAME ordinal substitution the paged assembly applies (spec sections
        # 4.3 and 6.5). A session the index does not know becomes `ref: null`,
        # never the raw id, because `_apply_session_ordinals` fails closed.
        _apply_session_ordinals(card, _build_session_index(indexed.rows)[1])
        response["card"] = card
    return response


# ── whole-conversation export (§3.3) ──────────────────────────────────────────


def get_codex_conversation_export(
    reader, conversation_key: str, *, effective_speed: str
) -> dict:
    """Whole-conversation Markdown export envelope (§3.3). Assembles the full
    detail with NO pagination (``limit=0``), then renders via the pure Codex export
    module. Status-tagged: ``ok`` (carries ``markdown``) | ``normalization_pending``
    | ``not_found`` | ``unavailable``: the conversation is known, but no text of it
    can be read — the dispatch/transport layers map those to bytes/HTTP."""
    detail = get_codex_conversation(
        reader, conversation_key, effective_speed=effective_speed, limit=0,
        legacy_export=True)
    if detail.get("status") != "ok":
        return {"status": detail.get("status"), "conversation_key": conversation_key}
    state = _state_of(reader, conversation_key)
    if not detail["items"]:
        return {"status": "unavailable", "conversation_key": conversation_key,
                **state}
    from _lib_codex_conversation_export import render_codex_conversation_markdown
    from _lib_conversation_export import with_gap_note
    return {"status": "ok", "conversation_key": conversation_key,
            "markdown": with_gap_note(
                render_codex_conversation_markdown(detail), state)}
