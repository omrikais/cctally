"""The dashboard's look at missing transcripts (#945): it writes their states,
deletes nothing, and is a no-op under skip_sync."""
from __future__ import annotations
import json, os, pathlib, shutil
import pytest
from conftest import load_script, redirect_paths


@pytest.fixture
def env(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    (tmp_path / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
    return ns


def _orphan(ns):
    p = pathlib.Path(os.environ["HOME"]) / ".claude" / "projects" / "-gone" / "s.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"type": "assistant", "timestamp": "2026-07-01T00:00:00Z",
        "requestId": "r", "sessionId": "S", "uuid": "u", "parentUuid": None,
        "message": {"id": "m", "model": "claude-opus-4-7",
            "usage": {"input_tokens": 0, "output_tokens": 1,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}) + "\n")
    conn = ns["open_cache_db"](); ns["sync_cache"](conn); conn.close()
    shutil.rmtree(p.parent)


def _counted(ns):
    conn = ns["open_cache_db"]()
    try:
        return [conn.execute(sql).fetchone()[0] for sql in (
            "SELECT count(*) FROM session_files WHERE size_bytes>0",
            "SELECT count(*) FROM session_entries",
            "SELECT count(*) FROM transcript_source_state")]
    finally:
        conn.close()


def test_self_heal_keeps_the_costs_of_missing_files(env):
    """A removed worktree took its costs out of every report a minute later."""
    ns = env
    _orphan(ns)
    conn = ns["open_cache_db"]()
    ns["sync_cache"](conn)
    # Its second look is due.
    conn.execute("UPDATE transcript_source_state SET due_at = 0")
    conn.commit()
    conn.close()
    res = ns["_dashboard_self_heal_orphans"](skip_sync=False)
    assert res is not None and len(res.states) == 1
    assert _counted(ns) == [1, 1, 1]


def test_self_heal_noop_under_skip_sync(env):
    ns = env
    _orphan(ns)
    assert ns["_dashboard_self_heal_orphans"](skip_sync=True) is None
    assert _counted(ns) == [1, 1, 0]
