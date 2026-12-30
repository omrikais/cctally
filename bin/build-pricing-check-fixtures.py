#!/usr/bin/env python3
"""Build deterministic fixtures for bin/cctally-pricing-check-test.

The pricing-check harness drives `cctally pricing-check` against a scratch
HOME with the hidden env hooks (CCTALLY_PRICING_LITELLM_FILE /
CCTALLY_PRICING_MODELS_FILE) injecting local snapshots — no test hits the
network (spec invariant #4). This builder emits the input artifacts each
scenario consumes:

  - cache.db files seeded with session entries (an unpriced Claude model
    drives the offline coverage gap).
  - LiteLLM inject JSON (a diverging value drives `value_drift`).
  - /v1/models inject JSON (Anthropic vendor list).

Run: `python3 bin/build-pricing-check-fixtures.py`
Goldens are (re)generated separately via `CCTALLY_PRICING_CHECK_REGENERATE=1
bin/cctally-pricing-check-test`.

Cache DBs are written WAL (the "Fixture SQLite DBs must PRAGMA
journal_mode=WAL" gotcha) and registered via _fixture_builders so the
SQLite writer-version field is normalized on exit (keeps the committed .db
byte-stable across hosts). Per-scenario .gitignore covers *-wal/*-shm.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3

import _fixture_builders

ROOT = pathlib.Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "pricing-check"

# The Claude model we deliberately do NOT price (resolves to $0 → coverage
# gap of kind "unpriced"). Stable, obviously-synthetic name.
_UNPRICED_CLAUDE = "claude-fixture-unpriced-9000"
# A real, priced model + a real value we DIVERGE from in the drift inject so
# diff_pricing reports value_drift. Kept in sync with CLAUDE_MODEL_PRICING.
_PRICED_CLAUDE = "claude-3-5-haiku-20241022"
_PRICED_CLAUDE_INPUT = 8e-07          # the embedded value
_DRIFT_CLAUDE_INPUT = 9.99e-07        # the diverging LiteLLM value
_MYTHOS_PREVIEW = "claude-mythos-preview"
_MYTHOS_PREVIEW_LITELLM = {
    "litellm_provider": "anthropic",
    "input_cost_per_token": 1e-05,
    "output_cost_per_token": 5e-05,
    "cache_creation_input_token_cost": 1.25e-05,
    "cache_read_input_token_cost": 1e-06,
}
# LiteLLM's gpt-5.6 Sol row, plus the bare `gpt-5.6` identifier we alias to
# Sol rather than pricing directly; its model-only suppression needs the row
# (#643). Since OpenAI's promotion ended on 2026-11-30 the row carries the
# $5/$30 card our table holds, so Sol itself is not a divergence.
_GPT_56_SOL = "gpt-5.6-sol"
_GPT_56_ALIAS = "gpt-5.6"
_GPT_56_SOL_LITELLM = {
    "litellm_provider": "openai",
    "input_cost_per_token": 5e-06,
    "cache_read_input_token_cost": 5e-07,
    "output_cost_per_token": 3e-05,
    "input_cost_per_token_above_272k_tokens": 1e-05,
    "cache_read_input_token_cost_above_272k_tokens": 1e-06,
    "output_cost_per_token_above_272k_tokens": 4.5e-05,
}


# The preview identifier we alias to gpt-5.5-cyber instead of pricing directly
# (#989); its model-only suppression needs the upstream row to stay non-stale.
_GPT_55_CYBER_PREVIEW = "gpt-5.5-cyber-preview"
_GPT_55_CYBER_PREVIEW_LITELLM = {
    "litellm_provider": "openai",
    "input_cost_per_token": 1.25e-05,
    "cache_read_input_token_cost": 1.25e-06,
    "output_cost_per_token": 7.5e-05,
}


def _litellm_inject(extra: dict | None = None) -> dict:
    """Keep every allowlisted divergence non-stale in sparse fakes.

    A suppression that maps to no divergence in the snapshot a scenario sees
    is reported as stale, which is itself an actionable finding — so each
    scenario would exit 1 for a reason it is not testing.
    """
    result = {
        _MYTHOS_PREVIEW: dict(_MYTHOS_PREVIEW_LITELLM),
        _GPT_56_ALIAS: dict(_GPT_56_SOL_LITELLM),
        _GPT_56_SOL: dict(_GPT_56_SOL_LITELLM),
        _GPT_55_CYBER_PREVIEW: dict(_GPT_55_CYBER_PREVIEW_LITELLM),
    }
    result.update(extra or {})
    return result


def _seed_cache(db_path: pathlib.Path, *, unpriced: bool) -> None:
    """Create a WAL cache.db. When ``unpriced`` is True, seed ONE entry for a
    model cctally cannot price (offline coverage gap). When False, leave the
    table empty so coverage is []. Columns mirror
    bin/_cctally_db.py::_apply_cache_schema (cache_create_tokens, NOT
    cache_creation_tokens)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Idempotent rebuild: the harness re-runs this builder on every invocation,
    # so a committed cache.db must be deterministic regardless of how many
    # times it's (re)built. Start from a clean file.
    for suffix in ("", "-wal", "-shm"):
        p = db_path.with_name(db_path.name + suffix)
        if p.exists():
            p.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_path TEXT NOT NULL,
                line_offset INTEGER NOT NULL,
                timestamp_utc TEXT NOT NULL,
                model TEXT NOT NULL,
                msg_id TEXT, req_id TEXT,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_create_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                usage_extra_json TEXT, cost_usd_raw REAL, speed TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS codex_session_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_path TEXT NOT NULL,
                line_offset INTEGER NOT NULL,
                timestamp_utc TEXT NOT NULL,
                session_id TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        if unpriced:
            # Timestamp is irrelevant to the subcommand's coverage leg (it's
            # ALL-HISTORY, since=None), but we use a fixed value for clarity.
            conn.execute(
                "INSERT INTO session_entries(source_path, line_offset, "
                "timestamp_utc, model, input_tokens, output_tokens, "
                "cache_create_tokens, cache_read_tokens) "
                "VALUES (?, 0, ?, ?, ?, ?, ?, ?)",
                ("/fixture/unpriced.jsonl",
                 _fixture_builders.fixture_timestamp_utc("2026-05-01T00:00:00Z"),
                 _UNPRICED_CLAUDE, 1000, 200, 50, 10),
            )
        conn.commit()
    finally:
        conn.close()
    _fixture_builders.register_fixture_db(db_path)


# #1144 S1 §6.9.3: Antigravity scenarios. A full-schema cache.db (the one
# schema source, `_fixture_builders.create_cache_db`) admitted at 059, with
# attempt rows written directly: pricing-check reads the ledger, never the
# producer stores, so no store or sync is involved.
_AG_NEON_INPUT = 3e-06            # the embedded gemini-4-neon card rate
_AG_DRIFT_NEON_INPUT = 3.5e-06    # the diverging LiteLLM value
_AG_LANES = ("input_tokens", "output_tokens", "cache_write_tokens",
             "cache_read_tokens", "thinking_tokens", "visible_output_tokens")


def _ag_attempt(response_id: str, model, tokens=(1000, 200, None, 100, 50, 150)):
    presence = sum(1 << i for i, value in enumerate(tokens) if value is not None)
    return {"response_id": response_id, "model": model, "tokens": tokens,
            "lane_presence": presence}


def _seed_antigravity_cache(db_path: pathlib.Path, attempts) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = db_path.with_name(db_path.name + suffix)
        if p.exists():
            p.unlink()
    _fixture_builders.create_cache_db(db_path)
    import _cctally_db  # noqa: PLC0415 (bin/ is on sys.path; lazy like the helper)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO cache_meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_cctally_db.ACCOUNTING_SHAPE_KEY,
             ",".join(_cctally_db.ACCOUNTING_ALL_PROVIDERS)))
        for index, attempt in enumerate(attempts):
            lanes = dict(zip(_AG_LANES, attempt["tokens"]))
            conn.execute(
                "INSERT INTO antigravity_attempts (lineage_root_key,"
                " native_conversation_id, response_id, conversation_key,"
                " timestamp_utc, time_state, timestamp_provenance, model,"
                " input_tokens, output_tokens, cache_write_tokens, cache_read_tokens,"
                " thinking_tokens, visible_output_tokens, lane_presence,"
                " lane_conflict, vector_state, origin, conflict, first_seen_utc)"
                " VALUES (?, ?, ?, ?, ?, 'resolved', 'generation_timestamp', ?,"
                " ?, ?, ?, ?, ?, ?, ?, 0, 'supported', 'generation', 0, ?)",
                ("fixture-lineage", f"00000000-0000-4000-8000-{index:012x}",
                 attempt["response_id"], f"fixture-conversation-{index}",
                 "2026-11-20T00:00:00.000000Z", attempt["model"],
                 *(lanes[lane] for lane in _AG_LANES), attempt["lane_presence"],
                 "2026-11-20T00:00:00.000000Z"))
        conn.commit()
    finally:
        conn.close()


def _write_json(path: pathlib.Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")


def _write_gitignore(scenario_dir: pathlib.Path) -> None:
    # Fixture-scoped gitignore (the "spawns WAL files" gotcha): the harness
    # runs cctally against a SCRATCH copy, but a stray WAL/SHM beside the
    # committed cache.db (e.g. if someone opens it) must never be committed.
    (scenario_dir / ".gitignore").write_text(
        "# Generated by bin/build-pricing-check-fixtures.py\n"
        "*.db-wal\n"
        "*.db-shm\n"
    )


def main() -> None:
    # offline_clean: empty cache → coverage [], exit 0.
    d = ROOT / "offline_clean"
    _seed_cache(d / "cache.db", unpriced=False)
    _write_gitignore(d)

    # offline_finding: unpriced Claude model → coverage gap, exit 1.
    d = ROOT / "offline_finding"
    _seed_cache(d / "cache.db", unpriced=True)
    _write_gitignore(d)

    # drift_found: clean cache + a LiteLLM inject that diverges on one value.
    # A valid (empty) /v1/models inject keeps the existence leg ok so ONLY the
    # drift drives exit 1 and status stays "ok".
    d = ROOT / "drift_found"
    _seed_cache(d / "cache.db", unpriced=False)
    _write_json(d / "litellm.json", _litellm_inject({
        _PRICED_CLAUDE: {
            "litellm_provider": "anthropic",
            "input_cost_per_token": _DRIFT_CLAUDE_INPUT,
        },
    }))
    _write_json(d / "models.json", {"data": []})
    _write_gitignore(d)

    # degraded_clean: clean cache + UNREACHABLE LiteLLM (a directory path that
    # can't be read as JSON) + unreachable models file → both legs degrade,
    # nothing actionable → exit 0, status degraded. The harness points the env
    # hooks at /nonexistent paths; no inject file needed here, but seed the
    # empty cache so coverage is [].
    d = ROOT / "degraded_clean"
    _seed_cache(d / "cache.db", unpriced=False)
    _write_gitignore(d)

    # finding_while_degraded: diverging LiteLLM (drift → finding) + an
    # unreachable /v1/models file (existence degraded). Proves precedence:
    # exit 1 (finding wins) AND status degraded.
    d = ROOT / "finding_while_degraded"
    _seed_cache(d / "cache.db", unpriced=False)
    _write_json(d / "litellm.json", _litellm_inject({
        _PRICED_CLAUDE: {
            "litellm_provider": "anthropic",
            "input_cost_per_token": _DRIFT_CLAUDE_INPUT,
        },
    }))
    _write_gitignore(d)

    # antigravity_drift: one priced Neon call + a LiteLLM gemini/ entry that
    # diverges on the Neon input rate (run on its own clock, 2026-12-30).
    d = ROOT / "antigravity_drift"
    _seed_antigravity_cache(d / "cache.db", [_ag_attempt("neon-1", "gemini-4-neon")])
    _write_json(d / "litellm.json", _litellm_inject({
        "gemini/gemini-4-neon": {
            "litellm_provider": "gemini",
            "input_cost_per_token": _AG_DRIFT_NEON_INPUT,
            "output_cost_per_token": 1.5e-05,
            "cache_read_input_token_cost": 1.5e-07,
        },
        # A Vertex entry with the same model is never compared.
        "vertex_ai/gemini-4-neon": {
            "litellm_provider": "vertex_ai-language-models",
            "input_cost_per_token": 9e-06,
        },
    }))
    _write_json(d / "models.json", {"data": []})
    _write_gitignore(d)

    # antigravity_unknown_model: a model with no card -> actionable gap.
    d = ROOT / "antigravity_unknown_model"
    _seed_antigravity_cache(d / "cache.db", [
        _ag_attempt("neon-1", "gemini-4-neon"),
        _ag_attempt("unknown-1", "gemini-fixture-unpriced-9000")])
    _write_gitignore(d)

    # antigravity_unnamed_model: a call with no model string -> informational.
    d = ROOT / "antigravity_unnamed_model"
    _seed_antigravity_cache(d / "cache.db", [_ag_attempt("unnamed-1", None)])
    _write_gitignore(d)

    # antigravity_corrupt_cache: an unreadable cache.db -> the Antigravity
    # coverage leg is unavailable and the check degraded, not clean.
    d = ROOT / "antigravity_corrupt_cache"
    d.mkdir(parents=True, exist_ok=True)
    (d / "cache.db").write_bytes(b"not a sqlite database\n" * 64)
    _write_gitignore(d)

    # antigravity_offline: priced and third-party calls, offline -> the
    # third-party row is informational, drift is skipped, exit 0.
    d = ROOT / "antigravity_offline"
    _seed_antigravity_cache(d / "cache.db", [
        _ag_attempt("neon-1", "gemini-4-neon"),
        _ag_attempt("claude-1", "claude-sonnet-5-5")])
    _write_gitignore(d)

    print(f"pricing-check fixtures built under {ROOT}")


if __name__ == "__main__":
    import argparse

    _parser = argparse.ArgumentParser(description=__doc__)
    _parser.add_argument(
        "--out", type=pathlib.Path, default=None,
        help="Override the output directory (defaults to tests/fixtures/pricing-check/). Harnesses build into a per-run scratch dir so the committed fixtures stay byte-stable and a test run leaves the tracked tree unchanged.",
    )
    _args = _parser.parse_args()
    if _args.out is not None:
        ROOT = _args.out
    main()
