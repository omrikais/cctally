#!/usr/bin/env python3
"""Build the synthetic Antigravity v1 inputs into a new --out directory.

The committed expected-population.json is independently authored. This builder
neither reads it nor emits it.
"""

import argparse
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


BASE_TIME = 1795824000  # 2026-11-28 00:00:00 UTC
GEMINI = "gemini-3.6-flash"
WORKSPACE = "/fixtures/cctally/antigravity/synthetic-project"
ARTIFICIAL_HOME = "/fixtures/home"
ROOTS = {
    "app": "antigravity",
    "cli": "antigravity-cli",
    "ide": "antigravity-ide",
    "backup": "antigravity-backup",
}
CCUSAGE = (
    "https://github.com/ccusage/ccusage/blob/b1ccd4343e528a031da1f270e15f21bb788c6e04"
    "/rust/adapters/antigravity/src/parser"
)
CONTRACT = "docs/antigravity-parity.md"
STATUSLINE_DOCS = "https://antigravity.google/docs/cli/statusline/"
HOOK_DOCS = "https://antigravity.google/docs/hooks/"


def varint(value):
    data = bytearray()
    while value >= 128:
        data.append((value & 127) | 128)
        value >>= 7
    data.append(value)
    return bytes(data)


def number(field, value):
    return varint(field << 3) + varint(value)


def message(field, value):
    return varint((field << 3) | 2) + varint(len(value)) + value


def string(field, value):
    return message(field, value.encode("utf-8"))


def timestamp(seconds):
    return number(1, seconds)


def iso_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def native_id(index):
    return f"00000000-0000-4000-8000-{index:012x}"


def usage(response_id, *, model_id=940, tokens=(120, 30, 7, 40, 8, 22)):
    # Keep a missing field distinguishable from the explicit zero control.
    fields = (2, 3, 4, 5, 9, 10)
    data = number(1, model_id)
    for field, value in zip(fields, tokens, strict=True):
        if value is not None:
            data += number(field, value)
    if response_id is not None:
        data += string(11, response_id)
    return data


def generator_metadata(step, model, model_id, primary, retries=()):
    chat = number(3, model_id)
    if primary is not None:
        chat += message(4, primary)
    chat += message(9, message(4, timestamp(BASE_TIME + step)))
    for retry in retries:
        chat += message(17, message(2, retry))
    if model is not None:
        chat += string(19, model)
    return message(1, chat) + message(2, varint(step))


def step_row(index, kind, status, source, body, usage_blob=None, tool=None):
    metadata = message(1, timestamp(BASE_TIME + index)) + number(3, source)
    if tool is not None:
        metadata += message(
            4, string(1, "synthetic-tool-01") + string(2, tool["name"])
            + string(3, json.dumps(tool["args"], sort_keys=True))
        )
    if usage_blob is not None:
        metadata += message(9, usage_blob)
    payload = number(1, kind) + number(4, status) + message(5, metadata) + body
    return index, kind, status, metadata, payload


def trajectory_metadata(workspace, parent=None):
    data = message(2, timestamp(BASE_TIME))
    if workspace is not None:
        uri = f"file://{workspace}"
        data = message(1, string(1, uri) + string(2, uri) + string(4, "fixture/main")) + data
        data += string(7, uri)
    if parent is not None:
        data += string(5, parent) + string(6, parent) + number(17, 1)
    return data


def create_database(path, schema, populate, *, revision=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA page_size = 4096")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute(f"PRAGMA user_version = {revision}")
        db.executescript(schema)
        populate(db)
        db.commit()
    # SQLite stores the writer's library version at offset 96. The fixture uses
    # format features supported by 3.35 and the value is informational.
    with path.open("r+b") as db_file:
        db_file.seek(96)
        db_file.write((3_035_000).to_bytes(4, "big"))


CONVERSATION_SCHEMA = """
CREATE TABLE trajectory_meta (
    trajectory_id TEXT PRIMARY KEY, cascade_id TEXT, trajectory_type INTEGER, source INTEGER
);
CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY DEFAULT 'main', data BLOB);
CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER NOT NULL DEFAULT 0);
CREATE TABLE steps (
    idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, has_subtrajectory NUMERIC,
    metadata BLOB, error_details BLOB, permissions BLOB, task_details BLOB, render_info BLOB,
    step_payload BLOB, step_format INTEGER
);
"""


def conversation_db(path, cid, generations, steps, workspace, parent=None):
    def populate(db):
        db.execute("INSERT INTO trajectory_meta VALUES (?, ?, 4, 2)", (cid, cid))
        db.execute(
            "INSERT INTO trajectory_metadata_blob (data) VALUES (?)",
            (trajectory_metadata(workspace, parent),),
        )
        db.executemany(
            "INSERT INTO gen_metadata VALUES (?, ?, ?)",
            [(idx, blob, len(blob)) for idx, blob in generations],
        )
        db.executemany(
            "INSERT INTO steps (idx, step_type, status, metadata, step_payload,"
            " has_subtrajectory, step_format) VALUES (?, ?, ?, ?, ?, 0, 0)",
            steps,
        )

    create_database(path, CONVERSATION_SCHEMA, populate)


def transcript_line(index, kind, source, content, **fields):
    return {
        "step_index": index,
        "type": kind,
        "source": source,
        "status": "DONE",
        "created_at": iso_time(BASE_TIME + index),
        "content": content,
        **fields,
    }


def put_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def put_jsonl(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(line, sort_keys=True) + "\n" for line in lines), encoding="utf-8"
    )


def artifact(out, case, key, path):
    case["artifacts"][key] = path
    return out / path


def conversation(
    out, case, key, surface, cid, response_id, *, model=GEMINI, model_id=940,
    tokens=(120, 30, 7, 40, 8, 22), retries=(), workspace=WORKSPACE, parent=None,
    home=None, idx=10, step=1, include_step_usage=False, pruned=False,
    with_transcript=True, with_tool=False, child=None, interrupted=False,
):
    home = home or case["home"]
    root = f"{home}/.gemini/{ROOTS[surface]}"
    primary = None if pruned else usage(response_id, model_id=model_id, tokens=tokens)
    generator = generator_metadata(step, model, model_id, primary, retries)
    question = f"<USER_REQUEST>Read {WORKSPACE}/example.txt.</USER_REQUEST>"
    if workspace is None:
        question = "<USER_REQUEST>Count the letters in gravity.</USER_REQUEST>"
    answer = "Synthetic answer for the fixture."
    tool = None
    if with_tool:
        tool = {"name": "view_file", "args": {"AbsolutePath": f"{WORKSPACE}/example.txt"}}
    if child:
        tool = {
            "name": "invoke_subagent",
            "args": {"Subagents": [{"Prompt": "Count the lines.", "Role": "reader", "TypeName": "self"}]},
        }
    planner_body = string(1, answer)
    if tool is not None:
        planner_body += message(
            7, string(1, "synthetic-tool-01") + string(2, tool["name"])
            + string(3, json.dumps(tool["args"], sort_keys=True))
        )
    steps = [] if pruned else [
        step_row(0, 14, 3, 4, message(19, string(1, question))),
        step_row(step, 15, 3, 2, message(20, planner_body), primary if include_step_usage else None),
    ]
    if with_tool:
        steps.append(step_row(step + 1, 132, 3, 2, b"", tool=tool))

    database = artifact(out, case, f"{key}-db", f"{root}/conversations/{cid}.db")
    generations = [(idx, generator)]
    if interrupted:
        # An interrupted IDE turn retained only the model enum in its usage.
        generations.append((idx + 1, generator_metadata(step + 1, None, model_id, number(1, model_id))))
    conversation_db(database, cid, generations, steps, workspace, parent)
    if with_transcript:
        lines = [
            transcript_line(0, "USER_INPUT", "USER_EXPLICIT", question),
            transcript_line(
                step, "PLANNER_RESPONSE", "MODEL", answer,
                **({"model": model} if model is not None else {}),
                input_tokens=tokens[0], output_tokens=tokens[1], cache_read_tokens=tokens[3],
                thinking="Synthetic reasoning.", tool_calls=[] if tool is None else [tool],
            ),
        ]
        if with_tool:
            lines.append(transcript_line(step + 1, "GENERIC", "MODEL", "Synthetic file contents."))
        if child:
            log_uri = (
                f"file://{ARTIFICIAL_HOME}/.gemini/{ROOTS[surface]}/brain/{child}"
                "/.system_generated/logs/transcript.jsonl"
            )
            child_link = json.dumps({"conversationId": child, "logAbsoluteUri": log_uri})
            lines.append(
                transcript_line(step + 1, "GENERIC", "MODEL", f"Started reader {child_link}.")
            )
        transcript = artifact(
            out, case, f"{key}-jsonl", f"{root}/brain/{cid}/.system_generated/logs/transcript.jsonl"
        )
        put_jsonl(transcript, lines)


def scenario(scenarios, key, evidence, description, *sources):
    case = {
        "evidence": evidence,
        "description": description,
        "sources": list(sources),
        "home": f"inputs/{key}/home",
        "artifacts": {},
    }
    scenarios[key] = case
    return case


def write_stores(out, scenarios):
    case = scenario(
        scenarios, "app", "retained_shape",
        "DB usage with an absent cache-write field, a JSONL mirror, and synthetic viewer text and tool steps.",
        CONTRACT, f"{CCUSAGE}/proto.rs",
    )
    conversation(
        out, case, "app", "app", native_id(1), "app-primary",
        tokens=(120, 30, None, 40, 8, 22), with_tool=True,
    )
    case = scenario(
        scenarios, "cli", "retained_shape",
        "CLI 1.5.18 root with the observed generation, step and JSONL projections; all values are synthetic.",
        CONTRACT, f"{CCUSAGE}/proto.rs",
    )
    conversation(
        out, case, "cli", "cli", native_id(2), "cli-primary",
        tokens=(313, 31, 0, 87, 11, 20), include_step_usage=True,
    )
    case = scenario(
        scenarios, "ide", "retained_shape",
        "IDE 2.8.0 used the App root. Its interrupted generation carried only a model enum. "
        "The keyed completed call also appears in step metadata and the planner mirror.",
        CONTRACT,
    )
    conversation(out, case, "ide", "app", native_id(3), "ide-primary",
                 include_step_usage=True, interrupted=True)
    case = scenario(
        scenarios, "ide-separate-root", "synthetic_only",
        "Alternate IDE-specific discovery root. Current IDE writes were observed in the App root.",
        HOOK_DOCS, CONTRACT,
    )
    conversation(out, case, "alternate", "ide", native_id(3), "ide-alternate")

    case = scenario(
        scenarios, "retry", "synthetic_only",
        "One primary, its same-ID retry-info echo, and a distinct retry with identical counters. "
        "A second conversation stages an ID-less ambiguity.",
        f"{CCUSAGE}/proto.rs",
    )
    conversation(
        out, case, "retry", "cli", native_id(4), "retry-primary",
        retries=(usage("retry-primary"), usage("retry-distinct")),
    )
    conversation(
        out, case, "unkeyed", "cli", native_id(5), None, retries=(usage(None),),
        with_transcript=False,
    )

    case = scenario(
        scenarios, "subagent", "retained_shape",
        "App 2.36.0 stored parent and child in separate DBs. The synthetic child ID is linked "
        "in the parent's tool result and trajectory metadata.",
        CONTRACT,
    )
    parent, child = native_id(6), native_id(7)
    conversation(out, case, "parent", "app", parent, "parent-primary", child=child)
    conversation(
        out, case, "child", "app", child, "child-primary", parent=parent,
        tokens=(44, 10, 0, 11, 2, 8),
    )

    case = scenario(
        scenarios, "mirror", "synthetic_only",
        "Matching conversation and response identity in App and CLI. An independent controlled root "
        "has the same conversation ID and counters with a different response ID.",
        f"{CCUSAGE}/proto.rs",
    )
    cid = native_id(8)
    conversation(out, case, "app", "app", cid, "mirror-primary")
    conversation(out, case, "cli", "cli", cid, "mirror-primary")
    case["independentHome"] = "inputs/mirror/independent"
    conversation(
        out, case, "independent", "cli", cid, "mirror-independent", home=case["independentHome"]
    )

    case = scenario(
        scenarios, "backup", "synthetic_only",
        "A backup byte copy with matching strong evidence and a backup-only conversation.",
        CONTRACT,
    )
    cid = native_id(9)
    conversation(out, case, "app", "app", cid, "backup-primary")
    conversation(out, case, "backup", "backup", cid, "backup-primary")
    conversation(out, case, "backup-only", "backup", native_id(10), "backup-only")

    case = scenario(
        scenarios, "placeholder", "synthetic_only",
        "An unmapped numeric model placeholder both with and without the named response-model field.",
        f"{CCUSAGE}/proto.rs",
    )
    conversation(out, case, "named", "app", native_id(11), "placeholder-named", model_id=999999)
    conversation(
        out, case, "unnamed", "app", native_id(12), "placeholder-unnamed",
        model=None, model_id=999999, with_transcript=False,
    )

    case = scenario(
        scenarios, "third-party", "synthetic_only",
        "Third-party model strings and raw counters. Input/cache relation and cache-write duration "
        "remain unproven for these families.",
        CONTRACT,
    )
    conversation(
        out, case, "claude", "cli", native_id(13), "third-party-claude",
        model="claude-sonnet-5-5", model_id=941, tokens=(300, 50, 159, 231, 12, 38),
    )
    conversation(
        out, case, "gpt-oss", "cli", native_id(14), "third-party-gpt-oss",
        model="gpt-oss-120b", model_id=942, tokens=(202, 40, 0, 32, 0, 40),
    )

    case = scenario(
        scenarios, "workspace-less", "synthetic_only",
        "A local conversation with no workspace URI, Git root, or project evidence.",
        CONTRACT,
    )
    conversation(out, case, "workspace-less", "app", native_id(15), "workspace-less", workspace=None)


def write_failure_cases(out, scenarios):
    case = scenario(
        scenarios, "unknown-schema", "synthetic_only",
        "A future table-column layout plus a legacy opaque PB marker. Both require coverage disclosure.",
    )
    root = f"{case['home']}/.gemini/antigravity/conversations"
    path = artifact(out, case, "unknown-db", f"{root}/{native_id(16)}.db")
    create_database(
        path,
        "CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, future_blob BLOB);",
        lambda db: db.execute("INSERT INTO gen_metadata VALUES (10, ?)", (b"opaque-fixture",)),
        revision=999,
    )
    legacy = artifact(out, case, "opaque-pb", f"{root}/{native_id(17)}.pb")
    legacy.write_bytes(b"\x00\xffsynthetic opaque legacy marker\x80")

    case = scenario(
        scenarios, "jsonl-only", "synthetic_only",
        "Partial transcript counters without the full accounting evidence from the DB.",
        CONTRACT,
    )
    path = artifact(
        out, case, "jsonl",
        f"{case['home']}/.gemini/antigravity/brain/{native_id(18)}/.system_generated/logs/transcript.jsonl",
    )
    put_jsonl(path, [transcript_line(
        1, "PLANNER_RESPONSE", "MODEL", "Synthetic mirror after loss of the database.",
        model=GEMINI, input_tokens=911, output_tokens=61, cache_read_tokens=77,
    )])

    case = scenario(
        scenarios, "retention", "synthetic_only",
        "Stage the original conversation, a relocated copy, and the same row after usage pruning.",
        CONTRACT,
    )
    case["relocatedHome"] = "inputs/retention/relocated"
    case["prunedHome"] = "inputs/retention/pruned"
    cid = native_id(19)
    conversation(out, case, "original", "cli", cid, "retained-primary", with_transcript=False)
    conversation(
        out, case, "relocated", "cli", cid, "retained-primary",
        home=case["relocatedHome"], with_transcript=False,
    )
    conversation(
        out, case, "pruned", "cli", cid, None,
        home=case["prunedHome"], pruned=True, with_transcript=False,
    )

    case = scenario(
        scenarios, "wal", "synthetic_only",
        "Stage a WAL-only follow-up by inserting the update DB's gen_metadata row into a scratch "
        "copy of the base DB with auto-checkpoint disabled. Keep the producer connection open.",
        CONTRACT,
    )
    case["updateHome"] = "inputs/wal/update"
    cid = native_id(20)
    conversation(out, case, "base", "app", cid, "wal-base", with_transcript=False)
    conversation(
        out, case, "update", "app", cid, "wal-update", idx=11, step=2,
        home=case["updateHome"], with_transcript=False,
    )


def write_payloads(out, scenarios):
    quota = scenario(
        scenarios, "quota", "documented_shape_with_synthetic_variants",
        "CLI 1.5.18 four-bucket shape plus documented weekly-only and synthetic edge cases; "
        "these files do not establish live reset jitter, identity presence, or credit overage behavior.",
        STATUSLINE_DOCS, CONTRACT,
    )
    cid = native_id(2)
    status = {
        "product": "antigravity",
        "version": "1.5.18",
        "email": "alpha@example.invalid",
        "plan_tier": "Pro",
        "cwd": WORKSPACE,
        "workspace": {"current_dir": WORKSPACE, "project_dir": WORKSPACE},
        "session_id": cid,
        "conversation_id": cid,
        "model": {"id": GEMINI, "display_name": "Gemini Flash Fixture"},
        "agent_state": "idle",
    }
    weekly = {"remaining_fraction": 0.75, "reset_time": "2026-11-30T00:00:00Z",
              "reset_in_seconds": 172800}
    quota_buckets = {
        "gemini-5h": {"remaining_fraction": 0.92, "reset_time": "2026-11-28T05:00:00Z",
                      "reset_in_seconds": 18000},
        "gemini-weekly": weekly,
        "3p-5h": {"remaining_fraction": 0.41, "reset_time": "2026-11-28T05:00:00Z",
                 "reset_in_seconds": 18000},
        "3p-weekly": {"remaining_fraction": 0.0, "reset_time": "2026-11-30T00:00:00Z",
                     "reset_in_seconds": 172800},
    }
    payloads = {
        "weekly-documentation": {**status, "version": "1.4.5", "quota": {"gemini-weekly": weekly}},
        "weekly-only-plus": {**status, "plan_tier": "Plus", "quota": {"gemini-weekly": weekly}},
        "four-buckets": {**status, "quota": quota_buckets},
        "reset-jitter": {**status, "quota": {
            "gemini-weekly": {**weekly, "reset_time": "2026-11-30T00:00:03Z"},
        }},
        "other-account": {**status, "email": "beta@example.invalid", "quota": quota_buckets},
        "missing-account": {
            **{key: value for key, value in status.items() if key != "email"},
            "quota": quota_buckets,
        },
        "unsupported-values": {**status, "quota": {
            "gemini-5h": {"remaining_amount": 20, "reset_in_seconds": 18000},
            "gemini-weekly": {"remaining_fraction": -0.25, "reset_time": "2026-11-30T00:00:00Z"},
            "3p-5h": {"remaining_fraction": 0.25, "disabled": True},
            "3p-weekly": {"remaining_fraction": 0.25, "reset_time": "no-reset"},
            "synthetic-unknown": weekly,
        }},
    }
    quota["documentedPayloads"] = ["weekly-documentation"]
    quota["observedShapePayloads"] = ["four-buckets"]
    quota["syntheticOnlyPayloads"] = sorted(set(payloads) - {"weekly-documentation", "four-buckets"})
    for name, payload in payloads.items():
        put_json(artifact(out, quota, name, f"payloads/statusline/{name}.json"), payload)

    hooks = scenario(
        scenarios, "hooks", "observed_and_documented_shapes",
        "SessionStart, PreInvocation, PostInvocation and Stop delivered on all three tested clients. Tool hooks are documentation-shaped only.",
        HOOK_DOCS, CONTRACT,
    )
    brain = f"{ARTIFICIAL_HOME}/.gemini/antigravity-cli/brain/{cid}"
    common = {
        "conversationId": cid,
        "workspacePaths": [WORKSPACE],
        "transcriptPath": f"{brain}/.system_generated/logs/transcript.jsonl",
        "artifactDirectoryPath": brain,
        "modelName": GEMINI,
        "lastUserInput": "Read the synthetic file.",
    }
    payloads = {
        "SessionStart": common,
        "PreInvocation": {**common, "invocationNum": 0, "initialNumSteps": 1},
        "PostInvocation": {**common, "invocationNum": 0, "initialNumSteps": 1},
        "PreToolUse": {**common, "stepIdx": 2, "toolCall": {
            "name": "view_file", "args": {"AbsolutePath": f"{WORKSPACE}/example.txt"},
        }},
        "PostToolUse": {**common, "stepIdx": 2, "toolCall": {
            "name": "view_file", "args": {"AbsolutePath": f"{WORKSPACE}/example.txt"},
        }, "error": ""},
        "Stop": {**common, "executionNum": 1, "fullyIdle": True, "terminationReason": "model_stop", "error": ""},
    }
    for name, payload in payloads.items():
        put_json(artifact(out, hooks, name, f"payloads/hooks/{name}.json"), payload)


def build(out):
    # A fresh directory gives the builder exclusive ownership of every output.
    # Do not create output beneath a provider store or a linked parent.
    target = out.absolute()
    if target.parent.resolve(strict=True) != target.parent or ".gemini" in target.parts:
        raise FileExistsError(f"unsafe fixture destination {out}")
    target.mkdir()
    scenarios = {}
    write_stores(target, scenarios)
    write_failure_cases(target, scenarios)
    write_payloads(target, scenarios)
    put_json(target / "manifest.json", {
        "schemaVersion": 1,
        "synthetic": True,
        "expectedPopulation": "expected-population.json",
        "scenarios": scenarios,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new destination under an existing directory")
    args = parser.parse_args()
    try:
        build(args.out)
    except OSError as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
