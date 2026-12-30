"""Regression coverage for rebuild-only five-hour block projection."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import sys

import pytest

import test_account_bound_replay_m19 as m19
import test_cost_repricing_869 as repricing
from conftest import load_script, redirect_paths


def test_rebuild_backfill_materializes_only_latest_window_per_account(
    monkeypatch, tmp_path,
):
    """A tombstoned historical block must not return as an unstamped row.

    Rebuild replays closed ``five_hour_block_close`` events first, then asks
    the backfill for the one trailing open projection per account. If the
    backfill selects every missing window, a deliberately absent historical
    block is recreated with ``journal_id IS NULL`` and the next harvest tries
    to append its obsolete revision-0 event over the effective correction.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setitem(
        ns, "get_claude_session_entries", lambda *_args, **_kwargs: [],
    )

    conn = ns["open_db"]()
    try:
        rows = [
            (
                "2026-04-13T11:32:21Z",
                "2026-04-13",
                "2026-04-20",
                "2026-04-13T00:00:00Z",
                "2026-04-20T00:00:00Z",
                16.0,
                5.0,
                "2026-04-13T16:00:00Z",
                1_776_096_000,
                "acct-a",
            ),
            (
                "2026-07-29T08:00:00Z",
                "2026-07-29",
                "2026-08-05",
                "2026-07-29T00:00:00Z",
                "2026-08-05T00:00:00Z",
                1.0,
                2.0,
                "2026-07-29T12:00:00Z",
                1_785_307_200,
                "acct-a",
            ),
        ]
        conn.executemany(
            "INSERT INTO weekly_usage_snapshots "
            "(captured_at_utc, week_start_date, week_end_date, "
            " week_start_at, week_end_at, weekly_percent, "
            " five_hour_percent, five_hour_resets_at, five_hour_window_key, "
            " account_key, source, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'test', '{}')",
            rows,
        )
        conn.commit()

        inserted = ns["_backfill_five_hour_blocks"](
            conn, only_missing=True,
        )
        materialized = conn.execute(
            "SELECT five_hour_window_key, is_closed, journal_id "
            "FROM five_hour_blocks ORDER BY five_hour_window_key"
        ).fetchall()

        assert inserted == 1
        assert [tuple(row) for row in materialized] == [
            (1_785_307_200, 0, None),
        ]
    finally:
        conn.close()


# --------------------------------------------------------------------------
# #956 class 2 (spec 4.6, test 6.7): every block creation retains an opening
# fact, `five_hour_block_open` (`fhbo`, order 35), whose fold materializes
# the open block before the five-hour milestones (order 60) fold, so an
# apply-only replay (rebuild, epoch transition, corruption heal, a crashed
# cycle's step 4a) reproduces a block no surviving snapshot names and its
# milestones join their real `block_id`. The schedules drive the real
# recorders through `tests/test_account_bound_replay_m19.py`'s harness.
# --------------------------------------------------------------------------

_NOW = m19.NOW
_CLOSE = m19._CLOSE_RESET
_SUCCESSOR = m19._SUCCESSOR_RESET
_APPLY_ONLY = ("rebuild", "epoch-transition", "corruption-heal")


def _key(reset):
    """The canonical window key of a reset (floored to ten minutes)."""
    return reset - reset % 600


def _start(ns, monkeypatch, tmp_path, *, historical=False, account="B",
           offsets=(-10,)):
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CCTALLY_TEST_PIN_CAPTURE", "1")
    app = sys.modules["cctally"]
    monkeypatch.setattr(app, "_nudge_dashboard_repaint", lambda: None)
    m19._tick(monkeypatch, 0)
    app.open_db().close()
    if historical:
        m19._record_historical_policy(monkeypatch)
    key = (m19._unattributed() if account is None
           else m19._identity(account))
    m19._retain_session_input(
        app, "unattributed" if account is None else account, key, offsets)
    return app, m19._Recorder(app, monkeypatch, owe=False), key


def _rows(app, sql, params=()):
    conn = app.open_db()
    try:
        cur = conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
    finally:
        conn.close()


def _block(app, account_key, reset):
    rows = _rows(app, "SELECT * FROM five_hour_blocks WHERE account_key = ? "
                      "AND five_hour_window_key = ?",
                 (account_key, _key(reset)))
    return rows[0] if rows else None


def _assert_joined(app, account_key, reset, label):
    """The window's block exists and every five-hour milestone of the window
    joins it by its real `block_id` (never the `0` no-parent sentinel)."""
    block = _block(app, account_key, reset)
    assert block is not None, (label, "the window's block was lost")
    milestones = _rows(
        app, "SELECT percent_threshold, block_id FROM five_hour_milestones "
             "WHERE account_key = ? AND five_hour_window_key = ?",
        (account_key, _key(reset)))
    assert milestones, (label, "non-vacuity: the window crossed a threshold")
    assert {m["block_id"] for m in milestones} == {block["id"]}, (
        label, block["id"], milestones)
    return block


def _heal_cli(r):
    r.cli("W0", 0, 40, 30, _CLOSE)
    r.cli("W1", 2, 40, 30, _SUCCESSOR)


def _heal_statusline(r):
    r.bound("W0", 0, 40, 30, _CLOSE)
    r.bound("W1", 2, 40, 30, _SUCCESSOR)


_HEAL_SHAPES = {
    "statusline": (_heal_statusline, True, "B", True),
}


@pytest.mark.parametrize("shape", sorted(_HEAL_SHAPES))
def test_956_a_heal_opened_block_survives_every_apply_only_replay(
        monkeypatch, tmp_path, shape):
    """Detects an apply-only replay losing a block that a snapshotless
    rollover heal opened (F5): the heal wrote no snapshot of its window, so
    the rebuild's open-block projection (one latest-captured window per
    account, from snapshots) never re-materialized it and its five-hour
    milestones resolved to `block_id = 0`. Four writer shapes under the
    historical fold policy and the current policy's held-without-basis
    skip; after a rebuild, an epoch transition and a corruption heal the
    block exists, equals live, and its milestones join it."""
    stages, historical, account, whole_state = _HEAL_SHAPES[shape]
    ns = load_script()
    app, recorder, key = _start(ns, monkeypatch, tmp_path,
                                historical=historical, account=account)
    stages(recorder)
    assert not _rows(app, "SELECT 1 FROM weekly_usage_snapshots "
                          "WHERE five_hour_window_key = ?",
                     (_key(_SUCCESSOR),)), (
        "non-vacuity: the heal wrote no snapshot of its window")
    live_block = _assert_joined(app, key, _SUCCESSOR, "live")
    live = m19._logical_state(app)
    for replay in _APPLY_ONLY:
        m19._drive_replay(app, monkeypatch, replay)
        block = _assert_joined(app, key, _SUCCESSOR, replay)
        assert block["is_closed"] == 0 and block["journal_id"] is None, block
        for column in ("first_observed_at_utc", "block_start_at",
                       "five_hour_resets_at", "seven_day_pct_at_block_start",
                       "created_at_utc", "last_observed_at_utc",
                       "final_five_hour_percent",
                       "seven_day_pct_at_block_end"):
            assert block[column] == live_block[column], (replay, column)
        if whole_state:
            m19._assert_same(live, m19._logical_state(app))


def _rebuild(app, monkeypatch):
    m19._drive_replay(app, monkeypatch, "rebuild")


def _evts(kind=None):
    return [r for r in m19._journal_records()
            if r.get("t") == "evt"
            and (kind is None or (r.get("payload") or {}).get("kind") == kind)]


def _opening_id(account_key, reset):
    [record] = [r for r in _evts("five_hour_block_open")
                if r["payload"]["account_key"] == account_key
                and r["payload"]["five_hour_window_key"] == _key(reset)]
    return record["id"]


def _correct(app, actions):
    """Append one completed correction batch (``actions``: ``(id, payload)``,
    a None payload tombstoning the id) above each id's effective revision."""
    import _cctally_journal as jr
    import _lib_journal as J
    selection = J.resolve_effective_events(m19._journal_records())
    at = m19._iso(_NOW + 30)
    rows = []
    for event_id, payload in actions:
        rows.append({
            "action": "tombstone" if payload is None else "replace",
            "id": event_id, "rev": selection.by_id[event_id].rev + 1,
            "at": at, "payload": payload})
    jr.append_records(J.make_correction_batch(
        batch_id=f"test-956:{rows[0]['id']}:{rows[0]['rev']}",
        family="test-956", at=at, actions=rows))


def _without_openings(patch):
    """Record as a binary before opening facts did (legacy, residual R4):
    block creation writes no `five_hour_block_openings` row. Patched in the
    globals of the block writer the pipeline actually calls (the module
    `load_script` bound), not a possibly different import of it."""
    writer = sys.modules["cctally"].maybe_update_five_hour_block
    patch.setitem(writer.__globals__, "_insert_five_hour_block_opening",
                  lambda *args, **kwargs: None)


def test_956_a_crashed_creating_cycle_replays_its_opening_before_its_milestones(
        monkeypatch, tmp_path):
    """Detects a crash replay that folds a new block's five-hour milestones
    before any block row exists (finding P1-2): the creating cycle appended
    its `five_hour_block_open` and milestone evts and crashed before commit;
    the next ordinary ingest's step 4a replays them (the opening at order 35
    materializes the block before the milestones at 60) and step 4b re-runs
    the observation. `block_id` is real after the recovery and after a
    rebuild."""
    ns = load_script()
    import _cctally_journal as jr  # after load_script: the module it bound
    app, r, key = _start(ns, monkeypatch, tmp_path, historical=True)
    r.cli("W0", 0, 40, 30, _CLOSE)

    crashed = []

    def crash(conn, segment, offset):
        crashed.append((segment, offset))
        raise RuntimeError("simulated crash before commit")

    # The crash escapes the recorder; its observation stays appended for the
    # next ingest.
    with monkeypatch.context() as patch:
        patch.setattr(jr, "_write_cursor", crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            r.cli("W1", 2, 40, 30, _SUCCESSOR)
    assert crashed, "non-vacuity: the creating cycle reached its commit"
    assert _block(app, key, _SUCCESSOR) is None, "the cycle rolled back"
    assert _opening_id(key, _SUCCESSOR), "non-vacuity: the opening was appended"
    assert any(e["payload"]["five_hour_window_key"] == _key(_SUCCESSOR)
               for e in _evts("five_hour_milestone")), (
        "non-vacuity: the window's milestone was appended")
    jr.run_stats_ingest(mode="authoritative")
    _assert_joined(app, key, _SUCCESSOR, "recovered")
    recovered = m19._logical_state(app)
    _rebuild(app, monkeypatch)
    _assert_joined(app, key, _SUCCESSOR, "rebuilt")
    m19._assert_same(recovered, m19._logical_state(app))


def test_956_a_closed_fact_wins_over_its_opening(monkeypatch, tmp_path):
    """Detects an opening fact overriding the block's later close: the
    heal-opened block is closed by a successor window's reading, and after
    a rebuild it is the `five_hour_block_close` fact (closed, its journal
    id), not the opening's open projection, while the opening fact itself
    is retained."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, historical=True)
    _heal_cli(r)
    # After the healed window's reset, a reading of the next window.
    r.cli("W2", _SUCCESSOR - _NOW + 60, 41, 5, _SUCCESSOR + 5 * 3600)
    live = m19._logical_state(app)
    closed = _block(app, key, _SUCCESSOR)
    assert closed["is_closed"] == 1 and closed["journal_id"], closed
    _rebuild(app, monkeypatch)
    rebuilt = _block(app, key, _SUCCESSOR)
    assert (rebuilt["is_closed"], rebuilt["journal_id"]) == (
        1, closed["journal_id"]), rebuilt
    assert _rows(app, "SELECT 1 FROM five_hour_block_openings "
                      "WHERE account_key = ? AND five_hour_window_key = ?",
                 (key, _key(_SUCCESSOR))), "the opening fact is retained"
    m19._assert_same(live, m19._logical_state(app))


def _utc(epoch):
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def _milestone(app, account_key, reset, threshold):
    [row] = _rows(app, "SELECT * FROM five_hour_milestones "
                       "WHERE account_key = ? AND five_hour_window_key = ? "
                       "AND percent_threshold = ?",
                  (account_key, _key(reset), threshold))
    return row


# --------------------------------------------------------------------------
# #876: a newly closed block counts its window through the end, once. The
# close carries the digests of the requests it counted.
# --------------------------------------------------------------------------


def _digests(count, prefix="m"):
    import _lib_five_hour_close as K
    return [K.member_digest(f"{prefix}{i}", f"r{i}") for i in range(count)]


def test_876_a_membership_narrows_before_it_drops_a_request():
    """Detects a close that forgets which requests it counted although a
    narrower digest would have fitted, and one that hides the loss: the width
    falls from 8 to 5 bytes only when the record refuses it, then the oldest
    requests go and `count` still states how many were counted."""
    import _lib_five_hour_close as K
    newest_first = _digests(40)
    size = lambda doc: len(doc["digests"])  # noqa: E731
    full = K.fit_members(newest_first, lambda doc: True)
    assert (full["width"], full["count"]) == (8, 40)
    limit = size(full) - 1
    narrowed = K.fit_members(newest_first, lambda doc: size(doc) <= limit)
    assert narrowed["width"] == 7 and K.decode_members(narrowed).complete
    # Room for ten 5-byte digests only.
    cut = K.fit_members(newest_first, lambda doc: size(doc) <= 68)
    members = K.decode_members(cut)
    assert (cut["width"], cut["count"]) == (5, 40) and not members.complete
    assert len(members.digests) == 10
    assert all(members.holds(d) for d in newest_first[:10])
    assert not any(members.holds(d) for d in newest_first[10:])
    assert K.fit_members(newest_first, lambda doc: False) is None


def test_876_an_unkeyed_request_has_no_digest_and_an_empty_membership_is_valid():
    """Detects an unkeyed entry making a membership look incomplete, and a
    valid empty membership read as a damaged one."""
    import _lib_five_hour_close as K
    assert K.member_digest("m", None) is None
    assert K.member_digest(None, "r") is None
    # The separator keeps ("a", "bc") and ("ab", "c") apart.
    assert K.member_digest("a", "bc") != K.member_digest("ab", "c")
    empty = K.decode_members(K.fit_members([], lambda doc: True))
    assert empty.count == 0 and empty.complete


@pytest.mark.parametrize("damage", [
    {"digests": "not base64!"}, {"digests": "AAAA"}, {"digests": None},
    {"width": 4}, {"width": 9}, {"width": True}, {"count": 1}, {"count": -1},
    {"count": "2"}, {"missing": "width"}, {"missing": "count"},
    {"missing": "digests"}])
def test_876_a_damaged_membership_is_refused(damage):
    """Detects a damaged journal line read as a smaller membership, which
    would let the next block count its requests again."""
    import _lib_five_hour_close as K
    doc = K.fit_members(_digests(2), lambda doc: True)
    assert K.decode_members(doc) is not None
    doc = {**doc, **damage}
    doc.pop(doc.pop("missing", None), None)
    assert K.decode_members(doc) is None
    assert K.decode_members(None) is None


@pytest.mark.parametrize("elapsed, due", [(599, False), (600, True), (601, True)])
def test_876_a_block_is_due_ten_minutes_after_its_reset(elapsed, due):
    """Detects a close before the settlement time, which would omit requests
    still being written."""
    import _lib_five_hour_close as K
    assert K.is_due(_CLOSE, _CLOSE + elapsed) is due


def _without_close_policy(patch):
    """Record as a binary before #876 did: no close-policy marker."""
    import _lib_journal
    real = _lib_journal.make_obs

    def make_obs(**kwargs):
        payload = dict(kwargs.get("payload") or {})
        payload.pop("five_hour_close_policy", None)
        return real(**{**kwargs, "payload": payload})

    patch.setattr(_lib_journal, "make_obs", make_obs)


#: The window's end and the first reading that may close it, in schedule
#: seconds (from `_NOW`).
_END = _CLOSE - _NOW
_SETTLED = m19._SETTLED
_OVERLAP = m19._OVERLAP_RESET


def _spend(app, account_key, *requests, source="B"):
    """Commit requests the way a transcript sync does, through the cache's
    real upsert: ``(name, at, tokens[, model])``, where ``tokens`` is the
    output count or ``(input, output, cache create, cache read)``. A later
    call with a known name is that request's newer version. A None name is an
    unkeyed entry."""
    import _cctally_cache as cc
    cache = app.open_cache_db()
    try:
        offset = cache.execute(
            "SELECT COALESCE(MAX(line_offset), 999) FROM session_entries"
        ).fetchone()[0]
        for name, at, tokens, *model in requests:
            offset += 1
            stamp = m19._iso(_NOW + at) if at is not None else None
            counts = ((m19._ENTRY_INPUT, tokens, 0, 0)
                      if isinstance(tokens, int) else tokens)
            cache.execute(cc.SESSION_ENTRY_UPSERT_SQL, (
                f"/retained/{source}/session.jsonl", offset, stamp,
                model[0] if model else m19._ENTRY_MODEL,
                None if name is None else f"msg-{name}",
                None if name is None else f"req-{name}",
                *counts, None, None, None, None, None, offset, stamp,
                account_key))
        cache.commit()
    finally:
        cache.close()


def _outputs(*tokens):
    """``(output tokens, USD)`` of plain requests with these outputs."""
    return sum(tokens), sum(
        m19._ENTRY_INPUT * 3 + count * 15 for count in tokens) / 1e6


def _expect_usage(app, account_key, reset, *tokens, closed=True):
    """The block counts exactly the plain requests with these outputs, in its
    totals and in both child sets."""
    block = _block(app, account_key, reset)
    assert block is not None and block["is_closed"] == int(closed), block
    output, usd = _outputs(*tokens)
    assert block["total_output_tokens"] == output, block
    assert block["total_cost_usd"] == pytest.approx(usd, abs=1e-9), block
    for table in ("five_hour_block_models", "five_hour_block_projects"):
        [child] = _rows(
            app, f"SELECT SUM(output_tokens) AS output, SUM(cost_usd) AS usd "
                 f"FROM {table} WHERE block_id = ?", (block["id"],))
        assert (child["output"] or 0) == output, (table, child)
        assert (child["usd"] or 0) == pytest.approx(usd, abs=1e-9), (
            table, child)
    return block


def _record_named(coordinate):
    """The journal record that starts at a close's ``closedBy`` position."""
    import _cctally_core as core
    import _lib_journal as J
    raw = (core.JOURNAL_DIR / coordinate["segment"]).read_bytes()
    line = raw[coordinate["offset"]:].split(b"\n", 1)[0]
    return J.decode_line(line)


def _close_event(account_key, reset):
    [event] = [e for e in _evts("five_hour_block_close")
               if e["payload"]["account_key"] == account_key
               and e["payload"]["five_hour_window_key"] == _key(reset)]
    return event


def _weekly_only(app, r, label, at, weekly, *, batched=False):
    import argparse
    import _cctally_statusline as sl
    args = argparse.Namespace(
        percent=weekly, resets_at=str(_NOW + 3 * 86400),
        five_hour_percent=None, five_hour_resets_at=None, source="statusline")
    r._run(label, at, lambda: app.record_usage_bound(
        args, binding=sl._capture_binding(), nudge_dashboard=False),
        during=None, skip_ingest=batched)


@pytest.mark.parametrize("trigger", ["successor"])
def test_876_a_close_counts_the_usage_after_the_last_reading(
        monkeypatch, tmp_path, trigger):
    """Detects the reported loss (#876): 158 requests before a block's last
    reading and 29 after it, of which the close used to keep only the first
    158. The block closes 600 s after its reset and not one second earlier,
    on a new window's reading, on one that changes nothing and on one without
    a five-hour value. A request exactly at the reset belongs to the next
    window, and the percentage keeps its own time."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    before = [(f"before-{i}", -600 + i, 100 + i) for i in range(158)]
    after = [(f"after-{i}", 1 + i * 20, 1000 + i) for i in range(28)]
    after.append(("last-second", _END - 1, 1028))
    outside = [("at-reset", _END, 50_000), ("next", _END + 60, 60_000)]
    _spend(app, key, *before)
    r.bound("last", 0, 40, 30, _CLOSE)
    _spend(app, key, *after, *outside)

    r.bound("early", _SETTLED - 1, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, *(row[2] for row in before), closed=False)
    if trigger == "successor":
        r.bound("close", _SETTLED, 41, 6, _SUCCESSOR)
    elif trigger == "unchanged":
        r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    else:
        _weekly_only(app, r, "close", _SETTLED, 41)
    block = _expect_usage(
        app, key, _CLOSE, *(row[2] for row in before + after))
    assert m19._epoch(block["last_observed_at_utc"]) == _NOW
    assert (block["final_five_hour_percent"],
            block["seven_day_pct_at_block_end"]) == (30, 40)
    assert m19._epoch(block["last_updated_at_utc"]) == _NOW + _SETTLED

    import _lib_five_hour_close as K
    stored = json.loads(block["pricing_provenance_json"])
    assert stored["costBasis"] == "windowEnd"
    assert not {"members", "closedBy"} & set(stored), stored
    pricing = _close_event(key, _CLOSE)["payload"]["_pricing"]
    assert pricing["costBasis"] == "windowEnd"
    members = K.decode_members(pricing["members"])
    assert members.complete and members.count == 187
    assert set(members.digests) == {
        K.member_digest(f"msg-{row[0]}", f"req-{row[0]}")
        for row in before + after}
    assert _record_named(pricing["closedBy"]) == r.obs["close"]
    assert pricing["closedBy"]["id"] == r.obs["close"]["id"]


# -- #882: a crossing above the close it belongs to -------------------------


def _worth(micro_usd):
    """Token counts of one claude-haiku-4-5 request priced at exactly
    ``micro_usd`` (output 5, input 1, cache write 1.25, cache read 0.1)."""
    twentieths = round(micro_usd * 20)
    create = next(n for n in range(4) if (twentieths - 25 * n) % 2 == 0)
    tenths = (twentieths - 25 * create) // 2
    output, rest = divmod(tenths, 50)
    return (rest // 10, output, create, rest % 10)


HAIKU = "claude-haiku-4-5"


def close_a_moved_request(monkeypatch, tmp_path, arrival, *, now, window,
                          threshold, others_usd, model, partial, final):
    """Cross ``threshold`` at ``now`` while a request is partial, then close
    its block, and expect the crossing to keep its amount and the close to
    count the request's final version once. ``partial`` and ``final`` are
    ``(offset, token counts, USD)``."""
    monkeypatch.setattr(m19, "NOW", now)
    monkeypatch.setattr(sys.modules[__name__], "_NOW", now)
    end = window - now
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    if arrival == "fixed-time":
        final = (partial[0], *final[1:])
    elif arrival == "finalized-first":
        partial = (partial[0], *final[1:])
        final = partial
    _spend(app, key, ("others", -600, _worth(others_usd * 1e6), HAIKU),
           ("request", *partial[:2], model))
    r.bound("crossing", 0, 40, threshold, window)
    _spend(app, key, ("request", *final[:2], model))
    # The last reading: the old rule computed the block again here.
    r.bound("last", 1, 40, threshold + 0.5, window)
    r.bound("close", end + 600, 41, 1, window + 5 * 3600)

    assert _milestone(app, key, window, threshold)["block_cost_usd"] == (
        pytest.approx(others_usd + partial[2], abs=1e-9))
    block = _block(app, key, window)
    assert block["is_closed"] == 1
    assert block["total_cost_usd"] == pytest.approx(
        others_usd + final[2], abs=1e-9)
    for table in ("five_hour_block_models", "five_hour_block_projects"):
        children = _rows(app, f"SELECT cost_usd FROM {table} "
                              "WHERE block_id = ?", (block["id"],))
        assert sum(c["cost_usd"] for c in children) == pytest.approx(
            others_usd + final[2], abs=1e-9), table


ARRIVALS = ["moved", "finalized-first", "fixed-time"]


@pytest.mark.parametrize("arrival", ARRIVALS[:1])
def test_876_a_close_counts_the_final_version_of_a_moved_request(
        monkeypatch, tmp_path, arrival):
    """Detects a close that loses a request whose final version carries a
    later timestamp than the block's last reading (#882), leaving the block
    below its own recorded crossing. The two controls, a request final before
    the crossing and one whose final keeps its timestamp, were always
    counted."""
    close_a_moved_request(
        monkeypatch, tmp_path, arrival, now=_NOW, window=_CLOSE, threshold=20,
        others_usd=50.0, model=HAIKU,
        partial=(-30, (1000, 100, 0, 0), 0.0015),
        final=(60, (1000, 2000, 0, 0), 0.011))


# -- counting once ----------------------------------------------------------


def test_876_a_request_that_crossed_the_reset_before_the_close_counts_once(
        monkeypatch, tmp_path, capsys):
    """Detects a request counted by two blocks, or by none, when its final
    version crosses the reset while the first block still waits: it belongs
    to the window that holds its final timestamp."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("stays", -20, 10), ("moves", -10, 20))
    r.bound("last", 0, 40, 30, _CLOSE)
    _spend(app, key, ("moves", _END + 60, 8000))
    r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    r.bound("later", _END + 5 * 3600 + 600, 42, 1, _SUCCESSOR + 5 * 3600)
    live = _full_state(app)
    for label in ("live", "rebuilt", "rederived"):
        if label == "rebuilt":
            _rebuild(app, monkeypatch)
        elif label == "rederived":
            _rederived(app, capsys)
            assert _corrections(*_FIVE_HOUR_KINDS) == {}
        for family in _BLOCK_FAMILIES:
            assert _full_state(app)[family] == live[family], (label, family)
        _expect_usage(app, key, _CLOSE, 10)
        _expect_usage(app, key, _SUCCESSOR, 8000)


@pytest.mark.parametrize("hours", [1])
def test_876_a_request_that_moves_after_its_close_is_not_counted_again(
        monkeypatch, tmp_path, capsys, hours):
    """Detects a request counted twice (#876 spec 4.5): a closed block
    counted its partial version, and the final version then moves into a
    later window. That window's close and its crossings leave the request
    out, also when it moved by more than the day an open block looks back,
    and so do a rebuild, a rederive and a completion that recovers the
    crossing from a cycle that never derived it."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    moved_to = hours * 3600
    later = _CLOSE + 5 * 3600 * (moved_to // (5 * 3600) + 1)
    _spend(app, key, ("moves", -10, 20))
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 20)
    _spend(app, key, ("moves", _END + moved_to, 8000),
           ("own", _END + moved_to + 10, 30))
    r.bound("crossing", _END + moved_to + 60, 42, 7, later)
    _output, own_usd = _outputs(30)
    assert _milestone(app, key, later, 7)["block_cost_usd"] == (
        pytest.approx(own_usd, abs=1e-9))
    if hours == 1:
        _expect_usage(app, key, later, 30, closed=False)
    r.bound("later", later - _NOW + 600, 43, 1, later + 5 * 3600)
    _expect_usage(app, key, _CLOSE, 20)
    _expect_usage(app, key, later, 30)
    live = _full_state(app)
    _rebuild(app, monkeypatch)
    m19._assert_same(live, _full_state(app))
    blocks = _block_state(app)
    _rederived(app, capsys)
    assert _corrections(*_FIVE_HOUR_KINDS) == {}
    m19._assert_same(blocks, _block_state(app))
    # The first reading is owed too, so the completion replays the close.
    _forget(r.obs["last"])
    _forget(r.obs["crossing"])
    _lose_index(app, monkeypatch)
    assert _milestone(app, key, later, 7)["block_cost_usd"] == (
        pytest.approx(own_usd, abs=1e-9))
    _expect_usage(app, key, _CLOSE, 20)
    _expect_usage(app, key, later, 30)


def _insert_block(conn, block_id, window_key, *, closed=1):
    stamp, reset = m19._iso(window_key - 60), m19._iso(window_key)
    conn.execute(
        "INSERT INTO five_hour_blocks (id, account_key, five_hour_window_key, "
        "five_hour_resets_at, block_start_at, first_observed_at_utc, "
        "last_observed_at_utc, final_five_hour_percent, created_at_utc, "
        "last_updated_at_utc, is_closed, pricing_provenance_json) "
        "VALUES (?, 'a', ?, ?, ?, ?, ?, 1.0, ?, ?, ?, ?)",
        (block_id, window_key, reset, m19._iso(window_key - 5 * 3600), stamp,
         stamp, stamp, stamp, closed, '{"costBasis": "windowEnd"}'))


def _hold(conn, block_id, *names, width=8):
    """Store a close's membership through its one production writer."""
    import _cctally_five_hour_close as close
    import _lib_five_hour_close as K
    members = K.MemberSet(width, len(names), tuple(sorted(
        K.member_digest(name, "r")[:width] for name in names)))
    close.replace_block_members(conn, block_id, {
        "payload": {"_pricing": {"members": K.encode_members(members)}}})


def test_876_held_requests_follow_every_change_of_a_cycle(
        monkeypatch, tmp_path):
    """Detects a request counted twice, or by no block, because a total read
    a membership that is no longer the stored one: after each change below
    the answer equals decoding every closed block again, whoever made the
    change, for a crossing and for an open projection, and its key is the one
    a fresh cycle computes."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    import _cctally_five_hour_close as close
    import _cctally_journal as jr
    import _lib_five_hour_close as K
    app = sys.modules["cctally"]
    conn, other = app.open_db(), app.open_db()
    names = "abcdefgh"
    first, day = _key(_CLOSE), 24 * 3600
    windows = {1: first, 2: first + day, 3: first + 2 * day}
    ctx = jr.IngestContext(conn=conn, batch=[])
    keys = []

    def reference(reader, window_key, not_before):
        held, unreadable = set(), []
        for block, key, reset in reader.execute(
                "SELECT id, five_hour_window_key, "
                "       unixepoch(five_hour_resets_at) FROM five_hour_blocks "
                " WHERE is_closed = 1").fetchall():
            if key == window_key or (
                    not_before is not None and reset < not_before):
                continue
            row = reader.execute(
                "SELECT width, requests FROM five_hour_block_members "
                " WHERE block_id = ?", (block,)).fetchone()
            if row is None:
                unreadable.append(key)
                continue
            held.update((row[0], digest)
                        for digest in K.split_digests(row[0], row[1]))
        for key, members in ctx.owed_closes.get("a", ()):
            if members is not None and key != window_key:
                held.update((members.width, d) for d in members.digests)
        return {name for name in names if any(
            K.member_digest(name, "r")[:width] == digest
            for width, digest in held)}, sorted(unreadable)

    def check(reader=conn):
        for window_key in (*windows.values(), first + 9 * day):
            for not_before in (None, first + day):
                asked = {"window_key": window_key, "not_before": not_before}
                got = close.held_requests(reader, ctx, "a", **asked)
                assert ({n for n in names if got.holds(n, "r")},
                        sorted(got.unreadable)) == reference(
                            reader, window_key, not_before), asked
                fresh = jr.IngestContext(
                    conn=reader, batch=[], owed_closes=ctx.owed_closes)
                assert got.key == close.held_requests(
                    reader, fresh, "a", **asked).key, asked
                if not_before is None:
                    keys.append(got.key)

    check()
    _insert_block(conn, 1, windows[1])
    _hold(conn, 1, "a", "b")
    _insert_block(conn, 2, windows[2])
    _hold(conn, 2, "b", "c", width=5)
    _insert_block(conn, 3, windows[3], closed=0)
    check()
    conn.execute("UPDATE five_hour_blocks SET is_closed = 1 WHERE id = 3")
    _hold(conn, 3, "d")
    check()
    ctx.owed_closes = {"a": [
        (windows[1], K.MemberSet(8, 1, (K.member_digest("e", "r"),))),
        (first + 9 * day, None)]}
    check()
    _hold(conn, 1, "b", "f")                      # a correction
    check()
    close.replace_block_members(conn, 2, None)    # damaged, or historical
    check()
    _hold(conn, 2, "b", "c", width=5)
    conn.execute("UPDATE five_hour_blocks SET is_closed = 0 WHERE id = 1")
    check()
    conn.execute("UPDATE five_hour_blocks SET is_closed = 1 WHERE id = 1")
    conn.commit()
    check()
    settled = keys[-1]
    conn.execute("BEGIN IMMEDIATE")
    _hold(conn, 1, "g")
    conn.execute("DELETE FROM five_hour_blocks WHERE id = 3")
    check()
    assert keys[-1] != settled, "non-vacuity: the change reached the key"
    check(other)                                  # not committed yet
    assert keys[-1] == settled
    conn.rollback()
    check()
    assert keys[-1] == settled
    _hold(other, 1, "h")
    other.commit()
    check()
    assert keys[-1] != settled
    conn.close()
    other.close()


# -- whose usage a block counts ---------------------------------------------


@pytest.mark.parametrize("order", [("A", "B")])
def test_876_two_accounts_on_one_window_keep_their_own_usage(
        monkeypatch, tmp_path, order):
    """Detects a block that counts another account's usage of the same
    window, whichever account opened it first, and one account's reading
    closing the other's block."""
    ns = load_script()
    app, r, key_b = _start(ns, monkeypatch, tmp_path, offsets=())
    key_a = m19._identity("A")
    m19._retain_session_input(app, "A", key_a, ())
    keys, tokens = {"A": key_a, "B": key_b}, {"A": 10, "B": 20}
    for name in order:
        m19._identity(name)
        _spend(app, keys[name], (f"{name}-1", -10, tokens[name]),
               (f"{name}-2", 60, tokens[name] + 1), source=name)
        r.bound(f"{name}-last", 0, 40, 30, _CLOSE)
    # B is the active account here or in the second pass, never both at once.
    for name in order:
        m19._identity(name)
        r.bound(f"{name}-close", _SETTLED, 41, 5, _SUCCESSOR)
        _expect_usage(app, keys[name], _CLOSE,
                      tokens[name], tokens[name] + 1)
        other = next(k for k in keys if k != name)
        assert _block(app, keys[other], _CLOSE)["is_closed"] == int(
            name == order[1])


# -- which readings count ---------------------------------------------------


def _crossed(app, account_key, reset):
    return [row["percent_threshold"] for row in _rows(
        app, "SELECT percent_threshold FROM five_hour_milestones "
             "WHERE account_key = ? AND five_hour_window_key = ? "
             "ORDER BY percent_threshold", (account_key, _key(reset)))]


@pytest.mark.parametrize("late", ["past-reset"])
def test_876_a_late_reading_moves_no_block_and_records_no_crossing(
        monkeypatch, tmp_path, late):
    """Detects a stale reading moving a block that now stays open past its
    reset, or recording a crossing its window never had: a reading captured
    at the reset or after the first reading of a newer window does not
    count, also when it reaches the block through the rollover heal. A
    rebuild agrees."""
    ns = load_script()
    import _cctally_journal as jr
    app, r, key = _start(ns, monkeypatch, tmp_path)
    r.bound("last", 0, 40, 30, _CLOSE)
    if late == "past-reset":
        r.bound("late", _END, 41, 33, _CLOSE)
    else:
        r.bound("newer", 30, 41, 1, _OVERLAP)
        with monkeypatch.context() as patch:
            if late == "healed":
                # Weekly-held without a basis: the reading writes no snapshot.
                patch.setattr(jr, "_latest_weekly_basis", lambda *a, **k: None)
            r.bound("late", 60, 39 if late == "healed" else 41, 33, _CLOSE)
    written = _rows(app, "SELECT COUNT(*) AS n FROM weekly_usage_snapshots "
                         "WHERE five_hour_percent = 33")[0]["n"]
    assert written == (0 if late == "healed" else 1), "non-vacuity: the path"
    for label in ("live", "rebuilt"):
        if label == "rebuilt":
            _rebuild(app, monkeypatch)
        block = _block(app, key, _CLOSE)
        assert m19._epoch(block["last_observed_at_utc"]) == _NOW, label
        assert block["final_five_hour_percent"] == 30, label
        assert block["seven_day_pct_at_block_end"] == 40, label
        assert max(_crossed(app, key, _CLOSE)) == 30, label


def test_876_a_window_first_seen_after_its_end_opens_and_closes_at_once(
        monkeypatch, tmp_path):
    """Detects a crossing invented for a window whose first reading arrives
    after its reset, and that window's block left open although the same
    reading is late enough to close it."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("first", -10, 10), ("second", _END + 60, 20))
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("late", _OVERLAP - _NOW + 600, 41, 7, _OVERLAP)
    _expect_usage(app, key, _CLOSE, 10)
    _expect_usage(app, key, _OVERLAP, 20)
    assert _crossed(app, key, _OVERLAP) == []
    live = m19._logical_state(app)
    _rebuild(app, monkeypatch)
    m19._assert_same(live, m19._logical_state(app))


# -- when nothing may close -------------------------------------------------


@contextlib.contextmanager
def _marker(app, written_at):
    """A transcript whose torn read (#1193) still waits, last written at
    ``written_at``."""
    import os
    import _cctally_cache as cc
    waiting = "/retained/B/waiting.jsonl"
    stat = os.stat_result((0o600, 5, 1, 1, 0, 0, 100, 0, 0, 0, 0.0, 0.0, 0.0,
                           0, (_NOW + written_at) * 10**9, 0))
    text = cc._encode_claude_deferred_marker("store", stat, [None] * 8)
    assert cc._decode_claude_deferred_marker(text)["observed"][
        cc._CLAUDE_MARKER_OBSERVED.index("st_mtime_ns")] == (
            (_NOW + written_at) * 10**9), "non-vacuity: a readable marker"
    cache = app.open_cache_db()
    try:
        cache.execute(
            "INSERT INTO session_files (path, size_bytes, mtime_ns, "
            "last_byte_offset, last_ingested_at, session_id, project_path, "
            "deferred_incarnation) VALUES (?,?,?,?,?,?,?,?)",
            (waiting, 100, 1, 100, m19._iso(_NOW), "w", "/retained/B", text))
        cache.commit()
        yield
        cache.execute("DELETE FROM session_files WHERE path = ?", (waiting,))
        cache.commit()
    finally:
        cache.close()


@contextlib.contextmanager
def _after_the_sync(act, *, residual=True):
    """Run ``act`` between a close's certified sync and its pinned read.
    ``residual`` is the walk's expected verdict: the retained transcripts are
    not on disk, so it normally tolerates their orphaned rows."""
    import _cctally_five_hour_close as close
    real, fired = close._certified_sync, []

    def certified(high_water):
        prepared = real(high_water)
        assert prepared is not None, "non-vacuity: the sync was certified"
        assert prepared.residual is residual
        act()
        fired.append(1)
        return prepared

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(close, "_certified_sync", certified)
        yield
    assert fired, "non-vacuity: a close was owed"


@contextlib.contextmanager
def _unreadable_journal():
    """The journal cannot be read while a close is prepared (EPERM, or its
    volume is gone)."""
    import _cctally_five_hour_close as close
    import _cctally_journal as jr
    real, fired = close.prepare_close_source, []

    def denied(*args, **kwargs):
        fired.append(1)
        raise PermissionError(1, "Operation not permitted")

    def prepare(conn=None):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(jr, "_read_range", denied)
            return real(conn)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(close, "prepare_close_source", prepare)
        yield
    assert fired, "non-vacuity: the preparation read the journal"


def _pruned(app):
    def act():
        import _cctally_cache as cc
        cache = app.open_cache_db()
        cache.execute("BEGIN")
        assert cc._delete_claude_session_entries(
            cache, "msg_id = ?", ("msg-after",)) == 1
        cache.commit()
        cache.close()
    return _after_the_sync(act)


_DEFERRALS = {
    "torn-transcript": lambda app: _marker(app, _END - 60),
    "unreadable-journal": lambda app: _unreadable_journal(),
    "pruned-usage": _pruned,
}


@pytest.mark.parametrize("case", sorted(_DEFERRALS))
def test_876_a_block_waits_until_its_usage_is_certainly_complete(
        monkeypatch, tmp_path, case):
    """Detects a block closed for good with usage missing: another process
    holds the cache, a transcript of the window waits to be read again, one
    changed while it was read, the cache was wiped or pruned right after the
    sync, or the journal could not be read to see whether a close is due
    (which must not lose the reading either). The block stays pending, also
    through a rebuild, and the next healthy reading closes it."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20))
    if case == "wiped-cache":
        # An empty transcript row is no orphan, so the walk is complete and
        # only its missing verdict can reveal the wipe.
        cache = app.open_cache_db()
        cache.execute("UPDATE session_files SET size_bytes = 0")
        cache.commit()
        cache.close()
    r.bound("last", 0, 40, 30, _CLOSE)
    with _DEFERRALS[case](app):
        r.bound("deferred", _SETTLED, 41, 5, _SUCCESSOR)
        assert _block(app, key, _CLOSE)["is_closed"] == 0
    assert not _evts("five_hour_block_close")
    if case in ("wiped-cache", "pruned-usage"):
        _spend(app, key, ("before", -10, 10), ("after", 60, 20))
    _rebuild(app, monkeypatch)
    assert _block(app, key, _CLOSE)["is_closed"] == 0, "a rebuild waits too"
    r.bound("retry", _SETTLED + 60, 41, 6, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, 20)


def test_876_a_torn_transcript_older_than_the_window_does_not_hold_it_back(
        monkeypatch, tmp_path):
    """Detects one abandoned torn transcript keeping every later block
    pending: a file last written before the window opened holds none of its
    usage."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10))
    r.bound("last", 0, 40, 30, _CLOSE)
    with _marker(app, _END - 5 * 3600 - 1):
        r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10)


# -- an interrupted cycle ---------------------------------------------------


# -- the change of rule -----------------------------------------------------


def test_876_an_open_block_without_an_opening_closes_on_its_successor(
        monkeypatch, tmp_path):
    """Detects an older release's open block lost by a rebuild: without an
    opening record only the latest window can be recovered, so such a block
    still closes when its successor arrives."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10))
    with monkeypatch.context() as patch:
        _without_close_policy(patch)
        _without_openings(patch)
        r.bound("old", 0, 40, 30, _CLOSE)
    r.bound("marked", 30, 41, 1, _OVERLAP)
    block = _expect_usage(app, key, _CLOSE, 10)
    assert "costBasis" not in json.loads(block["pricing_provenance_json"])
    live = m19._logical_state(app)
    _rebuild(app, monkeypatch)
    m19._assert_same(live, m19._logical_state(app))


# -- the frozen membership --------------------------------------------------


def _members(app):
    return _rows(app, "SELECT b.five_hour_window_key AS window, m.width, "
                      "m.count, m.requests FROM five_hour_block_members m "
                      "JOIN five_hour_blocks b ON b.id = m.block_id "
                      "ORDER BY b.five_hour_window_key")


def _closed_with(ns, monkeypatch, tmp_path, *requests):
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, *requests)
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    return app, r, key


@pytest.mark.parametrize("damage", ["index"])
def test_876_a_lost_membership_names_the_command_that_restores_it(
        monkeypatch, tmp_path, capsys, damage):
    """Detects an account whose blocks stop closing without a message that
    says why, or with one that promises a repair that does not work: a rebuild
    restores a membership only the index lost, and one the journal itself
    lost keeps the later blocks open rather than count a request twice."""
    ns = load_script()
    app, r, key = _closed_with(ns, monkeypatch, tmp_path, ("a", -10, 10),
                               ("later", _END + 60, 20))
    if damage == "index":
        conn = app.open_db()
        assert conn.execute(
            "DELETE FROM five_hour_block_members").rowcount == 1
        conn.commit()
        conn.close()
    else:
        event = _close_event(key, _CLOSE)
        _correct(app, [(event["id"], dict(event["payload"], _pricing=dict(
            event["payload"]["_pricing"], members="damaged")))])
        _rebuild(app, monkeypatch)
    capsys.readouterr()
    r.bound("due", _END + 5 * 3600 + 600, 42, 1, _SUCCESSOR + 5 * 3600)
    [note] = [line for line in capsys.readouterr().err.splitlines()
              if "which requests it counted" in line]
    assert str(_key(_CLOSE)) in note
    assert "If only stats.db lost that record, `cctally db rebuild --db stats`" in note
    assert _block(app, key, _SUCCESSOR)["is_closed"] == 0
    _rebuild(app, monkeypatch)
    r.bound("retry", _END + 5 * 3600 + 660, 42, 2, _SUCCESSOR + 5 * 3600)
    if damage == "index":
        _expect_usage(app, key, _SUCCESSOR, 20)
    else:
        assert _block(app, key, _SUCCESSOR)["is_closed"] == 0


# -- while another process syncs --------------------------------------------


# -- one close on every path -------------------------------------------------


_BLOCK_FAMILIES = ("five_hour_blocks", "five_hour_block_models",
                   "five_hour_block_projects", "five_hour_milestones",
                   "five_hour_block_members")


def _full_state(app):
    """The compared families plus each closed block's stored membership."""
    return {**m19._logical_state(app), "five_hour_block_members": sorted(
        json.dumps({**row, "requests": row["requests"].hex()}, sort_keys=True)
        for row in _members(app))}


def _block_state(app, *resets):
    """Every five-hour family, or only its rows of the windows ``resets``."""
    state = _full_state(app)
    keys = {_key(reset) for reset in resets}
    out = {}
    for family in _BLOCK_FAMILIES:
        rows = [json.loads(row) for row in state[family]]
        out[family] = [
            json.dumps(row, sort_keys=True) for row in rows
            if not keys or row.get("five_hour_window_key",
                                   row.get("window")) in keys]
    assert out["five_hour_blocks"], "non-vacuity: the windows have blocks"
    return out


def _rederived(app, capsys):
    """Apply one production rederive; returns its report."""
    capsys.readouterr()
    args = app.build_parser().parse_args(
        ["db", "rederive", "--family", "claude-usage", "--yes", "--json"])
    code = args.func(args)
    out = capsys.readouterr().out
    assert code == 0, out
    return json.loads(out)


def _corrections(*kinds):
    """The newest correction of each id, of these event kinds or of all."""
    kind_of = {r["id"]: (r.get("payload") or {}).get("kind")
               for r in m19._journal_records() if r.get("t") == "evt"}
    return {r["id"]: r for r in m19._journal_records()
            if r.get("t") == "correction"
            and (not kinds or kind_of.get(r["id"]) in kinds)}


_FIVE_HOUR_KINDS = ("five_hour_block_open", "five_hour_block_close",
                    "five_hour_milestone")


def _append_again(app, monkeypatch, record, at, *, ingest):
    """The same journal line at a second position."""
    import _cctally_journal as jr
    jr.append_record(json.loads(json.dumps(record)))
    m19._tick(monkeypatch, at)
    if ingest:
        jr.run_stats_ingest(mode="authoritative")


def _lose_index(app, monkeypatch):
    """The index is gone; a rebuild completes whatever the journal owes."""
    app._cctally_core.DB_PATH.unlink()
    _rebuild(app, monkeypatch)


def _forget(observation):
    """Blank the snapshot and crossings ``observation`` caused out of the
    journal, as when its cycle never derived it. Every other line keeps its
    offset, which a close's ``closedBy`` names."""
    import _cctally_core as core
    import _lib_journal as J
    snapshot, dropped = f"sa:{observation['id']}", 0
    for segment in sorted(core.JOURNAL_DIR.glob("observations-*.jsonl")):
        lines = []
        for raw in segment.read_bytes().splitlines(keepends=True):
            record = J.decode_line(raw.rstrip(b"\n")) or {}
            if record.get("t") == "evt" and snapshot in (
                    record["id"], (record.get("payload") or {}).get(
                        "usage_snapshot_ref")):
                dropped += 1
                raw = b" " * (len(raw) - 1) + b"\n"
            lines.append(raw)
        segment.write_bytes(b"".join(lines))
    assert dropped >= 2, "non-vacuity: a snapshot and a crossing are gone"


def _next_revision():
    """A date after this version's own prices, whenever those are from."""
    import _lib_pricing as pricing
    return str(dt.date.fromisoformat(pricing.PRICING_SNAPSHOT_DATE)
               + dt.timedelta(days=1))


def _cards(monkeypatch, **cards):
    """Install a pricing revision with these claude cards added or changed."""
    import _lib_pricing as pricing
    present = pricing.current_pricing_snapshot()
    revision = repricing._pricing_revision(
        pricing, date=_next_revision(), claude_prices={
            **present.claude_pricing, **{
                name.replace("_", "-"): card for name, card in cards.items()}})
    monkeypatch.setattr(
        pricing, "current_pricing_snapshot", lambda: revision)


def _doubled_cards(monkeypatch):
    import _lib_pricing as pricing
    card = pricing.current_pricing_snapshot().claude_pricing[m19._ENTRY_MODEL]
    _cards(monkeypatch, **{m19._ENTRY_MODEL: {
        name: value * 2 for name, value in card.items()}})


def _deferred_then_closed(ns, monkeypatch, home, *, trigger, owed=False):
    """A due reading that could not close the block, a delayed reading of the
    old window that crosses a percent, and the reading that closes it:
    ``earlier-capture`` is captured before the deferred one and has a copy at
    a later position; ``copy`` is the deferred reading itself, appended a
    second time. ``owed`` leaves a last reading in the journal, underived,
    and loses the index."""
    home.mkdir(exist_ok=True)
    app, r, key = _start(ns, monkeypatch, home, offsets=())
    import _cctally_journal as jr
    app.CONFIG_PATH.write_text(json.dumps({"alerts": {
        "enabled": True, "five_hour_thresholds": [30, 32]}}))
    monkeypatch.setattr(jr, "ALERT_DISPATCHER", lambda alerts: None)
    _spend(app, key, ("before", -10, 10), ("between", 60, 20),
           ("after", 200, 40), ("next", _END + 30, 80))
    r.bound("last", 0, 40, 30, _CLOSE)
    with _marker(app, _END - 60):
        r.bound("deferred", _SETTLED + 60, 41, 5, _SUCCESSOR)
    r.bound("delayed", 100, 40, 32, _CLOSE)
    assert _block(app, key, _CLOSE)["is_closed"] == 0, "non-vacuity"
    if trigger == "copy":
        _append_again(app, monkeypatch, r.obs["deferred"], _SETTLED + 90,
                      ingest=True)
    else:
        r.bound("trigger", _SETTLED, 41, 4, _SUCCESSOR)
        _append_again(app, monkeypatch, r.obs["trigger"], _SETTLED + 90,
                      ingest=False)
    assert _block(app, key, _CLOSE)["is_closed"] == 1, "non-vacuity"
    r.bound("owed", _SETTLED + 120, 41, 6, _SUCCESSOR, batched=owed)
    if owed:
        _lose_index(app, monkeypatch)
    return app, r, key


@pytest.mark.parametrize("trigger", ["earlier-capture"])
def test_876_live_rebuild_completion_and_rederive_agree_on_a_close(
        monkeypatch, tmp_path, capsys, trigger):
    """Detects a replay that loses a window-end close, moves it to another
    observation or to another position of the same one, or prices, attributes
    or dates it anew: parents, children, members, crossings and alert latches
    equal live after a rebuild, after a rederive and after a completion from
    a lost index, and the rederive plans nothing."""
    ns = load_script()
    app, _r, key = _deferred_then_closed(
        ns, monkeypatch, tmp_path / "live", trigger=trigger)
    live = _full_state(app)
    block = _expect_usage(app, key, _CLOSE, 10, 20, 40)
    assert block["final_five_hour_percent"] == 32
    closed_at = block["last_updated_at_utc"]
    assert _crossed(app, key, _CLOSE)[-1] == 32
    assert _milestone(app, key, _CLOSE, 32)["alerted_at"], "non-vacuity"
    _rebuild(app, monkeypatch)
    m19._assert_same(live, _full_state(app))
    assert _rederived(app, capsys)["status"] == "no-op", _corrections()
    m19._assert_same(live, _full_state(app))
    assert _block(app, key, _CLOSE)["last_updated_at_utc"] == closed_at

    app, _r, key = _deferred_then_closed(
        ns, monkeypatch, tmp_path / "completed", trigger=trigger, owed=True)
    m19._assert_same(live, _full_state(app))
    assert _block(app, key, _CLOSE)["last_updated_at_utc"] == closed_at


@pytest.mark.parametrize("change", ["cards"])
def test_876_a_replay_never_computes_a_close_again(
        monkeypatch, tmp_path, capsys, change):
    """Detects a closed block repriced at today's cards, or shrunk to the
    usage the cache still holds: after either change, a rebuild, a completion
    and an applied rederive leave the block, its members and its crossings as
    live recorded them, and a second rederive plans nothing."""
    ns = load_script()
    app, r, key = _deferred_then_closed(
        ns, monkeypatch, tmp_path, trigger="earlier-capture")
    closed = _block_state(app, _CLOSE)
    if change == "cards":
        _doubled_cards(monkeypatch)
    else:
        cache = app.open_cache_db()
        assert cache.execute("DELETE FROM session_entries WHERE msg_id = ?",
                             ("msg-between",)).rowcount == 1
        cache.commit()
        cache.close()
    r.bound("owed", _SETTLED + 180, 41, 7, _SUCCESSOR, batched=True)
    _lose_index(app, monkeypatch)
    assert _crossed(app, key, _SUCCESSOR)[-1] == 7, "non-vacuity: completed"
    m19._assert_same(closed, _block_state(app, _CLOSE))
    _rederived(app, capsys)
    m19._assert_same(closed, _block_state(app, _CLOSE))
    assert _rederived(app, capsys)["status"] == "no-op"


def test_876_a_rederive_restores_a_closes_readings_and_keeps_its_money(
        monkeypatch, tmp_path, capsys):
    """Detects a rederive that cannot repair a close's readings, or restates
    its money, membership or clocks while it does: a wrong final percent is
    corrected once, everything else in the record stays, and the trigger is
    not needed for it."""
    ns = load_script()
    app, _r, key = _closed_with(
        ns, monkeypatch, tmp_path, ("a", -10, 10), ("b", 60, 20))
    event = _close_event(key, _CLOSE)
    lost = json.loads(json.dumps(event["payload"]))
    lost["_pricing"]["closedBy"]["id"] = "an-observation-never-replayed"
    _correct(app, [(event["id"], {**lost, "final_five_hour_percent": 77.0})])
    _doubled_cards(monkeypatch)
    _rederived(app, capsys)
    [action] = _corrections("five_hour_block_close").values()
    assert action["batch"].startswith("rederive:"), "non-vacuity: corrected"
    assert (action["at"], action["payload"]) == (m19._iso(_NOW + 30), lost)
    assert _rederived(app, capsys)["status"] == "no-op"


_NEW_MODEL = "claude-unreleased-9"


@pytest.mark.parametrize("case", ["provable"])
def test_876_a_close_without_a_card_is_priced_when_the_card_arrives(
        monkeypatch, tmp_path, capsys, case):
    """Detects an unpriced close that stays at $0 forever, one priced from
    usage it did not count, or a crossing rewritten with it (#869, #876 spec
    4.9). The close and its crossing with the same tokens take the new card,
    from the requests the close itself names, wherever they moved since; a
    crossing that saw a partial request, and the crossings of the block that
    is still open, stay as recorded. Usage that no longer matches, or a
    membership that names only a part, changes nothing and is counted."""
    ns = load_script()
    import _lib_five_hour_close as K
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())

    def spend(name, at, tokens):
        _spend(app, key, (name, at, tokens, _NEW_MODEL))

    spend("a", -10, 10)
    r.bound("one", 0, 40, 30, _CLOSE)
    spend("b", 60, 1)
    r.bound("two", 100, 40, 31, _CLOSE)
    spend("b", 110, 20)
    spend("c", 120, 40)
    r.bound("close", _SETTLED, 40, 5, _SUCCESSOR)
    spend("next", _SETTLED + 10, 80)
    r.bound("open", _SETTLED + 60, 40, 6, _SUCCESSOR)
    block = _block(app, key, _CLOSE)
    assert (block["is_closed"], block["total_cost_usd"]) == (1, 0)
    # The request moved into the next window since, unchanged.
    spend("c", _SETTLED + 30, 40)
    if case == "pruned":
        cache = app.open_cache_db()
        cache.execute("DELETE FROM session_entries WHERE msg_id = 'msg-b'")
        cache.commit()
        cache.close()
    elif case == "incomplete":
        event = _close_event(key, _CLOSE)
        payload = json.loads(json.dumps(event["payload"]))
        payload["_pricing"]["members"]["count"] += 1
        _correct(app, [(event["id"], payload)])
        _rebuild(app, monkeypatch)
    recorded = (_block_state(app, _CLOSE),
                _block_state(app)["five_hour_milestones"])
    card = {"input_cost_per_token": 3e-6, "output_cost_per_token": 15e-6,
            "cache_creation_input_token_cost": 3.75e-6,
            "cache_read_input_token_cost": 3e-7}
    _cards(monkeypatch, claude_unreleased_9=card)
    report = _rederived(app, capsys)
    if case != "provable":
        assert recorded == (_block_state(app, _CLOSE),
                            _block_state(app)["five_hour_milestones"])
        assert report["uncertainCostFactCount"] == 1, report
        return
    assert set(_corrections(*_FIVE_HOUR_KINDS)) == {
        _close_event(key, _CLOSE)["id"],
        *(e["id"] for e in _evts("five_hour_milestone")
          if e["payload"]["percent_threshold"] == 30)}
    block = _expect_usage(app, key, _CLOSE, 10, 20, 40)
    marker = json.loads(block["pricing_provenance_json"])
    assert (marker["costBasis"], marker["unpricedModels"]) == ("windowEnd", [])
    assert not {"members", "closedBy"} & set(marker), marker
    [corrected] = _corrections("five_hour_block_close").values()
    original = _close_event(key, _CLOSE)["payload"]["_pricing"]
    pricing = corrected["payload"]["_pricing"]
    assert (pricing["members"], pricing["closedBy"]) == (
        original["members"], original["closedBy"])
    assert K.decode_members(pricing["members"]).count == 3
    _tokens, usd = _outputs(10)
    first, second = (_milestone(app, key, _CLOSE, n) for n in (30, 31))
    assert first["block_cost_usd"] == pytest.approx(usd, abs=1e-9)
    assert (second["block_cost_usd"], second["marginal_cost_usd"]) == (0, 0)
    assert _milestone(app, key, _SUCCESSOR, 6)["block_cost_usd"] == 0
    assert _rederived(app, capsys)["status"] == "no-op"


# -- #1185: prices that another process of this installation already replaced


@pytest.fixture
def aged(monkeypatch, tmp_path):
    """An open block that a process with newer, doubled prices wrote last, and
    ``answer``, which this older process gets when it asks what a new process
    would use. ``cost`` prices requests at the older cards, ``newer`` runs a
    recording in a process that has the newer ones."""
    import types
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    pack = ns["_cctally_pricing_pack"]
    asked = []

    def answer(*answers):
        asked.clear()

        def current_answer():
            asked.append(1)
            return answers[min(len(asked), len(answers)) - 1]
        monkeypatch.setattr(pack, "current_answer", current_answer)

    @contextlib.contextmanager
    def newer():
        with monkeypatch.context() as patch:
            _doubled_cards(patch)
            patch.setattr(pack, "current_answer", lambda: "not-newer")
            yield

    return types.SimpleNamespace(app=app, r=r, key=key, answer=answer,
                                 newer=newer, asked=asked, patch=monkeypatch)


def _priced(aged, reset, *tokens, times, closed=False):
    """The block holds exactly these requests, once, at ``times`` the older
    prices, in its totals and in both child sets."""
    block = _block(aged.app, aged.key, reset)
    output, usd = _outputs(*tokens)
    assert (block["is_closed"], block["total_output_tokens"]) == (
        int(closed), output), block
    assert block["total_cost_usd"] == pytest.approx(usd * times, abs=1e-9), block
    for table in ("five_hour_block_models", "five_hour_block_projects"):
        children = _rows(aged.app, f"SELECT output_tokens, cost_usd FROM {table}"
                                   " WHERE block_id = ?", (block["id"],))
        assert sum(c["output_tokens"] for c in children) == output, table
        assert sum(c["cost_usd"] for c in children) == pytest.approx(
            usd * times, abs=1e-9), table
    return block


_OLDER_PRICES = ("newer", "unknown")


@pytest.mark.parametrize("answer", _OLDER_PRICES)
def test_1185_an_older_process_leaves_a_newer_price_on_an_open_block(
        aged, answer):
    """Fails when a dashboard that still runs with old prices puts them back
    into a block, or closes the block with them for good. The percent and the
    last reading still advance, and the next current process closes it."""
    _spend(aged.app, aged.key, ("a", -10, 10))
    with aged.newer():
        aged.r.bound("newer", 0, 40, 30, _CLOSE)
    before = _priced(aged, _CLOSE, 10, times=2)
    aged.answer(answer)
    _spend(aged.app, aged.key, ("b", 60, 20))
    aged.r.bound("refresh", 100, 41, 31, _CLOSE)
    block = _priced(aged, _CLOSE, 10, times=2)
    assert block["pricing_provenance_json"] == before["pricing_provenance_json"]
    assert (block["final_five_hour_percent"],
            block["seven_day_pct_at_block_end"]) == (31, 41)
    assert m19._epoch(block["last_observed_at_utc"]) == _NOW + 100
    # A changed opening of the block refreshes it outside a cycle.
    import _cctally_journal
    with contextlib.closing(aged.app.open_db()) as conn, conn:
        _cctally_journal._converge_opened_block(conn, conn.execute(
            "SELECT id FROM five_hour_block_openings").fetchone()[0])
    _priced(aged, _CLOSE, 10, times=2)
    aged.r.bound("due", _SETTLED, 41, 5, _SUCCESSOR)
    _priced(aged, _CLOSE, 10, times=2)
    # The successor is this process's own block and is written as always.
    assert _block(aged.app, aged.key, _SUCCESSOR)["is_closed"] == 0
    with aged.newer():
        aged.r.bound("current", _SETTLED + 60, 41, 6, _SUCCESSOR)
    _priced(aged, _CLOSE, 10, 20, times=2, closed=True)


@pytest.mark.parametrize("answer, projection", [
    ("newer", "works"), ("newer", "fails"), ("unknown", "works")])
def test_1185_a_rebuild_keeps_a_newer_price_on_an_open_block(
        aged, answer, projection):
    """Fails when a rebuild in an older process erases a newer price, and with
    it the evidence that protects the block from being closed at the old one.
    The projection of open blocks may fail on a cache read."""
    _spend(aged.app, aged.key, ("a", -10, 10))
    with aged.newer():
        aged.r.bound("newer", 0, 40, 30, _CLOSE)
    before = _block(aged.app, aged.key, _CLOSE)
    # A reading that no process derived yet: the rebuild completes it first,
    # in its own scratch index.
    aged.r.bound("owed", 100, 41, 31, _CLOSE, batched=True)
    aged.answer(answer)
    with aged.patch.context() as patch:
        if projection == "fails":
            import _cctally_five_hour as five

            def unreadable(_conn):
                raise RuntimeError("the cache could not be read")
            patch.setattr(five, "_refresh_every_open_block", unreadable)
        _rebuild(aged.app, patch)
    block = _priced(aged, _CLOSE, 10, times=2)
    assert block["pricing_provenance_json"] == before["pricing_provenance_json"]
    aged.r.bound("due", _SETTLED, 41, 5, _SUCCESSOR)
    _priced(aged, _CLOSE, 10, times=2)


def test_1185_a_rebuild_that_cannot_keep_a_price_changes_nothing(aged):
    """Fails when a rebuild publishes an index in which the newer price is
    lost although it was readable before."""
    import _cctally_five_hour as five
    _spend(aged.app, aged.key, ("a", -10, 10))
    with aged.newer():
        aged.r.bound("newer", 0, 40, 30, _CLOSE)
    aged.answer("newer")
    with aged.patch.context() as patch:
        def broken(*_args, **_kwargs):
            raise RuntimeError("the values could not be put back")
        patch.setattr(five, "store_open_block_accounting", broken)
        patch.setattr(five, "_refresh_every_open_block", lambda _conn: 0)
        args = aged.app.build_parser().parse_args(
            ["db", "rebuild", "--db", "stats", "--json"])
        with contextlib.suppress(RuntimeError):
            assert args.func(args) != 0
    _priced(aged, _CLOSE, 10, times=2)


def test_1185_a_rebuild_that_finds_another_window_counts_each_request_once(
        aged):
    """Fails when kept totals count a request that a window found by the
    rebuild now owns, so the account's cost shows it twice."""
    _spend(aged.app, aged.key, ("shared", -10, 10), ("own", _END + 60, 20))
    with aged.newer():
        aged.r.bound("newer", _END + 120, 40, 30, _OVERLAP)
    _priced(aged, _OVERLAP, 10, 20, times=2)
    # A reading of the earlier window that arrives out of order.
    aged.r.bound("late", 0, 39, 20, _CLOSE, batched=True)
    aged.answer("newer")
    _rebuild(aged.app, aged.patch)
    assert _block(aged.app, aged.key, _CLOSE) is not None, "non-vacuity"
    rows = _rows(aged.app, "SELECT SUM(total_output_tokens) AS n "
                           "FROM five_hour_blocks")
    assert rows == [{"n": 30}]


@pytest.mark.parametrize("path", ["live", "rebuild"])
def test_1185_a_block_without_an_opening_still_closes_and_keeps_its_price(
        aged, path):
    """Fails when an older release's block either stays open, where a rebuild
    could lose it, or closes at the old prices. In a rebuild the completion
    step makes this close."""
    _spend(aged.app, aged.key, ("a", -10, 10))
    with aged.newer(), aged.patch.context() as patch:
        _without_openings(patch)
        aged.r.bound("newer", 0, 40, 30, _CLOSE)
    aged.answer("newer")
    # A last reading of the old window in the same cycle makes the close
    # refresh the block first.
    aged.r.bound("last", 10, 40, 30.5, _CLOSE, batched=True)
    aged.r.bound("successor", 30, 41, 1, _OVERLAP, batched=path == "rebuild")
    if path == "rebuild":
        _rebuild(aged.app, aged.patch)
    block = _priced(aged, _CLOSE, 10, times=2, closed=True)
    pricing = _close_event(aged.key, _CLOSE)["payload"]["_pricing"]
    assert pricing["pricingDate"] == json.loads(
        block["pricing_provenance_json"])["pricingDate"] == _next_revision()


@pytest.mark.parametrize("case", ["exempt", "own block"])
def test_1185_a_process_that_nobody_replaced_writes_as_before(aged, case):
    """Fails when a block never closes, or a rebuild keeps an old amount, for
    a user who turned updates off or went back to an earlier release
    (``exempt``), or whose block no newer process has written."""
    _spend(aged.app, aged.key, ("a", -10, 10))
    if case == "exempt":
        with aged.newer():
            aged.r.bound("first", 0, 40, 30, _CLOSE)
        aged.answer("not-newer")
    else:
        aged.r.bound("first", 0, 40, 30, _CLOSE)
        aged.answer("newer")
    _rebuild(aged.app, aged.patch)
    _priced(aged, _CLOSE, 10, times=1)
    _spend(aged.app, aged.key, ("b", 60, 20))
    aged.r.bound("refresh", 100, 41, 31, _CLOSE)
    _priced(aged, _CLOSE, 10, 20, times=1)
    aged.r.bound("due", _SETTLED, 41, 5, _SUCCESSOR)
    _priced(aged, _CLOSE, 10, 20, times=1, closed=True)


def test_1185_one_cycle_has_one_answer(aged):
    """Fails when a pack that arrives while a cycle runs leaves that cycle's
    blocks half at the old and half at the new rule."""
    _spend(aged.app, aged.key, ("a", -10, 10))
    with aged.newer():
        aged.r.bound("newer", 0, 40, 30, _CLOSE)
    aged.r.bound("first", 60, 41, 31, _CLOSE, batched=True)
    aged.answer("not-newer", "newer")
    aged.r.bound("second", 100, 42, 32, _CLOSE)
    assert len(aged.asked) == 1
    _priced(aged, _CLOSE, 10, times=1)
