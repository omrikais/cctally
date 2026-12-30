"""The five-hour window-end close on stats.db (#876): which rule applies, which
requests other blocks hold, the certified cache source and the close itself.

The pure half is `_lib_five_hour_close`.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import pathlib
import sqlite3
import sys
from dataclasses import dataclass

import _cctally_core
import _lib_five_hour_close as _kernel

#: How far before a window's start another block's reset may lie for an open
#: projection to check its membership. A close and a crossing check them all.
OPEN_MEMBERSHIP_SECONDS = 24 * 3600


def is_claude_usage(record) -> bool:
    """Whether ``record`` is one `_pipeline_claude_usage` derives."""
    if (not isinstance(record, dict) or record.get("t") != "obs"
            or record.get("provider") != "claude"):
        return False
    payload = record.get("payload")
    if (not isinstance(payload, dict)
            or "resets_at" not in payload or "weekly_percent" not in payload):
        return False
    import _cctally_record
    return record.get("src") in _cctally_record._CLAUDE_OBS_SRCS


def marked_observation_id(record) -> str | None:
    """The id of a Claude usage observation that carries the close-policy
    marker, or None."""
    if (is_claude_usage(record)
            and _kernel.CLOSE_POLICY_KEY in record["payload"]):
        return record.get("id")
    return None


def project_close_rule(conn: sqlite3.Connection, record) -> None:
    """Record ``record`` as the journal's first marked observation, unless
    one is recorded already. The caller offers every admitted raw record in
    journal order, before it decides whether to derive it, so live ingest, a
    rebuild and a scratch replay change rule at the same observation."""
    observation_id = marked_observation_id(record)
    if observation_id is not None:
        conn.execute(
            "INSERT OR IGNORE INTO five_hour_close_rule (id, observation_id) "
            "VALUES (1, ?)", (observation_id,))


def close_rule_active(conn: sqlite3.Connection) -> bool:
    """Whether the window-end rule applies to the record being derived: the
    row appears in journal order, so it is there from the first marked
    observation on, for marked and unmarked records alike."""
    return conn.execute(
        "SELECT 1 FROM five_hour_close_rule").fetchone() is not None


def reading_boundary(conn: sqlite3.Connection, *, account_key: str,
                     five_hour_window_key: int) -> int | None:
    """The epoch from which a reading of an existing block no longer counts:
    its stored reset, or the first observation of a higher-key window of the
    account when that came first. None without a block or under the
    historical rule."""
    if not close_rule_active(conn):
        return None
    row = conn.execute(
        "SELECT unixepoch(five_hour_resets_at) FROM five_hour_blocks "
        " WHERE account_key = ? AND five_hour_window_key = ?",
        (account_key, int(five_hour_window_key))).fetchone()
    if row is None:
        return None
    successor = conn.execute(
        "SELECT MIN(unixepoch(first_observed_at_utc)) "
        "  FROM five_hour_block_openings "
        " WHERE account_key = ? AND five_hour_window_key > ?",
        (account_key, int(five_hour_window_key))).fetchone()[0]
    return min((epoch for epoch in (row[0], successor) if epoch is not None),
               default=None)


class MembershipIndex:
    """The memberships one cycle or replay has read, by request (#876).

    Each distinct membership is read and split once and gets a slot. Slots are
    named by content and only ever added, so a membership that was replaced,
    rolled back or belongs to a block that opened again simply stops being
    asked for: what applies now is always decided from the stats rows."""

    def __init__(self) -> None:
        self._slots: dict[tuple, int] = {}
        #: width -> digest -> its slot, or a tuple when several hold it.
        self.holders: dict[int, dict[bytes, int | tuple[int, ...]]] = {}

    def slot(self, width: int, name, digests) -> int:
        """The slot of the membership ``name`` (unique for its content),
        which ``digests()`` reads when it is new."""
        slot = self._slots.get((width, name))
        if slot is None:
            slot = len(self._slots)
            new = dict.fromkeys(digests(), slot)
            holders = self.holders.setdefault(width, {})
            for digest in holders.keys() & new.keys():
                known = holders[digest]
                new[digest] = (
                    known if isinstance(known, tuple) else (known,)) + (slot,)
            holders.update(new)
            self._slots[width, name] = slot
        return slot


@dataclass(frozen=True)
class HeldRequests:
    """The keyed requests other closed blocks of an account counted."""

    #: The memberships' identities, for a memo of totals computed without them.
    key: tuple
    _index: MembershipIndex
    #: The index's slots that count for this answer.
    _slots: frozenset[int]
    #: Window keys of window-end closes whose membership cannot be read. Their
    #: account makes no further window-end close.
    unreadable: tuple[int, ...] = ()

    def holds(self, msg_id, req_id) -> bool:
        if not self._slots:
            return False
        digest = _kernel.member_digest(msg_id, req_id)
        if digest is None:
            return False
        for width, holders in self._index.holders.items():
            slot = holders.get(digest[:width])
            if slot is not None and (
                    not self._slots.isdisjoint(slot)
                    if isinstance(slot, tuple) else slot in self._slots):
                return True
        return False


def held_requests(conn: sqlite3.Connection, ctx, account_key: str, *,
                  window_key: int, not_before: int | None) -> HeldRequests:
    """What a total of the account's block ``window_key`` leaves out: every
    request another closed block of the account holds, plus those of closes
    the journal already has past this cycle's end (``ctx.owed_closes``).
    ``not_before`` limits the closed blocks to those whose reset is at or
    after that epoch. Every call reads which closes apply now; the requests
    themselves are read once per cycle or replay (``ctx.memberships``)."""
    index = getattr(ctx, "memberships", None)
    if index is None:
        index = MembershipIndex()
    key: list = []
    slots = set()
    unreadable = []
    for block, other_key, width, name, provenance in conn.execute(
        "SELECT b.id, b.five_hour_window_key, m.width, m.fingerprint, "
        "       CASE WHEN m.block_id IS NULL "
        "            THEN b.pricing_provenance_json END "
        "  FROM five_hour_blocks b "
        "  LEFT JOIN five_hour_block_members m ON m.block_id = b.id "
        " WHERE b.account_key = ? AND b.is_closed = 1 "
        "   AND b.five_hour_window_key != ? "
        # A key is within minutes of its reset: this only spares an open
        # projection the walk over every older block.
        "   AND b.five_hour_window_key >= ? "
        "   AND (? IS NULL OR unixepoch(b.five_hour_resets_at) >= ?) "
        # A historical close has no membership and needs none.
        "   AND (m.block_id IS NOT NULL "
        "        OR instr(b.pricing_provenance_json, ?) > 0)",
        (account_key, int(window_key),
         0 if not_before is None else not_before - 24 * 3600,
         not_before, not_before, _kernel.COST_BASIS_WINDOW_END),
    ).fetchall():
        if width is None:
            if (_kernel.cost_basis(True, provenance)
                    == _kernel.COST_BASIS_WINDOW_END):
                unreadable.append(other_key)
            continue
        key.append((block, width, name))
        slots.add(index.slot(width, name, lambda: _kernel.split_digests(
            width, conn.execute(
                "SELECT requests FROM five_hour_block_members "
                " WHERE block_id = ?", (block,)).fetchone()[0])))
    owed = getattr(ctx, "owed_closes", None) or {}
    for other_key, members in owed.get(account_key, ()):
        if members is None or other_key == window_key:
            continue
        key.append(("owed", members.width, hash(members.digests)))
        slots.add(index.slot(
            members.width, members.digests, lambda: members.digests))
    return HeldRequests(
        tuple(key), index, frozenset(slots), tuple(unreadable))


def held_beside_open_block(conn: sqlite3.Connection, ctx, account_key: str, *,
                           window_key: int,
                           block_start: dt.datetime) -> HeldRequests:
    """`held_requests` for an open block's provisional totals, which look
    back a day only."""
    return held_requests(
        conn, ctx, account_key, window_key=window_key,
        not_before=int(block_start.timestamp()) - OPEN_MEMBERSHIP_SECONDS)


def replace_block_members(conn: sqlite3.Connection, block_id: int,
                          close_event) -> None:
    """Set ``block_id``'s stored membership to the one ``close_event``
    carries, or to none for a historical close, a damaged membership, or no
    close at all (None). Called wherever a close's child rows are replaced,
    so the membership and the close stay one record."""
    pricing = ((close_event or {}).get("payload") or {}).get("_pricing")
    members = (_kernel.decode_members(pricing.get("members"))
               if isinstance(pricing, dict) else None)
    if members is None:
        conn.execute("DELETE FROM five_hour_block_members WHERE block_id = ?",
                     (int(block_id),))
        return
    requests = b"".join(members.digests)
    conn.execute(
        "INSERT INTO five_hour_block_members "
        "(block_id, width, count, fingerprint, requests)"
        " VALUES (?, ?, ?, ?, ?) ON CONFLICT(block_id) DO UPDATE SET"
        " width = excluded.width, count = excluded.count,"
        " fingerprint = excluded.fingerprint, requests = excluded.requests",
        (int(block_id), members.width, members.count,
         hashlib.sha256(requests).digest()[:16], requests))


def owed_closes(start, high_water) -> dict[str, list]:
    """The five-hour closes in the unread journal range past a cycle's end,
    as ``account -> [(window key, membership or None)]``. A crash can leave a
    close there that no index has applied, so its account closes nothing in
    this cycle and no total counts a request it holds."""
    import _cctally_journal
    import _lib_journal

    owed: dict[str, list] = {}
    for _segment, _offset, raw in _cctally_journal._read_range(
            start, high_water):
        record = _lib_journal.decode_line(raw)
        if record is None or record.get("t") not in ("evt", "correction"):
            continue
        payload = record.get("payload")
        if (not isinstance(payload, dict)
                or payload.get("kind") != "five_hour_block_close"):
            continue
        pricing = payload.get("_pricing")
        owed.setdefault(payload.get("account_key"), []).append((
            payload.get("five_hour_window_key"),
            _kernel.decode_members(pricing.get("members"))
            if isinstance(pricing, dict) else None))
    return owed


# -- the certified source (spec 4.4) ----------------------------------------


@dataclass(frozen=True)
class PreparedSource:
    """A finished Claude accounting sync that closes may read behind."""

    #: The journal's end before the sync began. Only an observation below it
    #: may trigger a close: every transcript line written before that
    #: observation was there for the sync to read.
    high_water: tuple[str, int]
    #: The walk verdict tolerates orphaned rows, so the pinned snapshot must
    #: still have ``generation``: a prune since then removed owned usage.
    residual: bool
    generation: str | None


@dataclass
class CertifiedSource:
    """One pinned read transaction on the cache, for every close of a cycle."""

    conn: sqlite3.Connection
    high_water: tuple[str, int]

    def covers(self, coordinate) -> bool:
        """Whether the record ending at ``coordinate`` may trigger a close."""
        import _cctally_journal
        key = _cctally_journal.journal_coordinate_key
        return coordinate is not None and key(coordinate) <= key(
            self.high_water)

    def ready_for(self, block_start_epoch: int) -> bool:
        """Whether no transcript that could hold the window's usage is
        waiting to be read again (#1193). One last written before the window
        opened cannot hold any."""
        import _cctally_cache
        if not _cctally_cache._claude_deferred_column_present(self.conn):
            return True
        mtime = _cctally_cache._CLAUDE_MARKER_OBSERVED.index("st_mtime_ns")
        for (text,) in self.conn.execute(
                "SELECT deferred_incarnation FROM session_files "
                " WHERE deferred_incarnation IS NOT NULL"):
            marker = _cctally_cache._decode_claude_deferred_marker(text)
            if (marker is None or marker["observed"][mtime]
                    >= block_start_epoch * 1_000_000_000):
                return False
        return True

    def entries(self, start: dt.datetime, reset: dt.datetime,
                account_key: str) -> list:
        import _cctally_cache
        return list(_cctally_cache._iter_claude_session_entries(
            self.conn, start, reset, account_key=account_key,
            with_request_ids=True))

    def close(self) -> None:
        self.conn.close()


def prepare_close_source(conn: sqlite3.Connection | None = None
                         ) -> PreparedSource | None:
    """Sync the Claude cache for the closes the next ingest cycle may owe, or
    None when it owes none or the sync cannot be certified; nothing closes
    then. The caller holds no stats lock. ``conn`` is a caller's own stats
    connection; one inside a transaction gets no source."""
    import _cctally_journal
    import _cctally_store

    if conn is not None and conn.in_transaction:
        return None
    stats = conn if conn is not None else (
        _cctally_store.stats_open_readonly_failfast())
    if stats is None:
        return None
    try:
        high_water = _close_owed_through(stats)
    except (sqlite3.Error, OSError, _cctally_journal.JournalError):
        return None
    finally:
        if conn is None:
            stats.close()
    return None if high_water is None else _certified_sync(high_water)


def _close_owed_through(conn: sqlite3.Connection) -> tuple[str, int] | None:
    """The journal's safe end when an unread observation up to it could close
    a block, else None."""
    import _cctally_journal
    import _lib_accounts
    import _lib_journal

    now = int(_cctally_core._command_as_of().timestamp())
    accounts = {row[0] for row in conn.execute(
        "SELECT DISTINCT account_key FROM five_hour_blocks "
        " WHERE is_closed = 0 AND unixepoch(five_hour_resets_at) + ? <= ?",
        (_kernel.FIVE_HOUR_SETTLEMENT_SECONDS, now))}
    if not accounts:
        return None
    high_water = _cctally_journal.journal_safe_high_water()
    if high_water is None:
        return None
    cursor = _cctally_journal._cursor_line_boundary(
        _cctally_journal._read_cursor(conn), high_water)
    for _segment, _offset, raw in _cctally_journal._read_range(
            cursor, high_water):
        record = _lib_journal.decode_line(raw)
        # A block closes only on its own account's observation, so another
        # account's block pending for days costs no sync.
        if is_claude_usage(record) and (
                record.get("account") or _lib_accounts.UNATTRIBUTED) in accounts:
            return high_water
    return None


def _walk_state(conn: sqlite3.Connection) -> tuple[bool, bool, str | None]:
    """``(a finished walk vouches for the cache, it tolerates orphans, the
    accounting generation)``."""
    import _cctally_cache
    import _lib_ingest_frontier

    stored = dict(conn.execute(
        "SELECT key, value FROM cache_meta WHERE key IN (?, ?)",
        (_lib_ingest_frontier.CLAUDE_WALK_ORPHAN_RESIDUAL_KEY,
         _cctally_cache.CLAUDE_ACCOUNTING_GENERATION_KEY)).fetchall())
    return (_cctally_cache.claude_walk_verdict_present(conn),
            _lib_ingest_frontier.CLAUDE_WALK_ORPHAN_RESIDUAL_KEY in stored,
            stored.get(_cctally_cache.CLAUDE_ACCOUNTING_GENERATION_KEY))


def _certified_sync(high_water: tuple[str, int]) -> PreparedSource | None:
    """One ordinary Claude accounting sync, and what it certifies."""
    import _cctally_cache as cache

    conn = None
    try:
        conn = cache.open_cache_db()
        # Read before the sync, so a prune that follows it cannot hide
        # between the sync's commit and this read.
        _present, residual_before, generation = _walk_state(conn)
        result, conn = cache._run_cache_operation_with_recovery(
            conn,
            lambda active: cache.discovery_sync(
                active, "claude", "accounting", role="one_shot",
                sync_fn=lambda c, **kw: cache.sync_cache(c, **kw)),
            origin="claude.five_hour_close.sync")
        if not sync_is_certified(result.plan_mode, result.stats):
            return None
        _present, residual, _generation = _walk_state(conn)
    except Exception as exc:
        # Whatever the cache's trouble, the observation is still recorded.
        if not isinstance(exc, cache.ClaudeCacheBusy):
            _note(f"cache sync failed, no block closes now: {exc}")
        return None
    finally:
        if conn is not None:
            conn.close()
    return PreparedSource(high_water, residual or residual_before, generation)


def sync_is_certified(mode: str, stats) -> bool:
    """Whether a Claude accounting sync read every transcript in full. The
    frontier's own test accepts any ``caught_up`` result, so the outcomes that
    leave usage unread are checked here in every mode."""
    import _lib_ingest_frontier
    return (_lib_ingest_frontier.provider_sync_certifiable(mode, stats)
            and not any(getattr(stats, name, 0) for name in (
                "lock_contended", "barrier_retry", "files_failed",
                "files_skipped_replaced", "files_deferred_torn",
                "files_raced")))


def pin_close_source(prepared: PreparedSource | None
                     ) -> CertifiedSource | None:
    """Pin one read-only snapshot of the cache behind ``prepared``, without a
    flock, or None when the cache changed under the certificate. The caller
    closes it."""
    if prepared is None:
        return None
    conn = None
    try:
        conn = sqlite3.connect(
            pathlib.Path(_cctally_core.CACHE_DB_PATH).resolve().as_uri()
            + "?mode=ro", uri=True, timeout=5.0)
        conn.execute("BEGIN")
        present, _residual, generation = _walk_state(conn)
        if present and not (
                prepared.residual and generation != prepared.generation):
            return CertifiedSource(conn, prepared.high_water)
    except (sqlite3.Error, OSError) as exc:
        _note(f"cache unavailable, no block closes now: {exc}")
    if conn is not None:
        conn.close()
    return None


# -- the close (spec 4.2, 4.3) ----------------------------------------------


def _note(message: str) -> None:
    print(f"[5h-close] {message}", file=sys.stderr)


def close_due_five_hour_blocks(ctx, record, *, account_key: str,
                               captured_at: str) -> int:
    """Close every block of ``account_key`` whose reset is at least the
    settlement time before ``captured_at``, the clock of the observation
    ``record``, and return how many closed. Live ingest only: a replay
    applies the closes the journal retained and never decides one. Without a
    certified source for this observation the blocks stay pending."""
    conn, source = ctx.conn, ctx.close_source
    if (source is None or not source.covers(ctx.record_coordinate)
            or account_key in ctx.owed_closes or not close_rule_active(conn)):
        return 0
    import _cctally_quarantine
    import _cctally_record
    if not _cctally_quarantine.quarantine_gate(
            ctx, account_key)["fiveHour"].allowed:
        return 0
    import _cctally_five_hour
    due = conn.execute(
        "SELECT id, five_hour_window_key, block_start_at, "
        "       five_hour_resets_at, pricing_provenance_json "
        "  FROM five_hour_blocks "
        " WHERE account_key = ? AND is_closed = 0 "
        "   AND unixepoch(five_hour_resets_at) + ? <= unixepoch(?) "
        " ORDER BY five_hour_window_key",
        (account_key, _kernel.FIVE_HOUR_SETTLEMENT_SECONDS, captured_at),
    ).fetchall()
    closed = 0
    for block in due:
        if _cctally_five_hour.is_block_protected(
                ctx.pricing_answer, block["pricing_provenance_json"]):
            # #1185: closed here it would keep the older price for good. A
            # process with the current prices closes it.
            continue
        # Read again for each block: the one before it now holds requests.
        held = held_requests(
            conn, ctx, account_key,
            window_key=int(block["five_hour_window_key"]), not_before=None)
        if held.unreadable:
            _note(f"the record of closed block {held.unreadable[0]} does not "
                  "say which requests it counted, so its account's later "
                  "blocks stay open. If only stats.db lost that record, "
                  "`cctally db rebuild --db stats` restores it.")
            break
        closed += _close_block(
            ctx, record, block, source=source, held=held,
            account_key=account_key, captured_at=captured_at)
    if closed:
        _cctally_record.mark_account_open_blocks_dirty(conn, ctx, account_key)
    return closed


def _close_block(ctx, record, block, *, source: CertifiedSource,
                 held: HeldRequests, account_key: str,
                 captured_at: str) -> bool:
    """Close one due block with everything its window owns, and journal it.
    False leaves it pending, exactly as it was."""
    import _cctally_five_hour
    import _cctally_journal
    import _cctally_record

    conn, block_id = ctx.conn, int(block["id"])
    window_key = int(block["five_hour_window_key"])
    try:
        start, reset = (
            _cctally_core.parse_iso_datetime(
                block[column], f"five_hour_blocks.{column}"
            ).astimezone(dt.timezone.utc)
            for column in ("block_start_at", "five_hour_resets_at"))
        windows = _cctally_record._five_hour_ownership_windows(
            conn, account_key=account_key, target_key=window_key,
            target_start=start, target_reset=reset,
            load_start=start, load_end=reset, strict=True)
    except (sqlite3.DatabaseError, ValueError) as exc:
        _note(f"block {window_key} stays open, its window or an overlapping "
              f"one is unreadable: {exc}")
        return False
    if not source.ready_for(int(start.timestamp())):
        return False
    conn.execute("SAVEPOINT five_hour_close")
    _cctally_record._refresh_open_five_hour_block(
        conn, ctx, account_key, window_key, as_of=captured_at,
        accounting=False)
    evidence: dict = {}
    owned: list = []
    totals = _cctally_record._compute_block_totals(
        start, reset, owner_key=window_key, windows=windows,
        population="account", account_key=account_key, held=held,
        entries=source.entries(start, reset, account_key),
        pricing_evidence=evidence, owned_entries=owned)
    _cctally_five_hour.store_open_block_accounting(
        conn, block_id=block_id, window_key=window_key,
        account_key=account_key, totals=totals,
        pricing_provenance_json=_cctally_record
        ._block_pricing_provenance_json(
            evidence, cost_basis=_kernel.COST_BASIS_WINDOW_END))
    conn.execute(
        "UPDATE five_hour_blocks SET is_closed = 1, "
        "       last_updated_at_utc = ? WHERE id = ?",
        (captured_at, block_id))
    frozen = _cctally_journal.freeze_window_end_close(
        ctx, block_id,
        members_newest_first=[
            digest for entry in reversed(owned)
            if (digest := _kernel.member_digest(
                entry.msg_id, entry.req_id)) is not None],
        closed_by={"id": record["id"], "segment": ctx.record_start[0],
                   "offset": ctx.record_start[1]})
    if frozen is None:
        conn.execute("ROLLBACK TO five_hour_close")
        _note(f"block {window_key} stays open, its record is larger than "
              "a journal line may be")
    conn.execute("RELEASE five_hour_close")
    return frozen is not None


# -- a retained close in a replay (spec 4.2) ---------------------------------


class RetainedCloses:
    """The effective window-end closes one scratch replay applies. A replay
    never decides a close: each one lands when the replay finishes the
    observation its ``closedBy`` names, or at its own journal position when
    that observation is not run, or not at that coordinate."""

    def __init__(self, records) -> None:
        self._pending: dict[str, dict] = {}
        self._by_trigger: dict[str, list[tuple[tuple, str]]] = {}
        windows = set()
        for record in records:
            payload = (record or {}).get("payload") or {}
            if not _kernel.is_window_end_close(payload):
                continue
            windows.add((payload.get("account_key"),
                         payload.get("five_hour_window_key")))
            self._pending[record["id"]] = record
            closed_by = payload["_pricing"].get("closedBy")
            if isinstance(closed_by, dict):
                self._by_trigger.setdefault(closed_by.get("id"), []).append((
                    (closed_by.get("segment"), closed_by.get("offset")),
                    record["id"]))
        #: Windows the historical rule may not close.
        self.windows = frozenset(windows)

    def names(self, observation_id) -> bool:
        return observation_id in self._by_trigger

    def closed_by(self, record, start) -> list[dict]:
        """The pending closes the observation ``record`` that starts at
        ``start`` caused, in the order live ingest makes them."""
        if start is None:
            return []
        return sorted(
            (self._pending[event_id]
             for coordinate, event_id in self._by_trigger.get(
                 record.get("id"), ())
             if coordinate == tuple(start) and event_id in self._pending),
            key=lambda close: close["payload"]["five_hour_window_key"])

    def pending(self, event_id) -> dict | None:
        return self._pending.get(event_id)

    def settle(self, close) -> None:
        self._pending.pop(close["id"], None)


def apply_retained_close(ctx, close) -> bool:
    """Close the open block ``close`` names, in the replay ``ctx`` runs: its
    readings come from the replay's own projection, its money, membership and
    clocks from ``close``. False when the replay holds no such open block."""
    import _cctally_journal
    import _cctally_record

    conn, payload = ctx.conn, close["payload"]
    account_key = payload["account_key"]
    window_key = int(payload["five_hour_window_key"])
    row = conn.execute(
        "SELECT id FROM five_hour_blocks "
        " WHERE account_key = ? AND five_hour_window_key = ? "
        "   AND is_closed = 0", (account_key, window_key)).fetchone()
    if row is None:
        return False
    block_id = int(row[0])
    closed_at = payload["last_updated_at_utc"]
    _cctally_record._refresh_open_five_hour_block(
        conn, ctx, account_key, window_key, as_of=closed_at,
        accounting=False)
    _cctally_journal._replace_block_children(
        conn, block_id, account_key, window_key, payload)
    conn.execute(
        "UPDATE five_hour_blocks SET is_closed = 1, last_updated_at_utc = ?, "
        "       total_input_tokens = ?, total_output_tokens = ?, "
        "       total_cache_create_tokens = ?, total_cache_read_tokens = ?, "
        "       total_cost_usd = ?, pricing_provenance_json = ? WHERE id = ?",
        (closed_at, *(payload[name] for name in (
            "total_input_tokens", "total_output_tokens",
            "total_cache_create_tokens", "total_cache_read_tokens",
            "total_cost_usd", "pricing_provenance_json")), block_id))
    ctx.window_end_closes[block_id] = payload["_pricing"]
    _cctally_journal.freeze_five_hour_block_close(ctx, block_id)
    _cctally_record.mark_account_open_blocks_dirty(conn, ctx, account_key)
    return True
