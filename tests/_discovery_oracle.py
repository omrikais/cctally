"""The history-aware reference for #789/#863 Task B (spec section 7).

An independently maintained model of what the stores should hold after a
sequence of source mutations, not a cold rebuild of the final files: it
retains rows of removed and replaced sources and of earlier incarnations,
keeps first account stamps and follows the deduplication rule. A store may
miss what `main` misses (section 12) but must never hold more than this.

Claude accounting (spec 5.6):
- a keyed record ``(msg_id, req_id)`` is stored once; a later observation
  with a higher token total replaces the values, never the account stamp;
- an unkeyed record is stored per ``(path, offset)``;
- an append reads from the committed offset;
- a new incarnation (the committed prefix changed) re-reads from zero, but a
  record at an offset an old row of that path occupies with another key or
  none is not admitted, and an unkeyed record below the old committed offset
  is skipped;
- a removed source keeps its rows.

Codex accounting: each token event is stored once per ``(path, offset)``,
stamped with the login active when its bytes were first read (a plain
rollout's first read and every delta append decide; nothing re-decides).

Synthetic inputs only: callers pass made-up identifiers.
"""
from __future__ import annotations

import json

_MISSING = object()


def claude_line(msg_id, req_id, out=10, *, session="s-1", uuid=None) -> str:
    """One assistant record, the shape the Claude accounting walk reads."""
    record = {
        "type": "assistant", "timestamp": "2026-07-20T10:00:00Z",
        "sessionId": session, "uuid": uuid or f"u-{msg_id}",
        "message": {"id": msg_id, "model": "claude-opus-4-7", "usage": {
            "input_tokens": 1, "output_tokens": out,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}
    if req_id is not None:
        record["requestId"] = req_id
    return json.dumps(record) + "\n"


def codex_lines(session: str, events, *, start_total=0,
                with_header=True) -> str:
    """A plain rollout's lines: an optional header and one token event per
    ``input_tokens`` value in ``events`` (cumulative totals keep rising)."""
    out = []
    if with_header:
        out.append({"timestamp": "2026-07-20T10:00:00.000Z",
                    "type": "session_meta", "payload": {"id": session}})
        out.append({"timestamp": "2026-07-20T10:00:01.000Z",
                    "type": "turn_context", "payload": {"model": "gpt-5"}})
    total = start_total
    for index, input_tokens in enumerate(events):
        total += 100
        out.append({
            "timestamp": f"2026-07-20T10:{(total // 100) + 1:02d}:00.000Z",
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {
                "last_token_usage": {
                    "input_tokens": input_tokens, "cached_input_tokens": 0,
                    "output_tokens": 100 - input_tokens,
                    "reasoning_output_tokens": 0, "total_tokens": 100},
                "total_token_usage": {"total_tokens": total}}}})
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in out)


def _lines(data: bytes):
    """``(offset, parsed)`` for every complete line of ``data``."""
    offset = 0
    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            break
        text = raw.strip()
        if text:
            try:
                yield offset, json.loads(text)
            except ValueError:
                pass
        offset += len(raw)


def _complete(data: bytes) -> bytes:
    cut = data.rfind(b"\n")
    return data[:cut + 1] if cut >= 0 else b""


class ClaudeOracle:
    def __init__(self):
        self.keyed: dict = {}       # (msg, req) -> [out, account]
        self.unkeyed: dict = {}     # (path, offset) -> (msg, out, account)
        self.occupied: dict = {}    # path -> {offset: key | None}
        self.content: dict = {}     # path -> committed bytes

    def observe(self, path: str, data: bytes, account=None) -> None:
        old = self.content.get(path)
        start, old_offset, new_incarnation = 0, 0, False
        if old is not None:
            if data.startswith(old):
                start = len(old)
            elif len(data) < len(old):
                raise NotImplementedError("a shrink is today's truncation path")
            else:
                new_incarnation, old_offset = True, len(old)
        occupied = self.occupied.setdefault(path, {})
        for offset, record in _lines(data):
            if offset < start or record.get("type") != "assistant":
                continue
            message = record.get("message") or {}
            msg_id, req_id = message.get("id"), record.get("requestId")
            key = (msg_id, req_id) if msg_id and req_id else None
            out = int((message.get("usage") or {}).get("output_tokens", 0))
            if new_incarnation and offset < old_offset:
                if key is None:
                    continue
                held = occupied.get(offset, _MISSING)
                if held is not _MISSING and held != key:
                    continue
            if key is not None:
                stored = self.keyed.get(key)
                if stored is None:
                    self.keyed[key] = [out, account]
                    occupied.setdefault(offset, key)
                elif out > stored[0]:
                    stored[0] = out
            elif (path, offset) not in self.unkeyed:
                self.unkeyed[(path, offset)] = (msg_id, out, account)
                occupied.setdefault(offset, None)
        self.content[path] = _complete(data)

    def rows(self) -> list:
        """``(msg_id, req_id, output_tokens)``, the store's comparable view."""
        rows = [(k[0], k[1], v[0]) for k, v in self.keyed.items()]
        rows += [(v[0], None, v[1]) for v in self.unkeyed.values()]
        return sorted(rows, key=repr)


class CodexOracle:
    def __init__(self):
        self.events: dict = {}      # (path, offset) -> (input, account)
        self.content: dict = {}

    def observe(self, path: str, data: bytes, account) -> None:
        old = self.content.get(path, b"")
        if not data.startswith(old):
            raise NotImplementedError("a replacement is the incarnation path")
        for offset, record in _lines(data):
            if offset < len(old):
                continue
            payload = record.get("payload") or {}
            if payload.get("type") != "token_count":
                continue
            usage = payload["info"]["last_token_usage"]
            self.events.setdefault(
                (path, offset), (int(usage["input_tokens"]), account))
        self.content[path] = _complete(data)

    def rows(self) -> list:
        """``(path, offset, input_tokens, account_key)``."""
        return sorted((p, o, v[0], v[1]) for (p, o), v in self.events.items())
