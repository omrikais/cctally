"""The one constructor of a published source bundle for tests that care about
Claude and Codex only (#1146): the other two entries are the ones a store
without Antigravity publishes."""
from __future__ import annotations


def neutral_antigravity(**fields):
    """The Antigravity state that leaves All to Claude and Codex."""
    from _lib_dashboard_sources import SourceDashboardState
    return SourceDashboardState(**{
        "source": "antigravity", "availability": "empty", "freshness": "fresh",
        "warnings": (), "data_version": "antigravity-v1", "last_success_at": None,
        "capabilities": {}, "data": {}, "participation": "neutral", **fields})


def source_bundle(claude, codex, antigravity=None, **fields):
    """The four-entry bundle over these states, with All composed from them."""
    import _lib_dashboard_sources as lds
    antigravity = antigravity or neutral_antigravity()
    return lds.SourceDashboardBundle(**{
        "source_schema_version": lds.SOURCE_SCHEMA_VERSION,
        "default_source": "claude", "source_order": lds.SOURCE_ORDER,
        "sources": {
            "claude": claude, "codex": codex, "antigravity": antigravity,
            "all": lds.compose_all_sources(claude, codex, antigravity)}, **fields})
