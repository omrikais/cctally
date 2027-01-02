"""Regression: the dashboard Sessions panel keeps its transcript-derived titles.

#320 (commit cdd5450a) moved the transcript tables out of ``cache.db`` and, with
them, dropped the title attach from ``_tui_build_sessions``. Every
``TuiSessionRow.title`` became ``None``; ``snapshot_to_envelope`` emits the
``title`` key only for a non-None title, so the Session column of the Recent
Sessions card rendered its em-dash fallback for every row.

The restore preserves what #320 actually protected — core accounting must never
BLOCK on the transcript store — rather than the feature it dropped:

* ``read_session_titles_bounded`` waits 50ms at most, never opens the writer of
  the store, and returns ``{}`` on any failure — missing store, locked store.
* It reads only what was derived: the stored title of a conversation, or the
  title that Claude Code gave it — never the messages (#302).
* It runs on the DASHBOARD build only. The terminal TUI has no title consumer,
  so its rows stay title-free and the #320 invariant
  (``test_core_sessions_panel_never_opens_conversation_store``) holds verbatim.
"""

from __future__ import annotations

import datetime as dt
import pathlib
import sqlite3
import sys
import time

import pytest

from _transcript_store import store_in
from conftest import load_script, redirect_paths

_BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"
if str(_BIN) not in sys.path:
    sys.path.insert(0, str(_BIN))

import _lib_conversation_query as cq          # noqa: E402

NOW = dt.datetime(2026, 7, 21, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def _pin_tz_etc_utc(monkeypatch):
    monkeypatch.setenv("TZ", "Etc/UTC")
    import time as _time
    _time.tzset()


def _seed_titles_on_disk(ns, monkeypatch, tmp_path, titles):
    """One conversation per session, whose first prompt is its title."""
    store = store_in(ns, monkeypatch, tmp_path)
    for sid, title in titles.items():
        store.message(session_id=sid, uuid=f"{sid}-u", entry_type="human",
                      source_path=f"{sid}.jsonl", text=title,
                      timestamp_utc="2026-07-20T00:00:00Z")
    return store.publish()


def _index_file():
    import _lib_transcript_store
    ref = _lib_transcript_store.serving_index("claude")
    return ref and ref.path


def _seed_core_session(ns, session_id):
    """One accounting session in cache.db — the Sessions panel's own store."""
    cache = ns["open_cache_db"]()
    try:
        cache.execute(
            "INSERT INTO session_files "
            "(path,size_bytes,mtime_ns,last_byte_offset,last_ingested_at,"
            "session_id,project_path) VALUES (?,100,1,100,"
            "'2026-07-20T00:00:00+00:00',?,'/project')",
            (f"{session_id}.jsonl", session_id),
        )
        cache.execute(
            "INSERT INTO session_entries "
            "(source_path,line_offset,timestamp_utc,model,input_tokens,"
            "output_tokens) VALUES (?,0,'2026-07-20T00:00:00+00:00',"
            "'claude-opus-4-7',10,5)",
            (f"{session_id}.jsonl",),
        )
        cache.commit()
    finally:
        cache.close()


# ---------------------------------------------------------------- kernel ----

def test_indexed_titles_prefer_the_ai_title_over_the_first_prompt(
        tmp_path, monkeypatch):
    """AI title (truthy) wins; the title derived from the first prompt fills
    the rest."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    store = _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "s-ai": "first prompt text", "s-prompt": "prompt only"})
    store.title("s-ai", "AI Title", "s-ai.jsonl")
    store.message(session_id="s-blank", uuid="b", source_path="b.jsonl",
                  entry_type="assistant", model="claude-opus-4-7", text="hi",
                  timestamp_utc="2026-07-20T00:00:00Z")
    try:
        assert cq.session_titles_indexed_map(
            store.reader, ["s-ai", "s-prompt", "s-blank", "s-missing"]) == {
                "s-ai": "AI Title", "s-prompt": "prompt only"}
    finally:
        store.close()


def test_indexed_titles_tolerate_a_bare_database():
    """Pre-migration / rebuilding store: absent tables degrade to {}, never
    raise."""
    bare = sqlite3.connect(":memory:")

    assert cq.session_titles_indexed_map(bare, ["s-1"]) == {}
    assert cq.session_titles_indexed_map(bare, []) == {}


# ---------------------------------------------------------- bounded read ----

def test_bounded_reader_never_uses_the_heavyweight_opener(tmp_path, monkeypatch):
    """It reads the index, but NOT through an opener that may write it."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "s-1": "Fix the flaky test"})
    cache_mod = ns["_load_sibling"]("_cctally_cache")

    import _lib_transcript_store
    real = _lib_transcript_store.connect

    def reading(path, mode, *args):
        assert mode == "ro", "bounded title read opened the index for writing"
        return real(path, mode, *args)

    monkeypatch.setattr(_lib_transcript_store, "connect", reading)

    assert cache_mod.read_session_titles_bounded(["s-1"]) == {
        "s-1": "Fix the flaky test"}


def test_bounded_reader_returns_empty_when_the_store_is_missing(
    tmp_path, monkeypatch,
):
    """A transcript store that was never built (or was deleted for a rebuild)
    degrades to no titles — it must not create the file either."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    cache_mod = ns["_load_sibling"]("_cctally_cache")
    assert _index_file() is None

    assert cache_mod.read_session_titles_bounded(["s-1"]) == {}
    assert _index_file() is None


def test_bounded_reader_does_not_block_on_an_exclusively_locked_store(
    tmp_path, monkeypatch,
):
    """A store held under ``locking_mode=EXCLUSIVE`` (rebuild / vacuum) must
    fail fast, not stall the sync tick behind the busy timeout."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "s-1": "Fix the flaky test"})
    cache_mod = ns["_load_sibling"]("_cctally_cache")

    # This process still keeps the index open for its checkpoints; whoever
    # needs the file for itself asks it to let go first.
    ns["_load_sibling"]("_lib_wal_checkpoint").release(_index_file())
    holder = sqlite3.connect(str(_index_file()))
    try:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("CREATE TABLE held(x)")
        started = time.monotonic()
        locked_out = cache_mod.read_session_titles_bounded(["s-1"])
        elapsed = time.monotonic() - started
    finally:
        holder.rollback()
        holder.execute("PRAGMA locking_mode=NORMAL")
        holder.execute("SELECT 1").fetchone()
        holder.close()

    assert locked_out == {}
    assert elapsed < 2.0, f"blocked {elapsed:.2f}s on a locked transcript store"
    # Non-vacuous: the very same call succeeds once the lock is released.
    assert cache_mod.read_session_titles_bounded(["s-1"]) == {
        "s-1": "Fix the flaky test"}


def test_bounded_reader_tolerates_a_prune_but_not_a_replacement(
    tmp_path, monkeypatch,
):
    """The reader-side half of the maintenance-flock contract.

    The transcript retention prune holds this flock SHARED for its pass (it is a
    writer, not a family replacement), and a prune of a large store runs for
    minutes — so a reader that declined a SHARED hold would blank every session
    title for that whole window. The paths readers genuinely must not race —
    quarantine / recovery family replacement — take the flock EXCLUSIVE, and
    that is what still turns the reader away.

    Sibling coverage on the writer side lives in
    ``tests/test_conversation_retention.py``; each half fails independently if
    the other end of the contract moves.
    """
    import fcntl
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "s-1": "Fix the flaky test"})
    cache_mod = ns["_load_sibling"]("_cctally_cache")
    lock_path = ns["_cctally_core"].CONVERSATIONS_LOCK_MAINTENANCE_PATH

    held = open(lock_path, "w")
    try:
        fcntl.flock(held, fcntl.LOCK_SH)          # a prune is running
        assert cache_mod.read_session_titles_bounded(["s-1"]) == {
            "s-1": "Fix the flaky test"
        }
        fcntl.flock(held, fcntl.LOCK_EX)          # a replacement is running
        assert cache_mod.read_session_titles_bounded(["s-1"]) == {}
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()

    # Non-vacuous: the same call succeeds again once nothing holds the flock.
    assert cache_mod.read_session_titles_bounded(["s-1"]) == {
        "s-1": "Fix the flaky test"
    }


# ------------------------------------------------------------ regression ----

def test_dashboard_sessions_build_attaches_titles(tmp_path, monkeypatch):
    """THE regression: the dashboard's Sessions rows carry their titles again,
    while the core/TUI build stays title-free (#320 invariant)."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_core_session(ns, "session-core")
    _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "session-core": "Fix the flaky test"})

    dashboard_rows = ns["_tui_build_sessions"](
        NOW, skip_sync=True, use_session_cache=False, with_titles=True,
    )
    core_rows = ns["_tui_build_sessions"](
        NOW, skip_sync=True, use_session_cache=False,
    )

    assert [r.session_id for r in dashboard_rows] == ["session-core"]
    assert dashboard_rows[0].title == "Fix the flaky test"
    assert core_rows[0].title is None


def test_dashboard_sessions_build_degrades_when_the_store_is_unavailable(
    tmp_path, monkeypatch,
):
    """No transcript store: the panel still renders its rows, untitled."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_core_session(ns, "session-core")

    rows = ns["_tui_build_sessions"](
        NOW, skip_sync=True, use_session_cache=False, with_titles=True,
    )

    assert [r.session_id for r in rows] == ["session-core"]
    assert rows[0].title is None


def _built_snapshot(ns):
    """One real dashboard build over the seeded tmp env."""
    ns["_load_sibling"]("_lib_snapshot_cache").reset_session_cache_state()
    ns["_load_update_state"] = lambda: None
    ns["_load_update_suppress"] = lambda: {
        "skipped_versions": [], "remind_after": None}
    return ns["_tui_build_snapshot"](
        now_utc=NOW, skip_sync=True, precompute_envelope=True,
        runtime_bind="127.0.0.1",
    )


def _claude_source_row_lists(env):
    """The SOURCE-scoped Claude session row lists the All tab reads.

    #583 S3 §4: there is now exactly ONE. `sources.all.data.providers`
    publishes null for both members, so the All tab reads the physical
    `sources.claude` entry — which was always the same list object the mirror
    exposed. The mirror is asserted null here so this helper cannot go vacuous
    by silently losing a list it was supposed to return.
    """
    sources = env.get("sources") or {}
    claude = ((sources.get("claude") or {}).get("data") or {})
    assert (((sources.get("all") or {}).get("data") or {})
            .get("providers")) == {"claude": None, "codex": None}
    return [((claude.get("sessions") or {}).get("rows") or [])]


def test_source_row_collectors_ignore_the_retired_all_provider_mirror():
    """Schema 10 keeps the All-provider members null for compatibility.

    If malformed or stale data populates either retired member, the request-
    local transcript overlay must still touch only the physical source domain
    the current client reads.
    """
    load_script()
    envelope_module = sys.modules["_cctally_dashboard_envelope"]
    claude_physical = [{"key": "session:claude-physical"}]
    claude_mirror = [{"key": "session:claude-mirror"}]
    codex_physical = [{"key": "session:codex-physical"}]
    codex_account = [{"key": "session:codex-account"}]
    codex_mirror = [{"key": "session:codex-mirror"}]
    env = {
        "sources": {
            "claude": {"data": {"sessions": {"rows": claude_physical}}},
            "codex": {"data": {
                "sessions": {"rows": codex_physical},
                "account_scopes": {
                    "account-a": {"sessions": {"rows": codex_account}},
                },
            }},
            "all": {"data": {"providers": {
                "claude": {"sessions": {"rows": claude_mirror}},
                "codex": {"sessions": {"rows": codex_mirror}},
            }}},
        },
    }

    assert envelope_module._claude_source_session_rows(env) == [claude_physical]
    assert envelope_module._codex_source_session_rows(env) == [
        codex_physical,
        codex_account,
    ]


def test_envelope_carries_the_session_title_end_to_end(tmp_path, monkeypatch):
    """The whole chain the regression broke: cache.db + the transcript index ->
    ``_tui_build_snapshot`` (dashboard build) -> envelope ``sessions.rows``."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_core_session(ns, "session-core")
    _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "session-core": "Fix the flaky test"})

    snap = _built_snapshot(ns)
    env = ns["snapshot_to_envelope"](
        snap, now_utc=NOW, monotonic_now=None, transcripts_visible=True,
    )

    rows = env["sessions"]["rows"]
    assert [r["session_id"] for r in rows] == ["session-core"]
    assert rows[0]["title"] == "Fix the flaky test"


def test_source_scoped_claude_rows_carry_the_title_behind_the_same_gate(
    tmp_path, monkeypatch,
):
    """The All tab reads the SOURCE-scoped Claude rows, not the legacy block
    (``dashboard/web/src/lib/sourceRows.ts``), so they need the title too — and
    strictly behind the same per-request gate."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_core_session(ns, "session-core")
    _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "session-core": "Fix the flaky test"})

    snap = _built_snapshot(ns)
    open_env = ns["snapshot_to_envelope"](
        snap, now_utc=NOW, monotonic_now=None, transcripts_visible=True,
    )
    closed_env = ns["snapshot_to_envelope"](
        snap, now_utc=NOW, monotonic_now=None, transcripts_visible=False,
    )

    open_lists = _claude_source_row_lists(open_env)
    assert open_lists and all(rows for rows in open_lists), (
        "expected the source row list to be populated")
    for rows in open_lists:
        assert [r.get("title") for r in rows] == ["Fix the flaky test"]
    # Same snapshot, gate closed -> the key is absent everywhere, exactly as the
    # legacy block behaves.
    for rows in _claude_source_row_lists(closed_env):
        assert all("title" not in r for r in rows)
    assert all("title" not in r for r in closed_env["sessions"]["rows"])


def test_published_source_bundle_never_stores_transcript_titles(
    tmp_path, monkeypatch,
):
    """The bundle is built ONCE on the sync thread and shared by every SSE
    client, so it must not carry gate-dependent content: the title is injected
    per request, never published. This is what makes the overlay fail closed."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_core_session(ns, "session-core")
    _seed_titles_on_disk(ns, monkeypatch, tmp_path, {
        "session-core": "Fix the flaky test"})

    snap = _built_snapshot(ns)
    # Non-vacuous: the snapshot DID resolve a title for this session.
    assert [s.title for s in snap.sessions] == ["Fix the flaky test"]

    bundle = snap.source_bundle
    published = bundle.sources["claude"].data["sessions"]["rows"]
    assert published and all("title" not in row for row in published)
