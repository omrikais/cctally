"""#279 S3 F4 — pin two ACCEPTED-but-undocumented ingest behaviors so a future
change can't silently alter them (no behavior change here; these PIN current
behavior with specific counter assertions).

1. A same-byte-length in-place rewrite whose record lands at an offset a
   stored row already occupies replaces that row at once. Since #789 D7 the
   rewrite is no longer invisible (the incarnation rule re-reads it from zero),
   and since #1172 a complete, consistent re-read rewrites the displaced row in
   place with the new record, so the stale record stops counting before any
   `cache-sync --rebuild`, which agrees.
2. Targeted (only_paths) ingest silently drops a requested path that has
   vanished (session rotated/deleted mid-live-tail) — flagging it a failure
   would wedge the watch loop's targeted_clean advance forever.
"""
from __future__ import annotations

import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

from conftest import load_script, redirect_paths  # noqa: E402


def test_full_claude_discovery_is_sorted_within_each_configured_root(
        tmp_path, monkeypatch):
    """A fresh cache must not inherit APFS/ext4 directory enumeration order.

    Rowids feed stable aggregate traversal and the snapshot measure's synthetic
    dirty-row selection.  The same JSONL set therefore needs one ingest order
    on every filesystem while preserving the configured root order.

    #862 Task B: discovery is one ``os.scandir`` walk, no longer the glob. It
    must name exactly the files ``glob("**/*.jsonl")`` + ``is_file()`` named,
    or a full walk would skip a transcript (lost cost) or prune a tracked
    one's rows as an orphan: hidden names and directories, a bare ``.jsonl``,
    a symlinked file (kept), a symlinked directory (not descended), a
    directory named ``*.jsonl`` and a case variant (both dropped).
    """
    ns = load_script()
    import _cctally_cache as cache

    roots = []
    for name in ("claude-b", "claude-a"):     # configured order, not lexical
        claude = tmp_path / name
        projects = claude / "projects" / "project"
        projects.mkdir(parents=True)
        # Created in reverse lexical order so an unsorted walk is visible.
        (projects / "z-last.jsonl").write_text("{}\n")
        (projects / "a-first.jsonl").write_text("{}\n")
        hidden = claude / "projects" / ".hidden" / "deep"
        hidden.mkdir(parents=True)
        (hidden / ".dot.jsonl").write_text("{}\n")
        (claude / "projects" / ".jsonl").write_text("{}\n")
        (claude / "projects" / "top.jsonl").write_text("{}\n")
        (claude / "projects" / "UPPER.JSONL").write_text("{}\n")
        (claude / "projects" / "notes.jsonl.bak").write_text("{}\n")
        (claude / "projects" / "dir.jsonl").mkdir()
        (claude / "projects" / "dir.jsonl" / "inner.jsonl").write_text("{}\n")
        outside = tmp_path / f"{name}-outside"
        outside.mkdir()
        (outside / "linked-into.jsonl").write_text("{}\n")
        (claude / "projects" / "linkdir").symlink_to(outside,
                                                     target_is_directory=True)
        (claude / "projects" / "linked.jsonl").symlink_to(
            outside / "linked-into.jsonl")
        (claude / "projects" / "dangling.jsonl").symlink_to(
            tmp_path / "missing.jsonl")
        roots.append(claude)
    monkeypatch.setattr(cache, "_get_claude_data_dirs", lambda: list(roots))

    expected = [
        path
        for claude in roots
        for path in sorted((claude / "projects").glob("**/*.jsonl"),
                           key=lambda path: str(path))
        if path.is_file()
    ]
    discovered = list(cache._iter_claude_jsonl_files())
    assert discovered == expected
    # The reference itself is the set the docstring names, per root, in the
    # configured root order.
    assert [p.name for p in discovered] == 2 * [
        ".dot.jsonl", ".jsonl", "inner.jsonl", "linked.jsonl",
        "a-first.jsonl", "z-last.jsonl", "top.jsonl"]
    assert all(str(p).startswith(str(roots[0]) + "/") for p in discovered[:7])


def _assistant_line(msg_id, req_id, out_tokens):
    # Fixed key order so two lines differ ONLY in the (equal-length) values.
    return json.dumps({
        "type": "assistant",
        "timestamp": "2026-07-01T10:00:00Z",
        "requestId": req_id,
        "message": {
            "id": msg_id,
            "model": "claude-opus-4-8",
            "usage": {"input_tokens": 0, "output_tokens": out_tokens,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
        },
    })


def test_same_size_rewrite_at_an_occupied_offset_admits_the_new_record(
        tmp_path, monkeypatch):
    """Detects (#1172 T6): the size-equal discovery boundary reaching the
    incarnation resolver but not the replacement, so the new record is never
    counted. The turn that is not in the file any more was spent (#945)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    sync_cache = ns["sync_cache"]
    open_cache_db = ns["open_cache_db"]

    proj = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    proj.mkdir(parents=True, exist_ok=True)
    f = proj / "sess.jsonl"

    original = _assistant_line("m1", "r1", 100)
    rewrite = _assistant_line("m2", "r2", 200)
    turns = "SELECT msg_id, output_tokens FROM session_entries ORDER BY msg_id"
    assert len(original) == len(rewrite), "test setup: rewrite must be same length"
    f.write_text(original + "\n")

    conn = open_cache_db()
    try:
        sync_cache(conn)
        assert conn.execute(
            "SELECT msg_id, output_tokens FROM session_entries"
        ).fetchall() == [("m1", 100)]

        # Same-byte-length in-place rewrite: the incarnation rule re-reads it,
        # and the new key takes the occupied offset 0.
        f.write_text(rewrite + "\n")
        stats = sync_cache(conn)
        assert stats.files_skipped_unchanged == 0, (
            "a same-size rewrite reaches the incarnation resolver (#789 D7)"
        )
        assert conn.execute(turns).fetchall() == [("m1", 100), ("m2", 200)], (
            "a record at an occupied offset is admitted in place (#1172)")

        # --rebuild re-reads from offset 0 and agrees.
        sync_cache(conn, rebuild=True)
        assert conn.execute(turns).fetchall() == [
            ("m1", 100), ("m2", 200)], "rebuild must agree"
    finally:
        conn.close()


def test_vanished_only_paths_file_is_silently_dropped(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    sync_cache = ns["sync_cache"]
    open_cache_db = ns["open_cache_db"]

    conn = open_cache_db()
    try:
        gone = str(tmp_path / ".claude" / "projects" / "-Users-u-proj" / "gone.jsonl")
        stats = sync_cache(conn, only_paths={gone})
        assert stats.files_total == 0, "a vanished requested path is filtered out"
        assert stats.files_failed == 0, "a vanished path is NOT a failure"
        assert stats.targeted_clean is True, (
            "targeted_clean must stay True so the watch loop advances"
        )
    finally:
        conn.close()


def test_targeted_sync_reads_only_its_own_session_file_rows(
        tmp_path, monkeypatch):
    """Detects: a targeted (live-tail) accounting ingest loading every
    retained `session_files` row although it consults only its own paths'
    (#862 I8i: 27 ms per append at full size), or deciding its paths
    differently once it stops. Finding missing files belongs to the full
    walk."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    sync_cache = ns["sync_cache"]
    proj = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    proj.mkdir(parents=True, exist_ok=True)
    a, b = proj / "a.jsonl", proj / "b.jsonl"
    a.write_text(_assistant_line("ma0", "ra0", 1) + "\n")
    b.write_text(_assistant_line("mb0", "rb0", 1) + "\n")

    conn = ns["open_cache_db"]()
    try:
        sync_cache(conn)
        appended = [0]

        def targeted_steps():
            appended[0] += 1
            with a.open("a") as fh:
                fh.write(_assistant_line(
                    f"ma{appended[0]}", f"ra{appended[0]}", 1) + "\n")
            count = [0]

            def tick():
                count[0] += 1
                return 0
            conn.set_progress_handler(tick, 1)
            try:
                stats = sync_cache(conn, only_paths={str(a), str(b)})
            finally:
                conn.set_progress_handler(None, 0)
            return count[0], stats

        base_steps, base = targeted_steps()
        added = 2000
        conn.executemany(
            "INSERT INTO session_files(path,size_bytes,mtime_ns,"
            "last_byte_offset,last_ingested_at) VALUES(?,0,1,0,'t')",
            [(str(proj / f"retained-{i:05d}.jsonl"),) for i in range(added)])
        conn.commit()
        grown_steps, grown = targeted_steps()

        for stats in (base, grown):
            assert (stats.files_processed, stats.files_skipped_unchanged) == (
                1, 1)
            assert stats.deferred_reason is None
        assert conn.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone()[0] == 4
        assert (grown_steps - base_steps) / added < 0.5, (
            base_steps, grown_steps)

        # The full walk still finds exactly the missing file (#945).
        assert conn.execute(
            "SELECT COUNT(*) FROM transcript_source_state").fetchone() == (0,)
        conn.execute(
            "UPDATE session_files SET size_bytes=1 WHERE path=?",
            (str(proj / "retained-00000.jsonl"),))
        conn.commit()
        sync_cache(conn)
        assert conn.execute(
            "SELECT path FROM transcript_source_state").fetchall() == [
                (str(proj / "retained-00000.jsonl"),)]
    finally:
        conn.close()


def test_full_walk_reads_unchanged_files_identity_in_one_pass(
        tmp_path, monkeypatch):
    """Detects: the full Claude walk issuing a `session_files` statement per
    unchanged file to learn whether it needs its identity backfill (#862 I8z:
    ~100 ms of CPU the pacer cannot pause, under the writer flock, per
    120 s certificate walk at 12.6k files), or losing that backfill once it
    stops: an unchanged file whose row lacks its session id still gets it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    sync_cache = ns["sync_cache"]
    proj = tmp_path / ".claude" / "projects" / "-Users-u-proj"
    proj.mkdir(parents=True, exist_ok=True)

    def add_files(start, count):
        for i in range(start, start + count):
            line = json.loads(_assistant_line(f"m{i}", f"r{i}", 1))
            line.update(sessionId=f"sess-{i:04d}", cwd="/Users/u/proj")
            (proj / f"s{i:04d}.jsonl").write_text(json.dumps(line) + "\n")

    conn = ns["open_cache_db"]()
    try:
        def unchanged_walk_statements():
            statements = []
            conn.set_trace_callback(statements.append)
            try:
                stats = sync_cache(conn)
            finally:
                conn.set_trace_callback(None)
            assert stats.files_processed == 0
            assert stats.files_failed == 0
            return len(statements), stats

        add_files(0, 3)
        sync_cache(conn)
        base_statements, base = unchanged_walk_statements()
        added = 60
        add_files(3, added)
        sync_cache(conn)
        grown_statements, grown = unchanged_walk_statements()
        assert (base.files_skipped_unchanged,
                grown.files_skipped_unchanged) == (3, 3 + added)
        assert (grown_statements - base_statements) / added < 0.5, (
            base_statements, grown_statements)

        target = str(proj / "s0001.jsonl")
        conn.execute(
            "UPDATE session_files SET session_id = NULL WHERE path = ?",
            (target,))
        conn.commit()
        stats = sync_cache(conn)
        assert conn.execute(
            "SELECT session_id IS NOT NULL, project_path IS NOT NULL "
            "FROM session_files WHERE path = ?", (target,)).fetchone() == (1, 1)
        assert conn.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone()[0] == 3 + added
    finally:
        conn.close()
