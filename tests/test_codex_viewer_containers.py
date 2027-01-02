"""#968 spec 5.10: the viewer's full-content read through containers, also of a
rollout that Codex moved after the index read it."""
from __future__ import annotations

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
from _transcript_store import CodexStore  # noqa: E402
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
    store = CodexStore()
    store.sync()
    import _lib_codex_conversation_query as query
    key = store.execute(
        "SELECT conversation_key FROM codex_conversation_rollups").fetchone()[0]
    call_row = next(r for r in store.codex_indexed(key).rows
                    if r.kind == "tool_call")
    block = query._block_key_for_row(call_row)
    baseline = {which: query.read_codex_payload(store, key, block, which)
                for which in ("call", "output")}
    store.close()
    assert all(v["status"] == "ok" for v in baseline.values()), baseline
    return query, path, key, block, baseline, tmp_path


def _read(query, key, block, which):
    """As a request does that comes before the owner looks again."""
    store = CodexStore()
    try:
        return query.read_codex_payload(store, key, block, which)
    finally:
        store.close()


def test_a_container_escaping_its_root_is_never_read(viewer, monkeypatch):
    query, path, key, block, _baseline, tmp_path = viewer
    twin = compress_in_place(path)
    outside = tmp_path / "outside"
    outside.mkdir()
    escaped = outside / twin.name
    os.replace(twin, escaped)
    os.symlink(escaped, twin)

    def no_read(*_args, **_kwargs):
        raise AssertionError("a read was attempted outside the root")

    monkeypatch.setattr(rc, "open_decoded", no_read)
    assert _read(query, key, block, "output")["status"] == "gone"


# ── #970: archived containers (spec 5.8, P1) ─────────────────────────────────

def _archive(tmp_path, container):
    archive = tmp_path / "codex" / "archived_sessions"
    archive.mkdir(exist_ok=True)
    target = archive / container.name
    os.replace(container, target)
    return target


@pytest.mark.parametrize("case", ["compressed", "archived", "missing"])
def test_a_rollout_is_read_where_codex_put_it(viewer, case):
    """An open conversation whose texts turn into "gone" for the moments
    between Codex's compression or archive move and the owner's next look; and
    a deleted one that does not say so."""
    query, path, key, block, baseline, tmp_path = viewer
    target = compress_in_place(path)
    if case != "compressed":
        target = _archive(tmp_path, target)
    if case == "missing":
        target.unlink()
        assert _read(query, key, block, "output")["status"] == "gone"
    else:
        assert _read(query, key, block, "output") == baseline["output"]
