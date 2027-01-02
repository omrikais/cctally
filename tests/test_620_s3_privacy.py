"""#620 S3 — the privacy canaries (acceptance C4, C10, spec §6.6).

Two independent claims are tested here.

The first is the digest's. `generationId` is published, so a digest computed
over raw bodies, `blocks_json`, `content_digest` or payload JSON would let any
caller test transcript-content equality. The canary is scoped to
SEMANTICALLY INERT text on purpose: demanding that *any* text change preserve
the digest would contradict the mutation checks, because message text is
precisely what determines the retained compaction sentinel.

The second is the report's. A corpus seeded with distinctive marker strings
in prompts, titles, paths and tool payloads must produce no output —
terminal, JSON, stderr, error or LOG LINE — containing any marker. The
docstring claimed the last two before this session covered them; both channels
are captured here now, and a control proves the capture is live rather than
silently empty.

The corpus covers BOTH providers. The Codex predicate reads message text to
decide whether a prompt is empty, and it resolves thread identities, source
roots and conversation keys that a Claude corpus never exercises, so a
Claude-only canary leaves the whole Codex read path unwitnessed.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import io
import json
import logging
import pathlib
import sys

import pytest

import _lib_diagnosis as kernel
from _transcript_seed import codex_thread
from _transcript_store import CodexStore, store_in
from conftest import load_script, redirect_paths

UTC = dt.timezone.utc
WINDOW_START = dt.datetime(2026, 8, 10, tzinfo=UTC)
WINDOW_END = dt.datetime(2026, 8, 17, tzinfo=UTC)

# Planted in prompts, replies, titles, filesystem paths and tool payloads.
MARKERS = (
    "ZZMARKERPROMPTZZ", "ZZMARKERREPLYZZ", "ZZMARKERTITLEZZ",
    "ZZMARKERPATHZZ", "ZZMARKERTOOLZZ", "ZZMARKERPROJECTZZ",
    "ZZMARKERSESSIONZZ",
)

# The Codex half. Its identities are shaped differently — a conversation key, a
# source-root key, a native and a parent thread id — and each one is an opaque
# provider identity the diagnosis must never publish.
CODEX_MARKERS = (
    "ZZMARKERCODEXPROMPTZZ", "ZZMARKERCODEXKEYZZ", "ZZMARKERCODEXROOTZZ",
    "ZZMARKERCODEXTHREADZZ", "ZZMARKERCODEXPATHZZ", "ZZMARKERCODEXCWDZZ",
)


def _sources():
    module = sys.modules.get("_cctally_diagnosis_sources")
    if module is None:
        module = importlib.import_module("_cctally_diagnosis_sources")
    return module


def _diagnosis():
    return importlib.import_module("_cctally_diagnosis")


def _scope(source="claude"):
    return _sources().DiagnosisScope(
        source=source, account_key=None,
        window_start=WINDOW_START, window_end=WINDOW_END,
        effective_speed=None, display_tz="UTC",
    )


def _seed_stores(ns, store, *, prose, marker_paths=False):
    """One Claude conversation plus its priced accounting rows."""
    for opener in ("open_db", "open_cache_db"):
        conn = ns[opener]()
        conn.close()

    # TWO sessions, projects and models, so the report actually reaches a
    # `contributor` verdict and renders rows. A corpus that withheld every
    # class would pass the marker canary while exercising none of the row,
    # label or next-step surfaces the markers could leak through.
    if marker_paths:
        sessions = ("ZZMARKERSESSIONZZ-1", "ZZMARKERSESSIONZZ-2")
        projects = ("/repo/ZZMARKERPROJECTZZ-a", "/repo/ZZMARKERPROJECTZZ-b")
        paths = tuple("ZZMARKERPATHZZ/%s.jsonl" % s for s in sessions)
    else:
        sessions = ("sess-a", "sess-b")
        projects = ("/repo/alpha", "/repo/beta")
        paths = tuple("projects/%s.jsonl" % s for s in sessions)
    session, name, project = sessions[0], paths[0], projects[0]
    paths = tuple(str(store.path(one)) for one in paths)
    models = ("claude-opus-4-20250514", "claude-haiku-4-20250514")

    cache = ns["open_cache_db"]()
    try:
        moment = WINDOW_START + dt.timedelta(hours=1)
        for slot in range(2):
            cache.execute(
                "INSERT OR IGNORE INTO session_files "
                "(path, size_bytes, mtime_ns, last_byte_offset, "
                " last_ingested_at, session_id, project_path) "
                "VALUES (?,?,?,?,?,?,?)",
                (paths[slot], 0, 0, 0, "2026-08-10T00:00:00Z",
                 sessions[slot], projects[slot]),
            )
        for index in range(40):
            slot = 0 if index < 30 else 1
            cache.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, cache_create_1h_tokens, account_key, "
                " msg_id, req_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (paths[slot], index,
                 (moment + dt.timedelta(minutes=index)).isoformat(),
                 models[slot], 1000, 500, 200, 100, 100,
                 "unattributed", f"msg-{index}", f"req-{index}"),
            )
        # The two assistant turns the compaction canary rests on. The first
        # establishes a high running maximum of cached prefix; the second
        # re-creates the bulk of it and is FLAGGED — unless a compaction row
        # between them reset the maximum, which is the whole point of the
        # canary. Without a turn whose flagging the compaction decides, a
        # compaction change moves no published figure and the canary would
        # assert nothing.
        for offset, (msg, cc, cr) in enumerate(
                (("a1", 5_000, 60_000), ("a2", 40_000, 100))):
            cache.execute(
                "INSERT INTO session_entries "
                "(source_path, line_offset, timestamp_utc, model, "
                " input_tokens, output_tokens, cache_create_tokens, "
                " cache_read_tokens, cache_create_1h_tokens, account_key, "
                " msg_id, req_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (paths[0], 100 + offset,
                 (moment + dt.timedelta(minutes=100 + offset)).isoformat(),
                 models[0], 1000, 500, cc, cr, 0,
                 "unattributed", f"msg-{msg}", f"req-{msg}"),
            )
        cache.commit()
    finally:
        cache.close()

    moment = WINDOW_START + dt.timedelta(hours=1)
    # Human, assistant, human, assistant — so `prose[1]` sits BETWEEN the two
    # priced assistant turns and decides whether the second one is flagged as a
    # cache rebuild.
    rows = []
    for slot, body in enumerate(prose):
        rows.append({"entry_type": "human", "text": body})
        rows.append({"entry_type": "assistant", "text": f"reply {slot}",
                     "model": "claude-opus-4-20250514",
                     "msg_id": f"msg-a{slot + 1}", "req_id": f"req-a{slot + 1}"})
    for index, row in enumerate(rows):
        store.message(
            session_id=session, uuid=f"{session}-u{index}", source_path=name,
            timestamp_utc=(moment + dt.timedelta(minutes=index)).isoformat(),
            cwd=project, git_branch="main", **row)
    store.title(session, "ZZMARKERTITLEZZ" if marker_paths
                else "an ordinary title", source_path=name)
    store.publish()


# --- 1.3 / 6.6 the marker corpus ----------------------------------------

@pytest.fixture
def marker_store(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    _seed_stores(
        ns, store_in(ns, monkeypatch, tmp_path),
        prose=("ZZMARKERPROMPTZZ please do the thing",
               "ZZMARKERREPLYZZ here is the answer",
               "the tool said ZZMARKERTOOLZZ"),
        marker_paths=True,
    )
    return ns


def test_no_marker_string_reaches_any_output(marker_store):
    sources = _sources()
    diagnosis = _diagnosis()
    scope = _scope()
    report = sources.build_diagnosis(scope, measured_at=WINDOW_END,
                                     transcripts_visible=True)
    wire = diagnosis.diagnosis_to_wire(report, scopes={"claude": scope})
    terminal = diagnosis.render_terminal(report)
    serialized = json.dumps(wire)
    for marker in MARKERS:
        assert marker not in serialized, marker
        assert marker not in terminal, marker


def test_no_marker_reaches_the_published_generation(marker_store):
    """`generationId` is on the wire, so its inputs are as exposed as the body
    is. The conversations component digests derived facts only."""
    sources = _sources()
    scope = _scope()
    plan = kernel.resolve_policy_plan("claude", transcripts_visible=True)
    bundle = sources.StoreBundle(scope, plan)
    try:
        rows, _payload = sources._read_conversations_component(scope, bundle)
    finally:
        bundle.close()
    blob = "\x1f".join(str(value) for row in rows for value in row)
    for marker in MARKERS:
        assert marker not in blob, marker


def test_the_marker_corpus_is_not_vacuous(marker_store):
    """A corpus whose markers were never stored would pass the canary above
    while proving nothing."""
    with _sources().query_session("transcripts-claude") as conn:
        [(name, records)] = conn.execute(
            "SELECT f.path, COUNT(*) FROM record r JOIN file f "
            "ON f.id = r.file_id GROUP BY f.id").fetchall()
    text = pathlib.Path(name).read_text()
    for marker in MARKERS:
        assert marker in text or marker in name, marker
    assert records >= 6

    # And the report must actually render rows over that corpus, or the
    # canary would be checking output no marker could ever have reached.
    sources = _sources()
    scope = _scope()
    report = sources.build_diagnosis(scope, measured_at=WINDOW_END,
                                     transcripts_visible=True)
    rows = [row for result in report.results for row in result.contributors]
    assert rows, "the marker corpus produced no contributor row to inspect"


# --- the Codex half of the corpus ---------------------------------------

def _seed_codex_marker_store(root):
    """A Codex corpus whose every identity and body carries a marker.

    Shaped so BOTH Codex conversation-derived classes actually run:
    `short_high_context` reads the prompts and the turns of the index, and
    `subagent_fanout` resolves `codex_conversation_threads` against
    `codex_session_entries`. A corpus that reached neither would pass this
    canary while witnessing nothing.
    """
    home = root / "ZZMARKERCODEXROOTZZ" / "ZZMARKERCODEXPATHZZ"
    parent = "ZZMARKERCODEXTHREADZZ-ZZMARKERCODEXKEYZZ-p"
    for slot, (name, origin) in enumerate((
            ("p", "user"), ("a", "subagent"), ("b", "subagent"))):
        at = WINDOW_START + dt.timedelta(minutes=70 * slot)
        codex_thread(
            home, parent[:-1] + name, at=at, origin=origin,
            parent=parent if slot else None, cwd="/repo/ZZMARKERCODEXCWDZZ",
            context_window=400_000, turns=[(
                f"turn-{name}", 400_000,
                [f"ZZMARKERCODEXPROMPTZZ please do the thing {index}"
                 for index in range(2)],
                [(at + dt.timedelta(minutes=5 * index), 360_000)
                 for index in range(14)])])
    return home


@pytest.fixture
def codex_marker_store(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    ns["open_db"]().close()
    monkeypatch.setenv("CODEX_HOME", str(_seed_codex_marker_store(tmp_path)))
    CodexStore().sync()
    return ns


def test_no_codex_marker_reaches_any_output(codex_marker_store):
    sources = _sources()
    diagnosis = _diagnosis()
    scope = _scope("codex")
    report = sources.build_diagnosis(scope, measured_at=WINDOW_END,
                                     transcripts_visible=True)
    wire = diagnosis.diagnosis_to_wire(report, scopes={"codex": scope})
    terminal = diagnosis.render_terminal(report)
    serialized = json.dumps(wire)
    for marker in CODEX_MARKERS:
        assert marker not in serialized, marker
        assert marker not in terminal, marker


def test_no_codex_marker_reaches_the_published_generation(codex_marker_store):
    """The CONVERSATIONS component, which is the one spec 4.5 governs.

    It is digested over exactly the derived facts the report publishes or
    aggregates, so it is an equality oracle only for facts the response body
    already discloses. The `cache` component is a different object with a
    different rule: it digests the accounting rows themselves, identities and
    source paths included, exactly as it did in S2, and S3 neither widened nor
    narrowed it.
    """
    sources = _sources()
    scope = _scope("codex")
    plan = kernel.resolve_policy_plan("codex", transcripts_visible=True)
    bundle = sources.StoreBundle(scope, plan)
    try:
        rows, _payload = sources._read_conversations_component(scope, bundle)
    finally:
        bundle.close()
    assert rows, "the conversations component digested nothing at all"
    blob = "\x1f".join(str(value) for row in rows for value in row)
    for marker in CODEX_MARKERS:
        assert marker not in blob, marker


# --- 6.6: stderr and log lines are output too ---------------------------

class _Captured:
    """Everything the process said, on every channel a marker could reach."""

    def __init__(self) -> None:
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.records: list[str] = []

    @property
    def text(self) -> str:
        return "\n".join([self.stdout.getvalue(), self.stderr.getvalue(),
                          *self.records])


@contextlib.contextmanager
def _capture_every_channel():
    """Capture stdout, stderr AND log records.

    The `cctally` logger sets `propagate = False` once it has been configured,
    so a handler on the ROOT logger alone can miss every line this code emits.
    A handler is attached to both.
    """
    captured = _Captured()

    class _Sink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.records.append(record.getMessage())

    sink = _Sink(level=logging.DEBUG)
    loggers = [logging.getLogger(), logging.getLogger("cctally")]
    previous = [(logger, logger.level) for logger in loggers]
    for logger in loggers:
        logger.addHandler(sink)
        logger.setLevel(logging.DEBUG)
    try:
        with contextlib.redirect_stdout(captured.stdout), \
                contextlib.redirect_stderr(captured.stderr):
            yield captured
    finally:
        for logger in loggers:
            logger.removeHandler(sink)
        for logger, level in previous:
            logger.setLevel(level)


def test_the_capture_itself_sees_all_three_channels():
    """The control. A canary over a capture that silently collected nothing
    would pass over every corpus, including one that leaked on every line."""
    with _capture_every_channel() as captured:
        print("CANARYSTDOUT")
        print("CANARYSTDERR", file=sys.stderr)
        logging.getLogger("cctally.canary").error("CANARYLOG")
        logging.getLogger("some.other.module").error("CANARYROOTLOG")
    assert "CANARYSTDOUT" in captured.text
    assert "CANARYSTDERR" in captured.text
    assert "CANARYLOG" in captured.text
    assert "CANARYROOTLOG" in captured.text


def _render_everything(source):
    sources = _sources()
    diagnosis = _diagnosis()
    scope = _scope(source)
    report = sources.build_diagnosis(scope, measured_at=WINDOW_END,
                                     transcripts_visible=True)
    sys.stdout.write(json.dumps(
        diagnosis.diagnosis_to_wire(report, scopes={source: scope})))
    sys.stdout.write(diagnosis.render_terminal(report))


def test_no_marker_reaches_stderr_or_a_log_line(marker_store):
    """Spec 6.6 names errors and log lines alongside the wire and the terminal,
    and this module's docstring has claimed that coverage since S3 Task 1
    without any test behind it."""
    with _capture_every_channel() as captured:
        _render_everything("claude")
    for marker in MARKERS:
        assert marker not in captured.text, marker


def test_no_codex_marker_reaches_stderr_or_a_log_line(codex_marker_store):
    with _capture_every_channel() as captured:
        _render_everything("codex")
    for marker in CODEX_MARKERS:
        assert marker not in captured.text, marker
