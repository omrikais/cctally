"""#789/#863 Task B T1, F9 (adapter part): every runtime sync goes through
`discovery_sync`, which in T1 changes nothing a caller passes or receives."""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for extra in (REPO_ROOT / "bin", REPO_ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from conftest import load_script, redirect_paths  # noqa: E402

_SYNC_NAMES = {
    ("claude", "accounting"): "sync_cache",
    ("codex", "accounting"): "sync_codex_cache",
    ("claude", "transcripts"): "sync_claude_conversations",
    ("codex", "transcripts"): "sync_codex_conversations",
}


@pytest.fixture
def ns(tmp_path, monkeypatch):
    ns = load_script()
    redirect_paths(ns, monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-absent"))
    return ns


def _cache():
    return sys.modules["_cctally_cache"]


class _Spy:
    def __init__(self, result):
        self.result = result
        self.calls: list = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


@pytest.mark.parametrize("provider,consumer", sorted(_SYNC_NAMES))
@pytest.mark.parametrize("kwargs,plan_mode", [
    ({}, "full"),
    ({"only_paths": None}, "full"),
    ({"only_paths": {"/r/a.jsonl"}, "lock_timeout": 0}, "targeted"),
    ({"progress": print, "rebuild": False}, "full"),
])
def test_adapter_passes_arguments_and_result_through(
        ns, monkeypatch, provider, consumer, kwargs, plan_mode):
    """Detects: an adapter that adds, drops or rewrites a sync argument (a
    spy-shaped `lambda conn:` caller would raise on an injected keyword,
    and a dropped `lock_timeout` would block a non-blocking caller), routes
    a provider/consumer pair to the wrong sync, or hands the caller anything
    but the sync's own result."""
    cache = _cache()
    sentinel_stats = object()
    spy = _Spy(sentinel_stats)
    monkeypatch.setattr(cache, _SYNC_NAMES[(provider, consumer)], spy)
    conn = object()
    for role in ("holder", "observer", "one_shot", "explicit"):
        spy.calls.clear()
        result = cache.discovery_sync(conn, provider, consumer, role=role,
                                      **kwargs)
        assert spy.calls == [((conn,), kwargs)]
        assert result.stats is sentinel_stats
        assert result.plan_mode == plan_mode
        assert result.outstanding_paths == frozenset()


def test_adapter_uses_the_callers_sync_function(ns):
    """Detects: an adapter that bypasses the sync function its caller
    resolved, which would ignore the caller's own module seam."""
    cache = _cache()
    spy = _Spy("stats")
    result = cache.discovery_sync("conn", "codex", "transcripts",
                                  role="holder", sync_fn=spy, maintenance="caller")
    assert spy.calls == [(("conn",), {"maintenance": "caller"})]
    assert result.stats == "stats"


@pytest.mark.parametrize("provider,consumer,role", [
    ("gemini", "accounting", "one_shot"),
    ("claude", "billing", "one_shot"),
    ("claude", "accounting", "daemon"),
])
def test_adapter_refuses_an_unknown_axis_before_syncing(
        ns, monkeypatch, provider, consumer, role):
    """Detects: a misspelled role or consumer silently treated as some
    default, which T3 would then plan and acknowledge under."""
    cache = _cache()
    spy = _Spy(None)
    for name in _SYNC_NAMES.values():
        monkeypatch.setattr(cache, name, spy)
    with pytest.raises(ValueError):
        cache.discovery_sync(object(), provider, consumer, role=role)
    assert spy.calls == []


class _Adapter:
    """Records each `discovery_sync` call's axes, then delegates."""

    def __init__(self, real):
        self.real = real
        self.calls: list = []

    def __call__(self, conn, provider, consumer, *, role, **kwargs):
        self.calls.append((provider, consumer, role))
        return self.real(conn, provider, consumer, role=role, **kwargs)


_T0 = dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc)
_T1 = dt.datetime(2026, 7, 2, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize("reader,provider,fallback", [
    ("get_entries", "claude", "_collect_entries_direct"),
    ("get_claude_session_entries", "claude",
     "_direct_parse_claude_session_entries"),
    ("get_codex_entries", "codex", "_collect_codex_entries_direct"),
])
def test_reporting_readers_route_one_shot_and_keep_their_result(
        ns, monkeypatch, reader, provider, fallback):
    """Detects: a reporting read that syncs around the adapter (T3's
    covered plan and acknowledgement would never apply to CLI reports), or
    one that no longer receives the sync's own result: a contended result
    must still send it to its direct-parse fallback."""
    cache = _cache()
    adapter = _Adapter(cache.discovery_sync)
    monkeypatch.setattr(cache, "discovery_sync", adapter)
    stats_cls = (cache.IngestStats if provider == "claude"
                 else cache.CodexIngestStats)
    spy = _Spy(stats_cls(lock_contended=True))
    monkeypatch.setattr(cache, _SYNC_NAMES[(provider, "accounting")], spy)
    marker = ["direct-parse"]
    monkeypatch.setattr(cache, fallback, lambda *_a, **_k: marker)
    assert getattr(cache, reader)(_T0, _T1) is marker
    assert adapter.calls == [(provider, "accounting", "one_shot")]
    assert len(spy.calls) == 1
    args, kwargs = spy.calls[0]
    assert len(args) == 1 and kwargs == {}


def test_cache_sync_routes_every_leg_explicit(ns, monkeypatch):
    """Detects: `cache-sync`, the explicit reconciliation command, syncing a
    store around the adapter, or a leg whose arguments changed."""
    cache = _cache()
    adapter = _Adapter(cache.discovery_sync)
    monkeypatch.setattr(cache, "discovery_sync", adapter)
    accounting = _Spy(cache.IngestStats())
    transcripts = _Spy(cache.IngestStats())
    monkeypatch.setattr(cache, "sync_cache", accounting)
    monkeypatch.setattr(cache, "sync_claude_conversations", transcripts)
    args = argparse.Namespace(source="claude", rebuild=False,
                              prune_orphans=False, prune_conversations=False)
    assert ns["cmd_cache_sync"](args) == 0
    assert adapter.calls == [("claude", "accounting", "explicit"),
                             ("claude", "transcripts", "explicit")]
    (acc_args, acc_kwargs), = accounting.calls
    assert sorted(acc_kwargs) == ["lock_timeout", "progress", "rebuild"]
    assert acc_kwargs["rebuild"] is False and acc_kwargs["lock_timeout"] is None
    (_t_args, t_kwargs), = transcripts.calls
    assert t_kwargs == {"rebuild": False, "lock_timeout": None}


#: Calls of a sync entry point that stay outside the adapter, by enclosing
#: top-level function: the module-namespace shims, the adapter itself, the
#: live-tail request writers (spec 5.8: unchanged, never acknowledge) and the
#: admitted maintenance executors, which re-read named paths under their own
#: reset, verification and heal contracts and never acknowledge either.
_UNROUTED = {
    ("_cctally_cache.py", "discovery_sync"),
    ("_cctally_cache.py", "sync_cache_request"),
    ("_cctally_cache.py", "sync_codex_cache_request"),
    ("_cctally_cache.py", "sync_claude_conversations_request"),
    ("_cctally_cache.py", "sync_codex_conversations_request"),
    ("_cctally_cache.py", "_apply_codex_verdict"),
    ("_cctally_cache.py", "_run_codex_ingest_catch_up_unit"),
    ("_cctally_cache.py", "run_codex_reset_drain"),
    ("_cctally_cache.py", "run_codex_admitted_heal"),
    ("_cctally_tui.py", "sync_cache"),
    ("_cctally_tui.py", "sync_codex_cache"),
    ("_cctally_record.py", "sync_cache"),
}


def _called_name(call: ast.Call):
    func = call.func
    return (func.id if isinstance(func, ast.Name)
            else func.attr if isinstance(func, ast.Attribute) else None)


def _adapter_forwarders(tree) -> set:
    """Ids of the nodes inside a ``sync_fn=`` argument of an adapter call:
    the caller's own sync spelling, handed to the adapter to call."""
    inside = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and _called_name(node)
                in ("discovery_sync", "_discovery_sync")):
            for keyword in node.keywords:
                if keyword.arg == "sync_fn":
                    inside.update(id(sub) for sub in ast.walk(keyword.value))
    return inside


def test_no_runtime_caller_bypasses_the_adapter():
    """Detects: a runtime caller of the four sync entry points that does not
    go through `discovery_sync` (D12), which T3's covered planning,
    completion and acknowledgement would silently miss."""
    names = set(_SYNC_NAMES.values())
    offenders = []
    for path in sorted((REPO_ROOT / "bin").glob("_cctally_*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        forwarded = _adapter_forwarders(tree)
        for top in tree.body:
            owner = getattr(top, "name", None)
            for node in ast.walk(top):
                if (isinstance(node, ast.Call) and _called_name(node) in names
                        and id(node) not in forwarded
                        and (path.name, owner) not in _UNROUTED):
                    offenders.append(f"{path.name}:{node.lineno} {owner}")
    assert offenders == []
