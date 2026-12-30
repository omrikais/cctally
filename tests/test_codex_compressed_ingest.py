"""#968 T2 + T7 ingest edges: compressed rollouts read in decoded space."""
from __future__ import annotations

import io
import json
import os
import pathlib
import shutil
import sqlite3
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import (  # noqa: E402
    load_script, redirect_paths)
from _codex_zstd_fixtures import (
    compress_in_place,
    snapshot_tables,
    token_records,
    write_rollout,
)  # noqa: E402

from test_codex_prune_drain import _no_detached_drains  # noqa: F401,E402

import _lib_codex_rollout_container as rc  # noqa: E402

UUID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0003"
NAME = f"rollout-2026-07-20T10-00-00-{UUID}.jsonl"
ACCOUNTING = ("codex_session_entries", "quota_window_snapshots")
EXCLUDED = ("id", "codex_session_entries.id", "quota_window_snapshots.id")


def _store(tmp_path, monkeypatch, name):
    ns = load_script()
    # This module runs a conversations pass over July-2026 fixtures, so it
    # keeps the retention prune off (Global Constraints).
    redirect_paths(
        ns, monkeypatch, tmp_path / name / "data")
    provider = tmp_path / "codex-provider"
    day = provider / "sessions" / "2026" / "07" / "20"
    day.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(provider))
    return ns, day


def _sync(ns):
    conn = ns["open_cache_db"]()
    try:
        return ns["sync_codex_cache"](conn)
    finally:
        conn.close()


def _snapshot(ns, rename_from=None, rename_to=None):
    conn = ns["open_cache_db"]()
    try:
        snap = snapshot_tables(conn, ACCOUNTING, exclude_columns=EXCLUDED)
    finally:
        conn.close()
    if rename_from is None:
        return snap
    return {t: [tuple(rename_to if v == rename_from else v for v in row)
                for row in rows] for t, rows in snap.items()}


def _cursor(ns):
    conn = ns["open_cache_db"]()
    try:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM codex_session_files").fetchone())
    finally:
        conn.close()


def _upgrade_tier_cache(ns):
    conn = ns["open_cache_db"]()
    try:
        conn.execute("UPDATE codex_session_entries SET service_tier=NULL")
        conn.execute("DELETE FROM schema_migrations WHERE name='060_codex_service_tier'")
        conn.execute("PRAGMA user_version=59")
        conn.commit()
    finally:
        conn.close()
    return ns["open_cache_db"]()


def test_compressed_only_rollout_ingests_exactly_like_its_plain_twin(
        tmp_path, monkeypatch):
    """T2: same rows, decoded offsets, logical source path, anchored cursor."""
    ns_p, day_p = _store(tmp_path, monkeypatch, "plain")
    plain = day_p / NAME
    records = token_records(6, session_id="s1")
    records.insert(3, {"type": "event_msg", "payload": {
        "type": "thread_settings_applied", "thread_id": "s1",
        "thread_settings": {"service_tier": "priority"}}})
    records[-1]["payload"]["rate_limits"] = {
        "limit_id": "codex", "primary": {"used_percent": 31.0,
        "window_minutes": 10080, "resets_at": 1784966699}}
    offsets = write_rollout(plain, records)
    _sync(ns_p)
    reference = _snapshot(ns_p, str(plain), "<logical>")
    assert reference["quota_window_snapshots"]

    ns_z, day_z = _store(tmp_path, monkeypatch, "zstd")
    logical = day_z / NAME
    write_rollout(logical, records)
    decoded = logical.read_bytes()
    compress_in_place(logical)
    _sync(ns_z)
    # 92e06df85 never discovers the compressed rollout: zero rows.
    assert _snapshot(ns_z, str(logical), "<logical>") == reference
    cursor = _cursor(ns_z)
    assert cursor["path"] == str(logical)
    assert cursor["last_byte_offset"] == offsets[-1] == len(decoded)
    assert cursor.get("container_kind") == rc.ZSTD
    assert (cursor["last_service_tier"], cursor["service_tier_state"]) == ("fast", 1)
    conn = _upgrade_tier_cache(ns_z)
    try:
        import _cctally_cache as cache

        # Keep a recognizable plain sibling. A wholly unreadable root
        # correctly refuses pruning independently of tier qualification.
        write_rollout(day_z / "rollout-keeper.jsonl", token_records(0, session_id="keeper"))
        with monkeypatch.context() as limited:
            limited.setattr(rc, "resolve_zstd_backend", lambda: rc.UNAVAILABLE)
            skipped = ns_z["sync_codex_cache"](conn, maintenance="caller")
            assert skipped.full_walk_complete and skipped.container_skipped["decoder-unavailable"]
            assert conn.execute(
                "SELECT service_tier_state FROM codex_session_files WHERE path=?",
                (str(logical),)).fetchone() == (0,)
            cache._require_codex_service_tier(conn)
        # The known skipped source is readable again. It must qualify
        # before pricing the retained requests as Standard.
        with pytest.raises(cache.CodexHistoryUnavailable, match="cache-sync"):
            cache._require_codex_service_tier(conn)
        ns_z["sync_codex_cache"](conn)
        cache._require_codex_service_tier(conn)
        assert conn.execute("SELECT service_tier FROM codex_session_entries "
                            "ORDER BY line_offset").fetchall() == [(None,)] + [("fast",)] * 5
    finally:
        conn.close()
    assert cursor.get("decoded_size_bytes") == len(decoded)
    with io.BytesIO(decoded) as fh:
        anchor, _ = rc.anchor_over(fh, start_offset=0,
                                   start_anchor=rc.anchor_seed(),
                                   end_offset=len(decoded))
    assert bytes(cursor.get("content_anchor") or b"") == anchor
    assert cursor.get("content_anchor_offset") == len(decoded)


def test_archive_only_rollout_is_counted_once(tmp_path, monkeypatch):
    """#970 R2 (AC1/AC4): a rollout Codex already archived when cctally first
    looks was never discovered, so its usage, cost and quota history were
    silently missing. It must ingest exactly once, under its dated logical
    identity, and never under an archive-spelled path."""
    import _lib_jsonl
    ns, day = _store(tmp_path, monkeypatch, "archive")
    provider = day.parents[3]
    archived = provider / "archived_sessions" / NAME
    records = token_records(5, session_id="s-arch")
    records[-1]["payload"]["rate_limits"] = {
        "limit_id": "codex", "primary": {"used_percent": 12.0,
        "window_minutes": 10080, "resets_at": 1784966699}}
    write_rollout(archived, records)
    with open(archived, "rb") as fh:
        parsed = list(_lib_jsonl._iter_codex_jsonl_entries_with_offsets(
            fh, str(archived)))
    assert len(parsed) == 5            # the fixture really carries usage
    compress_in_place(archived)
    _sync(ns)
    logical = day / NAME
    conn = ns["open_cache_db"]()
    try:
        by_path = dict(conn.execute(
            "SELECT source_path, COUNT(*) FROM codex_session_entries "
            "GROUP BY source_path").fetchall())
        quota = dict(conn.execute(
            "SELECT source_path, COUNT(*) FROM quota_window_snapshots "
            "WHERE source='codex' GROUP BY source_path").fetchall())
        cursors = [r[0] for r in conn.execute(
            "SELECT path FROM codex_session_files")]
    finally:
        conn.close()
    # 16b055cae globs only `sessions/`, so nothing is ingested: 0 rows.
    assert by_path == {str(logical): len(parsed)}
    assert set(quota) == {str(logical)} and quota[str(logical)] >= 1
    assert cursors == [str(logical)]


def test_compressed_conversation_events_match_the_plain_twin(
        tmp_path, monkeypatch):
    """T2, transcript side."""
    def events(ns, path):
        conv = ns["open_conversations_db"]()
        try:
            ns["sync_codex_conversations"](conv)
            raw = [tuple("<logical>" if v == str(path) else v for v in row)
                    for row in conv.execute(
                        "SELECT source_path, line_offset, conversation_key, "
                        "record_type, event_type, payload_json "
                        "FROM codex_conversation_events ORDER BY line_offset")]
            normalized = [tuple(row) for row in conv.execute(
                "SELECT line_offset,kind,model,text,content_digest,detail_json "
                "FROM codex_conversation_messages ORDER BY line_offset")]
            assert normalized
            return raw, normalized
        finally:
            conv.close()

    records = token_records(4, session_id="s1") + [
        {"timestamp": "2026-07-20T10:08:00Z", "type": "response_item",
         "payload": {"type": "message", "role": "user", "content": [
             {"type": "input_text", "text": "read this rollout"}]}},
        {"timestamp": "2026-07-20T10:09:00Z", "type": "response_item",
         "payload": {"type": "message", "role": "assistant", "content": [
             {"type": "output_text", "text": "rollout read"}]}},
    ]
    ns_p, day_p = _store(tmp_path, monkeypatch, "plain")
    write_rollout(day_p / NAME, records)
    _sync(ns_p)
    reference = events(ns_p, day_p / NAME)
    ns_z, day_z = _store(tmp_path, monkeypatch, "zstd")
    write_rollout(day_z / NAME, records)
    compress_in_place(day_z / NAME)
    _sync(ns_z)
    assert reference and events(ns_z, day_z / NAME) == reference


def test_partial_decoded_resume_continues_at_the_decoded_offset(
        tmp_path, monkeypatch):
    """T7: a budget-stopped compressed ingest resumes without re-reading."""
    ns, day = _store(tmp_path, monkeypatch, "resume")
    logical = day / NAME
    offsets = write_rollout(logical, token_records(8, session_id="s1"))
    full = logical.read_bytes()
    compress_in_place(logical)
    _sync(ns)
    complete = _snapshot(ns)
    cut = offsets[4]
    with open(day / "prefix.bin", "wb") as fh:
        fh.write(full[:cut])
    with open(day / "prefix.bin", "rb") as fh:
        prefix_anchor, _ = rc.anchor_over(
            fh, start_offset=0, start_anchor=rc.anchor_seed(), end_offset=cut)
    (day / "prefix.bin").unlink()
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM codex_session_entries WHERE line_offset>=?",
                     (cut,))
        conn.execute("DELETE FROM quota_window_snapshots WHERE line_offset>=?",
                     (cut,))
        conn.execute(
            "UPDATE codex_session_files SET last_byte_offset=?, "
            "ingest_complete=0, last_total_tokens=300, content_anchor=?, content_anchor_offset=?",
            (cut, prefix_anchor, cut))
        conn.commit()
    finally:
        conn.close()
    _sync(ns)
    assert _snapshot(ns) == complete
    cursor = _cursor(ns)
    assert cursor["ingest_complete"] == 1
    assert cursor["last_byte_offset"] == len(full)
    with open(day / "x.tmp", "wb") as fh:
        fh.write(full)
    with open(day / "x.tmp", "rb") as fh:
        expected, _ = rc.anchor_over(fh, start_offset=0,
                                     start_anchor=rc.anchor_seed(),
                                     end_offset=len(full))
    (day / "x.tmp").unlink()
    assert bytes(cursor["content_anchor"]) == expected


def test_torn_final_line_stops_at_the_complete_line_end(tmp_path, monkeypatch):
    ns, day = _store(tmp_path, monkeypatch, "torn")
    logical = day / NAME
    offsets = write_rollout(logical, token_records(3, session_id="s1"))
    with open(logical, "ab") as fh:
        fh.write(b'{"timestamp":"2026-07-20T10:09:00.000Z","type":"event_')
    compress_in_place(logical)
    _sync(ns)
    cursor = _cursor(ns)
    assert cursor.get("container_kind") == rc.ZSTD
    assert cursor["last_byte_offset"] == offsets[-1]
    assert cursor["ingest_complete"] == 1
    assert cursor.get("content_anchor_offset") == offsets[-1]


def test_truncated_frame_changes_nothing_and_is_retried(tmp_path, monkeypatch):
    ns, day = _store(tmp_path, monkeypatch, "trunc")
    logical = day / NAME
    write_rollout(logical, token_records(3, session_id="s1"))
    data = logical.read_bytes()
    zst = compress_in_place(logical)
    good = zst.read_bytes()
    zst.write_bytes(good[: len(good) // 2])
    stats = _sync(ns)
    assert _snapshot(ns) == {t: [] for t in ACCOUNTING}
    assert getattr(stats, "container_skipped", {}) == {"decode-error": 1}
    zst.write_bytes(good)
    _sync(ns)
    assert _cursor(ns)["last_byte_offset"] == len(data)


def test_alias_roots_ingest_one_compressed_identity_once(tmp_path, monkeypatch):
    ns, day = _store(tmp_path, monkeypatch, "alias")
    provider = day.parents[3]
    alias = tmp_path / "alias-home"
    alias.symlink_to(provider)
    monkeypatch.setenv("CODEX_HOME", f"{provider},{alias}")
    write_rollout(day / NAME, token_records(3, session_id="s1"))
    compress_in_place(day / NAME)
    _sync(ns)
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute(
            "SELECT COUNT(DISTINCT source_path), COUNT(*) "
            "FROM codex_session_entries").fetchone() == (1, 3)
    finally:
        conn.close()


def test_unchanged_accepted_compressed_file_never_decodes(tmp_path, monkeypatch):
    ns, day = _store(tmp_path, monkeypatch, "unchanged")
    logical = day / NAME
    write_rollout(logical, token_records(3, session_id="s1"))
    compress_in_place(logical)
    _sync(ns)
    # Recognition is a separate bounded safety probe, not ingestion.
    monkeypatch.setattr(sys.modules["_cctally_cache"], "_codex_file_is_recognizable", lambda path: True)
    monkeypatch.setattr(rc, "open_decoded", lambda *args, **kwargs: pytest.fail("unchanged ingest decoded"))
    assert _sync(ns).files_skipped_unchanged == 1


@pytest.mark.parametrize("failure", ["decode-error"])
def test_failed_tier_prefix_keeps_automatic_pricing_closed(tmp_path, monkeypatch, failure):
    """An existing compressed cursor must not turn a failed Fast read into Standard."""
    ns, day = _store(tmp_path, monkeypatch, "retry")
    cache = sys.modules["_cctally_cache"]
    logical = day / NAME
    records = token_records(1, session_id="s1")
    records.insert(2, {"type": "event_msg", "payload": {
        "type": "thread_settings_applied", "thread_id": "s1",
        "thread_settings": {"service_tier": "priority"}}})
    write_rollout(logical, records)
    zst = compress_in_place(logical)
    _sync(ns)
    assert _cursor(ns)["last_service_tier"] == "fast"
    conn = _upgrade_tier_cache(ns)
    original = rc.open_decoded

    def move():
        stat = zst.stat()
        os.utime(zst, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))

    def fail_on_ingest(container, **kwargs):
        if "should_stop" in kwargs:  # leave the recognition probe intact
            if failure == "decode-error":
                raise rc.ContainerError(failure)
            move()
        return original(container, **kwargs)

    def walk():
        return ns["sync_codex_cache"](conn, maintenance="caller")

    try:
        if failure == "verification-pending":
            move()
            assert walk().container_pending == 1
            assert walk().container_skipped == {"verification-pending": 1}
        else:
            with monkeypatch.context() as patch:
                patch.setattr(rc, "open_decoded", fail_on_ingest)
                assert walk().container_skipped == {"decode-error": 1}
        assert _cursor(ns)["service_tier_state"] == 0
        with pytest.raises(cache.CodexHistoryUnavailable, match="cache-sync"):
            cache._require_codex_service_tier(conn)
        if failure == "unstable-stat":
            assert walk().container_pending == 1
        if failure != "decode-error":
            cache.run_codex_container_verification_drain(wait_for_requests=False)
        assert walk().full_walk_complete
        cache._require_codex_service_tier(conn)
        assert conn.execute("SELECT service_tier FROM codex_session_entries").fetchall() == [
            ("fast",)]
    finally:
        conn.close()


def test_interrupted_resume_is_bounded_and_handed_off_after_two_strikes(tmp_path, monkeypatch):
    ns, day = _store(tmp_path, monkeypatch, "interrupted")
    logical = day / NAME
    offsets = write_rollout(logical, token_records(5, session_id="s1"))
    data = logical.read_bytes()
    compress_in_place(logical)
    _sync(ns)
    cut = offsets[3]
    with io.BytesIO(data[:cut]) as fh:
        anchor, _ = rc.anchor_over(fh, start_offset=0,
                                   start_anchor=rc.anchor_seed(), end_offset=cut)
    conn = ns["open_cache_db"]()
    try:
        conn.execute("DELETE FROM codex_session_entries WHERE line_offset>=?", (cut,))
        conn.execute("UPDATE codex_session_files SET last_byte_offset=?,ingest_complete=0,last_total_tokens=200,content_anchor=?,content_anchor_offset=?", (cut, anchor, cut))
        conn.commit()
    finally:
        conn.close()
    before = _snapshot(ns)
    monkeypatch.setattr(sys.modules["_cctally_cache"], "_codex_file_is_recognizable", lambda path: True)

    def interrupt_resume(container, *, should_stop=None):
        assert callable(should_stop), "decoded gap seeks must also carry the budget predicate"
        raise rc.ContainerReadInterrupted()

    monkeypatch.setattr(rc, "open_decoded", interrupt_resume)
    for strike in (1, 2):
        conn = ns["open_cache_db"]()
        try:
            stats = ns["sync_codex_cache"](conn, budget_seconds=10)
        finally:
            conn.close()
        assert stats.budget_exhausted
        assert stats.backlog_files == 1
        assert stats.backlog_bytes == len(data) - cut
        assert _snapshot(ns) == before
        assert _cursor(ns)["last_byte_offset"] == cut
        if strike == 1:
            assert _cursor(ns)["container_resume_strikes"] == 1
            assert _cursor(ns)["container_state"] == "accepted"
        else:
            assert _cursor(ns)["container_state"] == "pending"
            assert _cursor(ns)["container_state_reason"] == "resume-budget"
            assert stats.drain_requested == ("_codex-replay-drain",)


# ── #970 T6: P2 — an archive first sight guesses no account ─────────────────

from test_codex_bounded_ingest import _auth_json  # noqa: E402

ARCH_UUID = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0970"
ARCH_NAME = f"rollout-2026-07-19T10-00-00-{ARCH_UUID}.jsonl"
FRESH_NAME = "rollout-2026-07-20T12-00-00-0199aaaa-bbbb-7ccc-8ddd-eeeeffff0971.jsonl"
ACCOUNTS = (("acct-a", "a@example.com"), ("acct-b", "b@example.com"))
#: An account-level weekly window, [2026-07-20T11:00Z, 2026-07-27T11:00Z).
WEEKLY = {"limit_id": "codex", "limit_name": "codex",
          "primary": {"used_percent": 30.0, "window_minutes": 10080,
                      "resets_at": 1785150000}}


def _p2_env(tmp_path, monkeypatch, login):
    ns, day = _store(tmp_path, monkeypatch, "p2")
    provider = day.parents[3]
    monkeypatch.setattr(sys.modules["_cctally_update"], "_spawn_detached",
                        lambda command: True)
    (provider / "auth.json").write_text(_auth_json(*login))
    return ns, provider, day


def _login(provider, login):
    (provider / "auth.json").write_text(_auth_json(*login))


def _file_account_ops(ns) -> list:
    import json
    out = []
    for segment in sorted(ns["_cctally_core"].JOURNAL_DIR.glob("*.jsonl")):
        for line in segment.read_text().splitlines():
            if line.strip():
                record = json.loads(line)
                if (record.get("payload") or {}).get("kind") == "codex_file_account":
                    out.append(record)
    return out


def _accounts(ns, path) -> dict:
    """``{line_offset: account_key}`` of one identity's accounting rows."""
    conn = ns["open_cache_db"]()
    try:
        return dict(conn.execute(
            "SELECT line_offset, account_key FROM codex_session_entries "
            "WHERE source_path=?", (str(path),)).fetchall())
    finally:
        conn.close()


def _archive_only(provider, records, *, compressed=True):
    archived = provider / "archived_sessions" / ARCH_NAME
    write_rollout(archived, records)
    if compressed:
        archived = compress_in_place(archived)
    return archived, provider / "sessions" / "2026" / "07" / "19" / ARCH_NAME


def _with_rate_limits(records):
    for record in records:
        payload = record.get("payload") or {}
        if payload.get("type") == "token_count":
            payload["info"]["rate_limits"] = WEEKLY
    return records


@pytest.mark.parametrize("order", ["a-then-b"])
def test_archive_first_sight_journals_no_decision(tmp_path, monkeypatch, order):
    """P2 (A6): usage cctally first reads in the archive was credited to
    whoever happened to be logged in — a durable, journaled misattribution
    that every rebuild replays. With two real accounts in either order, the
    archive first sight must journal no `codex_file_account` op and stay
    unattributed, while a sessions first sight still takes the live login."""
    first, second = ACCOUNTS if order == "a-then-b" else ACCOUNTS[::-1]
    ns, provider, day = _p2_env(tmp_path, monkeypatch, first)
    seeded = day / NAME
    write_rollout(seeded, token_records(3, session_id="seeded"))
    _sync(ns)
    seeded_accounts = set(_accounts(ns, seeded).values())
    assert len(seeded_accounts) == 1 and None not in seeded_accounts
    ops_before = len(_file_account_ops(ns))
    assert ops_before >= 1
    _login(provider, second)
    _archived, logical = _archive_only(
        provider, token_records(4, session_id="archived", start_minute=30))
    _sync(ns)
    assert len(_accounts(ns, logical)) == 4
    # BASE: the live login of the second account was decided and journaled.
    assert len(_file_account_ops(ns)) == ops_before
    assert set(_accounts(ns, logical).values()) == {None}
    fresh = day / FRESH_NAME
    write_rollout(fresh, token_records(2, session_id="fresh", start_minute=40))
    _sync(ns)
    fresh_accounts = set(_accounts(ns, fresh).values())
    assert len(fresh_accounts) == 1 and None not in fresh_accounts
    assert fresh_accounts != seeded_accounts       # two real accounts
    assert len(_file_account_ops(ns)) == ops_before + 1


def test_window_adoption_stamps_archived_spend(tmp_path, monkeypatch):
    """P2 leaves an archive first sight to the existing window adoption: when
    one account's weekly quota window claims its timestamps, its spend must
    be credited to that account (not left unattributed, not given to the
    current login) without any per-file decision."""
    ns, provider, day = _p2_env(tmp_path, monkeypatch, ACCOUNTS[0])
    seeded = day / NAME
    write_rollout(seeded, _with_rate_limits(
        token_records(3, session_id="seeded", start_minute=70)))
    _sync(ns)
    claimed = set(_accounts(ns, seeded).values())
    assert len(claimed) == 1 and None not in claimed
    ops_before = len(_file_account_ops(ns))
    _login(provider, ACCOUNTS[1])
    _archived, logical = _archive_only(
        provider, token_records(4, session_id="archived", start_minute=90))
    _sync(ns)
    # BASE: the current login (B) was decided; P2 + adoption gives A.
    assert set(_accounts(ns, logical).values()) == claimed
    assert len(_file_account_ops(ns)) == ops_before


def _quota_rows(ns, path) -> list:
    """One identity's quota observations, by their physical identity."""
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT line_offset, captured_at_utc, observed_slot, "
            "logical_limit_key, window_minutes, used_percent, resets_at_utc "
            "FROM quota_window_snapshots WHERE source='codex' "
            "AND source_path=? ORDER BY line_offset", (str(path),)).fetchall()
    finally:
        conn.close()


def _quota_obs_ops(ns, path) -> int:
    """Journal quota observation ops keyed by ``path`` (the cutover's
    bootstrap segment, which copies the first cache rows, excluded)."""
    count = 0
    for segment in sorted(ns["_cctally_core"].JOURNAL_DIR.glob("*.jsonl")):
        if segment.name.startswith("bootstrap-"):
            continue
        for line in segment.read_text().splitlines():
            if line.strip():
                payload = json.loads(line).get("payload") or {}
                if (payload.get("kind") == "quota_window_snapshot"
                        and payload.get("source_path") == str(path)):
                    count += 1
    return count


@pytest.mark.parametrize("antigravity", [False],
                         ids=["alone"])
def test_a_rewritten_archive_adds_no_duplicate_of_a_retained_quota_reading(
        tmp_path, monkeypatch, antigravity):
    """#970 F1 (AC5 A1): durable duplicate quota observations. A rollout read
    from `sessions/` and later pruned keeps its quota observations, which the
    journal retains. Codex rewrites the rollout when it archives it, so every
    line offset drifts, and the first sight of the archive re-emitted every
    retained reading under a new offset. The cache key and the journal natural
    key both carry the offset, so neither caught it: 15 semantic duplicates
    landed in cache.db and the journal on the operator's store, and the
    journal replays them on every rebuild. Only the genuinely new reading may
    be added; the accounting rows are the archived file's own entries.

    #1145 S2 §8 (#973 held path): re-run beside a journaled Antigravity
    population, which must change none of the retained Codex results."""
    ns, provider, day = _p2_env(tmp_path, monkeypatch, ACCOUNTS[0])
    if antigravity:
        import test_antigravity_accounting as acc
        assert acc.plant_antigravity_population() > 0
    cc = sys.modules["_cctally_cache"]
    logical = provider / "sessions" / "2026" / "07" / "19" / ARCH_NAME
    original_ends = write_rollout(
        logical, _with_rate_limits(token_records(3, session_id="drifted")))
    keeper = day / NAME          # keeps the root recognizable once it goes
    write_rollout(keeper, token_records(1, session_id="keeper", start_minute=50))
    _sync(ns)
    assert len(_quota_rows(ns, logical)) == 3
    ops_before = _quota_obs_ops(ns, logical)
    assert ops_before == 3
    logical.unlink()
    _sync(ns)
    cc.run_codex_prune_drain(wait_for_requests=False)
    assert _accounts(ns, logical) == {}
    # The journal re-materializes the pruned readings: they are retained.
    sys.modules["_cctally_journal"].recover_quota_cache_from_journal(quiet=True)
    retained = _quota_rows(ns, logical)
    assert len(retained) == 3
    # The archive rewrite: the same records with one more field each, so
    # every offset drifts, and one genuinely new reading at the end.
    rewritten = _with_rate_limits(token_records(4, session_id="drifted"))
    for record in rewritten:
        record["archived"] = True
    archived = provider / "archived_sessions" / ARCH_NAME
    archived_ends = write_rollout(archived, rewritten)
    compress_in_place(archived)
    starts = [0] + archived_ends[:-1]
    token_starts = starts[2:]
    assert token_starts[:3] != ([0] + original_ends[:-1])[2:]   # drifted
    for _ in range(2):
        _sync(ns)
        cc.run_codex_history_provenance_drain(wait_for_requests=False)
    _sync(ns)
    after = _quota_rows(ns, logical)
    # BASE: the three retained readings came back under drifted offsets.
    assert len(after) == 4, after
    assert set(retained) <= set(after)
    (new,) = set(after) - set(retained)
    assert new[0] == token_starts[3]
    assert _quota_obs_ops(ns, logical) == ops_before + 1
    assert sorted(_accounts(ns, logical)) == token_starts


def _entry_rows(ns, path) -> list:
    """One identity's accounting rows, ids and attribution included."""
    conn = ns["open_cache_db"]()
    try:
        return conn.execute(
            "SELECT id, line_offset, timestamp_utc, total_tokens, account_key "
            "FROM codex_session_entries WHERE source_path=? ORDER BY line_offset",
            (str(path),)).fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("upgrade_without_keeper", [False])
def test_a_rewritten_archive_adds_no_duplicate_of_a_retained_accounting_entry(
        tmp_path, monkeypatch, upgrade_without_keeper):
    """#970 N1: accounting double count. Accounting rows are keyed by
    (source_path, line_offset) only. A cursorless identity (its cursor row
    gone, its accounting entries retained) whose rollout Codex rewrote when
    it archived it is read from byte zero, every offset has drifted, and
    every retained entry was inserted a second time: the rollout's usage and
    cost counted twice. Only the genuinely new entry may be added, the
    retained rows keep their ids and attribution, and a later delta append
    to the now cursor-bearing identity never pays the retained-entry load."""
    ns, provider, _day = _p2_env(tmp_path, monkeypatch, ACCOUNTS[0])
    logical = provider / "sessions" / "2026" / "07" / "19" / ARCH_NAME
    write_rollout(logical, token_records(3, session_id="drifted"))
    keeper = provider / "sessions" / "2026" / "07" / "20" / NAME
    if not upgrade_without_keeper:
        write_rollout(keeper, token_records(1, session_id="keeper", start_minute=50))
    _sync(ns)
    retained = _entry_rows(ns, logical)
    assert len(retained) == 3 and None not in {r[4] for r in retained}
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("DELETE FROM codex_session_files WHERE path=?",
                            (str(logical),)).rowcount == 1
        conn.commit()
    finally:
        conn.close()
    logical.unlink()
    ops_before = len(_file_account_ops(ns))
    # The archive rewrite: one more field per line (every offset drifts) and
    # one genuinely new entry at the end.
    rewritten = token_records(4, session_id="drifted")
    rewritten.insert(2, {"type": "event_msg", "payload": {
        "type": "thread_settings_applied", "thread_id": "drifted",
        "thread_settings": {"service_tier": "priority"}}})
    for record in rewritten:
        record["archived"] = True
    archived = provider / "archived_sessions" / ARCH_NAME
    archived_ends = write_rollout(archived, rewritten)
    token_starts = ([0] + archived_ends[:-1])[3:]
    assert not {r[1] for r in retained} & set(token_starts)   # drifted
    cc = sys.modules["_cctally_cache"]
    if upgrade_without_keeper:
        # Every entry is retained without a file cursor. The migration
        # must still withhold automatic pricing until the archive is read.
        conn = _upgrade_tier_cache(ns)
        try:
            assert not conn.execute("SELECT 1 FROM codex_session_files").fetchone()
            with pytest.raises(cc.CodexHistoryUnavailable, match="cache-sync"):
                cc._require_codex_service_tier(conn)
        finally:
            conn.close()
    for _ in range(2):
        _sync(ns)
        cc.run_codex_history_provenance_drain(wait_for_requests=False)
    _sync(ns)
    after = _entry_rows(ns, logical)
    # BASE: 7 rows, the three retained entries again at drifted offsets.
    assert len(after) == 4, after
    assert set(retained) <= set(after)
    conn = ns["open_cache_db"]()
    try:
        cc._require_codex_service_tier(conn)
        assert conn.execute("SELECT service_tier FROM codex_session_entries "
                            "WHERE source_path=?", (str(logical),)).fetchall() == [("fast",)] * 4
    finally:
        conn.close()
    (new,) = set(after) - set(retained)
    assert new[1] == token_starts[3]
    assert sum(r[3] for r in after) == 400
    assert len(_file_account_ops(ns)) == ops_before   # nothing journaled
    # A cursor-bearing delta append reads only its new bytes, never the load.
    loads = []
    real_open = ns["open_cache_db"]

    def opened():
        conn = real_open()
        conn.set_trace_callback(lambda sql: loads.append(sql) if (
            " ".join(sql.split()).lower().startswith("select timestamp_utc")
            and "from codex_session_entries" in sql.lower()) else None)
        return conn

    monkeypatch.setitem(ns, "open_cache_db", opened)
    monkeypatch.setattr(cc, "open_cache_db", opened)
    grown = token_records(5, session_id="drifted")
    grown[-1]["archived"] = True
    with open(archived, "ab") as fh:
        fh.write(json.dumps(grown[-1], separators=(",", ":")).encode() + b"\n")
    _sync(ns)
    assert loads == []
    assert len(_entry_rows(ns, logical)) == 5
