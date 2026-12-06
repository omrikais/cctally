"""Keep the S0 evidence usable without relying on an Antigravity decoder."""

import importlib.util
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
CORPUS = REPO / "tests/fixtures/antigravity/v1"
BUILDER = REPO / "bin/build-antigravity-fixtures.py"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def builder():
    spec = importlib.util.spec_from_file_location("build_antigravity_fixtures", BUILDER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_regeneration_matches_inputs_and_preserves_independent_oracle(tmp_path, builder):
    first = tmp_path / "first"
    second = tmp_path / "second"
    oracle = CORPUS / "expected-population.json"
    expected_oracle = oracle.read_bytes()
    builder.build(first)
    builder.build(second)
    manifest = read_json(first / "manifest.json")
    paths = {
        path
        for scenario in manifest["scenarios"].values()
        for path in scenario["artifacts"].values()
    }
    paths.add("manifest.json")

    # A stale or missing generated input would invalidate later acceptance.
    assert paths == {str(path.relative_to(first)) for path in first.rglob("*") if path.is_file()}
    for path in paths:
        assert (first / path).read_bytes() == (second / path).read_bytes()
        assert (first / path).read_bytes() == (CORPUS / path).read_bytes()
    assert oracle.read_bytes() == expected_oracle


def test_builder_refuses_existing_destination_and_its_links(tmp_path, builder):
    existing = tmp_path / "existing"
    existing.mkdir()
    data = existing / "owned-by-someone-else"
    data.write_text("preserve", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(existing, target_is_directory=True)

    for destination in (existing, link, link / "new"):
        with pytest.raises(FileExistsError):
            builder.build(destination)
    assert list(existing.iterdir()) == [data]
    assert data.read_text(encoding="utf-8") == "preserve"


def wire_fields(data):
    """Inspect the fixture's two protobuf wire types independently of the builder."""
    cursor = 0

    def read_varint():
        nonlocal cursor
        value = 0
        for shift in range(0, 70, 7):
            byte = data[cursor]
            cursor += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise AssertionError("invalid fixture varint")

    fields = {}
    while cursor < len(data):
        tag = read_varint()
        field, wire_type = divmod(tag, 8)
        if wire_type == 0:
            value = read_varint()
        else:
            assert wire_type == 2
            size = read_varint()
            value = data[cursor:cursor + size]
            cursor += size
            assert len(value) == size
        fields.setdefault(field, []).append(value)
    return fields


def read_usage(path, reference):
    with closing(sqlite3.connect(f"{path.as_uri()}?immutable=1", uri=True)) as db:
        if reference["table"] == "steps":
            blob, = db.execute("SELECT metadata FROM steps WHERE idx = ?", (reference["idx"],)).fetchone()
            return wire_fields(wire_fields(blob)[9][0])
        assert reference["table"] == "gen_metadata"
        blob, = db.execute("SELECT data FROM gen_metadata WHERE idx = ?", (reference["idx"],)).fetchone()
    chat = wire_fields(wire_fields(blob)[1][0])
    if reference["usage"] == "primary":
        return wire_fields(chat[4][0])
    retry_index = int(reference["usage"].removeprefix("retry_infos[").removesuffix("]"))
    return wire_fields(wire_fields(chat[17][retry_index])[2][0])


def test_expected_population_references_physical_rows_and_distinguishes_equal_attempts():
    scenarios = read_json(CORPUS / "manifest.json")["scenarios"]
    population = read_json(CORPUS / "expected-population.json")["scenarios"]

    for scenario_id, expected in population.items():
        paths = scenarios[scenario_id]["artifacts"]
        for attempt in expected["attempts"]:
            for reference in [attempt["origin"], *attempt.get("replicas", [])]:
                path = CORPUS / paths[reference["artifact"]]
                if path.suffix == ".db":
                    fields = read_usage(path, reference)
                    assert fields[11] == [attempt["source_response_id"].encode()]
                    tokens = {
                        "input_tokens": 2,
                        "output_tokens": 3,
                        "cache_creation_tokens": 4,
                        "cache_read_tokens": 5,
                        "reasoning_tokens": 9,
                        "visible_output_tokens": 10,
                    }
                    assert {token: fields.get(field, [None])[0] for token, field in tokens.items()} == (
                        attempt["tokens"]
                    )
                else:
                    lines = path.read_text(encoding="utf-8").splitlines()
                    row = json.loads(lines[reference["line"] - 1])
                    assert row["type"] == "PLANNER_RESPONSE"
                    assert "response_id" not in row
                    for token in ("input_tokens", "output_tokens", "cache_read_tokens"):
                        assert row[token] == attempt["tokens"][token]

    primary, retry = population["retry"]["attempts"]
    assert primary["tokens"] == retry["tokens"]
    assert primary["source_response_id"] != retry["source_response_id"]
    assert len(primary["replicas"]) == 2
    mirror, independent = population["mirror"]["attempts"]
    assert mirror["tokens"] == independent["tokens"]
    assert mirror["source_response_id"] != independent["source_response_id"]
    mirror_paths = scenarios["mirror"]["artifacts"]
    assert (CORPUS / mirror_paths["app-db"]).read_bytes() == (
        CORPUS / mirror_paths["cli-db"]
    ).read_bytes()


def test_wal_case_really_contains_a_commit_missing_from_the_main_file(tmp_path):
    scenario = read_json(CORPUS / "manifest.json")["scenarios"]["wal"]
    path = tmp_path / "conversation.db"
    shutil.copyfile(CORPUS / scenario["artifacts"]["base-db"], path)
    update = CORPUS / scenario["artifacts"]["update-db"]

    with closing(sqlite3.connect(path, uri=True)) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("ATTACH DATABASE ? AS update_db", (f"{update.as_uri()}?immutable=1",))
        writer.execute("INSERT INTO gen_metadata SELECT * FROM update_db.gen_metadata")
        writer.commit()

        def row_indices(db):
            return db.execute("SELECT idx FROM gen_metadata ORDER BY idx").fetchall()

        assert row_indices(writer) == [(10,), (11,)]
        with closing(sqlite3.connect(f"{path.as_uri()}?immutable=1", uri=True)) as without_wal:
            assert row_indices(without_wal) == [(10,)]
        assert path.with_suffix(".db-wal").stat().st_size > 32
        assert path.with_suffix(".db-shm").stat().st_size > 0


def test_ide_shared_store_and_interrupted_attempt_have_physical_evidence():
    """Using only the IDE-named root loses calls; counting metadata rows overstates them."""
    case = read_json(CORPUS / "manifest.json")["scenarios"]["ide"]
    db = CORPUS / case["artifacts"]["ide-db"]
    assert db.parent.parent.name == "antigravity"
    with closing(sqlite3.connect(f"{db.as_uri()}?immutable=1", uri=True)) as conn:
        rows = conn.execute("SELECT data FROM gen_metadata ORDER BY idx").fetchall()
    usages = [wire_fields(wire_fields(wire_fields(blob)[1][0])[4][0]) for blob, in rows]
    assert any(set(usage) == {1} for usage in usages)
    assert any(11 in usage and 2 in usage for usage in usages)
    assert len(read_json(CORPUS / "expected-population.json")["scenarios"]["ide"]["attempts"]) == 1
