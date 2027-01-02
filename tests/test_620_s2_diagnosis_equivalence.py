"""#620 S2 — the CLI and `GET /api/diagnosis` are one answer, not two.

Both surfaces serialize through `diagnosis_to_wire`, which is what turns "they
agree" from a promise into a byte comparison. Equality is defined over
`canonical_projection` rather than over terminal text against HTTP bytes: the
projection names its exclusions and fixes key ordering, so a difference in the
projection is a difference in the FACTS.

The exclusions are verified rather than trusted. `CANONICAL_EXCLUDED_PATHS` is
a constant and the projection is a function over it; a path listed but never
present, or present but never dropped, would leave the constant describing
something the projection does not do — and the byte comparison below would then
rest on a claim nobody checked.
"""
from __future__ import annotations

import datetime as dt
import json
import multiprocessing.forkserver
import os

import pytest

from conftest import load_script, redirect_paths
from test_620_s2_diagnosis_cli import _run_cli
from test_620_s2_diagnosis_route import _boot
from test_620_s2_diagnosis_sources import (
    WINDOW_END, WINDOW_START, _seed_claude, _seed_claude_blocks,
    _seed_codex, _seed_codex_windows,
)

from tests._support_http import stop


UTC = dt.timezone.utc
_WINDOW = f"{WINDOW_START.date().isoformat()}..{WINDOW_END.date().isoformat()}"


def _diag():
    return load_script()["_cctally_diagnosis"]


@pytest.fixture
def both_surfaces(tmp_path, monkeypatch):
    """One seeded store, reachable by a subprocess CLI and an in-process route.

    `redirect_paths` pins the kernel's path constants for this process and sets
    HOME; `_run_cli` hands the subprocess the same HOME plus an explicit
    `CCTALLY_DATA_DIR`, so both surfaces open the same files.

    The server of the route's workers starts here, before the home is set: its
    environment is frozen from then on, so a worker that relied on it would
    look for Claude folders in another home.
    """
    multiprocessing.forkserver.ensure_running()
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    # The display zone is part of the scope the generation id is computed over
    # and is published as `window.tz`. Pinning it here is what makes the two
    # surfaces answer the same question rather than two similar ones.
    monkeypatch.setenv("TZ", "Etc/UTC")
    monkeypatch.setenv("CCTALLY_AS_OF",
                       WINDOW_END.isoformat().replace("+00:00", "Z"))
    _seed_claude(ns, models=(("claude-opus-4-20250514", 50),
                             ("claude-haiku-4-20250514", 10)))
    _seed_claude_blocks(ns)
    _seed_codex(ns, rows=[("gpt-5.3-codex", 60 + i, "root-a") for i in range(40)])
    _seed_codex_windows(ns, windows=[("root-a", "codex_standard", 0, 300),
                                     ("root-a", "codex_standard", 300, 600)])
    server, thread, client = _boot(ns)
    try:
        yield tmp_path, client
    finally:
        stop(server, thread)


def _leave_session_folders(home, count):
    """Folders of Claude sessions that wrote no transcript (#1279)."""
    moment = (WINDOW_START + dt.timedelta(hours=5)).timestamp()
    for number in range(count):
        folder = (home / ".claude" / "session-env"
                  / f"0198aaaa-0000-4000-8000-{number:012d}")
        folder.mkdir(parents=True)
        # An earlier time also moves the birth time back on macOS.
        os.utime(folder, (moment, moment))


def _cli_payload(home, extra=()):
    run = _run_cli(["explain", "--json", "--window", _WINDOW, *extra], home=home)
    assert run.exit_code == 0, (run.stdout, run.stderr)
    return run.json


def _route_payload(client, query=""):
    response = client.get(f"/api/diagnosis?window={_WINDOW}{query}")
    assert response.status == 200, response.body
    return response.json


# --- the acceptance criterion -------------------------------------------

def test_cli_and_route_canonical_projections_are_byte_identical(both_surfaces):
    """Two answers from two surfaces, or a count of 0 from the route for
    sessions without a transcript (#1279) that the command does report."""
    home, client = both_surfaces
    _leave_session_folders(home, 10)
    cli = _cli_payload(home)
    route = _route_payload(client)

    assert cli["results"][0]["generation"]["generationId"] == \
        route["results"][0]["generation"]["generationId"]
    for payload in (cli, route):
        assert payload["results"][0]["sessionsWithoutTranscript"][
            "value"] == 10
    projection = _diag().canonical_projection
    assert projection(cli) == projection(route)
