"""#279 S3 F1 — the Codex delta-resume watermark must be the iterator's REAL
dedup watermark (the cumulative `total_token_usage.total_tokens` the guard
compares against), stamped onto `_CodexIterState.total_tokens` and persisted by
`sync_codex_cache`.

Before this fix, `_CodexIterState.total_tokens` was declared but never written,
and the caller reconstructed the watermark as `initial + Σ(per-turn
last_token_usage.total_tokens)`. Those two quantities are equal only while
Codex's per-turn and cumulative accounting stay mutually consistent — a
divergence (a turn whose cumulative jumps by more than its per-turn delta) makes
the reconstructed sum too low, seeding a too-low watermark on the next resume so
events in the gap re-yield and double-count.
"""
from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import json
import pathlib
import shutil
import sqlite3
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

import _lib_jsonl as lj  # noqa: E402
import _lib_accounts as accounts  # noqa: E402
from conftest import load_script, redirect_paths  # noqa: E402

_CodexIterState = lj._CodexIterState
_iter = lj._iter_codex_jsonl_entries_with_offsets


def _token_count_line(ts, last_total, cumulative, *, include_ttu=True):
    info = {
        "last_token_usage": {
            "input_tokens": last_total, "output_tokens": 0,
            "cached_input_tokens": 0, "reasoning_output_tokens": 0,
            "total_tokens": last_total,
        },
    }
    if include_ttu:
        info["total_token_usage"] = {"total_tokens": cumulative}
    return json.dumps({
        "timestamp": ts,
        "type": "event_msg",
        "payload": {"type": "token_count", "info": info},
    })


def _session_meta_line(ts, sid):
    return json.dumps({"timestamp": ts, "type": "session_meta",
                       "payload": {"id": sid}})


def _usage_line(ts, *, input_tokens, cached_input_tokens, output_tokens,
                cumulative):
    total = input_tokens + output_tokens
    return json.dumps({
        "timestamp": ts,
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {
            "last_token_usage": {
                "input_tokens": input_tokens,
                "cached_input_tokens": cached_input_tokens,
                "output_tokens": output_tokens,
                "reasoning_output_tokens": 0,
                "total_tokens": total,
            },
            "total_token_usage": {"total_tokens": cumulative},
        }},
    })


def _auth_json(account_id, email):
    def _b64(value):
        return base64.urlsafe_b64encode(
            json.dumps(value).encode()).decode().rstrip("=")

    payload = {
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": "pro",
        },
    }
    token = f"{_b64({'alg': 'RS256'})}.{_b64(payload)}.sig"
    return json.dumps({
        "tokens": {
            "id_token": token,
            "access_token": "access",
            "refresh_token": "refresh",
        },
    })


def _account_key(account_id, email):
    return accounts.account_key("codex", account_id + "\0" + email)


def _stored_rows(conn):
    return list(conn.execute(
        "SELECT timestamp_utc, input_tokens, cached_input_tokens, "
        "output_tokens, total_tokens, account_key FROM codex_session_entries "
        "ORDER BY timestamp_utc, line_offset"))


def test_state_total_tokens_carries_real_watermark(tmp_path):
    """Cumulative advances MORE than the per-turn delta: the state must carry
    the cumulative (200), not initial + sum-of-deltas (110)."""
    p = tmp_path / "rollout-a.jsonl"
    lines = [
        _session_meta_line("2026-07-01T10:00:00Z", "sess-1"),
        _token_count_line("2026-07-01T10:00:01Z", 100, 100),
        _token_count_line("2026-07-01T10:00:02Z", 10, 200),  # cumulative +100, delta 10
    ]
    p.write_text("\n".join(lines) + "\n")
    state = _CodexIterState()
    with open(p) as fh:
        rows = list(_iter(fh, str(p), state=state))
    assert len(rows) == 2
    assert state.total_tokens == 200  # the REAL watermark, not 110

    # A follow-up event whose cumulative (150) lies BELOW the real watermark
    # (200) but ABOVE the old reconstructed sum (110) must NOT re-yield on
    # resume — the old code seeded 110 and would have double-counted it.
    state2 = _CodexIterState(total_tokens=state.total_tokens)
    p2 = tmp_path / "cont.jsonl"
    p2.write_text(_token_count_line("2026-07-01T10:00:03Z", 5, 150) + "\n")
    with open(p2) as fh:
        rows2 = list(_iter(fh, str(p2), initial_session_id="sess-1", state=state2))
    assert rows2 == []


def test_self_originating_lower_cumulative_starts_new_generation(tmp_path):
    """A continued producer can restart its cumulative counter at zero.

    The first record of the new generation is self-originating: its cumulative
    total equals its complete provider-native ``last_token_usage`` total.  It
    and the following arithmetic continuation must be retained even though
    both totals remain below the prior generation's terminal watermark.
    """
    p = tmp_path / "continued-generation.jsonl"
    prefix = _session_meta_line("2026-07-01T10:00:00Z", "sess-continued") + "\n"
    p.write_text(prefix + "\n".join([
        json.dumps({
            "timestamp": "2026-07-01T18:00:00Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5", "turn_id": "turn-restarted"},
        }),
        _token_count_line("2026-07-01T18:00:01Z", 1_500, 1_500),
        _token_count_line("2026-07-01T18:00:02Z", 1_600, 3_100),
    ]) + "\n")
    state = _CodexIterState(
        total_tokens=20_000,
        last_accounting_timestamp=dt.datetime(
            2026, 7, 1, 10, 0, 2, tzinfo=dt.timezone.utc),
    )
    with open(p) as fh:
        fh.seek(len(prefix.encode()))
        rows = list(_iter(
            fh, str(p), initial_session_id="sess-continued", state=state))

    assert [entry.total_tokens for _offset, entry in rows] == [1_500, 1_600]
    assert state.total_tokens == 3_100


def test_replayed_self_originating_generation_is_not_accounting(tmp_path):
    """A copied earlier generation can have the same restart-shaped totals.

    Even fresh re-emission timestamps cannot authorize a counter restart:
    without a distinct producer lifecycle record, appending the copied totals
    at new byte offsets must not lower the watermark or make the continuation
    count twice.
    """
    p = tmp_path / "replayed-generation.jsonl"
    prefix = _session_meta_line("2026-07-01T10:00:00Z", "sess-replay") + "\n"
    p.write_text(prefix + "\n".join([
        _token_count_line("2026-07-01T11:00:01Z", 1_000, 1_000),
        _token_count_line("2026-07-01T11:00:02Z", 2_500, 3_500),
        _token_count_line("2026-07-01T11:00:03Z", 3_500, 7_000),
    ]) + "\n")
    state = _CodexIterState(
        total_tokens=7_000,
        last_accounting_timestamp=dt.datetime(
            2026, 7, 1, 10, 0, 3, tzinfo=dt.timezone.utc),
    )
    with open(p) as fh:
        fh.seek(len(prefix.encode()))
        rows = list(_iter(
            fh, str(p), initial_session_id="sess-replay", state=state))

    assert rows == []
    assert state.total_tokens == 7_000
    assert state.last_accounting_timestamp == dt.datetime(
        2026, 7, 1, 10, 0, 3, tzinfo=dt.timezone.utc)


def test_accepted_out_of_order_timestamp_cannot_weaken_restart_guard(tmp_path):
    """The chronological watermark is a maximum, not the latest assignment."""
    p = tmp_path / "out-of-order-timestamp.jsonl"
    p.write_text("\n".join([
        json.dumps({
            "timestamp": "2026-07-01T08:59:59Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5", "turn_id": "turn-old"},
        }),
        _token_count_line("2026-07-01T09:00:00Z", 100, 200),
        json.dumps({
            "timestamp": "2026-07-01T09:29:59Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5", "turn_id": "turn-noise"},
        }),
        _token_count_line("2026-07-01T09:30:00Z", 50, 50),
    ]) + "\n")
    retained_max = dt.datetime(
        2026, 7, 1, 10, 0, 0, tzinfo=dt.timezone.utc)
    state = _CodexIterState(
        session_id="sess-max-timestamp",
        total_tokens=100,
        last_accounting_timestamp=retained_max,
    )
    with open(p) as fh:
        rows = list(_iter(fh, str(p), state=state))

    assert [entry.total_tokens for _offset, entry in rows] == [100]
    assert state.total_tokens == 200
    assert state.last_accounting_timestamp == retained_max


def test_legacy_no_ttu_file_does_not_inflate_watermark(tmp_path):
    """No total_token_usage dict (older Codex builds): yields happen
    unconditionally, but the watermark must stay at the seed (0), NOT inflate by
    the per-turn sums — otherwise a later mixed-format tail would skip genuinely
    new events."""
    p = tmp_path / "rollout-legacy.jsonl"
    lines = [
        _session_meta_line("2026-07-01T10:00:00Z", "sess-legacy"),
        _token_count_line("2026-07-01T10:00:01Z", 100, 0, include_ttu=False),
        _token_count_line("2026-07-01T10:00:02Z", 50, 0, include_ttu=False),
    ]
    p.write_text("\n".join(lines) + "\n")
    state = _CodexIterState()
    with open(p) as fh:
        rows = list(_iter(fh, str(p), state=state))
    assert len(rows) == 2
    assert state.total_tokens == 0


def test_state_seed_precedence_state_wins(tmp_path):
    """Caller-supplied NON-ZERO state.total_tokens beats the kwarg (mirrors the
    session_id/model seeding precedence). Guard uses 500 (state), not 100
    (kwarg), so a cumulative-400 event is deduped away."""
    p = tmp_path / "rollout-prec.jsonl"
    lines = [
        _session_meta_line("2026-07-01T10:00:00Z", "sess-prec"),
        _token_count_line("2026-07-01T10:00:01Z", 400, 400),
    ]
    p.write_text("\n".join(lines) + "\n")
    state = _CodexIterState(total_tokens=500)
    with open(p) as fh:
        rows = list(_iter(fh, str(p), initial_total_tokens=100, state=state))
    assert rows == []
    assert state.total_tokens == 500


def test_metadata_only_tail_preserves_prior_watermark(tmp_path):
    """A delta window whose only new record is a session_meta (no yielded
    token_count) leaves the seed watermark untouched — the caller then persists
    the prior value unchanged."""
    p = tmp_path / "rollout-tail.jsonl"
    p.write_text(_session_meta_line("2026-07-01T10:00:05Z", "sess-tail") + "\n")
    state = _CodexIterState(total_tokens=321)
    with open(p) as fh:
        rows = list(_iter(fh, str(p), state=state))
    assert rows == []
    assert state.total_tokens == 321


def test_sync_persists_iterator_watermark(tmp_path, monkeypatch):
    """Integration: sync_codex_cache persists the cumulative (200), not the
    reconstructed initial+Σ(per-turn) sum (110). A second sync over an appended
    stale-cumulative (150) event ingests 0 new rows (idempotent resume)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)

    codex_home = tmp_path / ".codex"
    sessions = codex_home / "sessions" / "2026" / "07" / "01"
    sessions.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    rollout = sessions / "rollout-2026-07-01T10-00-00-aaaaaaaa-0000-0000-0000-aaaaaaaaaaaa.jsonl"
    turn_ctx = json.dumps({"timestamp": "2026-07-01T10:00:00Z", "type": "turn_context",
                           "payload": {"model": "gpt-5"}})
    rollout.write_text("\n".join([
        _session_meta_line("2026-07-01T10:00:00Z", "sess-div"),
        turn_ctx,
        _token_count_line("2026-07-01T10:00:01Z", 100, 100),
        _token_count_line("2026-07-01T10:00:02Z", 10, 200),  # cumulative +100, delta 10
    ]) + "\n")

    sync_codex_cache = ns["sync_codex_cache"]
    open_cache_db = ns["open_cache_db"]

    conn = open_cache_db()
    try:
        sync_codex_cache(conn)
        row = conn.execute(
            "SELECT last_total_tokens FROM codex_session_files"
        ).fetchone()
        assert row is not None
        assert row[0] == 200, f"expected the cumulative watermark 200, got {row[0]}"
        n_before = conn.execute(
            "SELECT COUNT(*) FROM codex_session_entries"
        ).fetchone()[0]
        assert n_before == 2

        # Append a stale-cumulative (150) event: below the real watermark (200)
        # but above the old reconstructed sum (110). A correct resume ingests
        # ZERO new rows.
        with rollout.open("a") as fh:
            fh.write(_token_count_line("2026-07-01T10:00:03Z", 5, 150) + "\n")
        sync_codex_cache(conn)
        n_after = conn.execute(
            "SELECT COUNT(*) FROM codex_session_entries"
        ).fetchone()[0]
        assert n_after == 2, f"stale-cumulative event double-counted: {n_after}"
    finally:
        conn.close()


def test_sync_and_rebuild_ignore_replayed_restart_shaped_history(
        tmp_path, monkeypatch):
    """Fresh byte offsets do not make a copied cumulative series new usage."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "codex-provider"
    sessions = provider_root / "sessions" / "2026" / "07" / "01"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    rollout = sessions / (
        "rollout-2026-07-01T10-00-00-"
        "bbbbbbbb-0000-0000-0000-bbbbbbbbbbbb.jsonl")
    accounting = [
        _token_count_line("2026-07-01T10:00:01Z", 1_000, 1_000),
        _token_count_line("2026-07-01T10:00:02Z", 2_500, 3_500),
        _token_count_line("2026-07-01T10:00:03Z", 3_500, 7_000),
    ]
    rollout.write_text("\n".join([
        _session_meta_line("2026-07-01T10:00:00Z", "sess-replay-sync"),
        json.dumps({
            "timestamp": "2026-07-01T10:00:00Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5"},
        }),
        *accounting,
    ]) + "\n")

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
        original = _stored_rows(cache)
    finally:
        cache.close()
    assert len(original) == 3

    replayed_accounting = [
        _token_count_line("2026-07-01T11:00:01Z", 1_000, 1_000),
        _token_count_line("2026-07-01T11:00:02Z", 2_500, 3_500),
        _token_count_line("2026-07-01T11:00:03Z", 3_500, 7_000),
    ]
    with rollout.open("a") as fh:
        fh.write("\n".join(replayed_accounting) + "\n")
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
        incremental = _stored_rows(cache)
        watermark = cache.execute(
            "SELECT last_total_tokens FROM codex_session_files"
        ).fetchone()[0]
        ns["sync_codex_cache"](cache, rebuild=True)
        rebuilt = _stored_rows(cache)
    finally:
        cache.close()

    assert incremental == original
    assert watermark == 7_000
    assert rebuilt == original


@pytest.mark.parametrize("switch_account", [False, True])
def test_sync_recovers_a_continued_lower_cumulative_generation(
        tmp_path, monkeypatch, switch_account):
    """Incremental ingest, a reopened cache, and byte-zero rebuild agree.

    The first new-generation record is a divergent cold context read and the
    second is predominantly cached.  The values make an account mix-up or a
    reconstruction from the old cumulative watermark directly observable.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "codex-provider"
    sessions = provider_root / "sessions" / "2026" / "07" / "01"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    rollout = sessions / "rollout-generation.jsonl"

    a_id, a_email = "acct-a", "a@example.com"
    b_id, b_email = (
        ("acct-b", "b@example.com") if switch_account else (a_id, a_email))
    key_a = _account_key(a_id, a_email)
    key_b = _account_key(b_id, b_email)
    (provider_root / "auth.json").write_text(_auth_json(a_id, a_email))
    turn = json.dumps({
        "timestamp": "2026-07-01T10:00:00Z",
        "type": "turn_context",
        "payload": {"model": "gpt-5"},
    })
    head = "\n".join([
        _session_meta_line("2026-07-01T10:00:00Z", "sess-generation"),
        turn,
        _usage_line(
            "2026-07-01T10:00:01Z", input_tokens=10_000,
            cached_input_tokens=9_000, output_tokens=1_000,
            cumulative=11_000),
        _usage_line(
            "2026-07-01T10:00:02Z", input_tokens=10_000,
            cached_input_tokens=9_500, output_tokens=1_000,
            cumulative=22_000),
    ]) + "\n"
    rollout.write_text(head)

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
        before_a = list(cache.execute(
            "SELECT input_tokens, cached_input_tokens, output_tokens, "
            "total_tokens FROM codex_session_entries WHERE account_key=? "
            "ORDER BY timestamp_utc", (key_a,)))
    finally:
        cache.close()
    assert len(before_a) == 2

    (provider_root / "auth.json").write_text(_auth_json(b_id, b_email))
    transition = json.dumps({
        "timestamp": "2026-07-01T18:00:00Z",
        "type": "turn_context",
        "payload": {"model": "gpt-5", "turn_id": "turn-restarted"},
    })
    tail = "\n".join([
        transition,
        _usage_line(
            "2026-07-01T18:00:01Z", input_tokens=1_500,
            cached_input_tokens=100, output_tokens=100,
            cumulative=1_600),
        _usage_line(
            "2026-07-01T18:00:02Z", input_tokens=1_600,
            cached_input_tokens=1_500, output_tokens=100,
            cumulative=3_300),
        # A lower value that is not self-originating remains noise.
        _usage_line(
            "2026-07-01T18:00:03Z", input_tokens=10,
            cached_input_tokens=0, output_tokens=10,
            cumulative=3_200),
    ]) + "\n"

    # Commit a metadata-only delta first. The following process must recover
    # the lifecycle transition from retained physical bytes between the last
    # accounting row and this durable cursor; no in-memory flag may be needed.
    rollout.write_text(head + transition + "\n")
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
        assert len(_stored_rows(cache)) == 2
    finally:
        cache.close()

    rollout.write_text(head + tail)

    # Reopen the cache to prove no in-memory parser state is required.
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
        incremental = _stored_rows(cache)
        after_a = list(cache.execute(
            "SELECT input_tokens, cached_input_tokens, output_tokens, "
            "total_tokens FROM codex_session_entries WHERE account_key=? "
            "AND timestamp_utc < '2026-07-01T18:00:00' ORDER BY timestamp_utc",
            (key_a,)))
        post = list(cache.execute(
            "SELECT input_tokens, cached_input_tokens, output_tokens, "
            "total_tokens, account_key FROM codex_session_entries "
            "WHERE timestamp_utc >= '2026-07-01T18:00:00' "
            "ORDER BY timestamp_utc"))
        watermark = cache.execute(
            "SELECT last_total_tokens FROM codex_session_files"
        ).fetchone()[0]
    finally:
        cache.close()

    assert after_a == before_a
    assert post == [
        (1_500, 100, 100, 1_600, key_b),
        (1_600, 1_500, 100, 1_700, key_b),
    ]
    assert watermark == 3_300

    # The repaired rows are the exact inputs to the account-scoped milestone
    # ladder, not merely rows that exist somewhere in the cache.
    import _cctally_quota as quota
    from _lib_quota import QuotaWindowIdentity

    cache = ns["open_cache_db"]()
    stats = ns["open_db"]()
    try:
        root_key = cache.execute(
            "SELECT source_root_key FROM codex_session_files"
        ).fetchone()[0]
        milestone_offset = cache.execute(
            "SELECT line_offset FROM codex_session_entries "
            "WHERE timestamp_utc >= '2026-07-01T18:00:02' "
            "ORDER BY timestamp_utc LIMIT 1"
        ).fetchone()[0]
        reset = dt.datetime(2026, 7, 8, 18, tzinfo=dt.timezone.utc)
        cache.execute(
            "INSERT INTO quota_window_snapshots (source, source_root_key, "
            "source_path, line_offset, captured_at_utc, observed_slot, "
            "logical_limit_key, limit_id, limit_name, window_minutes, "
            "used_percent, resets_at_utc, account_key) "
            "VALUES ('codex',?,?,0,?,'primary','limit','codex',"
            "'7-day limit',10080,1.0,?,?)",
            (root_key, str(rollout), "2026-07-01T17:59:59+00:00",
             reset.isoformat(), key_b),
        )
        cache.commit()
        stats.execute(
            "INSERT INTO quota_percent_milestones (source, source_root_key, "
            "logical_limit_key, observed_slot, window_minutes, resets_at_utc, "
            "percent_threshold, captured_at_utc, source_path, line_offset, "
            "high_water_percent, generation, account_key) "
            "VALUES ('codex',?,'limit','primary',10080,?,50,?,?,?,50,"
            "'g1',?)",
            (root_key, reset.isoformat(), "2026-07-01T18:00:02+00:00",
             str(rollout), milestone_offset, key_b),
        )
        stats.commit()
        identity = QuotaWindowIdentity(
            source="codex", source_root_key=root_key,
            logical_limit_key="limit", observed_slot="primary",
            window_minutes=10_080, account_key=key_b,
        )
        ladder = quota.codex_quota_breakdown(
            identity, reset, speed="standard", cache_conn=cache,
            stats_conn=stats, account_key=key_b)
    finally:
        stats.close()
        cache.close()
    assert len(ladder) == 1
    assert ladder[0].input_tokens == 3_100
    assert ladder[0].cached_input_tokens == 1_600
    assert ladder[0].output_tokens == 200
    assert ladder[0].total_tokens == 3_300
    expected_cost = sum([
        ns["_calculate_codex_entry_cost"](
            "gpt-5", 1_500, 100, 100, 0, speed="standard"),
        ns["_calculate_codex_entry_cost"](
            "gpt-5", 1_600, 1_500, 100, 0, speed="standard"),
    ])
    assert ladder[0].cost_usd == pytest.approx(expected_cost, abs=1e-12)

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache, rebuild=True)
        rebuilt = _stored_rows(cache)
    finally:
        cache.close()
    assert rebuilt == incremental


def test_budgeted_resume_keeps_the_new_generation_watermark(
        tmp_path, monkeypatch):
    """A hook budget may stop between the first and second restarted turns.

    The first turn and its lower generation watermark must commit together, so
    the following resume counts the second turn once instead of comparing it to
    the old generation or replaying the first.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    provider_root = tmp_path / "codex-provider"
    sessions = provider_root / "sessions" / "2026" / "07" / "01"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(provider_root))
    rollout = sessions / "rollout-budgeted-generation.jsonl"
    (provider_root / "auth.json").write_text(
        _auth_json("acct-a", "a@example.com"))
    head = "\n".join([
        _session_meta_line("2026-07-01T10:00:00Z", "sess-budgeted"),
        _settings("sess-budgeted", "priority"),
        json.dumps({
            "timestamp": "2026-07-01T10:00:00Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5"},
        }),
        _usage_line(
            "2026-07-01T10:00:01Z", input_tokens=19_000,
            cached_input_tokens=18_000, output_tokens=1_000,
            cumulative=20_000),
    ]) + "\n"
    rollout.write_text(head)
    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
    finally:
        cache.close()

    (provider_root / "auth.json").write_text(
        _auth_json("acct-b", "b@example.com"))
    rollout.write_text(head + "\n".join([
        json.dumps({
            "timestamp": "2026-07-01T18:00:00Z",
            "type": "turn_context",
            "payload": {"model": "gpt-5"},
        }),
        _usage_line(
            "2026-07-01T18:00:01Z", input_tokens=1_500,
            cached_input_tokens=100, output_tokens=100,
            cumulative=1_600),
        _usage_line(
            "2026-07-01T18:00:02Z", input_tokens=1_600,
            cached_input_tokens=1_500, output_tokens=100,
            cumulative=3_300),
    ]) + "\n")

    import _cctally_cache as cache_module
    real_clock = cache_module._walk_clock
    calls = {"count": 0}

    def _clock():
        calls["count"] += 1
        return 0.0 if calls["count"] <= 4 else 2.0

    cache_module._walk_clock = _clock
    try:
        cache = ns["open_cache_db"]()
        try:
            stats = ns["sync_codex_cache"](cache, budget_seconds=1.0)
        finally:
            cache.close()
    finally:
        cache_module._walk_clock = real_clock

    assert stats.budget_exhausted is True
    cache = ns["open_cache_db"]()
    try:
        partial = list(cache.execute(
            "SELECT total_tokens, account_key FROM codex_session_entries "
            "WHERE timestamp_utc >= '2026-07-01T18:00:00'"))
        file_state = cache.execute(
            "SELECT ingest_complete, last_total_tokens, last_service_tier, "
            "service_tier_state FROM codex_session_files"
        ).fetchone()
    finally:
        cache.close()
    assert partial == [(1_600, _account_key("acct-b", "b@example.com"))]
    assert file_state == (0, 1_600, "fast", 1)

    cache = ns["open_cache_db"]()
    try:
        ns["sync_codex_cache"](cache)
        assert cache.execute("SELECT DISTINCT service_tier FROM codex_session_entries"
                             ).fetchall() == [("fast",)]
        final = list(cache.execute(
            "SELECT total_tokens, account_key FROM codex_session_entries "
            "WHERE timestamp_utc >= '2026-07-01T18:00:00' "
            "ORDER BY timestamp_utc"))
    finally:
        cache.close()
    assert final == [
        (1_600, _account_key("acct-b", "b@example.com")),
        (1_700, _account_key("acct-b", "b@example.com")),
    ]


_TIER_TS = "2026-07-01T10:00:00Z"


def _settings(thread, tier):
    return json.dumps({"timestamp": _TIER_TS, "type": "event_msg", "payload": {
        "type": "thread_settings_applied", "thread_id": thread,
        "thread_settings": {} if tier is None else {"service_tier": tier}}})


def _tier_usage(index):
    return _token_count_line(f"2026-07-01T10:00:{index:02}Z", 10, 10 * index)


def test_tiers_follow_only_bound_snapshots_in_physical_order(tmp_path, capsys, monkeypatch):
    """A child may copy parent records. Missing evidence must clear Fast."""
    monkeypatch.setattr(lj, "_warned_codex_service_tier", False)
    path = tmp_path / "rollout-child.jsonl"
    path.write_text("\n".join([
        _settings("child", "fast"),
        json.dumps({"timestamp": _TIER_TS, "type": "session_meta",
                    "payload": {"id": "child", "session_id": "parent"}}),
        _tier_usage(1), _settings("child", "priority"), _tier_usage(1),
        _settings("parent", "default"), _tier_usage(2),
        _session_meta_line(_TIER_TS, "child"), _tier_usage(3),
        _settings("child", None), _tier_usage(4),
        _settings("child", "standard"), _tier_usage(5),
        _settings("child", ["fast"]), _tier_usage(6),
        _settings("child", "fast"), _settings("child", "private-unsupported"),
        _settings("child", "private-unsupported"), _tier_usage(7),
        _settings("child", "fast"), _session_meta_line(_TIER_TS, "other"),
        _tier_usage(8),
    ]) + "\n")
    with path.open() as fh:
        rows = [entry for _, entry in _iter(fh, str(path))]
    assert [entry.service_tier for entry in rows] == [
        None, "fast", "fast", None, "standard", None, None, None]
    warning = capsys.readouterr().err
    assert "private-unsupported" not in warning
    assert warning.count("service_tier") == 1


def test_settings_only_resume_is_scoped_to_the_thread(tmp_path, monkeypatch):
    """Two files share one home. Only A changes price after its settings tail."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    home = tmp_path / "provider"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    for sid in ("a", "b"):
        (sessions / f"rollout-{sid}.jsonl").write_text("\n".join([
            _session_meta_line(_TIER_TS, sid), _settings(sid, "default"),
            _tier_usage(1)]) + "\n")
    for change in ("priority", "standard", None):
        cache = ns["open_cache_db"]()
        try:
            ns["sync_codex_cache"](cache)
        finally:
            cache.close()
        with (sessions / "rollout-a.jsonl").open("a") as fh:
            fh.write(_settings("a", change) + "\n")
        cache = ns["open_cache_db"]()
        try:
            ns["sync_codex_cache"](cache)
        finally:
            cache.close()
        for sid in ("a", "b"):
            with (sessions / f"rollout-{sid}.jsonl").open("a") as fh:
                fh.write(_tier_usage({"priority": 2, "standard": 3, None: 4}[change]) + "\n")
    cache = ns["open_cache_db"]()
    try:
        for rebuild in (False, True):
            ns["sync_codex_cache"](cache, rebuild=rebuild)
            assert cache.execute(
                "SELECT service_tier FROM codex_session_entries "
                "ORDER BY source_path, line_offset").fetchall() == [
                    ("standard",), ("fast",), ("standard",), (None,),
                    *(("standard",),) * 4]
    finally:
        cache.close()


def _legacy_tier_cache(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    home = tmp_path / "provider"
    monkeypatch.setenv("CODEX_HOME", str(home))
    path = home / "sessions" / "rollout-a.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join([
        _session_meta_line(_TIER_TS, "a"), _settings("a", "default"),
        _tier_usage(1), _tier_usage(2), _settings("a", "priority"),
        _tier_usage(3), _tier_usage(4)]) + "\n")
    conn = ns["open_cache_db"]()
    sync = ns["sync_codex_cache"]
    sync(conn, maintenance="caller")
    conn.execute("UPDATE codex_session_entries SET service_tier=NULL")
    conn.execute("UPDATE codex_session_files SET last_service_tier=NULL, "
                 "service_tier_state=0")
    conn.commit()
    return sync, conn, path


def test_upgrade_defers_hook_then_enriches_once_in_place(tmp_path, monkeypatch):
    """Withdraw readiness until the clean pass. Never emit per-row changes."""
    sync, conn, path = _legacy_tier_cache(tmp_path, monkeypatch)
    import _cctally_cache as cache
    import _cctally_db as db
    import _cctally_read_model_owner as owner

    try:
        owner.arm_owner_phase(conn)
        facts = "SELECT id, line_offset, account_key, total_tokens " \
                "FROM codex_session_entries ORDER BY id"
        before = conn.execute(facts).fetchall()
        marks = conn.execute("SELECT max(seq) FROM codex_accounting_change_log").fetchone()
        # Observe insertions even if the post-sync feed prune already
        # removed a full marker that no consumer needs.
        conn.execute("CREATE TEMP TABLE emitted(op TEXT)")
        conn.execute("CREATE TEMP TRIGGER capture_feed AFTER INSERT ON "
                     "accounting_change_feed WHEN NEW.provider='codex' "
                     "BEGIN INSERT INTO emitted VALUES (NEW.op); END")
        reads = []
        # Discovery still performs its bounded first-envelope probe. Count
        # full prefix traversals independently of that lookup.
        original = cache._CodexTierEnrichment.read_prefix

        def traced(self, *args, **kwargs):
            reads.append(self.selected.path)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(cache._CodexTierEnrichment, "read_prefix", traced)
        hook = sync(conn, budget_seconds=2, maintenance="caller")
        assert cache.CODEX_REPLAY_DRAIN_COMMAND in hook.drain_requested
        assert not reads and not hook.full_walk_complete
        assert str(path) in cache._codex_reset_candidates()
        sync(conn, only_paths={str(path)}, maintenance="caller")
        assert reads == [path]
        assert conn.execute(facts).fetchall() == before
        assert conn.execute("SELECT service_tier FROM codex_session_entries "
                            "ORDER BY id").fetchall() == [
                                ("standard",), ("standard",), ("fast",), ("fast",)]
        assert conn.execute("SELECT last_service_tier, service_tier_state "
                            "FROM codex_session_files").fetchone() == ("fast", 1)
        assert conn.execute("SELECT change_kind FROM codex_accounting_change_log "
                            "WHERE seq > ?", marks).fetchall() == [("full",)]
        assert conn.execute("SELECT op FROM emitted").fetchall() == [("full",)]
        assert db.accounting_provider_readiness(conn, "codex")[0] == "rebuilding"
        assert sync(conn, maintenance="caller").full_walk_complete
        assert reads == [path]
        assert db.accounting_provider_readiness(conn, "codex")[0] == "ready"
        with path.open("a") as fh:
            fh.write(_tier_usage(5) + "\n")
        sync(conn, maintenance="caller")
        assert conn.execute("SELECT service_tier FROM codex_session_entries "
                            "ORDER BY id DESC LIMIT 1").fetchone() == ("fast",)
        assert conn.execute(facts).fetchall()[:4] == before
    finally:
        conn.close()


def _upgrade_tier_cache(conn):
    import _cctally_cache as cache

    conn.execute("DELETE FROM schema_migrations WHERE name='060_codex_service_tier'")
    conn.execute("PRAGMA user_version=59")
    conn.commit()
    conn.close()
    return cache.open_cache_db()


def test_tier_upgrade_preserves_history_when_source_disappears(tmp_path, monkeypatch):
    """A refused prune protects absent history. Its missing evidence is genuine."""
    sync, conn, path = _legacy_tier_cache(tmp_path, monkeypatch)
    import _cctally_cache as cache

    conn = _upgrade_tier_cache(conn)
    try:
        path.unlink()
        assert sync(conn, maintenance="caller").prune_refused
        start = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
        assert [row.service_tier for row in cache.iter_codex_entries(
            conn, start, start + dt.timedelta(days=1))] == [None] * 4
    finally:
        conn.close()


@pytest.mark.parametrize(("kind", "expected"), [
    ("record_type", [100]), ("type", [100, 10]),
])
def test_tier_upgrade_preserves_strict_generation_reset(
        tmp_path, monkeypatch, kind, expected):
    """A display-only alias in the saved gap must not admit a second charge."""
    sync, conn, path = _legacy_tier_cache(tmp_path, monkeypatch)
    path.write_text("\n".join([
        _session_meta_line(_TIER_TS, "a"), _settings("a", "priority"),
        _token_count_line(_TIER_TS, 100, 100),
        json.dumps({kind: "turn_context", "payload": {}}),
    ]) + "\n")
    sync(conn, rebuild=True, maintenance="caller")
    conn = _upgrade_tier_cache(conn)
    try:
        with path.open("a") as fh:
            fh.write(_tier_usage(1) + "\n")
        for rebuild in (False, True):
            assert sync(conn, rebuild=rebuild, maintenance="caller").full_walk_complete
            assert conn.execute("SELECT total_tokens, service_tier "
                                "FROM codex_session_entries ORDER BY id").fetchall() == [
                                    (n, "fast") for n in expected]
    finally:
        conn.close()


def test_legacy_suffix_waits_for_prefix_and_rolls_back_with_it(tmp_path, monkeypatch):
    """An apply error cannot publish tiers or a cursor without its suffix."""
    sync, conn, path = _legacy_tier_cache(tmp_path, monkeypatch)
    import _cctally_cache as cache

    conn = _upgrade_tier_cache(conn)
    start = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(days=1)
    try:
        with pytest.raises(cache.CodexHistoryUnavailable, match="cache-sync"):
            cache.iter_codex_entries(conn, start, end)
        assert len(cache.get_codex_entries(start, end, skip_sync=True, speed="fast")) == 4
        old_end = path.stat().st_size
        with path.open("a") as fh:
            fh.write(_tier_usage(5) + "\n")
        sync(conn, budget_seconds=2, maintenance="caller")
        conn.execute("CREATE TEMP TRIGGER fail_suffix BEFORE INSERT ON "
                     "codex_session_entries BEGIN SELECT RAISE(ABORT, 'test'); END")
        assert sync(conn, maintenance="caller").files_failed == 1
        with pytest.raises(cache.CodexHistoryUnavailable, match="cache-sync"):
            cache.get_codex_entries(start, end, skip_sync=True)
        assert conn.execute("SELECT last_byte_offset, service_tier_state "
                            "FROM codex_session_files").fetchone() == (old_end, 0)
        assert conn.execute("SELECT count(*), count(service_tier) "
                            "FROM codex_session_entries").fetchone() == (4, 0)
        assert conn.execute("SELECT key FROM cache_meta WHERE key IN "
                            "('codex_accounting_bulk_clear', 'accounting_feed_suppress')"
                            ).fetchall() == []
        conn.execute("DROP TRIGGER fail_suffix")
        sync(conn, maintenance="caller")
        assert [row.service_tier for row in cache.get_codex_entries(
            start, end, skip_sync=True)] == ["standard", "standard", "fast", "fast", "fast"]
    finally:
        conn.close()


def test_legacy_prefix_changed_after_prepare_is_retried_next_walk(tmp_path, monkeypatch):
    """A writer changing the source before W11 apply invalidates the stamp."""
    sync, conn, path = _legacy_tier_cache(tmp_path, monkeypatch)
    try:
        def append_after_prepare(_path):
            with path.open("a") as fh:
                fh.write(_settings("a", "default") + "\n")

        stats = sync(conn, _on_file_prepared=append_after_prepare, maintenance="caller")
        assert stats.files_failed == 1
        assert conn.execute("SELECT service_tier_state FROM codex_session_files"
                            ).fetchone() == (0,)
        assert conn.execute("SELECT count(service_tier) FROM codex_session_entries"
                            ).fetchone() == (0,)
        sync(conn, maintenance="caller")
        assert conn.execute("SELECT service_tier_state, last_service_tier "
                            "FROM codex_session_files").fetchone() == (1, "standard")
    finally:
        conn.close()


@pytest.mark.parametrize("missing", ["marker", "committed_version"])
def test_skipped_or_interrupted_tier_migration_refuses_pricing(
        tmp_path, monkeypatch, missing):
    """Stale cursor settings after downgrade cannot authorize new charges."""
    sync, conn, path = _legacy_tier_cache(tmp_path, monkeypatch)
    import _cctally_cache as cache

    try:
        if missing == "marker":
            conn.execute("DELETE FROM schema_migrations WHERE name='060_codex_service_tier'")
        else:
            conn.execute("PRAGMA user_version=59")
        conn.commit()
        with path.open("a") as fh:
            fh.write(_tier_usage(5) + "\n")
        reason = "missing" if missing == "marker" else "version 59"
        with pytest.raises(cache.CodexHistoryUnavailable, match="060_codex_service_tier.*" + reason):
            sync(conn, maintenance="caller")
        with pytest.raises(cache.CodexHistoryUnavailable, match="060_codex_service_tier"):
            start = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
            cache.iter_codex_entries(conn, start, start, speed="standard")
        assert conn.execute("SELECT count(*) FROM codex_session_entries").fetchone() == (4,)
    finally:
        conn.close()


@pytest.fixture
def partial_claude_export(tmp_path, monkeypatch):
    """Run the real 049 upgrade with one Claude row per owner open."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_db as db

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "provider"))
    monkeypatch.setattr(db, "_CLAUDE_PRESERVATION_CHUNK_ROWS", 1)
    pre = (REPO_ROOT / "tests/fixtures/migrations/per-migration"
           / "050_preserve_claude_cost_attribution/pre.sqlite")
    shutil.copyfile(pre, ns["CACHE_DB_PATH"])
    # Keep 050 pending through the dashboard's owner opens.
    seed = sqlite3.connect(ns["CACHE_DB_PATH"])
    try:
        seed.executemany(
            "INSERT INTO session_entries(source_path, line_offset, timestamp_utc,"
            " model, msg_id, req_id) VALUES ('archive', ?, ?, 'claude-sonnet-4-5', ?, ?)",
            [(i, _TIER_TS, f"m{i}", f"r{i}") for i in range(12)])
        seed.commit()
    finally:
        seed.close()
    conn = ns["open_cache_db"]()
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (49,)
        assert conn.execute("SELECT 1 FROM schema_migrations "
                            "WHERE name='060_codex_service_tier'").fetchone()
        yield conn, ns["CACHE_DB_PATH"]
    finally:
        conn.close()


def test_codex_tier_during_chunked_claude_export(partial_claude_export, tmp_path):
    """An unrelated pending export must not stop tier ingest or pricing."""
    import _cctally_cache as cache

    conn, db_path = partial_claude_export
    path = tmp_path / "provider/sessions/rollout-a.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join([
        _session_meta_line(_TIER_TS, "a"), _settings("a", "priority"),
        _tier_usage(1)]) + "\n")
    cache.sync_codex_cache(conn, maintenance="caller")
    start = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
    assert [row.service_tier for row in cache.iter_codex_entries(
        conn, start, start + dt.timedelta(days=1))] == ["fast"]
    reader = sqlite3.connect(":memory:")
    try:
        reader.execute("ATTACH DATABASE ? AS cache_db", (str(db_path),))
        cache._require_codex_service_tier(reader, schema="cache_db")
    finally:
        reader.close()

    # An ordinary chunk and the version reset used by db unskip both
    # preserve a certified cursor without arming fresh historical debt.
    for reset in (False, True):
        if reset:
            conn.execute("PRAGMA user_version=0")
        owner = cache.open_cache_db()
        try:
            cache._require_codex_service_tier(owner)
            assert owner.execute("SELECT service_tier_state, last_service_tier "
                                 "FROM codex_session_files").fetchone() == (1, "fast")
        finally:
            owner.close()


def test_dashboard_reads_codex_during_claude_export(
        partial_claude_export, tmp_path, monkeypatch):
    """A healthy export shows progress and Fast history, without hiding other errors."""
    import cctally
    import _cctally_claude_attribution as attribution
    import _cctally_dashboard_envelope as envelope
    import _cctally_tui as tui
    import _cctally_cache as cache
    import _cctally_core as core
    import _cctally_db as db
    import _cctally_store_access as access
    import _lib_snapshot_cache as snapshot_cache

    monkeypatch.setenv("CCTALLY_DISABLE_UPDATE_CHECK", "1")
    monkeypatch.setenv("CCTALLY_DISABLE_TELEMETRY", "1")
    conn, _ = partial_claude_export
    path = tmp_path / "provider/sessions/rollout-a.jsonl"
    path.parent.mkdir(parents=True)
    sid = "019aaabc-1215-7000-bbbb-456789012345"
    path.write_text("\n".join([
        json.dumps({"timestamp": _TIER_TS, "type": "session_meta",
                    "payload": {"id": sid, "thread_source": "cli",
                                "cwd": "/projects/tier-upgrade"}}),
        json.dumps({"timestamp": _TIER_TS, "type": "turn_context",
                    "payload": {"model": "gpt-5.4"}}),
        _settings(sid, "priority"),
        _usage_line(_TIER_TS, input_tokens=100000, cached_input_tokens=0,
                    output_tokens=1000, cumulative=101000)]) + "\n")
    cache.sync_codex_cache(conn, maintenance="caller")

    def build():
        with core.establish_authority("process"), core.operation_boundary("snapshot-build"):
            return cctally._tui_build_snapshot(
                now_utc=dt.datetime(2026, 7, 1, 11, tzinfo=dt.timezone.utc),
                skip_sync=True, precompute_envelope=True, runtime_bind="127.0.0.1")

    snap = build()
    assert conn.execute("PRAGMA user_version").fetchone() == (49,)
    with pytest.raises(core.StoreUnavailable) as refused:
        with access.QueryService.session("cache"):
            pytest.fail("ordinary reads must still await 050")
    assert refused.value.reason == "schema_behind"
    assert snap.source_bundle is not None, snap.last_sync_error
    source = snap.source_bundle.sources["codex"]
    assert source.data is not None, (source.warnings, snap.last_sync_error)
    row, = source.data["sessions"]["rows"]
    assert row["cost_usd"] == pytest.approx(0.53)

    def wire(frame):
        return envelope.snapshot_to_envelope(frame, now_utc=frame.generated_at)

    progress = attribution.read_preservation(conn)
    assert snap.last_sync_error and snap.panel_retry and snap.store_leg_failed
    published = wire(snap)
    assert published.get("cache_upgrade") == {
        "saved": progress["saved"], "total": progress["total"]}
    assert published["last_sync_error"] is published["sync_failure"] is None

    # A late unattributed ingest failure, a mixed failure, or a carried
    # retry from another panel must not disappear behind this progress.
    for changed in (
            dict(last_sync_error="sync: failed; " + snap.last_sync_error),
            dict(sync_failures=(*snap.sync_failures, tui.SyncFailureAttribution(
                leg="stats-read", database="stats", corruption=True))),
            dict(panel_retry=dataclasses.replace(
                snap.panel_retry, legs=(*snap.panel_retry.legs, "other")))):
        failed = wire(dataclasses.replace(snap, **changed))
        assert "cache_upgrade" not in failed
        assert failed["last_sync_error"] and failed["sync_failure"]

    # The dispatcher leaves a fence until 050 finishes. The build may
    # capture source rows, but cannot certify a reusable dispatch memo.
    assert db.migration_fence_present(conn, "main")
    assert snapshot_cache.dispatch_state()[1] is not snap

    # On the next build the still-pending export reports a real error.
    # Even a retained frame must lose its old progress.
    def stalled(_conn):
        raise db.MigrationGateNotMet("still stalled")

    with monkeypatch.context() as patch, tui._tui_keeping_last_coherent(True):
        patch.setattr(db, "_050_export_one_chunk", stalled)
        attribution.write_preservation(conn, {**progress, "lastError": "stalled"})
        conn.commit()
        with pytest.raises(tui._TuiStoreRefusalPending) as pending:
            build()
        held = wire(tui._tui_last_coherent_frame(
            snap, pending.value, now_utc=snap.generated_at))
        assert "cache_upgrade" not in held
        assert held["last_sync_error"] and held["sync_failure"]

    # A tier stamp alone cannot admit an unrelated version mismatch.
    conn.execute("PRAGMA user_version=60")
    conn.commit()
    with pytest.raises(core.StoreUnavailable) as refused:
        with access.held_dashboard_cache():
            pytest.fail("unrelated schema mismatch admitted")
    assert refused.value.reason == "schema_behind"

    conn.execute("PRAGMA user_version=49")
    conn.commit()
    monkeypatch.setattr(db, "_CLAUDE_PRESERVATION_CHUNK_ROWS", 100)
    complete = wire(build())
    assert "cache_upgrade" not in complete
    assert complete["last_sync_error"] is complete["sync_failure"] is None


@pytest.mark.parametrize("damage", ["downgrade", "missing_cursor_column"])
def test_owner_reopen_recertifies_tier_before_resuming(
        partial_claude_export, tmp_path, damage, monkeypatch):
    """Schema repair or version advancement alone cannot validate a cursor."""
    import _cctally_cache as cache
    import _cctally_db as db

    conn, db_path = partial_claude_export
    path = tmp_path / "provider/sessions/rollout-a.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join([
        _session_meta_line(_TIER_TS, "a"), _settings("a", "priority"),
        _tier_usage(1)]) + "\n")
    cache.sync_codex_cache(conn, maintenance="caller")
    if damage == "downgrade":
        # Finish the Claude export first so a stale 060 stamp is the only
        # reason the dispatcher would advance the version without a walk.
        monkeypatch.setattr(db, "_CLAUDE_PRESERVATION_CHUNK_ROWS", 100)
        conn.close()
        conn = cache.open_cache_db()
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 60
        conn.execute("PRAGMA user_version=59")
        conn.execute("UPDATE codex_session_files SET last_service_tier='standard'")
    else:
        conn.execute("ALTER TABLE codex_session_files DROP COLUMN last_service_tier")
    conn.commit()
    with pytest.raises(cache.CodexHistoryUnavailable, match="060_codex_service_tier"):
        cache._require_codex_service_tier(conn)
    conn.close()
    with path.open("a") as fh:
        fh.write(_tier_usage(2) + "\n")
    if damage == "missing_cursor_column":
        # The eager owner can restore the column before an interrupted
        # dispatch. The restored schema alone must never admit a read.
        stamp = db._stamp_applied

        def defer_tier(conn, name, now):
            if name == "060_codex_service_tier":
                raise db.MigrationGateNotMet("interrupted before stamp")
            stamp(conn, name, now)

        with monkeypatch.context() as patch:
            patch.setattr(db, "_stamp_applied", defer_tier)
            db._eagerly_apply_cache_migrations()
            interrupted = sqlite3.connect(db_path)
            try:
                assert interrupted.execute("PRAGMA user_version").fetchone() == (49,)
                with pytest.raises(cache.CodexHistoryUnavailable, match="missing"):
                    cache._require_codex_service_tier(interrupted)
            finally:
                interrupted.close()
    reopened = cache.open_cache_db()
    try:
        with pytest.raises(cache.CodexHistoryUnavailable, match="historical service tiers"):
            cache._require_codex_service_tier(reopened)
        cache.sync_codex_cache(reopened, maintenance="caller")
        assert reopened.execute(
            "SELECT service_tier FROM codex_session_entries ORDER BY id"
        ).fetchall() == [("fast",), ("fast",)]
    finally:
        reopened.close()


def test_uncertified_claude_export_cannot_authorize_tier(partial_claude_export):
    """A stale progress document or another pending migration proves nothing."""
    import _cctally_cache as cache
    import _cctally_claude_attribution as attribution

    conn, _ = partial_claude_export
    progress = attribution.read_preservation(conn)
    assert 0 < progress["saved"] < progress["total"]
    conn.execute("PRAGMA user_version=59")
    with pytest.raises(cache.CodexHistoryUnavailable, match="060_codex_service_tier.*version 59"):
        cache._require_codex_service_tier(conn)
    conn.execute("PRAGMA user_version=49")
    for change in ({"lastError": "stalled"}, {"saved": 0},
                   {"saved": progress["total"]}, {"afterId": progress["afterId"] + 1},
                   {"afterId": 1000}):
        attribution.write_preservation(conn, {**progress, **change})
        with pytest.raises(cache.CodexHistoryUnavailable, match="060_codex_service_tier"):
            cache._require_codex_service_tier(conn, speed="fast")
        conn.rollback()
    conn.execute("DELETE FROM schema_migrations "
                 "WHERE name='029_backfill_claude_account'")
    with pytest.raises(cache.CodexHistoryUnavailable, match="060_codex_service_tier"):
        cache._require_codex_service_tier(conn)
    conn.execute("INSERT INTO schema_migrations_skipped(name, skipped_at_utc) "
                 "VALUES ('029_backfill_claude_account', 'now')")
    cache._require_codex_service_tier(conn)


@pytest.mark.parametrize(("table", "column"), [
    ("codex_session_files", "service_tier_state"),
    ("codex_session_files", "last_service_tier"),
    ("codex_session_entries", "service_tier"),
    (None, None),
])
def test_head_cannot_price_with_incomplete_or_skipped_tier(
        tmp_path, monkeypatch, table, column):
    """Neither a head version nor a stale stamp proves tier readiness."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    import _cctally_cache as cache

    conn = ns["open_cache_db"]()
    try:
        if table:
            conn.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO old_tier")
        else:
            conn.execute("INSERT INTO schema_migrations_skipped(name, skipped_at_utc) "
                         "VALUES ('060_codex_service_tier', 'now')")
        reason = "incomplete" if table else "skipped"
        with pytest.raises(cache.CodexHistoryUnavailable, match="060_codex_service_tier.*" + reason):
            cache._require_codex_service_tier(conn, speed="standard")
    finally:
        conn.close()


def test_unbudgeted_drain_reads_legacy_bytes_once(tmp_path, monkeypatch):
    """A hook handoff cannot require a redundant full validation pass."""
    sync, conn, path = _legacy_tier_cache(tmp_path, monkeypatch)
    import _cctally_cache as cache

    try:
        with path.open("a") as fh:
            fh.write(_tier_usage(5) + "\n")
        sync(conn, budget_seconds=1, maintenance="caller")
        with monkeypatch.context() as trace:
            original = cache._rc.open_decoded
            traversals = []

            def traced(*args, **kwargs):
                if "should_stop" in kwargs:  # exclude bounded root recognition
                    traversals.append(args[0].path)
                return original(*args, **kwargs)

            trace.setattr(cache._rc, "open_decoded", traced)
            cache.run_codex_reset_drain(wait_for_requests=False)
        assert conn.execute(
            "SELECT count(*) FROM codex_session_entries WHERE service_tier='fast'"
        ).fetchone() == (3,)
        assert traversals == [path]
    finally:
        conn.close()
