"""#620 S3 Task 2 — the three conversation-derived class evaluators.

Covers the turn predicates of spec §2.1, prompt-cache churn (§2.2), short
conversations carrying large context (§2.3) and subagent fan-out (§2.4), plus
the review findings Task 2 owns: the exception backstop over the conversations
read (R1), the set-wise projection (R2), the single compaction authority (R4)
and the assertion that the Task 1 seam is gone (R7).
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import pickle
import sqlite3
import sys

import pytest

import _lib_diagnosis as kernel
import _store_snapshot
from conftest import load_script, redirect_paths
from _script_loader import load_script_module

UTC = dt.timezone.utc
WINDOW_START = dt.datetime(2026, 8, 10, tzinfo=UTC)
WINDOW_END = dt.datetime(2026, 8, 17, tzinfo=UTC)
OPUS = "claude-opus-4-20250514"
CHEAP = "claude-3-5-haiku-20241022"

COMPACTION_BODY = (
    "This session is being continued from a previous conversation that ran "
    "out of context. The conversation is summarized below:"
)


def test_frozen_evidence_mapping_is_immutable_and_pickle_safe():
    original = kernel.FrozenDict({"humanTurns": 3})
    restored = pickle.loads(pickle.dumps(original, protocol=5))
    assert restored == original
    assert isinstance(restored, kernel.FrozenDict)
    with pytest.raises(TypeError, match="frozen mapping"):
        restored["humanTurns"] = 4


def _sources():
    module = sys.modules.get("_cctally_diagnosis_sources")
    if module is None:
        module = importlib.import_module("_cctally_diagnosis_sources")
    return module


@pytest.fixture
def sources():
    """The diagnosis-sources module, with ``bin/cctally`` loaded first (#1105).

    Its helpers reach the script through ``sys.modules["cctally"]``
    (``_cctally()``), so a test that calls one without loading the script
    passes only when an earlier test in the same worker happened to load it.
    Running this module alone under the default ``-n 8`` distribution was
    enough to break that ordering. Every test here that uses the module
    without loading the script takes this fixture instead of ``_sources()``.
    """
    load_script_module()
    return _sources()


def _scope(source="claude", account_key=None):
    return _sources().DiagnosisScope(
        source=source, account_key=account_key,
        window_start=WINDOW_START, window_end=WINDOW_END,
        effective_speed=None, display_tz="UTC",
    )


def _blocks(text):
    return json.dumps([{"kind": "text", "text": text}])


def _insert_message(conn, *, session_id, offset, entry_type, text, blocks,
                    at, source_path=None, model=None, msg_id=None,
                    req_id=None, is_sidechain=0):
    conn.execute(
        "INSERT INTO conversation_messages "
        "(session_id, uuid, parent_uuid, source_path, byte_offset, "
        " timestamp_utc, entry_type, text, blocks_json, model, "
        " msg_id, req_id, cwd, git_branch, is_sidechain) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (session_id, f"{session_id}-{offset}", None,
         source_path or f"/tmp/projects/{session_id}.jsonl", offset,
         at.isoformat(), entry_type, text, blocks, model, msg_id, req_id,
         "/repo/alpha", "main", is_sidechain),
    )


def _materialize_accounting_stores(ns):
    _store_snapshot.create_empty_stores("stats", "cache")


# --- R1: the exception backstop over the conversations read -------------

@pytest.fixture
def malformed_blocks_store(tmp_path, monkeypatch):
    """A compaction-shaped row whose `blocks_json` holds a bare string.

    Compaction rows store `text = ''`, so body reconstruction from
    `blocks_json` is the NORMAL path for exactly the rows this scan targets —
    and command-invocation normalization requires block objects.
    """
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _materialize_accounting_stores(ns)
    conn = ns["open_conversations_db"]()
    try:
        _insert_message(
            conn, session_id="sess-a", offset=0, entry_type="meta",
            text="", blocks='["a bare string, not a block object"]',
            at=WINDOW_START + dt.timedelta(hours=1))
        conn.commit()
    finally:
        conn.close()
    return ns


def test_a_malformed_blocks_array_never_crashes_the_whole_report(
        malformed_blocks_store):
    """A traceback out of the conversations read takes down all seven classes,
    including the four accounting ones that never needed the store.

    The LABEL is pinned as well as the survival. The class that reaches the
    bad row is `short_high_context`, whose canonical fold runs the command and
    meta normalization: `_extract_command_invocation` calls `b.get(...)` on
    every element with no `isinstance` guard, so a bare string raises
    `AttributeError` — not a `sqlite3.Error` — and under the F12 split that is
    a defect in our own code rather than an absent signal. `signal_unavailable`
    would say the transcript signal is unavailable, which is false about a
    store that is present and readable and leaves the reader nothing to act
    on; `calculation_failed` says the true and actionable thing, because the
    fix is ours. The guard asserted only that all seven classes were present,
    so it pinned neither label.

    `cache_churn` does NOT reach the defect: its compaction detector guards
    the element type, so it answers over this store and reports its own
    support shortfall.
    """
    sources = _sources()
    report = sources.build_diagnosis(_scope(), measured_at=WINDOW_END,
                                     transcripts_visible=True)
    assert report.results
    result = report.results[0]
    classes = {c.contributor_class: c for c in result.classes}
    assert set(classes) == {spec.kind for spec in kernel.CONTRIBUTOR_REGISTRY}
    assert classes["short_high_context"].verdict == "withheld"
    assert classes["short_high_context"].code == "calculation_failed"
    assert classes["cache_churn"].code == "insufficient_population"
    # The four accounting classes never needed the store and still answer.
    for kind in ("model_mix", "project_concentration",
                 "session_concentration", "five_hour_bursts"):
        assert classes[kind].code != "calculation_failed", kind


# --- R2: the projection is set-wise, not an N+1 -------------------------

class _CountingConnection:
    """Counts `execute` calls so an N+1 shows up as a number, not a shape."""

    def __init__(self, conn):
        # The adapter's own read-only opens set this, and every S3 read
        # addresses its columns by NAME. Without it the wrapped connection
        # yields plain tuples, every evaluator raises `TypeError` on its first
        # named column, `_evaluate_s3_classes` swallows it, and the query
        # count measures crashed evaluators.
        conn.row_factory = sqlite3.Row
        self._conn = conn
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append(sql)
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_claude_candidate_sessions_reuse_the_accounting_population(
        tmp_path, monkeypatch):
    """Complete allocation does not force transcript-only body reads.

    The full transcript population decides each spending session's fixed scan
    share, while the accounting population decides which session bodies can
    contribute a ranked dollar and therefore need loading.
    """
    ns = _stores(tmp_path, monkeypatch)
    _seed_context_conversation(
        ns, session="sess-spending", humans=2, replies=[LARGE_REQUEST])
    conv = ns["open_conversations_db"]()
    try:
        _insert_message(
            conv, session_id="sess-transcript-only", offset=900,
            entry_type="assistant", text="reply", blocks=_blocks("reply"),
            at=WINDOW_START + dt.timedelta(hours=3),
            source_path="/tmp/projects/transcript-only.jsonl", model=OPUS,
            msg_id="only-m", req_id="only-r")
        conv.commit()
    finally:
        conv.close()
    sources = _sources()
    scope = _scope()
    bundle = sources.StoreBundle(
        scope, kernel.resolve_policy_plan(scope.source,
                                          transcripts_visible=True))
    body_params = []
    real_execute = sources._execute

    def _spy(conn, sql, params=()):
        if ("FROM conversation_messages" in sql
                and "session_id IN (" in sql
                and not sql.startswith("EXPLAIN")):
            body_params.append(tuple(params))
        return real_execute(conn, sql, params)

    try:
        sources._establish(scope, bundle)
        bundle.claude_window_sessions = None
        # #1000: conversations opens only under the bundle's read admission.
        conn = bundle.connection("conversations")
        monkeypatch.setattr(sources, "_execute", _spy)
        sources._evaluate_cache_churn(scope, bundle, conn)
    finally:
        bundle.close()
    assert body_params, "non-vacuity: seed/window body statements must run"
    assert all("sess-spending" in params for params in body_params)
    assert all("sess-transcript-only" not in params for params in body_params)


def test_the_codex_projection_does_not_scale_its_query_count_with_threads(
        tmp_path, monkeypatch):
    """The Codex evaluators are scoped by the ACCOUNTING population, so a
    fixture seeding only normalized messages leaves that scope empty and both
    evaluators return before issuing a single statement. The assertion then
    reduces to `0 <= 12` and would pass against a deliberate N+1."""
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _materialize_accounting_stores(ns)
    cache = ns["open_cache_db"]()
    try:
        for index in range(12):
            _seed_codex_thread(cache, key=f"v1.root-a.{index}",
                               native=f"t{index}", root_thread="user")
            _seed_codex_entry(
                cache, key=f"v1.root-a.{index}", offset=index,
                at=WINDOW_START + dt.timedelta(hours=1, minutes=index))
        cache.commit()
    finally:
        cache.close()
    conn = ns["open_conversations_db"]()
    try:
        for index in range(12):
            for offset in range(3):
                conn.execute(
                    "INSERT INTO codex_conversation_messages "
                    "(conversation_key, source_root_key, source_path, "
                    " line_offset, timestamp_utc, turn_id, kind, "
                    " record_family, content_digest, content_len, text) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"v1.root-a.{index}", "root-a",
                     f"/tmp/codex/v1.root-a.{index}.jsonl", offset,
                     (WINDOW_START + dt.timedelta(hours=1,
                                                  minutes=offset)).isoformat(),
                     f"turn-{index}", "user", "response_item", f"d{offset}", 5,
                     "hello"))
        conn.commit()
    finally:
        conn.close()
    sources = _sources()
    scope = _scope("codex")
    bundle = sources.StoreBundle(
        scope, kernel.resolve_policy_plan(scope.source,
                                          transcripts_visible=True))
    counting = _CountingConnection(ns["open_conversations_db"]())
    try:
        sources._establish(scope, bundle)
        results = sources._evaluate_s3_classes(scope, bundle,
                                               conversations=counting)
    finally:
        counting.close()
        bundle.close()
    # `cache_churn` is `not_applicable` on Codex and is never evaluated, so
    # the two that ARE must both have completed.
    assert set(results) == {"short_high_context", "subagent_fanout"}
    assert all(result.established for result in results.values()), results
    assert len(counting.statements) >= 2, counting.statements
    assert len(counting.statements) <= 12, counting.statements


# --- shared seeding -----------------------------------------------------

def _stores(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _materialize_accounting_stores(ns)
    return ns


def _seed_session_file(cache, *, path, session_id, project="/repo/alpha"):
    cache.execute(
        "INSERT OR IGNORE INTO session_files "
        "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
        " session_id, project_path) VALUES (?,?,?,?,?,?,?)",
        (path, 0, 0, 0, "2026-08-10T00:00:00Z", session_id, project),
    )


def _seed_entry(cache, *, path, offset, at, msg_id, req_id, model=OPUS,
                input_tokens=1000, output_tokens=500, cache_create=200,
                cache_read=100):
    cache.execute(
        "INSERT INTO session_entries "
        "(source_path, line_offset, timestamp_utc, model, input_tokens, "
        " output_tokens, cache_create_tokens, cache_read_tokens, "
        " cache_create_1h_tokens, account_key, msg_id, req_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (path, offset, at.isoformat(), model, input_tokens, output_tokens,
         cache_create, cache_read, 0, "unattributed", msg_id, req_id),
    )


def _class_facts(kind, source="claude"):
    sources = _sources()
    scope = _scope(source)
    plan = kernel.resolve_policy_plan(source, transcripts_visible=True)
    bundle = sources.StoreBundle(scope, plan)
    try:
        sources._establish(scope, bundle)
        return sources.load_class_facts(bundle, scope, kernel.spec_for(kind))
    finally:
        bundle.close()


# --- 2.1 the turn predicate --------------------------------------------

def _shipped_human_turns(rows):
    """The predicate exactly as the evaluator reaches it.

    The evaluator folds ONE session's rows once and then calls the item-level
    helpers; the wrappers that took physical rows had no production caller and
    are gone, so a test that used them exercised a function nothing shipped.
    """
    sources = _sources()
    return sources._claude_human_turn_items(
        sources._claude_canonical_items(rows))


def _shipped_associations(rows):
    """The association half of the same shipped path."""
    sources = _sources()
    return sources._claude_associate_items(
        sources._claude_canonical_items(rows))


def _row(**kw):
    row = {"session_id": "sess-a", "id": 1, "timestamp_utc": "2026-08-10T01:00:00Z",
           "entry_type": "human", "text": "hello", "blocks_json": _blocks("hello"),
           "source_path": "/tmp/projects/sess-a.jsonl", "is_sidechain": 0,
           "msg_id": None, "req_id": None}
    row.update(kw)
    # The canonical fold deduplicates on the uuid, so a row shorthand that
    # left it unset would collapse an entire fixture into one logical row.
    row.setdefault("uuid", f"uuid-{row['id']}")
    return row


def test_claude_human_turn_excludes_sidechain_and_subagent_rows(sources):
    rows = [
        _row(id=1, uuid="main-1", text="first", blocks_json=_blocks("first")),
        _row(id=2, uuid="side-1", is_sidechain=1, text="from a sidechain",
             blocks_json=_blocks("from a sidechain")),
        _row(id=3, uuid="agent-1",
             source_path="/tmp/projects/agent-abc123.jsonl",
             text="from a subagent file",
             blocks_json=_blocks("from a subagent file")),
        _row(id=4, uuid="main-2", text="second",
             blocks_json=_blocks("second")),
    ]
    turns = _shipped_human_turns(rows)
    # The predicate returns CANONICAL ITEMS now, not physical rows: it routes
    # through `fold_claude_canonical`, which is the one statement of the
    # normalization. An item names the row it was seeded from by its anchor.
    assert [item["anchor"]["uuid"] for item in turns] == ["main-1", "main-2"]


def test_claude_command_normalization_can_promote_a_meta_row_to_human(sources):
    """`entry_type` alone is NOT decisive, which is exactly why deciding a
    candidate costs a normalization and why §2.3 carries a budget."""
    marker = ("<command-name>/plan</command-name>"
              "<command-args>write the thing down</command-args>")
    rows = [_row(entry_type="meta", text="", blocks_json=_blocks(marker))]
    turns = _shipped_human_turns(rows)
    assert len(turns) == 1


def test_several_assistant_replies_associate_with_one_human_turn(sources):
    rows = [_row(id=1, uuid="h", text="do it", blocks_json=_blocks("do it"))]
    rows += [_row(id=index, uuid=f"a{index}", entry_type="assistant",
                  text=f"reply {index}", blocks_json=_blocks("r"),
                  msg_id=f"m{index}", req_id=f"r{index}")
             for index in (2, 3, 4)]
    associations = _shipped_associations(rows)
    assert len(associations) == 1
    assert len(associations[0].replies) == 3


def test_an_assistant_before_any_human_is_orphaned_and_makes_no_turn(sources):
    rows = [_row(id=1, uuid="a", entry_type="assistant", text="unprompted",
                 blocks_json=_blocks("unprompted"), msg_id="m", req_id="r")]
    assert _shipped_associations(rows) == []


def test_codex_origin_recognises_only_two_literals(sources):
    assert sources._codex_origin("user") == "main"
    assert sources._codex_origin("subagent") == "delegated"
    assert sources._codex_origin("root-thread-a") == "ambiguous"
    assert sources._codex_origin("vscode") == "ambiguous"
    assert sources._codex_origin(None) == "ambiguous"


def test_median_human_turns_takes_the_lower_median_on_an_even_count(sources):
    assert sources._median_turns([1, 2, 3, 4]) == 2
    assert sources._median_turns([3]) == 3
    assert sources._median_turns([]) is None


# --- 2.2 prompt-cache churn --------------------------------------------

SESSION_PATH = "/tmp/projects/sess-a.jsonl"
# The two cache profiles the shared predicate is written against: a healthy
# read that establishes a high running maximum, and a re-create that collapses
# it. The floors are 20,000 tokens on both legs.
PRIMED = {"cache_create": 5_000, "cache_read": 60_000}
REBUILT = {"cache_create": 40_000, "cache_read": 100}


def _seed_churn(ns, *, compaction_before_window: bool):
    conv = ns["open_conversations_db"]()
    cache = ns["open_cache_db"]()
    try:
        _seed_session_file(cache, path=SESSION_PATH, session_id="sess-a")
        # The ONLY turn that establishes the high running maximum is
        # pre-window, so a walk that started later cannot flag anything. That
        # is what makes the seeded and unseeded variants differ; an in-window
        # primed turn would re-establish the maximum either way and the pair
        # would agree for the wrong reason.
        rows = [
            (WINDOW_START - dt.timedelta(hours=4), "assistant", "primed",
             "msg-p1", "req-p1", PRIMED),
            (WINDOW_START - dt.timedelta(hours=2), "assistant", "rebuilt",
             "msg-p2", "req-p2", REBUILT),
            (WINDOW_START + dt.timedelta(hours=1), "assistant", "rebuilt",
             "msg-w1", "req-w1", REBUILT),
            (WINDOW_START + dt.timedelta(hours=3), "assistant", "small",
             "msg-w2", "req-w2", {"cache_create": 200, "cache_read": 100}),
        ]
        if compaction_before_window:
            rows.insert(1, (WINDOW_START - dt.timedelta(hours=3), "meta",
                            COMPACTION_BODY, None, None, None))
        for offset, (at, entry_type, body, msg_id, req_id, profile) in \
                enumerate(rows):
            _insert_message(conv, session_id="sess-a", offset=offset,
                            entry_type=entry_type,
                            text="" if entry_type == "meta" else body,
                            blocks=_blocks(body), at=at,
                            source_path=SESSION_PATH, model=OPUS,
                            msg_id=msg_id, req_id=req_id)
            if profile is not None:
                _seed_entry(cache, path=SESSION_PATH, offset=offset, at=at,
                            msg_id=msg_id, req_id=req_id, **profile)
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()


def test_the_seed_starts_at_the_last_compaction_strictly_before_the_window(
        tmp_path, monkeypatch):
    """A compaction before the window legitimately invalidates the prefix, so
    the in-window re-create is a re-prime rather than a failure. Without it
    the same in-window turn IS flagged, which is what makes this test
    discriminate rather than merely pass."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_churn(ns, compaction_before_window=True)
    seeded = _class_facts("cache_churn")

    other = tmp_path / "no-compaction"
    ns = _stores(other, monkeypatch)
    _seed_churn(ns, compaction_before_window=False)
    unseeded = _class_facts("cache_churn")

    assert seeded.evidence["flaggedTurnCount"].value == 0
    assert unseeded.evidence["flaggedTurnCount"].value == 1
    assert seeded.subjects == ()
    assert seeded.predicate_evaluated is True       # evaluated, and no match


def test_compaction_is_found_through_blocks_json_not_the_text_column(sources):
    """`isCompactSummary` blanks `text` and is never persisted — `MessageRow`
    has no such field. Only the summary body survives, inside blocks_json."""
    assert sources._is_compaction_row("", _blocks(COMPACTION_BODY)) is True
    assert sources._is_compaction_row("", _blocks("an ordinary reply")) is False


def test_est_wasted_usd_is_evidence_and_never_the_sort_key(
        tmp_path, monkeypatch):
    """The row ranks on the RETAINED cost of the turns it flags. The
    counterfactual is published beside it and is a different number."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_churn(ns, compaction_before_window=False)
    facts = _class_facts("cache_churn")
    observed = facts.subjects[0].observed_usd
    wasted = facts.evidence["estWastedUsd"].value
    assert wasted > 0
    assert abs(wasted - observed) > 1e-9


# --- 2.3 short conversations carrying large context ---------------------

def _seed_context_conversation(ns, *, session, humans, replies,
                               pre_window_humans=0, model=OPUS,
                               out_of_window_replies=(), meta_body=None):
    """`humans` in-window human turns, `pre_window_humans` before the window,
    and one priced assistant turn per `(input, cache_read, cache_create)`
    (an optional fourth element is the output tokens).

    `out_of_window_replies` are priced assistant turns of the same shape in
    the same file, model and account an hour before the window opens;
    `meta_body` is a retained `meta` row ahead of the in-window prompts.
    """
    path = f"/tmp/projects/{session}.jsonl"
    conv = ns["open_conversations_db"]()
    cache = ns["open_cache_db"]()
    try:
        _seed_session_file(cache, path=path, session_id=session)
        offset = 0
        for index in range(pre_window_humans):
            _insert_message(conv, session_id=session, offset=offset,
                            entry_type="human", text=f"early {index}",
                            blocks=_blocks(f"early {index}"),
                            at=WINDOW_START - dt.timedelta(hours=index + 2),
                            source_path=path)
            offset += 1
        for index, (inp, cache_read, cache_create, *rest) in enumerate(
                out_of_window_replies):
            msg, req = f"{session}-early-m{index}", f"{session}-early-r{index}"
            at = (WINDOW_START - dt.timedelta(hours=1)
                  + dt.timedelta(minutes=index))
            _insert_message(conv, session_id=session, offset=offset,
                            entry_type="assistant", text="reply",
                            blocks=_blocks("reply"), at=at, source_path=path,
                            model=model, msg_id=msg, req_id=req)
            _seed_entry(cache, path=path, offset=offset, at=at, msg_id=msg,
                        req_id=req, model=model, input_tokens=inp,
                        cache_read=cache_read, cache_create=cache_create,
                        output_tokens=rest[0] if rest else 500)
            offset += 1
        if meta_body is not None:
            _insert_message(conv, session_id=session, offset=offset,
                            entry_type="meta", text="",
                            blocks=_blocks(meta_body),
                            at=WINDOW_START + dt.timedelta(minutes=30),
                            source_path=path)
            offset += 1
        for index in range(humans):
            _insert_message(conv, session_id=session, offset=offset,
                            entry_type="human", text=f"prompt {index}",
                            blocks=_blocks(f"prompt {index}"),
                            at=WINDOW_START + dt.timedelta(hours=1,
                                                           minutes=index),
                            source_path=path)
            offset += 1
        for index, (inp, cache_read, cache_create, *rest) in enumerate(
                replies):
            msg, req = f"{session}-m{index}", f"{session}-r{index}"
            at = WINDOW_START + dt.timedelta(hours=2, minutes=index)
            _insert_message(conv, session_id=session, offset=offset,
                            entry_type="assistant", text="reply",
                            blocks=_blocks("reply"), at=at, source_path=path,
                            model=model, msg_id=msg, req_id=req)
            _seed_entry(cache, path=path, offset=offset, at=at, msg_id=msg,
                        req_id=req, model=model, input_tokens=inp,
                        cache_read=cache_read, cache_create=cache_create,
                        output_tokens=rest[0] if rest else 500)
            offset += 1
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()


# 170,000 of a 200,000-token Opus window is 0.85.
LARGE_REQUEST = (10_000, 150_000, 10_000)


def test_a_short_conversation_with_a_large_request_qualifies(
        tmp_path, monkeypatch):
    ns = _stores(tmp_path, monkeypatch)
    _seed_context_conversation(ns, session="sess-short", humans=2,
                               replies=[LARGE_REQUEST])
    facts = _class_facts("short_high_context")
    assert facts.evidence["conversationCount"].value == 1
    assert abs(facts.evidence["maxContextWindowFraction"].value - 0.85) < 1e-9
    assert facts.evidence["medianHumanTurns"].value == 2
    assert len(facts.subjects) == 1
    assert facts.subjects[0].subject_key == kernel.SUBJECT_SHORT_HIGH_CONTEXT


def test_qualification_uses_the_largest_single_request_fraction_not_their_sum(
        tmp_path, monkeypatch):
    """Two replies at 0.45 and 0.44 sum to 0.89 and neither clears the floor."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_context_conversation(
        ns, session="sess-pair", humans=2,
        replies=[(0, 90_000, 0), (0, 88_000, 0)])
    facts = _class_facts("short_high_context")
    assert facts.evidence["conversationCount"].value == 0
    assert facts.subjects == ()


OPUS_5_5 = "claude-opus-5-5"


def test_an_opus_5_5_request_is_measured_against_its_1m_window(
        tmp_path, monkeypatch):
    """Detects a 200K denominator for a current-generation request: 300,000
    tokens is 0.30 of Opus 5.5's 1M window, not a qualifying 1.5."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_context_conversation(ns, session="sess-opus55", humans=2,
                               replies=[(300_000, 0, 0)], model=OPUS_5_5)
    facts = _class_facts("short_high_context")
    assert facts.predicate_evaluated is True
    assert facts.evidence["conversationCount"].value == 0
    assert facts.subjects == ()


# A 1,300-token Opus 4 request: decided and far below the floor, so the class
# keeps an evaluated population when the conversation under test leaves it.
CONTROL_REQUEST = (1_000, 100, 200)
UNDECIDABLE = ("undecidable", None)
DECIDED = ("decided", None)


def _input_side(total):
    """`total` input-side tokens over input and both cache legs."""
    return (10_000, total - 20_000, 10_000)


def _context_outcome(ns, *, model, replies, **seed_kw):
    """Seed a two-turn conversation under test beside a decided control and
    return how the class decided it: `UNDECIDABLE`, `DECIDED` (evaluated, not
    qualifying) or `("qualifies", maxContextWindowFraction)`."""
    _seed_context_conversation(ns, session="sess-control", humans=2,
                               replies=[CONTROL_REQUEST])
    _seed_context_conversation(ns, session="sess-target", humans=2,
                               replies=replies, model=model, **seed_kw)
    facts = _class_facts("short_high_context")
    assert facts.preempting_cause is None
    gap = kernel.GAP_UNKNOWN_CONTEXT_WINDOW in facts.population.gap_codes
    if facts.evidence["conversationCount"].value:
        assert not gap
        return ("qualifies", facts.evidence["maxContextWindowFraction"].value)
    if gap:
        # The conversation left the evaluated population; the control stayed.
        assert facts.population.evaluability_coverage == pytest.approx(
            1 / (1 + len(replies)))
        return UNDECIDABLE
    assert facts.population.evaluability_coverage == 1.0
    return DECIDED


def _assert_outcome(got, want):
    assert got[0] == want[0]
    if want[1] is not None:
        assert got[1] == pytest.approx(want[1], abs=1e-12)


@pytest.mark.parametrize("total, want", [
    (160_000, UNDECIDABLE),
    (200_001, DECIDED),
])
def test_a_two_window_request_is_decided_only_where_its_size_proves_it(
        tmp_path, monkeypatch, total, want):
    """Detects a prior-generation request measured against a 200K window it
    provably did not have (200,001 tokens qualifying at 1.000005, 800,000 at
    4.0 instead of exactly 0.8 of 1M) and a request in the 80%-of-200K band
    qualifying on a guessed window instead of being undecided. 200,000 itself
    proves nothing: the boundary is `>`, never `>=`."""
    ns = _stores(tmp_path, monkeypatch)
    _assert_outcome(_context_outcome(ns, model="claude-opus-4-8",
                                     replies=[_input_side(total)]), want)


@pytest.mark.parametrize("model", ("claude-opus-4-6", "claude-sonnet-4-20250514"))
@pytest.mark.parametrize("total, want", [(180_000, UNDECIDABLE),
                                         (300_000, DECIDED)])
def test_every_two_window_id_is_recognised_after_normalization(
        tmp_path, monkeypatch, model, total, want):
    """Detects a missing member of the two-window set, a dated id whose
    suffix is not stripped and an uppercase id that is not lowercased: each
    would qualify at 0.9 of 200K (band) or at 1.5 (above 200K)."""
    ns = _stores(tmp_path, monkeypatch)
    _assert_outcome(_context_outcome(ns, model=model,
                                     replies=[_input_side(total)]), want)


@pytest.mark.parametrize("model, want", [
    ("claude-haiku-4-5-20251001", ("qualifies", 0.9)),
])
def test_a_non_member_keeps_its_single_known_window(
        tmp_path, monkeypatch, model, want):
    """Detects a family-substring or prefix match pulling a 200K-only or an
    unregistered id into the two-window set (it would turn undecided at
    180,000), and an explicit `[1m]` or current-generation id losing its 1M
    window (0.18 would become a qualifying 0.9)."""
    ns = _stores(tmp_path, monkeypatch)
    _assert_outcome(_context_outcome(ns, model=model,
                                     replies=[_input_side(180_000)]), want)


# --- 2.4 subagent fan-out ----------------------------------------------

PARENT_SESSION = "sess-parent"


def _agent_path(name):
    return f"/tmp/projects/agent-{name}.jsonl"


def _seed_claude_fanout(ns, *, agents=("aaa", "bbb"), zero_cost=(),
                        unallocated=False):
    conv = ns["open_conversations_db"]()
    cache = ns["open_cache_db"]()
    try:
        main = f"/tmp/projects/{PARENT_SESSION}.jsonl"
        _seed_session_file(cache, path=main, session_id=PARENT_SESSION)
        offset = 0
        at = WINDOW_START + dt.timedelta(hours=1)
        _insert_message(conv, session_id=PARENT_SESSION, offset=offset,
                        entry_type="assistant", text="main thread",
                        blocks=_blocks("main thread"), at=at,
                        source_path=main, model=OPUS,
                        msg_id="main-m", req_id="main-r")
        _seed_entry(cache, path=main, offset=offset, at=at,
                    msg_id="main-m", req_id="main-r")
        offset += 1
        # Each subagent invocation writes its OWN `agent-<hash>.jsonl`, and
        # `session_files` carries the PARENT's session id for it — which is
        # why `conversation_sessions.msg_count` is a sidechain-inclusive
        # physical count and cannot answer this question.
        for name in list(agents) + list(zero_cost):
            path = _agent_path(name)
            _seed_session_file(cache, path=path, session_id=PARENT_SESSION)
            at = WINDOW_START + dt.timedelta(hours=2, minutes=offset)
            _insert_message(conv, session_id=PARENT_SESSION, offset=offset,
                            entry_type="assistant", text="child",
                            blocks=_blocks("child"), at=at, source_path=path,
                            model=OPUS, msg_id=f"{name}-m",
                            req_id=f"{name}-r", is_sidechain=1)
            if name in agents:
                _seed_entry(cache, path=path, offset=offset, at=at,
                            msg_id=f"{name}-m", req_id=f"{name}-r")
            offset += 1
        if unallocated:
            path = _agent_path("ghost")
            _seed_session_file(cache, path=path, session_id=PARENT_SESSION)
            # Accounting with NO normalized bucket behind it.
            _seed_entry(cache, path=path, offset=offset,
                        at=WINDOW_START + dt.timedelta(hours=4),
                        msg_id="ghost-m", req_id="ghost-r")
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()


def test_unallocated_usd_is_published_and_never_added_or_discarded(
        tmp_path, monkeypatch):
    ns = _stores(tmp_path, monkeypatch)
    _seed_claude_fanout(ns, unallocated=True)
    facts = _class_facts("subagent_fanout")
    assert facts.evidence["unallocatedUsd"].value > 0
    assert facts.subjects[0].priced_entry_count == 2
    assert (kernel.QUALIFICATION_PARTIAL_ATTRIBUTION
            in facts.subjects[0].qualifications)


# --- 2.4 subagent fan-out, Codex ---------------------------------------

CODEX_MODEL = "gpt-5.3-codex"


def _seed_codex_thread(cache, *, key, native, root_thread, parent=None,
                       root="root-a", cwd="/repo/codex", context_window=None):
    cache.execute(
        "INSERT INTO codex_conversation_threads "
        "(conversation_key, source_root_key, native_thread_id, "
        " root_thread_id, parent_thread_id, source_path, cwd, git_json, "
        " context_window) VALUES (?,?,?,?,?,?,?,?,?)",
        (key, root, native, root_thread, parent,
         f"/tmp/codex/{native}.jsonl", cwd, None, context_window),
    )


def _seed_codex_entry(cache, *, key, offset, at, root="root-a",
                      model=CODEX_MODEL, input_tokens=1000):
    path = f"/tmp/codex/{key}.jsonl"
    cache.execute(
        "INSERT OR IGNORE INTO codex_session_files "
        "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
        " last_session_id, last_model, source_root_key) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (path, 0, 0, 0, "2026-08-10T00:00:00Z", "sess-0", model, root),
    )
    cache.execute(
        "INSERT INTO codex_session_entries "
        "(source_path, line_offset, timestamp_utc, session_id, model, "
        " input_tokens, cached_input_tokens, output_tokens, "
        " reasoning_output_tokens, total_tokens, source_root_key, "
        " conversation_key, account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (path, offset, at.isoformat().replace("+00:00", "Z"), "sess-0", model,
         input_tokens, 100, 500, 100, input_tokens + 500, root, key,
         "unattributed"),
    )


def _seed_codex_fanout(ns, *, children=("c1", "c2"), duplicate_parent=False,
                       ambiguous_child=False):
    cache = ns["open_cache_db"]()
    try:
        _seed_codex_thread(cache, key="v1.root-a.parent", native="p1",
                           root_thread="user")
        if duplicate_parent:
            # The table's uniqueness is the TRIPLE, so a second row can carry
            # the same `native_thread_id` under a different root thread.
            _seed_codex_thread(cache, key="v1.root-a.parent-2", native="p1",
                               root_thread="subagent", parent="p0")
        for index, child in enumerate(children):
            _seed_codex_thread(cache, key=f"v1.root-a.{child}", native=child,
                               root_thread="subagent", parent="p1")
            _seed_codex_entry(cache, key=f"v1.root-a.{child}", offset=index,
                              at=WINDOW_START + dt.timedelta(hours=1,
                                                             minutes=index))
        if ambiguous_child:
            _seed_codex_thread(cache, key="v1.root-a.amb", native="amb",
                               root_thread="vscode", parent="p1")
            _seed_codex_entry(cache, key="v1.root-a.amb", offset=90,
                              at=WINDOW_START + dt.timedelta(hours=3))
        # The parent's own spend, so the provider denominator exceeds the
        # fan-out and `largestSubagentShare` is not trivially 1.0.
        _seed_codex_entry(cache, key="v1.root-a.parent", offset=99,
                          at=WINDOW_START + dt.timedelta(hours=2))
        cache.commit()
    finally:
        cache.close()


def test_codex_fanout_needs_no_transcript_store_at_all(tmp_path, monkeypatch):
    """Both tables live in `cache.db`, so no transcript authorization is
    required and none is claimed. This fixture writes no conversations.db."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_codex_fanout(ns)
    assert not _cctally_core_path().exists()
    facts = _class_facts("subagent_fanout", source="codex")
    assert facts.predicate_evaluated is True
    assert len(facts.subjects) == 1


def _cctally_core_path():
    import _cctally_core
    return _cctally_core.CONVERSATIONS_DB_PATH


def test_codex_parent_resolves_only_on_exactly_one_non_self_complete_match(
        tmp_path, monkeypatch):
    """Existing resolution queries the weaker PAIR and takes an arbitrary
    `fetchone()`. Zero or several matches make the child unallocated."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_codex_fanout(ns, duplicate_parent=True)
    facts = _class_facts("subagent_fanout", source="codex")
    assert facts.evidence["unallocatedUsd"].value > 0
    assert facts.evidence["identifiedSubagentCount"].value == 0
    assert facts.population.evaluability_coverage < 1.0


# --- R7: the Task 1 seam is gone ---------------------------------------

def test_no_class_is_left_behind_the_task_one_seam(sources):
    """Both the seam and a genuinely absent store rendered
    `withheld / signal_unavailable` with identical coverage, so nothing
    distinguished a class accidentally left behind it."""
    source = importlib.import_module("inspect").getsource(
        sources.load_class_facts)
    assert "TASK 1 SEAM" not in source
    assert set(sources._S3_EVALUATORS) == sources._S3_CLASS_KINDS


# --- 2.3 short conversations carrying large context, Codex --------------

CODEX_PATH = "/tmp/codex/rollout-a.jsonl"
CODEX_CONVERSATION = "v1.root-a.0"


def _freeze_codex_conversation_contract(conv):
    """Disarm the byte-zero conversation replay on a seeded store.

    `_ensure_codex_conversation_contract` fires on the FIRST writable
    conversations open that finds retained `codex_conversation_events` and no
    matching contract-version marker, and it clears every normalized Codex
    message before re-deriving them from those events. A fixture that seeds
    messages directly and then reopens the store loses them silently — the
    events survive, the prompts do not, and the predicate under test then
    reads zero human turns. A real store carries the marker, so stamping it
    makes the fixture resemble one rather than working around the replay.
    """
    codex_kernel = importlib.import_module("_lib_codex_conversation")
    conv.execute("INSERT OR REPLACE INTO cache_meta(key, value) VALUES (?,?)",
                 ("codex_conversation_contract_version",
                  codex_kernel.CODEX_CONVERSATION_CONTRACT_VERSION))
    conv.execute("DELETE FROM cache_meta "
                 "WHERE key='conversation_rebuild_codex_pending'")


def _seed_codex_short_context(ns, *, per_turn_window=400_000,
                              session_window=None, input_tokens=340_000,
                              prompts=2):
    """One main-thread Codex conversation whose capacity is PER TURN.

    `codex_conversation_threads.context_window` comes from `session_meta` and
    cannot describe a request whose model changed mid-thread, so the fraction
    divides by the owning turn's `turn_context.model_context_window` and falls
    back to the session value only as a published qualification.
    """
    cache = ns["open_cache_db"]()
    try:
        _seed_codex_thread(cache, key=CODEX_CONVERSATION, native="t1",
                           root_thread="user", context_window=session_window)
        cache.execute(
            "INSERT OR IGNORE INTO codex_session_files "
            "(path, size_bytes, mtime_ns, last_byte_offset, last_ingested_at, "
            " last_session_id, last_model, source_root_key) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (CODEX_PATH, 0, 0, 0, "2026-08-10T00:00:00Z", "sess-0",
             CODEX_MODEL, "root-a"))
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            " input_tokens, cached_input_tokens, output_tokens, "
            " reasoning_output_tokens, total_tokens, source_root_key, "
            " conversation_key, account_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (CODEX_PATH, 2,
             (WINDOW_START + dt.timedelta(hours=1)).isoformat().replace(
                 "+00:00", "Z"),
             "sess-0", CODEX_MODEL, input_tokens, 100, 500, 100,
             input_tokens + 500, "root-a", CODEX_CONVERSATION, "unattributed"))
        cache.commit()
    finally:
        cache.close()

    turn_context = {"payload": {"type": "turn_context", "turn_id": "turn-a"}}
    if per_turn_window is not None:
        turn_context["payload"]["model_context_window"] = per_turn_window
    events = [
        ("session_meta", None, None, {"payload": {"type": "session_meta"}}),
        ("turn_context", None, None, turn_context),
        ("event_msg", "token_count", None,
         {"payload": {"type": "token_count"}}),
    ]
    conv = ns["open_conversations_db"]()
    try:
        for offset, (record_type, event_type, turn_id, payload) in enumerate(
                events):
            conv.execute(
                "INSERT INTO codex_conversation_events "
                "(source_path, line_offset, source_root_key, "
                " conversation_key, native_thread_id, root_thread_id, "
                " parent_thread_id, timestamp_utc, record_type, event_type, "
                " turn_id, call_id, payload_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (CODEX_PATH, offset, "root-a", CODEX_CONVERSATION, "t1",
                 "user", None,
                 (WINDOW_START + dt.timedelta(hours=1)).isoformat(),
                 record_type, event_type, turn_id, None,
                 json.dumps(payload)))
        for offset in range(prompts):
            conv.execute(
                "INSERT INTO codex_conversation_messages "
                "(conversation_key, source_root_key, source_path, "
                " line_offset, timestamp_utc, turn_id, kind, record_family, "
                " content_digest, content_len, text) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (CODEX_CONVERSATION, "root-a", CODEX_PATH, 100 + offset,
                 (WINDOW_START + dt.timedelta(hours=1,
                                              minutes=offset)).isoformat(),
                 "turn-a", "user", "response_item", f"seed-{offset}", 5,
                 "hello"))
        _freeze_codex_conversation_contract(conv)
        conv.commit()
    finally:
        conv.close()


def test_the_adapter_and_the_kernel_agree_on_which_classes_read_transcripts(sources):
    """Two statements of one fact drift. The kernel decides whether a plan
    OPENS the conversations store; the adapter decides whether an evaluator
    needs the connection and whether the class's facts belong to that
    component's digest. If they disagree, a class either evaluates against a
    connection nobody opened or publishes facts no digest describes."""
    for source in ("claude", "codex"):
        plan = kernel.resolve_policy_plan(source, transcripts_visible=True)
        for kind in sources._S3_CLASS_KINDS:
            decision = plan.mode_for(kind)
            if decision.mode != kernel.ClassMode.MEASURE.value:
                continue
            assert decision.requires_conversations == (
                source in sources._S3_NEEDS_CONVERSATIONS[kind]), (source, kind)


# --- F1: the Claude predicate must deduplicate `(session_id, uuid)` ------

def _seed_resumed_context_conversation(ns, *, session="sess-resumed"):
    """One two-turn conversation whose rows are retained TWICE.

    `conversation_messages` is unique on `(source_path, byte_offset)` only,
    and a `--resume`d session replays the original rows into a second file
    carrying the ORIGINAL uuids — which is why `idx_conv_session_uuid` exists
    and why spec 2.1 deduplicates on `(session_id, uuid)`. A predicate that
    iterates physical rows sees four human turns here, not two.
    """
    first = f"/tmp/projects/{session}.jsonl"
    second = f"/tmp/projects/{session}-resume.jsonl"
    conv = ns["open_conversations_db"]()
    cache = ns["open_cache_db"]()
    try:
        _seed_session_file(cache, path=first, session_id=session)
        _seed_session_file(cache, path=second, session_id=session)
        rows = []
        for index in range(2):
            rows.append(dict(
                entry_type="human", text=f"prompt {index}",
                blocks=_blocks(f"prompt {index}"),
                at=WINDOW_START + dt.timedelta(hours=1, minutes=index),
                model=None, msg_id=None, req_id=None))
        rows.append(dict(
            entry_type="assistant", text="reply", blocks=_blocks("reply"),
            at=WINDOW_START + dt.timedelta(hours=2),
            model=OPUS, msg_id=f"{session}-m0", req_id=f"{session}-r0"))
        offset = 0
        for path in (first, second):
            for index, row in enumerate(rows):
                # The SAME uuid under both paths: `_insert_message` derives it
                # from `(session_id, offset)`, so the replay is written with an
                # explicit uuid rather than a fresh one.
                conv.execute(
                    "INSERT INTO conversation_messages "
                    "(session_id, uuid, parent_uuid, source_path, "
                    " byte_offset, timestamp_utc, entry_type, text, "
                    " blocks_json, model, msg_id, req_id, cwd, git_branch, "
                    " is_sidechain) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (session, f"{session}-uuid-{index}", None, path, offset,
                     row["at"].isoformat(), row["entry_type"], row["text"],
                     row["blocks"], row["model"], row["msg_id"],
                     row["req_id"], "/repo/alpha", "main", 0))
                offset += 1
        # One priced entry for the one logical assistant turn, at 85% of the
        # Opus window.
        _seed_entry(cache, path=first, offset=0,
                    at=WINDOW_START + dt.timedelta(hours=2),
                    msg_id=f"{session}-m0", req_id=f"{session}-r0",
                    input_tokens=10_000, cache_read=150_000,
                    cache_create=10_000)
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()


def test_a_resumed_session_counts_each_human_turn_exactly_once(
        tmp_path, monkeypatch):
    """Two logical turns retained twice is still a two-turn conversation.

    Counting physical rows makes it four, which is over
    `DIAGNOSIS_SHORT_CONVERSATION_MAX_HUMAN_TURNS`, so the conversation is
    silently classified long and dropped. Nothing raises and no golden moves,
    because every other fixture is a single-file session.
    """
    ns = _stores(tmp_path, monkeypatch)
    _seed_resumed_context_conversation(ns)
    facts = _class_facts("short_high_context")
    assert facts.evidence["conversationCount"].value == 1
    assert facts.evidence["medianHumanTurns"].value == 2


def test_the_claude_predicate_deduplicates_on_session_and_uuid(sources):
    """The pure predicate, over rows the reader would hand it."""
    rows = [
        _row(id=1, uuid="u-1", text="first", blocks_json=_blocks("first"),
             source_path="/tmp/projects/sess-a.jsonl"),
        _row(id=2, uuid="u-2", text="second", blocks_json=_blocks("second"),
             source_path="/tmp/projects/sess-a.jsonl"),
        _row(id=3, uuid="u-1", text="first", blocks_json=_blocks("first"),
             source_path="/tmp/projects/sess-a-resume.jsonl"),
        _row(id=4, uuid="u-2", text="second", blocks_json=_blocks("second"),
             source_path="/tmp/projects/sess-a-resume.jsonl"),
    ]
    turns = _shipped_human_turns(rows)
    assert [t["anchor"]["uuid"] for t in turns] == ["u-1", "u-2"]


def _seed_replayed_subagent_row(ns):
    """One subagent turn retained under TWO subagent source paths.

    The canonical row and its replay carry the same `(session_id, uuid)` and
    the same `(msg_id, req_id)`, so a predicate over physical rows sees the
    accounting key mapping to two distinct buckets, refuses to resolve it, and
    files a correctly attributable entry as unallocated.
    """
    conv = ns["open_conversations_db"]()
    cache = ns["open_cache_db"]()
    try:
        main = f"/tmp/projects/{PARENT_SESSION}.jsonl"
        _seed_session_file(cache, path=main, session_id=PARENT_SESSION)
        at = WINDOW_START + dt.timedelta(hours=1)
        _insert_message(conv, session_id=PARENT_SESSION, offset=0,
                        entry_type="assistant", text="main thread",
                        blocks=_blocks("main thread"), at=at,
                        source_path=main, model=OPUS,
                        msg_id="main-m", req_id="main-r")
        _seed_entry(cache, path=main, offset=0, at=at,
                    msg_id="main-m", req_id="main-r")
        offset = 1
        for name in ("aaa", "bbb"):
            path = _agent_path(name)
            _seed_session_file(cache, path=path, session_id=PARENT_SESSION)
            at = WINDOW_START + dt.timedelta(hours=2, minutes=offset)
            _insert_message(conv, session_id=PARENT_SESSION, offset=offset,
                            entry_type="assistant", text="child",
                            blocks=_blocks("child"), at=at, source_path=path,
                            model=OPUS, msg_id=f"{name}-m",
                            req_id=f"{name}-r", is_sidechain=1)
            _seed_entry(cache, path=path, offset=offset, at=at,
                        msg_id=f"{name}-m", req_id=f"{name}-r")
            offset += 1
        # The replay: `aaa`'s row again, same `(session_id, uuid)` and same
        # turn key, under a second retained path.
        conv.execute(
            "INSERT INTO conversation_messages "
            "(session_id, uuid, parent_uuid, source_path, byte_offset, "
            " timestamp_utc, entry_type, text, blocks_json, model, msg_id, "
            " req_id, cwd, git_branch, is_sidechain) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (PARENT_SESSION, f"{PARENT_SESSION}-1", None,
             _agent_path("ccc"), 900,
             (WINDOW_START + dt.timedelta(hours=6)).isoformat(),
             "assistant", "child", _blocks("child"), OPUS, "aaa-m", "aaa-r",
             "/repo/alpha", "main", 1))
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()


def test_a_replayed_subagent_row_does_not_unallocate_its_own_entry(
        tmp_path, monkeypatch):
    """Deduplication decides the bucket before the join does.

    Without it the turn key maps to two buckets, resolves to neither, and the
    entry's dollars are published as unallocated — overstating
    `unallocatedUsd` and stamping partial attribution on a fully attributable
    conversation.
    """
    ns = _stores(tmp_path, monkeypatch)
    _seed_replayed_subagent_row(ns)
    facts = _class_facts("subagent_fanout")
    assert facts.evidence["unallocatedUsd"].value == 0.0
    assert facts.evidence["identifiedSubagentCount"].value == 2
    assert facts.subjects[0].priced_entry_count == 2
    assert (kernel.QUALIFICATION_PARTIAL_ATTRIBUTION
            not in facts.subjects[0].qualifications)


# --- F8: the predicate goes through the extracted fold ------------------

def test_the_claude_evaluator_reaches_the_extracted_canonical_fold(
        tmp_path, monkeypatch):
    """`fold_claude_canonical` had exactly one caller, the wrapper it was
    extracted from, while the predicate restated ordering and association over
    the low-level primitives. That partial reuse is the root cause of F1.

    Asserting that the string `fold_claude_canonical` appears in the source of
    a HELPER passes whether or not the evaluator calls that helper, so it
    cannot see the defect class it was written for. Both legs below run
    against the EVALUATOR: the first observes it reaching the fold, and the
    second proves it DEPENDS on the fold, because a restated normalization
    would carry on answering while this one raises.
    """
    ns = _stores(tmp_path, monkeypatch)
    _seed_context_conversation(ns, session="sess-short", humans=2,
                               replies=[LARGE_REQUEST])
    sources = _sources()
    query = sources._conversation_query()
    real = query.fold_claude_canonical
    calls: list = []

    def _counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(query, "fold_claude_canonical", _counted)
    facts = _class_facts("short_high_context")
    assert facts.predicate_evaluated is True    # the evaluator actually ran
    assert calls                                # and it reached the fold

    def _refuse(*_args, **_kwargs):
        raise RuntimeError("the fold is the one statement of the predicate")

    monkeypatch.setattr(query, "fold_claude_canonical", _refuse)
    assert _class_facts("short_high_context").preempting_cause == \
        "calculation_failed"


def test_the_physical_row_predicate_wrappers_are_gone(sources):
    """`_claude_human_turns` and `_claude_associate` had no production caller
    — the evaluator folds once and calls the item-level helpers — so a test
    over them exercised a function nothing ships, which is the defect F10
    removed elsewhere."""
    for name in ("_claude_human_turns", "_claude_associate", "_by_session"):
        assert not hasattr(sources, name), name


# --- F-K: the dedup rule reads the uuid raw, exactly as the fold does ---

def test_the_fanout_dedup_reads_the_uuid_raw_not_through_str(
        tmp_path, monkeypatch):
    """`conversation_messages.uuid` is nullable, so a `str()` coercion agrees
    with the fold on nulls and disagrees on a literal `"None"` body: coerced,
    the two collide and the second row is dropped as a duplicate, its turn key
    finds no bucket, and its dollars are published as unallocated."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_claude_fanout(ns)
    conv = ns["open_conversations_db"]()
    cache = ns["open_cache_db"]()
    try:
        for index, (name, uuid) in enumerate(
                (("ccc", None), ("ddd", "None"))):
            path = _agent_path(name)
            _seed_session_file(cache, path=path, session_id=PARENT_SESSION)
            at = WINDOW_START + dt.timedelta(hours=4, minutes=index)
            conv.execute(
                "INSERT INTO conversation_messages "
                "(session_id, uuid, parent_uuid, source_path, byte_offset, "
                " timestamp_utc, entry_type, text, blocks_json, model, "
                " msg_id, req_id, cwd, git_branch, is_sidechain) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (PARENT_SESSION, uuid, None, path, 500 + index,
                 at.isoformat(), "assistant", "child", _blocks("child"),
                 OPUS, f"{name}-m", f"{name}-r", "/repo/alpha", "main", 1))
            _seed_entry(cache, path=path, offset=500 + index, at=at,
                        msg_id=f"{name}-m", req_id=f"{name}-r")
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()
    facts = _class_facts("subagent_fanout")
    assert facts.evidence["identifiedSubagentCount"].value == 4
    assert facts.evidence["unallocatedUsd"].value == 0.0


# --- F2: the Codex human-turn count is canonical, not physical ----------

def _insert_codex_message(conn, *, key, offset, at, turn_id, text,
                          record_family="response_item", kind="user",
                          digest=None, path=CODEX_PATH, root="root-a"):
    conn.execute(
        "INSERT INTO codex_conversation_messages "
        "(conversation_key, source_root_key, source_path, line_offset, "
        " timestamp_utc, turn_id, kind, record_family, content_digest, "
        " content_len, text) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (key, root, path, offset, at.isoformat(), turn_id, kind,
         record_family, digest if digest is not None else f"d{offset}",
         len(text), text))


def _seed_codex_prompt_shapes(ns, *, extra):
    """A main-thread Codex conversation with two REAL prompts plus `extra`.

    `extra` is a list of `(turn_id, text, record_family, digest)` user rows.
    Every one of them is a physical `kind='user'` row and none of them is a
    canonical non-empty `klass='prompt'`.
    """
    _seed_codex_short_context(ns, prompts=0)
    conv = ns["open_conversations_db"]()
    try:
        for index in range(2):
            _insert_codex_message(
                conv, key=CODEX_CONVERSATION, offset=100 + index,
                at=WINDOW_START + dt.timedelta(hours=1, minutes=index),
                turn_id="turn-a", text="a real prompt",
                digest=f"real-{index}")
        for index, (turn_id, text, family, digest) in enumerate(extra):
            _insert_codex_message(
                conv, key=CODEX_CONVERSATION, offset=200 + index,
                at=WINDOW_START + dt.timedelta(hours=2, minutes=index),
                turn_id=turn_id, text=text, record_family=family,
                digest=digest)
        conv.commit()
    finally:
        conv.close()


def test_codex_mirror_duplicates_count_once(tmp_path, monkeypatch):
    """The `event_msg` member of a digest-exact mirror pair is suppressed, so
    the pair is ONE canonical prompt."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_codex_prompt_shapes(ns, extra=[
        ("turn-a", "a mirrored prompt", "response_item", "mirror"),
        ("turn-a", "a mirrored prompt", "event_msg", "mirror"),
    ])
    facts = _class_facts("short_high_context", source="codex")
    assert facts.evidence["conversationCount"].value == 1
    assert facts.evidence["medianHumanTurns"].value == 3


# --- F12: the exception cause splits by KIND, not by layer --------------

def test_a_store_error_inside_an_evaluator_is_signal_unavailable(
        tmp_path, monkeypatch):
    """A failure a STORE actually produces keeps its store-shaped cause.

    The exemplar is a malformed image rather than `no such table`, because
    F-I narrowed the store-shaped branch: past the schema gate the store has
    been observed to carry every object our statements name, so one that names
    a missing schema object is our own SQL and is covered below.
    """
    ns = _stores(tmp_path, monkeypatch)
    _seed_churn(ns, compaction_before_window=False)
    sources = _sources()

    def _raise(*_a, **_k):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setitem(sources._S3_EVALUATORS, "cache_churn", _raise)
    facts = _class_facts("cache_churn")
    assert facts.preempting_cause == "signal_unavailable"


# --- F13: the remaining corrections -------------------------------------

def test_the_session_level_capacity_mark_follows_the_published_maximum(
        tmp_path, monkeypatch):
    """The flag was one boolean for the whole provider, so the qualification
    was stamped even when the published maximum came from a per-turn
    capacity."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_codex_short_context(ns, per_turn_window=400_000,
                              session_window=None)
    cache = ns["open_cache_db"]()
    conv = ns["open_conversations_db"]()
    try:
        # A second conversation whose capacity is session-level and whose
        # fraction is LOWER, so the published maximum is the per-turn one.
        other = "v1.root-a.other"
        other_path = "/tmp/codex/rollout-b.jsonl"
        _seed_codex_thread(cache, key=other, native="t2", root_thread="user",
                           context_window=500_000)
        cache.execute(
            "INSERT OR IGNORE INTO codex_session_files "
            "(path, size_bytes, mtime_ns, last_byte_offset, "
            " last_ingested_at, last_session_id, last_model, "
            " source_root_key) VALUES (?,?,?,?,?,?,?,?)",
            (other_path, 0, 0, 0, "2026-08-10T00:00:00Z", "sess-1",
             CODEX_MODEL, "root-a"))
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            " input_tokens, cached_input_tokens, output_tokens, "
            " reasoning_output_tokens, total_tokens, source_root_key, "
            " conversation_key, account_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (other_path, 2,
             (WINDOW_START + dt.timedelta(hours=2)).isoformat().replace(
                 "+00:00", "Z"),
             "sess-1", CODEX_MODEL, 410_000, 100, 500, 100, 410_500,
             "root-a", other, "unattributed"))
        for offset, (record_type, event_type, payload) in enumerate((
                ("session_meta", None, {"payload": {"type": "session_meta"}}),
                ("turn_context", None,
                 {"payload": {"type": "turn_context", "turn_id": "turn-b"}}),
                ("event_msg", "token_count",
                 {"payload": {"type": "token_count"}}))):
            conv.execute(
                "INSERT INTO codex_conversation_events "
                "(source_path, line_offset, source_root_key, "
                " conversation_key, native_thread_id, root_thread_id, "
                " parent_thread_id, timestamp_utc, record_type, event_type, "
                " turn_id, call_id, payload_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (other_path, offset, "root-a", other, "t2", "user", None,
                 (WINDOW_START + dt.timedelta(hours=2)).isoformat(),
                 record_type, event_type, None, None, json.dumps(payload)))
        _insert_codex_message(
            conv, key=other, offset=100,
            at=WINDOW_START + dt.timedelta(hours=2), turn_id="turn-b",
            text="a prompt", path=other_path, digest="other-1")
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()
    facts = _class_facts("short_high_context", source="codex")
    # 340,000 / 400,000 = 0.85 (per turn) against 410,000 / 500,000 = 0.82
    # (session level). The published maximum is the per-turn one.
    assert abs(facts.evidence["maxContextWindowFraction"].value - 0.85) < 1e-9
    assert (kernel.QUALIFICATION_SESSION_LEVEL_CAPACITY
            not in facts.evidence["maxContextWindowFraction"].qualifications)


def test_codex_capacity_is_read_only_from_a_turn_context_record(sources):
    """Spec 2.3 names `turn_context.model_context_window`. Accepting the key
    from any event payload takes a capacity from a record that never described
    a turn."""

    class _Event:
        def __init__(self, record_type, payload, turn_id=None):
            self.record_type = record_type
            self.turn_id = turn_id
            self.payload_json = json.dumps({"payload": payload})

    events = [
        _Event("event_msg", {"type": "token_count",
                             "model_context_window": 111_111,
                             "turn_id": "turn-x"}),
        _Event("turn_context", {"type": "turn_context",
                                "turn_id": "turn-y",
                                "model_context_window": 222_222}),
    ]
    assert sources._codex_turn_capacities(events) == {"turn-y": 222_222}


def test_the_fixture_helper_defaults_the_origin_category_not_a_thread_id():
    """`_inferred_codex_thread_source` falls back to the literal `user`, so a
    helper that defaults `root_thread_id` to the native thread id produces
    threads the classifier reads as ambiguous — a defect worked around at one
    call site rather than fixed at source."""
    builders = importlib.import_module("_fixture_builders")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE codex_conversation_threads ("
            " conversation_key TEXT, source_root_key TEXT, "
            " native_thread_id TEXT, root_thread_id TEXT, "
            " parent_thread_id TEXT, source_path TEXT, cwd TEXT, "
            " git_json TEXT, source_kind TEXT, context_window INTEGER, "
            " first_seen_utc TEXT, last_seen_utc TEXT)")
        builders.seed_codex_conversation_thread(
            conn, conversation_key="v1.root.a", source_root_key="root",
            native_thread_id="native-a", source_path="/x.jsonl", cwd="/repo")
        (root,) = conn.execute(
            "SELECT root_thread_id FROM codex_conversation_threads").fetchone()
    finally:
        conn.close()
    assert root == "user"


def test_the_dead_codex_helpers_are_gone(sources):
    """A tested function no production path uses, whose docstring describes
    canonical normalization while its body counts physical rows, certifies
    nothing."""
    assert not hasattr(sources, "_codex_associate")
    assert not hasattr(sources, "_CODEX_WINDOW_CONVERSATIONS_SQL")


def test_an_ambiguous_origin_publishes_its_own_gap_code_on_short_context(
        tmp_path, monkeypatch):
    """A mixed window, so the class stays established and the gap code it
    published is asserted rather than swallowed by a withheld verdict."""
    ns = _stores(tmp_path, monkeypatch)
    _seed_codex_short_context(ns)
    cache = ns["open_cache_db"]()
    conv = ns["open_conversations_db"]()
    try:
        other = "v1.root-a.vscode"
        other_path = "/tmp/codex/rollout-c.jsonl"
        _seed_codex_thread(cache, key=other, native="t3",
                           root_thread="vscode", context_window=400_000)
        cache.execute(
            "INSERT OR IGNORE INTO codex_session_files "
            "(path, size_bytes, mtime_ns, last_byte_offset, "
            " last_ingested_at, last_session_id, last_model, "
            " source_root_key) VALUES (?,?,?,?,?,?,?,?)",
            (other_path, 0, 0, 0, "2026-08-10T00:00:00Z", "sess-2",
             CODEX_MODEL, "root-a"))
        cache.execute(
            "INSERT INTO codex_session_entries "
            "(source_path, line_offset, timestamp_utc, session_id, model, "
            " input_tokens, cached_input_tokens, output_tokens, "
            " reasoning_output_tokens, total_tokens, source_root_key, "
            " conversation_key, account_key) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (other_path, 2,
             (WINDOW_START + dt.timedelta(hours=3)).isoformat().replace(
                 "+00:00", "Z"),
             "sess-2", CODEX_MODEL, 1_000, 100, 500, 100, 1_500, "root-a",
             other, "unattributed"))
        _insert_codex_message(
            conv, key=other, offset=100,
            at=WINDOW_START + dt.timedelta(hours=3), turn_id="turn-c",
            text="a prompt", path=other_path, digest="vscode-1")
        conv.commit()
        cache.commit()
    finally:
        conv.close()
        cache.close()
    facts = _class_facts("short_high_context", source="codex")
    assert facts.preempting_cause is None
    assert kernel.GAP_AMBIGUOUS_ORIGIN_CATEGORY in facts.population.gap_codes
    assert (kernel.GAP_UNKNOWN_CONTEXT_WINDOW
            not in facts.population.gap_codes)
    assert facts.population.evaluability_coverage < 1.0


# --- Task 3: the corrections the Task 2c review assigned ----------------

def _seed_accounting_population(ns):
    """Twenty-four priced entries over two models, two projects and two
    sessions, and no transcript rows at all.

    The four accounting classes take `min_priced_entries=20` and (for three of
    them) `min_distinct_subjects=2`, so `_seed_churn`'s two in-window entries
    withhold every one of them as `insufficient_population` — a report in which
    "the accounting classes still answer" cannot be told apart from one in
    which they were taken down too. This population reports a contributor.
    """
    cache = ns["open_cache_db"]()
    try:
        for index in range(24):
            expensive = index < 18
            session = "sess-acct-hot" if expensive else "sess-acct-cool"
            path = f"/tmp/projects/{session}.jsonl"
            _seed_session_file(
                cache, path=path, session_id=session,
                project=("/repo/hot" if expensive else "/repo/cool"))
            _seed_entry(
                cache, path=path, offset=1000 + index,
                at=WINDOW_START + dt.timedelta(minutes=7 * index),
                msg_id=f"acct-m{index}", req_id=f"acct-r{index}",
                model=(OPUS if expensive else CHEAP),
                input_tokens=(40_000 if expensive else 1_000),
                output_tokens=(8_000 if expensive else 200))
        cache.commit()
    finally:
        cache.close()


def _lock_the_conversations_store(sources, monkeypatch):
    """Make every `EXPLAIN` against `conversations.db` raise `database is
    locked` — the `SQLITE_BUSY_SNAPSHOT` shape this store actually produces
    while `_conversation_sync_pass` commits, and the one shape the connection's
    `busy_timeout` does not cover.

    Only `EXPLAIN` raises, so the failure originates in the SCHEMA GATE rather
    than in an evaluator. The gate is the site under test.
    """
    real_execute = sources._execute
    conversations_ids: set[int] = set()
    real_connection = sources.StoreBundle.connection

    def _connection(self, kind):
        conn = real_connection(self, kind)
        if kind == "conversations":
            conversations_ids.add(id(conn))
        return conn

    def _locked(conn, sql, params=()):
        if id(conn) in conversations_ids and sql.startswith("EXPLAIN"):
            raise sqlite3.OperationalError("database is locked")
        return real_execute(conn, sql, params)

    monkeypatch.setattr(sources.StoreBundle, "connection", _connection)
    monkeypatch.setattr(sources, "_execute", _locked)


def test_a_locked_conversations_store_withholds_only_the_three_s3_classes(
        tmp_path, monkeypatch):
    """The schema gate ran OUTSIDE the component backstop, at both of its call
    sites, so an `OperationalError` it re-raises escaped every handler in the
    adapter and in `cmd_explain`: an uncaught traceback on the CLI and a 500 on
    the route, where the designed behaviour is that the three conversation-
    derived classes withhold and the four accounting classes still answer.
    """
    ns = _stores(tmp_path, monkeypatch)
    _seed_churn(ns, compaction_before_window=False)
    _seed_accounting_population(ns)
    sources = _sources()
    _lock_the_conversations_store(sources, monkeypatch)
    report = sources.build_diagnosis(_scope(), measured_at=WINDOW_END,
                                     transcripts_visible=True)
    classes = {c.contributor_class: c for c in report.results[0].classes}
    for kind in ("cache_churn", "short_high_context", "subagent_fanout"):
        assert classes[kind].code == "signal_unavailable", kind
    # A healthy accounting report beside them, not merely seven present keys:
    # the four accounting classes shaped subjects over a population the lock
    # never touched, and at least one of them reports a priced row.
    rows = [row for kind in ("model_mix", "project_concentration",
                             "session_concentration", "five_hour_bursts")
            for row in classes[kind].rows]
    assert rows, classes
    assert any(row.observed_usd.state == "available"
               and row.observed_usd.value > 0.0 for row in rows), rows


def test_our_own_sql_failures_are_never_classified_as_store_failures(sources):
    """F6: a syntax error from a window function on an older SQLite, a missing
    function and a missing collation are all our code or our environment. Each
    reported a store cause, which tells the user to fix a store that is fine.
    """
    ours = (
        sqlite3.OperationalError('near "OVER": syntax error'),
        sqlite3.OperationalError("no such function: ROW_NUMBER"),
        sqlite3.OperationalError("no such collation sequence: NOCASE_X"),
        sqlite3.OperationalError("no such column: typo_here"),
        sqlite3.ProgrammingError("Incorrect number of bindings supplied"),
    )
    for exc in ours:
        assert sources._is_store_failure(exc) is False, exc
    theirs = (
        sqlite3.DatabaseError("database disk image is malformed"),
        sqlite3.OperationalError("database is locked"),
        sqlite3.OperationalError("disk I/O error"),
    )
    for exc in theirs:
        assert sources._is_store_failure(exc) is True, exc
