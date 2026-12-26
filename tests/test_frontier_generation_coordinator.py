"""One evidence generation across registered consumers (#769 S6, #716 Task A).

`DashboardIngestFrontier` and `ConversationSyncFrontier` each held their own
`_states` and their own byte cursor into one shared ticket ledger, and nothing
tied the two together. Two consumers could therefore rest on different bodies
of evidence while both reported themselves caught up, and neither one could
say whether the other had consumed the walk it was trusting.

A coordinator now issues ONE evidence generation per provider. Each consumer
keeps its own acknowledgement cursor — they plan and commit independently and
must be able to sit at different points — but a generation retires only after
every REGISTERED consumer has acknowledged it, and a new exhaustive walk joins
the live generation rather than replacing it.

Registration is explicit rather than assumed. The standalone TUI constructs
only an accounting frontier, so a coordinator that waited unconditionally for
a conversation acknowledgement would never retire a generation there at all.

The configured root set joins the certificate identity for a separate reason:
the saved state carries directory identities but not the normalized root set,
and plan-time roots are used only to validate targets, so adding or removing a
configured root with no filesystem change anywhere left an old certificate
looking caught up.
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sqlite3
import sys
import threading

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN_DIR = REPO_ROOT / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import _lib_ingest_frontier as frontier  # noqa: E402


def _simulate_restart(app_dir) -> None:
    """Forget the coordinator for this data directory.

    A process restart is exactly this: the in-process generation is gone and
    the two stores' stamps are all that remain.  The module global is reached
    directly rather than through a production reset function, because #769
    S6's constraints forbid a production test hook — `tests/conftest.py`
    substitutes this dict for the duration of every test, so removing one key
    from it touches nothing outside this test.
    """
    frontier._FRONTIER_GENERATIONS.pop(str(pathlib.Path(app_dir)), None)


# ── the coordinator, on its own ────────────────────────────────────────────

@pytest.fixture
def coordinator(tmp_path):
    return frontier.FrontierGenerations(tmp_path / "app")


def test_one_registered_consumer_retires_its_own_generation(coordinator):
    """The standalone TUI's shape: accounting registers, conversations never."""
    first = coordinator.issue("codex", "accounting")
    assert not coordinator.retired("codex", first)
    coordinator.acknowledge("codex", "accounting", first)
    assert coordinator.retired("codex", first)


def test_a_generation_waits_for_every_registered_consumer(coordinator):
    first = coordinator.issue("codex", "accounting")
    joined = coordinator.issue("codex", "conversation")
    assert joined == first, "a second consumer joins the live generation"
    coordinator.acknowledge("codex", "accounting", first)
    assert not coordinator.retired("codex", first)
    coordinator.acknowledge("codex", "conversation", first)
    assert coordinator.retired("codex", first)


def test_a_new_walk_joins_a_live_generation_rather_than_replacing_it(
    coordinator,
):
    """Two consumers must converge, or the shared claim means nothing."""
    first = coordinator.issue("codex", "accounting")
    coordinator.issue("codex", "conversation")
    assert coordinator.issue("codex", "accounting") == first


def test_a_retired_generation_is_replaced_by_the_next_walk(coordinator):
    first = coordinator.issue("codex", "accounting")
    coordinator.acknowledge("codex", "accounting", first)
    assert coordinator.issue("codex", "accounting") != first


def test_providers_carry_independent_generations(coordinator):
    assert coordinator.issue("codex", "accounting") != coordinator.issue(
        "claude", "accounting")


def test_dropping_a_consumer_lets_the_generation_retire(coordinator):
    """`drop_provider` after a prune must not strand every later generation."""
    first = coordinator.issue("codex", "accounting")
    coordinator.issue("codex", "conversation")
    coordinator.acknowledge("codex", "accounting", first)
    assert not coordinator.retired("codex", first)
    coordinator.drop("codex", "conversation")
    assert coordinator.retired("codex", first)


def test_plan_acknowledge_and_drop_are_thread_safe(coordinator):
    """Two dashboard threads reach one coordinator; neither may corrupt it."""
    errors: list[BaseException] = []

    def worker(consumer):
        try:
            for _ in range(200):
                token = coordinator.issue("codex", consumer)
                coordinator.acknowledge("codex", consumer, token)
                coordinator.retired("codex", token)
        except BaseException as exc:  # noqa: BLE001 — reported, not swallowed
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(name,))
        for name in ("accounting", "conversation")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


# ── the frontiers share it ─────────────────────────────────────────────────

def _cache_store(path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE session_files (path TEXT);"
        "CREATE TABLE codex_session_files ("
        "  path TEXT PRIMARY KEY, size_bytes INTEGER, mtime_ns INTEGER,"
        "  last_byte_offset INTEGER, last_ingested_at TEXT,"
        "  ingest_complete INTEGER NOT NULL DEFAULT 1,"
        "  device_id INTEGER, inode INTEGER);"
        "INSERT INTO cache_meta VALUES "
        "('dashboard_codex_full_walk_complete','1');"
    )
    conn.commit()
    return conn


def _conversation_store(path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE conversation_source_files (path TEXT);"
        "CREATE TABLE codex_conversation_source_files ("
        "  path TEXT PRIMARY KEY, size_bytes INTEGER, mtime_ns INTEGER,"
        "  last_byte_offset INTEGER, last_ingested_at TEXT,"
        "  device_id INTEGER, inode INTEGER);"
    )
    conn.commit()
    return conn


@pytest.fixture
def pair(tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "rollout.jsonl").write_text('{"a":1}\n', encoding="utf-8")
    cache = _cache_store(tmp_path / "cache.db")
    conversations = _conversation_store(tmp_path / "conversations.db")
    accounting = frontier.DashboardIngestFrontier(app_dir)
    transcripts = frontier.ConversationSyncFrontier(app_dir)
    yield accounting, transcripts, cache, conversations, (sessions,)
    cache.close()
    conversations.close()


def test_both_frontiers_seed_onto_one_generation(pair):
    accounting, transcripts, cache, conversations, roots = pair
    assert accounting.seed_provider("codex", cache, roots=roots), (
        accounting.last_seed_failure)
    assert transcripts.seed_provider("codex", conversations, roots=roots), (
        transcripts.last_seed_failure)
    assert accounting.evidence_generation("codex") is not None
    assert (
        accounting.evidence_generation("codex")
        == transcripts.evidence_generation("codex")
    )


def test_an_accounting_only_process_still_retires_its_generation(pair):
    """No conversation frontier ever seeds, so none is registered."""
    accounting, _transcripts, cache, _conversations, roots = pair
    assert accounting.seed_provider("codex", cache, roots=roots)
    token = accounting.evidence_generation("codex")
    plan = accounting.plan_provider("codex", cache, roots=roots)
    accounting.commit_provider(plan, cache, roots=roots)
    assert accounting.generation_retired("codex", token)


def test_a_conversation_frontier_that_seeded_holds_the_generation_open(pair):
    accounting, transcripts, cache, conversations, roots = pair
    assert accounting.seed_provider("codex", cache, roots=roots)
    assert transcripts.seed_provider("codex", conversations, roots=roots)
    token = accounting.evidence_generation("codex")
    plan = accounting.plan_provider("codex", cache, roots=roots)
    accounting.commit_provider(plan, cache, roots=roots)
    assert not accounting.generation_retired("codex", token)
    conversation_plan = transcripts.plan_provider(
        "codex", conversations, roots=roots)
    transcripts.commit_provider(conversation_plan, conversations, roots=roots)
    assert accounting.generation_retired("codex", token)


def test_drop_provider_after_a_prune_still_works(pair):
    accounting, transcripts, cache, conversations, roots = pair
    assert accounting.seed_provider("codex", cache, roots=roots)
    assert transcripts.seed_provider("codex", conversations, roots=roots)
    token = accounting.evidence_generation("codex")
    plan = accounting.plan_provider("codex", cache, roots=roots)
    accounting.commit_provider(plan, cache, roots=roots)
    assert transcripts.drop_provider("codex") is True
    assert transcripts.plan_provider(
        "codex", conversations, roots=roots).mode == "full"
    assert accounting.generation_retired("codex", token), (
        "a dropped consumer must stop holding every later generation open")


def test_a_directly_constructed_accounting_frontier_still_works(tmp_path):
    """The benchmarks build one of these with no coordinator in sight."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    cache = _cache_store(tmp_path / "cache.db")
    try:
        state = frontier.DashboardIngestFrontier(app_dir)
        assert state.seed_provider("codex", cache, roots=(sessions,)), (
            state.last_seed_failure)
        assert state.plan_provider(
            "codex", cache, roots=(sessions,)).mode == "caught_up"
    finally:
        cache.close()


# ── the durable stamp ──────────────────────────────────────────────────────

def test_each_store_stamps_the_generation_it_acknowledged(pair):
    accounting, transcripts, cache, conversations, roots = pair
    assert accounting.seed_provider("codex", cache, roots=roots)
    assert transcripts.seed_provider("codex", conversations, roots=roots)
    token = accounting.evidence_generation("codex")
    for conn in (cache, conversations):
        stored = conn.execute(
            "SELECT value FROM cache_meta WHERE key=?",
            (frontier.frontier_generation_meta_key("codex"),)).fetchone()
        assert stored is not None, "no store stamped its generation"
        assert stored[0] == token


def test_a_reseed_into_the_stamped_generation_rewrites_nothing(pair):
    """Detects: a seed that joins the generation its store already carries
    rewriting the identical stamp (#862 I8i: a full-size idle dashboard
    committed the same `dashboard_frontier_generation_*` value to cache.db
    three times per provider per certificate cycle, each commit moving the
    store's write identity that every identity-keyed reuse depends on)."""
    accounting, transcripts, cache, conversations, roots = pair
    assert accounting.seed_provider("codex", cache, roots=roots)
    token = accounting.evidence_generation("codex")
    statements = []
    cache.set_trace_callback(statements.append)
    try:
        assert accounting.seed_provider("codex", cache, roots=roots)
    finally:
        cache.set_trace_callback(None)
    # Precondition: the second seed joined the same live generation.
    assert accounting.evidence_generation("codex") == token
    key = frontier.frontier_generation_meta_key("codex")
    assert not [s for s in statements if key in s and s.lstrip().upper()
                .startswith(("INSERT", "UPDATE", "REPLACE"))], statements
    assert cache.execute("SELECT value FROM cache_meta WHERE key=?",
                         (key,)).fetchone()[0] == token


def test_a_restart_that_finds_disagreeing_stamps_fails_closed(tmp_path):
    """Two stores describing different walks cannot both be trusted."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    cache = _cache_store(tmp_path / "cache.db")
    conversations = _conversation_store(tmp_path / "conversations.db")
    try:
        accounting = frontier.DashboardIngestFrontier(app_dir)
        transcripts = frontier.ConversationSyncFrontier(app_dir)
        assert accounting.seed_provider("codex", cache, roots=(sessions,))
        assert transcripts.seed_provider(
            "codex", conversations, roots=(sessions,))

        # A restart: fresh objects, fresh coordinator, the two stores' stamps
        # deliberately disagreeing about which walk they rest on.
        conversations.execute(
            "UPDATE cache_meta SET value='a-different-walk' WHERE key=?",
            (frontier.frontier_generation_meta_key("codex"),))
        conversations.commit()
        _simulate_restart(app_dir)

        restarted_accounting = frontier.DashboardIngestFrontier(app_dir)
        restarted_transcripts = frontier.ConversationSyncFrontier(app_dir)
        assert restarted_accounting.seed_provider(
            "codex", cache, roots=(sessions,))
        assert not restarted_transcripts.seed_provider(
            "codex", conversations, roots=(sessions,))
        assert restarted_transcripts.last_seed_failure["codex"] == (
            "generation_disagreement")
    finally:
        cache.close()
        conversations.close()


def test_a_disagreeing_restart_repairs_itself_on_the_next_walk(tmp_path):
    """Fail closed ONCE, not forever.

    The two stores disagreeing is not a rare corruption: a generation retires
    when every registered consumer acknowledges it, the next walk mints a new
    one, and only the store of the consumer that walked is stamped with it —
    so two consumers whose walks land in different rounds leave two different
    stamps behind as an ordinary outcome. Measured on the sealed #786 current
    corpus, both providers' stamps differed after one ordinary dashboard run.

    A refusal that never lifts turns that into a permanent full walk on EVERY
    tick, which is worse than the disagreement it is protecting against and is
    the exact cost the whole frontier exists to avoid. The refusal is therefore
    one-shot: this consumer walks exhaustively once, and that walk stamps its
    store, which is what makes the two agree again.
    """
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    cache = _cache_store(tmp_path / "cache.db")
    conversations = _conversation_store(tmp_path / "conversations.db")
    key = frontier.frontier_generation_meta_key("codex")
    try:
        accounting = frontier.DashboardIngestFrontier(app_dir)
        transcripts = frontier.ConversationSyncFrontier(app_dir)
        assert accounting.seed_provider("codex", cache, roots=(sessions,))
        assert transcripts.seed_provider(
            "codex", conversations, roots=(sessions,))
        conversations.execute(
            "UPDATE cache_meta SET value='a-different-walk' WHERE key=?",
            (key,))
        conversations.commit()
        _simulate_restart(app_dir)

        restarted_accounting = frontier.DashboardIngestFrontier(app_dir)
        restarted_transcripts = frontier.ConversationSyncFrontier(app_dir)
        assert restarted_accounting.seed_provider(
            "codex", cache, roots=(sessions,))
        assert not restarted_transcripts.seed_provider(
            "codex", conversations, roots=(sessions,))

        # The recovery walk this refusal forced now commits, and its seed is
        # the thing that repairs the stamp.
        assert restarted_transcripts.seed_provider(
            "codex", conversations, roots=(sessions,)), (
            restarted_transcripts.last_seed_failure)
        stamps = {
            conn.execute("SELECT value FROM cache_meta WHERE key=?",
                         (key,)).fetchone()[0]
            for conn in (cache, conversations)
        }
        assert len(stamps) == 1, (
            "the recovery walk left the two stores still disagreeing, so the "
            "next restart refuses again and every tick walks the whole estate")
        assert restarted_accounting.seed_provider(
            "codex", cache, roots=(sessions,)), (
            restarted_accounting.last_seed_failure)
    finally:
        cache.close()
        conversations.close()


def test_the_repair_survives_the_peer_retiring_the_generation(tmp_path):
    """The refusal registers the consumer, so the peer cannot retire past it.

    `test_a_disagreeing_restart_repairs_itself_on_the_next_walk` above passes
    for a reason narrower than the guarantee it asserts: its restarted
    accounting consumer never commits a clean plan, so nothing retires between
    the refusal and the second seed. Let the peer commit one, and — unless the
    refusal itself registers this consumer — the accounting consumer is the
    only registered one, the generation retires, and the second seed MINTS a
    fresh generation and stamps this store with it, leaving the two stores
    still disagreeing and the next restart refusing again.
    """
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    cache = _cache_store(tmp_path / "cache.db")
    conversations = _conversation_store(tmp_path / "conversations.db")
    key = frontier.frontier_generation_meta_key("codex")
    try:
        accounting = frontier.DashboardIngestFrontier(app_dir)
        transcripts = frontier.ConversationSyncFrontier(app_dir)
        assert accounting.seed_provider("codex", cache, roots=(sessions,))
        assert transcripts.seed_provider(
            "codex", conversations, roots=(sessions,))
        conversations.execute(
            "UPDATE cache_meta SET value='a-different-walk' WHERE key=?",
            (key,))
        conversations.commit()
        _simulate_restart(app_dir)

        restarted_accounting = frontier.DashboardIngestFrontier(app_dir)
        restarted_transcripts = frontier.ConversationSyncFrontier(app_dir)
        assert restarted_accounting.seed_provider(
            "codex", cache, roots=(sessions,))
        assert not restarted_transcripts.seed_provider(
            "codex", conversations, roots=(sessions,))
        minted = restarted_accounting.evidence_generation("codex")

        # The peer commits a clean plan. That is its acknowledgement, and it
        # is the ordinary next thing a running dashboard does.
        plan = restarted_accounting.plan_provider(
            "codex", cache, roots=(sessions,))
        assert plan.mode == "caught_up", plan.reason
        restarted_accounting.commit_provider(plan, cache, roots=(sessions,))
        assert not restarted_accounting.generation_retired("codex", minted), (
            "the refused consumer is unregistered, so its peer retired the "
            "generation on its own")

        assert restarted_transcripts.seed_provider(
            "codex", conversations, roots=(sessions,)), (
            restarted_transcripts.last_seed_failure)
        stamps = {
            conn.execute("SELECT value FROM cache_meta WHERE key=?",
                         (key,)).fetchone()[0]
            for conn in (cache, conversations)
        }
        assert stamps == {minted}, (
            "the recovery walk minted a NEW generation instead of joining the "
            "live one, so the two stores still disagree")
    finally:
        cache.close()
        conversations.close()


# ── root membership is part of the certificate ─────────────────────────────

def test_adding_a_configured_root_forces_recovery(pair, tmp_path):
    accounting, _transcripts, cache, _conversations, roots = pair
    assert accounting.seed_provider("codex", cache, roots=roots)
    extra = tmp_path / "second-sessions"
    extra.mkdir()
    plan = accounting.plan_provider("codex", cache, roots=(*roots, extra))
    assert (plan.mode, plan.reason) == ("full", "root_membership_changed")


def test_removing_a_configured_root_forces_recovery(pair, tmp_path):
    accounting, _transcripts, cache, _conversations, roots = pair
    extra = tmp_path / "second-sessions"
    extra.mkdir()
    assert accounting.seed_provider("codex", cache, roots=(*roots, extra))
    plan = accounting.plan_provider("codex", cache, roots=roots)
    assert (plan.mode, plan.reason) == ("full", "root_membership_changed")


def test_reordering_the_same_roots_is_not_a_change(pair, tmp_path):
    """Membership, not order. A reordered `$CODEX_HOME` changes nothing."""
    accounting, _transcripts, cache, _conversations, roots = pair
    extra = tmp_path / "second-sessions"
    extra.mkdir()
    assert accounting.seed_provider("codex", cache, roots=(*roots, extra))
    plan = accounting.plan_provider("codex", cache, roots=(extra, *roots))
    assert plan.mode == "caught_up", plan.reason


def test_the_conversation_frontier_checks_root_membership_too(pair, tmp_path):
    _accounting, transcripts, _cache, conversations, roots = pair
    assert transcripts.seed_provider("codex", conversations, roots=roots)
    extra = tmp_path / "second-sessions"
    extra.mkdir()
    plan = transcripts.plan_provider(
        "codex", conversations, roots=(*roots, extra))
    assert (plan.mode, plan.reason) == ("full", "root_membership_changed")


# ── the two Codex walks are kept apart (#1218) ──────────────────────────────

class _Loops:
    """Both consumers' loop passes over one fake clock and real stores.

    A pass asks the real planner, does what its owner loop does with the plan
    (a full walk takes ``walk_s``), then seeds or commits. ``separate`` is the
    refresh tick's permission to add the early walk. ``outcome`` is what an
    accounting walk finds; a store with a prune-debt row always answers debt.
    """

    T0 = 1_000.0

    def __init__(self, base, monkeypatch, *, separate=True, walk_s=0.0):
        self.app_dir = base / "app"
        self.app_dir.mkdir(parents=True)
        self.sessions = base / "sessions"
        self.sessions.mkdir()
        self.rollout = self.sessions / "rollout.jsonl"
        self.rollout.write_text('{"a":1}\n', encoding="utf-8")
        self.guard = base / "hooks.json"
        self.guard.write_text("{}", encoding="utf-8")
        self.cache = _cache_store(base / "cache.db")
        self.cache.execute("CREATE TABLE codex_prune_debt (path TEXT)")
        self.conversations = _conversation_store(base / "conversations.db")
        self.accounting_state = frontier.DashboardIngestFrontier(self.app_dir)
        self.transcripts = frontier.ConversationSyncFrontier(self.app_dir)
        self.separate, self.walk_s = separate, walk_s
        self.outcome = "clean"
        self.now = self.T0
        self.log = []          # (consumer, planned at, mode, reason)
        self.generations = set()
        self.debt_tokens = 0
        monkeypatch.setattr(frontier, "_now", lambda: self.now)

    @property
    def seconds(self):
        return self.now - self.T0

    def at(self, seconds):
        self.now = self.T0 + seconds
        return self

    def close(self):
        self.cache.close()
        self.conversations.close()

    def grow(self, *, ticket=True):
        with self.rollout.open("a", encoding="utf-8") as fh:
            fh.write('{"a":1}\n')
        if ticket:
            assert frontier.record_activity(
                self.app_dir, "codex", str(self.rollout))

    def owe_prune(self, owed=True):
        self.cache.execute("DELETE FROM codex_prune_debt")
        if owed:
            self.cache.execute("INSERT INTO codex_prune_debt VALUES ('gone')")
        self.cache.commit()

    def _args(self, trusted=None):
        args = {"roots": (self.sessions,), "guard_paths": (self.guard,)}
        return args if trusted is None else {**args, "trusted": trusted}

    def _read_rollout(self, conn, table):
        st = self.rollout.stat()
        conn.execute(
            f"INSERT OR REPLACE INTO {table} (path, size_bytes, mtime_ns,"
            " last_byte_offset, last_ingested_at, device_id, inode)"
            " VALUES (?,?,?,?,?,?,?)",
            (str(self.rollout), st.st_size, st.st_mtime_ns, st.st_size,
             _utc_now_iso(), st.st_dev, st.st_ino))
        conn.commit()

    def _marker(self, complete, token=None):
        self.cache.execute(
            "DELETE FROM cache_meta WHERE key IN (?, ?)",
            (frontier.CODEX_FULL_WALK_COMPLETE_KEY,
             frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY))
        if complete:
            self.cache.execute("INSERT INTO cache_meta VALUES (?, '1')",
                               (frontier.CODEX_FULL_WALK_COMPLETE_KEY,))
        if token is not None:
            self.cache.execute("INSERT INTO cache_meta VALUES (?, ?)", (
                frontier.CODEX_FULL_WALK_DEBT_ONLY_KEY, token))
        self.cache.commit()

    def _accounting_walk(self):
        """One exhaustive accounting walk, reseeding only a certifiable one."""
        cutoff = self.accounting_state.capture_cutoff()
        self.now += self.walk_s
        if self.outcome == "refused":        # contention: nothing was read
            return
        self._read_rollout(self.cache, "codex_session_files")
        if self.cache.execute(
                "SELECT 1 FROM codex_prune_debt LIMIT 1").fetchone():
            self.debt_tokens += 1
            self._marker(False, token=str(self.debt_tokens))
            return
        if self.outcome == "withdrawn":
            self._marker(False)
            return
        self._marker(True)
        self.accounting_state.seed_provider(
            "codex", self.cache, cutoff=cutoff,
            **self._args(trusted=self.outcome != "unseedable"))

    def _note(self, consumer, state, plan):
        self.log.append((consumer, self.seconds, plan.mode, plan.reason))
        generation = state.evidence_generation("codex")
        if generation is not None:
            self.generations.add(generation)

    def accounting(self):
        """The refresh tick: its own pass, then the early walk if one is due.
        Returns ``(plan, early plan)``."""
        state = self.accounting_state
        plan = state.plan_provider("codex", self.cache, **self._args())
        self._note("accounting", state, plan)
        early = None
        if plan.mode == "full":
            self._accounting_walk()
        else:
            if plan.mode == "targeted":
                self._read_rollout(self.cache, "codex_session_files")
            state.commit_provider(plan, self.cache, **self._args())
        if plan.mode == "targeted" and self.separate:
            early = state.separated_walk_plan(plan, self.cache)
            if early is not None:
                self._note("accounting", state, early)
                self._accounting_walk()
        return plan, early

    def conversation(self):
        state = self.transcripts
        plan = state.plan_provider("codex", self.conversations, **self._args())
        self._note("conversation", state, plan)
        cutoff = state.capture_cutoff()
        if plan.mode == "full":
            self.now += self.walk_s
        if plan.mode != "caught_up":
            self._read_rollout(self.conversations,
                               "codex_conversation_source_files")
        state.commit_provider(plan, self.conversations, cutoff=cutoff,
                              **self._args())
        return plan

    def walks(self, consumer):
        return [at for who, at, mode, _reason in self.log
                if who == consumer and mode == "full"]

    def reasons(self, consumer="accounting"):
        return [(at, mode, reason) for who, at, mode, reason in self.log
                if who == consumer]


def _utc_now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


@pytest.fixture
def loops(tmp_path, monkeypatch):
    built = []

    def build(name="run", **kwargs):
        built.append(_Loops(tmp_path / name, monkeypatch, **kwargs))
        return built[-1]

    yield build
    for item in built:
        item.close()


SEPARATED = ("full", "certificate_separated")


@pytest.mark.parametrize("accounting_at, conversation_at, tick_at, due", [
    (0, 0, 89.5, False), (0, 0, 90, True),
    (0, 0, 104.5, True), (0, 0, 105, False),
    (0, 14.5, 104.5, True), (14.5, 0, 90, True),
    (0, 15, 105, False), (15, 0, 90, False),
])
def test_an_active_tick_walks_early_only_inside_the_lead_window(
        loops, accounting_at, conversation_at, tick_at, due):
    """#1218. Detects an early walk outside its window: before it, the
    dashboard walks more often than it must; after it, or while the two
    certificates already stand apart, the walk lands on the conversation
    walk it was meant to avoid. The seed order must not matter. The cases
    that are not due guard an equality with the replaced code, which never
    walked early."""
    run = loops()
    for at, consumer in sorted([(accounting_at, "accounting"),
                                (conversation_at, "conversation")]):
        getattr(run.at(at), consumer)()
    run.at(tick_at).grow()
    plan, early = run.accounting()
    assert (plan.mode, plan.reason) == ("targeted", "activity")
    if not due:
        assert early is None
        return
    assert (early.mode, early.reason) == SEPARATED
    # The renewed certificate stands its own full interval, and the next tick
    # does not walk again.
    run.at(tick_at + 5).grow()
    assert run.accounting()[1] is None
    run.at(tick_at + 119.5)
    assert run.accounting()[0].mode != "full"
    run.at(tick_at + 120)
    assert run.accounting()[0].reason == "certificate_expired"


@pytest.mark.parametrize("peer", ["missing", "dropped", "failed_reseed"])
def test_no_early_walk_without_a_standing_conversation_certificate(
        loops, peer):
    """#1218. Detects a seed time that outlives its certificate: a standalone
    TUI, or a dashboard whose conversation store lost its certificate, would
    then walk the whole tree early with nothing to stay clear of. Guards an
    equality with the replaced code, which never walked early."""
    run = loops()
    run.accounting()
    if peer != "missing":
        run.conversation()
    if peer == "dropped":
        run.transcripts.drop_provider("codex")
    elif peer == "failed_reseed":
        assert not run.transcripts.seed_provider(
            "codex", run.conversations, roots=(run.sessions,), trusted=False)
    run.at(90).grow()
    plan, early = run.accounting()
    assert plan.reason == "activity" and early is None


def test_claude_never_walks_early(loops):
    """#1218. Detects the rule reaching Claude, whose walks were not measured
    to coincide and whose tree this change does not touch. Guards an equality
    with the replaced code, which never walked early."""
    run = loops()
    run.cache.execute(
        "INSERT INTO cache_meta VALUES ('claude_ingest_walk_complete', '1')")
    run.cache.commit()
    for state, conn in ((run.accounting_state, run.cache),
                        (run.transcripts, run.conversations)):
        assert state.seed_provider("claude", conn, roots=(run.sessions,)), (
            state.last_seed_failure)
    run.accounting()
    run.conversation()
    run.at(90).grow()
    plan = run.accounting_state.plan_provider(
        "codex", run.cache, **run._args())
    claude = frontier.replace(plan, provider="claude")
    assert run.accounting_state.separated_walk_plan(claude, run.cache) is None
    # The same plan is due for Codex: only the provider refused it.
    assert run.accounting_state.separated_walk_plan(plan, run.cache)


@pytest.mark.parametrize("state, expected", [
    ("quiet", ("caught_up", "unchanged")),
    ("growth_only", ("targeted", "recent_activity")),
    ("expired", ("full", "certificate_expired")),
    ("guard_changed", ("full", "hook_config_changed")),
    ("maintenance", ("full", "maintenance_changed")),
    ("cursor_gap", ("full", "cursor_gap")),
    ("debt_hold", ("caught_up", "debt_hold")),
])
def test_only_a_tick_that_hook_activity_gave_work_to_walks_early(
        loops, state, expected):
    """#1218. Detects an early walk after a tick whose own plan was something
    else: an idle dashboard would walk more than before, and a stronger reason
    would walk the tree twice. Guards an equality with the replaced code,
    which never walked early."""
    run = loops()
    if state == "debt_hold":
        run.owe_prune()
    run.accounting()
    run.conversation()
    run.at(120 if state == "expired" else 90)
    if state == "growth_only":
        run.grow(ticket=False)
    elif state != "quiet":
        run.grow()
    if state == "guard_changed":
        run.guard.write_text('{"changed": true}', encoding="utf-8")
    elif state == "maintenance":
        run.cache.execute("INSERT INTO cache_meta VALUES "
                          "('codex_replay_from_zero_pending', '1')")
        run.cache.commit()
    elif state == "cursor_gap":
        run.rollout.write_text("{}\n", encoding="utf-8")
    plan = run.accounting_state.plan_provider(
        "codex", run.cache, **run._args())
    assert (plan.mode, plan.reason) == expected
    assert run.accounting_state.separated_walk_plan(plan, run.cache) is None


@pytest.mark.parametrize("outcome, next_plan", [
    ("refused", ("targeted", "activity")),
    ("withdrawn", ("full", "incomplete_store")),
    ("unseedable", ("full", "unseeded")),
])
def test_an_early_walk_that_does_not_certify_fails_like_an_expiry_walk(
        loops, outcome, next_plan):
    """#1218. Detects an early walk that is retried on every tick, or one
    whose failure hides a store the walk found incomplete. A refusal leaves
    the standing certificate and its own expiry alone."""
    run = loops()
    run.accounting()
    run.conversation()
    run.at(90).grow()
    run.outcome = outcome
    assert run.accounting()[1] is not None
    run.outcome = "clean"
    run.at(95).grow()
    plan, early = run.accounting()
    assert (plan.mode, plan.reason) == next_plan and early is None
    if outcome == "refused":
        run.at(119.5)
        assert run.accounting()[0].mode == "caught_up"
        run.at(120)
        assert run.accounting()[0].reason == "certificate_expired"


def test_an_early_walk_that_finds_prune_debt_changes_no_other_plan(loops):
    """#1218. Detects an early walk that starts the debt hold: a ticket, or a
    file that grew without one, would then wait up to two minutes behind a
    hold the tick without the early walk does not start until the
    certificate's own expiry."""
    logs = {}
    for separate in (False, True):
        run = loops(f"separate-{separate}", separate=separate)
        run.accounting()
        run.conversation()
        for at, ticket in ((90, True), (94, True), (100, False), (110, None),
                           (119.5, True), (120, True), (125, True),
                           (239.5, True), (240, True)):
            run.at(at)
            if at == 90:
                run.owe_prune()              # and the drain stays pending
            if ticket is not None:
                run.grow(ticket=ticket)
            run.accounting()
        logs[separate] = run.reasons()
    assert (90.0, *SEPARATED) in logs[True], "non-vacuity: no early walk ran"
    assert [entry for entry in logs[True]
            if entry[1:] != SEPARATED] == logs[False]
    assert logs[False][1:] == [
        (90.0, "targeted", "activity"), (94.0, "targeted", "activity"),
        (100.0, "targeted", "recent_activity"),
        (110.0, "caught_up", "unchanged"), (119.5, "targeted", "activity"),
        (120.0, "full", "certificate_expired"),
        (125.0, "caught_up", "debt_hold"), (239.5, "caught_up", "debt_hold"),
        (240.0, "full", "unseeded")]


def test_a_debt_that_clears_after_an_early_walk_is_followed_by_one_walk(
        loops):
    """#1218. Detects a store left without its completion marker once the
    drain has finished: the certificate that stood in for it must not outlive
    the debt, and one walk certifies the store again."""
    run = loops()
    run.accounting()
    run.conversation()
    run.at(90).owe_prune()
    run.grow()
    assert run.accounting()[1] is not None
    run.at(100).owe_prune(False)
    run.grow()
    plan, _early = run.accounting()
    assert (plan.mode, plan.reason) == ("full", "incomplete_store")
    for at in range(105, 200, 5):
        run.at(at)
        assert run.accounting()[0].mode != "full", at


@pytest.mark.parametrize("active", [True, False])
def test_ten_minutes_of_ticks_keep_the_two_walks_apart(loops, active):
    """#1218. Detects two exhaustive Codex walks that share one CPU burst
    every two minutes on an active dashboard; and, on the other side, a
    certificate that outlives its bound, a rule that walks more often than it
    saves, an idle dashboard that walks more, and an evidence generation held
    open by a consumer that renews early."""
    runs = {}
    for separate in (False, True):
        run = runs[separate] = loops(
            f"{active}-{separate}", separate=separate, walk_s=2.0)
        for step in range(0, 600, 5):
            run.at(max(step, run.seconds))
            if active:
                run.grow()
            run.accounting()
            run.conversation()

    def gaps(run):
        """Each accounting walk's distance to the nearest conversation walk,
        after the pair both loops start with."""
        others = run.walks("conversation")
        return [min(abs(at - other) for other in others)
                for at in run.walks("accounting")[1:]]

    plain, separated = runs[False], runs[True]
    assert max(gaps(plain)) <= 5, "non-vacuity: the walks do not coincide"
    if not active:
        assert separated.log == plain.log
        return
    # One walk of 2 s planned at the last due moment leaves 13 s.
    assert min(gaps(separated)) >= 13
    assert (len(separated.walks("accounting"))
            <= len(plain.walks("accounting")) + 1)
    assert separated.walks("conversation")
    for consumer in ("accounting", "conversation"):
        walks = separated.walks(consumer)
        # Seeded when its walk ended, renewed by the first tick past the bound.
        assert max(b - a for a, b in zip(walks, walks[1:])) <= (
            frontier.FRONTIER_CERTIFICATE_MAX_AGE_SECONDS + 2.0 + 5.0)
    # A walk mints a new generation only once both consumers retired the one
    # before it: a generation held open would leave one for the whole run.
    assert len(separated.generations) >= len(plain.generations) > 1


# ── the registry substitution survives a test body's own monkeypatch.undo ──

def test_the_registry_isolation_is_not_undone_by_an_in_body_undo(monkeypatch):
    """`tests/conftest.py`'s substitution must outlive `monkeypatch.undo()`.

    `monkeypatch` is ONE function-scoped instance shared by every fixture and
    by the test function of an item, so a body that calls `undo()` reverts
    every substitution the conftest fixtures made as well as its own. About
    fifteen modules in this estate call it. When the frontier registry was
    substituted through `monkeypatch`, such a body restored the REAL
    coordinator registry mid-test, and anything it registered afterwards
    leaked into the next test and was reported against that test rather than
    against the one that wrote it.

    The substitution therefore must not go through `monkeypatch`. The property
    the substitution has to keep is separate and is asserted by
    `tests/_pytest_isolation_plugin.py`: the real registry object is never
    mutated, so its identity and its length both survive the item.
    """
    import _lib_ingest_frontier as isolated_frontier

    substituted = isolated_frontier._FRONTIER_GENERATIONS
    monkeypatch.undo()
    assert isolated_frontier._FRONTIER_GENERATIONS is substituted
    # Whatever this test registers must stay inside the substituted registry.
    isolated_frontier._FRONTIER_GENERATIONS["written-by-this-test"] = object()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
