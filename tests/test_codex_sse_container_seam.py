"""#968 T8: the Codex live-tail polling seam over containers (spec 5.9).

Every test drives the real ``_run_conversation_events_stream`` through the real
qualified handler. The peer probe is replaced so a stream runs an exact number
of poll cycles and a scripted action can run before a given cycle; nothing
else about the driver is stubbed.
"""
from __future__ import annotations

import io
import pathlib
import sys
import types

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from _codex_zstd_fixtures import conversation_records, write_rollout  # noqa: E402
from test_codex_publication_barrier import SESSION, _cache, _compress, _key, _name, _sync, env  # noqa: E402,F401 (env is a fixture)
from test_codex_publication_barrier_readers import _accounts, _conv  # noqa: E402


class _StreamHandler:
    """The handler surface the real live-tail stream touches."""

    no_sync = False

    def __init__(self) -> None:
        self.wfile = io.BytesIO()
        self.responses: list = []
        self.errors: list[str] = []

    def send_response(self, code, message=None) -> None:
        self.responses.append(code)

    def send_header(self, *_args) -> None:
        pass

    def end_headers(self) -> None:
        pass

    def _respond_json(self, code, body) -> None:
        self.responses.append((code, body))

    def log_error(self, fmt, *args) -> None:
        self.errors.append(fmt % args)

    def frames(self, name: str) -> int:
        return self.wfile.getvalue().decode("utf-8").count(f"event: {name}\n")


def _conversation_module(ns):
    ns["DashboardHTTPHandler"]  # loads the dashboard siblings
    return sys.modules["_cctally_dashboard_conversation"]


def _script_cycles(conv, monkeypatch, cycles: int, actions: dict) -> dict:
    """The stream runs exactly ``cycles`` polls; ``actions[n]`` runs before
    poll ``n`` (1-based). ``state["cycle"]`` is 0 until the first poll."""
    state = {"cycle": 0}

    def peer_gone(handler, *, timeout=0.0):
        state["cycle"] += 1
        if state["cycle"] > cycles:
            return True
        action = actions.get(state["cycle"])
        if action is not None:
            action()
        return False

    monkeypatch.setattr(conv, "_request_peer_gone", peer_gone)
    monkeypatch.setattr(conv, "_LIVE_TAIL_DEBOUNCE", 0.0)
    return state


def _run_codex_stream(ns, monkeypatch, key, *, account=None, cycles=8,
                      actions=None, reset_every=3, after_ingest=None,
                      before_accounting=None):
    """The real qualified Codex live tail. Returns the handler and the
    ``only_paths`` of every transcript ingest after the connect ingest."""
    conv = _conversation_module(ns)
    # #787 / #861 spec 5.9: the stream ingests through the request entries,
    # whose bodies call these full functions.
    cache = sys.modules["_cctally_cache"]
    import _cctally_transcript_index as index
    real = index.sync_transcripts
    real_accounting = cache.sync_codex_cache
    monkeypatch.setattr(conv, "_LIVE_TAIL_FILE_RESET_EVERY", reset_every)
    state = _script_cycles(conv, monkeypatch, cycles, actions or {})
    ingests: list = []
    accounting_ingests: list = []
    transcript_stats: list = []

    def transcript(provider, **kwargs):
        if state["cycle"]:            # the connect ingest runs before poll 1
            ingests.append(sorted(kwargs.get("only_paths") or ()))
        stats = real(provider, **kwargs)
        if state["cycle"]:
            transcript_stats.append(stats)
        if state["cycle"] and after_ingest is not None:
            after_ingest()
        return stats

    def accounting(writer, **kwargs):
        if state["cycle"]:
            accounting_ingests.append(sorted(kwargs.get("only_paths") or ()))
            if before_accounting is not None:
                before_accounting()
        return real_accounting(writer, **kwargs)

    monkeypatch.setattr(cache, "sync_codex_cache", accounting)
    monkeypatch.setattr(index, "sync_transcripts", transcript)
    handler = _StreamHandler()
    conv._qualified_conversation_events(handler, key, account)
    assert handler.errors == [], handler.errors
    assert handler.responses == [200], handler.responses
    assert handler.frames("baselined") == 1
    handler.accounting_ingests = accounting_ingests
    handler.transcript_stats = transcript_stats
    return handler, ingests


def _message_count(key) -> int:
    import _lib_transcript_reader
    with _lib_transcript_reader.open_reader("codex") as reader:
        return reader.execute(
            "SELECT COUNT(*) FROM codex_conversation_messages "
            "WHERE conversation_key=?", (key,)).fetchone()[0]


@pytest.mark.parametrize("scoped", [False])
def test_unchanged_plain_and_compressed_files_are_never_rescheduled(
        env, monkeypatch, scoped):
    """A plain and a compressed contributor, neither changing: no poll ever
    reschedules either (including the unscoped stream's child discovery)."""
    ns, provider, day, _ = env
    a, b = day / _name(11, 1), day / _name(12, 2)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a"))
    _compress(a)
    write_rollout(b, conversation_records(1, session_id=SESSION, label="b"))
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    handler, ingests = _run_codex_stream(
        ns, monkeypatch, key, account=_accounts(ns)[0] if scoped else None)
    assert ingests == []
    assert handler.frames("tail") == 0


@pytest.mark.parametrize("scoped", [True])
def test_a_compression_after_connect_is_observed_once(env, monkeypatch, scoped):
    """The plain -> compressed transition is observed (not skipped), ingested
    once, and stays quiet through pending verification and its adoption."""
    ns, provider, day, _ = env
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(3, session_id=SESSION, label="a"))
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    before = _message_count(key)

    def verify():
        _cache().run_codex_container_verification_drain(wait_for_requests=False)

    handler, ingests = _run_codex_stream(
        ns, monkeypatch, key, account=_accounts(ns)[0] if scoped else None,
        actions={2: lambda: _compress(a), 5: verify})
    assert ingests == [[str(a)]]
    # The scoped stream waits quietly for accounting adoption, then retries
    # once to advance transcripts. Pending accounting is never polled as an
    # ingest on every cycle.
    assert handler.accounting_ingests == [[str(a)]] * (2 if scoped else 1)
    # An unscoped stream emits for every clean ingest; a scoped one only when
    # its account's rows changed, and an equal-content compression changes none.
    assert handler.frames("tail") == (0 if scoped else 1)
    assert _message_count(key) == before


def test_a_stream_without_a_seam_keeps_the_integer_probe(env, monkeypatch,
                                                          tmp_path):
    """Claude streams pass no seam: an integer committed cursor stays quiet
    while unchanged and reschedules exactly once on growth."""
    ns, *_ = env
    conv = _conversation_module(ns)
    path = tmp_path / "claude-session.jsonl"
    path.write_text("{}\n")
    committed = {str(path): path.stat().st_size}
    calls: list = []

    def ingest(changed):
        calls.append(list(changed))
        committed[str(path)] = path.stat().st_size
        return types.SimpleNamespace(targeted_clean=True)

    def grow():
        with path.open("a", encoding="utf-8") as fh:
            fh.write("{}\n")

    _script_cycles(conv, monkeypatch, 6, {3: grow})
    handler = _StreamHandler()
    conv._run_conversation_events_stream(
        handler, None, passive=False, tail_data={"sessionId": "s1"},
        resolve=lambda: [str(path)], ingest=ingest,
        cached_sigs=lambda paths: {p: committed.get(p) for p in paths})
    # #787 / #861 spec 5.9: the writer phase runs only on growth, so a
    # connect whose committed cursor already matches ingests nothing.
    assert calls == [[str(path)]]   # the growth only
    assert handler.frames("tail") == 1


def test_a_container_replaced_during_ingest_is_observed_again(env, monkeypatch):
    """An acknowledgment names the pre-ingest container, so a replacement
    arriving during that ingest must trigger one more observation."""
    ns, _provider, day, _ = env
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(2, session_id=SESSION, label="a"))
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    before = _message_count(key)
    replaced = []

    def replace_once():
        if not replaced:
            write_rollout(a, conversation_records(3, session_id=SESSION,
                                                   label="replacement"))
            replaced.append(_compress(a))

    handler, ingests = _run_codex_stream(
        ns, monkeypatch, key, actions={2: lambda: _compress(a)},
        after_ingest=replace_once)
    assert len(replaced) == 1
    assert ingests == [[str(a)], [str(a)]]
    assert handler.frames("tail") == 2
    # What the replacement says is readable at once, before its certificate.
    assert _message_count(key) > before


# ── #970: archive moves (spec 5.8, A8) ───────────────────────────────────────

@pytest.mark.parametrize("kind,scoped", [("plain", False)])
def test_a_move_after_connect_is_observed_once(env, monkeypatch, kind, scoped):
    """#970 A8: an archive move of a watched contributor is observed (not read
    as a vanished file), adopted by one targeted ingest, and quiet afterwards.
    Detects a missed change — a probe that cannot see the archive reads the
    moved rollout as unstatable and skips it, so the move (and any later
    append in the archive) is never ingested — and the perpetual loop in
    which a committed signature without the location re-ingests it on every
    poll for the life of the stream."""
    ns, provider, day, _ = env
    a = day / _name(11, 1)
    write_rollout(a, conversation_records(3, session_id=SESSION, label="a"))
    container = _compress(a) if kind == "zstd" else a
    _sync(ns)
    _conv(ns)
    key = _key(ns, a)
    before = _message_count(key)
    archive = provider / "archived_sessions"

    def move():
        archive.mkdir(exist_ok=True)
        container.rename(archive / container.name)

    handler, ingests = _run_codex_stream(
        ns, monkeypatch, key, account=_accounts(ns)[0] if scoped else None,
        actions={2: move})
    assert ingests == [[str(a)]]
    assert handler.accounting_ingests == [[str(a)]]
    assert handler.frames("tail") == (0 if scoped else 1)
    assert _message_count(key) == before
