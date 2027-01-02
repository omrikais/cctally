"""`background_result` full-payload mode (spec 2026-07-31 §3).

A public ``which="result"`` lookup finds the PLACEHOLDER tool_result first and
``full_payload`` then reads ``message.content``, which an attachment record
does not have — so a recovered background result had no working "load full
response" route at all. ``background_result`` is an INTERNAL mode: the response
keeps the public ``which: "result"`` discriminant, so the client contract and
the endpoint's input surface are unchanged.
"""
import json
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _lib_conversation_query as cq   # noqa: E402
from _transcript_store import (  # noqa: F401 -- fixtures
    _loaded, new_store, store_conn as _conn, store_msg as _msg, stores)
import _lib_conversation as lc    # noqa: E402
import _lib_conversation_dispatch as disp   # noqa: E402

import pytest                     # noqa: E402


def _placeholder(task_id):
    return (
        f'MCP tool "codex/codex" is still running after 120s. It was moved to '
        f'the background as task {task_id} and keeps running; you\'ll receive a '
        f'notification with the result when it completes. To stop it, use '
        f'TaskStop with task_id "{task_id}".'
    )


def _notification_body(task_id, result, status="completed"):
    return ("<task-notification>\n"
            f"<task-id>{task_id}</task-id>\n"
            f"<status>{status}</status>\n"
            f"<summary>MCP task {task_id[:-1]} done.</summary>\n"
            f"<result>{result}</result>\n"
            "</task-notification>")


def _attachment_line(task_id, result, uuid="u_notif", status="completed"):
    return json.dumps({
        "type": "attachment", "uuid": uuid, "sessionId": "s1",
        "timestamp": "2026-07-30T20:51:16.312Z",
        "attachment": {"type": "queued_command",
                       "commandMode": "task-notification",
                       "prompt": _notification_body(task_id, result, status)},
    }, ensure_ascii=False)


def _placeholder_line(task_id, tool_use_id):
    """The placeholder's own JSONL line. It is a REAL, re-readable tool_result —
    which is exactly why a route that resolves `which="result"` naively serves
    "still running after 120s" as the full response instead of failing."""
    return json.dumps({
        "type": "user", "uuid": "u1", "sessionId": "s1",
        "timestamp": "2026-07-30T20:42:00Z",
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tool_use_id,
             "content": _placeholder(task_id)}]}}, ensure_ascii=False)


def _call(c, uuid, tool_use_id, source_path, *, minute):
    _msg(c, session_id="s1", uuid=uuid, source_path=source_path,
         timestamp_utc=f"2026-07-30T20:{minute}:00Z", entry_type="assistant",
         msg_id=f"m-{uuid}", req_id=f"r-{uuid}",
         blocks_json=json.dumps([{"kind": "tool_use", "name": "mcp__codex__codex",
                                  "input_summary": "{}", "id": tool_use_id}]))


def _result(c, uuid, tool_use_id, text, source_path, *, minute):
    c.record(session_id="s1", uuid=uuid, source_path=source_path,
             timestamp_utc=f"2026-07-30T20:{minute}:00Z", content=[
                 {"type": "tool_result", "tool_use_id": tool_use_id,
                  "content": text}])


def _seed(*, duplicate_rows=False, drop_notification=False,
          result="R", task_id="kravg1b9s", tool_use_id="toolu_A"):
    """A backgrounded call + its placeholder + (optionally) its notification."""
    c = _conn()
    _call(c, "a1", tool_use_id, "a.jsonl", minute=40)
    _result(c, "u1", tool_use_id, _placeholder(task_id), "a.jsonl", minute=42)
    if not drop_notification:
        c.raw("session.jsonl", json.loads(_attachment_line(task_id, result)))
        if duplicate_rows:
            # A replay writes the SAME logical message again, physically distinct
            # and carrying DIFFERENT text. Assembly keeps the earliest after uuid
            # dedup, so this must never win.
            c.raw("session.jsonl",
                  {**json.loads(_attachment_line(task_id, "REPLAY-LOSER")),
                   "timestamp": "2026-07-30T20:59:00Z"})
    return c, tool_use_id


def test_background_result_returns_full_text():
    big = "Z" * (lc._TOOL_RESULT_CAP + 5000)
    body = '{"threadId":"t1","content":"' + big + '"}'
    c, tuid = _seed(result=body)
    status, resp = cq.find_payload(c, "s1", tuid, "result")
    assert status == "ok"
    assert resp["which"] == "result", "public discriminant must stay 'result'"
    assert resp["tool_use_id"] == tuid
    assert len(resp["text"]) == resp["full_length"]
    assert resp["text"].startswith('{"threadId"')
    assert resp["text"] == body            # FULL, beyond _TOOL_RESULT_CAP
    assert resp["truncated"] is False
    assert resp["is_error"] is False
    # The assembled copy really is capped — otherwise this test is vacuous.
    call = _assembled_call(c, tuid)
    assert call["result"]["truncated"] is True
    assert len(call["result"]["text"]) == lc._TOOL_RESULT_CAP


def _assembled_call(conn, tool_use_id):
    for it in cq.get_conversation(conn, "s1")["items"]:
        for b in it["blocks"]:
            if b.get("kind") == "tool_call" and b.get("tool_use_id") == tool_use_id:
                return b
    raise AssertionError("tool_call not assembled")


def test_background_result_selects_the_same_winner_assembly_showed():
    c, tuid = _seed(duplicate_rows=True, result="WINNER")
    _status, resp = cq.find_payload(c, "s1", tuid, "result")
    assert resp["text"] == "WINNER"
    # And it is the SAME logical row assembly rendered.
    assert _assembled_call(c, tuid)["result"]["text"] == resp["text"]


def test_missing_notification_row_is_gone_not_unknown():
    c, tuid = _seed(drop_notification=True)
    # The KNOWN background placeholder resolves to the gone mode, distinct from
    # the unknown-id 404 an ordinary miss produces.
    assert cq.find_payload(c, "s1", tuid, "result") == ("gone", None)


def test_ordinary_result_still_resolves_through_the_public_mode():
    c = _conn()
    _result(c, "u1", "toolu_P", "plain output", "r.jsonl", minute=42)
    status, resp = cq.find_payload(c, "s1", "toolu_P", "result")
    assert (status, resp["text"]) == ("ok", "plain output")


def test_unknown_id_stays_unknown():
    c, _tuid = _seed()
    assert cq.find_payload(c, "s1", "toolu_nope", "result") == (
        "not_found", None)


def test_repeated_task_id_has_no_full_payload():
    """The fail-closed selection is shared, so a card that shows the placeholder
    can never load somebody else's full response."""
    c, tuid = _seed(result="R")
    # A SECOND call claiming the same task id.
    _call(c, "a2", "toolu_B", "b.jsonl", minute=43)
    _result(c, "u2", "toolu_B", _placeholder("kravg1b9s"), "b.jsonl", minute=44)
    for t in (tuid, "toolu_B"):
        assert cq.find_payload(c, "s1", t, "result") == ("gone", None)


def test_conflicting_task_claims_have_no_full_payload():
    c, tuid = _seed(result="ONE", task_id="t1")
    _result(c, "u2", tuid, _placeholder("t2"), "b.jsonl", minute=43)
    c.raw("n2.jsonl", json.loads(_attachment_line("t2", "TWO", uuid="n2")))
    assert cq.find_payload(c, "s1", tuid, "result") == ("gone", None)


def test_timestamp_less_notification_has_no_full_payload():
    c, tuid = _seed(drop_notification=True, task_id="t1")
    record = json.loads(_attachment_line("t1", "NO PROVENANCE"))
    del record["timestamp"]
    c.raw("session.jsonl", record)
    assert cq.find_payload(c, "s1", tuid, "result") == ("gone", None)


def test_full_payload_rejects_a_line_that_is_not_an_attachment():
    """A rotated/overwritten byte offset now holding an unrelated line -> None,
    which the handler maps to 410 rather than serving foreign content."""
    line = json.dumps({"type": "user", "uuid": "x",
                       "message": {"role": "user", "content": "hi"}})
    assert cq.full_payload(line, "toolu_A", "background_result",
                                expected_task_id="kravg1b9s") is None


def test_full_payload_rejects_a_line_carrying_a_different_task_id():
    """The dangerous rotation is not "no longer a notification" — it is "now a
    DIFFERENT notification". That line parses as a perfectly well-formed
    task-notification with a perfectly well-formed <result>, so shape alone
    cannot tell it apart. Only the task id can, and the `result`/`input` branches
    both validate identity already."""
    line = _attachment_line("OTHERTASK", "SOMEONE-ELSES-RESULT")
    assert cq.full_payload(line, "toolu_A", "background_result",
                                expected_task_id="kravg1b9s") is None
    # Non-vacuity: the SAME line served under its OWN task id is a hit.
    ok = cq.full_payload(line, "toolu_A", "background_result",
                              expected_task_id="OTHERTASK")
    assert ok["text"] == "SOMEONE-ELSES-RESULT"


def test_a_rotated_offset_onto_a_foreign_notification_is_not_served():
    """End to end through the resolver the routes use: the file was written anew
    since it was indexed, and another task's notification is where this task's
    was, so nothing is served."""
    c, tuid = _seed(result="MINE")
    assert cq.find_payload(c, "s1", tuid, "result")[0] == "ok"
    c.path("session.jsonl").write_text(
        _attachment_line("OTHERTASK", "SOMEONE-ELSES-RESULT") + "\n")
    status, payload = cq.find_payload(c, "s1", tuid, "result")
    assert payload is None and status != "ok", (
        "a foreign task's result must never be served under this call's id")


def test_omitting_the_expected_task_id_raises_instead_of_a_silent_410():
    """A caller that forgets `expected_task_id` under `background_result` is a
    WIRING bug, not a rotation. Defaulting it to None made that bug degrade into
    the SAME silent 410 every genuine rotation produces — indistinguishable in a
    log, and it would take every recovered background result with it. It raises
    now; the genuine-rotation paths above still fail closed."""
    line = _attachment_line("kravg1b9s", "R")
    with pytest.raises(TypeError):
        cq.full_payload(line, "toolu_A", "background_result")
    with pytest.raises(TypeError):
        cq.full_payload(line, "toolu_A", "background_result",
                             expected_task_id="")
    # Non-vacuity: the correctly-wired call still succeeds, and the OTHER modes
    # keep their `expected_task_id`-free signature.
    assert cq.full_payload(line, "toolu_A", "background_result",
                                expected_task_id="kravg1b9s")["text"] == "R"
    assert cq.full_payload(line, "toolu_A", "result") is None


def test_full_payload_background_honors_the_ceiling(monkeypatch):
    monkeypatch.setattr(cq, "_FULL_PAYLOAD_CEILING", 32)
    line = _attachment_line("t1", "Q" * 100)
    resp = cq.full_payload(line, "toolu_A", "background_result",
                                expected_task_id="t1")
    assert resp["full_length"] == 100
    assert len(resp["text"]) == 32
    assert resp["truncated"] is True


# ---- the qualified `v1.claude.` route (§3.4) --------------------------------
# Both payload routes address the SAME logical object, so they must agree about
# it. The qualified route resolved `which="result"` straight through
# the first line that holds the id, which finds the PLACEHOLDER row — returning 200 with
# "still running after 120s" as the full response.

def _claude_ref(session_id="s1"):
    return disp._mint_claude_conversation_key(session_id)


def test_qualified_route_serves_the_recovered_background_result():
    big = "Z" * (lc._TOOL_RESULT_CAP + 5000)
    body = '{"threadId":"t1","content":"' + big + '"}'
    c, tuid = _seed(result=body)
    got = disp.neutral_payload(c, _claude_ref(), which="result",
                               tool_use_id=tuid)
    assert got["status"] == "ok"
    assert got["which"] == "result"
    assert got["text"] == body, (
        "the qualified route must serve the recovered result, not the "
        "'still running after 120s' placeholder")
    # Byte-identical to what the unqualified route serves for the same object.
    assert got["text"] == cq.find_payload(c, "s1", tuid, "result")[1]["text"]


def test_qualified_route_reports_gone_for_a_background_placeholder():
    c, tuid = _seed(drop_notification=True)
    got = disp.neutral_payload(c, _claude_ref(), which="result",
                               tool_use_id=tuid)
    assert got["status"] == "gone", (
        "a KNOWN background placeholder with no resolvable notification is "
        "gone (410), never the placeholder text served as the full payload")


def test_qualified_route_still_serves_an_ordinary_result():
    c = _conn()
    _result(c, "u1", "toolu_P", "plain output", "plain.jsonl", minute=42)
    got = disp.neutral_payload(c, _claude_ref(), which="result",
                               tool_use_id="toolu_P")
    assert got["status"] == "ok" and got["text"] == "plain output"


def test_qualified_route_unknown_id_is_not_found():
    c = _seed()[0]
    got = disp.neutral_payload(c, _claude_ref(), which="result",
                               tool_use_id="toolu_nope")
    assert got["status"] == "not_found"
