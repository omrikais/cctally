"""Regression coverage for rebuild-only five-hour block projection."""

from __future__ import annotations

import contextlib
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


def _heal_publication(r):
    r.publication(None, 0, 40, 30, _CLOSE)
    r.publication(None, 2, 40, 30, _SUCCESSOR)


def _heal_held_without_basis(r):
    # Current fold policy. The successor reading is weekly-held (its raw 39
    # is below the stored 40) and the fold finds no accepted weekly basis, so
    # it writes no snapshot (`weekly_held and basis is None` -> SKIP) and the
    # rollover heal opens the block. The fold computes the clamp maximum and
    # the basis from the same unheld rows of the week, so on this tree the
    # branch is reached only when the basis lookup itself returns None; the
    # test supplies that, live only. A rebuild and an epoch transition never
    # fold, but the corruption heal's derivation completion re-derives the
    # skipped reading with the real lookup (and so writes a held snapshot), so
    # this shape checks the block and its joins, not whole-state equality.
    import _cctally_journal as jr
    r.cli("W0", 0, 40, 30, _CLOSE)
    with r.monkeypatch.context() as patch:
        patch.setattr(jr, "_latest_weekly_basis", lambda *a, **k: None)
        r.cli("W1", 2, 39, 30, _SUCCESSOR)


_HEAL_SHAPES = {
    # name: (stages, historical fold policy, active identity, whole-state
    # equality with live)
    "manual-cli": (_heal_cli, True, "B", True),
    "statusline": (_heal_statusline, True, "B", True),
    "statusline-unattributed": (_heal_publication, True, None, True),
    "manual-cli-unattributed": (_heal_cli, True, None, True),
    "held-without-basis": (_heal_held_without_basis, False, "B", False),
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


def test_956_an_opening_followed_by_snapshots_keeps_the_seed_start_columns(
        monkeypatch, tmp_path):
    """Detects a rebuild taking a seeded block's start columns from its
    window's first snapshot (finding P2-8): a heal opened the block at t=2
    with no snapshot, and later readings of the window wrote snapshots from
    t=4. Its start columns are the opening's (first observed at t=2, weekly
    40), never the first snapshot's (t=4, weekly 41), on live and replay."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, historical=True)
    _heal_cli(r)
    r.cli("W1b", 4, 41, 35, _SUCCESSOR)
    r.cli("W1c", 6, 41, 37, _SUCCESSOR)
    live = m19._logical_state(app)
    block = _block(app, key, _SUCCESSOR)
    assert m19._epoch(block["first_observed_at_utc"]) == _NOW + 2, block
    assert block["seven_day_pct_at_block_start"] == 40.0, block
    assert m19._epoch(block["last_observed_at_utc"]) == _NOW + 6, block
    for replay in _APPLY_ONLY:
        m19._drive_replay(app, monkeypatch, replay)
        m19._assert_same(live, m19._logical_state(app))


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


def test_956_a_legacy_open_block_is_reproduced_until_and_after_its_close(
        monkeypatch, tmp_path):
    """Detects the upgrade losing or changing a block a previous binary
    created without an opening fact: the epoch rebuild reproduces it by the
    legacy candidate rule (each account's latest-captured window) while it
    stays open, and once a newer window closes it, by its close fact; the
    newer window's block comes from its opening."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path)
    with monkeypatch.context() as patch:
        _without_openings(patch)
        r.cli("W0", 0, 40, 30, _CLOSE)
        r.cli("W0b", 2, 40, 34, _CLOSE)
    assert not _evts("five_hour_block_open"), "non-vacuity: a legacy journal"
    legacy = m19._logical_state(app)
    m19._drive_replay(app, monkeypatch, "epoch-transition")
    m19._assert_same(legacy, m19._logical_state(app))
    r.cli("W1", 4, 41, 5, _SUCCESSOR)
    assert _block(app, key, _CLOSE)["is_closed"] == 1
    live = m19._logical_state(app)
    for replay in _APPLY_ONLY:
        m19._drive_replay(app, monkeypatch, replay)
        m19._assert_same(live, m19._logical_state(app))


def test_956_an_empty_selection_projects_the_opening_reading(
        monkeypatch, tmp_path):
    """Detects an open block whose every five-hour reading a correction
    removed being lost or keeping a removed reading's end (spec 4.5.4): its
    end is the opening fact's opening reading (last observed = first
    observed, final percent = opening percent, weekly end = weekly start) on
    every apply-only replay. (`record-credit --force` cannot empty a seeded
    window on this tree: a credit's weekly cleanup keeps any unheld row that
    carries a five-hour reading, weekly-held, and its synthetic copies that
    reading, so the correction is the reachable way.)"""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path)
    r.cli("W0", 0, 40, 30, _CLOSE)
    r.cli("W0b", 2, 40, 34, _CLOSE)
    accepted = {e["id"] for e in _evts("snapshot_accept")}
    assert len(accepted) == 2, accepted
    # Every decision that names the removed readings goes with them.
    named = [e["id"] for e in _evts()
             if e["id"] in accepted
             or (e.get("payload") or {}).get("usage_snapshot_ref") in accepted]
    _correct(app, [(event_id, None) for event_id in named])
    for replay in ("rebuild", "epoch-transition"):
        m19._drive_replay(app, monkeypatch, replay)
        assert not _rows(app, "SELECT 1 FROM weekly_usage_snapshots "
                              "WHERE five_hour_window_key = ?",
                         (_key(_CLOSE),)), "non-vacuity: no reading survives"
        block = _block(app, key, _CLOSE)
        assert block is not None, (replay, "the seeded block was lost")
        assert block["is_closed"] == 0, block
        assert block["last_observed_at_utc"] == block["first_observed_at_utc"]
        assert m19._epoch(block["first_observed_at_utc"]) == _NOW, block
        assert block["final_five_hour_percent"] == 30.0, block
        assert block["seven_day_pct_at_block_end"] == 40.0, block
        assert block["total_input_tokens"] == m19._ENTRY_INPUT, block
    opening = _evts("five_hour_block_open")
    # The rederive leg. A rederive re-derives every derivable event from the
    # retained observations, and a correction of derivable events is not
    # retained truth, so it restores both readings: on rederive the window is
    # NOT an empty selection (no claude-usage decision removes a five-hour
    # reading). What must hold is that its apply, and a rebuild of what it
    # journaled, project the restored latest reading (W0b) instead of keeping
    # the opening reading the empty selection left, and keep the opening fact
    # as the block's first writer.
    for replay in ("rederive", "rebuild"):
        m19._drive_replay(app, monkeypatch, replay)
        restored = _rows(app, "SELECT five_hour_percent "
                              "FROM weekly_usage_snapshots "
                              "WHERE five_hour_window_key = ? "
                              "ORDER BY captured_at_utc", (_key(_CLOSE),))
        assert [r["five_hour_percent"] for r in restored] == [30.0, 34.0], (
            replay, restored)
        block = _block(app, key, _CLOSE)
        assert block is not None and block["is_closed"] == 0, (replay, block)
        assert m19._epoch(block["first_observed_at_utc"]) == _NOW, block
        assert m19._epoch(block["last_observed_at_utc"]) == _NOW + 2, block
        assert block["final_five_hour_percent"] == 34.0, block
        assert block["seven_day_pct_at_block_end"] == 40.0, block
        assert _evts("five_hour_block_open") == opening, replay


def test_956_r4_a_second_legacy_open_block_is_lost_until_live_recreates_it(
        monkeypatch, tmp_path):
    """Pins residual R4 and detects live failing to re-link it: two legacy
    (unseeded) blocks are open at the upgrade — a newer window recorded
    first, then an earlier capture of the older, overlapping window. The
    upgrade rebuild keeps only each account's latest-captured window, so
    the older block is lost and its milestones resolve to `block_id = 0`. A
    later reading of that window recreates it live (now with an opening
    fact) and re-links its milestones, and live then equals a rebuild with
    a real `block_id`."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=(-10, 800))
    overlap = m19._OVERLAP_RESET
    with monkeypatch.context() as patch:
        _without_openings(patch)
        r.bound("A", 0, 40, 30, _CLOSE, during=lambda: r.bound(
            "B", 1000, 40, 50, overlap))
    assert {b["is_closed"] for b in (_block(app, key, _CLOSE),
                                     _block(app, key, overlap))} == {0}
    m19._drive_replay(app, monkeypatch, "epoch-transition")
    assert _block(app, key, _CLOSE) is None, "R4: the older block is lost"
    assert _block(app, key, overlap) is not None
    lost = _rows(app, "SELECT block_id FROM five_hour_milestones "
                      "WHERE five_hour_window_key = ?", (_key(_CLOSE),))
    assert lost and {m["block_id"] for m in lost} == {0}, lost
    r.bound("A2", 5, 40, 32, _CLOSE)
    _assert_joined(app, key, _CLOSE, "recreated live")
    live = m19._logical_state(app)
    _rebuild(app, monkeypatch)
    _assert_joined(app, key, _CLOSE, "rebuilt")
    m19._assert_same(live, m19._logical_state(app))


def test_956_a_tombstoned_opening_is_never_a_legacy_candidate(
        monkeypatch, tmp_path):
    """Detects a rebuild resurrecting a block whose opening fact a
    correction tombstoned: its window still has qualifying snapshots (the
    latest-captured of the account), so without the retired-openings set
    the legacy candidate rule would re-materialize it."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path)
    r.cli("W0", 0, 40, 30, _CLOSE)
    _correct(app, [(_opening_id(key, _CLOSE), None)])
    for replay in ("rebuild", "epoch-transition"):
        m19._drive_replay(app, monkeypatch, replay)
        assert _rows(app, "SELECT 1 FROM weekly_usage_snapshots "
                          "WHERE five_hour_window_key = ?",
                     (_key(_CLOSE),)), "non-vacuity: snapshots survive"
        assert _block(app, key, _CLOSE) is None, replay


def _utc(epoch):
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def _milestone(app, account_key, reset, threshold):
    [row] = _rows(app, "SELECT * FROM five_hour_milestones "
                       "WHERE account_key = ? AND five_hour_window_key = ? "
                       "AND percent_threshold = ?",
                  (account_key, _key(reset), threshold))
    return row


def test_956_a_completion_converges_the_open_block_to_a_superseded_opening(
        monkeypatch, tmp_path):
    """Detects a derivation completion deriving an owed observation against
    an open block whose start columns a retained opening supersession has
    already moved (spec 4.6.3, coupled convergence): the opening's
    replacement shifts the window's reset (and so its start) by 30 s inside
    the same canonical key, which takes the entry at t=-17390 out of the
    block. The owed reading at t=4 crosses 31..34%, and its milestone money
    is computed over the block as the scratch holds it, so it must already
    follow the new seed (one entry, never the old start's two)."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=(-10, -17390))
    r.cli("W0", 0, 40, 30, _CLOSE)
    [opening] = _evts("five_hour_block_open")
    shifted = _CLOSE + 30
    superseded = dict(opening["payload"],
                      five_hour_resets_at=_utc(shifted),
                      block_start_at=_utc(shifted - 5 * 3600))
    _correct(app, [(opening["id"], superseded)])
    r.cli("W0b", 4, 40, 34, _CLOSE, batched=True)
    _rebuild(app, monkeypatch)
    assert any(e["id"] == "sa:" + r.obs["W0b"]["id"]
               for e in _evts("snapshot_accept")), (
        "non-vacuity: the completion derived the owed reading")
    block = _block(app, key, _CLOSE)
    assert (block["five_hour_resets_at"], block["block_start_at"]) == (
        superseded["five_hour_resets_at"], superseded["block_start_at"]), block
    assert block["total_input_tokens"] == m19._ENTRY_INPUT, block
    owed = _milestone(app, key, _CLOSE, 34)
    assert owed["block_input_tokens"] == m19._ENTRY_INPUT, owed
    assert _milestone(app, key, _CLOSE, 30)["block_input_tokens"] == (
        2 * m19._ENTRY_INPUT), "the live crossing keeps its own money"


def test_956_a_completion_removes_a_tombstoned_opening_with_its_open_block(
        monkeypatch, tmp_path):
    """Detects a derivation completion keeping an open block whose opening a
    retained tombstone removed (spec 4.6.3, coupled convergence): two blocks
    are open (a newer window recorded first, then the older, overlapping
    one, which owns the overlap entry at t=-10). A correction tombstones the
    older window's opening with its five-hour milestones; the owed reading of
    the newer window then crosses 51-52%. The older block and its children
    are removed, no milestone of its window remains, and the newer block —
    refreshed — owns the overlap entry, in its totals and in the owed
    crossing's money."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=(-10, 800))
    overlap = m19._OVERLAP_RESET
    r.bound("A", 0, 40, 30, _CLOSE, during=lambda: r.bound(
        "B", 1000, 40, 50, overlap))
    assert _block(app, key, _CLOSE)["total_input_tokens"] == m19._ENTRY_INPUT
    removed = [_opening_id(key, _CLOSE)] + [
        e["id"] for e in _evts("five_hour_milestone")
        if e["payload"]["five_hour_window_key"] == _key(_CLOSE)]
    assert len(removed) > 1, "non-vacuity: the window has milestones"
    _correct(app, [(event_id, None) for event_id in removed])
    r.bound("B2", 1100, 40, 52, overlap, batched=True)
    _rebuild(app, monkeypatch)
    assert _block(app, key, _CLOSE) is None
    for table in ("five_hour_block_models", "five_hour_block_projects",
                  "five_hour_milestones"):
        assert not _rows(app, f"SELECT 1 FROM {table} WHERE account_key = ? "
                              "AND five_hour_window_key = ?",
                         (key, _key(_CLOSE))), table
    newer = _block(app, key, overlap)
    assert newer["total_input_tokens"] == 2 * m19._ENTRY_INPUT, newer
    owed = _milestone(app, key, overlap, 52)
    assert owed["block_input_tokens"] == 2 * m19._ENTRY_INPUT, owed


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


def test_876_live_rebuild_and_completion_change_rule_at_one_observation(
        monkeypatch, tmp_path):
    """Detects live and replay closing the same block by different rules: the
    first marked observation dates the change, not the first observation of
    the journal or of the running binary, also when the replay skips that
    observation's derivation."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path)
    rule = "SELECT id, observation_id FROM five_hour_close_rule"
    with monkeypatch.context() as patch:
        _without_close_policy(patch)
        r.bound("old", 0, 40, 30, _CLOSE)
    assert _rows(app, rule) == []
    r.bound("new", 2, 40, 31, _CLOSE)
    r.bound("newer", 4, 40, 32, _CLOSE)
    expected = [{"id": 1, "observation_id": r.obs["new"]["id"]}]
    assert _rows(app, rule) == expected
    _rebuild(app, monkeypatch)
    assert _rows(app, rule) == expected
    # A lost index with an owed reading: the rebuild completes the derivation.
    r.bound("owed", 6, 40, 33, _CLOSE, batched=True)
    app._cctally_core.DB_PATH.unlink()
    _rebuild(app, monkeypatch)
    assert _rows(app, rule) == expected

    import _cctally_five_hour_close as close
    import _cctally_quarantine
    import _cctally_rederive
    scratch = app._cctally_core.open_db(
        _target_path=str(tmp_path / "scratch.db"))
    try:
        _cctally_rederive.replay_scratch_records(
            scratch, [r.obs["old"], r.obs["new"]], None,
            fold=_cctally_quarantine.QuarantineFold.load(scratch),
            skip_indexes={0, 1},
            read_adapters=contextlib.nullcontext())
        assert close.close_rule_active(scratch)
    finally:
        scratch.close()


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


@pytest.mark.parametrize("trigger", ["successor", "unchanged", "weekly-only"])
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


@pytest.mark.parametrize("arrival", ARRIVALS)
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


@pytest.mark.parametrize("hours", [1, 31])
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


def test_876_a_closed_blocks_requests_are_read_once_per_cycle_and_replay(
        monkeypatch, tmp_path):
    """Detects every crossing reading the requests of every closed block
    again: at a thousand closed blocks one read takes a quarter of a second
    inside the stats transaction, and a rederive would need half an hour for
    them. Eight crossings in one cycle, and the same eight in one replay,
    read the one closed block once each."""
    ns = load_script()
    import _cctally_five_hour_close as close
    import _cctally_journal as jr
    import _cctally_rederive
    import _lib_five_hour_close as K
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("next", _END + 30, 20))
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10)
    for step in range(8):
        r.bound(f"crossing-{step}", _SETTLED + 10 + step, 41, 6 + step,
                _SUCCESSOR, batched=True)
    reads, real = [], K.split_digests
    monkeypatch.setattr(K, "split_digests", lambda width, packed: (
        reads.append(packed) or real(width, packed)))
    jr.run_stats_ingest(mode="authoritative")
    assert _crossed(app, key, _SUCCESSOR)[-8:] == list(range(6, 14))
    assert len(reads) == 1
    del reads[:]
    records = m19._journal_records()
    retained = close.RetainedCloses(_evts("five_hour_block_close"))
    cache = app.open_cache_db()
    try:
        derived = _cctally_rederive._derive_desired_events(
            records, cache, tmp_path, retained_closes=retained)
    finally:
        cache.close()
    assert len([e for e in derived
                if e["payload"]["kind"] == "five_hour_milestone"]) >= 9
    # Once for the retained close itself, once for the blocks beside it.
    assert len(reads) == 2


# -- whose usage a block counts ---------------------------------------------


def test_876_an_early_successor_does_not_end_its_predecessors_usage(
        monkeypatch, tmp_path):
    """Detects usage lost between an early successor's first reading and the
    predecessor's reset: #751a leaves it with the predecessor, which stays
    open until 600 s after its reset."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20),
           ("last-second", _END - 1, 40), ("successor", _END + 30, 80))
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("early", 30, 41, 1, _OVERLAP)
    r.bound("waiting", _SETTLED - 1, 41, 2, _OVERLAP)
    assert _block(app, key, _CLOSE)["is_closed"] == 0
    r.bound("close", _SETTLED, 41, 3, _OVERLAP)
    _expect_usage(app, key, _CLOSE, 10, 20, 40)
    _expect_usage(app, key, _OVERLAP, 80, closed=False)


def test_876_a_predecessor_created_late_still_counts_its_whole_window(
        monkeypatch, tmp_path):
    """Detects a predecessor whose only reading arrives after its successor's
    closing with that reading's usage alone, while the successor drops the
    rest."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 300, 20),
           ("successor", _END + 30, 40))
    r.bound("late", 0, 40, 30, _CLOSE, during=lambda: r.bound(
        "successor", 60, 41, 1, _OVERLAP))
    r.bound("close", _SETTLED, 41, 3, _OVERLAP)
    _expect_usage(app, key, _CLOSE, 10, 20)
    _expect_usage(app, key, _OVERLAP, 40, closed=False)


@pytest.mark.parametrize("order", [("A", "B"), ("B", "A")])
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


def test_876_the_unattributed_block_counts_both_spellings_of_no_account(
        monkeypatch, tmp_path):
    """Detects usage stored without an account key left out of the
    unattributed account's block, and a known account's usage counted in
    it."""
    ns = load_script()
    app, r, key = _start(
        ns, monkeypatch, tmp_path, account=None, offsets=())
    source = {"source": "unattributed"}
    _spend(app, None, ("null", -10, 10), **source)
    _spend(app, key, ("literal", 60, 20), **source)
    _spend(app, "someone-else", ("other", 70, 40), **source)
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, 20)


# -- which readings count ---------------------------------------------------


def _crossed(app, account_key, reset):
    return [row["percent_threshold"] for row in _rows(
        app, "SELECT percent_threshold FROM five_hour_milestones "
             "WHERE account_key = ? AND five_hour_window_key = ? "
             "ORDER BY percent_threshold", (account_key, _key(reset)))]


@pytest.mark.parametrize("late", ["past-reset", "past-successor", "healed"])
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


@pytest.mark.parametrize("delayed", [21, 22])
def test_876_a_stale_high_reading_does_not_lift_a_delayed_genuine_one(
        monkeypatch, tmp_path, delayed):
    """Detects a stale 22% captured after the reset lifting a genuine 21%
    that arrives later to 22%, and one that makes a genuine 22% look
    unchanged, so that it is dropped and its crossing is never recorded."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path)
    r.bound("first", 0, 40, 20, _CLOSE)
    r.bound("delayed", 100, 40, delayed, _CLOSE, during=lambda: r.bound(
        "stale", _END + 30, 40, 22, _CLOSE))
    for label in ("live", "rebuilt"):
        if label == "rebuilt":
            _rebuild(app, monkeypatch)
        block = _block(app, key, _CLOSE)
        assert m19._epoch(block["last_observed_at_utc"]) == _NOW + 100, label
        assert block["final_five_hour_percent"] == delayed, label
        assert _crossed(app, key, _CLOSE)[-1] == delayed, label
        stored = _rows(app, "SELECT five_hour_percent AS five FROM "
                            "weekly_usage_snapshots WHERE captured_at_utc = ?",
                       (m19._iso(_NOW + 100),))
        assert [row["five"] for row in stored] == [delayed], label


# -- when nothing may close -------------------------------------------------


@contextlib.contextmanager
def _held_lock(name):
    """Another process holds this lock file."""
    import fcntl
    import _cctally_core as core
    with open(getattr(core, name), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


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
def _raced_sync():
    import _cctally_cache as cc
    real = cc.sync_cache

    def raced(*args, **kwargs):
        stats = real(*args, **kwargs)
        stats.files_raced = 1
        stats.files_deferred_incomplete = 1
        return stats

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cc, "sync_cache", raced)
        yield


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


def _wiped(app):
    def act():
        import _cctally_cache as cc
        cache = app.open_cache_db()
        cache.execute("BEGIN")
        cc._delete_claude_session_entries(cache, "1 = 1", ())
        cache.executemany("DELETE FROM cache_meta WHERE key = ?",
                          [(key,) for key in cc._claude_verdict_keys()])
        cache.commit()
        cache.close()
    return _after_the_sync(act, residual=False)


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
    "refused-sync": lambda app: _held_lock("CACHE_LOCK_PATH"),
    "torn-transcript": lambda app: _marker(app, _END - 60),
    "raced-transcript": lambda app: _raced_sync(),
    "unreadable-journal": lambda app: _unreadable_journal(),
    "wiped-cache": _wiped,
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


def test_876_a_reading_the_sync_did_not_precede_closes_nothing(
        monkeypatch, tmp_path):
    """Detects a close triggered by a reading appended after the cache sync
    began: a transcript line written before that reading may be missing."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10))
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("not-due", _SETTLED - 1, 41, 5, _SUCCESSOR, batched=True)

    def append():
        _spend(app, key, ("after", 60, 20))
        r.bound("due", _SETTLED, 41, 6, _SUCCESSOR, batched=True)

    import _cctally_journal as jr
    m19._tick(monkeypatch, _SETTLED)
    with _after_the_sync(append):
        jr.run_stats_ingest(mode="authoritative")
    assert _rows(app, "SELECT 1 FROM weekly_usage_snapshots "
                      "WHERE captured_at_utc = ?",
                 (m19._iso(_NOW + _SETTLED),)), (
        "non-vacuity: the cycle derived the late reading")
    assert _block(app, key, _CLOSE)["is_closed"] == 0
    r.bound("retry", _SETTLED + 60, 41, 7, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, 20)


def test_876_a_replay_does_not_close_a_pending_block(monkeypatch, tmp_path):
    """Detects a derivation completion or a rederive that decides a close
    live has not made, from a cache no live sync certified."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20))
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("owed", _SETTLED, 41, 5, _SUCCESSOR, batched=True)
    _rebuild(app, monkeypatch)
    assert _block(app, key, _SUCCESSOR), "non-vacuity: the reading completed"
    assert _block(app, key, _CLOSE)["is_closed"] == 0
    m19._drive_replay(app, monkeypatch, "rederive")
    assert _block(app, key, _CLOSE)["is_closed"] == 0
    r.bound("retry", _SETTLED + 60, 41, 6, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, 20)


def test_876_a_freeze_never_reads_through_the_syncing_reader(
        monkeypatch, tmp_path):
    """Detects a close priced through the ordinary reader, which can sync,
    recover the cache or fall back to transcripts in the middle of it."""
    ns = load_script()
    import _cctally_five_hour_close as close
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20))
    r.bound("last", 0, 40, 30, _CLOSE)
    reader = app.maybe_update_five_hour_block.__globals__
    assert "get_claude_session_entries" in reader
    real = close._close_block

    def refused(*args, **kwargs):
        raise AssertionError("a freeze used the ordinary reader")

    def close_block(*args, **kwargs):
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(reader, "get_claude_session_entries", refused)
            return real(*args, **kwargs)

    monkeypatch.setattr(close, "_close_block", close_block)
    r.bound("close", _SETTLED, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, 20)


# -- an interrupted cycle ---------------------------------------------------


@pytest.mark.parametrize("moved_into", ["due-block", "active-window"])
def test_876_a_close_the_index_missed_is_applied_before_another_block_counts(
        monkeypatch, tmp_path, moved_into):
    """Detects a request counted twice after a crash: the first of two due
    closes reached the journal and the index did not commit; the request then
    moved on, and a blocked quota record keeps the next cycle from reading
    that close. Until it is applied no block of the account closes and no
    crossing holds the request; afterwards it is counted once."""
    ns = load_script()
    import _cctally_five_hour_close as close
    import _cctally_journal as jr
    import _lib_journal as J
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    active = m19._OVERLAP_SUCCESSOR_RESET
    overlap_end = _OVERLAP - _NOW
    _spend(app, key, ("shared", -10, 20), ("second", _END + 90, 30),
           ("third", overlap_end + 90, 40))
    r.bound("one", 0, 40, 30, _CLOSE)
    r.bound("two", 30, 40, 3, _OVERLAP)
    trigger = overlap_end + 600
    r.bound("trigger", trigger, 41, 5, active, batched=True)
    jr.append_record(J.make_obs(
        at=m19._iso(_NOW + trigger), src="codex-quota", provider="codex",
        payload={
            "kind": "quota_window_snapshot", "source": "codex",
            "source_root_key": "root", "source_path": "/codex/root/r.jsonl",
            "line_offset": 1, "captured_at_utc": m19._iso(_NOW + trigger),
            "observed_slot": "primary", "logical_limit_key": "primary",
            "limit_id": "native-primary", "limit_name": "Primary",
            "window_minutes": 300, "used_percent": 10.0,
            "resets_at_utc": m19._iso(active), "plan_type": "pro",
            "individual_limit_json": None, "reached_type": None,
            "observed_model": "gpt-5.3-codex"}))

    real, calls = close._close_block, []

    def crash_on_the_second(ctx, record, block, **kwargs):
        calls.append(block["five_hour_window_key"])
        if len(calls) == 2:
            raise RuntimeError("simulated crash")
        return real(ctx, record, block, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(close, "_close_block", crash_on_the_second)
        with pytest.raises(RuntimeError, match="simulated crash"):
            jr.run_stats_ingest(mode="authoritative")
    assert calls == [_key(_CLOSE), _key(_OVERLAP)]
    assert [e["payload"]["five_hour_window_key"]
            for e in _evts("five_hour_block_close")] == [_key(_CLOSE)]
    assert _block(app, key, _CLOSE)["is_closed"] == 0, "the index rolled back"

    # The shared request's final version leaves the first window.
    _spend(app, key, ("shared", (_END if moved_into == "due-block"
                                 else overlap_end) + 60, 8000))
    with _held_lock("CACHE_LOCK_CODEX_PATH"):
        jr.run_stats_ingest(mode="authoritative")
    assert _block(app, key, active), "non-vacuity: the trigger was derived"
    for reset in (_CLOSE, _OVERLAP):
        assert _block(app, key, reset)["is_closed"] == 0, reset
    r.bound("retry", trigger + 60, 41, 6, active)
    _expect_usage(app, key, _CLOSE, 20)
    _expect_usage(app, key, _OVERLAP, 30)
    _expect_usage(app, key, active, 40, closed=False)
    _output, own_usd = _outputs(40)
    for threshold in _crossed(app, key, active):
        assert _milestone(app, key, active, threshold)["block_cost_usd"] == (
            pytest.approx(own_usd, abs=1e-9)), threshold
    assert _crossed(app, key, active)[-1] == 6


# -- the change of rule -----------------------------------------------------


@pytest.mark.parametrize("replay", ["rederive", "completion", "skipped"])
def test_876_the_rule_changes_at_the_first_marked_reading(
        monkeypatch, tmp_path, capsys, replay):
    """Detects a reading of a still-running older release closing a block
    early after the change, and the upgrade changing how the readings before
    it closed their blocks. A rebuild, a rederive and a completion from a
    lost index agree with live, also when the first marked reading is itself
    what the completion owes and so skips in one of its passes."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20),
           ("next", _END + 60, 40), ("next-after", _END + 5 * 3600 - 60, 80))
    with monkeypatch.context() as patch:
        _without_close_policy(patch)
        r.bound("old", 0, 40, 30, _CLOSE)
        r.bound("old-successor", _END + 90, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10)
    assert "costBasis" not in json.loads(
        _block(app, key, _CLOSE)["pricing_provenance_json"])
    r.bound("marked", _END + 100, 41, 6, _SUCCESSOR)
    third = _SUCCESSOR + 5 * 3600
    with monkeypatch.context() as patch:
        _without_close_policy(patch)
        r.bound("unmarked", _END + 5 * 3600 + 60, 42, 1, third)
        assert _block(app, key, _SUCCESSOR)["is_closed"] == 0
        r.bound("unmarked-due", _END + 5 * 3600 + 600, 42, 2, third)
    _expect_usage(app, key, _CLOSE, 10)
    _expect_usage(app, key, _SUCCESSOR, 40, 80)
    live = _full_state(app)
    _rebuild(app, monkeypatch)
    m19._assert_same(live, _full_state(app))
    if replay == "rederive":
        assert _rederived(app, capsys)["status"] == "no-op", _corrections()
    elif replay == "skipped":
        _forget(r.obs["marked"])
        _lose_index(app, monkeypatch)
        m19._assert_same(live, _full_state(app))
    else:
        r.bound("owed", _END + 5 * 3600 + 660, 42, 3, third, batched=True)
        closed = _block_state(app, _CLOSE, _SUCCESSOR)
        _lose_index(app, monkeypatch)
        assert _crossed(app, key, third)[-1] == 3, "non-vacuity: completed"
        m19._assert_same(closed, _block_state(app, _CLOSE, _SUCCESSOR))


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


@pytest.mark.parametrize("count, width, kept", [
    (7000, 6, 7000), (10_000, 5, None)])
def test_876_a_large_blocks_close_still_names_its_requests(
        monkeypatch, tmp_path, count, width, kept):
    """Detects a large block that cannot close, or one that silently forgets
    requests: the digests narrow before any is dropped, past that bound the
    newest are kept beside the true count, and a later correction of the
    record still fits a journal line."""
    ns = load_script()
    import _lib_five_hour_close as K
    app, _r, key = _closed_with(ns, monkeypatch, tmp_path, *(
        (f"m{i}", -11_000 + i, 1) for i in range(count)))
    [stored] = _members(app)
    assert stored["count"] == count
    assert stored["width"] <= width if kept else stored["width"] == width
    digests = K.split_digests(stored["width"], stored["requests"])
    full = [K.member_digest(f"msg-m{i}", f"req-m{i}")[:stored["width"]]
            for i in range(count)]
    if kept:
        assert set(digests) == set(full)
    else:
        assert 8000 < len(digests) < count
        assert set(digests) == set(full[-len(digests):]), "the newest"
    block = _block(app, key, _CLOSE)
    assert block["total_output_tokens"] == count
    event = _close_event(key, _CLOSE)
    _correct(app, [(event["id"], dict(
        event["payload"], final_five_hour_percent=31.0))])
    _rebuild(app, monkeypatch)
    assert _block(app, key, _CLOSE)["final_five_hour_percent"] == 31
    assert _members(app) == [stored]


def test_876_an_unkeyed_entry_is_counted_but_not_a_member(
        monkeypatch, tmp_path):
    """Detects an entry without a request identity dropped from a close, or
    one that makes the membership look incomplete."""
    ns = load_script()
    import _lib_five_hour_close as K
    app, _r, key = _closed_with(ns, monkeypatch, tmp_path, ("keyed", -10, 10),
                                (None, 60, 20))
    _expect_usage(app, key, _CLOSE, 10, 20)
    members = K.decode_members(
        _close_event(key, _CLOSE)["payload"]["_pricing"]["members"])
    assert members.count == 1 and members.complete


def test_876_a_close_too_large_for_its_line_leaves_the_block_pending(
        monkeypatch, tmp_path, capsys):
    """Detects a cycle aborted, or a block closed only in the index, when the
    close record cannot fit a journal line even without its requests."""
    ns = load_script()
    import _cctally_journal as jr
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20))
    r.bound("last", 0, 40, 30, _CLOSE)
    real = jr.freeze_window_end_close

    def small_line(*args, **kwargs):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(jr, "_MAX_LINE_BYTES", 1500)
            return real(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(jr, "freeze_window_end_close", small_line)
        r.bound("too-large", _SETTLED, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, closed=False)
    assert not _evts("five_hour_block_close") and not _members(app)
    assert "stays open" in capsys.readouterr().err
    r.bound("retry", _SETTLED + 60, 41, 6, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, 20)


def test_876_the_stored_membership_follows_its_close(monkeypatch, tmp_path):
    """Detects a stored membership that disagrees with the close it belongs
    to: a rebuild restores it byte for byte, a correction replaces it, a
    correction without one and a tombstone clear it. A stale one would hide a
    later request or let one count twice."""
    ns = load_script()
    import _lib_five_hour_close as K
    app, _r, key = _closed_with(
        ns, monkeypatch, tmp_path, ("a", -10, 10), ("b", 60, 20))
    stored = _members(app)
    assert [(m["window"], m["count"]) for m in stored] == [(_key(_CLOSE), 2)]
    for replay in _APPLY_ONLY:
        m19._drive_replay(app, monkeypatch, replay)
        assert _members(app) == stored, replay

    event = _close_event(key, _CLOSE)

    def corrected(**pricing):
        payload = dict(event["payload"])
        payload["_pricing"] = {
            name: value for name, value in
            {**payload["_pricing"], **pricing}.items() if value is not None}
        _correct(app, [(event["id"], payload)])
        import _cctally_journal as jr
        jr.run_stats_ingest(mode="authoritative")
        _rebuild(app, monkeypatch)

    only_a = [K.member_digest("msg-a", "req-a")]
    corrected(members=K.fit_members(only_a, lambda doc: True))
    [replaced] = _members(app)
    assert (replaced["count"], replaced["requests"]) == (1, only_a[0])
    corrected(members=None, costBasis=None, closedBy=None)
    assert _members(app) == []
    _correct(app, [(event["id"], None)])
    _rebuild(app, monkeypatch)
    assert _members(app) == []


@pytest.mark.parametrize("damage", ["index", "journal"])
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


@pytest.mark.parametrize("beside", ["account", "unattributed"])
def test_876_a_crossing_during_another_sync_counts_its_accounts_usage(
        monkeypatch, tmp_path, capsys, beside):
    """Detects a crossing priced with another account's usage, or not
    recorded at all, because another process is syncing the cache: it is
    recorded at its own reading from what is committed, for its own account.
    Before #876 the transcripts, which name no account, answered instead. A
    later rederive, which sees the usage that process had not committed yet,
    leaves the recorded crossing alone."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    other = m19._unattributed()
    if beside == "account":
        other = m19._identity("A")
        m19._retain_session_input(app, "A", other, ())
        r.bound("other", -30, 40, 3, _CLOSE)
    m19._identity("B")
    _spend(app, other, ("other", -10, 5000))
    _spend(app, key, ("own", -10, 10))
    r.bound("healthy", 0, 40, 30, _CLOSE)
    _spend(app, key, ("own-later", 20, 20))
    with _held_lock("CACHE_LOCK_PATH"):
        r.bound("busy", 60, 40, 31, _CLOSE)
    _output, usd = _outputs(10, 20)
    crossing = _milestone(app, key, _CLOSE, 31)
    assert crossing["block_cost_usd"] == pytest.approx(usd, abs=1e-9)
    assert m19._epoch(crossing["captured_at_utc"]) == _NOW + 60
    _expect_usage(app, key, _CLOSE, 10, 20, closed=False)
    _spend(app, key, ("uncommitted", 30, 40))
    _rederived(app, capsys)
    assert _corrections(*_FIVE_HOUR_KINDS) == {}
    assert _milestone(app, key, _CLOSE, 31) == crossing


def test_876_a_cache_no_walk_vouches_for_records_no_crossing(
        monkeypatch, tmp_path, capsys):
    """Detects a crossing recorded at zero or from half a cache while another
    process rebuilds it: nothing is recorded, the block keeps its totals, and
    the next healthy reading records the crossing. A rederive over such a
    cache plans to remove no recorded crossing."""
    ns = load_script()
    import _cctally_cache as cc
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("own", -10, 10))
    r.bound("healthy", 0, 40, 30, _CLOSE)
    _spend(app, key, ("own-later", 20, 20))
    def without_a_verdict():
        cache = app.open_cache_db()
        cache.executemany("DELETE FROM cache_meta WHERE key = ?",
                          [(name,) for name in cc._claude_verdict_keys()])
        cache.commit()
        return cache

    without_a_verdict().close()
    with _held_lock("CACHE_LOCK_PATH"):
        r.bound("rebuilding", 60, 40, 31, _CLOSE)
    assert _crossed(app, key, _CLOSE)[-1] == 30
    _expect_usage(app, key, _CLOSE, 10, closed=False)
    r.bound("healthy-again", 120, 40, 31, _CLOSE)
    _output, usd = _outputs(10, 20)
    assert _milestone(app, key, _CLOSE, 31)["block_cost_usd"] == (
        pytest.approx(usd, abs=1e-9))
    _expect_usage(app, key, _CLOSE, 10, 20, closed=False)

    import _cctally_rederive
    cache = without_a_verdict()
    try:
        plan = _cctally_rederive.plan_claude_usage(
            m19._journal_records(), cache_conn=cache, journal_high_water=None)
    finally:
        cache.close()
    assert {a.disposition for a in plan.actions
            if a.kind == "five_hour_milestone"} <= {"supersede"}, plan.actions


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


def _cards(monkeypatch, **cards):
    """Install a pricing revision with these claude cards added or changed."""
    import _lib_pricing as pricing
    present = pricing.current_pricing_snapshot()
    revision = repricing._pricing_revision(
        pricing, date="2026-12-31", claude_prices={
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


@pytest.mark.parametrize("trigger", ["earlier-capture", "copy"])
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


@pytest.mark.parametrize("change", ["cards", "pruned"])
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


def test_876_a_rederive_without_any_retained_usage_reports_the_gap(
        monkeypatch, tmp_path, capsys):
    """Detects a rederive that takes an account whose usage is gone from the
    cache for one that used nothing, and restates or drops its window-end
    close: it stops with the typed gap and writes nothing."""
    ns = load_script()
    app, _r, _key_ = _closed_with(ns, monkeypatch, tmp_path, ("a", -10, 10))
    before = _full_state(app), m19._journal_records()
    cache = app.open_cache_db()
    assert cache.execute("DELETE FROM session_entries").rowcount >= 1
    cache.commit()
    cache.close()
    capsys.readouterr()
    args = app.build_parser().parse_args(
        ["db", "rederive", "--family", "claude-usage", "--yes", "--json"])
    assert args.func(args) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "missing-source", report
    assert "no Claude session_entries for positive usage" in json.dumps(report)
    assert (_full_state(app), m19._journal_records()) == before


@pytest.mark.parametrize("cards", ["same", "doubled"])
def test_876_a_completion_of_an_older_reading_keeps_the_close(
        monkeypatch, tmp_path, cards):
    """Detects a completion that decides a close from what it derives: a
    reading of the closed window was never derived, so two of the
    completion's three passes replay the window with and without it. The
    reading's own crossing comes back and the close stays exactly live's,
    also when the cards changed since."""
    ns = load_script()
    app, r, key = _deferred_then_closed(
        ns, monkeypatch, tmp_path, trigger="earlier-capture")
    live = _full_state(app)
    closed = _block_state(app, _CLOSE)
    _forget(r.obs["delayed"])
    if cards == "doubled":
        _doubled_cards(monkeypatch)
    _lose_index(app, monkeypatch)
    assert _crossed(app, key, _CLOSE)[-1] == 32, "non-vacuity: completed"
    now = _block_state(app, _CLOSE)
    if cards == "same":
        # The recovered crossing carries no alert latch: it never fired.
        assert _milestone(app, key, _CLOSE, 32)["alerted_at"] is None
        for state in (live, now):
            state["five_hour_milestones"] = [
                json.dumps({**json.loads(row), "alerted_at": None},
                           sort_keys=True)
                for row in state["five_hour_milestones"]]
        m19._assert_same(
            {"five_hour_milestones": [
                row for row in live["five_hour_milestones"]
                if json.loads(row)["five_hour_window_key"] == _key(_CLOSE)]},
            {"five_hour_milestones": now["five_hour_milestones"]})
    for state in (closed, now):
        del state["five_hour_milestones"]
    m19._assert_same(closed, now)


def test_876_readings_behind_the_trigger_in_its_cycle_find_the_block_closed(
        monkeypatch, tmp_path, capsys):
    """Detects a replay that closes a block at the close's own journal line,
    behind the rest of the cycle that made it: a delayed reading of the old
    window right behind the trigger would still move the block, and a
    successor's crossing there, recovered by a completion, would count a
    request the closed block counted and that moved past the reset since."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("moves", -10, 10), ("after", 60, 20),
           ("own", _SETTLED + 10, 40))
    r.bound("last", 0, 40, 30, _CLOSE)
    r.bound("trigger", _SETTLED, 41, 4, _SUCCESSOR, batched=True)
    r.bound("delayed", 100, 40, 32, _CLOSE, batched=True)
    r.bound("behind", _SETTLED + 60, 41, 5, _SUCCESSOR)
    live = _block_state(app)
    _expect_usage(app, key, _CLOSE, 10, 20)
    _rebuild(app, monkeypatch)
    m19._assert_same(live, _block_state(app))
    _rederived(app, capsys)
    assert _corrections(*_FIVE_HOUR_KINDS) == {}
    # The completion replays the whole cycle for the first reading's sake.
    crossing = _milestone(app, key, _SUCCESSOR, 5)
    _output, own_usd = _outputs(40)
    assert crossing["block_cost_usd"] == pytest.approx(own_usd, abs=1e-9)
    _spend(app, key, ("moves", _SETTLED + 30, 8000))
    _forget(r.obs["last"])
    _forget(r.obs["behind"])
    _lose_index(app, monkeypatch)
    _expect_usage(app, key, _CLOSE, 10, 20)
    assert _milestone(app, key, _SUCCESSOR, 5)["block_cost_usd"] == (
        pytest.approx(own_usd, abs=1e-9))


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


def test_876_a_plan_expires_when_a_closes_requests_change_identity(
        monkeypatch, tmp_path):
    """Detects a reviewed rederive applied to other usage than it was planned
    over: a close names its requests, so a request that changed identity, and
    nothing else, must change the plan's cache fingerprint."""
    ns = load_script()
    app, _r, _key_ = _closed_with(ns, monkeypatch, tmp_path, ("a", -10, 10))
    import _cctally_rederive
    prints = []
    cache = app.open_cache_db()
    try:
        for request in ("one", "two"):
            assert cache.execute("UPDATE session_entries SET req_id = ? "
                                 "WHERE msg_id = 'msg-a'",
                                 (request,)).rowcount == 1
            prints.append(_cctally_rederive.plan_claude_usage(
                m19._journal_records(), cache_conn=cache,
                journal_high_water=None).cache_fingerprint)
    finally:
        cache.close()
    assert prints[0] != prints[1]


def test_876_the_historical_rule_never_closes_a_window_end_block(
        monkeypatch, tmp_path, capsys):
    """Detects a replay closing a block without an opening on its successor's
    arrival, and so with the usage up to its last reading, although live
    closed it at its window's end: the trigger is not found, so the retained
    close lands at its own position, behind the successor."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20))
    with monkeypatch.context() as patch:
        _without_openings(patch)
        r.bound("last", 0, 40, 30, _CLOSE)
    _weekly_only(app, r, "trigger", _SETTLED, 41, batched=True)
    r.bound("successor", _SETTLED + 60, 41, 5, _SUCCESSOR)
    _expect_usage(app, key, _CLOSE, 10, 20)
    event = _close_event(key, _CLOSE)
    lost = json.loads(json.dumps(event["payload"]))
    lost["_pricing"]["closedBy"]["id"] = "an-observation-never-replayed"
    _correct(app, [(event["id"], lost)])
    _rebuild(app, monkeypatch)
    live = _block_state(app)
    import _cctally_five_hour_close as close
    import _cctally_rederive
    cache = app.open_cache_db()
    try:
        with monkeypatch.context() as patch:
            _without_openings(patch)
            derived = _cctally_rederive._derive_desired_events(
                m19._journal_records(), cache, tmp_path,
                retained_closes=close.RetainedCloses(
                    [{**event, "payload": lost}]))
    finally:
        cache.close()
    [derived] = [record for record in derived
                 if record["payload"]["kind"] == "five_hour_block_close"]
    assert derived["payload"]["_pricing"] == lost["_pricing"]
    _rederived(app, capsys)
    [kept] = _corrections("five_hour_block_close").values()
    assert not kept["batch"].startswith("rederive:"), kept
    m19._assert_same(live, _block_state(app))


_NEW_MODEL = "claude-unreleased-9"


@pytest.mark.parametrize("case", ["provable", "pruned", "incomplete"])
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


@pytest.mark.parametrize("late", ["final", "speed"])
def test_876_a_late_final_or_speed_leaves_an_open_blocks_crossing(
        monkeypatch, tmp_path, capsys, late):
    """Detects a rederive rewriting a recorded crossing of an open block:
    a request's final version, or its speed, arrives after the crossing that
    counted its partial version."""
    ns = load_script()
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("a", -10, 10), ("b", -5, 1, "claude-opus-4-8"))
    r.bound("one", 0, 40, 30, _CLOSE)
    r.bound("two", 100, 40, 31, _CLOSE)
    recorded = _block_state(app)["five_hour_milestones"]
    if late == "final":
        _spend(app, key, ("b", -5, 5000, "claude-opus-4-8"))
    else:
        cache = app.open_cache_db()
        cache.execute("UPDATE session_entries SET speed = 'fast' "
                      "WHERE msg_id = 'msg-b'")
        cache.commit()
        cache.close()
    r.bound("three", 200, 40, 32, _CLOSE)
    assert _milestone(app, key, _CLOSE, 32)["block_cost_usd"] > (
        _milestone(app, key, _CLOSE, 31)["block_cost_usd"]), (
        "non-vacuity: the late version changes the price")
    _rederived(app, capsys)
    assert _corrections(*_FIVE_HOUR_KINDS) == {}
    assert _block_state(app)["five_hour_milestones"][:len(recorded)] == (
        recorded)


def test_876_a_rederive_keeps_a_close_an_older_release_made(
        monkeypatch, tmp_path, capsys):
    """Detects a rederive retiring a close no current rule derives: an older
    release owned the index after the journal changed rule and closed a block
    on its successor's arrival. The close stays, labelled historical, and so
    does everything a rebuild makes of it."""
    ns = load_script()
    import _cctally_five_hour_close as close
    app, r, key = _start(ns, monkeypatch, tmp_path, offsets=())
    _spend(app, key, ("before", -10, 10), ("after", 60, 20))
    r.bound("marked", 0, 40, 30, _CLOSE)
    with monkeypatch.context() as patch:
        _without_close_policy(patch)
        patch.setattr(close, "close_rule_active", lambda conn: False)
        r.bound("older", 30, 41, 1, _OVERLAP)
    live = _full_state(app)
    block = _expect_usage(app, key, _CLOSE, 10)
    assert "costBasis" not in json.loads(block["pricing_provenance_json"])
    _rebuild(app, monkeypatch)
    m19._assert_same(live, _full_state(app))
    assert _rederived(app, capsys)["status"] == "no-op", _corrections()
    closed = _block_state(app, _CLOSE)
    r.bound("owed", 40, 41, 2, _OVERLAP, batched=True)
    _lose_index(app, monkeypatch)
    m19._assert_same(closed, _block_state(app, _CLOSE))
