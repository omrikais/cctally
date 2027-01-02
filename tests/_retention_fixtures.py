"""#965: test environments default conversation retention off.

A healthy isolated store with expired Claude and Codex transcripts, the copied
install layouts and the hang bounds that the tests of that default share.

EXPIRED timestamps are older than 90 days for any wall clock after 2026-04-10,
so they stay expired; the RECENT session is dated at call time. Layout copies
are physical copies of bin/, never symlinks into the checkout and never hard
links (a later recursive chmod of pytest scratch would follow a hard link into
the repository).

Non-vacuity: no keep or prune observation is made on a store that has not
first been shown to hold expired Claude AND Codex transcripts (``seed`` or
``fork`` followed by ``assert_holds_expired``), so a launch that reads no
Codex root cannot pass a prune control by observing nothing.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import os
import pathlib
import shutil
import sqlite3

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN = REPO_ROOT / "bin"
SWITCH = "CCTALLY_TEST_CONVERSATION_RETENTION_DEFAULT_OFF"
EXPIRED_TS = "2026-01-10T12:00:00.000Z"
EXPIRED_SESSION = "965-expired-claude"
RECENT_SESSION = "965-recent-claude"
CODEX_CORPUS = (REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1"
                / "rollouts" / "modern-full.jsonl")
#: Hang bounds, all under pytest's 120 s per-test timeout (bin/cctally-test-all,
#: CCTALLY_PYTEST_TIMEOUT) with margin, module-fixture setup included: no node
#: makes more than two sequential cache-sync launches.
LAUNCH_TIMEOUT_S = 45
QUICK_TIMEOUT_S = 30
BUILDER_TIMEOUT_S = 100


def _user_line(session_id: str, uuid: str, ts: str) -> str:
    return json.dumps({
        "type": "user", "uuid": uuid, "sessionId": session_id, "timestamp": ts,
        "message": {"role": "user", "content": f"hello {uuid}"},
    }) + "\n"


@dataclasses.dataclass(frozen=True)
class Staged:
    env: dict
    data: pathlib.Path


def stage(root: pathlib.Path) -> Staged:
    """An isolated HOME, Claude config, Codex home and data dir under ``root``.

    The returned environment is a COPY of this process's environment, so it
    carries whatever the switch is here (conftest assigns "1").

    The Codex tree lives at ``home/.codex``, the location cctally resolves when
    ``CODEX_HOME`` is unset (``_codex_home_roots``: ``Path.home() / ".codex"``),
    and ``CODEX_HOME`` names that same directory. bin/_lib-harness-env.sh runs
    ``unset CODEX_HOME`` and the preamble-sourcing Codex harnesses populate
    ``$HOME/.codex`` under their fake HOME (bin/cctally-explain-test), so a
    preamble launch (T5) and an explicit-CODEX_HOME launch (T2, T4, T6) read
    one tree.
    """
    home = root / "home"
    claude = home / ".claude"
    project = claude / "projects" / "-retention-965"
    project.mkdir(parents=True)
    recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")
    (project / f"{EXPIRED_SESSION}.jsonl").write_text(
        _user_line(EXPIRED_SESSION, "e-1", EXPIRED_TS)
        + _user_line(EXPIRED_SESSION, "e-2", EXPIRED_TS), encoding="utf-8")
    (project / f"{RECENT_SESSION}.jsonl").write_text(
        _user_line(RECENT_SESSION, "r-1", recent), encoding="utf-8")
    codex = home / ".codex"
    rollout = codex / "sessions" / "2024" / "01" / "10" / "rollout-965-expired.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        CODEX_CORPUS.read_text(encoding="utf-8").replace("2026-07-14", "2024-01-10"),
        encoding="utf-8")
    data = root / "data"
    env = os.environ.copy()
    env.update({
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(claude),
        "CODEX_HOME": str(codex),
        "CCTALLY_DATA_DIR": str(data),
        "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
        "CCTALLY_DISABLE_TELEMETRY": "1",
        "TZ": "Etc/UTC",
    })
    return Staged(env=env, data=data)


def write_retention(data: pathlib.Path, days) -> None:
    """Persist an explicit ``conversation.retention_days``; ``None`` removes the
    config file, so the next cctally run recreates it with no retention key."""
    data.mkdir(parents=True, exist_ok=True)
    path = data / "config.json"
    if days is None:
        path.unlink(missing_ok=True)
        return
    path.write_text(json.dumps({"conversation": {"retention_days": days}}) + "\n",
                    encoding="utf-8")


def counts(data: pathlib.Path) -> dict:
    """The records that the published transcript indexes show."""
    active = json.loads(
        (data / "transcripts-active.json").read_text())["active"]
    shown = {}
    for provider in ("claude", "codex"):
        path = data / f"transcripts-{provider}-{active[provider]}.db"
        with contextlib.closing(sqlite3.connect(path)) as conn:
            shown[provider] = dict(conn.execute(
                "SELECT c.key, COUNT(*) FROM record AS r JOIN conversation AS c "
                "ON c.id = r.conversation_id WHERE NOT c.hidden GROUP BY 1"))
    return {
        "expired_claude": shown["claude"].get(EXPIRED_SESSION, 0),
        "recent_claude": shown["claude"].get(RECENT_SESSION, 0),
        "expired_codex": sum(shown["codex"].values()),
    }


def assert_holds_expired(data: pathlib.Path, *, when: str) -> dict:
    """Non-vacuity: the store holds expired Claude AND Codex transcripts (and
    the recent Claude survivor) before a keep or prune observation is made."""
    got = counts(data)
    assert (got["expired_claude"] > 0 and got["expired_codex"] > 0
            and got["recent_claude"] > 0), (
        f"non-vacuity ({when}): the store must hold expired Claude and Codex "
        f"transcripts before any keep or prune observation: {got}")
    return got


def seed(data: pathlib.Path, launch) -> dict:
    """Ingest through ``launch`` with retention explicitly off, then prove the
    store holds expired transcripts. ``launch(*args)`` must run ``cctally
    cache-sync <args>`` through the observation's OWN launch path, so a path
    that reads no Codex root fails here instead of passing a prune control.
    An explicit 0 disables retention on every code version under every switch
    value, so the seed behaves the same on the baseline and the candidate."""
    write_retention(data, 0)
    launch("--source", "all")
    return assert_holds_expired(data, when="after seeding")


def fork(template: Staged, root: pathlib.Path) -> Staged:
    """A private copy of a seeded template's data directory under ``root``.

    The copy shares the template's read-only source tree (HOME, Claude config,
    Codex home), so its stored source paths stay valid; only
    ``CCTALLY_DATA_DIR`` moves. Copy only while no process holds the template
    (its seeding launch has exited), the established pattern of
    tests/_shared_corpus.py."""
    data = root / "data"
    shutil.copytree(template.data, data)
    env = dict(template.env)
    env["CCTALLY_DATA_DIR"] = str(data)
    return Staged(env=env, data=data)

