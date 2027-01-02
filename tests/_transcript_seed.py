"""Transcript files for tests, written from the rows a test wants to read back.

A test states the rows it needs in the column names of `conversation_messages`
or `codex_conversation_messages`. The helper writes the JSONL file whose parsing
gives those rows, and the product's own ingest reads it. A test therefore never
depends on how the store lays the rows out.

Every stated value is checked against the product's parser before a byte is
written. A row that no parser would produce raises `ValueError`: such a row
describes a state no user can have, so a test built on it proves nothing.

`byte_offset`, `line_offset`, `source_path`, `account_key` and `id` cannot be
stated. The file and the login at ingest time decide them.
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import pathlib
import re
import sys
from pathlib import Path

_BIN = pathlib.Path(__file__).resolve().parents[1] / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import _lib_codex_conversation as _codex  # noqa: E402
import _lib_conversation as _claude  # noqa: E402
import _lib_jsonl  # noqa: E402

def _refuse(row: dict, reason: str) -> ValueError:
    shown = {k: v for k, v in row.items() if k in (
        "uuid", "entry_type", "kind", "timestamp_utc", "msg_id", "call_id")}
    return ValueError(f"no parser produces this row {shown}: {reason}")


def _lines(objects) -> bytes:
    out = bytearray()
    for obj in objects:
        if isinstance(obj, str):
            out += obj.encode("utf-8")
        else:
            out += json.dumps(obj, separators=(",", ":"),
                              ensure_ascii=False).encode("utf-8") + b"\n"
    return bytes(out)


# --- Claude ------------------------------------------------------------------

_CLAUDE_COLUMNS = frozenset((
    "session_id", "uuid", "parent_uuid", "timestamp_utc", "entry_type", "text",
    "blocks_json", "model", "msg_id", "req_id", "cwd", "git_branch",
    "is_sidechain", "source_tool_use_id", "stop_reason", "attribution_skill",
    "attribution_plugin", "search_tool", "search_thinking",
))
_CLAUDE_EXTRAS = frozenset(("usage", "cost_usd_raw"))
_RESULT_META = (
    ("total_tokens", "totalTokens"),
    ("total_duration_ms", "totalDurationMs"),
    ("total_tool_use_count", "totalToolUseCount"),
    ("status", "status"),
)


def _media_item(block: dict, kind: str) -> dict:
    size = block.get("bytes", 0)
    return {"type": kind, "source": {
        "type": "base64", "media_type": block.get("media_type"),
        "data": "A" * size}}


def _tool_input(row: dict, block: dict) -> dict:
    if block.get("input_truncated"):
        raise _refuse(row, "a truncated tool input cannot be written back; "
                           "state the whole record with 'record'")
    if "input" in block:
        return block["input"]
    summary = block.get("input_summary")
    if summary:
        try:
            return json.loads(summary)
        except json.JSONDecodeError:
            raise _refuse(row, "tool_use needs 'input'") from None
    return {}


def _result_content(row: dict, block: dict):
    text = block.get("text", "")
    if block.get("truncated"):
        full = block.get("full_length", len(text) + 1)
        if full <= len(text):
            raise _refuse(row, "a truncated result is longer than its text")
        text += "." * (full - len(text))
    media = block.get("media")
    if not media:
        return text
    content = [{"type": "text", "text": text}] if text else []
    return content + [_media_item(m, m["kind"]) for m in media]


def _tool_use_result(block: dict) -> dict | None:
    """The record-level `toolUseResult` that attaches a result's extra keys."""
    out: dict = {}
    stamp = _claude._nested_agent_stamp_from_text(block.get("text"))
    if "agent_id" in block and stamp != (
            block["agent_id"], block.get("subagent_meta", {})):
        out["agentId"] = block["agent_id"]
        meta = block.get("subagent_meta", {})
        out.update({src: meta[key] for key, src in _RESULT_META if key in meta})
    if "ask_answers" in block:
        out["answers"] = block["ask_answers"]
        if "ask_annotations" in block:
            out["annotations"] = block["ask_annotations"]
    if "bash_stderr" in block or "bash_interrupted" in block:
        out["stdout"] = block.get("text", "")
        out["stderr"] = block.get("bash_stderr", "")
        out["interrupted"] = bool(block.get("bash_interrupted"))
    if "web_search" in block:
        out["query"] = block["web_search"]["query"]
        out["results"] = [{"content": block["web_search"]["links"]}]
    if "web_fetch" in block:
        out["code"] = block["web_fetch"]["code"]
        out["codeText"] = block["web_fetch"].get("code_text", "")
        out["result"] = block.get("text", "")
    if "task_id" in block:
        out["task"] = {"id": block["task_id"]}
    if "task_list" in block:
        out["tasks"] = block["task_list"]
    return out or None


def _content_item(row: dict, block: dict) -> dict:
    kind = block.get("kind")
    if kind == "text":
        if "task_id" in block:
            raise _refuse(row, "a background-task body is an attachment "
                               "record; state it with 'record'")
        return {"type": "text", "text": block.get("text", "")}
    if kind == "thinking":
        return {"type": "thinking", "thinking": block.get("text", ""),
                "signature": ""}
    if kind == "tool_use":
        return {"type": "tool_use", "id": block.get("id"),
                "name": block.get("name"), "input": _tool_input(row, block)}
    if kind == "tool_result":
        item = {"type": "tool_result", "tool_use_id": block.get("tool_use_id"),
                "content": _result_content(row, block)}
        if block.get("is_error"):
            item["is_error"] = True
        return item
    if kind in ("image", "document"):
        return _media_item(block, kind)
    if kind == "tool_reference":
        return {"type": "tool_reference", "name": block.get("name")}
    raise _refuse(row, f"unknown block kind {kind!r}")


def _claude_record(row: dict, session_id: str) -> dict:
    unknown = set(row) - _CLAUDE_COLUMNS - _CLAUDE_EXTRAS
    if unknown:
        raise _refuse(row, f"these values cannot be stated: {sorted(unknown)}")
    entry_type = row.get("entry_type")
    if entry_type not in (_claude.HUMAN, _claude.ASSISTANT,
                          _claude.TOOL_RESULT, _claude.META):
        raise _refuse(row, f"unknown entry_type {entry_type!r}")
    if not row.get("timestamp_utc"):
        raise _refuse(row, "a message has a timestamp")
    stated = row.get("blocks_json")
    if stated is None:
        text = row.get("text") or ""
        blocks = [{"kind": "text", "text": text}] if text else []
    else:
        blocks = json.loads(stated) if isinstance(stated, str) else stated
    content: object = [_content_item(row, block) for block in blocks]
    if len(blocks) == 1 and blocks[0]["kind"] == "text" \
            and entry_type != _claude.ASSISTANT:
        content = blocks[0]["text"]
    is_assistant = entry_type == _claude.ASSISTANT
    message: dict = {"role": "assistant" if is_assistant else "user",
                     "content": content}
    record: dict = {
        "type": "assistant" if is_assistant else "user",
        "sessionId": row.get("session_id", session_id),
        "uuid": row.get("uuid"),
        "parentUuid": row.get("parent_uuid"),
        "timestamp": row["timestamp_utc"],
        "isSidechain": bool(row.get("is_sidechain")),
        "message": message,
    }
    for column, key in (
            ("cwd", "cwd"), ("git_branch", "gitBranch"),
            ("source_tool_use_id", "sourceToolUseID"),
            ("attribution_skill", "attributionSkill"),
            ("attribution_plugin", "attributionPlugin")):
        if row.get(column) is not None:
            record[key] = row[column]
    if is_assistant:
        for column, key in (("msg_id", "id"), ("model", "model"),
                            ("stop_reason", "stop_reason"), ("usage", "usage")):
            if row.get(column) is not None:
                message[key] = row[column]
        if row.get("req_id") is not None:
            record["requestId"] = row["req_id"]
        if row.get("cost_usd_raw") is not None:
            record["costUSD"] = row["cost_usd_raw"]
    results = [b for b in blocks if b.get("kind") == "tool_result"]
    if results:
        extra = _tool_use_result(results[0])
        if extra is not None:
            record["toolUseResult"] = extra
    if entry_type == _claude.META and not results:
        parsed = _claude.parse_message_row(record, 0)
        if parsed is not None and parsed.entry_type != _claude.META:
            body = "\n".join(b.get("text", "") for b in blocks)
            record["isCompactSummary" if _claude._is_compaction_body(body)
                   else "isMeta"] = True
    return record


def _check_claude(row: dict, record: dict) -> None:
    parsed = _claude.parse_message_row(record, 0)
    if parsed is None:
        raise _refuse(row, "the parser skips it (a message has a uuid)")
    for column in _CLAUDE_COLUMNS & set(row):
        want, got = row[column], getattr(parsed, column)
        if column == "blocks_json":
            want = json.loads(want) if isinstance(want, str) else want
            got = json.loads(got)
            if len(want) != len(got):
                raise _refuse(row, f"it has {len(want)} blocks, the parser "
                                   f"gives {len(got)}")
            for w, g in zip(want, got):
                for key, value in w.items():
                    if g.get(key) != value:
                        raise _refuse(row, f"block value {key}={value!r}, the "
                                           f"parser gives {g.get(key)!r}")
        elif column == "is_sidechain":
            if int(bool(want)) != got:
                raise _refuse(row, "is_sidechain differs")
        elif want != got:
            hint = (" (leave blocks_json out to have it follow the text)"
                    if column == "text" and "blocks_json" in row else "")
            raise _refuse(row, f"{column}={want!r}, the parser gives "
                               f"{got!r}{hint}")


def claude_records(session_id: str, rows: list[dict]) -> list:
    """The JSONL objects (and raw strings) that `rows` describe, checked."""
    out: list = []
    for row in rows:
        if "raw" in row:
            out.append(row["raw"])
        elif "record" in row:
            out.append(row["record"])
        elif "ai_title" in row:
            record = {"type": "ai-title", "aiTitle": row["ai_title"],
                      "sessionId": row.get("session_id", session_id)}
            if _claude.parse_ai_title(record, 0) is None:
                raise _refuse(row, "a title has a session and is not blank")
            out.append(record)
        else:
            record = _claude_record(row, session_id)
            _check_claude(row, record)
            out.append(record)
    return out


def write_claude_transcript(projects: Path, session_id: str, rows: list[dict],
                            *, file_name: str | None = None,
                            append: bool = False) -> Path:
    """Write one Claude transcript file and return its path.

    `projects` is the `projects` folder. `file_name` is relative to it when it
    names a folder; otherwise the folder comes from the first row's `cwd`, as
    Claude Code names it. The default name is `<session_id>.jsonl`.

    Beside the columns, a row may state `usage` and `cost_usd_raw` (the token
    counts and price that accounting reads). A row may instead be one of
    `{"ai_title": ...}`, `{"record": {...}}` (a whole JSONL object, written as
    it is) and `{"raw": "..."}` (text written without a line end, for a
    malformed or unfinished tail). `append` adds to an existing file.
    """
    data = _lines(claude_records(session_id, rows))
    name = file_name or f"{session_id}.jsonl"
    if "/" not in name:
        cwd = next((r["cwd"] for r in rows if r.get("cwd")), "/synthetic")
        name = re.sub(r"[^A-Za-z0-9]", "-", cwd) + "/" + name
    target = Path(projects) / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "ab" if append else "wb") as fh:
        fh.write(data)
    return target


# --- Codex -------------------------------------------------------------------

_CODEX_COLUMNS = frozenset((
    "timestamp_utc", "turn_id", "call_id", "kind", "event_type",
    "record_family", "model", "text", "content_digest", "content_len",
    "detail_json", "search_tool", "search_thinking",
))
_EVENT_PROSE = {"user": "user_message", "assistant": "agent_message",
                "reasoning": "agent_reasoning"}


def _codex_payloads(row: dict) -> list[dict]:
    """Every payload that could give `row`; the check picks the one that does."""
    kind = row.get("kind")
    family = row.get("record_family", "response_item")
    text = (row.get("text") or row.get("search_thinking")
            or row.get("search_tool") or "")
    call_id = row.get("call_id")
    if kind in ("user", "assistant", "reasoning", "meta") \
            and family == "event_msg":
        kinds = ("user", "assistant") if kind == "meta" else (kind,)
        return [{"type": _EVENT_PROSE[k], "message": text} for k in kinds]
    if kind in ("user", "assistant", "meta"):
        roles = ("developer", "user") if kind == "meta" else (kind,)
        out = []
        for role in roles:
            part = "output_text" if role == "assistant" else "input_text"
            payload = {"type": "message", "role": role,
                       "content": [{"type": part, "text": text}]}
            if call_id:
                payload["id"] = call_id
            out.append(payload)
        return out
    if kind == "reasoning":
        payload = {"type": "reasoning",
                   "summary": [{"type": "summary_text", "text": text}]}
        if call_id:
            payload["id"] = call_id
        return [payload]
    if kind == "tool_call":
        name, _, arguments = text.partition("\n")
        return [{"type": "function_call", "name": name,
                 "arguments": arguments, "call_id": call_id},
                {"type": "custom_tool_call", "name": name,
                 "input": arguments, "call_id": call_id}]
    if kind == "tool_output":
        return [{"type": "function_call_output", "call_id": call_id,
                 "output": text},
                {"type": "custom_tool_call_output", "call_id": call_id,
                 "output": text}]
    if kind == "event" and row.get("event_type") in (
            "task_started", "task_complete", "context_compacted"):
        payload = {"type": row["event_type"]}
        if row.get("turn_id"):
            payload["turn_id"] = row["turn_id"]
        if row["event_type"] == "task_complete":
            said = text.partition(" ")[2]
            if said:
                payload["last_agent_message"] = said
        return [payload]
    raise _refuse(row, "state this kind as a whole record "
                       "({'type': ..., 'payload': ...})")


def _codex_rows(objects: list) -> dict[int, object]:
    """Parse written objects and return the message row of each, by index."""
    data = _lines(objects)
    starts: dict[int, int] = {}
    at = 0
    for index, obj in enumerate(objects):
        starts[at] = index
        at += len(_lines([obj]))
    events = [emission.event for emission in
              _lib_jsonl._iter_codex_fused_records_with_offsets(
                  io.BytesIO(data), "seed.jsonl", source_root_key="0" * 32)]
    result = _codex.normalize_codex_events(
        events, initial=_codex.CodexStickyState())
    return {starts[row.line_offset]: row for row in result.rows}


def _instant(stamp):
    return stamp and dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _codex_mismatch(row: dict, parsed) -> str | None:
    if parsed is None:
        return "the parser gives no message for it"
    for column in _CODEX_COLUMNS & set(row):
        want, got = row[column], getattr(parsed, column)
        if column == "detail_json" and want is not None and got is not None:
            want = json.loads(want) if isinstance(want, str) else want
            got = json.loads(got)
            for key, value in want.items():
                if got.get(key) != value:
                    return f"detail {key}={value!r}, the parser gives " \
                           f"{got.get(key)!r}"
        elif column == "timestamp_utc":
            # The parser rewrites a timestamp into its canonical spelling.
            if _instant(want) != _instant(got):
                return f"timestamp_utc={want!r}, the parser gives {got!r}"
        elif want != got:
            return f"{column}={want!r}, the parser gives {got!r}"
    return None


def _session_meta(native_id: str, started: str) -> dict:
    return {"timestamp": started, "type": "session_meta", "payload": {
        "id": native_id, "timestamp": started, "cwd": "/synthetic/project",
        "originator": "codex_cli", "source": "cli", "thread_source": "user"}}


def codex_records(events: list[dict], *, native_id: str,
                  started: str) -> list:
    """The JSONL objects (and raw strings) that `events` describe, checked."""
    objects: list = []
    turn = model = None
    wanted: list[tuple[int, dict]] = []
    if not events or events[0].get("type") != "session_meta":
        objects.append(_session_meta(native_id, started))
    for row in events:
        if "raw" in row:
            objects.append(row["raw"])
            continue
        if "payload" in row:
            objects.append(row)
            payload = row["payload"]
            if row.get("type") == "session_meta":
                turn = model = None
            elif row.get("type") == "turn_context":
                turn = payload.get("turn_id") or turn
                model = payload.get("model")
            elif payload.get("turn_id"):
                turn = payload["turn_id"]
            continue
        unknown = set(row) - _CODEX_COLUMNS
        if unknown:
            raise _refuse(row,
                          f"these values cannot be stated: {sorted(unknown)}")
        if not row.get("timestamp_utc"):
            raise _refuse(row, "a record has a timestamp")
        want_turn = row.get("turn_id", turn)
        want_model = row.get("model", model)
        if (want_turn, want_model) != (turn, model):
            context = {"type": "turn_context", "timestamp": row["timestamp_utc"],
                       "payload": {}}
            if want_turn is not None:
                context["payload"]["turn_id"] = want_turn
            if want_model is not None:
                context["payload"]["model"] = want_model
            objects.append(context)
            turn, model = want_turn or turn, want_model
        reason = None
        for payload in _codex_payloads(row):
            candidate = {"timestamp": row["timestamp_utc"],
                         "type": row.get("record_family", "response_item"),
                         "payload": payload}
            if row["kind"] == "event":
                candidate["type"] = "event_msg"
            # Enough context to read this record alone; the whole file is read
            # once at the end.
            alone = [_session_meta(native_id, started),
                     {"timestamp": started, "type": "turn_context", "payload": {
                         k: v for k, v in (("turn_id", turn), ("model", model))
                         if v is not None}}, candidate]
            parsed = _codex_rows(alone).get(2)
            reason = _codex_mismatch(row, parsed)
            if reason is None:
                break
        if reason is not None:
            raise _refuse(row, reason)
        wanted.append((len(objects), row))
        objects.append(candidate)
    # A later record can give an earlier one its turn, so the whole file is
    # checked again once it is complete.
    final = _codex_rows(objects)
    for index, row in wanted:
        reason = _codex_mismatch(row, final.get(index))
        if reason is not None:
            raise _refuse(row, reason)
    return objects


def write_codex_rollout(codex_home: Path, events: list[dict], *,
                        native_id: str, started: str,
                        compressed: bool = False) -> Path:
    """Write one Codex rollout file and return its path.

    An event is either a row in the columns of `codex_conversation_messages`,
    a whole record (`{"timestamp", "type", "payload"}`), or `{"raw": "..."}`.
    `session_meta` and the `turn_context` records that a row's `turn_id` and
    `model` need are written for the caller. `started` is an ISO time in UTC;
    it gives the dated folder and the file name.
    """
    data = _lines(codex_records(events, native_id=native_id, started=started))
    day, _, clock = started.partition("T")
    stamp = f"{day}T{clock[:8].replace(':', '-')}"
    target = (Path(codex_home) / "sessions" / day.replace("-", "/")
              / f"rollout-{stamp}-{native_id}.jsonl")
    target.parent.mkdir(parents=True, exist_ok=True)
    if compressed:
        from _codex_zstd_fixtures import zstd_bytes
        target = target.with_name(target.name + ".zst")
        data = zstd_bytes(data)
    target.write_bytes(data)
    return target


def codex_thread(codex_home: Path, native: str, *, at: dt.datetime,
                 origin: str = "user", parent: str | None = None,
                 cwd: str = "/repo/codex", context_window: int | None = None,
                 turns=(), request_extra: dict | None = None) -> Path:
    """Write the rollout of one thread that began at `at`, for what accounting
    and the reports over it read.

    A turn is `(turn_id, context_window, prompts, requests)`. A prompt is a
    text, or `(record_family, text)`; a request is `(at, input_tokens)`.
    """
    def record(at, kind, payload):
        return {"timestamp": at.isoformat().replace("+00:00", "Z"),
                "type": kind, "payload": payload}

    model = "gpt-5.3-codex"
    meta = {"id": native, "cwd": cwd, "source": "cli", "model": model,
            "thread_source": origin}
    if parent is not None:
        meta["forked_from_id"] = parent
    if context_window is not None:
        meta["context_window"] = context_window
    records, total = [record(at, "session_meta", meta)], 0
    for turn_id, window, prompts, requests in turns:
        context = {"turn_id": turn_id, "model": model}
        if window is not None:
            context["model_context_window"] = window
        records.append(record(at, "turn_context", context))
        for prompt in prompts:
            family, text = (("response_item", prompt)
                            if isinstance(prompt, str) else prompt)
            payload = _codex_payloads(
                {"kind": "user", "record_family": family, "text": text})[0]
            records.append(record(at, family, payload))
        for when, tokens in requests:
            total += tokens + 500
            records.append(record(when, "event_msg", {
                "type": "token_count", **(request_extra or {}), "info": {
                    "last_token_usage": {
                        "input_tokens": tokens, "cached_input_tokens": 100,
                        "output_tokens": 500, "reasoning_output_tokens": 100,
                        "total_tokens": tokens + 500},
                    "total_token_usage": {"total_tokens": total}}}))
    return write_codex_rollout(codex_home, records, native_id=native,
                               started=records[0]["timestamp"])


def sign_in_claude(home: Path, account_id: str) -> None:
    """Let `account_id` be the login of this home folder from now on."""
    (Path(home) / ".claude.json").write_text(json.dumps({"oauthAccount": {
        "accountUuid": account_id,
        "emailAddress": f"{account_id}@example.com"}}))


def sign_in_codex(codex_home: Path, account_id: str) -> None:
    """Let `account_id` be the login of this Codex folder from now on."""
    def part(value):
        return base64.urlsafe_b64encode(
            json.dumps(value).encode()).decode().rstrip("=")

    token = ".".join((part({"alg": "none"}), part({
        "email": f"{account_id}@example.com",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "pro"}}), "sig"))
    (Path(codex_home) / "auth.json").write_text(json.dumps(
        {"tokens": {"id_token": token}}))


# --- ingest ------------------------------------------------------------------

def ingest_transcripts(ns, provider: str) -> None:
    """Read every transcript file of `provider` into the stores, as the product
    does: accounting first, then the index that readers use."""
    if provider not in ("claude", "codex"):
        raise ValueError(f"unknown provider {provider!r}")
    conn = ns["open_cache_db"]()
    try:
        stats = ns["sync_cache" if provider == "claude"
                   else "sync_codex_cache"](conn)
    finally:
        conn.close()
    # A compressed rollout that nothing has read before waits for the worker
    # that the product starts beside the sync; run it here, in this process.
    if "_codex-replay-drain" in getattr(stats, "drain_requested", ()):
        ns["main"](["_codex-replay-drain"])
    index_transcripts(provider)


def index_transcripts(provider: str) -> None:
    """Let the owner of the provider's index read everything that is there."""
    import _cctally_transcript_lifecycle as lifecycle

    for _ in range(20):
        result = lifecycle.owner_pass(provider)
        if not result.more:
            break
    done = result.sync is None or not (
        result.sync.lock_contended or result.sync.deferred_reason)
    if result.busy or result.state or not done or (
            result.fill is not None and result.fill.outcome != "published"):
        raise RuntimeError(f"the {provider} index was not finished: {result}")


if __name__ == "__main__":
    # For a harness: index the transcripts of this HOME, and touch nothing else.
    from _script_loader import load_script_module

    load_script_module()
    for provider in ("claude", "codex"):
        index_transcripts(provider)
