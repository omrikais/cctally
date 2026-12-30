"""#797 T7 — the reviewed `retract` disposition (spec section 4.7, Q5, D4;
section 6 T7; acceptance A7).

A fake-reset storm is journalled through the real bound recording kernel
(`record_usage_bound`, the direct recipe the discriminator does not cover,
R2): a genuine redeem L0 after a 74, then an idle session replaying its
cached 74 (A1, A2, A3) before each fresh low (L1, L2, L3), so each low mints
a `week_reset` whose pre-credit value is the stale 74 and each replay seeds a
milestone at 74 in the epoch it lands in. A schema-3 reviewed manifest then
retracts the replays through the real `db rederive` command (preview, then
apply with the previewed plan hashes).

`retract` is counterfactual weekly exclusion: weekly detection is suppressed
for a retracted observation during the reviewed replay exactly as for
`hold`, but it is not in hold's dependency-preservation set, so outcomes are
retained, superseded or tombstoned by the corrected replay. `hold` keeps its
#858 semantics, and on the same storm still keeps a fake reset alive through
the milestone that cites the held snapshot — the control that tells the two
dispositions apart.

On the parent every schema-3 manifest is refused ("requires schemaVersion 1
or 2"), which is the RED reason of the retraction cases.
"""
from __future__ import annotations

import collections
import json

import pytest

import _outcome_quarantine_trace as T

WEEK_END = "2026-10-24T05:00:00Z"
FIVE_END = "2026-10-22T12:00:00Z"
DAY = "2026-10-22T"

#: The storm (source, capture, weekly, five-hour) and each step's name.
STORM = (
    ("P70", "api", "08:00:00", 70, 10),
    ("P74", "api", "09:00:00", 74, 12),
    ("L0", "api", "09:31:00", 0, 13),          # the genuine redeem
    ("A1", "statusline", "09:32:00", 74, 13),  # stale replay
    ("L1", "api", "09:33:00", 0, 14),          # fake reset R1
    ("A2", "statusline", "09:34:00", 74, 15),  # stale replay, five-hour rise
    ("L2", "api", "09:35:00", 1, 15),          # fake reset R2
    ("A3", "statusline", "09:36:00", 74, 15),  # stale replay
    ("L3", "api", "09:37:00", 1, 16),          # fake reset R3
    ("G", "api", "09:40:00", 3, 17),           # genuine growth
)


# --- the store -----------------------------------------------------------------


def _app(monkeypatch, tmp_path):
    app = T.make_app(monkeypatch, tmp_path)
    for name in ("A", "B", "unattributed"):
        T.retain_session_input(app, name)
    return app


def _record(app, monkeypatch, steps) -> dict:
    """Record ``steps`` through the real bound kernel; their observation ids
    by step name."""
    ids = {}
    for name, source, at, weekly, five in steps:
        before = {r["id"] for r in T.journal_records() if r.get("t") == "obs"}
        T.current(app, monkeypatch, at=DAY + at + "Z", weekly=weekly,
                  week_end=WEEK_END, five=five, five_end=FIVE_END,
                  source=source)
        [new] = [r["id"] for r in T.journal_records()
                 if r.get("t") == "obs" and r["id"] not in before]
        ids[name] = new
    return ids


def _storm(app, monkeypatch) -> dict:
    return _record(app, monkeypatch, STORM)


def _active() -> dict:
    """Every effective active event: id -> payload."""
    import _lib_journal as J
    selection = J.resolve_effective_events(T.journal_records())
    return {event_id: dict(selected.record.get("payload") or {})
            for event_id, selected in selection.by_id.items()
            if selected.status == "active" and selected.record is not None}


def _of(kind, active=None) -> dict:
    active = _active() if active is None else active
    return {k: v for k, v in active.items() if v.get("kind") == kind}


def _resets(active=None) -> list:
    return sorted(p["origin_observation_id"]
                  for p in _of("week_reset", active).values())


def _wr(ids, name) -> str:
    return f"wr:{T.identity('A')}:origin:{ids[name]}"


def _milestones(active=None) -> dict:
    """Weekly milestones: id -> (threshold, reset ref, cited snapshot)."""
    return {k: (p["percent_threshold"], p["reset_event_ref"],
                p["usage_snapshot_ref"])
            for k, p in _of("percent_milestone", active).items()}


def _stats(app, sql, params=()):
    conn = app.open_db()
    try:
        return [tuple(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _logical(app) -> dict:
    """The stats index's outcome state as multisets (Counter), for live =
    rebuild = rederive comparisons."""
    return {
        "resets": collections.Counter(_stats(
            app, "SELECT account_key, origin_observation_id, "
                 "observed_pre_credit_pct, effective_reset_at_utc "
                 "FROM week_reset_events")),
        "milestones": collections.Counter(_stats(
            app, "SELECT account_key, week_start_date, percent_threshold, "
                 "captured_at_utc FROM percent_milestones")),
        "five_hour_milestones": collections.Counter(_stats(
            app, "SELECT account_key, five_hour_window_key, percent_threshold, "
                 "captured_at_utc FROM five_hour_milestones")),
        "snapshots": collections.Counter(_stats(
            app, "SELECT captured_at_utc, weekly_percent, "
                 "weekly_observation_held, five_hour_percent "
                 "FROM weekly_usage_snapshots")),
    }


# --- the command -----------------------------------------------------------------


def _manifest(tmp_path, decisions, *, version=3, name="review.json",
              identity=(), reason="Reviewed stale status-line replays"):
    import _cctally_journal as jr
    hw = jr.journal_high_water()
    body = {
        "schemaVersion": version,
        "journalHighWater": {"segment": hw[0], "offset": hw[1]},
        "journalPrefixHash": jr.journal_prefix_hash(hw),
        "reviewedAt": "2026-10-23T12:00:00Z",
        "reason": reason,
        "weeklyAxisDecisions": [
            {"observationId": obs, "disposition": disposition}
            for obs, disposition in decisions],
        "snapshotIdentityDecisions": list(identity),
    }
    path = tmp_path / name
    path.write_text(json.dumps(body))
    return path


def _rederive(app, capsys, path=None, *, yes=False):
    argv = ["db", "rederive", "--family", "claude-usage", "--json"]
    if path is not None:
        argv += ["--reviewed-weekly-decisions", str(path)]
    if yes:
        argv.append("--yes")
    capsys.readouterr()
    args = app.build_parser().parse_args(argv)
    rc = args.func(args)
    out = capsys.readouterr().out.strip().splitlines()
    return rc, json.loads(out[-1])


def _apply(app, capsys, path):
    """Preview, pin the two plan hashes, apply; the preview and the applied
    payload."""
    rc, preview = _rederive(app, capsys, path)
    assert rc == 0 and preview["status"] == "preview", preview
    body = json.loads(path.read_text())
    body.update(expectedBaselinePlanHash=preview["baselinePlanHash"],
                expectedDecisionPlanHash=preview["decisionPlanHash"])
    path.write_text(json.dumps(body))
    rc, applied = _rederive(app, capsys, path, yes=True)
    assert rc == 0 and applied["status"] == "applied", applied
    return preview, applied


def _no_actions(payload) -> bool:
    return all(payload["actionCounts"][k] == 0
               for k in ("supersede", "tombstone", "add"))


# --- manifest schema 3 and payload schema 3 --------------------------------------


def test_manifest_v3_decodes_retract_into_the_hold_projection(
        monkeypatch, tmp_path):
    """One strict decoder: a retraction persists as an ordinary `hold` in
    `weekly_axis_decisions` plus the canonical `weekly_axis_retractions`
    list, under the existing op kind at payload schema 3."""
    app = _app(monkeypatch, tmp_path)
    import _cctally_rederive as R    # the module the loaded app uses
    ids = _storm(app, monkeypatch)
    path = _manifest(tmp_path, [(ids["A3"], "retract"), (ids["A1"], "retract"),
                                (ids["G"], "accept"), (ids["P70"], "hold")])
    op = R._reviewed_weekly_op_from_manifest(path)
    payload = op["payload"]
    assert payload["kind"] == "claude_weekly_observation_decision_v2"
    assert payload["schema_version"] == 3
    assert payload["weekly_axis_decisions"] == sorted([
        {"observationId": ids["A1"], "disposition": "hold"},
        {"observationId": ids["A3"], "disposition": "hold"},
        {"observationId": ids["G"], "disposition": "accept"},
        {"observationId": ids["P70"], "disposition": "hold"},
    ], key=lambda item: item["observationId"])
    assert payload["weekly_axis_retractions"] == sorted([ids["A1"], ids["A3"]])


@pytest.mark.parametrize("mutation, message", [
    ("duplicate", "duplicate"),
])
def test_manifest_v3_strict_decode_refuses(monkeypatch, tmp_path, mutation,
                                           message):
    app = _app(monkeypatch, tmp_path)
    import _cctally_rederive as R
    import _lib_rederive as L
    ids = _record(app, monkeypatch, STORM[:4])
    decisions = [(ids["A1"], "retract")]
    version = 3
    if mutation == "v2-retract":
        version = 2
    elif mutation == "duplicate":
        decisions = [(ids["A1"], "retract"), (ids["A1"], "hold")]
    elif mutation == "bad-disposition":
        decisions = [(ids["A1"], "retracted")]
    path = _manifest(tmp_path, decisions, version=version)
    if mutation == "unknown-key":
        body = json.loads(path.read_text())
        body["weeklyAxisRetractions"] = [ids["A1"]]
        path.write_text(json.dumps(body))
    with pytest.raises(L.RederiveConflict, match=message):
        R._reviewed_weekly_op_from_manifest(path)


def _v3_payload(ids, **over):
    payload = {
        "kind": "claude_weekly_observation_decision_v2",
        "schema_version": 3,
        "journal_high_water": {"segment": "observations-2026-10.jsonl",
                               "offset": 1},
        "journal_prefix_hash": "sha256:" + "0" * 64,
        "reason": "r",
        "weekly_axis_decisions": [
            {"observationId": ids[0], "disposition": "hold"},
            {"observationId": ids[1], "disposition": "hold"}],
        "weekly_axis_retractions": [ids[0]],
        "snapshot_identity_decisions": [],
    }
    payload.update(over)
    return payload


@pytest.mark.parametrize("over", [
    # a retraction that references no same-op projected hold
    {"weekly_axis_retractions": ["o:00000000000000ff"]},
    # a retraction whose projection is an accept
    {"weekly_axis_decisions": [
        {"observationId": "o:0000000000000001", "disposition": "accept"}],
     "weekly_axis_retractions": ["o:0000000000000001"]},
    # non-canonical lists
    {"weekly_axis_retractions": ["o:0000000000000002", "o:0000000000000001"]},
    {"weekly_axis_retractions": ["o:0000000000000001", "o:0000000000000001"]},
    # a literal `retract` never appears in the projection
    {"weekly_axis_decisions": [
        {"observationId": "o:0000000000000001", "disposition": "retract"}],
     "weekly_axis_retractions": []},
    # schema 3 requires the list
    {"weekly_axis_retractions": None},
])
def test_payload_v3_strict_decode_refuses(over):
    import _lib_rederive as L
    ids = ("o:0000000000000001", "o:0000000000000002")
    payload = _v3_payload(ids, **over)
    if payload["weekly_axis_retractions"] is None:
        del payload["weekly_axis_retractions"]
    with pytest.raises(L.RederiveConflict):
        L.decode_reviewed_weekly_payload(payload)


def test_payload_decode_and_latest_decision_wins():
    import _lib_rederive as L
    a, b = "o:0000000000000001", "o:0000000000000002"
    decoded = L.decode_reviewed_weekly_payload(_v3_payload((a, b)))
    assert decoded.dispositions == {a: "retract", b: "hold"}
    v2 = dict(_v3_payload((a, b)), schema_version=2)
    del v2["weekly_axis_retractions"]
    assert L.decode_reviewed_weekly_payload(v2).dispositions == {
        a: "hold", b: "hold"}
    # hold then retract -> retract; retract then accept -> accept; retract
    # then hold -> hold (the latest logical decision per observation wins).
    later = _v3_payload((b, a), weekly_axis_retractions=[b])
    accept = dict(v2, weekly_axis_decisions=[
        {"observationId": a, "disposition": "accept"}])
    assert L.effective_reviewed_weekly_dispositions(
        [_v3_payload((a, b)), later]) == {a: "hold", b: "retract"}
    assert L.effective_reviewed_weekly_dispositions(
        [_v3_payload((a, b)), accept]) == {a: "accept", b: "hold"}
    assert L.effective_reviewed_weekly_dispositions(
        [v2, _v3_payload((a, b))]) == {a: "retract", b: "hold"}


# --- the storm: hold versus retract ----------------------------------------------


def _milestones_expected(ids) -> dict:
    account = T.identity("A")
    week = "2026-10-17"
    genuine = {
        f"pm:{account}:{week}:0:{p}": (
            p, "0", f"sa:{ids['P70' if p == 70 else 'P74']}")
        for p in (70, 71, 72, 73, 74)}
    epoch = _wr(ids, "L0")
    genuine.update({
        f"pm:{account}:{week}:{epoch}:1": (1, epoch, f"sa:{ids['L2']}"),
        f"pm:{account}:{week}:{epoch}:2": (2, epoch, f"sa:{ids['G']}"),
        f"pm:{account}:{week}:{epoch}:3": (3, epoch, f"sa:{ids['G']}"),
    })
    return genuine


def test_retract_durably_converges_without_the_manifest(
        monkeypatch, tmp_path, capsys):
    """apply -> rebuild -> plain rederive -> rebuild -> plain rederive: zero
    remaining correction actions, no fake identity resurrected, live =
    rebuilt = rederived as multisets, without resupplying the manifest."""
    app = _app(monkeypatch, tmp_path)
    ids = _storm(app, monkeypatch)
    fakes = {_wr(ids, n) for n in ("L1", "L2", "L3")}
    path = _manifest(tmp_path, [(ids[n], "retract") for n in ("A1", "A2", "A3")])
    _apply(app, capsys, path)
    live = _logical(app)
    assert sum(live["resets"].values()) == 1
    states = []
    for _round in range(2):
        T.rebuild(app)
        states.append(_logical(app))
        rc, plain = _rederive(app, capsys, yes=True)
        assert rc == 0 and plain["status"] == "no-op", plain
        assert _no_actions(plain), plain["actionCounts"]
        states.append(_logical(app))
        assert not fakes & set(_active())
    for state in states:
        assert state == live
    assert _milestones() == _milestones_expected(ids)


def test_interrupted_retract_application_recovers_to_the_same_state(
        monkeypatch, tmp_path, capsys):
    """A crash after the durable decision op and before its batch: a plain
    rederive (no manifest) completes the decision's batch — the previewed
    batch id — and reaches the uninterrupted final state."""
    app = _app(monkeypatch, tmp_path)
    import _cctally_rederive as R    # the module the loaded app uses
    ids = _storm(app, monkeypatch)
    path = _manifest(tmp_path, [(ids[n], "retract") for n in ("A1", "A2", "A3")])
    rc, preview = _rederive(app, capsys, path)
    assert rc == 0
    body = json.loads(path.read_text())
    body.update(expectedBaselinePlanHash=preview["baselinePlanHash"],
                expectedDecisionPlanHash=preview["decisionPlanHash"])
    path.write_text(json.dumps(body))

    def crash(stage):
        if stage == "after-reviewed-decision-op":
            raise RuntimeError("simulated crash after durable op")

    monkeypatch.setattr(R, "_REDERIVE_CRASH_HOOK", crash)
    op = R._reviewed_weekly_op_from_manifest(path)
    with pytest.raises(RuntimeError, match="durable op"):
        R.apply_db_rederive(
            "claude-usage", reviewed_op=op,
            expected_plan_hashes=(preview["baselinePlanHash"],
                                  preview["decisionPlanHash"]))
    monkeypatch.setattr(R, "_REDERIVE_CRASH_HOOK", None)
    assert not any(r.get("t") == "correction_batch" for r in T.journal_records()
                   if r.get("family") == "claude-usage")
    rc, recovered = _rederive(app, capsys, yes=True)
    # The durable op is the decision; the plain rederive appends its batch.
    assert rc == 0 and recovered["status"] == "applied", (
        recovered["status"], recovered["batchId"], preview["batchId"],
        recovered["actionCounts"])
    assert recovered["batchId"] == preview["batchId"]
    assert _resets() == [ids["L0"]]
    assert _milestones() == _milestones_expected(ids)
    rc, plain = _rederive(app, capsys, yes=True)
    assert rc == 0 and plain["status"] == "no-op", plain


# --- the burst guard --------------------------------------------------------------


def test_burst_guard_still_refuses_an_unrelated_unsafe_addition(
        monkeypatch, tmp_path, capsys):
    """A schema-3 manifest that retracts one observation and accepts three
    lows whose resets share one key still refuses (exit 2,
    `week-reset-add-burst`) before anything is appended."""
    import _cctally_journal as jr
    import _lib_journal as J
    app = _app(monkeypatch, tmp_path)
    ids = _record(app, monkeypatch, (("P", "api", "06:00:00", 4, 8),
                                     ("Z", "api", "07:00:00", 5, 9)))
    account = T.identity("A")
    raw = []
    for minute, weekly in enumerate((60.0, 10.0, 60.0, 10.0, 60.0, 10.0)):
        captured = f"{DAY}08:{minute:02d}:00Z"
        raw.append(J.make_obs(
            at=captured, src="record-usage", provider="claude",
            account=account, payload={
                "captured_at": captured, "source": "api",
                "weekly_percent": weekly, "resets_at": T.epoch(WEEK_END)}))
    jr.append_records(raw)
    lows = [r["id"] for r in raw if r["payload"]["weekly_percent"] == 10.0]
    path = _manifest(tmp_path, [(ids["Z"], "retract"),
                                *[(o, "accept") for o in lows]])
    before = [r for r in T.journal_records()]
    rc, payload = _rederive(app, capsys, path)
    assert rc == 2, payload
    assert payload["planGuard"] is not None, payload["conflicts"]
    assert payload["planGuard"]["code"] == "week-reset-add-burst"
    assert payload["planGuard"]["violations"][0]["addCount"] == 3
    assert T.journal_records() == before


# --- the operator's correction flow: an earlier hold, then the retraction ------

# --- the operator's store shape: fakes an earlier hold left in place ------------

# --- D4: a reviewed decision whose plan is empty ---------------------------------
#
# The documented split procedure (docs/commands/db.md) applies a later manifest
# whose retractions an earlier decision already holds, so its decision plan is
# empty. Its apply appends an empty completed correction batch right after the
# op, so the plain path reads the decision as finished; without it every later
# plain rederive refuses once any other record follows the op, and drift is
# never applied again.

def test_plain_rederive_with_an_empty_plan_writes_no_batch(
        monkeypatch, tmp_path, capsys):
    """D4 control, detects the empty batch leaking onto the plain path: with
    no reviewed decision and nothing to correct, an applied plain rederive
    appends nothing."""
    app = _app(monkeypatch, tmp_path)
    _storm(app, monkeypatch)
    before = T.journal_records()
    rc, plain = _rederive(app, capsys, yes=True)
    assert rc == 0 and plain["status"] == "no-op", plain
    assert T.journal_records() == before


# --- #1015 T1: correction ordering is materialization (spec 5.1, section 7) -----
#
# A reviewed decision changes the population only when a completed correction
# batch materializes it, whatever produced the batch. The published lineage
# facts — each reviewed op's journal coordinate, each completed batch's commit
# coordinate and footprint, each decision's decoded disposition — must be
# identical on live ingest, an ordinary rebuild, a correction rebuild and a
# completing rebuild, or a fit's assessment would depend on the path that
# published its inputs.


@pytest.mark.parametrize("actions, predecessors, expected", [
    # replacement A -> B, then a later action on the same id sees B
    ([("e", 1, "replace", ("claude", "B")), ("e", 2, "replace", ("claude", "C"))],
     {"e": ("active", ("claude", "A"))},
     {("claude", "A"), ("claude", "B"), ("claude", "C")}),
    # tombstone of a tombstoned id removes nothing; its re-creation adds only
    # its own payload
    ([("e", 2, "tombstone", None), ("e", 3, "replace", ("claude", "B"))],
     {"e": ("tombstone", None)}, {("claude", "B")}),
    # a tombstone over nothing touches nothing
    ([("e", 0, "tombstone", None)], {}, set()),
    # a new event (explicit, or a replacement with no predecessor)
    ([("e", 0, "new", ("codex", "unattributed")),
      ("f", 1, "replace", ("claude", "*"))],
     {}, {("codex", "unattributed"), ("claude", "*")}),
    # an unresolvable owner is genuinely unknowable
    ([("e", 1, "replace", None)], {"e": ("active", None)}, {("*", "*")}),
    # a completed empty batch
    ([], {}, set()),
])
def test_batch_footprint_kernel(actions, predecessors, expected):
    """#1015 spec 5.1, detects a footprint computed from the wrong revision
    (a later final winner instead of the one effective at the action)."""
    import _lib_quota_lineage as L
    seen = []

    def predecessor_of(event_id, rev):
        seen.append((event_id, rev))
        found = predecessors.get(event_id)
        return None if found is None else L.Revision(*found)

    got = L.batch_footprint([L.Action(*a) for a in actions], predecessor_of)
    assert got == frozenset(expected)
    assert len(seen) == len({a[0] for a in actions if a[2] != "new"}), (
        "only the first action on an id consults the caller")
