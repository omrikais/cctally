"""A conversation store for tests that state rows and call a reading kernel.

    store = Transcripts(tmp_path)               # inside the `whole_store` fixture
    store.message(session_id="s1", uuid="u1", source_path="a.jsonl", ...)
    store.cost(source_path="a.jsonl", msg_id="m1", req_id="r1", ...)
    cq.get_conversation(store, "s1")

It stands where a kernel takes its reader. The rows become transcript files, by
`_transcript_seed`, and the product's own ingest reads them the first time that
a kernel asks for something, and again after more rows were stated.

`CodexStore()` is the counterpart for Codex. A test of Codex writes whole
rollouts, so it only syncs them and stands where a kernel takes its reader.
"""
from __future__ import annotations

import contextlib
import json
import pathlib
import shutil
import sqlite3
import threading

import pytest

import _cctally_core
import _lib_conversation as _claude
import _transcript_seed as seed
from conftest import load_script, redirect_paths


@pytest.fixture(scope="module")
def _loaded(tmp_path_factory):
    """One namespace and one new accounting store for the module's tests."""
    ns = load_script()
    root = tmp_path_factory.mktemp("transcript-store")
    with pytest.MonkeyPatch.context() as patch:
        redirect_paths(ns, patch, root)
        ns["open_cache_db"]().close()
        import _lib_transcript_kept as kept
        kept.open_kept(mode="rw").close()
        return ns, root / ".local" / "share" / "cctally"


@pytest.fixture
def new_store(_loaded, monkeypatch, tmp_path):
    """Make stores; a test may use several, one after the other."""
    ns, template = _loaded
    made = []

    def make() -> "Transcripts":
        for store in made:
            store.close()
        made.append(Transcripts(ns, template, monkeypatch,
                                tmp_path / f"store-{len(made)}"))
        return made[-1]

    yield make
    for store in made:
        # A test that failed inside a session leaves it behind.
        with contextlib.suppress(_cctally_core.QueryAuthorityViolation):
            store.close()


def guard_reads(patch) -> None:
    """Fail a read of an original while its thread has a store session open."""
    import _cctally_store_access as access
    import _lib_transcript_sources as sources
    here = threading.local()
    session = access._session

    @contextlib.contextmanager
    def counted(*args, **kwargs):
        with session(*args, **kwargs) as opened:
            here.count = getattr(here, "count", 0) + 1
            try:
                yield opened
            finally:
                here.count -= 1

    def check():
        assert not getattr(here, "count", 0), (
            "an original is read while a store session is open")

    patch.setattr(access, "_session", counted)
    patch.setattr(sources, "_before_reading", check)


def store_in(ns, monkeypatch, root: pathlib.Path) -> "Transcripts":
    """A store in the data folder that `redirect_paths` gave this test, for a
    test that asks the product itself: call `publish` after the rows."""
    return Transcripts(ns, None, monkeypatch, root)


_make = None


@pytest.fixture(autouse=True)
def stores(new_store):
    """For a module that imports it: `store_conn()` makes a store for the test,
    and no assembled conversation of another test is remembered."""
    import _lib_conversation_query
    global _make
    _make = new_store
    _lib_conversation_query._assemble_memo_clear()
    yield
    _make = None


def store_conn() -> "Transcripts":
    return _make()


def store_msg(store: "Transcripts", **row) -> None:
    store.message(**row)


def store_entry(store: "Transcripts", **row) -> None:
    store.cost(**row)


def natural(row: dict) -> dict:
    """The row in terms of what its record holds. A test may state what the
    parser derives from a tool's input (`preview`, `subagent_type`), or only the
    words that a search finds in a tool or a thought; the input follows from
    them. What contradicts the parser is refused by the seed."""
    row = dict(row)
    blocks = row.pop("blocks_json", None)
    blocks = json.loads(blocks) if isinstance(blocks, str) else blocks
    text = row.get("text") or ""
    blocks = [_natural_block(block) for block in blocks or ()]
    if text and row.get("entry_type") != "tool_result" and not any(
            block["kind"] == "text" for block in blocks):
        blocks.insert(0, {"kind": "text", "text": text})
    if row.get("entry_type") == "tool_result" and any(
            block["kind"] == "tool_result" for block in blocks):
        row["text"] = ""        # a result's words are found as a tool's
    known = _claude._derive_search_columns(blocks)[0]
    words = row.pop("search_tool", None)
    if words and words not in known:
        blocks.append({"kind": "tool_use", "name": "Bash", "input": {
            "command": words}, "id": f"toolu-{row.get('uuid')}"})
    words = row.pop("search_thinking", None)
    if words:
        blocks.append({"kind": "thinking", "text": words})
    return {**row, "blocks_json": blocks}


def _natural_block(block: dict) -> dict:
    if block.get("kind") == "tool_result" and not block.get("subagent_meta"):
        return {key: value for key, value in block.items()
                if key != "subagent_meta"}
    if block.get("kind") != "tool_use":
        return block
    derived = ("preview", "input_summary", "input_truncated", "subagent_type")
    given = dict(block.get("input") or {})
    if "input" not in block:
        with contextlib.suppress(ValueError):
            given = json.loads(block.get("input_summary") or "{}")
        if block.get("subagent_type"):
            given["subagent_type"] = block["subagent_type"]
        if block.get("preview"):
            field = _claude._PREVIEW_FIELDS.get(block.get("name"), "command")
            given.setdefault(field, block["preview"])
    return {**{key: value for key, value in block.items()
               if key not in derived}, "input": given}


class _Read:
    """What stands where a kernel takes its reader."""
    provider: str
    account: str | None = None
    _made = None

    def publish(self):
        """Let the owner read what is new."""
        return self

    def scoped(self, account: str | None):
        """Read as one account from here on."""
        self.close()
        self.account = account
        return self

    @property
    def reader(self):
        """A reader over everything that was stated so far."""
        self.publish()
        if self._made is None:
            self._made = self.open_reader()
        return self._made

    def open_reader(self, **options):
        import _lib_transcript_reader
        return _lib_transcript_reader.open_reader(
            self.provider, **{"account": self.account, **options})

    @contextlib.contextmanager
    def watched(self, attach):
        """Give `attach` the connection of every store session that begins."""
        self.close()
        reader, begin = self.reader, self.reader._open

        def watching():
            conn = begin()
            attach(conn)
            return conn

        reader._open = watching
        try:
            yield
        finally:
            self.close()

    def close(self) -> None:
        if self._made is not None:
            self._made.end_unit()
            self._made = None

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.reader, name)


class CodexStore(_Read):
    """The rollouts of `CODEX_HOME`, once `sync` has read them."""
    provider = "codex"

    def sync(self, **options):
        """What the product does for new rollouts: accounting, then the index."""
        import _cctally_cache
        self.close()
        conn = _cctally_cache.open_cache_db()
        try:
            stats = _cctally_cache.sync_codex_cache(conn, **options)
        finally:
            conn.close()
        seed.index_transcripts("codex")
        return stats

    def write(self, sql: str, parameters=()) -> None:
        """Change the accounting store, as another writer does."""
        import _cctally_cache
        self.close()
        conn = _cctally_cache.open_cache_db()
        try:
            conn.execute(sql, parameters)
            conn.commit()
        finally:
            conn.close()

    def write_index(self, sql: str, parameters=()) -> None:
        """Change the published index, for a size that no test can write as
        files."""
        import _lib_transcript_store
        self.close()
        conn = sqlite3.connect(
            _lib_transcript_store.serving_index("codex").path)
        try:
            conn.executemany(sql, parameters)
            conn.commit()
        finally:
            conn.close()


class Transcripts(_Read):
    """See the module text."""
    provider = "claude"

    def __init__(self, ns, template, monkeypatch, root: pathlib.Path):
        self.ns = ns
        self.root = root
        self.projects = root / "claude" / "projects"
        self._patch = monkeypatch
        self._files: dict[str, list] = {}
        self._costs: list[tuple] = []
        self._accounts: dict[tuple[str, str], str | None] = {}
        self._dirty = True
        self.projects.mkdir(parents=True, exist_ok=True)
        self.data = root / ".local" / "share" / "cctally"
        self._enter()
        guard_reads(monkeypatch)
        if template is not None:
            shutil.copytree(template, self.data, dirs_exist_ok=True)
        # The rows name their own dates, so nothing is too old here.
        (self.data / "config.json").write_text(
            json.dumps({"conversation": {"retention_days": 0}}))
        if template is None:
            ns["open_cache_db"]().close()
            import _lib_transcript_kept
            _lib_transcript_kept.open_kept(mode="rw").close()

    def _enter(self) -> None:
        redirect_paths(self.ns, self._patch, self.root)
        self._patch.setenv("CLAUDE_CONFIG_DIR", str(self.root / "claude"))

    # --- what a test states ----------------------------------------------------

    def path(self, name: str) -> pathlib.Path:
        """Where the file is that the rows call `name`."""
        name = name.lstrip("/")
        return self.projects / (name if "/" in name else f"-p/{name}")

    def message(self, *, session_id: str, source_path: str = "a.jsonl",
                byte_offset: int | None = None, account_key=...,
                **row) -> None:
        """One row. `byte_offset` only says its place among the file's rows.
        `account_key` is the login that wrote it."""
        if account_key is not ...:
            self._accounts[
                str(self.path(source_path)), row["uuid"]] = account_key
        rows = self._files.setdefault(source_path, [])
        place = len(rows) if byte_offset is None else byte_offset
        stated = {key: value for key, value in row.items() if value is not None}
        if "ai_title" not in row:
            stated = natural(stated)
        rows.append((place, len(rows), {"session_id": session_id, **stated}))
        self._changed()

    def title(self, session_id: str, text: str,
              source_path: str = "a.jsonl") -> None:
        """What Claude Code named a session."""
        self.message(session_id=session_id, source_path=source_path,
                     ai_title=text)

    def raw(self, source_path: str, record, byte_offset=None) -> None:
        """A whole JSONL object, or text that is written as it is."""
        rows = self._files.setdefault(source_path, [])
        rows.append((len(rows) if byte_offset is None else byte_offset,
                     len(rows), {
            "raw" if isinstance(record, str) else "record": record}))
        self._changed()

    def record(self, *, session_id: str, uuid: str, content, kind="user",
               timestamp_utc="2026-06-01T00:00:00Z", source_path="a.jsonl",
               message=None, byte_offset=None, **fields) -> None:
        """A message whose content is given as Claude Code writes it, for what
        the parser changes: long texts, control characters, wrappers."""
        self.raw(source_path, {
            "type": kind, "uuid": uuid, "sessionId": session_id,
            "timestamp": timestamp_utc, **fields,
            "message": {"role": kind, "content": content, **(message or {})}},
            byte_offset)

    def notification(self, *, session_id: str, uuid: str, task_id: str,
                     result=None, status="completed", summary=None,
                     tool_use_id=None, timestamp_utc="2026-06-01T00:00:09Z",
                     source_path="a.jsonl", byte_offset=None) -> None:
        """What Claude Code writes when a background task ends."""
        parts = {"task-id": task_id, "tool-use-id": tool_use_id,
                 "status": status, "summary": summary, "result": result}
        prompt = "".join(f"<{name}>{value}</{name}>\n"
                         for name, value in parts.items() if value is not None)
        record = {"type": "attachment", "uuid": uuid, "sessionId": session_id,
                  "attachment": {
                      "type": "queued_command", "commandMode": "task-notification",
                      "prompt": f"<task-notification>\n{prompt}"
                                "</task-notification>"}}
        if timestamp_utc is not None:
            record["timestamp"] = timestamp_utc
        self.raw(source_path, record, byte_offset)

    def forget(self, source_path: str, count: int = 1) -> None:
        """Take the last rows back, as when a file was rewritten without them."""
        del self._files[source_path][-count:]
        self._changed()

    def cost(self, *, source_path: str, msg_id, req_id, model, inp=0, out=0,
             cc=0, cr=0, cost_usd_raw=None, speed=None, account_key=None,
             timestamp_utc="2026-06-01T00:00:00Z", line_offset=None) -> None:
        """One priced turn of the accounting store."""
        self._costs.append((
            str(self.path(source_path)), line_offset, timestamp_utc, model,
            msg_id, req_id, inp, out, cc, cr, cost_usd_raw, speed,
            account_key))
        self._changed()

    # --- the product's part ----------------------------------------------------

    def _changed(self) -> None:
        self._dirty = True

    def accounting(self):
        """The accounting store, open for writing."""
        self.close()
        self._enter()
        return self.ns["open_cache_db"]()

    def _write_files(self) -> None:
        for name, rows in self._files.items():
            data = seed._lines(seed.claude_records(
                "s", [row for _, _, row in sorted(rows, key=lambda r: r[:2])]))
            path = self.path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists() or path.read_bytes() != data:
                path.write_bytes(data)

    def _write_costs(self) -> None:
        if not self._costs:
            return
        conn = self.accounting()
        try:
            conn.executemany(
                "INSERT OR IGNORE INTO session_entries (source_path, "
                "line_offset, timestamp_utc, model, msg_id, req_id, "
                "input_tokens, output_tokens, cache_create_tokens, "
                "cache_read_tokens, cost_usd_raw, speed, account_key) "
                "VALUES (?, coalesce(?, (SELECT count(*) FROM session_entries)"
                "), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", self._costs)
            conn.commit()
        finally:
            conn.close()
        self._costs = []

    def _decide_accounts(self) -> None:
        """Stand in for the decision which login wrote a record."""
        import _cctally_cache
        stated = self._accounts
        self._patch.setattr(
            _cctally_cache._ConversationFreshAccount, "resolver",
            lambda _self, message, _data, path: lambda: stated.get(
                (str(path), message.uuid)))

    def publish(self) -> "Transcripts":
        """Write what was stated so far and let the owner read it."""
        self._enter()
        if self._dirty:
            self.close()
            self._write_files()
            self._write_costs()
            if self._accounts:
                self._decide_accounts()
            seed.index_transcripts("claude")
            self._dirty = False
        return self
