"""stats.db writer-storm durability regressions for issue #386.

Real ``subprocess`` children running the actual CLI, real ``signal.SIGKILL``,
real ``fcntl`` — mirroring ``tests/test_cache_writer_storm_344.py``, which is
the cache.db half of the same problem (#343/#344).

**Isolation is the precondition for everything else here.** A suite whose
purpose is to try to corrupt a ``stats.db`` must be structurally incapable of
reaching ``~/.local/share/cctally``. ``test_storm_suite_cannot_reach_prod``
runs first and asserts the resolved ``APP_DIR`` before any other test spawns a
writer.
"""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import types

import pytest

from conftest import load_script

ROOT = pathlib.Path(__file__).resolve().parents[1]
CCTALLY = ROOT / "bin" / "cctally"


def _storm_env(data_dir: pathlib.Path) -> dict:
    """Environment for a storm child: pinned data dir, dev-autodetect off.

    Five pins, not two. ``CCTALLY_DATA_DIR`` alone moves ``APP_DIR`` but leaves
    the child reading the *host's* real ``~/.claude/projects`` corpus and
    ``$CODEX_HOME`` — which makes ``sync-week`` walk gigabytes of the
    maintainer's transcripts and makes every result non-deterministic. ``HOME``
    is pinned too so the guard's claim ("cannot reach the prod data dir") holds
    even if ``CCTALLY_DATA_DIR`` were ever dropped: with a fake ``HOME`` the
    fallback ``~/.local/share/cctally`` is itself inside ``tmp_path``.
    """
    home = data_dir.parent / "home"
    claude = data_dir.parent / "claude"
    codex = data_dir.parent / "codex-home"
    for path in (data_dir, home, codex, claude / "projects"):
        path.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "CCTALLY_DATA_DIR": str(data_dir),
            "CCTALLY_DISABLE_DEV_AUTODETECT": "1",
            "CCTALLY_DISABLE_TELEMETRY": "1",
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(claude),
            "CODEX_HOME": str(codex),
            "TZ": "Etc/UTC",
        }
    )
    return env


def _resolved_app_dir(env: dict) -> pathlib.Path:
    """Ask the real binary where it resolved ``APP_DIR`` to."""
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, %r); import _cctally_core as c; "
            "print(c.APP_DIR)" % str(ROOT / "bin"),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return pathlib.Path(out.stdout.strip())


def _integrity_ok(db_path: pathlib.Path) -> "tuple[bool, str]":
    """Open READ-WRITE and run ``integrity_check``.

    NEVER probe with ``mode=ro``: a WAL-mode DB whose ``-shm`` is absent fails
    ``SQLITE_CANTOPEN`` on a read-only open, which is not corruption and has
    twice been misread as such on this project.
    """
    if not db_path.exists():
        return False, f"missing: {db_path}"
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    text = "; ".join(str(r[0]) for r in rows)
    return text == "ok", text


def _cctally(env: dict, *args: str, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("timeout", 120)
    return subprocess.run([sys.executable, str(CCTALLY), *args], env=env, **kw)


_UNSANCTIONED_GUARDED_WRITE_CHILD = """
import os
import pathlib
import sys

sys.path.insert(0, sys.argv[1])
import _cctally_core as core
import _cctally_store as store
# #787 / #861 spec 5.1: this child is a process owner, like a CLI command.
core.establish_script_owner()

print(
    "dev_autodetect_suppressed="
    + str(
        os.environ.get("CCTALLY_DISABLE_DEV_AUTODETECT") == "1"
        and not core._is_dev_checkout()
    ),
    flush=True,
)
print(
    "pytest_marker_present="
    + str(bool(os.environ.get("PYTEST_CURRENT_TEST"))),
    flush=True,
)
conn = store.stats_open_guarded(pathlib.Path(sys.argv[2]))
print("guarded_opener_reached=True", flush=True)
print("mutation_attempted=True", flush=True)
conn.execute("CREATE TABLE subprocess_guard_probe (value INTEGER)")
conn.commit()
print("mutation_persisted=True", flush=True)
conn.close()
"""


# ---------------------------------------------------------------------------
# Isolation guard — must pass before anything else spawns a process
# ---------------------------------------------------------------------------


def test_storm_suite_cannot_reach_prod(tmp_path):
    """The suite must be structurally incapable of touching the prod data dir."""
    data_dir = tmp_path / "data"
    env = _storm_env(data_dir)
    resolved = _resolved_app_dir(env)
    assert resolved == data_dir
    assert str(resolved).startswith(str(tmp_path))

    # The stronger claim: even WITHOUT the explicit override, the pinned HOME
    # keeps the fallback inside tmp_path. This is what makes the guard a real
    # structural property rather than a single-variable assertion.
    fallback_env = dict(env)
    fallback_env.pop("CCTALLY_DATA_DIR")
    fallback = _resolved_app_dir(fallback_env)
    assert str(fallback).startswith(str(tmp_path)), fallback
    assert fallback == pathlib.Path(env["HOME"]) / ".local" / "share" / "cctally"


def test_pytest_spawned_storm_child_keeps_stats_guard_fail_loud(tmp_path):
    """The pytest marker inherited through `_storm_env` must keep children strict.

    Dev autodetection is deliberately disabled in storm children, so
    ``PYTEST_CURRENT_TEST`` is the only fail-loud trigger. Exercise the real
    guarded opener and an actual main-schema mutation; a child import/setup
    failure cannot satisfy the precise denial or persistence postcondition.
    """
    data_dir = tmp_path / "data"
    env = _storm_env(data_dir)
    db = data_dir / "stats.db"
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            _UNSANCTIONED_GUARDED_WRITE_CHILD,
            str(ROOT / "bin"),
            str(db),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    conn = sqlite3.connect(str(db))
    try:
        persisted = conn.execute(
            "SELECT count(*) FROM sqlite_master "
            "WHERE type = 'table' AND name = 'subprocess_guard_probe'"
        ).fetchone()[0]
    finally:
        conn.close()

    trace = "; ".join(child.stdout.splitlines())
    print(
        "subprocess_guard_acceptance: "
        f"{trace}; returncode={child.returncode}; "
        f"denied={'not authorized' in child.stderr.lower()}; persisted={persisted}"
    )
    assert child.returncode != 0, (
        "the unsanctioned subprocess write was not denied; "
        f"persisted={persisted}\nstdout:\n{child.stdout}\nstderr:\n{child.stderr}"
    )
    assert "not authorized" in child.stderr.lower(), child.stderr
    assert "dev_autodetect_suppressed=True" in child.stdout, child.stdout
    assert "pytest_marker_present=True" in child.stdout, child.stdout
    assert "guarded_opener_reached=True" in child.stdout, child.stdout
    assert "mutation_attempted=True" in child.stdout, child.stdout
    assert persisted == 0, (
        "the denied subprocess schema mutation persisted despite the guard"
    )


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------
#
# `record-usage` has NO `--stdin-json` flag. The real surface is
# `--percent/--resets-at/--five-hour-percent/--five-hour-resets-at`, and BOTH
# epochs are plausibility-banded (`bin/_cctally_record.py:4079`, `:4112`):
# 7d in [now-30d, now+8d], 5h in [now-10m, now+6h]. A fixed historical epoch is
# accepted for 7d but SILENTLY DROPS the 5h fields, leaving
# `five_hour_window_key` NULL — which seeds ZERO `five_hour_blocks` and
# therefore never exercises the very table family the 2026-07-26T07:06:59Z
# field incident damaged. Timestamps here are runtime-relative for that reason.

_FIVE_HOUR_SLOTS = 11          # distinct 5h windows inside the +6h band


def _tick_args(i: int) -> list:
    """One monotonically-advancing tick. Monotonic 7d percent never trips
    reset/credit detection; each integer crossing writes a percent_milestone.

    ``now`` is read HERE, per call — not at module import (Stage 1 review F6).
    The 5h band is only ``[now-10m, now+6h]``: a module-level ``_NOW`` gives the
    whole session a single ~40-minute grace window, so a slow pytest phase (or a
    soak run) silently drops every 5h field, seeds zero ``five_hour_blocks`` and
    fails H1's non-vacuity gate for a reason that has nothing to do with storms.
    """
    now = int(time.time())
    return [
        "record-usage",
        "--percent", str(round(min(99.6, 0.4 * (i + 1)), 4)),
        "--resets-at", str(now + 3 * 86400),
        "--five-hour-percent", str(round((i * 7.3) % 99.0 + 0.1, 4)),
        "--five-hour-resets-at", str(now + 1800 + (i % _FIVE_HOUR_SLOTS) * 1800),
    ]


def _seed_journal(env: dict, ticks: int) -> None:
    """Drive real record-usage ticks so the journal and stats index have content."""
    for i in range(ticks):
        res = _cctally(env, *_tick_args(i))
        assert res.returncode == 0, f"seed tick {i} failed: {res.stderr}"


def _wal_path(db: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(str(db) + "-wal")


def _drain_wal(db: pathlib.Path) -> int:
    """Checkpoint ``stats.db`` and return the resulting ``-wal`` size (0 when the
    sidecar is drained or gone).

    Test scaffolding, deliberately not a production path. A SIGKILLed writer
    STRANDS its WAL on disk — measured: the WAL is not drained when its owner
    dies — so without this the next round starts against a corpse's sidecar and
    a "is the WAL live?" poll answers yes before the new child has even imported
    ``sqlite3``. See ``_kill_when_wal_active``.
    """
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    wal = _wal_path(db)
    try:
        return wal.stat().st_size
    except OSError:
        return 0


# ---------------------------------------------------------------------------
# The opener half of the physical-replacement protocol (Task 8, spec 3.1/5.1)
# ---------------------------------------------------------------------------
#
# The pending record's whole claim is "no opener escapes into the live family
# while a replacement is in flight". Adding `strict=True` and an lsof preflight
# to the WRITER without this leaves a TOCTOU window: a new opener can arrive
# after the PID scan returns and before the first rename lands.


def _quarantine_pending_path(db: pathlib.Path) -> pathlib.Path:
    """Resolve the real pending-record path from production, never a literal.

    It is ``stats.db.quarantine-pending.json`` — the plan sketched it without
    the extension — and its CONTENT is schema-validated by
    ``_load_pending_quarantine``, so a hand-written stub is rejected as invalid
    rather than honoured.
    """
    sys.path.insert(0, str(ROOT / "bin"))
    import _cctally_db

    return _cctally_db._quarantine_pending_path(db)


def _publish_pending_quarantine(app: pathlib.Path, db: pathlib.Path) -> pathlib.Path:
    """Publish a VALID pending record naming an incident whose members have not
    moved yet — the exact state a strict quarantine is in between publishing its
    durable record and its first rename."""
    incident = app / "quarantine" / f"{db.name}-386-opener-test"
    incident.mkdir(parents=True, exist_ok=True)
    members = [
        p.name
        for p in (pathlib.Path(f"{db}-wal"), pathlib.Path(f"{db}-shm"), db)
        if p.exists()
    ]
    assert db.name in members, "setup failed: no live main file to quarantine"
    pending = _quarantine_pending_path(db)
    pending.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "originalPath": str(db),
                "incidentPath": str(incident),
                "members": members,
                "createdAtUtc": "2026-07-26T00:00:00Z",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return pending


def _hold_open_handle(db: pathlib.Path) -> subprocess.Popen:
    """A second process holding a real read transaction on the family."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "c = sqlite3.connect(sys.argv[1])\n"
            "c.execute('BEGIN')\n"
            "c.execute('SELECT count(*) FROM weekly_usage_snapshots').fetchone()\n"
            "print('held', flush=True)\n"
            "time.sleep(120)\n",
            str(db),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout.readline().strip() == "held"
    return holder


def _hold_raw_open_handle(db: pathlib.Path) -> subprocess.Popen:
    """A second process holding a plain file handle on the main file.

    Deliberately NOT a SQLite connection: the drain gate is a whole-system
    handle scan, and after #496 S3 the destinations that still reach physical
    replacement are exactly the ones SQLite refuses to open. A holder that
    could only hold a readable database could no longer exercise that gate.
    """
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time\n"
            "fh = open(sys.argv[1], 'rb')\n"
            "print('held', flush=True)\n"
            "time.sleep(120)\n",
            str(db),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout.readline().strip() == "held"
    return holder


def _doctor_stats_file_refused(res: subprocess.CompletedProcess) -> bool:
    """`doctor --json` reports the stats.db file check as declined by the
    pending quarantine record.

    Keyed on the exact check (`db.stats.file`) rather than on a substring of the
    whole payload: a healthy doctor report already contains the word
    "maintenance" elsewhere, so a blanket text match is a false positive — which
    is how the first draft of this helper failed its own control run.

    #1053: a valid pending record is confirmed maintenance, so the check is a
    WARN naming the pending recovery and how to retry it, not a failed open
    (failure: Doctor tells the user to restore or purge a healthy store).
    """
    try:
        payload = json.loads(res.stdout)
    except (ValueError, TypeError):
        return False
    for category in payload.get("categories", []):
        for check in category.get("checks", []):
            if check.get("id") == "db.stats.file":
                return (
                    check.get("severity") == "warn"
                    and check.get("summary")
                    == "an interrupted stats.db recovery is pending"
                    and check.get("remediation")
                    == ("Start or restart `cctally dashboard` to retry it, "
                        "then re-run Doctor.")
                    and (check.get("details") or {}).get("maintenance_kind")
                    == "pending_quarantine"
                )
    return False


@pytest.mark.parametrize(
    "argv,refused",
    [(("doctor", "--json"), _doctor_stats_file_refused)],
    ids=["doctor"],
)
def test_raw_stats_openers_participate_in_the_protocol(tmp_path, argv, refused):
    """The three RAW stats openers must observe the pending record too.

    Routing only ``open_db`` is insufficient — spec 3.1's third clause says
    EVERY opener participates, and Stage 1's inventory found these bypassing it
    (`_cctally_doctor.py:507`/`:889`, `_cctally_db.py:7930`/`:6732`). A
    diagnostic that connects straight through defeats the guard.

    **The assertion is that each command visibly DECLINES**, not merely that it
    left the inode alone. A first draft asserted only "the live main file was
    not renamed away", which every one of these commands satisfies *by ignoring
    the record entirely* — it passed on the unfixed code and proved nothing. The
    inode check is retained as a second, weaker guard: no opener may resume a
    quarantine while a handle is live.
    """
    env = _storm_env(tmp_path / "data")
    _seed_journal(env, 3)
    app = _resolved_app_dir(env)
    db = app / "stats.db"
    before = db.stat().st_ino

    holder = _hold_open_handle(db)
    try:
        # Control: with no pending record the command must NOT be reporting a
        # refusal, so the positive assertion below cannot be satisfied by some
        # unrelated standing message. (`db backup` writes a real backup here;
        # that is fine, the destination is under tmp_path.)
        control = _cctally(env, *argv)
        assert not refused(control), (
            f"{argv} already reports the refusal with NO pending record; the "
            "assertion below would be vacuous: "
            + (control.stdout + control.stderr)[:400]
        )

        _publish_pending_quarantine(app, db)
        res = _cctally(env, *argv)
        assert refused(res), (
            f"{argv} opened the live stats family straight through a pending "
            "quarantine record: " + (res.stdout + res.stderr)[:600]
        )
        assert db.exists(), f"{argv} let the live main file be renamed away"
        assert db.stat().st_ino == before, (
            f"{argv} replaced the live stats.db inode while a handle was open"
        )
        assert "Traceback" not in res.stderr, res.stderr
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=30)
        if holder.stdout is not None:
            holder.stdout.close()

    ok, text = _integrity_ok(db)
    assert ok, text


# ---------------------------------------------------------------------------
# Strict quarantine + the handle-drain gate (Task 9, spec 5.1)
# ---------------------------------------------------------------------------


def test_quarantine_declines_when_family_has_live_handles(tmp_path):
    """Physical replacement must fail soft while a handle is open, not proceed.

    All three stats replacement paths (auto-heal, epoch resolver,
    ``db rebuild``) took the NON-strict ``quarantine_db_family`` default and no
    handle gate at all: three best-effort renames under a live mapping, which is
    exactly the point at which SQLite's crash guarantees stop applying
    (spec 1.2). ``db rebuild --db stats`` is the one of the three an operator can
    trigger deterministically, so it is the one under test.

    #496 S3 narrowed WHEN physical replacement runs, not what it must do when
    it does. A readable destination now publishes in place and correctly does
    NOT decline, so the destination is corrupted first to reach the fallback the drain gate still
    guards. Without that the property would silently stop being tested.
    """
    env = _storm_env(tmp_path / "data")
    _seed_journal(env, 3)
    app = _resolved_app_dir(env)
    db = app / "stats.db"
    _drain_wal(db)
    _corrupt_header(db)
    before_ino = db.stat().st_ino
    before_bytes = db.read_bytes()

    holder = _hold_raw_open_handle(db)
    try:
        res = _cctally(env, "db", "rebuild", "--db", "stats")
        assert res.returncode != 0, (
            "rebuild proceeded with a live handle open: " + res.stdout
        )
        assert "declined" in (res.stderr + res.stdout).lower(), res.stderr
        assert db.exists(), "rebuild renamed the live main file away anyway"
        assert db.stat().st_ino == before_ino, (
            "rebuild replaced the live stats.db inode under an open handle"
        )
        assert db.read_bytes() == before_bytes, (
            "a declined replacement still mutated the family"
        )
        assert _quarantine_incidents(app) == [], (
            "a declined replacement still preserved: "
            + str(_quarantine_incidents(app))
        )
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=30)
        if holder.stdout is not None:
            holder.stdout.close()

    # Control: with the handle gone the SAME command must succeed, so the
    # assertion above is about the live handle and not about `db rebuild` being
    # broken outright. It also proves the publisher's own descriptor is absent
    # from the drain scan, because the run would otherwise decline against
    # itself.
    res = _cctally(env, "db", "rebuild", "--db", "stats")
    assert res.returncode == 0, res.stderr
    ok, text = _integrity_ok(_resolved_app_dir(env) / "stats.db")
    assert ok, text


# ---------------------------------------------------------------------------
# H2 — SIGKILL mid-transaction (characterisation, not an expected RED)
# ---------------------------------------------------------------------------


def test_h2_sigkill_mid_transaction_recovers_clean(tmp_path):
    """SIGKILL with a hot rollback journal preserves the committed generation."""
    env = _storm_env(tmp_path / "data")
    _seed_journal(env, 4)
    db = _resolved_app_dir(env) / "stats.db"
    before = db.read_bytes()
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3, sys, time\n"
            "c=sqlite3.connect(sys.argv[1], timeout=15)\n"
            "assert c.execute('PRAGMA journal_mode').fetchone()[0]=='delete'\n"
            "c.execute('BEGIN IMMEDIATE')\n"
            "c.execute('UPDATE weekly_usage_snapshots SET weekly_percent=99')\n"
            "print('ROLLBACK-HOT', flush=True)\n"
            "time.sleep(300)\n",
            str(db),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ROLLBACK-HOT"
        journal = pathlib.Path(str(db) + "-journal")
        assert journal.exists() and journal.stat().st_size > 0
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
        if child.stdout is not None:
            child.stdout.close()

    probe = sqlite3.connect(str(db))
    try:
        assert probe.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert probe.execute(
            "SELECT MAX(weekly_percent) FROM weekly_usage_snapshots"
        ).fetchone()[0] != 99
    finally:
        probe.close()
    assert db.read_bytes() == before
    assert not pathlib.Path(str(db) + "-wal").exists()
    assert not pathlib.Path(str(db) + "-shm").exists()


# ---------------------------------------------------------------------------
# H4 — physical replacement racing live openers (spec 4.2, the PRIMARY hypothesis)
# ---------------------------------------------------------------------------
#
# H1-H3 are characterisation: SQLite's own crash guarantees hold, and there is
# no variant of them that SHOULD corrupt. H4 is the one that can, because it is
# the part cctally owns — renaming and swapping a live file family underneath
# processes that have it mapped. Once we do per-file surgery on a live family,
# SQLite's guarantees stop applying (spec 1.2).


def _no_orphan_sidecars(db: pathlib.Path) -> bool:
    """A surviving `-wal` must not predate the main file's CURRENT inode.

    The plan sketched this as ``wal.st_mtime >= db.st_mtime``, which is wrong and
    failed on its first real run: a perfectly healthy pinned WAL is older than a
    main file that ordinary reads have since touched, so the predicate reported
    an orphan where nothing had been replaced. What actually makes a sidecar an
    orphan is belonging to a PREVIOUS GENERATION of the main file — the
    cross-generation pairing spec 1.2 identifies — so the comparison is against
    the main inode's BIRTH time, not its mtime.

    Where the platform exposes no birth time the check degrades to "no claim"
    rather than to a guess; a test that silently swaps in a weaker predicate is
    worse than one that says it cannot tell.
    """
    wal = _wal_path(db)
    if not wal.exists():
        return True
    birth = getattr(db.stat(), "st_birthtime", None)
    if birth is None:
        return True
    return wal.stat().st_mtime >= birth


def _quarantine_incidents(app: pathlib.Path) -> list:
    root = app / "quarantine"
    if not root.exists():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def _corrupt_header(db: pathlib.Path) -> None:
    """Destroy the SQLite header magic in place.

    Deliberately NOT a truncate and NOT a delete: the classifier the auto-heal
    is gated on (`_is_sqlite_corruption_error`) must see a genuine
    corruption/NOTADB, never a missing file or a permission error.
    """
    with open(db, "r+b") as fh:
        fh.write(b"\x00" * 16)


def test_h4_resume_of_partial_quarantine(tmp_path):
    """A half-completed strict quarantine must be COMPLETED, never recreated.

    Constructed by hand rather than by killing a real one: the state under test
    is "pending record published, some members moved, owner gone", and building
    it directly makes the assertion about the RESUME rather than about winning a
    kill race.
    """
    env = _storm_env(tmp_path / "data")
    _seed_journal(env, 4)
    app = _resolved_app_dir(env)
    db = app / "stats.db"

    # Drain first so -wal/-shm are not part of the family snapshot; then publish
    # the record and move exactly ONE member (the -wal if present, else main).
    _drain_wal(db)
    incident = app / "quarantine" / f"{db.name}-386-partial"
    incident.mkdir(parents=True, exist_ok=True)
    members = [
        p.name
        for p in (pathlib.Path(f"{db}-wal"), pathlib.Path(f"{db}-shm"), db)
        if p.exists()
    ]
    pending = _quarantine_pending_path(db)
    pending.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "originalPath": str(db),
                "incidentPath": str(incident),
                "members": members,
                "createdAtUtc": "2026-07-26T00:00:00Z",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    if len(members) > 1:
        first = members[0]
        os.replace(str(app / first), str(incident / first))

    # A normal open must finish the SAME incident.
    res = _cctally(env, *_tick_args(900))
    assert res.returncode == 0, res.stderr

    assert not pending.exists(), "pending record survived the resume"
    incidents = _quarantine_incidents(app)
    assert incidents == [incident.name], (
        f"resume created a second incident instead of completing the first: "
        f"{incidents}"
    )
    assert (incident / db.name).exists(), "the main file never reached the incident"
    assert (incident / "manifest.json").exists()

    db = _resolved_app_dir(env) / "stats.db"
    ok, text = _integrity_ok(db)
    assert ok, text
    assert _no_orphan_sidecars(db)

    # Non-vacuity (Stage 2 review): a resume that quarantined the family and
    # then left an EMPTY index behind would satisfy every assertion above —
    # `integrity_check` is happy with an empty file. Pin that the post-resume
    # index actually carries the journal's rows.
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT count(*) FROM weekly_usage_snapshots").fetchone()[0]
    finally:
        conn.close()
    assert rows >= 4, f"the resume left an empty index: {rows} snapshots"


# ---------------------------------------------------------------------------
# Stage 2 review P1s (Task 12.5)
# ---------------------------------------------------------------------------


def test_stats_open_fails_fast_while_maintenance_is_held(tmp_path):
    """A long maintenance hold must not park every stats open forever (P1-1).

    ``stats_open_guarded`` sits on the path EVERY command takes — every
    ``statusline`` render, every detached ``hook-tick``. Stage 2 gave it an
    UNTIMED ``LOCK_SH``, and Stage 2 also made the exclusive holders long:
    ``db rebuild`` replays the whole journal, ``db vacuum`` rewrites the file,
    ``db rederive --yes`` runs a full scratch replay, ``db repair`` shells out to
    ``sqlite3 .recover``. During any of them every stats open blocked
    indefinitely — the #297-class stall spec section 5.2 ground 4 rejected the
    checkpoint policy over, reintroduced by the corruption fix itself.

    The wait is now bounded: on expiry the opener raises the ordinary
    "maintenance is in progress" error, which every caller already handles. That
    is strictly safe — the TOCTOU guarantee is "you cannot open WHILE exclusive
    is held", and failing after a timeout preserves it.
    """
    env = _storm_env(tmp_path / "data")
    _seed_journal(env, 3)
    app = _resolved_app_dir(env)
    lock = app / "stats.db.maintenance.lock"
    holder_code = (
        "import fcntl, sys, time; fh = open(sys.argv[1], 'a+'); "
        "fcntl.flock(fh, fcntl.LOCK_EX); print('held', flush=True); "
        "time.sleep(120)"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        res = _cctally(env, "report", timeout=60)
        elapsed = time.monotonic() - started
        assert elapsed < 30, (
            f"stats open parked {elapsed:.1f}s behind a maintenance hold"
        )
        assert res.returncode != 0, (
            "the opener escaped into the live family while maintenance was "
            "held exclusive"
        )
        assert "maintenance" in (res.stderr + res.stdout).lower(), (
            res.stderr + res.stdout
        )
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=30)
        if holder.stdout is not None:
            holder.stdout.close()

    # Control: with the hold gone the very same command succeeds, so the
    # failure above is attributable to the lock and not to a broken `report`.
    res = _cctally(env, "report")
    assert res.returncode == 0, res.stderr
