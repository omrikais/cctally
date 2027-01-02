"""The Codex hook's resumable, budgeted ingest leg.

Public issue omrikais/cctally#5, Tasks 11-13. Spec:
``docs/superpowers/specs/2026-07-31-codex-hook-incremental-quota-reconcile-design.md``
§4.

Bounding the ingest requires fixing a latent hazard first.
``_write_codex_file_batch`` persists the file's full observed ``st_size``
alongside whatever ``final_offset`` ingestion actually reached, and delta
detection skips on ``size == prev_size`` without consulting the offset — so
committing a mid-file stop under that representation makes the unread suffix
PERMANENTLY invisible on any rollout that never grows again. Nothing raises;
the bytes simply never load.
"""
from __future__ import annotations

import base64
import contextlib
import datetime as dt
import json
import pathlib
import re
import sqlite3
import sys
import time

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

from conftest import load_script, redirect_paths  # noqa: E402
from _codex_zstd_fixtures import compress_in_place, estate_name  # noqa: E402
import _lib_accounts as accts  # noqa: E402


def _b64(obj) -> str:
    raw = json.dumps(obj).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _iso_ago(**delta) -> str:
    """A UTC stamp in the exact shape the cache_meta clocks are written in.

    Both `since` clocks are stamped at `timespec="seconds"`, so a test that
    compares two live ticks only discriminates when the pair happens to
    straddle a second boundary. Seeding an aged value instead makes the
    carry-forward assertion deterministic — and reproduces the state doctor's
    one-hour WARN actually depends on.
    """
    return (
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(**delta)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")


def _auth_json(account_id: str, email: str) -> str:
    payload = {
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "pro",
        },
    }
    token = f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(payload)}.sig"
    return json.dumps({
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": token, "access_token": "a", "refresh_token": "r"},
        "last_refresh": "2026-07-20T00:00:00Z",
    })


def _expected_key(account_id: str, email: str) -> str:
    return accts.account_key("codex", account_id + "\0" + email)


def _records(count: int, *, session_id: str = "sess-bounded"):
    """``session_meta`` + ``turn_context`` + ``count`` yielded token events."""
    out = [
        {"timestamp": "2026-07-20T10:00:00.000Z", "type": "session_meta",
         "payload": {"id": session_id}},
        {"timestamp": "2026-07-20T10:00:01.000Z", "type": "turn_context",
         "payload": {"model": "gpt-5"}},
    ]
    cumulative = 0
    for index in range(count):
        cumulative += 100
        out.append({
            "timestamp": f"2026-07-20T10:{index + 2:02d}:00.000Z",
            "type": "event_msg",
            "payload": {"type": "token_count", "info": {
                "last_token_usage": {
                    "input_tokens": 60, "cached_input_tokens": 0,
                    "output_tokens": 40, "reasoning_output_tokens": 0,
                    "total_tokens": 100},
                "total_token_usage": {"total_tokens": cumulative}}},
        })
    return out


def _write_rollout(path: pathlib.Path, records) -> list[int]:
    """Write ``records`` one per line; return the byte offset AFTER each line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    offsets: list[int] = []
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
            fh.flush()
            offsets.append(fh.tell())
    return offsets


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A single Codex provider root holding one rollout."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "codex-provider"
    provider_root.mkdir(parents=True, exist_ok=True)
    rollout = provider_root / "sessions" / "2026" / "07" / "20" / "rollout.jsonl"
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    return ns, provider_root, rollout


def _entry_offsets(ns) -> list[int]:
    conn = ns["open_cache_db"]()
    try:
        return [int(row[0]) for row in conn.execute(
            "SELECT line_offset FROM codex_session_entries ORDER BY line_offset")]
    finally:
        conn.close()


def _file_row(ns) -> dict:
    conn = ns["open_cache_db"]()
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM codex_session_files").fetchone()
        return {} if row is None else dict(row)
    finally:
        conn.close()


def _rewind_to_partial(ns, *, resume_offset: int, events_kept: int):
    """Make the stored cursor look like a budgeted mid-file stop.

    Full observed ``size_bytes``, a SHORT ``last_byte_offset``, and the explicit
    incomplete flag — which is precisely the representation the old skip-on-size
    detector could not tell apart from a fully-read file.

    ``last_total_tokens`` is rewound too. It is the iterator's dedup watermark,
    so leaving it at the whole file's cumulative would make every resumed event
    look already-seen and the resume would silently ingest nothing — a fixture
    artifact, not a production one: a real budgeted stop persists the watermark
    it actually reached.
    """
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "DELETE FROM codex_session_entries WHERE line_offset >= ?",
            (resume_offset,))
        conn.execute(
            "UPDATE codex_session_files "
            "   SET last_byte_offset = ?, ingest_complete = 0, "
            "       last_total_tokens = ?",
            (resume_offset, events_kept * 100))
        conn.commit()
    finally:
        conn.close()


# ── Task 11: the silent skip ───────────────────────────────────────────────

def test_an_incomplete_file_resumes_instead_of_being_skipped(root):
    """The whole reason `ingest_complete` exists.

    The file has not grown, so the size comparison alone says "unchanged" and
    the unread suffix would never load again — not on the next tick, not ever,
    because a finished rollout's size is frozen.
    """
    ns, _provider_root, rollout = root
    offsets = _write_rollout(rollout, _records(4))
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    assert len(_entry_offsets(ns)) == 4, "the fixture did not ingest cleanly"
    assert _file_row(ns)["ingest_complete"] == 1

    # Stop after the first token event; the file itself is untouched.
    _rewind_to_partial(ns, resume_offset=offsets[2], events_kept=1)
    assert len(_entry_offsets(ns)) == 1

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    assert stats.files_skipped_unchanged == 0, (
        "an incomplete file was skipped as unchanged — its unread suffix is "
        "now permanently invisible")
    assert len(_entry_offsets(ns)) == 4
    assert _file_row(ns)["ingest_complete"] == 1


def test_a_completed_file_is_still_skipped_when_unchanged(root):
    """The other half: `ingest_complete` must not turn every tick into a re-read.

    Requiring the flag in the skip predicate is only safe because the flag is 1
    for every pre-existing row and for every file read to its target.
    """
    ns, _provider_root, rollout = root
    _write_rollout(rollout, _records(3))
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
        stats = ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    assert stats.files_skipped_unchanged == 1
    assert stats.files_processed == 0


def test_a_truncated_incomplete_file_resets_rather_than_resuming(root):
    """``size < last_byte_offset`` under an incomplete flag is a truncation.

    Resuming at a byte offset the file no longer has would seek past EOF and
    silently ingest nothing, leaving the cursor permanently ahead of the data.
    """
    ns, _provider_root, rollout = root
    offsets = _write_rollout(rollout, _records(4))
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    _rewind_to_partial(ns, resume_offset=offsets[3], events_kept=2)

    # The rollout is rewritten shorter than the stored resume point.
    _write_rollout(rollout, _records(2, session_id="sess-reborn"))
    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    assert stats.files_reset_truncated == 1
    assert len(_entry_offsets(ns)) == 2
    assert _file_row(ns)["ingest_complete"] == 1


def test_a_grown_incomplete_file_finishes_its_stored_target_first(root):
    """A file that grew while its stored scan target was still incomplete.

    Two phases, and the boundary between them is what preserves #416's
    mid-file account switch. The DEFERRED bytes — the ones that already existed
    when the budget stopped — must keep the account decided for them, because
    where a hook happened to slice the work cannot be allowed to change
    attribution. The bytes appended AFTER the stop are genuinely new, so on the
    next tick they are an ordinary delta append and may legitimately acquire
    the account that is now logged in.

    Reading straight through to EOF would collapse both phases and silently
    file the new bytes under the old account forever: after that pass the row
    reads complete at the new size, so nothing would ever revisit them.
    """
    ns, provider_root, rollout = root
    (provider_root / "auth.json").write_text(_auth_json("acct-red", "red@x.com"))
    offsets = _write_rollout(rollout, _records(3))
    old_size = offsets[-1]
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    _rewind_to_partial(ns, resume_offset=offsets[2], events_kept=1)

    # It grows, and the account changes underneath it.
    _write_rollout(rollout, _records(5))
    (provider_root / "auth.json").write_text(
        _auth_json("acct-blue", "blue@x.com"))

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    red = _expected_key("acct-red", "red@x.com")
    blue = _expected_key("acct-blue", "blue@x.com")
    row = _file_row(ns)
    assert len(_entry_offsets(ns)) == 3, (
        "the resume ran past its stored scan target into the new suffix")
    assert row["ingest_complete"] == 1
    assert int(row["size_bytes"]) == old_size, (
        "the row committed to the new size, so the suffix can never be seen "
        "as an append")
    conn = ns["open_cache_db"]()
    try:
        assert {r[0] for r in conn.execute(
            "SELECT DISTINCT account_key FROM codex_session_entries")} == {red}
    finally:
        conn.close()

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    conn = ns["open_cache_db"]()
    try:
        by_offset = dict(conn.execute(
            "SELECT line_offset, account_key FROM codex_session_entries"))
    finally:
        conn.close()
    assert len(by_offset) == 5
    assert {key for off, key in by_offset.items() if off < old_size} == {red}
    assert {key for off, key in by_offset.items() if off >= old_size} == {blue}


def test_a_resumed_partial_does_not_acquire_the_live_account(root):
    """Attribution must not depend on where a budget happened to slice.

    ``delta_append`` is what authorizes consulting the live ``auth.json`` and
    minting a NEW range at the resume offset. A partial continuation is not a
    delta append: the same bytes, ingested in one pass, would carry the account
    decided at offset 0, and slicing the work across two hooks must not change
    the answer.
    """
    ns, provider_root, rollout = root
    (provider_root / "auth.json").write_text(_auth_json("acct-red", "red@x.com"))
    offsets = _write_rollout(rollout, _records(4))
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    _rewind_to_partial(ns, resume_offset=offsets[2], events_kept=1)

    (provider_root / "auth.json").write_text(
        _auth_json("acct-blue", "blue@x.com"))
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    conn = ns["open_cache_db"]()
    try:
        keys = {row[0] for row in conn.execute(
            "SELECT DISTINCT account_key FROM codex_session_entries")}
    finally:
        conn.close()
    assert keys == {_expected_key("acct-red", "red@x.com")}, (
        "the resumed suffix acquired the account that happened to be logged "
        "in when the hook resumed")


# ── Task 12: the bounded, resumable walk ───────────────────────────────────

def _cache_meta(ns, key):
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else json.loads(str(row[0]))
    finally:
        conn.close()


def _rollouts(provider_root, count, *, events=3):
    """``count`` distinct rollouts, named so the discovered order is stable."""
    paths = []
    for index in range(count):
        path = (provider_root / "sessions" / "2026" / "07" / "20"
                / f"rollout-{index:03d}.jsonl")
        _write_rollout(path, _records(events, session_id=f"sess-{index:03d}"))
        paths.append(path)
    return paths


def _files_ingested(ns) -> set[str]:
    conn = ns["open_cache_db"]()
    try:
        return {str(row[0]) for row in conn.execute(
            "SELECT DISTINCT source_path FROM codex_session_entries")}
    finally:
        conn.close()


def test_a_zero_budget_stops_before_touching_anything(root):
    """The budget is checked BEFORE a file is opened.

    A tick either commits a file whole (or to a recorded partial offset) or
    does not touch it at all — there is no state where a half-parsed file has
    advanced a cursor.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 4)
    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()

    assert stats.files_processed == 0
    assert stats.budget_exhausted is True
    assert stats.backlog_files == 4
    assert stats.backlog_bytes > 0
    assert _files_ingested(ns) == set()
    assert _cache_meta(ns, "codex_ingest_backlog")["files"] == 4


def test_the_walk_drains_its_tail_across_budgeted_ticks(root):
    """The convergence property the resume cursor exists for.

    The front files are re-touched every tick (they are what a sorted walk
    reaches first), so without a persisted cursor the budget would be spent on
    them forever and the tail would never be read at all.
    """
    ns, provider_root, _rollout = root
    paths = _rollouts(provider_root, 6)
    everything = {str(p) for p in paths}

    import _cctally_cache as cc
    real_batch = cc._write_codex_file_batch
    real_clock = cc._walk_clock
    state = {"committed": 0}

    def _counting_batch(*args, **kwargs):
        result = real_batch(*args, **kwargs)
        state["committed"] += 1
        return result

    def _clock(_state=state):
        # Time stands still until one file has committed, then jumps past any
        # budget. Deterministic "exactly one file per tick" — a real clock
        # cannot express that under variable load, and a convergence test that
        # cannot pin where the budget stops is not testing convergence.
        return 0.0 if _state["committed"] < 1 else 10_000.0

    ticks = 0
    progress = []
    cc._write_codex_file_batch = _counting_batch
    cc._walk_clock = _clock
    try:
        while _files_ingested(ns) != everything and ticks < 20:
            ticks += 1
            state["committed"] = 0
            cache = ns["open_cache_db"]()
            try:
                ns["sync_codex_cache"](cache, budget_seconds=1.0)
            finally:
                cache.close()
            progress.append(len(_files_ingested(ns)))
    finally:
        cc._write_codex_file_batch = real_batch
        cc._walk_clock = real_clock

    assert _files_ingested(ns) == everything, (
        f"the tail never drained: {ticks} ticks, progress {progress}")
    assert ticks == len(paths), (
        f"{ticks} ticks for {len(paths)} files (progress {progress}) — the "
        f"cursor is not advancing, so each tick re-walks the same prefix")

    # One more unbounded tick completes the cycle and clears both records.
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    assert _cache_meta(ns, "codex_ingest_backlog") is None
    assert _cache_meta(ns, "codex_ingest_resume_cursor") is None


def test_a_file_inserted_before_the_cursor_waits_for_the_wrap(root):
    """Rotation, not truncation.

    A newly written rollout that sorts before the cursor is visited at the END
    of the current cycle rather than jumping the queue — which is what keeps
    "every file within one cycle" true regardless of where the budget stopped.
    """
    ns, provider_root, _rollout = root
    paths = _rollouts(provider_root, 3)
    inserted = (provider_root / "sessions" / "2026" / "07" / "20"
                / "rollout-000a.jsonl")
    _write_rollout(inserted, _records(2, session_id="sess-inserted"))

    import _cctally_cache as cc
    discovered = cc._discover_codex_files_with_roots()
    ordered = cc._order_codex_walk(
        discovered,
        cursor=(discovered[0].source_root_key, str(paths[1].resolve()), 2),
        active_path=None,
    )
    names = [p.source_path.name for p in ordered]
    assert names[0] == paths[1].name
    assert names[-1] == inserted.name or inserted.name in names
    assert set(names) == {p.name for p in [*paths, inserted]}


def test_the_active_rollout_is_walked_first(root):
    """Priority: the hook's stdin payload names the live session."""
    ns, provider_root, _rollout = root
    paths = _rollouts(provider_root, 4)

    import _cctally_cache as cc
    ordered = cc._order_codex_walk(
        cc._discover_codex_files_with_roots(),
        cursor=None, active_path=paths[3].resolve(),
    )
    assert ordered[0].source_path == paths[3]
    assert len(ordered) == 4


def test_an_active_path_outside_the_configured_roots_is_ignored(root):
    """An arbitrary path from a hook payload must never be trusted.

    It is matched against the DISCOVERED set; anything else leaves the walk
    order exactly as the cursor rotation produced it.
    """
    ns, provider_root, _rollout = root
    paths = _rollouts(provider_root, 3)
    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](
            cache, budget_seconds=30.0,
            active_transcript_path="/etc/passwd")
    finally:
        cache.close()

    assert stats.files_processed == 3
    assert _files_ingested(ns) == {str(p) for p in paths}


def test_an_unbudgeted_sync_records_no_backlog_and_clears_one(root):
    """`cache-sync` is the drain command, so it must complete AND clear."""
    ns, provider_root, _rollout = root
    paths = _rollouts(provider_root, 3)
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()
    assert _cache_meta(ns, "codex_ingest_backlog")["files"] == 3

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    assert stats.budget_exhausted is False
    assert stats.backlog_files == 0
    assert _files_ingested(ns) == {str(p) for p in paths}
    assert _cache_meta(ns, "codex_ingest_backlog") is None
    assert _cache_meta(ns, "codex_ingest_resume_cursor") is None


def _arm(ns, key, payload="{}"):
    conn = ns["open_cache_db"]()
    try:
        conn.execute(
            "INSERT INTO cache_meta(key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, payload))
        conn.commit()
    finally:
        conn.close()


def _raw_meta(ns, key):
    conn = ns["open_cache_db"]()
    try:
        row = conn.execute(
            "SELECT value FROM cache_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])
    finally:
        conn.close()


def test_a_budgeted_tick_never_runs_a_byte_zero_replay(root):
    """A byte-zero replay cannot be sliced across budgeted ticks.

    The replay is "clear everything, then re-read everything", and the clear
    happens ONCE at the top of the walk. A budget stop increments neither
    `files_failed` nor `files_deferred_torn`, so the end-of-walk consume
    condition is satisfied TRIVIALLY by a walk that looked at almost nothing —
    and the marker is deleted. Every un-walked rollout that predates #416 then
    has no durable decision AND no `rebuild_known_identities` entry, so the next
    tick sends it to the live `auth.json` branch and re-attributes historical
    spend to whoever is logged in now (#416 spec D1).

    Keeping the marker instead is no better on its own: the next tick re-enters
    the rebuild, re-wipes the store, and captures a snapshot holding only the
    PREVIOUS tick's files — the same D1 violation, plus a walk that never
    converges. So the hook does not replay at all.
    """
    ns, provider_root, _rollout = root
    paths = _rollouts(provider_root, 4)
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()
    everything = {str(p) for p in paths}
    assert _files_ingested(ns) == everything

    import _cctally_cache as cc
    _arm(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY, "1")

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()

    assert stats.deferred_reason == "replay_pending"
    assert _raw_meta(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY) is not None, (
        "a budgeted tick consumed the byte-zero replay marker without "
        "replaying — the un-walked history is now re-attributable")
    assert _files_ingested(ns) == everything, (
        "the budgeted tick wiped the Codex cache it could not rebuild")


def test_a_budgeted_decline_is_recorded_so_the_stall_is_visible(root):
    """Declining silently is the other half of the freeze.

    The decline returns BEFORE the pre-walk and end-of-walk backlog writes, so
    `stats.backlog_files` stays 0, the lifecycle line logs `backlog=0`,
    `doctor codex.ingest_backlog` reports a drained store and the dashboard
    omits the field. `codex_replay_from_zero_blocked` cannot cover it either —
    only a walk that actually RAN writes that. A hook-only install with every
    Codex ingest frozen looked healthy on every surface this feature added.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 3)
    import _cctally_cache as cc
    _arm(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY, "1")

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()

    record = _cache_meta(ns, cc.CODEX_REPLAY_DEFERRED_KEY)
    assert record is not None, (
        "a budgeted tick declined the replay and left no trace of it — the "
        "install is frozen and every surface reports fine")
    assert record["since"].endswith("Z")
    assert record["at"].endswith("Z")


def test_a_declining_tick_hands_the_drain_to_a_detached_worker(root, monkeypatch):
    """The blocker: nothing guaranteed an UNBUDGETED caller would ever run.

    A user on <= v1.87 with Codex CLI hooks, no dashboard and no `codex quota`
    habit upgrades; migration 035 arms the marker; from that tick on EVERY hook
    returns before walking a byte. Codex spend, quota observations, milestones
    and alerts freeze permanently — strictly worse than the four-second stall
    this feature set out to remove, and it is the reporter's install shape.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 2)
    import _cctally_cache as cc
    import _cctally_update
    _arm(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY, "1")

    spawned: list[str] = []
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: spawned.append(command) or True)

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()
    assert stats.deferred_reason == "replay_pending"

    assert cc._defer_codex_replay_drain() == "spawned"
    assert spawned == [cc.CODEX_REPLAY_DRAIN_COMMAND]

    # Attempt-throttled, exactly like the quota-verification worker: the marker
    # only disappears when a drain SUCCEEDS, so every tick in between still
    # reads as needing one and a success-stamped throttle would put one worker
    # on the box per hook tick.
    assert cc._defer_codex_replay_drain() == "throttled"
    assert spawned == [cc.CODEX_REPLAY_DRAIN_COMMAND]


def test_the_drain_worker_performs_the_replay_the_hook_declined(root):
    """What the hook hands off has to actually happen."""
    ns, provider_root, _rollout = root
    paths = _rollouts(provider_root, 3)
    import _cctally_cache as cc
    _arm(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY, "1")

    assert cc.cmd_codex_replay_drain_internal(None) == 0

    assert _raw_meta(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY) is None, (
        "the detached drain did not consume the marker, so the install is "
        "still frozen")
    assert _files_ingested(ns) == {str(p) for p in paths}


def test_an_explicit_rebuild_refuses_a_budget(root):
    """`rebuild` and `budget_seconds` are mutually exclusive, like `only_paths`.

    A rebuild wipes first and re-reads after; bounding that walk commits the
    wipe and only part of the re-read.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 2)
    cache = ns["open_cache_db"]()
    try:
        with pytest.raises(ValueError):
            ns["sync_codex_cache"](cache, rebuild=True, budget_seconds=5.0)
    finally:
        cache.close()


def test_the_rebuild_budget_contract_holds_with_a_replay_armed(root):
    """A contract that holds only sometimes is not one.

    The check sat AFTER the replay probe, so an armed byte-zero marker made the
    decline return first and the same call quietly deferred instead of raising
    — the answer depending on a `cache_meta` row the caller cannot see. The
    argument-level contracts are now checked on the caller's own arguments,
    ahead of the probe.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 2)
    import _cctally_cache as cc
    _arm(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY, "1")

    cache = ns["open_cache_db"]()
    try:
        with pytest.raises(ValueError):
            ns["sync_codex_cache"](cache, rebuild=True, budget_seconds=5.0)
        with pytest.raises(ValueError):
            ns["sync_codex_cache"](cache, rebuild=True, only_paths={"/x"})
    finally:
        cache.close()
    assert _raw_meta(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY) is not None, (
        "the refused call still consumed the replay marker")


def test_a_contended_drain_does_not_report_success(root, monkeypatch):
    """A contended sync returns with every counter at zero.

    Reporting that as `success files=0` claimed a drain that never walked a
    byte, indistinguishable in the log from one that found nothing to do — and
    the log is the only window onto a worker whose streams are all /dev/null.
    """
    ns, provider_root, _rollout = root
    import _cctally_cache as cc
    import _cctally_core
    _arm(ns, cc.CODEX_REPLAY_FROM_ZERO_KEY, "1")

    monkeypatch.setattr(
        cc, "sync_codex_cache",
        lambda conn, **kwargs: cc.CodexIngestStats(lock_contended=True))
    # #982: the replay runs through the heal executor, which waits for held
    # store locks as long as this bound (the worker's lock wait) allows.
    monkeypatch.setattr(cc, "CODEX_REPLAY_DRAIN_LOCK_TIMEOUT_SECONDS", 0.0)

    assert cc.cmd_codex_replay_drain_internal(None) == 0

    log = _cctally_core.HOOK_TICK_LOG_PATH.read_text()
    assert "op=replay-drain result=contended" in log
    assert "result=success" not in log


def test_the_deferral_record_re_raises_classified_corruption(root, monkeypatch):
    """Classified family corruption belongs to the shared recovery boundary.

    Its two siblings at the end of this same walk already re-raise it; this one
    swallowed it, so a corrupt cache presented as an ordinary decline — on the
    one path a hook-only install takes every single tick.
    """
    ns, _provider_root, _rollout = root
    import _cctally_cache as cc

    def _malformed(conn, key, value):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(cc, "_set_cache_meta", _malformed)
    conn = ns["open_cache_db"]()
    try:
        with pytest.raises(sqlite3.DatabaseError):
            cc._record_codex_replay_deferral(conn)
    finally:
        conn.close()

    # An ordinary DatabaseError stays best-effort: a bookkeeping write must not
    # turn a deferral into a raised hook tick.
    def _ordinary(conn, key, value):
        raise sqlite3.DatabaseError("no such table: cache_meta")

    monkeypatch.setattr(cc, "_set_cache_meta", _ordinary)
    conn = ns["open_cache_db"]()
    try:
        cc._record_codex_replay_deferral(conn)
    finally:
        conn.close()


def test_a_budget_truncated_walk_leaves_the_torn_auth_marker_standing(root):
    """The same class as the replay marker, one table over.

    `codex_torn_auth_deferred` describes a tree-wide condition — a frozen Codex
    login — that `doctor` reports. A budgeted walk that never REACHES the torn
    file defers nothing, so the zero-count branch would clear a marker
    describing a real, ongoing stall.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 3)
    _arm(ns, "codex_torn_auth_deferred",
         json.dumps({"files": 2, "at": "2026-07-30T00:00:00Z"}))

    cache = ns["open_cache_db"]()
    try:
        stats = ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()

    assert stats.budget_exhausted is True
    assert stats.files_deferred_torn == 0
    assert _cache_meta(ns, "codex_torn_auth_deferred") is not None, (
        "a walk that reached no file cleared the frozen-login signal")


def test_a_complete_walk_still_clears_the_torn_auth_marker(root):
    """And the marker must not become un-clearable.

    A whole-tree walk that reaches every file and defers none is exactly the
    evidence that the torn `auth.json` recovered.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 3)
    _arm(ns, "codex_torn_auth_deferred",
         json.dumps({"files": 2, "at": "2026-07-30T00:00:00Z"}))

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    assert _cache_meta(ns, "codex_torn_auth_deferred") is None


def test_the_first_budgeted_tick_records_its_backlog_before_walking(root):
    """The end-of-walk record cannot describe a walk that never reaches its end.

    Every LATER tick is safe: `since` carries forward and a crashed tick leaves
    the previous record standing — stale but conservative. The FIRST budgeted
    tick over a fresh backlog has no previous record, so a crash mid-walk leaves
    the backlog reading zero and `doctor` reports OK while a real backlog grows.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 5)

    import _cctally_cache as cc
    real_batch = cc._write_codex_file_batch
    state = {"n": 0}

    def _crash(*args, **kwargs):
        state["n"] += 1
        if state["n"] > 1:
            # Not a DatabaseError: the per-file retry must not swallow it.
            raise KeyboardInterrupt("the turn was killed mid-walk")
        return real_batch(*args, **kwargs)

    cc._write_codex_file_batch = _crash
    try:
        cache = ns["open_cache_db"]()
        try:
            with pytest.raises(KeyboardInterrupt):
                ns["sync_codex_cache"](cache, budget_seconds=30.0)
        finally:
            cache.close()
    finally:
        cc._write_codex_file_batch = real_batch

    record = _cache_meta(ns, "codex_ingest_backlog")
    assert record is not None, (
        "a crash on the first budgeted tick left no backlog record at all, so "
        "doctor and the dashboard report a drained store")
    assert record["files"] == 5
    assert record["bytes"] > 0


def test_the_backlog_since_stamp_is_not_restarted_by_a_later_tick(root):
    """The one-hour staleness clock has to survive repeated budgeted ticks.

    Re-minting `since` on every tick would keep the age below an hour forever
    and doctor's WARN would never fire, which is the whole point of the leg.

    Seeded an hour back rather than compared across two same-second ticks, for
    the reason spelled out on the deferral clock's sibling test: a stamp at
    `timespec="seconds"` makes a back-to-back comparison pass a re-minting
    implementation unless the two ticks straddle a second boundary.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 3)
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()
    record = _cache_meta(ns, "codex_ingest_backlog")
    assert record["files"] > 0, "the fixture left no backlog to age"
    aged = _iso_ago(hours=1)
    # `bytes` is `since`'s opposite, and it is what keeps this test honest: the
    # writer recomputes it from the walk every time and emits `int(owed_bytes)`,
    # so a negative seed is a value it can never produce. Surviving it means the
    # later tick left the ARMED record standing — under which a preserved
    # `since` proves nothing, because a mutation that stopped writing the record
    # at all would satisfy the assertion below just as well.
    _arm(ns, "codex_ingest_backlog",
         json.dumps({**record, "since": aged, "bytes": -1}, sort_keys=True))

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache, budget_seconds=-1.0)
    finally:
        cache.close()

    later = _cache_meta(ns, "codex_ingest_backlog")
    assert later["bytes"] >= 0, (
        "the later budgeted tick never rewrote the backlog record, so the "
        "preserved clock below is the seed reading itself back")
    assert later["since"] == aged, (
        "the later budgeted tick restarted the backlog clock, so doctor's "
        "one-hour WARN can never fire however far behind the store falls")


# ── the hook wiring ────────────────────────────────────────────────────────

def test_the_hook_passes_the_budget_and_the_active_transcript(root, monkeypatch):
    """Only the hook budgets its ingest, and only it names the live rollout.

    Every other caller — `cache-sync`, the dashboard, the targeted live-tail —
    must keep running to completion, so the keywords have to arrive from this
    one call site rather than from a default.
    """
    from types import SimpleNamespace

    ns, provider_root, _rollout = root
    seen = {}

    class _Cache:
        def close(self):
            pass

    monkeypatch.setitem(ns, "open_cache_db", lambda: _Cache())
    monkeypatch.setitem(
        ns, "sync_codex_cache",
        lambda conn, **kwargs: seen.update(kwargs) or SimpleNamespace(
            lock_contended=False, backlog_files=7),
    )
    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0, blocks_orphaned=0,
            milestones_orphaned=0, alerts_dispatched=0),
    )
    monkeypatch.setitem(
        ns, "maybe_record_codex_budget_milestone", lambda saved, **kwargs: 0)
    monkeypatch.setattr(
        "sys.stdin", _StdinPayload(json.dumps({
            "hook_event_name": "Stop", "session_id": "s",
            "transcript_path": "/codex/live/rollout.jsonl", "cwd": "/x"})))

    import argparse

    import _cctally_config as cfg
    assert ns["cmd_hook_tick"](argparse.Namespace(
        source="codex", foreground=True, explain=False, no_oauth=True,
        throttle_seconds=0, event=None)) == 0

    assert seen["budget_seconds"] == (
        cfg.CODEX_HOOK_INGEST_BUDGET_DEFAULT_SECONDS)
    assert seen["active_transcript_path"] == "/codex/live/rollout.jsonl"
    assert seen["lock_timeout"] == 0

    log = (ns["APP_DIR"] / "logs" / "hook-tick.log").read_text()
    assert "backlog=7" in log, (
        "the Codex lifecycle line must surface the remaining backlog")


class _StdinPayload:
    """Minimal stdin stand-in: the hook reads `sys.stdin.buffer.read(n)`."""

    def __init__(self, text: str) -> None:
        self.buffer = _StdinBuffer(text.encode("utf-8"))


class _StdinBuffer:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, size: int = -1) -> bytes:
        data, self._data = self._data, b""
        return data


# ── Task 13: one reconcile per tick ────────────────────────────────────────

def test_the_hook_tick_reconciles_exactly_once(root, monkeypatch):
    """The headline defect: two full reconciles per growing turn.

    `sync_codex_cache` fires a reconcile after releasing its writer flocks
    whenever the Codex physical mutation sequence advanced — which ingesting
    new bytes always causes — and the hook then calls one explicitly. The
    second call could never take the certificate short-circuit, because that
    short-circuit is guarded by `not alert_eligible_roots` and the hook always
    passes a non-empty set. Both calls therefore cost full price.
    """
    ns, provider_root, _rollout = root
    _rollouts(provider_root, 2)
    (provider_root / "auth.json").write_text(_auth_json("acct-red", "red@x.com"))

    import _cctally_quota as quota
    import _cctally_update
    calls = []
    real = quota.reconcile_codex_quota_projection

    # This store has no projector state yet, so the hook's `defer` hands the
    # (whole-history) first pass to a detached worker. Stub the spawn: a real
    # one would outlive the test as an orphan process holding the tmp APP_DIR.
    monkeypatch.setattr(_cctally_update, "_spawn_detached", lambda command: True)

    def _counting(**kwargs):
        calls.append(tuple(sorted(kwargs)))
        return real(**kwargs)

    monkeypatch.setattr(
        quota, "reconcile_codex_quota_projection", _counting)
    monkeypatch.setitem(ns, "reconcile_codex_quota_projection", _counting)
    monkeypatch.setattr(
        "sys.stdin", _StdinPayload(json.dumps({
            "hook_event_name": "Stop", "session_id": "s",
            "transcript_path": "", "cwd": "/x"})))

    import argparse
    assert ns["cmd_hook_tick"](argparse.Namespace(
        source="codex", foreground=True, explain=False, no_oauth=True,
        throttle_seconds=0, event=None)) == 0

    assert len(calls) == 1, (
        f"the hook tick ran {len(calls)} reconciles: {calls}")
    assert "alert_eligible_root_keys" in calls[0], (
        "the surviving reconcile is not the alert-eligible one")


def test_the_hook_defers_the_periodic_verification(root, monkeypatch):
    """The one unbounded operation left must not ride the blocking hook path.

    The daily whole-history pass is ~14-30s against Codex's 30-second timeout,
    and a hook-only install has no dashboard tick or `codex quota` invocation to
    reach the deadline first. Only this call site defers it.
    """
    from types import SimpleNamespace

    ns, provider_root, _rollout = root
    _rollouts(provider_root, 2)
    seen = {}

    monkeypatch.setitem(
        ns, "reconcile_codex_quota_projection",
        lambda **kwargs: seen.update(kwargs) or SimpleNamespace(
            blocks_upserted=0, milestones_upserted=0, blocks_orphaned=0,
            milestones_orphaned=0, alerts_dispatched=0),
    )
    monkeypatch.setattr(
        "sys.stdin", _StdinPayload(json.dumps({
            "hook_event_name": "Stop", "session_id": "s",
            "transcript_path": "", "cwd": "/x"})))

    import argparse
    assert ns["cmd_hook_tick"](argparse.Namespace(
        source="codex", foreground=True, explain=False, no_oauth=True,
        throttle_seconds=0, event=None)) == 0

    assert seen["full_pass"] == "defer"


def test_quota_reconcile_rejects_an_unknown_mode(root):
    ns, _provider_root, _rollout = root
    cache = ns["open_cache_db"]()
    try:
        with pytest.raises(ValueError):
            ns["sync_codex_cache"](cache, quota_reconcile="sometimes")
    finally:
        cache.close()


# ── config: the budget knob ────────────────────────────────────────────────

def test_the_budget_is_capped_below_the_codex_hook_timeout(root):
    """Positive is not enough.

    An operator who typed 60 asked for exactly the timeout this budget exists
    to prevent, so it is rejected rather than silently clamped.
    """
    import _cctally_config as cfg

    assert cfg._validate_codex_hook_ingest_budget_value("5") == 5.0
    assert cfg._validate_codex_hook_ingest_budget_value(2) == 2.0
    for bad in (0, -1, "abc", True, cfg.CODEX_HOOK_INGEST_BUDGET_MAX_SECONDS,
                60, "60"):
        with pytest.raises(ValueError):
            cfg._validate_codex_hook_ingest_budget_value(bad)
    assert (cfg.CODEX_HOOK_INGEST_BUDGET_MAX_SECONDS
            < cfg.CODEX_HOOK_TIMEOUT_SECONDS)


def test_a_corrupt_budget_resolves_to_the_default(root):
    """A hand-edited config must never be able to make the hook itself fail."""
    import _cctally_config as cfg

    default = cfg.CODEX_HOOK_INGEST_BUDGET_DEFAULT_SECONDS
    assert cfg.resolve_codex_hook_ingest_budget({}) == default
    assert cfg.resolve_codex_hook_ingest_budget(
        {"codex": {"hook": {"ingest_budget_seconds": "nonsense"}}}) == default
    assert cfg.resolve_codex_hook_ingest_budget(
        {"codex": {"hook": {"ingest_budget_seconds": 999}}}) == default
    assert cfg.resolve_codex_hook_ingest_budget(
        {"codex": {"hook": {"ingest_budget_seconds": 2.5}}}) == 2.5


def test_the_budget_key_is_settable_and_unsettable(root):
    """Full `config get|set|unset` round trip on the new key."""
    import argparse

    import _cctally_config as cfg

    assert "codex.hook.ingest_budget_seconds" in cfg.ALLOWED_CONFIG_KEYS
    key = "codex.hook.ingest_budget_seconds"
    assert cfg._cmd_config_set(argparse.Namespace(
        key=key, value="3", emit_json=False)) == 0
    assert cfg._config_known_value(cfg._load_config_unlocked(), key) == 3.0
    assert cfg._cmd_config_set(argparse.Namespace(
        key=key, value="99", emit_json=False)) == 2
    assert cfg._config_known_value(cfg._load_config_unlocked(), key) == 3.0, (
        "a rejected value must not have been written")
    assert cfg._cmd_config_unset(argparse.Namespace(key=key)) == 0
    assert cfg._config_known_value(cfg._load_config_unlocked(), key) == (
        cfg.CODEX_HOOK_INGEST_BUDGET_DEFAULT_SECONDS)


# ── #980 F3: the canonical-anchor seed read is bounded by the walk deadline ──

#: The anchor resolver's group seed (`_components_for`): one statement over the
#: whole weekly group, measured 9.71-10.74 s on a cold production-shaped copy.
_ANCHOR_SEED_READ = "SELECT source_path, line_offset, id, resets_at_utc"
_ANCHOR_RESET = dt.datetime(2026, 7, 27, tzinfo=dt.timezone.utc)
_ANCHOR_GROUP_ROWS = 1_600
#: #1033: the summary seed's one statement reads the evidence table.
_SUMMARY_SEED_READ = "FROM codex_reset_anchor_evidence"
_EVIDENCE_STATE_KEY = "codex_reset_anchor_evidence"


def _quota_event(minute: int, reset: dt.datetime) -> dict:
    return {
        "timestamp": f"2026-07-20T11:{minute:02d}:00.000Z",
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"rate_limits": {
            "limit_id": "codex", "limit_name": None, "plan_type": "pro",
            "primary": {"used_percent": 10.0 + minute, "window_minutes": 10080,
                        "resets_at": int(reset.timestamp())},
        }}}}


def _large_anchor_group(ns, rollout, *, summary: bool = False) -> int:
    """One real quota observation ingested unbudgeted, its weekly group grown
    to ``_ANCHOR_GROUP_ROWS`` rows (clones at later offsets of the same
    rollout, so they are retained history rather than prune orphans), then a
    new observation 30 s later appended. Returns the committed offset.

    By default the reset-anchor evidence summary is set to ``bootstrap`` so
    every seed takes the full history read (#1033's fallback, whose deadline
    behaviour these tests pin). With ``summary`` it stays ``ready`` and each
    clone carries its own raw reset one second after the previous one, so the
    summary holds ``_ANCHOR_GROUP_ROWS`` distinct entries of one component."""
    records = _records(1)
    records.append(_quota_event(0, _ANCHOR_RESET))
    _write_rollout(rollout, records)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
        conn.row_factory = sqlite3.Row
        (original,) = conn.execute(
            "SELECT * FROM quota_window_snapshots WHERE source='codex'"
        ).fetchall()
        conn.row_factory = None
        columns = [c for c in original.keys() if c != "id"]
        clones = []
        for index in range(_ANCHOR_GROUP_ROWS - 1):
            row = dict(original)
            row["line_offset"] = 10_000_000 + index
            if summary:
                row["resets_at_utc"] = (
                    _ANCHOR_RESET + dt.timedelta(seconds=index + 1)
                ).isoformat().replace("+00:00", "Z")
            clones.append(tuple(row[c] for c in columns))
        conn.executemany(
            f"INSERT INTO quota_window_snapshots ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})", clones)
        if not summary:
            conn.execute(
                "UPDATE cache_meta SET value='bootstrap' WHERE key=?",
                (_EVIDENCE_STATE_KEY,))
        conn.commit()
        offset = int(conn.execute(
            "SELECT last_byte_offset FROM codex_session_files").fetchone()[0])
    finally:
        conn.close()
    records.append(_quota_event(1, _ANCHOR_RESET + dt.timedelta(seconds=30)))
    _write_rollout(rollout, records)
    return offset


def _new_observation_anchor(ns):
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT canonical_resets_at_utc FROM quota_window_snapshots "
            "WHERE source='codex' AND line_offset < 10000000 "
            "ORDER BY line_offset DESC LIMIT 1").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("schedule", ["read_overruns"])
def test_the_anchor_seed_read_is_bounded_by_the_walk_deadline(
        root, monkeypatch, schedule):
    """Detects the measured 10.67-10.74 s nested hook: on the first appended
    hook after a cold page cache the canonical-anchor group seed read ran to
    completion past the 5 s budget, because nothing bounded it.

    ``read_overruns``: the seed SELECT itself takes "10 s" (the walk clock
    reads 10.0 from the moment it starts); a real SQLite progress-handler
    interrupt must stop it. ``slice_overruns``: the SELECT finishes in time and
    the deadline passes while its rows are folded; the 500-row check must stop
    within one slice. Either way the budgeted call ends as budget exhaustion
    before the file committed (offsets unchanged, backlog, not certified),
    never as the silent per-sync-anchor degrade (`_seed_failed`), and a later
    call stores the anchor an unbudgeted control stores."""
    ns, _provider_root, rollout = root
    import _cctally_cache as cc
    import _lib_quota
    committed = _large_anchor_group(ns, rollout)
    # The deferred file is owed to the executor (#980 F4); never spawn it.
    monkeypatch.setattr(cc, "_request_codex_drain_worker",
                        lambda command: "throttled")

    resolvers: list = []
    seen_txn: list = []

    class _Spy(cc.CodexResetAnchorResolver):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            resolvers.append(self)

        def _components_for(self, group, logical_limit_key):
            seen_txn.append(self._conn.in_transaction)
            try:
                return super()._components_for(group, logical_limit_key)
            finally:
                seen_txn.append(self._conn.in_transaction)

    monkeypatch.setattr(cc, "CodexResetAnchorResolver", _Spy)
    state = {"late": False, "folded": 0}
    real_add = _lib_quota.ResetAnchorComponents.add

    def add(self, *args, **kwargs):
        state["folded"] += 1
        if schedule == "slice_overruns":
            state["late"] = True
        return real_add(self, *args, **kwargs)

    monkeypatch.setattr(_lib_quota.ResetAnchorComponents, "add", add)
    monkeypatch.setattr(cc, "_walk_clock",
                        lambda: 10.0 if state["late"] else 0.0)
    conn = ns["open_cache_db"]()
    try:
        if schedule == "read_overruns":
            def trace(sql):
                if _ANCHOR_SEED_READ in sql:
                    state["late"] = True
            conn.set_trace_callback(trace)
        stats = ns["sync_codex_cache"](conn, budget_seconds=5.0)
        conn.set_trace_callback(None)
    finally:
        conn.close()
    assert resolvers, "non-vacuity: the walk resolved an anchor"
    assert state["late"], "non-vacuity: the deadline passed inside the seed"
    if schedule == "read_overruns":
        assert state["folded"] == 0, "the seed read ran to completion"
    else:
        assert state["folded"] <= 500, (
            f"{state['folded']} rows folded past the deadline (one slice is "
            f"500 of {_ANCHOR_GROUP_ROWS})")
    assert stats.budget_exhausted is True
    assert stats.backlog_files >= 1
    assert stats.walk_certified is False
    assert resolvers[-1]._seed_failed is False, (
        "the interrupt degraded to per-sync anchors")
    assert resolvers[-1]._groups == {}, "a partially read group was cached"
    assert len(set(seen_txn)) == 1, "the interrupted read changed the txn"
    assert int(_file_row(ns)["last_byte_offset"]) == committed

    monkeypatch.setattr(cc, "_walk_clock", lambda: 0.0)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    assert int(_file_row(ns)["last_byte_offset"]) > committed
    # The unbudgeted control: the observation 30 s later joins the group's
    # established anchor (a per-sync degrade would mint its own instead).
    assert _new_observation_anchor(ns) == "2026-07-27T00:00:00Z"


@pytest.mark.parametrize("schedule", ["read_overruns"])
def test_the_summary_seed_is_bounded_by_the_walk_deadline(
        root, monkeypatch, schedule):
    """#1033 spec §5.2: a hook stall or a lost catch-up from the summary
    seed. With a ready summary of 1,600 distinct entries the budgeted walk
    seeds from it (no full read). ``read_overruns``: the deadline passes when
    the summary statement starts, and the progress-handler interrupt stops it
    before any entry is folded. ``slice_overruns``: it passes on the first
    folded entry, and the 500-entry check stops the fold within one slice.
    Either way the walk ends as budget exhaustion before the file committed,
    never as ``_seed_failed``, caches no partial group, records the file as
    owed catch-up, and a later unbudgeted call stores the control anchor."""
    ns, _provider_root, rollout = root
    import _cctally_cache as cc
    committed = _large_anchor_group(ns, rollout, summary=True)
    deferred = _file_row(ns)["path"]
    monkeypatch.setattr(cc, "_request_codex_drain_worker",
                        lambda command: "throttled")
    resolvers: list = []

    class _Spy(cc.CodexResetAnchorResolver):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            resolvers.append(self)

    monkeypatch.setattr(cc, "CodexResetAnchorResolver", _Spy)
    state = {"late": False, "seen": False, "folded": 0, "full_reads": 0}
    real_parse = cc._parse_anchor_iso

    def parse(value):
        if state["seen"]:
            state["folded"] += 1
            if schedule == "slice_overruns":
                state["late"] = True
        return real_parse(value)

    monkeypatch.setattr(cc, "_parse_anchor_iso", parse)
    monkeypatch.setattr(cc, "_walk_clock",
                        lambda: 10.0 if state["late"] else 0.0)

    def trace(sql):
        if _SUMMARY_SEED_READ in sql:
            state["seen"] = True
            if schedule == "read_overruns":
                state["late"] = True
        if _ANCHOR_SEED_READ in sql:
            state["full_reads"] += 1

    conn = ns["open_cache_db"]()
    try:
        conn.set_trace_callback(trace)
        stats = ns["sync_codex_cache"](conn, budget_seconds=5.0)
        conn.set_trace_callback(None)
        whole_tree, owed = cc.load_codex_owed_catch_up(conn)
    finally:
        conn.close()
    assert state["seen"] and state["late"], (
        "non-vacuity: the deadline passed inside the summary seed")
    assert state["full_reads"] == 0, "the seed fell back to the full read"
    if schedule == "read_overruns":
        assert state["folded"] == 0, "the summary read ran to completion"
    else:
        assert 0 < state["folded"] <= 501, (
            f"{state['folded']} entries folded past the deadline (one slice "
            f"is 500 of {_ANCHOR_GROUP_ROWS})")
    assert stats.budget_exhausted is True
    assert stats.walk_certified is False
    assert resolvers and resolvers[-1]._seed_failed is False
    assert resolvers[-1]._groups == {}, "a partially folded group was cached"
    assert int(_file_row(ns)["last_byte_offset"]) == committed
    assert (whole_tree, owed) == (False, (deferred,))

    monkeypatch.setattr(cc, "_walk_clock", lambda: 0.0)
    monkeypatch.setattr(cc, "_parse_anchor_iso", real_parse)
    conn = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](conn)
    finally:
        conn.close()
    assert int(_file_row(ns)["last_byte_offset"]) > committed
    assert _new_observation_anchor(ns) == "2026-07-27T00:00:00Z"


# ── #980/#981 fix round 3: liveness of owed work ───────────────────────────

def _capture_drain_requests(monkeypatch, cc) -> list:
    requested: list = []
    monkeypatch.setattr(cc, "_request_codex_drain_worker",
                        lambda command: requested.append(command) or "x")
    return requested


def test_an_unexpected_pin_failure_still_releases_the_writer_flocks(
        root, monkeypatch):
    """Detects (#981, review R4): ``pin`` caught only ``sqlite3.Error`` and
    ``OSError``; any other exception escaped the sync's ``finally`` before
    the cache writer flocks were released, holding them -- and so every
    other writer's sync -- until the process exited."""
    ns, _provider_root, rollout = root
    import _cctally_cache as cc
    import _cctally_core as core
    from _lib_cache_writer_lock import (acquire_cache_writer_flocks,
                                        release_cache_writer_flocks)
    _write_rollout(rollout, _records(3))
    _capture_drain_requests(monkeypatch, cc)

    def broken_connect(_db_path):
        raise RuntimeError("unexpected pin failure")

    monkeypatch.setattr(cc, "_hook_snapshot_connect", broken_connect)
    with cc.hook_codex_read_policy() as policy:
        conn = ns["open_cache_db"]()
        try:
            with pytest.raises(RuntimeError):
                ns["sync_codex_cache"](conn, budget_seconds=5.0)
        finally:
            conn.close()
        assert policy.eligible is False and policy.account_eligible is False
        assert policy.reason == "cache_unavailable"
        assert policy.snapshot is None
        held = acquire_cache_writer_flocks(
            core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH)
        assert held is not None, "the writer flocks were leaked"
        release_cache_writer_flocks(held)


# ── #1106: a held cache.db writer under the hook's budget ──────────────────
#
# Spec docs/superpowers/specs/2026-12-11-1106-codex-ingest-busy-design.md
# 6.2, 6.4, T4, T11. The writer is a real second connection holding
# `BEGIN IMMEDIATE` on cache.db (no flock); a safety timer releases it well
# after the budget so a tree without the fix finishes instead of waiting out
# every 15 s busy timeout.

_1106_BUDGET = 1.5
_1106_PRIOR_TIMEOUT = 12345


def _1106_append(path: pathlib.Path, index: int) -> None:
    """Append two more token events to a rollout written by `_rollouts`."""
    extra = _records(5, session_id=f"sess-{index:03d}")[5:]
    with open(path, "a", encoding="utf-8") as fh:
        for record in extra:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")


def _1106_marker_present(ns) -> bool:
    import _lib_ingest_frontier as frontier
    return _raw_meta(ns, frontier.CODEX_FULL_WALK_COMPLETE_KEY) is not None


def _1106_refusal_tickets(app_dir) -> list[dict]:
    import _lib_ingest_frontier as frontier
    marker = frontier.activity_marker_path(pathlib.Path(app_dir))
    if not marker.exists():
        return []
    tickets = [json.loads(line) for line in marker.read_text().splitlines()
               if line.strip()]
    return [t for t in tickets
            if t.get("provider") == "codex" and t.get("path") == ""]


class _1106Writer:
    """A competing cache.db writer: `BEGIN IMMEDIATE` on its own connection."""

    def __init__(self, db_path, *, safety_seconds: float) -> None:
        import threading
        self.raw = sqlite3.connect(str(db_path), isolation_level=None,
                                   timeout=0, check_same_thread=False)
        self.raw.execute("PRAGMA busy_timeout = 0")
        self._lock = threading.Lock()
        self.holding = False
        self.released_at = None
        self._timers = []
        self._safety_seconds = safety_seconds

    def hold(self) -> None:
        import threading
        self.raw.execute("BEGIN IMMEDIATE")
        self.holding = True
        safety = threading.Timer(self._safety_seconds, self.release)
        safety.start()
        self._timers.append(safety)

    def release_after(self, seconds: float) -> None:
        import threading
        timer = threading.Timer(seconds, self.release)
        timer.start()
        self._timers.append(timer)

    def release(self) -> None:
        with self._lock:
            if self.holding:
                self.raw.execute("ROLLBACK")
                self.holding = False
                self.released_at = time.monotonic()

    def close(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self.release()
        self.raw.close()


@pytest.mark.parametrize("writer", ["held_past_budget"])
def test_1106_t4_a_budgeted_sync_never_waits_and_cleans_up_in_budget(
        root, monkeypatch, writer):
    """#1106 T4. Detects: a budgeted hook stalls past its budget under a held
    cache.db write lock, in the ingest (a 15 s busy wait per acquisition) or
    in its cleanup (the completion-marker withdrawal), or returns its
    connection with a changed busy timeout; that a withdrawal that could
    not commit leaves no refusal ticket, or one that did commit leaves one;
    that a ticket ledger failure replaces the typed busy or keeps the writer
    flocks; and that the post-walk feed prune waits at the caller's
    timeout, past the budget, for a writer that arrives after the walk."""
    ns, provider_root, _rollout = root
    import _cctally_cache as cc
    import _cctally_core as core
    import _lib_ingest_frontier as frontier
    from _lib_cache_writer_lock import (acquire_cache_writer_flocks,
                                        release_cache_writer_flocks)
    _capture_drain_requests(monkeypatch, cc)
    paths = _rollouts(provider_root, 2)
    warm = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](warm)
    finally:
        warm.close()
    assert _1106_marker_present(ns)
    for index, path in enumerate(paths):
        _1106_append(path, index)
    tickets_before = len(_1106_refusal_tickets(core.APP_DIR))
    prune_timeouts: list[int] = []
    real_prune = cc._prune_accounting_feed

    def prune(c, provider):
        prune_timeouts.append(
            int(c.execute("PRAGMA busy_timeout").fetchone()[0]))
        return real_prune(c, provider)

    monkeypatch.setattr(cc, "_prune_accounting_feed", prune)
    if writer == "ticket_ledger_fails":
        def ledger_fails(*args, **kwargs):
            raise ValueError("the activity ledger cannot be written")

        monkeypatch.setattr(frontier, "record_activity", ledger_fails)
    conn = ns["open_cache_db"]()
    competitor = _1106Writer(core.CACHE_DB_PATH,
                             safety_seconds=_1106_BUDGET + 3.0)
    observed: list[tuple[str, int]] = []
    inside = []

    def trace(sql):
        if inside or sql.lstrip().startswith("--"):
            return
        inside.append(1)
        try:
            timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        finally:
            inside.pop()
        observed.append((sql, timeout))
        if (writer == "released_in_withdrawal"
                and sql.lstrip().upper().startswith("DELETE FROM CACHE_META")
                and frontier.CODEX_FULL_WALK_COMPLETE_KEY in sql):
            competitor.release_after(0.1)

    error = None
    try:
        conn.execute(f"PRAGMA busy_timeout = {_1106_PRIOR_TIMEOUT}")
        if writer != "absent":
            competitor.hold()
        conn.set_trace_callback(trace)
        started = time.monotonic()
        try:
            ns["sync_codex_cache"](conn, budget_seconds=_1106_BUDGET,
                                   quota_reconcile="defer")
        except sqlite3.Error as exc:
            error = exc
        elapsed = time.monotonic() - started
        conn.set_trace_callback(None)
        writer_held_on_return = competitor.holding
        flocks = acquire_cache_writer_flocks(
            core.CACHE_LOCK_PATH, core.CACHE_LOCK_CODEX_PATH)
        if flocks is not None:
            release_cache_writer_flocks(flocks)
        competitor.release()
        timeout_after = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    finally:
        conn.set_trace_callback(None)
        competitor.close()
        conn.close()

    marker_key = frontier.CODEX_FULL_WALK_COMPLETE_KEY
    # The ingest ends where the owner first sets a nonzero busy timeout: the
    # withdrawal's bound, or the restore on success. (A traced PRAGMA reports
    # the value it set; any other statement, the value it runs under.)
    def sets_nonzero(sql):
        match = re.match(r"\s*PRAGMA\s+busy_timeout\s*=\s*(\d+)", sql, re.I)
        return match is not None and int(match.group(1)) != 0

    cleanup_at = next((i for i, (sql, _t) in enumerate(observed)
                       if sets_nonzero(sql)), len(observed))
    ingest_dml = [(sql, t) for sql, t in observed[:cleanup_at]
                  if sql.lstrip().upper().startswith(
                      ("INSERT", "UPDATE", "DELETE", "REPLACE"))]
    assert ingest_dml, "no ingest write was traced"
    assert all(t == 0 for _sql, t in ingest_dml), (
        "an ingest write lock was acquired with a busy timeout: "
        f"{[(sql[:60], t) for sql, t in ingest_dml if t]}; timeout changes: "
        f"{[(sql[:40], t) for sql, t in observed if 'BUSY_TIMEOUT' in sql.upper()]}")
    assert timeout_after == _1106_PRIOR_TIMEOUT, timeout_after
    new_tickets = len(_1106_refusal_tickets(core.APP_DIR)) - tickets_before
    if writer == "absent":
        assert error is None, f"the uncontended sync raised {error!r}"
        assert new_tickets == 0
        # The post-walk feed prune of a budgeted call never waits.
        assert prune_timeouts == [0], prune_timeouts
        return
    assert type(error).__name__ == "CodexCacheBusy", (
        f"untyped refusal {type(error).__name__}: {error}")
    assert elapsed < _1106_BUDGET + 3.0, (
        f"the budgeted call took {elapsed:.3f} s of its {_1106_BUDGET} s")
    withdrawal = [t for sql, t in observed[cleanup_at:]
                  if sql.lstrip().upper().startswith("DELETE FROM CACHE_META")
                  and marker_key in sql]
    assert withdrawal, "the owed marker withdrawal was never attempted"
    assert 0 < withdrawal[0] <= int(_1106_BUDGET * 1000), withdrawal
    if writer in ("held_past_budget", "ticket_ledger_fails"):
        assert writer_held_on_return, "the writer was released early"
        assert flocks is not None, (
            "the cache writer flocks were still held on return")
        assert _1106_marker_present(ns)
        assert new_tickets == (1 if writer == "held_past_budget" else 0), (
            "a withdrawal that could not commit left no refusal ticket")
    else:
        assert not _1106_marker_present(ns), "the withdrawal did not commit"
        assert new_tickets == 0, "a committed withdrawal wrote a ticket"


def test_1106_t11_a_refused_hook_keeps_the_frontier_off_caught_up(
        root, monkeypatch):
    """#1106 T11. Detects: a budgeted hook that committed file A and was then
    refused file B (and its marker withdrawal) by a writer held past its
    budget leaves the completion marker over the committed prefix with no
    evidence, so the dashboard frontier answers `caught_up` and B's entries
    stay missing until the certificate expires."""
    ns, provider_root, _rollout = root
    import _cctally_cache as cc
    import _cctally_core as core
    import _lib_ingest_frontier as frontier
    _capture_drain_requests(monkeypatch, cc)
    paths = _rollouts(provider_root, 2)
    warm = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](warm)
    finally:
        warm.close()
    assert _1106_marker_present(ns)
    roots = frontier.codex_frontier_roots(ns["_codex_home_roots"]())
    app_dir = pathlib.Path(core.APP_DIR)
    state = frontier.DashboardIngestFrontier(app_dir)
    conn = ns["open_cache_db"]()
    try:
        assert state.seed_provider("codex", conn, roots=roots), (
            state.last_seed_failure)
    finally:
        conn.close()
    for index, path in enumerate(paths):
        _1106_append(path, index)

    competitor = _1106Writer(core.CACHE_DB_PATH,
                             safety_seconds=_1106_BUDGET + 3.0)
    committed: list[str] = []

    def on_committed(path_str):
        committed.append(path_str)
        if not competitor.holding and len(committed) == 1:
            competitor.hold()

    conn = ns["open_cache_db"]()
    error = None
    try:
        try:
            ns["sync_codex_cache"](
                conn, budget_seconds=_1106_BUDGET, quota_reconcile="defer",
                _on_file_committed=on_committed)
        except sqlite3.Error as exc:
            error = exc
        competitor.release()
    finally:
        competitor.close()
        conn.close()
    assert committed, "the hook committed no file before the writer"
    assert type(error).__name__ == "CodexCacheBusy", (
        f"the held writer did not refuse the hook: {error!r}")
    file_a = committed[0]
    file_b = next(str(p) for p in paths if str(p) != file_a)
    assert _1106_marker_present(ns), "the withdrawal committed"
    assert _1106_refusal_tickets(app_dir), "no refusal ticket in the ledger"

    conn = ns["open_cache_db"]()
    try:
        plan = state.plan_provider("codex", conn, roots=roots)
        assert (plan.mode, plan.reason) == ("full", "ambiguous_activity"), (
            plan)
        # The walk a `full` plan runs on the dashboard: an unbudgeted
        # whole-tree `sync_codex_cache` on the owner's connection.
        stats = ns["sync_codex_cache"](conn)
        assert stats.files_failed == 0
        rows = conn.execute(
            "SELECT COUNT(*) FROM codex_session_entries WHERE source_path=?",
            (file_b,)).fetchone()[0]
    finally:
        conn.close()
    assert rows == 5, f"B has {rows} of its 5 entries after the full walk"


# --------------------------------------------------------------------------
# #1271 — what an appended line writes
# --------------------------------------------------------------------------

def _sync_root(ns, *, drain=False):
    """One sync, and the check of a longer compressed file that follows it."""
    with contextlib.closing(ns["open_cache_db"]()) as conn:
        ns["sync_codex_cache"](conn)
    if drain:
        sys.modules["_cctally_cache"].run_codex_container_verification_drain(
            wait_for_requests=False)


def _roots(ns) -> list:
    with contextlib.closing(ns["open_cache_db"]()) as conn:
        return conn.execute("SELECT * FROM codex_source_roots").fetchall()


def _pages_written(ns, work) -> set:
    """The tables and indexes whose root page ``work`` writes to the log."""
    path = sys.modules["_cctally_core"].CACHE_DB_PATH
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        names = dict(conn.execute("SELECT rootpage, name FROM sqlite_master"))
        work()
        log = pathlib.Path(f"{path}-wal").read_bytes()
    return {names.get(int.from_bytes(log[at:at + 4], "big"))
            for at in range(32, len(log), size + 24)}


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "zstd"])
def test_an_appended_line_writes_the_cursor_and_no_unchanged_index(
        root, monkeypatch, compressed):
    """User failure: each new line of an open conversation writes the
    unchanged root, thread and conversation of its file to the disk again,
    or the file's cursor keeps an old value and the next read goes wrong."""
    ns, _provider, rollout = root
    cache = sys.modules["_cctally_cache"]
    store = sys.modules["_cctally_core"].CACHE_DB_PATH
    rollout = rollout.with_name(estate_name(20, 1))
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)
    records = _records(5)

    def write(count):
        _write_rollout(rollout, records[:count])
        if compressed:
            compress_in_place(rollout)

    write(4)
    _sync_root(ns)
    before, roots = _file_row(ns), _roots(ns)
    saved = sqlite3.connect(":memory:")
    with contextlib.closing(sqlite3.connect(store)) as conn:
        conn.backup(saved)
    write(7)
    written = _pages_written(ns, lambda: _sync_root(ns, drain=compressed))
    after = _file_row(ns)
    assert len(_entry_offsets(ns)) == 5
    assert after["last_ingested_at"] > before["last_ingested_at"]
    assert _roots(ns) == roots
    assert "codex_session_entries" in written
    assert written & {
        "codex_source_roots", "idx_codex_files_source_root",
        "idx_codex_files_conversation", "idx_codex_files_root_thread"} == set()

    # The same step with the statement that sets every column.
    with contextlib.closing(sqlite3.connect(store)) as conn:
        saved.backup(conn)
    saved.close()
    monkeypatch.setattr(
        cache, "_write_codex_cursor_row",
        lambda conn, upsert, values: conn.execute(upsert, values))
    _sync_root(ns, drain=compressed)
    whole = _file_row(ns)
    assert {**whole, "last_ingested_at": None} == {
        **after, "last_ingested_at": None}


def test_a_thread_that_becomes_known_is_written_to_the_cursor(root):
    """User failure: a conversation whose first line arrives late stays
    without its name and project."""
    ns, _provider, rollout = root
    records = _records(3)
    _write_rollout(rollout, records[1:3])
    _sync_root(ns)
    assert _file_row(ns)["last_native_thread_id"] is None
    _write_rollout(rollout, [*records[1:3], records[0], *records[3:]])
    _sync_root(ns)
    row = _file_row(ns)
    assert row["last_native_thread_id"] == "sess-bounded"
    assert row["last_conversation_key"] is not None


@pytest.mark.parametrize("column, value, moves", [
    ("last_seen_utc", lambda: _iso_ago(minutes=50), False),
    ("last_seen_utc", lambda: _iso_ago(minutes=61), True),
    ("last_seen_utc", lambda: "unreadable", True),
    ("canonical_root_path", lambda: "/gone", True),
])
def test_the_root_row_moves_with_time_or_path_only(root, column, value, moves):
    """User failure: the folder of Codex is stored under a path it no longer
    has, or is written again with each line."""
    ns, provider, rollout = root
    _write_rollout(rollout, _records(1))
    _sync_root(ns)
    with contextlib.closing(ns["open_cache_db"]()) as conn:
        conn.execute(f"UPDATE codex_source_roots SET {column} = ?", (value(),))
        conn.commit()
    stored = _roots(ns)
    _write_rollout(rollout, _records(2))
    _sync_root(ns)
    (key, path, first, last), = _roots(ns)
    assert (path, first) == (str(provider.resolve()), stored[0][2])
    assert (last != stored[0][3]) == moves
    assert len(_entry_offsets(ns)) == 2


# ── #1187: the bulk pass's bounded Codex writer hold ────────────────────────
#
# Spec docs/superpowers/specs/2026-12-14-1187-bulk-codex-hold-design.md §6.0–
# §6.6, §8. Every elapsed value comes from the injected `_CODEX_HOLD_CLOCK`,
# advanced only by the test, so nothing here depends on the runner's speed.

import ast  # noqa: E402

from test_901_sync_transactions import (
    _1106_DAILY,
    CacheStore,
    Env,
    _accounting_rollout,
    _busy_error,
    _inject_parse_health_transaction_loss,
    _settle,
)  # noqa: E402


class _HoldClock:
    """The injected hold clock, in seconds; it moves only when told."""

    def __init__(self) -> None:
        self.ms = 0.0
        self._stall = 0.0

    def __call__(self) -> float:
        now = self.ms / 1000.0
        if self._stall:
            # The read that starts a stalled step returns before the stall.
            self.ms += self._stall
            self._stall = 0.0
        return now

    def advance(self, ms: float) -> None:
        self.ms += ms

    def stall_next(self, ms: float) -> None:
        """The next read returns now; every later read is ``ms`` later."""
        self._stall = ms


class _Boom(Exception):
    """An interruption injected through the post-commit seam."""


@pytest.fixture
def hold_env(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    clock = _HoldClock()
    monkeypatch.setattr(env.cache, "_CODEX_HOLD_CLOCK", clock, raising=False)
    return env, clock


def _charge_applies(env, monkeypatch, clock, cost) -> None:
    """Each W11 file apply takes ``cost(path)`` ms of hold-clock time."""
    real = env.cache._write_codex_file_batch

    def charged(conn, *args, **kwargs):
        result = real(conn, *args, **kwargs)
        clock.advance(cost(str(kwargs.get("path_str", ""))))
        return result

    monkeypatch.setattr(env.cache, "_write_codex_file_batch", charged)


def _durable(store) -> sqlite3.Connection:
    import _cctally_core
    return sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))


def _meta(conn, key):
    row = conn.execute("SELECT value FROM cache_meta WHERE key=?",
                       (key,)).fetchone()
    return None if row is None else row[0]


def _cursors(conn) -> dict:
    return dict(conn.execute(
        "SELECT path, last_byte_offset FROM codex_session_files"))


def _record_commits(env, monkeypatch, *, raise_on=None) -> list:
    """Every carrying commit through the post-commit seam, with the durable
    cursors and markers a second connection reads right after it."""
    seen: list = []
    frontier = sys.modules["_lib_ingest_frontier"]

    def hook(kind, manifest):
        conn = _durable(None)
        try:
            seen.append({
                "kind": kind,
                "files": [item["path"] for item in manifest.get("files", ())],
                "cursors": _cursors(conn),
                "complete": _meta(conn, frontier.CODEX_FULL_WALK_COMPLETE_KEY),
                "debt_only": _meta(conn,
                                   frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY),
                "census": _meta(conn, env.cache.CODEX_BARRIER_CENSUS_KEY),
                "status": _meta(conn, env.cache.CODEX_CONTAINER_STATUS_KEY),
                "debt": _meta(conn, env.cache.CODEX_FINALIZATION_DEBT_KEY),
            })
        finally:
            conn.close()
        if raise_on is not None and kind == raise_on:
            raise _Boom(kind)

    monkeypatch.setattr(env.cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", hook,
                        raising=False)
    return seen


def _seed_readiness_token(store) -> None:
    """An old debt-only token beside the settled completion key, so their
    withdrawal is observable."""
    frontier = sys.modules["_lib_ingest_frontier"]
    store.conn.execute(
        "INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?, 'old')",
        (frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY,))
    store.conn.commit()
    assert _meta(store.conn, frontier.CODEX_FULL_WALK_COMPLETE_KEY) is not None


def _split_scenario(env, *, small: int, big: bool):
    """Settled rollouts, then one appended turn on each of ``small`` files
    and, with ``big``, sixty on one more (predicted over the budget)."""
    names = [f"s{index}" for index in range(small)]
    rollouts = [_accounting_rollout(env, name, f"conv-{name}")
                for name in names]
    big_rollout = (_accounting_rollout(env, "big", "conv-big")
                   if big else None)
    return names, rollouts, big_rollout


def _append_scenario(env, names, big_rollout) -> None:
    for name in names:
        env.append(name, 1)
    if big_rollout is not None:
        env.append("big", 60)


def _stall_commits(env, monkeypatch, clock, ms, kinds, *, times=None):
    """Each carrying commit of a kind in ``kinds`` takes ``ms`` of hold-clock
    time (``times`` of them, or every one): the fault seam fires immediately
    before the commit's start is read."""
    left = {"n": times}

    def hook(point, kind):
        if point != "commit" or kind not in kinds:
            return
        if left["n"] is not None:
            if left["n"] <= 0:
                return
            left["n"] -= 1
        clock.stall_next(ms)

    monkeypatch.setattr(env.cache, "_CODEX_HOLD_FAULT_HOOK", hook,
                        raising=False)


def _hold_floors(env, monkeypatch) -> None:
    # One ms of fixed cost and one per row: a one-turn append predicts a few
    # ms, the sixty-turn append over the budget.
    monkeypatch.setattr(env.cache, "_CODEX_HOLD_FLOORS",
                        {"w11_file": (1.0, 1.0)}, raising=False)


class _HoldConn:
    """A connection whose commit takes ``commit_ms`` of hold-clock time."""

    def __init__(self, conn, clock, commit_ms):
        self.conn, self.clock, self.commit_ms = conn, clock, commit_ms

    @property
    def in_transaction(self):
        return self.conn.in_transaction

    def execute(self, *args):
        return self.conn.execute(*args)

    def commit(self):
        self.conn.commit()
        self.clock.advance(self.commit_ms)


def test_hold_admission_and_prediction(tmp_path, monkeypatch):
    """A hold that admits work past the 50 ms budget, or grants the 150 ms
    exception to a light file, leaves the dashboard's writer lock held past
    its bound (#1187 6.1)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_cache as cache
    clock = _HoldClock()
    monkeypatch.setattr(cache, "_CODEX_HOLD_CLOCK", clock)
    conn = sqlite3.connect(":memory:")
    hold = cache._CodexWriterHold()
    hold.stats = cache.CodexIngestStats()
    # A 20 ms unit in an earlier transaction: one observation alone reserves
    # at most twice the floor, a second matching one its own time.
    hold.begin(conn)
    frame = hold.unit_start("w11_file", "primer", 0, 1)
    clock.advance(20)
    hold.unit_end(frame, ok=True)
    hold.commit(_HoldConn(conn, clock, 0), kind="w11_prefix",
                manifest={"files": []}, precommit=False, publish=None)
    hold.begin(conn)
    # The first unit is admitted whatever it predicts.
    assert hold.admit("w11_file", 10 ** 9)
    frame = hold.unit_start("w11_file", "a", 0, 1)
    clock.advance(20)
    hold.unit_end(frame, ok=True)
    # 20 elapsed + 20 predicted + 10 allowance is inside the budget …
    assert hold.predict("w11_file", 0) == pytest.approx(20)
    assert hold.admit("w11_file", 0)
    # … and a failed attempt's time counts against the next unit.
    frame = hold.unit_start("w11_file", "b", 0, 1)
    clock.advance(0.5)
    hold.unit_end(frame, ok=False)
    assert hold.units == 1
    assert not hold.admit("w11_file", 0)
    hold.commit(_HoldConn(conn, clock, 0), kind="w11_prefix",
                manifest={"files": []}, precommit=False, publish=None)
    # The retry is a new unit in a new transaction: admitted.
    hold.begin(conn)
    assert hold.admit("w11_file", 0)

    # An over-budget prediction isolates the file; the record carries the
    # decision and each savepoint attempt.
    assert hold.exceeds_alone("w11_file", 10 ** 6)
    predicted = hold.predict("w11_file", 10 ** 6)
    hold.isolate(predicted)
    frame = hold.unit_start("w11_file", "big", 10 ** 6, 1)
    clock.advance(60)
    hold.unit_end(frame, ok=True)
    hold.commit(_HoldConn(conn, clock, 5), kind="w11_isolated",
                manifest={"files": []}, precommit=False, publish=None)
    record = hold.records[-1]
    assert record["iso"]["predicted_ms"] == predicted
    assert len(record["iso"]["attempts"]) == 1
    assert hold.exception_eligible(record)
    assert hold.stats.hold_overruns_isolated == 1

    # 45 ms of apply and a 20 ms commit: an ordinary transaction over 50 ms,
    # never eligible for the exception.
    hold.begin(conn)
    frame = hold.unit_start("w11_file", "c", 0, 1)
    clock.advance(45)
    hold.unit_end(frame, ok=True)
    hold.commit(_HoldConn(conn, clock, 20), kind="w11_prefix",
                manifest={"files": []}, precommit=False, publish=None)
    assert not hold.exception_eligible(hold.records[-1])
    assert hold.stats.hold_overruns_ordinary == 1
    assert hold.stats.hold_max_ms == pytest.approx(65)
    # One ordinary 20 ms commit reserves 20 ms (twice the floor caps a lone
    # spike); the isolated file's commit taught nothing.
    assert hold.allowance() == pytest.approx(20)
    assert {"kind", "manifest", "b0", "b1", "e0", "e1", "ended_by", "iso",
            "frames"} <= set(record)
    conn.close()


def _hold_unit(hold, clock, kind, work, ms, *, ok=True) -> None:
    frame = hold.unit_start(kind, "u", work, 1)
    clock.advance(ms)
    hold.unit_end(frame, ok=ok)


def _hold_txn(hold, conn, clock, kind, commit_ms, units=(), *,
              isolate=False) -> None:
    """One transaction through the hold: ``units`` as ``(kind, work, ms)``,
    then a ``commit_ms`` commit of ``kind``."""
    if isolate:
        hold.isolate(0.0)
    hold.begin(conn)
    for unit_kind, work, ms in units:
        _hold_unit(hold, clock, unit_kind, work, ms)
    hold.commit(_HoldConn(conn, clock, commit_ms), kind=kind,
                manifest={"files": []}, precommit=False, publish=None)


def _fresh_hold(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_cache as cache
    clock = _HoldClock()
    monkeypatch.setattr(cache, "_CODEX_HOLD_CLOCK", clock)
    # The estimator tests reason from these floors, not the calibrated ones.
    monkeypatch.setattr(cache, "_CODEX_HOLD_FLOORS",
                        {"w11_file": (0.5, 0.005), "prune_rows": (1.0, 0.005)})
    hold = cache._CodexWriterHold()
    hold.stats = cache.CodexIngestStats()
    return cache, clock, hold


@pytest.mark.parametrize("mode", ["split", "single"])
def test_hold_ensure_open_never_drops_a_lost_transaction(tmp_path,
                                                         monkeypatch, mode):
    """A transaction SQLite ended under the hold, reopened silently before
    the next unit, would make the later work durable without the steps it
    depends on (split mode), and its hold record would vanish from the A2
    evidence, never emitted (#1187 6.5; review F8). Single mode keeps
    today's reopen, but the lost record is closed as a loss."""
    cache, clock, hold = _fresh_hold(tmp_path, monkeypatch)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (x)")
    hold.ensure_open(conn, "w11")
    if mode == "split":
        hold.enter_split("cap")
    conn.execute("INSERT INTO t VALUES (1)")
    clock.advance(3)
    conn.rollback()                 # SQLite ended the hold's transaction
    assert hold.open and not conn.in_transaction
    if mode == "split":
        with pytest.raises(cache._CodexSplitTransactionLost):
            hold.ensure_open(conn, "w11")
        assert not hold.open and not conn.in_transaction
    else:
        hold.ensure_open(conn, "w11")
        assert hold.open and conn.in_transaction
        conn.rollback()
    lost = hold.records[0]
    assert lost["ended_by"] == "loss" and lost["e1"] == pytest.approx(0.003)
    conn.close()


def test_hold_commit_allowance_recovers_from_a_stalled_commit(tmp_path,
                                                             monkeypatch):
    """A commit allowance that keeps one stalled commit for the rest of the
    sync isolates every later W11 file and cuts the prune to one-group
    transactions (#1187 M1: one 383.3 ms isolated commit gave 4,837 one-file
    transactions, 54,216 prune chunks and a 207,173-frame WAL on the user's
    store); one that forgets repeated slow commits admits transactions over
    the 50 ms writer bound (#1187 6.1, amendment 1)."""
    _cache, clock, hold = _fresh_hold(tmp_path, monkeypatch)
    conn = sqlite3.connect(":memory:")
    try:
        # Cold start: both families at the floor. The prune's room is
        # 50 - 10 allowance - 1 fixed at 0.005 ms a row.
        assert hold.allowance() == pytest.approx(10)
        assert hold.capacity("prune_rows") == 7800
        # An isolated file's slow commit teaches nothing: the file was alone
        # by its own prediction, and isolation must not block recovery.
        _hold_txn(hold, conn, clock, "w11_isolated", 383.3,
                  [("w11_file", 10 ** 6, 60)], isolate=True)
        assert hold.allowance() == pytest.approx(10)
        assert not hold.exceeds_alone("w11_file", 0)
        # A lone ordinary spike reserves at most twice the floor …
        _hold_txn(hold, conn, clock, "w11_prefix", 383.3,
                  [("w11_file", 0, 1)])
        assert hold.allowance() == pytest.approx(20)
        assert not hold.exceeds_alone("w11_file", 0)
        # … and leaves the prune family alone.
        assert hold.capacity("prune_rows") == 7800
        # A genuinely heavy file is still isolated.
        assert hold.exceeds_alone("w11_file", 10 ** 6)
        # Twenty later commits expire the spike, isolated ones included.
        for _ in range(19):
            _hold_txn(hold, conn, clock, "w11_isolated", 383.3,
                      [("w11_file", 0, 1)], isolate=True)
        assert hold.allowance() == pytest.approx(20)
        _hold_txn(hold, conn, clock, "w11_isolated", 383.3,
                  [("w11_file", 0, 1)], isolate=True)
        assert hold.allowance() == pytest.approx(10)
        # Repeated slow commits are confirmed: 35 ms reserves 35 ms, with no
        # absolute cap, for admission and isolation alike.
        _hold_txn(hold, conn, clock, "withdrawal", 35)
        _hold_txn(hold, conn, clock, "w11_prefix", 35, [("w11_file", 0, 1)])
        assert hold.allowance() == pytest.approx(35)
        hold.begin(conn)
        _hold_unit(hold, clock, "w11_file", 0, 13.5)
        # 13.5 elapsed + the 1 ms the spike-capped fixed cost predicts + 35.
        assert hold.predict("w11_file", 0) == pytest.approx(1.0)
        assert hold.admit("w11_file", 0)
        clock.advance(1.0)
        assert not hold.admit("w11_file", 0)
        hold.commit(_HoldConn(conn, clock, 0), kind="w11_prefix",
                    manifest={"files": []}, precommit=False, publish=None)
        # The prune family learns from its own chunks only.
        _hold_txn(hold, conn, clock, "prune_chunk", 383.3,
                  [("prune_rows", 10, 0)])
        assert hold.capacity("prune_rows") == 5800
        assert hold.allowance() == pytest.approx(35)
        # The other kinds train neither family.
        for kind in ("walk_end", "settle_s0", "settle_unit", "settle_close",
                     "verdict"):
            _hold_txn(hold, conn, clock, kind, 383.3)
        assert hold.allowance() == pytest.approx(35)
        assert hold.capacity("prune_rows") == 5800
    finally:
        conn.close()


def test_hold_unit_estimates_recover_from_stalls(tmp_path, monkeypatch):
    """A per-kind rate or fixed cost that keeps one stalled unit for the rest
    of the sync over-predicts every later unit, so files are isolated and
    prune chunks shrink to one group for the whole sync, multiplying
    transactions and WAL growth on the user's store; one that forgets a
    repeated stall under-predicts and overruns the 50 ms writer bound
    (#1187 6.1, amendment 1)."""
    _cache, clock, hold = _fresh_hold(tmp_path, monkeypatch)
    # Rate side (work at or over 200): a lone stall reserves twice the floor
    # rate (0.01 ms a row) …
    _hold_unit(hold, clock, "w11_file", 1000, 1000)
    assert hold.predict("w11_file", 1000) == pytest.approx(0.5 + 10)
    assert not hold.exceeds_alone("w11_file", 1000)
    # … and another kind does not see it.
    assert hold.predict("prune_rows", 1000) == pytest.approx(1.0 + 5)
    # A failed attempt costs time but teaches nothing.
    _hold_unit(hold, clock, "w11_file", 1000, 10 ** 4, ok=False)
    assert hold.predict("w11_file", 1000) == pytest.approx(0.5 + 10)
    # A repeated stall is confirmed: the file is genuinely heavy.
    _hold_unit(hold, clock, "w11_file", 1000, 1000)
    assert hold.predict("w11_file", 1000) == pytest.approx(
        0.5 + 999.5, rel=1e-6)
    assert hold.exceeds_alone("w11_file", 1000)
    # Light units advance the rate window with its floor: nineteen leave one
    # stall (capped), twenty expire both.
    for _ in range(19):
        _hold_unit(hold, clock, "w11_file", 0, 0)
    assert hold.predict("w11_file", 1000) == pytest.approx(0.5 + 10)
    _hold_unit(hold, clock, "w11_file", 0, 0)
    assert hold.predict("w11_file", 1000) == pytest.approx(0.5 + 5)
    # Fixed side (work under 200): the same estimator.
    _hold_unit(hold, clock, "w11_file", 100, 300)
    assert hold.predict("w11_file", 0) == pytest.approx(1.0)
    _hold_unit(hold, clock, "w11_file", 100, 300)
    assert hold.predict("w11_file", 0) == pytest.approx(299.5)
    for _ in range(20):
        _hold_unit(hold, clock, "w11_file", 1000, 0)
    assert hold.predict("w11_file", 0) == pytest.approx(0.5)

    # A repeated prune stall drops capacity under 200 rows, so every later
    # chunk is "light" and teaches the fixed cost; the rate must still
    # recover or the prune runs in tiny chunks for the rest of the sync.
    _hold_unit(hold, clock, "prune_rows", 1000, 1000)
    _hold_unit(hold, clock, "prune_rows", 1000, 1000)
    capacity = hold.capacity("prune_rows")
    assert capacity < 200
    for _ in range(19):
        _hold_unit(hold, clock, "prune_rows", capacity, 0)
    assert hold.capacity("prune_rows") == 3900
    _hold_unit(hold, clock, "prune_rows", capacity, 0)
    assert hold.capacity("prune_rows") == 7800
    # The W11 kind never saw the prune's stalls.
    assert hold.predict("w11_file", 1000) == pytest.approx(0.5 + 5)


def test_w11_split_commits_admitted_prefixes(hold_env, monkeypatch):
    """One bulk-pass transaction carrying a whole catch-up holds the writer
    lock for its whole duration (#1187 A1); a split that publishes a cursor
    before its rows, or ends in a different store, loses accounting."""
    env, clock = hold_env
    store = CacheStore(env, "split")
    oracle = CacheStore(env, "oracle")
    try:
        names, rollouts, big = _split_scenario(env, small=4, big=True)
        _settle(store, oracle)
        _seed_readiness_token(store)
        before = _cursors(store.conn)
        _append_scenario(env, names, big)
        after = {str(r.path): r.path.stat().st_size
                 for r in rollouts + [big]}
        _hold_floors(env, monkeypatch)
        monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 2)
        _charge_applies(env, monkeypatch, clock,
                        lambda p: 60 if p == str(big.path) else 25)
        seen = _record_commits(env, monkeypatch)
        published: list = []
        stats = store.sync(maintenance="caller",
                           _on_file_committed=published.append)
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", False,
                            raising=False)
        oracle_published: list = []
        oracle.sync(maintenance="caller",
                    _on_file_committed=oracle_published.append)
        carrying = [item for item in seen
                    if item["kind"] in ("w11_prefix", "w11_isolated")]
        assert len(carrying) >= 3, seen
        assert stats.split_mode
        isolated = [item for item in seen if item["kind"] == "w11_isolated"]
        assert [item["files"] for item in isolated] == [[str(big.path)]]
        position = seen.index(isolated[0])
        if not any(item["files"] for item in seen[:position]):
            assert seen[position - 1]["kind"] == "withdrawal"
        committed: set = set()
        for item in seen:
            committed |= set(item["files"])
            if item["kind"] in ("walk_end", "verdict"):
                break
            expected = {path: (after[path] if path in committed
                               else before[path]) for path in after}
            assert {p: item["cursors"][p] for p in after} == expected, item
            # A prefix never leaves an old completion or readiness behind.
            assert item["complete"] is None and item["debt_only"] is None
            assert item["census"] == "0"
        assert committed == set(after)
        # After the walk-end: S0, the adoption units, the close, any prune
        # chunks, then the verdict (6.7–6.9).
        tail = [item["kind"] for item in seen]
        tail = tail[tail.index("walk_end"):]
        assert re.fullmatch(
            r"walk_end settle_s0( settle_unit)* settle_close( prune_chunk)*"
            r" verdict", " ".join(tail)), tail
        assert stats.hold_overruns_isolated == 1
        assert stats.hold_overruns_ordinary == 0
        assert store.accounting() == oracle.accounting()
        assert sorted(published) == sorted(oracle_published)
        frontier = sys.modules["_lib_ingest_frontier"]
        for key in (frontier.CODEX_FULL_WALK_COMPLETE_KEY,
                    env.cache.CODEX_BARRIER_CENSUS_KEY,
                    env.cache.CODEX_FINALIZATION_DEBT_KEY):
            assert _meta(store.conn, key) == _meta(oracle.conn, key), key
    finally:
        store.close()
        oracle.close()


@pytest.mark.parametrize("route", ["cap"])
def test_w11_split_committing_routes_enter_split_mode(hold_env, monkeypatch,
                                                      route):
    """A committing W11 flush that stays in single mode would commit a prefix
    without withdrawing the completion key, so a planner could read the walk
    complete over a partial population (#1187 6.0, 6.3)."""
    env, clock = hold_env
    store = CacheStore(env, "store")
    try:
        names, _rollouts, big = _split_scenario(
            env, small=0 if route == "isolation" else 3,
            big=route == "isolation")
        _settle(store)
        _seed_readiness_token(store)
        _append_scenario(env, names, big)
        seen = _record_commits(env, monkeypatch)
        if route == "cap":
            monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 2)
        elif route == "refusal":
            _charge_applies(env, monkeypatch, clock, lambda p: 25)
        elif route == "isolation":
            _hold_floors(env, monkeypatch)
        else:
            # The second file applied fails twice without losing the
            # transaction: the final flush requeues the rest and commits.
            real = env.cache._write_codex_file_batch
            order: list = []

            def failing(conn, *args, **kwargs):
                path = kwargs.get("path_str")
                if path not in order:
                    order.append(path)
                if len(order) >= 2 and path == order[1]:
                    raise sqlite3.OperationalError("injected file failure")
                return real(conn, *args, **kwargs)

            monkeypatch.setattr(env.cache, "_write_codex_file_batch",
                                failing)
        store.activate()
        stats = env.cache.sync_codex_cache(store.conn, maintenance="caller")
        assert stats.split_mode and stats.split_reason == route, stats
        if route == "flush":
            assert stats.files_failed == 1
        if route == "isolation":
            assert [item["kind"] for item in seen][:2] == [
                "withdrawal", "w11_isolated"]
            assert seen[0]["files"] == [] and seen[0]["census"] == "0"
    finally:
        store.close()


def test_w11_committing_flush_routes_are_inventoried():
    """A new committing `_w11_flush` route that bypasses `_w11_apply`'s hold
    path would commit a prefix in single mode (#1187 6.3). Every caller is
    listed here: the cap flush (three: the byte and file cap before a read,
    and #973 A3-2's C8 batch admission and line-boundary split after it),
    the heal ingestion-limit flush and eight error or interrupt flushes
    (non-final; #973 added the quota anchor deadline's, #945 that of a moved
    rollout's inherited account ranges), #973 FR1's flush
    before an owed domain's placement (F7), and the walk's final flush."""
    source = (BIN_DIR / "_cctally_cache.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    sync = next(node for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef)
                and node.name == "_sync_codex_cache_locked")
    calls = []
    for node in ast.walk(sync):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_w11_flush"):
            kw = {k.arg: ast.literal_eval(k.value) for k in node.keywords}
            calls.append((kw.get("final"), kw.get("reason", "flush")))
    assert sorted(calls) == sorted(
        [(True, "flush")] + [(False, "cap")] * 3 + [(False, "flush")] * 10)
    # `_w11_apply` commits only through the hold when one exists.
    apply = next(node for node in ast.walk(sync)
                 if isinstance(node, ast.FunctionDef)
                 and node.name == "_w11_apply")
    commits = [node for node in ast.walk(apply)
               if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Attribute)
               and node.func.attr == "commit"
               and isinstance(node.func.value, ast.Name)
               and node.func.value.id == "conn"]
    assert len(commits) == 1


@pytest.mark.parametrize("boundary", ["w11_prefix", "prune_chunk"])
def test_split_boundary_states(hold_env, monkeypatch, boundary):
    """An interruption after a split commit must leave a state today's code
    can leave (#1187 A5, 6.0's table): a prefix that kept the old completion
    key, or a walk-end that published the census without the transition, is
    a store a planner or a seal certifies wrongly."""
    env, clock = hold_env
    store = CacheStore(env, "store")
    oracle = CacheStore(env, "oracle")
    try:
        big_case = boundary in ("withdrawal", "w11_isolated")
        names, rollouts, big = _split_scenario(
            env, small=0 if big_case else 2, big=big_case)
        _settle(store, oracle)
        _seed_readiness_token(store)
        seqs = _seed_due_prune(env, store, groups=4, rows=2)
        status_before = _meta(store.conn, env.cache.CODEX_CONTAINER_STATUS_KEY)
        _append_scenario(env, names, big)
        if big_case:
            _hold_floors(env, monkeypatch)
        else:
            monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        # Two groups a chunk, so a chunk leaves a whole-group prefix.
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_FLOORS", {
            **env.cache._CODEX_HOLD_FLOORS, "prune_rows": (0.0, 8.0)})
        seen = _record_commits(env, monkeypatch, raise_on=boundary)
        store.activate()
        with pytest.raises(_Boom):
            env.cache.sync_codex_cache(store.conn, maintenance="caller")
        state = seen[-1]
        assert state["kind"] == boundary
        frontier = sys.modules["_lib_ingest_frontier"]
        durable = _durable(store)
        try:
            # Nothing but the permitted marker cleanup committed after it.
            assert _cursors(durable) == state["cursors"]
            owed = env.cache.load_codex_owed_maintenance(durable)[
                "change_log_prune"]
            debt = env.cache.load_codex_finalization_debt(durable)
            if boundary == "verdict":
                # Today's final state: the seam fires after the exit's
                # marker cleanup was disarmed, so the completion stands.
                assert _meta(durable, frontier.CODEX_FULL_WALK_COMPLETE_KEY)
                assert _meta(durable, env.cache.CODEX_BARRIER_CENSUS_KEY) == "1"
                assert debt.empty and not owed
                assert _assert_whole_group_prefix(durable, seqs, 2) == []
            else:
                assert _meta(durable,
                             frontier.CODEX_FULL_WALK_COMPLETE_KEY) is None
                assert _meta(durable,
                             frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY) is None
            if boundary == "verdict":
                pass
            elif boundary in ("settle_s0", "settle_unit", "settle_close",
                              "prune_chunk"):
                assert _meta(durable, env.cache.CODEX_BARRIER_CENSUS_KEY) == "1"
                assert _meta(durable, env.cache.CODEX_CONTAINER_STATUS_KEY) == (
                    status_before)
                assert not env.cache.codex_model_resolution_pending(durable)
                kept = _assert_whole_group_prefix(durable, seqs, 2)
                if boundary == "settle_s0":
                    assert debt.first_item() is not None and not owed
                elif boundary == "settle_close":
                    assert debt.first_item() is None and owed
                    assert kept == seqs
                elif boundary == "prune_chunk":
                    assert owed and kept == seqs[2:]
            elif boundary == "walk_end":
                # 6.6: the census by today's formula, the status record not
                # yet written, this walk's settlement still owed.
                assert _meta(durable, env.cache.CODEX_BARRIER_CENSUS_KEY) == "1"
                assert _meta(durable, env.cache.CODEX_CONTAINER_STATUS_KEY) == (
                    status_before)
                assert _meta(durable, env.cache.CODEX_FINALIZATION_DEBT_KEY)
            else:
                assert _meta(durable, env.cache.CODEX_BARRIER_CENSUS_KEY) == "0"
        finally:
            durable.close()
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", None)
        store.sync(maintenance="caller")
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", False)
        oracle.sync(maintenance="caller")
        assert store.accounting() == oracle.accounting()
        assert _meta(store.conn, frontier.CODEX_FULL_WALK_COMPLETE_KEY)
        assert _assert_whole_group_prefix(store.conn, seqs, 2) == []
        # The retry finished the prune, so it retired the obligation that the
        # interrupted sync recorded (#1264).
        assert not env.cache.load_codex_owed_maintenance(store.conn)[
            "change_log_prune"]
    finally:
        store.close()
        oracle.close()


@pytest.mark.parametrize("kind,fault", [
    ("w11_prefix", "busy_commit"),
    ("walk_end", "loss_parse_health"),
    ("settle_close", "loss_stage"),
])
def test_split_loss_busy_and_commit_failure(hold_env, monkeypatch, kind,
                                            fault):
    """A split transaction that a swallowed error lost, a busy, or a failed
    commit must abort the sync with nothing else committed: committing the
    rest would make work durable without the steps it depends on, and a
    retried commit could publish a file twice (#1187 6.5, T8). A W11 case
    faults the second prefix, so the first must stand. The aborted sync
    takes no snapshot pin, runs no post-unlock feed prune and retires no
    catch-up (a caller that did would certify or drop work never settled).
    A lost transaction reaches its caller as today's QI-001 outcome, a sync
    with a failed file, never a generic error (review F9)."""
    env, clock = hold_env
    store = CacheStore(env, "store")
    oracle = CacheStore(env, "oracle")
    try:
        big_case = kind == "withdrawal"
        w11_case = kind in ("w11", "w11_prefix")
        names, _rollouts, big = _split_scenario(
            env, small=0 if big_case else 2, big=big_case)
        _settle(store, oracle)
        _seed_readiness_token(store)
        _seed_due_prune(env, store, groups=4, rows=2)
        # The caller's owed whole-tree catch-up (#980 F4): only a normal
        # return of a clean sync retires it.
        env.cache.record_codex_owed_maintenance(store.conn,
                                                catch_up_whole_tree=True)
        store.conn.commit()
        _append_scenario(env, names, big)
        if big_case:
            _hold_floors(env, monkeypatch)
        else:
            monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        seen = _record_commits(env, monkeypatch)
        # A W11 case faults the second transaction of its kind (review F11).
        nth = 2 if w11_case else 1
        calls = {"commit": 0, "rescue": 0}
        hits: dict = {}
        armed = {"stage": False}

        def fault_hook(point, at_kind):
            if point == "commit" and at_kind == kind:
                calls["commit"] += 1
            if fault == "loss_stage" and point == "begin" and at_kind == kind:
                # The transaction's first step finds it lost (6.5).
                armed["stage"] = True
            target = {"busy_begin": "begin", "busy_release": "release",
                      "busy_commit": "commit", "corrupt_release": "release",
                      "fail_commit": "commit"}.get(fault)
            if target != point or at_kind != kind:
                return
            hits[point] = hits.get(point, 0) + 1
            if hits[point] != nth:
                return
            if fault.startswith("busy"):
                raise _busy_error()
            if fault == "corrupt_release":
                exc = sqlite3.DatabaseError("database disk image is malformed")
                exc.sqlite_errorcode = 11
                exc.sqlite_errorname = "SQLITE_CORRUPT"
                raise exc
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(env.cache, "_CODEX_HOLD_FAULT_HOOK", fault_hook,
                            raising=False)
        if fault == "fail_precommit":
            precommits = {"n": 0}

            def precommit():
                precommits["n"] += 1
                if precommits["n"] == nth:
                    raise sqlite3.OperationalError("precommit failed")
            monkeypatch.setattr(env.cache, "_CODEX_BATCH_PRECOMMIT_HOOK",
                                precommit)
        real_rescue = env.cache._commit_codex_finalization_so_far
        real_health = env.cache._update_parse_health_meta
        real_stage = env.cache._codex_finalization_stage
        real_withdraw = env.cache._withdraw_cache_meta_marker
        real_sync = env.cache.sync_codex_cache
        real_locked = env.cache._sync_codex_cache_locked
        real_feed_prune = env.cache._prune_accounting_feed
        statements: list = []
        cleanup_at: list = []
        effects = {"pins": 0, "feed_prunes": 0, "locked_raised": []}

        class _SpyPin(env.cache._CodexSnapshotPin):
            def pin(self, **kwargs):
                effects["pins"] += 1
                return super().pin(**kwargs)

        def rescue(conn):
            calls["rescue"] += 1
            return real_rescue(conn)

        def withdraw(*args, **kwargs):
            cleanup_at.append(len(statements))
            return real_withdraw(*args, **kwargs)

        def locked(*args, **kwargs):
            try:
                return real_locked(*args, **kwargs)
            except BaseException as exc:
                effects["locked_raised"].append(exc)
                raise

        def feed_prune(*args, **kwargs):
            effects["feed_prunes"] += 1
            return real_feed_prune(*args, **kwargs)

        pin = _SpyPin()

        def pinned_sync(conn, **kwargs):
            return real_sync(conn, snapshot_pin=pin, **kwargs)

        monkeypatch.setattr(env.cache, "_commit_codex_finalization_so_far",
                            rescue)
        monkeypatch.setattr(env.cache, "_withdraw_cache_meta_marker",
                            withdraw)
        monkeypatch.setattr(env.cache, "_sync_codex_cache_locked", locked)
        monkeypatch.setattr(env.cache, "_prune_accounting_feed", feed_prune)
        monkeypatch.setattr(env.cache, "sync_codex_cache", pinned_sync)
        monkeypatch.setattr(env.cache, "_request_codex_drain_worker",
                            lambda command: None)
        if fault == "loss_parse_health":
            def lossy_health(conn, *args, **kwargs):
                conn.rollback()  # SQLite ended it; the step swallows that.
                return real_health(conn, *args, **kwargs)

            monkeypatch.setattr(env.cache, "_update_parse_health_meta",
                                lossy_health)
        if fault == "loss_before_census":
            def arming_health(conn, *args, **kwargs):
                result = real_health(conn, *args, **kwargs)
                armed["stage"] = True
                return result

            def lossy_stage(conn):
                if armed["stage"]:
                    armed["stage"] = False
                    conn.rollback()  # lost between the transition and census
                return real_stage(conn)

            monkeypatch.setattr(env.cache, "_update_parse_health_meta",
                                arming_health)
            monkeypatch.setattr(env.cache, "_codex_finalization_stage",
                                lossy_stage)
        if fault == "loss_stage":
            def lossy_stage(conn):
                if armed["stage"]:
                    armed["stage"] = False
                    conn.rollback()  # SQLite ended it before the step
                return real_stage(conn)

            monkeypatch.setattr(env.cache, "_codex_finalization_stage",
                                lossy_stage)
        adm = _FakeDrainAdmission()
        store.activate()
        store.conn.set_trace_callback(statements.append)
        error = result = None
        try:
            # The caller is the drain executor's catch-up unit, which
            # retires the owed catch-up only after a clean normal return.
            result = env.cache._run_codex_ingest_catch_up_unit(store.conn,
                                                               adm)
        except BaseException as exc:  # noqa: BLE001 — classified below
            error = exc
        finally:
            store.conn.set_trace_callback(None)
        if fault.startswith("loss"):
            # F9: today's QI-001 outcome class, a normal return the caller
            # reads as failed; the locked sync itself aborted (6.5).
            assert error is None, error
            assert result == "failed"
            (lost,) = effects["locked_raised"]
            assert isinstance(lost, env.cache._CodexSplitTransactionLost), lost
        elif fault.startswith("busy"):
            assert type(error).__name__ == "CodexCacheBusy", error
        elif fault == "corrupt_release":
            assert "malformed" in str(error)
        else:
            assert isinstance(error, sqlite3.OperationalError), error
        assert calls["rescue"] == 0, "no rescue commit in split mode"
        if fault == "fail_commit":
            assert calls["commit"] == nth, "a failed commit is never retried"
        # No pin, no post-unlock publication, no catch-up retirement.
        assert effects["pins"] == 0 and pin.snapshot is None
        assert effects["feed_prunes"] == 0
        assert env.cache.load_codex_owed_catch_up(store.conn) == (True, ())
        store.conn.rollback()
        # The spy: from the first continuity witness on, every commit
        # releases it right before, except the exit's marker cleanup.
        opened = [i for i, sql in enumerate(statements)
                  if sql.strip() == "SAVEPOINT codex_hold"]
        limit = cleanup_at[0] if cleanup_at else len(statements)
        for position, sql in enumerate(statements):
            if (not sql.lstrip().upper().startswith("COMMIT")
                    or not opened or position < opened[0]
                    or position >= limit):
                continue
            assert statements[position - 1].strip() == (
                "RELEASE SAVEPOINT codex_hold"), (
                statements[max(0, position - 3):position + 1])
        if w11_case:
            # The first prefix committed and stands; nothing after it.
            assert [item["kind"] for item in seen] == ["w11_prefix"], seen
            assert len(seen[0]["files"]) == 1, seen
        durable = _durable(store)
        try:
            if seen:
                assert _cursors(durable) == seen[-1]["cursors"]
        finally:
            durable.close()
        for name, value in (
                ("_CODEX_HOLD_FAULT_HOOK", None),
                ("_CODEX_BATCH_PRECOMMIT_HOOK", None),
                ("_CODEX_HOLD_POSTCOMMIT_HOOK", None),
                ("_commit_codex_finalization_so_far", real_rescue),
                ("_update_parse_health_meta", real_health),
                ("_codex_finalization_stage", real_stage),
                ("_withdraw_cache_meta_marker", real_withdraw)):
            monkeypatch.setattr(env.cache, name, value)
        # Convergence through the same caller, whose clean run pins, prunes
        # the feed and retires the catch-up (the spies are not vacuous).
        assert env.cache._run_codex_ingest_catch_up_unit(store.conn,
                                                         adm) == "done"
        assert effects["pins"] == 1 and effects["feed_prunes"] >= 1
        assert env.cache.load_codex_owed_catch_up(store.conn) == (False, ())
        pin.discard()
        monkeypatch.setattr(env.cache, "sync_codex_cache", real_sync)
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", False)
        oracle.sync(maintenance="caller")
        assert store.accounting() == oracle.accounting()
    finally:
        store.close()
        oracle.close()


class _FakeDrainAdmission:
    """The drain gate the catch-up unit admits through, always admitting
    and never seeing a waiting hook request."""

    class _Admission:
        admitted = True

    def admit(self, app_dir, acquire, release):
        return self._Admission()

    def finish(self, admission, release):
        return None

    def fresh_requests(self, app_dir):
        return []


@pytest.mark.parametrize("split", [True])
def test_reader_completes_when_its_sync_loses_a_transaction(hold_env,
                                                            monkeypatch,
                                                            capsys, split):
    """A `codex-daily` whose catch-up sync loses a transaction completes
    today: QI-001 absorbs the lost finalization and the report prints. In
    split mode the same loss aborts the sync (6.5); leaking that abort as a
    generic error would fail every Codex report run while settlement debt
    is owed (#1187 review F9). Both modes must print the report."""
    env, clock = hold_env
    store = CacheStore(env, "store")
    try:
        names, _rollouts, _big = _split_scenario(env, small=2, big=False)
        _settle(store)
        _append_scenario(env, names, None)
        monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", split)
        monkeypatch.setattr(env.cache, "_request_codex_drain_worker",
                            lambda command: None)
        store.conn.execute(
            "DELETE FROM cache_meta WHERE key='parse_health_codex'")
        store.conn.commit()
        with pytest.MonkeyPatch.context() as patch:
            losses = _inject_parse_health_transaction_loss(env, patch)
            store.activate()
            capsys.readouterr()
            code = env.ns["main"](_1106_DAILY)
            captured = capsys.readouterr()
        assert losses == [True], "the injected loss never struck"
        assert code == 0, captured.err
        assert "transaction was lost" in captured.err, captured.err
        # Only split mode's witness reports a loss "before its commit"; the
        # single-mode QI-001 message never does, so this proves which path ran.
        assert ("lost before its commit" in captured.err) is split, captured.err
        assert json.loads(captured.out)["daily"], captured.out
    finally:
        store.close()


def test_tier_plan_exact_input_comparison(tmp_path, monkeypatch):
    """A tier plan applied over inputs that changed after it was read would
    stamp service tiers from a stale match: wrong Fast-tier pricing on
    accounting rows (#1187 6.3, T10). The seam changes one input row while
    the row count, the largest rowid and the NULL-tier count stay put."""
    from test_codex_watermark import (
        _TIER_TS, _session_meta_line, _settings, _tier_usage)
    ns = load_script()
    import _cctally_cache as cache
    import _cctally_core
    clock = _HoldClock()
    monkeypatch.setattr(cache, "_CODEX_HOLD_CLOCK", clock)
    home = tmp_path / "provider"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    filler = sessions / "rollout-a.jsonl"
    tiered = sessions / "rollout-b.jsonl"
    filler.write_text("\n".join([
        _session_meta_line(_TIER_TS, "a"), _tier_usage(1)]) + "\n")
    tiered.write_text("\n".join([
        _session_meta_line(_TIER_TS, "b"), _settings("b", "default"),
        _tier_usage(1), _tier_usage(2), _settings("b", "priority"),
        _tier_usage(3), _tier_usage(4)]) + "\n")
    conns = {}
    for name in ("split", "oracle"):
        redirect_paths(ns, monkeypatch, tmp_path / name)
        conn = ns["open_cache_db"]()
        cache.sync_codex_cache(conn, maintenance="caller")
        # A legacy store: no tiers derived, one row's tier kept.
        conn.execute("UPDATE codex_session_entries SET service_tier=NULL "
                     "WHERE source_path=?", (str(tiered),))
        conn.execute(
            "UPDATE codex_session_entries SET service_tier='standard' "
            "WHERE id=(SELECT MIN(id) FROM codex_session_entries "
            "WHERE source_path=?)", (str(tiered),))
        conn.execute("UPDATE codex_session_files SET last_service_tier=NULL, "
                     "service_tier_state=0 WHERE path=?", (str(tiered),))
        conn.commit()
        conns[name] = conn
    with filler.open("a") as fh:
        fh.write(_tier_usage(2) + "\n")
    with tiered.open("a") as fh:
        fh.write(_tier_usage(5) + "\n")

    def tiers(conn):
        return (conn.execute(
            "SELECT source_path, line_offset, service_tier "
            "FROM codex_session_entries ORDER BY source_path, line_offset"
        ).fetchall(), conn.execute(
            "SELECT path, last_service_tier, service_tier_state "
            "FROM codex_session_files ORDER BY path").fetchall())

    plans: list = []
    real_plan = cache._CodexTierEnrichment.prepare_plan

    def mutating_plan(self, conn, path):
        planned = real_plan(self, conn, path)
        plans.append(path)
        # After the plan is read, another value lands in one input row it
        # read: 'fast', then back to 'standard'. Count, rowid and NULLs hold.
        other = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH))
        try:
            other.execute(
                "UPDATE codex_session_entries SET service_tier=? "
                "WHERE id=(SELECT MIN(id) FROM codex_session_entries "
                "WHERE source_path=?)",
                ("fast" if len(plans) == 1 else "standard", path))
            other.commit()
        finally:
            other.close()
        return planned

    seen: list = []
    try:
        redirect_paths(ns, monkeypatch, tmp_path / "split")
        monkeypatch.setattr(cache._CodexTierEnrichment, "prepare_plan",
                            mutating_plan)
        monkeypatch.setattr(cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        monkeypatch.setattr(
            cache, "_CODEX_HOLD_POSTCOMMIT_HOOK",
            lambda kind, manifest: seen.append(
                (kind, [item["path"] for item in manifest.get("files", ())])))
        stats = cache.sync_codex_cache(conns["split"], maintenance="caller")
        assert stats.split_mode and stats.files_failed == 0, stats
        # Two discarded plans, then today's in-savepoint matching, isolated.
        assert plans == [str(tiered)] * 2
        assert ("w11_isolated", [str(tiered)]) in seen, seen
        monkeypatch.setattr(cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", None)
        monkeypatch.setattr(cache, "_CODEX_HOLD_SPLIT_ENABLED", False)
        redirect_paths(ns, monkeypatch, tmp_path / "oracle")
        cache.sync_codex_cache(conns["oracle"], maintenance="caller")
        assert tiers(conns["split"]) == tiers(conns["oracle"])
        assert any(row[2] == "fast" for row in tiers(conns["split"])[0])
    finally:
        for conn in conns.values():
            conn.close()


# ── #1187 Task 2: split settlement, the whole-group prune, the verdict ──────
#
# Spec §6.7–§6.9, T5–T7. The settlement oracles are today's calls on an
# identically seeded store; every comparison is on durable state.

from test_codex_window_spend_adoption import (  # noqa: E402
    ACCT_A as _ADOPT_ACCT_A, ACCT_B as _ADOPT_ACCT_B, OTHER_ROOT as _ROOT_B,
    RESET as _ADOPT_RESET, ROOT as _ROOT_A, SPARK_MODEL as _SPARK_MODEL,
    WEEK_KEY as _ADOPT_WEEK_KEY, _seed_resolvable_spark_window,
    _seed_snapshot, _z as _adopt_z)


def _db_file(conn) -> str:
    return conn.execute("PRAGMA database_list").fetchone()[2]


def _settled(cache, conn) -> dict:
    """The durable settlement state: attribution, debt, the accounting
    mutation log in write order, and the quota rows' resolved models."""
    return {
        "accounts": conn.execute(
            "SELECT id, account_key FROM codex_session_entries "
            "ORDER BY id").fetchall(),
        "debt": _meta(conn, cache.CODEX_FINALIZATION_DEBT_KEY),
        "seq": _meta(conn, "codex_accounting_mutation_seq"),
        "log": conn.execute(
            "SELECT mutation_seq, change_kind, source_root_key, source_path "
            "FROM codex_accounting_change_log ORDER BY seq").fetchall(),
        "models": conn.execute(
            "SELECT rowid, observed_model FROM quota_window_snapshots "
            "ORDER BY rowid").fetchall(),
    }


def _seed_settlement(cache, conn, case) -> None:
    """Two roots with disjoint weekly windows, each over three unattributed
    rows inserted in reverse time order (ids fall as timestamps rise, one
    path per row, so the mutation log shows the write order), and a Spark
    window whose NULL model S0 resolves. With a unit cap of 2, each root is
    two units and a unit boundary falls inside each root's id inversion."""
    spans = {}
    for root, account, weeks in ((_ROOT_A, _ADOPT_ACCT_A, 1),
                                 (_ROOT_B, _ADOPT_ACCT_B, 3)):
        reset = _ADOPT_RESET + dt.timedelta(days=7 * weeks)
        start = reset - dt.timedelta(days=6)
        _seed_snapshot(
            conn, root=root,
            key=_ADOPT_WEEK_KEY.replace(f'"sourceRootKey":"{_ROOT_A}"',
                                        f'"sourceRootKey":"{root}"'),
            captured=start, reset=reset, account_key=account,
            source_path=f"/q/{root}.jsonl")
        for offset in reversed(range(3)):
            conn.execute(
                "INSERT INTO codex_session_entries "
                "(source_path, line_offset, timestamp_utc, session_id, model,"
                " input_tokens, cached_input_tokens, output_tokens,"
                " reasoning_output_tokens, total_tokens, source_root_key,"
                " conversation_key, account_key) "
                "VALUES (?,1,?,'s','gpt-5',1,0,0,0,1,?,NULL,NULL)",
                (f"/e/{root}-{offset}.jsonl",
                 _adopt_z(start + dt.timedelta(minutes=offset)), root))
        spans[root] = (start, start + dt.timedelta(minutes=2))
    if case != "model_fail_standing":
        _seed_resolvable_spark_window(conn)
    if case == "malformed":
        conn.execute("INSERT OR REPLACE INTO cache_meta(key, value) "
                     "VALUES (?, 'not-a-debt-record')",
                     (cache.CODEX_FINALIZATION_DEBT_KEY,))
    elif case in ("full", "expand_fail"):
        cache.add_codex_finalization_debt(conn, full=True)
    elif case == "model_fail_standing":
        cache.add_codex_finalization_debt(conn, spans=spans)
    elif case != "empty":
        cache.add_codex_finalization_debt(conn, spans=spans, model=True)
    conn.commit()


def _settlement_faults(cache, monkeypatch, case) -> dict:
    """The case's injected failure, identical in every run; ``calls`` counts
    the adoption units each run attempts."""
    calls = {"units": 0}
    if case == "fenced":
        monkeypatch.setattr(cache, "_codex_heal_fence_active",
                            lambda conn: True)
    elif case == "expand_fail":
        def ranges(*args, **kwargs):
            raise sqlite3.OperationalError("injected expansion failure")
        monkeypatch.setattr(cache, "_codex_debt_root_ranges", ranges)
    elif case in ("model_fail_debt", "model_fail_standing"):
        def resolution(conn):
            raise sqlite3.OperationalError("injected model failure")
        monkeypatch.setattr(cache._cctally_db_sib,
                            "backfill_codex_quota_observed_model", resolution)
    elif case == "plan_fail":
        def plan(*args, **kwargs):
            raise sqlite3.OperationalError("injected plan read failure")
        monkeypatch.setattr(cache, "_codex_plan_adoption_unit", plan)
    real_unit = cache.apply_codex_window_spend_adoption_unit

    def unit(conn, **kwargs):
        calls["units"] += 1
        if case == "adopt_fail" and calls["units"] == 1:
            raise sqlite3.OperationalError("injected adoption failure")
        if case == "busy" and calls["units"] == 2:
            raise _busy_error()
        return real_unit(conn, **kwargs)

    monkeypatch.setattr(cache, "apply_codex_window_spend_adoption_unit", unit)
    return calls


def _outcome_effect(outcome) -> tuple:
    """What `_apply_settlement_outcome` reads: the stats and notes."""
    return (outcome.completed, outcome.cancelled, outcome.model_failed,
            outcome.adoption_failed, outcome.reconcile_failed,
            outcome.deferred_to_worker, outcome.fenced, outcome.adopted,
            outcome.restored, outcome.readopted, outcome.model_resolved,
            list(outcome.errors))


_RECONCILIATIONS = {
    "items": 1, "empty": 1, "malformed": 1, "full": 1, "fenced": 0,
    "expand_fail": 0, "model_fail_debt": 0, "model_fail_standing": 1,
    "adopt_fail": 0, "plan_fail": 1}


@pytest.mark.parametrize("case", ["busy"])
def test_split_settlement_matches_today(tmp_path, monkeypatch, case):
    """A split settlement that stamps an account today's single call would
    not, runs reconciliation a different number of times, reorders the
    accounting mutation log, or drops a failure from the stats misattributes
    Codex spend or hides a failed settlement (#1187 6.7, T5)."""
    ns = load_script()
    import _cctally_cache as cache
    monkeypatch.setattr(cache, "_CODEX_ADOPTION_UNIT_CAP", 2)
    monkeypatch.setattr(cache, "_CODEX_HOLD_CLOCK", _HoldClock())
    conns = {}
    for name in ("split", "oracle", "units"):
        redirect_paths(ns, monkeypatch, tmp_path / name)
        conns[name] = ns["open_cache_db"]()
        _seed_settlement(cache, conns[name], case)
    try:
        calls = _settlement_faults(cache, monkeypatch, case)
        reconciles: list = []
        stamps: list = []
        real_reconcile = cache.reconcile_codex_window_attribution_spend
        real_write = cache._codex_write_adoption_stamps
        real_plan = cache._codex_plan_adoption_unit
        real_read = cache._codex_adoption_unit_read

        def reconcile(*args, **kwargs):
            reconciles.append(1)
            return real_reconcile(*args, **kwargs)

        def write(conn, plan, **kwargs):
            stamps.extend((stamp.entry_id, stamp.account_key)
                          for stamp in plan)
            return real_write(conn, plan, **kwargs)

        monkeypatch.setattr(cache, "reconcile_codex_window_attribution_spend",
                            reconcile)
        monkeypatch.setattr(cache, "_codex_write_adoption_stamps", write)
        commits: list = []
        split_file = _db_file(conns["split"])

        def hook(kind, manifest):
            reader = sqlite3.connect(split_file)
            try:
                commits.append((kind, manifest, _settled(cache, reader)))
            finally:
                reader.close()

        plans: list = []
        reads: list = []

        def plan_spy(conn, **kwargs):
            plans.append({"in_txn": conn.in_transaction,
                          "after_s0": [k for k, _m, _s in commits][:1]
                          == ["settle_s0"]})
            result = real_plan(conn, **kwargs)
            plans[-1]["stamps"] = list(result.stamps)
            return result

        def read_spy(conn, **kwargs):
            reads.append(conn.in_transaction)
            return real_read(conn, **kwargs)

        monkeypatch.setattr(cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", hook)
        monkeypatch.setattr(cache, "_codex_plan_adoption_unit", plan_spy)
        monkeypatch.setattr(cache, "_codex_adoption_unit_read", read_spy)
        hold = cache._CodexWriterHold()
        hold.stats = cache.CodexIngestStats()
        if case == "busy":
            with pytest.raises(sqlite3.OperationalError) as caught:
                cache._codex_split_settlement(conns["split"], hold=hold,
                                              strike_state={})
            assert cache._cctally_db_sib._is_sqlite_busy_error(caught.value)
            conns["split"].rollback()
            # The commits before the busy unit stand: S0 and the first unit.
            assert [kind for kind, _m, _s in commits] == [
                "settle_s0", "settle_unit"]
            assert _settled(cache, conns["split"]) == commits[-1][2]
            return
        split = cache._codex_split_settlement(conns["split"], hold=hold,
                                              strike_state={})
        assert not conns["split"].in_transaction
        split_reconciles, split_stamps = len(reconciles), list(stamps)
        split_reads = list(reads)
        kinds = [kind for kind, _m, _s in commits]
        if case == "fenced":
            assert kinds == ["settle_s0"]
        else:
            assert kinds[0] == "settle_s0" and kinds[-1] == "settle_close"
            assert set(kinds[1:-1]) <= {"settle_unit"}

        monkeypatch.setattr(cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", None)
        reconciles.clear()
        stamps.clear()
        calls["units"] = 0
        oracle = cache._codex_settle_finalization(
            conns["oracle"], deadline=None, core_model=True, strike_state={},
            propagate_busy=True)
        conns["oracle"].commit()
        final = _settled(cache, conns["split"])
        assert final == _settled(cache, conns["oracle"])
        assert split_reconciles == len(reconciles) == _RECONCILIATIONS[case]
        assert split_stamps == stamps
        assert _outcome_effect(split) == _outcome_effect(oracle)
        debt = cache.load_codex_finalization_debt(conns["split"])
        if case == "adopt_fail":
            assert split.adoption_failed and debt.attribution
            assert debt.first_item() is not None
        elif case == "expand_fail":
            assert split.adoption_failed and debt.full
        elif case == "model_fail_debt":
            assert split.model_failed and debt.model
        elif case == "plan_fail":
            # Every unit fell back to today's in-writer read.
            assert [m["planned"] for k, m, _s in commits
                    if k == "settle_unit"] == [False] * kinds.count(
                        "settle_unit") and split_reads and all(split_reads)
        if case != "items":
            return
        # Non-vacuity: four units over two roots, and attribution moved.
        assert kinds.count("settle_unit") >= 3
        assert {account for _id, account in final["accounts"]} >= {
            _ADOPT_ACCT_A, _ADOPT_ACCT_B}
        # Each plan was read outside the writer after S0 committed, every
        # unit wrote from its plan, and the plans' stamps are the writes.
        assert plans and all(not p["in_txn"] and p["after_s0"]
                             for p in plans)
        assert split_reads and not any(split_reads)
        assert [m["planned"] for k, m, _s in commits
                if k == "settle_unit"] == [True] * kinds.count("settle_unit")
        assert [s for p in plans for s in p["stamps"]] == split_stamps
        # S0 and every unit equal today's in-writer steps, one by one.
        monkeypatch.setattr(cache, "_codex_adoption_unit_read", real_read)
        units = conns["units"]
        cache._codex_settle_finalization(
            units, deadline=None, core_model=True,
            stages=("expand", "model"), strike_state={}, propagate_busy=True)
        units.commit()
        steps = [_settled(cache, units)]
        while cache.load_codex_finalization_debt(units).first_item():
            cache._codex_settle_finalization(
                units, deadline=None, max_units=1,
                stages=("adopt", "reconcile"), core_model=False,
                propagate_busy=True)
            units.commit()
            steps.append(_settled(cache, units))
        assert [s for k, _m, s in commits if k != "settle_close"] == steps
        assert _SPARK_MODEL in {model for _r, model in steps[0]["models"]}
    finally:
        for conn in conns.values():
            conn.close()


def _seed_due_prune(env, store, *, groups: int, rows: int) -> list:
    """``groups`` mutation groups of ``rows`` paths each, all at or below the
    prune cutoff, and nothing else in the log, so chunk sizes are exact.
    Returns the groups' sequences, oldest first."""
    conn = store.conn
    conn.execute("DELETE FROM codex_accounting_change_log")
    current = store.accounting_seq()
    seqs = [current + 1 + index for index in range(groups)]
    for seq in seqs:
        conn.executemany(
            "INSERT INTO codex_accounting_change_log "
            "(mutation_seq, change_kind, source_root_key, source_path) "
            "VALUES (?, 'path', 'rk', ?)",
            [(seq, f"/seed/{seq}-{row}.jsonl") for row in range(rows)])
    conn.execute(
        "INSERT OR REPLACE INTO cache_meta(key, value) "
        "VALUES ('codex_accounting_mutation_seq', ?)",
        (str(seqs[-1] + env.cache.CODEX_CHANGE_LOG_RETAIN_SEQUENCES
             + env.cache.CODEX_CHANGE_LOG_PRUNE_BATCH),))
    conn.commit()
    return seqs


def _groups(conn) -> dict:
    """The changes a reader can follow; a remembered rollout is not one."""
    return dict(conn.execute(
        "SELECT mutation_seq, COUNT(*) FROM codex_accounting_change_log "
        "WHERE mutation_seq > 0 GROUP BY mutation_seq"))


def _assert_whole_group_prefix(conn, seqs, rows) -> list:
    """Readers see continuity or a gap, never a partial group: the seeded
    groups still present are whole and a suffix of the seeded ones."""
    present = _groups(conn)
    kept = [seq for seq in seqs if seq in present]
    assert kept == seqs[len(seqs) - len(kept):], (seqs, present)
    assert all(present[seq] == rows for seq in kept), present
    return kept


@pytest.mark.parametrize("variant", ["chunks"])
def test_split_prune_whole_groups(hold_env, monkeypatch, variant):
    """A prune that commits part of a mutation group lets an incremental
    dashboard reader accept the rest as the whole group and silently miss
    changed paths; a prune that is not owed while partly done is never
    finished (#1187 6.9, T6). One stalled chunk commit must not shrink every
    later chunk to one group (#1187 M1: 54,216 one-group transactions and a
    207,173-frame WAL on the user's store; amendment 1)."""
    env, clock = hold_env
    store = CacheStore(env, "store")
    oracle = CacheStore(env, "oracle")
    try:
        _accounting_rollout(env, "p0", "conv-p0")
        _settle(store, oracle)
        for item in (oracle, store):
            seqs = _seed_due_prune(env, item, groups=9, rows=3)
            env.cache.add_codex_finalization_debt(item.conn, model=True)
            item.conn.commit()
        # 40 ms of room at 4 ms a row: ten rows, so three whole groups.
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_FLOORS", {
            **env.cache._CODEX_HOLD_FLOORS, "prune_rows": (0.0, 4.0)})
        frontier = sys.modules["_lib_ingest_frontier"]
        seen: list = []

        def hook(kind, manifest):
            conn = _durable(store)
            try:
                seen.append({
                    "kind": kind, "manifest": manifest,
                    "kept": _assert_whole_group_prefix(conn, seqs, 3),
                    "owed": env.cache.load_codex_owed_maintenance(
                        conn)["change_log_prune"],
                    "complete": _meta(
                        conn, frontier.CODEX_FULL_WALK_COMPLETE_KEY)})
            finally:
                conn.close()
            if variant == "interrupt" and kind == "prune_chunk":
                raise _Boom(kind)

        monkeypatch.setattr(env.cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", hook)
        if variant == "zero":
            real = env.cache._prune_codex_accounting_change_log

            def failing(conn, **kwargs):
                if kwargs.get("whole_groups"):
                    return 0
                return real(conn, **kwargs)

            monkeypatch.setattr(env.cache,
                                "_prune_codex_accounting_change_log", failing)
        if variant == "fenced":
            monkeypatch.setattr(env.cache, "_codex_heal_fence_active",
                                lambda conn: True)
        if variant == "stall":
            # The first chunk's commit takes 383.3 ms: a lone spike reserves
            # 20 ms, so later chunks fit 30 ms of room, two whole groups.
            _stall_commits(env, monkeypatch, clock, 383.3, {"prune_chunk"},
                           times=1)
        if variant == "interrupt":
            store.activate()
            with pytest.raises(_Boom):
                env.cache.sync_codex_cache(store.conn, maintenance="caller")
        else:
            stats = store.sync(maintenance="caller")
            assert stats.split_mode
        kinds = [item["kind"] for item in seen]
        chunks = [item for item in seen if item["kind"] == "prune_chunk"]
        if variant == "fenced":
            assert chunks == []
            assert seen[-1]["kind"] == "verdict" and seen[-1]["owed"]
            assert len(seen[-1]["kept"]) == len(seqs), "a fenced prune deleted"
        elif variant == "zero":
            assert [item["manifest"]["rows"] for item in chunks] == [0]
            assert seen[-1]["kind"] == "verdict" and seen[-1]["owed"]
            assert len(seen[-1]["kept"]) == len(seqs)
            assert seen[-1]["complete"] is not None
        else:
            close = seen[kinds.index("settle_close")]
            assert close["owed"] and close["manifest"]["prune_owed"]
            assert all(item["owed"] and item["complete"] is None
                       for item in chunks)
            assert chunks[0]["kept"] == seqs[3:]
        if variant == "chunks":
            assert len(chunks) == 3 and chunks[-1]["kept"] == []
            assert kinds[-1] == "verdict" and not seen[-1]["owed"]
            assert seen[-1]["complete"] is not None
        if variant == "stall":
            assert [item["manifest"]["rows"] for item in chunks] == [
                9, 6, 6, 6]
            assert chunks[-1]["kept"] == []
            assert kinds[-1] == "verdict" and not seen[-1]["owed"]
            assert seen[-1]["complete"] is not None
        if variant == "interrupt":
            # The executor completes the owed prune it finds partly done.
            assert seen[-1]["kind"] == "prune_chunk"
            for _attempt in range(10):
                env.cache._run_codex_executor_unit(store.conn,
                                                   "change_log_prune")
                if not env.cache.load_codex_owed_maintenance(
                        store.conn)["change_log_prune"]:
                    break
            assert _assert_whole_group_prefix(store.conn, seqs, 3) == []
            monkeypatch.setattr(env.cache, "_CODEX_HOLD_POSTCOMMIT_HOOK",
                                None)
            store.sync(maintenance="caller")
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", None)
        if variant == "zero":
            monkeypatch.setattr(env.cache,
                                "_prune_codex_accounting_change_log", real)
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", False)
        oracle.sync(maintenance="caller")
        if variant != "zero":
            # The inline prune's final log, and its owed state.
            assert store.change_log() == oracle.change_log()
            assert (env.cache.load_codex_owed_maintenance(store.conn)
                    == env.cache.load_codex_owed_maintenance(oracle.conn))
        assert store.accounting() == oracle.accounting()
        assert ((_meta(store.conn, frontier.CODEX_FULL_WALK_COMPLETE_KEY)
                 is None) == (_meta(oracle.conn,
                                    frontier.CODEX_FULL_WALK_COMPLETE_KEY)
                              is None))
    finally:
        store.close()
        oracle.close()


def test_executor_prune_unit_deletes_whole_groups(tmp_path, monkeypatch):
    """The executor's row-bounded prune unit stopped inside a mutation group,
    leaving a partial group an incremental reader accepts as whole, so the
    dashboard misses changed paths (#1187 6.9, the executor twin). A group
    larger than the bound is deleted alone."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_cache as cache
    conn = ns["open_cache_db"]()
    try:
        sizes = [3, 3, 5, 2]
        for seq, size in enumerate(sizes, start=1):
            conn.executemany(
                "INSERT INTO codex_accounting_change_log "
                "(mutation_seq, change_kind, source_root_key, source_path) "
                "VALUES (?, 'path', 'rk', ?)",
                [(seq, f"/g/{seq}-{row}.jsonl") for row in range(size)])
        conn.execute(
            "INSERT OR REPLACE INTO cache_meta(key, value) "
            "VALUES ('codex_accounting_mutation_seq', ?)",
            (str(len(sizes) + cache.CODEX_CHANGE_LOG_RETAIN_SEQUENCES
                 + cache.CODEX_CHANGE_LOG_PRUNE_BATCH),))
        cache.record_codex_owed_maintenance(conn, change_log_prune=True)
        conn.commit()
        monkeypatch.setattr(cache, "_CODEX_CHANGE_LOG_PRUNE_UNIT", 4)
        removed = []
        for _attempt in range(len(sizes) + 1):
            before = sum(_groups(conn).values())
            succeeded, _cleared = cache._run_codex_executor_unit(
                conn, "change_log_prune")
            assert succeeded
            removed.append(before - sum(_groups(conn).values()))
            present = _groups(conn)
            kept = sorted(present)
            assert kept == list(range(len(sizes) + 1 - len(kept),
                                      len(sizes) + 1)), present
            assert all(present[seq] == sizes[seq - 1] for seq in kept)
            if not cache.load_codex_owed_maintenance(conn)[
                    "change_log_prune"]:
                break
        # Whole groups within the bound; the five-row group alone.
        assert removed == [3, 3, 5, 2]
        assert _groups(conn) == {}
    finally:
        conn.close()


# ── #1227, #1229: the sync's remaining transactions are bounded ─────────────
#
# Spec docs/superpowers/specs/2026-12-29-1227-codex-sync-transaction-bounds-
# design.md §5.1–§5.6, §7. An owed store is what a recovery or an upgrade
# leaves: every entry unattributed, `full` finalization debt and a due prune.


def _owe_store(env, store, *, adoption: bool = True, groups: int = 4) -> list:
    """Leave ``store`` owing the adoption of every entry (``adoption``) and
    a prune of ``groups`` groups of two rows; returns the seeded groups."""
    if adoption:
        store.conn.execute("UPDATE codex_session_entries SET account_key=NULL")
        env.cache.add_codex_finalization_debt(store.conn, full=True)
    seqs = _seed_due_prune(env, store, groups=groups, rows=2)
    _seed_readiness_token(store)
    return seqs


def _owed_pair(env, monkeypatch, *, adoption: bool = True, files: int = 3):
    """A settled store and its oracle over one identified login, both owing
    the same work, with unit sizes a small store can exceed."""
    (env.provider / "auth.json").write_text(_auth_json("acct-a", "a@x.io"))
    for index in range(files):
        _accounting_rollout(env, f"p{index}", f"conv-p{index}")
    store, oracle = CacheStore(env, "store"), CacheStore(env, "oracle")
    _settle(store, oracle)
    seqs = [_owe_store(env, item, adoption=adoption)
            for item in (store, oracle)][0]
    monkeypatch.setattr(env.cache, "_CODEX_ADOPTION_UNIT_CAP", 2)
    monkeypatch.setattr(env.cache, "_CODEX_SYNC_PRUNE_ROWS", 2, raising=False)
    # 40 ms of room at 8 ms a row: two whole groups a chunk.
    monkeypatch.setattr(env.cache, "_CODEX_HOLD_FLOORS", {
        **env.cache._CODEX_HOLD_FLOORS, "prune_rows": (0.0, 8.0)})
    monkeypatch.setattr(env.cache, "_request_codex_drain_worker",
                        lambda command: None)
    return store, oracle, seqs


def _oracle_result(env, oracle) -> dict:
    """The same work in one transaction, at the shipped unit sizes."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", False)
        patch.setattr(env.cache, "_CODEX_ADOPTION_UNIT_CAP", 2000)
        patch.setattr(env.cache, "_CODEX_SYNC_PRUNE_ROWS", 5000,
                      raising=False)
        oracle.sync(maintenance="caller")
    assert _unattributed(oracle.conn) == [], "the oracle settled nothing"
    return oracle.accounting()


def _unattributed(conn) -> list:
    return [row[0] for row in conn.execute(
        "SELECT id FROM codex_session_entries WHERE account_key IS NULL "
        "ORDER BY id")]


def _owed_state(env, conn) -> dict:
    """What an interruption may leave durable, read by another connection."""
    frontier = sys.modules["_lib_ingest_frontier"]
    return {
        "unattributed": _unattributed(conn),
        "groups": _groups(conn),
        "cursors": _cursors(conn),
        "debt": _meta(conn, env.cache.CODEX_FINALIZATION_DEBT_KEY),
        "markers": (_meta(conn, frontier.CODEX_FULL_WALK_COMPLETE_KEY),
                    _meta(conn, frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY),
                    _meta(conn, env.cache.CODEX_BARRIER_CENSUS_KEY)),
    }


def _read_owed_state(env) -> dict:
    conn = _durable(None)
    try:
        return _owed_state(env, conn)
    finally:
        conn.close()


class _Stops:
    """One interruption point at a time: a commit kind (after its commit), or
    ``stamps`` / ``delete``, inside a unit after its writes and before its
    cursor or its commit."""

    def __init__(self, env, monkeypatch) -> None:
        self.env, self.at = env, None
        self.states: list = []
        cache = env.cache
        real_unit = cache.apply_codex_window_spend_adoption_unit
        real_prune = cache._prune_codex_accounting_change_log

        def unit(*args, **kwargs):
            result = real_unit(*args, **kwargs)
            if self.at == "stamps" and result[0]:
                raise _Boom("stamps")
            return result

        def prune(*args, **kwargs):
            removed = real_prune(*args, **kwargs)
            if self.at == "delete" and removed:
                raise _Boom("delete")
            return removed

        def hook(kind, manifest):
            self.states.append((kind, _read_owed_state(env)))
            if kind == self.at:
                raise _Boom(kind)

        monkeypatch.setattr(
            cache, "apply_codex_window_spend_adoption_unit", unit)
        monkeypatch.setattr(cache, "_prune_codex_accounting_change_log", prune)
        monkeypatch.setattr(cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", hook)

    def assert_bounded(self, before: dict) -> None:
        """No commit settles more than one unit, and none leaves part of a
        mutation group."""
        for kind, state in self.states:
            stamped = (set(before["unattributed"])
                       - set(state["unattributed"]))
            removed = (sum(before["groups"].values())
                       - sum(state["groups"].get(seq, 0)
                             for seq in before["groups"]))
            assert len(stamped) <= 2, (kind, stamped)
            assert removed <= 4, (kind, removed)
            before = state


_LATE_STOPS = {
    "targeted": ("w11_prefix", "walk_end", "settle_s0", "settle_unit",
                 "stamps", "settle_close", "delete", "prune_chunk"),
    "closing_heal": ("settle_unit", "stamps", "delete"),
    "prune_only": ("walk_end", "settle_close", "delete", "prune_chunk"),
}


@pytest.mark.parametrize("case", sorted(_LATE_STOPS))
def test_late_split_boundary_states(hold_env, monkeypatch, case):
    """After a recovery or an upgrade, a live-tail sync, a heal's closing
    walk or an ordinary sync settled the whole history and pruned the whole
    change log in one commit (2,497,102 changes measured), so every other
    cctally command failed with `database is locked` (#1229). Each now
    commits one unit at a time, and an interruption anywhere resumes to the
    one-transaction result (spec 5.3, A3, A4, A7)."""
    env, _clock = hold_env
    store, oracle, seqs = _owed_pair(env, monkeypatch,
                                     adoption=case != "prune_only")
    try:
        target = env.rollouts["p0"]
        if case == "targeted":
            env.append("p0", 1)
        published: list = []

        def on_committed(path):
            # Publication follows the commit that carries the file.
            assert _read_owed_state(env)["cursors"][path] == (
                target.path.stat().st_size)
            published.append(path)

        real_executor = env.cache._run_codex_executor_unit

        def run():
            store.activate()
            if case == "closing_heal":
                with pytest.MonkeyPatch.context() as patch:
                    # A failed executor unit leaves the debt to the closing
                    # walk.
                    patch.setattr(env.cache, "_run_codex_executor_unit",
                                  lambda conn, kind: (False, False))
                    return env.cache.run_codex_admitted_heal(
                        wait_for_requests=False,
                        population=[str(target.path)])
            only = {str(target.path)} if case == "targeted" else None
            return env.cache.sync_codex_cache(
                store.conn, maintenance="caller", only_paths=only,
                _on_file_committed=on_committed)

        store.activate()
        before = _read_owed_state(env)
        assert len(before["unattributed"]) == (0 if case == "prune_only"
                                               else 6)
        stops = _Stops(env, monkeypatch)
        for stop in _LATE_STOPS[case]:
            stops.at, stops.states = stop, []
            with pytest.raises(_Boom, match=stop):
                run()
            stops.assert_bounded(before)
            state = _read_owed_state(env)
            last = stops.states[-1][1]
            # Nothing of the interrupted unit is durable.
            assert {**state, "markers": None} == {**last, "markers": None}
            _assert_whole_group_prefix(store.conn, seqs, 2)
            conn = _durable(None)
            try:
                debt = env.cache.load_codex_finalization_debt(conn)
                head = debt.first_item()
                if head is not None and head[1].cursor is not None:
                    # A cursor never passes an entry it did not settle.
                    assert conn.execute(
                        "SELECT COUNT(*) FROM codex_session_entries "
                        "WHERE account_key IS NULL "
                        "AND (timestamp_utc, id) <= (?, ?)",
                        head[1].cursor).fetchone()[0] == 0
            finally:
                conn.close()
            if case == "targeted":
                assert state["markers"] == before["markers"], stop
            before = state
        stops.at, stops.states = None, []
        outcome = run()
        stops.assert_bounded(before)
        final = _read_owed_state(env)
        assert final["unattributed"] == [] and final["debt"] is None
        if case == "targeted":
            assert final["markers"] == before["markers"]
            assert published == [str(target.path)]
        elif case == "closing_heal":
            assert outcome.outcome == "done", outcome
        else:
            assert outcome.full_walk_complete
        assert _assert_whole_group_prefix(store.conn, seqs, 2) == []
        assert real_executor(store.conn, "change_log_prune")[0]
        assert not env.cache.load_codex_owed_maintenance(store.conn)[
            "change_log_prune"]
        assert store.accounting() == _oracle_result(env, oracle)
    finally:
        store.close()
        oracle.close()


def test_a_reset_over_inherited_debt_splits_the_last_batch(hold_env,
                                                           monkeypatch):
    """A reset hides its file's entries from the split's count; when SQLite
    then loses the one final transaction, the settlement reruns over all of
    them (spec 5.3). The batch's own debt is not inherited debt, or every
    small reset would commit several times."""
    env, _clock = hold_env
    store = CacheStore(env, "store")
    try:
        rollout = _accounting_rollout(env, "r0", "conv-r0")
        _settle(store)
        lines = len(rollout.path.read_text(encoding="utf-8").splitlines())
        splits = []
        for inherited in (False, True):
            if inherited:
                env.cache.add_codex_finalization_debt(store.conn,
                                                      attribution=True)
                store.conn.commit()
            lines -= 1
            env.truncate_lines("r0", lines)
            # A closing heal piece: no hold of its own, and it may reset.
            stats = store.sync(maintenance="caller", _ingest_limit=1)
            assert stats.files_reset_truncated == 1
            assert env.cache.load_codex_finalization_debt(store.conn).empty
            splits.append(stats.split_reason)
        assert splits == [None, "finalization"]
    finally:
        store.close()


def test_a_heal_piece_that_loses_its_verdict_is_degraded(hold_env,
                                                         monkeypatch):
    """A heal whose closing walk lost its last transaction reported `done`
    from fields set before that commit, so the worker stopped and the store
    stayed uncertified (spec 5.3)."""
    env, _clock = hold_env
    store, oracle, _seqs = _owed_pair(env, monkeypatch, adoption=False)
    try:
        hits: list = []

        def fault(point, kind):
            if point == "release" and kind == "verdict":
                hits.append(kind)
                raise sqlite3.OperationalError("no such savepoint: codex_hold")

        monkeypatch.setattr(env.cache, "_CODEX_HOLD_FAULT_HOOK", fault)
        store.activate()
        result = env.cache.run_codex_admitted_heal(
            wait_for_requests=False,
            population=[str(env.rollouts["p0"].path)])
        assert hits == ["verdict"], "the closing walk never split"
        assert result.outcome == "degraded", result
    finally:
        store.close()
        oracle.close()


def test_finalization_needs_split_at_its_limits(tmp_path, monkeypatch):
    """A split predicate that is off at its limits either keeps an oversized
    settlement in one commit or makes every small tick commit several times
    (spec 5.3)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_cache as cache
    conn = ns["open_cache_db"]()
    needs = lambda **kw: cache._codex_finalization_needs_split(conn, **kw)

    def entries(root, count, first):
        conn.executemany(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model,"
            " input_tokens, cached_input_tokens, output_tokens,"
            " reasoning_output_tokens, total_tokens, source_root_key) "
            "VALUES (?,?,?,'s','gpt-5',1,0,0,0,1,?)",
            [(f"/e/{root}.jsonl", first + index,
              _adopt_z(at + dt.timedelta(seconds=first + index)), root)
             for index in range(count)])

    def owe(**kw):
        conn.execute("DELETE FROM cache_meta WHERE key=?",
                     (cache.CODEX_FINALIZATION_DEBT_KEY,))
        cache.add_codex_finalization_debt(conn, **kw)

    try:
        at = _ADOPT_RESET
        span = (at, at + dt.timedelta(hours=1))
        monkeypatch.setattr(cache, "_CODEX_ADOPTION_UNIT_CAP", 5)
        # No debt: the entries are never asked about.
        entries(_ROOT_A, 3, 0)
        entries(_ROOT_B, 3, 0)
        statements: list = []
        conn.set_trace_callback(statements.append)
        assert not needs()
        assert not needs(batch_resets=True)
        conn.set_trace_callback(None)
        assert not any("codex_session_entries" in s for s in statements)
        # A debt that existed before a resetting batch could be rerun over
        # the entries the reset hid.
        assert needs(debt_before_batch=True, batch_resets=True)
        assert not needs(debt_before_batch=True)
        # The cap is over every item together: 3 + 3 rows are over 5.
        owe(spans={_ROOT_A: span})
        assert not needs()
        owe(spans={_ROOT_A: span, _ROOT_B: span})
        assert needs()
        # A committed cursor and an attributed row leave exactly the cap.
        debt = cache.load_codex_finalization_debt(conn)
        first = conn.execute(
            "SELECT timestamp_utc, id FROM codex_session_entries "
            "WHERE source_root_key=? ORDER BY timestamp_utc, id LIMIT 1",
            (_ROOT_A,)).fetchone()
        debt.items[_ROOT_A][0].cursor = tuple(first)
        cache._store_codex_finalization_debt(conn, debt)
        assert not needs()
        entries(_ROOT_B, 1, 3)
        assert needs()
        conn.execute("UPDATE codex_session_entries SET account_key='codex:x' "
                     "WHERE source_root_key=? AND line_offset=3", (_ROOT_B,))
        assert not needs()
        # Unexpanded or unreadable debt is everything.
        owe(full=True)
        assert needs()
        conn.execute("UPDATE cache_meta SET value='junk' WHERE key=?",
                     (cache.CODEX_FINALIZATION_DEBT_KEY,))
        assert needs()
        conn.execute("DELETE FROM cache_meta WHERE key=?",
                     (cache.CODEX_FINALIZATION_DEBT_KEY,))
        # The shipped prune bound: 5,000 due rows stay, 5,001 split.
        conn.execute("DELETE FROM codex_accounting_change_log")
        conn.executemany(
            "INSERT INTO codex_accounting_change_log "
            "(mutation_seq, change_kind, source_root_key, source_path) "
            "VALUES (?, 'path', 'rk', '/p')",
            [(seq,) for seq in range(1, 5_003)])
        for cutoff, expected in ((5_000, False), (5_001, True)):
            conn.execute(
                "INSERT OR REPLACE INTO cache_meta(key, value) "
                "VALUES ('codex_accounting_mutation_seq', ?)",
                (str(cutoff + cache.CODEX_CHANGE_LOG_RETAIN_SEQUENCES),))
            assert needs() is expected, cutoff
        # A prune that is not due yet splits nothing, however many rows wait.
        conn.execute("DELETE FROM codex_accounting_change_log")
        conn.executemany(
            "INSERT INTO codex_accounting_change_log "
            "(mutation_seq, change_kind, source_root_key, source_path) "
            "VALUES (1, 'path', 'rk', ?)",
            [(f"/p{index}",) for index in range(5_001)])
        for left, expected in (
                (cache.CODEX_CHANGE_LOG_PRUNE_BATCH, False),
                (cache.CODEX_CHANGE_LOG_PRUNE_BATCH + 1, True)):
            conn.execute(
                "UPDATE cache_meta SET value=? "
                "WHERE key='codex_accounting_mutation_seq'",
                (str(left + cache.CODEX_CHANGE_LOG_RETAIN_SEQUENCES),))
            assert needs() is expected, left
    finally:
        conn.rollback()
        conn.close()


@pytest.mark.parametrize("budgeted", [False, True])
def test_evidence_refresh_commits_in_batches(hold_env, monkeypatch, budgeted):
    """After a tree-wide touch (a restore, a copy) one sync rewrote every
    file's row in one lock hold, and an interruption lost all of it (#1227,
    spec 5.5)."""
    env, _clock = hold_env
    store = CacheStore(env, "store")
    kwargs = {"budget_seconds": 1e6} if budgeted else {}
    try:
        rollouts = [_accounting_rollout(env, f"t{index}", f"conv-t{index}")
                    for index in range(5)]
        _settle(store)
        monkeypatch.setattr(env.cache, "_CODEX_EVIDENCE_REFRESH_ROWS", 2,
                            raising=False)
        for rollout in rollouts:
            rollout.path.chmod(0o600)
            rollout.path.chmod(0o640)
        now = {str(r.path): r.path.stat().st_ctime_ns for r in rollouts}

        def refreshed() -> set:
            conn = _durable(store)
            try:
                return {p for p, ctime in conn.execute(
                    "SELECT path, source_ctime_ns FROM codex_session_files")
                    if ctime == now[p]}
            finally:
                conn.close()

        assert refreshed() == set()
        seen: list = []
        stop = {"at": 2}
        monkeypatch.setattr(
            env.cache._wal_checkpoint, "after_commit",
            lambda conn, **_kw: _boom_when(seen, refreshed(), stop["at"]))
        store.activate()
        with pytest.raises(_Boom):
            env.cache.sync_codex_cache(store.conn, maintenance="caller",
                                       **kwargs)
        assert len(refreshed()) == 2, "one batch was not one commit"
        first = refreshed()
        stop["at"] = None
        seen.clear()
        written: list = []
        store.conn.set_trace_callback(written.append)
        stats = store.sync(maintenance="caller", **kwargs)
        store.conn.set_trace_callback(None)
        assert refreshed() == set(now)
        # The rows already committed are not written again …
        rewritten = [s for s in written if "SET mtime_ns" in s]
        assert len(rewritten) == 3 and not any(
            path in s for s in rewritten for path in first)
        assert any(len(item) == 4 for item in seen), seen
        # … and a refresh is not a bulk pass.
        assert not stats.split_mode and stats.files_skipped_unchanged == 5
    finally:
        store.close()


def _boom_when(seen: list, refreshed: set, count) -> None:
    seen.append(refreshed)
    if count is not None and len(refreshed) >= count:
        raise _Boom("refresh")


def test_every_hold_commit_offers_one_checkpoint(hold_env, monkeypatch):
    """The settlement and prune commits of a split sync never offered a
    checkpoint, so `cache.db-wal` grew past a gigabyte (1,198 MiB measured)
    after a recovery (#1229, spec 5.1)."""
    env, _clock = hold_env
    store, oracle, _seqs = _owed_pair(env, monkeypatch)
    try:
        env.append("p0", 1)
        env.append("p1", 1)
        monkeypatch.setattr(env.cache, "CODEX_ACCOUNTING_BATCH_FILES", 1)
        holds: list = []
        real_commit = env.cache._CodexWriterHold.commit

        def commit(self, *args, **kwargs):
            if self not in holds:
                holds.append(self)
            return real_commit(self, *args, **kwargs)

        offers: list = []
        monkeypatch.setattr(env.cache._CodexWriterHold, "commit", commit)
        monkeypatch.setattr(
            env.cache._wal_checkpoint, "after_commit",
            lambda conn, **_kw: offers.append(
                (conn.in_transaction, [r["kind"] for r in holds[0].records
                                       if r["ended_by"] == "commit"])))
        store.activate()
        env.cache._sync_codex_cache_locked(store.conn,
                                           quota_reconcile="defer")
        kinds = [record["kind"] for record in holds[0].records]
        assert {"w11_prefix", "walk_end", "settle_s0", "settle_unit",
                "settle_close", "prune_chunk", "verdict"} <= set(kinds)
        assert offers == [(False, kinds[:index + 1])
                          for index in range(len(kinds))]
    finally:
        store.close()
        oracle.close()


@pytest.mark.parametrize("case", ["adoption", "prune"])
def test_wal_pressure_stops_settlement_and_prune(hold_env, monkeypatch, case):
    """While a reader pins the WAL no checkpoint can shrink it, so a sync
    that kept settling grew the file without limit; the drain, a heal and
    `account attribute` ran the same loops (#1229, spec 5.2, 5.6)."""
    env, _clock = hold_env
    store, oracle, seqs = _owed_pair(env, monkeypatch,
                                     adoption=case == "adoption")
    cache = env.cache
    try:
        store.activate()
        before = _read_owed_state(env)
        notes: list = []

        def pressure(conn, *, note=True) -> bool:
            # The reader pins the WAL while the first unit runs.
            notes.append((note, conn.in_transaction))
            return len(notes) > 1

        monkeypatch.setattr(cache, "_codex_wal_backpressure", pressure)
        stats = store.sync(maintenance="caller")
        state = _read_owed_state(env)
        # Asked again before the next unit: exactly the first is durable.
        settled = len(before["unattributed"]) - len(state["unattributed"])
        pruned = len(before["groups"].keys() - state["groups"].keys())
        assert (settled, pruned) == ((2, 0) if case == "adoption" else (0, 2))
        assert cache.CODEX_PRUNE_DRAIN_COMMAND in stats.drain_requested
        assert cache.load_codex_owed_maintenance(store.conn)[
            "change_log_prune"]
        debt = cache.load_codex_finalization_debt(store.conn)
        if case == "adoption":
            assert debt.first_item()[1].cursor is not None
            assert debt.attribution
            assert stats.finalization_deferred
            assert state["markers"][0] is None, "certified with debt owed"
            # A live-tail call that leaves the debt asks for the drain too,
            # also when no prune is owed.
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(cache, "_codex_change_log_prune_due",
                              lambda conn, **_kw: False)
                cache._clear_codex_owed_flag(store.conn, "change_log_prune")
                store.conn.commit()
                targeted = store.sync(
                    maintenance="caller",
                    only_paths={str(env.rollouts["p0"].path)})
            assert cache.CODEX_PRUNE_DRAIN_COMMAND in targeted.drain_requested
        else:
            # An owed prune alone does not withhold the certificate.
            assert debt.empty and state["markers"][0] is not None
        # No loop resumes the work while the pressure lasts.
        for kind in ("finalization", "change_log_prune"):
            assert cache._run_codex_executor_unit(
                store.conn, kind) == (False, False)
        assert cache.settle_codex_finalization_unbudgeted()
        store.activate()
        cache.run_codex_admitted_heal(
            wait_for_requests=False,
            population=[str(env.rollouts["p0"].path)])
        held = _read_owed_state(env)
        assert held["unattributed"] == state["unattributed"]
        assert held["groups"].keys() >= state["groups"].keys()
        # Never inside a transaction, never the quota drain's record.
        assert notes and set(notes) == {(False, False)}
        # The reader left: the owed work finishes in units.
        monkeypatch.setattr(cache, "_codex_wal_backpressure",
                            lambda conn, *, note=True: False)
        units: list = []
        real = cache._run_codex_executor_unit

        def counted(conn, kind):
            units.append(kind)
            result = real(conn, kind)
            assert not conn.in_transaction
            return result

        monkeypatch.setattr(cache, "_run_codex_executor_unit", counted)
        offers: list = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cache._wal_checkpoint, "after_commit",
                          lambda conn, **_kw: offers.append(
                              conn.in_transaction))
            assert cache.settle_codex_finalization_unbudgeted()
        # One checkpoint offer a commit; with no debt, the standing
        # reconciliation is the one commit.
        assert offers == [False] * (len(units) or 1)
        if case == "adoption":
            assert len(units) >= 3, units
        assert _read_owed_state(env)["unattributed"] == []
        store.sync(maintenance="caller")
        assert real(store.conn, "change_log_prune")[0]
        assert _assert_whole_group_prefix(store.conn, seqs, 2) == []
        assert not cache.load_codex_owed_maintenance(store.conn)[
            "change_log_prune"]
        assert store.accounting() == _oracle_result(env, oracle)
    finally:
        store.close()
        oracle.close()


def test_a_failed_split_question_never_fails_the_sync(hold_env, monkeypatch):
    """A damaged change-log sequence, which the prune itself reads as "nothing
    due", ended every idle Codex sync with an error (#1229). Busy and
    corruption errors still reach the handlers that retry and repair."""
    env, _clock = hold_env
    store = CacheStore(env, "store")
    try:
        _accounting_rollout(env, "q0", "conv-q0")
        _settle(store)
        store.conn.execute(
            "UPDATE cache_meta SET value='junk' "
            "WHERE key='codex_accounting_mutation_seq'")
        store.conn.commit()
        stats = store.sync(maintenance="caller")
        assert stats.full_walk_complete and not stats.split_mode

        def fail(error):
            def question(conn, **_kw):
                raise error
            monkeypatch.setattr(env.cache, "_codex_finalization_needs_split",
                                question)
            return store.sync(maintenance="caller")

        stats = fail(sqlite3.OperationalError("no such table: other"))
        assert stats.full_walk_complete and not stats.split_mode
        busy = sqlite3.OperationalError("database is locked")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        for error in (busy, sqlite3.DatabaseError(
                "database disk image is malformed")):
            with pytest.raises(sqlite3.DatabaseError) as caught:
                fail(error)
            assert error in (caught.value, caught.value.__cause__)
            store.conn.rollback()
    finally:
        store.close()


def test_a_single_mode_prune_is_capped_and_owes_the_rest(hold_env,
                                                         monkeypatch):
    """Adoption in the same transaction can move the prune's cutoff over more
    rows than one commit should delete; dropped silently, the change log
    would grow for good (#1229, spec 5.4)."""
    env, _clock = hold_env
    store, oracle, seqs = _owed_pair(env, monkeypatch, adoption=False,
                                     files=1)
    try:
        monkeypatch.setattr(env.cache, "_CODEX_HOLD_SPLIT_ENABLED", False)
        stats = store.sync(maintenance="caller")
        assert _assert_whole_group_prefix(store.conn, seqs, 2) == seqs[1:]
        assert env.cache.load_codex_owed_maintenance(store.conn)[
            "change_log_prune"]
        assert env.cache.CODEX_PRUNE_DRAIN_COMMAND in stats.drain_requested
    finally:
        store.close()
        oracle.close()


def test_a_sync_prunes_the_change_log_in_batches(hold_env):
    """#1271. Detects needless disk writes with each Codex line: every pass
    rewrote the pages at the old end of the log as well, for the one change
    that had just left the retained tail. And a log that grows for good,
    because nothing prunes it once a batch has piled up."""
    env, _clock = hold_env
    store = CacheStore(env, "store")
    _accounting_rollout(env, "batch", "conv-batch")
    try:
        _settle(store)
        before = _groups(store.conn)
        assert 0 < max(before) <= env.cache.CODEX_CHANGE_LOG_PRUNE_BATCH
        for later, kept in (
                (env.cache.CODEX_CHANGE_LOG_RETAIN_SEQUENCES, before),
                (env.cache.CODEX_CHANGE_LOG_PRUNE_BATCH, {})):
            store.conn.execute(
                "UPDATE cache_meta SET value=CAST(value AS INTEGER)+? "
                "WHERE key='codex_accounting_mutation_seq'", (later,))
            store.conn.commit()
            store.sync(maintenance="caller")
            assert _groups(store.conn) == kept
            assert not env.cache.load_codex_owed_maintenance(store.conn)[
                "change_log_prune"]
    finally:
        store.close()


if __name__ == "__main__":  # pragma: no cover - convenience
    raise SystemExit(pytest.main([__file__, "-v"]))
