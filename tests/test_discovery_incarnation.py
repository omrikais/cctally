"""#789/#863 Task B T3: the incarnation rule (spec 5.6, D7) and the
evidence schema's fresh/upgraded parity (F22, F22b).

Every source here is synthetic: tmp roots, made-up session, message and
account identifiers, no transcript content.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO / "bin", REPO / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402
import _lib_accounts as accts  # noqa: E402

PER_MIGRATION = REPO / "tests" / "fixtures" / "migrations" / "per-migration"


# ── Claude accounting ────────────────────────────────────────────────────

def _assistant(msg_id, req_id, out=10, uuid=None, split=None,
               ts="2026-07-20T10:00:00Z") -> str:
    usage = {"input_tokens": 1, "output_tokens": out,
             "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    if split is not None:
        usage["cache_creation_input_tokens"] = sum(split)
        usage["cache_creation"] = {"ephemeral_1h_input_tokens": split[0],
                                   "ephemeral_5m_input_tokens": split[1]}
    record = {
        "type": "assistant", "timestamp": ts,
        "sessionId": "s-1", "uuid": uuid or f"u-{msg_id}",
        "message": {"id": msg_id, "model": "claude-opus-4-7", "usage": usage}}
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

    def physical(self):
        """Every stored row as ``(msg, req, out, line_offset)``."""
        return sorted(self.conn.execute(
            "SELECT msg_id, req_id, output_tokens, line_offset"
            " FROM session_entries"), key=repr)

    def generation(self):
        return self.cache._read_claude_accounting_generation(self.conn)

    def cursor(self):
        return self.conn.execute(
            "SELECT size_bytes, last_byte_offset FROM session_files"
            " WHERE path=?", (str(self.src),)).fetchone()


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


def _generation_writes(claude, monkeypatch) -> list:
    """Record every write of the accounting generation (#1072 §4.1)."""
    writes = []
    real = claude.cache._set_cache_meta

    def spy(conn, key, value, *a, **kw):
        if key == claude.cache.CLAUDE_ACCOUNTING_GENERATION_KEY:
            writes.append(value)
        return real(conn, key, value, *a, **kw)
    monkeypatch.setattr(claude.cache, "_set_cache_meta", spy)
    return writes


@pytest.mark.parametrize("occupant,mode", [
    ("keyed", "full"), ("keyed", "targeted"), ("unkeyed", "full")])
def test_claude_rewrite_admits_a_different_record_at_an_occupied_offset(
        claude, monkeypatch, occupant, mode):
    """Detects (#1172): a different record rewritten in place at an offset a
    stored row of the file occupies (keyed or unkeyed) dropped while the
    stale row keeps counting, a replacement counted twice (a second row or
    ``rows_changed``), and a displacing write that does not rotate the
    accounting generation exactly once."""
    old = (_assistant("m1", "r1", out=10) if occupant == "keyed"
           else _assistant("mu", None, out=7, uuid="u-x"))
    claude.write(old)
    claude.sync()
    writes = _generation_writes(claude, monkeypatch)
    m3 = _assistant("m3", "r3", out=10)
    claude.write(m3, _assistant("m2", "r2", out=30))
    expected = [("m2", "r2", 30, len(m3.encode())), ("m3", "r3", 10, 0)]
    stats = claude.sync(mode)
    assert claude.physical() == expected
    assert stats.rows_changed == 2
    assert len(writes) == 1 and claude.generation() == writes[0]
    stats = claude.sync(mode)
    assert claude.physical() == expected
    assert stats.rows_changed == 0
    assert len(writes) == 1


def test_claude_rewrite_displacement_chain_relocates_stored_winners(
        claude, monkeypatch):
    """Detects (#1172 spec 4.2/4.3): a single-pass planner that misses the
    chain (the slot ``mb`` leaves is needed by ``mx``, the slot ``ma``
    leaves is needed by ``mb``), a displacement by a later duplicate (``mb``
    again at ``mc``'s offset), a conditional whole-path wipe (``mc`` lost),
    and a relocation that loses the stored winner's usage. Equal-length
    lines put every record on one grid."""
    def line(tag, out):
        return _assistant(f"m{tag}", f"r{tag}", out=out)
    claude.write(line("a", 60), line("b", 50), line("c", 70))
    claude.sync()
    width = len(line("a", 60).encode())
    writes = _generation_writes(claude, monkeypatch)
    claude.write(line("b", 20), line("x", 40), line("b", 20), line("a", 30))
    stats = claude.sync()
    assert claude.physical() == [
        ("ma", "ra", 60, 3 * width), ("mb", "rb", 50, 0),
        ("mc", "rc", 70, 2 * width), ("mx", "rx", 40, width)]
    assert stats.rows_changed == 1
    assert len(writes) == 1


def test_claude_rewrite_never_admits_a_shifted_unkeyed_copy(claude):
    """Detects (F22, section 12; #1172 A6): an unkeyed copy of a stored
    record shifted below the old committed offset counted on top of the
    stored row, or swapped in for the original physical row."""
    unkeyed = _assistant("mu", None, out=7, uuid="u-x")
    first = _assistant("m1", "r1", out=10)
    claude.write(first, unkeyed)
    claude.sync()
    claude.write(first + "\n", unkeyed, _assistant("m2", "r2", out=30))
    claude.sync()
    width = len(first.encode())
    assert claude.physical() == [
        ("m1", "r1", 10, 0),
        ("m2", "r2", 30, width + 1 + len(unkeyed.encode())),
        ("mu", None, 7, width)]


def test_claude_generation_rotates_once_per_displacing_write(
        claude, monkeypatch):
    """Detects (#1172 spec 4.4, A8): a needless rotation (a full rollup
    re-derive) on a byte-identical inode replacement or an append, a
    missing one, or a rotation per displaced row. The rewrite displaces
    three rows: ``mb`` and ``mc`` retire and ``ma`` relocates."""
    def line(tag, out=10):
        return _assistant(f"m{tag}", f"r{tag}", out=out)
    claude.write(line("a"), line("b"), line("c"))
    claude.sync()
    writes = _generation_writes(claude, monkeypatch)
    claude.write(line("a"), line("b"), line("c"), replace=True)
    claude.sync()
    claude.write(line("a"), line("b"), line("c"), line("d"))
    claude.sync()
    assert writes == []
    assert len(claude.physical()) == 4
    claude.write(line("x"), line("y"), line("a"), line("d"))
    claude.sync()
    assert len(writes) == 1
    width = len(line("a").encode())
    assert claude.physical() == [
        ("ma", "ra", 10, 2 * width), ("md", "rd", 10, 3 * width),
        ("mx", "rx", 10, 0), ("my", "ry", 10, width)]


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


@pytest.mark.parametrize("binds", ["attribution", "no_attribution"])
def test_claude_append_into_rows_beyond_the_cursor_never_rolls_back(
        claude, monkeypatch, binds):
    """Detects (#1172 spec 4.1, R3): an append whose record starts at the
    offset of a stored row at or beyond the cursor (the band a torn re-read
    leaves) rolling the file back on the physical key on every sync, so the
    file stops counting until a rebuild; and a band collision that writes
    one record's TTL split onto another record's row."""
    if binds == "no_attribution":
        monkeypatch.setattr(claude.cache._claude_attribution(),
                            "schema_present", lambda conn: False)
    a = _assistant("m1", "r1", out=10)
    k = _assistant("mk", "rk", out=40)
    claude.write(a, k)
    claude.sync()
    width = len(a.encode())
    # Seed the band: the cursor and its evidence end at the first line, below
    # the stored ``mk`` row (no split recorded).
    claude.conn.execute(
        "UPDATE session_files SET size_bytes=?, last_byte_offset=?,"
        " prefix_sha256=?, prefix_offset=? WHERE path=?",
        (width, width, hashlib.sha256(a.encode()).hexdigest(), width,
         str(claude.src)))
    claude.conn.commit()
    y = _assistant("my", "ry", out=40, split=(30, 10))
    z = _assistant("mz", "rz", out=50)
    claude.write(a, y, z)
    for _ in range(2):
        stats = claude.sync()
        assert stats.files_failed == 0
        size = claude.src.stat().st_size
        assert claude.cursor() == (size, size)
        assert claude.physical() == [
            ("m1", "r1", 10, 0), ("mk", "rk", 40, width),
            ("mz", "rz", 50, width + len(y.encode()))]
        assert claude.conn.execute(
            "SELECT cache_create_1h_tokens, cache_create_5m_tokens"
            " FROM session_entries WHERE msg_id='mk'").fetchone() == (
                None, None)


def _tagged(tag, out=10) -> str:
    """A keyed record whose line length depends only on ``out``'s width."""
    return _assistant(f"m{tag}", f"r{tag}", out=out)


def _torn(line: str) -> str:
    """``line`` without its terminator, padded so a rewrite never shrinks."""
    return line.rstrip("\n") + "  "


def _cut(line: str) -> str:
    """A true mid-write prefix: ``line`` without its terminator (#1193)."""
    return line.rstrip("\n")


def _grow(claude, *lines) -> None:
    """Rewrite in place and assert the file never shrank, so the rewrite is
    not taken by the truncation escalation (which already reaches parity)."""
    before = claude.src.stat().st_size if claude.src.exists() else 0
    claude.write(*lines)
    assert claude.src.stat().st_size >= before


def _until_ctime_moves(path, before, action) -> None:
    """Run ``action`` (idempotent), repeating it in 5 ms steps until
    ``path``'s ``st_ctime_ns`` differs from ``before``'s, so the change a
    test injects really moved the stat. A filesystem whose timestamps do
    not move within about 2 s fails loudly instead of the test passing
    vacuously or failing at random (#1193)."""
    deadline = time.monotonic() + 2.0
    while True:
        action()
        if os.stat(path).st_ctime_ns != before.st_ctime_ns:
            return
        assert time.monotonic() < deadline, (
            f"{path}: st_ctime_ns did not move within 2 s")
        time.sleep(0.005)


def _marker(claude):
    return claude.conn.execute(
        "SELECT deferred_incarnation FROM session_files WHERE path=?",
        (str(claude.src),)).fetchone()[0]


def _state(claude):
    """Keyed rows with offsets, plus the unkeyed content as a multiset."""
    keyed = sorted(claude.conn.execute(
        "SELECT msg_id, req_id, output_tokens, line_offset FROM session_entries"
        " WHERE msg_id IS NOT NULL AND req_id IS NOT NULL"), key=repr)
    unkeyed = sorted(claude.conn.execute(
        "SELECT msg_id, req_id, output_tokens FROM session_entries"
        " WHERE msg_id IS NULL OR req_id IS NULL"), key=repr)
    return keyed, unkeyed


def _parity(claude) -> bool:
    """Whether the incremental state equals ``cache-sync --rebuild``'s."""
    incremental = _state(claude)
    claude.cache.sync_cache(claude.conn, rebuild=True)
    return _state(claude) == incremental


@pytest.mark.parametrize("head,tail", [("x", "a"), ("b", "x")])
def test_claude_torn_rewrite_writes_nothing_but_the_marker(
        claude, monkeypatch, head, tail):
    """Detects (#1172 spec 4.1, A10; #1193 spec 4.2, A6): a planner run on a
    torn re-read (retiring or displacing on partial evidence: the kept key
    ``ma`` sits in the unfinished tail, or the prefix already re-read
    ``mb``), and a torn re-read of a proven new incarnation that commits
    anything but its deferral marker (rows, cursor, evidence or generation),
    which is what leaves replaced usage counting after the line completes.
    The planner spy catches a planner that runs on the torn read even where
    it would displace nothing (``("b", "x")``: ``mb@0`` is the stored row
    there, so the stored state alone cannot)."""
    out = {"a": 60, "b": 50, "x": 40}
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    width = len(_tagged("a", 60).encode())
    before = (claude.physical(), claude.cursor(), claude.evidence(),
              claude.generation())
    first = _tagged(head, out[head])
    claude.write(first, _torn(_tagged(tail, out[tail])))
    assert claude.src.stat().st_size >= 2 * width
    real = claude.cache._plan_claude_displacements
    planned = []

    def spy(*args, **kwargs):
        planned.append(args[1])
        return real(*args, **kwargs)
    monkeypatch.setattr(claude.cache, "_plan_claude_displacements", spy)
    claude.sync()
    monkeypatch.setattr(claude.cache, "_plan_claude_displacements", real)
    assert planned == []
    assert (claude.physical(), claude.cursor(), claude.evidence(),
            claude.generation()) == before
    assert _marker(claude) is not None


def test_claude_completed_torn_rewrite_after_a_relocation_reaches_parity(
        claude):
    """Detects (#1172 round 6; #1193 A1): a relocation giving the band wedge
    a new route (``ma`` relocates to ``L``, a torn rewrite then leaves the
    cursor below it and the completion appends at ``L``), and the completed
    rewrite keeping the replaced ``ma`` or rolling the file back on every
    sync instead of reaching the rebuild's ``mx@0, my@L``."""
    a, x, y = _tagged("a"), _tagged("x"), _tagged("y")
    width = len(a.encode())
    claude.write(a)
    claude.sync()
    claude.write(x, a)
    claude.sync()
    relocated = [("ma", "ra", 10, width), ("mx", "rx", 10, 0)]
    assert claude.physical() == relocated
    claude.write(x, _torn(y))
    claude.sync()
    assert claude.physical() == relocated
    claude.write(x, _torn(y) + "\n")
    for _ in range(2):
        stats = claude.sync()
        assert stats.files_failed == 0
        size = claude.src.stat().st_size
        assert claude.cursor() == (size, size)
        assert claude.physical() == [("mx", "rx", 10, 0),
                                     ("my", "ry", 10, width)]
    assert _parity(claude)


def _backdate(path: pathlib.Path) -> None:
    """Move ``path``'s mtime well into the past, so a later write is seen by
    its stat even within one coarse filesystem clock tick."""
    past = 1_600_000_000 * 10**9
    os.utime(path, ns=(past, past))


def test_claude_planned_read_changed_during_the_walk_is_skipped(
        claude, monkeypatch):
    """Detects (#1172 spec 4.1, round 6): a planned read that retires or
    displaces from mixed evidence, its bytes changed in place between two
    lines of the walk, instead of being skipped for this sync like a
    replaced descriptor and planned from the new bytes on the next; and the
    skipped read's lines entering the durable parse-health record, so the
    file (with its malformed line) counts twice once it is re-read."""
    a, x, z = _tagged("a", 60), _tagged("x", 40), _tagged("z", 40)
    bad = "{not json\n"
    width = len(a.encode())
    claude.write(a)
    claude.sync()

    def health():
        return json.loads(claude.conn.execute(
            "SELECT value FROM cache_meta WHERE key='parse_health_claude'"
        ).fetchone()[0])
    before = (claude.physical(), claude.evidence(), claude.cursor(),
              claude.generation(), health())
    claude.write(x, bad, a)
    _backdate(claude.src)
    real = claude.cache._BoundedReader.readline
    fired = []

    def spy(self):
        line = real(self)
        if not fired:
            fired.append(True)
            with open(claude.src, "r+b") as fh:
                fh.write(z.encode())
        return line
    monkeypatch.setattr(claude.cache._BoundedReader, "readline", spy)
    stats = claude.sync()
    assert fired and stats.files_skipped_replaced == 1
    assert (claude.physical(), claude.evidence(), claude.cursor(),
            claude.generation(), health()) == before
    monkeypatch.setattr(claude.cache._BoundedReader, "readline", real)
    claude.sync()
    assert claude.physical() == [
        ("ma", "ra", 60, width + len(bad)), ("mz", "rz", 40, 0)]
    # The re-read file's three lines (one malformed), counted once.
    after = health()
    assert (after["lines_seen"] - before[-1]["lines_seen"],
            after["lines_malformed"] - before[-1]["lines_malformed"]) == (3, 1)


@pytest.mark.parametrize("read", ["planned", "append"])
def test_claude_planned_read_binds_its_evidence_to_the_bytes_read(
        claude, monkeypatch, read):
    """Detects (#1172 spec 4.7, A9): a planned read's digest re-read from the
    path after its writes, so an in-place rewrite between the walk and the
    commit is certified without having been read (the next sync then never
    sees the rewritten record). An append keeps base's digest."""
    a, b, c = _tagged("a", 60), _tagged("b", 50), _tagged("c", 50)
    x, z = _tagged("x", 40), _tagged("z", 40)
    claude.write(a)
    claude.sync()
    # Base's append digest continues the prefix the resolver verified and
    # reads the rest from the path at commit time, so the swap is in the
    # appended record.
    walked = (x + a) if read == "planned" else (a + b)
    swapped = (z + a) if read == "planned" else (a + c)
    claude.write(walked)
    real = claude.cache._attribute_claude_rows

    def spy(*args, **kwargs):
        result = real(*args, **kwargs)
        with open(claude.src, "r+b") as fh:
            fh.write(swapped.encode())
        _backdate(claude.src)
        return result
    monkeypatch.setattr(claude.cache, "_attribute_claude_rows", spy)
    claude.sync()
    monkeypatch.setattr(claude.cache, "_attribute_claude_rows", real)
    committed = walked if read == "planned" else swapped
    assert claude.evidence()[2:4] == (
        hashlib.sha256(committed.encode()).hexdigest(), len(walked.encode()))
    if read == "planned":
        claude.sync()
        assert claude.physical() == [
            ("ma", "ra", 60, len(z.encode())), ("mz", "rz", 40, 0)]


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


def _codex_visit(codex, store):
    return codex.sync() if store == "cache" else codex.sync_conv()


def _codex_evidence_row(codex, store):
    table = ("codex_session_files" if store == "cache"
             else "codex_conversation_source_files")
    return codex.query(
        "SELECT source_ctime_ns, head_sha256, tail_sha256, size_bytes, "
        f"last_byte_offset, inode FROM {table}", store)


def _codex_walking(codex, monkeypatch) -> list:
    """A list that is true once a pass is past its root recognition, which
    selects and opens a few rollouts itself, and so at its per-file loop."""
    walking = []
    real = codex.cache._codex_prune_scope

    def scope(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            walking.append(True)

    monkeypatch.setattr(codex.cache, "_codex_prune_scope", scope)
    return walking


def _codex_after_selection(codex, monkeypatch, action, *,
                           targeted=False) -> list:
    """Run ``action`` once, between a walk's selection of the rollout and
    its use of the selected stat. Returns the list it marks when it ran."""
    ran, earlier = [], []
    real_select = codex.cache._select_codex_container
    # A targeted pass recognizes no root, but selects each target twice
    # before its loop does (its qualification and its decline check).
    walking = targeted or _codex_walking(codex, monkeypatch)

    def select(logical, *args, **kwargs):
        selected = real_select(logical, *args, **kwargs)
        if walking and not ran and str(logical) == str(codex.rollout):
            if targeted and len(earlier) < 2:
                earlier.append(True)
            else:
                ran.append(True)
                action()
        return selected

    monkeypatch.setattr(codex.cache, "_select_codex_container", select)
    return ran


@pytest.mark.parametrize("store", ["cache", "conv"])
def test_codex_unchanged_visit_takes_one_stat(codex, monkeypatch, store):
    """#1218. Detects the two further stats of every unchanged rollout
    returning (one for the anchor comparison, one for the evidence refresh:
    24,440 per walk at full size), and evidence that a metadata-only change
    no longer refreshes."""
    codex.login("acct-a")
    _write_rollout(codex.rollout, _records(3))
    _codex_visit(codex, store)
    stats, walking = [], _codex_walking(codex, monkeypatch)
    real_stat = os.stat

    def counted(target, *args, **kwargs):
        if walking and str(target) == str(codex.rollout):
            stats.append(str(target))
        return real_stat(target, *args, **kwargs)

    monkeypatch.setattr(os, "stat", counted)
    result = _codex_visit(codex, store)
    monkeypatch.setattr(os, "stat", real_stat)
    assert result.files_skipped_unchanged == 1
    assert len(stats) == 1, stats
    before = _codex_evidence_row(codex, store)
    _until_ctime_moves(codex.rollout, codex.rollout.stat(),
                       lambda: os.chmod(codex.rollout, 0o600))
    result = _codex_visit(codex, store)
    assert result.files_skipped_unchanged == 1
    assert _codex_evidence_row(codex, store) == [
        (codex.rollout.stat().st_ctime_ns, *before[0][1:])]


def test_codex_rewrite_after_the_selection_never_joins_a_resume(
        codex, monkeypatch):
    """#1218. Guards an equality with the replaced code: a visit that goes on
    to read the bytes judges them on a fresh stat, not on its selection's.
    Detects the old prefix of a budget-stopped rollout joined to the suffix
    of a same-size rewrite that landed between the two."""
    codex.login("acct-a")
    size = _write_rollout(codex.rollout, _records(3, input_tokens=60))
    codex.sync()
    offsets = [int(row[0]) for row in codex.query(
        "SELECT line_offset FROM codex_session_entries ORDER BY line_offset")]
    conn = codex.ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM codex_session_entries WHERE line_offset>=?",
                     (offsets[1],))
        conn.execute("UPDATE codex_session_files SET last_byte_offset=?, "
                     "ingest_complete=0, last_total_tokens=100", (offsets[1],))
        conn.commit()
    finally:
        conn.close()
    before = codex.rollout.stat()

    def rewrite():
        assert _write_rollout(
            codex.rollout, _records(3, input_tokens=70)) == size
        os.utime(codex.rollout, ns=(before.st_atime_ns, before.st_mtime_ns))

    ran = _codex_after_selection(codex, monkeypatch, rewrite)
    codex.sync()
    assert ran
    assert codex.query("SELECT input_tokens FROM codex_session_entries") == [
        (70,)] * 3


@pytest.mark.parametrize("visit", ["cache", "conv", "heal"])
def test_codex_rewrite_after_the_selection_is_found_by_the_next_visit(
        codex, monkeypatch, visit):
    """#1218. A finished rollout is compared on its selection's own stat, so
    a rewrite that lands after it is the next visit's. Detects one that is
    never found, because this visit recorded the rewritten file's evidence
    beside the old bytes; a heal walk's census counts the file as examined
    and must leave it as it was, too."""
    store = "conv" if visit == "conv" else "cache"
    codex.login("acct-a")
    size = _write_rollout(codex.rollout, _records(3, input_tokens=60))
    _codex_visit(codex, store)
    before = codex.rollout.stat()
    kept = _codex_evidence_row(codex, store)

    def rewrite():
        assert _write_rollout(
            codex.rollout, _records(3, input_tokens=70)) == size
        os.utime(codex.rollout, ns=(before.st_atime_ns, before.st_mtime_ns))

    def tokens():
        if store == "conv":
            return ["70" if '"input_tokens":70' in row[0].replace(" ", "")
                    else "60" for row in codex.query(
                        "SELECT payload_json FROM codex_conversation_events "
                        "WHERE payload_json LIKE '%last_token_usage%'", "conv")]
        return [str(row[0]) for row in codex.query(
            "SELECT input_tokens FROM codex_session_entries")]

    with monkeypatch.context() as patch:
        ran = _codex_after_selection(codex, patch, lambda: _until_ctime_moves(
            codex.rollout, before, rewrite))
        if visit == "heal":
            conn = codex.ns["open_cache_db"]()
            try:
                stats = codex.ns["sync_codex_cache"](conn, _ingest_limit=1)
            finally:
                conn.close()
            assert stats.heal_examined == {str(codex.rollout)}
        else:
            _codex_visit(codex, store)
        assert ran
    assert _codex_evidence_row(codex, store) == kept
    assert set(tokens()) == {"60"}
    _codex_visit(codex, store)
    assert tokens() == ["70"] * 3


def test_codex_ticket_of_a_rewrite_after_the_selection_stays_due(
        codex, monkeypatch, tmp_path):
    """#1218. Guards the reason a finished rollout may be compared on its
    selection's stat: a writer that rewrites the file after it also leaves a
    ticket after the pass's cutoff. Detects a targeted pass that takes that
    ticket with it, so the rewrite waits for the next exhaustive walk."""
    import _lib_ingest_frontier as frontier

    codex.login("acct-a")
    size = _write_rollout(codex.rollout, _records(3, input_tokens=60))
    codex.sync()
    app_dir = tmp_path / "frontier"
    state = frontier.DashboardIngestFrontier(app_dir)
    roots = frontier.codex_frontier_roots(codex.ns["_codex_home_roots"]())
    before = codex.rollout.stat()

    def rewrite():
        assert _write_rollout(
            codex.rollout, _records(3, input_tokens=70)) == size
        os.utime(codex.rollout, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert frontier.record_activity(app_dir, "codex", str(codex.rollout))

    conn = codex.ns["open_cache_db"]()
    try:
        assert state.seed_provider("codex", conn, roots=roots)
        assert frontier.record_activity(app_dir, "codex", str(codex.rollout))
        for expected in ("first", "second"):
            plan = state.plan_provider("codex", conn, roots=roots)
            assert plan.mode == "targeted", (expected, plan)
            assert {str(path) for path in plan.paths} == {str(codex.rollout)}
            if expected == "first":
                with monkeypatch.context() as patch:
                    ran = _codex_after_selection(
                        codex, patch,
                        lambda: _until_ctime_moves(
                            codex.rollout, before, rewrite), targeted=True)
                    stats = codex.ns["sync_codex_cache"](
                        conn, only_paths=set(plan.paths))
                assert ran
            else:
                stats = codex.ns["sync_codex_cache"](
                    conn, only_paths=set(plan.paths))
            # The second pass judges the rewrite (its reset is the drain's).
            assert stats.files_skipped_unchanged == (expected == "first")
            state.commit_provider(plan, conn, roots=roots)
    finally:
        conn.close()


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


def _session_files_order(conn):
    return [row[1] for row in conn.execute("PRAGMA table_info(session_files)")]


@pytest.mark.parametrize("store,fixture", [
    ("cache", "058_discovery_source_evidence"),
    ("cache", "061_claude_deferred_incarnation"),
    ("conversations", "conversations_014_discovery_source_evidence")])
def test_fresh_and_upgraded_stores_have_identical_definitions(
        tmp_path, monkeypatch, store, fixture):
    """Detects (F22): an upgrade path that misses an evidence column, the
    orphan table or an index a fresh install creates (or the reverse), so the
    two populations of installs read different schemas. #1193: both cache
    populations carry the deferral marker as the last ``session_files``
    column, so a fresh and an upgraded writer fence deferrals alike."""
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
        up_order = (_session_files_order(upgraded) if store == "cache"
                    else None)
    finally:
        upgraded.close()
    redirect_paths(ns, monkeypatch, tmp_path / "fresh")
    fresh_conn = opener()
    try:
        fresh = _shape(fresh_conn)
        fresh_order = (_session_files_order(fresh_conn) if store == "cache"
                       else None)
    finally:
        fresh_conn.close()
    assert up == fresh
    if store == "cache":
        assert up_order == fresh_order
        assert up_order[-1] == "deferred_incarnation"


# ── #1193: torn first read of an in-place rewrite ────────────────────────

def _padded(tag, out=40, pad=700) -> str:
    """A keyed record long enough on its own to outgrow two old lines."""
    return _assistant(f"m{tag}", f"r{tag}", out=out, uuid="u-" + "p" * pad)


def _unkeyed(width=None) -> str:
    """An unkeyed record, padded to exactly ``width`` bytes when given."""
    line = _assistant("mu", None, out=10, uuid="u-unkeyed")
    if width is not None:
        line = _assistant("mu", None, out=10,
                          uuid="u-unkeyed" + "q" * (width - len(line)))
        assert len(line.encode()) == width
    return line


def _parity_case(name):
    """``(old, tears, final, keyed, unkeyed)`` for one kickoff reproduction:
    the old lines, each still-torn observation, the completed lines, and the
    exact contents of the first completing sync (keyed and unkeyed physical
    rows with offsets)."""
    a, b = _tagged("a", 60), _tagged("b", 50)
    x, y = _tagged("x", 40), _tagged("y", 30)
    width = len(x.encode())
    if name == "torn_first_read":
        b2 = _tagged("b", 500)
        return ([a, b], [[x, _cut(b2)]], [x, b2],
                [("mb", "rb", 500, width), ("mx", "rx", 40, 0)], [])
    if name == "cursor_band":
        y3 = _tagged("y", 300)
        return ([a, b], [[x, _cut(y3)]], [x, y3],
                [("mx", "rx", 40, 0), ("my", "ry", 300, width)], [])
    if name == "unkeyed_copy":
        a1 = _assistant("ma", "ra", out=60)
        u = _unkeyed()
        wide = _assistant("mx", "rx", out=1000)
        return ([a1, u], [[wide, _cut(u)]], [wide, u],
                [("mx", "rx", 1000, 0)],
                [("mu", None, 10, len(a1.encode()))])
    if name == "repeated_tearing":
        z = _tagged("z", 2000)
        return ([a, b], [[x, y, _cut(z)[:-3]], [x, y, _cut(z)]], [x, y, z],
                [("mx", "rx", 40, 0), ("my", "ry", 30, width),
                 ("mz", "rz", 2000, 2 * width)], [])
    assert name == "torn_first_line"
    # The old incarnation is one line, so the long new first line claims
    # its only offset (#1172 keeps a row at an offset no line claims).
    long = _padded("x")
    return ([a], [[_cut(long)]], [long], [("mx", "rx", 40, 0)], [])


@pytest.mark.parametrize("name", [
    "torn_first_read", "cursor_band", "unkeyed_copy", "repeated_tearing",
    "torn_first_line"])
def test_claude_torn_rewrite_reaches_rebuild_parity(claude, name):
    """Detects (#1193 A1-A5, accuracy): a rewritten transcript read while
    its last line was still being written keeping the replaced usage (the
    torn first read, the cursor band), counting a shifted unkeyed record
    twice, or drifting under repeated tearing, once the line completes:
    the first completing sync must hold the exact contents, a second sync
    must change nothing, and the state must equal the rebuild's."""
    old, tears, final, keyed, unkeyed = _parity_case(name)
    claude.write(*old)
    claude.sync()
    for tear in tears:
        _grow(claude, *tear)
        claude.sync()
    _grow(claude, *final)
    claude.sync()
    physical = claude.physical()
    assert sorted(r for r in physical if r[0] and r[1]) == keyed
    assert sorted((r for r in physical if not (r[0] and r[1])),
                  key=repr) == unkeyed
    stats = claude.sync()
    assert stats.rows_changed == 0 and claude.physical() == physical
    assert _parity(claude)


def _named_state(world):
    return sorted(((pathlib.Path(r[0]).name,) + tuple(r[1:]) for r in
                   world.conn.execute(
                       "SELECT source_path, msg_id, req_id, output_tokens,"
                       " line_offset FROM session_entries")), key=repr)


def _run_rewrite(base, monkeypatch, files, torn=None):
    """Write each file's old lines and sync, optionally sync a torn version
    of ``a.jsonl`` (asserting it deferred), then complete every rewrite in
    place and sync twice. ``files`` maps a name to ``(old, final)``."""
    world = Claude(base, monkeypatch)
    try:
        for name, (old, _final) in files.items():
            (world.project / name).write_text("".join(old))
        world.sync()
        if torn is not None:
            size = world.src.stat().st_size
            world.write(*torn)
            assert world.src.stat().st_size >= size
            world.sync()
            assert _marker(world) is not None
        for name, (_old, final) in files.items():
            with open(world.project / name, "r+b") as fh:
                fh.write("".join(final).encode())
                fh.truncate()
        world.sync()
        world.sync()
        return _named_state(world)
    finally:
        world.conn.close()


@pytest.mark.parametrize("case", ["key_owned_elsewhere",
                                  "unkeyed_below_cutoff"])
def test_claude_torn_sequence_equals_the_direct_complete_rewrite(
        tmp_path, monkeypatch, case):
    """Detects (#1193 A5, R5): the deferral adding behaviour of its own on
    top of #1172's complete read in the two inherited cases: a key another
    file owns before the completion (#1172 A2/A5), and a displaced unkeyed
    row whose surviving copy shifts below the cutoff (#1172 R2). The torn
    sequence must end where the direct complete rewrite does."""
    base = pathlib.Path(os.path.realpath(tmp_path))
    if case == "key_owned_elsewhere":
        x, y = _tagged("x", 40), _tagged("y", 300)
        files = {"other.jsonl": ([y], [y]),
                 "a.jsonl": ([_tagged("a", 60), _tagged("b", 50)], [x, y])}
        torn = [x, _cut(y)]
    else:
        a = _assistant("ma", "ra", out=60)
        u = _unkeyed(len(a.encode()))
        wide = _assistant("mx", "rx", out=1000)
        files = {"a.jsonl": ([a, u], [u, wide])}
        torn = [u, _cut(wide)]
    torn_state = _run_rewrite(base / "torn", monkeypatch, files, torn)
    assert torn_state == _run_rewrite(base / "direct", monkeypatch, files)


def _a10_snapshot(claude):
    """Everything a deferring sync must leave unchanged (#1193 test 3)."""
    conn = claude.conn
    return {
        "rows": sorted(conn.execute(
            "SELECT id, msg_id, req_id, output_tokens, line_offset,"
            " account_key, attribution_decision_key, mutation_seq,"
            " mutation_min_ts FROM session_entries"), key=repr),
        "files": conn.execute(
            "SELECT path, size_bytes, mtime_ns, last_byte_offset,"
            " last_ingested_at, session_id, project_path, account_key,"
            " source_dev, source_ino, source_ctime_ns, prefix_sha256,"
            " prefix_offset FROM session_files").fetchall(),
        "decisions": sorted(conn.execute(
            "SELECT * FROM claude_cost_decisions"), key=repr),
        "generation": claude.generation(),
        "meta": sorted(conn.execute(
            "SELECT key, value FROM cache_meta WHERE key IN"
            " ('parse_health_claude', 'session_entries_mutation_seq')")),
    }


def test_claude_deferring_sync_commits_only_the_marker(claude, monkeypatch):
    """Detects (#1193 A6, A10): partial evidence reaching the store or the
    planner during a torn read: any row, journal decision, cursor,
    evidence, accounting generation, mutation stamp, identity backfill or
    parse-health count changed, or the displacement planner called. The
    marker must be the only change, recording the frozen stat and the
    retained cursor, and the path must not stay outstanding."""
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    claude.conn.execute(
        "UPDATE session_files SET session_id=NULL, project_path=NULL")
    claude.conn.commit()
    committed = claude.conn.execute(
        "SELECT size_bytes, mtime_ns, last_byte_offset, source_dev,"
        " source_ino, source_ctime_ns, prefix_sha256, prefix_offset"
        " FROM session_files WHERE path=?", (str(claude.src),)).fetchone()
    before = _a10_snapshot(claude)
    _grow(claude, _tagged("x", 40), "{not json\n", _cut(_tagged("b", 500)))
    frozen = claude.src.stat()
    real = claude.cache._plan_claude_displacements
    planned = []

    def spy(*args, **kwargs):
        planned.append(args[1])
        return real(*args, **kwargs)
    monkeypatch.setattr(claude.cache, "_plan_claude_displacements", spy)
    stats = claude.sync()
    assert planned == []
    assert _a10_snapshot(claude) == before
    store = claude.conn.execute(
        "SELECT value FROM cache_meta WHERE key='cache_incarnation_id'"
    ).fetchone()[0]
    assert json.loads(_marker(claude)) == {
        "v": 1, "store": store,
        "observed": [frozen.st_dev, frozen.st_ino, frozen.st_size,
                     frozen.st_mtime_ns, frozen.st_ctime_ns],
        "committed": list(committed)}
    assert str(claude.src) not in stats.outstanding_paths
    assert stats.files_deferred_incomplete == 1 and stats.files_failed == 0
    assert stats.files_raced == 0


@pytest.mark.parametrize("cut", ["line_boundary", "mid_line"])
def test_claude_walk_ending_at_eof_below_the_frozen_size_does_not_defer(
        claude, monkeypatch, cut):
    """Detects (#1193 4.1 item 4, V3-P2-1): a walk that reached EOF below the
    frozen size (the file shrank during the walk), after a complete line or
    inside an unterminated one whose end is below the frozen size, taken
    for a torn tail and deferred, or committed as if it were one snapshot
    of the file: the sync must keep ``main``'s handling of an unplanned
    read, which the next sync's truncation path repairs."""
    old = [_tagged("a", 60), _tagged("b", 50)]
    claude.write(*old)
    claude.sync()
    old_size = claude.src.stat().st_size
    x = _tagged("x", 40)
    width = len(x.encode())
    _grow(claude, x, _cut(_tagged("b", 500)))
    keep = width + (10 if cut == "mid_line" else 0)
    real = claude.cache._BoundedReader.__init__
    fired = []

    def shrink(self, fh, limit):
        real(self, fh, limit)
        if not fired:
            fired.append(True)
            os.truncate(claude.src, keep)
    monkeypatch.setattr(claude.cache._BoundedReader, "__init__", shrink)
    stats = claude.sync()
    assert fired
    assert _marker(claude) is None
    assert stats.files_deferred_incomplete == 0 and stats.files_failed == 0
    # ``main``'s unplanned torn read: the old rows keep counting (#1172
    # R3's occupied-offset miss), the cursor stops at the complete line and
    # the stored size stays the committed one.
    assert claude.physical() == [("ma", "ra", 60, 0), ("mb", "rb", 50, width)]
    assert claude.cursor() == (old_size, width)
    monkeypatch.setattr(claude.cache._BoundedReader, "__init__", real)
    claude.sync()
    assert claude.physical() == [("mx", "rx", 40, 0)]
    assert claude.cursor() == (keep, width)
    assert _parity(claude)


def _overwrite_first_line(claude, line: str, *, keep_mtime=None) -> None:
    """Overwrite the file's first line in place with ``line`` (equal width).
    Without ``keep_mtime`` the mtime moves deterministically; with it (the
    frozen stat) the mtime is put back, so only the ctime moves."""
    before = claude.src.stat()
    mtime = (keep_mtime.st_mtime_ns if keep_mtime is not None
             else before.st_mtime_ns + 10**9)

    def overwrite():
        with open(claude.src, "r+b") as fh:
            fh.write(line.encode())
        os.utime(claude.src, ns=(before.st_atime_ns, mtime))
    _until_ctime_moves(claude.src, before, overwrite)


def _inject_after_first_line(claude, monkeypatch, action):
    """Run ``action`` once, right after the walk's reader returns its first
    line (bytes already read). Returns the list that records it fired and
    a function that removes the injection."""
    real = claude.cache._DigestingReader.readline
    fired = []

    def readline(self):
        line = real(self)
        if not fired and line:
            fired.append(True)
            action()
        return line
    monkeypatch.setattr(claude.cache._DigestingReader, "readline", readline)
    return fired, lambda: monkeypatch.setattr(
        claude.cache._DigestingReader, "readline", real)


def _settled(claude):
    return (claude.physical(), claude.cursor(), claude.evidence(),
            _marker(claude))


@pytest.mark.parametrize("phase", ["torn", "completing"])
def test_claude_overwrite_of_read_bytes_during_the_walk_settles(
        claude, monkeypatch, phase):
    """Detects (#1193 spec 4.2, V3-P1-1): a #1193 read whose already-read
    bytes were overwritten in place while it walked committing anything (a
    deferral marker built on stale bytes, or a planned read retiring rows
    of a moved file), or staying outstanding, during a torn walk and during
    a marked file's completing walk; the next quiet syncs converge."""
    x, y = _tagged("x", 40), _tagged("y", 300)
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, x, _cut(y))
    if phase == "completing":
        claude.sync()
        assert _marker(claude) is not None
        _grow(claude, x, y)
    before = _settled(claude)
    fired, restore = _inject_after_first_line(
        claude, monkeypatch,
        lambda: _overwrite_first_line(claude, _tagged("w", 40)))
    stats = claude.sync()
    restore()
    assert fired
    assert _settled(claude) == before
    assert str(claude.src) not in stats.outstanding_paths
    assert stats.files_deferred_incomplete == 1 and stats.files_failed == 0
    claude.write(x, y)
    claude.sync()
    claude.sync()
    assert claude.physical() == [("mx", "rx", 40, 0),
                                 ("my", "ry", 300, len(x.encode()))]
    assert _parity(claude)


@pytest.mark.parametrize("phase", ["torn", "completing"])
def test_claude_ctime_only_change_during_the_walk_is_consistent(
        claude, monkeypatch, phase):
    """Detects (#1193 spec 4.2): a metadata-only change discarding a #1193
    read. Such a change may go unreported (the discovery producer drops an
    extended-attribute change; a mode or timestamp change is reported as
    ``inode_meta``), so nothing might retry the discarded read: the torn
    walk must still defer, and the completing walk commit, both through the
    ``os.pread`` re-hash that proves the read bytes unchanged."""
    x, y = _tagged("x", 40), _tagged("y", 300)
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, x, _cut(y))
    if phase == "completing":
        claude.sync()
        _grow(claude, x, y)
    frozen = claude.src.stat()
    real_consistent = claude.cache._claude_read_consistent
    checks = []

    def consistent(fd, st, final_offset, walk_digest):
        # Whether the check re-hashed through ``os.pread``: on a
        # filesystem whose ctime did not move it would take the stat-equal
        # branch and never exercise the re-hash.
        real_pread, preads = os.pread, []

        def pread(*args):
            preads.append(args)
            return real_pread(*args)
        monkeypatch.setattr(os, "pread", pread)
        try:
            ok = real_consistent(fd, st, final_offset, walk_digest)
        finally:
            monkeypatch.setattr(os, "pread", real_pread)
        checks.append((ok, bool(preads)))
        return ok
    monkeypatch.setattr(claude.cache, "_claude_read_consistent", consistent)

    def chmod():
        _until_ctime_moves(claude.src, frozen,
                           lambda: os.chmod(claude.src, 0o600))
    fired, _restore = _inject_after_first_line(claude, monkeypatch, chmod)
    stats = claude.sync()
    assert fired
    assert claude.src.stat().st_ctime_ns != frozen.st_ctime_ns
    assert checks == [(True, True)]
    if phase == "torn":
        assert _marker(claude) is not None
        assert stats.files_deferred_incomplete == 1
    else:
        size = claude.src.stat().st_size
        assert claude.cursor() == (size, size) and _marker(claude) is None
        assert claude.physical() == [("mx", "rx", 40, 0),
                                     ("my", "ry", 300, len(x.encode()))]


@pytest.mark.parametrize("phase", ["torn", "completing"])
def test_claude_overwrite_with_restored_mtime_fails_the_rehash(
        claude, monkeypatch, phase):
    """Detects (#1193 spec 4.2, ruling 3): a ctime-only stat change accepted
    on a re-hash of the reader's buffered bytes, which still hold the bytes
    the walk saw, so an overwrite of already-read bytes with the mtime put
    back is committed as a consistent read; the re-hash must ``pread``."""
    x, y = _tagged("x", 40), _tagged("y", 300)
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, x, _cut(y))
    if phase == "completing":
        claude.sync()
        _grow(claude, x, y)
    frozen = claude.src.stat()
    before = _settled(claude)
    fired, _restore = _inject_after_first_line(
        claude, monkeypatch,
        lambda: _overwrite_first_line(claude, _tagged("w", 40),
                                      keep_mtime=frozen))
    stats = claude.sync()
    assert fired
    after = claude.src.stat()
    assert (after.st_size, after.st_mtime_ns) == (
        frozen.st_size, frozen.st_mtime_ns)
    assert after.st_ctime_ns != frozen.st_ctime_ns
    assert _settled(claude) == before
    assert stats.files_deferred_incomplete == 1
    # #876: a five-hour close must tell this unread change from a deferral.
    assert stats.files_raced == 1


def test_claude_rewrite_before_the_resolver_hash_admits_nothing_stale(
        tmp_path, monkeypatch):
    """Detects (#1193 spec 4.4, V1): the first verification's interleaving.
    A deferred file is restored to its committed prefix and grown
    (``A@0,B@L,C…``) and then, before the planner's own resolver hash,
    rewritten to ``X@0,W@L,Z…`` at the same size: a planner acting on the
    restored prefix admits ``B`` from bytes that are gone. Nothing stale may
    be admitted, and after ``Z`` completes the state equals the direct
    complete rewrite."""
    base = pathlib.Path(os.path.realpath(tmp_path))
    a, b, c = _tagged("a", 10), _tagged("b", 10), _tagged("c", 500)
    x, w, z = _tagged("x", 10), _tagged("w", 10), _tagged("z", 500)
    claude = Claude(base / "torn", monkeypatch)
    try:
        claude.write(a)
        claude.sync()
        committed = (claude.physical(), claude.cursor())
        _grow(claude, x, _cut(_tagged("y", 500)))
        claude.sync()
        assert _marker(claude) is not None
        _grow(claude, a, b, _cut(c))
        real = claude.cache._resolve_claude_incarnation
        fired = []

        def resolve(*args, **kwargs):
            if not fired:
                fired.append(True)
                claude.write(x, w, _cut(z))
            return real(*args, **kwargs)
        monkeypatch.setattr(claude.cache, "_resolve_claude_incarnation",
                            resolve)
        claude.sync()
        monkeypatch.setattr(claude.cache, "_resolve_claude_incarnation", real)
        assert fired
        assert (claude.physical(), claude.cursor()) == committed
        claude.write(x, w, z)
        claude.sync()
        claude.sync()
        torn_state = _named_state(claude)
    finally:
        claude.conn.close()
    direct = _run_rewrite(base / "direct", monkeypatch,
                          {"a.jsonl": ([a], [x, w, z])})
    assert torn_state == direct


def _sorted_walk(claude, monkeypatch) -> None:
    real = claude.cache._iter_claude_jsonl_files
    monkeypatch.setattr(claude.cache, "_iter_claude_jsonl_files",
                        lambda report=None: iter(sorted(real(report))))


def test_claude_marker_write_settles_with_its_batch(claude, monkeypatch):
    """Detects (#1193 spec 4.2, 4.5): a marker-only write that does not
    count against the batch's file bound (a deferral sharing a commit it
    was never admitted to), or a deferral published before its batch
    commits: each of the two files must commit in a batch of its own, the
    marker settle (counted, not outstanding) and the append process."""
    other = claude.project / "b.jsonl"
    other.write_text(_tagged("o", 10))
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, _tagged("x", 40), _cut(_tagged("y", 300)))
    with open(other, "a") as fh:
        fh.write(_tagged("p", 10))
    _sorted_walk(claude, monkeypatch)
    monkeypatch.setattr(claude.cache, "CLAUDE_ACCOUNTING_BATCH_FILES", 1)
    real = claude.cache._cache_storm_test_pause
    batches = []

    def precommit(point):
        if point == "claude_precommit":
            marked = _marker(claude) is not None
            appended = claude.conn.execute(
                "SELECT COUNT(*) FROM session_entries WHERE msg_id='mp'"
            ).fetchone()[0] == 1
            batches.append((marked, appended))
        return real(point)
    monkeypatch.setattr(claude.cache, "_cache_storm_test_pause", precommit)
    stats = claude.sync()
    assert batches == [(True, False), (True, True)]
    assert stats.files_deferred_incomplete == 1
    assert stats.files_processed == 1 and stats.files_failed == 0
    assert stats.outstanding_paths == frozenset()


def test_claude_marker_in_a_mixed_batch_settles_at_its_commit(
        claude, monkeypatch):
    """Detects (#1193 test 8, spec 4.2): a deferral published when its file
    is released rather than when its batch commits, so a marker sharing a
    batch with an ordinary append counts as settled and leaves the
    outstanding set before anything is durable. With both files in one
    batch, the pre-commit point must see the counter at 0 and the marked
    path still outstanding; after the commit the counter is 1 and the path
    has left the outstanding set."""
    other = claude.project / "b.jsonl"
    other.write_text(_tagged("o", 10))
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, _tagged("x", 40), _cut(_tagged("y", 300)))
    with open(other, "a") as fh:
        fh.write(_tagged("p", 10))
    real = claude.cache._cache_storm_test_pause
    seen = []

    def precommit(point):
        if point == "claude_precommit":
            # The batch's own state, read from the committing closure.
            frame = sys._getframe(1).f_locals
            seen.append((
                frame["stats"].files_deferred_incomplete,
                str(claude.src) in frame["outstanding_reads"],
                _marker(claude) is not None,
                claude.conn.execute(
                    "SELECT COUNT(*) FROM session_entries WHERE msg_id='mp'"
                ).fetchone()[0]))
        return real(point)
    monkeypatch.setattr(claude.cache, "_cache_storm_test_pause", precommit)
    stats = claude.sync()
    assert seen == [(0, True, True, 1)]
    assert stats.files_deferred_incomplete == 1
    assert stats.files_processed == 1 and stats.files_failed == 0
    assert str(claude.src) not in stats.outstanding_paths


def test_claude_lost_marker_commit_fails_the_file(claude, monkeypatch):
    """Detects (#1193 spec 4.2): a marker whose batch COMMIT failed counted
    as a settled deferral, so a path with nothing durable leaves the
    outstanding set and the walk certifies; it must fail once, stay
    outstanding and leave the walk uncertified."""
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, _tagged("x", 40), _cut(_tagged("y", 300)))

    def commit_fails(point):
        if point == "claude_precommit":
            raise sqlite3.OperationalError("simulated commit failure")
    monkeypatch.setattr(claude.cache, "_cache_storm_test_pause", commit_fails)
    stats = claude.sync()
    assert stats.files_failed == 1 and stats.files_deferred_incomplete == 0
    assert str(claude.src) in stats.outstanding_paths
    assert not stats.full_walk_complete
    assert _marker(claude) is None


def test_claude_marker_lost_to_the_exceptional_cleanup_fails_the_file(
        claude, monkeypatch):
    """Detects (#1193 spec 4.2): the exceptional cleanup (an unexpected
    error after the batch's transaction is gone) dropping a released marker
    without counting it, so the deferred path is neither failed nor kept
    outstanding."""
    other = claude.project / "b.jsonl"
    other.write_text(_tagged("o", 10))
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, _tagged("x", 40), _cut(_tagged("y", 300)))
    with open(other, "a") as fh:
        fh.write(_tagged("p", 10))
    other_ino = other.stat().st_ino
    _sorted_walk(claude, monkeypatch)
    real = claude.cache._claude_evidence_matches

    def matches(ev, st, size, prev):
        if st.st_ino == other_ino:
            claude.conn.rollback()
            raise RuntimeError("simulated failure")
        return real(ev, st, size, prev)
    monkeypatch.setattr(claude.cache, "_claude_evidence_matches", matches)
    made = []

    class Stats(claude.cache.IngestStats):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)
    monkeypatch.setattr(claude.cache, "IngestStats", Stats)
    with pytest.raises(RuntimeError, match="simulated failure"):
        claude.sync()
    assert made[0].files_failed == 1
    assert made[0].files_deferred_incomplete == 0
    assert str(claude.src) in made[0].outstanding_paths
    assert _marker(claude) is None


def test_claude_torn_rewrite_without_the_column_is_unchanged(claude):
    """Detects (#1193 spec 4.6): a store without the marker column (a
    skipped 061) failing a statement that names it, or deferring: the torn
    re-read must commit base's write as before #1193, the completion and
    the truncation reset must run, and the column must not appear."""
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    claude.conn.execute(
        "ALTER TABLE session_files DROP COLUMN deferred_incarnation")
    claude.conn.commit()
    x = _tagged("x", 40)
    width = len(x.encode())
    _grow(claude, x, _cut(_tagged("y", 300)))
    stats = claude.sync()
    assert stats.files_failed == 0 and stats.files_deferred_incomplete == 0
    assert claude.cursor() == (claude.src.stat().st_size, width)
    # Base's re-walk statement drops the record at the occupied offset.
    assert claude.physical() == [("ma", "ra", 60, 0), ("mb", "rb", 50, width)]
    claude.write(x, _tagged("y", 300))
    assert claude.sync().files_failed == 0
    claude.write(x)
    assert claude.sync().files_failed == 0
    assert claude.physical() == [("mx", "rx", 40, 0)]
    columns = {r[1] for r in claude.conn.execute(
        "PRAGMA table_info(session_files)")}
    assert "deferred_incarnation" not in columns


def test_claude_unverified_torn_rewrite_is_skipped_then_converges(
        claude, monkeypatch):
    """Detects (#1193 spec 4.1): a transient prefix-hash failure (proof
    ``unverified``) becoming a durable deferral, or committing the torn
    read: it must take the replaced skip with no marker and stay
    outstanding, then defer and converge once the prefix reads again."""
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    before = (claude.physical(), claude.cursor(), claude.evidence())
    x, y = _tagged("x", 40), _tagged("y", 300)
    _grow(claude, x, _cut(y))
    real = claude.cache._claude_prefix_hash
    monkeypatch.setattr(claude.cache, "_claude_prefix_hash",
                        lambda *args, **kwargs: None)
    stats = claude.sync()
    monkeypatch.setattr(claude.cache, "_claude_prefix_hash", real)
    assert (claude.physical(), claude.cursor(), claude.evidence()) == before
    assert _marker(claude) is None
    assert stats.files_skipped_replaced == 1
    assert str(claude.src) in stats.outstanding_paths
    claude.sync()
    assert _marker(claude) is not None
    _grow(claude, x, y)
    claude.sync()
    assert claude.physical() == [("mx", "rx", 40, 0),
                                 ("my", "ry", 300, len(x.encode()))]
    assert _parity(claude)


def test_claude_identity_proven_torn_rewrite_with_a_null_digest_defers(
        claude):
    """Detects (#1193 spec 4.1, ruling 6): partial committed evidence (a
    NULL prefix digest) with an inode-proven replacement read as
    unverified, or its torn read committed: it must defer with the NULLs
    in the marker's committed tuple, defer again on a later still-torn
    observation, and converge once the line completes."""
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    claude.conn.execute(
        "UPDATE session_files SET prefix_sha256 = NULL, prefix_offset = NULL")
    claude.conn.commit()
    before = (claude.physical(), claude.cursor())
    x, y = _tagged("x", 40), _padded("y", out=300)
    claude.write(x, _cut(y)[:-4], replace=True)
    assert claude.src.stat().st_size >= before[1][0]
    claude.sync()
    marker = json.loads(_marker(claude))
    assert marker["committed"][6:] == [None, None]
    assert (claude.physical(), claude.cursor()) == before
    claude.write(x, _cut(y))
    claude.sync()
    assert _marker(claude) is not None
    assert (claude.physical(), claude.cursor()) == before
    claude.write(x, y)
    claude.sync()
    assert claude.physical() == [("mx", "rx", 40, 0),
                                 ("my", "ry", 300, len(x.encode()))]
    assert _parity(claude)


# ── #1193 T3: the pre-pass over settled deferrals ─────────────────────────

def _deferred(claude, y_out=300):
    """Commit ``ma, mb``, then defer a torn in-place rewrite ``mx`` + a cut
    ``my``. Returns ``(x, y)``, the rewrite's complete lines."""
    x, y = _tagged("x", 40), _tagged("y", y_out)
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, x, _cut(y))
    claude.sync()
    assert _marker(claude) is not None
    return x, y


def _observed(st) -> list:
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _mutation_seq(claude):
    return claude.conn.execute(
        "SELECT value FROM cache_meta WHERE key='session_entries_mutation_seq'"
    ).fetchone()


def _work_spies(claude, monkeypatch) -> dict:
    """Count the work a settled deferral must not do (#1193 tests 4, 5):
    parses, resolver calls, attribution replays, identity captures (the
    sync's initial guard is one per sync; a closing capture adds one),
    opens of the source and every ``os.pread`` as ``(offset, length)``."""
    import builtins
    cache, src = claude.cache, str(claude.src)
    seen = {"parse": 0, "resolve": 0, "replay": 0, "identity": 0,
            "opens": 0, "preads": []}

    def counting(key, real):
        def wrapper(*args, **kwargs):
            seen[key] += 1
            return real(*args, **kwargs)
        return wrapper
    monkeypatch.setattr(cache, "_iter_sync_entries",
                        counting("parse", cache._iter_sync_entries))
    monkeypatch.setattr(cache, "_resolve_claude_incarnation",
                        counting("resolve", cache._resolve_claude_incarnation))
    attr = cache._claude_attribution()
    monkeypatch.setattr(attr, "rehydrate_claude_attribution", counting(
        "replay", attr.rehydrate_claude_attribution))
    core = sys.modules["_cctally_core"]
    monkeypatch.setattr(core, "_resolve_active_claude_identity", counting(
        "identity", core._resolve_active_claude_identity))
    real_os_open, real_open, real_pread = os.open, builtins.open, os.pread

    def os_open(path, *args, **kwargs):
        if os.fspath(path) == src:
            seen["opens"] += 1
        return real_os_open(path, *args, **kwargs)

    def py_open(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and os.fspath(file) == src:
            seen["opens"] += 1
        return real_open(file, *args, **kwargs)

    def pread(fd, length, offset):
        data = real_pread(fd, length, offset)
        seen["preads"].append((offset, len(data)))
        return data
    monkeypatch.setattr(os, "open", os_open)
    monkeypatch.setattr(cache, "open", py_open, raising=False)
    monkeypatch.setattr(os, "pread", pread)
    return seen


def _reset_spies(seen) -> None:
    for key in seen:
        seen[key] = [] if key == "preads" else 0


@pytest.mark.parametrize("mode", ["full", "targeted"])
def test_claude_settled_deferral_is_an_exact_hit_with_no_work(
        claude, monkeypatch, mode):
    """Detects (#1193 test 4, A7, A9; machine safety): a settled deferral
    re-read, re-hashed or replayed on every hook tick or report while its
    file is unchanged. With a real marker and the old cursor retained, an
    unchanged sync must open no file, call no resolver, parse nothing, run
    no attribution replay or closing capture, move no mutation stamp, keep
    the path out of the outstanding set and still certify (the full walk's
    marker, a clean targeted sync)."""
    _deferred(claude)
    before = (_marker(claude), claude.physical(), claude.cursor(),
              _mutation_seq(claude))
    seen = _work_spies(claude, monkeypatch)
    for n in (1, 2):
        stats = claude.sync(mode)
        assert stats.files_deferred_incomplete == 1
        assert stats.files_skipped_unchanged == 0 and stats.files_failed == 0
        assert str(claude.src) not in stats.outstanding_paths
        if mode == "full":
            assert stats.full_walk_complete
        else:
            assert stats.targeted_clean
        assert (seen["parse"], seen["resolve"], seen["replay"],
                seen["opens"], seen["preads"]) == (0, 0, 0, 0, [])
        assert seen["identity"] == n
    assert (_marker(claude), claude.physical(), claude.cursor(),
            _mutation_seq(claude)) == before


def test_claude_growing_tear_refreshes_the_marker_without_parsing(
        claude, monkeypatch):
    """Detects (#1193 test 5(a), A7; machine safety): a still-torn rewrite
    that keeps growing re-parsed in full (or replayed) on every changed
    observation. Each one must parse nothing, read at most the committed
    prefix and the last byte, start no attribution and refresh the marker
    to its frozen stat; the completing observation then does one whole-file
    read that reaches parity."""
    x, y = _tagged("x", 40), _padded("y", out=300, pad=3000)
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    prefix = claude.evidence()[3]
    torn = _cut(y)
    _grow(claude, x, torn[:len(torn) // 4])
    claude.sync()
    committed = json.loads(_marker(claude))["committed"]
    before = (claude.physical(), claude.cursor())
    seen = _work_spies(claude, monkeypatch)
    for k in (len(torn) // 2, 3 * len(torn) // 4, len(torn)):
        _grow(claude, x, torn[:k])
        frozen = claude.src.stat()
        _reset_spies(seen)
        stats = claude.sync()
        assert (seen["parse"], seen["resolve"], seen["replay"]) == (0, 0, 0)
        assert sum(n for _off, n in seen["preads"]) <= prefix + 1
        marker = json.loads(_marker(claude))
        assert marker["observed"] == _observed(frozen)
        assert marker["committed"] == committed
        assert stats.files_deferred_incomplete == 1
        assert str(claude.src) not in stats.outstanding_paths
        assert (claude.physical(), claude.cursor()) == before
    _grow(claude, x, y)
    _reset_spies(seen)
    claude.sync()
    assert seen["parse"] == 1
    assert _marker(claude) is None
    assert claude.physical() == [("mx", "rx", 40, 0),
                                 ("my", "ry", 300, len(x.encode()))]
    assert _parity(claude)


def test_claude_restored_prefix_after_a_deferral_admits_the_append(claude):
    """Detects (#1193 test 5(b), the design-thread reversal; accuracy): a
    deferred file whose committed prefix comes back (``A``, then ``X Y…``,
    then same-inode ``A B C…``) kept settled or re-read as a new
    incarnation, so ``B`` is never admitted: the matching prefix must be
    reclassified and ``B`` read as an append."""
    a, b, c = _tagged("a", 10), _tagged("b", 10), _tagged("c", 500)
    claude.write(a)
    claude.sync()
    ino = claude.src.stat().st_ino
    _grow(claude, _tagged("x", 10), _cut(_tagged("y", 500)))
    claude.sync()
    assert _marker(claude) is not None
    _grow(claude, a, b, _cut(c))
    assert claude.src.stat().st_ino == ino
    claude.sync()
    width = len(a.encode())
    assert claude.physical() == [("ma", "ra", 10, 0), ("mb", "rb", 10, width)]
    assert _marker(claude) is None
    claude.write(a, b, c)
    claude.sync()
    assert claude.physical() == [("ma", "ra", 10, 0), ("mb", "rb", 10, width),
                                 ("mc", "rc", 500, 2 * width)]
    assert _parity(claude)


def _miss_committed(claude):
    claude.conn.execute("UPDATE session_files SET mtime_ns = mtime_ns + 1")


def _miss_malformed(claude):
    claude.conn.execute(
        "UPDATE session_files SET deferred_incarnation = '{\"v\":1'")


def _miss_version(claude):
    marker = json.loads(_marker(claude))
    marker["v"] = 2
    claude.conn.execute(
        "UPDATE session_files SET deferred_incarnation = ?",
        (json.dumps(marker, separators=(",", ":"), sort_keys=True),))


def _miss_store(claude):
    """An actual version-ahead recovery: the heal trims the head migration
    and the reopened store rotates its incarnation id."""
    claude.conn.commit()
    claude.conn.close()
    db = sys.modules["_cctally_db"]
    registry = list(db._CACHE_MIGRATIONS)
    assert registry[-1].name == "063_codex_capture_exceptions"
    conn = sqlite3.connect(sys.modules["_cctally_core"].CACHE_DB_PATH)
    try:
        before = conn.execute("SELECT value FROM cache_meta WHERE key ="
                              " 'cache_incarnation_id'").fetchone()
        db._recover_version_ahead(conn, registry[:-1], "cache.db")
    finally:
        conn.close()
    claude.conn = claude.ns["open_cache_db"]()
    after = claude.conn.execute("SELECT value FROM cache_meta WHERE key ="
                                " 'cache_incarnation_id'").fetchone()
    assert after != before


@pytest.mark.parametrize("fence", [_miss_committed, _miss_malformed,
                                   _miss_version, _miss_store],
                         ids=["committed_tuple", "malformed", "version",
                              "store_rotated"])
def test_claude_invalid_marker_is_a_miss(claude, monkeypatch, fence):
    """Detects (#1193 test 6, spec 4.3 fences; accuracy): a marker whose
    committed tuple changed (an older binary committed a cursor), a
    malformed or ``v != 1`` marker, or one from before a version-ahead
    recovery taken as a settled deferral, so the file is skipped against a
    state the marker no longer describes. Each must be a miss: the file is
    read as on ``main`` (here re-deferred with a fresh valid marker)."""
    _deferred(claude)
    fence(claude)
    claude.conn.commit()
    stale = _marker(claude)
    seen = _work_spies(claude, monkeypatch)
    stats = claude.sync()
    assert seen["parse"] == 1
    assert stats.files_deferred_incomplete == 1
    assert _marker(claude) != stale
    fresh = json.loads(_marker(claude))
    store = claude.conn.execute("SELECT value FROM cache_meta WHERE key ="
                                " 'cache_incarnation_id'").fetchone()[0]
    assert fresh["store"] == store
    assert fresh["committed"] == list(claude.conn.execute(
        "SELECT size_bytes, mtime_ns, last_byte_offset, source_dev,"
        " source_ino, source_ctime_ns, prefix_sha256, prefix_offset"
        " FROM session_files WHERE path=?", (str(claude.src),)).fetchone())
    assert fresh["observed"] == _observed(claude.src.stat())


def test_claude_null_digest_same_inode_marker_is_reclassified(
        claude, monkeypatch):
    """Detects (#1193 ruling 1; accuracy): a marked file whose committed
    prefix digest is NULL and whose inode is unchanged refreshed as if
    proven, so it stays settled with no proof of a new incarnation: it must
    be reclassified and planned exactly as on ``main`` (a NULL-evidence
    append that commits its cursor and clears the marker)."""
    _deferred(claude)
    claude.conn.execute(
        "UPDATE session_files SET prefix_sha256 = NULL, prefix_offset = NULL")
    marker = json.loads(_marker(claude))
    marker["committed"][6:] = [None, None]
    claude.conn.execute(
        "UPDATE session_files SET deferred_incarnation = ?",
        (json.dumps(marker, separators=(",", ":"), sort_keys=True),))
    claude.conn.commit()
    with open(claude.src, "ab") as fh:
        fh.write(b"  ")
    seen = _work_spies(claude, monkeypatch)
    claude.sync()
    assert seen["parse"] == 1
    assert _marker(claude) is None
    assert claude.cursor()[0] == claude.src.stat().st_size


def test_claude_ctime_only_change_of_a_torn_deferral_refreshes(
        claude, monkeypatch):
    """Detects (#1193 test 6; machine safety, accuracy): a ctime-only change
    of a still-torn deferred file taken for an exact hit (its marker would
    then never describe the file again) or re-parsed: it must refresh the
    marker to the new frozen stat through one descriptor, without a parse
    or an attribution replay."""
    _deferred(claude)
    before = claude.src.stat()
    _until_ctime_moves(claude.src, before,
                       lambda: os.chmod(claude.src, 0o600))
    frozen = claude.src.stat()
    assert _observed(frozen) != json.loads(_marker(claude))["observed"]
    seen = _work_spies(claude, monkeypatch)
    stats = claude.sync()
    assert (seen["parse"], seen["replay"]) == (0, 0)
    assert seen["opens"] == 1
    assert json.loads(_marker(claude))["observed"] == _observed(frozen)
    assert stats.files_deferred_incomplete == 1


@pytest.mark.parametrize("completion", ["same_size", "reopened"])
def test_claude_completion_of_a_deferral_is_read(claude, completion):
    """Detects (#1193 test 6; accuracy): a completion that keeps the torn
    size (only the last byte becomes a newline) or lands across a reopened
    connection taken for a settled deferral, so the completed rewrite is
    never read: it must be read, clear the marker and reach parity."""
    x, y = _tagged("x", 40), _tagged("y", 300)
    claude.write(_tagged("a", 60), _tagged("b", 50))
    claude.sync()
    _grow(claude, x, _cut(y) + (" " if completion == "same_size" else ""))
    claude.sync()
    assert _marker(claude) is not None
    if completion == "reopened":
        claude.conn.close()
        claude.conn = claude.ns["open_cache_db"]()
        assert claude.sync().files_deferred_incomplete == 1
    before = claude.src.stat()
    _until_ctime_moves(claude.src, before, lambda: claude.write(x, y))
    if completion == "same_size":
        assert claude.src.stat().st_size == before.st_size
    claude.sync()
    assert _marker(claude) is None
    assert claude.physical() == [("mx", "rx", 40, 0),
                                 ("my", "ry", 300, len(x.encode()))]
    assert _parity(claude)


@pytest.mark.parametrize("reset", ["marked_file_truncated",
                                   "sibling_truncated", "rebuild"])
def test_claude_resets_discard_every_deferral_classification(
        claude, monkeypatch, reset):
    """Detects (#1193 test 6, spec 4.4 reset precedence; accuracy): a
    classification made before the truncation escalation or the rebuild
    wipe (an exact hit, in the sibling and rebuild cases) surviving the
    reset, so the marked file is skipped after every committed row it was
    checked against is gone. Every file, the marked one and the sibling,
    must be re-ingested from the reset state, and the marker be gone."""
    other = claude.project / "b.jsonl"
    other.write_text(_tagged("o", 10) + _tagged("p", 10))
    _deferred(claude)
    if reset == "marked_file_truncated":
        claude.write(_tagged("x", 40))
        assert claude.src.stat().st_size < claude.cursor()[0]
    elif reset == "sibling_truncated":
        other.write_text(_tagged("o", 10))
    seen = _work_spies(claude, monkeypatch)
    if reset == "rebuild":
        claude.cache.sync_cache(claude.conn, rebuild=True)
    else:
        assert claude.sync().files_reset_truncated >= 1
    assert seen["parse"] == 2
    assert _marker(claude) is None
    assert sorted(r[0] for r in claude.physical()) == (
        ["mo", "mx"] if reset == "sibling_truncated" else ["mo", "mp", "mx"])
