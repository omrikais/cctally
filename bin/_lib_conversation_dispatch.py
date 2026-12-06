"""#294 S6 — provider-neutral conversation dispatch + Claude envelope adapter.

The thin identity-keyed dispatch S7 wires to routes (§5.1, §5.6). A bare Claude
``session_id`` routes to the EXISTING Claude query kernels (``_lib_conversation``
/ ``_lib_conversation_query`` — byte-untouched); an opaque ``IdentityV1``
conversation key routes by its ``source`` (``codex`` → the Codex kernels;
``claude`` → the bare-session path). Both providers return the SAME neutral
envelope family (browse / detail / outline / search), with provider-truthful
item/block kinds and a source-tagged ``tokens`` union.

The Claude side is a PURE per-field adapter (no Claude kernel edits): it re-shapes
the existing kernel outputs into the neutral envelopes and performs the
bidirectional cursor translation between uuid-based neutral ``item_key`` cursors
and Claude's internal rowid anchors (§5.6). All reads are adapter-level over the
untouched Claude tables via the public kernel helpers.

Public names (imported by the S7 wiring layer — do not rename):
``ConversationRef``, ``resolve_conversation_ref``, ``neutral_browse``,
``neutral_detail``, ``neutral_outline``, ``neutral_search``.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import re
import sqlite3

import _lib_codex_conversation_query as q
import _lib_conversation_query as lcq
from _lib_source_identity import canonical_identity_from_root_key

# ── constants ────────────────────────────────────────────────────────────────

# A bare Claude session id is a canonical UUID (Claude Code's sessionId shape).
# Anything that is neither an IdentityV1 key nor a UUID is garbage -> None.
_UUID_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)

# Opaque, privacy-safe encoding of Claude's ``(session_id, uuid)`` anchor into a
# neutral ``item_key`` (§5.6 adapter table). Domain-separated + truncated hash —
# never a reversible wrap of the raw ids. Resolution is by matching against the
# assembled items' anchors (canonical rendered-anchor rule), never a decode.
CLAUDE_ITEM_KEY_DOMAIN = b"cctally-claude-item-key-v1\0"

_DEFAULT_SPEED = "standard"


# ── ConversationRef + resolution (§5.1) ───────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class ConversationRef:
    """A resolved conversation reference.

    ``source``           — ``"claude"`` | ``"codex"``.
    ``conversation_key`` — opaque IdentityV1 form (minted for bare Claude session
                           ids; the input key echoed for IdentityV1 inputs).
    ``native_key``       — bare ``session_id`` (claude) / native thread id (codex).
    """

    source: str
    conversation_key: str
    native_key: str


def _mint_claude_conversation_key(session_id: str) -> str:
    """IdentityV1 ``claude``/``conversation`` key around a bare session id (§5.6).
    Unqualified (no source root / parent) so S7 can mint qualified variants
    later without a kernel change; both resolve to the same bare-session path."""
    return canonical_identity_from_root_key(
        "claude", "conversation", None, session_id, None)


def _decode_identity_v1(key: str):
    """Decode a ``v1.<b64url>`` IdentityV1 key to its payload dict, or ``None``
    when it is not a well-formed IdentityV1 (§5.1). Never raises."""
    if not isinstance(key, str) or not key.startswith("v1."):
        return None
    b64 = key[3:]
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    return payload


def resolve_conversation_ref(ref: str) -> "ConversationRef | None":
    """Resolve a neutral reference to its provider (§5.1).

    - a bare Claude ``session_id`` (UUID shape) → ``claude`` (key minted);
    - an ``IdentityV1`` ``codex``/``conversation`` key → ``codex``;
    - an ``IdentityV1`` ``claude``/``conversation`` key → ``claude`` (resolved to
      the bare-session path via ``nativeKey``);
    - invalid / non-``conversation`` / cross-kind / garbage → ``None``.

    There is NEVER a cross-provider fallback: a Codex key whose ``nativeKey`` UUID
    also exists as a Claude session resolves ``codex``-only, because routing keys
    solely on the decoded ``source`` field — collisions cannot cross-route by
    construction."""
    if not isinstance(ref, str) or not ref:
        return None
    payload = _decode_identity_v1(ref)
    if payload is not None:
        source = payload.get("source")
        kind = payload.get("resourceKind")
        native = payload.get("nativeKey")
        if kind != "conversation" or source not in ("claude", "codex"):
            return None
        if not isinstance(native, str) or not native:
            return None
        # Both codex and claude IdentityV1 inputs echo the input key; a claude
        # opaque key resolves to its bare-session native id (no re-mint).
        return ConversationRef(source=source, conversation_key=ref, native_key=native)
    if _UUID_RE.match(ref):
        return ConversationRef(
            source="claude",
            conversation_key=_mint_claude_conversation_key(ref),
            native_key=ref,
        )
    return None


# ── Claude adapter: item key + tokens union (§5.6) ────────────────────────────


def _claude_item_key(session_id: str, uuid: str | None) -> str:
    """Opaque neutral ``item_key`` over Claude's ``(session_id, uuid)`` anchor
    (§5.6). Same anchor Claude's kernels already use — the dispatch layer
    guarantees Codex and Claude keys never mix (distinct domain + prefix)."""
    raw = "\x00".join(("claude-row", session_id or "", uuid or "")).encode("utf-8")
    return "cliv1_" + hashlib.sha256(CLAUDE_ITEM_KEY_DOMAIN + raw).hexdigest()[:40]


def _claude_tokens_union(tokens: dict | None):
    """Source-tagged Claude ``tokens`` union member (§5.6). Native Claude cache
    vocabulary only — ``cache_create``/``cache_read``, never Codex fields. The
    assembly stamps ``cache_creation``; the neutral field is ``cache_create``."""
    if not isinstance(tokens, dict):
        return None
    return {
        "source": "claude",
        "input": tokens.get("input", 0) or 0,
        "output": tokens.get("output", 0) or 0,
        "cache_create": tokens.get("cache_creation", 0) or 0,
        "cache_read": tokens.get("cache_read", 0) or 0,
    }


def _sum_claude_tokens(items: list) -> dict:
    """Conversation-level Claude ``tokens`` union, summed over every assistant
    turn's per-turn ``tokens`` (§5.6)."""
    acc = {"input": 0, "output": 0, "cache_create": 0, "cache_read": 0}
    for it in items:
        tok = it.get("tokens")
        if not isinstance(tok, dict):
            continue
        acc["input"] += tok.get("input", 0) or 0
        acc["output"] += tok.get("output", 0) or 0
        acc["cache_create"] += tok.get("cache_creation", 0) or 0
        acc["cache_read"] += tok.get("cache_read", 0) or 0
    return {"source": "claude", **acc}


# ── Claude adapter: project attribution (§5.6) ────────────────────────────────


def _claude_project_attribution(
    cwd: object, cache: dict | None = None
) -> tuple[str | None, str | None]:
    """``(project_key, project_label)`` for a Claude session's canonical project
    identity (§5.6 adapter table). Derives the OPAQUE qualified key from the
    observed ``cwd`` git-root via the ``opaque_project_key`` precedent — two
    Claude projects sharing a basename resolve to the SAME display label but
    DISTINCT ``project_key``s (their git-root bucket paths differ), so they never
    merge in neutral facets/filters. The basename label stays display-only.

    ``cache`` is ``_resolve_project_key``'s memo dict; callers resolving many
    rows MUST share one dict across the batch, or every row repeats the
    realpath + parent-``.git`` stat walk the memo exists to avoid.

    Degrades to ``(None, None)`` when ``cwd`` is absent or the S3 kernel is
    unavailable — never guesses."""
    if not isinstance(cwd, str) or not cwd:
        return None, None
    try:
        from _cctally_cache import _resolve_project_key
        from _cctally_source_analytics import _project_label
        from _lib_source_identity import source_root_key
        from _lib_source_analytics import opaque_project_key
    except Exception:
        return None, None
    project = _resolve_project_key(cwd, "git-root", cache if cache is not None else {})
    resolved_key = project.bucket_path
    cwd_label = _project_label(cwd)
    project_label = (
        cwd_label if cwd_label in {"(home)", "(root)"}
        else _project_label(project.display_key)
    )
    try:
        # The git-root bucket path fully identifies the project; deriving the
        # root key from it keeps same-basename/different-root projects distinct.
        root_key = source_root_key(resolved_key)
        return opaque_project_key("claude", root_key, resolved_key), project_label
    except ValueError:
        return None, None


# ── Claude adapter: browse (§5.6 / §6.1) ──────────────────────────────────────


def _all_claude_conversations(conn: sqlite3.Connection) -> list[dict]:
    """Every Claude browse row (all history), paging the existing rollup/live
    ``list_conversations`` kernel to completion. Reused so cost/title/models stay
    the kernel's exact values (no re-implementation)."""
    out: list[dict] = []
    offset = 0
    while True:
        res = lcq.list_conversations(conn, sort="recent", limit=200, offset=offset)
        out.extend(res["conversations"])
        page = res["page"]
        if not page.get("has_more"):
            break
        offset = page.get("next_offset")
        if offset is None:
            break
    return out


@dataclasses.dataclass(frozen=True)
class ClaudeBrowseBase:
    """The store-derived half of a Claude browse envelope (#862 I8g).

    Everything ``_claude_browse`` reads from the stores: every browse row of
    the rollup/live kernel, each session's latest non-null ``cwd``, its minted
    conversation key, and whether the rollup was authoritative. A pure
    function of one read snapshot, so a caller that can certify the stores
    are unchanged may hand the same base to a later request. The project
    attribution is NOT in it: it resolves each ``cwd``'s git root on the
    filesystem, which no store revision certifies, so it is resolved again on
    every request. Treat it as immutable; the envelope copies what it emits.
    """

    convs: tuple
    cwds: tuple
    keys: tuple
    degraded: bool


def claude_browse_base(conn: sqlite3.Connection) -> ClaudeBrowseBase:
    """Read the store-derived half of the Claude browse (one snapshot)."""
    convs = tuple(_all_claude_conversations(conn))
    session_ids = [c["session_id"] for c in convs]
    cwd_map = lcq._session_latest_cwd_map(conn, session_ids)
    return ClaudeBrowseBase(
        convs=convs,
        cwds=tuple(cwd_map.get(sid) for sid in session_ids),
        keys=tuple(_mint_claude_conversation_key(sid) for sid in session_ids),
        # #717. Computed HERE, at the source: see `_claude_browse`.
        degraded=not lcq._rollup_authoritative(conn),
    )


def _claude_browse_row(
    conv: dict, conversation_key: str, attribution: tuple
) -> dict:
    project_key, project_label = attribution
    return {
        "conversation_key": conversation_key,
        "title": conv["title"],
        # project_key is the opaque qualified identity; project_label is the
        # display-only basename (may collide across roots — the key does not).
        "project_key": project_key,
        "project_label": project_label if project_label is not None else conv["project_label"],
        "started_utc": conv["started_utc"],
        "last_activity_utc": conv["last_activity_utc"],
        # count = Claude's existing physical message count (provider-defined
        # count semantics, §5.6 adapter table) — NOT the Codex rendered-item count.
        "count": conv["msg_count"],
        "cost_usd": conv["cost_usd"],
        "models": list(conv.get("models") or []),
        # Claude has no native conversation threading — no parent, never a fork.
        "parent": None,
        "is_fork": False,
    }


def _claude_browse(
    conn: sqlite3.Connection,
    *,
    effective_speed: str,
    project_key: str | None = None,
    model: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    selected: str | None = None,
    base: "ClaudeBrowseBase | None" = None,
) -> dict:
    """Claude browse envelope (§5.6 / §6.1). Claude is always authoritative — the
    status is always ``ok`` (never ``normalization_pending``). Facets are built
    over the full row set (before filtering); rows are ordered by last activity
    and paginated by ``conversation_key`` cursor — the SAME facet/sort/paginate
    helpers the Codex browse uses (cross-provider envelope parity).

    ``base`` is a `claude_browse_base` the caller certified current (#862 I8g);
    without one it is read from ``conn``."""
    del effective_speed  # Claude cost is already materialized on the rollup rows.
    if base is None:
        base = claude_browse_base(conn)
    # One shared memo dict for the whole batch: many sessions share a cwd, and
    # _resolve_project_key's fast-path only helps when the dict persists. The
    # attribution itself is resolved once per distinct cwd, in first-seen
    # order, so every row gets what the per-row call returned (#862 I8g).
    attribution_cache: dict = {}
    attributions: dict = {}
    rows = []
    for conv, cwd, conversation_key in zip(base.convs, base.cwds, base.keys):
        attribution = attributions.get(cwd)
        if attribution is None:
            attribution = attributions[cwd] = _claude_project_attribution(
                cwd, attribution_cache)
        rows.append(_claude_browse_row(conv, conversation_key, attribution))
    facets = q._browse_facets(rows)
    # #717. Computed HERE, at the source. An earlier draft of the spec claimed
    # this function already computed a `filter_degraded` and merely discarded
    # it; it did not, and correcting that is why §6 asks for computation
    # rather than propagation. The authority is `_rollup_authoritative` — the
    # absence of `conversation_sessions_backfill_pending` — and never the
    # pricing refusal latch, which coexists with an intact rollup.
    #
    # DELIBERATE DIVERGENCE from §6's "when degraded, projects: []", for this
    # producer only. §6 states that rule once for both Claude paths, and it is
    # right for the unqualified one, whose `projects` is a GROUP BY over the
    # `conversation_sessions` table and really is empty while that table is
    # being rebuilt. It is wrong here: these facets are derived from the browse
    # ROWS, and `_all_claude_conversations` pages `lcq.list_conversations`,
    # which falls back to a live GROUP BY over `conversation_messages` whenever
    # the rollup is not authoritative, so the rows — and the project facet
    # built from them — stay complete. Emptying them anyway hid two real
    # projects behind a "still indexing" message, which is what
    # `test_neutral_browse_claude_same_basename_distinct_project_key` caught.
    #
    # The flag therefore reports the same fact without the false emptiness, and
    # the client renders the explanatory line only where the list IS empty, so
    # a complete list still renders as itself.
    degraded = base.degraded
    filtered = [
        row for row in rows
        if (project_key is None or row["project_key"] == project_key)
        and (model is None or model in (row["models"] or []))
    ]
    filtered.sort(key=q._recent_sort_key, reverse=True)
    page_rows, page = q._paginate_rows(filtered, cursor=cursor, limit=limit)
    result = {"status": "ok", "rows": page_rows, "facets": facets, "page": page}
    if degraded:
        result["filter_degraded"] = True
    if selected is not None:
        selected_row = next(
            (row for row in rows if row["conversation_key"] == selected), None)
        if selected_row is not None:
            result["selected"] = selected_row
    return result


# ── Claude adapter: detail with cursor translation (§5.6) ─────────────────────


def _map_claude_item(session_id: str, it: dict) -> dict:
    """One Claude assembled item → the neutral detail item shape (§5.6). Claude's
    kinds/blocks pass through untranslated (both vocabularies are provider-truthful
    values of the same required field)."""
    own_uuid = it["anchor"]["uuid"]
    return {
        "item_key": _claude_item_key(session_id, own_uuid),
        "kind": it["kind"],
        "timestamp_utc": it.get("ts"),
        "model": it.get("model"),
        "blocks": it.get("blocks", []),
        "cost_usd": it.get("cost_usd"),
        "tokens": _claude_tokens_union(it.get("tokens")),
        "member_item_keys": [
            _claude_item_key(session_id, uuid)
            for uuid in it.get("member_uuids", []) if uuid != own_uuid
        ],
        "subagent_key": it.get("subagent_key"),
        "parent_item_key": (
            _claude_item_key(session_id, it["parent_uuid"])
            if it.get("parent_uuid") is not None else None
        ),
        "is_sidechain": bool(it.get("is_sidechain")),
        "meta_kind": it.get("meta_kind"),
        "skill_name": it.get("skill_name"),
        "command_name": it.get("command_name"),
        "cache_failure": it.get("cache_failure"),
    }


def _map_claude_subagent_meta(session_id: str, values: dict | None) -> dict:
    """Translate the one identity-bearing field in legacy subagent metadata."""
    return {
        key: ({
            **meta,
            "spawn_uuid": (
                _claude_item_key(session_id, meta["spawn_uuid"])
                if meta.get("spawn_uuid") is not None else None
            ),
        } if isinstance(meta, dict) else meta)
        for key, meta in (values or {}).items()
    }


def _resolve_claude_cursor(items: list, keys: list, cursor: str | None):
    """Translate a neutral ``item_key`` cursor to Claude's internal rowid anchor
    via the canonical rendered-anchor rule (§5.6). Returns
    ``(internal_id, "ok")`` when the cursor matches an emitted item anchor, or
    ``(None, "not_found")`` when the uuid is physically present but folded out of
    the rendered items, or absent entirely (pruned/rewritten history) — never a
    silent restart, never a mistaken-stale from an arbitrary duplicate."""
    if cursor is None:
        return None, "ok"
    try:
        idx = keys.index(cursor)
    except ValueError:
        return None, "not_found"
    return items[idx]["anchor"]["id"], "ok"


def _claude_detail(
    conn: sqlite3.Connection,
    session_id: str,
    conversation_key: str,
    *,
    after: str | None = None,
    before: str | None = None,
    tail: object = None,
    limit: int | None = None,
) -> dict:
    """Claude detail envelope (§5.6). Never emits ``normalization_pending``
    (Claude is always authoritative). ``unattributed_cost_usd`` is absent (Codex
    only); ``children``/``parent`` are empty/None (no native threading). Cursors
    round-trip through the uuid-based ``item_key`` anchor."""
    asm = lcq._assemble_session_memoized(conn, session_id)
    if asm is None:
        return {"status": "not_found", "conversation_key": conversation_key}
    items_all = asm["items"]
    # The canonical rendered anchors (assembly already dedups duplicate uuids and
    # promotes the rendered fragment); the cursor must match one of THESE.
    keys = [_claude_item_key(session_id, it["anchor"]["uuid"]) for it in items_all]
    internal_after, st = _resolve_claude_cursor(items_all, keys, after)
    if st == "not_found":
        return {"status": "not_found", "conversation_key": conversation_key}
    internal_before, st = _resolve_claude_cursor(items_all, keys, before)
    if st == "not_found":
        return {"status": "not_found", "conversation_key": conversation_key}
    res = lcq.get_conversation(
        conn, session_id,
        after=internal_after, before=internal_before,
        tail=bool(tail), limit=limit if limit is not None else 500,
    )
    page_items = res["items"]
    neutral_items = [_map_claude_item(session_id, it) for it in page_items]
    if page_items:
        has_after = bool(res["page"]["has_more"])
        has_before = bool(res["page"]["has_prev"])
        after_cur = _claude_item_key(session_id, page_items[-1]["anchor"]["uuid"]) if has_after else None
        before_cur = _claude_item_key(session_id, page_items[0]["anchor"]["uuid"]) if has_before else None
    else:
        has_after = has_before = False
        after_cur = before_cur = None
    page = {
        "total": len(items_all), "returned": len(page_items),
        "before": before_cur, "after": after_cur,
        "has_before": has_before, "has_after": has_after,
    }
    return {
        "status": "ok",
        "conversation_key": conversation_key,
        "title": res["title"],
        # #1037 twin: the reader header's project and branch slots, as the
        # native Claude detail carries them (no branch status for Claude).
        "project_label": res.get("project_label"),
        "git_branch": res.get("git_branch"),
        "items": neutral_items,
        "page": page,
        "subagent_meta": _map_claude_subagent_meta(
            session_id, res.get("subagent_meta")),
        "children": [],
        "parent": None,
        "total_cost_usd": res["cost_usd"],
        "tokens": _sum_claude_tokens(items_all),
    }


# ── Claude adapter: outline (§5.6) ────────────────────────────────────────────


def _claude_outline(
    conn: sqlite3.Connection, session_id: str, conversation_key: str,
) -> dict:
    """Claude outline envelope (§5.6), without weakening the native outline.

    The legacy kernel is the authority for navigation: it already derives tool
    failures, subagent topology, cache rebuilds, files, task completion, and the
    complete turn skeleton from the same assembled items as detail.  This
    adapter changes only identity-bearing fields from native UUIDs to neutral
    item keys and names the provider-neutral file fields.  Re-deriving a smaller
    outline from assembled blocks here previously stripped precisely the facts
    the qualified reader needs (#491).
    """
    o = lcq.get_conversation_outline(conn, session_id)
    if o is None:
        return {"status": "not_found", "conversation_key": conversation_key}

    def item_key(uuid):
        return _claude_item_key(session_id, uuid) if uuid is not None else None

    turns = []
    for turn in o["turns"]:
        own_key = item_key(turn["uuid"])
        neutral = {
            "item_key": own_key,
            "kind": turn["kind"],
            "label": turn["label"],
            "timestamp_utc": turn.get("ts"),
            "kinds": {turn["kind"]: 1},
            "member_item_keys": [
                item_key(uuid) for uuid in turn.get("member_uuids", [])
                if uuid != turn["uuid"]
            ],
            "subagent_key": turn.get("subagent_key"),
            "parent_item_key": item_key(turn.get("parent_uuid")),
            "is_sidechain": bool(turn.get("is_sidechain")),
        }
        for field in (
                "tools", "thinking", "model", "tokens", "meta_kind",
                "skill_name", "cache_failure"):
            if field in turn:
                neutral[field] = turn[field]
        turns.append(neutral)

    stats = dict(o["stats"])
    cache_failures = stats.get("cache_failures")
    if isinstance(cache_failures, dict):
        cache_failures = dict(cache_failures)
        cache_failures["rebuilds"] = [
            {**row, "uuid": item_key(row.get("uuid"))}
            for row in cache_failures.get("rebuilds", [])
        ]
        stats["cache_failures"] = cache_failures

    files = []
    for file in o.get("files", []):
        touches = [{
            "item_key": item_key(touch.get("uuid")),
            "timestamp_utc": None,
            "tool_use_id": touch.get("tool_use_id"),
            "op": touch.get("op"),
            "added": touch.get("add"),
            "removed": touch.get("del"),
        } for touch in file.get("touches", [])]
        tools = list(dict.fromkeys(
            touch["op"] for touch in touches if touch.get("op")))
        files.append({
            "file_path": file.get("path"),
            # The count-only neutral file shape requires a tool label.  Rich
            # Claude entries retain every native operation instead of claiming
            # that Write/MultiEdit touches were Edit calls.
            "tool": ",".join(tools),
            "count": len(touches),
            "added": file.get("add"),
            "removed": file.get("del"),
            "touches": touches,
        })

    subagent_meta = _map_claude_subagent_meta(
        session_id, o.get("subagent_meta"))
    task_completion = o.get("task_completion")
    if isinstance(task_completion, dict):
        task_completion = {
            **task_completion,
            "anchor_uuid": item_key(task_completion.get("anchor_uuid")),
        }
    return {
        "status": "ok",
        "conversation_key": conversation_key,
        "turns": turns,
        "subagent_meta": subagent_meta,
        "subagent_costs": o.get("subagent_costs", {}),
        "stats": stats,
        "files": files,
        "task_completion": task_completion,
        "children": [],
    }


# ── Claude adapter: search (§5.6 / §6.2) ──────────────────────────────────────


def _claude_search_hit_fields(conn: sqlite3.Connection, session_ids: list) -> dict:
    """``{session_id: (last_activity_utc, project_label)}`` for the search hits'
    conversations (§3.7). ``last_activity_utc`` is the conversation's
    ``MAX(timestamp_utc)`` (conversation-level, explicitly NOT the matched row's
    own time); ``project_label`` is the session's display-only project attribution.
    Resolved once per distinct non-empty session id."""
    sids = [s for s in dict.fromkeys(session_ids) if s]
    if not sids:
        return {}
    last_map: dict = {}
    placeholders = ",".join("?" for _ in sids)
    try:
        for sid, last in conn.execute(
                f"SELECT session_id, MAX(timestamp_utc) FROM conversation_messages "
                f"WHERE session_id IN ({placeholders}) GROUP BY session_id", sids):
            last_map[sid] = last
    except sqlite3.OperationalError:
        pass
    meta = lcq._session_latest_meta_map(conn, sids)
    attribution_cache: dict = {}
    out: dict = {}
    for sid in sids:
        cwd = meta.get(sid, (None, None))[0]
        _pk, project_label = _claude_project_attribution(cwd, attribution_cache)
        out[sid] = (last_map.get(sid), project_label)
    return out


def _claude_search(
    conn: sqlite3.Connection,
    query: str,
    *,
    kind: str = "all",
    limit: int = 20,
    cursor: str | None = None,
) -> dict:
    """Claude search envelope (§5.6). Reuses the existing Claude search kernel
    (FTS5/LIKE, the #149 shape); hits are re-shaped to the neutral union with a
    ``(session_id, uuid)`` ``item_key`` and cursor pagination over the kernel's
    offset paging."""
    try:
        offset = int(cursor) if cursor is not None else 0
    except (TypeError, ValueError):
        offset = 0
    res = lcq.search_conversations(
        conn, query, kind=kind, limit=limit, offset=max(0, offset))
    raw_hits = res.get("hits", [])
    # §3.7 conversation-level fields, resolved once per distinct session.
    fields = _claude_search_hit_fields(
        conn, [h.get("session_id") for h in raw_hits])
    hits = []
    for h in raw_hits:
        sid = h.get("session_id")
        uuid = h.get("uuid")
        last_act, project_label = fields.get(sid, (None, None))
        hits.append({
            "conversation_key": _mint_claude_conversation_key(sid) if sid else None,
            "item_key": _claude_item_key(sid, uuid) if (sid and uuid) else None,
            "title": h.get("title"),
            "snippet": h.get("snippet"),
            # #1036: the structured excerpt the viewer renders (the qualified
            # All-providers rail has nothing else that marks only real matches).
            "snippet_parts": h.get("snippet_parts", []),
            "badges": list(h.get("match_kinds") or []),
            "last_activity_utc": last_act,
            "project_label": project_label,
        })
    total = res.get("total", len(hits))
    returned = len(hits)
    next_offset = offset + returned
    next_cursor = str(next_offset) if next_offset < total else None
    return {
        "status": "ok",
        "query": res.get("query", query),
        "hits": hits,
        "total": total,
        "mode": res.get("mode"),
        "depth": res.get("search_depth"),
        "page": {"returned": returned, "cursor": next_cursor},
    }


# ── neutral entry points (§5.6) ───────────────────────────────────────────────


def neutral_browse(
    conn: sqlite3.Connection, *, source: str, effective_speed: str | None = None,
    **filters,
) -> dict:
    """Browse envelope for one source (§5.6). Codex routes to
    ``list_codex_conversations`` (with the ``normalization_pending`` status while
    migration 025 has not run); Claude routes to the adapter (always ``ok``).
    ``filters``: ``project_key``, ``model``, ``limit``, ``cursor`` (and, for
    Claude only, a certified ``base``, #862 I8g)."""
    speed = effective_speed or _DEFAULT_SPEED
    selected = filters.pop("selected", None)
    if selected is not None:
        selected_ref = resolve_conversation_ref(selected)
        selected = (selected_ref.conversation_key
                    if selected_ref is not None and selected_ref.source == source
                    else None)
    filters["selected"] = selected
    if source == "codex":
        return q.list_codex_conversations(conn, effective_speed=speed, **filters)
    if source == "claude":
        return _claude_browse(conn, effective_speed=speed, **filters)
    raise ValueError(f"unknown source: {source!r}")


def neutral_facets(
    conn: sqlite3.Connection, *, source: str, effective_speed: str | None = None,
) -> dict:
    """Facet-only collection envelope for one source.

    Codex has a dedicated rollup projection so the facets request never builds
    or prices a browse page that its transport discards.  Claude retains its
    established browse-derived facet contract.
    """
    speed = effective_speed or _DEFAULT_SPEED
    if source == "codex":
        return q.list_codex_conversation_facets(conn)
    if source == "claude":
        env = _claude_browse(conn, effective_speed=speed)
        # #717: this reshaping site keeps only `status` and `facets`, so the
        # flag has to be carried across it explicitly or it is dropped here.
        out = {"status": env.get("status"), "facets": env.get("facets") or {
            "projects": [], "models": []}}
        if env.get("filter_degraded"):
            out["filter_degraded"] = True
        return out
    raise ValueError(f"unknown source: {source!r}")


def neutral_detail(
    conn: sqlite3.Connection, ref: str, *, effective_speed: str | None = None,
    after: str | None = None, before: str | None = None,
    tail: object = None, limit: int | None = None,
) -> dict:
    """Detail envelope for a neutral reference (§5.6). Unknown/garbage refs → the
    ``not_found`` envelope echoing the requested reference."""
    cref = resolve_conversation_ref(ref)
    if cref is None:
        return {"status": "not_found", "conversation_key": ref}
    speed = effective_speed or _DEFAULT_SPEED
    if cref.source == "codex":
        return q.get_codex_conversation(
            conn, cref.conversation_key, effective_speed=speed,
            after=after, before=before, tail=bool(tail),
            limit=limit if limit is not None else 200)
    return _claude_detail(
        conn, cref.native_key, cref.conversation_key,
        after=after, before=before, tail=tail, limit=limit)


def neutral_outline(
    conn: sqlite3.Connection, ref: str, *, effective_speed: str | None = None,
) -> dict:
    """Outline envelope for a neutral reference (§5.6)."""
    cref = resolve_conversation_ref(ref)
    if cref is None:
        return {"status": "not_found", "conversation_key": ref}
    speed = effective_speed or _DEFAULT_SPEED
    if cref.source == "codex":
        return q.get_codex_conversation_outline(
            conn, cref.conversation_key, effective_speed=speed)
    return _claude_outline(conn, cref.native_key, cref.conversation_key)


def neutral_search(
    conn: sqlite3.Connection, query: str, *, source: str, kind: str = "all",
    effective_speed: str | None = None, limit: int = 20, cursor: str | None = None,
) -> dict:
    """Search envelope for one source (§5.6). Search is per-source by
    construction — the kernels never merge providers.

    §4.3 external cursor codec: the ``cursor`` argument is the EXTERNAL
    (base64url) form and the returned ``page.cursor`` is likewise external — the
    kernel's raw cursor (a NUL-separated ``conversation_key\\x00item_key`` for
    Codex; an offset for Claude) never leaves the process. An undecodable incoming
    cursor raises :class:`InvalidSearchCursor` (the route/CLI maps it to 400 /
    exit 2)."""
    speed = effective_speed or _DEFAULT_SPEED
    raw_cursor = decode_search_cursor(cursor) if cursor is not None else None
    if source == "codex":
        env = q.search_codex_conversations(
            conn, query, kind=kind, effective_speed=speed,
            limit=limit, cursor=raw_cursor)
    elif source == "claude":
        env = _claude_search(conn, query, kind=kind, limit=limit, cursor=raw_cursor)
    else:
        raise ValueError(f"unknown source: {source!r}")
    page = env.get("page")
    if isinstance(page, dict) and page.get("cursor") is not None:
        page["cursor"] = encode_search_cursor(page["cursor"])
    return env


def neutral_events_preflight(conn: sqlite3.Connection, ref: str) -> dict:
    """Live-tail SSE preflight for a ``v1.`` key (spec §5.2): resolve →
    normalization authority (Codex) → conversation existence. The ``/events``
    route answers a non-``ok`` result as plain JSON per §2.3 BEFORE committing
    any SSE bytes — never a 200-SSE stream with nothing to say.

    Returns a status dict:
    - ``ok`` — carries ``source`` (``"claude"``/``"codex"``) and ``native_key``
      for the watch loop's provider-specific mechanics;
    - ``normalization_pending`` — Codex only, migration 025 not yet stamped (a
      legitimate empty state → HTTP 200 JSON);
    - ``not_found`` — an unresolvable/garbage ref, or a resolved ref whose
      conversation has no rows (→ HTTP 404 JSON).

    Cheap: a resolve + one authority probe + one existence probe — never a full
    detail assembly. Uniform for both providers (a ``v1.`` Claude key preflights
    the same way, then reuses the existing Claude mechanics internally)."""
    cref = resolve_conversation_ref(ref)
    if cref is None:
        return {"status": "not_found", "conversation_key": ref}
    if cref.source == "codex":
        if not q.codex_normalization_authoritative(conn):
            return {"status": "normalization_pending",
                    "conversation_key": cref.conversation_key}
        if not q.codex_conversation_exists(conn, cref.conversation_key):
            if q.codex_publication_pending(conn, cref.conversation_key):
                return {"status": "normalization_pending",
                        "conversation_key": cref.conversation_key}
            return {"status": "not_found",
                    "conversation_key": cref.conversation_key}
        return {"status": "ok", "conversation_key": cref.conversation_key,
                "source": "codex", "native_key": cref.native_key}
    # claude — the bare-session path reached via a v1.claude key.
    if not lcq.conversation_exists(conn, cref.native_key):
        return {"status": "not_found", "conversation_key": cref.conversation_key}
    return {"status": "ok", "conversation_key": cref.conversation_key,
            "source": "claude", "native_key": cref.native_key}


# ── external search-cursor codec (§4.3) ───────────────────────────────────────


class InvalidSearchCursor(ValueError):
    """An external search cursor that is not well-formed unpadded base64url over a
    UTF-8 kernel cursor (§4.3). The route/CLI maps it to 400 / exit 2."""


def encode_search_cursor(raw: str | None) -> str | None:
    """Encode a raw kernel search cursor to its external unpadded-base64url form
    (§4.3). ``None`` (no next page) stays ``None``. The kernel cursor embeds a NUL
    separator for Codex, so the raw value never leaves the process."""
    if raw is None:
        return None
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def decode_search_cursor(external: str | None) -> str | None:
    """Decode an external unpadded-base64url search cursor back to the raw kernel
    cursor (§4.3). ``None`` stays ``None``; an undecodable value raises
    :class:`InvalidSearchCursor`."""
    if external is None:
        return None
    if not isinstance(external, str):
        raise InvalidSearchCursor(external)
    padded = external + "=" * (-len(external) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, TypeError):
        raise InvalidSearchCursor(external)


# ── S7 entity operations: find / prompts / export / payload (§3) ──────────────

# Shared in-conversation find taxonomy (both providers; byte-equal tuples).
_FIND_KINDS = lcq._FIND_KINDS
# The whole-conversation export scope (the only scope a Codex ref accepts, §3.3).
_EXPORT_DEFAULT_SCOPE = "all"


def _claude_find(
    conn: sqlite3.Connection, session_id: str, conversation_key: str, query: str,
    *, kind: str, regex: bool, case: bool,
) -> dict:
    """Claude ``neutral_find`` adapter (§3.1): wraps ``find_in_conversation`` and
    re-anchors each uuid anchor to its neutral ``item_key`` — byte-equal to the
    ones detail serves — so S8's FindBar navigates both providers with one
    contract. Never emits ``normalization_pending`` (Claude is authoritative)."""
    res = lcq.find_in_conversation(
        conn, session_id, query, kind=kind, regex=regex, case=case)
    if res is None:
        return {"status": "not_found", "conversation_key": conversation_key}
    anchors = [
        {"item_key": _claude_item_key(session_id, a["uuid"]),
         "match_kinds": a["match_kinds"]}
        for a in res["anchors"]
    ]
    return {
        "status": "ok", "conversation_key": conversation_key,
        "total": res["total"], "anchors": anchors,
        "anchors_truncated": res["anchors_truncated"],
        "search_depth": res["search_depth"], "kind": res["kind"], "mode": res["mode"],
    }


def _claude_prompts(
    conn: sqlite3.Connection, session_id: str, conversation_key: str
) -> dict:
    """Claude ``neutral_prompts`` adapter (§3.2): wraps ``get_conversation_prompts``
    and re-anchors each uuid to its neutral ``item_key``."""
    res = lcq.get_conversation_prompts(conn, session_id)
    if res is None:
        return {"status": "not_found", "conversation_key": conversation_key}
    prompts = [
        {"item_key": _claude_item_key(session_id, p["uuid"]), "text": p["text"]}
        for p in res["prompts"]
    ]
    return {"status": "ok", "conversation_key": conversation_key, "prompts": prompts}


def _claude_export(
    conn: sqlite3.Connection, session_id: str, conversation_key: str, scope: str
) -> dict:
    """Claude ``neutral_export`` adapter (§3.3): wraps ``get_conversation_export``,
    passing ``scope`` through — all existing Claude scopes keep working unchanged."""
    md = lcq.get_conversation_export(conn, session_id, scope)
    if md is None:
        return {"status": "not_found", "conversation_key": conversation_key}
    return {"status": "ok", "conversation_key": conversation_key, "markdown": md}


def neutral_find(
    conn: sqlite3.Connection, ref: str, query: str, *, kind: str = "all",
    regex: bool = False, case: bool = False, effective_speed: str | None = None,
    limit: int = 100, cursor: str | None = None, direction: str = "next",
    around: str | None = None,
) -> dict:
    """In-conversation find for a neutral reference (§3.1). An unknown ``kind``
    raises ``ValueError`` (route → 400); an unknown/garbage ref → ``not_found``.
    Find never prices (``effective_speed`` accepted for signature symmetry)."""
    del effective_speed  # find never prices
    if kind not in _FIND_KINDS:
        raise ValueError(f"unknown kind: {kind}")
    cref = resolve_conversation_ref(ref)
    if cref is None:
        return {"status": "not_found", "conversation_key": ref}
    if cref.source == "codex":
        try:
            return q.find_occurrences_in_codex_conversation(
                conn,
                cref.conversation_key,
                query,
                kind=kind,
                regex=regex,
                case_sensitive=case,
                limit=limit,
                cursor=cursor,
                direction=direction,
                around=around,
            )
        except q.InvalidFindCursor:
            return {"status": "invalid_find_cursor"}
        except q.StaleFindCursor:
            return {"status": "stale_find_cursor"}
    return _claude_find(
        conn, cref.native_key, cref.conversation_key, query,
        kind=kind, regex=regex, case=case)


def neutral_prompts(conn: sqlite3.Connection, ref: str) -> dict:
    """Prompt spine for a neutral reference (§3.2)."""
    cref = resolve_conversation_ref(ref)
    if cref is None:
        return {"status": "not_found", "conversation_key": ref}
    if cref.source == "codex":
        return q.codex_conversation_prompts(conn, cref.conversation_key)
    return _claude_prompts(conn, cref.native_key, cref.conversation_key)


def neutral_export(
    conn: sqlite3.Connection, ref: str, *, scope: str = _EXPORT_DEFAULT_SCOPE,
    effective_speed: str | None = None,
) -> dict:
    """Whole-conversation Markdown export for a neutral reference (§3.3).

    Claude passes ``scope`` through unchanged. The Codex adapter accepts ONLY the
    default whole-conversation scope; any other scope value for a Codex ref is a
    ``validation_error`` status (the route/CLI maps it to 400 / exit 2), never a
    silent fallback."""
    cref = resolve_conversation_ref(ref)
    if cref is None:
        return {"status": "not_found", "conversation_key": ref}
    if cref.source == "codex":
        if scope not in (None, _EXPORT_DEFAULT_SCOPE):
            return {"status": "validation_error",
                    "conversation_key": cref.conversation_key,
                    "reason": "scope", "detail": scope}
        speed = effective_speed or _DEFAULT_SPEED
        return q.get_codex_conversation_export(
            conn, cref.conversation_key, effective_speed=speed)
    return _claude_export(
        conn, cref.native_key, cref.conversation_key,
        scope if scope is not None else _EXPORT_DEFAULT_SCOPE)


def neutral_payload(
    conn: sqlite3.Connection, ref: str, *, which: str,
    tool_use_id: str | None = None, block_key: str | None = None,
) -> dict:
    """Full-payload readback for a neutral reference (§3.4).

    Provider-specific selectors: Claude keeps its existing contract (``tool_use_id``
    + ``which ∈ {input, result}``), Codex uses ``block_key`` + ``which ∈ {call,
    output, event}``. Statuses: ``ok`` | ``not_found`` (404) | ``gone`` (410 — the physical
    record moved/mutated)."""
    cref = resolve_conversation_ref(ref)
    if cref is None:
        return {"status": "not_found", "conversation_key": ref}
    if cref.source == "codex":
        if not block_key or which not in ("call", "output", "event"):
            return {"status": "not_found", "block_key": block_key, "which": which}
        return q.read_codex_payload(conn, cref.conversation_key, block_key, which)
    # Claude: tool_use_id + which={input,result}, contract unchanged.
    if not tool_use_id or which not in ("input", "result"):
        return {"status": "not_found", "tool_use_id": tool_use_id, "which": which}
    if which == "result":
        # Both payload routes address the SAME logical object, so both resolve it
        # through the same carrier. A naive which="result" lookup finds the
        # backgrounded-MCP PLACEHOLDER row first and would serve "still running
        # after 120s" as the full response — 200, and silently wrong content.
        mode, loc = lcq.locate_result_payload(conn, cref.native_key, tool_use_id)
        if mode == "background_gone":
            # A KNOWN background placeholder whose notification is unresolvable:
            # gone (410), never not_found (404) and never the placeholder text.
            return {"status": "gone", "tool_use_id": tool_use_id, "which": which}
    else:
        mode = which
        loc = lcq.locate_tool_payload(conn, cref.native_key, tool_use_id, which)
    if loc is None:
        return {"status": "not_found", "tool_use_id": tool_use_id, "which": which}
    payload = lcq.read_located_payload(loc, tool_use_id, mode)
    if payload is None:
        return {"status": "gone", "tool_use_id": tool_use_id, "which": which}
    return {"status": "ok", **payload}
