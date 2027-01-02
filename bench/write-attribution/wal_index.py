"""The committed frontier of a write-ahead log, read from the `-shm` file
alone, as SQLite's `walIndexTryHdr` reads it. No connection, no product code:
`terminal_drain.py` reads a stopped dashboard's stores with it."""
from __future__ import annotations

import dataclasses
import struct
import sys

HEADER_BYTES = 48
VERSION = 3007000
_U32 = 0xFFFFFFFF


class Unreadable(Exception):
    """The wal-index says nothing that can be relied on."""


@dataclasses.dataclass(frozen=True)
class Header:
    page_size: int
    max_frame: int
    page_count: int
    salt: bytes


def _checksum(data: bytes, order: str) -> "tuple[int, int]":
    s0 = s1 = 0
    words = struct.unpack(f"{order}{len(data) // 4}I", data)
    for at in range(0, len(words), 2):
        s0 = (s0 + words[at] + s1) & _U32
        s1 = (s1 + words[at + 1] + s0) & _U32
    return s0, s1


def parse_header(raw: bytes, *, byteorder: str = sys.byteorder) -> Header:
    """The two header copies at the start of a `-shm`: equal, initialized, of
    the supported version, and with the right checksum."""
    if len(raw) < 2 * HEADER_BYTES:
        raise Unreadable("short -shm")
    first = raw[:HEADER_BYTES]
    if first != raw[HEADER_BYTES:2 * HEADER_BYTES]:
        raise Unreadable("header copies differ")
    order = "<" if byteorder == "little" else ">"
    version, = struct.unpack(order + "I", first[:4])
    size, max_frame, page_count = struct.unpack(order + "HII", first[14:24])
    if not first[12] or version != VERSION:
        raise Unreadable("uninitialized or another version")
    if _checksum(first[:40], order) != struct.unpack(order + "II",
                                                     first[40:48]):
        raise Unreadable("header checksum")
    return Header((size & 0xFF00) | ((size & 1) << 16), max_frame, page_count,
                  first[32:40])
