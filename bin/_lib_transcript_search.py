"""Searching text that no store holds.

The index knows which records hold which words, not the words around them. So a
search takes its page from the index and reads only that page's records from the
originals. `page_snippets` gives them to an FTS5 table in memory, so that an
excerpt is cut and marked by the same code, with the same tokenizer, as it was
when the text lay in the database.

An SQLite without FTS5 has no search index. `scan_without_fts` then reads the
originals themselves, newest conversation first, for as long as the request may
take, and says where the next request goes on.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import sqlite3
import string
from typing import Any, Callable, Iterable, Sequence

from _lib_transcript_sources import ParsedRecord, SourceDeadline

#: The indexed columns, in the order of the index.
COLUMNS = ("text", "search_tool", "search_thinking")

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def page_snippets(texts: Sequence[tuple[int, str, str, str]], match_expr: str,
                  words: str, badges: dict[int, Sequence[str]]
                  ) -> dict[int, tuple[str | None, list]]:
    """``{record id: (legacy snippet, snippet parts)}`` of one page.

    ``texts`` holds ``(record id, *COLUMNS)`` of the records whose original
    could be read. ``match_expr`` is the MATCH the page was selected with,
    ``words`` the same without its column filter, ``badges`` what each hit
    matched besides prose: such a hit shows the column it matched."""
    import _lib_conversation_query as query

    if not texts:
        return {}
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE page (id INTEGER PRIMARY KEY, "
                     "text, search_tool, search_thinking)")
        conn.execute(
            "CREATE VIRTUAL TABLE fts USING fts5(text, search_tool, "
            "search_thinking, content='page', content_rowid='id')")
        for table, key in (("page", "id"), ("fts", "rowid")):
            conn.executemany(
                f"INSERT INTO {table}({key}, {', '.join(COLUMNS)}) "
                "VALUES (?, ?, ?, ?)", texts)
        ids = [row[0] for row in texts]
        found = query._fts_snippets(conn, match_expr, ids)
        return query._prefer_snippet_columns(
            conn, words, {one: badges.get(one, ()) for one in ids}, found)


# --- without FTS5 --------------------------------------------------------------

class InvalidContinuation(ValueError):
    """Not a continuation, or one of another search."""


@dataclasses.dataclass(frozen=True)
class ScanHit:
    row: tuple                  # as `TranscriptReader` selects it
    text: str
    kinds: tuple[str, ...]
    #: The tool's or the thinking text of a record, which may have no other.
    aside: str = ""


@dataclasses.dataclass(frozen=True)
class ScanPage:
    """What one request found. ``continuation`` is None when every readable
    original was searched; ``total`` counts the hits so far."""
    hits: list[ScanHit]
    total: int
    continuation: str | None
    searched_to_utc: str | None
    unread: frozenset[str]


#: What a kind looks at, and what it says about a hit besides prose.
_KINDS = {
    "all": (("text", None), ("search_tool", "tool"),
            ("search_thinking", "thinking")),
    "prompts": (("text", None),),
    "assistant": (("text", None),),
    "tools": (("search_tool", "tool"),),
    "thinking": (("search_thinking", "thinking"),),
}
_ENTRY_TYPES = {"prompts": ("human", "user"), "assistant": ("assistant",)}


def contains(text: str, word: str) -> bool:
    """SQLite's ``LIKE '%word%'``: only ASCII letters match in both cases."""
    return word.translate(_ASCII_LOWER) in text.translate(_ASCII_LOWER)


def scan_without_fts(reader, query: str, *, kind: str, limit: int,
                     continuation: str | None = None, skip: int = 0,
                     filter_sql: str = "", filter_params: Sequence = (),
                     item_of: Callable[[str], Callable[[tuple], Any]]
                     | None = None) -> ScanPage:
    """Search the originals from the newest conversation back.

    It ends at ``limit`` hits, or when the reader's time is over. ``skip`` hits
    are left out first, for a caller that counts pages. ``filter_sql`` selects
    the conversations to look at. Every record is a hit, unless ``item_of``
    names, for a conversation, the item that a row belongs to: then the records
    of one item are one hit together."""
    scope = hashlib.sha256(json.dumps(
        [query, kind, reader.account, filter_sql, list(filter_params)],
        default=str).encode()).hexdigest()[:16]
    at, before, total, item = _decode(continuation, scope)
    names = reader.names
    where = f" WHERE {names.key} IN ({filter_sql})" if filter_sql else ""
    waiting = sorted(((last or "", key) for key, last in reader.execute(
        f"SELECT {names.key}, last_activity_utc FROM {names.listed}"
        + where, tuple(filter_params))), reverse=True)
    reader.end_unit()
    hits: list[ScanHit] = []
    unread: set[str] = set()
    shown = 0

    def page(last, key, row) -> ScanPage:
        place = [row[2], reader.anchor(row)] if row is not None else None
        # A conversation that is read to its end gives way to the next one.
        return ScanPage(
            hits, total,
            _encode([scope, last, key, place, total,
                     item if row is not None else None]),
            (row[2] if row is not None else last) or None, frozenset(unread))

    done = None
    for last, key in waiting:
        if at is not None and (last, key) > at:
            continue
        row = name = None
        # The last page ended with this item, and counted it.
        told = item if at == (last, key) else None
        item, seen = told, set()
        try:
            for part in reader.newest_first(
                    key, before if at == (last, key) else None):
                for row, found in part:
                    if not isinstance(found, ParsedRecord):
                        continue
                    kinds = _matches(found.row, query, kind, row[3])
                    if kinds is None:
                        continue
                    if item_of is not None:
                        name = name or item_of(key)
                        item = name(row)
                        if item == told:
                            continue
                    if item_of is None or item not in seen:
                        total += 1
                        shown += 1
                        seen.add(item)
                    if skip:
                        skip -= 1
                        shown -= 1
                        continue
                    hits.append(ScanHit(
                        row, found.row.text or "", kinds,
                        found.row.search_thinking or found.row.search_tool
                        or ""))
                    if shown == limit:
                        return page(last, key, row)
        except SourceDeadline:
            if row is not None:
                return page(last, key, row)
            if done is not None:
                return page(*done)
            if at is None or continuation is None:
                raise
            return ScanPage(hits, total, continuation, at[0] or None,
                            frozenset(unread))
        if reader.has_gaps(key):
            unread.add(key)
        done = (last, key, row)
    return ScanPage(hits, total, None, None, frozenset(unread))


def _matches(row, query: str, kind: str, entry_type: str
             ) -> tuple[str, ...] | None:
    """What a record matched besides prose, or None when it did not match."""
    if entry_type not in _ENTRY_TYPES.get(kind, (entry_type,)):
        return None
    found = [label for column, label in _KINDS[kind]
             if contains(getattr(row, column) or "", query)]
    if not found:
        return None
    # A badge tells of every column, whichever one the search was about.
    return tuple(label for column, label in _KINDS["all"]
                 if label and contains(getattr(row, column) or "", query))


def _encode(value: list) -> str:
    data = json.dumps(value, separators=(",", ":")).encode()
    return "scan." + base64.urlsafe_b64encode(data).decode().rstrip("=")


def is_continuation(token: str) -> bool:
    return token.startswith("scan.")


def _decode(token: str | None, scope: str) -> tuple[Any, Any, int, Any]:
    """``((last activity, conversation), place in it, hits before, the last
    hit's item)``."""
    if token is None:
        return None, None, 0, None
    try:
        body = token.removeprefix("scan.")
        found, last, key, place, total, item = json.loads(base64.urlsafe_b64decode(
            body + "=" * (-len(body) % 4)))
        if place is not None:
            stamp, anchor = place
            place = str(stamp or ""), int(anchor)
        at = str(last), str(key)
        total = int(total)
    except (ValueError, TypeError) as exc:
        raise InvalidContinuation("not a continuation of a search") from exc
    if found != scope or not is_continuation(token):
        raise InvalidContinuation("a continuation of another search")
    return at, place, total, item
