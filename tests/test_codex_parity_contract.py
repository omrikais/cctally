from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILDER = REPO_ROOT / "bin" / "build-codex-parity-fixtures.py"
CORPUS = REPO_ROOT / "tests" / "fixtures" / "codex-parity" / "v1"
PUBLIC_DOC = REPO_ROOT / "docs" / "codex-parity.md"

def _load_builder():
    spec = importlib.util.spec_from_file_location("_codex_parity_builder", BUILDER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*")) if path.is_file()
    }


def _assert_required_scenarios(manifest, mod, root: Path) -> None:
    assert set(manifest["scenarios"]) == set(mod.REQUIRED_SCENARIOS)
    for rel in manifest["scenarios"].values():
        assert (root / rel).is_file(), rel


def _records(root: Path, manifest, scenario: str) -> list[dict]:
    lines = (root / manifest["scenarios"][scenario]).read_text(encoding="utf-8").splitlines()
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return records


def test_builder_contract_and_determinism(tmp_path):
    mod = _load_builder()
    assert mod.SCHEMA_VERSION == 1
    assert mod.SOURCES == ("claude", "codex")
    assert set(mod.CAPABILITY_STATES) == {
        "supported", "derived", "unavailable", "deferred", "not_applicable",
    }
    out_a = tmp_path / "a" / "v1"
    out_b = tmp_path / "b" / "v1"
    mod.build(out_a)
    mod.build(out_b)
    assert _tree_bytes(out_a) == _tree_bytes(out_b)
    assert _tree_bytes(out_a) == _tree_bytes(CORPUS)


def test_required_scenarios_are_committed():
    mod = _load_builder()
    manifest = _json(CORPUS / "manifest.json")
    _assert_required_scenarios(manifest, mod, CORPUS)


def test_cross_source_and_multiroot_collisions_are_real():
    mod = _load_builder()
    shared = "11111111-1111-4111-8111-111111111111"
    claude = mod.canonical_identity("claude", "conversation", None, shared, None)
    root_a = mod.canonical_identity("codex", "conversation", "root-a", shared, shared)
    root_b = mod.canonical_identity("codex", "conversation", "root-b", shared, shared)
    assert len({claude, root_a, root_b}) == 3
    assert all(key.startswith("v1.") for key in (claude, root_a, root_b))
    assert "/synthetic/" not in root_a + root_b


def test_jsonl_parseability_and_named_malformed_tail():
    manifest = _json(CORPUS / "manifest.json")
    for name, rel in manifest["scenarios"].items():
        lines = (CORPUS / rel).read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if name == "malformed-tail" and index == len(lines) - 1:
                with pytest.raises(json.JSONDecodeError):
                    json.loads(line)
            else:
                assert isinstance(json.loads(line), dict), (name, index)


def test_nested_codex_fixture_uses_metadata_not_agent_filename():
    manifest = _json(CORPUS / "manifest.json")
    child_rel = manifest["scenarios"]["nested-child"]
    assert "agent-" not in Path(child_rel).name
    child = [json.loads(line) for line in (CORPUS / child_rel).read_text().splitlines()]
    meta = next(record for record in child if record.get("type") == "session_meta")
    assert meta["payload"]["thread_source"]


def test_fixture_corpus_contains_no_maintainer_data():
    # Stated as SHAPES rather than as the maintainer's real account name and
    # volume. This file is published, and a tripwire has to hardcode the value
    # it forbids, so spelling the real ones here disclosed exactly what the
    # guard exists to keep unpublished. The literal values are forbidden across
    # the whole public tree by the private guard in
    # tests/test_private_disclosure_guards.py, which can hold them safely.
    # `/home/` is deliberately absent: rollouts/secret-canary.jsonl carries the
    # synthetic `/home/fixture-user`, which is the shape this corpus is built
    # to exercise rather than a real home directory.
    forbidden = ("/Users/", "/Volumes/", "cctally-dev",
                 "sk-proj-", "sk-ant-", "ghp_", "github_pat_")
    for rel, data in _tree_bytes(CORPUS).items():
        text = data.decode("utf-8")
        assert not any(token in text for token in forbidden), rel


def test_synthetic_taxonomy_and_identity_evidence_are_real():
    manifest = _json(CORPUS / "manifest.json")
    assert {"empty-source", "stale-cache", "claude-only", "codex-only", "mixed-source"} <= set(manifest["scenarios"])
    full = _records(CORPUS, manifest, "modern-full")
    response = [record["payload"] for record in full if record.get("type") == "response_item"]
    response_types = {item["type"] for item in response}
    assert {"message", "reasoning", "function_call", "function_call_output", "custom_tool_call", "custom_tool_call_output", "tool_search_call", "tool_search_output", "web_search_call"} <= response_types
    assert any(item["type"] == "message" and item.get("role") == "user" and item.get("content") for item in response)
    calls = {item["call_id"] for item in response if item["type"] in {"function_call", "custom_tool_call"}}
    outputs = {item["call_id"] for item in response if item["type"] in {"function_call_output", "custom_tool_call_output"}}
    assert calls <= outputs
    events = {record["payload"]["type"] for record in full if record.get("type") == "event_msg" and record.get("payload", {}).get("type") != "token_count"}
    assert {"agent_message", "agent_reasoning", "task_started", "task_complete", "context_compacted", "patch_apply_end", "mcp_tool_call_end", "web_search_end", "user_message"} <= events
    metas = [_records(CORPUS, manifest, name)[0]["payload"] for name in ("claude-collision", "root-a-collision", "root-b-collision")]
    assert {meta["session_id"] for meta in metas} == {"11111111-1111-4111-8111-111111111111"}
    assert metas[1]["cwd"] != metas[2]["cwd"]
    parent = _records(CORPUS, manifest, "nested-parent")[0]["payload"]
    child = _records(CORPUS, manifest, "nested-child")[0]["payload"]
    assert child["thread_source"] == parent["id"] == child["forked_from_id"]
    mod = _load_builder()
    keys = [mod.canonical_identity(meta["source"], "conversation", meta["cwd"], meta["session_id"], meta["thread_source"])
            for meta in metas]
    assert len(set(keys)) == 3


def test_builder_rejects_unowned_existing_output(tmp_path):
    mod = _load_builder()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    sentinel = unrelated / "sentinel.txt"
    sentinel.write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError):
        mod.build(unrelated)
    assert sentinel.read_text(encoding="utf-8") == "keep"


# ── #294 S6 corpus extensions (conversation normalization) ────────────────────

def test_s6_new_conversation_scenarios_present():
    mod = _load_builder()
    manifest = _json(CORPUS / "manifest.json")
    for name in ("mirror-pairing", "unturned-event-prose", "title-wrapper-window"):
        assert name in mod.REQUIRED_SCENARIOS, name
        assert name in manifest["scenarios"], name
        assert (CORPUS / manifest["scenarios"][name]).is_file(), name


def test_s6_extended_scenarios_carry_prose_content():
    """The collision roots and nested parent/child now carry normalizable prose
    (distinct per root/thread), not just metadata + accounting (spec §8)."""
    manifest = _json(CORPUS / "manifest.json")
    for name in ("root-a-collision", "root-b-collision", "nested-parent", "nested-child"):
        records = _records(CORPUS, manifest, name)
        # session_meta stays the first record (identity evidence tests read [0]).
        assert records[0].get("type") == "session_meta", name
        prose = [r for r in records if r.get("type") == "response_item"
                 and r.get("payload", {}).get("type") == "message"]
        assert prose, name
    a_prose = [r["payload"]["content"][0]["text"] for r in _records(CORPUS, manifest, "root-a-collision")
               if r.get("type") == "response_item" and r.get("payload", {}).get("type") == "message"]
    b_prose = [r["payload"]["content"][0]["text"] for r in _records(CORPUS, manifest, "root-b-collision")
               if r.get("type") == "response_item" and r.get("payload", {}).get("type") == "message"]
    assert set(a_prose) and set(b_prose) and not (set(a_prose) & set(b_prose)), (
        "collision roots must carry DISTINCT prose so content-level isolation is provable"
    )


def test_s6_claude_seed_shares_shared_id_and_is_genuine_claude_shape():
    mod = _load_builder()
    seed = CORPUS / "claude-seed" / f"{mod.SHARED_ID}.jsonl"
    assert seed.is_file(), "genuine Claude-format seed sharing SHARED_ID must exist"
    records = [json.loads(line) for line in seed.read_text(encoding="utf-8").splitlines()]
    assert records, "seed must carry records"
    assert all(rec.get("sessionId") == mod.SHARED_ID for rec in records)
    types = {rec.get("type") for rec in records}
    assert {"user", "assistant"} <= types, "seed must carry genuine Claude user+assistant turns"
    assert all(isinstance(rec.get("message"), dict) for rec in records)


def test_s6_mirror_pairing_scenario_shapes_are_present():
    """The mirror-pairing scenario carries the exact shapes the assembly pairing
    kernel is proven against (spec §5.3)."""
    manifest = _json(CORPUS / "manifest.json")
    records = _records(CORPUS, manifest, "mirror-pairing")
    families = {(r.get("type"), r.get("payload", {}).get("type")) for r in records}
    assert ("response_item", "message") in families
    assert ("event_msg", "agent_message") in families
    assert any(r.get("type") == "turn_context" for r in records)


def test_session_d_reasoning_lifecycle_marker_fixture_is_non_vacuous():
    manifest = _json(CORPUS / "manifest.json")
    records = _records(
        CORPUS, manifest, "session-d-reasoning-lifecycle-markers")
    payloads = [record.get("payload", {}) for record in records]

    reasoning = [payload for payload in payloads
                 if payload.get("type") == "reasoning"]
    assert any(payload.get("summary") and not payload.get("content")
               for payload in reasoning)
    assert any(payload.get("summary") and payload.get("content")
               for payload in reasoning)
    assert any(not payload.get("summary") and payload.get("content")
               for payload in reasoning)
    assert any(not payload.get("summary") and not payload.get("content")
               for payload in reasoning)

    lifecycle = [payload for payload in payloads
                 if payload.get("type") in {"task_started", "task_complete"}]
    assert sum(payload.get("turn_id") == "lifecycle-ambiguous"
               and payload.get("type") == "task_started"
               for payload in lifecycle) == 2
    assert any(payload.get("error") for payload in lifecycle)
    assert any(payload.get("last_agent_message") == "Unique completion message."
               for payload in lifecycle)

    assistant_text = "\n".join(
        part.get("text", "")
        for payload in payloads
        if payload.get("type") == "message" and payload.get("role") == "assistant"
        for part in payload.get("content", []) if isinstance(part, dict)
    )
    assert all(name in assistant_text for name in (
        "git-create-branch", "git-stage", "git-commit", "git-push",
        "git-create-pr", "oai-mem-citation", "git-unknown",
    ))
    assert "```text" in assistant_text


def test_session_e_native_family_fixture_is_non_vacuous():
    manifest = _json(CORPUS / "manifest.json")
    records = _records(CORPUS, manifest, "session-e-native-families")

    world = [record for record in records if record.get("type") == "world_state"]
    assert {record.get("payload", {}).get("full") for record in world} == {True, False}
    assert world[0]["payload"]["state"]["agents_md"]["body"] \
        == "SESSION_E_PRIVATE_INSTRUCTION_CANARY"

    inter_agent = [record for record in records
                   if record.get("type") == "inter_agent_communication_metadata"]
    assert {record.get("payload", {}).get("trigger_turn")
            for record in inter_agent} == {True, False}

    contexts = [record for record in records if record.get("type") == "turn_context"]
    assert len(contexts) >= 3
    assert any(isinstance(record.get("payload", {}).get("turn_id"), dict)
               for record in contexts)
    assert any(record.get("payload", {}).get("future_context_field")
               for record in contexts)
    assert any(record.get("type") == "future_record_v100" for record in records)


def test_s6_title_wrapper_window_pushes_meaningful_prompt_past_physical_row_12():
    """Mirror-paired wrapper prompts keep the first meaningful prompt inside the
    first 12 LOGICAL prompts while pushing it past physical row 12 (spec §4.3)."""
    manifest = _json(CORPUS / "manifest.json")
    records = _records(CORPUS, manifest, "title-wrapper-window")
    user_prose = [r for r in records if r.get("type") in ("response_item", "event_msg")
                  and (
                      (r.get("payload", {}).get("type") == "message"
                       and r.get("payload", {}).get("role") == "user")
                      or r.get("payload", {}).get("type") == "user_message")]
    # More than 12 physical user prose rows (mirror pairs are 2 physical each).
    assert len(user_prose) > 12


def test_cache_report_vocabulary_antigravity_column_matches_cli():
    """#1144 S1 §6.11.3: an Antigravity Cache Report that borrows Claude's
    hit rate or premium, or Codex's inclusive-input reuse, states a measure
    the provider cannot support. The normative vocabulary table must carry
    an Antigravity column naming exactly the CLI's measures, and every
    concept it marks not applicable must be in the CLI's `notApplicable`."""
    import sys
    sys.path.insert(0, str(REPO_ROOT / "bin"))
    import _lib_source_analytics as analytics

    text = PUBLIC_DOC.read_text(encoding="utf-8")
    section = text.split("### Cache Report vocabulary", 1)[1]
    rows = [line for line in section.splitlines() if line.startswith("| ")]
    header = [cell.strip() for cell in rows[0].strip("|").split("|")]
    assert header == ["Concept", "Claude", "Codex", "Antigravity"]
    table = {}
    for line in rows[1:]:
        cells = [cell.strip() for cell in line.replace("\\|", "¦").strip("|").split("|")]
        if len(cells) == 4:
            table[cells[0]] = cells[3]
    assert "`cacheReadPercent`" in table["Percent"] and "Cache read share" in table["Percent"]
    assert "`cacheReadSavingsUsd`" in table["Saved"] and "Cache read savings" in table["Saved"]
    named_na = {"Wasted": "cacheWritePremiumUsd", "Net": "netCacheUsd",
                "Efficiency": "cacheEfficiency", "Predicates": "cachePredicates"}
    for concept, field in named_na.items():
        assert table[concept].startswith("not applicable"), concept
        assert f"`{field}`" in table[concept]
        assert field in analytics.ANTIGRAVITY_CACHE_NOT_APPLICABLE, field
    for codex_field in ("cachedInputPercent", "cachedInputTokens", "cacheHitPercent"):
        assert codex_field in analytics.ANTIGRAVITY_CACHE_NOT_APPLICABLE
