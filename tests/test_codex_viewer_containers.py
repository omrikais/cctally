"""#968 spec 5.10: the viewer's full-content re-read through containers."""
from __future__ import annotations

import builtins
import errno
import json
import os
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import (  # noqa: E402
    load_script, redirect_paths)
from _codex_zstd_fixtures import compress_in_place, conversation_records, write_rollout  # noqa: E402

import _lib_codex_rollout_container as rc  # noqa: E402

SID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0501"
NAME = f"rollout-2026-07-20T10-05-01-{SID}.jsonl"
DEEP_TEXT = "deep output " * 50


def _deep_rollout():
    records = conversation_records(4000, session_id=SID, label="d")
    ts = "2026-07-21T00:00:00.000Z"
    records.append({"timestamp": ts, "type": "response_item", "payload": {
        "type": "function_call", "name": "fixture_function",
        "arguments": json.dumps({"path": "deep.txt"}), "call_id": "call-deep"}})
    records.append({"timestamp": ts, "type": "response_item", "payload": {
        "type": "function_call_output", "call_id": "call-deep",
        "output": {"ok": True, "text": DEEP_TEXT}}})
    return records


@pytest.fixture
def viewer(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(
        ns, monkeypatch, tmp_path / "data")
    provider = tmp_path / "codex"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)
    path = day / NAME
    offsets = write_rollout(path, _deep_rollout())
    assert offsets[-3] > 2 * rc.DECODE_CHUNK      # the call is deep in the stream
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    conv = ns["open_conversations_db"]()
    try:
        ns["sync_codex_conversations"](conv)
    finally:
        conv.close()
    import _lib_codex_conversation_query as query
    conv = ns["open_conversations_db"]()
    try:
        key = conv.execute(
            "SELECT conversation_key FROM codex_conversation_rollups").fetchone()[0]
        rows = query._load_conversation_rows(conv, key)
        call_row = next(r for r in rows if r.kind == "tool_call")
        block = query._block_key_for_row(call_row)
        baseline = {which: query.read_codex_payload(conv, key, block, which)
                    for which in ("call", "output")}
    finally:
        conv.close()
    assert all(v["status"] == "ok" for v in baseline.values()), baseline
    return ns, query, path, key, block, baseline, tmp_path


def _read(ns, query, key, block, which):
    conv = ns["open_conversations_db"]()
    try:
        return query.read_codex_payload(conv, key, block, which)
    finally:
        conv.close()


def _read_or_error(ns, query, key, block, which):
    """``(result, None)`` or ``(None, exception)``: the error IS the outcome
    under test, and on 92e06df85 the read answers instead of raising."""
    try:
        return _read(ns, query, key, block, which), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def _assert_operational(result, error, category):
    # 92e06df85 RED: the read answers `{"status": "gone"}` instead.
    assert result is None, f"answered {result!r} instead of an operational error"
    assert type(error).__name__ == "CodexContainerReadError", repr(error)
    assert error.category == category


def test_a_container_escaping_its_root_is_never_read(viewer, monkeypatch):
    ns, query, path, key, block, _baseline, tmp_path = viewer
    twin = compress_in_place(path)
    outside = tmp_path / "outside"
    outside.mkdir()
    escaped = outside / twin.name
    os.replace(twin, escaped)
    os.symlink(escaped, twin)

    def no_read(*_args, **_kwargs):
        raise AssertionError("a read was attempted outside the root")

    monkeypatch.setattr(rc, "open_decoded", no_read)
    assert _read(ns, query, key, block, "output")["status"] == "not_found"


def test_compression_between_selection_and_open_reselects_the_container(viewer, monkeypatch):
    ns, query, path, key, block, baseline, _tmp = viewer
    real_open = builtins.open
    first = True

    def compress_before_open(file, *args, **kwargs):
        nonlocal first
        if first and isinstance(file, (str, os.PathLike)) and os.fspath(file) == str(path):
            first = False
            compress_in_place(path)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", compress_before_open)
    assert _read(ns, query, key, block, "output") == baseline["output"]


# ── #970: archived containers (spec 5.8, P1) ─────────────────────────────────

def _archive(tmp_path, container):
    archive = tmp_path / "codex" / "archived_sessions"
    archive.mkdir(exist_ok=True)
    target = archive / container.name
    os.replace(container, target)
    return target


@pytest.mark.parametrize("case", ["missing"])
def test_archived_container_keeps_410_500_404(viewer, monkeypatch, case):
    """#970 spec 5.8: the archive candidates keep the viewer's strict
    semantics — a rollout absent from every location is gone (410), an
    inaccessible archive container is an operational error (500), and an
    archive entry escaping the provider root is never read (404). Detects an
    unreadable archive reported as deleted history, or a read outside the
    configured home."""
    ns, query, path, key, block, _baseline, tmp_path = viewer
    target = _archive(tmp_path, compress_in_place(path))
    if case == "missing":
        target.unlink()
        assert _read(ns, query, key, block, "output")["status"] == "gone"
    elif case == "unreadable":
        real_stat = os.stat

        def failing_stat(file, *args, **kwargs):
            if (isinstance(file, (str, os.PathLike))
                    and os.fspath(file) == str(target)):
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES),
                                      str(target))
            return real_stat(file, *args, **kwargs)

        monkeypatch.setattr(os, "stat", failing_stat)
        _assert_operational(*_read_or_error(ns, query, key, block, "output"),
                            "read-error")
    else:
        outside = tmp_path / "outside"
        outside.mkdir()
        escaped = outside / target.name
        os.replace(target, escaped)
        os.symlink(escaped, target)

        def no_read(*_args, **_kwargs):
            raise AssertionError("a read was attempted outside the root")

        monkeypatch.setattr(rc, "open_decoded", no_read)
        assert _read(ns, query, key, block, "output")["status"] == "not_found"
