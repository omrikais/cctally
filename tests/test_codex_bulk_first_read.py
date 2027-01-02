"""#945 A3: the first read of a new or moved Codex home, in large batches.

Such a read has batches of its own, stores its quota readings with their
placement owed and places them together before the sync settles anything. What
a user must not notice is a difference to the ordinary walk: each case syncs
two stores over the same homes, one of them with the threshold out of reach.
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import pathlib
import shutil
import types

import pytest

from conftest import load_script
from test_901_sync_transactions import (  # noqa: F401
    CacheStore, _columns, _no_detached_drains, assert_same)
from test_codex_bounded_ingest import _auth_json

BASE = dt.datetime(2026, 7, 20, tzinfo=dt.timezone.utc)
THREAD = "019e0000-0000-7000-8000-0000000000{:02d}"
OUT_OF_REACH = 1 << 50
#: Rows one transaction may change in these tests: the largest rollout does
#: not fit one, whichever way its readings are counted.
MAX_ROWS = 2_000


def _rollout(number: int, turns: int) -> bytes:
    """Turns that spend tokens, each with a reading of the 5-hour window and
    one of the weekly window. The windows move on, and one reset jitters."""
    start = BASE + dt.timedelta(hours=7 * number)

    def record(kind, seconds, payload):
        at = start + dt.timedelta(seconds=seconds)
        return {"timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "type": kind, "payload": payload}

    out = [record("session_meta", 0, {
        "id": THREAD.format(number), "session_id": THREAD.format(number),
        "cwd": "/synthetic/bulk", "source": "cli", "thread_source": "user"})]
    for turn in range(turns):
        at = 1 + turn * 200
        now = start + dt.timedelta(seconds=at)
        short = BASE + dt.timedelta(
            hours=5 * (1 + (now - BASE) // dt.timedelta(hours=5)),
            seconds=turn % 3)
        week = BASE + dt.timedelta(days=2 if now < BASE + dt.timedelta(
            days=2) else 9)
        out.append(record("turn_context", at, {
            "model": "gpt-5-codex", "turn_id": f"t-{number}-{turn}"}))
        out.append(record("event_msg", at + 1, {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": 60, "cached_input_tokens": 10,
                    "output_tokens": 40, "reasoning_output_tokens": 5,
                    "total_tokens": 100},
                "total_token_usage": {"total_tokens": 100 * (turn + 1)}},
            "rate_limits": {
                "limit_id": "codex", "limit_name": None, "plan_type": "pro",
                "primary": {"used_percent": float(turn % 90),
                            "window_minutes": 300,
                            "resets_at": int(short.timestamp())},
                "secondary": {"used_percent": float(number + turn // 40),
                              "window_minutes": 10080,
                              "resets_at": int(week.timestamp())}}}))
    return b"".join(json.dumps(one).encode() + b"\n" for one in out)


class Homes:
    """The Codex homes that both stores read."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = pathlib.Path(os.path.realpath(tmp_path))
        self.mp = monkeypatch
        self.ns = load_script()
        self.cache = importlib.import_module("_cctally_cache")
        self.store = importlib.import_module("_lib_codex_quota_store")
        monkeypatch.setattr(self.cache, "_CODEX_HOLD_CLOCK", lambda: 0.0)
        monkeypatch.setattr(
            importlib.import_module("_lib_codex_quota_recovery"),
            "MAX_CHANGED_ROWS_PER_TXN", MAX_ROWS)
        # An ordinary walk commits after every second file, as it does with
        # files of a few megabytes.
        monkeypatch.setattr(self.cache, "CODEX_ACCOUNTING_BATCH_FILES", 2)
        self.home = self.tmp / "home-a"
        # The history before the first login has no account of its own.
        for number, turns in ((1, 3), (2, 160), (3, 5), (4, 4), (5, 2)):
            self.write(number, turns)
        self.use(self.home)

    def path(self, number, home=None):
        return ((home or self.home) / "sessions" / "2026" / "07" / "20"
                / f"rollout-2026-07-20T10-00-00-{THREAD.format(number)}.jsonl")

    def write(self, number, turns):
        path = self.path(number)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_rollout(number, turns))

    def login(self, who):
        (self.home / "auth.json").write_text(
            _auth_json(f"acct-{who}", f"{who}@example.com"))

    def use(self, *homes):
        self.mp.setenv("CODEX_HOME", ",".join(map(str, homes)))

    def move(self):
        old, self.home = self.home, self.tmp / "home-b"
        old.rename(self.home)
        self.use(self.home)

    def copy_beside(self):
        old, self.home = self.home, self.tmp / "home-b"
        shutil.copytree(old, self.home)
        self.use(old, self.home)

    def bulk(self, store, **options):
        self.mp.setattr(self.cache, "CODEX_BULK_READ_BYTES", 0)
        return store.sync(maintenance="caller", **options)

    def ordinary(self, store, **options):
        self.mp.setattr(self.cache, "CODEX_BULK_READ_BYTES",
                        OUT_OF_REACH)
        return store.sync(maintenance="caller", **options)

    def content(self, store) -> "dict[str, list]":
        """What the sync stored, by its natural keys: accounting, cursors,
        threads, quota rows, occurrences, their placements, and totals."""
        conn = store.conn
        out = store.accounting()
        out["occurrences"] = sorted(conn.execute(
            "SELECT o.occurrence_id, d.domain, i.source_path, "
            " i.source_root_key, o.line_offset, l.logical_limit_key, o.kind, "
            " o.captured_at_utc, o.predecessor_class, o.predecessor_id, "
            " o.raw_certificate, o.raw_reason, o.payload_digest, o.payload, "
            " p.placement, p.instant_digest, p.class_digest, p.kind "
            "FROM codex_quota_occurrences o "
            "JOIN codex_quota_domains d USING (domain_id) "
            "JOIN codex_quota_identities i USING (identity_id) "
            "JOIN codex_quota_limit_keys l USING (limit_id) "
            "LEFT JOIN codex_quota_placements p USING (occurrence_rowid)"),
            key=repr)
        out["totals"] = conn.execute(
            "SELECT account_key, model, COUNT(*), SUM(total_tokens) "
            "FROM codex_session_entries GROUP BY 1, 2 ORDER BY 1, 2"
            ).fetchall()
        return out

    def readiness(self, store) -> str:
        return importlib.import_module(
            "_cctally_db").accounting_provider_readiness(
                store.conn, "codex")[0]

    def models(self, store) -> "list[tuple]":
        """The token counts that the dashboard reads, brought up to date as
        ``cache-sync`` does it."""
        store.activate()
        self.cache._cache_sync_read_model_owner_phase(store.conn)
        self.cache._cache_sync_drain_read_models("codex")
        return store.conn.execute(
            "SELECT root_key, account_key, model, slot, SUM(n) "
            "FROM accounting_rollup WHERE provider = 'codex' "
            "AND v_to IS NULL AND generation = (SELECT generation "
            " FROM read_model_generations WHERE provider = 'codex' "
            " AND state = 'active') GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4"
            ).fetchall()

    def fed(self, store) -> int:
        """Token counts that stand in the change feed of the read models."""
        return store.conn.execute(
            "SELECT COUNT(*) FROM accounting_change_feed "
            "WHERE source_table = 'codex_session_entries'").fetchone()[0]

    def owed(self, store) -> dict:
        """What a sync leaves for a later one."""
        conn = store.conn
        frontier = importlib.import_module("_lib_ingest_frontier")
        return {
            "placement": self.store.outstanding_placement_work(conn),
            "settlement": self.cache.load_codex_finalization_debt(conn).empty,
            "maintenance": self.cache._codex_owed_anything(conn),
            "complete": conn.execute(
                "SELECT value FROM cache_meta WHERE key = ?",
                (frontier.CODEX_FULL_WALK_COMPLETE_KEY,)).fetchone(),
            "reread": conn.execute(
                "SELECT COUNT(*) FROM codex_quota_reread_debt").fetchone(),
            "projected": importlib.import_module(
                "_cctally_quota").codex_quota_withheld_reason(conn),
            "read models": self.readiness(store),
        }


@pytest.fixture
def homes(tmp_path, monkeypatch):
    world = Homes(tmp_path, monkeypatch)
    env = types.SimpleNamespace(
        ns=world.ns, mp=monkeypatch, tmp=world.tmp, cache=world.cache)
    world.big, world.small = CacheStore(env, "bulk"), CacheStore(env, "plain")
    for store in (world.big, world.small):
        store.activate()
        world.cache._cache_sync_read_model_owner_phase(store.conn)
    yield world
    world.big.close()
    world.small.close()


def _first_read(homes):
    homes.login("red")


def _read_before(homes, change):
    """Both stores know the old home; then it changes and grows."""
    for store in (homes.big, homes.small):
        homes.ordinary(store)
    homes.login("red")
    homes.write(6, 4)
    for store in (homes.big, homes.small):
        homes.ordinary(store)
        assert homes.models(store)
    change()
    homes.login("blue")
    homes.write(7, 3)


CASES = {
    "first": _first_read,
    "moved": lambda homes: _read_before(homes, homes.move),
    "beside": lambda homes: _read_before(homes, homes.copy_beside),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_bulk_read_stores_what_an_ordinary_one_stores(homes, case):
    """Costs, accounts or quota percentages that depend on how much of a
    Codex home was unread, and work that a moved home leaves behind."""
    CASES[case](homes)
    before = homes.fed(homes.big)
    plain = homes.ordinary(homes.small)
    bulk = homes.bulk(homes.big)
    assert bulk.split_reason == "bulk_read"
    assert plain.split_reason != "bulk_read"
    # The point of it: the same rows in fewer transactions.
    assert bulk.hold_transactions < plain.hold_transactions
    assert_same(homes.content(homes.big), homes.content(homes.small))
    assert homes.owed(homes.big) == homes.owed(homes.small)
    assert homes.owed(homes.big)["placement"] == 0
    assert bulk.full_walk_complete == plain.full_walk_complete
    assert bulk.drain_requested == plain.drain_requested
    # Its rows do not go through the change feed, which would be as large as
    # they are; the read models come from the rows, and say the same.
    assert homes.fed(homes.big) == before
    models = homes.models(homes.big)
    assert models == homes.models(homes.small)
    assert sum(row[-1] for row in models) == homes.big.conn.execute(
        "SELECT COUNT(*) FROM codex_session_entries").fetchone()[0]


class _Stop(Exception):
    """The process ends here."""


@pytest.mark.parametrize("then", ["bulk", "ordinary"])
@pytest.mark.parametrize("stop", ["batch", "placement", "settlement"])
def test_a_bulk_read_that_was_stopped_goes_on(homes, monkeypatch, stop, then):
    """Ctrl-C during the first read of a large home: readings or costs that
    are counted twice, or never, by the next sync."""
    _read_before(homes, homes.move)
    homes.ordinary(homes.small)
    cache = homes.cache
    with monkeypatch.context() as patch:
        if stop == "placement":
            real = cache._codex_place_owed_held

            def place(conn, **kwargs):
                left = conn.execute(
                    "SELECT COUNT(*) FROM codex_session_files "
                    "WHERE path LIKE ?", (f"{homes.home}%",)).fetchone()[0]
                if left == 7:
                    raise _Stop
                return real(conn, **kwargs)

            patch.setattr(cache, "_codex_place_owed_held", place)
        else:
            def committed(kind, manifest):
                if (kind == "settle_s0" if stop == "settlement"
                        else manifest.get("files")):
                    raise _Stop

            patch.setattr(cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", committed)
        with pytest.raises(_Stop):
            homes.bulk(homes.big)
    owed = homes.store.outstanding_placement_work(homes.big.conn)
    assert bool(owed) == (stop != "settlement")
    (homes.bulk if then == "bulk" else homes.ordinary)(homes.big)
    assert_same(homes.content(homes.big), homes.content(homes.small))
    assert homes.owed(homes.big) == homes.owed(homes.small)


@pytest.mark.parametrize("crashed", [False, True])
def test_an_unreadable_rollout_does_not_hold_the_read_models_back(
        homes, monkeypatch, crashed):
    """One damaged file in a moved home: the dashboard adds up every Codex row
    on each tick from then on, because its read models never come back."""
    _read_before(homes, homes.move)
    homes.path(7).chmod(0)
    homes.big.activate()
    homes.mp.setattr(homes.cache, "CODEX_BULK_READ_BYTES", 0)
    if crashed:
        def committed(_kind, _manifest):
            raise _Stop

        with monkeypatch.context() as patch:
            patch.setattr(homes.cache, "_CODEX_HOLD_POSTCOMMIT_HOOK", committed)
            with pytest.raises(_Stop):
                homes.cache.sync_codex_cache(homes.big.conn)
        assert homes.readiness(homes.big) == "rebuilding"
        homes.mp.setattr(homes.cache, "CODEX_BULK_READ_BYTES", OUT_OF_REACH)
    stats = homes.cache.sync_codex_cache(homes.big.conn, maintenance="caller")
    assert (stats.split_reason == "bulk_read") != crashed
    assert stats.files_failed == 1
    assert not stats.full_walk_complete
    assert homes.readiness(homes.big) == "ready"
    assert homes.models(homes.big)
    # Nor does the next tick begin with it again.
    stats = homes.cache.sync_codex_cache(homes.big.conn, maintenance="caller")
    assert stats.split_reason != "bulk_read" and stats.files_failed == 1
    assert homes.readiness(homes.big) == "ready"


def test_only_unread_input_makes_a_bulk_read(homes):
    """Every tick of a dashboard with a large history holding the writer lock
    as long as the first read does."""
    homes.login("red")
    size = sum(homes.path(number).stat().st_size for number in range(1, 6))
    homes.mp.setattr(homes.cache, "CODEX_BULK_READ_BYTES", size - 1)
    assert homes.big.sync(maintenance="caller").split_reason == "bulk_read"
    homes.write(3, 6)
    stats = homes.big.sync(maintenance="caller")
    assert stats.files_processed == 1 and stats.split_reason != "bulk_read"
    # A rebuild reads everything too, on its own terms.
    assert homes.big.sync(rebuild=True, maintenance="caller"
                          ).split_reason != "bulk_read"
