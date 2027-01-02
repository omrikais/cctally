"""#901 spec §5.5 / §5.7 / G7: the `writeIo` object, its golden, and the
`dashboard-perf` rows in the approved wording."""
import argparse
import json
import pathlib
import sys

import pytest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

import _lib_write_io as wio  # noqa: E402

S = 1_000_000_000
KiB = 1024
MiB = 1024 * KiB
GOLDEN = (pathlib.Path(__file__).resolve().parent / "fixtures"
          / "dashboard-perf" / "write-io.golden.json")
WALL = 1_791_030_600            # 2026-10-03T12:30:00Z


def scenario(*, hold=False):
    """Deterministic writer: 100 KiB/s of steady writes, a publication every
    5 s and a registered local instance."""
    clock = {"ns": 1000 * S}
    wio.reset_for_tests(
        counter=wio.ProcessWriteCounter(
            platform="darwin", darwin_reader=lambda _pid=None: int(
                100 * KiB * (clock["ns"] / S - 1000))),
        clock_ns=lambda: clock["ns"], wall_s=lambda: WALL)
    if hold:
        wio.hold_admission()
    wio.register_local_instance(instance_id="0123456789abcdef",
                                host="127.0.0.1", port=8789, pid=4242)
    wio.note_publication(cold=True)
    while clock["ns"] < 1310 * S:
        clock["ns"] += 5 * S
        wio.note_publication(cold=False)
    return clock


@pytest.fixture(autouse=True)
def _reset():
    wio.reset_for_tests()
    yield
    wio.reset_for_tests()


def test_the_write_io_object_matches_its_golden():
    scenario()
    payload = wio.write_io_payload()
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    assert rendered == GOLDEN.read_text(encoding="utf-8")
    assert list(payload) == [
        "status", "reason", "source", "scope", "instanceId", "sampledAt",
        "windowSeconds", "bytesWritten", "bytesPerMinute", "tickCount",
        "meanBytesPerTick", "coldStartup", "children", "budget"]


def test_a_held_startup_keeps_the_warming_phrase_and_publishes_the_hold():
    """#939 D5. Detects: the admission hold changing rendered text (doctor and
    dashboard-perf must keep saying "no samples yet (needs 5 minutes)"), or
    the hold's state missing from the published object."""
    import _cctally_dashboard_perf as perf

    scenario(hold=True)
    payload = wio.write_io_payload()
    cold = payload["coldStartup"]
    assert (cold["admitted"], cold["held"], cold["releasedBy"],
            cold["accountingCaughtUp"]) == (False, True, None, False)
    assert cold["residual"] is None and cold["lastPass"] is None
    rows = perf.render_write_io_rows(payload, None)
    assert rows[0] == "Disk writes  no samples yet (needs 5 minutes)"


def test_a_frozen_dashboard_reports_no_rate_however_often_it_is_refreshed():
    """#938. Under `--no-sync`, refreshes by hand still publish, so the row
    moved on from "no samples yet" to a rate, and could WARN, although this
    mode takes no regular samples."""
    import _cctally_dashboard_perf as perf

    scenario()                      # 60 publications, five sampled minutes
    assert wio.write_io_payload()["bytesPerMinute"] is not None
    wio.set_sync_disabled(True)
    payload = wio.write_io_payload()
    assert payload["status"] == "ok"
    assert (payload["bytesPerMinute"], payload["meanBytesPerTick"],
            payload["tickCount"]) == (None, None, None)
    assert (payload["budget"]["verdict"], payload["budget"]["reasons"]) == (
        "insufficient", ["sync_disabled"])
    rows = perf.render_write_io_rows(payload, None)
    assert rows[:2] == [
        "Disk writes  not measured in --no-sync mode",
        "Per publication  not measured in --no-sync mode"]
    wio.set_sync_disabled(False)
    assert wio.write_io_payload()["bytesPerMinute"] is not None


def test_the_report_rows_use_the_approved_wording():
    import _cctally_dashboard_perf as perf

    scenario()
    rows = perf.render_write_io_rows(
        wio.write_io_payload(),
        {"process_write_bytes": int(0.9 * MiB), "write_status": "ok"})
    assert rows == [
        "Disk writes (process)  5.9 MiB/min over 5m 00s",
        "Per publication  0.5 MiB (mean, 60 publications)",
        "Newest tick  0.9 MiB",
        "Write budget  ok (limits 16 MiB/min, 8 MiB per publication)",
    ]


def test_an_unavailable_counter_and_a_short_window_say_so():
    import _cctally_dashboard_perf as perf

    wio.reset_for_tests(counter=wio.ProcessWriteCounter(platform="win32"))
    rows = perf.render_write_io_rows(wio.write_io_payload(), None)
    assert rows[0] == "Disk writes  unavailable (unsupported platform)"
    assert rows[2] == "Newest tick  no samples yet"
    _install_short = wio.ProcessWriteCounter(platform="darwin",
                                             darwin_reader=lambda _p: 4096)
    wio.reset_for_tests(counter=_install_short)
    wio.note_publication(cold=False)
    rows = perf.render_write_io_rows(wio.write_io_payload(), None)
    assert rows[0] == "Disk writes  no samples yet (needs 5 minutes)"
    assert rows[1] == "Per publication  no samples yet (needs 10 publications)"


@pytest.mark.parametrize("verdict, reason, row", [
    ("insufficient", "warming_up",
     "Disk writes  no samples yet (needs 5 minutes)"),
    ("insufficient", "insufficient_samples",
     "Disk writes  not enough samples in the last 5 minutes"),
    ("insufficient", "insufficient_coverage",
     "Disk writes  the last 5 minutes were not fully sampled"),
    ("insufficient", "invalid_samples",
     "Disk writes  a counter reading in the last 5 minutes failed"),
    ("unavailable", "counter_reset",
     "Disk writes  the write counter went backwards; measuring again"),
    ("insufficient", "sync_disabled",
     "Disk writes  not measured in --no-sync mode"),
])
def test_a_window_without_a_rate_names_its_reason(verdict, reason, row):
    """PR-8: only a warming dashboard reads "no samples yet"."""
    import _cctally_dashboard_perf as perf

    write_io = {"status": "ok", "reason": None, "bytesPerMinute": None,
                "meanBytesPerTick": None, "tickCount": 0,
                "budget": {"verdict": verdict, "reasons": [reason],
                           "bytesPerMinuteLimit": 16 * 1024 * 1024,
                           "meanBytesPerTickLimit": 8 * 1024 * 1024}}
    assert perf.render_write_io_rows(write_io, None)[0] == row


def test_an_older_dashboard_without_write_io_renders_no_rows():
    import _cctally_dashboard_perf as perf

    assert perf.render_write_io_rows(None) == []
    report = perf.render_dashboard_perf({"tick": {}, "tracing": {}})
    assert "Disk writes" not in report


def test_dashboard_perf_json_passes_write_io_through_under_schema_one(
        monkeypatch, capsys):
    from conftest import load_script

    ns = load_script()
    perf = ns["_cctally_dashboard_perf"]
    scenario()
    payload = {"tick": {"records": []}, "writeIo": wio.write_io_payload()}
    monkeypatch.setattr(perf, "_request", lambda *a, **k: payload)
    args = argparse.Namespace(host="127.0.0.1", port=8789, token=None,
                              trace=None, json=True)
    assert perf.cmd_dashboard_perf(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert list(out)[0] == "schemaVersion" and out["schemaVersion"] == 1
    assert json.dumps(out["diagnostic"]["writeIo"], indent=2,
                      sort_keys=True) + "\n" == GOLDEN.read_text(encoding="utf-8")


def test_the_human_report_carries_the_rows():
    import _cctally_dashboard_perf as perf

    scenario()
    report = perf.render_dashboard_perf({
        "tick": {"records": [{"process_write_bytes": MiB,
                              "write_status": "ok"}]},
        "tracing": {}, "writeIo": wio.write_io_payload()})
    assert "Disk writes (process)  5.9 MiB/min over 5m 00s" in report
    assert "Newest tick  1 MiB" in report
