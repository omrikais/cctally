"""Raw observations and retained cache through the operator rederive command."""

from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path


from conftest import load_isolated_cctally_module
from tests.test_rederive_command import _persistent_tree, _logical_dump


ACCOUNT = "acct-883-885-raw"
MODEL = "claude-3-5-sonnet-20241022"


def _raw_fixture(mod, points):
    import _lib_journal as journal
    import _cctally_rederive as command

    path = "/synthetic/883-885/session.jsonl"
    conn = mod.open_cache_db()
    conn.execute(
        "INSERT INTO session_files "
        "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at,session_id,project_path) "
        "VALUES (?,?,?,?,?,?,?)",
        (path, 1000, 1, 1000, "2026-07-25T12:00:00Z", "883-885", "/synthetic/883-885"),
    )
    for offset, stamp in enumerate(("2026-07-25T11:55:00+00:00",
                                    "2026-07-25T12:04:00+00:00",
                                    "2026-07-25T12:09:00+00:00",
                                    "2026-07-25T16:00:00+00:00")):
        conn.execute(
            "INSERT INTO session_entries "
            "(source_path,line_offset,timestamp_utc,model,input_tokens,output_tokens,"
            "cache_create_tokens,cache_read_tokens,cache_create_1h_tokens,account_key) "
            "VALUES (?,?,?,?,1000000,0,0,0,0,?)",
            (path, offset * 100, stamp, MODEL, ACCOUNT),
        )
    conn.commit()
    records = []
    for at, weekly, five, reset in points:
        records.append(journal.make_obs(
            at=at, src="record-usage", provider="claude", account=ACCOUNT,
            payload={"captured_at": at, "source": "statusline",
                     "weekly_percent": weekly,
                     "resets_at": int(dt.datetime(2026, 7, 27, tzinfo=dt.timezone.utc).timestamp()),
                     "five_hour_percent": five, "five_hour_resets_at": reset},
        ))
    plan = command.plan_claude_usage(
        records, cache_conn=conn,
        journal_high_water=("observations-2026-07.jsonl", 1),
    )
    conn.close()
    events = []
    for action in plan.actions:
        assert action.disposition == "add"
        payload = copy.deepcopy(action.payload)
        events.append(journal.make_evt(kind=payload.pop("kind"), id=action.event_id,
                                       at=action.at, payload=payload))
    return records, events


def _append_fixture(mod, records, events):
    import _cctally_journal as runtime

    runtime.append_records([*records, *events],
        now_utc=dt.datetime(2026, 7, 25, tzinfo=dt.timezone.utc))
    runtime.rebuild_stats_index(context=runtime.RebuildContext(trigger="test-fixture"))


def _manifest(tmp_path, records):
    import _cctally_journal as runtime

    high_water = runtime.journal_high_water()
    body = {
        "schemaVersion": 2,
        "journalHighWater": {"segment": high_water[0], "offset": high_water[1]},
        "journalPrefixHash": runtime.journal_prefix_hash(high_water),
        "reviewedAt": "2026-07-25T17:00:00Z",
        "reason": "Synthetic retained-evidence review for #883/#885",
        "weeklyAxisDecisions": [{"observationId": row["id"], "disposition": "hold"}
                                for row in records],
        "snapshotIdentityDecisions": [],
    }
    path = tmp_path / "reviewed-883-885.json"
    path.write_text(json.dumps(body))
    return path, body


def _command(mod, capsys, *, manifest=None, apply=False):
    args = ["db", "rederive", "--family", "claude-usage", "--json"]
    if manifest is not None:
        args += ["--reviewed-weekly-decisions", str(manifest)]
    if apply:
        args += ["--yes"]
    code = mod.cmd_db_rederive(mod.build_parser().parse_args(args))
    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert code == 0, (code, body, captured.err)
    return body


def _fingerprint(mod):
    import _cctally_rederive as command

    conn = mod.open_cache_db()
    try:
        return command._cache_fingerprint(conn)
    finally:
        conn.close()


def _apply_review(mod, capsys, tmp_path, held):
    path, body = _manifest(tmp_path, held)
    preview = _command(mod, capsys, manifest=path)
    body.update(expectedBaselinePlanHash=preview["baselinePlanHash"],
                expectedDecisionPlanHash=preview["decisionPlanHash"])
    path.write_text(json.dumps(body))
    before = _persistent_tree(mod.APP_DIR)
    pinned = _command(mod, capsys, manifest=path)
    assert _persistent_tree(mod.APP_DIR) == before
    applied = _command(mod, capsys, manifest=path, apply=True)
    assert applied["status"] == "applied", applied
    assert applied["planHash"] == pinned["planHash"]
    return applied


def _assert_final(mod, capsys, tmp_path, *, sequence, applied, fingerprint, issue=885):
    import _cctally_journal as runtime

    before = _persistent_tree(mod.APP_DIR)
    second = _command(mod, capsys)
    assert second["status"] == "no-op", second
    assert all(second["actionCounts"][kind] == 0
               for kind in ("add", "supersede", "tombstone")), second
    assert _persistent_tree(mod.APP_DIR) == before
    assert _fingerprint(mod) == fingerprint
    independent = tmp_path / "883-885-raw-independent.db"
    runtime.rebuild_stats_index(context=runtime.RebuildContext(trigger="test-fixture"),
                                target_path=independent, update_quota_cache=False)
    assert _logical_dump(mod.DB_PATH) == _logical_dump(independent)
    print(json.dumps({"issue": issue, "sequence": sequence,
                      "applyStatus": applied["status"],
                      "applyActions": applied["actionCounts"],
                      "nextStatus": second["status"],
                      "nextActions": second["actionCounts"],
                      "stableCache": True, "writeFreePreview": True,
                      "independentRebuildParity": True}))


def test_raw_command_weekly_marker_converges_885(tmp_path, monkeypatch, capsys):
    """Current raw replay proves the historical marker before hold merging.

    Only retained derived historical facts are changed: the close and its
    first crossings represent the pre-card $0 state, with stale weekly axes.
    The normally derived cache population proves the unmarked close's marker.
    """
    mod = load_isolated_cctally_module(tmp_path, monkeypatch)
    import _cctally_rederive as command
    import _lib_journal as journal
    import _cctally_journal as runtime

    points = [("2026-07-25T12:00:00Z", 60., 1., "2026-07-25T15:00:00Z"),
              ("2026-07-25T12:05:00Z", 63., 2., "2026-07-25T15:00:00Z"),
              ("2026-07-25T12:10:00Z", 15., 3., "2026-07-25T15:00:00Z"),
              ("2026-07-25T16:05:00Z", 15., 1., "2026-07-25T20:00:00Z")]
    records, events = _raw_fixture(mod, points)
    close = next(e for e in events if e["payload"]["kind"] == "five_hour_block_close")
    window = close["payload"]["five_hour_window_key"]
    p = close["payload"]
    p.update(total_cost_usd=0., seven_day_pct_at_block_end=63.,
             crossed_seven_day_reset=0, pricing_provenance_json=None)
    p.pop("_pricing")
    for child in p["_models"] + p["_projects"]:
        child["cost_usd"] = 0.
    for e in events:
        p = e["payload"]
        if p["kind"] == "five_hour_milestone" and p["five_hour_window_key"] == window:
            p["block_cost_usd"] = 0.
            if p["marginal_cost_usd"] is not None:
                p["marginal_cost_usd"] = 0.
            # A retained historical notification is not replay-derived.
            p["alerted_at"] = "2026-07-25T12:06:00Z"
    _append_fixture(mod, records, events)
    fingerprint = _fingerprint(mod)
    applied = _apply_review(mod, capsys, tmp_path, [records[1]])
    retained = mod.read_rederive_journal_prefix()[0]
    selected = journal.resolve_effective_events(retained)
    final = selected.by_id[close["id"]].record["payload"]
    assert final["total_cost_usd"] == 0.
    assert final["seven_day_pct_at_block_end"] == 15.
    assert final["crossed_seven_day_reset"] == 1
    assert final["_pricing"]["basis"] == "historical-zero-cost-inference"
    for e in events:
        p = e["payload"]
        if p["kind"] == "five_hour_milestone" and p["five_hour_window_key"] == window:
            f = selected.by_id[e["id"]].record
            assert f["at"] == e["at"]
            assert f["payload"] == p
    _assert_final(mod, capsys, tmp_path, sequence="weekly-marker", applied=applied,
                  fingerprint=fingerprint)
