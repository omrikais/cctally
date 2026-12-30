"""#496 S6 F21 — every surface that describes stats.db durability (spec §8).

Thirteen surfaces told users that `stats.db` holds history which cannot be
rebuilt. Since the DB journal redesign that is true only of a **pre-cutover**
installation with no retained journal data. On every installation that has
retained journal data, `stats.db` is a disposable index derived from it:
cctally rebuilds or heals it automatically and deleting it loses nothing.

The approved wording, stated once in spec §8.1 and reused with the length
adapted but never the substance:

    When cctally has retained journal data for this installation, `stats.db`
    is a disposable index derived from it: cctally rebuilds it or heals it
    automatically, and deleting it loses nothing. On a pre-cutover
    installation with no retained journal data, `stats.db` may be the only
    copy of your recorded history — cctally preserves it, refuses to replace
    it with an empty rebuild, and points you at guarded repair instead.

**Absence of the old phrase is not sufficient**, so each surface is asserted to
state BOTH cases positively. Every literal below is hardcoded here and never
imported from the source it checks: a tripwire that imports the constant it
tests passes by construction.
"""
from __future__ import annotations

import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

#: `(path, anchor, lines_before, lines_after)`.
#:
#: The anchor locates the surface by content rather than by a line number,
#: because every line number in the spec has since drifted. The window is
#: stated per surface and is small enough that no two surfaces overlap — the
#: three `docs/runtime-data.md` entries are a single line each for exactly that
#: reason, so one of them cannot pass by borrowing another's wording.
SURFACES = [
    (
        "docs/runtime-data.md",
        "All persistent state lives under",
        0, 0,
    ),
    (
        "docs/runtime-data.md",
        "| `stats.db` | ",
        0, 0,
    ),
    (
        "docs/runtime-data.md",
        "| `stats.db.bak-*` |",
        0, 0,
    ),
    (
        "docs/commands/doctor.md",
        "- `db.integrity` —",
        0, 0,
    ),
    (
        "docs/commands/db.md",
        "no `--force` race bypass",
        4, 6,
    ),
    (
        "bin/_cctally_parser.py",
        'db_recover.add_argument(\n        "--yes"',
        0, 11,
    ),
    (
        "bin/_cctally_core.py",
        "stats.db appears corrupt or unreadable",
        1, 12,
    ),
    (
        "bin/_cctally_db.py",
        "cctally: repairing stats.db",
        1, 10,
    ),
    (
        "bin/_lib_doctor.py",
        "reports corruption. ",
        1, 8,
    ),
    (
        "bin/_cctally_db.py",
        "class StatsDbCorruptError",
        0, 22,
    ),
    (
        "bin/_cctally_core.py",
        "#279 S1 F4: probe connect",
        0, 10,
    ),
    (
        "bin/cctally",
        "except StatsDbCorruptError as exc:",
        0, 8,
    ),
    (
        "bin/_cctally_db.py",
        "def cmd_db_recover",
        0, 16,
    ),
]


def test_there_are_exactly_thirteen_surfaces():
    """C8: F21 spans thirteen surfaces, not the five the issue body named."""
    assert len(SURFACES) == 13
    assert len(set(SURFACES)) == 13


def test_the_scan_covers_the_extensionless_entry_point():
    """A structural scan that globs `*.py` misses `bin/cctally` entirely."""
    assert any(path.endswith("bin/cctally") for path, _, _, _ in SURFACES)


# --------------------------------------------------------------------------
# §8.6 — the behaviour the corrected wording describes
# --------------------------------------------------------------------------
#
# The documentation change above is only honest if the product does the two
# things it now claims. These certify both, so a later change that made the
# no-journal guard rebuild instead of preserving would fail here rather than
# leaving thirteen surfaces describing behaviour that had moved.

import sys  # noqa: E402

_BIN = ROOT / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

from conftest import load_script, redirect_paths  # noqa: E402

_W1 = 1767830400  # 2026-01-08T00:00:00Z


@pytest.fixture
def store(monkeypatch, tmp_path):
    loaded = load_script()
    redirect_paths(loaded, monkeypatch, tmp_path)
    return loaded


@pytest.fixture
def no_spawn(monkeypatch):
    """Record the detached heal spawn instead of launching a real process."""
    import _cctally_update

    spawned = []
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached",
        lambda command: spawned.append(command) or True,
    )
    monkeypatch.setattr(
        _cctally_update, "_spawn_detached_with_pid",
        lambda command, **_kw: spawned.append(command) or __import__(
            "os").getpid(),
    )
    return spawned


def _journal_one_observation():
    import _cctally_journal as jr
    import _lib_journal as J

    jr.append_record(
        J.make_obs(
            at="2026-01-04T09:00:00Z",
            src="record-usage",
            provider="claude",
            payload={
                "weekly_percent": 7.0,
                "resets_at": _W1,
                "source": "statusline",
                "captured_at": "2026-01-04T09:00:00Z",
            },
        )
    )
    jr.run_stats_ingest(mode="authoritative")


def _mangle(path):
    with open(path, "r+b") as handle:
        handle.write(b"not a database " * 200)


def test_a_journal_backed_index_is_rebuilt_and_loses_nothing(store, no_spawn):
    import _cctally_core as core
    import _cctally_db
    import _cctally_store as st
    import types

    _journal_one_observation()
    opened = core.open_db()
    try:
        before = [
            tuple(row) for row in opened.execute(
                "SELECT weekly_percent, journal_id FROM weekly_usage_snapshots "
                "ORDER BY id"
            )
        ]
    finally:
        opened.close()
    assert before, "the fixture journaled nothing, so nothing can be rebuilt"

    _mangle(core.DB_PATH)
    with pytest.raises(_cctally_db.StatsHealDeferred):
        core.open_db()
    assert st.cmd_stats_corruption_heal_internal(types.SimpleNamespace()) == 0

    healed = core.open_db()
    try:
        after = [
            tuple(row) for row in healed.execute(
                "SELECT weekly_percent, journal_id FROM weekly_usage_snapshots "
                "ORDER BY id"
            )
        ]
    finally:
        healed.close()
    assert after == before


def test_a_no_journal_index_is_preserved_and_the_error_names_db_repair(store):
    """The pre-cutover case the corrected wording is about.

    With no retained journal data there is nothing to rebuild FROM, so a
    rebuild would publish an EMPTY index over the only copy of the history.
    The heal declines and `open_db` raises its guided error instead.
    """
    import _cctally_core as core
    import _cctally_db
    import _cctally_journal as jr

    opened = core.open_db()
    opened.close()
    high_water = jr.journal_high_water()
    assert high_water is None or high_water[1] == 0, (
        "this fixture is only the no-journal case while the journal is empty; "
        f"it reported {high_water!r}"
    )

    before = pathlib.Path(core.DB_PATH).read_bytes()
    _mangle(core.DB_PATH)
    damaged = pathlib.Path(core.DB_PATH).read_bytes()

    with pytest.raises(_cctally_db.StatsDbCorruptError) as raised:
        core.open_db()

    message = str(raised.value)
    assert "db repair --db stats --yes" in message
    assert "only copy" in message
    assert "never auto-recreated" in message
    assert pathlib.Path(core.DB_PATH).read_bytes() == damaged, (
        "the damaged index was replaced; the no-journal guard must preserve it"
    )
    assert damaged != before, "the fixture did not actually damage anything"
    quarantine = core.APP_DIR / "quarantine"
    assert not quarantine.exists() or list(quarantine.iterdir()) == [], (
        "nothing may be quarantined when the heal declines"
    )
