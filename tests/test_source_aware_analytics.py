"""Qualified Codex accounting adapter contracts for #294 S3 Task 1."""
from __future__ import annotations

import datetime as dt
import dataclasses
import math
import pathlib
import sqlite3
import sys
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from _codex_zstd_fixtures import conversation_records, write_rollout
from conftest import load_script, redirect_paths
import _cctally_db as cctally_db  # noqa: E402
import _lib_source_analytics as source_analytics  # noqa: E402
import _cctally_source_analytics as source_commands  # noqa: E402
from _cctally_source_analytics import (  # noqa: E402
    _QUALIFIED_CODEX_ENTRIES_SQL,
    CodexProjectMetadataHealth,
    QualifiedMetadataUnavailable,
    load_codex_project_metadata_health,
    load_qualified_codex_entries,
)
from _lib_source_analytics import opaque_project_key  # noqa: E402
from _lib_quota import QuotaBlock, QuotaObservation, QuotaWindowIdentity  # noqa: E402


UTC = dt.timezone.utc
START = dt.datetime(2026, 6, 15, tzinfo=UTC)
END = dt.datetime(2026, 6, 22, tzinfo=UTC)


def _seed_qualified_entries(conn: sqlite3.Connection) -> None:
    """Seed same-looking projects in two provider roots without raw roots."""
    for root in ("root-a", "root-b"):
        conn.execute(
            """INSERT INTO codex_source_roots
               (source_root_key, canonical_root_path, first_seen_utc, last_seen_utc)
               VALUES (?, ?, ?, ?)""",
            (root, f"/Users/example/.codex-{root}", "2026-06-15T00:00:00Z", "2026-06-15T00:00:00Z"),
        )
        conversation = f"conversation-{root}"
        conn.execute(
            """INSERT INTO codex_conversation_threads
               (conversation_key, source_root_key, native_thread_id, root_thread_id,
                source_path, cwd, git_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                conversation, root, "same-session", "same-root-thread",
                f"/Users/example/.codex-{root}/sessions/rollout.jsonl",
                "/Users/example/work/shared-name/subdir", '{"branch":"main"}',
            ),
        )
        conn.execute(
            """INSERT INTO codex_session_entries
               (source_path, line_offset, timestamp_utc, session_id, model,
                input_tokens, cached_input_tokens, output_tokens,
                reasoning_output_tokens, total_tokens, source_root_key,
                conversation_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                f"/Users/example/.codex-{root}/sessions/rollout.jsonl", 1,
                "2026-06-16T12:00:00+00:00", "same-session", "gpt-5",
                100, 20, 30, 5, 130, root, conversation,
            ),
        )
    conn.commit()


def _metadata_health_cache() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    cctally_db._apply_cache_schema(conn)
    return conn


def _seed_metadata_health_entry(
    conn: sqlite3.Connection,
    *,
    key: str | None,
    root: str,
    at: dt.datetime,
    offset: int,
) -> None:
    conn.execute(
        """INSERT INTO codex_session_entries
           (source_path, line_offset, timestamp_utc, session_id, model,
            total_tokens, source_root_key, conversation_key)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            f"/synthetic/{root}/{offset}.jsonl", offset,
            # Production Codex ingest persists UTC in Python's canonical
            # ``+00:00`` encoding; test bounds must share that sort order.
            at.astimezone(UTC).isoformat(),
            f"native-{offset}", "gpt-test", 1, root, key,
        ),
    )


def _seed_metadata_health_thread(
    conn: sqlite3.Connection, *, key: str, root: str,
) -> None:
    conn.execute(
        """INSERT INTO codex_conversation_threads
           (conversation_key, source_root_key, native_thread_id, root_thread_id,
            source_path)
           VALUES (?, ?, ?, ?, ?)""",
        (key, root, f"native-{key}", f"root-{key}", f"/synthetic/{root}/{key}.jsonl"),
    )


def test_codex_project_metadata_health_partitions_bounded_rows():
    cache = _metadata_health_cache()
    try:
        # Qualified: a conversation key joins under the same root.
        _seed_metadata_health_entry(cache, key="qualified", root="root-a",
                                    at=START + dt.timedelta(hours=1), offset=1)
        _seed_metadata_health_thread(cache, key="qualified", root="root-a")
        # Missing key: no metadata can truthfully be joined.
        _seed_metadata_health_entry(cache, key=None, root="root-a",
                                    at=START + dt.timedelta(hours=2), offset=2)
        # A matching key under another root must not cross provider-root identity.
        _seed_metadata_health_entry(cache, key="wrong-root", root="root-a",
                                    at=START + dt.timedelta(hours=3), offset=3)
        _seed_metadata_health_thread(cache, key="wrong-root", root="root-b")
        # End is exclusive.
        _seed_metadata_health_entry(cache, key=None, root="root-a", at=END, offset=4)
        cache.commit()

        traces: list[str] = []
        cache.set_trace_callback(traces.append)
        health = load_codex_project_metadata_health(
            cache_conn=cache, start=START, end=END,
        )
        cache.set_trace_callback(None)

        assert health == CodexProjectMetadataHealth(
            total_rows=3,
            qualified_rows=1,
            missing_conversation_key_rows=1,
            missing_thread_join_rows=1,
        )
        assert health.incomplete_rows == 2
        selects = [trace for trace in traces if trace.lstrip().upper().startswith("SELECT")]
        # FOUR, not one, since #845 §4.3: the aggregate itself, the raw-table
        # resolution over `sqlite_master`, and the decode inventory's two legs
        # over the thread and file tables. The counting of undecodable rows
        # stops there on a clean store, because both undecodable sets are empty
        # and no per-identity query runs at all.
        assert len(selects) == 4, selects
        assert sum(
            1 for trace in selects if "codex_session_entries" in trace
        ) == 1, selects
        assert not [
            trace for trace in selects if "entries.id IN" in trace
        ], selects
        with pytest.raises(dataclasses.FrozenInstanceError):
            health.total_rows = 99  # type: ignore[misc]
    finally:
        cache.close()


def test_codex_project_metadata_health_validates_bounds_and_empty_windows():
    cache = _metadata_health_cache()
    try:
        _seed_metadata_health_entry(cache, key=None, root="root-a", at=START, offset=1)
        cache.commit()
        with pytest.raises(ValueError):
            load_codex_project_metadata_health(cache_conn=cache, start=START, end=None)
        with pytest.raises(ValueError):
            load_codex_project_metadata_health(
                cache_conn=cache, start=START.replace(tzinfo=None), end=END,
            )

        assert load_codex_project_metadata_health(
            cache_conn=cache, start=START, end=START,
        ) == CodexProjectMetadataHealth(0, 0, 0, 0)
    finally:
        cache.close()


def test_codex_project_metadata_health_uses_accounting_half_open_bound_encoding():
    """Exact production-encoded bounds follow the accounting [start, end) contract."""
    cache = _metadata_health_cache()
    try:
        # Exact start is retained: an absent conversation key is incomplete.
        _seed_metadata_health_entry(
            cache, key=None, root="root-a", at=START, offset=1,
        )
        # Exact end is excluded: this otherwise-distinct failure bucket must
        # not leak into the half-open window.
        _seed_metadata_health_entry(
            cache, key="end-only", root="root-a", at=END, offset=2,
        )
        cache.commit()

        assert load_codex_project_metadata_health(
            cache_conn=cache, start=START, end=END,
        ) == CodexProjectMetadataHealth(
            total_rows=1,
            qualified_rows=0,
            missing_conversation_key_rows=1,
            missing_thread_join_rows=0,
        )
    finally:
        cache.close()


def test_codex_project_metadata_health_all_history_is_partitioned():
    cache = _metadata_health_cache()
    try:
        _seed_metadata_health_entry(cache, key="qualified", root="root-a", at=START, offset=1)
        _seed_metadata_health_thread(cache, key="qualified", root="root-a")
        _seed_metadata_health_entry(cache, key=None, root="root-a", at=END, offset=2)
        cache.commit()

        assert load_codex_project_metadata_health(
            cache_conn=cache,
        ) == CodexProjectMetadataHealth(2, 1, 1, 0)
    finally:
        cache.close()


def test_codex_project_metadata_health_accepts_pre_native_alias_schema():
    """Doctor remains truthful while inspecting an older, unmigrated cache."""
    cache = sqlite3.connect(":memory:")
    try:
        cache.executescript("""
            CREATE TABLE codex_session_entries (
                timestamp_utc TEXT, source_root_key TEXT, conversation_key TEXT
            );
            -- The four metadata columns §4.3's inventory reads are part of
            -- the real schema in `bin/_cctally_db.py`; this fixture's point is
            -- the PRE-NATIVE `codex_session_files` below, not a threads table
            -- no cache generation ever had.
            CREATE TABLE codex_conversation_threads (
                conversation_key TEXT, source_root_key TEXT,
                native_thread_id TEXT, last_seen_utc TEXT,
                cwd TEXT, git_json TEXT
            );
            CREATE TABLE codex_session_files (
                path TEXT PRIMARY KEY, last_session_id TEXT
            );
            INSERT INTO codex_session_entries VALUES
                ('2026-06-16T00:00:00+00:00', 'root-a', 'conversation-a');
            INSERT INTO codex_conversation_threads
                (conversation_key, source_root_key) VALUES
                ('conversation-a', 'root-a');
        """)

        assert load_codex_project_metadata_health(cache_conn=cache) == (
            CodexProjectMetadataHealth(1, 1, 0, 0)
        )
    finally:
        cache.close()


def test_rooted_cached_accounting_reader_uses_only_the_supplied_connection(monkeypatch):
    """The dashboard fallback must never discover or read rollout files."""
    cache = _metadata_health_cache()
    try:
        cache.execute("PRAGMA user_version=60")
        cache.execute("CREATE TABLE schema_migrations (name TEXT PRIMARY KEY)")
        cache.execute("CREATE TABLE schema_migrations_skipped (name TEXT PRIMARY KEY)")
        cache.execute("INSERT INTO schema_migrations VALUES ('060_codex_service_tier')")
        _seed_metadata_health_entry(
            cache, key=None, root="root-a", at=START + dt.timedelta(hours=1), offset=1,
        )
        cache.execute(
            "UPDATE codex_session_entries SET source_path=?, model=?, input_tokens=?, "
            "cached_input_tokens=?, output_tokens=?, reasoning_output_tokens=?, total_tokens=?",
            ("/cached/root-a/rollout.jsonl", "gpt-5", 10, 4, 6, 2, 16),
        )
        cache.commit()

        def unexpected_cctally():
            raise AssertionError("rooted cache reader must not reach cctally I/O helpers")

        monkeypatch.setattr(source_commands, "_cctally", unexpected_cctally)
        reader = getattr(source_commands, "load_cached_rooted_codex_accounting_entries")
        entries = reader(START, END, speed="standard", cache_conn=cache)

        assert len(entries) == 1
        assert entries[0].source_root_key == "root-a"
        assert entries[0].source_path == "/cached/root-a/rollout.jsonl"
        assert entries[0].session_id == "native-1"
        assert entries[0].total_tokens == 16
    finally:
        cache.close()


@pytest.fixture
def db(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    conn = ns["open_cache_db"]()
    try:
        _seed_qualified_entries(conn)
        yield conn
    finally:
        conn.close()


def test_rooted_and_qualified_costs_retain_tier_through_session_views(db):
    """Two roots use the same model, and only the first paid the Fast rate."""
    import _cctally_dashboard_sources as sources
    import _lib_view_models as views

    db.execute("UPDATE codex_session_entries SET service_tier='fast' WHERE source_root_key='root-a'")
    db.commit()
    for speed, units in (("standard", 2), ("auto", 3), ("fast", 4)):
        rooted = source_commands.load_cached_rooted_codex_accounting_entries(
            START, END, speed=speed, cache_conn=db)
        qualified = load_qualified_codex_entries(START, END, speed=speed, sync=False, cache_conn=db)
        for entries in (rooted, qualified):
            assert [entry.service_tier for entry in entries] == ["fast", None]
            expected = pytest.approx(0.0004025 * units)
            assert sum(entry.cost_usd for entry in entries) == expected
            # The selected cost survives conversion, including overrides.
            converted = sources._codex_entries_from_accounting(entries)
            assert [entry.service_tier for entry in converted] == ["fast", None]
            assert views.build_codex_daily_view(
                converted, now_utc=END, speed=speed).total_cost_usd == expected
            assert views.build_rooted_codex_session_view(
                entries, now_utc=END, speed=speed).total_cost_usd == expected


def test_qualified_codex_entries_do_not_merge_equal_labels_across_roots(db):
    rows = load_qualified_codex_entries(START, END, speed="standard", sync=False)

    identities = {(row.source_root_key, row.project_key) for row in rows}
    assert {root for root, _ in identities} == {"root-a", "root-b"}
    assert len({key for _, key in identities}) == 2
    assert all(key.startswith("project:") for _, key in identities)
    assert all("/Users/" not in row.project_label for row in rows)


def test_project_display_labels_are_collision_safe_and_hide_home_or_root_names(db):
    rows = load_qualified_codex_entries(START, END, speed="standard", sync=False)
    result = source_analytics.build_codex_project_result(
        rows, range_start=START, range_end=END,
    )
    wire = source_analytics.source_result_wire(result)
    labels = [row["displayLabel"] for row in wire["data"]["projects"]]
    assert len(labels) == len(set(labels)) == 2
    assert all(label.startswith("subdir (") for label in labels)
    assert all("root-a" not in label and "root-b" not in label for label in labels)
    assert all(row["projectKey"].startswith("project:") for row in wire["data"]["projects"])

    db.execute(
        "UPDATE codex_conversation_threads SET cwd='/Users/private-user' WHERE source_root_key='root-a'"
    )
    db.execute("UPDATE codex_conversation_threads SET cwd='/' WHERE source_root_key='root-b'")
    db.commit()
    sanitized = load_qualified_codex_entries(START, END, speed="standard", sync=False)
    assert {row.project_label for row in sanitized} == {"(home)", "(root)"}
    assert "private-user" not in repr(sanitized)


def test_project_display_labels_skip_literal_generated_suffixes(analytics_entries):
    """Allocator-owned suffixes never turn an existing label into ``(N) (N)``."""
    rows = (
        replace(analytics_entries[0], project_label="alpha"),
        replace(analytics_entries[1], project_label="alpha"),
        replace(
            analytics_entries[2],
            timestamp=START + dt.timedelta(hours=2),
            project_label="alpha (1)",
        ),
    )

    result = source_analytics.build_codex_project_result(
        rows, range_start=START, range_end=END,
    )
    labels = {row.display_label for row in result.data.projects}

    assert labels == {"alpha (1)", "alpha (2)", "alpha (3)"}
    assert not any(") (" in label for label in labels)


def test_qualified_join_never_falls_back_to_bare_session_id(db):
    db.execute("UPDATE codex_session_entries SET conversation_key=NULL")
    db.commit()

    with pytest.raises(QualifiedMetadataUnavailable):
        load_qualified_codex_entries(START, END, speed="standard", sync=False)


def test_qualified_child_entry_inherits_root_project_without_merging_accounting(db):
    root = "root-a"
    child_path = "/synthetic/root-a/child-rollout.jsonl"
    child_key = "child-without-thread-row"
    db.execute(
        "INSERT INTO codex_session_files "
        "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
        "last_session_id, source_root_key, last_native_thread_id, "
        "last_root_thread_id, last_conversation_key) "
        "VALUES (?, 1, 1, 1, ?, ?, ?, ?, ?, ?)",
        (
            child_path, START.isoformat(), "child-session", root,
            "same-session", "same-session", child_key,
        ),
    )
    db.execute(
        "UPDATE codex_session_entries SET source_path=?, session_id=?, conversation_key=? "
        "WHERE source_root_key=?",
        (child_path, "child-session", child_key, root),
    )
    db.commit()

    rows = load_qualified_codex_entries(START, END, speed="standard", sync=False)
    inherited = next(row for row in rows if row.source_root_key == root)

    assert inherited.session_id == "child-session"
    assert inherited.conversation_key == child_key
    assert inherited.project_label == "subdir"
    assert inherited.total_tokens == 130


def test_qualified_git_metadata_without_cwd_is_not_an_unassigned_project(db):
    db.execute(
        """UPDATE codex_conversation_threads
              SET cwd=NULL, git_json='{"repository":"private/repository.git"}'
            WHERE source_root_key='root-a'"""
    )
    db.commit()

    rows = load_qualified_codex_entries(START, END, speed="standard", sync=False)
    root_a = next(row for row in rows if row.source_root_key == "root-a")

    assert root_a.project_label == "Git project"
    assert root_a.project_key != opaque_project_key("codex", "root-a", "(unassigned)")
    assert "private/repository" not in root_a.project_label


def test_qualified_unassigned_metadata_is_root_qualified_and_private(db):
    """A valid join without cwd or usable Git data stays root-qualified."""
    db.execute(
        """UPDATE codex_conversation_threads
              SET cwd=NULL, git_json='private/repository.git'"""
    )
    db.commit()

    rows = load_qualified_codex_entries(START, END, speed="standard", sync=False)
    by_root = {row.source_root_key: row for row in rows}

    assert set(by_root) == {"root-a", "root-b"}
    assert {row.project_label for row in rows} == {"(unassigned)"}
    assert {row.project_key for row in rows} == {
        opaque_project_key("codex", "root-a", "(unassigned)"),
        opaque_project_key("codex", "root-b", "(unassigned)"),
    }
    for row in rows:
        public_surface = f"{row.project_key} {row.project_label}"
        assert "/Users/example/.codex-" not in public_surface
        assert "private/repository.git" not in public_surface
        assert "root-a" not in public_surface
        assert "root-b" not in public_surface


def test_opaque_project_key_is_root_qualified():
    assert opaque_project_key("codex", "root-a", "/workspace/project") != opaque_project_key(
        "codex", "root-b", "/workspace/project"
    )


class _NoCloseConnection(sqlite3.Connection):
    """Keep the trace connection available after the adapter closes its handle."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.closed_by_adapter = False

    def close(self):
        self.closed_by_adapter = True

    def really_close(self):
        super().close()


def test_codex_accounting_reader_closes_its_cache_connection(
    tmp_path, monkeypatch,
):
    """The project-excluding diff route must not leak its direct cache read.

    The fixture models an owner-established install (#787 AD20/AD22): the
    owner opener created cache.db, its maintenance lock and the private data
    directory, so the read itself runs through the query session as it does
    on a real install."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache = ns["_cctally_cache"]
    import _cctally_core
    with _cctally_core.establish_authority("process"):
        seed = cache.open_cache_db()
    try:
        seed.execute(
            """INSERT INTO codex_session_entries (
                   source_path, line_offset, timestamp_utc, session_id, model,
                   input_tokens, cached_input_tokens, output_tokens,
                   reasoning_output_tokens, total_tokens, source_root_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("/fixture.jsonl", 0, "2026-06-16T12:00:00+00:00", "session",
             "gpt-5", 100, 20, 30, 5, 130, None),
        )
        seed.commit()
    finally:
        seed.close()
    conn = sqlite3.connect(str(_cctally_core.CACHE_DB_PATH),
                           factory=_NoCloseConnection)
    monkeypatch.setattr(cache, "open_cache_db", lambda: conn)

    rows = cache.get_codex_entries(START, END, skip_sync=True)

    assert len(rows) == 1
    assert conn.closed_by_adapter is True
    conn.really_close()


# Task 2: the provider-neutral result kernels intentionally start with pure
# synthetic rows.  These tests lock the native token vocabulary and endpoint
# semantics before any command adapter or parser routing exists.
@pytest.fixture
def cctally_module():
    """Load the `cctally` module the source commands reach through `_cctally()`.

    Each command test loads it itself. Relying on an earlier test having
    registered ``sys.modules["cctally"]`` raised ``KeyError: 'cctally'`` when
    the test ran alone: a single node, or an xdist worker that drew it first.
    """
    return load_script()


@pytest.fixture
def analytics_entries():
    return (
        source_analytics.QualifiedCodexEntry(
            timestamp=START,
            source_root_key="root-a",
            conversation_key="conversation-a",
            project_key="project:a",
            project_label="alpha",
            model="gpt-5",
            input_tokens=100,
            cached_input_tokens=50,
            output_tokens=30,
            reasoning_output_tokens=5,
            total_tokens=130,
            cost_usd=1.0,
        ),
        source_analytics.QualifiedCodexEntry(
            timestamp=START + dt.timedelta(hours=1),
            source_root_key="root-a",
            conversation_key="conversation-b",
            project_key="project:b",
            project_label="beta",
            model="gpt-5",
            input_tokens=100,
            cached_input_tokens=50,
            output_tokens=30,
            reasoning_output_tokens=5,
            total_tokens=130,
            cost_usd=3.0,
        ),
        source_analytics.QualifiedCodexEntry(
            timestamp=END,
            source_root_key="root-b",
            conversation_key="conversation-c",
            project_key="project:c",
            project_label="gamma",
            model="gpt-5.5",
            input_tokens=100,
            cached_input_tokens=0,
            output_tokens=30,
            reasoning_output_tokens=5,
            total_tokens=130,
            cost_usd=5.0,
        ),
        source_analytics.QualifiedCodexEntry(
            timestamp=END + dt.timedelta(hours=1),
            source_root_key="root-b",
            conversation_key="conversation-d",
            project_key="project:d",
            project_label="delta",
            model="gpt-5.5",
            input_tokens=100,
            cached_input_tokens=0,
            output_tokens=30,
            reasoning_output_tokens=5,
            total_tokens=130,
            cost_usd=7.0,
        ),
    )


@pytest.fixture
def quota_block():
    identity = QuotaWindowIdentity(
        source="codex",
        source_root_key="root-a",
        logical_limit_key="limit-primary",
        observed_slot="primary",
        window_minutes=7 * 24 * 60,
    )
    reset_at = END + dt.timedelta(days=1)
    observation = QuotaObservation(
        identity=identity,
        captured_at=START + dt.timedelta(hours=2),
        used_percent=40.0,
        resets_at=reset_at,
        source_path="/synthetic/quota.jsonl",
        line_offset=1,
    )
    return QuotaBlock(
        identity=identity,
        resets_at=reset_at,
        nominal_start_at=START,
        observations=(observation,),
        first_observed_at=observation.captured_at,
        last_observed_at=observation.captured_at,
        first_percent=40.0,
        current_percent=40.0,
    )


def test_codex_reuse_uses_inclusive_input_not_claude_hit_rate(analytics_entries):
    result = source_analytics.build_codex_reuse_result(analytics_entries, group_by="date")
    wire = source_analytics.source_result_wire(result)

    assert result.data.totals.cached_input_percent == pytest.approx(25.0)
    assert wire["data"]["totals"]["cachedInputPercent"] == pytest.approx(25.0)
    assert "cacheHitPercent" not in repr(wire)


def test_codex_reuse_keeps_requested_half_open_bounds_for_sparse_and_empty_input(
    analytics_entries,
):
    sparse = source_analytics.build_codex_reuse_result(
        analytics_entries, group_by="date", range_start=START, range_end=END,
    )
    sparse_wire = source_analytics.source_result_wire(sparse)
    assert sparse_wire["data"]["start"] == "2026-06-15T00:00:00Z"
    assert sparse_wire["data"]["end"] == "2026-06-22T00:00:00Z"
    assert sparse_wire["data"]["start"] != sparse_wire["data"]["end"]

    empty_start = END + dt.timedelta(days=3)
    empty_end = empty_start + dt.timedelta(days=2)
    empty = source_analytics.build_codex_reuse_result(
        analytics_entries, group_by="date", range_start=empty_start, range_end=empty_end,
    )
    empty_wire = source_analytics.source_result_wire(empty)
    assert empty_wire["status"] == "empty"
    assert empty_wire["data"]["start"] == "2026-06-25T00:00:00Z"
    assert empty_wire["data"]["end"] == "2026-06-27T00:00:00Z"
    assert empty_wire["data"]["sections"][0]["data"] == {"rows": []}


def test_codex_project_allocates_quota_percent_by_native_cost(analytics_entries, quota_block):
    result = source_analytics.build_codex_project_result(
        analytics_entries,
        range_start=START,
        range_end=END,
        blocks=(quota_block,),
        as_of=END,
    )
    rows = {row.project_key: row for row in result.data.projects}

    assert rows["project:a"].quota_attributions[0].attributed_used_percent == pytest.approx(10.0)
    assert rows["project:b"].quota_attributions[0].attributed_used_percent == pytest.approx(30.0)
    assert rows["project:a"].quota_attributions[0].cost_per_percent == pytest.approx(0.1)
    assert rows["project:b"].quota_attributions[0].cost_per_percent == pytest.approx(0.1)


def test_diff_excludes_event_exactly_at_half_open_end(analytics_entries):
    window_a = source_analytics.AnalyticsWindow("A", "range", START, END)
    window_b = source_analytics.AnalyticsWindow("B", "range", END, END + dt.timedelta(days=1))

    result = source_analytics.build_codex_diff_result(analytics_entries, window_a, window_b)

    assert result.data.windows[0].totals.total_tokens == 260
    assert result.data.windows[1].totals.total_tokens == 260


def test_range_cost_preserves_inclusive_end(analytics_entries):
    result = source_analytics.build_codex_range_result(analytics_entries, START, END)

    assert result.data.totals.total_tokens == 390
    assert result.data.totals.cached_input_tokens == 100


@pytest.fixture
def two_blocks(quota_block):
    alternate_identity = QuotaWindowIdentity(
        source="codex",
        source_root_key="root-a",
        logical_limit_key="limit-secondary",
        observed_slot="secondary",
        window_minutes=7 * 24 * 60,
    )
    observation = QuotaObservation(
        identity=alternate_identity,
        captured_at=START + dt.timedelta(hours=3),
        used_percent=20.0,
        resets_at=quota_block.resets_at,
        source_path="/synthetic/quota-secondary.jsonl",
        line_offset=2,
    )
    alternate = QuotaBlock(
        identity=alternate_identity,
        resets_at=quota_block.resets_at,
        nominal_start_at=quota_block.nominal_start_at,
        observations=(observation,),
        first_observed_at=observation.captured_at,
        last_observed_at=observation.captured_at,
        first_percent=20.0,
        current_percent=20.0,
    )
    return quota_block, alternate


def test_project_keeps_quota_allocation_when_entries_are_one_shot(analytics_entries, quota_block):
    result = source_analytics.build_codex_project_result(
        iter(analytics_entries),
        range_start=START,
        range_end=END,
        blocks=(quota_block,),
        as_of=END,
    )

    rows = {row.project_key: row for row in result.data.projects}
    assert rows["project:a"].quota_attributions[0].attributed_used_percent == pytest.approx(10.0)


def test_project_filters_do_not_change_the_full_native_block_cost_denominator(
    analytics_entries, quota_block,
):
    """Displayed rows may be filtered; S2 block cost remains physical truth."""
    population = tuple(
        replace(entry, cost_usd=1.0)
        for entry in analytics_entries[:2]
    )
    selected = (population[0],)

    unfiltered = source_analytics.build_codex_project_result(
        population, range_start=START, range_end=END,
        blocks=(replace(quota_block, current_percent=10.0),), as_of=END,
        allocation_entries=population,
    )
    filtered = source_analytics.build_codex_project_result(
        selected, range_start=START, range_end=END,
        blocks=(replace(quota_block, current_percent=10.0),), as_of=END,
        allocation_entries=population,
    )

    assert [row.quota_attributions[0].attributed_used_percent for row in unfiltered.data.projects] == pytest.approx([5.0, 5.0])
    assert filtered.data.projects[0].quota_attributions[0].attributed_used_percent == pytest.approx(5.0)


def test_report_never_combines_overlapping_logical_limits(analytics_entries, two_blocks, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("report must not combine overlapping quota series")

    monkeypatch.setattr(source_analytics, "combine_physical_accounting", forbidden)
    result = source_analytics.build_codex_report_result(
        analytics_entries, two_blocks, as_of=END,
    )
    wire = source_analytics.source_result_wire(result)

    assert "combined" not in wire
    assert list(wire) == ["schemaVersion", "source", "status", "data", "warnings"]
    assert len(wire["data"]["sections"][0]["data"]["series"]) == 2
    assert "root-a" not in repr(wire)
    assert "limit-primary" not in repr(wire)
    assert "limit-secondary" not in repr(wire)


def test_partial_diff_project_section_is_exact_unavailable_shape():
    section = source_analytics.unavailable_section(
        "projects", source_analytics.QUALIFIED_METADATA_WARNING,
    )
    assert section == {
        "key": "projects",
        "status": "unavailable",
        "data": None,
        "warnings": [{
            "code": "qualified_metadata_unavailable",
            "message": "Codex qualified project metadata is unavailable.",
        }],
    }


def test_direct_unavailable_wire_is_exact_and_stamped_first():
    result = source_analytics.SourceResult(
        "codex",
        "unavailable",
        None,
        (source_analytics.QUALIFIED_METADATA_WARNING,),
    )

    assert source_analytics.source_result_wire(result) == {
        "schemaVersion": 1,
        "source": "codex",
        "status": "unavailable",
        "data": None,
        "warnings": [{
            "code": "qualified_metadata_unavailable",
            "message": "Codex qualified project metadata is unavailable.",
        }],
    }


def test_combined_physical_accounting_adds_only_compatible_totals(analytics_entries):
    codex = source_analytics.build_codex_range_result(analytics_entries, START, END)
    combined = source_analytics.combine_physical_accounting(
        {"costUsd": 2.5, "totalTokens": 25}, codex,
    )

    assert combined == {"costUsd": 11.5, "totalTokens": 415}


def test_diff_marks_only_project_section_unavailable_when_metadata_degrades(analytics_entries):
    window_a = source_analytics.AnalyticsWindow("A", "range", START, END)
    window_b = source_analytics.AnalyticsWindow("B", "range", END, END + dt.timedelta(days=1))

    result = source_analytics.build_codex_diff_result(
        analytics_entries, window_a, window_b, project_metadata_available=False,
    )
    wire = source_analytics.source_result_wire(result)

    assert result.status == "partial"
    assert wire["warnings"] == [{
        "code": "qualified_metadata_unavailable",
        "message": "Codex qualified project metadata is unavailable.",
    }]
    assert wire["data"]["sections"][2] == source_analytics.unavailable_section(
        "projects", source_analytics.QUALIFIED_METADATA_WARNING,
    )
    assert wire["data"]["sections"][0]["status"] == "ok"
    assert wire["data"]["sections"][3]["key"] == "token-reuse"


def test_reuse_keeps_token_rows_when_project_metadata_degrades(analytics_entries):
    result = source_analytics.build_codex_reuse_result(
        analytics_entries, group_by="session", project_metadata_available=False,
    )
    wire = source_analytics.source_result_wire(result)

    assert result.status == "partial"
    assert wire["data"]["sections"][0]["status"] == "ok"
    assert wire["data"]["sections"][0]["data"]["rows"][0]["projectKey"] is None
    assert wire["data"]["sections"][1] == source_analytics.unavailable_section(
        "project-metadata", source_analytics.QUALIFIED_METADATA_WARNING,
    )


def test_report_block_selection_keeps_newest_block_per_full_identity(two_blocks):
    primary, secondary = two_blocks
    prior_observation = QuotaObservation(
        identity=primary.identity,
        captured_at=START - dt.timedelta(days=8),
        used_percent=5.0,
        resets_at=primary.resets_at - dt.timedelta(days=7),
        source_path="/synthetic/quota-prior.jsonl",
        line_offset=0,
    )
    prior_primary = QuotaBlock(
        identity=primary.identity,
        resets_at=prior_observation.resets_at,
        nominal_start_at=prior_observation.resets_at - dt.timedelta(minutes=primary.identity.window_minutes),
        observations=(prior_observation,),
        first_observed_at=prior_observation.captured_at,
        last_observed_at=prior_observation.captured_at,
        first_percent=5.0,
        current_percent=5.0,
    )

    selected = source_commands.select_codex_report_blocks(
        (prior_primary, secondary, primary), weeks=1,
    )

    assert selected == (primary, secondary)


@pytest.mark.parametrize(
    ("command_name", "extra"),
    [
        ("cmd_source_project", {"blocks": ()}),
        ("cmd_source_diff", {
            "window_a": source_analytics.AnalyticsWindow("A", "range", START, END),
            "window_b": source_analytics.AnalyticsWindow("B", "range", END, END + dt.timedelta(days=1)),
        }),
    ],
)
def test_source_command_entries_emit_direct_codex_json(
    cctally_module, analytics_entries, command_name, extra, capsys,
):
    args = SimpleNamespace(
        source_entries=analytics_entries,
        start=START,
        end=END,
        range_start=START,
        range_end=END,
        as_of=END,
        speed="standard",
        json=True,
        **extra,
    )

    assert getattr(source_commands, command_name)(args) == 0
    wire = __import__("json").loads(capsys.readouterr().out)
    assert wire["source"] == "codex"
    assert wire["status"] in {"ok", "empty"}


def test_range_wire_keeps_only_codex_native_tokens_in_frozen_order(analytics_entries):
    wire = source_analytics.source_result_wire(
        source_analytics.build_codex_range_result(analytics_entries, START, END),
    )

    assert list(wire["data"]["totals"]) == [
        "costUsd", "inputTokens", "cachedInputTokens", "nonCachedInputTokens",
        "outputTokens", "reasoningOutputTokens", "totalTokens",
    ]
    assert "cacheCreateTokens" not in repr(wire)
    assert "cacheReadTokens" not in repr(wire)
    assert "cacheHitPercent" not in repr(wire)
    assert list(wire["data"])[-1] == "models"
    assert wire["data"]["models"] == []


def test_range_wire_keeps_empty_models_key_for_empty_and_breakdown_results(analytics_entries):
    empty = source_analytics.source_result_wire(
        source_analytics.build_codex_range_result((), START, END),
    )
    breakdown = source_analytics.source_result_wire(
        source_analytics.build_codex_range_result(
            analytics_entries, START, END, include_breakdown=True,
        ),
    )

    assert list(empty["data"])[-1] == "models"
    assert empty["data"]["models"] == []
    assert list(breakdown["data"])[-1] == "models"
    assert [row["model"] for row in breakdown["data"]["models"]] == ["gpt-5", "gpt-5.5"]


def test_all_source_wire_combines_only_physical_accounting(analytics_entries):
    codex = source_analytics.build_codex_range_result(analytics_entries, START, END)
    claude = source_analytics.SourceResult(
        "claude", "ok", {"legacy": "preserved", "costUsd": 2.5, "totalTokens": 25},
    )

    wire = source_analytics.all_source_result_wire(claude, codex)

    assert list(wire) == ["schemaVersion", "source", "combined", "sources", "warnings"]
    assert wire["combined"] == {"costUsd": 11.5, "totalTokens": 415}
    assert [block["source"] for block in wire["sources"]] == ["claude", "codex"]
    assert wire["sources"][0]["data"] == {"legacy": "preserved", "costUsd": 2.5, "totalTokens": 25}
    assert "root-a" not in repr(wire)


def test_all_source_report_omits_combined_even_when_series_overlap(analytics_entries, two_blocks):
    codex = source_analytics.build_codex_report_result(analytics_entries, two_blocks, as_of=END)
    claude = source_analytics.SourceResult("claude", "empty", {"weeks": []})

    wire = source_analytics.all_source_result_wire(claude, codex, report=True)

    assert list(wire) == ["schemaVersion", "source", "sources", "warnings"]
    assert "combined" not in wire
    assert len(wire["sources"][1]["data"]["sections"][0]["data"]["series"]) == 2


def test_empty_provider_results_keep_complete_zero_shapes():
    project = source_analytics.source_result_wire(source_analytics.build_codex_project_result(
        (), range_start=START, range_end=END,
    ))
    range_cost = source_analytics.source_result_wire(source_analytics.build_codex_range_result((), START, END))
    reuse = source_analytics.source_result_wire(source_analytics.build_codex_reuse_result((), group_by="date"))
    report = source_analytics.source_result_wire(source_analytics.build_codex_report_result((), (), as_of=END))

    assert project["status"] == range_cost["status"] == reuse["status"] == report["status"] == "empty"
    assert project["data"]["totals"] == {"costUsd": 0.0, "totalTokens": 0}
    assert range_cost["data"]["totals"]["totalTokens"] == 0
    assert reuse["data"]["sections"][0]["data"] == {"rows": []}
    assert report["data"]["sections"][0]["data"] == {"series": []}


def test_all_source_diff_combines_a_b_and_delta_without_flattening_provider_blocks(analytics_entries):
    window_a = source_analytics.AnalyticsWindow("A", "range", START, END)
    window_b = source_analytics.AnalyticsWindow("B", "range", END, END + dt.timedelta(days=1))
    codex = source_analytics.build_codex_diff_result(analytics_entries, window_a, window_b)
    claude_data = {
        "windows": {"a": {"label": "A"}, "b": {"label": "B"}},
        "combined": {
            "cost_usd": {"a": 2.0, "b": 3.0, "delta": 1.0},
            "total_tokens": {"a": 20, "b": 30, "delta": 10},
        },
        "sections": [],
        "options": {},
    }
    claude = source_analytics.SourceResult("claude", "ok", claude_data)

    wire = source_analytics.all_source_result_wire(claude, codex, diff=True)

    assert list(wire) == ["schema_version", "source", "combined", "sources", "warnings"]
    assert wire["combined"] == {
        "cost_usd": {"a": 6.0, "b": 15.0, "delta": 9.0},
        "total_tokens": {"a": 280, "b": 290, "delta": 10},
    }
    assert wire["sources"][0]["data"] == claude_data
    assert wire["sources"][1]["data"] == source_analytics.source_result_wire(codex, diff=True)["data"]


def test_all_source_diff_omits_unavailable_codex_values_from_combined(analytics_entries):
    claude_data = {
        "combined": {
            "cost_usd": {"a": 2.0, "b": 3.0, "delta": 1.0},
            "total_tokens": {"a": 20, "b": 30, "delta": 10},
        },
    }
    codex = source_analytics.SourceResult(
        "codex", "unavailable", None, (source_analytics.QUALIFIED_METADATA_WARNING,),
    )

    wire = source_analytics.all_source_result_wire(
        source_analytics.SourceResult("claude", "ok", claude_data), codex, diff=True,
    )

    assert wire["combined"] == claude_data["combined"]
    assert wire["sources"][1] == {
        "source": "codex",
        "status": "unavailable",
        "data": None,
        "warnings": [{
            "code": "qualified_metadata_unavailable",
            "message": "Codex qualified project metadata is unavailable.",
        }],
    }


@pytest.mark.parametrize(
    ("command_name", "args_data", "diff"),
    [
        (
            "cmd_source_diff",
            {
                "window_a": source_analytics.AnalyticsWindow("A", "range", START, END),
                "window_b": source_analytics.AnalyticsWindow("B", "range", END, END + dt.timedelta(days=1)),
            },
            True,
        ),
        (
            "cmd_source_cache_report",
            {"start": START, "end": END, "group_by": "date"},
            False,
        ),
    ],
)
def test_source_command_returns_stamped_unavailable_when_accounting_fallback_fails(
    cctally_module, command_name, args_data, diff, monkeypatch, capsys,
):
    def fail_both(_args, _start, _end, *, qualified, inclusive_end=False):
        if qualified:
            raise source_commands.QualifiedMetadataUnavailable("metadata unavailable")
        raise RuntimeError("accounting unavailable")

    monkeypatch.setattr(source_commands, "_source_entries", fail_both)
    args = SimpleNamespace(json=True, speed="standard", **args_data)

    assert getattr(source_commands, command_name)(args) == 3
    wire = __import__("json").loads(capsys.readouterr().out)
    assert wire == {
        ("schema_version" if diff else "schemaVersion"): 1,
        "source": "codex",
        "status": "unavailable",
        "data": None,
        "warnings": [{
            "code": "qualified_metadata_unavailable",
            "message": "Codex qualified project metadata is unavailable.",
        }],
    }


def test_project_excluding_diff_keeps_unavailable_envelope_when_accounting_fails(
    monkeypatch, capsys,
):
    """Direct accounting remains a degraded result, not an uncaught error."""
    ns = load_script()
    adapter = ns["_cctally_source_analytics"]
    lib = ns["_lib_source_analytics"]

    def direct_failure(_args, _start, _end, *, qualified, inclusive_end=False):
        assert qualified is False
        raise RuntimeError("accounting unavailable")

    monkeypatch.setattr(adapter, "_source_entries", direct_failure)
    args = SimpleNamespace(
        json=True,
        speed="standard",
        only="models",
        window_a=lib.AnalyticsWindow("A", "range", START, END),
        window_b=lib.AnalyticsWindow(
            "B", "range", END, END + dt.timedelta(days=1),
        ),
    )

    assert adapter.cmd_source_diff(args) == 3
    assert __import__("json").loads(capsys.readouterr().out) == {
        "schema_version": 1,
        "source": "codex",
        "status": "unavailable",
        "data": None,
        "warnings": [{
            "code": "qualified_metadata_unavailable",
            "message": "Codex qualified project metadata is unavailable.",
        }],
    }


@pytest.mark.parametrize(
    ("command_name", "args_data", "diff", "unavailable_key"),
    [
        (
            "cmd_source_diff",
            {
                "window_a": source_analytics.AnalyticsWindow("A", "range", START, END),
                "window_b": source_analytics.AnalyticsWindow("B", "range", END, END + dt.timedelta(days=1)),
            },
            True,
            "projects",
        ),
        (
            "cmd_source_cache_report",
            {"start": START, "end": END, "group_by": "date"},
            False,
            "project-metadata",
        ),
    ],
)
def test_source_command_preserves_partial_accounting_when_only_qualified_metadata_fails(
    cctally_module, analytics_entries, command_name, args_data, diff, unavailable_key, monkeypatch,
    capsys,
):
    def accounting_fallback(_args, _start, _end, *, qualified, inclusive_end=False):
        if qualified:
            raise source_commands.QualifiedMetadataUnavailable("metadata unavailable")
        return analytics_entries

    monkeypatch.setattr(source_commands, "_source_entries", accounting_fallback)
    args = SimpleNamespace(json=True, speed="standard", **args_data)

    assert getattr(source_commands, command_name)(args) == 0
    wire = __import__("json").loads(capsys.readouterr().out)
    assert wire["status"] == "partial"
    sections = wire["data"]["sections"]
    unavailable = next(section for section in sections if section["key"] == unavailable_key)
    assert unavailable == source_analytics.unavailable_section(
        unavailable_key, source_analytics.QUALIFIED_METADATA_WARNING,
    )


# === #845 A18 — the four CLI consumers over an undecodable metadata value ===

#: TEXT holding bytes that are not valid UTF-8, the shape #845 reproduces.
A18_BAD_BYTES = b"/Users/example/work/\xffproject"
A18_ROOT = "a18-root"
A18_ROOT_PATH = "/Users/example/.codex-a18"
A18_HEALTHY_PATH = f"{A18_ROOT_PATH}/sessions/healthy.jsonl"
A18_ALIAS_PATH = f"{A18_ROOT_PATH}/sessions/alias.jsonl"


def _a18_entry(conn, *, path, offset, timestamp, conversation):
    conn.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        "input_tokens, cached_input_tokens, output_tokens, "
        "reasoning_output_tokens, total_tokens, source_root_key, "
        "conversation_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (path, offset, timestamp, "a18-session", "gpt-5", 100, 10, 20, 5, 130,
         A18_ROOT, conversation),
    )


@pytest.fixture
def a18_store(tmp_path, monkeypatch):
    """One healthy project plus an ALIAS-REACHABLE undecodable ``cwd``.

    The undecodable thread is the ``last_native_thread_id`` of a
    ``codex_session_files`` row, so `origin/main`'s whole-table inherited join
    reaches it however old the affected entries are. A direct-only old thread
    would leave the qualified read untouched and the RED arm would pass
    without the fix.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "provider"))
    conn = ns["open_cache_db"]()
    conn.execute(
        "INSERT INTO codex_source_roots (source_root_key, canonical_root_path,"
        " first_seen_utc, last_seen_utc) VALUES (?,?,?,?)",
        (A18_ROOT, A18_ROOT_PATH, "2025-01-01T00:00:00+00:00",
         "2026-06-22T00:00:00+00:00"),
    )
    conn.execute(
        "INSERT INTO codex_conversation_threads "
        "(conversation_key, source_root_key, native_thread_id, root_thread_id,"
        " source_path, cwd, git_json) VALUES (?,?,?,?,?,?,?)",
        ("a18-healthy", A18_ROOT, "a18-healthy-thread", "a18-healthy-thread",
         A18_HEALTHY_PATH, "/Users/example/work/healthy", None),
    )
    conn.execute(
        "INSERT INTO codex_conversation_threads "
        "(conversation_key, source_root_key, native_thread_id, root_thread_id,"
        " source_path, cwd, git_json) VALUES (?,?,?,?,?,?,?)",
        ("a18-bad", A18_ROOT, "a18-bad-thread", "a18-bad-thread",
         A18_ALIAS_PATH, None, None),
    )
    conn.execute(
        "UPDATE codex_conversation_threads SET cwd = CAST(? AS TEXT) "
        "WHERE conversation_key = 'a18-bad'", (A18_BAD_BYTES,),
    )
    conn.execute(
        "INSERT INTO codex_session_files "
        "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
        " source_root_key, last_native_thread_id) VALUES (?,0,0,0,?,?,?)",
        (A18_ALIAS_PATH, "2026-06-22T00:00:00+00:00", A18_ROOT,
         "a18-bad-thread"),
    )
    # One healthy entry in each of the two diff windows, so the unqualified
    # fallback has a real population to compare and the withheld project
    # comparison is a refusal rather than an emptiness.
    _a18_entry(
        conn, path=A18_HEALTHY_PATH, offset=1,
        timestamp="2026-06-16T00:00:00+00:00", conversation="a18-healthy")
    _a18_entry(
        conn, path=A18_HEALTHY_PATH, offset=2,
        timestamp="2026-06-22T12:00:00+00:00", conversation="a18-healthy")
    conn.commit()
    try:
        yield ns, conn
    finally:
        conn.close()


def _a18_seed_affected(conn, *, in_window):
    """Entries on the undecodable thread, inside or outside the read window."""
    _a18_entry(
        conn, path=A18_ALIAS_PATH, offset=3,
        timestamp=(
            "2026-06-17T00:00:00+00:00" if in_window
            else "2024-01-05T00:00:00+00:00"
        ),
        conversation="a18-bad",
    )
    conn.commit()


#: The four consumers, their argument shape, and the section the §4.2 table
#: says each one establishes or withholds when the value is IN window.
_A18_COMMANDS = {
    "cmd_source_project": (
        # `_resolve_source_project_range` reads `range_start`/`range_end`, not
        # `start`/`end`; supplying the wrong pair resolves the current
        # subscription week and the fixture's rows fall outside it.
        {"blocks": (), "range_start": START, "range_end": END, "as_of": END},
        "unavailable", None,
    ),
    "cmd_source_diff": (
        {
            "window_a": source_analytics.AnalyticsWindow(
                "A", "range", START, END),
            "window_b": source_analytics.AnalyticsWindow(
                "B", "range", END, END + dt.timedelta(days=1)),
        },
        "partial", "projects",
    ),
    "cmd_source_range_cost": (
        {"start": START, "end": END, "project": ["project:" + "0" * 24]},
        "unavailable", None,
    ),
    "cmd_source_cache_report": (
        {"start": START, "end": END, "group_by": "date"},
        "partial", "project-metadata",
    ),
}


def _a18_run(command_name, extra, capsys):
    args = SimpleNamespace(
        json=True, speed="standard", offline=True,
        _source_analytics_sync=False, **extra,
    )
    exit_code = getattr(source_commands, command_name)(args)
    return exit_code, __import__("json").loads(capsys.readouterr().out)


@pytest.mark.parametrize("command_name", ["cmd_source_project"])
def test_845_a18_an_out_of_window_undecodable_value_leaves_every_consumer_intact(
    a18_store, command_name, capsys,
):
    """A18's RED arm. An alias-reachable undecodable value outside the read
    window must not withhold any consumer's project section."""
    _ns, conn = a18_store
    _a18_seed_affected(conn, in_window=False)
    extra, _state, _section = _A18_COMMANDS[command_name]
    exit_code, wire = _a18_run(command_name, extra, capsys)
    assert exit_code == 0
    assert wire["status"] in {"ok", "empty"}, wire["status"]
    assert source_analytics.QUALIFIED_METADATA_WARNING.code not in repr(wire)


@pytest.mark.parametrize("command_name", ["cmd_source_project"])
def test_845_a18_an_in_window_undecodable_value_degrades_per_the_table(
    a18_store, command_name, capsys,
):
    """The other half of §4.2's table: the deterministic refusal is the one
    `_parse_timestamp` and the cost operands already produce, so each consumer
    degrades exactly as it degrades for those."""
    _ns, conn = a18_store
    _a18_seed_affected(conn, in_window=True)
    extra, expected_status, unavailable_key = _A18_COMMANDS[command_name]
    # A18 asserts the SECTION STATES, not the exit code: an unavailable
    # provider result is a staged exit by the CLI contract, and the exit code
    # would pass on a consumer that withheld the wrong section.
    _exit_code, wire = _a18_run(command_name, extra, capsys)
    assert wire["status"] == expected_status
    if unavailable_key is None:
        assert wire["data"] is None
        assert wire["warnings"][0]["code"] == (
            source_analytics.QUALIFIED_METADATA_WARNING.code)
    else:
        sections = wire["data"]["sections"]
        withheld = next(
            section for section in sections if section["key"] == unavailable_key)
        assert withheld == source_analytics.unavailable_section(
            unavailable_key, source_analytics.QUALIFIED_METADATA_WARNING,
        )


# ── #1262: a quota report as the first command after an install or update ───

@pytest.fixture
def quota_home(tmp_path, monkeypatch, capsys):
    """One real rollout with a weekly quota window that nothing has read yet.
    ``run`` returns one command's exit code, stdout and stderr; ``update``
    puts a release with one more cache migration on the stored cache and
    returns the version it upgrades to; ``spawned`` names the background
    workers the commands asked for, which the test runs itself or not at all."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path / "data")
    spawned = []
    monkeypatch.setattr(
        ns["_cctally_update"], "_spawn_detached",
        lambda command: spawned.append(command) or True)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CCTALLY_AS_OF", "2026-07-21T12:00:00Z")
    records = conversation_records(3, session_id="s1262")
    for minute, percent in ((10, 40), (20, 42)):
        records.append({
            "timestamp": f"2026-07-20T10:{minute}:00.000Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": {"rate_limits": {
                "limit_id": "codex", "limit_name": "codex",
                "primary": {"used_percent": percent, "window_minutes": 10080,
                            "resets_at": 1785150000}}}}})
    write_rollout(
        tmp_path / "codex" / "sessions" / "2026" / "07" / "20"
        / "rollout-2026-07-20T10-00-00-01a2c000-0000-7000-8000-000000001262.jsonl",
        records)

    def run(*argv):
        capsys.readouterr()
        code = ns["main"](list(argv))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    registry = sys.modules["_cctally_db"]._CACHE_MIGRATIONS
    released = len(registry)

    def update():
        seq = len(registry) + 1
        registry.append(type(registry[-1])(
            seq, f"{seq:03d}_test_1262_update", lambda conn: None))
        return seq

    yield SimpleNamespace(ns=ns, run=run, update=update, spawned=spawned)
    del registry[released:]


def _cache_sql(*statements):
    """Run statements on the stored cache as another process would."""
    import _cctally_core
    conn = sqlite3.connect(_cctally_core.CACHE_DB_PATH)
    try:
        rows = [conn.execute(*statement).fetchall() for statement in statements]
        conn.commit()
        return rows
    finally:
        conn.close()


def _cache_version() -> int:
    return _cache_sql(("PRAGMA user_version",))[0][0][0]


@pytest.mark.parametrize("argv", [
    ("codex", "report"), ("report", "--source", "codex"),
    ("report", "--source", "all"), ("codex", "percent-breakdown"),
    ("codex", "quota", "history", "--no-sync"),
], ids=" ".join)
def test_1262_first_quota_read_after_an_update_upgrades_the_store(quota_home, argv):
    """A user whose first command after an update was one of these got no quota,
    or an error, on every run until another command upgraded the cache."""
    assert quota_home.run("codex", "daily")[0] == 0
    current = quota_home.run(*argv)
    assert current[0] == 0 and "42" in current[1]

    head = quota_home.update()
    assert quota_home.run(*argv)[:2] == current[:2]
    assert _cache_version() == head
    assert quota_home.run(*argv)[:2] == current[:2]


def test_1262_a_report_that_cannot_upgrade_says_so_and_changes_nothing(
        quota_home, monkeypatch):
    """A cache another process keeps busy past the wait stays visible as
    unavailable, with the cause; a cache that is readable anyway is reported."""
    assert quota_home.run("codex", "daily")[0] == 0
    current = quota_home.run("codex", "report")

    def busy():
        raise sqlite3.DatabaseError("cache writer is busy")

    monkeypatch.setitem(quota_home.ns, "open_cache_db", busy)
    assert quota_home.run("codex", "report")[:2] == current[:2]

    head = quota_home.update()
    code, out, err = quota_home.run("codex", "report")
    assert code == 0
    assert "Partial: Codex quota state is unavailable." in out
    assert "cache writer is busy" in err
    assert _cache_version() == head - 1
    code, _out, err = quota_home.run("codex", "quota", "history", "--no-sync")
    assert code == 1 and "cache writer is busy" in err


@pytest.mark.parametrize("argv, code", [
    (("codex", "report"), 0), (("codex", "report", "--detail"), 0),
    (("codex", "project", "--since", "2026-07-20"), 0),
    (("codex", "percent-breakdown"), 3),
    (("codex", "weekly", "--current-window"), 3),
], ids=lambda value: " ".join(value) if isinstance(value, tuple) else "")
def test_1262_withheld_quota_is_named_and_its_recovery_requested(
        quota_home, argv, code):
    """After an update or a cache rebuild, the report said "No data." and the
    project report dropped the quota without a word. Naming the recovery is not
    enough: a user without the Codex hooks waited for one that nobody ran."""
    assert quota_home.run("codex", "daily")[0] == 0
    current = quota_home.run(*argv)
    _cache_sql((
        "INSERT INTO cache_meta (key, value) VALUES (?, ?)",
        ("codex_quota_recovery_obligation",
         '{"armedAt":"2026-07-21T11:00:00Z","reason":"upgrade"}')))
    del quota_home.spawned[:]

    first = quota_home.run(*argv)
    assert first[0] == code
    assert ("Codex quota is withheld while quota recovery is pending."
            in first[1] + first[2])
    assert "No data." not in first[1]
    assert quota_home.spawned == ["_codex-quota-verify"]

    assert quota_home.run("_codex-quota-verify")[0] == 0
    assert quota_home.run(*argv)[:2] == current[:2]


@pytest.mark.parametrize("argv", [
    ("codex", "report"), ("codex", "report", "--sync-current"),
    ("report", "--source", "all"),
], ids=" ".join)
def test_1262_the_first_report_on_a_new_install_reads_the_rollouts(
        quota_home, monkeypatch, argv):
    """`codex report` looked for a stored window before it read any rollout, so
    a user who ran nothing else saw "No data." for ever. While another process
    holds the first ingest, the report does not claim there is no data."""
    with monkeypatch.context() as patch:
        patch.setitem(
            quota_home.ns, "sync_codex_cache",
            lambda _conn, **_kw: quota_home.ns["CodexIngestStats"](lock_contended=True))
        code, out, _err = quota_home.run(*argv)
        assert code == 0 and "Partial: Codex quota state is unavailable." in out

    first = quota_home.run(*argv)
    assert first[0] == 0 and "Quota series: 1" in first[1]
    assert quota_home.run(*argv)[:2] == first[:2]


def test_1262_a_busy_first_ingest_keeps_the_rest_of_the_report(
        quota_home, monkeypatch):
    """A Codex user with no quota window (an API key has none) asking for all
    sources lost the Claude section, with exit 3, whenever the cache was busy."""
    def busy(_conn, **_kw):
        raise sys.modules["_cctally_cache"].CodexCacheBusy("cache.db stayed busy")

    monkeypatch.setitem(quota_home.ns, "sync_codex_cache", busy)
    code, out, err = quota_home.run("report", "--source", "all")
    assert code == 0 and "Claude" in out
    assert "Partial: Codex quota state is unavailable." in out
    assert "stayed busy" in err


# ── #1269: a report on a long quota history ─────────────────────────────────

def _quota_rollout(home, number, model, readings):
    """One session that uses Codex once before each of its ``readings``:
    ``(captured, ((percent, minutes, reset), ...))``, primary window first."""
    session = f"01a2c000-0000-7000-8000-{number:012d}"
    first = readings[0][0]
    records = [
        {"timestamp": first.isoformat(), "type": "session_meta", "payload": {
            "id": session, "session_id": session, "cwd": f"/tmp/p{number % 3}",
            "source": "cli", "thread_source": "user"}},
        {"timestamp": first.isoformat(), "type": "turn_context", "payload": {
            "model": model, "turn_id": f"turn-{number}"}}]
    for turn, (captured, windows) in enumerate(readings, start=1):
        used = 1_000 * turn + number
        records.append({
            "timestamp": captured.isoformat(), "type": "event_msg", "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {
                        "input_tokens": used, "cached_input_tokens": 0,
                        "output_tokens": 10, "reasoning_output_tokens": 0,
                        "total_tokens": used + 10},
                    "total_token_usage": {"total_tokens": 10_000 * turn}},
                "rate_limits": {"limit_id": "codex", "limit_name": None, **{
                    slot: {"used_percent": percent, "window_minutes": minutes,
                           "resets_at": int(reset.timestamp())}
                    for slot, (percent, minutes, reset)
                    in zip(("primary", "secondary"), windows)}}}})
    write_rollout(
        home / "sessions" / f"{first:%Y/%m/%d}"
        / f"rollout-{first:%Y-%m-%dT%H-%M-%S}-{session}.jsonl", records)


@pytest.fixture
def long_history(quota_home, tmp_path, monkeypatch):
    """Eleven weeks in two Codex homes: a weekly window and three 5-hour
    windows a week, a Spark pool that ended seven weeks ago, and an old
    session that still reports the week before. The last week goes on after
    the report's clock, and one of its readings names an account. The user gave
    one older week to another account."""
    homes = [tmp_path / name for name in ("codex-a", "codex-b")]
    monkeypatch.setenv("CODEX_HOME", ",".join(map(str, homes)))
    hours, week = dt.timedelta(hours=1), dt.timedelta(days=7)
    number = 0
    for seat, home in enumerate(homes):
        for age in range(11):
            reset = dt.datetime(2026, 7, 26, 9 + seat, tzinfo=UTC) - age * week
            readings = []
            for block in range(3):
                start = reset - week + (6 + 30 * block) * hours
                readings += [
                    (start + step * hours / 2, (
                        (10.0 * step + age, 300, start + 5 * hours),
                        (9.0 * block + step // 2 * 2 + seat, 10_080, reset)))
                    for step in range(8)]
            number += 1
            _quota_rollout(home, number, "gpt-5", readings)
            number += 1
            _quota_rollout(home, number, "gpt-5", [
                (reset - week + 37.25 * hours, ((90.0, 10_080, reset - week),)),
                (reset - week + 37.75 * hours, ((91.0, 10_080, reset - week),))])
            if age in (7, 10):
                number += 1
                _quota_rollout(home, number, "gpt-5.3-codex-spark", [
                    (reset - week + step * hours, ((4.0 * step, 10_080, reset),))
                    for step in range(1, 5)])
    assert quota_home.run("codex", "daily")[0] == 0
    _cache_sql((
        "UPDATE quota_window_snapshots SET account_key='acct-a' WHERE rowid ="
        " (SELECT MIN(rowid) FROM quota_window_snapshots WHERE window_minutes"
        " = 10080 AND resets_at_utc LIKE '2026-07-26T09%')",), (
        "INSERT INTO codex_window_attributions SELECT 'op-1', 'acct-b',"
        " source_root_key, logical_limit_key, observed_slot, window_minutes,"
        " json_array(resets_at_utc), canonical_resets_at_utc,"
        " '2026-07-20T00:00:00Z', NULL FROM quota_window_snapshots WHERE"
        " window_minutes = 10080 AND resets_at_utc LIKE '2026-07-19T10%'"
        " LIMIT 1",))
    assert quota_home.run("codex", "daily")[0] == 0
    return quota_home


def test_1269_a_bounded_report_equals_one_from_the_complete_history(
        long_history, monkeypatch):
    """Detects a percent, cost, window or `--detail` step that is wrong
    because the smaller read left out a reading that decides it, and a
    `--detail` that resolves the user's account records for every window."""
    quota = sys.modules["_cctally_quota"]
    evidence, resolved = quota._load_codex_window_group_evidence, []
    monkeypatch.setattr(
        quota, "_load_codex_window_group_evidence",
        lambda *args: resolved.append(args) or evidence(*args))

    def answers():
        for argv in (
            ("codex", "report"), ("codex", "report", "--json"),
            ("report", "--source", "codex", "--weeks", "1", "--json"),
            ("codex", "report", "--weeks", "50", "--json"),
            ("codex", "report", "--detail"),
            ("codex", "report", "--detail", "--weeks", "3", "--json"),
            ("codex", "project", "--since", "2026-06-01", "--breakdown", "--json"),
        ):
            resolved.clear()
            code, out, _err = long_history.run(*argv)
            yield argv, code, out, len(resolved)

    bounded = list(answers())
    assert all(code == 0 and count for _argv, code, _out, count in bounded)

    analytics = sys.modules["_cctally_source_analytics"]
    load, reads = analytics.load_codex_quota_observations, []

    def complete(**bounds):
        reads.append(bounds)
        return load()

    monkeypatch.setattr(analytics, "load_codex_quota_observations", complete)
    monkeypatch.setattr(
        analytics, "load_complete_codex_quota_blocks",
        lambda choose, *, at: choose(complete(at=at)))
    for got, expected in zip(bounded, answers(), strict=True):
        assert got == expected
    assert reads and all(reads), "every command must ask for a bounded read"


@pytest.mark.parametrize("damage", [
    "UPDATE quota_window_snapshots SET canonical_resets_at_utc ="
    " '20260726T090000Z' WHERE used_percent < 10"
    " AND resets_at_utc LIKE '2026-07-26T09%'",
    "DROP INDEX idx_qws_codex_anchor_capture",
    "DROP INDEX idx_qws_codex_load_order",
], ids=["unreadable-reset", "no-anchor-index", "no-load-order-index"])
def test_1269_the_detail_of_a_store_the_bound_cannot_read_is_complete(
        long_history, damage):
    """Detects missing `--detail` steps, or a crash, on a store where the
    bounded read of a window is not certain to find all its readings."""
    argv = ("codex", "report", "--detail", "--json")
    intact = long_history.run(*argv)
    _cache_sql((damage,))
    assert long_history.run(*argv)[:2] == intact[:2]


def test_1269_a_report_reads_only_what_it_shows(long_history, monkeypatch):
    """`codex report` took up to 50 s on a year of Codex use: it read every
    stored quota reading, and it looked up the same file again for each call."""
    quota = sys.modules["_cctally_quota"]
    interpret, resolve = quota._interpret_codex_quota_row, pathlib.Path.resolve
    readings, lookups = [], Counter()

    def counted_reading(row, *args, **kwargs):
        readings.append(row["resets_at_utc"])
        return interpret(row, *args, **kwargs)

    def counted_lookup(path, *args, **kwargs):
        if path.suffix == ".jsonl":
            lookups[path] += 1
        return resolve(path, *args, **kwargs)

    price, priced = long_history.ns["_calculate_codex_entry_cost"], []

    def counted_call(*args, **kwargs):
        priced.append(args)
        return price(*args, **kwargs)

    monkeypatch.setattr(quota, "_interpret_codex_quota_row", counted_reading)
    monkeypatch.setattr(pathlib.Path, "resolve", counted_lookup)
    monkeypatch.setitem(
        long_history.ns, "_calculate_codex_entry_cost", counted_call)
    (stored,), = _cache_sql(("SELECT COUNT(*) FROM quota_window_snapshots",))[0]
    (calls,), = _cache_sql(("SELECT COUNT(*) FROM codex_session_entries",))[0]
    for argv in (
        ("codex", "report"), ("codex", "report", "--weeks", "1", "--detail"),
        ("codex", "project", "--since", "2026-06-01"),
    ):
        for seen in (readings, lookups, priced):
            seen.clear()
        assert long_history.run(*argv)[0] == 0
        assert 0 < len(readings) < stored, argv
        assert not lookups or max(lookups.values()) < 8, "24 calls share a file"
        if "--weeks" in argv:
            # The report shows this week and the last Spark week; the calls of
            # the six weeks between them belong to no row.
            assert 0 < len(priced) < calls / 2


class _CountedEntry(source_analytics.QualifiedCodexEntry):
    """An accounting entry that counts how often its time is looked at."""

    looks = 0

    def __getattribute__(self, name):
        if name == "timestamp":
            _CountedEntry.looks += 1
        return super().__getattribute__(name)


@pytest.mark.parametrize("command", ["report", "project"])
def test_1269_many_windows_share_one_pass_over_the_calls(quota_block, command):
    """Every window tested every call, 48 million tests for one report. The
    costs are those of the plain rule: a window holds its start and not its
    reset, and a `--detail` step holds the call at its own reading."""
    minute = dt.timedelta(minutes=1)
    entries = [
        _CountedEntry(
            timestamp=START + step * minute, source_root_key=root,
            conversation_key="c", project_key="project:a", project_label="a",
            model="gpt-5", input_tokens=step, cached_input_tokens=0,
            output_tokens=1, reasoning_output_tokens=0, total_tokens=step + 1,
            cost_usd=0.1 * step + 0.07)
        for step in range(360) for root in ("root-a", "root-b")]
    entries.reverse()
    blocks = []
    for number in range(60):
        start = START + 5 * number * minute
        readings = tuple(
            replace(quota_block.observations[0], captured_at=start + at * minute,
                    used_percent=float(percent), line_offset=int(at))
            for at, percent in ((0, 1), (4, 3), (4.5, 3), (9, 4), (30, 6)))
        blocks.append(replace(
            quota_block, nominal_start_at=start, resets_at=start + 20 * minute,
            observations=readings, current_percent=6.0))

    def cost(after, until):
        return math.fsum(0.1 * step + 0.07 for step in range(360)
                         if after(step) and until(step))

    _CountedEntry.looks = 0
    if command == "project":
        result = source_analytics.build_codex_project_result(
            entries, range_start=START, range_end=END, blocks=blocks, as_of=END)
        rows = [project for project in result.data.projects
                if project.quota_attributions][0].quota_attributions
        shown = [row.cost_per_percent for row in rows]
    else:
        result = source_analytics.build_codex_report_result(
            entries, blocks, as_of=END, include_detail=True)
        rows = result.data.series[0].rows
        shown = [row.cost_per_percent for row in rows]
        for number, row in enumerate(rows):
            at = 5 * number
            steps = [cost(lambda s: s > at, lambda s: s <= at + 4),
                     cost(lambda s: s > at + 4, lambda s: s <= at + 9),
                     cost(lambda s: s > at + 9, lambda s: s < at + 20)]
            assert [(step.percent_threshold, step.marginal_cost_usd)
                    for step in row.detail] == [
                (2, steps[0]), (3, 0.0), (4, steps[1]), (5, steps[2]), (6, 0.0)]
    assert shown == [
        cost(lambda s: s >= 5 * number, lambda s: s < 5 * number + 20) / 6.0
        for number in range(60)]
    assert _CountedEntry.looks < 20 * len(entries)
