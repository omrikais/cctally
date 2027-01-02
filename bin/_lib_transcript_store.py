"""The transcript index: one SQLite file per provider and generation.

An index says where every transcript record lies, what it belongs to and which
words it holds. It never holds a transcript's text: the originals and the kept
store (`_lib_transcript_kept`) do. Everything in it can be built again, so it
has an epoch and no migrations: another epoch means another generation.

Files in the data folder:

* ``transcripts-<provider>-<generation>.db``, one index;
* ``transcripts-active.json``, which generation of each provider was published.
  Only an owner writes it. A reader that cannot read it never guesses.

Physical rules (they keep the index small and its writes near its size):

* Rows are appended. ``record`` has two indexes that grow in fill order, and no
  index with random keys while a generation is filled.
* A transaction is one search segment, however many files it holds. FTS5 starts
  a segment at every statement that may write several rows, so nothing between
  two ``add_records`` calls of a transaction may be an ``INSERT … SELECT`` or an
  ``UPDATE`` of more than one row.
* A record that goes leaves its postings behind. Every search joins ``record``
  before it filters, counts or collapses, and an id is never used again. FTS5's
  own ``delete`` needs the exact old text, which nothing stores.
* While filling the file has a rollback journal. In service it has a write-ahead
  log, and ``admit_batch`` keeps that log below ``LOG_LIMIT_BYTES``.

The views ``conversation_messages``, ``codex_conversation_messages`` and
``codex_conversation_events`` have the metadata columns of the tables that held
the text, and none of the text columns: a query that still asks for text fails
with "no such column" instead of finding nothing.

Callers hold the provider's lock for every write.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import errno
import hashlib
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Iterator, Protocol, Sequence

import _cctally_core

PROVIDERS = ("claude", "codex")
#: Raise it whenever a build could misread, or miss, what an older one wrote.
INDEX_EPOCH = 1
POINTER_NAME = "transcripts-active.json"
#: What one provider's write-ahead log may reach.
LOG_LIMIT_BYTES = 256 * 1024 * 1024
#: Search segments at which a fill starts to merge them, and fewer than which
#: it leaves. SQLite works on them in service, once there are 16 on one level,
#: and then every small commit writes megabytes.
FILL_SEGMENTS, FILL_SEGMENTS_LEFT = 40, 16
#: Fewer than how many it has at its end. The large segments of a fill must not
#: be the first that SQLite merges in service.
FILL_SEGMENTS_DONE = 8
#: About how many pages one step of that writes.
FILL_MERGE_PAGES = 4000
#: Search segments at which an index in service merges a bounded step before it
#: goes on. SQLite merges everything at once at 1000 (``crisismerge``).
SEGMENT_LIMIT = 800

_BUSY_TIMEOUT_MS = 5000
#: An owner waits this long with the provider's lock in its hands, then lets it
#: go and tries again.
_OWNER_BUSY_TIMEOUT_MS = 1000
_CACHE_KIB = 65536
_FILE_NAME = re.compile(r"transcripts-(claude|codex)-([1-9]\d*)\.db")


@dataclasses.dataclass(frozen=True)
class IndexRef:
    provider: str
    generation: int
    path: Path
    active: bool


class TranscriptStoreState(Exception):
    """The index cannot answer now, and why.

    ``state``: "absent" (this build has no such index), "busy" (its owner has
    to finish or roll back a write first), "indexing", or "pointer_unreadable"
    (its owner has to publish again).
    """

    def __init__(self, state: str, detail: str):
        super().__init__(f"{state}: {detail}")
        self.state = state
        self.detail = detail


@dataclasses.dataclass(frozen=True)
class RecordRow:
    """One physical record of a transcript, under today's column names.

    ``kind`` is Claude's ``entry_type``, ``conversation_key`` its
    ``session_id``. A Codex event that gives no message has no ``kind`` and no
    text. The event's own turn and call are kept beside the message's, because
    a message often gets them from its surroundings. The three texts reach only
    the search index.
    """
    offset: int
    length: int
    record_sha256: bytes
    conversation_key: str | None = None
    timestamp_utc: str | None = None
    kind: str | None = None
    uuid: str | None = None
    parent_uuid: str | None = None
    msg_id: str | None = None
    req_id: str | None = None
    model: str | None = None
    account_key: str | None = None
    cwd: str | None = None
    git_branch: str | None = None
    is_sidechain: int = 0
    source_tool_use_id: str | None = None
    stop_reason: str | None = None
    attribution_skill: str | None = None
    attribution_plugin: str | None = None
    record_type: str | None = None
    event_type: str | None = None
    turn_id: str | None = None
    call_id: str | None = None
    event_turn_id: str | None = None
    event_call_id: str | None = None
    native_thread_id: str | None = None
    root_thread_id: str | None = None
    parent_thread_id: str | None = None
    content_digest: str | None = None
    content_len: int | None = None
    detail_len: int | None = None
    fold_facts: str | None = None
    text: str = ""
    search_tool: str = ""
    search_thinking: str = ""
    #: (path, tool) of every file this record wrote.
    touches: tuple[tuple[str, str], ...] = ()


#: The ``state_reason`` of a file that is away while the archive has all that
#: was read of it, so that nothing is missing from its conversations.
ARCHIVED = "archived"


@dataclasses.dataclass(frozen=True)
class FileCursor:
    """What is known about one source file, and how far it was read.

    ``path`` is the logical path, without ``.zst``; ``container_path`` is where
    the bytes lie when that differs. ``kept_source`` is the source number in
    the kept store for a copy, else 0. ``committed_offset`` counts decoded
    bytes. ``prefix_proof`` and ``resume`` belong to the source's adapter.
    ``at_end``: the file as its stat columns describe it holds no complete
    record behind the cursor.

    ``unindexed``: the cursor, the newest time and the conversations are known,
    but the index shows no record of the file: all of it expired, or it could
    not be read when this generation was filled. ``state_evidence`` is the look
    that ``source_state`` rests on. ``failed_as`` names the file version and
    the code that met ``last_error``.
    """
    path: str
    source_root_key: str | None = None
    kept_source: int = 0
    container: str = "plain"
    container_path: str | None = None
    device: int | None = None
    inode: int | None = None
    volume_uuid: str | None = None
    size_bytes: int | None = None
    mtime_ns: int | None = None
    ctime_ns: int | None = None
    incarnation: str | None = None
    committed_offset: int = 0
    prefix_proof: bytes | None = None
    resume: str | None = None
    newest_utc: str | None = None
    source_state: str = "present"
    state_reason: str | None = None
    last_error: str | None = None
    at_end: int = 0
    unindexed: int = 0
    state_evidence: str | None = None
    failed_as: str | None = None


class BatchLock(Protocol):
    """The provider's lock as `admit_batch` needs it."""

    def release(self) -> None: ...
    def acquire(self) -> bool: ...


# --- the schema --------------------------------------------------------------

_TABLES = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value
) WITHOUT ROWID;

-- Repeated strings: models, accounts, folders, branches, kinds, turns, paths.
CREATE TABLE word (
    id    INTEGER PRIMARY KEY,
    value TEXT NOT NULL UNIQUE
);

CREATE TABLE file (
    id               INTEGER PRIMARY KEY,
    path             TEXT    NOT NULL,
    kept_source      INTEGER NOT NULL DEFAULT 0,
    source_root_no   INTEGER,
    container        TEXT    NOT NULL,
    container_path   TEXT,
    device           INTEGER,
    inode            INTEGER,
    volume_uuid      TEXT,
    size_bytes       INTEGER,
    mtime_ns         INTEGER,
    ctime_ns         INTEGER,
    incarnation      TEXT,
    committed_offset INTEGER NOT NULL,
    prefix_proof     BLOB,
    resume           TEXT,
    newest_utc       TEXT,
    source_state     TEXT    NOT NULL,
    state_reason     TEXT,
    last_error       TEXT,
    at_end           INTEGER NOT NULL DEFAULT 0,
    unindexed        INTEGER NOT NULL DEFAULT 0,
    state_evidence   TEXT,
    failed_as        TEXT,
    UNIQUE (path, kept_source)
);

-- item_count is NULL until the first derivation. Whoever adds or removes a
-- record sets derive_pending in the same transaction; the derivation clears it.
-- account_key is the account of every record and every cost ("unattributed" for
-- none); NULL when there are several, or when it is not known.
-- published_thread is the certified thread as JSON: "null" for none, NULL while
-- the one from before the first certificate counts.
-- hidden: it expired, or a file of it still has to be read before it may appear.
-- Its row stays, because scrub names it, and then derive_pending means that it
-- got records since it was looked at.
CREATE TABLE conversation (
    id                         INTEGER PRIMARY KEY,
    key                        TEXT    NOT NULL UNIQUE,
    hidden                     INTEGER NOT NULL DEFAULT 0,
    derive_pending             INTEGER NOT NULL DEFAULT 1,
    source_root_no             INTEGER,
    parent_thread_id           TEXT,
    item_count                 INTEGER,
    started_utc                TEXT,
    last_activity_utc          TEXT,
    newest_record_utc          TEXT,
    project_key                TEXT,
    project_label              TEXT,
    cost_usd                   REAL    NOT NULL DEFAULT 0,
    cache_rebuild_count        INTEGER NOT NULL DEFAULT 0,
    compaction_count           INTEGER NOT NULL DEFAULT 0,
    git_branch                 TEXT,
    cwd                        TEXT,
    models_json                TEXT,
    title                      TEXT,
    render_revision            INTEGER NOT NULL DEFAULT 0,
    required_revision          INTEGER NOT NULL DEFAULT 0,
    ready_certificate_revision INTEGER,
    published_revision         INTEGER NOT NULL DEFAULT 0,
    published_thread           TEXT,
    account_key                TEXT,
    input_fingerprint          TEXT
);
-- A thread's parent is found by its native id.
CREATE INDEX idx_conversation_published_native ON conversation (
    CAST(json_extract(published_thread, '$.native_thread_id') AS TEXT)
) WHERE published_thread IS NOT NULL;

-- The files a conversation needs to be complete.
CREATE TABLE conversation_file (
    conversation_id INTEGER NOT NULL,
    file_id         INTEGER NOT NULL,
    PRIMARY KEY (conversation_id, file_id)
) WITHOUT ROWID;
CREATE INDEX idx_conversation_file ON conversation_file (file_id);

-- What the list showed of a conversation before a file of it could not be read
-- any more, as JSON: no value that is derived from the rest falls below it.
CREATE TABLE carried (
    conversation_id INTEGER PRIMARY KEY,
    metadata        TEXT NOT NULL
);

CREATE TABLE thread (
    id               INTEGER PRIMARY KEY,
    native_thread_id TEXT,
    root_thread_id   TEXT,
    parent_thread_id TEXT
);
CREATE INDEX idx_thread_native ON thread (native_thread_id);

-- AUTOINCREMENT: the id of a removed record still has postings.
-- A canonical UUID and a hexadecimal digest are stored as bytes. call_id is the
-- event's; message_call_id counts only where call_differs is set.
CREATE TABLE record (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id            INTEGER NOT NULL,
    offset             INTEGER NOT NULL,
    length             INTEGER NOT NULL,
    digest             BLOB    NOT NULL CHECK (length(digest) = 32),
    indexed_bytes      INTEGER NOT NULL,
    conversation_id    INTEGER,
    timestamp_utc      TEXT,
    kind_no            INTEGER,
    account_no         INTEGER,
    model_no           INTEGER,
    uuid,
    parent_uuid,
    msg_id             TEXT,
    req_id             TEXT,
    cwd_no             INTEGER,
    git_branch_no      INTEGER,
    is_sidechain       INTEGER NOT NULL,
    source_tool_use_id TEXT,
    stop_reason_no     INTEGER,
    skill_no           INTEGER,
    plugin_no          INTEGER,
    record_type_no     INTEGER,
    event_type_no      INTEGER,
    turn_no            INTEGER,
    event_turn_no      INTEGER,
    thread_no          INTEGER,
    call_id            TEXT,
    call_differs       INTEGER,
    message_call_id    TEXT,
    content_digest,
    content_len        INTEGER,
    detail_len         INTEGER,
    fold_facts         TEXT
);
CREATE UNIQUE INDEX idx_record_place ON record (file_id, offset);
CREATE INDEX idx_record_conversation ON record (conversation_id, id);

-- Codex: what explain and the outline ask of a turn without its text. fact is
-- "started", "completed", "anchor", "capacity" (number: the context window) or
-- "accounting". An anchor's value is "late" when it also gave the records
-- before it their turn. Who owns a call is record.turn_no beside call_id.
-- "spawned" is no fact of a turn: turn_no is the thread that started this one.
CREATE TABLE turn (
    file_id         INTEGER NOT NULL,
    offset          INTEGER NOT NULL,
    fact            TEXT    NOT NULL,
    conversation_id INTEGER,
    turn_no         INTEGER,
    number          INTEGER,
    value           TEXT,
    PRIMARY KEY (file_id, offset, fact)
) WITHOUT ROWID;
CREATE INDEX idx_turn_spawned ON turn (turn_no) WHERE fact = 'spawned';

CREATE TABLE touch (
    record_id INTEGER NOT NULL,
    path_no   INTEGER NOT NULL,
    tool_no   INTEGER NOT NULL,
    PRIMARY KEY (record_id, path_no, tool_no)
) WITHOUT ROWID;

CREATE TABLE conversation_ai_titles (
    session_id  TEXT    NOT NULL PRIMARY KEY,
    ai_title    TEXT    NOT NULL,
    file_id     INTEGER,
    byte_offset INTEGER NOT NULL
);

-- The last title of every file; the derivation chooses one of them.
CREATE TABLE file_title (
    conversation_id INTEGER NOT NULL,
    file_id         INTEGER NOT NULL,
    ai_title        TEXT    NOT NULL,
    byte_offset     INTEGER NOT NULL,
    PRIMARY KEY (conversation_id, file_id)
) WITHOUT ROWID;

-- Names an anonymized export must hide. A row outlives its records. For a
-- Codex session_meta dir_no is NULL where its folder cannot be decoded.
CREATE TABLE scrub (
    id              INTEGER PRIMARY KEY,
    origin          TEXT NOT NULL,      -- "message" or "session_meta"
    dir_no          INTEGER,
    source_root_no  INTEGER,
    account_no      INTEGER,
    conversation_id INTEGER
);
CREATE INDEX idx_scrub_dir ON scrub (dir_no);
"""

_SEARCH = """
CREATE VIRTUAL TABLE fts USING fts5(
    text, search_tool, search_thinking, content='');
INSERT INTO fts(fts, rank) VALUES ('automerge', 0);
INSERT INTO fts(fts, rank) VALUES ('crisismerge', 1000);
INSERT INTO fts(fts, rank) VALUES ('hashsize', 67108864);

CREATE VIRTUAL TABLE conversation_title_fts USING fts5(
    ai_title, content='conversation_ai_titles', content_rowid='rowid');
CREATE TRIGGER conversation_title_fts_ai AFTER INSERT ON conversation_ai_titles
BEGIN
    INSERT INTO conversation_title_fts(rowid, ai_title)
        VALUES (new.rowid, new.ai_title);
END;
CREATE TRIGGER conversation_title_fts_ad AFTER DELETE ON conversation_ai_titles
BEGIN
    INSERT INTO conversation_title_fts(conversation_title_fts, rowid, ai_title)
        VALUES ('delete', old.rowid, old.ai_title);
END;
CREATE TRIGGER conversation_title_fts_au
AFTER UPDATE OF ai_title ON conversation_ai_titles
BEGIN
    INSERT INTO conversation_title_fts(conversation_title_fts, rowid, ai_title)
        VALUES ('delete', old.rowid, old.ai_title);
    INSERT INTO conversation_title_fts(rowid, ai_title)
        VALUES (new.rowid, new.ai_title);
END;
"""


def _word(column: str) -> str:
    # A subquery, not a join: SQLite evaluates it only when it is asked for.
    return f"(SELECT value FROM word WHERE id = {column})"


def _uuid_text(column: str) -> str:
    digits = f"lower(hex({column}))"
    parts = " || '-' || ".join(
        f"substr({digits}, {start}, {count})"
        for start, count in ((1, 8), (9, 4), (13, 4), (17, 4), (21, 12)))
    return f"CASE typeof({column}) WHEN 'blob' THEN {parts} ELSE {column} END"


def _hex_text(column: str) -> str:
    return (f"CASE typeof({column}) WHEN 'blob' THEN lower(hex({column})) "
            f"ELSE {column} END")


_FROM_RECORD = ("FROM record r JOIN file f ON f.id = r.file_id "
                "LEFT JOIN conversation c ON c.id = r.conversation_id")
#: A new Codex conversation of which nothing may be shown before accounting
#: certified it (#968). Its derivation leaves the list's values out.
AWAITS_CERTIFICATE = ("({0}required_revision > 0 AND {0}published_revision = 0 "
                      "AND {0}item_count IS NULL)")
#: Not the records that go, or that wait for the rest of their conversation.
_SHOWN = ("f.unindexed = 0 AND COALESCE(c.hidden, 0) = 0 AND NOT COALESCE("
          f"{AWAITS_CERTIFICATE.format('c.')}, 0)")

_VIEWS = {
    "claude": {
        "conversation_messages": ({
            "id": "r.id",
            "session_id": "c.key",
            "uuid": _uuid_text("r.uuid"),
            "parent_uuid": _uuid_text("r.parent_uuid"),
            "source_path": "f.path",
            "byte_offset": "r.offset",
            "timestamp_utc": "r.timestamp_utc",
            "entry_type": _word("r.kind_no"),
            "model": _word("r.model_no"),
            "msg_id": "r.msg_id",
            "req_id": "r.req_id",
            "cwd": _word("r.cwd_no"),
            "git_branch": _word("r.git_branch_no"),
            "is_sidechain": "r.is_sidechain",
            "source_tool_use_id": "r.source_tool_use_id",
            "stop_reason": _word("r.stop_reason_no"),
            "attribution_skill": _word("r.skill_no"),
            "attribution_plugin": _word("r.plugin_no"),
            "account_key": _word("r.account_no"),
            # For joining and grouping: the values as they are stored.
            "conversation_no": "r.conversation_id",
            "uuid_key": "r.uuid",
        }, f"{_FROM_RECORD} WHERE r.kind_no IS NOT NULL AND {_SHOWN}"),
        "conversation_sessions": ({
            "session_id": "key",
            "msg_count": "item_count",
            **{name: name for name in (
                "started_utc", "last_activity_utc", "project_label",
                "cost_usd", "cache_rebuild_count", "git_branch", "cwd",
                "models_json", "title", "render_revision",
                "input_fingerprint")},
        }, "FROM conversation WHERE item_count IS NOT NULL AND hidden = 0"),
        "conversation_file_touches": ({
            "message_id": "t.record_id",
            "session_id": "c.key",
            "uuid": _uuid_text("r.uuid"),
            "file_path": _word("t.path_no"),
            "tool": _word("t.tool_no"),
        }, "FROM touch t JOIN record r ON r.id = t.record_id "
           "JOIN file f ON f.id = r.file_id "
           f"JOIN conversation c ON c.id = r.conversation_id WHERE {_SHOWN}"),
    },
    "codex": {
        "codex_conversation_messages": ({
            "id": "r.id",
            "conversation_key": "c.key",
            "source_root_key": _word("f.source_root_no"),
            "source_path": "f.path",
            "line_offset": "r.offset",
            "timestamp_utc": "r.timestamp_utc",
            "turn_id": _word("r.turn_no"),
            "call_id": "CASE WHEN r.call_differs THEN r.message_call_id "
                       "ELSE r.call_id END",
            "kind": _word("r.kind_no"),
            "event_type": _word("r.event_type_no"),
            "record_family": f"CASE {_word('r.record_type_no')} "
                             "WHEN 'event_msg' THEN 'event_msg' "
                             "ELSE 'response_item' END",
            "model": _word("r.model_no"),
            "content_digest": _hex_text("r.content_digest"),
            "content_len": "r.content_len",
            "account_key": _word("r.account_no"),
        }, f"{_FROM_RECORD} WHERE r.kind_no IS NOT NULL AND {_SHOWN}"),
        "codex_conversation_events": ({
            "id": "r.id",
            "source_path": "f.path",
            "line_offset": "r.offset",
            "source_root_key": _word("f.source_root_no"),
            "conversation_key": "c.key",
            "native_thread_id":
                "(SELECT native_thread_id FROM thread WHERE id = r.thread_no)",
            "root_thread_id":
                "(SELECT root_thread_id FROM thread WHERE id = r.thread_no)",
            "parent_thread_id":
                "(SELECT parent_thread_id FROM thread WHERE id = r.thread_no)",
            "timestamp_utc": "r.timestamp_utc",
            "record_type": _word("r.record_type_no"),
            "event_type": _word("r.event_type_no"),
            "turn_id": _word("r.event_turn_no"),
            "call_id": "r.call_id",
            "account_key": _word("r.account_no"),
        }, f"{_FROM_RECORD} WHERE {_SHOWN}"),
        "codex_conversation_rollups": ({
            "conversation_key": "key",
            "source_root_key": _word("source_root_no"),
            **{name: name for name in (
                "parent_thread_id", "item_count", "started_utc",
                "last_activity_utc", "project_key", "project_label",
                "models_json", "title", "render_revision")},
        }, "FROM conversation WHERE item_count IS NOT NULL AND hidden = 0"),
        "codex_conversation_file_touches": ({
            "message_id": "t.record_id",
            "conversation_key": "c.key",
            "source_path": "f.path",
            "file_path": _word("t.path_no"),
            "tool": _word("t.tool_no"),
        }, "FROM touch t JOIN record r ON r.id = t.record_id "
           "JOIN file f ON f.id = r.file_id "
           f"JOIN conversation c ON c.id = r.conversation_id WHERE {_SHOWN}"),
    },
}


def _view_sql(provider: str) -> Iterator[str]:
    for name, (columns, source) in _VIEWS[provider].items():
        listed = ",\n    ".join(f"{sql} AS {column}"
                                for column, sql in columns.items())
        yield f"CREATE VIEW {name} AS SELECT\n    {listed}\n{source};"


def temp_view_sql(provider: str, name: str, condition: str) -> str:
    """The view ``name``, narrowed by a condition on its record ``r``, under
    the same name in the TEMP schema, where a query finds it first."""
    columns, source = _VIEWS[provider][name]
    listed = ", ".join(f"{sql} AS {column}" for column, sql in columns.items())
    return (f"CREATE TEMP VIEW {name} AS SELECT {listed} {source} "
            f"AND {condition}")


# --- files and the pointer ---------------------------------------------------

def _check_provider(provider: str) -> str:
    if provider not in PROVIDERS:
        raise ValueError(f"unknown transcript provider {provider!r}")
    return provider


def _folder() -> Path:
    return Path(_cctally_core.APP_DIR)


def index_path(provider: str, generation: int) -> Path:
    if generation < 1:
        raise ValueError(f"no such generation: {generation}")
    return _folder() / f"transcripts-{_check_provider(provider)}-{generation}.db"


def read_pointer() -> dict[str, int] | None:
    """The published generation of each provider; None when the pointer is
    missing or unreadable."""
    try:
        document = json.loads((_folder() / POINTER_NAME).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or document.get("schemaVersion") != 1:
        return None
    active = document.get("active")
    if not isinstance(active, dict) or not all(
            type(number) is int and number > 0 for number in active.values()):
        return None
    return {name: active[name] for name in PROVIDERS if name in active}


def write_pointer(active: dict[str, int]) -> None:
    """Publish these generations. The caller holds the maintenance lock and
    names every provider that has a published one."""
    _cctally_core.require_capability("WRITE", entry="write_pointer")
    from _lib_data_dir import fsync_dir

    for provider, generation in active.items():
        index_path(provider, generation)
    path = _folder() / POINTER_NAME
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(temporary, "x", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump({"schemaVersion": 1, "active": active}, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    fsync_dir(path.parent)


def generations(provider: str) -> list[IndexRef]:
    """Every index file of the provider, oldest first."""
    active = (read_pointer() or {}).get(_check_provider(provider))
    found = []
    try:
        names = os.listdir(_folder())
    except FileNotFoundError:
        names = []
    for name in names:
        match = _FILE_NAME.fullmatch(name)
        if match and match[1] == provider:
            number = int(match[2])
            found.append(IndexRef(provider, number, _folder() / name,
                                  number == active))
    return sorted(found, key=lambda ref: ref.generation)


def is_finished(ref: IndexRef) -> bool:
    """Whether this index was once ready to be published. False when it
    cannot be read now: a finished index has no rollback journal."""
    try:
        conn = open_index(ref, mode="ro")
    except (TranscriptStoreState, sqlite3.DatabaseError):
        return False
    try:
        return get_meta(conn, "finished_at_utc") is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def serving_index(provider: str) -> IndexRef | None:
    """The index a reader opens: the published one, or the newest while the
    provider never had one. None before the first fill.

    The caller holds the maintenance lock shared until it has opened the file.
    """
    found = generations(provider)
    pointer = read_pointer()
    if pointer is not None and provider in pointer:
        active = next((ref for ref in found if ref.active), None)
        if active is None:
            raise TranscriptStoreState(
                "absent", f"the published {provider} index is missing")
        return active
    if pointer is None and any(is_finished(ref) for ref in found):
        raise TranscriptStoreState(
            "pointer_unreadable", f"{POINTER_NAME} cannot be read")
    return found[-1] if found else None


# --- opening -----------------------------------------------------------------

def connect(path: Path, mode: str,
            busy_ms: int = _BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """A connection of this file family, in autocommit mode: a batch spans
    several calls of its owner."""
    conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode={mode}", uri=True,
                           isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
    return conn


def create_index(provider: str, *, reason: str,
                 accounting_mark: str | None) -> IndexRef:
    """Start the provider's next generation, empty and unpublished.

    ``reason`` and ``accounting_mark`` are found again with `get_meta`. The
    file appears under its name only when it is complete.
    """
    _cctally_core.require_capability("WRITE", entry="create_index")
    import _lib_conversation_fts_integrity as integrity

    known = [ref.generation for ref in generations(provider)]
    known.append((read_pointer() or {}).get(provider, 0))
    path = index_path(provider, max(known) + 1)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        conn = connect(temporary, "rwc")
        try:
            os.chmod(temporary, 0o600)
            conn.execute("PRAGMA journal_mode = OFF")
            search = integrity.fts5_module_available()
            # One script: `executescript` commits whatever came before it.
            conn.executescript("\n".join((
                "BEGIN;", _TABLES, *_view_sql(provider),
                _SEARCH if search else "")))
            for key, value in (
                    ("provider", provider), ("reason", reason),
                    ("accounting_mark", accounting_mark),
                    ("created_at_utc", _now()),
                    ("tokenizer_build",
                     integrity.build_key(conn) if search else None),
                    ("tokenizer", tokenizer_behaviour()),
                    ("indexed_bytes", 0), ("dead_bytes", 0)):
                conn.execute("INSERT INTO meta VALUES (?, ?)", (key, value))
            conn.execute(f"PRAGMA user_version = {INDEX_EPOCH}")
            conn.execute("COMMIT")
        finally:
            conn.close()
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return IndexRef(provider, path_generation(path), path, False)


_BEHAVIOUR: list[str | None] = []


def tokenizer_behaviour() -> str | None:
    """How this process's SQLite splits text into words; None without FTS5.
    Two SQLite builds that split alike can write one index."""
    import _lib_conversation_fts_integrity as integrity

    if not _BEHAVIOUR:
        _BEHAVIOUR.append(integrity.tokenizer_digest()
                          if integrity.fts5_module_available() else None)
    return _BEHAVIOUR[0]


def path_generation(path: Path) -> int:
    match = _FILE_NAME.fullmatch(path.name)
    if match is None:
        raise ValueError(f"not a transcript index: {path.name}")
    return int(match[2])


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: SQLite's code for a read-only connection that met a journal it may not roll
#: back.
_READONLY_ROLLBACK = getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", 776)


def waits_for_owner(exc: BaseException) -> bool:
    """Whether a file is locked, or has a journal that only a writable open
    can roll back."""
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and (
        code == _READONLY_ROLLBACK or code & 0xff == sqlite3.SQLITE_BUSY)


def is_damaged(exc: BaseException) -> bool:
    """Whether SQLite calls the file itself broken."""
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xff in (
        sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def is_full(exc: BaseException) -> bool:
    """Whether a write failed for want of room."""
    return (getattr(exc, "errno", None) in (errno.ENOSPC, errno.EDQUOT)
            or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL)


def open_index(ref: IndexRef, *, mode: str,
               busy_ms: int = _BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """Open an index in autocommit mode; `transaction` starts a batch.

    "ro" never changes the file. When a killed writer left a journal, only the
    owner's next "rw" open can roll it back, so a reader gets state "busy", and
    so does the ingest of a dashboard request.
    """
    if mode not in ("ro", "rw"):
        raise ValueError(f"unknown mode {mode!r}")
    _cctally_core.require_capability(
        "READ" if mode == "ro" else
        _cctally_core.sync_capability("sync_transcripts"), entry="open_index")
    if not ref.path.exists():
        raise TranscriptStoreState("absent", f"{ref.path.name} is missing")
    conn = None
    try:
        if mode == "rw" and _cctally_core.current_request_ingest(
                "sync_transcripts"):
            # Fails where the open below would roll back.
            with contextlib.closing(connect(ref.path, "ro")) as probe:
                probe.execute("PRAGMA user_version").fetchone()
        conn = connect(ref.path, mode, busy_ms)
        epoch = conn.execute("PRAGMA user_version").fetchone()[0]
        if epoch != INDEX_EPOCH:
            raise TranscriptStoreState(
                "absent", f"{ref.path.name} has epoch {epoch}, this build "
                          f"reads {INDEX_EPOCH}")
        if mode == "rw":
            conn.execute(f"PRAGMA busy_timeout = {_OWNER_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(f"PRAGMA cache_size = -{_CACHE_KIB}")
            if get_meta(conn, "finished_at_utc") is None:
                # One file for all batches, instead of one per batch.
                conn.execute("PRAGMA journal_mode = TRUNCATE")
        return conn
    except BaseException as exc:
        if conn is not None:
            conn.close()
        if waits_for_owner(exc):
            raise TranscriptStoreState(
                "busy", f"{ref.path.name} waits for its owner") from exc
        raise


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def get_meta(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT value FROM meta WHERE key = ?",
                       (key,)).fetchone()
    return None if row is None else row[0]


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


# --- rows --------------------------------------------------------------------

def _require_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise sqlite3.ProgrammingError(
            "transcript rows and their cursor need one transaction")


class _Numbers:
    """Numbers of repeated strings, remembered for one call only: a rollback
    takes back the ones it added."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self._words: dict[str, int] = {}
        self._threads: dict[tuple, int] = {}

    def word(self, value: str | None) -> int | None:
        if value is None:
            return None
        number = self._words.get(value)
        if number is None:
            row = self._conn.execute(
                "SELECT id FROM word WHERE value = ?", (value,)).fetchone()
            number = row[0] if row else self._conn.execute(
                "INSERT INTO word (value) VALUES (?)", (value,)).lastrowid
            self._words[value] = number
        return number

    def thread(self, ids: tuple) -> int | None:
        if ids == (None, None, None):
            return None
        number = self._threads.get(ids)
        if number is None:
            row = self._conn.execute(
                "SELECT id FROM thread WHERE native_thread_id IS ? "
                "AND root_thread_id IS ? AND parent_thread_id IS ?",
                ids).fetchone()
            number = row[0] if row else self._conn.execute(
                "INSERT INTO thread (native_thread_id, root_thread_id, "
                "parent_thread_id) VALUES (?, ?, ?)", ids).lastrowid
            self._threads[ids] = number
        return number


def word_number(conn: sqlite3.Connection, value: str | None) -> int | None:
    """The number of a repeated string, added when it is new."""
    return _Numbers(conn).word(value)


def conversation_id(conn: sqlite3.Connection, key: str) -> int:
    """The conversation's id. A new one waits for its derivation."""
    row = conn.execute("SELECT id FROM conversation WHERE key = ?",
                       (key,)).fetchone()
    return row[0] if row else conn.execute(
        "INSERT INTO conversation (key) VALUES (?)", (key,)).lastrowid


_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_HEX = re.compile(r"(?:[0-9a-f]{2})+")


def packed_uuid(value: str | None) -> bytes | str | None:
    """A uuid as ``record.uuid`` holds it."""
    return _packed(value, _UUID)


def _packed(value: str | None, form: re.Pattern) -> bytes | str | None:
    if value is not None and form.fullmatch(value):
        return bytes.fromhex(value.replace("-", ""))
    return value


_CURSOR_COLUMNS = tuple(
    field.name for field in dataclasses.fields(FileCursor)
    if field.name not in ("path", "kept_source", "source_root_key"))


def register_file(conn: sqlite3.Connection, cursor: FileCursor) -> int:
    """The file's id. A known file keeps its row and its cursor."""
    _require_transaction(conn)
    row = conn.execute("SELECT id FROM file WHERE path = ? AND kept_source = ?",
                       (cursor.path, cursor.kept_source)).fetchone()
    if row is not None:
        return row[0]
    names = ("path", "kept_source", "source_root_no", *_CURSOR_COLUMNS)
    return conn.execute(
        f"INSERT INTO file ({', '.join(names)}) "
        f"VALUES ({', '.join('?' * len(names))})",
        (cursor.path, cursor.kept_source,
         word_number(conn, cursor.source_root_key),
         *(getattr(cursor, name) for name in _CURSOR_COLUMNS))).lastrowid


def update_file(conn: sqlite3.Connection, file_id: int,
                cursor: FileCursor) -> None:
    """Give a file this place, state and cursor. A moved file keeps its id."""
    _require_transaction(conn)
    names = ("path", "kept_source", "source_root_no", *_CURSOR_COLUMNS)
    changed = conn.execute(
        f"UPDATE file SET {', '.join(f'{name} = ?' for name in names)} "
        "WHERE id = ?",
        (cursor.path, cursor.kept_source,
         word_number(conn, cursor.source_root_key),
         *(getattr(cursor, name) for name in _CURSOR_COLUMNS),
         file_id)).rowcount
    if changed != 1:
        raise sqlite3.IntegrityError(f"no transcript file {file_id}")


_RECORD_COLUMNS = (
    "id", "file_id", "offset", "length", "digest", "indexed_bytes",
    "conversation_id", "timestamp_utc", "kind_no", "account_no", "model_no",
    "uuid", "parent_uuid", "msg_id", "req_id", "cwd_no", "git_branch_no",
    "is_sidechain", "source_tool_use_id", "stop_reason_no", "skill_no",
    "plugin_no", "record_type_no", "event_type_no", "turn_no",
    "event_turn_no", "thread_no", "call_id", "call_differs",
    "message_call_id", "content_digest", "content_len", "detail_len",
    "fold_facts")


def add_records(conn: sqlite3.Connection, file_id: int,
                rows: Sequence[RecordRow], cursor: FileCursor) -> None:
    """Append records of one file and set its cursor.

    Runs inside the caller's transaction. A record that is already there raises
    ``sqlite3.IntegrityError``; the caller rolls the batch back.
    """
    _require_transaction(conn)
    numbers = _Numbers(conn)
    conversations: dict[str, int] = {}
    records, postings, touches = [], [], []
    added = 0
    # AUTOINCREMENT's own counter: the ids have to be known for the postings.
    last = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'record'").fetchone()
    record_id = last[0] if last else 0
    for row in rows:
        texts = (row.text, row.search_tool, row.search_thinking)
        if row.kind is None and any(texts):
            raise ValueError("only a message has text to search")
        size = sum(len(text.encode("utf-8", "surrogatepass"))
                   for text in texts if text)
        added += size
        key = row.conversation_key
        if key is not None and key not in conversations:
            conversations[key] = conversation_id(conn, key)
        differs = row.kind is not None and row.call_id != row.event_call_id
        record_id += 1
        records.append((
            record_id, file_id, row.offset, row.length, row.record_sha256,
            size, conversations.get(key), row.timestamp_utc,
            numbers.word(row.kind), numbers.word(row.account_key),
            numbers.word(row.model), _packed(row.uuid, _UUID),
            _packed(row.parent_uuid, _UUID), row.msg_id, row.req_id,
            numbers.word(row.cwd), numbers.word(row.git_branch),
            row.is_sidechain, row.source_tool_use_id,
            numbers.word(row.stop_reason),
            numbers.word(row.attribution_skill),
            numbers.word(row.attribution_plugin),
            numbers.word(row.record_type), numbers.word(row.event_type),
            numbers.word(row.turn_id), numbers.word(row.event_turn_id),
            numbers.thread((row.native_thread_id, row.root_thread_id,
                            row.parent_thread_id)),
            row.event_call_id, 1 if differs else None,
            row.call_id if differs else None,
            _packed(row.content_digest, _HEX), row.content_len,
            row.detail_len, row.fold_facts))
        if row.kind is not None:
            postings.append((record_id, *texts))
        touches.extend((record_id, numbers.word(name), numbers.word(tool))
                       for name, tool in row.touches)
    # Row by row, not INSERT … SELECT: see the module text.
    conn.executemany(
        f"INSERT INTO record ({', '.join(_RECORD_COLUMNS)}) "
        f"VALUES ({', '.join('?' * len(_RECORD_COLUMNS))})", records)
    if postings and has_search(conn):
        conn.executemany(
            "INSERT INTO fts (rowid, text, search_tool, search_thinking) "
            "VALUES (?, ?, ?, ?)", postings)
    conn.executemany("INSERT INTO touch VALUES (?, ?, ?)", touches)
    for number in conversations.values():
        # A mark that is set already is not written again.
        conn.execute("UPDATE conversation SET derive_pending = 1 "
                     "WHERE id = ? AND derive_pending = 0", (number,))
        conn.execute("INSERT OR IGNORE INTO conversation_file VALUES (?, ?)",
                     (number, file_id))
    if added:
        _count(conn, "indexed_bytes", added)
    update_file(conn, file_id, cursor)


def _count(conn: sqlite3.Connection, key: str, more: int) -> None:
    conn.execute("UPDATE meta SET value = value + ? WHERE key = ?",
                 (more, key))


def has_search(conn: sqlite3.Connection) -> bool:
    """Whether this index has postings. SQLite without FTS5 builds none."""
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE name = 'fts'").fetchone() is not None


def remove_records(conn: sqlite3.Connection, record_ids: Sequence[int], *,
                   keep_file: bool = False) -> int:
    """Take records out of view and return the indexed bytes that are now
    dead. Their postings stay until the next generation. With ``keep_file``
    the index goes on knowing which conversations the file belongs to."""
    _require_transaction(conn)
    dead = 0
    places: set[tuple[int, int]] = set()
    for record_id in record_ids:
        found = conn.execute(
            "SELECT file_id, offset, conversation_id, indexed_bytes "
            "FROM record WHERE id = ?", (record_id,)).fetchone()
        if found is None:
            continue
        file_id, offset, conversation, size = found
        dead += size
        if conversation is not None:
            places.add((conversation, file_id))
        conn.execute("DELETE FROM record WHERE id = ?", (record_id,))
        conn.execute("DELETE FROM touch WHERE record_id = ?", (record_id,))
        conn.execute("DELETE FROM turn WHERE file_id = ? AND offset = ?",
                     (file_id, offset))
    for conversation, file_id in places:
        conn.execute("UPDATE conversation SET derive_pending = 1 "
                     "WHERE id = ? AND derive_pending = 0 AND hidden = 0",
                     (conversation,))
        if not keep_file and conn.execute(
                "SELECT 1 FROM record WHERE conversation_id = ? "
                "AND file_id = ? LIMIT 1", (conversation, file_id)
                ).fetchone() is None:
            conn.execute("DELETE FROM conversation_file "
                         "WHERE conversation_id = ? AND file_id = ?",
                         (conversation, file_id))
    if dead:
        _count(conn, "dead_bytes", dead)
    return dead


def dead_share(conn: sqlite3.Connection) -> tuple[int, int]:
    """Dead and all indexed bytes. The next generation starts at zero."""
    return get_meta(conn, "dead_bytes"), get_meta(conn, "indexed_bytes")


def anchor_id(file_name: str, offset: int, digest: bytes) -> int:
    """The number a viewer pages and follows by.

    The same in every generation, for a compressed file too, and another one
    when the record is replaced. 52 bits, which JavaScript holds exactly.
    """
    name = os.path.basename(file_name).removesuffix(".zst")
    seed = b"\0".join((name.encode("utf-8", "surrogateescape"),
                       str(offset).encode(), digest))
    return int.from_bytes(hashlib.sha256(seed).digest()[:7], "big") >> 4


# --- from the fill to service ------------------------------------------------

def segment_count(conn: sqlite3.Connection) -> int:
    """How many segments the search has. One step in the index of this table
    for each, because a large search has many rows for one segment."""
    if not has_search(conn):
        return 0
    return conn.execute(
        "WITH RECURSIVE one(id) AS (SELECT min(segid) FROM fts_idx UNION ALL "
        "SELECT (SELECT min(segid) FROM fts_idx WHERE segid > one.id) "
        "FROM one WHERE one.id IS NOT NULL) SELECT count(id) FROM one"
        ).fetchone()[0]


#: About how many pages one step of a merge writes in service.
MERGE_PAGES = 2000


def merge_step(conn: sqlite3.Connection, pages: int = MERGE_PAGES) -> bool:
    """Merge search segments, writing about this many pages. False when there
    was nothing to merge. Their number falls only when a merge is complete,
    which can take many steps."""
    before = conn.total_changes
    conn.execute("INSERT INTO fts(fts, rank) VALUES ('merge', ?)", (pages,))
    return conn.total_changes - before >= 2


def has_turn_key_index(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE name = "
                        "'idx_record_turn_key'").fetchone() is not None


def build_turn_key_index(conn: sqlite3.Connection) -> None:
    """The one index with random keys, for the lookup of a Claude turn. Built
    in one sorted pass after the fill, without the provider lock; in service,
    with it, once the store of an older version has left the disk."""
    if get_meta(conn, "provider") == "claude":
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_record_turn_key "
            "ON record (msg_id, req_id) WHERE msg_id IS NOT NULL")


def enter_service(conn: sqlite3.Connection) -> None:
    """Prepare the index for small writes beside readers and mark it finished,
    all of it written through to the disk. Repeating it after a crash is safe;
    publishing it is `write_pointer`'s.

    A reader may keep the file from changing its journal. So the mark comes
    after that: an index that is finished only waits for the pointer."""
    mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    if mode != "wal":
        raise sqlite3.OperationalError(
            f"a transcript index could not leave journal mode {mode}")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA fullfsync = 1")
    conn.execute("PRAGMA checkpoint_fullfsync = 1")
    with transaction(conn):
        if get_meta(conn, "finished_at_utc") is None:
            set_meta(conn, "finished_at_utc", _now())
        if has_search(conn):
            conn.execute("INSERT INTO fts(fts, rank) VALUES ('automerge', 16)")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()


def _log_size(path: Path) -> int:
    try:
        return os.stat(f"{path}-wal").st_size
    except FileNotFoundError:
        return 0


def admit_batch(conn: sqlite3.Connection, ref: IndexRef, estimated_bytes: int,
                lock: BatchLock) -> bool:
    """Whether a batch of this size may be written now.

    Called with the provider lock held, before the batch's first write. When
    the batch would take the log to ``LOG_LIMIT_BYTES``, the lock is released
    while the log is emptied, so the caller checks its file, cursor and
    generation again after True. After False the batch waits for a later pass:
    a reader keeps the log, maintenance is asked for, or another process has
    the lock, which ``lock`` then does not hold.
    """
    import _lib_wal_checkpoint as checkpoint

    def fits() -> bool:
        return _log_size(ref.path) + estimated_bytes < LOG_LIMIT_BYTES

    if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal" or fits():
        return True
    lock.release()
    if checkpoint.live_fence(ref.path) is None:
        checkpoint.checkpoint_batch(conn)
    return lock.acquire() and fits()
