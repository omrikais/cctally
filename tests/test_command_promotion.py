"""#188 Bug 4 — slash-command-with-args promotion (kernel helper).

A slash-command invocation that carries a real user prompt in <command-args>
IS a user turn. The kernel helper ``_extract_command_invocation`` decides
promotion (block-aware: all-text + non-empty args); ingest (``_normalize``) and
read-time assembly both consume it. Empty-args control commands (/clear, /exit,
/compact, /model) and stdout-only markers STAY hidden as system markers.

The ingest and read-time classification tests live alongside the existing
command-marker cases in test_conversation_ingest.py / test_conversation_query.py.
"""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "bin"))
import _lib_conversation as lc  # noqa: E402


def _text_blocks(s):
    # The normalized blocks shape the kernel works on: {"kind": "text", "text"}.
    return [{"kind": "text", "text": s}]


# ── Task A1: _extract_command_invocation (block-aware) ──────────────────────


def test_promotes_command_with_args():
    raw = ("<command-message>frontend-design:frontend-design</command-message>\n"
           "<command-name>/frontend-design:frontend-design</command-name>\n"
           "<command-args>Audit the reader UI and file issues.</command-args>")
    out = lc._extract_command_invocation(_text_blocks(raw), raw)
    assert out == {"name": "/frontend-design:frontend-design",
                   "args": "Audit the reader UI and file issues."}


def test_empty_args_not_promoted():
    raw = ("<command-name>/clear</command-name>\n"
           "<command-message>clear</command-message>\n<command-args></command-args>")
    assert lc._extract_command_invocation(_text_blocks(raw), raw) is None


def test_whitespace_only_args_not_promoted():
    raw = "<command-name>/compact</command-name><command-args>   \n  </command-args>"
    assert lc._extract_command_invocation(_text_blocks(raw), raw) is None


def test_no_args_tag_not_promoted():
    # /exit, /model and friends emit only a <command-name> (no <command-args>).
    raw = "<command-name>/exit</command-name><command-message>exit</command-message>"
    assert lc._extract_command_invocation(_text_blocks(raw), raw) is None


def test_stdout_only_not_promoted():
    raw = "<local-command-stdout>Set model to Fable 5</local-command-stdout>"
    assert lc._extract_command_invocation(_text_blocks(raw), raw) is None


def test_marker_plus_image_not_promoted():
    # all-text guard: a marker text block PLUS an attachment is never promoted.
    raw = "<command-name>/x</command-name><command-args>hi</command-args>"
    blocks = [{"kind": "text", "text": raw}, {"kind": "image", "source": {}}]
    assert lc._extract_command_invocation(blocks, raw) is None


def test_non_marker_prose_not_promoted():
    raw = "see <command-args>not a marker</command-args> mid sentence"
    assert lc._extract_command_invocation(_text_blocks(raw), raw) is None


def test_terse_args_promoted():
    raw = "<command-name>/effort</command-name><command-args>max</command-args>"
    out = lc._extract_command_invocation(_text_blocks(raw), raw)
    assert out == {"name": "/effort", "args": "max"}


def test_args_without_name_promoted_with_empty_name():
    raw = "<command-args>just the args</command-args>"
    out = lc._extract_command_invocation(_text_blocks(raw), raw)
    assert out == {"name": "", "args": "just the args"}


def test_empty_blocks_not_promoted():
    assert lc._extract_command_invocation([], "anything") is None


def test_reexported_from_query_kernel():
    import _lib_conversation_query as cq
    assert cq._extract_command_invocation is lc._extract_command_invocation
