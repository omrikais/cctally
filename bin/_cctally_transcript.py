"""cctally transcript — anonymized-by-default export + raw cross-session search
over the conversation cache (#281 S4 R4).

Thin CLI wrappers over the SAME kernels the dashboard HTTP routes use
(``get_conversation_export`` / ``search_conversations`` / ``build_anon_plan_for_db``
/ ``scrub_text``), so ``transcript export`` byte-matches ``GET …/export`` and the
viewer becomes scriptable.

- ``export``: anonymized Markdown by default; ``--raw`` disables the whole scrub
  (identity + secrets) and is byte-identical to the dashboard's raw export.
  Byte-exact emission: ``sys.stdout.buffer.write`` of the exact UTF-8 bytes (no
  ``print``, no added trailing newline — the render already ends in exactly one),
  or ``--output PATH`` writes the same exact bytes; nothing else on stdout.
  Unknown session → ``transcript: …`` on stderr, exit 1.
- ``search``: RAW output (a navigation surface, not a sharing artifact). Mirrors
  the full HTTP filter surface; date-only values parse through the SAME
  display-tz-aware helper the HTTP handler uses. Human table by default; ``--json``
  emits a ``schemaVersion``-stamped, explicitly camelCased envelope.

Accessor discipline: no ``_cctally_*`` sibling is imported directly; every helper
is reached via the call-time ``_cctally()`` accessor / ``_load_sibling`` (matching
the other command modules), except the pure ``_lib_fmt._boxed_table`` renderer.
"""
from __future__ import annotations

import os
import pathlib
import sys

from _cctally_core import StoreUnavailable, eprint
from _lib_fmt import _boxed_table


def _cctally():
    """Call-time accessor to the cctally module namespace (ns-patchable)."""
    return sys.modules["cctally"]


def cmd_transcript(args) -> int:
    import _cctally_transcript_lifecycle as lifecycle
    action = getattr(args, "transcript_action", None)
    command = {"export": _cmd_transcript_export,
               "search": _cmd_transcript_search}.get(action)
    if command is not None:
        try:
            return command(args)
        except lifecycle.troubles() as exc:
            eprint("transcript: the transcript index cannot be used now: "
                   f"{lifecycle.trouble_text(exc)}")
            return 3
    eprint("transcript: expected a subcommand (`export` or `search`)")
    return 2


# ---- export ----------------------------------------------------------------

_SPEED_ONLY_CODEX_MSG = "transcript: --speed applies only to Codex conversations"
# A conversation whose first publication waits for the rest of its files
# (#968). A background worker finishes it, not the next cache open, so the note
# names no mechanism (operator decision D5).
_PENDING_EXPORT_MSG = (
    "transcript: Codex conversation is not yet normalized — retry shortly")


def _emit_export(md: str, output) -> None:
    """Byte-exact emission shared by the bare and qualified export paths: the exact
    UTF-8 bytes to ``--output`` or to stdout (no ``print``, no added trailing
    newline — the render already ends in exactly one), so the CLI byte-matches
    ``GET /api/conversation/<id>/export``."""
    data = md.encode("utf-8")
    if output:
        pathlib.Path(output).write_bytes(data)
    else:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def _cmd_transcript_export(args) -> int:
    c = _cctally()
    session_id = args.session_id
    scope = getattr(args, "scope", "all")
    raw = bool(getattr(args, "raw", False))
    output = getattr(args, "transcript_output", None)
    speed_arg = getattr(args, "speed", None)   # None sentinel = flag omitted

    if session_id.startswith("v1."):
        return _cmd_transcript_export_qualified(
            c, args, session_id, scope, raw, output, speed_arg)

    # Legacy bare Claude path — byte-untouched. --speed is Codex pricing behavior,
    # so an explicit value on any non-Codex ref is a usage error (resolved-source
    # rule, §4.1) — never a silent no-op.
    if speed_arg is not None:
        eprint(_SPEED_ONLY_CODEX_MSG)
        return 2

    account_key, account_error = c.resolve_account_filter(
        args, "claude", needs_cache=True
    )
    if account_error is not None:
        return account_error

    return _export_claude(
        c, session_id, f"session {session_id!r}", scope, raw, output,
        account_key)


#: The M5 refusal, verbatim. Exit 3 is the code `docs/commands/transcript.md`
#: already uses for an attribution cache that cannot be established.
_ANON_UNAVAILABLE_MSG = (
    "transcript: anonymized export is unavailable: {count} Codex project "
    "path(s) could not be read; run cctally cache-sync --source codex --rebuild"
)
_ANON_AMBIGUOUS_MSG = (
    "transcript: anonymized export is unavailable: {count} Codex project "
    "path(s) have ambiguous account provenance; use --raw or omit --account"
)


_ANON_INDEXING_MSG = (
    "transcript: anonymized export is unavailable until every transcript is "
    "read ({share:.0%} so far); run cctally cache-sync --source {source}, or "
    "use --raw"
)
_NO_INDEX_MSG = (
    "transcript: the {provider} transcripts are not indexed yet; run cctally "
    "cache-sync --source {source}")
_INDEXING_MSG = (
    "transcript: {share:.0%} of the {provider} transcripts are indexed so far; "
    "the answer may be incomplete")
_READ_TIMEOUT_MSG = "transcript: reading the transcripts took too long"
#: A command may wait longer for one large conversation than a page may.
_EXPORT_DEADLINE_SECONDS = 120.0


def _no_index(source: str) -> None:
    eprint(_NO_INDEX_MSG.format(source=source, provider=source.title()))


def _still_indexing(source: str, share: float) -> None:
    eprint(_INDEXING_MSG.format(share=share, provider=source.title()))


def _unreadable(label: str, state: dict) -> int:
    from _lib_conversation_export import gap_cause
    eprint(f"transcript: the conversation for {label} cannot be read: "
           f"{gap_cause(state)}")
    return 1


def _read_transcripts(source, account_key, kernel, deadline_s=None):
    """``(kernel(reader), share of the transcripts that is indexed)``; the
    share is None once all of them are.

    #787 / #861 (spec 5.11, D7): the first session of the reader runs the
    startup phase at `process` when a store needs it. A generation that is
    published while the kernel runs starts it again. Raises
    ``StoreUnavailable`` with reason ``absent`` when nothing is indexed."""
    import _cctally_transcript_lifecycle
    import _lib_transcript_reader as transcripts
    _cctally_transcript_lifecycle.go_on_filling(source)
    options = {} if deadline_s is None else {"deadline_s": deadline_s}
    for attempt in range(3):
        try:
            with transcripts.open_reader(
                    source, account=account_key, policy="command",
                    **options) as reader:
                answer = kernel(reader)
                reader.recheck()
                return answer, reader.indexing
        except transcripts.TranscriptChanged:
            if attempt == 2:
                raise


def _export_claude(c, session_id, label, scope, raw, output,
                   account_key) -> int:
    """Both forms of a Claude export. Byte-matches the route of the same
    form."""
    cq = c._load_sibling("_lib_conversation_query")

    def kernel(reader):
        export = cq.get_conversation_export(reader, session_id, scope)
        if export is None or export.markdown is None or raw:
            return export, None
        return export, cq.build_anon_plan_for_db(
            reader, home_dir=os.path.expanduser("~"))

    try:
        (export, plan), indexing = _read_transcripts(
            "claude", account_key, kernel, _EXPORT_DEADLINE_SECONDS)
    except cq.AnonNamesIncomplete as exc:
        eprint(_ANON_INDEXING_MSG.format(share=exc.share, source="claude"))
        return 3
    except TimeoutError:
        eprint(_READ_TIMEOUT_MSG)
        return 1
    except StoreUnavailable as exc:
        if exc.reason != "absent":
            raise
        eprint(f"transcript: no conversation found for {label}")
        _no_index("claude")
        return 1
    if indexing is not None:
        _still_indexing("claude", indexing)
    if export is None:
        eprint(f"transcript: no conversation found for {label}")
        return 1
    if export.markdown is None:
        return _unreadable(label, export.state)
    md = export.markdown
    if plan is not None:
        md = c._load_sibling("_lib_conversation_anon").scrub_text(md, plan)
    _emit_export(md, output)
    return 0


def _cmd_transcript_export_qualified(
        c, args, session_id, scope, raw, output, speed_arg) -> int:
    """Qualified (``v1.``) export via the neutral dispatch layer (§4.1). Anonymized
    by default with the QUALIFIED provider-aware plan (§3.6); ``--raw`` escapes.
    Byte-matches ``GET /api/conversation/<v1key>/export`` in both modes."""
    disp = c._load_sibling("_lib_conversation_dispatch")
    cref = disp.resolve_conversation_ref(session_id)
    if cref is None:
        payload = disp._decode_identity_v1(session_id)
        if payload is not None and payload.get("source") == "antigravity":
            # #1144 S1 spec §6.1: S1 can mint Antigravity conversation keys,
            # but no transcript store holds one until S4. Refuse it as an
            # unknown key before any store is opened (or created).
            eprint(f"transcript: no conversation found for key {session_id!r}")
            return 1
    # Resolved-source --speed rejection (§4.1): explicit --speed (any value,
    # including auto) is a usage error unless the ref resolves to source == codex.
    if speed_arg is not None and (cref is None or cref.source != "codex"):
        eprint(_SPEED_ONLY_CODEX_MSG)
        return 2
    speed = c._resolve_codex_speed(speed_arg or "auto")
    provider = cref.source if cref is not None else "claude"
    account_key, account_error = c.resolve_account_filter(
        args, provider, needs_cache=True
    )
    if account_error is not None:
        return account_error

    if provider == "claude":
        return _export_claude(
            c, cref.native_key if cref is not None else session_id,
            f"key {session_id!r}", scope, raw, output, account_key)

    cq = c._load_sibling("_lib_conversation_query")
    label = f"key {session_id!r}"

    def kernel(reader):
        env = disp.neutral_export(
            reader, session_id, scope=scope, effective_speed=speed)
        if env.get("status") != "ok" or raw:
            return env, None
        return env, cq.build_anon_plan_for_sources(
            reader, home_dir=os.path.expanduser("~"), sources={cref.source})

    try:
        (env, names), indexing = _read_transcripts(
            "codex", account_key, kernel, _EXPORT_DEADLINE_SECONDS)
    except cq.AnonNamesIncomplete as exc:
        eprint(_ANON_INDEXING_MSG.format(share=exc.share, source="codex"))
        return 3
    except TimeoutError:
        eprint(_READ_TIMEOUT_MSG)
        return 1
    except StoreUnavailable as exc:
        if exc.reason != "absent":
            raise
        eprint(f"transcript: no conversation found for {label}")
        _no_index("codex")
        return 1
    if indexing is not None:
        _still_indexing("codex", indexing)
    status = env.get("status")
    if status == "normalization_pending":
        eprint(_PENDING_EXPORT_MSG)
        return 1
    if status == "validation_error":
        eprint(f"transcript: scope {scope!r} is not supported for a Codex "
               f"conversation (only the whole-conversation export)")
        return 2
    if status == "unavailable":
        return _unreadable(label, env)
    if status != "ok":
        eprint(f"transcript: no conversation found for {label}")
        return 1
    md = env["markdown"]
    if names is not None:
        # #850 M5. A Codex project path the store cannot read cannot become
        # a scrub token, and such a path can appear in ANY transcript, so
        # the anonymized export refuses while any of them is undecodable
        # rather than emitting bytes that only look scrubbed. `--raw` and
        # `search` escape, and a Claude-only plan never reaches this.
        if names.undecodable_cwd_rows:
            eprint(_ANON_UNAVAILABLE_MSG.format(
                count=names.undecodable_cwd_rows))
            return 3
        if names.ambiguous_cwd_rows:
            eprint(_ANON_AMBIGUOUS_MSG.format(
                count=names.ambiguous_cwd_rows))
            return 3
        md = c._load_sibling("_lib_conversation_anon").scrub_text(
            md, names.plan)

    _emit_export(md, output)
    return 0


# ---- search ----------------------------------------------------------------

def _cmd_transcript_search(args) -> int:
    if getattr(args, "source", "claude") == "codex":
        return _cmd_transcript_search_codex(args)
    return _cmd_transcript_search_claude(args)


def _cmd_transcript_search_claude(args) -> int:
    c = _cctally()
    query = args.query
    kind = getattr(args, "kind", "all")
    limit = getattr(args, "limit", 50)
    offset = getattr(args, "offset", 0)
    projects = getattr(args, "project", None) or None
    models = getattr(args, "model", None) or None
    cost_min = getattr(args, "cost_min", None)
    cost_max = getattr(args, "cost_max", None)
    rebuild_min = getattr(args, "rebuild_min", None)
    account_key, account_error = c.resolve_account_filter(
        args, "claude", needs_cache=True
    )
    if account_error is not None:
        return account_error

    # Date-only bounds parse through the SAME display-tz-aware helper the HTTP
    # filter handler uses (no second parser) — reuse, don't reimplement.
    date_from_in = getattr(args, "date_from", None)
    date_to_in = getattr(args, "date_to", None)
    df = dtt = None
    if date_from_in or date_to_in:
        tz = c.resolve_display_tz(args, c.load_config())
        tz_name = tz.key if tz is not None else None
        dates = c._load_sibling("_lib_dashboard_dates")
        try:
            df, dtt = dates.parse_filter_date_range(
                date_from_in, date_to_in, tz_name=tz_name)
        except ValueError as exc:
            eprint(f"transcript: {exc}")
            return 2

    cq = c._load_sibling("_lib_conversation_query")
    # --cursor goes on with a search that had to stop before the last
    # transcript; --offset is the paging of every other one.
    cursor = getattr(args, "cursor", None)
    from _lib_transcript_search import InvalidContinuation
    try:
        result, indexing = _read_transcripts(
            "claude", account_key, lambda reader: cq.search_conversations(
                reader, query, limit=limit, offset=offset, kind=kind,
                date_from=df, date_to=dtt, projects=projects, models=models,
                cost_min=cost_min, cost_max=cost_max, rebuild_min=rebuild_min,
                continuation=cursor))
    except InvalidContinuation:
        eprint("transcript: invalid --cursor")
        return 2
    except ValueError as exc:            # unknown kind (belt-and-suspenders)
        eprint(f"transcript: {exc}")
        return 2
    except TimeoutError:
        eprint(_READ_TIMEOUT_MSG)
        return 1
    except StoreUnavailable as exc:
        if exc.reason != "absent":
            raise
        # Navigation, and "nothing yet" is truthful.
        _no_index("claude")
        result = {"query": query, "hits": [], "total": 0, "kind": kind,
                  "mode": None, "search_depth": None}
        indexing = 0.0
    else:
        if indexing is not None:
            _still_indexing("claude", indexing)
    if indexing is not None:
        result["indexing"] = indexing

    if getattr(args, "json", False):
        payload = c.stamp_schema_version(_search_to_camel(result))
        print(_json_dumps(payload))
        return 0
    _render_search_table(result)
    return 0


# ---- search (Codex) --------------------------------------------------------

def _cmd_transcript_search_codex(args) -> int:
    """``transcript search --source codex`` (§4.3). The Codex search kernel has no
    filter axes and paginates by opaque cursor, so ``--offset`` and the Claude-only
    filter flags are usage errors, and ``--cursor`` carries the external cursor."""
    c = _cctally()
    query = args.query
    kind = getattr(args, "kind", "all")
    limit = getattr(args, "limit", 50)
    cursor = getattr(args, "cursor", None)
    as_json = bool(getattr(args, "json", False))
    account_key, account_error = c.resolve_account_filter(
        args, "codex", needs_cache=True
    )
    if account_error is not None:
        return account_error

    # Pagination + filter axes the Codex kernel does not have → exit 2 (silently
    # ignoring a filter would fabricate results).
    if getattr(args, "offset", 0):
        eprint("transcript: --offset is not supported with --source codex "
               "(use --cursor)")
        return 2
    rejected = []
    if getattr(args, "project", None):
        rejected.append("--project")
    if getattr(args, "model", None):
        rejected.append("--model")
    if getattr(args, "date_from", None):
        rejected.append("--date-from")
    if getattr(args, "date_to", None):
        rejected.append("--date-to")
    if getattr(args, "cost_min", None) is not None:
        rejected.append("--cost-min")
    if getattr(args, "cost_max", None) is not None:
        rejected.append("--cost-max")
    if getattr(args, "rebuild_min", None) is not None:
        rejected.append("--rebuild-min")
    if rejected:
        eprint(f"transcript: {', '.join(rejected)} not supported with "
               f"--source codex")
        return 2

    disp = c._load_sibling("_lib_conversation_dispatch")
    # Validate the external cursor up front → exit 2 on a bad token.
    if cursor is not None:
        try:
            disp.decode_search_cursor(cursor)
        except disp.InvalidSearchCursor:
            eprint("transcript: invalid --cursor")
            return 2

    from _lib_transcript_search import InvalidContinuation
    try:
        result, indexing = _read_transcripts(
            "codex", account_key, lambda reader: disp.neutral_search(
                reader, query, source="codex", kind=kind,
                effective_speed=c._resolve_codex_speed("auto"),
                limit=limit, cursor=cursor))
    except InvalidContinuation:
        eprint("transcript: invalid --cursor")
        return 2
    except TimeoutError:
        eprint(_READ_TIMEOUT_MSG)
        return 1
    except StoreUnavailable as exc:
        if exc.reason != "absent":
            raise
        # Navigation, and "nothing yet" is truthful (§4.3).
        _no_index("codex")
        result, indexing = {"query": query}, 0.0
    else:
        if indexing is not None:
            _still_indexing("codex", indexing)
    if indexing is not None:
        result["indexing"] = indexing

    if as_json:
        payload = c.stamp_schema_version(_codex_search_to_camel(result, query))
        print(_json_dumps(payload))
        return 0
    _render_codex_search_table(args, result)
    return 0


def _codex_search_to_camel(result: dict, query: str) -> dict:
    """The pinned, stamped-first camelCase Codex search envelope (§4.3):
    ``{schemaVersion, source, query, mode, total, hits[...], nextCursor}``, and
    what the search left out, named as in the Claude envelope. The leading
    ``schemaVersion`` is inserted by ``stamp_schema_version``."""
    hits = [
        {
            "conversationKey": h.get("conversation_key"),
            "itemKey": h.get("item_key"),
            "title": h.get("title"),
            "snippet": h.get("snippet"),
            "badges": h.get("badges", []),
            "lastActivityUtc": h.get("last_activity_utc"),
            "projectLabel": h.get("project_label"),
            **_state_to_camel(h),
        }
        for h in result.get("hits", [])
    ]
    return {
        "source": "codex",
        "query": result.get("query", query),
        "mode": result.get("mode"),
        "total": result.get("total", 0),
        "hits": hits,
        "nextCursor": (result.get("page") or {}).get("cursor"),
        **_limits_to_camel(result),
    }


def _render_codex_search_table(args, result: dict) -> None:
    """Codex human table: Key / When / Project / Kinds / Snippet (§4.3). ``Key`` is
    the full untruncated ``v1.`` conversation key (so search → export pipes);
    ``When`` renders ``last_activity_utc`` through the display-tz chokepoint;
    ``Project`` is ``—`` when null; ``Kinds`` are the hit badges."""
    c = _cctally()
    hits = result.get("hits", [])
    if not hits:
        print("No matching transcripts.")
        _render_search_limits(result)
        return
    tz = c.resolve_display_tz(args, c.load_config())
    rows = []
    for h in hits:
        last = h.get("last_activity_utc")
        when = c.format_display_dt(
            last, tz, fmt="%Y-%m-%d %H:%M", suffix=True) if last else ""
        kinds = ",".join(h.get("badges") or []) or "-"
        rows.append([
            h.get("conversation_key") or "",     # full, untruncated key
            when,
            h.get("project_label") or "—",
            kinds,
            (h.get("snippet") or "").strip(),
        ])
    table = _boxed_table(
        ["Key", "When", "Project", "Kinds", "Snippet"], rows,
        ["left", "left", "left", "left", "left"])
    print(table)
    total = result.get("total", len(hits))
    print(f"\n{len(hits)} of {total} match(es)")
    next_cursor = (result.get("page") or {}).get("cursor")
    if next_cursor:
        print(f"next: --cursor {next_cursor}")
    _render_search_limits(result)


def _json_dumps(payload) -> str:
    import json
    return json.dumps(payload, indent=2)


def _search_to_camel(result: dict) -> dict:
    """Explicit recursive camelCase mapping of the ``search_conversations`` result
    (this command's own serializer — ``stamp_schema_version`` only inserts the
    leading key). Top level then hit level, per spec §7."""
    out = {
        "query": result.get("query", ""),
        "mode": result.get("mode"),
        "hits": [_hit_to_camel(h) for h in result.get("hits", [])],
        "total": result.get("total", 0),
        "kind": result.get("kind"),
        "searchDepth": result.get("search_depth"),
    }
    return {**out, **_limits_to_camel(result)}


def _limits_to_camel(result: dict) -> dict:
    """What a search left out."""
    out = {name: result[name] for name in ("incomplete", "indexing")
           if result.get(name) is not None}
    if result.get("partial"):
        out["partial"] = {
            "searchedToUtc": result["partial"]["searched_to_utc"],
            "nextCursor": result["partial"]["next_cursor"]}
    return out


def _state_to_camel(hit: dict) -> dict:
    return {name: hit[key] for name, key in (
        ("sourceState", "source_state"),
        ("sourceStateReason", "source_state_reason"),
        ("incomplete", "incomplete")) if key in hit}


def _hit_to_camel(h: dict) -> dict:
    return {
        "sessionId": h.get("session_id"),
        "uuid": h.get("uuid"),
        "projectLabel": h.get("project_label"),
        "title": h.get("title"),
        "ts": h.get("ts"),
        "snippet": h.get("snippet"),
        "matchKinds": h.get("match_kinds", []),
        "costUsd": h.get("cost_usd", 0.0),
        **_state_to_camel(h),
    }


def _render_search_table(result: dict) -> None:
    hits = result.get("hits", [])
    if not hits:
        print("No matching transcripts.")
        _render_search_limits(result)
        return
    rows = []
    for h in hits:
        kinds = ",".join(h.get("match_kinds") or []) or "-"
        rows.append([
            h.get("session_id") or "",
            h.get("ts") or "",
            h.get("project_label") or "",
            kinds,
            (h.get("snippet") or "").strip(),
        ])
    table = _boxed_table(
        ["Session", "When", "Project", "Kinds", "Snippet"], rows,
        ["left", "left", "left", "left", "left"])
    print(table)
    total = result.get("total", len(hits))
    depth = result.get("search_depth")
    suffix = f"  (search depth: {depth})" if depth and depth != "full" else ""
    print(f"\n{len(hits)} of {total} match(es){suffix}")
    _render_search_limits(result)


def _render_search_limits(result: dict) -> None:
    """What the search left out, and how to go on with it."""
    count = result.get("incomplete")
    if count:
        print(f"{count} conversation(s) could not be searched in full")
    partial = result.get("partial")
    if partial:
        reached = partial.get("searched_to_utc")
        print("the search stopped early" + (
            f" at conversations active {reached}" if reached else ""))
        print(f"next: --cursor {partial['next_cursor']}")
