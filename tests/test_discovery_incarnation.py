"""#789/#863 Task B T3: the incarnation rule (spec 5.6, D7) and the
evidence schema's fresh/upgraded parity (F22, F22b).

Every source here is synthetic: tmp roots, made-up session, message and
account identifiers, no transcript content.
"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import shutil
import sqlite3
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO / "bin", REPO / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402
import _lib_accounts as accts  # noqa: E402

PER_MIGRATION = REPO / "tests" / "fixtures" / "migrations" / "per-migration"


# ── Claude accounting ────────────────────────────────────────────────────

def _assistant(msg_id, req_id, out=10, uuid=None) -> str:
    record = {
        "type": "assistant", "timestamp": "2026-07-20T10:00:00Z",
        "sessionId": "s-1", "uuid": uuid or f"u-{msg_id}",
        "message": {"id": msg_id, "model": "claude-opus-4-7", "usage": {
            "input_tokens": 1, "output_tokens": out,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}}
    if req_id is not None:
        record["requestId"] = req_id
    return json.dumps(record) + "\n"


class Claude:
    def __init__(self, base: pathlib.Path, monkeypatch):
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, base)
        monkeypatch.setenv("CODEX_HOME", str(base / "codex-absent"))
        self.cache = sys.modules["_cctally_cache"]
        self.project = base / ".claude" / "projects" / "-p"
        self.project.mkdir(parents=True)
        self.src = self.project / "a.jsonl"
        self.conn = self.ns["open_cache_db"]()

    def write(self, *lines, replace=False):
        if replace:
            tmp = self.src.with_suffix(".tmp")
            tmp.write_text("".join(lines))
            os.replace(tmp, self.src)
        else:
            with open(self.src, "r+b" if self.src.exists() else "wb") as fh:
                fh.seek(0)
                fh.write("".join(lines).encode())
                fh.truncate()

    def sync(self, mode="full"):
        kw = {"only_paths": {str(self.src)}} if mode == "targeted" else {}
        return self.cache.sync_cache(self.conn, **kw)

    def rows(self):
        return sorted(self.conn.execute(
            "SELECT msg_id, req_id, output_tokens FROM session_entries"),
            key=repr)

    def evidence(self):
        return self.conn.execute(
            "SELECT source_ino, source_ctime_ns, prefix_sha256, prefix_offset,"
            " last_byte_offset FROM session_files WHERE path=?",
            (str(self.src),)).fetchone()


@pytest.fixture
def claude(tmp_path, monkeypatch):
    world = Claude(pathlib.Path(os.path.realpath(tmp_path)), monkeypatch)
    yield world
    world.conn.close()


@pytest.mark.parametrize("mode", ["full", "targeted"])
def test_claude_replacement_enriches_the_stored_key_and_admits_the_new(
        claude, mode):
    """Detects (F22, M3/M5/M9): a same-path re-creation at least as long as
    the cursor read as an append, so the stored key keeps its stale value
    (or is counted twice) and the replacement's new bytes are filed against
    the old incarnation. Both a targeted read and a rescan's full walk must
    reconcile it the same way."""
    claude.write(_assistant("m1", "r1", out=10))
    claude.sync()
    claude.write(_assistant("m1", "r1", out=20), _assistant("m2", "r2", out=30),
                 replace=True)
    claude.sync(mode)
    assert claude.rows() == [("m1", "r1", 20), ("m2", "r2", 30)]


@pytest.mark.parametrize("case", ["other_key_at_zero", "shifted_unkeyed"])
def test_claude_rewrite_never_admits_an_occupied_offset_or_shifted_copy(
        claude, case):
    """Detects (F22, section 12): a re-walk that admits a record at an offset
    an old row occupies, or an unkeyed copy of a stored record shifted below
    the old committed offset (both counted on top of the stored row)."""
    if case == "other_key_at_zero":
        claude.write(_assistant("m1", "r1", out=10))
        claude.sync()
        claude.write(_assistant("m3", "r3", out=10),
                     _assistant("m2", "r2", out=30))
        claude.sync()
        assert claude.rows() == [("m1", "r1", 10), ("m2", "r2", 30)]
    else:
        unkeyed = _assistant("mu", None, out=7, uuid="u-x")
        claude.write(_assistant("m1", "r1", out=10), unkeyed)
        claude.sync()
        before = claude.conn.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone()[0]
        claude.write(_assistant("m1", "r1", out=10) + "\n", unkeyed,
                     _assistant("m2", "r2", out=30))
        claude.sync()
        after = claude.conn.execute(
            "SELECT COUNT(*) FROM session_entries").fetchone()[0]
        assert after == before + 1          # only (m2, r2)
        assert ("m2", "r2", 30) in claude.rows()


def test_claude_duplicate_key_in_another_file_is_unchanged(claude):
    """Detects (F22): a re-walk that moves or re-counts a key another file
    also holds (the dedup rule keeps one row, first stamp)."""
    other = claude.project / "b.jsonl"
    other.write_text(_assistant("m1", "r1", out=10))
    claude.write(_assistant("m1", "r1", out=10))
    claude.sync()
    first = claude.conn.execute(
        "SELECT source_path, account_key FROM session_entries "
        "WHERE msg_id='m1'").fetchall()
    claude.write(_assistant("m1", "r1", out=10), _assistant("m2", "r2"),
                 replace=True)
    claude.sync()
    assert claude.conn.execute(
        "SELECT source_path, account_key FROM session_entries "
        "WHERE msg_id='m1'").fetchall() == first


def test_claude_older_binary_append_past_the_prefix_is_no_new_incarnation(
        claude, monkeypatch):
    """Detects (F22): a digest checked over the whole committed range instead
    of exactly [0, prefix_offset), so an older binary's ordinary append (which
    advances the cursor without touching the evidence) looks like a rewrite
    and re-walks every such file."""
    claude.write(_assistant("m1", "r1"))
    claude.sync()
    claude.write(_assistant("m1", "r1"), _assistant("m2", "r2"))
    st = claude.src.stat()
    claude.conn.execute(
        "UPDATE session_files SET size_bytes=?, mtime_ns=?, last_byte_offset=?"
        " WHERE path=?", (st.st_size, st.st_mtime_ns, st.st_size,
                          str(claude.src)))
    claude.conn.commit()
    verdicts = []
    real = claude.cache._resolve_claude_incarnation

    def spy(*args, **kwargs):
        verdict = real(*args, **kwargs)
        verdicts.append(verdict[0])
        return verdict

    monkeypatch.setattr(claude.cache, "_resolve_claude_incarnation", spy)
    claude.write(_assistant("m1", "r1"), _assistant("m2", "r2"),
                 _assistant("m3", "r3"))
    claude.sync()
    assert verdicts == [False]
    assert [r[0] for r in claude.rows()] == ["m1", "m3"]
    ev = claude.evidence()
    assert ev[3] == ev[4] == claude.src.stat().st_size


def test_claude_null_evidence_reads_as_an_append_and_gains_evidence(claude):
    """Detects (F22, upgraded store): a NULL-evidence cursor treated as a new
    incarnation (a re-walk of every file after the upgrade), or one that never
    records evidence."""
    claude.write(_assistant("m1", "r1"))
    claude.sync()
    claude.conn.execute(
        "UPDATE session_files SET source_dev=NULL, source_ino=NULL, "
        "source_ctime_ns=NULL, prefix_sha256=NULL, prefix_offset=NULL")
    claude.conn.commit()
    claude.write(_assistant("m1", "r1"), _assistant("m2", "r2"))
    claude.sync()
    assert [r[0] for r in claude.rows()] == ["m1", "m2"]
    ev = claude.evidence()
    assert ev[0] == claude.src.stat().st_ino and ev[2] is not None
    assert ev[3] == claude.src.stat().st_size


def test_claude_metadata_only_change_refreshes_evidence_only(claude):
    """Detects (F22): a permission or touch change read as a rewrite (a
    re-walk), or never refreshed (every later sync pays the digest again)."""
    claude.write(_assistant("m1", "r1"))
    claude.sync()
    before = claude.rows()
    os.chmod(claude.src, 0o600)
    stats = claude.sync()
    assert claude.rows() == before
    assert stats.files_reset_truncated == 0
    assert claude.evidence()[1] == claude.src.stat().st_ctime_ns


# ── Claude transcripts ───────────────────────────────────────────────────

def _user(text) -> str:
    return json.dumps({
        "type": "user", "timestamp": "2026-07-20T10:00:00Z",
        "sessionId": "s-1", "uuid": "u-1",
        "message": {"role": "user", "content": text}}) + "\n"


def test_claude_transcript_equal_size_rewrite_reaches_the_resolver(claude):
    """Detects (F22): the transcript consumer's size-only skip, which reads a
    same-size rewrite as unchanged and keeps the old text forever."""
    conv = claude.ns["open_conversations_db"]()
    try:
        claude.write(_user("alpha-one"))
        claude.cache.sync_claude_conversations(conv)
        claude.write(_user("bravo-two"))
        claude.cache.sync_claude_conversations(conv)
        texts = [r[0] for r in conv.execute(
            "SELECT text FROM conversation_messages")]
        assert texts == ["bravo-two"]
        assert conv.execute(
            "SELECT source_ctime_ns FROM conversation_source_files"
        ).fetchone()[0] == claude.src.stat().st_ctime_ns
    finally:
        conv.close()


# ── Codex accounting and transcripts ─────────────────────────────────────

def _b64(obj) -> str:
    raw = json.dumps(obj).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _auth(account: str) -> str:
    payload = {"email": f"{account}@example.invalid",
               "https://api.openai.com/auth": {
                   "chatgpt_account_id": account,
                   "chatgpt_plan_type": "pro"}}
    token = f"{_b64({'alg': 'RS256'})}.{_b64(payload)}.sig"
    return json.dumps({"OPENAI_API_KEY": None, "tokens": {
        "id_token": token, "access_token": "a", "refresh_token": "r"},
        "last_refresh": "2026-07-20T00:00:00Z"})


def _key(account: str) -> str:
    return accts.account_key(
        "codex", account + "\0" + f"{account}@example.invalid")


def _records(count, input_tokens=60):
    out = [
        {"timestamp": "2026-07-20T10:00:00.000Z", "type": "session_meta",
         "payload": {"id": "sess-x"}},
        {"timestamp": "2026-07-20T10:00:01.000Z", "type": "turn_context",
         "payload": {"model": "gpt-5"}},
    ]
    total = 0
    for index in range(count):
        total += 100
        out.append({
            "timestamp": f"2026-07-20T10:{index + 2:02d}:00.000Z",
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {
                "last_token_usage": {
                    "input_tokens": input_tokens, "cached_input_tokens": 0,
                    "output_tokens": 100 - input_tokens,
                    "reasoning_output_tokens": 0, "total_tokens": 100},
                "total_token_usage": {"total_tokens": total}}}})
    return out


def _write_rollout(path: pathlib.Path, records, *, in_place=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(json.dumps(r, separators=(",", ":")) + "\n"
                   for r in records).encode()
    if in_place and path.exists():
        with open(path, "r+b") as fh:
            fh.write(data)
            fh.truncate()
    else:
        path.write_bytes(data)
    return len(data)


class Codex:
    def __init__(self, base: pathlib.Path, monkeypatch):
        self.ns = load_script()
        redirect_paths(self.ns, monkeypatch, base / "data")
        self.home = base / "codex"
        self.home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(self.home))
        self.rollout = (self.home / "sessions" / "2026" / "07" / "20"
                        / "rollout-x.jsonl")
        self.cache = sys.modules["_cctally_cache"]

    def login(self, account):
        (self.home / "auth.json").write_text(_auth(account))

    def sync(self):
        conn = self.ns["open_cache_db"]()
        try:
            return self.ns["sync_codex_cache"](conn)
        finally:
            conn.close()

    def sync_conv(self):
        conn = self.ns["open_conversations_db"]()
        try:
            return self.cache.sync_codex_conversations(conn)
        finally:
            conn.close()

    def query(self, sql, db="cache"):
        conn = self.ns["open_cache_db" if db == "cache"
                       else "open_conversations_db"]()
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()


@pytest.fixture
def codex(tmp_path, monkeypatch):
    return Codex(pathlib.Path(os.path.realpath(tmp_path)), monkeypatch)


def test_codex_equal_size_rewrite_takes_the_replacement_path(codex):
    """Detects (F22/F22b): Codex accounting's inode-and-size rule reading an
    equal-size in-place rewrite as unchanged (the old token values stay)."""
    codex.login("acct-a")
    size = _write_rollout(codex.rollout, _records(3, input_tokens=60))
    codex.sync()
    assert codex.query("SELECT SUM(input_tokens) FROM codex_session_entries"
                       ) == [(180,)]
    assert _write_rollout(codex.rollout, _records(3, input_tokens=70)) == size
    stats = codex.sync()
    assert codex.query("SELECT SUM(input_tokens) FROM codex_session_entries"
                       ) == [(210,)]
    assert stats.files_reset_truncated == 1


def test_codex_metadata_only_change_keeps_incarnation_and_account(codex):
    """Detects (F22b): a permission change under a new login re-reading the
    rollout and reattributing its bytes to the new account."""
    codex.login("acct-a")
    _write_rollout(codex.rollout, _records(3))
    codex.sync()
    codex.login("acct-b")
    os.chmod(codex.rollout, 0o600)
    stats = codex.sync()
    assert stats.files_processed == 0 and stats.files_reset_truncated == 0
    assert codex.query("SELECT DISTINCT account_key FROM codex_session_entries"
                       ) == [(_key("acct-a"),)]
    assert codex.query("SELECT source_ctime_ns FROM codex_session_files"
                       ) == [(codex.rollout.stat().st_ctime_ns,)]


def test_codex_metadata_only_change_keeps_an_incomplete_resume(codex):
    """Detects (F22, F14): a metadata-only change to an incomplete rollout
    that drops its pending resume (the unread suffix is lost)."""
    codex.login("acct-a")
    _write_rollout(codex.rollout, _records(3))
    codex.sync()
    offsets = [int(r[0]) for r in codex.query(
        "SELECT line_offset FROM codex_session_entries ORDER BY line_offset")]
    conn = codex.ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM codex_session_entries WHERE line_offset>=?",
                     (offsets[1],))
        conn.execute("UPDATE codex_session_files SET last_byte_offset=?, "
                     "ingest_complete=0, last_total_tokens=100",
                     (offsets[1],))
        conn.commit()
    finally:
        conn.close()
    os.chmod(codex.rollout, 0o600)
    codex.sync()
    assert len(codex.query("SELECT 1 FROM codex_session_entries")) == 3
    assert codex.query("SELECT ingest_complete FROM codex_session_files"
                       ) == [(1,)]


def test_codex_cursor_moved_without_its_anchors_is_no_replacement(codex):
    """Detects (section 5.6, older binary): anchors verified at the current
    committed offset instead of the offset they cover, so a writer that moved
    the cursor without refreshing them (an older binary's append, a budgeted
    resume) sends an unchanged rollout down the replacement path."""
    codex.login("acct-a")
    _write_rollout(codex.rollout, _records(2))
    codex.sync()
    size = _write_rollout(codex.rollout, _records(3))
    st = codex.rollout.stat()
    conn = codex.ns["open_cache_db"]()
    try:
        conn.execute("UPDATE codex_session_files SET size_bytes=?, "
                     "mtime_ns=?, last_byte_offset=?, last_total_tokens=300",
                     (size, st.st_mtime_ns, size))
        conn.commit()
    finally:
        conn.close()
    _write_rollout(codex.rollout, _records(4))
    stats = codex.sync()
    assert stats.files_reset_truncated == 0
    assert len(codex.query("SELECT 1 FROM codex_session_entries")) == 3


def test_codex_transcript_equal_size_rewrite_reaches_the_resolver(codex):
    """Detects (F22): the Codex transcript consumer keeping an equal-size
    rewrite's old event payloads."""
    codex.login("acct-a")
    size = _write_rollout(codex.rollout, _records(2, input_tokens=60))
    codex.sync_conv()
    before = {r[0] for r in codex.query(
        "SELECT payload_json FROM codex_conversation_events", "conv")}
    assert _write_rollout(codex.rollout, _records(2, input_tokens=70)) == size
    codex.sync_conv()
    after = {r[0] for r in codex.query(
        "SELECT payload_json FROM codex_conversation_events", "conv")}
    assert after and after != before
    ev = codex.query("SELECT source_ctime_ns, head_sha256, tail_sha256 "
                     "FROM codex_conversation_source_files", "conv")
    assert ev[0][0] == codex.rollout.stat().st_ctime_ns and ev[0][1]


# ── F22: a fresh store and an upgraded store ─────────────────────────────

def _shape(conn):
    tables = {}
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"):
        # By name, not ordinal: codex_session_files's ordinals already differ
        # between fresh and upgraded stores (since cache 038).
        tables[name] = {row[1]: tuple(row[2:]) for row in conn.execute(
            f"PRAGMA table_info({name})")}
    indexes = {name: sql for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' "
        "AND sql IS NOT NULL")}
    return tables, indexes


@pytest.mark.parametrize("store,fixture", [
    ("cache", "058_discovery_source_evidence"),
    ("conversations", "conversations_014_discovery_source_evidence")])
def test_fresh_and_upgraded_stores_have_identical_definitions(
        tmp_path, monkeypatch, store, fixture):
    """Detects (F22): an upgrade path that misses an evidence column, the
    orphan table or an index a fresh install creates (or the reverse), so the
    two populations of installs read different schemas."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "up")
    core = sys.modules["_cctally_core"]
    target = (core.CACHE_DB_PATH if store == "cache"
              else core.CONVERSATIONS_DB_PATH)
    pathlib.Path(target).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(PER_MIGRATION / fixture / "pre.sqlite", target)
    opener = ns["open_cache_db" if store == "cache"
                else "open_conversations_db"]
    upgraded = opener()
    try:
        up = _shape(upgraded)
    finally:
        upgraded.close()
    redirect_paths(ns, monkeypatch, tmp_path / "fresh")
    fresh_conn = opener()
    try:
        fresh = _shape(fresh_conn)
    finally:
        fresh_conn.close()
    assert up == fresh
