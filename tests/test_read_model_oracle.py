"""Projection oracle for the incremental read models (#862 T6, spec §7.2.2).

Every case builds a store through the real migrations, arms the feed through
the real owner phase, bootstraps both providers with the real applier
(``_cctally_read_model_apply``), applies one §8.2 mutation with real
statements so the 054 triggers feed it, and drives the projector. The
incrementally maintained projection must then equal, exactly, a fresh full
projection of the same final base rows (a second generation the projector
bootstraps under another pricing digest), table by table and row by row:
contributions, rollups, entry order, witnesses, sessions, memberships,
orphans, project activity, metadata classes, alias winners and crossing
marginals, in their canonical encodings. The fresh projection is also checked
against a direct recomputation from base rows (contribution groups and
rollups from the per-entry kernel, sessions and orphans by the aggregator's
rules, Codex attribution through the product's ``_codex_identity_map``).

Detects: a contribution, rollup or witness left stale or double counted by an
insert, correction, key-changing update, implicit ``REPLACE`` displacement or
delete; a witness not re-sought after its entry leaves; a session, project or
membership not moved when a ``session_files`` row changes; an orphan left
after its file appears; a Codex identity classified from stale thread or
alias rows; an alias winner not recomputed on a recency change; a mixed
conversation swap credited to the wrong conversation; a versioned scope
application visible to a reader at the old ``applied_seq`` before promotion;
a row with an unparseable timestamp that raises in the applier or is counted
although the cold readers never count it; and a crossing adjustment whose
cost grows with the root's block history.
"""
from __future__ import annotations

import datetime as dt
import itertools
import json
import os
import sqlite3
import time

import pytest

from conftest import load_script, redirect_paths


_LINES = itertools.count(1)
_PROJECTION_TABLES = (
    "accounting_contrib", "accounting_rollup", "claude_entry_order",
    "codex_entry_order", "claude_session_proj", "codex_session_proj",
    "claude_path_state", "accounting_membership", "claude_project_activity",
    "claude_orphan_paths", "codex_metadata_class", "codex_alias_winner",
    "codex_crossing_marginals")
_HIDDEN = {"generation", "v_from", "v_to"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_cache_db"]().close()
    import _cctally_core
    import _cctally_read_model_owner as owner
    import _cctally_read_model_apply as apply
    owner._FENCES.clear()
    apply.register()
    conn = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH),
                           isolation_level=None, timeout=10)
    conn.execute(
        "INSERT INTO cache_meta (key, value) VALUES"
        " ('claude_ingest_walk_complete', 't'),"
        " ('dashboard_codex_full_walk_complete', 't')"
        " ON CONFLICT(key) DO NOTHING")
    import _lib_pricing
    claude_model = sorted(
        _lib_pricing.current_pricing_snapshot().claude_pricing)[0]
    yield {"owner": owner, "apply": apply, "conn": conn, "mp": monkeypatch,
           "model": claude_model, "path": str(_cctally_core.CACHE_DB_PATH),
           "ns": ns}
    conn.close()
    owner.register_applier(None)
    owner._FENCES.clear()


# ── base writers ────────────────────────────────────────────────────────────

def _ts(minute: int) -> str:
    return f"2026-03-01T{minute // 60:02d}:{minute % 60:02d}:00.000Z"


def claude_entry(w, path, minute, tokens, *, account=None, model=None,
                 raw=None, line=None, ts=None, create=5, one_hour=2):
    line = next(_LINES) if line is None else line
    return w["conn"].execute(
        "INSERT INTO session_entries (source_path, line_offset, timestamp_utc,"
        " model, msg_id, req_id, input_tokens, output_tokens,"
        " cache_read_tokens, cache_create_tokens, cache_create_1h_tokens,"
        " cost_usd_raw, account_key)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 7, 3, ?, ?, ?, ?)",
        (path, line, _ts(minute) if ts is None else ts, model or w["model"],
         f"m{line}", f"r{line}", tokens, create, one_hour, raw,
         account)).lastrowid


def claude_file(w, path, session=None, project=None, account=None):
    w["conn"].execute(
        "INSERT INTO session_files (path, size_bytes, mtime_ns,"
        " last_byte_offset, last_ingested_at, session_id, project_path,"
        " account_key) VALUES (?, 0, 0, 0, 't', ?, ?, ?)"
        " ON CONFLICT(path) DO UPDATE SET session_id = excluded.session_id,"
        " project_path = excluded.project_path,"
        " account_key = excluded.account_key",
        (path, session, project, account))


def codex_entry(w, root, path, conversation, minute, tokens, *,
                account=None, model="gpt-5", cached=0, line=None, ts=None):
    line = next(_LINES) if line is None else line
    return w["conn"].execute(
        "INSERT INTO codex_session_entries (source_root_key, source_path,"
        " line_offset, conversation_key, session_id, account_key,"
        " timestamp_utc, model, input_tokens, cached_input_tokens,"
        " output_tokens, reasoning_output_tokens, total_tokens)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 11, 1, ?)",
        (root, path, line, conversation, f"s-{conversation}", account,
         _ts(minute) if ts is None else ts, model, tokens, cached,
         tokens + 11)).lastrowid


def codex_thread(w, root, conversation, native, path, *, cwd=None,
                 git_json=None, seen="2026-03-01T00:00:00Z", root_thread=None):
    w["conn"].execute(
        "INSERT INTO codex_conversation_threads (conversation_key,"
        " source_root_key, native_thread_id, root_thread_id, source_path,"
        " cwd, git_json, last_seen_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (conversation, root, native, root_thread or native, path, cwd,
         git_json, seen))


def codex_file(w, root, path, native, *, ingested="t", offset=0):
    w["conn"].execute(
        "INSERT INTO codex_session_files (path, size_bytes, mtime_ns,"
        " last_byte_offset, last_ingested_at, source_root_key,"
        " last_native_thread_id) VALUES (?, 0, 0, ?, ?, ?, ?)",
        (path, offset, ingested, root, native))


# ── projector driving and snapshots ─────────────────────────────────────────

def _owner_deadline(owner, seconds=30):
    """A tick deadline that is live on the owner's clock as well as the real
    one. A test may put the owner's ``time`` on a virtual clock that starts
    at 1000 s and jumps forward (the #1175 deadline case adds 3,700 s); a
    deadline taken from the real ``time.monotonic()`` alone is then already
    past whenever the host has been up for less than that, so every step
    yields ``working`` and the oracle reports a projector that never caught
    up (seen on both runners right after a power-outage reboot)."""
    return max(time.monotonic(), owner.time.monotonic()) + seconds


def drive(w, provider):
    owner = w["owner"]
    for _ in range(400):
        progress = owner.run_projector(
            w["conn"], provider, budget=owner.TxBudget(
                max_rows=512, max_bytes=1 << 20, max_ms=60_000),
            tick_deadline=_owner_deadline(owner))
        if progress.state != "working":
            return
    raise AssertionError(f"{provider} projector never caught up")


def arm_and_bootstrap(w):
    w["owner"].arm_owner_phase(w["conn"])
    for provider in ("claude", "codex"):
        drive(w, provider)
        assert w["owner"].active_generation(
            w["conn"], provider) is not None, provider


def snapshot(conn, generation, at):
    """Every projection row visible at ``at``, without version columns."""
    out = {}
    for table in _PROJECTION_TABLES:
        columns = [r[1] for r in conn.execute(
            "SELECT * FROM pragma_table_info(?)", (table,))
            if r[1] not in _HIDDEN]
        rows = conn.execute(
            f"SELECT {', '.join(columns)} FROM {table} WHERE generation = ?"
            " AND v_from <= ? AND (v_to IS NULL OR v_to > ?)",
            (generation, at, at)).fetchall()
        keyed = sorted((tuple(repr(v) for v in row) for row in rows))
        assert len(set(keyed)) == len(keyed), f"{table}: duplicate rows"
        out[table] = keyed
    return out


def served(w, provider):
    generation = w["owner"].active_generation(w["conn"], provider)
    return snapshot(w["conn"], generation.generation, generation.applied_seq)


def fresh(w, provider, ladders=None):
    """A fresh full projection of the current base rows: a second
    generation bootstrapped under another digest (and, for ``ladders``,
    the same crossing ladders built into it from scratch)."""
    owner = w["owner"]
    real = owner.pricing_digest
    w["mp"].setattr(owner, "pricing_digest",
                    lambda p: real(p) + ("-fresh" if p == provider else ""))
    digest = owner.pricing_digest(provider)
    drive(w, provider)
    generation = owner.active_generation(w["conn"], provider, digest)
    assert generation is not None
    if ladders:
        sync_ladders(w, ladders, generation=generation.generation)
        generation = owner.active_generation(w["conn"], provider, digest)
    w["mp"].setattr(owner, "pricing_digest", real)
    return snapshot(w["conn"], generation.generation, generation.applied_seq)


def _diff(a, b):
    lines = []
    for table in _PROJECTION_TABLES:
        left, right = set(a[table]), set(b[table])
        for row in sorted(left - right):
            lines.append(f"{table} incremental-only {row}")
        for row in sorted(right - left):
            lines.append(f"{table} fresh-only {row}")
    return "\n".join(lines[:40])


def sync_ladders(w, ladders, *, generation=None):
    """Hand the owner the crossing ladders a build demanded (``(block,
    partition)`` pairs) and run its ladder maintenance to completion."""
    owner = w["owner"]
    if generation is None:
        generation = owner.active_generation(w["conn"], "codex").generation
    owner.note_crossing_ladders(generation, ladders)
    # ``now`` inside the estate's blocks: a wall-clock ``now`` would expire
    # them, and every step would then rebuild them from scratch.
    import _lib_read_models as rm
    now = rm.parse_ts_us(_ts(240)) / 1e6
    for _ in range(100):
        if not owner.sync_crossing_ladders(
                w["conn"], budget=owner.TxBudget(max_rows=512,
                                                 max_bytes=1 << 20,
                                                 max_ms=60_000),
                deadline=_owner_deadline(owner), current_at=now):
            return
    raise AssertionError("the crossing ladders never converged")


def assert_oracle(w, provider, ladders=None):
    drive(w, provider)
    if ladders:
        sync_ladders(w, ladders)
    incremental = served(w, provider)
    again = fresh(w, provider, ladders)
    assert incremental == again, _diff(incremental, again)
    check_base(w, provider, again)
    return incremental


# ── direct base recomputation ───────────────────────────────────────────────

def _rows(table, snap, width=None):
    return [tuple(eval(v) for v in row) for row in snap[table]]  # noqa: S307


def check_base(w, provider, snap):
    import _lib_read_models as rm
    apply = w["apply"]
    conn = w["conn"]
    pricing = rm.default_pricing()
    operands = (apply.CLAUDE_OPERANDS if provider == "claude"
                else apply.CODEX_OPERANDS)
    table = apply.ENTRY_TABLES[provider]
    contrib = rm.claude_contrib if provider == "claude" else rm.codex_contrib
    groups, rollups = {}, {}
    entries = []
    refused = set()
    buckets = {}
    for row in conn.execute(f"SELECT id, {', '.join(operands)} FROM {table}"):
        image = dict(zip(("id", *operands), row))
        if provider == "codex" and not _codex_cold_usable(image):
            # The cold readers skip a row whose timestamp or token operand
            # their own parsers refuse, and count it as malformed when its
            # timestamp text falls inside a window.
            if isinstance(image["timestamp_utc"], str):
                refused.add((image["timestamp_utc"], str(image["id"])))
                bucket = (image["timestamp_utc"][:13], rm.refused_identity(
                    image["source_root_key"], image["conversation_key"],
                    image["source_path"]))
                buckets[bucket] = buckets.get(bucket, 0) + 1
            continue
        try:
            rm.parse_ts_us(image["timestamp_utc"])
        except ValueError:
            # The cold readers select entries by timestamp text range and
            # parse after; an unparseable timestamp contributes nothing.
            continue
        key, measures = contrib(image, pricing)
        entries.append((image, key, measures))
        groups[key] = groups[key].plus(measures) if key in groups else measures
        rkey = (key.provider, key.account_key, key.slot, key.model, key.speed,
                key.root_key, key.path_absolute)
        rollups[rkey] = (rollups[rkey].plus(measures) if rkey in rollups
                         else measures)

    def encoded(m):
        values = apply._measure_values(provider, m.count, m.first, m.last,
                                       m.tokens, m.money, m.raw_cost_count,
                                       m.fallback_priced)
        return tuple(repr(values[c]) for c in apply._MEASURE_COLUMNS)

    width = len(apply.CONTRIB_KEYS)
    got = {row[:width]: row[width:] for row in snap["accounting_contrib"]
           if eval(row[0]) == provider}  # noqa: S307
    want = {tuple(repr(v) for v in key): encoded(m)
            for key, m in groups.items()}
    assert got == want, "contributions differ from base rows"
    width = len(apply.ROLLUP_KEYS)
    got = {row[:width]: row[width:] for row in snap["accounting_rollup"]
           if eval(row[0]) == provider}  # noqa: S307
    want = {tuple(repr(v) for v in key): encoded(m)
            for key, m in rollups.items()}
    assert got == want, "rollups differ from base rows"
    if provider == "claude":
        _check_claude(conn, snap, entries)
        # #862 F3 (kernel 6): the per raw-project slot rollup (non-synthetic,
        # ``UNKNOWN`` without a project), the project session membership
        # (member = the session id, else the full path: the Projects walk's
        # identity) over sortable slot scopes, and the account-day presence
        # of every entry.
        projects, members, days = {}, {}, {}
        for image, key, measures in entries:
            day = (rm.day_scope(key.slot // rm.SLOTS_PER_DAY),
                   key.account_key)
            days[day] = days.get(day, 0) + 1
            if key.model == "<synthetic>":
                continue
            row = conn.execute(
                "SELECT session_id, project_path FROM session_files"
                " WHERE path = ?", (image["source_path"],)).fetchone()
            project = rm.UNKNOWN if row is None or row[1] is None else row[1]
            pkey = (rm.CLAUDE_PROJECT_ROLLUP, key.account_key, key.slot,
                    key.model, key.speed, project, key.path_absolute)
            projects[pkey] = (projects[pkey].plus(measures)
                              if pkey in projects else measures)
            member = (row[0] if row is not None and row[0]
                      else image["source_path"])
            mkey = (f"{project}\x1f{rm.slot_scope(key.slot)}", member)
            members[mkey] = members.get(mkey, 0) + 1
        width = len(apply.ROLLUP_KEYS)
        got = {row[:width]: row[width:] for row in snap["accounting_rollup"]
               if eval(row[0]) == rm.CLAUDE_PROJECT_ROLLUP}  # noqa: S307
        want = {tuple(repr(v) for v in key): encoded(m)
                for key, m in projects.items()}
        assert got == want, "project rollups differ from base rows"
        # #862 F2 (kernel 7): each non-synthetic contribution group's first
        # and last witness, a member of its project rollup key's scope, the
        # members the project rollup's witness re-seek reads.
        witnesses = {}
        for key, measures in groups.items():
            if key.model == "<synthetic>":
                continue
            row = conn.execute(
                "SELECT project_path FROM session_files WHERE path = ?",
                (key.source_path,)).fetchone()
            scope = rm.project_witness_scope(
                key.account_key, key.slot, key.model, key.speed,
                rm.UNKNOWN if row is None or row[0] is None else row[0],
                key.path_absolute)
            for which in ("first", "last"):
                witnesses[(scope, rm.project_witness_member(
                    which, getattr(measures, which), key.source_path))] = 1
        for kind, expected in ((rm.CLAUDE_PROJECT_SESSION_KIND, members),
                               (rm.CLAUDE_ACCOUNT_DAY_KIND, days),
                               (rm.CLAUDE_PROJECT_WITNESS_KIND, witnesses)):
            got = {(row[1], row[2]): row[3]
                   for row in _rows("accounting_membership", snap)
                   if row[0] == kind}
            assert got == expected, f"{kind} differs from base rows"
    else:
        _check_codex(conn, snap, entries)
        _check_crossings(snap, entries)
        got = {(row[1], row[2]) for row in _rows("accounting_membership", snap)
               if row[0] == apply.CODEX_REFUSED_KIND}
        assert got == refused, "refused Codex rows differ from base rows"
        got = {(row[1], row[2]): row[3]
               for row in _rows("accounting_membership", snap)
               if row[0] == apply.CODEX_REFUSED_BUCKET_KIND}
        assert got == buckets, (
            "refused Codex row counts per hour differ from base rows")
        # Every path of a session: its entries (refused ones included) and
        # the file alias naming it as its last session (#862 T10 I5e).
        want = {}
        for root, session, path in [*conn.execute(
                "SELECT source_root_key, session_id, source_path"
                " FROM codex_session_entries"), *conn.execute(
                "SELECT source_root_key, last_session_id, path"
                " FROM codex_session_files")]:
            if root and session and path:
                key = (f"{root}\x1f{session}", path)
                want[key] = want.get(key, 0) + 1
        got = {(row[1], row[2]): row[3]
               for row in _rows("accounting_membership", snap)
               if row[0] == apply.CODEX_SESSION_PATH_KIND}
        assert got == want, "Codex session paths differ from base rows"
        # #862 FR-D2 F5 (kernel 8): the accounts present per UTC day, the
        # merged reads' account seek (every counted entry).
        days = {}
        for _image, key, _measures in entries:
            day = (rm.day_scope(key.slot // rm.SLOTS_PER_DAY),
                   key.account_key)
            days[day] = days.get(day, 0) + 1
        got = {(row[1], row[2]): row[3]
               for row in _rows("accounting_membership", snap)
               if row[0] == rm.CODEX_ACCOUNT_DAY_KIND}
        assert got == days, "Codex account days differ from base rows"


def _codex_cold_usable(image):
    from _cctally_source_analytics import _codex_accounting_row_usable
    return bool(_codex_accounting_row_usable(
        image["timestamp_utc"], image["input_tokens"],
        image["cached_input_tokens"], image["output_tokens"],
        image["reasoning_output_tokens"], image["total_tokens"]))


def _check_crossings(snap, entries):
    """Each stored crossing marginal equals the base rows of its root, its
    partition (merged; a real account strictly; ``unattributed`` for NULL
    and the sentinel) and its interval ``(previous end, end]`` in physical
    ``(ts_us, source_path, line_offset)`` order, the previous end being the
    block partition's preceding row in ``(end, crossing key)`` order."""
    import _lib_read_models as rm
    blocks = {}
    for row in _rows("codex_crossing_marginals", snap):
        block, partition, key, ts, path, offset = row[:6]
        blocks.setdefault((block, partition), []).append(
            ((ts, path, offset), key, row[6:]))
    for (block, partition), rows in blocks.items():
        rows.sort(key=lambda item: (item[0], item[1]))
        root = block.split("\x1f", 1)[0]
        previous = None
        for end, key, stored in rows:
            if previous is not None:
                members = [m for image, k, m in entries
                           if k.root_key == root
                           and rm.crossing_partition_admits(
                               partition, image["account_key"])
                           and previous < (m.first[0],
                                           str(image["source_path"]),
                                           int(image["line_offset"]))
                           <= end]
                tokens = [sum(m.tokens[lane] for m in members) for lane in (
                    "input", "cached_input", "output", "reasoning_output",
                    "reported_total")]
                money = {lane: sum((m.money[lane] for m in members),
                                   rm.ExactSum())
                         for lane in rm.CODEX_MONEY_LANES}
                assert list(stored[:5]) == tokens, (block, partition, key)
                assert rm.decode_lanes(stored[5]) == money, (block, key)
            previous = end


def _check_claude(conn, snap, entries):
    import _cctally_cache
    sessions = {}
    orphans = {}
    for image, key, measures in entries:
        path = image["source_path"]
        row = conn.execute("SELECT session_id, project_path FROM session_files"
                           " WHERE path = ?", (path,)).fetchone()
        if row is None:
            orphans[path] = orphans.get(path, 0) + 1
        if key.model == "<synthetic>":
            continue
        stem = os.path.splitext(os.path.basename(path))[0]
        session = stem if row is None or row[0] is None else row[0]
        project = None if row is None else row[1]
        item = sessions.setdefault(session, {"n": 0, "first": None,
                                             "last": None, "proj": None,
                                             "earliest": None})
        item["n"] += 1
        item["first"] = min(filter(None, (item["first"], measures.first)))
        item["last"] = max(filter(None, (item["last"], measures.last)))
        if project is not None and (item["proj"] is None
                                    or measures.last > item["proj"][1]):
            item["proj"] = (project, measures.last)
        if item["earliest"] is None or measures.first < item["earliest"][1]:
            item["earliest"] = (path, measures.first)
    got = {}
    for row in _rows("claude_session_proj", snap):
        got[row[0]] = (row[1], row[3], (row[4], row[5]), (row[6], row[7]))
    want = {}
    for session, item in sessions.items():
        project = item["proj"][0] if item["proj"] else \
            _cctally_cache._decode_escaped_cwd(os.path.basename(
                os.path.dirname(item["earliest"][0])))
        want[session] = (project, item["n"], item["first"], item["last"])
    assert got == want, "sessions differ from base rows"
    got = {row[0]: row[1] for row in _rows("claude_orphan_paths", snap)}
    assert got == orphans, "orphans differ from base rows"


def _check_codex(conn, snap, entries):
    from types import SimpleNamespace
    import _cctally_dashboard_sources as sources
    import _lib_read_models as rm
    accounting = [SimpleNamespace(
        source_root_key=image["source_root_key"],
        conversation_key=image["conversation_key"],
        source_path=image["source_path"]) for image, _k, _m in entries]
    decided = sources._codex_identity_map(conn, accounting)
    got = {}
    for row in _rows("codex_metadata_class", snap):
        root, conversation, path, _health, project = row[:5]
        identity = ("" if root == rm.UNKNOWN else root,
                    "" if conversation == rm.UNKNOWN else conversation, path)
        got[identity] = None if project == rm.UNKNOWN else project
    want = {identity: item["project_key"] for identity, item in
            decided.items()}
    assert got == want, "Codex attribution differs from the product map"
    sessions = {}
    for image, key, measures in entries:
        ident = (key.root_key, key.source_path)
        n, first, last = sessions.get(ident, (0, None, None))
        sessions[ident] = (n + 1, min(filter(None, (first, measures.first))),
                           max(filter(None, (last, measures.last))))
    got = {(row[0], row[1]): (row[5], (row[6], row[7]), (row[8], row[9]))
           for row in _rows("codex_session_proj", snap)}
    assert got == sessions, "Codex sessions differ from base rows"


# ── Claude mutations (§8.2) ─────────────────────────────────────────────────

def _claude_base(w, accounts):
    claude_file(w, "/p/-Users-a-proj/s1.jsonl", "S1", "/Users/a/proj")
    claude_file(w, "/p/-Users-a-proj/s2.jsonl", "S2", None)
    for i, account in enumerate(accounts):
        claude_entry(w, "/p/-Users-a-proj/s1.jsonl", 10 + i, 100 + i,
                     account=account)
        claude_entry(w, "/p/-Users-a-proj/s2.jsonl", 20 + i, 200 + i,
                     account=account, raw=0.5)
        claude_entry(w, "/p/-Users-b-orphan/o.jsonl", 30 + i, 300 + i,
                     account=account)
    claude_entry(w, "/p/-Users-a-proj/s1.jsonl", 40, 9, model="<synthetic>")


def _first_id(w, path):
    return w["conn"].execute(
        "SELECT id FROM session_entries WHERE source_path = ?"
        " ORDER BY timestamp_utc, id LIMIT 1", (path,)).fetchone()[0]


CLAUDE_CASES = {
    "insert": lambda w: [
        claude_entry(w, "/p/-Users-a-proj/s1.jsonl", 5, 1, account="acct-b"),
        claude_entry(w, "rel/s3.jsonl", 100, 2)],
    "id_stable_correction": lambda w: w["conn"].execute(
        "UPDATE session_entries SET input_tokens = input_tokens + 1000,"
        " cost_usd_raw = 1.25 WHERE source_path LIKE '%s2.jsonl'"),
    "stamp_only_update": lambda w: w["conn"].execute(
        "UPDATE session_entries SET mutation_seq = 77"),
    "delete_witnesses": lambda w: w["conn"].execute(
        "DELETE FROM session_entries WHERE id IN (?, ?)",
        (_first_id(w, "/p/-Users-a-proj/s1.jsonl"),
         _first_id(w, "/p/-Users-b-orphan/o.jsonl"))),
    "key_changing_replace": lambda w: w["conn"].execute(
        "UPDATE OR REPLACE session_entries SET line_offset = (SELECT"
        " line_offset FROM session_entries AS other WHERE other.source_path ="
        " session_entries.source_path AND other.id != session_entries.id"
        " ORDER BY other.id LIMIT 1) WHERE id = ?",
        (_first_id(w, "/p/-Users-a-proj/s2.jsonl"),)),
    "insert_or_replace": lambda w: w["conn"].execute(
        "INSERT OR REPLACE INTO session_entries (source_path, line_offset,"
        " timestamp_utc, model, msg_id, req_id, input_tokens, output_tokens)"
        " SELECT source_path, line_offset, timestamp_utc, model, 'mx', 'rx',"
        " 5, 5 FROM session_entries WHERE id = ?",
        (_first_id(w, "/p/-Users-a-proj/s1.jsonl"),)),
    "session_moves": lambda w: claude_file(
        w, "/p/-Users-a-proj/s2.jsonl", "S1", "/Users/a/other"),
    "orphan_gains_file": lambda w: claude_file(
        w, "/p/-Users-b-orphan/o.jsonl", None, "/Users/b"),
    "file_removed": lambda w: w["conn"].execute(
        "DELETE FROM session_files WHERE path LIKE '%s1.jsonl'"),
    "account_reassignment": lambda w: w["conn"].execute(
        "UPDATE session_entries SET account_key = 'acct-b'"
        " WHERE account_key IS NULL"),
    "resumed_session_projectless_latest": lambda w: [
        claude_file(w, "/p/-Users-c/s4.jsonl", "S1", None),
        claude_entry(w, "/p/-Users-c/s4.jsonl", 500, 3)],
}


@pytest.mark.parametrize("order", ["forward", "reverse"])
@pytest.mark.parametrize("case", sorted(CLAUDE_CASES))
def test_claude_incremental_equals_fresh(world, case, order):
    accounts = ["acct-a", "acct-b", None]
    _claude_base(world, accounts if order == "forward" else accounts[::-1])
    arm_and_bootstrap(world)
    before = served(world, "claude")
    CLAUDE_CASES[case](world)
    after = assert_oracle(world, "claude")
    if case != "stamp_only_update":
        assert after != before, "the mutation changed no projection"


def _mixed_ts(seconds):
    moment = dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc) + dt.timedelta(
        seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


#: Paths of three projects and an orphan inside ONE Claude rollup key (one
#: account, slot, model and speed), their witnesses interleaved.
_MIXED = {"a1": ("/p/-Users-a/a1.jsonl", "A1", "/Users/a"),
          "b1": ("/p/-Users-b/b1.jsonl", "B1", "/Users/b"),
          "a2": ("/p/-Users-a/a2.jsonl", "A2", "/Users/a"),
          "c1": ("/p/-Users-c/c1.jsonl", "C1", None),
          "o1": ("/p/-Users-o/o1.jsonl", None, None)}
#: Instants in seconds after the first slot's start: every path has entries
#: in slot 0, and a1, a2 and b1 in slot 1 too (two groups each).
_MIXED_SECONDS = {"b1": (10, 400, 950), "a1": (20, 300, 500, 1000),
                  "o1": (30, 600), "a2": (40, 200, 700, 1100),
                  "c1": (50, 800)}


def _claude_mixed_base(w):
    for name, (path, session, project) in _MIXED.items():
        if session is not None:
            claude_file(w, path, session, project)
        for seconds in _MIXED_SECONDS[name]:
            claude_entry(w, path, 0, seconds, account="acct-a",
                         ts=_mixed_ts(seconds))


def _mixed_id(w, name, seconds):
    return w["conn"].execute(
        "SELECT id FROM session_entries WHERE source_path = ?"
        " AND timestamp_utc = ?",
        (_MIXED[name][0], _mixed_ts(seconds))).fetchone()[0]


def _mixed_delete(name, seconds):
    return lambda w: w["conn"].execute(
        "DELETE FROM session_entries WHERE id = ?",
        (_mixed_id(w, name, seconds),))


MIXED_CASES = {
    # project A's first witness (a1 at 20), then its last (a2 at 700)
    "delete_project_first": _mixed_delete("a1", 20),
    "delete_project_last": _mixed_delete("a2", 700),
    "delete_project_interior": _mixed_delete("a1", 300),
    "delete_path_whole": lambda w: w["conn"].execute(
        "DELETE FROM session_entries WHERE source_path = ?",
        (_MIXED["a1"][0],)),
    "early_insert": lambda w: claude_entry(
        w, _MIXED["a2"][0], 0, 1, account="acct-a", ts=_mixed_ts(5)),
    "append": lambda w: claude_entry(
        w, _MIXED["b1"][0], 0, 1, account="acct-a", ts=_mixed_ts(890)),
    "update_first_witness": lambda w: w["conn"].execute(
        "UPDATE session_entries SET input_tokens = input_tokens + 9"
        " WHERE id = ?", (_mixed_id(w, "a1", 20),)),
    # a1 holds project A's first witness: A re-seeks, B gains it
    "project_change": lambda w: claude_file(
        w, _MIXED["a1"][0], "A1", "/Users/b"),
    "project_to_unknown": lambda w: claude_file(
        w, _MIXED["a2"][0], "A2", None),
    "orphan_gains_project": lambda w: claude_file(
        w, _MIXED["o1"][0], "O1", "/Users/a"),
    "file_removed": lambda w: w["conn"].execute(
        "DELETE FROM session_files WHERE path = ?", (_MIXED["b1"][0],)),
}


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("case", sorted(MIXED_CASES))
def test_claude_mixed_project_rollup_key_equals_fresh(world, case, deferred):
    """#862 F2/F3: several projects' paths share one Claude rollup key, so
    each project rollup row's witness re-seek must find its own project's
    surviving witness among the other projects' contributions. After a
    first-, last- or interior-witness delete, a whole-path delete, an early
    insert, an append, an update and a project change (in place, and
    ``deferred`` as a versioned scope recomputation one group a chunk),
    the incremental projection equals a fresh one. Detects: a project
    witness member left behind, never moved with its path, or a re-seek that
    returns another project's witness."""
    if deferred:
        world["mp"].setattr(world["apply"], "RECONCILE_GROUP_LIMIT", 0)
        world["mp"].setattr(world["apply"], "RECONCILE_CHUNK_GROUPS", 1)
    _claude_mixed_base(world)
    arm_and_bootstrap(world)
    before = served(world, "claude")
    MIXED_CASES[case](world)
    after = assert_oracle(world, "claude")
    assert after != before, "the mutation changed no projection"


@pytest.mark.parametrize("size", ["over-limit", "mid"])
def test_a_large_path_move_is_chunked_within_the_row_budget(world, size):
    """#862 F4: a path with more contribution groups than one in-place
    reconciliation may move (``RECONCILE_GROUP_LIMIT``) changes project and
    session; its versioned scope recomputation runs in several chunks, each
    writing within the D4 row budget, and the promoted projection equals a
    fresh one. Detects: the whole path moved in one unbounded transaction.
    ``mid`` (100 groups, about ten writes each) detects an in-place limit
    above what one D4 transaction can write."""
    import _lib_read_models as rm
    owner, apply = world["owner"], world["apply"]
    path = "/p/-Users-big/big.jsonl"
    claude_file(world, path, "BIG", "/Users/big")
    groups = apply.RECONCILE_GROUP_LIMIT + 88 if size == "over-limit" else 100
    base = dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc)
    for k in range(groups):
        claude_entry(world, path, 0, 1 + k, account="acct-a",
                     ts=(base + dt.timedelta(seconds=k * rm.SLOT_SECONDS))
                     .strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    arm_and_bootstrap(world)
    chunks = []
    real = apply.APPLIER.recompute_scope_chunk

    def counted(*args, **kwargs):
        stats = real(*args, **kwargs)
        chunks.append(stats.rows_written)
        return stats

    world["mp"].setattr(apply.APPLIER, "recompute_scope_chunk", counted)
    claude_file(world, path, "BIG2", "/Users/moved")
    drive(world, "claude")
    world["mp"].setattr(apply.APPLIER, "recompute_scope_chunk", real)
    budget = owner.TxBudget().max_rows
    assert len(chunks) > 1 and max(chunks) <= budget, (
        f"scope chunk rows written {chunks}: each transaction must stay "
        f"within the D4 row budget ({budget})")
    assert_oracle(world, "claude")


@pytest.mark.parametrize("size", ["over-limit", "mid"])
def test_a_large_codex_identity_move_is_chunked_within_the_row_budget(
        world, size):
    """#862 D4: a Codex identity whose project changes, spanning more slots
    than one in-place reconciliation may move (``over-limit``: more than the
    former 512-slot threshold, deferred and then recomputed in ONE chunk of
    about four rows a slot; ``mid``: 200 slots, moved in place in one
    transaction), runs its versioned scope recomputation in several chunks,
    each writing within the D4 row budget, and the promoted projection
    equals a fresh one. Detects: an identity move written in one
    transaction beyond the row budget."""
    import _lib_read_models as rm
    owner, apply = world["owner"], world["apply"]
    codex_thread(world, "R1", "c-big", "nb", "/r/big.jsonl", cwd="/w/big")
    codex_file(world, "R1", "/r/big.jsonl", "nb")
    slots = 600 if size == "over-limit" else 200
    base = dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc)
    for k in range(slots):
        codex_entry(world, "R1", "/r/big.jsonl", "c-big", 0, 10 + k,
                    account="acct-a",
                    ts=(base + dt.timedelta(seconds=k * rm.SLOT_SECONDS))
                    .strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    arm_and_bootstrap(world)
    chunks = []
    real = apply.APPLIER.recompute_scope_chunk

    def counted(*args, **kwargs):
        stats = real(*args, **kwargs)
        chunks.append(stats.rows_written)
        return stats

    world["mp"].setattr(apply.APPLIER, "recompute_scope_chunk", counted)
    world["conn"].execute(
        "UPDATE codex_conversation_threads SET cwd = '/w/moved'"
        " WHERE conversation_key = 'c-big'")
    drive(world, "codex")
    world["mp"].setattr(apply.APPLIER, "recompute_scope_chunk", real)
    budget = owner.TxBudget().max_rows
    assert len(chunks) > 1 and max(chunks) <= budget, (
        f"scope chunk rows written {chunks}: each transaction must stay "
        f"within the D4 row budget ({budget})")
    assert apply.CODEX_RECONCILE_SLOT_LIMIT <= (
        apply.CODEX_RECONCILE_CHUNK_SLOTS), (
        "an in-place identity move must never write more than one chunk")
    assert_oracle(world, "codex")


# ── Codex mutations (§8.2) ──────────────────────────────────────────────────

GIT = json.dumps({"repository_url": "https://example.invalid/r.git"})


def _codex_base(w, accounts):
    codex_thread(w, "R1", "c-healthy", "n1", "/r/a.jsonl", cwd="/w/a",
                 git_json=GIT)
    codex_file(w, "R1", "/r/a.jsonl", "n1")
    codex_file(w, "R1", "/r/child.jsonl", "n1")
    codex_thread(w, "R2", "c-other", "n2", "rel/b.jsonl", cwd="/w/b")
    codex_file(w, "R2", "rel/b.jsonl", "n2")
    for i, account in enumerate(accounts):
        codex_entry(w, "R1", "/r/a.jsonl", "c-healthy", 10 + i, 100 + i,
                    account=account, cached=150 if i == 0 else 0)
        codex_entry(w, "R1", "/r/a.jsonl", "c-bad", 10 + i, 50 + i,
                    account=account)
        codex_entry(w, "R1", "/r/child.jsonl", "c-child", 12 + i, 70,
                    account=account)
        codex_entry(w, "R2", "rel/b.jsonl", "c-other", 30 + i, 300 + i,
                    account=account)


def _swap(w):
    rows = w["conn"].execute(
        "SELECT id, conversation_key FROM codex_session_entries"
        " WHERE source_path = '/r/a.jsonl' AND timestamp_utc = ?"
        " ORDER BY id", (_ts(10),)).fetchall()
    (a, ca), (b, cb) = rows[:2]
    w["conn"].execute("UPDATE codex_session_entries SET conversation_key = ?"
                      " WHERE id = ?", (cb, a))
    w["conn"].execute("UPDATE codex_session_entries SET conversation_key = ?"
                      " WHERE id = ?", (ca, b))


CODEX_CASES = {
    "tier_correction": lambda w: w["conn"].execute(
        "UPDATE codex_session_entries SET service_tier = 'fast' "
        "WHERE id = (SELECT MIN(id) FROM codex_session_entries "
        "WHERE conversation_key = 'c-healthy')"),
    "insert": lambda w: codex_entry(w, "R2", "rel/b.jsonl", "c-other", 5, 1,
                                    account="acct-b"),
    "thread_arrives": lambda w: codex_thread(
        w, "R1", "c-bad", "n9", "/r/a.jsonl", cwd="/w/bad"),
    "malformed_shares_rollout": lambda w: codex_thread(
        w, "R1", "c-bad", "n8", "/r/a.jsonl", cwd="/w/a", git_json="{not"),
    "alias_recency_change": lambda w: [
        codex_thread(w, "R1", "c-alias", "n1", "/r/c.jsonl", cwd="/w/c",
                     seen="2026-03-02T00:00:00Z", root_thread="rt-alias"),
        w["conn"].execute(
            "UPDATE codex_conversation_threads SET last_seen_utc ="
            " '2026-03-03T00:00:00Z' WHERE conversation_key = 'c-healthy'")],
    "file_alias_moves": lambda w: w["conn"].execute(
        "UPDATE codex_session_files SET last_native_thread_id = 'n2'"
        " WHERE path = '/r/child.jsonl'"),
    # #862 T10 I5e: a file alias's last session moves the session paths the
    # session rows' accounting-session metadata lookup reads.
    "file_session_moves": lambda w: w["conn"].execute(
        "UPDATE codex_session_files SET last_session_id = 's-c-healthy'"
        " WHERE path = '/r/child.jsonl'"),
    "mixed_conversation_swap": _swap,
    "delete": lambda w: w["conn"].execute(
        "DELETE FROM codex_session_entries WHERE conversation_key = 'c-bad'"),
    "thread_deleted": lambda w: w["conn"].execute(
        "DELETE FROM codex_conversation_threads"
        " WHERE conversation_key = 'c-healthy'"),
    "window_adoption": lambda w: w["conn"].execute(
        "UPDATE codex_session_entries SET account_key = 'acct-a'"
        " WHERE account_key IS NULL"),
    # #862 T10 item 1: the metadata moves the projected partial-metadata
    # generation reads its classes from. A thread renamed in place moves its
    # own identities' and every inheriting identity's attribution; a file
    # alias deleted turns its inheriting identity `missing`; a direct thread
    # (no `thread_source`, as an inferred identity's) arriving for an
    # inherited identity makes it `healthy`.
    "thread_renamed": lambda w: w["conn"].execute(
        "UPDATE codex_conversation_threads SET cwd = '/w/renamed'"
        " WHERE conversation_key = 'c-healthy'"),
    "alias_file_deleted": lambda w: w["conn"].execute(
        "DELETE FROM codex_session_files WHERE path = '/r/child.jsonl'"),
    "direct_thread_without_thread_source": lambda w: codex_thread(
        w, "R1", "c-child", "n7", "/r/child.jsonl", cwd="/w/child"),
}


@pytest.mark.parametrize("order", ["forward", "reverse"])
@pytest.mark.parametrize("case", sorted(CODEX_CASES))
def test_codex_incremental_equals_fresh(world, case, order):
    accounts = ["acct-a", "acct-b", None]
    _codex_base(world, accounts if order == "forward" else accounts[::-1])
    arm_and_bootstrap(world)
    before = served(world, "codex")
    CODEX_CASES[case](world)
    after = assert_oracle(world, "codex")
    assert after != before, "the mutation changed no projection"


# ── Codex quota crossing ladders (§5.4 H9, §8.2 *Codex quota crossings*) ────

_X_RESET = "2026-03-08T00:00:00+00:00"
_X_BLOCK_A = "\x1f".join(("R1", "limit-a", "primary", "10080", "acct-a",
                         _X_RESET))
_X_BLOCK_U = "\x1f".join(("R1", "limit-a", "primary", "10080",
                         "unattributed", _X_RESET))
_X_MINUTES = (5, 20, 50, 95, 140, 200)


def _xt(minute, offset, path="/r/a.jsonl"):
    import _lib_read_models as rm
    return (rm.parse_ts_us(_ts(minute)), path, offset)


def _crossing_estate(w, accounts):
    """Root R1's entries on one rollout for each account, two per account
    at each instant with offsets on both sides of the crossing tuples
    (``minute * 1000 + 3``), so equal timestamps sit on both sides of a
    crossing; plus another root's entries, which no crossing counts."""
    codex_thread(w, "R1", "c1", "n1", "/r/a.jsonl", cwd="/w")
    for i, account in enumerate(accounts):
        for minute in _X_MINUTES:
            for low in (1, 5):
                codex_entry(w, "R1", "/r/a.jsonl", "c1", minute,
                            100 + minute + 10 * i + low, account=account,
                            line=minute * 1000 + 10 * i + low)
        codex_entry(w, "R2", "rel/b.jsonl", "c2", 50, 7 + i, account=account)


def _block(key, opening, crossings):
    import _lib_read_models as rm
    root = key.split("\x1f", 1)[0]
    return rm.CrossingBlock(key, root, opening, tuple(crossings))


def _base_ladders(opening=None, crossings=None):
    opening = _xt(10, 0, "/q/obs.jsonl") if opening is None else opening
    crossings = [("00010", _xt(20, 20003)), ("00020", _xt(50, 50003)),
                 ("00030", _xt(95, 95003)), ("00040", _xt(140, 140003))] \
        if crossings is None else crossings
    a = _block(_X_BLOCK_A, opening, crossings)
    u = _block(_X_BLOCK_U, _xt(15, 0, "/q/obs.jsonl"), crossings[1:])
    return [(a, "*"), (a, "acct-a"), (u, "*"), (u, "unattributed")]


def _relad(ladders, **changes):
    a = ladders[0][0]
    return _base_ladders(opening=changes.get("opening", a.opening),
                         crossings=changes.get("crossings", a.crossings))


def _entry_id(w, minute, line):
    return w["conn"].execute(
        "SELECT id FROM codex_session_entries WHERE timestamp_utc = ?"
        " AND line_offset = ?", (_ts(minute), line)).fetchone()[0]


CROSSING_CASES = {
    "tier_correction": lambda w, l: w["conn"].execute(
        "UPDATE codex_session_entries SET service_tier='fast' WHERE id=?",
        (_entry_id(w, 20, 20_001),)),
    # Entry events inside and across intervals (one interval adjusted).
    "entry_inside": lambda w, l: codex_entry(
        w, "R1", "/r/a.jsonl", "c1", 60, 17, account="acct-a", line=60_001),
    "entry_unattributed": lambda w, l: codex_entry(
        w, "R1", "/r/a.jsonl", "c1", 30, 19, account=None, line=30_001),
    "entry_across": lambda w, l: w["conn"].execute(
        "UPDATE codex_session_entries SET timestamp_utc = ? WHERE id = ?",
        (_ts(100), _entry_id(w, 20, 20_001))),
    "offset_correction": lambda w, l: w["conn"].execute(
        "UPDATE codex_session_entries SET line_offset = 50002 WHERE id = ?",
        (_entry_id(w, 50, 50_005),)),
    "entry_delete": lambda w, l: w["conn"].execute(
        "DELETE FROM codex_session_entries WHERE id = ?",
        (_entry_id(w, 95, 95_001),)),
    "account_reassign": lambda w, l: w["conn"].execute(
        "UPDATE codex_session_entries SET account_key = 'acct-a'"
        " WHERE account_key = 'acct-b' AND timestamp_utc = ?", (_ts(95),)),
    # Ladder changes (the adjacent intervals recomputed).
    "ladder_insert": lambda w, l: _relad(l, crossings=(
        l[0][0].crossings[:1] + (("00015", _xt(20, 20012)),)
        + l[0][0].crossings[1:])),
    "ladder_move": lambda w, l: _relad(l, crossings=(
        l[0][0].crossings[:2] + (("00030", _xt(100, 0)),)
        + l[0][0].crossings[3:])),
    "ladder_orphan": lambda w, l: _relad(l, crossings=(
        l[0][0].crossings[:1] + l[0][0].crossings[2:])),
    "equal_ends": lambda w, l: _relad(l, crossings=(
        l[0][0].crossings + (("00045", _xt(140, 140003)),))),
    "opening_earlier": lambda w, l: _relad(l, opening=_xt(1, 0, "/q/o.jsonl")),
    "opening_later": lambda w, l: _relad(l, opening=_xt(20, 20002)),
    "late_observation": lambda w, l: _relad(l, crossings=(
        l[0][0].crossings + (("00050", _xt(200, 200008)),))),
}


@pytest.mark.parametrize("order", ["forward", "reverse"])
@pytest.mark.parametrize("case", sorted(CROSSING_CASES))
def test_crossing_ladders_equal_fresh(world, case, order):
    """§5.4 H9 / §7.2 item 2: the maintained crossing marginals of a merged,
    a real-account and an ``unattributed`` partition equal a fresh build of
    the same ladders and the base rows of each interval, after an entry
    event inside or across an interval (an offset correction across an
    equal-timestamp crossing tuple, an account reassignment, a delete) and
    after each ladder change (a crossing inserted, moved, orphaned, one with
    an end equal to its predecessor's, a late crossing, an opening moved
    earlier or later). Two real accounts plus
    unattributed, in both insertion orders. Detects an interval left stale
    by a ladder change or an entry event, an unattributed entry adjusting no
    partition, and a ladder change that recomputes the wrong neighbour."""
    accounts = ["acct-a", "acct-b", None]
    _crossing_estate(world, accounts if order == "forward"
                     else accounts[::-1])
    arm_and_bootstrap(world)
    ladders = _base_ladders()
    sync_ladders(world, ladders)
    before = served(world, "codex")["codex_crossing_marginals"]
    assert len(before) == 2 * 5 + 2 * 4, "every ladder row stored"
    changed = CROSSING_CASES[case](world, ladders)
    if isinstance(changed, list):
        ladders = changed
    after = assert_oracle(world, "codex", ladders)
    assert after["codex_crossing_marginals"] != before, (
        "the mutation changed no crossing")


def _crossing_values(rows):
    return [(row.key, row.end, dict(row.tokens), dict(row.money))
            for row in rows]


def test_codex_crossings_read_stored_or_computed_intervals(world):
    """§5.4 H9 reader: ``codex_crossings`` answers each crossing from its
    stored marginal when the stored ladder holds that crossing with the
    same end and the same predecessor, and otherwise computes the interval
    from complete slots and edges at the cut, read-only; both answers are
    equal. A ladder the stored model cannot represent (an end before its
    predecessor's) is refused. Detects a reader that serves a stored
    marginal whose interval no longer matches the requested ladder (a
    crossing inserted before it), or that differs from the stored
    maintenance."""
    q = _query()
    _crossing_estate(world, ["acct-a", "acct-b", None])
    arm_and_bootstrap(world)
    conn = world["conn"]
    ladders = _base_ladders()
    cut = q.capture_cut(conn, ("codex",))
    computed = [q.codex_crossings(cut, block, partition, conn=conn)
                for block, partition in ladders]
    assert all(not row.stored for rows in computed for row in rows)
    sync_ladders(world, ladders)
    cut = q.capture_cut(conn, ("codex",))
    stored = [q.codex_crossings(cut, block, partition, conn=conn)
              for block, partition in ladders]
    assert all(row.stored for rows in stored for row in rows)
    assert [_crossing_values(r) for r in computed] == [
        _crossing_values(r) for r in stored]
    assert any(row.tokens.get("input") for rows in stored for row in rows)
    inserted = CROSSING_CASES["ladder_insert"](world, ladders)
    partial = q.codex_crossings(cut, inserted[0][0], "*", conn=conn)
    assert [row.stored for row in partial] == [True, False, False, True,
                                               True]
    sync_ladders(world, inserted)
    cut = q.capture_cut(conn, ("codex",))
    after = q.codex_crossings(cut, inserted[0][0], "*", conn=conn)
    assert all(row.stored for row in after)
    assert _crossing_values(after) == _crossing_values(partial)
    backwards = _block(_X_BLOCK_A, _xt(10, 0, "/q/obs.jsonl"),
                       [("00010", _xt(50, 50003)), ("00020", _xt(20, 20003))])
    assert q.codex_crossings(cut, backwards, "*", conn=conn) is None


def test_expired_crossing_ladders_are_collected(world):
    """A stored ladder whose block opened more than one canonical block span
    before ``now`` can no longer be current: the owner's ladder step deletes
    it, so stored ladders do not accumulate one block per week of history.
    Detects ladders that are never collected."""
    import _lib_read_models as rm
    owner = world["owner"]
    _crossing_estate(world, ["acct-a"])
    arm_and_bootstrap(world)
    sync_ladders(world, _base_ladders())
    conn = world["conn"]
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_crossing_marginals").fetchone()[0]
    opened = rm.parse_ts_us(_ts(15)) / 1e6
    owner.sync_crossing_ladders(
        conn, deadline=time.monotonic() + 30,
        current_at=opened + rm.CROSSING_BLOCK_SPAN_US / 1e6 - 60)
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_crossing_marginals").fetchone()[0]
    owner.sync_crossing_ladders(
        conn, deadline=time.monotonic() + 30,
        current_at=opened + rm.CROSSING_BLOCK_SPAN_US / 1e6 + 60)
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_crossing_marginals").fetchone()[0] == 0


def test_an_idle_crossing_ladder_step_commits_nothing(world):
    """Detects: the owner's ladder step committing a write transaction on
    every tick with no demand and nothing expired (#862 I8i: the lease
    rewrite it carried advanced cache.db's WAL every ~5 s at idle, which
    defeated every reuse keyed on the store's identity and cost owner CPU).
    The projector's own idle path keeps the lease, renewing it at half."""
    import _lib_read_models as rm
    owner = world["owner"]
    _crossing_estate(world, ["acct-a"])
    arm_and_bootstrap(world)
    sync_ladders(world, _base_ladders())
    conn = world["conn"]
    stored = conn.execute(
        "SELECT COUNT(*) FROM codex_crossing_marginals").fetchone()[0]
    leases = conn.execute(
        "SELECT name, lease_until FROM accounting_feed_consumers"
        " ORDER BY name").fetchall()
    # Before either block (A opens at minute 10) is a span old.
    opened = rm.parse_ts_us(_ts(10)) / 1e6
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        assert owner.sync_crossing_ladders(
            conn, deadline=time.monotonic() + 30,
            current_at=opened + rm.CROSSING_BLOCK_SPAN_US / 1e6 - 60) == 0
    finally:
        conn.set_trace_callback(None)
    writes = [s for s in statements if s.lstrip().upper().startswith(
        ("BEGIN", "INSERT", "UPDATE", "DELETE", "REPLACE"))]
    assert writes == [], writes
    assert conn.execute(
        "SELECT COUNT(*) FROM codex_crossing_marginals").fetchone()[0] == stored
    assert conn.execute(
        "SELECT name, lease_until FROM accounting_feed_consumers"
        " ORDER BY name").fetchall() == leases


def test_crossing_interval_follows_entries(world):
    """A stored crossing's marginal is adjusted by exactly the entries whose
    physical tuple falls in its interval, equal to a recomputation."""
    apply = world["apply"]
    codex_thread(world, "R1", "c1", "n1", "/r/a.jsonl", cwd="/w")
    for minute in (10, 20, 20, 30):
        codex_entry(world, "R1", "/r/a.jsonl", "c1", minute, 100)
    arm_and_bootstrap(world)
    conn = world["conn"]
    generation = world["owner"].active_generation(conn, "codex").generation
    end = conn.execute(
        "SELECT timestamp_utc, source_path, line_offset FROM"
        " codex_session_entries ORDER BY timestamp_utc, line_offset"
        " LIMIT 1 OFFSET 2").fetchone()
    import _lib_read_models as rm
    tuple_end = (rm.parse_ts_us(end[0]), end[1], end[2])
    opening = (rm.parse_ts_us(_ts(0)), "", 0)
    conn.execute("BEGIN IMMEDIATE")
    apply.put_crossing(conn, generation, "R1\x1fblock", "*", apply.OPENING,
                       opening, {}, {})
    tokens, money = apply.interval_marginal(conn, generation, "R1", None,
                                            opening, tuple_end)
    apply.put_crossing(conn, generation, "R1\x1fblock", "*", "c50",
                       tuple_end, tokens, money)
    conn.execute("COMMIT")
    assert tokens["input"] == 300
    codex_entry(world, "R1", "/r/a.jsonl", "c1", 15, 7)    # inside
    codex_entry(world, "R1", "/r/a.jsonl", "c1", 40, 9)    # after the end
    drive(world, "codex")
    stored = dict(apply.block_crossings(conn, generation, "R1\x1fblock", "*"))
    conn.execute("BEGIN")
    want, want_money = apply.interval_marginal(conn, generation, "R1", None,
                                               opening, tuple_end)
    conn.execute("COMMIT")
    assert stored["c50"]["tokens"]["input"] == want["input"] == 307
    assert stored["c50"]["money"] == want_money


def test_reader_at_old_seq_sees_no_half_applied_scope(world):
    """A large scope change applies versioned: a reader at the old
    ``applied_seq`` keeps the pre-change projection at every commit until
    promotion, and the promoted projection equals a fresh one."""
    owner = world["owner"]
    world["mp"].setattr(world["apply"], "RECONCILE_GROUP_LIMIT", 0)
    claude_file(world, "/p/-a/x.jsonl", "SX", "/a")
    claude_file(world, "/p/-a/y.jsonl", "SY", "/a")
    for minute in range(0, 600, 20):
        claude_entry(world, "/p/-a/x.jsonl", minute, minute + 1,
                     account="acct-a")
        claude_entry(world, "/p/-a/y.jsonl", minute, 1, account="acct-b")
    arm_and_bootstrap(world)
    conn = world["conn"]
    generation = owner.active_generation(conn, "claude")
    old_seq = generation.applied_seq
    before = snapshot(conn, generation.generation, old_seq)
    reader = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
    seen = {"commits": 0, "promoted": False}
    original = owner._Tx.commit

    def commit(self):
        original(self)
        seen["commits"] += 1
        current = owner.active_generation(reader, "claude")
        if current.applied_seq != old_seq:
            seen["promoted"] = True
            return
        assert snapshot(reader, generation.generation, old_seq) == before

    world["mp"].setattr(owner._Tx, "commit", commit)
    claude_file(world, "/p/-a/x.jsonl", "SY", "/b")
    drive(world, "claude")
    world["mp"].setattr(owner._Tx, "commit", original)
    reader.close()
    assert seen["promoted"] and seen["commits"] >= 2
    assert assert_oracle(world, "claude") != before


def _contributions(snap):
    """A snapshot without the memberships that record every row, counted or
    not (the refused rows and the session paths; `check_base` checks
    both)."""
    import _cctally_read_model_apply as apply
    every_row = {apply.CODEX_REFUSED_KIND, apply.CODEX_REFUSED_BUCKET_KIND,
                 apply.CODEX_SESSION_PATH_KIND}
    return {**snap, "accounting_membership": [
        row for row in snap["accounting_membership"]
        if eval(row[0]) not in every_row]}  # noqa: S307


def _codex_refused(w, column, value):
    """A Codex row whose ``column`` holds ``value`` (#862 T10 I5e)."""
    values = {"timestamp_utc": _ts(52), "input_tokens": 41,
              "cached_input_tokens": 0, "output_tokens": 11,
              "reasoning_output_tokens": 1, "total_tokens": 52,
              column: value}
    line = next(_LINES)
    return w["conn"].execute(
        "INSERT INTO codex_session_entries (source_root_key, source_path,"
        " line_offset, conversation_key, session_id, account_key, model,"
        " timestamp_utc, input_tokens, cached_input_tokens, output_tokens,"
        " reasoning_output_tokens, total_tokens)"
        " VALUES ('R1', '/r/a.jsonl', ?, 'c-healthy', 's-c-healthy',"
        " 'acct-a', 'gpt-5', ?, ?, ?, ?, ?, ?)",
        (line, *values.values())).lastrowid


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_an_unparseable_timestamp_contributes_nothing(world, provider):
    """The cold readers select entries by timestamp text range and parse
    after, so an empty or non-date timestamp is outside every range they
    query and the row contributes nothing. The applier raised ``ValueError``
    on such a row (P1-2), which failed every owner tick; it must exclude it
    exactly as the cold readers do, through insert, bootstrap, correction and
    delete.

    #862 T10 I5e: a Codex row is excluded exactly when the cold readers'
    own parsers refuse it (`_codex_accounting_row_usable`), so a non-integer
    or empty token and a timestamp without an offset are refused too, without
    the projector raising or recording a standing failure; every refused row
    with a text timestamp is kept in the refused-row membership the
    projected health partition counts (`check_base`). Detects: a projector
    that fails the owner on a non-integer token, prices an empty token as
    zero or a naive timestamp as host-local, or loses a refused row's count
    on insert, correction or delete."""
    bad = ("", "not-a-time", "2026-13-45T99:00:00Z")
    if provider == "claude":
        _claude_base(world, ["acct-a", None])

        def add(ts):
            return claude_entry(world, "/p/-Users-a-proj/s1.jsonl", 50, 41,
                                account="acct-a", ts=ts)
        table = "session_entries"
    else:
        _codex_base(world, ["acct-a", None])

        def add(ts):
            return codex_entry(world, "R1", "/r/a.jsonl", "c-healthy", 50, 41,
                               account="acct-a", ts=ts)
        table = "codex_session_entries"
    early = add(bad[0])        # present at bootstrap
    refused = []
    if provider == "codex":
        refused.append(_codex_refused(world, "input_tokens", "12a"))
    arm_and_bootstrap(world)
    before = served(world, provider)
    ids = [add(ts) for ts in bad[1:]]
    if provider == "codex":
        refused += [_codex_refused(world, "input_tokens", "x"),
                    _codex_refused(world, "cached_input_tokens", ""),
                    _codex_refused(world, "timestamp_utc",
                                   "2026-03-01T00:53:00")]
    owner = world["owner"]
    assert _contributions(assert_oracle(world, provider)) == _contributions(
        before)
    assert not owner._failure_current(world["conn"], provider,
                                      owner.pricing_digest(provider))
    conn = world["conn"]
    conn.execute(f"UPDATE {table} SET timestamp_utc = ? WHERE id = ?",
                 (_ts(55), early))
    conn.execute(f"UPDATE {table} SET timestamp_utc = 'x' WHERE id = ("
                 f"SELECT MIN(id) FROM {table} WHERE id NOT IN (?, ?, ?))",
                 (early, *ids))
    conn.execute(f"DELETE FROM {table} WHERE id = ?", (ids[0],))
    if provider == "codex":
        # A refused row corrected into a usable one, and one deleted.
        conn.execute("UPDATE codex_session_entries SET input_tokens = 41"
                     " WHERE id = ?", (refused[0],))
        conn.execute("DELETE FROM codex_session_entries WHERE id = ?",
                     (refused[1],))
    assert assert_oracle(world, provider) != before
    assert not owner._failure_current(world["conn"], provider,
                                      owner.pricing_digest(provider))


def test_projected_refused_counts_do_not_grow_with_refused_rows(world):
    """#862 FR-B (review Q2(d)): the projected health partitions' refused-row
    counts (`codex_refused_entries`) are read from per-hour, per-identity
    counts the projector maintains, so the VM steps of the read stay the
    same when a window's refused rows grow thirtyfold inside an hour the
    window covers whole; only the window's two partial hours are read row by
    row. Counted by the cold partitions' reasons: no conversation key, no
    thread or inherited alias, or a refused operand of a joined row; a row
    before the window's start inside its first hour and one past its end are
    out. Detects: a reader that seeks one membership row and one base row
    per refused row on every build, so one broken rollout with thousands of
    refused rows costs every refresh in proportion to them."""
    import datetime as dt
    q = _query()
    _codex_base(world, ["acct-a", None])

    def refused(minute, conversation, path, *, naive=False, stamp=None):
        stamp = stamp or _ts(minute)
        world["conn"].execute(
            "INSERT INTO codex_session_entries (source_root_key, source_path,"
            " line_offset, conversation_key, session_id, account_key, model,"
            " timestamp_utc, input_tokens, cached_input_tokens,"
            " output_tokens, reasoning_output_tokens, total_tokens)"
            " VALUES ('R1', ?, ?, ?, 's-refused', 'acct-a', 'gpt-5', ?, ?,"
            " 0, 11, 1, 52)",
            (path, next(_LINES), conversation,
             stamp[:-5] if naive else stamp, 41 if naive else "12a"))

    def reasons(minute, stamp=None):
        refused(minute, "c-healthy", "/r/a.jsonl", stamp=stamp)  # malformed
        refused(minute, None, "/r/a.jsonl", stamp=stamp)       # missing_key
        # missing_join; refused by its offset-less timestamp where it keeps
        # the minute's place in the text order.
        refused(minute, "c-nothread", "/r/orphan.jsonl", stamp=stamp,
                naive=stamp is None)

    reasons(20)                     # inside the first hour, before the start
    reasons(40)                     # the first (partial) hour
    reasons(310)                    # an hour the window covers whole
    reasons(0, stamp="2026-03-02T00:00:00.000Z")  # the end bucket, past it
    arm_and_bootstrap(world)
    window = q.Window.half_open_text(
        dt.datetime(2026, 3, 1, 0, 30, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 3, 2, tzinfo=dt.timezone.utc))

    def measure():
        drive(world, "codex")
        cut = q.capture_cut(world["conn"], ("codex",))
        assert cut is not None
        # A first call primes the connection's per-schema probes, so the
        # measured call counts the read alone.
        q.codex_refused_entries(cut, window, conn=world["conn"])
        steps = [0]

        def tick():
            steps[0] += 1
            return 0
        world["conn"].set_progress_handler(tick, 1)
        try:
            counts = q.codex_refused_entries(cut, window, conn=world["conn"])
        finally:
            world["conn"].set_progress_handler(None, 1)
        return counts, steps[0]

    small, small_steps = measure()
    assert small == {"missing_key": 2, "missing_join": 2, "malformed": 2}
    for minute in range(311, 341):
        reasons(minute)
    big, big_steps = measure()
    assert big == {"missing_key": 32, "missing_join": 32, "malformed": 32}
    assert small_steps > 0
    assert big_steps == small_steps, (
        f"the refused-row read grew from {small_steps} to {big_steps} VM "
        "steps with 90 more refused rows in a whole hour of the window")
    assert_oracle(world, "codex")


def test_crossing_adjustment_cost_is_independent_of_block_history(world):
    """Detects a crossing adjustment that enumerates every block of the
    entry's root (P2-4): each Codex entry event would cost O(block history)
    instead of a seek of the blocks whose interval can hold it."""
    import _lib_read_models as rm
    apply = world["apply"]
    codex_thread(world, "R1", "c1", "n1", "/r/a.jsonl", cwd="/w")
    for minute in (10, 20, 30):
        codex_entry(world, "R1", "/r/a.jsonl", "c1", minute, 100)
    arm_and_bootstrap(world)
    conn = world["conn"]
    generation = world["owner"].active_generation(conn, "codex").generation
    week = 7 * 86_400_000_000

    def block(name, opening, end):
        apply.put_crossing(conn, generation, f"R1\x1f{name}", "*",
                           apply.OPENING, (opening, "", 0), {}, {})
        tokens, money = apply.interval_marginal(
            conn, generation, "R1", None, (opening, "", 0),
            (end, "/r/a.jsonl", 99))
        apply.put_crossing(conn, generation, f"R1\x1f{name}", "*", "c50",
                           (end, "/r/a.jsonl", 99), tokens, money)

    history = rm.parse_ts_us("2023-01-02T00:00:00Z")

    def add_history(start, count):
        conn.execute("BEGIN IMMEDIATE")
        for i in range(start, start + count):
            opening = history + i * week
            block(f"old{i}", opening, opening + week - 1)
        conn.execute("COMMIT")

    conn.execute("BEGIN IMMEDIATE")
    block("current", rm.parse_ts_us(_ts(0)), rm.parse_ts_us(_ts(40)))
    conn.execute("COMMIT")
    add_history(0, 3)
    steps = []
    real = apply._adjust_crossings

    def counted(ctx, side):
        n = [0]

        def tick():
            n[0] += 1
            return 0

        ctx.conn.set_progress_handler(tick, 1)
        try:
            real(ctx, side)
        finally:
            ctx.conn.set_progress_handler(None, 1)
        steps.append(n[0])

    world["mp"].setattr(apply, "_adjust_crossings", counted)
    codex_entry(world, "R1", "/r/a.jsonl", "c1", 15, 7)
    drive(world, "codex")
    small = sum(steps)
    steps.clear()
    add_history(3, 60)
    codex_entry(world, "R1", "/r/a.jsonl", "c1", 16, 7)
    drive(world, "codex")
    large = sum(steps)
    assert small > 0
    assert large - small < 100, (small, large)
    stored = dict(apply.block_crossings(conn, generation, "R1\x1fcurrent",
                                        "*"))
    assert stored["c50"]["tokens"]["input"] == 300 + 7 + 7


_WRITE_ACTIONS = frozenset(
    getattr(sqlite3, name) for name in dir(sqlite3)
    if name.startswith(("SQLITE_INSERT", "SQLITE_UPDATE", "SQLITE_DELETE",
                        "SQLITE_CREATE_", "SQLITE_DROP_",
                        "SQLITE_ALTER_TABLE")))


def test_owner_and_applier_write_only_cache_db_read_model_tables(world):
    """Detects an owner or applier write that lands outside cache.db's 054
    tables, in particular in stats.db (spec §6.2's authorizer proof for the
    dynamic-target write sites `tests/test_stats_writer_surface_386.py`
    counts but cannot resolve): the applier's open-row INSERT, in-place
    UPDATE and DELETE and versioned `v_to` close over `{self.name}`, its
    closed-version collection `DELETE FROM {table}`, and the owner's
    retiring-generation collection `DELETE FROM {table}`. Every one runs on
    the owner's cache.db connection, which has nothing attached.

    #1175: a bootstrap page installs through one INSERT into the reserved
    TEMP view, whose generated trigger writes the page. Its TEMP DDL and
    DML are admitted by reserved name only (plus SQLite's own
    ``sqlite_temp_master`` bookkeeping), and inside every page and replay
    installation each ``main`` write arrives with the reserved trigger as
    its origin, every generated branch included: page-table delete, update
    and insert, the fence record's update and insert-if-absent, and the
    replay switch's generation update. Detects: an installer write landing
    outside cache.db's 054 tables, a TEMP object outside the reserved names,
    or a page write that bypasses the generated trigger.

    #1181: an enrolment is one INSERT into a reserved TEMP view
    (``_cctally_rme_``), whose generated trigger writes it. A resume and a
    replacement are each observed at their dispatch: the resume's only
    ``main`` write is the consumer update, the replacement's are the
    consumer, generation and fence updates and inserts, and its only TEMP
    writes are the cut's delete and insert, every one with the reserved
    trigger as its origin. Detects: an enrolment write outside cache.db's
    054 tables, a TEMP write outside the reserved cut, or an enrolment
    write that bypasses the generated trigger."""
    import _cctally_db as db
    owner, apply, conn = world["owner"], world["apply"], world["conn"]
    seen = []
    installing: list = []
    installs: list = []
    enrolling: list = []
    enrolments: list = []

    def authorizer(action, target, _column, schema, origin):
        if action in _WRITE_ACTIONS:
            seen.append((action, target, schema, origin))
            if installing:
                installing[-1]["writes"].append(
                    (action, target, schema, origin))
            if enrolling:
                enrolling[-1].append((action, target, schema, origin))
        return sqlite3.SQLITE_OK

    real_install = owner._install

    def install(c, request, **kwargs):
        installing.append({"kind": request.kind, "writes": []})
        try:
            result = real_install(c, request, **kwargs)
        finally:
            record = installing.pop()
        record["route"] = result.route
        installs.append(record)
        return result

    world["mp"].setattr(owner, "_install", install)
    # One-row pages, so later pages change rows earlier pages installed:
    # the plans then carry keyed update groups and deletes as well as
    # inserts.
    world["mp"].setattr(owner, "PAGE_START_ROWS", 1)
    world["mp"].setattr(owner, "_next_page_width",
                        lambda width, *args, **kwargs: width)
    world["mp"].setattr(owner, "_bounded_page_width",
                        lambda width, *args, **kwargs: width)

    def observed(fn, *args):
        conn.set_authorizer(authorizer)
        try:
            return fn(*args)
        finally:
            conn.set_authorizer(None)

    collected = []
    real_collect = apply._collect_table

    def counting_collect(*args, **kwargs):
        n = real_collect(*args, **kwargs)
        collected.append(n)
        return n

    world["mp"].setattr(apply, "_collect_table", counting_collect)

    def collect_until(done):
        for _ in range(200):
            if done():
                return
            observed(lambda: owner.collect_step(
                conn, budget=owner.TxBudget(max_rows=512, max_bytes=1 << 20,
                                            max_ms=60_000)))
        raise AssertionError("collection never finished")

    _claude_base(world, ["acct-a", "acct-b", None])
    owner.arm_owner_phase(conn)
    observed(drive, world, "claude")
    first = owner.active_generation(conn, "claude").generation
    # In-place maintenance: an insert, a correction and a delete.
    CLAUDE_CASES["insert"](world)
    CLAUDE_CASES["id_stable_correction"](world)
    CLAUDE_CASES["delete_witnesses"](world)
    observed(drive, world, "claude")
    # A versioned application closes versions; collection removes them.
    world["mp"].setattr(apply, "RECONCILE_GROUP_LIMIT", 0)
    CLAUDE_CASES["session_moves"](world)
    observed(drive, world, "claude")

    def closed():
        return sum(conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE generation = ?"
            " AND v_to IS NOT NULL", (first,)).fetchone()[0]
            for table in apply.VERSIONED_TABLES)

    assert closed() > 0
    collect_until(lambda: closed() == 0)
    assert sum(collected) > 0
    # A re-enrolment supersedes the generation; collection deletes it.
    conn.execute("BEGIN IMMEDIATE")
    token = db.accounting_rebuild_transition(conn, "claude", "owner")
    db.accounting_complete_rebuild(conn, "claude", token)
    conn.commit()
    observed(drive, world, "claude")
    assert owner.active_generation(conn, "claude").generation != first
    collect_until(lambda: owner.load_generation(conn, first) is None)

    databases = {row[1]: row[2] for row in conn.execute(
        "PRAGMA database_list")}
    assert set(databases) <= {"main", "temp"}, databases
    assert os.path.samefile(databases["main"], world["path"])
    allowed = set(db.ACCOUNTING_READ_MODEL_TABLES) | {"cache_meta"}
    assert {schema for _a, _t, schema, _o in seen} <= {"main", "temp"}
    assert not sorted({(target, origin) for _a, target, schema, origin in seen
                       if schema == "main" and target not in allowed})
    direct = {(action, target) for action, target, _s, origin in seen
              if origin is None}
    for action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE,
                   sqlite3.SQLITE_DELETE):
        assert any(a == action and t in apply.VERSIONED_TABLES
                   for a, t in direct), action

    reserved = owner._RMI_PREFIX
    foreign_temp = sorted({(action, target) for action, target, schema, _o
                           in seen if schema == "temp"
                           and not target.startswith(
                               (reserved, owner._RME_PREFIX))
                           and target != "sqlite_temp_master"})
    assert not foreign_temp, ("a TEMP write outside the reserved names",
                              foreign_temp)
    pages = [r for r in installs if r["kind"] == "page"]
    replays = [r for r in installs if r["kind"] == "replay"]
    assert pages and replays, ("non-vacuity: pages and a replay switch "
                               "installed", [r["kind"] for r in installs])
    assert {r["route"] for r in installs} == {"statement"}, installs
    trigger = reserved + "t_"
    branches = set()
    for record in installs:
        for action, target, schema, origin in record["writes"]:
            if schema != "main":
                continue
            assert origin is not None and origin.startswith(trigger), (
                "a main write inside an installation without the reserved "
                "trigger as its origin", record["kind"], action, target,
                origin)
            branches.add((record["kind"], action, target
                          if target in ("read_model_fences",
                                        "read_model_generations",
                                        "accounting_feed_consumers")
                          else "page-table"))
    expected = {
        ("page", sqlite3.SQLITE_DELETE, "page-table"),
        ("page", sqlite3.SQLITE_UPDATE, "page-table"),
        ("page", sqlite3.SQLITE_INSERT, "page-table"),
        ("page", sqlite3.SQLITE_UPDATE, "read_model_fences"),
        ("page", sqlite3.SQLITE_INSERT, "read_model_fences"),
        ("page", sqlite3.SQLITE_UPDATE, "accounting_feed_consumers"),
        ("page", sqlite3.SQLITE_UPDATE, "read_model_generations"),
        ("replay", sqlite3.SQLITE_UPDATE, "accounting_feed_consumers"),
        ("replay", sqlite3.SQLITE_UPDATE, "read_model_generations"),
    }
    assert expected <= branches, ("a generated branch was never exercised",
                                  sorted(expected - branches))

    # #1181: one replacement, then one resume, each observed at its
    # dispatch (``observed`` sets the authorizer, which re-prepares).
    real_enrol = owner.enrol

    def enrol(*args, **kwargs):
        enrolling.append([])
        try:
            return real_enrol(*args, **kwargs)
        finally:
            enrolments.append(enrolling.pop())

    world["mp"].setattr(owner, "enrol", enrol)
    owner._FENCES.clear()
    conn.execute("UPDATE accounting_feed_consumers SET state ="
                 " 'rebuild_required' WHERE provider = 'claude'")
    digest = owner.pricing_digest("claude")
    observed(owner.enrol, conn, "claude", digest)
    observed(owner.enrol, conn, "claude", digest)
    rme = owner._RME_PREFIX
    views = {rme + "resume": "resume", rme + "replace": "replace"}
    modes = []
    for writes in enrolments:
        dispatched = [views[t] for a, t, schema, origin in writes
                      if schema == "temp" and t in views and origin is None
                      and a == sqlite3.SQLITE_INSERT]
        assert len(dispatched) == 1, ("an enrolment was not one dispatch",
                                      writes)
        mode = dispatched[0]
        modes.append(mode)
        main = {(a, t) for a, t, schema, origin in writes if schema == "main"}
        assert all(origin is not None and origin.startswith(rme)
                   for _a, _t, schema, origin in writes
                   if schema == "main"), ("an enrolment main write outside "
                                          "the reserved trigger", writes)
        cut = {(a, t, origin is not None and origin.startswith(rme))
               for a, t, schema, origin in writes
               if schema == "temp" and t == rme + "cut"}
        if mode == "resume":
            assert main == {(sqlite3.SQLITE_UPDATE,
                             "accounting_feed_consumers")}, main
            assert cut == set(), cut
        else:
            assert main == {
                (action, table)
                for action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_INSERT)
                for table in ("accounting_feed_consumers",
                              "read_model_generations",
                              "read_model_fences")}, main
            assert cut == {(sqlite3.SQLITE_DELETE, rme + "cut", True),
                           (sqlite3.SQLITE_INSERT, rme + "cut", True)}, cut
        other_temp = {(a, t) for a, t, schema, _o in writes
                      if schema == "temp" and t not in views
                      and t != rme + "cut" and t != "sqlite_temp_master"
                      and not t.startswith(rme)}
        assert not other_temp, other_temp
    assert modes == ["replace", "resume"], modes


# ── the query side (#862 T9): coherent cuts and reader parity ───────────────

def _query():
    import _cctally_read_model_query
    return _cctally_read_model_query


def test_capture_cut_is_matching_or_none(world):
    """A cut exists only when every requested provider's generation reflects
    its feed head. Detects: a partial or mixed cut (one provider behind, or a
    generation short of its head) published as if it were current."""
    q = _query()
    claude_file(world, "/p/a.jsonl", "s1", "/proj")
    claude_entry(world, "/p/a.jsonl", 10, 100)
    codex_entry(world, "root", "/c/a.jsonl", "conv", 10, 50)
    assert q.capture_cut(world["conn"], ("claude",)) is None, "disarmed"
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude", "codex"))
    assert cut is not None and cut.covers("claude") and cut.covers("codex")
    codex_entry(world, "root", "/c/a.jsonl", "conv", 11, 50)
    assert q.capture_cut(world["conn"], ("claude", "codex")) is None, (
        "codex is behind its head")
    assert q.capture_cut(world["conn"], ("claude",)) is not None
    drive(world, "codex")
    assert q.capture_cut(world["conn"], ("claude", "codex")) is not None


def test_a_reader_never_reads_a_moved_cut(world):
    """A cut read outside a held build (``using_cut``: a request route's own
    capture) is verified per read, and every read of a moved cut answers
    its cold path. Detects: a projection read combined with base rows the
    projection does not reflect (the cut moved between capture and
    read)."""
    q = _query()
    claude_file(world, "/p/a.jsonl", "s1", "/proj")
    claude_entry(world, "/p/a.jsonl", 10, 100)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    import datetime as dt
    window = q.Window.closed_text(
        dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 3, 2, tzinfo=dt.timezone.utc))
    assert q.claude_window(cut, window, conn=world["conn"]).count == 1
    claude_entry(world, "/p/a.jsonl", 20, 100)
    with pytest.raises(q.CutMoved):
        q.claude_window(cut, window, conn=world["conn"])
    with q.using_cut(cut):
        for _ in range(2):
            assert q.read_through("claude", lambda c: q.claude_window(
                c, window, conn=world["conn"])) is q.MISS
    assert q.build_cut() is None


_BOUNDARY = "2026-03-01T00:30:00"


@pytest.mark.parametrize("bounds", [
    ("2026-03-01T00:00:00+00:00", "2026-03-01T02:00:00+00:00"),
    ("2026-03-01T00:07:30+00:00", "2026-03-01T01:52:10+00:00"),
    (_BOUNDARY + "+00:00", "2026-03-01T01:00:00.000500+00:00"),
    ("2026-02-28T23:59:59+00:00", _BOUNDARY + ".000000+00:00"),
], ids=["slot-aligned", "mid-slot", "start-at-entry", "end-at-entry"])
@pytest.mark.parametrize("account", [None, "acct-a", "unattributed"])
def test_claude_window_equals_the_cold_kernel(world, bounds, account):
    """``claude_window`` over a closed text window equals the cold hero
    kernel's entry set exactly (count, tokens) and its money as the exact
    sum of the same per-entry costs. Rows sit on, just inside and just
    outside the bounds in 'Z', fractional and '+00:00' spellings. Detects: a
    partial-slot edge that admits or drops a boundary row the cold text
    predicate decides the other way, or an account scope that differs."""
    import datetime as dt
    q = _query()
    import _cctally_core
    from _lib_exact_sum import ExactSum
    claude_file(world, "/p/a.jsonl", "s1", "/proj")
    stamps = [
        _BOUNDARY + "Z", _BOUNDARY + ".000Z", _BOUNDARY + "+00:00",
        "2026-03-01T00:29:59.999999Z", "2026-03-01T00:30:00.000001Z",
        "2026-03-01T01:00:00.0005Z", "2026-03-01T01:00:00.000500+00:00",
        "2026-03-01T01:52:10Z", "2026-03-01T01:52:10.5Z",
        "2026-02-28T23:59:59Z", "2026-03-01T00:07:30Z",
        "2026-03-01T01:30:00Z", "2026-03-01T02:00:00Z",
    ]
    for i, stamp in enumerate(stamps):
        claude_entry(world, "/p/a.jsonl", 0, 100 + i, ts=stamp,
                     account=(None, "acct-a", "unattributed", "acct-b")[i % 4],
                     raw=0.01 * i if i % 3 == 0 else None)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    start = dt.datetime.fromisoformat(bounds[0])
    end = dt.datetime.fromisoformat(bounds[1])
    got = q.claude_window(cut, q.Window.closed_text(start, end),
                          account=account, conn=world["conn"]).totals
    ns = load_script()
    entries = list(ns["get_entries"](start, end, skip_sync=True,
                                     account_key=account))
    costs = [ns["_calculate_entry_cost"](e.model, e.usage, mode="auto",
                                         cost_usd=e.cost_usd)
             for e in entries]
    tokens = sum(int(e.usage.get(k, 0) or 0) for e in entries for k in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens",
        "cache_read_input_tokens"))
    assert entries, "non-vacuity: the window holds rows"
    assert got.count == len(entries)
    assert got.total_tokens == tokens
    assert got.cost("auto", "ieee") == ExactSum.of(costs).value("ieee")


# ── #862 T9 (I4b): the period panels' readers against their cold folds ──────

_NY = "America/New_York"
#: Instants around the display-zone boundaries of the period oracles: the
#: New York midnights either side of the 2026-03-08 DST change (05:00Z, then
#: 04:00Z), the UTC month start the monthly window opens at, a mid-slot
#: instant, the partial slot at ``now`` and ``now`` itself, spelled ``Z``,
#: ``+00:00`` and with fractions.
_PERIOD_NOW = "2026-03-09T15:07:30+00:00"
_PERIOD_STAMPS = (
    "2026-02-01T00:00:00Z", "2026-02-01T04:59:59.999999Z",
    "2026-02-01T05:00:00+00:00", "2026-03-08T04:59:59Z",
    "2026-03-08T05:00:00.000Z", "2026-03-08T06:30:00Z",
    "2026-03-09T03:59:59.999999Z", "2026-03-09T04:00:00Z",
    "2026-03-09T04:00:00+00:00", "2026-03-09T04:00:00.000Z",
    "2026-03-09T14:59:59.5Z", "2026-03-09T15:00:00Z",
    "2026-03-09T15:07:29.999999Z", "2026-03-09T15:07:30Z",
    "2026-03-09T15:07:30.000001Z",
)


def _seed_periods(w):
    """Two models, a fast-tier entry, a ``<synthetic>`` entry, retained raw
    costs and two accounts over ``_PERIOD_STAMPS``; returns the second
    model."""
    import _lib_pricing
    models = sorted(_lib_pricing.current_pricing_snapshot().claude_pricing)
    other = models[1]
    claude_file(w, "/p/a.jsonl", "s1", "/proj")
    for i, stamp in enumerate(_PERIOD_STAMPS):
        model = (w["model"], other, "<synthetic>")[i % 3 if i % 5 else 1]
        row = claude_entry(w, "/p/a.jsonl", 0, 100 + 7 * i, ts=stamp,
                           model=model,
                           account=("acct-a", None)[i % 2],
                           raw=0.003 * i if i % 4 == 0 else None)
        if i % 3 == 1:
            w["conn"].execute(
                "UPDATE session_entries SET speed = 'fast' WHERE id = ?",
                (row,))
    return other


def _instant_order(conn, start, end):
    """``iter_entries``' rows in ``(instant, id)`` order.

    The cold fold walks ``(timestamp_utc text, id)``. Claude ingest writes
    one spelling (``isoformat()``: ``+00:00``, six fraction digits only when
    nonzero), whose text order is the instant order, so for every row the
    product writes the two orders agree; they differ only for one instant
    stored in two spellings (``Z`` beside ``+00:00``), which this fixture
    plants for the window edges. The projections order first-seen models by
    the ``(ts_us, id)`` witness (spec §7.3, equal-timestamp ties: owned for
    labels and order), so the expectation folds in that order."""
    import _cctally_cache
    pairs = _cctally_cache.iter_entries_with_id(conn, start, end)
    return [e for _i, e in sorted(pairs, key=lambda p: (p[1].timestamp,
                                                         p[0]))]


def _expected_buckets(entries, key_of, labels):
    """The cold fold's buckets with every cost node replaced by the exact sum
    of its members' per-entry costs rounded once (§5.3a): the projection's
    value, computed independently of it."""
    import _lib_aggregators as ag
    import _lib_pricing as pr
    from _lib_exact_sum import ExactSum
    folded = {b.bucket: b for b in ag._aggregate_buckets(entries, key_of)}
    costs: dict = {}
    for e in entries:
        if e.model == "<synthetic>":
            continue
        key = key_of(e)
        model = (f"{e.model}-fast" if e.usage.get("speed") == "fast"
                 else e.model)
        cost = pr._calculate_entry_cost(e.model, e.usage, mode="auto",
                                        cost_usd=e.cost_usd)
        costs.setdefault((key, None), []).append(cost)
        costs.setdefault((key, model), []).append(cost)
    out = []
    for label in labels:
        bucket = folded.get(label)
        if bucket is None:
            continue
        bucket.cost_usd = ExactSum.of(costs[(label, None)]).value("ieee")
        for mb in bucket.model_breakdowns:
            mb["cost"] = ExactSum.of(
                costs[(label, mb["modelName"])]).value("ieee")
        bucket.model_breakdowns.sort(key=lambda m: m["cost"], reverse=True)
        out.append(bucket)
    return out


@pytest.mark.parametrize("granularity", ["daily", "monthly", "weekly"])
def test_projected_period_buckets_equal_the_cold_folds(world, granularity):
    """The daily, monthly and weekly panels' projected ``BucketUsage`` lists
    equal the Group A / wide-fetch folds over the same rows, bucket by bucket:
    the same entry set (``iter_entries``' inclusive text range ending at
    ``now``, display-zone days and months across a DST change and the UTC
    month start, first-match-wins ownership of two overlapping weeks), the
    ``<synthetic>`` skip, the ``-fast`` model key, first-seen model order and
    integer tokens; money is the exact sum of the same per-entry costs.
    Detects: a projected panel that drops or double counts a boundary row,
    merges a fast-tier model into its standard twin, counts synthetic usage,
    buckets in the wrong zone or credits an overlap to the later week."""
    import datetime as dt
    import types
    from zoneinfo import ZoneInfo
    import _lib_aggregators as ag
    import sys
    # The fixture's script load; a second `load_script()` would re-import the
    # query module and give the dashboard a different build-cut contextvar.
    dash = sys.modules["_cctally_dashboard"]
    q = _query()
    _seed_periods(world)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    conn = world["conn"]
    now = dt.datetime.fromisoformat(_PERIOD_NOW)
    tz = ZoneInfo(_NY)
    with q.using_cut(cut):
        if granularity == "daily":
            got = dash._rm_daily_buckets(now, n=3, display_tz=tz, conn=conn)
            entries = _instant_order(conn, now - dt.timedelta(days=4), now)
            today = now.astimezone(tz).date()
            labels = [(today - dt.timedelta(days=i)).isoformat()
                      for i in range(2, -1, -1)]
            want = _expected_buckets(
                entries, lambda e: e.timestamp.astimezone(tz).strftime(
                    "%Y-%m-%d"), labels)
        elif granularity == "monthly":
            start = dt.datetime(2026, 2, 1, tzinfo=dt.timezone.utc)
            got = dash._rm_monthly_buckets(now, range_start=start,
                                           display_tz=tz, conn=conn)
            entries = _instant_order(conn, start, now)
            want = _expected_buckets(
                entries, lambda e: e.timestamp.astimezone(tz).strftime(
                    "%Y-%m"), ["2026-01", "2026-02", "2026-03"])
        else:
            spans = (("2026-03-02T00:00:00+00:00", "2026-03-09T05:00:00+00:00"),
                     ("2026-03-09T00:00:00+00:00", "2026-03-16T00:00:00+00:00"))
            weeks = [types.SimpleNamespace(start_ts=s, end_ts=e,
                                           segment_key=s) for s, e in spans]
            got = dash._rm_weekly_buckets(now, weeks=weeks, conn=conn)
            entries = _instant_order(
                conn, dt.datetime.fromisoformat(spans[0][0]), now)
            owner = {b.bucket for b in ag._aggregate_weekly(entries, weeks)}
            # The same assignment as `_aggregate_weekly`, for the exact costs.
            starts = [dt.datetime.fromisoformat(s) for s, _e in spans]
            ends = [dt.datetime.fromisoformat(e) for _s, e in spans]

            def week_of(e):
                for s, end, w in zip(starts, ends, weeks):
                    if s <= e.timestamp < end:
                        return w.segment_key
                return None
            entries = [e for e in entries if week_of(e) is not None]
            want = _expected_buckets(entries, week_of,
                                     [w.segment_key for w in weeks])
            assert [b.bucket for b in want] == sorted(owner)
    assert got is not q.MISS
    assert want, "non-vacuity: the cold fold has buckets"
    import dataclasses
    left = [dataclasses.asdict(b) for b in got]
    right = [dataclasses.asdict(b) for b in want]
    assert [b["bucket"] for b in left] == [b["bucket"] for b in right]
    for a, b in zip(left, right):
        for field in a:
            assert a[field] == b[field], (a["bucket"], field, a[field],
                                          b[field])


def test_projected_cache_report_equals_the_cold_snapshot(world, monkeypatch):
    """The dashboard cache report built from the projections equals the cold
    full-window build bit for bit: day rows and their per-model cache
    dollars (two-level ``stable_sum``: per (day, model), then over models),
    the per-project nets (``session_files.project_path``, ``(unknown)`` for a
    path without a file row or project), by-model rows, the today spotlight
    and the 7/14-day rollups, over display-zone days across a DST change,
    with ``<synthetic>`` (kept in day rows, dropped from projects), fast-tier
    and raw-cost entries and the window's inclusive edges. Only the
    unpublished ``cost`` fields may round differently, and the snapshot
    carries none. Detects: a projected cache report that moves a published
    cache-dollar figure by even an ULP, attributes savings to the wrong
    project or day, or keeps synthetic usage out of the day rows."""
    import dataclasses
    import datetime as dt
    import sys
    from zoneinfo import ZoneInfo
    import _cctally_dashboard_cache_report as dcr
    q = _query()
    other = _seed_periods(world)
    claude_file(world, "/p/b.jsonl", "s2", None)
    stamps = ("2026-02-23T15:07:30Z", "2026-02-23T15:07:29Z",
              "2026-02-24T12:00:00+00:00", "2026-03-07T23:59:59.5Z",
              "2026-03-09T13:30:00Z")
    for i, stamp in enumerate(stamps):
        for path in ("/p/b.jsonl", "/p/c.jsonl"):
            claude_entry(world, path, 0, 900 + 13 * i, ts=stamp,
                         model=(other, "<synthetic>", world["model"])[i % 3],
                         raw=0.002 * i if i % 2 else None)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    now = dt.datetime.fromisoformat(_PERIOD_NOW)
    kwargs = dict(now_utc=now, anomaly_threshold_pp=20,
                  anomaly_window_days=14, display_tz=ZoneInfo(_NY),
                  skip_sync=True)
    cold = dcr.build_cache_report_snapshot(**kwargs)
    reads = []
    real = sys.modules["_cctally_dashboard"].get_claude_session_entries
    monkeypatch.setattr(
        sys.modules["_cctally_dashboard"], "get_claude_session_entries",
        lambda *a, **k: reads.append(a) or real(*a, **k))
    with q.using_cut(cut):
        warm = dcr.build_cache_report_snapshot(
            **kwargs, use_cache_report_cache=True)
    assert reads == [], "the projected build fetched entries"
    assert not cold.is_empty and cold.by_project, "non-vacuity"
    assert {r.key for r in cold.by_project} >= {"/proj", "(unknown)"}
    assert dataclasses.asdict(warm) == dataclasses.asdict(cold)


def _ulp_diff(warm, cold, path):
    """The first difference between two values, or None: every leaf bit for
    bit. The projection path and the cold builder (a build with no matching
    cut) round each §5.3a node once from its exact sum, so no money node may
    differ (#862 §7.1)."""
    if isinstance(warm, dict) and isinstance(cold, dict):
        if list(warm) != list(cold):
            return f"{path}: keys {list(warm)} != {list(cold)}"
        for key in warm:
            found = _ulp_diff(warm[key], cold[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(warm, (list, tuple)) and isinstance(cold, (list, tuple)):
        if len(warm) != len(cold):
            return f"{path}: {len(warm)} items != {len(cold)}"
        for i, (a, b) in enumerate(zip(warm, cold)):
            found = _ulp_diff(a, b, f"{path}[{i}]")
            if found:
                return found
        return None
    if warm != cold or type(warm) is not type(cold):
        return f"{path}: {warm!r} != {cold!r}"
    return None


def test_projected_blocks_equal_the_cold_grouping(world):
    """The Blocks panel grouped from the projections equals the cold
    ``build_blocks_view`` over ``get_entries``: recorded windows with an
    off-slot canonical interval and an overlapping override (the earlier
    reset owns the overlap, #751a), heuristic blocks starting on the hour of
    their first leftover entry, a heuristic block clamped at the next
    recorded start, gap rows between non-adjacent blocks, the active
    block, an entry exactly at a reset (leftover), the fetch range's
    inclusive edges, two models, a fast-tier and a raw-cost entry, every
    leaf bit for bit (both inside a build). Detects: a projected block
    that owns an overlap entry twice, starts or clamps on the wrong
    boundary, loses a gap row, or reports another block's tokens."""
    import dataclasses
    import datetime as dt
    import sys
    from zoneinfo import ZoneInfo
    dash = sys.modules["_cctally_dashboard"]
    q = _query()
    import _lib_pricing
    other = sorted(_lib_pricing.current_pricing_snapshot().claude_pricing)[1]
    utc = dt.timezone.utc
    stamps = (
        "2026-02-28T05:00:00+00:00", "2026-02-28T11:05:00Z",
        "2026-02-28T11:40:00.5Z", "2026-02-28T14:59:30Z",
        "2026-02-28T15:00:10Z", "2026-02-28T15:00:50+00:00",
        "2026-02-28T20:00:30Z", "2026-02-28T21:10:00Z",
        "2026-02-28T22:00:06.999999Z", "2026-02-28T22:00:07Z",
        "2026-02-28T23:59:00Z", "2026-03-01T02:45:00Z",
        "2026-03-01T03:00:06Z", "2026-03-01T03:00:07Z",
        "2026-03-01T05:30:00Z", "2026-03-01T08:00:00Z",
        "2026-03-01T08:00:00+00:00", "2026-03-01T09:07:00Z",
        "2026-03-01T12:00:00Z", "2026-03-01T12:00:00.000001Z",
    )
    claude_file(world, "/p/a.jsonl", "s1", "/proj")
    for i, stamp in enumerate(stamps):
        row = claude_entry(world, "/p/a.jsonl", 0, 50 + 3 * i, ts=stamp,
                           model=(world["model"], other)[i % 2],
                           raw=0.004 if i % 7 == 3 else None)
        if i % 5 == 2:
            world["conn"].execute(
                "UPDATE session_entries SET speed = 'fast' WHERE id = ?",
                (row,))
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    r1 = dt.datetime(2026, 3, 1, 3, tzinfo=utc)
    r2 = dt.datetime(2026, 3, 1, 8, tzinfo=utc)
    windows = dict(
        recorded_windows=[r1, r2],
        block_start_overrides={r2: dt.datetime(2026, 3, 1, 2, 30,
                                               tzinfo=utc)},
        canonical_intervals={r1: (
            dt.datetime(2026, 2, 28, 22, 0, 7, tzinfo=utc),
            dt.datetime(2026, 3, 1, 3, 0, 7, tzinfo=utc))},
    )
    fetch_start = dt.datetime(2026, 2, 28, 5, tzinfo=utc)
    fetch_end = dt.datetime(2026, 3, 1, 12, tzinfo=utc)
    now = dt.datetime(2026, 3, 1, 9, 7, 30, tzinfo=utc)
    ns = vars(sys.modules["cctally"])  # the fixture's load (one query module)
    view_args = dict(now_utc=now, range_start=fetch_start,
                     range_end=fetch_end, display_tz=ZoneInfo("UTC"),
                     mode="auto", **windows)
    with q.using_cut(None):  # the cold builder
        cold = ns["build_blocks_view"](
            ns["get_entries"](fetch_start, fetch_end, skip_sync=True),
            **view_args)
    with q.using_cut(cut):
        projected = dash._rm_blocks(now, fetch_start=fetch_start,
                                    fetch_end=fetch_end, conn=world["conn"],
                                    **windows)
        assert projected is not q.MISS
        blocks, model_costs = projected
        warm = ns["build_blocks_view"]((), blocks=blocks,
                                       model_costs=model_costs, **view_args)
    anchors = [(b.anchor, b.is_gap) for b in cold.aggregated]
    assert ("recorded", False) in anchors and ("heuristic", False) in anchors
    assert any(gap for _a, gap in anchors), "non-vacuity: a gap row"
    assert any(b.is_active for b in cold.aggregated)
    found = _ulp_diff(dataclasses.asdict(warm), dataclasses.asdict(cold),
                      "view")
    assert found is None, found


def _seed_projects(world):
    """Six paths over three Monday weeks before ``_PERIOD_NOW``: one
    session in two files of one project, a second project, an orphan path
    (no ``session_files`` row), two file rows without a session id that
    share a filename stem (two sessions, #862 F8), a
    ``<synthetic>`` entry and entries exactly at week starts and at now."""
    import _lib_pricing
    other = sorted(_lib_pricing.current_pricing_snapshot().claude_pricing)[1]
    claude_file(world, "/p/a.jsonl", "s1", "/work/alpha")
    claude_file(world, "/p/b.jsonl", "s1", "/work/alpha")
    claude_file(world, "/p/c.jsonl", "s3", "/work/beta")
    claude_file(world, "/p/e.jsonl", None, "/work/beta")
    # #862 F8: a second file row without a session id sharing the stem
    # ``e`` in the same project and week: the walk counts each path, so two
    # sessions, never the one stem.
    claude_file(world, "/q/e.jsonl", None, "/work/beta")
    layout = (
        ("/p/a.jsonl", "2026-02-23T00:00:00Z"),
        ("/p/a.jsonl", "2026-02-23T00:00:00+00:00"),
        ("/p/b.jsonl", "2026-02-22T23:59:59.999999Z"),
        ("/p/c.jsonl", "2026-03-02T00:00:00.000Z"),
        ("/p/d.jsonl", "2026-03-04T10:00:00Z"),
        ("/p/e.jsonl", "2026-03-05T10:00:00Z"),
        ("/q/e.jsonl", "2026-03-05T11:00:00Z"),
        ("/p/b.jsonl", "2026-03-09T00:00:00+00:00"),
        ("/p/c.jsonl", "2026-03-09T12:00:00Z"),
        ("/p/d.jsonl", "2026-03-09T15:07:30Z"),
        ("/p/a.jsonl", "2026-03-09T15:07:30.000001Z"),
        # #862 F3: a second orphan sharing the stem ``d`` in the same week:
        # the walk counts each orphan by its path, two sessions.
        ("/q/d.jsonl", "2026-03-04T11:00:00Z"),
    )
    for i, (path, stamp) in enumerate(layout):
        claude_entry(world, path, 0, 70 + 11 * i, ts=stamp,
                     model=("<synthetic>" if i == 7 else
                            (world["model"], other)[i % 2]),
                     raw=0.003 if i % 4 == 1 else None)


def test_projected_projects_envelope_equals_the_cold_walk(world,
                                                          monkeypatch):
    """The dashboard Projects envelope built from the projections equals the
    full-window walk: week membership on the parsed instant (an entry exactly
    at a week start in two spellings, one at ``now``), ``<synthetic>``
    skipped, two files of one session in one project (one session), a path
    with no ``session_files`` row (``(unknown)``, counted by path), a file
    row without a session id (counted by path), per-week first/last seen,
    the trend arrays and the per-window session counts, every leaf bit for
    bit. Detects: a projected Projects panel
    that buckets an entry into the wrong week, double counts a resumed
    session, drops the orphan bucket, or counts synthetic usage."""
    import datetime as dt
    import sys
    dash = sys.modules["_cctally_dashboard"]
    q = _query()
    _seed_projects(world)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    now = dt.datetime.fromisoformat(_PERIOD_NOW)
    with q.using_cut(None):  # the cold builder
        cold = dash._build_projects_envelope(world["conn"], now_utc=now,
                                             use_envelope_memo=False)
    walks = []
    real_walk = dash._projects_iter_session_entries
    monkeypatch.setattr(dash, "_projects_iter_session_entries",
                        lambda *a, **k: walks.append(k) or real_walk(*a, **k))
    with q.using_cut(cut):
        warm = dash._build_projects_envelope(
            world["conn"], now_utc=now, use_projects_env_cache=True,
            use_envelope_memo=False)
    assert walks == [], "the projected build walked session_entries"
    keys = {p["key"] for p in cold["trend"]["projects"]}
    assert len(keys) >= 3, f"non-vacuity: {keys}"
    # #862 F3 positive control: one session (two files of ``/work/alpha``)
    # in several selected weeks is counted once per window union.
    alpha = [p for p in cold["trend"]["projects"]
             if p["bucket_path"] == "/work/alpha"]
    assert alpha and sum(alpha[0]["sessions_per_week"]) >= 2
    assert max(alpha[0]["session_counts_by_window"].values()) == 1
    assert len(cold["trend"]["weeks"]) >= 3
    found = _ulp_diff(warm, cold, "projects")
    assert found is None, found


@pytest.mark.parametrize("labels", ["envelope", "none"])
def test_projected_range_aggregates_equal_the_cold_folds(world, labels):
    """The All-only Claude legs (``projects.aggregate`` rows and the
    30-day ``daily_aggregate``) captured from the projections equal the cold
    capture-and-fold over ``iter_shared_range_entries``: the half-open range
    on the parsed instant (an entry exactly at the end is out, one at the
    start is in), New York days, ``<synthetic>`` skipped, the session and
    project identity of each path, the legacy labels and ``drillable``, and
    a withheld projects leg when no envelope was built, every leaf bit for
    bit. Detects: a projected aggregate that admits an
    entry past the range end, merges two projects or drops the orphan
    bucket, or publishes a projects leg with no routable population."""
    import datetime as dt
    import sys
    tui = sys.modules["_cctally_tui"]
    dash = sys.modules["_cctally_dashboard"]
    q = _query()
    _seed_projects(world)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    now = dt.datetime.fromisoformat(_PERIOD_NOW)
    legacy = None
    if labels == "envelope":
        legacy = dash.legacy_project_labels(dash._build_projects_envelope(
            world["conn"], now_utc=now, use_envelope_memo=False))
        assert legacy, "non-vacuity: some rows are drillable"
    args = dict(shared_start=dt.datetime(2026, 2, 23, tzinfo=dt.timezone.utc),
                shared_end_exclusive=now, now_utc=now,
                display_tz_name=_NY, legacy_labels=legacy)

    def build():
        capture = tui._tui_capture_claude_aggregates(world["conn"], **args)
        return capture, tui._tui_build_claude_aggregates_from_capture(
            capture, now_utc=now, display_tz_name=_NY, legacy_labels=legacy)

    with q.using_cut(None):  # the cold builder
        _capture, cold = build()
    with q.using_cut(cut):
        capture, warm = build()
    assert getattr(capture, "projected", None) is not None, (
        "the build's cut did not serve the aggregates")
    assert cold[1] == warm[1]
    if labels == "none":
        assert "projects" not in cold[0]
    else:
        assert len(cold[0]["projects"]) >= 3
    assert any(row.get("cost_usd") for row in cold[0]["daily"])
    found = _ulp_diff(warm[0], cold[0], "aggregates")
    assert found is None, found


# ── #862 T9 (I5a): the calibration population against its cold read ────────

_CAL_WEEK_START = "2026-08-03T00:00:00+00:00"   # inside the `opus-5` era
_CAL_WEEK_END = "2026-08-10T00:00:00+00:00"
_CAL_HORIZON = "2026-08-05T12:07:30+00:00"     # mid-slot: a partial edge
#: (stamp, cache_create, 1-hour part): the split filter's four boundaries in
#: complete and partial slots, and rows on, just inside and just outside both
#: window ends in 'Z', fractional and '+00:00' spellings.
_CAL_ROWS = (
    ("2026-08-03T00:00:00Z", 40, 25), ("2026-08-03T00:00:00+00:00", 40, 40),
    ("2026-08-02T23:59:59.999Z", 40, 25), ("2026-08-03T00:00:00.5Z", 0, None),
    ("2026-08-04T09:30:00Z", 40, None), ("2026-08-04T09:31:00Z", 40, 41),
    ("2026-08-04T09:32:00Z", 40, 40), ("2026-08-04T09:33:00Z", 0, None),
    ("2026-08-04T09:34:00Z", 900, 300), ("2026-08-05T12:00:00Z", 40, None),
    ("2026-08-05T12:01:00Z", 40, 41), ("2026-08-05T12:02:00Z", 40, 40),
    ("2026-08-05T12:03:00Z", 0, None), ("2026-08-05T12:07:29.999999Z", 40, 3),
    ("2026-08-05T12:07:30Z", 40, 25), ("2026-08-05T12:07:30+00:00", 40, 25),
    ("2026-08-05T12:08:00Z", 40, 25),
)
_CAL_MODELS = ("claude-opus-4-5", "claude-sonnet-4-5", "<synthetic>")


def _cal_regime(qc, qm, *, radius, centre_model):
    """A prediction-ready regime of the `opus-5` era: a radius of 1 admits
    every composition, a tiny one centred on another family none."""
    import datetime as dt
    era = qm.era_by_id("opus-5")
    probe = [qm.EntryRecord(
        at=dt.datetime.fromisoformat(_CAL_WEEK_START), model=centre_model,
        fresh=200_000, output=40_000, cache_create_total=0, cache_1h=0,
        cache_read=0)]
    family_shares, class_shares = qm.aggregate_composition(probe, era=era)
    start = dt.datetime.fromisoformat(_CAL_WEEK_START)
    return qc.ValidatedRegime(
        account_key=None, effective_from=start - dt.timedelta(days=30),
        effective_until=None, units_per_point=1234.5, interval_lo=1200.0,
        interval_hi=1300.0, status="ok", as_of=start,
        family_shares=dict(family_shares), class_shares=dict(class_shares),
        family_radius=radius, class_radius=radius, coefficient_era="opus-5",
        qualifications=(), fit_family_shares=None)


@pytest.mark.parametrize("account", [None, "acct-a", "unattributed"])
def test_projected_calibration_equals_the_cold_population(world, account):
    """The calibration population read from the kernel-2 lanes over
    ``[week_start, horizon)`` equals the cold `_week_entry_records` read:
    raw class quantities and class shares exactly, the family set exactly, the
    weighted units as the exact sum of the cold per-entry units rounded once
    (bit for bit with the cold builder, spec §4.2 item 1), and the same
    support verdict. Rows sit on the split filter's boundaries (1-hour NULL
    with a positive total, 1-hour above the total, 1-hour equal to it, a
    zero total) inside complete and partial slots and on both window ends.
    Detects: a lane that keeps an entry the calibration withholds, an edge
    that admits or drops a boundary row the cold predicate decides the other
    way, an account scope that differs, or units weighted under another era.
    """
    import datetime as dt
    import _lib_quota_calibration as qc
    import _lib_quota_model as qm
    from _lib_exact_sum import ExactSum
    q = _query()
    claude_file(world, "/p/cal.jsonl", "s-cal", "/proj")
    for i, (stamp, create, one_hour) in enumerate(_CAL_ROWS):
        claude_entry(world, "/p/cal.jsonl", 0, 100 + 7 * i, ts=stamp,
                     model=_CAL_MODELS[i % 3], create=create,
                     one_hour=one_hour,
                     account=(None, "acct-a", "unattributed", "acct-b")[i % 4])
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("claude",))
    start = dt.datetime.fromisoformat(_CAL_WEEK_START)
    horizon = dt.datetime.fromisoformat(_CAL_HORIZON)
    interval = (start, dt.datetime.fromisoformat(_CAL_WEEK_END))
    era = qm.era_by_id("opus-5")
    import _cctally_forecast as forecast
    records = forecast._week_entry_records(start, horizon,
                                           account_key=account)
    lanes = q.calibration_lanes(cut, "opus-5",
                                q.Window.half_open_text(start, horizon),
                                account=account, conn=world["conn"])
    general = [r for r in records if qm.family_participation(
        qm.normalize_family(r.model)) == "general"]
    kept = [r for r in general if qm.token_class_units(r) is not None]
    assert kept and len(kept) < len(general), (
        "non-vacuity: the filter keeps some general entries and drops some")
    assert lanes, "non-vacuity: the lanes hold the window's entries"

    with q.using_cut(None):  # the cold builder
        cold_shares = qm.aggregate_composition(records, era=era)
    warm_shares = qm.aggregate_lane_composition(lanes, era=era)
    assert warm_shares[1] == cold_shares[1], "class shares are exact"
    # Key order is incidental: every consumer of the shares is an fsum or
    # a per-key lookup.
    assert set(warm_shares[0]) == set(cold_shares[0])
    for family, share in cold_shares[0].items():
        assert warm_shares[0][family] == share, family
    raw = {name: 0 for name in qm.TOKEN_CLASSES}
    for record in kept:
        for name, qty in qm.token_class_units(record).items():
            raw[name] += int(qty)
    got = {name: 0 for name in qm.TOKEN_CLASSES}
    for lane in lanes:
        if qm.family_participation(qm.normalize_family(lane.model)) \
                == "general":
            for name in qm.TOKEN_CLASSES:
                got[name] += int(lane.quantities[name].value("ieee"))
    assert got == raw

    exact_units = ExactSum.of(
        [qm.weighted_units(r, era) for r in kept]).value("ieee")
    supported = _cal_regime(qc, qm, radius=1.0,
                            centre_model="claude-opus-4-5")
    warm = qc.apply_regime_lanes(supported, lanes, interval=interval)
    with q.using_cut(None):  # the cold builder
        cold = qc.apply_regime(supported, records, interval=interval)
    assert isinstance(warm, qc.AppliedQuota), warm
    assert warm.units == exact_units
    assert warm.consumed_points == exact_units / supported.units_per_point
    assert warm.consumed_points == cold.consumed_points

    drifted = _cal_regime(qc, qm, radius=1e-6, centre_model="claude-sonnet-4-5")
    assert qc.apply_regime_lanes(drifted, lanes, interval=interval) \
        == qc.apply_regime(drifted, records, interval=interval) \
        == qc.ApplyRejection.UNSUPPORTED_COMPOSITION


# ── #862 T10: per-reader read-scope verdicts (§5.4 Codex root eligibility) ──

# ── Codex root configuration facts (§5.4 Codex root eligibility) ───────────

def sync_root_configuration(w, configured):
    owner = w["owner"]
    for _ in range(100):
        if not owner.sync_root_configuration(
                w["conn"], deadline=time.monotonic() + 30,
                configured_root_keys=frozenset(configured)):
            return
    raise AssertionError("the root configuration never converged")


def _facts(w, table):
    generation = w["owner"].active_generation(w["conn"], "codex").generation
    return sorted(w["conn"].execute(
        f"SELECT basename, path, root_key, last_byte_offset FROM {table}"
        " WHERE generation = ? AND v_to IS NULL", (generation,)).fetchall())


def _check_root_configuration(w, configured):
    """The stored facts equal their definition over the base cursors: the
    retired copies are the cursors of the candidate roots
    (``codex_withholding_candidates``: entry and registry roots outside the
    configured ones); the cursor facts are every other cursor whose
    basename has a retired copy."""
    import _cctally_cache as cache
    conn = w["conn"]
    retired = cache.codex_withholding_candidates(conn, frozenset(configured))
    cursors = conn.execute(
        "SELECT path, source_root_key, last_byte_offset"
        " FROM codex_session_files").fetchall()
    copies = sorted((p.rsplit("/", 1)[-1], p, r, int(o or 0))
                    for p, r, o in cursors if r in retired)
    bases = {row[0] for row in copies}
    facts = sorted((p.rsplit("/", 1)[-1], p, r, int(o or 0))
                   for p, r, o in cursors if r not in retired
                   and p.rsplit("/", 1)[-1] in bases)
    assert _facts(w, "codex_retired_copies") == copies
    assert _facts(w, "codex_cursor_facts") == facts
    return copies, facts


def _root_estate(w):
    for root, path, native, offset in (
            ("CUR", "/home/cur/r-a.jsonl", "n-a", 500),
            ("CUR", "/home/cur/r-b.jsonl", "n-b", 50),
            ("CUR", "/home/cur/r-c.jsonl", "n-c", 70),
            ("OLD", "/home/old/r-a.jsonl", "n-a", 400),
            ("OLD2", "/home/old2/r-b.jsonl", "n-b", 30)):
        codex_entry(w, root, path, f"conv-{root}-{native}", 10, 5)
        codex_file(w, root, path, native, offset=offset)


ROOT_CASES = {
    # (mutation, configured roots after it)
    "steady": (lambda w: None, {"CUR"}),
    "retire_root": (lambda w: None, {"CUR", "OLD2"}),
    "add_root": (lambda w: None, {"CUR"}),
    "registry_root": (lambda w: (w["conn"].execute(
        "INSERT INTO codex_source_roots (source_root_key,"
        " canonical_root_path, first_seen_utc, last_seen_utc)"
        " VALUES ('OLD3', '/home/old3', 't', 't')"), codex_file(
            w, "OLD3", "/home/old3/r-c.jsonl", "n-c", offset=1)), {"CUR"}),
    "current_copy_advances": (lambda w: w["conn"].execute(
        "UPDATE codex_session_files SET last_byte_offset = 900"
        " WHERE path = '/home/cur/r-a.jsonl'"), {"CUR"}),
    "retired_copy_advances": (lambda w: w["conn"].execute(
        "UPDATE codex_session_files SET last_byte_offset = 950"
        " WHERE path = '/home/old/r-a.jsonl'"), {"CUR"}),
    "new_retired_basename": (lambda w: codex_file(
        w, "OLD", "/home/old/r-c.jsonl", "n-c", offset=9), {"CUR"}),
    "last_retired_copy_deleted": (lambda w: w["conn"].execute(
        "DELETE FROM codex_session_files"
        " WHERE path = '/home/old2/r-b.jsonl'"), {"CUR"}),
    "current_copy_added": (lambda w: codex_file(
        w, "CUR", "/home/cur/x/r-a.jsonl", "n-a2", offset=3), {"CUR"}),
    "retired_cursor_rehomed": (lambda w: w["conn"].execute(
        "UPDATE codex_session_files SET source_root_key = 'CUR'"
        " WHERE path = '/home/old2/r-b.jsonl'"), {"CUR"}),
}


@pytest.mark.parametrize("case", sorted(ROOT_CASES))
def test_root_configuration_facts_follow_roots_and_cursors(world, case):
    """§5.4 / §7.2 item 2 *Roots*: after bootstrap the owner builds the
    retired-copy and cursor facts of the live root configuration, and keeps
    them equal to their base definition through a root retired or added
    (a configuration change rebuilds them in bounded pages), a current or a
    retired copy advancing, a retired cursor for a new basename, the last
    retired copy of a basename deleted, a current copy added, and a retired
    cursor re-homed under a configured root. Detects facts that are never
    built, survive a root change, or miss a basename that gained or lost
    its retired copy."""
    _root_estate(world)
    arm_and_bootstrap(world)
    sync_root_configuration(world, {"CUR"})
    copies, facts = _check_root_configuration(world, {"CUR"})
    assert copies and facts, "non-vacuity: the estate has retired copies"
    mutate, configured = ROOT_CASES[case]
    mutate(world)
    if case == "add_root":
        sync_root_configuration(world, {"CUR", "OLD2"})
    drive(world, "codex")
    sync_root_configuration(world, configured)
    _check_root_configuration(world, configured)


def test_root_configuration_rebuild_is_paged(world, monkeypatch):
    """A configuration change rebuilds the facts in pages of at most
    ``max_rows`` cursors per fenced transaction, and readers of an
    unfinished rebuild see no completion marker. Detects an unbounded
    rebuild transaction."""
    owner = world["owner"]
    for index in range(30):
        codex_file(world, "OLD", f"/home/old/p-{index:02d}.jsonl",
                   f"n-{index}", offset=index)
        codex_file(world, "CUR", f"/home/cur/p-{index:02d}.jsonl",
                   f"n-{index}", offset=index)
    codex_entry(world, "OLD", "/home/old/p-00.jsonl", "conv-o", 10, 5)
    arm_and_bootstrap(world)
    steps = 0
    while owner.sync_root_configuration(
            world["conn"], budget=owner.TxBudget(max_rows=8),
            deadline=time.monotonic() + 30,
            configured_root_keys=frozenset({"CUR"}), max_transactions=1):
        steps += 1
        assert steps < 50
        assert not owner.root_configuration_complete(
            world["conn"], frozenset({"OLD"}))
    assert steps >= 60 // 8, "paged in bounded transactions"
    assert owner.root_configuration_complete(world["conn"],
                                             frozenset({"OLD"}))
    _check_root_configuration(world, {"CUR"})


def test_root_configuration_clear_and_backfill_are_paged(world):
    """§1 projector budgets for both unbounded writes of the root facts: a
    configuration change's first page clears the generation's facts in
    pages instead of one transaction, and a retired cursor with a new
    basename leaves its facts' backfill to the owner's paged step instead
    of scanning every cursor inside the applier's transaction. Every fenced
    step changes at most about two pages of rows, and the facts converge to
    their definition. Detects an unbounded clear or backfill transaction."""
    owner = world["owner"]
    conn = world["conn"]
    for index in range(30):
        codex_file(world, "OLD", f"/home/old/p-{index:02d}.jsonl",
                   f"n-{index}", offset=index)
        codex_file(world, "CUR", f"/home/cur/p-{index:02d}.jsonl",
                   f"n-{index}", offset=index)
    codex_entry(world, "OLD", "/home/old/p-00.jsonl", "conv-o", 10, 5)
    arm_and_bootstrap(world)
    sync_root_configuration(world, {"CUR"})
    copies, facts = _check_root_configuration(world, {"CUR"})
    assert len(copies) == len(facts) == 30, "non-vacuity: 60 fact rows"
    page = 8

    def paged(configured):
        steps = 0
        while True:
            before = conn.total_changes
            more = owner.sync_root_configuration(
                conn, budget=owner.TxBudget(max_rows=page),
                deadline=time.monotonic() + 30,
                configured_root_keys=frozenset(configured),
                max_transactions=1)
            changed = conn.total_changes - before
            assert changed <= 2 * page + 8, (
                f"one root-configuration step changed {changed} rows")
            steps += 1
            if not more:
                return steps
            assert steps < 200

    # OLD configured: nothing is retired, so all 60 rows are cleared.
    paged({"CUR", "OLD"})
    _check_root_configuration(world, {"CUR", "OLD"})
    paged({"CUR"})
    _check_root_configuration(world, {"CUR"})

    for index in range(20):
        codex_file(world, "CUR", f"/home/cur/d{index:02d}/q.jsonl",
                   f"q-{index}", offset=index)
    drive(world, "codex")
    codex_file(world, "OLD", "/home/old/q.jsonl", "q-old", offset=99)
    drive(world, "codex")
    assert not owner.root_configuration_complete(conn, frozenset({"OLD"})), (
        "the new basename's backfill is left to the owner's paged step")
    assert paged({"CUR"}) >= 2
    _check_root_configuration(world, {"CUR"})


def _verdict_case(world, case):
    """One root fixture for the no-lag gate: configured root ``CUR``
    (recognized), retired roots ``OLD`` and (overlapping) ``OLD2``, and the
    reader's pinned discovery and retired-cursor witness."""
    import _cctally_cache as cache
    conn = world["conn"]
    current, retired, other = "/home/cur/r-a.jsonl", "/home/old/r-a.jsonl", \
        "/home/old2/r-a.jsonl"
    codex_entry(world, "CUR", current, "conv-a", 10, 50)
    codex_entry(world, "OLD", retired, "conv-old", 11, 50)
    codex_file(world, "CUR", current, "n-a", offset=500)
    codex_file(world, "OLD", retired, "n-a", offset=400)
    discovered = ((current, "CUR"),)
    witness = frozenset({retired})
    if case == "lag":
        conn.execute("UPDATE codex_session_files SET last_byte_offset = 300"
                     " WHERE path = ?", (current,))
    elif case == "own_cursor_missing":
        conn.execute("DELETE FROM codex_session_files WHERE path = ?",
                     (current,))
    elif case == "overlapping_retired_root":
        codex_entry(world, "OLD2", other, "conv-old2", 12, 50)
        codex_file(world, "OLD2", other, "n-a", offset=900)
        witness = frozenset({retired, other})
    elif case == "stale_new_retired_cursor":
        codex_entry(world, "OLD", "/home/old/r-new.jsonl", "conv-new", 12, 5)
        codex_file(world, "OLD", "/home/old/r-new.jsonl", "n-new", offset=7)
    elif case == "retired_only_in_witness":
        codex_entry(world, "OLD", "/home/old/r-home.jsonl", "conv-h", 12, 5)
        codex_file(world, "OLD", "/home/old/r-home.jsonl", "n-h", offset=7)
        witness = frozenset({retired, "/home/old/r-home.jsonl"})
    elif case == "missing_witness":
        # A retired-only rollout with no witness at all: any such cursor
        # makes the discovery stale.
        codex_entry(world, "OLD", "/home/old/r-home.jsonl", "conv-h", 12, 5)
        codex_file(world, "OLD", "/home/old/r-home.jsonl", "n-h", offset=7)
        witness = None
    elif case == "no_retired_copy":
        discovered = (("/home/cur/r-b.jsonl", "CUR"),)
    elif case == "relative_retired_path":
        codex_entry(world, "OLD", "sessions/r-a.jsonl", "conv-rel", 12, 5)
        codex_file(world, "OLD", "sessions/r-a.jsonl", "n-a", offset=600)
        witness = frozenset({retired, "sessions/r-a.jsonl"})
    elif case == "unrecognized_scope":
        pass
    elif case != "withhold":
        raise AssertionError(case)
    recognized = frozenset() if case == "unrecognized_scope" else \
        frozenset({"CUR"})
    scope = cache._CodexPruneScope(configured_root_keys=frozenset({"CUR"}),
                                   recognized_root_keys=recognized)
    return cache.CodexReadScopeEvidence(
        scope=scope, observed_at=0.0, configured_root_keys=frozenset({"CUR"}),
        candidate_root_keys=frozenset({"OLD"}), discovered=discovered,
        retired_witness=witness)


_VERDICT_CASES = {
    "withhold": "withhold", "lag": "lag", "own_cursor_missing": "lag",
    "overlapping_retired_root": "lag", "stale_new_retired_cursor": "stale",
    "retired_only_in_witness": "withhold", "missing_witness": "stale",
    "no_retired_copy": "withhold", "relative_retired_path": "lag",
    "unrecognized_scope": "withhold",
}


@pytest.mark.parametrize("case", sorted(_VERDICT_CASES))
def test_read_scope_verdict_equals_the_cold_gate(world, case):
    """§5.4 / §8.2 *Roots*: the reader's verdict over its own pinned witness
    equals ``_codex_read_scope_verdict`` on the same snapshot for the root
    fixtures (lag, a missing own cursor, overlapping retired roots, a new
    retired cursor the witness lacks (stale), a retired-only rollout the
    witness holds (withheld), no witness, no retired copy, a relative
    retired path, an unrecognized scope). Detects a reader that drops a
    rule (a lagging copy hidden by withholding, a new retired rollout never
    surfaced) or that reads every configured cursor."""
    import _cctally_cache as cache
    q = _query()
    evidence = _verdict_case(world, case)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("codex",))
    assert cut is not None
    candidates = cache.codex_withholding_candidates(
        world["conn"], evidence.configured_root_keys)
    cold = cache._codex_read_scope_verdict(
        world["conn"], evidence.scope, candidates, evidence.discovered,
        evidence.retired_witness)
    assert cold == _VERDICT_CASES[case], "the fixture reaches its branch"
    verdicts = q.read_scope_verdicts(cut, evidence, conn=world["conn"])
    assert verdicts.verdict == cold
    assert verdicts.lags == cache.codex_read_scope_lags(world["conn"],
                                                         evidence)


def test_two_readers_at_one_head_keep_their_own_verdicts(world):
    """§5.4: a verdict is per reader, never shared state. Two readers at one
    cache head hold different pinned witnesses: a retired-only rollout
    created between them is ``stale`` for the reader whose witness predates
    it and withheld for the one whose witness holds it."""
    import dataclasses
    q = _query()
    early = _verdict_case(world, "withhold")
    codex_entry(world, "OLD", "/home/old/r-late.jsonl", "conv-late", 12, 5)
    codex_file(world, "OLD", "/home/old/r-late.jsonl", "n-late", offset=3)
    late = dataclasses.replace(early, retired_witness=frozenset(
        {"/home/old/r-a.jsonl", "/home/old/r-late.jsonl"}))
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("codex",))
    assert [q.read_scope_verdicts(cut, evidence, conn=world["conn"]).verdict
            for evidence in (early, late, early)] == [
        "stale", "withhold", "stale"]


def test_read_scope_verdict_reads_no_configured_cursor_history(world):
    """§5.4: the verdict reads the retired roots' cursors and the pending
    rollouts' own cursors only, so doubling the configured roots' unrelated
    cursors does not move its base reads (the cold gate reads them all).
    Detects a reader whose cost grows with the configured roots' history."""
    q = _query()
    evidence = _verdict_case(world, "withhold")
    arm_and_bootstrap(world)

    def rows_read(extra):
        for index in range(extra):
            codex_file(world, "CUR", f"/home/cur/x-{extra}-{index}.jsonl",
                       f"n-{extra}-{index}", offset=1)
        q.reading  # noqa: B018 (import side effect only)
        drive(world, "codex")
        cut = q.capture_cut(world["conn"], ("codex",))
        seen = []
        world["conn"].set_trace_callback(seen.append)
        try:
            assert q.read_scope_verdicts(
                cut, evidence, conn=world["conn"]).verdict == "withhold"
        finally:
            world["conn"].set_trace_callback(None)
        total = 0
        for sql in seen:
            if "codex_session_files" in sql and sql.lstrip().upper(
                    ).startswith("SELECT"):
                total += len(world["conn"].execute(sql).fetchall())
        return total

    small = rows_read(5)
    big = rows_read(10)
    assert small == big > 0


# ── #862 T10: Codex windows and periods against the cold kernels ────────────

def _codex_period_estate(world):
    """Entries over three UTC days in two models and two accounts, under the
    configured root ``CUR`` and the retired root ``OLD`` (an absolute path,
    withheld, and a relative one, kept), with rows exactly at both window
    edges in three spellings and an equal-instant pair."""
    rows = [
        ("CUR", "/c/a.jsonl", "conv-a", "acct-1", "gpt-5", 100, 10,
         "2026-03-01T00:00:00Z"),
        ("CUR", "/c/a.jsonl", "conv-a", "acct-1", "gpt-5-codex", 200, 50,
         "2026-03-01T05:07:00.250000+00:00"),
        ("CUR", "/c/b.jsonl", "conv-b", "acct-2", "gpt-5", 300, 400,
         "2026-03-02T23:59:59.999999Z"),
        ("CUR", "/c/b.jsonl", "conv-b", None, "gpt-5-codex", 70, 0,
         "2026-03-02T12:00:00+00:00"),
        ("CUR", "/c/b.jsonl", "conv-b", None, "gpt-5", 71, 3,
         "2026-03-02T12:00:00+00:00"),
        ("OLD", "/old/x.jsonl", "conv-x", "acct-1", "gpt-5", 900, 0,
         "2026-03-02T01:00:00Z"),
        ("OLD", "rel/x.jsonl", "conv-r", "acct-1", "gpt-5", 33, 1,
         "2026-03-02T01:00:00Z"),
        ("CUR", "/c/a.jsonl", "conv-a", "acct-1", "gpt-5", 55, 5,
         "2026-03-03T08:15:00Z"),
        ("CUR", "/c/a.jsonl", "conv-a", "acct-1", "gpt-5", 66, 6,
         "2026-03-03T09:00:00.000Z"),
    ]
    for root, path, conv, acct, model, tokens, cached, ts in rows:
        codex_entry(world, root, path, conv, 0, tokens, account=acct,
                    model=model, cached=cached, ts=ts)


def _cold_codex_entries(world, start, end_exclusive, scope, account=None):
    import _cctally_cache as cache
    import _lib_jsonl
    import _lib_pricing
    out = []
    for row in world["conn"].execute(
            "SELECT timestamp_utc, session_id, model, input_tokens,"
            " cached_input_tokens, output_tokens, reasoning_output_tokens,"
            " total_tokens, source_path, source_root_key, account_key, id"
            " FROM codex_session_entries WHERE timestamp_utc >= ?"
            " AND timestamp_utc < ? ORDER BY timestamp_utc, source_root_key,"
            " conversation_key, id",
            (start.isoformat(), end_exclusive.isoformat())):
        if scope is not None and cache.codex_row_withheld(
                scope, row[9], row[8]):
            continue
        if account is not None and row[10] != account:
            continue
        out.append(_lib_jsonl.CodexEntry(
            timestamp=dt.datetime.fromisoformat(
                row[0].replace("Z", "+00:00")),
            session_id=row[1], model=row[2], input_tokens=row[3],
            cached_input_tokens=row[4], output_tokens=row[5],
            reasoning_output_tokens=row[6], total_tokens=row[7],
            source_path=row[8], cost_usd=_lib_pricing._calculate_codex_entry_cost(
                row[2], row[3], row[4], row[5], row[6], "standard")))
    return out


@pytest.mark.parametrize("granularity", ("day", "month"))
@pytest.mark.parametrize("tz_name", ("UTC", "America/New_York"))
@pytest.mark.parametrize("scoped", (False, True))
def test_codex_periods_equal_the_cold_buckets(world, granularity, tz_name,
                                              scoped):
    """§6 T3: Codex period buckets from the projections equal
    ``_aggregate_codex_daily``/``_monthly`` over the cold qualified window
    ``[start, end)`` (text bounds, UTC): bucket keys in the display zone,
    integer token sums, first-seen model order, the cost-descending model
    breakdowns, and money equal to the exact sum of the cold per-entry costs
    (§5.3a: each bucket and model node rounded once). Under a recognized
    scope a retired root's absolute path is withheld and its relative path
    kept, as ``codex_row_withheld`` decides. Detects a bucket keyed in the
    wrong zone, an edge row admitted past the half-open end or dropped at
    the inclusive start, a withheld row counted, or a model order taken from
    anything but the first witness."""
    import math
    import zoneinfo
    import _cctally_cache as cache
    import _lib_aggregators as agg
    q = _query()
    _codex_period_estate(world)
    arm_and_bootstrap(world)
    cut = q.capture_cut(world["conn"], ("codex",))
    scope = (cache._CodexPruneScope(
        configured_root_keys=frozenset({"CUR"}),
        recognized_root_keys=frozenset({"CUR"})) if scoped else None)
    start = dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc)
    end = dt.datetime(2026, 3, 3, 9, tzinfo=dt.timezone.utc)
    cold_entries = _cold_codex_entries(world, start, end, scope)
    fold = (agg._aggregate_codex_daily if granularity == "day"
            else agg._aggregate_codex_monthly)
    cold = fold(cold_entries, tz_name=tz_name, speed="standard")
    warm = q.codex_periods(cut, granularity, zoneinfo.ZoneInfo(tz_name),
                           start=start, end_exclusive=end, root_scope=scope,
                           conn=world["conn"])
    assert [row.bucket for row in warm] == [b.bucket for b in cold]
    key_fn = ((lambda e: e.timestamp.astimezone(zoneinfo.ZoneInfo(
        tz_name)).strftime("%Y-%m-%d")) if granularity == "day" else
        (lambda e: e.timestamp.astimezone(zoneinfo.ZoneInfo(
            tz_name)).strftime("%Y-%m")))
    for row, bucket in zip(warm, cold):
        members = [e for e in cold_entries if key_fn(e) == bucket.bucket]
        assert (row.totals.token("input"), row.totals.token("cached_input"),
                row.totals.token("output"),
                row.totals.token("reasoning_output")) == (
            bucket.input_tokens, bucket.cached_input_tokens,
            bucket.output_tokens, bucket.reasoning_output_tokens)
        assert row.totals.cost("standard") == math.fsum(
            e.cost_usd for e in members)
        assert [m for m, _t in row.models] == bucket.models
        for model, totals in row.models:
            assert totals.cost("standard") == math.fsum(
                e.cost_usd for e in members if e.model == model)
    assert scoped is False or not any(
        e.source_path == "/old/x.jsonl" for e in cold_entries), (
        "non-vacuity: the scope withholds the retired absolute path")
    assert any(e.source_path == "rel/x.jsonl" for e in cold_entries)


def test_mixed_codex_slot_and_edge_retract_only_corrected_tier(world):
    """A corrected tier must reach complete-slot and edge reads and the budget."""
    q = _query()
    conn = world["conn"]
    ids = [codex_entry(world, "R1", "/r/a.jsonl", "c1", minute, 100000, cached=40000)
           for minute in (16, 18, 20, 22)]
    conn.execute("UPDATE codex_session_entries SET service_tier='fast' WHERE id=?", (ids[1],))
    arm_and_bootstrap(world)
    for units in (4, 5):
        if units == 5:
            conn.execute("UPDATE codex_session_entries SET service_tier='fast' WHERE id=?", (ids[2],))
            drive(world, "codex")
        cut = q.capture_cut(conn, ("codex",))
        start = dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc)
        for minute, count in ((22, units), (30, units + 1)):
            end = start + dt.timedelta(minutes=minute)
            totals = q.codex_window(cut, q.Window.half_open(start, end), conn=conn).totals
            assert totals.cost("auto") == pytest.approx(0.08011 * count)
            assert totals.cost("cache_saved_auto") == pytest.approx(0.045 * count)
            assert q.codex_budget_spend(cut, start, end, speed="auto", conn=conn).value(
                "ieee") == pytest.approx(0.08011 * count)
    # Even a matching cut cannot certify legacy requests before enrichment.
    import _cctally_cache
    conn.execute("INSERT INTO cache_meta VALUES ('codex_service_tier_pending','1')")
    with pytest.raises(_cctally_cache.CodexHistoryUnavailable):
        q.codex_budget_spend(cut, start, end, speed="auto", conn=conn)
    with pytest.raises(_cctally_cache.CodexHistoryUnavailable):
        q.codex_population(cut, q.Window.half_open(start, end), conn=conn)
    assert q.codex_budget_spend(cut, start, end, speed="fast", conn=conn).value(
        "ieee") == pytest.approx(0.08011 * 8)


def test_codex_window_reads_rollups_not_rollout_paths(world):
    """§5.4: a Codex window's complete slots come from the rollup, whose key
    carries no rollout path, so doubling the rollout files inside one slot
    leaves the window's projection and base reads unchanged. Detects a
    reader that enumerates contributions (one row per rollout path)."""
    q = _query()
    _codex_period_estate(world)
    arm_and_bootstrap(world)

    def counted(extra):
        for index in range(extra):
            codex_entry(world, "CUR", f"/c/many-{extra}-{index}.jsonl",
                        f"conv-m{extra}-{index}", 0, 5,
                        ts="2026-03-01T10:20:00Z")
        drive(world, "codex")
        cut = q.capture_cut(world["conn"], ("codex",))
        seen = []
        world["conn"].set_trace_callback(seen.append)
        try:
            totals = q.codex_window(cut, q.Window.half_open_text(
                dt.datetime(2026, 3, 1, tzinfo=dt.timezone.utc),
                dt.datetime(2026, 3, 3, 9, tzinfo=dt.timezone.utc)),
                conn=world["conn"])
        finally:
            world["conn"].set_trace_callback(None)
        rows = sum(len(world["conn"].execute(sql).fetchall()) for sql in seen
                   if sql.lstrip().upper().startswith("SELECT")
                   and "accounting_feed_state" not in sql
                   and "read_model_generations" not in sql)
        return rows, totals.count

    (small, n_small), (big, n_big) = counted(4), counted(8)
    assert n_big == n_small + 8
    assert small == big



# ── #862 FR-D2: Codex publication reads at boundaries, ties and accounts ────

_UTC = dt.timezone.utc


def _hour_window(q, hours=1):
    return q.Window.half_open_text(dt.datetime(2026, 3, 1, tzinfo=_UTC),
                                   dt.datetime(2026, 3, 1, hours, tzinfo=_UTC))


@pytest.mark.parametrize("rollup", (False, True), ids=("groups", "rollup"))
@pytest.mark.parametrize("witness", ("first", "last"))
def test_codex_population_never_hands_a_consumer_a_split_unit(
        world, witness, rollup):
    """#862 FR-D2 F1: a boundary instant on a unit's first or last witness.
    The slot 00:15-00:30 holds one group of ``/r/a.jsonl`` (00:16 and 00:20)
    and one row of ``/r/b.jsonl`` (00:18) under the same compact rollup
    key. Every unit the population returns must lie wholly on one side of
    the boundary for the half-open consumers (``ts < b``: cycles, budgets,
    the trailing day) and for the inclusive ones (``ts <= b``: the quota
    milestones' cumulative dollars), so counting units by their first
    witness gives the rows' own counts. Detects: a unit whose first entry
    sits exactly on a milestone kept whole (``first < b <= last``), which
    counts the slot's later entries at the milestone (warm 3, cold 1)."""
    q = _query()
    codex_thread(world, "R1", "c1", "n1", "/r/a.jsonl", cwd="/w")
    codex_file(world, "R1", "/r/a.jsonl", "n1")
    codex_thread(world, "R1", "c2", "n2", "/r/b.jsonl", cwd="/w")
    codex_file(world, "R1", "/r/b.jsonl", "n2")
    minutes = {"/r/a.jsonl": (5, 16, 20, 40), "/r/b.jsonl": (18,)}
    for path, values in minutes.items():
        conversation = "c1" if path.endswith("a.jsonl") else "c2"
        for minute in values:
            codex_entry(world, "R1", path, conversation, minute, 100)
    arm_and_bootstrap(world)
    conn = world["conn"]
    cut = q.capture_cut(conn, ("codex",))
    b = dt.datetime(2026, 3, 1, 0, 16 if witness == "first" else 20,
                    tzinfo=_UTC)
    b_us = q.to_us(b)
    units = q.codex_population(cut, _hour_window(q), boundaries=[b],
                               rollup=rollup, conn=conn)
    rows = [q.to_us(dt.datetime(2026, 3, 1, 0, m, tzinfo=_UTC))
            for values in minutes.values() for m in values]
    assert sum(u.n for u in units) == len(rows)
    for label, side in (("half-open", lambda ts: ts < b_us),
                        ("inclusive", lambda ts: ts <= b_us)):
        split = [u for u in units if side(u.first[0]) != side(u.last[0])]
        assert not split, (label, split)
        assert sum(u.n for u in units if side(u.first[0])) == sum(
            1 for ts in rows if side(ts)), label


def test_codex_rollup_units_keep_the_cold_tie_order(world):
    """#862 FR-D2 F9: two models first seen at the same instant in one root,
    in two conversations whose key order is opposite to their entry ids.
    The cold encounter order is ``(timestamp, root, conversation, id)``, so
    ``gpt-5-codex`` (conversation ``c-a``) is first seen before ``gpt-5``
    (``c-z``, the lower id). Detects: compact rollup units, which carry no
    conversation, breaking the tie by entry id, so a period's first-seen
    model order differs from the cold fold's."""
    q = _query()
    import _cctally_dashboard_sources as src
    codex_thread(world, "R1", "c-z", "nz", "/r/z.jsonl", cwd="/w")
    codex_file(world, "R1", "/r/z.jsonl", "nz")
    codex_thread(world, "R1", "c-a", "na", "/r/y.jsonl", cwd="/w")
    codex_file(world, "R1", "/r/y.jsonl", "na")
    stamp = "2026-03-01T00:20:00.000Z"
    codex_entry(world, "R1", "/r/z.jsonl", "c-z", 0, 100, model="gpt-5",
                ts=stamp)
    codex_entry(world, "R1", "/r/y.jsonl", "c-a", 0, 100,
                model="gpt-5-codex", ts=stamp)
    codex_entry(world, "R1", "/r/z.jsonl", "c-z", 50, 100, model="gpt-5")
    arm_and_bootstrap(world)
    conn = world["conn"]
    cut = q.capture_cut(conn, ("codex",))
    units = q.codex_population(cut, _hour_window(q, 2), rollup=True,
                               conn=conn)
    warm = list(dict.fromkeys(
        e.model for e in src._projected_codex_rollup_entries(
            units, speed="standard")))
    cold = list(dict.fromkeys(row[4] for row in sorted(conn.execute(
        "SELECT timestamp_utc, source_root_key, conversation_key, id, model"
        " FROM codex_session_entries").fetchall())))
    assert cold == ["gpt-5-codex", "gpt-5"], "non-vacuity: the tie inverts"
    assert warm == cold


def _steps(conn, fn):
    n = [0]

    def tick():
        n[0] += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        value = fn()
    finally:
        conn.set_progress_handler(None, 1)
    return n[0], value


def test_codex_merged_reads_seek_only_the_accounts_present(world):
    """#862 FR-D2 F5 (Amendment R5a): a merged Codex read seeks the accounts
    present on the UTC days its slots cover (``CODEX_ACCOUNT_DAY_KIND``),
    never every account of the generation. Two and then twelve historical
    accounts, each with entries only 120 days before the window, cost the
    window's rollup totals, both projected populations and a computed
    crossing interval nothing: their VM steps are identical, as are their
    results. Detects: a merged read that enumerates every account the
    rollup carries (one seek per lifetime account, per read)."""
    import _lib_read_models as rm
    q = _query()
    codex_thread(world, "R1", "c1", "n1", "/r/a.jsonl", cwd="/w")
    codex_file(world, "R1", "/r/a.jsonl", "n1")
    for minute, account in ((5, "acct-a"), (20, "acct-b"), (40, "acct-a"),
                            (95, "acct-a")):
        codex_entry(world, "R1", "/r/a.jsonl", "c1", minute, 100,
                    account=account)
    conn = world["conn"]

    def historical(start, count):
        for i in range(start, start + count):
            codex_entry(world, "R1", "/r/old.jsonl", "c1", 0, 10,
                        account=f"acct-old-{i:02d}",
                        ts=f"2025-11-01T{i % 24:02d}:10:00.000Z")

    historical(0, 2)
    arm_and_bootstrap(world)

    def measure():
        cut = q.capture_cut(conn, ("codex",))
        pc = cut.of("codex")
        window = _hour_window(q, 2)
        lo = (rm.parse_ts_us(_ts(0)), "", 0)
        hi = (rm.parse_ts_us(_ts(100)), "/r/a.jsonl", 10 ** 9)
        reads = {
            "window": lambda: q.codex_window(cut, window, conn=conn).count,
            "rollup": lambda: len(q.codex_population(
                cut, window, rollup=True, conn=conn)),
            "groups": lambda: len(q.codex_population(cut, window,
                                                     conn=conn)),
            "crossing": lambda: q.crossing_interval(
                conn, pc.generation, "R1", rm.MERGED_PARTITION, lo, hi,
                at=pc.applied_seq)[0].get("input"),
        }
        return {name: _steps(conn, fn) for name, fn in reads.items()}

    measure()  # warm: the statements' first preparation reads the schema
    small = measure()
    historical(2, 10)
    drive(world, "codex")
    big = measure()
    print(f"\nFR-D2 F5 (VM steps, result): small={small} big={big}")
    assert small["window"][1] == 4 and small["crossing"][1] == 400, small
    assert {k: v[1] for k, v in big.items()} == {
        k: v[1] for k, v in small.items()}
    assert {k: v[0] for k, v in big.items()} == {
        k: v[0] for k, v in small.items()}, (
        "merged Codex reads grew with accounts absent from the window",
        small, big)


#: #862 FR-D2 F3: the Codex mutations whose source work the account-day
#: membership joins (an insert, the delete of a group's first witness, and
#: an account change, which moves the entry between two account days).
_CODEX_SOURCE_MUTATIONS = ("insert", "delete_first", "account_move")


def _codex_source_target(w, dense):
    """The target rollout: account ``acct-t``, two entries in slot
    00:15-00:30 (tiny) or forty (dense), plus one at 00:50."""
    codex_thread(w, "R1", "c-t", "n-t", "/r/target.jsonl", cwd="/w")
    codex_file(w, "R1", "/r/target.jsonl", "n-t")
    for i in range(40 if dense else 2):
        codex_entry(w, "R1", "/r/target.jsonl", "c-t", 0, 100 + i,
                    account="acct-t",
                    ts=f"2026-03-01T00:{20 + i // 10:02d}:{i % 10:02d}.000Z")
    codex_entry(w, "R1", "/r/target.jsonl", "c-t", 50, 7, account="acct-t")


def _codex_source_density(w, start, stop):
    """Unrelated estate units ``start..stop``: per unit, an account with
    entries only on another day, an account on the target's day in the
    target slot, and a rollout of the target's account in the target slot
    (another conversation): #786's shape, more sessions, files and accounts
    inside occupied slots over the same span."""
    for i in range(start, stop):
        codex_entry(w, "R1", f"/r/hist-{i}.jsonl", f"c-h{i}", 0, 10,
                    account=f"acct-hist-{i:03d}",
                    ts=f"2026-02-{1 + i % 27:02d}T03:10:00.000Z")
        codex_entry(w, "R1", f"/r/day-{i}.jsonl", f"c-d{i}", 0, 11,
                    account=f"acct-day-{i:03d}",
                    ts="2026-03-01T00:21:30.000Z")
        codex_entry(w, "R1", f"/r/same-{i}.jsonl", f"c-s{i}", 0, 12,
                    account="acct-t", ts="2026-03-01T00:22:30.000Z")


@pytest.mark.parametrize("mutation", _CODEX_SOURCE_MUTATIONS)
@pytest.mark.parametrize("target", ("tiny", "dense"))
def test_codex_mutation_source_work_is_identical_across_estates(
        world, target, mutation):
    """#862 FR-D2 F3 (Amendment R5a source work): the same Codex mutation,
    committed through a second writer connection and applied by the
    projector, costs the same VM steps on the writer (the statement and the
    054 feed triggers it fires: the hook's own write path) and on the
    projector (the applier with the kernel-8 account-day membership) in
    the small, current and double-current estates, on the tiny and the
    dense target. The account-day row of the mutated entry follows it.
    Detects: an account-day maintenance (or any projector step) that seeks
    by enumerating the day's accounts, the generation's accounts or the
    slot's rollouts, so a mutation's cost grows with unrelated density."""
    import _lib_read_models as rm
    _codex_source_target(world, target == "dense")
    _codex_source_density(world, 0, 3)
    arm_and_bootstrap(world)
    conn = world["conn"]
    writer = sqlite3.connect(world["path"], isolation_level=None, timeout=10)
    day = rm.day_scope(rm.parse_ts_us(_ts(0)) // 86_400_000_000)

    def present(account):
        row = conn.execute(
            "SELECT n FROM accounting_membership WHERE kind = ?"
            " AND scope_key = ? AND member_key = ? AND v_to IS NULL",
            (rm.CODEX_ACCOUNT_DAY_KIND, day, account)).fetchone()
        return 0 if row is None else int(row[0])

    def first_id():
        return conn.execute(
            "SELECT id FROM codex_session_entries WHERE source_path = ?"
            " ORDER BY timestamp_utc, id LIMIT 1",
            ("/r/target.jsonl",)).fetchone()[0]

    def run(sql, params):
        steps, _ = _steps(writer, lambda: writer.execute(sql, params))
        projector, _ = _steps(conn, lambda: drive(world, "codex"))
        return steps, projector

    def measure():
        before = present("acct-t")
        if mutation == "insert":
            cost = run(
                "INSERT INTO codex_session_entries (source_root_key,"
                " source_path, line_offset, conversation_key, session_id,"
                " account_key, timestamp_utc, model, input_tokens,"
                " cached_input_tokens, output_tokens,"
                " reasoning_output_tokens, total_tokens) VALUES ('R1',"
                " '/r/target.jsonl', 990001, 'c-t', 's-c-t', 'acct-t',"
                " '2026-03-01T00:25:30.000Z', 'gpt-5', 5, 0, 1, 0, 6)", ())
            assert present("acct-t") == before + 1
            writer.execute("DELETE FROM codex_session_entries"
                           " WHERE line_offset = 990001")
        else:
            entry = first_id()
            image = writer.execute(
                "SELECT * FROM codex_session_entries WHERE id = ?",
                (entry,)).fetchone()
            if mutation == "delete_first":
                cost = run("DELETE FROM codex_session_entries WHERE id = ?",
                           (entry,))
                assert present("acct-t") == before - 1
                marks = ", ".join("?" for _ in image)
                writer.execute(
                    f"INSERT INTO codex_session_entries VALUES ({marks})",
                    image)
            else:
                cost = run("UPDATE codex_session_entries"
                           " SET account_key = 'acct-moved' WHERE id = ?",
                           (entry,))
                assert present("acct-t") == before - 1
                assert present("acct-moved") == 1
                writer.execute("UPDATE codex_session_entries"
                               " SET account_key = 'acct-t' WHERE id = ?",
                               (entry,))
        drive(world, "codex")
        assert present("acct-t") == before
        return cost

    try:
        # A first mutation warms both connections (the writer's first
        # statements read the schema, the projector's first run after the
        # bootstrap renews its state); every measured one is matched.
        measure()
        found = {"small": measure()}
        _codex_source_density(world, 3, 6)
        drive(world, "codex")
        found["current"] = measure()
        _codex_source_density(world, 6, 12)
        drive(world, "codex")
        found["double"] = measure()
    finally:
        writer.close()
    print(f"\nFR-D2 F3 {target}/{mutation} (writer, projector): {found}")
    assert found["small"][0] > 0 and found["small"][1] > 0, found
    assert found["current"] == found["small"] == found["double"], (
        "(writer, projector) VM steps of one Codex mutation moved with "
        f"unrelated density: {found}")
    assert_oracle(world, "codex")


# ── #862 T14: the closed-window memo (§5.4 *Closed-window memo*, §5.11) ─────

_UTC = dt.timezone.utc
_CW_NOW = dt.datetime(2026, 3, 5, 15, 0, tzinfo=_UTC)
_CW_DAY_US = 86_400 * 1_000_000


def _closed_world(world):
    """Entries on 2026-03-01..05 (two paths, two accounts, edge spellings);
    the memo's "today" is 2026-03-05, so the first four days are closed."""
    q = _query()
    q.reset_closed_windows()
    claude_file(world, "/p/a.jsonl", "s1", "/proj")
    claude_file(world, "/p/b.jsonl", "s2", "/proj")
    ids = {}
    for day in range(1, 6):
        for k, stamp in enumerate((f"2026-03-0{day}T00:07:30Z",
                                   f"2026-03-0{day}T12:00:00+00:00",
                                   f"2026-03-0{day}T23:59:59.5Z")):
            ids[(day, k)] = claude_entry(
                world, ("/p/b.jsonl", "/p/a.jsonl")[k % 2], 0,
                100 + 10 * day + k, ts=stamp,
                account=("acct-a", None, "acct-b")[k],
                raw=0.002 * day if k == 1 else None)
    arm_and_bootstrap(world)
    today = q.to_us(dt.datetime(2026, 3, 5, tzinfo=_UTC)) // _CW_DAY_US
    world["mp"].setattr(q, "_closed_before_day", lambda: today)
    return q, ids


def _cw_pieces(q, *, open_end=True):
    """A closed piece, a piece straddling 'today', and (closed only) a piece
    ending before it with the cold reader's text predicate."""
    a = dt.datetime(2026, 3, 1, tzinfo=_UTC)
    b = dt.datetime(2026, 3, 3, tzinfo=_UTC)
    c = dt.datetime(2026, 3, 3, 6, 0, tzinfo=_UTC)
    end = _CW_NOW if open_end else dt.datetime(2026, 3, 4, 23, 59, 59,
                                               tzinfo=_UTC)
    return [q.Interval("A", q.to_us(a), q.to_us(b), True, False, None),
            q.Interval("B", q.to_us(c), q.to_us(end), True, True,
                       (c.isoformat(), end.isoformat()))]


def _cw_read(q, world, reader, *, open_end=True, cold=False):
    """``reader`` over the fixture's pieces at the current cut; ``cold``
    with nothing closed (the unmemoized reader)."""
    cut = q.capture_cut(world["conn"], ("claude",))
    if cold:
        world["mp"].setattr(q, "_closed_before_day", lambda: 0)
    try:
        if reader == "intervals":
            got = q.claude_intervals(cut, _cw_pieces(q, open_end=open_end),
                                     conn=world["conn"])
            return {k: (v.totals, v.models) for k, v in sorted(got.items())}
        pieces = _cw_pieces(q, open_end=open_end)
        window = q.Window(pieces[0].start_us, pieces[1].end_us, True, True)
        got = q.claude_window(cut, window, by_model=True, conn=world["conn"])
        return (got.totals, got.models)
    finally:
        if cold:
            today = q.to_us(dt.datetime(2026, 3, 5, tzinfo=_UTC)) // _CW_DAY_US
            world["mp"].setattr(q, "_closed_before_day", lambda: today)


def _cw_statements(world, fn):
    seen = []
    world["conn"].set_trace_callback(seen.append)
    try:
        out = fn()
    finally:
        world["conn"].set_trace_callback(None)
    reads = [s for s in seen if "accounting_rollup" in s
             or "accounting_contrib" in s
             or "FROM session_entries" in s or "accounting_membership" in s]
    return out, reads


@pytest.mark.parametrize("reader", ["intervals", "window"])
def test_a_closed_window_is_read_once_and_equals_the_cold_read(world, reader):
    """A closed piece is read from the projections once; a later read at
    an unchanged certifying state reads no rollup, membership or base row,
    and every read equals the unmemoized reader byte for byte. Appending to
    the open day keeps the closed pieces served from the memo. Detects: a
    closed-window memo that recomputes when nothing changed (the full-size
    activity tick re-read every closed month), or a memoized value that
    differs from one pass over the same rows."""
    q, _ids = _closed_world(world)
    cold = _cw_read(q, world, reader, open_end=False, cold=True)
    first, reads = _cw_statements(
        world, lambda: _cw_read(q, world, reader, open_end=False))
    assert reads, "non-vacuity: the first read reads the projections"
    assert first == cold
    again, reads = _cw_statements(
        world, lambda: _cw_read(q, world, reader, open_end=False))
    assert reads == [], "a closed window was recomputed at an unchanged cut"
    assert again == cold
    claude_entry(world, "/p/a.jsonl", 0, 999,
                 ts="2026-03-05T14:00:00Z", account="acct-a")
    drive(world, "claude")
    again, reads = _cw_statements(
        world, lambda: _cw_read(q, world, reader, open_end=False))
    assert reads == [], "an append to the open day invalidated closed days"
    assert again == _cw_read(q, world, reader, open_end=False, cold=True)
    # The straddling piece: its open part is read, and the whole equals cold.
    assert (_cw_read(q, world, reader)
            == _cw_read(q, world, reader, cold=True))


def test_a_moving_range_end_keeps_its_closed_pieces(world):
    """Pieces of one range carry the range's text predicate, whose upper
    bound is ``now``; it decides no row of a closed piece two days away, so
    a later ``now`` serves every closed piece from the memo, equal to the
    unmemoized read. Detects: a closed-window key holding the raw range
    text, which made every closed month, day and week of a panel a new key
    on every tick at full size."""
    q, _ids = _closed_world(world)
    a = dt.datetime(2026, 3, 1, tzinfo=_UTC)
    b = dt.datetime(2026, 3, 3, tzinfo=_UTC)

    def read(now, cold=False):
        text = (a.isoformat(), now.isoformat())
        pieces = [q.Interval("A", q.to_us(a), q.to_us(b), True, False, text),
                  q.Interval("B", q.to_us(b), q.to_us(now), True, True, text)]
        cut = q.capture_cut(world["conn"], ("claude",))
        if cold:
            q.reset_closed_windows()
        got = q.claude_intervals(cut, pieces, conn=world["conn"])
        return {k: (v.totals, v.models) for k, v in sorted(got.items())}

    first = read(_CW_NOW)
    before = q.closed_window_stats()
    later = _CW_NOW + dt.timedelta(minutes=7)
    again = read(later)
    after = q.closed_window_stats()
    assert after["misses"] == before["misses"], (before, after)
    assert after["hits"] > before["hits"], "non-vacuity: closed parts exist"
    assert again == read(later, cold=True)
    assert first == read(_CW_NOW, cold=True)


def test_a_text_bound_at_a_closed_edge_stays_in_the_key(world):
    """A closed piece whose edge lies at its text bound is keyed by that
    bound's spelling: two reads differing only in the spelling of ``hi``
    (``Z`` against ``+00:00``) admit a boundary row differently, and each
    equals the unmemoized read. Detects: a key that drops a text bound an
    edge row is decided by."""
    q, _ids = _closed_world(world)
    claude_entry(world, "/p/a.jsonl", 0, 4321, ts="2026-03-02T12:00:00Z")
    drive(world, "claude")
    lo = dt.datetime(2026, 3, 2, tzinfo=_UTC)
    hi = dt.datetime(2026, 3, 2, 12, 0, tzinfo=_UTC)

    def read(hi_text, cold=False):
        piece = q.Interval("A", q.to_us(lo), q.to_us(hi), True, True,
                           (lo.isoformat(), hi_text))
        cut = q.capture_cut(world["conn"], ("claude",))
        if cold:
            q.reset_closed_windows()
        return q.claude_intervals(cut, [piece], conn=world["conn"])["A"]

    plus = read("2026-03-02T12:00:00+00:00")
    zulu = read("2026-03-02T12:00:00Z")
    assert zulu.count == plus.count + 1, "non-vacuity: the spelling decides"
    assert plus == read("2026-03-02T12:00:00+00:00", cold=True)
    assert zulu == read("2026-03-02T12:00:00Z", cold=True)


def _cw_mutations():
    def insert(w, ids):
        claude_entry(w, "/p/a.jsonl", 0, 555, ts="2026-03-02T08:00:00Z",
                     account="acct-a")

    def delete(w, ids):
        w["conn"].execute("DELETE FROM session_entries WHERE id = ?",
                          (ids[(2, 1)],))

    def delete_last_of_account(w, ids):
        # acct-b's only entry on 03-03: its rollup rows disappear, so the
        # certificate must not enumerate accounts from the rollup.
        w["conn"].execute("DELETE FROM session_entries WHERE account_key ="
                          " 'acct-b'")

    def tokens(w, ids):
        w["conn"].execute("UPDATE session_entries SET input_tokens = 7777"
                          " WHERE id = ?", (ids[(3, 1)],))

    def cost(w, ids):
        w["conn"].execute("UPDATE session_entries SET cost_usd_raw = 1.25"
                          " WHERE id = ?", (ids[(1, 1)],))

    def move(w, ids):
        w["conn"].execute("UPDATE session_entries SET timestamp_utc ="
                          " '2026-03-04T03:00:00Z' WHERE id = ?",
                          (ids[(1, 0)],))

    def new_account(w, ids):
        claude_entry(w, "/p/b.jsonl", 0, 321, ts="2026-03-03T18:00:00Z",
                     account="acct-new")

    return {"insert": insert, "delete": delete,
            "delete_last_of_account": delete_last_of_account,
            "tokens": tokens, "cost": cost, "move": move,
            "new_account": new_account}


@pytest.mark.parametrize("reader", ["intervals", "window"])
@pytest.mark.parametrize("mutation", sorted(_cw_mutations()))
def test_a_closed_window_follows_every_certifying_change(world, reader,
                                                         mutation):
    """After any projected change to a closed day (insert, delete, the
    account's last entry deleted, tokens, cost, a timestamp moved between
    closed days, a new account) the memoized read equals the unmemoized one
    and differs from the value before the change. Detects: a memoized closed
    window served across a change its certificate missed."""
    q, ids = _closed_world(world)
    before = _cw_read(q, world, reader)
    assert _cw_read(q, world, reader) == before
    _cw_mutations()[mutation](world, ids)
    drive(world, "claude")
    after = _cw_read(q, world, reader)
    assert after == _cw_read(q, world, reader, cold=True)
    assert after != before, "non-vacuity: the change moved the value"


def test_a_new_generation_never_serves_an_old_generation_memo(world):
    """A fresh generation (a reprice) reads its own projections. Detects: a
    closed window keyed without its generation or pricing digest."""
    q, _ids = _closed_world(world)
    _cw_read(q, world, "intervals", open_end=False)
    owner = world["owner"]
    real = owner.pricing_digest
    world["mp"].setattr(owner, "pricing_digest",
                        lambda p: real(p) + ("-new" if p == "claude" else ""))
    drive(world, "claude")
    cut = q.capture_cut(world["conn"], ("claude",))
    assert cut.providers[0].pricing_digest.endswith("-new"), cut
    w2, reads = _cw_statements(
        world, lambda: _cw_read(q, world, "intervals", open_end=False))
    assert reads, "the new generation was served the old memo"
    assert w2 == _cw_read(q, world, "intervals", open_end=False, cold=True)


def test_closed_window_lru_bounds_and_charging():
    """The LRU admits by charged size before insertion, never holds a result
    over its per-result bound, stays within its entry and byte bounds by
    evicting least recently used entries, and counts it all. Detects: an
    unbounded memo (the §5.11 32 MiB / 512 entries / 256 KiB budget)."""
    q = _query()
    assert (q.CLOSED_WINDOW_MAX_BYTES, q.CLOSED_WINDOW_MAX_ENTRIES,
            q.CLOSED_WINDOW_MAX_RESULT_BYTES) == (32 << 20, 512, 256 << 10)
    lru = q._ClosedWindowLRU(max_bytes=100, max_entries=3,
                             max_result_bytes=60)
    assert not lru.put("huge", "x", 61)
    assert lru.put("a", 1, 40) and lru.put("b", 2, 40)
    assert lru.get("a") == 1            # "b" is now least recently used
    assert lru.put("c", 3, 40)          # 120 > 100: evicts "b"
    assert lru.get("b") is None and lru.get("a") == 1 and lru.get("c") == 3
    assert lru.put("d", 4, 10) and lru.put("e", 5, 10)   # 3-entry bound
    stats = lru.stats()
    assert stats["entries"] <= 3 and stats["bytes"] <= 100, stats
    assert stats["rejections"] == 1 and stats["evictions"] >= 2, stats


def _sessions_world(world):
    q = _query()
    q.reset_closed_windows()
    claude_file(world, "/p/a.jsonl", "s1", "/proj")
    claude_file(world, "/p/b.jsonl", "s2", "/proj")
    claude_file(world, "/p/c.jsonl", "s1", "/proj")
    ids = {}
    for i, (path, stamp) in enumerate((
            ("/p/a.jsonl", "2026-03-01T03:00:00Z"),
            ("/p/a.jsonl", "2026-03-02T04:00:00.5Z"),
            ("/p/c.jsonl", "2026-03-03T05:00:00+00:00"),
            ("/p/b.jsonl", "2026-03-04T06:00:00Z"),
            ("/p/b.jsonl", "2026-03-04T07:00:00Z"))):
        ids[i] = claude_entry(world, path, 0, 100 + i, ts=stamp,
                              account=("acct-a", None)[i % 2],
                              raw=0.004 if i == 1 else None)
    arm_and_bootstrap(world)
    today = q.to_us(dt.datetime(2026, 3, 5, tzinfo=_UTC)) // _CW_DAY_US
    world["mp"].setattr(q, "_closed_before_day", lambda: today)
    return q, ids


def _sessions(q, world, now):
    cut = q.capture_cut(world["conn"], ("claude",))
    return q.claude_sessions(cut, now=now, conn=world["conn"])


@pytest.mark.parametrize("mutation", ["tokens", "insert", "insert_before",
                                      "delete", "delete_first", "move"])
def test_a_closed_session_path_is_read_once(world, mutation):
    """A session path whose entries all lie in the window's complete slots
    is read once and then served from its state version, at every later
    ``now``; a change to the path's entries writes a new version, so the
    next read equals one from an empty memo and differs from before.
    Detects: the sessions list re-reading every closed path's contribution
    groups on each activity tick, or a memoized path served across a change
    to its entries."""
    q, ids = _sessions_world(world)
    now = dt.datetime(2026, 3, 5, 12, 0, tzinfo=_UTC)
    first, reads = _cw_statements(world, lambda: _sessions(q, world, now))
    assert len(first) == 2 and any("accounting_contrib" in s for s in reads)
    later = now + dt.timedelta(minutes=15)
    again, reads = _cw_statements(world, lambda: _sessions(q, world, later))
    assert not [s for s in reads if "accounting_contrib" in s], (
        "a closed session path was re-read")
    assert again == first
    conn = world["conn"]
    if mutation == "tokens":
        conn.execute("UPDATE session_entries SET output_tokens = 99"
                     " WHERE id = ?", (ids[0],))
    elif mutation == "insert":
        claude_entry(world, "/p/c.jsonl", 0, 77, ts="2026-03-03T09:00:00Z")
    elif mutation == "insert_before":
        # Before the path's first day: no revision of its days moves.
        claude_entry(world, "/p/b.jsonl", 0, 55, ts="2026-03-01T01:00:00Z")
    elif mutation == "delete":
        conn.execute("DELETE FROM session_entries WHERE id = ?", (ids[3],))
    elif mutation == "delete_first":
        # The path's first day leaves its days: only its state moves.
        conn.execute("DELETE FROM session_entries WHERE id = ?", (ids[0],))
    else:
        conn.execute("UPDATE session_entries SET timestamp_utc ="
                     " '2026-03-02T22:00:00Z' WHERE id = ?", (ids[4],))
    drive(world, "claude")
    after = _sessions(q, world, later)
    q.reset_closed_windows()
    assert after == _sessions(q, world, later)
    assert after != first, "non-vacuity: the change moved the sessions"


def _project_read(q, world, cold=False):
    cut = q.capture_cut(world["conn"], ("claude",))
    if cold:
        q.reset_closed_windows()
    got = q.claude_project_intervals(cut, _cw_pieces(q), members=True,
                                     conn=world["conn"])
    return (sorted((k, sorted(v.items(), key=repr))
                   for k, v in got.totals.items()),
            sorted((k, sorted(v.items(), key=repr))
                   for k, v in got.members.items()))


@pytest.mark.parametrize("mutation", ["insert", "project", "session"])
def test_closed_project_intervals_follow_entries_and_attribution(
        world, mutation):
    """The Projects reader's closed parts are read once and served at an
    unchanged state; an entry on a closed day, a path moved to another
    project and a path moved to another session (both rewrite past slots
    without an entry change) each give the unmemoized value, which differs
    from before. Detects: the Projects panel re-reading every closed week
    per tick, or a memo served across an attribution move."""
    q, _ids = _closed_world(world)
    first, reads = _cw_statements(world, lambda: _project_read(q, world))
    assert first[0] and reads, "non-vacuity: projects were read"
    again, reads = _cw_statements(world, lambda: _project_read(q, world))
    closed_us = q.to_us(dt.datetime(2026, 3, 5, tzinfo=_UTC))
    assert again == first
    import re
    lows = [int(m.group(1)) for s in reads if "accounting_rollup" in s
            for m in [re.search(r"slot >= (\d+)", s)] if m]
    assert lows and min(lows) >= q.rm.slot_of(closed_us), (
        "a closed project part was re-read", lows)
    if mutation == "insert":
        claude_entry(world, "/p/a.jsonl", 0, 31, ts="2026-03-02T09:00:00Z")
    elif mutation == "project":
        claude_file(world, "/p/b.jsonl", "s2", "/other")
    else:
        claude_file(world, "/p/b.jsonl", "s9", "/proj")
    drive(world, "claude")
    after = _project_read(q, world)
    assert after == _project_read(q, world, cold=True)
    assert after != first, "non-vacuity: the change moved the projects"


# ── #1144 S1 F11: migration 059 admission ───────────────────────────────────

_059 = "059_antigravity_accounting"
_LEGACY_CHECK = "CHECK (provider IN ('claude', 'codex'))"
_ALL_CHECK = "CHECK (provider IN ('claude', 'codex', 'antigravity'))"


def _db():
    import _cctally_db
    return _cctally_db


def _regress_to_058(w):
    """Turn the world's fresh store into a 058-head store: no later markers,
    ``user_version`` 58, no Antigravity table, legacy read models and no
    recorded shape. The cache_meta keys the world wrote are kept."""
    db, conn = _db(), w["conn"]
    conn.execute("DELETE FROM schema_migrations WHERE name >= ?", (_059,))
    for kind, name in reversed(db.ANTIGRAVITY_ACCOUNTING_OBJECTS):
        if kind == "table":
            conn.execute(f"DROP TABLE {name}")
    db._apply_accounting_read_models(
        conn, recreate=True, providers=db.ACCOUNTING_LEGACY_PROVIDERS)
    conn.execute("DELETE FROM cache_meta WHERE key = ?",
                 (db.ACCOUNTING_SHAPE_KEY,))
    conn.execute("PRAGMA user_version = 58")


def _armed_058(w):
    """An armed 058 store with serving Claude and Codex generations and
    nonzero feed positions; returns a cut captured before any upgrade and
    the served projections it covers."""
    from pathlib import Path
    from _codex_zstd_fixtures import token_records, write_rollout

    # 060 requires a complete source walk before Codex can serve again.
    # Keep an actual rollout and its cursor so the post-upgrade walk has
    # the same retained usage to verify as the pre-upgrade projection.
    home = Path(w["path"]).parent / "codex"
    w["mp"].setenv("CODEX_HOME", str(home))
    write_rollout(home / "sessions" / "rollout-a.jsonl",
                  token_records(2, session_id="conv"))
    writer = w["ns"]["open_cache_db"]()
    try:
        assert w["ns"]["sync_codex_cache"](writer, maintenance="caller").full_walk_complete
    finally:
        writer.close()
    _regress_to_058(w)
    conn = w["conn"]
    assert conn.execute("SELECT COUNT(*) FROM codex_session_entries").fetchone() == (2,)
    # Release the second entry only after arming, to exercise the feed.
    conn.execute("CREATE TEMP TABLE second_entry AS SELECT * FROM "
                 "codex_session_entries ORDER BY id DESC LIMIT 1")
    conn.execute("DELETE FROM codex_session_entries WHERE id IN (SELECT id FROM second_entry)")
    claude_file(w, "/p/a.jsonl", "s1", "/proj")
    claude_entry(w, "/p/a.jsonl", 10, 100)
    arm_and_bootstrap(w)
    claude_entry(w, "/p/a.jsonl", 20, 70)
    conn.execute("INSERT INTO codex_session_entries SELECT * FROM second_entry")
    for provider in ("claude", "codex"):
        drive(w, provider)
    heads = dict(w["conn"].execute(
        "SELECT provider, head_seq FROM accounting_feed_state"))
    assert heads["claude"] > 0 and heads["codex"] > 0
    cut = _query().capture_cut(w["conn"], ("claude", "codex"))
    assert cut is not None
    return cut, {p: served(w, p) for p in ("claude", "codex")}


def _reopen(w):
    w["ns"]["open_cache_db"]().close()


def _rm_sql(conn):
    return "".join(sql for (sql,) in conn.execute(
        "SELECT sql FROM sqlite_master WHERE name IN ({})".format(
            ",".join("?" * len(_db()._054_OBJECT_NAMES))),
        _db()._054_OBJECT_NAMES))


def _rm_triggers(conn):
    return {name for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        " AND name LIKE 'trg_rm_%'")}


def _assert_admitted(w):
    db, conn = _db(), w["conn"]
    assert conn.execute("SELECT 1 FROM schema_migrations WHERE name = ?",
                        (_059,)).fetchone() is not None
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 59
    assert db.accounting_shape(conn) == db.ACCOUNTING_ALL_PROVIDERS
    assert db.accounting_admits_antigravity(conn)
    sql = _rm_sql(conn)
    assert sql.count(_ALL_CHECK) == 6 and _LEGACY_CHECK not in sql
    assert _rm_triggers(conn) == set(db.ACCOUNTING_READ_MODEL_TRIGGERS)


def _assert_claude_codex_rearm(w, before):
    """Claude and Codex re-arm and re-bootstrap to the same projections as
    before the upgrade, and a new event of each applies (the incremental
    projection still equals a fresh one)."""
    import _cctally_cache as cache

    conn = w["conn"]
    w["owner"].arm_owner_phase(conn)
    assert _db().accounting_provider_readiness(conn, "codex")[0] == "rebuilding"
    assert w["owner"].active_generation(conn, "codex") is None
    with pytest.raises(cache.CodexHistoryUnavailable, match="historical service tiers"):
        cache._require_codex_service_tier(conn)
    writer = w["ns"]["open_cache_db"]()
    try:
        walk = cache.sync_codex_cache(writer, maintenance="caller")
        assert walk.full_walk_complete, walk
    finally:
        writer.close()
    cache._require_codex_service_tier(conn)
    assert _db().accounting_provider_readiness(conn, "codex")[0] == "ready"
    arm_and_bootstrap(w)
    for provider in ("claude", "codex"):
        assert served(w, provider) == before[provider], provider
    claude_entry(w, "/p/a.jsonl", 30, 40)
    codex_entry(w, "root", "/c/a.jsonl", "conv", 30, 20)
    for provider in ("claude", "codex"):
        assert_oracle(w, provider)


def test_armed_058_upgrade_through_production_opener(world):
    """F11: an armed 058 store opened by the current binary. Detects: a provider
    CHECK that refuses the upgrade or the first three-provider row; a read
    model left two-provider or missing the Antigravity triggers; a cut
    captured before the upgrade served after it (projections the reset no
    longer backs); and Claude or Codex failing to re-arm and re-bootstrap to
    the accounting they served before."""
    q = _query()
    cut, before = _armed_058(world)
    _reopen(world)
    _assert_admitted(world)
    assert not _db().accounting_feed_armed(world["conn"])
    with pytest.raises(q.CutMoved):
        q.verify_cut(world["conn"], cut)
    _assert_claude_codex_rearm(world, before)
    with pytest.raises(q.CutMoved):
        q.verify_cut(world["conn"], cut)
    # Antigravity arms beside them (its provider state, epoch and count
    # seed), and its drain bootstraps its first generation at its head.
    owner, conn = world["owner"], world["conn"]
    assert _db().accounting_provider_readiness(conn, "antigravity") is not None
    assert owner._feed_state(conn, "antigravity") is not None
    assert conn.execute("SELECT seeded FROM read_model_counts"
                        " WHERE count_key = 'antigravity_attempts'"
                        ).fetchone() == (1,)
    assert owner.active_generation(conn, "antigravity") is None
    _result, selection = _ag_sync(world)
    assert owner.feed_head(conn, "antigravity") == 0
    assert _step(world, selection).label == "empty"
    active = owner.active_generation(conn, "antigravity")
    assert active is not None and active.applied_seq == 0


@pytest.mark.parametrize("case", ["fresh", "skipped", "interrupted"])
def test_fresh_skipped_and_interrupted_059_admission(world, case):
    """F11: the three non-upgrade shapes. Detects: a fresh install left
    two-provider (or unadmitted) after its post-dispatch delivery; a store
    with 059 skipped that gains three-provider CHECKs, Antigravity triggers,
    arming rows or counts; and a delivery interrupted inside its savepoint
    that leaves a half-recreated read model or a shape key that does not
    describe the objects."""
    db, conn = _db(), world["conn"]
    if case == "fresh":
        _assert_admitted(world)
        arm_and_bootstrap(world)
    elif case == "skipped":
        _regress_to_058(world)
        conn.execute(
            "INSERT INTO schema_migrations_skipped (name, skipped_at_utc,"
            " reason) VALUES (?, '2026-12-07T00:00:00Z', 'test')", (_059,))
        _reopen(world)
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 59
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE name = ?",
                            (_059,)).fetchone() is None
        assert db.accounting_shape(conn) == db.ACCOUNTING_LEGACY_PROVIDERS
        assert not db.accounting_admits_antigravity(conn)
        assert _LEGACY_CHECK in _rm_sql(conn)
        assert "antigravity" not in _rm_sql(conn)
        assert _rm_triggers(conn) == set(
            db.accounting_read_model_object_names(
                db.ACCOUNTING_LEGACY_PROVIDERS)) & set(
            db.ACCOUNTING_READ_MODEL_TRIGGERS)
        arm_and_bootstrap(world)
        assert {p for (p,) in conn.execute(
            "SELECT provider FROM accounting_provider_state")} == {
            "claude", "codex"}
        assert conn.execute(
            "SELECT COUNT(*) FROM read_model_counts WHERE count_key = ?",
            ("antigravity_attempts",)).fetchone()[0] == 0
        # Arm-time redelivery keeps the legacy shape (no widening).
        conn.execute("DROP TRIGGER trg_rm_claude_entries_ai")
        world["owner"].arm_owner_phase(conn)
        assert db.accounting_shape(conn) == db.ACCOUNTING_LEGACY_PROVIDERS
        assert "trg_rm_claude_entries_ai" in _rm_triggers(conn)
    else:
        _regress_to_058(world)
        conn.execute("INSERT INTO cache_meta (key, value) VALUES"
                     " ('accounting_feed_armed', '1')")
        conn.execute("INSERT INTO schema_migrations (name, applied_at_utc)"
                     " VALUES (?, '2026-12-07T00:00:00Z')", (_059,))
        conn.execute("PRAGMA user_version = 59")
        legacy = _rm_sql(conn), _rm_triggers(conn)

        def stop(*_a, **_k):
            raise RuntimeError("interrupted inside the delivery")

        real = db._write_accounting_shape
        db._write_accounting_shape = stop
        try:
            with pytest.raises(RuntimeError, match="interrupted"):
                db.deliver_accounting_shape(conn)
        finally:
            db._write_accounting_shape = real
        assert not conn.in_transaction
        assert (_rm_sql(conn), _rm_triggers(conn)) == legacy
        assert db.ACCOUNTING_SHAPE_KEY not in dict(conn.execute(
            "SELECT key, value FROM cache_meta"))
        assert db.accounting_feed_armed(conn)
        assert not db.accounting_admits_antigravity(conn)
        db.deliver_accounting_shape(conn)
        _assert_admitted(world)


@pytest.mark.parametrize("stop", ["handler_commit", "stamp", "delivery"])
def test_059_injected_stops_reopen_admitted(world, stop):
    """F11: a 059 upgrade stopped after the handler commit, after the marker
    stamp, or before the post-dispatch delivery. Detects: a stop that leaves
    the store unadmitted after the next production open, two-provider, or
    serving a cut captured before the upgrade."""
    q = _query()
    db, conn = _db(), world["conn"]
    cut, before = _armed_058(world)
    handler = next(m.handler for m in db._CACHE_MIGRATIONS if m.name == _059)
    handler(conn)
    assert not db.accounting_admits_antigravity(conn), "marker absent"
    if stop in ("stamp", "delivery"):
        conn.execute("INSERT INTO schema_migrations (name, applied_at_utc)"
                     " VALUES (?, '2026-12-07T00:00:00Z')", (_059,))
        assert not db.accounting_admits_antigravity(conn), "version behind"
    if stop == "delivery":
        conn.execute("PRAGMA user_version = 59")
    _reopen(world)
    _assert_admitted(world)
    with pytest.raises(q.CutMoved):
        q.verify_cut(conn, cut)
    _assert_claude_codex_rearm(world, before)
    with pytest.raises(q.CutMoved):
        q.verify_cut(conn, cut)


# ── Antigravity projection, drain and owner work sets (#1144 S1 §6.12) ─────

_AG_MODEL = "gemini-4-hydrogen"
_AG_COLUMNS = ("id", "lineage_root_key", "native_conversation_id",
               "response_id", "conversation_key", "timestamp_utc",
               "time_state", "model", "vector_state", "conflict",
               "input_tokens", "output_tokens", "cache_write_tokens",
               "cache_read_tokens", "thinking_tokens",
               "visible_output_tokens", "lane_presence", "lane_conflict",
               "account_key")


def _ag_ts(minute: int) -> str:
    return f"2026-11-20T{minute // 60:02d}:{minute % 60:02d}:00.000000Z"


def ag_attempt(w, root, conversation, minute, *, response=None,
               model=_AG_MODEL, tokens=(120, 30, 0, 40, 8, 22),
               presence=0b111111, lane_conflict=0, vector="supported",
               conflict=0, missing_time=False):
    line = next(_LINES)
    return w["conn"].execute(
        "INSERT INTO antigravity_attempts (lineage_root_key,"
        " native_conversation_id, response_id, conversation_key,"
        " timestamp_utc, time_state, model, input_tokens, output_tokens,"
        " cache_write_tokens, cache_read_tokens, thinking_tokens,"
        " visible_output_tokens, lane_presence, lane_conflict, vector_state,"
        " origin, conflict)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
        " 'generation', ?)",
        (root, f"n-{conversation}", response or f"resp-{line}",
         f"k-{conversation}", None if missing_time else _ag_ts(minute),
         "missing" if missing_time else "resolved", model, *tokens,
         presence, lane_conflict, vector, conflict)).lastrowid


def _ag_complete_walk(w, incarnation=None):
    """A complete Antigravity walk under the live incarnation (or
    ``incarnation``): the provider's completion evidence."""
    db, conn = _db(), w["conn"]
    db._ensure_store_incarnation_id(conn, "cache.db")
    live = conn.execute("SELECT value FROM cache_meta"
                        " WHERE key = 'cache_incarnation_id'").fetchone()[0]
    conn.execute(
        "INSERT INTO antigravity_walks (selection_digest, cache_incarnation,"
        " state, population_seq_at_finish, feed_head_at_finish)"
        " VALUES ('oracle', ?, 'complete', 0, 0)",
        (live if incarnation is None else incarnation,))


def ag_arm(w):
    """Arm a store whose Antigravity is ready and bootstrap all three
    providers (Antigravity through its own projector)."""
    _ag_complete_walk(w)
    arm_and_bootstrap(w)
    drive(w, "antigravity")
    assert w["owner"].active_generation(w["conn"], "antigravity") is not None


def _ag_rows(w, roots=None):
    rows = [dict(zip(_AG_COLUMNS, r)) for r in w["conn"].execute(
        f"SELECT {', '.join(_AG_COLUMNS)} FROM antigravity_attempts"
        " WHERE timestamp_utc IS NOT NULL ORDER BY id")]
    return [r for r in rows if roots is None or r["lineage_root_key"] in roots]


def _ag_direct(w, roots, start_us, end_us):
    """The direct accounting of the report kernel over the base rows whose
    instant lies in ``[start_us, end_us)``."""
    import _lib_antigravity_report as report
    import _lib_read_models as rm
    rows = [r for r in _ag_rows(w, roots)
            if start_us <= rm.parse_ts_us(r["timestamp_utc"]) < end_us]
    agg = report.Aggregate(key="Total")
    for row, measured, price in report.measure_attempts(rows):
        agg.add(row, measured, price)
    return agg


def _ag_projected(w, roots, start_us, end_us):
    q = _query()
    conn = w["conn"]
    conn.execute("BEGIN")
    try:
        cut = q.capture_cut(conn, ("antigravity",))
        assert cut is not None
        return q.antigravity_window_totals(conn, cut, roots, start_us, end_us)
    finally:
        conn.execute("ROLLBACK")


def _ag_equal(w, roots, start_us, end_us):
    import _lib_read_models as rm
    projected = _ag_projected(w, roots, start_us, end_us)
    direct = _ag_direct(w, roots, start_us, end_us)
    lanes = ("input", "output", "cache_create", "cache_read", "thinking")
    assert projected.count == direct.calls
    for index, lane in enumerate(lanes):
        assert projected.tokens.get(lane, 0) == direct.lane_sums[index], lane
    money = projected.money
    value = lambda lane: rm.exact_int_value(money[lane]) if lane in money else 0  # noqa: E731
    assert value("visible_output") == direct.lane_sums[5]
    for index, lane in enumerate(rm.ANTIGRAVITY_PRESENCE_LANES):
        assert value(lane) == direct.lane_counts[index], lane
    assert value("verified_attempts") == direct.verified_calls
    assert value("verified_total_tokens") == direct.total_tokens
    assert value("unpriced_attempts") == direct.unpriced_calls
    assert value("priced_nano") == direct.cost_nano
    return projected


_AG_FRESH = itertools.count(1)


def ag_oracle(w):
    """The incremental Antigravity projection equals a fresh one: a new
    generation under a digest no earlier call used, so each comparison is
    against a full bootstrap of the current base rows (never a generation
    an earlier call bootstrapped and this one only caught up)."""
    owner = w["owner"]
    drive(w, "antigravity")
    incremental = served(w, "antigravity")
    real = owner.pricing_digest
    digest = f"{real('antigravity')}-fresh-{next(_AG_FRESH)}"
    w["mp"].setattr(owner, "pricing_digest",
                    lambda p: digest if p == "antigravity" else real(p))
    try:
        drive(w, "antigravity")
        generation = owner.active_generation(w["conn"], "antigravity", digest)
        assert generation is not None
        again = snapshot(w["conn"], generation.generation,
                         generation.applied_seq)
    finally:
        w["mp"].setattr(owner, "pricing_digest", real)
    assert incremental == again, _diff(incremental, again)
    return incremental


def _ag_window():
    import _lib_read_models as rm
    return (rm.parse_ts_us("2026-11-19T00:00:00Z"),
            rm.parse_ts_us("2026-11-22T00:00:00Z"))


def test_antigravity_projection_matches_direct_accounting(world):
    """F11: Antigravity attempts projected incrementally (inserts, a token
    correction, a key-moving model change, a delete, an unpriced cache-write
    call, an unverified third-party call, a conflicting lane and a call with
    no time) equal a fresh projection and the report's direct accounting
    over a window with complete slots and partial edges. Detects: a raw lane
    summed for an attempt that does not report it, thinking added to Total
    Tokens, an unverified attempt counted in Total Tokens, cost drifting
    from the dated pricer, a witness not re-sought after a delete, a
    no-time attempt counted in a time window, and a selection leaking
    another lineage's attempts."""
    ag_arm(world)
    ids = [ag_attempt(world, "root-a", "c1", 10 + i) for i in range(4)]
    ag_attempt(world, "root-a", "c2", 95, tokens=(50, 20, 9, 0, 5, 15))
    ag_attempt(world, "root-a", "c2", 130, model="claude-sonnet-4-6")
    ag_attempt(world, "root-a", "c3", 200, lane_conflict=0b1)
    ag_attempt(world, "root-a", "c3", 210, tokens=(70, None, 0, 10, None, 9),
               presence=0b101101)
    ag_attempt(world, "root-a", "c3", 0, missing_time=True)
    ag_attempt(world, "root-b", "c9", 40, tokens=(999, 1, 0, 0, 0, 1))
    ag_oracle(world)
    world["conn"].execute("UPDATE antigravity_attempts SET input_tokens = 500"
                          " WHERE id = ?", (ids[1],))
    world["conn"].execute("UPDATE antigravity_attempts SET model = ?"
                          " WHERE id = ?", ("gemini-4-neon", ids[2]))
    ag_oracle(world)
    # Each slot witness leaves alone, so it is re-sought, not re-added.
    for gone in (ids[0], ids[3]):
        world["conn"].execute("DELETE FROM antigravity_attempts WHERE id = ?",
                              (gone,))
        ag_oracle(world)
    start, end = _ag_window()
    import _lib_read_models as rm
    _ag_equal(world, ["root-a"], start, end)
    _ag_equal(world, ["root-b"], start, end)
    _ag_equal(world, ["root-a", "root-b"],
              rm.parse_ts_us(_ag_ts(11)) + 1, rm.parse_ts_us(_ag_ts(205)))


def _feed_rows(w, provider):
    return w["conn"].execute(
        "SELECT seq, op, o1, n1 FROM accounting_change_feed WHERE provider = ?"
        " ORDER BY seq", (provider,)).fetchall()


def test_reconciliation_update_emits_one_event_with_both_images(world):
    """F11: a reconciliation that rewrites one attempt in place feeds one
    ``update`` event carrying the old and the new image, and the applier
    retracts the old side and adds the new one in one batch. Detects: an
    update fed as a delete and an insert (a reader at the intermediate
    sequence sees the attempt missing), an image dropped from the event, or
    the old contribution left counted beside the new one."""
    ag_arm(world)
    attempt = ag_attempt(world, "root-a", "c1", 30)
    drive(world, "antigravity")
    before = _feed_rows(world, "antigravity")
    world["conn"].execute(
        "UPDATE antigravity_attempts SET output_tokens = 44,"
        " thinking_tokens = 20, visible_output_tokens = 24 WHERE id = ?",
        (attempt,))
    after = _feed_rows(world, "antigravity")
    new = after[len(before):]
    assert len(new) == 1 and new[0][1] == "update", new
    owner = world["owner"]
    row = world["conn"].execute(
        f"SELECT {owner._FEED_COLUMNS} FROM accounting_change_feed"
        " WHERE seq = ?", (new[0][0],)).fetchone()
    event = owner.decode_event(row)
    assert event.old["output_tokens"] == 30 and event.new["output_tokens"] == 44
    assert event.old["timestamp_utc"] == event.new["timestamp_utc"]
    batches = []
    apply = world["apply"]
    real = apply._apply_sides

    def spy(ctx, sides):
        batches.append(sorted(side.sign for side in sides))
        return real(ctx, sides)
    world["mp"].setattr(apply, "_apply_sides", spy)
    drive(world, "antigravity")
    world["mp"].setattr(apply, "_apply_sides", real)
    assert batches == [[-1, 1]], batches
    ag_oracle(world)
    start, end = _ag_window()
    assert _ag_equal(world, ["root-a"], start, end).tokens["output"] == 44


def test_antigravity_evidence_and_digest_are_its_own(world):
    """F11: Antigravity readiness comes only from a complete walk under the
    live incarnation, and its generation is keyed by its own accounting
    identity. Detects: Antigravity armed ready on Claude or Codex evidence
    (or a walk from a lost incarnation), triggers feeding Antigravity while
    it rebuilds, a pricing digest borrowed from another provider, and an
    Antigravity pricing change that reprices Claude or Codex (or leaves the
    old Antigravity generation served)."""
    owner, conn = world["owner"], world["conn"]
    _ag_complete_walk(world, incarnation="lost-incarnation")
    arm_and_bootstrap(world)
    assert _db().accounting_provider_readiness(conn, "antigravity")[0] \
        == "rebuilding"
    ag_attempt(world, "root-a", "c1", 10)
    assert _feed_rows(world, "antigravity") == []
    _ag_complete_walk(world)
    assert owner._completion_evidence(conn, "antigravity")
    digests = {p: owner.pricing_digest(p)
               for p in ("claude", "codex", "antigravity")}
    assert len(set(digests.values())) == 3
    import _lib_pricing
    assert digests["antigravity"] == \
        _lib_pricing.antigravity_accounting_identity()
    db = _db()
    conn.execute("UPDATE accounting_provider_state SET state = 'ready'"
                 " WHERE provider = 'antigravity'")
    drive(world, "antigravity")
    old = owner.active_generation(conn, "antigravity")
    legacy = {p: owner.active_generation(conn, p).generation
              for p in ("claude", "codex")}
    world["mp"].setattr(_lib_pricing, "antigravity_accounting_identity",
                        lambda: "ag-repriced")
    assert owner.active_generation(conn, "antigravity") is None
    drive(world, "antigravity")
    repriced = owner.active_generation(conn, "antigravity")
    assert repriced is not None and repriced.generation != old.generation
    assert repriced.pricing_digest == "ag-repriced"
    assert {p: owner.active_generation(conn, p).generation
            for p in ("claude", "codex")} == legacy
    assert db.accounting_provider_readiness(conn, "claude")[0] == "ready"


def _ag_sync(w):
    """A real Antigravity sync of the redirected (empty) home."""
    import _cctally_antigravity_ingest as ingest
    import test_antigravity_accounting as agt
    w["mp"].setattr(ingest, "_CHILD_ARGV_OVERRIDE", agt.TEST_CHILD_ARGV)
    conn = w["ns"]["open_cache_db"]()
    try:
        discovery = ingest.default_discovery()
        result = ingest.sync_antigravity_cache(conn, discovery=discovery)
        return result, ingest.resolve_selection(conn, discovery)
    finally:
        conn.close()


def _drain(w, selection, *, seconds=30.0):
    owner = w["owner"]
    return owner.drain_antigravity(
        w["conn"], deadline=time.monotonic() + seconds, selection=selection)


def _step(w, selection, *, seconds=30.0):
    owner = w["owner"]
    return owner.antigravity_owner_step(
        w["conn"], deadline=time.monotonic() + seconds, selection=selection)


def test_antigravity_drain_states(world):
    """F11 (§6.12 step 6): every drain state. Detects: a disarmed store that
    is projected or reported drained; a fresh armed store at feed head 0 that
    never bootstraps its generation; a drain that reports drained while its
    lock set or the consumer lease is another holder's; a drain past its
    deadline that keeps stepping or reports drained, and one that does not
    resume next time; a cut certified although a newer walk changed the
    selection's population; and a selection without attempts beside a
    populated lineage reported drained instead of empty."""
    import fcntl
    owner, conn = world["owner"], world["conn"]
    _result, selection = _ag_sync(world)
    assert _step(world, selection).label == "incomplete:disarmed"
    assert owner.active_generation(conn, "antigravity") is None
    arm_and_bootstrap(world)
    _result, selection = _ag_sync(world)
    assert _db().accounting_provider_readiness(conn, "antigravity")[0] \
        == "ready"
    assert owner.feed_head(conn, "antigravity") == 0
    assert _step(world, selection).label == "empty"
    active = owner.active_generation(conn, "antigravity")
    assert active is not None and active.applied_seq == 0
    # Attempts in another lineage only: this selection is still empty.
    ag_attempt(world, "root-elsewhere", "c1", 10)
    _result, selection = _ag_sync(world)
    assert _drain(world, selection).label == "empty"
    assert owner.active_generation(conn, "antigravity").applied_seq \
        == owner.feed_head(conn, "antigravity") > 0
    # Contended: another open file description holds cache.db.lock.
    ag_attempt(world, "root-elsewhere", "c1", 11)
    import _cctally_core
    import _cctally_antigravity_ingest as ingest
    world["mp"].setattr(ingest, "LOCK_TIMEOUT_S", 0.2)
    holder = open(_cctally_core.CACHE_LOCK_PATH, "a+")
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert _drain(world, selection).label == "incomplete:contended"
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    # Leased: a fresh process finds the consumer leased to a live other
    # holder.
    owner._FENCES.clear()
    conn.execute("UPDATE accounting_feed_consumers SET lease_owner = 'other:1',"
                 " lease_until = '2999-01-01T00:00:00Z'"
                 " WHERE provider = 'antigravity'")
    world["mp"].setattr(owner, "holder_alive", lambda _holder: True)
    assert _drain(world, selection).label == "incomplete:leased"
    conn.execute("UPDATE accounting_feed_consumers SET lease_owner = NULL,"
                 " lease_until = NULL WHERE provider = 'antigravity'")
    # Deadline: no step starts past it; the next drain resumes.
    assert owner.drain_antigravity(
        conn, deadline=time.monotonic() - 1,
        selection=selection).label == "incomplete:deadline"
    _result, selection = _ag_sync(world)
    assert _drain(world, selection).label == "empty"
    # A newer walk changed the selection's population after the receipt.
    conn.execute("UPDATE antigravity_walks SET population_seq_at_finish = -1"
                 " WHERE walk_seq = (SELECT MAX(walk_seq)"
                 " FROM antigravity_walks WHERE state = 'complete')")
    assert _drain(world, selection).label == "incomplete:stale"
    # Disarmed after arming: no projector work.
    conn.execute("DELETE FROM schema_migrations WHERE name = ?",
                 (_db().ACCOUNTING_READ_MODELS_MIGRATION,))
    assert _drain(world, selection).label == "incomplete:disarmed"


def test_dashboard_owner_never_services_antigravity(world):
    """F11 / §6.12: the dashboard and TUI owner paths (owner phase,
    projector rotation, prunes, leases, collection) never bootstrap, project
    or collect Antigravity, while still arming and counting it. Detects: a
    legacy path whose provider set grew with the admitted set, so a running
    dashboard takes Antigravity's projection work or retires its
    generations."""
    owner, conn = world["owner"], world["conn"]
    _ag_complete_walk(world)
    report = owner.arm_owner_phase(conn)
    assert "antigravity" in report.readiness
    assert conn.execute(
        "SELECT COUNT(*) FROM read_model_generations"
        " WHERE provider = 'antigravity'").fetchone()[0] == 0
    seeded = {k for (k,) in conn.execute(
        "SELECT count_key FROM read_model_counts")}
    assert "antigravity_attempts" in seeded
    drive(world, "antigravity")
    ag_attempt(world, "root-a", "c1", 10)
    generation = owner.active_generation(conn, "antigravity")
    head = owner.feed_head(conn, "antigravity")
    assert generation.applied_seq < head
    # A superseded Antigravity generation the legacy collector must leave.
    conn.execute(
        "UPDATE read_model_generations SET state = 'superseded'"
        " WHERE provider = 'antigravity' AND generation != ?",
        (generation.generation,))
    stale = owner._insert_generation(conn, "antigravity", "old-digest",
                                     state="superseded")
    owner.owner_tick()
    owner.maintain_generation_leases(conn)
    owner.collect_step(conn, deadline=time.monotonic() + 5)
    assert owner.active_generation(conn, "antigravity").applied_seq \
        == generation.applied_seq
    assert conn.execute(
        "SELECT state FROM read_model_generations WHERE generation = ?",
        (stale,)).fetchone()[0] == "superseded"
    assert owner.TICK_PROVIDERS == ("claude", "codex")
